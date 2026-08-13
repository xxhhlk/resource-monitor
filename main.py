"""
资源监视器主窗口。
类似 SVP 性能监视器，仅保留 CPU / 内存两块波形图。
- 自适应系统深浅色主题
- CPU 标题可点击切换“总体利用率 / 逐逻辑处理器”
- 内存 Y 轴最大值固定为物理内存总量
"""
import json
import os
import sys
from datetime import datetime, timedelta

from PySide6.QtCore import Qt, QObject, QTimer, Signal, QPointF
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtGui import (
    QAction,
    QBrush,
    QColor,
    QFont,
    QIcon,
    QPalette,
    QPainter,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QApplication,
    QAbstractItemView,
    QComboBox,
    QHeaderView,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QPushButton,
    QSizePolicy,
    QSystemTrayIcon,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from chart_widget import ChartWidget, _fmt_duration
from collector import ResourceCollector

# 用户偏好持久化（视图跨度 + 进程快照间隔），存于项目目录
CONFIG_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "resource_monitor_config.json"
)

# 单实例用：命名互斥量（崩溃时 OS 自动释放，避免僵尸误判）+ 本地套接字（激活已有窗口）
try:
    import win32api
    import win32event
    import winerror
    _HAS_WIN32 = True
except Exception:  # noqa: BLE001
    _HAS_WIN32 = False


class SingleInstance(QObject):
    """单实例守卫。

    - Windows：用命名互斥量判断“是否已有活实例”（崩溃时 OS 自动释放，不会把
      崩溃残留误判为运行中）；检测到已有实例则通过本地套接字给它发 'show' 命令，
      由已有实例自己在进程内恢复窗口（绕开跨进程 SetForegroundWindow 限制）。
    - 非 Windows：退回纯 QLocalServer 探测（靠 removeServer 清残留）。
    重复启动时本进程置 already_running=True 后由调用方直接退出。
    """

    show_requested = Signal()
    SERVER_NAME = "ResourceMonitor.LocalServer.v1"
    MUTEX_NAME = "Local\\ResourceMonitor.SingleInstance.v1"

    def __init__(self, parent=None):
        super().__init__(parent)
        self.already_running = False
        self._mutex = None
        self._server = None

        if _HAS_WIN32:
            # 命名互斥量：已存在同名则另一实例在运行
            self._mutex = win32event.CreateMutex(None, False, self.MUTEX_NAME)
            if win32api.GetLastError() == winerror.ERROR_ALREADY_EXISTS:
                self.already_running = True
                self._signal_existing()
                return
        else:
            # 非 Windows：连接已有服务端探测（同样泵事件确保数据写出）
            probe = QLocalSocket()
            probe.connectToServer(self.SERVER_NAME)
            if probe.waitForConnected(300):
                self.already_running = True
                probe.write(b"show")
                app = QApplication.instance()
                if app is not None:
                    for _ in range(100):
                        app.processEvents()
                        if probe.bytesToWrite() == 0:
                            break
                probe.disconnectFromServer()
                return

        # 本实例作为服务端，接收“show”激活命令
        self._server = QLocalServer(self)
        self._server.removeServer(self.SERVER_NAME)  # 清掉潜在残留
        self._server.listen(self.SERVER_NAME)
        self._server.newConnection.connect(self._on_new_connection)

    def _signal_existing(self):
        """给已有实例发 'show'，请它把窗口恢复到前台。

        注意：本进程是“第二个实例”，尚未进入事件循环、即将退出。Qt 的本地
        套接字写是异步的，若不手动泵事件，数据可能还没真正发到管道进程就退出了。
        这里用 QApplication.instance() 的事件循环泵几下，确保 'show' 写完后才断开。
        """
        app = QApplication.instance()
        sock = QLocalSocket()
        sock.connectToServer(self.SERVER_NAME)
        if not sock.waitForConnected(500):
            return
        sock.write(b"show")
        if app is not None:
            for _ in range(100):
                app.processEvents()
                if sock.bytesToWrite() == 0:
                    break
        sock.disconnectFromServer()

    def _on_new_connection(self):
        sock = self._server.nextPendingConnection()
        try:
            if sock.waitForReadyRead(500):
                if bytes(sock.readAll()) == b"show":
                    self.show_requested.emit()
        finally:
            sock.disconnectFromServer()


