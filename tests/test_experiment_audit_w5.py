"""v4 の W5: 実験ノードの 3 段階の隔離（experiment.py）と、前提監査・監査パック・盲検・反証課題・終了契約（audit.py）を検査する。

検査すること:
- 数値リテラル参照ゲート: ドメインの数の直書き・禁止 import／呼び出し・dunder・文字列で持ち込む数を構文木の段階で断る
- T0（コード非実行）・T1（承認つきの別プロセス・時間切れの後始末）・T2（隔離を確認できないときは格下げせず capability_unavailable）
- 前提監査: 1 周目の前・一次の無いとき・問いの言い換え・非一次の反証を断り、対話と非対話で状態を分ける
- 監査パック: nonce・植えた誤り・保証強度の 4 段階・バージョンのずれと見逃しの検出・本物の原稿と台帳を書き換えない
- 盲検: 4 問選択式・結論が外れたら 3/4 でも不合格・再試行の上限を超えても止まらず開示つきで出力
- 反証課題: 4 状態・根拠つきの外因の行き止まりだけが PASS_WITH_DISCLOSURE・根拠なし／削除／格下げは Hard Error
"""

import hashlib
import json
from decimal import Decimal
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills/imozuru/scripts"
sys.path.insert(0, str(SCRIPTS))
import article  # noqa: E402
import audit  # noqa: E402
import experiment  # noqa: E402
import frontier  # noqa: E402
import ledger  # noqa: E402

NOW = "2026-12-08T00:00:00+00:00"
NONCE = "00112233aabbccdd"
# 個人のパスや名前、監査の語として使わない語は、この試験ファイル自身にも書かないために継ぎ合わせて作る
PERSONAL_TOKENS = ("cache" + "08", "~/" + ".claude", "CLAUDE" + ".md")
BANNED_WORDS = ("署" + "名", "sig" + "nature")

SOURCE_A = ("The cache uses 2.5 GiB of memory on average.\n"
            "Latency dropped to 42 ms after the fix.\n"
            "Throughput rose by 30% in the benchmark.\n")
SOURCE_B = "Independent tests show 12.5 ms median latency.\n"
SOURCE_C = "A mirror reports 7.5 GiB of memory.\n"
SOURCE_D = "A rival benchmark found 31% lower throughput on the same hardware.\n"
ARTICLE = ("# メモリと遅延の検討\n\n## 結論\n\n"
           "平均のメモリ使用量は 2.5 GiB である[^F1]。\n\n"
           "遅延は 42 ms まで下がった[^F2]。別の計測でも中央値は 12.5 ms だった[^F4]。\n\n"
           "## 別の見方\n\n<!-- rival:R1 -->\n別の検証では、同じ機材でスループットが 31% 低かったという報告もある[^F6]。\n<!-- /rival -->\n")
QUESTION = "キャッシュは遅延を下げるか"
INPUT_X = {"x": {"fid": "F1", "number": "2.5", "unit": "GiB"}}


def jsonl(*records: object) -> str:
    return "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)


def run_script(name: str, *args: str) -> subprocess.CompletedProcess:
    """スクリプトを別プロセスで動かす。-I で、カレントや環境の Python の影響を受けない。"""
    return subprocess.run([sys.executable, "-I", str(SCRIPTS / name), *map(str, args)], capture_output=True,
                          text=True, encoding="utf-8", check=False)


def digest(path: Path) -> str:
    """ファイルの SHA-256。無いファイルは "absent"（空ファイルと区別する）。"""
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else "absent"


