# 关键 API 陷阱与调试笔记

本文件从根目录 `CLAUDE.md` 拆分出来，保留开发与调试过程中实际踩过的框架与运行时陷阱。

## LangChain / LangGraph 关键陷阱

1. **`context` 是 `invoke` 的独立参数，不在 config 里。**
   ```python
   agent.invoke(msgs, {"configurable": {...}}, context=ctx)   # ✅
   agent.invoke(msgs, {"configurable": {...}, "context": ctx})  # ❌ runtime.context 为 None
   ```

2. **`runtime.context` 可能是 None。** context 是可选参数，不传时中间件里取到的是 `None`。`middleware/custom.py` 的 `_ctx()` 做了兜底 —— **新增中间件钩子必须用 `_ctx(runtime)` 而不是直接 `runtime.context`**。

3. **`SqliteSaver.from_conn_string()` 是上下文管理器**，直接传给 `create_agent` 会报 `Invalid checkpointer`（连接会被关掉）。`graph.py` 里直接持有一个 `sqlite3` 连接。

4. **`ContextEditingMiddleware` 参数是 `edits=[ClearToolUsesEdit(...)]`**，不是 `token_limit`/`truncate`。

5. **`create_agent` 收中间件实例，不是类。**

6. **`hook_config` 只用于 `can_jump_to`**，无参装饰器写法是错的。

7. **测试用的假模型必须实现 `bind_tools`** —— `BaseChatModel.bind_tools` 默认抛 `NotImplementedError`，任何带工具的 Agent 都会走到这。`FakeListChatModel` 不支持 tool_calls，要测工具调用链得用 `GenericFakeChatModel`（接受 `AIMessage` 迭代器）。`tests/test_e2e.py` 里的 `ToolCapableFakeModel` 已经处理好了。

8. **`GenericFakeChatModel._generate` 必须返回 `ChatResult`**，不是 `AIMessage`。

9. **`ModelRequest` 是不可变的，改字段要用 `override()`。** `system_prompt` 只是只读 property（返回 `system_message.text`），直接赋值会抛 `DeprecationWarning`。改系统提示词要造新 request：
   ```python
   new_request = request.override(
       system_message=SystemMessage(content=(request.system_message.text or "") + extra)
   )
   return handler(new_request)
   ```
   注意 `override` 是**替换**语义 —— 要在原提示词后追加，得自己把原文拼进去，否则原提示词会被冲掉。`ContextInjectionMiddleware.wrap_model_call` 是正例。

10. **`SCHEDULER_ENABLED` 必须在 import `runtime.server` 之前生效。** `server.py` 在模块导入时就读了 `RUNTIME.scheduler_enabled` 做启动钩子，所以 `runtime/__main__.py` 里 `--no-schedule` 要先写覆盖再 `importlib.reload(agent.config)` 和 `reload(server)`。改启动逻辑时别把这个顺序弄丢了。

    **写覆盖要用 `agent.config.set_cli_override("SCHEDULER_ENABLED", "0")`，不能直接 `os.environ["SCHEDULER_ENABLED"] = "0"`。** 因为 `config.py` 用的是 `load_dotenv(override=True)`（.env 覆盖环境变量），直接设进 `os.environ` 的值会在 reload 时重新读 `.env` 的动作里被顶掉 —— `.env` 里默认带着 `SCHEDULER_ENABLED=1`，`--no-schedule` 形同虚设（`/health` 仍返回 `scheduler: true`）。`set_cli_override` 写的是 `__CLI_SCHEDULER_ENABLED__` 这种独立前缀的键，`.env` 里不会有它，reload 也不会清掉它。

11. **FastAPI 的 `@app.on_event` 已废弃**（fastapi 0.135），要用 `lifespan` 上下文管理器。`server.py` 里是 `lifespan` 写法：启动逻辑放 `yield` 前，清理逻辑放 `yield` 后。

12. **1.x 的 `response_format` 必须显式包策略类**：`create_agent(response_format=Schema)` 直接传 Pydantic 类已不支持，要写 `ToolStrategy(Schema)` / `ProviderStrategy(Schema)` / `AutoStrategy()`。（项目目前没用 `response_format`，但加结构化输出时会撞上。）

13. **只读闸门拦下工具时必须补 ToolMessage。** `TaskGateMiddleware` 拦掉写工具后，要给每个被拦的 `tool_call` 补一条对应 `tool_call_id` 的 `ToolMessage`。少了它，消息历史里留着没有结果的 `tool_call`，下一轮请求被 OpenAI / MiniMax 兼容接口直接 400（`tool call result does not follow tool call`）。**只补 ToolMessage、不补收尾消息** —— agent 图的路由（`langchain/agents/factory.py`）看的是最后一条 AIMessage 的 `tool_calls`：都已回应就判定为「人工注入的工具消息」，跳回模型节点重新回答，于是 agent 会改用文字给结论。这跟官方 `HumanInTheLoopMiddleware` 的拒绝路径一致。

14. **`build_agent(checkpointer=None)` 不是「不要记忆」，是「用默认的」。** 源码写的是 `checkpointer if checkpointer is not None else _build_checkpointer()`，传 None 会建**真实的 sqlite checkpointer**。测试里要显式传 `InMemorySaver()`，否则测试会话会落进 `data/memory.sqlite` 并跨次累积，最后把测试搞挂。
