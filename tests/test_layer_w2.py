"""v4 の W2: 落ちても壊れない書き込み・原文の索引（corpus.py）・ジョブの受け渡し（jobs.py）・URL の4状態を検査する。

W1 で _core.py に集めた判定の上に、次を重ねたものを確認する。
- _core: validate_safe_id・原子的な書き込み・normalize_url_key・URL 4状態の定数
- corpus.py: fetch-log.jsonl と sources/ から作り直せる索引と、Core だけが決める fetch_attempted・saved_verified
- jobs.py: 1試行 = 1ディレクトリ、meta.json を最後に書いて確定する受け渡し
- chain.py・digest.py・ingest.py: 同じ URL の鍵・PDF の到達点を共有していること
"""

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills/imozuru/scripts"
sys.path.insert(0, str(SCRIPTS))
import _core  # noqa: E402
import corpus  # noqa: E402
import jobs  # noqa: E402


def _load(name: str, sibling_fetch=None):
    """他の試験ファイルと状態を共有しないよう、このファイル専用にスクリプトを読み込む。"""
    spec = importlib.util.spec_from_file_location(f"imozuru_w2_{name}", SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {"fetch": sibling_fetch} if sibling_fetch else {}):
        spec.loader.exec_module(module)
    return module


fetch = _load("fetch")
ingest = _load("ingest", fetch)
chain = _load("chain")
digest = _load("digest")


def symlink_or_skip(test, link: Path, target: Path, **kwargs) -> None:
    """symlink を作る。作れない環境（権限の無い Windows など）では、その試験を飛ばす。"""
    try:
        link.symlink_to(target, **kwargs)
    except NotImplementedError as exc:
        test.skipTest(f"Symlinks unavailable: {exc}")
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:
            raise
        test.skipTest(f"Symlinks unavailable: {exc}")


def jsonl(*records: object) -> str:
    return "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)


class TempDirCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()


# ---------------------------------------------------------------------------
# _core
# ---------------------------------------------------------------------------

class SafeIdTests(unittest.TestCase):
    def test_accepts_plain_ids(self):
        for value in ("a", "job-1", "A.b_c", "0", "x" * 64, "round.2-try_3"):
            self.assertEqual(_core.validate_safe_id(value), value)

    def test_rejects_unsafe_ids(self):
        bad = ["", "x" * 65, "..", "a..b", ".a", "-a", "_a", "a/b", "a\\b", "a\x00b", "a\nb", "a\n", " a", "a b",
               "a.", "é", "a\u202eb", "a\u200bb", "a\u2066b", "a\ufeffb", "../x", "a/../b", "C:\\x", "a:b"]
        for value in bad:
            with self.subTest(value=value), self.assertRaises(ValueError):
                _core.validate_safe_id(value)

    def test_rejects_non_strings_and_names_the_label(self):
        for value in (None, 1, b"abc", ["a"]):
            with self.subTest(value=value), self.assertRaises(ValueError):
                _core.validate_safe_id(value)
        with self.assertRaisesRegex(ValueError, "job_id"):
            _core.validate_safe_id("..", label="job_id")


class UrlStateConstantTests(unittest.TestCase):
    def test_four_states_split_between_worker_and_core(self):
        self.assertEqual(_core.URL_STATES, ("candidate", "opened_unverified", "fetch_attempted", "saved_verified"))
        self.assertEqual(_core.WORKER_ALLOWED_URL_STATES, {"candidate", "opened_unverified"})
        self.assertEqual(_core.CORE_ONLY_URL_STATES, {"fetch_attempted", "saved_verified"})
        self.assertEqual(_core.WORKER_ALLOWED_URL_STATES | _core.CORE_ONLY_URL_STATES, set(_core.URL_STATES))
        self.assertFalse(_core.WORKER_ALLOWED_URL_STATES & _core.CORE_ONLY_URL_STATES)


