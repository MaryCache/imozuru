"""v3.1.0 W6: 学術網羅調査の一気通貫オフライン E2E 試験と秘密・所属プロキシ非漏出監査。

シナリオ:
  1. 神経科学クエリで scholar.py 横断検索（OpenAlex + Crossref + PubMed + CiNii appid 未設定縮退）
  2. Paper 1（eLife OA）は無料取得で保存
  3. Paper 2（Neuron 有料）・Paper 3（Nature Neuroscience 有料）は初回 fetch で 403 壁 →
     biblio.py queue --proxy-template で EZproxy URL 付きペイウォールキューと inbox/*.meta.json 生成
  4. access.py init-config → access.py fetch --from-queue で:
     - Paper 2 を公式 TDM API（tdm-elsevier）で PDF 保存
     - Paper 3 は Springer TDM が <body> 無し空殻 JATS を返して層2A ブラウザへフォールバックし、
       着地ページの論文誌メタデータ（Nature Neuroscience・巻号・抄録）を candidates.jsonl へ回収しつつ
       not_entitled として inbox/<name>.meta.json へ引き継ぎ
  5. Paper 3 の PDF を inbox/ に手動配置 → ingest.py --inbox --move-processed（via="user-browser"）で合流
  6. biblio.py export（.bib / .ris）・biblio.py prisma（prisma-s.json / prisma-s.md）出力と件数恒等式検証
  7. extracts.json 作成 → report.py 生成＆--check 照合 OK → corpus.py rebuild 全3本 verified_primary
  8. dashboard.py --bundle 出力に prisma-s.md が含まれ、かつ EZproxy ホスト名・全 API 秘密鍵・
     sources/・candidates.jsonl・paywall-queue.json・access-config.json が 0 バイト漏出であることを検証
"""

from __future__ import annotations

import contextlib
import http.server
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "imozuru" / "scripts"
TESTS_DIR = ROOT / "tests"
IMOZURU_DIR = ROOT / "skills" / "imozuru"
sys.path.insert(0, str(SCRIPTS))
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
import _core  # noqa: E402
import access  # noqa: E402
import biblio  # noqa: E402
import corpus  # noqa: E402
import fetch  # noqa: E402
import ingest  # noqa: E402
import scholar  # noqa: E402
from test_v31_access_browser_w5 import FakeBrowserDriver, public_resolver  # noqa: E402
from test_v31_access_tdm_w4 import VALID_PDF_BYTES, make_text_pdf  # noqa: E402

FIXED_NOW = "2026-12-14T02:00:00+00:00"
PROXY_HOST = "ezproxy.secret-univ.ac.jp"
PROXY_TPL = f"https://{PROXY_HOST}/login?url={{url_encoded}}"

SECRET_OA_KEY = "OA_E2E_SECRET_1111"
SECRET_ELS_KEY = "ELS_E2E_SECRET_2222"
SECRET_ELS_INST = "ELS_INST_SECRET_3333"
SECRET_SPR_KEY = "SPR_E2E_SECRET_4444"
SECRET_MAILTO = "researcher.e2e@secret-univ.ac.jp"

DOI_OA = "10.7554/elife.90001"
DOI_ELS = "10.1016/j.neuron.2024.01.005"
DOI_NAT = "10.1038/s41593-024-01555-x"

QUOTE_OA = "Closed-loop sharp-wave ripple prolongation doubled spatial memory retention in rats."
QUOTE_ELS = "Hippocampal sharp-wave ripples coordinate cortical memory consolidation across sleep stages."
QUOTE_NAT = "Prefrontal interneuron gating selectively routes consolidated engrams during recall."

NAT_PDF_BYTES = make_text_pdf([
    "\n".join([
        QUOTE_NAT,
        *(["Layer 5 pyramidal assemblies synchronize with parvalbumin interneurons across trials."] * 32),
    ]),
    "\n".join([
        "Pharmacological silencing of prelimbic cortex abolished remote memory expression.",
        *(["Histological verification confirmed bilateral fiber placement within target coordinates."] * 30),
    ]),
])


