"""Human-review stage: flag risky rows, apply reviewed decisions.

Automated region classification is deliberately generous (country -> TLD ->
keyword), which is right for recall but wrong for precision: a US firm with a
Shanghai plant, or a Vietnamese venue described in Chinese, enters the CN
bucket. This stage does two things:

1. Writes a review queue (``data/review_queue.csv`` / ``.json``) with one row
   per risky item and the reason it needs a human look.
2. Applies ``config/review.json`` decisions before dedupe/render. Each decision
   must carry a reason and a date; that log is embedded in the HTML report.

Decisions are matched case-insensitively against the victim name (and group,
if given). The longest matching rule wins, so "Sample Star Industry" can be
excluded without touching other "Sample Star" entities.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import re
from collections import Counter
from pathlib import Path

from util import (load_json, norm_victim, now_utc, read_jsonl, write_json,
                  write_jsonl)

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent

BUCKETS = ("CN", "HK", "MO", "TW")

FLAG_LABELS = {
    "country_conflict": "来源国家与归入地区不一致",
    "keyword_only": "仅靠描述关键词归入地区",
    "anonymized_name": "主体名被匿名化/打码",
    "no_description": "无描述，无法核对",
    "low_confidence": "数据可信度低",
    "single_source": "仅单一来源",
    "title_noise": "标题含 leaks/breach 等噪声词",
    "unverified_status": "状态为待核实",
    "regional_keyword": "正文提到中国城市/地区",
    "high_value_pii": "声称含个人敏感信息",
}

FLAG_WEIGHT = {
    "country_conflict": 3,
    "keyword_only": 3,
    "anonymized_name": 2,
    "no_description": 2,
    "low_confidence": 2,
    "single_source": 1,
    "title_noise": 1,
    "unverified_status": 1,
    "regional_keyword": 2,
    "high_value_pii": 1,
}

REGIONAL_WORDS = (
    "china", "chinese", "hong kong", "macau", "macao", "taiwan",
    "beijing", "shanghai", "shenzhen", "guangzhou", "suzhou", "hangzhou",
    "jiangsu", "zhejiang", "guangdong", "成都", "武汉", "南京", "天津", "苏州",
    "上海", "北京", "深圳", "广州", "杭州", "中国", "香港", "澳门", "台湾",
)


def _flags_for(rec: dict) -> list[str]:
    flags = []
    country = (rec.get("country") or "").upper()
    region = rec.get("region_bucket") or ""
    desc = (rec.get("description") or "")
    victim = rec.get("victim") or ""
    low = (victim + " " + desc).lower()

    if region in BUCKETS and country and country not in BUCKETS:
        flags.append("country_conflict")
    if rec.get("region_source") == "keyword":
        flags.append("keyword_only")
    if "***" in victim or re.match(r"^company\s*#\d+$", victim.strip(), re.I):
        flags.append("anonymized_name")
    if len(desc.strip()) < 40:
        flags.append("no_description")
    if rec.get("confidence", 0) <= 1:
        flags.append("low_confidence")
    if len(rec.get("sources") or [rec.get("source")]) < 2:
        flags.append("single_source")
    if re.search(r"(leaks?|data breach|breach)\s*$", victim, re.I):
        flags.append("title_noise")
    if rec.get("status") == "unverified":
        flags.append("unverified_status")
    # only meaningful when the source gave no country: otherwise every CN
    # record is flagged just for naming its own country
    if not country and any(w in low for w in REGIONAL_WORDS):
        flags.append("regional_keyword")
    if "has_pii_claim" in (rec.get("flags") or []):
        flags.append("high_value_pii")
    return flags


def _suggest(rec: dict, flags: list[str]) -> str:
    if "country_conflict" in flags:
        return "核对主体注册地，疑似境外企业"
    if "anonymized_name" in flags:
        return "尝试用域名/描述定位主体"
    if "keyword_only" in flags:
        return "核对描述中的中国城市是否为总部/主体所在地"
    if "no_description" in flags:
        return "回到来源页确认是否有数据主张"
    return "人工抽查"


def _row_id(rec: dict) -> str:
    if rec.get("id"):
        return rec["id"]
    raw = f"{rec.get('group_norm','')}|{rec.get('victim_norm','')}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def build_queue(rows: list[dict], min_score: int = 2,
                buckets=BUCKETS) -> list[dict]:
    """One queue row per entity, not per source post.

    The queue is built before reconcile, so the same victim can appear twice
    (one post per tracker). Aggregate first, then compute flags on the
    aggregate — otherwise "single_source" survives even when two sources were
    merged.
    """
    buckets = tuple(buckets or BUCKETS)
    agg: dict[tuple, dict] = {}
    for rec in rows:
        # only rows that would enter the report need a human look; rows
        # outside the selected region scope are out of scope by definition
        if rec.get("region_bucket") not in buckets:
            continue
        key = (rec.get("group_norm", ""), rec.get("victim_norm", ""))
        src = set(rec.get("sources") or [rec.get("source", "")])
        prev = agg.get(key)
        if prev:
            prev["sources"] |= src
            prev["confidence"] = max(prev["confidence"], rec.get("confidence", 0))
            if len(rec.get("description") or "") > len(prev.get("description") or ""):
                prev["description"] = rec.get("description") or ""
            if rec.get("region_source") in ("review", "country"):
                prev["region_source"] = rec["region_source"]
            if rec.get("country"):
                prev["country"] = rec["country"]
            continue
        agg[key] = {
            "id": _row_id(rec),
            "group": rec.get("group", ""),
            "victim": rec.get("victim", ""),
            "region": rec.get("region_bucket", ""),
            "region_source": rec.get("region_source", ""),
            "country": rec.get("country", ""),
            "sector": rec.get("sector_norm", ""),
            "status": rec.get("status", ""),
            "confidence": rec.get("confidence", 0),
            "sources": src,
            "discovered_at": rec.get("discovered_at", ""),
            "description": rec.get("description") or "",
            "flags": list(rec.get("flags") or []),
        }

    queue = []
    for row in agg.values():
        flags = _flags_for(row)
        score = sum(FLAG_WEIGHT.get(f, 0) for f in flags)
        if score < min_score:
            continue
        queue.append({
            **{k: v for k, v in row.items() if k not in ("flags", "description")},
            "score": score,
            "sources": ",".join(sorted(row["sources"])),
            "flags": ",".join(flags),
            "flag_text": "；".join(FLAG_LABELS.get(f, f) for f in flags),
            "suggested": _suggest(row, flags),
        })
    queue.sort(key=lambda r: (-r["score"], r["victim"]))
    return queue


def _norm(value) -> str:
    return norm_victim(str(value or ""))


def _match(rec: dict, decision: dict) -> bool:
    needle = _norm(decision.get("match", ""))
    if not needle:
        return False
    if needle not in _norm(rec.get("victim", "")):
        return False
    group = decision.get("group")
    if group and _norm(group) != _norm(rec.get("group", "")):
        return False
    return True


def apply_decisions(rows: list[dict], decisions: list[dict]) -> tuple[list[dict], list[dict]]:
    """Apply decisions; returns (rows, applied log).

    Longest match wins: sort rules by match length, first hit per row is used.
    """
    rules = sorted([d for d in decisions if d.get("match")],
                   key=lambda d: -len(str(d.get("match"))))
    out, applied = [], []
    for rec in rows:
        decision = next((d for d in rules if _match(rec, d)), None)
        if not decision:
            out.append(rec)
            continue
        action = (decision.get("action") or "keep").lower()
        new_region = (decision.get("set_region") or "").upper() or None
        entry = {
            "victim": rec.get("victim", ""),
            "group": rec.get("group", ""),
            "action": action,
            "match": decision.get("match", ""),
            "set_region": new_region or rec.get("region_bucket", ""),
            "reason": decision.get("reason", ""),
            "reviewed_at": decision.get("reviewed_at", ""),
            "reviewer": decision.get("reviewer", ""),
        }
        if action == "exclude":
            rec = dict(rec)
            rec["review_action"] = "exclude"
            rec["exclude_reason"] = decision.get("reason", "")
            entry["result"] = "excluded"
            applied.append(entry)
            continue
        if new_region:
            rec = dict(rec)
            rec["region_bucket"] = new_region
            rec["region_source"] = "review"
            rec["review_action"] = "region"
            entry["result"] = f"region={new_region}"
            applied.append(entry)
        # action == keep / region: record the review but keep the row
        if action == "keep":
            rec = dict(rec)
            rec["review_action"] = "keep"
            entry["result"] = "kept"
            applied.append(entry)
        out.append(rec)
    return out, applied


def _collapse_applied(applied: list[dict]) -> list[dict]:
    """One log row per decision, not per matching post.

    The same victim arrives from both trackers, so a single decision would
    otherwise appear two or three times in the report.
    """
    groups: dict[tuple, dict] = {}
    for entry in applied:
        key = (entry.get("match", ""), entry.get("action", ""),
               entry.get("set_region", ""))
        item = groups.get(key)
        if item:
            item["affected"] += 1
            continue
        groups[key] = {**entry, "affected": 1}
    return list(groups.values())


def run(workdir: Path, decisions_path: Path | None = None,
        regions=None) -> dict:
    rows = read_jsonl(workdir / "cache" / "classified" / "victims.jsonl")
    cfg = load_json(decisions_path or (SKILL / "config" / "review.json"), {}) or {}
    decisions = cfg.get("decisions", []) if isinstance(cfg, dict) else list(cfg or [])
    reviewed, applied = apply_decisions(rows, decisions)
    applied = _collapse_applied(applied)
    # queue only what still needs a human look, after reviewed rules are applied
    queue = build_queue(reviewed, buckets=tuple(regions) if regions else BUCKETS)

    write_jsonl(workdir / "cache" / "reviewed" / "victims.jsonl", reviewed)
    write_json(workdir / "data" / "review_queue.json",
               {"generated_at": now_utc().strftime("%Y-%m-%dT%H:%M:%SZ"),
                "count": len(queue), "items": queue})
    _write_csv(workdir / "data" / "review_queue.csv", queue)

    flag_counts = Counter(f for row in queue for f in row["flags"].split(",") if f)
    stats = {
        "queue": len(queue),
        "decisions": len(decisions),
        "applied": applied,
        "excluded": sum(1 for a in applied if a["action"] == "exclude"),
        "included": sum(1 for a in applied
                        if a["action"] == "include" and a.get("set_region")),
        "region_fixed": sum(1 for a in applied
                            if a["action"] == "region" and a.get("set_region")),
        "flag_counts": dict(flag_counts),
        "decisions_file": str(decisions_path or (SKILL / "config" / "review.json")),
    }
    write_json(workdir / "data" / "review.json", stats)
    print(f"  review queue={len(queue)} decisions={len(decisions)} "
          f"excluded={stats['excluded']} region_fixed={stats['region_fixed']}",
          flush=True)
    return stats


def _write_csv(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = ["score", "group", "victim", "region", "region_source", "country",
              "sector", "status", "confidence", "sources", "discovered_at",
              "flags", "flag_text", "suggested", "id"]
    # utf-8-sig keeps Excel from mangling Chinese headers
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workdir", default=str(SKILL))
    ap.add_argument("--decisions", default="")
    args = ap.parse_args()
    run(Path(args.workdir), Path(args.decisions) if args.decisions else None)


if __name__ == "__main__":
    main()
