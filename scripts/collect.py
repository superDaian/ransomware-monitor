"""Collect raw data from ransomware.live, RansomLook, RansomFeed and Mallory.

Live mode runs every host behind its own rate limiter so a slow host never
blocks the others (ransomware.live 65 s/request, RansomLook group pages,
RansomFeed 5 req/min, Mallory one page). A *successful and validated* response
is cached in cache/raw and reused for the same window within the cache TTL;
failed, tiny or malformed responses are marked stale and are always re-fetched.
Fixture mode copies a recorded snapshot so the rest of the pipeline is
identical for both.
"""
from __future__ import annotations

import argparse
import json
import shutil
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from util import (RateLimiter, load_json, norm_group, now_utc, parse_dt,
                  slugify, write_json)

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent

# workers are concurrent in-flight requests; the limiter enforces the global
# request rate, so workers mostly hide TLS handshake / response latency.
PROFILES = {
    "polite": {"workers": 1, "min_gap": 15, "max_gap": 30,
               "cooldown_every": 10, "cooldown": 60},
    "balanced": {"workers": 3, "min_gap": 4, "max_gap": 7,
                 "cooldown_every": 15, "cooldown": 25},
    "fast": {"workers": 4, "min_gap": 2, "max_gap": 4,
             "cooldown_every": 20, "cooldown": 15},
}

BUCKET_ORDER = ("CN", "HK", "MO", "TW")


class OfflineCacheMiss(RuntimeError):
    """--offline was requested but a required response has no usable cache."""


def _settings(workdir: Path):
    cfg = load_json(SKILL / "config" / "sources.json", {}) or {}
    return cfg, workdir / "cache" / "raw"


def _now() -> float:
    return time.time()


