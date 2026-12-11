"""詳細レポート（digest.py）と、その記録を作る fetch.py・chain.py の口を検査する。"""

import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/imozuru/scripts"


def load(name):
    spec = importlib.util.spec_from_file_location(f"digest_{name}", SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


digest = load("digest")
fetch = load("fetch")
chain = load("chain")

SOURCE = "Sunlight is scattered by air molecules.\nBlue light scatters more than red light.\n"


def sentence(text, line=2, quote="Blue light scatters more than red light."):
    return {"text": text, "quotes": [{"file": "paper.txt", "line": line, "text": quote}]}


def level():
    return {"summary": [sentence("青い光ほど強く散らばる。")],
            "terms": [{"term": "散乱", "sentences": [sentence("光が粒に当たって向きを変えること。", 1,
                                                              "Sunlight is scattered by air molecules.")]}],
            "answers": [{"claim": "なぜ赤いか", "sentences": [sentence("青が先に散って赤が残る。")]}]}


class DigestTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.topic = Path(tmp.name) / "sunset"
        (self.topic / "sources").mkdir(parents=True)
        (self.topic / "sources" / "paper.txt").write_text(SOURCE, encoding="utf-8")
        self.data = {"title": "夕焼け", "question": "なぜ赤いか", "stopped": "論点に原文が付いた",
                     "levels": {"lv1": level(), "lv2": level(), "lv3": level()},
                     "people_places": [sentence("散乱の論文がある。")],
                     "unresolved": ["雲の色は調べていない"]}

    def build(self, *extra):
        (self.topic / "digest.json").write_text(json.dumps(self.data, ensure_ascii=False), encoding="utf-8")
        out = io.StringIO()
        with patch.object(sys, "argv", ["digest.py", str(self.topic), *extra]), contextlib.redirect_stdout(out):
            code = digest.main()
        return code, out.getvalue()

    def add(self, payload, *flags):
        out = io.StringIO()
        with patch.object(sys, "argv", ["digest.py", "add", str(self.topic), *flags]), \
                patch.object(sys, "stdin", io.StringIO(json.dumps(payload, ensure_ascii=False))), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            return digest.main()

    def build_report(self):
        data = {"title": "夕焼け", "question": "なぜ赤いか", "stopped": "照合済み",
                "claims": [{"claim": "散乱", "status": "根拠あり", "quotes": sentence("")["quotes"]}]}
        (self.topic / "extracts.json").write_text(json.dumps(data), encoding="utf-8")
        with patch.object(sys, "argv", ["report.py", str(self.topic)]), contextlib.redirect_stdout(io.StringIO()):
            return digest.report.main()

    def test_cited_digest_builds_page_with_both_levels(self):
        code, _ = self.build()
        self.assertEqual(code, 0)
        page = (self.topic / "digest.html").read_text(encoding="utf-8")
        for name in ("Lv1", "Lv2", "Lv3", "調べたこと", "調査を区切った理由"):
            self.assertIn(name, page)
        self.assertIn("Blue light scatters more than red light.", page)

    def test_sentence_without_quote_is_rejected(self):
        self.data["levels"]["lv1"]["summary"].append({"text": "根拠の無い文。", "quotes": []})
        code, out = self.build()
        self.assertEqual(code, 1)
        self.assertIn("根拠の引用が無い", out)
        self.assertFalse((self.topic / "digest.html").exists())

    def test_paraphrased_quote_is_rejected(self):
        self.data["levels"]["lv2"]["answers"][0]["sentences"] = [
            sentence("言い換え。", 2, "Blue light is scattered more strongly.")]
        code, out = self.build()
        self.assertEqual(code, 1)
        self.assertIn("原文に見つからない引用", out)

    def test_quote_outside_sources_is_rejected(self):
        self.data["people_places"] = [sentence("外。", 1, "x") | {"quotes": [{"file": "../digest.json", "line": 1, "text": "{"}]}]
        code, _ = self.build()
        self.assertEqual(code, 1)

    def test_both_levels_are_required(self):
        del self.data["levels"]["lv3"]
        code, out = self.build()
        self.assertEqual(code, 1)
        self.assertIn("Lv3が無い", out)

    def test_failed_build_keeps_prior_page(self):
        (self.topic / "digest.html").write_text("Previous", encoding="utf-8")
        self.data["levels"]["lv1"]["summary"] = []
        code, _ = self.build()
        self.assertEqual(code, 1)
        self.assertEqual((self.topic / "digest.html").read_text(encoding="utf-8"), "Previous")

    def test_records_list_every_hit_empty_queries_and_fetch_status(self):
        self.assertEqual(self.add([
            {"query": "why is the sunset red", "hits": [
                {"title": "Paper", "url": "http://www.example.test/paper/"},
                {"title": "Blog", "url": "https://blog.example.test/a"},
                {"title": "Gone", "url": "https://gone.example.test/"}]},
            {"query": "夕焼け 赤い 理由 論文", "hits": []}], "--round", "0", "--by", "検索役A"), 0)
        (self.topic / "fetch-log.jsonl").write_text(
            json.dumps({"url": "https://example.test/paper", "name": "paper", "status": "OK", "file": "paper.txt"}) + "\n"
            + json.dumps({"url": "https://gone.example.test", "name": "gone", "status": "FAIL", "reason": "404"}) + "\n"
            + json.dumps({"url": "https://other.example.test/x", "name": "x", "status": "OK", "file": "x.md"}) + "\n",
            encoding="utf-8")
        code, _ = self.build()
        self.assertEqual(code, 0)
        page = (self.topic / "digest.html").read_text(encoding="utf-8")
        self.assertIn("検索 2本・ヒット 3件・空振り 1本", page)
        self.assertIn("ヒット0", page)
        self.assertIn("未取得", page)
        self.assertIn("取得失敗", page)
        self.assertIn("paper.txt", page)
        # 検索で挙がっていない取得も隠さず出す
        self.assertIn("other.example.test/x", page)
        self.assertIn('href="http://www.example.test/paper/" target="_blank" rel="noopener noreferrer"', page)

    def test_malformed_hit_urls_build_as_text_and_unknown_host(self):
        urls = ("https://example.test＃evil/", "https://example.test：443/", "https://[example.test/")
        record = {"round": 1, "query": "壊れた URL", "hits": [{"title": u, "url": u} for u in urls]}
        (self.topic / "queries.jsonl").write_text(json.dumps(record), encoding="utf-8")
        self.assertEqual(self.build()[0], 0)
        page = (self.topic / "digest.html").read_text(encoding="utf-8")
        self.assertIn('<th scope="row">?</th>', page)
        self.assertIn("<td>3</td>", page)
        for url in urls:
            self.assertIn(url, page)
            self.assertNotIn(f'href="{url}"', page)

    def test_loaded_records_reject_non_integer_round_and_keep_prior_page(self):
        prior = self.topic / "digest.html"
        prior.write_text("Previous", encoding="utf-8")
        for rnd in ('<img src=x onerror="alert(1)">', True, None, 1.5):
            with self.subTest(round=rnd):
                (self.topic / "queries.jsonl").write_text(
                    json.dumps({"round": rnd, "query": "q", "by": "a", "method": "m", "hits": []}), encoding="utf-8")
                with contextlib.redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(self.build()[0], 1)
                self.assertIn("queries.jsonl", err.getvalue())
                self.assertIn("周（round）が整数でない", err.getvalue())
                self.assertEqual(prior.read_text(encoding="utf-8"), "Previous")

    def test_record_round_is_escaped_on_output(self):
        rnd = "<img src=x onerror=alert(1)>"
        page = digest.records_html([{"round": rnd, "query": "q", "by": "a", "method": "m", "hits": []}], {})
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;周目", page)
        self.assertNotIn(rnd, page)

    def test_page_writes_ignore_planted_old_temp_symlinks(self):
        for name, build in (("digest", self.build), ("report", self.build_report)):
            with self.subTest(page=name):
                victim = self.topic.parent / f"keep-{name}.txt"
                victim.write_text("Keep", encoding="utf-8")
                planted = self.topic / f".{name}.html.tmp"
                try:
                    planted.symlink_to(victim)
                except OSError as exc:
                    # 飛ばすのは、管理者でない Windows で権限が無いとき（WinError 1314）だけ。ほかの失敗は落とす
                    if getattr(exc, "winerror", None) != 1314:
                        raise
                    self.skipTest(f"Symlinks unavailable: {exc}")
                build()
                self.assertEqual(victim.read_text(encoding="utf-8"), "Keep")
                self.assertTrue(planted.is_symlink())
                self.assertIn("<!doctype html>", (self.topic / f"{name}.html").read_text(encoding="utf-8"))

    def test_failed_page_replace_cleans_temp_and_keeps_prior_page(self):
        for name, module, build in (("digest", digest, self.build), ("report", digest.report, self.build_report)):
            with self.subTest(page=name):
                prior = self.topic / f"{name}.html"
                prior.write_text("Previous", encoding="utf-8")
                with patch.object(module.os, "replace", side_effect=OSError("replace failed")):
                    with self.assertRaisesRegex(OSError, "replace failed"):
                        build()
                self.assertEqual(prior.read_text(encoding="utf-8"), "Previous")
                self.assertEqual(list(self.topic.glob(f".{name}.html.*")), [])

    def test_non_http_hit_is_not_linked(self):
        self.add([{"query": "q", "hits": [{"title": "bad", "url": "javascript:alert(1)"}]}], "--round", "1")
        self.build()
        page = (self.topic / "digest.html").read_text(encoding="utf-8")
        self.assertNotIn('href="javascript:', page)

    def test_quiz_answer_needs_quote(self):
        self.data["levels"]["lv1"]["quiz"] = [{"q": "なぜ赤い？", "answer": [{"text": "根拠なし", "quotes": []}]}]
        code, out = self.build()
        self.assertEqual(code, 1)
        self.assertIn("問い", out)
        self.data["levels"]["lv1"]["quiz"] = [{"q": "なぜ赤い？", "answer": [sentence("青が先に散る。")]}]
        code, _ = self.build()
        self.assertEqual(code, 0)
        self.assertIn("理解の確認", (self.topic / "digest.html").read_text(encoding="utf-8"))

    def test_claim_status_is_checked(self):
        self.data["claims"] = [{"claim": "仕組み", "status": "たぶん"}]
        self.assertEqual(self.build()[0], 1)
        self.data["claims"] = [{"claim": "仕組み", "status": "一部のみ"}]
        self.assertEqual(self.build()[0], 0)
        # 2026-10-21 より前の言葉も読み替えて通す
        self.data["claims"] = [{"claim": "仕組み", "status": "一部だけ"}]
        self.assertEqual(self.build()[0], 0)
        self.assertIn(">一部のみ<", (self.topic / "digest.html").read_text(encoding="utf-8"))

    def test_script_is_allowed_only_by_its_hash(self):
        import base64
        import hashlib
        self.build()
        page = (self.topic / "digest.html").read_text(encoding="utf-8")
        h = base64.b64encode(hashlib.sha256(digest.REMEMBER_JS.encode()).digest()).decode()
        self.assertIn(f"script-src 'sha256-{h}'", page)
        self.assertNotIn("script-src 'unsafe-inline'", page)

    def test_sites_table_counts_saved_and_failed(self):
        self.add([{"query": "q", "hits": [{"title": "a", "url": "https://a.example.test/1"},
                                          {"title": "b", "url": "https://a.example.test/2"}]}], "--round", "0")
        (self.topic / "fetch-log.jsonl").write_text(
            json.dumps({"url": "https://a.example.test/1", "name": "a", "status": "OK", "file": "a.md"}) + "\n"
            + json.dumps({"url": "https://a.example.test/2", "name": "b", "status": "FAIL", "reason": "403"}) + "\n",
            encoding="utf-8")
        self.build()
        page = (self.topic / "digest.html").read_text(encoding="utf-8")
        self.assertIn('<th scope="row">a.example.test</th>', page)
        self.assertIn("<td>2</td><td>1</td><td>1</td>", page)

    def test_add_rejects_record_without_hits_array(self):
        self.assertEqual(self.add([{"query": "q"}], "--round", "1"), 1)
        self.assertEqual(self.add([{"query": "q", "hits": []}]), 1)  # 周が無い
        self.assertFalse((self.topic / "queries.jsonl").exists())


class QueriesJsonlRobustnessTests(unittest.TestCase):
    """CONC-04: queries.jsonl への追記はロックの下で行い、1 行が壊れても記録の全体を読み続ける。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.topic = Path(tmp.name) / "topic"
        self.topic.mkdir()
        self.path = self.topic / "queries.jsonl"

    def record(self, n):
        return {"query": f"q{n}", "hits": [{"title": "t", "url": f"https://e.example/{n}"}]}

    def test_load_jsonl_skips_broken_lines_and_says_so(self):
        good = json.dumps(self.record(1)).encode("utf-8")
        self.path.write_bytes(good + b"\n" + b'{"query": "cut' + b"\n" + b"\xff\xfe\n" + b"[1, 2]\n" + b"\n"
                              + json.dumps(self.record(2)).encode("utf-8") + b"\r\n" + b'{"query": "last')
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rows = digest.load_jsonl(self.path)
        self.assertEqual([r["query"] for r in rows], ["q1", "q2"])
        self.assertIn("queries.jsonl", err.getvalue())
        self.assertIn("4 行", err.getvalue())

    def test_a_clean_file_prints_no_warning(self):
        self.path.write_text(json.dumps(self.record(1)) + "\n", encoding="utf-8")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(len(digest.load_jsonl(self.path)), 1)
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(digest.load_jsonl(self.topic / "none.jsonl"), [])

    def test_a_broken_last_line_does_not_stop_the_digest_from_reading_the_rest(self):
        digest.append_records(self.topic, [digest.normalize_record(self.record(1), 0, "a")])
        with self.path.open("ab") as f:
            f.write(b'{"query": "cut off here')
        digest.append_records(self.topic, [digest.normalize_record(self.record(2), 0, "a")])
        with contextlib.redirect_stderr(io.StringIO()):
            rows = digest.load_jsonl(self.path)
        self.assertEqual([r["query"] for r in rows], ["q1", "q2"])

    def test_concurrent_appends_never_interleave(self):
        barrier = threading.Barrier(8)

        def work(n):
            barrier.wait()
            for i in range(10):
                digest.append_records(self.topic, [digest.normalize_record(self.record(n * 100 + i), 0, "w")])

        threads = [threading.Thread(target=work, args=(n,)) for n in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rows = digest.load_jsonl(self.path)
        self.assertEqual(len(rows), 80)
        self.assertEqual(err.getvalue(), "")

    def test_symlinked_queries_file_is_not_written(self):
        target = self.topic.parent / "elsewhere.jsonl"
        target.write_text("", encoding="utf-8")
        try:
            self.path.symlink_to(target)
        except (NotImplementedError, OSError) as exc:
            self.skipTest(f"Symlinks unavailable: {exc}")
        with self.assertRaises(OSError):
            digest.append_records(self.topic, [digest.normalize_record(self.record(1), 0, "a")])
        self.assertEqual(target.read_text(encoding="utf-8"), "")

    def test_records_from_chain_log_use_the_same_locked_path(self):
        work = {"id": "https://openalex.org/W1", "display_name": "Paper", "doi": "https://doi.org/10.1/x"}
        chain.log(str(self.topic), 1, "cites", "W9", [work])
        chain.log(str(self.topic), 1, "cites", "W9", [work])
        self.assertEqual(len(digest.load_jsonl(self.path)), 2)
        self.assertTrue((self.topic / ".queries.jsonl.lock").exists())


class FetchLogTests(unittest.TestCase):
    def test_fetch_result_is_recorded_beside_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            sources = Path(tmp) / "topic" / "sources"
            with patch.object(sys, "argv", ["fetch.py", str(sources), "x", "file:///etc/passwd"]), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(fetch.main(), 1)
            rows = [json.loads(l) for l in (sources.parent / "fetch-log.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(rows[0]["status"], "FAIL")
            self.assertEqual(rows[0]["url"], "file:///etc/passwd")
            self.assertIsNotNone(datetime.fromisoformat(rows[0]["at"]).tzinfo)  # 並べ替えに使う時刻
            self.assertEqual(list(sources.iterdir()), [])

    def test_fetch_log_is_skipped_outside_a_sources_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "elsewhere"
            with patch.object(sys, "argv", ["fetch.py", str(target), "x", "file:///etc/passwd"]), \
                    contextlib.redirect_stdout(io.StringIO()):
                fetch.main()
            self.assertFalse((Path(tmp) / "fetch-log.jsonl").exists())


class ChainLogTests(unittest.TestCase):
    def test_chain_log_filters_untrusted_url_fields(self):
        works = [
            {"doi": 123, "id": "https://openalex.org/W1", "best_oa_location": {"pdf_url": 42}},
            {"doi": {"url": "bad"}, "id": "https://openalex.org/W2", "best_oa_location": {"pdf_url": {}}},
            {"doi": "javascript:alert(1)", "id": "https://openalex.org/W3", "best_oa_location": "bad"},
            {"doi": "https://[bad", "id": "https://openalex.org/W4", "best_oa_location": {"pdf_url": "file:///x"}},
            {"doi": None, "id": 123}, {"doi": {}, "id": {}},
            {"doi": "ftp://example.test/x", "id": "javascript:alert(1)"}]
        with tempfile.TemporaryDirectory() as tmp:
            chain.log(tmp, 1, "find", "q", works)
            record = json.loads((Path(tmp) / "queries.jsonl").read_text(encoding="utf-8"))
        self.assertEqual([h["url"] for h in record["hits"]], [f"https://openalex.org/W{i}" for i in range(1, 5)])
        self.assertTrue(all("also" not in h for h in record["hits"]))
        self.assertEqual(record, digest.normalize_record(record, None, None))

    def test_chain_log_validates_record_before_appending(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, "周（round）が整数でない"):
                chain.log(tmp, "<b>1</b>", "find", "q", [])
            self.assertFalse((Path(tmp) / "queries.jsonl").exists())

    def test_chain_log_records_listed_works(self):
        works = {"meta": {"count": 1}, "results": [
            {"id": "https://openalex.org/W1", "display_name": "Rayleigh", "publication_year": 1871,
             "cited_by_count": 9, "doi": "https://doi.org/10.1/x",
             "best_oa_location": {"pdf_url": "https://example.test/x.pdf"}}]}
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(chain, "resolve", return_value={"id": "https://openalex.org/W9"}), \
                    patch.object(chain, "get", return_value=works), \
                    patch.object(sys, "argv", ["chain.py", "cites", "W9", "--log", tmp, "--round", "2"]), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(chain.main(), 0)
            row = json.loads((Path(tmp) / "queries.jsonl").read_text(encoding="utf-8"))
            self.assertEqual((row["round"], row["method"], row["by"]), (2, "cites", "chain.py"))
            self.assertEqual(row["hits"][0]["url"], "https://doi.org/10.1/x")
            self.assertEqual(row["hits"][0]["also"], ["https://example.test/x.pdf"])

    def test_chain_log_requires_round(self):
        with patch.object(sys, "argv", ["chain.py", "cites", "W9", "--log", "/tmp/x"]), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(chain.main(), 2)


if __name__ == "__main__":
    unittest.main()
