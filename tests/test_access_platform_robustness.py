"""access.py のプラットフォーム横断の堅牢化を検査します。

PDF 検出・保存前検証・失敗判定・本文 HTML と抄録のみページの区別を、
実ネットワークへ接続せず、純関数とモックドライバだけで検証します。
"""

from __future__ import annotations

import json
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
import access  # noqa: E402
from test_v31_access_tdm_w4 import VALID_PDF_BYTES, make_text_pdf  # noqa: E402

FIXED_NOW = "2026-12-14T01:00:00+00:00"
PUBLIC_IP = "93.184.215.14"


def public_resolver(_host: str) -> list[str]:
    return [PUBLIC_IP]


def fulltext_html(doi: str, *, extra_head: str = "", extra_body: str = "") -> str:
    """本文セクションと十分な段落量を持つ着地 HTML を組み立てます。"""
    sentence = (
        "The measured response remained stable across repeated trials and control conditions. "
    )
    sections = []
    for heading in ("Introduction", "Methods", "Results", "Discussion", "Conclusion", "References"):
        paragraphs = "".join(f"<p>{sentence * 6}</p>" for _ in range(3))
        sections.append(f"<section><h2>{heading}</h2>{paragraphs}</section>")
    return (
        "<!doctype html><html><head>"
        f"<meta name='citation_doi' content='{doi}'>"
        "<meta name='citation_title' content='A Study of Stable Responses'>"
        "<meta name='citation_abstract' content='A concise summary of the study.'>"
        f"{extra_head}</head><body><article><h1>A Study of Stable Responses</h1>"
        f"<section><h2>Abstract</h2><p>A concise summary of the study.</p></section>"
        f"{''.join(sections)}{extra_body}</article></body></html>"
    )


def abstract_only_html(doi: str, *, extra_body: str = "") -> str:
    """抄録と書誌情報だけを持つ着地 HTML を組み立てます。"""
    abstract = " ".join(["This abstract summarises the background and findings."] * 12)
    return (
        "<!doctype html><html><head>"
        f"<meta name='citation_doi' content='{doi}'>"
        "<meta name='citation_title' content='A Study of Stable Responses'>"
        f"<meta name='citation_abstract' content='{abstract}'>"
        "</head><body><article><h1>A Study of Stable Responses</h1>"
        f"<section><h2>Abstract</h2><p>{abstract}</p></section>"
        f"<p>Keywords: response, stability</p>{extra_body}</article></body></html>"
    )


class FakeBrowserDriver(access.BrowserSessionDriver):
    """着地ページと PDF 応答を URL ごとに制御するテストダブルです。"""

    def __init__(
        self,
        pages: dict[str, access.BrowserPageResult],
        pdfs: dict[str, access.BrowserPdfResult] | None = None,
    ) -> None:
        self.pages = pages
        self.pdfs = pdfs or {}
        self.opened_urls: list[str] = []
        self.fetched_pdfs: list[str] = []
        self.closed = False

    def start(self, profile_dir: Path, *, headless: bool = True) -> None:
        pass

    def close(self) -> None:
        self.closed = True

    def open_article(self, url: str) -> access.BrowserPageResult:
        self.opened_urls.append(url)
        return self.pages[url]

    def fetch_pdf(self, pdf_url: str, *, referer: str = "") -> access.BrowserPdfResult:
        self.fetched_pdfs.append(pdf_url)
        if pdf_url not in self.pdfs:
            return access.BrowserPdfResult(
                final_url=pdf_url,
                status_code=404,
                data=b"<html><body>404 Not Found</body></html>",
                content_type="text/html",
            )
        return self.pdfs[pdf_url]


