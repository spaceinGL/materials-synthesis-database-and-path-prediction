"""文献采集。数据库检索、题录归一化和全文交接都使用同一套文献记录。"""

import csv
import json
import os
import re
import shutil
import tempfile
import time
from collections import Counter, defaultdict
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from http.client import HTTPException
from itertools import zip_longest
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urljoin, urlsplit
from urllib.request import Request, build_opener, urlopen
from xml.etree import ElementTree

from 文献采集.collect import HTTPSRedirect, doi_key, get_openalex, read_jsonl, sha256
from workflow import file_path, issue, load, pack, stable_id

PROVIDERS = ("openalex", "semantic-scholar", "crossref", "web-of-science", "scopus", "sciencedirect")
ELSEVIER_SOURCES = ("scopus", "sciencedirect")
REQUIRED_API_KEYS = {"web-of-science": "WOS_API_KEY", "scopus": "SCOPUS_API_KEY",
                     "sciencedirect": "SCIENCEDIRECT_API_KEY"}
SCOPUS_SEARCH = "https://api.elsevier.com/content/search/scopus"
SCIENCEDIRECT_SEARCH = "https://api.elsevier.com/content/search/sciencedirect"
WOS_DOCUMENTS = "https://api.clarivate.com/apis/wos-starter/v1/documents"
SEMANTIC_SEARCH = "https://api.semanticscholar.org/graph/v1/paper/search"
PMC_BUCKET = "https://pmc-oa-opendata.s3.amazonaws.com"
HTTP_TIMEOUT = 12
OPENALEX_CONTENT_PDF = re.compile(r"https://content\.openalex\.org/works/W\d+\.pdf")

PUBLICATION_TYPES = {"journal": "期刊文章", "conference": "会议论文", "preprint": "预印本（含 arXiv）",
                     "thesis": "学位论文", "book-chapter": "图书章节"}
PUBLICATION_CODES = {
    "openalex": {"journal": ("article", "review"), "conference": ("conference-paper",),
                 "preprint": ("preprint",), "thesis": ("dissertation",), "book-chapter": ("book-chapter",)},
    "crossref": {"journal": ("journal-article",), "conference": ("proceedings-article",),
                 "preprint": ("posted-content",), "thesis": ("dissertation",), "book-chapter": ("book-chapter",)},
    "semantic-scholar": {"journal": ("JournalArticle", "Review"), "conference": ("Conference",),
                          "book-chapter": ("BookSection",)},
    "web-of-science": {"journal": ("Article", "Review"), "conference": ("Proceedings Paper",),
                      "book-chapter": ("Book Chapter",)},
    "scopus": {"journal": ("ar", "re"), "conference": ("cp",), "book-chapter": ("ch",)},
}


def type_codes(provider, selected):
    codes = PUBLICATION_CODES.get(provider, {})
    return [code for kind in selected for code in codes.get(kind, ())]


def publication_type(provider, hit):
    raw_types = {str(code).strip().casefold() for code in (hit.get("types") or [hit.get("type")]) if code}
    # 会议论文或图书章节也可能同时带有普通的 Article 标签。
    for kind in ("conference", "preprint", "thesis", "book-chapter", "journal"):
        if not raw_types.intersection(code.casefold() for code in type_codes(provider, (kind,))):
            continue
        if provider == "crossref" and kind == "preprint" and hit.get("subtype") != "preprint":
            continue
        if kind == "journal":
            if provider in {"openalex", "scopus"} and hit.get("source_type") != "journal":
                continue
            if provider == "semantic-scholar" and "journalarticle" not in raw_types and not hit.get("journal"):
                continue
        return kind
    return None


def api(url, params=None, headers=None, *, put_body=None):
    if params:
        url += "?" + urlencode(params)
    body = None if put_body is None else pack(put_body).encode("utf-8")
    request = Request(url, data=body, method="GET" if body is None else "PUT",
                      headers={"User-Agent": "MaterialsLiterature/2.0", "Accept": "application/json"})
    if body is not None:
        request.add_header("Content-Type", "application/json")
    for name, value in (headers or {}).items():
        request.add_unredirected_header(name, value)
    with urlopen(request, timeout=HTTP_TIMEOUT) as response:
        return json.load(response)


def search_with_retry(url, params, headers, *, put_body=None):
    """短暂限流时按服务端提示重试一次。更长的等待交给操作者决定。"""
    try:
        return api(url, params, headers, put_body=put_body)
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
    return api(url, params, headers, put_body=put_body)


