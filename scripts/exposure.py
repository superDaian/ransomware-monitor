"""B-track exposure lookup (opt-in, declarative).

Reads config/sources_b.json. A source counts as configured only when every
environment variable its ``auth`` block needs is present. With no keys nothing
is sent over the network: every source is reported as not_configured together
with the env var it needs. HTTP adapters are generic and have NOT been tested
live (no keys were available at build time); ``adapter=manual`` platforms only
carry documentation notes.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import urllib.parse
from pathlib import Path

from util import UA, RateLimiter, load_json, now_utc, write_json

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent


def load_specs() -> list[dict]:
    cfg = load_json(SKILL / "config" / "sources_b.json", {}) or {}
    return [s for s in (cfg.get("sources") or []) if isinstance(s, dict)]


def _env_info(auth: dict) -> dict:
    auth = auth or {}
    if auth.get("type") == "basic":
        names = [auth.get("env_user", ""), auth.get("env_pass", "")]
    else:
        names = [auth.get("env", "")]
    names = [n for n in names if n]
    values = {n: os.environ.get(n, "") for n in names}
    configured = bool(names) and all(values.values())
    return {"names": names, "values": values, "configured": configured}


def config_status() -> list[dict]:
    out = []
    for spec in load_specs():
        st = _env_info(spec.get("auth") or {})
        out.append({
            "id": spec.get("id"),
            "name": spec.get("name"),
            "adapter": spec.get("adapter"),
            "env": st["names"],
            "configured": st["configured"],
        })
    return out


def _build_request(spec: dict, domain: str, envvals: dict) -> dict:
    req = spec.get("request") or {}
    url = (req.get("url_template") or "").replace(
        "{domain}", urllib.parse.quote(domain))
    headers = {"User-Agent": UA, "Accept": "application/json,*/*;q=0.8"}
    auth = spec.get("auth") or {}
    if auth.get("type") == "header":
        headers[auth.get("header", "")] = envvals.get(auth.get("env", ""), "")
    elif auth.get("type") == "basic":
        user = envvals.get(auth.get("env_user", ""), "")
        pwd = envvals.get(auth.get("env_pass", ""), "")
        token = base64.b64encode(f"{user}:{pwd}".encode("utf-8")).decode("ascii")
        headers["Authorization"] = f"Basic {token}"
    body = None
    if req.get("json_body") is not None:
        body = json.dumps(req["json_body"]).replace("{domain}", domain).encode("utf-8")
        headers["Content-Type"] = "application/json"
    return {
        "method": (req.get("method") or "GET").upper(),
        "url": url,
        "headers": headers,
        "body": body,
    }


def _http_request(method: str, url: str, headers: dict, body, timeout: int = 30):
    import urllib.error
    import urllib.request

    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def _rows_from_payload(spec: dict, payload) -> list:
    fmt = (spec.get("response") or {}).get("format", "json")
    if fmt != "json":
        return []
    try:
        data = (json.loads(payload) if isinstance(payload, (bytes, bytearray, str))
                else payload)
    except Exception:
        return []
    path = (spec.get("response") or {}).get("rows_path") or ""
    for part in [p for p in path.split(".") if p]:
        if isinstance(data, dict):
            data = data.get(part, [])
        else:
            return []
    if isinstance(data, list):
        return data
    return [data] if isinstance(data, dict) else []


def query_domain(spec: dict, domain: str, envvals: dict,
                 requester=None) -> tuple[list, str]:
    """Query one configured HTTP source for one domain -> (rows, error)."""
    if spec.get("adapter") != "http":
        return [], "manual"
    req = _build_request(spec, domain, envvals)
    if not req["url"]:
        return [], "config_error: request.url_template 未配置"
    requester = requester or _http_request
    try:
        code, payload = requester(req["method"], req["url"], req["headers"],
                                  req["body"], 30)
    except Exception as exc:  # noqa: BLE001
        return [], f"http_error: {exc}"
    if code not in (200, 404):
        return [], f"http_{code}"
    rows = _rows_from_payload(spec, payload)
    return [{"source": spec.get("id"), "domain": domain, "data": r}
            for r in rows], ""


def run(workdir: Path, domains: list[str] | None = None,
        requester=None) -> dict:
    specs = load_specs()
    status = config_status()
    configured_ids = set()
    active: list[dict] = []
    skipped: list[dict] = []
    for spec, st in zip(specs, status):
        sid = spec.get("id")
        if st["configured"] and spec.get("adapter") == "http":
            configured_ids.add(sid)
            active.append(spec)
        else:
            skipped.append({
                "id": sid,
                "name": spec.get("name"),
                "status": "not_configured" if not st["configured"] else "manual_only",
                "env": st["env"],
            })
    queries = sorted({(d or "").strip().lower() for d in (domains or [])
                      if (d or "").strip()})
    results: list[dict] = []
    for spec in active:
        env = _env_info(spec.get("auth") or {})["values"]
        rl = spec.get("rate_limit") or {}
        limiter = RateLimiter(min_gap=float(rl.get("min_gap_seconds", 2.0)),
                              max_gap=float(rl.get("max_gap_seconds", 3.0)))
        for domain in queries:
            limiter.acquire()
            rows, err = query_domain(spec, domain, env, requester=requester)
            results.append({"source": spec.get("id"), "domain": domain,
                            "status": err or "ok", "count": len(rows),
                            "rows": rows})
    out = {
        "generated_at": now_utc().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "configured": sorted(configured_ids),
        "skipped": skipped,
        "queries": queries,
        "results": results,
    }
    write_json(workdir / "data" / "exposure.json", out)
    if not active:
        print(f"  [B轨] 暴露核查：未配置 API Key（{len(skipped)} 个平台未启用），跳过",
              flush=True)
    else:
        print(f"  [B轨] 暴露核查：已配置 {len(active)} 个平台，查询 "
              f"{len(queries)} 个域名，结果 {len(results)} 条", flush=True)
    return out


def watchlist_domains() -> list[str]:
    cfg = load_json(SKILL / "config" / "watchlist.json", {}) or {}
    return [str(d).strip().lower() for d in (cfg.get("domains") or [])
            if str(d).strip()]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workdir", default=str(SKILL))
    ap.add_argument("--domains", default="")
    args = ap.parse_args()
    wd = Path(args.workdir)
    domains = {d.strip().lower() for d in args.domains.split(",") if d.strip()}
    domains |= set(watchlist_domains())
    report = load_json(wd / "data" / "report.json", {}) or {}
    for r in report.get("items", []) or []:
        if r.get("domain"):
            domains.add(str(r["domain"]).strip().lower())
    run(wd, domains=sorted(domains))


if __name__ == "__main__":
    main()
