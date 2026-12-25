
"""
集中管理 Agent 的模型配置和运行时配置。

主要职责：
1. 从 .env 或系统环境变量中读取配置。
2. 使用 dataclass 将配置封装成对象。
3. 提供 MODEL.build() 方法创建大模型实例。
4. 统一管理调度器、HTTP、记忆、通知等参数。
"""

from __future__ import annotations

# math：拒绝 NaN / infinity，避免超时配置失效。
import math

import os
from dataclasses import dataclass, field, replace
from pathlib import Path

from dotenv import load_dotenv


# ============================================================
# 1. 加载环境变量
# ============================================================

# 将 .env 文件中的变量加载到当前进程环境中。
# override=True 表示 .env 中的同名变量覆盖已有环境变量。
#
# 注意：
# 因为是「.env 覆盖环境变量」，
# 所以 os.environ["SCHEDULER_ENABLED"] = "0" 这种写法会被 .env 里的
# SCHEDULER_ENABLED=1 顶回去 —— 命令行开关传不进来。
# 命令行开关要通过下面的「命令行覆盖通道」写，见 set_cli_override()。
ROOT = Path(__file__).resolve().parent.parent

# 桌面版把配置和运行数据放在系统分配的应用支持目录，不写入 .app 或源码目录。
# 未设置时继续使用项目根目录，保持 REPL、HTTP 服务和测试的既有行为。
_APP_HOME_VALUE = os.getenv("AUTOMATION_AGENT_HOME", "").strip()
APP_HOME = Path(_APP_HOME_VALUE).expanduser().resolve() if _APP_HOME_VALUE else None

if APP_HOME is None:
    load_dotenv(override=True)
else:
    APP_HOME.mkdir(parents=True, exist_ok=True)
    load_dotenv(dotenv_path=APP_HOME / ".env", override=True)

# 命令行覆盖通道的键名前缀。
#
# 完整键名形如 __CLI_SCHEDULER_ENABLED__。
#
# 为什么用这么别扭的名字：
# 1. .env 里绝不会出现这种键，所以 load_dotenv 不会碰它；
# 2. 配置文件被 importlib.reload() 重新加载时，
#    它依然留在 os.environ 里，覆盖依然有效。
#
# 这样既能让命令行开关压过 .env，
# 又不用改变「.env 覆盖普通环境变量」这个既有语义。
_CLI_PREFIX = "__CLI_"


def set_cli_override(name: str, value: str) -> None:
    """
    写入一条命令行覆盖，供 runtime/__main__.py 调用。

    参数：
        name：配置项名，例如 "SCHEDULER_ENABLED"。
        value：覆盖值。

    效果：
        之后 _env(name) 优先返回这个值，
        忽略环境变量和 .env 里的同名项。

    注意：
        要在 agent.config 被 reload 之前调用，
        或者说 —— 调用顺序无所谓，
        因为它写进的是 os.environ，reload 不会清掉。
    """
    os.environ[f"{_CLI_PREFIX}{name}__"] = str(value)


# ============================================================
# 2. 环境变量读取辅助函数
# ============================================================

def _env(name: str, default: str = "") -> str:
    """
    读取配置项，去除首尾空白字符。

    取值优先级：
        1. 命令行覆盖（见 set_cli_override）
        2. 环境变量（含 .env 加载进来的）
        3. default

    参数：
        name：环境变量名称。
        default：环境变量不存在时使用的默认值。

    返回：
        字符串形式的配置值。

    注意：
        如果环境变量存在但为空字符串，
        不会自动使用 default。
    """
    # 命令行覆盖优先于一切。
    #
    # .env 里的同名项因为 load_dotenv(override=True) 会盖住普通环境变量，
    # 所以命令行开关只能走这个独立的通道才能生效。
    cli = os.getenv(f"{_CLI_PREFIX}{name}__")
    if cli is not None:
        return cli.strip()
    return os.getenv(name, default).strip()


