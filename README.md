# 资源监视器

<!-- no-claude-badge:start -->
[![Anthropic Claude: Opted Out](https://img.shields.io/badge/Anthropic_Claude-Opted_Out-dc2626.svg)](./CLAUDE.md)
<!-- no-claude-badge:end -->

> **说明**：本文档及项目代码注释由 AI 辅助生成与完善。

类似 SVP 性能监视器的轻量桌面工具，只保留 **CPU** 和 **内存** 两块波形图，外加进程占用 Top 5 面板。基于 PySide6，原生 Windows 体验，深浅色主题自适应。

![预览](preview.png)

## 功能特性

### 核心监控
- 实时显示 CPU 总体利用率、主频（GHz）
- 实时显示内存总占用 / 物理内存总量（GB）
- 进程占用 Top 5 面板（同名进程合并，自动排除 `System Idle Process` / `System` 内核伪进程）

### 波形图交互
- 横向拖动回看最近 24 小时历史
- 滚轮缩放时间轴（最小 10 秒，最大 24 小时，按 1-2-5 刻度吸附）
- 默认显示最近 1 分钟，自动跟随实时数据滚动
- CPU / 内存视图联动：任一张图缩放或拖动，另一张自动同步
- 断点留白：相邻采样点间隔超过约 3 秒视为无数据，曲线断开显示空白

### CPU 模式切换
- 点击 CPU 标题在「总体利用率」与「逐逻辑处理器」之间切换
- 多核模式下显示每个逻辑核心的独立曲线

### 数据持久化
- 每秒采样写入本地 SQLite 数据库（`resource_history.db`，WAL 模式）
- 程序重启后可回看最近 24 小时历史
- 采样缓冲批量落库（每 5 秒一次），与每秒刷新节奏解耦，避免 fsync 抖动卡顿

### 主频实时读取（Windows）
通过 PDH 性能计数器组合计算实时主频：
```
实时频率 = WMI 额定基础频率(CurrentClockSpeed) × PDH % Processor Performance / 100
```
随负载/睿频实时波动（需 `pywin32`），与任务管理器「当前速度占基准速度百分比」算法一致。失败时自动回退到 `psutil` / 注册表 `~MHz` / `/proc/cpuinfo`。

### 系统集成
- **单实例守卫**：重复启动时激活已有窗口而非新开进程（Windows 用命名互斥量 + 本地套接字）
- **托盘最小化**：关闭窗口按钮最小化到系统托盘，后台继续采集；托盘右键菜单可显示窗口或退出
- **深浅色自适应**：跟随系统主题自动切换，对比度针对深/浅背景分别调色
- **菜单栏快捷键**：`Ctrl+Q` 真正退出（区别于点 X 隐藏到托盘）

### 性能优化
- 进程快照用 Windows 原生 `NtQuerySystemInformation` 一次调用获取全部进程信息（~7ms / 700+ 进程），替代 `psutil` 逐进程 `OpenProcess`（~1300ms），从根源消除 GIL 占用导致的图表卡顿
- 波形图绘制开销与缩放跨度无关：可见区间二分定位、按像素列平均抽稀、静态层位图缓存，鼠标滑动只贴图 + 画十字线

## 环境要求

- **操作系统**：Windows 10 / 11（推荐，主频实时读取与进程快照原生加速仅 Windows 可用；其他平台可运行但部分功能降级）
- **Python**：3.10 及以上（使用了 `tuple[...]` 等新语法）
- **依赖**：
  - `PySide6 >= 6.5.0`（GUI 框架，需 6.5+ 以支持 `styleHints().colorScheme()` 深浅色检测）
  - `psutil >= 5.9.0`（CPU/内存/进程信息采集）
  - `pywin32 >= 306`（仅 Windows，用于 PDH 主频读取与单实例互斥量）

## 安装步骤

### 方式一：使用预装虚拟环境（推荐，开箱即用）

仓库已附带 `.venv`，直接双击 `run.bat` 即可：

```bash
# 命令行等价操作
cd resource-monitor
.venv\Scripts\python.exe main.py
```

### 方式二：自行创建虚拟环境并安装依赖

```bash
# 1. 进入项目目录
cd resource-monitor

# 2. 创建虚拟环境（推荐，避免污染全局）
python -m venv .venv

# 3. 激活虚拟环境
# Windows (Git Bash / WSL)
source .venv/Scripts/activate
# Windows (PowerShell)
.venv\Scripts\Activate.ps1
# Windows (CMD)
.venv\Scripts\activate.bat

# 4. 安装依赖
pip install -r requirements.txt

# 5. 运行
python main.py
```

### 方式三：直接全局安装（不推荐）

```bash
cd resource-monitor
pip install -r requirements.txt
python main.py
```

> ⚠️ 全局安装可能与系统其他 Python 项目产生依赖冲突，建议优先使用虚拟环境。

## 使用示例

### 基本使用

启动后界面从上到下依次为：
1. **CPU 标题栏**：显示当前 CPU 使用率与主频；点击标题切换「总体利用率 / 逻辑处理器」模式
2. **CPU 波形图**：青色曲线，Y 轴 0–100%
3. **内存标题栏**：显示当前内存占用与总量
4. **内存波形图**：粉色曲线，Y 轴上限固定为物理内存总量
5. **进程占用 Top 5 表**：每 3/5/10 秒快照一次（可调），显示占用最高的进程
6. **底部控制栏**：时间跨度提示、进程快照间隔下拉框、记录总时长、「回到现在」按钮

### 常见操作

| 操作 | 效果 |
|------|------|
| **滚轮**（在波形图上） | 缩放时间轴，跨度按 10s/15s/30s/1m/2m/.../24h 刻度吸附 |
| **左键拖动**（在波形图上） | 左右平移回看历史；CPU 与内存图同步联动 |
| **点击 CPU 标题** | 切换「总体利用率 / 逐逻辑处理器」显示模式 |
| **「回到现在」按钮** | 视图平移到当前时刻并恢复实时跟随 |
| **进程快照下拉框** | 切换进程占用面板刷新间隔（3/5/10 秒，实时生效并持久化） |
| **关闭窗口按钮（X）** | 最小化到系统托盘，后台继续采集 |
| **托盘图标单击/双击** | 恢复窗口 |
| **托盘右键 → 退出** | 真正退出程序 |
| **菜单「文件 → 退出」或 `Ctrl+Q`** | 真正退出程序 |

### 配置文件

运行时配置保存在项目目录下的 `resource_monitor_config.json`：

```json
{
  "proc_snapshot_interval": 3,
  "view_span_seconds": 300.0
}
```

| 字段 | 含义 | 取值范围 | 默认值 |
|------|------|----------|--------|
| `proc_snapshot_interval` | 进程占用面板刷新间隔（秒） | ≥ 1 | 5 |
| `view_span_seconds` | 波形图时间跨度（秒） | 10 – 86400 | 60 |

配置通过界面操作（如下拉框切换间隔、滚轮缩放）自动写入，无需手动编辑。

### 历史数据

- 采样数据保存在 `resource_history.db`（SQLite，WAL 模式）
- 自动清理 24 小时前的历史记录，控制数据库体积
- 删除该文件可清空全部历史；程序会在下次启动时自动重建

### 打包成 exe

```bash
pip install pyinstaller
pyinstaller -F -w main.py
```

打包后的单文件可执行程序位于 `dist/main.exe`。

## 文件结构

```
resource-monitor/
├── main.py                       # 主窗口、布局、调色板、菜单栏、托盘、单实例
├── chart_widget.py               # 自定义高性能波形图控件（拖动/缩放/抽稀/位图缓存）
├── collector.py                  # 后台采集线程、SQLite 持久化、进程快照线程
├── requirements.txt              # 依赖清单
├── run.bat                       # Windows 一键启动（使用预装 .venv）
├── resource_monitor_config.json  # 运行时配置（自动生成）
├── resource_history.db           # 采样历史数据库（自动生成）
├── preview.png                   # 界面预览图
├── .venv/                        # 预装 Python 虚拟环境
└── README.md                     # 本文档
```

## 架构概览

```
┌─────────────────────────────────────────────────────────┐
│                    主线程（GUI / Qt 事件循环）             │
│  ┌─────────────┐  ┌─────────────┐  ┌────────────────┐  │
│  │  CPU 波形图  │  │ 内存波形图   │  │ 进程 Top5 表    │  │
│  └──────┬──────┘  └──────┬──────┘  └────────┬───────┘  │
│         └────────┬───────┴──────────────────┘           │
│                  │ new_data 信号（每秒）                  │
└──────────────────┼──────────────────────────────────────┘
                   │
┌──────────────────▼──────────────────────────────────────┐
│           采集线程 ResourceCollector（QThread）           │
│  · 每秒采样 CPU% / 逐核占用 / 主频 / 内存                 │
│  · 写入内存 deque（UI 实时读） + 批量落库 SQLite          │
└──────────────────┬──────────────────────────────────────┘
                   │
┌──────────────────▼──────────────────────────────────────┐
│        进程快照线程 ProcSnapshotThread（QThread）         │
│  · NtQuerySystemInformation 一次调用取全部进程（~7ms）    │
│  · 同名进程合并 → Top N → 交给 UI + 推入落库缓冲          │
│  · 间隔可运行时调整（3/5/10 秒）                          │
└─────────────────────────────────────────────────────────┘
```

## 贡献指南

欢迎通过 Issue 和 Pull Request 参与贡献！

### 报告问题

- 在提交 Issue 前，请先搜索是否已有类似问题
- 请包含以下信息：
  - 操作系统版本与 Python 版本
  - 复现步骤（尽可能最小化）
  - 期望行为与实际行为
  - 如有报错，附上完整的错误输出或截图

### 提交代码

1. **Fork 仓库**并克隆到本地
2. **创建特性分支**：`git checkout -b feat/your-feature`（新功能）或 `git checkout -b fix/your-bugfix`（修复）
3. **编码规范**：
   - 遵循 [PEP 8](https://peps.python.org/pep-0008/) 风格
   - 函数与复杂逻辑需有 docstring，说明「做什么」与「为什么这样做」（关键设计决策尤其重要，例如本项目中为什么用 `NtQuerySystemInformation` 而非 `psutil`）
   - 模块级常量大写下划线命名（如 `SAMPLE_INTERVAL`）
4. **测试**：
   - 至少在 Windows 10/11 上验证主流程（启动、采集、回看、托盘、退出）
   - 如改动涉及采集或绘图性能，附上前后对比说明
5. **提交信息**：使用清晰的中英文描述，例如：
   ```
   feat: 支持导出历史数据为 CSV
   fix: 修复多显示器下托盘图标位置错误
   perf: 用二分查找优化大跨度回看的可见区间定位
   ```
6. **提交 Pull Request**：描述改动内容、动机与测试情况

### 开发建议

- **调试采集线程**：临时把 `collector.py` 中的 `print(..., file=_sys.stderr)` 改为带时间戳的日志，便于排查采样异常
- **调试绘图性能**：在 `chart_widget.py` 的 `paintEvent` 开头加 `time.perf_counter()` 计时，确认单帧渲染耗时
- **数据库查看**：用 `sqlite3 resource_history.db` 或 DB Browser for SQLite 直接查看 `samples` / `proc_top` 表
- **单实例调试**：开发时若被单实例守卫拦住，临时注释 `main()` 中的 `if single.already_running: sys.exit(0)`

### 代码组织原则

- `main.py` 只负责窗口布局、菜单、托盘与生命周期管理，不直接做数据采集
- `collector.py` 只负责数据采集与持久化，不依赖任何 Qt 控件（仅用 `QThread` / `Signal` 做线程基础设施）
- `chart_widget.py` 是通用控件，不耦合具体的资源语义（通过 `value_key` 参数指定数据字段）

新增功能请遵循上述分层，避免在控件或采集器中混入业务逻辑。

## 许可证

本项目采用 [MITNC-1.0](LICENSE)（MIT + NO CLAUDE）许可证。使用、修改和分发须遵守该许可证的全部条款，包括第 2 节的排除与权利保留规定。
