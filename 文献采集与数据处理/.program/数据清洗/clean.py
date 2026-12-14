"""数据清洗：单位换算、重复与冲突检查、输出复核清单。"""

import argparse
import hashlib
import json
import re
import sys
from collections import defaultdict
from decimal import Decimal
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from 字段提取.extract import NUM, compact
from 文献采集.collect import legacy_root, read_jsonl, write_jsonl


def normalize(item):
    value = item["raw_value"]
    unit = compact(item["unit_raw"] or "").replace(" ", "").replace("◦", "°").replace("∘", "°")
    field = item["field"]
    if item["qualified_value"]:
        return None, None, "qualified_value_review"
    if field not in {"temperature", "measurement_temperature", "start_temperature", "end_temperature",
                     "duration", "pressure", "frequency", "critical_temperature"}:
        return value, item["unit_raw"], None
    if not re.fullmatch(NUM, str(value)):
        return None, None, "non_scalar_value_review"
    amount = Decimal(str(value))
    if field.endswith("temperature"):
        if unit not in {"°C", "℃", "K"}:
            return None, None, "unknown_temperature_unit"
        amount += Decimal("273.15") if unit != "K" else Decimal(0)
        standard_unit = "K"
    elif field == "duration":
        if unit not in {"h", "hr", "hrs", "hour", "hours", "min", "mins", "minute", "minutes",
                        "s", "sec", "secs", "second", "seconds"}:
            return None, None, "unknown_duration_unit"
        amount *= 3600 if unit.startswith("h") else 60 if unit.startswith("m") else 1
        standard_unit = "s"
    else:
        factors = {"MPa": 1_000_000, "kPa": 1000, "Pa": 1} if field == "pressure" else {
            "MHz": 1_000_000, "kHz": 1000, "Hz": 1,
        }
        if unit not in factors:
            return None, None, "unknown_unit"
        amount *= factors[unit]
        standard_unit = "Pa" if field == "pressure" else "Hz"
    issue = "negative_value_review" if amount < 0 else None
    # Store decimal values as strings to avoid floating-point rounding.
    return format(amount, "f"), standard_unit, issue


def clean_records(blocks):
    """规范化观测并返回原值、证据和待核查问题。"""
    records, issues, groups = [], [], defaultdict(list)
    seen = set()
    for block in blocks:
        source = {key: value for key, value in block.items() if key not in {"observations", "block_quote"}}
        if not block["observations"]:
            issues.append({**source, "issue": "no_pattern_or_manual_value", "quote": block["block_quote"]})
        for item in block["observations"]:
            evidence = item["evidence"]
            group = tuple(source[key] for key in ("doc_id", "sample_id", "experiment_id", "step_id", "operation")) + (item["field"],)
            group += (json.dumps(item["conditions"], ensure_ascii=False, sort_keys=True),) if item.get("conditions") else ()
            key = group + (source["file_id"], source["page"], evidence.get("start"), evidence.get("end"),
                           json.dumps(item["raw_value"], ensure_ascii=False, sort_keys=True), item["unit_raw"])
            if evidence.get("locator"):
                key += (evidence["locator"],)
            if item.get("other_evidence"):
                key += (json.dumps(item["other_evidence"], ensure_ascii=False, sort_keys=True),)
            if key in seen:
                continue
            seen.add(key)
            value, unit, issue = normalize(item)
            observation_id = hashlib.sha256(json.dumps(key, ensure_ascii=False).encode()).hexdigest()[:24]
            row = {**source, **item, "observation_id": observation_id,
                   "value_standard": value, "unit_standard": unit,
                   "review_status": source.get("review_status", "pending"), "issues": [issue] if issue else []}
            groups[group].append(row)
            records.append(row)
    for group_rows in groups.values():
        values = set()
        for row in group_rows:
            value = row["value_standard"]
            if value is None:
                continue
            if row["unit_standard"] in {"K", "s", "Pa", "Hz"} and re.fullmatch(NUM, str(value)):
                value = str(Decimal(value).normalize())
            values.add((json.dumps(value, ensure_ascii=False, sort_keys=True), row["unit_standard"]))
        if len(values) > 1:
            for row in group_rows:
                row["issues"].append("multiple_values_for_same_field_and_step")
    for row in records:
        if row["issues"]:
            issues.append(row)
    return records, issues


def clean(args):
    records, issues = clean_records(read_jsonl(args.input))
    write_jsonl(args.work / "cleaned_candidates.jsonl", records)
    write_jsonl(args.work / "review_queue.jsonl", issues)
    print(f"{len(records)} cleaned candidates, {len(issues)} flagged items")


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--input", type=Path, help="覆盖该批次的默认 extracted.jsonl")
    args = cli.parse_args()
    try:
        root = legacy_root()
        args.work = root / "数据清洗"
        if args.input is None:
            args.input = root / "字段提取" / "extracted.jsonl"
        clean(args)
    except (OSError, ValueError, KeyError) as error:
        cli.exit(1, f"clean: {error}\n")


if __name__ == "__main__":
    main()
