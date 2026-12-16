"""本地工作台的阶段任务和结果查询。"""

import sqlite3
import threading
from contextlib import contextmanager
from datetime import date
from uuid import uuid4

from cli import (API_KEYS, DEFAULTS, choose_document, import_link, normalize_settings, replay,
                 resolve_doc, start_run, use_api_keys, workflow)
from workflow import DATABASE, connect, load
from workspaces import (access, current_workspace, manage_workspaces, open_workspace,
                        reset_snapshot, reset_workspace)
from 文献采集.library import PUBLICATION_TYPES, doi_lookup, fetch_document, fulltext_summary, has_main, migrate_v1
from 字段提取.processing import fields, process_files
from 数据清洗.report import queue, rebuild


EXPORTS = {"results": "清洗结果.csv", "issues": "待复核.csv"}
JOB_LABELS = {"search": "检索文献", "fetch": "获取正文", "doi": "登记 DOI", "link": "导入链接",
              "select": "更新纳入状态",
              "resume": "继续采集", "replay": "重跑全文候选", "extract": "字段提取", "clean": "数据清洗"}


class BusyError(RuntimeError):
    pass


class WorkspaceChanged(BusyError):
    def __init__(self):
        super().__init__("工作区已变更，请刷新页面后继续")


class Tasks:
    """逐个运行本服务的写入操作。刷新网页后仍能看到正在执行的任务。"""

    def __init__(self, root):
        self.project = root.parent.parent
        self.bind(root)
        self.write_lock = threading.Lock()
        self.state_lock = threading.Lock()
        self.latest = {}
        self.number = 0

    def bind(self, root):
        self.root = root
        self.identity = (root / DATABASE).stat().st_ino
        self.session = uuid4().hex

    def check(self, session):
        database = self.root / DATABASE
        if session != self.session or not database.exists() or database.stat().st_ino != self.identity:
            raise WorkspaceChanged()
        return open_workspace(self.project, self.root.name)

    @contextmanager
    def reading(self, session, *, fresh_page=False):
        with access(self.project):
            if fresh_page:
                # 其他进程可能已重命名或还原工作区。仅新页面可以重新绑定。
                try:
                    self.check(self.session)
                except WorkspaceChanged:
                    with self.writing(), self.state_lock:
                        self.bind(open_workspace(self.project, current_workspace(self.project)))
                        self.latest = {}
                session = self.session
            yield self.check(session)

    def change_workspace(self, session, action, name, revision=None):
        if action not in ("new", "use", "rename", "reset"):
            raise ValueError("未知的工作区操作")
        with self.writing(), access(self.project, exclusive=True):
            original = self.check(session)
            warning = None
            if action == "use":
                initialize_library(open_workspace(self.project, name))
            if action == "reset":
                # 输入的名称只用于确认，不能用它选择清空目标。
                root = original
                warning = reset_workspace(root, name, revision)
            elif action == "rename":
                root = manage_workspaces(self.project, action, original.name, name)
            else:
                root = manage_workspaces(self.project, action, name)
            with self.state_lock:
                self.latest = {"status": "error", "message": warning} if warning else {}
                self.bind(root)
            return root.name

    def claim(self):
        if not self.write_lock.acquire(blocking=False):
            raise BusyError("当前工作台正在执行任务，请在任务完成后重试")

    @contextmanager
    def writing(self):
        self.claim()
        try:
            yield
        finally:
            self.write_lock.release()

    def snapshot(self):
        with self.state_lock:
            return dict(self.latest)

    def start(self, kind, data):
        label = JOB_LABELS[kind]
        self.claim()
        try:
            with self.state_lock:
                self.number += 1
                job = {"id": self.number, "kind": kind, "status": "running", "message": label + "正在运行"}
                thread = threading.Thread(target=self.run, args=(kind, data), daemon=True)
                thread.start()
                self.latest = job
            return job.copy()
        except BaseException:
            self.write_lock.release()
            raise

    def progress(self, message):
        with self.state_lock:
            self.latest["message"] = message

    def run(self, kind, data):
        outcome = {"status": "error", "message": "任务出错，请查看启动工作台的终端"}
        try:
            with self.reading(self.session) as root:
                message, result = perform(root, kind, data, self.progress)
            outcome = {"status": "done", "message": message, "result": result}
        except (OSError, ValueError, TypeError, KeyError, RuntimeError, sqlite3.Error) as error:
            outcome = {"status": "error", "message": str(error)}
        finally:
            with self.state_lock:
                self.latest = {**self.latest, **outcome}
                self.write_lock.release()


