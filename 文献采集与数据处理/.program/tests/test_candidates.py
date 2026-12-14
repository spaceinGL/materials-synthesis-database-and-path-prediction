"""临时数据库和模拟检索页，不访问外部文献库。"""

import sqlite3
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cli import normalize_settings, start_run, workflow
from workflow import connect
from 文献采集 import library


def hit(key, doi=None):
    return {"external_id": key, "title": key, "doi": doi}


class CandidateTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.enterContext(connect(self.root / "test.sqlite", create=True))
        self.cfg = normalize_settings({"queries": ["test"], "sources": ["openalex", "crossref"],
                                       "max_candidates": 3, "max_pdfs": 0})
        self.cfg["command"] = "collect"

    def column(self, sql, *args):
        return [row[0] for row in self.db.execute(sql, args)]

    def candidates(self, run):
        return self.column("""SELECT d.title FROM run_candidates c JOIN documents d ON d.id=c.doc_id
                              WHERE c.run_id=? ORDER BY c.rowid""", run)

    def test_round_robin_enriches_only_selected_papers(self):
        def requests(provider, *_):
            if provider == "openalex":
                yield {}, 4, [hit("A", "10.1234/abc"), hit("B"), hit("B")]
                yield {}, 4, [hit("C")]
            else:
                yield {}, 3, [hit("D"), hit("E"), hit("F", "https://doi.org/10.1234/ABC")]

        with patch.object(library, "requests_for", requests):
            run = start_run(self.db, self.root, self.cfg)
        self.assertEqual(self.candidates(run), ["A", "D", "B"])
        self.assertEqual(self.column("SELECT title FROM documents ORDER BY title"), ["A", "B", "D"])
        self.assertEqual(self.column("SELECT external_id FROM sources ORDER BY external_id"), ["A", "B", "D", "F"])
        self.assertEqual(self.column("SELECT count(*) FROM fulltext_results WHERE status='search_only'"), [3])
        self.assertEqual(self.column("SELECT sum(json_extract(detail, '$.returned')) FROM searches"), [7])

    def test_import_is_independent_and_past_rounds_are_retained(self):
        path = self.root / "export.csv"
        path.write_text("title,doi\nA,10.1234/a\nB,10.1234/b\nC,10.1234/c\n", encoding="utf-8")
        cfg = {**self.cfg, "sources": ["scopus"], "source_exports": {"scopus": str(path)}, "max_candidates": 2}
        first = start_run(self.db, self.root, cfg)
        self.assertEqual(self.candidates(first), ["A", "B"])
        self.assertEqual(self.column("SELECT count(*) FROM documents"), [2])
        self.assertEqual(self.column("SELECT count(*) FROM sources"), [2])
        library.import_records(self.db, path)
        self.assertEqual(self.column("SELECT count(*) FROM documents"), [3])
        path.write_text("title,doi\nB,10.1234/b\nD,10.1234/d\nE,10.1234/e\n", encoding="utf-8")
        second = start_run(self.db, self.root, cfg)
        self.assertEqual(self.candidates(first), ["A", "B"])
        self.assertEqual(self.candidates(second), ["B", "D"])
        self.assertEqual(self.column("SELECT title FROM documents ORDER BY title"), ["A", "B", "C", "D"])

    def test_interrupted_search_commits_only_statistics(self):
        def interrupt(*_):
            yield {}, 4, [hit("not saved")]
            raise KeyboardInterrupt

        with patch.object(library, "requests_for", interrupt), self.assertRaises(KeyboardInterrupt):
            start_run(self.db, self.root, self.cfg)
        self.assertEqual(self.column("SELECT status FROM runs"), ["interrupted"])
        self.assertEqual(self.column("SELECT status FROM searches"), ["ok"])
        self.assertEqual(self.column("SELECT id FROM documents"), [])
        self.assertEqual(self.column("SELECT external_id FROM sources"), [])
        with patch.object(library, "requests_for", return_value=[({}, 1, [hit("A", "10.1234/a")])]):
            workflow(self.db, self.root, 1, self.cfg)
        self.assertEqual(self.candidates(1), ["A"])
        self.assertEqual(self.column("SELECT title FROM documents"), ["A"])

    def test_registration_failure_rolls_back_all_three_tables(self):
        self.db.execute("""CREATE TRIGGER fail_registration BEFORE INSERT ON run_candidates
                           BEGIN SELECT RAISE(ABORT, 'interrupted'); END""")
        with patch.object(library, "requests_for", return_value=[({}, 1, [hit("A")])]):
            with self.assertRaises(sqlite3.IntegrityError):
                start_run(self.db, self.root, self.cfg)
        for table in ("documents", "sources", "run_candidates"):
            self.assertEqual(self.column(f"SELECT count(*) FROM {table}"), [0])
