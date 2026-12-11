"""imogui（統合の検査と読み物の組み立て）の試験。

標準ライブラリだけで動くこと・原文の照合・出典系統の数え方・読み物の安全（XSS・CSP・境界）・
終了コードの約束（0=PASS・1=検証 FAIL・2=実行エラー）を確かめる。"""

import ast
import contextlib
import copy
import hashlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "skills/imogui/scripts/imogui.py"


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


imogui = load(SCRIPT, "imogui_under_test")
palette = load(ROOT / "skills/imozuru/scripts/palette.py", "palette_for_imogui_test")

SOURCE_A = "\n".join(
    ["# 基礎の資料",
     "装置Xは電源を入れてから約30秒で安定する。",
     "安定後の誤差は±0.2 ℃ に収まった。",
     "別の検証では、同じ装置を3回測った。",
     "結果は再現した。",
     "- 5 mg の試料を使った。",
     "-5 mg は負号つきの別の値。"]
    + [f"MARK-{n:02d} 余白の行" for n in range(8, 21)]) + "\n"
SOURCE_B = "第二の独立した報告では、立ち上がりは31秒だった。\n同じ報告の続きで、再測定も31秒だった。\n"

BASE = {
    "schema_version": 1, "title": "装置Xの立ち上がり", "question": "装置Xはどれだけで安定するか", "profile": "standard",
    "date": "2026-12-03", "period": "2025年〜2026年",
    "thesis": {"statement": "装置Xは約30秒で安定し、誤差は小さい", "core_mechanism": "予熱で内部の温度が平衡へ向かう"},
    "naive_questions": [{"id": "Q0-1", "question": "なぜ30秒かかるのか", "answer": "内部が温まるまで待つため"}],
    "frameworks": [{"id": "M1", "name": "熱平衡の考え方", "summary": "温度が一定になるまで出力が動く",
                    "predictions": [{"pid": "M1.p1", "statement": "予熱が長いほど安定が早い", "registered": "before_facts",
                                     "verdict": "supported", "fact_ids": ["F1"]}]}],
    "facts": [
        {"id": "F1", "claim": "装置Xは約30秒で安定する", "value": "30秒", "source_type": "一次",
         "origin": "https://example.com/paper/1#sec2", "quote": {"file": "a.md", "line": 2, "text": "装置Xは電源を入れてから約30秒で安定する。"}},
        {"id": "F2", "claim": "安定後の誤差は0.2度以内", "value": "0.2", "source_type": "二次",
         "origin": "https://blog.example.org/post/", "quote": {"file": "a.md", "line": 3, "text": "安定後の誤差は±0.2 ℃ に収まった。"}},
        {"id": "F3", "claim": "別の報告でも立ち上がりは31秒", "value": "31", "source_type": "二次",
         "origin": "https://arxiv.org/abs/2401.01234v2", "quote": {"file": "b.txt", "line": 1, "text": "第二の独立した報告では、立ち上がりは31秒だった。"}},
    ],
    "insights": [
        {"id": "I1", "level": "observation", "statement": "約30秒で安定する", "status": "confirmed", "closure": "確定", "fact_ids": ["F1"]},
        {"id": "I2", "level": "mechanism", "statement": "誤差は小さく、別の報告も近い", "status": "confirmed", "closure": "確定", "fact_ids": ["F2", "F3"]},
        {"id": "I3", "level": "principle", "statement": "予熱が安定を決める", "status": "confirmed", "closure": "確定",
         "fact_ids": ["F1"], "frames": ["M1"], "predicts": ["M1.p1"]},
    ],
    "assumptions": [
        {"id": "A1", "statement": "測定の環境は室温である", "is_conventional": True, "status": "確認済み", "if_broken": "温度が違えば安定時間は変わる"},
        {"id": "A2", "statement": "資料の値は測定の誤りを含まない", "is_conventional": False, "status": "未確認", "if_broken": "結論の数値が動く"},
        {"id": "A3", "statement": "別の報告は同じ型の装置を測った", "is_conventional": False, "status": "未確認", "if_broken": "裏づけの一つが外れる"},
        {"id": "A4", "statement": "再現は偶然ではない", "is_conventional": False, "status": "未確認", "if_broken": "再現の主張が弱まる"},
    ],
    "steps": [
        {"id": "S1", "question": "装置Xはどれだけで安定するか", "conclusion": "約30秒", "assumption_ids": ["A1", "A2"],
         "support_fids": ["F1"], "insight_ids": ["I1"],
         "rejected_alternative": {"name": "電源の個体差で説明する", "strongest_case": "個体差が大きければ時間はばらつく", "why_rejected": "3回の測定が同じ結果に再現した"}},
        {"id": "S2", "question": "安定後の誤差はどの程度か", "conclusion": "0.2度以内", "assumption_ids": ["A3", "A4"],
         "support_fids": ["F2", "F3"], "insight_ids": ["I2", "I3"],
         "rejected_alternative": {"name": "測定器の誤差だけで説明する", "strongest_case": "器差が誤差の大半を占める可能性", "why_rejected": "別の報告も近い値で、器差だけでは説明できない"}},
    ],
    "audit": {"auditor_context": "independent_subagent", "findings": [{"id": "R1", "finding": "二次資料への依存が強い", "resolution": "一次の資料を足した"}]},
    "report": {
        "summary": {"answer": "装置Xは約30秒で安定する[1]。", "key_points": ["誤差は0.2度以内に収まる[2]。"], "next": ["別機種でも同じか"]},
        "sections": [
            {"step_id": "S1", "heading": "安定までの時間", "paragraphs": ["装置Xは約30秒で安定する[1]。"]},
            {"step_id": "S2", "heading": "誤差の大きさ", "paragraphs": ["誤差は0.2度以内に収まる[2][3]。"]},
        ],
        "footnotes": [
            {"n": 1, "text": "装置Xの公式の測定", "fact_ids": ["F1"]},
            {"n": 2, "text": "安定後の測定ブログ", "fact_ids": ["F2"]},
            {"n": 3, "text": "別の報告（プレプリント）", "fact_ids": ["F3"]},
        ],
        "topic_coverage": [{"request": "安定にかかる時間", "section_heading": "安定までの時間"},
                           {"request": "誤差", "section_heading": "誤差の大きさ"}],
    },
}


def base():
    return copy.deepcopy(BASE)


def light():
    d = base()
    d["profile"] = "light"
    d["assumptions"] = d["assumptions"][:2]
    d["assumptions"][0]["is_conventional"] = False
    d["steps"][1]["assumption_ids"] = ["A2"]
    return d


class Cli:
    """main() を同じプロセスで呼ぶ。終了コードと標準出力を返す"""

    @staticmethod
    def run(*argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = imogui.main([str(a) for a in argv])
        return code, out.getvalue(), err.getvalue()


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.topic = self.root / "topic"
        (self.topic / "sources").mkdir(parents=True)
        (self.topic / "sources/a.md").write_text(SOURCE_A, encoding="utf-8", newline="\n")
        (self.topic / "sources/b.txt").write_text(SOURCE_B, encoding="utf-8", newline="\n")

    def put(self, data):
        (self.topic / "synthesis.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8", newline="\n")

    def check(self, data=None, *extra):
        if data is not None:
            self.put(data)
        code, out, _ = Cli.run("check", self.topic, "--json", *extra)
        return code, json.loads(out)

    def assertFails(self, data, needle, *extra):
        code, res = self.check(data, *extra)
        self.assertEqual(code, 1, res)
        self.assertEqual(res["status"], "FAIL")
        self.assertTrue(any(needle in e for e in res["errors"]), f"{needle!r} が無い: {res['errors']}")
        return res

    def assertPasses(self, data, *extra):
        code, res = self.check(data, *extra)
        self.assertEqual((code, res["errors"]), (0, []), res)
        return res


class InitTests(Base):
    def test_init_writes_skeleton_that_fails_check_cleanly(self):
        fresh = self.root / "new-topic"
        code, out, _ = Cli.run("init", fresh)
        self.assertEqual(code, 0)
        skeleton = json.loads((fresh / "synthesis.json").read_text(encoding="utf-8"))
        self.assertEqual(skeleton["schema_version"], 1)
        code, out, _ = Cli.run("check", fresh, "--json")
        res = json.loads(out)
        self.assertEqual((code, res["status"]), (1, "FAIL"))
        self.assertEqual(set(res), {"status", "profile", "stats", "errors", "warnings", "strict"})

    def test_init_refuses_existing_unless_force(self):
        self.put({"keep": 1})
        code, _, err = Cli.run("init", self.topic)
        self.assertEqual(code, 2)
        self.assertIn("--force", err)
        self.assertEqual(json.loads((self.topic / "synthesis.json").read_text(encoding="utf-8")), {"keep": 1})
        self.assertEqual(Cli.run("init", self.topic, "--force")[0], 0)
        self.assertEqual(json.loads((self.topic / "synthesis.json").read_text(encoding="utf-8"))["schema_version"], 1)

    def test_init_custom_path_stays_inside_topic(self):
        self.assertEqual(Cli.run("init", self.topic, "--synthesis", self.topic / "alt.json")[0], 0)
        self.assertTrue((self.topic / "alt.json").is_file())
        self.assertEqual(Cli.run("init", self.topic, "--synthesis", self.root / "outside.json")[0], 2)
        self.assertFalse((self.root / "outside.json").exists())

    def test_init_does_not_follow_outward_symlink(self):
        outside = self.root / "victim.json"
        outside.write_text("{}", encoding="utf-8")
        try:
            os.symlink(outside, self.topic / "synthesis.json")
        except (OSError, NotImplementedError):
            self.skipTest("symlink が作れない")
        self.assertEqual(Cli.run("init", self.topic, "--force")[0], 2)
        self.assertEqual(outside.read_text(encoding="utf-8"), "{}")


class CheckTests(Base):
    def test_standard_light_deep_pass(self):
        res = self.assertPasses(base())
        self.assertEqual(res["status"], "PASS")
        self.assertEqual(res["profile"], "standard")
        self.assertEqual(res["stats"]["facts"], 3)
        self.assertEqual(res["stats"]["quotes_verified"], 3)
        self.assertEqual(res["stats"]["origins"], 3)
        deep = base()
        deep["profile"] = "deep"
        self.assertPasses(deep)
        res = self.assertPasses(light())
        self.assertTrue(any("通説" in w for w in res["warnings"]))

    def test_exit_two_for_runtime_errors(self):
        self.assertEqual(Cli.run("check", self.root / "missing")[0], 2)
        self.assertEqual(Cli.run("check", self.topic)[0], 2)  # synthesis が無い
        (self.topic / "synthesis.json").write_text("{not json", encoding="utf-8")
        code, out, _ = Cli.run("check", self.topic, "--json")
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out)["status"], "ERROR")
        (self.topic / "synthesis.json").write_text("[1, 2]", encoding="utf-8")
        self.assertEqual(Cli.run("check", self.topic)[0], 2)

    def test_duplicate_keys_and_nan_are_runtime_errors(self):
        (self.topic / "synthesis.json").write_text('{"title": "a", "title": "b"}', encoding="utf-8")
        code, _, err = Cli.run("check", self.topic)
        self.assertEqual(code, 2)
        self.assertIn("重複", err)
        (self.topic / "synthesis.json").write_text('{"title": NaN}', encoding="utf-8")
        self.assertEqual(Cli.run("check", self.topic)[0], 2)

    def test_abbreviated_options_are_rejected(self):
        self.put(base())
        for argv in (("check", self.topic, "--jso"), ("check", self.topic, "--stric"), ("init", self.topic, "--forc")):
            with self.assertRaises(SystemExit) as cm, contextlib.redirect_stderr(io.StringIO()):
                imogui.main([str(a) for a in argv])
            self.assertEqual(cm.exception.code, 2)

    def test_sources_and_synthesis_must_stay_inside_topic(self):
        self.put(base())
        other = self.root / "elsewhere"
        other.mkdir()
        self.assertEqual(Cli.run("check", self.topic, "--sources", other)[0], 2)
        shutil_target = self.root / "outside.json"
        shutil_target.write_text(json.dumps(base()), encoding="utf-8")
        self.assertEqual(Cli.run("check", self.topic, "--synthesis", shutil_target)[0], 2)
        self.assertEqual(Cli.run("check", self.topic, "--sources", self.topic)[0], 2)

    def test_sources_directory_symlinked_outward_is_runtime_error(self):
        self.put(base())
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "a.md").write_text(SOURCE_A, encoding="utf-8")
        (self.topic / "sources").rename(self.root / "moved")
        try:
            os.symlink(elsewhere, self.topic / "sources")
        except (OSError, NotImplementedError):
            self.skipTest("symlink が作れない")
        self.assertEqual(Cli.run("check", self.topic)[0], 2)

    def test_missing_sources_directory_fails_validation_not_runtime(self):
        self.put(base())
        for p in (self.topic / "sources").iterdir():
            p.unlink()
        (self.topic / "sources").rmdir()
        code, res = self.check()
        self.assertEqual(code, 1)
        self.assertTrue(any("sources" in e for e in res["errors"]))

    def test_type_garbage_never_crashes(self):
        junk = [123, "x", [], {}, None, True, [1, "a", None], {"a": 1}]
        runs = 0

        def variants(d):
            for key in list(d):
                for j in junk:
                    e = copy.deepcopy(d)
                    e[key] = j
                    yield e
                v = d[key]
                children = v.items() if isinstance(v, dict) else enumerate(v[:2]) if isinstance(v, list) else []
                for ck, cv in children:
                    for j in junk:
                        e = copy.deepcopy(d)
                        e[key][ck] = j
                        yield e
                    if isinstance(cv, dict):
                        for k2 in list(cv):
                            for j in junk[:5]:
                                e = copy.deepcopy(d)
                                e[key][ck][k2] = j
                                yield e
        for variant in variants(base()):
            self.put(variant)
            code, out, _ = Cli.run("check", self.topic, "--json")
            self.assertIn(code, (0, 1), json.dumps(variant, ensure_ascii=False)[:200])
            json.loads(out)
            runs += 1
        self.assertGreater(runs, 500)

    def test_check_writes_nothing(self):
        self.put(base())
        before = sorted(p.name for p in self.topic.iterdir())
        Cli.run("check", self.topic)
        self.assertEqual(before, sorted(p.name for p in self.topic.iterdir()))


