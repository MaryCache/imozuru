"""v4 の W4: 構造台帳（ledger.py）と標準 Markdown 原稿のコンパイラ（article.py）を検査する。

確認するのは次のとおり。
- ledger: 不変の ID と墓標・出典の機械継承・抜き書きの厳密照合・省略部の警告・派生式（Decimal／有理数）・予測の封印
- article: 標準 Markdown の保全・引用の表示番号・対立区画の3検査・マスク前の数値接地・生 HTML の禁止・
  chart ブロック・内部の言葉の漏れ（幅の無い字を含む）・多言語の読み取り単位
- 実サブプロセスの通し（ledger.py init → … → article.py compile）と、実行ビット・個人のパスの混入
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills/imozuru/scripts"
sys.path.insert(0, str(SCRIPTS))
import _core  # noqa: E402
import article  # noqa: E402
import ledger  # noqa: E402

NOW = "2026-12-08T00:00:00+00:00"

SOURCE_A = (
    "The cache uses 2.5 GiB of memory on average.\n"
    "Latency dropped to 42 ms after the fix.\n"
    "Throughput rose by 30% in the benchmark.\n"
    "The feature works well, but never on weekends, and it ships today.\n"
    "Start words begin " + "filler " * 40 + "then end words here.\n"
    "Opening statement of the quote. " + "More filler text follows here. " * 6 + "Closing statement of the quote.\n"
)
SOURCE_B = "Independent tests show 12.5 ms median latency.\n"
SOURCE_C = "Mirror reports 2.5 GiB too.\n"
SOURCE_JA = "平均で2.5倍に高速化した。\n"
SOURCE_FA = "می\u200cخواهم این را بگویم و همچنین بنویسم\n"
SOURCE_BIG = "".join(f"row {i} value {i}\n" for i in range(1, 41))


def jsonl(*records: object) -> str:
    return "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)


def run_script(name: str, *args: str) -> subprocess.CompletedProcess:
    """スクリプトを別プロセスで動かす。-I で、カレントや環境の Python の影響を受けない。"""
    return subprocess.run([sys.executable, "-I", str(SCRIPTS / name), *map(str, args)], capture_output=True,
                          text=True, encoding="utf-8", check=False)


class TopicCase(unittest.TestCase):
    """原文 5 本と fetch-log.jsonl を持つ調べものの保存先に、台帳を初期化したもの。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.topic = Path(tmp.name).resolve() / "topic"
        self.sources = self.topic / "sources"
        self.sources.mkdir(parents=True)
        files = {"a.md": SOURCE_A, "b.md": SOURCE_B, "c.md": SOURCE_C, "ja.md": SOURCE_JA, "fa.md": SOURCE_FA,
                 "big.md": SOURCE_BIG}
        for name, text in files.items():
            (self.sources / name).write_text(text, encoding="utf-8")
        record = {"status": "OK", "at": NOW}
        (self.topic / "fetch-log.jsonl").write_text(jsonl(
            {**record, "name": "a", "url": "https://example.com/a", "file": "a.md", "published": "2026-01-01"},
            {**record, "name": "b", "url": "https://example.org/b", "file": "b.md"},
            {**record, "name": "c", "url": "https://example.net/mirror", "file": "c.md",
             "origin": "https://example.com/a"},
            {**record, "name": "ja", "url": "https://example.jp/ja", "file": "ja.md"},
            {**record, "name": "fa", "url": "https://example.ir/fa", "file": "fa.md"},
            {**record, "name": "big", "url": "https://example.com/big", "file": "big.md"},
            {"name": "gone", "url": "https://example.com/gone", "status": "FAIL", "at": NOW, "reason": "HTTP 404"},
        ), encoding="utf-8")
        ledger.init_ledger(self.topic, "テストの問い", now=NOW)

    def fact(self, file: str, line: int, text: str, **kwargs) -> dict:
        return ledger.add_fact(self.topic, file=file, line=line, text=text, now=NOW, **kwargs)

    def basic_facts(self) -> None:
        """F1=2.5 GiB（a）・F2=42 ms（a）・F3=12.5 ms（b）・F4=2.5 GiB（c・a と同じ origin）。"""
        self.fact("a.md", 1, "uses 2.5 GiB of memory")
        self.fact("a.md", 2, "Latency dropped to 42 ms")
        self.fact("b.md", 1, "show 12.5 ms median latency")
        self.fact("c.md", 1, "Mirror reports 2.5 GiB too")

    def write_article(self, body: str) -> Path:
        path = self.topic / "article.md"
        path.write_text(body, encoding="utf-8")
        return path

    def check(self, body: str, **kwargs) -> dict:
        self.write_article(body)
        return article.check_article(self.topic, **kwargs)

    def rewrite_records(self, filename: str, edit) -> None:
        """台帳の JSONL を読んで edit で書き換え、そのまま書き戻す（改竄の再現用）。"""
        path = self.topic / "ledger" / filename
        records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        edit(records)
        path.write_text(jsonl(*records), encoding="utf-8")

    def assertErrorMentions(self, result: dict, needle: str) -> None:
        self.assertFalse(result["ok"], result["errors"])
        self.assertTrue(any(needle in e for e in result["errors"]), (needle, result["errors"]))


# ---------------------------------------------------------------------------
# ledger: 事実 ID と墓標
# ---------------------------------------------------------------------------

class FactIdTests(TopicCase):
    def test_ids_are_monotonic_and_never_reused_after_tombstone(self):
        self.basic_facts()
        self.assertEqual([r["id"] for r in ledger.read_records(self.topic, "F")], ["F1", "F2", "F3", "F4"])
        ledger.tombstone_fact(self.topic, "F1", reason="撤回", now=NOW)
        self.assertEqual(self.fact("a.md", 3, "rose by 30%")["id"], "F5")  # 空いた F1 を再利用しない
        for reused in ("F1", "F2", "F5"):
            with self.subTest(reused=reused), self.assertRaises(ValueError):
                self.fact("a.md", 3, "rose by 30%", fact_id=reused)
        self.assertEqual(self.fact("a.md", 3, "rose by 30%", fact_id="F9")["id"], "F9")
        self.assertEqual(self.fact("a.md", 3, "rose by 30%")["id"], "F10")

    def test_explicit_id_must_have_the_right_shape(self):
        for bad in ("F0", "F01", "f1", "D1", "F-1", "F1 ", "1"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.fact("a.md", 3, "rose by 30%", fact_id=bad)

    def test_tombstone_keeps_the_row_and_the_ledger_stays_valid(self):
        self.basic_facts()
        result = ledger.tombstone_fact(self.topic, "F2", reason="誤引用", now=NOW)
        self.assertEqual(result["status"], "tombstone")
        row = next(r for r in ledger.read_records(self.topic, "F") if r["id"] == "F2")
        self.assertEqual((row["status"], row["reason"], row["deleted_at"]), ("tombstone", "誤引用", NOW))
        self.assertTrue(ledger.verify_ledger(self.topic)["ok"])
        with self.assertRaises(ValueError):
            ledger.tombstone_fact(self.topic, "F2", reason="二重", now=NOW)
        with self.assertRaises(ValueError):
            ledger.tombstone_fact(self.topic, "F99", reason="無い", now=NOW)
        with self.assertRaises(ValueError):
            ledger.tombstone_fact(self.topic, "F1", reason=" ", now=NOW)

    def test_tombstoned_id_cited_in_article_is_a_hard_error(self):
        self.basic_facts()
        ledger.tombstone_fact(self.topic, "F1", reason="撤回", now=NOW)
        self.assertErrorMentions(self.check("## 結果\n\n根拠[^F1]。\n"), "F1")

    def test_resurrected_tombstone_and_deleted_row_are_detected(self):
        self.basic_facts()
        ledger.tombstone_fact(self.topic, "F1", reason="撤回", now=NOW)
        self.rewrite_records("facts.jsonl", lambda rs: rs[0].update(status="active"))
        errors = ledger.verify_ledger(self.topic)["errors"]
        self.assertTrue(any("F1" in e and "墓標" in e for e in errors), errors)
        self.rewrite_records("facts.jsonl", lambda rs: rs.pop(0))
        errors = ledger.verify_ledger(self.topic)["errors"]
        self.assertTrue(any("F1" in e for e in errors), errors)

    def test_duplicate_ids_and_high_water_rollback_are_detected(self):
        self.basic_facts()
        self.rewrite_records("facts.jsonl", lambda rs: rs.append(dict(rs[0])))
        self.assertTrue(any("重複" in e for e in ledger.verify_ledger(self.topic)["errors"]))
        meta = self.topic / "ledger" / "meta.json"
        data = json.loads(meta.read_text(encoding="utf-8"))
        data["high_water"]["F"] = 1
        meta.write_text(json.dumps(data), encoding="utf-8")
        self.assertTrue(any("高水位" in e for e in ledger.verify_ledger(self.topic)["errors"]))

    def test_deleted_active_row_does_not_free_its_number(self):
        self.basic_facts()
        self.rewrite_records("facts.jsonl", lambda rs: rs.pop())  # 末尾の F4 を消されても
        self.assertEqual(self.fact("a.md", 3, "rose by 30%")["id"], "F5")


# ---------------------------------------------------------------------------
# ledger: 出典の機械継承・抜き書き
# ---------------------------------------------------------------------------

class ProvenanceTests(TopicCase):
    def test_provenance_is_inherited_from_corpus(self):
        fact = self.fact("c.md", 1, "Mirror reports 2.5 GiB too")
        self.assertEqual((fact["url"], fact["origin"], fact["origin_key"], fact["provenance_tier"]),
                         ("https://example.net/mirror", "https://example.com/a", "https://example.com/a",
                          "verified_primary"))
        a = self.fact("a.md", 1, "uses 2.5 GiB of memory")
        self.assertEqual((a["published"], a["origin_key"]), ("2026-01-01", "https://example.com/a"))

    def test_hand_supplied_origin_must_match_the_canonical_one(self):
        self.fact("a.md", 1, "uses 2.5 GiB of memory", origin="https://example.com/a")
        self.fact("a.md", 2, "Latency dropped to 42 ms", origin="http://www.example.com/a/")  # 正規化すれば同じ
        with self.assertRaisesRegex(ValueError, "食い違う"):
            self.fact("a.md", 3, "rose by 30%", origin="https://attacker.example/x")
        with self.assertRaises(ValueError):
            self.fact("a.md", 3, "rose by 30%", origin="不明")

    def test_tampered_provenance_is_a_hard_error(self):
        self.fact("a.md", 1, "uses 2.5 GiB of memory")
        path = self.topic / "ledger" / "facts.jsonl"
        pristine = path.read_bytes()
        for key, value in (("origin_key", "https://forged.example/x"), ("origin", "https://forged.example/x"),
                           ("provenance_tier", "unknown_origin"), ("url", "https://forged.example/u"),
                           ("url_key", "https://forged.example/u"), ("published", "2030-01-01")):
            with self.subTest(key=key):
                path.write_bytes(pristine)
                self.rewrite_records("facts.jsonl", lambda rs, k=key, v=value: rs[0].update({k: v}))
                errors = ledger.verify_ledger(self.topic)["errors"]
                self.assertTrue(any(key in e and "正本" in e for e in errors), errors)
        path.write_bytes(pristine)
        self.assertTrue(ledger.verify_ledger(self.topic)["ok"])

    def test_unsaved_or_unknown_sources_are_refused(self):
        with self.assertRaisesRegex(ValueError, "saved_verified"):
            self.fact("gone.md", 1, "x")
        (self.sources / "stray.md").write_text("The stray file says 7.5 ms.\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "saved_verified"):  # fetch-log に記録が無い実ファイル
            self.fact("stray.md", 1, "stray file says 7.5 ms")
        for name in ("../a.md", "/etc/passwd", "", None):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.fact(name, 1, "x")

    def test_quote_must_be_in_the_source(self):
        with self.assertRaisesRegex(ValueError, "照合"):
            self.fact("a.md", 1, "uses 99 GiB of memory")
        with self.assertRaisesRegex(ValueError, "照合"):
            self.fact("a.md", 40, "uses 2.5 GiB of memory")
        with self.assertRaises(ValueError):
            ledger.add_fact(self.topic, file="a.md", line=True, text="uses 2.5 GiB", now=NOW)

    def test_line_span_is_capped_at_30(self):
        self.assertTrue(self.fact("big.md", 1, "row 1 value 1", end=30)["end"] == 30)
        with self.assertRaisesRegex(ValueError, "30"):
            self.fact("big.md", 1, "row 1 value 1", end=31)

    def test_cross_sentence_omission_over_120_chars_is_refused(self):
        with self.assertRaisesRegex(ValueError, "文をまたいで"):
            self.fact("a.md", 6, "Opening statement of the quote. … Closing statement of the quote.")
        fact = self.fact("a.md", 5, "Start words begin … end words here.")  # 同じ文の中の長い省略は通る
        self.assertEqual(fact["omission_warnings"], [])

    def test_short_fragments_are_refused(self):
        with self.assertRaisesRegex(ValueError, "短すぎる"):
            self.fact("a.md", 5, "Start … here.")
        with self.assertRaisesRegex(ValueError, "短すぎる"):
            self.fact("ja.md", 1, "平均で … 化した。")

    def test_negation_in_omitted_span_is_a_warning_not_an_error(self):
        fact = self.fact("a.md", 4, "The feature works well … and it ships today.")
        self.assertTrue(fact["omission_warnings"])
        result = ledger.verify_ledger(self.topic)
        self.assertTrue(result["ok"], result["errors"])
        self.assertTrue(result["omission_warnings"])
        self.assertEqual(result["errors"], [])

    def test_two_log_records_for_the_same_file_keep_the_ledger_valid(self):
        with (self.topic / "fetch-log.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(jsonl({"name": "a-again", "url": "https://other.example/a-copy", "status": "OK", "at": NOW,
                            "file": "a.md", "origin": "https://other.example/primary"}))
        fact = self.fact("a.md", 1, "uses 2.5 GiB of memory")
        # 同じファイルを指す OK が 2 つあるときは、あとに OK になった記録だけが持ち主（先の URL の乗っ取り・二重認定を防ぐ）
        self.assertEqual(fact["url"], "https://other.example/a-copy")
        result = ledger.verify_ledger(self.topic)
        self.assertTrue(result["ok"], result["errors"])
        self.assertEqual(ledger.saved_rows_by_file(self.topic)["a.md"]["name"], "a-again")

    def test_negative_sign_is_not_dropped(self):
        (self.sources / "neg.md").write_text("The delta was -5 percent last year.\n", encoding="utf-8")
        with (self.topic / "fetch-log.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(jsonl({"name": "neg", "url": "https://example.com/neg", "status": "OK", "at": NOW,
                            "file": "neg.md"}))
        with self.assertRaises(ValueError):
            self.fact("neg.md", 1, "5 percent last year")
        self.assertEqual(self.fact("neg.md", 1, "-5 percent last year")["id"], "F1")

    def test_zero_width_joiners_in_quotes_are_kept(self):
        fact = self.fact("fa.md", 1, "می\u200cخواهم این را بگویم")
        self.assertIn("\u200c", fact["text"])
        self.assertTrue(ledger.verify_ledger(self.topic)["ok"])

    def test_crlf_and_line_counting_uses_newline_only(self):
        (self.sources / "form.md").write_text("first line\fstill line one\nsecond line is here\n", encoding="utf-8")
        with (self.topic / "fetch-log.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(jsonl({"name": "form", "url": "https://example.com/form", "status": "OK", "at": NOW,
                            "file": "form.md"}))
        self.assertEqual(self.fact("form.md", 2, "second line is here")["line"], 2)  # \f は改行に数えない


