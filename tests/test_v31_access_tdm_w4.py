"""v3.1.0 W4: access.py のオプトイン境界（fail-closed）と層2B 公式 TDM API 連携を検査する。

実ネットワークへは一切接続せず、127.0.0.1 の ThreadingHTTPServer モックだけで検証する。
"""

from __future__ import annotations

import ast
import http.server
import importlib.util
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
sys.path.insert(0, str(SCRIPTS))
import _core  # noqa: E402
import access  # noqa: E402
import corpus  # noqa: E402
import fetch  # noqa: E402

FIXED_NOW = "2026-12-14T00:00:00+00:00"
PERSONAL_TOKENS = ("cache" + "08", "~/" + ".cl" + "aude", "CLAUDE" + ".md", "yomi" + "yasu")


def make_text_pdf(pages: list[str]) -> bytes:
    """pdftotext と pdfminer.six の双方が抽出でき、ページ索引も生成される最小の複数ページ PDF を組む。"""
    objects: list[bytes] = []

    def add(body: bytes) -> int:
        objects.append(body)
        return len(objects)

    font = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    page_ids: list[int] = []
    pages_id = len(objects) + 1 + 2 * len(pages)
    for text in pages:
        stream = ["BT", "/F1 9 Tf", "24 760 Td", "11 TL"]
        for line in text.splitlines():
            escaped = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            stream.append(f"({escaped}) Tj T*")
        stream.append("ET")
        raw_stream = "\n".join(stream).encode("latin-1")
        content_id = add(
            b"<< /Length " + str(len(raw_stream)).encode("ascii") + b" >>\nstream\n" + raw_stream + b"\nendstream"
        )
        page_ids.append(
            add(
                f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 612 792] "
                f"/Contents {content_id} 0 R /Resources << /Font << /F1 {font} 0 R >> >> >>".encode("ascii")
            )
        )
    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    assert add(f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode("ascii")) == pages_id
    catalog = add(f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode("ascii"))

    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = []
    for num, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{num} 0 obj\n".encode("ascii") + obj + b"\nendobj\n"
    xref_pos = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("ascii")
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode("ascii")
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root {catalog} 0 R >>\n"
        f"startxref\n{xref_pos}\n%%EOF\n"
    ).encode("ascii")
    return bytes(out)


SAMPLE_PAGE_1 = "\n".join([
    "Hippocampal sharp-wave ripples coordinate cortical memory consolidation across sleep stages.",
    *([
        "Closed-loop electrophysiological recordings demonstrate replay fidelity across CA1 ensembles."
    ] * 28),
])
SAMPLE_PAGE_2 = "\n".join([
    "Optogenetic disruption during slow-wave sleep selectively impairs spatial recall performance.",
    *([
        "Control stimulation outside ripple windows preserved behavioral discrimination accuracy."
    ] * 28),
])
VALID_PDF_BYTES = make_text_pdf([SAMPLE_PAGE_1, SAMPLE_PAGE_2])


def run_cli(*args: str, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("IMOZURU_")}
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [
            sys.executable,
            "-I",
            "-X",
            "warn_default_encoding",
            "-W",
            "error::EncodingWarning",
            str(SCRIPTS / "access.py"),
            *args,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=60,
        check=False,
    )