class PdfDetectionTests(unittest.TestCase):
    """PDF 検出の一般形（URL・Content-Type・HTML 内の導線）を検査します。"""

    def test_pdf_url_kind_covers_publisher_general_forms(self) -> None:
        cases = {
            "https://journal.example.org/files/paper.pdf": "pdf_suffix",
            "https://journal.example.org/files/paper.pdf?download=1#page=2": "pdf_suffix",
            "https://dl.acm.org/doi/pdf/10.1145/1234567.1234568": "doi_pdf",
            "https://dl.acm.org/doi/epdf/10.1145/1234567.1234568": "doi_epdf",
            "https://onlinelibrary.wiley.com/doi/pdfdirect/10.1002/example.1?download=true": "pdfdirect",
            "https://link.springer.com/content/pdf/10.1007/example-1.pdf?error=cookies_not_supported": "pdf_suffix",
            "https://link.springer.com/content/pdf/10.1007/example-1": "content_pdf",
            "https://ieeexplore.ieee.org/stamp/stamp.jsp?tp=&arnumber=1234567": "stamp_pdf",
            "https://ieeexplore.ieee.org/stampPDF/getPDF.jsp?tp=&arnumber=1234567": "stamp_pdf",
            "https://journal.example.org/article-pdf/12/3/100/200": "article_pdf",
            "https://journal.example.org/article?format=pdf": "pdf_query_format",
            "https://journal.example.org/article/123/pdf": "pdf_path_tail",
        }
        for url, expected in cases.items():
            with self.subTest(url=url):
                self.assertEqual(access.pdf_url_kind(url), expected)

        for url in (
            "https://journal.example.org/article/123",
            "https://journal.example.org/pdf-guide",
            "https://journal.example.org/article?format=html",
            "javascript:alert(1)",
            "",
        ):
            with self.subTest(url=url):
                self.assertIsNone(access.pdf_url_kind(url))

    def test_looks_like_pdf_response_and_magic_bytes(self) -> None:
        self.assertTrue(access.looks_like_pdf_response("application/pdf; charset=binary", "https://x.example/a"))
        self.assertTrue(access.looks_like_pdf_response("application/x-pdf", "https://x.example/a"))
        self.assertTrue(
            access.looks_like_pdf_response("application/octet-stream", "https://x.example/paper.pdf")
        )
        # Content-Type が誤っていても、直接 PDF の形の URL はバイト列で確かめます。
        self.assertTrue(access.looks_like_pdf_response("text/html", "https://x.example/paper.pdf"))
        # ePDF ビューアは HTML 表示が正規のため、描画後の DOM を優先します。
        self.assertFalse(
            access.looks_like_pdf_response("text/html", "https://dl.acm.org/doi/epdf/10.1145/1.2")
        )
        self.assertFalse(access.looks_like_pdf_response("application/octet-stream", "https://x.example/a"))
        self.assertFalse(access.looks_like_pdf_response("text/html", "https://x.example/article"))

        self.assertTrue(access.is_pdf_payload(b"%PDF-1.7\n..."))
        self.assertFalse(access.is_pdf_payload(b"<html><body>error</body></html>"))
        self.assertFalse(access.is_pdf_payload(b""))
        self.assertFalse(access.is_pdf_payload(b" %PDF-1.7"))

    def test_metadata_extraction_finds_pdf_leads_in_html(self) -> None:
        page_url = "https://journal.example.org/article/123"
        html_doc = """<!doctype html><html><head>
            <meta name="citation_doi" content="10.1234/example.123">
            <meta name="bepress_citation_pdf_url" content="/files/main.pdf?download=1">
            <link rel="alternate" type="application/pdf" href="/download/123">
        </head><body>
            <a href="/doi/epdf/10.1234/example.123" aria-label="View PDF">ePDF</a>
            <a href="/supplement.pdf?download=1">Supplement</a>
            <iframe src="/stamp/stamp.jsp?arnumber=123"></iframe>
            <embed type="application/pdf" src="/embedded/viewer">
            <form action="/login" method="post"><input type="password" name="pw"></form>
        </body></html>"""
        meta = access.extract_academic_metadata(html_doc, page_url)
        self.assertEqual(
            meta["citation_pdf_urls"],
            ["https://journal.example.org/files/main.pdf?download=1"],
        )
        pdf_links = meta["pdf_links"]
        for expected in (
            "https://journal.example.org/download/123",
            "https://journal.example.org/doi/epdf/10.1234/example.123",
            "https://journal.example.org/supplement.pdf?download=1",
            "https://journal.example.org/stamp/stamp.jsp?arnumber=123",
            "https://journal.example.org/embedded/viewer",
        ):
            self.assertIn(expected, pdf_links)
        self.assertTrue(meta["has_password_input"])
        self.assertEqual(meta["form_actions"], ["/login"])

    def test_candidate_rules_for_ieee_acm_wiley_springer_sage_jstor(self) -> None:
        cases = [
            (
                "https://ieeexplore.ieee.org/document/1234567",
                "10.1109/example.2024.1234567",
                "https://ieeexplore.ieee.org/stamp/stamp.jsp?tp=&arnumber=1234567",
            ),
            (
                "https://dl.acm.org/doi/10.1145/1234567.1234568",
                "10.1145/1234567.1234568",
                "https://dl.acm.org/doi/pdf/10.1145/1234567.1234568",
            ),
            (
                "https://onlinelibrary.wiley.com/doi/10.1002/example.1",
                "10.1002/example.1",
                "https://onlinelibrary.wiley.com/doi/pdfdirect/10.1002/example.1?download=true",
            ),
            (
                "https://link.springer.com/article/10.1007/example-1",
                "10.1007/example-1",
                "https://link.springer.com/content/pdf/10.1007/example-1.pdf",
            ),
            (
                "https://journals.sagepub.com/doi/10.1177/example1",
                "10.1177/example1",
                "https://journals.sagepub.com/doi/pdf/10.1177/example1",
            ),
            (
                "https://www.jstor.org/stable/1234567",
                "10.2307/1234567",
                "https://www.jstor.org/stable/pdf/1234567.pdf",
            ),
        ]
        for page_url, doi, expected in cases:
            with self.subTest(page_url=page_url):
                candidates = access.classify_candidate_pdf_urls(page_url, doi, {})
                self.assertIn((expected, "publisher_rule"), candidates)

    def test_candidate_order_and_cross_host_rejection(self) -> None:
        page_url = "https://dl.acm.org/doi/10.1145/1234567.1234568"
        meta = {
            "citation_pdf_urls": ["https://dl.acm.org/doi/pdf/10.1145/1234567.1234568"],
            "pdf_links": [
                "https://unrelated.example.net/paper.pdf",
                "https://dl.acm.org/doi/epdf/10.1145/1234567.1234568",
            ],
            "pdfft_links": [],
        }
        candidates = access.classify_candidate_pdf_urls(page_url, "10.1145/1234567.1234568", meta)
        self.assertEqual(candidates[0][1], "citation_pdf_url")
        self.assertNotIn("https://unrelated.example.net/paper.pdf", [u for u, _k in candidates])
        self.assertIn(
            "https://dl.acm.org/doi/epdf/10.1145/1234567.1234568",
            [u for u, _k in candidates],
        )


