"""第二版采集。数据库检索、题录归一化和全文交接都使用同一套文献记录。"""

import csv
import json
import os
import re
import shutil
import tempfile
import time
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, build_opener, urlopen

from 文献采集.collect import HTTPSRedirect, doi_key, get_openalex, read_jsonl, sha256
from workflow import issue, load, pack, stable_id

PROVIDERS = ("openalex", "semantic-scholar", "crossref")


def api(url, params=None, headers=None):
    if params:
        url += "?" + urlencode(params)
    request = Request(url, headers={"User-Agent": "MaterialsLiterature/2.0", **(headers or {})})
    with urlopen(request, timeout=25) as response:
        return json.load(response)


def semantic_search(params, headers):
    """短暂限流时按服务端提示重试一次。更长的等待交给操作者决定。"""
    url = "https://api.semanticscholar.org/graph/v1/paper/search"
    try:
        return api(url, params, headers)
    except HTTPError as error:
        if error.code != 429:
            raise
        retry_after = ((error.headers or {}).get("Retry-After") or "").strip()
        if retry_after.isdecimal():
            delay = int(retry_after)
        elif retry_after:
            try:
                delay = parsedate_to_datetime(retry_after).timestamp() - time.time()
            except (TypeError, ValueError, OverflowError):
                raise error from None
        else:
            delay = 2
        if delay > 5:
            raise
        error.close()
    time.sleep(max(delay, 1))
    return api(url, params, headers)


def pdf_location(url, **metadata):
    return {"pdf_url": url, **metadata}


def openalex_hit(row):
    locations = [row.get("best_oa_location"), *(row.get("locations") or [])]
    return {"external_id": row["id"].rsplit("/", 1)[-1], "doi": row.get("doi"),
            "title": row.get("title"), "year": row.get("publication_year"), "type": row.get("type"),
            "locations": [loc for loc in locations if loc and loc.get("is_oa")]}


def semantic_hit(row):
    pdf = row.get("openAccessPdf") or {}
    return {"external_id": row["paperId"], "doi": (row.get("externalIds") or {}).get("DOI"),
            "title": row.get("title"), "year": row.get("year"), "abstract": row.get("abstract"),
            "type": next(iter(row.get("publicationTypes") or []), None),
            "locations": [pdf_location(pdf["url"], license=pdf.get("license"), status=pdf.get("status"))]
            if pdf.get("url") and pdf.get("status") != "CLOSED" else []}


def crossref_hit(row):
    dates = (row.get("published") or row.get("issued") or {}).get("date-parts") or [[]]
    return {"external_id": row["DOI"], "doi": row["DOI"],
            "title": next(iter(row.get("title") or []), None), "year": next(iter(dates[0]), None),
            "type": row.get("type"), "landing_page_url": row.get("URL")}


