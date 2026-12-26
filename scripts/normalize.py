"""Normalise API rows and RansomLook group pages into one post schema.

Sources dispatched by the manifest entry's ``source`` field:
  ransomware.live  -> api_record
  ransomlook       -> rl_record (recent feed + group page posts)
  ransomfeed       -> rf_record (Europe/Rome naive timestamps -> UTC)
Mallory's public dashboard is parsed into ``cache/normalized/mallory_breaches.json``
and used later only as auxiliary evidence (never as a new victim row).
"""
from __future__ import annotations

import argparse
import html as html_mod
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from util import (iso_z, load_json, parse_dt, parse_eu_time, write_json,
                  write_jsonl)

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent
RL_BASE = "https://www.ransomlook.io"

RF_COUNTRY_MAP = {
    "china": "CN",
    "hong kong": "HK",
    "taiwan": "TW",
    "macao": "MO",
    "macau": "MO",
}
MO_RE = re.compile(r"(macau|macao|澳门)", re.I)

MALLORY_ROW_RE = re.compile(
    r'<div class="min-w-0 flex-1 basis-56">'
    r'<div class="truncate text-sm font-medium text-foreground">(?P<breach>[^<]+)</div>'
    r'<div class="mt-0\.5 truncate font-mono text-xs text-muted-foreground">(?P<victim>[^<]+)</div></div>'
    r'(?:<a[^>]*>(?P<actor>[^<]+)</a>)?'
    r'<span class="w-28[^"]*">(?P<date>[^<]+)</span>')


def _s(value) -> str:
    return str(value).strip() if value not in (None, "") else ""


def _clean_domain(value) -> str:
    s = _s(value).lower()
    if not s:
        return ""
    s = re.sub(r"^https?://", "", s)
    s = s.split("/")[0].strip(".")
    if s.startswith("www."):
        s = s[4:]
    return s if "." in s else ""


def api_record(row: dict, source: str = "ransomware.live") -> dict:
    group = _s(row.get("group_name") or row.get("group"))
    victim = _s(row.get("victim") or row.get("post_title"))
    domain = _s(row.get("domain") or row.get("website"))
    detail = _s(row.get("url"))
    claim = _s(row.get("claim_url") or row.get("post_url"))
    screen = _s(row.get("screenshot"))
    return {
        "source": source,
        "group": group,
        "victim": victim,
        "country": _s(row.get("country")).upper(),
        "sector_raw": _s(row.get("activity")),
        "discovered_at": iso_z(parse_dt(row.get("discovered"))),
        "published_at": iso_z(parse_dt(
            row.get("published") or row.get("attackdate"))),
        "domain": domain,
        "description": _s(row.get("description")),
        "detail_url": detail,
        "claim_url": claim,
        "screenshot_url": screen,
        "data_size": row.get("data_size"),
    }


def rl_record(row: dict, source: str = "ransomlook") -> dict:
    link = _s(row.get("link"))
    # RansomLook's /post/?id=... pages currently 404; keep only absolute
    # external links here. The group page link is rendered separately.
    detail = link if link.startswith("http") else ""
    screen = _s(row.get("screen"))
    if screen and not screen.startswith("http"):
        # screenshot paths often contain spaces and CJK; encode them or HEAD
        # and browser links fail with a malformed-URL error.
        screen = f"{RL_BASE}/{quote(screen.lstrip('/'), safe='/')}"
    return {
        "source": source,
        "group": _s(row.get("group_name")),
        "victim": _s(row.get("post_title")),
        "country": "",
        "sector_raw": "",
        "discovered_at": iso_z(parse_dt(row.get("discovered"))),
        "published_at": "",
        "domain": "",
        "description": _s(row.get("description")),
        "detail_url": detail,
        "claim_url": link if ".onion" in link else "",
        "screenshot_url": screen,
        "data_size": None,
    }


