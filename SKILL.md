---
name: ransomware-monitor
description: 采集 ransomware.live、RansomLook、RansomFeed（Mallory 仅作佐证）的公开勒索受害者声明元数据，按用户确认的时间基线与地区（中国大陆/中国香港/中国澳门/台湾地区四桶分列）筛选，经逐条去重、人工复核、企业中文名（核实优先+音译兜底）、周度与环比趋势分析，生成自包含 HTML 报告。调用时必须先向用户确认统计窗口、对比基线与地区（除非用户已明确交代）。当用户要求“勒索周报”“勒索监控”“最近N天勒索受害者”“ransomware CN report”“ransomware monitor”时使用。
---

# ransomware-monitor（v2）

从公开勒索追踪器采集**受害者声明元数据**，按用户确认的**时间基线**与**地区**筛选中国相关主体，经**逐条去重 → 人工复核 → 中文标注与趋势分析 → 分级**，生成可离线打开、按地区分桶的 HTML 报告。去重与复核带完整审计日志，中文名与中文提要可追溯到配置。

只处理公开可见的页面与公开 API：**不访问 .onion、不下载样本、不转存被盗数据、不复述个人 PII**。

---

## ⚠️ 第 0 步：参数确认门禁（硬性，先问再做）

**任何一次生成报告前，都必须先确认三项参数：① 统计窗口 ② 对比基线 ③ 地区。不再默认“最近 7 天”，也不再默认“中国区”。** 只有用户在消息里**明确交代**了对应内容才可跳过该项询问。

### 0.1 什么算“用户已交代”

| 参数 | 算“已交代” | 不算（必须问） |
|---|---|---|
| 统计窗口 | 明确的数字天数（如“最近 7 天”“近 30 天”）或具体起止日期（如“12-17 到 12-23”“2026-12-19~2026-12-25”） | “周报”“本周”“最近”“上次”“定期”等有歧义的表达 |
| 对比基线 | 明确说“自动上期”“不对比”“和上周比”“对比 11-01~11-07” | 没提基线 |
| 地区 | 明确地区名：“中国区/中国区域”（= 四桶全部）、“大陆”（= CN）、“港澳台”（= HK+MO+TW）、“全部”、或点名港澳台任一个 | 没提地区，或只说“中国”以外无明确范围 |

- 三项**都已被明确交代** → 直接执行。
- 缺任意一项 → 用 `AskUserQuestion` 一次问清缺少的项目（最多 3 问，见 0.2）；**问完回显确认摘要后才可调用 `run.py`**。
- 用户说“按上次参数/沿用上次” → 复用上一次报告的 `data/report.json → params`（窗口/基线/地区）并回显确认。
- `run.py` 自带门禁：未显式传入窗口、`--baseline`、`--regions` 时直接报错退出（退出码 2，打印待确认清单），不存在隐式默认值。

### 0.2 询问面板（`AskUserQuestion`，一次提交 3 问）

1. **时间基线 ①｜统计窗口**（单选）
   - `最近 7 天` / `最近 14 天` / `最近 30 天` / `自定义起止`
   - 每个选项的 description 写明对应的 UTC 与北京时间范围（例：`UTC 2026-12-19 00:00 → 2026-12-25 23:59（北京时间 12-19 08:00 → 12-26 07:59）`），选“自定义起止”时让用户输入 `YYYY-MM-DD~YYYY-MM-DD`。
2. **时间基线 ②｜对比基线**（单选）
   - `自动（紧邻等长上期）`：与本期等长、紧邻在前的窗口自动对比；首页先用历史快照，其次本地数据切片，不足时提示是否补抓。
   - `不对比`：报告不显示环比。
   - `指定区间`：用户给出基线起止日期（须早于本期）。
3. **地区**（多选）
   - 选项：`中国大陆`、`中国香港`、`中国澳门`、`台湾地区`、`全部（中国区：大陆+港澳台）`、`仅大陆`、`港澳台（香港+澳门+台湾）`。
   - 选哪个就只呈现哪个桶（标题、指标、趋势、分节全部随所选地区变化）；“中国区/全部”= 四桶全选（默认口径但**必须经用户选择，不得隐式假定**）。

若 `AskUserQuestion` 不可用，退回文字编号清单让用户回复。

### 0.3 确认后调用

选完先回显一行摘要：`将抓取 UTC <start>~<end>（北京时间 …），对比基线=<自动上期/不对比/指定区间>，地区=<…>，预计冷启动 ≤3 分钟。` 然后：

