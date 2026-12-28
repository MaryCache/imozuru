"""全426件カタログの系統対応付けと経路計画の網羅テスト（通信しない）。"""
import collections
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                       / "skills" / "imozuru" / "scripts"))
import _core  # noqa: E402


class CatalogCoverageTest(unittest.TestCase):
    def test_all_426_have_route_plan(self):
        entries = _core.load_catalog()
        self.assertEqual(len(entries), 426)
        counts = collections.Counter()
        for e in entries:
            self.assertIn("route", e)
            self.assertIn("fulltext_route", e)
            self.assertTrue(e.get("route_reason"))
            plan = _core.build_route_plan(db=e["title"],
                                          title="example query")
            counts[plan["route_type"]] += 1
            self.assertTrue(plan["steps"])
            if plan["route_type"] != _core.ROUTE_UNSUPPORTED:
                self.assertIsNotNone(plan["platform"])
        self.assertEqual(sum(counts.values()), 426)
        self.assertEqual(counts[_core.ROUTE_UNSUPPORTED], 8)

    def test_manual_only_has_no_pdf_template(self):
        for p in _core.PLATFORMS:
            if p.manual_only:
                self.assertIsNone(p.pdf_url_template, p.id)
                self.assertIsNone(
                    _core.build_pdf_url(p, "10.1000/example"), p.id)

    def test_article_pdf_templates(self):
        acm = _core.find_platform_by_name("ACM Digital Library")
        self.assertEqual(_core.build_article_url(acm, "10.1145/3427376"),
                         "https://dl.acm.org/doi/10.1145/3427376")
        self.assertEqual(_core.build_pdf_url(acm, "10.1145/3427376"),
                         "https://dl.acm.org/doi/pdf/10.1145/3427376")
        # 識別子が足りないテンプレートは組み立てない
        ieee = _core.find_platform_by_name("IEEE Xplore")
        self.assertIsNone(_core.build_pdf_url(ieee, "10.1109/example"))

    def test_proxy_url_builder(self):
        tpl = "https://ezproxy.example.ac.jp/login?url={url_encoded}"
        out = _core.build_proxy_url(tpl, "https://dl.acm.org/doi/10.1145/x")
        self.assertTrue(out.startswith(
            "https://ezproxy.example.ac.jp/login?url=https%3A%2F%2F"))
        self.assertIsNone(_core.build_proxy_url(None, "https://example.com/"))
        self.assertIsNone(_core.build_proxy_url(tpl, "not a url"))

    def test_search_url_coverage(self):
        with_template = 0
        for e in _core.load_catalog():
            p = _core.platform_for_catalog_entry(e)
            if p and _core.build_search_url(p, "test"):
                with_template += 1
        self.assertGreaterEqual(with_template, 100)


if __name__ == "__main__":
    unittest.main()