# ---------------------------------------------------------------------------
# ledger: 台帳ファイルの境界
# ---------------------------------------------------------------------------

class LedgerFileTests(TopicCase):
    def test_unknown_newer_schema_version_is_refused(self):
        meta = self.topic / "ledger" / "meta.json"
        data = json.loads(meta.read_text(encoding="utf-8"))
        data["schema_version"] = 2
        meta.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "schema_version"):
            ledger.load_meta(self.topic)
        self.assertFalse(ledger.verify_ledger(self.topic)["ok"])

    def test_newer_record_schema_version_is_refused(self):
        self.basic_facts()
        self.rewrite_records("facts.jsonl", lambda rs: rs[0].update(schema_version=2))
        with self.assertRaisesRegex(ValueError, "schema_version"):
            ledger.read_records(self.topic, "F")
        self.assertFalse(ledger.verify_ledger(self.topic)["ok"])

    def test_corrupt_line_duplicate_key_and_nan_are_refused(self):
        path = self.topic / "ledger" / "facts.jsonl"
        for body in ('{"id": "F1",\n', '{"id": "F1", "id": "F2", "schema_version": 1}\n',
                     '{"id": "F1", "schema_version": 1, "x": NaN}\n', "[1]\n"):
            with self.subTest(body=body):
                path.write_text(body, encoding="utf-8")
                with self.assertRaises(ValueError):
                    ledger.read_records(self.topic, "F")
                self.assertFalse(ledger.verify_ledger(self.topic)["ok"])

    def test_ledger_directory_symlink_is_refused(self):
        outside = self.topic.parent / "outside"
        outside.mkdir()
        (self.topic / "ledger").rename(self.topic / "ledger-real")
        try:
            (self.topic / "ledger").symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlink を作れない環境")
        with self.assertRaisesRegex(ValueError, "symlink"):
            ledger.load_meta(self.topic)
        with self.assertRaises(ValueError):
            self.fact("a.md", 1, "uses 2.5 GiB of memory")

    def test_ledger_file_symlink_is_refused(self):
        target = self.topic / "elsewhere.jsonl"
        target.write_text("", encoding="utf-8")
        try:
            (self.topic / "ledger" / "facts.jsonl").symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("symlink を作れない環境")
        with self.assertRaises(ValueError):
            ledger.read_records(self.topic, "F")
        with self.assertRaises(ValueError):
            self.fact("a.md", 1, "uses 2.5 GiB of memory")

    def test_init_is_not_repeatable_and_validates_inputs(self):
        with self.assertRaisesRegex(ValueError, "初期化済み"):
            ledger.init_ledger(self.topic, "別の問い", now=NOW)
        other = self.topic.parent / "other"
        other.mkdir()
        for kwargs in ({"question": " "}, {"question": "q", "gear": 4}, {"question": "q", "gear": True},
                       {"question": "q", "allowed_terms": [""]}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                ledger.init_ledger(other, **kwargs)
        with self.assertRaisesRegex(ValueError, "未初期化"):
            ledger.add_rival(other, title="t", target_claim="c", opposing_fids=["F1"])

    def test_writes_are_deterministic_with_injected_now(self):
        self.basic_facts()
        first = ledger.ledger_hashes(self.topic)
        self.assertEqual(first, ledger.ledger_hashes(self.topic))
        self.assertEqual(first["predictions.jsonl"], "absent")  # 無いファイルは空ファイルと区別する
        self.assertRegex(first["facts.jsonl"], r"^[0-9a-f]{64}$")
        self.assertTrue(first["sources_snapshot"].startswith("v1:"))
        self.fact("a.md", 3, "rose by 30%")
        self.assertNotEqual(first["facts.jsonl"], ledger.ledger_hashes(self.topic)["facts.jsonl"])
        self.assertEqual(ledger.read_records(self.topic, "F")[0]["created_at"], NOW)


# ---------------------------------------------------------------------------
# ledger: 派生式
# ---------------------------------------------------------------------------

class EvaluatorTests(unittest.TestCase):
    def test_exact_arithmetic_without_floating_point(self):
        self.assertEqual(ledger.evaluate_derived("a + b", {"a": Decimal("0.1"), "b": Decimal("0.2")}), Decimal("0.3"))
        self.assertEqual(ledger.evaluate_derived("a / b", {"a": Fraction(1), "b": Fraction(3)}, round_digits=4),
                         Decimal("0.3333"))
        self.assertEqual(ledger.decimal_text(ledger.evaluate_derived("a * GIB", {"a": Decimal("2.5")})), "2684354560")
        self.assertEqual(ledger.evaluate_derived("-a + +b", {"a": 3, "b": 1}), Decimal(-2))

    def test_gb_and_gib_are_different_constants(self):
        self.assertEqual(ledger.ALLOWED_CONSTANTS["GB"], 1000**3)
        self.assertEqual(ledger.ALLOWED_CONSTANTS["GIB"], 1024**3)
        one = {"x": Decimal(1)}
        self.assertNotEqual(ledger.evaluate_derived("x * GB", one), ledger.evaluate_derived("x * GIB", one))
        self.assertEqual(ledger.decimal_text(ledger.evaluate_derived("x * GIB / GB", one, round_digits=3)), "1.074")

    def test_rounding_is_half_away_from_zero_and_keeps_digits(self):
        half = {"x": Decimal("2.5"), "y": Decimal(1)}
        self.assertEqual(ledger.decimal_text(ledger.evaluate_derived("x / y", half, round_digits=0)), "3")
        self.assertEqual(ledger.decimal_text(ledger.evaluate_derived("-x / y", half, round_digits=0)), "-3")
        self.assertEqual(ledger.decimal_text(ledger.evaluate_derived("y / y", half, round_digits=2)), "1.00")
        self.assertEqual(ledger.decimal_text(ledger.evaluate_derived("x - x", half, round_digits=2)), "0.00")

    def test_unsafe_or_unsupported_expressions_are_refused(self):
        inputs = {"x": Decimal(2)}
        bad = ["x * 2", "2", "x ** 2", "x // x", "x % x", "__import__('os')", "x.real", "x[0]", "abs(x)", "lambda: x",
               "x if x else x", "x < x", "[x]", "(x, x)", "'a'", "True", "y", "x * KB2", "", "   ", "x +", "x; x",
               "import os", "x\n+ x" + "+ ()", "x * (1)", "x * 1.5", "x @ x", "~x", "not x", "x and x", "f'{x}'",
               "x * __builtins__"]
        for expr in bad:
            with self.subTest(expr=expr), self.assertRaises(ValueError):
                ledger.evaluate_derived(expr, inputs)

    def test_division_by_zero_depth_size_and_name_clash(self):
        with self.assertRaisesRegex(ValueError, "0 で割る"):
            ledger.evaluate_derived("x / (x - x)", {"x": Decimal(3)})
        with self.assertRaisesRegex(ValueError, "入れ子"):
            ledger.evaluate_derived("+".join(["x"] * 20), {"x": Decimal(1)})
        with self.assertRaisesRegex(ValueError, "節"):
            ledger.evaluate_derived("+".join(["x"] * 40), {"x": Decimal(1)})
        with self.assertRaisesRegex(ValueError, "字まで"):
            ledger.evaluate_derived("x" + " " * 500 + "+ x", {"x": Decimal(1)})
        with self.assertRaisesRegex(ValueError, "衝突"):
            ledger.evaluate_derived("GB", {"GB": Decimal(1)})
        for bad in (1.5, True, "1", None, float("nan")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                ledger.evaluate_derived("x", {"x": bad})
        with self.assertRaises(ValueError):
            ledger.evaluate_derived("x", {"x": Decimal("NaN")})

    def test_deeply_nested_input_does_not_crash(self):
        with self.assertRaises(ValueError):
            ledger.evaluate_derived("(" * 300 + "x" + ")" * 300, {"x": Decimal(1)})

    def test_number_literals(self):
        self.assertEqual(ledger.parse_number_literal("1,024"), 1024)
        self.assertEqual(ledger.parse_number_literal("２．５"), Fraction(5, 2))
        self.assertEqual(ledger.parse_number_literal("-0.5"), Fraction(-1, 2))
        for bad in ("1e3", "1,02", "", "abc", "1.", ".5", "0x10", 5):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                ledger.parse_number_literal(bad)

    def test_number_must_stand_alone_in_a_quote(self):
        text = "Version 12.5 shipped; latency 25 ms; delta -5 here; 2019-2020 range"
        self.assertTrue(ledger.number_in_quote("12.5", text))
        self.assertTrue(ledger.number_in_quote("25", text))
        self.assertFalse(ledger.number_in_quote("2.5", text))  # 12.5 の途中
        self.assertFalse(ledger.number_in_quote("5", text))  # 12.5・25 の途中と、-5 の負号の直後だけ
        self.assertTrue(ledger.number_in_quote("-5", text))
        self.assertTrue(ledger.number_in_quote("2020", text))
        self.assertFalse(ledger.number_in_quote("-2020", text))
        self.assertTrue(ledger.number_in_quote("5", "GPT-5 launched"))  # 語の中のハイフンは負号でない
        self.assertFalse(ledger.number_in_quote("-5", "GPT-5 launched"))
        self.assertTrue(ledger.number_in_quote("25", "latency 25 ms", "ms"))  # バイトでない単位は直後の確認をしない
        self.assertTrue(ledger.number_in_quote("2.5", "uses 2.5 GiB", "GiB"))
        self.assertFalse(ledger.number_in_quote("2.5", "uses 2.5 GB", "GiB"))
        self.assertFalse(ledger.number_in_quote("2.5", "uses 2.5 GiBs", "GiB"))


class DerivedTests(TopicCase):
    def setUp(self):
        super().setUp()
        self.basic_facts()

    def derived(self, expr: str, inputs: dict, **kwargs) -> dict:
        return ledger.add_derived(self.topic, expr=expr, inputs=inputs, now=NOW, **kwargs)

    GIB = {"x": {"fid": "F1", "number": "2.5", "unit": "GiB"}}

    def test_gib_to_bytes_is_exact_and_gb_is_refused_for_a_gib_number(self):
        record = self.derived("x * GIB", self.GIB)
        self.assertEqual((record["id"], record["computed"], record["exact"]), ("D1", "2684354560", "2684354560"))
        with self.assertRaisesRegex(ValueError, "GIB"):
            self.derived("x * GB", self.GIB)
        record = self.derived("x * GIB / GB", self.GIB, round_digits=3, expected="2.684")
        self.assertEqual(record["computed"], "2.684")

    def test_si_number_with_iec_constant_is_refused(self):
        self.fact("a.md", 1, "uses 2.5 GiB of memory")  # F5。単位を GB と偽って申告させる
        with self.assertRaisesRegex(ValueError, "抜き書きに無い"):
            self.derived("x * GIB", {"x": {"fid": "F5", "number": "2.5", "unit": "GB"}})
        (self.sources / "si.md").write_text("The disk holds 4 GB of data.\n", encoding="utf-8")
        with (self.topic / "fetch-log.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(jsonl({"name": "si", "url": "https://example.com/si", "status": "OK", "at": NOW, "file": "si.md"}))
        fid = self.fact("si.md", 1, "holds 4 GB of data")["id"]
        with self.assertRaisesRegex(ValueError, "定数 GB"):
            self.derived("x * GIB", {"x": {"fid": fid, "number": "4", "unit": "GB"}})
        self.assertEqual(self.derived("x * GB", {"x": {"fid": fid, "number": "4", "unit": "GB"}})["computed"], "4000000000")

    def test_omitted_unit_is_inferred_from_the_quote(self):
        no_unit = {"x": {"fid": "F1", "number": "2.5"}}  # 抜き書きは「2.5 GiB」
        for expr in ("x * GB", "x * MB", "x * MIB / GB", "x * MB / GB"):
            with self.subTest(expr=expr), self.assertRaisesRegex(ValueError, "GIB"):
                self.derived(expr, no_unit)
        self.assertEqual(self.derived("x * GIB", no_unit)["computed"], "2684354560")
        self.assertEqual(self.derived("x + x", no_unit)["computed"], "5")  # 定数を使わない式は単位の検査の対象外

    def test_fabricated_expected_is_refused(self):
        for expected in ("9.9", "2.68", "3"):
            with self.subTest(expected=expected), self.assertRaisesRegex(ValueError, "expected"):
                self.derived("x * GIB / GB", self.GIB, round_digits=3, expected=expected)
        self.derived("x * GIB / GB", self.GIB, round_digits=2, expected="2.68")
        with self.assertRaises(ValueError):
            self.derived("x * GIB / GB", self.GIB, expected=2.684)  # float は誤差が入るため断る
        with self.assertRaisesRegex(ValueError, "expected"):  # 丸めなしの割り切れない値（2.5/60）は厳密に一致できない
            self.derived("x / SECONDS_PER_MINUTE", self.GIB, expected="0.04166666")
        self.derived("x / SECONDS_PER_MINUTE", self.GIB, round_digits=4, expected="0.0417")

    def test_inputs_must_be_active_verified_facts_with_the_number_in_the_quote(self):
        cases = [
            ({"x": {"fid": "F99", "number": "2.5", "unit": "GiB"}}, "活きた事実でない"),
            ({"x": {"fid": "F1", "number": "3.5", "unit": "GiB"}}, "抜き書きに無い"),
            ({"x": {"fid": "F1", "number": "5", "unit": "GiB"}}, "抜き書きに無い"),  # 2.5 の途中
            ({"x": {"fid": "F1", "number": "2.5", "unit": "MiB"}}, "抜き書きに無い"),  # 単位が違う
            ({"x": {"fid": "F1"}}, "形"),
            ({"x": {"fid": "F1", "number": 2.5}}, "文字列"),
            ({"x": {"fid": ["F1"], "number": "2.5"}}, "文字列"),
            ({"X": {"fid": "F1", "number": "2.5"}}, "入力名"),
            ({"gb": {"fid": "F1", "number": "2.5"}}, None),
            ({}, "inputs が空"),
        ]
        for inputs, needle in cases:
            with self.subTest(inputs=inputs), self.assertRaises(ValueError) as caught:
                self.derived("x * GIB" if "x" in inputs else "gb * GIB", inputs)
            if needle:
                self.assertIn(needle, str(caught.exception))

    def test_bare_literals_and_unknown_names_are_refused(self):
        for expr in ("x * 1024", "x * 2.5", "x + y", "x ** 2", "__import__('os').system('x')", "x.real", "abs(x)"):
            with self.subTest(expr=expr), self.assertRaises(ValueError):
                self.derived(expr, self.GIB)

    def test_input_from_a_tombstoned_fact_is_refused_and_later_tombstoning_is_caught(self):
        self.derived("x * GIB", self.GIB)
        ledger.tombstone_fact(self.topic, "F1", reason="撤回", now=NOW)
        errors = ledger.verify_ledger(self.topic)["errors"]
        self.assertTrue(any("D1" in e and "F1" in e for e in errors), errors)
        with self.assertRaises(ValueError):
            self.derived("x * GIB", self.GIB)
        ledger.tombstone_derived(self.topic, "D1", reason="入力の撤回", now=NOW)
        self.assertTrue(ledger.verify_ledger(self.topic)["ok"])

    def test_hand_edited_computed_or_inputs_are_caught_by_verify(self):
        self.derived("x * GIB", self.GIB)
        for key, value in (("computed", "9999"), ("exact", "9999")):
            with self.subTest(key=key):
                self.rewrite_records("derived.jsonl", lambda rs, k=key, v=value: rs[0].update({k: v}))
                errors = ledger.verify_ledger(self.topic)["errors"]
                self.assertTrue(any(key in e and "再計算" in e for e in errors), errors)
                self.rewrite_records("derived.jsonl", lambda rs: rs[0].update(computed="2684354560", exact="2684354560"))
        self.rewrite_records("derived.jsonl", lambda rs: rs[0]["inputs"]["x"].update(number="3.5"))
        self.assertFalse(ledger.verify_ledger(self.topic)["ok"])
        self.rewrite_records("derived.jsonl", lambda rs: rs[0]["inputs"]["x"].update(number="2.5"))
        self.rewrite_records("derived.jsonl", lambda rs: rs[0].update(expr="x * 1024"))
        self.assertFalse(ledger.verify_ledger(self.topic)["ok"])

    def test_round_digits_validation(self):
        for bad in (-1, 16, True, 1.5, "2"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.derived("x * GIB", self.GIB, round_digits=bad)

    def test_dependents_are_reported_when_a_fact_is_tombstoned(self):
        self.derived("x * GIB", self.GIB)
        self.assertEqual(ledger.tombstone_fact(self.topic, "F1", reason="撤回", now=NOW)["dependents"], ["D1"])


# ---------------------------------------------------------------------------
# ledger: 予測・前提・対立説明
# ---------------------------------------------------------------------------

class OtherRecordTests(TopicCase):
    def test_prediction_seals_the_sources_snapshot(self):
        sealed = ledger.add_prediction(self.topic, claim="p99 は 50 ms を超える", now=NOW)
        self.assertEqual(sealed["id"], "P1")
        self.assertEqual(sealed["sources_snapshot"], _core.sources_snapshot(self.sources))
        self.assertEqual(sealed["sources_count_at_seal"], _core.count_sources(self.sources))
        self.assertTrue(sealed["post_hoc"])  # 保存済みの原文があるため、申告が無くても事後の封印として刻む
        (self.sources / "late.md").write_text("late arrival\n", encoding="utf-8")
        self.assertNotEqual(ledger.add_prediction(self.topic, claim="別", now=NOW)["sources_snapshot"],
                            sealed["sources_snapshot"])

    def test_prediction_with_existing_evidence_or_flag_is_post_hoc(self):
        self.basic_facts()
        self.assertTrue(ledger.add_prediction(self.topic, claim="a", resolved_fids=["F1"], now=NOW)["post_hoc"])
        self.assertTrue(ledger.add_prediction(self.topic, claim="b", post_hoc=True, now=NOW)["post_hoc"])
        with self.assertRaises(ValueError):
            ledger.add_prediction(self.topic, claim="c", resolved_fids=["F99"], now=NOW)
        self.rewrite_records("predictions.jsonl", lambda rs: rs[0].update(post_hoc=False))
        self.assertTrue(any("post_hoc" in e for e in ledger.verify_ledger(self.topic)["errors"]))

    def test_assumption_and_rival_reference_active_facts_only(self):
        self.basic_facts()
        a = ledger.add_assumption(self.topic, statement="負荷は一定", dependent_claims=["結論1"], evidence_fids=["F1"],
                                  refuting_fids=["F3"], now=NOW)
        self.assertEqual((a["id"], a["status"]), ("A1", "active"))
        with self.assertRaises(ValueError):
            ledger.add_assumption(self.topic, statement="x", evidence_fids=["F99"], now=NOW)
        with self.assertRaises(ValueError):
            ledger.add_assumption(self.topic, statement="x", status="weird", now=NOW)
        with self.assertRaises(ValueError):
            ledger.add_rival(self.topic, title="対立", target_claim="結論", opposing_fids=[], now=NOW)
        with self.assertRaises(ValueError):
            ledger.add_rival(self.topic, title="対立", target_claim="結論", opposing_fids=["F99"], now=NOW)
        ledger.tombstone_fact(self.topic, "F3", reason="撤回", now=NOW)
        with self.assertRaises(ValueError):
            ledger.add_rival(self.topic, title="対立", target_claim="結論", opposing_fids=["F3"], now=NOW)
        self.assertFalse(ledger.verify_ledger(self.topic)["ok"])  # A1 が墓標の F3 を指している

    def test_counts_in_verify_result(self):
        self.basic_facts()
        ledger.tombstone_fact(self.topic, "F4", reason="撤回", now=NOW)
        counts = ledger.verify_ledger(self.topic)["counts"]
        self.assertEqual(counts["F"], {"active": 3, "tombstone": 1})
        self.assertEqual(counts["D"], {"active": 0, "tombstone": 0})


# ---------------------------------------------------------------------------
# article: 標準 Markdown・引用・手書き脚注
# ---------------------------------------------------------------------------

class MarkdownTests(TopicCase):
    def setUp(self):
        super().setUp()
        self.basic_facts()

    GOOD = ("# 題\n\n## 結果\n\n平均で **2.5 GiB** を使い[^F1]、遅延は 42 ms に下がった[^F2]。\n\n"
            "| 項目 | 値 |\n|---|---|\n| メモリ | 2.5 GiB |\n| 遅延 | 42 ms |\n\n"
            "- 箇条書き\n- 配列 `arr[0]` と `[1]` はコード\n\n```python\nx = items[1]\nprint([2])\n```\n\n"
            "[リンク](https://example.com/a?x=1.5) と [参照][ref]\n\n[ref]: https://example.com/\n")

    def test_standard_markdown_passes_and_is_preserved(self):
        result = self.check(self.GOOD)
        self.assertTrue(result["ok"], result["errors"])
        numbered = result["numbered_markdown"]
        for kept in ("| 項目 | 値 |", "**2.5 GiB**", "`arr[0]`", "`[1]`", "x = items[1]", "print([2])", "[リンク](https://example.com/a?x=1.5)"):
            self.assertIn(kept, numbered)

    def test_display_numbers_follow_first_appearance_without_touching_the_file(self):
        body = "## 結果\n\n後ろの事実[^F2]が先、次に[^F1]、再び[^F2]。コード `[^F1]` はそのまま。\n"
        result = self.check(body)
        self.assertEqual(result["citation_map"], {"F2": 1, "F1": 2})
        self.assertIn("後ろの事実[1]が先、次に[2]、再び[1]", result["numbered_markdown"])
        self.assertIn("`[^F1]`", result["numbered_markdown"])
        self.assertEqual((self.topic / "article.md").read_text(encoding="utf-8"), body)
        self.assertEqual([c["n"] for c in result["citations"]], [1, 2])
        self.assertEqual(result["citations"][0]["fid"], "F2")

    def test_unknown_or_invalid_citations_are_errors(self):
        self.assertErrorMentions(self.check("## 結果\n\n根拠[^F99]。\n"), "F99")
        for marker in ("[^1]", "[^F01]", "[^x]", "[^F1 ]", "[^F]"):
            with self.subTest(marker=marker):
                self.assertErrorMentions(self.check(f"## 結果\n\n根拠{marker}。\n"), "脚注")
        self.assertErrorMentions(self.check("## 結果\n\n本文\n\n[^F1]: 定義は書けない\n"), "脚注")

    def test_hand_typed_bracket_footnotes_are_errors_but_code_and_links_are_not(self):
        self.assertErrorMentions(self.check("## 結果\n\nそう言われている [1]。\n"), "手書きの脚注")
        self.assertErrorMentions(self.check("## 結果\n\n文末の[2]\n"), "手書きの脚注")
        ok = self.check("## 結果\n\n`arr[0]` と items[0] と [x](https://example.com/) と [a][1] と ```[3]```。\n\n[1]: https://e.com/\n")
        self.assertTrue(ok["ok"], ok["errors"])

    def test_raw_html_is_refused_outside_code(self):
        for html_text in ("<svg width='1'></svg>", "<script>alert(1)</script>", "<iframe src=x></iframe>",
                          "<style>p{}</style>", "<object data=x></object>", "<embed src=x>", "<img src=x onerror=1>",
                          "<div class='x'>t</div>", "<SVG>", "< script>"):
            with self.subTest(html_text=html_text):
                self.assertErrorMentions(self.check(f"## 結果\n\n本文 {html_text} 本文\n"), "HTML")
        safe = self.check("## 結果\n\n`<svg>` と `<script>` と\n\n```html\n<svg><script>1</script></svg>\n```\n\n<https://example.com/x>\n")
        self.assertTrue(safe["ok"], safe["errors"])

    def test_dangerous_links_are_refused(self):
        for target in ("javascript:alert(1)", "JavaScript:x", "java\tscript:x", "&#106;avascript:x", "data:text/html,x",
                       "vbscript:x", "file:///etc/passwd"):
            with self.subTest(target=target):
                self.assertErrorMentions(self.check(f"## 結果\n\n[x]({target})\n"), "危険なリンク")
        self.assertErrorMentions(self.check("## 結果\n\n[x][r]\n\n[r]: javascript:alert(1)\n"), "危険なリンク")
        self.assertErrorMentions(self.check("## 結果\n\n<javascript:alert(1)>\n"), "危険なリンク")
        self.assertTrue(self.check("## 結果\n\n`[x](javascript:1)`\n")["ok"])

    def test_html_comments_other_than_rival_markers_are_refused(self):
        self.assertErrorMentions(self.check("## 結果\n\n<!-- 隠しメモ -->\n"), "HTML コメント")
        self.assertErrorMentions(self.check("## 結果\n\n<!-- 閉じない\n"), "閉じていない")
        self.assertTrue(self.check("## 結果\n\n`<!-- コード内 -->`\n")["ok"])

    def test_article_path_confinement_and_encoding(self):
        outside = self.topic.parent / "outside.md"
        outside.write_text("## 結果\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "topic の外"):
            article.check_article(self.topic, article_path=outside)
        with self.assertRaises(ValueError):
            article.check_article(self.topic)  # article.md が無い
        self.write_article("x")
        (self.topic / "article.md").write_bytes(b"\xff\xfe bad")
        with self.assertRaisesRegex(ValueError, "UTF-8"):
            article.check_article(self.topic)
        (self.topic / "article.md").unlink()
        try:
            (self.topic / "article.md").symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("symlink を作れない環境")
        with self.assertRaisesRegex(ValueError, "symlink"):
            article.check_article(self.topic)


# ---------------------------------------------------------------------------
# article: 対立区画
# ---------------------------------------------------------------------------

class RivalTests(TopicCase):
    def setUp(self):
        super().setUp()
        self.basic_facts()
        # F3=独立した出典の反対事実。F4 は F1 と同じ origin（a）の言い換え
        ledger.add_rival(self.topic, title="遅延は別の値", target_claim="42 ms", opposing_fids=["F3"], now=NOW)

    def body(self, rival: str, tail: str = "") -> str:
        return f"## 結果\n\n遅延は 42 ms[^F2]。\n\n{rival}\n\n## まとめ\n\n以上。\n{tail}"

    VALID = "<!-- rival:R1 -->\n別の測定では 12.5 ms という値もある[^F3]。\n<!-- /rival -->"

    def test_valid_rival_in_a_body_chapter_passes(self):
        result = self.check(self.body(self.VALID))
        self.assertTrue(result["ok"], result["errors"])
        self.assertEqual(result["rivals"][0]["id"], "R1")
        self.assertEqual(result["rivals"][0]["cited_fids"], ["F3"])

    def test_missing_rival_block_is_an_error(self):
        self.assertErrorMentions(self.check(self.body("")), "R1")

    def test_block_without_an_opposing_fact_is_an_error_even_for_same_origin_facts(self):
        # F1・F4 は R1 の反対事実（F3）と別。同じ出典（a）の言い換えを引いても免除されない
        for cited in ("", "[^F1]", "[^F4]", "[^F2]"):
            with self.subTest(cited=cited):
                block = f"<!-- rival:R1 -->\n別の見方もある{cited}。\n<!-- /rival -->"
                self.assertErrorMentions(self.check(self.body(block)), "反対の事実")

    def test_rival_block_after_an_appendix_heading_is_an_error(self):
        for heading in ("## 付録", "## Appendix", "# appendix A", "### 参考文献", "## References", "##補遺"):
            with self.subTest(heading=heading):
                result = self.check(f"## 結果\n\n遅延は 42 ms[^F2]。\n\n{heading}\n\n{self.VALID}\n")
                self.assertErrorMentions(result, "付録")
        before = self.check(f"## 結果\n\n遅延は 42 ms[^F2]。\n\n{self.VALID}\n\n## 付録\n\n補足。\n")
        self.assertTrue(before["ok"], before["errors"])

    def test_malformed_blocks_are_errors(self):
        cases = {
            "unclosed": "<!-- rival:R1 -->\n本文[^F3]\n",
            "close_only": "本文\n<!-- /rival -->\n",
            "nested": "<!-- rival:R1 -->\n<!-- rival:R1 -->\n本文[^F3]\n<!-- /rival -->\n<!-- /rival -->\n",
            "unknown": self.VALID + "\n<!-- rival:R9 -->\n本文[^F3]\n<!-- /rival -->",
            "duplicate": self.VALID + "\n" + self.VALID,
            "empty": "<!-- rival:R1 -->\n   \n<!-- /rival -->",
            "bad_id": "<!-- rival:R01 -->\n本文[^F3]\n<!-- /rival -->",
        }
        for name, block in cases.items():
            with self.subTest(name=name):
                self.assertFalse(self.check(self.body(block))["ok"])

    def test_withdrawn_rival_needs_no_block_and_tombstoned_rival_cannot_be_used(self):
        self.rewrite_records("rivals.jsonl", lambda rs: rs[0].update(status="withdrawn"))
        self.assertTrue(self.check(self.body(""))["ok"])
        self.assertErrorMentions(self.check(self.body(self.VALID)), "活きた対立説明でない")

    def test_rival_marker_inside_code_is_not_a_block(self):
        result = self.check(self.body("```\n<!-- rival:R1 -->\n別[^F3]\n<!-- /rival -->\n```"))
        self.assertErrorMentions(result, "R1")


# ---------------------------------------------------------------------------
# article: 数値の接地
# ---------------------------------------------------------------------------

class NumberGroundingTests(TopicCase):
    def setUp(self):
        super().setUp()
        self.basic_facts()
        self.fact("ja.md", 1, "平均で2.5倍に高速化した")  # F5
        ledger.add_derived(self.topic, expr="x * GIB / GB", inputs={"x": {"fid": "F1", "number": "2.5", "unit": "GiB"}},
                           round_digits=3, now=NOW)  # D1 = 2.684

    def ungrounded(self, line: str) -> dict:
        return self.check(f"## 結果\n\n{line}\n")

    def test_ungrounded_numbers_are_errors_in_prose_tables_and_code(self):
        for line in ("遅延は 7.5 ms だった。", "平均 99 ms。", "30% 改善した。", "100円かかる。", "2.5 倍ではなく 3.5倍。",
                     "| 項目 | 値 |\n|---|---|\n| 遅延 | 99 ms |", "```\nlatency = 88.8\n```", "`値は 77.7`",
                     "約 1,024 MiB を使う。", "p < 0.05 で有意。", "- 範囲は 10〜20% とされる。", "負の値 -3.5 もある。",
                     "遅れは1\u200b9.5 だ。", "全角で９９．９倍と書く。", "```\nlatency,99.9\n```", "配列は [12.5,99.8] だ。",
                     "全角のカンマ，77.7 の後。", "avg99.9ms で動く。", "## 99.9 ms の改善", "| a,b |\n|---|\n| x,66.6 |",
                     "GPT-5.2ms は別。", "値は(88.8)。"):
            with self.subTest(line=line):
                self.assertErrorMentions(self.ungrounded(line), "根拠の無い数値")

    def test_numbers_grounded_in_quotes_or_derived_values_pass(self):
        for line in ("遅延は 42 ms[^F2]。", "平均 2.5 GiB[^F1]。", "12.5 ms という測定[^F3]。", "42ms と 42 ms。",
                     "メモリは約 2.684 GB に相当する。", "平均で2.5倍[^F5]。", "全角で２．５倍と書く[^F5]。",
                     "| 項目 | 値 |\n|---|---|\n| 遅延 | 42 ms |\n| 換算 | 2.684 GB |", "```\nlatency = 42.0\n```",
                     "42.00 ms でも同じ値[^F2]。"):
            with self.subTest(line=line):
                result = self.ungrounded(line)
                self.assertTrue(result["ok"], (line, result["errors"]))

    def test_hand_edited_derived_value_does_not_ground_numbers(self):
        self.rewrite_records("derived.jsonl", lambda rs: rs[0].update(computed="9.999", exact="9.999"))
        result = self.ungrounded("換算は 9.999 GB。")
        self.assertFalse(result["ok"])
        self.assertTrue(any("根拠の無い数値" in e for e in result["errors"]), result["errors"])

    def test_tombstoned_fact_no_longer_grounds_a_number(self):
        ledger.tombstone_fact(self.topic, "F3", reason="撤回", now=NOW)
        self.assertErrorMentions(self.ungrounded("12.5 ms という測定。"), "根拠の無い数値")

    def test_bare_integers_and_syntax_are_not_measurements(self):
        text = ("## 3.2 設計\n\n3つの理由がある。第2章を見る。1. 手順\n\n2026-12-08 と 2026年12月8日 と 12月 と 2026年。\n"
                "v3.1.4 と 1.2.3 の版。https://example.com/v1.5/2.5 を参照。\n\n1. 手順1\n2. 手順2\n")
        result = self.ungrounded(text)
        self.assertTrue(result["ok"], result["errors"])

    def test_allowed_terms_exempt_listed_words_only(self):
        self.assertErrorMentions(self.ungrounded("Python 3.12 で動く。"), "3.12")
        path = self.topic / "ledger" / "meta.json"
        meta = json.loads(path.read_text(encoding="utf-8"))
        meta["allowed_terms"] = ["Python 3.12"]
        path.write_text(json.dumps(meta), encoding="utf-8")
        self.assertTrue(self.ungrounded("Python 3.12 で動く。")["ok"])
        self.assertErrorMentions(self.ungrounded("Python 3.12 と 3.13 で動く。"), "3.13")

    def test_model_names_with_hyphen_are_not_negative_numbers(self):
        for line in ("GPT-5.2 は新しい。", "GPT-5 は新しい。", "Claude-3.5 と Qwen2.5 と H100 を使う。"):
            with self.subTest(line=line):
                self.assertTrue(self.ungrounded(line)["ok"])
        self.assertErrorMentions(self.ungrounded("ver-99.9 ms は嘘。"), "99.9 ms")  # 単位が付く数は名前の一部にしない
        self.assertErrorMentions(self.ungrounded("差は -3.5 だった。"), "-3.5")

    def test_man_oku_units_compare_with_scaled_value(self):
        self.fact("a.md", 1, "uses 2.5 GiB of memory")
        (self.sources / "m.md").write_text("売上は30,000人に達した。\n", encoding="utf-8")
        with (self.topic / "fetch-log.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(jsonl({"name": "m", "url": "https://example.com/m", "status": "OK", "at": NOW, "file": "m.md"}))
        self.fact("m.md", 1, "30,000人に達した")
        self.assertTrue(self.ungrounded("3万人が使う。")["ok"])
        self.assertErrorMentions(self.ungrounded("4万人が使う。"), "4万")


# ---------------------------------------------------------------------------
# article: chart
# ---------------------------------------------------------------------------

class ChartTests(TopicCase):
    def setUp(self):
        super().setUp()
        self.basic_facts()
        ledger.add_derived(self.topic, expr="x * GIB / GB", inputs={"x": {"fid": "F1", "number": "2.5", "unit": "GiB"}},
                           round_digits=3, now=NOW)

    def chart(self, spec: str) -> dict:
        return self.check(f"## 結果\n\n```chart\n{spec}\n```\n")

    GOOD = ('{"type": "bar", "title": "遅延の比較", "series": [{"name": "測定", "points": ['
            '{"label": "社内", "fid": "F2", "value": 42}, {"label": "外部", "fid": "F3", "value": 12.5},'
            '{"label": "換算", "did": "D1", "value": "2.684"}]}]}')

    def test_valid_chart_is_compiled_deterministically(self):
        result = self.chart(self.GOOD)
        self.assertTrue(result["ok"], result["errors"])
        chart = result["charts"][0]
        self.assertEqual((chart["type"], chart["title"], chart["line"]), ("bar", "遅延の比較", 3))  # フェンスの行
        self.assertEqual([p["value"] for p in chart["series"][0]["points"]], ["42", "12.5", "2.684"])
        self.assertEqual([p["ref"] for p in chart["series"][0]["points"]], ["F2", "F3", "D1"])
        self.assertEqual(self.chart(self.GOOD)["charts"], result["charts"])
        for kind in article.CHART_TYPES:
            with self.subTest(kind=kind):
                self.assertTrue(self.chart(self.GOOD.replace('"bar"', f'"{kind}"'))["ok"])

    def test_fabricated_values_and_bad_references_are_errors(self):
        cases = {
            "fabricated": self.GOOD.replace('"value": 42}', '"value": 43}'),
            "fabricated_derived": self.GOOD.replace('"2.684"', '"2.685"'),
            "wrong_ref": self.GOOD.replace('"fid": "F2"', '"fid": "F3"'),
            "unknown_fid": self.GOOD.replace('"fid": "F2"', '"fid": "F99"'),
            "unknown_did": self.GOOD.replace('"did": "D1"', '"did": "D9"'),
            "both_refs": self.GOOD.replace('"fid": "F2"', '"fid": "F2", "did": "D1"'),
            "no_ref": self.GOOD.replace('"fid": "F2", ', ""),
            "bad_type": self.GOOD.replace('"bar"', '"pie"'),
            "no_title": self.GOOD.replace('"title": "遅延の比較", ', ""),
            "empty_title": self.GOOD.replace("遅延の比較", " "),
            "html_label": self.GOOD.replace("社内", "<b>社内</b>"),
            "non_number": self.GOOD.replace('"value": 42}', '"value": "約42"}'),
            "bool_value": self.GOOD.replace('"value": 42}', '"value": true}'),
            "extra_key": self.GOOD.replace('"type"', '"color": "red", "type"'),
            "empty_series": '{"type": "bar", "title": "t", "series": []}',
            "not_json": "{type: bar}",
            "nan": self.GOOD.replace('"value": 42}', '"value": NaN}'),
            "array": "[1, 2]",
        }
        for name, spec in cases.items():
            with self.subTest(name=name):
                result = self.chart(spec)
                self.assertFalse(result["ok"], name)
                self.assertTrue(any("chart" in e for e in result["errors"]), result["errors"])

    def test_duplicate_json_keys_are_rejected(self):
        spec = self.GOOD.replace('"type": "bar",', '"type": "bar", "type": "line",')
        self.assertErrorMentions(self.chart(spec), "重複")
        point = self.GOOD.replace('"label": "社内",', '"label": "社内", "value": 1,')
        self.assertErrorMentions(self.chart(point), "重複")

    def test_unclosed_chart_fence_is_an_error(self):
        self.assertErrorMentions(self.check("## 結果\n\n```chart\n" + self.GOOD + "\n"), "閉じていない")

    def test_chart_labels_with_digits_do_not_bypass_grounding(self):
        spec = self.GOOD.replace("社内", "社内 99.5 ms")
        self.assertErrorMentions(self.chart(spec), "根拠の無い数値")


# ---------------------------------------------------------------------------
# article: 内部の言葉の漏れ・多言語
# ---------------------------------------------------------------------------

class LeakAndLanguageTests(TopicCase):
    def setUp(self):
        super().setUp()
        self.basic_facts()
        ledger.add_rival(self.topic, title="別説", target_claim="c", opposing_fids=["F3"], now=NOW)
        ledger.add_assumption(self.topic, statement="前提", now=NOW)
        ledger.add_prediction(self.topic, claim="予測", now=NOW)
        ledger.add_derived(self.topic, expr="x * GIB", inputs={"x": {"fid": "F1", "number": "2.5", "unit": "GiB"}},
                           round_digits=0, now=NOW)
        self.rival = "\n<!-- rival:R1 -->\n別の測定[^F3]。\n<!-- /rival -->\n"

    def prose(self, line: str) -> dict:
        return self.check(f"## 結果\n\n{line}\n{self.rival}")

    def test_internal_ids_in_prose_are_errors(self):
        for line in ("事実 F1 による。", "派生式 D1 の値。", "前提 A1 に依存。", "予測 P1 は外れ。", "対立 R1 を参照。",
                     "（F2）と書く。", "## F1 の話"):
            with self.subTest(line=line):
                self.assertErrorMentions(self.prose(line), "内部の言葉")

    def test_zero_width_obfuscated_ids_are_caught(self):
        for line in ("事実 F\u200b1 による。", "前提 A\u200c1 に依存。", "予測 P\u200d1 は外れ。", "F\u20601 だ", "F\ufeff1 だ",
                     "引用 [^F\u200b1] のつもり。"):
            with self.subTest(line=line):
                self.assertErrorMentions(self.prose(line), "内部の言葉")

    def test_ids_in_code_citations_and_unrelated_words_pass(self):
        for line in ("コード `F1` と `D1` は許す。", "```\nF1 D1 A1\n```", "A4 の用紙と F1 スコアと M1 チップ。",
                     "AWS S3 と P2P と HTTP/2 と R2D2 と ABC1 と xF1。", "引用 [^F1] は印。"):
            with self.subTest(line=line):
                result = self.prose(line)
                self.assertTrue(result["ok"], (line, result["errors"]))

    def test_id_like_words_absent_from_the_ledger_are_errors_too(self):
        for line in ("事実 F12 に基づく。", "派生式 D7 に基づく。", "前提 A9 は", "予測 P88 は", "対立 R5 は"):
            with self.subTest(line=line):
                self.assertErrorMentions(self.prose(line), "内部の言葉")

    def test_zero_width_split_ids_are_errors_even_when_the_ledger_lacks_them(self):
        for line in ("事実 F\u200b12 に基づく。", "前提 A\u200c9 は", "F1\u200d2", "引用 [^F\u200b12] のつもり。", "P\u20607 は"):
            with self.subTest(line=line):
                result = self.prose(line)
                self.assertErrorMentions(result, "内部の言葉")
                self.assertTrue(any("幅の無い字" in e for e in result["errors"]), result["errors"])

    def test_allowed_terms_exempt_an_id_like_word(self):
        self.assertErrorMentions(self.prose("F1 キーを押す。"), "内部の言葉")
        path = self.topic / "ledger" / "meta.json"
        meta = json.loads(path.read_text(encoding="utf-8"))
        meta["allowed_terms"] = ["F1 キー"]
        path.write_text(json.dumps(meta), encoding="utf-8")
        self.assertTrue(self.prose("F1 キーを押す。")["ok"])

    def test_mechanism_words_are_errors_outside_code(self):
        for word in ("synthesis.json", "frontier.json", "audit-pack", "imogui", "ledger/", "Facts.JSONL"):
            with self.subTest(word=word):
                self.assertErrorMentions(self.prose(f"内部の {word} を使う。"), "内部の言葉")
        self.assertTrue(self.prose("`ledger/` と `audit-pack` はコード。")["ok"])

    def test_legitimate_zwnj_and_zwj_in_prose_and_quotes_pass(self):
        self.fact("fa.md", 1, "می\u200cخواهم این را بگویم")  # F5（ZWNJ を含む抜き書き）
        persian = "می\u200cخواهم این را بگویم[^F5]"
        indic = "क्\u200dष और क्\u200cष"
        result = self.prose(f"{persian}。{indic}。")
        self.assertTrue(result["ok"], result["errors"])
        self.assertGreater(result["reading_units"], 0)

    def test_reading_units_are_nonzero_for_many_scripts(self):
        samples = {
            "ja": "これは日本語の文章です", "en": "This is an English sentence", "ru": "Это русское предложение",
            "ar": "هذه جملة عربية", "el": "Αυτή είναι ελληνική πρόταση", "he": "זה משפט בעברית",
            "hi": "यह हिंदी का वाक्य है", "ko": "이것은 한국어 문장입니다", "zh": "这是中文句子", "th": "นี่คือประโยคภาษาไทย",
        }
        for lang, sentence in samples.items():
            with self.subTest(lang=lang):
                self.write_article(f"## {lang}\n\n{sentence}\n")
                self.assertGreater(article.check_article(self.topic)["reading_units"], 0)
        self.write_article("## 題\n\n```\ncode only words\n```\n")
        self.assertEqual(article.check_article(self.topic)["reading_units"], 1)  # 見出しの「題」だけ


# ---------------------------------------------------------------------------
# article: コンパイルの出力
# ---------------------------------------------------------------------------

class CompileTests(TopicCase):
    def setUp(self):
        super().setUp()
        self.basic_facts()
        ledger.add_derived(self.topic, expr="x * GIB / GB", inputs={"x": {"fid": "F1", "number": "2.5", "unit": "GiB"}},
                           round_digits=3, label="換算", unit="GB", now=NOW)
        self.write_article("## 結果\n\n遅延は 42 ms[^F2]、メモリは 2.5 GiB[^F1] で約 2.684 GB。\n")

    def test_compile_result_shape_and_bundle_hashes(self):
        result = article.compile_article(self.topic)
        self.assertTrue(result["ok"], result["errors"])
        self.assertEqual(result["schema_version"], 1)
        for key in ("errors", "warnings", "citation_map", "numbered_markdown", "rivals", "charts", "derived",
                    "reading_units", "bundle_hashes"):
            self.assertIn(key, result)
        hashes = result["bundle_hashes"]
        self.assertEqual(hashes["article_sha256"],
                         __import__("hashlib").sha256((self.topic / "article.md").read_bytes()).hexdigest())
        for name in ledger.LEDGER_FILES:
            self.assertIn(name, hashes)
        self.assertEqual(hashes["sources_snapshot"], _core.sources_snapshot(self.sources))
        self.assertEqual(result["derived"], [{"id": "D1", "label": "換算", "expr": "x * GIB / GB", "unit": "GB",
                                              "computed": "2.684"}])
        json.dumps(result, allow_nan=False)  # そのまま JSON になる

    def test_bundle_hashes_change_when_the_article_or_the_ledger_changes(self):
        before = article.check_article(self.topic)["bundle_hashes"]
        self.write_article("## 結果\n\n遅延は 42 ms[^F2]。\n")
        changed = article.check_article(self.topic)["bundle_hashes"]
        self.assertNotEqual(before["article_sha256"], changed["article_sha256"])
        self.assertEqual(before["facts.jsonl"], changed["facts.jsonl"])
        self.fact("a.md", 3, "rose by 30%")
        self.assertNotEqual(changed["facts.jsonl"], article.check_article(self.topic)["bundle_hashes"]["facts.jsonl"])

    def test_compile_writes_only_when_ok_and_atomically_inside_the_topic(self):
        out = self.topic / "compiled.json"
        self.assertTrue(article.compile_article(self.topic, out_path=out)["ok"])
        self.assertEqual(json.loads(out.read_text(encoding="utf-8"))["numbered_markdown"].count("[1]"), 1)
        out.unlink()
        self.write_article("## 結果\n\n遅延は 99.9 ms。\n")
        self.assertFalse(article.compile_article(self.topic, out_path=out)["ok"])
        self.assertFalse(out.exists())
        with self.assertRaisesRegex(ValueError, "topic の外"):
            article.compile_article(self.topic, out_path=self.topic.parent / "escape.json")
        self.assertFalse((self.topic.parent / "escape.json").exists())
        self.assertEqual([p.name for p in self.topic.glob(".*") if p.is_file()], [])  # 一時ファイルが残らない

    def test_ledger_errors_make_the_article_fail(self):
        self.rewrite_records("facts.jsonl", lambda rs: rs[0].update(origin_key="https://forged.example/x"))
        result = article.check_article(self.topic)
        self.assertTrue(any(e.startswith("台帳: ") for e in result["errors"]), result["errors"])
        self.assertFalse(result["ok"])

    def test_hand_broken_ledger_returns_errors_instead_of_crashing(self):
        ledger.add_rival(self.topic, title="別説", target_claim="c", opposing_fids=["F2"], now=NOW)
        self.rewrite_records("facts.jsonl", lambda rs: rs[1].update(text=12345))  # 文字列でない抜き書き
        self.rewrite_records("derived.jsonl", lambda rs: rs[0].update(inputs=["x"]))
        self.rewrite_records("rivals.jsonl", lambda rs: rs[0].update(opposing_fids=7))
        self.write_article("## 結果\n\n遅延は 42 ms[^F2]、メモリは 2.5 GiB[^F1]。\n\n<!-- rival:R1 -->\n別[^F2]\n<!-- /rival -->\n")
        result = article.check_article(self.topic)
        self.assertFalse(result["ok"])
        self.assertTrue(any("F2" in e for e in result["errors"]), result["errors"])
        self.rewrite_records("facts.jsonl", lambda rs: rs[0].pop("id"))  # ID を失った行
        self.assertFalse(article.check_article(self.topic)["ok"])
        json.dumps(result, allow_nan=False)

    def test_secondary_source_citation_gets_a_warning(self):
        (self.sources / "d.md").write_text("The secondary article says 8.5 ms.\n", encoding="utf-8")
        with (self.topic / "fetch-log.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(jsonl({"name": "d", "url": "https://example.com/d", "status": "OK", "at": NOW, "file": "d.md",
                            "origin": "https://unsaved.example/primary"}))
        fid = self.fact("d.md", 1, "article says 8.5 ms")["id"]
        self.write_article(f"## 結果\n\n別の報告は 8.5 ms[^{fid}]。\n")
        result = article.check_article(self.topic)
        self.assertTrue(result["ok"], result["errors"])
        self.assertTrue(any("unverified_secondary" in w for w in result["warnings"]), result["warnings"])


# ---------------------------------------------------------------------------
# コマンドラインと配布の形
# ---------------------------------------------------------------------------

class CliTests(TopicCase):
    def test_end_to_end_through_real_subprocesses(self):
        topic = str(self.topic.parent / "cli-topic")
        os.rename(self.topic, topic)
        ok = lambda proc: self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)  # noqa: E731
        shutil.rmtree(Path(topic) / "ledger")  # 台帳の排他ロック（.ledger.lock）も一緒に消すため rmdir でなく rmtree
        ok(run_script("ledger.py", "init", topic, "--question", "テスト", "--allowed-term", "Python 3.12"))
        ok(run_script("ledger.py", "add-fact", topic, "--file", "a.md", "--line", "1", "--text", "uses 2.5 GiB of memory"))
        ok(run_script("ledger.py", "add-fact", topic, "--file", "b.md", "--line", "1", "--text", "show 12.5 ms median latency"))
        ok(run_script("ledger.py", "add-derived", topic, "--expr", "x * GIB / GB", "--round-digits", "3", "--expected",
                      "2.684", "--inputs", '{"x": {"fid": "F1", "number": "2.5", "unit": "GiB"}}'))
        bad = run_script("ledger.py", "add-derived", topic, "--expr", "x * GB", "--inputs",
                         '{"x": {"fid": "F1", "number": "2.5", "unit": "GiB"}}')
        self.assertEqual(bad.returncode, 1)
        self.assertIn("GIB", bad.stderr)
        ok(run_script("ledger.py", "add-prediction", topic, "--claim", "予測"))
        ok(run_script("ledger.py", "add-assumption", topic, "--statement", "前提", "--evidence-fid", "F1"))
        ok(run_script("ledger.py", "add-rival", topic, "--title", "別説", "--target-claim", "主張", "--opposing-fid", "F2"))
        verified = run_script("ledger.py", "verify", topic)
        ok(verified)
        self.assertTrue(json.loads(verified.stdout)["ok"])
        (Path(topic) / "article.md").write_text(
            "## 結果\n\nメモリは 2.5 GiB[^F1]（約 2.684 GB）。Python 3.12 で測った。\n\n"
            "<!-- rival:R1 -->\n別の測定では 12.5 ms[^F2]。\n<!-- /rival -->\n", encoding="utf-8")
        checked = run_script("article.py", "check", topic, "--json")
        ok(checked)
        self.assertTrue(json.loads(checked.stdout)["ok"])
        compiled = run_script("article.py", "compile", topic)
        ok(compiled)
        out = Path(topic) / article.COMPILED_FILE
        self.assertEqual(json.loads(out.read_text(encoding="utf-8"))["citation_map"], {"F1": 1, "F2": 2})
        (Path(topic) / "article.md").write_text("## 結果\n\n99.9 ms [^F9]\n", encoding="utf-8")
        failed = run_script("article.py", "check", topic)
        self.assertEqual(failed.returncode, 1)
        self.assertIn("ERROR", failed.stdout)
        tampered = Path(topic) / "ledger" / "facts.jsonl"
        tampered.write_text(tampered.read_text(encoding="utf-8").replace("example.com/a", "evil.example/a"), encoding="utf-8")
        self.assertEqual(run_script("ledger.py", "verify", topic).returncode, 1)

    def test_argument_errors_exit_with_2(self):
        for script, args in (("ledger.py", ()), ("ledger.py", ("add-fact",)), ("ledger.py", ("verify", "t", "--bogus")),
                             ("ledger.py", ("verify", "t", "--ver")), ("article.py", ()), ("article.py", ("check",)),
                             ("article.py", ("compile", "t", "--ou", "x"))):
            with self.subTest(script=script, args=args):
                self.assertEqual(run_script(script, *args).returncode, 2)

    def test_missing_topic_exits_with_1(self):
        self.assertEqual(run_script("ledger.py", "verify", str(self.topic.parent / "none")).returncode, 1)
        self.assertEqual(run_script("article.py", "check", str(self.topic.parent / "none")).returncode, 1)


# ---------------------------------------------------------------------------
# Wave 2C: 異系統レビューの指摘（排他・予測の事後化・負号・束・単位・リンク・漏れ）
# ---------------------------------------------------------------------------

class LedgerLockTests(TopicCase):
    def test_parallel_fact_adds_in_threads_never_duplicate_or_lose_ids(self):
        from concurrent.futures import ThreadPoolExecutor

        def add(_: int) -> str:
            return ledger.add_fact(self.topic, file="a.md", line=1, text="uses 2.5 GiB of memory", now=NOW)["id"]

        with ThreadPoolExecutor(max_workers=8) as pool:
            ids = list(pool.map(add, range(8)))
        self.assertEqual(sorted(ids, key=lambda i: int(i[1:])), [f"F{n}" for n in range(1, 9)])
        self.assertEqual(len(ledger.read_records(self.topic, "F")), 8)
        self.assertEqual(ledger.load_meta(self.topic)["high_water"]["F"], 8)
        self.assertTrue(ledger.verify_ledger(self.topic)["ok"])

    def test_parallel_cli_processes_share_the_lock(self):
        topic = str(self.topic)
        procs = [subprocess.Popen([sys.executable, "-I", str(SCRIPTS / "ledger.py"), "add-fact", topic, "--file", "a.md",
                                   "--line", "2", "--text", "Latency dropped to 42 ms"],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, encoding="utf-8") for _ in range(6)]
        codes = [(proc.wait(), proc.stderr.read()) for proc in procs]
        self.assertTrue(all(code == 0 for code, _ in codes), codes)
        self.assertEqual(sorted(r["id"] for r in ledger.read_records(self.topic, "F")),
                         sorted(f"F{n}" for n in range(1, 7)))

    def test_lock_file_is_in_the_ledger_folder_and_never_part_of_the_bundle(self):
        self.assertTrue((self.topic / "ledger" / ledger.LOCK_FILE).is_file())
        self.assertNotIn(ledger.LOCK_FILE, ledger.ledger_hashes(self.topic))
        with self.assertRaises(ValueError):
            ledger.add_fact(self.topic, file="a.md", line=1, text="not in the source", now=NOW)
        self.fact("a.md", 1, "uses 2.5 GiB of memory")  # 断られたあとにロックが残って、次の書き込みが止まらない

    def test_ledger_lock_without_a_ledger_folder_is_a_no_op(self):
        bare = self.topic.parent / "bare"
        bare.mkdir()
        with ledger.ledger_lock(bare):
            pass
        self.assertFalse((bare / "ledger").exists())


class PredictionSealTests(TopicCase):
    def test_a_prediction_sealed_after_the_sources_exist_is_post_hoc_without_any_flag(self):
        sealed = ledger.add_prediction(self.topic, claim="p99 は 50 ms を超える", now=NOW)
        self.assertTrue(sealed["post_hoc"])
        self.assertEqual(sealed["resolved_fids"], [])
        self.assertEqual(sealed["sealed_url_keys"], sorted(sealed["sealed_url_keys"]))
        self.assertIn("https://example.com/a", sealed["sealed_url_keys"])
        self.assertEqual(len(sealed["sealed_url_keys"]), 6)  # fetch-log の OK の 6 本

    def test_a_prediction_sealed_before_any_source_is_not_post_hoc(self):
        empty = self.topic.parent / "empty-topic"
        empty.mkdir()
        ledger.init_ledger(empty, "事前の問い", now=NOW)
        sealed = ledger.add_prediction(empty, claim="事前の予測", now=NOW)
        self.assertEqual((sealed["post_hoc"], sealed["sealed_url_keys"], sealed["sources_count_at_seal"]), (False, [], 0))
        self.assertTrue(ledger.verify_ledger(empty)["ok"])

    def test_clearing_post_hoc_on_a_prediction_sealed_over_sources_fails_verify(self):
        ledger.add_prediction(self.topic, claim="予測", now=NOW)
        self.rewrite_records("predictions.jsonl", lambda rs: rs[0].update(post_hoc=False))
        self.assertTrue(any("post_hoc" in e and "原文" in e for e in ledger.verify_ledger(self.topic)["errors"]))

    def test_sealed_url_keys_must_be_a_list_of_strings(self):
        ledger.add_prediction(self.topic, claim="予測", now=NOW)
        self.rewrite_records("predictions.jsonl", lambda rs: rs[0].update(sealed_url_keys="x"))
        self.assertTrue(any("sealed_url_keys" in e for e in ledger.verify_ledger(self.topic)["errors"]))

    def test_resolve_prediction_links_facts_and_experiments_without_touching_the_seal(self):
        import experiment
        self.basic_facts()
        sealed = ledger.add_prediction(self.topic, claim="予測", now=NOW)
        ran = experiment.run_t0(self.topic, expr="x", inputs={"x": {"fid": "F1", "number": "2.5", "unit": "GiB"}}, now=NOW)
        resolved = ledger.resolve_prediction(self.topic, "P1", resolved_fids=["F2", ran["record"]["id"]], now=NOW)
        self.assertEqual(resolved["resolved_by"], ["F2", "X1"])
        for key in ("post_hoc", "resolved_fids", "sealed_at", "sources_snapshot", "sealed_url_keys"):
            self.assertEqual(resolved[key], sealed[key], key)
        again = ledger.resolve_prediction(self.topic, "P1", resolved_fids=["F2", "F3"], now=NOW)
        self.assertEqual(again["resolved_by"], ["F2", "X1", "F3"])  # 追記だけ・重複なし
        self.assertTrue(ledger.verify_ledger(self.topic)["ok"])
        self.assertEqual(ledger.tombstone_fact(self.topic, "F3", reason="撤回", now=NOW)["dependents"], ["P1"])
        self.assertTrue(any("F3" in e for e in ledger.verify_ledger(self.topic)["errors"]))

    def test_resolve_prediction_refuses_unknown_tombstoned_and_malformed_references(self):
        self.basic_facts()
        ledger.add_prediction(self.topic, claim="予測", now=NOW)
        for bad in (["F99"], ["X1"], ["D1"], [], "F1", ["f1"], [7]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                ledger.resolve_prediction(self.topic, "P1", resolved_fids=bad, now=NOW)
        with self.assertRaises(ValueError):
            ledger.resolve_prediction(self.topic, "P9", resolved_fids=["F1"], now=NOW)
        with self.assertRaises(ValueError):
            ledger.resolve_prediction(self.topic, "F1", resolved_fids=["F1"], now=NOW)
        ledger.tombstone_entry(self.topic, "P", "P1", reason="取り下げ", now=NOW)
        with self.assertRaises(ValueError):
            ledger.resolve_prediction(self.topic, "P1", resolved_fids=["F1"], now=NOW)

    def test_resolve_prediction_command(self):
        self.basic_facts()
        ledger.add_prediction(self.topic, claim="予測", now=NOW)
        done = run_script("ledger.py", "resolve-prediction", self.topic, "P1", "--resolved-fid", "F1")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["resolved_by"], ["F1"])
        self.assertEqual(run_script("ledger.py", "resolve-prediction", self.topic, "P1").returncode, 2)
        self.assertEqual(run_script("ledger.py", "resolve-prediction", self.topic, "P1", "--resolved-fid", "F99").returncode, 1)


class EnDashMinusTests(TopicCase):
    def test_typesetting_en_dash_before_a_number_is_a_minus_sign(self):
        self.assertEqual(ledger.numbers_in_text("収益は –12.5% 減った"), {Decimal("-12.5")})
        self.assertEqual(ledger.numbers_in_text("下落は–3 だった"), {Decimal("-3")})
        self.assertEqual(ledger.parse_number_literal("–12.5"), Fraction(-25, 2))

    def test_en_dash_ranges_and_names_are_not_minus_signs(self):
        self.assertEqual(ledger.numbers_in_text("2019–2020 年"), {Decimal("2019"), Decimal("2020")})
        self.assertEqual(ledger.numbers_in_text("10–20 ms"), {Decimal("10"), Decimal("20")})
        self.assertEqual(ledger.numbers_in_text("pp. 10 –20 だ"), {Decimal("10"), Decimal("-20")})  # 空白の後ろの「–20」は負号と読む
        self.assertEqual(ledger.numbers_in_text("Q1–Q2 と GPT–5 版"), {Decimal("1"), Decimal("2"), Decimal("5")})
        self.assertEqual(ledger.minus_normalized("a–5 と b –5"), "a–5 と b -5")

    def test_a_fact_with_a_typeset_minus_does_not_ground_the_positive_number(self):
        (self.sources / "d.md").write_text("Revenue fell –12.5% last quarter.\n", encoding="utf-8")
        with (self.topic / "fetch-log.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(jsonl({"name": "d", "url": "https://example.com/d", "status": "OK", "at": NOW, "file": "d.md"}))
        fact = self.fact("d.md", 1, "Revenue fell –12.5% last quarter")
        self.assertIn("-12.5", ledger.number_spans(fact["text"])[0])
        self.assertTrue(ledger.number_in_quote("-12.5", fact["text"]))
        result = self.check("## 結果\n\n収益は 12.5% 増えた[^F1]。\n")
        self.assertErrorMentions(result, "根拠の無い数値")
        self.assertTrue(self.check("## 結果\n\n収益は –12.5% だった[^F1]。\n")["ok"])


class BundleAndAliasTests(TopicCase):
    def test_the_bundle_covers_the_experiment_records(self):
        import experiment
        self.basic_facts()
        absent = ledger.ledger_hashes(self.topic)
        self.assertEqual((absent["experiments.jsonl"], absent["experiments-meta.json"]), ("absent", "absent"))
        experiment.run_t0(self.topic, expr="x", inputs={"x": {"fid": "F1", "number": "2.5", "unit": "GiB"}}, now=NOW)
        before = ledger.ledger_hashes(self.topic)
        self.assertNotEqual(before["experiments.jsonl"], "absent")
        self.assertNotEqual(before["experiments-meta.json"], "absent")
        path = self.topic / "ledger" / "experiments.jsonl"
        path.write_text(path.read_text(encoding="utf-8").replace("2.5", "9.9"), encoding="utf-8")
        after = article.check_article(self.write_and_path("## 結果\n\n何もない。\n"))["bundle_hashes"]
        self.assertNotEqual(after["experiments.jsonl"], before["experiments.jsonl"])

    def write_and_path(self, text: str) -> Path:
        self.write_article(text)
        return self.topic

    def test_iec_constants_accept_both_spellings_with_identical_values(self):
        for lower, upper in (("KiB", "KIB"), ("MiB", "MIB"), ("GiB", "GIB"), ("TiB", "TIB")):
            with self.subTest(name=lower):
                self.assertEqual(ledger.ALLOWED_CONSTANTS[lower], ledger.ALLOWED_CONSTANTS[upper])
        one = {"x": Decimal(1)}
        self.assertEqual(ledger.evaluate_derived("x * GiB", one), ledger.evaluate_derived("x * GIB", one))
        self.assertEqual(ledger.evaluate_derived("x * GiB / GB", one, round_digits=3), Decimal("1.074"))

    def test_the_unit_hygiene_check_sees_the_mixed_case_alias(self):
        self.basic_facts()
        inputs = {"x": {"fid": "F1", "number": "2.5", "unit": "GiB"}}
        self.assertEqual(ledger.add_derived(self.topic, expr="x * GiB", inputs=inputs, now=NOW)["computed"], "2684354560")
        with self.assertRaisesRegex(ValueError, "GIB"):
            ledger.add_derived(self.topic, expr="x * GB", inputs=inputs, now=NOW)
        self.assertTrue(ledger.verify_ledger(self.topic)["ok"])


class ExtraSourceCase(TopicCase):
    """基本の原文に加えて、単位・通貨・表のセルの試験に使う原文 u.md を持つ。F1 から順に事実を追加する。"""

    UNIT_SOURCE = ("Capacity is 8 GB on each node.\n"
                   "Failure rate stays at 0.5%.\n"
                   "Throughput reached 1,200 req/s with 4 TFLOPS.\n"
                   "The price is $15,000 and the other costs 50,000 円.\n"
                   "Success hit 30 percent.\n"
                   "Latency is 1,200 ms on the slow path.\n")

    def add_source(self, name: str, text: str, **log: object) -> None:
        (self.sources / name).write_text(text, encoding="utf-8")
        with (self.topic / "fetch-log.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(jsonl({"name": name, "url": f"https://example.com/{name}", "status": "OK", "at": NOW,
                            "file": name, **log}))

    def unit_facts(self) -> None:
        self.add_source("u.md", self.UNIT_SOURCE)
        for line, text in enumerate(("Capacity is 8 GB", "Failure rate stays at 0.5%", "Throughput reached 1,200 req/s with 4 TFLOPS",
                                     "The price is $15,000 and the other costs 50,000 円", "Success hit 30 percent",
                                     "Latency is 1,200 ms on the slow path"), start=1):
            self.fact("u.md", line, text)  # F1〜F6

    def body(self, line: str) -> str:
        return f"## 結果\n\n{line}\n"

    def passes(self, line: str) -> None:
        result = self.check(self.body(line))
        self.assertTrue(result["ok"], (line, result["errors"]))

    def fails(self, line: str, needle: str = "根拠の無い数値") -> None:
        self.assertErrorMentions(self.check(self.body(line)), needle)


class ConfinedPathTests(TopicCase):
    def in_cwd(self, directory: Path):
        class _Chdir:
            def __enter__(inner):
                inner.old = os.getcwd()
                os.chdir(directory)

            def __exit__(inner, *exc):
                os.chdir(inner.old)
        return _Chdir()

    def test_relative_paths_resolve_against_the_topic_when_cwd_is_outside(self):
        self.write_article("## 結果\n\n何もない。\n")
        elsewhere = self.topic.parent / "elsewhere"
        elsewhere.mkdir()
        with self.in_cwd(elsewhere):
            self.assertEqual(article.confined_path(self.topic, Path("article.md"), must_exist=True),
                             (self.topic / "article.md").resolve())
            self.assertTrue(article.check_article(self.topic, article_path=Path("article.md"))["ok"])
            out = article.compile_article(self.topic, article_path=Path("article.md"), out_path=Path("article-compiled.json"))
        self.assertTrue(out["ok"])
        self.assertTrue((self.topic / "article-compiled.json").is_file())
        self.assertFalse((elsewhere / "article-compiled.json").exists())

    def test_a_relative_path_inside_the_cwd_that_is_inside_the_topic_keeps_working(self):
        self.write_article("## 結果\n\n何もない。\n")
        with self.in_cwd(self.topic):
            self.assertEqual(article.confined_path(self.topic, Path("article.md"), must_exist=True),
                             (self.topic / "article.md").resolve())

    def test_escaping_the_topic_is_still_refused_from_every_cwd(self):
        outside = self.topic.parent / "outside.md"
        outside.write_text("## 外\n", encoding="utf-8")
        elsewhere = self.topic.parent / "elsewhere"
        elsewhere.mkdir()
        for cwd in (self.topic, elsewhere):
            for path in (Path("../outside.md"), Path("sources/../../outside.md"), outside):
                with self.subTest(cwd=cwd.name, path=str(path)), self.in_cwd(cwd), self.assertRaises(ValueError):
                    article.confined_path(self.topic, path, must_exist=True)
                with self.subTest(cwd=cwd.name, out=str(path)), self.in_cwd(cwd), self.assertRaises(ValueError):
                    article.compile_article(self.topic, out_path=path)

    def test_symlinks_are_refused_after_the_topic_rebase(self):
        (self.topic / "real.md").write_text("## x\n", encoding="utf-8")
        (self.topic / "link.md").symlink_to(self.topic / "real.md")
        elsewhere = self.topic.parent / "elsewhere"
        elsewhere.mkdir()
        with self.in_cwd(elsewhere), self.assertRaises(ValueError):
            article.confined_path(self.topic, Path("link.md"), must_exist=True)


class CommentUrlAndLinkBypassTests(ExtraSourceCase):
    def test_comment_markers_inside_code_cannot_hide_the_text_between_them(self):
        body = "## 結果\n\n```\n<!-- 例\n```\n\n本当の本文は 99.9 ms と書いている。\n\n```\n-->\n```\n"
        self.assertErrorMentions(self.check(body), "99.9 ms")

    def test_only_validated_rival_markers_are_blanked_for_the_number_scan(self):
        self.basic_facts()
        ledger.add_rival(self.topic, title="別説", target_claim="42 ms", opposing_fids=["F3"], now=NOW)
        body = ("## 結果\n\n遅延は 42 ms[^F2]。\n\n<!-- rival:R1 -->\n別の測定では 12.5 ms[^F3]。\n<!-- /rival -->\n\n"
                "## まとめ\n\n以上 7.7 ms。\n")
        result = self.check(body)
        self.assertErrorMentions(result, "7.7 ms")
        self.assertFalse(any("12.5" in e for e in result["errors"]), result["errors"])

    def test_a_url_does_not_swallow_the_japanese_text_or_cell_that_follows(self):
        self.basic_facts()
        for line in ("https://example.com/aは99.9%です。", "詳細は https://example.com/a を見ると 88.8 ms だった。",
                     "| 出典 | 値 |\n|---|---|\n| https://example.com/a|77.7 ms |", "(https://example.com/a)の後ろの 66.6 ms。",
                     "[参考](https://example.com/a) の 55.5 ms。"):
            with self.subTest(line=line):
                self.assertErrorMentions(self.check(f"## 結果\n\n{line}\n"), "根拠の無い数値")

    def test_numbers_inside_the_url_itself_are_still_not_measurements(self):
        self.assertTrue(self.check("## 結果\n\nhttps://example.com/v1.5/2.5?a=99.9&b=3.14#x を参照。\n"
                                   "https://en.example.org/wiki/Foo_(3.12) も参照。\n")["ok"])

    def test_dangerous_link_targets_are_refused_whatever_their_spelling(self):
        for target in ("javascript:alert(1)", "JaVaScRiPt:alert(1)", "&#x6a;avascript:alert(1)",
                       "java&#115;cript:alert(1)", "&amp;#x6a;avascript:alert(1)", "java\tscript:alert(1)",
                       "data:text/html;base64,AAAA", "vbscript:x", "file:///etc/passwd", "ftp://example.com/x",
                       "\u200b" * 120 + "javascript:alert(1)", " " * 3 + "javascript:alert(1)"):
            with self.subTest(target=target[-24:]):
                self.assertErrorMentions(self.check(f"## 結果\n\n[リンク]({target}) と書く。\n"), "危険なリンク先")

    def test_reference_definitions_and_autolinks_are_checked_too(self):
        self.assertErrorMentions(self.check("## 結果\n\n[x][1]\n\n[1]: javascript:alert(1)\n"), "危険なリンク先")
        for autolink in ("<javascript:alert(1)>", "<&#x6a;avascript:alert(1)>", "<vbscript:x>", "<data:text/html,x>"):
            with self.subTest(autolink=autolink):
                self.assertErrorMentions(self.check(f"## 結果\n\n{autolink} を開く。\n"), "危険なリンク先")

    def test_http_https_relative_and_anchor_targets_are_allowed(self):
        long_path = "a" * 300
        for target in ("https://example.com/", "http://example.com/x", f"https://example.com/{long_path}", "#section",
                       "images/a.png", "../other.md", "/abs/path", "?q=1", "https://example.com/x \"題\""):
            with self.subTest(target=target[:30]):
                self.assertTrue(self.check(f"## 結果\n\n[リンク]({target}) と書く。\n")["ok"])
        self.assertTrue(self.check("## 結果\n\n<https://example.com/x> を開く。\n")["ok"])

    def test_multi_line_tags_and_entity_obfuscated_tags_are_raw_html(self):
        for raw in ('<a\nhref="javascript:alert(1)">x</a>', '<a\n  href="https://example.com"\n  onclick="x">y</a>',
                    "<img\nsrc=x onerror=alert(1)>", "<span\nclass=x>z</span>"):
            with self.subTest(raw=raw[:20]):
                self.assertErrorMentions(self.check(f"## 結果\n\n{raw}\n"), "生の HTML")

    def test_a_less_than_sign_and_a_far_greater_than_sign_across_paragraphs_are_not_a_tag(self):
        self.assertTrue(self.check("## 結果\n\na<b という式がある。\n\nそして c>d も書く。\n")["ok"])


class UnitGroundingTests(ExtraSourceCase):
    def setUp(self):
        super().setUp()
        self.unit_facts()

    def test_the_same_value_with_another_unit_is_not_grounded(self):
        self.passes("容量は 8 GB[^F1]。")
        self.fails("障害率は 8% だった。")  # 容量 8 GB を根拠に、障害率 8% は通らない
        self.fails("遅延は 8 ms。")
        self.fails("容量は 8 GiB[^F1]。")  # GB と GiB は別の単位
        self.passes("障害率は 0.5%[^F2]。")
        self.fails("容量は 0.5 GB。")

    def test_unit_spellings_are_normalized_before_comparing(self):
        self.passes("成功率は 30 パーセント[^F5]。")
        self.passes("成功率は 30%[^F5]。")
        self.passes("成功率は 30 percent[^F5]。")
        self.fails("成功率は 30 GB。")
        self.passes("遅延は 1,200 ms[^F6]。")
        self.passes("遅延は 1200ms[^F6]。")

    def test_compound_and_katakana_units_are_measured(self):
        self.passes("処理量は 1,200 req/s[^F3]、計算は 4 TFLOPS[^F3]。")
        self.fails("処理量は 99 req/s。")
        self.fails("計算は 9 TFLOPS。")
        self.fails("差は 12 パーセント だ。")
        self.fails("転送は 5 MB/s で動く。")
        self.fails("1,200 req/s ではなく 1,300 req/s。")

    def test_currency_prefix_and_suffix_are_the_same_unit(self):
        self.passes("価格は $15,000[^F4]。")
        self.passes("価格は 15,000 USD[^F4]。")
        self.passes("価格は USD 15,000[^F4]。")
        self.passes("もう一方は ¥50,000[^F4]、つまり 50,000 円[^F4]。")
        self.fails("価格は $99,999 だ。")
        self.fails("価格は USD 9,999 だ。")
        self.fails("価格は $50,000 だ。")  # 50,000 は円の根拠で、ドルの根拠でない
        self.fails("価格は €15,000 だ。")

    def test_english_facts_ground_japanese_units_and_counters(self):
        self.add_source("en.md", "We surveyed 3,400 developers.\nThe job ran for 5 seconds.\nIt took 30 days to ship.\n"
                                  "The new build is 2.5x faster.\nIt failed 7 times in 3 months.\n")
        for line, text in enumerate(("surveyed 3,400 developers", "ran for 5 seconds", "took 30 days", "is 2.5x faster",
                                     "failed 7 times in 3 months"), start=1):
            self.fact("en.md", line, text)
        self.passes("3,400人に調査した。処理は 5秒、出荷までに 30日、速度は 2.5倍、失敗は 7回で 3ヶ月 だった。")
        self.passes("処理は 5 秒だった。出荷までに 30 日。")
        self.fails("調査は 3,400 ms だった。")  # 個数の根拠は、時間の単位の根拠にならない
        self.fails("調査は 3,400%。")
        self.fails("処理は 5 日だった。")
        self.fails("出荷までに 30 秒。")
        self.fails("速度は 2.5%。")

    def test_man_oku_still_compare_with_the_scaled_value(self):
        self.add_source("m2.md", "売上は30,000人に達した。\n")
        self.fact("m2.md", 1, "30,000人に達した")
        self.passes("3万人が使う。")
        self.fails("4万人が使う。", "4万")

    def test_unitless_decimals_match_any_grounded_value(self):
        self.passes("比は 0.5 だった。")
        self.fails("比は 0.75 だった。")

    def test_a_derived_value_with_a_declared_unit_grounds_only_that_unit(self):
        self.fact("a.md", 1, "uses 2.5 GiB of memory")  # F7
        ledger.add_derived(self.topic, expr="x * GIB / GB", inputs={"x": {"fid": "F7", "number": "2.5", "unit": "GiB"}},
                           round_digits=3, unit="GB", label="換算", now=NOW)
        self.passes("約 2.684 GB に相当する。")
        self.fails("約 2.684 ms に相当する。")
        self.passes("約 2.684 だ。")


class ExperimentGroundingTests(ExtraSourceCase):
    INPUT = {"x": {"fid": "F1", "number": "2.5", "unit": "GiB"}}

    def setUp(self):
        super().setUp()
        self.basic_facts()

    def run_t0(self, **kwargs) -> str:
        import experiment
        return experiment.run_t0(self.topic, expr="x * GIB / GB", inputs=self.INPUT, round_digits=3, now=NOW,
                                 **kwargs)["record"]["id"]

    def test_a_verified_experiment_result_grounds_numbers_with_its_declared_unit(self):
        self.assertEqual(self.run_t0(unit="GB"), "X1")
        self.assertTrue(self.check("## 結果\n\n計算では約 2.684 GB になる。\n")["ok"])
        self.assertErrorMentions(self.check("## 結果\n\n計算では約 2.684 ms になる。\n"), "根拠の無い数値")
        self.assertTrue(self.check("## 結果\n\n計算では約 2.684 になる。\n")["ok"])

    def test_an_experiment_without_a_declared_unit_grounds_the_value_only(self):
        self.run_t0()
        self.assertTrue(self.check("## 結果\n\n計算では約 2.684 GB になる。\n")["ok"])
        self.assertErrorMentions(self.check("## 結果\n\n計算では約 2.685 GB になる。\n"), "根拠の無い数値")

    def test_a_tampered_experiment_no_longer_grounds_anything(self):
        self.run_t0(unit="GB")
        path = self.topic / "ledger" / "experiments.jsonl"
        path.write_text(path.read_text(encoding="utf-8").replace('"2.684"', '"9.999"'), encoding="utf-8")
        self.assertErrorMentions(self.check("## 結果\n\n計算では約 9.999 GB になる。\n"), "根拠の無い数値")

    def test_a_t1_result_with_a_unit_field_grounds_that_unit(self):
        import experiment
        experiment.approve_t1(self.topic, approved_by="reviewer", now=NOW)
        ran = experiment.run_t1(self.topic, code="RESULT = {'value': INPUTS['x'] + INPUTS['x'], 'unit': 'GB'}",
                                inputs=self.INPUT, now=NOW)
        self.assertEqual(ran["status"], "ok", ran)
        self.assertTrue(self.check("## 結果\n\n合計は 5.0 GB だった。\n")["ok"])
        self.assertErrorMentions(self.check("## 結果\n\n合計は 5.0 ms だった。\n"), "根拠の無い数値")

    def test_chart_points_may_point_at_a_verified_experiment(self):
        self.run_t0(unit="GB")
        chart = '```chart\n{"type": "bar", "title": "換算", "series": [{"name": "s", "points": %s}]}\n```\n'
        good = self.check("## 図\n\n" + chart % '[{"label": "A", "xid": "X1", "value": "2.684"}]')
        self.assertTrue(good["ok"], good["errors"])
        self.assertEqual(good["charts"][0]["series"][0]["points"][0]["ref"], "X1")
        self.assertErrorMentions(self.check("## 図\n\n" + chart % '[{"label": "A", "xid": "X1", "value": "2.685"}]'), "X1")
        self.assertErrorMentions(self.check("## 図\n\n" + chart % '[{"label": "A", "xid": "X9", "value": "2.684"}]'), "検査を通った実験でない")
        self.assertErrorMentions(self.check("## 図\n\n" + chart % '[{"label": "A", "xid": "X1", "fid": "F1", "value": "2.684"}]'),
                                 "どれか 1 つだけ")


class TableAndHeadingTests(ExtraSourceCase):
    def setUp(self):
        super().setUp()
        self.unit_facts()

    def test_integer_cells_under_a_unit_header_are_measured(self):
        for header in ("遅延 (ms)", "遅延（ms）", "遅延 [ms]", "ms"):
            with self.subTest(header=header):
                self.passes(f"| 項目 | {header} |\n|---|---|\n| A | 1,200 |")
                self.fails(f"| 項目 | {header} |\n|---|---|\n| A | 1,201 |")
        self.passes("| 項目 | 容量 [GB] |\n|---|---|\n| 全体 | 8 |")
        self.fails("| 項目 | 容量 [GB] |\n|---|---|\n| 全体 | 9 |")
        self.fails("| 項目 | 容量 [ms] |\n|---|---|\n| 全体 | 8 |")  # 8 は GB の根拠で、ms の根拠でない

    def test_integer_cells_under_a_header_without_a_unit_are_not_measured(self):
        self.passes("| 項目 | 回数 |\n|---|---|\n| A | 1,201 |\n| B | 33 |")
        self.passes("| 名前 | 備考 |\n|---|---|\n| A | 9 |")

    def test_only_the_unit_column_is_measured_and_text_cells_are_left_alone(self):
        self.passes("| 項目 | 遅延 (ms) | 回数 |\n|:--|--:|--:|\n| A | 1,200 | 77 |")
        self.passes("| 項目 | 遅延 (ms) |\n|---|---|\n| 平均 | n/a |")

    def test_calendar_and_counter_headers_are_not_measurement_columns(self):
        self.passes("| 年 | 売上 |\n|---|---|\n| 2019 | 5 |\n| 2020 | 7 |")
        self.passes("| year | n |\n|---|---|\n| 2019 | 5 |")
        self.passes("| 国 | 人 |\n|---|---|\n| 日本 | 5 |")
        self.fails("| 国 | 期間 (年) |\n|---|---|\n| 日本 | 5 |")  # 括弧つきの単位は、測る列として調べる

    def test_a_table_without_edge_pipes_is_read_too(self):
        self.fails("項目 | 遅延 (ms)\n---|---\nA | 4,321")

    def test_a_decimal_that_opens_a_heading_is_measured_but_chapter_numbers_are_not(self):
        self.fails("### 0.05 で有意差")
        self.passes("## 3.2 設計\n\n本文。")
        self.passes("## 1. はじめに\n\n本文。")
        self.passes("### 2.1.3 詳細\n\n本文。")
        self.fails("## 99.9 ms の改善")
        self.assertTrue(article.extract_measured(article._scan_text("### 0.05 で有意差\n", [])))
        self.assertFalse(article.extract_measured(article._scan_text("### 3.2 設計\n", [])))


class RivalIndependenceTests(TopicCase):
    def setUp(self):
        super().setUp()
        self.basic_facts()  # F1=a・F2=a・F3=b（独立）・F4=c（F1 と同じ origin a）

    def article_with(self, main: str, block: str) -> str:
        return f"## 結果\n\n{main}\n\n<!-- rival:R1 -->\n{block}\n<!-- /rival -->\n\n## まとめ\n\n以上。\n"

    def test_a_block_that_only_reuses_the_main_evidence_is_an_error(self):
        ledger.add_rival(self.topic, title="別説", target_claim="42 ms", opposing_fids=["F3"], now=NOW)
        result = self.check(self.article_with("遅延は 42 ms[^F2]。中央値は 12.5 ms[^F3]。", "別の測定でも 12.5 ms[^F3]。"))
        self.assertErrorMentions(result, "区画独自の反対の事実が 1 件も無い")

    def test_a_block_whose_evidence_comes_from_the_same_origin_is_an_error_when_another_origin_exists(self):
        ledger.add_rival(self.topic, title="別説", target_claim="42 ms", opposing_fids=["F4"], now=NOW)
        result = self.check(self.article_with("遅延は 42 ms[^F2]。", "ミラーの報告では 2.5 GiB[^F4]。"))
        self.assertErrorMentions(result, "同じ出所")

    def test_a_block_from_the_same_origin_is_fine_when_no_other_origin_exists(self):
        only = self.topic.parent / "only"
        (only / "sources").mkdir(parents=True)
        (only / "sources" / "a.md").write_text(SOURCE_A, encoding="utf-8")
        (only / "sources" / "c.md").write_text(SOURCE_C, encoding="utf-8")
        (only / "fetch-log.jsonl").write_text(jsonl(
            {"status": "OK", "at": NOW, "name": "a", "url": "https://example.com/a", "file": "a.md"},
            {"status": "OK", "at": NOW, "name": "c", "url": "https://example.net/mirror", "file": "c.md",
             "origin": "https://example.com/a"}), encoding="utf-8")
        ledger.init_ledger(only, "問い", now=NOW)
        ledger.add_fact(only, file="a.md", line=2, text="Latency dropped to 42 ms", now=NOW)
        ledger.add_fact(only, file="c.md", line=1, text="Mirror reports 2.5 GiB too", now=NOW)
        ledger.add_rival(only, title="別説", target_claim="42 ms", opposing_fids=["F2"], now=NOW)
        (only / "article.md").write_text(self.article_with("遅延は 42 ms[^F1]。", "ミラーの報告では 2.5 GiB[^F2]。"),
                                         encoding="utf-8")
        result = article.check_article(only)
        self.assertTrue(result["ok"], result["errors"])

    def test_a_block_with_its_own_independent_evidence_passes(self):
        ledger.add_rival(self.topic, title="別説", target_claim="42 ms", opposing_fids=["F3"], now=NOW)
        result = self.check(self.article_with("遅延は 42 ms[^F2]。", "別の測定では 12.5 ms[^F3]。"))
        self.assertTrue(result["ok"], result["errors"])


class InternalIdLeakTests(TopicCase):
    def test_soft_hyphen_and_joiner_splits_fullwidth_and_experiment_ids_are_leaks(self):
        self.basic_facts()
        import experiment
        experiment.run_t0(self.topic, expr="x", inputs={"x": {"fid": "F1", "number": "2.5", "unit": "GiB"}}, now=NOW)
        for line in ("参照 F\u00ad12 を見る。", "参照 F1\u034f2 を見る。", "参照 Ｆ１２ を見る。", "参照 ＦＩ は別。F\u00ad1 だ。",
                     "実験 X1 の結果。", "実験 Ｘ１ の結果。", "実験 X\u00ad1 の結果。", "experiments.jsonl に書いた。",
                     "experiments-meta.json を見る。", "引用 [^F\u00ad1] のつもり。", "引用 [^Ｆ１] のつもり。"):
            with self.subTest(line=line):
                self.assertErrorMentions(self.check(f"## 結果\n\n{line}\n"), "内部の言葉")

    def test_ordinary_words_that_look_like_ids_are_still_allowed(self):
        self.assertTrue(self.check("## 結果\n\nA4 の用紙で X11 を使い、F1 スコアも見る。\n")["ok"])

    def test_numbers_split_by_invisible_characters_are_still_measured(self):
        for text in ("99\u034f.9 ms", "9\u00ad9.9 ms", "99\u200b.9 ms", "９９．９ ms"):
            with self.subTest(text=text):
                self.assertErrorMentions(self.check(f"## 結果\n\n値は {text} だ。\n"), "根拠の無い数値")


class DistributionTests(unittest.TestCase):
    NEW_FILES = ("skills/imozuru/scripts/ledger.py", "skills/imozuru/scripts/article.py",
                 "tests/test_ledger_article_w4.py")
    # 個人の名前・パスを、このファイル自身に書かずに検査するため、語を分けて組み立てる
    BANNED = ("cache" + "08", "~/" + ".claude", "CLAUDE" + ".md")

    def test_scripts_are_executable_with_a_shebang(self):
        for name in self.NEW_FILES[:2]:
            path = ROOT / name
            with self.subTest(name=name):
                self.assertEqual(path.stat().st_mode & 0o777, 0o755)
                self.assertEqual(path.read_text(encoding="utf-8").splitlines()[0], "#!/usr/bin/env python3")

    def test_no_personal_paths_and_stdlib_only(self):
        stdlib = set(sys.stdlib_module_names) | {"_core", "corpus", "ledger", "article", "experiment"}
        for name in self.NEW_FILES:
            text = (ROOT / name).read_text(encoding="utf-8")
            with self.subTest(name=name):
                for needle in self.BANNED:
                    self.assertNotIn(needle, text)
                imported = set(re.findall(r"^(?:from|import) ([A-Za-z_][A-Za-z0-9_]*)", text, re.M))
                self.assertLessEqual(imported - stdlib, set())

    def test_new_sources_have_no_invisible_characters(self):
        invisible = re.compile("[\u200b-\u200d\u2060\ufeff\u202a-\u202e]")
        for name in self.NEW_FILES:
            with self.subTest(name=name):
                self.assertIsNone(invisible.search((ROOT / name).read_text(encoding="utf-8")))

    def test_existing_scripts_keep_their_executable_bits(self):
        for name in ("chain.py", "corpus.py", "fetch.py", "frontier.py", "ingest.py", "jobs.py"):
            with self.subTest(name=name):
                self.assertTrue(os.access(SCRIPTS / name, os.X_OK))

    def test_verify_cli_accepts_json_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            topic = Path(tmp) / "t"
            topic.mkdir()
            ledger.init_ledger(topic, "検証用の問い", now=NOW)
            proc = subprocess.run([sys.executable, "-I", str(SCRIPTS / "ledger.py"), "verify", str(topic), "--json"],
                                  capture_output=True, text=True, encoding="utf-8", check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(json.loads(proc.stdout)["ok"])


if __name__ == "__main__":
    unittest.main()