def initialize_library(root):
    with connect(root / DATABASE) as db:
        if not db.execute("SELECT 1 FROM documents LIMIT 1").fetchone():
            migrate_v1(db, root)


def collection_defaults():
    return {**{key: DEFAULTS[key] for key in ("sources", "since", "max_candidates", "max_pdfs")},
            "until": date.today().isoformat(), "types": list(PUBLICATION_TYPES.items()),
            "api_keys": {provider: {"label": label, "variable": variable}
                         for provider, (label, variable) in API_KEYS.items()}}


def credentials(data):
    values = data.get("api_keys", {})
    if not isinstance(values, dict):
        raise ValueError("API 密钥应按来源提供")
    keys = {}
    for _, variable in API_KEYS.values():
        value = values.get(variable, "")
        if not isinstance(value, str) or len(value) > 2048 or "\r" in value or "\n" in value:
            raise ValueError("API 密钥格式无效")
        if value.strip():
            keys[variable] = value.strip()
    return keys


def collect_options(data):
    options = {key: data[key] for key in ("since", "until", "max_candidates", "max_pdfs",
                                          "sources", "publication_types", "queries") if key in data}
    if not options.get("queries"):
        raise ValueError("请至少填写一条检索式")
    if not isinstance(options.get("sources"), list) or any(not isinstance(item, str) for item in options["sources"]):
        raise ValueError("请选择要检索的数据库")
    for key in ("max_candidates", "max_pdfs"):
        if key in options and type(options[key]) is not int:
            raise ValueError("候选及 PDF 上限须为整数")
    return {**normalize_settings(options), "command": "collect", "offline": False}


def perform(root, kind, data, progress):
    with connect(root / DATABASE) as db:
        if kind == "search":
            run = start_run(db, root, collect_options(data), credentials(data), progress)
        elif kind == "replay":
            run = replay(db, root, int(data["run"]), data.get("max_pdfs"), credentials(data), progress)
        elif kind == "resume":
            run = int(data["run"])
            api_keys = credentials(data)
            row = db.execute("SELECT settings,status FROM runs WHERE id=?", (run,)).fetchone()
            if not row or row["status"] == "done":
                raise ValueError("找不到可继续的采集轮次")
            cfg = load(row["settings"])
            if cfg.get("command") != "collect":
                raise ValueError("请选择文献采集轮次继续")
            db.execute("UPDATE runs SET status='running' WHERE id=?", (run,))
            db.commit()
            workflow(db, root, run, cfg, api_keys, progress)
        elif kind == "fetch":
            doc = resolve_doc(db, data["doc"])
            run = data.get("run")
            if not db.execute("SELECT 1 FROM run_candidates WHERE run_id=? AND doc_id=?", (run, doc)).fetchone():
                run = None
            if has_main(db, root, doc):
                return "该文献已有正文 PDF", {"doc": doc}
            with use_api_keys(credentials(data)):
                file = fetch_document(db, root, doc, run)
            return ("已获取正文 PDF" if file else "本轮未取得正文，请查看全文状态或导入本地 PDF",
                    {"file": file, "doc": doc})
        elif kind == "doi":
            doc = doi_lookup(db, data["doi"])
            return "已登记 DOI", {"doc": doc}
        elif kind == "link":
            role = data.get("role", "main")
            if role not in {"main", "supplement"} or (role == "supplement" and not data.get("doc")):
                raise ValueError("导入补充材料时请填写所属文献的 DOI 或标识")
            with use_api_keys(credentials(data)):
                doc, file = import_link(db, root, data["url"], data.get("doc"), role)
            return ("已导入 PDF" if file else "已登记 DOI"), {"doc": doc, "file": file}
        elif kind == "select":
            if data["status"] not in {"included", "candidate", "excluded"}:
                raise ValueError("未知的文献纳入状态")
            count, pending = choose_document(db, root, data["doc"], data["status"])
            return f"已更新纳入状态，清洗结果 {count} 项，待复核 {pending} 项", {}
        elif kind == "extract":
            file = data.get("file")
            if file is not None and (not isinstance(file, str) or not file):
                raise ValueError("请选择要提取的 PDF")
            count = process_files(db, root, [file] if file else None, bool(data.get("force")),
                                  bool(data.get("ocr")), progress=progress)
            return f"已更新 {count} 份 PDF。可查看提取问题，或到数据清洗页刷新结果。", {"file": file}
        elif kind == "clean":
            count, pending = rebuild(db, root)
            return f"清洗结果 {count} 项，待复核 {pending} 项", {}
        summary = fulltext_summary(db, run)
        errors = db.execute("SELECT count(DISTINCT provider) FROM searches WHERE run_id=? AND status!='ok'",
                            (run,)).fetchone()[0]
        message = f"第 {run} 轮完成，{summary['candidates']} 条候选"
        if errors:
            message += f"，{errors} 个来源有失败或跳过记录"
        return message, {"run": run}


