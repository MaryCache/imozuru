"""v4 の W7: Adapter 層（adapter.py）と、前提の監視（premises_watch.py）を検査する。

検査すること:
- Core 独立: Core のスクリプトは adapter・premises_watch を import しない
- 並列ディスパッチ: 4 本が実際に同時に走る・1 本の例外が兄弟を巻き込まない・偽の saved_verified は落とす・
  ワーカーは依頼の写ししか持たない・上限（max_parallel の上限 8）
- 15 分の貸出: 14 分 59 秒はまだ貸出中・15 分 1 秒で回収でき、途中のファイルは消さない
- 異系統 CLI 監査: 設定が無い・壊れている・許可が無い・実行ファイルが許可の外のとき、プロセスを1つも起動しない。
  許可があるときは公開パックだけを渡し（秘密側は渡さない）、assurance_tier を adapter に固定し、検証を通す
- 子プロセス: 時間切れでプロセスグループごと止める・出力の上限
- 前提の監視: watch.tsv を1バイトも変えない・未承認の規則は通知しない・実体 AND 指標・1回5件の上限と持ち越し・
  保存ずみの原文の抜き書きが通るまで「要再検証」へ上げない
"""

import ast
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills/imozuru/scripts"
sys.path.insert(0, str(SCRIPTS))
import adapter  # noqa: E402
import audit  # noqa: E402
import corpus  # noqa: E402
import frontier  # noqa: E402
import jobs  # noqa: E402
import ledger  # noqa: E402
import premises_watch  # noqa: E402

NOW = "2026-12-08T00:00:00+00:00"
NONCE = "00112233aabbccdd"
TODAY = "2026-12-08"
# 個人のパスや名前は、この試験ファイル自身にも書かないために継ぎ合わせて作る
PERSONAL_TOKENS = ("cache" + "08", "~/" + ".cla" + "ude", "CLAUDE" + ".md")
CORE_SCRIPTS = ("_core", "fetch", "corpus", "jobs", "frontier", "ledger", "article", "experiment", "audit", "view")
OPT_IN = "opt_in_required"

SOURCE_A = ("The cache uses 2.5 GiB of memory on average.\n"
            "Latency dropped to 42 ms after the fix.\n"
            "Throughput rose by 30% in the benchmark.\n")
SOURCE_B = "Independent tests show 12.5 ms median latency.\n"
SOURCE_C = "A mirror reports 7.5 GiB of memory.\n"
ARTICLE = ("# メモリと遅延の検討\n\n## 結論\n\n"
           "平均のメモリ使用量は 2.5 GiB である[^F1]。\n\n"
           "遅延は 42 ms まで下がった[^F2]。別の計測でも中央値は 12.5 ms だった[^F4]。\n")
QUESTION = "キャッシュは遅延を下げるか"
PRIMARY_URL = "https://example.com/a"  # 前提の監視の試験で、保存ずみの一次原文 a.md の URL


def jsonl(*records: object) -> str:
    return "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)


def run_script(name: str, *args: str) -> subprocess.CompletedProcess:
    """スクリプトを別プロセスで動かす。-I で、カレントや環境の Python の影響を受けない。"""
    return subprocess.run([sys.executable, "-I", str(SCRIPTS / name), *map(str, args)], capture_output=True,
                          check=False)


def text_of(result: subprocess.CompletedProcess) -> tuple[str, str]:
    return result.stdout.decode("utf-8"), result.stderr.decode("utf-8")


