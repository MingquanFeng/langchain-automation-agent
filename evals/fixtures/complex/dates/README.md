# 活动查询

项目使用 FastAPI，启动入口为 `main:app`。活动记录来自 `records.ROWS`，不同工作区的数据交错存放。接口只返回当前工作区 alpha 的记录。

## 兼容约定

- `GET /events` 保留原记录结构、UTC 倒序及 `offset`、`limit` 分页，默认每页 2 条。非法分页参数返回 HTTP 422。
- 日期查询参数约定为 `start` 和 `end`，格式为 `YYYY-MM-DD`，任一端可省略。以 UTC 自然日为准，包含首尾日。非法日期和逆序区间返回 HTTP 400 或 422。