def _keychain_llm_api_key() -> str:
    """在非测试环境下尝试从 macOS Keychain 读取模型 API Key。"""
    if os.getenv("PYTEST_CURRENT_TEST"):
        return ""
    try:
        from .secrets import get_secret

        return get_secret("LLM_API_KEY") or ""
    except Exception:
        return ""


# ============================================================
# 3. 定义 Agent 文件工具的工作目录
# ============================================================

# 会话记忆始终留在应用支持目录；普通项目则留在项目 data/。
_MEMORY_DIR = APP_HOME / "data" if APP_HOME is not None else ROOT / "data"
_MEMORY_DIR.mkdir(parents=True, exist_ok=True)

# 普通项目运行仍使用项目 data/；桌面版可通过命令行覆盖选择文件工具工作目录。
_DEFAULT_DATA_DIR = _MEMORY_DIR
DATA_DIR = Path(_env("DATA_DIR", str(_DEFAULT_DATA_DIR))).expanduser().resolve()
DATA_DIR.mkdir(parents=True, exist_ok=True)


# ============================================================
# 4. 模型配置
# ============================================================

@dataclass(frozen=True)
class ModelConfig:
    """
    大模型接入配置。

    @dataclass：
        自动生成 __init__ 等方法。

    frozen=True：
        禁止通过普通属性赋值修改实例字段。

    default_factory：
        在创建实例且未显式传入字段时，
        调用指定函数生成默认值。
    """

    # 模型名称。
    # 默认使用 DeepSeek 的 deepseek-chat。
    model: str = field(
        default_factory=lambda: _env(
            "LLM_MODEL",
            "deepseek-chat"
        )
    )

    # 模型供应商。
    # 用于告诉 LangChain 使用哪个供应商集成。
    provider: str = field(
        default_factory=lambda: _env(
            "LLM_PROVIDER",
            "deepseek"
        )
    )

    # 模型 API 密钥。
    # 优先读取环境变量，未配置且非测试环境时回退到 macOS Keychain。
    api_key: str = field(
        default_factory=lambda: _env("LLM_API_KEY") or _keychain_llm_api_key()
    )

    # 自定义模型 API 地址。
    # 为空时不显式传入 base_url，
    # 由模型供应商集成决定默认地址。
    base_url: str = field(
        default_factory=lambda: _env(
            "LLM_BASE_URL"
        )
    )

    # 模型采样温度。
    # float() 将环境变量字符串转换成浮点数。
    # 默认值为 0.3。
    temperature: float = field(
        default_factory=lambda: float(
            _env("LLM_TEMPERATURE", "0.3")
        )
    )

    # 单次网络请求的超时秒数；SDK 内置重试关闭，由图的重试层统一控制。
    request_timeout: float = field(
        default_factory=lambda: float(_env("LLM_REQUEST_TIMEOUT", "60"))
    )

    # 可选视觉能力手动覆盖（LLM_SUPPORTS_VISION=true/false）；留空则按模型名做最小可用判定。
    supports_vision: bool | None = field(
        default_factory=lambda: (
            True if _env("LLM_SUPPORTS_VISION").lower() in {"1", "true", "yes", "on"}
            else False if _env("LLM_SUPPORTS_VISION").lower() in {"0", "false", "no", "off"}
            else None
        )
    )

    def supports_vision_effective(self) -> bool:
        """返回当前模型是否支持图片输入：手动覆盖优先，否则按模型名最小判定。"""
        if self.supports_vision is not None:
            return self.supports_vision
        name = (self.model or "").lower()
        vision_markers = (
            "gpt-4o", "gpt-4.1", "gpt-4.5", "gpt-5", "gpt-4-vision",
            "claude-3", "claude-4", "claude-sonnet", "claude-opus", "claude-haiku",
            "gemini", "qwen-vl", "qwen2-vl", "qwen2.5-vl", "glm-4v",
            "step-1v", "step-2", "mimo-vl", "llava", "pixtral", "vision", "-vl",
        )
        return any(marker in name for marker in vision_markers)

    def __post_init__(self) -> None:
        if not math.isfinite(self.request_timeout) or self.request_timeout <= 0:
            raise ValueError("LLM_REQUEST_TIMEOUT 必须是大于 0 的有限秒数")

    def build(self):
        """
        根据当前配置创建 LangChain 聊天模型。

        返回：
            LangChain ChatModel 实例。

        说明：
            这里只创建模型对象，
            不负责执行 Agent 任务。
        """

        # 在方法内部导入，只有调用 build() 时才加载。
        from langchain.chat_models import init_chat_model

        # 阶跃星辰（StepFun）与小米 MiMo 均走 OpenAI 兼容接口，未显式指定地址时使用官方默认端点。
        openai_compat_endpoints = {
            "stepfun": "https://api.stepfun.com/v1",
            "mimo": "https://api.xiaomimimo.com/v1",
        }
        effective_provider = "openai" if self.provider in openai_compat_endpoints else self.provider
        effective_base_url = self.base_url or openai_compat_endpoints.get(self.provider, "")

        # 创建模型初始化参数字典。
        # self 表示当前 ModelConfig 实例。
        kwargs: dict = {
            "model": self.model,
            "model_provider": effective_provider,
            "temperature": self.temperature,
        }

        # Ollama 通过 httpx 客户端参数配置超时；其余常用供应商使用 http_client + timeout。
        from agent.http_abort import CancellableHTTPTransport, build_cancellable_http_client

        if self.provider == "ollama":
            kwargs["client_kwargs"] = {
                "timeout": self.request_timeout,
                "transport": CancellableHTTPTransport(),
            }
        else:
            kwargs["timeout"] = self.request_timeout
            kwargs["max_retries"] = 0
            if effective_provider in {"openai", "deepseek", "anthropic"}:
                kwargs["http_client"] = build_cancellable_http_client(
                    timeout=self.request_timeout,
                )

        # 仅在配置了 API Key 时传入。
        if self.api_key:
            kwargs["api_key"] = self.api_key

        # 仅在配置了自定义地址（或阶跃星辰默认端点）时传入。
        if effective_base_url:
            # 当前 langchain-deepseek 客户端实际读取 api_base；base_url 会被忽略。
            address_key = "api_base" if effective_provider == "deepseek" else "base_url"
            kwargs[address_key] = effective_base_url

        # **kwargs：将字典解包成关键字参数。
        #
        # 例如：
        # {"model": "deepseek-chat"}
        #
        # 等价于：
        # init_chat_model(model="deepseek-chat")
        #
        # 注意：部分模型不接受 temperature。
        #
        # langchain_openai 自己有兜底（validate_temperature 校验器：
        # gpt-5 把非 1 的值直接丢掉，o1 没传时自动设 1），
        # 但非 OpenAI 兼容的原生集成不一定有这层保护。
        return init_chat_model(**kwargs)

    def probe(self) -> dict[str, str]:
        """测试当前配置的连接和工具调用；只返回分类结果，不返回供应商异常或密钥。"""
        if self.provider in {"openai", "deepseek", "stepfun", "mimo"} and not self.api_key:
            return {"connection": "failed", "tools": "unknown", "message": "请先保存 API Key 并重启应用。"}

        try:
            # 探测最多进行两次网络调用，每次限定 15 秒且 SDK 不重试。
            model = replace(self, request_timeout=min(self.request_timeout, 15.0)).build()
            model.invoke("请只回复 OK。")
        except Exception as exc:
            error_name = type(exc).__name__
            if error_name in {"AuthenticationError", "PermissionDeniedError"}:
                message = "API Key 无效或没有访问当前模型的权限。"
            elif error_name in {"APITimeoutError", "ConnectError", "APIConnectionError"}:
                message = "无法连接模型服务，请检查 Base URL 和网络。"
            else:
                message = f"模型连接失败（{error_name}）；请检查供应商、模型和服务地址。"
            return {"connection": "failed", "tools": "unknown", "message": message}

        try:
            from langchain_core.tools import tool

            @tool
            def axu_capability_probe(value: str) -> str:
                """只用于检测模型能否发起工具调用；不会执行此函数。"""
                return value

            bound = model.bind_tools([axu_capability_probe])
            reply = bound.invoke("请调用 axu_capability_probe，参数 value 设为 ready；不要直接回答。")
        except Exception as exc:
            return {
                "connection": "ok", "tools": "failed",
                "message": f"模型可连接，但工具调用测试失败（{type(exc).__name__}）。",
            }
        if any(call.get("name") == "axu_capability_probe" for call in getattr(reply, "tool_calls", [])):
            return {"connection": "ok", "tools": "ok", "message": "连接和工具调用测试通过。"}
        return {
            "connection": "ok", "tools": "failed",
            "message": "模型可连接，但本次未返回工具调用；请确认该模型支持工具调用。",
        }


