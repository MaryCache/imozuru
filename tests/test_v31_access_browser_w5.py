"""v3.1.0 W5: access.py 層2A 機関ログイン済み専用永続ブラウザセッション連携を検査する。

Playwright 未導入環境でも 100% オフラインで決定論的に走るよう、Playwright 起動境界のフェイクと
BrowserSessionDriver テストダブルの両面から境界・ルート遮断・メタデータ回収・3分類停止を検証する。
"""

from __future__ import annotations

import http.client
import http.server
import json
import os
import threading
import stat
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
import corpus  # noqa: E402
import fetch  # noqa: E402
from test_v31_access_tdm_w4 import SAMPLE_PAGE_1, SAMPLE_PAGE_2, VALID_PDF_BYTES, make_text_pdf, run_cli  # noqa: E402

FIXED_NOW = "2026-12-14T01:00:00+00:00"
PUBLIC_IP = "93.184.215.14"


def public_resolver(host: str) -> list[str]:
    if host in ("localhost", "internal.corp.local"):
        return ["127.0.0.1"]
    if host == "metadata.internal":
        return ["169.254.169.254"]
    if host == "nat64.internal":
        return ["64:ff9b::7f00:1"]
    return [PUBLIC_IP]


class FakeBrowserDriver(access.BrowserSessionDriver):
    """着地ページ応答と PDF 応答を URL ごとに制御し、実呼び出し履歴を記録するテストダブル。"""

    def __init__(
        self,
        pages: dict[str, access.BrowserPageResult],
        pdfs: dict[str, access.BrowserPdfResult] | None = None,
    ) -> None:
        self.pages = pages
        self.pdfs = pdfs or {}
        self.started_profiles: list[tuple[Path, bool]] = []
        self.opened_urls: list[str] = []
        self.fetched_pdfs: list[tuple[str, str]] = []
        self.login_calls: list[tuple[str, Path]] = []
        self.closed = False

    def start(self, profile_dir: Path, *, headless: bool = True) -> None:
        self.started_profiles.append((profile_dir, headless))

    def close(self) -> None:
        self.closed = True

    def interactive_login(self, url: str, profile_dir: Path) -> None:
        self.login_calls.append((url, profile_dir))

    def open_article(self, url: str) -> access.BrowserPageResult:
        self.opened_urls.append(url)
        if url not in self.pages:
            return access.BrowserPageResult(final_url=url, status_code=404, html="<html><body>Not Found</body></html>")
        return self.pages[url]

    def fetch_pdf(self, pdf_url: str, *, referer: str = "") -> access.BrowserPdfResult:
        self.fetched_pdfs.append((pdf_url, referer))
        if pdf_url not in self.pdfs:
            return access.BrowserPdfResult(
                final_url=pdf_url,
                status_code=404,
                data=b"<html><body>404 Not Found</body></html>",
                content_type="text/html",
            )
        return self.pdfs[pdf_url]


