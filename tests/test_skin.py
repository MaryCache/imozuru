"""外部の文や URL が混ざっても markdown を安全に表示する。"""

import importlib.util
import sys
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "skills/imozuru/scripts/skin.py"
sys.path.insert(0, str(SCRIPT.parent))
SPEC = importlib.util.spec_from_file_location("test_skin", SCRIPT)
skin = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(skin)


class MarkdownTests(unittest.TestCase):
    def test_malformed_urls_in_map_render_as_text(self):
        for url in ("https://example.test＃evil/", "https://example.test：443/", "https://[example.test/"):
            for text in (f"# 地図\n\n[資料]({url})", f"# 地図\n\n{url}"):
                with self.subTest(text=text):
                    page = skin.md_html(text)
                    self.assertIn(url, page)
                    self.assertNotIn("<a ", page)

    def test_nuls_cannot_forge_code_placeholders(self):
        for text, expected in (("\x000\x00", "<p>0</p>"),
                               ("`code` \x0099\x00", "<p><code>code</code> 99</p>")):
            with self.subTest(text=text):
                self.assertEqual(skin.md_html(text), expected)

    def test_external_links_open_outside_frame(self):
        for text in ("[資料](https://example.test/a?b=1&c=2)", "https://example.test/a?b=1&c=2"):
            with self.subTest(text=text):
                page = skin.md_html(text)
                self.assertIn('href="https://example.test/a?b=1&amp;c=2" target="_blank" rel="noopener noreferrer"', page)
        self.assertNotIn("<a ", skin.md_html("[危険](javascript:alert(1)) `https://example.test/code`"))

    def test_angle_bracket_autolink_keeps_the_url_intact(self):
        # imogui の insight.md は「（<https://…>）」の形で出典を書く。閉じ側の &gt; を URL に吸い込むとリンク先が壊れる
        page = skin.md_html("出典（<https://arxiv.org/abs/2401.00001>）を参照")
        self.assertIn('<a href="https://arxiv.org/abs/2401.00001" target="_blank" rel="noopener noreferrer">'
                      'https://arxiv.org/abs/2401.00001</a>）', page)
        self.assertNotIn("%3E", page)
        self.assertNotIn("&gt;", page)
        amp = skin.md_html("<https://example.test/a?b=1&c=2>")
        self.assertIn('href="https://example.test/a?b=1&amp;c=2"', amp)

    def test_bare_url_stops_before_escaped_angle_brackets_and_quotes(self):
        for text, href in (("https://example.test/a>", "https://example.test/a"),
                           ('https://example.test/a"b', "https://example.test/a"),
                           ("https://example.test/a'b", "https://example.test/a")):
            with self.subTest(text=text):
                page = skin.md_html(text)
                self.assertIn(f'<a href="{href}" ', page)
                self.assertNotIn("&gt;\"", page.split("</a>")[0])

    def test_angle_bracket_autolink_cannot_inject_markup_or_unsafe_schemes(self):
        for text in ("<javascript:alert(1)>", "<https://example.test＃evil/>", "<https://[example.test/>",
                     "<https://example.test/\"onmouseover=alert(1)>", "<https://example.test/'><script>alert(1)</script>>"):
            with self.subTest(text=text):
                page = skin.md_html(text)
                self.assertNotIn("<script", page)
                self.assertNotIn('onmouseover=alert(1)"', page)
                self.assertNotIn('href="javascript:', page)
        evil = skin.md_html('<https://example.test/"onmouseover=alert(1)>')
        self.assertNotIn('" onmouseover', evil)
        self.assertEqual(evil.count("<a "), 1)
        self.assertIn('href="https://example.test/"', evil)


    def test_links_need_a_host_and_no_credentials_or_control_characters(self):
        for url in ("http:../../index.html", "https:///path", "https://user:pw@example.test/", "https://user@example.test/",
                    "https://example.test/a\x01b", "https://example.test:99999/x"):
            for text in (f"[資料]({url})", url):
                with self.subTest(text=text):
                    self.assertNotIn("<a ", skin.md_html(text))
        self.assertIn('<a href="https://example.test/ok"', skin.md_html("[資料](https://example.test/ok)"))

    def test_bold_markers_inside_url_do_not_break_the_href(self):
        wayback = "https://web.archive.org/web/*/https://example.com/**"
        for text in (f"[保存]({wayback})", wayback, "[a **b**](https://example.com/**path)"):
            with self.subTest(text=text):
                page = skin.md_html(text)
                self.assertNotIn('href="https://example.com/<strong>', page)
                self.assertNotIn("<strong>path", page)
                self.assertEqual(page.count("<a "), 1)
        self.assertIn('href="https://example.com/**path"', skin.md_html("[a **b**](https://example.com/**path)"))
        self.assertIn(">a <strong>b</strong></a>", skin.md_html("[a **b**](https://example.com/**path)"))
        self.assertEqual(skin.md_html("**強調** と `code`"), "<p><strong>強調</strong> と <code>code</code></p>")

    def test_print_script_opens_view_html_details(self):
        for selector in ("details.level", "details.sq", "details.threat"):
            self.assertIn(selector, skin.PRINT_JS)


if __name__ == "__main__":
    unittest.main()