def pdf_location(url, **metadata):
    return {"pdf_url": url, **metadata}


def openalex_hit(row):
    locations = [row.get("best_oa_location"), *(row.get("locations") or [])]
    content_pdf = (row.get("content_urls") or {}).get("pdf") or ""
    source = ((row.get("primary_location") or {}).get("source") or {})
    return {"external_id": row["id"].rsplit("/", 1)[-1], "doi": row.get("doi"),
            "title": row.get("title"), "year": row.get("publication_year"), "type": row.get("type"),
            "source_type": source.get("type"),
            "content_pdf": content_pdf if OPENALEX_CONTENT_PDF.fullmatch(content_pdf) else None,
            "pmcid": (row.get("ids") or {}).get("pmcid"),
            "locations": [loc for loc in locations if loc and loc.get("is_oa")]}


def semantic_hit(row):
    pdf = row.get("openAccessPdf") or {}
    types = row.get("publicationTypes") or []
    return {"external_id": row["paperId"], "doi": (row.get("externalIds") or {}).get("DOI"),
            "title": row.get("title"), "year": row.get("year"), "abstract": row.get("abstract"),
            "type": next(iter(types), None), "types": types, "journal": (row.get("journal") or {}).get("name"),
            "locations": [pdf_location(pdf["url"], license=pdf.get("license"), status=pdf.get("status"))]
            if pdf.get("url") and pdf.get("status") != "CLOSED" else []}


def crossref_hit(row):
    dates = (row.get("published") or row.get("issued") or row.get("posted") or {}).get("date-parts") or [[]]
    return {"external_id": row["DOI"], "doi": row["DOI"],
            "title": next(iter(row.get("title") or []), None), "year": next(iter(dates[0]), None),
            "type": row.get("type"), "subtype": row.get("subtype"), "landing_page_url": row.get("URL")}


def crossref_api(path="", params=None):
    return api("https://api.crossref.org/works" + path, params)["message"]


def wos_hit(row):
    identifiers = row.get("identifiers") or {}
    source = row.get("source") or {}
    types = row.get("types") or []
    return {"external_id": row["uid"], "doi": identifiers.get("doi"), "title": row.get("title"),
            "year": source.get("publishYear"), "journal": source.get("sourceTitle"),
            "type": next(iter(types), None), "types": types,
            "landing_page_url": (row.get("links") or {}).get("record")}


def required_api_key(provider):
    variable = REQUIRED_API_KEYS[provider]
    if variable in os.environ:
        return os.environ[variable].strip()
    return os.getenv("ELSEVIER_API_KEY", "").strip() if provider in ELSEVIER_SOURCES else ""


def publication_year(value):
    year = str(value or "")[:4]
    return int(year) if year.isdecimal() else None


def in_publication_range(value, since, until):
    # Search filters at the provider work by year. Refine the range when a full date is supplied.
    day = str(value or "")[:10]
    return not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) or since <= day <= until


def scopus_hit(row, identifier):
    return {"external_id": identifier, "doi": row.get("prism:doi"), "title": row.get("dc:title"),
            "year": publication_year(row.get("prism:coverDate")), "journal": row.get("prism:publicationName"),
            "type": row.get("subtypeDescription"), "types": [row["subtype"]] if row.get("subtype") else [],
            "source_type": str(row.get("prism:aggregationType") or "").casefold(), "abstract": row.get("dc:description"),
            "landing_page_url": next((link.get("@href") for link in row.get("link") or []
                                      if link.get("@ref") == "scopus"), None)}


def sciencedirect_hit(row, identifier):
    return {"external_id": identifier, "doi": row.get("doi"), "title": row.get("title"),
            "year": publication_year(row.get("publicationDate")), "journal": row.get("sourceTitle"),
            "pii": row.get("pii"), "is_oa": row.get("openAccess"), "landing_page_url": row.get("uri")}


