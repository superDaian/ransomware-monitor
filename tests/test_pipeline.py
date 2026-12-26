"""Offline tests: fixtures only, all temp output under tests/tmp."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL / "scripts"))

from util import norm_group, norm_victim, victim_similarity  # noqa: E402
from classify import region_of, sector_of  # noqa: E402
import reconcile  # noqa: E402
import review  # noqa: E402
import analyze  # noqa: E402


class UnitTests(unittest.TestCase):
    def test_group_aliases_collapse(self):
        self.assertEqual(norm_group("testleaks"), norm_group("Test Leaks"))
        self.assertEqual(norm_group("democrew"), norm_group("Demo Crew"))
        self.assertEqual(norm_group("mockteaminc"), norm_group("MockTeam Inc"))
        self.assertEqual(norm_group("Beta Ransomware"), norm_group("beta"))

    def test_victim_norm_strips_suffixes(self):
        self.assertEqual(norm_victim("Jiangsu Example Information Technology"),
                         norm_victim("Jiangsu Example Information Technology Co., Ltd."))

    def test_victim_norm_strips_title_noise(self):
        self.assertEqual(norm_victim("Example FM Taiwan Inc leaks"),
                         norm_victim("Example FM Taiwan Inc"))
        self.assertEqual(norm_victim("SAMPLEX - 700+ GB"), norm_victim("SAMPLEX"))
        self.assertEqual(norm_victim("Acme Corp data breach"), norm_victim("Acme Corp"))

    def test_similarity_does_not_merge_distinct_short_names(self):
        # "First Dental" and "First Dental Health" are different companies
        self.assertLess(victim_similarity("first dental", "first dental health"), 0.94)
        self.assertEqual(victim_similarity("example fm taiwan", "example fm taiwan"), 1.0)

    def test_fuzzy_dedupe_merges_same_victim(self):
        rows = [
            {"id": "a", "group": "Acme Group", "group_norm": "acme group",
             "victim": "Acme Industries Ltd", "victim_norm": "acme industries",
             "region_bucket": "TW", "confidence": 3, "discovered_at": "2026-11-18T00:00:00Z",
             "sources": ["ransomlook"], "status": "listed"},
            {"id": "b", "group": "Acme Group", "group_norm": "acme group",
             "victim": "Acme Industrie", "victim_norm": "acme industrie",
             "region_bucket": "TW", "confidence": 3, "discovered_at": "2026-11-18T01:00:00Z",
             "sources": ["ransomware.live"], "status": "listed"},
        ]
        log = []
        out = reconcile._dedupe(rows, log)
        self.assertEqual(len(out), 1)
        self.assertEqual(len(out[0]["sources"]), 2)
        self.assertEqual(log[0]["reason"], "fuzzy_name")

    def test_dedupe_keeps_one_row_per_entity(self):
        rows = [
            {"id": "a", "group": "X", "group_norm": "x", "victim": "First Dental",
             "victim_norm": "first dental", "region_bucket": "CN", "confidence": 2,
             "discovered_at": "2026-11-01T00:00:00Z", "sources": ["s1"]},
            {"id": "b", "group": "X", "group_norm": "x", "victim": "First Dental Health",
             "victim_norm": "first dental health", "region_bucket": "CN", "confidence": 2,
             "discovered_at": "2026-11-01T00:00:00Z", "sources": ["s1"]},
        ]
        log = []
        self.assertEqual(len(reconcile._dedupe(rows, log)), 2)

    def test_review_exclude_and_region_fix(self):
        rows = [
            {"victim": "Sample Star Industry Co., Ltd.", "group": "DemoCrew",
             "region_bucket": "CN"},
            {"victim": "Example Technology", "group": "SampleGang",
             "region_bucket": "US"},
        ]
        decisions = [
            {"match": "Sample Star Industry", "action": "exclude", "reason": "泰国"},
            {"match": "Example Technology", "action": "include", "set_region": "CN",
             "reason": "苏州"},
        ]
        out, applied = review.apply_decisions(rows, decisions)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["region_bucket"], "CN")
        self.assertEqual(out[0]["region_source"], "review")
        self.assertEqual(len(applied), 2)

    def test_review_longest_match_wins(self):
        rows = [{"victim": "Sample Star Industry Co., Ltd.", "group": "DemoCrew",
                 "region_bucket": "CN"}]
        decisions = [
            {"match": "Sample Star", "action": "keep"},
            {"match": "Sample Star Industry", "action": "exclude", "reason": "泰国"},
        ]
        out, applied = review.apply_decisions(rows, decisions)
        self.assertEqual(out, [])
        self.assertEqual(applied[0]["action"], "exclude")

    def test_review_log_collapses_per_decision(self):
        rows = [
            {"victim": "Example Link", "group": "DemoCrew", "region_bucket": "CN"},
            {"victim": "Example Link", "group": "DemoCrew", "region_bucket": "CN"},
        ]
        decisions = [{"match": "Example Link", "action": "exclude", "reason": "美国"}]
        out, applied = review.apply_decisions(rows, decisions)
        collapsed = review._collapse_applied(applied)
        self.assertEqual(out, [])
        self.assertEqual(len(collapsed), 1)
        self.assertEqual(collapsed[0]["affected"], 2)

    def test_victim_name_resolution(self):
        names = json.loads((SKILL / "config" / "names_zh.json").read_text(encoding="utf-8"))
        rec = {"victim": "Acme Retail Group", "domain": ""}
        zh = analyze.resolve_victim(rec, names)
        self.assertEqual(zh["victim"], "阿克梅零售集团")
        self.assertEqual(zh["quality"], "confirmed")

        rec2 = {"victim": "Example Medical Laboratory (示例医学检验) / JV", "domain": ""}
        zh2 = analyze.resolve_victim(rec2, names)
        self.assertEqual(zh2["victim"], "示例医学检验")

        rec3 = {"victim": "Unknown Widgets Ltd", "domain": "widgets.example"}
        zh3 = analyze.resolve_victim(rec3, names)
        self.assertIsNone(zh3["victim"])
        self.assertEqual(zh3["quality"], "pending")

    def test_chinese_summary_extracts_facts(self):
        names = json.loads((SKILL / "config" / "names_zh.json").read_text(encoding="utf-8"))
        glossary = json.loads((SKILL / "config" / "glossary_zh.json").read_text(encoding="utf-8"))
        rec = {
            "group": "ExampleGroup", "victim": "Acme Widgets",
            "discovered_at": "2026-11-15T09:00:00Z",
            "deadline": "2026-11-20T09:00:00Z", "status": "published",
            "description": ("19 GB of data including customer names, phone numbers "
                            "and invoices. Our demand is $500,000 in BTC."),
            "flags": [],
        }
        analyze.enrich_item(rec, names, glossary)
        zh = rec["zh"]
        self.assertIn("19 GB", zh["summary"])
        self.assertIn("50 万美元", zh["summary"])
        self.assertIn("客户姓名", zh["data_types"])
        self.assertIn("电话号码", zh["data_types"])
        self.assertIn("已公开", zh["summary"])

    def test_revenue_is_not_a_ransom_demand(self):
        names = json.loads((SKILL / "config" / "names_zh.json").read_text(encoding="utf-8"))
        glossary = json.loads((SKILL / "config" / "glossary_zh.json").read_text(encoding="utf-8"))
        rec = {
            "group": "SampleGang", "victim": "Example Corp", "status": "listed",
            "discovered_at": "2026-11-04T00:00:00Z", "flags": [],
            "description": "Revenue: $13.7M. Employees: 200000. Status: Not paid.",
        }
        analyze.enrich_item(rec, names, glossary)
        self.assertIsNone(rec["zh"]["demand"])
        self.assertNotIn("员工信息", rec["zh"]["data_types"])

    def test_trends_weekly_and_previous_delta(self):
        items = [
            {"discovered_at": "2026-11-10T00:00:00Z", "region_bucket": "CN",
             "sector_norm": "technology", "group": "A", "status": "listed"},
            {"discovered_at": "2026-11-12T00:00:00Z", "region_bucket": "HK",
             "sector_norm": "retail", "group": "B", "status": "published"},
            {"discovered_at": "2026-11-18T00:00:00Z", "region_bucket": "TW",
             "sector_norm": "manufacturing", "group": "A", "status": "listed"},
        ]
        prev = {
            "window": {"start": "2026-11-01", "end": "2026-11-09"},
            "items": [{"discovered_at": "2026-11-02T00:00:00Z", "region_bucket": "CN",
                       "sector_norm": "technology", "group": "A", "status": "listed"}],
        }
        window = {"start": "2026-11-10", "end": "2026-11-20"}
        t = analyze.compute_trends(items, prev, window)
        self.assertEqual(t["total"], 3)
        self.assertEqual(t["previous_total"], 1)
        self.assertEqual(sum(b["count"] for b in t["weekly"]), 3)
        self.assertEqual(t["weekly"][0]["count"], 2)
        self.assertTrue(any("增加 2 条" in x for x in t["insights"]))

    def test_reconcile_saves_baseline_state_for_trends(self):
        from util import write_json, write_jsonl
        tmp = SKILL / "tests" / "tmp_state"
        shutil.rmtree(tmp, ignore_errors=True)
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        write_jsonl(tmp / "cache" / "reviewed" / "victims.jsonl", [{
            "id": "new1", "group": "G", "group_norm": "g", "victim": "New Co",
            "victim_norm": "new co", "region_bucket": "CN", "confidence": 2,
            "discovered_at": "2026-11-12T00:00:00Z", "sources": ["s1"],
        }])
        baseline = {
            "window": {"start": "2026-11-01", "end": "2026-11-09"},
            "items": [{"id": "old1", "victim": "Old Co", "region_bucket": "CN"}],
            "origin": "history", "mode": "auto",
        }
        report = reconcile.run(tmp, write_state=True,
                               regions=("CN", "HK", "MO", "TW"), baseline=baseline)
        prev = json.loads((tmp / "state" / "prev_report.json").read_text(encoding="utf-8"))
        self.assertEqual(prev["items"][0]["id"], "old1")
        self.assertEqual(report["delta"]["new"], [report["items"][0]["id"]])
        self.assertEqual(report["baseline"]["origin"], "history")

    def test_reconcile_region_subset_filters_items(self):
        from util import write_jsonl
        tmp = SKILL / "tests" / "tmp_subset"
        shutil.rmtree(tmp, ignore_errors=True)
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        rows = []
        for i, bucket in enumerate(("CN", "HK", "TW")):
            rows.append({
                "id": f"id{i}", "group": "G", "group_norm": "g",
                "victim": f"Co {bucket}", "victim_norm": f"co {bucket.lower()}",
                "region_bucket": bucket, "confidence": 2,
                "discovered_at": "2026-11-12T00:00:00Z", "sources": ["s1"],
            })
        write_jsonl(tmp / "cache" / "reviewed" / "victims.jsonl", rows)
        report = reconcile.run(tmp, write_state=False, regions=("HK",))
        self.assertEqual([r["region_bucket"] for r in report["items"]], ["HK"])
        self.assertEqual(report["regions"], ["HK"])
        self.assertIsNone(report["baseline"])

    def test_sector_falls_back_to_description(self):
        sectors = json.loads((SKILL / "config" / "sectors.json").read_text(encoding="utf-8"))
        raw = "Agriculture and Food Production"
        desc = "Bio-architecture firm specialising in green construction and architecture"
        self.assertEqual(sector_of(raw, sectors), "other")
        self.assertEqual(sector_of(desc, sectors), "technology")

    def test_sector_order(self):
        sectors = json.loads((SKILL / "config" / "sectors.json").read_text(encoding="utf-8"))
        self.assertEqual(sector_of("IT services / hospital IT outsourcing", sectors), "technology")
        self.assertEqual(sector_of("Oncology genomics / genetic testing (healthcare)", sectors), "healthcare")
        self.assertEqual(sector_of("Retail & E-Commerce", sectors), "retail")

    def test_region_tld_and_keywords(self):
        regions = json.loads((SKILL / "config" / "regions.json").read_text(encoding="utf-8"))
        rec = {"victim": "X", "domain": "foo.com.hk", "description": "", "country": ""}
        self.assertEqual(region_of(rec, regions, [])[0], "HK")
        rec2 = {"victim": "Example Securities", "domain": "", "description": "示例证券(香港)", "country": ""}
        self.assertEqual(region_of(rec2, regions, [])[0], "HK")

    def test_override_excludes(self):
        regions = json.loads((SKILL / "config" / "regions.json").read_text(encoding="utf-8"))
        overrides = json.loads((SKILL / "config" / "overrides.json").read_text(encoding="utf-8"))
        rec = {"victim": "Example Engineering", "domain": "example-engineering.example",
               "description": "Singapore-based", "country": "HK"}
        region, ov = region_of(rec, regions, overrides)
        self.assertEqual(region, "SG")
        self.assertEqual(ov.get("action"), "exclude")


class RetryTests(unittest.TestCase):
    """Transport errors must be retried; tiny pages must be marked stale."""

    def _fetch_with(self, responses, kind="pages"):
        from unittest import mock
        import collect
        import util

        tmp = SKILL / "tests" / "tmp_retry"
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        calls = []

        def fake(url, timeout=60):
            calls.append(url)
            return responses[min(len(calls) - 1, len(responses) - 1)]

        with mock.patch.object(util, "http_get", side_effect=fake), \
                mock.patch("time.sleep", lambda *_: None):
            pacer = util.Pacer(min_gap=0, max_gap=0, cooldown_every=0)
            manifest = {"api": [], "pages": []}
            ok = collect._fetch("http://example.invalid/x", tmp / "x.html",
                                pacer, 5, manifest, kind)
        return ok, calls, manifest[kind][0], tmp

    def test_transport_error_retried(self):
        ok, calls, entry, tmp = self._fetch_with(
            [(0, b""), (200, b"x" * 25000)])
        self.assertTrue(ok)
        self.assertEqual(len(calls), 2)
        self.assertEqual(entry["attempts"], 2)
        self.assertFalse(entry["stale"])

    def test_small_page_marked_stale(self):
        ok, calls, entry, tmp = self._fetch_with([(200, b"x" * 100)])
        self.assertFalse(ok)
        self.assertTrue(entry["stale"])

    def test_api_non_list_json_marked_stale(self):
        # the 429 body {"message": "1 per 1 minute"} must not be cached as data
        ok, calls, entry, tmp = self._fetch_with(
            [(200, b'{"message":"1 per 1 minute"}')], kind="api")
        self.assertFalse(ok)
        self.assertTrue(entry["stale"])


class IntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = SKILL / "tests" / "tmp"
        shutil.rmtree(cls.tmp, ignore_errors=True)
        cls.tmp.mkdir(parents=True)
        cmd = [
            sys.executable, str(SKILL / "run.py"),
            "--workdir", str(cls.tmp),
            "--mode", "fixture",
            "--fixtures", str(SKILL / "tests" / "fixtures"),
            "--start", "2026-11-10",
            "--end", "2026-11-17",
            "--regions", "CN,HK,MO,TW",
            "--baseline", "none",
            "--out", str(cls.tmp / "report.html"),
            "--no-link-check",
            "--no-state",
            "--force",
        ]
        cls.proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8")
        cls.output = (cls.proc.stdout or "") + (cls.proc.stderr or "")
        rp = cls.tmp / "data" / "report.json"
        cls.report = json.loads(rp.read_text(encoding="utf-8")) if rp.exists() else {}
        hp = cls.tmp / "report.html"
        cls.html = hp.read_text(encoding="utf-8") if hp.exists() else ""

    def test_pipeline_exit_code(self):
        self.assertEqual(self.proc.returncode, 0, self.output[-2000:])

    def test_expected_victims_present(self):
        names = " | ".join((r.get("victim") or "").lower()
                           for r in self.report.get("items", []))
        for needle in ("sino example", "jiangsu example", "acme retail",
                       "example medical laboratory", "crown example investment",
                       "greenbuild society", "example machine industrial",
                       "biodesign formosana"):
            self.assertIn(needle, names, f"missing {needle}\n{names}")

    def test_excluded_victims_absent(self):
        names = " | ".join((r.get("victim") or "").lower()
                           for r in self.report.get("items", []))
        for needle in ("example engineering", "demo telecom",
                       "siam demo technology", "sample star industry"):
            self.assertNotIn(needle, names)

    def test_dedupe_is_one_row_per_entity(self):
        seen = set()
        for rec in self.report.get("items", []):
            key = (rec.get("group_norm"), rec.get("victim_norm"))
            self.assertNotIn(key, seen, f"duplicate {key}")
            seen.add(key)
        dd = self.report.get("dedupe", {})
        self.assertEqual(dd.get("output"), len(self.report.get("items", [])))
        self.assertTrue((self.tmp / "data" / "dedupe.json").exists())

    def test_review_artefacts_and_section(self):
        self.assertTrue((self.tmp / "data" / "review_queue.csv").exists())
        review = self.report.get("review", {})
        self.assertIn("queue", review)
        self.assertIn("去重与人工复核", self.html)

    def test_trends_and_chinese_sections(self):
        self.assertIn("趋势分析", self.html)
        self.assertIn("中文提要", self.html)
        self.assertIn("阿克梅零售集团", self.html)
        self.assertTrue(self.report.get("trends", {}).get("weekly"))
        self.assertTrue((self.tmp / "data" / "trends.json").exists())
        self.assertTrue(all("zh" in r for r in self.report.get("items", [])))

    def test_group_display_is_canonical(self):
        # DemoCrew / democrew must collapse to one display name
        names = {r.get("group") for r in self.report.get("items", [])}
        self.assertEqual(len(names), len({n.lower() for n in names}))

    def test_no_duplicate_sino_example(self):
        rows = [r for r in self.report.get("items", [])
                if "sino example" in (r.get("victim") or "").lower()]
        self.assertEqual(len(rows), 1, rows)

    def test_regions_and_sectors(self):
        items = self.report.get("items", [])
        self.assertTrue(any(r.get("region_bucket") == "TW" for r in items))
        self.assertTrue(any(r.get("sector_norm") == "healthcare" for r in items))
        self.assertTrue(any(r.get("sector_norm") == "finance" for r in items))

    def test_html_matches_items(self):
        items = [r for r in self.report.get("items", [])
                 if r.get("region_bucket") in ("CN", "HK", "MO", "TW")]
        self.assertEqual(self.html.count('class="card-top"'), len(items))
        self.assertTrue(self.html.rstrip().endswith("</html>"))

    # ---- v2: new sources, four buckets, parameters, Chinese names ----------

    def test_new_source_victims_present(self):
        names = " | ".join((r.get("victim") or "").lower()
                           for r in self.report.get("items", []))
        for needle in ("fujian example", "macau example hotel",
                       "kowloon example logistics", "formosa example machinery"):
            self.assertIn(needle, names, f"missing {needle}\n{names}")
        # out-of-window RansomFeed row must not enter the report
        self.assertNotIn("old window hotel", names)

    def test_ransomfeed_item_time_and_sources(self):
        hits = [r for r in self.report.get("items", [])
                if "fujian example" in (r.get("victim") or "").lower()]
        self.assertEqual(len(hits), 1)
        rec = hits[0]
        # 2026-11-14 10:00 Europe/Rome (CET) -> 09:00 UTC
        self.assertEqual(rec.get("discovered_at"), "2026-11-14T09:00:00Z")
        self.assertIn("ransomfeed", rec.get("sources") or [rec.get("source")])
        self.assertEqual(rec.get("domain"), "fj-example.example")
        self.assertEqual(rec.get("status"), "listed")

    def test_macau_detected_from_china_row(self):
        hits = [r for r in self.report.get("items", [])
                if "macau example hotel" in (r.get("victim") or "").lower()]
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].get("region_bucket"), "MO")

    def test_mallory_auxiliary_evidence(self):
        hits = [r for r in self.report.get("items", [])
                if (r.get("victim") or "").lower() == "acme retail group"]
        self.assertTrue(hits)
        self.assertTrue(any("mallory" in (h.get("sources") or []) for h in hits))
        self.assertTrue(any(h.get("evidence") for h in hits))
        self.assertIn("Mallory 佐证", self.html)

    def test_four_bucket_sections_and_total(self):
        for key in ("cn", "hk", "mo", "tw"):
            self.assertIn(f'id="region-{key}"', self.html)
        self.assertIn("中国区合计", self.html)
        self.assertIn('class="total-row"', self.html)

    def test_params_and_sources_blocks(self):
        self.assertIn("本次参数", self.html)
        self.assertIn("数据源状态", self.html)
        self.assertIn("不对比", self.html)
        self.assertIn("北京时间", self.html)
        self.assertIn("UTC 2026-11-10 00:00", self.html)
        self.assertIn("RansomFeed", self.html)
        self.assertIn("Mallory（佐证）", self.html)

    def test_disabled_sources_only_in_skill_md(self):
        for marker in ("Ransomwatch", "VECERT", "未配置 API Key"):
            self.assertNotIn(marker, self.html)

    def test_no_legacy_placeholder(self):
        self.assertNotIn("中文名待核实", self.html)
        # fixture victims without a names_zh entry fall back to 待音译
        self.assertIn("待音译", self.html)

    def test_exposure_not_configured_without_keys(self):
        exp_path = self.tmp / "data" / "exposure.json"
        self.assertTrue(exp_path.exists())
        exp = json.loads(exp_path.read_text(encoding="utf-8"))
        self.assertEqual(exp["configured"], [])
        self.assertEqual(len(exp["skipped"]), 10)
        self.assertEqual(exp["results"], [])

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)


class RegionSubsetTests(unittest.TestCase):
    """--regions HK: only the HK bucket enters the report and the page."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = SKILL / "tests" / "tmp_hk"
        shutil.rmtree(cls.tmp, ignore_errors=True)
        cls.tmp.mkdir(parents=True)
        cmd = [
            sys.executable, str(SKILL / "run.py"),
            "--workdir", str(cls.tmp),
            "--mode", "fixture",
            "--fixtures", str(SKILL / "tests" / "fixtures"),
            "--start", "2026-11-10", "--end", "2026-11-17",
            "--regions", "HK",
            "--baseline", "none",
            "--confirmed-at", "2026-12-25 19:50 +08:00",
            "--out", str(cls.tmp / "report_hk.html"),
            "--no-link-check", "--no-state", "--force",
        ]
        cls.proc = subprocess.run(cmd, capture_output=True, text=True,
                                  encoding="utf-8")
        cls.output = (cls.proc.stdout or "") + (cls.proc.stderr or "")
        rp = cls.tmp / "data" / "report.json"
        cls.report = json.loads(rp.read_text(encoding="utf-8")) if rp.exists() else {}
        hp = cls.tmp / "report_hk.html"
        cls.html = hp.read_text(encoding="utf-8") if hp.exists() else ""

    def test_exit_and_scope(self):
        self.assertEqual(self.proc.returncode, 0, self.output[-2000:])
        items = self.report.get("items", [])
        self.assertTrue(items)
        self.assertTrue(all(r.get("region_bucket") == "HK" for r in items))
        self.assertEqual(self.report.get("params", {}).get("regions"), ["HK"])

    def test_html_only_shows_hk(self):
        self.assertIn('id="region-hk"', self.html)
        self.assertNotIn('id="region-cn"', self.html)
        self.assertNotIn('id="region-tw"', self.html)
        self.assertIn("中国香港勒索软件受害组织监测", self.html)
        self.assertIn("2026-12-25 19:50 +08:00", self.html)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)


