"""v4 の W1: 共通部品 _core.py と、fetch.py の取得系の追加（Fake-IP・PDF・画像ロック・Wayback）を検査する。

_core.py は標準ライブラリだけの部品で、fetch.py・watch.py・report.py・dashboard.py が同じ判定を使う。
ここでは部品そのものの契約と、取得の流れの中で期待どおり働くかを確認する。
"""

import contextlib
import hashlib
import importlib.util
import io
import ipaddress
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills/imozuru/scripts"
PUBLIC_IP = "93.184.215.14"


def symlink_or_skip(test, link, target, **kwargs):
    """シンボリックリンクを作る。作れない環境（管理者でない Windows など）では、その試験を飛ばす。"""
    try:
        link.symlink_to(target, **kwargs)
    except NotImplementedError as exc:
        test.skipTest(f"Symlinks unavailable: {exc}")
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:  # 権限が無いとき（WinError 1314）だけ飛ばす
            raise
        test.skipTest(f"Symlinks unavailable: {exc}")


def load(name, directory=SCRIPTS):
    spec = importlib.util.spec_from_file_location(f"w1_{name}", directory / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sys.path.insert(0, str(SCRIPTS))
import _core  # noqa: E402

fetch = load("fetch")
watch = load("watch")
report = load("report")
dashboard = load("dashboard")
imogui = load("imogui", ROOT / "skills/imogui/scripts")

# 環境変数に引きずられないように、どの試験もこの2つを自分で決める
CLEAN_ENV = {"IMOZURU_ALLOW_PRIVATE": "", "IMOZURU_ALLOW_FAKE_IP": ""}


class NormalizeOriginTests(unittest.TestCase):
    def test_unknown_spellings(self):
        for value in (None, "", "   ", "不明", "unknown", " Unknown "):
            self.assertEqual(_core.normalize_origin(value), "不明", repr(value))

    def test_arxiv_spellings_become_one_key(self):
        same = [
            "arxiv:2401.12345v2", "ARXIV:2401.12345", "https://arxiv.org/abs/2401.12345v3",
            "https://www.arxiv.org/pdf/2401.12345.pdf", "https://export.arxiv.org/abs/2401.12345",
            "https://arxiv.org/html/2401.12345v1", "https://ar5iv.org/abs/2401.12345",
            "https://ar5iv.labs.arxiv.org/html/2401.12345", "https://arxiv.org/pdf/2401.12345v2.pdf",
            "10.48550/arXiv.2401.12345".join(["doi:", ""]), "https://doi.org/10.48550/arXiv.2401.12345",
        ]
        for value in same:
            self.assertEqual(_core.normalize_origin(value), "arxiv:2401.12345", value)

    def test_old_style_arxiv_ids_with_multi_letter_subcategories(self):
        cases = {
            "https://arxiv.org/abs/cond-mat.mes-hall/9901001v2": "arxiv:cond-mat.mes-hall/9901001",
            "arxiv:hep-th/9901001": "arxiv:hep-th/9901001",
            "https://arxiv.org/pdf/hep-th/9901001.pdf": "arxiv:hep-th/9901001",
            "https://arxiv.org/abs/math.AG/0601001": "arxiv:math.ag/0601001",
            "arxiv:math.AG/0601001v3": "arxiv:math.ag/0601001",
            "doi:10.48550/arXiv.hep-th/9901001": "arxiv:hep-th/9901001",
        }
        for value, expected in cases.items():
            self.assertEqual(_core.normalize_origin(value), expected, value)

    def test_doi_spellings(self):
        for value in ("doi:10.1000/ABC.1", "https://doi.org/10.1000/abc.1", "https://dx.doi.org/10.1000/ABC.1/",
                      "DOI:10.1000/abc.1."):
            self.assertEqual(_core.normalize_origin(value), "doi:10.1000/abc.1", value)
        self.assertEqual(_core.doi_key("10.1000/XyZ"), "doi:10.1000/xyz")
        self.assertEqual(_core.doi_key("10.48550/ARXIV.2401.12345v2"), "arxiv:2401.12345")

    def test_doi_key_rejects_unsafe_or_malformed(self):
        for bad in ("10.1000/a b", "10.1000/a\tb", "10.1000/a\"b", "10.1000/<x>", "not-a-doi", "10.1/x",
                    "10.1000/a\u202eb", "10.1000/a\\b"):
            with self.assertRaises(ValueError, msg=bad):
                _core.doi_key(bad)

    def test_url_is_canonicalised(self):
        cases = {
            "https://www.Example.com:443/a/b/?utm_source=x&id=3&fbclid=z&gclid=1#frag": "https://example.com/a/b?id=3",
            "http://m.example.com:80/page/": "http://example.com/page",
            "https://example.com:8080/x": "https://example.com:8080/x",
            "https://example.com/?ref_src=tw&mc_cid=1&mc_eid=2&utm_medium=a": "https://example.com",
            "https://www.com/x": "https://com/x".replace("com/x", "www.com/x"),
            "https://m.jp/": "https://m.jp",
            "https://example.com/Path/CaseKept": "https://example.com/Path/CaseKept",
            "https://example.com/p?Utm_Source=a&q=1": "https://example.com/p?q=1",
        }
        for value, expected in cases.items():
            self.assertEqual(_core.normalize_origin(value), expected, value)

    def test_unsafe_origins_are_rejected(self):
        for bad in ("javascript:alert(1)", "data:text/html,<b>x", "file:///etc/passwd", "ftp://example.com/x",
                    "vbscript:x", "http://", "https://user:pw@example.com/", "https://@example.com/",
                    "https://example.com:0/", "https://example.com:70000/", "https://exa mple.com/",
                    "https://example.com/\"x", "https://example.com/<x>", "https://example.com/a\\b",
                    "a\x00b", "a\u202eb", "a\ud800b", "a\nb", "a\u200bb", 5, b"x", ["x"]):
            with self.assertRaises(ValueError, msg=repr(bad)):
                _core.normalize_origin(bad)

    def test_free_text_is_folded(self):
        self.assertEqual(_core.normalize_origin("Data: 総務省統計局 2023"), "data: 総務省統計局 2023")
        self.assertEqual(_core.normalize_origin("  Foo \u00a0 BAR  baz "), "foo bar baz")
        self.assertEqual(_core.normalize_origin("e\u0301cole"), "\u00e9cole")

    def test_report_reexports_the_same_function(self):
        self.assertIs(report.normalize_origin, _core.normalize_origin)


class MaskMarkupTests(unittest.TestCase):
    def check_invariants(self, text, **kwargs):
        masked = _core.mask_markup(text, **kwargs)
        self.assertEqual(len(masked), len(text))
        self.assertEqual([i for i, c in enumerate(masked) if c == "\n"], [i for i, c in enumerate(text) if c == "\n"])
        for a, b in zip(text, masked):
            self.assertIn(b, (a, " "))
        return masked

    def test_fenced_code_blocks(self):
        text = "前\n```python\nx = [1]\n```\n後 [a]\n~~~\nraw (b)\n~~~\n  ```\nindented [c]\n  ```\nend"
        masked = self.check_invariants(text)
        self.assertEqual(masked.split("\n")[0], "前")
        self.assertNotIn("x = [1]", masked)
        self.assertNotIn("raw (b)", masked)
        self.assertNotIn("indented [c]", masked)
        self.assertIn("後 [a]", masked)
        self.assertTrue(masked.endswith("end"))

    def test_four_space_indent_is_not_a_fence_and_unclosed_fence_runs_to_the_end(self):
        self.assertEqual(_core.mask_markup("    ```\n[a]"), "    ```\n[a]")
        masked = self.check_invariants("ok\n```\n[never closed]\nstill code")
        self.assertEqual(masked.split("\n")[0], "ok")
        self.assertNotIn("never closed", masked)

    def test_crlf_text_closes_fences_and_keeps_every_character_position(self):
        text = "前\r\n```\r\nx [y]\r\n```\r\n後 [a]\r\n\r\n`one\r\n\r\ntwo` end\r\n"
        masked = self.check_invariants(text)
        self.assertNotIn("x [y]", masked)
        self.assertIn("後 [a]", masked)
        self.assertIn("`one", masked)  # 空行（CRLF）をまたぐコードは閉じない
        self.assertIn("two` end", masked)

    def test_fence_needs_at_least_as_many_markers_to_close(self):
        masked = self.check_invariants("````\n```\nx [y]\n````\nafter [z]")
        self.assertNotIn("x [y]", masked)
        self.assertIn("after [z]", masked)

    def test_inline_code_spans(self):
        masked = self.check_invariants("使う `arr[0]` と ``a ` b`` を [label] の外へ")
        self.assertNotIn("arr[0]", masked)
        self.assertNotIn("a ` b", masked)
        self.assertIn("[label]", masked)
        # 閉じない並びと、長さの違う並びは本文のまま
        self.assertEqual(_core.mask_markup("a ` b"), "a ` b")
        self.assertEqual(_core.mask_markup("a ``b` c"), "a ``b` c")

    def test_inline_code_does_not_cross_blank_lines_and_escaped_backtick_is_literal(self):
        text = "a `open\n\nclose` b"
        self.assertEqual(_core.mask_markup(text), text)
        self.assertEqual(_core.mask_markup("a \\`x\\` b"), "a \\`x\\` b")
        self.assertNotIn("two", _core.mask_markup("a `one\ntwo` b"))

    def test_link_and_image_targets_with_nested_parens(self):
        text = "see [doc](https://e.com/x_(y)/z) and ![img](a.png \"t\") then [t](u)"
        masked = self.check_invariants(text)
        self.assertNotIn("e.com", masked)
        self.assertNotIn("a.png", masked)
        self.assertIn("[doc]", masked)
        self.assertIn("see", masked)
        self.assertIn("and", masked)
        self.assertIn("then", masked)
        # 閉じない括弧は何も隠さない
        self.assertEqual(_core.mask_markup("[a](unclosed"), "[a](unclosed")

    def test_html_comments_only_when_asked(self):
        text = "a <!-- hidden [x]\nmore --> b"
        self.assertEqual(_core.mask_markup(text), text)
        masked = self.check_invariants(text, mask_comments=True)
        self.assertNotIn("hidden", masked)
        self.assertTrue(masked.startswith("a ") and masked.endswith(" b"))

    def test_length_and_newlines_survive_random_markup(self):
        rnd = random.Random(7)
        parts = ["`", "``", "```", "~~~", "[", "]", "(", ")", "](", "\n", "\n\n", " ", "x", "日本", "<!--", "-->", "\\", "\r"]
        for _ in range(300):
            text = "".join(rnd.choice(parts) for _ in range(rnd.randint(0, 40)))
            for comments in (False, True):
                self.check_invariants(text, mask_comments=comments)


class QuoteVerificationTests(unittest.TestCase):
    def check(self, lines, text, *, line=1, end=None, suffix=".md", **kwargs):
        return _core.verify_quote_lines(lines, suffix, {"line": line, "end": end, "text": text}, **kwargs)

    def test_plain_match_with_context(self):
        lines = [f"line {i}" for i in range(1, 11)]
        got = self.check(lines, "line 5", line=5, context_lines=2)
        self.assertTrue(got.ok)
        self.assertEqual((got.c0, got.c1), (3, 7))
        self.assertEqual(got.context, lines[2:7])
        self.assertEqual(got.warnings, [])

    def test_within_two_lines_window_and_bullets(self):
        lines = ["a", "b", "- 箇条書きの項目", "- 別の項目", "e"]
        self.assertTrue(self.check(lines, "箇条書きの項目 別の項目", line=1, end=2).ok)
        self.assertTrue(self.check(lines, "箇条書きの項目", line=3).ok)
        self.assertFalse(self.check(lines, "見つからない文", line=3).ok)

    def test_invalid_line_specs_fail(self):
        lines = ["a b c", "d e f"]
        for q in ({"line": 0, "text": "a"}, {"line": 3, "text": "a"}, {"line": 2, "end": 1, "text": "a"},
                  {"line": True, "text": "a"}, {"line": "1", "text": "a"}, {"line": 1, "end": 9, "text": "a"},
                  {"line": 1, "text": ""}, {"line": 1, "text": "   "}, {"line": 1}):
            self.assertFalse(_core.verify_quote_lines(lines, ".md", q).ok, q)

    def test_negative_sign_and_mid_number_guards(self):
        lines = ["気温は −5 度まで下がる。", "15 mg を投与し、2.5 mg に減らした。", "COVID-19 は流行した。"]
        self.assertTrue(self.check(lines, "−5 度まで", line=1).ok)
        self.assertFalse(self.check(lines, "5 度まで", line=1).ok)
        self.assertFalse(self.check(lines, "5 mg を投与", line=2).ok)
        self.assertFalse(self.check(lines, "5 mg に減らした", line=2).ok)
        self.assertTrue(self.check(lines, "15 mg を投与", line=2).ok)
        self.assertTrue(self.check(lines, "2.5 mg に減らした", line=2).ok)
        self.assertTrue(self.check(lines, "19 は流行した", line=3).ok)  # 語の中のハイフンは負号でない

    def test_inside_number_and_after_minus_helpers(self):
        self.assertTrue(_core.inside_number("a 15 mg", 3))
        self.assertTrue(_core.inside_number("a 2.5 mg", 4))
        self.assertFalse(_core.inside_number("a 5 mg", 2))
        self.assertFalse(_core.inside_number("x5", 0))
        self.assertTrue(_core.after_minus("速度 -5", 4))
        self.assertFalse(_core.after_minus("COVID-19", 6))

    def test_line_numbers_do_not_move_on_form_feeds(self):
        text = "page1 first\npage1 second\n\fpage2 first\npage2 second\n\f"
        lines = text.split("\n")
        self.assertEqual(len(text.splitlines()), len(lines) + 1)  # splitlines() は \f も改行に数える
        self.assertTrue(self.check(lines, "page2 second", line=4, suffix=".txt").ok)
        self.assertFalse(self.check(lines, "page2 second", line=7, suffix=".txt").ok)

    def test_strict_line_span_cap(self):
        lines = [f"row {i} words" for i in range(1, 80)]
        text = "row 3 words … row 40 words"
        self.assertFalse(self.check(lines, text, line=3, end=40, strict_omission=True).ok)
        self.assertTrue(self.check(lines, text, line=3, end=40).ok)
        edge = self.check(lines, "row 3 words … row 32 words", line=3, end=32, strict_omission=True)
        self.assertTrue(edge.ok, edge.reason)  # ちょうど 30 行
        self.assertFalse(self.check(lines, "row 3 words … row 33 words", line=3, end=33, strict_omission=True).ok)

    def test_strict_omission_gap_limit_depends_on_sentence_boundary(self):
        filler = "あ" * 150
        far = [f"最初の断片です。{filler}。最後の断片です。"]
        far_same_sentence = [f"最初の断片です、{filler}、最後の断片です。"]
        near = ["最初の断片です。短い間。最後の断片です。"]
        text = "最初の断片です … 最後の断片です"
        self.assertFalse(self.check(far, text, strict_omission=True).ok)
        self.assertTrue(self.check(far, text).ok)
        self.assertTrue(self.check(far_same_sentence, text, strict_omission=True).ok)
        self.assertTrue(self.check(near, text, strict_omission=True).ok)

    def test_strict_minimum_fragment_length(self):
        ja = ["これは日本語の長い文章です。"]
        self.assertFalse(self.check(ja, "これは日本 … です。", strict_omission=True).ok)  # 後ろが 3 字
        self.assertFalse(self.check(ja, "これは日 … 文章です。", strict_omission=True).ok)  # 前が 4 字
        self.assertTrue(self.check(ja, "これは日本 … 文章です。", strict_omission=False).ok)
        self.assertTrue(self.check(ja, "これは日本語 … 長い文章です。", strict_omission=True).ok)  # 6 字と 6 字
        en = ["The quick brown fox jumps over the lazy dog today."]
        self.assertFalse(self.check(en, "The quick … lazy dog today.", strict_omission=True).ok)  # 2 語
        self.assertTrue(self.check(en, "The quick brown … the lazy dog", strict_omission=True).ok)  # 3 語と 3 語

    def test_negation_in_omitted_text_warns_without_failing(self):
        lines = ["The drug works well, but it does not cure all cases of the disease today."]
        got = self.check(lines, "The drug works well … cases of the disease", strict_omission=True)
        self.assertTrue(got.ok, got.reason)
        self.assertEqual(len(got.warnings), 1)
        ja = ["この方法は有効である。しかし全員には効かない場合が多い。"]
        got = self.check(ja, "この方法は有効である … 場合が多い")
        self.assertTrue(got.ok)
        self.assertTrue(got.warnings)
        calm = ["The drug works well in most of the cases of the disease today."]
        self.assertEqual(self.check(calm, "The drug works well … cases of the disease").warnings, [])

    def test_verify_quote_file_boundaries(self):
        with tempfile.TemporaryDirectory() as tmp:
            topic = Path(tmp) / "topic"
            src = topic / "sources"
            src.mkdir(parents=True)
            (src / "a.md").write_text("one\ntwo target words\nthree\n", encoding="utf-8")
            (Path(tmp) / "secret.md").write_text("two target words\n", encoding="utf-8")
            symlink_or_skip(self, topic / "sources" / "link.md", Path(tmp) / "secret.md")
            ok = _core.verify_quote_file(src, {"file": "a.md", "line": 2, "text": "target words"})
            self.assertTrue(ok.ok)
            self.assertEqual(ok.context, ["one", "two target words", "three", ""])
            for name in ("../secret.md", "link.md", "/etc/passwd", "C:\\x.md", "missing.md", "", None):
                got = _core.verify_quote_file(src, {"file": name, "line": 1, "text": "target"})
                self.assertFalse(got.ok, name)
                self.assertEqual((got.context, got.c0, got.c1), ([], 0, 0))

    def test_report_verify_keeps_its_four_tuple_and_context_width(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "topic" / "sources"
            src.mkdir(parents=True)
            (src / "a.md").write_text("\n".join(f"line {i}" for i in range(1, 30)), encoding="utf-8")
            got = report.verify(src, {"file": "a.md", "line": 15, "text": "line 15"})
            self.assertEqual(got[0], True)
            self.assertEqual((got[2], got[3]), (15 - report.CONTEXT_LINES, 15 + report.CONTEXT_LINES))
            self.assertEqual(len(got[1]), 2 * report.CONTEXT_LINES + 1)
            self.assertEqual(report.verify(src, {"file": "a.md", "line": 15, "text": "nothing like it"})[0], False)


def legacy_snapshot(src):
    """W1 より前の dashboard.py・imogui.py と同じ算法（付属の索引を数えない点だけが新しい）。"""
    import stat
    base = Path(os.path.realpath(src))
    overall = hashlib.sha256()
    stems = set()
    for dirpath, dirs, files in os.walk(base, followlinks=False):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and not os.path.islink(os.path.join(dirpath, d)))
        cur = Path(dirpath)
        rel_dir = "" if cur == base else cur.relative_to(base).as_posix()
        for fname in sorted(files):
            if fname.startswith(".") or os.path.islink(cur / fname):
                continue
            rel = f"{rel_dir}/{fname}" if rel_dir else fname
            st = os.lstat(cur / fname)
            if not stat.S_ISREG(st.st_mode):
                continue
            stems.add((rel_dir, (cur / fname).stem))
            overall.update(f"{rel}\0{st.st_size}\0{hashlib.sha256((cur / fname).read_bytes()).hexdigest()}\n".encode())
    return len(stems), overall.hexdigest()[:16]


class SourcesSnapshotTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.src = self.root / "sources"
        (self.src / "sub").mkdir(parents=True)
        (self.src / "a.md").write_text("alpha\n", encoding="utf-8")
        (self.src / "b.pdf").write_bytes(b"%PDF-1.4 bytes")
        (self.src / "b.txt").write_text("bravo\n", encoding="utf-8")
        (self.src / "sub" / "c.md").write_text("charlie\n", encoding="utf-8")

    def test_matches_the_pre_w1_algorithm_and_the_other_modules(self):
        expected = legacy_snapshot(self.src)
        self.assertEqual(_core.sources_snapshot_tuple(self.src), expected)
        self.assertEqual(dashboard.sources_snapshot(self.src), expected)
        self.assertEqual(dashboard.count_sources(self.src), expected[0])
        self.assertEqual(_core.sources_snapshot(self.src), f"v1:{expected[0]}:{expected[1]}")
        self.assertEqual(_core.sources_snapshot(self.src), imogui.sources_snapshot(self.src))
        self.assertEqual(expected[0], 3)  # b.pdf と b.txt は同じ語幹で1本

    def test_pages_sidecar_never_changes_count_or_hash(self):
        before = (_core.count_sources(self.src), _core.sources_snapshot_tuple(self.src), _core.sources_snapshot(self.src))
        (self.src / "b.pages.json").write_text("{}", encoding="utf-8")
        (self.src / "sub" / "z.pages.json").write_text("{}", encoding="utf-8")
        after = (_core.count_sources(self.src), _core.sources_snapshot_tuple(self.src), _core.sources_snapshot(self.src))
        self.assertEqual(before, after)
        self.assertTrue(_core.is_sidecar_index("b.pages.json"))
        self.assertFalse(_core.is_sidecar_index("b.pages.json.md"))
        self.assertFalse(_core.is_sidecar_index("pages.md"))

    def test_hidden_files_and_symlinks_are_skipped(self):
        before = _core.sources_snapshot_tuple(self.src)
        (self.src / ".hidden.md").write_text("x", encoding="utf-8")
        (self.src / ".dir").mkdir()
        (self.src / ".dir" / "d.md").write_text("x", encoding="utf-8")
        outside = self.root / "outside.md"
        outside.write_text("secret", encoding="utf-8")
        symlink_or_skip(self, self.src / "link.md", outside)
        symlink_or_skip(self, self.src / "linkdir", self.root, target_is_directory=True)
        self.assertEqual(_core.sources_snapshot_tuple(self.src), before)

    def test_missing_directories(self):
        empty = hashlib.sha256().hexdigest()[:16]
        missing = self.root / "nope"
        self.assertEqual(_core.sources_snapshot_tuple(missing), (0, empty))
        self.assertEqual(_core.count_sources(missing), 0)
        self.assertEqual(_core.sources_snapshot(missing), "")
        self.assertEqual(_core.sources_snapshot(None), "")
        link = self.root / "link"
        symlink_or_skip(self, link, self.src, target_is_directory=True)
        self.assertEqual(_core.sources_snapshot(link), "")
        self.assertEqual(_core.count_sources(link), 0)

    def test_multi_matches_imogui(self):
        other = self.root / "other" / "sources"
        other.mkdir(parents=True)
        (other / "x.md").write_text("x", encoding="utf-8")
        mapping = {"t1": self.src, "t2": other}
        self.assertEqual(_core.sources_snapshot_multi(mapping), imogui.sources_snapshot_multi(mapping))
        self.assertTrue(_core.sources_snapshot_multi(mapping).startswith("v2:2:4:"))

    def test_content_change_changes_the_hash(self):
        before = _core.sources_snapshot(self.src)
        (self.src / "a.md").write_text("alpha changed\n", encoding="utf-8")
        self.assertNotEqual(_core.sources_snapshot(self.src), before)


class TextHelperTests(unittest.TestCase):
    def test_reading_units_for_each_script(self):
        self.assertEqual(_core.reading_units("これは日本語です"), 8)
        self.assertEqual(_core.reading_units("한국어 문장"), 5)
        self.assertEqual(_core.reading_units("Hello, world 123"), 3)
        self.assertEqual(_core.reading_units("Python で書く"), 4)
        samples = {
            "cyrillic": "Привет мир", "arabic": "مرحبا بالعالم", "greek": "Γειά σου κόσμε",
            "hebrew": "שלום עולם", "devanagari": "नमस्ते दुनिया", "vietnamese": "xin chào thế giới",
        }
        for name, text in samples.items():
            self.assertGreaterEqual(_core.reading_units(text), 2, name)
        self.assertEqual(_core.reading_units("Привет мир"), 2)
        self.assertEqual(_core.reading_units("مرحبا بالعالم"), 2)
        self.assertEqual(_core.reading_units("!?…  \n"), 0)
        self.assertEqual(_core.reading_units(""), 0)

    def test_strip_zero_width_only_for_the_check(self):
        raw = "F\u200b-0\u200c1\u200d\u2060\ufeff"
        self.assertEqual(_core.strip_zero_width_for_id_check(raw), "F-01")
        self.assertEqual(raw.count("\u200b"), 1)  # 呼び元の文字列は変わらない
        self.assertEqual(_core.strip_zero_width_for_id_check("通常の文"), "通常の文")


class CoreNetworkTests(unittest.TestCase):
    def test_is_ip_literal(self):
        for literal in ("198.18.0.1", "[::1]", "::1", "[2001:db8::1]", "198.18.0.1.", "3323068417", "0xc6120001",
                        "198.18.1", "0306.022.0.1", "0xc6.0x12.0.1", "１９８．１８．０．１", "198。18。0。1", "fe80::1%eth0"):
            self.assertTrue(_core.is_ip_literal(literal), literal)
        for name in ("example.com", "0xdeadbeef.com", "localhost", "a1.b2.example", "198.18.0.1.example.com",
                     "xn--bcher-kva.example", "", "."):
            self.assertFalse(_core.is_ip_literal(name), name)

    def test_blocked_and_allowed_ips(self):
        fake = ipaddress.ip_address("198.18.0.1")
        mapped = ipaddress.ip_address("::ffff:198.18.0.1")
        with patch.dict(os.environ, CLEAN_ENV):
            self.assertFalse(_core.is_blocked_ip(ipaddress.ip_address(PUBLIC_IP)))
            self.assertTrue(_core.is_blocked_ip(fake))
            self.assertFalse(_core.is_blocked_ip(fake, allow_fake_ip=True))
            self.assertFalse(_core.is_blocked_ip(mapped, allow_fake_ip=True))
            self.assertTrue(_core.is_blocked_ip(fake, host_is_literal=True, allow_fake_ip=True))
            self.assertTrue(_core.is_blocked_ip(ipaddress.ip_address("127.0.0.1"), allow_fake_ip=True))
            self.assertTrue(_core.is_blocked_ip(ipaddress.ip_address("10.0.0.1"), allow_fake_ip=True))
            self.assertTrue(_core.is_blocked_ip(ipaddress.ip_address("::ffff:127.0.0.1"), allow_fake_ip=True))
        with patch.dict(os.environ, {**CLEAN_ENV, "IMOZURU_ALLOW_FAKE_IP": "1"}):
            self.assertFalse(_core.is_blocked_ip(fake))
            self.assertTrue(_core.is_blocked_ip(fake, allow_fake_ip=False))
        with patch.dict(os.environ, {**CLEAN_ENV, "IMOZURU_ALLOW_FAKE_IP": "yes"}):
            self.assertTrue(_core.is_blocked_ip(fake))  # 「1」だけを許可の印にする

    def test_check_resolved_ips_looks_at_every_address(self):
        with patch.dict(os.environ, CLEAN_ENV):
            self.assertEqual(_core.check_resolved_ips("example.com", [PUBLIC_IP]), None)
            hit = _core.check_resolved_ips("example.com", ["198.18.0.1"])
            self.assertEqual(hit, (ipaddress.ip_address("198.18.0.1"), True))
            self.assertEqual(_core.check_resolved_ips("example.com", ["198.18.0.1"], allow_fake_ip=True), None)
            mixed = _core.check_resolved_ips("example.com", ["198.18.0.1", "127.0.0.1"], allow_fake_ip=True)
            self.assertEqual(mixed, (ipaddress.ip_address("127.0.0.1"), False))
            mixed_reverse = _core.check_resolved_ips("example.com", ["127.0.0.1", "198.18.0.1"], allow_fake_ip=True)
            self.assertEqual(mixed_reverse[0], ipaddress.ip_address("127.0.0.1"))
            literal = _core.check_resolved_ips("198.18.0.1", ["198.18.0.1"], allow_fake_ip=True)
            self.assertEqual(literal, (ipaddress.ip_address("198.18.0.1"), False))
            embedded = _core.check_resolved_ips("example.com", ["64:ff9b::7f00:1"], allow_fake_ip=True)
            self.assertIsNotNone(embedded)  # NAT64 の中に 127.0.0.1 が入っている
            self.assertIn(ipaddress.ip_address("127.0.0.1"), _core.addresses_inside(ipaddress.ip_address("64:ff9b::7f00:1")))
            self.assertIsNone(_core.check_resolved_ips("example.com", ["127.0.0.1"], allow_private=True))
            self.assertEqual(_core.check_resolved_ips("example.com", ["fe80::1%eth0"])[0], ipaddress.ip_address("fe80::1"))

    def test_check_url_safety_messages_and_resolver_injection(self):
        calls = []

        def resolver(host):
            calls.append(host)
            return ["198.18.0.7"]

        with patch.dict(os.environ, CLEAN_ENV):
            reason = _core.check_url_safety("http://cdn.example/x", resolver=resolver)
            self.assertIn("手元や内側の宛先（198.18.0.7）", reason)
            self.assertIn("IMOZURU_ALLOW_FAKE_IP=1", reason)
            self.assertIn("IMOZURU_ALLOW_PRIVATE=1", reason)
            plain = _core.check_url_safety("http://cdn.example/x", resolver=lambda h: ["127.0.0.1"])
            self.assertIn("IMOZURU_ALLOW_PRIVATE=1", plain)
            self.assertNotIn("FAKE_IP", plain)
            literal = _core.check_url_safety("http://198.18.0.7/x", resolver=resolver)
            self.assertNotIn("FAKE_IP", literal)
            self.assertEqual(_core.check_url_safety("https://cdn.example/x", resolver=lambda h: [PUBLIC_IP]), None)
            self.assertEqual(calls, ["cdn.example", "198.18.0.7"])
        with patch.dict(os.environ, {**CLEAN_ENV, "IMOZURU_ALLOW_PRIVATE": "1"}):
            boom = []
            self.assertIsNone(_core.check_url_safety("http://127.0.0.1/", resolver=lambda h: boom.append(h) or ["127.0.0.1"]))
            self.assertEqual(boom, [])  # 検査を外すときは名前も引かない
            self.assertIn("http(s)", _core.check_url_safety("ftp://x/", resolver=lambda h: []))

    def test_core_has_no_sibling_imports(self):
        source = (SCRIPTS / "_core.py").read_text(encoding="utf-8")
        for name in ("fetch", "watch", "report", "dashboard", "skin", "palette", "chain", "digest", "ingest"):
            self.assertNotRegex(source, rf"(?m)^\s*(?:import|from)\s+{name}\b")


class FakeIpBoundaryTests(unittest.TestCase):
    """PR #26: 名前を引いた先が 198.18.0.0/15 のときだけ、IMOZURU_ALLOW_FAKE_IP=1 で通す。fetch.py と watch.py の両方。"""

    modules = (fetch, watch)
    LITERALS = ("http://198.18.0.1/", "http://3323068417/", "http://0xc6120001/", "http://198.18.1/",
                "http://[::ffff:198.18.0.1]/", "http://198.18.0.1:8080/x", "http://０xc6120001/")

    def env(self, **extra):
        patcher = patch.dict(os.environ, {**CLEAN_ENV, **extra})
        patcher.start()
        self.addCleanup(patcher.stop)

    def resolving(self, module, addrs):
        patcher = patch.object(module, "resolve", lambda host: list(addrs))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_dns_name_into_fake_ip_is_blocked_by_default(self):
        self.env()
        for module in self.modules:
            self.resolving(module, ["198.18.0.1"])
            reason = module.url_problem("https://cdn.example/x")
            self.assertIn("手元や内側の宛先", reason)
            self.assertIn("IMOZURU_ALLOW_FAKE_IP=1", reason)

    def test_dns_name_into_fake_ip_is_allowed_with_the_switch(self):
        self.env(IMOZURU_ALLOW_FAKE_IP="1")
        for module in self.modules:
            for answer in (["198.18.0.1"], ["198.19.255.254"], ["::ffff:198.18.0.1"], ["198.18.0.1", PUBLIC_IP]):
                self.resolving(module, answer)
                self.assertIsNone(module.url_problem("https://cdn.example/x"), (module.__name__, answer))

    def test_ip_literals_stay_blocked_even_with_the_switch(self):
        self.env(IMOZURU_ALLOW_FAKE_IP="1")
        for module in self.modules:
            self.resolving(module, ["198.18.0.1"])
            for url in self.LITERALS:
                reason = module.url_problem(url)
                self.assertIsNotNone(reason, (module.__name__, url))
                self.assertNotIn("FAKE_IP", reason, url)

    def test_mixed_answers_stay_blocked(self):
        self.env(IMOZURU_ALLOW_FAKE_IP="1")
        for module in self.modules:
            for answer in (["198.18.0.1", "127.0.0.1"], ["127.0.0.1", "198.18.0.1"], ["198.18.0.1", "10.1.2.3"],
                           ["198.18.0.1", "::1"], ["198.18.0.1", "64:ff9b::7f00:1"]):
                self.resolving(module, answer)
                self.assertIn("手元や内側の宛先", module.url_problem("https://cdn.example/x") or "", (module.__name__, answer))

    def test_other_private_ranges_are_not_covered_by_the_switch(self):
        self.env(IMOZURU_ALLOW_FAKE_IP="1")
        for module in self.modules:
            for answer in (["127.0.0.1"], ["10.0.0.1"], ["192.168.1.1"], ["169.254.169.254"], ["::1"], ["fc00::1"]):
                self.resolving(module, answer)
                self.assertIsNotNone(module.url_problem("https://cdn.example/x"), (module.__name__, answer))

    def test_private_switch_still_disables_everything(self):
        self.env(IMOZURU_ALLOW_PRIVATE="1")
        for module in self.modules:
            self.resolving(module, ["127.0.0.1"])
            self.assertIsNone(module.url_problem("https://cdn.example/x"))

    def test_pinned_connection_applies_the_same_rule(self):
        for module in self.modules:
            dialled = []
            with patch.object(module, "_dial", lambda ip, port, timeout, src: dialled.append(ip) or "sock"):
                self.resolving(module, ["198.18.0.1"])
                with patch.dict(os.environ, CLEAN_ENV):
                    with self.assertRaises(module.UnsafeURL):
                        module._pinned_connection("cdn.example", 443, 5, None)
                    self.assertEqual(dialled, [])
                with patch.dict(os.environ, {**CLEAN_ENV, "IMOZURU_ALLOW_FAKE_IP": "1"}):
                    self.assertEqual(module._pinned_connection("cdn.example", 443, 5, None), "sock")
                    self.assertEqual(dialled, ["198.18.0.1"])
                    with self.assertRaises(module.UnsafeURL):  # IP を直接書いたホストは、つなぐ直前の検査でも通さない
                        module._pinned_connection("198.18.0.1", 80, 5, None)
                    with self.assertRaises(module.UnsafeURL):
                        module._pinned_connection("3323068417", 80, 5, None)
                    self.resolving(module, ["198.18.0.1", "127.0.0.1"])
                    with self.assertRaises(module.UnsafeURL):
                        module._pinned_connection("cdn.example", 80, 5, None)

    def test_redirect_into_a_literal_fake_ip_is_blocked(self):
        self.env(IMOZURU_ALLOW_FAKE_IP="1")
        for module in self.modules:
            self.resolving(module, ["198.18.0.1"])
            handler = module._Redirect308()
            req = module.urllib.request.Request("https://cdn.example/start")
            with self.assertRaises(module.UnsafeURL):
                handler.redirect_request(req, io.BytesIO(b""), 302, "Found", {}, "http://198.18.0.1/secret")

    def test_wrappers_keep_the_old_seams(self):
        for module in self.modules:
            self.assertEqual(module._ascii_host("bücher.example"), "xn--bcher-kva.example")
            self.assertEqual(module.ascii_url("https://bücher.example/パス"),
                             _core.ascii_url("https://bücher.example/パス"))
            self.assertEqual(module._addresses_inside(ipaddress.ip_address("::ffff:127.0.0.1"))[1],
                             ipaddress.ip_address("127.0.0.1"))
        self.assertTrue(watch._is_public_ip(ipaddress.ip_address(PUBLIC_IP)))
        self.assertFalse(watch._is_public_ip(ipaddress.ip_address("198.18.0.1")))


# ---------------------------------------------------------------------------
# PDF（Issue #28）

GOOD_JA = ("吾輩は猫である。名前はまだ無い。どこで生れたかとんと見当がつかぬ。何でも薄暗いじめじめした所で"
           "ニャーニャー泣いていた事だけは記憶している。吾輩はここで始めて人間というものを見た。")
LEGIT = {
    "ja": GOOD_JA * 2,
    "en": "It is a truth universally acknowledged, that a single man in possession of a good fortune, must be in want "
          "of a wife. However little known the feelings or views of such a man may be on his first entering a "
          "neighbourhood. The ﬁnal ﬂow of the ﬁeld is clear. " * 2,
    "ru": "Все счастливые семьи похожи друг на друга, каждая несчастливая семья несчастлива по-своему. Всё смешалось "
          "в доме Облонских. Жена узнала, что муж был в связи с бывшею в их доме француженкой-гувернанткой. " * 2,
    "ar": "جميع الناس يولدون أحرارا ومتساوين في الكرامة والحقوق، وقد وهبوا عقلا وضميرا وعليهم أن يعامل بعضهم بعضا "
          "بروح الإخاء. لكل إنسان حق التمتع بجميع الحقوق والحريات الواردة في هذا الإعلان. " * 2,
    "ar_vowelled": "بِسْمِ اللَّهِ الرَّحْمَٰنِ الرَّحِيمِ الْحَمْدُ لِلَّهِ رَبِّ الْعَالَمِينَ الرَّحْمَٰنِ الرَّحِيمِ "
                   "مَالِكِ يَوْمِ الدِّينِ إِيَّاكَ نَعْبُدُ وَإِيَّاكَ نَسْتَعِينُ اهْدِنَا الصِّرَاطَ الْمُسْتَقِيمَ",
    "el": "Όλοι οι άνθρωποι γεννιούνται ελεύθεροι και ίσοι στην αξιοπρέπεια και τα δικαιώματα. Είναι προικισμένοι με "
          "λογική και συνείδηση, και οφείλουν να συμπεριφέρονται μεταξύ τους με πνεύμα αδελφοσύνης. " * 2,
    "he": "כל בני האדם נולדו בני חורין ושווים בערכם ובזכויותיהם. כולם חוננו בתבונה ובמצפון, ועליהם לנהוג איש "
          "ברעהו ברוח של אחווה. כל אדם זכאי לכל הזכויות והחירויות. " * 2,
    "hi": "सभी मनुष्यों को गौरव और अधिकारों के मामले में जन्मजात स्वतन्त्रता और समानता प्राप्त है। उन्हें बुद्धि और "
          "अन्तरात्मा की देन प्राप्त है और परस्पर उन्हें भाईचारे के भाव से बर्ताव करना चाहिए। " * 2,
    "vi": "Tất cả mọi người sinh ra đều được tự do và bình đẳng về nhân phẩm và quyền. Mọi người đều có lý trí và "
          "lương tâm và cần phải đối xử với nhau trong tình anh em. Thế giới của chúng ta rất rộng lớn. " * 2,
    "ko": "모든 인간은 태어날 때부터 자유로우며 그 존엄과 권리에 있어 평등하다. 인간은 천부적으로 이성과 양심을 부여받았으며 "
          "서로 형제애의 정신으로 행동하여야 한다. 韓國語の漢字語も少し混ざる。" * 2,
    "zh": "人人生而自由，在尊严和权利上一律平等。他们赋有理性和良心，并应以兄弟关系的精神相对待。人人有资格享有本宣言所载的"
          "一切权利和自由。" * 2,
    "fr": "Tous les êtres humains naissent libres et égaux en dignité et en droits. Ils sont doués de raison et de "
          "conscience et doivent agir les uns envers les autres dans un esprit de fraternité. Où êtes-vous allé ? " * 2,
    "de": "Alle Menschen sind frei und gleich an Würde und Rechten geboren. Sie sind mit Vernunft und Gewissen begabt "
          "und sollen einander im Geist der Brüderlichkeit begegnen. Größe, Maß, Straße und Übung. " * 2,
    "es": "Todos los seres humanos nacen libres e iguales en dignidad y derechos y, dotados como están de razón y "
          "conciencia, deben comportarse fraternalmente los unos con los otros. Año, niño, señor. " * 2,
}


def soup_text(seed=1, words=60):
    """Xpdf が CID フォントを読み違えたときのような、ギリシャ・キリル・アラビア・ヘブライ・デーヴァナーガリーの混在。"""
    rnd = random.Random(seed)
    pools = ["αβγδεζηθ", "абвгдежз", "ابتثجحخد", "אבגדהוז", "कखगघचछजझ"]
    return " ".join("".join(rnd.choice(rnd.choice(pools)) for _ in range(6)) for _ in range(words))


def combining_soup():
    return " ".join("\u0301\u0302\u0303x" for _ in range(60))


def sjis_mojibake():
    original = "日本語のテキストです。これは文字化けの検査用の文章になります。" * 5
    return original.encode("utf-8").decode("cp932", errors="replace")


class GarbledDetectionTests(unittest.TestCase):
    def test_legitimate_texts_in_many_scripts_are_not_garbled(self):
        for name, text in LEGIT.items():
            self.assertFalse(fetch.is_garbled_pdf_text(text), name)

    def test_decomposed_vietnamese_and_french_are_not_garbled(self):
        import unicodedata
        for name in ("vi", "fr", "de"):
            self.assertFalse(fetch.is_garbled_pdf_text(unicodedata.normalize("NFD", LEGIT[name])), name)

    def test_garbled_texts_are_detected(self):
        cases = {
            "cid soup": soup_text(),
            "greek+arabic": " ".join("αβγ" + "ابت" + "αβ" for _ in range(30)),
            "combining orphans": combining_soup(),
            "combining stacked": " ".join("a\u0301\u0302\u0303b" for _ in range(40)),
            "replacement characters": "text \ufffd\ufffd " * 40,
            "private use": "\ue000\ue001 abc " * 40,
            "control characters": "ab\x01\x02 cd " * 40,
            "shift-jis mojibake": sjis_mojibake(),
            "shift-jis mojibake, dropped": ("日本語のテキストです。これは文字化けの検査用の文章になります。" * 5)
            .encode("utf-8").decode("cp932", errors="ignore"),
            "three scripts": ("αβγδε " * 20 + "абвгд " * 20 + "ابتثج " * 20),
        }
        for name, text in cases.items():
            self.assertTrue(fetch.is_garbled_pdf_text(text), name)

    def test_short_text_is_not_judged(self):
        self.assertFalse(fetch.is_garbled_pdf_text("\ufffd" * 50))
        self.assertFalse(fetch.is_garbled_pdf_text(""))

    def test_large_text_is_sampled_not_scanned_whole(self):
        big = "Ordinary English prose. " * 40_000  # 約 1MB
        self.assertFalse(fetch.is_garbled_pdf_text(big))
        self.assertTrue(fetch.is_garbled_pdf_text(soup_text(words=20_000)))

    def test_content_problem_reports_garbled_for_pdfs_only(self):
        text = soup_text(words=800)
        kind, reason = fetch.content_problem(text, is_pdf=True)
        self.assertEqual(kind, "garbled")
        self.assertIn("文字化け", reason)
        self.assertIn("poppler", reason)
        self.assertIn("pdfminer.six", reason)
        self.assertEqual(fetch.content_problem(text, is_pdf=True, short_ok=True), (None, None))
        self.assertEqual(fetch.content_problem(text, is_pdf=False), (None, None))
        self.assertEqual(fetch.content_problem("短い", is_pdf=True)[0], "short")
        self.assertEqual(fetch.content_problem(LEGIT["en"] * 12, is_pdf=True), (None, None))


class FakePdfTools:
    """pdftotext・pdfminer.six・pdf2txt を、決めた本文を出す偽物に差し替える。呼ばれた順は calls に残す。"""

    def __init__(self, test, *, pdftotext_banner, primary_text, alt_text=None, has_pdfminer=True):
        self.calls = []
        self.primary_text = primary_text
        self.alt_text = alt_text
        self.banner = pdftotext_banner
        fetch.is_poppler_pdftotext.cache_clear()
        test.addCleanup(fetch.is_poppler_pdftotext.cache_clear)
        fetch.is_garbled_pdf_text.cache_clear()
        stack = contextlib.ExitStack()
        test.addCleanup(stack.close)
        stack.enter_context(patch.object(fetch, "missing", lambda *c: [x for x in c if x in ("pdf2txt.py", "tesseract", "pdftoppm")]))
        stack.enter_context(patch.object(fetch, "has_pdfminer", return_value=has_pdfminer))
        stack.enter_context(patch.object(fetch, "run_tool", side_effect=self.run))

    def run(self, cmd, capture_output=False, **kwargs):
        if cmd[:2] == ["pdftotext", "-v"]:
            self.calls.append(("probe", kwargs.get("cwd")))
            return subprocess.CompletedProcess(cmd, 0, "", self.banner)
        out = Path(cmd[-1])
        if cmd[0] == "pdftotext":
            self.calls.append(("pdftotext", None))
            text = self.primary_text
        else:
            self.calls.append(("pdfminer", None))
            text = self.alt_text
        if text is None:
            return subprocess.CompletedProcess(cmd, 1)
        out.write_text(text, encoding="utf-8", newline="\n")
        return subprocess.CompletedProcess(cmd, 0)

    @property
    def kinds(self):
        return [kind for kind, _ in self.calls]


XPDF = "pdftotext version 4.04 [www.xpdfreader.com]\nCopyright 1996-2022 Glyph & Cog, LLC"
POPPLER = "pdftotext version 24.02.0\nCopyright 2005-2024 The Poppler Developers - http://poppler.freedesktop.org"
LONG_EN = LEGIT["en"] * 12


class PdfExtractorSelectionTests(unittest.TestCase):
    def setUp(self):
        fetch.is_poppler_pdftotext.cache_clear()
        self.addCleanup(fetch.is_poppler_pdftotext.cache_clear)

    def probe(self, banner, *, stdout="", returncode=0):
        seen = {}

        def run(cmd, capture_output=False, **kwargs):
            seen.update(cmd=cmd, cwd=kwargs.get("cwd"), capture_output=capture_output, kwargs=kwargs)
            return subprocess.CompletedProcess(cmd, returncode, stdout, banner)

        fetch.is_poppler_pdftotext.cache_clear()
        with patch.object(fetch, "run_tool", side_effect=run):
            return fetch.is_poppler_pdftotext(), seen

    def test_version_banner_decides(self):
        self.assertEqual(self.probe(XPDF)[0], False)
        self.assertEqual(self.probe(POPPLER)[0], True)
        self.assertEqual(self.probe("", stdout="pdftotext version 0.86.1 - Poppler")[0], True)
        self.assertEqual(self.probe("", stdout="")[0], True)  # 判断できないときは、これまでどおり使う

    def test_probe_runs_in_a_throwaway_directory_outside_the_scripts_folder(self):
        _, seen = self.probe(POPPLER)
        self.assertEqual(seen["cmd"], ["pdftotext", "-v"])
        self.assertTrue(seen["capture_output"])
        self.assertEqual(seen["kwargs"]["encoding"], "utf-8")
        self.assertEqual(seen["kwargs"]["errors"], "replace")
        cwd = Path(seen["cwd"])
        self.assertNotEqual(cwd.resolve(), SCRIPTS.resolve())
        self.assertFalse(cwd.exists())  # 一時フォルダは片付いている

    def test_naive_fake_that_ignores_cwd_does_not_pollute_the_working_directory(self):
        def naive(cmd, **kwargs):
            Path(cmd[-1]).write_text("junk", encoding="utf-8")  # 引数の最後の名前でファイルを作る偽物
            return subprocess.CompletedProcess(cmd, 0, "", XPDF)

        before = os.getcwd()
        fetch.is_poppler_pdftotext.cache_clear()
        with patch.object(fetch, "run_tool", side_effect=naive):
            self.assertFalse(fetch.is_poppler_pdftotext())
        self.assertEqual(os.getcwd(), before)
        self.assertFalse((Path(before) / "-v").exists())

    def test_result_is_cached(self):
        fetch.is_poppler_pdftotext.cache_clear()
        with patch.object(fetch, "run_tool", return_value=subprocess.CompletedProcess([], 0, "", XPDF)) as run:
            self.assertFalse(fetch.is_poppler_pdftotext())
            self.assertFalse(fetch.is_poppler_pdftotext())
        self.assertEqual(run.call_count, 1)

    def command(self, *, poppler, pdftotext=True, pdfminer=False, pdf2txt=False):
        pdf, out = Path("/x/a.pdf"), Path("/x/a.txt")
        with patch.object(fetch, "missing", lambda *c: [x for x in c if not (x == "pdftotext" and pdftotext)]), \
                patch.object(fetch, "is_poppler_pdftotext", return_value=poppler), \
                patch.object(fetch, "has_pdfminer", return_value=pdfminer), \
                patch.object(fetch, "has_pdf2txt", return_value=pdf2txt):
            return fetch.pdf_text_command(pdf, out)

    def test_poppler_pdftotext_is_preferred(self):
        self.assertEqual(self.command(poppler=True, pdfminer=True)[0], "pdftotext")
        self.assertEqual(self.command(poppler=True)[0], "pdftotext")

    def test_xpdf_yields_to_pdfminer_or_pdf2txt(self):
        got = self.command(poppler=False, pdfminer=True)
        self.assertEqual(got[:2], [sys.executable, "-c"])
        self.assertEqual(self.command(poppler=False, pdf2txt=True)[0], "pdf2txt.py")

    def test_xpdf_alone_is_used_as_before(self):
        self.assertEqual(self.command(poppler=False)[0], "pdftotext")

    def test_without_pdftotext_the_old_order_holds(self):
        self.assertEqual(self.command(poppler=True, pdftotext=False, pdfminer=True)[:2], [sys.executable, "-c"])
        self.assertEqual(self.command(poppler=True, pdftotext=False, pdf2txt=True)[0], "pdf2txt.py")
        self.assertIsNone(self.command(poppler=True, pdftotext=False))


class PdfFallbackTests(unittest.TestCase):
    def convert(self, tools_kwargs):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        pdf = Path(tmp.name) / "paper.pdf"
        pdf.write_bytes(b"%PDF-1.4 fake")
        tools = FakePdfTools(self, **tools_kwargs)
        text = fetch.pdf_to_text(pdf)
        return text, tools, pdf

    def test_xpdf_goes_straight_to_pdfminer(self):
        text, tools, pdf = self.convert(dict(pdftotext_banner=XPDF, primary_text="xpdf output", alt_text=LONG_EN))
        self.assertEqual(text, LONG_EN)
        self.assertEqual(tools.kinds, ["probe", "pdfminer"])
        self.assertEqual(pdf.with_suffix(".txt").read_text(encoding="utf-8"), LONG_EN)

    def test_short_primary_output_triggers_the_alternate_before_ocr_or_failure(self):
        text, tools, pdf = self.convert(dict(pdftotext_banner=POPPLER, primary_text="tiny", alt_text=LONG_EN))
        self.assertEqual(text, LONG_EN)
        self.assertEqual(tools.kinds, ["probe", "pdftotext", "pdfminer"])
        self.assertEqual(pdf.with_suffix(".txt").read_text(encoding="utf-8"), LONG_EN)

    def test_garbled_primary_output_triggers_the_alternate(self):
        long_soup = soup_text(words=800)
        text, tools, _ = self.convert(dict(pdftotext_banner=POPPLER, primary_text=long_soup, alt_text=LONG_EN))
        self.assertEqual(text, LONG_EN)
        self.assertEqual(tools.kinds, ["probe", "pdftotext", "pdfminer"])

    def test_good_primary_output_is_left_alone(self):
        text, tools, _ = self.convert(dict(pdftotext_banner=POPPLER, primary_text=LONG_EN, alt_text="other"))
        self.assertEqual(text, LONG_EN)
        self.assertEqual(tools.kinds, ["probe", "pdftotext"])

    def test_garbled_alternate_is_never_adopted(self):
        long_soup = soup_text(words=800)
        text, tools, pdf = self.convert(dict(pdftotext_banner=POPPLER, primary_text="tiny",
                                             alt_text=soup_text(seed=2, words=800)))
        self.assertEqual(text, "tiny")
        self.assertEqual(pdf.with_suffix(".txt").read_text(encoding="utf-8"), "tiny")
        self.assertEqual(tools.kinds, ["probe", "pdftotext", "pdfminer"])
        self.assertNotEqual(long_soup, text)

    def test_shorter_alternate_does_not_replace_an_acceptable_primary(self):
        text, _, _ = self.convert(dict(pdftotext_banner=POPPLER, primary_text="a" * 500 + " words " * 50,
                                       alt_text="short"))
        self.assertTrue(text.startswith("aaaa"))

    def test_no_alternate_available_returns_the_primary(self):
        text, tools, _ = self.convert(dict(pdftotext_banner=POPPLER, primary_text="tiny", has_pdfminer=False))
        self.assertEqual(text, "tiny")
        self.assertEqual(tools.kinds, ["probe", "pdftotext"])

    def test_pdfminer_primary_falls_back_to_poppler(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        pdf = Path(tmp.name) / "paper.pdf"
        pdf.write_bytes(b"%PDF-1.4 fake")
        tools = FakePdfTools(self, pdftotext_banner=POPPLER, primary_text=LONG_EN, alt_text="tiny")
        with patch.object(fetch, "pdf_text_command",
                          lambda p, o: fetch._pdfminer_command(p, o)):
            text = fetch.pdf_to_text(pdf)
        self.assertEqual(text, LONG_EN)  # 主の pdfminer は "tiny"、別の pdftotext が本文を読んだ
        self.assertEqual(tools.kinds, ["pdfminer", "probe", "pdftotext"])


def page_text(page_no, lines=45):
    return "".join(f"Page {page_no} line {n}: the quick brown fox jumps over the lazy dog again.\n" for n in range(1, lines + 1))


PAGED = "".join(page_text(n) + "\f" for n in (1, 2, 3))


class PageIndexTests(unittest.TestCase):
    def test_index_lines_count_newlines_only(self):
        index = fetch.build_pdf_page_index("a\nb\n\fc\n\f", "x.txt")
        self.assertEqual(index, {"version": 1, "source": "x.txt", "pages": [
            {"page": 1, "start_line": 1, "end_line": 2}, {"page": 2, "start_line": 3, "end_line": 3}]})
        self.assertIsNone(fetch.build_pdf_page_index("a\nb\n", "x.txt"))
        self.assertIsNone(fetch.build_pdf_page_index("", "x.txt"))

    def test_blank_pages_and_missing_trailing_form_feed(self):
        index = fetch.build_pdf_page_index("a\nb\n\f\fc", "x.txt")
        self.assertEqual([(p["page"], p["start_line"], p["end_line"]) for p in index["pages"]],
                         [(1, 1, 2), (2, 3, 3), (3, 3, 3)])

    def test_every_index_line_is_inside_the_verifier_lines(self):
        lines = PAGED.split("\n")
        index = fetch.build_pdf_page_index(PAGED, "p.txt")
        self.assertEqual(len(index["pages"]), 3)
        previous_end = 0
        for page in index["pages"]:
            self.assertGreater(page["start_line"], previous_end - 1)
            self.assertLessEqual(page["end_line"], len(lines))
            previous_end = page["end_line"]
            self.assertIn(f"Page {page['page']} line 1:", lines[page["start_line"] - 1])
            self.assertIn(f"Page {page['page']} line 45:", lines[page["end_line"] - 1])

    def test_text_is_not_modified(self):
        original = PAGED
        fetch.build_pdf_page_index(PAGED, "p.txt")
        self.assertEqual(PAGED, original)


class FetchRunBase(unittest.TestCase):
    """fetch.py の main を、通信と外部コマンドを差し替えて動かす。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.sources = Path(tmp.name) / "sources"
        self.sources.mkdir()
        self.stdout = io.StringIO()
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(contextlib.redirect_stdout(self.stdout))
        self.stack.enter_context(patch.dict(os.environ, CLEAN_ENV))
        self.stack.enter_context(patch.object(fetch, "HAS_AX", False))
        self.stack.enter_context(patch.object(fetch, "resolve", lambda host: [PUBLIC_IP]))
        fetch.is_garbled_pdf_text.cache_clear()

    def run_fetch(self, url, *extra, name="paper"):
        with patch.object(sys, "argv", ["fetch.py", str(self.sources), name, url, *extra]):
            return fetch.main()

    def log(self):
        path = self.sources.parent / "fetch-log.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def files(self):
        return sorted(p.name for p in self.sources.iterdir() if p.is_file())


class PdfStatesTests(FetchRunBase):
    def serve_pdf(self, *, primary, alt=None, banner=POPPLER):
        FakePdfTools(self, pdftotext_banner=banner, primary_text=primary, alt_text=alt)
        patcher = patch.object(fetch, "download", return_value=(b"%PDF-1.4 body", "application/pdf"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_three_states_and_page_sidecar(self):
        self.serve_pdf(primary=PAGED)
        self.assertEqual(self.run_fetch("https://example.test/p.pdf"), 0, self.stdout.getvalue())
        self.assertEqual(self.files(), ["paper.pages.json", "paper.pdf", "paper.txt"])
        txt = self.sources / "paper.txt"
        self.assertEqual(txt.read_bytes(), PAGED.encode("utf-8"))  # 本文は一切変えない
        index = json.loads((self.sources / "paper.pages.json").read_text(encoding="utf-8"))
        self.assertEqual(index["source"], "paper.txt")
        self.assertEqual(len(index["pages"]), 3)
        lines = txt.read_text(encoding="utf-8").split("\n")
        for page in index["pages"]:
            self.assertIn(f"Page {page['page']} line 1:", lines[page["start_line"] - 1])
            self.assertIn(f"Page {page['page']} line 45:", lines[page["end_line"] - 1])
        entry = self.log()[-1]
        self.assertEqual((entry["status"], entry["pdf_state"]), ("OK", "page_index_available"))
        # 索引の行をそのまま引用の行に使える
        quote = {"file": "paper.txt", "line": index["pages"][1]["start_line"], "text": "Page 2 line 1: the quick brown fox"}
        self.assertTrue(_core.verify_quote_file(self.sources, quote).ok)

    def test_text_without_page_breaks_has_no_sidecar(self):
        self.serve_pdf(primary=LONG_EN)
        self.assertEqual(self.run_fetch("https://example.test/p.pdf"), 0)
        self.assertEqual(self.files(), ["paper.pdf", "paper.txt"])
        self.assertEqual(self.log()[-1]["pdf_state"], "text_available")

    def test_stale_sidecar_is_removed_when_a_refetch_has_no_index(self):
        (self.sources / "paper.pages.json").write_text('{"stale": true}', encoding="utf-8")
        self.serve_pdf(primary=LONG_EN)
        self.assertEqual(self.run_fetch("https://example.test/p.pdf"), 0)
        self.assertEqual(self.files(), ["paper.pdf", "paper.txt"])

    def test_refetch_replaces_the_sidecar_with_the_new_one(self):
        (self.sources / "paper.pages.json").write_text('{"stale": true}', encoding="utf-8")
        self.serve_pdf(primary=PAGED)
        self.assertEqual(self.run_fetch("https://example.test/p.pdf"), 0)
        self.assertEqual(json.loads((self.sources / "paper.pages.json").read_text(encoding="utf-8"))["version"], 1)
        self.assertEqual(self.files(), ["paper.pages.json", "paper.pdf", "paper.txt"])

    def test_failure_leaves_no_sidecar_and_keeps_the_old_source(self):
        (self.sources / "paper.txt").write_text("OLD VERIFIED", encoding="utf-8")
        (self.sources / "paper.pdf").write_bytes(b"%PDF-old")
        (self.sources / "paper.pages.json").write_text('{"old": 1}', encoding="utf-8")
        self.serve_pdf(primary=soup_text(words=800) + "\f" + soup_text(seed=3, words=800))
        self.assertEqual(self.run_fetch("https://example.test/p.pdf"), 1)
        self.assertIn("文字化け", self.stdout.getvalue())
        self.assertEqual((self.sources / "paper.txt").read_text(encoding="utf-8"), "OLD VERIFIED")
        self.assertEqual((self.sources / "paper.pages.json").read_text(encoding="utf-8"), '{"old": 1}')
        self.assertEqual(self.files(), ["paper.pages.json", "paper.pdf", "paper.txt"])
        entry = self.log()[-1]
        self.assertEqual((entry["status"], entry["fail_kind"], entry["pdf_state"]), ("FAIL", "garbled", "binary_saved"))
        self.assertNotIn("handoff", entry)

    def test_xpdf_garbled_pdf_is_rescued_by_pdfminer_end_to_end(self):
        self.serve_pdf(primary="", alt=LONG_EN, banner=XPDF)
        self.assertEqual(self.run_fetch("https://example.test/p.pdf"), 0, self.stdout.getvalue())
        self.assertEqual((self.sources / "paper.txt").read_text(encoding="utf-8"), LONG_EN)

    def test_save_verified_moves_extras_together_and_rolls_back(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        work, dest = Path(tmp.name) / "work", Path(tmp.name) / "dest"
        work.mkdir()
        dest.mkdir()
        for name, body in (("n.pdf", "NEW-PDF"), ("n.txt", "NEW-TXT"), ("n.pages.json", "NEW-IDX")):
            (work / name).write_text(body, encoding="utf-8")
            (dest / name).write_text("OLD-" + name, encoding="utf-8")
        real_replace = Path.replace
        calls = []

        def flaky(self_, target):
            calls.append(self_.name)
            if self_.parent == work and self_.name == "n.pages.json":
                raise OSError("disk full")
            return real_replace(self_, target)

        with patch.object(Path, "replace", flaky), self.assertRaises(OSError):
            fetch.save_verified(work / "n.pdf", work / "n.txt", dest, extras=(work / "n.pages.json",))
        for name in ("n.pdf", "n.txt", "n.pages.json"):
            self.assertEqual((dest / name).read_text(encoding="utf-8"), "OLD-" + name)
        self.assertEqual(sorted(p.name for p in dest.iterdir()), ["n.pages.json", "n.pdf", "n.txt"])
        # 失敗のあとは作業側の写しも片付く（移した分を戻すため）。新しく作り直して、成功する流れも見る
        for name, body in (("n.pdf", "NEW-PDF"), ("n.txt", "NEW-TXT"), ("n.pages.json", "NEW-IDX")):
            (work / name).write_text(body, encoding="utf-8")
        fetch.save_verified(work / "n.pdf", work / "n.txt", dest, extras=(work / "n.pages.json",))
        for name, body in (("n.pdf", "NEW-PDF"), ("n.txt", "NEW-TXT"), ("n.pages.json", "NEW-IDX")):
            self.assertEqual((dest / name).read_text(encoding="utf-8"), body)

    @unittest.skipUnless(shutil.which("pdftotext"), "pdftotext が無い")
    def test_real_poppler_pdf_gets_a_matching_page_index(self):
        fetch.is_poppler_pdftotext.cache_clear()
        self.addCleanup(fetch.is_poppler_pdftotext.cache_clear)
        if not fetch.is_poppler_pdftotext():
            self.skipTest("Poppler の pdftotext ではない")
        pdf = make_text_pdf([page_text(n, lines=48) for n in (1, 2, 3)])
        with patch.object(fetch, "download", return_value=(pdf, "application/pdf")):
            self.assertEqual(self.run_fetch("https://example.test/real.pdf"), 0, self.stdout.getvalue())
        index = json.loads((self.sources / "paper.pages.json").read_text(encoding="utf-8"))
        self.assertEqual([p["page"] for p in index["pages"]], [1, 2, 3])
        lines = (self.sources / "paper.txt").read_text(encoding="utf-8").split("\n")
        for page in index["pages"]:
            self.assertIn(f"Page {page['page']} line 1:", " ".join(lines[page["start_line"] - 1:page["start_line"] + 1]))
        self.assertEqual(self.log()[-1]["pdf_state"], "page_index_available")


def make_text_pdf(pages):
    """pdftotext が読める最小の PDF（Helvetica の文字だけ）を標準ライブラリで作る。"""
    objects = []

    def add(body):
        objects.append(body)
        return len(objects)

    font = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    page_ids = []
    pages_id = len(objects) + 1 + 2 * len(pages)
    for text in pages:
        stream = ["BT", "/F1 8 Tf", "10 780 Td", "9 TL"]
        for line in text.splitlines():
            stream.append("(" + line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") + ") Tj T*")
        stream.append("ET")
        data = "\n".join(stream).encode("latin-1")
        content = add(b"<< /Length " + str(len(data)).encode() + b" >>\nstream\n" + data + b"\nendstream")
        page_ids.append(add(f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 612 792] /Contents {content} 0 R "
                            f"/Resources << /Font << /F1 {font} 0 R >> >> >>".encode()))
    kids = " ".join(f"{i} 0 R" for i in page_ids)
    assert add(f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode()) == pages_id
    catalog = add(f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode())
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root {catalog} 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


# ---------------------------------------------------------------------------
# 画像ロック（Issue #29）

def html_page(body, title="ページ"):
    return f"<!doctype html><html><head><meta charset=utf-8><title>{title}</title></head><body>{body}</body></html>"


class ImageInspectionTests(unittest.TestCase):
    def test_counts_content_images_and_skips_tracking_pixels_and_icons(self):
        html = html_page(
            '<img src="/a.png" width="800" height="600"><img src="b.jpg">'
            '<img src="//t.example/p.gif" width="1" height="1"><img src="/i.png" width="16" height="16">'
            '<img src="/h.png" height="2"><img src="/pct.png" width="50%">')
        got = fetch.inspect_html_images(html, "https://example.test/dir/page")
        self.assertEqual(got["counts"]["img"], 3)
        self.assertEqual(got["content_image_count"], 3)
        self.assertEqual(got["image_urls"], ["https://example.test/a.png", "https://example.test/dir/b.jpg",
                                             "https://example.test/pct.png"])

    def test_picture_canvas_and_image_objects(self):
        html = html_page('<picture><source srcset="/p.webp 1x, /p2.webp 2x"></picture>'
                         '<picture><source srcset="/q.webp"><img src="/q.png"></picture>'
                         '<canvas id=c></canvas><object type="image/svg+xml" data="/o.svg"></object>'
                         '<object type="application/pdf" data="/o.pdf"></object>')
        got = fetch.inspect_html_images(html, "https://example.test/")
        self.assertEqual(got["counts"], {"img": 1, "picture": 1, "canvas": 1, "object": 1})
        self.assertEqual(got["content_image_count"], 4)
        self.assertIn("https://example.test/p.webp", got["image_urls"])
        self.assertNotIn("https://example.test/o.pdf", got["image_urls"])

    def test_image_urls_are_safe_and_capped(self):
        imgs = "".join(f'<img src="/img{i}.png">' for i in range(25))
        imgs += ('<img src="javascript:alert(1)"><img src="data:image/png;base64,AAAA"><img src="file:///etc/passwd">'
                 '<img src="/x\u202ey.png"><img src="/a b.png"><img src="/q&quot;.png"><img src="/0.png">')
        got = fetch.inspect_html_images(html_page(imgs), "https://example.test/")
        self.assertEqual(len(got["image_urls"]), 10)
        self.assertTrue(all(u.startswith("https://example.test/") for u in got["image_urls"]))
        self.assertEqual(got["content_image_count"], 32)
        self.assertEqual(len(set(got["image_urls"])), 10)
        junk = fetch.inspect_html_images(html_page('<img src="javascript:alert(1)"><img src="data:image/png;base64,AAAA">'),
                                         "https://example.test/")
        self.assertEqual((junk["content_image_count"], junk["image_urls"]), (2, []))
        long = fetch.inspect_html_images(html_page('<img src="/' + "a" * 3000 + '.png">'), "https://example.test/")
        self.assertEqual(long["image_urls"], [])

    def test_broken_html_does_not_raise(self):
        got = fetch.inspect_html_images("<img src=/a.png <<<>><picture><canvas", "https://example.test/")
        self.assertIsInstance(got["content_image_count"], int)
        self.assertEqual(fetch.inspect_html_images("", "https://example.test/")["content_image_count"], 0)


class ImageLockedFetchTests(FetchRunBase):
    def serve(self, body):
        patcher = patch.object(fetch, "download", return_value=(body.encode("utf-8"), "text/html; charset=utf-8"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_content_problem_prefers_image_locked_over_short(self):
        images = {"content_image_count": 2, "image_urls": []}
        kind, reason = fetch.content_problem("短い本文", is_pdf=False, html_images=images)
        self.assertEqual(kind, "image_locked")
        self.assertEqual(reason, "画像ロック（本文4文字・画像2件・要ビジョン確認）")
        self.assertEqual(fetch.content_problem("短い本文", is_pdf=False, html_images={"content_image_count": 0})[0], "short")
        self.assertEqual(fetch.content_problem("短い本文", is_pdf=False)[0], "short")
        self.assertEqual(fetch.content_problem("短い本文", is_pdf=True, html_images=images)[0], "short")
        self.assertEqual(fetch.content_problem("短い本文", is_pdf=False, short_ok=True, html_images=images), (None, None))
        self.assertEqual(fetch.content_problem("ー" * 1500, is_pdf=False, html_images=images), (None, None))
        wall = fetch.content_problem("Page not found", is_pdf=False, html_images=images)
        self.assertEqual(wall[0], "wall")  # 壁は画像ロックより先

    def test_image_only_page_is_image_locked_with_handoff_in_the_log(self):
        self.serve(html_page('<p>本文は画像です</p><img src="/slides/1.png" width="1200"><img src="/slides/2.png">'))
        self.assertEqual(self.run_fetch("https://example.test/poster"), 1)
        line = self.stdout.getvalue()
        self.assertTrue(line.startswith("FAIL\tpaper\t画像ロック（本文"), line)
        self.assertIn("画像2件", line)
        self.assertEqual(self.files(), [])
        entry = self.log()[-1]
        self.assertEqual(entry["fail_kind"], "image_locked")
        self.assertEqual(entry["handoff"], "vision_required")
        self.assertEqual(entry["image_urls"], ["https://example.test/slides/1.png", "https://example.test/slides/2.png"])
        self.assertEqual(entry["status"], "FAIL")

    def test_text_only_thin_page_stays_short(self):
        self.serve(html_page("<p>これは短いページです。</p>"))
        self.assertEqual(self.run_fetch("https://example.test/thin"), 1)
        self.assertIn("本文が短すぎる", self.stdout.getvalue())
        entry = self.log()[-1]
        for key in ("fail_kind", "handoff", "image_urls"):
            self.assertNotIn(key, entry)

    def test_tracking_pixel_only_page_stays_short(self):
        self.serve(html_page('<p>短い</p><img src="https://t.example/p.gif" width="1" height="1">'))
        self.assertEqual(self.run_fetch("https://example.test/pixel"), 1)
        self.assertIn("本文が短すぎる", self.stdout.getvalue())
        self.assertNotIn("fail_kind", self.log()[-1])

    def test_long_text_page_with_images_is_saved(self):
        paragraphs = "".join(f"<p>{GOOD_JA}{n}</p>" for n in range(12))
        self.serve(html_page(paragraphs + '<img src="/photo.png" width="800">'))
        self.assertEqual(self.run_fetch("https://example.test/article"), 0, self.stdout.getvalue())
        self.assertEqual(self.files(), ["paper.md"])
        self.assertNotIn("fail_kind", self.log()[-1])

    def test_successful_log_line_keeps_its_old_shape(self):
        paragraphs = "".join(f"<p>{GOOD_JA}{n}</p>" for n in range(12))
        self.serve(html_page(paragraphs))
        self.assertEqual(self.run_fetch("https://example.test/article"), 0)
        self.assertEqual(sorted(self.log()[-1]), ["at", "file", "name", "sha256", "status", "url"])


# ---------------------------------------------------------------------------
# Wayback（--wayback）

SNAPSHOT_TS = "20200102030405"
ARTICLE = html_page("".join(f"<p>{GOOD_JA}{n}</p>" for n in range(12)), title="保存版")


def not_found(url, code=404):
    return urllib.error.HTTPError(url, code, "gone", {}, io.BytesIO(b""))


class WaybackTests(FetchRunBase):
    ORIGINAL = "https://example.test/old/page?id=3"

    def serve(self, *, status=404, available=True, timestamp=SNAPSHOT_TS, snapshot=None, api_error=None,
              final_url=None):
        self.requests = []
        api = "https://archive.org/wayback/available?url=" + __import__("urllib.parse").parse.quote(self.ORIGINAL, safe="")
        snap = f"https://web.archive.org/web/{timestamp}id_/{self.ORIGINAL}"
        answer = {"archived_snapshots": ({"closest": {"available": True, "status": "200", "timestamp": timestamp,
                                                      "url": f"http://web.archive.org/web/{timestamp}/{self.ORIGINAL}"}}
                                         if available else {})}
        body = ARTICLE.encode("utf-8") if snapshot is None else snapshot

        def download(url, user_agent=fetch.BROWSER_UA, **kwargs):
            self.requests.append((url, kwargs))
            if url == self.ORIGINAL:
                raise not_found(url, status)
            if url == api:
                if api_error:
                    raise api_error
                return json.dumps(answer).encode(), "application/json"
            if url == snap:
                # 通信の層は、転送をたどった末の URL を final_url_out へ足す
                if kwargs.get("final_url_out") is not None:
                    kwargs["final_url_out"].append(final_url or snap)
                return body, "text/html; charset=utf-8"
            raise AssertionError(f"想定外の取得: {url}")

        patcher = patch.object(fetch, "download", download)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.api, self.snap = api, snap

    def archived(self):
        return [url for url, _ in self.requests if "archive.org" in url]

    def test_off_by_default(self):
        self.serve()
        self.assertEqual(self.run_fetch(self.ORIGINAL), 1)
        self.assertEqual(self.archived(), [])
        self.assertIn("HTTPError", self.stdout.getvalue())

    def test_404_and_410_use_the_raw_snapshot(self):
        for status in (404, 410):
            with self.subTest(status=status):
                self.stdout.truncate(0)
                self.stdout.seek(0)
                self.serve(status=status)
                self.assertEqual(self.run_fetch(self.ORIGINAL, "--wayback", name=f"p{status}"), 0, self.stdout.getvalue())
                self.assertEqual(self.archived(), [self.api, self.snap])
                self.assertIn("id_/", self.snap)
                entry = self.log()[-1]
                self.assertEqual(entry["via"], "wayback")
                self.assertEqual(entry["resolved_url"], self.snap)
                self.assertEqual(entry["wayback_timestamp"], SNAPSHOT_TS)
                self.assertEqual(entry["url"], self.ORIGINAL)
                self.assertEqual(entry["origin"], self.ORIGINAL)
                self.assertEqual(entry["status"], "OK")
                self.assertTrue((self.sources / f"p{status}.md").exists())

    def test_origin_defaults_to_the_checked_ascii_form_of_the_original_url(self):
        self.ORIGINAL = "https://例え.test/old/page?id=3"  # 国際化ドメイン名。記録の origin は検査したあとの ASCII の形
        self.serve()
        self.assertEqual(self.run_fetch(self.ORIGINAL, "--wayback"), 0, self.stdout.getvalue())
        self.assertEqual(self.log()[-1]["origin"], "https://xn--r8jz45g.test/old/page?id=3")

    def test_explicit_origin_is_kept(self):
        self.serve()
        self.assertEqual(self.run_fetch(self.ORIGINAL, "--wayback", "--origin", "https://primary.example/x"), 0)
        self.assertEqual(self.log()[-1]["origin"], "https://primary.example/x")

    def test_each_archive_request_is_a_single_attempt_sharing_one_ten_second_deadline(self):
        self.serve()
        self.run_fetch(self.ORIGINAL, "--wayback")
        archived = [kwargs for url, kwargs in self.requests if "archive.org" in url]
        self.assertEqual(len(archived), 2)
        for kwargs in archived:
            self.assertEqual(kwargs["retries"], 0)
        # 問い合わせと本体は 1 つの期限を分け合う。2 回目の残りは 1 回目以下で、合計は 10 秒を超えない
        first, second = (kwargs["deadline_seconds"] for kwargs in archived)
        self.assertTrue(0 < second <= first <= fetch.WAYBACK_TIMEOUT_SECONDS, (first, second))
        self.assertEqual(fetch.WAYBACK_TIMEOUT_SECONDS, 10)

    def test_a_deadline_used_up_by_the_lookup_skips_the_snapshot(self):
        self.serve()
        ticks = iter([0.0, 0.0, 11.0, 11.0, 11.0])
        with patch.object(fetch.time, "monotonic", lambda: next(ticks, 11.0)):
            self.assertEqual(self.run_fetch(self.ORIGINAL, "--wayback"), 1)
        self.assertEqual(self.archived(), [self.api])

    def test_snapshot_that_ends_outside_web_archive_is_refused(self):
        for final in ("https://live.example/old/page?id=3",          # 別のサーバーへ転送された
                      "https://web.archive.org.evil.example/web/20200102030405id_/x",
                      "https://web.archive.org/web/2020id_/x",         # 時刻が 14 桁でない
                      "https://web.archive.org/web/20200102030405/x",  # id_ の無い加工版
                      "http://web.archive.org:8080/web/20200102030405id_/x",
                      "https://user@web.archive.org/web/20200102030405id_/x"):
            with self.subTest(final=final):
                self.stdout.truncate(0)
                self.stdout.seek(0)
                self.serve(final_url=final)
                self.assertEqual(self.run_fetch(self.ORIGINAL, "--wayback"), 1)
                self.assertEqual(self.files(), [])

    def test_snapshot_redirect_inside_web_archive_is_allowed(self):
        self.serve(final_url="https://web.archive.org/web/20200102030400id_/" + self.ORIGINAL)
        self.assertEqual(self.run_fetch(self.ORIGINAL, "--wayback"), 0, self.stdout.getvalue())

    def test_unknown_final_url_is_not_trusted(self):
        self.serve()
        patcher_calls = []

        def silent(url, user_agent=fetch.BROWSER_UA, **kwargs):
            patcher_calls.append(url)
            if url == self.ORIGINAL:
                raise not_found(url)
            if url == self.api:
                return json.dumps({"archived_snapshots": {"closest": {"available": True, "timestamp": SNAPSHOT_TS}}}).encode(), "application/json"
            return ARTICLE.encode("utf-8"), "text/html"  # final_url_out を満たさない

        with patch.object(fetch, "download", silent):
            self.assertEqual(self.run_fetch(self.ORIGINAL, "--wayback"), 1)
        self.assertIn(self.snap, patcher_calls)

    def test_redirect_guard_stops_a_hop_to_another_host(self):
        guard = fetch._is_wayback_snapshot_url
        handler = fetch._Redirect308()
        req = fetch.urllib.request.Request("https://web.archive.org/web/20200102030405id_/https://example.test/x")
        req.imozuru_redirect_guard = guard
        fp = io.BytesIO(b"")
        with patch.object(fetch, "resolve", lambda host: [PUBLIC_IP]):
            with self.assertRaises(fetch.UnsafeURL):
                handler.redirect_request(req, fp, 302, "Found", {}, "https://live.example/old")
            ok = handler.redirect_request(req, io.BytesIO(b""), 302, "Found", {},
                                          "https://web.archive.org/web/20200102030400id_/https://example.test/x")
        self.assertIs(ok.imozuru_redirect_guard, guard)  # 次の転送にも制限を引き継ぐ

    def test_other_statuses_do_not_trigger_it(self):
        for status in (403, 500, 503, 429):
            with self.subTest(status=status):
                self.serve(status=status)
                self.assertEqual(self.run_fetch(self.ORIGINAL, "--wayback"), 1)
                self.assertEqual(self.archived(), [])

    def test_non_http_errors_do_not_trigger_it(self):
        self.requests = []
        with patch.object(fetch, "download", side_effect=TimeoutError("slow")):
            self.assertEqual(self.run_fetch(self.ORIGINAL, "--wayback"), 1)

    def test_no_snapshot_or_bad_answers_fail_with_the_original_error(self):
        for kwargs in (dict(available=False), dict(timestamp="2020"), dict(timestamp="2020010203040x"),
                       dict(api_error=OSError("down"))):
            with self.subTest(kwargs=kwargs):
                self.stdout.truncate(0)
                self.stdout.seek(0)
                self.serve(**kwargs)
                self.assertEqual(self.run_fetch(self.ORIGINAL, "--wayback"), 1)
                self.assertIn("HTTPError", self.stdout.getvalue())
                self.assertEqual(self.files(), [])

    def test_snapshot_goes_through_the_same_content_checks(self):
        walled = html_page("<p>Access denied</p>" + "<p>x</p>" * 10)
        thin = html_page("<p>短い</p>")
        locked = html_page('<p>短い</p><img src="/a.png" width="900">')
        for name, body in (("wall", walled), ("short", thin), ("locked", locked)):
            with self.subTest(name):
                self.stdout.truncate(0)
                self.stdout.seek(0)
                self.serve(snapshot=body.encode("utf-8"))
                self.assertEqual(self.run_fetch(self.ORIGINAL, "--wayback"), 1)
                self.assertEqual(self.files(), [])
                self.assertNotIn("via", self.log()[-1])

    def test_snapshot_url_still_goes_through_the_address_check(self):
        self.serve()
        with patch.object(fetch, "resolve", lambda host: ["127.0.0.1"] if host == "web.archive.org" else [PUBLIC_IP]):
            self.assertEqual(self.run_fetch(self.ORIGINAL, "--wayback"), 1)
        self.assertEqual(self.archived(), [self.api])

    def test_argument_parsing(self):
        a = fetch._parse_args(["src", "n", "https://example.test/x", "--wayback"])
        self.assertTrue(a.wayback)
        self.assertTrue(a.allow_fallback)
        self.assertFalse(fetch._parse_args(["src", "n", "https://example.test/x"]).wayback)
        b = fetch._parse_args(["--wayback", "src", "n", "https://example.test/x", "--no-fallback", "--origin", "不明"])
        self.assertEqual((b.wayback, b.allow_fallback, b.origin), (True, False, "不明"))
        self.assertIsNone(fetch._parse_args(["src", "n", "u", "--wayback", "--wayback"]))
        self.assertIsNone(fetch._parse_args(["src", "n", "u", "--way-back"]))
        self.assertEqual(len(fetch.FetchArgs._fields), 7)
        self.assertIn("--wayback", fetch.__doc__)


# ---------------------------------------------------------------------------
# Wave 1A（異系統レビューの指摘）: 引用照合・mask_markup・ロック付き追記

class QuoteNumberBoundaryTests(unittest.TestCase):
    """EPI-01: 数の途中で切った一致・小数点始まり・通貨記号をはさんだ負号を、別の数の写しとして通さない。"""

    def check(self, line, text, **kwargs):
        return _core.verify_quote_lines([line], ".md", {"line": 1, "text": text}, **kwargs)

    def test_quote_cut_inside_a_trailing_number_is_refused(self):
        for source, quote in (("latency was 125 ms in total", "latency was 12"),
                              ("the score 0.95 was high", "the score 0"),
                              ("the score 0,95 was high", "the score 0"),
                              ("total of 1,200 yen", "total of 1"),
                              ("全角の 0．95 点", "全角の 0")):
            with self.subTest(quote=quote):
                self.assertFalse(self.check(source, quote).ok)

    def test_whole_numbers_and_sentence_ends_still_match(self):
        self.assertTrue(self.check("latency was 125 ms in total", "latency was 125").ok)
        self.assertTrue(self.check("the score 0.95 was high", "the score 0.95").ok)
        self.assertTrue(self.check("It was 2020. Next year", "It was 2020").ok)  # 「.」のあとが空白＝文末
        self.assertTrue(self.check("see table 3, then", "see table 3").ok)

    def test_a_later_whole_match_is_found_after_a_cut_one(self):
        self.assertTrue(self.check("ver 125 and ver 12 here", "ver 12").ok)

    def test_leading_decimal_point_inside_a_number(self):
        self.assertTrue(_core.inside_number("value of -0.5 units", 12))
        self.assertTrue(_core.inside_number("0．5", 1))
        self.assertFalse(_core.inside_number("see .5 now", 4))
        self.assertFalse(_core.inside_number(".5", 0))
        self.assertFalse(self.check("value of -0.5 units here", ".5 units").ok)
        self.assertFalse(self.check("value of 0.5 units here", ".5 units").ok)
        self.assertTrue(self.check("a half is .5 units here", ".5 units").ok)

    def test_minus_before_a_currency_sign(self):
        self.assertTrue(_core.after_minus("loss -$500", 7))
        self.assertTrue(_core.after_minus("loss -$500", 6))
        self.assertTrue(_core.after_minus("損失 -¥1,000", 5))
        self.assertTrue(_core.after_minus("loss - € 5", 9))
        self.assertFalse(_core.after_minus("range 2019 – $5", 14))  # 空白をはさむ en dash は範囲
        for sign in "$¥￥€£₩":
            with self.subTest(sign=sign):
                line = f"loss was -{sign}500 in total"
                self.assertFalse(self.check(line, f"{sign}500 in total").ok)
                self.assertFalse(self.check(line, "500 in total").ok)
                self.assertTrue(self.check(f"cost was {sign}500 in total", f"{sign}500 in total").ok)

    def test_currency_amount_inside_a_larger_amount(self):
        self.assertFalse(self.check("paid $1,500 today", "500 today").ok)


class EllipsisOmissionTests(unittest.TestCase):
    """EPI-05: 「…」による省略の制限を、文字面・行の切れ目・複数の省略・記号だけの断片で迂回させない。"""

    FILLER = "あ" * 150

    def check(self, lines, text, **kwargs):
        return _core.verify_quote_lines(lines, ".md", {"line": 1, "end": len(lines), "text": text}, **kwargs)

    def test_literal_ellipsis_in_the_source_matches_as_written(self):
        lines = ["Wait… what happened here", "短い… 文です。続き"]
        self.assertTrue(self.check(lines[:1], "Wait… what happened here", strict_omission=True).ok)
        self.assertTrue(self.check(lines[1:], "短い… 文です。", strict_omission=True).ok)

    def test_omission_across_bullets_tables_headings_and_paragraphs_is_refused(self):
        first, last = "最初の断片です", "最後の断片です"
        cases = {
            "bullets": [f"- {first}", f"- {self.FILLER}", f"- {last}"],
            "table": [f"| {first} |", f"| {self.FILLER} |", f"| {last} |"],
            "heading": [first, f"## {self.FILLER}", last],
            "paragraph": [first, "", self.FILLER, "", last],
            "numbered": [first, f"2. {self.FILLER}", last],
        }
        text = f"{first} … {last}"
        for name, lines in cases.items():
            with self.subTest(name):
                got = self.check(lines, text, strict_omission=True)
                self.assertFalse(got.ok)
                self.assertIn("文をまたいでいる", got.reason)
                self.assertTrue(self.check(lines, text).ok)  # 厳密でないときは通る

    def test_hard_wrapped_lines_are_not_a_sentence_boundary(self):
        lines = ["最初の断片です、" + "あ" * 60, "い" * 60 + "、最後の断片です。"]
        self.assertTrue(self.check(lines, "最初の断片です … 最後の断片です", strict_omission=True).ok)

    def test_fullwidth_period_is_a_sentence_boundary(self):
        far = [f"最初の断片です．{self.FILLER}．最後の断片です．"]
        self.assertFalse(self.check(far, "最初の断片です … 最後の断片です", strict_omission=True).ok)

    def test_omission_span_is_checked_across_many_ellipses(self):
        gap = "あ" * 100
        near = f"最初の断片です、{gap}。二番目の断片です、{gap}、三番目の断片です"
        same_sentence = f"最初の断片です、{gap}、二番目の断片です、{gap}、三番目の断片です"
        text = "最初の断片です … 二番目の断片です … 三番目の断片です"
        refused = self.check([near], text, strict_omission=True)
        self.assertFalse(refused.ok, "隣どうしは 120 字以内でも、全体の省略は文をまたぐ")
        self.assertIn("文をまたいでいる", refused.reason)
        self.assertTrue(self.check([same_sentence], text, strict_omission=True).ok)

    def test_punctuation_only_fragments_are_not_long_enough(self):
        for piece in ("・・・・・・", "| | | | | |", "。。。。。。。", "- - - - - -", "........"):
            with self.subTest(piece=piece):
                self.assertFalse(_core._fragment_long_enough(piece))
        for piece in ("六文字以上の断片", "one two three", "第12条の2", "abc def 100"):
            with self.subTest(piece=piece):
                self.assertTrue(_core._fragment_long_enough(piece))
        got = self.check(["最初の断片です ・・・・・・ 最後の断片です"], "最初の断片です … ・・・・・・", strict_omission=True)
        self.assertFalse(got.ok)
        self.assertIn("断片が短すぎる", got.reason)

    def test_norm_with_breaks_matches_norm_quote(self):
        rnd = random.Random(11)
        parts = ["a", "b ", " ", "- ", "* ", "5", "-", "\t", "\r", "日本", "\x0c", "  - 5", "| ", "## "]
        for _ in range(2000):
            window = ["".join(rnd.choice(parts) for _ in range(rnd.randint(0, 8))) for _ in range(rnd.randint(1, 4))]
            self.assertEqual(_core._norm_with_breaks("\n".join(window), bullet_each_line=False)[0],
                             _core.norm_quote(" ".join(window)))
            self.assertEqual(_core._norm_with_breaks("\n".join(window), bullet_each_line=True)[0],
                             _core.norm_quote("\n".join(window)))

    def test_negation_cues_cover_more_japanese_and_english_forms(self):
        for omitted in ("見つからなかった", "効果はなく", "副作用なし", "it wasn't", "he couldn't", "it wouldn't", "it hasn't"):
            with self.subTest(omitted=omitted):
                got = self.check([f"最初の断片です {omitted} 最後の断片です"], "最初の断片です … 最後の断片です")
                self.assertTrue(got.ok)
                self.assertTrue(got.warnings, omitted)


class InvisibleAndOriginNormalizationTests(unittest.TestCase):
    """EPI-09: 見えない字の除去・URL の % 表記・クエリの並びをそろえる。"""

    def test_strip_zero_width_removes_every_format_character(self):
        raw = "F" + chr(0x200B) + "-" + chr(0xAD) + "0" + chr(0x34F) + "1" + "".join(map(chr, (0x200F, 0x202E, 0x2060, 0x2064, 0xFE0F, 0xFEFF, 0xE0041)))  # 不可視の字を escape でなく組み立てる
        self.assertEqual(_core.strip_zero_width_for_id_check(raw), "F-01")
        self.assertEqual(_core.strip_zero_width_for_id_check("日本語 abc 123"), "日本語 abc 123")
        self.assertEqual(_core.strip_zero_width_for_id_check("é"), "é")  # 結合文字（Mn）は残す

    def test_percent_encoding_of_non_ascii_paths_is_unified(self):
        keys = {_core.normalize_origin(u) for u in (
            "https://example.com/%E3%81%82", "https://example.com/%e3%81%82", "https://example.com/あ")}
        self.assertEqual(keys, {"https://example.com/あ"})
        self.assertEqual(_core.normalize_origin("https://example.com/%41%7e"), "https://example.com/A~")
        # パスの区切りや壊れたバイト・向きを変える字は、字に戻さず 16 進を大文字にして残す
        self.assertEqual(_core.normalize_origin("https://example.com/a%2fb%ff%e2%80%ae"),
                         "https://example.com/a%2Fb%FF%E2%80%AE")

    def test_query_parameters_are_sorted_but_equal_names_keep_their_order(self):
        self.assertEqual(_core.normalize_origin("https://example.com/p?b=1&a=2&utm_source=x"),
                         _core.normalize_origin("https://example.com/p?a=2&b=1"))
        self.assertEqual(_core.normalize_origin("https://example.com/p?a=2&a=1&b=0"), "https://example.com/p?a=2&a=1&b=0")
        self.assertEqual(_core.normalize_origin("https://example.com/p?q=%e3%81%82"), "https://example.com/p?q=あ")

    def test_doi_with_percent_encoded_unicode_matches_the_plain_form(self):
        self.assertEqual(_core.doi_key("10.1000/AB%C3%A9"), _core.doi_key("10.1000/abé"))
        self.assertEqual(_core.doi_key("https://doi.org/10.1000/ab%c3%a9"), "doi:10.1000/abé")


class MaskMarkupNonLinkTests(unittest.TestCase):
    """EPI-02: リンクでない「](...)」を、リンク先として隠さない。"""

    def test_footnote_reference_followed_by_prose_parentheses_is_text(self):
        text = "根拠は[^F1](補足: F12 と synthesis.json と <script>) にある"
        self.assertEqual(_core.mask_markup(text), text)

    def test_close_bracket_without_an_opener_is_text(self):
        for text in ("x](http://example.com/a) y", "a]\n\n[b](https://e.com/c)", "括弧のみ ](a b) です"):
            masked = _core.mask_markup(text)
            self.assertEqual(len(masked), len(text))
        self.assertEqual(_core.mask_markup("x](http://example.com/a) y"), "x](http://example.com/a) y")
        self.assertIn("](http://example.com/a)", _core.mask_markup("a]\n\nb](http://example.com/a)"))

    def test_prose_parentheses_with_spaces_after_a_label_are_text(self):
        for text in ("[see](this is not a url)", "[x](補足 とは何か)", "[x](a <b> c)"):
            self.assertEqual(_core.mask_markup(text), text)

    def test_real_links_are_still_masked(self):
        masked = _core.mask_markup('[a](u "title") [b [c]](v) ![i](p.png) [d](<x y>) [e]( w )')
        for hidden in ('"title"', "(v)", "p.png", "x y", "( w )"):
            self.assertNotIn(hidden, masked)
        # 空白（タブ・改行）で割ったリンク先は、ブラウザが空白を外して辿るため、危ないリンクとして隠す
        self.assertNotIn("script", _core.mask_markup("[x](java\tscript:alert(1))"))

    def test_label_must_open_in_the_same_paragraph_and_escaped_brackets_do_not_count(self):
        self.assertEqual(_core.mask_markup("\\[a](u)"), "\\[a](u)")
        text = "[a\n\nb](http://example.com/a)"
        self.assertEqual(_core.mask_markup(text), text)


class UrlControlCharacterTests(unittest.TestCase):
    """SEC-07: URL に NUL・改行・タブなどの制御文字があれば、名前を引く前に断る。"""

    def test_control_characters_are_refused_without_resolving(self):
        def never(host):
            raise AssertionError("名前を引いてはいけない")

        for url in ("http://exa\x00mple.com/", "http://example.com/a\x00b", "http://example.com/a\tb",
                    "http://example.com/a\nb", "http://example.com/\r\n", "http://example.com/a\x7fb",
                    "http://example.com/a\x1bb", "http://exam\x0cple.com/", "\x00http://example.com/"):
            with self.subTest(url=repr(url)):
                self.assertEqual(_core.check_url_safety(url, resolver=never), "URL の形が壊れている")
                self.assertEqual(fetch.url_problem(url), "URL の形が壊れている")
        self.assertIsNone(_core.check_url_safety("http://example.com/日本語", resolver=lambda host: [PUBLIC_IP]))


class VerifyQuoteSidecarTests(unittest.TestCase):
    """COMPAT-03: ページ索引（.pages.json）を、原文として受け付けない。"""

    def test_pages_index_is_not_a_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "topic" / "sources"
            src.mkdir(parents=True)
            (src / "paper.txt").write_text("alpha beta gamma\n", encoding="utf-8")
            (src / "paper.pages.json").write_text('{"source": "paper.txt", "note": "alpha beta gamma"}\n', encoding="utf-8")
            (src / "sub").mkdir()
            (src / "sub" / "x.PAGES.JSON").write_text("alpha beta gamma\n", encoding="utf-8")
            ok = _core.verify_quote_file(src, {"file": "paper.txt", "line": 1, "text": "alpha beta gamma"})
            self.assertTrue(ok.ok)
            for name in ("paper.pages.json", "sub/x.PAGES.JSON"):
                with self.subTest(name=name):
                    got = _core.verify_quote_file(src, {"file": name, "line": 1, "text": "alpha beta gamma"})
                    self.assertFalse(got.ok)
                    self.assertIn("索引", got.reason)


_APPEND_WORKER = """
import sys
sys.path.insert(0, sys.argv[1])
import _core
path, worker, count = sys.argv[2], sys.argv[3], int(sys.argv[4])
for i in range(count):
    _core.locked_append_jsonl(path, {"worker": worker, "i": i, "pad": "あ" * 4000})
"""


class LockedAppendTests(unittest.TestCase):
    """CONC-04: 専用ロックの下で JSONL へ追記し、symlink へは書かない。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.log = self.root / "log.jsonl"

    def lines(self):
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def test_appends_one_line_per_record_and_keeps_the_lock_file_hidden(self):
        _core.locked_append_jsonl(self.log, {"a": 1})
        _core.locked_append_jsonl(self.log, {"b": "日本語"})
        self.assertEqual(self.lines(), [{"a": 1}, {"b": "日本語"}])
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), [".log.jsonl.lock", "log.jsonl"])
        _core.locked_append_jsonl_batch(self.log, [{"c": 1}, {"c": 2}], lock_path=self.root / "other.lock")
        self.assertEqual([x for x in self.lines() if "c" in x], [{"c": 1}, {"c": 2}])
        self.assertTrue((self.root / "other.lock").exists())

    def test_an_unfinished_last_line_does_not_swallow_the_next_record(self):
        self.log.write_bytes(b'{"a": 1}\n{"b": ')
        _core.locked_append_jsonl(self.log, {"c": 3})
        raw = self.log.read_bytes().split(b"\n")
        self.assertEqual(json.loads(raw[0]), {"a": 1})
        self.assertEqual(raw[1], b'{"b": ')
        self.assertEqual(json.loads(raw[2]), {"c": 3})

    def test_symlinked_log_and_lock_are_refused(self):
        target = self.root / "elsewhere.jsonl"
        target.write_text("", encoding="utf-8")
        symlink_or_skip(self, self.log, target)
        with self.assertRaises(OSError):
            _core.locked_append_jsonl(self.log, {"a": 1})
        self.assertEqual(target.read_text(encoding="utf-8"), "")
        real_lock = self.root / "real.lock"
        real_lock.write_text("", encoding="utf-8")
        link = self.root / "linked.lock"
        symlink_or_skip(self, link, real_lock)
        with self.assertRaises(OSError), _core.topic_lock(link):
            pass

    def test_not_a_number_is_refused_before_anything_is_written(self):
        with self.assertRaises(ValueError):
            _core.locked_append_jsonl(self.log, {"x": float("nan")})
        self.assertFalse(self.log.exists() and self.log.read_bytes())

    def test_a_held_lock_blocks_the_next_holder_until_timeout(self):
        lock = self.root / "t.lock"
        with _core.topic_lock(lock):
            with self.assertRaises(TimeoutError):
                with _core.topic_lock(lock, timeout=0.2):
                    pass
        with _core.topic_lock(lock, timeout=0.2):  # 離したあとは取れる
            pass

    @unittest.skipIf(os.name == "nt", "flock の排他は POSIX だけで確かめる")
    def test_concurrent_processes_never_interleave_lines(self):
        procs = [subprocess.Popen([sys.executable, "-I", "-c", _APPEND_WORKER, str(SCRIPTS), str(self.log), str(n), "30"],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) for n in range(6)]
        for proc in procs:
            _, err = proc.communicate(timeout=120)
            self.assertEqual(proc.returncode, 0, err.decode("utf-8", errors="replace"))
        rows = self.lines()  # 1 行でも混ざれば JSON として読めない
        self.assertEqual(len(rows), 180)
        for n in range(6):
            self.assertEqual([r["i"] for r in rows if r["worker"] == str(n)], list(range(30)))


