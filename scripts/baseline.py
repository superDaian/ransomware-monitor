"""Baseline resolution for period-over-period trends.

Modes:
  none   -> no baseline (trend shows "no baseline")
  auto   -> adjacent equal-length previous window
  custom -> explicit [start, end] window (must end before the current window)

Resolution order for the requested baseline window:
  1. history snapshot in state/history/ whose region set covers the selection
  2. local slice: rebuild items from the posts already normalized in this run
     (only if ransomware.live month files cover every month of the window)
  3. backfill: run collect + stages for that window — only when the caller
     passes allow_backfill=True (i.e. the user confirmed the extra fetch time)
If unresolved and backfill is not allowed, BaselineUnresolved is raised so the
caller can ask the user before spending extra minutes.
"""
from __future__ import annotations

import re
from datetime import date, timedelta
from pathlib import Path

from util import load_json, now_utc, parse_dt, read_jsonl, write_json, write_jsonl


class BaselineUnresolved(RuntimeError):
    def __init__(self, window: dict, reason: str):
        self.window = window
        self.reason = reason
        super().__init__(
            f"基线窗口 {window['start']}~{window['end']} 无法在本地解析：{reason}")


def snapshot_key(window: dict, regions: list[str]) -> str:
    return f"{window['start']}_{window['end']}_{'-'.join(sorted(regions))}"


def prev_window_for(window: dict) -> dict:
    """Adjacent equal-length window immediately before ``window``."""
    s = parse_dt(window["start"] + "T00:00:00Z").date()
    e = parse_dt(window["end"] + "T23:59:59Z").date()
    length = (e - s).days + 1
    pe = s - timedelta(days=1)
    ps = pe - timedelta(days=length - 1)
    return {"start": ps.isoformat(), "end": pe.isoformat()}


def _history_dir(workdir: Path) -> Path:
    return workdir / "state" / "history"


def save_snapshot(workdir: Path, window: dict, regions: list[str],
                  items: list[dict], origin: str = "run",
                  generated_at: str | None = None) -> Path | None:
    if not window.get("start") or not window.get("end"):
        return None
    snap = {
        "window": {"start": window["start"], "end": window["end"]},
        "regions": sorted(regions),
        "origin": origin,
        "generated_at": generated_at or now_utc().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "items": items,
    }
    path = _history_dir(workdir) / f"{snapshot_key(window, regions)}.json"
    write_json(path, snap)
    return path


def find_history_snapshot(workdir: Path, target: dict,
                          regions: list[str]) -> dict | None:
    d = _history_dir(workdir)
    if not d.exists():
        return None
    want = set(regions)
    for path in sorted(d.glob("*.json")):
        snap = load_json(path, None)
        if not isinstance(snap, dict):
            continue
        w = snap.get("window") or {}
        if w.get("start") != target["start"] or w.get("end") != target["end"]:
            continue
        covered = set(snap.get("regions") or [])
        if not want <= covered:
            continue
        items = [r for r in snap.get("items", [])
                 if r.get("region_bucket") in want]
        return {
            "window": {"start": w["start"], "end": w["end"]},
            "regions": list(regions),
            "items": items,
            "origin": "history",
            "snapshot_path": str(path),
        }
    return None


def _usable_entry(entry: dict) -> bool:
    return (entry.get("status") == 200 and not entry.get("stale")
            and entry.get("ok") is not False)


def covered_months(workdir: Path) -> set[tuple[int, int]]:
    """(year, month) pairs covered by fetched ransomware.live month files."""
    raw = workdir / "cache" / "raw"
    manifest = load_json(raw / "manifest.json", {}) or {}
    covered: set[tuple[int, int]] = set()
    for e in manifest.get("api", []) or []:
        if not isinstance(e, dict) or not _usable_entry(e):
            continue
        name = Path(str(e.get("path", ""))).name
        m = re.match(r"api_month_(\d{4})_(\d{2})\.json$", name)
        src = e.get("source") or ""
        if m and src in ("", "ransomware.live"):
            covered.add((int(m.group(1)), int(m.group(2))))
    return covered