class PathSafetyTests(Base):
    def with_file(self, name):
        d = base()
        d["facts"][0]["quote"]["file"] = name
        return d

    def test_unsafe_quote_file_names_fail(self):
        for name in ("../b.txt", "/etc/passwd", "C:\\Windows\\win.ini", "C:win.ini", "\\\\srv\\share\\a.md", "a\\..\\b.txt",
                     "sub/../a.md", "", "a\u0000.md", "a\u202e.md", "a\nb.md", "a.md:stream"):
            with self.subTest(name=name):
                self.assertFails(self.with_file(name), "[2]")

    def test_outward_symlink_is_rejected_and_inward_is_allowed(self):
        outside = self.root / "outside.md"
        outside.write_text(SOURCE_A, encoding="utf-8")
        try:
            os.symlink(outside, self.topic / "sources/leak.md")
            os.symlink(self.topic / "sources/a.md", self.topic / "sources/alias.md")
        except (OSError, NotImplementedError):
            self.skipTest("symlink が作れない")
        self.assertFails(self.with_file("leak.md"), "外向き symlink")
        self.assertPasses(self.with_file("alias.md"))

    def test_unicode_and_symbol_names_inside_sources_pass(self):
        name = "資料 (1)＋α_ü.md"
        (self.topic / "sources" / name).write_text(SOURCE_A, encoding="utf-8")
        (self.topic / "sources/sub dir").mkdir()
        (self.topic / "sources/sub dir/データ.md").write_text(SOURCE_A, encoding="utf-8")
        self.assertPasses(self.with_file(name))
        self.assertPasses(self.with_file("sub dir/データ.md"))

    def test_control_characters_in_any_text_fail(self):
        d = base()
        d["title"] = "題名\u0000"
        self.assertFails(d, "制御文字")
        d = base()
        d["report"]["sections"][0]["paragraphs"][0] = "本文\u202e反転[1]"
        self.assertFails(d, "Bidi")

    def test_rlm_in_foreign_quotes_is_allowed(self):
        (self.topic / "sources/ar.txt").write_text("مرحبا\u200f بالعالم\n", encoding="utf-8")
        d = base()
        d["facts"][0]["quote"] = {"file": "ar.txt", "line": 1, "text": "مرحبا\u200f بالعالم"}
        self.assertPasses(d)


class QuoteTests(Base):
    def quote(self, **kw):
        d = base()
        d["facts"][0]["quote"].update(kw)
        return d

    def test_two_line_buffer(self):
        self.assertPasses(self.quote(line=4))
        self.assertFails(self.quote(line=5), "原文に見つからない")

    def test_line_range_end_and_bad_lines(self):
        self.assertPasses(self.quote(line=2, end=3))
        for bad in (dict(line=0), dict(line=-1), dict(line="2"), dict(line=True), dict(line=999), dict(line=3, end=2), dict(end="x")):
            with self.subTest(bad=bad):
                self.assertFails(self.quote(**bad), "範囲外")

    def test_paraphrase_fails(self):
        self.assertFails(self.quote(text="装置Xは約30秒ほどで安定する。"), "原文に見つからない")

    def test_ellipsis_order(self):
        self.assertPasses(self.quote(text="装置Xは電源を入れてから…約30秒で安定する。"))
        self.assertFails(self.quote(text="約30秒で安定する。…装置Xは電源を入れてから"), "原文に見つからない")

    def test_nfc_normalization(self):
        (self.topic / "sources/fr.md").write_text("Un café résumé.\n", encoding="utf-8")
        d = base()
        d["facts"][0]["quote"] = {"file": "fr.md", "line": 1, "text": "caf\u00e9 r\u00e9sum\u00e9"}
        self.assertPasses(d)
        (self.topic / "sources/fr.md").write_text("Un cafe\u0301 re\u0301sume\u0301.\n", encoding="utf-8")
        self.assertPasses(d)

    def test_line_start_minus_is_kept(self):
        d = base()
        d["facts"][0]["quote"] = {"file": "a.md", "line": 6, "text": "5 mg の試料を使った。"}
        res = self.assertFails(d, "原文に見つからない")
        d["facts"][0]["quote"] = {"file": "a.md", "line": 6, "text": "- 5 mg の試料を使った。"}
        self.assertPasses(d)
        d["facts"][0]["quote"] = {"file": "a.md", "line": 7, "text": "-5 mg は負号つきの別の値。"}
        self.assertPasses(d)
        d["facts"][0]["quote"] = {"file": "a.md", "line": 7, "text": "5 mg は負号つきの別の値。"}
        self.assertFails(d, "原文に見つからない")

    def test_failed_quote_leaves_existing_outputs_untouched(self):
        self.put(base())
        for name in ("insight.md", "insight.html"):
            (self.topic / name).write_text("OLD", encoding="utf-8")
        broken = self.quote(text="言い換えた別の文")
        self.put(broken)
        code, _, _ = Cli.run("build", self.topic)
        self.assertEqual(code, 1)
        for name in ("insight.md", "insight.html"):
            self.assertEqual((self.topic / name).read_text(encoding="utf-8"), "OLD")