def requests_for(provider, query, cfg):
    """请求参数按来源生成，记录实际提交的查询和每页返回量。"""
    count = cfg["max_candidates"]
    since, until = cfg["since"], cfg["until"]
    if provider == "openalex":
        params = {"search": query, "filter": f"from_publication_date:{since},to_publication_date:{until}",
                  "per_page": min(count, 100), "cursor": "*"}
        if cfg.get("articles_only"):
            params["filter"] += ",type:article"
        for _ in range((count + params["per_page"] - 1) // params["per_page"]):
            data = get_openalex(params)
            yield dict(params), data["meta"]["count"], [openalex_hit(row) for row in data["results"]]
            cursor = data["meta"].get("next_cursor")
            if not cursor or cursor == params["cursor"] or not data["results"]:
                break
            params["cursor"] = cursor
        return
    if provider == "semantic-scholar":
        key = os.getenv("SEMANTIC_SCHOLAR_API_KEY", "").strip()
        headers = {"x-api-key": key} if key else {}
        params = {"query": query, "publicationDateOrYear": f"{since}:{until}", "limit": min(count, 100),
                  "offset": 0, "fields": "externalIds,title,year,abstract,publicationTypes,openAccessPdf"}
        if cfg.get("articles_only"):
            params["publicationTypes"] = "JournalArticle"
        while params["offset"] < min(count, 1000):
            data = semantic_search(params, headers)
            yield dict(params), data.get("total"), [semantic_hit(row) for row in (data.get("data") or [])]
            offset = data.get("next")
            if offset is None or offset <= params["offset"]:
                break
            params["offset"] = offset
        return
    params = {"query.bibliographic": query, "rows": count,
              "filter": f"from-pub-date:{since},until-pub-date:{until}"}
    if cfg.get("articles_only"):
        params["filter"] += ",type:journal-article"
    data = api("https://api.crossref.org/works", params)["message"]
    yield params, data["total-results"], [crossref_hit(row) for row in data["items"]]


def text_query(query):
    """从适用范围内的布尔表达式取正向词条。排除表达式须单独配置。"""
    if re.search(r"\bNOT\b", query):
        raise ValueError("含 NOT 的检索请在 provider_queries 中为该来源填写等价的独立查询")
    return " ".join(re.sub(r'\b(?:AND|OR)\b|["()]', " ", query).split())


def upsert(db, provider, hit, preferred_id=None):
    external = str(hit["external_id"])
    doi = doi_key(hit.get("doi")) or None
    existing = db.execute("SELECT doc_id FROM sources WHERE provider=? AND external_id=?",
                          (provider, external)).fetchone()
    doi_match = db.execute("SELECT id FROM documents WHERE doi=?", (doi,)).fetchone() if doi else None
    doc_id = (doi_match[0] if doi_match else existing[0] if existing else
              preferred_id or "doc-" + stable_id(doi or [provider, external]))
    db.execute("""INSERT INTO documents(id,doi,title,year) VALUES (?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET title=COALESCE(documents.title,excluded.title),
                year=COALESCE(documents.year,excluded.year),doi=COALESCE(documents.doi,excluded.doi)""",
               (doc_id, doi, hit.get("title"), hit.get("year")))
    db.execute("""INSERT INTO sources VALUES (?,?,?,?) ON CONFLICT(provider,external_id)
                DO UPDATE SET doc_id=excluded.doc_id,payload=excluded.payload""",
               (provider, external, doc_id, pack(hit)))
    return doc_id


def record_file(db, root, doc_id, source, provenance, role="main", preferred_id=None, copy=True):
    """同一论文、角色和哈希复用文件；不同文件版本保留独立标识。"""
    with source.open("rb") as stream:
        if not stream.read(1024).lstrip().startswith(b"%PDF-"):
            raise ValueError("文件内容不是 PDF")
    digest = sha256(source)
    existing = db.execute("SELECT * FROM files WHERE doc_id=? AND digest=? AND role=?",
                          (doc_id, digest, role)).fetchone()
    file_id = existing["id"] if existing else preferred_id or f"{doc_id}-{role}-{digest[:12]}"
    target = root / existing["path"] if existing else root / "文献采集" / "pdfs" / (file_id + ".pdf")
    if not copy and not existing:
        target = source
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() and sha256(target) != digest:
        raise ValueError(f"{file_id} 的本地文件已变化")
    if not target.exists():
        with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".part", delete=False) as temp:
            staged = Path(temp.name)
        try:
            shutil.copyfile(source, staged)
            if sha256(staged) != digest:
                raise ValueError("导入期间源文件发生变化")
            staged.replace(target)
        finally:
            staged.unlink(missing_ok=True)
    db.execute("INSERT OR IGNORE INTO files VALUES (?,?,?,?,?,?)",
               (file_id, doc_id, digest, target.relative_to(root).as_posix(), role, pack(provenance)))
    db.execute("INSERT OR IGNORE INTO file_sources VALUES (?,?)", (file_id, pack(provenance)))
    db.execute("DELETE FROM issues WHERE stage='collect' AND subject=? AND code='fulltext_missing'", (doc_id,))
    return file_id