def _save(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _entry_ok(entry: dict | None, path: Path) -> bool:
    """A manifest entry is usable only if the fetch succeeded, passed
    validation and its payload file still exists.

    Failed/incomplete responses (stale, non-200, non-list JSON, small page)
    never count as cache and are always re-fetched next time.
    """
    if not entry or not isinstance(entry, dict):
        return False
    if not path.exists() or path.stat().st_size <= 0:
        return False
    if entry.get("status") != 200:
        return False
    if entry.get("stale") or entry.get("ok") is False:
        return False
    return True


def _cache_decision(entry: dict | None, path: Path, window: dict, *,
                    ttl: float, now: float, refresh: bool,
                    offline: bool) -> str:
    """Return 'hit' | 'fetch' | 'offline-miss'."""
    if refresh:
        return "fetch"
    usable = _entry_ok(entry, path)
    same_window = bool(entry) and entry.get("window") == window
    if offline:
        return "hit" if (usable and same_window) else "offline-miss"
    if not usable or not same_window:
        return "fetch"
    fetched_at = entry.get("fetched_at")
    if not isinstance(fetched_at, (int, float)) or now - fetched_at > ttl:
        return "fetch"
    return "hit"


def _fetch(url: str, path: Path, limiter, timeout: int,
           manifest: dict, kind: str, group: str = "",
           lock: threading.Lock | None = None,
           min_page_bytes: int = 20000, *, source: str = "",
           window: dict | None = None, meta: dict | None = None,
           now_fn=_now) -> bool:
    """Fetch one URL with retries and record a manifest entry.

    - TLS/transport failures (status 0) are common on Windows schannel and are
      usually transient: retry with a short backoff.
    - 429/403/503 push the shared limiter forward, then retry.
    - A page/aux body smaller than min_page_bytes is a failed scrape.
    - An api body must be a JSON list (a 429 message object is not data).
    """
    lock = lock or threading.Lock()
    if hasattr(limiter, "acquire"):
        limiter.acquire()
    else:  # backward compatibility with Pacer used in tests
        limiter.wait()

    code, body, attempts = 0, b"", 0
    ok = False
    penalized = False
    while attempts < 3:
        attempts += 1
        if penalized and hasattr(limiter, "acquire"):
            # honour the penalty set by the previous 429/403/503 before retrying
            limiter.acquire()
            penalized = False
        try:
            from util import http_get
            code, body = http_get(url, timeout=timeout)
        except Exception as exc:  # noqa: BLE001
            code, body = 0, b""
            print(f"  ERR {url}: {exc}", flush=True)
        if code == 200 and body:
            ok = True
            break
        if code in (429, 403, 503):
            if hasattr(limiter, "penalize"):
                limiter.penalize()
                penalized = True
            else:
                limiter.on_status(code)
            continue
        if code == 0 and attempts < 3:
            # The urllib transport already falls back to curl on the first
            # failure, so retry quickly instead of a long backoff; never
            # sleep after the final attempt.
            time.sleep(min(1.5 * attempts, 3))
            continue
        break

    if ok and kind in ("pages", "aux") and len(body) < min_page_bytes:
        ok = False
        print(f"  WARN small page ({len(body)} B), marked stale", flush=True)
    if ok and kind == "api":
        # a 200 HTML error page or a {"message": ...} body is not usable data
        try:
            parsed = json.loads(body)
            if not isinstance(parsed, list):
                ok = False
                print("  WARN api returned non-list JSON, marked stale", flush=True)
        except Exception:
            ok = False
            print("  WARN api returned non-JSON body, marked stale", flush=True)

    if ok:
        _save(path, body)
    entry = {"url": url, "path": str(path), "status": code,
             "bytes": len(body), "attempts": attempts,
             "stale": not ok, "ok": ok, "fetched_at": now_fn(),
             "window": window or {}, "source": source}
    if group:
        entry["group"] = group
    if meta:
        entry.update(meta)
    with lock:
        manifest[kind].append(entry)
    print(f"  {code} {len(body):>8} B  attempts={attempts}  {group or url}",
          flush=True)
    return ok


def _get(url: str, path: Path, limiter, timeout: int, manifest: dict,
         kind: str, *, group: str = "", lock: threading.Lock | None = None,
         min_page_bytes: int = 20000, source: str = "", window: dict | None = None,
         meta: dict | None = None, cached: dict | None = None, ttl: float = 1800,
         refresh: bool = False, offline: bool = False, now_fn=_now) -> bool:
    """Cache-aware wrapper around _fetch.

    Reuses a usable cached response for the same window within TTL without
    touching the limiter or the network; in offline mode ignores TTL but
    requires a usable entry; otherwise falls through to a live fetch.
    """
    lock = lock or threading.Lock()
    decision = _cache_decision(cached, path, window or {}, ttl=ttl,
                               now=now_fn(), refresh=refresh, offline=offline)
    if decision == "hit":
        entry = dict(cached or {})
        entry["cache_hit"] = True
        entry["path"] = str(path)
        if group:
            entry["group"] = group
        with lock:
            manifest[kind].append(entry)
        print(f"  cache-hit {entry.get('bytes', 0):>8} B  {group or url}",
              flush=True)
        return True
    if decision == "offline-miss":
        raise OfflineCacheMiss(
            f"离线模式缺少可用缓存（未抓取或上次失败）：{url}")
    return _fetch(url, path, limiter, timeout, manifest, kind, group, lock,
                  min_page_bytes, source=source, window=window, meta=meta,
                  now_fn=now_fn)


def _dedupe_groups(groups: list[str]) -> list[str]:
    seen, out = set(), []
    for group in groups:
        key = norm_group(group)
        if key not in seen:
            seen.add(key)
            out.append(group)
    return out


def _months_in_window(start, end) -> list[tuple[int, int]]:
    months = []
    y, m = start.year, start.month
    while (y, m) <= (end.year, end.month):
        months.append((y, m))
        m += 1
        if m > 12:
            y, m = y + 1, 1
    return months


def _ransomfeed_buckets(regions: list[str], rf_cfg: dict) -> list[str]:
    """Which RansomFeed country endpoints cover the selected region buckets.

    RansomFeed has no Macao country value, so MO falls back to the
    ``country_fallback`` entries (CN + HK) and is detected by keywords/TLD.
    """
    countries = rf_cfg.get("countries", {}) or {}
    fallback = rf_cfg.get("country_fallback", {}) or {}
    picked = set()
    for region in regions:
        if region in countries:
            picked.add(region)
        for fb in fallback.get(region, []) or []:
            if fb in countries:
                picked.add(fb)
    return sorted(picked, key=lambda b: BUCKET_ORDER.index(b)
                  if b in BUCKET_ORDER else 9)


def _active_groups(api_rows: list[dict], rl_rows: list[dict],
                   start, end) -> list[str]:
    groups = set()
    for row in api_rows:
        dt = parse_dt(row.get("discovered"))
        if dt and start <= dt <= end:
            g = row.get("group_name") or row.get("group")
            if g:
                groups.add(g)
    for row in rl_rows:
        dt = parse_dt(row.get("discovered"))
        if dt and start <= dt <= end:
            g = row.get("group_name")
            if g:
                groups.add(g)
    return sorted(groups, key=str.lower)


def _fixture_add(manifest: dict, kind: str, src: Path, dst: Path,
                 window: dict, source: str, now_fn, group: str = "",
                 url_label: str = "") -> None:
    if not src.exists():
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)
    entry = {"url": url_label or f"fixture:{src.name}", "path": str(dst),
             "status": 200, "bytes": dst.stat().st_size, "attempts": 1,
             "stale": False, "ok": True, "fetched_at": now_fn(),
             "window": window, "source": source}
    if group:
        entry["group"] = group
    manifest[kind].append(entry)
    print(f"  fixture {src.name}", flush=True)


