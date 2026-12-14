"""字段提取：PDF 转页文本、生成 blocks，再从片段提取字段。"""

import argparse
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from 文献采集.collect import legacy_root, read_jsonl, sha256, write_jsonl


NUM = r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)"
VALUE = (
    rf"(?<![\d.,/+−–—^×-])(?P<qualifier>about\s+|approx(?:imately)?\.?\s+|[~≈<>≤≥]\s*)?"
    rf"(?P<low>{NUM})(?:\s*(?:–|—|−|-|to|±)\s*(?P<high>{NUM}))?"
)
OPERATIONS = {
    "calcination", "sintering", "annealing", "heating", "holding", "cooling",
    "mixing", "pressing", "measurement", "sample", "outcome",
}
UNITS = {
    "temperature": r"°\s*C|℃|K",
    "duration": r"hours?|hrs?|h|minutes?|mins?|min|seconds?|secs?|s",
    "pressure": r"MPa|kPa|Pa",
    "frequency": r"MHz|kHz|Hz",
}
NUMBER_RULES = {
    field: re.compile(rf"{VALUE}\s*(?P<unit>{units})(?![\w])")
    for field, units in UNITS.items()
}
ATMOSPHERE = re.compile(
    r"\b(?:in (?:the )?air|under vacuum|in vacuum|under flowing oxygen|"
    r"in flowing oxygen|under argon|in argon)\b", re.I
)
CUES = re.compile(
    r"\b(?:materials and methods|experimental(?: procedure| section)?|"
    r"calcin(?:ed|ated)|sintered|annealed|prepared|pressed|dielectric constant|"
    r"energy storage density|space group)\b", re.I
)
MANUAL_FIELDS = {
    "target_formula", "nominal_formula", "measured_formula", "elements",
    "method", "precursors", "crucible", "atmosphere", "flux", "transport_agent",
    "ramp_rate", "start_temperature", "end_temperature", "morphology", "outcome",
    "outcome_criterion", "phase", "space_group", "lattice_parameters",
    "dielectric_constant", "energy_storage_density", "electric_field",
    "measurement_conditions", "temperature", "duration", "pressure", "frequency",
    "measurement_temperature",
}


def compact(text):
    return re.sub(r"\s+", " ", text).strip()


def parse_pages(asset, pdf_path):
    """读取已登记文件并按物理页序返回保留原文的页记录。"""
    from pypdf import PdfReader

    if sha256(pdf_path) != asset["sha256"]:
        raise ValueError("PDF 与文件登记的 SHA-256 不一致。")
    source = {key: asset[key] for key in ("doc_id", "file_id", "doi", "sha256")}
    with pdf_path.open("rb") as stream:
        for number, page in enumerate(PdfReader(stream).pages, 1):
            raw_text = page.extract_text() or ""
            yield {**source, "page": number, "raw_text": raw_text, "text": compact(raw_text)}


def parse(args):
    pages, hints, errors = [], [], []
    for asset in read_jsonl(args.assets):
        if asset["status"] != "ok":
            continue
        try:
            file_pages = list(parse_pages(asset, args.assets.parent / asset["path"]))
        except Exception as error:
            source = {key: asset[key] for key in ("doc_id", "file_id", "doi", "sha256")}
            errors.append({**source, "error": str(error)})
            continue
        pages.extend(file_pages)
        for page in file_pages:
            text = page["text"]
            matches = list(CUES.finditer(text))
            if matches or not text:
                hints.append({
                    **{key: value for key, value in page.items() if key not in {"text", "raw_text"}},
                    "cues": [text[max(0, m.start()-60):m.end()+115] for m in matches[:12]],
                    "status": "candidate" if text else "no_extractable_text",
                })
    write_jsonl(args.work / "pages.jsonl", pages)
    write_jsonl(args.work / "page_hints.jsonl", hints)
    write_jsonl(args.work / "parse_errors.jsonl", errors)
    print(f"{len(pages)} pages, {len(hints)} page hints, {len(errors)} file errors")


def evidence_for(match, offset):
    return {"quote": match.group(0), "start": offset + match.start(), "end": offset + match.end()}