class GateTests(unittest.TestCase):
    """run.py must refuse implicit defaults unless --defaults is passed."""

    def _run(self, *extra):
        tmp = SKILL / "tests" / "tmp_gate"
        shutil.rmtree(tmp, ignore_errors=True)
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        cmd = [sys.executable, str(SKILL / "run.py"), "--workdir", str(tmp),
               "--mode", "fixture", "--fixtures",
               str(SKILL / "tests" / "fixtures"), "--no-link-check",
               "--no-state", "--force", *extra]
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              encoding="utf-8")
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")

    def test_missing_regions_and_baseline_rejected(self):
        code, out = self._run("--start", "2026-11-10", "--end", "2026-11-17",
                              "--out", str(SKILL / "tests" / "tmp_gate" / "r.html"))
        self.assertEqual(code, 2)
        self.assertIn("参数门禁", out)
        self.assertIn("--regions", out)
        self.assertIn("--baseline", out)

    def test_missing_baseline_rejected(self):
        code, out = self._run("--start", "2026-11-10", "--end", "2026-11-17",
                              "--regions", "CN",
                              "--out", str(SKILL / "tests" / "tmp_gate" / "r.html"))
        self.assertEqual(code, 2)
        self.assertIn("对比基线", out)

    def test_invalid_region_rejected(self):
        code, out = self._run("--start", "2026-11-10", "--end", "2026-11-17",
                              "--regions", "US", "--baseline", "none",
                              "--out", str(SKILL / "tests" / "tmp_gate" / "r.html"))
        self.assertEqual(code, 2)
        self.assertIn("不支持的地区代码", out)