```bash
python run.py --start 2026-12-19 --end 2026-12-25 \
  --baseline auto --regions CN,HK,MO,TW \
  --confirmed-at "2026-12-25 20:00 +08:00"
```

- `--baseline auto` 若本地无法解析上一窗口（退出码 3）→ 把提示告知用户：**经用户确认后**加 `--baseline-backfill` 重跑（额外约 2–3 分钟），或改用 `--baseline none`。
- 报告里“本次参数”块会原样记录窗口（UTC+北京时间）、基线来源、所选地区、确认时间。
- 仅测试/显式跳过全部询问时才用 `--defaults`（=最近 7 天、四桶、不对比）。

---

## 运行后必做：中文名补齐（音译兜底）

首次跑完若出现 `WARN names pending: N`（见 `data/names_pending.json`）：

1. 对每条未命名主体做 1–2 次公开检索（企业官网 / 工商 / 交易所公告）核实**官方中文名**；核实到 → 在 `config/names_zh.json` 的 `victims` 增加：
   ```json
   {"match": "公司英文名或域名", "zh": "官方中文名", "status": "confirmed", "verified_at": "2026-12-25"}
   ```
2. 核实不到 → 生成**普通话拼音音译名**（港台公司同样统一用普通话拼音），写入：
   ```json
   {"match": "公司英文名或域名", "zh": "音译中文名", "status": "translit", "method": "pinyin_translit", "added_at": "2026-12-25"}
   ```
3. 用同一窗口/基线/地区加 `--offline --strict-names` 重跑（命中缓存，不联网，数秒完成）生成终稿：
   ```bash
   python run.py --start 2026-12-19 --end 2026-12-25 --baseline auto \
     --regions CN,HK,MO,TW --confirmed-at "…" --offline --strict-names
   ```
- 报告不再出现“中文名待核实”字样：未补齐时显示英文名+「待音译」；`translit`/`tentative` 条目的中文名旁显示小徽标「**音译**」；`confirmed` 不加徽标。
- 团伙名保留英文为主，有公认中文译名才加括号；行业已有中文标签。

---

## 依赖与跨平台运行

- Python **3.10+**，仅标准库（时区换算自实现 EU DST 规则，不依赖 tzdata / 第三方包）；无需 `pip install`。
- 支持 Windows / macOS / Linux：命令示例用 `python3`，Windows 用 `python` 或 `py -3`；非 UTF-8 控制台可加 `-X utf8` 或设 `PYTHONUTF8=1`。
- 网络请求优先 `urllib`；TLS/传输失败时回退系统 `curl`（建议系统装有 curl；没有 curl 时若 `urllib` 可用仍可运行，仅少一层回退），不关闭证书校验。
- 报告为自包含 HTML，无外部字体/图片。
- 技能目录可能只读（插件市场/托管部署/共享安装）；所有运行产物写入可写的 **workdir**（见下）。

## 安装与部署（跨 AI Agent）

本技能遵循开放的 Agent Skills 约定：一个文件夹（`ransomware-monitor/`）内含带 YAML `name`/`description` 的 `SKILL.md` 与相对路径脚本，因此支持 Skills 的 Agent 都可用同一种方式安装；不支持 Skills 的 Agent 也有回退方案。

### 推荐：一键安装脚本（通用）

```bash
# 查看当前操作系统上已知 Agent 的 skills 目录
python3 scripts/install.py --list-agents

# 安装到指定 Agent（--scope user=用户级，project=当前项目级）
python3 scripts/install.py --agent claude --scope user
python3 scripts/install.py --agent cursor --scope project
python3 scripts/install.py --agent codex --scope user
python3 scripts/install.py --agent agents --scope user      # 共享互通目录
python3 scripts/install.py --agent cherrystudio
python3 scripts/install.py --target D:/my-agent/skills      # 任意 skills 根目录（安装到 <target>/ransomware-monitor/）
# 选项：--force 覆盖旧安装；--dry-run 预览；--no-tests 不复制测试；--cwd <项目目录>
```

- 安装器只复制技能文件；`cache/ data/ state/ temp/ qa/ __pycache__/` 及运行时报告不会复制，升级不带走缓存/配置。
- 安装后按输出提示进入目标目录自检（或执行下节“验证”）。

