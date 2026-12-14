"""文献采集：检索 OpenAlex 并按清单保存 PDF 与来源记录。"""

import argparse
import hashlib
import json
import os
import re
import shutil
import time
from datetime import date
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen


DEFAULT_QUERIES = [
    '"high entropy" AND (ferroelectric OR relaxor)',
    '"high-entropy" AND dielectric AND (ceramic OR perovskite)',
    '"high entropy" AND (ferroelectric OR relaxor) AND (sintering OR synthesis)',
]
USER_AGENT = "MaterialsLiteraturePilot/1.0"


def legacy_root():
    """保留早期 JSONL 命令，共用当前工作区，避免在程序目录生成数据。"""
    if not __package__:
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from workflow import ROOT
    from workspaces import current_workspace, open_workspace, prepare

    prepare(ROOT)
    return open_workspace(ROOT, current_workspace(ROOT))


def read_jsonl(path):
    with path.open(encoding="utf-8") as stream:
        for line_number, line in enumerate(stream, 1):
            if line.strip():
                try:
                    yield json.loads(line)
                except ValueError as error:
                    raise ValueError(f"{path}:{line_number}: {error}") from error


def write_jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".part")
    with temp.open("w", encoding="utf-8") as stream:
        for row in rows:
            stream.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")
    temp.replace(path)


def doi_key(value):
    return re.sub(r"^(https?://(?:dx\.)?doi\.org/|doi:\s*)", "", (value or "").strip(), flags=re.I).lower()


def openalex_rate_limit_reason(error: HTTPError) -> str:
    if error.fp is None:
        return ""
    with error:
        try:
            body = json.loads(error.read(8192))
        except (OSError, ValueError):
            return ""
    reason = body.get("reason") if isinstance(body, dict) else None
    return reason if isinstance(reason, str) and re.fullmatch(r"[a-z0-9_]{1,64}", reason) else ""


def get_openalex(params) -> dict[str, Any]:
    headers = {"User-Agent": USER_AGENT}
    key = os.getenv("OPENALEX_API_KEY", "").strip()
    if key:
        headers["Authorization"] = f"Bearer {key}"
    request = Request("https://api.openalex.org/works?" + urlencode(params), headers=headers)
    attempt = 0
    while True:
        try:
            with urlopen(request, timeout=40) as response:
                data = json.load(response)
        except HTTPError as error:
            if error.code not in {429, 500, 502, 503, 504}:
                raise
            retry_after = error.headers.get("Retry-After", "").strip()
            wait_seconds = int(retry_after) if retry_after.isdecimal() else None
            delay = wait_seconds if wait_seconds is not None else 2 ** attempt
            reason = openalex_rate_limit_reason(error) if error.code == 429 else ""
            if reason == "daily_budget":
                hint = "等每日额度重置后再试。"
                if not key:
                    hint = "请设置自己的 OPENALEX_API_KEY，或等匿名额度重置。"
                raise ValueError(f"OpenAlex HTTP 429：每日额度已用尽（daily_budget）。{hint}") from error
            if error.code == 429 and (attempt == 2 or delay > 30):
                hint = f"请等待至少 {wait_seconds} 秒再试。" if wait_seconds is not None else "请稍后再试。"
                if not key:
                    hint += "当前未设置 OPENALEX_API_KEY，可在 OpenAlex 账户设置中获取密钥。"
                detail = f"（{reason}）" if reason else ""
                raise ValueError(f"OpenAlex HTTP 429：请求受限{detail}。{hint}") from error
            if attempt == 2 or delay > 30:
                raise
            time.sleep(delay)
            attempt += 1
            continue

        if not isinstance(data, dict):
            raise ValueError("OpenAlex 响应不是 JSON 对象。")
        meta = data.get("meta")
        rows = data.get("results")
        if not isinstance(meta, dict) or not isinstance(meta.get("count"), int) or not isinstance(rows, list):
            raise ValueError("OpenAlex 响应缺少 meta.count 或 results，无法读取检索结果。")
        return data


