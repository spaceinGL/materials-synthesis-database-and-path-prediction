"""第二版统一入口。接收配置并串接文献采集、字段提取、数据清洗和本地复核。"""

import argparse
import json
import sqlite3
import sys
import tomllib
from collections import defaultdict
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

from workflow import ROOT, connect, file_rows, issue, load, pack
from 文献采集.library import (PROVIDERS, collect, direct_pdf, doi_lookup, fetch_document, import_pdf, import_records, migrate_v1,
                             upsert)
from 字段提取.processing import fields, locate, process_files
from 数据清洗.report import rebuild

DEFAULTS = {"sources": ["openalex", "crossref"], "since": "2015-01-01",
            "max_candidates": 50, "max_pdfs": 10, "profile": "ferroelectric", "articles_only": False,
            "ocr": False}


def asks(options):
    print("输入检索条件。方括号为默认值，回车采用默认值。")
    if not options.get("queries"):
        options["queries"] = [input("检索关键词或布尔检索式：").strip()]
    prompts = {"sources": ("数据库，用逗号隔开，可选 " + " / ".join(PROVIDERS), lambda s: s.split(",")),
               "profile": ("字段模板 " + " / ".join(fields()["profiles"]), str), "since": ("起始日期", str),
               "until": ("截止日期", str), "max_candidates": ("去重候选上限", int),
               "max_pdfs": ("新增 PDF 上限（0 只检索）", int)}
    for name, (prompt, convert) in prompts.items():
        if options.get(name) is None:
            default = DEFAULTS.get(name, date.today().isoformat())
            default = ",".join(default) if isinstance(default, list) else default
            value = input(f"{prompt} [{default}]：").strip()
            if value:
                options[name] = convert(value)


def settings(args):
    options = {}
    if args.config:
        with args.config.open("rb") as stream:
            options.update(tomllib.load(stream))
    for name in (*DEFAULTS, "until", "queries"):
        value = getattr(args, name, None)
        if value is not None:
            options[name] = value
    if args.command in {"run", "collect"} and not options.get("queries") and not args.offline and sys.stdin.isatty():
        asks(options)
    opts = {**DEFAULTS, "until": date.today().isoformat(), "queries": [], **options}
    if "max_pdfs" not in options:
        opts["max_pdfs"] = min(DEFAULTS["max_pdfs"], opts["max_candidates"])
    opts["sources"] = [source.strip() for source in opts["sources"]]
    if not opts["sources"] or set(opts["sources"]) - set(PROVIDERS):
        raise ValueError("无效数据库，见 --help")
    if opts["profile"] not in fields()["profiles"]:
        raise ValueError("未知字段模板")
    if date.fromisoformat(opts["since"]) > date.fromisoformat(opts["until"]):
        raise ValueError("起始日期不能晚于截止日期")
    if not 1 <= opts["max_candidates"] <= 1000 or not 0 <= opts["max_pdfs"] <= opts["max_candidates"]:
        raise ValueError("候选上限须在 1–1000，新增 PDF 上限须在 0–候选上限")
    for queries in [opts["queries"], *opts.get("provider_queries", {}).values()]:
        if not isinstance(queries, list) or any(not isinstance(q, str) or not q.strip() for q in queries):
            raise ValueError("检索式须为非空文本列表")
    if not args.offline and not opts["queries"]:
        raise ValueError("请传入 --query 或配置 queries。仅处理本地 PDF 时使用 run --offline")
    return opts


def workflow(db, root, run_id, cfg):
    stage = db.execute("SELECT collected FROM runs WHERE id=?", (run_id,)).fetchone()
    try:
        if not stage["collected"] and not cfg.get("offline"):
            collect(db, root, run_id, cfg)
        db.execute("UPDATE runs SET collected=1,status='processing' WHERE id=?", (run_id,))
        db.commit()
        if cfg.get("command") != "collect":
            processed = process_files(db, root, ocr=cfg.get("ocr", False))
            total, issues = rebuild(db, root)
            print(f"本次更新 {processed} 份 PDF，清洗结果 {total} 项，待复核 {issues} 项")
        db.execute("UPDATE runs SET status='done' WHERE id=?", (run_id,))
    except (Exception, KeyboardInterrupt):
        db.rollback()
        db.execute("UPDATE runs SET status='interrupted' WHERE id=?", (run_id,))
        db.commit()
        raise