def detect_dark() -> bool:
    """检测系统是否使用深色模式（Qt 6.5+ 优先，失败回退 Windows 注册表）。"""
    try:
        from PySide6.QtGui import QGuiApplication
        hs = QGuiApplication.styleHints()
        scheme = hs.colorScheme()
        if scheme == Qt.ColorScheme.Light:
            return False
        if scheme == Qt.ColorScheme.Dark:
            return True
    except Exception:
        pass
    # Windows 注册表：AppsUseLightTheme=0 表示深色
    try:
        import winreg
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        ) as k:
            if winreg.QueryValueEx(k, "AppsUseLightTheme")[0] == 0:
                return True
            return False
    except Exception:
        pass
    return True  # 默认深色


def build_palette(is_dark: bool) -> QPalette:
    pal = QPalette()
    if is_dark:
        pal.setColor(QPalette.Window, QColor(28, 28, 36))
        pal.setColor(QPalette.WindowText, QColor(220, 220, 220))
        pal.setColor(QPalette.Base, QColor(18, 18, 24))
        pal.setColor(QPalette.AlternateBase, QColor(40, 40, 50))
        pal.setColor(QPalette.Text, QColor(220, 220, 220))
        pal.setColor(QPalette.Button, QColor(50, 50, 62))
        pal.setColor(QPalette.ButtonText, QColor(220, 220, 220))
    else:
        pal.setColor(QPalette.Window, QColor(240, 240, 243))
        pal.setColor(QPalette.WindowText, QColor(24, 24, 28))
        pal.setColor(QPalette.Base, QColor(255, 255, 255))
        pal.setColor(QPalette.AlternateBase, QColor(247, 247, 250))
        pal.setColor(QPalette.Text, QColor(24, 24, 28))
        pal.setColor(QPalette.Button, QColor(225, 225, 230))
        pal.setColor(QPalette.ButtonText, QColor(24, 24, 28))
    return pal


class ClickableLabel(QLabel):
    """可点击的标签（鼠标手型 + 左键 clicked 信号）。"""

    clicked = Signal()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.setCursor(Qt.PointingHandCursor)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)


