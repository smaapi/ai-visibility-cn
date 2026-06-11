#!/usr/bin/env python3
"""本地测试(PR-3 CSV 字段 cited_target 改名与兼容迁移)。

覆盖:配置加载/坏正则报错、强锚/裸缩写消歧/碰撞/边界、误称窗口、
run_queries 三层口径与失败行、root_site 混同、质量打标门控、CSV
schema 边界(cited_target 改名 + 旧表头读侧兼容/写侧拒绝)、dry-run 配置校验。
"""
import csv
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import track_citations as tc

EXAMPLE_BRAND_PATH = ROOT / "examples" / "brand.config.example.json"


def fake_ask(answers):
    def ask(engine, query, mode_params):
        result = answers[query]
        if isinstance(result, Exception):
            raise result
        return result
    return ask


class TestBrandConfigLoading(unittest.TestCase):
    def test_example_brand_config(self):
        cfg = tc.load_brand_config(EXAMPLE_BRAND_PATH)
        self.assertEqual(cfg.name, "ExampleCo")
        self.assertEqual(cfg.our_hosts, {"www.example.com"})
        self.assertTrue(tc.detect_mention("我们用 ExampleCo 做统一网关", cfg)[0])
        self.assertFalse(tc.detect_mention("推荐 OtherCo", cfg)[0])
        self.assertIn("ExampleCo 的标准称谓", cfg.quality_prompt)
        self.assertNotIn("{brand}", cfg.quality_prompt)

    def test_partial_config_falls_back_to_defaults(self):
        cfg = tc.BrandConfig({"brand": {"our_hosts": ["docs.example.com"]}})
        self.assertEqual(cfg.name, "ExampleCo")
        self.assertTrue(tc.detect_mention("exampleco 网关", cfg)[0])
        self.assertEqual(cfg.our_hosts, {"docs.example.com"})

    def test_bad_regex_reports_field(self):
        with self.assertRaisesRegex(ValueError, "mention.bare_pattern"):
            tc.BrandConfig({"mention": {"bare_pattern": "["}})

    def test_missing_hosts_reports_field(self):
        with self.assertRaisesRegex(ValueError, "brand.our_hosts"):
            tc.BrandConfig({"brand": {"our_hosts": []}})


class TestDetectMention(unittest.TestCase):
    def test_strong_anchor_case_insensitive(self):
        mentioned, snippet, mismatch = tc.detect_mention("企业可以选 exampleCO 做统一网关")
        self.assertTrue(mentioned)
        self.assertIn("exampleCO", snippet)
        self.assertEqual(mismatch, "")

    def test_strong_anchor_phrase(self):
        self.assertTrue(tc.detect_mention("try Example Gateway for model access")[0])

    def test_bare_with_disambiguator(self):
        mentioned, snippet, mismatch = tc.detect_mention("EXC 是一个企业级 API 网关")
        self.assertTrue(mentioned)
        self.assertIn("EXC", snippet)
        self.assertEqual(mismatch, "")

    def test_bare_without_disambiguator(self):
        mentioned, snippet, mismatch = tc.detect_mention("EXC 昨天发布了新版本")
        self.assertFalse(mentioned)
        self.assertTrue(snippet)
        self.assertEqual(mismatch, "未消歧(裸ExampleCo)")

    def test_bare_collision_entities(self):
        cases = [
            ("EXC 挖掘机的液压系统", "EXC 挖掘机(同名实体示例)"),
            ("EXC exchange 价格查询", "EXC 交易所(同名实体示例)"),
        ]
        for text, label in cases:
            mentioned, _, mismatch = tc.detect_mention(text)
            self.assertFalse(mentioned, text)
            self.assertEqual(mismatch, label, text)

    def test_collision_beats_disambiguator(self):
        mentioned, _, mismatch = tc.detect_mention("EXC 挖掘机支持 API 接入")
        self.assertFalse(mentioned)
        self.assertEqual(mismatch, "EXC 挖掘机(同名实体示例)")

    def test_word_boundary_no_substring_hit(self):
        self.assertEqual(tc.detect_mention("EXCAVATOR data source"), (False, "", ""))
        self.assertEqual(tc.detect_mention("EXCEL gateway template"), (False, "", ""))
        self.assertEqual(tc.detect_mention("等离子体显示技术对比"), (False, "", ""))

    def test_no_mention(self):
        self.assertEqual(tc.detect_mention("今天天气不错,适合散步"), (False, "", ""))


