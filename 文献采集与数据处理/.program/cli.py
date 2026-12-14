"""第三版统一入口。接收配置并串接文献采集、字段提取、数据清洗和本地复核。"""

import argparse
import json
import os
import sqlite3
import sys
import tomllib
import warnings
from collections import defaultdict
from contextlib import contextmanager
from datetime import date
from getpass import GetPassWarning, getpass
from pathlib import Path
from urllib.parse import urlsplit

from workflow import DATABASE, ROOT, connect, file_rows, issue, load, pack
from workspaces import (DEFAULT_WORKSPACE, access, current_workspace, manage_workspaces,
                        open_workspace, prepare, workspace_path)
from 文献采集.library import (ELSEVIER_SOURCES, PROVIDERS, PUBLICATION_TYPES, REQUIRED_API_KEYS, collect, direct_pdf, doi_lookup,
                             fetch_candidates, fetch_document, fulltext_summary, import_pdf, import_records,
                             migrate_v1, upsert)
from 字段提取.processing import fields, locate, process_files
from 数据清洗.report import rebuild

DEFAULTS = {"sources": list(PROVIDERS), "since": "2015-01-01",
            "max_candidates": 50, "max_pdfs": 10, "profile": "ferroelectric", "articles_only": False,
            "publication_types": [], "ocr": False}
API_KEYS = {"openalex": ("OpenAlex", "OPENALEX_API_KEY"),
            "semantic-scholar": ("Semantic Scholar", "SEMANTIC_SCHOLAR_API_KEY"),
            "web-of-science": ("Web of Science Starter", REQUIRED_API_KEYS["web-of-science"]),
            "scopus": ("Scopus", REQUIRED_API_KEYS["scopus"]),
            "sciencedirect": ("ScienceDirect", REQUIRED_API_KEYS["sciencedirect"])}


def asks(options):
    print("输入检索条件。方括号为默认值，回车采用默认值。")
    if not options.get("queries"):
        options["queries"] = [input("检索关键词或布尔检索式：").strip()]
    if options.get("sources") is None:
        choices = ",".join(PROVIDERS)
        value = input(f"数据库（逗号分隔，elsevier 代表 Scopus 和 ScienceDirect） [全部：{choices}]：").strip()
        if value:
            options["sources"] = value.replace("，", ",").split(",")
    if not options.get("since") or not options.get("until"):
        since = options.get("since") or DEFAULTS["since"]
        until = options.get("until") or date.today().isoformat()
        value = input(f"日期（YYYY-MM-DD，起始,截止） [{since},{until}]：").strip()
        if value:
            start, _, end = value.replace("，", ",").partition(",")
            options["since"] = start.strip() or since
            options["until"] = end.strip() or until
    if options.get("max_candidates") is None:
        value = input(f"去重候选上限 [{DEFAULTS['max_candidates']}]：").strip()
        if value:
            options["max_candidates"] = int(value)
    if options.get("max_pdfs") is None:
        default = min(DEFAULTS["max_pdfs"], options.get("max_candidates", DEFAULTS["max_candidates"]))
        value = input(f"新增 PDF 上限（0 只检索） [{default}]：").strip()
        if value:
            options["max_pdfs"] = int(value)


def settings(args):
    options = {}
    if args.config:
        with args.config.open("rb") as stream:
            options.update(tomllib.load(stream))
    for name in (*DEFAULTS, "until", "queries"):
        value = getattr(args, name, None)
        if value is not None:
            options[name] = value
    interactive = not options.get("queries") and not args.offline and sys.stdin.isatty()
    if interactive:
        asks(options)
    return normalize_settings(options, args.offline, args.source_export), interactive