### 已知 Agent 的 skills 目录（2026-12 核对，以各 Agent 当前文档为准）

| Agent | 用户级（个人使用，推荐） | 项目级（可随仓库提交） |
|---|---|---|
| **Claude Code** | `~/.claude/skills/ransomware-monitor/` | `<项目>/.claude/skills/ransomware-monitor/` |
| **Codex CLI** | `~/.agents/skills/ransomware-monitor/` | `<项目>/.agents/skills/ransomware-monitor/`（支持符号链接） |
| **Cursor** | `~/.cursor/skills/ransomware-monitor/` | `<项目>/.cursor/skills/ransomware-monitor/`（也发现 `.agents/skills/`） |
| **Gemini CLI** | `~/.gemini/skills/ransomware-monitor/` 或 `~/.agents/skills/…`（互通别名） | `<项目>/.gemini/skills/…` 或 `<项目>/.agents/skills/…` |
| **OpenCode** | `~/.config/opencode/skills/ransomware-monitor/`（兼容 `~/.claude/skills`、`~/.agents/skills`） | `<项目>/.opencode/skills/…`（兼容 `.claude/skills`、`.agents/skills`） |
| **Cherry Studio** | Windows `%APPDATA%\CherryStudio\Data\Skills\ransomware-monitor\`；macOS `~/Library/Application Support/CherryStudio/Data/Skills/ransomware-monitor/`；Linux `~/.config/CherryStudio/Data/Skills/ransomware-monitor/` | — |
| **共享/互通** | `~/.agents/skills/ransomware-monitor/`（Codex、Gemini CLI、OpenCode、Cursor 可共用） | `<项目>/.agents/skills/ransomware-monitor/` |
| **其他 Agent** | `python3 scripts/install.py --target <该 Agent 的 skills 根目录>` | 同左 |

> 手动安装等价于：把完整技能文件夹（目录名保持 `ransomware-monitor`）复制到上表任一目录。升级覆盖该文件夹即可，保留 workdir 数据。
> 各 Agent 的目录约定可能随版本变化；`--target` 永远可绕过差异。

### 不支持 Skills 机制的 Agent（把本文件当指令用）

1. 把技能文件夹放到项目内（如 `<项目>/tools/ransomware-monitor/`）。
2. 在该 Agent 的项目规则/自定义指令/系统提示（`CLAUDE.md`、`AGENTS.md`、`.cursor/rules`、自定义 system prompt 等）中写：
   > 处理勒索监控/勒索周报请求前，先完整阅读 `tools/ransomware-monitor/SKILL.md` 并逐条遵循，尤其是“第 0 步：参数确认门禁”；通过终端执行其中 `run.py` 命令。
3. Agent 具备终端与文件工具即可工作；若只能对话，可把 `SKILL.md` 全文贴入系统提示，由人工在本地执行 `run.py`。

### 运行时数据目录（--workdir）

只读/托管/插件市场安装时技能目录可能不可写，`run.py` 的 workdir 解析顺序：

1. `--workdir <路径>` 显式传入（部署时推荐固定，如 `--workdir ~/ransomware-monitor-data`）
2. 环境变量 `RANSOMWARE_MONITOR_WORKDIR`
3. 技能目录本身（可写时，如本地手动安装）
4. 自动回退到用户数据目录：Windows `%LOCALAPPDATA%\ransomware-monitor`；macOS `~/Library/Application Support/ransomware-monitor`；Linux `~/.local/state/ransomware-monitor`（遵循 `XDG_STATE_HOME`）

- 多个 Agent 共用同一份安装时，建议用环境变量/`--workdir` 指向同一个可写 workdir（共享缓存、历史基线与快照；`state/.lock` 防并发冲突）。
- 产物：`reports/ransomware-cn-<end>.html`（或 `--out`）、`data/`、`state/`、`cache/` 均在 workdir 内。
- 不要把任何 API Key 写进技能目录或 workdir 配置文件；B 轨 Key 只通过环境变量（`RCM_*`）提供。

### 验证（安装后必做）

```bash
cd <技能安装目录>        # 如 ~/.agents/skills/ransomware-monitor
python3 -m unittest discover -s tests -v        # 预期 Ran 75 tests ... OK
python3 run.py --list-sources
python3 run.py --mode fixture --fixtures tests/fixtures \
  --start 2026-11-10 --end 2026-11-17 --regions CN,HK,MO,TW --baseline none \
  --confirmed-at "2026-12-25 20:00 +08:00" \
  --workdir ./qa --out ./qa/report.html --no-link-check --no-state --force