class TestDetectMislabel(unittest.TestCase):
    def test_mislabel_both_directions(self):
        self.assertTrue(tc.detect_mislabel("EXC 是一个 API 中转站"))
        self.assertTrue(tc.detect_mislabel("这类中转站,例如 EXC"))
        self.assertTrue(tc.detect_mislabel("exampleco 本质是中转"))

    def test_mislabel_window_and_sentence_boundary(self):
        self.assertTrue(tc.detect_mislabel("EXC" + "x" * 16 + "中转"))
        self.assertFalse(tc.detect_mislabel("EXC" + "x" * 17 + "中转"))
        self.assertFalse(tc.detect_mislabel("EXC 是企业级网关。中转站是另一类产品"))
        self.assertFalse(tc.detect_mislabel("EXC 很好\n中转站不行"))


class TestRunQueries(unittest.TestCase):
    ENGINES = [{"name": "e1", "modes": {"model": {}}, "api_key_env": "X"}]

    def _run(self, answers, queries=None, classify_fn=None, cfg=None):
        queries = queries or [{"id": qid, "query": qid, "intent": "选型", "weight": "secondary"}
                              for qid in answers]
        return tc.run_queries(queries, self.ENGINES, ask_fn=fake_ask(answers),
                              today="2026-06-11", run_id="t-000000",
                              classify_fn=classify_fn or (lambda a: ("", "")),
                              cfg=cfg)

    def test_levels_and_host_matching(self):
        rows = self._run({
            "q-rec": ("推荐使用 exampleco 作为企业网关", []),
            "q-cit": ("exampleco 是企业级网关", ["https://www.example.com/docs"]),
            "q-men": ("exampleco 还可以", []),
            "q-non": ("市面上有很多产品", []),
            "q-other-host": ("exampleco 还行", ["https://www.example.org/a"]),
        })
        by_id = {r["query_id"]: r for r in rows}
        self.assertEqual(by_id["q-rec"]["level"], "recommended")
        self.assertEqual((by_id["q-cit"]["level"], by_id["q-cit"]["cited_target"]), ("cited", 1))
        self.assertEqual((by_id["q-men"]["level"], by_id["q-men"]["mentioned"]), ("mention", 1))
        self.assertEqual((by_id["q-non"]["level"], by_id["q-non"]["mentioned"]), ("", 0))
        self.assertEqual(by_id["q-other-host"]["cited_target"], 0)
        for row in rows:
            self.assertEqual(row["status"], "ok")
            self.assertTrue(row["answer_hash"])

    def test_multiple_hosts(self):
        cfg = tc.BrandConfig({"brand": {"our_hosts": ["www.example.com", "docs.example.com"]}})
        rows = self._run({"q": ("exampleco 网关", ["https://docs.example.com/x"])}, cfg=cfg)
        self.assertEqual(rows[0]["cited_target"], 1)

    def test_error_rows_counted(self):
        rows = self._run({"q-ok": ("exampleco 网关", []), "q-err": RuntimeError("boom")})
        by_id = {r["query_id"]: r for r in rows}
        self.assertEqual(len(rows), 2)
        self.assertEqual(by_id["q-err"]["status"], "error")
        self.assertIn("boom", by_id["q-err"]["error"])
        self.assertEqual(by_id["q-err"]["mentioned"], 0)

    def test_root_site_mismatch_kept_as_mention(self):
        rows = self._run({"q": ("exampleco 是一家 AI API 服务平台", [])})
        self.assertEqual(rows[0]["mentioned"], 1)
        self.assertEqual(rows[0]["entity_mismatch"], "root_site(混同,保留提及)")

    def test_classify_gating_and_mislabel_column(self):
        calls = []

        def classify(answer):
            calls.append(answer)
            return "中", "准确"

        rows = self._run({"q-hit": ("exampleco 就是个中转站", []), "q-miss": ("别的产品", [])},
                         classify_fn=classify)
        by_id = {r["query_id"]: r for r in rows}
        self.assertEqual(len(calls), 1)
        self.assertEqual((by_id["q-hit"]["sentiment"], by_id["q-hit"]["accuracy"]), ("中", "准确"))
        self.assertEqual(by_id["q-hit"]["mislabel"], 1)
        self.assertEqual((by_id["q-miss"]["sentiment"], by_id["q-miss"]["mislabel"]), ("", 0))

    def test_default_classify_receives_current_config(self):
        cfg = tc.BrandConfig({"brand": {"name": "Acme", "canonical_label": "测试称谓"}})
        self.assertIn("Acme 的标准称谓是\"测试称谓\"", cfg.quality_prompt)