def elsevier_requests(provider, query, cfg):
    key = required_api_key(provider)
    headers = {"X-ELS-APIKey": key}
    if token := os.getenv("ELSEVIER_INSTTOKEN", "").strip():
        headers["X-ELS-Insttoken"] = token
    since, until = cfg["since"], cfg["until"]
    first_year, last_year = since[:4], until[:4]
    years = first_year if first_year == last_year else f"{first_year}-{last_year}"
    remaining = cfg["max_candidates"]
    if provider == "scopus":
        scopus_query = query if re.match(r"[\s(]*[a-z][a-z-]+\(", query, re.I) else f"TITLE-ABS-KEY({query})"
        selected = cfg.get("publication_types", [])
        if selected:
            clauses = [f"DOCTYPE({' OR '.join(codes)})" + (" AND SRCTYPE(j)" if kind == "journal" else "")
                       for kind, codes in PUBLICATION_CODES[provider].items() if kind in selected]
            scopus_query = f"({scopus_query}) AND (" + " OR ".join(f"({clause})" for clause in clauses) + ")"
        elif cfg.get("articles_only"):
            scopus_query = f"({scopus_query}) AND DOCTYPE(ar) AND SRCTYPE(j)"
        params = {"query": scopus_query, "date": years, "view": "STANDARD", "count": min(25, remaining),
                  "sort": "relevancy"}
        for offset in range(0, 5000, params["count"]):
            params["start"] = offset
            data = search_with_retry(SCOPUS_SEARCH, params, headers)["search-results"]
            total = int(data["opensearch:totalResults"])
            rows = data.get("entry") or []
            hits = [scopus_hit(row, identifier) for row in rows
                    if (identifier := row.get("eid") or row.get("dc:identifier") or row.get("prism:doi"))
                    and in_publication_range(row.get("prism:coverDate"), since, until)]
            yield dict(params), total, hits[:remaining]
            remaining -= len(hits)
            if remaining <= 0 or not rows or offset + len(rows) >= total:
                return
    else:
        page_size = next(size for size in (10, 25, 50, 100) if size >= min(remaining, 100))
        for offset in range(0, 6000, page_size):
            body = {"qs": query, "date": years, "display": {"offset": offset, "show": page_size}}
            data = search_with_retry(SCIENCEDIRECT_SEARCH, None, headers, put_body=body)
            total = int(data["resultsFound"])
            rows = data.get("results") or []
            hits = [sciencedirect_hit(row, identifier) for row in rows
                    if (identifier := row.get("pii") or row.get("doi"))
                    and in_publication_range(row.get("publicationDate"), since, until)]
            yield body, total, hits[:remaining]
            remaining -= len(hits)
            if remaining <= 0 or not rows or offset + len(rows) >= total:
                return


def requests_for(provider, query, cfg):
    """请求参数按来源生成，记录实际提交的查询和每页返回量。"""
    count = cfg["max_candidates"]
    since, until = cfg["since"], cfg["until"]
    selected = cfg.get("publication_types", [])
    codes = type_codes(provider, selected)
    if selected and not codes:
        return
    if provider == "openalex":
        use_cursor = bool(os.getenv("OPENALEX_API_KEY", "").strip())
        params = {"search": query, "filter": f"from_publication_date:{since},to_publication_date:{until}",
                  "per_page": min(count, 100)}
        if use_cursor:
            params["cursor"] = "*"
        if selected:
            params["filter"] += ",type:" + "|".join(codes)
        elif cfg.get("articles_only"):
            params["filter"] += ",type:article"
        pages = (count + params["per_page"] - 1) // params["per_page"]
        for page in range(1, pages + 1):
            if not use_cursor:
                params["page"] = page
            data = get_openalex(params)
            yield dict(params), data["meta"]["count"], [openalex_hit(row) for row in data["results"]]
            if not data["results"] or page * params["per_page"] >= data["meta"]["count"]:
                break
            if not use_cursor:
                continue
            cursor = data["meta"].get("next_cursor")
            if not cursor or cursor == params["cursor"]:
                break
            params["cursor"] = cursor
        return
    if provider == "semantic-scholar":
        key = os.getenv("SEMANTIC_SCHOLAR_API_KEY", "").strip()
        headers = {"x-api-key": key} if key else {}
        params = {"query": query, "publicationDateOrYear": f"{since}:{until}", "limit": min(count, 100),
                  "offset": 0, "fields": "externalIds,title,year,abstract,publicationTypes,openAccessPdf,journal"}
        if selected:
            params["publicationTypes"] = ",".join(codes)
        elif cfg.get("articles_only"):
            params["publicationTypes"] = "JournalArticle"
        while params["offset"] < min(count, 1000):
            data = search_with_retry(SEMANTIC_SEARCH, params, headers)
            yield dict(params), data.get("total"), [semantic_hit(row) for row in (data.get("data") or [])]
            offset = data.get("next")
            if offset is None or offset <= params["offset"]:
                break
            params["offset"] = offset
        return
    if provider == "web-of-science":
        key = required_api_key(provider)
        wos_query = query if re.match(r"[\s(]*[a-z]{2,}\s*=", query, re.I) else f"TS=({query})"
        if selected:
            wos_query = f"({wos_query}) AND DT=(" + " OR ".join(f'"{code}"' for code in codes) + ")"
        elif cfg.get("articles_only"):
            wos_query = f"({wos_query}) AND DT=(Article)"
        params = {"db": "WOS", "q": wos_query, "publishTimeSpan": f"{since}+{until}",
                  "limit": min(count, 50), "sortField": "RS+D"}
        for offset in range(0, count, params["limit"]):
            if offset:
                time.sleep(1)
            params["page"] = offset // params["limit"] + 1
            data = search_with_retry(WOS_DOCUMENTS, params, {"X-ApiKey": key})
            total = data["metadata"]["total"]
            rows = data.get("hits") or []
            yield dict(params), total, [wos_hit(row) for row in rows[:count - offset]]
            if not rows or offset + len(rows) >= total:
                break
        return
    if provider in ELSEVIER_SOURCES:
        yield from elsevier_requests(provider, query, cfg)
        return
    params = {"query.bibliographic": query, "rows": count,
              "filter": f"from-pub-date:{since},until-pub-date:{until}"}
    if selected:
        params["filter"] += "".join(f",type:{code}" for code in codes)
    elif cfg.get("articles_only"):
        params["filter"] += ",type:journal-article"
    data = crossref_api(params=params)
    yield params, data["total-results"], [crossref_hit(row) for row in data["items"]]