class CacheTests(unittest.TestCase):
    """Only successful, validated responses are reusable cache."""

    def setUp(self):
        self.tmp = SKILL / "tests" / "tmp_cache"
        shutil.rmtree(self.tmp, ignore_errors=True)
        self.tmp.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.path = self.tmp / "x.json"
        self.path.write_bytes(b"[{}]")
        self.w1 = {"start": "2026-11-10", "end": "2026-11-17"}
        self.w2 = {"start": "2026-11-11", "end": "2026-11-17"}
        self.entry = {"status": 200, "stale": False, "ok": True,
                      "fetched_at": 1000.0, "window": self.w1, "bytes": 4}

    def _decide(self, entry, window=None, **kw):
        import collect
        opts = dict(ttl=1800, now=2000.0, refresh=False, offline=False)
        opts.update(kw)
        return collect._cache_decision(entry, self.path, window or self.w1,
                                       **opts)

    def test_ok_entry_same_window_within_ttl_is_hit(self):
        self.assertEqual(self._decide(self.entry), "hit")

    def test_ttl_expired_refetches(self):
        self.assertEqual(self._decide(self.entry, now=1000.0 + 1801), "fetch")

    def test_window_change_refetches(self):
        self.assertEqual(self._decide(self.entry, window=self.w2), "fetch")

    def test_failed_or_incomplete_never_cached(self):
        for bad in (
            {**self.entry, "stale": True, "ok": False},
            {**self.entry, "status": 429},
            {**self.entry, "status": 200, "ok": False},
        ):
            self.assertEqual(self._decide(bad), "fetch")
            self.assertEqual(self._decide(bad, offline=True), "offline-miss")

    def test_missing_file_refetches(self):
        self.path.unlink()
        self.assertEqual(self._decide(self.entry), "fetch")

    def test_refresh_forces_fetch(self):
        self.assertEqual(self._decide(self.entry, refresh=True), "fetch")

    def test_offline_hit_ignores_ttl(self):
        self.assertEqual(self._decide(self.entry, now=10 ** 9, offline=True),
                         "hit")