def candidate_values(text, offset, operation):
    fields = ("temperature", "frequency") if operation == "measurement" else ("temperature", "duration", "pressure")
    if operation in {"sample", "outcome"}:
        return []
    observations = []
    # Normalize only equal-width characters so evidence offsets stay valid.
    searchable = text.translate(str.maketrans({"−": "-", "◦": "°", "∘": "°"}))
    for field in fields:
        for match in NUMBER_RULES[field].finditer(searchable):
            tail = searchable[match.end():]
            head = searchable[:match.start()]
            if re.match(r"\s*(?:/|[–—±-]\s*\d)", tail) or re.search(r"(?:\d\s*[-–—±]|[\d,]\s*[×x]\s*)\s*$", head):
                continue
            evidence = evidence_for(match, offset)
            evidence["quote"] = text[match.start():match.end()]
            observations.append({
                "field": "measurement_temperature" if operation == "measurement" and field == "temperature" else field,
                "raw_value": match["low"], "unit_raw": text[match.start("unit"):match.end("unit")],
                "numeric_tokens": [token for token in (match["low"], match["high"]) if token is not None],
                "qualified_value": bool(match["qualifier"] or match["high"] or re.search(
                    r"\d\s*(?:,\s*|(?:and|or)\s+)$", head
                )),
                "origin": "rule", "evidence": evidence,
            })
    if operation != "measurement":
        for match in ATMOSPHERE.finditer(text):
            observations.append({
                "field": "atmosphere", "raw_value": match.group(0), "unit_raw": None,
                "qualified_value": False, "origin": "rule", "evidence": evidence_for(match, offset),
            })
    return observations


def extract_records(page_rows, blocks):
    """将已归属片段转换为可定位的逐字段观测。"""
    pages = {(row["file_id"], row["page"]): row for row in page_rows}
    records, seen = [], set()
    for block in blocks:
        page = pages[block["file_id"], block["page"]]
        if not all(isinstance(block.get(key), str) and block[key].strip()
                   for key in ("sample_id", "experiment_id", "step_id")):
            raise ValueError("每个片段须提供 sample_id、experiment_id 和 step_id。")
        operation = block["operation"]
        if operation not in OPERATIONS:
            raise ValueError(f"未定义的操作：{operation}")
        quote = compact(block["quote"])
        if not quote or page["text"].count(quote) != 1:
            raise ValueError(f"{block['file_id']} 第{block['page']}页证据必须唯一匹配，请调整片段。")
        offset = page["text"].index(quote)
        identity = (page["file_id"], page["page"], offset, block["sample_id"],
                    block["experiment_id"], block["step_id"], operation)
        if identity in seen:
            raise ValueError(f"重复片段，请合并手工字段后保留一行：{identity}")
        seen.add(identity)
        observations = candidate_values(quote, offset, operation) if block.get("run_rules", True) else []
        for item in block.get("manual_fields", []):
            field, field_quote = item["field"], compact(item["quote"])
            if field not in MANUAL_FIELDS or not field_quote or quote.count(field_quote) != 1:
                raise ValueError(f"手工字段未定义或证据不能唯一定位：{field}")
            start = offset + quote.index(field_quote)
            # An explicit annotation supersedes the rule's candidate for this field within this block.
            observations = [row for row in observations if row["field"] != field or row["origin"] == "manual"]
            observations.append({
                "field": field, "raw_value": item["value"], "unit_raw": item.get("unit"),
                "qualified_value": item.get("qualified_value", False),
                "origin": "manual", "evidence": {"quote": field_quote, "start": start, "end": start + len(field_quote)},
            })
        source = {key: page[key] for key in ("file_id", "doc_id", "doi", "sha256", "page")}
        source.update({key: block[key] for key in ("sample_id", "experiment_id", "step_id", "operation")})
        records.append({**source, "block_quote": quote, "observations": observations})
    return records


def extract(args):
    records = extract_records(read_jsonl(args.work / "pages.jsonl"), read_jsonl(args.blocks))
    write_jsonl(args.work / "extracted.jsonl", records)
    print(f"{len(records)} assigned blocks, {sum(len(row['observations']) for row in records)} observations")