def _rf_bucket(row: dict) -> str:
    """Map RansomFeed country to a bucket; Macao has no country value, so a
    China row with Macao city/region/domain evidence is bucketed as MO."""
    bucket = RF_COUNTRY_MAP.get(_s(row.get("country")).lower(), "")
    if bucket == "CN":
        dom = _clean_domain(row.get("website"))
        blob = " ".join([_s(row.get("city")), _s(row.get("region")),
                         _s(row.get("victim")), _s(row.get("website")),
                         _s(row.get("description"))[:200]])
        if dom.endswith(".mo") or MO_RE.search(blob):
            return "MO"
    return bucket


def rf_record(row: dict, source: str = "ransomfeed") -> dict:
    """RansomFeed API row -> post schema.

    RansomFeed timestamps are naive Europe/Rome wall-clock time and are
    converted to UTC; the raw string is kept in ``date_raw``.
    """
    desc = _s(row.get("description"))
    notes = _s(row.get("victim_notes"))
    if notes and notes not in desc:
        desc = f"{desc}\n{notes}".strip() if desc else notes
    return {
        "source": source,
        "group": _s(row.get("gang")),
        "victim": _s(row.get("victim")),
        "country": _rf_bucket(row),
        "country_raw": _s(row.get("country")),
        "sector_raw": _s(row.get("work_sector")),
        "discovered_at": iso_z(parse_eu_time(row.get("date"))),
        "date_raw": _s(row.get("date")),
        "published_at": "",
        "domain": _clean_domain(row.get("website")),
        "description": desc,
        "detail_url": "",
        "claim_url": "",
        "screenshot_url": "",
        "data_size": None,
        "source_id": _s(row.get("id")),
    }


def extract_posts(page_html: str) -> list[dict]:
    """RansomLook embeds one or more post arrays in the page.

    Large group pages contain several `[{"description"...}]` blocks, so decode
    every occurrence instead of only the first one.
    """
    text = html_mod.unescape(page_html)
    out, seen = [], set()
    decoder = json.JSONDecoder()
    for m in re.finditer(r'\[\{"description"', text):
        try:
            obj, _ = decoder.raw_decode(text[m.start():])
        except Exception:
            continue
        if not isinstance(obj, list):
            continue
        for row in obj:
            if not isinstance(row, dict) or not row.get("post_title"):
                continue
            key = (row.get("post_title"), row.get("discovered"),
                   row.get("misp_uuid"))
            if key in seen:
                continue
            seen.add(key)
            out.append(row)
    if out:
        return out
    for m in re.finditer(r'\{[^{}]*"post_title"[^{}]*\}', text):
        try:
            out.append(json.loads(m.group(0)))
        except Exception:
            continue
    return out


def extract_mallory(page_html: str) -> list[dict]:
    """Extract the 'Recent breaches' rows from Mallory's public dashboard."""
    out, seen = [], set()
    for m in MALLORY_ROW_RE.finditer(page_html or ""):
        victim = html_mod.unescape(m.group("victim")).strip()
        if not victim:
            continue
        date_raw = html_mod.unescape(m.group("date")).strip()
        try:
            dt = datetime.strptime(date_raw, "%b %d, %Y").replace(
                tzinfo=timezone.utc)
            date_iso = dt.strftime("%Y-%m-%d")
        except ValueError:
            date_iso = ""
        key = (m.group("breach"), victim, date_iso)
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "breach": html_mod.unescape(m.group("breach")).strip(),
            "victim": victim,
            "actor": html_mod.unescape(m.group("actor") or "").strip(),
            "date": date_iso,
            "date_raw": date_raw,
            "url": "https://mallory.ai/intelligence/ransomware",
        })
    return out


def page_group(page_html: str, fallback: str) -> str:
    m = re.search(r"<title>(.*?)</title>", page_html, re.S | re.I)
    if m:
        title = html_mod.unescape(m.group(1)).strip()
        head = re.split(r"\s*[·|]\s*", title)[0].strip()
        if head and "ransomlook" not in head.lower():
            return head
    return fallback.replace("_", " ")


