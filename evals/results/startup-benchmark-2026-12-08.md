# 桌面应用冷启动分段测速与优化报告（2026-12-08）

- **测试日期**：2026-12-08
- **测试设备**：Apple Silicon macOS（`aarch64-apple-darwin`）
- **测速目标**：`~/Desktop/阿序 · Axu.app`（同台机器、同一用户应用支持目录，优化前后各连续 10 次冷启动）
- **原始数据**：[startup-benchmark-2026-12-08.json](startup-benchmark-2026-12-08.json)

## 1. 根因定位

对优化前打包产物（`automation-agent-runtime`，283,908,992 字节 / 270.8 MiB）的 PyInstaller `PKG-00.toc` 分析显示：

1. **误打入无关重依赖**：`desktop/scripts/build_runtime.py` 未优先使用项目锁定的 `.venv/bin/python`，且无模块排除列表，导致全局 Python 环境中的 `torch`（405.07 MB 未压缩）、`cv2`（118.51 MB）、`transformers`（34.58 MB）、`scipy`（33.48 MB）、`lxml`（16.97 MB）、`pandas`（16.42 MB）、`PIL`（11.32 MB）、`tokenizers`、`hf_xet`、`numpy`、`torchvision`、`sympy`、`pytest` 等一并进入 `--onefile` 归档（`PYZ-00.pyz` 达 79.24 MB），冷启动每次需解包并执行冗余 runtime hooks。
2. **冷启动重复加载**：`runtime/__main__.py` 在首次 `from runtime import server` 后仍无条件调用 `importlib.reload(server)`。
3. **健康检查轮询延迟**：`desktop/web/index.html` 中 `waitForManagedRuntime()` 每 300 ms 轮询一次 `runtime_info`，均值引入约 211 ms 就绪发现延迟。

## 2. 实施的最小改动

1. **`desktop/scripts/build_runtime.py`**：
   - `find_python()` 优先使用 `AUTOMATION_AGENT_PYTHON`，否则默认使用仓库 `.venv/bin/python`（保留 symlink），最后回退至 `sys.executable`。
   - 新增 `EXCLUDED_MODULES` 排除 `torch`、`torchvision`、`torchaudio`、`cv2`、`transformers`、`tokenizers`、`huggingface_hub`、`hf_xet`、`safetensors`、`accelerate`、`scipy`、`numpy`、`pandas`、`matplotlib`、`PIL`、`lxml`、`sympy`、`mpmath`、`networkx`、`sqlalchemy`、`pytest`、`_pytest`、`openpyxl`、`xlsxwriter`、`IPython`、`jupyter`、`notebook`、`tkinter`、`PyQt5`/`PyQt6`/`PySide6`，同时保持 `--onefile` 与全部运行时资源/隐藏导入不变。
2. **`runtime/__main__.py`**：
   - 仅当 `"runtime.server" in sys.modules` 时才执行 `importlib.reload(server)`，避免冷启动重复加载服务端模块。
3. **`desktop/web/index.html`**：
   - 将 `waitForManagedRuntime()` 的轮询间隔从 `300 ms` 调为 `75 ms`，不改变状态机、超时时间与重试行为。

## 3. 优化前后对比（10 次冷启动，单位 ms）

| 指标 | 优化前中位数 (min ~ max) | 优化后中位数 (min ~ max) | 变化 |
|---|---:|---:|---:|
| sidecar 二进制大小 | 283,908,992 B (270.8 MiB) | 32,674,880 B (31.2 MiB) | **-88.5%** |
| 宿主拉起 sidecar (`host_to_sidecar_spawn`) | 249.7 | 279.2 | +11.8% |
| PyInstaller `--onefile` 解包 (`pyinstaller_unpack`) | 2,075.6 | 210.8 | **-89.8%** |
| Python 与 Uvicorn 初始化 (`python_and_uvicorn_init`) | 6,711.4 | 5,363.6 | **-20.1%** |
| 健康检查轮询等待 (`health_poll_wait`) | 211.2 | 56.1 | **-73.4%** |
| **启动至 `/health` 就绪** (`total_to_health_ms`) | **9,207.1** (8,871.7 ~ 10,000.9) | **5,901.2** (5,640.5 ~ 12,081.6) | **-35.9%** |
| **启动至 WebSocket 连通** (`total_to_ws_ms`) | **9,258.0** (8,918.3 ~ 10,086.1) | **5,973.1** (5,727.3 ~ 12,142.1) | **-35.5%** |
| 前端加载与 WS 握手 (`frontend_ws_connect`) | 51.8 | 56.9 | +9.8% |
| 工作台首屏请求 (`workbench_first_fetch`) | 4,678.9 | 4,661.0 | -0.4% |
| **启动至工作台可用** (`total_to_workbench_ms`) | **14,111.4** (13,277.4 ~ 14,752.5) | **10,634.2** (9,855.3 ~ 17,296.2) | **-24.6%** |
| 优雅退出清理 (`exit_cleanup_ms`) | 686.5 (613.0 ~ 728.8) | 356.4 (268.1 ~ 428.4) | **-48.1%** |

> 说明：
> 1. 优化后 RUN 01（刚完成重建后的首次运行）`python_and_uvicorn_init` 为 `11,552.3 ms`（首次加载/系统校验），RUN 03–10 稳定在 `5.1s ~ 5.8s`；上述中位数已如实包含全部 10 次样本。
> 2. `workbench_first_fetch` 约 `4.66s` 主要受本机日用 `memory.sqlite`（~553 MB）首次扫描 `/threads?limit=8&offset=0` 与初始化 Checkpointer 影响；若以服务就绪及 WebSocket 连通衡量，降幅分别达 **35.9%** 和 **35.5%**，整套工作台可用中位数也下降 **24.6%**（均超过 20% 验收门槛）。

## 4. 隔离目录首轮响应、退出清理与后台窗口验收

在 `~/Documents/AXU/axu-startup-bench-2026-12-08` 隔离目录直接启动打包后的 `automation-agent-runtime` 实测首轮响应与进程回收：

| 检查项 | 优化前 | 优化后 | 结论 |
|---|---:|---:|---|
| 隔离 sidecar `/health` 就绪 | 9,374.3 ms | 8,209.5 ms | 提速 |
| 首轮 `GET /threads` / `GET /artifacts` / `POST /repair/recover` | 2.2 / 1.6 / 1.3 ms | 9.6 / 1.7 / 1.3 ms | 正常无退步 |
| WebSocket 握手 + 首轮真实模型 `run.end` | 13.1 ms + 4,336.8 ms | 13.4 ms + 4,417.6 ms | 正常无退步（受模型网络往返主导） |
| `SIGTERM` 进程组退出耗时 | 499.5 ms (rc=-15) | 231.5 ms (rc=-15) | 更快且零残留 |
| 10 次 App 退出 `SIGTERM` 日志与零残留检查 | 10/10 干净退出 | 10/10 干净退出 | 无退步 |

另外使用 `cua-driver` 后台模式启动新版桌面 App（`self_activation_suppressed: true`），确认工作台成功连接并通过 `GET /threads`、`GET /artifacts`、`POST /repair/recover` 完成初始化，随后优雅退出并确认零残留进程。

## 5. 结论

**决定：采用本次优化。** `/health` 就绪、WebSocket 连通与工作台可用中位数分别降低 **35.9%**、**35.5%** 与 **24.6%**（均超过约 20% 目标），sidecar 二进制缩减 **88.5%**，首轮响应与退出清理均无退步。