class OriginTests(Base):
    def test_normalize_origin(self):
        n = imogui.normalize_origin
        arxiv = {n(x) for x in ("https://arxiv.org/abs/2401.01234", "http://arxiv.org/abs/2401.01234v2", "https://arxiv.org/html/2401.01234v3",
                                "https://arxiv.org/pdf/2401.01234.pdf", "https://arxiv.org/pdf/2401.01234v1", "arXiv:2401.01234v5",
                                "https://www.arxiv.org/abs/2401.01234/#top")}
        self.assertEqual(arxiv, {"arxiv:2401.01234"})
        self.assertEqual(n("https://Example.com/a/b/#frag"), n("http://www.example.com/a/b"))
        self.assertNotEqual(n("https://example.com/a?x=1"), n("https://example.com/a?x=2"))
        for unknown in ("", "  ", "不明", "Unknown", None):
            self.assertEqual(n(unknown), "不明")
        self.assertEqual(n("Smith: 2020 の論文"), n("smith:  2020   の論文"))
        for bad in ("javascript:alert(1)", "data:text/html,x", "ftp://example.com/a", "file:///etc/passwd", "https://u:p@example.com/",
                    "https://example.com/a b", "https:///nohost", "a\u202eb"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                n(bad)

    def test_bad_origin_scheme_is_check_error(self):
        d = base()
        d["facts"][1]["origin"] = "javascript:alert(1)"
        self.assertFails(d, "スキーム")

    def test_secondary_single_origin_cannot_be_confirmed(self):
        d = base()
        d["facts"][2]["origin"] = "https://blog.example.org/post/#again"  # F2 と同じ系統
        self.assertFails(d, "独立した出典系統")
        d["facts"][2]["origin"] = "不明"
        d["facts"][1]["origin"] = ""
        self.assertFails(d, "独立した出典系統")  # 不明どうしは独立の根拠に数えない

    def test_arxiv_variants_count_as_one_origin(self):
        d = base()
        d["facts"][1]["origin"] = "https://arxiv.org/pdf/2401.01234v1"
        self.assertFails(d, "独立した出典系統")

    def test_primary_local_fact_is_enough_alone(self):
        d = base()
        d["insights"][1]["fact_ids"] = ["F1"]
        self.assertPasses(d)
        d["facts"][0]["source_type"] = "二次"
        self.assertFails(d, "独立した出典系統")

    def test_closure_status_contradictions(self):
        d = base()
        d["insights"][0]["status"] = "partial"
        self.assertFails(d, "「確定」なのに status")
        d = base()
        d["insights"][0].update(closure="棄却", status="confirmed")
        self.assertFails(d, "「棄却」なのに status")
        d = base()
        d["insights"][0].update(closure="棄却", status="refuted")
        self.assertPasses(d)

    def test_principle_rules(self):
        d = base()
        del d["insights"][2]["predicts"]
        self.assertFails(d, "予測が 1 件以上必要")
        d = base()
        d["insights"][2]["frames"] = ["M9"]
        self.assertFails(d, "実在しない理論の枠組み")
        d = base()
        d["frameworks"][0]["predictions"][0]["registered"] = "after_facts"
        self.assertFails(d, "before_facts")
        lite = light()
        lite["frameworks"][0]["predictions"][0]["registered"] = "after_facts"
        code, res = self.check(lite)
        self.assertEqual((code, res["errors"]), (0, []))
        self.assertTrue(any("before_facts" in w for w in res["warnings"]))
        self.assertEqual(self.check(lite, "--strict")[0], 1)

    def test_requires_mechanism_or_principle(self):
        d = base()
        d["insights"] = d["insights"][:1]
        d["steps"][1]["insight_ids"] = []
        self.assertFails(d, "mechanism か principle")


class StructureTests(Base):
    def test_vacuous_rejected_alternatives(self):
        for value in ("", "  ", "なし", "特になし", "N/A", "none", "—", "-", "無し。", None):
            for key in ("name", "strongest_case", "why_rejected"):
                with self.subTest(value=value, key=key):
                    d = base()
                    d["steps"][0]["rejected_alternative"][key] = value
                    self.assertFails(d, "rejected_alternative")
        d = base()
        del d["steps"][0]["rejected_alternative"]
        self.assertFails(d, "rejected_alternative")

    def test_assumption_counts_and_conventional(self):
        d = base()
        d["assumptions"] = d["assumptions"][:3]
        d["steps"][1]["assumption_ids"] = ["A3"]
        self.assertFails(d, "4 行以上")
        self.assertPasses(light())
        one = light()
        one["assumptions"] = one["assumptions"][:1]
        one["steps"][0]["assumption_ids"] = ["A1"]
        one["steps"][1]["assumption_ids"] = ["A1"]
        self.assertFails(one, "2 行以上")
        d = base()
        d["assumptions"][0]["is_conventional"] = False
        self.assertFails(d, "通説に当たる前提")

    def test_if_broken_and_assumption_ids(self):
        d = base()
        d["assumptions"][1]["if_broken"] = "なし"
        self.assertFails(d, "if_broken")
        d = base()
        del d["assumptions"][2]["if_broken"]
        self.assertFails(d, "if_broken")
        d = base()
        d["steps"][0]["assumption_ids"] = ["A1", "A9"]
        self.assertFails(d, "実在しない前提")

    def test_independent_audit(self):
        for ctx in ("", "self", None, "independent"):
            d = base()
            d["audit"]["auditor_context"] = ctx
            self.assertFails(d, "auditor_context")
        d = base()
        del d["audit"]["findings"]
        self.assertFails(d, "audit.findings")

    def test_duplicate_and_malformed_ids(self):
        d = base()
        d["facts"][1]["id"] = "F1"
        self.assertFails(d, "重複")
        d = base()
        d["facts"][1]["id"] = "fact-2"
        self.assertFails(d, "id は")

    def test_dropout_prevention(self):
        d = base()
        d["report"]["sections"][1]["step_id"] = "S1"
        self.assertFails(d, "steps[S2]")
        d = base()
        d["report"]["sections"][0]["step_id"] = "S9"
        self.assertFails(d, "step_id が実在しない")
        d = base()
        d["report"]["footnotes"][2]["fact_ids"] = ["F2"]  # F3 が注に入らず、同じ系統の事実も注にない
        self.assertFails(d, "F3 が注に入っておらず")
        d = base()
        d["report"]["footnotes"] = [d["report"]["footnotes"][1], d["report"]["footnotes"][2]]
        d["report"]["footnotes"][0]["n"], d["report"]["footnotes"][1]["n"] = 1, 2
        d["report"]["summary"]["answer"] = "装置Xは約30秒で安定する。"
        d["report"]["summary"]["key_points"] = ["誤差は0.2度以内に収まる[1]。"]
        d["report"]["sections"][0]["paragraphs"] = ["装置Xは約30秒で安定する。"]
        d["report"]["sections"][1]["paragraphs"] = ["誤差は0.2度以内に収まる[1][2]。"]
        self.assertFails(d, "どの注にも入っていない")
        d = base()
        d["report"]["topic_coverage"][0]["section_heading"] = "存在しない節"
        self.assertFails(d, "section_heading")

    def test_same_origin_sibling_covers_a_step_fact(self):
        d = base()
        d["facts"].append({"id": "F4", "claim": "再測定も31秒", "value": "31", "source_type": "二次", "origin": "https://arxiv.org/pdf/2401.01234.pdf",
                           "quote": {"file": "b.txt", "line": 2, "text": "同じ報告の続きで、再測定も31秒だった。"}})
        d["report"]["footnotes"][2]["fact_ids"] = ["F4"]
        self.assertPasses(d)


class BodyCleanlinessTests(Base):
    def with_paragraph(self, text):
        d = base()
        d["report"]["sections"][0]["paragraphs"] = [text]
        return d

    def test_internal_ids_in_body_fail_even_next_to_japanese(self):
        for text in ("F1によれば約30秒で安定する[1]。", "前提A4が崩れると変わる[1]。", "S1の結論[1]。", "I2とM1.p1[1]。", "Q0-1の問い[1]。", "R1の指摘[1]。"):
            with self.subTest(text=text):
                self.assertFails(self.with_paragraph(text), "漏れている")

    def test_legitimate_technical_terms_are_not_flagged(self):
        text = ("F1スコアと F1 score と F1-score と macro-F1 を比べ、M1チップ・M2チップ・M3チップ・M4チップ・M1 Mac で測り、"
                "A4用紙と A3 と A1サイズ、S3バケット、Amazon S3、セルA1に書く[1]。")
        res = self.assertPasses(self.with_paragraph(text))
        self.assertEqual(imogui.find_leaks(text), [])
        self.assertEqual(res["status"], "PASS")

    def test_mechanism_words_fail(self):
        for word in ("事実台帳", "インサイトの木", "verdicts.jsonl", "synthesis.json", "facts.jsonl", "sources.tsv"):
            with self.subTest(word=word):
                self.assertFails(self.with_paragraph(f"{word}を使った[1]。"), "漏れている")

    def test_general_words_are_not_mechanism_words(self):
        """「チェックポイント」「steer」「照合済み」「検索役」は普通の文章に出る語で、止めない"""
        for word in ("チェックポイント", "steer", "照合済み", "検索役"):
            with self.subTest(word=word):
                self.assertPasses(self.with_paragraph(f"{word}を使った[1]。"))
        self.assertEqual(imogui.find_leaks("steering wheel と steer された"), [])

    def test_leaks_are_checked_in_summary_footnotes_and_headings_too(self):
        d = base()
        d["report"]["summary"]["answer"] = "結論は F1 に基づく[1]。"
        self.assertFails(d, "report.summary.answer")
        d = base()
        d["report"]["footnotes"][0]["text"] = "事実台帳の F1"
        self.assertFails(d, "report.footnotes")
        d = base()
        d["report"]["sections"][0]["heading"] = "S1 の節"
        d["report"]["topic_coverage"][0]["section_heading"] = "S1 の節"
        self.assertFails(d, ".heading")


class FootnoteTests(Base):
    def test_skipped_number(self):
        d = base()
        d["report"]["sections"][1]["paragraphs"] = ["誤差は0.2度以内に収まる[2][4]。"]
        d["report"]["footnotes"][2]["n"] = 4
        self.assertFails(d, "飛ばずに")

    def test_undefined_call(self):
        d = base()
        d["report"]["sections"][0]["paragraphs"] = ["装置Xは約30秒で安定する[1][9]。"]
        self.assertFails(d, "[9] を呼んでいる")

    def test_unused_footnote(self):
        d = base()
        d["report"]["footnotes"].append({"n": 4, "text": "余った注", "fact_ids": ["F1"]})
        self.assertFails(d, "注 4")

    def test_reversed_order(self):
        d = base()
        d["report"]["summary"]["answer"] = "装置Xは約30秒で安定する[2]。"
        d["report"]["summary"]["key_points"] = ["誤差は0.2度以内に収まる[1]。"]
        self.assertFails(d, "初出の順")

    def test_duplicate_footnote_and_bad_fact_ids(self):
        d = base()
        d["report"]["footnotes"][1]["n"] = 1
        self.assertFails(d, "重複")
        d = base()
        d["report"]["footnotes"][0]["fact_ids"] = []
        self.assertFails(d, "事実が 1 件以上")
        d = base()
        d["report"]["footnotes"][0]["fact_ids"] = ["F9"]
        self.assertFails(d, "実在しない事実")

    def test_bracketed_zero_is_a_call_but_fullwidth_brackets_are_text(self):
        """本文の arr[0] は注 0 の呼び出しと見なされる。注の呼び出しでない角括弧の数は、全角で書く"""
        d = base()
        d["report"]["sections"][0]["paragraphs"] = ["装置Xは約30秒で安定する[1]。配列の先頭は arr[0] と書く。"]
        self.assertFails(d, "[0] を呼んでいる")
        d["report"]["sections"][0]["paragraphs"] = ["装置Xは約30秒で安定する[1]。配列の先頭は arr\uff3b0\uff3d と書く。"]
        self.assertPasses(d)

    def test_repeated_calls_are_fine(self):
        d = base()
        d["report"]["sections"][0]["paragraphs"] = ["装置Xは約30秒で安定する[1]。もう一度[1]。"]
        self.assertPasses(d)


class NumberWarningTests(Base):
    def para(self, text):
        d = base()
        d["report"]["sections"][0]["paragraphs"] = [text]
        return d

    def test_unbacked_measurement_warns_and_strict_fails(self):
        d = self.para("処理は12.5%速くなった[1]。")
        code, res = self.check(d)
        self.assertEqual((code, res["errors"]), (0, []))
        self.assertTrue(any("12.5" in w for w in res["warnings"]))
        self.assertEqual(self.check(d, "--strict")[0], 1)
        self.assertEqual(self.check(d, "--strict")[1]["status"], "FAIL")

    def test_years_counts_and_ranks_do_not_warn(self):
        code, res = self.check(self.para("2024年に3件、1位の報告があった[1]。"))
        self.assertEqual((code, res["warnings"]), (0, []))

    def test_backed_numbers_do_not_warn(self):
        code, res = self.check(self.para("約30秒で安定し、31秒の報告もある[1][3]。"))
        self.assertEqual(res["warnings"], [])
        self.assertEqual(imogui.measured_numbers("1,250 MB と 3.5倍と 12%"), ["1250", "3.5", "12"])
        self.assertEqual(imogui.measured_numbers("2026-12-03 に v2.3.1 で[4]"), [])


class BuildTests(Base):
    def build(self, data=None, *extra):
        if data is not None:
            self.put(data)
        code, out, err = Cli.run("build", self.topic, *extra)
        return code, out

    def outputs(self):
        return ((self.topic / "insight.md").read_text(encoding="utf-8"), (self.topic / "insight.html").read_text(encoding="utf-8"))

    def test_build_writes_markdown_and_html_atomically(self):
        code, _ = self.build(base())
        self.assertEqual(code, 0)
        md, page = self.outputs()
        self.assertEqual(sorted(p.name for p in self.topic.iterdir() if p.name.startswith(".")), [])
        self.assertNotIn("\r", md + page)
        headings = [ln for ln in md.splitlines() if ln.startswith("## ") or ln.startswith("# ")]
        self.assertEqual(headings, ["# 装置Xの立ち上がり", "## 要約", "## 安定までの時間", "## 誤差の大きさ", "## 前提と覆しうるもの",
                                    "## 依頼の項目への対応", "## 注", "## 付録"])
        for text in ("調査日: 2026-12-03", "プロファイル: standard", "中心の機構: 予熱", "[1] 装置Xの公式の測定", "### A. 論理の地図",
                     "### B. 理論・枠組みと予測判定表", "### C. 出典系統と原文行の対応表", "### D. 独立監査ログ", "independent_subagent"):
            self.assertIn(text, md)
        self.assertIn("---\n\n## 付録", md)
        self.assertIn("| 測定の環境は室温である | 通説 |", md)

    def test_single_source_label(self):
        self.build(base())
        md, page = self.outputs()
        self.assertIn("#### S1 装置Xはどれだけで安定するか", md)
        self.assertRegex(md, r"根拠の事実: F1 ［単独出典］")
        self.assertNotRegex(md, r"根拠の事実: F2、F3 ［単独出典］")
        self.assertIn("I1（observation・confirmed・確定）約30秒で安定する 根拠: F1 ［単独出典］", md)
        self.assertEqual(page.count('class="solo"'), 3)  # S1 と I1 と I3（F1 だけが根拠）の 3 つ

    def test_html_security_headers_and_script_hash(self):
        self.build(base())
        _, page = self.outputs()
        csp = re.search(r'http-equiv="Content-Security-Policy" content="([^"]+)"', page).group(1)
        self.assertIn("default-src 'none'", csp)
        self.assertIn("img-src data:", csp)
        self.assertIn("base-uri 'none'", csp)
        self.assertNotIn("unsafe-eval", csp)
        scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
        self.assertEqual(len(scripts), 1)
        digest = "sha256-" + __import__("base64").b64encode(hashlib.sha256(scripts[0].encode()).digest()).decode()
        self.assertIn(f"script-src '{digest}'", csp)
        self.assertNotRegex(page, r"\son\w+\s*=")
        self.assertEqual(page.count("<script"), 1)

    def test_html_escapes_untrusted_text(self):
        (self.topic / "sources/a.md").write_text(SOURCE_A.replace("装置Xは電源を入れてから", "<img src=x onerror=alert(1)>"), encoding="utf-8")
        d = base()
        d["title"] = "<script>alert(1)</script>"
        d["facts"][0]["quote"]["text"] = "<img src=x onerror=alert(1)>約30秒で安定する。"
        d["facts"][0]["origin"] = "自分の測定 <b>強調</b>"
        d["facts"][0]["claim"] = "装置Xは約30秒で安定する\"><svg onload=1>"
        d["report"]["footnotes"][0]["text"] = "注\"><a href=javascript:alert(1)>x</a>"
        d["report"]["sections"][0]["paragraphs"] = ["本文 <iframe src=//evil></iframe> [1]"]
        d["thesis"]["core_mechanism"] = "機構</dd><script>1</script>"
        d["audit"]["findings"] = ["<script>x</script>"]
        d["facts"][0]["source_type"] = "一次"
        self.assertEqual(self.build(d)[0], 0)
        _, page = self.outputs()
        for needle in ("<img", "<iframe", "<svg", "<b>強調", "<a href=javascript", "<script>alert", "<script>1<", "<script>x<"):
            self.assertNotIn(needle, page)
        self.assertEqual(page.count("<script"), 1)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page)

    def test_unsafe_links_are_not_rendered(self):
        d = base()
        d["facts"][0]["url"] = "javascript:alert(1)"
        self.assertFails(d, "url は http(s)")
        d = base()
        d["facts"][0]["url"] = "https://example.com/paper/1?x=1&y=2"
        self.build(d)
        md, page = self.outputs()
        self.assertIn('href="https://example.com/paper/1?x=1&amp;y=2" target="_blank" rel="noopener noreferrer"', page)
        self.assertIn("<https://example.com/paper/1?x=1&y=2>", md)

    def test_footnote_links_and_quote_context(self):
        self.build(base())
        _, page = self.outputs()
        self.assertIn('<a class="fn" href="#fn-1" id="ref-1">[1]</a>', page)
        self.assertIn('<details id="fn-2">', page)
        self.assertEqual(page.count('id="ref-1"'), 1)
        # F2（3 行目）の前後 6 行は 9 行目まで。10 行目は出さない
        self.assertIn("MARK-09", page)
        self.assertNotIn("MARK-10", page)
        self.assertIn('<span class="hit"><b>3</b> 安定後の誤差は±0.2 ℃ に収まった。</span>', page)
        self.assertIn("前後を読む（1〜9行）", page)
        self.assertEqual(page.count('<details class="app">'), 4)
        self.assertNotIn('<details class="app" open', page)

    def test_oklch_values_come_from_palette(self):
        self.build(base())
        md, page = self.outputs()
        used = set(re.findall(r"oklch\([^)]*\)", page))
        self.assertTrue(used)
        self.assertLessEqual(used, palette.all_values())
        self.assertIsNone(re.search(r"[:\s,(]#[0-9a-fA-F]{3,8}\b", re.sub(r"href=\"#[^\"]*\"", "", page)))
        self.assertNotRegex(page, r":\s*(white|black|gray|grey|red|blue|green)\b")

    def test_embedded_swatch_matches_palette(self):
        for key, value in imogui.SWATCH.items():
            self.assertEqual(palette.SWATCH[key], value, key)
        for role, key in imogui.ROLES.items():
            if role in palette.DOC_LIGHT:
                self.assertEqual(palette.DOC_LIGHT[role], key, role)
        self.assertEqual(palette.DOC_LIGHT["bg"], "ivory-2")

    def test_texture_fallback_without_neighbour_assets(self):
        self.build(base())
        _, with_png = self.outputs()
        self.assertIn("data:image/png;base64", with_png)
        empty = self.root / "no-assets"
        empty.mkdir()
        with mock.patch.object(imogui, "ASSETS", empty):
            self.build(base())
        _, flat = self.outputs()
        self.assertNotIn("data:image/png", flat)
        self.assertIn("background-image:none", flat)
        fake = self.root / "fake-assets"
        fake.mkdir()
        (fake / "cork.png").write_bytes(b"not a png")
        with mock.patch.object(imogui, "ASSETS", fake):
            self.build(base())
        self.assertNotIn("data:image/png", self.outputs()[1])

    def test_strict_warning_blocks_build_without_writing(self):
        d = base()
        d["report"]["sections"][0]["paragraphs"] = ["処理は12.5%速くなった[1]。"]
        code, _ = self.build(d, "--strict")
        self.assertEqual(code, 1)
        self.assertFalse((self.topic / "insight.md").exists())
        self.assertFalse((self.topic / "insight.html").exists())
        self.assertEqual(self.build(d)[0], 0)

    def test_build_json_reports_written_files(self):
        code, out = self.build(base(), "--json")
        res = json.loads(out)
        self.assertEqual((code, res["status"]), (0, "PASS"))
        self.assertEqual([Path(p).name for p in res["written"]], ["insight.md", "insight.html"])

    def test_output_symlink_pointing_outward_is_rejected(self):
        victim = self.root / "victim.txt"
        victim.write_text("keep", encoding="utf-8")
        try:
            os.symlink(victim, self.topic / "insight.md")
        except (OSError, NotImplementedError):
            self.skipTest("symlink が作れない")
        code, _ = self.build(base())
        self.assertEqual(code, 2)
        self.assertEqual(victim.read_text(encoding="utf-8"), "keep")
        self.assertFalse((self.topic / "insight.html").exists())

    def test_rebuild_replaces_previous_output(self):
        self.build(base())
        d = base()
        d["title"] = "別の題名"
        self.build(d)
        self.assertTrue(self.outputs()[0].startswith("# 別の題名"))


