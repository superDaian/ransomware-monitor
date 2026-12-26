"""Analyze stage: Chinese names, Chinese summaries, period-over-period trends.

This runs after reconcile and before render. It only *annotates* the report —
it never changes the underlying claim data. Outputs:

* ``item["zh"]`` — victim Chinese name, quality flag, Chinese summary,
  data-type labels, size and ransom demand.
* ``report["trends"]`` — weekly distribution, region/sector/group comparison
  against the previous run, and auto-generated Chinese insight bullets.

The previous run is read from ``state/prev_report.json`` (written by
reconcile before it overwrites ``state/last_report.json``).
"""
from __future__ import annotations

import argparse
import math
import re
from collections import Counter
from datetime import timedelta
from pathlib import Path

from util import load_json, norm_victim, parse_dt, read_jsonl, write_json

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent
_UNSET = object()
TRANSLIT_QUALITIES = ("tentative", "translit")

REGION_LABEL = {"CN": "中国大陆", "HK": "中国香港", "MO": "中国澳门", "TW": "台湾地区"}
STATUS_ZH = {"published": "已公开", "pending": "待公开", "expired": "截止已过",
             "listed": "已挂出", "unverified": "待核实"}
STATUS_SENTENCE = {
    "published": "团伙称数据已公开。",
    "expired": "截止时间已过，数据可能已公开。",
    "pending": "目前处于倒计时阶段。",
    "listed": "目前仅挂牌，尚未见到数据样本。",
    "unverified": "站点未主张数据泄露。",
}

CJK_RE = re.compile(r"[一-鿿]")
CJK_PAREN_RE = re.compile(r"[（(]([^）)]*[一-鿿][^）)]*)[）)]")
CJK_RUN_RE = re.compile(r"[一-鿿][一-鿿A-Za-z0-9·（）()\-\s]{1,30}")
SIZE_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(GB|TB|MB)", re.I)
USD_RE = re.compile(r"\$\s*([\d,]+(?:\.\d+)?)\s*(million|billion|m|b|k)?", re.I)
BTC_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:BTC|bitcoins?)", re.I)


# ---------------------------------------------------------------- names

def extract_cjk(name: str) -> str | None:
    """Pull a Chinese company name out of ``English (中文) / alias``."""
    s = name or ""
    m = CJK_PAREN_RE.search(s)
    if m:
        candidate = m.group(1).strip(" ·-—/")
        if CJK_RE.search(candidate):
            return candidate
    m = CJK_RUN_RE.search(s)
    if m:
        candidate = m.group(0).strip(" ·-—/")
        if len(candidate) >= 2:
            return candidate
    return None


def resolve_victim(rec: dict, cfg: dict) -> dict:
    """Longest explicit match wins; then Chinese-in-parentheses; else pending.

    quality: confirmed (verified official name) / translit (pinyin transliteration,
    shown with a 「音译」 badge) / tentative (legacy unverified entry, same badge) /
    extracted (CJK name already present in the source) / anonymous / pending.
    """
    haystack = f"{rec.get('victim','')} {rec.get('domain','')}".lower()
    rules = sorted(
        [r for r in (cfg.get("victims") or []) if r.get("match")],
        key=lambda r: -len(str(r.get("match"))))
    for rule in rules:
        if str(rule["match"]).lower() in haystack:
            return {
                "victim": rule.get("zh") or None,
                "quality": rule.get("status", "tentative"),
                "matched": rule.get("match"),
                "method": rule.get("method", ""),
            }
    cjk = extract_cjk(rec.get("victim") or "")
    if cjk:
        return {"victim": cjk, "quality": "extracted", "matched": None,
                "method": "source_cjk"}
    return {"victim": None, "quality": "pending", "matched": None, "method": ""}


def display_zh(zh: dict) -> str | None:
    """Chinese display name as stored; transliterated names are marked by a
    「音译」 badge in the renderer instead of appending a placeholder suffix."""
    value = (zh or {}).get("victim")
    return value or None


def zh_badge(zh: dict) -> str | None:
    """Small badge shown next to transliterated (non-official) Chinese names."""
    if (zh or {}).get("quality") in TRANSLIT_QUALITIES:
        return "音译"
    return None


# ---------------------------------------------------------------- summary

def extract_size(desc: str) -> str | None:
    best = None
    best_bytes = -1
    for m in SIZE_RE.finditer(desc or ""):
        try:
            num = float(m.group(1).replace(",", ""))
        except ValueError:
            continue
        unit = m.group(2).upper()
        mult = {"MB": 1, "GB": 1024, "TB": 1024 * 1024}[unit]
        if num * mult > best_bytes:
            best_bytes = num * mult
            best = f"{m.group(1).replace(',', '')} {unit}"
    return best


