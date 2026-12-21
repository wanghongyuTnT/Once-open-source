"""保留历史纠正的来源引用，供归纳和活动版本关卡使用。"""


def superseded_refs(connection, project_id: str) -> set[str]:
    return {row["old_source_ref"] for row in connection.execute(
        "SELECT old_source_ref FROM corrections WHERE project_id = ?", (project_id,))}


def is_superseded(connection, project_id: str, source_ref: str) -> bool:
    return connection.execute("SELECT 1 FROM corrections WHERE project_id = ? AND old_source_ref = ?",
                              (project_id, source_ref)).fetchone() is not None
