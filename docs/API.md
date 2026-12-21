# API 接口

## 19. API 接口需求

### 19.1 接口设计原则

- 使用统一的请求与响应结构。
- 使用明确的业务错误码。
- 支持参数校验。
- WebSocket 事件携带协议版本；HTTP 接口演进时保持兼容。
- 区分任务启动命令与运行状态。
- 长时间任务通过 WebSocket 事件流反馈。
- 本地服务默认不对外网开放。

### 19.2 核心接口

沿用当前 FastAPI 路由，不另建 `/api/v1` 服务或 SSE 通道。桌面工作台通过 `/ws` 发送 `run.start`、`run.resume`、`cancel`、`pause`、`approval.respond`、`plan.adjust`、`plan.approve`、`plan.revoke`，并接收结构化运行事件。Rust 宿主负责 sidecar 启停、服务地址和模型配置入口。

| 方法 | 接口 | 功能 |
|---|---|---|
| GET | `/health` | 服务健康状态与托管 sidecar 就绪校验 |
| WS | `/ws` | 任务启动、暂停/取消、逐次审批、计划调整/批准/撤销及实时事件 |
| GET | `/threads`、`/threads/search`、`/threads/messages` | 会话列表（含置顶排序与自定义标题）、FTS5 会话搜索与检查点消息；消息响应包含当前工作区最新持久化计划快照 `plan`（旧会话为 `null`） |
| PATCH | `/threads/{thread_id}` | 更新会话自定义标题（重命名）或置顶状态 |
| DELETE | `/threads` | 删除会话及关联运行记录（同步清理 `thread_meta` 与 FTS5 搜索索引） |
| POST | `/workspace/upload` | 导入文件到当前工作区根目录；可选 `subdirectory: ".axu/uploads"` 安全上传图片附件（单张 <=5 MB） |
| GET | `/runs/active`、`/runs/{run_id}/events` | 活跃/后台托管中的运行查询，以及按 `after_sequence` 增量补发持久化事件 |
| GET | `/runs`、`/runs/{run_id}/checks`、`/runs/{run_id}/approvals` | 运行历史、开发检查与审批执行记录 |
| GET | `/runs/{run_id}/calls`、`/runs/{run_id}/trace` | 逐次模型/工具调用；同一运行的汇总、调用与审批 JSON 导出 |
| GET | `/metrics` | 按工作目录、会话和 UTC Unix 时间区间汇总已结束运行的用量与耗时 |
| DELETE | `/runs/{run_id}`、`/runs` | 删除或清空运行历史 |
| POST | `/repair/recover` | 核对并恢复中断的多文件修复组 |
| GET、POST | `/memories` | 查询或新增长期记忆 |
| PUT、DELETE | `/memories/{memory_id}` | 修改或删除长期记忆 |
| GET | `/tasks`、`/jobs` | 独立服务的定时任务与调度状态 |
| POST、DELETE | `/tasks`、`/tasks/{name}` | 独立服务的定时任务增删；桌面托管服务禁用 |

`/runs/{run_id}/approvals` 按当前工作区隔离，返回审批结果、工具执行状态、同一调用的命令状态及适用时的备份 ID；不返回完整工具参数或文件正文。旧运行没有审批记录时返回空列表。计划中的任务暂停与继续、工具和模型查询等接口，待对应功能实现时按当前 HTTP 和 `/ws` 边界增加。

`/runs/{run_id}/calls` 与 `/runs/{run_id}/trace` 使用相同工作区隔离。逐次调用只含调用 ID、模型/工具类别、工具名、成功或失败、耗时、错误类型与可得 Token；不重复保存输入和输出。运行记录中的 `model_provider`、`model_name` 是任务开始时的模型配置。缺失用量与没有核实价格的费用保持 `null`。

`GET /runs` 保留旧客户端的 `limit`、`offset`、`scope` 及缺省行为。可选 `started_after`、`started_before` 为 UTC Unix 秒；前者包含边界，后者不包含。服务端先按工作区和时间过滤，再按 `started_at DESC, rowid DESC` 排序分页。两者同时存在时，起点必须早于终点，否则返回 422。桌面日期控件按用户本地日历日计算起点和次日零点，传入上述时间戳；选择按工作目录和 `scope` 分开保存在 WebView 本地，重启后恢复。旧库无需迁移。

### 19.3 本地通信安全

当前 FastAPI 托管 sidecar：

- 默认绑定 127.0.0.1。
- 使用随机或受控端口。
- 使用本地会话认证凭据。
- 限制允许的请求来源。
- 校验请求身份。
- 避免其他本地网页直接调用危险接口。

---
