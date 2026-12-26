"""Classify posts: region bucket, sector, status, confidence, overrides."""
from __future__ import annotations

import argparse
import re
from pathlib import Path

from util import (canonical_group, is_cjk, load_json, norm_group,
                  norm_victim, now_utc, parse_dt, read_jsonl, write_jsonl)

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent

DEADLINE_RE = re.compile(
    r"(?:Deadline|Full data leak)\s*:\s*(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})",
    re.I)
ANON_RE = re.compile(r"initially listed anonymously as\s*[\"“]?(Company\s*#\d+)", re.I)
PII_RE = re.compile(
    r"(national id|identity (?:number|card)|passport|social security|"
    r"date of birth|phone number|home address|身份证|护照)", re.I)


def _cfg(name: str):
    return load_json(SKILL / "config" / name, {}) or {}


def extract_deadline(desc: str) -> str | None:
    m = DEADLINE_RE.search(desc or "")
    if not m:
        return None
    return f"{m.group(1)}T{m.group(2)}:00Z"


def sector_of(raw: str, sectors: dict) -> str:
    s = (raw or "").lower()
    if not s:
        return "other"
    for bucket in sectors.get("order", []):
        if bucket == "other":
            continue
        for kw in sectors.get("keywords", {}).get(bucket, []):
            if kw in s:
                return bucket
    return "other"


def region_of_detail(rec: dict, regions: dict,
                     overrides: list) -> tuple[str, dict | None, str]:
    """Return (bucket, override, source).

    `source` records *why* a record landed in a bucket. The review stage uses
    it to flag keyword-only matches, which are the main source of false
    positives (a US firm with a Shanghai plant is not a CN victim).
    """
    # Only the header of a post is reliable: long descriptions mention many
    # countries as markets/customers, which produces false positives.
    head = (rec.get("description") or "")[:400]
    text = " ".join([rec.get("victim", ""), rec.get("domain", ""),
                     head]).lower()
    for ov in overrides:
        if (ov.get("match") or "").lower() in text:
            return ov.get("set_region", "unknown").upper(), ov, "override"
    country = (rec.get("country") or "").upper()
    if country in regions.get("buckets", []):
        return country, None, "country"
    domain = (rec.get("domain") or "").lower()
    for tld, cc in regions.get("tlds", []):
        if domain.endswith(tld):
            return cc, None, "tld"
    # region-specific words first: a HK entity may also mention regional keywords
    region_words = [
        ("hong kong", "HK"), ("香港", "HK"),
        ("macau", "MO"), ("macao", "MO"), ("澳门", "MO"),
        ("taiwan", "TW"), ("台湾", "TW"),
    ]
    for kw, cc in region_words:
        if kw in text:
            return cc, None, "keyword"
    for kw in regions.get("keywords", []):
        if kw.lower() in text:
            return "CN", None, "keyword"
    return "unknown", None, "none"


def region_of(rec: dict, regions: dict, overrides: list) -> tuple[str, dict | None]:
    bucket, ov, _ = region_of_detail(rec, regions, overrides)
    return bucket, ov


def status_of(rec: dict, deadline: str | None) -> str:
    desc = (rec.get("description") or "").lower()
    if "no data breaches" in desc:
        return "unverified"
    if deadline:
        dt = parse_dt(deadline)
        return "expired" if dt and now_utc() > dt else "pending"
    if any(k in desc for k in ("not paid", "exposed", "published",
                               "leak complete", "publication in progress")):
        return "published"
    if rec.get("detail_url") or ".onion" in (rec.get("claim_url") or ""):
        return "listed"
    if rec.get("source") in ("ransomlook", "ransomfeed"):
        # scraped from a leak-site tracker: it is on a leak site by definition
        return "listed"
    return "unverified"


def confidence_of(rec: dict) -> int:
    desc = rec.get("description") or ""
    if "no data breaches" in desc.lower():
        return 0
    has_domain = bool(rec.get("domain"))
    has_shot = bool(rec.get("screenshot_url"))
    if len(desc) > 400:
        return 3
    if has_domain and has_shot:
        return 3
    if has_domain or has_shot or len(desc) > 80:
        return 2
    return 1


def run(workdir: Path, start, end) -> list[dict]:
    regions = _cfg("regions.json")
    sectors = _cfg("sectors.json")
    overrides = load_json(SKILL / "config" / "overrides.json", []) or []
    posts = read_jsonl(workdir / "cache" / "normalized" / "posts.jsonl")

    out, excluded = [], []
    for rec in posts:
        dt = parse_dt(rec.get("discovered_at"))
        if not dt or dt < start or dt > end:
            continue
        region, ov, region_source = region_of_detail(rec, regions, overrides)
        if ov and ov.get("action") == "exclude":
            rec["region_bucket"] = region
            rec["region_source"] = region_source
            rec["exclude_reason"] = ov.get("reason", "")
            excluded.append(rec)
            continue
        desc = rec.get("description") or ""
        deadline = extract_deadline(desc)
        aliases = []
        m = ANON_RE.search(desc)
        if m:
            aliases.append(m.group(1))
        # source sector labels are noisy ("Agriculture and Food Production"
        # for an architecture firm); fall back to the description when the
        # raw label lands in "other"
        sector = sector_of(rec.get("sector_raw") or desc, sectors)
        if sector == "other" and rec.get("sector_raw"):
            sector = sector_of(desc, sectors)
        rec.update({
            "group": canonical_group(rec.get("group") or "Unknown"),
            "group_norm": norm_group(rec.get("group")),
            "victim_norm": norm_victim(rec.get("victim")),
            "aliases": aliases,
            "region_bucket": region,
            "region_source": region_source,
            "sector_norm": sector,
            "deadline": deadline,
            "status": status_of(rec, deadline),
            "confidence": confidence_of(rec),
            "onion_url": rec.get("claim_url") if ".onion" in (rec.get("claim_url") or "") else "",
            "flags": [],
        })
        if PII_RE.search(desc):
            rec["flags"].append("has_pii_claim")
        if deadline and rec["status"] == "expired":
            rec["flags"].append("deadline_passed")
        if is_cjk(desc):
            rec["flags"].append("cjk_description")
        out.append(rec)

    write_jsonl(workdir / "cache" / "classified" / "victims.jsonl", out)
    write_jsonl(workdir / "cache" / "classified" / "excluded.jsonl", excluded)
    print(f"  classified={len(out)} excluded={len(excluded)}", flush=True)
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workdir", default=str(SKILL))
    ap.add_argument("--start", required=True)
    ap.add_argument("--end", required=True)
    args = ap.parse_args()
    run(Path(args.workdir), parse_dt(args.start + "T00:00:00Z"),
        parse_dt(args.end + "T23:59:59Z"))


if __name__ == "__main__":
    main()