class TopicCase(unittest.TestCase):
    """原文 3 本・取得の記録・事実 F1〜F4・原稿を持つ調べもの。F1・F2・F4 は一次で公開日あり、F5 は未裏取りの二次。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.topic = Path(tmp.name).resolve() / "topic"
        (self.topic / "sources").mkdir(parents=True)
        for name, text in {"a.md": SOURCE_A, "b.md": SOURCE_B, "c.md": SOURCE_C, "d.md": SOURCE_D}.items():
            (self.topic / "sources" / name).write_text(text, encoding="utf-8")
        ok = {"status": "OK", "at": NOW}
        self.write_fetch_log([
            {**ok, "name": "a", "url": "https://example.com/a", "file": "a.md", "published": "2026-01-01"},
            {**ok, "name": "b", "url": "https://example.org/b", "file": "b.md", "published": "2026-02-01"},
            {**ok, "name": "c", "url": "https://example.net/mirror", "file": "c.md",
             "origin": "https://example.com/unsaved-original"},
            {**ok, "name": "d", "url": "https://example.io/d", "file": "d.md", "published": "2026-03-01"},
            {"name": "gone", "url": "https://example.com/gone", "status": "FAIL", "at": NOW, "reason": "HTTP 404"},
        ])
        ledger.init_ledger(self.topic, QUESTION, now=NOW)
        for file, line, text in (("a.md", 1, "The cache uses 2.5 GiB of memory"), ("a.md", 2, "Latency dropped to 42 ms"),
                                 ("a.md", 3, "Throughput rose by 30%"),
                                 ("b.md", 1, "Independent tests show 12.5 ms median latency"),
                                 ("c.md", 1, "A mirror reports 7.5 GiB of memory"),
                                 ("d.md", 1, "A rival benchmark found 31% lower throughput")):
            ledger.add_fact(self.topic, file=file, line=line, text=text, now=NOW)
        # Gear 3 の閉包は、活きた対立説明と、本文の対立区画を 1 件以上要る
        ledger.add_rival(self.topic, title="別の読み方", target_claim="遅延は 42 ms まで下がった", opposing_fids=["F6"], now=NOW)
        self.write_article(ARTICLE)

    @property
    def ledger_dir(self) -> Path:
        return self.topic / "ledger"

    def write_fetch_log(self, records: list[dict]) -> None:
        (self.topic / "fetch-log.jsonl").write_text(jsonl(*records), encoding="utf-8")

    def write_article(self, text: str) -> None:
        (self.topic / "article.md").write_text(text, encoding="utf-8")

    def open_with_stamp(self, record: dict) -> None:
        """非対話の前提監査が求める冒頭の刻印を、原稿の先頭へ入れる（原稿が変わるため、盲検と監査は入れたあとに受ける）。"""
        self.write_article(record["opening_stamp"] + "\n\n" + ARTICLE)

    def read_json(self, name: str) -> dict:
        return json.loads((self.ledger_dir / name).read_text(encoding="utf-8"))

    def codes(self, result: dict) -> set[str]:
        return {e["code"] for e in result.get("errors", [])}

    def hard_codes(self, report: dict) -> set[str]:
        return {e["code"] for e in report["hard_errors"]}

    def make_pack(self, nonce: str = NONCE) -> dict:
        return audit.create_audit_pack(self.topic, nonce=nonce, now=NOW)

    def planted_ids(self, pack: dict) -> list[str]:
        """答え合わせ用の神の視点。nonce で刻んだハッシュと、公開の項目 ID から、植えた項目を割り出す。"""
        hashes = set(self.read_json("audit-pack-secret.json")["planted_hashes"])
        return [item["id"] for item in pack["review_copy"]["items"]
                if hashlib.sha256(f"{pack['nonce']}:{item['id']}".encode("utf-8")).hexdigest() in hashes]

    def response(self, pack: dict, *, tier: str = "subagent", concerns: list | None = None, **overrides) -> dict:
        body = {"nonce": pack["nonce"], "bundle_hashes": pack["bundle_hashes"], "assurance_tier": tier,
                "detected_planted_ids": self.planted_ids(pack), "concerns": concerns or []}
        return {**body, **overrides}

    def audited(self, tier: str = "subagent", concerns: list | None = None) -> dict:
        """パックを作り、誠実な監査役の返答を検証して受領証を保存する。"""
        pack = self.make_pack()
        result = audit.verify_audit_response(self.topic, self.response(pack, tier=tier, concerns=concerns), now=NOW)
        self.assertEqual(result["status"], "verified", result)
        return pack

    def pass_blind(self) -> None:
        """盲検を作って、全問正解で採点する（採点時の原稿のハッシュが結果に残る）。"""
        audit.generate_blind_quiz(self.topic, spec=blind_spec(), nonce=NONCE, now=NOW)
        audit.grade_blind_quiz(self.topic, self.read_json(audit.BLIND_KEY_FILE)["answers"], attempt=1, now=NOW)

    def revise(self, note: str) -> None:
        """再執筆のかわり。原稿の末尾に 1 行足して、原稿のハッシュを変える。"""
        path = self.topic / "article.md"
        path.write_text(path.read_text(encoding="utf-8") + f"\n{note}\n", encoding="utf-8")

    def write_queries(self, *records: dict) -> None:
        (self.topic / "queries.jsonl").write_text(jsonl(*records), encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. 数値リテラル参照ゲート
# ---------------------------------------------------------------------------

class T1GateTests(unittest.TestCase):
    def assertRejected(self, source: str, needle: str = "") -> None:
        problems = experiment.validate_t1_code(source)
        self.assertTrue(problems, f"通ってしまった: {source!r}")
        self.assertIn(needle, " ".join(problems))

    def test_inputs_constants_and_structural_integers_are_allowed(self):
        code = ("import math\nimport statistics\nvalues = [INPUTS['x'], INPUTS['x'] * CONSTANTS['GIB']]\n"
                "RESULT = {'last': values[-1], 'first': values[0], 'pair': values[1] / (values[0] + 1),"
                " 'square': pow(INPUTS['x'], 2), 'flag': True}\n")
        self.assertEqual(experiment.validate_t1_code(code), [])

    def test_unreferenced_numeric_literals_are_rejected(self):
        for source in ("x = 42.5", "x = 3", "x = 2.0", "x = 1e3", "x = 1j", "x = 0.5", "x = [1, 5]",
                       "x = -5", "x = 100 * 2"):
            with self.subTest(source=source):
                self.assertRejected(source, "数値リテラル")

    def test_bool_is_not_a_number_and_two_point_zero_is_not_the_integer_two(self):
        self.assertEqual(experiment.validate_t1_code("x = True\ny = False\nz = INPUTS['x']"), [])
        self.assertRejected("x = 2.0", "数値リテラル")

    def test_numeric_strings_cannot_smuggle_domain_numbers(self):
        self.assertRejected("x = float('42.5')", "数として読める文字列")
        self.assertRejected("from decimal import Decimal\nx = Decimal('0.1')", "数として読める文字列")
        self.assertRejected("x = int(b'42')", "数として読める文字列")
        self.assertEqual(experiment.validate_t1_code("x = INPUTS['x1']\ny = 'label'"), [])

    def test_imports_outside_the_allow_list_are_rejected(self):
        for source in ("import os", "import subprocess", "import os.path", "from os import path",
                       "from . import sibling", "from math import *", "import sys, math", "import socket"):
            with self.subTest(source=source):
                self.assertTrue(experiment.validate_t1_code(source))

    def test_forbidden_calls_and_aliases_are_rejected(self):
        for name in sorted(experiment.T1_FORBIDDEN_CALLS):
            with self.subTest(name=name):
                self.assertRejected(f"y = {name}", f"{name} は使えない")
        self.assertRejected("f = open\nf('x')", "open は使えない")

    def test_dunder_escape_routes_are_rejected(self):
        for source in ("().__class__.__subclasses__()", "x = __builtins__", "f.__globals__", "x.__dict__"):
            with self.subTest(source=source):
                self.assertRejected(source, "__")

    def test_module_internals_that_reach_os_are_rejected(self):
        self.assertRejected("import statistics\nstatistics.sys.modules", "sys")
        self.assertRejected("import re\nx = re.os", "os")

    def test_classes_syntax_errors_empty_and_oversized_code_are_rejected(self):
        self.assertRejected("class A: pass", "class")
        self.assertRejected("def (", "コードを読めない")
        self.assertRejected("   ", "空")
        self.assertRejected("x = 'a'\n" * 10000, "大きすぎる")
        self.assertTrue(experiment.validate_t1_code(None))

    def test_gate_constants_match_the_contract(self):
        self.assertEqual(experiment.T1_STRUCTURAL_INTS, frozenset({-1, 0, 1, 2}))
        self.assertEqual(experiment.ISOLATION_TIERS, ("T0", "T1", "T2"))
        self.assertEqual((experiment.DEFAULT_TIMEOUT_SECONDS, experiment.MAX_TIMEOUT_SECONDS), (10, 30))
        self.assertEqual(experiment.MAX_OUTPUT_BYTES, 65536)
        self.assertTrue({"math", "statistics", "decimal"} <= experiment.T1_ALLOWED_IMPORTS)
        self.assertFalse({"os", "sys", "subprocess"} & experiment.T1_ALLOWED_IMPORTS)


# ---------------------------------------------------------------------------
# 2. T0・T1・T2
# ---------------------------------------------------------------------------

class ExperimentRunTests(TopicCase):
    def test_t0_evaluates_a_safe_expression_without_running_code(self):
        result = experiment.run_t0(self.topic, expr="x * GIB / GB", inputs=INPUT_X, round_digits=3, now=NOW)
        self.assertEqual(result["status"], "ok")
        record = result["record"]
        self.assertEqual((record["id"], record["kind"], record["tier"]), ("X1", "X", "T0"))
        self.assertEqual(record["result"], "2.684")
        self.assertIs(record["counts_as_independent_origin"], False)
        self.assertIs(record["security_boundary"], False)
        self.assertEqual(record["isolation_disclosure"], "コード実行なし（安全式評価のみ・独立系統数へ算入しない）")

    def test_t0_rejects_numbers_missing_from_the_quote(self):
        bad = {"x": {"fid": "F1", "number": "9.9", "unit": "GiB"}}
        result = experiment.run_t0(self.topic, expr="x", inputs=bad, now=NOW)
        self.assertEqual(result["status"], "invalid")
        self.assertEqual(experiment.read_jsonl_records(self.topic, experiment.EXPERIMENTS_FILE), [])

    def test_t1_without_approval_refuses_and_runs_nothing(self):
        result = experiment.run_t1(self.topic, code="RESULT = INPUTS['x']", inputs=INPUT_X, now=NOW)
        self.assertEqual(result["status"], "approval_required")
        self.assertEqual(experiment.read_jsonl_records(self.topic, experiment.EXPERIMENTS_FILE), [])

    def test_t1_runs_restricted_code_after_approval(self):
        approval = experiment.approve_t1(self.topic, approved_by="reviewer", note="試す", now=NOW)
        self.assertEqual((approval["scope"], approval["approved"]), ("T1", True))
        code = ("import statistics\nRESULT = {'mean': statistics.mean([INPUTS['x'], INPUTS['x']]),"
                " 'bytes': INPUTS['x'] * CONSTANTS['GIB']}\n")
        result = experiment.run_t1(self.topic, code=code, inputs=INPUT_X, now=NOW)
        self.assertEqual(result["status"], "ok", result)
        record = result["record"]
        self.assertEqual(record["result"], {"mean": "2.5", "bytes": "2684354560.0"})
        self.assertEqual((record["tier"], record["security_boundary"]), ("T1", False))
        self.assertEqual(record["isolation_disclosure"],
                         "事故防止実行でありセキュリティ境界ではない（ユーザー承認済み・独立系統数へ算入しない）")
        self.assertIs(record["counts_as_independent_origin"], False)

    def test_t1_refuses_a_corrupted_approval(self):
        experiment.approve_t1(self.topic, approved_by="reviewer", now=NOW)
        path = self.ledger_dir / experiment.APPROVAL_FILE
        path.write_text(json.dumps({"scope": "T1", "approved": False, "approved_by": "x"}), encoding="utf-8")
        self.assertEqual(experiment.run_t1(self.topic, code="RESULT = INPUTS['x']", inputs=INPUT_X)["status"],
                         "approval_required")
        path.write_text("{ broken", encoding="utf-8")
        self.assertIsNone(experiment.load_t1_approval(self.topic))

    def test_approve_validates_the_approver(self):
        for bad in ("", "  ", None, "x" * 500):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    experiment.approve_t1(self.topic, approved_by=bad)

    def test_t1_rejects_unverified_inputs_and_literal_washing_before_running(self):
        experiment.approve_t1(self.topic, approved_by="reviewer", now=NOW)
        washed = experiment.run_t1(self.topic, code="x = 42.5\nRESULT = x", inputs=INPUT_X, now=NOW)
        self.assertEqual(washed["status"], "invalid")
        self.assertTrue(any("数値リテラル" in p for p in washed["problems"]))
        fake = experiment.run_t1(self.topic, code="RESULT = INPUTS['x']",
                                 inputs={"x": {"fid": "F1", "number": "9.9", "unit": "GiB"}}, now=NOW)
        self.assertEqual(fake["status"], "invalid")
        self.assertEqual(experiment.read_jsonl_records(self.topic, experiment.EXPERIMENTS_FILE), [])

    def test_t1_rejects_inputs_of_a_tombstoned_fact(self):
        experiment.approve_t1(self.topic, approved_by="reviewer", now=NOW)
        ledger.tombstone_fact(self.topic, "F1", reason="撤回", now=NOW)
        result = experiment.run_t1(self.topic, code="RESULT = INPUTS['x']", inputs=INPUT_X, now=NOW)
        self.assertEqual(result["status"], "invalid")

    def test_t1_timeout_kills_the_child_quickly(self):
        experiment.approve_t1(self.topic, approved_by="reviewer", now=NOW)
        started = time.monotonic()
        result = experiment.run_t1(self.topic, code="x = INPUTS['x']\nwhile True:\n    pass\n", inputs=INPUT_X, timeout=1, now=NOW)
        self.assertEqual(result["status"], "timeout")
        self.assertLess(time.monotonic() - started, 8)
        self.assertEqual(experiment.read_jsonl_records(self.topic, experiment.EXPERIMENTS_FILE), [])

    def test_t1_failures_are_reported_and_not_recorded(self):
        experiment.approve_t1(self.topic, approved_by="reviewer", now=NOW)
        cases = {"no_result": "y = INPUTS['x']", "zero_division": "RESULT = INPUTS['x'] / (1 - 1)",
                 "too_large": "RESULT = 'x' * int(INPUTS['x'] * CONSTANTS['MIB'])",
                 "bad_json": "RESULT = {INPUTS['x']: 1}"}
        for label, code in cases.items():
            with self.subTest(label=label):
                result = experiment.run_t1(self.topic, code=code, inputs=INPUT_X, now=NOW)
                self.assertEqual(result["status"], "failed", result)
        self.assertEqual(experiment.read_jsonl_records(self.topic, experiment.EXPERIMENTS_FILE), [])

    def test_t1_child_cannot_import_outside_the_allow_list_at_runtime(self):
        """構文木の検査を迂回した場合の二重の網。ラッパーの import も許可リストだけを通す。"""
        wrapper = experiment._wrapper_source()
        self.assertIn("guarded_import", wrapper)
        self.assertIn("'statistics'", wrapper)
        allowed_line = next(line for line in wrapper.splitlines() if line.startswith("ALLOWED_IMPORTS"))
        self.assertNotIn("'os'", allowed_line)

    @unittest.skipUnless(os.name == "posix", "プロセスグループは POSIX のみ")
    def test_kill_group_signals_the_whole_process_group(self):
        proc = mock.Mock(pid=4242)
        with mock.patch.object(experiment.os, "killpg") as killpg:
            experiment._kill_group(proc)
        killpg.assert_called_once_with(4242, experiment.signal.SIGKILL)
        with mock.patch.object(experiment.os, "killpg", side_effect=ProcessLookupError):
            experiment._kill_group(proc)

    def test_t1_child_environment_is_minimal(self):
        self.assertEqual(experiment._child_env().get("PYTHONHASHSEED"), "0")
        self.assertTrue(set(experiment._child_env()) <= {"PYTHONHASHSEED", "SYSTEMROOT"})

    def test_t1_child_runs_in_isolated_mode_in_an_empty_directory(self):
        with mock.patch.object(experiment.subprocess, "Popen", wraps=experiment.subprocess.Popen) as popen:
            experiment.approve_t1(self.topic, approved_by="reviewer", now=NOW)
            experiment.run_t1(self.topic, code="RESULT = INPUTS['x']", inputs=INPUT_X, now=NOW)
        command = popen.call_args.args[0]
        self.assertEqual(command[:3], [sys.executable, "-I", "-c"])
        kwargs = popen.call_args.kwargs
        self.assertTrue(kwargs["start_new_session"])
        self.assertEqual(kwargs["env"], experiment._child_env())
        self.assertNotEqual(Path(kwargs["cwd"]).resolve(), self.topic)

    def test_output_capture_kills_the_child_when_the_limit_is_exceeded(self):
        import io
        proc = mock.Mock()
        with mock.patch.object(experiment, "_kill_group") as killer:
            capture = experiment._Capture(io.BytesIO(b"x" * (experiment.MAX_OUTPUT_BYTES + 100)), proc)
            data = capture.finish()
        self.assertTrue(capture.overflow)
        self.assertEqual(len(data), experiment.MAX_OUTPUT_BYTES + 1)
        killer.assert_called_with(proc)

    def test_timeout_argument_is_bounded(self):
        for bad in (0, -1, 31, "5", None):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    experiment.run_t1(self.topic, code="RESULT = INPUTS['x']", inputs=INPUT_X, timeout=bad)

    def test_experiment_ids_increase_and_are_never_reused(self):
        first = experiment.run_t0(self.topic, expr="x", inputs=INPUT_X, now=NOW)["record"]["id"]
        second = experiment.run_t0(self.topic, expr="x * GIB", inputs=INPUT_X, now=NOW)["record"]["id"]
        self.assertEqual((first, second), ("X1", "X2"))
        self.assertTrue(experiment.verify_experiments(self.topic)["ok"])
        records = experiment.read_jsonl_records(self.topic, experiment.EXPERIMENTS_FILE)
        experiment.write_jsonl_records(self.topic, experiment.EXPERIMENTS_FILE, records[:1])
        self.assertFalse(experiment.verify_experiments(self.topic)["ok"])
        third = experiment.run_t0(self.topic, expr="x", inputs=INPUT_X, now=NOW)["record"]["id"]
        self.assertEqual(third, "X3")

    def test_the_id_high_water_is_not_kept_in_the_ledger_meta(self):
        """meta.json は監査の束に入る。実験を追加しても、受領証を失効させない。"""
        before = digest(self.ledger_dir / "meta.json")
        experiment.run_t0(self.topic, expr="x", inputs=INPUT_X, now=NOW)
        self.assertEqual(digest(self.ledger_dir / "meta.json"), before)
        self.assertEqual(self.read_json(experiment.META_FILE)["high_water"], 1)


class T2Tests(TopicCase):
    CAPS = {"method": "test-sandbox", "network_disabled": True, "read_only_root": True, "no_credentials": True,
            "process_tree_kill": True}

    def runner(self, caps=None, run_caps=None, result=7, calls=None):
        advertised = self.CAPS if caps is None else caps

        def call(request: dict) -> dict:
            if calls is not None:
                calls.append(request["action"])
            if request["action"] == "capabilities":
                return advertised
            return {"status": "ok", "result": result, "capabilities": advertised if run_caps is None else run_caps}
        return call

    def test_without_a_sandbox_runner_t2_is_unavailable_and_never_downgraded(self):
        result = experiment.run_t2(self.topic, code="RESULT = INPUTS['x']", inputs=INPUT_X, now=NOW)
        self.assertEqual(result["status"], "capability_unavailable")
        self.assertEqual(set(result["required"]), set(experiment.T2_REQUIRED_CAPABILITIES))
        self.assertEqual(experiment.read_jsonl_records(self.topic, experiment.EXPERIMENTS_FILE), [])

    def test_each_missing_capability_makes_t2_unavailable(self):
        for name in experiment.T2_REQUIRED_CAPABILITIES:
            with self.subTest(name=name):
                calls: list[str] = []
                caps = {**self.CAPS, name: False}
                result = experiment.run_t2(self.topic, code="RESULT = INPUTS['x']", inputs=INPUT_X,
                                           sandbox_runner=self.runner(caps=caps, calls=calls), now=NOW)
                self.assertEqual(result["status"], "capability_unavailable")
                self.assertIn(name, result["missing"])
                self.assertEqual(calls, ["capabilities"])

    def test_a_crashing_adapter_is_unavailable(self):
        def broken(request: dict) -> dict:
            raise RuntimeError("no kernel support")
        result = experiment.run_t2(self.topic, code="RESULT = INPUTS['x']", inputs=INPUT_X, sandbox_runner=broken)
        self.assertEqual(result["status"], "capability_unavailable")

    def test_verified_runner_runs_and_stamps_t2_with_reproducibility(self):
        calls: list[str] = []
        result = experiment.run_t2(self.topic, code="RESULT = INPUTS['x']", inputs=INPUT_X,
                                   sandbox_runner=self.runner(calls=calls), now=NOW)
        self.assertEqual(result["status"], "ok", result)
        record = result["record"]
        self.assertEqual((record["tier"], record["security_boundary"], record["result"]), ("T2", True, 7))
        self.assertEqual(record["isolation_disclosure"], "OS/VM隔離を強制（再現条件・隔離方式を保存・独立系統数へ算入しない）")
        self.assertIs(record["counts_as_independent_origin"], False)
        repro = record["reproducibility"]
        self.assertEqual(repro["sandbox_method"], "test-sandbox")
        self.assertEqual(repro["code_sha256"], hashlib.sha256(b"RESULT = INPUTS['x']").hexdigest())
        self.assertEqual(repro["inputs_sha256"], experiment.sha256_text(experiment.canonical_json(INPUT_X)))
        self.assertEqual(calls, ["capabilities", "run"])
        self.assertTrue(experiment.verify_experiments(self.topic)["ok"])

    def test_t2_still_applies_the_literal_gate_before_running(self):
        calls: list[str] = []
        result = experiment.run_t2(self.topic, code="x = 42.5\nRESULT = x", inputs=INPUT_X,
                                   sandbox_runner=self.runner(calls=calls), now=NOW)
        self.assertEqual(result["status"], "invalid")
        self.assertEqual(calls, ["capabilities"])

    def test_isolation_that_changes_between_probe_and_run_is_a_failure(self):
        weaker = {**self.CAPS, "network_disabled": False}
        result = experiment.run_t2(self.topic, code="RESULT = INPUTS['x']", inputs=INPUT_X,
                                   sandbox_runner=self.runner(run_caps=weaker), now=NOW)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(experiment.read_jsonl_records(self.topic, experiment.EXPERIMENTS_FILE), [])


class VerifyExperimentsTests(TopicCase):
    def setUp(self):
        super().setUp()
        experiment.approve_t1(self.topic, approved_by="reviewer", now=NOW)
        experiment.run_t0(self.topic, expr="x", inputs=INPUT_X, now=NOW)
        experiment.run_t1(self.topic, code="RESULT = INPUTS['x']", inputs=INPUT_X, now=NOW)

    def tamper(self, index: int, **changes) -> None:
        records = experiment.read_jsonl_records(self.topic, experiment.EXPERIMENTS_FILE)
        records[index].update(changes)
        experiment.write_jsonl_records(self.topic, experiment.EXPERIMENTS_FILE, records)

    def test_clean_records_verify(self):
        report = experiment.verify_experiments(self.topic)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["counts"], {"T0": 1, "T1": 1, "T2": 0})

    def test_independent_origin_flag_cannot_be_turned_on(self):
        self.tamper(0, counts_as_independent_origin=True)
        self.assertFalse(experiment.verify_experiments(self.topic)["ok"])

    def test_wrong_tier_stamp_is_caught(self):
        self.tamper(1, security_boundary=True)
        self.assertFalse(experiment.verify_experiments(self.topic)["ok"])
        self.tamper(1, security_boundary=False, isolation_disclosure="安全です")
        self.assertFalse(experiment.verify_experiments(self.topic)["ok"])

    def test_t0_result_is_recomputed_not_trusted(self):
        self.tamper(0, computed="999")
        self.assertFalse(experiment.verify_experiments(self.topic)["ok"])

    def test_t1_code_is_rechecked_against_the_literal_gate(self):
        code = "RESULT = INPUTS['x'] * 42.5"
        self.tamper(1, code=code, code_sha256=experiment.sha256_text(code))
        report = experiment.verify_experiments(self.topic)
        self.assertFalse(report["ok"])
        self.assertTrue(any("数値リテラル" in e for e in report["errors"]))

    def test_t1_code_hash_must_match(self):
        self.tamper(1, code="RESULT = INPUTS['x'] + 1")
        self.assertFalse(experiment.verify_experiments(self.topic)["ok"])

    def test_t1_needs_the_approval_to_still_exist(self):
        (self.ledger_dir / experiment.APPROVAL_FILE).unlink()
        self.assertFalse(experiment.verify_experiments(self.topic)["ok"])

    def test_inputs_must_still_match_active_facts(self):
        ledger.tombstone_fact(self.topic, "F1", reason="撤回", now=NOW)
        report = experiment.verify_experiments(self.topic)
        self.assertFalse(report["ok"])
        self.assertEqual(experiment.verified_experiment_ids(self.topic), set())

    def test_duplicate_and_malformed_ids_are_caught(self):
        records = experiment.read_jsonl_records(self.topic, experiment.EXPERIMENTS_FILE)
        records[1]["id"] = "X1"
        experiment.write_jsonl_records(self.topic, experiment.EXPERIMENTS_FILE, records)
        self.assertFalse(experiment.verify_experiments(self.topic)["ok"])
        records[1]["id"] = "Z9"
        experiment.write_jsonl_records(self.topic, experiment.EXPERIMENTS_FILE, records)
        self.assertFalse(experiment.verify_experiments(self.topic)["ok"])

    def test_a_broken_file_is_reported_not_raised(self):
        (self.ledger_dir / experiment.EXPERIMENTS_FILE).write_text("{ broken\n", encoding="utf-8")
        self.assertFalse(experiment.verify_experiments(self.topic)["ok"])


# ---------------------------------------------------------------------------
# 3. 前提監査
# ---------------------------------------------------------------------------

class PremiseAuditTests(TopicCase):
    def audit(self, **overrides) -> dict:
        args = {"question_quote": "遅延を下げるか", "refuting_fids": ["F2"], "round_completed": 1,
                "interactive": True, "user_approved": True, "now": NOW}
        return audit.run_premise_audit(self.topic, **{**args, **overrides})

    def test_rejected_before_round_one_completes(self):
        for bad in (0, -1, None, True):
            with self.subTest(bad=bad):
                result = self.audit(round_completed=bad)
                self.assertEqual(result["status"], "rejected")
                self.assertIn("round_not_completed", self.codes(result))
        self.assertFalse((self.ledger_dir / audit.PREMISE_FILE).exists())

    def test_rejected_without_a_saved_primary_source(self):
        empty = self.topic.parent / "empty"
        (empty / "sources").mkdir(parents=True)
        ledger.init_ledger(empty, QUESTION, now=NOW)
        result = audit.run_premise_audit(empty, question_quote="遅延", refuting_fids=["F1"], round_completed=1)
        self.assertEqual(result["status"], "rejected")
        self.assertIn("no_verified_primary_source", self.codes(result))

    def test_question_quote_must_be_a_verbatim_part_of_the_original_question(self):
        for bad in ("遅延を上げるか", "", "   ", None):
            with self.subTest(bad=bad):
                result = self.audit(question_quote=bad)
                self.assertEqual(result["status"], "rejected")
        self.assertEqual(self.audit(question_quote="キャッシュは遅延")["status"], "approved")

    def test_refuting_facts_must_be_active_verified_primary(self):
        self.assertIn("refuting_fids_empty", self.codes(self.audit(refuting_fids=[])))
        self.assertIn("refuting_fid_not_active", self.codes(self.audit(refuting_fids=["F99"])))
        self.assertIn("refuting_fid_not_primary", self.codes(self.audit(refuting_fids=["F5"])))
        ledger.tombstone_fact(self.topic, "F2", reason="撤回", now=NOW)
        self.assertIn("refuting_fid_not_active", self.codes(self.audit(refuting_fids=["F2"])))

    def test_interactive_needs_the_user_approval(self):
        pending = self.audit(user_approved=False)
        self.assertEqual(pending["status"], "pending_approval")
        self.assertFalse(pending["user_approved"])
        approved = self.audit(user_approved=True)
        self.assertEqual(approved["status"], "approved")
        self.assertIsNone(approved["opening_stamp"])

    def test_non_interactive_activates_with_an_opening_stamp(self):
        record = self.audit(interactive=False, user_approved=False)
        self.assertEqual(record["status"], "active_non_interactive")
        self.assertIn("[^F2]", record["opening_stamp"])
        self.assertIn("遅延を下げるか", record["opening_stamp"])
        self.assertEqual(record["opening_section_requirement"], "冒頭第1節で元の問いの前提不成立を一次証拠で証明する")

    def test_change_penalty_is_waived_only_in_round_one(self):
        self.assertIs(self.audit(round_completed=1)["change_penalty_waived"], True)
        self.assertIs(self.audit(round_completed=2)["change_penalty_waived"], False)
        self.assertIs(self.audit(round_completed=5)["change_penalty_waived"], False)

    def test_original_question_and_issues_are_preserved_untouched(self):
        issues = [{"issue_id": "I1", "question": "遅延は下がるか"}]
        frontier.init_frontier(self.topic, QUESTION, gear=2, issues=issues, now=NOW)
        before = digest(self.topic / "frontier.json")
        record = self.audit()
        self.assertEqual(record["original_question"], QUESTION)
        self.assertEqual(len(record["original_issues"]), 1)
        self.assertEqual(digest(self.topic / "frontier.json"), before)
        self.assertEqual(self.read_json(audit.PREMISE_FILE)["original_question"], QUESTION)

    def test_flags_must_be_booleans(self):
        with self.assertRaises(ValueError):
            self.audit(interactive="yes")


# ---------------------------------------------------------------------------
# 4. 監査パックと 4 段階の保証強度
# ---------------------------------------------------------------------------

class AuditPackTests(TopicCase):
    def test_pack_states_an_honest_threat_model_without_the_banned_words(self):
        pack = self.make_pack()
        self.assertEqual(pack["status"], "created")
        self.assertEqual(pack["threat_model"]["cannot_defend_against"], ["同一権限の単一親による偽造", "同族モデルの共通盲点"])
        self.assertIn("植えた誤り1〜2件の見逃し", pack["threat_model"]["defends_against"])
        text = (self.ledger_dir / audit.PACK_FILE).read_text(encoding="utf-8").lower()
        for word in BANNED_WORDS:
            self.assertNotIn(word, text)

    def test_assurance_tiers_and_labels(self):
        self.assertEqual(audit.ASSURANCE_TIERS, ("self", "subagent", "adapter", "human"))
        self.assertEqual(audit.ASSURANCE_LABELS, {
            "self": "自己点検（独立監査済みではない）", "subagent": "同一ハーネス別コンテキスト監査",
            "adapter": "外部アダプタ異系統監査", "human": "人間レビュー済み"})

    def test_pack_plants_one_or_two_errors_without_touching_the_real_files(self):
        before = {"article": digest(self.topic / "article.md"),
                  **{name: digest(self.ledger_dir / name) for name in ledger.LEDGER_FILES}}
        pack = self.make_pack()
        after = {"article": digest(self.topic / "article.md"),
                 **{name: digest(self.ledger_dir / name) for name in ledger.LEDGER_FILES}}
        self.assertEqual(before, after)
        planted = self.planted_ids(pack)
        self.assertIn(len(planted), (1, 2))
        self.assertEqual(pack["planted_count"], len(planted))
        copy_text = "\n".join(item["text"] for item in pack["review_copy"]["items"])
        self.assertNotEqual(copy_text, (self.topic / "article.md").read_text(encoding="utf-8").strip())

    def test_pack_does_not_reveal_which_items_were_planted(self):
        pack = self.make_pack()
        raw = (self.ledger_dir / audit.PACK_FILE).read_text(encoding="utf-8")
        self.assertNotIn("planted_hashes", raw)
        self.assertNotIn("kinds", raw)
        self.assertEqual(set(pack["review_copy"]), {"items"})
        self.assertTrue(all(set(item) == {"id", "text"} for item in pack["review_copy"]["items"]))
        secret = self.read_json("audit-pack-secret.json")
        self.assertTrue(all(len(h) == 64 for h in secret["planted_hashes"]))
        self.assertNotIn("L", "".join(secret["planted_hashes"]))

    def test_numbers_the_ledger_does_not_ground_are_never_planted(self):
        """単位のない整数・日付・引用の無い行は、誠実な監査役にも誤りと判定できない。植え先にしない。"""
        loose = "観点は 3 つあり、2026-12-08 時点の整理である。"
        self.write_article(ARTICLE + "\n" + loose + "\n")
        for index in range(12):
            nonce = f"{index:02x}112233aabbccdd"
            pack = self.make_pack(nonce)
            texts = [item["text"] for item in pack["review_copy"]["items"]]
            self.assertIn(loose, texts, nonce)
            response = self.response(pack)
            self.assertEqual(audit.verify_audit_response(self.topic, response, now=NOW)["status"], "verified", nonce)

    def test_numbers_are_planted_only_on_cited_lines_with_grounded_values(self):
        entries = [{"text": "42 ms と 99 ms", "masked": "42 ms と 99 ms", "planted": False},
                   {"text": "引用つき 42 ms と 99 ms [^F2]", "masked": "引用つき 42 ms と 99 ms [^F2]", "planted": False}]
        ctx = {"facts": {}, "grounded": {Decimal("42")}, "forbidden": {Decimal("42"), Decimal("99")}}
        for seed in range(10):
            fresh = [dict(e) for e in entries]
            self.assertTrue(audit._plant_number(fresh, seed, ctx))
            self.assertFalse(fresh[0]["planted"])
            self.assertIn("99 ms", fresh[1]["text"])
            self.assertNotIn("42 ms", fresh[1]["text"])
        self.assertFalse(audit._plant_number([dict(entries[0])], 0, ctx))

    def test_shifted_numbers_keep_their_decimals_and_avoid_grounded_values(self):
        shifted = audit._shifted_number("2.5", 0, set())
        self.assertRegex(shifted, r"^\d+\.\d$")
        self.assertNotEqual(Decimal(shifted), Decimal("2.5"))
        blocked = {Decimal("45"), Decimal("46")}
        for seed in range(7):
            value = audit._shifted_number("42", seed, blocked)
            self.assertNotIn(Decimal(value), blocked | {Decimal("42")})
        self.assertIsNone(audit._shifted_number("42", 0, {Decimal(n) for n in range(0, 200)}))

    def test_pack_is_deterministic_for_the_same_nonce_and_content(self):
        first = self.make_pack()
        second = self.make_pack()
        self.assertEqual(first["review_copy"], second["review_copy"])
        self.assertEqual(first["bundle_hashes"], second["bundle_hashes"])
        other = audit.create_audit_pack(self.topic, nonce="ffeeddccbbaa9988", now=NOW)
        self.assertNotEqual(other["nonce"], first["nonce"])

    def test_random_nonce_is_hex_and_explicit_nonce_is_validated(self):
        pack = audit.create_audit_pack(self.topic, now=NOW)
        self.assertRegex(pack["nonce"], r"^[0-9a-f]{24}$")
        for bad in ("XYZ", "short", "G" * 16, 123):
            with self.assertRaises(ValueError):
                audit.create_audit_pack(self.topic, nonce=bad)

    def test_bundle_covers_article_ledger_files_and_sources(self):
        bundle = self.make_pack()["bundle_hashes"]
        self.assertIn("article_sha256", bundle)
        self.assertIn("sources_snapshot", bundle)
        for name in ledger.LEDGER_FILES:
            self.assertIn(name, bundle)

    def test_pack_is_refused_for_a_failing_article_or_a_factless_ledger(self):
        self.write_article("# 題\n\n遅延は 99 ms だった。\n")
        self.assertIn("article_not_ok", self.codes(self.make_pack()))
        bare = self.topic.parent / "bare"
        (bare / "sources").mkdir(parents=True)
        ledger.init_ledger(bare, QUESTION, now=NOW)
        (bare / "article.md").write_text("# 題\n\n本文だけの原稿。\n", encoding="utf-8")
        self.assertIn("no_facts", self.codes(audit.create_audit_pack(bare, nonce=NONCE)))

    def test_missing_article_raises(self):
        (self.topic / "article.md").unlink()
        with self.assertRaises(ValueError):
            self.make_pack()

    def test_honest_response_is_verified_and_receipt_saved(self):
        pack = self.make_pack()
        result = audit.verify_audit_response(self.topic, self.response(pack, tier="adapter"), now=NOW)
        self.assertEqual((result["status"], result["ok"]), ("verified", True))
        receipt = self.read_json(audit.RECEIPT_FILE)
        self.assertEqual((receipt["assurance_tier"], receipt["assurance_label"]), ("adapter", "外部アダプタ異系統監査"))
        self.assertEqual(receipt["nonce"], pack["nonce"])
        self.assertEqual(receipt["verified_at"], NOW)

    def test_a_missed_planted_error_is_rejected_and_no_receipt_is_written(self):
        pack = self.make_pack()
        planted = self.planted_ids(pack)
        response = self.response(pack, detected_planted_ids=planted[:-1])
        result = audit.verify_audit_response(self.topic, response, now=NOW)
        self.assertEqual(result["status"], "rejected")
        self.assertIn("planted_error_missed", self.codes(result))
        self.assertFalse((self.ledger_dir / audit.RECEIPT_FILE).exists())

    def test_the_alternate_response_field_name_is_accepted(self):
        pack = self.make_pack()
        response = self.response(pack)
        response["detected_planted_errors"] = response.pop("detected_planted_ids")
        self.assertEqual(audit.verify_audit_response(self.topic, response, now=NOW)["status"], "verified")

    def test_marking_every_item_does_not_pass(self):
        pack = self.make_pack()
        everything = [item["id"] for item in pack["review_copy"]["items"]]
        result = audit.verify_audit_response(self.topic, self.response(pack, detected_planted_ids=everything))
        self.assertIn("too_many_detections", self.codes(result))

    def test_nonce_mismatch_and_non_string_nonce_are_errors_not_crashes(self):
        pack = self.make_pack()
        for bad in ("ffffffffffffffff", None, 123, ["x"], ""):
            with self.subTest(bad=bad):
                result = audit.verify_audit_response(self.topic, self.response(pack, nonce=bad))
                self.assertEqual(result["status"], "rejected")
                self.assertIn("nonce_mismatch", self.codes(result))

    def test_nonce_comparison_is_constant_time_on_utf8_bytes(self):
        pack = self.make_pack()
        with mock.patch.object(audit.hmac, "compare_digest", wraps=audit.hmac.compare_digest) as compare:
            audit.verify_audit_response(self.topic, self.response(pack), now=NOW)
        self.assertTrue(compare.called)
        self.assertTrue(all(isinstance(a, bytes) and isinstance(b, bytes) for a, b in (c.args for c in compare.call_args_list)))
        self.assertFalse(audit._same_secret("日本語", "ascii"))
        self.assertTrue(audit._same_secret("日本語", "日本語"))

    def test_response_with_other_bundle_hashes_is_rejected(self):
        pack = self.make_pack()
        forged = {**pack["bundle_hashes"], "article_sha256": "0" * 64}
        result = audit.verify_audit_response(self.topic, self.response(pack, bundle_hashes=forged))
        self.assertIn("bundle_hash_mismatch", self.codes(result))
        self.assertIn("bundle_hash_mismatch", self.codes(
            audit.verify_audit_response(self.topic, self.response(pack, bundle_hashes=None))))

    def test_editing_the_article_after_the_pack_is_a_hard_error_at_verification(self):
        pack = self.make_pack()
        self.write_article(ARTICLE + "\n遅延は 42 ms だった[^F2]。\n")
        result = audit.verify_audit_response(self.topic, self.response(pack))
        self.assertIn("bundle_hash_mismatch", self.codes(result))
        self.assertFalse((self.ledger_dir / audit.RECEIPT_FILE).exists())

    def test_editing_the_ledger_after_the_pack_is_caught(self):
        pack = self.make_pack()
        ledger.add_fact(self.topic, file="a.md", line=3, text="Throughput rose by 30%", now=NOW)
        result = audit.verify_audit_response(self.topic, self.response(pack))
        self.assertIn("bundle_hash_mismatch", self.codes(result))

    def test_invalid_tier_and_malformed_responses_are_rejected(self):
        pack = self.make_pack()
        self.assertIn("assurance_tier_invalid", self.codes(
            audit.verify_audit_response(self.topic, self.response(pack, tier="trusted"))))
        self.assertIn("response_invalid", self.codes(audit.verify_audit_response(self.topic, ["x"])))
        self.assertIn("detected_ids_invalid", self.codes(
            audit.verify_audit_response(self.topic, self.response(pack, detected_planted_ids=["../x"]))))
        self.assertIn("detected_ids_invalid", self.codes(
            audit.verify_audit_response(self.topic, self.response(pack, detected_planted_ids="L1"))))

    def test_verification_needs_a_pack(self):
        with self.assertRaises(ValueError):
            audit.verify_audit_response(self.topic, {"nonce": NONCE})

    def test_concerns_have_four_resolutions_and_two_rounds(self):
        pack = self.make_pack()
        good = [{"id": "C1", "summary": "出典の確認", "resolution": "resolved", "round": 1},
                {"id": "C2", "summary": "反論", "resolution": "rebutted", "round": 2},
                {"id": "C3", "summary": "近似", "resolution": "accepted", "round": 2, "affected_claims": ["結論"]}]
        self.assertEqual(audit.verify_audit_response(self.topic, self.response(pack, concerns=good))["status"],
                         "verified")
        for bad in ({"id": "C4", "summary": "x", "resolution": "open", "round": 3},
                    {"id": "C4", "summary": "x", "resolution": "maybe", "round": 1},
                    {"id": "C4", "summary": "", "resolution": "open", "round": 1},
                    {"id": "C4", "summary": "x", "resolution": "open", "round": 0},
                    {"id": "C4", "summary": "x", "resolution": "open", "round": 1, "affected_claims": "結論"},
                    "not a dict"):
            with self.subTest(bad=bad):
                result = audit.verify_audit_response(self.topic, self.response(pack, concerns=[bad]))
                self.assertEqual(result["status"], "rejected")
        duplicate = [good[0], dict(good[0])]
        self.assertEqual(audit.verify_audit_response(
            self.topic, self.response(pack, concerns=duplicate))["status"], "rejected")

    def test_an_open_concern_is_recorded_but_flagged(self):
        pack = self.make_pack()
        concern = {"id": "C1", "summary": "出典が弱い", "resolution": "open", "round": 2}
        result = audit.verify_audit_response(self.topic, self.response(pack, concerns=[concern]), now=NOW)
        self.assertEqual((result["status"], result["ok"]), ("verified", False))
        self.assertEqual(result["open_concerns"], [concern])


# ---------------------------------------------------------------------------
# 5. 盲検
# ---------------------------------------------------------------------------

def blind_spec() -> dict:
    return {qid: {"prompt": f"{qid} の問い", "correct": f"{qid} の正解",
                  "distractors": [f"{qid} の誤り1", f"{qid} の誤り2", f"{qid} の誤り3"]}
            for qid in audit.BLIND_QUESTIONS}


class BlindQuizTests(TopicCase):
    def generate(self) -> dict:
        return audit.generate_blind_quiz(self.topic, spec=blind_spec(), nonce=NONCE, now=NOW)

    def key(self) -> dict:
        return self.read_json(audit.BLIND_KEY_FILE)["answers"]

    def answers(self, wrong: tuple[str, ...] = ()) -> dict:
        key = self.key()
        return {qid: (next(c for c in "ABCD" if c != key[qid]) if qid in wrong else key[qid])
                for qid in audit.BLIND_QUESTIONS}

    def test_quiz_has_four_multiple_choice_questions_and_hides_the_answers(self):
        quiz = self.generate()
        self.assertEqual([q["id"] for q in quiz["questions"]], list(audit.BLIND_QUESTIONS))
        for question in quiz["questions"]:
            self.assertEqual(set(question["options"]), set("ABCD"))
        public = (self.ledger_dir / audit.BLIND_QUIZ_FILE).read_text(encoding="utf-8")
        self.assertNotIn("answers", public)
        self.assertEqual(set(self.key()), set(audit.BLIND_QUESTIONS))
        for qid, letter in self.key().items():
            options = next(q for q in quiz["questions"] if q["id"] == qid)["options"]
            self.assertEqual(options[letter], f"{qid} の正解")

    def test_option_order_is_deterministic_for_a_nonce(self):
        first = self.generate()
        second = self.generate()
        self.assertEqual(first, second)
        other = audit.generate_blind_quiz(self.topic, spec=blind_spec(), nonce="ffeeddccbbaa9988", now=NOW)
        self.assertNotEqual(other["questions"], first["questions"])

    def test_invalid_specs_are_rejected(self):
        spec = blind_spec()
        broken = {**spec, "q1_thesis": {**spec["q1_thesis"], "distractors": ["a", "b"]}}
        with self.assertRaises(ValueError):
            audit.generate_blind_quiz(self.topic, spec=broken)
        dup = {**spec, "q2_conditions": {**spec["q2_conditions"], "distractors": ["x", "x", "y"]}}
        with self.assertRaises(ValueError):
            audit.generate_blind_quiz(self.topic, spec=dup)
        with self.assertRaises(ValueError):
            audit.generate_blind_quiz(self.topic, spec={k: v for k, v in spec.items() if k != "q4_collapse"})
        with self.assertRaises(ValueError):
            audit.generate_blind_quiz(self.topic, spec=[])

    def test_three_of_four_with_the_thesis_right_passes(self):
        self.generate()
        result = audit.grade_blind_quiz(self.topic, self.answers(wrong=("q4_collapse",)), now=NOW)
        self.assertEqual((result["status"], result["passed"], result["correct_count"]), ("passed", True, 3))

    def test_three_of_four_with_the_thesis_wrong_fails(self):
        self.generate()
        result = audit.grade_blind_quiz(self.topic, self.answers(wrong=("q1_thesis",)), now=NOW)
        self.assertEqual((result["status"], result["passed"], result["correct_count"]), ("retry_required", False, 3))
        self.assertFalse(result["thesis_correct"])

    def test_two_of_four_fails(self):
        self.generate()
        result = audit.grade_blind_quiz(self.topic, self.answers(wrong=("q3_rival", "q4_collapse")))
        self.assertFalse(result["passed"])

    def test_retries_stop_after_the_limit_with_a_disclosure_label(self):
        self.generate()
        bad = self.answers(wrong=("q1_thesis",))
        first = audit.grade_blind_quiz(self.topic, bad, attempt=1, now=NOW)
        self.revise("再執筆その 1")
        second = audit.grade_blind_quiz(self.topic, bad, attempt=2, now=NOW)
        self.revise("再執筆その 2")
        third = audit.grade_blind_quiz(self.topic, bad, attempt=3, now=NOW)
        self.assertEqual([first["status"], second["status"], third["status"]],
                         ["retry_required", "retry_required", "failed_after_retries"])
        self.assertEqual(third["disclosure_label"], "盲検不合格")
        self.assertIsNone(first["disclosure_label"])
        self.assertEqual(audit.MAX_BLIND_RETRIES, 2)

    def test_jumping_straight_to_the_last_attempt_is_rejected(self):
        """初回に 3 回目と名乗って、再執筆を飛ばして上限の状態（盲検不合格の開示つき出力）へ進めない。"""
        self.generate()
        with self.assertRaisesRegex(ValueError, "attempt は 1"):
            audit.grade_blind_quiz(self.topic, self.answers(wrong=("q1_thesis",)), attempt=3)
        self.assertFalse((self.ledger_dir / audit.BLIND_RESULT_FILE).exists())
        audit.grade_blind_quiz(self.topic, self.answers(wrong=("q1_thesis",)), attempt=1)
        self.revise("再執筆")
        with self.assertRaisesRegex(ValueError, "attempt は 2"):
            audit.grade_blind_quiz(self.topic, self.answers(wrong=("q1_thesis",)), attempt=3)

    def test_passing_on_a_revision_is_a_pass(self):
        self.generate()
        audit.grade_blind_quiz(self.topic, self.answers(wrong=("q1_thesis",)), attempt=1)
        self.revise("再執筆")
        result = audit.grade_blind_quiz(self.topic, self.answers(), attempt=2)
        self.assertEqual(result["status"], "passed")

    def test_a_retry_without_rewriting_the_article_is_rejected(self):
        self.generate()
        audit.grade_blind_quiz(self.topic, self.answers(wrong=("q1_thesis",)), attempt=1)
        with self.assertRaisesRegex(ValueError, "原稿が直前の試行と同じ"):
            audit.grade_blind_quiz(self.topic, self.answers(), attempt=2)  # 同じ原稿のまま答えだけ替えて回す
        self.assertEqual(self.read_json(audit.BLIND_RESULT_FILE)["status"], "retry_required")

    def test_the_graded_article_hash_is_recorded_and_an_explicit_article_path_is_used(self):
        self.generate()
        result = audit.grade_blind_quiz(self.topic, self.answers(), now=NOW)
        self.assertEqual(result["article_sha256"], hashlib.sha256((self.topic / "article.md").read_bytes()).hexdigest())
        other = self.topic / "other.md"
        other.write_text("別の原稿\n", encoding="utf-8")
        again = audit.grade_blind_quiz(self.topic, self.answers(), article_path=Path("other.md"), now=NOW)
        self.assertEqual(again["article_sha256"], hashlib.sha256(other.read_bytes()).hexdigest())
        (self.topic / "article.md").unlink()
        self.assertIsNone(audit.grade_blind_quiz(self.topic, self.answers(), now=NOW)["article_sha256"])

    def test_attempts_cannot_be_reset_to_avoid_the_limit(self):
        self.generate()
        for bad in (0, 4, "1", None):
            with self.assertRaises(ValueError):
                audit.grade_blind_quiz(self.topic, self.answers(), attempt=bad)
        audit.grade_blind_quiz(self.topic, self.answers(wrong=("q1_thesis",)), attempt=1)
        with self.assertRaises(ValueError):
            audit.grade_blind_quiz(self.topic, self.answers(wrong=("q1_thesis",)), attempt=1)

    def test_answers_are_validated_and_a_quiz_is_required(self):
        with self.assertRaises(ValueError):
            audit.grade_blind_quiz(self.topic, {"q1_thesis": "A"})
        self.generate()
        with self.assertRaises(ValueError):
            audit.grade_blind_quiz(self.topic, {**self.answers(), "q1_thesis": "E"})
        self.assertEqual(audit.BLIND_QUESTIONS, ("q1_thesis", "q2_conditions", "q3_rival", "q4_collapse"))


# ---------------------------------------------------------------------------
# 6. 反証課題（open_tests）
# ---------------------------------------------------------------------------

class OpenTestHelpers:
    """反証課題の登録と、外因の根拠のサンプル。OpenTestTests と ClosureTests が使う。"""

    def register(self, test_id: str = "T1", **kwargs) -> dict:
        args = {"description": "別の計測で再現するか", "priority": "high", "dependent_claims": ["遅延は 42 ms まで下がった"],
                "target_urls": ["https://example.com/gone"], "now": NOW}
        return audit.register_open_test(self.topic, test_id=test_id, **{**args, **kwargs})

    def blocked_proof(self) -> dict:
        return {"fetch_fail_urls": ["https://example.com/gone"]}


class OpenTestTests(OpenTestHelpers, TopicCase):
    def test_states_priorities_and_registration(self):
        self.assertEqual(audit.OPEN_TEST_STATES, ("open", "resolved", "externally_blocked", "budget_exhausted"))
        self.assertEqual(audit.OPEN_TEST_PRIORITIES, ("high", "medium", "low"))
        record = self.register()
        self.assertEqual((record["status"], record["priority"]), ("open", "high"))
        with self.assertRaises(ValueError):
            self.register()
        with self.assertRaises(ValueError):
            self.register("../bad")
        with self.assertRaises(ValueError):
            self.register("T2", priority="urgent")

    def test_priority_cannot_be_lowered_through_the_api(self):
        self.register()
        with self.assertRaises(ValueError):
            audit.update_open_test(self.topic, "T1", status="open", priority="low")
        self.register("T2", priority="low")
        raised = audit.update_open_test(self.topic, "T2", status="open", priority="high", now=NOW)
        self.assertEqual(raised["priority"], "high")
        with self.assertRaises(ValueError):
            audit.update_open_test(self.topic, "T2", status="open", priority="medium")

    def test_resolved_needs_active_facts_or_verified_experiments(self):
        self.register()
        for bad in (None, [], ["F99"], ["X1"], ["nope"]):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    audit.update_open_test(self.topic, "T1", status="resolved", resolved_fids=bad)
        experiment.run_t0(self.topic, expr="x", inputs=INPUT_X, now=NOW)
        record = audit.update_open_test(self.topic, "T1", status="resolved", resolved_fids=["F4", "X1"], now=NOW)
        self.assertEqual(record["status"], "resolved")
        with self.assertRaises(ValueError):
            audit.update_open_test(self.topic, "T1", status="open")

    def test_externally_blocked_without_proof_is_rejected(self):
        self.register()
        for proof in (None, {}, {"note": "つながらない"}, {"fetch_fail_urls": []},
                      {"fetch_fail_urls": ["https://example.com/never-fetched"]},
                      {"fetch_fail_urls": ["https://example.com/a"]}, {"search_attempts": []}, {"bogus": 1}):
            with self.subTest(proof=proof):
                with self.assertRaises(ValueError):
                    audit.update_open_test(self.topic, "T1", status="externally_blocked", proof=proof)
        self.assertEqual(self.read_json("open-tests-registry.json")["registered"], {"T1": "high"})

    def test_externally_blocked_with_a_fetch_fail_record_is_accepted(self):
        self.register()
        record = audit.update_open_test(self.topic, "T1", status="externally_blocked", proof=self.blocked_proof(),
                                        now=NOW)
        self.assertEqual(record["status"], "externally_blocked")

    def test_fail_proof_is_refused_once_the_url_was_saved_later(self):
        self.register()
        self.write_fetch_log([
            {"status": "OK", "at": NOW, "name": "gone", "url": "https://example.com/gone", "file": "a.md"},
            {"status": "OK", "at": NOW, "name": "a", "url": "https://example.com/a", "file": "a.md"}])
        with self.assertRaises(ValueError):
            audit.update_open_test(self.topic, "T1", status="externally_blocked", proof=self.blocked_proof())

    def test_two_route_zero_grounded_search_records_are_accepted(self):
        self.register()
        self.write_queries({"query": "q1", "route": "web", "hits": []},
                           {"query": "q2", "route": "arxiv", "hits": [{"url": "https://example.com/nothing"}]})
        proof = {"search_attempts": [{"source": "queries", "query": "q1", "route": "web"},
                                     {"source": "queries", "query": "q2", "route": "arxiv"}]}
        record = audit.update_open_test(self.topic, "T1", status="externally_blocked", proof=proof, now=NOW)
        self.assertEqual(record["status"], "externally_blocked")

    def test_search_proof_may_omit_the_source_and_the_route_comes_from_the_record(self):
        self.register()
        self.write_queries({"query": "q1", "route": "web", "hits": []}, {"query": "q2", "route": "arxiv", "hits": []})
        proof = {"search_attempts": [{"query": "q1"}, {"query": "q2", "route": "arxiv"}]}
        self.assertEqual(audit.update_open_test(self.topic, "T1", status="externally_blocked", proof=proof,
                                                now=NOW)["status"], "externally_blocked")

    def test_one_record_cannot_be_counted_as_two_routes(self):
        self.register()
        self.write_queries({"query": "q1", "hits": []}, {"query": "q2", "route": "web", "hits": []})
        forged = {"search_attempts": [{"query": "q1", "route": "web"}, {"query": "q1", "route": "arxiv"}]}
        routeless = {"search_attempts": [{"query": "q1", "route": "web"}, {"query": "q2", "route": "arxiv"}]}
        twice = {"search_attempts": [{"query": "q2", "route": "web"}, {"query": "q2", "route": "web"}]}
        for label, proof in (("forged", forged), ("routeless", routeless), ("twice", twice)):
            with self.subTest(label=label):
                with self.assertRaises(ValueError):
                    audit.update_open_test(self.topic, "T1", status="externally_blocked", proof=proof)

    def test_search_proof_needs_two_distinct_routes_and_real_zero_grounded_records(self):
        self.register()
        self.write_queries({"query": "q1", "route": "web", "hits": []}, {"query": "q2", "route": "web", "hits": []},
                           {"query": "q3", "route": "arxiv", "hits": [{"url": "https://example.com/a"}]})
        cases = {
            "same route twice": [{"source": "queries", "query": "q1", "route": "web"},
                                 {"source": "queries", "query": "q2", "route": "WEB"}],
            "grounded hit": [{"source": "queries", "query": "q1", "route": "web"},
                             {"source": "queries", "query": "q3", "route": "arxiv"}],
            "missing record": [{"source": "queries", "query": "q1", "route": "web"},
                               {"source": "queries", "query": "nope", "route": "arxiv"}],
            "only one": [{"source": "queries", "query": "q1", "route": "web"}],
            "unknown source": [{"source": "memory"}, {"source": "memory"}]}
        for label, attempts in cases.items():
            with self.subTest(label=label):
                with self.assertRaises(ValueError):
                    audit.update_open_test(self.topic, "T1", status="externally_blocked",
                                           proof={"search_attempts": attempts})

    def test_frontier_nodes_can_prove_two_routes_of_empty_searches(self):
        self.register()
        frontier.init_frontier(self.topic, QUESTION, gear=2, now=NOW, roots=[
            {"node_id": "N1", "route": "web", "lang": "en", "target_aspect": "overview"},
            {"node_id": "N2", "route": "arxiv", "lang": "en", "target_aspect": "overview"}])
        proof = {"search_attempts": [{"source": "frontier", "node_id": "N1"}, {"source": "frontier", "node_id": "N2"}]}
        with self.assertRaises(ValueError):
            audit.update_open_test(self.topic, "T1", status="externally_blocked", proof=proof)
        state = frontier.load_frontier(self.topic)
        for node in state["nodes"].values():
            node["attempts_count"] = 1
        frontier.save_frontier(self.topic, state)
        record = audit.update_open_test(self.topic, "T1", status="externally_blocked", proof=proof, now=NOW)
        self.assertEqual(record["status"], "externally_blocked")
        state["nodes"]["N2"]["outcome_counts"]["grounded"] = 1
        frontier.save_frontier(self.topic, state)
        self.assertIn("open_test_proof_invalid", self.hard_codes(audit.evaluate_closure(self.topic, gear=3)))

    def test_budget_exhausted_needs_the_frontier_budget_to_be_really_spent(self):
        self.register()
        proof = {"frontier_budget_exhausted": True}
        with self.assertRaises(ValueError):
            audit.update_open_test(self.topic, "T1", status="budget_exhausted", proof=proof)
        frontier.init_frontier(self.topic, QUESTION, gear=1, now=NOW)
        with self.assertRaises(ValueError):
            audit.update_open_test(self.topic, "T1", status="budget_exhausted", proof=proof)
        state = frontier.load_frontier(self.topic)
        next(iter(state["nodes"].values()))["attempts_count"] = state["budget"]["max_workers"]
        frontier.save_frontier(self.topic, state)
        self.assertEqual(audit.update_open_test(self.topic, "T1", status="budget_exhausted", proof=proof,
                                                now=NOW)["status"], "budget_exhausted")
        with self.assertRaises(ValueError):
            audit.update_open_test(self.topic, "T1", status="budget_exhausted", proof={"note": "予算切れ"})

    def test_unknown_tests_and_states_are_rejected(self):
        with self.assertRaises(ValueError):
            audit.update_open_test(self.topic, "T9", status="open")
        self.register()
        with self.assertRaises(ValueError):
            audit.update_open_test(self.topic, "T1", status="closed")

    def test_ids_of_removed_tests_are_not_reused(self):
        self.register()
        (self.ledger_dir / audit.OPEN_TESTS_FILE).write_text("", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.register()


# ---------------------------------------------------------------------------
# 7. 最終の終了契約
# ---------------------------------------------------------------------------

class ClosureTests(OpenTestHelpers, TopicCase):
    def verdict(self, gear: int = 3) -> dict:
        return audit.evaluate_closure(self.topic, gear=gear)

    def audited(self, tier: str = "subagent", concerns: list | None = None, *, blind: bool = True) -> dict:
        """Gear 3 の閉包は盲検の合格が必要。原稿が確定してから、先に盲検、次に監査の順で受ける。"""
        if blind:
            self.pass_blind()
        return super().audited(tier=tier, concerns=concerns)

    def test_clean_audited_topic_passes_with_no_disclosure(self):
        self.audited(tier="subagent")
        report = self.verdict()
        self.assertEqual((report["verdict"], report["exit_code"], report["disclosure_count"]), ("PASS", 0, 0))
        self.assertEqual(report["assurance_tier"], "subagent")
        self.assertEqual(report["assurance_label"], "同一ハーネス別コンテキスト監査")
        self.assertEqual(report["threat_model"], audit.THREAT_MODEL)
        for key in ("verdict", "exit_code", "assurance_tier", "assurance_label", "threat_model", "disclosure_count",
                    "disclosures", "downgraded_claims", "handoff_urls", "hard_errors", "warnings"):
            self.assertIn(key, report)

    def test_self_audit_is_disclosed_but_still_exits_zero(self):
        self.audited(tier="self")
        report = self.verdict()
        self.assertEqual((report["verdict"], report["exit_code"]), ("PASS_WITH_DISCLOSURE", 0))
        self.assertIn("自己点検（独立監査済みではない）", [d["message"] for d in report["disclosures"]])

    def test_gear_three_without_a_receipt_is_a_hard_error_but_gear_one_is_not(self):
        report = self.verdict(gear=3)
        self.assertEqual((report["verdict"], report["exit_code"]), ("HARD_ERROR", 1))
        self.assertIn("audit_receipt_missing", self.hard_codes(report))
        self.assertEqual(self.verdict(gear=1)["verdict"], "PASS")
        with self.assertRaises(ValueError):
            self.verdict(gear=4)

    def test_editing_the_article_after_the_audit_is_a_hard_error(self):
        self.audited()
        self.write_article(ARTICLE + "\n追記: 遅延は 42 ms だった[^F2]。\n")
        report = self.verdict()
        self.assertEqual(report["verdict"], "HARD_ERROR")
        self.assertIn("bundle_hash_mismatch", self.hard_codes(report))

    def test_editing_the_ledger_after_the_audit_is_a_hard_error(self):
        self.audited()
        ledger.add_fact(self.topic, file="a.md", line=3, text="Throughput rose by 30%", now=NOW)
        self.assertIn("bundle_hash_mismatch", self.hard_codes(self.verdict()))

    def test_a_regenerated_pack_invalidates_the_old_receipt(self):
        self.audited()
        audit.create_audit_pack(self.topic, nonce="ffeeddccbbaa9988", now=NOW)
        self.assertIn("nonce_mismatch", self.hard_codes(self.verdict()))

    def test_a_hand_edited_receipt_cannot_hide_a_missed_planted_error(self):
        self.audited()
        receipt = self.read_json(audit.RECEIPT_FILE)
        receipt["detected_planted_ids"] = []
        (self.ledger_dir / audit.RECEIPT_FILE).write_text(json.dumps(receipt), encoding="utf-8")
        self.assertIn("planted_error_missed", self.hard_codes(self.verdict()))

    def test_a_receipt_without_a_pack_is_a_hard_error(self):
        self.audited()
        (self.ledger_dir / audit.PACK_FILE).unlink()
        self.assertIn("audit_pack_missing", self.hard_codes(self.verdict()))

    def test_open_concern_is_a_hard_error(self):
        concern = {"id": "C1", "summary": "出典が弱い", "resolution": "open", "round": 2}
        self.audited(concerns=[concern])
        report = self.verdict()
        self.assertEqual((report["verdict"], report["exit_code"]), ("HARD_ERROR", 1))
        self.assertIn("audit_concern_open", self.hard_codes(report))

    def test_unverifiable_concern_downgrades_only_its_claims(self):
        concern = {"id": "C1", "summary": "一次を確認できない", "resolution": "unverifiable", "round": 2,
                   "affected_claims": ["遅延は 42 ms まで下がった"]}
        self.audited(concerns=[concern, {"id": "C2", "summary": "近似", "resolution": "accepted", "round": 1}])
        report = self.verdict()
        self.assertEqual((report["verdict"], report["exit_code"]), ("PASS_WITH_DISCLOSURE", 0))
        self.assertEqual([d["claim"] for d in report["downgraded_claims"]], ["遅延は 42 ms まで下がった"])
        self.assertEqual(report["downgraded_claims"][0]["label"], "未解決／判定不能")
        kinds = {d["kind"] for d in report["disclosures"]}
        self.assertEqual(kinds, {"concern_unverifiable", "concern_accepted"})

    def test_resolved_and_rebutted_concerns_pass_cleanly(self):
        concerns = [{"id": "C1", "summary": "a", "resolution": "resolved", "round": 1},
                    {"id": "C2", "summary": "b", "resolution": "rebutted", "round": 2}]
        self.audited(concerns=concerns)
        self.assertEqual(self.verdict()["verdict"], "PASS")

    def test_open_high_priority_test_is_a_hard_error(self):
        self.audited()
        self.register()
        report = self.verdict()
        self.assertEqual((report["verdict"], report["exit_code"]), ("HARD_ERROR", 1))
        self.assertIn("open_test_unresolved", self.hard_codes(report))

    def test_open_medium_priority_test_is_only_a_warning(self):
        self.audited()
        self.register(priority="medium")
        report = self.verdict()
        self.assertEqual(report["verdict"], "PASS")
        self.assertTrue(any("T1" in w for w in report["warnings"]))

    def test_resolved_high_priority_test_passes(self):
        self.audited()
        self.register()
        audit.update_open_test(self.topic, "T1", status="resolved", resolved_fids=["F4"], now=NOW)
        self.assertEqual(self.verdict()["verdict"], "PASS")

    def test_proof_backed_external_block_passes_with_disclosure_and_scoped_downgrade(self):
        self.audited()
        self.register(dependent_claims=["遅延は 42 ms まで下がった"])
        audit.update_open_test(self.topic, "T1", status="externally_blocked", proof=self.blocked_proof(), now=NOW)
        report = self.verdict()
        self.assertEqual((report["verdict"], report["exit_code"]), ("PASS_WITH_DISCLOSURE", 0))
        self.assertEqual([d["claim"] for d in report["downgraded_claims"]], ["遅延は 42 ms まで下がった"])
        self.assertNotIn("メモリは 2.5 GiB", [d["claim"] for d in report["downgraded_claims"]])
        self.assertEqual(report["handoff_urls"], ["https://example.com/gone"])
        self.assertEqual(report["disclosures"][0]["kind"], "externally_blocked")
        self.assertEqual(report["hard_errors"], [])

    def test_budget_exhausted_with_proof_passes_with_disclosure(self):
        self.audited()
        self.register()
        frontier.init_frontier(self.topic, QUESTION, gear=1, now=NOW)
        state = frontier.load_frontier(self.topic)
        next(iter(state["nodes"].values()))["attempts_count"] = state["budget"]["max_workers"]
        frontier.save_frontier(self.topic, state)
        audit.update_open_test(self.topic, "T1", status="budget_exhausted",
                               proof={"frontier_budget_exhausted": True}, now=NOW)
        report = self.verdict()
        self.assertEqual(report["verdict"], "PASS_WITH_DISCLOSURE")
        self.assertEqual([d["claim"] for d in report["downgraded_claims"]], ["遅延は 42 ms まで下がった"])

    def rewrite_tests(self, mutate) -> None:
        records = experiment.read_jsonl_records(self.topic, audit.OPEN_TESTS_FILE)
        experiment.write_jsonl_records(self.topic, audit.OPEN_TESTS_FILE, mutate(records))

    def test_hand_edited_external_block_without_proof_is_a_hard_error(self):
        self.audited()
        self.register()
        self.rewrite_tests(lambda rs: [{**r, "status": "externally_blocked", "proof": None} for r in rs])
        report = self.verdict()
        self.assertEqual(report["verdict"], "HARD_ERROR")
        self.assertIn("open_test_proof_invalid", self.hard_codes(report))

    def test_deleting_a_high_priority_test_is_a_hard_error(self):
        self.audited()
        self.register()
        self.rewrite_tests(lambda rs: [])
        self.assertIn("open_test_deleted", self.hard_codes(self.verdict()))

    def test_downgrading_a_high_priority_test_by_hand_is_a_hard_error(self):
        self.audited()
        self.register()
        self.rewrite_tests(lambda rs: [{**r, "priority": "low"} for r in rs])
        self.assertIn("open_test_downgraded", self.hard_codes(self.verdict()))

    def test_a_proof_that_no_longer_holds_is_a_hard_error(self):
        self.audited()
        self.register()
        audit.update_open_test(self.topic, "T1", status="externally_blocked", proof=self.blocked_proof(), now=NOW)
        self.write_fetch_log([{"status": "OK", "at": NOW, "name": "a", "url": "https://example.com/a",
                               "file": "a.md", "published": "2026-01-01"},
                              {"status": "OK", "at": NOW, "name": "b", "url": "https://example.org/b",
                               "file": "b.md", "published": "2026-02-01"},
                              {"status": "OK", "at": NOW, "name": "c", "url": "https://example.net/mirror",
                               "file": "c.md", "origin": "https://example.com/unsaved-original"}])
        self.assertIn("open_test_proof_invalid", self.hard_codes(self.verdict()))

    def test_a_missing_article_is_a_hard_error_not_an_exception(self):
        (self.topic / "article.md").unlink()
        report = self.verdict()
        self.assertEqual((report["verdict"], report["exit_code"]), ("HARD_ERROR", 1))
        self.assertIn("unreadable", self.hard_codes(report))

    def test_article_violations_are_hard_errors(self):
        self.audited()
        self.write_article(ARTICLE + "\n遅延は 99 ms だった。\n")
        report = self.verdict()
        self.assertIn("article", self.hard_codes(report))

    def test_experiment_violations_are_hard_errors(self):
        self.audited()
        experiment.run_t0(self.topic, expr="x", inputs=INPUT_X, now=NOW)
        records = experiment.read_jsonl_records(self.topic, experiment.EXPERIMENTS_FILE)
        records[0]["counts_as_independent_origin"] = True
        experiment.write_jsonl_records(self.topic, experiment.EXPERIMENTS_FILE, records)
        self.assertIn("experiment", self.hard_codes(self.verdict()))

    def test_blind_states_in_the_closure(self):
        audit.generate_blind_quiz(self.topic, spec=blind_spec(), nonce=NONCE, now=NOW)
        key = self.read_json(audit.BLIND_KEY_FILE)["answers"]
        wrong = {**key, "q1_thesis": next(c for c in "ABCD" if c != key["q1_thesis"])}
        audit.grade_blind_quiz(self.topic, wrong, attempt=1, now=NOW)
        self.assertIn("blind_retry_required", self.hard_codes(self.verdict()))
        self.revise("再執筆その 1")
        audit.grade_blind_quiz(self.topic, wrong, attempt=2, now=NOW)
        self.revise("再執筆その 2")
        audit.grade_blind_quiz(self.topic, wrong, attempt=3, now=NOW)
        self.audited(blind=False)  # 最後の再執筆のあとの原稿を監査する（採点後の原稿の変更は、別の試験で見る）
        report = self.verdict()
        self.assertEqual((report["verdict"], report["exit_code"]), ("PASS_WITH_DISCLOSURE", 0))
        self.assertIn("盲検不合格", [d["message"] for d in report["disclosures"]])

    def test_a_passed_blind_result_is_regraded_not_trusted(self):
        self.audited(blind=False)
        audit.generate_blind_quiz(self.topic, spec=blind_spec(), nonce=NONCE, now=NOW)
        key = self.read_json(audit.BLIND_KEY_FILE)["answers"]
        audit.grade_blind_quiz(self.topic, key, attempt=1, now=NOW)
        self.assertEqual(self.verdict()["verdict"], "PASS")
        result = self.read_json(audit.BLIND_RESULT_FILE)
        result["answers"]["q1_thesis"] = next(c for c in "ABCD" if c != key["q1_thesis"])
        (self.ledger_dir / audit.BLIND_RESULT_FILE).write_text(json.dumps(result), encoding="utf-8")
        self.assertIn("blind_result_tampered", self.hard_codes(self.verdict()))

    def test_a_blind_result_for_an_old_quiz_is_stale(self):
        self.audited(blind=False)
        audit.generate_blind_quiz(self.topic, spec=blind_spec(), nonce=NONCE, now=NOW)
        audit.grade_blind_quiz(self.topic, self.read_json(audit.BLIND_KEY_FILE)["answers"], attempt=1, now=NOW)
        audit.generate_blind_quiz(self.topic, spec=blind_spec(), nonce="ffeeddccbbaa9988", now=NOW)
        self.assertIn("blind_result_stale", self.hard_codes(self.verdict()))

    def test_premise_audit_states_in_the_closure(self):
        self.audited()
        audit.run_premise_audit(self.topic, question_quote="遅延", refuting_fids=["F2"], round_completed=1,
                                interactive=True, user_approved=False, now=NOW)
        pending = self.verdict()  # ユーザーの承認待ちのまま閉じない
        self.assertEqual((pending["verdict"], pending["exit_code"]), ("HARD_ERROR", 1))
        self.assertIn("premise_pending_approval", self.hard_codes(pending))
        record = audit.run_premise_audit(self.topic, question_quote="遅延", refuting_fids=["F2"], round_completed=1,
                                         interactive=False, now=NOW)
        self.open_with_stamp(record)  # 発動した前提監査は、冒頭第 1 節の引用と刻印まで検証される
        self.audited()
        self.assertEqual(self.verdict()["verdict"], "PASS")
        ledger.tombstone_fact(self.topic, "F2", reason="撤回", now=NOW)
        self.write_article((record["opening_stamp"] + "\n\n" + ARTICLE).replace("遅延は 42 ms まで下がった[^F2]。", ""))
        self.assertIn("premise_refutation_invalid", self.hard_codes(self.verdict()))

    def test_premise_question_rewrite_and_missing_stamp_are_hard_errors(self):
        self.audited()
        audit.run_premise_audit(self.topic, question_quote="遅延", refuting_fids=["F2"], round_completed=1,
                                interactive=False, now=NOW)
        record = self.read_json(audit.PREMISE_FILE)
        record.update(original_question="別の問い", opening_stamp=None)
        (self.ledger_dir / audit.PREMISE_FILE).write_text(json.dumps(record), encoding="utf-8")
        codes = self.hard_codes(self.verdict())
        self.assertTrue({"premise_question_rewritten", "premise_stamp_missing"} <= codes)

    def prepare_every_file(self) -> None:
        """閉じる検査が読む台帳のファイルを、すべて作っておく。"""
        experiment.run_t0(self.topic, expr="x", inputs=INPUT_X, now=NOW)  # 監査の束に実験の記録も入るため、監査より先に作る
        record = audit.run_premise_audit(self.topic, question_quote="遅延", refuting_fids=["F2"], round_completed=1,
                                         interactive=False, now=NOW)
        self.open_with_stamp(record)  # 刻印を入れた原稿に対して、盲検と監査を受ける
        self.audited()  # 盲検の合格を含む
        self.register(priority="medium")

    def test_a_broken_file_always_yields_a_verdict_never_an_exception(self):
        self.prepare_every_file()
        self.assertEqual(self.verdict()["verdict"], "PASS")
        must_fail = {"facts.jsonl", "meta.json", audit.RECEIPT_FILE, audit.PACK_FILE, audit.SECRET_FILE,
                     experiment.EXPERIMENTS_FILE, audit.OPEN_TESTS_FILE, audit.OPEN_TESTS_REGISTRY_FILE,
                     audit.BLIND_RESULT_FILE, audit.BLIND_KEY_FILE, audit.PREMISE_FILE}
        for name in sorted(path.name for path in self.ledger_dir.iterdir()):
            original = (self.ledger_dir / name).read_bytes()
            for garbage in ("{ broken\n", "[1, 2]\n", "null\n"):
                (self.ledger_dir / name).write_text(garbage, encoding="utf-8")
                with self.subTest(file=name, garbage=garbage.strip()):
                    report = self.verdict()
                    self.assertIn(report["exit_code"], (0, 1))
                    self.assertEqual(report["verdict"] == "HARD_ERROR", report["exit_code"] == 1)
                    if name in must_fail and garbage != "null\n":
                        self.assertEqual(report["verdict"], "HARD_ERROR", name)
            (self.ledger_dir / name).write_bytes(original)
        self.assertEqual(self.verdict()["verdict"], "PASS")

    def test_records_missing_their_fields_yield_a_verdict_too(self):
        self.audited()
        self.register(priority="medium")
        mutations = {
            "no test_id": lambda r: {k: v for k, v in r.items() if k != "test_id"},
            "no description": lambda r: {k: v for k, v in r.items() if k != "description"},
            "bad priority": lambda r: {**r, "priority": "urgent"},
            "no status": lambda r: {k: v for k, v in r.items() if k != "status"},
            "string claims": lambda r: {**r, "dependent_claims": "結論", "status": "externally_blocked",
                                        "proof": {"fetch_fail_urls": ["https://example.com/gone"]}}}
        original = experiment.read_jsonl_records(self.topic, audit.OPEN_TESTS_FILE)
        for label, mutate in mutations.items():
            experiment.write_jsonl_records(self.topic, audit.OPEN_TESTS_FILE, [mutate(r) for r in original])
            with self.subTest(label=label):
                self.assertIn(self.verdict()["exit_code"], (0, 1))
        (self.ledger_dir / audit.OPEN_TESTS_REGISTRY_FILE).write_text(json.dumps({"schema_version": 1}), encoding="utf-8")
        self.assertEqual(self.verdict()["verdict"], "HARD_ERROR")

    def test_a_receipt_listing_every_item_is_rejected_by_the_closure_too(self):
        pack = self.audited()
        receipt = self.read_json(audit.RECEIPT_FILE)
        receipt["detected_planted_ids"] = [item["id"] for item in pack["review_copy"]["items"]]
        (self.ledger_dir / audit.RECEIPT_FILE).write_text(json.dumps(receipt), encoding="utf-8")
        self.assertIn("too_many_detections", self.hard_codes(self.verdict()))

    def test_handoffs_from_the_frontier_are_disclosed_with_urls(self):
        self.audited()
        frontier.init_frontier(self.topic, QUESTION, gear=1, now=NOW)
        state = frontier.load_frontier(self.topic)
        state["handoffs"] = [
            {"url": "https://example.com/paywalled", "url_key": "https://example.com/paywalled", "kind": "walled",
             "needs": "user", "node_id": "R1", "seq": 1, "reason": "壁"},
            {"url": "https://example.com/scan", "url_key": "https://example.com/scan", "kind": "image_locked",
             "needs": "vision", "node_id": "R1", "seq": 1, "reason": "画像"}]
        frontier.save_frontier(self.topic, state)
        report = self.verdict()
        self.assertEqual(report["verdict"], "PASS_WITH_DISCLOSURE")
        self.assertEqual(report["handoff_urls"], ["https://example.com/paywalled", "https://example.com/scan"])
        self.assertEqual(report["disclosures"][0]["count"], 2)

    def test_citation_disclosures_cover_only_cited_facts(self):
        self.audited()
        self.assertEqual(self.verdict()["disclosure_count"], 0)
        # F5 は未裏取りの二次で、公開日も無い。引用していないうちは開示しない
        self.write_article(ARTICLE + "\n別の資料では 7.5 GiB だった[^F5]。\n")
        pack = self.make_pack()
        audit.verify_audit_response(self.topic, self.response(pack), now=NOW)
        kinds = {d["kind"]: d["count"] for d in self.verdict()["disclosures"]}
        self.assertEqual(kinds, {"unverified_secondary": 1, "unknown_date": 1})

    def test_single_origin_claims_are_disclosed(self):
        ledger.tombstone_fact(self.topic, "F1", reason="再登録", now=NOW)
        ledger.add_fact(self.topic, file="a.md", line=1, text="The cache uses 2.5 GiB of memory", claim="メモリは 2.5 GiB",
                        now=NOW)
        self.write_article(ARTICLE.replace("[^F1]", "[^F7]"))
        pack = self.make_pack()
        audit.verify_audit_response(self.topic, self.response(pack), now=NOW)
        report = self.verdict()
        self.assertEqual({d["kind"]: d["count"] for d in report["disclosures"]}, {"single_origin": 1})


# ---------------------------------------------------------------------------
# 8. コマンドラインと配布の条件
# ---------------------------------------------------------------------------

class CommandLineTests(TopicCase):
    def test_experiment_cli_flow_and_exit_codes(self):
        topic = str(self.topic)
        inputs = json.dumps(INPUT_X)
        refused = run_script("experiment.py", "run-t1", topic, "--code", "RESULT = INPUTS['x']", "--inputs", inputs)
        self.assertEqual(refused.returncode, 3, refused.stderr)
        self.assertEqual(json.loads(refused.stdout)["status"], "approval_required")
        self.assertEqual(run_script("experiment.py", "approve", topic, "--by", "reviewer").returncode, 0)
        ran = run_script("experiment.py", "run-t1", topic, "--code", "RESULT = INPUTS['x']", "--inputs", inputs)
        self.assertEqual(ran.returncode, 0, ran.stderr)
        self.assertEqual(json.loads(ran.stdout)["record"]["tier"], "T1")
        t0 = run_script("experiment.py", "run-t0", topic, "--expr", "x * GIB", "--inputs", inputs)
        self.assertEqual(t0.returncode, 0, t0.stderr)
        unavailable = run_script("experiment.py", "run-t2", topic, "--code", "RESULT = INPUTS['x']", "--inputs", inputs)
        self.assertEqual(unavailable.returncode, 4)
        self.assertEqual(json.loads(unavailable.stdout)["status"], "capability_unavailable")
        invalid = run_script("experiment.py", "run-t1", topic, "--code", "x = 42.5", "--inputs", inputs)
        self.assertEqual(invalid.returncode, 1)
        self.assertEqual(run_script("experiment.py", "verify", topic).returncode, 0)
        self.assertEqual(run_script("experiment.py", "run-t1", topic).returncode, 2)
        self.assertEqual(run_script("experiment.py", "--abbr").returncode, 2)

    def test_audit_cli_pack_verify_and_verdict_exit_codes(self):
        topic = str(self.topic)
        hard = run_script("audit.py", "verdict", topic, "--json")
        self.assertEqual(hard.returncode, 1, hard.stderr)
        self.assertEqual(json.loads(hard.stdout)["verdict"], "HARD_ERROR")
        self.pass_blind()
        packed = run_script("audit.py", "pack", topic, "--nonce", NONCE)
        self.assertEqual(packed.returncode, 0, packed.stderr)
        pack = json.loads(packed.stdout)
        response_file = self.topic.parent / "response.json"
        response_file.write_text(json.dumps(self.response(pack, tier="self")), encoding="utf-8")
        verified = run_script("audit.py", "verify-pack", topic, "--response-file", str(response_file))
        self.assertEqual(verified.returncode, 0, verified.stderr)
        soft = run_script("audit.py", "verdict", topic)
        self.assertEqual(soft.returncode, 0, soft.stderr)
        self.assertIn("判定: PASS_WITH_DISCLOSURE（終了コード 0）", soft.stdout)
        self.assertIn("自己点検（独立監査済みではない）", soft.stdout)
        self.assertIn("防げない脅威", soft.stdout)
        response_file.write_text(json.dumps({**self.response(pack), "nonce": "ffffffffffffffff"}), encoding="utf-8")
        rejected = run_script("audit.py", "verify-pack", topic, "--response-file", str(response_file))
        self.assertEqual(rejected.returncode, 1)
        self.assertEqual(run_script("audit.py", "verdict").returncode, 2)
        self.assertEqual(run_script("audit.py", "verdict", topic, "--gear", "x").returncode, 2)

    def test_audit_cli_open_test_blocked_by_proof_exits_zero(self):
        topic = str(self.topic)
        self.assertEqual(run_script("audit.py", "open-test", "register", topic, "--id", "T1", "--description",
                                    "再現するか", "--dependent-claim", "遅延は 42 ms まで下がった").returncode, 0)
        refused = run_script("audit.py", "open-test", "update", topic, "--id", "T1", "--status",
                             "externally_blocked", "--proof", json.dumps({"fetch_fail_urls": ["https://nope.example/x"]}))
        self.assertEqual(refused.returncode, 1)
        accepted = run_script("audit.py", "open-test", "update", topic, "--id", "T1", "--status",
                              "externally_blocked", "--proof", json.dumps({"fetch_fail_urls": ["https://example.com/gone"]}))
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        listed = run_script("audit.py", "open-test", "list", topic)
        self.assertEqual(json.loads(listed.stdout)[0]["status"], "externally_blocked")
        self.pass_blind()
        self.audited()
        verdict = run_script("audit.py", "verdict", topic, "--json")
        self.assertEqual(verdict.returncode, 0, verdict.stdout)
        self.assertEqual(json.loads(verdict.stdout)["verdict"], "PASS_WITH_DISCLOSURE")

    def test_audit_cli_premise_and_blind(self):
        topic = str(self.topic)
        premise = run_script("audit.py", "premise", topic, "--quote", "遅延", "--refuting-fid", "F2", "--round", "1",
                             "--non-interactive")
        self.assertEqual(premise.returncode, 0, premise.stderr)
        self.assertEqual(json.loads(premise.stdout)["status"], "active_non_interactive")
        bad = run_script("audit.py", "premise", topic, "--quote", "存在しない語", "--refuting-fid", "F2", "--round", "1")
        self.assertEqual(bad.returncode, 1)
        spec_file = self.topic.parent / "spec.json"
        spec_file.write_text(json.dumps(blind_spec()), encoding="utf-8")
        self.assertEqual(run_script("audit.py", "blind-generate", topic, "--spec-file", str(spec_file)).returncode, 0)
        key = self.read_json(audit.BLIND_KEY_FILE)["answers"]
        graded = run_script("audit.py", "blind-grade", topic, "--answers", json.dumps(key), "--attempt", "1")
        self.assertEqual(graded.returncode, 0, graded.stderr)
        self.assertEqual(json.loads(graded.stdout)["status"], "passed")


# ---------------------------------------------------------------------------
# Wave 2C: 異系統レビューの指摘（ゲートの多重エスケープ・資源制限・盲検・外因終了・前提監査・引き継ぎ）
# ---------------------------------------------------------------------------

class T1GateEscapeTests(unittest.TestCase):
    """T1・T2 のコードのゲートが、別名・再公開・文字列・算術で迂回されないこと。"""

    def assertRejected(self, source: str, needle: str = "") -> None:
        problems = experiment.validate_t1_code(source)
        self.assertTrue(problems, f"通ってしまった: {source!r}")
        self.assertIn(needle, " ".join(problems))

    def assertAllowed(self, source: str) -> None:
        self.assertEqual(experiment.validate_t1_code(source), [], source)

    def test_imports_of_underscore_names_and_dangerous_reexports_are_rejected(self):
        for source in ("import math as _m\nRESULT = INPUTS['x']", "from collections import _sys\nRESULT = INPUTS['x']",
                       "from json import codecs\nRESULT = INPUTS['x']", "import json as os\nRESULT = INPUTS['x']",
                       "from functools import operator\nRESULT = INPUTS['x']", "import collections._sys\nRESULT = INPUTS['x']",
                       "from statistics import sys as s\nRESULT = INPUTS['x']", "from re import _compiler\nRESULT = INPUTS['x']"):
            with self.subTest(source=source.splitlines()[0]):
                self.assertRejected(source, "取り込めない" if "from" in source or " as " in source else "import できない")

    def test_every_dangerous_module_name_is_rejected_as_an_import_and_an_attribute(self):
        self.assertEqual(len(experiment.T1_DANGEROUS_MODULES), 22)
        for name in sorted(experiment.T1_DANGEROUS_MODULES):
            with self.subTest(name=name):
                self.assertTrue(experiment.validate_t1_code(f"from json import {name}\nRESULT = INPUTS['x']"))
                self.assertRejected(f"import json\nRESULT = INPUTS['x']\nz = json.{name}", f".{name} は使えない")

    def test_underscore_and_forbidden_attributes_are_rejected(self):
        for attr in ("_private", "_sys", "__dict__") + tuple(sorted({
                "codecs", "operator", "attrgetter", "methodcaller", "open", "format", "format_map", "sys", "os",
                "builtins", "importlib", "subprocess", "io", "pathlib", "globals", "locals", "vars", "getattr", "setattr",
                "delattr", "eval", "exec", "compile", "breakpoint", "type", "mro", "subclasses"})):
            with self.subTest(attr=attr):
                self.assertRejected(f"RESULT = INPUTS['x'].{attr}", f".{attr} は使えない")
        self.assertRejected("import re\nRESULT = INPUTS['x'] if re.compile else 0", ".compile は使えない")
        self.assertRejected("RESULT = '{}'.format(INPUTS['x'])", ".format は使えない")

    def test_match_class_patterns_cannot_read_hidden_attributes(self):
        template = "match INPUTS['x']:\n    case Decimal({attr}=1):\n        RESULT = 1\n    case _:\n        RESULT = 0\n"
        for attr in ("_secret", "__class__", "mro", "format"):
            with self.subTest(attr=attr):
                self.assertRejected(template.format(attr=attr), "パターンの属性")
        self.assertAllowed(template.format(attr="real"))

    def test_strings_with_double_underscore_are_rejected(self):
        for text in ("{a.__init__.__globals__}", "__import__", "a__b", "x.__class__"):
            with self.subTest(text=text):
                self.assertRejected(f"label = {text!r}\nRESULT = INPUTS['x']", "__ を含む文字列")
        self.assertAllowed("label = 'a_b'\nRESULT = INPUTS['x']")

    def test_underscore_separated_numeric_text_and_parsed_literals_are_rejected(self):
        for source in ("RESULT = INPUTS['x'] if '_4_2' else 0", "RESULT = INPUTS['x'] if '4_2' else 0",
                       "RESULT = INPUTS['x'] if '__7' else 0"):
            with self.subTest(source=source):
                self.assertRejected(source, "数として読める文字列")
        for source in ("RESULT = int('x42'[1:])", "RESULT = float('a4'.strip('a'))", "RESULT = INPUTS['x'] + int(f'x')",
                       "from decimal import Decimal\nRESULT = Decimal('abc'[0:2])", "RESULT = float('zz' + 'y')"):
            with self.subTest(source=source):
                self.assertRejected(source, "文字列リテラル")
        for source in ("s = 'a_4_2'\nRESULT = int(s[2:]) + INPUTS['x']", "RESULT = INPUTS['x_1']",
                       "RESULT = {'run_1': INPUTS['x']}"):
            with self.subTest(source=source):
                self.assertRejected(source, "数として読める文字列")  # 英字の直後でない数字は、下線の後ろでも数と読む
        self.assertAllowed("RESULT = INPUTS['x1'] + INPUTS['x']")  # 英字に直接つく数字（x1）は識別子として通す
        self.assertAllowed("RESULT = float(INPUTS['x'])")
        self.assertAllowed("values = [INPUTS['x']]\nRESULT = int(values[0])")

    def test_code_that_never_reads_inputs_is_rejected(self):
        self.assertRejected("RESULT = 1", "INPUTS を 1 回も参照していない")
        self.assertRejected("RESULT = CONSTANTS['GIB']", "INPUTS を 1 回も参照していない")
        self.assertAllowed("RESULT = INPUTS['x']")

    def test_pure_constant_arithmetic_cannot_synthesize_numbers_outside_the_structural_set(self):
        self.assertRejected("RESULT = INPUTS['x'] * ((2 + 2) * (2 ** (2 + 1) + 2) + 2)", "42 を作っている")
        self.assertRejected("RESULT = INPUTS['x'] * (2 + 2)", "4 を作っている")
        self.assertRejected("RESULT = INPUTS['x'] * (2 << 2)", "8 を作っている")
        self.assertRejected("RESULT = INPUTS['x'] * (1 / 2)", "1/2 を作っている")
        self.assertRejected("RESULT = INPUTS['x'] * (2 ** 2 ** 2 ** 2 ** 2)", "大きすぎる")
        self.assertRejected("RESULT = INPUTS['x'] * (5 - 4)", "数値リテラル 5")  # 値が構造整数でも、5・4 の直書きは断る
        for source in ("RESULT = INPUTS['x'] * (1 + 1)", "RESULT = INPUTS['x'] * (2 - 1)", "RESULT = INPUTS['x'] * -1",
                       "RESULT = INPUTS['x'] * (0 + 2)", "RESULT = INPUTS['x'] / (1 - 1)", "RESULT = INPUTS['x'] * (1 / 0)"):
            with self.subTest(source=source):
                self.assertAllowed(source)  # 0 で割る式は、数を作らず、実行時に失敗するだけ


class ChildProcessHardeningTests(TopicCase):
    def run_child_code(self, code: str) -> dict:
        """構文木の検査を迂回して、ラッパーだけに任せた子を動かす（二重の網の確認）。"""
        payload = experiment._child_payload(code, {}, 5.0)
        return experiment._interpret_child(experiment._run_child(payload, 5.0))

    def test_the_wrapper_refuses_underscore_and_dangerous_names_even_in_from_imports(self):
        for code in ("from collections import _sys\nRESULT = 1", "from json import codecs\nRESULT = 1",
                     "from functools import operator\nRESULT = 1"):
            with self.subTest(code=code.splitlines()[0]):
                reply = self.run_child_code(code)
                self.assertEqual(reply["status"], "failed", reply)
                self.assertIn("ImportError", reply["error"])
        self.assertEqual(self.run_child_code("from decimal import Decimal\nRESULT = str(Decimal(1))")["result"], "1")

    def test_files_cannot_be_written_by_the_child_and_the_limit_application_is_reported(self):
        self.assertEqual(experiment.FILE_LIMIT_BYTES, 0)
        self.assertEqual(experiment._child_payload("x", {}, 3.0)["file_bytes"], 0)
        reply = self.run_child_code("RESULT = 1")
        self.assertEqual(reply["status"], "ok", reply)
        self.assertEqual(set(reply["rlimits_applied"]), {"RLIMIT_CPU", "RLIMIT_AS", "RLIMIT_FSIZE"})
        if os.name == "posix":
            self.assertTrue(all(reply["rlimits_applied"].values()), reply)

    def test_a_t1_record_keeps_the_rlimit_report(self):
        experiment.approve_t1(self.topic, approved_by="reviewer", now=NOW)
        result = experiment.run_t1(self.topic, code="RESULT = INPUTS['x']", inputs=INPUT_X, now=NOW)
        self.assertEqual(result["status"], "ok", result)
        applied = result["record"]["rlimits_applied"]
        self.assertEqual(set(applied), {"RLIMIT_CPU", "RLIMIT_AS", "RLIMIT_FSIZE"})
        self.assertTrue(all(isinstance(flag, bool) for flag in applied.values()))
        self.assertTrue(experiment.verify_experiments(self.topic)["ok"])

    def test_rlimit_report_from_a_broken_child_is_dropped_not_trusted(self):
        for broken in (None, [], {"RLIMIT_CPU": "yes", "other": True, "RLIMIT_AS": True}):
            with self.subTest(broken=broken):
                reply = experiment._interpret_child({"timed_out": False, "overflow": False, "exit_code": 0, "stderr": b"",
                                                     "stdout": json.dumps({"ok": True, "result": 1, "rlimits": broken}).encode()})
                self.assertEqual(reply["rlimits_applied"], {"RLIMIT_AS": True} if isinstance(broken, dict) else {})

    @unittest.skipUnless(os.name == "posix", "プロセスグループは POSIX のみ")
    def test_the_process_group_is_killed_on_a_normal_exit_too(self):
        with mock.patch.object(experiment, "_kill_group", wraps=experiment._kill_group) as kill:
            self.run_child_code("RESULT = 1")
        self.assertGreaterEqual(kill.call_count, 1)

    @unittest.skipUnless(os.name == "posix", "プロセスグループは POSIX のみ")
    def test_the_process_group_is_killed_when_waiting_is_interrupted(self):
        with mock.patch.object(experiment, "_kill_group") as kill, \
                mock.patch.object(experiment.subprocess.Popen, "wait", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                experiment._run_child(experiment._child_payload("RESULT = 1", {}, 3.0), 3.0)
        self.assertGreaterEqual(kill.call_count, 1)


class ExperimentRecordConcurrencyTests(TopicCase):
    def test_parallel_runs_never_share_an_experiment_id(self):
        from concurrent.futures import ThreadPoolExecutor

        def run(_: int) -> str:
            return experiment.run_t0(self.topic, expr="x", inputs=INPUT_X, now=NOW)["record"]["id"]

        with ThreadPoolExecutor(max_workers=8) as pool:
            ids = list(pool.map(run, range(8)))
        self.assertEqual(sorted(ids, key=lambda i: int(i[1:])), [f"X{n}" for n in range(1, 9)])
        records = experiment.read_jsonl_records(self.topic, experiment.EXPERIMENTS_FILE)
        self.assertEqual(len(records), 8)
        self.assertTrue(experiment.verify_experiments(self.topic)["ok"])
        self.assertEqual(experiment.read_json_object(self.topic, experiment.META_FILE)["high_water"], 8)

    def test_the_lock_file_is_the_ledger_lock(self):
        experiment.run_t0(self.topic, expr="x", inputs=INPUT_X, now=NOW)
        self.assertTrue((self.ledger_dir / ledger.LOCK_FILE).is_file())

    def test_help_of_the_new_options_renders(self):
        """argparse の help に素の % を書くと --help が落ちる。新しい引数の --help が通ること。"""
        for script, args in (("experiment.py", ("run-t0", "--help")), ("audit.py", ("blind-grade", "--help")),
                             ("ledger.py", ("resolve-prediction", "--help"))):
            with self.subTest(script=script, args=args):
                done = run_script(script, *args)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertNotIn("Traceback", done.stderr)

    def test_run_t0_command_takes_label_and_unit(self):
        done = run_script("experiment.py", "run-t0", self.topic, "--expr", "x * GIB / GB", "--inputs", json.dumps(INPUT_X),
                          "--round-digits", "3", "--label", "換算の確認", "--unit", "GB")
        self.assertEqual(done.returncode, 0, done.stderr)
        record = json.loads(done.stdout)["record"]
        self.assertEqual((record["label"], record["unit"], record["result"]), ("換算の確認", "GB", "2.684"))
        self.assertEqual(run_script("experiment.py", "run-t0", self.topic, "--expr", "x", "--inputs",
                                    json.dumps(INPUT_X), "--unit", "x" * 40).returncode, 1)

    def test_the_audit_bundle_detects_a_changed_experiment_after_the_audit(self):
        experiment.run_t0(self.topic, expr="x", inputs=INPUT_X, now=NOW)
        pack = self.make_pack()
        path = self.ledger_dir / experiment.EXPERIMENTS_FILE
        path.write_text(path.read_text(encoding="utf-8").replace('"label": ""', '"label": "あとから変えた"'), encoding="utf-8")
        result = audit.verify_audit_response(self.topic, self.response(pack), now=NOW)
        self.assertEqual(result["status"], "rejected")
        self.assertIn("bundle_hash_mismatch", self.codes(result))
        self.assertIn("experiments.jsonl", " ".join(e["message"] for e in result["errors"]))


class BlindClosureTests(OpenTestHelpers, TopicCase):
    def verdict(self, gear: int = 3) -> dict:
        return audit.evaluate_closure(self.topic, gear=gear)

    def test_gear_three_requires_a_blind_result_and_lower_gears_only_warn(self):
        self.audited()
        report = self.verdict()
        self.assertIn("blind_missing", self.hard_codes(report))
        self.assertTrue(any("盲検が未実施" in w for w in self.verdict(gear=2)["warnings"]))
        self.assertEqual(self.verdict(gear=2)["verdict"], "PASS")

    def test_editing_the_article_after_grading_the_blind_quiz_is_a_hard_error(self):
        self.pass_blind()
        self.audited()
        self.assertEqual(self.verdict()["verdict"], "PASS")
        self.revise("採点のあとに足した 1 行")
        for gear in (1, 2, 3):
            with self.subTest(gear=gear):
                self.assertIn("blind_article_changed", self.hard_codes(self.verdict(gear)))

    def test_a_blind_result_without_the_article_hash_is_refused_at_gear_three_only(self):
        self.pass_blind()
        result = self.read_json(audit.BLIND_RESULT_FILE)
        del result["article_sha256"]
        (self.ledger_dir / audit.BLIND_RESULT_FILE).write_text(json.dumps(result), encoding="utf-8")
        self.audited()
        self.assertIn("blind_article_changed", self.hard_codes(self.verdict(3)))
        self.assertNotIn("blind_article_changed", self.hard_codes(self.verdict(1)))

    def test_regrading_after_the_rewrite_makes_the_closure_pass_again(self):
        self.pass_blind()
        self.revise("再執筆")
        self.pass_blind()
        self.audited()
        self.assertEqual(self.verdict()["verdict"], "PASS")

    def test_blind_grade_command_records_the_hash_and_refuses_unchanged_retries(self):
        topic = str(self.topic)
        spec_file = self.topic.parent / "spec.json"
        spec_file.write_text(json.dumps(blind_spec()), encoding="utf-8")
        self.assertEqual(run_script("audit.py", "blind-generate", topic, "--spec-file", str(spec_file)).returncode, 0)
        key = self.read_json(audit.BLIND_KEY_FILE)["answers"]
        wrong = {**key, "q1_thesis": next(c for c in "ABCD" if c != key["q1_thesis"])}
        first = run_script("audit.py", "blind-grade", topic, "--answers", json.dumps(wrong), "--attempt", "1")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(json.loads(first.stdout)["article_sha256"], digest(self.topic / "article.md"))
        same = run_script("audit.py", "blind-grade", topic, "--answers", json.dumps(key), "--attempt", "2")
        self.assertEqual(same.returncode, 1)
        self.assertIn("原稿が直前の試行と同じ", same.stderr)
        self.revise("再執筆")
        self.assertEqual(run_script("audit.py", "blind-grade", topic, "--answers", json.dumps(key), "--attempt", "2").returncode, 0)


class ExternalBlockTargetTests(OpenTestHelpers, TopicCase):
    def setUp(self):
        super().setUp()
        self.write_fetch_log([
            {"status": "OK", "at": NOW, "name": "a", "url": "https://example.com/a", "file": "a.md", "published": "2026-01-01"},
            {"status": "OK", "at": NOW, "name": "b", "url": "https://example.org/b", "file": "b.md", "published": "2026-02-01"},
            {"status": "OK", "at": NOW, "name": "c", "url": "https://example.net/mirror", "file": "c.md",
             "origin": "https://example.com/unsaved-original"},
            {"status": "OK", "at": NOW, "name": "d", "url": "https://example.io/d", "file": "d.md", "published": "2026-03-01"},
            {"name": "gone", "url": "https://example.com/gone", "status": "FAIL", "at": NOW, "reason": "HTTP 404"},
            {"name": "other", "url": "https://other.example/404", "status": "FAIL", "at": NOW, "reason": "HTTP 404"}])

    def test_a_fail_url_outside_the_registered_target_urls_does_not_block_the_test(self):
        self.register()
        with self.assertRaisesRegex(ValueError, "target_urls"):
            audit.update_open_test(self.topic, "T1", status="externally_blocked",
                                   proof={"fetch_fail_urls": ["https://other.example/404"]}, now=NOW)
        with self.assertRaisesRegex(ValueError, "target_urls"):
            audit.update_open_test(self.topic, "T1", status="externally_blocked", now=NOW, proof={
                "fetch_fail_urls": ["https://example.com/gone", "https://other.example/404"]})
        done = audit.update_open_test(self.topic, "T1", status="externally_blocked", proof=self.blocked_proof(), now=NOW)
        self.assertEqual(done["status"], "externally_blocked")

    def test_target_urls_are_compared_in_normalized_form(self):
        self.register(target_urls=["http://www.example.com/gone/"])
        done = audit.update_open_test(self.topic, "T1", status="externally_blocked", proof=self.blocked_proof(), now=NOW)
        self.assertEqual(done["status"], "externally_blocked")

    def test_a_test_without_target_urls_keeps_accepting_any_recorded_failure(self):
        self.register(target_urls=[])
        done = audit.update_open_test(self.topic, "T1", status="externally_blocked",
                                      proof={"fetch_fail_urls": ["https://other.example/404"]}, now=NOW)
        self.assertEqual(done["status"], "externally_blocked")

    def test_the_closure_re_checks_target_urls_against_a_hand_edited_proof(self):
        self.pass_blind()
        self.audited()
        self.register()
        audit.update_open_test(self.topic, "T1", status="externally_blocked", proof=self.blocked_proof(), now=NOW)
        self.assertEqual(self.verdict()["verdict"], "PASS_WITH_DISCLOSURE")
        records = experiment.read_jsonl_records(self.topic, audit.OPEN_TESTS_FILE)
        records[0]["proof"] = {"fetch_fail_urls": ["https://other.example/404"]}
        experiment.write_jsonl_records(self.topic, audit.OPEN_TESTS_FILE, records)
        report = self.verdict()
        self.assertIn("open_test_proof_invalid", self.hard_codes(report))
        self.assertEqual(report["downgraded_claims"], [])

    def verdict(self) -> dict:
        return audit.evaluate_closure(self.topic, gear=3)


class DependentClaimsTests(OpenTestHelpers, TopicCase):
    def setUp(self):
        super().setUp()
        self.pass_blind()
        self.audited()

    def verdict(self) -> dict:
        return audit.evaluate_closure(self.topic, gear=3)

    def block(self, **registered: object) -> None:
        self.register(**registered)
        audit.update_open_test(self.topic, "T1", status="externally_blocked", proof=self.blocked_proof(), now=NOW)

    def test_a_high_priority_test_cannot_be_blocked_without_dependent_claims(self):
        self.register(dependent_claims=[])
        with self.assertRaisesRegex(ValueError, "dependent_claims"):
            audit.update_open_test(self.topic, "T1", status="externally_blocked", proof=self.blocked_proof(), now=NOW)
        self.assertEqual(experiment.read_jsonl_records(self.topic, audit.OPEN_TESTS_FILE)[0]["status"], "open")

    def test_resolving_a_high_priority_test_still_needs_no_dependent_claims(self):
        self.register(dependent_claims=[])
        done = audit.update_open_test(self.topic, "T1", status="resolved", resolved_fids=["F1"], now=NOW)
        self.assertEqual(done["status"], "resolved")
        self.assertEqual(self.verdict()["verdict"], "PASS")

    def test_the_claims_must_point_at_the_article_or_the_ledger(self):
        for claim in ("ダミーの結論", "x", "全然関係のない主張"):
            with self.subTest(claim=claim):
                path = self.ledger_dir
                for name in (audit.OPEN_TESTS_FILE, audit.OPEN_TESTS_REGISTRY_FILE):
                    (path / name).unlink(missing_ok=True)
                self.block(dependent_claims=[claim])
                report = self.verdict()
                self.assertIn("open_test_claims_invalid", self.hard_codes(report))
                self.assertEqual(report["downgraded_claims"], [])

    def test_claims_found_in_the_article_or_the_ledger_pass_and_are_downgraded(self):
        for claim in ("遅延は 42 ms まで下がった", "平均のメモリ使用量は 2.5 GiB である", "遅延は　42 ms まで下がった"):
            with self.subTest(claim=claim):
                for name in (audit.OPEN_TESTS_FILE, audit.OPEN_TESTS_REGISTRY_FILE):
                    (self.ledger_dir / name).unlink(missing_ok=True)
                self.block(dependent_claims=[claim])
                report = self.verdict()
                self.assertEqual((report["verdict"], report["exit_code"]), ("PASS_WITH_DISCLOSURE", 0), report["hard_errors"])
                self.assertEqual([d["claim"] for d in report["downgraded_claims"]], [claim])

    def test_a_ledger_claim_also_counts(self):
        ledger.add_fact(self.topic, file="a.md", line=1, text="The cache uses 2.5 GiB of memory",
                        claim="キャッシュはメモリを使う", now=NOW)
        self.pass_blind()
        self.audited()
        self.block(dependent_claims=["キャッシュはメモリを使う"])
        self.assertEqual(self.verdict()["verdict"], "PASS_WITH_DISCLOSURE")

    def test_hand_emptying_the_claims_after_the_block_is_a_hard_error(self):
        self.block()
        self.assertEqual(self.verdict()["verdict"], "PASS_WITH_DISCLOSURE")
        records = experiment.read_jsonl_records(self.topic, audit.OPEN_TESTS_FILE)
        records[0]["dependent_claims"] = []
        experiment.write_jsonl_records(self.topic, audit.OPEN_TESTS_FILE, records)
        report = self.verdict()
        self.assertIn("open_test_claims_invalid", self.hard_codes(report))
        self.assertEqual(report["exit_code"], 1)


class PremiseClosureTests(OpenTestHelpers, TopicCase):
    def verdict(self, gear: int = 3) -> dict:
        return audit.evaluate_closure(self.topic, gear=gear)

    def premise(self, **overrides: object) -> dict:
        record = audit.run_premise_audit(self.topic, question_quote="遅延", refuting_fids=["F6"], round_completed=1,
                                         interactive=False, now=NOW)
        record.update(overrides)
        experiment.write_json_object(self.topic, audit.PREMISE_FILE, record)
        return record

    def test_round_evidence_comes_from_the_records_not_from_the_claim(self):
        bare = self.topic.parent / "bare"
        bare.mkdir()
        ledger.init_ledger(bare, QUESTION, now=NOW)
        self.assertFalse(audit.round_evidence(bare))
        (bare / "queries.jsonl").write_text(jsonl({"query": "q", "route": "web", "hits": []}), encoding="utf-8")
        self.assertTrue(audit.round_evidence(bare))
        self.assertTrue(audit.round_evidence(self.topic))  # fetch-log がある

    def test_a_premise_audit_on_a_topic_with_no_round_in_the_records_is_rejected(self):
        with mock.patch.object(audit, "round_evidence", return_value=False):
            result = audit.run_premise_audit(self.topic, question_quote="遅延", refuting_fids=["F2"], round_completed=5,
                                             interactive=False, now=NOW)
        self.assertEqual(result["status"], "rejected")
        self.assertIn("round_not_evidenced", self.codes(result))
        self.assertFalse((self.ledger_dir / audit.PREMISE_FILE).exists())

    def test_a_hand_written_round_without_records_is_a_hard_error_in_the_closure(self):
        self.pass_blind()
        self.audited()
        self.premise()
        with mock.patch.object(audit, "round_evidence", return_value=False):
            self.assertIn("premise_round_unproven", self.hard_codes(self.verdict()))
        self.premise(round_completed=0)
        self.assertIn("premise_round_unproven", self.hard_codes(self.verdict()))

    def test_a_pending_approval_is_a_hard_error_not_a_disclosure(self):
        self.pass_blind()
        self.audited()
        audit.run_premise_audit(self.topic, question_quote="遅延", refuting_fids=["F2"], round_completed=1,
                                interactive=True, user_approved=False, now=NOW)
        report = self.verdict()
        self.assertEqual((report["verdict"], report["exit_code"]), ("HARD_ERROR", 1))
        self.assertIn("premise_pending_approval", self.hard_codes(report))
        audit.run_premise_audit(self.topic, question_quote="遅延", refuting_fids=["F2"], round_completed=1,
                                interactive=True, user_approved=True, now=NOW)  # F2 は冒頭の第 1 節が引いている
        self.assertEqual(self.verdict()["verdict"], "PASS")

    def test_an_approved_audit_needs_the_opening_section_to_cite_the_refutation_too(self):
        self.pass_blind()
        self.audited()
        audit.run_premise_audit(self.topic, question_quote="遅延", refuting_fids=["F6"], round_completed=1,
                                interactive=True, user_approved=True, now=NOW)  # F6 は 2 つ目の節にしか出てこない
        report = self.verdict()
        self.assertEqual(self.read_json(audit.PREMISE_FILE)["status"], "approved")
        self.assertIn("premise_opening_missing", self.hard_codes(report))
        self.assertNotIn("premise_stamp_not_in_opening", self.hard_codes(report))  # 対話の承認済みは刻印を求めない

    def test_an_active_non_interactive_audit_needs_the_citation_and_the_stamp_in_the_opening(self):
        self.pass_blind()
        self.audited()
        record = audit.run_premise_audit(self.topic, question_quote="遅延", refuting_fids=["F6"], round_completed=1,
                                         interactive=False, now=NOW)
        self.assertEqual(record["status"], "active_non_interactive")
        codes = self.hard_codes(self.verdict())
        self.assertIn("premise_opening_missing", codes)
        self.assertIn("premise_stamp_not_in_opening", codes)

    def test_a_premise_refuted_outcome_needs_the_opening_section_to_cite_the_refutation(self):
        self.premise(status="premise_refuted")  # 反証の F6 は、2 つ目の節の対立区画にしか出てこない
        self.pass_blind()
        self.audited()
        codes = self.hard_codes(self.verdict())
        self.assertIn("premise_opening_missing", codes)
        self.assertIn("premise_stamp_not_in_opening", codes)

    def test_a_premise_refuted_outcome_passes_when_the_opening_cites_it_with_the_stamp(self):
        record = audit.run_premise_audit(self.topic, question_quote="遅延", refuting_fids=["F2"], round_completed=1,
                                         interactive=False, now=NOW)
        experiment.write_json_object(self.topic, audit.PREMISE_FILE, {**record, "status": "premise_refuted"})
        self.write_article(record["opening_stamp"] + "\n\n" + ARTICLE)
        self.pass_blind()
        self.audited()
        report = self.verdict()
        self.assertEqual((report["verdict"], report["exit_code"]), ("PASS", 0), report["hard_errors"])
        # 刻印の文だけを消すと、非対話の前提監査は刻印の欠落で落ちる
        self.write_article(ARTICLE)
        codes = self.hard_codes(self.verdict())
        self.assertIn("premise_stamp_not_in_opening", codes)
        self.assertNotIn("premise_opening_missing", codes)  # F2 の引用は冒頭にもともとある

    def test_question_reframed_is_checked_the_same_way_and_interactive_audits_need_no_stamp(self):
        self.premise(status="question_reframed", interactive=True, opening_stamp=None)
        codes = self.hard_codes(self.verdict())
        self.assertIn("premise_opening_missing", codes)
        self.assertNotIn("premise_stamp_not_in_opening", codes)

    def test_an_unknown_premise_status_is_still_invalid(self):
        self.premise(status="whatever")
        self.assertIn("premise_status_invalid", self.hard_codes(self.verdict()))

    def test_the_opening_section_is_the_first_body_section_after_the_title(self):
        text = "# 表題\n\n前置き。\n\n## 第 1 節\n\n本文 1。\n\n## 第 2 節\n\n本文 2。\n"
        self.assertEqual(audit._opening_section(text), "# 表題\n\n前置き。\n\n## 第 1 節\n\n本文 1。\n\n")
        self.assertEqual(audit._opening_section("## 第 1 節\n\nA\n\n## 第 2 節\n\nB\n"), "## 第 1 節\n\nA\n\n")
        self.assertEqual(audit._opening_section("見出しなし\n"), "見出しなし\n")
        self.assertEqual(audit._opening_section("```\n## 偽の見出し\n```\n\n## 本物\n\nA\n"), "```\n## 偽の見出し\n```\n\n## 本物\n\nA\n")


class RivalRequirementTests(TopicCase):
    def verdict(self, gear: int = 3) -> dict:
        return audit.evaluate_closure(self.topic, gear=gear)

    def test_gear_three_needs_an_active_rival_and_lower_gears_do_not(self):
        self.pass_blind()
        self.audited()
        self.assertEqual(self.verdict()["verdict"], "PASS")
        self.rewrite_ledger("rivals.jsonl", lambda rs: rs[0].update(status="withdrawn"))
        self.write_article(ARTICLE.split("## 別の見方")[0])
        report = self.verdict()
        self.assertIn("rivals_missing", self.hard_codes(report))
        self.assertNotIn("rivals_missing", self.hard_codes(self.verdict(gear=2)))

    def rewrite_ledger(self, name: str, edit) -> None:
        path = self.ledger_dir / name
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        edit(rows)
        path.write_text(jsonl(*rows), encoding="utf-8")


class PolarityPlantTests(unittest.TestCase):
    OLD_PHRASE = "という内容は、原文では否定されている"

    def plant(self, text: str, seed: int = 0) -> str:
        entries = [{"text": "本文の 1 行", "masked": "本文の 1 行", "planted": False}]
        self.assertTrue(audit._plant_polarity(entries, seed, {"facts": {"F1": {"text": text}}}))
        inserted = [e for e in entries if e["planted"]]
        self.assertEqual(len(inserted), 1)
        return inserted[0]["text"]

    def test_the_fixed_ending_is_gone_and_the_claim_is_inverted_naturally(self):
        line = self.plant("Throughput rose by 30% in the benchmark")
        self.assertNotIn(self.OLD_PHRASE, line)
        self.assertIn("fell by 30%", line)
        self.assertTrue(line.endswith("[^F1]"))
        self.assertIn("下がっ", self.plant("スループットは 30% 上がった"))
        self.assertIn("悪化", self.plant("応答が改善した"))
        self.assertIn("increased", self.plant("Cost decreased after the change"))

    def test_without_a_swappable_word_a_natural_japanese_denial_is_used_and_it_varies_with_the_seed(self):
        lines = {self.plant("The cache is on the same host", seed) for seed in range(4)}
        self.assertEqual(len(lines), 4)
        for line in lines:
            self.assertNotIn(self.OLD_PHRASE, line)
            self.assertIn("The cache is on the same host", line)

    def test_words_are_swapped_only_at_word_boundaries(self):
        self.assertNotIn("fell", self.plant("Moreover the rosemary grew"))  # more・rose が語の一部にある

    def test_the_planted_line_still_cites_the_fact_so_a_reviewer_can_check_it(self):
        self.assertIn("[^F1]", self.plant("Latency dropped to 42 ms"))


class HitsAndHandoffsTests(OpenTestHelpers, TopicCase):
    def verdict(self, gear: int = 3) -> dict:
        return audit.evaluate_closure(self.topic, gear=gear)

    def test_a_non_list_also_is_reported_as_a_broken_record_not_a_type_error(self):
        for bad in (7, "https://example.com/a", {"u": 1}, [1, 2], True):
            with self.subTest(bad=bad):
                self.write_queries({"query": "q", "route": "web", "hits": [{"url": "https://nowhere.example/", "also": bad}]})
                evidence = audit._SearchEvidence(self.topic)
                route, problem = evidence.route_of({"source": "queries", "query": "q"})
                self.assertIsNone(route)
                self.assertIn("also", problem)

    def test_well_formed_hits_keep_working(self):
        self.write_queries({"query": "q", "route": "web", "hits": [{"url": "https://nowhere.example/", "also": []},
                                                                    {"url": "https://nowhere.example/2"}, "junk"]},
                           {"query": "g", "route": "arxiv", "hits": [{"url": "https://example.com/zzz", "also": ["https://example.com/a"]}]})
        evidence = audit._SearchEvidence(self.topic)
        self.assertIsNotNone(evidence.route_of({"source": "queries", "query": "q"})[0])
        self.assertIn("ヒット", evidence.route_of({"source": "queries", "query": "g"})[1])

    def test_open_test_update_with_a_broken_queries_record_exits_one_without_a_traceback(self):
        self.register(target_urls=[])
        self.write_queries({"query": "a", "route": "web", "hits": [{"url": "https://nowhere.example/", "also": 7}]},
                           {"query": "b", "route": "arxiv", "hits": []})
        proof = json.dumps({"search_attempts": [{"query": "a", "route": "web"}, {"query": "b", "route": "arxiv"}]})
        done = run_script("audit.py", "open-test", "update", self.topic, "--id", "T1", "--status", "externally_blocked",
                          "--proof", proof)
        self.assertEqual(done.returncode, 1)
        self.assertNotIn("Traceback", done.stderr)
        self.assertIn("失敗", done.stderr)

    def test_a_record_missing_its_fields_does_not_traceback_in_the_command_line_either(self):
        self.register()
        records = experiment.read_jsonl_records(self.topic, audit.OPEN_TESTS_FILE)
        del records[0]["status"]
        experiment.write_jsonl_records(self.topic, audit.OPEN_TESTS_FILE, records)
        done = run_script("audit.py", "open-test", "update", self.topic, "--id", "T1", "--status", "externally_blocked",
                          "--proof", json.dumps(self.blocked_proof()))
        self.assertEqual(done.returncode, 1)
        self.assertNotIn("Traceback", done.stderr)

    def test_the_closure_carries_structured_handoffs_from_the_frontier_and_the_corpus(self):
        self.write_fetch_log([
            {"status": "OK", "at": NOW, "name": "a", "url": "https://example.com/a", "file": "a.md", "published": "2026-01-01"},
            {"status": "OK", "at": NOW, "name": "b", "url": "https://example.org/b", "file": "b.md", "published": "2026-02-01"},
            {"status": "OK", "at": NOW, "name": "c", "url": "https://example.net/mirror", "file": "c.md",
             "origin": "https://example.com/unsaved-original"},
            {"status": "OK", "at": NOW, "name": "d", "url": "https://example.io/d", "file": "d.md", "published": "2026-03-01"},
            {"name": "scan", "url": "https://example.com/scan-only", "status": "FAIL", "at": NOW, "reason": "画像だけの PDF",
             "fail_kind": "image_locked", "handoff": "vision_required",
             "image_urls": ["https://example.com/scan-only/p1.png", "https://example.com/scan-only/p2.png", 5]}])
        frontier.init_frontier(self.topic, QUESTION, gear=1, now=NOW)
        state = frontier.load_frontier(self.topic)
        state["handoffs"] = [
            {"url": "https://example.com/paywalled", "url_key": "https://example.com/paywalled", "kind": "walled",
             "needs": "user", "node_id": "R1", "seq": 1, "reason": "壁"},
            {"url": "https://example.com/slides", "url_key": "https://example.com/slides", "kind": "image_locked",
             "needs": "vision", "node_id": "R1", "seq": 1, "reason": "画像", "image_urls": ["https://example.com/s1.png"]}]
        frontier.save_frontier(self.topic, state)
        report = self.verdict()
        by_url = {h["url"]: h for h in report["handoffs"]}
        self.assertEqual(set(by_url), {"https://example.com/paywalled", "https://example.com/slides",
                                       "https://example.com/scan-only"})
        self.assertEqual(by_url["https://example.com/paywalled"],
                         {"url": "https://example.com/paywalled", "kind": "walled", "handoff": None, "image_urls": [], "reason": "壁"})
        self.assertEqual(by_url["https://example.com/slides"]["handoff"], "vision_required")
        self.assertEqual(by_url["https://example.com/slides"]["image_urls"], ["https://example.com/s1.png"])
        scan = by_url["https://example.com/scan-only"]
        self.assertEqual((scan["kind"], scan["handoff"], scan["reason"]), ("image_locked", "vision_required", "画像だけの PDF"))
        self.assertEqual(scan["image_urls"], ["https://example.com/scan-only/p1.png", "https://example.com/scan-only/p2.png"])
        for h in report["handoffs"]:
            self.assertEqual(set(h), {"url", "kind", "handoff", "image_urls", "reason"})
        self.assertEqual(sorted(report["handoff_urls"]), sorted(by_url))
        self.assertEqual([d["count"] for d in report["disclosures"] if d["kind"] == "handoffs"], [3])

    def test_without_any_handoff_the_closure_lists_none(self):
        self.assertEqual(self.verdict()["handoffs"], [])

    def test_a_view_can_render_the_structured_handoffs(self):
        import view
        self.assertTrue(callable(view._handoff_items))
        items = view._handoff_items({"handoffs": [{"url": "https://example.com/s", "kind": "image_locked",
                                                   "handoff": "vision_required", "image_urls": ["https://example.com/i.png"],
                                                   "reason": "画像"}], "handoff_urls": ["https://example.com/s"]})
        self.assertEqual(len(items), 1)
        self.assertIn("画像を見て確かめる", items[0])


class DistributionTests(unittest.TestCase):
    FILES = (SCRIPTS / "experiment.py", SCRIPTS / "audit.py", Path(__file__))

    def test_new_scripts_are_executable(self):
        for name in ("experiment.py", "audit.py"):
            mode = stat.S_IMODE((SCRIPTS / name).stat().st_mode)
            self.assertEqual(mode, 0o755, f"{name} は 0755 でなければならない（{oct(mode)}）")

    def test_no_personal_names_or_paths(self):
        for path in self.FILES:
            text = path.read_text(encoding="utf-8")
            for token in PERSONAL_TOKENS:
                self.assertNotIn(token, text, f"{path.name} に {token} が入っている")

    def test_no_raw_invisible_characters(self):
        invisible = {chr(c) for c in (0x200b, 0x200c, 0x200d, 0x2060, 0xfeff, 0x202a, 0x202b, 0x202c, 0x202d,
                                      0x202e, 0x2066, 0x2067, 0x2068, 0x2069)}
        for path in self.FILES:
            self.assertFalse(invisible & set(path.read_text(encoding="utf-8")), path.name)

    def test_the_banned_words_appear_nowhere_in_sources(self):
        for path in self.FILES[:2]:
            lowered = path.read_text(encoding="utf-8").lower()
            for word in BANNED_WORDS:
                self.assertNotIn(word, lowered, path.name)

    def test_new_scripts_use_only_the_standard_library_and_sibling_modules(self):
        import ast
        siblings = {"_core", "article", "corpus", "experiment", "frontier", "ledger"}
        for path in self.FILES[:2]:
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                names = [a.name for a in node.names] if isinstance(node, ast.Import) else \
                    [node.module] if isinstance(node, ast.ImportFrom) and node.module else []
                for name in names:
                    root = name.split(".")[0]
                    self.assertTrue(root in sys.stdlib_module_names or root in siblings, f"{path.name}: {name}")

    def test_experiment_does_not_depend_on_audit_and_audit_modules_are_the_allowed_set(self):
        text = (SCRIPTS / "experiment.py").read_text(encoding="utf-8")
        self.assertNotIn("import audit", text)
        for forbidden in ("import corpus", "import frontier", "import article"):
            self.assertNotIn(forbidden, text)

    def test_experiment_verify_cli_accepts_json_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            topic = Path(tmp) / "t"
            topic.mkdir()
            ledger.init_ledger(topic, "検証用の問い", now=NOW)
            proc = subprocess.run([sys.executable, "-I", str(SCRIPTS / "experiment.py"), "verify", str(topic), "--json"],
                                  capture_output=True, text=True, encoding="utf-8", check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(json.loads(proc.stdout)["ok"])


if __name__ == "__main__":
    unittest.main()