# ---------------------------------------------------------------------------
# Wave 1A: fetch.py（記録・OCR の行・名前・画像の判定・HAL・arXiv）

class FetchLogRecordTests(FetchRunBase):
    def serve(self, body, ctype="text/html; charset=utf-8"):
        patcher = patch.object(fetch, "download", return_value=(body.encode("utf-8"), ctype))
        patcher.start()
        self.addCleanup(patcher.stop)

    ARTICLE = "".join(f"<p>{GOOD_JA}{n}</p>" for n in range(12))

    def test_ok_entry_records_the_sha256_of_the_saved_file(self):
        self.serve(html_page(self.ARTICLE))
        self.assertEqual(self.run_fetch("https://example.test/a"), 0)
        entry = self.log()[-1]
        self.assertEqual(entry["file"], "paper.md")
        self.assertEqual(entry["sha256"], hashlib.sha256((self.sources / "paper.md").read_bytes()).hexdigest())

    def test_fail_entry_has_no_sha256(self):
        self.serve(html_page("<p>短い</p>"))
        self.assertEqual(self.run_fetch("https://example.test/a"), 1)
        self.assertNotIn("sha256", self.log()[-1])

    def test_symlinked_log_is_not_written_and_the_failure_is_not_silent(self):
        target = self.sources.parent / "elsewhere.jsonl"
        target.write_text("", encoding="utf-8")
        symlink_or_skip(self, self.sources.parent / "fetch-log.jsonl", target)
        self.serve(html_page(self.ARTICLE))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(self.run_fetch("https://example.test/a"), 0)  # 取得の結果は変えない
        self.assertEqual(target.read_text(encoding="utf-8"), "")
        self.assertIn("警告", err.getvalue())
        self.assertIn("fetch-log.jsonl", err.getvalue())
        self.assertTrue(self.stdout.getvalue().startswith("OK\tpaper\t"))

    def test_concurrent_fetches_append_whole_lines(self):
        self.serve(html_page(self.ARTICLE))
        for n in range(5):
            self.assertEqual(self.run_fetch(f"https://example.test/{n}", name=f"p{n}"), 0)
        self.assertEqual([e["name"] for e in self.log()], [f"p{n}" for n in range(5)])
        self.assertTrue((self.sources.parent / ".fetch-log.jsonl.lock").exists())
        self.assertNotIn(".fetch-log.jsonl.lock", self.files())