def import_inputs(db, root, args):
    ids = []
    if args.doi:
        docs = [doi_lookup(db, doi) for doi in args.doi]
        print("文献标识", ", ".join(docs))
    if args.url:
        for url in args.url:
            parsed = urlsplit(url)
            if parsed.netloc.lower() in {"doi.org", "dx.doi.org"}:
                print("文献标识", doi_lookup(db, url))
                continue
            if not args.doc:
                if not parsed.path.lower().endswith(".pdf"):
                    raise ValueError("普通落地页请用其 DOI 导入。PDF 直链也可配合 --doc 导入")
                doc_id = upsert(db, "manual-url", {"external_id": url, "title": Path(parsed.path).stem})
            else:
                doc_id = resolve_doc(db, args.doc)
            ids.append(direct_pdf(db, root, url, doc_id, role=args.role))
    for source in args.paths:
        paths = sorted({p for p in source.rglob("*") if p.is_file() and p.suffix.lower() == ".pdf"}) if source.is_dir() else [source]
        if not paths:
            print(f"{source} 中未发现 PDF")
        for path in paths:
            try:
                if path.suffix.lower() == ".pdf":
                    ids.append(import_pdf(db, root, path, args.doc, args.role))
                else:
                    print(f"{path.name} 已登记 {len(import_records(db, path))} 条题录")
            except (OSError, ValueError) as error:
                issue(db, "collect", str(path), "import_failed", {"file": path.name, "error": str(error)})
                print(f"{path.name} 导入失败：{error}")
            else:
                db.execute("DELETE FROM issues WHERE stage='collect' AND subject=? AND code='import_failed'", (str(path),))
            db.commit()
    if ids:
        print("文件标识", ", ".join(dict.fromkeys(ids)))
        if args.process:
            process_files(db, root, list(dict.fromkeys(ids)))
            print("清洗结果／待复核", *rebuild(db, root))


def resolve_doc(db, doc):
    from 文献采集.collect import doi_key

    row = db.execute("SELECT id FROM documents WHERE id=? OR doi=?", (doc, doi_key(doc))).fetchone()
    if row is None:
        raise ValueError(f"找不到文献 {doc}")
    return row[0]


def choose_document(db, root, args):
    doc_id = resolve_doc(db, args.doc)
    db.execute("UPDATE documents SET status=? WHERE id=?", (args.status, doc_id))
    print("清洗结果／待复核", *rebuild(db, root))


def make_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    cmds = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (("run", "从采集运行到清洗"), ("collect", "仅检索并获取全文")):
        p = cmds.add_parser(name, help=help_text)
        p.add_argument("--config", type=Path, help="带注释的 TOML 配置")
        p.add_argument("--query", dest="queries", action="append", help="检索式，可重复")
        p.add_argument("--source", dest="sources", choices=PROVIDERS, action="append", help="数据库，可重复")
        p.add_argument("--since", help="起始日期 YYYY-MM-DD")
        p.add_argument("--until", help="截止日期 YYYY-MM-DD")
        p.add_argument("--max-candidates", type=int, help="合并去重后候选上限，默认 50")
        p.add_argument("--max-pdfs", type=int, help="新增 PDF 上限，默认 10；0 只检索")
        p.add_argument("--profile", choices=fields()["profiles"], help="材料字段模板，默认 ferroelectric")
        p.add_argument("--articles-only", action="store_true", default=None, help="限制期刊文章索引类型")
        p.add_argument("--ocr", action="store_true", default=None, help="在无文字页时调用本机 OCRmyPDF")
        p.add_argument("--dry-run", action="store_true", help="显示有效配置，无网络请求、无写入")
        if name == "run":
            p.add_argument("--offline", action="store_true", help="只处理已登记的本地 PDF")
        else:
            p.set_defaults(offline=False)
    p = cmds.add_parser("import", help="导入 PDF、文件夹、题录、DOI 或全文链接")
    p.add_argument("paths", nargs="*", type=Path)
    p.add_argument("--doc", help="附件所属文献标识或 DOI")
    p.add_argument("--role", choices=("main", "supplement"), default="main")
    p.add_argument("--doi", action="append")
    p.add_argument("--url", action="append")
    p.add_argument("--process", action="store_true", help="直接提取刚导入的 PDF 并刷新汇总")
    p = cmds.add_parser("fetch", help="仅为指定题录查找并下载开放全文")
    p.add_argument("documents", nargs="+", help="文献标识或 DOI，可传多项")
    p.add_argument("--process", action="store_true", help="下载后解析并清洗")
    p = cmds.add_parser("extract", help="处理已有 PDF，可只重跑一份")
    p.add_argument("--file-id", action="append")
    p.add_argument("--force", action="store_true")
    p.add_argument("--ocr", action="store_true")
    cmds.add_parser("clean", help="应用人工记录并重新导出清洗结果")
    p = cmds.add_parser("resume", help="继续最近一轮未完成的任务")
    p.add_argument("--id", type=int)
    p = cmds.add_parser("review", help="启动本地 PDF 和字段复核工作台")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--no-browser", action="store_true")
    p = cmds.add_parser("find", help="按目标字段或自定义词定位已有 PDF")
    p.add_argument("file_id")
    p.add_argument("--field", choices=fields()["fields"])
    p.add_argument("--words", default="", help="自定义词条，用 | 分隔")
    p = cmds.add_parser("select", help="设定一篇文献的纳入或排除状态")
    p.add_argument("doc", help="文献 ID 或 DOI")
    p.add_argument("status", choices=("included", "excluded", "candidate"))
    cmds.add_parser("status", help="查看文献、文件、运行及检索错误")
    p = cmds.add_parser("candidates", help="按轮查看题名、DOI、来源及本地 PDF 状态")
    p.add_argument("--id", type=int, help="指定运行编号；默认最近一次在线检索")
    p.add_argument("--new-only", action="store_true", help="仅显示该轮新增正文 PDF 的候选及文件路径")
    p = cmds.add_parser("inspect", help="按需查看 SQLite 内的证据或运行记录")
    p.add_argument("table", choices=("documents", "sources", "file_sources", "files", "runs", "searches",
                                    "run_candidates", "extracted", "pages", "annotations", "cleaned", "issues"))
    p.add_argument("--limit", type=int, default=20)
    cmds.add_parser("migrate", help="将第一版资产和候选登记到 SQLite")
    return parser