class InitBoundaryTests(Base):
    def test_outside_synthesis_leaves_no_directory_behind(self):
        fresh = self.root / "newdir"
        code, _, _ = Cli.run("init", fresh, "--synthesis", self.root / "outside.json")
        self.assertEqual(code, 2)
        self.assertFalse(fresh.exists())
        self.assertFalse((self.root / "outside.json").exists())

    def test_inward_symlink_target_is_never_written(self):
        keep = self.topic / "keep.json"
        keep.write_text('{"keep": 1}', encoding="utf-8")
        try:
            os.symlink(keep, self.topic / "alias.json")
        except (OSError, NotImplementedError):
            self.skipTest("symlink が作れない")
        for extra in ((), ("--force",)):
            with self.subTest(extra=extra):
                code, _, err = Cli.run("init", self.topic, "--synthesis", self.topic / "alias.json", *extra)
                self.assertEqual(code, 2, err)
                self.assertEqual(keep.read_text(encoding="utf-8"), '{"keep": 1}')

    def test_sources_directory_is_read_only_for_init(self):
        for target in (self.topic / "sources/s.json", self.topic / "sources/a.md", self.topic / "sources"):
            with self.subTest(target=target.name):
                before = (self.topic / "sources/a.md").read_bytes()
                self.assertEqual(Cli.run("init", self.topic, "--synthesis", target, "--force")[0], 2)
                self.assertEqual((self.topic / "sources/a.md").read_bytes(), before)
        self.assertFalse((self.topic / "sources/s.json").exists())

    def test_symlinked_directory_into_sources_is_rejected(self):
        try:
            os.symlink(self.topic / "sources", self.topic / "via")
        except (OSError, NotImplementedError):
            self.skipTest("symlink が作れない")
        self.assertEqual(Cli.run("init", self.topic, "--synthesis", self.topic / "via/s.json")[0], 2)
        self.assertFalse((self.topic / "sources/s.json").exists())

    def test_creation_is_exclusive_even_if_the_file_appears_late(self):
        """検査のときは無く、書く直前に別のプロセスが作った場合でも、上書きしない"""
        target = self.topic / "synthesis.json"
        target.write_text('{"other": 1}', encoding="utf-8")
        with mock.patch.object(imogui.os.path, "lexists", return_value=False):
            code, _, err = Cli.run("init", self.topic)
        self.assertEqual(code, 2)
        self.assertIn("--force", err)
        self.assertEqual(target.read_text(encoding="utf-8"), '{"other": 1}')


class AtomicWriteTests(Base):
    def pair(self):
        return [(self.topic / "insight.md", "NEW-MD\n"), (self.topic / "insight.html", "NEW-HTML\n")]

    def failing_second_replace(self):
        real_replace, calls = os.replace, []

        def replace(src, dst):
            calls.append(dst)
            if len(calls) == 2:
                raise OSError("置き換えに失敗した（試験）")
            return real_replace(src, dst)
        return mock.patch.object(imogui.os, "replace", side_effect=replace)

    def leftovers(self):
        return sorted(p.name for p in self.topic.iterdir() if p.name.startswith("."))

    def test_second_replace_failure_restores_the_first_file(self):
        (self.topic / "insight.md").write_text("OLD-MD\n", encoding="utf-8", newline="\n")
        (self.topic / "insight.html").write_text("OLD-HTML\n", encoding="utf-8", newline="\n")
        with self.failing_second_replace(), self.assertRaises(OSError):
            imogui.write_atomic_pair(self.pair())
        self.assertEqual((self.topic / "insight.md").read_text(encoding="utf-8"), "OLD-MD\n")
        self.assertEqual((self.topic / "insight.html").read_text(encoding="utf-8"), "OLD-HTML\n")
        self.assertEqual(self.leftovers(), [])

    def test_second_replace_failure_removes_a_newly_created_first_file(self):
        with self.failing_second_replace(), self.assertRaises(OSError):
            imogui.write_atomic_pair(self.pair())
        self.assertFalse((self.topic / "insight.md").exists())
        self.assertFalse((self.topic / "insight.html").exists())
        self.assertEqual(self.leftovers(), [])

    @unittest.skipIf(os.name == "nt", "POSIX の権限だけを見る")
    def test_new_files_follow_umask_and_existing_mode_is_kept(self):
        old = os.umask(0o022)
        try:
            imogui.write_atomic_pair(self.pair())
            self.assertEqual(os.stat(self.topic / "insight.md").st_mode & 0o777, 0o644)
            os.chmod(self.topic / "insight.md", 0o640)
            imogui.write_atomic_pair(self.pair())
            self.assertEqual(os.stat(self.topic / "insight.md").st_mode & 0o777, 0o640)
            self.assertEqual(os.stat(self.topic / "insight.html").st_mode & 0o777, 0o644)
        finally:
            os.umask(old)

    def test_build_failure_midway_keeps_previous_outputs(self):
        self.put(base())
        for name in ("insight.md", "insight.html"):
            (self.topic / name).write_text("OLD", encoding="utf-8")
        with self.failing_second_replace():
            code, _, _ = Cli.run("build", self.topic)
        self.assertEqual(code, 2)
        for name in ("insight.md", "insight.html"):
            self.assertEqual((self.topic / name).read_text(encoding="utf-8"), "OLD")


