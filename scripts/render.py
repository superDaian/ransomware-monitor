"""Render the self-contained HTML report from data/report.json.

Layout: hero -> run parameters block -> stat cards -> callout -> TOC ->
region overview (four buckets + total, sector x region matrix) -> enabled
sources status -> trend analysis -> one section per selected region bucket ->
dedupe & review audit -> group table -> method -> footer.
No external assets; the CSS lives in templates/report.css and is inlined.
"""
from __future__ import annotations

import argparse
import html
import urllib.parse
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from util import (load_json, norm_group, parse_dt, read_jsonl, source_label)

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent

REGION_CLASS = {"CN": "cn", "HK": "hk", "MO": "mo", "TW": "tw"}
ALL_BUCKETS = ("CN", "HK", "MO", "TW")
STATUS_LABEL = {
    "published": "已公开",
    "pending": "待公开",
    "expired": "截止已过",
    "listed": "已挂出",
    "unverified": "待核实",
}
GRADE_LABEL = {
    "A": "企业已确认",
    "B": "双源可核",
    "C": "单源声明",
    "D": "待核实",
}
ORIGIN_LABEL = {
    "history": "历史快照",
    "slice": "本地数据切片",
    "backfill": "补抓上期",
}
CATALOG_SOURCE = {
    "ransomware_live": "ransomware.live",
    "ransomlook": "ransomlook",
    "ransomfeed": "ransomfeed",
    "mallory": "mallory",
}
BJ = timezone(timedelta(hours=8))


def esc(value) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def clean_desc(text: str, limit: int = 480) -> str:
    """Strip markdown scaffolding and source mojibake so cards stay readable."""
    import re
    s = text or ""
    s = re.sub(r"^#{1,6}\s*", "", s, flags=re.M)
    s = re.sub(r"\*\*|__", "", s)
    s = re.sub(r"^\s*\|.*\|\s*$", "", s, flags=re.M)
    s = re.sub(r"^\s*[-*]\s+", "• ", s, flags=re.M)
    s = s.replace("�", "").replace("​", "")
    s = re.sub(r"[ \t]{2,}", " ", s)
    s = re.sub(r"\n{3,}", "\n\n", s).strip()
    if len(s) > limit:
        s = s[:limit].rstrip() + "…"
    return s


def fmt_date(value) -> str:
    dt = parse_dt(value)
    return dt.strftime("%Y-%m-%d %H:%M UTC") if dt else "—"


def fmt_bj(value) -> str:
    dt = parse_dt(value)
    if not dt:
        return "—"
    return dt.astimezone(BJ).strftime("%Y-%m-%d %H:%M")


def window_text(window: dict) -> tuple[str, str]:
    """Return (UTC range, Beijing range) labels for the UTC date window."""
    s = window.get("start") or ""
    e = window.get("end") or ""
    utc = f"UTC {s} 00:00 → {e} 23:59"
    sdt = parse_dt(f"{s}T00:00:00Z") if s else None
    edt = parse_dt(f"{e}T23:59:59Z") if e else None
    bj = (f"北京时间 {sdt.astimezone(BJ):%Y-%m-%d %H:%M} → "
          f"{edt.astimezone(BJ):%Y-%m-%d %H:%M}") if sdt and edt else "—"
    return utc, bj


def sector_label(sectors: dict, key: str) -> tuple[str, str]:
    icon, label = sectors.get("labels", {}).get(key, ["📁", "其他"])
    return icon, label


def status_badge(rec: dict) -> str:
    st = rec.get("status", "unverified")
    label = STATUS_LABEL.get(st, st)
    deadline = rec.get("deadline")
    if st == "pending" and deadline:
        label = f"待公开 · {fmt_date(deadline)[5:16]}"
    cls = {"published": "live", "pending": "pending",
           "expired": "expired", "listed": "listed"}.get(st, "")
    return f'<span class="badge {cls}">{esc(label)}</span>'


def victim_title(rec: dict) -> str:
    """Bilingual title: Chinese name (+ 「音译」 badge when transliterated)
    first, English kept for cross-reference."""
    zh = (rec.get("zh") or {})
    zh_name = zh.get("display")
    badge = zh.get("badge")
    name_en = esc(rec.get("victim", "Unknown"))
    if zh_name:
        badge_html = (
            f'<span class="zh-badge translit" title="音译或推断名称，非官方工商名称">'
            f'{esc(badge)}</span>' if badge else "")
        return (f'<h3><span class="zh-name">{esc(zh_name)}</span>{badge_html}'
                f'<span class="en-name">{name_en}</span></h3>')
    return (f'<h3><span class="en-name">{name_en}</span>'
            f'<span class="zh-pending">待音译</span></h3>')