def run(workdir: Path, start, end, regions, mode="live",
        fixtures: Path | None = None, pages="auto", profile="balanced",
        workers: int | None = None, min_gap: float | None = None,
        max_gap: float | None = None, api_source="month",
        *, refresh: bool = False, offline: bool = False,
        cache_ttl: float | None = None, now_fn=_now) -> dict:
    cfg, raw = _settings(workdir)
    raw.mkdir(parents=True, exist_ok=True)
    window = {"start": start.strftime("%Y-%m-%d"),
              "end": end.strftime("%Y-%m-%d")}
    manifest = {
        "generated_at": now_utc().isoformat(),
        "window": window,
        "mode": mode,
        "api": [],
        "pages": [],
        "aux": [],
    }
    manifest_lock = threading.Lock()

    if mode == "fixture":
        src = Path(fixtures) if fixtures else SKILL / "tests" / "fixtures"
        for cc in regions:
            _fixture_add(manifest, "api", src / f"api_{cc}.json",
                         raw / f"api_{cc}.json", window, "ransomware.live",
                         now_fn)
        for name, source in (("api_recent.json", "ransomware.live"),
                             ("rl_recent.json", "ransomlook")):
            _fixture_add(manifest, "api", src / name, raw / name, window,
                         source, now_fn)
        rf_cfg = cfg.get("ransomfeed", {}) or {}
        for bucket in _ransomfeed_buckets(list(regions), rf_cfg):
            _fixture_add(manifest, "api", src / f"ransomfeed_{bucket}.json",
                         raw / f"ransomfeed_{bucket}.json", window,
                         "ransomfeed", now_fn,
                         url_label=f"fixture:ransomfeed_{bucket}.json")
        _fixture_add(manifest, "aux", src / "mallory.html",
                     raw / "mallory.html", window, "mallory", now_fn,
                     url_label="fixture:mallory.html")
        pdir = src / "pages"
        if pdir.exists():
            (raw / "pages").mkdir(parents=True, exist_ok=True)
            for f in sorted(pdir.glob("*.html")):
                _fixture_add(manifest, "pages", f, raw / "pages" / f.name,
                             window, "ransomlook", now_fn, group=f.stem,
                             url_label=f"fixture:{f.name}")
        write_json(raw / "manifest.json", manifest)
        return manifest

    live = cfg["ransomware_live"]
    rl = cfg["ransomlook"]
    rf = cfg.get("ransomfeed", {}) or {}
    mal = cfg.get("mallory", {}) or {}
    ttl = float(cache_ttl if cache_ttl is not None
                else (cfg.get("cache", {}) or {}).get("ttl_seconds", 1800))
    prof = dict(PROFILES.get(profile, PROFILES["balanced"]))
    if workers is not None:
        prof["workers"] = workers
    if min_gap is not None:
        prof["min_gap"] = min_gap
    if max_gap is not None:
        prof["max_gap"] = max_gap

    prev_manifest = load_json(raw / "manifest.json", {}) or {}
    prev_by_url: dict[str, dict] = {}
    for kind in ("api", "pages", "aux"):
        for entry in prev_manifest.get(kind, []) or []:
            url = entry.get("url")
            if url and url not in prev_by_url:
                prev_by_url[url] = entry

    regions = [r.upper() for r in regions]
    api_gap = float(live.get("min_gap_seconds", 65))
    api_limiter = RateLimiter(min_gap=api_gap, max_gap=api_gap + 5,
                              penalty=live.get("penalty_seconds", 65))
    rl_limiter = RateLimiter(min_gap=prof["min_gap"],
                             max_gap=prof["max_gap"],
                             cooldown_every=prof["cooldown_every"],
                             cooldown=prof["cooldown"])
    rf_limiter = RateLimiter(min_gap=float(rf.get("min_gap_seconds", 13)),
                             max_gap=float(rf.get("max_gap_seconds", 15)),
                             penalty=rf.get("penalty_seconds", 65))
    mallory_limiter = RateLimiter(min_gap=0, max_gap=0)

    def _opts(url: str):
        return dict(cached=prev_by_url.get(url), ttl=ttl, refresh=refresh,
                    offline=offline, now_fn=now_fn)

    # /victims/YYYY/MM is keyed on attack date; fetching the previous month as
    # well covers "attacked last month, published this week". Country endpoints
    # are keyed on discovery and are the exhaustive alternative.
    def fetch_api() -> tuple[list[dict], str]:
        rows: list[dict] = []
        source = api_source
        if source == "month":
            months = _months_in_window(start, end)
            if months:
                y, m = months[0]
                m -= 1
                if m < 1:
                    y, m = y - 1, 12
                if (y, m) not in months:
                    months = [(y, m)] + months
            month_ok = False
            for year, month in months:
                path = raw / f"api_month_{year}_{month:02d}.json"
                url = live["base"] + live["endpoints"]["month"].format(
                    year=year, month=month)
                ok = _get(url, path, api_limiter, live.get("timeout", 90),
                          manifest, "api", lock=manifest_lock,
                          source="ransomware.live", window=window, **_opts(url))
                if ok:
                    got = load_json(path, [])
                    if isinstance(got, list):
                        rows.extend(got)
                        month_ok = True
            if not month_ok:
                print("  month endpoint unavailable; falling back to country",
                      flush=True)
                source = "country"
        if source == "country":
            for cc in regions:
                path = raw / f"api_{cc}.json"
                url = live["base"] + live["endpoints"]["country"].format(cc=cc)
                ok = _get(url, path, api_limiter, live.get("timeout", 90),
                          manifest, "api", lock=manifest_lock,
                          source="ransomware.live", window=window, **_opts(url))
                if ok:
                    got = load_json(path, [])
                    if isinstance(got, list):
                        rows.extend(got)
        return rows, source

    def fetch_ransomfeed() -> list[dict]:
        rows: list[dict] = []
        base = (rf.get("base") or "").rstrip("/")
        if not base:
            return rows
        for bucket in _ransomfeed_buckets(regions, rf):
            cname = rf["countries"][bucket]
            url = base + rf["endpoints"]["country"].format(
                country=urllib.parse.quote(cname))
            path = raw / f"ransomfeed_{bucket}.json"
            ok = _get(url, path, rf_limiter, rf.get("timeout", 60),
                      manifest, "api", lock=manifest_lock, source="ransomfeed",
                      window=window, meta={"bucket": bucket}, **_opts(url))
            if ok:
                got = load_json(path, [])
                if isinstance(got, list):
                    rows.extend(got)
        return rows

    def fetch_mallory() -> bool:
        url = mal.get("url") or ""
        if not url:
            return False
        path = raw / "mallory.html"
        return _get(url, path, mallory_limiter, mal.get("timeout", 45),
                    manifest, "aux", lock=manifest_lock, source="mallory",
                    window=window, min_page_bytes=int(mal.get("min_bytes", 50000)),
                    **_opts(url))

    def regional_rows(rows: list[dict], source: str) -> list[dict]:
        if source == "month":
            return [r for r in rows
                    if (r.get("country") or "").upper() in regions]
        return rows

    def page_entries(groups):
        entries = []
        for group in groups:
            slug = slugify(group)
            url = rl["base"] + rl["endpoints"]["group"].format(
                group=urllib.parse.quote(group))
            entries.append((group, url, raw / "pages" / f"{slug}.html"))
        return entries

    def submit_pages(pool, groups, futures):
        for group, url, path in page_entries(groups):
            futures.append(pool.submit(
                _get, url, path, rl_limiter, rl.get("timeout", 60), manifest,
                "pages", group=group, lock=manifest_lock, source="ransomlook",
                window=window, **_opts(url)))

    def wait_pages(futures):
        for fut in as_completed(futures):
            try:
                fut.result()
            except OfflineCacheMiss:
                raise
            except Exception as exc:  # noqa: BLE001
                print(f"  WORKER ERR: {exc}", flush=True)

    rl_recent_url = rl["base"] + rl["endpoints"]["recent"]
    api_rows: list[dict] = []
    rf_rows: list[dict] = []

    if pages == "none":
        api_rows, api_source = fetch_api()
        ok = _get(rl_recent_url, raw / "rl_recent.json", rl_limiter,
                  rl.get("timeout", 60), manifest, "api", lock=manifest_lock,
                  source="ransomlook", window=window, **_opts(rl_recent_url))
        rl_rows = (load_json(raw / "rl_recent.json", []) or []) if ok else []
        rf_rows = fetch_ransomfeed()
        fetch_mallory()
    else:
        # Every host has its own limiter: ransomware.live sits in a
        # 65s-per-request window, RansomLook paces group pages, RansomFeed
        # respects 5 req/min and Mallory is a single page. They run at once.
        with ThreadPoolExecutor(max_workers=1) as api_pool, \
                ThreadPoolExecutor(max_workers=1) as rf_pool, \
                ThreadPoolExecutor(max_workers=1) as mall_pool, \
                ThreadPoolExecutor(max_workers=prof["workers"]) as page_pool:
            api_future = api_pool.submit(fetch_api)
            rf_future = rf_pool.submit(fetch_ransomfeed)
            mall_future = mall_pool.submit(fetch_mallory)
            ok_recent = _get(rl_recent_url, raw / "rl_recent.json",
                             rl_limiter, rl.get("timeout", 60), manifest,
                             "api", lock=manifest_lock, source="ransomlook",
                             window=window, **_opts(rl_recent_url))
            rl_rows = ((load_json(raw / "rl_recent.json", []) or [])
                       if ok_recent else [])

            if pages == "all":
                initial = load_json(SKILL / "config" / "groups_all.json", []) or []
            else:
                initial = _active_groups([], rl_rows, start, end)
            initial = _dedupe_groups(initial)
            futures: list = []
            submitted = {norm_group(g) for g in initial}
            print(f"  group pages: {len(initial)} initial, "
                  f"{prof['workers']} workers, gap {prof['min_gap']}-"
                  f"{prof['max_gap']}s", flush=True)
            submit_pages(page_pool, initial, futures)

            api_rows, api_source = api_future.result()
            if pages == "auto":
                final = _active_groups(regional_rows(api_rows, api_source),
                                       rl_rows, start, end)
                extra = _dedupe_groups(
                    [g for g in final if norm_group(g) not in submitted])
                if extra:
                    print(f"  +{len(extra)} groups from API", flush=True)
                    submitted.update(norm_group(g) for g in extra)
                    submit_pages(page_pool, extra, futures)
            wait_pages(futures)
            rf_rows = rf_future.result()
            mall_future.result()

    hits = sum(1 for k in ("api", "pages", "aux")
               for e in manifest[k] if e.get("cache_hit"))
    manifest["cache_hits"] = hits
    print(f"  api_rows={len(api_rows)} rf_rows={len(rf_rows)} "
          f"pages={len(manifest['pages'])} cache_hits={hits}", flush=True)
    write_json(raw / "manifest.json", manifest)
    return manifest


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workdir", default=str(SKILL))
    ap.add_argument("--start", required=True)
    ap.add_argument("--end", required=True)
    ap.add_argument("--regions", default="CN,HK,MO,TW")
    ap.add_argument("--mode", choices=["live", "fixture"], default="live")
    ap.add_argument("--fixtures", default="")
    ap.add_argument("--pages", choices=["auto", "all", "none"], default="auto")
    ap.add_argument("--profile", choices=list(PROFILES), default="balanced")
    ap.add_argument("--workers", type=int, default=None)
    ap.add_argument("--min-gap", type=float, default=None)
    ap.add_argument("--max-gap", type=float, default=None)
    ap.add_argument("--api-source", choices=["country", "month"],
                    default="month")
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--offline", action="store_true")
    ap.add_argument("--cache-ttl", type=float, default=None)
    args = ap.parse_args()
    run(Path(args.workdir), parse_dt(args.start + "T00:00:00Z"),
        parse_dt(args.end + "T23:59:59Z"), args.regions.split(","),
        args.mode, Path(args.fixtures) if args.fixtures else None, args.pages,
        args.profile, args.workers, args.min_gap, args.max_gap,
        args.api_source, refresh=args.refresh, offline=args.offline,
        cache_ttl=args.cache_ttl)


if __name__ == "__main__":
    main()
