"""サーチ強化のデータ契約（一次出典 origin・公開日 published・探索ルート route・行き止まり deadends）の検査。

守る保証は3つ。
1. 値の検査: origin は http(s) の URL か「不明」だけ、published は YYYY-MM-DD・YYYY-MM・YYYY・「不明」だけを通す。
   制御文字・向きを変える字・javascript: や file: は、記録に入る前に断る。
2. 後方互換: 新しい指定が無ければ、記録（fetch-log.jsonl・queries.jsonl）の形も、ページの出力も従来と同じ。
3. 表示の安全: 記録に入った値は、ページに出すときに必ずエスケープし、リンクにするのは http(s) だけ。
"""

import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/imozuru/scripts"


def _load(name: str, sibling_fetch=None):
    """他の試験ファイルと状態を共有しないよう、このファイル専用にスクリプトを読み込む。"""
    spec = importlib.util.spec_from_file_location(f"imozuru_v3_{name}", SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    # ingest.py は `import fetch` で同じフォルダの fetch を取る。専用に読み込んだ fetch へ差し替え、読み込みの間だけに限る
    with patch.dict(sys.modules, {"fetch": sibling_fetch} if sibling_fetch else {}):
        spec.loader.exec_module(module)
    return module


fetch = _load("fetch")
ingest = _load("ingest", fetch)
report = _load("report")
digest = _load("digest")

# 向きを変える字・幅の無い字・制御文字。値の中に1つでもあれば断る
UNSAFE_CHARS = {
    "NUL": "\x00", "改行": "\n", "タブ": "\t", "ESC": "\x1b", "DEL": "\x7f", "C1": "\x85",
    "LRM": "\u200e", "RLM": "\u200f", "ALM": "\u061c", "RLO": "\u202e", "LRI": "\u2066", "PDI": "\u2069",
    "ゼロ幅空白": "\u200b", "行区切り": "\u2028", "BOM": "\ufeff",
}


class OriginValueTests(unittest.TestCase):
    """fetch.check_origin: 一次出典として記録してよい値の境界"""

    def test_http_https_urls_and_unknown_are_accepted(self):
        for value in ("https://example.org/paper", "http://example.org/a?x=1&y=2#frag",
                      "HTTPS://Example.ORG/x", "https://example.org:8443/x", "不明"):
            self.assertEqual(fetch.check_origin(value), value, value)

    def test_surrounding_spaces_are_trimmed(self):
        self.assertEqual(fetch.check_origin("  https://example.org/a  "), "https://example.org/a")
        self.assertEqual(fetch.check_origin(" 不明 "), "不明")

    def test_non_http_schemes_and_schemeless_values_are_rejected(self):
        for value in ("javascript:alert(1)", "JavaScript:alert(1)", "file:///etc/passwd", "ftp://example.org/x",
                      "data:text/html,<b>x</b>", "//example.org/x", "example.org/x", "mailto:a@example.org", "",
                      "不 明", "unknow", "unknown1"):
            with self.assertRaises(ValueError, msg=value):
                fetch.check_origin(value)

    def test_english_unknown_is_normalized_to_the_japanese_marker(self):
        for value in ("unknown", "Unknown", "UNKNOWN", "  unknown  "):
            self.assertEqual(fetch.check_origin(value), "不明", repr(value))

    def test_control_and_direction_characters_are_rejected(self):
        for label, ch in UNSAFE_CHARS.items():
            for value in (f"https://example.org/a{ch}b", f"{ch}https://example.org/", f"不明{ch}"):
                with self.assertRaises(ValueError, msg=f"{label}: {value!r}"):
                    fetch.check_origin(value)

    def test_broken_or_dangerous_urls_are_rejected(self):
        for value in ("https://", "https:///path", "https://user:pw@example.org/x", "https://user@example.org/x",
                      "https://example.org:99999/x", "https://example.org/a b", 'https://example.org/"x',
                      "https://example.org/<x>", "https://example.org/" + "a" * fetch.MAX_ORIGIN_CHARS):
            with self.assertRaises(ValueError, msg=value[:60]):
                fetch.check_origin(value)

    def test_non_string_values_are_rejected(self):
        for value in (None, 1, ["https://example.org/"], {"url": "https://example.org/"}):
            with self.assertRaises(ValueError, msg=repr(value)):
                fetch.check_origin(value)


class PublishedValueTests(unittest.TestCase):
    """fetch.check_published: 公開日として記録してよい値の境界（月は 01-12、日は 01-31）"""

    def test_year_month_day_and_unknown_are_accepted(self):
        for value in ("2026-12-03", "2026-12", "2026", "不明", "2026-01-01", "2026-12-31", "0001", "9999-12-31"):
            self.assertEqual(fetch.check_published(value), value, value)

    def test_out_of_range_month_and_day_are_rejected(self):
        for value in ("2026-13-40", "2026-13-01", "2026-00-10", "2026-01-32", "2026-01-00", "2026-00", "2026-13",
                      "0000", "0000-05-05"):
            with self.assertRaises(ValueError, msg=value):
                fetch.check_published(value)

    def test_other_shapes_are_rejected(self):
        for value in ("2026/12/03", "2026-1-3", "26-12-03", "2026-12-03T10:00:00", "２０２６", "٢٠٢٦", "2026-12-",
                      "2026-12-03-01", "last year", "", "2026-12-03\n", "unknow", "unknown 2026"):
            with self.assertRaises(ValueError, msg=repr(value)):
                fetch.check_published(value)

    def test_english_unknown_is_normalized_to_the_japanese_marker(self):
        for value in ("unknown", "Unknown", "UNKNOWN", "  unknown  "):
            self.assertEqual(fetch.check_published(value), "不明", repr(value))

    def test_calendar_dates_must_exist_when_a_day_is_given(self):
        for value in ("2026-02-31", "2026-02-30", "2026-04-31", "2026-06-31", "2025-02-29", "2100-02-29", "2026-09-31"):
            with self.assertRaises(ValueError, msg=value):
                fetch.check_published(value)
        for value in ("2024-02-29", "2000-02-29", "2026-02-28", "2026-04-30", "2026-12-31", "2026-02", "2026"):
            self.assertEqual(fetch.check_published(value), value, value)

    def test_control_and_direction_characters_are_rejected(self):
        for label, ch in UNSAFE_CHARS.items():
            with self.assertRaises(ValueError, msg=label):
                fetch.check_published(f"2026{ch}")

    def test_non_string_values_are_rejected(self):
        for value in (None, 2026, ["2026"]):
            with self.assertRaises(ValueError, msg=repr(value)):
                fetch.check_published(value)


class FetchArgumentTests(unittest.TestCase):
    """fetch.py の引数: 従来の形を変えず、--origin・--published だけを追加する"""

    def test_legacy_three_and_four_argument_forms_are_unchanged(self):
        a = fetch._parse_args(["src", "name", "https://example.org/"])
        self.assertEqual((a.sources, a.name, a.url, a.allow_fallback, a.origin, a.published),
                         (Path("src"), "name", "https://example.org/", True, None, None))
        for argv in (["src", "name", "https://example.org/", "--no-fallback"],
                     ["--no-fallback", "src", "name", "https://example.org/"],
                     ["src", "--no-fallback", "name", "https://example.org/"]):
            b = fetch._parse_args(argv)
            self.assertEqual((b.sources, b.name, b.url, b.allow_fallback), (Path("src"), "name", "https://example.org/", False), argv)

    def test_hyphen_led_broken_url_stays_positional(self):
        # オプションと誤認すると、FAIL(1) にならず使い方の誤り(2) になってしまう
        a = fetch._parse_args(["src", "name", "-o/tmp/x"])
        self.assertEqual(a.url, "-o/tmp/x")

    def test_usage_errors_return_none(self):
        for argv in ([], ["src", "name"], ["src", "name", "u", "extra"], ["src", "name", "u", "--origin"],
                     ["src", "name", "u", "--published"], ["src", "name", "u", "--origin", "不明", "--origin", "不明"],
                     ["src", "name", "u", "v", "--no-fallback"]):
            self.assertIsNone(fetch._parse_args(argv), argv)

    def test_origin_and_published_are_read_in_both_spellings(self):
        a = fetch._parse_args(["src", "name", "u", "--origin", "https://example.org/p", "--published", "2026-05"])
        self.assertEqual((a.origin, a.published), ("https://example.org/p", "2026-05"))
        b = fetch._parse_args(["src", "name", "u", "--origin=不明", "--published=2026", "--no-fallback"])
        self.assertEqual((b.origin, b.published, b.allow_fallback), ("不明", "2026", False))

    def test_options_do_not_abbreviate(self):
        # --orig や --pub を許すと、将来の名前と衝突する。位置引数が増えて使い方の誤りになる
        self.assertIsNone(fetch._parse_args(["src", "name", "u", "--orig", "不明"]))

    def test_invalid_values_raise_before_anything_runs(self):
        for extra in (["--origin", "javascript:alert(1)"], ["--origin", "file:///etc/passwd"],
                      ["--published", "2026-13-40"], ["--origin", "https://example.org/\u202e"]):
            with self.assertRaises(ValueError, msg=extra):
                fetch._parse_args(["src", "name", "u", *extra])


class FetchMainRecordTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.sources = Path(tmp.name) / "topic" / "sources"

    def run_main(self, *extra, url="https://example.org/p"):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", ["fetch.py", str(self.sources), "paper", url, *extra]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = fetch.main()
        return code, out.getvalue(), err.getvalue()

    def fake_ok(self, tmp, name, url, destination, **kw):
        print(f"OK\t{name}\t{destination / (name + '.md')}\t1234\thead")
        return 0

    def log(self):
        path = self.sources.parent / "fetch-log.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def test_origin_and_published_are_recorded_when_given(self):
        with patch.object(fetch, "fetch_source", side_effect=self.fake_ok):
            code, out, _ = self.run_main("--origin", "https://example.org/primary", "--published", "2026-05")
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("OK\tpaper\t"))
        row = self.log()[0]
        self.assertEqual((row["origin"], row["published"]), ("https://example.org/primary", "2026-05"))
        self.assertEqual((row["status"], row["url"], row["file"]), ("OK", "https://example.org/p", "paper.md"))

    def test_unknown_origin_is_recorded_as_such(self):
        with patch.object(fetch, "fetch_source", side_effect=self.fake_ok):
            self.run_main("--origin", "不明", "--published", "不明")
        self.assertEqual((self.log()[0]["origin"], self.log()[0]["published"]), ("不明", "不明"))

    def test_log_keeps_the_legacy_shape_without_the_new_options(self):
        with patch.object(fetch, "fetch_source", side_effect=self.fake_ok):
            self.run_main()
        self.assertEqual(sorted(self.log()[0]), ["at", "file", "name", "status", "url"])

    def test_only_the_given_option_is_recorded(self):
        with patch.object(fetch, "fetch_source", side_effect=self.fake_ok):
            self.run_main("--published", "2026")
        row = self.log()[0]
        self.assertEqual(row["published"], "2026")
        self.assertNotIn("origin", row)

    def test_failed_fetch_still_records_the_provenance(self):
        code, out, _ = self.run_main("--origin", "https://example.org/primary", url="file:///etc/passwd")
        self.assertEqual(code, 1)
        self.assertTrue(out.startswith("FAIL\t"))
        self.assertEqual(self.log()[0]["origin"], "https://example.org/primary")

    def test_bad_values_exit_2_before_touching_disk_or_network(self):
        for extra in (["--origin", "javascript:alert(1)"], ["--origin", "file:///etc/passwd"],
                      ["--origin", "https://example.org/\u202e"], ["--origin", "https://example.org/\x00"],
                      ["--published", "2026-13-40"], ["--published", "2026-02-33"]):
            with patch.object(fetch, "fetch_source", side_effect=AssertionError("取得に進んではいけない")) as fs:
                code, out, err = self.run_main(*extra)
            self.assertEqual(code, 2, extra)
            self.assertEqual(out, "", "標準出力は OK/FAIL の1行だけに保つ")
            self.assertIn("引数が不正", err)
            fs.assert_not_called()
            self.assertFalse(self.sources.exists(), "不正な指定で保存先を作らない")

    def test_error_message_does_not_echo_control_characters(self):
        _, _, err = self.run_main("--origin", "https://example.org/\x1b[31m\u202e")
        self.assertNotIn("\x1b", err)
        self.assertNotIn("\u202e", err)


