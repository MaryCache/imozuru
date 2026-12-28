"""W2 scholar.py（7学術DB横断検索・重複除去・ネットワーク防御・秘密非露出）をオフライン検証する。"""

from __future__ import annotations

import contextlib
import http.client
import http.server
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "imozuru" / "scripts"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


sys.path.insert(0, str(SCRIPTS))
import _core  # noqa: E402
import corpus  # noqa: E402
import digest  # noqa: E402
import fetch  # noqa: E402
scholar = _load_module("imozuru_w2_scholar", SCRIPTS / "scholar.py")
portability = _load_module("imozuru_w2_portability", ROOT / "tests" / "test_portability.py")
docs_test = _load_module("imozuru_w2_docs", ROOT / "tests" / "test_docs.py")

FIXED_NOW = "2026-12-13T10:00:00+00:00"
MIDNIGHT_NOW = "2026-12-31T23:59:59+00:00"

# test_chain.py と同じサブプロセス差し替えランナー。本番コードにテスト判定分岐を入れず BASE_URLS のみ向ける。
_SUBPROCESS_RUNNER = """
import importlib.util, json, sys
script_path, base_map_json = sys.argv[1], sys.argv[2]
spec = importlib.util.spec_from_file_location("scholar_under_test", script_path)
mod = importlib.util.module_from_spec(spec)
sys.modules["scholar_under_test"] = mod
spec.loader.exec_module(mod)
mod.BASE_URLS.update(json.loads(base_map_json))
sys.exit(mod.main(sys.argv[3:]))
"""


