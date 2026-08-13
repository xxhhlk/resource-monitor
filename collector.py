"""
后台采集 CPU / 内存数据，写入 SQLite 持久化。

每秒一个采样点，保留最近 24 小时（约 86400 个点），程序重启后可回看。
"""
import json
import os
import sqlite3
import sys
import time
from collections import deque
from datetime import datetime

import psutil
from PySide6.QtCore import QThread, Signal


DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "resource_history.db")
MAX_AGE_SECONDS = 24 * 3600

# Windows 内核级伪进程（不代表真实用户负载），从进程占用排名中排除，
# 否则 System Idle Process 会以 ~95% 永远占据榜首、System 也会误导。
_PROC_EXCLUDE_NAMES = {"System Idle Process", "System"}

# NtQuerySystemInformation 缓冲区及函数签名只初始化一次（模块级缓存）
_ntdll = None
_ntqi_initialized = False


def _init_ntdll():
    """延迟初始化 NtQuerySystemInformation 的函数签名（仅 Windows，首次调用时）。"""
    global _ntdll, _ntqi_initialized
    if _ntqi_initialized:
        return
    _ntqi_initialized = True
    if not sys.platform.startswith("win"):
        return
    try:
        import ctypes
        from ctypes import wintypes
        _ntdll = ctypes.windll.ntdll
        _ntdll.NtQuerySystemInformation.restype = wintypes.LONG
        _ntdll.NtQuerySystemInformation.argtypes = [
            wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG,
            ctypes.POINTER(wintypes.ULONG),
        ]
    except Exception:
        _ntdll = None