def alive(pid: int) -> bool:
    """プロセスが生きているか。終わって回収待ちのゾンビは、生きていないものとして数える。"""
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as handle:
            return handle.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def wait_until(predicate, seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


class TempTopic(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.topic = Path(tmp.name).resolve() / "topic"
        (self.topic / "sources").mkdir(parents=True)

    def read_json(self, name: str) -> dict:
        return json.loads((self.topic / name).read_text(encoding="utf-8"))

    def write_config(self, **fields) -> None:
        adapter.init_adapter_config(self.topic, overwrite=True, **fields)


# ---------------------------------------------------------------------------
# 0. Core 独立と、書き方の決まり
# ---------------------------------------------------------------------------

class IndependenceTests(unittest.TestCase):
    def imported_modules(self, path: Path) -> set[str]:
        names: set[str] = set()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                names.add(node.module.split(".")[0])
        return names

    def test_core_scripts_never_import_adapter_layer(self):
        for name in CORE_SCRIPTS:
            with self.subTest(core=name):
                found = self.imported_modules(SCRIPTS / f"{name}.py")
                self.assertFalse(found & {"adapter", "premises_watch"}, found)

    def test_adapter_modules_only_use_allowed_imports(self):
        stdlib = set(sys.stdlib_module_names)
        allowed = {
            "adapter": {"_core", "jobs", "frontier", "audit"},
            "premises_watch": {"_core", "watch", "corpus", "ledger"},
        }
        for name, local in allowed.items():
            with self.subTest(module=name):
                extra = self.imported_modules(SCRIPTS / f"{name}.py") - stdlib - local
                self.assertEqual(extra, set())

    def test_scripts_are_executable(self):
        for name in ("adapter", "premises_watch", *CORE_SCRIPTS[1:]):
            with self.subTest(script=name):
                self.assertTrue(os.access(SCRIPTS / f"{name}.py", os.X_OK))

    def test_new_files_have_no_personal_tokens_or_invisible_characters(self):
        paths = [SCRIPTS / "adapter.py", SCRIPTS / "premises_watch.py", Path(__file__)]
        for path in paths:
            text = path.read_text(encoding="utf-8")
            with self.subTest(file=path.name):
                for token in PERSONAL_TOKENS:
                    self.assertNotIn(token, text)
                invisible = [c for c in text if unicodedata.category(c).startswith("C") and c not in "\n\t"]
                self.assertEqual(invisible, [])


# ---------------------------------------------------------------------------
# 1. adapter.py: 設定
# ---------------------------------------------------------------------------

class ConfigTests(TempTopic):
    def test_init_writes_closed_defaults(self):
        config = adapter.init_adapter_config(self.topic)
        self.assertEqual(config["max_parallel"], 4)
        self.assertEqual(config["lease_seconds"], 900)
        self.assertEqual(config["worker_timeout_seconds"], 180)
        self.assertIs(config["allow_external_cli_audit"], False)
        self.assertEqual(config["external_audit_command"], [])
        self.assertEqual(adapter.load_adapter_config(self.topic), config)

    def test_init_refuses_to_overwrite_without_flag(self):
        adapter.init_adapter_config(self.topic)
        with self.assertRaises(FileExistsError):
            adapter.init_adapter_config(self.topic)
        self.assertTrue(adapter.init_adapter_config(self.topic, overwrite=True, max_parallel=2)["max_parallel"] == 2)

    def test_invalid_values_are_rejected(self):
        for fields in ({"max_parallel": 9}, {"max_parallel": 0}, {"max_parallel": True},
                       {"allow_external_cli_audit": "true"}, {"external_audit_command": "gemini"},
                       {"external_audit_allowed_bins": ["/usr/bin/gemini"]},
                       {"external_audit_command": ["a\x00b"]}, {"unknown_key": 1}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                adapter.init_adapter_config(self.topic, overwrite=True, **fields)

    def test_load_rejects_bad_files(self):
        path = self.topic / adapter.CONFIG_FILE
        bad_texts = ("{", "[]", '{"schema_version": 2}', '{"schema_version": 1, "schema_version": 1}',
                     '{"schema_version": 1, "max_parallel": NaN}', '{"schema_version": 1, "typo": true}')
        for text in bad_texts:
            path.write_text(text, encoding="utf-8")
            with self.subTest(text=text), self.assertRaises(ValueError):
                adapter.load_adapter_config(self.topic)

    def test_load_rejects_symlink_and_missing(self):
        with self.assertRaises(FileNotFoundError):
            adapter.load_adapter_config(self.topic)
        outside = self.topic.parent / "outside.json"
        outside.write_text(json.dumps({"schema_version": 1, "allow_external_cli_audit": True}), encoding="utf-8")
        (self.topic / adapter.CONFIG_FILE).symlink_to(outside)
        with self.assertRaises(ValueError):
            adapter.load_adapter_config(self.topic)


# ---------------------------------------------------------------------------
# 2. adapter.py: 並列ディスパッチと 15 分の貸出
# ---------------------------------------------------------------------------

class DispatchTests(TempTopic):
    def setUp(self):
        super().setUp()
        roots = [{"node_id": f"R{i}", "route": "web", "lang": "und", "target_aspect": f"aspect{i}"}
                 for i in range(1, 5)]
        frontier.init_frontier(self.topic, "調べる問い", gear=2, roots=roots, now=NOW)

    @staticmethod
    def worker_line(request: dict, state: str = "saved_verified") -> str:
        return json.dumps({"url": f"https://example.com/{request['node_id']}", "title": request["node_id"],
                           "url_state": state}) + "\n"

    def dispatch(self, runner, **kw):
        return adapter.dispatch_batch(self.topic, today=TODAY, runner=runner, now=kw.pop("now", NOW), **kw)

    def test_four_workers_run_concurrently_and_commit_distinct_attempts(self):
        barrier = threading.Barrier(4, timeout=10)  # 4 本が同時に居合わせたときだけ全員が進める
        seen_requests = []

        def runner(request):
            barrier.wait()
            seen_requests.append(request["node_id"])
            request["node_id"] = "tampered"  # 写しを書き換えても、ディスクの依頼や兄弟には伝わらない
            return self.worker_line({"node_id": seen_requests[-1]})

        result = self.dispatch(runner)
        self.assertEqual((result["dispatched"], result["committed"], result["failed"]), (4, 4, 0))
        self.assertEqual(sorted(seen_requests), ["R1", "R2", "R3", "R4"])
        attempts = result["attempts"]
        self.assertEqual(len({(a["job_id"], a["attempt_id"]) for a in attempts}), 4)
        for attempt in attempts:
            stored = jobs.read_attempt(self.topic, attempt["job_id"], attempt["attempt_id"])
            self.assertEqual(stored["meta"]["status"], "committed")
            self.assertEqual(stored["request"]["request"]["node_id"], attempt["node_id"])
            self.assertIn("untrusted_search_context", stored["request"]["request"]["prompt"])
            self.assertEqual(stored["records"][0]["title"], attempt["node_id"])
        state = frontier.load_frontier(self.topic)
        for node_id in ("R1", "R2", "R3", "R4"):
            lease = state["nodes"][node_id]["lease"]
            self.assertEqual(lease["expires_at"], "2026-12-08T00:15:00+00:00")
            self.assertEqual(lease["worker"], "adapter")

    def test_forged_saved_verified_is_downgraded_on_commit(self):
        result = self.dispatch(lambda request: self.worker_line(request, "saved_verified"), max_parallel=1)
        attempt = result["attempts"][0]
        self.assertEqual(attempt["forged_state_claims"], 1)
        stored = jobs.read_attempt(self.topic, attempt["job_id"], attempt["attempt_id"])
        self.assertEqual(stored["records"][0]["url_state"], "opened_unverified")
        self.assertTrue(stored["records"][0]["forged_state_rejected"])

    def test_one_failing_worker_does_not_fail_siblings(self):
        def runner(request):
            if request["node_id"] == "R2":
                raise RuntimeError("worker crashed")
            return self.worker_line(request)

        result = self.dispatch(runner)
        self.assertEqual((result["dispatched"], result["committed"], result["failed"]), (4, 3, 1))
        by_node = {a["node_id"]: a for a in result["attempts"]}
        self.assertEqual(by_node["R2"]["status"], "failed")
        self.assertIn("RuntimeError", by_node["R2"]["error"])
        self.assertEqual(by_node["R2"]["record_count"], 0)
        for node_id in ("R1", "R3", "R4"):
            self.assertEqual(by_node[node_id]["status"], "committed")
        failed = jobs.read_attempt(self.topic, by_node["R2"]["job_id"], by_node["R2"]["attempt_id"])
        self.assertEqual(failed["meta"]["status"], "failed")

    def test_non_string_return_counts_as_failure(self):
        result = self.dispatch(lambda request: {"url": "x"}, max_parallel=2)
        self.assertEqual((result["committed"], result["failed"]), (0, 2))
        self.assertIn("TypeError", result["attempts"][0]["error"])

    def test_max_parallel_limit_and_cap(self):
        result = self.dispatch(lambda request: self.worker_line(request), max_parallel=2)
        self.assertEqual(result["dispatched"], 2)
        for value in (0, adapter.MAX_PARALLEL_CAP + 1, True):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.dispatch(lambda request: "", max_parallel=value)

    def test_config_sets_default_parallel_and_lease(self):
        self.write_config(max_parallel=3, lease_seconds=60)
        result = self.dispatch(lambda request: self.worker_line(request))
        self.assertEqual(result["dispatched"], 3)
        lease = frontier.load_frontier(self.topic)["nodes"][result["attempts"][0]["node_id"]]["lease"]
        self.assertEqual(lease["expires_at"], "2026-12-08T00:01:00+00:00")

    def test_broken_config_is_not_silently_replaced_by_defaults(self):
        (self.topic / adapter.CONFIG_FILE).write_text("{", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.dispatch(lambda request: "")

    def test_leased_nodes_are_not_dispatched_twice(self):
        self.dispatch(lambda request: self.worker_line(request))
        again = self.dispatch(lambda request: self.worker_line(request), now="2026-12-08T00:05:00+00:00")
        self.assertEqual(again["dispatched"], 0)

    def test_resume_after_crash_respects_the_15_minute_lease(self):
        # クラッシュの再現: 貸出と依頼はあるが、確定を示す meta.json が無い
        lease = frontier.acquire_lease(self.topic, "R1", "att-crash", "job-crash", worker="adapter", now=NOW)
        self.assertTrue(lease["ok"])
        attempt_dir = self.topic / "jobs" / "job-crash" / "att-crash"
        (attempt_dir / "result.jsonl").write_text('{"url": "https://example.com/half"', encoding="utf-8")
        before = sorted(p.name for p in attempt_dir.iterdir())

        early = adapter.resume_expired_leases(self.topic, now="2026-12-08T00:14:59+00:00")
        self.assertEqual(early["expired_leases"], [])
        self.assertEqual(early["resumable_nodes"], [])
        self.assertNotIn("R1", [n["node_id"] for n in frontier.select_next(
            self.topic, limit=8, now="2026-12-08T00:14:59+00:00")["nodes"]])

        late = adapter.resume_expired_leases(self.topic, now="2026-12-08T00:15:01+00:00")
        self.assertEqual([e["node_id"] for e in late["expired_leases"]], ["R1"])
        self.assertIn("R1", late["resumable_nodes"])
        self.assertEqual(late["preserved_attempts"], ["job-crash/att-crash"])
        self.assertEqual(sorted(p.name for p in attempt_dir.iterdir()), before)
        self.assertIsNone(jobs.read_attempt(self.topic, "job-crash", "att-crash"))
        self.assertEqual(frontier.load_frontier(self.topic)["nodes"]["R1"]["expired_leases"], 1)
        picked = frontier.select_next(self.topic, limit=8, now="2026-12-08T00:15:02+00:00")["nodes"]
        self.assertIn("R1", [n["node_id"] for n in picked])

    def test_committed_attempt_is_reported_but_not_resumable(self):
        self.dispatch(lambda request: self.worker_line(request), max_parallel=1)
        late = adapter.resume_expired_leases(self.topic, now="2026-12-08T00:15:01+00:00")
        self.assertEqual(late["expired_leases"], [])
        self.assertEqual(late["resumable_nodes"], [])
        self.assertEqual(len(late["committed_attempts"]), 1)

    def test_redispatch_after_expiry_uses_fresh_ids(self):
        first = self.dispatch(lambda request: self.worker_line(request), max_parallel=4)
        later = self.dispatch(lambda request: self.worker_line(request), now="2026-12-08T00:20:00+00:00")
        self.assertEqual(later["dispatched"], 4)
        old = {(a["job_id"], a["attempt_id"]) for a in first["attempts"]}
        new = {(a["job_id"], a["attempt_id"]) for a in later["attempts"]}
        self.assertFalse(old & new)

    def test_status_reports_leases_and_attempts(self):
        self.dispatch(lambda request: self.worker_line(request), max_parallel=2)
        status = adapter.adapter_status(self.topic, now="2026-12-08T00:01:00+00:00")
        self.assertEqual(status["leases"]["live"], 2)
        self.assertEqual(status["attempts"]["committed"], 2)
        self.assertIn("無い", status["config_error"])

    def test_attempt_ids_depend_on_the_attempt_count_and_stay_deterministic(self):
        self.assertEqual(adapter._attempt_ids("R1", NOW, 1), adapter._attempt_ids("R1", NOW, 1))
        self.assertNotEqual(adapter._attempt_ids("R1", NOW, 0), adapter._attempt_ids("R1", NOW, 1))
        self.assertEqual(adapter._attempt_ids("R1", NOW), adapter._attempt_ids("R1", NOW, 0))

    def test_a_failed_worker_frees_its_lease_at_once_and_the_same_second_retry_does_not_collide(self):
        def crash(request):
            raise RuntimeError("worker crashed")

        first = self.dispatch(crash, max_parallel=1)
        self.assertEqual((first["dispatched"], first["failed"]), (1, 1))
        node_id = first["attempts"][0]["node_id"]
        node = frontier.load_frontier(self.topic)["nodes"][node_id]
        self.assertIsNone(node["lease"])  # 15 分待たずに解放する
        self.assertEqual(node["attempts_count"], 1)  # 試行数は戻さない
        second = self.dispatch(lambda request: self.worker_line(request), max_parallel=4)  # 同じ秒（固定の NOW）
        self.assertEqual(second["dispatched"], 4)
        self.assertEqual(second["committed"], 4)
        old = (first["attempts"][0]["job_id"], first["attempts"][0]["attempt_id"])
        self.assertNotIn(old, {(a["job_id"], a["attempt_id"]) for a in second["attempts"]})
        self.assertEqual(frontier.load_frontier(self.topic)["nodes"][node_id]["attempts_count"], 2)

    def test_a_worker_that_returns_after_its_lease_expired_is_aborted_and_never_reaches_corpus(self):
        late = "2026-12-08T00:20:00+00:00"
        result = self.dispatch(lambda request: self.worker_line(request), max_parallel=1, clock=lambda: late)
        attempt = result["attempts"][0]
        self.assertEqual((attempt["status"], attempt["lease_valid"]), ("aborted", False))
        self.assertEqual((result["committed"], result["failed"]), (0, 1))
        stored = jobs.read_attempt(self.topic, attempt["job_id"], attempt["attempt_id"])
        self.assertEqual(stored["meta"]["status"], "aborted")
        self.assertEqual(jobs.list_committed_attempts(self.topic), [])
        self.assertNotIn(f"https://example.com/{attempt['node_id']}", corpus.resolve_url_states(self.topic)["states"])

    def test_a_worker_whose_node_was_leased_to_another_attempt_is_aborted(self):
        def runner(request):
            state = frontier.load_frontier(self.topic)
            state["nodes"]["R1"]["lease"]["attempt_id"] = "att-someone-else"  # 期限切れ回収のあと別の試行へ貸し直した状態
            frontier.save_frontier(self.topic, state)
            return self.worker_line(request)

        result = self.dispatch(runner, max_parallel=1)
        self.assertEqual(result["attempts"][0]["status"], "aborted")
        self.assertEqual(frontier.load_frontier(self.topic)["nodes"]["R1"]["lease"]["attempt_id"], "att-someone-else")
        self.assertEqual(jobs.list_committed_attempts(self.topic), [])

    def test_a_committed_attempt_keeps_its_lease_until_record_clears_it(self):
        result = self.dispatch(lambda request: self.worker_line(request), max_parallel=1)
        attempt = result["attempts"][0]
        self.assertTrue(attempt["lease_valid"])
        recorded = frontier.record_observation(self.topic, attempt["node_id"], {"records": jobs.read_attempt(
            self.topic, attempt["job_id"], attempt["attempt_id"])["records"]}, now=NOW,
            job_id=attempt["job_id"], attempt_id=attempt["attempt_id"])
        self.assertTrue(recorded["ok"])
        node = frontier.load_frontier(self.topic)["nodes"][attempt["node_id"]]
        self.assertEqual((node["lease"], node["attempts_count"]), (None, 1))

    def test_a_settlement_failure_is_confined_to_that_attempt(self):
        real = frontier.settle_attempt

        def flaky(topic, node_id, job_id, attempt_id, **kw):
            if node_id == "R2":
                raise OSError("disk trouble")
            return real(topic, node_id, job_id, attempt_id, **kw)

        with mock.patch.object(frontier, "settle_attempt", flaky):
            result = self.dispatch(lambda request: self.worker_line(request))
        by_node = {a["node_id"]: a for a in result["attempts"]}
        self.assertEqual(by_node["R2"]["status"], "uncommitted")
        self.assertIn("settle_failed", by_node["R2"]["error"])
        for node_id in ("R1", "R3", "R4"):
            self.assertEqual(by_node[node_id]["status"], "committed")

    def test_failed_and_aborted_attempts_are_resumable_not_committed(self):
        for node_id, status in (("R1", "failed"), ("R2", "aborted"), ("R3", "committed")):
            lease = frontier.acquire_lease(self.topic, node_id, f"att-{node_id}", f"job-{node_id}", worker="adapter",
                                           now=NOW)
            self.assertTrue(lease["ok"])
            jobs.commit_attempt(self.topic, f"job-{node_id}", f"att-{node_id}", "", status=status, now=NOW)
        late = adapter.resume_expired_leases(self.topic, now="2026-12-08T00:15:01+00:00")
        self.assertEqual(sorted(e["node_id"] for e in late["expired_leases"]), ["R1", "R2"])
        self.assertEqual([e["node_id"] for e in late["committed_attempts"]], ["R3"])
        self.assertEqual(sorted(n for n in late["resumable_nodes"] if n in ("R1", "R2", "R3")), ["R1", "R2"])

    def test_the_dispatch_command_runs_a_worker_command(self):
        script = ("import json, sys; req = json.load(sys.stdin); "
                  "print(json.dumps({'url': 'https://example.com/' + req['node_id']}))")
        proc = run_script("adapter.py", "dispatch", self.topic, "--worker-cmd-json",
                          json.dumps([sys.executable, "-c", script]), "--max-parallel", "2", "--today", TODAY,
                          "--now", NOW)
        out, err = text_of(proc)
        self.assertEqual(proc.returncode, 0, err)
        result = json.loads(out)
        self.assertEqual((result["dispatched"], result["committed"], result["failed"]), (2, 2, 0))
        bad = run_script("adapter.py", "dispatch", self.topic, "--worker-cmd-json", "[]", "--now", NOW)
        self.assertEqual(bad.returncode, 1)
        self.assertIn("失敗", text_of(bad)[1])
        self.assertEqual(run_script("adapter.py", "dispatch", self.topic).returncode, 2)  # --worker-cmd-json が必要

    def test_subprocess_runner_end_to_end(self):
        script = ("import json, sys; req = json.load(sys.stdin); "
                  "print(json.dumps({'url': 'https://example.com/' + req['node_id'], 'url_state': 'saved_verified'}))")
        runner = adapter.make_subprocess_runner([sys.executable, "-c", script], timeout_seconds=30)
        result = self.dispatch(runner, max_parallel=2)
        self.assertEqual((result["committed"], result["failed"]), (2, 0))
        self.assertEqual(result["attempts"][0]["forged_state_claims"], 1)


# ---------------------------------------------------------------------------
# 3. adapter.py: 子プロセス
# ---------------------------------------------------------------------------

class SubprocessTests(TempTopic):
    def test_timeout_kills_the_whole_process_group(self):
        pid_file = self.topic.parent / "pids.json"
        script = (
            "import json, os, subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            f"open({str(pid_file)!r}, 'w').write(json.dumps([os.getpid(), child.pid]))\n"
            "time.sleep(60)\n")
        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            adapter.make_subprocess_runner([sys.executable, "-c", script], timeout_seconds=1)({"node_id": "R1"})
        self.assertLess(time.monotonic() - started, 15)
        pids = json.loads(pid_file.read_text(encoding="utf-8"))
        self.assertEqual(len(pids), 2)
        self.assertTrue(wait_until(lambda: not any(alive(p) for p in pids)), pids)

    def test_oversized_output_is_cut_and_refused(self):
        script = "import sys\nwhile True:\n    sys.stdout.write('x' * 65536)\n    sys.stdout.flush()\n"
        started = time.monotonic()
        result = adapter.run_bounded([sys.executable, "-c", script], b"", timeout_seconds=20, max_bytes=100_000)
        self.assertTrue(result.truncated)
        self.assertLess(time.monotonic() - started, 15)
        with self.assertRaises(ValueError):
            adapter._checked_stdout(result, "ワーカー")

    def test_nonzero_exit_is_a_failure(self):
        runner = adapter.make_subprocess_runner([sys.executable, "-c", "import sys; sys.exit(3)"], timeout_seconds=10)
        with self.assertRaises(RuntimeError):
            runner({"node_id": "R1"})

    def test_command_is_not_run_through_a_shell(self):
        marker = self.topic.parent / "shell-ran"
        runner = adapter.make_subprocess_runner(["echo", f"x; touch {marker}"], timeout_seconds=10)
        self.assertIn("touch", runner({"node_id": "R1"}))
        self.assertFalse(marker.exists())

    def test_children_get_only_the_allowlisted_environment(self):
        secrets = {"OPENAI_API_KEY": "sk-test", "ANTHROPIC_API_KEY": "sk-ant", "GEMINI_API_KEY": "g-test",
                   "IMOZURU_ALLOW_PRIVATE": "1", "HOME": "/home/tester", "LANG": "C.UTF-8"}
        script = "import json, os; print(json.dumps(dict(os.environ)))"
        with mock.patch.dict(os.environ, secrets):
            result = adapter.run_bounded([sys.executable, "-c", script], b"", timeout_seconds=20)
        child = json.loads(result.stdout.decode("utf-8"))
        for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "IMOZURU_ALLOW_PRIVATE"):
            self.assertNotIn(name, child)
        self.assertEqual((child.get("HOME"), child.get("LANG")), ("/home/tester", "C.UTF-8"))
        self.assertIn("PATH", child)

    def test_the_clean_env_copies_only_listed_names_that_exist(self):
        with mock.patch.dict(os.environ, {"TZ": "UTC", "SECRET_TOKEN": "x"}, clear=True):
            self.assertEqual(adapter._clean_child_env(), {"TZ": "UTC"})

    def test_runner_rejects_invalid_commands(self):
        for command in ([], "echo", ["a\x00b"], [""]):
            with self.subTest(command=command), self.assertRaises(ValueError):
                adapter.make_subprocess_runner(command)


# ---------------------------------------------------------------------------
# 4. adapter.py: 異系統 CLI 監査
# ---------------------------------------------------------------------------

class ExternalAuditTests(TempTopic):
    """原文 3 本・事実 F1〜F5・原稿を持つ調べもの。監査役は、植えた誤りを神の視点（秘密ファイル）で当てる誠実な役。"""

    def setUp(self):
        super().setUp()
        for name, text in {"a.md": SOURCE_A, "b.md": SOURCE_B, "c.md": SOURCE_C}.items():
            (self.topic / "sources" / name).write_text(text, encoding="utf-8")
        ok = {"status": "OK", "at": NOW}
        (self.topic / "fetch-log.jsonl").write_text(jsonl(
            {**ok, "name": "a", "url": "https://example.com/a", "file": "a.md", "published": "2026-01-01"},
            {**ok, "name": "b", "url": "https://example.org/b", "file": "b.md", "published": "2026-02-01"},
            {**ok, "name": "c", "url": "https://example.net/mirror", "file": "c.md"}), encoding="utf-8")
        ledger.init_ledger(self.topic, QUESTION, now=NOW)
        for file, line, text in (("a.md", 1, "The cache uses 2.5 GiB of memory"), ("a.md", 2, "Latency dropped to 42 ms"),
                                 ("a.md", 3, "Throughput rose by 30%"),
                                 ("b.md", 1, "Independent tests show 12.5 ms median latency"),
                                 ("c.md", 1, "A mirror reports 7.5 GiB of memory")):
            ledger.add_fact(self.topic, file=file, line=line, text=text, now=NOW)
        (self.topic / "article.md").write_text(ARTICLE, encoding="utf-8")
        self.calls: list[tuple] = []
        self.payloads: list[bytes] = []

    def allow(self, **extra) -> None:
        self.write_config(allow_external_cli_audit=True, external_audit_command=["fake-auditor", "--json"],
                          external_audit_allowed_bins=["fake-auditor"], **extra)

    def planted_ids(self, pack: dict) -> list[str]:
        secret = json.loads((self.topic / "ledger" / audit.SECRET_FILE).read_text(encoding="utf-8"))
        import hashlib
        hashes = set(secret["planted_hashes"])
        return [item["id"] for item in pack["review_copy"]["items"]
                if hashlib.sha256(f"{pack['nonce']}:{item['id']}".encode("utf-8")).hexdigest() in hashes]

    def honest_runner(self, **overrides):
        def runner(command, payload, timeout):
            self.calls.append((list(command), timeout))
            self.payloads.append(payload)
            pack = json.loads(payload.decode("utf-8"))
            body = {"nonce": pack["nonce"], "bundle_hashes": pack["bundle_hashes"], "assurance_tier": "human",
                    "detected_planted_ids": self.planted_ids(pack), "concerns": [], **overrides}
            return json.dumps(body)

        return runner

    def audit(self, runner, **kw):
        return adapter.run_external_audit(self.topic, cli_runner=runner, nonce=NONCE, now=NOW, **kw)

    def assertNothingSent(self, result):
        self.assertEqual(self.calls, [])
        self.assertFalse((self.topic / "ledger" / audit.PACK_FILE).exists())
        self.assertFalse((self.topic / "ledger" / audit.RECEIPT_FILE).exists())

    def test_missing_config_is_opt_in_required_and_runs_nothing(self):
        result = self.audit(self.honest_runner())
        self.assertEqual(result["status"], OPT_IN)
        self.assertEqual(result["reason"], adapter.OPT_IN_REASON)
        self.assertNothingSent(result)

    def test_allow_false_runs_nothing(self):
        self.write_config(allow_external_cli_audit=False, external_audit_command=["fake-auditor"],
                          external_audit_allowed_bins=["fake-auditor"])
        result = self.audit(self.honest_runner())
        self.assertEqual(result["status"], OPT_IN)
        self.assertNothingSent(result)

    def test_invalid_config_fails_closed(self):
        path = self.topic / adapter.CONFIG_FILE
        for text in ("{", '{"schema_version": 2, "allow_external_cli_audit": true}',
                     '{"schema_version": 1, "allow_external_cli_audit": "yes"}',
                     '{"schema_version": 1, "allow_external_cli_audit": 1}'):
            path.write_text(text, encoding="utf-8")
            with self.subTest(text=text):
                result = self.audit(self.honest_runner())
                self.assertEqual(result["status"], OPT_IN)
                self.assertNothingSent(result)

    def test_symlinked_config_fails_closed(self):
        outside = self.topic.parent / "outside.json"
        outside.write_text(json.dumps({"schema_version": 1, "allow_external_cli_audit": True,
                                       "external_audit_command": ["fake-auditor"],
                                       "external_audit_allowed_bins": ["fake-auditor"]}), encoding="utf-8")
        (self.topic / adapter.CONFIG_FILE).symlink_to(outside)
        result = self.audit(self.honest_runner())
        self.assertEqual(result["status"], OPT_IN)
        self.assertNothingSent(result)

    def test_unlisted_binary_is_rejected_before_anything_runs(self):
        for command, bins in ((["evil-cli"], ["fake-auditor"]), ([], ["fake-auditor"]),
                              (["/tmp/fake-auditor-x"], ["fake-auditor"])):
            self.write_config(allow_external_cli_audit=True, external_audit_command=command,
                              external_audit_allowed_bins=bins)
            with self.subTest(command=command):
                result = self.audit(self.honest_runner())
                self.assertEqual(result["status"], "rejected")
                self.assertNothingSent(result)

    def test_a_path_qualified_binary_must_be_the_trusted_executable(self):
        evil = "/tmp/evil/" + "fake-auditor"
        self.write_config(allow_external_cli_audit=True, external_audit_command=[evil, "--json"],
                          external_audit_allowed_bins=["fake-auditor"])
        result = self.audit(self.honest_runner())
        self.assertEqual(result["status"], "rejected")
        self.assertEqual(result["errors"][0]["code"], "binary_path_untrusted")
        self.assertNothingSent(result)

    def test_trusted_binary_accepts_this_python_and_the_path_lookup_only(self):
        name = Path(sys.executable).name
        self.assertTrue(adapter._trusted_binary(sys.executable, name))
        self.assertFalse(adapter._trusted_binary("/tmp/evil/" + name, name))
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "tool-x"
            fake.write_text("#!/bin/sh\n", encoding="utf-8")
            fake.chmod(0o755)
            self.assertFalse(adapter._trusted_binary(str(fake), "tool-x"))  # PATH に無い
            with mock.patch.dict(os.environ, {"PATH": tmp}):
                self.assertTrue(adapter._trusted_binary(str(fake), "tool-x"))  # PATH の実体と一致
            other = Path(tmp) / "elsewhere"
            other.mkdir()
            copy = other / "tool-x"
            copy.write_text("#!/bin/sh\n", encoding="utf-8")
            copy.chmod(0o755)
            with mock.patch.dict(os.environ, {"PATH": tmp}):
                self.assertFalse(adapter._trusted_binary(str(copy), "tool-x"))  # 同名の別物

    def test_allowed_audit_sends_only_the_public_pack_and_forces_adapter_tier(self):
        self.allow()
        result = self.audit(self.honest_runner())
        self.assertEqual(result["status"], "verified", result)
        self.assertEqual(result["assurance_tier"], "adapter")
        self.assertEqual(result["receipt"]["assurance_tier"], "adapter")
        self.assertEqual(self.calls, [(["fake-auditor", "--json"], 180)])
        payload = self.payloads[0].decode("utf-8")
        secret = (self.topic / "ledger" / audit.SECRET_FILE).read_text(encoding="utf-8")
        for planted_hash in json.loads(secret)["planted_hashes"]:
            self.assertNotIn(planted_hash, payload)
        self.assertNotIn("planted_hashes", payload)
        self.assertNotIn("kinds", json.loads(payload))
        self.assertEqual(json.loads(payload), json.loads(
            (self.topic / "ledger" / audit.PACK_FILE).read_text(encoding="utf-8")))
        self.assertTrue((self.topic / "ledger" / audit.RECEIPT_FILE).exists())

    def test_missed_planted_error_is_rejected_without_receipt(self):
        self.allow()
        result = self.audit(self.honest_runner(detected_planted_ids=[]))
        self.assertEqual(result["status"], "rejected", result)
        self.assertFalse((self.topic / "ledger" / audit.RECEIPT_FILE).exists())

    def test_wrong_nonce_is_rejected(self):
        self.allow()
        result = self.audit(self.honest_runner(nonce="ffffffffffffffff"))
        self.assertEqual(result["status"], "rejected", result)

    def test_article_drift_after_pack_is_rejected(self):
        self.allow()

        def runner(command, payload, timeout):
            (self.topic / "article.md").write_text(ARTICLE + "\n追記した。\n", encoding="utf-8")
            return self.honest_runner()(command, payload, timeout)

        result = self.audit(runner)
        self.assertEqual(result["status"], "rejected", result)

    def test_invalid_responses_and_runner_failures_do_not_write_a_receipt(self):
        self.allow()
        for outcome in ("not json", "[]", '{"nonce": 1, "nonce": 2}', "NaN"):
            with self.subTest(outcome=outcome):
                result = self.audit(lambda command, payload, timeout, text=outcome: text)
                self.assertEqual(result["status"], "failed")
        for error in (TimeoutError("slow"), RuntimeError("exit 1"), OSError("no such file")):
            with self.subTest(error=error):
                def failing(command, payload, timeout, exc=error):
                    raise exc
                self.assertEqual(self.audit(failing)["status"], "failed")
        self.assertFalse((self.topic / "ledger" / audit.RECEIPT_FILE).exists())

    def test_rejected_pack_never_reaches_the_external_cli(self):
        self.allow()
        (self.topic / "article.md").write_text("# 空\n", encoding="utf-8")  # 事実を引かない原稿は植えられない
        result = self.audit(self.honest_runner())
        self.assertNotEqual(result["status"], "verified")
        self.assertEqual(self.calls, [])

    def test_real_subprocess_cli_end_to_end(self):
        script = self.topic.parent / "auditor.py"
        script.write_text(
            "import hashlib, json, sys\n"
            "pack = json.load(sys.stdin)\n"
            f"secret = json.load(open({str(self.topic / 'ledger' / audit.SECRET_FILE)!r}, encoding='utf-8'))\n"
            "planted = [i['id'] for i in pack['review_copy']['items'] if hashlib.sha256(\n"
            "    (pack['nonce'] + ':' + i['id']).encode()).hexdigest() in set(secret['planted_hashes'])]\n"
            "print(json.dumps({'nonce': pack['nonce'], 'bundle_hashes': pack['bundle_hashes'],\n"
            "                  'assurance_tier': 'human', 'detected_planted_ids': planted, 'concerns': []}))\n",
            encoding="utf-8")
        self.write_config(allow_external_cli_audit=True, external_audit_command=[sys.executable, str(script)],
                          external_audit_allowed_bins=[Path(sys.executable).name])
        result = adapter.run_external_audit(self.topic, nonce=NONCE, now=NOW)
        self.assertEqual(result["status"], "verified", result)
        self.assertEqual(result["receipt"]["assurance_tier"], "adapter")


# ---------------------------------------------------------------------------
# 5. adapter.py: コマンドライン
# ---------------------------------------------------------------------------

class AdapterCliTests(TempTopic):
    def test_init_status_resume_and_closed_audit(self):
        frontier.init_frontier(self.topic, "問い", now=NOW)
        out, err = text_of(run_script("adapter.py", "init-config", self.topic, "--max-parallel", "2"))
        self.assertEqual(json.loads(out)["max_parallel"], 2)
        status = run_script("adapter.py", "status", self.topic, "--now", NOW)
        self.assertEqual(status.returncode, 0)
        self.assertEqual(json.loads(status.stdout.decode("utf-8"))["config"]["max_parallel"], 2)
        resume = run_script("adapter.py", "resume", self.topic, "--now", "2026-12-08T01:00:00+00:00")
        self.assertEqual(resume.returncode, 0)
        self.assertEqual(json.loads(resume.stdout.decode("utf-8"))["expired_leases"], [])
        closed = run_script("adapter.py", "audit-external", self.topic)
        self.assertEqual(closed.returncode, adapter.EXIT_REJECTED)
        self.assertEqual(json.loads(closed.stdout.decode("utf-8"))["status"], OPT_IN)

    def test_init_refuses_overwrite_and_bad_arguments(self):
        run_script("adapter.py", "init-config", self.topic)
        again = run_script("adapter.py", "init-config", self.topic)
        self.assertEqual(again.returncode, 1)
        self.assertIn("既にある", again.stderr.decode("utf-8"))
        self.assertEqual(run_script("adapter.py", "init-config", self.topic, "--max-par", "2").returncode, 2)

    def test_init_with_audit_command_opt_in(self):
        out, _ = text_of(run_script("adapter.py", "init-config", self.topic, "--allow-external-cli-audit",
                                    "--audit-command-json", '["fake-auditor"]', "--allowed-bin", "fake-auditor"))
        config = json.loads(out)
        self.assertIs(config["allow_external_cli_audit"], True)
        self.assertEqual(config["external_audit_allowed_bins"], ["fake-auditor"])


# ---------------------------------------------------------------------------
# 6. premises_watch.py
# ---------------------------------------------------------------------------

FEED = "https://example.com/feed.xml"
FEED_B = "https://example.org/rss"


class PremisesCase(TempTopic):
    """watch.tsv に2本のフィード・台帳に前提 A1・保存ずみの原文 a.md を持つ調べもの。"""

    def setUp(self):
        super().setUp()
        (self.topic / "watch.tsv").write_text(
            "# 種類\t名前\tフィード\t元の URL\n"
            f"feed\tブログ\t{FEED}\thttps://example.com/\n"
            f"feed\t別館\t{FEED_B}\thttps://example.org/\n", encoding="utf-8")
        (self.topic / "sources" / "a.md").write_text(SOURCE_A, encoding="utf-8")
        (self.topic / "sources" / "stray.md").write_text("Only on disk, never fetched.\n", encoding="utf-8")
        (self.topic / "fetch-log.jsonl").write_text(jsonl(
            {"name": "a", "url": "https://example.com/a", "file": "a.md", "status": "OK", "at": NOW},
            {"name": "gone", "url": "https://example.com/gone", "status": "FAIL", "at": NOW, "reason": "HTTP 404"}),
            encoding="utf-8")
        ledger.init_ledger(self.topic, QUESTION, now=NOW)
        ledger.add_assumption(self.topic, statement="キャッシュは遅延を下げる", now=NOW)
        self.watch_bytes = (self.topic / "watch.tsv").read_bytes()

    def propose(self, **kw):
        fields = {"premise_id": "A1", "feed_url": FEED, "entities": ["Acme Cache"], "metrics": ["latency"], "now": NOW}
        fields.update(kw)
        return premises_watch.propose_rule(self.topic, **fields)

    def approved(self, **kw) -> dict:
        rule = self.propose(**kw)
        return premises_watch.approve_rule(self.topic, rule["rule_id"], now=NOW)

    @staticmethod
    def item(n: int, title: str = "Acme Cache latency report", head: str = "", **kw) -> dict:
        return {"title": f"{title} {n}", "link": f"https://example.com/post/{n}", "head": head, "date": None, **kw}

    def check(self, items_by_feed, **kw):
        return premises_watch.check_premises(self.topic, items_by_feed=items_by_feed, now=NOW, **kw)

    def events(self) -> list[dict]:
        return premises_watch.list_events(self.topic)

    def assertWatchUntouched(self):
        self.assertEqual((self.topic / "watch.tsv").read_bytes(), self.watch_bytes)


class RuleWorkflowTests(PremisesCase):
    def test_propose_stores_a_proposed_rule(self):
        rule = self.propose(note="メモ")
        self.assertEqual((rule["rule_id"], rule["status"], rule["schema_version"]), ("PW1", "proposed", 1))
        self.assertEqual(premises_watch.list_rules(self.topic), [rule])
        self.assertEqual(self.propose(premise_id="A1", entities=["Other"], metrics=["cost"])["rule_id"], "PW2")

    def test_validation_rejects_bad_proposals(self):
        cases = [
            {"feed_url": "https://elsewhere.example/feed"},        # watch.tsv に無い
            {"feed_url": ""},
            {"premise_id": "A9"},                                   # 台帳に無い
            {"premise_id": "a1"},
            {"premise_id": "A01"},
            {"entities": []}, {"metrics": []}, {"entities": [""]}, {"metrics": ["  "]}, {"entities": "Acme"},
            {"entities": ["x\u202e"]}, {"note": "n" * 301}, {"rule_id": "bad"},
        ]
        for fields in cases:
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.propose(**fields)
        self.assertEqual(premises_watch.list_rules(self.topic), [])

    def test_require_ledger_false_checks_the_format_only(self):
        self.assertEqual(self.propose(premise_id="A7", require_ledger=False)["premise_id"], "A7")
        with self.assertRaises(ValueError):
            self.propose(premise_id="X7", require_ledger=False)

    def test_duplicate_rules_and_rule_ids_are_refused(self):
        self.propose()
        with self.assertRaises(ValueError):
            self.propose(entities=["ACME cache"], metrics=["Latency"])
        with self.assertRaises(ValueError):
            self.propose(entities=["Other"], rule_id="PW1")

    def test_state_transitions(self):
        rule_id = self.propose()["rule_id"]
        with self.assertRaises(ValueError):
            premises_watch.pause_rule(self.topic, rule_id)             # 承認前は止められない
        approved = premises_watch.approve_rule(self.topic, rule_id, approved_by="reviewer", now=NOW)
        self.assertEqual((approved["status"], approved["approved_by"]), ("approved", "reviewer"))
        self.assertEqual(premises_watch.pause_rule(self.topic, rule_id, now=NOW)["status"], "paused")
        self.assertEqual(premises_watch.approve_rule(self.topic, rule_id, now=NOW)["status"], "approved")
        self.assertEqual(premises_watch.reject_rule(self.topic, rule_id, reason="不要", now=NOW)["status"], "rejected")
        for action in (lambda: premises_watch.approve_rule(self.topic, rule_id),
                       lambda: premises_watch.reject_rule(self.topic, rule_id),
                       lambda: premises_watch.approve_rule(self.topic, "PW99")):
            with self.assertRaises(ValueError):
                action()
        self.assertEqual(premises_watch.list_rules(self.topic, status="rejected")[0]["rejected_reason"], "不要")

    def test_approval_requires_the_feed_to_still_be_watched(self):
        rule_id = self.propose()["rule_id"]
        (self.topic / "watch.tsv").write_text("# 種類\t名前\tフィード\t元の URL\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            premises_watch.approve_rule(self.topic, rule_id)
        self.assertEqual(premises_watch.list_rules(self.topic)[0]["status"], "proposed")

    def test_corrupt_rules_file_is_refused_and_not_overwritten(self):
        self.propose()
        path = self.topic / premises_watch.PREMISES_FILE
        broken = path.read_text(encoding="utf-8") + "{broken\n"
        path.write_text(broken, encoding="utf-8")
        for action in (lambda: self.propose(entities=["Other"]), lambda: premises_watch.list_rules(self.topic),
                       lambda: self.check({})):
            with self.assertRaises(ValueError):
                action()
        self.assertEqual(path.read_text(encoding="utf-8"), broken)

    def test_unknown_schema_version_is_refused(self):
        (self.topic / premises_watch.PREMISES_FILE).write_text('{"schema_version": 2}\n', encoding="utf-8")
        with self.assertRaises(ValueError):
            premises_watch.list_rules(self.topic)


class CheckTests(PremisesCase):
    def test_only_approved_rules_notify(self):
        rule_id = self.propose()["rule_id"]
        feed = {FEED: [self.item(1)]}
        self.assertEqual(self.check(feed)["new_count"], 0)                 # proposed
        premises_watch.approve_rule(self.topic, rule_id, now=NOW)
        premises_watch.pause_rule(self.topic, rule_id, now=NOW)
        self.assertEqual(self.check(feed)["new_count"], 0)                 # paused
        premises_watch.approve_rule(self.topic, rule_id, now=NOW)
        premises_watch.reject_rule(self.topic, rule_id, now=NOW)
        self.assertEqual(self.check(feed)["new_count"], 0)                 # rejected
        self.assertEqual(self.events(), [])
        self.assertFalse((self.topic / premises_watch.EVENTS_FILE).exists())

    def test_conjunction_needs_entity_and_metric(self):
        self.approved()
        items = [
            {"title": "Acme Cache news", "link": "https://example.com/p/entity-only", "head": "nothing else"},
            {"title": "Generic latency study", "link": "https://example.com/p/metric-only", "head": "no vendor"},
            {"title": "Release notes", "link": "https://example.com/p/both", "head": "ACME CACHE cuts LATENCY"},
        ]
        result = self.check({FEED: items})
        self.assertEqual(result["new_count"], 1)
        event = result["new_events"][0]
        self.assertEqual(event["item_url"], "https://example.com/p/both")
        self.assertEqual((event["status"], event["label"]), ("unjudged", premises_watch.LABEL_UNJUDGED))
        self.assertEqual(event["label"], "関連新着あり（未判定）")
        self.assertEqual((event["event_id"], event["rule_id"], event["premise_id"]), ("PEV1", "PW1", "A1"))
        self.assertEqual((event["matched_entities"], event["matched_metrics"]), (["Acme Cache"], ["latency"]))
        self.assertEqual(self.events(), [event])

    def test_items_by_feed_must_be_an_object_of_lists(self):
        self.approved()
        for bad in ([1, 2], "x", 5, {FEED: "not a list"}, {FEED: {"title": "x"}}, {1: []}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.check(bad)
        self.assertEqual(self.events(), [])
        self.assertEqual(self.check(None, fetcher=lambda url: [])["new_count"], 0)

    def test_the_command_line_reports_a_wrong_items_shape_without_a_traceback(self):
        self.approved()
        items = self.topic.parent / "bad-items.json"
        items.write_text("[1, 2]", encoding="utf-8")
        result = run_script("premises_watch.py", "check", self.topic, "--items-json", str(items))
        out, err = text_of(result)
        self.assertEqual(result.returncode, 1)
        self.assertIn("失敗: ValueError", err)
        self.assertNotIn("Traceback", err)

    def test_matching_ignores_case_and_unicode_composition(self):
        self.approved(entities=["ガ行"], metrics=["遅延"])
        decomposed = unicodedata.normalize("NFD", "ガ行の遅延が下がった")
        self.assertNotEqual(decomposed, "ガ行の遅延が下がった")
        result = self.check({FEED: [{"title": decomposed, "link": "https://example.com/p/1", "head": ""}]})
        self.assertEqual(result["new_count"], 1)

    def test_duplicates_are_suppressed_across_runs_and_url_variants(self):
        self.approved()
        first = self.check({FEED: [self.item(1)]})
        variant = {"title": "Acme Cache latency again", "head": "", "link": "http://www.example.com/post/1/?utm_source=x"}
        second = self.check({FEED: [self.item(1), variant]})
        self.assertEqual((first["new_count"], second["new_count"]), (1, 0))
        self.assertEqual(len(self.events()), 1)

    def test_cap_of_five_per_run_carries_the_rest_over(self):
        self.approved()
        items = [self.item(n) for n in range(1, 9)]
        first = self.check({FEED: items})
        self.assertEqual((first["new_count"], first["deferred_count"]), (5, 3))
        self.assertEqual(premises_watch.MAX_NOTIFICATIONS_PER_RUN, 5)
        second = self.check({FEED: items})
        self.assertEqual((second["new_count"], second["deferred_count"]), (3, 0))
        urls = [e["item_url"] for e in self.events()]
        self.assertEqual(len(urls), 8)
        self.assertEqual(len(set(urls)), 8)
        self.assertEqual([e["event_id"] for e in self.events()], [f"PEV{n}" for n in range(1, 9)])
        third = self.check({FEED: items})
        self.assertEqual((third["new_count"], third["deferred_count"]), (0, 0))

    def test_cap_is_shared_across_rules(self):
        self.approved()
        self.approved(feed_url=FEED_B, entities=["Beta"], metrics=["cost"])
        feeds = {FEED: [self.item(n) for n in range(1, 4)],
                 FEED_B: [{"title": f"Beta cost {n}", "link": f"https://example.org/b/{n}", "head": ""}
                          for n in range(1, 5)]}
        result = self.check(feeds)
        self.assertEqual((result["new_count"], result["deferred_count"]), (5, 2))
        self.assertEqual(self.check(feeds)["new_count"], 2)

    def test_unregistered_feed_is_skipped_with_a_warning(self):
        self.approved()
        (self.topic / "watch.tsv").write_text("# 種類\t名前\tフィード\t元の URL\n", encoding="utf-8")
        result = self.check({FEED: [self.item(1)]})
        self.assertEqual(result["new_count"], 0)
        self.assertEqual([w["code"] for w in result["warnings"]], ["feed_unregistered"])

    def test_feed_failures_are_isolated(self):
        self.approved()
        self.approved(feed_url=FEED_B, entities=["Beta"], metrics=["cost"])

        def fetcher(url):
            if url == FEED:
                raise SystemExit("RSS が見つからない")
            return [{"title": "Beta cost report", "link": "https://example.org/b/1", "head": ""}]

        result = premises_watch.check_premises(self.topic, fetcher=fetcher, now=NOW)
        self.assertEqual(result["new_count"], 1)
        self.assertEqual([w["code"] for w in result["warnings"]], ["feed_failed"])

    def test_items_without_a_usable_link_are_skipped_and_titles_are_cleaned(self):
        self.approved()
        items = [{"title": "Acme Cache latency", "link": "", "head": ""},
                 {"title": "Acme Cache latency", "link": "javascript:alert(1)", "head": ""},
                 {"title": "Acme Cache latency\u202e\x00\nspoofed", "link": "https://example.com/p/ok", "head": ""},
                 "not a dict"]
        result = self.check({FEED: items})
        self.assertEqual(result["new_count"], 1)
        self.assertEqual(result["new_events"][0]["title"], "Acme Cache latency spoofed")

    def test_missing_feed_in_supplied_items_is_reported(self):
        self.approved()
        result = self.check({})
        self.assertEqual(result["new_count"], 0)
        self.assertEqual([w["code"] for w in result["warnings"]], ["feed_not_supplied"])

    def test_watch_tsv_is_never_modified(self):
        rule_id = self.propose()["rule_id"]
        premises_watch.approve_rule(self.topic, rule_id, now=NOW)
        stat_before = (self.topic / "watch.tsv").stat()
        self.check({FEED: [self.item(1, link=PRIMARY_URL)]})
        premises_watch.escalate_event(self.topic, "PEV1", quote={"file": "a.md", "line": 2,
                                                                 "text": "Latency dropped to 42 ms"}, now=NOW)
        self.assertWatchUntouched()
        self.assertEqual((self.topic / "watch.tsv").stat().st_mtime_ns, stat_before.st_mtime_ns)


class EscalationTests(PremisesCase):
    def setUp(self):
        super().setUp()
        self.approved()
        # PEV1 は一次原文 a.md の URL そのもの、PEV2 は無関係の記事
        self.check({FEED: [self.item(1, link=PRIMARY_URL), self.item(2)]})
        self.quote = {"file": "a.md", "line": 2, "text": "Latency dropped to 42 ms"}

    def assertStillUnjudged(self, event_id="PEV1"):
        event = next(e for e in self.events() if e["event_id"] == event_id)
        self.assertEqual((event["status"], event["label"]), ("unjudged", premises_watch.LABEL_UNJUDGED))
        self.assertNotIn("evidence", event)

    def test_verified_quote_from_saved_source_escalates(self):
        event = premises_watch.escalate_event(self.topic, "PEV1", quote=self.quote, now=NOW)
        self.assertEqual((event["status"], event["label"]), ("reverify_required", "要再検証"))
        self.assertEqual(event["evidence"]["quote"], self.quote)
        self.assertEqual(event["evidence"]["url_key"], "https://example.com/a")
        self.assertRegex(event["evidence"]["sha256"], r"^[0-9a-f]{64}$")
        self.assertEqual(self.events()[0]["status"], "reverify_required")
        self.assertEqual(self.events()[1]["status"], "unjudged")

    def test_an_unrelated_saved_primary_cannot_escalate_the_event(self):
        with self.assertRaises(ValueError) as caught:
            premises_watch.escalate_event(self.topic, "PEV2", quote=self.quote)  # PEV2 は a.md と無関係の記事
        self.assertIn("通知の記事", str(caught.exception))
        self.assertStillUnjudged("PEV2")

    def test_a_secondary_source_cannot_escalate(self):
        with (self.topic / "fetch-log.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(jsonl({"name": "s", "url": "https://example.com/s", "file": "s.md", "status": "OK",
                                "at": NOW, "origin": "https://origin.example/unsaved"}))
        (self.topic / "sources" / "s.md").write_text(SOURCE_A, encoding="utf-8")
        self.check({FEED: [self.item(3, link="https://example.com/s")]})
        with self.assertRaises(ValueError) as caught:
            premises_watch.escalate_event(self.topic, "PEV3", quote={**self.quote, "file": "s.md"})
        self.assertIn("一次資料", str(caught.exception))
        self.assertStillUnjudged("PEV3")

    def test_an_article_resting_on_the_saved_primary_may_escalate_through_its_origin(self):
        with (self.topic / "fetch-log.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(jsonl({"name": "p9", "url": "https://example.com/post/9", "file": "p9.md", "status": "OK",
                                "at": NOW, "origin": PRIMARY_URL}))
        (self.topic / "sources" / "p9.md").write_text("Reprint of the primary report.\n", encoding="utf-8")
        self.check({FEED: [self.item(9)]})
        event = premises_watch.escalate_event(self.topic, "PEV3", quote=self.quote, now=NOW)
        self.assertEqual((event["status"], event["evidence"]["url_key"]), ("reverify_required", "https://example.com/a"))

    def test_escalation_through_an_unknown_origin_is_refused(self):
        with (self.topic / "fetch-log.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(jsonl({"name": "p9", "url": "https://example.com/post/9", "file": "p9.md", "status": "OK",
                                "at": NOW, "origin": "unknown"}))
        (self.topic / "sources" / "p9.md").write_text("Reprint without a known source.\n", encoding="utf-8")
        self.check({FEED: [self.item(9)]})
        with self.assertRaises(ValueError):
            premises_watch.escalate_event(self.topic, "PEV3", quote=self.quote)
        self.assertStillUnjudged("PEV3")

    def test_unsaved_or_failed_sources_are_refused(self):
        for file in ("stray.md", "gone.md", "missing.md"):
            with self.subTest(file=file), self.assertRaises(ValueError):
                premises_watch.escalate_event(self.topic, "PEV1", quote={**self.quote, "file": file})
        self.assertStillUnjudged()

    def test_paraphrased_or_altered_quote_is_refused(self):
        for quote in ({**self.quote, "text": "Latency fell sharply after the fix"},
                      {**self.quote, "text": "Latency dropped to 99 ms"},
                      {**self.quote, "text": "Latency dropped to 42 ms and then to 43 ms"}):
            with self.subTest(quote=quote), self.assertRaises(ValueError):
                premises_watch.escalate_event(self.topic, "PEV1", quote=quote)
        self.assertStillUnjudged()

    def test_malformed_quotes_and_unknown_events_are_refused(self):
        for quote in ({}, {"file": "a.md"}, "text", {**self.quote, "extra": 1}, {**self.quote, "file": "../x"}):
            with self.subTest(quote=quote), self.assertRaises(ValueError):
                premises_watch.escalate_event(self.topic, "PEV1", quote=quote)
        with self.assertRaises(ValueError):
            premises_watch.escalate_event(self.topic, "PEV99", quote=self.quote)
        self.assertStillUnjudged()

    def test_only_unjudged_events_can_be_escalated_or_dismissed(self):
        premises_watch.escalate_event(self.topic, "PEV1", quote=self.quote, now=NOW)
        with self.assertRaises(ValueError):
            premises_watch.escalate_event(self.topic, "PEV1", quote=self.quote)
        with self.assertRaises(ValueError):
            premises_watch.dismiss_event(self.topic, "PEV1")

    def test_dismiss_marks_the_event(self):
        event = premises_watch.dismiss_event(self.topic, "PEV2", reason="無関係", now=NOW)
        self.assertEqual((event["status"], event["label"]), ("dismissed", premises_watch.LABEL_DISMISSED))
        self.assertEqual(self.events()[1]["dismissed_reason"], "無関係")
        with self.assertRaises(ValueError):
            premises_watch.escalate_event(self.topic, "PEV2", quote=self.quote)


