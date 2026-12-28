"""機関 DB 経路の修正（検索 URL・誤案内防止・manual-only 案内・J-STAGE 概要判定）を検証する。"""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "imozuru" / "scripts"


def _load(name: str):
    # 既に読み込まれた同名モジュールがあれば再利用する。差し替えると、旧モジュールを
    # 保持する他のモジュール（jobs 等）と同一性が食い違い、他ファイルの試験が落ちる。
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


_core = _load("_core")


class SearchUrlFixTests(unittest.TestCase):
    def test_fixed_search_urls(self):
        cases = {
            "J-STAGE": "https://www.jstage.jst.go.jp/result/global/-char/ja?globalSearchKey=brain%20computer",
            "arXiv": "https://arxiv.org/search/?query=brain%20computer&searchtype=all",
            "APS": "https://journals.aps.org/search?q=brain%20computer",
        }
        for name, expected in cases.items():
            platform = _core.find_platform_by_name(name)
            self.assertIsNotNone(platform, name)
            self.assertEqual(_core.build_search_url(platform, "brain computer"), expected)

    def test_no_unrelated_catalog_entry(self):
        for db in ("APS", "Science"):
            plan = _core.build_route_plan(db=db, title="brain")
            entry = plan.get("catalog_entry")
            if entry:
                self.assertNotIn("ERIC", str(entry.get("title")))
                self.assertNotIn("Web of Science", str(entry.get("title")))

    def test_clinicalkey_not_sent_to_sciencedirect(self):
        plan = _core.build_route_plan(db="ClinicalKey", title="brain")
        self.assertEqual(plan["platform"]["id"], "clinicalkey")
        for u in plan["urls_to_try"]:
            self.assertNotIn("sciencedirect.com", u["url"])

    def test_springermaterials_not_mapped_to_springerlink(self):
        entry = {"title": "SpringerMaterials", "platform": None, "route_hint": "institutional_browser"}
        self.assertIsNone(_core.platform_for_catalog_entry(entry))

    def test_non_article_not_sent_to_publisher_search(self):
        platform = _core.find_platform_by_name("Oxford Academic")
        entry = {"title": "Oxford English Dictionary", "route_hint": "non_article"}
        self.assertIsNone(_core.search_url_for(platform, entry, "brain"))

    def test_db_name_alone_is_not_search_query(self):
        plan = _core.build_route_plan(db="ACM Digital Library")
        for u in plan["urls_to_try"]:
            self.assertNotIn("AllField=ACM", u["url"])

    def test_scholar_command_has_round(self):
        plan = _core.build_route_plan(db="ACM Digital Library", title="brain")
        cmds = [s["command"] or "" for s in plan["steps"]]
        scholar = [c for c in cmds if "scholar.py" in c]
        self.assertTrue(scholar)
        self.assertIn("--round 1", scholar[0])
        # 表示コマンドのスクリプトパスは実行場所から実在するか、置換用の目印であること
        for c in cmds:
            for tok in c.split():
                if tok.endswith(".py"):
                    self.assertTrue(Path(tok).exists() or tok.startswith("<skill_dir>/"), tok)

    def test_manual_only_has_search_guidance_and_no_auto_step(self):
        for db in ("Gale", "ヨミダス", "毎索"):
            plan = _core.build_route_plan(db=db, title="brain")
            routes = [s["route_type"] for s in plan["steps"]]
            self.assertNotIn("institutional_browser", routes, db)
            self.assertNotIn("publisher_tdm", routes, db)
            manual = [s for s in plan["steps"] if s["route_type"] == "manual_inbox"]
            self.assertTrue(manual, db)
            notes = manual[-1]["notes"]
            self.assertTrue("検索" in notes and ("一覧" in notes or "ブラウザ" in notes), (db, notes))


class JstageOverviewTests(unittest.TestCase):
    def test_overview_pdf_candidate(self):
        fetch = _load("fetch")
        self.assertEqual(
            fetch.jstage_overview_pdf(
                "https://www.jstage.jst.go.jp/article/jbse/5/1/5_1_32/_article/-char/ja"),
            "https://www.jstage.jst.go.jp/article/jbse/5/1/5_1_32/_pdf")
        self.assertIsNone(fetch.jstage_overview_pdf(
            "https://www.jstage.jst.go.jp/article/jbse/5/1/5_1_32/_pdf"))
        self.assertIsNone(fetch.jstage_overview_pdf("https://example.com/article/x/_article"))


if __name__ == "__main__":
    unittest.main()