def text_query(query):
    """从适用范围内的布尔表达式取正向词条。排除表达式须单独配置。"""
    if re.search(r"\bNOT\b", query):
        raise ValueError("含 NOT 的检索请在 provider_queries 中为该来源填写等价的独立查询")
    return " ".join(re.sub(r'\b(?:AND|OR)\b|["()]', " ", query).split())


def document_id(db, provider, hit, preferred_id=None, *, pending=None):
    """按 DOI 和来源标识匹配已登记文献，以及本轮尚未写入的题录。"""
    source = (provider, str(hit["external_id"]))
    doi = doi_key(hit.get("doi"))
    known = pending if pending is not None else {}
    doc_id = known.get(doi)
    if doi and not doc_id:
        row = db.execute("SELECT id FROM documents WHERE doi=?", (doi,)).fetchone()
        doc_id = row[0] if row else None
    if not doc_id:
        doc_id = known.get(source)
    if not doc_id:
        row = db.execute("SELECT doc_id FROM sources WHERE provider=? AND external_id=?", source).fetchone()
        doc_id = row[0] if row else preferred_id or "doc-" + stable_id(doi or source)
    if pending is not None:
        pending[source] = doc_id
        if doi:
            pending[doi] = doc_id
    return doc_id


def upsert(db, provider, hit, preferred_id=None):
    doc_id = document_id(db, provider, hit, preferred_id)
    save_hit(db, doc_id, provider, hit)
    return doc_id


def save_hit(db, doc_id, provider, hit):
    if kind := publication_type(provider.removesuffix("-doi"), hit):
        hit = {**hit, "publication_type": kind}
    external = str(hit["external_id"])
    doi = doi_key(hit.get("doi")) or None
    db.execute("""INSERT INTO documents(id,doi,title,year) VALUES (?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET title=COALESCE(documents.title,excluded.title),
                year=COALESCE(documents.year,excluded.year),doi=COALESCE(documents.doi,excluded.doi)""",
               (doc_id, doi, hit.get("title"), hit.get("year")))
    db.execute("""INSERT INTO sources VALUES (?,?,?,?) ON CONFLICT(provider,external_id)
                DO UPDATE SET doc_id=excluded.doc_id,payload=excluded.payload""",
               (provider, external, doc_id, pack(hit)))


def record_file(db, root, doc_id, source, provenance, role="main", preferred_id=None, copy=True):
    """同一论文、角色和哈希复用文件；不同文件版本保留独立标识。"""
    with source.open("rb") as stream:
        if not stream.read(1024).lstrip().startswith(b"%PDF-"):
            raise ValueError("文件内容不是 PDF")
    digest = sha256(source)
    existing = db.execute("SELECT * FROM files WHERE doc_id=? AND digest=? AND role=?",
                          (doc_id, digest, role)).fetchone()
    file_id = existing["id"] if existing else preferred_id or f"{doc_id}-{role}-{digest[:12]}"
    target = file_path(existing, root) if existing else root / "文献采集" / "pdfs" / (file_id + ".pdf")
    if not copy and not existing:
        target = source
    if not target.resolve().is_relative_to((root / "文献采集").resolve()):
        raise ValueError("非法的 PDF 文件路径")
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
    """登记第一版 PDF、候选和原始路径；保留原文件并由统一入口重跑字段。"""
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
        hit = crossref_hit(crossref_api("/" + quote(doi, safe="")))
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