DEMAND_CONTEXT_RE = re.compile(
    r"(demand|ransom|extort|pay(?:ment)?|bitcoin|btc|\$)", re.I)


def _is_demand_context(text: str, start: int, end: int) -> bool:
    window = text[max(0, start - 90):min(len(text), end + 90)].lower()
    # "Revenue: $13.7M" or "Employees: 200000" are metadata, not demands
    if re.search(r"(revenue|employees|market cap|valuation|funding)", window):
        if not re.search(r"(demand|ransom|extort|payment|bitcoin|btc)", window):
            return False
    return bool(re.search(r"(demand|ransom|extort|pay|bitcoin|btc)", window))


def extract_demand(desc: str) -> str | None:
    text = desc or ""
    m = BTC_RE.search(text)
    if m:
        return f"{m.group(1)} 枚比特币"
    for m in USD_RE.finditer(text):
        if not _is_demand_context(text, m.start(), m.end()):
            continue
        try:
            amount = float(m.group(1).replace(",", ""))
        except ValueError:
            continue
        suffix = (m.group(2) or "").lower()
        if suffix in ("million", "m"):
            amount *= 1_000_000
        elif suffix in ("billion", "b"):
            amount *= 1_000_000_000
        elif suffix == "k":
            amount *= 1_000
        if amount >= 100_000_000:
            return f"{amount / 100_000_000:.1f} 亿美元".replace(".0 ", " ")
        if amount >= 10_000:
            return f"{amount / 10_000:.0f} 万美元"
        return f"{amount:.0f} 美元"
    return None


def extract_types(desc: str, glossary: dict, max_items: int = 6) -> list[str]:
    text = (desc or "").lower()
    rules = sorted(glossary.get("data_types") or [],
                   key=lambda r: -len(str(r.get("match", ""))))
    out: list[str] = []
    for rule in rules:
        key = str(rule.get("match", "")).lower()
        zh = rule.get("zh")
        if key and zh and key in text and zh not in out:
            out.append(zh)
        if len(out) >= max_items:
            break
    return out


def _fmt_cn_date(value) -> str:
    dt = parse_dt(value)
    return f"{dt.month} 月 {dt.day} 日" if dt else "—"


def build_summary(rec: dict, zh: dict, size: str | None,
                  demand: str | None, types: list[str]) -> str:
    name = display_zh(zh) or rec.get("victim") or "未具名主体"
    group = rec.get("group") or "未知团伙"
    name_sep = " " if name and name[0].isascii() else ""
    parts = [f"{group} 于 {_fmt_cn_date(rec.get('discovered_at'))}将"
             f"{name_sep}{name}列入泄露站点"]
    if size:
        parts.append(f"声称获取 {size} 数据")
    if types:
        parts.append("涉及" + "、".join(types[:5]))
    if demand:
        parts.append(f"索要 {demand}")
    if rec.get("deadline"):
        parts.append(f"设定的公开截止时间为 {_fmt_cn_date(rec['deadline'])}")
    sentence = "，".join(parts) + "。"
    sentence += STATUS_SENTENCE.get(rec.get("status"), "状态待核实。")
    sentence += "（团伙单方声明，未经独立确认）"
    return sentence


def enrich_item(rec: dict, names: dict, glossary: dict) -> dict:
    zh = resolve_victim(rec, names)
    desc = rec.get("description") or ""
    size = extract_size(desc) or (rec.get("data_size") or None)
    demand = extract_demand(desc)
    types = extract_types(desc, glossary)
    if "has_pii_claim" in (rec.get("flags") or []) and "个人身份信息" not in types:
        types.insert(0, "个人身份信息")
    rec["zh"] = {
        **zh,
        "display": display_zh(zh),
        "badge": zh_badge(zh),
        "summary": build_summary(rec, zh, size, demand, types),
        "size": size,
        "demand": demand,
        "data_types": types,
    }
    return rec


# ---------------------------------------------------------------- evidence