class AtomicWriteTests(TempDirCase):
    def leftovers(self, directory: Path, keep: str) -> list[str]:
        return [p.name for p in directory.iterdir() if p.name != keep]

    def test_writes_text_bytes_and_json(self):
        _core.atomic_write_bytes(self.root / "b.bin", b"\x00\xff")
        _core.atomic_write_text(self.root / "t.txt", "あ\nい\n")
        _core.atomic_write_json(self.root / "j.json", {"k": "日本語", "n": [1, 2]})
        self.assertEqual((self.root / "b.bin").read_bytes(), b"\x00\xff")
        self.assertEqual((self.root / "t.txt").read_bytes(), "あ\nい\n".encode("utf-8"))
        text = (self.root / "j.json").read_text(encoding="utf-8")
        self.assertIn("日本語", text)  # ensure_ascii=False
        self.assertTrue(text.endswith("\n"))
        self.assertEqual(json.loads(text), {"k": "日本語", "n": [1, 2]})
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["b.bin", "j.json", "t.txt"])

    def test_newline_argument_translates_line_breaks(self):
        _core.atomic_write_text(self.root / "crlf.txt", "a\nb\n", newline="\r\n")
        self.assertEqual((self.root / "crlf.txt").read_bytes(), b"a\r\nb\r\n")

    def test_replaces_existing_file_and_leaves_no_temp_file(self):
        target = self.root / "x.txt"
        target.write_text("old", encoding="utf-8")
        _core.atomic_write_text(target, "new")
        self.assertEqual(target.read_text(encoding="utf-8"), "new")
        self.assertEqual(self.leftovers(self.root, "x.txt"), [])

    def test_failure_keeps_old_content_and_removes_temp_file(self):
        target = self.root / "x.txt"
        target.write_text("old", encoding="utf-8")
        with patch("os.replace", side_effect=OSError("disk full")), self.assertRaises(OSError):
            _core.atomic_write_text(target, "new")
        self.assertEqual(target.read_text(encoding="utf-8"), "old")
        self.assertEqual(self.leftovers(self.root, "x.txt"), [])

    def test_write_error_before_replace_removes_temp_file(self):
        with patch("os.fsync", side_effect=OSError("io")), self.assertRaises(OSError):
            _core.atomic_write_bytes(self.root / "y.bin", b"data")
        self.assertEqual(list(self.root.iterdir()), [])

    def test_refuses_symlink_target(self):
        outside = self.root / "outside.txt"
        outside.write_text("keep", encoding="utf-8")
        link = self.root / "link.txt"
        symlink_or_skip(self, link, outside)
        with self.assertRaises(OSError):
            _core.atomic_write_text(link, "overwrite")
        self.assertEqual(outside.read_text(encoding="utf-8"), "keep")
        self.assertTrue(link.is_symlink())
        self.assertEqual(self.leftovers(self.root, "outside.txt"), ["link.txt"])

    def test_json_rejects_nan_and_infinity_without_touching_the_target(self):
        target = self.root / "j.json"
        target.write_text('{"ok": 1}\n', encoding="utf-8")
        for bad in (float("nan"), float("inf"), {"a": [float("-inf")]}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                _core.atomic_write_json(target, bad)
        self.assertEqual(target.read_text(encoding="utf-8"), '{"ok": 1}\n')
        self.assertEqual(self.leftovers(self.root, "j.json"), [])

    def test_unencodable_text_fails_before_creating_a_temp_file(self):
        with self.assertRaises(ValueError):
            _core.atomic_write_text(self.root / "s.txt", "lone surrogate \ud800")
        self.assertEqual(list(self.root.iterdir()), [])

    @unittest.skipUnless(os.name == "posix", "ディレクトリの fsync は POSIX の話")
    def test_syncs_file_and_directory(self):
        real = os.fsync
        calls = []

        def spy(fd):
            calls.append(fd)
            return real(fd)

        with patch("os.fsync", side_effect=spy):
            _core.atomic_write_text(self.root / "s.txt", "x")
        self.assertGreaterEqual(len(calls), 2)  # 本体とフォルダ

    def test_fsync_dir_is_best_effort(self):
        _core.fsync_dir(self.root)
        _core.fsync_dir(self.root / "missing")
        with patch("os.open", side_effect=PermissionError("windows")):
            _core.fsync_dir(self.root)
        with patch("os.fsync", side_effect=OSError("not supported")):
            _core.fsync_dir(self.root)
        with patch("os.open", side_effect=AttributeError("no such flag")):
            _core.fsync_dir(self.root)


class NormalizeUrlKeyTests(unittest.TestCase):
    def test_variants_of_the_same_page_share_one_key(self):
        same = [
            "https://example.com/a?b=2",
            "http://example.com/a?b=2",
            "https://www.example.com/a?b=2#frag",
            "https://m.example.com:443/a/?b=2&utm_source=x&fbclid=1&gclid=2",
            "HTTP://EXAMPLE.COM:80/a?b=2",
            "  https://example.com/a?b=2  ",
        ]
        self.assertEqual({_core.normalize_url_key(u) for u in same}, {"https://example.com/a?b=2"})

    def test_arxiv_and_doi_variants_unify(self):
        arxiv = ["https://arxiv.org/abs/2401.12345", "https://arxiv.org/pdf/2401.12345v2",
                 "http://www.arxiv.org/abs/2401.12345v3", "arxiv:2401.12345", "https://doi.org/10.48550/arXiv.2401.12345"]
        self.assertEqual({_core.normalize_url_key(u) for u in arxiv}, {"arxiv:2401.12345"})
        doi = ["https://doi.org/10.1234/AbC", "http://dx.doi.org/10.1234/abc/", "doi:10.1234/abc"]
        self.assertEqual({_core.normalize_url_key(u) for u in doi}, {"doi:10.1234/abc"})

    def test_matches_normalize_origin_for_arxiv_and_doi(self):
        for url in ("https://arxiv.org/pdf/2401.12345v2", "https://doi.org/10.1234/abc"):
            self.assertEqual(_core.normalize_url_key(url), _core.normalize_origin(url))

    def test_different_pages_keep_different_keys(self):
        self.assertNotEqual(_core.normalize_url_key("https://example.com/a?b=1"),
                            _core.normalize_url_key("https://example.com/a?b=2"))
        self.assertNotEqual(_core.normalize_url_key("https://example.com:8080/a"),
                            _core.normalize_url_key("https://example.com/a"))

    def test_non_strict_never_raises_on_bad_values(self):
        self.assertEqual(_core.normalize_url_key("javascript:alert(1)"), "javascript:alert(1)")
        self.assertEqual(_core.normalize_url_key("  https://u:p@example.com/x "), "https://u:p@example.com/x")
        self.assertEqual(_core.normalize_url_key("https://[bad"), "https://[bad")
        for empty in ("", "   ", "不明", "unknown"):
            self.assertEqual(_core.normalize_url_key(empty), "")
        self.assertEqual(_core.normalize_url_key(None), "")  # type: ignore[arg-type]
        self.assertEqual(_core.normalize_url_key(123), "")  # type: ignore[arg-type]

    def test_strict_raises_on_invalid_or_unsupported_values(self):
        for bad in ("javascript:alert(1)", "https://u:p@example.com/x", "https://example.com:0/", "ftp://example.com/x",
                    "", "不明", "plain free text", "https://exa mple.com/", "https://x.example/\u202e"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                _core.normalize_url_key(bad, strict=True)
        self.assertEqual(_core.normalize_url_key("http://www.example.com/x/", strict=True), "https://example.com/x")
        self.assertEqual(_core.normalize_url_key("arxiv:2401.12345", strict=True), "arxiv:2401.12345")


# ---------------------------------------------------------------------------
# corpus.py
# ---------------------------------------------------------------------------

class TopicCase(TempDirCase):
    """sources/ と fetch-log.jsonl を持つ調べものの保存先を作る補助。"""

    def setUp(self):
        super().setUp()
        self.topic = self.root / "topic"
        self.sources = self.topic / "sources"
        self.sources.mkdir(parents=True)

    def put(self, name: str, text: str = "line one\nline two\n") -> Path:
        path = self.sources / name
        path.write_bytes(text.encode("utf-8"))
        return path

    def write_log(self, *records: object, raw: str = "") -> None:
        (self.topic / "fetch-log.jsonl").write_text(jsonl(*records) + raw, encoding="utf-8")

    @staticmethod
    def ok(name: str, url: str, file: str | None = None, **extra) -> dict:
        return {"url": url, "name": name, "status": "OK", "at": "2026-12-08T00:00:00+00:00",
                "file": file or f"{name}.md", **extra}

    @staticmethod
    def failure(name: str, url: str, **extra) -> dict:
        return {"url": url, "name": name, "status": "FAIL", "at": "2026-12-08T00:00:00+00:00",
                "reason": "HTTP 403", **extra}

    def snapshot(self) -> dict:
        """sources/ と fetch-log.jsonl の中身（読み取り専用の確認用）。"""
        out = {}
        for path in sorted(self.topic.rglob("*")):
            if path.is_file() and path.name != "corpus.jsonl":
                out[str(path.relative_to(self.topic))] = path.read_bytes()
        return out

    def rows(self) -> list[dict]:
        return [json.loads(line) for line in (self.topic / "corpus.jsonl").read_text(encoding="utf-8").splitlines()]

    def row(self, name: str) -> dict:
        return next(r for r in self.rows() if r["name"] == name)


class CorpusRebuildTests(TopicCase):
    def test_rebuild_describes_saved_and_failed_sources(self):
        text = "line one\nline two\n"
        self.put("alpha.md", text)
        self.write_log(self.ok("alpha", "https://Example.com/a?utm_source=x", via="http", published="2026"),
                       self.failure("beta", "https://example.com/b"))
        summary = corpus.rebuild_corpus(self.topic)
        self.assertEqual((summary["schema_version"], summary["total"], summary["saved_verified"],
                          summary["fetch_attempted"], summary["malformed_log_lines"]), (1, 2, 1, 1, 0))
        self.assertEqual(summary["corpus_path"], str(self.topic / "corpus.jsonl"))
        alpha, beta = self.row("alpha"), self.row("beta")
        raw = text.encode("utf-8")
        self.assertEqual((alpha["url_state"], alpha["url_key"], alpha["file"], alpha["via"], alpha["published"]),
                         ("saved_verified", "https://example.com/a", "alpha.md", "http", "2026"))
        self.assertEqual((alpha["sha256"], alpha["bytes"], alpha["line_count"]),
                         (hashlib.sha256(raw).hexdigest(), len(raw), len(text.split("\n"))))
        self.assertEqual(len(alpha["sha256"]), 64)
        self.assertEqual((beta["url_state"], beta["file"], beta["sha256"], beta["bytes"], beta["line_count"]),
                         ("fetch_attempted", None, None, None, None))
        self.assertEqual(summary["entries"], self.rows())
        self.assertTrue(all(r["schema_version"] == 1 for r in self.rows()))

    def test_rebuild_is_byte_identical_and_restores_a_deleted_corpus(self):
        self.put("a.md")
        self.put("b.md", "other\n")
        self.write_log(self.ok("b", "https://example.org/b"), self.ok("a", "https://example.org/a"),
                       self.failure("c", "https://example.org/c"))
        before = self.snapshot()
        corpus.rebuild_corpus(self.topic)
        first = (self.topic / "corpus.jsonl").read_bytes()
        corpus.rebuild_corpus(self.topic)
        self.assertEqual((self.topic / "corpus.jsonl").read_bytes(), first)
        (self.topic / "corpus.jsonl").unlink()
        corpus.rebuild_corpus(self.topic)
        self.assertEqual((self.topic / "corpus.jsonl").read_bytes(), first)
        self.assertEqual([r["name"] for r in self.rows()], ["a", "b", "c"])  # (name, url_key) の昇順
        self.assertEqual(self.snapshot(), before)  # fetch-log.jsonl と sources/ は書き換えない
        self.assertEqual([p.name for p in self.topic.iterdir() if p.name.startswith(".")], [])

    def test_refetch_of_same_source_collapses_to_latest_with_attempt_count(self):
        self.put("a.md")
        self.write_log(self.failure("a", "https://example.org/a"), self.failure("a", "http://www.example.org/a/"),
                       self.ok("a", "https://example.org/a#top"))
        corpus.rebuild_corpus(self.topic)
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["attempts"], rows[0]["url_state"], rows[0]["status"]), (3, "saved_verified", "OK"))

    def test_same_url_under_different_names_stays_separate(self):
        self.put("a.md")
        self.put("a2.md")
        self.write_log(self.ok("a", "https://example.org/a"), self.ok("a2", "https://example.org/a"))
        self.assertEqual(corpus.rebuild_corpus(self.topic)["total"], 2)

    def test_malformed_log_lines_are_isolated_without_dropping_valid_entries(self):
        self.put("a.md")
        self.put("b.md")
        self.write_log(self.ok("a", "https://example.org/a"),
                       raw='{bad json\n[1, 2]\n"text"\n'
                       + jsonl({"url": "https://example.org/x", "status": "OK"})
                       + jsonl({"url": "u", "name": "n", "status": "MAYBE"})
                       + "not json at all\n"
                       + jsonl(self.ok("b", "https://example.org/b")))
        loaded, malformed = corpus.load_fetch_log(self.topic)
        self.assertEqual(len(loaded), 4)  # JSON のオブジェクトなら、形が悪くても読み込みでは落とさない
        self.assertEqual([m["line"] for m in malformed], [2, 3, 4, 7])
        self.assertTrue(all("error" in m for m in malformed))
        summary = corpus.rebuild_corpus(self.topic)
        self.assertEqual([r["name"] for r in self.rows()], ["a", "b"])
        self.assertEqual(summary["malformed_log_lines"], 6)  # 壊れた4行 + name の無い1件 + status が OK・FAIL でない1件
        self.assertEqual(summary["saved_verified"], 2)

    def test_invalid_utf8_line_is_isolated(self):
        (self.topic / "fetch-log.jsonl").write_bytes(
            jsonl(self.ok("a", "https://example.org/a")).encode("utf-8") + b'{"name": "\xff"}\n')
        self.put("a.md")
        records, malformed = corpus.load_fetch_log(self.topic)
        self.assertEqual((len(records), [m["line"] for m in malformed]), (1, [2]))

    def test_missing_log_gives_an_empty_corpus(self):
        summary = corpus.rebuild_corpus(self.topic)
        self.assertEqual((summary["total"], (self.topic / "corpus.jsonl").read_text(encoding="utf-8")), (0, ""))

    def test_log_over_the_size_cap_is_refused(self):
        self.write_log(self.ok("a", "https://example.org/a"))
        with patch.object(corpus, "MAX_LOG_BYTES", 10), self.assertRaisesRegex(ValueError, "超える"):
            corpus.load_fetch_log(self.topic)
        self.assertFalse((self.topic / "corpus.jsonl").exists())

    def test_symlinked_log_pointing_outside_is_refused(self):
        outside = self.root / "elsewhere.jsonl"
        outside.write_text(jsonl(self.ok("a", "https://example.org/a")), encoding="utf-8")
        symlink_or_skip(self, self.topic / "fetch-log.jsonl", outside)
        with self.assertRaisesRegex(ValueError, "symlink"):
            corpus.load_fetch_log(self.topic)

    def test_symlinked_log_inside_topic_is_read(self):
        real = self.topic / "real-log.jsonl"
        real.write_text(jsonl(self.ok("a", "https://example.org/a")), encoding="utf-8")
        symlink_or_skip(self, self.topic / "fetch-log.jsonl", real)
        self.assertEqual(len(corpus.load_fetch_log(self.topic)[0]), 1)

    def test_line_count_splits_on_newline_only(self):
        text = "a\n\f\r\nb\x0bc\u2028d\x85e\n"
        self.put("odd.md", text)
        self.write_log(self.ok("odd", "https://example.org/odd"))
        corpus.rebuild_corpus(self.topic)
        self.assertNotEqual(len(text.split("\n")), len(text.splitlines()))
        self.assertEqual(self.row("odd")["line_count"], len(text.split("\n")))

    def test_empty_file_has_one_line(self):
        self.put("empty.md", "")
        self.write_log(self.ok("empty", "https://example.org/e"))
        corpus.rebuild_corpus(self.topic)
        self.assertEqual((self.row("empty")["line_count"], self.row("empty")["bytes"]), (1, 0))

    def test_pdf_text_with_page_index_is_upgraded_and_sidecar_is_not_a_row(self):
        self.put("paper.pdf", "%PDF-1.4")
        self.put("paper.txt", "page one\n\fpage two\n")
        self.put("paper.pages.json", json.dumps({"version": 1, "pages": []}))
        self.put("plain.txt", "page one\n\fpage two\n")
        self.write_log(self.ok("paper", "https://example.org/paper.pdf", "paper.txt", pdf_state="text_available"),
                       self.ok("plain", "https://example.org/plain.pdf", "plain.txt", pdf_state="text_available"))
        corpus.rebuild_corpus(self.topic)
        self.assertEqual(self.row("paper")["pdf_state"], "page_index_available")
        self.assertEqual(self.row("plain")["pdf_state"], "text_available")
        self.assertEqual(self.row("paper")["line_count"], len("page one\n\fpage two\n".split("\n")))
        self.assertEqual(sorted(r["name"] for r in self.rows()), ["paper", "plain"])

    def test_page_index_only_upgrades_text_files(self):
        self.put("doc.md", "markdown\n")
        self.put("doc.pages.json", "{}")
        self.write_log(self.ok("doc", "https://example.org/doc"))
        corpus.rebuild_corpus(self.topic)
        self.assertIsNone(self.row("doc")["pdf_state"])

    def test_symlink_in_sources_cannot_become_saved_verified(self):
        outside = self.root / "outside.md"
        outside.write_text("secret\n", encoding="utf-8")
        symlink_or_skip(self, self.sources / "linked.md", outside)
        self.write_log(self.ok("linked", "https://example.org/l"))
        corpus.rebuild_corpus(self.topic)
        row = self.row("linked")
        self.assertEqual((row["url_state"], row["sha256"], row["file"]), ("fetch_attempted", None, None))

    def test_symlink_to_another_file_inside_sources_is_not_saved_either(self):
        self.put("real.md")
        symlink_or_skip(self, self.sources / "alias.md", self.sources / "real.md")
        self.write_log(self.ok("alias", "https://example.org/alias"), self.ok("real", "https://example.org/real"))
        corpus.rebuild_corpus(self.topic)
        self.assertEqual((self.row("alias")["url_state"], self.row("real")["url_state"]),
                         ("fetch_attempted", "saved_verified"))

    def test_unsafe_file_names_in_the_log_are_not_verified(self):
        (self.topic / "secret.md").write_text("outside sources\n", encoding="utf-8")
        self.put(".hidden.md")
        self.put("x.pages.json", "{}")
        self.write_log(self.ok("up", "https://example.org/1", "../secret.md"),
                       self.ok("abs", "https://example.org/2", str(self.topic / "secret.md")),
                       self.ok("hid", "https://example.org/3", ".hidden.md"),
                       self.ok("side", "https://example.org/4", "x.pages.json"),
                       self.ok("nofile", "https://example.org/5", None) | {"file": None},
                       self.ok("dir", "https://example.org/6", "."))
        corpus.rebuild_corpus(self.topic)
        self.assertEqual({r["url_state"] for r in self.rows()}, {"fetch_attempted"})

    def test_ok_record_with_missing_file_is_only_an_attempt(self):
        self.write_log(self.ok("gone", "https://example.org/g"))
        corpus.rebuild_corpus(self.topic)
        self.assertEqual(self.row("gone")["url_state"], "fetch_attempted")

    def test_symlinked_sources_directory_saves_nothing(self):
        real = self.root / "real-sources"
        real.mkdir()
        (real / "a.md").write_text("x\n", encoding="utf-8")
        self.sources.rmdir()
        symlink_or_skip(self, self.sources, real, target_is_directory=True)
        self.write_log(self.ok("a", "https://example.org/a"))
        corpus.rebuild_corpus(self.topic)
        self.assertEqual(self.row("a")["url_state"], "fetch_attempted")

    def test_corpus_symlink_is_not_followed(self):
        outside = self.root / "outside.jsonl"
        outside.write_text("keep\n", encoding="utf-8")
        symlink_or_skip(self, self.topic / "corpus.jsonl", outside)
        with self.assertRaises(OSError):
            corpus.rebuild_corpus(self.topic)
        self.assertEqual(outside.read_text(encoding="utf-8"), "keep\n")

    def test_bytes_exceeding_the_source_cap_are_not_saved(self):
        self.put("big.md", "x" * 100)
        self.write_log(self.ok("big", "https://example.org/b"))
        with patch.object(corpus, "MAX_SOURCE_BYTES", 10):
            corpus.rebuild_corpus(self.topic)
        self.assertEqual(self.row("big")["url_state"], "fetch_attempted")