class IngestProvenanceTests(unittest.TestCase):
    BODY = "A short note about wavelengths. " * 5

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.sources = self.root / "topic" / "sources"
        self.sources.mkdir(parents=True)
        self.note = self.root / "note.md"
        self.note.write_text(self.BODY, encoding="utf-8")

    def run_ingest(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = ingest.main([str(self.sources), *argv])
        return code, out.getvalue(), err.getvalue()

    def log(self):
        path = self.sources.parent / "fetch-log.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def test_file_mode_records_origin_and_published(self):
        code, _, _ = self.run_ingest("--file", str(self.note), "--name", "note", "--short-ok",
                                     "--origin", "https://example.org/primary", "--published", "2026-05-01")
        self.assertEqual(code, 0)
        row = self.log()[0]
        self.assertEqual((row["origin"], row["published"], row["via"]), ("https://example.org/primary", "2026-05-01", "user-browser"))

    def test_file_mode_without_the_options_keeps_the_legacy_log_shape(self):
        code, _, _ = self.run_ingest("--file", str(self.note), "--name", "note", "--short-ok")
        self.assertEqual(code, 0)
        # sha256 は保存したファイルの鍵。出典・公開日の欄だけが、指定しないと増えない
        self.assertEqual(sorted(self.log()[0]), ["at", "file", "name", "sha256", "status", "url", "via"])

    def test_bad_cli_values_exit_2_and_save_nothing(self):
        for extra in (["--origin", "javascript:alert(1)"], ["--origin", "file:///etc/passwd"],
                      ["--origin", "https://example.org/\u202e"], ["--published", "2026-13-40"]):
            with self.assertRaises(SystemExit) as cm:
                self.run_ingest("--file", str(self.note), "--name", "note", "--short-ok", *extra)
            self.assertEqual(cm.exception.code, 2, extra)
        self.assertEqual(list(self.sources.iterdir()), [])
        self.assertFalse((self.sources.parent / "fetch-log.jsonl").exists())

    def test_cli_provenance_is_rejected_with_inbox(self):
        # 1つの値を全ファイルに当てると、別の資料に同じ出典を付けてしまう
        inbox = self.root / "inbox"
        inbox.mkdir()
        for extra in (["--origin", "不明"], ["--published", "2026"]):
            with self.assertRaises(SystemExit) as cm:
                self.run_ingest("--inbox", str(inbox), *extra)
            self.assertEqual(cm.exception.code, 2)

    def test_inbox_sidecar_provenance_is_validated_and_recorded(self):
        inbox = self.root / "inbox"
        inbox.mkdir()
        (inbox / "good.md").write_text(self.BODY, encoding="utf-8")
        (inbox / "good.md.meta.json").write_text(json.dumps(
            {"origin": "https://example.org/primary", "published": "2026-05", "short_ok": True}), encoding="utf-8")
        (inbox / "unknown.md").write_text(self.BODY, encoding="utf-8")
        (inbox / "unknown.md.meta.json").write_text(json.dumps(
            {"origin": "不明", "published": "不明", "short_ok": True}), encoding="utf-8")
        (inbox / "plain.md").write_text(self.BODY, encoding="utf-8")
        (inbox / "plain.md.meta.json").write_text(json.dumps({"short_ok": True}), encoding="utf-8")
        code, _, _ = self.run_ingest("--inbox", str(inbox))
        self.assertEqual(code, 0)
        rows = {r["name"]: r for r in self.log()}
        self.assertEqual((rows["good"]["origin"], rows["good"]["published"]), ("https://example.org/primary", "2026-05"))
        self.assertEqual((rows["unknown"]["origin"], rows["unknown"]["published"]), ("不明", "不明"))
        self.assertNotIn("origin", rows["plain"])
        self.assertNotIn("published", rows["plain"])

    def test_inbox_sidecar_with_bad_values_fails_that_file_only(self):
        inbox = self.root / "inbox"
        inbox.mkdir()
        for name, meta in (("a", {"origin": "javascript:alert(1)"}), ("b", {"origin": "https://example.org/\u202e"}),
                           ("c", {"published": "2026-13-40"}), ("d", {"origin": ["https://example.org/"]}),
                           ("e", {"published": 2026})):
            (inbox / f"{name}.md").write_text(self.BODY, encoding="utf-8")
            (inbox / f"{name}.md.meta.json").write_text(json.dumps({**meta, "short_ok": True}), encoding="utf-8")
        (inbox / "ok.md").write_text(self.BODY, encoding="utf-8")
        (inbox / "ok.md.meta.json").write_text(json.dumps({"short_ok": True}), encoding="utf-8")
        code, out, _ = self.run_ingest("--inbox", str(inbox))
        self.assertEqual(code, 1)
        self.assertEqual(sorted(p.name for p in self.sources.iterdir()), ["ok.md"])
        self.assertEqual(out.count("出典・公開日の指定が不正"), 5)
        self.assertNotIn("\u202e", out)

    def test_explicit_argument_wins_over_the_sidecar(self):
        inbox = self.root / "inbox"
        inbox.mkdir()
        src = inbox / "n.md"
        src.write_text(self.BODY, encoding="utf-8")
        (inbox / "n.md.meta.json").write_text(json.dumps({"origin": "https://example.org/sidecar", "short_ok": True}), encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            code = ingest.ingest_file(src, self.sources, allowed_root=inbox.resolve(), origin="https://example.org/arg")
        self.assertEqual(code, 0)
        self.assertEqual(self.log()[0]["origin"], "https://example.org/arg")

    def test_file_mode_reads_the_sidecar_and_cli_wins(self):
        (self.root / "note.md.meta.json").write_text(json.dumps(
            {"origin": "https://example.org/sidecar", "published": "2026-05", "url": "https://blog.example.org/post",
             "name": "from-sidecar", "short_ok": True}), encoding="utf-8")
        # CLI に何も指定しないときは、隣のサイドカーの値で記録される
        code, _, _ = self.run_ingest("--file", str(self.note))
        self.assertEqual(code, 0)
        row = self.log()[0]
        self.assertEqual((row["name"], row["origin"], row["published"], row["url"]),
                         ("from-sidecar", "https://example.org/sidecar", "2026-05", "https://blog.example.org/post"))
        # CLI の指定が優先される（origin・published・name）
        code, _, _ = self.run_ingest("--file", str(self.note), "--name", "from-cli",
                                     "--origin", "https://example.org/cli", "--published", "2026-06-07")
        self.assertEqual(code, 0)
        row = self.log()[-1]
        self.assertEqual((row["name"], row["origin"], row["published"]), ("from-cli", "https://example.org/cli", "2026-06-07"))

    def test_file_mode_sidecar_next_to_the_name_without_extension_is_read(self):
        (self.root / "note.meta.json").write_text(json.dumps(
            {"origin": "不明", "published": "unknown", "short_ok": True}), encoding="utf-8")
        code, _, _ = self.run_ingest("--file", str(self.note), "--name", "note")
        self.assertEqual(code, 0)
        row = self.log()[0]
        self.assertEqual((row["origin"], row["published"]), ("不明", "不明"))

    def test_blank_sidecar_origin_and_published_mean_unspecified(self):
        for blank in ("", "   ", "\u3000"):
            with self.subTest(blank=blank):
                for old in self.sources.parent.glob("fetch-log.jsonl"):
                    old.unlink()
                for old in self.sources.iterdir():
                    old.unlink()
                (self.root / "note.md.meta.json").write_text(json.dumps(
                    {"origin": blank, "published": blank, "short_ok": True}), encoding="utf-8")
                code, out, _ = self.run_ingest("--file", str(self.note), "--name", "note")
                self.assertEqual(code, 0, out)
                row = self.log()[0]
                self.assertNotIn("origin", row)
                self.assertNotIn("published", row)
        # 空欄でも CLI の指定は生かす
        (self.root / "note.md.meta.json").write_text(json.dumps({"origin": "", "short_ok": True}), encoding="utf-8")
        code, _, _ = self.run_ingest("--file", str(self.note), "--name", "note2", "--origin", "https://example.org/cli")
        self.assertEqual(code, 0)
        self.assertEqual(self.log()[-1]["origin"], "https://example.org/cli")

    def test_blank_sidecar_values_are_also_unspecified_in_inbox_mode(self):
        inbox = self.root / "inbox"
        inbox.mkdir()
        (inbox / "a.md").write_text(self.BODY, encoding="utf-8")
        (inbox / "a.md.meta.json").write_text(json.dumps({"origin": "", "published": " ", "short_ok": True}), encoding="utf-8")
        code, out, _ = self.run_ingest("--inbox", str(inbox))
        self.assertEqual(code, 0, out)
        self.assertNotIn("origin", self.log()[0])

    def test_file_mode_broken_or_escaping_sidecar_fails(self):
        (self.root / "note.md.meta.json").write_text("{not json", encoding="utf-8")
        code, out, _ = self.run_ingest("--file", str(self.note), "--name", "note", "--short-ok")
        self.assertEqual(code, 1)
        self.assertIn("メタ情報を読めない", out)
        self.assertEqual(list(self.sources.iterdir()), [])
        # 保存先フォルダの外を指すリンクのサイドカーは、読まずに断る
        (self.root / "note.md.meta.json").unlink()
        outside = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(outside, ignore_errors=True))
        (outside / "evil.json").write_text(json.dumps({"origin": "https://example.org/evil", "short_ok": True}),
                                           encoding="utf-8")
        try:
            (self.root / "note.md.meta.json").symlink_to(outside / "evil.json")
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"Symlinks unavailable: {exc}")
        code, out, _ = self.run_ingest("--file", str(self.note), "--name", "note", "--short-ok")
        self.assertEqual(code, 1)
        self.assertIn("メタ情報を読めない", out)
        self.assertFalse((self.sources.parent / "fetch-log.jsonl").exists())

    def test_file_mode_move_processed_moves_the_sidecar_too(self):
        inbox = self.root / "inbox"
        inbox.mkdir()
        src = inbox / "n.md"
        src.write_text(self.BODY, encoding="utf-8")
        (inbox / "n.md.meta.json").write_text(json.dumps({"origin": "不明", "short_ok": True}), encoding="utf-8")
        code, _, _ = self.run_ingest("--file", str(src), "--move-processed")
        self.assertEqual(code, 0)
        self.assertEqual(sorted(p.name for p in (inbox / "_processed").iterdir()), ["n.md", "n.md.meta.json"])
        self.assertEqual(self.log()[0]["origin"], "不明")


