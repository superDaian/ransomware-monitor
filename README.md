# ransomware-monitor

A cross-agent **Agent Skill** that collects publicly posted ransomware victim claims,
filters them by a user-confirmed time baseline and region (mainland China / Hong Kong /
Macao / Taiwan as four independent buckets), runs audited deduplication and review,
adds Chinese annotations (verified first, pinyin transliteration fallback) and
period-over-period trends, and renders a self-contained HTML report.

公开勒索受害者声明监测技能：按用户确认的统计窗口、对比基线与地区四桶（中国大陆 / 中国香港 /
中国澳门 / 台湾地区）采集 `ransomware.live`、`RansomLook`、`RansomFeed` 的公开受害者声明元数据
（`Mallory` 仅作辅助佐证），经逐条去重、人工复核、企业中文名（核实优先 + 音译兜底）与周度/环比
趋势分析，生成可离线打开的自包含 HTML 报告。

> **数据与隐私**：只处理公开可见的页面与公开 API，不访问 `.onion`、不下载样本、不转存被盗数据、
> 不复述个人 PII；不包含任何 API Key。仓库中的测试数据（`tests/fixtures/`）全部为**虚构合成数据**，
> 不含真实受害者、个人邮箱、真实域名或勒索团伙标识。

## Highlights

- **Ask-before-run gate**: time window, comparison baseline and region set must be
  explicitly confirmed (or already stated by the user) before `run.py` will run —
  no implicit "last 7 days" / "China" defaults.
- **Four independent region buckets** with per-region sections, totals, region/trend
  comparison tables and an industry × region matrix; the report title follows the
  selected regions.
- **Public sources**: `ransomware.live`, `RansomLook`, `RansomFeed` (no key, 5 req/min
  respected) plus optional `Mallory` dashboard rows as auxiliary evidence only (never
  a new item, never changes the region, never counts as an independent cross-source).
- **Cache & speed**: per-host limiters run in parallel; validated 200 responses are
  cached for the same window (TTL 30 min, configurable); failed or malformed responses
  are marked stale and always re-fetched; `--offline`, `--refresh`, `--cache-ttl`.
- **Audited dedupe & review**: exact / fuzzy (≥0.90, 45-day window) / same-domain /
  anonymous→named merges plus `config/review.json` decisions, all logged in
  `data/dedupe.json` and the HTML report.
- **Chinese names**: verified official names (`confirmed`) or pinyin transliteration
  (`translit`, shown with a 「音译」 badge); the legacy placeholder “中文名待核实” is
  never rendered.
- **Baselines**: `--baseline auto|none|custom`, resolved from history snapshots →
  local data slice → user-confirmed backfill (`--baseline-backfill`).
- **Cross-agent / cross-platform**: standard Agent Skills layout; installer supports
  Claude Code, Cursor, Codex CLI, Gemini CLI, OpenCode, Cherry Studio and any custom
  skills root; runtime works on Windows / macOS / Linux with Python 3.10+ stdlib only.
- **Declarative B-track (opt-in)**: 10 public exposure-lookup vendors configured in
  `config/sources_b.json`; **with no environment key nothing is sent over the network**
  (every platform is reported `not_configured`).

## Install

```bash
# List known AI-agent skills directories on this OS
python3 scripts/install.py --list-agents

# Install for an agent (scope user | project)
python3 scripts/install.py --agent claude --scope user
python3 scripts/install.py --agent cursor --scope project
python3 scripts/install.py --agent codex --scope user
python3 scripts/install.py --agent agents --scope user     # shared ~/.agents/skills
python3 scripts/install.py --agent cherrystudio
python3 scripts/install.py --target /path/to/skills-root  # any skills root

# Or just copy this folder into your agent's skills directory as ransomware-monitor/
```

Run-time data (`cache/`, `data/`, `state/`, `temp/`, reports) is written to a writable
`--workdir`; resolution order: `--workdir` → `$RANSOMWARE_MONITOR_WORKDIR` → the skill
directory (if writable) → per-user state directory (Windows `%LOCALAPPDATA%\ransomware-monitor`,
macOS `~/Library/Application Support/ransomware-monitor`, Linux `~/.local/state/ransomware-monitor`).

## Quick start

```bash
# User confirmed: window 2026-12-19..2026-12-25 UTC, auto baseline, all four regions
python3 run.py --start 2026-12-19 --end 2026-12-25 --baseline auto \
  --regions CN,HK,MO,TW --confirmed-at "2026-12-25 20:00 +08:00"

# Same window again within the cache TTL: cache hits, no network
python3 run.py --start 2026-12-19 --end 2026-12-25 --baseline auto \
  --regions CN,HK,MO,TW --confirmed-at "2026-12-25 20:00 +08:00"

# Offline re-render after filling Chinese names (strict name check)
python3 run.py ...same flags... --offline --strict-names

# Offline fixture demo (synthetic data, no network)
python3 run.py --mode fixture --fixtures tests/fixtures \
  --start 2026-11-10 --end 2026-11-17 --regions CN,HK,MO,TW --baseline none \
  --confirmed-at "2026-12-25 20:00 +08:00" \
  --workdir ./qa --out ./qa/report.html --no-link-check --no-state --force
```

See [`SKILL.md`](SKILL.md) for the full workflow (step 0 parameter gate, 9 pipeline
steps, review, Chinese-name completion, performance & cache rules, failure handling,
and the full monitoring-source status table). `python3 run.py --list-sources` prints
the machine-readable status of all configured sources.

## Tests

```bash
python3 -m unittest discover -s tests -v   # 75 offline tests, fixture only, no network
```

The test fixtures are synthetic (see `tests/fixtures/README.md`). The checked-in
`reports/demo-fixture.html` is generated from them.

## Repository layout

```
ransomware-monitor/
├─ SKILL.md              # agent-facing workflow, gate, rules
├─ README.md
├─ run.py                # entry point (9 steps + optional B-track)
├─ scripts/              # collect / normalize / classify / review / baseline /
│                        # reconcile / analyze / render / validate / exposure / install / util
├─ templates/report.css  # self-contained light editorial skin
├─ config/               # sources, catalog, regions, sectors, glossary, names, review,
│                        # overrides, groups, watchlist (sample/synthetic values)
├─ tests/                # 75 offline unittest cases + synthetic fixtures
└─ reports/demo-fixture.html
```

## Privacy & compliance

- Only public leak-site claim metadata is collected; `.onion` sites are never visited,
  no malware samples are downloaded, no stolen data is mirrored and no personal PII is
  reproduced.
- All victim entries are unconfirmed claims by criminal groups; verify with official
  company / regulator disclosures or authorized incident response before acting.
- No credentials are stored in this repository; optional B-track keys are supplied only
  through environment variables (`RCM_*`) and are never written to disk by the skill.
- `tests/fixtures/` and `config/` in this public repository use synthetic examples only.