class ProvenanceTierTests(TopicCase):
    def tiers(self) -> dict[str, str]:
        corpus.rebuild_corpus(self.topic)
        return {r["name"]: r["provenance_tier"] for r in self.rows()}

    def test_secondary_citing_unsaved_primary_is_unverified_then_flips_when_primary_is_saved(self):
        self.put("blog.md")
        self.write_log(self.ok("blog", "https://blog.example/post", origin="https://primary.example/paper"))
        self.assertEqual(self.tiers(), {"blog": "unverified_secondary"})
        self.assertEqual(corpus.rebuild_corpus(self.topic)["unverified_secondary"], 1)
        self.put("paper.md")
        self.write_log(self.ok("blog", "https://blog.example/post", origin="https://primary.example/paper"),
                       self.ok("paper", "https://primary.example/paper"))
        self.assertEqual(self.tiers(), {"blog": "verified_primary", "paper": "verified_primary"})
        self.assertEqual(corpus.rebuild_corpus(self.topic)["unverified_secondary"], 0)

    def test_origin_spelled_differently_still_matches_the_saved_primary(self):
        self.put("blog.md")
        self.put("paper.md")
        self.write_log(self.ok("blog", "https://blog.example/post", origin="http://www.primary.example/paper/?utm_x=1"),
                       self.ok("paper", "https://primary.example/paper"))
        self.assertEqual(self.tiers()["blog"], "verified_primary")

    def test_primary_that_itself_points_elsewhere_does_not_count_as_direct(self):
        for name in ("a.md", "b.md"):
            self.put(name)
        self.write_log(self.ok("a", "https://a.example/x", origin="https://b.example/x"),
                       self.ok("b", "https://b.example/x", origin="https://c.example/x"))
        self.assertEqual(self.tiers(), {"a": "unverified_secondary", "b": "unverified_secondary"})

    def test_unknown_origin_unsaved_failures_and_self_origin(self):
        self.put("unknown.md")
        self.put("self.md")
        self.put("badorigin.md")
        self.write_log(self.ok("unknown", "https://e.example/1", origin="不明"),
                       self.ok("self", "https://e.example/2", origin="https://e.example/2"),
                       self.ok("badorigin", "https://e.example/3", origin="javascript:alert(1)"),
                       self.ok("plain", "https://e.example/4").copy() | {"file": "missing.md"},
                       self.failure("failed", "https://e.example/5", origin="https://primary.example/p"))
        self.assertEqual(self.tiers(), {
            "unknown": "unknown_origin", "self": "verified_primary", "badorigin": "unknown_origin",
            "plain": "not_saved", "failed": "not_saved"})
        self.assertEqual(self.row("unknown")["origin_key"], _core.UNKNOWN_ORIGIN)
        self.assertEqual(self.row("self")["origin_key"], "https://e.example/2")

    def test_origin_is_none_when_not_declared(self):
        self.put("a.md")
        self.write_log(self.ok("a", "https://e.example/a"))
        corpus.rebuild_corpus(self.topic)
        self.assertIsNone(self.row("a")["origin"])
        self.assertEqual(self.row("a")["origin_key"], self.row("a")["url_key"])


# ---------------------------------------------------------------------------
# URL の4状態
# ---------------------------------------------------------------------------

