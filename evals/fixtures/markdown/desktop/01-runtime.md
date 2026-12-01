# 桌面运行时

Tauri 宿主负责启动和停止 Python sidecar。
工作台使用 WebSocket 接收运行事件，使用 HTTP API 查询历史。
`run_id` 标识一次执行，`thread_id` 标识可复用的会话。