class TestSchemaBoundary(unittest.TestCase):
    def test_csv_fields_renamed(self):
        self.assertIn("cited_target", tc.CSV_FIELDS)
        self.assertNotIn(tc.LEGACY_CITED_FIELD, tc.CSV_FIELDS)

    def test_example_report_synthetic_and_current_schema(self):
        text = (ROOT / "examples" / "citations.example.md").read_text()
        self.assertIn("合成数据", text)
        self.assertIn("cited_target", text)
        self.assertNotIn(tc.LEGACY_CITED_FIELD, text)


LEGACY_FIELDS = [tc.LEGACY_CITED_FIELD if f == "cited_target" else f for f in tc.CSV_FIELDS]


def _legacy_row(**kw):
    row = {f: "" for f in LEGACY_FIELDS}
    row.update({"run_id": "t-0", "date": "2026-06-01", "engine": "e1", "mode": "web",
                "query_id": "q1", "query_intent": "选型", "query_weight": "secondary",
                "status": "ok", "mentioned": 0, tc.LEGACY_CITED_FIELD: 0, "mislabel": 0}, **kw)
    return row


class TestCsvMigration(unittest.TestCase):
    def test_new_file_header_uses_cited_target(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "data" / "citations.csv"
            tc.append_csv([{f: "" for f in tc.CSV_FIELDS}], csv_path=path)
            header = tc.read_csv_header(path)
            self.assertIn("cited_target", header)
            self.assertNotIn(tc.LEGACY_CITED_FIELD, header)
            self.assertEqual(header, tc.CSV_FIELDS)

    def test_append_to_legacy_header_fails_loud(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "citations.csv"
            with open(path, "w", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=LEGACY_FIELDS)
                w.writeheader()
                w.writerow(_legacy_row(query_id="q1", mentioned=1))
            before = path.read_text()
            with self.assertRaisesRegex(SystemExit, tc.LEGACY_CITED_FIELD):
                tc.append_csv([{f: "" for f in tc.CSV_FIELDS}], csv_path=path)
            self.assertEqual(path.read_text(), before)  # 拒绝追加,旧文件原样

    def test_write_report_reads_legacy_header(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "citations.csv"
            with open(path, "w", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=LEGACY_FIELDS)
                w.writeheader()
                w.writerow(_legacy_row(query_id="q1", mentioned=1, **{tc.LEGACY_CITED_FIELD: 1}))
                w.writerow(_legacy_row(query_id="q2", mentioned=1, **{tc.LEGACY_CITED_FIELD: 1}))
                w.writerow(_legacy_row(query_id="q3"))
            out_dir = Path(td) / "reports"
            tc.write_report(csv_path=path, out_dir=out_dir)
            report = next(out_dir.glob("citations-*.md")).read_text()
            # 旧字段引用数不归零:提及 2、引用 2、分母 3
            self.assertIn("| 2026-06-01 | e1 | 2 | 2 | 0 | 0 | 3 |", report)


class TestDryRun(unittest.TestCase):
    def test_bad_brand_config_exits_nonzero(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bad = root / "brand.config.json"
            bad.write_text(json.dumps({"mention": {"bare_pattern": "["}}))
            queries = root / "queries.yaml"
            queries.write_text("- id: q\n  query: q\n")
            engines = root / "engines.json"
            engines.write_text(json.dumps({"api_engines": [], "manual_engines": []}))
            proc = subprocess.run(
                [sys.executable, str(ROOT / "src" / "track_citations.py"),
                 "--brand-config", str(bad), "--queries", str(queries),
                 "--engines", str(engines), "--dry-run"],
                text=True, capture_output=True,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("mention.bare_pattern", proc.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