def normalize_settings(options, offline=False, source_exports=None):
    opts = {**DEFAULTS, "until": date.today().isoformat(), "queries": [], **options}
    if "max_pdfs" not in options:
        opts["max_pdfs"] = min(DEFAULTS["max_pdfs"], opts["max_candidates"])
    sources = [source.strip().lower() for source in opts["sources"]]
    opts["sources"] = list(dict.fromkeys(source for entry in sources
                                         for source in (ELSEVIER_SOURCES if entry == "elsevier" else (entry,))))
    if not opts["sources"] or set(opts["sources"]) - set(PROVIDERS):
        raise ValueError("无效数据库，见 --help")
    selected = opts["publication_types"]
    if not isinstance(selected, list) or any(not isinstance(kind, str) or kind not in PUBLICATION_TYPES for kind in selected):
        raise ValueError("文献类型须为 journal、conference、preprint、thesis 或 book-chapter 的列表")
    opts["publication_types"] = list(dict.fromkeys(selected))
    exports = dict(opts.get("source_exports", {}))
    for entry in source_exports or []:
        source, separator, filename = entry.partition("=")
        if not separator or not filename.strip():
            raise ValueError("--source-export 格式为 数据库=题录文件")
        exports[source.strip()] = filename.strip()
    if exports:
        if set(exports) - (set(opts["sources"]) & REQUIRED_API_KEYS.keys()):
            raise ValueError("--source-export 须指定本轮选中的 web-of-science、scopus 或 sciencedirect")
        opts["source_exports"] = {source: str(Path(filename).expanduser().resolve())
                                  for source, filename in exports.items()}
    if opts["profile"] not in fields()["profiles"]:
        raise ValueError("未知字段模板")
    if date.fromisoformat(opts["since"]) > date.fromisoformat(opts["until"]):
        raise ValueError("起始日期不能晚于截止日期")
    if not 1 <= opts["max_candidates"] <= 1000 or not 0 <= opts["max_pdfs"] <= opts["max_candidates"]:
        raise ValueError("候选上限须在 1–1000，新增 PDF 上限须在 0–候选上限")
    for queries in [opts["queries"], *opts.get("provider_queries", {}).values()]:
        if not isinstance(queries, list) or any(not isinstance(q, str) or not q.strip() for q in queries):
            raise ValueError("检索式须为非空文本列表")
    if not offline and not opts["queries"]:
        raise ValueError("请传入 --query 或配置 queries。仅处理本地 PDF 时使用 run --offline")
    return opts


def ask_api_keys(sources, exports):
    if not sys.stdin.isatty():
        raise ValueError("请在交互式终端使用 --ask-api-keys，或通过环境变量提供密钥")

    # 交互模式的空输入表示本轮不使用个人密钥，包括下载时的补查渠道。
    keys = {variable: "" for _, variable in API_KEYS.values()}
    elsevier_key = ""
    with warnings.catch_warnings():
        warnings.simplefilter("error", GetPassWarning)
        for source in sources:
            if source == "crossref":
                print("Crossref 本轮使用公开接口。")
                continue
            if source in exports:
                print(f"{source} 本轮使用已指定的网页导出题录。")
                continue
            provider, variable = API_KEYS[source]
            skip = ("回车跳过，网页题录可用 --source-export 导入"
                    if source in REQUIRED_API_KEYS else "回车使用公开接口")
            reuse = "，填 = 复用上一把 Elsevier 密钥" if source in ELSEVIER_SOURCES and elsevier_key else ""
            try:
                key = getpass(f"{provider} API 密钥（隐藏输入，{skip}{reuse}）：").strip()
            except GetPassWarning as error:
                raise ValueError("当前终端无法隐藏密钥，请改用支持隐藏输入的终端或环境变量") from error
            if reuse and key == "=":
                key = elsevier_key
            if key and source in ELSEVIER_SOURCES:
                elsevier_key = key
            keys[variable] = key
    return keys


@contextmanager
def use_api_keys(keys):
    previous = {name: os.environ.get(name) for name in keys}
    try:
        os.environ.update(keys)
        yield
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def workflow(db, root, run_id, cfg, api_keys=None, progress=None):
    stage = db.execute("SELECT collected FROM runs WHERE id=?", (run_id,)).fetchone()
    try:
        if not stage["collected"] and not cfg.get("offline"):
            with use_api_keys(api_keys or {}):
                if cfg.get("replay_of"):
                    fetch_candidates(db, root, run_id, cfg["max_pdfs"], progress=progress)
                else:
                    collect(db, root, run_id, cfg, progress=progress)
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


def start_run(db, root, cfg, api_keys=None, progress=None):
    run_id = db.execute("INSERT INTO runs(settings,status) VALUES (?,?)",
                        (pack(cfg), "running")).lastrowid
    db.commit()
    workflow(db, root, run_id, cfg, api_keys, progress)
    return run_id