NUMBERED_HEADING = re.compile(r"^\d+(?:\s*\.\s*\d+)*\s*\.?\s+")
METHOD_HEADING = re.compile(
    r"(?:materials? and methods?|methods|experimental(?: section| procedure[s]?|"
    r" methods?| details)?|experimental methods and materials)", re.I
)
PREP_HEADING = re.compile(
    r"(?:(?:materials?|samples?|ceramics?|specimens?|pellets?|film[s]?) "
    r"(?:synthesis|preparation|fabrication)(?: and characterization)?|"
    r"synthesis(?: and characterization)?|preparation of (?:the )?(?:samples|ceramics|specimens))", re.I
)
END_HEADING = re.compile(
    r"(?:results(?: and discussion)?|discussion|conclusions?|references|acknowledg(?:e)?ments?|"
    r"data availability(?: statement)?|supplementary (?:materials?|information)|"
    r"datasets?|(?:structur(?:e|al) |microstructural )?characterization[s]?|"
    r"(?:properties|property|dielectric|electrical|polarization) measurements?|"
    r"(?:calorimetry(?: at .+| under .+)?|computational (?:methods|details)))", re.I
)
ACTION_WORDS = {
    "calcination": r"calcin(?:ed|ated)",
    "sintering": r"sin(?:-\s+)?tered",
    "annealing": r"annealed",
    "heating": r"heated",
    "holding": r"held|maintained|kept",
    "cooling": r"cooled",
    "mixing": r"ball[- ]mixed|ball[- ]milled|milled|mixed",
    "pressing": r"(?:(?:hot|cold)[- ])?pres(?:-\s+)?sed",
    "unsupported": r"dried|burn(?:ing|ed|t) out|pol(?:ed|ing)|coated|debind(?:ed|ing)",
}
ACTION = re.compile(
    r"\b(?:" + "|".join(f"(?P<{op}>{words})" for op, words in ACTION_WORDS.items())
    + r")\b(?!\s+(?:powders?|samples?|pellets?|specimens?|ceramics?|bodies|films?)\b)", re.I
)
# Uppercase initials, formulas and decimal values may follow a sentence break.
SENTENCE_BREAK = re.compile(r";\s*|(?<=[.!?])\s+(?=[A-Z(])")
ROUTE = re.compile(
    r"\bfor\s+(?:the\s+)?(?:(?P<CS>conventional sintering)|(?P<SPS>spark plasma sintering))\b", re.I
)
SAMPLE = re.compile(
    r"(?i:\b(?:sample|specimen|pellet)\s+)[\"']?(?P<label>[A-Z][A-Z0-9-]{0,12}|\d+)[\"']?"
    r"(?=\s+(?:was|were|is|are|had|then)\b)"
)
SERIES = re.compile(
    r"\(([a-z])\s*=\s*(\d+(?:\.\d+)?(?:\s*(?:,\s*(?:and\s+)?|\s+and\s+)\d+(?:\.\d+)?)+)\)",
    re.I
)
PREP_VERB = re.compile(
    r"\b(?:(?:ceramics?|samples?|specimens?|pellets?|films?)\s+)?"
    r"(?:was|were|is|are)\s+(?:prepared|fabricated|synthesized)\b", re.I
)
SOLID_STATE = re.compile(r"\bsolid[- ]state\b", re.I)
SHARED = re.compile(r"\ball (?:the )?samples\b.{0,80}\bsame conditions\b", re.I)
GROUP_LIMIT = re.compile(
    r"\b(?:one|some|each group|only|respectively|different|except|control)\b"
    r"|\b(?:samples?|specimens?|pellets?|ceramics?)\s+(?:with|containing|labelled|labeled|denoted)\b"
    r"|\b[xyz]\s*=", re.I
)
RATE = re.compile(
    r"(?<![\d.])(?P<value>\d+(?:\.\d+)?)\s*(?P<unit>(?:[°◦∘]\s*C|℃|K)\s*/\s*(?:min|h|s))\b"
)
COMPOUND_RATE = re.compile(r"(?:\b(?:from|between)\s+[+-]?\d|\b\d+(?:\.\d+)?\s+to\s+\d)")
MEASUREMENT_CONTEXT = re.compile(
    r"\b(?:for (?:the )?(?:calculations?|simulations?|measurements?)|"
    r"(?:the|our) (?:calculations?|simulations?|experiments? data)|"
    r"we (?:simulated|calculated)|under (?:different|various) electric fields)\b", re.I
)