def run_script_proc(script_name: str, *args: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("IMOZURU_")}
    return subprocess.run(
        [
            sys.executable,
            "-I",
            "-X",
            "warn_default_encoding",
            "-W",
            "error::EncodingWarning",
            str(SCRIPTS / script_name),
            *args,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=90,
        check=False,
    )


def first_line_matching(path: Path, needle: str) -> int:
    for idx, line in enumerate(path.read_text(encoding="utf-8").split("\n"), 1):
        if needle in line:
            return idx
    raise AssertionError(f"{path} に {needle!r} が見つからない")


class AcademicWorkflowE2EW6Tests(unittest.TestCase):
    """横断検索から3経路全文取得・書誌/PRISMA-S出力・引用照合・バンドル非漏出監査までを一気通貫検証する。"""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.research_dir = self.base / "research"
        self.topic = self.research_dir / "hippocampal-ripples"
        (self.topic / "sources").mkdir(parents=True)
        self.bundle_dir = self.base / "bundle-out"
        self.profile_dir = self.base / "e2e-browser-profile"
        self.profile_dir.mkdir(mode=0o700)
        self._start_mock_server()

    def _start_mock_server(self) -> None:
        oa_html = (
            "<!doctype html><html><head><meta charset='utf-8'><title>eLife Ripple Study</title></head>"
            "<body><article><h1>Closed-loop Ripple Prolongation</h1>"
            f"<p>{QUOTE_OA}</p>"
            + "".join(f"<p>Electrophysiology methods and replay decoding paragraph {i}.</p>" for i in range(40))
            + "</article></body></html>"
        ).encode("utf-8")

        class E2EMockHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                path = self.path

                # 1) OpenAlex /works（3件返却）
                if path.startswith("/openalex/works"):
                    oa_port = self.server.server_port
                    payload = {
                        "results": [
                            {
                                "id": "https://openalex.org/W90001",
                                "doi": f"https://doi.org/{DOI_OA}",
                                "display_name": "Closed-loop sharp-wave ripple prolongation enhances memory",
                                "publication_year": 2024,
                                "publication_date": "2024-01-12",
                                "cited_by_count": 42,
                                "authorships": [{"author": {"display_name": " Elena Fernandez "}}],
                                "primary_location": {
                                    "source": {"display_name": "eLife"},
                                    "landing_page_url": f"http://127.0.0.1:{oa_port}/oa/elife-90001.html",
                                },
                                "open_access": {
                                    "is_oa": True,
                                    "oa_url": f"http://127.0.0.1:{oa_port}/oa/elife-90001.html",
                                },
                                "best_oa_location": {
                                    "is_oa": True,
                                    "landing_page_url": f"http://127.0.0.1:{oa_port}/oa/elife-90001.html",
                                },
                                "abstract_inverted_index": {
                                    "Sharp-wave": [0],
                                    "ripples": [1],
                                    "consolidate": [2],
                                    "spatial": [3],
                                    "memories.": [4],
                                },
                            },
                            {
                                "id": "https://openalex.org/W90002",
                                "doi": f"https://doi.org/{DOI_ELS}",
                                "display_name": "Cortical-hippocampal ripple coordination across sleep",
                                "publication_year": 2024,
                                "publication_date": "2024-02-20",
                                "cited_by_count": 19,
                                "authorships": [{"author": {"display_name": "David Smith"}}],
                                "primary_location": {"source": {"display_name": "Neuron"}},
                                "open_access": {"is_oa": False},
                            },
                        ]
                    }
                    raw = json.dumps(payload).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return

                # 2) Crossref /works（重複 1 件 + 新規 Nature Neuroscience 1 件 = 2件）
                if path.startswith("/crossref/works"):
                    payload = {
                        "message": {
                            "items": [
                                {
                                    "DOI": DOI_ELS.upper(),
                                    "title": ["Cortical-hippocampal ripple coordination across sleep"],
                                    "container-title": ["Neuron"],
                                    "author": [{"family": "Smith", "given": "David"}],
                                    "published-print": {"date-parts": [[2024, 2, 20]]},
                                    "volume": "112",
                                    "issue": "4",
                                    "page": "501-518",
                                    "is-referenced-by-count": 21,
                                    "publisher": "Elsevier BV",
                                },
                                {
                                    "DOI": DOI_NAT,
                                    "title": ["Prefrontal interneuron gating of consolidated memory engrams"],
                                    "author": [{"family": "Kobayashi", "given": "Mina"}],
                                    "published-online": {"date-parts": [[2024, 7]]},
                                    "publisher": "Springer Science and Business Media LLC",
                                },
                            ]
                        }
                    }
                    raw = json.dumps(payload).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return

                # 3) PubMed esearch + efetch（重複 1 件 = 生ヒット合計 3 + 2 + 1 = 6、重複除去 3 → ユニーク 3）
                if path.startswith("/pubmed/esearch.fcgi"):
                    raw = json.dumps({"esearchresult": {"idlist": ["38009001"]}}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return

                if path.startswith("/pubmed/efetch.fcgi"):
                    xml = (
                        '<?xml version="1.0" encoding="UTF-8"?>'
                        "<PubmedArticleSet><PubmedArticle>"
                        "<MedlineCitation><PMID>38009001</PMID><Article>"
                        "<Journal><JournalIssue><PubDate><Year>2024</Year></PubDate></JournalIssue>"
                        "<Title>eLife</Title></Journal>"
                        "<ArticleTitle>Closed-loop sharp-wave ripple prolongation enhances memory</ArticleTitle>"
                        "<AuthorList><Author><LastName>Fernandez</LastName><ForeName>Elena</ForeName></Author></AuthorList>"
                        "</Article></MedlineCitation>"
                        "<PubmedData><ArticleIdList>"
                        f'<ArticleId IdType="doi">{DOI_OA}</ArticleId>'
                        "</ArticleIdList></PubmedData>"
                        "</PubmedArticle></PubmedArticleSet>"
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/xml")
                    self.send_header("Content-Length", str(len(xml)))
                    self.end_headers()
                    self.wfile.write(xml)
                    return

                # 4) 無料 OA 記事本体
                if path == "/oa/elife-90001.html":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(oa_html)))
                    self.end_headers()
                    self.wfile.write(oa_html)
                    return

                # 5) 有料壁 403（初回無料 fetch 失敗用）
                if path.startswith("/paywall/"):
                    wall = b"<html><body>403 Forbidden - Sign in to continue</body></html>"
                    self.send_response(403)
                    self.send_header("Content-Type", "text/html")
                    self.send_header("Content-Length", str(len(wall)))
                    self.end_headers()
                    self.wfile.write(wall)
                    return

                # 6) Elsevier 公式 TDM API（Paper 2 の PDF 返却）
                if path.startswith(f"/tdm-els/content/article/doi/{DOI_ELS}"):
                    if self.headers.get("X-ELS-APIKey") != SECRET_ELS_KEY:
                        self.send_response(401)
                        self.end_headers()
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "application/pdf")
                    self.send_header("Content-Length", str(len(VALID_PDF_BYTES)))
                    self.end_headers()
                    self.wfile.write(VALID_PDF_BYTES)
                    return

                # 7) Springer 公式 TDM API（Paper 3 は <body> 無しの空殻 JATS を返し、層2A ブラウザへフォールバックさせる）
                if path.startswith("/tdm-spr/xmldata/jats"):
                    shell_jats = (
                        '<?xml version="1.0" encoding="UTF-8"?>'
                        "<response><records><article><front><article-meta>"
                        f'<article-id pub-id-type="doi">{DOI_NAT}</article-id>'
                        "<title-group><article-title>Prefrontal interneuron gating</article-title></title-group>"
                        "<abstract><p>Shell metadata without body.</p></abstract>"
                        "</article-meta></front></article></records></response>"
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/xml")
                    self.send_header("Content-Length", str(len(shell_jats)))
                    self.end_headers()
                    self.wfile.write(shell_jats)
                    return

                self.send_response(404)
                self.end_headers()

            def log_message(self, *_args: object) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), E2EMockHandler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_port
        self.host_base = f"http://127.0.0.1:{self.port}"

    def test_full_neuroscience_pipeline_with_zero_proxy_or_secret_leakage(self) -> None:
        secrets_env = {
            "IMOZURU_OPENALEX_API_KEY": SECRET_OA_KEY,
            "IMOZURU_CINII_APPID": "",
            "IMOZURU_ELSEVIER_API_KEY": SECRET_ELS_KEY,
            "IMOZURU_ELSEVIER_INSTTOKEN": SECRET_ELS_INST,
            "IMOZURU_SPRINGER_TDM_API_KEY": SECRET_SPR_KEY,
            "IMOZURU_MAILTO": SECRET_MAILTO,
        }
        scholar_bases = {
            "openalex": f"{self.host_base}/openalex",
            "crossref": f"{self.host_base}/crossref",
            "pubmed": f"{self.host_base}/pubmed",
        }
        tdm_bases = {
            "elsevier": f"{self.host_base}/tdm-els",
            "springer": f"{self.host_base}/tdm-spr",
            "wiley": f"{self.host_base}/tdm-wiley",
            "wiley_cdn": f"{self.host_base}/tdm-wiley-cdn",
        }

        # Step 1: scholar.py 横断検索 + candidates.jsonl & queries.jsonl 記録
        with mock.patch.dict(os.environ, secrets_env, clear=False), \
                contextlib.redirect_stderr(io.StringIO()):
            s_rep = scholar.search_databases(
                "hippocampal sharp wave ripples memory consolidation",
                dbs=("openalex", "crossref", "pubmed", "cinii"),
                year_from=2023,
                year_to=2025,
                limit=10,
                now=FIXED_NOW,
                round_num=1,
                base_urls=scholar_bases,
                sleep_fn=lambda _s: None,
            )
            self.assertEqual(s_rep.provider_statuses["cinii"], "skipped_no_appid")
            self.assertEqual(s_rep.dedup_stats.raw_total, 5)
            self.assertEqual(s_rep.dedup_stats.duplicates_removed, 2)
            self.assertEqual(s_rep.dedup_stats.unique_total, 3)
            scholar.save_candidates(self.topic, s_rep.candidates)
            scholar.append_search_logs(self.topic, s_rep, round_num=1, route="R1")

        by_doi = {str(c["doi"]): c for c in s_rep.candidates}
        name_oa = str(by_doi[DOI_OA]["expected_source_name"])
        name_els = str(by_doi[DOI_ELS]["expected_source_name"])
        name_nat = str(by_doi[DOI_NAT]["expected_source_name"])

        # Step 2: Paper 1（eLife OA）は無料で直接保存し、有料2本は初回無料取得で 403 FAIL を記録
        sources_dir = self.topic / "sources"
        with mock.patch.dict(os.environ, {"IMOZURU_ALLOW_PRIVATE": "1"}):
            buf_oa = io.StringIO()
            meta_oa: dict[str, object] = {}
            with tempfile.TemporaryDirectory(prefix=".e2e-oa-", dir=sources_dir) as w_oa, \
                    contextlib.redirect_stdout(buf_oa):
                rc_oa = fetch.fetch_source(
                    Path(w_oa),
                    name_oa,
                    f"{self.host_base}/oa/elife-90001.html",
                    sources_dir,
                    allow_fallback=False,
                    meta=meta_oa,
                )
            self.assertEqual(rc_oa, 0, buf_oa.getvalue())
            fetch.record_fetch(
                sources_dir,
                name_oa,
                f"https://doi.org/{DOI_OA}",
                buf_oa.getvalue(),
                origin=f"https://doi.org/{DOI_OA}",
                published="2024-01-12",
            )

            for p_name, p_doi in ((name_els, DOI_ELS), (name_nat, DOI_NAT)):
                buf_pw = io.StringIO()
                with tempfile.TemporaryDirectory(prefix=".e2e-pw-", dir=sources_dir) as w_pw, \
                        contextlib.redirect_stdout(buf_pw):
                    rc_pw = fetch.fetch_source(
                        Path(w_pw),
                        p_name,
                        f"{self.host_base}/paywall/{p_name}",
                        sources_dir,
                        allow_fallback=False,
                    )
                self.assertEqual(rc_pw, 1)
                fetch.record_fetch(
                    sources_dir,
                    p_name,
                    f"https://doi.org/{p_doi}",
                    buf_pw.getvalue(),
                    origin=f"https://doi.org/{p_doi}",
                )

        # Step 3: biblio.py queue --proxy-template（EZproxy URL 付き未取得キュー生成）
        queue_out = biblio.build_paywall_queue(self.topic, proxy_template=PROXY_TPL, now=FIXED_NOW)
        self.assertEqual(len(queue_out["items"]), 2)  # type: ignore[arg-type]
        self.assertIn(PROXY_HOST, json.dumps(queue_out))
        self.assertTrue((self.topic / "inbox" / f"{name_nat}.meta.json").is_file())

        # Step 4: access.py init-config --i-accept-terms + fetch --from-queue
        # Paper 2 は Elsevier TDM で保存、Paper 3 は Springer TDM 空殻 → 層2A ブラウザで誌名/抄録回収 + not_entitled
        proc_init = run_script_proc(
            "access.py",
            "init-config",
            str(self.topic),
            "--allow-tdm-api",
            "--allow-browser-session",
            "--i-accept-terms",
            "--now",
            FIXED_NOW,
        )
        self.assertEqual(proc_init.returncode, 0, proc_init.stderr)
        nat_html = f"""<!doctype html><html><head>
            <meta name="citation_doi" content="{DOI_NAT}">
            <meta name="citation_title" content="Prefrontal interneuron gating of consolidated memory engrams">
            <meta name="citation_journal_title" content="Nature Neuroscience">
            <meta name="citation_volume" content="27">
            <meta name="citation_issue" content="8">
            <meta name="citation_firstpage" content="1401">
            <meta name="citation_lastpage" content="1415">
            <meta name="citation_publication_date" content="2024-07-22">
            <meta name="citation_abstract" content="Browser-recovered abstract of prefrontal engram gating.">
        </head><body><main><h1>Prefrontal interneuron gating</h1><p>Purchase PDF</p></main></body></html>"""

        browser_drv = FakeBrowserDriver(
            pages={
                f"https://doi.org/{DOI_NAT}": access.BrowserPageResult(
                    final_url="https://www.nature.com/articles/s41593-024-01555-x",
                    status_code=200,
                    html=nat_html,
                )
            }
        )
        with mock.patch.dict(os.environ, secrets_env, clear=False):
            rc_acc, rep_acc = access.fetch_access(
                self.topic,
                from_queue=True,
                profile_dir=self.profile_dir,
                now=FIXED_NOW,
                tdm_base_urls=tdm_bases,
                browser_driver=browser_drv,
                resolver=public_resolver,
                sleep_fn=lambda _s: None,
            )
        self.assertEqual(rc_acc, 0, rep_acc)
        self.assertEqual(rep_acc["saved"], 1)
        self.assertEqual(rep_acc["not_entitled"], 1)
        self.assertTrue((sources_dir / f"{name_els}.pdf").is_file())
        self.assertTrue((sources_dir / f"{name_els}.txt").is_file())

        # Step 5: Paper 3 をユーザーが手動保存して inbox/ に置き、ingest.py --inbox --move-processed で合流
        (self.topic / "inbox" / f"{name_nat}.pdf").write_bytes(NAT_PDF_BYTES)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            rc_ing = ingest.ingest_inbox(
                self.topic / "inbox", sources_dir, move_processed=True
            )
        self.assertEqual(rc_ing, 0)
        self.assertTrue((sources_dir / f"{name_nat}.pdf").is_file())
        self.assertTrue((sources_dir / f"{name_nat}.txt").is_file())
        self.assertTrue((self.topic / "inbox" / "_processed" / f"{name_nat}.pdf").is_file())

        # Step 6: corpus.py rebuild & states → 全3本が saved_verified かつ verified_primary
        proc_corpus = run_script_proc("corpus.py", "rebuild", str(self.topic), "--json")
        self.assertEqual(proc_corpus.returncode, 0, proc_corpus.stderr)
        corpus_summary = json.loads(proc_corpus.stdout)
        self.assertEqual(corpus_summary["saved_verified"], 3)
        for entry in corpus_summary["entries"]:
            self.assertEqual(entry["url_state"], "saved_verified")
            self.assertEqual(entry["provenance_tier"], "verified_primary")

        # Step 7: biblio.py export（.bib / .ris）& prisma（prisma-s.json / prisma-s.md）
        proc_exp = run_script_proc(
            "biblio.py", "export", str(self.topic), "--format", "both", "--scope", "saved", "--json"
        )
        self.assertEqual(proc_exp.returncode, 0, proc_exp.stderr)
        self.assertEqual(json.loads(proc_exp.stdout)["count"], 3)

        bib_text = (self.topic / "bibliography.bib").read_text(encoding="utf-8")
        ris_text = (self.topic / "bibliography.ris").read_text(encoding="utf-8")
        # Crossref 検索時点では欠けていた Paper 3 の雑誌名・巻号・抄録がブラウザ着地回収分から補完されていること
        self.assertIn("Nature Neuroscience", bib_text)
        self.assertIn("1401-1415", bib_text)
        self.assertIn("JO  - Nature Neuroscience", ris_text)

        proc_pri = run_script_proc("biblio.py", "prisma", str(self.topic), "--now", FIXED_NOW, "--json")
        self.assertEqual(proc_pri.returncode, 0, proc_pri.stderr)
        pri_data = json.loads(proc_pri.stdout)
        cnts = pri_data["counts"]
        self.assertEqual(cnts["database_raw_total"] - cnts["duplicates_removed"], cnts["unique_candidates"])
        self.assertEqual(cnts["saved_verified"], 3)
        self.assertEqual(
            cnts["via_breakdown"],
            {"direct": 1, "tdm-elsevier": 1, "user-browser": 1},
        )
        self.assertTrue((self.topic / "prisma-s.md").is_file())

        # Step 8: map.md・log.md・extracts.json 作成 → report.py 生成＆ --check 照合 OK
        (self.topic / "map.md").write_text(
            "題: 海馬リップルと記憶固定化\n"
            "問い: 海馬 sharp-wave ripples は睡眠中の記憶固定化にどう寄与するか\n\n"
            "## 調査の論点\n- [x] リップル延長と空間記憶保持の因果検証\n\n"
            "## 原文（sources/）\n"
            f"| `{name_oa}.md` | https://doi.org/{DOI_OA} |\n"
            f"| `{name_els}.txt` | https://doi.org/{DOI_ELS} |\n"
            f"| `{name_nat}.txt` | https://doi.org/{DOI_NAT} |\n",
            encoding="utf-8",
        )
        (self.topic / "log.md").write_text(
            "# 調査ログ\n\n## 0周目（2026-12-14）\n\n## 1周目\n全3論点に原文の場所が付いた。\n",
            encoding="utf-8",
        )
        extracts_payload = {
            "title": "海馬リップルと記憶固定化",
            "question": "海馬 sharp-wave ripples は睡眠中の記憶固定化にどう寄与するか",
            "stopped": "全論点に原文が付いた",
            "claims": [
                {
                    "claim": "閉ループ刺激・皮質協調・前頭前野ゲーティングの3経路で記憶固定化が裏付けられた",
                    "status": "根拠あり",
                    "quotes": [
                        {
                            "file": f"{name_oa}.md",
                            "line": first_line_matching(sources_dir / f"{name_oa}.md", QUOTE_OA),
                            "text": QUOTE_OA,
                        },
                        {
                            "file": f"{name_els}.txt",
                            "line": first_line_matching(sources_dir / f"{name_els}.txt", QUOTE_ELS),
                            "text": QUOTE_ELS,
                        },
                        {
                            "file": f"{name_nat}.txt",
                            "line": first_line_matching(sources_dir / f"{name_nat}.txt", QUOTE_NAT),
                            "text": QUOTE_NAT,
                        },
                    ],
                }
            ],
        }
        (self.topic / "extracts.json").write_text(
            json.dumps(extracts_payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        proc_rep_build = run_script_proc("report.py", str(self.topic))
        self.assertEqual(proc_rep_build.returncode, 0, proc_rep_build.stdout + proc_rep_build.stderr)
        proc_rep_chk = run_script_proc("report.py", str(self.topic), "--check")
        self.assertEqual(proc_rep_chk.returncode, 0, proc_rep_chk.stdout + proc_rep_chk.stderr)
        self.assertIn("照合 OK", proc_rep_chk.stdout)

        # Step 9: dashboard.py --bundle 実行と漏出ゼロ監査
        proc_bundle = run_script_proc("dashboard.py", str(self.research_dir), "--bundle", str(self.bundle_dir))
        self.assertEqual(proc_bundle.returncode, 0, proc_bundle.stdout + proc_bundle.stderr)

        bundled_topic = self.bundle_dir / "hippocampal-ripples"
        self.assertTrue((self.bundle_dir / "index.html").is_file())
        self.assertTrue((bundled_topic / "prisma-s.md").is_file())
        self.assertTrue((bundled_topic / "prisma-s.md.html").is_file())
        self.assertTrue((bundled_topic / "report.html").is_file())

        # バンドルに含めてはならない原文・内部ファイルが一切コピーされていないこと
        for forbidden_rel in (
            "sources",
            "inbox",
            "candidates.jsonl",
            "paywall-queue.json",
            "access-config.json",
            "prisma-s.json",
            "fetch-log.jsonl",
            "corpus.jsonl",
        ):
            self.assertFalse(
                (bundled_topic / forbidden_rel).exists(),
                f"バンドルに内部ファイルが漏出している: {forbidden_rel}",
            )

        # 所属機関特定につながる EZproxy ホスト名・IMOZURU_MAILTO・API 秘密鍵が一切漏れないこと
        all_secrets = (SECRET_OA_KEY, SECRET_ELS_KEY, SECRET_ELS_INST, SECRET_SPR_KEY, SECRET_MAILTO)
        for root_to_scan in (self.topic, self.bundle_dir):
            for fpath in root_to_scan.rglob("*"):
                if not fpath.is_file():
                    continue
                content = fpath.read_bytes().decode("utf-8", errors="ignore")
                for sec in all_secrets:
                    self.assertNotIn(sec, content, f"{fpath} に API 秘密鍵が漏出している")
                if fpath.resolve() != (self.topic / "paywall-queue.json").resolve():
                    self.assertNotIn(PROXY_HOST, content, f"{fpath} に機関プロキシホスト名が漏出している")


class DocsAndBudgetRegressionW6Tests(unittest.TestCase):
    """SKILL.md / gear2.md / tools.md と実行ビット・文字予算が全凍結契約を満たすことを確認する。"""

    def test_skill_md_and_gear2_md_fit_byte_budgets_and_scripts_are_executable(self) -> None:
        skill_bytes = len((IMOZURU_DIR / "SKILL.md").read_bytes())
        gear2_bytes = len((IMOZURU_DIR / "references" / "gear2.md").read_bytes())
        self.assertLessEqual(skill_bytes, _core.DOC_BUDGETS["skill_md"], f"SKILL.md が上限超過: {skill_bytes} B")
        self.assertLessEqual(gear2_bytes, _core.DOC_BUDGETS["gear2_add"], f"gear2.md が上限超過: {gear2_bytes} B")

        for script_name in ("scholar.py", "biblio.py", "access.py"):
            spath = SCRIPTS / script_name
            self.assertTrue(spath.is_file(), f"{script_name} が存在しない")
            self.assertTrue(os.access(spath, os.X_OK), f"{script_name} に実行ビット (chmod +x) が無い")


if __name__ == "__main__":
    unittest.main()
