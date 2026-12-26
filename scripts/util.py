"""Shared helpers: time, text normalisation, JSON IO, paced HTTP."""
from __future__ import annotations

import json
import os
import random
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from calendar import monthrange
from datetime import date, datetime, timedelta, timezone
from datetime import time as dtime
from pathlib import Path

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

CJK_RE = re.compile(r"[一-鿿]")


# ---------------------------------------------------------------- time

def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def default_workdir(skill_dir: Path) -> Path:
    """Pick a writable workdir without touching the filesystem beyond a probe.

    Order: 1) env RANSOMWARE_MONITOR_WORKDIR  2) the skill dir itself if
    writable  3) a per-user state directory (so read-only / plugin-managed
    installs on any agent still work).
    """
    env = os.environ.get("RANSOMWARE_MONITOR_WORKDIR", "").strip()
    if env:
        return Path(env).expanduser()
    try:
        with tempfile.TemporaryFile(dir=str(skill_dir)):
            return Path(skill_dir)
    except OSError:
        pass
    home = Path.home()
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(home / "AppData" / "Local")
        return Path(base) / "ransomware-monitor"
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / "ransomware-monitor"
    base = os.environ.get("XDG_STATE_HOME") or str(home / ".local" / "state")
    return Path(base) / "ransomware-monitor"


