
"""
统一入口：一条命令同时起 HTTP 服务和调度器。

对应课件：
课件未覆盖部署与命令行入口，需要自行实现。

主要职责：
1. 解析命令行参数（子命令 + 监听地址 + 端口 + 调度开关）。
2. 在导入服务模块之前把调度开关生效到配置上。

唯一的子命令：
    serve（默认）：
        启动 FastAPI 服务，同时按需带上定时调度器。
        HTTP 层只管定时任务与状态查询，不触发 Agent。
        对应 runtime/server.py。

用法：
    python -m runtime              # 起服务（含定时任务）
    python -m runtime --no-schedule # 只起服务
"""

from __future__ import annotations

# argparse：标准库的命令行参数解析模块。
import argparse

# logging：标准库的日志模块。
import logging
import os
import sys

# uvicorn：ASGI 服务器，用来承载 FastAPI 应用。
import uvicorn

# RUNTIME：应用运行配置，提供 host/port 默认值。
from agent.config import RUNTIME
from runtime.redaction import install_log_redaction


def _apply_schedule_override(config_mod, *, no_schedule: bool, desktop_mode: bool) -> None:
    """根据命令行与桌面授权状态设置 SCHEDULER_ENABLED 覆盖值。"""
    desktop_authorized = os.getenv("AUTOMATION_AGENT_DESKTOP_SCHEDULE") == "1"
    if no_schedule or (desktop_mode and not desktop_authorized):
        config_mod.set_cli_override("SCHEDULER_ENABLED", "0")
    elif desktop_mode and desktop_authorized:
        config_mod.set_cli_override("SCHEDULER_ENABLED", "1")


def main(*, desktop_credentials: tuple[str, str] | None = None) -> None:
    """
    命令行入口。

    职责：
    1. 解析参数。
    2. 配置日志。
    3. 让调度开关在服务模块被导入前生效。
    4. 启动 HTTP 服务。

    desktop_credentials：桌面入口传入的单次启动凭证和健康检查标记。

    注意：
    这里的执行顺序有强依赖，不要随意调整。
    具体见下面「调度开关的生效时机」一节的注释。
    """
    parser = argparse.ArgumentParser(description="自动化 Agent 运行时")

    # --------------------------------------------------------
    # 1.1 可选参数：监听地址、端口、开关
    # --------------------------------------------------------

    # host/port 的默认值来自 RUNTIME，
    # 即 agent/config.py 读的环境变量
    # API_HOST / API_PORT。
    parser.add_argument("--host", default=RUNTIME.api_host)
    parser.add_argument("--port", type=int, default=RUNTIME.api_port)

    # action="store_true"：只要出现这个参数就是 True，
    # 不出现就是 False，不需要再写默认值。
    parser.add_argument("--no-schedule", action="store_true", help="不启动定时任务")
    parser.add_argument("--reload", action="store_true", help="代码热重载（开发用）")
    args = parser.parse_args()
    if desktop_credentials is not None and (args.host != "127.0.0.1" or args.reload):
        parser.error("桌面托管服务只允许监听 127.0.0.1，且不支持热重载")

    # --------------------------------------------------------
    # 1.2 配置日志
    # --------------------------------------------------------

    # basicConfig 只需要调用一次，多余的调用不会有额外效果。
    # 格式里带上 logger 名，方便区分是调度器还是 HTTP 服务打的日志。
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    install_log_redaction()

    # --------------------------------------------------------
    # 2. 调度开关的生效时机
    # --------------------------------------------------------

    # 必须在导入 runtime.server 之前设置：server.py 在模块导入时就读了 RUNTIME
    #
    # 这里的因果链不能调换顺序：
    #
    # 1. agent/config.py 在「模块导入时」读一次环境变量，
    #    读完就固化成 MODEL / RUNTIME 两个对象。
    #    之后再改 os.environ 不会自动反映到 RUNTIME 上。
    #
    # 2. 所以 --no-schedule 要先写覆盖，
    #    再 reload(agent.config) 让它重新读一遍。
    #
    # 3. runtime/server.py 用 `from agent.config import RUNTIME` 导入，
    #    这同样是导入时绑定。
    #    因此 server 必须在 reload 之后才导入，
    #    它拿到的才是开关已生效的那份 RUNTIME。
    #
    # 顺序反了（先 import server 再设开关），
    # --no-schedule 就会失效，调度器照常启动。
    #
    # 注意：
    # 这里用的是 agent.config.set_cli_override() 而不是
    # os.environ["SCHEDULER_ENABLED"] = "0"。
    #
    # 因为 agent/config.py 用 load_dotenv(override=True) 加载 .env，
    # 含义是「.env 覆盖已有环境变量」——
    # 直接设进 os.environ 的那个 "0"，
    # 会在 reload 时重新读 .env 的动作里被顶掉
    # （.env.example 里默认就带着 SCHEDULER_ENABLED=1），
    # --no-schedule 形同虚设。
    #
    # set_cli_override() 写的是另一个独立前缀的键，
    # .env 里不会有它，reload 也不会清掉它，
    # 所以开关能真正生效。
    #
    # 下面的 import agent.config 必须在这一行之前 ——
    # set_cli_override 是 agent.config 的函数，
    # 模块还没导入就调不到。
    import agent.config

    _apply_schedule_override(
        agent.config,
        no_schedule=args.no_schedule,
        desktop_mode=desktop_credentials is not None,
    )

    # importlib：标准库模块，用来重新加载模块。
    #
    # reload() 会重新执行模块代码，
    # 对 config.py 来说就是重新读一遍环境变量。
    import importlib

    importlib.reload(agent.config)

    # --------------------------------------------------------
    # 3. 分派子命令
    # --------------------------------------------------------

    # --------------------------------------------------------
    # 3.1 serve：HTTP 服务
    # --------------------------------------------------------

    # 同样延迟导入。
    #
    # 放在 reload(agent.config) 之后，
    # 保证 server 绑定到的是开关生效后的 RUNTIME。
    # 仅在进程内已提前导入过 runtime.server（如测试复用）时才 reload，避免冷启动重复加载。
    server_already_loaded = "runtime.server" in sys.modules
    from runtime import server

    if server_already_loaded:
        importlib.reload(server)
    if desktop_credentials is not None:
        server.app.state.desktop_access = server.DesktopAccess(*desktop_credentials)

    # uvicorn.run() 直接接收 app 对象并阻塞运行，
    # 直到进程被 Ctrl-C 打断。
    #
    # 注意 --reload 要传导入字符串，不能传对象：
    # uvicorn 开启 reload（或 workers）时要求应用以
    # 「模块:属性」的形式传入，比如 "runtime.server:app"，
    # 传对象它会直接 sys.exit(1)。
    #
    # 传字符串之后，uvicorn 的监视进程会另起一个子进程，
    # 由子进程重新导入 runtime.server:app 并真正提供服务。
    #
    # 好处是子进程继承当前进程的 os.environ，
    # 所以 --no-schedule 写的命令行覆盖在子进程里同样生效。
    #
    # 前提是项目根目录在 sys.path 上，
    # 用 python -m runtime 启动时 cwd 就是项目根，没问题。
    target = "runtime.server:app" if args.reload else server.app

    uvicorn.run(
        target,
        host=args.host,
        port=args.port,
        reload=args.reload,
        log_level="info",
    )


# 作为脚本直接运行时（python -m runtime）才调用 main()，
# 被别的模块导入时不触发。
if __name__ == "__main__":
    main()