class OcrLineAlignmentTests(unittest.TestCase):
    """COMPAT-02: OCR の見出し 2 行を含めた本文を返し、ページ索引の行を保存した .txt の実際の行に合わせる。"""

    def test_returned_text_is_exactly_what_was_written_and_the_index_matches_its_lines(self):
        ocr = "=== page 1 ===\nfirst page text\n\f=== page 2 ===\nsecond page text\n\f"
        with tempfile.TemporaryDirectory() as tmp:
            pdf = Path(tmp) / "scan.pdf"
            pdf.write_bytes(b"%PDF-1.4")
            with patch.object(fetch, "ocr_pdf", return_value=(ocr, "")):
                returned, note = fetch.ocr_if_longer(pdf, "")
            written = (Path(tmp) / "scan.txt").read_bytes().decode("utf-8")
        self.assertEqual((returned, note), (written, ""))
        self.assertTrue(returned.startswith("（OCR で起こした本文。"))
        index = fetch.build_pdf_page_index(returned, "scan.txt")
        file_lines = written.split("\n")
        self.assertEqual(len(index["pages"]), 2)
        second = index["pages"][1]
        # ページ区切りの \f は次のページの先頭と同じ行にある
        self.assertTrue(file_lines[second["start_line"] - 1].lstrip("\f").startswith("=== page 2 ==="))
        self.assertIn("second page text", file_lines[second["end_line"] - 1])

    def test_ocr_not_longer_than_the_text_keeps_the_original(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdf = Path(tmp) / "scan.pdf"
            pdf.write_bytes(b"%PDF-1.4")
            with patch.object(fetch, "ocr_pdf", return_value=("x", "")):
                self.assertEqual(fetch.ocr_if_longer(pdf, "already longer"), ("already longer", ""))
            self.assertFalse((Path(tmp) / "scan.txt").exists())


class SourceNameTests(unittest.TestCase):
    def test_names_ending_in_pages_collide_with_the_page_index(self):
        for bad in ("paper.pages", "Paper.PAGES", "a.b.pages"):
            with self.subTest(bad=bad):
                self.assertFalse(fetch.valid_source_name(bad))
        for good in ("pages", "paper.pages.notes", "my-pages", "paper"):
            with self.subTest(good=good):
                self.assertTrue(fetch.valid_source_name(good))

    def test_fetch_and_ingest_refuse_such_a_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            sources = Path(tmp) / "sources"
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout), \
                    patch.object(sys, "argv", ["fetch.py", str(sources), "paper.pages", "https://example.test/a"]):
                self.assertEqual(fetch.main(), 1)
            self.assertIn("FAIL", stdout.getvalue())
            self.assertFalse(sources.exists())