@dataclass(frozen=True)
class Evidence:
    file_id: str
    page: int
    start: int
    quote: str

    def as_dict(self):
        return {
            "file_id": self.file_id, "page": self.page,
            "start": self.start, "end": self.start + len(self.quote), "quote": self.quote,
        }


@dataclass(frozen=True)
class Section:
    source: Evidence
    heading: Evidence
    is_preparation: bool


@dataclass(frozen=True)
class Cohort:
    labels: tuple[str, ...]
    evidence: Evidence
    scope: Evidence | None = None


@dataclass(frozen=True)
class Step:
    source: Evidence
    section: Section
    operation: str
    context: str
    context_start: int
    assignment: Cohort | None


def sections_from(pages):
    """Use line breaks for headings and offsets in the compact text for evidence."""
    sections = []
    heading = None
    is_preparation = False
    for page in pages:
        position = 0
        run_start = None
        evidence = Evidence(page["file_id"], page["page"], 0, page["text"])

        def finish(end):
            if run_start is not None and end > run_start and heading is not None:
                quote = evidence.quote[run_start:end].strip()
                if quote:
                    sections.append(Section(Evidence(evidence.file_id, evidence.page, run_start, quote),
                                            heading, is_preparation))

        for raw_line in page.get("raw_text", "").splitlines():
            line = compact(raw_line)
            if not line:
                continue
            start = page["text"].find(line, position)
            if start < 0:
                continue
            position = start + len(line)
            title = NUMBERED_HEADING.sub("", line).strip(".: ")
            starts_prep = PREP_HEADING.fullmatch(title) is not None
            starts_method = METHOD_HEADING.fullmatch(title) is not None
            if title == line.strip(".: ") and line[0].islower():
                # Standalone lowercase method labels often come from table cells.
                starts_prep = starts_method = False
            if starts_prep or starts_method or END_HEADING.fullmatch(title):
                finish(start)
                run_start = None
                heading = Evidence(page["file_id"], page["page"], start, line) if starts_prep or starts_method else None
                is_preparation = starts_prep
            elif heading is not None and run_start is None:
                run_start = start
        finish(len(page["text"]))
    return sections


def find_cohort(pages, sections):
    definitions = defaultdict(list)
    shared = next((section for section in sections if section.is_preparation
                   and SHARED.search(section.source.quote) and SOLID_STATE.search(section.source.quote)), None)
    for page in pages:
        for match in SERIES.finditer(page["text"]):
            candidates = [section for section in sections if section.is_preparation
                          and section.source.page == page["page"]
                          and section.source.start <= match.start() < section.source.start + len(section.source.quote)]
            following = page["text"][match.end():match.end() + 185]
            preparation = PREP_VERB.search(following)
            if preparation is None:
                continue
            if candidates and not re.search(r"[.;]", following[:preparation.start()]):
                scope = candidates[0].heading
                binding = scope
            elif shared and re.match(
                r"\s+as examples\.\s+The ceramic samples (?:are|were) fabricated by"
                r" the conventional solid[- ]state reaction method\b", following, re.I
            ):
                scope = shared.heading
                same_conditions = SHARED.search(shared.source.quote)
                assert same_conditions is not None
                binding = Evidence(shared.source.file_id, shared.source.page,
                                   shared.source.start + same_conditions.start(), same_conditions.group())
            else:
                continue
            labels = tuple(f"{match[1].lower()}{value}" for value in re.findall(r"\d+(?:\.\d+)?", match[2]))
            if len(set(labels)) != len(labels):
                continue
            definition_end = match.end() + preparation.end()
            source = Evidence(page["file_id"], page["page"], match.start(), page["text"][match.start():definition_end])
            definitions[(scope.page, scope.start)].append(Cohort(labels, source, binding))
    return {
        key: groups[0] for key, groups in definitions.items()
        if len({group.labels for group in groups}) == 1
    }