def replay(db, root, source_run, max_pdfs, api_keys=None, progress=None):
    original = db.execute("""SELECT id,settings FROM runs
                             WHERE id=COALESCE(?, (SELECT max(run_id) FROM run_candidates))""",
                          (source_run,)).fetchone()
    if original is None:
        raise ValueError("没有可复跑的候选轮次")
    count = db.execute("SELECT count(*) FROM run_candidates WHERE run_id=?", (original["id"],)).fetchone()[0]
    if not count:
        raise ValueError(f"第 {original['id']} 轮没有已登记候选")
    max_pdfs = count if max_pdfs is None else max_pdfs
    if not 0 <= max_pdfs <= count:
        raise ValueError(f"新增 PDF 上限须在 0–{count}")
    cfg = {**load(original["settings"]), "replay_of": original["id"], "command": "collect",
           "offline": False, "max_pdfs": max_pdfs}
    run_id = db.execute("INSERT INTO runs(settings,status) VALUES (?,?)", (pack(cfg), "running")).lastrowid
    db.execute("""INSERT INTO run_candidates
                  SELECT ?,doc_id,profile FROM run_candidates WHERE run_id=? ORDER BY rowid""",
               (run_id, original["id"]))
    db.commit()
    workflow(db, root, run_id, cfg, api_keys, progress)
    return run_id


def import_inputs(db, root, args):
    ids = []
    if args.doi:
        docs = [doi_lookup(db, doi) for doi in args.doi]
        print("文献标识", ", ".join(docs))
    if args.url:
        for url in args.url:
            doc_id, file_id = import_link(db, root, url, args.doc, args.role)
            if file_id:
                ids.append(file_id)
            else:
                print("文献标识", doc_id)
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


def import_link(db, root, url, doc=None, role="main"):
    parsed = urlsplit(url)
    if parsed.netloc.lower() in {"doi.org", "dx.doi.org"}:
        return doi_lookup(db, url), None
    if doc:
        doc_id = resolve_doc(db, doc)
    else:
        if not parsed.path.lower().endswith(".pdf"):
            raise ValueError("普通落地页请用其 DOI 导入。下载链接也可关联已经登记的文献")
        doc_id = upsert(db, "manual-url", {"external_id": url, "title": Path(parsed.path).stem})
    return doc_id, direct_pdf(db, root, url, doc_id, role=role)


def resolve_doc(db, doc):
    from 文献采集.collect import doi_key

    row = db.execute("SELECT id FROM documents WHERE id=? OR doi=?", (doc, doi_key(doc))).fetchone()
    if row is None:
        raise ValueError(f"找不到文献 {doc}")
    return row[0]


def choose_document(db, root, doc, status):
    doc_id = resolve_doc(db, doc)
    db.execute("UPDATE documents SET status=? WHERE id=?", (status, doc_id))
    return rebuild(db, root)