```

- Windows 把 `python3` 换成 `python` 或 `py -3`；路径含空格时加引号。
- 预期：测试全部通过；`--list-sources` 打印 18 个监测对象；fixture 输出 `validation ok`。

### 升级 / 回滚 / 卸载

- **升级**：`python3 scripts/install.py --agent <agent> --force`（或手动覆盖技能目录）；workdir 数据保留。
- **回滚**：用备份 zip（如 `ransomware-cn-monitor-backup-20261225.zip`）解压还原旧目录，或重新安装上一版。
- **卸载**：删除对应 skills 根目录下的 `ransomware-monitor/` 文件夹；按需删除 workdir 数据目录。

## 监测对象清单与状态

| 层级 | 站点 | 状态 | 说明 |
|---|---|---|---|
| A | `ransomware.live` | **已启用** | 月度/国家 API，65 秒/请求 |
| A | `RansomLook`（ransomlook.io） | **已启用** | recent 接口 + 组织页 |
| A | `ransomfeed.it` | **已启用** | 免费 JSON API，无 key；国家=China/Hong Kong/Taiwan 三请求，**限速 5 次/60 秒**；澳门无国家值→关键词/TLD 识别；时间戳按 Europe/Rome→UTC 换算 |
| A | `mallory.ai/intelligence/ransomware` | **已启用（辅助佐证）** | 公开“Recent breaches”仅约 10 条；仅按名称匹配给已有条目加 `mallory` 来源与 `evidence`，**不新增条目、不改地区** |
| A | `ransomwatch.telemetry.ltd` | 未启用 | 项目已归档停更：站点声明 archived，GitHub `posts.json` 最后一条为 2025-06-16 |
| A | `analyzer.vecert.io` | 未启用 | 全站 Cloudflare 挑战（403 "Just a moment"），公开页无法稳定直连；API 为付费方案 |
| B | `leakix.net` | 未启用 | 未配置 API Key（`RCM_LEAKIX_KEY`）；按域名反查 |
| B | `haveibeenpwned.com` | 未启用 | 未配置 API Key（`RCM_HIBP_KEY`）；Domain search 需付费订阅 |
| B | `intelx.io` | 未启用 | 未配置 API Key（`RCM_INTELX_KEY`）；付费 |
| B | `leaked.domains` | 未启用 | 未配置 API Key（`RCM_LEAKED_DOMAINS_USER` / `RCM_LEAKED_DOMAINS_KEY`）；HTTP Basic |
| B | `vulta.pw` | 未启用 | 未配置 API Key（`RCM_VULTA_KEY`）；VIP 付费 ULP 凭证搜索，无公开 API 文档 |
| B | `platform.whiteintel.io` | 未启用 | 未配置 API Key（`RCM_WHITEINTEL_KEY`）；Stealer 日志检索 |
| B | `app.darkfeed.io` | 未启用 | 未配置 API Key（`RCM_DARKFEED_KEY`） |
| B | `deaddrop.theosintconsultants.com` | 未启用 | 未配置 API Key（`RCM_DEADDROP_KEY`）；公开搜索已关闭，仅企业 API |
| B | `app.osint.industries` | 未启用 | 未配置 API Key（`RCM_OSINT_INDUSTRIES_KEY`） |
| B | `cybernews.com/personal-data-leak-check` | 未启用 | 网页表单逐条查询（Cloudflare），无公开 API |
| C | `group-ib.com` | 未启用 | 厂商博客/威胁情报，非受害者源，不入受害者表 |
| C | `viz.greynoise.io` | 未启用 | 互联网扫描噪声 IP 库，非受害者源，不入受害者表 |

> 上表“未启用”条目**只写在本文件**，不写进报告；报告“数据源状态”块只列本期实际启用的源（ransomware.live / RansomLook / RansomFeed / Mallory（佐证））。
> 机器可读清单：`config/sources_catalog.json`；可用 `python run.py --list-sources` 查看。

### B 轨：暴露核查（声明式，opt-in）

- 配置：`config/sources_b.json`（10 个反查平台的 endpoint 模板 / 鉴权环境变量 / 限速 / 响应字段映射）；`adapter=manual` 表示无公开 API 文档，仅给人工查询指引。
- **无对应环境变量 Key 时一律“未配置，未启用”，绝不出网**；当前没有任何 Key，因此 10 个平台全部未启用，所有 http 适配器**未做 live 实测**（首次启用请先用单个域名验证）。
- 有 Key 后设置环境变量即可启用；周报条目的 domain 与 `config/watchlist.json`（可选关注域名，初始为空）会作为查询清单；结果写 `data/exposure.json`。
- 单独查询：`python scripts/exposure.py --workdir <wd> --domains a.com,b.com`。

## 目录

```
ransomware-monitor/
├─ SKILL.md                 # 本文件：门禁/参数/流程/规则
├─ run.py                   # 入口（9 步 + B 轨）
├─ scripts/
│  ├─ collect.py            # 采集：多主机独立限速并行、TTL 缓存、RansomFeed、Mallory
│  ├─ normalize.py          # 各源归一；Mallory 佐证解析
│  ├─ classify.py           # 地区/行业/状态/置信度，记录 region_source
│  ├─ review.py             # 复核队列 + review.json 决定
│  ├─ baseline.py           # 基线解析：历史快照 / 本地切片 / 补抓；快照保存
│  ├─ reconcile.py          # 四层去重 + 匿名转实名 + 基线 diff（按所选地区过滤）
│  ├─ analyze.py            # 中文名（音译徽标）、中文提要、Mallory 佐证、趋势
│  ├─ render.py             # HTML 结构（参数块/数据源/四桶分节/矩阵）
│  ├─ validate.py           # 结构与产物断言、严格名称模式、并发外链检查
│  ├─ exposure.py           # B 轨声明式反查适配器（无 key 不出网）
│  ├─ install.py            # 跨 Agent/跨平台安装器（--agent/--target/--list-agents）
│  └─ util.py               # 文本归一、相似度、限速、HTTP、Europe/Rome→UTC
├─ templates/report.css     # 自包含浅色样式（沿用原风格）
├─ config/
│  ├─ sources.json          # 端点、限速、缓存 TTL、来源显示名
│  ├─ sources_catalog.json  # 18 个监测对象状态清单
│  ├─ sources_b.json        # B 轨 10 平台声明式配置
│  ├─ watchlist.json        # B 轨可选关注域名
│  ├─ regions.json / sectors.json / overrides.json / review.json
│  ├─ names_zh.json / glossary_zh.json / groups*.json
├─ tests/                   # 75 项离线测试 + fixtures（含 ransomfeed/mallory）
└─ reports/demo-fixture.html
```

## 快速开始

```bash
# 询问并确认后（例：最近 7 天、自动基线、四桶全部）
python run.py --start 2026-12-19 --end 2026-12-25 --baseline auto \
  --regions CN,HK,MO,TW --confirmed-at "2026-12-25 20:00 +08:00"