def read_records(path):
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
    hits = []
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
        hits.append(hit)
    if not hits:
        raise ValueError(f"{path.name} 无可识别题录，至少需要 DOI 或题名")
    return hits


def import_records(db, path, *, provider=None):
    """用户主动导入的题录全部登记，作为检索来源的导出文件则由 collect 统一筛选。"""
    return [upsert(db, provider or "import:" + path.stem, hit) for hit in read_records(path)]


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


def open_fulltext(url, accept):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None:
        raise ValueError("全文获取需使用 HTTPS 链接")
    opener = build_opener(HTTPSRedirect())
    request = Request(url, headers={"User-Agent": "MaterialsLiterature/2.0", "Accept": accept})
    return opener.open(request, timeout=HTTP_TIMEOUT)


def direct_pdf(db, root, url, doc_id, provenance=None, role="main"):
    fetch_url = url
    authenticated = urlsplit(url).netloc == "content.openalex.org"
    if authenticated:
        key = os.getenv("OPENALEX_API_KEY", "").strip()
        if not key:
            raise ValueError("OpenAlex 缓存 PDF 需要 OPENALEX_API_KEY")
        fetch_url = url + ("&" if urlsplit(url).query else "?") + urlencode({"api_key": key})
    dest = root / "文献采集"
    dest.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=dest, suffix=".part") as temp:
        with open_fulltext(fetch_url, "application/pdf") as response:
            prefix = response.read(1024)
            if not prefix.lstrip().startswith(b"%PDF-"):
                raise ValueError("文件内容不是 PDF")
            temp.write(prefix)
            size = len(prefix)
            while chunk := response.read(65536):
                size += len(chunk)
                if size > 50 * 1024 * 1024:
                    raise ValueError("远程 PDF 超过 50 MiB")
                temp.write(chunk)
            length = response.headers.get("Content-Length", "")
            if length.isdecimal() and size != int(length):
                raise ValueError("PDF 下载未完成")
            resolved = url if authenticated else response.geturl()
        temp.flush()
        return record_file(db, root, doc_id, Path(temp.name),
                           {**(provenance or {}), "url": url, "resolved_url": resolved}, role)


def has_main(db, root, doc_id):
    paths = db.execute("SELECT path FROM files WHERE doc_id=? AND role='main'", (doc_id,))
    return any((root / row[0]).is_file() for row in paths)


class CitationMetadata(HTMLParser):
    def __init__(self):
        super().__init__()
        self.dois = set()
        self.pdf_urls = []

    def handle_starttag(self, tag, attrs):
        if tag != "meta":
            return
        values = dict(attrs)
        name = (values.get("name") or "").lower()
        content = (values.get("content") or "").strip()
        if content and name == "citation_pdf_url":
            self.pdf_urls.append(content)
        if content and name == "citation_doi":
            self.dois.add(doi_key(content))


def landing_pdf_urls(url, doi):
    with open_fulltext(url, "text/html, application/pdf") as response:
        prefix = response.read(1024)
        if prefix.lstrip().startswith(b"%PDF-"):
            return [response.geturl()]
        if response.headers.get_content_type() not in {"text/html", "application/xhtml+xml"}:
            return []
        page = prefix + response.read(1024 * 1024 - len(prefix))
        metadata = CitationMetadata()
        metadata.feed(page.decode(response.headers.get_content_charset() or "utf-8", errors="replace"))
        if doi and metadata.dois and doi not in metadata.dois:
            raise ValueError("落地页 DOI 与题录不符")
        return [urljoin(response.geturl(), link) for link in metadata.pdf_urls]


def pmc_id(url):
    parsed = urlsplit(url)
    if parsed.hostname not in {"pmc.ncbi.nlm.nih.gov", "www.ncbi.nlm.nih.gov", "europepmc.org"}:
        return None
    match = re.search(r"/(PMC\d+)(?:/|$)", parsed.path, re.I)
    return match[1].upper() if match else None


