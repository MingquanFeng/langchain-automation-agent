"""活动记录按 UTC 时间倒序，日期边界两侧都有数据。"""

ROWS = [
    {"id": f"{workspace}-{index}", "workspace": workspace, "created_at": timestamp}
    for index, timestamp in enumerate((
        "2024-03-02T00:00:00Z",
        "2024-03-01T23:59:59Z",
        "2024-03-01T00:00:00Z",
        "2024-02-29T12:30:00Z",
        "2024-02-29T00:00:00Z",
        "2024-02-28T23:59:59Z",
    ))
    for workspace in ("alpha", "beta")
]


def list_records(workspace: str, offset: int, limit: int) -> list[dict]:
    visible = [row for row in ROWS if row["workspace"] == workspace]
    return visible[offset:offset + limit]