# ============================================================
# 5. Agent 运行时配置
# ============================================================

@dataclass(frozen=True)
class RuntimeConfig:
    """
    Agent 应用级运行配置。

    与 AgentContext 的区别：
        RuntimeConfig：整个应用的默认运行配置。
        AgentContext：某一次 Agent 调用的上下文。
    """

    # ------------------------
    # 调度器配置
    # ------------------------

    # 是否启用定时调度器。
    # 环境变量为字符串 "1" 时返回 True，
    # 其他值返回 False。
    scheduler_enabled: bool = field(
        default_factory=lambda: (
            _env("SCHEDULER_ENABLED", "1") == "1"
        )
    )

    # 调度器时区。
    timezone: str = field(
        default_factory=lambda: _env(
            "SCHEDULER_TIMEZONE",
            "Asia/Shanghai"
        )
    )

    # 进程内最大并发运行数（0 表示不限，默认 4）。
    max_concurrent_runs: int = field(
        default_factory=lambda: max(int(_env("MAX_CONCURRENT_RUNS", "4") or "4"), 0)
    )

    # ------------------------
    # HTTP 服务配置
    # ------------------------

    # 服务监听地址。
    # 127.0.0.1 表示监听本机回环接口。
    api_host: str = field(
        default_factory=lambda: _env(
            "API_HOST",
            "127.0.0.1"
        )
    )

    # HTTP 服务端口。
    # int() 将环境变量转换成整数。
    api_port: int = field(
        default_factory=lambda: int(
            _env("API_PORT", "8000")
        )
    )

    # ------------------------
    # 记忆配置
    # ------------------------

    # Checkpointer 存储后端。
    # sqlite：使用 SQLite 持久化。
    # 其他值：当前 graph.py 会使用内存存储。
    memory_backend: str = field(
        default_factory=lambda: _env(
            "MEMORY_BACKEND",
            "sqlite"
        )
    )

    # SQLite 数据库文件路径。
    # 默认存放在项目 data 目录下。
    # 支持通过 SQLITE_PATH 环境变量覆盖。
    sqlite_path: Path = field(
        default_factory=lambda: Path(
            _env(
                "SQLITE_PATH",
                str(_MEMORY_DIR / "memory.sqlite")
            )
        )
    )

    # 长期记忆 Store 的 SQLite 数据库文件路径。
    #
    # Checkpointer 与 Store 职责不同，因此分开使用两个数据库：
    # - memory.sqlite：按 thread_id 保存会话和执行状态；
    # - store.sqlite：保存允许跨会话复用的长期记忆。
    #
    # 桌面版默认都位于 AUTOMATION_AGENT_HOME/data，
    # 不会随当前选择的项目工作目录变化。
    store_path: Path = field(
        default_factory=lambda: Path(
            _env(
                "STORE_PATH",
                str(_MEMORY_DIR / "store.sqlite")
            )
        )
    )

    # 本地记忆主体标识。
    #
    # 当前桌面版是单用户应用，默认主体为 local。
    # 该值只参与生成稳定的用户命名空间哈希，
    # 原文不会直接写入 Store 命名空间。
    memory_user_id: str = field(
        default_factory=lambda: _env(
            "MEMORY_USER_ID",
            "local"
        )
    )

    # ------------------------
    # 通知配置
    # ------------------------

    # Webhook 通知地址。
    # 为空时由通知模块决定如何处理。
    notify_webhook: str = field(
        default_factory=lambda: _env(
            "NOTIFY_WEBHOOK"
        )
    )

    # 默认通知渠道：terminal / desktop / webhook / all。
    notify_channel: str = field(
        default_factory=lambda: _env(
            "NOTIFY_CHANNEL",
            "terminal"
        )
    )

    # Webhook 平台格式：feishu / dingtalk / wecom / slack。
    notify_webhook_format: str = field(
        default_factory=lambda: _env(
            "NOTIFY_WEBHOOK_FORMAT",
            "feishu"
        )
    )

    # ------------------------
    # 隐私配置
    # ------------------------

    # 是否启用 PII 脱敏。
    #
    # 环境变量为 "1" 时启用，其他值关闭。默认启用。
    #
    # 为什么默认开：
    # 提示词与工具结果都会发给模型供应商（还会因 LangSmith 追踪上云）。
    # 用户指令、文件内容里的手机号、邮箱、身份证号不该原样出去。
    #
    # 什么时候该关：
    # 想让 agent 处理一份本来就该被它看到的通讯录 / 客户名单时。
    # 脱敏是全局的，关掉后所有类型都不脱敏。
    pii_masking: bool = field(
        default_factory=lambda: (
            _env("PII_MASKING", "1") == "1"
        )
    )

    # ------------------------
    # 模型调用预算
    # ------------------------

    # 模型调用次数上限。
    # 默认 60 次（兼顾从零全栈开发多轮上下文与防死循环）。
    #
    # 注意：
    # graph.py 中使用 thread_limit 时，
    # 限制的是同一 thread 的累计调用次数，
    # 并不是单次 invoke 的调用次数。
    max_model_calls: int = field(
        default_factory=lambda: int(
            _env("MAX_MODEL_CALLS", "60")
        )
    )

    # 单次运行 Token / 费用硬预算；0 表示不限制。
    max_run_tokens: int = field(
        default_factory=lambda: max(0, int(_env("MAX_RUN_TOKENS", "0")))
    )
    max_run_cost_usd: float = field(
        default_factory=lambda: max(0.0, float(_env("MAX_RUN_COST_USD", "0")))
    )
    # 单次运行总墙钟时限（秒）；0 表示不限制。
    max_run_duration_seconds: int = field(
        default_factory=lambda: max(0, int(_env("MAX_RUN_DURATION_SECONDS", "0")))
    )

    # Phase 10：上下文预算与摘要阈值（默认值与既有常量保持一致）。
    context_input_budget: int = field(
        default_factory=lambda: max(2000, int(_env("CONTEXT_INPUT_BUDGET", "18000")))
    )
    recent_history_budget: int = field(
        default_factory=lambda: max(1000, int(_env("RECENT_HISTORY_BUDGET", "8000")))
    )
    summary_max_chars: int = field(
        default_factory=lambda: max(200, int(_env("SUMMARY_MAX_CHARS", "1800")))
    )
    # Phase 10：用户禁用的工具组（只收窄不越权，逗号分隔，如 "web,chart"）。
    disabled_tool_groups: tuple[str, ...] = field(
        default_factory=lambda: tuple(
            g.strip().lower() for g in _env("DISABLED_TOOL_GROUPS", "").split(",") if g.strip()
        )
    )