def counts(db):
    return dict(db.execute("""SELECT (SELECT count(*) FROM documents) AS documents,
                                     (SELECT count(*) FROM files) AS files,
                                     (SELECT count(*) FROM extracted) AS extracted,
                                     (SELECT count(*) FROM cleaned) AS cleaned""").fetchone())


def reset_preview(root, db):
    db.execute("BEGIN")
    totals = counts(db)
    totals.update(db.execute("""SELECT (SELECT count(*) FROM runs) AS runs,
                                       (SELECT count(*) FROM annotations) AS annotations""").fetchone())
    files, revision = reset_snapshot(root)
    totals["pdfs"] = sum(path.suffix.lower() == ".pdf" for path in files)
    return {"counts": totals, "revision": revision}


def collection_view(db, root, selected):
    runs = [dict(row) for row in db.execute(
        """SELECT id,started,status,
                  (SELECT count(*) FROM run_candidates WHERE run_id=runs.id) AS candidates,
                  coalesce(json_extract(settings, '$.command'), '') AS command
           FROM runs
           WHERE json_extract(settings, '$.command')='collect'
                  OR EXISTS (SELECT 1 FROM searches WHERE run_id=runs.id)
                  OR EXISTS (SELECT 1 FROM run_candidates WHERE run_id=runs.id)
           ORDER BY id DESC""")]
    if selected == "latest":
        selected = runs[0]["id"] if runs else None
    elif selected:
        selected = int(selected)
        if not any(run["id"] == selected for run in runs):
            raise ValueError("找不到该采集轮次")
    else:
        selected = None
    registered = {}
    for row in db.execute("SELECT doc_id,path,role FROM files"):
        if (root / row["path"]).is_file():
            tally = registered.setdefault(row["doc_id"], {"main": 0, "supplement": 0})
            if row["role"] in tally:
                tally[row["role"]] += 1
    rows = db.execute(
        """SELECT d.id,d.title,d.doi,d.year,d.status,
                  (SELECT group_concat(DISTINCT provider) FROM sources WHERE doc_id=d.id) AS sources,
                  (SELECT group_concat(DISTINCT json_extract(payload, '$.publication_type'))
                   FROM sources WHERE doc_id=d.id) AS publication_types,
                  f.status AS fulltext_status,f.detail AS fulltext_detail,i.detail AS missing_detail
           FROM documents d
           LEFT JOIN run_candidates c ON c.doc_id=d.id AND c.run_id=:run
           LEFT JOIN fulltext_results f ON f.doc_id=d.id AND f.run_id=coalesce(
                :run, (SELECT max(run_id) FROM fulltext_results WHERE doc_id=d.id))
           LEFT JOIN issues i ON i.stage='collect' AND i.subject=d.id AND i.code='fulltext_missing'
           WHERE :run IS NULL OR c.run_id=:run
           ORDER BY c.rowid,d.rowid""", {"run": selected})
    documents = []
    for row in rows:
        missing = load(row["missing_detail"]) if row["missing_detail"] else {}
        entry = {**dict(row), "pdfs": registered.get(row["id"], {"main": 0, "supplement": 0})}
        entry.pop("missing_detail")
        entry["fulltext_detail"] = load(row["fulltext_detail"]) if row["fulltext_detail"] else missing
        entry["fulltext_status"] = row["fulltext_status"] or missing.get("status")
        documents.append(entry)
    searches = [{**dict(row), "detail": load(row["detail"])} for row in db.execute(
        "SELECT provider,query,status,detail FROM searches WHERE run_id=? ORDER BY rowid", (selected,))]
    return {"runs": runs, "run": selected, "documents": documents, "searches": searches,
            "summary": fulltext_summary(db, selected) if selected else None}


def clean_view(db, root):
    return {"results": [load(row[0]) for row in db.execute("SELECT payload FROM cleaned ORDER BY rowid")],
            "issues": list(queue(db)),
            "field_labels": {key: value["label"] for key, value in fields()["fields"].items()},
            "files": [row[0] for row in db.execute("SELECT id FROM files")],
            "exports": {key: (root / "数据清洗" / name).is_file() for key, name in EXPORTS.items()}}