# 同窗口复跑（30 分钟缓存 TTL 内）：命中缓存，不联网
python run.py --start 2026-12-19 --end 2026-12-25 --baseline auto \
  --regions CN,HK,MO,TW --confirmed-at "2026-12-25 20:00 +08:00"
# 补齐中文名后的终稿校验（不联网）
python run.py ...同上参数... --offline --strict-names
# 强制重新抓取
python run.py ...同上参数... --refresh
# 仅中国香港
python run.py --start 2026-12-19 --end 2026-12-25 --baseline auto --regions HK
```

输出默认 `<workdir>/reports/ransomware-cn-<end>.html`。同时生成：`data/report.json`、`data/dedupe.json`、`data/review_queue.csv|json`、`data/review.json`、`data/trends.json`、`data/names_pending.json`、`data/exposure.json`、`data/report.json→params`；`state/last_report.json`、`state/prev_report.json`、`state/history/<start>_<end>_<regions>.json`；`cache/raw/manifest.json`。

## 输入参数

| 参数 | 默认 | 说明 |
|---|---|---|
| `--start` / `--end` | 无（门禁） | 统计窗口起止，**UTC 日期**（含当天 00:00 / 23:59:59） |
| `--days` | 无（门禁） | 等价于以 `--end`（默认今天 UTC）往前 N 天 |
| `--regions` | 无（门禁） | `CN,HK,MO,TW` 的非空子集（多选） |
| `--baseline` | 无（门禁） | `auto`（紧邻等长上期）/ `none` / `custom`（配合 `--baseline-start/--baseline-end`，须早于本期） |
| `--baseline-backfill` | 关 | 允许联网补抓基线窗口（**仅用户确认后**） |
| `--confirmed-at` | 当前时间 | 用户确认时间，写入报告“本次参数”块 |
| `--out` | `reports/ransomware-cn-<end>.html` | 输出 HTML |
| `--workdir` | 技能根目录 | 缓存、状态、历史快照、输出根 |
| `--mode` | `live` | `live` 联网；`fixture` 只读本地快照 |
| `--fixtures` | `tests/fixtures` | fixture 数据目录 |
| `--pages` | `auto` | `auto` 抓窗口内活跃组织页；`all` 抓 `groups_all.json`；`none` 不抓 |
| `--profile` | `balanced` | 仅影响 RansomLook 组织页：`polite` 1 并发 15–30s；`balanced` 3 并发 4–7s；`fast` 4 并发 2–4s |
| `--workers` / `--min-gap` / `--max-gap` | 跟随 profile | 覆盖 RansomLook 并发与间隔 |
| `--api-source` | `month` | `month` 月度接口（2 次请求）；`country` 国家接口（更全，约 3.5 分钟） |
| `--refresh` | 关 | 忽略 TTL 缓存强制重抓 |
| `--offline` | 关 | 只复用“成功且校验通过”的缓存（不看 TTL），缺缓存报错退出；不联网 |
| `--cache-ttl` | 1800 秒 | 覆盖 `sources.json → cache.ttl_seconds` |
| `--strict-names` | 关 | 校验时若仍有条目缺中文名则失败（终稿必须加） |
| `--no-link-check` | 关 | 跳过外链 HEAD 检查（默认并发按主机限速执行） |
| `--no-review` | 关 | 跳过复核阶段（调试用） |
| `--review-file` | `config/review.json` | 指定复核决定文件 |
| `--no-state` | 关 | 不写状态与历史快照（趋势无基线） |
| `--clean-cache` | 关 | 结束后删除 `cache/` |
| `--force` | 关 | 忽略锁文件 |
| `--defaults` | 关 | 仅测试/显式跳过：最近 7 天 + 四桶 + 不对比 |
| `--list-sources` | — | 打印监测对象清单与 B 轨配置状态后退出 |

## 执行流程（9 步 + B 轨）

0. **门禁** — 见第 0 步；`run.py` 对缺失参数报错退出（码 2）。
1. **collect** — 四个主机并行、各自限速：ransomware.live 月度/国家接口 + RansomLook recent/组织页 + RansomFeed 国家接口 + Mallory 公开页。成功且校验通过的响应按窗口写入缓存；同窗口 TTL 内复跑直接命中缓存（不联网、不过限速器）；失败/过小/非列表 JSON 标记 `stale` 且**永不作为缓存**。
2. **normalize** — 按 manifest 的 `source` 分发：API / RansomLook / RansomFeed（Europe/Rome→UTC、澳门识别）；Mallory 解析为 `cache/normalized/mallory_breaches.json`。
3. **classify** — 地区桶、行业归一、状态、置信度；记录 `region_source`（override / country / tld / keyword）。
4. **review** — 生成待复核队列（仅所选地区桶）；应用 `config/review.json`。
5. **baseline** — 解析对比基线：`auto` = 紧邻等长上一窗口；顺序：`state/history/` 历史快照 → 本地数据切片（ransomware.live 月度文件覆盖该窗口全部月份时）→ 仅当 `--baseline-backfill` 时联网补抓。无法解析且未允许补抓 → 退出码 3 提示确认。
6. **reconcile** — 四层去重、匿名→实名合并、按所选地区过滤、与基线 diff（NEW/变化/消失）、保存 `state/`。
7. **analyze** — Mallory 佐证附加；企业中文名（confirmed / translit / tentative / extracted / pending）；中文提要；趋势（按所选地区与基线）；写 `data/names_pending.json`。
8. **render** — 自包含 HTML：本次参数块 → 指标卡 → 要点 → 地区概览（四桶 + 合计）→ 行业×地区矩阵 → 数据源状态（仅启用源）→ 趋势分析 → 各地区独立分节 → 去重与复核 → 组织速览 → 方法。
9. **validate** — 计数、去重唯一性、复核产物、趋势、中文标注、结构断言（参数块/数据源块/四桶分节/合计行/音译徽标/无“中文名待核实”/未启用源不得出现）、外链检查并发按主机限速。
+ **B 轨 exposure** — 无 key 时直接跳过并记 `data/exposure.json`；有 key 才查询。

## 去重规则

`reconcile` 依次执行，每条合并写入 `data/dedupe.json`（双方 ID、来源、依据、相似度）：

1. **精确名** — `group_norm + victim_norm` 相同。`norm_victim` 剥掉公司后缀与标题噪声。
2. **模糊名** — 同团伙、相似度 ≥ 0.90、相隔 ≤ 45 天；名称短于 10 字符时阈值 0.97。不做包含式合并。
3. **同域名** — 同团伙、同域名、同地区、相隔 ≤ 45 天。
4. **匿名→实名** — `Company #164` 按同团伙 + 同期 + 同地区/行业并入实名条目，记入 `aliases`。