def zh_block(rec: dict, desc_html: str) -> str:
    zh = (rec.get("zh") or {})
    summary = zh.get("summary")
    if not summary:
        return f'<p class="desc">{desc_html}</p>'
    tags = "".join(f'<span class="dtag">{esc(t)}</span>'
                   for t in (zh.get("data_types") or []))
    tags_html = f'<div class="dtags">{tags}</div>' if tags else ""
    orig = (f'<details class="orig"><summary>原始声明（英文）</summary>'
            f'<p class="desc">{desc_html}</p></details>' if desc_html else "")
    return (f'<div class="zh-box"><div class="zh-label">中文提要 · 自动生成</div>'
            f'<p>{esc(summary)}</p>{tags_html}</div>{orig}')


def credibility(rec: dict) -> tuple[str, str]:
    """Grade shown on the card and in the overview table.

    A is reserved for company/regulator-confirmed cases (a `confirmed` field,
    set by review decisions or a future enricher). The pipeline itself cannot
    prove a breach, so its best grade is B.
    """
    if rec.get("confirmed"):
        return "A", GRADE_LABEL["A"]
    sources = len(rec.get("sources") or [rec.get("source")])
    conf = rec.get("confidence", 0)
    if sources >= 2 and conf >= 3:
        return "B", GRADE_LABEL["B"]
    if conf >= 2:
        return "C", GRADE_LABEL["C"]
    return "D", GRADE_LABEL["D"]


def card(rec: dict, regions: dict, sectors: dict, groups_cfg: dict,
         new_ids: set) -> str:
    region = rec.get("region_bucket", "unknown")
    region_label = regions.get("bucket_labels", {}).get(region, region)
    rclass = REGION_CLASS.get(region, "")
    group = rec.get("group", "Unknown")
    gcfg = groups_cfg.get(norm_group(group), {})
    rl_slug = gcfg.get("rl_slug") or norm_group(group).replace(" ", "")
    sector_key = rec.get("sector_norm", "other")
    _, sector_text = sector_label(sectors, sector_key)
    grade, grade_text = credibility(rec)

    badges = [f'<span class="badge {rclass}">{esc(region_label)}</span>',
              f'<span class="badge group">{esc(group)}</span>',
              status_badge(rec),
              f'<span class="grade g{grade}" title="{esc(grade_text)}">{grade}</span>']
    if rec.get("id") in new_ids:
        badges.insert(0, '<span class="badge new">NEW</span>')

    raw_sector = rec.get("sector_raw") or ""
    sector_display = (f"{sector_text} · {raw_sector}" if raw_sector else sector_text)
    metas = [("行业", sector_display),
             ("发现时间", fmt_date(rec.get("discovered_at"))),
             ("公开截止", fmt_date(rec.get("deadline")) if rec.get("deadline") else "—"),
             ("数据量", rec.get("data_size") or "未披露")]
    if rec.get("domain"):
        metas.append(("域名", rec["domain"]))
    if rec.get("aliases"):
        metas.append(("别名", " / ".join(rec["aliases"])))
    if rec.get("region_source") in ("review", "override"):
        metas.append(("地区来源", "人工复核" if rec["region_source"] == "review" else "人工规则"))
    meta_html = "".join(
        f'<div><div class="k">{esc(k)}</div><div class="v mono">{esc(v)}</div></div>'
        if k == "域名" else
        f'<div><div class="k">{esc(k)}</div><div class="v">{esc(v)}</div></div>'
        for k, v in metas)

    desc = clean_desc(rec.get("description") or "")
    desc_html = esc(desc).replace("\n", "<br>") if desc else "未提供描述。"

    chips = []
    sources = rec.get("sources") or []
    labels = [source_label(s) for s in sources]
    if len(sources) >= 2:
        chips.append(f'<span class="chip">双源交叉 <b>{esc(" + ".join(labels))}</b></span>')
    elif len(sources) == 1:
        chips.append(f'<span class="chip amber">单源 <b>{esc(labels[0])}</b></span>')
    else:
        chips.append('<span class="chip amber">单源 <b>未交叉</b></span>')
    if rec.get("evidence"):
        ev_text = "、".join(esc(e.get("breach") or e.get("victim") or "")
                           for e in rec["evidence"][:3])
        chips.append(f'<span class="chip">Mallory 佐证 <b>{ev_text}</b></span>')
    if "has_pii_claim" in (rec.get("flags") or []):
        chips.append('<span class="chip red">涉个人 PII 声明 <b>是</b></span>')
    if rec.get("review_action") == "region":
        chips.append('<span class="chip">地区经复核修正</span>')
    if rec.get("deadline"):
        chips.append(f'<span class="chip amber">截止 <b>{esc(fmt_date(rec["deadline"]))}</b></span>')
    if rec.get("onion_url"):
        chips.append('<span class="chip">DLS 原帖 <b>有</b></span>')
    chips_html = f'<div class="exposure">{"".join(chips)}</div>'

    links = []
    if rec.get("detail_url"):
        links.append(f'<a href="{esc(rec["detail_url"])}" target="_blank" rel="noopener">📄 详情页</a>')
    if rec.get("screenshot_url"):
        links.append(f'<a href="{esc(rec["screenshot_url"])}" target="_blank" rel="noopener">🖼 泄露页截图</a>')
    links.append(f'<a href="https://www.ransomware.live/group/{esc(rl_slug)}" target="_blank" rel="noopener">📊 组织页 · ransomware.live</a>')
    links.append(f'<a href="https://www.ransomlook.io/group/{esc(urllib.parse.quote(group))}" target="_blank" rel="noopener">👥 组织页 · RansomLook</a>')
    if rec.get("domain") and "." in rec["domain"]:
        links.append(f'<a class="ghost" href="https://{esc(rec["domain"])}" target="_blank" rel="noopener">🌐 企业官网</a>')
    links_html = f'<div class="links">{"".join(links)}</div>'

    onion = rec.get("onion_url") or ""
    onion_html = (f'<div class="onion"><span class="tag">TOR</span>{esc(onion)}</div>'
                  if onion else "")

    return f"""
  <div class="card">
    <div class="card-top">
      {victim_title(rec)}
      {''.join(badges)}
    </div>
    <div class="meta">{meta_html}</div>
    {zh_block(rec, desc_html)}
    {chips_html}
    {links_html}
    {onion_html}
  </div>"""