def apply_evidence(items: list[dict], breaches: list[dict]) -> int:
    """Attach Mallory rows as auxiliary evidence to existing items.

    Match on normalized victim name (exact, or containment for long names).
    Never creates new items and never changes the region bucket.
    """
    norm = []
    for b in breaches or []:
        name = (b.get("victim") or "").strip()
        if not name:
            continue
        norm.append({**b, "victim_norm": norm_victim(name)})
    added = 0
    for rec in items:
        vn = rec.get("victim_norm") or norm_victim(rec.get("victim", ""))
        if not vn:
            continue
        matches = []
        for b in norm:
            bn = b["victim_norm"]
            if not bn:
                continue
            if vn == bn or (len(vn) >= 12 and len(bn) >= 12
                            and (vn in bn or bn in vn)):
                matches.append(b)
        if not matches:
            continue
        srcs = {s for s in (rec.get("sources") or [rec.get("source", "")]) if s}
        srcs.add("mallory")
        rec["sources"] = sorted(srcs)
        rec["evidence"] = [{
            "source": "mallory",
            "breach": m.get("breach", ""),
            "victim": m.get("victim", ""),
            "actor": m.get("actor", ""),
            "date": m.get("date", ""),
            "matched": "name",
        } for m in matches]
        added += 1
    return added


# ---------------------------------------------------------------- trends