def make_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", metavar="名称", help="仅本次使用指定工作区，省略时使用当前工作区")
    cmds = parser.add_subparsers(dest="command", required=True)
    p = cmds.add_parser("workspace", help="新建、切换、重命名或列出工作区")
    actions = p.add_subparsers(dest="workspace_action", required=True)
    actions.add_parser("list", help="列出工作区，星号标出当前工作区")
    actions.add_parser("new", help="新建空工作区并切换").add_argument("name", metavar="名称")
    actions.add_parser("use", help="切换到已有工作区").add_argument("name", metavar="名称")
    rename = actions.add_parser("rename", help="重命名工作区并保留原有数据")
    rename.add_argument("name", metavar="原名称")
    rename.add_argument("new_name", metavar="新名称")
    for name, help_text in (("run", "从采集运行到清洗"), ("collect", "仅检索并获取全文")):
        p = cmds.add_parser(name, help=help_text)
        p.add_argument("--config", type=Path, help="带注释的 TOML 配置")
        p.add_argument("--query", dest="queries", action="append", help="检索式，可重复")
        p.add_argument("--source", dest="sources", choices=(*PROVIDERS, "elsevier"),
                       action="append", help="数据库，可重复；elsevier 选择 Scopus 和 ScienceDirect")
        p.add_argument("--source-export", action="append", metavar="数据库=文件",
                       help="用网页导出的 RIS/CSV/BibTeX 提供该来源的本轮题录，可重复")
        p.add_argument("--since", help="起始日期 YYYY-MM-DD")
        p.add_argument("--until", help="截止日期 YYYY-MM-DD")
        p.add_argument("--max-candidates", type=int, help="合并去重后候选上限，默认 50")
        p.add_argument("--max-pdfs", type=int, help="新增 PDF 上限，默认 10；0 只检索")
        p.add_argument("--profile", choices=fields()["profiles"], help="复核工作台的默认材料模板")
        p.add_argument("--articles-only", action="store_true", default=None, help="限制期刊文章索引类型")
        p.add_argument("--publication-type", dest="publication_types", choices=PUBLICATION_TYPES,
                       action="append", help="只纳入指定文献类型，可重复选择多种")
        p.add_argument("--ocr", action="store_true", default=None, help="在无文字页时调用本机 OCRmyPDF")
        p.add_argument("--ask-api-keys", action="store_true", help="使用已给定检索条件时也逐库提示输入 API 密钥")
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
    p = cmds.add_parser("replay", help="保留原轮次，为相同候选另开一轮获取正文")
    p.add_argument("--id", type=int, help="原轮次编号；默认采用最近一轮候选")
    p.add_argument("--max-pdfs", type=int, help="新增 PDF 上限；默认处理全部候选")
    p = cmds.add_parser("extract", help="处理已有 PDF，可只重跑一份")
    p.add_argument("--file-id", action="append")
    p.add_argument("--force", action="store_true")
    p.add_argument("--ocr", action="store_true")
    cmds.add_parser("clean", help="应用人工记录并重新导出清洗结果")
    p = cmds.add_parser("resume", help="继续最近一轮未完成的任务")
    p.add_argument("--id", type=int)
    for name, help_text in (("workbench", "启动文献采集、字段提取和数据清洗工作台"),
                            ("review", "启动工作台并打开 PDF 和字段复核")):
        p = cmds.add_parser(name, help=help_text)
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
    p.add_argument("--id", type=int, help="指定运行编号；默认最近一轮候选")
    output = p.add_mutually_exclusive_group()
    output.add_argument("--new-only", action="store_true", help="仅显示该轮新增正文 PDF 的候选及文件路径")
    output.add_argument("--summary", action="store_true", help="汇总本轮全文结果和下载来源")
    p = cmds.add_parser("inspect", help="按需查看 SQLite 内的证据或运行记录")
    p.add_argument("table", choices=("documents", "sources", "file_sources", "files", "runs", "searches",
                                    "run_candidates", "fulltext_results", "extracted", "pages", "annotations",
                                    "cleaned", "issues"))
    p.add_argument("--limit", type=int, default=20)
    cmds.add_parser("migrate", help="将第一版资产和候选登记到 SQLite")
    return parser