def params_block(report: dict, regions: dict, selected: list[str]) -> str:
    params = report.get("params") or {}
    window = params.get("window") or report.get("window") or {}
    utc, bj = window_text(window)
    bl = params.get("baseline")
    if not bl or bl.get("mode") == "none" or not bl.get("window"):
        baseline_text = "不对比"
    else:
        mode_label = "自动（紧邻等长上期）" if bl.get("mode") == "auto" else "指定区间"
        origin = ORIGIN_LABEL.get(bl.get("origin"), bl.get("origin") or "—")
        bw = bl.get("window") or {}
        baseline_text = (f"{mode_label} {bw.get('start', '')}~{bw.get('end', '')}"
                         f" · 来源：{origin} · 上期 {bl.get('count', 0)} 条")
    labels = regions.get("bucket_labels", {})
    region_text = "、".join(labels.get(k, k) for k in selected)
    all4 = selected == list(ALL_BUCKETS)
    if all4:
        region_text += "（全部 · 中国区）"
    confirmed_at = params.get("confirmed_at") or "—"
    gen = fmt_date(report.get("generated_at"))
    rows = [
        ("统计窗口", f"{esc(utc)}（{esc(bj)}）"),
        ("对比基线", esc(baseline_text)),
        ("所选地区", esc(region_text)),
        ("参数确认时间", esc(confirmed_at)),
        ("报告生成时间", esc(gen)),
    ]
    kv = "".join(
        f'<div class="param"><div class="k">{esc(k)}</div><div class="v">{v}</div></div>'
        for k, v in rows)
    return f"""
<section id="params-sec">
  <div class="sec-head"><span class="icon">🧾</span><h2>本次参数</h2>
    <span class="count">由用户确认后执行</span></div>
  <div class="params-grid">{kv}</div>
</section>"""


def sources_block(report: dict, catalog: dict) -> str:
    """Only ENABLED sources are listed here; disabled ones live in SKILL.md."""
    items = report.get("items", []) or []
    rows = []
    for entry in catalog.get("items", []) or []:
        if entry.get("status") != "enabled":
            continue
        sid = CATALOG_SOURCE.get(entry.get("id"), entry.get("id"))
        n = sum(1 for r in items if sid in (r.get("sources") or []))
        note = "仅作已有条目的佐证，不新增条目、不改地区" if sid == "mallory" else "受害者声明元数据"
        rows.append(
            f"<tr><td><b>{esc(entry.get('display', sid))}</b></td>"
            f"<td>{esc(entry.get('role_label', ''))}</td>"
            f"<td class=\"num\">{n}</td><td>{esc(note)}</td></tr>")
    return f"""
<section id="sources">
  <div class="sec-head"><span class="icon">📡</span><h2>数据源状态</h2>
    <span class="count">本期启用</span></div>
  <div class="table-wrap"><table>
    <thead><tr><th>来源</th><th>角色</th><th class="num">涉及条目</th><th>说明</th></tr></thead>
    <tbody>{''.join(rows)}</tbody></table></div>
</section>"""