class NewSourceUnitTests(unittest.TestCase):
    def test_rome_time_and_dst(self):
        from datetime import datetime
        from util import rome_local_to_utc, parse_eu_time, iso_z
        # winter: CET = UTC+1
        self.assertEqual(iso_z(rome_local_to_utc(datetime(2026, 12, 24, 19, 19, 36))),
                         "2026-12-24T18:19:36Z")
        # summer: CEST = UTC+2
        self.assertEqual(iso_z(rome_local_to_utc(datetime(2026, 7, 1, 12, 0, 0))),
                         "2026-07-01T10:00:00Z")
        self.assertEqual(iso_z(parse_eu_time("2026-11-14 10:00:00")),
                         "2026-11-14T09:00:00Z")

    def test_rf_record_mapping(self):
        import normalize
        rec = normalize.rf_record({
            "id": "1", "date": "2026-11-14 10:00:00",
            "victim": "Acme (Suzhou) Co", "gang": "samplegang",
            "country": "China", "website": "https://www.acme.example/path",
            "description": "desc", "city": "Suzhou", "work_sector": "IT",
        })
        self.assertEqual(rec["source"], "ransomfeed")
        self.assertEqual(rec["country"], "CN")
        self.assertEqual(rec["domain"], "acme.example")
        self.assertEqual(rec["discovered_at"], "2026-11-14T09:00:00Z")
        mo = normalize.rf_record({"victim": "X", "gang": "g", "country": "China",
                                  "city": "Macau", "date": "2026-11-14 10:00:00"})
        self.assertEqual(mo["country"], "MO")
        hk = normalize.rf_record({"victim": "Y", "gang": "g",
                                  "country": "Hong Kong", "date": "2026-11-14 10:00:00"})
        self.assertEqual(hk["country"], "HK")

    def test_ransomfeed_buckets_for_selected_regions(self):
        import collect
        cfg = json.loads((SKILL / "config" / "sources.json").read_text(encoding="utf-8"))
        rf = cfg["ransomfeed"]
        self.assertEqual(collect._ransomfeed_buckets(["CN", "HK", "MO", "TW"], rf),
                         ["CN", "HK", "TW"])
        self.assertEqual(collect._ransomfeed_buckets(["MO"], rf), ["CN", "HK"])
        self.assertEqual(collect._ransomfeed_buckets(["TW"], rf), ["TW"])
        self.assertEqual(collect._ransomfeed_buckets(["HK"], rf), ["HK"])

    def test_mallory_extract(self):
        import normalize
        page = (SKILL / "tests" / "fixtures" / "mallory.html").read_text(encoding="utf-8")
        rows = normalize.extract_mallory(page)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["victim"], "Acme Retail Group")
        self.assertEqual(rows[0]["actor"], "TestLeaks")
        self.assertEqual(rows[0]["date"], "2026-11-15")
        self.assertEqual(rows[1]["victim"], "Example Other")
        self.assertEqual(rows[1]["actor"], "")

    def test_mallory_evidence_attaches_without_new_items(self):
        import analyze
        breaches = [
            {"breach": "ACMERETAIL-1", "victim": "Acme Retail Group", "actor": "TestLeaks", "date": "2026-11-15"},
            {"breach": "EXAMPLEOTHER-1", "victim": "Example Other", "actor": "", "date": "2026-12-25"},
        ]
        items = [
            {"victim": "Acme Retail Group", "victim_norm": "acme retail",
             "region_bucket": "HK", "sources": ["ransomlook"]},
            {"victim": "Example Other", "victim_norm": "example other",
             "region_bucket": "US", "sources": ["ransomware.live"]},
        ]
        added = analyze.apply_evidence(items, breaches[:1])
        self.assertEqual(added, 1)
        self.assertEqual(len(items), 2)
        self.assertIn("mallory", items[0]["sources"])
        self.assertEqual(items[0]["region_bucket"], "HK")
        self.assertEqual(len(items[0]["evidence"]), 1)
        self.assertNotIn("mallory", items[1]["sources"])

    def test_translit_name_badge_and_no_pending_suffix(self):
        import analyze
        cfg = {"victims": [
            {"match": "Acme Widgets", "zh": "阿克梅维杰茨", "status": "translit",
             "method": "pinyin_translit"},
            {"match": "Legacy Co", "zh": "莱加西", "status": "tentative"},
        ]}
        zh = analyze.resolve_victim({"victim": "Acme Widgets", "domain": ""}, cfg)
        self.assertEqual(zh["quality"], "translit")
        self.assertEqual(analyze.display_zh(zh), "阿克梅维杰茨")
        self.assertEqual(analyze.zh_badge(zh), "音译")
        zh2 = analyze.resolve_victim({"victim": "Legacy Co", "domain": ""}, cfg)
        self.assertEqual(analyze.display_zh(zh2), "莱加西")
        self.assertNotIn("待核实", analyze.display_zh(zh2))
        self.assertEqual(analyze.zh_badge(zh2), "音译")
        zh3 = analyze.resolve_victim({"victim": "Other Co", "domain": ""}, cfg)
        self.assertEqual(zh3["quality"], "pending")
        self.assertIsNone(analyze.display_zh(zh3))
        self.assertIsNone(analyze.zh_badge(zh3))

    def test_zero_item_baseline_is_usable(self):
        import analyze
        prev = {"window": {"start": "2026-11-01", "end": "2026-11-09"}, "items": []}
        window = {"start": "2026-11-10", "end": "2026-11-20"}
        t = analyze.compute_trends(
            [{"discovered_at": "2026-11-12T00:00:00Z", "region_bucket": "CN",
              "sector_norm": "technology", "group": "A", "status": "listed"}],
            prev, window)
        self.assertTrue(t["has_baseline"])
        self.assertEqual(t["previous_total"], 0)
        self.assertEqual(t["prev_regions"], {"CN": 0, "HK": 0, "MO": 0, "TW": 0})

    def test_prev_window_adjacent_equal_length(self):
        import baseline
        self.assertEqual(
            baseline.prev_window_for({"start": "2026-12-19", "end": "2026-12-25"}),
            {"start": "2026-12-12", "end": "2026-12-18"})
        self.assertEqual(
            baseline.prev_window_for({"start": "2026-12-01", "end": "2026-12-30"}),
            {"start": "2026-11-01", "end": "2026-11-30"})

    def test_history_snapshot_roundtrip_and_region_filter(self):
        import baseline
        tmp = SKILL / "tests" / "tmp_hist"
        shutil.rmtree(tmp, ignore_errors=True)
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        w = {"start": "2026-12-12", "end": "2026-12-18"}
        baseline.save_snapshot(tmp, w, ["CN", "HK", "MO", "TW"], [
            {"id": "a", "region_bucket": "CN"},
            {"id": "b", "region_bucket": "TW"},
        ], origin="run")
        hit = baseline.find_history_snapshot(tmp, w, ["CN", "HK"])
        self.assertIsNotNone(hit)
        self.assertEqual([r["id"] for r in hit["items"]], ["a"])
        self.assertEqual(hit["origin"], "history")
        self.assertIsNone(baseline.find_history_snapshot(
            tmp, {"start": "2026-12-11", "end": "2026-12-17"}, ["CN"]))
        self.assertIsNone(baseline.resolve(tmp, "none", {"start": "2026-12-19",
                                                         "end": "2026-12-25"}, ["CN"]))


class ExposureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = SKILL / "tests" / "tmp_exp"
        shutil.rmtree(self.tmp, ignore_errors=True)
        self.tmp.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_no_keys_means_no_network(self):
        import os
        from unittest import mock
        import exposure
        calls = []

        def boom(*a, **k):
            calls.append(a)
            raise AssertionError("network must not be called without keys")

        with mock.patch.dict(os.environ, {}, clear=True):
            status = exposure.config_status()
            self.assertFalse(any(s["configured"] for s in status))
            out = exposure.run(self.tmp, domains=["example.com"],
                               requester=boom)
        self.assertEqual(calls, [])
        self.assertEqual(out["configured"], [])
        self.assertEqual(len(out["skipped"]), 10)
        self.assertEqual(out["results"], [])

    def test_mock_http_adapter_with_key(self):
        import os
        from unittest import mock
        import exposure
        seen = {}

        def fake(method, url, headers, body, timeout):
            seen["method"], seen["url"], seen["headers"] = method, url, headers
            return 200, json.dumps([{"event": "leak", "host": "example.com"}]).encode()

        with mock.patch.dict(os.environ, {"RCM_LEAKIX_KEY": "test-key"}, clear=True):
            out = exposure.run(self.tmp, domains=["example.com"], requester=fake)
        self.assertEqual(out["configured"], ["leakix"])
        self.assertEqual(out["results"][0]["source"], "leakix")
        self.assertEqual(out["results"][0]["status"], "ok")
        self.assertEqual(out["results"][0]["count"], 1)
        self.assertEqual(seen["headers"].get("api-key"), "test-key")
        self.assertIn("example.com", seen["url"])

    def test_configured_but_missing_template_reports_config_error(self):
        import os
        from unittest import mock
        import exposure
        env = {"RCM_LEAKED_DOMAINS_USER": "u@example.com",
               "RCM_LEAKED_DOMAINS_KEY": "k"}
        with mock.patch.dict(os.environ, env, clear=True):
            out = exposure.run(self.tmp, domains=["example.com"],
                               requester=lambda *a, **k: (200, b"[]"))
        row = out["results"][0]
        self.assertEqual(row["source"], "leaked_domains")
        self.assertTrue(row["status"].startswith("config_error"))

    def test_catalog_covers_all_targets(self):
        cat = json.loads((SKILL / "config" / "sources_catalog.json").read_text(encoding="utf-8"))
        urls = " ".join(e.get("url", "") for e in cat["items"])
        for host in ("analyzer.vecert.io", "app.darkfeed.io", "app.osint.industries",
                     "cybernews.com", "deaddrop.theosintconsultants.com", "mallory.ai",
                     "group-ib.com", "leaked.domains", "leakix.net", "haveibeenpwned.com",
                     "intelx.io", "platform.whiteintel.io", "ransomfeed.it",
                     "ransomware.live", "ransomwatch.telemetry.ltd",
                     "viz.greynoise.io", "vulta.pw"):
            self.assertIn(host, urls, f"catalog missing {host}")
        enabled = {e["id"] for e in cat["items"] if e.get("status") == "enabled"}
        self.assertEqual(enabled, {"ransomware_live", "ransomlook", "ransomfeed", "mallory"})


