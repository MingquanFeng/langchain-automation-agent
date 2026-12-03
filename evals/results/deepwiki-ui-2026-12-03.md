# DeepWiki MCP 桌面 App 实操验收（2026-12-03）

使用桌面上的独立 `阿序 · Axu.app`、当前 `python3` 工作目录和公开仓库
`modelcontextprotocol/python-sdk`。三个任务均从 App 工作台输入，未改动本地文件。

| 运行 | 操作 | 界面结果 |
|---|---|---|
| `run-3db0ce1f` | `deepwiki_structure` 审批卡展示“联网查询公开仓库”和完整仓库名；点击“拒绝本次” | 卡片关闭，工具记录为“失败”；答复明确“工具未执行”，未编造目录 |
| `run-c5b8b7a8` | 再次调用 `deepwiki_structure`，核对参数后点击“仅允许本次” | 工具记录为“已完成”；答复列出 `Overview`、`FastMCP / MCPServer Framework`、`Client Framework` 三个一级主题 |
| `run-00694e77` | 调用 `deepwiki_question`，审批卡展开完整仓库名和模型实际发出的英文问题；点击“仅允许本次” | 工具记录为“已完成”；答复显示 `ClientSession` 初始化说明，并提示核对源码 |

三轮界面均显示“本轮结束”。审批卡的完整参数可展开查看，问答时模型生成的
英文问题与用户原文并不相同；用户批准的是卡片展示的实际发送内容。当前界面
会在批准前显示这段内容，属于必要的核对点。

本次证明打包 App 的审批、拒绝、MCP 联网调用和结果展示链路可用。它不是
DeepWiki 答案的源码正确性核验，也不代表稳定成功率。完整 MCP 服务管理仍未实现。

后续独立核对发现：本项目安装的 `mcp==1.30.0` 中，`inspect.signature(ClientSession)`
没有问答所列的 `dispatcher` 参数。DeepWiki 没有按版本查询，无法据此判定它
描述的其他版本是否正确；但不能把该问答直接当作本项目依赖版本的 API 说明。
