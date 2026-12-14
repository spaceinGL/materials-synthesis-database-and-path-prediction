"""只使用临时目录，覆盖迁移、网页工作区隔离与旧页面保护。"""

import io
import json
import sys
import threading
import time
import unittest
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from pypdf import PdfWriter

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from web.review import server
from workflow import DATABASE, connect
from workspaces import access, current_workspace, manage_workspaces, names, open_workspace, prepare


class Project(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(prefix="项目 空间 #")
        self.addCleanup(temp.cleanup)
        self.project = Path(temp.name)
        self.base = self.project / "workspace"

    def change(self, *args):
        with access(self.project, exclusive=True):
            return manage_workspaces(self.project, *args)


class LayoutTests(Project):
    def test_migrate_both_layouts_twice(self):
        old = self.project / ".workspaces"
        (old / "空库").mkdir(parents=True)
        (old / "材料").mkdir()
        (old / ".active").write_text("材料\n", encoding="utf-8")
        for source in (self.project, old / "材料"):
            with connect(source / "workflow.sqlite", create=True) as db:
                db.execute("INSERT INTO documents(id) VALUES (?)", (source.name,))
            for rel in ["文献采集/pdfs/a.pdf", "数据清洗/清洗结果.csv", "数据清洗/待复核.csv"]:
                path = source / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"payload")
        prepare(self.project)
        prepare(self.project)
        self.assertEqual(current_workspace(self.project), "材料")
        self.assertEqual(set(names(self.project)), {"default", "材料", "空库"})
        self.assertFalse(old.exists())
        self.assertFalse((self.project / "workflow.sqlite").exists())
        for name, source in (("default", self.project), ("材料", old / "材料")):
            root = open_workspace(self.project, name)
            with connect(root / DATABASE) as db:
                self.assertEqual(db.execute("SELECT id FROM documents").fetchone()[0], source.name)
            for rel in ["文献采集/pdfs/a.pdf", "数据清洗/清洗结果.csv", "数据清洗/待复核.csv"]:
                self.assertEqual((root / rel).read_bytes(), b"payload")
        self.assertTrue((open_workspace(self.project, "空库") / DATABASE).is_file())

    def test_migration_refuses_conflict(self):
        prepare(self.project)
        old = self.project / "workflow.sqlite"
        old.write_bytes(b"legacy")
        with self.assertRaises(ValueError):
            prepare(self.project)
        self.assertEqual(old.read_bytes(), b"legacy")

    def test_rename_default_and_inactive(self):
        prepare(self.project)
        self.change("rename", "default", "新库")
        prepare(self.project)
        self.assertEqual(names(self.project), ["新库"])
        self.change("new", "其他")
        self.change("rename", "新库", "旧库")
        self.assertEqual(current_workspace(self.project), "其他")
        with patch("workspaces.select_workspace", side_effect=OSError("写入失败")):
            with self.assertRaises(OSError):
                self.change("rename", "其他", "目标")
        self.assertTrue(open_workspace(self.project, "其他").is_dir())
        self.assertFalse((self.base / "目标").exists())

    def test_bad_names_and_lock(self):
        prepare(self.project)
        for value in ["..", "../outside", "/tmp", "test/name", "a\\b", "CON", "Default", None, "a"*65]:
            with self.subTest(name=value), self.assertRaises(ValueError):
                self.change("new", value)
        with access(self.project), self.assertRaises(ValueError):
            self.change("rename", "default", "被占用")
        self.assertEqual(names(self.project), ["default"])

    def test_missing_database_is_not_recreated(self):
        prepare(self.project)
        root = open_workspace(self.project, "default")
        (root / DATABASE).rename(root / "backup")
        prepare(self.project)
        with self.assertRaises(ValueError):
            open_workspace(self.project, "default")
        self.assertFalse((root / DATABASE).exists())

    def test_failed_creation_and_unrelated_directories(self):
        prepare(self.project)
        (self.base / "我的导出文件").mkdir()
        with patch("workspaces.select_workspace", side_effect=OSError("无法保存选择")):
            with self.assertRaises(OSError):
                self.change("new", "新增")
        self.assertFalse((self.base / "新增").exists())
        self.assertEqual(names(self.project), ["default"])
        self.assertEqual(current_workspace(self.project), "default")