def migrate_v1(db, root):
    """登记第一版 PDF、候选和原始路径；保留原文件并由第二版重跑字段。"""
    directory = root / "文献采集"
    assets = directory / "assets.jsonl"
    if assets.exists():
        for row in read_jsonl(assets):
            hit = {"external_id": row["doc_id"], "doi": row.get("doi")}
            doc_id = upsert(db, "v1", hit, row["doc_id"])
            if row["status"] != "ok":
                issue(db, "collect", doc_id, "fulltext_missing", row)
                continue
            path = directory / row["path"]
            if not path.is_file() or sha256(path) != row["sha256"]:
                issue(db, "collect", doc_id, "legacy_file_missing_or_changed", {"path": str(path)})
                continue
            role = "main" if row["file_id"].endswith("-main") else "supplement"
            record_file(db, root, doc_id, path, row, role, row["file_id"], copy=False)
    candidates = directory / "candidates.jsonl"
    if candidates.exists():
        for row in read_jsonl(candidates):
            upsert(db, "openalex", {**row, "external_id": row["doc_id"],
                                    "locations": row.get("open_locations", [])}, row["doc_id"])


def doi_lookup(db, doi):
    doi = doi_key(doi)
    if not re.fullmatch(r"10\.\d{4,9}/\S+", doi):
        raise ValueError("请输入 DOI 或 doi.org 链接")
    doc_id = upsert(db, "manual-doi", {"external_id": doi, "doi": doi})
    try:
        hit = crossref_hit(api("https://api.crossref.org/works/" + quote(doi, safe=""))["message"])
        upsert(db, "crossref", hit)
    except (OSError, KeyError, ValueError) as error:
        issue(db, "collect", doc_id, "metadata_unavailable", {"doi": doi, "error": str(error)})
    else:
        db.execute("DELETE FROM issues WHERE stage='collect' AND subject=? AND code='metadata_unavailable'", (doc_id,))
    return doc_id


def ris_rows(path):
    item = {}
    mapping = {"TI": "title", "T1": "title", "DO": "doi", "PY": "year", "Y1": "year",
               "UR": "url", "L1": "pdf_url", "AB": "abstract", "TY": "type"}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        match = re.match(r"^([A-Z0-9]{2})\s*-\s*(.*)", line)
        if not match:
            continue
        tag, value = match.groups()
        if tag == "ER":
            yield item
            item = {}
        elif tag in mapping and value:
            item[mapping[tag]] = value
    if item:
        yield item


def import_records(db, path):
    suffix = path.suffix.lower()
    if suffix == ".ris":
        rows = list(ris_rows(path))
    elif suffix == ".bib":
        try:
            from bibtexparser import loads
        except ImportError as error:
            raise ValueError("读取 BibTeX 需安装 bibtexparser 1.x，或先导出 RIS/CSV") from error
        rows = loads(path.read_text(encoding="utf-8-sig")).entries
    elif suffix == ".csv":
        with path.open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream))
    else:
        raise ValueError("题录格式支持 RIS、CSV 和 BibTeX")
    ids = []
    for row in rows:
        aliases = {"article title": "title", "publication year": "year", "document title": "title"}
        hit = {aliases.get(key.strip().lower(), key.strip().lower()): val
               for key, val in row.items() if key and val}
        if not hit.get("doi") and not hit.get("title"):
            continue
        year = re.search(r"\b\d{4}\b", str(hit.get("year", "")))
        hit["year"] = int(year.group()) if year else None
        hit["external_id"] = doi_key(hit.get("doi")) or stable_id(hit.get("title"), hit["year"])
        hit["locations"] = [pdf_location(hit["pdf_url"])] if hit.get("pdf_url") else []
        hit["import_file"] = path.name
        ids.append(upsert(db, "import:" + path.stem, hit))
    if not ids:
        raise ValueError(f"{path.name} 无可识别题录，至少需要 DOI 或题名")
    return ids