def _nt_query_all_processes():
    """用 NtQuerySystemInformation 一次系统调用获取全部进程的 PID、名称、CPU 时间。

    返回 ``{pid: (name, user_time_100ns, kernel_time_100ns)}``，失败返回 None。

    **为什么不用 psutil.process_iter + cpu_percent：**
    psutil 对每个进程调用 ``OpenProcess`` + ``GetProcessTimes``，在 700+ 进程的
    机器上需要 ~1300ms（且安全软件 hook OpenProcess 会让每次调用 ~2ms）。
    NtQuerySystemInformation 一次调用拿到所有进程信息，仅需 ~7ms（180 倍提速），
    从根本上消除了"进程快照线程执行 ~1.3s 持有 GIL 导致图表卡顿"的问题。

    x64 SYSTEM_PROCESS_INFORMATION 关键字段偏移：
      0:  NextEntryOffset (ULONG)
      40: UserTime        (LARGE_INTEGER, 100ns units)
      48: KernelTime      (LARGE_INTEGER, 100ns units)
      56: ImageName.Length (USHORT)
      64: ImageName.Buffer  (PWSTR, 指向缓冲区内嵌的字符串)
      80: UniqueProcessId   (HANDLE)  — 注意前面有 BasePriority(4B)+pad(4B)
    """
    _init_ntdll()
    if _ntdll is None:
        return None
    try:
        import ctypes
        from ctypes import wintypes

        buf_size = 2 * 1024 * 1024  # 2MB，足够 1000+ 进程
        buf = (ctypes.c_char * buf_size)()
        ret_len = wintypes.ULONG(0)
        status = _ntdll.NtQuerySystemInformation(
            5, buf, buf_size, ctypes.byref(ret_len))

        # STATUS_INFO_LENGTH_MISMATCH (0xC0000004): 缓冲区不够，按返回值扩容重试
        if status != 0 and (status & 0xFFFFFFFF) == 0xC0000004:
            buf_size = ret_len.value + 4096
            buf = (ctypes.c_char * buf_size)()
            status = _ntdll.NtQuerySystemInformation(
                5, buf, buf_size, ctypes.byref(ret_len))
        if status != 0:
            return None

        result = {}
        offset = 0
        while offset < ret_len.value:
            nxt = int.from_bytes(buf[offset:offset + 4], "little")
            user = int.from_bytes(
                buf[offset + 40:offset + 48], "little", signed=True)
            kern = int.from_bytes(
                buf[offset + 48:offset + 56], "little", signed=True)
            name_len = int.from_bytes(buf[offset + 56:offset + 58], "little")
            name_ptr = int.from_bytes(buf[offset + 64:offset + 72], "little")
            pid = int.from_bytes(buf[offset + 80:offset + 88], "little")

            name = ""
            if name_ptr and name_len > 0:
                try:
                    name = ctypes.wstring_at(name_ptr, name_len // 2)
                except Exception:
                    name = ""
            elif pid == 0:
                name = "System Idle Process"

            result[pid] = (name, user, kern)
            if nxt == 0:
                break
            offset += nxt
        return result
    except Exception:
        return None


class _WindowsFreq:
    """通过 WMI + PDH 读取实时 CPU 主频（MHz）。

    正确公式：实时频率 = 基准频率 × % Processor Performance / 100
    其中“基准频率”必须用 WMI ``Win32_Processor.CurrentClockSpeed``（额定基础
    频率，例如 2500MHz），**不能**用 PDH 的 ``Processor Frequency`` 计数器——
    后者在多款机型上返回更低的保守基准（如 2100MHz），会导致实时频率系统性
    偏低约 0.5GHz。这正是任务管理器“当前速度占基准速度百分比”的计算方式。

    - 基准频率（CurrentClockSpeed）只在启动时用 WMI 取一次并缓存（WMI 不可用时
      回退注册表 ~MHz，同样是额定基础频率）。
    - ``% Processor Performance`` 用 PDH 每秒采样（区间型计数器，需两次
      CollectQueryData 间隔足够），换算成实时频率。
    """

    def __init__(self):
        self.ok = False
        self._base_mhz = 0.0
        self._pdh = None
        self._query = None
        self._h_perf = None
        self._primed = False
        self._tried = False  # 是否已在子线程尝试初始化

    def _ensure_init(self):
        """在采集子线程首次调用时初始化 COM / WMI / PDH（COM 须在同一线程）。"""
        if self._tried:
            return
        self._tried = True
        try:
            import pythoncom
            import win32com.client
            import win32pdh
            pythoncom.CoInitialize()

            # 1) WMI 取基准频率（额定基础频率，固定）
            loc = win32com.client.Dispatch("WbemScripting.SWbemLocator")
            svc = loc.ConnectServer(".", r"root\cimv2")
            res = svc.ExecQuery("SELECT CurrentClockSpeed FROM Win32_Processor")
            for item in res:
                v = item.CurrentClockSpeed
                if v and v > 0:
                    self._base_mhz = float(v)
                    break

            # WMI 取不到时回退注册表 ~MHz（同样是额定基础频率）
            if self._base_mhz <= 0:
                import winreg
                with winreg.OpenKey(
                    winreg.HKEY_LOCAL_MACHINE,
                    r"HARDWARE\DESCRIPTION\System\CentralProcessor\0",
                ) as k:
                    self._base_mhz = float(winreg.QueryValueEx(k, "~MHz")[0])

            # 2) PDH 取 % Processor Performance（每秒实时）
            self._pdh = win32pdh
            self._query = win32pdh.OpenQuery()
            self._h_perf = win32pdh.AddCounter(
                self._query, r"\Processor Information(_Total)\% Processor Performance"
            )
            win32pdh.CollectQueryData(self._query)  # 预热

            if self._base_mhz > 0:
                self.ok = True
        except Exception:
            self.ok = False

    def read(self):
        self._ensure_init()
        if not self.ok or self._query is None or self._h_perf is None:
            return None
        pdh = self._pdh
        try:
            pdh.CollectQueryData(self._query)
        except Exception:
            return None

        # % Processor Performance 是区间型计数器：两次 CollectQueryData 之间需间隔
        # 约 1 秒才有可靠差值。为了不让“首个采样点”卡在等待里（否则整张图要延迟
        # 数秒才出数据），这里**不阻塞**采样线程——首次调用只做预热 CollectQueryData
        # 并返回 None（该次主频记为 0），下一次（自然落在约 1 秒后的下一个采样周期）
        # 再返回有效频率值。这样图表在拿到第一个数据后即可立即出现。
        if not self._primed:
            self._primed = True
            return None

        try:
            _, perf = pdh.GetFormattedCounterValue(self._h_perf, pdh.PDH_FMT_DOUBLE)
        except Exception:
            return None

        if not perf or perf <= 0 or self._base_mhz <= 0:
            return None

        # 实时频率 = 额定基础频率 × 性能百分比 / 100
        return self._base_mhz * (perf / 100.0)

    def close(self):
        try:
            if self._query is not None and self._pdh is not None:
                self._pdh.CloseQuery(self._query)
        except Exception:
            pass
        try:
            import pythoncom
            pythoncom.CoUninitialize()
        except Exception:
            pass


def read_cpu_freq_mhz(win_freq):
    """读取当前 CPU 实时主频（MHz）。

    Windows 下用 WMI 取额定基础频率作基准，再用 PDH ``% Processor Performance``
    折算实时频率（即任务管理器“当前速度占基准速度百分比”算法），最准；
    失败时回退 psutil / 注册表 ~MHz / /proc/cpuinfo（通常为固定值）。
    """
    if win_freq is not None and sys.platform.startswith("win"):
        v = win_freq.read()
        if v and v > 0:
            return float(v)

    try:
        f = psutil.cpu_freq()
        if f is not None and f.current and f.current > 0:
            return float(f.current)
    except Exception:
        pass

    if sys.platform.startswith("win"):
        try:
            import winreg
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"HARDWARE\DESCRIPTION\System\CentralProcessor\0",
            ) as k:
                return float(winreg.QueryValueEx(k, "~MHz")[0])
        except Exception:
            pass

    if sys.platform.startswith("linux"):
        try:
            with open("/proc/cpuinfo") as fh:
                for line in fh:
                    if "cpu MHz" in line:
                        return float(line.split(":")[1])
        except Exception:
            pass

    return 0.0