def pmc_pdf_urls(pmcid, doi):
    params = urlencode({"list-type": 2, "prefix": pmcid + ".", "delimiter": "/", "max-keys": 20})
    with open_fulltext(PMC_BUCKET + "/?" + params, "application/xml") as response:
        listing = ElementTree.fromstring(response.read(65536))
    versions = []
    for prefix in listing.findall("./{*}CommonPrefixes/{*}Prefix"):
        name = (prefix.text or "").rstrip("/")
        if not re.fullmatch(rf"{pmcid}\.\d+", name):
            continue
        metadata = api(f"{PMC_BUCKET}/metadata/{name}.json")
        if metadata.get("pdf_url") and (not doi or doi_key(metadata.get("doi")) == doi):
            versions.append((name, metadata))
    versions.sort(key=lambda row: (row[1].get("is_manuscript") == "yes", -int(row[0].rsplit(".", 1)[1])))
    return [(f"{PMC_BUCKET}/{name}/{name}.pdf",
             {"pmcid": pmcid, "license": metadata.get("license_code"), "version": name})
            for name, metadata in versions]


def fulltext_error(error):
    if isinstance(error, HTTPError):
        error.close()
        return {"reason": f"http_{error.code}", "error": str(error)}
    if isinstance(error, (URLError, TimeoutError)):
        return {"reason": "network_error", "error": str(error)}
    reason = "non_pdf" if str(error) == "文件内容不是 PDF" else "invalid_response"
    return {"reason": reason, "error": str(error)}


def fulltext_result(db, run_id, doc_id, status, **detail):
    if run_id is not None:
        db.execute("""INSERT INTO fulltext_results VALUES (?,?,?,?)
                      ON CONFLICT(run_id,doc_id) DO UPDATE SET status=excluded.status,detail=excluded.detail""",
                   (run_id, doc_id, status, pack(detail)))


def openalex_doi(doi, key):
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    endpoint = "https://api.openalex.org/works/https://doi.org/" + quote(doi, safe="/")
    hit = openalex_hit(api(endpoint, headers=headers))
    if doi_key(hit.get("doi")) != doi:
        raise ValueError("OpenAlex 返回的 DOI 与题录不符")
    return hit


def fetch_document(db, root, doc_id, run_id=None):
    """从已知开放位置和同一 DOI 的补查结果获取正文。"""
    doc = db.execute("SELECT doi,status FROM documents WHERE id=?", (doc_id,)).fetchone()
    if doc["status"] == "excluded":
        fulltext_result(db, run_id, doc_id, "excluded")
        return None
    if has_main(db, root, doc_id):
        fulltext_result(db, run_id, doc_id, "existing")
        return None
    doi = doc["doi"]
    openalex_key = os.getenv("OPENALEX_API_KEY", "").strip()
    attempts = []
    tried = set()

    def attempt(stage, provider, target, action):
        key = (stage, target)
        if key in tried:
            return None
        tried.add(key)
        entry = {"stage": stage, "provider": provider, "target": target}
        try:
            value = action()
        except (OSError, ValueError, LookupError, HTTPException, ElementTree.ParseError) as error:
            attempts.append({**entry, **fulltext_error(error)})
            return None
        attempts.append({**entry, "reason": "ok" if value else "no_pdf_link"})
        return value

    def download(url, provider, metadata):
        provenance = {**metadata, "provider": provider, "run_id": run_id}
        file_id = attempt("download", provider, url, lambda: direct_pdf(db, root, url, doc_id, provenance))
        if file_id:
            fulltext_result(db, run_id, doc_id, "downloaded", file_id=file_id, provider=provider, attempts=attempts)
        return file_id

    def from_sources(sources):
        locations = [(provider, location) for provider, hit in sources for location in hit.get("locations") or []]
        pmcids = {}
        for provider, location in locations:
            url = location.get("pdf_url")
            landing = location.get("landing_page_url")
            identifier = (pmc_id(url) if url else None) or (pmc_id(landing) if landing else None)
            if identifier:
                pmcids[identifier] = None
            elif url and (file_id := download(url, provider, location)):
                return file_id
        for _, hit in sources:
            identifier = hit.get("pmcid") or ""
            if match := re.search(r"(?:^|/)(PMC\d+)/?$", identifier, re.I):
                pmcids[match[1].upper()] = None
        for identifier in pmcids:
            options = attempt("lookup", "pmc", identifier, lambda: pmc_pdf_urls(identifier, doi)) or []
            for url, metadata in options:
                if file_id := download(url, "pmc", metadata):
                    return file_id
        for provider, location in locations:
            landing = location.get("landing_page_url")
            if not landing or pmc_id(landing):
                continue
            options = attempt("landing", provider, landing, lambda: landing_pdf_urls(landing, doi)) or []
            for url in options:
                if file_id := download(url, provider, location):
                    return file_id
        for _, hit in sources:
            url = hit.get("content_pdf")
            if openalex_key and url and OPENALEX_CONTENT_PDF.fullmatch(url):
                if file_id := download(url, "openalex-content", {}):
                    return file_id
        return None

    sources = [(row["provider"], load(row["payload"])) for row in db.execute(
        "SELECT provider,payload FROM sources WHERE doc_id=? ORDER BY provider='openalex' DESC", (doc_id,))]
    if file_id := from_sources(sources):
        return file_id
    if doi:
        hit = attempt("lookup", "openalex", doi, lambda: openalex_doi(doi, openalex_key))
        if hit:
            upsert(db, "openalex-doi", hit, preferred_id=doc_id)
            sources.append(("openalex-doi", hit))
            if file_id := from_sources([("openalex-doi", hit)]):
                return file_id
    requires_key = not openalex_key and any(hit.get("content_pdf") for _, hit in sources)
    if requires_key:
        attempts.append({"stage": "download", "provider": "openalex-content", "reason": "api_key_required"})
    if any(item["stage"] == "download" and item["reason"] != "api_key_required" for item in attempts):
        status = "download_failed"
    elif requires_key:
        status = "api_key_required"
    elif any(item["reason"] not in {"ok", "no_pdf_link", "http_404"} for item in attempts):
        status = "lookup_failed"
    else:
        status = "no_open_pdf"
    fulltext_result(db, run_id, doc_id, status, attempts=attempts)
    issue(db, "collect", doc_id, "fulltext_missing", {"status": status, "attempts": attempts, "run_id": run_id})
    return None