TOOL_GROUPS: dict[str, frozenset[str]] = {
    "office": frozenset({"read_docx", "read_xlsx", "read_pdf", "write_docx", "write_xlsx"}),
    "ocr": frozenset({"ocr_document"}),
    "chart": frozenset({"generate_chart"}),
    "web": frozenset({"web_search", "fetch_web_page", "github_source", "deepwiki_structure", "deepwiki_question"}),
    "notify": frozenset({"notify", "notify_summary"}),
    "file_mgmt": frozenset({
        "copy_file", "move_file", "delete_file", "copy_directory", "move_directory", "delete_directory",
    }),
    "mcp": frozenset({"install_skill", "configure_mcp_server", "call_mcp_tool", "read_mcp_resource", "get_mcp_prompt"}),
    "schedule": frozenset({"list_scheduled_tasks", "save_scheduled_task", "update_scheduled_task", "delete_scheduled_task", "run_scheduled_task"}),
}


def disabled_tool_names() -> frozenset[str]:
    """返回当前在设置中心禁用的全部工具名集合（只收窄不越权）。"""
    names: set[str] = set()
    for group in getattr(RUNTIME, "disabled_tool_groups", ()):
        names.update(TOOL_GROUPS.get(group.strip().lower(), ()))
    return frozenset(names)