def split_sentences(text):
    start = 0
    for match in SENTENCE_BREAK.finditer(text):
        yield start, text[start:match.start()]
        start = match.end()
    if start < len(text):
        yield start, text[start:]


def steps_in(section, route, cohort):
    source = section.source
    for start, sentence in split_sentences(source.quote):
        offset = source.start + start
        routes = iter(ROUTE.finditer(sentence))
        marker = next(routes, None)
        labels = list(SAMPLE.finditer(sentence))
        explicit = None
        if len(labels) == 1:
            label = labels[0]
            explicit = Cohort((label["label"],), Evidence(source.file_id, source.page,
                                                         offset + label.start(), label.group()))
        actions = list(ACTION.finditer(sentence))
        for index, match in enumerate(actions):
            while marker is not None and marker.start() < match.start():
                route = Cohort((str(marker.lastgroup),), Evidence(source.file_id, source.page,
                                                                  offset + marker.start(), marker.group()))
                marker = next(routes, None)
            end = actions[index + 1].start() if index + 1 < len(actions) else len(sentence)
            if marker is not None:
                end = min(end, marker.start())
            quote = re.sub(r"(?:[\s,]+(?:(?:and|then|followed by|and then)\b))*[\s,]+$", "",
                           sentence[match.start():end]).strip()
            # A new label or branch within the sentence needs its own assignment.
            assignment = explicit or route or cohort
            if len(labels) > 1 or (explicit and labels[0].start() > match.start()):
                assignment = None
            context = sentence
            yield Step(Evidence(source.file_id, source.page, offset + match.start(), quote),
                       section, str(match.lastgroup), context, offset, assignment), route
        # A route may be announced in its own sentence with no process verb.
        while marker is not None:
            route = Cohort((str(marker.lastgroup),), Evidence(source.file_id, source.page,
                                                              offset + marker.start(), marker.group()))
            marker = next(routes, None)
            yield None, route


def review_reason(step, observations, rates):
    if step.operation == "unsupported":
        return "operation_not_supported"
    if MEASUREMENT_CONTEXT.search(step.context):
        return "possible_measurement_or_simulation"
    if step.assignment is None:
        return "sample_or_batch_unresolved"
    if len(step.assignment.labels) > 1 and GROUP_LIMIT.search(step.context):
        return "shared_step_scope_unclear"
    if any(item["qualified_value"] for item in observations):
        return "qualified_value"
    if any(count > 1 for count in Counter(item["field"] for item in observations).values()):
        return "multiple_values_for_one_field"
    if COMPOUND_RATE.search(step.source.quote) or len(rates) > 1:
        return "temperature_path_unclear"
    if rates and any(item["field"] == "duration" and item["evidence"]["start"] >= rates[0].end()
                     for item in observations):
        return "duration_after_ramp_rate"
    return None


