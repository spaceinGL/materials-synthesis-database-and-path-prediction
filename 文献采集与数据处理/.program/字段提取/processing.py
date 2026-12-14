"""字段提取阶段。缓存逐页解析，提取原文证据，保存和应用人工操作。"""

import re
import shutil
import subprocess
import tempfile
import tomllib
from collections import defaultdict
from pathlib import Path

from workflow import file_path, file_rows, issue, load, pack, stable_id
from 文献采集.collect import sha256
from 字段提取.extract import MANUAL_FIELDS, OPERATIONS, compact, extract_records, parse_pages, process_document

TEMPLATES = Path(__file__).with_name("字段模板.toml")
BRANCH = re.compile(r"\b(?:two[- ]step sintering|spark plasma sintering|conventional sintering)\b", re.I)


def fields():
    with TEMPLATES.open("rb") as stream:
        config = tomllib.load(stream)
    for name in MANUAL_FIELDS:
        config["fields"].setdefault(name, {"label": name, "terms": []})
    return config


def page_rows(db, file):
    base = {"file_id": file["id"], "doc_id": file["doc_id"], "sha256": file["digest"], "doi": file["doi"]}
    return [{**base, "page": row[0], "raw_text": row[1], "text": row[2]}
            for row in db.execute("SELECT number,raw_text,text FROM pages WHERE file_id=? ORDER BY number", (file["id"],))]


def parsed_pages(file, root, ocr=False):
    path = file_path(file, root)
    asset = {"file_id": file["id"], "sha256": file["digest"], "doc_id": file["doc_id"], "doi": file["doi"]}
    pages = list(parse_pages(asset, path))
    if not pages:
        raise ValueError("PDF 没有页面")
    if not ocr or all(row["text"] for row in pages):
        return pages
    with tempfile.TemporaryDirectory() as directory:
        copy = Path(directory) / "searchable.pdf"
        executable = shutil.which("ocrmypdf")
        if not executable:
            raise ValueError("缺少 ocrmypdf，无法执行显式要求的 OCR")
        task = subprocess.run([executable, "--skip-text", str(path), str(copy)], check=False,
                              capture_output=True, text=True, timeout=300)
        if task.returncode:
            raise ValueError("OCR 失败：" + task.stderr[-1500:])
        recovered = list(parse_pages({**asset, "sha256": sha256(copy)}, copy))
        if len(recovered) != len(pages):
            raise ValueError("OCR 前后页数不一致")
        return [original if original["text"] else {**original, "text": new["text"], "raw_text": new["raw_text"]}
                for original, new in zip(pages, recovered)]


def branch_conflict(binding, pages):
    """第一版已知误判。沿用此前路线时，检查中间是否已明确切入另一分支。"""
    sample = binding.get("sample_evidence")
    step = binding["step_evidence"]
    label = binding["sample_id"]
    if label not in {"CS", "SPS"} or not sample or sample["page"] != step["page"]:
        return None
    text = pages[step["page"]]["text"]
    mentions = list(BRANCH.finditer(text[sample["end"]:step["start"]]))
    if not mentions:
        return None
    route = mentions[-1].group()
    expected = {"CS": "conventional sintering", "SPS": "spark plasma sintering"}[label]
    return route if route.casefold() != expected else None


def process_files(db, root, ids=None, force=False, ocr=False, *, progress=None):
    """逐份 PDF 写入事务。单篇失败时保留错误，其余输入继续执行。"""
    import pypdf

    processed = 0
    parse_revision = stable_id(Path(__file__).read_text(encoding="utf-8"), pypdf.__version__, bool(ocr))
    extract_revision = stable_id(Path(__file__).read_text(encoding="utf-8"), Path(__file__).with_name("extract.py").read_text(encoding="utf-8"))
    files = [file for file in file_rows(db, ids) if file["status"] != "excluded"]
    for index, file in enumerate(files, 1):
        file_id = file["id"]
        if progress:
            progress(f"正在处理第 {index}/{len(files)} 份 PDF，已更新 {processed} 份")
        state = db.execute("SELECT parse_key,extract_key FROM processing WHERE file_id=?", (file_id,)).fetchone()
        parse_key = stable_id(file["digest"], parse_revision)
        extract_key = stable_id(parse_key, extract_revision, file["doi"])
        try:
            if sha256(file_path(file, root)) != file["digest"]:
                raise ValueError("PDF 与登记哈希不一致")
            if force or not state or state["parse_key"] != parse_key:
                pages = parsed_pages(file, root, ocr)
                db.execute("DELETE FROM pages WHERE file_id=?", (file_id,))
                db.executemany("INSERT INTO pages VALUES (?,?,?,?)",
                               ((file_id, row["page"], row["raw_text"], row["text"]) for row in pages))
            elif state["extract_key"] == extract_key:
                continue
            else:
                pages = page_rows(db, file)
            by_page = {page["page"]: page for page in pages}
            auto, review, bindings = process_document(pages)
            records = extract_records(pages, auto)
            db.execute("DELETE FROM issues WHERE stage='extract' AND subject=?", (file_id,))
            for index, item in enumerate(review):
                issue(db, "extract", file_id, f"{item['reason']}:{index+1}", item)
            for page in pages:
                if not page["text"]:
                    issue(db, "extract", file_id, f"no_text:{page['page']}", {"page": page["page"]})
            for record, block, binding in zip(records, auto, bindings):
                record["block_id"] = stable_id(file["digest"], block)
                conflict = branch_conflict(binding, by_page)
                if conflict:
                    record["blocked"] = True
                    issue(db, "extract", file_id, "route_changed:" + record["block_id"],
                          {"page": record["page"], "block_id": record["block_id"],
                           "candidate_route": conflict, "quote": record["block_quote"]})
            db.execute("INSERT OR REPLACE INTO extracted VALUES (?,?,?,?)",
                       (file_id, pack(auto), pack(bindings), pack(records)))
            db.execute("INSERT OR REPLACE INTO processing VALUES (?,?,?)", (file_id, parse_key, extract_key))
            processed += 1
        except Exception as error:
            db.rollback()
            db.execute("DELETE FROM extracted WHERE file_id=?", (file_id,))
            db.execute("DELETE FROM processing WHERE file_id=?", (file_id,))
            issue(db, "extract", file_id, "processing_error", {"error": str(error)})
        db.commit()
    return processed