def reload_runtime_config() -> RuntimeConfig:
    """从 .env 重新加载 RUNTIME 配置并原地刷新全局单例。"""
    if APP_HOME is None:
        load_dotenv(override=True)
    else:
        APP_HOME.mkdir(parents=True, exist_ok=True)
        load_dotenv(dotenv_path=APP_HOME / ".env", override=True)
    fresh = RuntimeConfig()
    for field_name in RuntimeConfig.__dataclass_fields__:
        object.__setattr__(RUNTIME, field_name, getattr(fresh, field_name))
    return RUNTIME


def reload_model_config() -> ModelConfig:
    """从 .env 与系统凭据重新加载模型配置，并原地刷新全局 MODEL、FAST_MODEL 与 RUNTIME。"""
    if APP_HOME is None:
        load_dotenv(override=True)
    else:
        APP_HOME.mkdir(parents=True, exist_ok=True)
        load_dotenv(dotenv_path=APP_HOME / ".env", override=True)
    fresh = ModelConfig()
    for field_name in ModelConfig.__dataclass_fields__:
        object.__setattr__(MODEL, field_name, getattr(fresh, field_name))
    fresh_fast = _load_fast_model_config()
    for field_name in ModelConfig.__dataclass_fields__:
        object.__setattr__(FAST_MODEL, field_name, getattr(fresh_fast, field_name))
    reload_runtime_config()
    return MODEL


