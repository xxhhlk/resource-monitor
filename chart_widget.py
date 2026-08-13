"""
自定义高性能波形图控件。
支持：横向拖动回看、滚轮缩放时间轴、面积图/折线图、网格、
多序列（逐逻辑处理器）、深浅色主题自适应、坐标轴标签始终可见。

绘制开销与缩放跨度无关：可见区间用二分定位（不扫描全部历史），
点数过多时按像素列【平均值】抽稀；静态层（网格/曲线/坐标轴）缓存为位图，
鼠标滑动只贴图 + 画十字线，避免软件渲染下整图重绘吃掉近一个核。
"""
import bisect
from datetime import datetime, timedelta

from PySide6.QtCore import QPointF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import QWidget


def _blend(a: QColor, b: QColor, t: float) -> QColor:
    """在颜色 a、b 之间线性插值（t=0 取 a，t=1 取 b）。用于按主题派生网格色。"""
    return QColor(
        int(a.red() + (b.red() - a.red()) * t),
        int(a.green() + (b.green() - a.green()) * t),
        int(a.blue() + (b.blue() - a.blue()) * t),
    )


def _fmt_duration(sec: float) -> str:
    """把秒数格式化成中文时长，如 '1小时23分' / '45秒' / '2天3小时'。"""
    sec = abs(sec)
    if sec < 1:
        return "0秒"
    if sec < 60:
        return f"{int(sec)}秒"
    mins = int(sec // 60)
    rem_sec = int(round(sec % 60))
    if mins < 60:
        return f"{mins}分{rem_sec:02d}秒" if rem_sec else f"{mins}分"
    hours = int(mins // 60)
    rem_min = int(round(mins % 60))
    if hours < 24:
        return f"{hours}小时{rem_min:02d}分" if rem_min else f"{hours}小时"
    days = int(hours // 24)
    rem_hours = int(round(hours % 24))
    return f"{days}天{rem_hours:02d}小时" if rem_hours else f"{days}天"


class ChartWidget(QWidget):
    """通用时间序列波形图。"""

    # 视图变化信号：缩放/拖动导致视图范围改变时发出（start, end 两个 datetime），
    # 供主窗口把同一视图镜像到另一张图，实现 CPU / 内存缩放同步。
    viewChanged = Signal(object, object)

    # 滚轮缩放吸附刻度（秒）：1-2-5 递进，跨度永远是规整整数值
    # （10s/15s/30s/1m/2m/3m/5m/10m/15m/30m/1h/2h/3h/6h/12h/24h）
    SNAP_STEPS = (
        10, 15, 30, 60, 120, 180, 300, 600, 900, 1800,
        3600, 7200, 10800, 21600, 43200, 86400,
    )

    def __init__(
        self,
        value_key: str,
        max_value: float | None,
        unit: str,
        line_color: QColor,
        parent=None,
        gap_seconds: float = 3.0,
        name: str = "",
    ):
        super().__init__(parent)

        self.value_key = value_key
        self.max_value = max_value
        self.unit = unit
        self.line_color = line_color
        self.name = name
        # 相邻采样点间隔超过该秒数视为“无数据”，曲线断开、留白
        self.gap_seconds = gap_seconds
        # 多序列模式（逐逻辑处理器）：开启后读取每个采样点的列表字段
        self.multi_series = False
        self.series_key = "cpu_per_core"

        self.data: list[dict] = []
        # 与 self.data 同序的时间戳浮点列表，供 bisect 二分定位可见区间
        # （避免每次重绘线性扫描全部历史点）。
        self._ts_list: list[float] = []
        self.view_start: datetime | None = None
        self.view_end: datetime | None = None
        # 是否“跟随实时数据”：为 True 时，每个新采样点都会把视图右端贴到最新
        # 采样点（自动滚动到现在）；用户横向拖动回看历史时置 False，之后不再
        # 被新数据拽回。点击“回到现在”或初始启动置 True。用以取代旧的
        # “视图尾与 now 差 <3s”启发式——后者在存在大段历史空白且首采样晚于
        # 视图初始化超过 3 秒时会永久卡在空白区，看不到曲线。
        self.follow_live = True

        self._dragging = False
        self._last_x = 0
        self._hover_x: float | None = None  # 鼠标悬停的 x 像素，用于画竖向高亮线

        # 时间轴缩放范围：10 秒 ~ 24 小时
        self.min_view_seconds = 10.0
        self.max_view_seconds = 24 * 3600.0

        self.setMouseTracking(True)

        # 悬停/拖动重绘节流：鼠标事件可达数百~上千次/秒，直接 update() 会让
        # 每次事件都触发整图重绘（软件渲染下吃掉近一个核）。用 16ms 单触发定时器
        # 把重绘合并到 ~60fps；且静态层已缓存，单次重绘只是贴图 + 画十字线，极轻。
        self._hover_timer = QTimer(self)
        self._hover_timer.setSingleShot(True)
        self._hover_timer.setInterval(16)
        self._hover_timer.timeout.connect(self.update)

        # 静态层缓存（背景/网格/曲线/坐标轴）：仅在数据或视图变化时重建，
        # 鼠标滑动时只把缓存贴到画布再叠加十字线浮层，避免重复绘制曲线。
        self._cache: QPixmap | None = None
        self._cache_key_prev = None

    def set_data(self, data) -> None:
        # 始终转成 list：paintEvent 里用 self.data[i0:i1] 切片，
        # 而 deque 不支持切片（TypeError），必须保证 self.data 是 list。
        # list() 只拷贝指针（非深拷贝），8.6 万项耗时微秒级，可忽略。
        self.data = list(data)
        # 同步重建时间戳列表（O(N)，仅在收到新数据时做一次，不在每帧重绘里做）
        self._ts_list = [d["ts"].timestamp() for d in self.data]
        # 数据变化 -> 静态缓存失效；用节流重绘避免每秒多次全重绘
        self._cache = None
        self._schedule_update()

    def set_view_range(self, start: datetime, end: datetime, emit: bool = True) -> None:
        self.view_start = start
        self.view_end = end
        # 视图变化 -> 静态缓存失效；用节流重绘（拖动/同步时高频调用也不会爆刷）
        self._cache = None
        self._schedule_update()
        # emit=True 时广播，供主窗口同步另一张图；程序内部批量设置时传 False
        # 避免不必要的级联。
        if emit:
            self.viewChanged.emit(start, end)

    def wheelEvent(self, event):
        if not self.data or not self.view_start or not self.view_end:
            return

        pos = event.position()
        width = self.width()
        x_ratio = pos.x() / width if width > 0 else 0.5

        current_span = (self.view_end - self.view_start).total_seconds()
        delta = event.angleDelta().y()
        # 滚轮缩放吸附到整数刻度：上滚缩小窗口、下滚放大窗口，
        # 跨度永远是 10s/30s/1m/5m/1h… 这类规整整数值（不再出现 1.73 分钟）。
        new_span = self._snap_step(current_span, zoom_in=(delta > 0))

        start_sec = self.view_start.timestamp()
        mouse_sec = start_sec + x_ratio * current_span

        new_start = mouse_sec - x_ratio * new_span
        new_end = new_start + new_span

        new_start, new_end = self._clamp_view(new_start, new_end)

        self.view_start = datetime.fromtimestamp(new_start)
        self.view_end = datetime.fromtimestamp(new_end)
        self.follow_live = False  # 手动缩放 -> 停止跟随实时（与拖动回看一致）
        self._cache = None
        self._schedule_update()
        self.viewChanged.emit(self.view_start, self.view_end)

    def _snap_step(self, current_span: float, zoom_in: bool) -> float:
        """把跨度吸附到最近的整数刻度（1-2-5 递进），保证缩放后跨度规整。

        zoom_in=True（滚轮上滚）=> 缩小窗口（取更小刻度）；
        zoom_in=False（滚轮下滚）=> 放大窗口（取更大刻度）。
        """
        steps = self.SNAP_STEPS
        if zoom_in:
            new = steps[0]
            for s in steps:
                if s < current_span - 1e-6:
                    new = s
                else:
                    break
            return max(self.min_view_seconds, new)
        new = steps[-1]
        for s in reversed(steps):
            if s > current_span + 1e-6:
                new = s
            else:
                break
        return min(self.max_view_seconds, new)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._dragging = True
            self._last_x = event.position().x()

    def mouseMoveEvent(self, event):
        # 始终记录鼠标 x（即使没在拖动），用于画竖向高亮线 / 读数浮层
        self._hover_x = event.position().x()

        if self._dragging and self.view_start and self.view_end:
            dx = event.position().x() - self._last_x
            self._last_x = event.position().x()

            span = (self.view_end - self.view_start).total_seconds()
            sec_per_px = span / self.width() if self.width() > 0 else span
            delta_sec = dx * sec_per_px

            start_sec = self.view_start.timestamp() - delta_sec
            end_sec = self.view_end.timestamp() - delta_sec

            start_sec, end_sec = self._clamp_view(start_sec, end_sec)

            self.view_start = datetime.fromtimestamp(start_sec)
            self.view_end = datetime.fromtimestamp(end_sec)
            self.follow_live = False  # 用户主动拖动回看 -> 停止跟随实时
            self._cache = None  # 视图变了，下一帧重建静态缓存
            self.viewChanged.emit(self.view_start, self.view_end)

        # 鼠标移动事件可达上千次/秒，统一走 16ms 节流，避免每次都整图重绘
        self._schedule_update()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._dragging = False

    def leaveEvent(self, event):
        # 鼠标移出控件：清除竖向高亮线
        self._hover_x = None
        self._schedule_update()

    def resizeEvent(self, event):
        # 尺寸变化 -> 缓存的位图尺寸失效
        self._cache = None
        super().resizeEvent(event)

    def _schedule_update(self):
        """把重绘合并到 ~60fps（16ms 单触发定时器），避免高频鼠标/拖动事件
        每次都触发整图重绘。数据/视图变化已先置 _cache=None 使静态层重建。"""
        if not self._hover_timer.isActive():
            self._hover_timer.start()

    def _clamp(self, new_start, new_end):
        """限制视图不整体离开已有数据范围，且右边界不越过最新数据。

        - 整个视图落在最早数据之前 -> 右移贴回数据
        - 整个视图落在最新数据之后 -> 左移贴回数据
        - 右边界越过最新数据 -> 贴回最新（右侧永远贴实时数据，缩放/拖动即刻生效）
        - 尚无任何数据（self.data 为空）-> 直接返回，交由上层处理（不改视图）
        """
        if not self.data:
            return new_start, new_end
        data_start = self.data[0]["ts"].timestamp()
        data_end = self.data[-1]["ts"].timestamp()
        span = new_end - new_start

        if new_end <= data_start:
            new_end = data_end
            new_start = new_end - span
        elif new_start >= data_end:
            new_start = data_start
            new_end = new_start + span

        if new_end > data_end:
            new_end = data_end
            new_start = new_end - span

        return new_start, new_end

    def _clamp_view(self, new_start, new_end):
        """只按全局数据范围夹紧视图边界，绝不吸附到最近数据点。

        允许视图停在“历史空白区”（例如监视器关闭时段形成的无数据区间）：
        该区间内仅渲染网格 + “无数据”提示，用户可正常横向拖动穿过它去到
        另一侧（如从旧数据滑回实时数据），不会被强制吸附回去而卡死。
        仅当整个视图滑出数据范围两端时才由 _clamp 贴回。
        """
        return self._clamp(new_start, new_end)

    # ------------------------------------------------------------------
    # 可见点切片 + 抽稀（让绘制开销与缩放跨度无关）
    # ------------------------------------------------------------------
    def _build_segs(self, visible, start_ts, span, w, chart_top, chart_h,
                    max_val, value_getter, gap, fill):
        """把可见点转成分段(segs)。当点数超过 2×图宽时按像素列抽稀，
        每列取该列所有点的【平均值】(而非首尾单点)，drawLine 次数恒定
        ≤ ~w（与缩放跨度无关），既避免缩到 24h 时几万次 drawLine，又让
        曲线在流式刷新时不因桶边界漂移而剧烈跳动。断点(gap 秒以上无数据)
        照常断开。"""
        if not visible:
            return []
        decimate = len(visible) > w * 2
        segs = []
        cur = []
        prev_ts = None
        for d in visible:
            ts = d["ts"].timestamp()
            if prev_ts is not None and (ts - prev_ts) > gap:
                if cur:
                    segs.append(self._finalize_seg(cur, decimate, w, fill))
                cur = []
            val = value_getter(d)
            x = (ts - start_ts) / span * w
            y = chart_top + chart_h - (val / max_val) * chart_h
            cur.append((ts, QPointF(x, y)))
            prev_ts = ts
        if cur:
            segs.append(self._finalize_seg(cur, decimate, w, fill))
        return segs

    def _finalize_seg(self, raw, decimate, w, fill):
        """一段点转成绘制用的 (ts, QPointF) 列表；需要抽稀时按整数像素列聚合
        【平均值】：每列把所有落入该像素列的点求和计数，输出该列平均时间戳 +
        平均值。这样无论面积图还是折线图，每列都只有一个稳定代表点，曲线不会
        因流式刷新时桶边界漂移而剧烈跳动（之前取单点/极值会有此问题）。
        输出 ≤ w+1 个点，drawLine 次数恒定与缩放跨度无关。"""
        if not decimate or len(raw) <= w * 2:
            return raw
        # [sum_y, count, sum_ts]
        buckets = [None] * (w + 1)
        for ts, p in raw:
            c = int(p.x())
            if c < 0:
                c = 0
            elif c > w:
                c = w
            b = buckets[c]
            if b is None:
                buckets[c] = [p.y(), 1, ts]
            else:
                b[0] += p.y()
                b[1] += 1
                b[2] += ts
        out = []
        for c in range(w + 1):
            b = buckets[c]
            if b is None:
                continue
            avg_val = b[0] / b[1]
            avg_ts = b[2] / b[1]
            x = c + 0.5
            out.append((avg_ts, QPointF(x, avg_val)))
        return out

    # ------------------------------------------------------------------
    # 绘制辅助
    # ------------------------------------------------------------------
    def _draw_y_labels(self, painter, chart_top, chart_h, max_val):
        painter.setFont(QFont("Microsoft YaHei", 10))
        fg = self.palette().color(QPalette.WindowText)
        painter.setPen(fg)
        painter.drawText(5, chart_top + 14, f"{max_val:.1f} {self.unit}" if self.unit == "GB" else f"{max_val:.0f}{self.unit}")
        painter.drawText(5, int(chart_top + chart_h - 5), f"0{self.unit}")

    def _draw_x_labels(self, painter, w, h, start_ts, span):
        """时间轴只画头、尾两个标签，且不带秒（如 '14:23'）。

        跨度极小（如 10s）时头尾会落在同一分钟，这时回退到带秒格式，
        避免两个标签完全相同无法区分。
        """
        painter.setFont(QFont("Microsoft YaHei", 10))
        fm = painter.fontMetrics()
        fg = self.palette().color(QPalette.WindowText)
        painter.setPen(fg)
        baseline = h - 6

        t0 = datetime.fromtimestamp(start_ts)
        t1 = datetime.fromtimestamp(start_ts + span)
        label0 = t0.strftime("%H:%M")
        label1 = t1.strftime("%H:%M")
        if label0 == label1:
            # 头尾同分钟：回退到带秒，保证两标签可区分
            label0 = t0.strftime("%H:%M:%S")
            label1 = t1.strftime("%H:%M:%S")

        # 左标签左对齐贴左边；右标签右对齐贴右边
        painter.drawText(2, baseline, label0)
        tw1 = fm.horizontalAdvance(label1)
        painter.drawText(int(w - tw1 - 2), baseline, label1)

    def _draw_span_label(self, painter, w, chart_top):
        """右上角绘制当前视图的时间跨度（'跨度 X'），垫底背景保证可读性。"""
        if not self.view_start or not self.view_end:
            return
        span = (self.view_end - self.view_start).total_seconds()
        text = "跨度 " + _fmt_duration(span)
        painter.setFont(QFont("Microsoft YaHei", 10))
        fm = painter.fontMetrics()
        tw = fm.horizontalAdvance(text)
        th = fm.height()
        pad = 4
        rx = w - tw - pad * 2
        ry = chart_top + 2
        rw = tw + pad * 2
        rh = th + pad
        bg = self.palette().color(QPalette.Base)
        painter.fillRect(int(rx), int(ry), int(rw), int(rh), bg)
        fg = self.palette().color(QPalette.WindowText)
        painter.setPen(fg)
        painter.drawText(int(rx + pad), int(ry + th - 2), text)

    def _draw_series(self, painter, segs, chart_top, chart_h, fill, alpha):
        c = self.line_color
        if fill:
            gradient = QLinearGradient(0, chart_top, 0, chart_top + chart_h)
            gradient.setColorAt(0, QColor(c.red(), c.green(), c.blue(), 120))
            gradient.setColorAt(1, QColor(c.red(), c.green(), c.blue(), 10))
            for seg in segs:
                if len(seg) < 1:
                    continue
                path = QPainterPath()
                path.moveTo(seg[0][1].x(), chart_top + chart_h)
                for _, p in seg:
                    path.lineTo(p)
                path.lineTo(seg[-1][1].x(), chart_top + chart_h)
                path.closeSubpath()
                painter.fillPath(path, QBrush(gradient))
            line_alpha = 255
        else:
            line_alpha = alpha

        line_pen = QPen(QColor(c.red(), c.green(), c.blue(), line_alpha))
        line_pen.setWidthF(1.4)
        painter.setPen(line_pen)
        for seg in segs:
            for i in range(len(seg) - 1):
                painter.drawLine(seg[i][1], seg[i + 1][1])

    def _dot(self, painter, x, y, color):
        """画一个小圆点（单数据点时的可见反馈）。"""
        r = 3.0
        painter.setBrush(QBrush(color))
        painter.setPen(Qt.NoPen)
        painter.drawEllipse(QPointF(x, y), r, r)
        painter.setPen(Qt.NoPen)

    def _draw_single_point(self, painter, visible, start_ts, span, chart_top,
                           chart_h, max_val, w):
        """可见数据仅 1 个时，画一个圆点（多序列模式画每个核各一个点）。"""
        c = self.line_color
        x = (visible[0]["ts"].timestamp() - start_ts) / span * w
        if self.multi_series and visible[0].get(self.series_key):
            pcl = visible[0][self.series_key] or []
            nseries = len(pcl)
            for k in range(nseries):
                val = pcl[k] if k < nseries else 0.0
                y = chart_top + chart_h - (val / max_val) * chart_h
                self._dot(painter, x, y,
                          QColor(c.red(), c.green(), c.blue(), 170))
        else:
            val = visible[0][self.value_key]
            y = chart_top + chart_h - (val / max_val) * chart_h
            self._dot(painter, x, y, c)

    @staticmethod
    def _interp_value(visible, ts, value_key):
        """在可见数据内对给定时间戳做线性插值，返回记录的资源值（不用鼠标 Y）。

        返回 None 表示无法取值（如视图内无任何数据）。
        """
        if not visible:
            return None
        t0 = visible[0]["ts"].timestamp()
        t1 = visible[-1]["ts"].timestamp()
        if ts <= t0:
            return visible[0][value_key]
        if ts >= t1:
            return visible[-1][value_key]
        # visible 已按时间升序；线性扫描定位左右相邻点
        for i in range(1, len(visible)):
            a = visible[i - 1]["ts"].timestamp()
            b = visible[i]["ts"].timestamp()
            if a <= ts <= b:
                va = visible[i - 1][value_key]
                vb = visible[i][value_key]
                if b == a:
                    return vb
                frac = (ts - a) / (b - a)
                return va + (vb - va) * frac
        return None

    def _draw_hover(self, painter, w, h, chart_top, chart_h, start_ts, span,
                    max_val, visible):
        """鼠标悬停时画竖向高亮线（十字线），并在浮层显示时间(X)与记录值(Y)。

        - 竖向线：随鼠标 x 移动，指示当前查看的时刻；
        - 数值：用记录数据在该时刻线性插值得到（跟随曲线，而非鼠标 y 位置）；
        - 浮层：时间 + 资源值，靠近鼠标上方显示。
        """
        if self._hover_x is None or self.view_start is None:
            return
        x = self._hover_x
        if x < 0 or x > w:
            return

        ts_at = start_ts + (x / w) * span
        val = self._interp_value(visible, ts_at, self.value_key)

        accent = self.line_color
        # 竖向高亮线（虚线，accent 色）
        vpen = QPen(QColor(accent.red(), accent.green(), accent.blue(), 190))
        vpen.setWidthF(1.0)
        vpen.setStyle(Qt.DashLine)
        painter.setPen(vpen)
        painter.drawLine(x, chart_top, x, chart_top + chart_h)

        # 横向线 + 圆点：用记录值定位（不用鼠标 y）
        if val is not None and max_val > 0:
            yv = chart_top + chart_h - (val / max_val) * chart_h
            hpen = QPen(QColor(accent.red(), accent.green(), accent.blue(), 150))
            hpen.setWidthF(1.0)
            hpen.setStyle(Qt.DashLine)
            painter.setPen(hpen)
            painter.drawLine(0, yv, w, yv)
            painter.setBrush(QBrush(accent))
            painter.setPen(Qt.NoPen)
            painter.drawEllipse(QPointF(x, yv), 3.5, 3.5)

        # 浮层提示框：时间 + 值
        t = datetime.fromtimestamp(ts_at)
        tstr = t.strftime("%H:%M:%S")
        if val is None:
            vstr = "—"
        elif self.unit == "GB":
            vstr = f"{val:.2f} GB"
        else:
            vstr = f"{val:.0f}{self.unit}"
        prefix = f"{self.name}  " if self.name else ""
        text = f"{prefix}{tstr}   {vstr}"

        painter.setFont(QFont("Microsoft YaHei", 10))
        fm = painter.fontMetrics()
        tw = fm.horizontalAdvance(text)
        th = fm.height()
        pad = 5
        box_w = tw + pad * 2
        box_h = th + pad
        # 浮层靠鼠标右侧；超出右边界则翻到左侧
        bx = x + 10
        if bx + box_w > w:
            bx = x - box_w - 10
        bx = max(2, min(w - box_w - 2, bx))
        by = chart_top + 4

        bg = self.palette().color(QPalette.Base)
        painter.fillRect(int(bx), int(by), int(box_w), int(box_h), bg)
        fg = self.palette().color(QPalette.WindowText)
        painter.setPen(fg)
        painter.drawText(int(bx + pad), int(by + th - 2), text)

    # ------------------------------------------------------------------
    def _cache_key(self, w, h):
        """缓存键：尺寸 / 缩放 / 模式 / 量程任一变化都需重建静态层。

        注意：不把 ``len(self.data)`` 纳入键——数据量增长（每秒 append 新点）
        不改变已渲染曲线的形状（新点落在视图右端之外，回看视图的子集切片
        天然不含它）。纳入反而会让“静止的回看视图”每帧因 data 增长而全量重绘，
        白白吃掉主线程时间、加重卡顿。跟随实时时由 view 时间戳变化触发重绘。
        """
        return (
            w, h, self.devicePixelRatio(),
            self.view_start.timestamp() if self.view_start is not None else None,
            self.view_end.timestamp() if self.view_end is not None else None,
            self.multi_series,
            None if self.max_value is None else round(self.max_value, 4),
        )

    def _render_cache(self, w, h, chart_top, chart_h, start_ts, span,
                      visible, max_val):
        """把“静态层”渲染到离屏位图并缓存：背景、网格、曲线、坐标轴标签。

        visible / max_val 为 None 表示“无数据 / 未初始化视图”分支（仅坐标轴）。
        悬停十字线不在本层绘制（由 paintEvent 在贴图后叠加），使鼠标滑动时
        只触发“贴缓存位图 + 画十字线”的极轻重绘，而非重画整条曲线。
        """
        dpr = self.devicePixelRatio()
        pm = QPixmap(int(w * dpr), int(h * dpr))
        pm.setDevicePixelRatio(dpr)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)

        pal = self.palette()
        bg = pal.color(QPalette.Base)
        fg = pal.color(QPalette.WindowText)
        p.fillRect(0, 0, w, h, bg)

        # 网格（颜色随主题在背景/前景间插值，保证深浅模式都可见）
        grid_color = _blend(bg, fg, 0.14)
        grid_pen = QPen(grid_color)
        grid_pen.setWidthF(0.5)
        p.setPen(grid_pen)
        for i in range(1, 5):
            y = chart_top + chart_h * i / 5
            p.drawLine(0, y, w, y)
        n_vlines = 10
        for i in range(1, n_vlines):
            x = w * i / n_vlines
            p.drawLine(x, chart_top, x, chart_top + chart_h)

        # 无数据 / 未初始化视图：仅坐标轴 + 跨度
        if visible is None:
            if self.view_start and self.view_end:
                self._draw_x_labels(
                    p, w, h, self.view_start.timestamp(),
                    (self.view_end - self.view_start).total_seconds(),
                )
            self._draw_y_labels(
                p, chart_top, chart_h,
                self.max_value if self.max_value is not None else 100.0,
            )
            self._draw_span_label(p, w, chart_top)
            p.end()
            self._cache = pm
            return

        self._draw_y_labels(p, chart_top, chart_h, max_val)

        if len(visible) == 0:
            # 视图内完全无数据（如回看历史空白区）：画时间轴 + 提示
            self._draw_x_labels(p, w, h, start_ts, span)
            p.setPen(fg)
            p.setFont(QFont("Microsoft YaHei", 11))
            p.drawText(10, int(chart_top + chart_h / 2),
                       "无数据（可拖动 / 缩放回看）")
            self._draw_span_label(p, w, chart_top)
            p.end()
            self._cache = pm
            return

        if len(visible) == 1:
            # 仅有一个采样点：画一个圆点，立即有可见反馈
            self._draw_single_point(p, visible, start_ts, span, chart_top,
                                    chart_h, max_val, w)
            self._draw_x_labels(p, w, h, start_ts, span)
            self._draw_span_label(p, w, chart_top)
            p.end()
            self._cache = pm
            return

        # 多序列（逐逻辑处理器）或单序列；点数过多时按像素列平均值抽稀，
        # 绘制次数恒定 ≤ ~w，与缩放跨度无关（避免 24h 视图下数万次 drawLine）。
        if self.multi_series and visible[0].get(self.series_key):
            nseries = len(visible[0][self.series_key])
            for k in range(nseries):
                segs = self._build_segs(
                    visible, start_ts, span, w, chart_top, chart_h, max_val,
                    lambda d, k=k, nseries=nseries: (
                        ((d.get(self.series_key) or [0.0] * nseries)[k])
                        if k < len(d.get(self.series_key) or []) else 0.0
                    ),
                    self.gap_seconds, fill=False,
                )
                # 多序列只画线（半透明），不填充，避免大量曲线堆叠糊成一片
                self._draw_series(p, segs, chart_top, chart_h,
                                  fill=False, alpha=170)
        else:
            segs = self._build_segs(
                visible, start_ts, span, w, chart_top, chart_h, max_val,
                lambda d: d[self.value_key], self.gap_seconds, fill=True,
            )
            self._draw_series(p, segs, chart_top, chart_h,
                              fill=True, alpha=255)

        self._draw_x_labels(p, w, h, start_ts, span)
        self._draw_span_label(p, w, chart_top)
        p.end()
        self._cache = pm

    def paintEvent(self, event):
        w, h = self.width(), self.height()
        chart_top = 8
        chart_h = h - chart_top - 28

        # 没有数据 / 还没初始化视图：画坐标轴即可（无悬停浮层），仍走缓存
        if not self.data or not self.view_start or not self.view_end:
            key = self._cache_key(w, h)
            if self._cache is None or self._cache_key_prev != key:
                self._render_cache(w, h, chart_top, chart_h, None, None, None, None)
                self._cache_key_prev = key
            QPainter(self).drawPixmap(0, 0, self._cache)
            return

        start_ts = self.view_start.timestamp()
        span = (self.view_end - self.view_start).total_seconds()

        # 用二分定位可见区间，避免每次重绘都线性扫描全部历史点
        # （24h 满负载约 8.6 万点，缩到 24h 时老写法每帧都扫一遍）。
        if self._ts_list:
            i0 = bisect.bisect_left(self._ts_list, start_ts)
            i1 = bisect.bisect_right(self._ts_list, self.view_end.timestamp())
            visible = self.data[i0:i1]
        else:
            visible = [
                d
                for d in self.data
                if self.view_start <= d["ts"] <= self.view_end
            ]

        # Y 轴范围（内存图 max_value 固定为物理内存总量；CPU 固定 100）
        if self.max_value is not None:
            max_val = self.max_value
        elif visible:
            max_val = max(d[self.value_key] for d in visible) * 1.1
        else:
            max_val = 1.0
        if max_val <= 0:
            max_val = 1.0

        # 静态层（背景/网格/曲线/坐标轴）仅在键变化时重建并缓存到位图；
        # 鼠标滑动只把位图贴到画布，再叠加十字线浮层，开销极低。
        key = self._cache_key(w, h)
        if self._cache is None or self._cache_key_prev != key:
            self._render_cache(w, h, chart_top, chart_h, start_ts, span,
                               visible, max_val)
            self._cache_key_prev = key

        painter = QPainter(self)
        painter.drawPixmap(0, 0, self._cache)

        # 悬停读数浮层最后画，盖在最上层（不进入缓存）
        self._draw_hover(painter, w, h, chart_top, chart_h, start_ts, span,
                         max_val, visible)
