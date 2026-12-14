"""共享 SQLite 存储。管理文献标识、阶段状态和人工记录，不执行业务规则。"""

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATABASE = Path(".state") / "workflow.sqlite"

# 同一 DOI 只占一条文献记录。同一论文可关联多个来源、附件和文件版本。
SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    id TEXT PRIMARY KEY, doi TEXT UNIQUE, title TEXT, year INTEGER, status TEXT NOT NULL DEFAULT 'candidate'
);
CREATE TABLE IF NOT EXISTS sources (
    provider TEXT NOT NULL, external_id TEXT NOT NULL, doc_id TEXT NOT NULL REFERENCES documents(id),
    payload TEXT NOT NULL, PRIMARY KEY(provider, external_id)
);
CREATE TABLE IF NOT EXISTS files (
    id TEXT PRIMARY KEY, doc_id TEXT NOT NULL REFERENCES documents(id), digest TEXT NOT NULL,
    path TEXT NOT NULL, role TEXT NOT NULL, provenance TEXT NOT NULL, UNIQUE(doc_id, digest, role)
);
CREATE TABLE IF NOT EXISTS file_sources (
    file_id TEXT NOT NULL REFERENCES files(id), payload TEXT NOT NULL, PRIMARY KEY(file_id, payload)
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY, started TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, settings TEXT NOT NULL,
    status TEXT NOT NULL, collected INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS searches (
    run_id INTEGER NOT NULL REFERENCES runs(id), provider TEXT NOT NULL, query TEXT NOT NULL,
    params TEXT NOT NULL, status TEXT NOT NULL, detail TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS run_candidates (
    run_id INTEGER NOT NULL REFERENCES runs(id), doc_id TEXT NOT NULL REFERENCES documents(id),
    profile TEXT NOT NULL, PRIMARY KEY(run_id, doc_id)
);
CREATE TABLE IF NOT EXISTS fulltext_results (
    run_id INTEGER NOT NULL, doc_id TEXT NOT NULL, status TEXT NOT NULL, detail TEXT NOT NULL,
    PRIMARY KEY(run_id, doc_id),
    FOREIGN KEY(run_id, doc_id) REFERENCES run_candidates(run_id, doc_id)
);
CREATE TABLE IF NOT EXISTS pages (
    file_id TEXT NOT NULL REFERENCES files(id), number INTEGER NOT NULL, raw_text TEXT NOT NULL,
    text TEXT NOT NULL, PRIMARY KEY(file_id, number)
);
CREATE TABLE IF NOT EXISTS processing (
    file_id TEXT PRIMARY KEY REFERENCES files(id), parse_key TEXT, extract_key TEXT
);
CREATE TABLE IF NOT EXISTS extracted (
    file_id TEXT PRIMARY KEY REFERENCES files(id), blocks TEXT NOT NULL, bindings TEXT NOT NULL,
    records TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS annotations (
    id INTEGER PRIMARY KEY, file_id TEXT NOT NULL REFERENCES files(id), created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    action TEXT NOT NULL, target TEXT, payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS issues (
    stage TEXT NOT NULL, subject TEXT NOT NULL, code TEXT NOT NULL, detail TEXT NOT NULL,
    PRIMARY KEY(stage, subject, code)
);
CREATE TABLE IF NOT EXISTS cleaned (
    id TEXT PRIMARY KEY, file_id TEXT NOT NULL REFERENCES files(id), payload TEXT NOT NULL
);
"""


def pack(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def load(value):
    return json.loads(value)


def stable_id(*parts):
    return hashlib.sha256(pack(parts).encode()).hexdigest()[:24]


@contextmanager
def connect(path, *, create=False):
    """每次调用独立连接，允许命令行和本地复核同时读取结果。"""
    mode = "rwc" if create else "rw"
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=" + mode, uri=True, timeout=20)
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(SCHEMA)
        yield db
        db.commit()
    finally:
        db.close()


def issue(db, stage, subject, code, detail):
    db.execute("INSERT OR REPLACE INTO issues VALUES (?, ?, ?, ?)", (stage, subject, code, pack(detail)))


def file_rows(db, ids=None):
    if ids:
        missing = set(ids) - {row["id"] for row in db.execute("SELECT id FROM files")}
        if missing:
            raise ValueError("找不到 PDF 标识 " + ", ".join(sorted(missing)))
    rows = db.execute("""SELECT files.*, documents.doi, documents.title, documents.status,
                        (SELECT profile FROM run_candidates WHERE doc_id=files.doc_id
                         ORDER BY run_id DESC LIMIT 1) AS profile
                        FROM files JOIN documents ON documents.id=files.doc_id ORDER BY files.rowid""")
    return [dict(row) for row in rows if ids is None or row["id"] in ids]


def file_path(row, root):
    path = root / row["path"]
    if not path.resolve().is_relative_to((root / "文献采集").resolve()):
        raise ValueError("PDF 文件不在当前工作区的文献目录")
    return path