class BarrierAndFulltextTests(unittest.TestCase):
    """失敗判定と本文／抄録のみの区別を検査します。"""

    def test_barrier_detects_denied_login_and_publisher_login_form(self) -> None:
        kind, _msg = access.classify_browser_barrier(
            "https://journal.example.org/article/1",
            "<html><body>You do not have access to this article. Subscription required.</body></html>",
            {},
        )
        self.assertEqual(kind, "not_entitled")

        kind, _msg = access.classify_browser_barrier(
            "https://journal.example.org/article/1",
            "<html><body>Please log in to access the full text.</body></html>",
            {},
        )
        self.assertEqual(kind, "session_expired")

        # PDF 導線がある長いページの案内文だけでは即時停止せず、未購読側に倒します。
        long_html = "<html><body>Sign in to access " + ("filler text " * 3000) + "</body></html>"
        kind, _msg = access.classify_browser_barrier(
            "https://journal.example.org/article/1",
            long_html,
            {"citation_pdf_urls": ["https://journal.example.org/paper.pdf"]},
        )
        self.assertEqual(kind, "not_entitled")

        meta = access.extract_academic_metadata(
            "<html><head><title>Sign in</title></head><body>"
            "<form action='/account/login' method='post'><input type='password'></form>"
            "</body></html>",
            "https://journal.example.org/account",
        )
        kind, _msg = access.classify_browser_barrier(
            "https://journal.example.org/account", "<html><body>Sign in</body></html>", meta
        )
        self.assertEqual(kind, "session_expired")

    def test_login_form_on_article_page_with_doi_is_not_a_barrier(self) -> None:
        html_doc = (
            "<html><head><title>Article title</title>"
            "<meta name='citation_doi' content='10.1234/example.123'></head><body>"
            "<form action='/account/login'><input type='password'></form>"
            + ("<p>Article body text.</p>" * 400)
            + "</body></html>"
        )
        meta = access.extract_academic_metadata(html_doc, "https://journal.example.org/article/1")
        kind, _msg = access.classify_browser_barrier(
            "https://journal.example.org/article/1", html_doc, meta
        )
        self.assertIsNone(kind)

    def test_password_modal_alone_is_not_a_barrier(self) -> None:
        meta = access.extract_academic_metadata(
            "<html><head><title>Article title</title></head><body>"
            "<form action='/search'><input type='password'></form><p>Article body.</p>"
            "</body></html>",
            "https://journal.example.org/article/1",
        )
        kind, _msg = access.classify_browser_barrier(
            "https://journal.example.org/article/1",
            "<html><body>Article body.</body></html>",
            meta,
        )
        self.assertIsNone(kind)

    def test_assess_html_fulltext_distinguishes_abstract_only(self) -> None:
        doi = "10.1234/example.123"
        ok, _reason, stats = access.assess_html_fulltext(
            fulltext_html(doi), {"abstract": "A concise summary of the study."}
        )
        self.assertTrue(ok, stats)
        self.assertGreaterEqual(len(stats["section_hits"]), 2)

        ok, reason, _stats = access.assess_html_fulltext(
            abstract_only_html(doi), {"abstract": "x" * 600}
        )
        self.assertFalse(ok)
        self.assertIn("届かない", reason)

        # 長い抄録だけでは、文字数が多くても本文セクションが無いため本文とみなしません。
        long_abstract = "<html><body><h2>Abstract</h2>" + "".join(
            f"<p>{'summary sentence ' * 40}</p>" for _ in range(10)
        ) + "</body></html>"
        ok, reason, _stats = access.assess_html_fulltext(long_abstract, {"abstract": "x" * 100})
        self.assertFalse(ok)
        self.assertIn("セクション", reason)

    def test_assess_html_fulltext_japanese(self) -> None:
        sentence = "測定した応答は繰り返しの試行と対照条件を通じて安定していました。"
        sections = []
        for heading in ("序論", "方法", "結果", "考察", "結論", "参考文献"):
            paragraphs = "".join(f"<p>{sentence * 8}</p>" for _ in range(3))
            sections.append(f"<section><h2>{heading}</h2>{paragraphs}</section>")
        html_doc = f"<html><body><article>{''.join(sections)}</article></body></html>"
        ok, _reason, stats = access.assess_html_fulltext(html_doc, {"abstract": "要約です。"})
        self.assertTrue(ok, stats)


