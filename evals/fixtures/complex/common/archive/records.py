"""离线归档导出，旧格式没有分页。"""


def list_records(rows, workspace):
    return [row for row in rows if row["workspace"] == workspace]