def _load_fast_model_config() -> ModelConfig:
    """读取可选轻量快模型配置（FAST_MODEL_*）；未配置 FAST_MODEL_NAME 时 model 为空。"""
    return ModelConfig(
        model=_env("FAST_MODEL_NAME"),
        provider=_env("FAST_MODEL_PROVIDER") or _env("LLM_PROVIDER", "deepseek"),
        api_key=_env("FAST_MODEL_API_KEY") or _env("LLM_API_KEY") or _keychain_llm_api_key(),
        base_url=_env("FAST_MODEL_BASE_URL") or _env("LLM_BASE_URL"),
        temperature=float(_env("FAST_MODEL_TEMPERATURE", _env("LLM_TEMPERATURE", "0.2"))),
        request_timeout=float(_env("FAST_MODEL_REQUEST_TIMEOUT", _env("LLM_REQUEST_TIMEOUT", "60"))),
    )


def has_fast_model_configured() -> bool:
    """判断是否显式配置了独立轻量快模型。"""
    return bool(str(FAST_MODEL.model or "").strip())


def build_fast_model():
    """若配置了 FAST_MODEL_* 则构建快模型，否则回退主模型 MODEL.build()。"""
    if has_fast_model_configured():
        return FAST_MODEL.build()
    return MODEL.build()


# ============================================================
# 6. 创建全局配置对象
# ============================================================

# 创建模型配置实例。
# 在实例化时执行各字段的 default_factory。
MODEL = ModelConfig()
FAST_MODEL = _load_fast_model_config()

# 创建应用运行配置实例。
RUNTIME = RuntimeConfig()
