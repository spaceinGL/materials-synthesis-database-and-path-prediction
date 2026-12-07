"""将有效观测清洗后写入 SQLite，按需生成结果与跨阶段复核 CSV。"""

import csv
import os
import re
import tempfile
from pathlib import Path

from workflow import ROOT, issue, load, pack
from 字段提取.processing import observations
from 数据清洗.clean import clean_records

RESULT_COLUMNS = ("observation_id", "doc_id", "doi", "file_id", "page", "sample_id",
                  "experiment_id", "step_id", "operation", "field", "raw_value", "unit_raw",
                  "value_standard", "unit_standard", "conditions", "origin", "review_status",
                  "quote", "locator", "start", "end", "issues", "review_reason", "assignment_evidence")
QUEUE_COLUMNS = ("stage", "subject", "code", "page", "file_id", "quote", "detail")


def spreadsheet_value(value):
    if isinstance(value, (list, dict)):
        return pack(value)
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        if not re.fullmatch(r"[+-]?\d+(\.\d+)?", value):
            return "'" + value
    return value


def export_csv(path, columns, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", newline="", encoding="utf-8-sig", dir=path.parent,
                                     prefix=path.name, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            writer = csv.writer(stream)
            writer.writerow(columns)
            writer.writerows([spreadsheet_value(row.get(key)) for key in columns] for row in rows)
            stream.close()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def queue(db):
    for item in db.execute("SELECT * FROM issues ORDER BY stage, subject, code"):
        detail = load(item["detail"])
        if item["code"].startswith("route_changed:"):
            target = detail["block_id"]
            decision = db.execute("SELECT action FROM annotations WHERE file_id=? AND target=? ORDER BY id DESC LIMIT 1",
                                  (item["subject"], target)).fetchone()
            if decision and decision[0] in {"reassign", "exclude", "confirm"}:
                continue
        source = detail.get("step_evidence") or detail
        yield {**dict(item), "detail": detail, "page": source.get("page"),
               "file_id": source.get("file_id") or (item["subject"] if item["stage"] == "extract" else None),
               "quote": source.get("quote") or (detail.get("evidence") or {}).get("quote")}


def rebuild(db, root=ROOT):
    records, issues = clean_records(observations(db))
    db.execute("DELETE FROM cleaned")
    db.execute("DELETE FROM issues WHERE stage='clean'")
    for row in records:
        db.execute("INSERT INTO cleaned VALUES (?,?,?)", (row["observation_id"], row["file_id"], pack(row)))
    for i, row in enumerate(issues, 1):
        issue(db, "clean", row["file_id"], f"{row.get('issue') or ','.join(row['issues'])}:{i}", row)
    db.commit()
    result = root / "数据清洗"
    export_csv(result / "清洗结果.csv", RESULT_COLUMNS, ({**row, **row["evidence"]} for row in records))
    pending = list(queue(db))
    export_csv(result / "待复核.csv", QUEUE_COLUMNS, pending)
    return len(records), len(pending)