def region_table(items: list, regions: dict, sectors: dict,
                 selected: list[str]) -> str:
    labels = regions.get("bucket_labels", {})
    by_region = defaultdict(list)
    for rec in items:
        by_region[rec.get("region_bucket")].append(rec)
    total = len(items) or 1
    rows = []
    for key in selected:
        bucket = by_region.get(key, [])
        sector_counts = Counter(r.get("sector_norm") for r in bucket).most_common(2)
        sector_text = "、".join(
            f"{sector_label(sectors, k)[1]}（{n}）" for k, n in sector_counts) or "—"
        group = Counter(r.get("group") for r in bucket).most_common(2)
        group_text = "、".join(f"{g}（{n}）" for g, n in group) or "—"
        share = f"{len(bucket) / total * 100:.0f}%" if items else "—"
        rows.append(
            f"<tr><td><b>{esc(labels.get(key, key))}</b></td>"
            f"<td class=\"num\">{len(bucket)}</td><td class=\"num\">{share}</td>"
            f"<td>{esc(sector_text)}</td><td>{esc(group_text)}</td></tr>")
    all_sectors = Counter(r.get("sector_norm") for r in items).most_common(2)
    all_sector_text = "、".join(
        f"{sector_label(sectors, k)[1]}（{n}）" for k, n in all_sectors) or "—"
    all_groups = Counter(r.get("group") for r in items).most_common(2)
    all_group_text = "、".join(f"{g}（{n}）" for g, n in all_groups) or "—"
    total_label = "中国区合计" if selected == list(ALL_BUCKETS) else "合计"
    rows.append(
        f"<tr class=\"total-row\"><td><b>{total_label}</b></td>"
        f"<td class=\"num\"><b>{len(items)}</b></td>"
        f"<td class=\"num\">{('100%' if items else '—')}</td>"
        f"<td>{esc(all_sector_text)}</td><td>{esc(all_group_text)}</td></tr>")
    return (
        '<div class="table-wrap"><table>'
        '<thead><tr><th>地区</th><th class="num">条目</th><th class="num">占比</th>'
        '<th>主要行业</th><th>主要组织</th></tr></thead><tbody>'
        + "".join(rows) + "</tbody></table></div>")


def sector_region_matrix(items: list, regions: dict, sectors: dict,
                         selected: list[str]) -> str:
    """Industry x region matrix: four buckets side by side plus a total."""
    labels = regions.get("bucket_labels", {})
    counts = Counter((r.get("sector_norm"), r.get("region_bucket")) for r in items)
    head = "".join(f'<th class="num">{esc(labels.get(k, k))}</th>' for k in selected)
    total_label = "中国区合计" if selected == list(ALL_BUCKETS) else "合计"
    rows = []
    for key in sectors.get("order", []):
        row_total = sum(counts.get((key, b), 0) for b in selected)
        if not row_total and key != "other":
            continue
        if key == "other" and not row_total:
            continue
        _, label = sector_label(sectors, key)
        cells = "".join(
            f'<td class="num">{counts.get((key, b), 0)}</td>' for b in selected)
        rows.append(
            f"<tr><td>{esc(label)}</td>{cells}"
            f"<td class=\"num\"><b>{row_total}</b></td></tr>")
    if not rows:
        rows.append(f'<tr><td colspan="{len(selected) + 2}">—</td></tr>')
    else:
        cells = "".join(
            f'<td class="num"><b>{sum(1 for r in items if r.get("region_bucket") == b)}</b></td>'
            for b in selected)
        rows.append(
            f"<tr class=\"total-row\"><td><b>{total_label}</b></td>{cells}"
            f"<td class=\"num\"><b>{len(items)}</b></td></tr>")
    return (
        '<div class="table-wrap"><table><thead><tr><th>行业</th>'
        + head + f'<th class="num">{total_label}</th></tr></thead><tbody>'
        + "".join(rows) + "</tbody></table></div>")