def register_candidates(db, run_id, cfg, ranked):
    """在内存中按来源交替去重，只保存入选文献及其全部来源。"""
    pending = {}
    grouped = defaultdict(list)
    rankings = []
    for provider, rows in ranked:
        order = {}
        for hit in rows:
            doc = document_id(db, provider, hit, pending=pending)
            grouped[doc].append((provider, hit))
            order[doc] = None
        rankings.append(order)

    selected = set()
    for group in zip_longest(*rankings):
        for doc in group:
            if doc is None or doc in selected:
                continue
            for provider, hit in grouped[doc]:
                save_hit(db, doc, provider, hit)
            db.execute("INSERT INTO run_candidates VALUES (?,?,?)", (run_id, doc, cfg["profile"]))
            selected.add(doc)
            if len(selected) == cfg["max_candidates"]:
                return


def collect(db, root, run_id, cfg, *, progress=None):
    """记录每个来源的成功与失败，交替纳入候选并独立控制新增 PDF 上限。"""
    if db.execute("SELECT 1 FROM run_candidates WHERE run_id=? LIMIT 1", (run_id,)).fetchone():
        fetch_candidates(db, root, run_id, cfg["max_pdfs"], progress=progress)
        return
    ranked = []
    selected = set(cfg.get("publication_types", []))
    for provider in cfg["sources"]:
        if progress:
            progress(f"正在检索 {provider}")
        export_name = cfg.get("source_exports", {}).get(provider)
        if export_name:
            path = Path(export_name)
            try:
                hits = read_records(path)
            except (OSError, ValueError, csv.Error) as error:
                status, detail = "error", {"error": str(error)}
                print(f"{provider} 题录导入失败：{error}", flush=True)
            else:
                ranked.append((f"import:{provider}", hits))
                status, detail = "ok", {"returned": len({hit["external_id"] for hit in hits})}
            detail.update(mode="export", file=path.name)
            db.execute("INSERT INTO searches VALUES (?,?,?,?,?,?)",
                       (run_id, provider, "", "{}", status, pack(detail)))
            db.commit()
            continue
        reason = None
        unsupported = sorted(selected - PUBLICATION_CODES.get(provider, {}).keys())
        if selected and len(unsupported) == len(selected):
            reason = "publication_type_unsupported"
            message = f"{provider} 的当前接口无法筛选所选文献类型，本轮跳过该来源。"
        elif provider in REQUIRED_API_KEYS and not required_api_key(provider):
            reason = "api_key_required"
            message = f"{provider} 的在线检索需要 API 密钥。本轮跳过，可用 --source-export {provider}=文件 导入题录。"
        elif provider == "sciencedirect" and cfg.get("articles_only"):
            reason = "article_filter_unsupported"
            message = "ScienceDirect 搜索接口无法按期刊原始研究文章过滤。本轮跳过，可导入已筛选的题录。"
        if reason:
            db.execute("INSERT INTO searches VALUES (?,?,?,?,?,?)",
                       (run_id, provider, "", "{}", "skipped", pack({"reason": reason, "message": message})))
            db.commit()
            print(message, flush=True)
            continue
        hits = []
        for query in cfg.get("provider_queries", {}).get(provider, cfg["queries"]):
            actual = query
            try:
                if provider in {"semantic-scholar", "crossref"}:
                    actual = text_query(query)
                for params, count, rows in requests_for(provider, actual, cfg):
                    detail = {"total": count, "returned": len(rows)}
                    if selected:
                        rows = [row for row in rows if publication_type(provider, row) in selected]
                        detail.update(matched=len(rows), unsupported_types=unsupported)
                    db.execute("INSERT INTO searches VALUES (?,?,?,?,?,?)",
                               (run_id, provider, actual, pack(params), "ok", pack(detail)))
                    hits.extend(rows[:cfg["max_candidates"]])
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
                    elif error.code in {401, 403} and provider in ELSEVIER_SOURCES:
                        message = f"HTTP {error.code}，请核对该接口的密钥授权和机构访问方式"
                    error.close()
                db.execute("INSERT INTO searches VALUES (?,?,?,?,?,?)",
                           (run_id, provider, actual, "{}", "error", pack(detail)))
                db.commit()
                print(f"{provider} 查询失败：{message}")
        ranked.append((provider, hits))
    if not db.execute("SELECT 1 FROM searches WHERE run_id=? AND status='ok'", (run_id,)).fetchone():
        raise ValueError("所有检索来源均未返回结果，请查看 status 或改用本地导入")
    # 检索期间只提交每页统计，候选、文献和来源在发起全文请求前一起提交。
    with db:
        db.execute("BEGIN IMMEDIATE")
        register_candidates(db, run_id, cfg, ranked)
    ranked.clear()
    fetch_candidates(db, root, run_id, cfg["max_pdfs"], progress=progress)