class BrowserTests(Project):
    def setUp(self):
        super().setUp()
        prepare(self.project)
        self.server = server(0, open_workspace(self.project, "default"))
        self.addCleanup(self.server.server_close)
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.05,))
        self.thread.start()
        self.addCleanup(self.thread.join)
        self.addCleanup(self.server.shutdown)
        self.session = ""
        self.overview("default")

    def request(self, route, body=None, status=200, session=None):
        token = self.session if session is None else session
        if token:
            route += ("&" if "?" in route else "?") + "session=" + token
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        headers = {"Origin": f"http://127.0.0.1:{self.server.server_port}"}
        if isinstance(body, dict):
            body = json.dumps(body).encode()
        try:
            connection.request("GET" if body is None else "POST", route, body, headers)
            response = connection.getresponse()
            result = response.read()
            self.assertEqual(response.status, status, result[:300])
            return json.loads(result) if "json" in response.headers["Content-Type"] else result
        finally:
            connection.close()

    def overview(self, name):
        info = self.request("/api/overview", session="")
        self.session = info["session"]
        self.assertEqual(info["workspace"], name)
        self.assertIn(name, info["workspaces"])
        return info["counts"]

    def job(self, kind):
        self.request("/api/job", {"kind": kind}, 202)
        for _ in range(100):
            result = self.request("/api/job")
            if result["status"] != "running":
                self.assertEqual(result["status"], "done", result)
                return
            time.sleep(0.03)
        self.fail("后台任务超时")

    def test_workspace_boundaries(self):
        data = io.BytesIO()
        writer = PdfWriter()
        writer.add_blank_page(width=300, height=300)
        writer.write(data)
        file = self.request("/api/import?name=a.pdf&process=0", data.getvalue())["file_id"]
        self.job("extract")
        self.request("/api/annotation", {"file": file, "action": "add", "sample_id": "A",
                     "experiment_id": "E", "step_id": "1", "operation": "heating", "page": 1,
                     "locator": "Table 1", "field": "temperature", "value": "900", "unit": "°C",
                     "reason": "测试"})
        self.job("clean")
        first = self.session
        self.request("/api/workspace", {"action": "new", "name": "workspace2"})
        self.assertFalse(any(self.overview("workspace2").values()))
        self.assertEqual(self.request("/api/job"), {})
        self.assertEqual(self.request("/api/library")["files"], [])
        self.request("/api/export?table=results", status=404)
        self.request("/api/workspace", {"action": "rename", "name": "default"}, 400)
        self.request("/api/workspace", {"action": "use", "name": "不存在"}, 400)
        self.request("/api/workspace", {"action": "use", "name": "default"})
        self.overview("default")
        self.request("/api/workspace", {"action": "rename", "name": "保留数据"})
        self.assertEqual(self.overview("保留数据")["cleaned"], 1)
        self.assertEqual(self.request("/pdf?file=" + file), data.getvalue())
        self.assertIn(b"1173.15", self.request("/api/export?table=results"))
        self.assertEqual(len(self.request("/api/document?file=" + file)["annotations"]), 1)
        for route, body in [("/api/job", {"kind": "clean"}), ("/api/import?name=a.pdf", data.getvalue()),
                            ("/api/annotation", {}), ("/api/workspace", {"action": "new", "name": "old"}),
                            ("/api/export?table=results", None), ("/pdf?file=" + file, None)]:
            self.assertTrue(self.request(route, body, 409, first)["stale"])
        self.request("/api/job", {"kind": "clean"}, 409, session="")
        self.assertEqual(current_workspace(self.project), "保留数据")

    def test_running_job_rejects_switch(self):
        with self.server.tasks.writing():
            self.request("/api/workspace", {"action": "new", "name": "工作区2"}, 409)
        self.assertEqual(names(self.project), ["default"])

    def test_external_rename_requires_fresh_page(self):
        self.change("rename", "default", "新名称")
        self.request("/api/job", {"kind": "clean"}, 409)
        self.overview("新名称")
        self.assertEqual(self.request("/api/job"), {})
        self.assertFalse((self.base / "default").exists())