def process_document(pages):
    auto, review, bindings = [], [], []
    original = {page["page"]: page["text"] for page in pages}
    sections = sections_from(pages)
    cohorts = find_cohort(pages, sections)
    counters = Counter()
    route = None
    last_heading = None
    for section in sections:
        if section.heading != last_heading:
            route = None
            last_heading = section.heading
        cohort = cohorts.get((section.heading.page, section.heading.start))
        for step, route in steps_in(section, route, cohort):
            if step is None:
                continue
            quote = step.source.quote
            observations = candidate_values(quote, 0, step.operation)
            rates = list(RATE.finditer(quote))
            if not observations and not rates:
                continue
            evidence = {
                "step_evidence": step.source.as_dict(),
                "section_heading": step.section.heading.as_dict(),
                "sample_evidence": step.assignment.evidence.as_dict() if step.assignment else None,
            }
            reason = review_reason(step, observations, rates)
            page_text = original[step.source.page]
            if page_text[step.source.start:step.source.start + len(quote)] != quote:
                reason = "step_evidence_does_not_match"
            block_quote = step.source
            manual_fields = [{"field": "ramp_rate", "value": rate["value"], "unit": rate["unit"],
                              "quote": rate.group()} for rate in rates]
            use_rules = True
            if reason is None and page_text.count(quote) != 1:
                # Some PDFs expose two versions of the same paragraph. Widen the
                # evidence, but keep only fields found inside the original clause.
                wider = step.context.strip()
                fields = manual_fields + [
                    {"field": item["field"], "value": item["raw_value"], "unit": item["unit_raw"],
                     "quote": item["evidence"]["quote"]} for item in observations
                ]
                if page_text.count(wider) == 1 and all(wider.count(item["quote"]) == 1 for item in fields):
                    block_quote = Evidence(step.source.file_id, step.source.page,
                                           step.context_start + step.context.index(wider), wider)
                    manual_fields = fields
                    use_rules = False
                else:
                    reason = "quote_not_unique"
            if reason:
                review.append({**evidence, "reason": reason, "operation": step.operation,
                               "sample_candidates": list(step.assignment.labels) if step.assignment else [],
                               "context": step.context})
                continue
            assert step.assignment is not None
            for label in step.assignment.labels:
                counters[label, step.operation] += 1
                block = {
                    "file_id": step.source.file_id, "page": step.source.page, "sample_id": label,
                    "experiment_id": f"{label}-01", "step_id": f"{step.operation}-{counters[label, step.operation]:02d}",
                    "operation": step.operation, "quote": block_quote.quote,
                }
                if manual_fields:
                    block["manual_fields"] = manual_fields
                if not use_rules:
                    block["run_rules"] = False
                auto.append(block)
                if step.assignment.scope:
                    evidence["shared_scope"] = step.assignment.scope.as_dict()
                bindings.append({
                    **evidence, "block_evidence": block_quote.as_dict(),
                    "file_id": block["file_id"], "sample_id": label,
                    "experiment_id": block["experiment_id"], "step_id": block["step_id"],
                })
    if not auto and not review:
        review.append({"file_id": pages[0]["file_id"],
                       "reason": "no_quantified_steps_found" if sections else "methods_section_not_found"})
    return auto, review, bindings


def propose_blocks(args):
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in read_jsonl(args.work / "pages.jsonl"):
        grouped[row["file_id"]].append(row)
    if not grouped:
        raise ValueError("pages.jsonl 没有可处理的页面。请先运行 parse。")
    if args.file_id and (missing := set(args.file_id).difference(grouped)):
        raise ValueError(f"pages.jsonl 找不到这些 file_id：{', '.join(sorted(missing))}")
    records, review, bindings = [], [], []
    requested = dict.fromkeys(args.file_id or grouped)
    for file_id in requested:
        pages = sorted(grouped[file_id], key=lambda page: page["page"])
        file_records, file_review, file_bindings = process_document(pages)
        records.extend(file_records)
        review.extend(file_review)
        bindings.extend(file_bindings)
        print(f"{file_id}: {len(file_records)} blocks, {len(file_review)} review items")
    write_jsonl(args.work / "blocks.auto.jsonl", records)
    write_jsonl(args.work / "blocks.review.jsonl", review)
    write_jsonl(args.work / "blocks.auto.evidence.jsonl", bindings)
    print(f"{len(records)} blocks from {len(requested)} PDFs, {len(review)} review items")


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="command", required=True)
    command = commands.add_parser("parse", help="读取文献采集产出的 PDF")
    command.add_argument("--assets", type=Path, help="覆盖该批次的默认下载记录")
    command.set_defaults(handler=parse)
    command = commands.add_parser("blocks", help="从页文本自动生成 blocks 和复核清单")
    command.add_argument("--file-id", action="append", help="可重复传入，以限定 PDF 范围")
    command.set_defaults(handler=propose_blocks)
    command = commands.add_parser("extract", help="从选定的 blocks 中提取字段")
    command.add_argument("--blocks", type=Path, help="覆盖默认的 blocks.auto.jsonl")
    command.set_defaults(handler=extract)
    args = cli.parse_args()
    try:
        root = legacy_root()
        args.work = root / "字段提取"
        if args.command == "parse" and args.assets is None:
            args.assets = root / "文献采集" / "assets.jsonl"
        if args.command == "extract" and args.blocks is None:
            args.blocks = args.work / "blocks.auto.jsonl"
        args.handler(args)
    except (OSError, ValueError, KeyError) as error:
        cli.exit(1, f"{args.command}: {error}\n")


if __name__ == "__main__":
    main()