class ImageChromeInspectionTests(unittest.TestCase):
    """COMPAT-04: nav・header・footer の中の画像と、ロゴを名乗る画像は、本文が画像に入っている証拠にしない。"""

    BASE = "https://example.test/"

    def count(self, body):
        return fetch.inspect_html_images(html_page(body), self.BASE)["content_image_count"]

    def test_header_nav_footer_images_are_not_counted(self):
        for wrapper in ("header", "nav", "footer"):
            with self.subTest(wrapper=wrapper):
                self.assertEqual(self.count(f'<{wrapper}><img src="/banner.png" width="900"></{wrapper}><p>本文</p>'), 0)
        self.assertEqual(self.count('<header><div><picture><source srcset="/a.webp"><img src="/a.png"></picture></div>'
                                    '<canvas></canvas></header>'), 0)
        self.assertEqual(self.count('<header><img src="/a.png"></header><img src="/body.png" width="900">'), 1)

    def test_logo_like_images_are_not_counted_but_words_inside_other_words_are(self):
        self.assertEqual(self.count('<img src="/site-logo.png"><img src="/a.png" class="avatar"><img src="/b.png" alt="Company Logo">'
                                    '<img src="/i.svg" id="icon">'), 0)
        self.assertEqual(self.count('<img src="/catalogo.png"><img src="/iconic-photo.png">'), 2)

    def test_unclosed_nav_does_not_turn_the_main_content_into_chrome(self):
        got = fetch.inspect_html_images(html_page("<nav><a href=/>home</a><main><p>" + "本文" * 600 + "</p></main>"), self.BASE)
        self.assertGreaterEqual(got["body_text_chars"], 1200)

    def test_body_text_chars_excludes_chrome_script_and_style(self):
        html = html_page('<header>見出し枠</header><nav>メニュー</nav><script>var s = "xxxxxxxx";</script>'
                         '<style>p{color:red}</style><p>本 文 です</p><footer>著作権</footer>')
        self.assertEqual(fetch.inspect_html_images(html, self.BASE)["body_text_chars"], 4)

    def test_content_problem_rejects_text_padded_by_navigation(self):
        padded = "x" * 1500
        self.assertEqual(fetch.content_problem(padded, is_pdf=False, html_images={"body_text_chars": 120}),
                         ("short", "枠（ナビ・ヘッダー・フッター）を除く本文が短すぎる（120文字）"))
        kind, _ = fetch.content_problem(padded, is_pdf=False, html_images={"body_text_chars": 120, "content_image_count": 2})
        self.assertEqual(kind, "image_locked")
        self.assertEqual(fetch.content_problem(padded, is_pdf=False, html_images={"body_text_chars": 1200}), (None, None))
        self.assertEqual(fetch.content_problem(padded, is_pdf=False, short_ok=True, html_images={"body_text_chars": 5}),
                         (None, None))
        self.assertEqual(fetch.content_problem(padded, is_pdf=False), (None, None))  # 数えていないときは従来どおり


