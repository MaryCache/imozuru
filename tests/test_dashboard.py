"""履歴のページ（dashboard.py）の数え方と、記録の無い調査の扱いを検査する。"""

import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/imozuru/scripts"
spec = importlib.util.spec_from_file_location("dash", SCRIPTS / "dashboard.py")
dash = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dash)

# Windows でシンボリックリンクを作る権限が無いときのエラー番号と、フォルダ名に使えない文字を含むときのエラー番号
WINERROR_PRIVILEGE_NOT_HELD = 1314
WINERROR_INVALID_NAME = 123


def symlink_or_skip(test, link, target, **kwargs):
    """シンボリックリンクを作る。作れない環境（管理者でない Windows など）では、その試験を飛ばす。"""
    try:
        link.symlink_to(target, **kwargs)
    except NotImplementedError as exc:
        test.skipTest(f"Symlinks unavailable: {exc}")
    except OSError as exc:
        # 飛ばすのは権限が無いとき（WinError 1314）だけ。ほかの失敗は試験の準備の誤りなので落とす
        if getattr(exc, "winerror", None) != WINERROR_PRIVILEGE_NOT_HELD:
            raise
        test.skipTest(f"Symlinks unavailable: {exc}")


RUNS = """| 日付 | 話題 | 型 | 回した人 | 調査を区切った理由 | 周 | 原文 | 感覚と合った？ |
|---|---|---|---|---|---|---|---|
| 2026-10-09 | 古い形（old-topic） | 掘り | エージェント | 論点の被覆 | 2 | 3 | 「いいね」 |
| 2026-10-20 | new-topic | 掘り | 論点6/6に原文 | 2 | 4 | 未 |
| 2026-10-21 | new-topic | 見張り | 1回目の check | — | 新着9 | 未 |
"""


class DashboardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        t = self.root / "new-topic"
        (t / "sources").mkdir(parents=True)
        for name in ("a.pdf", "a.txt", "b.md"):
            (t / "sources" / name).write_text("x", encoding="utf-8")
        (t / "map.md").write_text(
            "# map: new-topic\n\n問い: 夕焼けはなぜ赤いか\n\n## 調査の論点\n- [x] 仕組み\n- [ ] 原典\n\n"
            "## 原文（sources/）\n| 資料 | ファイル | 元の URL | 周 |\n|---|---|---|---|\n"
            "| A | a.pdf | https://www.example.test/a.pdf | 1周 |\n| B | b.md | https://blog.example.test/b | 1周 |\n",
            encoding="utf-8")
        (t / "log.md").write_text("# log\n\n## 0周目（2026-10-20）\n\n## 1周目\n\n## 2周目\n", encoding="utf-8")
        (t / "digest.html").write_text("<p>x</p>", encoding="utf-8")
        (self.root / "empty-topic").mkdir()
        self.runs_file = self.root / "runs.md"
        self.runs_file.write_text(RUNS, encoding="utf-8")

    def collect(self):
        return {t["slug"]: t for t in dash.collect(self.root, dash.load_runs(self.runs_file))}

    def request(self, path="/?k=kk", headers=None, handler=None):
        import io
        from types import SimpleNamespace

        class Request:
            def __init__(self, data):
                self.data = data
                self.output = bytearray()

            def makefile(self, *a):
                return io.BytesIO(self.data)

            def sendall(self, data):
                self.output.extend(data)

        headers = {"Host": "127.0.0.1:8765", **(headers or {})}
        data = f"GET {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers.items()) + "\r\n"
        request = Request(data.encode("latin-1"))
        handler = handler or dash.make_handler(self.root, [], "kk")
        handler(request, ("127.0.0.1", 1), SimpleNamespace(server_port=8765))
        head, _, body = bytes(request.output).partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        return int(lines[0].split()[1]), dict(line.split(": ", 1) for line in lines[1:]), body

    def test_malformed_source_urls_still_render_and_serve(self):
        (self.root / "new-topic" / "map.md").write_text(
            "問い: 空\n\n## 原文\n| A | https://example.com＃frag |\n"
            "| B | https://[x |\n| C | https://example.com：443 |\n| D | https://good.test/a |\n",
            encoding="utf-8")
        self.assertEqual(self.collect()["new-topic"]["hosts"], ["good.test"])
        self.assertIn("<!doctype html>", dash.render(list(self.collect().values()), self.root))
        self.assertEqual(self.request()[0], 200)

    def test_symlinked_topics_and_documents_are_not_collected_served_or_bundled(self):
        import contextlib, io
        with tempfile.TemporaryDirectory() as tmp:
            outside = Path(tmp)
            (outside / "map.md").write_text("問い: 外部の秘密\n", encoding="utf-8")
            symlink_or_skip(self, self.root / "linked-topic", outside, target_is_directory=True)
            topics = dash.collect(self.root, [])
            self.assertNotIn("linked-topic", [t["slug"] for t in topics])
            self.assertEqual(self.request("/linked-topic/map.md?k=kk")[0], 404)
            for name in ("map.md", "log.md", "digest.html", "report.html", "queries.jsonl", "digest.json"):
                path = self.root / "new-topic" / name
                path.unlink(missing_ok=True)
                symlink_or_skip(self, path, outside / "map.md")
            topics = dash.collect(self.root, [])
            topic = next(t for t in topics if t["slug"] == "new-topic")
            self.assertEqual(topic["question"], "")
            self.assertEqual(topic["date"], "")
            self.assertEqual(topic["docs"], [])
            for name in ("map.md", "log.md", "digest.html", "report.html"):
                self.assertEqual(self.request(f"/new-topic/{name}?k=kk")[0], 404)
            dest = outside / "bundle"
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(dash.write_bundle(topics, self.root, dest), 0)
            self.assertFalse((dest / "linked-topic").exists())
            self.assertFalse((dest / "new-topic").exists())
            self.assertNotIn("外部の秘密", (dest / "index.html").read_text(encoding="utf-8"))

    def test_bundle_rejects_destination_symlinks_before_writing(self):
        import contextlib, io
        (self.root / "new-topic" / "report.html").write_text("<p>x</p>", encoding="utf-8")
        for relative in ("index.html", "new-topic", "new-topic/map.md", "new-topic/log.md",
                         "new-topic/digest.html", "new-topic/report.html", dash.ICON.name, "."):
            with self.subTest(relative=relative), tempfile.TemporaryDirectory() as tmp:
                outside = Path(tmp) / "outside"
                outside.mkdir()
                marker = outside / "secret"
                marker.write_text("変えない", encoding="utf-8")
                dest = Path(tmp) / "bundle"
                target = dest / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                symlink_or_skip(self, target, outside if relative in (".", "new-topic") else marker)
                topics = dash.collect(self.root, [])
                with self.assertRaisesRegex(ValueError, "シンボリックリンク"):
                    dash.write_bundle(topics, self.root, dest)
                self.assertEqual(marker.read_text(encoding="utf-8"), "変えない")
                self.assertEqual(list(outside.iterdir()), [marker])
                if relative != "index.html":
                    self.assertFalse((dest / "index.html").exists())
                err = io.StringIO()
                with patch("sys.argv", ["dashboard.py", str(self.root), "--bundle", str(dest)]), contextlib.redirect_stderr(err):
                    self.assertEqual(dash.main(), 2)
                self.assertIn("シンボリックリンク", err.getvalue())

    def test_index_write_ignores_old_temp_symlink_and_cleans_up_on_error(self):
        import contextlib, io
        with tempfile.TemporaryDirectory() as tmp:
            outside = Path(tmp) / "secret"
            outside.write_text("変えない", encoding="utf-8")
            old_tmp = self.root / ".index.html.tmp"
            symlink_or_skip(self, old_tmp, outside)
            with patch("sys.argv", ["dashboard.py", str(self.root)]), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(dash.main(), 0)
            index = self.root / "index.html"
            page = index.read_text(encoding="utf-8")
            self.assertEqual(page, dash.render(dash.collect(self.root, []), self.root))
            self.assertEqual(outside.read_text(encoding="utf-8"), "変えない")
            with patch("sys.argv", ["dashboard.py", str(self.root)]), patch.object(dash.os, "replace", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    dash.main()
            self.assertEqual(index.read_text(encoding="utf-8"), page)
            self.assertEqual(list(self.root.glob(".index.html*.tmp")), [old_tmp])

    def test_non_ascii_query_and_cookie_fail_authentication(self):
        self.assertEqual(self.request("/?k=%C3%A9")[0], 403)
        self.assertEqual(self.request("/", {"Cookie": "imozuru=é"})[0], 403)
        status, headers, _ = self.request()
        self.assertEqual(status, 200)
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertEqual(self.request("/", {"Cookie": "imozuru=kk"})[0], 200)

    def test_logging_without_path_does_not_crash_or_log_token(self):
        import contextlib, io
        handler = dash.make_handler(self.root, [], "kk")
        request = handler.__new__(handler)
        with contextlib.redirect_stderr(io.StringIO()) as err:
            request.log_message("bad request")
            request.path = "/?k=secret"
            request.log_message("request", "GET", "403")
        self.assertNotIn("secret", err.getvalue())

    def test_short_serve_tokens_are_rejected_before_server_startup(self):
        import contextlib, io
        for token in ("", "short", "x" * 15):
            with self.subTest(token=token), patch.dict("os.environ", {"IMOZURU_SERVE_TOKEN": token}):
                with patch("http.server.ThreadingHTTPServer") as server, contextlib.redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(dash.serve(self.root, [], 8765), 2)
                server.assert_not_called()
                self.assertIn("IMOZURU_SERVE_TOKEN は16文字以上にしてください", err.getvalue())

    def test_generated_and_long_serve_tokens_work(self):
        import contextlib, io, os
        for token in (None, "x" * 16):
            with self.subTest(token=token), patch.dict("os.environ"):
                os.environ.pop("IMOZURU_SERVE_TOKEN", None)
                if token is not None:
                    os.environ["IMOZURU_SERVE_TOKEN"] = token
                with patch("http.server.ThreadingHTTPServer") as server, contextlib.redirect_stdout(io.StringIO()) as out:
                    server.return_value.serve_forever.side_effect = KeyboardInterrupt
                    self.assertEqual(dash.serve(self.root, [], 8765), 0)
                given = out.getvalue().split("?k=", 1)[1].splitlines()[0]
                self.assertGreaterEqual(len(given), 16)
                self.assertEqual(self.request(f"/?k={given}", handler=server.call_args.args[1])[0], 200)

    def test_host_allowlist_runs_before_token_check(self):
        with patch.dict("os.environ", {"IMOZURU_SERVE_HOSTS": " Custom.Example.com , Fixed.Example.com:9443, "}):
            handler = dash.make_handler(self.root, [], "kk")
        for host in ("127.0.0.1:8765", "localhost:8765", "something.tail0a1b2c.ts.net",
                     "SOMETHING.tail0a1b2c.TS.NET:443", "custom.example.com", "CUSTOM.EXAMPLE.COM:9443",
                     "fixed.example.com:9443"):
            with self.subTest(host=host):
                self.assertEqual(self.request(headers={"Host": host}, handler=handler)[0], 200)
        for host in ("evil.example.com:8765", "something.ts.net.evil.com", "127.0.0.1:9999",
                     "localhost", "fixed.example.com:443", "something.ts.net:bad", ""):
            with self.subTest(host=host):
                status, _, body = self.request(headers={"Host": host}, handler=handler)
                self.assertEqual(status, 403)
                self.assertIn("Host", body.decode())
        status, _, body = self.request("/?k=wrong", {"Host": "localhost:8765"}, handler)
        self.assertEqual(status, 403)
        self.assertIn("合言葉", body.decode())
        status, _, body = self.request("/?k=%C3%A9", {"Host": "evil.example.com:8765"}, handler)
        self.assertEqual(status, 403)
        self.assertIn("Host", body.decode())

    def test_unsafe_slugs_cannot_enter_current_item_css(self):
        import re
        for slug in ('bad"].on{color:red}', "<style>", "bad\\slug", "bad name"):
            # Windows ではフォルダ名に " や < を使えず、\ は区切りになる。その OS で作れない名前の調査は
            # 現れようがないので作らずに進む（\ を区切りとして作ると、安全な名前の bad ができてしまう）
            if os.sep in slug or (os.altsep and os.altsep in slug):
                continue
            try:
                (self.root / slug).mkdir()
            except OSError as exc:
                if getattr(exc, "winerror", None) != WINERROR_INVALID_NAME:
                    raise
                continue
        topics = dash.collect(self.root, [])
        self.assertEqual({t["slug"] for t in topics}, {"new-topic", "empty-topic"})
        malicious = 'x</style><script>alert(1)</script>"'
        page = dash.render(topics + [{**topics[0], "slug": malicious}], self.root)
        styles = "".join(re.findall(r"<style>(.*?)</style>", page, re.S))
        self.assertNotIn(malicious, page)
        self.assertNotIn("</style>", styles)
        self.assertNotIn("alert(1)", styles)
        self.assertNotIn('<script>alert(1)</script>', page)
        self.assertIn(dash.esc(malicious), page)

    def test_percent_encoded_japanese_documents_and_traversal(self):
        from urllib.parse import quote
        topic = self.root / "夕焼け"
        topic.mkdir()
        (topic / "map.md").write_text("問い: 赤い空\n", encoding="utf-8")
        self.assertIn("夕焼け", self.collect())
        status, _, body = self.request(f"/{quote(topic.name)}/map.md?k=kk")
        self.assertEqual(status, 200)
        self.assertIn("赤い空", body.decode())
        for path in ("/..%2Fnew-topic/map.md", "/%2e%2e/new-topic/map.md",
                     f"/{quote(topic.name)}/..%2Fnew-topic/map.md", "/%252e%252e/map.md"):
            with self.subTest(path=path):
                self.assertEqual(self.request(path + "?k=kk")[0], 404)

    def test_counts_rounds_sources_and_hosts(self):
        t = self.collect()["new-topic"]
        self.assertEqual(t["rounds"], 2)          # 0周目は数えない
        self.assertEqual(t["sources"], 2)         # a.pdf と a.txt は1本
        self.assertEqual(sorted(t["hosts"]), ["blog.example.test", "example.test"])
        self.assertEqual(t["claims"], [("仕組み", "根拠あり"), ("原典", "未確認")])
        self.assertEqual(t["date"], "2026-10-20")

    def test_ledger_row_without_runner_column_and_watch_rows(self):
        t = self.collect()["new-topic"]
        # 「回した人」の列が無い行も列をずらさずに読み、見張りの行より掘った行を使う
        self.assertEqual(t["run"]["周"], "2")
        self.assertEqual(t["reason_class"], "論点充足")

    def test_same_day_topics_are_newest_first(self):
        """同じ日の調査は、始めた時刻（最初に保存した原文）の新しい順。slug の順には引きずられない。"""
        base = 1_800_000_000
        for slug, hour, has_sources in (("a-late", 20, True), ("z-early", 9, True), ("m-noon", 12, False)):
            t = self.root / slug
            (t / "sources").mkdir(parents=True)
            (t / "log.md").write_text("# log\n\n## 0周目（2026-10-28）\n", encoding="utf-8")
            (t / "map.md").write_text("# map\n", encoding="utf-8")
            later = base + 23 * 3600  # map.md と log.md は調べるあいだ書き足すので、始めた時刻より後になる
            os.utime(t / "log.md", (later, later))
            os.utime(t / "map.md", (base + hour * 3600, base + hour * 3600) if not has_sources else (later, later))
            if has_sources:
                for i, name in enumerate(("first.md", "second.md")):
                    (t / "sources" / name).write_text("x", encoding="utf-8")
                    stamp = base + hour * 3600 + i * 600
                    os.utime(t / "sources" / name, (stamp, stamp))
        order = [t["slug"] for t in dash.collect(self.root, []) if t["date"] == "2026-10-28"]
        self.assertEqual(order, ["a-late", "m-noon", "z-early"])
        # clone やコピーはファイルの時刻を新しくする。取得の記録に時刻があれば、早いほうの記録の時刻で並ぶ
        for name in ("first.md", "second.md"):
            os.utime(self.root / "z-early" / "sources" / name, (base + 30 * 3600, base + 30 * 3600))
        order = [t["slug"] for t in dash.collect(self.root, []) if t["date"] == "2026-10-28"]
        self.assertEqual(order[0], "z-early")  # ファイルの時刻だけなら一番上に来る
        # base は 2027-01-15T08:00Z。記録の時刻は base+9時間＝元どおり一番下
        (self.root / "z-early" / "fetch-log.jsonl").write_text(
            '{"status": "OK", "at": "2027-01-15T17:00:00+00:00"}\n["not a row"]\n'
            '{"status": "FAIL", "at": "broken"}\n', encoding="utf-8")
        order = [t["slug"] for t in dash.collect(self.root, []) if t["date"] == "2026-10-28"]
        self.assertEqual(order, ["a-late", "m-noon", "z-early"])

    def test_topic_without_records_is_marked_not_zero(self):
        t = self.collect()["empty-topic"]
        self.assertIsNone(t["rounds"])
        self.assertIsNone(t["searches"])
        self.assertEqual(t["reason_class"], "記録欠落")
        page = dash.render(list(self.collect().values()), self.root)
        self.assertIn("記録なし", page)

    def test_reason_classes(self):
        self.assertEqual(dash.classify("約束で打ち切り（壁が多い）"), "期限到達")
        self.assertEqual(dash.classify("2周で区切った（要の原典5本が出版社のボット対策で取れない）"), "取得不可")
        self.assertEqual(dash.classify("1周目まで（論点3/5に原文）"), "一部充足")
        self.assertEqual(dash.classify("論点6/6に原文（道具の比較は一部だけ）"), "論点充足")

    def test_page_escapes_text_and_runs_only_the_hashed_script(self):
        import base64
        import hashlib
        (self.root / "new-topic" / "map.md").write_text("問い: <script>alert(1)</script>\n", encoding="utf-8")
        page = dash.render(list(self.collect().values()), self.root)
        self.assertNotIn("<script>alert", page)
        body = page.split("</head>", 1)[1]
        # 動くのは一覧の開閉（SIDE_JS）と、入れる・送る・PDF（FEATURE_JS）の2つだけで、どちらも中身のハッシュで許したもの
        self.assertEqual(body.count("<script"), 2)
        hashes = []
        for js in (dash.SIDE_JS, dash.FEATURE_JS):
            self.assertIn(f"<script>{js}</script>", body)
            hashes.append("'sha256-" + base64.b64encode(hashlib.sha256(js.encode()).digest()).decode() + "'")
        self.assertIn("script-src " + " ".join(hashes) + ";", page)
        self.assertIn("default-src 'none'", page)

    def test_explanations_live_on_the_guide_section(self):
        topics = list(self.collect().values())
        page = dash.render(topics, self.root)
        home = dash.home_html(topics)
        # ホームには数え方や分類の規則を書かず、同じページの説明の節へのリンクだけを置く
        self.assertNotIn("自動分類", home)
        self.assertNotIn("新しい順", page.split('id="guide"')[0])
        self.assertIn('href="#guide"', page)
        guide = page.split('id="guide"', 1)[1]
        for label, _ in dash.REASON_RULES:
            self.assertIn(label, guide)

    def test_bundle_copies_documents_but_not_sources(self):
        import contextlib, io
        dest = self.root.parent / (self.root.name + "-bundle")
        self.addCleanup(lambda: __import__("shutil").rmtree(dest, ignore_errors=True))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(dash.write_bundle(dash.collect(self.root, []), self.root, dest), 0)
        self.assertTrue((dest / "index.html").is_file())
        self.assertTrue((dest / "new-topic" / "map.md").is_file())
        self.assertFalse((dest / "new-topic" / "sources").exists())
        # 束を調査の置き場の中に作ると、次の走査で束が調査の1件に見える
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(dash.write_bundle([], self.root, self.root / "b"), 2)

    def test_serve_returns_only_listed_documents(self):
        import threading, urllib.error, urllib.request
        from http.server import ThreadingHTTPServer
        (self.root / "new-topic" / "sources").mkdir(exist_ok=True)
        (self.root / "new-topic" / "sources" / "a.md").write_text("原文", encoding="utf-8")
        server = ThreadingHTTPServer(("127.0.0.1", 0), dash.make_handler(self.root, [], "kk"))
        server.RequestHandlerClass.log_message = lambda *a: None
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"

        def status(path):
            try:
                return urllib.request.urlopen(base + path).status
            except urllib.error.HTTPError as e:
                return e.code
        self.assertEqual(status("/"), 403)
        self.assertEqual(status("/?k=kk"), 200)
        self.assertEqual(status("/new-topic/map.md?k=kk"), 200)
        page = urllib.request.urlopen(base + "/new-topic/map.md?k=kk").read().decode()
        self.assertIn('class="imz-hud" href="../index.html#t-new-topic"', page)
        for bad in ("/new-topic/sources/a.md", "/new-topic/../new-topic/map.md", "/../etc/passwd", "/new-topic/x.md"):
            self.assertEqual(status(bad + "?k=kk"), 404, bad)
        # ホーム画面のアイコンだけは合言葉なしで返す（iPhone は cookie を送らないことがある）。ほかは合言葉が要るまま
        self.assertEqual(status("/apple-touch-icon.png"), 200)
        self.assertEqual(status("/new-topic/map.md"), 403)
        self.assertIn('rel="apple-touch-icon" href="apple-touch-icon.png"', urllib.request.urlopen(base + "/?k=kk").read().decode())

    def test_totals_are_the_first_plate_not_the_header(self):
        page = dash.render(dash.collect(self.root, []), self.root)
        header = page[page.index("<header>"):page.index("</header>")]
        self.assertNotIn("原文", header)
        home = page[page.index('<section class="home">'):]
        self.assertTrue(home.split(">", 1)[1].lstrip().startswith('<div class="card tally"><h1 class="plate-name">'))

    def test_search_index_takes_words_from_map_and_escapes_them(self):
        (self.root / "new-topic" / "map.md").write_text(
            "問い: 夕焼け\n\n## 用語\n- Rayleigh 散乱（\"短い\" <波長>）— a.md:3\n- 薄明 — b.md\n\n"
            "## 人\n- Strutt（レイリー卿）— c.md\n\n## 場（学会・雑誌）\n- AMS — https://ams.example.test\n",
            encoding="utf-8")
        topics = dash.collect(self.root, [])
        info = next(t for t in topics if t["slug"] == "new-topic")
        self.assertEqual(info["words"], [("用語", 'Rayleigh 散乱（"短い" <波長>）'), ("用語", "薄明"),
                                         ("人", "Strutt（レイリー卿）"), ("媒体", "AMS")])
        page = dash.render(topics, self.root)
        self.assertNotIn("<波長>", page)
        self.assertIn("&lt;波長&gt;", page)
        self.assertIn('data-s="new-topic 夕焼け', page)

    def test_reading_line_goes_to_the_search_index(self):
        (self.root / "new-topic" / "map.md").write_text(
            "問い: 夕焼けはなぜ赤いか\n読み: ゆうやけ なぜ あかい\n", encoding="utf-8")
        topics = dash.collect(self.root, [])
        self.assertEqual(next(t for t in topics if t["slug"] == "new-topic")["reading"], "ゆうやけ なぜ あかい")
        self.assertIn('data-r="ゆうやけ なぜ あかい"', dash.render(topics, self.root))

    def test_short_title_heads_the_list_and_the_question_stays_in_full(self):
        (self.root / "new-topic" / "map.md").write_text(
            "問い: 夕方の空が赤く見えるのは、光のどんな性質によるのか\n題: 夕焼けはなぜ赤いか\n", encoding="utf-8")
        page = dash.render(dash.collect(self.root, []), self.root)
        self.assertIn('<span class="q">夕焼けはなぜ赤いか</span>', page)
        self.assertIn("<h2>夕焼けはなぜ赤いか</h2>", page)
        self.assertIn('<p class="question">夕方の空が赤く見えるのは、光のどんな性質によるのか</p>', page)

    def test_sidebar_has_search_and_both_pagers(self):
        page = dash.render(dash.collect(self.root, []), self.root)
        self.assertIn('id="find"', page)
        self.assertIn('class="pager sp"', page.split("</header>")[0])
        self.assertIn('class="pager pc"', page.split('<div class="side"')[1])

    def test_markdown_preview_escapes_and_links_only_http(self):
        import skin
        out = skin.md_html("# 題 <b>\n\n- [x] 済み\n- [ ] まだ <script>alert(1)</script>\n\n"
                           "| 列 | 値 |\n|---|---|\n| a | [x](javascript:alert(1)) |\n\n"
                           "見る https://example.test/a?b=1&c=2 と [論文](https://example.test/p)\n\n```\n<i>そのまま</i>\n```\n")
        self.assertIn("<h1>題 &lt;b&gt;</h1>", out)
        self.assertNotIn("<script>", out)
        self.assertNotIn('href="javascript', out)
        self.assertIn('<a href="https://example.test/p" target="_blank" rel="noopener noreferrer">論文</a>', out)
        self.assertIn('href="https://example.test/a?b=1&amp;c=2"', out)
        self.assertIn('class="box on"', out)
        self.assertIn("<table>", out)
        self.assertIn("&lt;i&gt;そのまま&lt;/i&gt;", out)
        # 字下げした項目は、直前の項目の中の入れ子の箇条書きになる
        self.assertIn("<ul><li>親<ul><li>子</li></ul></li><li>次</li></ul>", skin.md_html("- 親\n  - 子\n- 次"))
        page = dash.with_back("map.md", "# 地図\n- 項目".encode(), "new-topic").decode()
        self.assertIn('<article class="sheet md"><h1>地図</h1>', page)
        self.assertIn('class="imz-hud"', page)

    def test_pages_carry_favicon_and_quotes_name_their_language(self):
        import report
        import skin
        page = dash.render(dash.collect(self.root, []), self.root)
        doc = dash.with_back("map.md", "# 地図".encode(), "new-topic").decode()
        for p in (page, doc):
            self.assertIn('<html lang="ja">', p)
            self.assertIn('name="format-detection" content="telephone=no"', p)
            self.assertEqual('rel="icon" type="image/png" href="data:image/png;base64,' in p,
                             (skin.ASSETS / "favicon.png").is_file())
        en = report.quote_html(self.root, {"file": "a.txt", "line": 1, "text": "Rayleigh scattering"}, ["Rayleigh scattering"], 1)
        self.assertIn('<blockquote lang="en">', en)
        self.assertIn('<pre lang="en">', en)
        ja = report.quote_html(self.root, {"file": "a.txt", "line": 1, "text": "空が青い"}, ["空が青い"], 1)
        self.assertIn("<blockquote>", ja)

    def test_ledger_note_only_when_numbers_differ(self):
        t = self.collect()["new-topic"]
        t["run"] = {**t["run"], "周": "2周", "原文": "原文5本", "感覚と合った？": "「いいね」"}
        out = dash.topic_html(t)
        self.assertNotIn("台帳 2周", out)
        self.assertIn("台帳 原文5本", out)
        self.assertIn("<dt>ユーザーの反応</dt>", out)

    def test_guide_shows_screens_with_numbered_legend(self):
        guide = dash.guide_html(list(self.collect().values()))
        have = all(dash.LOGO.with_name(f"guide-{d}-{k}.webp").is_file() for d in ("sp", "pc") for k, _, _ in dash.GUIDE_SCREENS)
        # 図があれば図と番号の説明、無ければ文字の3行で画面の見方を書く。どちらでも「ホーム」の説明は出る
        self.assertEqual('<img src="data:image/webp;base64,' in guide, have)
        self.assertIn("ホーム", guide)
        if have:
            self.assertIn('<span class="n">9</span>', guide)
            # 両方の端末にある部品（数字）は、どちらの組にも同じ番号と説明で並ぶ。片方だけの部品は文字の印（.only）で、その組にだけ載る
            sp, pc = guide.split('data-dev="sp"')[1].split('data-dev="pc"')
            pc = pc.split("</details>")[0]
            num = lambda h: __import__("re").findall(r'<li><span class="n">(\d+)</span>([^<]*)</li>', h)
            self.assertEqual(num(sp), num(pc))
            self.assertIn("サイドバーを閉じる", sp)
            self.assertNotIn("サイドバーを閉じる", pc)
            self.assertIn("つまみ", pc)
            # 題 → 図 → 番号の説明の順。スマホとパソコンの組は、それぞれ畳みに入る
            self.assertIn('<figure class="shot"><figcaption>', guide)
            self.assertIn('data-dev="sp"', guide)
            self.assertNotIn('<ul class="parts">', guide)

    def test_guide_breaks_lines_per_sentence_but_not_inside_tags(self):
        guide = dash.guide_html(list(self.collect().values()))
        self.assertIn("ダッシュボードです。<br>", guide)
        self.assertEqual(dash.sentence_lines('<p>一。二。</p><img alt="a。b">'), '<p>一。<br>二。</p><img alt="a。b">')
        # 項目の最後に句点が無ければ付ける。図の番号の説明は、同じ番号の中では改行しない
        self.assertEqual(dash.sentence_lines("<li>一。二</li>"), "<li>一。<br>二。</li>")
        self.assertEqual(dash.sentence_lines('<ol class="legend"><li>一。二</li></ol><p>三。四。</p>'),
                         '<ol class="legend"><li>一。二。</li></ol><p>三。<br>四。</p>')

    def test_works_without_ledger(self):
        topics = dash.collect(self.root, dash.load_runs(None))
        self.assertTrue(dash.render(topics, self.root).startswith("<!doctype html>"))

    def test_insight_docs_are_listed_bundled_and_served_when_present(self):
        import contextlib, io, threading, urllib.request
        from http.server import ThreadingHTTPServer
        topic = self.root / "new-topic"
        (topic / "insight.html").write_text(
            "<!doctype html><html><head><title>洞察</title></head><body><p>結論</p></body></html>",
            encoding="utf-8",
        )
        (topic / "insight.md").write_text("# 結論\n\n要約。\n", encoding="utf-8")
        topics = dash.collect(self.root, [])
        info = next(t for t in topics if t["slug"] == "new-topic")
        self.assertEqual(info["docs"][0], ("insight.html", "洞察レポート"))
        self.assertIn(("insight.md", "insight.md"), info["docs"])
        other = next(t for t in topics if t["slug"] == "empty-topic")
        self.assertNotIn(("insight.html", "洞察レポート"), other["docs"])

        dest = self.root.parent / (self.root.name + "-insight-bundle")
        self.addCleanup(lambda: __import__("shutil").rmtree(dest, ignore_errors=True))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(dash.write_bundle(topics, self.root, dest), 0)
        bundled_html = (dest / "new-topic" / "insight.html").read_text(encoding="utf-8")
        self.assertIn('class="imz-hud"', bundled_html)
        self.assertTrue((dest / "new-topic" / "insight.md").is_file())

        server = ThreadingHTTPServer(("127.0.0.1", 0), dash.make_handler(self.root, [], "kk"))
        server.RequestHandlerClass.log_message = lambda *a: None
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        served_html = urllib.request.urlopen(base + "/new-topic/insight.html?k=kk").read().decode("utf-8")
        self.assertIn("結論", served_html)
        served_md = urllib.request.urlopen(base + "/new-topic/insight.md?k=kk").read().decode("utf-8")
        self.assertIn("<h1>結論</h1>", served_md)

    def test_shelf_switcher_and_insight_stale_detection(self):
        import importlib.util
        imogui_path = Path(__file__).resolve().parents[1] / "skills/imogui/scripts/imogui.py"
        spec_i = importlib.util.spec_from_file_location("imogui_for_dash", imogui_path)
        imogui_mod = importlib.util.module_from_spec(spec_i)
        spec_i.loader.exec_module(imogui_mod)

        topic = self.root / "new-topic"
        # 1) 旧版（スナップショット meta 無し）は stale=False で後方互換
        (topic / "insight.html").write_text(
            "<!doctype html><html><head><title>洞察</title></head><body><p>結論</p></body></html>",
            encoding="utf-8",
        )
        info = self.collect()["new-topic"]
        self.assertTrue(info["has_insight"])
        self.assertFalse(info["insight_stale"])
        page = dash.render(list(self.collect().values()), self.root)
        self.assertIn('id="shelf-toggle" data-shelf-toggle', page)
        self.assertIn('data-imogui-count="1"', page)
        self.assertNotIn('aria-pressed=', page)
        self.assertIn('data-brand="imozuru"', page)
        self.assertIn('data-brand="imogui"', page)
        self.assertIn('aria-label="imogui（洞察 1 件）へ切り替え"', page)
        self.assertIn('aria-label="imozuru ホームへ"', page)
        self.assertNotIn('<div class="shelf"', page)
        self.assertIn('data-slug="new-topic" data-insight="1"', page)
        self.assertIn('class="shelf-none" hidden', page)
        self.assertIn("<dt>洞察</dt><dd><b>1</b>件</dd>", page)
        self.assertNotIn("chip stale", page)

        # 2) imogui.py と dashboard.py のスナップショット計算が完全一致する
        snap_str = imogui_mod.sources_snapshot(topic / "sources")
        dash_count, dash_hex = dash.sources_snapshot(topic / "sources")
        self.assertEqual(snap_str, f"v1:{dash_count}:{dash_hex}")
        (topic / "insight.html").write_text(
            f'<!doctype html><html><head><meta name="imogui-sources-snapshot" content="{snap_str}"><title>洞察</title></head><body><p>結論</p></body></html>',
            encoding="utf-8",
        )
        info = self.collect()["new-topic"]
        self.assertFalse(info["insight_stale"])

        # 3) 外向き symlink を sources/ に置いてもスナップショットに影響せず stale にならない
        with tempfile.TemporaryDirectory() as out_tmp:
            secret = Path(out_tmp) / "secret.md"
            secret.write_text("秘密", encoding="utf-8")
            symlink_or_skip(self, topic / "sources" / "outside.md", secret)
            self.assertFalse(self.collect()["new-topic"]["insight_stale"])
            (topic / "sources" / "outside.md").unlink()

        # 4) 原文を 1 本追加 → stale=True, delta=+1, バッジ「原文 +1」
        (topic / "sources" / "c.md").write_text("追加の原文", encoding="utf-8")
        info = self.collect()["new-topic"]
        self.assertTrue(info["insight_stale"])
        self.assertEqual(info["insight_delta"], 1)
        page_added = dash.render(list(self.collect().values()), self.root)
        self.assertIn('<span class="chip stale">原文 +1</span>', page_added)
        self.assertIn("洞察レポート生成後に原文が更新されています（原文 +1", page_added)

        # 5) 追加を消して既存ファイルを編集 → stale=True, delta=0, 「原文変更」
        (topic / "sources" / "c.md").unlink()
        (topic / "sources" / "b.md").write_text("差し替えた原文", encoding="utf-8")
        info = self.collect()["new-topic"]
        self.assertTrue(info["insight_stale"])
        self.assertEqual(info["insight_delta"], 0)
        self.assertEqual(dash.stale_label(info), "原文変更")

        # 6) 1 本削除 → delta=-1, 「原文 -1」
        (topic / "sources" / "b.md").unlink()
        info = self.collect()["new-topic"]
        self.assertTrue(info["insight_stale"])
        self.assertEqual(info["insight_delta"], -1)
        self.assertEqual(dash.stale_label(info), "原文 -1")

    def test_cross_topic_insights_and_shelf_render_bundle_and_serve(self):
        import contextlib, io, threading, urllib.request
        from http.server import ThreadingHTTPServer

        # 第2トピックを追加し、shelf.json（親→子）と insights/visual-core/ を構成
        t2 = self.root / "logo-topic"
        (t2 / "sources").mkdir(parents=True)
        (t2 / "sources" / "l1.md").write_text("logo source\n", encoding="utf-8")
        (t2 / "map.md").write_text("# map: logo-topic\n\n問い: ロゴの造形\n題: ロゴ設計\n", encoding="utf-8")

        (self.root / "shelf.json").write_text(json.dumps({
            "schema_version": 1,
            "categories": {
                "creative": {"name": "創作", "parent": None, "summary": "普遍", "topics": [], "insights": ["visual-core"]},
                "visual": {"name": "視覚表現", "parent": "creative", "summary": "絵とロゴ",
                           "topics": ["new-topic", "logo-topic"], "insights": []},
            },
        }, ensure_ascii=False), encoding="utf-8")

        ins_dir = self.root / "insights" / "visual-core"
        ins_dir.mkdir(parents=True)
        tot, hx, missing = dash.sources_snapshot_multi(self.root, ["new-topic", "logo-topic"])
        self.assertEqual(missing, [])
        (ins_dir / "synthesis.json").write_text(json.dumps({
            "title": "視覚表現の共通原理",
            "question": "絵とロゴに共通する原則は何か",
            "date": "2026-12-05",
            "topics": ["new-topic", "logo-topic"],
            "category": "creative",
            "thesis": {"statement": "明度コントラストと輪郭が視線を導く"},
        }, ensure_ascii=False), encoding="utf-8")
        (ins_dir / "insight.html").write_text(
            f'<!doctype html><html lang="ja"><head><meta charset="utf-8">'
            f'<meta name="imogui-sources-snapshot" content="v2:2:{tot}:{hx}">'
            f'<meta name="imogui-topics" content="new-topic,logo-topic">'
            f'<meta name="imogui-category" content="creative"><title>視覚表現の共通原理</title></head>'
            f'<body><main><h1>視覚表現の共通原理</h1></main></body></html>',
            encoding="utf-8",
        )
        (ins_dir / "insight.md").write_text("# 視覚表現の共通原理\n\n要約。\n", encoding="utf-8")

        # insights フォルダ自体は調査トピックに混ぜない
        topics = dash.collect(self.root, [])
        self.assertNotIn("insights", [t["slug"] for t in topics])

        page = dash.render(topics, self.root)
        self.assertIn('data-kind="cross" data-slug="insights/visual-core" data-insight="1"', page)
        self.assertIn('data-doc-target="insights/visual-core/insight.html"', page)
        self.assertIn('data-imogui-count="1"', page)
        self.assertIn("<dt>洞察</dt><dd><b>1</b>件</dd>", page)
        self.assertIn('id="i-visual-core"', page)
        self.assertIn("このトピックを含む横断洞察", page)
        self.assertIn("創作 / 視覚表現", page)
        self.assertNotIn("chip stale", page)

        # 材料トピックの原文を増やすと横断洞察が stale（原文 +1）になる
        (t2 / "sources" / "l2.md").write_text("added\n", encoding="utf-8")
        page_stale = dash.render(topics, self.root)
        self.assertIn('<span class="chip stale">原文 +1</span>', page_stale)

        # --bundle が insights/visual-core/insight.{html,md} を含め、戻り先は ../../index.html#i-visual-core
        dest = self.root.parent / (self.root.name + "-cross-bundle")
        self.addCleanup(lambda: __import__("shutil").rmtree(dest, ignore_errors=True))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(dash.write_bundle(topics, self.root, dest), 0)
        bundled = (dest / "insights" / "visual-core" / "insight.html").read_text(encoding="utf-8")
        self.assertIn('href="../../index.html#i-visual-core"', bundled)
        self.assertTrue((dest / "insights" / "visual-core" / "insight.md").is_file())

        # --serve が /insights/visual-core/insight.{html,md} を返し、sources/ は 404 で拒否する
        server = ThreadingHTTPServer(("127.0.0.1", 0), dash.make_handler(self.root, [], "kk"))
        server.RequestHandlerClass.log_message = lambda *a: None
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        served_html = urllib.request.urlopen(base + "/insights/visual-core/insight.html?k=kk").read().decode("utf-8")
        self.assertIn("視覚表現の共通原理", served_html)
        self.assertIn('href="../../index.html#i-visual-core"', served_html)
        served_md = urllib.request.urlopen(base + "/insights/visual-core/insight.md?k=kk").read().decode("utf-8")
        self.assertIn("<h1>視覚表現の共通原理</h1>", served_md)
        self.assertEqual(self.request("/insights/visual-core/synthesis.json?k=kk")[0], 404)

    def test_imogui_knowledge_map_data_escaping_links_and_empty_shelf(self):
        # 1) shelf.json が無い空の状態でも壊れず、全トピックが未分類の束へ収まる
        topics0 = dash.collect(self.root, [])
        data0 = dash.build_map_data(topics0, {}, [])
        self.assertEqual(data0["totalCats"], 0)
        self.assertEqual(data0["totalTopics"], len(topics0))
        self.assertEqual(data0["root"]["id"], ":root")
        self.assertEqual([c["id"] for c in data0["root"]["children"]], [":unassigned"])

        # 2) 多重所属・親子・XSS 危険文字（</script>）を含むカテゴリで安全に構築される
        t2 = self.root / "logo-topic"
        (t2 / "sources").mkdir(parents=True)
        (t2 / "sources" / "l1.md").write_text("src\n", encoding="utf-8")
        (t2 / "map.md").write_text("# map: logo-topic\n\n題: ロゴ</script><img onerror=1>\n", encoding="utf-8")
        t3 = self.root / "free-topic"
        (t3 / "sources").mkdir(parents=True)
        (t3 / "map.md").write_text("# map: free-topic\n\n題: 未分類の調べもの\n", encoding="utf-8")

        (self.root / "shelf.json").write_text(json.dumps({
            "schema_version": 1,
            "categories": {
                "creative": {"name": "創作", "parent": None, "summary": "大枠", "topics": [], "insights": []},
                "art": {"name": "絵", "parent": "creative", "summary": "絵</script>", "topics": ["new-topic", "logo-topic"], "insights": []},
                "logo": {"name": "ロゴ", "parent": "creative", "summary": "文字", "topics": ["logo-topic"], "insights": []},
            },
        }, ensure_ascii=False), encoding="utf-8")

        topics = dash.collect(self.root, [])
        cats = dash.load_shelf(self.root)
        data = dash.build_map_data(topics, cats, [])
        self.assertEqual(data["totalCats"], 3)
        # 多重所属の logo-topic を二重計上せず総トピック数は実数と一致する
        self.assertEqual(data["totalTopics"], len(topics))
        creative = next(c for c in data["root"]["children"] if c["id"] == "creative")
        by_id = {c["id"]: c for c in creative["children"]}
        self.assertIn("logo", by_id["art"]["links"])
        self.assertIn("art", by_id["logo"]["links"])
        unassigned = next(c for c in data["root"]["children"] if c["id"] == ":unassigned")
        # setUp の empty-topic と追加した free-topic の 2 件が未分類に入る
        self.assertEqual(unassigned["count"], 2)

        page = dash.render(topics, self.root)
        self.assertIn('id="imogui-map"', page)
        self.assertIn('<h1 class="sr">imogui 知識の地図</h1>', page)
        self.assertIn('data-map="', page)
        # </script> や生 HTML が data-map 属性から脱出しない
        import html as _html
        attr_val = page.split('data-map="', 1)[1].split('"', 1)[0]
        self.assertNotIn("<script", attr_val)
        self.assertNotIn("</script>", attr_val)
        parsed = json.loads(_html.unescape(attr_val))
        self.assertEqual(parsed["totalCats"], 3)

    def test_map_synthetic_ids_same_slug_dedupe_symlinks_and_scroll_guard(self):
        # 1) shelf.json に "root" や "__unassigned__" という合法 slug があっても合成 ID（:root / :unassigned）と衝突しない
        (self.root / "new-topic" / "insight.html").write_text(
            "<!doctype html><html><head><title>単一洞察</title></head><body><p>単一</p></body></html>",
            encoding="utf-8",
        )
        # 同名 slug の横断洞察を同じカテゴリに置いても doc パス単位で両方残る
        cross_dir = self.root / "insights" / "new-topic"
        cross_dir.mkdir(parents=True)
        (cross_dir / "insight.html").write_text(
            "<!doctype html><html><head><title>横断洞察</title></head><body><p>横断</p></body></html>",
            encoding="utf-8",
        )
        (self.root / "shelf.json").write_text(json.dumps({
            "schema_version": 1,
            "categories": {
                "root": {"name": "ルート棚", "parent": None, "summary": "", "topics": ["new-topic"], "insights": ["new-topic"]},
                "__unassigned__": {"name": "同名棚", "parent": None, "summary": "", "topics": [], "insights": []},
            },
        }, ensure_ascii=False), encoding="utf-8")
        topics = dash.collect(self.root, [])
        cats = dash.load_shelf(self.root)
        cross = dash.collect_insights(self.root, cats)
        data = dash.build_map_data(topics, cats, cross)
        child_ids = [c["id"] for c in data["root"]["children"]]
        self.assertEqual(data["root"]["id"], ":root")
        self.assertIn("root", child_ids)
        self.assertIn("__unassigned__", child_ids)
        self.assertIn(":unassigned", child_ids)
        root_cat = next(c for c in data["root"]["children"] if c["id"] == "root")
        ins_docs = [i["doc"] for i in root_cat["insights"]]
        self.assertIn("insights/new-topic/insight.html", ins_docs)
        self.assertIn("new-topic/insight.html", ins_docs)

        # 2) count_sources と started_at は sources/ の symlink を辿らない
        with tempfile.TemporaryDirectory() as out_tmp:
            outside_dir = Path(out_tmp) / "outside-src"
            outside_dir.mkdir()
            (outside_dir / "secret.md").write_text("秘密", encoding="utf-8")
            sym_topic = self.root / "sym-src-topic"
            sym_topic.mkdir()
            symlink_or_skip(self, sym_topic / "sources", outside_dir)
            self.assertEqual(dash.count_sources(sym_topic / "sources"), 0)
            self.assertEqual(dash.started_at(sym_topic), 0.0)

        # 3) with_back は --cork: を持たない旧 HTML へ SCROLL_CSS を混ぜず、現行スキン HTML にだけ足す
        legacy = dash.with_back("report.html", b"<!doctype html><html><body><p>old</p></body></html>", "new-topic").decode()
        self.assertNotIn("scrollbar-color", legacy)
        modern = dash.with_back("report.html", b"<!doctype html><html><head><style>:root{--cork:#111}</style></head><body><p>new</p></body></html>", "new-topic").decode()
        self.assertIn("scrollbar-color", modern)

        # 4) SIDE_JS は不正な % エンコードのハッシュでも落ちない dec() 経由で復号する
        self.assertIn("function dec(s){try{return decodeURIComponent(s)}catch(x){return ''}}", dash.SIDE_JS)
        self.assertNotIn("decodeURIComponent(location.hash", dash.SIDE_JS)
        self.assertNotIn("decodeURIComponent(h.slice", dash.SIDE_JS)

    def test_swarm_fixes_cli_token_cycle_bundle_md_and_headers(self):
        import contextlib, io, sys, threading, urllib.request
        from http.server import ThreadingHTTPServer

        # 1) IMOZURU_SERVE_TOKEN に CRLF・セミコロン・非 ASCII・& は終了コード 2 で拒否（M-5）
        for bad_tok in ("short", "a" * 16 + "\r\nX-Inj: 1", "a" * 16 + ";Path=/", "a" * 16 + "&x=1", "あ" * 16):
            with patch.dict(os.environ, {"IMOZURU_SERVE_TOKEN": bad_tok}), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(dash.serve(self.root, [], 0), 2, bad_tok)

        # 2) main() で research_dir 省略の --dump や値欠落オプションが IndexError で落ちない（M-6）
        with patch.object(sys, "argv", ["dashboard.py", str(self.root), "--dump"]), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(dash.main(), 0)
        for bad_argv in (
            ["dashboard.py", "--runs"],
            ["dashboard.py", "--out"],
            ["dashboard.py", "--bundle"],
            ["dashboard.py", str(self.root), "--serve", "99999"],
        ):
            with patch.object(sys, "argv", bad_argv), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(dash.main(), 2, bad_argv)
        with patch.object(sys, "argv", ["dashboard.py", "--serve", "8765"]), \
                patch.object(dash, "serve", return_value=0) as mock_serve, \
                patch.object(Path, "expanduser", return_value=self.root):
            self.assertEqual(dash.main(), 0)
            self.assertEqual(mock_serve.call_args.args[2], 8765)

        # 3) load_shelf の循環除去で閉路外の正常な子 A -> B の親が壊れない & schema_version != 1 は空（M-10, S-13）
        (self.root / "shelf.json").write_text(json.dumps({
            "schema_version": 1,
            "categories": {
                "a": {"name": "子A", "parent": "b", "summary": "", "topics": [], "insights": []},
                "b": {"name": "親B", "parent": "c", "summary": "", "topics": [], "insights": []},
                "c": {"name": "親C", "parent": "b", "summary": "", "topics": [], "insights": []},
            },
        }, ensure_ascii=False), encoding="utf-8")
        cats = dash.load_shelf(self.root)
        self.assertEqual(cats["a"]["parent"], "b")
        (self.root / "shelf.json").write_text(json.dumps({"schema_version": 99, "categories": {}}), encoding="utf-8")
        self.assertEqual(dash.load_shelf(self.root), {})

        # 4) write_bundle は生 .md を残しつつ .md.html も生成し、束の index.html からリンクする（M-9）
        dest = self.root.parent / (self.root.name + "-md-bundle")
        self.addCleanup(lambda: __import__("shutil").rmtree(dest, ignore_errors=True))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(dash.write_bundle(dash.collect(self.root, []), self.root, dest), 0)
        self.assertTrue((dest / "new-topic" / "map.md").is_file())
        self.assertTrue((dest / "new-topic" / "map.md.html").is_file())
        self.assertIn('data-doc="new-topic/map.md.html"', (dest / "index.html").read_text(encoding="utf-8"))

        # 5) --serve レスポンスに X-Frame-Options と frame-ancestors が付く（S-1）
        server = ThreadingHTTPServer(("127.0.0.1", 0), dash.make_handler(self.root, [], "kk"))
        server.RequestHandlerClass.log_message = lambda *a: None
        import threading
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        with urllib.request.urlopen(f"http://127.0.0.1:{server.server_port}/?k=kk") as resp:
            self.assertEqual(resp.headers.get("X-Frame-Options"), "SAMEORIGIN")
            self.assertIn("frame-ancestors 'self'", resp.headers.get("Content-Security-Policy", ""))

        # 6) count_sources は隠しファイルを除外しサブディレクトリを含める（S-10）
        sdir = self.root / "new-topic" / "sources"
        (sdir / ".DS_Store").write_text("junk", encoding="utf-8")
        (sdir / "sub").mkdir()
        (sdir / "sub" / "nested.md").write_text("nested", encoding="utf-8")
        self.assertEqual(dash.count_sources(sdir), dash.sources_snapshot(sdir)[0])

        # 7) topic_info は不正型の JSON フィールド（round: true / hits: null / stopped: 123）で落ちない（S-12）
        bad_t = self.root / "malformed-topic"
        bad_t.mkdir()
        (bad_t / "queries.jsonl").write_text('{"round": true, "hits": null}\n', encoding="utf-8")
        (bad_t / "digest.json").write_text('{"stopped": 123, "claims": [{"claim": 1, "status": null}]}', encoding="utf-8")
        info_bad = dash.topic_info(bad_t, [])
        self.assertIsNone(info_bad["rounds"])
        self.assertEqual(info_bad["hits"], 0)


class PrintExpansionTests(unittest.TestCase):
    """印刷の展開: 洞察レポートの注の引用（ol.notes>li>details）も開く。私用の調査パスはコードに残さない。"""

    NOTES_SELECTOR = "ol.notes>li>details:not([open])"

    def test_print_now_js_opens_insight_note_quotes(self):
        self.assertIn(self.NOTES_SELECTOR, dash.PRINT_NOW_JS)
        self.assertIn("details.s:not([open])", dash.PRINT_NOW_JS)

    def test_iframe_print_expansion_opens_insight_note_quotes(self):
        # 窓口の印刷ボタンの JS 本体（枠の文書を開いてから刷る）にも同じセレクタがある
        source = (SCRIPTS / "dashboard.py").read_text(encoding="utf-8")
        line = next(ln for ln in source.splitlines() if "op.push(x)" in ln)
        self.assertIn(self.NOTES_SELECTOR, line)

    def test_skin_before_print_js_opens_insight_note_quotes(self):
        skin_spec = importlib.util.spec_from_file_location("dash_skin_print", SCRIPTS / "skin.py")
        skin_mod = importlib.util.module_from_spec(skin_spec)
        with patch.dict("sys.modules", {"palette": dash.palette}):
            skin_spec.loader.exec_module(skin_mod)
        self.assertIn(self.NOTES_SELECTOR, skin_mod.PRINT_JS)

    def test_no_private_research_paths_in_dashboard_source(self):
        import re
        source = (SCRIPTS / "dashboard.py").read_text(encoding="utf-8")
        # 既定の置き場 ~/research 自体は仕様。その下の調査名（私用のフォルダ）を指す書き方だけを断つ
        self.assertIsNone(re.search(r"~/research/[A-Za-z0-9]", source))
        for needle in ("ja-incremental-search", "cognitive-load-dataviz", "obsidian-ime-search"):
            self.assertNotIn(needle, source, needle)

    def test_module_docstring_says_bundle_includes_insight_report(self):
        doc = dash.__doc__ or ""
        self.assertIn("--bundle DIR", doc)
        self.assertIn("洞察レポート", doc.split("--bundle DIR", 1)[1].split("--serve", 1)[0])


if __name__ == "__main__":
    unittest.main()