def main():
    cli = make_parser()
    args = cli.parse_args()
    try:
        dry_run = getattr(args, "dry_run", False)
        if not dry_run:
            prepare(ROOT)
        if args.command == "workspace":
            if args.workspace is not None:
                raise ValueError("管理工作区请直接使用 workspace new、use、rename 或 list")
            action = args.workspace_action
            with access(ROOT, exclusive=action != "list"):
                target = manage_workspaces(ROOT, action, getattr(args, "name", None), getattr(args, "new_name", None))
                if target:
                    print(f"工作区 {target.name}（{target}），当前工作区 {current_workspace(ROOT)}")
            return
        space = args.workspace if args.workspace is not None else current_workspace(ROOT)
        root = workspace_path(ROOT, space) if dry_run else open_workspace(ROOT, space)
        if dry_run and space != DEFAULT_WORKSPACE and not (root.is_dir() or (ROOT / ".workspaces" / space).is_dir()):
            raise ValueError(f"工作区 {space} 不存在")
        if args.command in {"run", "collect"}:
            if not args.dry_run:
                print(f"本次工作区 {space}（{root}）", flush=True)
            options, interactive = settings(args)
            cfg = {**options, "command": args.command, "offline": args.offline}
            if args.dry_run:
                print(json.dumps({**cfg, "workspace": space, "data_root": str(root)}, ensure_ascii=False, indent=2))
                return
            api_keys = {}
            if not args.offline and (interactive or args.ask_api_keys):
                api_keys = ask_api_keys(cfg["sources"], cfg.get("source_exports", {}))
        if args.command in {"review", "workbench"}:
            from web.review import serve

            serve(args.port, not args.no_browser, root,
                  stage="extract" if args.command == "review" else "collect")
            return
        with access(ROOT), connect(open_workspace(ROOT, space) / DATABASE) as db:
            if args.command == "migrate" or not db.execute("SELECT 1 FROM documents LIMIT 1").fetchone():
                migrate_v1(db, root)
                db.commit()
            if args.command in {"run", "collect"}:
                start_run(db, root, cfg, api_keys)
            elif args.command == "resume":
                run = db.execute("""SELECT * FROM runs WHERE (? IS NULL AND status!='done') OR id=?
                                    ORDER BY id DESC LIMIT 1""", (args.id, args.id)).fetchone()
                if run is None:
                    raise ValueError("没有匹配的运行记录")
                workflow(db, root, run["id"], load(run["settings"]))
            elif args.command == "replay":
                replay(db, root, args.id, args.max_pdfs)
            elif args.command == "import":
                if not args.paths and not args.doi and not args.url:
                    raise ValueError("请提供 PDF、题录、DOI 或链接")
                import_inputs(db, root, args)
            elif args.command == "fetch":
                ids = []
                for doc in args.documents:
                    doc_id = resolve_doc(db, doc)
                    file_id = fetch_document(db, root, doc_id)
                    db.commit()
                    if file_id:
                        ids.append(file_id)
                    print(doc_id, file_id or "没有新增文件，见文献记录或问题清单")
                if args.process:
                    if ids:
                        process_files(db, root, ids)
                    print("清洗结果／待复核", *rebuild(db, root))
            elif args.command == "extract":
                print("已更新 PDF", process_files(db, root, args.file_id, args.force, args.ocr))
            elif args.command == "clean":
                print("清洗结果／待复核", *rebuild(db, root))
            elif args.command == "find":
                file = file_rows(db, [args.file_id])[0]
                for hit in locate(db, file, args.field, args.words):
                    print(pack(hit))
            elif args.command == "select":
                print("清洗结果／待复核", *choose_document(db, root, args.doc, args.status))
            elif args.command == "status":
                print(f"工作区 {space}（{root}）")
                for table in ("documents", "files", "pages", "cleaned", "annotations", "issues"):
                    print(f"{table}: {db.execute(f'SELECT count(*) FROM {table}').fetchone()[0]}")
                for row in db.execute("SELECT id,started,status FROM runs ORDER BY id DESC LIMIT 5"):
                    print(pack(dict(row)))
                for row in db.execute("""SELECT run_id,provider,status,detail FROM searches
                                         WHERE status IN ('error','skipped') ORDER BY rowid DESC LIMIT 10"""):
                    print(pack(dict(row)))
            elif args.command == "candidates":
                selected_run = args.id if args.id is not None else db.execute(
                    "SELECT max(run_id) FROM run_candidates").fetchone()[0]
                if args.summary:
                    print(pack(fulltext_summary(db, selected_run)))
                    return
                new_paths = defaultdict(list)
                for file in db.execute("SELECT doc_id,path,provenance FROM files WHERE role='main' ORDER BY rowid"):
                    run_id = load(file["provenance"]).get("run_id")
                    new_paths[run_id, file["doc_id"]].append(file["path"])
                rows = db.execute("""SELECT c.run_id, d.id, d.doi, d.title, d.year, d.status, c.profile,
                                    (SELECT group_concat(DISTINCT provider) FROM sources WHERE doc_id=d.id) AS sources,
                                    (SELECT count(*) FROM files WHERE doc_id=d.id AND role='main') AS registered_pdfs,
                                    r.status AS fulltext_status, r.detail AS fulltext_detail
                                    FROM run_candidates c JOIN documents d ON c.doc_id=d.id
                                    LEFT JOIN fulltext_results r USING(run_id, doc_id)
                                    WHERE c.run_id=?
                                    ORDER BY c.rowid""", (selected_run,))
                for row in rows:
                    paths = new_paths.get((row["run_id"], row["id"]), [])
                    if paths or not args.new_only:
                        entry = dict(row)
                        detail = entry["fulltext_detail"]
                        entry["fulltext_detail"] = load(detail) if detail else None
                        print(pack({**entry, "new_pdf_paths": paths}))
            elif args.command == "inspect":
                for row in db.execute(f"SELECT * FROM {args.table} ORDER BY rowid LIMIT ?", (max(args.limit, 0),)):
                    print(pack(dict(row)))
    except (EOFError, KeyboardInterrupt):
        cli.exit(130, "\n操作已中断，可用 resume 继续。\n")
    except (OSError, ValueError, KeyError, sqlite3.Error) as error:
        cli.exit(1, f"{args.command}: {error}\n")


if __name__ == "__main__":
    main()