def _months_between(bstart: str, bend: str) -> list[tuple[int, int]]:
    s, e = date.fromisoformat(bstart), date.fromisoformat(bend)
    out: list[tuple[int, int]] = []
    y, m = s.year, s.month
    while (y, m) <= (e.year, e.month):
        out.append((y, m))
        m += 1
        if m > 12:
            y, m = y + 1, 1
    return out


def _items_from_posts(posts_path: Path, bstart: str, bend: str,
                      regions: list[str], review_file, tmp: Path) -> list[dict]:
    """Run classify -> review -> reconcile on a post snapshot in a scratch dir."""
    import classify
    import reconcile
    import review

    posts = read_jsonl(posts_path)
    write_jsonl(tmp / "cache" / "normalized" / "posts.jsonl", posts)
    s = parse_dt(bstart + "T00:00:00Z")
    e = parse_dt(bend + "T23:59:59Z")
    classify.run(tmp, s, e)
    review.run(tmp, review_file, regions=regions)
    report = reconcile.run(tmp, write_state=False, regions=regions,
                           baseline=None)
    return report.get("items", [])


def resolve(workdir: Path, mode: str, window: dict, regions: list[str],
            *, custom_window: dict | None = None,
            allow_backfill: bool = False, review_file=None,
            backfill_ctx: dict | None = None) -> dict | None:
    """Resolve the trend baseline. Returns a baseline dict or None (mode none).

    Raises BaselineUnresolved when a requested baseline cannot be resolved
    locally and backfill has not been confirmed.
    """
    if mode == "none":
        return None
    if mode == "custom":
        target = custom_window or {}
        if not target.get("start") or not target.get("end"):
            raise BaselineUnresolved({"start": "", "end": ""},
                                     "custom 模式缺少 --baseline-start/--baseline-end")
    else:  # auto
        target = prev_window_for(window)
    mode_tag = mode

    # 1. history snapshot
    snap = find_history_snapshot(workdir, target, regions)
    if snap:
        snap["mode"] = mode_tag
        snap["requested_window"] = target
        return snap

    # 2. local slice (ransomware.live month files must cover every month)
    months = _months_between(target["start"], target["end"])
    covered = covered_months(workdir)
    missing = [f"{y}-{m:02d}" for (y, m) in months if (y, m) not in covered]
    posts_path = workdir / "cache" / "normalized" / "posts.jsonl"
    if not missing and posts_path.exists():
        tmp = workdir / "temp" / "baseline_slice"
        items = _items_from_posts(posts_path, target["start"], target["end"],
                                  regions, review_file, tmp)
        save_snapshot(workdir, target, regions, items, origin="slice")
        return {
            "window": dict(target), "regions": list(regions), "items": items,
            "origin": "slice", "mode": mode_tag, "requested_window": target,
        }

    reason = ("本地缺少月份数据：" + "、".join(missing)) if missing \
        else "本地没有已归一化的帖子数据"
    # 3. confirmed backfill
    if allow_backfill and backfill_ctx is not None:
        import collect
        import normalize

        sub = workdir / "cache" / "baseline_work"
        bstart = parse_dt(target["start"] + "T00:00:00Z")
        bend = parse_dt(target["end"] + "T23:59:59Z")
        collect.run(
            sub, bstart, bend, regions,
            mode=backfill_ctx.get("mode", "live"),
            fixtures=backfill_ctx.get("fixtures"),
            pages=backfill_ctx.get("pages", "auto"),
            profile=backfill_ctx.get("profile", "balanced"),
            workers=backfill_ctx.get("workers"),
            min_gap=backfill_ctx.get("min_gap"),
            max_gap=backfill_ctx.get("max_gap"),
            api_source=backfill_ctx.get("api_source", "month"),
            refresh=backfill_ctx.get("refresh", False),
            offline=backfill_ctx.get("offline", False),
            cache_ttl=backfill_ctx.get("cache_ttl"),
        )
        normalize.run(sub)
        tmp = workdir / "temp" / "baseline_backfill"
        items = _items_from_posts(
            sub / "cache" / "normalized" / "posts.jsonl",
            target["start"], target["end"], regions, review_file, tmp)
        save_snapshot(workdir, target, regions, items, origin="backfill")
        return {
            "window": dict(target), "regions": list(regions), "items": items,
            "origin": "backfill", "mode": mode_tag, "requested_window": target,
        }

    raise BaselineUnresolved(target, reason)
