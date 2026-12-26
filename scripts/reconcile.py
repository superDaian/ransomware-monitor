"""Deduplicate across sources, merge anonymous->named, compute delta.

Dedupe runs in four passes, each with a recorded reason so the report can
show *why* two posts became one row:

1. exact      — same normalised group + victim name
2. fuzzy      — same group, victim names >= 0.90 similar (0.97 for short
                names), bounded by a 45-day window
3. domain     — same group, same non-trivial domain, same region, within window
4. anonymous  — "Company #164" merged into the named entity

Every merge is appended to ``data/dedupe.json`` for audit.
"""
from __future__ import annotations

import argparse
import hashlib
import re
from datetime import timedelta
from pathlib import Path

from util import (load_json, norm_group, norm_victim, now_utc, parse_dt,
                  read_jsonl, victim_similarity, write_json)

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent

REGION_ORDER = {"CN": 0, "HK": 1, "MO": 2, "TW": 3, "unknown": 9}
ANON_RE = re.compile(r"^company\s*#\d+$", re.I)
IN_SCOPE = ("CN", "HK", "MO", "TW")

FUZZY_THRESHOLD = 0.90
SHORT_NAME_THRESHOLD = 0.97
FUZZY_WINDOW_DAYS = 45
DOMAIN_WINDOW_DAYS = 45

FILL_FIELDS = ("domain", "detail_url", "screenshot_url", "onion_url",
               "deadline", "published_at", "data_size", "sector_raw")


def _id(rec: dict) -> str:
    raw = f"{rec.get('group_norm','')}|{rec.get('victim_norm','')}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _score(rec: dict) -> int:
    score = rec.get("confidence", 0) * 2
    score += sum(1 for f in FILL_FIELDS if rec.get(f))
    score += 2 if rec.get("description") else 0
    return score


def _dt(rec: dict):
    return parse_dt(rec.get("discovered_at"))


def merge(a: dict, b: dict) -> dict:
    base, other = (a, b) if _score(a) >= _score(b) else (b, a)
    out = dict(base)
    d1, d2 = _dt(a), _dt(b)
    if d1 and d2:
        out["discovered_at"] = min(d1, d2).strftime("%Y-%m-%dT%H:%M:%SZ")
    for f in FILL_FIELDS:
        if not out.get(f) and other.get(f):
            out[f] = other[f]
    if len(other.get("description") or "") > len(out.get("description") or ""):
        out["description"] = other["description"]
    out["aliases"] = sorted(set((a.get("aliases") or []) + (b.get("aliases") or [])))
    out["sources"] = sorted(set((a.get("sources") or [a.get("source")]) +
                                (b.get("sources") or [b.get("source")])) - {None, ""})
    out["flags"] = sorted(set((a.get("flags") or []) + (b.get("flags") or [])))
    if "published" in (a.get("status"), b.get("status")):
        out["status"] = "published"
    elif "listed" in (a.get("status"), b.get("status")):
        out["status"] = "listed"
    if not out.get("region_bucket") or out["region_bucket"] == "unknown":
        out["region_bucket"] = other.get("region_bucket", "unknown")
    # keep the strongest provenance: review > country > tld > keyword
    rank = {"review": 0, "override": 0, "country": 1, "tld": 2, "keyword": 3, "none": 9}
    rs = sorted([a.get("region_source", "none"), b.get("region_source", "none")],
                key=lambda x: rank.get(x, 9))
    out["region_source"] = rs[0]
    return out


def _prep(rec: dict) -> dict:
    rec.setdefault("victim_norm", norm_victim(rec.get("victim", "")))
    rec.setdefault("group_norm", norm_group(rec.get("group", "")))
    rec["id"] = _id(rec)
    rec.setdefault("sources", [rec.get("source", "")])
    return rec


def _can_fuzzy_merge(a: dict, b: dict) -> tuple[bool, float]:
    if a.get("group_norm") != b.get("group_norm"):
        return False, 0.0
    da, db = _dt(a), _dt(b)
    if da and db and abs(da - db) > timedelta(days=FUZZY_WINDOW_DAYS):
        return False, 0.0
    na, nb = a.get("victim_norm", ""), b.get("victim_norm", "")
    sim = victim_similarity(na, nb)
    # short names are dangerous: "ace" vs "acme" is one character away
    threshold = (SHORT_NAME_THRESHOLD
                 if min(len(na), len(nb)) < 10 else FUZZY_THRESHOLD)
    return sim >= threshold, sim