def guess_source(path: Path) -> str:
    name = Path(path).name.lower()
    if name == "rl_recent.json":
        return "ransomlook"
    if name.startswith("ransomfeed_"):
        return "ransomfeed"
    return "ransomware.live"


def _usable_entry(entry: dict) -> bool:
    return (entry.get("status") == 200 and not entry.get("stale")
            and entry.get("ok") is not False)


def _resolve_path(workdir: Path, raw: Path, p: str) -> Path:
    path = Path(p)
    if not path.is_absolute():
        path = workdir / path
        if not path.exists():
            path = raw / Path(p).name
    return path


def run(workdir: Path) -> list[dict]:
    raw = workdir / "cache" / "raw"
    manifest = load_json(raw / "manifest.json", {}) or {}
    posts: list[dict] = []

    api_entries = [e for e in (manifest.get("api") or [])
                   if isinstance(e, dict) and _usable_entry(e)]
    if not api_entries and not manifest:
        # legacy workdir without manifest: fall back to ransomware.live files
        for p in sorted(raw.glob("api_*.json")):
            posts.extend(_posts_from_file(workdir, raw, p, "ransomware.live"))
        rl = raw / "rl_recent.json"
        if rl.exists():
            posts.extend(_posts_from_file(workdir, raw, rl, "ransomlook"))
    else:
        seen_paths = set()
        for entry in api_entries:
            path = _resolve_path(workdir, raw, entry.get("path", ""))
            if not path.exists() or path in seen_paths:
                continue
            seen_paths.add(path)
            source = entry.get("source") or guess_source(path)
            posts.extend(_posts_from_file(workdir, raw, path, source))

    for entry in manifest.get("pages", []) or []:
        if not isinstance(entry, dict) or not _usable_entry(entry):
            continue
        path = _resolve_path(workdir, raw, entry.get("path", ""))
        if not path.exists():
            continue
        page = path.read_text(encoding="utf-8", errors="ignore")
        group = page_group(page, entry.get("group", path.stem))
        for row in extract_posts(page):
            rec = rl_record(row)
            if not rec["group"]:
                rec["group"] = group
            rec["source"] = "ransomlook"
            if rec["victim"]:
                posts.append(rec)

    # drop obvious non-victim rows
    cleaned = []
    for p in posts:
        if not p["victim"] or p["victim"].lower() in ("none", "null"):
            continue
        cleaned.append(p)

    # Mallory auxiliary evidence (only when the page was fetched OK)
    breaches: list[dict] = []
    for entry in manifest.get("aux", []) or []:
        if not isinstance(entry, dict) or not _usable_entry(entry):
            continue
        path = _resolve_path(workdir, raw, entry.get("path", ""))
        if not path.exists():
            continue
        page = path.read_text(encoding="utf-8", errors="ignore")
        breaches.extend(extract_mallory(page))
    write_json(workdir / "cache" / "normalized" / "mallory_breaches.json",
               {"generated_at": manifest.get("generated_at", ""),
                "breaches": breaches})

    write_jsonl(workdir / "cache" / "normalized" / "posts.jsonl", cleaned)
    print(f"  posts={len(cleaned)} mallory_breaches={len(breaches)}", flush=True)
    return cleaned


def _posts_from_file(workdir: Path, raw: Path, path: Path,
                     source: str) -> list[dict]:
    rows = load_json(path, [])
    if not isinstance(rows, list):
        return []
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        if source == "ransomfeed":
            rec = rf_record(row)
        elif source == "ransomlook":
            rec = rl_record(row)
        else:
            rec = api_record(row)
        if rec["victim"]:
            out.append(rec)
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workdir", default=str(SKILL))
    args = ap.parse_args()
    run(Path(args.workdir))


if __name__ == "__main__":
    main()
