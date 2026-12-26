"""Single entry point for the ransomware-monitor skill (v2).

Gate: without --defaults the run refuses to start unless the user-confirmed
statistics window (--start/--end or --days), comparison baseline (--baseline)
and region set (--regions, subset of CN,HK,MO,TW) are all given explicitly.
There is no implicit "last 7 days" / "China region" default any more.
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys
import time
from datetime import timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "scripts"))

from util import default_workdir, load_json, now_utc, parse_dt, write_json  # noqa: E402
import collect  # noqa: E402
import normalize  # noqa: E402
import classify  # noqa: E402
import review  # noqa: E402
import baseline  # noqa: E402
import reconcile  # noqa: E402
import analyze  # noqa: E402
import render  # noqa: E402
import validate  # noqa: E402
import exposure  # noqa: E402

ALL_BUCKETS = ("CN", "HK", "MO", "TW")
BJ = timezone(timedelta(hours=8))
GATE_HELP = """[参数门禁] 未确认时间基线与地区，已停止执行。
请先向用户确认以下三项，再带上对应参数重跑：
  1) 统计窗口（UTC 日期）：--start YYYY-MM-DD --end YYYY-MM-DD（或 --days N [--end YYYY-MM-DD]）
  2) 对比基线：--baseline auto|none|custom（custom 需 --baseline-start/--baseline-end）
  3) 地区（可多选，CN/HK/MO/TW 的非空子集）：--regions CN,HK,MO,TW
  （可用 --confirmed-at "YYYY-MM-DD HH:MM +08:00" 记录确认时间；仅测试/显式跳过时用 --defaults）"""


def _lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        return fd
    except FileExistsError:
        raise SystemExit(f"another run is active (lock: {path}); "
                         f"remove it only if you are sure no process is running")


def _print_sources() -> None:
    cat = load_json(HERE / "config" / "sources_catalog.json", {}) or {}
    print("监测对象清单（config/sources_catalog.json）")
    for e in cat.get("items", []) or []:
        mark = "启用" if e.get("status") == "enabled" else "未启用"
        extra = (" — " + e.get("reason", "")) if e.get("reason") else ""
        print(f"  [{e.get('tier', '?')}][{mark}] {e.get('display')} <{e.get('url')}>{extra}")
    print("\nB 轨反查平台配置状态（config/sources_b.json；仅环境变量存在才算已配置）：")
    for st in exposure.config_status():
        if st["configured"]:
            state = "已配置"
        elif st["env"]:
            state = "未配置 " + "/".join(st["env"])
        else:
            state = "人工查询（无公开 API）"
        print(f"  {st['name']}: {state}")


def _parse_regions(raw: str) -> list[str]:
    picked = [r.strip().upper() for r in (raw or "").split(",") if r.strip()]
    bad = [r for r in picked if r not in ALL_BUCKETS]
    if bad:
        print(f"[参数门禁] 不支持的地区代码：{','.join(bad)}"
              f"（仅支持 CN/HK/MO/TW 的非空子集）", flush=True)
        raise SystemExit(2)
    return [k for k in ALL_BUCKETS if k in set(picked)]


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    ap = argparse.ArgumentParser()
    ap.add_argument("--workdir", default="",
                    help="writable work directory for cache/data/state/reports "
                         "(default: $RANSOMWARE_MONITOR_WORKDIR, else the skill "
                         "dir if writable, else a per-user app-state directory)")
    ap.add_argument("--start", default="")
    ap.add_argument("--end", default="")
    ap.add_argument("--days", type=int, default=None)
    ap.add_argument("--regions", default="")
    ap.add_argument("--baseline", choices=["auto", "none", "custom"], default=None)
    ap.add_argument("--baseline-start", default="")
    ap.add_argument("--baseline-end", default="")
    ap.add_argument("--baseline-backfill", action="store_true",
                    help="allow fetching the baseline window from the network "
                         "(only after the user confirmed the extra time)")
    ap.add_argument("--confirmed-at", default="",
                    help="when the user confirmed window/baseline/regions")
    ap.add_argument("--mode", choices=["live", "fixture"], default="live")
    ap.add_argument("--fixtures", default="")
    ap.add_argument("--pages", choices=["auto", "all", "none"], default="auto")
    ap.add_argument("--profile", choices=["polite", "balanced", "fast"],
                    default="balanced")
    ap.add_argument("--workers", type=int, default=None)
    ap.add_argument("--min-gap", type=float, default=None)
    ap.add_argument("--max-gap", type=float, default=None)
    ap.add_argument("--api-source", choices=["country", "month"],
                    default="month")
    ap.add_argument("--out", default="")
    ap.add_argument("--no-link-check", action="store_true")
    ap.add_argument("--no-state", action="store_true")
    ap.add_argument("--no-review", action="store_true",
                    help="skip the human-review stage (uses classified rows as-is)")
    ap.add_argument("--review-file", default="",
                    help="path to review decisions JSON (default config/review.json)")
    ap.add_argument("--clean-cache", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--refresh", action="store_true",
                    help="ignore the TTL cache and re-fetch everything")
    ap.add_argument("--offline", action="store_true",
                    help="reuse only usable cached responses (no network)")
    ap.add_argument("--cache-ttl", type=float, default=None)
    ap.add_argument("--defaults", action="store_true",
                    help="testing/explicit skip: last 7 days, all regions, baseline none")
    ap.add_argument("--strict-names", action="store_true",
                    help="validation fails if any item still lacks a Chinese name")
    ap.add_argument("--list-sources", action="store_true")
    args = ap.parse_args()

    if args.list_sources:
        _print_sources()
        return

    # ------------------------------------------------------------ gate
    if args.defaults:
        if not args.regions:
            args.regions = "CN,HK,MO,TW"
        if args.baseline is None:
            args.baseline = "none"
        if args.days is None and not (args.start and args.end):
            args.days = 7
    else:
        missing = []
        window_given = bool(args.start and args.end) or args.days is not None
        if not window_given:
            missing.append("统计窗口（--start/--end 或 --days N）")
        if args.baseline is None:
            missing.append("对比基线（--baseline auto|none|custom）")
        if not args.regions:
            missing.append("地区（--regions CN,HK,MO,TW 的子集）")
        if missing:
            print(GATE_HELP, flush=True)
            print("\n当前缺少：" + "；".join(missing), flush=True)
            raise SystemExit(2)

    regions = _parse_regions(args.regions)
    if not regions:
        print(GATE_HELP, flush=True)
        print("\n当前缺少：地区（--regions CN,HK,MO,TW 的子集）", flush=True)
        raise SystemExit(2)

    end = parse_dt(args.end + "T23:59:59Z") if args.end else now_utc()
    end = end.replace(hour=23, minute=59, second=59, microsecond=0)
    if args.start:
        start = parse_dt(args.start + "T00:00:00Z")
    else:
        start = end - timedelta(days=(args.days or 7) - 1)
    start = start.replace(hour=0, minute=0, second=0, microsecond=0)
    window = {"start": start.strftime("%Y-%m-%d"), "end": end.strftime("%Y-%m-%d")}

    custom_window = None
    if args.baseline == "custom":
        if not (args.baseline_start and args.baseline_end):
            print("[参数门禁] --baseline custom 需要同时给出 "
                  "--baseline-start YYYY-MM-DD 与 --baseline-end YYYY-MM-DD",
                  flush=True)
            raise SystemExit(2)
        custom_window = {"start": args.baseline_start, "end": args.baseline_end}
        b_end = parse_dt(custom_window["end"] + "T23:59:59Z")
        if not b_end or b_end >= start:
            print("[参数门禁] 对比基线窗口必须完全早于本期统计窗口", flush=True)
            raise SystemExit(2)

    confirmed_at = (args.confirmed_at.strip()
                    or now_utc().astimezone(BJ).strftime("%Y-%m-%d %H:%M +08:00"))

    raw_workdir = (args.workdir or "").strip()
    workdir = (Path(raw_workdir).expanduser() if raw_workdir
               else default_workdir(HERE)).resolve()
    print(f"[workdir] {workdir}", flush=True)
    lock = workdir / "state" / ".lock"
    if lock.exists():
        age = time.time() - lock.stat().st_mtime
        if age > 7200:          # stale lock from a crashed run
            lock.unlink()
        elif not args.force:
            raise SystemExit(f"lock exists: {lock} (use --force to override)")
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text(str(os.getpid()), encoding="utf-8")

    t0 = time.perf_counter()
    review_file = Path(args.review_file) if args.review_file else None
    ok = False
    out = None
    report = {}
    try:
        print(f"[1/9] collect ({args.mode}) window={window['start']}~{window['end']} "
              f"regions={','.join(regions)}", flush=True)
        try:
            collect.run(workdir, start, end, regions,
                        args.mode, Path(args.fixtures) if args.fixtures else None,
                        args.pages, args.profile, args.workers,
                        args.min_gap, args.max_gap, args.api_source,
                        refresh=args.refresh, offline=args.offline,
                        cache_ttl=args.cache_ttl)
        except collect.OfflineCacheMiss as exc:
            raise SystemExit(f"[离线模式] {exc}；请先联网成功拉取一次再离线复跑")

        print("[2/9] normalize", flush=True)
        normalize.run(workdir)
        print("[3/9] classify", flush=True)
        classify.run(workdir, start, end)

        if args.no_review:
            print("[4/9] review skipped (--no-review)", flush=True)
            review_dir = workdir / "cache" / "reviewed"
            review_dir.mkdir(parents=True, exist_ok=True)
            (workdir / "data").mkdir(parents=True, exist_ok=True)
            shutil.copyfile(workdir / "cache" / "classified" / "victims.jsonl",
                            review_dir / "victims.jsonl")
            write_json(workdir / "data" / "review.json",
                       {"queue": 0, "decisions": 0, "applied": [],
                        "excluded": 0, "included": 0, "region_fixed": 0,
                        "flag_counts": {}, "skipped": True})
        else:
            print("[4/9] review", flush=True)
            review.run(workdir, review_file, regions=regions)

        print("[5/9] baseline", flush=True)
        try:
            bl = baseline.resolve(
                workdir, args.baseline, window, regions,
                custom_window=custom_window,
                allow_backfill=args.baseline_backfill,
                review_file=review_file,
                backfill_ctx={
                    "mode": args.mode,
                    "fixtures": Path(args.fixtures) if args.fixtures else None,
                    "pages": args.pages, "profile": args.profile,
                    "workers": args.workers, "min_gap": args.min_gap,
                    "max_gap": args.max_gap, "api_source": args.api_source,
                    "refresh": False, "offline": args.offline,
                    "cache_ttl": args.cache_ttl,
                })
        except baseline.BaselineUnresolved as exc:
            print(f"[基线] {exc}", flush=True)
            print(f"  本地数据不足，无法解析上期基线 {exc.window.get('start','')}~"
                  f"{exc.window.get('end','')}。", flush=True)
            print("  如需联网补抓上期数据（预计额外 2–3 分钟），得到用户确认后加 "
                  "--baseline-backfill 重跑；或改用 --baseline none。", flush=True)
            raise SystemExit(3)
        if bl:
            print(f"  baseline {bl['window']['start']}~{bl['window']['end']} "
                  f"origin={bl['origin']} items={len(bl.get('items', []))}",
                  flush=True)
        else:
            print("  baseline none (不对比)", flush=True)

        print("[6/9] reconcile", flush=True)
        report = reconcile.run(workdir, write_state=not args.no_state,
                               regions=regions, baseline=bl)
        params = {
            "window": window,
            "regions": regions,
            "confirmed_at": confirmed_at,
            "timezone": "UTC",
            "baseline": ({
                "mode": args.baseline,
                "window": bl.get("window", {}),
                "origin": bl.get("origin", ""),
                "count": len(bl.get("items", [])),
            } if bl else {"mode": "none"}),
        }
        report["params"] = params
        write_json(workdir / "data" / "report.json", report)

        print("[7/9] analyze (中文名 / 中文提要 / 趋势)", flush=True)
        report = analyze.run(workdir, prev=bl)
        if not args.no_state:
            baseline.save_snapshot(
                workdir, window, regions, report.get("items", []),
                origin="run", generated_at=report.get("generated_at"))
        zh_stats = report.get("zh_stats", {}) or {}
        if zh_stats.get("pending"):
            print(f"  WARN names pending: {zh_stats['pending']} 条尚无中文名"
                  f"（见 data/names_pending.json）；补齐 config/names_zh.json 后"
                  f"用 --offline --strict-names 重跑生成终稿", flush=True)

        print("[8/9] render", flush=True)
        if args.out:
            out = Path(args.out)
            if not out.is_absolute():
                out = Path.cwd() / out
        else:
            out = workdir / "reports" / f"ransomware-cn-{window['end']}.html"
        render.run(workdir, out)

        print("[9/9] validate", flush=True)
        ok = validate.run(workdir, out, link_check=not args.no_link_check,
                          strict_names=args.strict_names)

        # B track (declarative, opt-in; with no keys nothing is queried)
        domains = {str(r.get("domain")).strip().lower()
                   for r in report.get("items", []) if r.get("domain")}
        domains |= set(exposure.watchlist_domains())
        exposure.run(workdir, domains=sorted(domains))

        elapsed = time.perf_counter() - t0
        print(f"done: {out} items={len(report.get('items', []))} "
              f"elapsed={elapsed:.1f}s", flush=True)
        raise SystemExit(0 if ok else 1)
    finally:
        try:
            lock.unlink()
        except OSError:
            pass
        # temp artefacts: empty scratch dir, optional cache, bytecode
        shutil.rmtree(workdir / "temp", ignore_errors=True)
        if args.clean_cache:
            shutil.rmtree(workdir / "cache", ignore_errors=True)
        for pyc in (HERE / "scripts" / "__pycache__",
                    HERE / "tests" / "__pycache__"):
            shutil.rmtree(pyc, ignore_errors=True)


if __name__ == "__main__":
    main()