def _can_domain_merge(a: dict, b: dict) -> bool:
    dom_a = (a.get("domain") or "").lower().strip(".")
    dom_b = (b.get("domain") or "").lower().strip(".")
    if not dom_a or dom_a != dom_b or "." not in dom_a:
        return False
    if a.get("group_norm") != b.get("group_norm"):
        return False
    if a.get("region_bucket") not in (None, "", "unknown") and \
            b.get("region_bucket") not in (None, "", "unknown") and \
            a.get("region_bucket") != b.get("region_bucket"):
        return False
    da, db = _dt(a), _dt(b)
    return not (da and db and abs(da - db) > timedelta(days=DOMAIN_WINDOW_DAYS))


def _merge_into(target: dict, other: dict, reason: str, sim: float | None,
                log: list) -> dict:
    kept_sources = list(target.get("sources") or [target.get("source")])
    other_sources = list(other.get("sources") or [other.get("source")])
    out = merge(target, other)
    out["merged_ids"] = sorted(set((target.get("merged_ids") or []) +
                                   (other.get("merged_ids") or []) + [other.get("id")]))
    entry = {
        "kept_id": out.get("id"),
        "kept": out.get("victim"),
        "kept_sources": [s for s in kept_sources if s],
        "merged_id": other.get("id"),
        "merged": other.get("victim"),
        "merged_sources": [s for s in other_sources if s],
        "group": out.get("group"),
        "reason": reason,
    }
    if sim is not None:
        entry["similarity"] = round(sim, 4)
    log.append(entry)
    return out


def _dedupe(rows: list[dict], log: list) -> list[dict]:
    # pass 1: exact key
    exact: dict[tuple, dict] = {}
    for rec in rows:
        key = (rec.get("group_norm", ""), rec.get("victim_norm", ""))
        if key in exact:
            exact[key] = _merge_into(exact[key], rec, "exact", 1.0, log)
        else:
            exact[key] = rec
    items = list(exact.values())

    # pass 2: fuzzy name within the same group
    items.sort(key=lambda r: (-_score(r), r.get("victim_norm", "")))
    kept: list[dict] = []
    for rec in items:
        match = None
        for cand in kept:
            ok, sim = _can_fuzzy_merge(cand, rec)
            if ok:
                match = (cand, sim)
                break
        if match:
            cand, sim = match
            idx = kept.index(cand)
            kept[idx] = _merge_into(cand, rec, "fuzzy_name", sim, log)
        else:
            kept.append(rec)
    items = kept

    # pass 3: same domain (different spelling of the company name)
    kept = []
    for rec in sorted(items, key=lambda r: (-_score(r), r.get("victim_norm", ""))):
        match = next((c for c in kept if _can_domain_merge(c, rec)), None)
        if match:
            idx = kept.index(match)
            kept[idx] = _merge_into(match, rec, "same_domain", None, log)
        else:
            kept.append(rec)
    return kept


def _merge_anonymous(items: list[dict], log: list) -> list[dict]:
    named = [r for r in items if not ANON_RE.match((r.get("victim") or "").strip())]
    anon = [r for r in items if ANON_RE.match((r.get("victim") or "").strip())]
    consumed = set()
    for a in anon:
        for n in named:
            if n.get("group_norm") != a.get("group_norm"):
                continue
            same_domain = a.get("domain") and a.get("domain") == n.get("domain")
            da, dn = _dt(a), _dt(n)
            close = bool(da and dn and abs(da - dn) <= timedelta(days=14))
            same_shape = (a.get("region_bucket") == n.get("region_bucket")
                          and a.get("sector_norm") == n.get("sector_norm"))
            if same_domain or (close and same_shape):
                n["aliases"] = sorted(set((n.get("aliases") or []) +
                                          [a.get("victim")] + (a.get("aliases") or [])))
                n["sources"] = sorted(set((n.get("sources") or []) + (a.get("sources") or [])))
                consumed.add(id(a))
                log.append({"kept_id": n.get("id"), "kept": n.get("victim"),
                            "kept_sources": n.get("sources") or [],
                            "merged_id": a.get("id"), "merged": a.get("victim"),
                            "merged_sources": a.get("sources") or [],
                            "group": n.get("group"), "reason": "anonymous_to_named"})
                break
    return [r for r in items if id(r) not in consumed]