沿用现有规则，**不新增跨团伙合并**；报告只展示落在所选地区范围内的合并簇，全量日志留在 `dedupe.json`。

## 人工复核

同 v1：队列 `data/review_queue.csv|json`（仅所选地区桶），决定 `config/review.json`（`match`/`action`/`reason`/`reviewed_at`，`exclude`/`include`/`region`/`keep`，最长匹配优先）。只改“是否属于所选地区”和“归入哪个桶”，不改团伙声明内容。

## 企业中文名

- `config/names_zh.json`，`match` 支持公司名/域名子串，最长匹配优先。
- `status`：`confirmed`（已核实官方中文名，无徽标）、`translit`（普通话拼音音译，徽标「音译」）、`tentative`（遗留未核实条目，同「音译」徽标）、`anonymous`。
- 未命中 → 先取括号内中文（`extracted`）；仍无 → `pending`（显示英文 +「待音译」，写入 `data/names_pending.json`，按上文“运行后必做”补齐）。
- 报告**不得出现**“中文名待核实”字样。

## 趋势与基线

- `--baseline auto`：上一窗口 = 与本期**等长且紧邻在前**的日期区间（如本期 12-19~12-25 → 上期 12-12~12-18）。
- 基线来源写入报告“本次参数”块：`history`（历史快照）/ `slice`（本地数据切片）/ `backfill`（用户确认后补抓）。
- 选 `none` 时快照仍保存，报告不显示对比（“不对比”）。
- 环比只与**相同地区子集**的上期比较；快照在 `state/history/` 按“窗口 + 地区集合”保存，历史快照地区覆盖当前所选地区时可直接过滤复用。
- 首次运行/无基线时显示“无上期基线”，不伪造对比。