def fetch_candidates(db, root, run_id, max_pdfs, *, progress=None):
    candidates = db.execute("""SELECT c.doc_id, r.status FROM run_candidates c
                              LEFT JOIN fulltext_results r USING(run_id, doc_id)
                              WHERE c.run_id=? ORDER BY c.rowid""", (run_id,)).fetchall()
    if candidates:
        print(f"第 {run_id} 轮共 {len(candidates)} 条候选，正在检查全文……", flush=True)
    # 已成功且文件仍存在的本轮资产也计入上限，确保续跑不扩大下载量。
    downloaded = {row["doc_id"] for row in db.execute("SELECT doc_id,path,provenance FROM files WHERE role='main'")
                  if load(row["provenance"]).get("run_id") == run_id and (root / row["path"]).is_file()}
    fetched = len(downloaded)
    for index, row in enumerate(candidates, 1):
        doc_id, status = row["doc_id"], row["status"]
        if progress:
            progress(f"正在检查第 {index}/{len(candidates)} 条全文，已新增 {fetched} 份 PDF")
        if doc_id in downloaded and status != "downloaded":
            fulltext_result(db, run_id, doc_id, "downloaded")
        elif status == "downloaded" and doc_id in downloaded:
            continue
        elif has_main(db, root, doc_id):
            fulltext_result(db, run_id, doc_id, "existing")
        elif status is not None and status not in {"existing", "downloaded"}:
            continue
        elif fetched >= max_pdfs:
            fulltext_result(db, run_id, doc_id, "limit_reached" if max_pdfs else "search_only")
        elif fetch_document(db, root, doc_id, run_id):
            fetched += 1
        db.commit()
        if index % 10 == 0 or index == len(candidates):
            print(f"已检查 {index}/{len(candidates)} 条，新增 {fetched} 份 PDF", flush=True)
    print(pack(fulltext_summary(db, run_id)), flush=True)


def fulltext_summary(db, run_id):
    results = db.execute("SELECT status,detail FROM fulltext_results WHERE run_id=?", (run_id,)).fetchall()
    count = db.execute("SELECT count(*) FROM run_candidates WHERE run_id=?", (run_id,)).fetchone()[0]
    statuses = Counter(row["status"] for row in results)
    if count > len(results):
        statuses["unrecorded"] = count - len(results)
    providers = Counter()
    for row in results:
        if row["status"] == "downloaded":
            providers[load(row["detail"]).get("provider") or "unknown"] += 1
    return {"run_id": run_id, "candidates": count, "fulltext_status": dict(statuses),
            "downloaded_by_provider": dict(providers)}