def main():
    cli = make_parser()
    args = cli.parse_args()
    try:
        if args.command in {"run", "collect"}:
            cfg = {**settings(args), "command": args.command, "offline": args.offline}
            if args.dry_run:
                print(json.dumps(cfg, ensure_ascii=False, indent=2))
                return
        if args.command == "review":
            from 字段提取.review import serve

            serve(args.port, not args.no_browser)
            return
        with connect() as db:
            if args.command == "migrate" or not db.execute("SELECT 1 FROM documents LIMIT 1").fetchone():
                migrate_v1(db, ROOT)
                db.commit()
            if args.command in {"run", "collect"}:
                run_id = db.execute("INSERT INTO runs(settings,status) VALUES (?,?)",
                                    (pack(cfg), "running")).lastrowid
                db.commit()
                workflow(db, ROOT, run_id, cfg)
            elif args.command == "resume":
                run = db.execute("""SELECT * FROM runs WHERE (? IS NULL AND status!='done') OR id=?
                                    ORDER BY id DESC LIMIT 1""", (args.id, args.id)).fetchone()
                if run is None:
                    raise ValueError("没有匹配的运行记录")
                workflow(db, ROOT, run["id"], load(run["settings"]))
            elif args.command == "import":
                if not args.paths and not args.doi and not args.url:
                    raise ValueError("请提供 PDF、题录、DOI 或链接")
                import_inputs(db, ROOT, args)
            elif args.command == "fetch":
                ids = []
                for doc in args.documents:
                    doc_id = resolve_doc(db, doc)
                    file_id = fetch_document(db, ROOT, doc_id, lookup=True)
                    db.commit()
                    if file_id:
                        ids.append(file_id)
                    print(doc_id, file_id or "没有新增文件，见文献记录或问题清单")
                if args.process:
                    if ids:
                        process_files(db, ROOT, ids)
                    print("清洗结果／待复核", *rebuild(db, ROOT))
            elif args.command == "extract":
                print("已更新 PDF", process_files(db, ROOT, args.file_id, args.force, args.ocr))
            elif args.command == "clean":
                print("清洗结果／待复核", *rebuild(db, ROOT))
            elif args.command == "find":
                file = file_rows(db, [args.file_id])[0]
                for hit in locate(db, file, args.field, args.words):
                    print(pack(hit))
            elif args.command == "select":
                choose_document(db, ROOT, args)
            elif args.command == "status":
                for table in ("documents", "files", "pages", "cleaned", "annotations", "issues"):
                    print(f"{table}: {db.execute(f'SELECT count(*) FROM {table}').fetchone()[0]}")
                for row in db.execute("SELECT id,started,status FROM runs ORDER BY id DESC LIMIT 5"):
                    print(pack(dict(row)))
                for row in db.execute("SELECT run_id,provider,detail FROM searches WHERE status='error' ORDER BY rowid DESC LIMIT 10"):
                    print(pack(dict(row)))
            elif args.command == "candidates":
                new_paths = defaultdict(list)
                for file in db.execute("SELECT doc_id,path,provenance FROM files WHERE role='main' ORDER BY rowid"):
                    run_id = load(file["provenance"]).get("run_id")
                    new_paths[run_id, file["doc_id"]].append(file["path"])
                rows = db.execute("""SELECT c.run_id, d.id, d.doi, d.title, d.year, d.status, c.profile,
                                    (SELECT group_concat(DISTINCT provider) FROM sources WHERE doc_id=d.id) AS sources,
                                    (SELECT count(*) FROM files WHERE doc_id=d.id AND role='main') AS registered_pdfs
                                    FROM run_candidates c JOIN documents d ON c.doc_id=d.id
                                    WHERE c.run_id=COALESCE(?, (SELECT max(run_id) FROM run_candidates))
                                    ORDER BY c.rowid""", (args.id,))
                for row in rows:
                    paths = new_paths.get((row["run_id"], row["id"]), [])
                    if paths or not args.new_only:
                        print(pack({**dict(row), "new_pdf_paths": paths}))
            elif args.command == "inspect":
                for row in db.execute(f"SELECT * FROM {args.table} ORDER BY rowid LIMIT ?", (max(args.limit, 0),)):
                    print(pack(dict(row)))
    except (EOFError, KeyboardInterrupt):
        cli.exit(130, "\n操作已中断，可用 resume 继续。\n")
    except (OSError, ValueError, KeyError, sqlite3.Error) as error:
        cli.exit(1, f"{args.command}: {error}\n")


if __name__ == "__main__":
    main()