## 性能与缓存

- 目标：**普通周冷启动 ≤3 分钟**（`run.py` 开始 → 报告生成，不含询问等待与人工标注；活跃组织约 ≤22 个时成立）；**同窗口复跑 ≤30 秒**（TTL 30 分钟内、不联网）。
- **峰值周例外（经用户确认：严格不动主源限速）**：活跃组织达 28 个时，RansomLook 组织页按 4–7 秒间隔 + 每 15 个冷却 25 秒串行约 174 秒，冷启动实测约 200–206 秒（≈3.3–3.4 分钟），如实记录、不为此放宽限速。
- 提速手段：各主机独立限速并行（ransomware.live 65s/请求、RansomLook 4–7s、RansomFeed 13–15s、Mallory 单页）；处理链路（normalize→validate 无外链）约 1.5 秒；外链检查并发（6 并发、按主机 0.5–0.8s 间隔，仅校验用）；TLS 失败快速重试（不睡满旧退避、末次失败不再空睡，Windows schannel 吊销离线时仅对 curl 加 `--ssl-no-revoke`，仍保留证书链校验）；**不动主源限速**。
- 实测参考（2026-12-25，UTC 12-19~12-25，四桶全部，28 个活跃组织）：冷启动 205.9s（29 页时）→ 别名归一后 28 页约 200s；同窗口复跑 11.0s（36 次缓存命中）；离线终稿校验 9.6s；仅香港 5.6s。
- 缓存有效性（硬性）：只有 `status==200` 且通过校验（页面 ≥ 最小字节数 / API 为 JSON 列表）且文件存在的响应才可复用；失败响应 `ok=false, stale=true`，下次必然重抓；`--refresh` 强制重抓。
- 结束打印 `done: … elapsed=Xs`。

## 报告版式（沿用原浅色编辑风）