def import_pdf(db, root, path, doc=None, role="main"):
    from pypdf import PdfReader

    title = None
    doi = None
    try:
        reader = PdfReader(path)
        title = (reader.metadata or {}).get("/Title")
        head = (reader.pages[0].extract_text() or "")[:5000]
        fallback = re.search(r"(?:https?://(?:dx\.)?doi\.org/|\bdoi\s*:\s*)(10\.\d{4,9}/[-._;()/:A-Z0-9]+)", head, re.I)
        doi = fallback[1].rstrip(".,;)") if fallback else None
    except Exception:
        # 即使无文本层或解析失败，仍登记合法 PDF，交给解析阶段复核。
        pass
    digest = sha256(path)
    if doc:
        row = db.execute("SELECT id FROM documents WHERE id=? OR doi=?", (doc, doi_key(doc))).fetchone()
        if not row:
            raise ValueError(f"文献 {doc} 未登记，请先导入 DOI 或题录")
        if doi and role == "main":
            expected = db.execute("SELECT doi FROM documents WHERE id=?", (row[0],)).fetchone()[0]
            if expected and doi_key(doi) != expected:
                raise ValueError("首页识别出的 DOI 与指定文献不一致")
        doc_id = row[0]
    else:
        matches = list(db.execute("SELECT DISTINCT doc_id FROM files WHERE digest=?", (digest,)))
        if len(matches) == 1:
            doc_id = matches[0][0]
        else:
            existing = db.execute("SELECT id,title FROM documents WHERE doi=?", (doi_key(doi),)).fetchone()
            # 首页可能提到别的 DOI。题名冲突时先独立登记，保留可能的关联供核查。
            conflict = existing and title and existing["title"] and normalized_title(title) != normalized_title(existing["title"])
            doc_id = upsert(db, "local-pdf", {"external_id": digest, "doi": None if conflict else doi,
                                              "title": title or path.stem})
            if conflict:
                issue(db, "collect", doc_id, "doi_title_mismatch",
                      {"detected_doi": doi, "possible_doc_id": existing["id"], "possible_title": existing["title"]})
    return record_file(db, root, doc_id, path, {"kind": "local", "filename": path.name, "detected_doi": doi}, role)


def normalized_title(value):
    return re.sub(r"[^\w]+", "", str(value).casefold())


def direct_pdf(db, root, url, doc_id, provenance=None, role="main"):
    if urlsplit(url).scheme != "https" or not urlsplit(url).hostname:
        raise ValueError("全文下载需使用 HTTPS PDF 直链")
    opener = build_opener(HTTPSRedirect())
    dest = root / "文献采集"
    dest.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=dest, suffix=".part") as temp:
        request = Request(url, headers={"User-Agent": "MaterialsLiterature/2.0", "Accept": "application/pdf"})
        with opener.open(request, timeout=30) as response:
            size = 0
            while chunk := response.read(65536):
                size += len(chunk)
                if size > 50 * 1024 * 1024:
                    raise ValueError("远程 PDF 超过 50 MiB")
                temp.write(chunk)
            resolved = response.geturl()
        temp.flush()
        return record_file(db, root, doc_id, Path(temp.name),
                           {**(provenance or {}), "url": url, "resolved_url": resolved}, role)


def has_main(db, root, doc_id):
    paths = db.execute("SELECT path FROM files WHERE doc_id=? AND role='main'", (doc_id,))
    return any((root / row[0]).is_file() for row in paths)


