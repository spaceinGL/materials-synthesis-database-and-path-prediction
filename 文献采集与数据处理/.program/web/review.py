"""本地三阶段工作台 HTTP 服务及 PDF 复核端点。"""

import csv
import re
import sqlite3
import tempfile
import threading
import webbrowser
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from select import select
from time import monotonic
from urllib.parse import parse_qs, quote, urlsplit

from workbench import (BusyError, EXPORTS, JOB_LABELS, Tasks, WorkspaceChanged, clean_view,
                       collection_defaults, collection_view, counts, initialize_library, reset_preview)
from workflow import DATABASE, connect, file_path, file_rows, load, pack
from workspaces import access, names
from 文献采集.library import REQUIRED_API_KEYS, import_pdf, import_records
from 字段提取.extract import OPERATIONS
from 字段提取.processing import annotate, fields, locate, process_files
from 数据清洗.report import queue, rebuild

PAGE = Path(__file__).with_name("review.html")
ASSETS = {"/": (PAGE, "text/html"), "/workbench.js": (PAGE.with_name("workbench.js"), "text/javascript")}


class BrowserPages:
    """用每个页面的持续连接判断是否还有工作台标签页。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.connected = 0
        self.exit_after = None

    @contextmanager
    def watch(self):
        with self.lock:
            self.connected += 1
            self.exit_after = None
        try:
            yield
        finally:
            with self.lock:
                self.connected -= 1
                if not self.connected:
                    # 刷新或快速重开时，新页面仍有时间连接。
                    self.exit_after = monotonic() + 2

    def expired(self):
        with self.lock:
            return self.exit_after is not None and monotonic() >= self.exit_after


def handler_for(root, *, pages=None, tasks=None):
    pages = pages if pages is not None else BrowserPages()
    tasks = tasks if tasks is not None else Tasks(root)

    class ReviewHandler(BaseHTTPRequestHandler):
        def log_request(self, code="-", size="-"):
            # 日志不记录文件名、查找词或页面会话标识。
            self.log_message("%s %s %s", self.command, getattr(self, "path", "").partition("?")[0], code)

        def reply(self, data, status=200, kind="application/json; charset=utf-8", attachment=None):
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if attachment:
                self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(attachment))
            self.end_headers()
            self.wfile.write(data)

        def json_reply(self, value, status=200):
            self.reply(pack(value).encode(), status)

        def request_parts(self):
            expected = f"127.0.0.1:{self.server.server_port}"
            if self.headers.get("Host") != expected:
                raise ValueError("请使用服务终端给出的本机地址")
            if self.command == "POST" and self.headers.get("Origin") != f"http://{expected}":
                raise ValueError("提交必须来自本地工作台页面")
            url = urlsplit(self.path)
            return url.path, {key: values[0] for key, values in parse_qs(url.query).items()}

        def send_pdf(self, file, root):
            path = file_path(file, root).resolve()
            if not path.is_relative_to(root.resolve()):
                raise ValueError("PDF 文件不在当前工作区")
            with path.open("rb") as stream:
                size = path.stat().st_size
                start, end = 0, size - 1
                range_header = self.headers.get("Range")
                if range_header:
                    match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header)
                    if match is None or not any(match.groups()):
                        self.send_error(416)
                        return
                    if match[1]:
                        start, end = int(match[1]), min(int(match[2] or end), end)
                    else:
                        start = max(0, size - int(match[2]))
                    if start > end:
                        self.send_error(416)
                        return
                self.send_response(206 if range_header else 200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Disposition", "inline")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(end - start + 1))
                if range_header:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.end_headers()
                stream.seek(start)
                while start <= end:
                    chunk = stream.read(min(65536, end - start + 1))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    start += len(chunk)

        def watch_page(self):
            with pages.watch():
                try:
                    self.connection.settimeout(2)
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(b"retry: 500\n\n")
                    # 此连接专用于事件流。浏览器关闭连接时，套接字会变为可读。
                    previous = None
                    while not select([self.connection], [], [], 1)[0]:
                        if previous != tasks.session:
                            previous = tasks.session
                            self.wfile.write(f"event: workspace\ndata: {previous}\n\n".encode())
                        else:
                            self.wfile.write(b": alive\n\n")
                except OSError:
                    return

        def do_GET(self):
            try:
                route, params = self.request_parts()
                if route in ASSETS:
                    path, kind = ASSETS[route]
                    self.reply(path.read_bytes(), kind=kind + "; charset=utf-8")
                    return
                if route == "/api/page-session":
                    return self.watch_page()
                if route == "/favicon.ico":
                    return self.reply(b"", 204)
                fresh = route == "/api/overview" and "session" not in params
                with tasks.reading(params.get("session", tasks.session), fresh_page=fresh) as root:
                    if route == "/api/job":
                        return self.json_reply(tasks.snapshot())
                    if route == "/api/export":
                        name = EXPORTS.get(params.get("table"))
                        path = root / "数据清洗" / (name or "")
                        if not name or not path.is_file() or path.is_symlink():
                            return self.json_reply({"error": "请先运行数据清洗，生成导出文件"}, 404)
                        self.reply(path.read_bytes(), kind="text/csv; charset=utf-8", attachment=name)
                        return
                    with connect(root / DATABASE) as db:
                        if route == "/api/workspace/reset-preview":
                            return self.json_reply(reset_preview(root, db))
                        if route == "/api/overview":
                            return self.json_reply({"workspace": root.name, "workspaces": names(tasks.project),
                                                    "session": tasks.session, "counts": counts(db),
                                                    "collection": collection_defaults()})
                        if route == "/api/collection":
                            return self.json_reply(collection_view(db, root, params.get("run")))
                        if route == "/api/cleaning":
                            return self.json_reply(clean_view(db, root))
                        if route == "/api/library":
                            rows = file_rows(db)
                            issues = list(queue(db))
                            return self.json_reply({"workspace": root.name, "files": rows, "issues": issues, "templates": fields(),
                                                    "operations": sorted(OPERATIONS)})
                        if route not in {"/pdf", "/api/document", "/api/page", "/api/find"}:
                            self.send_error(404)
                            return
                        file = file_rows(db, [params["file"]])[0]
                        if route == "/pdf":
                            self.send_pdf(file, root)
                        elif route == "/api/page":
                            row = db.execute("SELECT text FROM pages WHERE file_id=? AND number=?",
                                             (file["id"], int(params["page"]))).fetchone()
                            self.json_reply({"text": row[0] if row else ""})
                        elif route == "/api/find":
                            self.json_reply(locate(db, file, params.get("field", ""), params.get("words", "")))
                        elif route == "/api/document":
                            result = db.execute("SELECT records,bindings FROM extracted WHERE file_id=?", (file["id"],)).fetchone()
                            records, bindings = (load(result[0]), load(result[1])) if result else ([], [])
                            annotations = [{"id": row["id"], "action": row["action"], "target": row["target"],
                                            "payload": load(row["payload"])}
                                           for row in db.execute("SELECT * FROM annotations WHERE file_id=? ORDER BY id", (file["id"],))]
                            pages = [row[0] for row in db.execute("SELECT number FROM pages WHERE file_id=? ORDER BY number", (file["id"],))]
                            self.json_reply({"pages": pages, "blocks": records, "bindings": bindings, "annotations": annotations})
            except WorkspaceChanged as error:
                self.json_reply({"error": str(error), "stale": True}, 409)
            except BusyError as error:
                self.json_reply({"error": str(error)}, 409)
            except (BrokenPipeError, ConnectionResetError):
                return
            except (OSError, ValueError, KeyError, sqlite3.Error) as error:
                self.json_reply({"error": str(error)}, 400)

        def import_upload(self, params, size, root):
            if not 0 < size <= 50 * 1024 * 1024:
                raise ValueError("工作台单个文件上传限 50 MiB")
            name = Path(params.get("name", "").replace("\\", "/")).name
            suffix = Path(name).suffix.lower()
            if suffix not in {".pdf", ".ris", ".csv", ".bib"}:
                raise ValueError("请选择 PDF、RIS、CSV 或 BibTeX 文件")
            role = params.get("role", "main")
            provider = params.get("source")
            if role not in {"main", "supplement"} or (provider and provider not in REQUIRED_API_KEYS):
                raise ValueError("未知的文件角色或题录来源")
            if suffix == ".pdf" and role == "supplement" and not params.get("doc"):
                raise ValueError("导入补充材料时请填写所属文献的 DOI 或标识")
            with tasks.writing(), tempfile.TemporaryDirectory() as directory:
                self.connection.settimeout(30)
                path = Path(directory) / name
                with path.open("wb") as stream:
                    while size:
                        chunk = self.rfile.read(min(size, 65536))
                        if not chunk:
                            raise ValueError("文件上传未完成")
                        stream.write(chunk)
                        size -= len(chunk)
                with connect(root / DATABASE) as db:
                    if suffix != ".pdf":
                        ids = import_records(db, path, provider=f"import:{provider}" if provider else None)
                        return {"documents": len(set(ids))}
                    file_id = import_pdf(db, root, path, params.get("doc"), role)
                    if params.get("process", "1") == "0":
                        return {"file_id": file_id}
                    db.commit()
                    process_files(db, root, [file_id])
                    return {"file_id": file_id, "counts": rebuild(db, root)}

        def do_POST(self):
            try:
                route, params = self.request_parts()
                size = int(self.headers.get("Content-Length", "0"))
                session = params.get("session")
                if route == "/api/import":
                    with tasks.reading(session) as root:
                        return self.json_reply(self.import_upload(params, size, root))
                if route not in {"/api/job", "/api/annotation", "/api/workspace"} or not 0 < size <= 256 * 1024:
                    raise ValueError("未知操作或数据量不受支持")
                data = load(self.rfile.read(size))
                if not isinstance(data, dict):
                    raise ValueError("请输入 JSON 对象")
                if route == "/api/workspace":
                    name = tasks.change_workspace(session, data.get("action"), data.get("name"), data.get("revision"))
                    return self.json_reply({"workspace": name})
                with tasks.reading(session) as root:
                    if route == "/api/job":
                        kind = data.get("kind")
                        if not isinstance(kind, str) or kind not in JOB_LABELS:
                            raise ValueError("未知的工作台任务")
                        return self.json_reply(tasks.start(kind, data), 202)
                    with tasks.writing(), connect(root / DATABASE) as db:
                        file = file_rows(db, [data["file"]])[0]
                        annotation = annotate(db, file, data)
                        db.commit()
                        result = rebuild(db, root)
                    self.json_reply({"annotation": annotation, "counts": result})
            except WorkspaceChanged as error:
                self.json_reply({"error": str(error), "stale": True}, 409)
            except (BrokenPipeError, ConnectionResetError):
                return
            except BusyError as error:
                self.json_reply({"error": str(error)}, 409)
            except (OSError, ValueError, KeyError, TypeError, RuntimeError, csv.Error, sqlite3.Error) as error:
                self.json_reply({"error": str(error)}, 400)

    return ReviewHandler


class WorkbenchServer(ThreadingHTTPServer):
    timeout = 0.25

    def __init__(self, port, root):
        self.pages = BrowserPages()
        self.tasks = Tasks(root)
        self.finished = False
        self.waiting_for_task = False
        super().__init__(("127.0.0.1", port), handler_for(root, pages=self.pages, tasks=self.tasks))

    def handle_timeout(self):
        if not self.pages.expired():
            self.waiting_for_task = False
        elif not self.tasks.write_lock.locked():
            self.finished = True
        elif not self.waiting_for_task:
            print("工作台页面已关闭，当前任务结束后自动退出。", flush=True)
            self.waiting_for_task = True


def server(port, root):
    return WorkbenchServer(port, root)


def serve(port, launch, root, *, stage="extract"):
    with access(root.parent.parent):
        initialize_library(root)
        httpd = server(port, root)
    with httpd:
        url = f"http://127.0.0.1:{httpd.server_port}/#{stage}"
        workspace = root.name
        print(f"本地文献工作台 {url}（工作区 {workspace}，关闭最后一个工作台页面后退出）", flush=True)
        if launch:
            webbrowser.open(url)
        while not httpd.finished:
            httpd.handle_request()
        print("本地文献工作台已退出。", flush=True)