def weekly_buckets(items: list[dict], start, end) -> list[dict]:
    days = max(1, (end - start).days + 1)
    n = max(1, math.ceil(days / 7))
    buckets = []
    for i in range(n):
        s = start + timedelta(days=7 * i)
        e = min(s + timedelta(days=6), end)
        buckets.append({"start": s.strftime("%Y-%m-%d"),
                        "end": e.strftime("%Y-%m-%d"),
                        "label": (s.strftime("%m-%d") if s == e
                                  else f"{s:%m-%d}~{e:%m-%d}"),
                        "count": 0})
    for rec in items:
        dt = parse_dt(rec.get("discovered_at"))
        if not dt:
            continue
        idx = min(n - 1, max(0, (dt.date() - start.date()).days // 7))
        buckets[idx]["count"] += 1
    return buckets


def _pct(part: int, total: int) -> str:
    return f"{part / total * 100:.0f}%" if total else "0%"


def _delta_line(cur: int, prev: int | None) -> str:
    if prev is None:
        return f"{cur} 条（无上期基线）"
    diff = cur - prev
    if diff == 0:
        return f"{cur} 条（与上期持平）"
    direction = "增加" if diff > 0 else "减少"
    pct = f"{abs(diff) / prev * 100:.0f}%" if prev else "—"
    return f"{cur} 条（较上期{direction} {abs(diff)} 条，{pct}）"


def _prev_usable(prev: dict | None, window: dict) -> bool:
    """A baseline is usable when it covers a window that ends before the
    current one starts. An empty item list is a valid zero baseline."""
    if not prev or "items" not in prev:
        return False
    pw = prev.get("window") or {}
    pe = parse_dt(pw.get("end"))
    cs = parse_dt(window.get("start"))
    return bool(pe and cs and pe < cs)


def _sector_label(sectors: dict, key: str) -> str:
    return (sectors.get("labels", {}).get(key) or ["", key])[1]


def compute_trends(items: list[dict], prev: dict | None, window: dict,
                   sectors: dict | None = None) -> dict:
    start = parse_dt(window.get("start"))
    end = parse_dt(window.get("end"))
    if not start or not end:
        start = end = None
    weekly = weekly_buckets(items, start, end) if start and end else []

    has_prev = _prev_usable(prev, window)
    prev_items = (prev or {}).get("items", []) if has_prev else []
    prev_window = (prev or {}).get("window", {}) if has_prev else {}

    regions = Counter(r.get("region_bucket") for r in items)
    prev_regions = Counter(r.get("region_bucket") for r in prev_items)
    sector_cfg = sectors or {}
    sectors_counts = Counter(r.get("sector_norm") for r in items)
    prev_sectors = Counter(r.get("sector_norm") for r in prev_items)
    groups = Counter(r.get("group") for r in items)
    prev_groups = Counter(r.get("group") for r in prev_items)
    statuses = Counter(r.get("status") for r in items)

    total = len(items)
    prev_total = len(prev_items) if has_prev else None
    new_groups = sorted(set(groups) - set(prev_groups)) if has_prev else []

    insights = []
    insights.append(f"本周期共 {_delta_line(total, prev_total)}。")
    region_text = "、".join(f"{REGION_LABEL.get(k, k)} {regions.get(k, 0)} 条"
                            for k in ("CN", "HK", "MO", "TW") if regions.get(k))
    insights.append("地区分布：" + (region_text or "—") + "。")
    top_group = groups.most_common(1)
    if top_group:
        g, n = top_group[0]
        insights.append(f"最活跃团伙为 {g}（{n} 条，占 {_pct(n, total)}）。")
    top_sectors = sectors_counts.most_common(2)
    if top_sectors:
        sector_text = "、".join(
            f"{_sector_label(sector_cfg, k)}（{n}）" for k, n in top_sectors)
        insights.append(
            f"行业集中在 {sector_text}，合计占 {_pct(sum(n for _, n in top_sectors), total)}。")
    if weekly:
        peak = max(weekly, key=lambda b: b["count"])
        if peak["count"]:
            insights.append(f"披露高峰出现在 {peak['label']}（{peak['count']} 条）。")
    closed = statuses.get("published", 0) + statuses.get("expired", 0)
    if closed:
        insights.append(
            f"已公开或截止已过 {closed} 条（{_pct(closed, total)}），"
            f"待公开 {statuses.get('pending', 0)} 条。")
    if new_groups:
        insights.append("本期新出现团伙：" + "、".join(new_groups) + "。")

    def _rows(cur: Counter, old: Counter, limit: int = 8):
        rows = []
        for key, n in cur.most_common(limit):
            before = old.get(key, 0) if has_prev else None
            rows.append({"key": key, "current": n, "previous": before,
                         "diff": (n - before) if before is not None else None})
        return rows

    return {
        "total": total,
        "previous_total": prev_total,
        "has_baseline": has_prev,
        "prev_window": prev_window,
        "weekly": weekly,
        "regions": {k: regions.get(k, 0) for k in ("CN", "HK", "MO", "TW")},
        "prev_regions": ({k: prev_regions.get(k, 0) for k in ("CN", "HK", "MO", "TW")}
                         if has_prev else None),
        "sector_rows": _rows(sectors_counts, prev_sectors),
        "group_rows": _rows(groups, prev_groups),
        "statuses": dict(statuses),
        "new_groups": new_groups,
        "insights": insights,
    }


# ---------------------------------------------------------------- run

def run(workdir: Path, prev=_UNSET) -> dict:
    report = load_json(workdir / "data" / "report.json", {}) or {}
    names = load_json(SKILL / "config" / "names_zh.json", {}) or {}
    glossary = load_json(SKILL / "config" / "glossary_zh.json", {}) or {}
    sectors = load_json(SKILL / "config" / "sectors.json", {}) or {}
    if prev is _UNSET:
        prev = load_json(workdir / "state" / "prev_report.json", None)
    window = report.get("window", {}) or {}
    if not _prev_usable(prev, window):
        prev = None

    items = report.get("items", []) or []

    # Mallory auxiliary evidence: only annotates existing items
    ev = load_json(workdir / "cache" / "normalized" / "mallory_breaches.json",
                   {}) or {}
    evidence_added = apply_evidence(items, ev.get("breaches") or [])

    for rec in items:
        enrich_item(rec, names, glossary)

    trends = compute_trends(items, prev, window, sectors)
    report["trends"] = trends
    report["evidence_added"] = evidence_added

    pending = []
    for r in items:
        zh = r.get("zh") or {}
        if not zh.get("display"):
            pending.append({
                "id": r.get("id"),
                "victim": r.get("victim", ""),
                "domain": r.get("domain", ""),
                "group": r.get("group", ""),
                "region_bucket": r.get("region_bucket", ""),
                "discovered_at": r.get("discovered_at", ""),
            })
    write_json(workdir / "data" / "names_pending.json",
               {"count": len(pending), "items": pending})

    qual = Counter((r.get("zh") or {}).get("quality", "") for r in items)
    translated = qual.get("translit", 0) + qual.get("tentative", 0)
    report["zh_stats"] = {
        "total": len(items),
        "resolved": sum(1 for r in items if (r.get("zh") or {}).get("display")),
        "pending": len(pending),
        "confirmed": qual.get("confirmed", 0),
        "translit": translated,
        "extracted": qual.get("extracted", 0),
        "other": max(0, len(items) - qual.get("confirmed", 0) - translated
                     - qual.get("extracted", 0) - len(pending)),
    }
    write_json(workdir / "data" / "report.json", report)
    write_json(workdir / "data" / "trends.json", trends)
    print(f"  zh={report['zh_stats']['resolved']}/{len(items)} "
          f"pending={len(pending)} evidence={evidence_added} "
          f"trend_total={trends['total']} prev={trends['previous_total']}",
          flush=True)
    return report


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workdir", default=str(SKILL))
    args = ap.parse_args()
    run(Path(args.workdir))


if __name__ == "__main__":
    main()