def group_table(items: list, groups_cfg: dict) -> str:
    by_group = defaultdict(list)
    for rec in items:
        by_group[rec.get("group", "Unknown")].append(rec.get("victim", ""))
    rows = []
    for group, victims in sorted(by_group.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        cfg = groups_cfg.get(norm_group(group), {})
        rows.append(
            f"<tr><td><b>{esc(group)}</b>"
            f"<span class=\"sub\">n={len(victims)}</span></td>"
            f"<td>{esc(cfg.get('type', '未标注'))}</td>"
            f"<td>{esc('、'.join(victims))}</td></tr>")
    return (
        '<div class="table-wrap"><table><thead><tr>'
        '<th>组织</th><th>类型 / 特征</th><th>本批受害者</th>'
        '</tr></thead><tbody>' + "".join(rows) + '</tbody></table></div>')


def _diff_cell(current: int, previous) -> str:
    if previous is None:
        return '<span class="delta-flat">—</span>'
    diff = current - previous
    if diff == 0:
        return '<span class="delta-flat">持平</span>'
    cls = "delta-up" if diff > 0 else "delta-down"
    return f'<span class="{cls}">{diff:+d}</span>'


def trend_section(report: dict, sectors: dict, regions: dict,
                  selected: list[str]) -> str:
    t = report.get("trends") or {}
    if not t:
        return ""
    total = t.get("total", 0)
    prev_total = t.get("previous_total")
    weekly = t.get("weekly") or []
    peak = max((b.get("count", 0) for b in weekly), default=0) or 1
    wk_rows = "".join(
        f'<div class="wk-row"><span>{esc(b.get("label", ""))}</span>'
        f'<span class="wk-track"><span class="wk-fill" '
        f'style="width:{b.get("count", 0) / peak * 100:.0f}%"></span></span>'
        f'<span class="wk-v">{b.get("count", 0)}</span></div>'
        for b in weekly)

    insights = "".join(f"<li>{esc(x)}</li>" for x in (t.get("insights") or []))

    region_rows = []
    prev_regions = t.get("prev_regions") or {}
    for key in selected:
        cur = (t.get("regions") or {}).get(key, 0)
        before = prev_regions.get(key) if prev_regions else None
        region_rows.append(
            f"<tr><td>{esc(regions.get('bucket_labels', {}).get(key, key))}</td>"
            f"<td class=\"num\">{cur}</td>"
            f"<td class=\"num\">{'—' if before is None else before}</td>"
            f"<td class=\"num\">{_diff_cell(cur, before)}</td></tr>")
    prev_all = prev_total if t.get("has_baseline") else None
    total_label = "中国区合计" if selected == list(ALL_BUCKETS) else "合计"
    region_rows.append(
        f"<tr class=\"total-row\"><td><b>{total_label}</b></td>"
        f"<td class=\"num\"><b>{total}</b></td>"
        f"<td class=\"num\">{'—' if prev_all is None else prev_all}</td>"
        f"<td class=\"num\">{_diff_cell(total, prev_all)}</td></tr>")

    group_rows = []
    for row in (t.get("group_rows") or [])[:8]:
        group_rows.append(
            f"<tr><td>{esc(row.get('key', ''))}</td>"
            f"<td class=\"num\">{row.get('current', 0)}</td>"
            f"<td class=\"num\">{'—' if row.get('previous') is None else row.get('previous')}</td>"
            f"<td class=\"num\">{_diff_cell(row.get('current', 0), row.get('previous'))}</td></tr>")

    sector_rows = []
    for row in (t.get("sector_rows") or [])[:6]:
        label = sector_label(sectors, row.get("key", ""))[1]
        sector_rows.append(
            f"<tr><td>{esc(label)}</td>"
            f"<td class=\"num\">{row.get('current', 0)}</td>"
            f"<td class=\"num\">{'—' if row.get('previous') is None else row.get('previous')}</td>"
            f"<td class=\"num\">{_diff_cell(row.get('current', 0), row.get('previous'))}</td></tr>")

    prev_label = "无上期基线"
    pw = t.get("prev_window") or {}
    if pw.get("start") and pw.get("end"):
        prev_label = f"上期 {pw['start']}~{pw['end']}"

    return f"""
<section id="trend">
  <div class="sec-head"><span class="icon">📈</span><h2>趋势分析</h2>
    <span class="count">{esc(prev_label)}</span></div>
  <div class="stats trend-stats">
    <div class="stat danger"><div class="n">{total}</div><div class="l">本周期条目</div></div>
    <div class="stat"><div class="n">{'—' if prev_total is None else prev_total}</div><div class="l">上期条目</div></div>
    <div class="stat warn"><div class="n">{_diff_cell(total, prev_total) if prev_total is not None else '—'}</div><div class="l">环比变化</div></div>
    <div class="stat ok"><div class="n">{len(t.get('new_groups') or []) if prev_total is not None else '—'}</div><div class="l">本期新出现团伙</div></div>
  </div>
  <div class="grid2" style="margin-top:13px">
    <div class="panel">
      <h3>按周披露节奏</h3>
      {wk_rows or '<p class="desc">窗口过短，暂无周度分布。</p>'}
    </div>
    <div class="panel">
      <h3>关键判断</h3>
      <ul class="insights">{insights or '<li>暂无足够数据生成判断。</li>'}</ul>
    </div>
  </div>
  <h3 style="margin-top:18px">地区对比</h3>
  <div class="table-wrap"><table>
    <thead><tr><th>地区</th><th class="num">本期</th><th class="num">上期</th><th class="num">变化</th></tr></thead>
    <tbody>{''.join(region_rows)}</tbody></table></div>
  <div class="grid2" style="margin-top:18px">
    <div>
      <h3>团伙活跃度</h3>
      <div class="table-wrap"><table>
        <thead><tr><th>组织</th><th class="num">本期</th><th class="num">上期</th><th class="num">变化</th></tr></thead>
        <tbody>{''.join(group_rows) or '<tr><td colspan="4">—</td></tr>'}</tbody></table></div>
    </div>
    <div>
      <h3>行业结构</h3>
      <div class="table-wrap"><table>
        <thead><tr><th>行业</th><th class="num">本期</th><th class="num">上期</th><th class="num">变化</th></tr></thead>
        <tbody>{''.join(sector_rows) or '<tr><td colspan="4">—</td></tr>'}</tbody></table></div>
    </div>
  </div>
</section>"""


def dedupe_section(report: dict, excluded: list[dict]) -> str:
    dd = report.get("dedupe", {}) or {}
    log = dd.get("log", []) or []
    # aggregate per kept entity: one row per cluster, not one per merged post
    clusters: dict[str, dict] = {}
    for entry in log:
        key = entry.get("kept_id") or entry.get("kept", "")
        item = clusters.setdefault(key, {
            "kept": entry.get("kept", ""),
            "kept_sources": set(entry.get("kept_sources") or []),
            "merged_sources": set(),
            "group": entry.get("group", ""),
            "reasons": set(),
            "similarity": None,
            "count": 0,
        })
        item["count"] += 1
        item["merged_sources"] |= set(entry.get("merged_sources") or [])
        item["reasons"].add(entry.get("reason", ""))
        item["kept_sources"] |= set(entry.get("kept_sources") or [])
        if isinstance(entry.get("similarity"), (int, float)):
            item["similarity"] = entry["similarity"]

    rows = []
    for item in list(clusters.values())[:14]:
        sim = item["similarity"]
        sim_text = f"{sim:.2f}" if isinstance(sim, (int, float)) else "—"
        rows.append(
            f"<tr><td>{esc(item['kept'])}"
            f"<span class=\"sub\">{esc('+'.join(sorted(item['kept_sources'])) or '—')}</span></td>"
            f"<td class=\"num\">{item['count']}</td>"
            f"<td>{esc('+'.join(sorted(item['merged_sources'])) or '—')}</td>"
            f"<td>{esc(item['group'])}</td>"
            f"<td>{esc(' / '.join(sorted(r for r in item['reasons'] if r)))}</td>"
            f"<td class=\"num\">{esc(sim_text)}</td></tr>")
    merge_table = (
        '<div class="table-wrap"><table><thead><tr>'
        '<th>保留主体</th><th class="num">合并条数</th><th>被合并方来源</th>'
        '<th>组织</th><th>依据</th><th class="num">相似度</th>'
        '</tr></thead><tbody>' + "".join(rows) + '</tbody></table></div>'
        if rows else '<p class="desc">本窗口没有发生合并。</p>')

    review = report.get("review", {}) or {}
    applied = review.get("applied", []) or []
    rev_rows = []
    for entry in applied[:14]:
        rev_rows.append(
            f"<tr><td>{esc(entry.get('victim', ''))}</td>"
            f"<td>{esc(entry.get('action', ''))}</td>"
            f"<td>{esc(entry.get('set_region', ''))}</td>"
            f"<td>{esc(entry.get('reason', ''))}</td>"
            f"<td class=\"num\">{esc(entry.get('affected', 1))}</td>"
            f"<td class=\"num\">{esc(entry.get('reviewed_at', ''))}</td></tr>")
    review_table = (
        '<div class="table-wrap"><table><thead><tr>'
        '<th>主体</th><th>动作</th><th>地区</th><th>理由</th>'
        '<th class="num">影响</th><th class="num">复核日</th>'
        '</tr></thead><tbody>' + "".join(rev_rows) + '</tbody></table></div>'
        if rev_rows else '<p class="desc">config/review.json 中暂无生效决定。</p>')

    excluded_reasons = Counter(e.get("exclude_reason", "") for e in excluded)
    excluded_html = "".join(
        f"<li>{esc(reason)}（{n} 条）</li>" for reason, n in excluded_reasons.items()
        if reason)

    return f"""
<section id="dedupe">
  <div class="sec-head"><span class="icon">🧹</span><h2>去重与人工复核</h2>
    <span class="count">输入 {dd.get('input', 0)} → 输出 {dd.get('output', 0)}</span></div>
  <div class="grid2">
    <div class="panel">
      <h3>逐条去重</h3>
      <div class="kv"><b>进入去重</b><span>{dd.get('input', 0)} 条（全部地区）</span></div>
      <div class="kv"><b>合并记录</b><span>{dd.get('merged', 0)} 组主体（{dd.get('merged_posts', 0)} 条帖子）</span></div>
      <div class="kv"><b>规则</b><span>精确名 → 名称相似度 ≥ 0.90 → 同域名 → 匿名转实名</span></div>
      <p class="desc">每条合并都写入 <code>data/dedupe.json</code>，保留双方 ID、来源与依据，
      便于回溯“为什么少了一条”。全量合并 {dd.get('total_merged', dd.get('merged', 0))} 条帖子，
      其中 {dd.get('merged_posts', 0)} 条落在所选地区范围内。</p>
    </div>
    <div class="panel">
      <h3>人工复核</h3>
      <div class="kv"><b>待复核队列</b><span>{review.get('queue', 0)} 条</span></div>
      <div class="kv"><b>生效决定</b><span>{len(applied)} 条（排除 {review.get('excluded', 0)}，改地区 {review.get('region_fixed', 0)}）</span></div>
      <div class="kv"><b>决定文件</b><span>config/review.json</span></div>
      <p class="desc">队列按“国家字段冲突 / 仅关键词命中 / 名称打码 / 无描述 / 单源”打分排序，
      写入 <code>data/review_queue.csv</code>。</p>
    </div>
  </div>
  <h3 style="margin-top:18px">合并明细</h3>
  {merge_table}
  <h3 style="margin-top:18px">复核决定</h3>
  {review_table}
  {('<h3 style="margin-top:18px">规则排除</h3><ul class="desc">' + excluded_html + '</ul>') if excluded_html else ''}
</section>"""


def method_section() -> str:
    return """
<section id="method">
  <div class="sec-head"><span class="icon">🔍</span><h2>方法与口径</h2>
    <span class="count">多源交叉 · 限速采集 · 分层缓存</span></div>
  <div class="method">
    <div class="box"><h3>① 采集</h3>
      <p>ransomware.live 月度/国家接口、RansomLook 组织页、RansomFeed 国家接口并行采集（各主机独立限速：
      ransomware.live 65 秒/请求，RansomFeed 5 次/60 秒）；Mallory 公开页仅作辅助佐证。
      成功且校验通过的响应缓存 30 分钟，同窗口复跑不联网；失败响应标记 stale 并强制重抓。</p>
      <ul><li>不访问 .onion，不下载样本</li><li>页面过小或非列表 JSON 视为抓取失败</li></ul>
    </div>
    <div class="box"><h3>② 地区判定</h3>
      <p>人工规则 overrides → 来源 country 字段 → 域名 TLD → 描述关键词，逐级降权；
      判定来源写入 <code>region_source</code>，供复核阶段打分。四地区桶（中国大陆/中国香港/中国澳门/台湾地区）各自独立统计。</p>
      <ul><li>只看描述前 400 字符，避免“客户分布”误伤</li><li>HK/MO/TW 词优先于通用中国关键词</li></ul>
    </div>
    <div class="box"><h3>③ 去重与汉化</h3>
      <p>精确名 → 相似度 ≥ 0.90 → 同域名 → 匿名编号转实名；合并保留信息更全的一条，
      并合并 sources / aliases / 状态。企业中文名核实优先；未核实到的以普通话拼音音译并标注「音译」徽标。</p>
      <ul><li>“… leaks”“… - 700+ GB”等标题噪声先归一化</li><li>同组不同公司不做包含式合并</li></ul>
    </div>
    <div class="box"><h3>④ 复核与渲染</h3>
      <p>高风险条目进入 review 队列；<code>config/review.json</code> 的决定在渲染前生效，
      每条必须带理由与日期，并原样展示在本页。趋势基线按用户确认的窗口解析（历史快照 / 本地切片 / 补抓）。</p>
      <ul><li>自包含 HTML，可离线打开与打印</li><li>所有条目均为团伙声明，除 A 级外未经确认</li></ul>
    </div>
  </div>
</section>"""


def _selected_buckets(report: dict) -> list[str]:
    cand = (report.get("params") or {}).get("regions") or report.get("regions") \
        or list(ALL_BUCKETS)
    picked = [k for k in ALL_BUCKETS if k in set(cand)]
    return picked or list(ALL_BUCKETS)


def run(workdir: Path, out: Path) -> Path:
    report = load_json(workdir / "data" / "report.json", {}) or {}
    regions = load_json(SKILL / "config" / "regions.json", {}) or {}
    sectors = load_json(SKILL / "config" / "sectors.json", {}) or {}
    groups_cfg = load_json(SKILL / "config" / "groups.json", {}) or {}
    catalog = load_json(SKILL / "config" / "sources_catalog.json", {}) or {}
    excluded = read_jsonl(workdir / "cache" / "classified" / "excluded.jsonl")
    css = (SKILL / "templates" / "report.css").read_text(encoding="utf-8")
    window = report.get("window", {})
    selected = _selected_buckets(report)
    items = [r for r in report.get("items", [])
             if r.get("region_bucket") in selected]
    if not window.get("start") and items:
        dates = [parse_dt(r.get("discovered_at")) for r in items]
        dates = [d for d in dates if d]
        if dates:
            window = {"start": min(dates).strftime("%Y-%m-%d"),
                      "end": max(dates).strftime("%Y-%m-%d")}
    new_ids = set(report.get("delta", {}).get("new", []))
    labels = regions.get("bucket_labels", {})
    all_labels = [labels.get(k, k) for k in ALL_BUCKETS]

    counts = Counter(r.get("region_bucket") for r in items)
    groups = {r.get("group") for r in items}
    dual = sum(1 for r in items if len(r.get("sources") or []) >= 2)
    pending = [r for r in items if r.get("status") == "pending"]
    top_group = Counter(r.get("group") for r in items).most_common(1)
    top_text = (f"{top_group[0][0]}（{top_group[0][1]} 条）" if top_group else "—")

    trends = report.get("trends", {}) or {}
    prev_total = trends.get("previous_total")
    compare = ""
    if prev_total is not None:
        diff = len(items) - prev_total
        if diff == 0:
            compare = "，与上期持平"
        else:
            compare = f"，较上期{'增加' if diff > 0 else '减少'} {abs(diff)} 条"
    counts_text = "、".join(f"{labels.get(k, k)} {counts.get(k, 0)} 条"
                           for k in selected)
    callout = (
        f"<b>本窗口要点：</b>共 {len(items)} 条公开记录{compare}，其中 {counts_text}；"
        f"{len(pending)} 条处于待公开状态，{dual} 条获得双源交叉。"
        f"出现最多的组织是 {esc(top_text)}。所有条目均为团伙单方面声明，未经企业确认。")

    # one independent section per selected region bucket
    sector_order = {k: i for i, k in enumerate(sectors.get("order", []))}
    sections = []
    for key in selected:
        bucket = [r for r in items if r.get("region_bucket") == key]
        bucket.sort(key=lambda r: (
            sector_order.get(r.get("sector_norm", "other"), 99),
            -(parse_dt(r.get("discovered_at")) or datetime.min.replace(tzinfo=timezone.utc)).timestamp()))
        label = labels.get(key, key)
        if bucket:
            body = "".join(card(r, regions, sectors, groups_cfg, new_ids) for r in bucket)
        else:
            body = '<p class="desc">本窗口该地区无条目。</p>'
        sections.append(
            f'<section id="region-{key.lower()}"><div class="sec-head"><span class="icon">📍</span>'
            f'<h2>{esc(label)}</h2><span class="count">{len(bucket)} 条</span></div>{body}</section>')

    toc = ('<a href="#overview">地区概览</a><a href="#sources">数据源</a><a href="#trend">趋势分析</a>'
           + "".join(f'<a href="#region-{k.lower()}">{esc(labels.get(k, k))}</a>' for k in selected)
           + '<a href="#dedupe">去重与复核</a><a href="#groups">组织速览</a><a href="#method">方法与口径</a>')

    all4 = selected == list(ALL_BUCKETS)
    scope = "中国区" if all4 else "、".join(labels.get(k, k) for k in selected)
    utc_label, bj_label = window_text(window)
    stat_region_value = " / ".join(str(counts.get(k, 0)) for k in selected)
    stat_region_label = " / ".join(labels.get(k, k) for k in selected)
    scope_phrase = ("中国大陆 / 中国香港 / 中国澳门 / 台湾地区四桶分列"
                    if all4 else
                    "、".join(labels.get(k, k) for k in selected) + " 单列统计")

    html_out = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{esc(scope)}勒索软件受害组织监测 · {esc(window.get('start',''))} ~ {esc(window.get('end',''))}</title>
<style>{css}</style>
</head>
<body>
<div class="wrap">
<header>
  <div class="kicker"><span class="dot"></span> 公开泄露站点监测 · 生成于 {esc(fmt_date(report.get('generated_at')))}</div>
  <h1>{esc(scope)} <span>勒索软件</span> 受害组织监测</h1>
  <p class="lede">统计窗口：<strong>{esc(utc_label)}</strong>（{esc(bj_label)}）。
  数据来自 ransomware.live、RansomLook、RansomFeed 与 Mallory（佐证）；{esc(scope_phrase)}。
  共命中 <strong>{len(items)} 条</strong>，涉及 <strong>{len(groups)} 个组织</strong>。</p>
</header>
{params_block(report, regions, selected)}
<div class="stats">
  <div class="stat danger"><div class="n">{len(items)}</div><div class="l">公开勒索记录</div></div>
  <div class="stat"><div class="n">{stat_region_value}</div><div class="l">{esc(stat_region_label)}</div></div>
  <div class="stat warn"><div class="n">{len(groups)}</div><div class="l">涉及勒索组织</div></div>
  <div class="stat ok"><div class="n">{dual}</div><div class="l">双源交叉条目</div></div>
</div>
<div class="callout">{callout}</div>
<nav class="toc">{toc}</nav>
<section id="overview">
  <div class="sec-head"><span class="icon">🗺️</span><h2>地区概览</h2><span class="count">去重后</span></div>
  {region_table(items, regions, sectors, selected)}
  <h3 style="margin-top:18px">行业结构（按地区）</h3>
  {sector_region_matrix(items, regions, sectors, selected)}
</section>
{sources_block(report, catalog)}
{trend_section(report, sectors, regions, selected)}
{''.join(sections)}
{dedupe_section(report, excluded)}
<section id="groups">
  <div class="sec-head"><span class="icon">👥</span><h2>本批涉及的勒索组织</h2><span class="count">{len(groups)} 个</span></div>
  {group_table(items, groups_cfg)}
</section>
{method_section()}
<footer>
  <div class="legend">
    <span>数据源：ransomware.live + RansomLook + RansomFeed + Mallory（佐证）</span><span>·</span>
    <span>统计窗口：{esc(window.get('start',''))} → {esc(window.get('end',''))}（UTC）</span><span>·</span>
    <span>口径：{esc(" / ".join(labels.get(k, k) for k in selected))} 分列</span><span>·</span>
    <span>可信度：A 企业确认 / B 双源 / C 单源 / D 待核</span>
  </div>
  <p style="margin-top:10px">本页仅索引犯罪团伙公开发布的勒索声明与平台已抓取的截图，不获取、不转存、不传播任何被盗数据。所有“受害者”均为团伙单方面主张，未经独立确认；涉及具体企业时请以企业公告、监管披露或授权 IR 结论为准。</p>
</footer>
</div>
</body>
</html>
"""
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html_out, encoding="utf-8")
    print(f"  wrote {out} ({len(html_out)} chars)", flush=True)
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workdir", default=str(SKILL))
    ap.add_argument("--out", default="")
    args = ap.parse_args()
    workdir = Path(args.workdir)
    out = Path(args.out) if args.out else workdir / "reports" / "report.html"
    if not out.is_absolute():
        out = workdir / out
    run(workdir, out)


if __name__ == "__main__":
    main()