class DemoArtifactTests(unittest.TestCase):
    def test_checked_in_demo_is_current(self):
        demo = SKILL / "reports" / "demo-fixture.html"
        self.assertTrue(demo.exists(), "reports/demo-fixture.html missing")
        html = demo.read_text(encoding="utf-8")
        for marker in ("趋势分析", "中文提要", "zh-name", "上期"):
            self.assertIn(marker, html)
        self.assertGreaterEqual(html.count('class="card-top"'), 1)
        self.assertTrue(html.rstrip().endswith("</html>"))


class InstallTests(unittest.TestCase):
    def test_agent_roots_cover_major_agents(self):
        import install
        roots = install.agent_roots(Path("/tmp/proj"))
        for key in ("agents", "claude", "cursor", "codex", "gemini",
                    "opencode", "cherrystudio"):
            self.assertIn(key, roots)
            self.assertTrue(roots[key]["label"])
        for key in ("agents", "claude", "cursor"):
            self.assertEqual(roots[key]["user"][0].name, "skills")
        self.assertEqual(roots["claude"]["project"][0],
                         Path("/tmp/proj/.claude/skills"))

    def test_install_to_target_copies_and_skips_runtime(self):
        import install
        tmp = SKILL / "tests" / "tmp_install"
        shutil.rmtree(tmp, ignore_errors=True)
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        fake_src = tmp / "src"
        (fake_src / "scripts").mkdir(parents=True)
        (fake_src / "config").mkdir()
        (fake_src / "reports").mkdir()
        (fake_src / "cache").mkdir()
        (fake_src / "data").mkdir()
        (fake_src / "state").mkdir()
        (fake_src / "__pycache__").mkdir()
        (fake_src / "SKILL.md").write_text("---"+chr(10)+"name: ransomware-monitor"+chr(10)+"---"+chr(10), encoding="utf-8")
        (fake_src / "run.py").write_text("print('ok')"+chr(10), encoding="utf-8")
        (fake_src / "scripts" / "install.py").write_text("# x"+chr(10), encoding="utf-8")
        (fake_src / "config" / "watchlist.json").write_text("{}", encoding="utf-8")
        (fake_src / "reports" / "demo-fixture.html").write_text("<html></html>", encoding="utf-8")
        (fake_src / "reports" / "ransomware-cn-2026-12-25.html").write_text("runtime", encoding="utf-8")
        (fake_src / "cache" / "x.json").write_text("{}", encoding="utf-8")
        (fake_src / "data" / "report.json").write_text("{}", encoding="utf-8")
        (fake_src / "state" / "last_report.json").write_text("{}", encoding="utf-8")
        (fake_src / "__pycache__" / "a.pyc").write_bytes(b"x")
        target_root = tmp / "skills-root"
        info = install.install_to(target_root, force=True, src=fake_src)
        dest = target_root / "ransomware-monitor"
        self.assertEqual(Path(info["dest"]), dest)
        self.assertTrue((dest / "SKILL.md").exists())
        self.assertTrue((dest / "run.py").exists())
        self.assertTrue((dest / "scripts" / "install.py").exists())
        self.assertTrue((dest / "config" / "watchlist.json").exists())
        self.assertTrue((dest / "reports" / "demo-fixture.html").exists())
        for skipped in ("cache", "data", "state", "__pycache__"):
            self.assertFalse((dest / skipped).exists(), skipped)
        self.assertFalse((dest / "reports" / "ransomware-cn-2026-12-25.html").exists())

    def test_install_requires_force_to_replace(self):
        import install
        tmp = SKILL / "tests" / "tmp_install2"
        shutil.rmtree(tmp, ignore_errors=True)
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        target = tmp / "skills"
        install.install_to(target, force=True, src=SKILL, with_tests=False)
        with self.assertRaises(SystemExit):
            install.install_to(target, force=False, src=SKILL, with_tests=False)
        info = install.install_to(target, force=True, src=SKILL, with_tests=False)
        self.assertFalse((Path(info["dest"]) / "tests").exists())
        self.assertTrue((Path(info["dest"]) / "SKILL.md").exists())

    def test_install_dry_run_writes_nothing(self):
        import install
        tmp = SKILL / "tests" / "tmp_install3"
        shutil.rmtree(tmp, ignore_errors=True)
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        info = install.install_to(tmp / "skills", dry_run=True, force=True, src=SKILL)
        self.assertEqual(info["dest"], str(tmp / "skills" / "ransomware-monitor"))
        self.assertFalse((tmp / "skills").exists())


