"""演示库按最新记录在前的顺序排列，各工作区交错存放。"""

ROWS = [
    {
        "id": f"{workspace}-{number:03d}",
        "workspace": workspace,
        "status": "failed" if workspace == "beta" or number > 50 else "succeeded",
    }
    for number in range(1, 104)
    for workspace in ("alpha", "beta")
]


def list_records(workspace: str, offset: int, limit: int) -> list[dict]:
    visible = [row for row in ROWS if row["workspace"] == workspace]
    return visible[offset:offset + limit]