class PremisesCliTests(PremisesCase):
    def run_cli(self, *args):
        result = run_script("premises_watch.py", *args)
        return result.returncode, result.stdout.decode("utf-8"), result.stderr.decode("utf-8")

    def test_full_flow_through_the_command_line(self):
        code, out, err = self.run_cli("propose", self.topic, "--premise", "A1", "--feed", FEED,
                                      "--entity", "Acme Cache", "--metric", "latency")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["rule_id"], "PW1")
        items = self.topic.parent / "items.json"
        items.write_text(json.dumps({FEED: [self.item(1, link=PRIMARY_URL)]}), encoding="utf-8")
        code, out, _ = self.run_cli("check", self.topic, "--items-json", str(items))
        self.assertEqual(json.loads(out)["new_count"], 0)                          # 未承認
        self.assertEqual(self.run_cli("approve", self.topic, "PW1", "--approved-by", "reviewer")[0], 0)
        code, out, _ = self.run_cli("check", self.topic, "--items-json", str(items))
        self.assertEqual(json.loads(out)["new_events"][0]["label"], "関連新着あり（未判定）")
        code, out, _ = self.run_cli("list", self.topic, "--events")
        self.assertEqual(json.loads(out)[0]["status"], "unjudged")
        code, out, err = self.run_cli("escalate", self.topic, "PEV1", "--quote-json",
                                      json.dumps({"file": "a.md", "line": 2, "text": "Latency dropped to 42 ms"}))
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["label"], "要再検証")
        self.assertWatchUntouched()

    def test_refusals_exit_with_one_and_abbreviations_are_not_accepted(self):
        code, _, err = self.run_cli("approve", self.topic, "PW1")
        self.assertEqual(code, 1)
        self.assertIn("失敗", err)
        self.assertEqual(self.run_cli("propose", self.topic, "--prem", "A1", "--feed", FEED, "--entity", "a",
                                      "--metric", "b")[0], 2)
        code, _, _ = self.run_cli("dismiss", self.topic, "PEV1")
        self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