def locate(db, file, field="", words="", pages=None):
    """在页文本中按字段别名或自定义搜索词返回可直接复核的上下文。"""
    config = fields()["fields"]
    terms = [term.strip() for term in words.split("|") if term.strip()]
    terms = terms or config.get(field, {}).get("terms", [])
    matches = []
    for row in page_rows(db, file):
        if pages and row["page"] not in pages:
            continue
        text = row["text"]
        for term in sorted(set(terms), key=len, reverse=True):
            pattern = re.escape(term)
            if term.isascii() and term.isalnum():
                pattern = r"\b" + pattern + r"\b"
            for found in re.finditer(pattern, text, re.I):
                start = max(0, found.start() - 100)
                end = min(len(text), found.end() + 180)
                if any(hit["page"] == row["page"] and hit["start"] <= found.start() < hit["end"] for hit in matches):
                    continue
                matches.append({"page": row["page"], "term": found.group(), "start": start,
                                "end": end, "quote": text[start:end]})
    return sorted(matches, key=lambda hit: (hit["page"], hit["start"]))[:150]


def required_text(data, name):
    value = str(data.get(name, "")).strip()
    if not value:
        raise ValueError(f"请填写 {name}")
    return value


def annotate(db, file, data):
    """保存经验证的人工判断。正文定位或图表定位二选一，规则输出独立保存。"""
    action = data.get("action")
    if action not in {"add", "replace", "confirm", "exclude", "reassign", "reset", "withdraw"}:
        raise ValueError("未知复核操作")
    reason = required_text(data, "reason")
    target = None
    payload = {"reason": reason, "digest": file["digest"]}
    if action == "withdraw":
        added = int(required_text(data, "annotation_id"))
        if not db.execute("SELECT 1 FROM annotations WHERE id=? AND file_id=? AND action='add'",
                          (added, file["id"])).fetchone():
            raise ValueError("该记录不是此 PDF 的补录项")
        payload["annotation_id"] = added
    elif action != "add":
        target = required_text(data, "target")
        extracted = db.execute("SELECT records FROM extracted WHERE file_id=?", (file["id"],)).fetchone()
        record = next((row for row in load(extracted[0]) if row["block_id"] == target), None) if extracted else None
        if record is None:
            raise ValueError("目标片段已变化，请重新加载")
        if action == "replace":
            index = int(required_text(data, "observation_index"))
            if not 0 <= index < len(record["observations"]):
                raise ValueError("请选择要修订的自动字段")
            payload.update(index=index, original_field=record["observations"][index]["field"])
    if action in {"add", "reassign"}:
        payload.update({name: required_text(data, name) for name in
                        ("sample_id", "experiment_id", "step_id", "operation")})
        if payload["operation"] not in OPERATIONS:
            raise ValueError("未知工序")
    if action in {"add", "replace", "reassign"}:
        page = int(data.get("page") or 0)
        source = next((row for row in page_rows(db, file) if row["page"] == page), None)
        if source is None:
            raise ValueError("请选择已解析的 PDF 页")
        quote = compact(data.get("quote") or "")
        locator = (data.get("locator") or "").strip()
        evidence = {"quote": quote}
        if quote and quote in source["text"]:
            start = data.get("start")
            if start is None or start == "":
                if source["text"].count(quote) != 1:
                    raise ValueError("引文在该页多次出现，请扩大选区或直接从页文本选中")
                start = source["text"].index(quote)
            start = int(start)
            if start < 0 or source["text"][start:start+len(quote)] != quote:
                raise ValueError("引文位置与当前文本不一致，请重新选中")
            evidence.update(start=start, end=start+len(quote))
        elif not locator:
            raise ValueError("正文引文必须可定位。图表或无法选中的文本可填写表号、行列、图号或区域描述")
        if locator:
            evidence["locator"] = locator
        payload.update(page=page, evidence=evidence)
    if action in {"add", "replace"}:
        field = required_text(data, "field")
        if field not in fields()["fields"]:
            raise ValueError("请在字段模板中登记字段")
        payload["observation"] = {"field": field, "raw_value": required_text(data, "value"),
                                  "unit_raw": data.get("unit") or None, "origin": "manual",
                                  "qualified_value": bool(data.get("qualified")),
                                  "conditions": (data.get("conditions") or "").strip(),
                                  "evidence": payload["evidence"]}
    cursor = db.execute("INSERT INTO annotations (file_id,action,target,payload) VALUES (?,?,?,?)",
                        (file["id"], action, target, pack(payload)))
    return cursor.lastrowid