class NumericQuoteBoundaryTests(Base):
    def quote(self, source, text):
        (self.topic / "sources/n.md").write_text(source, encoding="utf-8", newline="\n")
        d = base()
        d["facts"][0]["quote"] = {"file": "n.md", "line": 1, "text": text}
        return d

    def test_partial_number_after_minus_or_digits_is_rejected(self):
        minus = "−"
        self.assertFails(self.quote(f"測定値は {minus}12 mg だった。\n", "2 mg だった。"), "原文に見つからない")
        self.assertFails(self.quote("用量は 1.5 mg だった。\n", "5 mg だった。"), "原文に見つからない")
        self.assertFails(self.quote("用量は 0.5 mg だった。\n", ".5 mg だった。"), "原文に見つからない")
        self.assertFails(self.quote("ID は 112 mg だった。\n", "12 mg だった。"), "原文に見つからない")

    def test_legitimate_number_quotes_still_pass(self):
        minus = "−"
        self.assertPasses(self.quote(f"測定値は {minus}12 mg だった。\n", f"{minus}12 mg だった。"))
        self.assertPasses(self.quote("用量は 1.5 mg だった。\n", "1.5 mg だった。"))
        self.assertPasses(self.quote("用量は 12 mg だった。\n", "12 mg だった。"))
        self.assertPasses(self.quote("用量は 12 mg だった。\n", "用量は 12 mg だった。"))