1. 顶部“**本次参数**”块：统计窗口（UTC + 北京时间）、对比基线（模式/上期窗口/来源/上期条数）、所选地区、参数确认时间、生成时间。
2. “**数据源状态**”表：仅列本期启用的 4 个来源及角色、涉及条目数。
3. 四地区桶（中国大陆 / 中国香港 / 中国澳门 / 台湾地区）**各自独立分节 + 合计行**；指标卡、地区对比表、行业结构矩阵四桶分列并带“中国区合计”（全选时）或“合计”。
4. 卡片标题：中文名（音译条目带「音译」小徽标）+ 英文名。
5. 其余结构（去重审计、复核、团伙速览、方法四宫格、打印分页）保持原样。标题随所选地区变化（如“中国香港 勒索软件 受害组织监测”）。

## 硬性规则

1. 单一追踪器不得作为唯一来源；结论至少两源交叉，单源条目打 `single_source` 标记。Mallory 仅作佐证，不新增条目、不改地区。
2. 不关闭 TLS 校验；证书失败时重试并记录，随后继续其他主机。
3. 同一时间只允许一个采集进程（`state/.lock`）。
4. 不访问 `.onion`，不下载任何样本；只引用公开截图与描述。
5. 不输出个人姓名、身份证号、电话、住址；只保留聚合数字。
6. 所有条目必须标注“团伙声明，未经独立确认”。
7. 采集走各主机独立令牌限速（见“性能与缓存”）；等待/失败不得伪造数据。
8. 地区来源为 `country` 以外的条目必须进入复核队列；`review.json` 的每条决定必须写理由与日期，不得静默删除数据。
9. `--no-review` 只用于调试；正式报告必须跑完整流程。
10. 中文名只使用已核实名称或明确标注「音译」的音译名；不得无标注臆造译名。
11. 门禁：未经用户确认的时间基线（窗口+对比基线）与地区不得执行；`--defaults` 仅限测试。
12. 失败/不完整响应永不复用为缓存。

## 失败处理

- **ransomware.live 限流**：约 1 请求/分钟/IP。默认 `/victims/YYYY/MM` 两次请求覆盖（含上月），间隔 65 秒；`--api-source country` 更全但约 3.5 分钟。
- **RansomFeed 限流**：5 请求/60 秒；默认 13–15 秒间隔；429 冷却后重试，失败标记 stale。
- **429/403/503**：冷却后重试（最多 3 次）；再次失败标记 stale 并继续其他主机。
- **TLS/000**：退避 6/12/18 秒重试；仍失败标记 `stale` 继续。
- **API 返回非列表 JSON / 页面过小 / 非 JSON**：视为失败，不写缓存（或标记 stale），下轮重试。
- **Mallory 页面失败**：仅丢失佐证，不影响主流程。
- **基线无法本地解析**：退出码 3，提示用户确认是否 `--baseline-backfill` 或 `--baseline none`。
- **离线模式缺缓存**：报错并列出缺失 URL，提示先联网成功拉取一次。

## 测试

```bash
python -m unittest discover -s tests -v
```

75 项离线测试（只读 `tests/fixtures/`，不联网）：原 32 项适配 + 新增 RansomFeed 归一/时区/澳门识别、Mallory 解析与佐证、音译徽标与无占位符、四桶分节与合计、地区子集（仅 HK）、参数门禁（缺地区/缺基线/非法地区）、缓存有效性（TTL/窗口/失败不可复用/离线）、基线（邻窗计算/历史快照往返/零条目基线）、B 轨（无 key 不出网、mock 适配器、配置缺失报错）、18 项监测对象目录覆盖。

## 兼容性与回滚

- `--start/--end/--days/--pages/--profile/--api-source` 等旧参数保留；**但不再有隐式默认**，必须显式传入窗口、`--baseline`、`--regions`（或 `--defaults`）。
- 回滚：换回备份目录即可（同步前旧版已打包为 `ransomware-cn-monitor-backup-20261225.zip`）；`data/`、`cache/`、`state/` 不影响技能代码。
- `state/last_report.json`、`state/prev_report.json` 保留兼容；新增 `state/history/`。

## 临时文件

- 运行结束自动删除 `workdir/temp/`（含基线切片临时目录）与 `__pycache__`。
- 锁文件 `state/.lock` 超过 2 小时视为残留，自动清除；未超时需 `--force`。
- 原始响应留在 `cache/`（含基线补抓 `cache/baseline_work/`）便于复跑；需要清理时加 `--clean-cache`。
- 测试临时目录由测试自身清理。