def _has_pdf_extractor() -> bool:
    return access.fetch.pdf_text_command(Path("dummy.pdf"), Path("dummy.txt")) is not None


def _extract_test_pdf_fallback(pdf_path: Path) -> str:
    raw = pdf_path.read_bytes().decode("latin-1", errors="ignore")
    lines: list[str] = []
    suffix = ") Tj T*"
    for line in raw.splitlines():
        if line.startswith("(") and line.endswith(suffix):
            body = line[1:-len(suffix)]
            body = body.replace("\\(", "(").replace("\\)", ")").replace("\\\\", "\\")
            lines.append(body)
    text = "\n".join(lines)
    pdf_path.with_suffix(".txt").write_text(text, encoding="utf-8")
    return text


class SaveVerifiedBytesTests(unittest.TestCase):
    """PDF 保存前検証・抽出失敗時の保持・HTML 本文保存を検査します。"""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.topic = Path(tmp.name).resolve() / "topic"
        (self.topic / "sources").mkdir(parents=True)
        if not _has_pdf_extractor():
            patcher = mock.patch.object(
                access.fetch, "pdf_to_text", side_effect=_extract_test_pdf_fallback
            )
            patcher.start()
            self.addCleanup(patcher.stop)

    def _save(self, payload: bytes, *, is_pdf: bool, payload_is_html: bool = False, name: str = "paper-2024"):
        return access._save_verified_bytes(
            self.topic,
            name=name,
            target_url="https://doi.org/10.1234/example.123",
            payload=payload,
            is_pdf=is_pdf,
            via="auth-browser",
            resolved_url="https://journal.example.org/article/123",
            origin="https://doi.org/10.1234/example.123",
            published="2024-01-01",
            payload_is_html=payload_is_html,
        )

    def test_html_error_page_is_not_saved_as_pdf(self) -> None:
        ok, reason = self._save(b"<html><body>Access denied</body></html>", is_pdf=True)
        self.assertFalse(ok)
        self.assertIn("PDF ではない", reason)
        self.assertEqual(list((self.topic / "sources").iterdir()), [])

    def test_extraction_failure_retains_pdf_binary_and_records_reason(self) -> None:
        short_pdf = make_text_pdf(["Short text only."])
        ok, reason = self._save(short_pdf, is_pdf=True)
        self.assertFalse(ok)
        retained = self.topic / "inbox" / "paper-2024.unverified.pdf"
        self.assertTrue(retained.is_file())
        self.assertEqual(retained.read_bytes(), short_pdf)
        self.assertEqual(list((self.topic / "sources").iterdir()), [])
        self.assertIn("inbox/paper-2024.unverified.pdf", reason)
        self.assertIn("保持", reason)
        log = json.loads((self.topic / "fetch-log.jsonl").read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(log["status"], "FAIL")
        self.assertEqual(log["pdf_state"], "binary_saved")
        self.assertIn("保持", log["reason"])

    def test_extractor_exception_retains_pdf_binary(self) -> None:
        with mock.patch.object(access.fetch, "pdf_to_text", side_effect=RuntimeError("boom")):
            ok, reason = self._save(VALID_PDF_BYTES, is_pdf=True)
        self.assertFalse(ok)
        self.assertIn("抽出に失敗", reason)
        self.assertTrue((self.topic / "inbox" / "paper-2024.unverified.pdf").is_file())
        self.assertEqual(list((self.topic / "sources").iterdir()), [])

    def test_wall_pdf_is_not_retained(self) -> None:
        wall_pdf = make_text_pdf(["Access denied. " + ("Please purchase this article. " * 80)])
        ok, _reason = self._save(wall_pdf, is_pdf=True)
        self.assertFalse(ok)
        self.assertFalse((self.topic / "sources" / "paper-2024.pdf").exists())
        self.assertFalse((self.topic / "inbox" / "paper-2024.unverified.pdf").exists())

    def test_html_fulltext_payload_saves_markdown_abstract_only_fails(self) -> None:
        doi = "10.1234/example.123"
        ok, _reason = self._save(
            fulltext_html(doi).encode("utf-8"), is_pdf=False, payload_is_html=True
        )
        self.assertTrue(ok)
        saved = self.topic / "sources" / "paper-2024.md"
        self.assertTrue(saved.is_file())
        self.assertIn("Introduction", saved.read_text(encoding="utf-8"))

        ok, _reason = self._save(
            abstract_only_html(doi).encode("utf-8"),
            is_pdf=False,
            payload_is_html=True,
            name="abstract-only",
        )
        self.assertFalse(ok)
        self.assertFalse((self.topic / "sources" / "abstract-only.md").exists())


class BrowserFlowRobustnessTests(unittest.TestCase):
    """機関ブラウザ取得経路全体の失敗判定とフォールバックを検査します。"""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.topic = self.base / "research" / "topic"
        (self.topic / "sources").mkdir(parents=True)
        self.profile_dir = self.base / "profile"
        self.profile_dir.mkdir(mode=0o700)
        access.init_access_config(self.topic, allow_browser_session=True, now=FIXED_NOW)
        if not _has_pdf_extractor():
            patcher = mock.patch.object(
                access.fetch, "pdf_to_text", side_effect=_extract_test_pdf_fallback
            )
            patcher.start()
            self.addCleanup(patcher.stop)

    def _fetch(self, driver: FakeBrowserDriver, *, doi: str, name: str = "paper-2024"):
        return access.fetch_access(
            self.topic,
            doi=doi,
            name=name,
            profile_dir=self.profile_dir,
            now=FIXED_NOW,
            browser_driver=driver,
            resolver=public_resolver,
            sleep_fn=lambda _s: None,
        )

    def test_ieee_stamp_candidate_saves_pdf(self) -> None:
        doi = "10.1109/example.2024.1234567"
        landing = "https://ieeexplore.ieee.org/document/1234567"
        stamp = "https://ieeexplore.ieee.org/stamp/stamp.jsp?tp=&arnumber=1234567"
        html_doc = (
            f"<html><head><meta name='citation_doi' content='{doi}'></head>"
            "<body><h1>Paper</h1><p>Abstract text.</p></body></html>"
        )
        driver = FakeBrowserDriver(
            pages={
                f"https://doi.org/{doi}": access.BrowserPageResult(
                    final_url=landing, status_code=200, html=html_doc
                )
            },
            pdfs={
                stamp: access.BrowserPdfResult(
                    final_url=stamp, status_code=200, data=VALID_PDF_BYTES
                )
            },
        )
        rc, rep = self._fetch(driver, doi=doi)
        self.assertEqual(rc, 0, rep)
        self.assertEqual(driver.fetched_pdfs, [stamp])
        self.assertTrue((self.topic / "sources" / "paper-2024.pdf").is_file())

    def test_epdf_viewer_nested_pdf_link_is_followed(self) -> None:
        doi = "10.1234/example.123"
        landing = "https://journal.example.org/article/123"
        viewer = "https://journal.example.org/viewer/123"
        nested_pdf = "https://journal.example.org/files/paper.pdf"
        pdf_with_doi = make_text_pdf([
            "\n".join([f"DOI {doi}"] + ["Measured response remained stable across trials."] * 40),
            "\n".join(["Discussion of the measured response and its limits."] * 40),
        ])
        driver = FakeBrowserDriver(
            pages={
                f"https://doi.org/{doi}": access.BrowserPageResult(
                    final_url=landing,
                    status_code=200,
                    html=abstract_only_html(
                        doi,
                        extra_body=f"<a href='{viewer}' aria-label='View PDF'>PDF</a>",
                    ),
                )
            },
            pdfs={
                viewer: access.BrowserPdfResult(
                    final_url=viewer,
                    status_code=200,
                    data=f"<html><body><a href='{nested_pdf}'>Download PDF</a></body></html>".encode(),
                    content_type="text/html",
                ),
                nested_pdf: access.BrowserPdfResult(
                    final_url=nested_pdf, status_code=200, data=pdf_with_doi
                ),
            },
        )
        rc, rep = self._fetch(driver, doi=doi)
        self.assertEqual(rc, 0, rep)
        self.assertEqual(driver.fetched_pdfs, [viewer, nested_pdf])
        self.assertTrue((self.topic / "sources" / "paper-2024.pdf").is_file())

    def test_pdf_candidate_attempts_are_capped(self) -> None:
        doi = "10.1234/example.123"
        landing = "https://journal.example.org/article/123"
        links = "".join(
            f"<a href='/files/supplement-{i}.pdf'>Supplement {i}</a>" for i in range(12)
        )
        driver = FakeBrowserDriver(
            pages={
                f"https://doi.org/{doi}": access.BrowserPageResult(
                    final_url=landing,
                    status_code=200,
                    html=abstract_only_html(doi, extra_body=links),
                )
            },
            pdfs={},
        )
        rc, rep = self._fetch(driver, doi=doi)
        self.assertEqual(rc, 1)
        self.assertEqual(len(driver.fetched_pdfs), access.MAX_PDF_CANDIDATE_ATTEMPTS)
        self.assertEqual(rep["results"][0]["classification"], "fulltext_not_confirmed")

    def test_html_error_and_http_error_pdf_are_not_saved(self) -> None:
        doi = "10.1145/1234567.1234568"
        landing = f"https://dl.acm.org/doi/{doi}"
        pdf_url = f"https://dl.acm.org/doi/pdf/{doi}"
        for mode, pdf_result, expected in (
            (
                "html_purchase",
                access.BrowserPdfResult(
                    final_url=pdf_url,
                    status_code=200,
                    data=b"<html><body>Purchase PDF. Buy this article.</body></html>",
                    content_type="text/html",
                ),
                "not_entitled",
            ),
            (
                "http_403_magic",
                access.BrowserPdfResult(
                    final_url=pdf_url, status_code=403, data=VALID_PDF_BYTES
                ),
                "not_entitled",
            ),
        ):
            with self.subTest(mode=mode):
                sub_topic = self.base / "research" / f"topic-{mode}"
                (sub_topic / "sources").mkdir(parents=True)
                access.init_access_config(sub_topic, allow_browser_session=True, now=FIXED_NOW)
                driver = FakeBrowserDriver(
                    pages={
                        f"https://doi.org/{doi}": access.BrowserPageResult(
                            final_url=landing, status_code=200, html=abstract_only_html(doi)
                        )
                    },
                    pdfs={pdf_url: pdf_result},
                )
                rc, rep = access.fetch_access(
                    sub_topic,
                    doi=doi,
                    name="paper-2024",
                    profile_dir=self.profile_dir,
                    now=FIXED_NOW,
                    browser_driver=driver,
                    resolver=public_resolver,
                    sleep_fn=lambda _s: None,
                )
                self.assertEqual(rc, 1)
                self.assertEqual(rep["results"][0]["classification"], expected)
                self.assertFalse((sub_topic / "sources" / "paper-2024.pdf").exists())

    def test_landing_http_errors_are_failures_not_success(self) -> None:
        doi = "10.1234/example.123"
        for status in (404, 429, 503):
            with self.subTest(status=status):
                sub_topic = self.base / "research" / f"topic-http-{status}"
                (sub_topic / "sources").mkdir(parents=True)
                access.init_access_config(sub_topic, allow_browser_session=True, now=FIXED_NOW)
                driver = FakeBrowserDriver(
                    pages={
                        f"https://doi.org/{doi}": access.BrowserPageResult(
                            final_url="https://journal.example.org/article/123",
                            status_code=status,
                            html=fulltext_html(doi),
                        )
                    }
                )
                rc, rep = access.fetch_access(
                    sub_topic,
                    doi=doi,
                    name="paper-2024",
                    profile_dir=self.profile_dir,
                    now=FIXED_NOW,
                    browser_driver=driver,
                    resolver=public_resolver,
                    sleep_fn=lambda _s: None,
                )
                self.assertEqual(rc, 1)
                self.assertEqual(rep["results"][0]["status"], "failed")
                self.assertEqual(rep["results"][0]["classification"], f"http_{status}")
                self.assertEqual(driver.fetched_pdfs, [])
                self.assertEqual(list((sub_topic / "sources").iterdir()), [])

    def test_abstract_only_landing_is_pending_failure_not_not_entitled(self) -> None:
        doi = "10.1234/example.123"
        driver = FakeBrowserDriver(
            pages={
                f"https://doi.org/{doi}": access.BrowserPageResult(
                    final_url="https://journal.example.org/article/123",
                    status_code=200,
                    html=abstract_only_html(doi),
                )
            }
        )
        rc, rep = self._fetch(driver, doi=doi)
        self.assertEqual(rc, 1)
        self.assertEqual(rep["results"][0]["classification"], "fulltext_not_confirmed")
        self.assertEqual(rep["not_entitled"], 0)
        queue = json.loads((self.topic / "paywall-queue.json").read_text(encoding="utf-8"))
        self.assertEqual(queue["items"][0]["status"], "pending")
        self.assertFalse((self.topic / "sources" / "paper-2024.md").exists())

    def test_fulltext_html_landing_saves_when_pdf_unavailable(self) -> None:
        doi = "10.1234/example.123"
        landing = "https://journal.example.org/article/123"
        pdf_url = "https://journal.example.org/files/paper.pdf"
        driver = FakeBrowserDriver(
            pages={
                f"https://doi.org/{doi}": access.BrowserPageResult(
                    final_url=landing,
                    status_code=200,
                    html=fulltext_html(
                        doi,
                        extra_head=f"<meta name='citation_pdf_url' content='{pdf_url}'>",
                    ),
                )
            },
            pdfs={},  # PDF 候補は 404 HTML を返します。
        )
        rc, rep = self._fetch(driver, doi=doi)
        self.assertEqual(rc, 0, rep)
        self.assertEqual(rep["results"][0].get("format"), "html")
        saved = self.topic / "sources" / "paper-2024.md"
        self.assertTrue(saved.is_file())
        self.assertIn("Discussion", saved.read_text(encoding="utf-8"))

    def test_fulltext_html_saves_even_if_pdf_link_is_purchase_page(self) -> None:
        doi = "10.1234/example.123"
        landing = "https://journal.example.org/article/123"
        pdf_url = "https://journal.example.org/files/paper.pdf"
        driver = FakeBrowserDriver(
            pages={
                f"https://doi.org/{doi}": access.BrowserPageResult(
                    final_url=landing,
                    status_code=200,
                    html=fulltext_html(
                        doi,
                        extra_head=f"<meta name='citation_pdf_url' content='{pdf_url}'>",
                    ),
                )
            },
            pdfs={
                pdf_url: access.BrowserPdfResult(
                    final_url=pdf_url,
                    status_code=200,
                    data=b"<html><body>Purchase PDF. Buy this article.</body></html>",
                    content_type="text/html",
                )
            },
        )
        rc, rep = self._fetch(driver, doi=doi)
        self.assertEqual(rc, 0, rep)
        self.assertEqual(rep["results"][0].get("format"), "html")

    def test_fulltext_html_with_purchase_barrier_is_not_saved(self) -> None:
        doi = "10.1234/example.123"
        driver = FakeBrowserDriver(
            pages={
                f"https://doi.org/{doi}": access.BrowserPageResult(
                    final_url="https://journal.example.org/article/123",
                    status_code=200,
                    html=fulltext_html(doi, extra_body="<button>Purchase PDF</button>"),
                )
            }
        )
        rc, rep = self._fetch(driver, doi=doi)
        self.assertEqual(rc, 1)
        self.assertEqual(rep["results"][0]["classification"], "not_entitled")
        self.assertFalse((self.topic / "sources" / "paper-2024.md").exists())

    def test_direct_pdf_extraction_failure_retains_binary(self) -> None:
        doi = "10.1234/example.123"
        short_pdf = make_text_pdf(["Short text only."])
        driver = FakeBrowserDriver(
            pages={
                f"https://doi.org/{doi}": access.BrowserPageResult(
                    final_url="https://journal.example.org/files/paper.pdf",
                    status_code=200,
                    html="",
                    content_type="application/pdf",
                    direct_pdf_bytes=short_pdf,
                )
            }
        )
        rc, rep = self._fetch(driver, doi=doi)
        self.assertEqual(rc, 1)
        self.assertEqual(rep["results"][0]["classification"], "pdf_extraction_failed")
        self.assertTrue((self.topic / "inbox" / "paper-2024.unverified.pdf").is_file())
        self.assertEqual(list((self.topic / "sources").iterdir()), [])

    def test_manual_only_platform_is_still_refused_before_browser(self) -> None:
        doi = "10.1080/example.2024.1234567"
        driver = FakeBrowserDriver(pages={})
        rc, rep = self._fetch(driver, doi=doi)
        self.assertEqual(rc, 3)
        self.assertEqual(rep["status"], "manual_only")
        self.assertEqual(driver.opened_urls, [])
        self.assertEqual(driver.fetched_pdfs, [])


class PlaywrightOpenArticlePdfTests(unittest.TestCase):
    """着地応答の PDF 判定（Content-Type とマジックバイト）を検査します。"""

    def _driver_with_page(self, *, final_url: str, status: int, headers: dict, body: bytes, content: str):
        page = type("Page", (), {
            "url": final_url,
            "goto": lambda self=None, *_a, **_kw: type(
                "Resp", (), {"status": status, "headers": headers, "body": lambda self=None: body}
            )(),
            "wait_for_load_state": lambda self=None, *_a, **_kw: None,
            "content": lambda self=None: content,
            "close": lambda self=None: None,
        })()
        driver = access.PlaywrightBrowserDriver(resolver=public_resolver)
        driver._context = type("Ctx", (), {"new_page": lambda self=None: page})()
        return driver

    def test_octet_stream_pdf_bytes_are_direct_pdf(self) -> None:
        for final_url, ctype in (
            ("https://journal.example.org/files/paper.pdf", "application/octet-stream"),
            ("https://journal.example.org/download/123", "application/pdf"),
        ):
            with self.subTest(final_url=final_url, ctype=ctype):
                driver = self._driver_with_page(
                    final_url=final_url,
                    status=200,
                    headers={"content-type": ctype},
                    body=VALID_PDF_BYTES,
                    content="<html>viewer</html>",
                )
                result = driver.open_article("https://journal.example.org/article/123")
                self.assertEqual(result.direct_pdf_bytes, VALID_PDF_BYTES)

    def test_pdf_content_type_with_html_body_returns_html_for_barrier(self) -> None:
        driver = self._driver_with_page(
            final_url="https://journal.example.org/files/paper.pdf",
            status=200,
            headers={"content-type": "application/pdf"},
            body=b"<html><body>Purchase PDF</body></html>",
            content="<html>rendered</html>",
        )
        result = driver.open_article("https://journal.example.org/article/123")
        self.assertIsNone(result.direct_pdf_bytes)
        self.assertIn("Purchase PDF", result.html)

    def test_mislabelled_pdf_url_with_magic_bytes_is_direct_pdf(self) -> None:
        driver = self._driver_with_page(
            final_url="https://journal.example.org/files/paper.pdf",
            status=200,
            headers={"content-type": "text/html"},
            body=VALID_PDF_BYTES,
            content="<html>viewer</html>",
        )
        result = driver.open_article("https://journal.example.org/article/123")
        self.assertEqual(result.direct_pdf_bytes, VALID_PDF_BYTES)


if __name__ == "__main__":
    unittest.main()