def _build_seven_db_mock(other_port: int, mode: dict[str, str] | None = None):
    """7学術DBすべての実応答形式を返す手元モックサーバー。受けたリクエストと生ヘッダ名を記録する。"""
    behavior = {} if mode is None else mode
    requests_seen: list[dict[str, object]] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            raw_header_names = list(self.headers.keys())
            requests_seen.append({
                "path": parsed.path,
                "query": parsed.query,
                "header_names": raw_header_names,
                "x_api_key": self.headers.get("x-api-key"),
                "user_agent": self.headers.get("User-Agent"),
            })

            prefix = parsed.path.strip("/").split("/", 1)[0]
            act = behavior.get(prefix, "ok")
            if act == "429":
                self.send_response(429)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"error": "rate limit"}')
                return
            if act == "500":
                self.send_response(500)
                self.end_headers()
                return
            if act == "redirect_other_port":
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{other_port}/secret")
                self.end_headers()
                return
            if act == "redirect_evil_host":
                self.send_response(302)
                self.send_header("Location", "https://evil.example/steal")
                self.end_headers()
                return
            if act == "empty":
                self._send_empty(prefix, parsed.path)
                return
            if act == "xxe":
                xml_bomb = (
                    b'<?xml version="1.0"?>'
                    b'<!DOCTYPE foo [<!ENTITY xxe "EXPANDED">]>'
                    b"<feed><title>&xxe;</title></feed>"
                )
                self._write(200, "application/xml", xml_bomb)
                return
            if act == "corrupt_crossref_link":
                self._write_json({"message": {"items": [{"DOI": "10.1000/bad", "title": ["Bad"], "link": 1}]}})
                return
            if act == "incomplete_read":
                body = b'{"meta": {"count": 1}, "results": [{"id": "https://openalex.org/W1"'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body) + 100))
                self.end_headers()
                self.wfile.write(body)
                return

            if parsed.path == "/openalex/works":
                body = {
                    "meta": {"count": 2},
                    "results": [
                        {
                            "id": "https://openalex.org/W4390000000",
                            "doi": "https://doi.org/10.1038/s41593-024-01600-0",
                            "ids": {"pmid": "https://pubmed.ncbi.nlm.nih.gov/38500000"},
                            "display_name": "Cortical circuit dynamics during sensory decision-making",
                            "publication_year": 2024,
                            "publication_date": "2024-03-18",
                            "cited_by_count": 19,
                            "authorships": [
                                {"author": {"display_name": "Kenji Takahashi"}},
                                {"author": {"display_name": "Alice Smith"}},
                            ],
                            "primary_location": {
                                "landing_page_url": "https://www.nature.com/articles/s41593-024-01600-0",
                                "source": {
                                    "display_name": "Nature Neuroscience",
                                    "host_organization_name": "Springer Nature",
                                },
                            },
                            "biblio": {"volume": "27", "issue": "4", "first_page": "612", "last_page": "625"},
                            "open_access": {"is_oa": False, "oa_url": "https://sci-hub.se/10.1038/s41593-024-01600-0"},
                            "best_oa_location": None,
                            "locations": [
                                {"is_oa": True, "pdf_url": "https://sci-hub.se/pirate.pdf"},
                            ],
                            "abstract_inverted_index": {
                                "Decision-making": [0],
                                "in": [1],
                                "sensory": [2],
                                "cortex": [3],
                                "relies": [4],
                                "on": [5],
                                "dynamics.": [6],
                            },
                        },
                        {
                            "id": "https://openalex.org/W4390000001",
                            "doi": "https://doi.org/10.48550/arXiv.2401.12345",
                            "display_name": "Neural manifold geometry in prefrontal networks",
                            "publication_year": 2024,
                            "publication_date": "2024-01-22",
                            "cited_by_count": 7,
                            "authorships": [{"author": {"display_name": "Haruka Sato"}}],
                            "open_access": {"is_oa": True, "oa_url": "https://arxiv.org/pdf/2401.12345.pdf"},
                            "best_oa_location": {"is_oa": True, "pdf_url": "https://arxiv.org/pdf/2401.12345.pdf"},
                            "abstract_inverted_index": {"Prefrontal": [0], "geometry": [1], "analysis.": [2]},
                        },
                    ],
                }
                self._write_json(body)
            elif parsed.path == "/crossref/works":
                body = {
                    "message": {
                        "items": [
                            {
                                "DOI": "10.1038/s41593-024-01600-0",
                                "title": ["Cortical circuit dynamics &amp; sensory decision-making"],
                                "container-title": ["Nature Neuroscience"],
                                "author": [
                                    {"family": "Takahashi", "given": "Kenji"},
                                    {"family": "Smith", "given": "Alice"},
                                ],
                                "published-print": {"date-parts": [[2024, 3, 18]]},
                                "volume": "27",
                                "issue": "4",
                                "page": "612-625",
                                "is-referenced-by-count": 17,
                                "abstract": "<jats:title>Abstract</jats:title><jats:p>Decision-making in sensory cortex relies on dynamics and recurrent loops.</jats:p>",
                                "link": [
                                    {
                                        "URL": "https://link.springer.com/content/pdf/10.1038/s41593-024-01600-0.pdf",
                                        "content-type": "application/pdf",
                                        "intended-application": "text-mining",
                                    },
                                    {
                                        "URL": "https://libgen.rs/pirate.pdf",
                                        "content-type": "application/pdf",
                                        "intended-application": "text-mining",
                                    },
                                ],
                            },
                            {
                                "DOI": "10.11247/jssst.41.2_15",
                                "title": ["大脳皮質回路モデルにおける感覚統合の数理解析"],
                                "container-title": ["コンピュータソフトウェア"],
                                "author": [{"family": "山田", "given": "太郎"}],
                                "issued": {"date-parts": [[2024, 5]]},
                                "abstract": "<jats:p>J-STAGE 側の欠落抄録を Crossref で補完する日本語抄録テキスト。</jats:p>",
                            },
                        ]
                    }
                }
                self._write_json(body)
            elif parsed.path == "/pubmed/esearch.fcgi":
                self._write_json({"esearchresult": {"count": "1", "idlist": ["38500000"]}})
            elif parsed.path == "/pubmed/efetch.fcgi":
                xml = (
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    "<PubmedArticleSet><PubmedArticle>"
                    "<MedlineCitation><PMID>38500000</PMID>"
                    "<Article><Journal><JournalIssue><Volume>27</Volume><Issue>4</Issue>"
                    "<PubDate><Year>2024</Year><Month>Mar</Month><Day>18</Day></PubDate></JournalIssue>"
                    "<Title>Nature Neuroscience</Title></Journal>"
                    "<ArticleTitle>Cortical circuit dynamics during sensory decision-making</ArticleTitle>"
                    "<Pagination><MedlinePgn>612-625</MedlinePgn></Pagination>"
                    "<Abstract>"
                    '<AbstractText Label="BACKGROUND">Sensory circuits integrate noisy evidence.</AbstractText>'
                    '<AbstractText Label="RESULTS">Recurrent cortical dynamics drive choices.</AbstractText>'
                    "</Abstract>"
                    "<AuthorList>"
                    "<Author><LastName>Takahashi</LastName><ForeName>Kenji</ForeName></Author>"
                    "<Author><LastName>Smith</LastName><ForeName>Alice</ForeName></Author>"
                    "</AuthorList></Article></MedlineCitation>"
                    "<PubmedData><ArticleIdList>"
                    '<ArticleId IdType="pubmed">38500000</ArticleId>'
                    '<ArticleId IdType="doi">10.1038/s41593-024-01600-0</ArticleId>'
                    "</ArticleIdList></PubmedData>"
                    "</PubmedArticle></PubmedArticleSet>"
                ).encode("utf-8")
                self._write(200, "application/xml; charset=utf-8", xml)
            elif parsed.path == "/s2/paper/search":
                body = {
                    "total": 1,
                    "data": [
                        {
                            "paperId": "abcdef123456",
                            "externalIds": {"DOI": "10.1038/s41593-024-01600-0", "PubMed": "38500000"},
                            "title": "Cortical circuit dynamics during sensory decision-making",
                            "abstract": "Short S2 summary.",
                            "year": 2024,
                            "venue": "Nature Neuroscience",
                            "citationCount": 22,
                            "isOpenAccess": False,
                            "openAccessPdf": None,
                            "authors": [{"name": "Kenji Takahashi"}, {"name": "Alice Smith"}],
                            "publicationDate": "2024-03-18",
                        }
                    ],
                }
                self._write_json(body)
            elif parsed.path == "/arxiv/api/query":
                xml = (
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">'
                    "<entry>"
                    "<id>http://arxiv.org/abs/2401.12345v2</id>"
                    "<published>2024-01-22T09:00:00Z</published>"
                    "<title>Neural manifold geometry in prefrontal networks</title>"
                    "<summary>Detailed arXiv abstract for neural manifold geometry in prefrontal networks.</summary>"
                    "<author><name>Haruka Sato</name></author>"
                    '<link href="http://arxiv.org/pdf/2401.12345v2" rel="related" title="pdf" type="application/pdf"/>'
                    "</entry></feed>"
                ).encode("utf-8")
                self._write(200, "application/atom+xml; charset=utf-8", xml)
            elif parsed.path == "/jstage/searchapi/do":
                xml = (
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:prism="http://prismstandard.org/namespaces/basic/2.0/">'
                    "<result><status>0</status></result>"
                    "<entry>"
                    "<article_title><ja>大脳皮質回路モデルにおける感覚統合の数理解析</ja></article_title>"
                    "<material_title><ja>コンピュータソフトウェア</ja></material_title>"
                    "<author><ja><name>山田 太郎</name></ja></author>"
                    "<prism:doi>10.11247/jssst.41.2_15</prism:doi>"
                    "<prism:volume>41</prism:volume>"
                    "<prism:number>2</prism:number>"
                    "<prism:startingPage>15</prism:startingPage>"
                    "<prism:endingPage>28</prism:endingPage>"
                    "<pubyear>2024</pubyear>"
                    "<article_link><ja>https://www.jstage.jst.go.jp/article/jssst/41/2/41_2_15/_article/-char/ja</ja></article_link>"
                    "</entry></feed>"
                ).encode("utf-8")
                self._write(200, "application/xml; charset=utf-8", xml)
            elif parsed.path == "/cinii/opensearch/v2/articles":
                body = {
                    "@context": "https://cir.nii.ac.jp/context/v2",
                    "items": [
                        {
                            "@id": "https://cir.nii.ac.jp/crid/1390001234567890",
                            "title": "和文紀要における感覚意思決定過程の実験的検討",
                            "dc:creator": ["鈴木 一郎"],
                            "prism:publicationName": "認知科学紀要",
                            "prism:publicationDate": "2024-06-01",
                            "prism:volume": "12",
                            "prism:startingPage": "1",
                            "prism:endingPage": "14",
                            "dc:identifier": [{"@type": "cir:CRID", "@value": "1390001234567890"}],
                            "description": "DOIを持たない国内紀要論文の抄録。",
                        }
                    ],
                }
                self._write_json(body)
            else:
                self.send_error(404)

        def _send_empty(self, prefix: str, path: str) -> None:
            if prefix == "openalex":
                self._write_json({"meta": {"count": 0}, "results": []})
            elif prefix == "crossref":
                self._write_json({"message": {"items": []}})
            elif path.endswith("/esearch.fcgi"):
                self._write_json({"esearchresult": {"count": "0", "idlist": []}})
            elif prefix == "s2":
                self._write_json({"total": 0, "data": []})
            elif prefix in ("arxiv", "jstage"):
                self._write(200, "application/xml", b'<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"/>')
            elif prefix == "cinii":
                self._write_json({"items": []})
            else:
                self.send_error(404)

        def _write_json(self, obj: object) -> None:
            self._write(200, "application/json; charset=utf-8", json.dumps(obj, ensure_ascii=False).encode("utf-8"))

        def _write(self, status: int, ctype: str, raw: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *args: object) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, requests_seen