class UrlStateTests(TopicCase):
    def commit(self, job: str, attempt: str, *records: object, status: str = "committed", raw: str = "") -> dict:
        return jobs.commit_attempt(self.topic, job, attempt, jsonl(*records) + raw, status=status)

    def states(self) -> dict:
        return corpus.resolve_url_states(self.topic)

    def state_of(self, url: str) -> str | None:
        node = self.states()["states"].get(_core.normalize_url_key(url))
        return node["state"] if node else None

    def test_queries_give_candidates_including_alternative_links(self):
        (self.topic / "queries.jsonl").write_text(jsonl(
            {"round": 1, "hits": [{"url": "https://example.org/a?utm_source=x", "also": ["https://arxiv.org/pdf/2401.12345v2"]},
                                  {"url": "https://example.org/b"}, "not a dict"]},
            {"round": 2, "hits": "oops"}, {"no": "hits"}), encoding="utf-8")
        result = self.states()
        self.assertEqual(set(result["states"]),
                         {"https://example.org/a", "arxiv:2401.12345", "https://example.org/b"})
        self.assertEqual({n["state"] for n in result["states"].values()}, {"candidate"})
        self.assertEqual(result["states"]["https://example.org/a"]["evidence"], ["queries"])
        self.assertEqual(result["counts"], {"candidate": 3, "opened_unverified": 0, "fetch_attempted": 0, "saved_verified": 0})
        self.assertEqual((result["schema_version"], result["forged_claims_count"]), (1, 0))

    def test_committed_jobs_give_candidate_and_opened_unverified(self):
        self.commit("j1", "a1",
                    {"url": "https://example.org/seen", "url_state": "opened_unverified"},
                    {"url": "https://example.org/idea"},
                    {"hits": [{"url": "https://example.org/h1", "state": "opened_unverified",
                               "also": ["https://example.org/alt"]}, {"url": "https://example.org/h2"}]})
        result = self.states()["states"]
        self.assertEqual(result["https://example.org/seen"]["state"], "opened_unverified")
        self.assertEqual(result["https://example.org/idea"]["state"], "candidate")
        self.assertEqual(result["https://example.org/h1"]["state"], "opened_unverified")
        self.assertEqual(result["https://example.org/alt"]["state"], "candidate")  # 代替リンクは開いた証拠にならない
        self.assertEqual(result["https://example.org/h2"]["state"], "candidate")
        self.assertEqual(result["https://example.org/seen"]["evidence"], ["jobs/j1/a1"])

    def test_worker_cannot_forge_core_only_states(self):
        self.commit("j", "a",
                    {"url": "https://example.org/f1", "url_state": "saved_verified"},
                    {"url": "https://example.org/f2", "state": " Fetch_Attempted "},
                    {"hits": [{"url": "https://example.org/f3", "url_state": "SAVED_VERIFIED"}]})
        result = self.states()
        self.assertEqual(result["forged_claims_count"], 3)
        for n in (1, 2, 3):
            node = result["states"][f"https://example.org/f{n}"]
            self.assertEqual((node["state"], node["forged_claim_rejected"]), ("opened_unverified", True))
        self.assertEqual(result["counts"]["saved_verified"] + result["counts"]["fetch_attempted"], 0)

    def test_forgery_survives_a_resanitized_record_but_not_a_tampered_file(self):
        meta = self.commit("j", "a", {"url": "https://example.org/f", "url_state": "saved_verified"})
        self.assertEqual(meta["forged_state_claims"], 1)
        result_file = self.topic / "jobs/j/a/result.jsonl"
        stored = json.loads(result_file.read_text(encoding="utf-8"))
        self.assertEqual((stored["url_state"], stored["forged_state_rejected"]), ("opened_unverified", True))
        # 確定後に result.jsonl を書き換えると sha256 が合わず、返答ごと採られない
        result_file.write_text(jsonl({"url": "https://example.org/f", "url_state": "saved_verified"}), encoding="utf-8")
        self.assertEqual(self.states()["states"], {})

    def test_core_states_come_only_from_the_fetch_log_and_real_files(self):
        self.put("saved.md")
        outside = self.root / "outside.md"
        outside.write_text("x\n", encoding="utf-8")
        symlink_or_skip(self, self.sources / "linked.md", outside)
        self.write_log(self.failure("failed", "https://example.org/failed"),
                       self.ok("missing", "https://example.org/missing"),
                       self.ok("saved", "https://example.org/saved"),
                       self.ok("linked", "https://example.org/linked"))
        result = self.states()
        self.assertEqual({k.rsplit("/", 1)[-1]: v["state"] for k, v in result["states"].items()},
                         {"failed": "fetch_attempted", "missing": "fetch_attempted",
                          "saved": "saved_verified", "linked": "fetch_attempted"})
        self.assertEqual(result["states"]["https://example.org/saved"]["names"], ["saved"])
        self.assertEqual(result["states"]["https://example.org/saved"]["evidence"], ["fetch-log"])

    def test_precedence_is_monotonic_across_sources(self):
        url = "https://example.org/p"
        (self.topic / "queries.jsonl").write_text(jsonl({"hits": [{"url": url}]}), encoding="utf-8")
        self.assertEqual(self.state_of(url), "candidate")
        self.commit("j", "a", {"url": url, "url_state": "opened_unverified"})
        self.assertEqual(self.state_of(url), "opened_unverified")
        self.commit("j", "b", {"url": url})  # 後の弱い申告で下がらない
        self.assertEqual(self.state_of(url), "opened_unverified")
        self.write_log(self.failure("p", url))
        self.assertEqual(self.state_of(url), "fetch_attempted")
        self.commit("j", "c", {"url": url, "url_state": "candidate"})
        self.assertEqual(self.state_of(url), "fetch_attempted")
        self.put("p.md")
        self.write_log(self.ok("p", url))
        self.assertEqual(self.state_of(url), "saved_verified")
        node = self.states()["states"][_core.normalize_url_key(url)]
        self.assertEqual(node["evidence"], ["fetch-log", "jobs/j/a", "jobs/j/b", "jobs/j/c", "queries"])

    def test_forged_claim_for_a_really_saved_url_is_still_flagged_but_state_is_core_decided(self):
        url = "https://example.org/real"
        self.commit("j", "a", {"url": url, "url_state": "saved_verified"})
        self.assertEqual(self.state_of(url), "opened_unverified")
        self.put("real.md")
        self.write_log(self.ok("real", url))
        result = self.states()
        self.assertEqual(result["states"][url]["state"], "saved_verified")
        self.assertTrue(result["states"][url]["forged_claim_rejected"])

    def test_failed_aborted_and_partial_attempts_do_not_count(self):
        self.commit("j", "failed", {"url": "https://example.org/a"}, status="failed")
        self.commit("j", "aborted", {"url": "https://example.org/b"}, status="aborted")
        partial = self.topic / "jobs/j/partial"
        partial.mkdir()
        (partial / "result.jsonl").write_text(jsonl({"url": "https://example.org/c"}), encoding="utf-8")
        self.assertEqual(self.states()["states"], {})

    def test_urls_that_differ_only_in_spelling_share_a_state(self):
        (self.topic / "queries.jsonl").write_text(jsonl({"hits": [{"url": "http://www.example.org/x/"}]}), encoding="utf-8")
        self.put("x.md")
        self.write_log(self.ok("x", "https://example.org/x?utm_campaign=z"))
        result = self.states()
        self.assertEqual(list(result["states"]), ["https://example.org/x"])
        self.assertEqual(result["states"]["https://example.org/x"]["state"], "saved_verified")

    def test_empty_topic_has_zero_counts(self):
        result = self.states()
        self.assertEqual((result["states"], sum(result["counts"].values())), ({}, 0))
        self.assertEqual(list(result["counts"]), list(_core.URL_STATES))


class CorpusCliTests(TopicCase):
    def run_cli(self, *argv: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-X", "utf8", str(SCRIPTS / "corpus.py"), *argv],
                              capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)

    def test_rebuild_and_states_commands(self):
        self.put("a.md")
        self.write_log(self.ok("a", "https://example.org/a"), self.failure("b", "https://example.org/b"))
        rebuilt = self.run_cli("rebuild", str(self.topic), "--json")
        self.assertEqual(rebuilt.returncode, 0, rebuilt.stderr)
        self.assertEqual(json.loads(rebuilt.stdout)["saved_verified"], 1)
        states = self.run_cli("states", str(self.topic), "--json")
        self.assertEqual(json.loads(states.stdout)["counts"]["saved_verified"], 1)
        self.assertIn("saved_verified=1", self.run_cli("states", str(self.topic)).stdout)
        self.assertIn("全2件", self.run_cli("rebuild", str(self.topic)).stdout)

    def test_errors_exit_nonzero_and_abbreviations_are_refused(self):
        self.assertEqual(self.run_cli("rebuild", str(self.root / "no-such-topic")).returncode, 1)
        self.assertEqual(self.run_cli("rebuild", str(self.topic), "--js").returncode, 2)
        self.assertEqual(self.run_cli().returncode, 2)

    def test_scripts_are_executable(self):
        if os.name != "posix":
            self.skipTest("実行権限は POSIX の話")
        for name in ("fetch.py", "corpus.py", "jobs.py", "chain.py", "ingest.py"):
            self.assertTrue(os.access(SCRIPTS / name, os.X_OK), name)


# ---------------------------------------------------------------------------
# jobs.py
# ---------------------------------------------------------------------------