def fetch_document(db, root, doc_id, run_id=None, lookup=False):
    """获取指定论文的开放全文。只有显式指定的题录才额外查询 DOI。"""
    doc = db.execute("SELECT doi,status FROM documents WHERE id=?", (doc_id,)).fetchone()
    if doc["status"] == "excluded" or has_main(db, root, doc_id):
        return None
    errors = []
    if lookup and doc["doi"]:
        try:
            key = os.getenv("OPENALEX_API_KEY", "").strip()
            headers = {"Authorization": f"Bearer {key}"} if key else {}
            doi_url = "https://doi.org/" + quote(doc["doi"], safe="/")
            hit = openalex_hit(api("https://api.openalex.org/works/" + doi_url, headers=headers))
            upsert(db, "openalex", hit)
        except (OSError, ValueError, KeyError) as error:
            errors.append({"provider": "openalex", "error": str(error)})
    attempted = {}
    for row in db.execute("SELECT * FROM sources WHERE doc_id=? ORDER BY provider='openalex' DESC", (doc_id,)):
        for loc in load(row["payload"]).get("locations") or []:
            if loc.get("pdf_url"):
                attempted.setdefault(loc["pdf_url"], {**loc, "provider": row["provider"], "run_id": run_id})
    for url, provenance in attempted.items():
        try:
            return direct_pdf(db, root, url, doc_id, provenance)
        except (OSError, ValueError) as error:
            errors.append({"url": url, "error": str(error)})
    issue(db, "collect", doc_id, "fulltext_missing", {"attempts": errors, "run_id": run_id})
    return None


def collect(db, root, run_id, cfg):
    """记录每个来源的成功与失败，交替纳入候选并独立控制新增 PDF 上限。"""
    ranked = []
    for provider in cfg["sources"]:
        hits = []
        for query in cfg.get("provider_queries", {}).get(provider, cfg["queries"]):
            actual = query
            try:
                if provider != "openalex":
                    actual = text_query(query)
                for params, count, rows in requests_for(provider, actual, cfg):
                    db.execute("INSERT INTO searches VALUES (?,?,?,?,?,?)",
                               (run_id, provider, actual, pack(params), "ok", pack({"total": count, "returned": len(rows)})))
                    for row in rows[:cfg["max_candidates"]]:
                        hits.append(upsert(db, provider, row))
                    db.commit()
            except (OSError, ValueError, KeyError) as error:
                message = str(error)
                detail = {"error": message}
                if isinstance(error, HTTPError):
                    detail["http_status"] = error.code
                    retry_after = (error.headers or {}).get("Retry-After")
                    if retry_after:
                        detail["retry_after"] = retry_after
                    if error.code == 429:
                        message = "HTTP 429，请求被限流"
                        if provider == "semantic-scholar":
                            message += "。可稍后重试或配置 SEMANTIC_SCHOLAR_API_KEY"
                    error.close()
                db.execute("INSERT INTO searches VALUES (?,?,?,?,?,?)",
                           (run_id, provider, actual, "{}", "error", pack(detail)))
                db.commit()
                print(f"{provider} 查询失败：{message}")
        ranked.append(list(dict.fromkeys(hits)))
    if not db.execute("SELECT 1 FROM searches WHERE run_id=? AND status='ok'", (run_id,)).fetchone():
        raise ValueError("所有检索来源均未返回结果，请查看 status 或改用本地导入")
    seen = {}
    for index in range(max(map(len, ranked), default=0)):
        for hits in ranked:
            if index < len(hits):
                seen[hits[index]] = None
    candidates = list(seen)[:cfg["max_candidates"]]
    db.execute("DELETE FROM run_candidates WHERE run_id=?", (run_id,))
    db.executemany("INSERT INTO run_candidates VALUES (?,?,?)",
                   ((run_id, doc, cfg["profile"]) for doc in candidates))
    db.commit()
    if cfg["max_pdfs"] == 0:
        print(f"{len(candidates)} 条候选")
        return
    if candidates:
        print(f"已汇总 {len(candidates)} 条候选，正在检查全文链接……", flush=True)
    # 已成功且文件仍存在的本轮资产也计入上限，确保续跑不扩大下载量。
    fetched = sum(load(row["provenance"]).get("run_id") == run_id
                  and (root / row["path"]).is_file() for row in db.execute("SELECT path,provenance FROM files"))
    for doc_id in candidates:
        if fetched >= cfg["max_pdfs"]:
            break
        if fetch_document(db, root, doc_id, run_id):
            fetched += 1
        db.commit()
    print(f"{len(candidates)} 条候选，{fetched} 份本轮新增 PDF")