class ScholarSevenDbIntegrationTests(unittest.TestCase):
    """7学術DBすべての応答解析・重複除去・ヘッダ規約・秘密非露出を検証する。"""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.topic = Path(tmp.name) / "topic"
        (self.topic / "sources").mkdir(parents=True)

        self.other_server, self.other_hits = _build_seven_db_mock(0)
        self.addCleanup(self.other_server.server_close)
        self.addCleanup(self.other_server.shutdown)

        self.mode: dict[str, str] = {}
        self.server, self.requests_seen = _build_seven_db_mock(
            self.other_server.server_address[1], self.mode
        )
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

        port = self.server.server_address[1]
        self.base_urls = {db: f"http://127.0.0.1:{port}/{db}" for db in scholar.ALL_DBS}

    def test_all_seven_dbs_merge_dedup_strip_pirates_and_preserve_s2_lowercase_header(self) -> None:
        env = {
            "IMOZURU_MAILTO": "researcher@example.org",
            "IMOZURU_OPENALEX_API_KEY": "OA_SECRET_TOKEN_111",
            "IMOZURU_NCBI_API_KEY": "NCBI_SECRET_TOKEN_222",
            "IMOZURU_S2_API_KEY": "S2_SECRET_TOKEN_333",
            "IMOZURU_CINII_APPID": "CINII_SECRET_APPID_444",
            "IMOZURU_ALLOW_PRIVATE": "",
        }
        with patch.dict(os.environ, env, clear=False):
            report = scholar.search_databases(
                "cortical circuit sensory decision-making",
                dbs=scholar.ALL_DBS,
                limit=10,
                now=FIXED_NOW,
                round_num=1,
                base_urls=self.base_urls,
                sleep_fn=lambda _s: None,
            )

        # 生ヒット: openalex(2) + crossref(2) + pubmed(1) + s2(1) + arxiv(1) + jstage(1) + cinii(1) = 9件
        # ユニーク: Nature Neurosci論文(4DB統合) + arXiv論文(OpenAlex arXiv DOI と arXiv URL 統合) + J-STAGE論文(Crossref抄録補完) + CiNii単独 = 4件
        self.assertEqual(report.dedup_stats.raw_total, 9)
        self.assertEqual(report.dedup_stats.unique_total, 4)
        self.assertEqual(report.dedup_stats.duplicates_removed, 5)

        by_wk = {str(c["work_key"]): c for c in report.candidates}
        self.assertIn("doi:10.1038/s41593-024-01600-0", by_wk)
        self.assertIn("arxiv:2401.12345", by_wk)
        self.assertIn("doi:10.11247/jssst.41.2_15", by_wk)
        self.assertIn("crid:1390001234567890", by_wk)

        nat = by_wk["doi:10.1038/s41593-024-01600-0"]
        self.assertEqual(set(nat["found_in_dbs"]), {"crossref", "pubmed", "openalex", "s2"})  # type: ignore[arg-type]
        self.assertEqual(nat["publisher_hint"], "springer_nature")
        self.assertEqual(nat["expected_source_name"], "takahashi-2024-cortical-circuit-dynamics")
        self.assertEqual(nat["cited_by"], {"crossref": 17, "openalex": 19, "s2": 22})
        # 海賊版ドメイン（sci-hub.se / libgen.rs）が oa_urls にも tdm_links にも一切入らないこと
        self.assertEqual(nat["oa_urls"], [])
        self.assertFalse(nat["is_oa"])
        self.assertEqual(
            nat["tdm_links"],
            [{"url": "https://link.springer.com/content/pdf/10.1038/s41593-024-01600-0.pdf", "content_type": "application/pdf"}],
        )

        # J-STAGE で空だった abstract が Crossref 側の日本語抄録で補完されること
        jst = by_wk["doi:10.11247/jssst.41.2_15"]
        self.assertIn("Crossref で補完する日本語抄録テキスト", str(jst["abstract"]))
        self.assertEqual(set(jst["found_in_dbs"]), {"crossref", "jstage"})  # type: ignore[arg-type]

        # Semantic Scholar への実送信ヘッダ名が小文字の x-api-key であること
        s2_reqs = [r for r in self.requests_seen if str(r["path"]).startswith("/s2/")]
        self.assertEqual(len(s2_reqs), 1)
        self.assertIn("x-api-key", s2_reqs[0]["header_names"])  # type: ignore[arg-type]
        self.assertEqual(s2_reqs[0]["x_api_key"], "S2_SECRET_TOKEN_333")

        # 4種の秘密鍵がレポート JSON のどこにも平文で残らないこと
        serialized = json.dumps(report.to_dict(), ensure_ascii=False)
        for secret in ("OA_SECRET_TOKEN_111", "NCBI_SECRET_TOKEN_222", "S2_SECRET_TOKEN_333", "CINII_SECRET_APPID_444"):
            self.assertNotIn(secret, serialized)

    def test_cinii_without_appid_skips_network_and_emits_single_line_guidance(self) -> None:
        stderr_buf = io.StringIO()
        env = dict(os.environ)
        env.pop("IMOZURU_CINII_APPID", None)
        with patch.dict(os.environ, env, clear=True), contextlib.redirect_stderr(stderr_buf):
            report = scholar.search_databases(
                "感覚統合",
                dbs=scholar.PRESETS["ja"],
                limit=5,
                now=FIXED_NOW,
                base_urls=self.base_urls,
                sleep_fn=lambda _s: None,
            )

        self.assertEqual(report.provider_statuses["cinii"], "skipped_no_appid")
        self.assertEqual(report.provider_errors, [])
        cinii_reqs = [r for r in self.requests_seen if str(r["path"]).startswith("/cinii/")]
        self.assertEqual(cinii_reqs, [])
        err_lines = [line for line in stderr_buf.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(err_lines), 1)
        self.assertIn("IMOZURU_CINII_APPID", err_lines[0])

    def test_openalex_unauthenticated_429_degrades_gracefully_with_api_key_hint(self) -> None:
        self.mode["openalex"] = "429"
        stderr_buf = io.StringIO()
        env = {k: v for k, v in os.environ.items() if k != "IMOZURU_OPENALEX_API_KEY"}
        with patch.dict(os.environ, env, clear=True), contextlib.redirect_stderr(stderr_buf):
            report = scholar.search_databases(
                "cortical circuit",
                dbs=("openalex", "pubmed"),
                limit=5,
                now=FIXED_NOW,
                base_urls=self.base_urls,
                sleep_fn=lambda _s: None,
            )

        self.assertEqual(report.provider_statuses["openalex"], "error")
        self.assertEqual(report.provider_statuses["pubmed"], "ok")
        self.assertEqual(len(report.candidates), 1)
        self.assertEqual(len(report.provider_errors), 1)
        self.assertIn("IMOZURU_OPENALEX_API_KEY", str(report.provider_errors[0]["note"]))
        err_lines = [line for line in stderr_buf.getvalue().splitlines() if "IMOZURU_OPENALEX_API_KEY" in line]
        self.assertEqual(len(err_lines), 1)

    def test_redirect_to_other_port_or_host_is_refused_without_contacting_target(self) -> None:
        for redirect_mode in ("redirect_other_port", "redirect_evil_host"):
            with self.subTest(mode=redirect_mode):
                self.mode["openalex"] = redirect_mode
                report = scholar.search_databases(
                    "redirect test",
                    dbs=("openalex", "arxiv"),
                    limit=5,
                    now=FIXED_NOW,
                    base_urls=self.base_urls,
                    sleep_fn=lambda _s: None,
                )
                self.assertEqual(report.provider_statuses["openalex"], "error")
                self.assertEqual(report.provider_statuses["arxiv"], "ok")
                self.assertEqual(self.other_hits, [])

    def test_production_https_enforces_dns_pinning_against_loopback_rebinding(self) -> None:
        dial_mock = []
        with patch.object(fetch, "resolve", return_value=["127.0.0.1"]), \
                patch.object(fetch, "_dial", side_effect=lambda *a: dial_mock.append(a)), \
                patch.dict(os.environ, {"IMOZURU_ALLOW_PRIVATE": ""}):
            report = scholar.search_databases(
                "dns rebinding probe",
                dbs=("arxiv",),
                limit=3,
                now=FIXED_NOW,
                sleep_fn=lambda _s: None,
            )
        self.assertEqual(report.provider_statuses["arxiv"], "error")
        self.assertEqual(dial_mock, [])

    def test_xml_entity_declaration_is_rejected_across_xml_providers(self) -> None:
        for xml_db in ("arxiv", "jstage"):
            with self.subTest(db=xml_db):
                self.mode.clear()
                self.mode[xml_db] = "xxe"
                report = scholar.search_databases(
                    "xxe probe",
                    dbs=(xml_db,),
                    limit=3,
                    now=FIXED_NOW,
                    base_urls=self.base_urls,
                    sleep_fn=lambda _s: None,
                )
                self.assertEqual(report.provider_statuses[xml_db], "error")
                self.assertEqual(report.candidates, [])
                self.assertIn("ENTITY", str(report.provider_errors[0]["note"]))

    def test_zero_hit_boundary_returns_empty_candidates_without_efetch(self) -> None:
        for db_name in scholar.ALL_DBS:
            self.mode[db_name] = "empty"
        with patch.dict(os.environ, {"IMOZURU_CINII_APPID": "DUMMY_APPID"}):
            report = scholar.search_databases(
                "nonexistent term xyz",
                dbs=scholar.ALL_DBS,
                limit=1,
                now=MIDNIGHT_NOW,
                base_urls=self.base_urls,
                sleep_fn=lambda _s: None,
            )
        self.assertEqual(report.candidates, [])
        self.assertEqual(report.dedup_stats.raw_total, 0)
        self.assertEqual(report.dedup_stats.unique_total, 0)
        self.assertFalse(any(str(r["path"]).endswith("/efetch.fcgi") for r in self.requests_seen))

    def test_subprocess_cli_log_integrates_with_digest_and_corpus_idempotently(self) -> None:
        env = {
            **os.environ,
            "NO_PROXY": "127.0.0.1,localhost",
            "no_proxy": "127.0.0.1,localhost",
            "IMOZURU_NCBI_API_KEY": "SUBPROC_SECRET_999",
        }
        env.pop("IMOZURU_CINII_APPID", None)

        cmd = [
            sys.executable, "-I", "-X", "warn_default_encoding", "-W", "error::EncodingWarning",
            "-c", _SUBPROCESS_RUNNER,
            str(SCRIPTS / "scholar.py"),
            json.dumps(self.base_urls),
            "search", "cortical circuit",
            "--db", "openalex,crossref,pubmed,cinii",
            "--limit", "5",
            "--topic", str(self.topic),
            "--log", "--round", "1", "--route", "R2",
            "--now", FIXED_NOW,
            "--json",
        ]
        first = subprocess.run(cmd, env=env, capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertNotIn("SUBPROC_SECRET_999", first.stdout + first.stderr)

        # 同じ検索を2回走らせても candidates.jsonl のユニーク件数は増えず冪等に保たれる。
        second = subprocess.run(cmd, env=env, capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(second.returncode, 0, second.stderr)

        cand_lines = (self.topic / "candidates.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(cand_lines), 3)

        query_rows = [
            json.loads(line)
            for line in (self.topic / "queries.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual(len(query_rows), 8)
        for row in query_rows:
            normalized = digest.normalize_record(row, None, None)
            self.assertEqual(normalized["by"], "scholar.py")
            self.assertEqual(normalized["route"], "R2")
            self.assertNotIn("SUBPROC_SECRET_999", json.dumps(row, ensure_ascii=False))

        states = corpus.resolve_url_states(self.topic)
        self.assertGreaterEqual(states["counts"]["candidate"], 3)

    def test_all_providers_failing_returns_exit_code_one(self) -> None:
        self.mode["openalex"] = "500"
        self.mode["crossref"] = "500"
        cmd = [
            sys.executable, "-I", "-c", _SUBPROCESS_RUNNER,
            str(SCRIPTS / "scholar.py"),
            json.dumps(self.base_urls),
            "search", "failure case",
            "--db", "openalex,crossref",
        ]
        done = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(done.returncode, 1)

    def test_imozuru_mailto_sent_on_wire_but_redacted_in_logs_and_report(self) -> None:
        secret_mailto = "researcher.privacy@example.ac.jp"
        with patch.dict(os.environ, {"IMOZURU_MAILTO": secret_mailto}):
            report = scholar.search_databases(
                "cortical circuit",
                dbs=("crossref", "pubmed", "openalex"),
                limit=5,
                now=FIXED_NOW,
                round_num=1,
                base_urls=self.base_urls,
                sleep_fn=lambda _s: None,
            )
            scholar.append_search_logs(self.topic, report, round_num=1)

        # 実通信では Crossref/OpenAlex の mailto と PubMed の email が送信されていること
        cr_reqs = [r for r in self.requests_seen if r["path"] == "/crossref/works"]
        pm_reqs = [r for r in self.requests_seen if r["path"] == "/pubmed/esearch.fcgi"]
        self.assertTrue(cr_reqs and "mailto=" in str(cr_reqs[0]["query"]))
        self.assertTrue(pm_reqs and "email=" in str(pm_reqs[0]["query"]))

        # SearchReport および queries.jsonl にはメールアドレスが一切残らないこと
        report_json = json.dumps(report.to_dict(), ensure_ascii=False)
        queries_text = (self.topic / "queries.jsonl").read_text(encoding="utf-8")
        self.assertNotIn(secret_mailto, report_json)
        self.assertNotIn(secret_mailto, queries_text)
        self.assertIn("mailto=[REDACTED]", queries_text)
        self.assertIn("email=[REDACTED]", queries_text)

    def test_corrupt_provider_json_and_incomplete_read_degrade_only_failing_db(self) -> None:
        self.mode["crossref"] = "corrupt_crossref_link"
        self.mode["openalex"] = "incomplete_read"
        report = scholar.search_databases(
            "cortical circuit",
            dbs=("openalex", "crossref", "pubmed"),
            limit=5,
            now=FIXED_NOW,
            round_num=1,
            base_urls=self.base_urls,
            sleep_fn=lambda _s: None,
        )
        scholar.append_search_logs(self.topic, report, round_num=1)

        self.assertEqual(report.provider_statuses["crossref"], "error")
        self.assertEqual(report.provider_statuses["openalex"], "error")
        self.assertEqual(report.provider_statuses["pubmed"], "ok")
        self.assertEqual(len(report.candidates), 1)
        self.assertEqual(report.candidates[0]["doi"], "10.1038/s41593-024-01600-0")

        err_dbs = {e["where"] for e in report.provider_errors}
        self.assertEqual(err_dbs, {"crossref", "openalex"})
        queries_rows = [
            json.loads(line) for line in (self.topic / "queries.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        deadend_dbs = {
            d["where"]
            for row in queries_rows
            for d in (row.get("deadends") or [])
        }
        self.assertEqual(deadend_dbs, {"crossref", "openalex"})


class DeduplicationAndBoundaryUnitTests(unittest.TestCase):
    """重複除去の短題誤統合防止・境界値・Bidi拒否・chain.py の IMOZURU_MAILTO 反映を検証する。"""

    def test_short_generic_titles_are_not_merged_across_authors_or_issues(self) -> None:
        records = [
            {
                "db": "jstage",
                "doi": None,
                "external_ids": {},
                "title": "Editorial",
                "authors": [{"family": "Tanaka", "given": "Ken"}],
                "year": 2024,
                "primary_url": "https://www.jstage.jst.go.jp/article/a/1/1/_article",
            },
            {
                "db": "cinii",
                "doi": None,
                "external_ids": {},
                "title": "Editorial",
                "authors": [{"family": "Tanaka", "given": "Ken"}],
                "year": 2024,
                "primary_url": "https://cir.nii.ac.jp/crid/9990001",
            },
            {
                "db": "jstage",
                "doi": None,
                "external_ids": {},
                "title": "序論",
                "authors": [{"family": "佐藤", "given": "花子"}],
                "year": 2024,
                "primary_url": "https://www.jstage.jst.go.jp/article/b/1/1/_article",
            },
            {
                "db": "cinii",
                "doi": None,
                "external_ids": {},
                "title": "序論",
                "authors": [{"family": "鈴木", "given": "次郎"}],
                "year": 2024,
                "primary_url": "https://cir.nii.ac.jp/crid/9990002",
            },
        ]
        unified, stats = scholar.deduplicate_records(records, now=FIXED_NOW)
        self.assertEqual(stats.unique_total, 4)
        self.assertEqual(stats.duplicates_removed, 0)
        names = [str(c["expected_source_name"]) for c in unified]
        self.assertEqual(len(set(names)), 4)
        self.assertTrue(all(fetch.valid_source_name(n) for n in names))

    def test_substantive_title_author_year_merges_doi_less_domestic_papers(self) -> None:
        records = [
            {
                "db": "jstage",
                "doi": None,
                "external_ids": {},
                "title": "近世城下町における水運ネットワークの空間構造分析",
                "authors": [{"family": "高橋", "given": "健二"}],
                "year": 2023,
                "abstract": "",
                "primary_url": "https://www.jstage.jst.go.jp/article/hist/10/1/10_1/_article",
            },
            {
                "db": "cinii",
                "doi": None,
                "external_ids": {"crid": "152000999"},
                "title": "近世城下町における水運ネットワークの空間構造分析",
                "authors": [{"family": "高橋", "given": "健二"}],
                "year": 2023,
                "abstract": "CiNii 側に登録された和文抄録。",
                "primary_url": "https://cir.nii.ac.jp/crid/152000999",
            },
        ]
        unified, stats = scholar.deduplicate_records(records, now=FIXED_NOW)
        self.assertEqual(stats.unique_total, 1)
        self.assertEqual(unified[0]["abstract"], "CiNii 側に登録された和文抄録。")
        self.assertEqual(set(unified[0]["found_in_dbs"]), {"jstage", "cinii"})  # type: ignore[arg-type]

    def test_cli_rejects_invalid_boundaries_and_bidi_controls_with_exit_code_two(self) -> None:
        bad_argvs = [
            ["search", ""],
            ["search", "bad\u202equery"],
            ["search", "bad\x00query"],
            ["search", "valid", "--limit", "0"],
            ["search", "valid", "--limit", "101"],
            ["search", "valid", "--limit", "\u00b2"],
            ["search", "valid", "--year-from", "2025", "--year-to", "2020"],
            ["search", "valid", "--log"],
            ["search", "valid", "--db", "unknown_db"],
            ["search", "valid", "--lim", "5"],
        ]
        for argv in bad_argvs:
            with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    scholar.main(argv)
                self.assertEqual(ctx.exception.code, 2)

    def test_zwj_and_variation_selectors_survive_sanitization(self) -> None:
        sample = "研究者\u200d🔬\ufe0fと葛\ufe00飾\u202e\x1b[31m"
        cleaned = scholar.sanitize_metadata_text(sample)
        self.assertIn("\u200d", cleaned)
        self.assertIn("\ufe0f", cleaned)
        self.assertNotIn("\u202e", cleaned)
        self.assertNotIn("\x1b", cleaned)

    def test_chain_reflects_imozuru_mailto_only_when_valid(self) -> None:
        chain_mod = _load_module("imozuru_chain_mailto_test", SCRIPTS / "chain.py")
        captured_ua: list[str] = []

        class FakeResp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_open(req, timeout=60):
            captured_ua.append(req.get_header("User-agent") or "")
            return FakeResp(b'{"results": []}')

        with patch.object(chain_mod._OPENER, "open", side_effect=fake_open):
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("IMOZURU_MAILTO", None)
                chain_mod.get("/works")
            with patch.dict(os.environ, {"IMOZURU_MAILTO": "polite@example.org"}):
                chain_mod.get("/works")
            with patch.dict(os.environ, {"IMOZURU_MAILTO": "bad\r\nheader@example.org"}):
                chain_mod.get("/works")

        self.assertEqual(captured_ua[0], "imozuru (mailto omitted)")
        self.assertEqual(captured_ua[1], "imozuru (mailto:polite@example.org)")
        self.assertEqual(captured_ua[2], "imozuru (mailto omitted)")

    def test_save_candidates_merges_across_rounds_and_promotes_work_key_on_doi(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            topic = Path(tmp) / "topic"
            topic.mkdir(parents=True)

            round1 = [
                {
                    "schema_version": 1,
                    "work_key": "pmid:38500099",
                    "doi": None,
                    "external_ids": {"pmid": "38500099", "pmcid": None, "arxiv": None, "openalex": None, "crid": None},
                    "title": "Longitudinal cortical plasticity during auditory learning",
                    "authors": [{"family": "Tanaka", "given": "Kenji"}],
                    "year": 2024,
                    "published": "2024-02-01",
                    "venue": "Journal of Neuroscience",
                    "abstract": "Short round 1 abstract.",
                    "is_oa": False,
                    "primary_url": "https://pubmed.ncbi.nlm.nih.gov/38500099/",
                    "oa_urls": [],
                    "found_in_dbs": ["pubmed"],
                    "expected_source_name": "tanaka-2024-longitudinal-cortical-plasticity",
                }
            ]
            self.assertEqual(scholar.save_candidates(topic, round1), 1)

            round2 = [
                {
                    "schema_version": 1,
                    "work_key": "doi:10.1523/jneurosci.0099-24.2024",
                    "doi": "10.1523/jneurosci.0099-24.2024",
                    "external_ids": {"pmid": "38500099", "pmcid": None, "arxiv": None, "openalex": None, "crid": None},
                    "title": "Longitudinal cortical plasticity during auditory learning",
                    "authors": [{"family": "Tanaka", "given": "Kenji"}],
                    "year": 2024,
                    "published": "2024-02-01",
                    "venue": "Journal of Neuroscience",
                    "abstract": "Expanded round 2 abstract from Crossref and OpenAlex.",
                    "is_oa": True,
                    "primary_url": "https://doi.org/10.1523/jneurosci.0099-24.2024",
                    "oa_urls": ["https://europepmc.org/articles/PMC9999999"],
                    "found_in_dbs": ["crossref", "openalex"],
                    "expected_source_name": "tanaka-2024-longitudinal-cortical-plasticity",
                },
                # 同じ著者・似題でも異なる DOI の別論文は統合しないこと
                {
                    "schema_version": 1,
                    "work_key": "doi:10.1523/jneurosci.0100-24.2024",
                    "doi": "10.1523/jneurosci.0100-24.2024",
                    "external_ids": {"pmid": "38500100", "pmcid": None, "arxiv": None, "openalex": None, "crid": None},
                    "title": "Erratum: Longitudinal cortical plasticity during auditory learning",
                    "authors": [{"family": "Tanaka", "given": "Kenji"}],
                    "year": 2024,
                    "published": "2024-03-01",
                    "venue": "Journal of Neuroscience",
                    "abstract": "",
                    "is_oa": False,
                    "primary_url": "https://doi.org/10.1523/jneurosci.0100-24.2024",
                    "oa_urls": [],
                    "found_in_dbs": ["crossref"],
                    "expected_source_name": "tanaka-2024-erratum-longitudinal",
                },
            ]
            self.assertEqual(scholar.save_candidates(topic, round2), 2)

            rows = [
                json.loads(line)
                for line in (topic / "candidates.jsonl").read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual(len(rows), 2)
            merged = rows[0]
            self.assertEqual(merged["work_key"], "doi:10.1523/jneurosci.0099-24.2024")
            self.assertEqual(merged["doi"], "10.1523/jneurosci.0099-24.2024")
            self.assertEqual(merged["primary_url"], "https://doi.org/10.1523/jneurosci.0099-24.2024")
            self.assertEqual(merged["found_in_dbs"], ["pubmed", "crossref", "openalex"])
            self.assertTrue(merged["is_oa"])

    def test_portability_and_invisible_character_compliance(self) -> None:
        self.assertEqual(portability.omitted_encoding_calls(SCRIPTS), [])
        own_omitted = [
            call for call in portability.omitted_encoding_calls(ROOT / "tests")
            if call.startswith(f"{Path(__file__).name}:")
        ]
        self.assertEqual(own_omitted, [])
        for target in (SCRIPTS / "scholar.py", Path(__file__)):
            raw_text = target.read_text(encoding="utf-8")
            self.assertIsNone(docs_test.INVISIBLE_RE.search(raw_text), f"{target.name} に禁止不可視文字が含まれる")
            self.assertEqual(
                re.findall(r"#\s*(?:TODO|FIXME|HACK)\b", raw_text),
                [],
                f"{target.name} に未完了マーカーが残っている",
            )



# --- 大学図書館DBカタログ（426件）と検索URL（通信しない発見補助） ---
NOW = "2026-12-25T00:00:00+00:00"

class CatalogTests(unittest.TestCase):
    def test_major_families_present(self) -> None:
        ids = {p.id for p in _core.PLATFORMS}
        for expected in (
            "ebscohost", "proquest", "gale", "elsevier_sciencedirect",
            "springer_nature", "wiley", "taylor_francis", "sage",
            "oxford_academic", "cambridge_core", "ieee_xplore", "acm_dl",
            "jstor", "web_of_science", "scopus", "pubmed_pmc", "cinii",
            "jstage", "nikkei_telecon", "asahi_cross_search",
        ):
            self.assertIn(expected, ids)

    def test_route_types_are_valid(self) -> None:
        for p in _core.PLATFORMS:
            self.assertIn(p.primary_route, _core.ROUTE_TYPES, p.id)

    def test_tdm_only_for_access_supported_publishers(self) -> None:
        tdm = {p.id for p in _core.PLATFORMS if p.primary_route == _core.ROUTE_TDM}
        self.assertEqual(
            tdm, {"elsevier_sciencedirect", "springer_nature", "wiley",
                  "nature", "cell_press"})

    def test_domestic_dbs_are_manual(self) -> None:
        for pid in ("nikkei_telecon", "asahi_cross_search", "ichushi", "jdream",
                    "yomidas", "maisaku", "medical_online"):
            self.assertEqual(_core._BY_ID[pid].primary_route, _core.ROUTE_MANUAL)

    def test_catalog_search_and_route_filter(self) -> None:
        hits = _core.platform_catalog_search("ebsco")
        self.assertEqual([p.id for p in hits], ["ebscohost"])
        hits = _core.platform_catalog_search("日経")
        self.assertEqual([p.id for p in hits], ["nikkei_telecon"])
        oa = _core.platform_catalog_search(route=_core.ROUTE_OA)
        self.assertTrue({"pubmed_pmc", "cinii", "jstage", "pnas", "arxiv"}
                        <= {p.id for p in oa})
        self.assertGreater(len(oa), 5)

    def test_name_matching_is_exact_not_partial(self) -> None:
        self.assertEqual(_core.find_platform_by_name("EBSCOhost").id, "ebscohost")
        self.assertEqual(_core.find_platform_by_name("IEEE Xplore").id, "ieee_xplore")
        self.assertEqual(_core.find_platform_by_name("朝日新聞クロスサーチ").id,
                         "asahi_cross_search")
        self.assertIsNone(_core.find_platform_by_name("ebs"))
        self.assertIsNone(_core.find_platform_by_name("unknown db"))


class SearchUrlTests(unittest.TestCase):
    def test_major_platform_search_urls(self) -> None:
        cases = {
            "ScienceDirect": "sciencedirect.com/search?qs=EEG%20decoding",
            "SpringerLink": "link.springer.com/search?query=EEG%20decoding",
            "Wiley": "onlinelibrary.wiley.com/action/doSearch?AllField=EEG%20decoding",
            "IEEE Xplore": "ieeexplore.ieee.org/search/searchresult.jsp?queryText=EEG%20decoding",
            "ACM": "dl.acm.org/action/doSearch?AllField=EEG%20decoding",
            "JSTOR": "jstor.org/action/doBasicSearch?Query=EEG%20decoding",
            "PubMed": "pubmed.ncbi.nlm.nih.gov/?term=EEG%20decoding",
            "CiNii": "cir.nii.ac.jp/all?q=EEG%20decoding",
            "J-STAGE": "jstage.jst.go.jp/result/global/-char/ja?globalSearchKey=EEG%20decoding",
            "EBSCOhost": "search.ebscohost.com/login.aspx?direct=true&bquery=EEG%20decoding",
        }
        for name, fragment in cases.items():
            platform = _core.find_platform_by_name(name)
            self.assertIsNotNone(platform, name)
            url = _core.build_search_url(platform, "EEG decoding")
            self.assertIn(fragment, url, name)

    def test_no_deep_link_platforms_return_none(self) -> None:
        for name in ("Web of Science", "Scopus", "Gale", "日経テレコン",
                     "朝日新聞クロスサーチ"):
            platform = _core.find_platform_by_name(name)
            self.assertIsNone(_core.build_search_url(platform, "query"), name)


class Catalog426Tests(unittest.TestCase):
    def test_catalog_has_426_entries(self) -> None:
        entries = _core.load_catalog()
        self.assertEqual(len(entries), 426)
        self.assertEqual(len(_core.catalog_search()), 426)
        self.assertEqual(len(_core.load_publisher_routes()), 34)
        for e in entries:
            self.assertEqual(e["auth_host"], "institutional_auth")

    def test_catalog_search_by_platform_and_hint(self) -> None:
        hits = _core.catalog_search("EBSCOhost")
        self.assertGreaterEqual(len(hits), 21)
        manual = _core.catalog_search(route_hint="manual_only")
        self.assertEqual(len(manual), 4)
        non_article = _core.catalog_search(route_hint="non_article")
        self.assertEqual(len(non_article), 251)

    def plan(self, **kw: object) -> dict:
        kw.setdefault("topic_dir", "/tmp/research/example")
        kw.setdefault("now", NOW)
        return _core.build_route_plan(**kw)  # type: ignore[arg-type]

    def test_route_by_catalog_db_title_acm(self) -> None:
        plan = self.plan(db="ACM Digital Library",
                         title="brain computer interface")
        self.assertEqual(plan["catalog_entry"]["title"], "ACM Digital Library")
        self.assertEqual(plan["platform"]["id"], "acm_dl")
        self.assertEqual(plan["route_type"], _core.ROUTE_INST)
        self.assertEqual(plan["publisher_route"]["id"], "acm-digital-library")

    def test_route_by_catalog_db_title_nikkei_and_gale(self) -> None:
        plan = self.plan(db="日経テレコン21", title="半導体")
        self.assertEqual(plan["catalog_entry"]["title"], "日経テレコン21")
        self.assertEqual(plan["platform"]["id"], "nikkei_telecon")
        self.assertEqual(plan["route_type"], _core.ROUTE_MANUAL)
        self.assertEqual([s["route_type"] for s in plan["steps"]],
                         [_core.ROUTE_MANUAL])
        plan = self.plan(db="Gale Literature Resource Center", title="Shakespeare")
        self.assertEqual(plan["platform"]["id"], "gale")
        self.assertEqual(plan["route_type"], _core.ROUTE_MANUAL)
        self.assertTrue(plan["platform"]["manual_only"])

    def test_route_by_partial_catalog_title(self) -> None:
        plan = self.plan(db="メディカルオンライン", title="糖尿病")
        self.assertEqual(plan["platform"]["id"], "medical_online")
        self.assertEqual(plan["route_type"], _core.ROUTE_MANUAL)


class ScholarCatalogCliTests(unittest.TestCase):
    def _run(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-I", str(SCRIPTS / "scholar.py"), *args],
                              capture_output=True, text=True, encoding="utf-8", timeout=60)

    def test_catalog_json_cli(self) -> None:
        out = self._run("catalog", "--query", "ebsco", "--json")
        self.assertEqual(out.returncode, 0, out.stderr)
        data = json.loads(out.stdout)
        self.assertEqual(data["total"], 426)
        self.assertGreaterEqual(data["count"], 1)
        self.assertEqual(data["platforms"][0]["id"], "ebscohost")
        out = self._run("catalog", "--platforms", "--query", "ebsco", "--json")
        data = json.loads(out.stdout)
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["catalog_total"], 426)

    def test_search_url_cli_plain_and_unsupported(self) -> None:
        out = self._run("search-url", "--platform", "IEEE Xplore",
                      "--query", "EEG decoding", "--plain")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("queryText=EEG%20decoding", out.stdout)

        out = self._run("search-url", "--platform", "Scopus", "--query", "EEG")
        self.assertEqual(out.returncode, 3)
        data = json.loads(out.stdout)
        self.assertFalse(data["supported"])
        self.assertIsNone(data["url"])

    def test_catalog_main_in_process(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = scholar.main(["catalog", "--platforms", "--route", "oa_fetch", "--json"])
        self.assertEqual(code, 0)
        self.assertGreater(json.loads(buf.getvalue())["count"], 5)


if __name__ == "__main__":
    unittest.main()