class JobsTests(TempDirCase):
    def setUp(self):
        super().setUp()
        self.topic = self.root / "topic"
        self.topic.mkdir()

    def attempt_dir(self, job="j1", attempt="a1") -> Path:
        return self.topic / "jobs" / job / attempt

    def test_init_commit_read_list_round_trip(self):
        directory = jobs.init_attempt(self.topic, "j1", "a1", {"task": "探す", "n": 3}, now="2026-12-08T00:00:00+00:00")
        self.assertEqual(directory, self.attempt_dir())
        request = json.loads((directory / "request.json").read_text(encoding="utf-8"))
        self.assertEqual(request, {"schema_version": 1, "job_id": "j1", "attempt_id": "a1",
                                   "created_at": "2026-12-08T00:00:00+00:00", "request": {"task": "探す", "n": 3}})
        raw = jsonl({"url": "https://example.org/a", "note": "日本語"}, {"hits": []})
        meta = jobs.commit_attempt(self.topic, "j1", "a1", raw, now="2026-12-08T00:01:00+00:00")
        body = (directory / "result.jsonl").read_bytes()
        self.assertEqual(meta, {
            "schema_version": 1, "job_id": "j1", "attempt_id": "a1", "status": "committed",
            "committed_at": "2026-12-08T00:01:00+00:00", "record_count": 2, "malformed_lines": [],
            "malformed_lines_truncated": False, "forged_state_claims": 0,
            "result_sha256": hashlib.sha256(body).hexdigest()})
        self.assertEqual(json.loads((directory / "meta.json").read_text(encoding="utf-8")), meta)
        read = jobs.read_attempt(self.topic, "j1", "a1")
        self.assertEqual(read["meta"], meta)
        self.assertEqual(read["request"]["request"], {"task": "探す", "n": 3})
        self.assertEqual(read["records"], [{"url": "https://example.org/a", "note": "日本語"}, {"hits": []}])
        self.assertEqual([a["meta"]["attempt_id"] for a in jobs.list_committed_attempts(self.topic)], ["a1"])
        self.assertEqual(sorted(p.name for p in directory.iterdir()), ["meta.json", "request.json", "result.jsonl"])

    def test_commit_without_init_has_no_request(self):
        jobs.commit_attempt(self.topic, "j1", "a1", jsonl({"x": 1}))
        self.assertIsNone(jobs.read_attempt(self.topic, "j1", "a1")["request"])

    def test_one_corrupt_line_does_not_discard_the_valid_lines(self):
        raw = ('{"ok": 1}\n{broken\n\n[1, 2]\n"text"\n{"nan": NaN}\n{"inf": Infinity}\n{"lone": "\\ud800"}\n'
               '{"ok": 2}\r\n')
        meta = jobs.commit_attempt(self.topic, "j1", "a1", raw)
        self.assertEqual(meta["record_count"], 2)
        self.assertEqual([m["line"] for m in meta["malformed_lines"]], [2, 4, 5, 6, 7, 8])
        self.assertTrue(all(set(m) == {"line", "error"} for m in meta["malformed_lines"]))
        self.assertEqual(jobs.read_attempt(self.topic, "j1", "a1")["records"], [{"ok": 1}, {"ok": 2}])

    def test_malformed_list_is_capped(self):
        with patch.object(jobs, "_MAX_MALFORMED_KEPT", 3):
            meta = jobs.commit_attempt(self.topic, "j1", "a1", "{bad\n" * 10 + '{"ok": 1}\n')
        self.assertEqual((len(meta["malformed_lines"]), meta["malformed_lines_truncated"], meta["record_count"]),
                         (3, True, 1))

    def test_empty_and_blank_results_commit_with_zero_records(self):
        for attempt, raw in (("e1", ""), ("e2", "\n  \n")):
            meta = jobs.commit_attempt(self.topic, "j1", attempt, raw)
            self.assertEqual((meta["record_count"], meta["malformed_lines"]), (0, []))
            self.assertEqual(jobs.read_attempt(self.topic, "j1", attempt)["records"], [])

    def test_committed_attempt_is_immutable(self):
        jobs.init_attempt(self.topic, "j1", "a1", {"q": 1})
        jobs.commit_attempt(self.topic, "j1", "a1", jsonl({"v": 1}))
        before = {p.name: p.read_bytes() for p in self.attempt_dir().iterdir()}
        with self.assertRaises(FileExistsError):
            jobs.commit_attempt(self.topic, "j1", "a1", jsonl({"v": 2}))
        with self.assertRaises(FileExistsError):
            jobs.init_attempt(self.topic, "j1", "a1", {"q": 2})
        self.assertEqual({p.name: p.read_bytes() for p in self.attempt_dir().iterdir()}, before)

    def test_crash_before_meta_leaves_a_hidden_attempt_that_can_be_retried(self):
        jobs.init_attempt(self.topic, "j1", "a1", {"q": 1})
        real = _core.atomic_write_json
        with patch.object(jobs._core, "atomic_write_json", side_effect=OSError("power cut")), self.assertRaises(OSError):
            jobs.commit_attempt(self.topic, "j1", "a1", jsonl({"v": 1}))
        self.assertTrue((self.attempt_dir() / "result.jsonl").exists())  # 消さない
        self.assertFalse((self.attempt_dir() / "meta.json").exists())
        self.assertIsNone(jobs.read_attempt(self.topic, "j1", "a1"))
        self.assertEqual(jobs.list_committed_attempts(self.topic), [])
        self.assertIs(jobs._core.atomic_write_json, real)
        jobs.commit_attempt(self.topic, "j1", "a1", jsonl({"v": 2}))
        self.assertEqual(jobs.read_attempt(self.topic, "j1", "a1")["records"], [{"v": 2}])

    def test_uncommitted_attempts_are_skipped_without_deleting_anything(self):
        jobs.init_attempt(self.topic, "j1", "init-only", {"q": 1})
        partial = self.attempt_dir("j1", "partial")
        partial.mkdir(parents=True)
        (partial / "result.jsonl").write_text(jsonl({"v": 1}), encoding="utf-8")
        (partial / ".result.jsonl.abc123").write_text("half", encoding="utf-8")
        hidden = self.topic / "jobs" / "j1" / ".tmp-attempt"
        hidden.mkdir()
        (self.topic / "jobs" / "stray-file").write_text("x", encoding="utf-8")
        jobs.commit_attempt(self.topic, "j1", "done", jsonl({"v": 3}))
        self.assertEqual([(a["meta"]["job_id"], a["meta"]["attempt_id"]) for a in jobs.list_committed_attempts(self.topic)],
                         [("j1", "done")])
        for name in ("init-only", "partial"):
            self.assertIsNone(jobs.read_attempt(self.topic, "j1", name))
        self.assertTrue((partial / "result.jsonl").exists() and (partial / ".result.jsonl.abc123").exists())
        self.assertTrue(hidden.is_dir() and (self.attempt_dir("j1", "init-only") / "request.json").exists())

    def test_tampered_result_is_rejected(self):
        jobs.commit_attempt(self.topic, "j1", "a1", jsonl({"v": 1}))
        with (self.attempt_dir() / "result.jsonl").open("a", encoding="utf-8") as f:
            f.write(jsonl({"injected": True}))
        self.assertIsNone(jobs.read_attempt(self.topic, "j1", "a1"))
        self.assertEqual(jobs.list_committed_attempts(self.topic), [])

    def test_missing_result_and_broken_meta_are_rejected(self):
        for attempt in ("a1", "a2", "a3"):
            jobs.commit_attempt(self.topic, "j1", attempt, jsonl({"v": 1}))
        (self.attempt_dir("j1", "a1") / "result.jsonl").unlink()
        (self.attempt_dir("j1", "a2") / "meta.json").write_text("{not json", encoding="utf-8")
        (self.attempt_dir("j1", "a3") / "meta.json").write_text("[1, 2]", encoding="utf-8")
        for attempt in ("a1", "a2", "a3"):
            self.assertIsNone(jobs.read_attempt(self.topic, "j1", attempt), attempt)

    def rewrite_meta(self, **changes) -> None:
        path = self.attempt_dir() / "meta.json"
        meta = json.loads(path.read_text(encoding="utf-8"))
        meta.update(changes)
        path.write_text(json.dumps(meta), encoding="utf-8")

    def test_unknown_future_schema_is_rejected_without_overwrite(self):
        jobs.commit_attempt(self.topic, "j1", "a1", jsonl({"v": 1}))
        self.rewrite_meta(schema_version=99)
        before = (self.attempt_dir() / "meta.json").read_bytes()
        self.assertIsNone(jobs.read_attempt(self.topic, "j1", "a1"))
        self.assertEqual(jobs.list_committed_attempts(self.topic), [])
        with self.assertRaises(FileExistsError):
            jobs.commit_attempt(self.topic, "j1", "a1", jsonl({"v": 2}))
        self.assertEqual((self.attempt_dir() / "meta.json").read_bytes(), before)
        for odd in (True, "1", 1.0, None, 0):
            with self.subTest(version=odd):
                self.rewrite_meta(schema_version=odd)
                self.assertIsNone(jobs.read_attempt(self.topic, "j1", "a1"))

    def test_meta_must_match_its_own_location_and_status(self):
        jobs.commit_attempt(self.topic, "j1", "a1", jsonl({"v": 1}))
        for field, value in (("job_id", "other"), ("attempt_id", "other"), ("status", "weird"), ("result_sha256", 5)):
            with self.subTest(field=field):
                self.rewrite_meta(**{field: value})
                self.assertIsNone(jobs.read_attempt(self.topic, "j1", "a1"))
                self.rewrite_meta(**{"job_id": "j1", "attempt_id": "a1", "status": "committed",
                                     "result_sha256": hashlib.sha256((self.attempt_dir() / "result.jsonl").read_bytes()).hexdigest()})
        self.assertIsNotNone(jobs.read_attempt(self.topic, "j1", "a1"))

    def test_path_traversal_ids_are_rejected_everywhere(self):
        for bad in ("../x", "a/b", "..", ".hidden", "a\\b", "", "a\x00"):
            with self.subTest(bad=bad):
                for call in (lambda b=bad: jobs.init_attempt(self.topic, b, "a1", {}),
                             lambda b=bad: jobs.init_attempt(self.topic, "j1", b, {}),
                             lambda b=bad: jobs.commit_attempt(self.topic, b, "a1", ""),
                             lambda b=bad: jobs.read_attempt(self.topic, "j1", b),
                             lambda b=bad: jobs.list_committed_attempts(self.topic, job_id=b)):
                    with self.assertRaises(ValueError):
                        call()
        self.assertFalse((self.topic / "jobs").exists())
        self.assertEqual([p.name for p in self.root.iterdir()], ["topic"])

    def test_symlink_escape_is_rejected(self):
        outside = self.root / "outside"
        outside.mkdir()
        (self.topic / "jobs").mkdir()
        symlink_or_skip(self, self.topic / "jobs" / "evil", outside, target_is_directory=True)
        with self.assertRaises(ValueError):
            jobs.init_attempt(self.topic, "evil", "a1", {})
        with self.assertRaises(ValueError):
            jobs.commit_attempt(self.topic, "evil", "a1", jsonl({"v": 1}))
        self.assertIsNone(jobs.read_attempt(self.topic, "evil", "a1"))
        self.assertEqual(jobs.list_committed_attempts(self.topic), [])
        self.assertEqual(list(outside.iterdir()), [])

    def test_symlinked_attempt_dir_and_jobs_root_are_rejected(self):
        real = self.root / "real-attempt"
        real.mkdir()
        (self.topic / "jobs" / "j1").mkdir(parents=True)
        symlink_or_skip(self, self.topic / "jobs" / "j1" / "a1", real, target_is_directory=True)
        with self.assertRaises(ValueError):
            jobs.commit_attempt(self.topic, "j1", "a1", jsonl({"v": 1}))
        self.assertEqual(list(real.iterdir()), [])
        other = self.root / "other"
        other.mkdir()
        elsewhere = other / "topic2"
        elsewhere.mkdir()
        symlink_or_skip(self, elsewhere / "jobs", self.root / "real-attempt", target_is_directory=True)
        with self.assertRaises(ValueError):
            jobs.init_attempt(elsewhere, "j1", "a1", {})

    def test_symlinked_result_file_is_not_read(self):
        jobs.commit_attempt(self.topic, "j1", "a1", jsonl({"v": 1}))
        copy = self.root / "copy.jsonl"
        copy.write_bytes((self.attempt_dir() / "result.jsonl").read_bytes())
        (self.attempt_dir() / "result.jsonl").unlink()
        symlink_or_skip(self, self.attempt_dir() / "result.jsonl", copy)
        self.assertIsNone(jobs.read_attempt(self.topic, "j1", "a1"))

    def test_invalid_status_size_and_types_are_refused_before_writing(self):
        with self.assertRaises(ValueError):
            jobs.commit_attempt(self.topic, "j1", "a1", "", status="done")
        with self.assertRaises(ValueError):
            jobs.commit_attempt(self.topic, "j1", "a1", 123)  # type: ignore[arg-type]
        with patch.object(jobs, "MAX_JOB_BYTES", 20), self.assertRaisesRegex(ValueError, "超える"):
            jobs.commit_attempt(self.topic, "j1", "a1", jsonl({"long": "x" * 50}))
        with self.assertRaises(ValueError):
            jobs.init_attempt(self.topic, "j1", "a1", ["not", "a", "dict"])  # type: ignore[arg-type]
        self.assertFalse((self.topic / "jobs").exists())

    def test_failed_and_aborted_attempts_are_listed_only_on_request(self):
        for attempt, status in (("c", "committed"), ("f", "failed"), ("x", "aborted")):
            jobs.commit_attempt(self.topic, "j1", attempt, jsonl({"v": attempt}), status=status)
        names = lambda **kw: [a["meta"]["attempt_id"] for a in jobs.list_committed_attempts(self.topic, **kw)]  # noqa: E731
        self.assertEqual(names(), ["c"])
        self.assertEqual(names(statuses=jobs.VALID_STATUSES), ["c", "f", "x"])

    def test_listing_is_sorted_and_can_filter_by_job(self):
        for job, attempt in (("jb", "a2"), ("ja", "a2"), ("jb", "a1"), ("ja", "a10"), ("ja", "a1")):
            jobs.commit_attempt(self.topic, job, attempt, jsonl({"v": 1}))
        listed = lambda **kw: [(a["meta"]["job_id"], a["meta"]["attempt_id"])  # noqa: E731
                               for a in jobs.list_committed_attempts(self.topic, **kw)]
        self.assertEqual(listed(), [("ja", "a1"), ("ja", "a10"), ("ja", "a2"), ("jb", "a1"), ("jb", "a2")])
        self.assertEqual(listed(job_id="jb"), [("jb", "a1"), ("jb", "a2")])
        self.assertEqual(listed(job_id="nothing"), [])

    def test_sanitize_does_not_mutate_input_and_counts_forged_nodes(self):
        record = {"url": "u", "url_state": "saved_verified", "state": "fetch_attempted",
                  "hits": [{"url": "h1", "state": "Saved_Verified"}, {"url": "h2", "state": "candidate"},
                           {"url": "h3", "url_state": "opened_unverified"}, "junk", {"state": 5}]}
        frozen = json.loads(json.dumps(record))
        cleaned, forged = jobs.sanitize_worker_record(record)
        self.assertEqual(record, frozen)
        self.assertEqual(forged, 2)  # 直下 1 + hits 1（欄の数でなく要素の数）
        self.assertEqual((cleaned["url_state"], cleaned["state"], cleaned["forged_state_rejected"]),
                         ("opened_unverified", "opened_unverified", True))
        self.assertEqual(cleaned["hits"][0], {"url": "h1", "state": "opened_unverified", "forged_state_rejected": True})
        self.assertEqual(cleaned["hits"][1:], frozen["hits"][1:])
        clean_record = {"url": "u", "url_state": "candidate"}
        self.assertEqual(jobs.sanitize_worker_record(clean_record), (clean_record, 0))

    def test_sanitize_handles_odd_shapes(self):
        for record in ({}, {"hits": "not a list"}, {"hits": None}, {"hits": [None, 1, []]}):
            cleaned, forged = jobs.sanitize_worker_record(record)
            self.assertEqual((cleaned, forged), (record, 0))

    def test_commit_counts_forged_claims_in_meta(self):
        meta = jobs.commit_attempt(self.topic, "j1", "a1", jsonl(
            {"url": "u", "state": "saved_verified"}, {"hits": [{"url": "v", "url_state": "fetch_attempted"}]}))
        self.assertEqual(meta["forged_state_claims"], 2)
        for record in jobs.read_attempt(self.topic, "j1", "a1")["records"]:
            self.assertNotIn("saved_verified", json.dumps(record))
            self.assertNotIn("fetch_attempted", json.dumps(record))


