# MCP 扩展系统

## 9. MCP 扩展系统

### 9.1 建设目标

通过 MCP 协议接入外部工具、资源及提示模板，降低能力扩展成本。

### 9.2 核心功能

- 新增 MCP Server。
- 编辑 MCP 配置。
- 启用或禁用 MCP Server。
- 测试连接。
- 查看服务状态。
- 获取工具列表。
- 获取资源列表。
- 按需加载 MCP 工具。
- 管理 MCP 服务权限。
- 记录 MCP 工具调用日志。

### 9.3 连接方式

初期支持：

- Stdio。
- Streamable HTTP。

根据兼容需求支持旧版 SSE 传输方式。

### 9.4 安全要求

- 未经用户授权不得自动安装 MCP Server。
- 外部 MCP 工具必须经过统一权限检查。
- MCP 返回内容视为不可信外部数据。
- 不允许外部内容覆盖系统安全规则。
- 网络传输与本地执行权限应分别管理。
- MCP 凭据不得直接暴露给模型。

### 9.5 首个接入：DeepWiki（2026-12-03）

阿序现通过 Cognition 官方的 `https://mcp.deepwiki.com/mcp` 以 Streamable HTTP
查询公开 GitHub 仓库。无需安装服务或配置密钥。已登记两个固定工具：
`deepwiki_structure(repo_name)` 查询文档目录，
`deepwiki_question(repo_name, question)` 查询仓库问题。
两者每次都经统一审批；旧入口 `allow_write=True` 也不能绕过。
仓库名只接受 `owner/repo`，问题最多 500 字符，结果最多 16,000 字符。
服务异常不会暴露连接细节。外部答案可能过时，涉及版本或关键实现时需核对源码。
指定版本的公开源码可用单独的 `github_source` 工具核对；它不是 MCP 工具，
也需逐次联网审批。DeepWiki 本身目前不能接收 tag 或 commit 参数。

通用 MCP 配置管理、任意服务接入、资源列表、启停状态和审计界面仍未实现；
本阶段只交付上述真实工作流，不把它描述为完整 MCP 平台。

---