class ResourceCollector(QThread):
    """在独立线程中每秒采集一次系统资源，并持久化到 SQLite。"""

    new_data = Signal(dict)
    SAMPLE_INTERVAL = 1  # 秒
    PROC_SNAPSHOT_INTERVAL = 5  # 秒：进程占用排名快照间隔（降频，开销小）
    PROC_TOP_N = 5  # 只保留占用最高的前 N 个进程（同名合并）

    def __init__(self, db_path: str = DB_PATH, max_seconds: int = MAX_AGE_SECONDS,
                 proc_snapshot_interval: int = PROC_SNAPSHOT_INTERVAL):
        super().__init__()
        self.db_path = db_path
        self.max_seconds = max_seconds
        self.proc_snapshot_interval = proc_snapshot_interval

        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        # busy_timeout：写事务进行时读操作最多等待而非直接报错“database is locked”
        self.conn.execute("PRAGMA busy_timeout=1000")
        # WAL 模式：写变成追加到 WAL 文件（顺序写、fsync 代价小且稳定），
        # 避免默认 DELETE 模式下每秒 commit 的随机 fsync 抖动，从而稳定采样节奏。
        try:
            self.conn.execute("PRAGMA journal_mode=WAL")
        except Exception:
            pass
        # 独立的只读连接供 UI 线程回溯查询，避免与采集线程的写连接共用同一对象
        # （sqlite3 连接对象不支持跨线程并发安全使用；共用会在高频查询时偶发
        #  “SQLite objects created in a thread can only be used…”/ 数据库锁错误）。
        self.conn_ro = sqlite3.connect(db_path, check_same_thread=False)
        self.conn_ro.execute("PRAGMA busy_timeout=1000")
        self._init_db()
        self._cleanup_old()
        rows = self._load_recent()
        # deque 满了自动丢弃最旧数据，天然实现滚动窗口
        self.data: deque[dict] = deque(rows, maxlen=max_seconds)
        self.running = True
        self.n_cores = psutil.cpu_count(logical=True) or 1
        self._win_freq = _WindowsFreq() if sys.platform.startswith("win") else None

        # 进程占用排名快照：在独立线程 ProcSnapshotThread 里完成（枚举全部进程
        # 这件重活不进 1 秒级采样循环，避免拖慢 CPU/内存每秒采样与广播）。
        # 这里只保留最新一份供 UI 实时面板读取。
        self.latest_proc_top: list[dict] = []
        self.proc_thread = ProcSnapshotThread(self)

        # 待落库缓冲：采样点先入 deque（UI 实时读），按 5 秒批量写库，
        # 把 fsync 开销与每秒发射节奏解耦——即使某次写库偏慢也不影响图表刷新。
        self._pending: list[dict] = []
        # 进程快照线程算出的 TopN 行缓冲：交给采集主循环统一落库（共享主连接、
        # 单一写者），避免快照线程与采集线程各自 commit 同一库争夺 WAL 写锁。
        self._proc_top_pending: list[list[tuple]] = []

    def _init_db(self):
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS samples ("
            "ts REAL PRIMARY KEY, cpu_pct REAL, freq_mhz REAL, "
            "mem_used_gb REAL, mem_total_gb REAL)"
        )
        # 进程占用排名快照：每 PROC_SNAPSHOT_INTERVAL 秒一条，每条最多 PROC_TOP_N 行
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS proc_top ("
            "ts REAL, rank INTEGER, name TEXT, cpu_pct REAL, "
            "n INTEGER, pids TEXT, PRIMARY KEY (ts, rank))"
        )
        self.conn.commit()
        # 兼容旧库：新增逐逻辑处理器占用列（JSON 数组）。已存在则忽略。
        try:
            self.conn.execute("ALTER TABLE samples ADD COLUMN cpu_per_core TEXT")
            self.conn.commit()
        except sqlite3.OperationalError:
            pass

    def _load_recent(self):
        """载入最近 max_seconds 内的历史采样（重启后可回看）。"""
        cutoff = time.time() - self.max_seconds
        # 兼容旧库：可能没有 cpu_per_core 列
        try:
            rows = self.conn.execute(
                "SELECT ts, cpu_pct, freq_mhz, mem_used_gb, mem_total_gb, cpu_per_core "
                "FROM samples WHERE ts >= ? ORDER BY ts ASC",
                (cutoff,),
            ).fetchall()
            has_pc = True
        except sqlite3.OperationalError:
            rows = self.conn.execute(
                "SELECT ts, cpu_pct, freq_mhz, mem_used_gb, mem_total_gb "
                "FROM samples WHERE ts >= ? ORDER BY ts ASC",
                (cutoff,),
            ).fetchall()
            has_pc = False
        return [
            {
                "ts": datetime.fromtimestamp(r[0]),
                "cpu_pct": r[1],
                "freq_mhz": r[2],
                "mem_used_gb": r[3],
                "mem_total_gb": r[4],
                "cpu_per_core": (
                    json.loads(r[5]) if (has_pc and r[5]) else None
                ),
            }
            for r in rows
        ]

    def _cleanup_old(self):
        """删除超过保留期限的历史行，控制数据库体积。"""
        cutoff = time.time() - self.max_seconds
        self.conn.execute("DELETE FROM samples WHERE ts < ?", (cutoff,))
        self.conn.execute("DELETE FROM proc_top WHERE ts < ?", (cutoff,))
        self.conn.commit()

    def run(self) -> None:
        # 预热一次，让后续 cpu_percent 返回值更准确
        psutil.cpu_percent(interval=None, percpu=True)
        last_cleanup = time.time()
        last_commit = time.time()

        while self.running:
            # ---- 采集并广播：即使后续出错，这一步成功就能保证图表更新 ----
            try:
                ts = datetime.now()

                # 逐逻辑处理器占用；总体利用率取各核均值（与预热同口径，
                # 避免 interval=None 二次调用导致基线错乱）。
                cpu_per_core = psutil.cpu_percent(interval=None, percpu=True)
                cpu_pct = (
                    float(sum(cpu_per_core) / len(cpu_per_core))
                    if cpu_per_core
                    else 0.0
                )
                mem = psutil.virtual_memory()

                # 频率读取独立容错：即使 PDH/win32pdh 在任意时刻崩溃，
                # 也绝不影响 CPU%/内存采集与广播，图表照常更新。
                try:
                    freq_mhz = read_cpu_freq_mhz(self._win_freq)
                except Exception:  # noqa: BLE001
                    freq_mhz = 0.0
                if freq_mhz is None or freq_mhz <= 0:
                    freq_mhz = 0.0

                point = {
                    "ts": ts,
                    "cpu_pct": cpu_pct,
                    "cpu_per_core": [float(x) for x in cpu_per_core],
                    "freq_mhz": float(freq_mhz),
                    "mem_used_gb": mem.used / (1024 ** 3),
                    "mem_total_gb": mem.total / (1024 ** 3),
                }

                self.data.append(point)
                self.new_data.emit(point)
                self._pending.append(point)
            except Exception as exc:  # noqa: BLE001
                # 单点采样异常绝不能终止线程，否则图表停止更新
                import sys as _sys
                print(f"[collector] 采样异常（已跳过本次，继续运行）: {exc!r}",
                      file=_sys.stderr)

            # ---- 持久化：每 ~5 秒批量写一次，与每秒采样节奏解耦 ----
            # UI 读的是内存 deque，DB 仅为历史回看；配合 WAL 模式，批量 commit
            # 的 fsync 抖动不再影响每秒发射的均匀性，刷新间隔稳定。
            try:
                now = time.time()
                if self._pending and now - last_commit >= 5:
                    self.conn.executemany(
                        "INSERT OR REPLACE INTO samples "
                        "(ts, cpu_pct, freq_mhz, mem_used_gb, mem_total_gb, "
                        "cpu_per_core) "
                        "VALUES (?,?,?,?,?,?)",
                        [
                            (
                                p["ts"].timestamp(),
                                p["cpu_pct"],
                                p["freq_mhz"],
                                p["mem_used_gb"],
                                p["mem_total_gb"],
                                json.dumps(p.get("cpu_per_core")),
                            )
                            for p in self._pending
                        ],
                    )
                    self.conn.commit()
                    self._pending.clear()
                    last_commit = now

                    # 顺带把进程快照线程累积的 TopN 行同连接、同批次落库
                    # （单一写者，杜绝与快照线程各自 commit 的 WAL 写锁竞争）。
                    if self._proc_top_pending:
                        try:
                            flat = [
                                r
                                for rows in self._proc_top_pending
                                for r in rows
                            ]
                            self.conn.executemany(
                                "INSERT OR REPLACE INTO proc_top "
                                "(ts, rank, name, cpu_pct, n, pids) "
                                "VALUES (?,?,?,?,?,?)",
                                flat,
                            )
                            self.conn.commit()
                            self._proc_top_pending.clear()
                        except Exception:
                            self._proc_top_pending.clear()

                    if now - last_cleanup > 3600:  # 每小时清理一次
                        self._cleanup_old()
                        last_cleanup = now
            except Exception as exc:  # noqa: BLE001
                import sys as _sys
                print(f"[collector] 数据库写入异常（已忽略）: {exc!r}",
                      file=_sys.stderr)
                # 写入失败则丢弃缓冲，避免无限增长（数据已在 deque/UI 中）
                self._pending.clear()

            time.sleep(self.SAMPLE_INTERVAL)

    def query_proc_top(self, around_ts: datetime) -> list[dict]:
        """回溯：返回 around_ts 时刻附近（<=around）最近一次快照的 Top N。

        快照间隔 proc_snapshot_interval 秒，所以 around 附近总有 <=around 的一条；
        若 around 早于所有快照，则返回空列表（无该时刻数据）。
        """
        try:
            t = around_ts.timestamp()
            rows = self.conn_ro.execute(
                "SELECT rank, name, cpu_pct, n FROM proc_top "
                "WHERE ts = (SELECT MAX(ts) FROM proc_top WHERE ts <= ?) "
                "ORDER BY rank ASC",
                (t,),
            ).fetchall()
            return [
                {"rank": r[0], "name": r[1], "cpu_pct": r[2], "n": r[3]}
                for r in rows
            ]
        except Exception:
            return []

    def set_proc_snapshot_interval(self, sec: int) -> None:
        """运行时动态调整进程快照间隔（秒），立即生效，无需重启采集线程。"""
        if sec >= 1:
            self.proc_snapshot_interval = int(sec)

    def start(self):
        """启动采集线程前，先拉起独立的进程快照线程。"""
        self.proc_thread.start()
        super().start()

    def stop(self) -> None:
        # 幂等：重复调用安全（退出时 _quit 与 closeEvent 析构都可能触发）
        if getattr(self, "_stopped", False):
            return
        self._stopped = True
        self.running = False
        try:
            if self._win_freq is not None:
                self._win_freq.close()
        except Exception:
            pass
        # 先停并等待“进程快照子线程”（它关闭自己的写连接），再等待采集线程退出，
        # 最后才关闭本线程的连接——避免在子线程/采集线程仍在使用连接时关闭，
        # 造成 “Cannot operate on a closed database” 竞争甚至卡死。
        try:
            self.proc_thread.stop()
            self.proc_thread.wait(2000)
        except Exception:
            pass
        try:
            self.wait(2000)
        except Exception:
            pass
        # 关闭前把尚未批量落库的采样点（最近 <5 秒）写入，避免退出即丢数据
        try:
            pending = getattr(self, "_pending", None)
            if pending:
                self.conn.executemany(
                    "INSERT OR REPLACE INTO samples "
                    "(ts, cpu_pct, freq_mhz, mem_used_gb, mem_total_gb, "
                    "cpu_per_core) "
                    "VALUES (?,?,?,?,?,?)",
                    [
                        (
                            p["ts"].timestamp(),
                            p["cpu_pct"],
                            p["freq_mhz"],
                            p["mem_used_gb"],
                            p["mem_total_gb"],
                            json.dumps(p.get("cpu_per_core")),
                        )
                        for p in pending
                    ],
                )
                pending.clear()
            # 同样把进程快照线程累积的 TopN 行落库（避免退出即丢最近快照）
            proc_pending = getattr(self, "_proc_top_pending", None)
            if proc_pending:
                flat = [r for rows in proc_pending for r in rows]
                self.conn.executemany(
                    "INSERT OR REPLACE INTO proc_top "
                    "(ts, rank, name, cpu_pct, n, pids) VALUES (?,?,?,?,?,?)",
                    flat,
                )
                proc_pending.clear()
            self.conn.commit()
            self.conn.close()
        except Exception:
            pass
        try:
            self.conn_ro.close()
        except Exception:
            pass