def search(args):
    if not 1 <= args.page_size <= 100 or args.pages < 1:
        raise ValueError("每页须为 1–100 条，页数须大于零。")
    if args.since > args.until:
        raise ValueError("开始日期不能晚于结束日期。")
    if args.pages > 1 and not os.getenv("OPENALEX_API_KEY", "").strip():
        raise ValueError("多页游标检索需要设置 OPENALEX_API_KEY。")
    candidates, query_log = {}, []
    for query_index, query in enumerate(args.query or DEFAULT_QUERIES, 1):
        cursor = "*"
        for page_no in range(1, args.pages + 1):
            params = {
                "search": query, "cursor": cursor, "per_page": args.page_size,
                "filter": f"from_publication_date:{args.since},to_publication_date:{args.until}",
            }
            data = get_openalex(params)
            raw = args.work / "search_raw" / f"query-{query_index}-page-{page_no}.jsonl"
            write_jsonl(raw, [data])
            rows = data["results"]
            query_log.append({
                "run_date": date.today().isoformat(), "query": query, "filter": params["filter"],
                "page": page_no, "reported_count": data["meta"]["count"], "page_count": len(rows),
            })
            for work in rows:
                work_id = work["id"].rsplit("/", 1)[-1]
                doi = doi_key(work.get("doi"))
                key = doi or work_id
                entry = candidates.setdefault(key, {
                    "doc_id": work_id, "doi": doi or None, "title": work.get("title"),
                    "year": work.get("publication_year"), "type": work.get("type"),
                    "queries": [], "open_locations": [],
                })
                if query not in entry["queries"]:
                    entry["queries"].append(query)
                best = work.get("best_oa_location") or {}
                for location in [best, *(work.get("locations") or [])]:
                    if not location.get("is_oa"):
                        continue
                    item = {name: location.get(name) for name in (
                        "landing_page_url", "pdf_url", "license", "version",
                    )}
                    if item not in entry["open_locations"]:
                        entry["open_locations"].append(item)
            next_cursor = data["meta"].get("next_cursor")
            if not rows or not next_cursor or next_cursor == cursor:
                break
            cursor = next_cursor
    write_jsonl(args.work / "query_log.jsonl", query_log)
    write_jsonl(args.work / "candidates.jsonl", candidates.values())
    print(f"{len(candidates)} unique candidates")


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


class HTTPSRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, hdrs, newurl):
        if urlsplit(newurl).scheme != "https":
            raise ValueError("下载重定向须使用 HTTPS。")
        return super().redirect_request(req, fp, code, msg, hdrs, newurl)


def fetch(args):
    manifest = list(read_jsonl(args.manifest))
    keys = set()
    for item in manifest:
        for key in ("doc_id", "file_id"):
            if not re.fullmatch(r"[A-Za-z0-9_-]+", item[key]):
                raise ValueError(f"{key} 只允许字母、数字、横线和下划线。")
        if item["file_id"] in keys:
            raise ValueError(f"重复 file_id：{item['file_id']}")
        keys.add(item["file_id"])
    pdf_dir = args.work / "pdfs"
    pdf_dir.mkdir(parents=True, exist_ok=True)
    opener = build_opener(HTTPSRedirect())
    assets = []
    for item in manifest:
        path = pdf_dir / (item["file_id"] + ".pdf")
        temporary = path.with_suffix(".pdf.part")
        result = {**item, "doi": doi_key(item.get("doi")) or None}
        try:
            if item.get("local_path"):
                local = Path(item["local_path"]).expanduser()
                if not local.is_absolute():
                    local = args.manifest.parent / local
                shutil.copyfile(local, temporary)
            else:
                url = item["pdf_url"]
                if urlsplit(url).scheme != "https":
                    raise ValueError("仅下载用户在清单中确认的 HTTPS PDF。")
                req = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/pdf"})
                with opener.open(req, timeout=45) as response, temporary.open("wb") as stream:
                    result["resolved_url"] = response.geturl()
                    size = 0
                    while chunk := response.read(64 * 1024):
                        size += len(chunk)
                        if size > 50 * 1024 * 1024:
                            raise ValueError("PDF 超过试点的 50 MiB 下载上限。")
                        stream.write(chunk)
            with temporary.open("rb") as stream:
                if not stream.read(1024).lstrip().startswith(b"%PDF-"):
                    raise ValueError("内容不是 PDF，检查是否收到登录页或出版商落地页。")
            digest = sha256(temporary)
            if path.exists() and sha256(path) != digest:
                raise ValueError("同一 file_id 的文件已变化，请分配新的文件版本 ID。")
            temporary.replace(path)
            result.update(status="ok", sha256=digest, path=path.relative_to(args.work).as_posix())
        except (OSError, KeyError, ValueError) as error:
            result.update(status="failed", error=str(error))
        finally:
            temporary.unlink(missing_ok=True)
        assets.append(result)
    write_jsonl(args.work / "assets.jsonl", assets)
    print(f"{sum(row['status'] == 'ok' for row in assets)}/{len(assets)} PDF files staged")


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="command", required=True)
    command = commands.add_parser("search", help="按关键词检索 OpenAlex")
    command.add_argument("--query", action="append", help="可重复传入多个检索式")
    command.add_argument("--since", type=date.fromisoformat, default=date(2015, 1, 1))
    command.add_argument("--until", type=date.fromisoformat, default=date.today())
    command.add_argument("--page-size", type=int, default=25)
    command.add_argument("--pages", type=int, default=1, help="每个检索式的页数")
    command = commands.add_parser("fetch", help="按清单下载 PDF 或收录本地 PDF")
    command.add_argument("--manifest", type=Path, help="覆盖该批次的默认 manifest.jsonl")
    command.set_defaults(handler=fetch)
    commands.choices["search"].set_defaults(handler=search)
    args = cli.parse_args()
    try:
        args.work = legacy_root() / "文献采集"
        if args.command == "fetch" and args.manifest is None:
            args.manifest = args.work / "manifest.jsonl"
        args.handler(args)
    except (OSError, ValueError, KeyError) as error:
        cli.exit(1, f"{args.command}: {error}\n")


if __name__ == "__main__":
    main()
