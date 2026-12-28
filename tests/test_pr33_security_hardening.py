"""PR #33 セキュリティ境界・カタログ匿名化・キュー冪等性・CLI 整合性の回帰テスト。

A-1〜A-4, B-1〜B-4, C-1〜C-4, M1, M2, カタログ匿名化復元, access.py --json Reject を検証する。
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "imozuru" / "scripts"
TESTS_DIR = ROOT / "tests"
sys.path.insert(0, str(SCRIPTS))
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

import _core  # noqa: E402
import access  # noqa: E402
import biblio  # noqa: E402
import ingest  # noqa: E402
from test_access_platform_robustness import (  # noqa: E402
    FakeBrowserDriver,
    _extract_test_pdf_fallback,
    abstract_only_html,
    public_resolver,
)
from test_v31_access_tdm_w4 import SAMPLE_PAGE_1, SAMPLE_PAGE_2, VALID_PDF_BYTES, make_text_pdf  # noqa: E402

FIXED_NOW = "2026-12-28T00:00:00+00:00"


class CatalogSanitizationTests(unittest.TestCase):
    """カタログ JSON 2本の機関固有情報クリーンアップと固有名詞復元を検査する。"""

    def test_db_catalog_cleaned_and_restored(self) -> None:
        raw_path = ROOT / "skills" / "imozuru" / "references" / "db-catalog.json"
        raw_text = raw_path.read_text(encoding="utf-8")
        data = json.loads(raw_text)
        entries = data["entries"]
        self.assertEqual(len(entries), 426)

        titles = {e["title"] for e in entries}
        for restored in (
            "東邦大学・医中誌診療ガイドライン情報データベース",
            "東京大学史料編纂所データベース",
            "機関リポジトリ（メディアセンター）",
            "Capital IQ Pro",
            "LSEG Workspace for students",
        ):
            self.assertIn(restored, titles)

        for removed in (
            "大学・医中誌診療ガイドライン情報データベース",
            "大学史料編纂所データベース",
            "大学メディアセンターリポジトリ",
            "Capital IQ Pro (図書館共通アカウント)",
            "LSEG Workspace for students(図書館共通アカウント)",
        ):
            self.assertNotIn(removed, titles)

        for entry in entries:
            sub = entry.get("subtitle") or ""
            self.assertNotIn("同時アクセス数", sub)
            self.assertNotIn("図書館共通アカウント", entry["title"])
            self.assertNotIn("大学院所属者", sub)
            if entry["title"] == "日経バリューサーチ":
                self.assertEqual(sub, "企業・業界・財務・マクロ経済データの検索・分析")
            if entry["title"] == "東京大学史料編纂所データベース":
                self.assertIn("東京大学史料編纂所", sub)

    def test_publisher_routes_cleaned(self) -> None:
        raw_path = ROOT / "skills" / "imozuru" / "references" / "publisher-routes.json"
        raw_text = raw_path.read_text(encoding="utf-8")
        data = json.loads(raw_text)
        self.assertEqual(len(data["routes"]), 34)
        for forbidden in ("機関", "KOSMOS", "Waseda", "simultaneous users:", "/home/docs/"):
            self.assertNotIn(forbidden, raw_text)


class CoreSecurityAndProfileTests(unittest.TestCase):
    """A-1, A-2, A-4, B-3, B-4 の境界検査。"""

    def test_a4_validate_url_and_proxy_template_hardening(self) -> None:
        bad_urls = (
            "http://2130706433/paper.pdf",
            "http://0x7f000001/paper.pdf",
            "http://0177.0.0.1/paper.pdf",
            "http://127.1/paper.pdf",
            "http://[::ffff:127.0.0.1]/paper.pdf",
            "http://[64:ff9b::7f00:1]/paper.pdf",
            "https://sci-hub1.se/10.1016/a.pdf",
            "https://libgen2.rs/book/1",
            "https://user:pass@example.org/a",
        )
        for bad in bad_urls:
            with self.subTest(url=bad), self.assertRaises(_core.Reject):
                _core.validate_url(bad)

        with self.assertRaises(_core.Reject):
            _core.normalize_institution_profile({
                "id": "u1",
                "proxy_template": "http://ezproxy.example.org/login?url={url_encoded}",
            })
        with self.assertRaises(_core.Reject):
            _core.normalize_institution_profile({
                "id": "u1",
                "proxy_template": "https://ezproxy.example.org/login?url={url_other}",
            })

        built = _core.build_proxy_url(
            "https://ezproxy.example.org/login?url={url}",
            "https://example.org/paper?a=1&role=admin#sec2",
        )
        self.assertIsNotNone(built)
        self.assertNotIn("&role=admin", built or "")
        self.assertNotIn("#sec2", built or "")

    def test_b4_custom_databases_strict_family_and_profile_platform_ids(self) -> None:
        prof = _core.normalize_institution_profile({
            "id": "u1",
            "custom_databases": [
                {"title": "Gale Alias", "platform_family": "Gale", "entry_url": "https://portal.my-univ.ac.jp/gale"},
                {"title": "OUP by host", "entry_url": "https://academic.oup.com/journals", "manual_only": False},
            ],
        })
        self.assertEqual(prof["custom_databases"][0]["platform_family"], "gale")
        self.assertTrue(prof["custom_databases"][0]["manual_only"])
        self.assertTrue(prof["custom_databases"][1]["manual_only"])
        self.assertEqual(_core.profile_platform_ids(prof), {"gale"})

        prof_empty_ids = _core.normalize_institution_profile({
            "id": "u2",
            "custom_databases": [
                {"title": "Local DB", "entry_url": "https://portal.my-univ.ac.jp/local"},
            ],
        })
        self.assertEqual(_core.profile_platform_ids(prof_empty_ids), set())

        with self.assertRaises(_core.Reject):
            _core.normalize_institution_profile({
                "id": "u3",
                "custom_databases": [
                    {"title": "Unknown", "platform_family": "NoSuchVendor"},
                ],
            })

    def test_b3_route_plan_db_with_manual_only_doi_and_no_short_circuit(self) -> None:
        plan = _core.build_route_plan(
            db="Scopus",
            doi="10.1093/nar/gkae001",
            now=FIXED_NOW,
            institution_profile=_core.normalize_institution_profile({
                "id": "u1",
                "proxy_template": "https://ezproxy.example.org/login?url={url_encoded}",
            }),
        )
        self.assertEqual(plan["route_type"], _core.ROUTE_MANUAL)
        self.assertTrue(plan["queue_item"]["manual_only"])
        self.assertIsNone(plan["queue_item"]["proxy_url"])
        self.assertNotIn(_core.ROUTE_INST, [s["route_type"] for s in plan["steps"]])
        self.assertNotIn(_core.ROUTE_TDM, [s["route_type"] for s in plan["steps"]])

        # aggregator/index DB + TDM DOI uses work_platform route
        plan_tdm = _core.build_route_plan(
            db="Scopus",
            doi="10.1016/j.neuron.2024.01.001",
            now=FIXED_NOW,
        )
        self.assertEqual(plan_tdm["route_type"], _core.ROUTE_TDM)
        self.assertEqual(plan_tdm["platform"]["id"], "elsevier_sciencedirect")

        # custom DB (platform_family=None) + manual-only DOI must not short-circuit
        prof = _core.normalize_institution_profile({
            "id": "u1",
            "custom_databases": [{"title": "Local Portal", "entry_url": "https://portal.my-univ.ac.jp/db"}],
        })
        plan_custom = _core.build_route_plan(
            db="Local Portal",
            doi="10.1093/nar/gkae001",
            institution_profile=prof,
            now=FIXED_NOW,
        )
        self.assertEqual(plan_custom["route_type"], _core.ROUTE_MANUAL)
        self.assertTrue(plan_custom["queue_item"]["manual_only"])

    def test_a1_a2_private_host_and_proxy_url_not_leaked_in_meta_or_biblio(self) -> None:
        prof = _core.normalize_institution_profile({
            "id": "u1",
            "proxy_template": "https://proxy.my-univ.ac.jp/go?url={url_encoded}",
            "databases": [{"title": "ACM Digital Library", "entry_url": "https://dl.acm.org/"}],
            "custom_databases": [{"title": "Univ Portal", "entry_url": "https://portal.my-univ.ac.jp/db"}],
            "entry_url_overrides": {"JSTOR": "https://gate.my-univ.ac.jp/jstor"},
        })
        priv = _core.institution_private_hosts(prof)
        self.assertEqual(priv, frozenset({"proxy.my-univ.ac.jp", "portal.my-univ.ac.jp", "gate.my-univ.ac.jp"}))
        self.assertNotIn("dl.acm.org", priv)
        self.assertTrue(_core.is_proxy_host("https://portal.my-univ.ac.jp/item/1", institution_profile=prof))

        with tempfile.TemporaryDirectory() as td:
            topic = Path(td).resolve() / "topic"
            topic.mkdir()
            plan = _core.build_route_plan(
                url="https://portal.my-univ.ac.jp/db/item/1?token=SECRET123",
                title="Private Portal Item",
                topic_dir=str(topic),
                institution_profile=prof,
                now=FIXED_NOW,
            )
            res = biblio.write_route_queue_item(str(topic), plan, now=FIXED_NOW, institution_profile=prof)
            meta = json.loads(Path(res["meta_path"]).read_text(encoding="utf-8"))
            self.assertEqual(meta["url"], _core.UNKNOWN_ORIGIN)
            self.assertEqual(meta["origin"], _core.UNKNOWN_ORIGIN)
            self.assertNotIn("portal.my-univ.ac.jp", json.dumps(meta, ensure_ascii=False))
            self.assertNotIn("SECRET123", json.dumps(meta, ensure_ascii=False))

            # export_bibliography もプロファイル固有ホストを漏らさない
            (topic / "candidates.jsonl").write_text(
                json.dumps({
                    "work_key": "url:portal-1",
                    "title": "Portal Item",
                    "authors": [{"family": "Tanaka", "given": "Ken"}],
                    "year": 2024,
                    "primary_url": "https://portal.my-univ.ac.jp/db/item/1?sid=TOPSECRET",
                    "expected_source_name": "tanaka-2024-portal",
                }, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            exp = biblio.export_bibliography(topic, fmt="both", scope="candidates", institution_profile=prof)
            bib_text = Path(exp["files"]["bib"]).read_text(encoding="utf-8")
            ris_text = Path(exp["files"]["ris"]).read_text(encoding="utf-8")
            self.assertNotIn("portal.my-univ.ac.jp", bib_text)
            self.assertNotIn("portal.my-univ.ac.jp", ris_text)


class BiblioQueueHardeningTests(unittest.TestCase):
    """A-3, M1, M2 の回帰テスト。"""

    def test_m1_same_title_prefix_different_dois_both_queued(self) -> None:
        long_prefix = "A Comprehensive Investigation Of Cortical Replay Mechanisms In "
        with tempfile.TemporaryDirectory() as td:
            topic = Path(td).resolve() / "topic"
            topic.mkdir()
            p1 = _core.build_route_plan(
                doi="10.1109/tpami.2024.0001",
                title=long_prefix + "Alpha Cohort",
                topic_dir=str(topic),
                now=FIXED_NOW,
            )
            p2 = _core.build_route_plan(
                doi="10.1109/tpami.2024.0002",
                title=long_prefix + "Beta Cohort",
                topic_dir=str(topic),
                now=FIXED_NOW,
            )
            self.assertEqual(p1["queue_item"]["expected_name"], p2["queue_item"]["expected_name"])
            r1 = biblio.write_route_queue_item(str(topic), p1, now=FIXED_NOW)
            r2 = biblio.write_route_queue_item(str(topic), p2, now=FIXED_NOW)
            self.assertTrue(r1["added"])
            self.assertTrue(r2["added"])
            self.assertNotEqual(r1["item"]["expected_name"], r2["item"]["expected_name"])
            qdata = json.loads((topic / "paywall-queue.json").read_text(encoding="utf-8"))
            self.assertEqual(len(qdata["items"]), 2)
            self.assertTrue(Path(r1["meta_path"]).is_file())
            self.assertTrue(Path(r2["meta_path"]).is_file())

    def test_m2_symlink_inbox_fails_before_writing_queue(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            topic = base / "topic"
            topic.mkdir()
            outside = base / "outside"
            outside.mkdir()
            try:
                (topic / "inbox").symlink_to(outside)
            except OSError as exc:
                self.skipTest(f"symlink を作成できない環境のためスキップ: {exc}")
            plan = _core.build_route_plan(
                doi="10.1109/tpami.2024.0001",
                title="Symlink guard test",
                topic_dir=str(topic),
                now=FIXED_NOW,
            )
            with self.assertRaises(_core.Reject):
                biblio.write_route_queue_item(str(topic), plan, now=FIXED_NOW)
            self.assertFalse((topic / "paywall-queue.json").exists())

    def test_a3_build_paywall_queue_queries_backfill_clears_proxy_for_manual_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            topic = Path(td).resolve() / "topic"
            (topic / "sources").mkdir(parents=True)
            (topic / "queries.jsonl").write_text(
                json.dumps({
                    "hits": [
                        {"url": "https://academic.oup.com/nar/article/1", "title": "OUP Paper"},
                    ]
                }) + "\n",
                encoding="utf-8",
            )
            (topic / "fetch-log.jsonl").write_text(
                json.dumps({
                    "name": "oup-paper",
                    "status": "FAIL",
                    "url": "https://academic.oup.com/nar/article/1",
                    "reason": "HTTP 403",
                }) + "\n",
                encoding="utf-8",
            )
            q = biblio.build_paywall_queue(
                topic,
                proxy_template="https://ezproxy.example.org/login?url={url_encoded}",
                now=FIXED_NOW,
            )
            self.assertEqual(len(q["items"]), 1)
            self.assertTrue(q["items"][0]["manual_only"])
            self.assertIsNone(q["items"][0]["proxy_url"])


class AccessBoundaryAndDoiTests(unittest.TestCase):
    """B-1, B-2, C-1, C-2, C-3, C-4, access.py --json Reject の回帰テスト。"""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.topic = self.base / "topic"
        (self.topic / "sources").mkdir(parents=True)
        self.profile_dir = self.base / "profile"
        self.profile_dir.mkdir(mode=0o700)
        access.init_access_config(
            self.topic, allow_tdm_api=True, allow_browser_session=True, terms_acknowledged=True, now=FIXED_NOW
        )
        if access.fetch.pdf_text_command(Path("dummy.pdf"), Path("dummy.txt")) is None:
            patcher = mock.patch.object(
                access.fetch, "pdf_to_text", side_effect=_extract_test_pdf_fallback
            )
            patcher.start()
            self.addCleanup(patcher.stop)

    def _fetch(self, driver: FakeBrowserDriver, **kwargs: object):
        return access.fetch_access(
            self.topic,
            profile_dir=self.profile_dir,
            now=FIXED_NOW,
            browser_driver=driver,
            resolver=public_resolver,
            sleep_fn=lambda _s: None,
            **kwargs,  # type: ignore[arg-type]
        )

    def test_b1_post_landing_redirect_and_discovered_doi_manual_only(self) -> None:
        # 1) DOI prefix unknown (10.1210/*) redirects to academic.oup.com (manual_only)
        moved_doi = "10.1210/clinem/dgae001"
        driver = FakeBrowserDriver(
            pages={
                f"https://doi.org/{moved_doi}": access.BrowserPageResult(
                    final_url="https://academic.oup.com/jcem/article/1",
                    status_code=200,
                    html=f"<html><head><meta name='citation_doi' content='{moved_doi}'></head><body>ok</body></html>",
                )
            }
        )
        rc, rep = self._fetch(driver, doi=moved_doi, name="moved-oup")
        self.assertEqual(rc, access.EXIT_REJECTED, rep)
        self.assertEqual(rep["status"], "manual_only")
        self.assertEqual(driver.fetched_pdfs, [])
        self.assertTrue(rep["warnings"])
        self.assertEqual(list((self.topic / "sources").iterdir()), [])

        # 2) Bridge URL discovers manual-only DOI in HTML metadata
        bridge_url = "https://bridge.example.org/item/1"
        oup_doi = "10.1093/nar/gkae001"
        driver2 = FakeBrowserDriver(
            pages={
                bridge_url: access.BrowserPageResult(
                    final_url="https://bridge.example.org/resolved/1",
                    status_code=200,
                    html=f"<html><head><meta name='citation_doi' content='{oup_doi}'></head><body>ok</body></html>",
                )
            }
        )
        rc2, rep2 = self._fetch(driver2, url=bridge_url, name="discovered-oup")
        self.assertEqual(rc2, access.EXIT_REJECTED, rep2)
        self.assertEqual(rep2["status"], "manual_only")
        self.assertEqual(driver2.fetched_pdfs, [])

    def test_b1_pdf_candidate_and_custom_db_manual_only_and_not_at_institution(self) -> None:
        # 1) PDF final_url redirects to manual_only host
        doi = "10.1234/example.123"
        landing = "https://journal.example.org/article/123"
        cand_pdf = "https://journal.example.org/files/paper.pdf"
        driver = FakeBrowserDriver(
            pages={
                f"https://doi.org/{doi}": access.BrowserPageResult(
                    final_url=landing,
                    status_code=200,
                    html=abstract_only_html(doi, extra_body=f"<a href='{cand_pdf}'>PDF</a>"),
                )
            },
            pdfs={
                cand_pdf: access.BrowserPdfResult(
                    final_url="https://academic.oup.com/nar/article-pdf/1/paper.pdf",
                    status_code=200,
                    data=VALID_PDF_BYTES,
                )
            },
        )
        rc, rep = self._fetch(driver, doi=doi, name="pdf-redir-oup")
        self.assertEqual(rc, access.EXIT_REJECTED, rep)
        self.assertEqual(rep["status"], "manual_only")
        self.assertEqual(list((self.topic / "sources").iterdir()), [])

        # 2) custom_databases manual_only entry_url match
        prof = _core.normalize_institution_profile({
            "id": "u1",
            "platforms": ["acm_dl"],
            "custom_databases": [
                {"title": "Manual Custom", "entry_url": "https://custom.example.org/portal", "manual_only": True}
            ],
        })
        sub_topic = self.base / "topic-custom"
        (sub_topic / "sources").mkdir(parents=True)
        access.init_access_config(sub_topic, allow_browser_session=True, terms_acknowledged=True, now=FIXED_NOW)
        drv_c = FakeBrowserDriver(pages={
            "https://bridge.example.org/go": access.BrowserPageResult(
                final_url="https://custom.example.org/portal/item/1",
                status_code=200,
                html="<html><body>Fulltext</body></html>",
            )
        })
        rc_c, rep_c = access.fetch_access(
            sub_topic,
            url="https://bridge.example.org/go",
            name="custom-hit",
            profile_dir=self.profile_dir,
            now=FIXED_NOW,
            browser_driver=drv_c,
            institution_profile=prof,
            resolver=public_resolver,
            sleep_fn=lambda _s: None,
        )
        self.assertEqual(rc_c, access.EXIT_REJECTED, rep_c)
        self.assertEqual(rep_c["status"], "manual_only")

        # 3) Post-landing not_at_institution
        drv_inst = FakeBrowserDriver(pages={
            "https://bridge.example.org/ieee": access.BrowserPageResult(
                final_url="https://ieeexplore.ieee.org/document/999",
                status_code=200,
                html="<html><body>Fulltext</body></html>",
            )
        })
        rc_i, rep_i = access.fetch_access(
            sub_topic,
            url="https://bridge.example.org/ieee",
            name="not-inst",
            profile_dir=self.profile_dir,
            now=FIXED_NOW,
            browser_driver=drv_inst,
            institution_profile=prof,
            resolver=public_resolver,
            sleep_fn=lambda _s: None,
        )
        self.assertEqual(rc_i, access.EXIT_ERROR, rep_i)
        self.assertEqual(rep_i["results"][0]["status"], "not_at_institution")

    def test_b2_from_queue_respects_manual_only(self) -> None:
        (self.topic / "paywall-queue.json").write_text(
            json.dumps({
                "schema_version": 1,
                "generated_at": FIXED_NOW,
                "inbox_dir": "inbox",
                "ingest_command": "ingest.py",
                "items": [
                    {
                        "work_key": "https://custom.example.org/item/1",
                        "expected_name": "custom-manual-1",
                        "canonical_url": "https://custom.example.org/item/1",
                        "manual_only": True,
                        "status": "pending",
                    }
                ],
            }),
            encoding="utf-8",
        )
        driver = FakeBrowserDriver(pages={})
        rc, rep = self._fetch(driver, from_queue=True, oa_fetcher=lambda *_: False)
        self.assertEqual(rc, access.EXIT_REJECTED, rep)
        self.assertEqual(rep["status"], "manual_only")
        self.assertEqual(driver.opened_urls, [])

    def test_c1_c2_c3_c4_doi_matching_and_unverified_pdf_isolation(self) -> None:
        # C-1: generic_pdf_link with DOI in URL or prefix-collision DOI (abc.10 vs abc.1) must fail
        doi = "10.1234/abc.1"
        suppl_url = f"https://journal.example.org/doi/suppl/{doi}/s1.pdf"
        prefix_collision_pdf = make_text_pdf([
            SAMPLE_PAGE_1 + "\nDOI: 10.1234/abc.10",
            SAMPLE_PAGE_2,
        ])
        driver_c1 = FakeBrowserDriver(
            pages={
                f"https://doi.org/{doi}": access.BrowserPageResult(
                    final_url="https://journal.example.org/article/abc1",
                    status_code=200,
                    html=f"<html><head><meta name='citation_doi' content='{doi}'></head>"
                         f"<body><a href='{suppl_url}'>Supplement PDF</a></body></html>",
                )
            },
            pdfs={
                suppl_url: access.BrowserPdfResult(
                    final_url=suppl_url, status_code=200, data=prefix_collision_pdf
                )
            },
        )
        rc1, rep1 = self._fetch(driver_c1, doi=doi, name="c1-suppl")
        self.assertEqual(rc1, access.EXIT_ERROR)
        self.assertEqual(rep1["results"][0]["classification"], "pdf_doi_mismatch")

        # C-2: direct_pdf_bytes with mismatched DOI / boundary mismatch
        wrong_direct_pdf = make_text_pdf([
            SAMPLE_PAGE_1 + "\nDOI: 10.9999/other.99",
            SAMPLE_PAGE_2,
        ])
        driver_c2 = FakeBrowserDriver(
            pages={
                f"https://doi.org/{doi}": access.BrowserPageResult(
                    final_url=f"https://journal.example.org/files/10.1234/abc.10.pdf",
                    status_code=200,
                    html="",
                    content_type="application/pdf",
                    direct_pdf_bytes=wrong_direct_pdf,
                )
            }
        )
        rc2, rep2 = self._fetch(driver_c2, doi=doi, name="c2-direct-mismatch")
        self.assertEqual(rc2, access.EXIT_ERROR)
        self.assertEqual(rep2["results"][0]["classification"], "doi_mismatch")
        self.assertEqual(list((self.topic / "sources").iterdir()), [])

        # C-3: nested HTML with conflicting DOI stops tracking
        viewer = "https://journal.example.org/viewer/abc1"
        driver_c3 = FakeBrowserDriver(
            pages={
                f"https://doi.org/{doi}": access.BrowserPageResult(
                    final_url="https://journal.example.org/article/abc1",
                    status_code=200,
                    html=abstract_only_html(doi, extra_body=f"<a href='{viewer}' aria-label='View PDF'>PDF</a>"),
                )
            },
            pdfs={
                viewer: access.BrowserPdfResult(
                    final_url=viewer,
                    status_code=200,
                    data=b"<html><head><meta name='citation_doi' content='10.9999/other.2'></head>"
                         b"<body><a href='https://journal.example.org/files/other.pdf'>PDF</a></body></html>",
                    content_type="text/html",
                )
            },
        )
        rc3, rep3 = self._fetch(driver_c3, doi=doi, name="c3-nested-doi")
        self.assertEqual(rc3, access.EXIT_ERROR)
        self.assertEqual(driver_c3.fetched_pdfs, [viewer])

        # C-4: count_sources ignores inbox/<name>.unverified.pdf
        short_pdf = make_text_pdf(["Short text only."])
        ok, _ = access._save_verified_bytes(
            self.topic,
            name="short-paper",
            target_url=f"https://doi.org/{doi}",
            payload=short_pdf,
            is_pdf=True,
            via="auth-browser",
            resolved_url="https://journal.example.org/files/short.pdf",
            origin=f"https://doi.org/{doi}",
            published="2024-01-01",
        )
        self.assertFalse(ok)
        self.assertTrue((self.topic / "inbox" / "short-paper.unverified.pdf").is_file())
        self.assertEqual(_core.count_sources(self.topic / "sources"), 0)

    def test_access_cli_reject_outputs_json_with_exit_3(self) -> None:
        env = {k: v for k, v in os.environ.items() if not k.startswith("IMOZURU_")}
        proc = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS / "access.py"),
                "status",
                str(self.topic),
                "--institution-profile",
                str(self.base / "missing.json"),
                "--json",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=60,
            check=False,
        )
        self.assertEqual(proc.returncode, access.EXIT_REJECTED, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["status"], "unsupported")
        self.assertEqual(proc.stderr.strip(), "")


class Pr33FinalReviewConvergenceTests(unittest.TestCase):
    """最終2系統コードレビュー全8指摘の回帰テスト。"""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.topic = self.base / "topic"
        (self.topic / "sources").mkdir(parents=True)
        self.profile_dir = self.base / "profile"
        self.profile_dir.mkdir(mode=0o700)
        access.init_access_config(
            self.topic, allow_tdm_api=True, allow_browser_session=True, terms_acknowledged=True, now=FIXED_NOW
        )

    def test_1_doi_boundary_punctuation_pdf_and_missing_extractor_isolation(self) -> None:
        doi = "10.1007/s00213-024-0001-1"
        for text in (
            f"See {doi}.",
            f"({doi})",
            f"{doi}; next",
            f"https://doi.org/{doi}/",
            f"https://link.springer.com/content/pdf/{doi}.pdf",
            f"https://link.springer.com/content/pdf/{doi}.pdf?download=1",
            f"https://example.org/{doi}.html",
            f"https://example.org/{doi}.xml?dl=1",
        ):
            with self.subTest(match_text=text):
                self.assertTrue(access._has_doi_boundary_match(text, doi))

        short_doi = "10.1234/abc.1"
        for bad in (
            "10.1234/abc.10",
            "10.1234/abc.1-s1",
            "10.1234/abc.1.2",
            "/suppl/10.1234/abc.1/s1.pdf",
            "10.1234/abc.1.pdf2",
            f"https://link.springer.com/content/pdf/{doi}.pdf/s1",
            f"https://link.springer.com/content/pdf/{doi}.pdf-suppl",
            "10.1234/abc.1.pdf/s1",
            "10.1234/abc.1.pdf-s1",
        ):
            with self.subTest(reject_text=bad):
                self.assertFalse(access._has_doi_boundary_match(bad, short_doi))

        self.assertEqual(
            access._extract_dois_from_text(
                f"https://link.springer.com/content/pdf/{doi}.pdf and https://example.org/{doi}.HTML/"
            ),
            [doi],
        )

        # 外部 PDF 抽出器不在（空文字・例外）時は doi_mismatch で破棄せず unverified.pdf + pdf_extraction_failed
        for mode, pdf_side_effect in (("empty", lambda _p: ""), ("error", RuntimeError("no extractor"))):
            with self.subTest(mode=mode), \
                    mock.patch.object(access.fetch, "pdf_to_text", side_effect=pdf_side_effect), \
                    mock.patch.object(access.fetch, "ocr_if_longer", return_value=("", "")):
                sub1 = self.base / f"gen-{mode}"
                (sub1 / "sources").mkdir(parents=True)
                access.init_access_config(sub1, allow_browser_session=True, terms_acknowledged=True, now=FIXED_NOW)
                pdf_link = f"https://link.springer.com/content/pdf/{doi}.pdf"
                drv_gen = FakeBrowserDriver(
                    pages={
                        f"https://doi.org/{doi}": access.BrowserPageResult(
                            final_url=f"https://link.springer.com/article/{doi}",
                            status_code=200,
                            html=abstract_only_html(doi, extra_body=f"<a href='{pdf_link}'>Download PDF</a>"),
                        )
                    },
                    pdfs={
                        pdf_link: access.BrowserPdfResult(
                            final_url=pdf_link, status_code=200, data=VALID_PDF_BYTES
                        )
                    },
                )
                rc_g, rep_g = access.fetch_access(
                    sub1, doi=doi, name="gen-item", profile_dir=self.profile_dir,
                    now=FIXED_NOW, browser_driver=drv_gen, resolver=public_resolver, sleep_fn=lambda _s: None,
                )
                self.assertEqual(rc_g, access.EXIT_ERROR)
                self.assertEqual(rep_g["results"][0]["classification"], "pdf_extraction_failed")
                self.assertTrue((sub1 / "inbox" / "gen-item.unverified.pdf").is_file())
                self.assertEqual(list((sub1 / "sources").iterdir()), [])

                sub2 = self.base / f"dir-{mode}"
                (sub2 / "sources").mkdir(parents=True)
                access.init_access_config(sub2, allow_browser_session=True, terms_acknowledged=True, now=FIXED_NOW)
                drv_dir = FakeBrowserDriver(
                    pages={
                        f"https://doi.org/{doi}": access.BrowserPageResult(
                            final_url=pdf_link,
                            status_code=200,
                            html="",
                            content_type="application/pdf",
                            direct_pdf_bytes=VALID_PDF_BYTES,
                        )
                    }
                )
                rc_d, rep_d = access.fetch_access(
                    sub2, doi=doi, name="dir-item", profile_dir=self.profile_dir,
                    now=FIXED_NOW, browser_driver=drv_dir, resolver=public_resolver, sleep_fn=lambda _s: None,
                )
                self.assertEqual(rc_d, access.EXIT_ERROR)
                self.assertEqual(rep_d["results"][0]["classification"], "pdf_extraction_failed")
                self.assertTrue((sub2 / "inbox" / "dir-item.unverified.pdf").is_file())
                self.assertEqual(list((sub2 / "sources").iterdir()), [])

    def test_2_build_route_plan_manual_tdm_suppression_private_oa_exclusion_and_catalog_route(self) -> None:
        # --db ScienceDirect + manual-only DOI (Oxford) -> work_platform 側へ切替
        plan_sd_oup = _core.build_route_plan(db="ScienceDirect", doi="10.1093/nar/gkae001", now=FIXED_NOW)
        self.assertEqual(plan_sd_oup["platform"]["id"], "oxford_academic")
        self.assertEqual(plan_sd_oup["route_type"], _core.ROUTE_MANUAL)
        self.assertNotIn(_core.ROUTE_TDM, [s["route_type"] for s in plan_sd_oup["steps"]])

        # Springer eBooks (manual_only: true カタログ項目) + Springer DOI -> TDM段・platform_pdf なし
        plan_ebooks = _core.build_route_plan(db="Springer eBooks", doi="10.1007/s00429-024-02777-1", now=FIXED_NOW)
        self.assertEqual(plan_ebooks["route_type"], _core.ROUTE_MANUAL)
        self.assertNotIn(_core.ROUTE_TDM, [s["route_type"] for s in plan_ebooks["steps"]])
        self.assertFalse(any(u["purpose"] == "platform_pdf" for u in plan_ebooks["urls_to_try"]))

        # manual-only 独自 DB + springer_nature DOI -> TDM段・platform_pdf なし
        prof = _core.normalize_institution_profile({
            "id": "u1",
            "proxy_template": "https://gate.my-org.org/login?url={url_encoded}",
            "custom_databases": [
                {
                    "title": "Manual Springer",
                    "platform_family": "springer_nature",
                    "entry_url": "https://gate.my-org.org/springer",
                    "manual_only": True,
                }
            ],
        })
        plan_custom_m = _core.build_route_plan(
            db="Manual Springer", doi="10.1007/s00429-024-02777-1", institution_profile=prof, now=FIXED_NOW
        )
        self.assertEqual(plan_custom_m["route_type"], _core.ROUTE_MANUAL)
        self.assertNotIn(_core.ROUTE_TDM, [s["route_type"] for s in plan_custom_m["steps"]])
        self.assertFalse(any(u["purpose"] == "platform_pdf" for u in plan_custom_m["urls_to_try"]))

        # 非公開ホスト URL (DOI 無し) が OA 段と ROUTE_OA urls_to_try に入らない
        plan_priv = _core.build_route_plan(
            url="https://db1.gate.my-org.org/item/99?sid=SECRET",
            title="Private Entry",
            institution_profile=prof,
            now=FIXED_NOW,
        )
        for s in plan_priv["steps"]:
            if s["route_type"] == _core.ROUTE_OA and s["command"]:
                self.assertNotIn("fetch.py", s["command"])
                self.assertNotIn("gate.my-org.org", s["command"])
        self.assertFalse(
            any(u["route_type"] == _core.ROUTE_OA and "gate.my-org.org" in u["url"] for u in plan_priv["urls_to_try"])
        )

        # 非公開/プロキシ --oa-url は oa_list から除外され警告が付き、fetch_target / oa_full_text に乗らないこと
        plan_priv_oa = _core.build_route_plan(
            doi="10.1145/1234567.1234568",
            oa_urls=[
                "https://db1.gate.my-org.org/oa.pdf?sid=SECRET",
                "https://arxiv.org/pdf/2401.12345.pdf",
            ],
            institution_profile=prof,
            now=FIXED_NOW,
        )
        self.assertEqual(plan_priv_oa["input"]["oa_urls"], ["https://arxiv.org/pdf/2401.12345.pdf"])
        self.assertTrue(any("無料 OA 候補から除外" in w for w in plan_priv_oa["warnings"]))
        self.assertFalse(
            any(u["purpose"] == "oa_full_text" and "gate.my-org.org" in u["url"] for u in plan_priv_oa["urls_to_try"])
        )

        plan_only_priv_oa = _core.build_route_plan(
            doi="10.1007/s00429-024-02777-1",
            oa_urls=["https://ezproxy.example.org/oa.pdf"],
            institution_profile=prof,
            now=FIXED_NOW,
        )
        self.assertEqual(plan_only_priv_oa["input"]["oa_urls"], [])
        self.assertFalse(any(u["purpose"] == "oa_full_text" for u in plan_only_priv_oa["urls_to_try"]))
        for s in plan_only_priv_oa["steps"]:
            if s["route_type"] == _core.ROUTE_OA and s["command"]:
                self.assertNotIn("ezproxy.example.org", s["command"])

        # --db 未指定でも --url や --oa-url が manual_only 独自DBに一致すれば TDM/機関ブラウザ/platform_pdf/proxy_url を出さない
        for kwargs in (
            {"url": "https://gate.my-org.org/springer/article/1", "doi": "10.1007/s00429-024-02777-1"},
            {"doi": "10.1007/s00429-024-02777-1", "oa_urls": ["https://gate.my-org.org/springer/pdf/1.pdf"]},
        ):
            plan_url_cdb = _core.build_route_plan(institution_profile=prof, now=FIXED_NOW, **kwargs)
            self.assertEqual(plan_url_cdb["route_type"], _core.ROUTE_MANUAL)
            self.assertTrue(plan_url_cdb["queue_item"]["manual_only"])
            self.assertIsNone(plan_url_cdb["queue_item"]["proxy_url"])
            step_routes = [s["route_type"] for s in plan_url_cdb["steps"]]
            self.assertNotIn(_core.ROUTE_TDM, step_routes)
            self.assertNotIn(_core.ROUTE_INST, step_routes)
            self.assertFalse(any(u["purpose"] == "platform_pdf" for u in plan_url_cdb["urls_to_try"]))

        # catalog_search --route 件数一致
        self.assertEqual(len(_core.catalog_search(route=_core.ROUTE_INST)), 106)
        self.assertEqual(len(_core.catalog_search(route=_core.ROUTE_OA)), 56)
        self.assertEqual(len(_core.catalog_search(route=_core.ROUTE_MANUAL)), 256)
        self.assertEqual(len(_core.catalog_search(route=_core.ROUTE_UNSUPPORTED)), 8)

    def test_3_ezproxy_host_rewrite_query_url_custom_db_path_and_nested_doi_enforcement(self) -> None:
        # EZproxy ハイフン置換・ドット区切り・?url= 埋め込みの出版社復元
        self.assertEqual(_core.find_platform_by_host("academic-oup-com.ezproxy.example.ac.jp").id, "oxford_academic")
        self.assertEqual(_core.find_platform_by_host("academic.oup.com.ezproxy.example.ac.jp").id, "oxford_academic")
        self.assertEqual(_core.find_platform_by_host("t21-nikkei-co-jp.ezproxy.example.ac.jp").id, "nikkei_telecon")
        self.assertEqual(_core.find_platform_by_host("scifinder-n-cas-org.ezproxy.example.ac.jp").id, "cas_scifinder")
        self.assertEqual(
            _core.resolve_platforms(url="https://ezproxy.example.org/login?url=https%3A%2F%2Facademic.oup.com%2Fnar%2F1")[0].id,
            "oxford_academic",
        )

        # check_browser_request_route が EZproxy / ?url= の manual_only・not_at_institution を遮断し、IdP/入口は通す
        prof = _core.normalize_institution_profile({
            "id": "u1",
            "platforms": ["acm_dl"],
            "custom_databases": [
                {"title": "Custom Portal", "entry_url": "https://example.org/custom-db", "manual_only": True}
            ],
        })
        self.assertEqual(
            access.check_browser_request_route(
                "https://academic-oup-com.ezproxy.example.ac.jp/nar/1",
                is_navigation=True, institution_profile=prof, resolver=public_resolver,
            ),
            (False, "manual_only_blocked"),
        )
        self.assertEqual(
            access.check_browser_request_route(
                "https://ezproxy.example.org/login?url=https%3A%2F%2Facademic.oup.com%2Fnar%2F1",
                resource_type="fetch", is_navigation=False, institution_profile=prof, resolver=public_resolver,
            ),
            (False, "manual_only_blocked"),
        )
        self.assertEqual(
            access.check_browser_request_route(
                "https://ieeexplore.ieee.org/document/999",
                is_navigation=True, institution_profile=prof, resolver=public_resolver,
            ),
            (False, "not_at_institution_blocked"),
        )
        # IdP とプロキシ入口自体は遮断しない
        self.assertTrue(
            access.check_browser_request_route(
                "https://idp.example.ac.jp/idp/profile/SAML2/Redirect/SSO",
                is_navigation=True, institution_profile=prof, resolver=public_resolver,
            )[0]
        )
        self.assertTrue(
            access.check_browser_request_route(
                "https://ezproxy.example.org/login",
                is_navigation=True, institution_profile=prof, resolver=public_resolver,
            )[0]
        )

        # _custom_db_for_url の同一ホスト別パス非誤爆
        self.assertIsNone(access._custom_db_for_url("https://example.org/db/acm", prof))
        self.assertIsNone(access._custom_db_for_url("https://example.org/custom-db2/1", prof))
        self.assertIsNotNone(access._custom_db_for_url("https://example.org/custom-db/item/1", prof))
        self.assertIsNotNone(access._custom_db_for_url("https://example.org/custom-db?id=1", prof))

        # 二段目 HTML (nested) で idoi 未確定時に sub_meta["doi"] が manual_only なら即停止
        viewer = "https://bridge.example.org/viewer/1"
        drv_nested = FakeBrowserDriver(
            pages={
                "https://bridge.example.org/start/1": access.BrowserPageResult(
                    final_url="https://bridge.example.org/start/1",
                    status_code=200,
                    html=f"<html><body><a href='{viewer}' aria-label='View PDF'>PDF</a></body></html>",
                )
            },
            pdfs={
                viewer: access.BrowserPdfResult(
                    final_url=viewer,
                    status_code=200,
                    content_type="text/html",
                    data=b"<html><head><meta name='citation_doi' content='10.1093/nar/gkae001'></head>"
                         b"<body><a href='https://academic.oup.com/nar/pdf/1.pdf'>PDF</a></body></html>",
                )
            },
        )
        rc_n, rep_n = access.fetch_access(
            self.topic, url="https://bridge.example.org/start/1", name="nested-oup",
            profile_dir=self.profile_dir, now=FIXED_NOW, browser_driver=drv_nested,
            institution_profile=prof, resolver=public_resolver, sleep_fn=lambda _s: None,
        )
        self.assertEqual(rc_n, access.EXIT_REJECTED, rep_n)
        self.assertEqual(rep_n["status"], "manual_only")
        self.assertEqual(drv_nested.fetched_pdfs, [viewer])

    def test_4_private_host_subdomain_free_text_image_urls_oa_probe_and_prisma_redaction(self) -> None:
        prof = _core.normalize_institution_profile({
            "id": "u1",
            "proxy_template": "https://gate.my-org.org/go?url={url_encoded}",
            "custom_databases": [{"title": "Portal", "entry_url": "https://portal.my-univ.ac.jp/db"}],
        })
        self.assertTrue(_core.is_proxy_host("https://dl-acm-org.gate.my-org.org/doi/1", institution_profile=prof))
        self.assertTrue(_core.is_proxy_host("https://db1.portal.my-univ.ac.jp/item/1", institution_profile=prof))

        # _save_verified_bytes が HTML 基底 URL に非公開ホストを入れず、image_urls も浄化すること
        ok_html, _ = access._save_verified_bytes(
            self.topic,
            name="priv-html",
            target_url="https://db1.portal.my-univ.ac.jp/item/1?token=TOK1",
            payload=(
                "<html><body><main><article>"
                "<p>See <a href='/rel/sub'>link</a></p>"
                "<img src='/img/fig1.png'/>"
                "<img src='https://db1.portal.my-univ.ac.jp/img/secret.png?sid=S1'/>"
                "<img src='https://cdn.example.org/fig2.png?api_key=K1'/>"
                "</article></main></body></html>"
            ).encode("utf-8"),
            is_pdf=False,
            via="auth-browser",
            resolved_url="https://db1.portal.my-univ.ac.jp/item/1?token=TOK1",
            origin=_core.UNKNOWN_ORIGIN,
            published="2024-01-01",
            payload_is_html=True,
            institution_profile=prof,
        )
        self.assertFalse(ok_html)
        log_raw = (self.topic / "fetch-log.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("portal.my-univ.ac.jp", log_raw)
        self.assertNotIn("TOK1", log_raw)
        self.assertNotIn("K1", log_raw)

        # _default_oa_probe Case 1: 非公開 oa_url は fetch_source 通信前にスキップされること
        with mock.patch.object(access.fetch, "url_problem", return_value=None), \
                mock.patch.object(access.fetch, "fetch_source") as mock_fetch_priv:
            oa_priv_ok = access._default_oa_probe(
                self.topic, "oa-priv-skip", ["https://db1.portal.my-univ.ac.jp/oa.pdf?sid=S2"],
                _core.UNKNOWN_ORIGIN, "2024", institution_profile=prof,
            )
        self.assertFalse(oa_priv_ok)
        mock_fetch_priv.assert_not_called()

        # _default_oa_probe Case 2: 公開 oa_url 通信後の resolved_url / image_urls 非公開ホスト匿名化
        with mock.patch.object(access.fetch, "url_problem", return_value=None), \
                mock.patch.object(access.fetch, "fetch_source", side_effect=lambda tmp, name, url, src, **kw: (
                    kw["meta"].update({
                        "resolved_url": "https://db1.portal.my-univ.ac.jp/oa.pdf?sid=S2",
                        "image_urls": [
                            "https://db1.portal.my-univ.ac.jp/fig1.png?token=T2",
                            "https://cdn.example.org/fig2.png?api_key=K2",
                        ],
                        "via": "oa-direct",
                    }),
                    print(f"OK\t{name}\t{src / (name + '.md')}\t500\tLine1"),
                    0,
                )[-1]) as mock_fetch_pub:
            oa_pub_ok = access._default_oa_probe(
                self.topic, "oa-pub", ["https://repo.example.org/oa.pdf"],
                "https://repo.example.org/oa.pdf", "2024", institution_profile=prof,
            )
        self.assertTrue(oa_pub_ok)
        mock_fetch_pub.assert_called_once()
        log_after_oa = (self.topic / "fetch-log.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("portal.my-univ.ac.jp", log_after_oa)
        self.assertNotIn("S2", log_after_oa)
        self.assertNotIn("T2", log_after_oa)
        self.assertNotIn("K2", log_after_oa)

        # merge_browser_metadata_into_candidates 既存 else: work_key / query / volume / issue / pages 含む再浄化
        cand_path = self.topic / "candidates.jsonl"
        cand_path.write_text(
            json.dumps({
                "work_key": "https://db1.portal.my-univ.ac.jp/doc?token=T9",
                "title": "From https://db1.portal.my-univ.ac.jp/doc?token=T9",
                "authors": [{"family": "Smith at portal.my-univ.ac.jp", "given": "A"}],
                "volume": "12 via portal.my-univ.ac.jp",
                "issue": "3 (gate.my-org.org)",
                "pages": "10-20 via portal.my-univ.ac.jp",
                "published": "2024-01-01 portal.my-univ.ac.jp",
                "primary_url": "https://db1.portal.my-univ.ac.jp/doc?token=T9",
                "expected_source_name": "oa-priv",
                "query": "site:portal.my-univ.ac.jp https://gate.my-org.org/q?token=Q1",
                "abstract": "Hosted at dl-acm-org.gate.my-org.org",
            }, ensure_ascii=False) + "\n" + json.dumps({
                "work_key": "url:https://db1.portal.my-univ.ac.jp/doi-item",
                "doi": "10.1145/1234567.1234568",
                "title": "DOI Item",
                "primary_url": "https://db1.portal.my-univ.ac.jp/doi-item",
                "expected_source_name": "oa-doi",
                "query": "gate.my-org.org query",
            }, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        access.merge_browser_metadata_into_candidates(
            self.topic,
            doi=None,
            target_url="https://db1.portal.my-univ.ac.jp/doc?token=T9",
            expected_name="oa-priv",
            meta={"venue": "Journal via gate.my-org.org", "abstract": "Available at https://gate.my-org.org/x"},
            now=FIXED_NOW,
            institution_profile=prof,
        )
        access.merge_browser_metadata_into_candidates(
            self.topic,
            doi="10.1145/1234567.1234568",
            target_url="https://db1.portal.my-univ.ac.jp/doi-item",
            expected_name="oa-doi",
            meta={"title": "DOI Item"},
            now=FIXED_NOW,
            institution_profile=prof,
        )
        cand_rows = [json.loads(line) for line in cand_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertTrue(cand_rows[0]["work_key"].startswith("url:redacted-"))
        self.assertEqual(cand_rows[1]["work_key"], "doi:10.1145/1234567.1234568")
        cand_text = cand_path.read_text(encoding="utf-8")
        self.assertNotIn("portal.my-univ.ac.jp", cand_text)
        self.assertNotIn("gate.my-org.org", cand_text)
        self.assertNotIn("Q1", cand_text)

        # export_bibliography と prisma --institution-profile の完全秘匿
        (self.topic / "queries.jsonl").write_text(
            json.dumps({
                "round": 1,
                "method": "scholar:openalex",
                "query": "https://db1.portal.my-univ.ac.jp/search?q=x",
                "request_urls": ["https://db1.portal.my-univ.ac.jp/api?k=1"],
                "hits": [
                    {"url": "https://db1.portal.my-univ.ac.jp/doc"},
                    {"url": "https://db1.portal.my-univ.ac.jp/doi-item"},
                ],
            }, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        exp = biblio.export_bibliography(self.topic, fmt="both", scope="candidates", institution_profile=prof)
        for p in exp["files"].values():
            txt = Path(p).read_text(encoding="utf-8")
            self.assertNotIn("portal.my-univ.ac.jp", txt)
            self.assertNotIn("gate.my-org.org", txt)

        prisma_res = biblio.write_prisma_files(self.topic, now=FIXED_NOW, institution_profile=prof)
        for p in prisma_res["files"].values():
            txt = Path(p).read_text(encoding="utf-8")
            self.assertNotIn("portal.my-univ.ac.jp", txt)
            self.assertNotIn("gate.my-org.org", txt)

    def test_5_6_ingest_skips_unverified_pdf_queue_upgrade_validation_and_from_queue_proxy(self) -> None:
        # 5) ingest_inbox skips *.unverified.pdf
        inbox = self.topic / "inbox"
        inbox.mkdir()
        (inbox / "paper-a.unverified.pdf").write_bytes(VALID_PDF_BYTES)
        self.assertEqual(ingest.ingest_inbox(inbox, self.topic / "sources"), 0)
        self.assertEqual(list((self.topic / "sources").iterdir()), [])

        # 6a) validate_proxy_template rejects localhost. and .local
        for bad_tpl in (
            "https://localhost./login?url={url_encoded}",
            "https://proxy.local/login?url={url_encoded}",
        ):
            with self.assertRaises(ValueError):
                biblio.validate_proxy_template(bad_tpl)

        # 6b) write_route_queue_item upgrades existing item to manual_only=True
        p_inst = _core.build_route_plan(
            doi="10.1109/tpami.2024.9999",
            title="Upgrade Target",
            topic_dir=str(self.topic),
            institution_profile=_core.normalize_institution_profile({
                "id": "u1",
                "proxy_template": "https://ezproxy.example.org/login?url={url_encoded}",
            }),
            now=FIXED_NOW,
        )
        biblio.write_route_queue_item(str(self.topic), p_inst, now=FIXED_NOW)
        p_manual = dict(p_inst)
        p_manual["queue_item"] = {
            **p_inst["queue_item"],
            "manual_only": True,
            "proxy_url": None,
            "route_type": _core.ROUTE_MANUAL,
        }
        up_res = biblio.write_route_queue_item(str(self.topic), p_manual, now=FIXED_NOW)
        self.assertTrue(up_res["already_queued"])
        self.assertTrue(up_res["item"]["manual_only"])
        self.assertIsNone(up_res["item"]["proxy_url"])
        self.assertEqual(up_res["item"]["route_type"], _core.ROUTE_MANUAL)

        # 6b2) write_route_queue_item rejects unsafe expected_name in existing paywall-queue.json
        bad_q_topic = self.base / "bad-q"
        bad_q_topic.mkdir()
        (bad_q_topic / "paywall-queue.json").write_text(
            json.dumps({
                "schema_version": 1,
                "items": [{"work_key": p_inst["queue_item"]["work_key"], "expected_name": "../escape"}],
            }),
            encoding="utf-8",
        )
        with self.assertRaises(_core.Reject):
            biblio.write_route_queue_item(str(bad_q_topic), p_inst, now=FIXED_NOW)

        # 6b3) biblio.py queue --institution-profile uses profile proxy_template and custom_databases manual_only
        prof_q_file = self.base / "inst.json"
        prof_q_file.write_text(
            json.dumps({
                "id": "u1",
                "proxy_template": "https://proxy.my-univ.ac.jp/go?url={url_encoded}",
                "platforms": ["acm_dl"],
                "custom_databases": [
                    {"title": "Manual Priv", "entry_url": "https://portal.my-univ.ac.jp/manual", "manual_only": True}
                ],
            }),
            encoding="utf-8",
        )
        q_topic = self.base / "q-cli"
        (q_topic / "sources").mkdir(parents=True)
        (q_topic / "candidates.jsonl").write_text(
            json.dumps({
                "work_key": "doi:10.1145/1234567.1234568",
                "doi": "10.1145/1234567.1234568",
                "title": "ACM Paper",
                "primary_url": "https://dl.acm.org/doi/10.1145/1234567.1234568",
                "expected_source_name": "acm-paper",
            }) + "\n" + json.dumps({
                "work_key": "doi:10.1109/9999",
                "doi": "10.1109/9999",
                "title": "IEEE Paper",
                "primary_url": "https://ieeexplore.ieee.org/document/9999",
                "expected_source_name": "ieee-paper",
            }) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(
            biblio.main(["queue", str(q_topic), "--institution-profile", str(prof_q_file), "--now", FIXED_NOW]),
            0,
        )
        q_built = json.loads((q_topic / "paywall-queue.json").read_text(encoding="utf-8"))
        q_by_name = {it["expected_name"]: it for it in q_built["items"]}
        self.assertTrue((q_by_name["acm-paper"]["proxy_url"] or "").startswith("https://proxy.my-univ.ac.jp/"))
        self.assertIsNone(q_by_name["ieee-paper"]["proxy_url"])

        # 6c) access.py fetch --from-queue uses proxy_url when canonical_url=="不明" and queues when no proxy_url
        sub_q = self.base / "from-q"
        (sub_q / "sources").mkdir(parents=True)
        access.init_access_config(sub_q, allow_browser_session=True, terms_acknowledged=True, now=FIXED_NOW)
        prof = _core.normalize_institution_profile({
            "id": "u1",
            "proxy_template": "https://proxy.my-univ.ac.jp/go?url={url_encoded}",
            "custom_databases": [
                {"title": "Priv DB", "entry_url": "https://portal.my-univ.ac.jp/db", "manual_only": False}
            ],
        })
        (sub_q / "paywall-queue.json").write_text(
            json.dumps({
                "schema_version": 1,
                "generated_at": FIXED_NOW,
                "inbox_dir": "inbox",
                "ingest_command": "ingest.py",
                "items": [
                    {
                        "work_key": "proxy:withurl",
                        "expected_name": "with-proxy",
                        "canonical_url": _core.UNKNOWN_ORIGIN,
                        "proxy_url": "https://portal.my-univ.ac.jp/db/item/1",
                        "manual_only": False,
                        "status": "pending",
                    },
                    {
                        "work_key": "proxy:nourl",
                        "expected_name": "no-proxy",
                        "canonical_url": _core.UNKNOWN_ORIGIN,
                        "proxy_url": None,
                        "manual_only": False,
                        "status": "pending",
                    },
                ],
            }),
            encoding="utf-8",
        )
        sentence = "Detailed empirical observation sentence across controlled trials with sufficient content length. "
        sections = "".join(
            f"<section><h2>{h}</h2>{''.join(f'<p>{sentence * 6}</p>' for _ in range(3))}</section>"
            for h in ("Introduction", "Methods", "Results", "Discussion", "Conclusion", "References")
        )
        html_ok = f"<!doctype html><html><head><title>Portal Doc</title></head><body><article><h1>Portal Doc</h1>{sections}</article></body></html>"
        drv_q = FakeBrowserDriver(
            pages={
                "https://portal.my-univ.ac.jp/db/item/1": access.BrowserPageResult(
                    final_url="https://portal.my-univ.ac.jp/db/item/1",
                    status_code=200,
                    html=html_ok,
                )
            }
        )
        rc_q, rep_q = access.fetch_access(
            sub_q,
            from_queue=True,
            profile_dir=self.profile_dir,
            now=FIXED_NOW,
            browser_driver=drv_q,
            institution_profile=prof,
            resolver=public_resolver,
            sleep_fn=lambda _s: None,
        )
        self.assertEqual(rc_q, access.EXIT_OK, rep_q)
        self.assertEqual(drv_q.opened_urls, ["https://portal.my-univ.ac.jp/db/item/1"])
        self.assertEqual(rep_q["results"][0]["status"], "saved")
        self.assertEqual(rep_q["results"][1]["status"], "queued")
        log_q = (sub_q / "fetch-log.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("portal.my-univ.ac.jp", log_q)

    def test_7_paywall_queue_lock_manual_carryover_and_work_key_redaction(self) -> None:
        prof = _core.normalize_institution_profile({
            "id": "u1",
            "proxy_template": "https://proxy.my-univ.ac.jp/go?url={url_encoded}",
            "custom_databases": [
                {"title": "Portal", "entry_url": "https://portal.my-univ.ac.jp/db", "manual_only": False},
            ],
        })
        q_topic = self.base / "q-regen"
        (q_topic / "sources").mkdir(parents=True)

        # candidates.jsonl に非公開ホスト work_key（DOI あり/なし）と通常候補を入れる
        (q_topic / "candidates.jsonl").write_text(
            json.dumps({
                "work_key": "https://db1.portal.my-univ.ac.jp/doc?token=T1",
                "title": "No DOI Private WorkKey",
                "primary_url": "https://link.springer.com/article/10.9999/no-doi-fallback",
                "expected_source_name": "no-doi-priv",
            }) + "\n" + json.dumps({
                "work_key": "doi:10.1145/1234567.1234568",
                "doi": "10.1145/1234567.1234568",
                "title": "ACM Paper Upgraded To Manual",
                "primary_url": "https://dl.acm.org/doi/10.1145/1234567.1234568",
                "expected_source_name": "acm-upgraded",
            }) + "\n" + json.dumps({
                "work_key": "doi:10.1109/saved.2024.1",
                "doi": "10.1109/saved.2024.1",
                "title": "Saved Route Item",
                "primary_url": "https://ieeexplore.ieee.org/document/7777",
                "expected_source_name": "saved-route-item",
            }) + "\n",
            encoding="utf-8",
        )

        # 初回 queue 作成後、route --write-queue で (a) ACM を manual_only=True へ強化し、
        # (b) candidates 外の未解決項目と、(c) 後で保存済みになる項目を追加する
        p_acm_manual = _core.build_route_plan(
            doi="10.1145/1234567.1234568", title="ACM Paper Upgraded To Manual",
            topic_dir=str(q_topic), institution_profile=prof, now=FIXED_NOW,
        )
        p_acm_manual["queue_item"]["manual_only"] = True
        p_acm_manual["queue_item"]["proxy_url"] = None
        p_acm_manual["queue_item"]["route_type"] = _core.ROUTE_MANUAL
        biblio.write_route_queue_item(str(q_topic), p_acm_manual, now=FIXED_NOW)

        p_extra = _core.build_route_plan(
            doi="10.1093/nar/gkae999", title="Extra Pending Route Item",
            topic_dir=str(q_topic), institution_profile=prof, now=FIXED_NOW,
        )
        biblio.write_route_queue_item(str(q_topic), p_extra, now=FIXED_NOW)

        p_saved = _core.build_route_plan(
            doi="10.1109/saved.2024.1", title="Saved Route Item",
            topic_dir=str(q_topic), institution_profile=prof, now=FIXED_NOW,
        )
        biblio.write_route_queue_item(str(q_topic), p_saved, now=FIXED_NOW)

        # 保存済みになった文献を sources/ + fetch-log.jsonl に記録
        saved_md = q_topic / "sources" / "saved-route-item.md"
        saved_md.write_text("# Saved\n\nContent\n", encoding="utf-8")
        (q_topic / "fetch-log.jsonl").write_text(
            json.dumps({
                "status": "OK",
                "name": "saved-route-item",
                "file": "saved-route-item.md",
                "url": "https://doi.org/10.1109/saved.2024.1",
                "origin": "https://doi.org/10.1109/saved.2024.1",
                "via": "user-browser",
            }) + "\n",
            encoding="utf-8",
        )

        # .paywall-queue.json.lock が paywall-queue.json 読み取り開始前から書き込み完了まで保持されること
        lock_events: list[str] = []
        orig_topic_lock = _core.topic_lock
        orig_read_text = Path.read_text
        orig_atomic_write = _core.atomic_write_json

        @contextlib.contextmanager
        def _recording_lock(lock_path: Path):
            if lock_path.name == f".{biblio.PAYWALL_QUEUE_FILE}.lock":
                lock_events.append("lock_enter")
            with orig_topic_lock(lock_path):
                yield
            if lock_path.name == f".{biblio.PAYWALL_QUEUE_FILE}.lock":
                lock_events.append("lock_exit")

        def _recording_read(self_path: Path, *args, **kwargs):
            if self_path.name == biblio.PAYWALL_QUEUE_FILE:
                lock_events.append("queue_read")
            return orig_read_text(self_path, *args, **kwargs)

        def _recording_write(target: Path, *args, **kwargs):
            if target.name == biblio.PAYWALL_QUEUE_FILE:
                lock_events.append("queue_write")
            return orig_atomic_write(target, *args, **kwargs)

        with mock.patch.object(_core, "topic_lock", side_effect=_recording_lock), \
                mock.patch.object(Path, "read_text", _recording_read), \
                mock.patch.object(_core, "atomic_write_json", side_effect=_recording_write):
            regen = biblio.build_paywall_queue(q_topic, institution_profile=prof, now=FIXED_NOW)

        self.assertEqual(lock_events, ["lock_enter", "queue_read", "queue_write", "lock_exit"])

        items_by_wk = {it["work_key"]: it for it in regen["items"]}
        # work_key の非公開ホストはハッシュ化されていること
        self.assertFalse(any("portal.my-univ.ac.jp" in k for k in items_by_wk))
        priv_items = [it for it in regen["items"] if it["expected_name"] == "no-doi-priv"]
        self.assertEqual(len(priv_items), 1)
        self.assertTrue(priv_items[0]["work_key"].startswith("url:redacted-"))

        # (a) 強化されていた manual_only=True が再生成後も維持されること
        acm = items_by_wk["doi:10.1145/1234567.1234568"]
        self.assertTrue(acm["manual_only"])
        self.assertIsNone(acm["proxy_url"])
        self.assertEqual(acm["route_type"], _core.ROUTE_MANUAL)

        # (b) candidates/queries 外の未解決 route --write-queue 項目が引き継がれること
        self.assertIn("doi:10.1093/nar/gkae999", items_by_wk)
        self.assertEqual(items_by_wk["doi:10.1093/nar/gkae999"]["status"], "pending")

        # 保存済み項目は除外されること
        self.assertNotIn("doi:10.1109/saved.2024.1", items_by_wk)

    def test_8_embedded_private_host_in_public_url_and_reserved_queue_name(self) -> None:
        prof = _core.normalize_institution_profile({
            "id": "u1",
            "custom_databases": [
                {"title": "Portal", "entry_url": "https://portal.my-univ.ac.jp/db"},
            ],
        })
        pub_with_embedded = "https://example.org/article?return=https%3A%2F%2Fportal.my-univ.ac.jp%2Fdb&id=1"
        red = _core.redact_logged_url(pub_with_embedded, institution_profile=prof)
        self.assertNotIn("portal.my-univ.ac.jp", red)
        self.assertIn("return=[REDACTED]", red)

        safe_c = biblio.safe_canonical_url(None, pub_with_embedded, institution_profile=prof)
        self.assertIsNotNone(safe_c)
        self.assertNotIn("portal.my-univ.ac.jp", safe_c or "")

        safe_a = access._safe_canonical_origin(None, pub_with_embedded, institution_profile=prof)
        self.assertNotIn("portal.my-univ.ac.jp", safe_a)

        # (a) プロファイル未登録の汎用プロキシ（ezproxy 等）が公開 URL の query や path に埋め込まれているケース
        pub_with_unregistered_proxy = (
            "https://example.org/open/ezproxy.my-univ.ac.jp/doc?next=https://ezproxy.my-univ.ac.jp/login&ok=1"
        )
        self.assertTrue(_core._text_has_private_or_proxy_url(pub_with_unregistered_proxy))
        red_unreg = _core.redact_logged_url(pub_with_unregistered_proxy)
        self.assertNotIn("ezproxy.my-univ.ac.jp", red_unreg)
        self.assertIn("next=[REDACTED]", red_unreg)
        self.assertIn("ok=1", red_unreg)

        plan_embedded_oa = _core.build_route_plan(
            doi="10.1007/s00134-024-00001-1",
            oa_urls=[pub_with_unregistered_proxy],
            now=FIXED_NOW,
        )
        self.assertEqual(plan_embedded_oa["input"]["oa_urls"], [])
        self.assertTrue(any("無料 OA 候補から除外" in w for w in plan_embedded_oa["warnings"]))
        self.assertEqual(
            [u for u in plan_embedded_oa["urls_to_try"] if u["purpose"] == "oa_full_text"],
            [],
        )

        # キュー再生成時、既存の未解決別文献の expected_name を新規候補が横取りして .meta.json を誤対応させないこと
        with tempfile.TemporaryDirectory() as td:
            q_topic = Path(td).resolve() / "q_reserve"
            (q_topic / "sources").mkdir(parents=True)
            p_existing = _core.build_route_plan(
                doi="10.1093/nar/existing1",
                title="Shared Name",
                name="shared-paper",
                topic_dir=str(q_topic),
                now=FIXED_NOW,
            )
            biblio.write_route_queue_item(str(q_topic), p_existing, now=FIXED_NOW)

            # (b) 同じ work_key を偽装しても DOI が異なる候補は、予約名横取りも既存項目の上書き消去もできないこと
            queue_file = q_topic / biblio.PAYWALL_QUEUE_FILE
            qdata = json.loads(queue_file.read_text(encoding="utf-8"))
            qdata["items"][0]["work_key"] = "title:shared-paper-key"
            queue_file.write_text(json.dumps(qdata, ensure_ascii=False, indent=2), encoding="utf-8")

            (q_topic / "candidates.jsonl").write_text(
                json.dumps({
                    "work_key": "title:shared-paper-key",
                    "doi": "10.1145/newcand.2",
                    "title": "New Candidate Paper",
                    "primary_url": "https://doi.org/10.1145/newcand.2",
                    "expected_source_name": "shared-paper",
                    "is_oa": False,
                }) + "\n",
                encoding="utf-8",
            )
            regen = biblio.build_paywall_queue(q_topic, now=FIXED_NOW)
            by_doi = {it["doi"]: it for it in regen["items"]}
            self.assertIn("10.1093/nar/existing1", by_doi)
            self.assertIn("10.1145/newcand.2", by_doi)
            self.assertEqual(by_doi["10.1093/nar/existing1"]["expected_name"], "shared-paper")
            self.assertNotEqual(by_doi["10.1145/newcand.2"]["expected_name"], "shared-paper")
            existing_meta = json.loads((q_topic / "inbox" / "shared-paper.meta.json").read_text(encoding="utf-8"))
            self.assertEqual(existing_meta["origin"], "https://doi.org/10.1093/nar/existing1")
            # (c) 既存文献が manual_only=True (Oxford) でも、work_key が衝突した別 DOI (ACM) に manual_only が誤波及しないこと
            self.assertTrue(by_doi["10.1093/nar/existing1"]["manual_only"])
            self.assertFalse(by_doi["10.1145/newcand.2"]["manual_only"])

            # (d) access._upsert_paywall_queue_entry で同名 name="shared-paper" だが別 DOI の取得成功/失敗を記録しても既存 Oxford 項目を誤更新しないこと
            access._upsert_paywall_queue_entry(
                q_topic,
                name="shared-paper",
                doi="10.1145/other.saved.9",
                canonical_url="https://doi.org/10.1145/other.saved.9",
                title="Other Saved",
                venue=None,
                published=None,
                status="saved",
                reason=None,
                now=FIXED_NOW,
            )
            after_saved = json.loads((q_topic / biblio.PAYWALL_QUEUE_FILE).read_text(encoding="utf-8"))
            ox_after = next(it for it in after_saved["items"] if it["doi"] == "10.1093/nar/existing1")
            self.assertEqual(ox_after["status"], "pending")

            # (d2) 同名 name="shared-paper" かつ別 DOI で取得失敗（pending）を追加した場合も衝突回避名で追記され、既存 meta.json を壊さないこと
            access._upsert_paywall_queue_entry(
                q_topic,
                name="shared-paper",
                doi="10.1145/other.failed.8",
                canonical_url="https://doi.org/10.1145/other.failed.8",
                title="Other Failed",
                venue=None,
                published=None,
                status="pending",
                reason="not_entitled",
                now=FIXED_NOW,
            )
            after_failed = json.loads((q_topic / biblio.PAYWALL_QUEUE_FILE).read_text(encoding="utf-8"))
            failed_it = next(it for it in after_failed["items"] if it["doi"] == "10.1145/other.failed.8")
            self.assertNotEqual(failed_it["expected_name"], "shared-paper")
            self.assertTrue((q_topic / "inbox" / f"{failed_it['expected_name']}.meta.json").is_file())
            self.assertEqual(
                json.loads((q_topic / "inbox" / "shared-paper.meta.json").read_text(encoding="utf-8"))["origin"],
                "https://doi.org/10.1093/nar/existing1",
            )

            # (d3) merge_browser_metadata_into_candidates の新規追加でも expected_source_name 衝突を回避すること
            access.merge_browser_metadata_into_candidates(
                q_topic,
                doi="10.1007/s00134-024-99999-1",
                target_url="https://doi.org/10.1007/s00134-024-99999-1",
                expected_name="shared-paper",
                meta={"title": "Browser Merged Paper", "doi": "10.1007/s00134-024-99999-1"},
                now=FIXED_NOW,
            )
            c_rows = [
                json.loads(line)
                for line in (q_topic / "candidates.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            c_by_doi = {r["doi"]: r for r in c_rows}
            self.assertNotEqual(
                c_by_doi["10.1007/s00134-024-99999-1"]["expected_source_name"],
                c_by_doi["10.1145/newcand.2"]["expected_source_name"],
            )

            # (d4) 保存済み文献と名前だけが衝突している別 DOI 未解決文献が build_paywall_queue で消失しないこと
            (q_topic / "sources" / "shared-paper.md").write_text("# Saved Paper\n\nBody text.", encoding="utf-8")
            (q_topic / "fetch-log.jsonl").write_text(
                json.dumps({
                    "timestamp": FIXED_NOW,
                    "status": "OK",
                    "name": "shared-paper",
                    "file": "shared-paper.md",
                    "url": "https://doi.org/10.1109/saved.same.name.1",
                    "origin": "https://doi.org/10.1109/saved.same.name.1",
                }) + "\n",
                encoding="utf-8",
            )
            regen_after_save = biblio.build_paywall_queue(q_topic, now=FIXED_NOW)
            regen_dois = {it["doi"]: it for it in regen_after_save["items"]}
            self.assertIn("10.1093/nar/existing1", regen_dois)
            self.assertNotEqual(regen_dois["10.1093/nar/existing1"]["expected_name"], "shared-paper")

            # (d4b) --from-queue 実行時に保存済み文献と同名 "shared-paper" の未解決別 DOI 項目があり、かつ第1候補の派生名も別の既存キュー項目と二重衝突している場合でも、両方と衝突しない別名へ再割当てされ meta.json も整合すること
            first_derived = access._derive_safe_name(
                "10.1093/nar/fromqueue.collision.1",
                "https://doi.org/10.1093/nar/fromqueue.collision.1",
                {"shared-paper"},
            )
            q_before_fq = json.loads((q_topic / biblio.PAYWALL_QUEUE_FILE).read_text(encoding="utf-8"))
            q_before_fq["items"].append({
                "work_key": "doi:10.1145/blocker.item.1",
                "expected_name": first_derived,
                "expected_files": [f"inbox/{first_derived}.pdf", f"inbox/{first_derived}.html"],
                "sidecar_meta": f"inbox/{first_derived}.meta.json",
                "title": "Blocker Item",
                "venue": None,
                "published": None,
                "doi": "10.1145/blocker.item.1",
                "canonical_url": "https://doi.org/10.1145/blocker.item.1",
                "publisher_hint": None,
                "route_type": "manual_inbox",
                "platform_id": "oxford_academic",
                "manual_only": True,
                "proxy_url": None,
                "last_fail_reason": None,
                "status": "not_entitled",
            })
            (q_topic / "inbox" / f"{first_derived}.meta.json").write_text(
                json.dumps({
                    "name": first_derived,
                    "url": "https://doi.org/10.1145/blocker.item.1",
                    "origin": "https://doi.org/10.1145/blocker.item.1",
                    "published": "",
                    "short_ok": False,
                }),
                encoding="utf-8",
            )
            q_before_fq["items"].append({
                "work_key": "doi:10.1093/nar/fromqueue.collision.1",
                "expected_name": "shared-paper",
                "expected_files": ["inbox/shared-paper.pdf", "inbox/shared-paper.html"],
                "sidecar_meta": "inbox/shared-paper.meta.json",
                "title": "From Queue Collision",
                "venue": None,
                "published": None,
                "doi": "10.1093/nar/fromqueue.collision.1",
                "canonical_url": "https://doi.org/10.1093/nar/fromqueue.collision.1",
                "publisher_hint": "oxford_academic",
                "route_type": "manual_inbox",
                "platform_id": "oxford_academic",
                "manual_only": True,
                "proxy_url": None,
                "last_fail_reason": None,
                "status": "pending",
            })
            (q_topic / biblio.PAYWALL_QUEUE_FILE).write_text(
                json.dumps(q_before_fq, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            access.init_access_config(
                q_topic, allow_tdm_api=True, allow_browser_session=False, terms_acknowledged=True, now=FIXED_NOW
            )
            access.fetch_access(q_topic, from_queue=True, now=FIXED_NOW, sleep_fn=lambda _s: None)
            q_after_fq = json.loads((q_topic / biblio.PAYWALL_QUEUE_FILE).read_text(encoding="utf-8"))
            fq_it = next(it for it in q_after_fq["items"] if it["doi"] == "10.1093/nar/fromqueue.collision.1")
            reassigned = fq_it["expected_name"]
            self.assertNotIn(reassigned, ("shared-paper", first_derived))
            self.assertEqual(fq_it["expected_files"], [f"inbox/{reassigned}.pdf", f"inbox/{reassigned}.html"])
            self.assertEqual(fq_it["sidecar_meta"], f"inbox/{reassigned}.meta.json")
            self.assertTrue((q_topic / "inbox" / f"{reassigned}.meta.json").is_file())
            self.assertEqual(
                json.loads((q_topic / "inbox" / f"{reassigned}.meta.json").read_text(encoding="utf-8"))["origin"],
                "https://doi.org/10.1093/nar/fromqueue.collision.1",
            )
            self.assertEqual(
                json.loads((q_topic / "inbox" / f"{first_derived}.meta.json").read_text(encoding="utf-8"))["origin"],
                "https://doi.org/10.1145/blocker.item.1",
            )

            # (d4c) build_paywall_queue の既存引き継ぎループでも、後続の別 DOI 既存項目の予約名を横取りせず .meta.json も混線しないこと
            carry_fb = biblio._fallback_source_name(
                "Carry Colliding Title",
                "https://doi.org/10.1093/nar/carry.first.1",
                set(),
            )
            q_carry = {
                "schema_version": 1,
                "generated_at": FIXED_NOW,
                "inbox_dir": "inbox",
                "ingest_command": "ingest",
                "items": [
                    {
                        "work_key": "doi:10.1093/nar/carry.first.1",
                        "expected_name": "shared-paper",
                        "expected_files": ["inbox/shared-paper.pdf", "inbox/shared-paper.html"],
                        "sidecar_meta": "inbox/shared-paper.meta.json",
                        "title": "Carry Colliding Title",
                        "venue": None,
                        "published": None,
                        "doi": "10.1093/nar/carry.first.1",
                        "canonical_url": "https://doi.org/10.1093/nar/carry.first.1",
                        "publisher_hint": "oxford_academic",
                        "route_type": "manual_inbox",
                        "platform_id": "oxford_academic",
                        "manual_only": True,
                        "proxy_url": None,
                        "last_fail_reason": None,
                        "status": "pending",
                    },
                    {
                        "work_key": "doi:10.1145/carry.second.owner",
                        "expected_name": carry_fb,
                        "expected_files": [f"inbox/{carry_fb}.pdf", f"inbox/{carry_fb}.html"],
                        "sidecar_meta": f"inbox/{carry_fb}.meta.json",
                        "title": "Carry Second Owner",
                        "venue": None,
                        "published": None,
                        "doi": "10.1145/carry.second.owner",
                        "canonical_url": "https://doi.org/10.1145/carry.second.owner",
                        "publisher_hint": None,
                        "route_type": "manual_inbox",
                        "platform_id": "acm_dl",
                        "manual_only": True,
                        "proxy_url": None,
                        "last_fail_reason": None,
                        "status": "pending",
                    },
                ],
            }
            (q_topic / "candidates.jsonl").write_text("", encoding="utf-8")
            (q_topic / biblio.PAYWALL_QUEUE_FILE).write_text(
                json.dumps(q_carry, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            (q_topic / "inbox" / f"{carry_fb}.meta.json").write_text(
                json.dumps({
                    "name": carry_fb,
                    "url": "https://doi.org/10.1145/carry.second.owner",
                    "origin": "https://doi.org/10.1145/carry.second.owner",
                    "published": "",
                    "short_ok": False,
                }),
                encoding="utf-8",
            )
            regen_carry = biblio.build_paywall_queue(q_topic, now=FIXED_NOW)
            carry_by_doi = {it["doi"]: it for it in regen_carry["items"]}
            self.assertEqual(carry_by_doi["10.1145/carry.second.owner"]["expected_name"], carry_fb)
            first_en = carry_by_doi["10.1093/nar/carry.first.1"]["expected_name"]
            self.assertNotIn(first_en, ("shared-paper", carry_fb))
            self.assertEqual(
                json.loads((q_topic / "inbox" / f"{carry_fb}.meta.json").read_text(encoding="utf-8"))["origin"],
                "https://doi.org/10.1145/carry.second.owner",
            )
            self.assertEqual(
                json.loads((q_topic / "inbox" / f"{first_en}.meta.json").read_text(encoding="utf-8"))["origin"],
                "https://doi.org/10.1093/nar/carry.first.1",
            )

            # (d5) access.fetch_access で --doi と --name を渡した際、名前一致候補が別 DOI ならその OA URL を誤使用しないこと
            (q_topic / "candidates.jsonl").write_text(
                json.dumps({
                    "work_key": "doi:10.1145/oa.other.1",
                    "doi": "10.1145/oa.other.1",
                    "title": "Other OA Paper",
                    "primary_url": "https://doi.org/10.1145/oa.other.1",
                    "expected_source_name": "target-custom",
                    "is_oa": True,
                    "oa_urls": ["https://arxiv.org/pdf/2401.99999.pdf"],
                }) + "\n",
                encoding="utf-8",
            )
            oa_called_urls: list[str] = []

            def _spy_oa(_rt, _nm, urls, _orig, _pub, **_kw):
                oa_called_urls.extend(urls)
                return True

            access.fetch_access(
                q_topic,
                doi="10.1093/nar/target.manual.1",
                name="target-custom",
                oa_fetcher=_spy_oa,
                now=FIXED_NOW,
                sleep_fn=lambda _s: None,
            )
            self.assertEqual(oa_called_urls, [])

        # (e) クエリキー側に URL エンコードされた非公開ホスト/プロキシホストがある URL も秘匿されること
        encoded_key_url = "https://example.org/a?portal%2Emy-univ%2Eac%2Ejp=1&ezproxy%2Emy-univ%2Eac%2Ejp=2&ok=3"
        red_key = _core.redact_logged_url(encoded_key_url, institution_profile=prof)
        self.assertNotIn("my-univ", red_key.lower())
        self.assertIn("[REDACTED]=1", red_key)
        self.assertIn("[REDACTED]=2", red_key)
        self.assertIn("ok=3", red_key)


if __name__ == "__main__":
    unittest.main()