class MainWindow(QMainWindow):
    def __init__(self, is_dark: bool):
        super().__init__()
        self.is_dark = is_dark
        self.setWindowTitle("资源监视器")
        self.resize(1100, 720)

        # 加载持久化配置（视图跨度 + 进程快照间隔）
        self.config = self._load_config()
        self._pending_span = None
        self._span_save_timer = QTimer(self)
        self._span_save_timer.setSingleShot(True)
        self._span_save_timer.setInterval(500)
        self._span_save_timer.timeout.connect(self._save_span)

        # 深浅色对应的强调色（保证与背景对比度）
        if is_dark:
            self.cpu_accent = QColor(78, 205, 196)    # 青
            self.mem_accent = QColor(255, 107, 157)   # 粉
            self.hint_color = "#9a9a9a"
            btn = dict(bg="#3a3a4a", border="#555", text="#eee", hover="#4a4a5e")
        else:
            self.cpu_accent = QColor(0, 150, 140)     # 深青（白底对比度足够）
            self.mem_accent = QColor(200, 30, 110)    # 深粉
            self.hint_color = "#555555"
            btn = dict(bg="#e2e2e8", border="#bbb", text="#222", hover="#d2d2da")

        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        layout.setSpacing(6)
        layout.setContentsMargins(12, 8, 12, 8)

        # ---------------- CPU 区域 ----------------
        cpu_header = QHBoxLayout()
        self.cpu_title = ClickableLabel("CPU  总体利用率")
        self.cpu_title.setFont(QFont("Microsoft YaHei", 14, QFont.Bold))
        self.cpu_title.setStyleSheet(f"color: {self.cpu_accent.name()};")
        self.cpu_title.setToolTip("点击在“总体利用率 / 逻辑处理器”之间切换")

        self.cpu_info = QLabel("使用率：0%   主频：0.0 GHz")
        self.cpu_info.setFont(QFont("Microsoft YaHei", 12))
        self.cpu_info.setStyleSheet(f"color: {self.cpu_accent.name()};")
        self.cpu_info.setAlignment(Qt.AlignRight | Qt.AlignVCenter)

        cpu_header.addWidget(self.cpu_title)
        cpu_header.addStretch()
        cpu_header.addWidget(self.cpu_info)
        layout.addLayout(cpu_header)

        self.cpu_chart = ChartWidget(
            value_key="cpu_pct",
            max_value=100.0,
            unit="%",
            line_color=self.cpu_accent,
            name="CPU",
        )
        self.cpu_chart.setMinimumHeight(120)
        self.cpu_chart.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        layout.addWidget(self.cpu_chart)

        # ---------------- 内存区域 ----------------
        mem_header = QHBoxLayout()
        mem_title = QLabel("内存")
        mem_title.setFont(QFont("Microsoft YaHei", 14, QFont.Bold))
        mem_title.setStyleSheet(f"color: {self.mem_accent.name()};")

        self.mem_info = QLabel("总占用：0.0 GB / 0.0 GB")
        self.mem_info.setFont(QFont("Microsoft YaHei", 12))
        self.mem_info.setStyleSheet(f"color: {self.mem_accent.name()};")
        self.mem_info.setAlignment(Qt.AlignRight | Qt.AlignVCenter)

        mem_header.addWidget(mem_title)
        mem_header.addStretch()
        mem_header.addWidget(self.mem_info)
        layout.addLayout(mem_header)

        self.mem_chart = ChartWidget(
            value_key="mem_used_gb",
            max_value=None,  # 运行时设为物理内存总量
            unit="GB",
            line_color=self.mem_accent,
            name="内存",
        )
        self.mem_chart.setMinimumHeight(120)
        self.mem_chart.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        layout.addWidget(self.mem_chart)

        # ---------------- 进程占用 Top5 ----------------
        proc_header = QHBoxLayout()
        proc_title = QLabel("进程占用 Top 5（快照时刻，同名合并）")
        proc_title.setFont(QFont("Microsoft YaHei", 12, QFont.Bold))
        proc_title.setStyleSheet(f"color: {self.mem_accent.name()};")

        self.proc_time_label = QLabel("实时")
        self.proc_time_label.setFont(QFont("Microsoft YaHei", 10))
        self.proc_time_label.setStyleSheet(f"color: {self.hint_color};")
        self.proc_time_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)

        proc_header.addWidget(proc_title)
        proc_header.addStretch()
        proc_header.addWidget(self.proc_time_label)
        layout.addLayout(proc_header)

        self.proc_table = QTableWidget(5, 3)
        self.proc_table.setHorizontalHeaderLabels(["#", "进程", "CPU%"])
        self.proc_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.proc_table.setSelectionMode(QAbstractItemView.NoSelection)
        self.proc_table.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.proc_table.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.proc_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Fixed)
        self.proc_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.proc_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Fixed)
        self.proc_table.setColumnWidth(0, 28)
        self.proc_table.setColumnWidth(2, 70)
        self.proc_table.setFixedHeight(5 * 24 + 28)  # 5 行 + 表头
        layout.addWidget(self.proc_table)

        # ---------------- 底部控制 ----------------
        controls = QHBoxLayout()
        hint = QLabel("滚轮缩放时间轴，左键拖动回看，点击 CPU 标题切换总体/逻辑处理器")
        hint.setFont(QFont("Microsoft YaHei", 10))
        hint.setStyleSheet(f"color: {self.hint_color};")

        self.record_span_label = QLabel("记录 0")
        self.record_span_label.setFont(QFont("Microsoft YaHei", 10))
        self.record_span_label.setStyleSheet(f"color: {self.hint_color};")

        self.btn_now = QPushButton("回到现在")
        self.btn_now.setStyleSheet(
            f"QPushButton {{ padding: 6px 18px; background: {btn['bg']}; "
            f"border: 1px solid {btn['border']}; border-radius: 4px; "
            f"color: {btn['text']}; }}"
            f"QPushButton:hover {{ background: {btn['hover']}; }}"
        )
        self.btn_now.clicked.connect(self.jump_to_now)

        controls.addWidget(hint)
        controls.addStretch()
        # 进程快照间隔可调（实时生效）
        snap_label = QLabel("进程快照")
        snap_label.setFont(QFont("Microsoft YaHei", 10))
        snap_label.setStyleSheet(f"color: {self.hint_color};")
        self.snap_combo = QComboBox()
        self.snap_combo.addItems(["3 秒", "5 秒", "10 秒"])
        self.snap_combo.setCurrentText(f"{self.config['proc_snapshot_interval']} 秒")
        self.snap_combo.setStyleSheet(
            f"QComboBox {{ padding: 2px 8px; background: {btn['bg']}; "
            f"border: 1px solid {btn['border']}; border-radius: 4px; "
            f"color: {btn['text']}; }}"
        )
        self.snap_combo.currentTextChanged.connect(self.on_snap_interval_changed)
        controls.addWidget(snap_label)
        controls.addWidget(self.snap_combo)
        controls.addWidget(self.record_span_label)
        controls.addWidget(self.btn_now)
        layout.addLayout(controls)

        # ---------------- 数据采集 ----------------
        self.cpu_multi = False
        self._syncing = False  # 防止 CPU/内存视图同步时信号互相触发形成死循环
        self.collector = ResourceCollector(
            proc_snapshot_interval=self.config["proc_snapshot_interval"]
        )
        self.collector.new_data.connect(self.on_new_data)
        self.collector.start()

        # 初始化视图
        QTimer.singleShot(100, self.init_view)

        # 每秒刷新一次文本标签
        self.info_timer = QTimer(self)
        self.info_timer.timeout.connect(self.update_info)
        self.info_timer.start(1000)

        # 点击 CPU 标题切换模式
        self.cpu_title.clicked.connect(self.toggle_cpu_mode)

        # CPU / 内存视图联动：任一张图缩放/拖动都镜像到另一张（跨度+位置同步）
        self.cpu_chart.viewChanged.connect(
            lambda s, e: self._sync_view(self.cpu_chart, s, e)
        )
        self.mem_chart.viewChanged.connect(
            lambda s, e: self._sync_view(self.mem_chart, s, e)
        )

        # 菜单栏：把退出、回到现在、CPU 模式切换等常用操作入口集中到主界面顶部
        self._setup_menu()

        # 系统托盘：关闭窗口时最小化到右下角托盘而非退出，后台继续采集
        self._really_quit = False
        self._setup_tray()

    DEFAULT_WINDOW_MINUTES = 1

    def _calc_view_range(
        self, end_ts: datetime, preferred_window: timedelta = timedelta(minutes=1)
    ) -> tuple[datetime, datetime]:
        """给定视图结束时间，返回 [end_ts - preferred_window, end_ts]。"""
        return end_ts - preferred_window, end_ts

    def _sync_view(self, source, start, end):
        """把 source 当前视图镜像到另一张图（CPU↔内存 跨度与位置同步）。

        _syncing 锁防止：A 图变化 -> 设置 B 图 -> B 图发 viewChanged ->
        又来设置 A 图 的无限级联。镜像目标时用 emit=False 不广播。
        """
        if self._syncing:
            return
        self._syncing = True
        try:
            target = self.mem_chart if source is self.cpu_chart else self.cpu_chart
            target.follow_live = source.follow_live
            target.set_view_range(start, end, emit=False)
            # 进程 Top5 面板随视图联动：实时显示最新快照，回看显示该时刻快照
            if source.follow_live:
                self.update_proc_top_panel()
            else:
                # 回看模式：进程占用表以图表“最右端”时间（最新可见时刻）为准，
                # 而不是最左端——拖动/缩放时最右端才是用户当前定位到的时刻。
                self.update_proc_top_panel(
                    rows=self.collector.query_proc_top(end),
                    around_ts=end,
                )
            # 记录当前视图跨度，便于下次启动恢复（防抖后写入文件）
            if source.view_start is not None and source.view_end is not None:
                sp = (source.view_end - source.view_start).total_seconds()
                self._pending_span = max(10.0, min(24 * 3600.0, sp))
                self._span_save_timer.start(500)
        finally:
            self._syncing = False

    def init_view(self):
        self.cpu_chart.set_data(list(self.collector.data))
        self.mem_chart.set_data(list(self.collector.data))

        # 启动即对准“现在”并跟随实时数据：follow_live=True 后，每个新采样点
        # 都会把视图右端贴到最新点（即便“上次运行→本次启动”之间有大段历史空白
        # 也照常跳到新数据，不会像旧的 <3s 启发式那样卡在空白区）。
        self.cpu_chart.follow_live = True
        self.mem_chart.follow_live = True
        end = datetime.now()
        span = self.config.get("view_span_seconds") or (self.DEFAULT_WINDOW_MINUTES * 60)
        start = end - timedelta(seconds=span)
        self.cpu_chart.set_view_range(start, end, emit=False)
        self.mem_chart.set_view_range(start, end, emit=False)
        self.update_proc_top_panel()  # 初始化 Top5 面板

    def on_new_data(self, point: dict):
        # 直接传采集器的 deque 给图表；set_data 内部会 list() 转换
        # （deque 不支持切片，必须转 list）。list() 只拷贝指针，耗时微秒级。
        data = self.collector.data
        self.cpu_chart.set_data(data)
        self.mem_chart.set_data(data)

        # 视图跟随：follow_live 的图把右端贴到最新采样点（自动滚动到现在）。
        # 用显式 follow_live 取代旧的“视图尾与 now 差 <3 秒”启发式——旧逻辑在
        # “上次运行→本次启动”存在大段历史空白、且首采样晚于视图初始化>3 秒时，
        # 会永久卡在空白区看不到曲线，只能靠滚轮/拖动强制重定位才恢复。
        for chart in (self.cpu_chart, self.mem_chart):
            if chart.view_end is None or chart.follow_live:
                if chart.view_end is not None:
                    span = (chart.view_end - chart.view_start).total_seconds()
                else:
                    span = self.DEFAULT_WINDOW_MINUTES * 60
                new_start = point["ts"] - timedelta(seconds=span)
                chart.set_view_range(new_start, point["ts"], emit=False)

        self.update_info()
        if self.cpu_chart.follow_live:
            self.update_proc_top_panel()

    def toggle_cpu_mode(self):
        self.cpu_multi = not self.cpu_multi
        self.cpu_chart.multi_series = self.cpu_multi
        n = self.collector.n_cores
        if self.cpu_multi:
            self.cpu_title.setText(f"CPU  逻辑处理器 ({n})")
        else:
            self.cpu_title.setText("CPU  总体利用率")
        self.cpu_chart.update()
        self.update_info()

    def update_info(self):
        if not self.collector.data:
            return
        latest = self.collector.data[-1]

        # 内存 Y 轴最大值固定为物理内存总量
        self.mem_chart.max_value = latest["mem_total_gb"]

        if self.cpu_multi:
            pcl = latest.get("cpu_per_core") or []
            avg = (sum(pcl) / len(pcl)) if pcl else latest["cpu_pct"]
            self.cpu_info.setText(
                f"{self.collector.n_cores} 核 · 平均 {avg:.0f}%   "
                f"主频 {latest['freq_mhz'] / 1000:.1f} GHz"
            )
        else:
            self.cpu_info.setText(
                f"使用率：{latest['cpu_pct']:.0f}%   主频：{latest['freq_mhz'] / 1000:.1f} GHz"
            )

        self.mem_info.setText(
            f"总占用：{latest['mem_used_gb']:.1f} GB / {latest['mem_total_gb']:.1f} GB"
        )

        # 从头到尾（最早采样到最新采样）的总记录时长
        if len(self.collector.data) >= 2:
            total = (
                self.collector.data[-1]["ts"] - self.collector.data[0]["ts"]
            ).total_seconds()
            self.record_span_label.setText("记录 " + _fmt_duration(total))

    def update_proc_top_panel(self, rows=None, around_ts=None):
        """刷新进程占用 Top5 表。

        - rows 为 None：用 collector.latest_proc_top（实时最新快照），时间标签“实时”。
        - rows 提供（回溯）：显示 around_ts 时刻附近快照，标签含具体时间。
        """
        if rows is None:
            rows = self.collector.latest_proc_top
            self.proc_time_label.setText("实时")
        else:
            # 回看：显示以图表最右端时间为准的快照时刻（视图右端 = 当前定位时刻）
            self.proc_time_label.setText(
                (around_ts or datetime.now()).strftime("%H:%M:%S") + "  回看(右端)"
            )

        # 先清空 5 行，再填充
        for i in range(5):
            self.proc_table.setItem(i, 0, QTableWidgetItem(""))
            self.proc_table.setItem(i, 1, QTableWidgetItem(""))
            self.proc_table.setItem(i, 2, QTableWidgetItem(""))
        for r in rows:
            i = r["rank"] - 1
            if 0 <= i < 5:
                self.proc_table.setItem(i, 0, QTableWidgetItem(str(r["rank"])))
                suffix = f"  ×{r['n']}" if r.get("n", 1) > 1 else ""
                self.proc_table.setItem(i, 1, QTableWidgetItem(r["name"] + suffix))
                self.proc_table.setItem(i, 2, QTableWidgetItem(f"{r['cpu_pct']:.1f}"))

    def on_snap_interval_changed(self, text: str):
        """进程快照间隔下拉框变化：解析秒数、实时通知采集器并持久化。"""
        try:
            sec = int(str(text).split()[0])
        except Exception:
            return
        self.collector.set_proc_snapshot_interval(sec)
        self.config["proc_snapshot_interval"] = sec
        self._save_config()

    def _save_span(self):
        """防抖回调：把待保存的视图跨度写入配置文件。"""
        sp = getattr(self, "_pending_span", None)
        if sp is None:
            return
        self.config["view_span_seconds"] = sp
        self._save_config()

    def _load_config(self):
        """读取配置文件，返回带默认值与合法性校验的配置字典。"""
        default_span = float(self.DEFAULT_WINDOW_MINUTES * 60)
        cfg = {
            "proc_snapshot_interval": ResourceCollector.PROC_SNAPSHOT_INTERVAL,
            "view_span_seconds": default_span,
        }
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                for k in cfg:
                    if k in data:
                        cfg[k] = data[k]
        except Exception:
            pass
        # 合法性校验 + 钳制到有效范围
        try:
            cfg["proc_snapshot_interval"] = max(1, int(cfg["proc_snapshot_interval"]))
        except Exception:
            cfg["proc_snapshot_interval"] = ResourceCollector.PROC_SNAPSHOT_INTERVAL
        try:
            cfg["view_span_seconds"] = max(
                10.0, min(24 * 3600.0, float(cfg["view_span_seconds"]))
            )
        except Exception:
            cfg["view_span_seconds"] = default_span
        return cfg

    def _save_config(self):
        """把当前配置写回项目目录下的 JSON 文件。"""
        try:
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(self.config, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def jump_to_now(self):
        # “回到现在”：仅把视图平移到当前时刻，保持各自当前跨度不变，并恢复跟随
        end = datetime.now()
        for chart in (self.cpu_chart, self.mem_chart):
            chart.follow_live = True
            if chart.view_start is not None and chart.view_end is not None:
                span = (chart.view_end - chart.view_start).total_seconds()
                start = end - timedelta(seconds=span)
            else:
                # 视图尚未初始化时退回默认 1 分钟窗口
                start, _ = self._calc_view_range(end)
            chart.set_view_range(start, end, emit=False)

    def _build_tray_icon(self) -> QIcon:
        """动态生成一个简单图标（CPU 青线 + 内存粉线的小波形），避免依赖外部文件。"""
        pm = QPixmap(32, 32)
        pm.fill(QColor(28, 28, 36))
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        # CPU（青）折线
        p.setPen(QPen(self.cpu_accent, 2))
        p.drawPolyline(
            [QPointF(4, 22), QPointF(12, 9), QPointF(20, 17), QPointF(28, 6)]
        )
        # 内存（粉）折线
        p.setPen(QPen(self.mem_accent, 2))
        p.drawPolyline(
            [QPointF(4, 26), QPointF(12, 20), QPointF(20, 24), QPointF(28, 14)]
        )
        p.end()
        return QIcon(pm)

    def _setup_menu(self):
        """主界面顶部菜单栏。

        - 「文件」→ 退出（Ctrl+Q）：直接真正退出（区别于点窗口 X 隐藏到托盘）。
        - 「视图」→ 回到现在 / 切换 CPU 模式：与底部按钮、CPU 标题点击同效，
          集中到菜单方便键盘与鼠标操作。
        """
        bar = self.menuBar()

        file_menu = bar.addMenu("文件(&F)")
        act_quit = QAction("退出(&Q)", self)
        act_quit.setShortcut("Ctrl+Q")
        act_quit.triggered.connect(self._quit)
        file_menu.addAction(act_quit)

        view_menu = bar.addMenu("视图(&V)")
        act_now = QAction("回到现在(&N)", self)
        act_now.triggered.connect(self.jump_to_now)
        view_menu.addAction(act_now)
        act_mode = QAction("切换 CPU 模式（总体/逻辑处理器）(&C)", self)
        act_mode.triggered.connect(self.toggle_cpu_mode)
        view_menu.addAction(act_mode)

    def _setup_tray(self):
        self.tray = QSystemTrayIcon(self)
        self.tray.setIcon(self._build_tray_icon())
        self.tray.setToolTip("资源监视器")

        menu = QMenu(self)
        act_show = QAction("显示窗口", self)
        act_show.triggered.connect(self._restore)
        act_quit = QAction("退出", self)
        act_quit.triggered.connect(self._quit)
        menu.addAction(act_show)
        menu.addAction(act_quit)
        self.tray.setContextMenu(menu)

        # 单击/双击托盘图标：恢复窗口
        self.tray.activated.connect(self._on_tray_activate)
        self.tray.show()

    def _on_tray_activate(self, reason):
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self._restore()

    def _restore(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _quit(self):
        # 幂等：重复点击“退出”不会重复执行清理
        if self._really_quit:
            return
        self._really_quit = True
        self._perform_quit()

    def _perform_quit(self):
        # 直接停掉采集线程并隐藏托盘，再退出事件循环。
        # 不再依赖 closeEvent 的分支判断（X 关闭按钮走“隐藏到托盘”），
        # 确保“退出”一定生效，规避个别平台下菜单/托盘触发退出后窗口未真正关闭的怪象。
        try:
            self.collector.stop()
        except Exception:
            pass
        try:
            if getattr(self, "tray", None) is not None:
                self.tray.hide()
        except Exception:
            pass
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def closeEvent(self, event):
        # 非真正退出（点窗口关闭按钮）时：最小化到托盘，后台继续采集
        if not self._really_quit:
            event.ignore()
            self.hide()
            # 注意：最小化到托盘时不再弹通知气泡（用户要求静默最小化）
            return
        self.collector.stop()
        self.collector.wait(1500)
        self.tray.hide()
        event.accept()


def main():
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    # 关闭窗口只是隐藏到托盘（由 closeEvent 处理），不让最后一个窗口关闭就退出
    app.setQuitOnLastWindowClosed(False)

    # 单实例：重复启动时把已有窗口激活到前台，本进程直接退出
    single = SingleInstance()
    if single.already_running:
        sys.exit(0)

    is_dark = detect_dark()
    app.setPalette(build_palette(is_dark))

    window = MainWindow(is_dark)
    # 收到“激活”命令（其他实例发来的）时恢复窗口（含从托盘恢复）
    single.show_requested.connect(window._restore)
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