class ModuleHygieneW4Tests(unittest.TestCase):
    """トップレベル依存制約・encoding 明示・不可視文字ゼロを検査する。"""

    def test_top_level_imports_only_stdlib_core_and_fetch_with_lazy_playwright(self) -> None:
        source = (SCRIPTS / "access.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        top_imports: set[str] = set()
        all_imports: set[str] = set()
        for node in tree.body:
            if isinstance(node, ast.Import):
                top_imports.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                top_imports.add(node.module.split(".")[0])
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                all_imports.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                all_imports.add(node.module.split(".")[0])

        extra_top = top_imports - set(sys.stdlib_module_names) - {"_core", "fetch"}
        self.assertEqual(extra_top, set(), f"許可外のトップレベル import: {extra_top}")
        self.assertNotIn("playwright", top_imports)
        self.assertIn("playwright", all_imports)

    def test_no_personal_tokens_and_encoding_explicit(self) -> None:
        spec = importlib.util.spec_from_file_location("port_check", ROOT / "tests" / "test_portability.py")
        assert spec and spec.loader
        port_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(port_mod)
        self.assertEqual(port_mod.omitted_encoding_calls(SCRIPTS), [])

        for path in (SCRIPTS / "access.py", Path(__file__)):
            text = path.read_text(encoding="utf-8")
            for tok in PERSONAL_TOKENS:
                self.assertNotIn(tok, text)


class FailClosedConfigW4Tests(unittest.TestCase):
    """設定未作成・未承認・未知キー・symlink・不正ファイル名では1バイトも通信せず停止する。"""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.topic = self.root / "topic"
        (self.topic / "sources").mkdir(parents=True)
        self.hits: list[str] = []

        hits_ref = self.hits

        class SpyHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                hits_ref.append(self.path)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(VALID_PDF_BYTES)

            def log_message(self, *_args: object) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), SpyHandler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.mock_base = f"http://127.0.0.1:{self.server.server_port}"

    def test_missing_or_disabled_config_sends_zero_bytes_and_exits_3(self) -> None:
        # 1) access-config.json 未作成
        res_missing = run_cli(
            "fetch", str(self.topic), "--doi", "10.1016/j.neuron.2024.01.005", "--name", "smith-2024", "--json",
            env_extra={"IMOZURU_ELSEVIER_API_KEY": "els-dummy"},
        )
        self.assertEqual(res_missing.returncode, 3, res_missing.stderr)
        self.assertEqual(json.loads(res_missing.stdout)["status"], "opt_in_required")
        self.assertEqual(self.hits, [])

        # 2) init-config 既定（両方 false）
        init_closed = run_cli("init-config", str(self.topic), "--now", FIXED_NOW)
        self.assertEqual(init_closed.returncode, 0, init_closed.stderr)
        cfg = json.loads(init_closed.stdout)
        self.assertIs(cfg["allow_tdm_api"], False)
        self.assertIs(cfg["allow_browser_session"], False)
        self.assertIs(cfg["terms_acknowledged"], False)

        # --overwrite 無しの再作成は拒否される
        dup = run_cli("init-config", str(self.topic))
        self.assertEqual(dup.returncode, 1)

        res_closed = run_cli(
            "fetch", str(self.topic), "--doi", "10.1016/j.neuron.2024.01.005", "--name", "smith-2024", "--json",
            env_extra={"IMOZURU_ELSEVIER_API_KEY": "els-dummy"},
        )
        self.assertEqual(res_closed.returncode, 3)
        self.assertEqual(self.hits, [])

        # 3) allow_browser_session のみ true だが --no-browser 指定（実効経路ゼロ）
        init_b = run_cli("init-config", str(self.topic), "--allow-browser-session", "--i-accept-terms", "--overwrite", "--now", FIXED_NOW)
        self.assertEqual(init_b.returncode, 0, init_b.stderr)
        rc, rep = access.fetch_access(
            self.topic,
            doi="10.1016/j.neuron.2024.01.005",
            name="smith-2024",
            no_browser=True,
            tdm_base_urls={"elsevier": self.mock_base},
        )
        self.assertEqual(rc, 3)
        self.assertEqual(rep["status"], "opt_in_required")
        self.assertEqual(self.hits, [])

    def test_unknown_keys_duplicate_keys_bounds_and_symlink_fail_closed_with_zero_traffic(self) -> None:
        cfg_path = self.topic / "access-config.json"
        bad_payloads = [
            "{",
            "[]",
            '{"schema_version": 2, "allow_tdm_api": true, "terms_acknowledged": true}',
            '{"schema_version": 1, "allow_tdm_api": true, "terms_acknowledged": true, "unknown_flag": true}',
            '{"schema_version": 1, "allow_tdm_api": true, "allow_tdm_api": false, "terms_acknowledged": true}',
            '{"schema_version": 1, "allow_tdm_api": "yes", "terms_acknowledged": true}',
            '{"schema_version": 1, "allow_tdm_api": true, "terms_acknowledged": true, "max_browser_fetches": 0}',
            '{"schema_version": 1, "allow_tdm_api": true, "terms_acknowledged": true, "max_browser_fetches": 26}',
            '{"schema_version": 1, "allow_tdm_api": true, "terms_acknowledged": true, "max_browser_fetches": NaN}',
        ]
        with mock.patch.dict(os.environ, {"IMOZURU_ELSEVIER_API_KEY": "els-dummy"}):
            for text in bad_payloads:
                cfg_path.write_text(text, encoding="utf-8")
                with self.subTest(text=text):
                    rc, rep = access.fetch_access(
                        self.topic,
                        doi="10.1016/j.neuron.2024.01.005",
                        name="smith-2024",
                        no_browser=True,
                        tdm_base_urls={"elsevier": self.mock_base},
                    )
                    self.assertEqual(rc, 1)
                    self.assertEqual(rep["status"], "invalid_config")
                    self.assertEqual(self.hits, [])

        # terms_acknowledged: false の手書き改ざんは終了コード 3 で拒否
        cfg_path.write_text(
            json.dumps({
                "schema_version": 1,
                "allow_tdm_api": True,
                "allow_browser_session": False,
                "terms_acknowledged": False,
                "acknowledged_at": None,
                "max_browser_fetches": 10,
            }),
            encoding="utf-8",
        )
        rc_unack, _ = access.fetch_access(
            self.topic,
            doi="10.1016/j.neuron.2024.01.005",
            name="smith-2024",
            no_browser=True,
            tdm_base_urls={"elsevier": self.mock_base},
        )
        self.assertEqual(rc_unack, 3)
        self.assertEqual(self.hits, [])

        # symlink 設定ファイルの拒否
        cfg_path.unlink()
        outside = self.root / "outside-config.json"
        outside.write_text(
            json.dumps({
                "schema_version": 1,
                "allow_tdm_api": True,
                "allow_browser_session": False,
                "terms_acknowledged": True,
                "acknowledged_at": FIXED_NOW,
                "max_browser_fetches": 10,
            }),
            encoding="utf-8",
        )
        try:
            cfg_path.symlink_to(outside)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlink 未対応環境: {exc}")
        rc_sym, _ = access.fetch_access(
            self.topic,
            doi="10.1016/j.neuron.2024.01.005",
            name="smith-2024",
            no_browser=True,
            tdm_base_urls={"elsevier": self.mock_base},
        )
        self.assertEqual(rc_sym, 1)
        self.assertEqual(self.hits, [])

    def test_abbreviated_cli_flags_and_unsafe_source_names_or_pirate_urls_are_rejected(self) -> None:
        # allow_abbrev=False により略記オプション --allow-tdm は終了コード 2
        bad_abbrev = run_cli("init-config", str(self.topic), "--allow-tdm")
        self.assertEqual(bad_abbrev.returncode, 2)

        # 境界値: max-browser-fetches 1 と 25 は成功、0 と 26 は終了コード 2
        # M5: --allow-tdm-api / --allow-browser-session は --i-accept-terms 無しだと設定を書かず終了コード 2
        no_terms_topic = self.root / "no-terms-topic"
        no_terms_topic.mkdir()
        no_terms_proc = run_cli("init-config", str(no_terms_topic), "--allow-tdm-api")
        self.assertEqual(no_terms_proc.returncode, 2)
        self.assertIn("--i-accept-terms", no_terms_proc.stderr)
        self.assertFalse((no_terms_topic / "access-config.json").exists())

        for ok_bound in ("1", "25"):
            ok_proc = run_cli(
                "init-config", str(self.topic), "--allow-tdm-api", "--i-accept-terms",
                "--max-browser-fetches", ok_bound, "--overwrite", "--now", FIXED_NOW,
            )
            self.assertEqual(ok_proc.returncode, 0, ok_proc.stderr)
        for ng_bound in ("0", "26"):
            ng_proc = run_cli(
                "init-config", str(self.topic), "--allow-tdm-api", "--i-accept-terms",
                "--max-browser-fetches", ng_bound, "--overwrite",
            )
            self.assertEqual(ng_proc.returncode, 2)

        with mock.patch.dict(os.environ, {"IMOZURU_ELSEVIER_API_KEY": "els-dummy"}):
            for unsafe_name in ("..", "../escape", "a/b", "CON", "paper.pages", "bad\x00name", "bad" + chr(0x202E) + "pdf"):
                with self.subTest(unsafe_name=unsafe_name):
                    rc, _ = access.fetch_access(
                        self.topic,
                        doi="10.1016/j.neuron.2024.01.005",
                        name=unsafe_name,
                        no_browser=True,
                        tdm_base_urls={"elsevier": self.mock_base},
                    )
                    self.assertEqual(rc, 1)
                    self.assertEqual(self.hits, [])

            rc_pirate, rep_pirate = access.fetch_access(
                self.topic,
                url="https://sci-hub.se/10.1016/j.neuron.2024.01.005",
                name="clean-name",
                no_browser=True,
                tdm_base_urls={"elsevier": self.mock_base},
            )
            self.assertEqual(rc_pirate, 1)
            self.assertIn("海賊版", str(rep_pirate["reason"]))
            self.assertEqual(self.hits, [])

    def test_status_never_exposes_raw_tdm_secret_values(self) -> None:
        init_st = run_cli("init-config", str(self.topic), "--allow-tdm-api", "--i-accept-terms", "--now", FIXED_NOW)
        self.assertEqual(init_st.returncode, 0, init_st.stderr)
        secret_val = "SUPER_SECRET_TDM_KEY_VALUE_8899"
        proc = run_cli(
            "status", str(self.topic), "--json",
            env_extra={"IMOZURU_ELSEVIER_API_KEY": secret_val, "IMOZURU_WILEY_TDM_TOKEN": secret_val},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn(secret_val, proc.stdout)
        self.assertNotIn(secret_val, proc.stderr)
        parsed = json.loads(proc.stdout)
        self.assertIs(parsed["tdm_keys_configured"]["elsevier_api_key"], True)
        self.assertIs(parsed["tdm_keys_configured"]["wiley_tdm_token"], True)
        self.assertIs(parsed["tdm_keys_configured"]["springer_tdm_api_key"], False)


def _extract_test_pdf_fallback(pdf_path: Path) -> str:
    """外部 PDF 抽出器が無い環境向けに、BT ... ET ページ単位を \\f 連結で抽出する。"""
    raw = pdf_path.read_bytes().decode("latin-1", errors="ignore")
    pages: list[str] = []
    cur_lines: list[str] | None = None
    suffix = ") Tj T*"
    for line in raw.splitlines():
        if line == "BT":
            cur_lines = []
        elif line == "ET":
            if cur_lines is not None:
                pages.append("\n".join(cur_lines))
                cur_lines = None
        elif cur_lines is not None and line.startswith("(") and line.endswith(suffix):
            body = line[1:-len(suffix)]
            body = body.replace("\\(", "(").replace("\\)", ")").replace("\\\\", "\\")
            cur_lines.append(body)
    text = "\f".join(pages) + ("\f" if pages else "")
    pdf_path.with_suffix(".txt").write_text(text, encoding="utf-8")
    return text


class OfficialTdmPublishersW4Tests(unittest.TestCase):
    """Elsevier・Springer Nature・Wiley の3公式 TDM ドライバをローカルモックサーバーで検査する。"""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.topic = self.root / "neuro-topic"
        (self.topic / "sources").mkdir(parents=True)
        access.init_access_config(self.topic, allow_tdm_api=True, now=FIXED_NOW)
        if access.fetch.pdf_text_command(Path("dummy.pdf"), Path("dummy.txt")) is None:
            patcher = mock.patch.object(
                access.fetch, "pdf_to_text", side_effect=_extract_test_pdf_fallback
            )
            patcher.start()
            self.addCleanup(patcher.stop)

        self.api_requests: list[tuple[str, str, dict[str, str]]] = []
        self.cdn_requests: list[tuple[str, str, dict[str, str]]] = []
        self.evil_requests: list[str] = []
        self._setup_servers()

    def _setup_servers(self) -> None:
        evil_reqs = self.evil_requests

        class EvilHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                evil_reqs.append(self.path)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(VALID_PDF_BYTES)

            def log_message(self, *_args: object) -> None:
                pass

        self.evil_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), EvilHandler)
        threading.Thread(target=self.evil_server.serve_forever, daemon=True).start()
        self.addCleanup(self.evil_server.server_close)
        self.addCleanup(self.evil_server.shutdown)
        self.evil_base = f"http://127.0.0.1:{self.evil_server.server_port}"

        cdn_reqs = self.cdn_requests

        class WileyCdnHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                hdrs = {k.lower(): v for k, v in self.headers.items()}
                cdn_reqs.append((self.command, self.path, hdrs))
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Length", str(len(VALID_PDF_BYTES)))
                self.end_headers()
                self.wfile.write(VALID_PDF_BYTES)

            def log_message(self, *_args: object) -> None:
                pass

        self.cdn_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), WileyCdnHandler)
        threading.Thread(target=self.cdn_server.serve_forever, daemon=True).start()
        self.addCleanup(self.cdn_server.server_close)
        self.addCleanup(self.cdn_server.shutdown)
        self.cdn_base = f"http://127.0.0.1:{self.cdn_server.server_port}"

        api_reqs = self.api_requests
        cdn_base = self.cdn_base
        evil_base = self.evil_base

        class MainTdmHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                hdrs = {k.lower(): v for k, v in self.headers.items()}
                api_reqs.append((self.command, self.path, hdrs))
                accept = hdrs.get("accept", "")

                # --- Elsevier ---
                if self.path.startswith("/content/article/doi/10.1016/j.neuron.2024.01.005"):
                    if "application/pdf" in accept and "view=FULL" not in self.path:
                        self.send_response(200)
                        self.send_header("Content-Type", "application/pdf")
                        self.send_header("Content-Length", str(len(VALID_PDF_BYTES)))
                        self.end_headers()
                        self.wfile.write(VALID_PDF_BYTES)
                        return
                if self.path.startswith("/content/article/doi/10.1016/j.cell.2024.02.010"):
                    if "view=FULL" not in self.path:
                        self.send_response(406)
                        self.end_headers()
                        return
                    paras = "".join(
                        f"<ce:para>Cortical engram reactivation sentence {i} in full Elsevier XML.</ce:para>"
                        for i in range(45)
                    )
                    xml = (
                        '<?xml version="1.0" encoding="UTF-8"?>'
                        '<full-text-retrieval-response'
                        ' xmlns="http://www.elsevier.com/xml/svapi/article/dtd"'
                        ' xmlns:prism="http://prismstandard.org/namespaces/basic/2.0/"'
                        ' xmlns:dc="http://purl.org/dc/elements/1.1/"'
                        ' xmlns:xocs="http://www.elsevier.com/xml/xocs/dtd"'
                        ' xmlns:ce="http://www.elsevier.com/xml/common/dtd">'
                        "<coredata>"
                        "<prism:doi>10.1016/j.cell.2024.02.010</prism:doi>"
                        "<dc:title>Engram Maturation Dynamics</dc:title>"
                        "<prism:publicationName>Cell</prism:publicationName>"
                        "<prism:coverDate>2024-02-15</prism:coverDate>"
                        "<dc:creator>Tanaka, Kenji</dc:creator>"
                        "<dc:description>Full abstract of engram dynamics.</dc:description>"
                        "</coredata>"
                        "<originalText><xocs:doc><ce:sections>"
                        "<ce:section><ce:section-title>Results</ce:section-title>"
                        f"{paras}</ce:section>"
                        "</ce:sections></xocs:doc></originalText>"
                        "</full-text-retrieval-response>"
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/xml; charset=utf-8")
                    self.send_header("Content-Length", str(len(xml)))
                    self.end_headers()
                    self.wfile.write(xml)
                    return

                if self.path.startswith("/content/article/doi/10.1016/j.cell.2024.99.999"):
                    # META_ABS のみで全文セクションが無い応答
                    abs_only = (
                        '<?xml version="1.0" encoding="UTF-8"?>'
                        '<full-text-retrieval-response'
                        ' xmlns="http://www.elsevier.com/xml/svapi/article/dtd"'
                        ' xmlns:prism="http://prismstandard.org/namespaces/basic/2.0/"'
                        ' xmlns:dc="http://purl.org/dc/elements/1.1/">'
                        "<coredata>"
                        "<prism:doi>10.1016/j.cell.2024.99.999</prism:doi>"
                        "<dc:title>Abstract Only Paper</dc:title>"
                        "<dc:description>" + ("Long abstract filler text. " * 100) + "</dc:description>"
                        "</coredata></full-text-retrieval-response>"
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/xml; charset=utf-8")
                    self.send_header("Content-Length", str(len(abs_only)))
                    self.end_headers()
                    self.wfile.write(abs_only)
                    return

                if self.path.startswith("/content/article/doi/10.1016/j.preview.pdf"):
                    if "view=FULL" not in self.path:
                        preview_pdf = make_text_pdf([
                            "First Page Preview\n"
                            + ("Abstract: Short unentitled preview text only. " * 90)
                        ])
                        self.send_response(200)
                        self.send_header("Content-Type", "application/pdf")
                        self.send_header("Content-Length", str(len(preview_pdf)))
                        self.end_headers()
                        self.wfile.write(preview_pdf)
                        return
                    self.send_response(403)
                    self.end_headers()
                    return

                if self.path.startswith("/content/article/doi/10.1016/j.elsstatus.pdf"):
                    if "view=FULL" not in self.path:
                        self.send_response(200)
                        self.send_header("Content-Type", "application/pdf")
                        self.send_header("X-ELS-Status", "not entitled")
                        self.send_header("Content-Length", str(len(VALID_PDF_BYTES)))
                        self.end_headers()
                        self.wfile.write(VALID_PDF_BYTES)
                        return
                    self.send_response(403)
                    self.end_headers()
                    return

                if self.path.startswith("/content/article/doi/10.1016/j.evil.redirect"):
                    self.send_response(302)
                    self.send_header("Location", f"{evil_base}/steal")
                    self.end_headers()
                    return

                # --- Springer Nature ---
                if self.path.startswith("/xmldata/jats") or self.path.startswith("/openaccess/jats"):
                    if "10.1007%2Fs00429-024-02777-1" in self.path or "10.1007/s00429-024-02777-1" in self.path:
                        body_p = " ".join(
                            f"Thalamocortical spindle coupling sentence {i} verified in JATS body."
                            for i in range(45)
                        )
                        jats = (
                            '<?xml version="1.0" encoding="UTF-8"?>'
                            "<response><records><article>"
                            "<front><journal-meta><journal-title-group>"
                            "<journal-title>Brain Structure and Function</journal-title>"
                            "</journal-title-group></journal-meta>"
                            "<article-meta>"
                            '<article-id pub-id-type="doi">10.1007/s00429-024-02777-1</article-id>'
                            "<title-group><article-title>Spindle Coupling in Cortex</article-title></title-group>"
                            "<pub-date><year>2024</year></pub-date>"
                            "<abstract><p>Summary of thalamocortical coupling.</p></abstract>"
                            "</article-meta></front>"
                            f"<body><sec><title>Introduction</title><p>{body_p}</p></sec></body>"
                            "</article></records></response>"
                        ).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/xml; charset=utf-8")
                        self.send_header("Content-Length", str(len(jats)))
                        self.end_headers()
                        self.wfile.write(jats)
                        return

                    if "10.1038%2Fs41586-024-00001-x" in self.path or "10.1038/s41586-024-00001-x" in self.path:
                        # Nature 本誌で実際に起きる <body> 無し空殻 JATS（抄録は 1,500 字超）
                        empty_shell = (
                            '<?xml version="1.0" encoding="UTF-8"?>'
                            "<response><records><article>"
                            "<front><article-meta>"
                            '<article-id pub-id-type="doi">10.1038/s41586-024-00001-x</article-id>'
                            "<title-group><article-title>Shell Only Nature Article</article-title></title-group>"
                            "<abstract><p>" + ("Abstract text without full body permissions. " * 60) + "</p></abstract>"
                            "</article-meta></front>"
                            "</article></records></response>"
                        ).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/xml; charset=utf-8")
                        self.send_header("Content-Length", str(len(empty_shell)))
                        self.end_headers()
                        self.wfile.write(empty_shell)
                        return

                    if "10.1007%2Fxxe-attack" in self.path:
                        xxe = (
                            b'<?xml version="1.0"?><!DOCTYPE response [<!ENTITY xxe "BOOM">]>'
                            b"<response><records><article><body><p>&xxe;</p></body></article></records></response>"
                        )
                        self.send_response(200)
                        self.send_header("Content-Type", "application/xml")
                        self.send_header("Content-Length", str(len(xxe)))
                        self.end_headers()
                        self.wfile.write(xxe)
                        return

                # --- Wiley ---
                if self.path == "/onlinelibrary/tdm/v1/articles/10.1002%2Fhipo.23599":
                    self.send_response(302)
                    self.send_header(
                        "Location",
                        f"{cdn_base}/doi/pdfdirect/10.1002/hipo.23599"
                        "?X-Amz-Security-Token=AMZ_TOK_SECRET&X-Amz-Signature=AMZ_SIG_SECRET&tid=TID99&sid=SID88",
                    )
                    self.end_headers()
                    return

                if self.path == "/onlinelibrary/tdm/v1/articles/10.1111%2Fejn.16200":
                    self.send_response(302)
                    self.send_header("Location", f"{cdn_base}/doi/pdfdirect/10.1111/ejn.16200")
                    self.end_headers()
                    return

                if self.path == "/onlinelibrary/tdm/v1/articles/10.1002%2Fevil.redirect":
                    self.send_response(302)
                    self.send_header("Location", f"{evil_base}/hijack.pdf")
                    self.end_headers()
                    return

                self.send_response(404)
                self.end_headers()

            def log_message(self, *_args: object) -> None:
                pass

        self.api_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MainTdmHandler)
        threading.Thread(target=self.api_server.serve_forever, daemon=True).start()
        self.addCleanup(self.api_server.server_close)
        self.addCleanup(self.api_server.shutdown)
        self.api_base = f"http://127.0.0.1:{self.api_server.server_port}"
        self.tdm_bases = {
            "elsevier": self.api_base,
            "springer": self.api_base,
            "wiley": self.api_base,
            "wiley_cdn": self.cdn_base,
        }

    def test_elsevier_pdf_and_full_xml_save_verified_sources_and_reject_abstract_only_or_cross_host(self) -> None:
        env = {
            "IMOZURU_ELSEVIER_API_KEY": "els-key-alpha-777",
            "IMOZURU_ELSEVIER_INSTTOKEN": "els-inst-beta-888",
        }
        with mock.patch.dict(os.environ, env):
            # 1) PDF 取得成功
            rc1, rep1 = access.fetch_access(
                self.topic,
                doi="10.1016/j.neuron.2024.01.005",
                name="smith-2024-neuron",
                no_browser=True,
                tdm_base_urls=self.tdm_bases,
                sleep_fn=lambda _s: None,
            )
            self.assertEqual(rc1, 0, rep1)
            self.assertTrue((self.topic / "sources" / "smith-2024-neuron.pdf").is_file())
            self.assertTrue((self.topic / "sources" / "smith-2024-neuron.txt").is_file())
            self.assertIn("sharp-wave ripples", (self.topic / "sources" / "smith-2024-neuron.txt").read_text(encoding="utf-8"))
            self.assertEqual(self.api_requests[0][2].get("x-els-apikey"), "els-key-alpha-777")
            self.assertEqual(self.api_requests[0][2].get("x-els-insttoken"), "els-inst-beta-888")

            # 2) PDF 406 → FULL XML フォールバック成功
            rc2, rep2 = access.fetch_access(
                self.topic,
                doi="10.1016/j.cell.2024.02.010",
                name="tanaka-2024-cell",
                no_browser=True,
                tdm_base_urls=self.tdm_bases,
                sleep_fn=lambda _s: None,
            )
            self.assertEqual(rc2, 0, rep2)
            md_path = self.topic / "sources" / "tanaka-2024-cell.md"
            self.assertTrue(md_path.is_file())
            self.assertIn("Cortical engram reactivation sentence 1", md_path.read_text(encoding="utf-8"))

            # 3) META_ABS（本文セクションなし）は保存拒否
            rc3, _ = access.fetch_access(
                self.topic,
                doi="10.1016/j.cell.2024.99.999",
                name="abs-only-cell",
                no_browser=True,
                tdm_base_urls=self.tdm_bases,
                sleep_fn=lambda _s: None,
            )
            self.assertEqual(rc3, 1)
            self.assertFalse((self.topic / "sources" / "abs-only-cell.md").exists())

            # 4) 許可外ホストへの 302 リダイレクトは即遮断し、外部へ API キーを1バイトも送らない
            rc4, _ = access.fetch_access(
                self.topic,
                doi="10.1016/j.evil.redirect",
                name="evil-els",
                no_browser=True,
                tdm_base_urls=self.tdm_bases,
                sleep_fn=lambda _s: None,
            )
            self.assertEqual(rc4, 1)
            self.assertEqual(self.evil_requests, [])

        logs = [json.loads(line) for line in (self.topic / "fetch-log.jsonl").read_text(encoding="utf-8").splitlines()]
        by_name = {r["name"]: r for r in logs}
        self.assertEqual(by_name["smith-2024-neuron"]["via"], "tdm-elsevier")
        self.assertEqual(by_name["smith-2024-neuron"]["origin"], "https://doi.org/10.1016/j.neuron.2024.01.005")
        self.assertEqual(by_name["tanaka-2024-cell"]["via"], "tdm-elsevier")
        rebuilt = corpus.rebuild_corpus(self.topic)
        self.assertEqual(rebuilt["saved_verified"], 2)

    def test_springer_jats_requires_body_element_rejects_entity_and_redacts_api_key_everywhere(self) -> None:
        secret_key = "SPRINGER_TDM_SECRET_KEY_4242"
        with mock.patch.dict(os.environ, {"IMOZURU_SPRINGER_TDM_API_KEY": secret_key}):
            # 1) 正常な <body> 付き JATS は保存される
            rc_ok, rep_ok = access.fetch_access(
                self.topic,
                doi="10.1007/s00429-024-02777-1",
                name="spindle-2024-springer",
                no_browser=True,
                tdm_base_urls=self.tdm_bases,
                sleep_fn=lambda _s: None,
            )
            self.assertEqual(rc_ok, 0, rep_ok)
            saved_md = (self.topic / "sources" / "spindle-2024-springer.md").read_text(encoding="utf-8")
            self.assertIn("Thalamocortical spindle coupling sentence 10", saved_md)
            self.assertNotIn(secret_key, saved_md)
            self.assertIn("api_key=[REDACTED]", saved_md)

            # 2) Nature 10.1038 風の <body> 無し空殻 JATS は確実に拒否される
            rc_shell, rep_shell = access.fetch_access(
                self.topic,
                doi="10.1038/s41586-024-00001-x",
                name="nature-empty-shell",
                no_browser=True,
                tdm_base_urls=self.tdm_bases,
                sleep_fn=lambda _s: None,
            )
            self.assertEqual(rc_shell, 1)
            self.assertFalse((self.topic / "sources" / "nature-empty-shell.md").exists())
            self.assertIn("<body>", json.dumps(rep_shell, ensure_ascii=False))

            # 3) <!ENTITY> 宣言を含む悪意ある XML は Expat で拒否される
            rc_xxe, _ = access.fetch_access(
                self.topic,
                doi="10.1007/xxe-attack",
                name="springer-xxe",
                no_browser=True,
                tdm_base_urls=self.tdm_bases,
                sleep_fn=lambda _s: None,
            )
            self.assertEqual(rc_xxe, 1)
            self.assertFalse((self.topic / "sources" / "springer-xxe.md").exists())

        # 全生成ファイル・ログに生の api_key が一切漏れていないことを確認
        for file_path in self.topic.rglob("*"):
            if file_path.is_file():
                raw = file_path.read_bytes().decode("utf-8", errors="ignore")
                self.assertNotIn(secret_key, raw, f"{file_path} に秘密キーが露出している")

    def test_wiley_strips_token_on_302_to_onlinelibrary_refuses_evil_host_and_enforces_10s_rate(self) -> None:
        wiley_secret = "WILEY_SECRET_CLIENT_TOKEN_9001"
        sleeps: list[float] = []
        fake_clock = [100.0]

        def record_sleep(sec: float) -> None:
            sleeps.append(sec)
            fake_clock[0] += sec

        with mock.patch.dict(os.environ, {"IMOZURU_WILEY_TDM_TOKEN": wiley_secret}):
            # 1本目 + 2本目を --from-queue で連続取得（10秒レート制限と 302 トークン剥離の検証）
            queue_payload = {
                "schema_version": 1,
                "generated_at": FIXED_NOW,
                "inbox_dir": "inbox",
                "ingest_command": "ingest.py",
                "items": [
                    {
                        "work_key": "doi:10.1002/hipo.23599",
                        "expected_name": "wiley-hipo-2024",
                        "doi": "10.1002/hipo.23599",
                        "canonical_url": "https://doi.org/10.1002/hipo.23599",
                        "published": "2024-05",
                        "status": "pending",
                    },
                    {
                        "work_key": "doi:10.1111/ejn.16200",
                        "expected_name": "wiley-ejn-2024",
                        "doi": "10.1111/ejn.16200",
                        "canonical_url": "https://doi.org/10.1111/ejn.16200",
                        "published": "2024-06",
                        "status": "pending",
                    },
                ],
            }
            _core.atomic_write_json(self.topic / "paywall-queue.json", queue_payload)

            rc, rep = access.fetch_access(
                self.topic,
                from_queue=True,
                no_browser=True,
                now=FIXED_NOW,
                tdm_base_urls=self.tdm_bases,
                sleep_fn=record_sleep,
                monotonic_fn=lambda: fake_clock[0],
            )
            self.assertEqual(rc, 0, rep)
            self.assertEqual(rep["saved"], 2)
            self.assertTrue((self.topic / "sources" / "wiley-hipo-2024.pdf").is_file())
            self.assertTrue((self.topic / "sources" / "wiley-hipo-2024.txt").is_file())
            self.assertTrue((self.topic / "sources" / "wiley-ejn-2024.pdf").is_file())

            # API ホスト側にはトークンが送られ、302 転送後の CDN ホスト側では自動剥離されていること
            wiley_api_calls = [r for r in self.api_requests if r[1].startswith("/onlinelibrary/tdm/v1/articles/")]
            self.assertEqual(len(wiley_api_calls), 2)
            self.assertEqual(wiley_api_calls[0][2].get("wiley-tdm-client-token"), wiley_secret)
            self.assertEqual(len(self.cdn_requests), 2)
            for _cmd, _path, cdn_hdrs in self.cdn_requests:
                self.assertNotIn("wiley-tdm-client-token", cdn_hdrs)
                self.assertFalse(any(wiley_secret in v for v in cdn_hdrs.values()))

            # 2本目の Wiley API 呼び出し前に 10.0 秒のレート待機が挟まっていること
            self.assertEqual(len(sleeps), 1)
            self.assertAlmostEqual(sleeps[0], 10.0, places=2)

            # 再実行時の冪等性（既に saved_verified のため追加通信ゼロで 0 終了）
            api_count_before = len(self.api_requests)
            rc_idem, rep_idem = access.fetch_access(
                self.topic,
                from_queue=True,
                no_browser=True,
                now=FIXED_NOW,
                tdm_base_urls=self.tdm_bases,
                sleep_fn=record_sleep,
                monotonic_fn=lambda: fake_clock[0],
            )
            self.assertEqual(rc_idem, 0, rep_idem)
            self.assertEqual(len(self.api_requests), api_count_before)

            # H3: 署名・セッション系クエリ付き CDN リダイレクトの resolved_url にクエリが一切残らないこと
            log_text = (self.topic / "fetch-log.jsonl").read_text(encoding="utf-8")
            for leak_tok in ("AMZ_TOK_SECRET", "AMZ_SIG_SECRET", "X-Amz-", "TID99", "SID88"):
                self.assertNotIn(leak_tok, log_text)
            # 一時 CDN ホストは sanitize_resolved_url_for_log で None になること
            self.assertIsNone(
                access.sanitize_resolved_url_for_log("https://d123.cloudfront.net/paper.pdf?X-Amz-Signature=abc")
            )
            self.assertIsNone(
                access.sanitize_resolved_url_for_log("https://s3.amazonaws.com/bucket/paper.pdf?tid=123")
            )

            # 許可リスト外のホストへの 302 リダイレクトは遮断され、外部へは一切接続しない
            rc_evil, _ = access.fetch_access(
                self.topic,
                doi="10.1002/evil.redirect",
                name="wiley-evil",
                no_browser=True,
                tdm_base_urls=self.tdm_bases,
                sleep_fn=record_sleep,
                monotonic_fn=lambda: fake_clock[0],
            )
            self.assertEqual(rc_evil, 1)
            self.assertEqual(self.evil_requests, [])

    def test_elsevier_rejects_unentitled_first_page_preview_and_x_els_status_pdfs(self) -> None:
        with mock.patch.dict(os.environ, {"IMOZURU_ELSEVIER_API_KEY": "els-key-preview-chk"}):
            for doi_val, fname in (
                ("10.1016/j.preview.pdf", "els-first-page-preview"),
                ("10.1016/j.elsstatus.pdf", "els-status-not-entitled"),
            ):
                with self.subTest(doi=doi_val):
                    rc, rep = access.fetch_access(
                        self.topic,
                        doi=doi_val,
                        name=fname,
                        no_browser=True,
                        tdm_base_urls=self.tdm_bases,
                        sleep_fn=lambda _s: None,
                    )
                    self.assertEqual(rc, 1, rep)
                    self.assertFalse((self.topic / "sources" / f"{fname}.pdf").exists())
                    self.assertFalse((self.topic / "sources" / f"{fname}.txt").exists())


    def test_elsevier_rejects_long_single_page_pdf_even_with_introduction(self) -> None:
        long_first_page = "\n".join([
            "Abstract: Cortical dynamics during sensory decision-making.",
            "1. Introduction",
            *([
                "Sensory integration across prefrontal and parietal cortices shapes perceptual choices in rodents."
            ] * 60),
        ])
        single_page_pdf = make_text_pdf([long_first_page])
        reason = access._check_elsevier_pdf_preview(single_page_pdf, {})
        self.assertEqual(reason, "not_entitled:elsevier_single_page_preview")


if __name__ == "__main__":
    unittest.main()