def observations(db):
    """应用最新人工判断，旧记录和被阻挡的自动候选保留在数据库。"""
    decisions = defaultdict(dict)
    replacements = defaultdict(dict)
    manual = []
    files = {row["id"]: row for row in file_rows(db)}
    db.execute("DELETE FROM issues WHERE stage='annotation'")
    stored = {row["file_id"]: load(row["records"]) for row in db.execute("SELECT file_id,records FROM extracted")}
    blocks = {file_id: {row["block_id"] for row in records} for file_id, records in stored.items()}
    withdrawn = {load(row[0])["annotation_id"] for row in
                 db.execute("SELECT payload FROM annotations WHERE action='withdraw'")}
    for row in db.execute("SELECT * FROM annotations ORDER BY id"):
        if row["action"] == "withdraw" or row["id"] in withdrawn:
            continue
        file = files[row["file_id"]]
        payload = load(row["payload"])
        if file["status"] == "excluded" or payload["digest"] != file["digest"]:
            continue
        if row["target"] and row["target"] not in blocks.get(file["id"], set()):
            issue(db, "annotation", file["id"], f"block_changed:{row['id']}", payload)
            continue
        if "evidence" in payload and "start" in payload["evidence"]:
            evidence = payload["evidence"]
            page = db.execute("SELECT text FROM pages WHERE file_id=? AND number=?",
                              (file["id"], payload["page"])).fetchone()
            if not page or page[0][evidence["start"]:evidence["end"]] != evidence["quote"]:
                issue(db, "annotation", file["id"], f"evidence_changed:{row['id']}", payload)
                continue
        if row["action"] == "replace":
            replacements[row["target"]][payload["index"]] = (payload, row["id"])
            continue
        if row["action"] == "reset":
            replacements.pop(row["target"], None)
        if row["action"] != "add":
            decisions[file["id"]][row["target"]] = (row["action"], payload, row["id"])
            continue
        source = {key: payload[key] for key in ("page", "sample_id", "experiment_id", "step_id", "operation")}
        manual.append({**source, "file_id": file["id"], "doc_id": file["doc_id"], "doi": file["doi"],
                       "sha256": file["digest"], "block_quote": payload["evidence"]["quote"],
                       "review_status": "confirmed", "annotation_id": row["id"],
                       "review_reason": payload["reason"], "observations": [payload["observation"]]})
    for file_id, records in stored.items():
        if files[file_id]["status"] == "excluded":
            continue
        for record in records:
            action, payload, annotation_id = decisions[file_id].get(record["block_id"], ("reset", {}, None))
            if action == "exclude" or (record.get("blocked") and action not in {"reassign", "confirm"}):
                continue
            if action == "reassign":
                record.update({key: payload[key] for key in ("sample_id", "experiment_id", "step_id", "operation")})
                record["assignment_evidence"] = {"page": payload["page"], **payload["evidence"]}
            if action in {"reassign", "confirm"}:
                record.update(review_status="confirmed", annotation_id=annotation_id, review_reason=payload["reason"])
            overrides = replacements.get(record["block_id"], {})
            if overrides:
                items = record["observations"]
                record["observations"] = [item for index, item in enumerate(items) if index not in overrides]
                for index, (revision, editor_id) in overrides.items():
                    if index >= len(items) or items[index]["field"] != revision["original_field"]:
                        issue(db, "annotation", file_id, f"field_changed:{editor_id}", revision)
                        if index < len(items):
                            record["observations"].append(items[index])
                        continue
                    yield {**record, "page": revision["page"], "review_status": "confirmed",
                           "annotation_id": editor_id, "review_reason": revision["reason"],
                           "observations": [revision["observation"]]}
            record.pop("blocked", None)
            yield record
    yield from manual