def run(workdir: Path, write_state: bool = True, regions=None,
        baseline: dict | None = None) -> dict:
    rows = [_prep(r) for r in read_jsonl(workdir / "cache" / "reviewed" / "victims.jsonl")]
    if not rows:  # review stage skipped: fall back to classified
        rows = [_prep(r) for r in read_jsonl(workdir / "cache" / "classified" / "victims.jsonl")]

    scope = tuple(regions) if regions else IN_SCOPE
    dedupe_log: list[dict] = []
    items = _dedupe(rows, dedupe_log)
    items = _merge_anonymous(items, dedupe_log)

    items = [r for r in items if r.get("region_bucket") in scope]
    items.sort(key=lambda r: (REGION_ORDER.get(r.get("region_bucket"), 8),
                              -_dt(r).timestamp() if _dt(r) else 0))

    cur_ids = {r["id"] for r in items}
    has_baseline = baseline is not None
    prev_items = ({r["id"]: r for r in (baseline or {}).get("items", [])
                   if r.get("id")} if has_baseline else {})
    if has_baseline:
        new = [r["id"] for r in items if r["id"] not in prev_items]
        dropped = [i for i in prev_items if i not in cur_ids]
    else:
        # no baseline: don't paint every card as NEW and don't claim drops
        new, dropped = [], []
    changed = []
    for r in items:
        old = prev_items.get(r["id"])
        if old and (old.get("status") != r.get("status") or
                    old.get("deadline") != r.get("deadline") or
                    old.get("victim") != r.get("victim")):
            changed.append(r["id"])

    manifest = load_json(workdir / "cache" / "raw" / "manifest.json", {}) or {}
    window = manifest.get("window", {})
    review_stats = load_json(workdir / "data" / "review.json", {}) or {}
    delta = {"new": new, "changed": changed, "dropped": dropped}
    baseline_meta = None
    if has_baseline:
        baseline_meta = {
            "mode": baseline.get("mode", ""),
            "window": baseline.get("window", {}),
            "origin": baseline.get("origin", ""),
            "items": len((baseline or {}).get("items", [])),
        }

    # the report only shows merges that survived into the selected scope;
    # out-of-scope merges stay in data/dedupe.json for audit
    scoped_log = [e for e in dedupe_log if e.get("kept_id") in cur_ids]
    scoped_groups = {e.get("kept_id") for e in scoped_log}
    report = {
        "generated_at": now_utc().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "window": window,
        "regions": list(scope),
        "baseline": baseline_meta,
        "items": items,
        "delta": delta,
        "review": review_stats,
        "dedupe": {
            "input": len(rows),
            "output": len(items),
            "merged": len(scoped_groups),
            "merged_posts": len(scoped_log),
            "total_merged": len(dedupe_log),
            "log": scoped_log,
            "all": dedupe_log,
        },
    }
    write_json(workdir / "data" / "dedupe.json", report["dedupe"])
    write_json(workdir / "data" / "report.json", report)
    if write_state:
        write_json(workdir / "state" / "last_report.json", report)
        if has_baseline:
            write_json(workdir / "state" / "prev_report.json", {
                "window": baseline.get("window", {}),
                "items": baseline.get("items", []),
                "origin": baseline.get("origin", ""),
                "mode": baseline.get("mode", ""),
            })
    print(f"  items={len(items)} merged={len(scoped_groups)} "
          f"posts_merged={len(scoped_log)} new={len(new)} "
          f"changed={len(changed)} dropped={len(dropped)}", flush=True)
    return report


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workdir", default=str(SKILL))
    ap.add_argument("--no-state", action="store_true")
    ap.add_argument("--regions", default="")
    args = ap.parse_args()
    regions = [r.strip().upper() for r in args.regions.split(",") if r.strip()] or None
    run(Path(args.workdir), write_state=not args.no_state, regions=regions)


if __name__ == "__main__":
    main()
