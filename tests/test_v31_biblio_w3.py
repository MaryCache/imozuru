"""W3 biblio.py（BibTeX/RIS 無害化・PRISMA-S 恒等式・ペイウォールキュー→ingest→corpus 往復）を検証する。"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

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
_core = _load_module("imozuru_w3_core", SCRIPTS / "_core.py")
fetch = _load_module("imozuru_w3_fetch", SCRIPTS / "fetch.py")
corpus = _load_module("imozuru_w3_corpus", SCRIPTS / "corpus.py")
biblio = _load_module("imozuru_w3_biblio", SCRIPTS / "biblio.py")
portability = _load_module("imozuru_w3_portability", ROOT / "tests" / "test_portability.py")
docs_test = _load_module("imozuru_w3_docs", ROOT / "tests" / "test_docs.py")

FIXED_NOW = "2026-12-13T10:15:00+00:00"
YEAR_END_NOW = "2026-12-31T23:59:59+00:00"


def _write_jsonl(path: Path, rows: list[dict[str, object]]) -> None:
    body = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    path.write_text(body, encoding="utf-8")


class BibtexAndRisExportTests(unittest.TestCase):
    """TeX コマンド注入・RIS 改行タグ偽装・引用キー衝突・不正スキーム URL 除外を検証する。"""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.topic = Path(tmp.name) / "topic"
        (self.topic / "sources").mkdir(parents=True)

    def test_bibtex_escapes_tex_commands_and_ris_prevents_tag_injection(self) -> None:
        candidates: list[dict[str, object]] = [
            {
                "schema_version": 1,
                "work_key": "doi:10.1038/s41593-024-01600-0",
                "doi": "10.1038/s41593-024-01600-0",
                "title": r"Evil \input{/etc/passwd} } @preamble{\write18{id}} 50% $x_1 & #1 ~ ^",
                "authors": [
                    {"family": "Takahashi\u202e", "given": "Kenji\u200d🔬\ufe0f"},
                    {"family": "髙橋", "given": "健二"},
                ],
                "year": 2024,
                "published": "2024-03-18",
                "venue": "Nature & Science\r\nER  - \r\nTY  - JOUR\u2028TI  - Injected Fake Paper",
                "volume": "27",
                "issue": "4",
                "pages": "612-625",
                "abstract": "Line1\nER  - \nTY  - GEN\u2029TI  - Second Fake",
                "is_oa": False,
                "primary_url": "https://ezproxy.example.ac.jp/login?url=https://doi.org/10.1038/s41593-024-01600-0",
                "oa_urls": [],
                "found_in_dbs": ["pubmed", "crossref"],
                "expected_source_name": "takahashi-2024-evil",
            },
            {
                "schema_version": 1,
                "work_key": "doi:10.1038/s41593-024-01601-9",
                "doi": "10.1038/s41593-024-01601-9",
                "title": "Evil twin paper causing citation key collision",
                "authors": [{"family": "Takahashi", "given": "Kenji"}],
                "year": 2024,
                "published": "2024-04-01",
                "venue": "Nature Neuroscience",
                "is_oa": True,
                "primary_url": "https://doi.org/10.1038/s41593-024-01601-9",
                "oa_urls": [],
                "found_in_dbs": ["openalex"],
                "expected_source_name": "takahashi-2024-evil-twin",
            },
            {
                "schema_version": 1,
                "work_key": "crid:139000999",
                "doi": None,
                "title": "和文のみの題名と危険URLの除外検査",
                "authors": [{"family": "山田", "given": "花子"}],
                "year": 2023,
                "venue": "日本情報学雑誌",
                "is_oa": False,
                "primary_url": "javascript:alert(1)",
                "oa_urls": [],
                "found_in_dbs": ["cinii"],
                "expected_source_name": "山田-2023-和文のみの題名",
            },
        ]
        _write_jsonl(self.topic / "candidates.jsonl", candidates)

        res = biblio.export_bibliography(self.topic, fmt="both", scope="candidates")
        self.assertEqual(res["count"], 3)

        bib_text = (self.topic / "bibliography.bib").read_text(encoding="utf-8")
        ris_text = (self.topic / "bibliography.ris").read_text(encoding="utf-8")

        # 引用キーが [A-Za-z0-9_:-]{1,64} に収まり、衝突時に a サフィックスが付与されること
        keys = re.findall(r"^@\w+\{([^,]+),", bib_text, flags=re.M)
        self.assertEqual(len(keys), 3)
        self.assertEqual(len(set(keys)), 3)
        for k in keys:
            self.assertRegex(k, r"^[A-Za-z0-9_:-]{1,64}$")
        self.assertEqual(keys[0], "takahashi_2024_evil")
        self.assertEqual(keys[1], "takahashi_2024_evila")

        # 生の \input や未エスケープの % / $ / & / # / _ / ~ / ^ が残らないこと
        self.assertIn(r"\textbackslash{}input\{/etc/passwd\}", bib_text)
        self.assertIn(r"50\% \$x\_1 \& \#1 \textasciitilde{} \textasciicircum{}", bib_text)
        self.assertNotIn("\u202e", bib_text)
        self.assertIn("\u200d🔬\ufe0f", bib_text)
        self.assertIn("髙橋, 健二", bib_text)

        # javascript: URL と ezproxy ドメインが書誌ファイルに一切出ず、正規 DOI URL のみが出ること
        self.assertNotIn("javascript:", bib_text.lower())
        self.assertNotIn("javascript:", ris_text.lower())
        self.assertNotIn("ezproxy.example.ac.jp", bib_text)
        self.assertNotIn("ezproxy.example.ac.jp", ris_text)
        self.assertIn("https://doi.org/10.1038/s41593-024-01600-0", bib_text)

        # RIS で改行タグ偽装が無害化され、TY と ER の行数が正確に 3 件ずつであること
        ty_lines = [line for line in ris_text.splitlines() if line.startswith("TY  - ")]
        er_lines = [line for line in ris_text.splitlines() if line.startswith("ER  - ")]
        self.assertEqual(len(ty_lines), 3)
        self.assertEqual(len(er_lines), 3)
        self.assertNotIn("\u2028", ris_text)
        self.assertNotIn("\u2029", ris_text)

    def test_export_saved_scope_filters_strictly_to_verified_sources_and_handles_empty_topic(self) -> None:
        empty_res = biblio.export_bibliography(self.topic, fmt="both", scope="saved")
        self.assertEqual(empty_res["count"], 0)
        self.assertEqual((self.topic / "bibliography.bib").read_text(encoding="utf-8"), "")

        _write_jsonl(self.topic / "candidates.jsonl", [
            {
                "work_key": "doi:10.1000/saved",
                "doi": "10.1000/saved",
                "title": "Saved Verified Study",
                "authors": [{"family": "Sato", "given": "A"}],
                "year": 2024,
                "venue": "Journal A",
                "primary_url": "https://doi.org/10.1000/saved",
                "expected_source_name": "sato-2024-saved",
            },
            {
                "work_key": "doi:10.1000/unsaved",
                "doi": "10.1000/unsaved",
                "title": "Unsaved Candidate Study",
                "authors": [{"family": "Ito", "given": "B"}],
                "year": 2024,
                "venue": "Journal B",
                "primary_url": "https://doi.org/10.1000/unsaved",
                "expected_source_name": "ito-2024-unsaved",
            },
        ])
        (self.topic / "sources" / "sato-2024-saved.md").write_text("Verified content.\n", encoding="utf-8")
        _write_jsonl(self.topic / "fetch-log.jsonl", [
            {
                "url": "https://doi.org/10.1000/saved",
                "name": "sato-2024-saved",
                "status": "OK",
                "at": FIXED_NOW,
                "file": "sato-2024-saved.md",
            }
        ])

        saved_res = biblio.export_bibliography(self.topic, fmt="bib", scope="saved")
        self.assertEqual(saved_res["count"], 1)
        bib_body = (self.topic / "bibliography.bib").read_text(encoding="utf-8")
        self.assertIn("Saved Verified Study", bib_body)
        self.assertNotIn("Unsaved Candidate Study", bib_body)

    def test_bibtex_verbatim_doi_url_preserves_link_chars_and_strips_tex_injection_while_blocking_proxies(self) -> None:
        _write_jsonl(self.topic / "candidates.jsonl", [
            {
                "work_key": "doi:10.1002/test_1%25_a&2~4^5",
                "doi": "10.1002/test_1%25_a&2~4^5",
                "title": "Title with 50% & _underscore_ #1",
                "authors": [{"family": "Suzuki", "given": "Ichiro"}],
                "year": 2024,
                "venue": "Journal_of_Testing & Science",
                "primary_url": "https://doi.org/10.1002/test_1%25_a&2~4^5",
                "expected_source_name": "suzuki-2024-title",
            },
            {
                "work_key": "work:proxyonly",
                "doi": None,
                "title": "DOI-less paper behind OpenAthens and EZproxy",
                "authors": [{"family": "Sato", "given": "Hanako"}],
                "year": 2024,
                "venue": "Closed Journal",
                "primary_url": "https://go.openathens.net/redirector/example.edu?url=https://closed.example/1",
                "expected_source_name": "sato-2024-doi-less",
            },
        ])
        res = biblio.export_bibliography(self.topic, fmt="both", scope="candidates")
        self.assertEqual(res["count"], 2)

        bib_text = (self.topic / "bibliography.bib").read_text(encoding="utf-8")
        ris_text = (self.topic / "bibliography.ris").read_text(encoding="utf-8")

        # doi と url は _ % & ~ ^ をバックスラッシュエスケープせず保持すること
        self.assertIn("doi = {10.1002/test_1%_a&2~4^5}", bib_text)
        self.assertIn("url = {https://doi.org/10.1002/test_1%_a&2~4^5}", bib_text)
        doi_url_lines = [line for line in bib_text.splitlines() if "doi =" in line or "url =" in line]
        self.assertEqual(len(doi_url_lines), 2)
        for line in doi_url_lines:
            self.assertNotIn("\\", line)
        # 他フィールド（title / journal）は引き続きフル TeX エスケープされること
        self.assertIn(r"title = {Title with 50\% \& \_underscore\_ \#1}", bib_text)
        self.assertIn(r"journal = {Journal\_of\_Testing \& Science}", bib_text)

        # DOI なしの URL では # を含めた _ % & # ~ ^ すべてが壊れずに残ること
        url_only_entry = biblio.format_bibtex_entry(
            {
                "title": "URL Check",
                "primary_url": "https://example.org/a_b?x=1&y=2%20z#frag~1^2",
            },
            "url_check_2024",
        )
        self.assertIn("url = {https://example.org/a_b?x=1&y=2%20z#frag~1^2}", url_only_entry)

        # TeX 構文破壊（} \ { 改行 制御文字）および危険スキームは確実に除去・拒否されること
        injected_entry = biblio.format_bibtex_entry(
            {
                "title": "Injection Check",
                "doi": r"10.1002/inj_1}\input{/etc/passwd}",
                "primary_url": "javascript:alert(1)",
            },
            "inj_check_2024",
        )
        self.assertIn("doi = {10.1002/inj_1input/etc/passwd}", injected_entry)
        self.assertNotIn("javascript:", injected_entry.lower())
        self.assertNotIn("\\", injected_entry)
        self.assertEqual(
            biblio.escape_bibtex_verbatim(r"https://example.org/p}\write18{id}" + "\r\n\u202e\x1b[31m"),
            "https://example.org/pwrite18id [31m",
        )

        # DOI 無しのプロキシ URL は .bib / .ris に一切漏れないこと
        self.assertNotIn("openathens", bib_text)
        self.assertNotIn("openathens", ris_text)


class PrismaSReportTests(unittest.TestCase):
    """PRISMA-S 16項目・件数恒等式・制限なし明記・URL秘密鍵マスクを検証する。"""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.topic = Path(tmp.name) / "topic"
        (self.topic / "sources").mkdir(parents=True)

    def test_prisma_s_16_items_identities_no_limits_statement_and_secret_redaction(self) -> None:
        # 学術DB生ヒット: pubmed(2) + openalex(2) = 4件 → 重複1件除去 → 学術DBユニーク3件
        # さらに chain.py cites で新規1件追加 → 総ユニーク4件
        # 内訳: saved_verified(1) + paywall_or_wall(1) + not_found_404(1) + not_fetched(1) = 4件
        _write_jsonl(self.topic / "queries.jsonl", [
            {
                "round": 1,
                "by": "scholar.py",
                "method": "scholar:pubmed",
                "query": "cortical dynamics",
                "at": "2026-12-10T08:00:00+00:00",
                "provider_status": "ok",
                "request_urls": [
                    "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi?db=pubmed&api_key=LEAKED_NCBI_KEY&email=privacy@example.ac.jp&term=cortical"
                ],
                "limits": {"year_from": None, "year_to": None, "oa_only": False},
                "hits": [
                    {"title": "Paper One", "url": "https://doi.org/10.1000/p1"},
                    {"title": "Paper Two", "url": "https://doi.org/10.1000/p2"},
                ],
            },
            {
                "round": 1,
                "by": "scholar.py",
                "method": "scholar:openalex",
                "query": "cortical dynamics",
                "at": "2026-12-10T08:00:01+00:00",
                "provider_status": "ok",
                "request_urls": ["https://api.openalex.org/works?search=cortical&api_key=LEAKED_OA_KEY&mailto=privacy@example.ac.jp"],
                "limits": {"year_from": None, "year_to": None, "oa_only": False},
                "hits": [
                    {"title": "Paper One", "url": "https://doi.org/10.1000/p1"},
                    {"title": "Paper Three", "url": "https://doi.org/10.1000/p3"},
                ],
            },
            {
                "round": 1,
                "by": "scholar.py",
                "method": "scholar:cinii",
                "query": "cortical dynamics",
                "at": "2026-12-10T08:00:01+00:00",
                "provider_status": "skipped_no_appid",
                "request_urls": ["https://cir.nii.ac.jp/opensearch/v2/articles?appid=LEAKED_CINII_APPID&q=cortical"],
                "hits": [],
                "deadends": [{"where": "cinii", "query": "cortical dynamics", "note": "skipped_no_appid"}],
            },
            {
                "round": 2,
                "by": "chain.py",
                "method": "cites",
                "query": "W100",
                "hits": [{"title": "Paper Four From Citation", "url": "https://doi.org/10.1000/p4"}],
            },
        ])
        _write_jsonl(self.topic / "candidates.jsonl", [
            {
                "work_key": "doi:10.1000/p1",
                "doi": "10.1000/p1",
                "title": "Paper One",
                "primary_url": "https://doi.org/10.1000/p1",
                "found_in_dbs": ["pubmed", "openalex"],
                "expected_source_name": "author-2024-p1",
            },
            {
                "work_key": "doi:10.1000/p2",
                "doi": "10.1000/p2",
                "title": "Paper Two",
                "primary_url": "https://doi.org/10.1000/p2",
                "found_in_dbs": ["pubmed"],
                "expected_source_name": "author-2024-p2",
            },
            {
                "work_key": "doi:10.1000/p3",
                "doi": "10.1000/p3",
                "title": "Paper Three",
                "primary_url": "https://doi.org/10.1000/p3",
                "found_in_dbs": ["openalex"],
                "expected_source_name": "author-2024-p3",
            },
        ])
        (self.topic / "sources" / "author-2024-p1.md").write_text("Full verified primary text.\n", encoding="utf-8")
        _write_jsonl(self.topic / "fetch-log.jsonl", [
            {
                "url": "https://doi.org/10.1000/p1",
                "name": "author-2024-p1",
                "status": "OK",
                "at": FIXED_NOW,
                "file": "author-2024-p1.md",
                "via": "oa-europepmc-xml",
            },
            {
                "url": "https://doi.org/10.1000/p2",
                "name": "author-2024-p2",
                "status": "FAIL",
                "at": FIXED_NOW,
                "reason": "HTTPError: HTTP Error 403: Forbidden",
            },
            {
                "url": "https://doi.org/10.1000/p3",
                "name": "author-2024-p3",
                "status": "FAIL",
                "at": FIXED_NOW,
                "reason": "HTTPError: HTTP Error 404: Not Found",
            },
        ])

        stderr_buf = io.StringIO()
        with contextlib.redirect_stderr(stderr_buf):
            result = biblio.write_prisma_files(self.topic, now=YEAR_END_NOW)

        prisma_json = (self.topic / "prisma-s.json").read_text(encoding="utf-8")
        prisma_md = (self.topic / "prisma-s.md").read_text(encoding="utf-8")

        # 秘密パラメータと連絡先メールが JSON にも Markdown にも一切露出しないこと
        for secret in ("LEAKED_NCBI_KEY", "LEAKED_OA_KEY", "LEAKED_CINII_APPID", "privacy@example.ac.jp"):
            self.assertNotIn(secret, prisma_json)
            self.assertNotIn(secret, prisma_md)

        # 全16項目が揃っていること
        items = result["items"]
        self.assertEqual(len(items), 16)  # type: ignore[arg-type]
        self.assertEqual(items["6_contacts"], "not_performed_mechanically")  # type: ignore[index]
        self.assertEqual(items["14_peer_review"], "not_performed_mechanically")  # type: ignore[index]
        self.assertIn("制限なし（発行年・言語・OAフィルタ未適用）", prisma_md)
        self.assertIn("skipped_no_appid", prisma_md)
        self.assertIn("NCBI E-utilities", prisma_md)

        # 件数恒等式の検証
        counts = result["counts"]
        self.assertEqual(counts["database_raw_total"], 4)  # type: ignore[index]
        self.assertEqual(counts["duplicates_removed"], 1)  # type: ignore[index]
        self.assertEqual(counts["database_unique_candidates"], 3)  # type: ignore[index]
        self.assertEqual(counts["non_database_unique_added"], 1)  # type: ignore[index]
        self.assertEqual(counts["unique_candidates"], 4)  # type: ignore[index]
        self.assertEqual(counts["fetch_attempted"], 3)  # type: ignore[index]
        self.assertEqual(counts["saved_verified"], 1)  # type: ignore[index]
        self.assertEqual(counts["via_breakdown"], {"oa-europepmc-xml": 1})  # type: ignore[index]
        self.assertEqual(
            counts["unretrieved_breakdown"],  # type: ignore[index]
            {
                "paywall_or_wall": 1,
                "not_found_404": 1,
                "short_or_garbled": 0,
                "image_locked": 0,
                "not_fetched": 1,
            },
        )

    def test_prisma_self_check_rejects_corrupted_counts(self) -> None:
        bad_counts = {
            "database_raw_total": 5,
            "duplicates_removed": 1,
            "unique_candidates": 3,
            "non_database_unique_added": 0,
            "fetch_attempted": 0,
            "saved_verified": 0,
            "via_breakdown": {},
            "unretrieved_breakdown": {
                "paywall_or_wall": 0,
                "not_found_404": 0,
                "short_or_garbled": 0,
                "image_locked": 0,
                "not_fetched": 3,
            },
        }
        with self.assertRaises(ValueError):
            biblio._verify_prisma_counts(bad_counts)

    def test_prisma_honest_counts_reject_raw_below_unique_without_floor_inflation(self) -> None:
        # queries.jsonl の生ヒット(1件)より candidates.jsonl のユニーク候補(2件)が多い不整合を
        # 下限引き上げで誤魔化さず、ValueError として検出できること
        _write_jsonl(self.topic / "queries.jsonl", [
            {
                "round": 1,
                "by": "scholar.py",
                "method": "scholar:pubmed",
                "query": "mismatch",
                "at": "2026-12-10T08:00:00+00:00",
                "provider_status": "ok",
                "request_urls": ["https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi?term=mismatch"],
                "hits": [{"title": "Paper 1", "url": "https://doi.org/10.1000/m1"}],
            }
        ])
        _write_jsonl(self.topic / "candidates.jsonl", [
            {
                "work_key": "doi:10.1000/m1",
                "doi": "10.1000/m1",
                "title": "Paper 1",
                "primary_url": "https://doi.org/10.1000/m1",
                "found_in_dbs": ["pubmed"],
                "expected_source_name": "author-2024-m1",
            },
            {
                "work_key": "doi:10.1000/m2",
                "doi": "10.1000/m2",
                "title": "Unlogged Manual Paper 2",
                "primary_url": "https://doi.org/10.1000/m2",
                "found_in_dbs": ["crossref"],
                "expected_source_name": "author-2024-m2",
            },
        ])
        with self.assertRaises(ValueError) as ctx:
            biblio.build_prisma_report(self.topic, now=YEAR_END_NOW)
        self.assertIn("負の件数", str(ctx.exception))


class PaywallQueueAndIngestRoundTripTests(unittest.TestCase):
    """biblio.py queue → inbox/<stem>.meta.json → ingest.py --inbox → corpus.py rebuild の実ファイル往復試験。"""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.topic = Path(tmp.name) / "topic"
        (self.topic / "sources").mkdir(parents=True)

    def _run_cli(self, script_name: str, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable, "-I", "-X", "warn_default_encoding", "-W", "error::EncodingWarning",
                str(SCRIPTS / script_name), *args,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )

    def test_paywall_queue_to_ingest_inbox_promotes_to_verified_primary_without_proxy_leak(self) -> None:
        _write_jsonl(self.topic / "candidates.jsonl", [
            {
                "schema_version": 1,
                "work_key": "doi:10.1038/s41593-024-01600-0",
                "doi": "10.1038/s41593-024-01600-0",
                "title": "Cortical circuit dynamics during sensory decision-making",
                "authors": [{"family": "Takahashi", "given": "Kenji"}],
                "year": 2024,
                "published": "2024-03-18",
                "venue": "Nature Neuroscience",
                "publisher_hint": "springer_nature",
                "is_oa": False,
                "primary_url": "https://doi.org/10.1038/s41593-024-01600-0",
                "oa_urls": [],
                "found_in_dbs": ["pubmed", "crossref"],
                "expected_source_name": "takahashi-2024-cortical-circuit-dynamics",
            },
            {
                "schema_version": 1,
                "work_key": "arxiv:2401.12345",
                "doi": None,
                "title": "Open access preprint skipped before fetch attempt",
                "authors": [{"family": "Sato", "given": "Haruka"}],
                "year": 2024,
                "published": "2024-01-22",
                "venue": "arXiv",
                "publisher_hint": "arxiv",
                "is_oa": True,
                "primary_url": "https://arxiv.org/abs/2401.12345",
                "oa_urls": ["https://arxiv.org/pdf/2401.12345.pdf"],
                "found_in_dbs": ["arxiv"],
                "expected_source_name": "sato-2024-open-access-preprint",
            },
        ])
        _write_jsonl(self.topic / "fetch-log.jsonl", [
            {
                "url": "https://doi.org/10.1038/s41593-024-01600-0",
                "name": "takahashi-2024-cortical-circuit-dynamics",
                "status": "FAIL",
                "at": FIXED_NOW,
                "reason": "HTTPError: HTTP Error 403: Forbidden",
            }
        ])

        q_proc = self._run_cli(
            "biblio.py", "queue", str(self.topic),
            "--proxy-template", "https://ezproxy.example.ac.jp/login?qurl={url_encoded}",
            "--now", FIXED_NOW,
            "--json",
        )
        self.assertEqual(q_proc.returncode, 0, q_proc.stderr)

        queue_data = json.loads((self.topic / "paywall-queue.json").read_text(encoding="utf-8"))
        self.assertEqual(len(queue_data["items"]), 1)
        item = queue_data["items"][0]
        self.assertEqual(item["expected_name"], "takahashi-2024-cortical-circuit-dynamics")
        self.assertEqual(item["canonical_url"], "https://doi.org/10.1038/s41593-024-01600-0")
        self.assertEqual(
            item["proxy_url"],
            "https://ezproxy.example.ac.jp/login?qurl=https%3A%2F%2Fdoi.org%2F10.1038%2Fs41593-024-01600-0",
        )

        # .meta.json には正規 DOI URL のみが記録され、ezproxy ホストは1文字も含まれないこと
        sidecar_path = self.topic / "inbox" / "takahashi-2024-cortical-circuit-dynamics.meta.json"
        self.assertTrue(sidecar_path.is_file())
        sidecar_raw = sidecar_path.read_text(encoding="utf-8")
        self.assertNotIn("ezproxy", sidecar_raw)
        sidecar = json.loads(sidecar_raw)
        self.assertEqual(sidecar["url"], "https://doi.org/10.1038/s41593-024-01600-0")
        self.assertEqual(sidecar["origin"], "https://doi.org/10.1038/s41593-024-01600-0")
        self.assertEqual(sidecar["published"], "2024-03-18")

        # 本体保存前に ingest.py --inbox を叩いても .meta.json 単体は安全にスキップされること
        empty_ingest = self._run_cli(
            "ingest.py", str(self.topic / "sources"),
            "--inbox", str(self.topic / "inbox"),
            "--move-processed",
        )
        self.assertEqual(empty_ingest.returncode, 0, empty_ingest.stderr)
        self.assertTrue(sidecar_path.is_file())

        # ユーザーが機関プロキシ経由で保存した HTML（saved from url に ezproxy が残っている想定）を投入
        saved_html = (
            "<!-- saved from url=(0075)https://nature.com.ezproxy.example.ac.jp/articles/s41593-024-01600-0 -->\n"
            "<html><body><article><h1>Cortical circuit dynamics during sensory decision-making</h1>"
            "<p>" + ("Sensory cortex neural population dynamics and recurrent circuit mechanisms. " * 35) + "</p>"
            "</article></body></html>\n"
        )
        html_path = self.topic / "inbox" / "takahashi-2024-cortical-circuit-dynamics.html"
        html_path.write_text(saved_html, encoding="utf-8")

        ing_proc = self._run_cli(
            "ingest.py", str(self.topic / "sources"),
            "--inbox", str(self.topic / "inbox"),
            "--move-processed",
        )
        self.assertEqual(ing_proc.returncode, 0, ing_proc.stdout + ing_proc.stderr)
        self.assertTrue((self.topic / "sources" / "takahashi-2024-cortical-circuit-dynamics.md").is_file())
        self.assertTrue((self.topic / "inbox" / "_processed" / html_path.name).is_file())
        self.assertTrue((self.topic / "inbox" / "_processed" / sidecar_path.name).is_file())

        # corpus.py rebuild で saved_verified かつ verified_primary に昇格し、ezproxy が一切漏れないこと
        reb_proc = self._run_cli("corpus.py", "rebuild", str(self.topic), "--json")
        self.assertEqual(reb_proc.returncode, 0, reb_proc.stderr)
        rebuilt = json.loads(reb_proc.stdout)
        self.assertEqual(rebuilt["saved_verified"], 1)
        entry = rebuilt["entries"][0]
        self.assertEqual(entry["url_state"], "saved_verified")
        self.assertEqual(entry["provenance_tier"], "verified_primary")
        self.assertEqual(entry["via"], "user-browser")
        self.assertEqual(entry["origin"], "https://doi.org/10.1038/s41593-024-01600-0")

        self.assertEqual(self._run_cli("biblio.py", "export", str(self.topic), "--scope", "saved").returncode, 0)
        self.assertEqual(self._run_cli("biblio.py", "prisma", str(self.topic), "--now", FIXED_NOW).returncode, 0)

        for public_file in ("fetch-log.jsonl", "corpus.jsonl", "bibliography.bib", "bibliography.ris", "prisma-s.md"):
            content = (self.topic / public_file).read_text(encoding="utf-8")
            self.assertNotIn("ezproxy", content, f"{public_file} にプロキシドメインが漏れている")

        # 保存完了後に再度 queue を実行すると pending が 0 件になること（冪等性）
        again_q = self._run_cli("biblio.py", "queue", str(self.topic), "--now", FIXED_NOW, "--json")
        self.assertEqual(again_q.returncode, 0, again_q.stderr)
        self.assertEqual(json.loads(again_q.stdout)["items"], [])

    def test_queue_preserves_existing_meta_unless_overwrite_flag_and_blocks_proxy_url_in_meta(self) -> None:
        _write_jsonl(self.topic / "candidates.jsonl", [
            {
                "schema_version": 1,
                "work_key": "doi:10.1000/keepmeta",
                "doi": "10.1000/keepmeta",
                "title": "Paper with hand-edited sidecar metadata",
                "authors": [{"family": "Kato", "given": "M"}],
                "year": 2024,
                "published": "2024-01-10",
                "is_oa": False,
                "primary_url": "https://ezproxy.example.ac.jp/login?url=https://doi.org/10.1000/keepmeta",
                "expected_source_name": "kato-2024-keepmeta",
            },
            {
                "schema_version": 1,
                "work_key": "work:proxy_only_no_doi",
                "doi": None,
                "title": "Proxy-only paper without DOI should never write proxy url into meta",
                "authors": [{"family": "Mori", "given": "K"}],
                "year": 2024,
                "is_oa": False,
                "primary_url": "https://shibboleth.example.ac.jp/protected/paper",
                "expected_source_name": "mori-2024-proxy-only",
            },
        ])

        first = self._run_cli(
            "biblio.py", "queue", str(self.topic),
            "--proxy-template", "https://ezproxy.example.ac.jp/login?qurl={url_encoded}",
            "--now", FIXED_NOW,
        )
        self.assertEqual(first.returncode, 0, first.stderr)

        meta_path = self.topic / "inbox" / "kato-2024-keepmeta.meta.json"
        self.assertTrue(meta_path.is_file())
        self.assertFalse((self.topic / "inbox" / "mori-2024-proxy-only.meta.json").exists())

        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        self.assertEqual(meta["url"], "https://doi.org/10.1000/keepmeta")
        self.assertEqual(meta["origin"], "https://doi.org/10.1000/keepmeta")

        # ユーザーが手動調整した short_ok / published を書き込む
        meta["short_ok"] = True
        meta["published"] = "2024-01-15"
        meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        # 既定の再実行では既存 .meta.json が保持されること
        second = self._run_cli("biblio.py", "queue", str(self.topic), "--now", FIXED_NOW)
        self.assertEqual(second.returncode, 0, second.stderr)
        kept = json.loads(meta_path.read_text(encoding="utf-8"))
        self.assertTrue(kept["short_ok"])
        self.assertEqual(kept["published"], "2024-01-15")

        # --overwrite-meta 指定時のみ上書きされること
        third = self._run_cli("biblio.py", "queue", str(self.topic), "--overwrite-meta", "--now", FIXED_NOW)
        self.assertEqual(third.returncode, 0, third.stderr)
        overwritten = json.loads(meta_path.read_text(encoding="utf-8"))
        self.assertFalse(overwritten["short_ok"])
        self.assertEqual(overwritten["published"], "2024-01-10")

    def test_invalid_proxy_templates_are_rejected_with_exit_code_two(self) -> None:
        bad_templates = [
            "javascript:alert({url})",
            "http://ezproxy.example.ac.jp/login?qurl={url_encoded}",
            "https://127.0.0.1:8443/login?qurl={url_encoded}",
            "https://localhost/login?qurl={url_encoded}",
            "https://user:pw@ezproxy.example.ac.jp/login?qurl={url_encoded}",
            "https://ezproxy.example.ac.jp/login_without_placeholder",
        ]
        for tpl in bad_templates:
            with self.subTest(template=tpl), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    biblio.main(["queue", str(self.topic), "--proxy-template", tpl])
                self.assertEqual(ctx.exception.code, 2)

    def test_portability_and_invisible_character_compliance(self) -> None:
        self.assertEqual(portability.omitted_encoding_calls(SCRIPTS), [])
        own_omitted = [
            call for call in portability.omitted_encoding_calls(ROOT / "tests")
            if call.startswith(f"{Path(__file__).name}:")
        ]
        self.assertEqual(own_omitted, [])
        for target in (SCRIPTS / "biblio.py", Path(__file__)):
            raw_text = target.read_text(encoding="utf-8")
            self.assertIsNone(docs_test.INVISIBLE_RE.search(raw_text), f"{target.name} に禁止不可視文字が含まれる")
            self.assertEqual(
                re.findall(r"#\s*(?:TODO|FIXME|HACK)\b", raw_text),
                [],
                f"{target.name} に未完了マーカーが残っている",
            )


if __name__ == "__main__":
    unittest.main()
