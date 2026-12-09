# MCP 与 Skills 通用管理桌面 App 端到端实测（2026-12-09）

使用打包后的独立 `阿序 · Axu.app`（`MiniMax-M3` 模型，工作目录隔离在 `~/Documents/AXU`），通过 `cua-driver` 后台模式（`delivery_mode: "background"`）验证真实工作流闭环：

## 1. 测试准备与探测

1. 在 `~/Documents/AXU/.axu/skills/release_brief/SKILL.md` 创建工作区自定义 Skill（触发词 `版本简报`），通过 `skills-config.json` 显式启用。
2. 在 `~/Documents/AXU/live-mcp-stub/server.py` 启动本地 Stdio MCP Server（`local_release`），提供 `lookup_release_note(version)` 工具。
3. 执行 `probe_mcp_server("local_release")`：真实拉起 Stdio 子进程并完成 `initialize` 与 `list_tools`，返回 `last_probe_status="ok"`，缓存工具 `lookup_release_note(version)`。

## 2. 桌面 App 实机运行记录

| 运行 | 操作 | 界面与安全闸门结果 |
|---|---|---|
| `run-5ee2e207` | 工作台发送：`请按版本简报技能，查询 v2.5.0 的发布说明并总结。` | 工作区 Skill `release_brief` 命中并注入本轮系统提示；模型按指引发起 `call_mcp_tool`（`server_name="local_release"`, `tool_name="lookup_release_note"`, `arguments_json='{"version": "v2.5.0"}'`） |
| `run-5ee2e207` | 审批卡片展示 `等待审批 · call_mcp_tool` 及完整 JSON 参数，仅提供“拒绝本次 / 仅允许本次”（无会话级放行）；点击“仅允许本次” | 真实 Stdio MCP 子进程执行返回 `v2.5.0` 说明；工具记录显示 `1 项 · 已完成`；模型用简体中文准确总结两条要点，未编造额外内容；界面显示 `本轮结束 · 26874 ms · 4 条消息` |

## 3. 结论

本次实测证明：工作区自定义 Skill 的受控加载、Stdio MCP Server 工具探测、`call_mcp_tool` 逐次审批闸门与真实模型端到端闭环在打包桌面 App 中可正常协同工作。测试结束后已退出测试实例并清理临时 Skill、MCP 桩服务与配置项。
