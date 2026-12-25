# Notify 通知功能增强开发计划

## 1. 背景与目标

当前 `agent/tools/notify.py` 仅支持通过环境变量配置 `NOTIFY_CHANNEL`（`terminal` / `webhook`）与 `NOTIFY_WEBHOOK`，存在以下局限：
1. Webhook 仅硬编码飞书群机器人格式，不支持钉钉、企业微信、Slack 等常见平台。
2. 未配置 Webhook 时仅向后端进程标准输出 `print`，桌面端用户无感知，后台定时任务也无法主动弹出系统通知。
3. 桌面设置中心缺少通知渠道与 Webhook 的可视化配置及连通性测试入口。

本计划目标是在保持现有权限边界（`external_effect` 工具风险等级、`allow_write` / 交互审批）不变的前提下，打通多平台 Webhook、桌面系统通知、设置中心热更新与测试验证全链路。

## 2. 改造范围

### 阶段一：配置与多渠道投递（`agent/config.py`、`agent/tools/notify.py`）
- `RuntimeConfig` 新增 `notify_webhook_format`（环境变量 `NOTIFY_WEBHOOK_FORMAT`，默认 `"feishu"`，支持 `feishu` / `dingtalk` / `wecom` / `slack`）。
- `notify_channel` 扩展支持：`terminal`（仅终端）、`desktop`（系统桌面通知 + 终端）、`webhook`（Webhook 推送，未配置时降级终端）、`all`（Webhook + 系统桌面通知）。
- `_format_payload(text, title, fmt)` 按平台组装对应 JSON 结构。
- `_deliver_desktop(title, text)` 在 macOS 非测试环境下通过 `osascript` 发送本地系统通知（失败不阻塞主流程），并在流式上下文中通过 `get_stream_writer()` 发射 `notify.sent` 事件供前端展示提示。

### 阶段二：运行时设置 API 与测试接口（`runtime/server.py`）
- `GET /settings/runtime` 返回 `notify_channel`、`notify_webhook_format`、`notify_webhook_set`（布尔值，避免泄露含 token 的完整 Webhook URL）。
- `PUT /settings/runtime` 校验并热更新 `NOTIFY_CHANNEL`、`NOTIFY_WEBHOOK_FORMAT`、`NOTIFY_WEBHOOK`（支持留空保留原值或显式清空）。
- 新增 `POST /settings/notify/test`：发送一条测试通知并返回投递结果，供设置页面即时验证。

### 阶段三：桌面端设置 UI 与事件提示（`desktop/web/workbench.html`、`desktop/web/workbench.js`）
- 在「Agent 运行时与预算设置」弹窗中增加「通知推送」配置区：渠道下拉框、Webhook 格式下拉框、Webhook URL 输入框（已保存时提示留空保留）以及「发送测试通知」按钮。
- 前端消费 `notify.sent` 流式事件，在当前会话显示轻提示。

### 阶段四：测试与桌面端重建
- 新增 `tests/test_notify.py` 覆盖多平台 payload、渠道降级、桌面通知容错及 `/settings/runtime` + `/settings/notify/test` 接口。
- 运行回归测试与 `desktop` 前端检查，通过后执行 `cd desktop && npm run build` 更新 `阿序 · Axu.app`。