class JobsCliTests(TempDirCase):
    def run_cli(self, *argv: str, stdin: str | None = None) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-X", "utf8", str(SCRIPTS / "jobs.py"), *argv], input=stdin,
                              capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)

    def test_init_commit_list_read_via_command_line(self):
        topic = self.root / "topic"
        topic.mkdir()
        init = self.run_cli("init", str(topic), "j1", "a1", "--request-json", '{"task": "探す"}')
        self.assertEqual(init.returncode, 0, init.stderr)
        commit = self.run_cli("commit", str(topic), "j1", "a1", stdin=jsonl({"url": "https://example.org/a"}) + "{bad\n")
        self.assertEqual(commit.returncode, 0, commit.stderr)
        meta = json.loads(commit.stdout)
        self.assertEqual((meta["record_count"], len(meta["malformed_lines"])), (1, 1))
        listed = self.run_cli("list", str(topic), "--json")
        self.assertEqual([a["meta"]["attempt_id"] for a in json.loads(listed.stdout)], ["a1"])
        self.assertIn("j1/a1\tcommitted\t1件", self.run_cli("list", str(topic)).stdout)
        read = self.run_cli("read", str(topic), "j1", "a1", "--json")
        self.assertEqual(json.loads(read.stdout)["request"]["request"], {"task": "探す"})
        self.assertIn("committed", self.run_cli("read", str(topic), "j1", "a1").stdout)

    def test_commit_from_file_and_request_from_file(self):
        topic = self.root / "topic"
        topic.mkdir()
        request_file = self.root / "request.json"
        request_file.write_text('{"from": "file"}', encoding="utf-8")
        result_file = self.root / "result.jsonl"
        result_file.write_text(jsonl({"url": "https://example.org/f"}), encoding="utf-8")
        self.assertEqual(self.run_cli("init", str(topic), "j", "a", "--request-json", str(request_file)).returncode, 0)
        done = self.run_cli("commit", str(topic), "j", "a", "--input", str(result_file), "--status", "failed")
        self.assertEqual(json.loads(done.stdout)["status"], "failed")
        every = json.loads(self.run_cli("list", str(topic), "--all", "--json").stdout)
        self.assertEqual([a["meta"]["status"] for a in every], ["failed"])
        self.assertEqual(json.loads(self.run_cli("list", str(topic), "--json").stdout), [])

    def test_errors_exit_one_and_do_not_overwrite(self):
        topic = self.root / "topic"
        topic.mkdir()
        self.assertEqual(self.run_cli("commit", str(topic), "j", "a", stdin=jsonl({"v": 1})).returncode, 0)
        again = self.run_cli("commit", str(topic), "j", "a", stdin=jsonl({"v": 2}))
        self.assertEqual(again.returncode, 1)
        self.assertIn("FileExistsError", again.stderr)
        self.assertEqual(json.loads((topic / "jobs/j/a/result.jsonl").read_text(encoding="utf-8")), {"v": 1})
        self.assertEqual(self.run_cli("init", str(topic), "../x", "a", "--request-json", "{}").returncode, 1)
        self.assertEqual(self.run_cli("init", str(topic), "j2", "a", "--request-json", "[1]").returncode, 1)
        self.assertEqual(self.run_cli("init", str(topic), "j2", "a", "--request-json", "{nope").returncode, 1)
        self.assertEqual(self.run_cli("read", str(topic), "j", "missing").returncode, 1)
        self.assertEqual(self.run_cli("commit", str(topic), "j", "b", "--status", "weird").returncode, 2)
        self.assertEqual(self.run_cli("list", str(topic), "--jso").returncode, 2)

    def test_invalid_utf8_on_stdin_only_costs_that_line(self):
        topic = self.root / "topic"
        topic.mkdir()
        good = jsonl({"v": 1}).encode("utf-8")
        proc = subprocess.run([sys.executable, str(SCRIPTS / "jobs.py"), "commit", str(topic), "j", "a"],
                              input=b'{"bad": "\xff\xfe"}\n' + good, capture_output=True, timeout=60, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertGreaterEqual(json.loads(proc.stdout.decode("utf-8"))["record_count"], 1)


# ---------------------------------------------------------------------------
# chain.py・digest.py
# ---------------------------------------------------------------------------

class ChainAlternativeLinkTests(TempDirCase):
    def logged_hits(self, *works: dict) -> list[dict]:
        chain.log(str(self.root), 1, "find", "q", list(works))
        return json.loads((self.root / "queries.jsonl").read_text(encoding="utf-8"))["hits"]

    def test_duplicate_alternative_links_are_dropped_by_canonical_key(self):
        works = [
            {"id": "https://openalex.org/W1", "doi": "https://arxiv.org/abs/2401.12345",
             "best_oa_location": {"pdf_url": "https://arxiv.org/pdf/2401.12345v2"}},
            {"id": "https://openalex.org/W2", "doi": "https://example.com/p?utm_source=x",
             "best_oa_location": {"pdf_url": "http://www.example.com/p/#top"}},
            {"id": "https://openalex.org/W3", "doi": "https://doi.org/10.1234/abc",
             "best_oa_location": {"pdf_url": "https://dx.doi.org/10.1234/ABC"}},
            {"id": "https://openalex.org/W4", "doi": "https://doi.org/10.1234/new",
             "best_oa_location": {"pdf_url": "https://arxiv.org/pdf/2401.99999v1"}},
        ]
        hits = self.logged_hits(*works)
        self.assertEqual([h["url"] for h in hits], [w["doi"] for w in works])
        self.assertEqual(["also" in h for h in hits], [False, False, False, True])
        self.assertEqual(hits[3]["also"], ["https://arxiv.org/pdf/2401.99999v1"])

    def test_unsafe_alternative_links_and_urls_are_filtered(self):
        unsafe = ["https://user:pw@example.com/x.pdf", "https://example.com:0/x.pdf", "https://exa mple.com/x.pdf",
                  "https://example.com/\u202e.pdf", "https://example.com/x\n.pdf", "javascript:alert(1)",
                  "ftp://example.com/x.pdf", "file:///etc/passwd", "//example.com/x.pdf", "https://", "", None, 5]
        for link in unsafe:
            with self.subTest(link=link):
                (self.root / "queries.jsonl").unlink(missing_ok=True)
                hits = self.logged_hits({"id": "https://openalex.org/W1", "doi": "https://doi.org/10.1234/x",
                                         "best_oa_location": {"pdf_url": link}})
                self.assertNotIn("also", hits[0])
        (self.root / "queries.jsonl").unlink()
        hits = self.logged_hits({"id": "https://openalex.org/W9", "doi": "https://user:pw@example.com/doi"})
        self.assertEqual(hits[0]["url"], "https://openalex.org/W9")  # 資格情報つきの DOI を避け、OpenAlex の頁を使う

    def test_alternative_links_dedupe_among_themselves_and_keep_order(self):
        links = chain.alternative_links("https://example.com/main", [
            "https://example.com/pdf1", "http://www.example.com/pdf1/", "javascript:x", "https://example.com/main#x",
            "https://example.com/pdf2?utm_medium=y", "  https://example.com/pdf3  "])
        self.assertEqual(links, ["https://example.com/pdf1", "https://example.com/pdf2?utm_medium=y",
                                 "https://example.com/pdf3"])

    def test_logged_record_is_stable_under_digest_normalization(self):
        hits = self.logged_hits({"id": "https://openalex.org/W1", "doi": "https://doi.org/10.1234/x",
                                 "best_oa_location": {"pdf_url": "https://example.com/x.pdf"}})
        self.assertEqual(hits, [{"title": "", "url": "https://doi.org/10.1234/x", "also": ["https://example.com/x.pdf"]}])
        record = json.loads((self.root / "queries.jsonl").read_text(encoding="utf-8"))
        self.assertEqual(record, digest.normalize_record(record, None, None))

    def test_safe_http_url(self):
        self.assertEqual(chain.safe_http_url("  https://example.com/a "), "https://example.com/a")
        for bad in ("ftp://example.com", "https://u@example.com", None, 3, "https://example.com:0", "doi:10.1234/x"):
            self.assertIsNone(chain.safe_http_url(bad), bad)


class DigestUrlKeyTests(unittest.TestCase):
    def test_digest_key_equals_the_shared_core_key(self):
        for url in ("https://arxiv.org/pdf/2401.12345v2", "https://arxiv.org/abs/2401.12345", "http://www.arxiv.org/abs/2401.12345v9",
                    "https://doi.org/10.1234/AbC", "http://dx.doi.org/10.1234/abc/",
                    "https://example.com/a?utm_source=x&b=2#f", "http://www.example.com:80/a/?b=2&fbclid=1"):
            with self.subTest(url=url):
                self.assertEqual(digest.url_key(url), _core.normalize_url_key(url))
        for url in ("https://arxiv.org/pdf/2401.12345v2", "https://doi.org/10.1234/AbC"):
            self.assertEqual(digest.url_key(url), _core.normalize_origin(url))

    def test_variants_unify_and_chain_log_keys_match(self):
        self.assertEqual(digest.url_key("https://arxiv.org/pdf/2401.12345v2"), digest.url_key("https://arxiv.org/abs/2401.12345"))
        self.assertEqual(digest.url_key("https://doi.org/10.1234/ABC"), digest.url_key("doi:10.1234/abc"))
        self.assertEqual(digest.url_key("http://www.example.com/a/?utm_x=1"), digest.url_key("https://example.com/a"))
        self.assertNotEqual(digest.url_key("https://example.com/a?b=1"), digest.url_key("https://example.com/a?b=2"))

    def test_unreadable_values_do_not_crash(self):
        self.assertEqual(digest.url_key("  https://[bad  "), "https://[bad")
        self.assertEqual(digest.url_key("javascript:alert(1)"), "javascript:alert(1)")
        self.assertEqual(digest.url_key(""), "")

    def test_hit_status_matches_a_fetch_recorded_under_another_spelling(self):
        fetched = digest.fetch_status([{"url": "https://arxiv.org/pdf/2401.12345v2", "status": "OK", "name": "p"}])
        found, key = digest.hit_status({"url": "https://example.com/x", "also": ["https://arxiv.org/abs/2401.12345"]}, fetched)
        self.assertEqual((found["name"], key), ("p", "arxiv:2401.12345"))


# ---------------------------------------------------------------------------
# ingest.py
# ---------------------------------------------------------------------------

class IngestPdfIndexTests(TempDirCase):
    PAGE = "Verified paper text about wave interference and diffraction patterns.\n" * 40

    def setUp(self):
        super().setUp()
        self.sources = self.root / "topic" / "sources"
        self.sources.mkdir(parents=True)
        self.pdf = self.root / "paper.pdf"
        self.pdf.write_bytes(b"%PDF-1.4 fake body")

    def ingest(self, text: str):
        out = io.StringIO()

        def convert(pdf):  # 本物の pdf_to_text と同じく、本文を隣の .txt にも書く
            pdf.with_suffix(".txt").write_text(text, encoding="utf-8", newline="")
            return text

        with patch.object(fetch, "pdf_to_text", side_effect=convert), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = ingest.main([str(self.sources), "--file", str(self.pdf), "--name", "paper",
                                "--url", "https://example.org/paper.pdf"])
        return code

    def log(self) -> list[dict]:
        path = self.sources.parent / "fetch-log.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def test_page_breaks_produce_a_page_index_and_page_index_available(self):
        text = self.PAGE + "\f" + self.PAGE + "\f" + self.PAGE
        self.assertEqual(self.ingest(text), 0)
        self.assertEqual(sorted(p.name for p in self.sources.iterdir()), ["paper.pages.json", "paper.pdf", "paper.txt"])
        index = json.loads((self.sources / "paper.pages.json").read_text(encoding="utf-8"))
        self.assertEqual([p["page"] for p in index["pages"]], [1, 2, 3])
        self.assertEqual(index, fetch.build_pdf_page_index(text, "paper.txt"))
        self.assertEqual((self.sources / "paper.txt").read_bytes(), text.encode("utf-8"))
        entry = self.log()[-1]
        self.assertEqual((entry["status"], entry["via"], entry["pdf_state"]), ("OK", "user-browser", "page_index_available"))
        corpus.rebuild_corpus(self.sources.parent)
        row = json.loads((self.sources.parent / "corpus.jsonl").read_text(encoding="utf-8"))
        self.assertEqual((row["pdf_state"], row["url_state"]), ("page_index_available", "saved_verified"))

    def test_text_without_page_breaks_stays_text_available(self):
        self.assertEqual(self.ingest(self.PAGE * 3), 0)
        self.assertFalse((self.sources / "paper.pages.json").exists())
        self.assertEqual(self.log()[-1]["pdf_state"], "text_available")

    def test_rejected_pdf_text_is_logged_as_binary_saved_only(self):
        with patch.object(fetch, "ocr_if_longer", return_value=("", "")):
            self.assertEqual(self.ingest(""), 1)
        self.assertEqual(sorted(p.name for p in self.sources.iterdir()), [])
        entry = self.log()[-1]
        self.assertEqual((entry["status"], entry["pdf_state"]), ("FAIL", "binary_saved"))

    def test_non_pdf_ingest_records_no_pdf_state(self):
        note = self.root / "note.md"
        note.write_text("A short note about wavelengths. " * 5, encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(ingest.main([str(self.sources), "--file", str(note), "--name", "note", "--short-ok"]), 0)
        self.assertNotIn("pdf_state", self.log()[-1])

    def test_reingest_without_page_breaks_removes_the_stale_page_index(self):
        self.assertEqual(self.ingest(self.PAGE + "\f" + self.PAGE), 0)
        self.assertTrue((self.sources / "paper.pages.json").exists())
        self.assertEqual(self.ingest(self.PAGE * 2), 0)
        self.assertFalse((self.sources / "paper.pages.json").exists())


# ---------------------------------------------------------------------------
# Wave 1A（異系統レビューの指摘）: 実ファイルの持ち主・構造化された引き継ぎ・試行のロック

def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class CorpusOwnershipTests(TopicCase):
    """CONC-03: fetch-log.jsonl を時系列に追い、実ファイルの持ち主と saved_verified の一方向性を守る。"""

    A = "https://a.example/x"
    B = "https://b.example/x"

    def states(self) -> dict:
        return corpus.resolve_url_states(self.topic)["states"]

    def test_a_later_transient_failure_does_not_undo_a_saved_verified_source(self):
        self.put("a.md", "alpha text\n")
        self.write_log(self.ok("a", self.A, sha256=sha("alpha text\n")), self.failure("a", self.A))
        corpus.rebuild_corpus(self.topic)
        row = self.row("a")
        self.assertEqual((row["url_state"], row["file"], row["status"], row["attempts"], row["provenance_tier"]),
                         ("saved_verified", "a.md", "OK", 2, "verified_primary"))
        self.assertEqual(row["sha256"], sha("alpha text\n"))
        self.assertEqual(self.states()["https://a.example/x"]["state"], "saved_verified")

    def test_the_same_holds_for_old_logs_without_a_hash(self):
        self.put("a.md", "alpha text\n")
        self.write_log(self.ok("a", self.A), self.failure("a", self.A), self.failure("a", self.A))
        corpus.rebuild_corpus(self.topic)
        self.assertEqual((self.row("a")["url_state"], self.row("a")["attempts"]), ("saved_verified", 3))

    def test_a_failure_before_the_first_success_stays_fetch_attempted(self):
        self.write_log(self.failure("a", self.A))
        corpus.rebuild_corpus(self.topic)
        self.assertEqual((self.row("a")["url_state"], self.row("a")["file"]), ("fetch_attempted", None))

    def test_the_file_removed_after_a_success_is_no_longer_saved(self):
        self.write_log(self.ok("a", self.A), self.failure("a", self.A))
        corpus.rebuild_corpus(self.topic)
        self.assertEqual((self.row("a")["url_state"], self.row("a")["file"]), ("fetch_attempted", None))

    def test_a_file_whose_content_no_longer_matches_the_recorded_hash_is_not_saved(self):
        self.put("a.md", "changed afterwards\n")
        self.write_log(self.ok("a", self.A, sha256=sha("what was fetched\n")))
        corpus.rebuild_corpus(self.topic)
        self.assertEqual((self.row("a")["url_state"], self.row("a")["file"], self.row("a")["sha256"]),
                         ("fetch_attempted", None, None))
        self.assertEqual(self.states()["https://a.example/x"]["state"], "fetch_attempted")

    def test_another_url_overwriting_the_same_file_takes_the_source_over(self):
        for with_hash in (True, False):
            with self.subTest(with_hash=with_hash):
                self.put("shared.md", "content from b\n")
                extra_a = {"sha256": sha("content from a\n")} if with_hash else {}
                extra_b = {"sha256": sha("content from b\n")} if with_hash else {}
                self.write_log(self.ok("alpha", self.A, "shared.md", **extra_a),
                               self.ok("beta", self.B, "shared.md", **extra_b))
                corpus.rebuild_corpus(self.topic)
                alpha, beta = self.row("alpha"), self.row("beta")
                self.assertEqual((alpha["url_state"], alpha["file"], alpha["provenance_tier"]),
                                 ("fetch_attempted", None, "not_saved"))
                self.assertEqual((beta["url_state"], beta["file"]), ("saved_verified", "shared.md"))
                states = self.states()
                self.assertEqual((states["https://a.example/x"]["state"], states["https://b.example/x"]["state"]),
                                 ("fetch_attempted", "saved_verified"))

    def test_the_url_that_saved_last_is_the_only_owner_of_a_shared_file(self):
        self.put("shared.md", "content from a again\n")
        self.write_log(self.ok("alpha", self.A, "shared.md"), self.ok("beta", self.B, "shared.md"),
                       self.ok("alpha", self.A, "shared.md"))
        corpus.rebuild_corpus(self.topic)
        self.assertEqual((self.row("alpha")["url_state"], self.row("beta")["url_state"]),
                         ("saved_verified", "fetch_attempted"))

    def test_a_failure_after_losing_the_file_is_shown_as_the_failure(self):
        self.put("shared.md", "content from b\n")
        self.write_log(self.ok("alpha", self.A, "shared.md"), self.ok("beta", self.B, "shared.md"),
                       self.failure("alpha", self.A))
        corpus.rebuild_corpus(self.topic)
        alpha = self.row("alpha")
        self.assertEqual((alpha["url_state"], alpha["status"], alpha["reason"]), ("fetch_attempted", "FAIL", "HTTP 403"))

    def test_different_files_do_not_compete(self):
        self.put("a.md")
        self.put("b.md")
        self.write_log(self.ok("a", self.A), self.ok("b", self.B))
        corpus.rebuild_corpus(self.topic)
        self.assertEqual({r["name"]: r["url_state"] for r in self.rows()}, {"a": "saved_verified", "b": "saved_verified"})


class LocalMaterialOriginTests(TopicCase):
    """CONTRACT-04: URL の無い資料は、自分自身を一次の URL とみなさず、一次が不明なものにする。"""

    def test_material_without_a_url_has_an_unknown_origin(self):
        self.put("note.md")
        self.write_log(self.ok("note", ""))
        corpus.rebuild_corpus(self.topic)
        row = self.row("note")
        self.assertEqual((row["url_key"], row["origin"], row["origin_key"], row["provenance_tier"]),
                         ("", None, _core.UNKNOWN_ORIGIN, "unknown_origin"))

    def test_an_explicit_origin_still_wins(self):
        self.put("note.md")
        self.write_log(self.ok("note", "", origin="https://primary.example/p"))
        corpus.rebuild_corpus(self.topic)
        self.assertEqual(self.row("note")["origin_key"], "https://primary.example/p")
        self.assertEqual(self.row("note")["provenance_tier"], "unverified_secondary")

    def test_a_url_with_no_declared_origin_is_still_its_own_primary(self):
        self.put("a.md")
        self.write_log(self.ok("a", "https://e.example/a"))
        corpus.rebuild_corpus(self.topic)
        self.assertEqual(self.row("a")["provenance_tier"], "verified_primary")


class CorpusHandoffTests(TopicCase):
    """COMPAT-04: 画像ロックの引き継ぎ（fail_kind・handoff・image_urls）と理由を、corpus.jsonl の行に残す。"""

    def test_structured_handoff_survives_into_the_row(self):
        urls = ["https://e.example/1.png", "https://e.example/2.png"]
        self.write_log(self.failure("poster", "https://e.example/poster", reason="画像ロック（本文10文字）",
                                    fail_kind="image_locked", handoff="vision_required", image_urls=urls))
        corpus.rebuild_corpus(self.topic)
        row = self.row("poster")
        self.assertEqual((row["fail_kind"], row["handoff"], row["image_urls"], row["reason"], row["url_state"]),
                         ("image_locked", "vision_required", urls, "画像ロック（本文10文字）", "fetch_attempted"))

    def test_saved_rows_and_malformed_values_use_the_same_keys_with_none(self):
        self.put("a.md")
        self.write_log(self.ok("a", "https://e.example/a"),
                       self.failure("bad", "https://e.example/b", fail_kind=5, handoff=["x"], image_urls="https://x", reason=None))
        corpus.rebuild_corpus(self.topic)
        for name in ("a", "bad"):
            row = self.row(name)
            self.assertEqual((row["fail_kind"], row["handoff"], row["image_urls"]), (None, None, None))
        self.assertIsNone(self.row("a")["reason"])
        mixed = self.rows()[0]
        self.assertEqual(sorted(k for k in mixed if k in ("reason", "fail_kind", "handoff", "image_urls")),
                         ["fail_kind", "handoff", "image_urls", "reason"])

    def test_ingest_records_the_image_handoff_for_a_local_html_page(self):
        html = self.topic / "poster.html"
        html.write_text("<!doctype html><meta charset=utf-8><title>t</title><p>画像に文字がある</p>"
                        '<img src="/slides/1.png" width="1200"><img src="/slides/2.png">', encoding="utf-8")
        with patch.object(fetch, "HAS_AX", False), contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            code = ingest.main([str(self.sources), "--file", str(html), "--name", "poster",
                                "--url", "https://e.example/poster"])
        self.assertEqual(code, 1)
        entry = json.loads((self.topic / "fetch-log.jsonl").read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual((entry["status"], entry["fail_kind"], entry["handoff"]), ("FAIL", "image_locked", "vision_required"))
        self.assertEqual(entry["image_urls"], ["https://e.example/slides/1.png", "https://e.example/slides/2.png"])
        corpus.rebuild_corpus(self.topic)
        self.assertEqual(self.row("poster")["handoff"], "vision_required")
        self.assertEqual(self.row("poster")["image_urls"], entry["image_urls"])

    def test_ingest_html_with_only_a_header_logo_is_short_not_image_locked(self):
        html = self.topic / "short.html"
        html.write_text('<!doctype html><meta charset=utf-8><header><img src="/logo.png" width="300"></header>'
                        "<p>短い記事。</p>", encoding="utf-8")
        with patch.object(fetch, "HAS_AX", False), contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(ingest.main([str(self.sources), "--file", str(html), "--name", "short"]), 1)
        entry = json.loads((self.topic / "fetch-log.jsonl").read_text(encoding="utf-8").splitlines()[-1])
        self.assertNotIn("fail_kind", entry)

    def test_ingest_ok_entry_carries_the_sha256_and_corpus_checks_it(self):
        note = self.topic / "note.md"
        note.write_text("A note about wave interference and diffraction. " * 40, encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(ingest.main([str(self.sources), "--file", str(note), "--name", "note"]), 0)
        entry = json.loads((self.topic / "fetch-log.jsonl").read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(entry["sha256"], hashlib.sha256((self.sources / "note.md").read_bytes()).hexdigest())
        corpus.rebuild_corpus(self.topic)
        self.assertEqual((self.row("note")["url_state"], self.row("note")["sha256"], self.row("note")["provenance_tier"]),
                         ("saved_verified", entry["sha256"], "unknown_origin"))


class JobsLockTests(TempDirCase):
    """M2・CONC-06: 同じ試行への書き込みは排他ロックの下で行い、壊れた UTF-8 の行は行ごとに隔離する。"""

    def setUp(self):
        super().setUp()
        self.topic = self.root / "topic"
        self.topic.mkdir()

    def attempt_dir(self, job="j1", attempt="a1") -> Path:
        return self.topic / "jobs" / job / attempt

    def test_concurrent_commits_leave_one_valid_attempt(self):
        results: list[object] = []
        barrier = threading.Barrier(8)

        def work(n: int) -> None:
            barrier.wait()
            try:
                results.append(jobs.commit_attempt(self.topic, "j1", "a1", jsonl({"worker": n, "pad": "x" * 2000})))
            except FileExistsError as e:
                results.append(e)

        threads = [threading.Thread(target=work, args=(n,)) for n in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        self.assertEqual(sum(isinstance(r, dict) for r in results), 1)
        self.assertEqual(sum(isinstance(r, FileExistsError) for r in results), 7)
        read = jobs.read_attempt(self.topic, "j1", "a1")  # sha256 が合わなければ None
        self.assertIsNotNone(read)
        self.assertEqual(len(read["records"]), 1)

    def test_commit_waits_while_the_attempt_lock_is_held(self):
        directory = jobs.init_attempt(self.topic, "j1", "a1", {})
        done = threading.Event()

        def work() -> None:
            jobs.commit_attempt(self.topic, "j1", "a1", jsonl({"v": 1}))
            done.set()

        with _core.topic_lock(directory.parent / ".a1.lock"):
            t = threading.Thread(target=work)
            t.start()
            self.assertFalse(done.wait(0.4), "ロックを持っている間は書き込まない")
            self.assertFalse((directory / "result.jsonl").exists())
        self.assertTrue(done.wait(30))
        t.join(timeout=30)
        self.assertIsNotNone(jobs.read_attempt(self.topic, "j1", "a1"))

    def test_lock_file_lives_beside_the_attempt_not_in_it(self):
        jobs.init_attempt(self.topic, "j1", "a1", {})
        jobs.commit_attempt(self.topic, "j1", "a1", jsonl({"v": 1}))
        self.assertTrue((self.topic / "jobs" / "j1" / ".a1.lock").exists())
        self.assertEqual(sorted(p.name for p in self.attempt_dir().iterdir()), ["meta.json", "request.json", "result.jsonl"])
        self.assertEqual([a["meta"]["attempt_id"] for a in jobs.list_committed_attempts(self.topic)], ["a1"])

    def test_committed_attempt_is_still_never_rewritten(self):
        jobs.commit_attempt(self.topic, "j1", "a1", jsonl({"v": 1}))
        with self.assertRaises(FileExistsError):
            jobs.commit_attempt(self.topic, "j1", "a1", jsonl({"v": 2}))
        with self.assertRaises(FileExistsError):
            jobs.init_attempt(self.topic, "j1", "a1", {})

    RAW = b'{"url": "https://e.example/a"}\n{"url": "https://e.example/\xff\xfe"}\n{"url": "https://e.example/c"}\n'

    def test_a_line_with_invalid_utf8_is_quarantined_not_repaired(self):
        meta = jobs.commit_attempt(self.topic, "j1", "a1", self.RAW)
        self.assertEqual(meta["record_count"], 2)
        self.assertEqual([m["line"] for m in meta["malformed_lines"]], [2])
        self.assertIn("UnicodeDecodeError", meta["malformed_lines"][0]["error"])
        urls = [r["url"] for r in jobs.read_attempt(self.topic, "j1", "a1")["records"]]
        self.assertEqual(urls, ["https://e.example/a", "https://e.example/c"])
        self.assertNotIn("�", (self.attempt_dir() / "result.jsonl").read_text(encoding="utf-8"))

    def test_cli_commit_from_a_file_and_from_stdin_quarantines_the_same_line(self):
        source = self.root / "answer.jsonl"
        source.write_bytes(self.RAW)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(jobs.main(["commit", str(self.topic), "j1", "a1", "--input", str(source)]), 0)
        self.assertEqual([m["line"] for m in json.loads(out.getvalue())["malformed_lines"]], [2])
        fake_stdin = types.SimpleNamespace(buffer=io.BytesIO(self.RAW))
        with patch.object(sys, "stdin", fake_stdin), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(jobs.main(["commit", str(self.topic), "j1", "a2"]), 0)
        meta = json.loads(out.getvalue())
        self.assertEqual((meta["record_count"], [m["line"] for m in meta["malformed_lines"]]), (2, [2]))

    def test_text_input_still_works_and_blank_lines_are_ignored(self):
        meta = jobs.commit_attempt(self.topic, "j1", "a1", "\n" + jsonl({"v": 1}) + "\r\n\n")
        self.assertEqual((meta["record_count"], meta["malformed_lines"]), (1, []))


class NoPersonalPathLeakTests(unittest.TestCase):
    # 公開物に入れない語。この試験ファイル自身にも書かないよう、断片をつなげて作る
    BANNED = ("cache" + "08", "~/." + "claude", "CLAUDE" + ".md")

    def test_new_and_changed_files_have_no_personal_paths(self):
        paths = [SCRIPTS / n for n in ("_core.py", "corpus.py", "jobs.py", "chain.py", "digest.py", "ingest.py")]
        for path in paths + [Path(__file__)]:
            text = path.read_text(encoding="utf-8")
            for word in self.BANNED:
                self.assertNotIn(word, text, f"{path.name} に個人の語がある")


if __name__ == "__main__":
    unittest.main()