class WorkdirTests(unittest.TestCase):
    def test_env_workdir_override(self):
        import os
        from unittest import mock
        import util
        with mock.patch.dict(os.environ, {"RANSOMWARE_MONITOR_WORKDIR": "/tmp/rcm-wd"}):
            self.assertEqual(util.default_workdir(SKILL), Path("/tmp/rcm-wd"))

    def test_writable_skill_dir_is_default(self):
        import os
        import util
        old = os.environ.pop("RANSOMWARE_MONITOR_WORKDIR", None)
        try:
            self.assertEqual(util.default_workdir(SKILL), SKILL.resolve())
        finally:
            if old is not None:
                os.environ["RANSOMWARE_MONITOR_WORKDIR"] = old


class CrossAgentDocsTests(unittest.TestCase):
    def test_skill_md_documents_agents_and_workdir(self):
        text = (SKILL / "SKILL.md").read_text(encoding="utf-8")
        for marker in (".claude/skills", ".cursor/skills", ".agents/skills",
                       ".gemini/skills", ".opencode/skills", "CherryStudio",
                       "--target", "RANSOMWARE_MONITOR_WORKDIR", "install.py",
                       "跨 AI Agent"):
            self.assertIn(marker, text)

    def test_installer_lists_agents(self):
        proc = subprocess.run(
            [sys.executable, str(SKILL / "scripts" / "install.py"), "--list-agents"],
            capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for key in ("claude", "cursor", "codex", "gemini", "opencode",
                    "cherrystudio", "agents"):
            self.assertIn(f"[{key}]", proc.stdout)


if __name__ == "__main__":
    unittest.main()
