"""Validate the rendered report: structure, counts, optional link checks."""
from __future__ import annotations

import argparse
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlparse

from util import RateLimiter, http_get, http_head, load_json

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent
ALL_BUCKETS = ("CN", "HK", "MO", "TW")


def check_links(urls: list[str], timeout: int = 30, workers: int = 6,
                allow=(200, 301, 302, 403, 429),
                min_gap: float = 0.8, max_gap: float = 1.2) -> list[dict]:
    """HEAD links concurrently; each host has its own small limiter.

    Falls back to GET when the server rejects HEAD (405/501) or the transport
    returns 0. Requests to different hosts run in parallel; requests to the
    same host stay spaced by min_gap..max_gap seconds.
    """
    urls = [u for u in urls if u.startswith("http")]
    limiters: dict[str, RateLimiter] = {}
    lim_lock = threading.Lock()

    def limiter_for(host: str) -> RateLimiter:
        with lim_lock:
            lim = limiters.get(host)
            if lim is None:
                lim = RateLimiter(min_gap=min_gap, max_gap=max_gap)
                limiters[host] = lim
            return lim

    def one(url: str) -> dict:
        host = urlparse(url).netloc.lower()
        limiter_for(host).acquire()
        code = 0
        try:
            code = http_head(url, timeout=timeout)
            if code in (0, 405, 501):
                code, _ = http_get(url, timeout=timeout)
        except Exception:  # noqa: BLE001
            code = 0
        return {"url": url, "status": code, "ok": code in allow}

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(one, urls))
    for res in results:
        print(f"  link {res['status']:>3} {res['url'][:90]}", flush=True)
    return results


def _selected(report: dict) -> list[str]:
    cand = (report.get("params") or {}).get("regions") or report.get("regions") \
        or list(ALL_BUCKETS)
    picked = [k for k in ALL_BUCKETS if k in set(cand)]
    return picked or list(ALL_BUCKETS)


def run(workdir: Path, html_path: Path, link_check: bool = True,
        strict_names: bool = False) -> bool:
    report = load_json(workdir / "data" / "report.json", {}) or {}
    selected = _selected(report)
    items = [r for r in report.get("items", [])
             if r.get("region_bucket") in selected]
    text = Path(html_path).read_text(encoding="utf-8", errors="ignore")
    errors = []

    cards = text.count('class="card-top"')
    if cards != len(items):
        errors.append(f"card count {cards} != items {len(items)}")
    if not text.strip().endswith("</html>"):
        errors.append("html does not close with </html>")
    if text.count("<section") != text.count("</section>"):
        errors.append("unbalanced <section> tags")
    if text.count("<div") != text.count("</div>"):
        errors.append("unbalanced <div> tags")
    for rec in items:
        if not rec.get("victim"):
            errors.append(f"item without victim: {rec.get('id')}")
        if rec.get("region_bucket") not in selected:
            errors.append(f"item outside selected regions: {rec.get('id')}")

    # dedupe must leave one row per (group, victim)
    seen = {}
    for rec in items:
        key = (rec.get("group_norm"), rec.get("victim_norm"))
        if key in seen:
            errors.append(f"duplicate row: {rec.get('victim')} / {rec.get('group')}")
        seen[key] = rec
    dd = report.get("dedupe", {}) or {}
    if dd.get("output") != len(items):
        errors.append(f"dedupe output {dd.get('output')} != items {len(items)}")
    if "去重与人工复核" not in text:
        errors.append("missing dedupe/review section")

    # review artefacts must exist when the stage ran
    review = report.get("review", {}) or {}
    if not review.get("skipped"):
        for name in ("review_queue.csv", "review_queue.json"):
            if not (workdir / "data" / name).exists():
                errors.append(f"missing review artefact: data/{name}")

    # analyze stage: trends + per-item Chinese annotations
    if not report.get("trends"):
        errors.append("missing trends (analyze stage did not run)")
    elif "趋势分析" not in text:
        errors.append("missing trend section in html")
    if not (workdir / "data" / "trends.json").exists():
        errors.append("missing data/trends.json")
    for rec in items:
        if "zh" not in rec:
            errors.append(f"item without Chinese annotation: {rec.get('id')}")
    if any((r.get("zh") or {}).get("summary") for r in items) and "中文提要" not in text:
        errors.append("missing Chinese summary in html")
    if "中文名待核实" in text:
        errors.append("legacy placeholder '中文名待核实' must not appear in html")

    # names: every item must have a Chinese display name in the final report
    pending = [r for r in items if not (r.get("zh") or {}).get("display")]
    if pending and strict_names:
        errors.append(f"{len(pending)} item(s) still pending Chinese name "
                      f"(see data/names_pending.json)")
    translit = [r for r in items
                if (r.get("zh") or {}).get("quality") in ("translit", "tentative")]
    if translit and 'class="zh-badge translit"' not in text:
        errors.append("transliterated names must carry the 「音译」 badge")

    # v2 blocks: run parameters + enabled sources + four-bucket layout
    if "本次参数" not in text or 'id="params-sec"' not in text:
        errors.append("missing run parameters block")
    if "数据源状态" not in text or 'id="sources"' not in text:
        errors.append("missing data-source status block")
    for key in selected:
        if f'id="region-{key.lower()}"' not in text:
            errors.append(f"missing region section for {key}")
    if "合计" not in text or 'class="total-row"' not in text:
        errors.append("missing total row in region tables")
    # disabled sources must only live in SKILL.md, never in the report
    for marker in ("Ransomwatch", "VECERT", "已归档", "未配置 API Key"):
        if marker in text:
            errors.append(f"disabled-source marker leaked into report: {marker}")

    links = []
    if link_check:
        for rec in items:
            for key in ("detail_url", "screenshot_url"):
                url = rec.get(key)
                if url and url not in links:
                    links.append(url)
        lc = (load_json(SKILL / "config" / "sources.json", {}) or {}).get(
            "link_check", {}) or {}
        results = check_links(
            links, timeout=int(lc.get("timeout", 30)),
            workers=int(lc.get("workers", 6)),
            allow=tuple(lc.get("allow", (200, 301, 302, 403, 429))),
            min_gap=float(lc.get("min_gap_seconds", 0.8)),
            max_gap=float(lc.get("max_gap_seconds", 1.2)))
        for res in results:
            if not res["ok"]:
                errors.append(f"bad link {res['status']}: {res['url']}")

    if errors:
        print("VALIDATION FAILED", flush=True)
        for err in errors:
            print("  - " + err, flush=True)
        return False
    print(f"  validation ok: items={len(items)} links={len(links)} "
          f"pending_names={len(pending)}", flush=True)
    return True


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workdir", default=str(SKILL))
    ap.add_argument("--html", required=True)
    ap.add_argument("--no-link-check", action="store_true")
    ap.add_argument("--strict-names", action="store_true")
    args = ap.parse_args()
    ok = run(Path(args.workdir), Path(args.html),
             link_check=not args.no_link_check,
             strict_names=args.strict_names)
    raise SystemExit(0 if ok else 1)


if __name__ == "__main__":
    main()
