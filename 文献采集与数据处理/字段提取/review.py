"""本地 PDF 工作台。提供原文、定位结果、人工记录和受控本地导入。"""

import re
import tempfile
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from workflow import ROOT, connect, file_path, file_rows, load, pack
from workspaces import DEFAULT_WORKSPACE
from 文献采集.library import import_pdf, migrate_v1
from 字段提取.extract import OPERATIONS
from 字段提取.processing import annotate, fields, locate, page_rows, process_files
from 数据清洗.report import queue, rebuild

PAGE = Path(__file__).with_name("review.html")


def handler_for(root=ROOT):
    state = root / "workflow.sqlite"
    workspace = DEFAULT_WORKSPACE if root == ROOT else root.name
    writes = threading.Lock()

    class ReviewHandler(BaseHTTPRequestHandler):
        def reply(self, data, status=200, kind="application/json; charset=utf-8"):
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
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

        def send_pdf(self, file):
            path = file_path(file, root)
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

        def do_GET(self):
            try:
                route, params = self.request_parts()
                if route == "/":
                    self.reply(PAGE.read_bytes(), kind="text/html; charset=utf-8")
                    return
                with connect(state) as db:
                    if route == "/api/library":
                        rows = file_rows(db)
                        issues = list(queue(db))
                        return self.json_reply({"workspace": workspace, "files": rows, "issues": issues, "templates": fields(),
                                                "operations": sorted(OPERATIONS)})
                    if route not in {"/pdf", "/api/document", "/api/page", "/api/find"}:
                        self.send_error(404)
                        return
                    file = file_rows(db, [params["file"]])[0]
                    if route == "/pdf":
                        self.send_pdf(file)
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
            except (BrokenPipeError, ConnectionResetError):
                return
            except (OSError, ValueError, KeyError) as error:
                self.json_reply({"error": str(error)}, 400)

        def do_POST(self):
            try:
                route, params = self.request_parts()
                size = int(self.headers.get("Content-Length", "0"))
                if route == "/api/import":
                    if not 0 < size <= 50 * 1024 * 1024:
                        raise ValueError("工作台上传限 50 MiB；更大的本地 PDF 请用命令行导入")
                    name = Path(unquote(params.get("name", "upload.pdf"))).name
                    if Path(name).suffix.lower() != ".pdf":
                        raise ValueError("工作台仅接收 PDF")
                    role = params.get("role", "main")
                    if role not in {"main", "supplement"}:
                        raise ValueError("未知文件角色")
                    with tempfile.TemporaryDirectory() as directory:
                        path = Path(directory) / name
                        with path.open("wb") as stream:
                            while size:
                                chunk = self.rfile.read(min(size, 65536))
                                if not chunk:
                                    raise ValueError("PDF 上传未完成")
                                stream.write(chunk)
                                size -= len(chunk)
                        with writes, connect(state) as db:
                            file_id = import_pdf(db, root, path, params.get("doc"), role)
                            db.commit()
                            process_files(db, root, [file_id])
                            result = rebuild(db, root)
                    return self.json_reply({"file_id": file_id, "counts": result})
                if route != "/api/annotation" or not 0 < size <= 256 * 1024:
                    raise ValueError("未知操作或数据量不受支持")
                data = load(self.rfile.read(size))
                with writes, connect(state) as db:
                    file = file_rows(db, [data["file"]])[0]
                    annotation = annotate(db, file, data)
                    db.commit()
                    result = rebuild(db, root)
                self.json_reply({"annotation": annotation, "counts": result})
            except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
                self.json_reply({"error": str(error)}, 400)

    return ReviewHandler


def server(port=8765, root=ROOT):
    return ThreadingHTTPServer(("127.0.0.1", port), handler_for(root))


def serve(port=8765, launch=True, root=ROOT):
    with connect(root / "workflow.sqlite") as db:
        if root == ROOT and not db.execute("SELECT 1 FROM documents LIMIT 1").fetchone():
            migrate_v1(db, root)
    with server(port, root) as httpd:
        url = f"http://127.0.0.1:{httpd.server_port}/"
        workspace = DEFAULT_WORKSPACE if root == ROOT else root.name
        print(f"本地字段复核工作台 {url}（工作区 {workspace}，Ctrl+C 退出）", flush=True)
        if launch:
            webbrowser.open(url)
        httpd.serve_forever()