class DigestRouteAndDeadendTests(unittest.TestCase):
    XSS = '<script>alert(1)</script>"><img src=x onerror=alert(1)>'

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.topic = Path(tmp.name) / "sunset"
        (self.topic / "sources").mkdir(parents=True)
        (self.topic / "sources" / "paper.txt").write_text("Blue light scatters more than red light.\n", encoding="utf-8")
        quote = [{"file": "paper.txt", "line": 1, "text": "Blue light scatters more than red light."}]
        lv = {"summary": [{"text": "青が散る。", "quotes": quote}]}
        self.data = {"title": "夕焼け", "question": "なぜ赤いか", "stopped": "論点に原文が付いた",
                     "levels": {"lv1": lv, "lv2": lv, "lv3": lv}}

    def add(self, payload, *flags):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", ["digest.py", "add", str(self.topic), *flags]), \
                patch.object(sys, "stdin", io.StringIO(json.dumps(payload, ensure_ascii=False))), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            return digest.main(), err.getvalue()

    def stored(self):
        path = self.topic / "queries.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def page(self):
        (self.topic / "digest.json").write_text(json.dumps(self.data, ensure_ascii=False), encoding="utf-8")
        with patch.object(sys, "argv", ["digest.py", str(self.topic)]), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(digest.main(), 0)
        return (self.topic / "digest.html").read_text(encoding="utf-8")

    def test_route_and_deadends_are_stored_as_given(self):
        deadends = [{"where": "https://example.org/forum", "query": "red sunset", "note": "ログインの壁"},
                    {"where": "Google Scholar", "query": "", "note": ""}]
        code, _ = self.add([{"query": "red sunset", "round": 1, "route": "r-2", "deadends": deadends, "hits": []}])
        self.assertEqual(code, 0)
        row = self.stored()[0]
        self.assertEqual(row["route"], "r-2")
        self.assertEqual(row["deadends"], deadends)

    def test_records_without_them_keep_the_legacy_shape(self):
        self.assertEqual(self.add([{"query": "q", "hits": []}], "--round", "1")[0], 0)
        self.assertEqual(sorted(self.stored()[0]), ["by", "hits", "method", "query", "round"])

    def test_missing_optional_deadend_fields_are_filled_with_empty_text(self):
        self.add([{"query": "q", "round": 1, "hits": [], "deadends": [{"where": "掲示板"}]}])
        self.assertEqual(self.stored()[0]["deadends"], [{"where": "掲示板", "query": "", "note": ""}])

    def test_blank_route_is_not_stored(self):
        self.add([{"query": "q", "round": 1, "route": "  ", "hits": []}])
        self.assertNotIn("route", self.stored()[0])

    def test_malformed_route_or_deadends_are_rejected_and_nothing_is_saved(self):
        base = {"query": "q", "round": 1, "hits": []}
        bad = [{"route": 3}, {"route": ["r"]}, {"deadends": "forum"}, {"deadends": {"where": "x"}},
               {"deadends": ["forum"]}, {"deadends": [None]}, {"deadends": [{"query": "q"}]},
               {"deadends": [{"where": ""}]}, {"deadends": [{"where": "  "}]}, {"deadends": [{"where": 5}]},
               {"deadends": [{"where": "x", "query": 5}]}, {"deadends": [{"where": "x", "note": ["n"]}]}]
        for extra in bad:
            code, err = self.add([{**base, **extra}])
            self.assertIn(code, (1, 2), extra)
            self.assertIn("足せなかった", err)
            self.assertFalse((self.topic / "queries.jsonl").exists(), extra)

    def test_page_shows_route_and_deadends_escaped(self):
        self.add([{"query": "red sunset", "round": 1, "route": self.XSS, "hits": [],
                   "deadends": [{"where": self.XSS, "query": self.XSS, "note": self.XSS}]}])
        page = self.page()
        self.assertIn("見つからなかった場所（行き止まり）", page)
        self.assertIn("ルート ", page)
        self.assertNotIn("<img src=x onerror", page)
        self.assertNotIn("<script>alert(1)</script>", page)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page)

    def test_page_lists_each_deadend_with_where_and_note(self):
        self.add([{"query": "red sunset", "round": 1, "route": "r-2", "hits": [],
                   "deadends": [{"where": "旧ブログ", "note": "404"}]}])
        page = self.page()
        self.assertIn("旧ブログ", page)
        self.assertIn("404", page)
        self.assertIn("ルート r-2", page)
        self.assertIn("検索語「red sunset」", page)

    def test_page_without_route_or_deadends_has_no_trace_of_them(self):
        self.add([{"query": "q", "round": 1, "hits": []}])
        page = self.page()
        self.assertNotIn("見つからなかった場所", page)
        self.assertNotIn("ルート", page)
        self.assertNotIn("deadends", page)

    def test_build_refuses_hand_written_malformed_records_and_keeps_the_previous_page(self):
        # 壊れた行を飛ばすと、調査の全件と誤認させる。理由を出して前のページを残す（従来の queries.jsonl と同じ扱い）
        (self.topic / "digest.html").write_text("Previous", encoding="utf-8")
        rows = [{"round": 1, "by": "x", "method": "WebSearch", "query": "q", "hits": [], "deadends": ["forum"]}]
        (self.topic / "queries.jsonl").write_text(json.dumps(rows[0]) + "\n", encoding="utf-8")
        (self.topic / "digest.json").write_text(json.dumps(self.data, ensure_ascii=False), encoding="utf-8")
        err = io.StringIO()
        with patch.object(sys, "argv", ["digest.py", str(self.topic)]), contextlib.redirect_stderr(err):
            self.assertEqual(digest.main(), 1)
        self.assertIn("deadends の要素がオブジェクトでない", err.getvalue())
        self.assertEqual((self.topic / "digest.html").read_text(encoding="utf-8"), "Previous")

    def test_renderers_skip_unreadable_route_and_deadends_instead_of_crashing(self):
        # 描く側は、型を通っていない記録を直接渡されても落ちない（読めない行き止まりだけを飛ばす）
        records = [{"round": 1, "by": "x", "method": "WebSearch", "query": "q", "hits": [], "route": 5, "deadends": "forum"},
                   {"round": 1, "by": "x", "method": "WebSearch", "query": "q2", "hits": [],
                    "deadends": [1, {"where": 7}, {"where": "生きている行"}]}]
        html = digest.records_html(records, {})
        self.assertIn("生きている行", html)
        self.assertNotIn("ルート", html)


class OriginDisplayTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.topic = Path(tmp.name) / "topic"
        self.src = self.topic / "sources"
        self.src.mkdir(parents=True)
        (self.src / "a-post.md").write_text("x\n", encoding="utf-8")

    def write_log(self, *rows):
        (self.topic / "fetch-log.jsonl").write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")

    def quote(self, **q):
        q = {"file": "a-post.md", "line": 1, "text": "x", **q}
        return report.quote_html(self.src, q, ["x"], 1)

    def test_safe_origin_passes_only_http_https_and_unknown(self):
        self.assertEqual(report.safe_origin("https://example.org/p?a=1&b=2"), "https://example.org/p?a=1&b=2")
        self.assertEqual(report.safe_origin(" 不明 "), "不明")
        bad = ["javascript:alert(1)", "file:///etc/passwd", "data:text/html,x", "https://", "", "example.org",
               'https://example.org/"><script>', "https://example.org/<x>", "https://u:p@example.org/",
               "https://example.org:99999/", None, 5, ["https://example.org/"]]
        bad += [f"https://example.org/{ch}" for ch in UNSAFE_CHARS.values()]
        for value in bad:
            self.assertEqual(report.safe_origin(value), "", repr(value))

    def test_origin_in_the_quote_is_shown_as_a_safe_link_when_it_differs_from_the_source_page(self):
        page = self.quote(url="https://blog.example.org/post", origin="https://paper.example.org/a?x=1&y=2")
        self.assertIn("一次出典", page)
        self.assertIn('href="https://paper.example.org/a?x=1&amp;y=2"', page)
        self.assertIn('rel="noopener noreferrer"', page)
        self.assertIn("paper.example.org", page)

    def test_origin_equal_to_the_source_page_adds_nothing(self):
        for origin in ("https://blog.example.org/post", "http://www.blog.example.org/post/",
                       "https://blog.example.org/post#section"):
            page = self.quote(url="https://blog.example.org/post", origin=origin)
            self.assertNotIn("一次出典", page, origin)
            self.assertNotIn('class="origin"', page)

    def test_unknown_origin_is_shown_as_unknown(self):
        page = self.quote(url="https://blog.example.org/post", origin="不明")
        self.assertIn("一次出典: 不明", page)

    def test_unsafe_origin_is_not_shown_or_linked(self):
        for origin in ("javascript:alert(1)", "file:///etc/passwd", 'https://example.org/"><script>alert(1)</script>',
                       "https://example.org/\u202e", "https://u:p@example.org/", 7, None, ""):
            page = self.quote(url="https://blog.example.org/post", origin=origin)
            self.assertNotIn("一次出典", page, repr(origin))
            self.assertNotIn("javascript:", page)
            self.assertNotIn("<script>alert(1)", page)

    def test_without_any_origin_the_quote_html_is_unchanged(self):
        self.write_log({"url": "https://blog.example.org/post", "name": "a-post", "status": "OK", "file": "a-post.md"})
        page = self.quote()
        self.assertNotIn("一次出典", page)
        self.assertNotIn('class="origin"', page)

    def test_origin_recorded_in_the_fetch_log_is_used_when_it_differs_from_the_url(self):
        self.write_log({"url": "https://blog.example.org/post", "name": "a-post", "status": "OK", "file": "a-post.md",
                        "origin": "https://paper.example.org/a", "published": "2026-05"})
        page = self.quote()
        self.assertIn("一次出典", page)
        self.assertIn('href="https://paper.example.org/a"', page)
        self.assertIn('href="https://blog.example.org/post"', page, "元のページのリンクは従来どおり残す")

    def test_origin_recorded_equal_to_the_url_adds_nothing(self):
        self.write_log({"url": "https://blog.example.org/post", "name": "a-post", "status": "OK", "file": "a-post.md",
                        "origin": "https://blog.example.org/post"})
        self.assertNotIn("一次出典", self.quote())

    def test_origin_is_found_even_when_the_log_row_has_no_url(self):
        # 元の URL が不明だった取り込み（ingest.py）でも、出典は記録に残る
        self.write_log({"url": "", "name": "a-post", "status": "OK", "file": "a-post.md", "via": "user-browser",
                        "origin": "https://paper.example.org/a"})
        self.assertIn("一次出典", self.quote())

    def test_unknown_origin_in_the_log_is_shown(self):
        self.write_log({"url": "https://blog.example.org/post", "name": "a-post", "status": "OK", "file": "a-post.md",
                        "origin": "不明"})
        self.assertIn("一次出典: 不明", self.quote())

    def test_unsafe_origin_in_a_hand_edited_log_is_not_shown(self):
        self.write_log({"url": "https://blog.example.org/post", "name": "a-post", "status": "OK", "file": "a-post.md",
                        "origin": "javascript:alert(1)"})
        page = self.quote()
        self.assertNotIn("一次出典", page)
        self.assertNotIn("javascript:", page)

    def test_quote_origin_wins_over_the_log(self):
        self.write_log({"url": "https://blog.example.org/post", "name": "a-post", "status": "OK", "file": "a-post.md",
                        "origin": "https://paper.example.org/from-log"})
        page = self.quote(origin="不明")
        self.assertIn("一次出典: 不明", page)
        self.assertNotIn("from-log", page)

    def test_failed_fetch_rows_are_not_used(self):
        self.write_log({"url": "https://blog.example.org/post", "name": "a-post", "status": "FAIL", "reason": "403",
                        "origin": "https://paper.example.org/a"})
        self.assertNotIn("一次出典", self.quote())

    def test_fetch_log_exposes_origin_and_published(self):
        self.write_log({"url": "https://blog.example.org/post", "name": "a-post", "status": "OK", "file": "a-post.md",
                        "origin": "https://paper.example.org/a", "published": "2026-05"})
        self.assertEqual(report.source_provenance(self.src, "a-post.md"),
                         {"origin": "https://paper.example.org/a", "published": "2026-05"})
        self.assertEqual(report.source_provenance(self.src, "a-post.txt"),
                         {"origin": "https://paper.example.org/a", "published": "2026-05"}, "拡張子だけ違う文字起こしも同じ原文")
        self.assertEqual(report.source_provenance(self.src, "other.md"), {})

    def test_missing_log_gives_no_provenance(self):
        self.assertEqual(report.source_provenance(self.src, "a-post.md"), {})

    def test_newer_ok_row_without_origin_clears_the_stale_origin(self):
        # 二次資料として origin つきで取得 → 一次資料を --origin なしで取り直したら、古い一次出典は残さない
        self.write_log(
            {"url": "https://blog.example.org/post", "name": "a-post", "status": "OK", "file": "a-post.md",
             "origin": "https://paper.example.org/old", "published": "2026-01"},
            {"url": "https://paper.example.org/old", "name": "a-post", "status": "OK", "file": "a-post.md"})
        self.assertEqual(report.source_provenance(self.src, "a-post.md"), {})
        self.assertNotIn("一次出典", self.quote())

    def test_failed_row_after_an_origin_row_keeps_the_origin(self):
        self.write_log(
            {"url": "https://blog.example.org/post", "name": "a-post", "status": "OK", "file": "a-post.md",
             "origin": "https://paper.example.org/a"},
            {"url": "https://blog.example.org/post", "name": "a-post", "status": "FAIL", "reason": "403"})
        self.assertEqual(report.source_provenance(self.src, "a-post.md"), {"origin": "https://paper.example.org/a"})

    def test_newer_origin_row_replaces_the_older_one(self):
        self.write_log(
            {"url": "https://blog.example.org/post", "name": "a-post", "status": "OK", "file": "a-post.md",
             "origin": "https://paper.example.org/old", "published": "2026-01"},
            {"url": "https://blog.example.org/post", "name": "a-post", "status": "OK", "file": "a-post.md",
             "origin": "https://paper.example.org/new"})
        self.assertEqual(report.source_provenance(self.src, "a-post.md"), {"origin": "https://paper.example.org/new"})

    def test_origin_check_matches_fetch_check_origin(self):
        # 大文字のスキーム・ポートつきは通し、資格情報・範囲外のポートは通さない（記録側 fetch.check_origin と同じ判定）
        for value in ("HTTPS://Example.ORG/x", "Http://example.org:8443/x", "https://example.org:443/x"):
            self.assertEqual(report.safe_origin(value), value, value)
            self.assertEqual(fetch.check_origin(value), value, value)
        for value in ("https://user:pw@example.org/x", "HTTPS://user@example.org/x", "https://:pw@example.org/",
                      "https://example.org:99999/x", "HTTPS://example.org:0x50/", "ftp://example.org/"):
            self.assertEqual(report.safe_origin(value), "", value)
            with self.assertRaises(ValueError, msg=value):
                fetch.check_origin(value)

    def test_uppercase_scheme_origin_is_shown_as_a_link(self):
        page = self.quote(url="https://blog.example.org/post", origin="HTTPS://paper.example.org/a")
        self.assertIn("一次出典", page)
        self.assertIn('href="HTTPS://paper.example.org/a"', page)
        creds = self.quote(url="https://blog.example.org/post", origin="HTTPS://user:pw@paper.example.org/a")
        self.assertNotIn("一次出典", creds)
        self.assertNotIn("user:pw", creds)

    def test_origin_on_a_different_port_is_a_different_page(self):
        # 同じホスト・パスでもポートが違えば別のサーバー。元のページと同じとして一次出典を隠さない
        page = self.quote(url="https://blog.example.org/post", origin="https://blog.example.org:8443/post")
        self.assertIn("一次出典", page)
        self.assertIn("8443", page)
        for same in ("https://blog.example.org:443/post", "http://blog.example.org:80/post", "http://blog.example.org/post"):
            self.assertNotIn("一次出典", self.quote(url="https://blog.example.org/post", origin=same), same)
        self.assertTrue(report._same_page("https://a.example.org:8443/x", "http://a.example.org:8443/x/"))
        self.assertFalse(report._same_page("https://a.example.org:8443/x", "https://a.example.org:9443/x"))
        self.assertFalse(report._same_page("https://a.example.org:99999/x", "https://a.example.org/x"))

    def test_digest_page_shows_the_origin_under_a_cited_sentence(self):
        self.write_log({"url": "https://blog.example.org/post", "name": "a-post", "status": "OK", "file": "a-post.md",
                        "origin": "https://paper.example.org/a"})
        quote = [{"file": "a-post.md", "line": 1, "text": "x"}]
        lv = {"summary": [{"text": "文。", "quotes": quote}]}
        data = {"title": "T", "question": "Q", "stopped": "S", "levels": {"lv1": lv, "lv2": lv, "lv3": lv}}
        (self.topic / "digest.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        with patch.object(sys, "argv", ["digest.py", str(self.topic)]), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(digest.main(), 0)
        self.assertIn("一次出典", (self.topic / "digest.html").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