def parse_dt(value) -> datetime | None:
    """Parse ISO-ish strings; naive values are treated as UTC."""
    if not value:
        return None
    s = str(value).strip()
    if not s:
        return None
    s = s.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S",
                    "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(s, fmt)
                break
            except ValueError:
                continue
        else:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def iso_z(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _last_sunday(year: int, month: int) -> date:
    last = date(year, month, monthrange(year, month)[1])
    # weekday(): Monday=0 .. Sunday=6 -> offset back to Sunday
    return last - timedelta(days=(last.weekday() + 1) % 7)


def rome_local_to_utc(naive: datetime) -> datetime:
    """Convert Europe/Rome wall-clock time (CET/CEST) to UTC.

    Standard library only: Windows Python has no IANA tz database, so DST is
    computed with the EU rule (last Sunday of March 01:00 UTC -> last Sunday
    of October 01:00 UTC). The one ambiguous hour per year is resolved as CEST.
    """
    if naive.tzinfo is not None:
        return naive.astimezone(timezone.utc)
    dst_start = datetime.combine(_last_sunday(naive.year, 3), dtime(1, 0),
                                 tzinfo=timezone.utc)
    dst_end = datetime.combine(_last_sunday(naive.year, 10), dtime(1, 0),
                               tzinfo=timezone.utc)
    as_dst = naive.replace(tzinfo=timezone.utc) - timedelta(hours=2)
    if dst_start <= as_dst < dst_end:
        return as_dst
    return naive.replace(tzinfo=timezone.utc) - timedelta(hours=1)


def parse_eu_time(value) -> datetime | None:
    """Parse a naive Europe/Rome timestamp (e.g. RansomFeed) and return UTC."""
    if not value:
        return None
    s = str(value).strip()
    if not s:
        return None
    if s.endswith("Z") or "+" in s[10:] or "-" in s[19:]:
        return parse_dt(s)
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(s, fmt)
                break
            except ValueError:
                continue
        else:
            return None
    return rome_local_to_utc(dt)


# ---------------------------------------------------------------- text

def is_cjk(text: str) -> bool:
    return bool(CJK_RE.search(text or ""))


GROUP_ALIASES = {
    "democrew": "demo crew",
    "samplegang": "sample gang",
    "mockteam inc": "mockteam",
    "mockteaminc": "mockteam",
    "testleaks": "test leaks",
    "beta ransomware": "beta",
}

GROUP_DISPLAY = {
    "demo crew": "DemoCrew",
    "sample gang": "SampleGang",
    "mockteam": "MockTeam",
    "test leaks": "TestLeaks",
    "alpha": "AlphaLeaks",
    "beta": "BetaRansom",
}

# Scrapers and leak-site titles append noise such as "… leaks" or "… - 700+ GB".
# Strip it before dedupe, otherwise one victim is counted twice.
VICTIM_NOISE_RE = re.compile(
    r"(?:[-–—:|]\s*)?(?:leaks?|data\s+breach|breach|ransomware(?:\s+attack)?|"
    r"hacked|victims?)\s*$", re.I)
VICTIM_SIZE_RE = re.compile(
    r"(?:[-–—:|]\s*)?\d+(?:[\.,]\d+)?\s*\+?\s*"
    r"(?:gb|tb|mb|kb|files?|records?)\s*$", re.I)


def norm_group(name: str) -> str:
    s = (name or "").lower().strip()
    s = re.sub(r"\(.*?\)", "", s)
    s = re.sub(r"[^a-z0-9]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return GROUP_ALIASES.get(s, s)


def canonical_group(name: str) -> str:
    """Stable display name, so DemoCrew / democrew do not split into two groups."""
    key = norm_group(name)
    if key in GROUP_DISPLAY:
        return GROUP_DISPLAY[key]
    raw = (name or "Unknown").strip()
    return raw if raw else "Unknown"


def norm_victim(name: str) -> str:
    """Normalise a victim name for exact and fuzzy dedupe."""
    s = (name or "").lower().strip()
    s = re.sub(r"\(.*?\)", "", s)
    s = re.sub(r"[^a-z0-9一-鿿]+", " ", s)
    s = re.sub(
        r"\b(co|ltd|limited|inc|corp|corporation|llc|pte|plc|group|holdings?|"
        r"company|services?|solutions?|technologies|technology|international)\b",
        " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    # trailing noise is removed after suffix stripping: "example fm taiwan inc leaks"
    while True:
        before = s
        s = VICTIM_NOISE_RE.sub("", s)
        s = VICTIM_SIZE_RE.sub("", s)
        s = re.sub(r"\s+", " ", s).strip(" -–—:|")
        if s == before:
            break
    return s


def victim_similarity(a: str, b: str) -> float:
    """Similarity on already-normalised names, 0..1.

    Short names are compared strictly: "First Dental" and "First Dental Health"
    are different companies, so a plain containment test would over-merge.
    """
    from difflib import SequenceMatcher

    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    ratio = SequenceMatcher(None, a, b).ratio()
    ta, tb = set(a.split()), set(b.split())
    if ta and tb and (ta <= tb or tb <= ta):
        shorter = min(len(a), len(b))
        # Only trust containment for long names; "first dental" is not
        # "first dental health".
        if shorter >= 16:
            ratio = max(ratio, 0.94)
    return ratio


SOURCE_LABELS = {
    "ransomware.live": "ransomware.live",
    "ransomlook": "RansomLook",
    "ransomfeed": "RansomFeed",
    "mallory": "Mallory（佐证）",
}


def source_label(name: str) -> str:
    return SOURCE_LABELS.get(name, name)


def slugify(name: str) -> str:
    s = (name or "").lower().strip()
    s = re.sub(r"[^a-z0-9一-鿿]+", "_", s)
    return s.strip("_") or "unknown"


def human_bytes(n) -> str:
    try:
        n = float(n)
    except (TypeError, ValueError):
        return ""
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return ""


# ---------------------------------------------------------------- JSON IO

def load_json(path, default=None):
    p = Path(path)
    if not p.exists():
        return default
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def write_json(path, obj) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")


def write_jsonl(path, rows) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("w", encoding="utf-8", newline="\n") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def read_jsonl(path) -> list:
    p = Path(path)
    if not p.exists():
        return []
    out = []
    with p.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except Exception:
                    continue
    return out


# ---------------------------------------------------------------- HTTP

class FetchError(RuntimeError):
    pass


def _curl_get(url: str, timeout: int, ua: str) -> tuple[int, bytes]:
    """Fallback transport. Uses system curl; never disables TLS verification."""
    cmd = [
        "curl", "-sS", "-L", "-m", str(timeout),
        "-A", ua,
        "-H", "Accept: text/html,application/json,application/xhtml+xml,*/*;q=0.8",
        "-H", "Accept-Language: en-US,en;q=0.9",
        "-w", "\n%{http_code}", url,
    ]
    proc = subprocess.run(cmd, capture_output=True, timeout=timeout + 10)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "ignore")
        if "REVOCATION" in err.upper():
            # Windows schannel cannot reach the CRL/OCSP server; retry
            # without the revocation check only (certificate chain
            # verification stays on, never -k/--insecure).
            proc = subprocess.run(cmd[:1] + ["--ssl-no-revoke"] + cmd[1:],
                                  capture_output=True, timeout=timeout + 10)
            if proc.returncode == 0:
                err = ""
        if proc.returncode != 0:
            raise FetchError(err.strip()[:200])
    body = proc.stdout
    if b"\n" not in body:
        raise FetchError("curl produced no status line")
    payload, _, code = body.rpartition(b"\n")
    return int(code.strip() or 0), payload


# Windows schannel occasionally fails on urllib while curl succeeds. After the
# first transport failure, stick to curl for the rest of the process instead of
# paying a failed handshake on every request.
_TRANSPORT = {"mode": "auto"}


def http_get(url: str, timeout: int = 60, ua: str = UA) -> tuple[int, bytes]:
    """GET with urllib; on TLS/transport failure fall back to curl.

    Certificate verification is always on. If the local Python CA store is
    broken, curl follows the system trust store instead of disabling checks.
    """
    if _TRANSPORT["mode"] == "curl":
        return _curl_get(url, timeout, ua)
    req = urllib.request.Request(url, headers={
        "User-Agent": ua,
        "Accept": "text/html,application/json,application/xhtml+xml,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()
    except Exception:
        _TRANSPORT["mode"] = "curl"
        return _curl_get(url, timeout, ua)


def http_head(url: str, timeout: int = 30, ua: str = UA) -> int:
    """HEAD status code; falls back to curl and to GET on 405/501."""
    if _TRANSPORT["mode"] != "curl":
        req = urllib.request.Request(url, method="HEAD", headers={
            "User-Agent": ua, "Accept": "*/*",
        })
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status
        except urllib.error.HTTPError as exc:
            return exc.code
        except Exception:
            _TRANSPORT["mode"] = "curl"
    cmd = [
        "curl", "-sS", "-I", "-L", "-m", str(timeout), "-A", ua,
        "-o", os.devnull, "-w", "%{http_code}", url,
    ]
    proc = subprocess.run(cmd, capture_output=True, timeout=timeout + 10)
    try:
        return int((proc.stdout or b"0").strip() or 0)
    except ValueError:
        return 0


class RateLimiter:
    """Thread-safe global rate limiter with jitter and batch cooldown.

    Workers call acquire() and sleep until their assigned slot. Slots are
    spaced by a random gap, so concurrency hides latency without raising the
    request rate.
    """

    def __init__(self, min_gap: float = 4, max_gap: float = 7,
                 cooldown_every: int = 0, cooldown: float = 0,
                 penalty: float = 120):
        self.min_gap = min_gap
        self.max_gap = max_gap
        self.cooldown_every = cooldown_every
        self.cooldown = cooldown
        self.penalty = penalty
        self._lock = threading.Lock()
        self._next = 0.0
        self._count = 0

    def acquire(self) -> None:
        with self._lock:
            now = time.monotonic()
            start = max(now, self._next)
            self._count += 1
            gap = random.uniform(self.min_gap, self.max_gap)
            if self.cooldown_every and self._count % self.cooldown_every == 0:
                gap += self.cooldown
            self._next = start + gap
            wait = start - now
        if wait > 0:
            time.sleep(wait)

    def penalize(self, seconds: float | None = None) -> None:
        seconds = self.penalty if seconds is None else seconds
        with self._lock:
            self._next = max(self._next, time.monotonic() + seconds)


class Pacer:
    """Single-host pacing with jitter, batch cooldown and 429 handling."""

    def __init__(self, min_gap: float = 15, max_gap: float = 30,
                 cooldown_every: int = 10, cooldown: float = 60):
        self.min_gap = min_gap
        self.max_gap = max_gap
        self.cooldown_every = cooldown_every
        self.cooldown = cooldown
        self.count = 0
        self.last = 0.0
        self.log: list[str] = []

    def wait(self) -> None:
        gap = random.uniform(self.min_gap, self.max_gap)
        elapsed = time.monotonic() - self.last
        if elapsed < gap:
            time.sleep(gap - elapsed)
        self.count += 1
        if self.cooldown_every and self.count % self.cooldown_every == 0:
            time.sleep(self.cooldown)
        self.last = time.monotonic()

    def on_status(self, code: int) -> bool:
        """Return True when the caller should retry once."""
        if code in (429, 403, 503):
            msg = f"rate limited ({code}), cooling 120s"
            self.log.append(msg)
            print("  " + msg, flush=True)
            time.sleep(120)
            return True
        return False