class ProfileAndSandboxBoundaryW5Tests(unittest.TestCase):
    """プロファイル権限 0700・パス境界・Playwright 未導入・chromium_sandbox=True 強制を検査する。"""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.research_dir = self.base / "research"
        self.topic = self.research_dir / "neuro-w5"
        (self.topic / "sources").mkdir(parents=True)
        self.safe_state = self.base / "state"
        self.safe_state.mkdir(mode=0o700)
        access.init_access_config(self.topic, allow_browser_session=True, now=FIXED_NOW)

    def test_profile_name_validation_and_multi_profile_isolation(self) -> None:
        for valid in ("default", "univ_sso-01", "A" * 32):
            self.assertEqual(access.validate_profile_name(valid), valid)
        for invalid in ("", "a" * 33, "../escape", "a/b", "a\\b", "bad space", "日本語", "a\x00b"):
            with self.subTest(invalid=invalid), self.assertRaises(access.ProfileSecurityError):
                access.validate_profile_name(invalid)

        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.safe_state)}, clear=False):
            if sys.platform != "darwin" and os.name != "nt":
                p_def = access.resolve_profile_dir("default", topic_dir=self.topic)
                p_sub = access.resolve_profile_dir("hospital-sso", topic_dir=self.topic)
                self.assertNotEqual(p_def, p_sub)
                self.assertTrue(str(p_def).endswith("/imozuru/browser-profiles/default"))
                self.assertTrue(str(p_sub).endswith("/imozuru/browser-profiles/hospital-sso"))

    def test_profile_rejects_research_dir_topic_dir_repo_root_and_symlinks(self) -> None:
        forbidden_Targets = [
            self.topic / "browser-prof",
            self.research_dir / "shared-prof",
            ROOT / "tmp-prof-inside-repo",
        ]
        for bad_dir in forbidden_Targets:
            with self.subTest(bad_dir=str(bad_dir)):
                with self.assertRaises(access.ProfileSecurityError):
                    access.resolve_profile_dir("default", bad_dir, topic_dir=self.topic)

                rc, rep = access.fetch_access(
                    self.topic,
                    doi="10.1007/s00429-024-02777-1",
                    name="springer-paper",
                    profile_dir=bad_dir,
                )
                self.assertEqual(rc, 3)
                self.assertEqual(rep["status"], "profile_rejected")

        # 外向き symlink プロファイルの拒否
        real_dir = self.base / "real-outside-prof"
        real_dir.mkdir(mode=0o700)
        sym_dir = self.base / "sym-prof"
        try:
            sym_dir.symlink_to(real_dir, target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlink 未対応: {exc}")

        with self.assertRaises(access.ProfileSecurityError):
            access.resolve_profile_dir("default", sym_dir, topic_dir=self.topic)
        with self.assertRaises(access.ProfileSecurityError):
            access.access_logout(profile_dir=sym_dir, topic_dir=self.topic)
        self.assertTrue(real_dir.is_dir())

    @unittest.skipIf(os.name == "nt", "POSIX 0700 パーミッション検査")
    def test_posix_0700_enforced_0755_rejected_and_logout_removes_cleanly(self) -> None:
        insecure_prof = self.base / "insecure-0755"
        insecure_prof.mkdir(mode=0o755)
        os.chmod(insecure_prof, 0o755)

        driver = FakeBrowserDriver({})
        rc, rep = access.fetch_access(
            self.topic,
            doi="10.1007/s00429-024-02777-1",
            name="springer-paper",
            profile_dir=insecure_prof,
            browser_driver=driver,
            resolver=public_resolver,
        )
        self.assertEqual(rc, 3)
        self.assertEqual(rep["code"], "profile_insecure_permissions")
        self.assertEqual(driver.started_profiles, [])

        # login での新規作成時は 0700 が設定され、logout で物理消去される
        good_prof = self.base / "good-0700"
        with mock.patch.dict(os.environ, {"DISPLAY": ":99"}):
            login_res = access.access_login(
                url="https://link.springer.com",
                profile_dir=good_prof,
                browser_driver=driver,
                resolver=public_resolver,
            )
        self.assertEqual(login_res["status"], "logged_in")
        self.assertEqual(stat.S_IMODE(os.lstat(good_prof).st_mode), 0o700)
        (good_prof / "Cookies").write_text("dummy-cookie", encoding="utf-8")

        out1 = access.access_logout(profile_dir=good_prof, topic_dir=self.topic)
        self.assertIs(out1["removed"], True)
        self.assertFalse(good_prof.exists())

        # 2回目の logout も冪等に成功する
        out2 = access.access_logout(profile_dir=good_prof, topic_dir=self.topic)
        self.assertIs(out2["removed"], False)

    def test_windows_icacls_helper_uses_utf8_no_shell_and_fails_closed(self) -> None:
        target = self.base / "win-acl-test"
        target.mkdir(mode=0o700)
        with mock.patch.dict(os.environ, {"USERNAME": "AliceUser"}), \
                mock.patch("subprocess.run") as run_mock:
            access._apply_windows_profile_acl(target)
            run_mock.assert_called_once()
            args, kwargs = run_mock.call_args
            self.assertEqual(args[0][0], "icacls")
            self.assertIn("AliceUser:(OI)(CI)F", args[0])
            self.assertIs(kwargs["shell"], False)
            self.assertIs(kwargs["text"], True)
            self.assertEqual(kwargs["encoding"], "utf-8")

        with mock.patch.dict(os.environ, {"USERNAME": "AliceUser"}), \
                mock.patch("subprocess.run", side_effect=subprocess.CalledProcessError(1, ["icacls"])):
            with self.assertRaises(access.ProfileSecurityError):
                access._apply_windows_profile_acl(target)

    def test_missing_playwright_and_headless_linux_gui_guard_exit_3_with_guidance(self) -> None:
        good_prof = self.base / "pw-missing-prof"
        good_prof.mkdir(mode=0o700)
        with mock.patch.dict(sys.modules, {"playwright": None, "playwright.sync_api": None}):
            rc, rep = access.fetch_access(
                self.topic,
                doi="10.1007/s00429-024-02777-1",
                name="springer-paper",
                profile_dir=good_prof,
                resolver=public_resolver,
            )
            self.assertEqual(rc, 3)
            self.assertEqual(rep["status"], "playwright_not_installed")
            self.assertIn("ingest.py", str(rep["guidance"]))

        # Linux で DISPLAY も WAYLAND_DISPLAY も無い場合の login 即停止
        if sys.platform.startswith("linux"):
            proc = run_cli(
                "login", "--url", "https://link.springer.com", "--profile-dir", str(self.base / "cli-prof"), "--json",
                env_extra={"DISPLAY": "", "WAYLAND_DISPLAY": ""},
            )
            self.assertEqual(proc.returncode, 3)
            self.assertEqual(json.loads(proc.stdout)["status"], "gui_not_available")

    def test_browser_launch_forces_chromium_sandbox_never_passes_cdp_or_no_sandbox(self) -> None:
        kwargs = access.build_playwright_launch_kwargs(headless=True, channel="chrome")
        self.assertIs(kwargs["chromium_sandbox"], True)
        self.assertEqual(kwargs["service_workers"], "block")
        for forbidden in ("--no-sandbox", "--disable-setuid-sandbox", "--remote-debugging-port=9222"):
            with self.subTest(forbidden=forbidden), self.assertRaises(access.BrowserUnavailableError):
                access.build_playwright_launch_kwargs(headless=True, extra_args=(forbidden,))

        # launch_persistent_context がサンドボックス失敗を投げたとき、--no-sandbox で再試行せず即終了コード 3 になること
        launch_calls: list[dict[str, object]] = []

        class FakeChromium:
            def launch_persistent_context(self, _dir: str, **kw: object) -> object:
                launch_calls.append(kw)
                raise RuntimeError("Chromium sandbox is not supported in this container")

        class FakePwCM:
            def __enter__(self):
                obj = type("Pw", (), {"chromium": FakeChromium()})()
                return obj

            def __exit__(self, *_a: object) -> None:
                pass

        good_prof = self.base / "sandbox-fail-prof"
        good_prof.mkdir(mode=0o700)
        drv = access.PlaywrightBrowserDriver(
            sync_playwright_factory=FakePwCM,
            resolver=public_resolver,
            channel="chrome",
        )
        with self.assertRaises(access.BrowserUnavailableError) as ctx:
            drv.start(good_prof, headless=True)
        self.assertEqual(ctx.exception.code, "sandbox_launch_failed")
        self.assertEqual(len(launch_calls), 1)
        self.assertIs(launch_calls[0]["chromium_sandbox"], True)
        self.assertEqual(launch_calls[0]["service_workers"], "block")

    def test_h1_logout_rejects_unmarked_dirs_and_unifies_default_profile_path(self) -> None:
        # 1) 識別印 .imozuru-browser-profile の無い任意 0700 フォルダは削除を拒否する
        unmarked_dir = self.base / "arbitrary-user-dir"
        unmarked_dir.mkdir(mode=0o700)
        keep_file = unmarked_dir / "important.txt"
        keep_file.write_text("do not delete", encoding="utf-8")
        with self.assertRaises(access.ProfileSecurityError) as ctx:
            access.access_logout(profile_dir=unmarked_dir, topic_dir=self.topic)
        self.assertEqual(ctx.exception.code, "profile_missing_marker")
        self.assertTrue(keep_file.is_file())

        # 偽の識別印（別ツール名）や symlink 識別印も拒否して残す
        (unmarked_dir / access.PROFILE_MARKER_FILE).write_text('{"tool": "other"}', encoding="utf-8")
        with self.assertRaises(access.ProfileSecurityError):
            access.access_logout(profile_dir=unmarked_dir, topic_dir=self.topic)
        self.assertTrue(keep_file.is_file())

        # 2) IMOZURU_BROWSER_PROFILE_DIR 指定時も default は <base>/default となり他プロファイルを消さない
        env_base = self.base / "env-profiles"
        env_base.mkdir(mode=0o700)
        other_prof = env_base / "work-univ"
        other_prof.mkdir(mode=0o700)
        (other_prof / "keep.txt").write_text("keep work profile", encoding="utf-8")
        drv = FakeBrowserDriver({})
        with mock.patch.dict(os.environ, {"IMOZURU_BROWSER_PROFILE_DIR": str(env_base), "DISPLAY": ":99"}):
            def_dir = access.resolve_profile_dir("default", topic_dir=self.topic)
            self.assertEqual(def_dir, (env_base / "default").resolve())
            access.access_login(
                url="https://link.springer.com",
                profile="default",
                browser_driver=drv,
                resolver=public_resolver,
            )
            self.assertTrue((def_dir / access.PROFILE_MARKER_FILE).is_file())
            out = access.access_logout(profile="default", topic_dir=self.topic)
            self.assertIs(out["removed"], True)
        self.assertFalse((env_base / "default").exists())
        self.assertTrue((other_prof / "keep.txt").is_file())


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


class RouteGuardAndBrowserFetchW5Tests(unittest.TestCase):
    """ブラウザ内ルート遮断・メタデータ抽出・DOI 不一致・3分類停止・サーキットブレーカーを検査する。"""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.research_dir = self.base / "research"
        self.topic = self.research_dir / "topic-browser"
        (self.topic / "sources").mkdir(parents=True)
        self.profile_dir = self.base / "dedicated-prof"
        self.profile_dir.mkdir(mode=0o700)
        access.init_access_config(self.topic, allow_browser_session=True, max_browser_fetches=10, now=FIXED_NOW)
        if access.fetch.pdf_text_command(Path("dummy.pdf"), Path("dummy.txt")) is None:
            patcher = mock.patch.object(
                access.fetch, "pdf_to_text", side_effect=_extract_test_pdf_fallback
            )
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_browser_route_aborts_private_ips_non_http_schemes_and_pirate_hosts(self) -> None:
        blocked_cases = [
            ("http://127.0.0.1:9222/json", "document", True),
            ("http://[::1]:8080/admin", "xhr", False),
            ("http://169.254.169.254/latest/meta-data/", "fetch", False),
            ("http://192.168.1.10/router", "document", True),
            ("https://internal.corp.local/secret", "iframe", True),
            ("https://nat64.internal/loop", "fetch", False),
            ("file:///etc/passwd", "document", True),
            ("javascript:alert(1)", "document", True),
            ("chrome://settings", "document", True),
            ("data:text/html,<script>alert(1)</script>", "document", True),
            ("https://sci-hub.se/10.1016/j.neuron.2024.01.005", "document", True),
            ("https://sub.libgen.rs/book.pdf", "fetch", False),
            ("https://annas-archive.org/md5/abc", "document", True),
        ]
        for url, rtype, is_nav in blocked_cases:
            with self.subTest(url=url):
                aborted = []
                continued = []
                route = type("R", (), {
                    "abort": lambda self=None: aborted.append(True),
                    "continue_": lambda self=None: continued.append(True),
                })()
                req = type("Req", (), {
                    "url": url,
                    "resource_type": rtype,
                    "is_navigation_request": lambda self=None, n=is_nav: n,
                })()
                pw_drv = access.PlaywrightBrowserDriver(resolver=public_resolver)
                pw_drv._route_interceptor(route, req)
                self.assertEqual(len(aborted), 1, f"遮断されるべき URL が通った: {url}")
                self.assertEqual(continued, [])

        # 正当な公開 HTTPS 記事ページと非ナビゲーションのインライン画像は通過する
        for ok_url, rtype, is_nav in (
            ("https://link.springer.com/article/10.1007/s00429-024-02777-1", "document", True),
            ("data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAAB", "image", False),
        ):
            allowed, _ = access.check_browser_request_route(
                ok_url, resource_type=rtype, is_navigation=is_nav, resolver=public_resolver
            )
            self.assertTrue(allowed, ok_url)

    def test_metadata_extraction_doi_verification_and_verified_pdf_save(self) -> None:
        doi = "10.1007/s00429-024-02777-1"
        doi_url = f"https://doi.org/{doi}"
        landing_url = f"https://link.springer.com/article/{doi}"
        pdf_url = f"https://link.springer.com/content/pdf/{doi}.pdf"
        html_doc = f"""<!doctype html><html><head>
            <meta name="citation_title" content="Thalamocortical Spindle Coupling in Sleep">
            <meta name="citation_author" content="Yamada, Haruka">
            <meta name="citation_author" content=" Sato, Ken ">
            <meta name="citation_journal_title" content="Brain Structure and Function">
            <meta name="citation_volume" content="229">
            <meta name="citation_issue" content="4">
            <meta name="citation_firstpage" content="811">
            <meta name="citation_lastpage" content="829">
            <meta name="citation_publication_date" content="2024/03/18">
            <meta name="citation_doi" content="{doi}">
            <meta name="citation_pdf_url" content="{pdf_url}">
            <meta name="citation_abstract" content="Detailed abstract recovered from publisher landing page.">
        </head><body><main><article><h1>Thalamocortical Spindle Coupling in Sleep</h1></article></main></body></html>"""

        drv = FakeBrowserDriver(
            pages={doi_url: access.BrowserPageResult(final_url=landing_url, status_code=200, html=html_doc)},
            pdfs={pdf_url: access.BrowserPdfResult(final_url=pdf_url, status_code=200, data=VALID_PDF_BYTES)},
        )
        rc, rep = access.fetch_access(
            self.topic,
            doi=doi,
            name="yamada-2024-spindle",
            profile_dir=self.profile_dir,
            now=FIXED_NOW,
            browser_driver=drv,
            resolver=public_resolver,
            sleep_fn=lambda _s: None,
        )
        self.assertEqual(rc, 0, rep)
        self.assertTrue(drv.closed)
        self.assertTrue((self.topic / "sources" / "yamada-2024-spindle.pdf").is_file())
        self.assertTrue((self.topic / "sources" / "yamada-2024-spindle.txt").is_file())

        cands = [json.loads(ln) for ln in (self.topic / "candidates.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0]["venue"], "Brain Structure and Function")
        self.assertEqual((cands[0]["volume"], cands[0]["issue"], cands[0]["pages"]), ("229", "4", "811-829"))
        self.assertEqual(cands[0]["published"], "2024-03-18")
        self.assertIn("Detailed abstract recovered", cands[0]["abstract"])

        logs = [json.loads(ln) for ln in (self.topic / "fetch-log.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(logs[-1]["via"], "auth-browser")
        self.assertEqual(logs[-1]["origin"], doi_url)
        self.assertEqual(logs[-1]["published"], "2024-03-18")
        self.assertEqual(corpus.rebuild_corpus(self.topic)["saved_verified"], 1)

    def test_doi_mismatch_rejects_wrong_landing_page_without_polluting_sources_or_candidates(self) -> None:
        req_doi = "10.1016/j.neuron.2024.01.005"
        wrong_html = """<!doctype html><html><head>
            <meta name="citation_doi" content="10.1016/j.neuron.2019.99.999">
            <meta name="citation_title" content="Completely Different Paper">
            <meta name="citation_pdf_url" content="https://www.sciencedirect.com/wrong.pdf">
        </head><body>Different article</body></html>"""
        drv = FakeBrowserDriver(
            pages={
                f"https://doi.org/{req_doi}": access.BrowserPageResult(
                    final_url="https://www.sciencedirect.com/science/article/pii/S0000",
                    status_code=200,
                    html=wrong_html,
                )
            },
            pdfs={
                "https://www.sciencedirect.com/wrong.pdf": access.BrowserPdfResult(
                    final_url="https://www.sciencedirect.com/wrong.pdf",
                    status_code=200,
                    data=VALID_PDF_BYTES,
                )
            },
        )
        rc, rep = access.fetch_access(
            self.topic,
            doi=req_doi,
            name="neuron-target",
            profile_dir=self.profile_dir,
            now=FIXED_NOW,
            browser_driver=drv,
            resolver=public_resolver,
        )
        self.assertEqual(rc, 1)
        self.assertEqual(rep["results"][0]["classification"], "doi_mismatch")
        self.assertEqual(drv.fetched_pdfs, [])
        self.assertEqual(list((self.topic / "sources").iterdir()), [])
        self.assertFalse((self.topic / "candidates.jsonl").exists())

    def test_challenge_and_session_expired_trip_domain_circuit_breaker_and_exit_3(self) -> None:
        # 同一出版社（10.1007/*）の2件をキューに入れ、1件目で CAPTCHA 検出 → 2件目はドライバを一切叩かずスキップ
        for mode, landing_u, page_html, expected_cls in (
            (
                "challenge",
                "https://link.springer.com/article/10.1007/s00429-024-0001",
                "<html><head><title>Just a moment...</title></head>"
                "<body><iframe src='https://challenges.cloudflare.com/turnstile'></iframe>"
                "Verify you are human</body></html>",
                "challenge_detected",
            ),
            (
                "sso_expired",
                "https://idp.example-univ.ac.jp/idp/profile/SAML2/Redirect/SSO",
                "<html><head><title>Shibboleth Institutional Login</title></head>"
                "<body><form><input type='password' name='j_password'>GakuNin Sign in</form></body></html>",
                "session_expired",
            ),
        ):
            with self.subTest(mode=mode):
                sub_topic = self.research_dir / f"cb-{mode}"
                (sub_topic / "sources").mkdir(parents=True)
                access.init_access_config(sub_topic, allow_browser_session=True, now=FIXED_NOW)
                _core.atomic_write_json(
                    sub_topic / "paywall-queue.json",
                    {
                        "schema_version": 1,
                        "generated_at": FIXED_NOW,
                        "inbox_dir": "inbox",
                        "ingest_command": "ingest.py",
                        "items": [
                            {
                                "work_key": "doi:10.1007/s00429-024-0001",
                                "expected_name": "spr-first",
                                "doi": "10.1007/s00429-024-0001",
                                "canonical_url": "https://doi.org/10.1007/s00429-024-0001",
                                "status": "pending",
                            },
                            {
                                "work_key": "doi:10.1007/s00429-024-0002",
                                "expected_name": "spr-second",
                                "doi": "10.1007/s00429-024-0002",
                                "canonical_url": "https://doi.org/10.1007/s00429-024-0002",
                                "status": "pending",
                            },
                        ],
                    },
                )
                drv = FakeBrowserDriver(
                    pages={
                        "https://doi.org/10.1007/s00429-024-0001": access.BrowserPageResult(
                            final_url=landing_u, status_code=200, html=page_html
                        ),
                        "https://doi.org/10.1007/s00429-024-0002": access.BrowserPageResult(
                            final_url="https://link.springer.com/article/10.1007/s00429-024-0002",
                            status_code=200,
                            html="<html>should never be requested</html>",
                        ),
                    }
                )
                rc, rep = access.fetch_access(
                    sub_topic,
                    from_queue=True,
                    profile_dir=self.profile_dir,
                    now=FIXED_NOW,
                    browser_driver=drv,
                    resolver=public_resolver,
                    sleep_fn=lambda _s: None,
                )
                self.assertEqual(rc, 3)
                self.assertEqual(rep["status"], "relogin_or_manual_required")
                self.assertEqual(len(drv.opened_urls), 1, "サーキットブレーカー開放後に同出版社の2件目を叩いてはならない")
                self.assertEqual(rep["results"][0]["classification"], expected_cls)
                self.assertEqual(rep["results"][1]["status"], "stopped_after_circuit_break")

    def test_not_entitled_recovers_journal_metadata_marks_queue_and_skips_futile_retry(self) -> None:
        doi = "10.1038/s41593-024-01555-x"
        doi_url = f"https://doi.org/{doi}"
        landing_url = "https://www.nature.com/articles/s41593-024-01555-x"
        purchase_html = f"""<!doctype html><html><head>
            <script type="application/ld+json">{{
                "@context": "https://schema.org",
                "@type": "ScholarlyArticle",
                "headline": "Prefrontal Engram Gating in Memory Retrieval",
                "doi": "{doi}",
                "datePublished": "2024-07-22",
                "volumeNumber": "27",
                "issueNumber": "8",
                "pageStart": "1401",
                "pageEnd": "1415",
                "isPartOf": {{"@type": "Periodical", "name": "Nature Neuroscience"}},
                "author": [{{"@type": "Person", "familyName": "Kobayashi", "givenName": "Mina"}}],
                "abstract": "Public abstract available even without institutional subscription."
            }}</script>
        </head><body><h1>Prefrontal Engram Gating</h1><button>Purchase PDF</button><p>Buy this article</p></body></html>"""

        _core.atomic_write_json(
            self.topic / "paywall-queue.json",
            {
                "schema_version": 1,
                "generated_at": FIXED_NOW,
                "inbox_dir": "inbox",
                "ingest_command": "ingest.py",
                "items": [{
                    "work_key": f"doi:{doi}",
                    "expected_name": "kobayashi-2024-natneuro",
                    "doi": doi,
                    "canonical_url": doi_url,
                    "status": "pending",
                }],
            },
        )
        drv = FakeBrowserDriver(
            pages={doi_url: access.BrowserPageResult(final_url=landing_url, status_code=200, html=purchase_html)},
            pdfs={
                "https://www.nature.com/articles/s41593-024-01555-x.pdf": access.BrowserPdfResult(
                    final_url="https://www.nature.com/articles/s41593-024-01555-x.pdf",
                    status_code=403,
                    data=b"<html><body>Purchase PDF - Subscribe to this journal</body></html>",
                    content_type="text/html",
                )
            },
        )
        rc, rep = access.fetch_access(
            self.topic,
            from_queue=True,
            profile_dir=self.profile_dir,
            now=FIXED_NOW,
            browser_driver=drv,
            resolver=public_resolver,
            sleep_fn=lambda _s: None,
        )
        self.assertEqual(rc, 1)
        self.assertEqual(rep["not_entitled"], 1)
        # 全文 PDF は未取得でも、JSON-LD の正式誌名・巻号・抄録は candidates.jsonl に回収されていること
        cand = json.loads((self.topic / "candidates.jsonl").read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(cand["venue"], "Nature Neuroscience")
        self.assertEqual((cand["volume"], cand["issue"], cand["pages"]), ("27", "8", "1401-1415"))
        self.assertIn("Public abstract available", cand["abstract"])

        q_after = json.loads((self.topic / "paywall-queue.json").read_text(encoding="utf-8"))
        self.assertEqual(q_after["items"][0]["status"], "not_entitled")

        # 2回目の --from-queue 実行では not_entitled 項目を再試行しない（0 通信）
        drv2 = FakeBrowserDriver(pages={})
        rc2, rep2 = access.fetch_access(
            self.topic,
            from_queue=True,
            profile_dir=self.profile_dir,
            now=FIXED_NOW,
            browser_driver=drv2,
            resolver=public_resolver,
        )
        self.assertEqual(rc2, 0)
        self.assertEqual(drv2.opened_urls, [])
        self.assertEqual(rep2["saved"], 0)

    def test_serial_domain_jitter_wait_and_per_run_browser_cap(self) -> None:
        access.init_access_config(
            self.topic, allow_browser_session=True, max_browser_fetches=2, overwrite=True, now=FIXED_NOW
        )
        items = []
        pages = {}
        pdfs = {}
        for idx in (1, 2, 3):
            d = f"10.1002/hipo.20240{idx}"
            du = f"https://doi.org/{d}"
            lu = f"https://onlinelibrary.wiley.com/doi/{d}"
            pu = f"https://onlinelibrary.wiley.com/doi/pdfdirect/{d}?download=true"
            items.append({
                "work_key": f"doi:{d}",
                "expected_name": f"wiley-cap-{idx}",
                "doi": d,
                "canonical_url": du,
                "status": "pending",
            })
            pages[du] = access.BrowserPageResult(
                final_url=lu,
                status_code=200,
                html=f"<html><head><meta name='citation_doi' content='{d}'>"
                     f"<meta name='citation_title' content='Paper {idx}'></head><body>ok</body></html>",
            )
            pdfs[pu] = access.BrowserPdfResult(final_url=pu, status_code=200, data=VALID_PDF_BYTES)

        _core.atomic_write_json(
            self.topic / "paywall-queue.json",
            {"schema_version": 1, "generated_at": FIXED_NOW, "inbox_dir": "inbox", "ingest_command": "x", "items": items},
        )
        sleeps: list[float] = []
        clock = [50.0]

        def fake_sleep(sec: float) -> None:
            sleeps.append(sec)
            clock[0] += sec

        drv = FakeBrowserDriver(pages=pages, pdfs=pdfs)
        rc, rep = access.fetch_access(
            self.topic,
            from_queue=True,
            profile_dir=self.profile_dir,
            now=FIXED_NOW,
            browser_driver=drv,
            resolver=public_resolver,
            sleep_fn=fake_sleep,
            monotonic_fn=lambda: clock[0],
            jitter_fn=lambda: 11.25,
        )
        self.assertEqual(rc, 0, rep)
        self.assertEqual(rep["saved"], 2)
        self.assertEqual(len(drv.opened_urls), 2, "max_browser_fetches=2 を超えて3件目を叩いてはならない")
        self.assertEqual(rep["results"][2]["status"], "browser_cap_reached")
        self.assertEqual(len(sleeps), 1)
        self.assertTrue(8.0 <= sleeps[0] <= 15.0)
        self.assertAlmostEqual(sleeps[0], 11.25, places=2)

    def test_b1_redirect_interception_websocket_block_and_fetch_pdf_max_redirects(self) -> None:
        # 1) _launch_context で service_workers="block" と route_web_socket 遮断が設定されること
        ws_routes: list[tuple[str, object]] = []
        closed_ws: list[bool] = []

        class FakeCtx:
            def route(self, _pat: str, _fn: object) -> None:
                pass

            def route_web_socket(self, pat: str, fn: object) -> None:
                ws_routes.append((pat, fn))

            def close(self) -> None:
                pass

        class FakeChromiumOk:
            def launch_persistent_context(self, _dir: str, **kw: object) -> FakeCtx:
                self.last_kw = kw
                return FakeCtx()

        fake_chrom = FakeChromiumOk()
        class FakePwOk:
            def __enter__(self):
                return type("Pw", (), {"chromium": fake_chrom})()

            def __exit__(self, *_a: object) -> None:
                pass

        drv_ws = access.PlaywrightBrowserDriver(sync_playwright_factory=FakePwOk, resolver=public_resolver)
        drv_ws.start(self.profile_dir, headless=True)
        self.assertEqual(fake_chrom.last_kw["service_workers"], "block")
        self.assertEqual(len(ws_routes), 1)
        ws_connected: list[bool] = []
        ws_routes[0][1](type("Ws", (), {
            "close": lambda self=None: closed_ws.append(True),
            "connect_to_server": lambda self=None: ws_connected.append(True),
        })())
        self.assertEqual(closed_ws, [], "同期 close() は実 Playwright でデッドロックするため呼ばない")
        self.assertEqual(ws_connected, [], "connect_to_server() を呼ばずモック終端する")
        drv_ws.close()

        # 1b) route_web_socket 未対応コンテキストでは黙って素通りせず安全側停止すること
        class FakeCtxNoWs:
            def route(self, _pat: str, _fn: object) -> None:
                pass
            def close(self) -> None:
                pass
        class FakePwNoWs:
            def __enter__(self):
                return type("Pw", (), {"chromium": type("Ch", (), {"launch_persistent_context": lambda *_a, **_kw: FakeCtxNoWs()})()})()
            def __exit__(self, *_a: object) -> None:
                pass
        drv_nows = access.PlaywrightBrowserDriver(sync_playwright_factory=FakePwNoWs, resolver=public_resolver)
        with self.assertRaises(access.BrowserUnavailableError) as cm_nows:
            drv_nows.start(self.profile_dir, headless=True)
        self.assertEqual(cm_nows.exception.code, "websocket_route_unsupported")

        # 2) _route_interceptor が route.fetch(max_redirects=0) の 302 -> 127.0.0.1 を即 abort() すること
        for redir_target, expect_abort in (
            ("http://127.0.0.1:9222/json", True),
            ("https://sci-hub.se/10.1016/j.neuron.2024.01.005", True),
            ("https://link.springer.com/article/next-hop", False),
        ):
            with self.subTest(redir_target=redir_target):
                aborted: list[bool] = []
                fulfilled: list[object] = []
                fetch_kwargs: list[dict[str, object]] = []
                fake_resp = type("Resp", (), {
                    "status": 302,
                    "url": "https://link.springer.com/start",
                    "headers": {"location": redir_target},
                })()
                def do_fetch(**kw: object) -> object:
                    fetch_kwargs.append(kw)
                    return fake_resp
                route = type("Route", (), {
                    "abort": lambda self=None: aborted.append(True),
                    "continue_": lambda self=None: None,
                    "fetch": staticmethod(do_fetch),
                    "fulfill": lambda self=None, **kw: fulfilled.append(kw.get("response")),
                })()
                req = type("Req", (), {
                    "url": "https://link.springer.com/start",
                    "resource_type": "document",
                    "is_navigation_request": lambda self=None: True,
                })()
                pw_drv = access.PlaywrightBrowserDriver(resolver=public_resolver)
                pw_drv._route_interceptor(route, req)
                self.assertEqual(fetch_kwargs, [{"max_redirects": 0}])
                if expect_abort:
                    self.assertEqual(aborted, [True])
                    self.assertEqual(fulfilled, [])
                else:
                    self.assertEqual(aborted, [])
                    self.assertEqual(len(fulfilled), 1)

        # 3) DNS 再束縛（1回目公開 IP → 2回目 127.0.0.1）を永続キャッシュせず 2回目で遮断すること
        dns_calls = [0]
        def rebinding_resolver(_h: str) -> list[str]:
            dns_calls[0] += 1
            return [PUBLIC_IP] if dns_calls[0] == 1 else ["127.0.0.1"]
        drv_rebind = access.PlaywrightBrowserDriver(resolver=rebinding_resolver)
        aborted_rb: list[bool] = []
        fulfilled_rb: list[bool] = []
        for _hop in (1, 2):
            r_ok = type("Resp", (), {"status": 200, "url": "https://rebind.example/doc", "headers": {}})()
            route_rb = type("Route", (), {
                "abort": lambda self=None: aborted_rb.append(True),
                "continue_": lambda self=None: None,
                "fetch": lambda self=None, **_kw: r_ok,
                "fulfill": lambda self=None, **_kw: fulfilled_rb.append(True),
            })()
            req_rb = type("Req", (), {"url": "https://rebind.example/doc", "resource_type": "document", "is_navigation_request": True})()
            drv_rebind._route_interceptor(route_rb, req_rb)
        self.assertEqual(len(fulfilled_rb), 1)
        self.assertEqual(len(aborted_rb), 1)

        # 4) fetch_pdf がローカルサーバーの 302 -> http://127.0.0.1:... を max_redirects=0 追跡で遮断すること
        evil_hits: list[str] = []
        class RedirHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/pdf-start":
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/evil-secret")
                    self.end_headers()
                    return
                evil_hits.append(self.path)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(VALID_PDF_BYTES)
            def log_message(self, *_args: object) -> None:
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RedirHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        port = srv.server_port

        def fake_req_get(target_u: str, *, headers: dict[str, str], timeout: float, max_redirects: int = 20) -> object:
            self.assertEqual(max_redirects, 0)
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request("GET", "/pdf-start", headers=headers)
                r = conn.getresponse()
                body = r.read()
                hdr_dict = {k.lower(): v for k, v in r.getheaders()}
                return type("ApiResp", (), {
                    "status": r.status,
                    "url": target_u,
                    "headers": hdr_dict,
                    "body": lambda self=None, b=body: b,
                })()
            finally:
                conn.close()

        drv_pdf = access.PlaywrightBrowserDriver(resolver=public_resolver)
        drv_pdf._context = type("Ctx", (), {"request": type("ReqCtx", (), {"get": staticmethod(fake_req_get)})()})()
        with self.assertRaises(fetch.UnsafeURL):
            drv_pdf.fetch_pdf("https://link.springer.com/pdf-start", referer="https://link.springer.com/article")
        self.assertEqual(evil_hits, [], "302 リダイレクト先 127.0.0.1 へ到達してはならない")

        # 5) fetch_pdf のオリジン変化時に Referer が剥離され、上限超過 (9ホップ) は UnsafeURL になること
        seen_hdrs: list[dict[str, str]] = []
        def hop_get(target_u: str, *, headers: dict[str, str], timeout: float, max_redirects: int = 20) -> object:
            seen_hdrs.append(dict(headers))
            if "hop=1" in target_u:
                return type("ApiResp", (), {
                    "status": 302,
                    "url": target_u,
                    "headers": {"location": "https://cdn.springer.com/final.pdf"},
                    "body": lambda self=None: b"",
                })()
            return type("ApiResp", (), {
                "status": 200,
                "url": target_u,
                "headers": {"content-type": "application/pdf"},
                "body": lambda self=None: VALID_PDF_BYTES,
            })()
        drv_pdf._context = type("Ctx", (), {"request": type("ReqCtx", (), {"get": staticmethod(hop_get)})()})()
        res_ok_hop = drv_pdf.fetch_pdf("https://link.springer.com/pdf?hop=1", referer="https://link.springer.com/article")
        self.assertEqual(res_ok_hop.final_url, "https://cdn.springer.com/final.pdf")
        self.assertIn("Referer", seen_hdrs[0])
        self.assertNotIn("Referer", seen_hdrs[1])

        def loop_get(target_u: str, *, headers: dict[str, str], timeout: float, max_redirects: int = 20) -> object:
            return type("ApiResp", (), {
                "status": 302,
                "url": target_u,
                "headers": {"location": "https://link.springer.com/loop"},
                "body": lambda self=None: b"",
            })()
        drv_pdf._context = type("Ctx", (), {"request": type("ReqCtx", (), {"get": staticmethod(loop_get)})()})()
        with self.assertRaises(fetch.UnsafeURL):
            drv_pdf.fetch_pdf("https://link.springer.com/loop")

        # 6) open_article が page.goto 後の不正着地 page.url (127.0.0.1) を保存前に拒否すること
        fake_page = type("Page", (), {
            "url": "http://127.0.0.1:8080/internal-admin",
            "goto": lambda self=None, *_a, **_kw: type("Resp", (), {"status": 200, "headers": {}})(),
            "wait_for_load_state": lambda self=None, *_a, **_kw: None,
            "content": lambda self=None: "<html>admin</html>",
            "close": lambda self=None: None,
        })()
        drv_open = access.PlaywrightBrowserDriver(resolver=public_resolver)
        drv_open._context = type("Ctx", (), {"new_page": lambda self=None: fake_page})()
        with self.assertRaises(fetch.UnsafeURL):
            drv_open.open_article("https://link.springer.com/article/10.1007/s00429-024-02777-1")

    def test_h4_unlisted_publisher_breaks_loop_on_barrier_and_waits_on_not_entitled(self) -> None:
        # 1) 機関ブラウザ対象の ACM DOI (10.1145/*) で 1件目が CAPTCHA/SSO 切れなら即 break し 2件目を叩かない
        for mode, landing_u, page_html in (
            (
                "captcha",
                "https://dl.acm.org/doi/10.1145/3590000.2024.0001",
                "<html><body><div class='cf-turnstile'>Verify you are human</div></body></html>",
            ),
            (
                "sso",
                "https://sso.example.org/idp/profile/SAML2/Redirect/SSO",
                "<html><body><form><input type='password'>Shibboleth Login</form></body></html>",
            ),
        ):
            with self.subTest(mode=mode):
                sub_t = self.research_dir / f"acs-break-{mode}"
                (sub_t / "sources").mkdir(parents=True)
                access.init_access_config(sub_t, allow_browser_session=True, now=FIXED_NOW)
                _core.atomic_write_json(
                    sub_t / "paywall-queue.json",
                    {
                        "schema_version": 1,
                        "generated_at": FIXED_NOW,
                        "inbox_dir": "inbox",
                        "ingest_command": "ingest.py",
                        "items": [
                            {
                                "work_key": "doi:10.1145/3590000.2024.0001",
                                "expected_name": "acs-1",
                                "doi": "10.1145/3590000.2024.0001",
                                "canonical_url": "https://doi.org/10.1145/3590000.2024.0001",
                                "status": "pending",
                            },
                            {
                                "work_key": "doi:10.1145/3590000.2024.0002",
                                "expected_name": "acs-2",
                                "doi": "10.1145/3590000.2024.0002",
                                "canonical_url": "https://doi.org/10.1145/3590000.2024.0002",
                                "status": "pending",
                            },
                        ],
                    },
                )
                drv = FakeBrowserDriver(pages={
                    "https://doi.org/10.1145/3590000.2024.0001": access.BrowserPageResult(
                        final_url=landing_u, status_code=200, html=page_html
                    ),
                    "https://doi.org/10.1145/3590000.2024.0002": access.BrowserPageResult(
                        final_url="https://dl.acm.org/doi/10.1145/3590000.2024.0002", status_code=200, html="<html>ok</html>"
                    ),
                })
                rc, rep = access.fetch_access(
                    sub_t,
                    from_queue=True,
                    profile_dir=self.profile_dir,
                    now=FIXED_NOW,
                    browser_driver=drv,
                    resolver=public_resolver,
                    sleep_fn=lambda _s: None,
                )
                self.assertEqual(rc, access.EXIT_RELOGIN_REQUIRED)
                self.assertEqual(len(drv.opened_urls), 1)
                self.assertEqual(rep["results"][1]["status"], "stopped_after_circuit_break")

        # 2) 未購読なら次アイテムへ進むが、1件目で学習したホストに対して 2件目で 8〜15秒待機が発火する
        sub_w = self.research_dir / "acs-wait"
        (sub_w / "sources").mkdir(parents=True)
        access.init_access_config(sub_w, allow_browser_session=True, now=FIXED_NOW)
        _core.atomic_write_json(
            sub_w / "paywall-queue.json",
            {
                "schema_version": 1,
                "generated_at": FIXED_NOW,
                "inbox_dir": "inbox",
                "ingest_command": "ingest.py",
                "items": [
                    {"work_key": "doi:10.1145/3590000.2024.0001", "expected_name": "acs-w1", "doi": "10.1145/3590000.2024.0001", "canonical_url": "https://doi.org/10.1145/3590000.2024.0001", "status": "pending"},
                    {"work_key": "doi:10.1145/3590000.2024.0002", "expected_name": "acs-w2", "doi": "10.1145/3590000.2024.0002", "canonical_url": "https://doi.org/10.1145/3590000.2024.0002", "status": "pending"},
                ],
            },
        )
        sleeps: list[float] = []
        clock = [10.0]
        def fake_sleep_h4(sec: float) -> None:
            sleeps.append(sec)
            clock[0] += sec
        drv_w = FakeBrowserDriver(pages={
            "https://doi.org/10.1145/3590000.2024.0001": access.BrowserPageResult(
                final_url="https://dl.acm.org/doi/10.1145/3590000.2024.0001",
                status_code=200,
                html="<html><head><meta name='citation_doi' content='10.1145/3590000.2024.0001'></head><body>Purchase PDF</body></html>",
            ),
            "https://doi.org/10.1145/3590000.2024.0002": access.BrowserPageResult(
                final_url="https://dl.acm.org/doi/10.1145/3590000.2024.0002",
                status_code=200,
                html="<html><head><meta name='citation_doi' content='10.1145/3590000.2024.0002'></head><body>Purchase PDF</body></html>",
            ),
        })
        rc_w, rep_w = access.fetch_access(
            sub_w,
            from_queue=True,
            profile_dir=self.profile_dir,
            now=FIXED_NOW,
            browser_driver=drv_w,
            resolver=public_resolver,
            sleep_fn=fake_sleep_h4,
            monotonic_fn=lambda: clock[0],
            jitter_fn=lambda: 9.5,
        )
        self.assertEqual(rc_w, 1)
        self.assertEqual(rep_w["not_entitled"], 2)
        self.assertEqual(len(sleeps), 1)
        self.assertTrue(8.0 <= sleeps[0] <= 15.0)

    def test_m1_m3_m5_and_h3_proxy_exposure_pdf_doi_mismatch_and_terms_gate(self) -> None:
        # M5: --allow-browser-session は --i-accept-terms 無しで終了コード 2
        t_no_terms = self.research_dir / "no-terms-browser"
        (t_no_terms / "sources").mkdir(parents=True)
        p_ng = run_cli("init-config", str(t_no_terms), "--allow-browser-session")
        self.assertEqual(p_ng.returncode, 2)
        self.assertFalse((t_no_terms / "access-config.json").exists())

        # M1 (DOI 不在プロキシ URL): direct PDF でも fetch-log.jsonl にプロキシ URL が漏れない
        proxy_u = "https://ezproxy.secret-univ.ac.jp/view/article/999"
        drv_m1_nodoi = FakeBrowserDriver(pages={
            proxy_u: access.BrowserPageResult(
                final_url="https://ezproxy.secret-univ.ac.jp/pdf/999?sid=SESSION123",
                status_code=200,
                html="",
                content_type="application/pdf",
                direct_pdf_bytes=VALID_PDF_BYTES,
            ),
        })
        rc_m1a, _ = access.fetch_access(
            self.topic,
            url=proxy_u,
            name="proxy-no-doi",
            profile_dir=self.profile_dir,
            now=FIXED_NOW,
            browser_driver=drv_m1_nodoi,
            resolver=public_resolver,
        )
        self.assertEqual(rc_m1a, 0)
        log_m1a = (self.topic / "fetch-log.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("ezproxy.secret-univ.ac.jp", log_m1a)
        self.assertNotIn("SESSION123", log_m1a)
        last_m1a = json.loads(log_m1a.splitlines()[-1])
        self.assertEqual(last_m1a["url"], "不明")
        self.assertEqual(last_m1a["origin"], "不明")
        self.assertNotIn("resolved_url", last_m1a)

        # M1 (着地メタデータに DOI) + H3 (署名クエリ付き resolved_url のサニタイズ)
        sub_m1b = self.research_dir / "proxy-promote"
        (sub_m1b / "sources").mkdir(parents=True)
        access.init_access_config(sub_m1b, allow_browser_session=True, now=FIXED_NOW)
        proxy_u2 = "https://ezproxy.secret-univ.ac.jp/view/article/1000"
        promoted_doi = "10.1145/3590000.2024.0777"
        pdf_signed_url = "https://dl.acm.org/doi/pdf/10.1145/3590000.2024.0777?X-Amz-Security-Token=TOK&X-Amz-Signature=SIG&tid=T1&sid=S1"
        drv_m1b = FakeBrowserDriver(
            pages={
                proxy_u2: access.BrowserPageResult(
                    final_url="https://dl.acm.org/doi/10.1145/3590000.2024.0777",
                    status_code=200,
                    html=f"<html><head><meta name='citation_doi' content='{promoted_doi}'>"
                         f"<meta name='citation_pdf_url' content='{pdf_signed_url}'></head><body>ok</body></html>",
                )
            },
            pdfs={
                pdf_signed_url: access.BrowserPdfResult(
                    final_url=pdf_signed_url, status_code=200, data=VALID_PDF_BYTES
                )
            },
        )
        rc_m1b, _ = access.fetch_access(
            sub_m1b,
            url=proxy_u2,
            name="proxy-promoted",
            profile_dir=self.profile_dir,
            now=FIXED_NOW,
            browser_driver=drv_m1b,
            resolver=public_resolver,
        )
        self.assertEqual(rc_m1b, 0)
        log_m1b = (sub_m1b / "fetch-log.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("ezproxy.secret-univ.ac.jp", log_m1b)
        for tok in ("X-Amz-Security-Token", "X-Amz-Signature", "tid=", "sid="):
            self.assertNotIn(tok, log_m1b)
        last_m1b = json.loads(log_m1b.splitlines()[-1])
        self.assertEqual(last_m1b["origin"], f"https://doi.org/{promoted_doi}")
        self.assertEqual(last_m1b["resolved_url"], "https://dl.acm.org/doi/pdf/10.1145/3590000.2024.0777")
        cand_m1b = (sub_m1b / "candidates.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("ezproxy.secret-univ.ac.jp", cand_m1b)
        self.assertIn(f"https://doi.org/{promoted_doi}", cand_m1b)

        # M3: 汎用 pdf_links からの PDF に要求 DOI が無ければ pdf_doi_mismatch で保存拒否される
        sub_m3 = self.research_dir / "m3-doi-mismatch"
        (sub_m3 / "sources").mkdir(parents=True)
        access.init_access_config(sub_m3, allow_browser_session=True, now=FIXED_NOW)
        req_doi = "10.1145/3590000.2024.8888"
        wrong_pdf = make_text_pdf([
            SAMPLE_PAGE_1 + "\nDOI: 10.1145/3590000.1999.0000",
            SAMPLE_PAGE_2,
        ])
        drv_m3 = FakeBrowserDriver(
            pages={
                f"https://doi.org/{req_doi}": access.BrowserPageResult(
                    final_url=f"https://dl.acm.org/doi/{req_doi}",
                    status_code=200,
                    html=f"<html><head><meta name='citation_doi' content='{req_doi}'></head>"
                         "<body><a href='https://dl.acm.org/doi/pdf/other.pdf'>Download PDF</a></body></html>",
                )
            },
            pdfs={
                "https://dl.acm.org/doi/pdf/other.pdf": access.BrowserPdfResult(
                    final_url="https://dl.acm.org/doi/pdf/other.pdf", status_code=200, data=wrong_pdf
                )
            },
        )
        rc_m3, rep_m3 = access.fetch_access(
            sub_m3,
            doi=req_doi,
            name="m3-mismatch",
            profile_dir=self.profile_dir,
            now=FIXED_NOW,
            browser_driver=drv_m3,
            resolver=public_resolver,
        )
        self.assertEqual(rc_m3, 1)
        self.assertEqual(rep_m3["results"][0]["classification"], "pdf_doi_mismatch")
        self.assertFalse((sub_m3 / "sources" / "m3-mismatch.pdf").exists())

        # M3 正常系: 汎用 pdf_links でも要求 DOI（大文字小文字・改行差異あり）が本文に含まれれば保存される
        right_pdf = make_text_pdf([
            SAMPLE_PAGE_1 + "\nDOI: 10.1145/3590000.\n2024.8888",
            SAMPLE_PAGE_2,
        ])
        drv_m3_ok = FakeBrowserDriver(
            pages={
                f"https://doi.org/{req_doi}": access.BrowserPageResult(
                    final_url=f"https://dl.acm.org/doi/{req_doi}",
                    status_code=200,
                    html=f"<html><head><meta name='citation_doi' content='{req_doi}'></head>"
                         "<body><a href='https://dl.acm.org/doi/pdf/main.pdf'>Download PDF</a></body></html>",
                )
            },
            pdfs={
                "https://dl.acm.org/doi/pdf/main.pdf": access.BrowserPdfResult(
                    final_url="https://dl.acm.org/doi/pdf/main.pdf", status_code=200, data=right_pdf
                )
            },
        )
        rc_m3_ok, rep_m3_ok = access.fetch_access(
            sub_m3,
            doi=req_doi,
            name="m3-matched",
            profile_dir=self.profile_dir,
            now=FIXED_NOW,
            browser_driver=drv_m3_ok,
            resolver=public_resolver,
        )
        self.assertEqual(rc_m3_ok, 0, rep_m3_ok)
        self.assertTrue((sub_m3 / "sources" / "m3-matched.pdf").is_file())


    def test_n4_session_expired_omits_saml_query_and_n5_missing_marker_has_guidance(self) -> None:
        # N4: session_expired の理由文に SAMLRequest / RelayState クエリが残らないこと
        status, reason = access.classify_browser_barrier(
            "https://idp.example.ac.jp/idp/profile/SAML2/Redirect/SSO?SAMLRequest=SECRET_TOKEN&RelayState=STATE_XYZ",
            "<html><head><title>Shibboleth Login</title></head><body><input type='password'></body></html>",
            {"has_password_input": True},
        )
        self.assertEqual(status, "session_expired")
        self.assertIn("idp.example.ac.jp", reason)
        self.assertNotIn("SAMLRequest", reason)
        self.assertNotIn("SECRET_TOKEN", reason)
        self.assertNotIn("RelayState", reason)

        # N5: 識別印なしフォルダ拒否エラーに手動削除・再作成の案内が含まれること
        unmarked = self.profile_dir.parent / "unmarked-old-profile"
        unmarked.mkdir()
        if os.name != "nt":
            os.chmod(unmarked, 0o700)
        with self.assertRaises(access.ProfileSecurityError) as cm:
            access.access_logout(profile_dir=unmarked, research_dir=self.topic.parent)
        self.assertEqual(cm.exception.code, "profile_missing_marker")
        self.assertIn("手動削除", str(cm.exception))
        self.assertIn("access.py login", str(cm.exception))

    def test_real_playwright_blocks_websocket_without_deadlock(self) -> None:
        """実 Playwright が導入された環境で WebSocket 遮断と非デッドロック・時間内完了を直接実測する（N1/M7）。"""
        import importlib.util
        if importlib.util.find_spec("playwright") is None or importlib.util.find_spec("playwright.sync_api") is None:
            self.skipTest("playwright.sync_api not installed in this interpreter")

        ws_hits: list[str] = []
        page_html = (
            "<!doctype html><html><head>"
            "<meta name='citation_doi' content='10.1000/ws-real-test'>"
            "<title>WS Test Article</title></head><body><h1>Article</h1>"
            "<script>try{window.__ws=new WebSocket('ws://'+location.host+'/ws');}catch(e){}</script>"
            "</body></html>"
        ).encode("utf-8")

        class WsProbeHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                if self.path.startswith("/ws") or self.headers.get("Upgrade", "").lower() == "websocket":
                    ws_hits.append(self.path)
                    self.send_response(400)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(page_html)))
                self.end_headers()
                self.wfile.write(page_html)

            def log_message(self, fmt: str, *args: object) -> None:
                return

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), WsProbeHandler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        real_prof = self.profile_dir.parent / "real-pw-profile"
        access.ensure_secure_profile_dir(profile_dir=real_prof, create=True)
        orig_check = access.check_browser_request_route

        def allow_local_probe(url: str, **kw: object) -> tuple[bool, str]:
            if url.startswith(f"http://127.0.0.1:{port}/"):
                return True, "ok"
            return orig_check(url, **kw)

        drv = access.PlaywrightBrowserDriver(resolver=public_resolver)
        try:
            with mock.patch.object(access, "check_browser_request_route", side_effect=allow_local_probe):
                drv.start(real_prof, headless=True)
                res = drv.open_article(f"http://127.0.0.1:{port}/article")
            self.assertEqual(res.status_code, 200)
            self.assertIn("10.1000/ws-real-test", res.html)
            self.assertEqual(ws_hits, [], "route_web_socket によりサーバーへ /ws が一切到達しないこと")
        except access.BrowserUnavailableError as exc:
            self.skipTest(f"real browser sandbox unavailable in this env: {exc}")
        finally:
            drv.close()
            srv.shutdown()
            srv.server_close()



class PlatformClassificationEnforcementTests(unittest.TestCase):
    """出版社分類（_core のプラットフォーム表）を access.py 取得時に強制する。"""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.topic = Path(tmp.name).resolve() / "topic"
        (self.topic / "sources").mkdir(parents=True)
        access.init_access_config(
            self.topic, allow_tdm_api=True, allow_browser_session=True,
            terms_acknowledged=True, now=FIXED_NOW)

    def test_manual_only_publisher_refused_without_browser(self) -> None:
        driver = FakeBrowserDriver({})
        rc, report = access.fetch_access(
            self.topic, doi="10.1021/acs.jpca.2024.0001", name="acs-manual",
            browser_driver=driver, oa_fetcher=lambda *a: False,
            resolver=public_resolver, sleep_fn=lambda *_: None, now=FIXED_NOW)
        self.assertEqual(rc, access.EXIT_REJECTED)
        self.assertEqual(report["status"], "manual_only")
        self.assertEqual(report["manual_only"], 1)
        self.assertEqual(driver.opened_urls, [])
        self.assertIn("manual_only", report["results"][0]["reason"])
        queue = json.loads((self.topic / "paywall-queue.json").read_text("utf-8"))
        self.assertIn("manual_only", queue["items"][0]["last_fail_reason"])

    def test_sage_and_ieee_warnings_surface(self) -> None:
        self.assertTrue(any("AI 利用" in w for w in _core._BY_ID["sage"].warnings))
        self.assertTrue(any("OA 分のみ" in w for w in _core._BY_ID["ieee_xplore"].warnings))
        self.assertTrue(any("AI 利用" in w for w in _core._BY_ID["oxford_academic"].warnings))

    def test_status_platform_routes_env_presence_only(self) -> None:
        with mock.patch.dict(os.environ, {"IMOZURU_ELSEVIER_API_KEY": "SECRET-VALUE-XYZ"}):
            st = access.access_status(self.topic)
        dumped = json.dumps(st, ensure_ascii=False)
        self.assertNotIn("SECRET-VALUE-XYZ", dumped)
        routes = st["platform_routes"]
        self.assertTrue(routes["elsevier_sciencedirect"]["tdm_env_configured"]["IMOZURU_ELSEVIER_API_KEY"])
        self.assertTrue(routes["acs"]["manual_only"])

if __name__ == "__main__":
    unittest.main()