class NavigationPaddedPageTests(FetchRunBase):
    def serve(self, body):
        patcher = patch.object(fetch, "download", return_value=(body.encode("utf-8"), "text/html; charset=utf-8"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_page_of_navigation_links_is_not_saved(self):
        nav = "".join(f'<a href="/section/{n}/index.html">項目{n}</a> ' for n in range(60))
        self.serve(html_page(f"<nav>{nav}</nav><main><p>本文は短い。</p></main>"))
        self.assertEqual(self.run_fetch("https://example.test/index"), 1)
        self.assertIn("枠（ナビ・ヘッダー・フッター）を除く本文が短すぎる", self.stdout.getvalue())
        self.assertEqual(self.files(), [])

    def test_a_short_article_with_only_a_header_logo_stays_short_not_image_locked(self):
        self.serve(html_page('<header><img src="/logo.png" width="300" height="80"></header><p>短い記事です。</p>'))
        self.assertEqual(self.run_fetch("https://example.test/short"), 1)
        self.assertIn("本文が短すぎる", self.stdout.getvalue())
        self.assertNotIn("画像ロック", self.stdout.getvalue())
        self.assertNotIn("fail_kind", self.log()[-1])

    def test_an_article_with_a_long_body_and_site_chrome_is_saved(self):
        body = "".join(f"<p>{GOOD_JA}{n}</p>" for n in range(12))
        self.serve(html_page(f'<header><img src="/logo.png"></header><nav><a href="/">ホーム</a></nav><main>{body}</main>'
                             "<footer>© example</footer>"))
        self.assertEqual(self.run_fetch("https://example.test/a"), 0, self.stdout.getvalue())


class HalPdfSwitchTests(FetchRunBase):
    """HAL の PDF へ切り替える前に、その PDF が文字化けしていないか確かめる。"""

    def run_hal(self, *, garbled):
        article = "".join(f"<p>{GOOD_JA}{n}</p>" for n in range(12))
        html = html_page(article).encode("utf-8")
        pdf_text = "あ" * 1500

        def download(url, user_agent=fetch.BROWSER_UA, **kwargs):
            return (b"%PDF-1.4\nbody", "application/pdf") if user_agent == fetch.PLAIN_UA else (html, "text/html")

        def pdf_to_text(pdf):
            pdf.with_suffix(".txt").write_text(pdf_text, encoding="utf-8")  # 本物と同じく、隣に .txt を置く
            return pdf_text

        with patch.object(fetch, "download", side_effect=download), \
                patch.object(fetch, "pdf_to_text", side_effect=pdf_to_text), \
                patch.object(fetch, "is_garbled_pdf_text", return_value=garbled):
            return self.run_fetch("https://hal.science/hal-01234567")

    def test_garbled_pdf_does_not_replace_the_readable_html(self):
        self.assertEqual(self.run_hal(garbled=True), 0, self.stdout.getvalue())
        self.assertEqual(self.files(), ["paper.md"])
        self.assertNotIn("pdf_state", self.log()[-1])

    def test_readable_pdf_still_replaces_the_html(self):
        self.assertEqual(self.run_hal(garbled=False), 0, self.stdout.getvalue())
        self.assertIn("paper.pdf", self.files())
        self.assertNotIn("paper.md", self.files())


class ArxivHtmlSwitchTests(FetchRunBase):
    def test_pdf_state_is_cleared_when_the_html_version_replaces_the_pdf(self):
        body = "".join(f"<p>{GOOD_JA}{n}</p>" for n in range(40))
        html_text = (GOOD_JA * 40)

        def html_to_md(url, out, body=None, ctype=""):
            out.write_text(html_text, encoding="utf-8")
            return html_text

        def pdf_to_text(pdf):
            pdf.with_suffix(".txt").write_text("短い", encoding="utf-8")
            return "短い"

        with patch.object(fetch, "download", return_value=(b"%PDF-1.4\nx", "application/pdf")), \
                patch.object(fetch, "pdf_to_text", side_effect=pdf_to_text), \
                patch.object(fetch, "ocr_pdf", return_value=("", "")), \
                patch.object(fetch, "html_to_md", side_effect=html_to_md):
            self.assertEqual(self.run_fetch("https://arxiv.org/pdf/2601.12345"), 0, self.stdout.getvalue())
        self.assertEqual(self.files(), ["paper.md"])
        entry = self.log()[-1]
        self.assertEqual(entry["file"], "paper.md")
        self.assertNotIn("pdf_state", entry)


class RepositoryHygieneTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "実行権限は POSIX だけ")
    def test_fetch_stays_executable(self):
        # 権限の細かい値は umask で変わるため、実行ビットだけを見る
        self.assertTrue((SCRIPTS / "fetch.py").stat().st_mode & 0o111)

    def test_new_files_have_no_personal_strings(self):
        for path in (SCRIPTS / "_core.py", Path(__file__)):
            text = path.read_text(encoding="utf-8")
            for needle in ("cache" + "08", "~/." + "claude", "CLAUDE" + ".md"):
                self.assertNotIn(needle, text, f"{path.name}: {needle}")

    def test_scripts_still_import_under_isolated_mode(self):
        for name in ("fetch", "watch", "report", "dashboard"):
            done = subprocess.run([sys.executable, "-I", str(SCRIPTS / f"{name}.py"), "--help"],
                                  capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
            self.assertNotIn("ModuleNotFoundError", done.stderr, f"{name}: {done.stderr}")


if __name__ == "__main__":
    unittest.main()