class OriginNormalizationTests(Base):
    def test_doi_forms_are_one_origin(self):
        n = imogui.normalize_origin
        forms = ("https://doi.org/10.1000/ABC%2Fdef", "https://dx.doi.org/10.1000/abc/def.", "doi:10.1000/ABC/def",
                 "DOI: 10.1000/abc/def/", "http://www.doi.org/10.1000/abc/def#x")
        self.assertEqual({n(f) for f in forms}, {"doi:10.1000/abc/def"})

    def test_arxiv_doi_is_the_arxiv_origin(self):
        n = imogui.normalize_origin
        forms = ("https://doi.org/10.48550/arXiv.2401.01234", "doi:10.48550/arxiv.2401.01234v3", "arXiv:2401.01234v2",
                 "https://arxiv.org/abs/2401.01234")
        self.assertEqual({n(f) for f in forms}, {"arxiv:2401.01234"})

    def test_tracking_parameters_and_mobile_host_are_dropped(self):
        n = imogui.normalize_origin
        self.assertEqual(n("https://m.example.com/a/?utm_source=x&id=3&fbclid=abc&gclid=1&UTM_medium=z"), "example.com/a?id=3")
        self.assertEqual(n("https://example.com/a?utm_campaign=x"), n("https://www.example.com/a/"))
        self.assertNotEqual(n("https://example.com/a?id=3"), n("https://example.com/a?id=4"))
        self.assertEqual(n("https://m.com/x"), "m.com/x")

    def test_free_text_with_a_colon_and_a_space_is_not_a_scheme(self):
        n = imogui.normalize_origin
        self.assertEqual(n("Data: 総務省統計局 2023"), "data: 総務省統計局 2023")
        self.assertEqual(n("file: 社内資料"), "file: 社内資料")
        d = base()
        d["facts"][1]["origin"] = "Data: 総務省統計局 2023"
        self.assertPasses(d)
        for bad in ("data:text/html,x", "file:///etc/passwd", "file:"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                n(bad)

    def test_doi_and_url_of_one_paper_do_not_count_as_two_origins(self):
        d = base()
        d["facts"][1]["origin"] = "doi:10.1000/paper"
        d["facts"][2]["origin"] = "https://doi.org/10.1000/PAPER"
        self.assertFails(d, "独立した出典系統")


class PrincipleAndPredictionTests(Base):
    def test_supported_or_contradicted_prediction_needs_facts(self):
        for verdict in ("supported", "contradicted"):
            with self.subTest(verdict=verdict):
                d = base()
                d["frameworks"][0]["predictions"][0].update(verdict=verdict, fact_ids=[])
                self.assertFails(d, "事実が 1 件以上必要")
                d = base()
                d["frameworks"][0]["predictions"][0].update(verdict=verdict)
                del d["frameworks"][0]["predictions"][0]["fact_ids"]
                self.assertFails(d, "事実が 1 件以上必要")
                d = base()
                d["frameworks"][0]["predictions"][0].update(verdict=verdict, fact_ids=["F9"])
                self.assertFails(d, "実在しない事実")
        for verdict in ("pending", "inconclusive"):
            with self.subTest(verdict=verdict):
                d = base()
                d["frameworks"][0]["predictions"][0].update(verdict=verdict, fact_ids=[])
                d["insights"][2].update(status="partial", closure="条件付き")
                self.assertPasses(d)

    def two_frameworks(self):
        d = base()
        d["frameworks"].append({"id": "M2", "name": "別の考え方", "predictions": [
            {"pid": "M2.p1", "statement": "別の予測", "registered": "before_facts", "verdict": "pending"}]})
        return d

    def test_predicts_must_belong_to_the_frames_of_the_same_node(self):
        d = self.two_frameworks()
        d["insights"][2]["predicts"] = ["M1.p1", "M2.p1"]  # frames は M1 だけ
        self.assertFails(d, "frames に挙げた枠組みのどれにも属していない")
        d = self.two_frameworks()
        d["insights"][2]["frames"] = ["M2"]  # 支持された予測 M1.p1 は M2 の予測ではない
        self.assertFails(d, "M1.p1 が、frames に挙げた枠組みのどれにも属していない")
        d = self.two_frameworks()
        d["insights"][2]["frames"] = ["M1", "M2"]
        d["insights"][2]["predicts"] = ["M1.p1", "M2.p1"]
        self.assertPasses(d)


class SectionEvidenceTests(Base):
    def test_a_step_needs_its_own_section_to_call_its_evidence(self):
        d = base()
        # 節 S2 は F2・F3 を根拠にするが、本文で呼ぶのは F1 の注だけ。F2・F3 の注は節 S1 が呼ぶ（文書全体では足りている）
        d["report"]["sections"][0]["paragraphs"] = ["装置Xは約30秒で安定し、誤差は0.2度以内に収まる[1][2][3]。"]
        d["report"]["sections"][1]["paragraphs"] = ["誤差の大きさは、もう一度[1]で見る。"]
        self.assertFails(d, "この step の節が本文で呼ぶ注に")

    def test_one_covering_note_in_the_section_is_enough(self):
        d = base()
        d["report"]["sections"][1]["paragraphs"] = ["誤差は0.2度以内に収まる[2]。"]
        d["report"]["sections"][0]["paragraphs"] = ["装置Xは約30秒で安定する[1]。別の報告も31秒だった[3]。"]
        self.assertPasses(d)

    def test_step_fact_covered_only_through_a_same_origin_note(self):
        """根拠の事実が注に直接は入っておらず、同じ独立した出典系統の別の事実だけが注に入っている場合も満たす"""
        d = base()
        d["facts"].append({"id": "F4", "claim": "再測定も31秒", "value": "31", "source_type": "二次", "origin": "arxiv:2401.01234",
                           "quote": {"file": "b.txt", "line": 2, "text": "同じ報告の続きで、再測定も31秒だった。"}})
        d["steps"][1]["support_fids"] = ["F3"]
        d["report"]["footnotes"][1]["fact_ids"] = ["F4"]
        d["report"]["footnotes"][2]["fact_ids"] = ["F4"]
        self.assertPasses(d)
        d["facts"][3]["origin"] = "arxiv:2401.99999"  # 系統が違えば、F3 は誰にも覆われない
        self.assertFails(d, "どの注にも入っていない")

    def test_same_independent_origin_in_the_section_covers(self):
        d = base()
        d["facts"].append({"id": "F4", "claim": "再測定も31秒", "value": "31", "source_type": "二次", "origin": "arxiv:2401.01234",
                           "quote": {"file": "b.txt", "line": 2, "text": "同じ報告の続きで、再測定も31秒だった。"}})
        d["report"]["footnotes"][2]["fact_ids"] = ["F4"]
        self.assertPasses(d)

    def test_empty_topic_coverage_is_rejected(self):
        d = base()
        d["report"]["topic_coverage"] = []
        self.assertFails(d, "1 件以上必要")


class InternalIdScopeTests(Base):
    def with_paragraph(self, text, **extra):
        d = base()
        d["report"]["sections"][0]["paragraphs"] = [text]
        d.update(extra)
        return d

    def test_ids_that_do_not_exist_in_this_synthesis_are_not_leaks(self):
        text = "NVIDIA A100 と Microsoft M365、Galaxy S24、R246 の比較。免疫チェックポイント阻害薬と F9 の話[1]。"
        self.assertPasses(self.with_paragraph(text))
        self.assertEqual(imogui.find_leaks(text, {"F1", "S1"}), [])

    def test_existing_ids_are_still_leaks(self):
        for text in ("F2 に基づく[1]。", "S2の結論[1]。", "M1の考え方[1]。", "R1の指摘[1]。", "M1.p9の予測[1]。"):
            with self.subTest(text=text):
                self.assertFails(self.with_paragraph(text), "漏れている")

    def test_allowed_terms_let_a_coincidental_id_through(self):
        self.assertFails(self.with_paragraph("F2 という型番の部品[1]。"), "漏れている")
        self.assertPasses(self.with_paragraph("F2 という型番の部品[1]。", allowed_terms=["F2"]))
        # 許した語の前後が英数字でつながっているものは、別の語として扱う
        self.assertFails(self.with_paragraph("F2 という型番と F1 の部品[1]。", allowed_terms=["F2"]), "F1")
        # 仕組みの言葉は、許可の対象にならない
        self.assertFails(self.with_paragraph("事実台帳の話[1]。", allowed_terms=["事実台帳"]), "漏れている")

    def test_bad_allowed_terms_fail_the_shape_check(self):
        for bad in ("F1", [1], [""], ["x" * 41], {"a": 1}, [["F1"]]):
            with self.subTest(bad=repr(bad)):
                self.assertFails(self.with_paragraph("本文[1]。", allowed_terms=bad), "allowed_terms")


class NumberEvidenceTests(Base):
    def para(self, *paragraphs):
        d = base()
        d["report"]["sections"][0]["paragraphs"] = list(paragraphs)
        return d

    def test_measurement_without_any_footnote_call_warns(self):
        code, res = self.check(self.para("装置Xは約30秒で安定する[1]。", "処理は12.5%速くなった。"))
        self.assertEqual((code, res["errors"]), (0, []))
        self.assertTrue(any("注の呼び出し" in w and "12.5" in w for w in res["warnings"]), res["warnings"])
        self.assertEqual(self.check(self.para("装置Xは約30秒で安定する[1]。", "処理は12.5%速くなった。"), "--strict")[0], 1)

    def test_years_and_counts_without_footnotes_do_not_warn(self):
        code, res = self.check(self.para("装置Xは約30秒で安定する[1]。", "2024年に3件の報告があった。"))
        self.assertEqual((code, res["warnings"]), (0, []))

    def test_number_match_respects_token_boundaries(self):
        d = self.para("処理は12%速くなった[1]。")
        d["facts"][0]["claim"] = "装置Xは約112秒で安定する"  # 112 の中に 12 がある
        d["facts"][0]["value"] = "30秒"
        code, res = self.check(d)
        self.assertTrue(any("数値 12 が" in w for w in res["warnings"]), res["warnings"])
        d["facts"][0]["value"] = "12%"
        code, res = self.check(d)
        self.assertFalse(any("数値 12 が" in w for w in res["warnings"]), res["warnings"])
        d = self.para("処理は1.5倍になった[1]。")
        d["facts"][0]["claim"] = "装置Xは11.55倍で安定する"
        self.assertTrue(any("数値 1.5 が" in w for w in self.check(d)[1]["warnings"]))
        d["facts"][0]["claim"] = "装置Xは1.5倍で安定する。"  # 文末の「。」の前の数は一致に数える
        self.assertFalse(any("数値 1.5 が" in w for w in self.check(d)[1]["warnings"]))


class RobustnessTests(Base):
    def put_raw(self, text):
        (self.topic / "synthesis.json").write_text(text, encoding="utf-8", newline="\n")

    def assertValidationFail(self, data):
        self.put(data)
        code, out, err = Cli.run("check", self.topic, "--json")
        self.assertEqual(code, 1, out + err)
        return json.loads(out)

    def test_non_string_references_are_reported_not_crashed(self):
        cases = []
        d = base()
        d["report"]["sections"][0]["step_id"] = ["S1"]
        cases.append(d)
        d = base()
        d["report"]["sections"][0]["step_id"] = {"a": 1}
        cases.append(d)
        d = base()
        d["report"]["topic_coverage"][0]["section_heading"] = ["安定までの時間"]
        cases.append(d)
        d = base()
        d["report"]["topic_coverage"][0]["section_heading"] = {"x": 1}
        cases.append(d)
        d = base()
        d["insights"][0]["fact_ids"] = [["F1"], {"a": 1}]
        cases.append(d)
        d = base()
        d["report"]["topic_coverage"] = [["a"], "b"]
        cases.append(d)
        for i, data in enumerate(cases):
            with self.subTest(case=i):
                res = self.assertValidationFail(data)
                self.assertEqual(res["status"], "FAIL")
                self.assertTrue(res["errors"])

    def test_lone_surrogates_fail_the_check_with_exit_one(self):
        self.assertTrue(imogui.unsafe_text("a\ud800b"))
        self.assertTrue(imogui.unsafe_name("a\udfffb"))
        d = base()
        d["title"] = "装置X\ud800"
        self.put_raw(json.dumps(d))  # ensure_ascii のままなら、ファイルには \\ud800 の形で入る
        code, out, _ = Cli.run("check", self.topic, "--json")
        self.assertEqual(code, 1)
        res = json.loads(out)
        self.assertTrue(any("制御文字" in e for e in res["errors"]), res["errors"])

    def test_huge_ids_are_shape_errors_not_runtime_errors(self):
        for key, make in (("facts", lambda: "F" + "9" * 5000), ("assumptions", lambda: "A" + "9" * 5000)):
            with self.subTest(key=key):
                d = base()
                d[key][0]["id"] = make()
                res = self.assertValidationFail(d)
                self.assertTrue(any("id は" in e for e in res["errors"]))
        d = base()
        d["facts"][0]["id"] = "F1234567"  # 7 桁
        self.assertFails(d, "id は")
        d = base()
        d["facts"][2]["id"] = "F999999"  # 6 桁は通る
        d["insights"][1]["fact_ids"] = ["F2", "F999999"]
        d["report"]["footnotes"][2]["fact_ids"] = ["F999999"]
        d["steps"][1]["support_fids"] = ["F2", "F999999"]
        self.assertPasses(d)

    def test_argument_errors_use_json_when_json_is_requested(self):
        code, out, err = Cli.run("check", self.topic, "--json", "--bogus")
        self.assertEqual(code, 2)
        res = json.loads(out)
        self.assertEqual((res["status"], res["profile"], res["warnings"]), ("ERROR", None, []))
        self.assertTrue(res["errors"] and "--bogus" in res["errors"][0])
        code, out, err = Cli.run("--json", "frobnicate")
        self.assertEqual((code, json.loads(out)["status"]), (2, "ERROR"))
        code, out, _ = Cli.run("check", "--json")  # topic_dir が無い
        self.assertEqual((code, json.loads(out)["status"]), (2, "ERROR"))

    def test_argument_errors_without_json_still_exit_through_argparse(self):
        with self.assertRaises(SystemExit) as cm, contextlib.redirect_stderr(io.StringIO()) as err:
            imogui.main(["check", str(self.topic), "--bogus"])
        self.assertEqual(cm.exception.code, 2)
        self.assertIn("usage", err.getvalue())


class UrlSafetyTests(Base):
    def test_credentials_ports_and_control_characters_are_not_links(self):
        link = imogui.link_url
        self.assertEqual(link("https://example.com/a?b=1&c=2"), "https://example.com/a?b=1&c=2")
        self.assertEqual(link("https://example.com:8443/x"), "https://example.com:8443/x")
        for bad in ("https://user:pw@example.com/", "https://user@example.com/", "https://example.com:99999/x", "https://example.com:abc/x",
                    "https://:80/x", "https://example.com/\u202ex", "https://example.com/a\\b", "javascript:alert(1)", "https:///x",
                    "https://example.com/a\nb"):
            with self.subTest(bad=bad):
                self.assertEqual(link(bad), "")

    def test_credentialed_url_field_fails_the_check(self):
        d = base()
        d["facts"][0]["url"] = "https://user:pw@example.com/paper"
        self.assertFails(d, "url は http(s)")


class SourceTextTests(Base):
    def test_crlf_sources_check_and_render_without_carriage_returns(self):
        (self.topic / "sources/a.md").write_bytes(SOURCE_A.replace("\n", "\r\n").encode("utf-8"))
        self.assertPasses(base())
        self.put(base())
        self.assertEqual(Cli.run("build", self.topic)[0], 0)
        for name in ("insight.md", "insight.html"):
            self.assertNotIn("\r", (self.topic / name).read_text(encoding="utf-8"))

    def test_lone_cr_sources_count_lines_like_crlf(self):
        (self.topic / "sources/a.md").write_bytes(SOURCE_A.replace("\n", "\r").encode("utf-8"))
        self.assertPasses(base())

    def test_bidi_override_in_source_context_is_shown_as_escape_text(self):
        override = "\u202e"
        (self.topic / "sources/a.md").write_text(SOURCE_A.replace("MARK-08 余白の行", f"MARK-08 x{override}y\u0007z"), encoding="utf-8", newline="\n")
        self.put(base())
        self.assertEqual(Cli.run("build", self.topic)[0], 0)
        page = (self.topic / "insight.html").read_text(encoding="utf-8")
        self.assertNotIn(override, page)
        self.assertNotIn("\u0007", page)
        self.assertIn("MARK-08 x\\u202ey\\u0007z", page)

    def test_diagnostics_do_not_carry_raw_bidi_overrides(self):
        d = base()
        d["facts"][0]["quote"]["text"] = "言い換え\u202eの文"
        d["facts"][1]["origin"] = "javascript:\u202ealert(1)"
        d["report"]["sections"][0]["step_id"] = "S\u202e9"
        self.put(d)
        code, out, _ = Cli.run("check", self.topic, "--json")
        self.assertEqual(code, 1)
        errors = json.loads(out)["errors"]
        self.assertTrue(errors)
        self.assertFalse(any("\u202e" in e for e in errors), errors)
        self.assertTrue(any("\\u202e" in e for e in errors), errors)


class MarkdownAndPageTests(Base):
    def build(self, data, *extra):
        self.put(data)
        code, out, err = Cli.run("build", self.topic, *extra)
        self.assertEqual(code, 0, out + err)
        return (self.topic / "insight.md").read_text(encoding="utf-8"), (self.topic / "insight.html").read_text(encoding="utf-8")

    def test_raw_html_in_markdown_is_escaped_outside_code_spans(self):
        d = base()
        d["title"] = "題名 <script>alert(1)</script>"
        d["report"]["summary"]["answer"] = "結論 <img src=x onerror=1>[1]。"
        d["report"]["sections"][0]["heading"] = "節 <b>太字</b>"
        d["report"]["topic_coverage"][0]["section_heading"] = "節 <b>太字</b>"
        d["report"]["sections"][0]["paragraphs"] = ["本文 <iframe src=//evil></iframe> と `<b>コード</b>` と ``<i>x</i>`` の例[1]。"]
        d["report"]["footnotes"][0]["text"] = "注 <svg onload=1>"
        d["assumptions"][1]["statement"] = "前提 <u>下線</u>"
        d["audit"]["findings"] = ["<script>x</script>"]
        md, _ = self.build(d)
        for raw in ("<script", "<img", "<b>太字", "<iframe", "<svg", "<u>下線"):
            self.assertNotIn(raw, md)
        self.assertIn("&lt;script>alert(1)&lt;/script>", md)
        self.assertIn("`<b>コード</b>`", md)
        self.assertIn("``<i>x</i>``", md)

    def test_lookalike_code_spans_are_escaped(self):
        """逃がしたバッククォートと、改行をまたぐ形は、コードスパンではない（生のタグを通さない）"""
        d = base()
        d["report"]["sections"][0]["paragraphs"] = [
            "逃がした \\`<img src=x onerror=alert(1)>` 例[1]。",
            "空行をまたぐ ` と\n\n<img src=x onerror=alert(2)>\n\n` の例[1]。",
            "正しい `<b>x</b>` は残る[1]。"]
        md, _ = self.build(d)
        self.assertNotIn("<img", md)
        self.assertIn("&lt;img src=x onerror=alert(1)>", md)
        self.assertIn("&lt;img src=x onerror=alert(2)>", md)
        self.assertIn("`<b>x</b>`", md)
        self.assertEqual(imogui.md_safe("`<a>` と <b> と ``<c>``"), "`<a>` と &lt;b> と ``<c>``")

    def test_autolinked_urls_in_notes_survive_the_escape(self):
        d = base()
        d["facts"][0]["url"] = "https://example.com/paper/1?x=1&y=2"
        md, _ = self.build(d)
        self.assertIn("<https://example.com/paper/1?x=1&y=2>", md)

    def test_footer_names_the_sources_directory_actually_used(self):
        _, page = self.build(base())
        self.assertIn("同じ場所の sources/ にある", page)
        (self.topic / "sources").rename(self.topic / "docs")
        _, page = self.build(base(), "--sources", self.topic / "docs")
        self.assertIn("同じ場所の docs/ にある", page)
        self.assertNotIn("sources/ にある", page)

    def test_relative_sources_path_is_resolved_from_the_current_directory(self):
        self.put(base())
        old = os.getcwd()
        os.chdir(self.root)
        try:
            self.assertEqual(Cli.run("check", "topic", "--sources", "topic/sources")[0], 0)
            self.assertEqual(Cli.run("check", "topic", "--sources", "sources")[0], 2)  # topic_dir からの相対ではない
        finally:
            os.chdir(old)

    def test_page_carries_the_iframe_touch_relay_under_one_hashed_script(self):
        _, page = self.build(base())
        scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
        self.assertEqual(len(scripts), 1)
        self.assertIn(imogui.FRAME_JS, scripts[0])
        csp = re.search(r'http-equiv="Content-Security-Policy" content="([^"]+)"', page).group(1)
        digest = "sha256-" + __import__("base64").b64encode(hashlib.sha256(scripts[0].encode()).digest()).decode()
        self.assertIn(f"script-src '{digest}'", csp)

    def test_embedded_frame_script_keeps_the_messages_of_the_dashboard_skin(self):
        skin = (ROOT / "skills/imozuru/scripts/skin.py").read_text(encoding="utf-8")
        for token in ("window.parent===window", "imz='touch'", "'pullend'", "'pull'", "tablewrap,pre", "parent.postMessage(o,'*')"):
            self.assertIn(token, imogui.FRAME_JS, token)
            self.assertIn(token, skin, token)


class PackagingTests(unittest.TestCase):
    def test_cli_exit_codes_through_a_real_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            topic = Path(tmp)
            run = lambda *a: subprocess.run([sys.executable, str(SCRIPT), *a], capture_output=True, text=True, encoding="utf-8")  # noqa: E731
            self.assertEqual(run("init", str(topic)).returncode, 0)
            self.assertEqual(run("check", str(topic), "--json").returncode, 1)
            self.assertEqual(run("check", str(topic / "nope")).returncode, 2)
            self.assertEqual(run("check", str(topic), "--jso").returncode, 2)
            bad = run("check", str(topic), "--json", "--bogus")
            self.assertEqual((bad.returncode, json.loads(bad.stdout)["status"]), (2, "ERROR"))
            self.assertEqual(run("init", str(topic / "newdir"), "--synthesis", str(topic / "x.json")).returncode, 2)
            self.assertFalse((topic / "newdir").exists())
            self.assertEqual(run("--help").returncode, 0)
            self.assertIn("imogui", run("--help").stdout)

    def test_license_matches_repository_license(self):
        self.assertEqual((ROOT / "skills/imogui/LICENSE").read_text(encoding="utf-8"), (ROOT / "LICENSE").read_text(encoding="utf-8"))

    def test_standard_library_only_and_no_imozuru_import(self):
        tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                names.add((node.module or "").split(".")[0])
        self.assertLessEqual(names, set(sys.stdlib_module_names) | {"__future__"})

    def test_text_io_names_its_encoding(self):
        omitted = []
        for node in ast.walk(ast.parse(SCRIPT.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            kws = {k.arg for k in node.keywords}
            file_open = name in ("open", "fdopen") and (isinstance(func, ast.Name) or name == "fdopen")
            if (name in ("read_text", "write_text") or file_open) and "encoding" not in kws:
                omitted.append(f"{node.lineno} {name}")
        self.assertEqual(omitted, [])

    def test_atomic_write_pins_utf8_and_lf(self):
        src = SCRIPT.read_text(encoding="utf-8")
        self.assertIn('newline="\\n"', src)
        self.assertIn("os.replace", src)
        self.assertIn("mkstemp", src)

    def test_sources_snapshot_meta_and_stats_track_changes_and_ignore_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            base_dir = Path(tmp)
            topic = base_dir / "snap-topic"
            (topic / "sources").mkdir(parents=True)
            (topic / "sources" / "a.md").write_text(SOURCE_A, encoding="utf-8")
            # 同じ語幹の .pdf と .md は 1 本と数える（dashboard.py の count_sources と一致）
            (topic / "sources" / "a.pdf").write_bytes(b"%PDF-1.4\n")
            (topic / "sources" / "b.txt").write_text(SOURCE_B, encoding="utf-8")
            (topic / "sources" / ".hidden").write_text("ignore\n", encoding="utf-8")
            outside = base_dir / "outside.txt"
            outside.write_text("secret\n", encoding="utf-8")
            try:
                (topic / "sources" / "escape.md").symlink_to(outside)
            except OSError as e:
                self.skipTest(f"symlink 不可: {e}")
            snap1 = imogui.sources_snapshot(topic / "sources")
            self.assertRegex(snap1, r"^v1:2:[0-9a-f]{16}$")

            # 外向き symlink 先を変えてもスナップショットは変わらない
            outside.write_text("changed secret\n", encoding="utf-8")
            self.assertEqual(imogui.sources_snapshot(topic / "sources"), snap1)

            # build の stats と insight.html の meta が一致する
            (topic / "synthesis.json").write_text(json.dumps(base(), ensure_ascii=False), encoding="utf-8")
            rc, out, err = Cli.run("build", str(topic), "--json")
            self.assertEqual(rc, 0, out + err)
            payload = json.loads(out)
            self.assertEqual(payload["stats"]["sources_snapshot"], snap1)
            html_text = (topic / "insight.html").read_text(encoding="utf-8")
            m = re.search(r'<meta name="imogui-sources-snapshot" content="([^"]+)">', html_text)
            self.assertIsNotNone(m)
            self.assertEqual(m.group(1), snap1)

            # 原文を 1 本追加すると本数とハッシュが変わる
            (topic / "sources" / "c.md").write_text("gamma\n", encoding="utf-8")
            snap2 = imogui.sources_snapshot(topic / "sources")
            self.assertTrue(snap2.startswith("v1:3:"))
            self.assertNotEqual(snap2, snap1)

            # 本数が同じまま中身を変えるとハッシュだけ変わる
            (topic / "sources" / "c.md").write_text("gamma edited\n", encoding="utf-8")
            snap3 = imogui.sources_snapshot(topic / "sources")
            self.assertTrue(snap3.startswith("v1:3:"))
            self.assertNotEqual(snap3, snap2)

    def test_cross_topic_build_dedupe_v2_snapshot_and_boundary(self):
        with tempfile.TemporaryDirectory() as tmp:
            research = Path(tmp) / "research"
            ta = research / "topic-a"
            tb = research / "topic-b"
            (ta / "sources").mkdir(parents=True)
            (tb / "sources").mkdir(parents=True)
            (ta / "sources" / "a.md").write_text(SOURCE_A, encoding="utf-8")
            (tb / "sources" / "b.txt").write_text(SOURCE_B, encoding="utf-8")
            ins_dir = research / "insights" / "cross-demo"

            # 1) init --topics --category
            rc, out, err = Cli.run("init", str(ins_dir), "--topics", "topic-a", "topic-b", "--category", "visual")
            self.assertEqual(rc, 0, out + err)
            sk = json.loads((ins_dir / "synthesis.json").read_text(encoding="utf-8"))
            self.assertEqual(sk["topics"], ["topic-a", "topic-b"])
            self.assertEqual(sk["category"], "visual")

            # 2) 横断 build --research-dir --strict --json
            data = base()
            data["topics"] = ["topic-a", "topic-b"]
            data["category"] = "visual"
            data["facts"][0]["quote"]["topic"] = "topic-a"
            data["facts"][1]["quote"]["topic"] = "topic-a"
            data["facts"][2]["quote"]["topic"] = "topic-b"
            (ins_dir / "synthesis.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            rc, out, err = Cli.run("build", str(ins_dir), "--research-dir", str(research), "--strict", "--json")
            self.assertEqual(rc, 0, out + err)
            payload = json.loads(out)
            self.assertRegex(payload["stats"]["sources_snapshot"], r"^v2:2:2:[0-9a-f]{16}$")
            html_text = (ins_dir / "insight.html").read_text(encoding="utf-8")
            self.assertIn(f'content="{payload["stats"]["sources_snapshot"]}"', html_text)
            self.assertIn('<meta name="imogui-topics" content="topic-a,topic-b">', html_text)
            self.assertIn('<meta name="imogui-category" content="visual">', html_text)
            self.assertIn("topic-a/a.md:2", html_text)
            self.assertIn("topic-b/b.txt:1", html_text)

            # 3) --research-dir 無しで topics 指定は FAIL
            rc, out, _ = Cli.run("check", str(ins_dir), "--json")
            self.assertEqual(rc, 1)
            self.assertIn("--research-dir", out)

            # 4) --research-dir と --sources 併用は終了コード 2
            rc, _, _ = Cli.run("check", str(ins_dir), "--research-dir", str(research), "--sources", str(ins_dir / "s"), "--json")
            self.assertEqual(rc, 2)

            # 5) 複数トピック時に quote.topic 欠落・未宣言トピックは FAIL
            bad = copy.deepcopy(data)
            del bad["facts"][0]["quote"]["topic"]
            (ins_dir / "synthesis.json").write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")
            rc, out, _ = Cli.run("check", str(ins_dir), "--research-dir", str(research), "--json")
            self.assertEqual(rc, 1)
            self.assertIn("topic が必要", out)

            # 6) 2 トピックに同じ原文ファイル（同一 sha256）があり別 origin を付けても同一系統へ重複排除＋警告
            (tb / "sources" / "dup-a.md").write_text(SOURCE_A, encoding="utf-8")
            dup = copy.deepcopy(data)
            dup["facts"][2]["origin"] = "https://mirror.example.net/copy"
            dup["facts"][2]["quote"] = {"topic": "topic-b", "file": "dup-a.md", "line": 2,
                                        "text": "装置Xは電源を入れてから約30秒で安定する。"}
            (ins_dir / "synthesis.json").write_text(json.dumps(dup, ensure_ascii=False), encoding="utf-8")
            rc, out, _ = Cli.run("check", str(ins_dir), "--research-dir", str(research), "--json")
            self.assertEqual(rc, 0, out)
            res_dup = json.loads(out)
            self.assertTrue(any("同一内容の原文ファイル" in w for w in res_dup["warnings"]))
            # 3 系統ではなく 2 系統にまとまる（F1 と F3 が同一系統になる）
            self.assertEqual(res_dup["stats"]["origins"], 2)

            # 6b) 先頭事実 F1 の origin が「不明」でも、後続の F2・F3 が同一複製ファイルなら独立系統に水増しせず 1 系統へ統合される（M-8）
            dup2 = copy.deepcopy(data)
            dup2["facts"][0]["origin"] = "不明"
            dup2["facts"][2]["origin"] = "https://mirror.example.net/copy"
            dup2["facts"][2]["quote"] = {"topic": "topic-b", "file": "dup-a.md", "line": 2,
                                         "text": "装置Xは電源を入れてから約30秒で安定する。"}
            (ins_dir / "synthesis.json").write_text(json.dumps(dup2, ensure_ascii=False), encoding="utf-8")
            rc, out, _ = Cli.run("check", str(ins_dir), "--research-dir", str(research), "--json")
            res_dup2 = json.loads(out)
            self.assertEqual(rc, 1)  # 独立系統が 1 に縮み、検査 3 の confirmed 要件をすり抜けない
            self.assertEqual(res_dup2["stats"]["origins"], 1)
            self.assertTrue(any("同一内容の原文ファイル" in w for w in res_dup2["warnings"]))

            # 7) symlink トピックは拒否
            outside = Path(tmp) / "outside-topic"
            (outside / "sources").mkdir(parents=True)
            (outside / "sources" / "x.md").write_text("secret\n", encoding="utf-8")
            try:
                (research / "sym-topic").symlink_to(outside, target_is_directory=True)
            except OSError as e:
                self.skipTest(f"symlink 不可: {e}")
            sym = copy.deepcopy(data)
            sym["topics"] = ["topic-a", "sym-topic"]
            (ins_dir / "synthesis.json").write_text(json.dumps(sym, ensure_ascii=False), encoding="utf-8")
            rc, out, _ = Cli.run("check", str(ins_dir), "--research-dir", str(research), "--json")
            self.assertEqual(rc, 1)
            self.assertIn("symlink", out)

    def test_shelf_hierarchy_and_catalog_reuse_and_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            research = Path(tmp) / "research"
            for name in ("t-illust", "t-logo", "t-unassigned"):
                (research / name / "sources").mkdir(parents=True)
                (research / name / "sources" / "a.md").write_text(SOURCE_A, encoding="utf-8")
                (research / name / "sources" / "b.txt").write_text(SOURCE_B, encoding="utf-8")

            # shelf init -> set (子を作成 -> あとからでかい親を上に置く -> 多重所属)
            self.assertEqual(Cli.run("shelf", "init", str(research))[0], 0)
            self.assertEqual(Cli.run("shelf", "set", str(research), "illust", "--name", "絵",
                                     "--add-topic", "t-illust")[0], 0)
            self.assertEqual(Cli.run("shelf", "set", str(research), "logo", "--name", "ロゴ",
                                     "--add-topic", "t-logo", "--add-topic", "t-illust")[0], 0)
            self.assertEqual(Cli.run("shelf", "set", str(research), "creative", "--name", "創作",
                                     "--summary", "共通の表現原理")[0], 0)
            self.assertEqual(Cli.run("shelf", "set", str(research), "illust", "--parent", "creative")[0], 0)
            self.assertEqual(Cli.run("shelf", "set", str(research), "logo", "--parent", "creative")[0], 0)

            # 循環参照は終了コード 2 で拒否
            rc, _, err = Cli.run("shelf", "set", str(research), "creative", "--parent", "illust")
            self.assertEqual(rc, 2)
            self.assertIn("循環", err)
            # 子が残る親カテゴリは削除不可
            rc, _, err = Cli.run("shelf", "remove", str(research), "creative")
            self.assertEqual(rc, 2)
            self.assertIn("子カテゴリ", err)

            # tree --json で階層と未分類トピックが確認できる
            rc, out, err = Cli.run("shelf", "tree", str(research), "--json")
            self.assertEqual(rc, 0, out + err)
            tree = json.loads(out)
            self.assertEqual(tree["categories"]["illust"]["parent"], "creative")
            self.assertEqual(tree["unassigned_topics"], ["t-unassigned"])

            # 横断洞察を作成し catalog で検出＋原文追加で stale=True を確認
            ins_dir = research / "insights" / "visual-common"
            ins_dir.mkdir(parents=True)
            data = base()
            data["topics"] = ["t-illust", "t-logo"]
            data["category"] = "creative"
            data["facts"][0]["quote"]["topic"] = "t-illust"
            data["facts"][1]["quote"]["topic"] = "t-illust"
            data["facts"][2]["quote"]["topic"] = "t-logo"
            (ins_dir / "synthesis.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            self.assertEqual(Cli.run("build", str(ins_dir), "--research-dir", str(research), "--strict")[0], 0)
            self.assertEqual(Cli.run("shelf", "set", str(research), "creative", "--add-insight", "visual-common")[0], 0)

            rc, out, err = Cli.run("catalog", str(research), "--json")
            self.assertEqual(rc, 0, out + err)
            cat = json.loads(out)
            self.assertEqual(len(cat["insights"]), 1)
            self.assertEqual(cat["insights"][0]["location"], "insights/visual-common")
            self.assertFalse(cat["insights"][0]["stale"])

            # 材料トピックに原文追加 → catalog で stale=True
            (research / "t-logo" / "sources" / "new.md").write_text("new info\n", encoding="utf-8")
            rc, out, _ = Cli.run("catalog", str(research), "--json")
            self.assertEqual(rc, 0)
            self.assertTrue(json.loads(out)["insights"][0]["stale"])

            # 2 ホップ先に不在の親がある壊れた shelf.json でも KeyError で落ちず CliError（終了コード 2）になる
            broken = json.loads((research / "shelf.json").read_text(encoding="utf-8"))
            broken["categories"]["creative"]["parent"] = "missing-ancestor"
            (research / "shelf.json").write_text(json.dumps(broken, ensure_ascii=False), encoding="utf-8")
            rc, _, err = Cli.run("shelf", "tree", str(research))
            self.assertEqual(rc, 2)
            self.assertIn("missing-ancestor", err)

            # 予約語 none / null はカテゴリ ID として拒否する（S-13）
            for reserved in ("none", "null", "insights"):
                rc, _, _ = Cli.run("shelf", "set", str(research), reserved, "--name", "予約語テスト")
                self.assertEqual(rc, 2)

            # <title> が base64 favicon より前に出力され、8 KiB 超の巨大 head でもメタが読める（M-7）
            built_html = (ins_dir / "insight.html").read_text(encoding="utf-8")
            title_pos = built_html.find("<title>")
            icon_pos = built_html.find('rel="icon"')
            self.assertGreater(title_pos, 0)
            if icon_pos > 0:
                self.assertLess(title_pos, icon_pos)
            big_meta_html = research / "big-meta.html"
            pad = "a" * 9000
            big_meta_html.write_text(
                f'<!doctype html><html><head><!-- {pad} -->'
                f'<meta name="imogui-sources-snapshot" content="v2:2:2:0123456789abcdef">'
                f'<meta name="imogui-topics" content="t-illust,t-logo"></head><body></body></html>',
                encoding="utf-8",
            )
            snap_big, topics_big = imogui._insight_meta_from_html(big_meta_html)
            self.assertEqual(snap_big, "v2:2:2:0123456789abcdef")
            self.assertEqual(topics_big, ["t-illust", "t-logo"])

            # sources/ が外向き symlink のトピックでは sources_snapshot が拒否し、catalog も安全に扱う
            outside = Path(tmp) / "outside-src"
            outside.mkdir()
            (outside / "secret.md").write_text("secret\n", encoding="utf-8")
            sym_t = research / "t-sym-src"
            sym_t.mkdir()
            try:
                (sym_t / "sources").symlink_to(outside, target_is_directory=True)
            except OSError as e:
                self.skipTest(f"symlink 不可: {e}")
            self.assertEqual(imogui.sources_snapshot(sym_t / "sources"), "")
            # _output_path はトピック内 symlink でも拒否する（S-6）
            (sym_t / "real.txt").write_text("x", encoding="utf-8")
            (sym_t / "insight.md").symlink_to(sym_t / "real.txt")
            with self.assertRaises(imogui.CliError):
                imogui._output_path(imogui.real(sym_t), "insight.md")
            (sym_t / "insight.md").unlink()
            (sym_t / "insight.html").write_text(
                '<!doctype html><html><head><meta name="imogui-sources-snapshot" content="v1:1:0000000000000000"><title>S</title></head><body></body></html>',
                encoding="utf-8",
            )
            # shelf.json を元に戻して catalog が symlink の sources/ を辿らず安全に完了することを確認
            broken["categories"]["creative"]["parent"] = None
            (research / "shelf.json").write_text(json.dumps(broken, ensure_ascii=False), encoding="utf-8")
            rc, out, err = Cli.run("catalog", str(research), "--json")
            self.assertEqual(rc, 0, out + err)
            sym_entry = next(i for i in json.loads(out)["insights"] if i["slug"] == "t-sym-src")
            self.assertTrue(sym_entry["stale"])

    def test_no_private_user_paths_in_public_files(self):
        # 公開配布物に個人のホームパスが紛れ込んでいないことを汎用パターンで検証する（M-2）
        private_re = re.compile(r"(?:/home/[A-Za-z0-9._-]+/|/Users/[A-Za-z0-9._-]+/|C:\\\\Users\\\\[A-Za-z0-9._-]+\\\\)")
        docs = [ROOT / "skills/imogui/SKILL.md", *sorted((ROOT / "skills/imogui/references").glob("*.md"))]
        for path in (SCRIPT, ROOT / "skills/imogui/LICENSE", *docs):
            text = path.read_text(encoding="utf-8")
            self.assertIsNone(private_re.search(text), f"{path.name}: 私用絶対パスが残存")


class SchemaCompatTests(Base):
    """v3 の synthesis.json（schema_version 2・文字列の thesis・オブジェクトの topics）の互換と、バージョンの拒否。"""

    def v2(self):
        d = base()
        d["schema_version"] = 2
        d["thesis"] = d["thesis"]["statement"]
        return d

    def test_schema_version_one_two_and_missing_pass(self):
        self.assertPasses(base())
        self.assertPasses(self.v2())
        legacy = base()
        del legacy["schema_version"]
        self.assertPasses(legacy)

    def test_schema_version_wrong_values_are_rejected(self):
        for bad in ("1", 99, 0, 3, True, False, None, 2.0, [2]):
            with self.subTest(version=bad):
                d = base()
                d["schema_version"] = bad
                self.assertFails(d, "schema_version")

    def test_v2_string_thesis_builds_and_renders_both_outputs(self):
        self.put(self.v2())
        code, out, err = Cli.run("build", self.topic, "--json")
        self.assertEqual(code, 0, out + err)
        self.assertTrue((self.topic / "insight.md").is_file())
        self.assertTrue((self.topic / "insight.html").is_file())
        self.assertIn(BASE["thesis"]["statement"], (self.topic / "insight.md").read_text(encoding="utf-8"))

    def test_v2_thesis_object_without_core_mechanism_uses_statement(self):
        d = self.v2()
        d["thesis"] = {"statement": BASE["thesis"]["statement"]}
        self.assertPasses(d)

    def test_v1_keeps_strict_thesis_shape(self):
        d = base()
        d["thesis"] = "文字列だけの thesis"
        self.assertFails(d, "thesis")

    def test_check_does_not_rewrite_the_file(self):
        self.put(self.v2())
        before = (self.topic / "synthesis.json").read_bytes()
        self.assertEqual(Cli.run("check", self.topic, "--json")[0], 0)
        self.assertEqual((self.topic / "synthesis.json").read_bytes(), before)

    def test_v2_catalog_reads_string_thesis_and_object_topics(self):
        with tempfile.TemporaryDirectory() as tmp:
            research = Path(tmp) / "research"
            for name in ("topic-a", "topic-b"):
                (research / name / "sources").mkdir(parents=True)
            ins = research / "insights" / "cross-v2"
            ins.mkdir(parents=True)
            d = self.v2()
            d["topics"] = [{"slug": "topic-a"}, {"topic": "topic-b"}, {"id": "topic-a"}]
            (ins / "synthesis.json").write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
            code, out, err = Cli.run("catalog", str(research), "--json")
            self.assertEqual(code, 0, out + err)
            entry = json.loads(out)["insights"][0]
            self.assertEqual(entry["thesis"], BASE["thesis"]["statement"])
            self.assertEqual(sorted(entry["topics"]), ["topic-a", "topic-b"])

    def test_pages_json_sidecar_is_not_a_source(self):
        sources = imogui.real(self.topic / "sources")
        (sources / "doc.pdf.pages.json").write_text("{}", encoding="utf-8")
        target, reason = imogui.resolve_source(sources, "doc.pdf.pages.json")
        self.assertIsNone(target)
        self.assertIn("ページ索引", reason)
        self.assertIsNotNone(imogui.resolve_source(sources, "a.md")[0])


if __name__ == "__main__":
    unittest.main()