class ProcSnapshotThread(QThread):
    """独立的进程占用快照线程。

    优先用 Windows 原生 ``NtQuerySystemInformation`` 一次调用获取全部进程的
    CPU 时间（~7ms / 700+ 进程），替代 psutil 逐进程 ``OpenProcess`` +
    ``GetProcessTimes``（~1300ms）。从根源上消除"快照线程执行 ~1.3s 持有 GIL
    导致 GUI 图表卡顿"的问题。

    - 最新快照通过 ``collector.latest_proc_top`` 整表替换交给 UI（CPython 下
      引用切换原子，UI 读到的总是完整列表，无需加锁）。
    - 按 ``collector.proc_snapshot_interval`` 睡眠，运行时改间隔下次即生效。
    - 非 Windows 或 API 失败时 fallback 到 psutil。
    """

    def __init__(self, collector: "ResourceCollector"):
        super().__init__()
        self.collector = collector
        self.running = True
        # psutil fallback 的进程缓存
        self._procs: dict[int, "psutil.Process"] = {}
        self._proc_names: dict[int, str] = {}
        self._proc_primed = False
        # NtQuerySystemInformation 路径的 CPU 时间基线：pid -> total_cpu_100ns
        self._proc_cpu_prev: dict[int, int] = {}
        self._proc_snap_time: float = 0.0

    def run(self) -> None:
        # BELOW_NORMAL 优先级：快照线程不抢占 GUI 主线程。
        # 注：NtQuerySystemInformation 路径仅 ~7ms，优先级影响已可忽略，
        # 但保留以覆盖 psutil fallback 路径。
        if sys.platform.startswith("win"):
            try:
                import ctypes
                _k32 = ctypes.windll.kernel32
                _k32.SetThreadPriority(_k32.GetCurrentThread(), -1)
            except Exception:
                pass
        while self.running:
            try:
                interval = max(1, int(self.collector.proc_snapshot_interval))
                self._snapshot(datetime.now())
            except Exception as exc:  # noqa: BLE001
                import sys as _sys
                print(f"[proc_snap] 快照异常（已忽略）: {exc!r}",
                      file=_sys.stderr)
            for _ in range(interval):
                if not self.running:
                    break
                time.sleep(1)

    def _snapshot(self, ts: datetime) -> None:
        """采集一次进程 CPU 占用排名（同名合并），取前 N 交给 UI + 落库。

        优先走 NtQuerySystemInformation 快速路径（~7ms），fallback 到 psutil。
        """
        all_procs = _nt_query_all_processes()
        if all_procs is not None:
            self._snapshot_fast(ts, all_procs)
        else:
            self._snapshot_psutil(ts)

    def _snapshot_fast(self, ts: datetime,
                       all_procs: dict) -> None:
        """NtQuerySystemInformation 快速路径。

        ``all_procs``: ``{pid: (name, user_time_100ns, kernel_time_100ns)}``
        CPU% = Δ(user+kern) * 1e-7 / actual_interval_s * 100 / n_cores
        """
        n_cores = max(1, self.collector.n_cores)
        now = time.time()
        actual_interval = (
            now - self._proc_snap_time
            if self._proc_snap_time > 0
            else float(self.collector.proc_snapshot_interval)
        )
        if actual_interval <= 0:
            actual_interval = 1.0

        agg: dict[str, dict] = {}
        cur_pids: set[int] = set()

        for pid, (name, user_time, kern_time) in all_procs.items():
            cur_pids.add(pid)
            if name in _PROC_EXCLUDE_NAMES or not name:
                continue

            total = user_time + kern_time  # 100ns units
            prev = self._proc_cpu_prev.get(pid)
            self._proc_cpu_prev[pid] = total

            if prev is None:
                continue  # 首次只建立基线

            delta = total - prev
            if delta <= 0:
                continue

            cpu_pct = delta * 1e-7 / actual_interval * 100 / n_cores
            if cpu_pct <= 0:
                continue

            bucket = agg.get(name)
            if bucket is None:
                bucket = {"cpu": 0.0, "n": 0, "pids": []}
                agg[name] = bucket
            bucket["cpu"] += cpu_pct
            bucket["n"] += 1
            bucket["pids"].append(pid)

        self._proc_snap_time = now

        # 清理已退出进程
        for pid in list(self._proc_cpu_prev.keys()):
            if pid not in cur_pids:
                del self._proc_cpu_prev[pid]

        self._finalize(ts, agg)

    def _snapshot_psutil(self, ts: datetime) -> None:
        """psutil fallback（非 Windows 或 NtQuerySystemInformation 失败时）。

        保留原始逻辑：process_iter + cpu_percent，每 32 进程让出 GIL。
        """
        try:
            procs = list(psutil.process_iter(["pid", "name"]))
        except Exception:
            return

        cur_pids: set[int] = set()
        agg: dict[str, dict] = {}
        n_cores = max(1, self.collector.n_cores)

        for idx, proc in enumerate(procs):
            try:
                pid = int(proc.info["pid"])
            except Exception:
                continue
            cur_pids.add(pid)
            name = proc.info.get("name") or f"pid:{pid}"
            if name in _PROC_EXCLUDE_NAMES:
                continue
            cached = self._procs.get(pid)
            if cached is None:
                cached = proc
                self._procs[pid] = proc
                self._proc_names[pid] = name
            try:
                cpu = cached.cpu_percent() / n_cores
            except Exception:
                continue
            if cpu <= 0:
                continue
            bucket = agg.get(name)
            if bucket is None:
                bucket = {"cpu": 0.0, "n": 0, "pids": []}
                agg[name] = bucket
            bucket["cpu"] += cpu
            bucket["n"] += 1
            bucket["pids"].append(pid)
            if idx % 32 == 0:
                time.sleep(0)

        for pid in list(self._procs.keys()):
            if pid not in cur_pids:
                del self._procs[pid]
                self._proc_names.pop(pid, None)

        self._finalize(ts, agg)

    def _finalize(self, ts: datetime, agg: dict[str, dict]) -> None:
        """排序、交给 UI、推入落库缓冲（两条路径共用）。"""
        ranked = sorted(agg.items(), key=lambda kv: kv[1]["cpu"], reverse=True)
        ranked = ranked[: self.collector.PROC_TOP_N]
        top = [
            {
                "rank": i + 1,
                "name": nm,
                "cpu_pct": info["cpu"],
                "n": info["n"],
                "pids": info["pids"],
            }
            for i, (nm, info) in enumerate(ranked)
        ]
        # 整表替换交给 UI（原子引用切换）
        self.collector.latest_proc_top = top

        if not self._proc_primed:
            self._proc_primed = True
            return

        rows = [
            (
                ts.timestamp(),
                r["rank"],
                r["name"],
                r["cpu_pct"],
                r["n"],
                json.dumps(r["pids"]),
            )
            for r in top
        ]
        try:
            self.collector._proc_top_pending.append(rows)
        except Exception:
            pass

    def stop(self) -> None:
        self.running = False

