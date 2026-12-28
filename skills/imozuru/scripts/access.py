#!/usr/bin/env python3
"""本人契約ベースの学術論文取得層（層2B: 出版社公式 TDM API ／ 層2A: 機関ログイン済み専用永続ブラウザ）。

無料 OA 経路（fetch.py）で取得できなかった文献に対し、明示的オプトイン（access-config.json）がある
トピックに限って以下の優先順で取得し、fetch.verify_and_save() と同じ検証パイプライン経由で保存する。
  1. 無料 OA（未試行の OA URL または直接取得）
  2. 層2B: 公式 TDM API（Elsevier / Springer Nature / Wiley）
  3. 層2A: OS 専用領域（0700 / 本人限定 ACL）に隔離した永続ブラウザセッション（Playwright Pipe 接続）
  4. 層4: ペイウォールキュー（paywall-queue.json + inbox/<name>.meta.json）への引き継ぎ

パスワード・MFA コード・Cookie 復号には一切触れず、CAPTCHA・SSO 再ログイン画面では即時停止する。
トップレベル依存は標準ライブラリと _core・fetch のみに閉じ、playwright は関数内で遅延 import する。

使い方:
    access.py init-config <topic_dir> [--allow-tdm-api] [--allow-browser-session]
                          [--i-accept-terms] [--max-browser-fetches N] [--overwrite] [--now ISO]
    access.py status      <topic_dir> [--profile NAME] [--profile-dir DIR] [--json]
    access.py login       [--url URL] [--profile NAME] [--profile-dir DIR] [--json]
    access.py logout      [--profile NAME] [--profile-dir DIR] [--json]
    access.py fetch       <topic_dir> (--doi DOI [--name NAME] | --url URL [--name NAME] | --from-queue)
                          [--no-browser] [--max-items N] [--profile NAME] [--profile-dir DIR]
                          [--now ISO] [--json]
終了コード: 0=成功、1=入力・設定・取得の失敗、2=CLI 引数誤り、3=オプトイン未承認・境界拒否・再ログイン/手動要。
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import getpass
import hashlib
import html
import http.client
import importlib.util
import inspect
import io
import ipaddress
import json
import os
import random
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable
from xml.parsers import expat

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _core  # noqa: E402
import fetch  # noqa: E402

SCHEMA_VERSION = 1
CONFIG_FILE = "access-config.json"
CANDIDATES_FILE = "candidates.jsonl"
PAYWALL_QUEUE_FILE = "paywall-queue.json"
FETCH_LOG_FILE = "fetch-log.jsonl"
INBOX_DIR_NAME = "inbox"
SOURCES_DIR_NAME = "sources"

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_REJECTED = 3
EXIT_RELOGIN_REQUIRED = EXIT_REJECTED
PROFILE_MARKER_FILE = ".imozuru-browser-profile"
MAX_PDF_REDIRECTS = 8

# 出版社のシステマティック・ダウンロード禁止条項を守り、Gear 2 予算天井（20本）と整合させる上限（仕様 5.2）。
DEFAULT_MAX_BROWSER_FETCHES = 10
MAX_BROWSER_FETCHES_CAP = 25

# 同一ドメインへの連続アクセス時に挟む直列ジッター待機秒数（仕様 5.2）。
BROWSER_JITTER_MIN_SECONDS = 8.0
BROWSER_JITTER_MAX_SECONDS = 15.0
BROWSER_NAV_TIMEOUT_MS = 20_000

# 公式 TDM API の出版社別レート間隔（Wiley は 60 req / 10 min 以下を厳守するため 10 秒間隔、仕様 4.4）。
TDM_RATE_INTERVALS: dict[str, float] = {
    "elsevier": 2.0,
    "springer": 2.0,
    "wiley": 10.0,
}
TDM_REQUEST_TIMEOUT_SECONDS = 30.0
MAX_CONFIG_BYTES = 64 * 1024
MAX_JSONL_BYTES = 64 * 1024 * 1024
XML_MAX_ELEMENTS = 200_000
XML_MAX_DEPTH = 200

DEFAULT_LOGIN_URL = "https://doi.org/"
PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_ASCII_DIGITS = re.compile(r"^[0-9]+$")
_URL_IN_TEXT = re.compile(r"https?://[^\s\"'<>)\]]+")

DEFAULT_TDM_BASE_URLS: dict[str, str] = {
    "elsevier": "https://api.elsevier.com",
    "springer": "https://api.springernature.com",
    "wiley": "https://api.wiley.com",
    "wiley_cdn": "https://onlinelibrary.wiley.com",
}
# オフライン試験からローカル ThreadingHTTPServer へ差し替えられる公開辞書（本番は DEFAULT_TDM_BASE_URLS）。
TDM_BASE_URLS: dict[str, str] = dict(DEFAULT_TDM_BASE_URLS)

_BIDI_CODEPOINTS = frozenset({
    *range(0x202A, 0x202F),
    *range(0x2066, 0x206A),
    0x061C,
    0x200E,
    0x200F,
})
# ZWJ（U+200D）・ZWNJ（U+200C）・異体字セレクタ（U+FE00..U+FE0F）は人名や結合絵文字で必要なため保持する。
_PRESERVED_FORMAT_CODEPOINTS = frozenset({0x200C, 0x200D, *range(0xFE00, 0xFE10)})

_SECRET_ENV_NAMES: tuple[str, ...] = (
    "IMOZURU_ELSEVIER_API_KEY",
    "IMOZURU_ELSEVIER_INSTTOKEN",
    "IMOZURU_SPRINGER_OA_API_KEY",
    "IMOZURU_SPRINGER_TDM_API_KEY",
    "IMOZURU_WILEY_TDM_TOKEN",
    "IMOZURU_NCBI_API_KEY",
    "IMOZURU_OPENALEX_API_KEY",
    "IMOZURU_S2_API_KEY",
    "IMOZURU_CINII_APPID",
)

# オリジン変化時に無条件で剥離する認証系ヘッダ名（小文字比較）。
_CREDENTIAL_HEADER_EXACT = frozenset({
    "authorization",
    "proxy-authorization",
    "cookie",
    "wiley-tdm-client-token",
    "x-api-key",
    "api-key",
    "apikey",
})
_CREDENTIAL_HEADER_PREFIXES = ("x-els-",)

# CAPTCHA・ボット検証画面の検出指標（HTML / URL 小文字照合）。
_CHALLENGE_URL_MARKERS = (
    "challenges.cloudflare.com",
    "/cdn-cgi/challenge-platform/",
)
_CHALLENGE_HTML_MARKERS = (
    "challenges.cloudflare.com",
    "cf-turnstile",
    "g-recaptcha",
    "hcaptcha.com",
    "h-captcha",
    "arkoselabs.com",
    *fetch.CHALLENGE_PATTERNS,
)

# 機関 SSO / IdP ログイン画面への残留指標（ホスト名・パス・フォーム文言）。
_IDP_HOST_TOKENS = (
    "shibboleth",
    "gakunin",
    "openathens",
    "ezproxy",
    "wayf",
)
_IDP_HOST_PREFIXES = (
    "idp.",
    "sso.",
    "login.",
    "auth.",
    "cas.",
)
_IDP_PATH_MARKERS = (
    "/idp/profile/",
    "/shibboleth.sso/",
    "/saml2/sso",
    "/openathens",
    "/wayf",
)
_SSO_FORM_MARKERS = (
    "shibboleth",
    "openathens",
    "gakunin",
    "学認",
    "sign in via your institution",
    "institutional login header",
    "samlrequest",
)

# 着地ページや PDF 遷移先が機関未契約（購入案内）であることを示す指標。
_PURCHASE_MARKERS = (
    "purchase pdf",
    "buy this article",
    "buy article",
    "rent this article",
    "get access",
    "institutional login",
    "access through your institution",
    "purchase access",
    "subscribe to this journal",
)

# 購入案内とは別に、アクセス拒否・購読必須を告げる画面の指標です。
# 本文中に現れにくい「この記事へのアクセス」系の定型句だけを選び、疑わしい場合は取得失敗に倒します。
_ACCESS_DENIED_MARKERS = (
    "access denied",
    "you do not have access",
    "you don't have access",
    "you do not currently have access",
    "no access to this article",
    "no access to this content",
    "subscription required",
    "a subscription is required",
    "not entitled to access",
    "403 forbidden",
    "アクセス権がありません",
    "閲覧権限がありません",
    "購読が必要です",
)

# ログインしなければ本文を読めない画面の指標です。
# 単なる「Sign in」リンク（ログイン済みページのヘッダーにも出ます）は含めません。
_LOGIN_REQUIRED_MARKERS = (
    "sign in to access",
    "sign in to view",
    "sign in to read",
    "log in to access",
    "log in to view",
    "login to access",
    "please log in to",
    "please sign in to",
    "login required",
    "authentication required",
    "ログインしてください",
    "ログインが必要です",
)

# 1 件の文献で辿る PDF 候補の上限です。本文候補の試行を際限なく増やさないための歯止めです。
MAX_PDF_CANDIDATE_ATTEMPTS = 6

# ブラウザ起動引数に絶対に混入させてはならない危険フラグ（仕様 1・4.2）。
_FORBIDDEN_BROWSER_ARGS = (
    "--no-sandbox",
    "--disable-setuid-sandbox",
    "--remote-debugging-port",
    "--remote-debugging-pipe",
)

_CONFIG_ALLOWED_KEYS = frozenset({
    "schema_version",
    "allow_tdm_api",
    "allow_browser_session",
    "terms_acknowledged",
    "acknowledged_at",
    "max_browser_fetches",
})

MANUAL_FALLBACK_GUIDANCE = (
    "代替手順: biblio.py queue <topic_dir> で未取得キューを作成し、"
    "手動で保存した PDF/HTML を <topic_dir>/inbox/ に置いて "
    "ingest.py <topic_dir>/sources --inbox <topic_dir>/inbox --move-processed を実行してください。"
)


# ---------------------------------------------------------------------------
# 例外型とデータ構造
# ---------------------------------------------------------------------------

class AccessPolicyError(Exception):
    """オプトイン未承認・プロファイル境界違反・ブラウザ利用不可など終了コード 3 で止める契約例外。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class ProfileSecurityError(AccessPolicyError):
    """専用ブラウザプロファイルのパス重複・symlink・権限不備を表す例外。"""


class BrowserUnavailableError(AccessPolicyError):
    """Playwright 未導入・GUI 不在・サンドボックス起動失敗を表す例外。"""


@dataclasses.dataclass(frozen=True)
class BrowserPageResult:
    """ブラウザセッションで DOI / 記事 URL を開いた着地結果。"""

    final_url: str
    status_code: int
    html: str
    content_type: str = "text/html"
    direct_pdf_bytes: bytes | None = None


@dataclasses.dataclass(frozen=True)
class BrowserPdfResult:
    """ブラウザセッションの Cookie を引き継いで PDF URL を取得した結果。"""

    final_url: str
    status_code: int
    data: bytes
    content_type: str = "application/pdf"


# ---------------------------------------------------------------------------
# 文字サニタイズ・秘密マスク・JSON 厳密読込
# ---------------------------------------------------------------------------

def sanitize_text(value: object, *, multiline: bool = False) -> str:
    """未信頼の外部文字列から制御文字・ESC・Bidi・不可視空白を除去し、ZWJ/ZWNJ/異体字セレクタを保持する。"""
    if value is None:
        return ""
    out: list[str] = []
    for ch in str(value):
        cp = ord(ch)
        if cp in _PRESERVED_FORMAT_CODEPOINTS:
            out.append(ch)
            continue
        if ch in ("\n", "\t") and multiline:
            out.append("\n" if ch == "\n" else " ")
            continue
        if ch in ("\r", "\n", "\t") or cp in (0x2028, 0x2029):
            out.append(" ")
            continue
        if cp in _BIDI_CODEPOINTS or cp in (0x200B, 0xFEFF) or 0x2060 <= cp <= 0x2064:
            continue
        cat = unicodedata.category(ch)
        if cat in ("Cc", "Cs") or (cat == "Cf" and cp not in _PRESERVED_FORMAT_CODEPOINTS):
            continue
        out.append(ch)
    joined = "".join(out)
    if multiline:
        lines = [" ".join(line.split()) for line in joined.split("\n")]
        return "\n".join(line for line in lines if line).strip()
    return " ".join(joined.split())


def redact_secrets(
    text: object,
    *,
    institution_profile: dict[str, object] | None = None,
) -> str:
    """URL クエリ内の秘密パラメータ・機関非公開プロキシホストと環境変数の生 API キー／トークン値を [REDACTED] に伏せる。"""
    cleaned = sanitize_text(text)

    def _mask_url(match: re.Match[str]) -> str:
        raw_url = match.group(0)
        if _core.is_proxy_host(raw_url, institution_profile=institution_profile):
            return "[REDACTED_PROXY_URL]"
        return _core.redact_secret_url(raw_url)

    cleaned = _URL_IN_TEXT.sub(_mask_url, cleaned)
    cleaned = (
        _core.redact_secret_url(cleaned)
        if "api_key=" in cleaned.lower() or "token=" in cleaned.lower()
        else cleaned
    )
    cleaned = _core.redact_private_hosts_in_text(
        cleaned, institution_profile=institution_profile
    )
    for env_name in _SECRET_ENV_NAMES:
        secret = os.environ.get(env_name, "").strip()
        if secret:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    return cleaned


def _reject_no_nul_or_bidi(raw: str, label: str) -> str:
    if not isinstance(raw, str):
        raise ValueError(f"{label} は文字列で指定する")
    if "\x00" in raw or any(ord(c) in _BIDI_CODEPOINTS for c in raw):
        raise ValueError(f"{label} に NUL または双方向制御文字は使えない")
    return raw


def _utc_iso(now: str | None = None) -> str:
    if now is None:
        return datetime.now(timezone.utc).isoformat(timespec="seconds")
    cleaned = _reject_no_nul_or_bidi(now, "--now").strip()
    if not cleaned or any(ord(c) < 0x20 or ord(c) == 0x7F for c in cleaned):
        raise ValueError("時刻文字列に制御文字は使えない")
    try:
        dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"ISO 8601 日時として解釈できない: {cleaned!r}") from exc
    if dt.tzinfo is None:
        raise ValueError("日時にはタイムゾーン（+00:00 や Z）を含める")
    return cleaned


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    out: dict[str, object] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"JSON のキーが重複している: {key[:40]}")
        out[key] = value
    return out


def _reject_json_constant(name: str) -> object:
    raise ValueError(f"JSON で許可されない定数: {name}")


def _strict_json_loads(text: str) -> object:
    """重複キーと NaN/Infinity を拒否して JSON を解釈する（SEC-10-A5）。"""
    try:
        return json.loads(
            text,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_json_constant,
        )
    except (RecursionError, json.JSONDecodeError) as exc:
        raise ValueError(f"JSON として読めない: {exc}") from exc


def _require_topic_dir(topic: Path, *, create: bool = False) -> Path:
    """topic_dir が symlink でない実ディレクトリであることを検査し、realpath を返す（SEC-10-A1/B3）。"""
    if topic.is_symlink():
        raise ValueError(f"topic_dir に symlink は指定できない: {topic}")
    if create:
        topic.mkdir(parents=True, exist_ok=True)
    if not topic.exists() or not topic.is_dir():
        raise ValueError(f"topic_dir が存在しないかフォルダではない: {topic}")
    return Path(os.path.realpath(topic))


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _dirs_overlap(a: Path, b: Path) -> bool:
    return _is_within(a, b) or _is_within(b, a)


# ---------------------------------------------------------------------------
# A. オプトイン設定（access-config.json / fail-closed）
# ---------------------------------------------------------------------------

def _default_access_config() -> dict[str, object]:
    return {
        "schema_version": SCHEMA_VERSION,
        "allow_tdm_api": False,
        "allow_browser_session": False,
        "terms_acknowledged": False,
        "acknowledged_at": None,
        "max_browser_fetches": DEFAULT_MAX_BROWSER_FETCHES,
    }


def validate_access_config(raw: object) -> dict[str, object]:
    """access-config.json の全キー・型・範囲を厳密検証する（SEC-10-C1/C2）。"""
    if not isinstance(raw, dict):
        raise ValueError("access-config.json は JSON オブジェクトで記述する")
    unknown = sorted(set(raw.keys()) - _CONFIG_ALLOWED_KEYS)
    if unknown:
        raise ValueError(f"access-config.json に未知のキーが含まれている: {', '.join(k[:40] for k in unknown)}")
    version = raw.get("schema_version")
    if type(version) is not int or version != SCHEMA_VERSION:
        raise ValueError(f"未対応の schema_version: {version!r}（期待値: {SCHEMA_VERSION}）")

    config = _default_access_config()
    for key in ("allow_tdm_api", "allow_browser_session", "terms_acknowledged"):
        if key in raw:
            if type(raw[key]) is not bool:
                raise ValueError(f"{key} は真偽値（true / false）で指定する")
            config[key] = raw[key]

    if "max_browser_fetches" in raw:
        mbf = raw["max_browser_fetches"]
        if type(mbf) is not int or not (1 <= mbf <= MAX_BROWSER_FETCHES_CAP):
            raise ValueError(
                f"max_browser_fetches は 1〜{MAX_BROWSER_FETCHES_CAP} の整数で指定する"
            )
        config["max_browser_fetches"] = mbf

    if "acknowledged_at" in raw:
        ack_at = raw["acknowledged_at"]
        if ack_at is not None:
            if not isinstance(ack_at, str):
                raise ValueError("acknowledged_at は ISO 8601 文字列または null で指定する")
            config["acknowledged_at"] = _utc_iso(ack_at)
        else:
            config["acknowledged_at"] = None

    return config


def _read_topic_config_bytes(real_topic: Path) -> bytes:
    path = real_topic / CONFIG_FILE
    if path.is_symlink():
        raise ValueError(f"{CONFIG_FILE} が symlink のため読み込まない")
    if not path.exists():
        raise FileNotFoundError(f"{CONFIG_FILE} が未作成")
    if Path(os.path.realpath(path)).parent != real_topic:
        raise ValueError(f"{CONFIG_FILE} が topic_dir の外を指している")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as handle:
        st = os.fstat(handle.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"{CONFIG_FILE} が通常ファイルではない")
        data = handle.read(MAX_CONFIG_BYTES + 1)
    if len(data) > MAX_CONFIG_BYTES:
        raise ValueError(f"{CONFIG_FILE} が {MAX_CONFIG_BYTES:,} バイトを超えている")
    return data


def load_access_config(topic: Path) -> dict[str, object]:
    """<topic_dir>/access-config.json を検証付きで読み込む。未作成は FileNotFoundError、不正は ValueError。"""
    real_topic = _require_topic_dir(topic)
    raw_bytes = _read_topic_config_bytes(real_topic)
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{CONFIG_FILE} が有効な UTF-8 ではない") from exc
    return validate_access_config(_strict_json_loads(text))


def init_access_config(
    topic: Path,
    *,
    allow_tdm_api: bool = False,
    allow_browser_session: bool = False,
    max_browser_fetches: int = DEFAULT_MAX_BROWSER_FETCHES,
    terms_acknowledged: bool | None = None,
    overwrite: bool = False,
    now: str | None = None,
) -> dict[str, object]:
    """<topic_dir>/access-config.json を原子的に作成する。既存ファイルがある場合は --overwrite 必須。"""
    real_topic = _require_topic_dir(topic, create=True)
    cfg_path = real_topic / CONFIG_FILE
    if (cfg_path.exists() or cfg_path.is_symlink()) and not overwrite:
        raise FileExistsError(f"{CONFIG_FILE} は既に存在する（上書きするには --overwrite を指定）")
    if cfg_path.is_symlink():
        raise ValueError(f"{CONFIG_FILE} が symlink のため書き込めない")

    stamp = _utc_iso(now)
    acknowledged = bool(allow_tdm_api or allow_browser_session) if terms_acknowledged is None else terms_acknowledged
    if type(acknowledged) is not bool:
        raise ValueError("terms_acknowledged は真偽値で指定する")
    raw_cfg: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "allow_tdm_api": allow_tdm_api,
        "allow_browser_session": allow_browser_session,
        "terms_acknowledged": acknowledged,
        "acknowledged_at": stamp if acknowledged else None,
        "max_browser_fetches": max_browser_fetches,
    }
    validated = validate_access_config(raw_cfg)
    _core.atomic_write_json(cfg_path, validated)
    return validated


# ---------------------------------------------------------------------------
# B. 専用ブラウザプロファイル境界・権限強制（POSIX 0700 / Windows icacls）
# ---------------------------------------------------------------------------

REPO_ROOT = Path(os.path.realpath(Path(__file__).resolve().parents[3]))


def validate_profile_name(profile: str) -> str:
    """プロファイル名が [A-Za-z0-9_-]{1,32} に厳密一致することを検査する。"""
    if not isinstance(profile, str) or not PROFILE_NAME_RE.fullmatch(profile):
        raise ProfileSecurityError(
            "invalid_profile_name",
            "プロファイル名は 1〜32 文字の半角英数字・ハイフン・アンダースコア（[A-Za-z0-9_-]{1,32}）で指定する",
        )
    return profile


def _default_state_root() -> Path:
    """OS ごとのユーザー専用状態保存ルートを返す。基準環境変数が欠落している場合は代替せず拒否する（SEC-10-B2）。"""
    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        if not local_app_data:
            raise ProfileSecurityError("missing_state_env", "LOCALAPPDATA 環境変数が未設定のためプロファイル先を決定できない")
        return Path(local_app_data)
    if sys.platform == "darwin":
        home = os.environ.get("HOME", "").strip()
        if not home:
            raise ProfileSecurityError("missing_state_env", "HOME 環境変数が未設定のためプロファイル先を決定できない")
        return Path(home) / "Library" / "Application Support"
    xdg_state = os.environ.get("XDG_STATE_HOME", "").strip()
    if xdg_state:
        p = Path(xdg_state)
        if not p.is_absolute():
            raise ProfileSecurityError("invalid_state_env", "XDG_STATE_HOME には絶対パスを指定する")
        return p
    home = os.environ.get("HOME", "").strip()
    if not home:
        raise ProfileSecurityError("missing_state_env", "HOME 環境変数が未設定のためプロファイル先を決定できない")
    return Path(home) / ".local" / "state"


def _detect_git_worktree_root(start: Path) -> Path | None:
    cur = Path(os.path.realpath(start))
    for candidate in (cur, *cur.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def _forbidden_profile_roots(
    *,
    topic_dir: Path | None = None,
    research_dir: Path | None = None,
) -> list[tuple[str, Path]]:
    """プロファイルの配置・削除を一切禁止するディレクトリ群を列挙する。"""
    roots: list[tuple[str, Path]] = [("リポジトリ内", REPO_ROOT)]
    try:
        cwd_git = _detect_git_worktree_root(Path.cwd())
        if cwd_git is not None and cwd_git != REPO_ROOT:
            roots.append(("カレントリポジトリ内", cwd_git))
    except OSError:
        pass

    home_raw = os.environ.get("HOME", "").strip() or os.environ.get("USERPROFILE", "").strip()
    if home_raw:
        real_home = Path(os.path.realpath(home_raw))
        roots.append(("標準の調査保存先 ~/research", Path(os.path.realpath(real_home / "research"))))
        for hidden in (".cl" + "aude", ".gemini", ".ssh", ".gnupg"):
            roots.append((f"保護された設定フォルダ ~/{hidden}", Path(os.path.realpath(real_home / hidden))))

    env_research = os.environ.get("IMOZURU_RESEARCH_DIR", "").strip()
    if env_research:
        roots.append(("IMOZURU_RESEARCH_DIR", Path(os.path.realpath(env_research))))

    if research_dir is not None:
        roots.append(("research_dir", Path(os.path.realpath(research_dir))))

    if topic_dir is not None:
        real_topic = Path(os.path.realpath(topic_dir))
        roots.append(("topic_dir", real_topic))
        parent = real_topic.parent
        # ~/research/<topic> や <tmp>/research/<topic>、shelf.json / runs.md を持つ親は research_dir 全体として保護する。
        if (
            parent.name == "research"
            or (parent / "shelf.json").exists()
            or (parent / "runs.md").exists()
        ):
            roots.append(("research_dir", parent))
    return roots


def _reject_symlink_chain(raw_path: Path) -> None:
    """対象自身または未解決の親要素に symlink が混在していないか検査する。"""
    expanded = raw_path.expanduser()
    if os.path.islink(expanded):
        raise ProfileSecurityError("profile_symlink", f"プロファイルパスに symlink は指定できない: {raw_path}")
    # 末尾から最大3階層（<state_root>/imozuru/browser-profiles/<name>）の symlink 差し替えを検査する。
    cur = expanded
    for _ in range(3):
        parent = cur.parent
        if parent == cur:
            break
        if os.path.islink(parent):
            raise ProfileSecurityError("profile_parent_symlink", f"プロファイル親フォルダが symlink: {parent}")
        cur = parent


def resolve_profile_dir(
    profile: str = "default",
    profile_dir: Path | str | None = None,
    *,
    topic_dir: Path | None = None,
    research_dir: Path | None = None,
) -> Path:
    """専用ブラウザプロファイルの保存先を1回だけ正規化し、境界重複と symlink を検査して返す（SEC-10-A1/B1/B2）。"""
    clean_profile = validate_profile_name(profile)

    if profile_dir is not None and str(profile_dir).strip():
        raw_str = _reject_no_nul_or_bidi(str(profile_dir).strip(), "--profile-dir")
        candidate = Path(raw_str).expanduser()
    else:
        env_dir = os.environ.get("IMOZURU_BROWSER_PROFILE_DIR", "").strip()
        if env_dir:
            raw_str = _reject_no_nul_or_bidi(env_dir, "IMOZURU_BROWSER_PROFILE_DIR")
            base = Path(raw_str).expanduser()
            candidate = base / clean_profile
        else:
            state_root = _default_state_root()
            candidate = state_root / "imozuru" / "browser-profiles" / clean_profile

    _reject_symlink_chain(candidate)
    real_profile = Path(os.path.realpath(candidate))

    if real_profile == real_profile.parent:
        raise ProfileSecurityError("profile_at_fs_root", "ファイルシステム直下はプロファイル先に指定できない")

    home_raw = os.environ.get("HOME", "").strip() or os.environ.get("USERPROFILE", "").strip()
    if home_raw:
        real_home = Path(os.path.realpath(home_raw))
        if real_profile == real_home or _is_within(real_home, real_profile):
            raise ProfileSecurityError("profile_overlaps_home", "ホームディレクトリ自体はプロファイル先に指定できない")

    for label, forbidden in _forbidden_profile_roots(topic_dir=topic_dir, research_dir=research_dir):
        if _dirs_overlap(real_profile, forbidden):
            raise ProfileSecurityError(
                "profile_boundary_overlap",
                f"プロファイルパスが {label}（{forbidden}）と重なっているため拒否した",
            )
    return real_profile


def verify_profile_permissions(real_profile: Path) -> None:
    """既存プロファイルディレクトリが symlink でなく本人専用（POSIX st_mode & 0o077 == 0）であることを検証する。"""
    try:
        st = os.lstat(real_profile)
    except FileNotFoundError as exc:
        raise ProfileSecurityError("profile_missing", f"プロファイルフォルダが存在しない: {real_profile}") from exc
    if stat.S_ISLNK(st.st_mode):
        raise ProfileSecurityError("profile_symlink", f"プロファイルフォルダが symlink: {real_profile}")
    if not stat.S_ISDIR(st.st_mode):
        raise ProfileSecurityError("profile_not_dir", f"プロファイル先がディレクトリではない: {real_profile}")
    if os.name != "nt":
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            raise ProfileSecurityError(
                "profile_wrong_owner",
                f"プロファイルフォルダの所有者が現在ユーザーと一致しない: {real_profile}",
            )
        mode = stat.S_IMODE(st.st_mode)
        if mode & 0o077 != 0:
            raise ProfileSecurityError(
                "profile_insecure_permissions",
                f"プロファイルフォルダにグループまたは他者の権限が付いている（0o{mode:03o}）。0700 のみ許可する",
            )


def _apply_windows_profile_acl(real_profile: Path) -> None:
    """Windows NTFS 環境で icacls により現在ユーザー本人だけのフルコントロール ACL に絞る（仕様 4.2）。"""
    username = (
        os.environ.get("USERNAME", "").strip()
        or getpass.getuser().strip()
    )
    if not username or any(c in username for c in ("\x00", "\r", "\n", '"')):
        raise ProfileSecurityError("windows_acl_failed", "Windows ユーザー名を安全に特定できないため ACL を設定できない")
    try:
        subprocess.run(
            [
                "icacls",
                str(real_profile),
                "/inheritance:r",
                "/grant:r",
                f"{username}:(OI)(CI)F",
            ],
            shell=False,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ProfileSecurityError(
            "windows_acl_failed",
            f"Windows プロファイルフォルダの本人限定 ACL 設定（icacls）に失敗した: {sanitize_text(exc)}",
        ) from exc


def ensure_secure_profile_dir(
    profile: str = "default",
    profile_dir: Path | str | None = None,
    *,
    topic_dir: Path | None = None,
    research_dir: Path | None = None,
    create: bool = False,
) -> Path:
    """プロファイル保存先を検証し、create=True の新規作成時は 0700（Windows は icacls）で保護して返す。"""
    real_profile = resolve_profile_dir(
        profile, profile_dir, topic_dir=topic_dir, research_dir=research_dir
    )
    if real_profile.exists() or real_profile.is_symlink():
        # 既存の不適切な権限（0755 等）は勝手に chmod で隠蔽せず fail-closed で拒否する（仕様 4.2）。
        verify_profile_permissions(real_profile)
        return real_profile

    if not create:
        raise ProfileSecurityError(
            "profile_not_initialized",
            f"専用ブラウザプロファイルが未作成です（先に access.py login を実行してください）: {real_profile}",
        )

    parent = real_profile.parent
    if not parent.exists():
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if os.name != "nt":
            try:
                os.chmod(parent, 0o700)
            except OSError:
                pass

    clean_profile = validate_profile_name(profile)
    real_profile.mkdir(mode=0o700, exist_ok=False)
    try:
        if os.name == "nt":
            _apply_windows_profile_acl(real_profile)
        else:
            os.chmod(real_profile, 0o700)
        verify_profile_permissions(real_profile)
        marker_path = real_profile / PROFILE_MARKER_FILE
        marker_bytes = (
            json.dumps(
                {"schema_version": SCHEMA_VERSION, "tool": "imozuru", "profile": clean_profile},
                ensure_ascii=False,
                indent=2,
            ) + "\n"
        ).encode("utf-8")
        fd = os.open(marker_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(marker_bytes)
        if os.name != "nt":
            os.chmod(marker_path, 0o600)
    except BaseException:
        shutil.rmtree(real_profile, ignore_errors=True)
        raise
    return real_profile


def access_logout(
    *,
    profile: str = "default",
    profile_dir: Path | str | None = None,
    topic_dir: Path | None = None,
    research_dir: Path | None = None,
) -> dict[str, object]:
    """専用ブラウザプロファイルフォルダだけを境界検証の上で物理削除する（CORE-10-B5）。冪等に動作する。"""
    real_profile = resolve_profile_dir(
        profile, profile_dir, topic_dir=topic_dir, research_dir=research_dir
    )
    if not real_profile.exists() and not real_profile.is_symlink():
        return {
            "status": "logged_out",
            "profile": profile,
            "profile_dir": str(real_profile),
            "removed": False,
        }
    try:
        st = os.lstat(real_profile)
    except FileNotFoundError:
        return {
            "status": "logged_out",
            "profile": profile,
            "profile_dir": str(real_profile),
            "removed": False,
        }
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise ProfileSecurityError("profile_symlink", f"symlink または非ディレクトリは logout で削除しない: {real_profile}")
    verify_profile_permissions(real_profile)
    marker_path = real_profile / PROFILE_MARKER_FILE
    try:
        mst = os.lstat(marker_path)
    except FileNotFoundError as exc:
        raise ProfileSecurityError(
            "profile_missing_marker",
            f"imozuru 専用プロファイルの識別印（{PROFILE_MARKER_FILE}）が無いフォルダは logout で削除しない: {real_profile}。"
            "旧版で作成したプロファイル等を消去する場合は中身を確認したうえで手動削除し、再作成は access.py login を実行してください。",
        ) from exc
    if stat.S_ISLNK(mst.st_mode) or not stat.S_ISREG(mst.st_mode):
        raise ProfileSecurityError(
            "profile_invalid_marker",
            f"識別印 {PROFILE_MARKER_FILE} が通常ファイルではないため logout で削除しない: {real_profile}",
        )
    if os.name != "nt" and hasattr(os, "getuid") and mst.st_uid != os.getuid():
        raise ProfileSecurityError(
            "profile_wrong_owner",
            f"識別印 {PROFILE_MARKER_FILE} の所有者が現在ユーザーと一致しない: {real_profile}",
        )
    try:
        mfd = os.open(marker_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(mfd, "rb") as mhandle:
            mdata = _strict_json_loads(mhandle.read(4096).decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ProfileSecurityError(
            "profile_invalid_marker",
            f"識別印 {PROFILE_MARKER_FILE} の形式が不正なため logout で削除しない: {real_profile}",
        ) from exc
    if not isinstance(mdata, dict) or mdata.get("tool") != "imozuru":
        raise ProfileSecurityError(
            "profile_invalid_marker",
            f"imozuru の識別印が一致しないため logout で削除しない: {real_profile}",
        )
    shutil.rmtree(real_profile)
    return {
        "status": "logged_out",
        "profile": profile,
        "profile_dir": str(real_profile),
        "removed": True,
    }


# ---------------------------------------------------------------------------
# C. 層2B: 出版社公式 TDM API（DNS ピン止め・認証ヘッダ自動剥離・JATS <body> 検査）
# ---------------------------------------------------------------------------

@dataclasses.dataclass(frozen=True)
class _AllowedOrigin:
    scheme: str
    host: str
    port: int
    path_prefix: str
    is_loopback_mock: bool


def _parse_tdm_origin(key: str, base_url: str) -> _AllowedOrigin:
    if not isinstance(base_url, str) or any(ord(c) < 0x20 or ord(c) == 0x7F for c in base_url):
        raise ValueError(f"TDM ベース URL ({key}) が不正")
    parts = urllib.parse.urlsplit(base_url.strip().rstrip("/"))
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"TDM ベース URL ({key}) に http(s) ホストが無い")
    if "@" in parts.netloc or "%" in parts.netloc:
        raise ValueError(f"TDM ベース URL ({key}) に資格情報や % は指定できない")
    host = _core.ascii_host(parts.hostname).lower()
    port = parts.port or (443 if scheme == "https" else 80)
    default_base = DEFAULT_TDM_BASE_URLS.get(key, "")
    is_loopback = host in ("127.0.0.1", "::1") and base_url.rstrip("/") != default_base.rstrip("/")
    allow_private = os.environ.get("IMOZURU_ALLOW_PRIVATE") == "1"
    if scheme != "https" and not (is_loopback or allow_private):
        raise ValueError(f"TDM 本番通信 ({key}) は https:// のみ許可する")
    return _AllowedOrigin(
        scheme=scheme,
        host=host,
        port=port,
        path_prefix=parts.path.rstrip("/"),
        is_loopback_mock=is_loopback,
    )


def _url_origin_tuple(url: str) -> tuple[str, str, int] | None:
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in url):
        return None
    try:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
            return None
        if "@" in parts.netloc or "%" in parts.netloc:
            return None
        host = _core.ascii_host(parts.hostname).lower()
        port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
        return (parts.scheme.lower(), host, port)
    except ValueError:
        return None


def _find_matching_origin(url: str, allowed: tuple[_AllowedOrigin, ...]) -> _AllowedOrigin | None:
    tup = _url_origin_tuple(url)
    if tup is None:
        return None
    parts = urllib.parse.urlsplit(url)
    for ep in allowed:
        if (ep.scheme, ep.host, ep.port) != tup:
            continue
        if ep.path_prefix:
            if parts.path == ep.path_prefix or parts.path.startswith(ep.path_prefix + "/"):
                return ep
        elif parts.path.startswith("/"):
            return ep
    return None


def _is_credential_header(name: str) -> bool:
    low = name.lower()
    if low in _CREDENTIAL_HEADER_EXACT:
        return True
    if any(low.startswith(prefix) for prefix in _CREDENTIAL_HEADER_PREFIXES):
        return True
    return "token" in low or "apikey" in low or "api-key" in low


def _strip_credential_headers(req: urllib.request.Request) -> None:
    """別オリジンへリダイレクトした Request から全認証ヘッダを完全除去する（仕様 5.1）。"""
    for hdr_dict in (req.headers, req.unredirected_hdrs):
        for key in [k for k in hdr_dict if _is_credential_header(k)]:
            del hdr_dict[key]


class _ExactHeaderCaseMixin:
    """出版社 API のヘッダ名大小（X-ELS-APIKey・Wiley-TDM-Client-Token 等）を正確に送出する。"""

    _CANONICAL_HEADERS = {
        "x-els-apikey": "X-ELS-APIKey",
        "x-els-insttoken": "X-ELS-Insttoken",
        "wiley-tdm-client-token": "Wiley-TDM-Client-Token",
        "x-api-key": "x-api-key",
    }

    def putheader(self, header: str, *values: str) -> None:
        if isinstance(header, str):
            header = self._CANONICAL_HEADERS.get(header.lower(), header)
        super().putheader(header, *values)  # type: ignore[misc]


class _TdmPinnedHTTPConnection(_ExactHeaderCaseMixin, fetch._PinnedHTTPConnection):
    pass


class _TdmPinnedHTTPSConnection(_ExactHeaderCaseMixin, fetch._PinnedHTTPSConnection):
    pass


class _TdmPinnedHTTPHandler(fetch._PinnedHTTPHandler):
    def http_open(self, req: urllib.request.Request):
        if req.has_proxy():
            return self.do_open(http.client.HTTPConnection, req)
        return self.do_open(_TdmPinnedHTTPConnection, req)


class _TdmPinnedHTTPSHandler(fetch._PinnedHTTPSHandler):
    def https_open(self, req: urllib.request.Request):
        kwargs: dict[str, object] = {"context": self._context}
        if hasattr(self, "_check_hostname"):
            kwargs["check_hostname"] = self._check_hostname
        return self.do_open(_TdmPinnedHTTPSConnection, req, **kwargs)


class _MultiLoopbackMockHTTPConnection(_ExactHeaderCaseMixin, http.client.HTTPConnection):
    """オフライン単体試験で DI された許可済みローカルモック (host, port) 集合への接続のみを許可する。"""

    def __init__(
        self,
        host: str,
        port: int | None = None,
        *args: object,
        allowed_pairs: frozenset[tuple[str, int]],
        **kwargs: object,
    ) -> None:
        super().__init__(host, port, *args, **kwargs)
        self._allowed_pairs = allowed_pairs

    def connect(self) -> None:
        actual_port = self.port or 80
        if (self.host.lower(), actual_port) not in self._allowed_pairs:
            raise fetch.UnsafeURL("許可された TDM ローカルモック以外の宛先へは接続しない")
        self.sock = socket.create_connection((self.host, actual_port), self.timeout)


class _MultiLoopbackMockHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, allowed_pairs: frozenset[tuple[str, int]]) -> None:
        super().__init__()
        self._allowed_pairs = allowed_pairs

    def http_open(self, req: urllib.request.Request):
        def factory(host: str, port: int | None = None, **kwargs: object) -> _MultiLoopbackMockHTTPConnection:
            return _MultiLoopbackMockHTTPConnection(
                host, port, allowed_pairs=self._allowed_pairs, **kwargs
            )

        return self.do_open(factory, req)


class _CredentialSafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """許可オリジン外への転送を拒否し、オリジン変化時に認証ヘッダを自動剥離するハンドラ（仕様 5.1）。"""

    http_error_308 = urllib.request.HTTPRedirectHandler.http_error_302

    def __init__(self, allowed_origins: tuple[_AllowedOrigin, ...]) -> None:
        super().__init__()
        self._allowed_origins = allowed_origins

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        fp.close()
        if not isinstance(newurl, str) or not newurl.strip() or newurl.startswith("//"):
            raise fetch.UnsafeURL(f"TDM API の不正な転送先を拒否した: {_core.redact_secret_url(str(newurl))}")
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        if _core.is_pirate_host(resolved):
            raise fetch.UnsafeURL(f"海賊版ホストへの転送を拒否した: {_core.redact_secret_url(resolved)}")
        matched = _find_matching_origin(resolved, self._allowed_origins)
        if matched is None:
            raise fetch.UnsafeURL(f"TDM 許可ホスト外への転送を拒否した: {_core.redact_secret_url(resolved)}")
        if not matched.is_loopback_mock:
            problem = fetch.url_problem(resolved)
            if problem:
                raise fetch.UnsafeURL(f"転送先 {_core.redact_secret_url(resolved)}: {problem}")

        prev_origin = _url_origin_tuple(req.full_url)
        next_origin = _url_origin_tuple(resolved)
        redirected = super().redirect_request(
            req, fp, 307 if code == 308 else code, msg, headers, _core.ascii_url(resolved)
        )
        if redirected is not None and prev_origin != next_origin:
            _strip_credential_headers(redirected)
        return redirected


def parse_xml_safely(xml_bytes: bytes) -> ET.Element:
    """Expat で ENTITY 宣言・外部実体参照・要素爆弾を拒否してから ElementTree へ変換する（SEC-10-A4）。"""
    if not xml_bytes or not xml_bytes.strip():
        raise ValueError("空の XML 応答")

    def refuse_entity(*_args: object) -> None:
        raise ValueError("XML が ENTITY を宣言している")

    count = 0
    depth = 0

    def start(_tag: str, _attrs: dict[str, str]) -> None:
        nonlocal count, depth
        count += 1
        depth += 1
        if count > XML_MAX_ELEMENTS or depth > XML_MAX_DEPTH:
            raise ValueError("XML の要素数か深さが上限を超えた")

    def end(_tag: str) -> None:
        nonlocal depth
        depth -= 1

    parser = expat.ParserCreate()
    parser.EntityDeclHandler = refuse_entity
    parser.ExternalEntityRefHandler = refuse_entity
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    try:
        parser.Parse(xml_bytes, True)
        return ET.fromstring(xml_bytes)
    except (expat.ExpatError, ET.ParseError) as exc:
        raise ValueError(f"壊れた XML 応答: {redact_secrets(exc)}") from exc


def _local_tag(tag: object) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def extract_validated_springer_jats_article(xml_bytes: bytes) -> bytes:
    """Springer Nature JATS 応答から <article> を抽出し、実体のある <body> 要素の存在を強制検査する（仕様 1・4.4）。"""
    root = parse_xml_safely(xml_bytes)
    article_el: ET.Element | None = None
    if _local_tag(root.tag) == "article":
        article_el = root
    else:
        for el in root.iter():
            if _local_tag(el.tag) == "article":
                article_el = el
                break
    if article_el is None:
        raise ValueError("Springer JATS 応答に <article> 要素が無い")

    body_el = next((child for child in article_el if _local_tag(child.tag) == "body"), None)
    if body_el is None:
        raise ValueError("Springer JATS 応答に <body> 要素が無い（書誌・抄録のみの空殻応答）")
    body_text = "".join(body_el.itertext()).strip()
    if not body_text:
        raise ValueError("Springer JATS 応答の <body> が空")

    if article_el is root:
        return xml_bytes
    return ET.tostring(article_el, encoding="utf-8", xml_declaration=True)


def elsevier_full_xml_to_md(
    xml_bytes: bytes,
    *,
    canonical_url: str,
    redacted_api_url: str,
    expected_doi: str,
) -> str:
    """Elsevier Article Retrieval FULL XML（または JATS XML）から DOI 一致と本文実在を検証して Markdown に起こす。"""
    root = parse_xml_safely(xml_bytes)
    if _local_tag(root.tag) == "article" or any(_local_tag(el.tag) == "article" and any(_local_tag(c.tag) == "front" for c in el) for el in root.iter()):
        article_bytes = extract_validated_springer_jats_article(xml_bytes)
        return fetch.jats_to_md(article_bytes, canonical_url, redacted_api_url, expected_doi=expected_doi)

    norm_expected = fetch.normalize_doi(expected_doi)
    found_dois: list[str] = []
    title = ""
    journal = ""
    cover_date = ""
    authors: list[str] = []
    abstract_parts: list[str] = []

    coredata = next((el for el in root.iter() if _local_tag(el.tag) == "coredata"), None)
    search_meta = coredata if coredata is not None else root
    for el in search_meta.iter():
        ltag = _local_tag(el.tag).lower()
        txt = sanitize_text("".join(el.itertext()))
        if not txt:
            continue
        if ltag in ("doi", "identifier") and ("10." in txt):
            nd = fetch.normalize_doi(txt)
            if nd and nd not in found_dois:
                found_dois.append(nd)
        elif ltag == "title" and not title:
            title = txt
        elif ltag == "publicationname" and not journal:
            journal = txt
        elif ltag == "coverdate" and not cover_date:
            cover_date = txt
        elif ltag == "creator":
            authors.append(txt)
        elif ltag == "description":
            abstract_parts.append(txt)

    if not norm_expected or (found_dois and norm_expected not in found_dois) or not found_dois:
        raise ValueError("Elsevier XML の DOI が要求した論文と一致しない")

    # META_ABS（抄録のみ）を全文と誤認して保存しないよう、本文セクション（sections / body / rawtext）を必須にする。
    body_lines: list[str] = []
    sections_container = next(
        (el for el in root.iter() if _local_tag(el.tag).lower() in ("sections", "body")),
        None,
    )
    if sections_container is not None:
        for node in sections_container.iter():
            ltag = _local_tag(node.tag).lower()
            if ltag in ("section-title", "title"):
                heading = sanitize_text("".join(node.itertext()))
                if heading:
                    body_lines.extend(["", f"## {heading}", ""])
            elif ltag in ("para", "simple-para", "p"):
                para = sanitize_text("".join(node.itertext()))
                if para:
                    body_lines.append(para)
    else:
        rawtext_el = next((el for el in root.iter() if _local_tag(el.tag).lower() == "rawtext"), None)
        if rawtext_el is not None:
            raw_body = sanitize_text("".join(rawtext_el.itertext()), multiline=True)
            if raw_body:
                body_lines.extend(raw_body.split("\n"))

    if not body_lines:
        raise ValueError("Elsevier XML に全文セクションが含まれていない（契約外または抄録のみ）")

    header = [
        f"# {title or canonical_url}",
        "",
        canonical_url,
        f"本文: Elsevier 公式 TDM XML（{redacted_api_url}）",
    ]
    meta_line = " / ".join(filter(None, [journal, cover_date, f"https://doi.org/{norm_expected}"]))
    if meta_line:
        header.append(meta_line)
    if authors:
        header.append("著者: " + ", ".join(authors))
    if abstract_parts:
        header.extend(["", "## Abstract", "", " ".join(abstract_parts)])
    header.extend(body_lines)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(header)).strip() + "\n"


class _TdmTransport:
    """出版社別レート制限・DNS ピン止め・オリジン変化時ヘッダ剥離を一元管理する TDM 通信層。"""

    def __init__(
        self,
        base_urls: dict[str, str],
        *,
        sleep_fn: Callable[[float], None] = time.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._origins = {k: _parse_tdm_origin(k, v) for k, v in base_urls.items()}
        self._bases = {k: v.strip().rstrip("/") for k, v in base_urls.items()}
        self._sleep = sleep_fn
        self._monotonic = monotonic_fn
        self._last_at: dict[str, float] = {}

    def base_url(self, key: str) -> str:
        return self._bases[key]

    def allowed_for_publisher(self, publisher: str) -> tuple[_AllowedOrigin, ...]:
        if publisher == "elsevier":
            return (self._origins["elsevier"],)
        if publisher == "springer":
            return (self._origins["springer"],)
        if publisher == "wiley":
            return (self._origins["wiley"], self._origins["wiley_cdn"])
        raise ValueError(f"未対応の TDM 出版社: {publisher}")

    def _wait_rate_slot(self, publisher: str) -> None:
        interval = TDM_RATE_INTERVALS.get(publisher, 2.0)
        prev = self._last_at.get(publisher)
        if prev is not None:
            wait = interval - (self._monotonic() - prev)
            if wait > 0:
                self._sleep(wait)
        self._last_at[publisher] = self._monotonic()

    def request(
        self,
        publisher: str,
        url: str,
        *,
        headers: dict[str, str],
    ) -> tuple[bytes, str, str]:
        """(body, content_type, redacted_final_url) を返す。"""
        body, ctype, final_url, _resp_headers = self.request_with_headers(
            publisher, url, headers=headers
        )
        return body, ctype, final_url

    def request_with_headers(
        self,
        publisher: str,
        url: str,
        *,
        headers: dict[str, str],
    ) -> tuple[bytes, str, str, dict[str, str]]:
        """(body, content_type, redacted_final_url, lower_response_headers) を返す。"""
        allowed = self.allowed_for_publisher(publisher)
        matched = _find_matching_origin(url, allowed)
        if matched is None:
            raise fetch.UnsafeURL(f"TDM 許可エンドポイント外の URL: {_core.redact_secret_url(url)}")
        if _core.is_pirate_host(url):
            raise fetch.UnsafeURL(f"海賊版ホストは拒否する: {_core.redact_secret_url(url)}")
        if not matched.is_loopback_mock:
            problem = fetch.url_problem(url)
            if problem:
                raise fetch.UnsafeURL(problem)
        else:
            syntax_prob = _core.check_url_safety(url, resolver=lambda _h: ["93.184.215.14"])
            if syntax_prob:
                raise fetch.UnsafeURL(syntax_prob)

        redirect_handler = _CredentialSafeRedirectHandler(allowed)
        if all(ep.is_loopback_mock for ep in allowed):
            pairs = frozenset((ep.host, ep.port) for ep in allowed)
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({}),
                redirect_handler,
                _MultiLoopbackMockHTTPHandler(pairs),
            )
        else:
            opener = urllib.request.build_opener(
                redirect_handler,
                _TdmPinnedHTTPHandler,
                _TdmPinnedHTTPSHandler,
            )

        self._wait_rate_slot(publisher)
        req_headers = {"User-Agent": "imozuru/3.1", **headers}
        req = urllib.request.Request(_core.ascii_url(url), headers=req_headers)
        with opener.open(req, timeout=TDM_REQUEST_TIMEOUT_SECONDS) as res:
            body = res.read(fetch.MAX_BYTES + 1)
            if len(body) > fetch.MAX_BYTES:
                raise ValueError(f"TDM 応答が {fetch.MAX_BYTES:,} バイトを超えた")
            if isinstance(res.length, int) and res.length > 0:
                raise ValueError("TDM 応答が途中で切断された")
            ctype = res.headers.get("Content-Type", "")
            if fetch._needs_gzip_decode(res.headers, ctype, body):
                body = fetch._decompress_gzip_bounded(body, fetch.MAX_BYTES)
            final_url = _core.redact_secret_url(res.geturl())
            resp_hdrs = {str(k).lower(): str(v) for k, v in res.headers.items()}
            return body, ctype, final_url, resp_hdrs


# ---------------------------------------------------------------------------
# D. 層2A: 専用永続ブラウザセッション（ルート遮断・メタデータ抽出・3分類停止）
# ---------------------------------------------------------------------------

def check_browser_request_route(
    request_url: str,
    *,
    resource_type: str = "document",
    is_navigation: bool = True,
    institution_profile: dict[str, object] | None = None,
    resolver: Callable[[str], list[str]] | None = None,
    host_cache: dict[str, tuple[bool, str]] | None = None,
) -> tuple[bool, str]:
    """ブラウザ内 context.route('**/*', ...) の通信許可判定純関数（仕様 4.3・5.1）。"""
    if not isinstance(request_url, str) or not request_url:
        return False, "empty_url"
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in request_url):
        return False, "control_char_in_url"
    try:
        parts = urllib.parse.urlsplit(request_url)
        port = parts.port
    except ValueError:
        return False, "malformed_url"
    if port is not None and (port <= 0 or port > 65535):
        return False, "invalid_port"

    scheme = parts.scheme.lower()
    if scheme == "data":
        # ナビゲーションでないインライン画像・フォント描画のみ許可する（仕様 4.3）。
        if (
            not is_navigation
            and resource_type in ("image", "font", "media")
            and request_url.lower().startswith(("data:image/", "data:font/"))
        ):
            return True, "inline_data_asset"
        return False, "blocked_data_scheme"

    if scheme not in ("http", "https"):
        return False, f"blocked_scheme:{scheme or 'none'}"

    host = parts.hostname
    if not host or "@" in parts.netloc or "%" in parts.netloc:
        return False, "invalid_authority"
    try:
        ascii_h = _core.ascii_host(host).lower().rstrip(".")
    except ValueError:
        return False, "invalid_hostname"

    if _core.is_pirate_host(ascii_h):
        return False, "pirate_host_blocked"

    if is_navigation or resource_type == "fetch":
        url_doi = fetch.extract_doi(request_url) or _core.doi_from_url(request_url)
        block_status, _plat, _warns, _reason = _evaluate_target_policy(
            doi=url_doi,
            url=request_url,
            institution_profile=institution_profile,
        )
        if block_status == "manual_only":
            return False, "manual_only_blocked"
        if block_status == "not_at_institution":
            return False, "not_at_institution_blocked"

    if host_cache is not None and ascii_h in host_cache:
        return host_cache[ascii_h]

    if os.environ.get("IMOZURU_ALLOW_PRIVATE") == "1":
        verdict = (True, "ok_private_allowed")
        if host_cache is not None:
            host_cache[ascii_h] = verdict
        return verdict

    # IP リテラルはモック resolver の返却値に左右されないよう名前解決の前に直接検証する。
    try:
        ipaddress.ip_address(ascii_h.split("%", 1)[0])
    except ValueError:
        pass
    else:
        hit = _core.check_resolved_ips(ascii_h, [ascii_h], allow_private=False)
        verdict = (False, f"blocked_ip:{hit[0]}") if hit is not None else (True, "ok")
        if host_cache is not None:
            host_cache[ascii_h] = verdict
        return verdict

    resolve_fn = fetch.resolve if resolver is None else resolver
    try:
        addrs = list(resolve_fn(ascii_h))
    except (OSError, UnicodeError, ValueError):
        return False, "dns_resolution_failed"
    if not addrs:
        return False, "dns_empty"

    hit = _core.check_resolved_ips(ascii_h, addrs, allow_private=False)
    if hit is not None:
        verdict = (False, f"blocked_ip:{hit[0]}")
    else:
        verdict = (True, "ok")
    if host_cache is not None:
        host_cache[ascii_h] = verdict
    return verdict


def pdf_url_kind(url: str) -> str | None:
    """URL の形から PDF 候補らしい経路かどうかを判定し、種別名を返します。該当しなければ None です。

    出版社ごとの一般形（DOI 配下の pdf / epdf / pdfdirect、content/pdf、stamp 系、
    article-pdf、末尾 .pdf）を系統横断で拾います。クエリ文字列やフラグメントが付いても
    パス側で判定します。ここで候補になっても、保存前には必ずマジックバイトで検証します。
    """
    if not isinstance(url, str) or not url.strip():
        return None
    try:
        parts = urllib.parse.urlsplit(url.strip())
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https", ""):
        return None
    path = urllib.parse.unquote(parts.path or "").lower()
    query = (parts.query or "").lower()
    if path.endswith(".pdf"):
        return "pdf_suffix"
    if "/doi/pdf/" in path or path.endswith("/doi/pdf"):
        return "doi_pdf"
    if "/doi/epdf/" in path or path.endswith("/doi/epdf"):
        return "doi_epdf"
    if "/doi/pdfdirect/" in path or "/pdfdirect/" in path:
        return "pdfdirect"
    if "/content/pdf/" in path:
        return "content_pdf"
    if "/article-pdf/" in path:
        return "article_pdf"
    if "pdfft" in path:
        return "pdfft"
    # IEEE Xplore の stamp 系（/stamp/stamp.jsp?arnumber=...、/stampPDF/getPDF.jsp?...）です。
    if "/stamp/stamp.jsp" in path or "/stamppdf/getpdf.jsp" in path or "/stamp/getpdf" in path:
        return "stamp_pdf"
    if path.endswith(("/pdf", "/full-pdf", "/download-pdf")):
        return "pdf_path_tail"
    # クエリで形式を指定する一般形です。値が pdf の場合だけを候補にします。
    for key, value in urllib.parse.parse_qsl(query, keep_blank_values=True):
        if key in ("format", "type", "download", "filetype") and value in ("pdf", "application/pdf"):
            return "pdf_query_format"
    return None


def looks_like_pdf_response(content_type: str, url: str) -> bool:
    """Content-Type と URL の形から、応答本文を PDF として確かめる価値があるかを判定します。

    最終判定はマジックバイトで行います。ここは「HTML として描画する前にバイト列を見るか」の
    入口判定であり、octet-stream 単独では候補にしません（URL の形と組み合わせた場合のみ）。
    """
    ctype = (content_type or "").split(";", 1)[0].strip().lower()
    if ctype in ("application/pdf", "application/x-pdf", "application/acrobat"):
        return True
    kind = pdf_url_kind(url)
    if kind is None:
        return False
    # 直接 PDF を返す形の URL は、Content-Type が誤っていてもバイト列で確かめます。
    # ePDF ビューアのように HTML 表示が正規の形では、描画後の DOM を優先します。
    if kind in ("pdf_suffix", "stamp_pdf", "content_pdf", "pdfdirect", "article_pdf", "pdfft"):
        return True
    return ctype not in ("text/html", "application/xhtml+xml")


def is_pdf_payload(data: bytes) -> bool:
    """バイト列が PDF マジックバイトで始まるかどうかを返します。HTML エラーページの誤保存を防ぎます。"""
    return isinstance(data, (bytes, bytearray)) and bytes(data[:5]) == b"%PDF-"


class _AcademicMetaHTMLParser(HTMLParser):
    """着地 HTML から Highwire Press citation_*・Dublin Core・JSON-LD・正規 PDF リンクを抽出する。"""

    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.meta_multi: dict[str, list[str]] = {}
        self.jsonld_blocks: list[str] = []
        self.title_parts: list[str] = []
        self.pdf_links: list[str] = []
        self.pdfft_links: list[str] = []
        self.has_password_input = False
        self.iframe_srcs: list[str] = []
        self.form_actions: list[str] = []
        self._in_title = False
        self._in_jsonld = False
        self._cur_jsonld: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs if k}
        if t == "meta":
            key = (attr_map.get("name") or attr_map.get("property") or "").strip().lower()
            content = attr_map.get("content", "").strip()
            if key and content:
                self.meta_multi.setdefault(key, []).append(content)
        elif t == "title":
            self._in_title = True
        elif t == "script":
            stype = attr_map.get("type", "").lower()
            if "ld+json" in stype:
                self._in_jsonld = True
                self._cur_jsonld = []
        elif t == "input":
            if attr_map.get("type", "").strip().lower() == "password":
                self.has_password_input = True
        elif t == "iframe":
            src = attr_map.get("src", "").strip()
            if src:
                self.iframe_srcs.append(src)
                # PDF ビューアを iframe で埋め込む出版社では、src 自体が PDF 候補になります。
                self._note_pdf_link(src)
        elif t == "form":
            action = attr_map.get("action", "").strip()
            if action:
                self.form_actions.append(action)
        elif t == "link":
            # <link rel="alternate" type="application/pdf" href="..."> の一般形です。
            href = attr_map.get("href", "").strip()
            if href and "pdf" in attr_map.get("type", "").lower():
                self._note_pdf_link(href, force=True)
        elif t in ("embed", "object"):
            src = (attr_map.get("src") or attr_map.get("data") or "").strip()
            if src and ("pdf" in attr_map.get("type", "").lower() or pdf_url_kind(src) is not None):
                self._note_pdf_link(src, force=True)
        elif t == "a":
            href = attr_map.get("href", "").strip()
            if not href or href.startswith(("#", "javascript:", "mailto:")):
                return
            try:
                full = urllib.parse.urljoin(self.base_url, href)
            except ValueError:
                return
            low_full = full.lower()
            if "pdfft" in low_full or "/science/article/pii/" in low_full and "pdf" in low_full:
                if full not in self.pdfft_links:
                    self.pdfft_links.append(full)
            label_hint = " ".join(
                attr_map.get(k, "")
                for k in ("data-track-action", "class", "id", "aria-label", "title", "rel")
            ).lower()
            if pdf_url_kind(full) is not None or "pdf" in label_hint:
                if full not in self.pdf_links:
                    self.pdf_links.append(full)

    def _note_pdf_link(self, raw_url: str, *, force: bool = False) -> None:
        """相対 URL を絶対化して PDF 候補に加えます。重複と不正な形は捨てます。"""
        raw = raw_url.strip()
        if not raw or raw.startswith(("#", "javascript:", "mailto:", "data:")):
            return
        try:
            full = urllib.parse.urljoin(self.base_url, raw)
        except ValueError:
            return
        if not force and pdf_url_kind(full) is None:
            return
        if "pdfft" in full.lower() and full not in self.pdfft_links:
            self.pdfft_links.append(full)
        if full not in self.pdf_links:
            self.pdf_links.append(full)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "title":
            self._in_title = False
        elif t == "script" and self._in_jsonld:
            self._in_jsonld = False
            block = "".join(self._cur_jsonld).strip()
            if block:
                self.jsonld_blocks.append(block)
            self._cur_jsonld = []

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)
        elif self._in_jsonld:
            self._cur_jsonld.append(data)


def _split_author(raw_name: str) -> dict[str, str] | None:
    cleaned = sanitize_text(raw_name)
    if not cleaned:
        return None
    if "," in cleaned:
        fam, _, giv = cleaned.partition(",")
        fam_c = fam.strip()
        return {"family": fam_c, "given": giv.strip()} if fam_c else None
    parts = cleaned.split()
    if len(parts) == 1:
        return {"family": parts[0], "given": ""}
    if all(not p.isascii() for p in parts):
        return {"family": parts[0], "given": " ".join(parts[1:])}
    return {"family": parts[-1], "given": " ".join(parts[:-1])}


def _normalize_date_for_fetch(raw_date: str | None) -> tuple[int | None, str | None]:
    cleaned = sanitize_text(raw_date)
    if not cleaned:
        return None, None
    m = re.match(r"^([0-9]{4})(?:[-/.]([0-9]{1,2})(?:[-/.]([0-9]{1,2}))?)?", cleaned)
    if not m:
        return None, None
    y_str, mo_str, da_str = m.group(1), m.group(2), m.group(3)
    year = int(y_str)
    if not (1000 <= year <= 9999):
        return None, None
    cands: list[str] = []
    if mo_str and da_str:
        cands.append(f"{y_str}-{int(mo_str):02d}-{int(da_str):02d}")
    if mo_str:
        cands.append(f"{y_str}-{int(mo_str):02d}")
    cands.append(y_str)
    for c in cands:
        try:
            return year, fetch.check_published(c)
        except ValueError:
            continue
    return year, str(year)


def _iter_jsonld_articles(raw_json: object) -> list[dict[str, object]]:
    found: list[dict[str, object]] = []
    article_types = {"scholarlyarticle", "article", "medicalscholarlyarticle", "techarticle", "preprint"}

    def walk(node: object) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
            return
        if not isinstance(node, dict):
            return
        raw_type = node.get("@type")
        types = [raw_type] if isinstance(raw_type, str) else (raw_type if isinstance(raw_type, list) else [])
        if any(isinstance(t, str) and t.lower() in article_types for t in types):
            found.append(node)
        if "@graph" in node:
            walk(node["@graph"])

    walk(raw_json)
    return found


def extract_academic_metadata(html_text: str, page_url: str) -> dict[str, object]:
    """HTML から Highwire Press citation_*・Dublin Core・JSON-LD (ScholarlyArticle) を抽出する（仕様 4.3）。"""
    parser = _AcademicMetaHTMLParser(page_url)
    try:
        parser.feed(html_text)
        parser.close()
    except (ValueError, AssertionError):
        pass

    mm = parser.meta_multi

    def first(*keys: str) -> str:
        for k in keys:
            vals = mm.get(k.lower())
            if vals:
                for v in vals:
                    cleaned = sanitize_text(html.unescape(v))
                    if cleaned:
                        return cleaned
        return ""

    dois: list[str] = []
    for key in ("citation_doi", "prism.doi", "dc.identifier", "dc.identifier.doi", "bepress_citation_doi"):
        for raw_val in mm.get(key, []):
            nd = fetch.normalize_doi(sanitize_text(raw_val))
            if nd and nd not in dois:
                dois.append(nd)
    url_doi = fetch.extract_doi(page_url)
    if url_doi and url_doi not in dois:
        dois.append(url_doi)

    title = first("citation_title", "dc.title", "og:title")
    venue = first("citation_journal_title", "prism.publicationname", "dc.source")
    volume = first("citation_volume", "prism.volume")
    issue = first("citation_issue", "prism.number")
    first_page = first("citation_firstpage", "prism.startingpage")
    last_page = first("citation_lastpage", "prism.endingpage")
    raw_date = first(
        "citation_publication_date",
        "citation_online_date",
        "citation_date",
        "prism.publicationdate",
        "dc.date",
    )
    abstract = first("citation_abstract", "dc.description", "description")

    authors: list[dict[str, str]] = []
    author_raw_list = mm.get("citation_author") or mm.get("dc.creator") or []
    for raw_au in author_raw_list:
        parsed_au = _split_author(html.unescape(raw_au))
        if parsed_au:
            authors.append(parsed_au)

    citation_pdf_urls: list[str] = []
    for meta_key in ("citation_pdf_url", "bepress_citation_pdf_url", "pdf_url"):
        for raw_pdf in mm.get(meta_key, []):
            cleaned_pdf = sanitize_text(raw_pdf)
            if cleaned_pdf:
                full_pdf = urllib.parse.urljoin(page_url, cleaned_pdf)
                if full_pdf not in citation_pdf_urls:
                    citation_pdf_urls.append(full_pdf)

    for block in parser.jsonld_blocks:
        try:
            parsed_ld = json.loads(block)
        except ValueError:
            continue
        for art in _iter_jsonld_articles(parsed_ld):
            for id_field in ("doi", "sameAs", "@id", "url"):
                val = art.get(id_field)
                candidates_id = val if isinstance(val, list) else [val]
                for cid in candidates_id:
                    if isinstance(cid, str):
                        nd = fetch.normalize_doi(cid) or fetch.extract_doi(cid) or ""
                        if nd and nd not in dois:
                            dois.append(nd)
            ident = art.get("identifier")
            ident_list = ident if isinstance(ident, list) else [ident]
            for id_obj in ident_list:
                if isinstance(id_obj, dict):
                    nd = fetch.normalize_doi(str(id_obj.get("value") or ""))
                    if nd and nd not in dois:
                        dois.append(nd)
                elif isinstance(id_obj, str):
                    nd = fetch.normalize_doi(id_obj)
                    if nd and nd not in dois:
                        dois.append(nd)

            if not title:
                title = sanitize_text(art.get("headline") or art.get("name"))
            if not raw_date:
                raw_date = sanitize_text(art.get("datePublished"))
            if not abstract:
                abstract = sanitize_text(art.get("abstract") or art.get("description"))
            is_part = art.get("isPartOf")
            if isinstance(is_part, dict):
                if not venue:
                    venue = sanitize_text(is_part.get("name"))
                if not volume:
                    volume = sanitize_text(is_part.get("volumeNumber"))
                if not issue:
                    issue = sanitize_text(is_part.get("issueNumber"))
            if not volume:
                volume = sanitize_text(art.get("volumeNumber"))
            if not issue:
                issue = sanitize_text(art.get("issueNumber"))
            if not first_page:
                first_page = sanitize_text(art.get("pageStart"))
            if not last_page:
                last_page = sanitize_text(art.get("pageEnd"))
            if not first_page and art.get("pagination"):
                first_page = sanitize_text(art.get("pagination"))

            if not authors:
                ld_authors = art.get("author")
                au_list = ld_authors if isinstance(ld_authors, list) else ([ld_authors] if ld_authors else [])
                for au_item in au_list:
                    if isinstance(au_item, dict):
                        fam = sanitize_text(au_item.get("familyName"))
                        giv = sanitize_text(au_item.get("givenName"))
                        if fam:
                            authors.append({"family": fam, "given": giv})
                        else:
                            sp = _split_author(str(au_item.get("name") or ""))
                            if sp:
                                authors.append(sp)
                    elif isinstance(au_item, str):
                        sp = _split_author(au_item)
                        if sp:
                            authors.append(sp)

    # メタ抄録から平文タグ残骸を除去する。
    if "<" in abstract and ">" in abstract:
        abstract = sanitize_text(html.unescape(re.sub(r"<[^>]+>", " ", abstract)))

    pages: str | None = None
    if first_page and last_page and first_page != last_page:
        pages = f"{first_page}-{last_page}"
    elif first_page or last_page:
        pages = first_page or last_page

    year, published = _normalize_date_for_fetch(raw_date)
    page_title = sanitize_text("".join(parser.title_parts))

    return {
        "doi": dois[0] if dois else None,
        "dois": dois,
        "title": title or None,
        "page_title": page_title or None,
        "authors": authors,
        "venue": venue or None,
        "volume": volume or None,
        "issue": issue or None,
        "pages": pages,
        "year": year,
        "published": published,
        "abstract": abstract or None,
        "citation_pdf_urls": citation_pdf_urls,
        "pdfft_links": list(parser.pdfft_links),
        "pdf_links": list(parser.pdf_links),
        "has_password_input": parser.has_password_input,
        "iframe_srcs": list(parser.iframe_srcs),
        "form_actions": list(parser.form_actions),
    }


def _is_idp_or_sso_url(url: str, html_low: str, has_password_input: bool) -> bool:
    try:
        parts = urllib.parse.urlsplit(url)
        host = (parts.hostname or "").lower().rstrip(".")
        path = parts.path.lower()
    except ValueError:
        return False
    if not host:
        return False
    if any(tok in host for tok in _IDP_HOST_TOKENS):
        return True
    if any(host.startswith(pref) or f".{pref}" in host for pref in _IDP_HOST_PREFIXES):
        return True
    if any(marker in path for marker in _IDP_PATH_MARKERS):
        return True
    if has_password_input and any(marker in html_low for marker in _SSO_FORM_MARKERS):
        return True
    return False


def classify_browser_barrier(
    final_url: str,
    html_text: str,
    meta: dict[str, object],
) -> tuple[str | None, str]:
    """着地ページまたは非 PDF 応答を challenge_detected / session_expired / not_entitled に分類する（仕様 4.3）。"""
    url_low = final_url.lower()
    head_low = html_text[:32768].lower()
    iframes_low = " ".join(str(x).lower() for x in (meta.get("iframe_srcs") or []))  # type: ignore[union-attr]

    if any(m in url_low for m in _CHALLENGE_URL_MARKERS):
        return "challenge_detected", "Cloudflare 等のボット検証 URL を検出した"
    hit_chl = next(
        (m for m in _CHALLENGE_HTML_MARKERS if m in head_low or m in iframes_low),
        None,
    )
    if hit_chl and len(html_text) < fetch.MIN_TEXT_CHARS * 6:
        return "challenge_detected", f"CAPTCHA / ボット確認画面を検出した（{hit_chl}）"

    if _is_idp_or_sso_url(final_url, head_low, bool(meta.get("has_password_input"))):
        idp_host = urllib.parse.urlsplit(final_url).hostname or "idp"
        return "session_expired", f"機関 SSO / IdP ログイン画面に留まっている（{idp_host}）"

    # 出版社自身のログイン画面です。パスワード欄があり、送信先や題名がログインを示す場合だけを
    # ログイン画面とみなします（本文ページのヘッダーにあるログインモーダル単独では判定しません）。
    if meta.get("has_password_input"):
        form_actions_low = " ".join(str(x).lower() for x in (meta.get("form_actions") or []))  # type: ignore[union-attr]
        page_title_low = str(meta.get("page_title") or "").lower()
        title_is_login = any(
            tok in page_title_low for tok in ("sign in", "log in", "login", "ログイン")
        )
        form_is_login = any(
            tok in form_actions_low for tok in ("login", "signin", "sign-in", "auth")
        )
        if title_is_login or (
            form_is_login and (not meta.get("doi") or len(html_text) < fetch.MIN_TEXT_CHARS * 2)
        ):
            return "session_expired", "出版社ログイン画面に留まっている（パスワード欄とログイン送信先を検出）"

    hit_login = next((m for m in _LOGIN_REQUIRED_MARKERS if m in head_low), None)
    if hit_login:
        # PDF 導線がある着地ページでは、隠れた案内文の可能性を残して PDF 試行自体は止めません。
        # パスワード欄がある、ページが短い、PDF 導線が無い場合はログイン切れとして即時停止します。
        has_pdf_lead = bool(meta.get("citation_pdf_urls") or meta.get("pdf_links") or meta.get("pdfft_links"))
        if meta.get("has_password_input") or not has_pdf_lead or len(html_text) < fetch.MIN_TEXT_CHARS * 2:
            return "session_expired", f"ログインしなければ本文を読めない画面を検出した（{hit_login}）"
        return "not_entitled", f"ログイン案内を含む画面を検出した（{hit_login}）"

    hit_denied = next((m for m in _ACCESS_DENIED_MARKERS if m in head_low), None)
    if hit_denied:
        return "not_entitled", f"アクセス拒否・購読必須の画面を検出した（{hit_denied}）"

    hit_buy = next((m for m in _PURCHASE_MARKERS if m in head_low), None)
    if hit_buy:
        return "not_entitled", f"未購読・購入案内画面を検出した（{hit_buy}）"

    return None, ""


# 本文セクションの見出しとして数える語です。抄録だけのページと本文ページを分ける最低限の手がかりです。
_FULLTEXT_HEADING_MARKERS = (
    "introduction",
    "background",
    "methods",
    "materials and methods",
    "methodology",
    "results",
    "discussion",
    "conclusion",
    "conclusions",
    "references",
    "acknowledg",
    "序論",
    "はじめに",
    "方法",
    "結果",
    "考察",
    "結論",
    "おわりに",
    "参考文献",
    "謝辞",
)


class _FulltextProbeHTMLParser(HTMLParser):
    """本文らしい構造（見出し・段落・表示文字数）だけを数える軽量パーサーです。"""

    _SKIP_TAGS = frozenset({"script", "style", "noscript", "template", "svg", "nav", "header", "footer", "form", "aside"})
    _HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.headings: list[str] = []
        self.paragraph_count = 0
        self.paragraph_chars = 0
        self.visible_chars = 0
        self._skip_depth = 0
        self._heading_parts: list[str] | None = None
        self._paragraph_parts: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if t in self._HEADING_TAGS:
            self._heading_parts = []
        elif t == "p":
            self._paragraph_parts = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth:
            return
        if t in self._HEADING_TAGS and self._heading_parts is not None:
            text = " ".join("".join(self._heading_parts).split()).strip()
            if text:
                self.headings.append(text)
            self._heading_parts = None
        elif t == "p" and self._paragraph_parts is not None:
            text = " ".join("".join(self._paragraph_parts).split()).strip()
            if len(text) >= 40:
                self.paragraph_count += 1
                self.paragraph_chars += len(text)
            self._paragraph_parts = None

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        text = " ".join(data.split())
        if not text:
            return
        self.visible_chars += len(text)
        if self._heading_parts is not None:
            self._heading_parts.append(data)
        if self._paragraph_parts is not None:
            self._paragraph_parts.append(data)


def assess_html_fulltext(
    html_text: str,
    meta: dict[str, object] | None = None,
) -> tuple[bool, str, dict[str, object]]:
    """着地 HTML が抄録のみではなく本文を含むかを保守的に判定します。

    戻り値は (本文とみなすか, 理由, 統計) です。本文とみなすには、表示文字数・段落量が
    抄録の規模を明確に超え、本文セクション見出しが複数あることを求めます。
    疑わしい場合は False（取得失敗）に倒し、抄録を本文として保存しません。
    """
    parser = _FulltextProbeHTMLParser()
    try:
        parser.feed(html_text or "")
        parser.close()
    except (ValueError, AssertionError, RecursionError):
        pass
    headings_low = [h.lower() for h in parser.headings]
    section_hits = sorted({
        marker
        for marker in _FULLTEXT_HEADING_MARKERS
        if any(marker in heading for heading in headings_low)
    })
    abstract_len = len(str((meta or {}).get("abstract") or ""))
    stats: dict[str, object] = {
        "visible_chars": parser.visible_chars,
        "paragraph_count": parser.paragraph_count,
        "paragraph_chars": parser.paragraph_chars,
        "section_hits": section_hits,
        "abstract_chars": abstract_len,
    }
    # 和文中心の本文は同じ内容でも文字数が少なくなるため、下限を下げます。
    mostly_cjk = fetch.mostly_cjk(html_text[:20000]) if html_text else False
    min_visible = 3000 if mostly_cjk else 6000
    min_paragraph_chars = 2000 if mostly_cjk else 4000
    if parser.visible_chars < min_visible:
        return False, f"表示文字数が本文の下限に届かない（{parser.visible_chars}文字）", stats
    if parser.paragraph_count < 6 or parser.paragraph_chars < min_paragraph_chars:
        return (
            False,
            f"本文段落が不足している（段落{parser.paragraph_count}件・{parser.paragraph_chars}文字）",
            stats,
        )
    if len(section_hits) < 2:
        return False, "本文セクション見出しが2つ以上確認できない（抄録のみの可能性）", stats
    core_hits = [
        marker for marker in section_hits
        if marker in ("methods", "materials and methods", "methodology", "results",
                      "discussion", "conclusion", "conclusions", "方法", "結果", "考察", "結論")
    ]
    if not core_hits:
        return False, "方法・結果・考察・結論のいずれの見出しも確認できない（抄録のみの可能性）", stats
    if abstract_len and parser.paragraph_chars < abstract_len * 2:
        return False, "段落量が抄録の規模を超えていない（抄録のみの可能性）", stats
    return True, f"本文セクション（{'・'.join(section_hits[:4])}）と段落量を確認した", stats


def _allowed_pdf_candidate_host(pdf_url: str, page_url: str, doi: str | None) -> bool:
    """PDF 候補 URL が着地ページと同一ドメイン群または同じ正規出版社の配信先か確認する。"""
    try:
        pdf_host = (urllib.parse.urlsplit(pdf_url).hostname or "").lower().rstrip(".")
        page_host = (urllib.parse.urlsplit(page_url).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    if not pdf_host or _core.is_pirate_host(pdf_host):
        return False
    if pdf_host == page_host or pdf_host.endswith("." + page_host) or page_host.endswith("." + pdf_host):
        return True
    pub_page = _core.publisher_hint(doi, page_url)
    pub_pdf = _core.publisher_hint(None, pdf_url)
    if pub_page is not None and pub_pdf == pub_page:
        return True
    # Elsevier ScienceDirect の正規 PDF 配信 CDN（pdf.sciencedirectassets.com）を許容する。
    if pub_page == "elsevier" and pdf_host.endswith(".sciencedirectassets.com"):
        return True
    if pub_page == "springer_nature" and pdf_host.endswith((".springer.com", ".nature.com", ".springernature.com")):
        return True
    return False


def classify_candidate_pdf_urls(
    page_url: str,
    doi: str | None,
    meta: dict[str, object],
) -> list[tuple[str, str]]:
    """① citation_pdf_url → ② 出版社正規 PDF パス → ③ pdfft → ④ 汎用 pdf_links の順で (url, kind) を返す。"""
    ordered: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(raw_u: str, kind: str) -> None:
        u = raw_u.strip()
        if not u or u in seen:
            return
        if not _allowed_pdf_candidate_host(u, page_url, doi):
            return
        seen.add(u)
        ordered.append((u, kind))

    for u in meta.get("citation_pdf_urls") or []:  # type: ignore[union-attr]
        if isinstance(u, str):
            add(u, "citation_pdf_url")

    try:
        parts = urllib.parse.urlsplit(page_url)
        host = (parts.hostname or "").lower().rstrip(".")
        scheme = parts.scheme.lower() if parts.scheme.lower() in ("http", "https") else "https"
    except ValueError:
        host, scheme, parts = "", "https", urllib.parse.urlsplit("")

    norm_doi = fetch.normalize_doi(doi or "")
    quoted_doi = urllib.parse.quote(norm_doi, safe="/") if norm_doi else ""

    # 出版社正規 PDF パスの一般形です。manual-only 系統は呼び出し側で先に拒否されるため、
    # ここに経路を足しても分類強制は弱まりません。
    if host == "link.springer.com" and quoted_doi:
        add(f"{scheme}://{host}/content/pdf/{quoted_doi}.pdf", "publisher_rule")
    elif host in ("www.nature.com", "nature.com"):
        m = re.match(r"^(/articles/[A-Za-z0-9._-]+?)(?:\.pdf)?/?$", parts.path)
        if m:
            add(f"{scheme}://{host}{m.group(1)}.pdf", "publisher_rule")
    elif host == "onlinelibrary.wiley.com" and quoted_doi:
        add(f"{scheme}://{host}/doi/pdfdirect/{quoted_doi}?download=true", "publisher_rule")
        add(f"{scheme}://{host}/doi/pdf/{quoted_doi}", "publisher_rule")
    elif host == "dl.acm.org" and quoted_doi:
        add(f"{scheme}://{host}/doi/pdf/{quoted_doi}", "publisher_rule")
    elif host == "ieeexplore.ieee.org":
        # 着地 URL の /document/<番号> から stamp 経路を組み立てます。番号が読めない場合は作りません。
        m_doc = re.match(r"^/document/([0-9]+)/?$", parts.path)
        if m_doc:
            add(f"{scheme}://{host}/stamp/stamp.jsp?tp=&arnumber={m_doc.group(1)}", "publisher_rule")
    elif host == "journals.sagepub.com" and quoted_doi:
        add(f"{scheme}://{host}/doi/pdf/{quoted_doi}", "publisher_rule")
    elif host in ("www.jstor.org", "jstor.org"):
        m_stable = re.match(r"^/stable/([0-9]+)/?$", parts.path)
        if m_stable:
            add(f"{scheme}://{host}/stable/pdf/{m_stable.group(1)}.pdf", "publisher_rule")
    elif host in ("www.sciencedirect.com", "sciencedirect.com"):
        for u in meta.get("pdfft_links") or []:  # type: ignore[union-attr]
            if isinstance(u, str):
                add(u, "pdfft_link")

    # 着地 URL 自体が PDF 経路の形をしている場合は、それ自体も候補に含めます。
    if pdf_url_kind(page_url) is not None:
        add(page_url, "publisher_rule")

    for u in meta.get("pdfft_links") or []:  # type: ignore[union-attr]
        if isinstance(u, str):
            add(u, "pdfft_link")
    for u in meta.get("pdf_links") or []:  # type: ignore[union-attr]
        if isinstance(u, str):
            add(u, "generic_pdf_link")

    return ordered


def build_candidate_pdf_urls(
    page_url: str,
    doi: str | None,
    meta: dict[str, object],
) -> list[str]:
    """① citation_pdf_url → ② 出版社正規 PDF パス の順で検証済み候補 URL 列を返す（仕様 4.3）。"""
    return [u for u, _kind in classify_candidate_pdf_urls(page_url, doi, meta)]


class BrowserSessionDriver:
    """ブラウザセッション連携の抽象境界（本番は Playwright 遅延実装、単体試験ではモック注入可能、TEST-10-A7）。"""

    def start(self, profile_dir: Path, *, headless: bool = True) -> None:
        """専用プロファイルを開いてセッションを開始する。"""

    def close(self) -> None:
        """開いているブラウザコンテキストを閉じる。"""

    def open_article(self, url: str) -> BrowserPageResult:
        """対象 URL を開いて着地後の HTML と最終 URL を返す。"""
        raise NotImplementedError

    def fetch_pdf(self, pdf_url: str, *, referer: str = "") -> BrowserPdfResult:
        """同一セッションの Cookie を引き継いで PDF URL からバイト列を取得する。"""
        raise NotImplementedError

    def interactive_login(self, url: str, profile_dir: Path) -> None:
        """可視ブラウザ（headed）を起動し、ユーザーがログインしてウィンドウを閉じるまで待機する。"""
        raise NotImplementedError

    def __enter__(self) -> BrowserSessionDriver:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def _detect_preferred_browser_channel() -> str | None:
    """手元の Chrome / Edge があればボット誤検知を避けるため優先チャンネル名を返す（仕様 4.2）。"""
    env_ch = os.environ.get("IMOZURU_BROWSER_CHANNEL", "").strip().lower()
    if env_ch in ("chrome", "msedge"):
        return env_ch
    if sys.platform == "darwin":
        if Path("/Applications/Google Chrome.app").is_dir():
            return "chrome"
        if Path("/Applications/Microsoft Edge.app").is_dir():
            return "msedge"
        return None
    if os.name == "nt":
        prog_roots = [
            os.environ.get("PROGRAMFILES", ""),
            os.environ.get("PROGRAMFILES(X86)", ""),
            os.environ.get("LOCALAPPDATA", ""),
        ]
        for root in prog_roots:
            if root and (Path(root) / "Google/Chrome/Application/chrome.exe").is_file():
                return "chrome"
        for root in prog_roots:
            if root and (Path(root) / "Microsoft/Edge/Application/msedge.exe").is_file():
                return "msedge"
        return None
    for cand in ("google-chrome", "google-chrome-stable"):
        if shutil.which(cand):
            return "chrome"
    if shutil.which("microsoft-edge") or shutil.which("microsoft-edge-stable"):
        return "msedge"
    return None


def build_playwright_launch_kwargs(
    *,
    headless: bool,
    channel: str | None = None,
    extra_args: tuple[str, ...] = (),
) -> dict[str, object]:
    """launch_persistent_context 用の安全な起動引数を組む。--no-sandbox と --remote-debugging-port は絶対に使わない。"""
    for arg in extra_args:
        low = arg.strip().lower()
        if any(low == bad or low.startswith(bad + "=") for bad in _FORBIDDEN_BROWSER_ARGS):
            raise BrowserUnavailableError(
                "forbidden_browser_flag",
                f"セキュリティ境界を壊すブラウザ起動フラグは使用できない: {sanitize_text(arg)}",
            )
    kwargs: dict[str, object] = {
        "headless": headless,
        "chromium_sandbox": True,
        "accept_downloads": True,
        "service_workers": "block",
    }
    if channel:
        kwargs["channel"] = channel
    if extra_args:
        kwargs["args"] = list(extra_args)
    return kwargs


def check_gui_environment_for_login() -> None:
    """Linux / WSL2 / コンテナで DISPLAY も WAYLAND_DISPLAY も無い環境ではタイムアウト前に即停止する（仕様 4.2）。"""
    if sys.platform.startswith("linux"):
        has_x11 = bool(os.environ.get("DISPLAY", "").strip())
        has_wayland = bool(os.environ.get("WAYLAND_DISPLAY", "").strip())
        if not (has_x11 or has_wayland):
            raise BrowserUnavailableError(
                "gui_not_available",
                f"可視ブラウザを起動するための GUI 環境（DISPLAY / WAYLAND_DISPLAY）がありません。{MANUAL_FALLBACK_GUIDANCE}",
            )


def _import_sync_playwright():
    """playwright を関数内で遅延読み込みする。未導入時は終了コード 3 用の例外を投げる。"""
    try:
        from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]
    except ImportError as exc:
        raise BrowserUnavailableError(
            "playwright_not_installed",
            f"playwright パッケージが導入されていません。{MANUAL_FALLBACK_GUIDANCE}",
        ) from exc
    return sync_playwright


def _extract_headers_ci(resp: object) -> dict[str, str]:
    raw_hdrs = getattr(resp, "headers", None)
    out: dict[str, str] = {}
    if isinstance(raw_hdrs, dict):
        for k, v in raw_hdrs.items():
            if isinstance(k, str) and isinstance(v, str):
                out[k.lower()] = v
    return out


def _extract_location_header(resp: object) -> str:
    hdrs = _extract_headers_ci(resp)
    if "location" in hdrs:
        return hdrs["location"]
    hdr_fn = getattr(resp, "header_value", None)
    if callable(hdr_fn):
        val = hdr_fn("location")
        if isinstance(val, str):
            return val
    return ""


class PlaywrightBrowserDriver(BrowserSessionDriver):
    """Playwright launch_persistent_context（Pipe 通信・chromium_sandbox=True 強制）による本番ドライバ。"""

    def __init__(
        self,
        *,
        sync_playwright_factory: Callable[[], object] | None = None,
        institution_profile: dict[str, object] | None = None,
        resolver: Callable[[str], list[str]] | None = None,
        channel: str | None = None,
    ) -> None:
        self._factory = sync_playwright_factory
        self._institution_profile = institution_profile
        self._resolver = resolver
        self._explicit_channel = channel
        self._pw_cm: object | None = None
        self._pw: object | None = None
        self._context: object | None = None

    def _route_interceptor(self, route: object, request: object) -> None:
        url = str(getattr(request, "url", "") or "")
        rtype = str(getattr(request, "resource_type", "other") or "other")
        is_nav_attr = getattr(request, "is_navigation_request", True)
        is_nav = bool(is_nav_attr() if callable(is_nav_attr) else is_nav_attr)
        # DNS 再束縛を防ぐため許可判定をキャッシュせず毎回解決検査する。
        allowed, _reason = check_browser_request_route(
            url,
            resource_type=rtype,
            is_navigation=is_nav,
            institution_profile=self._institution_profile,
            resolver=self._resolver,
            host_cache=None,
        )
        if not allowed:
            route.abort()  # type: ignore[attr-defined]
            return
        if url.lower().startswith("data:") or not callable(getattr(route, "fetch", None)):
            route.continue_()  # type: ignore[attr-defined]
            return
        try:
            resp = route.fetch(max_redirects=0)  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            route.abort()  # type: ignore[attr-defined]
            return
        resp_url = str(getattr(resp, "url", "") or "")
        if resp_url and resp_url != url:
            ok_ru, _ru_reason = check_browser_request_route(
                resp_url,
                resource_type=rtype,
                is_navigation=is_nav,
                institution_profile=self._institution_profile,
                resolver=self._resolver,
                host_cache=None,
            )
            if not ok_ru:
                route.abort()  # type: ignore[attr-defined]
                return
        status = int(getattr(resp, "status", 200))
        if status in (301, 302, 303, 307, 308):
            loc = _extract_location_header(resp)
            if loc:
                if any(ord(c) < 0x20 or ord(c) == 0x7F for c in loc):
                    route.abort()  # type: ignore[attr-defined]
                    return
                next_url = urllib.parse.urljoin(url, loc.strip())
                ok_next, _next_reason = check_browser_request_route(
                    next_url,
                    resource_type=rtype,
                    is_navigation=is_nav,
                    institution_profile=self._institution_profile,
                    resolver=self._resolver,
                    host_cache=None,
                )
                if not ok_next:
                    route.abort()  # type: ignore[attr-defined]
                    return
        if callable(getattr(route, "fulfill", None)):
            route.fulfill(response=resp)  # type: ignore[attr-defined]
        else:
            route.continue_()  # type: ignore[attr-defined]

    def _launch_context(self, profile_dir: Path, *, headless: bool) -> object:
        verify_profile_permissions(profile_dir)
        factory = self._factory if self._factory is not None else _import_sync_playwright()
        self._pw_cm = factory()
        self._pw = self._pw_cm.__enter__()  # type: ignore[attr-defined]
        chromium = getattr(self._pw, "chromium")

        preferred = self._explicit_channel if self._explicit_channel is not None else _detect_preferred_browser_channel()
        channels_to_try: list[str | None] = [preferred] if preferred else [None]
        if preferred is not None and self._explicit_channel is None:
            channels_to_try.append(None)

        last_err: Exception | None = None
        for idx, ch in enumerate(channels_to_try):
            kwargs = build_playwright_launch_kwargs(headless=headless, channel=ch)
            assert kwargs.get("chromium_sandbox") is True
            try:
                ctx = chromium.launch_persistent_context(str(profile_dir), **kwargs)
                if not hasattr(ctx, "route_web_socket"):
                    with contextlib.suppress(Exception):
                        ctx.close()
                    raise BrowserUnavailableError(
                        "websocket_route_unsupported",
                        "Playwright が route_web_socket に未対応のため安全側で停止した。"
                        f"Playwright を更新するか手動保存を利用してください。{MANUAL_FALLBACK_GUIDANCE}",
                    )
                ctx.route("**/*", self._route_interceptor)
                # connect_to_server() も同期 close() も呼ばず終端し、実 Playwright でのデッドロックを防ぎつつ外部接続を遮断する。
                ctx.route_web_socket("**/*", lambda _ws: None)
                self._context = ctx
                return ctx
            except BrowserUnavailableError:
                self.close()
                raise
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                err_low = str(exc).lower()
                # サンドボックス制約起因の失敗では別チャンネルへも再試行せず、--no-sandbox へも絶対フォールバックしない。
                if "sandbox" in err_low or idx == len(channels_to_try) - 1:
                    break

        self.close()
        raise BrowserUnavailableError(
            "sandbox_launch_failed",
            "chromium_sandbox=True で専用ブラウザを起動できませんでした（--no-sandbox へのフォールバックは行いません）: "
            f"{redact_secrets(last_err)}。{MANUAL_FALLBACK_GUIDANCE}",
        ) from last_err

    def start(self, profile_dir: Path, *, headless: bool = True) -> None:
        if self._context is None:
            self._launch_context(profile_dir, headless=headless)

    def close(self) -> None:
        ctx, self._context = self._context, None
        pw_cm, self._pw_cm, self._pw = self._pw_cm, None, None
        if ctx is not None:
            with contextlib.suppress(Exception):
                ctx.close()  # type: ignore[attr-defined]
        if pw_cm is not None:
            with contextlib.suppress(Exception):
                pw_cm.__exit__(None, None, None)  # type: ignore[attr-defined]

    def interactive_login(self, url: str, profile_dir: Path) -> None:
        check_gui_environment_for_login()
        allowed, reason = check_browser_request_route(
            url, resource_type="document", is_navigation=True, resolver=self._resolver
        )
        if not allowed:
            raise AccessPolicyError("unsafe_login_url", f"ログイン先 URL が安全境界を通らない（{reason}）")
        ctx = self._launch_context(profile_dir, headless=False)
        try:
            pages = list(getattr(ctx, "pages", []))
            page = pages[0] if pages else ctx.new_page()  # type: ignore[attr-defined]
            page.goto(url, wait_until="domcontentloaded", timeout=BROWSER_NAV_TIMEOUT_MS * 3)
            page.wait_for_event("close", timeout=0)
        finally:
            self.close()

    def open_article(self, url: str) -> BrowserPageResult:
        if self._context is None:
            raise RuntimeError("ブラウザセッションが未開始")
        allowed, reason = check_browser_request_route(
            url,
            resource_type="document",
            is_navigation=True,
            institution_profile=self._institution_profile,
            resolver=self._resolver,
            host_cache=None,
        )
        if not allowed:
            raise fetch.UnsafeURL(f"ブラウザ遷移先を遮断した（{reason}）: {_core.redact_secret_url(url)}")

        page = self._context.new_page()  # type: ignore[attr-defined]
        try:
            resp = page.goto(url, wait_until="domcontentloaded", timeout=BROWSER_NAV_TIMEOUT_MS)
            with contextlib.suppress(Exception):
                page.wait_for_load_state("networkidle", timeout=BROWSER_NAV_TIMEOUT_MS)
            final_url = str(page.url or url)
            ok_final, final_reason = check_browser_request_route(
                final_url,
                resource_type="document",
                is_navigation=True,
                institution_profile=self._institution_profile,
                resolver=self._resolver,
                host_cache=None,
            )
            if not ok_final:
                raise fetch.UnsafeURL(f"ブラウザ着地先を遮断した（{final_reason}）: {_core.redact_secret_url(final_url)}")
            status_code = int(resp.status) if resp is not None and hasattr(resp, "status") else 200
            headers = resp.headers if resp is not None and hasattr(resp, "headers") else {}
            ctype = str(headers.get("content-type", "text/html")) if isinstance(headers, dict) else "text/html"
            # Content-Type の名乗りだけでは決めず、PDF らしい応答はバイト列のマジックバイトで確かめます。
            # octet-stream で PDF を返す出版社や、.pdf URL で HTML エラーを返す場合の両方に対応します。
            if looks_like_pdf_response(ctype, final_url) and resp is not None and hasattr(resp, "body"):
                raw = resp.body()
                if is_pdf_payload(raw if isinstance(raw, bytes) else b""):
                    return BrowserPageResult(
                        final_url=final_url,
                        status_code=status_code,
                        html="",
                        content_type=ctype,
                        direct_pdf_bytes=bytes(raw),
                    )
                if isinstance(raw, bytes) and raw.strip():
                    # PDF の名乗りで HTML（ログイン・購入案内等）が返った場合は、その本文を
                    # 障壁判定に回せるよう HTML として返します。PDF として保存はしません。
                    return BrowserPageResult(
                        final_url=final_url,
                        status_code=status_code,
                        html=fetch.decode_text(raw[:262144], ctype),
                        content_type=ctype,
                    )
            content = str(page.content() or "")
            return BrowserPageResult(
                final_url=final_url,
                status_code=status_code,
                html=content,
                content_type=ctype,
            )
        finally:
            with contextlib.suppress(Exception):
                page.close()

    def fetch_pdf(self, pdf_url: str, *, referer: str = "") -> BrowserPdfResult:
        if self._context is None:
            raise RuntimeError("ブラウザセッションが未開始")
        req_ctx = getattr(self._context, "request")
        hdrs: dict[str, str] = {"Accept": "application/pdf,*/*"}
        if referer:
            hdrs["Referer"] = referer

        cur_url = pdf_url
        for hop in range(MAX_PDF_REDIRECTS + 1):
            allowed, reason = check_browser_request_route(
                cur_url,
                resource_type="fetch",
                is_navigation=False,
                institution_profile=self._institution_profile,
                resolver=self._resolver,
                host_cache=None,
            )
            if not allowed:
                raise fetch.UnsafeURL(f"PDF 取得先を遮断した（{reason}）: {_core.redact_secret_url(cur_url)}")
            resp = req_ctx.get(
                cur_url,
                headers=dict(hdrs),
                timeout=BROWSER_NAV_TIMEOUT_MS,
                max_redirects=0,
            )
            status = int(getattr(resp, "status", 200))
            resp_url = str(getattr(resp, "url", cur_url) or cur_url)
            if resp_url != cur_url:
                ok_resp, resp_reason = check_browser_request_route(
                    resp_url,
                    resource_type="fetch",
                    is_navigation=False,
                    institution_profile=self._institution_profile,
                    resolver=self._resolver,
                    host_cache=None,
                )
                if not ok_resp:
                    raise fetch.UnsafeURL(f"PDF 応答先を遮断した（{resp_reason}）: {_core.redact_secret_url(resp_url)}")
            if status in (301, 302, 303, 307, 308):
                loc = _extract_location_header(resp)
                if not loc or not loc.strip():
                    raise fetch.UnsafeURL(f"PDF リダイレクトに Location が無い（HTTP {status}）")
                if any(ord(c) < 0x20 or ord(c) == 0x7F for c in loc):
                    raise fetch.UnsafeURL("PDF リダイレクト Location に制御文字が含まれている")
                if hop >= MAX_PDF_REDIRECTS:
                    raise fetch.UnsafeURL(f"PDF リダイレクト回数が上限（{MAX_PDF_REDIRECTS} 回）を超えた")
                next_url = urllib.parse.urljoin(cur_url, loc.strip())
                ok_next, next_reason = check_browser_request_route(
                    next_url,
                    resource_type="fetch",
                    is_navigation=False,
                    institution_profile=self._institution_profile,
                    resolver=self._resolver,
                    host_cache=None,
                )
                if not ok_next:
                    raise fetch.UnsafeURL(f"PDF 転送先を遮断した（{next_reason}）: {_core.redact_secret_url(next_url)}")
                if _url_origin_tuple(cur_url) != _url_origin_tuple(next_url):
                    hdrs = {
                        k: v
                        for k, v in hdrs.items()
                        if k.lower() != "referer" and not _is_credential_header(k)
                    }
                cur_url = next_url
                continue

            final_url = resp_url
            ok_final, final_reason = check_browser_request_route(
                final_url,
                resource_type="fetch",
                is_navigation=False,
                institution_profile=self._institution_profile,
                resolver=self._resolver,
                host_cache=None,
            )
            if not ok_final:
                raise fetch.UnsafeURL(f"PDF 最終 URL を遮断した（{final_reason}）: {_core.redact_secret_url(final_url)}")
            data = bytes(resp.body())
            headers_ci = _extract_headers_ci(resp)
            return BrowserPdfResult(
                final_url=final_url,
                status_code=status,
                data=data,
                content_type=str(headers_ci.get("content-type", "application/pdf")),
            )
        raise fetch.UnsafeURL(f"PDF リダイレクト回数が上限（{MAX_PDF_REDIRECTS} 回）を超えた")


def access_login(
    *,
    url: str = DEFAULT_LOGIN_URL,
    profile: str = "default",
    profile_dir: Path | str | None = None,
    browser_driver: BrowserSessionDriver | None = None,
    institution_profile: dict[str, object] | None = None,
    resolver: Callable[[str], list[str]] | None = None,
) -> dict[str, object]:
    """専用永続プロファイル（0700）を用意して可視ブラウザを起動し、ユーザー自身の SSO ログイン完了を待つ。"""
    clean_url = _reject_no_nul_or_bidi(url.strip() or DEFAULT_LOGIN_URL, "--url")
    check_gui_environment_for_login()
    allowed, reason = check_browser_request_route(
        clean_url, resource_type="document", is_navigation=True, resolver=resolver
    )
    if not allowed:
        raise AccessPolicyError("unsafe_login_url", f"ログイン先 URL が安全境界を通らない（{reason}）")

    real_profile = ensure_secure_profile_dir(profile, profile_dir, create=True)
    driver = browser_driver if browser_driver is not None else PlaywrightBrowserDriver(resolver=resolver)
    driver.interactive_login(clean_url, real_profile)
    return {
        "status": "logged_in",
        "profile": profile,
        "profile_dir": str(real_profile),
        "url": _core.redact_secret_url(clean_url),
    }


# ---------------------------------------------------------------------------
# E. 検証保存パイプライン統合・candidates.jsonl マージ・paywall-queue.json 更新
# ---------------------------------------------------------------------------

_LOG_EPHEMERAL_CDN_SUFFIXES = (
    "amazonaws.com",
    "cloudfront.net",
    "akamaihd.net",
    "fastly.net",
)


def sanitize_resolved_url_for_log(
    url: str | None,
    *,
    institution_profile: dict[str, object] | None = None,
) -> str | None:
    """fetch-log.jsonl 等の resolved_url 用にクエリ・フラグメント・プロキシ/IdP/一時 CDN ホストを除去する。"""
    if not isinstance(url, str) or not url.strip():
        return None
    raw = url.strip()
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in raw):
        return None
    try:
        parts = urllib.parse.urlsplit(raw)
        _ = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not parts.hostname:
        return None
    try:
        ascii_h = _core.ascii_host(parts.hostname).lower().rstrip(".")
    except ValueError:
        return None
    if _core.is_proxy_host(ascii_h, institution_profile=institution_profile) or _is_idp_or_sso_url(raw, "", False):
        return None
    if any(ascii_h == suf or ascii_h.endswith("." + suf) for suf in _LOG_EPHEMERAL_CDN_SUFFIXES):
        return None
    netloc = parts.netloc.rpartition("@")[2] if "@" in parts.netloc else parts.netloc
    return urllib.parse.urlunsplit((scheme, netloc, parts.path, "", ""))


def _safe_canonical_origin(
    doi: str | None,
    url: str,
    *,
    institution_profile: dict[str, object] | None = None,
) -> str:
    """DOI 無しかつプロキシ・機関固有 URL の場合は公開由来 URL にプロキシを出さず「不明」へ畳む。"""
    norm_doi = fetch.normalize_doi(doi or "") or None
    if norm_doi:
        return f"https://doi.org/{norm_doi}"
    if url == _core.UNKNOWN_ORIGIN or _core.is_proxy_host(url, institution_profile=institution_profile):
        return _core.UNKNOWN_ORIGIN
    return _core.redact_logged_url(url, institution_profile=institution_profile)


def _extract_pdf_text_from_bytes(pdf_bytes: bytes) -> str:
    """メモリ上の PDF バイト列を一時ファイル経由で fetch.pdf_to_text() へ通して本文文字列を返す。"""
    try:
        with tempfile.TemporaryDirectory(prefix="imozuru-pdf-chk-") as tmp:
            pdf_path = Path(tmp) / "candidate.pdf"
            pdf_path.write_bytes(pdf_bytes)
            return fetch.pdf_to_text(pdf_path)
    except Exception:  # noqa: BLE001 - 外部抽出器失敗時は空文字として上位で失敗判定へ倒す
        return ""


_DOI_TEXT_CANDIDATE_RE = re.compile(r"(?<![0-9])(10\.\d{4,9}/[^\s\"'<>?#]+)", re.IGNORECASE)


def _has_doi_boundary_match(
    text: str,
    expected_doi: str,
    *,
    allow_whitespace: bool = False,
) -> bool:
    """本文や URL 中に expected_doi が DOI 境界一致で含まれるか検査する。"""
    norm_doi = fetch.normalize_doi(expected_doi)
    if not norm_doi or not text:
        return False
    joiner = r"\s*" if allow_whitespace else ""
    body = joiner.join(re.escape(ch) for ch in norm_doi)
    # 文末句読点・括弧・セミコロン・URL末尾/・終端拡張子(.pdf/.html/.htm/.xml)は通し、
    # サフィックス延長（abc.10, abc.1-s1, abc.1.2, /s1.pdf, .pdf/s1, .pdf-suppl）のみ拒否する。
    pattern = re.compile(
        r"(?<![0-9])"
        + body
        + r"(?!(?:[0-9a-z]|(?!\.(?:pdf|html?|xml)(?![0-9a-z._/-]))[._/-][0-9a-z]))",
        re.IGNORECASE,
    )
    return pattern.search(text) is not None


def _extract_dois_from_text(text: str) -> list[str]:
    """テキスト・URL 中に含まれる正規化 DOI の重複なしリストを返す。"""
    if not text:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for match in _DOI_TEXT_CANDIDATE_RE.finditer(text):
        raw = match.group(1).rstrip(".,;)]/")
        raw = re.sub(r"\.(?:pdf|html?|xml)$", "", raw, flags=re.IGNORECASE).rstrip(".,;)]/")
        norm = fetch.normalize_doi(raw)
        if norm and norm not in seen:
            seen.add(norm)
            found.append(norm)
    return found


def _retain_pdf_binary(real_topic: Path, name: str, payload: bytes) -> bool:
    """抽出に失敗した PDF 本体を inbox/<name>.unverified.pdf に残します。既存ファイルは上書きしません。

    未検証 PDF を sources/ に置くと count_sources() や台帳が保存済みと誤認するため inbox/ へ分離します。
    """
    inbox_dir = real_topic / INBOX_DIR_NAME
    if inbox_dir.is_symlink():
        return False
    try:
        inbox_dir.mkdir(exist_ok=True)
        real_inbox = Path(os.path.realpath(inbox_dir))
    except OSError:
        return False
    if real_inbox.parent != real_topic:
        return False
    dest = real_inbox / f"{name}.unverified.pdf"
    if dest.is_symlink():
        return False
    if dest.exists():
        try:
            return dest.is_file() and dest.read_bytes() == payload
        except OSError:
            return False
    try:
        _core.atomic_write_bytes(dest, payload)
    except OSError:
        return False
    return dest.is_file() and not dest.is_symlink()


def _save_verified_bytes(
    real_topic: Path,
    *,
    name: str,
    target_url: str,
    payload: bytes,
    is_pdf: bool,
    via: str,
    resolved_url: str,
    origin: str | None,
    published: str | None,
    payload_is_html: bool = False,
    institution_profile: dict[str, object] | None = None,
    require_doi: str | None = None,
) -> tuple[bool, str]:
    """<sources_dir>/.imozuru-access-<tmp>/ 経由で fetch.verify_and_save + fetch.record_fetch へ合流する（仕様 1・4.3）。

    PDF は保存前にマジックバイトを検証します。本文抽出に失敗した場合は取得失敗として記録しつつ、
    PDF 本体だけを inbox/<name>.unverified.pdf に残します（壁・プレビューと判定されたものは残しません）。
    payload_is_html の場合は、着地 HTML を fetch.html_to_md() で本文 Markdown に変換してから検証します。
    """
    if not fetch.valid_source_name(name):
        return False, "原文の名前は単一のファイル名にする"
    if len(payload) > fetch.MAX_BYTES:
        return False, f"ファイルが {fetch.MAX_BYTES:,} バイトを超える"
    if is_pdf and not is_pdf_payload(payload):
        return False, "応答が PDF ではない（先頭バイトが %PDF- と不一致）"

    sources_dir = real_topic / SOURCES_DIR_NAME
    if sources_dir.is_symlink():
        raise ValueError("sources が symlink のため保存できない")
    sources_dir.mkdir(parents=True, exist_ok=True)
    if Path(os.path.realpath(sources_dir)).parent != real_topic:
        raise ValueError("sources が topic_dir の外を指している")

    checked_origin = fetch.check_origin(origin) if origin else None
    checked_published: str | None = None
    if published:
        with contextlib.suppress(ValueError):
            checked_published = fetch.check_published(published)

    redacted_target = (
        _core.UNKNOWN_ORIGIN
        if target_url == _core.UNKNOWN_ORIGIN
        or _core.is_proxy_host(target_url, institution_profile=institution_profile)
        else _core.redact_logged_url(target_url, institution_profile=institution_profile)
    )
    sanitized_resolved = sanitize_resolved_url_for_log(
        resolved_url, institution_profile=institution_profile
    )
    safe_html_base = sanitized_resolved or (
        redacted_target if redacted_target != _core.UNKNOWN_ORIGIN else ""
    )
    buf = io.StringIO()
    meta: dict[str, object] = {}
    ocr_note = ""
    extraction_error = ""
    prob_kind: str | None = None
    doi_mismatch_msg = ""

    with tempfile.TemporaryDirectory(prefix=".imozuru-access-", dir=sources_dir) as tmp, \
            contextlib.redirect_stdout(buf):
        work = Path(tmp)
        if is_pdf:
            saved = work / f"{name}.pdf"
            saved.write_bytes(payload)
            meta["pdf_state"] = "binary_saved"
            kept = saved.with_suffix(".txt")
            try:
                text = fetch.pdf_to_text(saved)
                if len(text.strip()) < 200:
                    text, ocr_note = fetch.ocr_if_longer(saved, text)
            except Exception as exc:  # noqa: BLE001
                # 抽出器の例外で取得全体を落とさず、抽出失敗として記録して PDF 本体を残します。
                text = ""
                extraction_error = f"PDF 本文抽出に失敗した（{type(exc).__name__}）"
            if (
                require_doi
                and text.strip()
                and not _has_doi_boundary_match(text, require_doi, allow_whitespace=True)
            ):
                doi_mismatch_msg = (
                    f"pdf_doi_mismatch: 汎用 pdf_links の PDF 本文に要求 DOI（{require_doi}）が含まれない"
                )
                rc = 1
            else:
                prob_kind, _prob_reason = fetch.content_problem(text, is_pdf=True)
                rc = fetch.verify_and_save(
                    name, text, saved, kept, sources_dir, ocr_note, meta=meta
                )
        elif payload_is_html:
            kept = saved = work / f"{name}.md"
            html_text = payload.decode("utf-8", errors="replace")
            try:
                text = fetch.html_to_md(
                    safe_html_base, kept, payload, "text/html; charset=utf-8"
                )
            except Exception as exc:  # noqa: BLE001
                text = ""
                extraction_error = f"HTML 本文変換に失敗した（{type(exc).__name__}）"
                kept.write_text(text, encoding="utf-8", newline=fetch.SOURCE_NEWLINE)
            html_images = None
            with contextlib.suppress(Exception):
                html_images = fetch.inspect_html_images(html_text, safe_html_base)
            rc = fetch.verify_and_save(
                name, text, saved, kept, sources_dir, meta=meta, html_images=html_images
            )
        else:
            text = payload.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
            kept = saved = work / f"{name}.md"
            kept.write_text(text, encoding="utf-8", newline=fetch.SOURCE_NEWLINE)
            rc = fetch.verify_and_save(name, text, saved, kept, sources_dir, meta=meta)

    if doi_mismatch_msg:
        return False, doi_mismatch_msg

    printed = buf.getvalue()
    retained_pdf = False
    if rc != 0 and is_pdf and prob_kind in ("short", "garbled"):
        # 抽出失敗（短すぎる・文字化け）では PDF 本体を inbox/ に残します。壁判定のものは残しません。
        retained_pdf = _retain_pdf_binary(real_topic, name, payload)
    if rc != 0 and (extraction_error or retained_pdf):
        notes = [n for n in (extraction_error, f"PDF本体は inbox/{name}.unverified.pdf に保持" if retained_pdf else "") if n]
        lines = printed.splitlines()
        for idx in range(len(lines) - 1, -1, -1):
            if lines[idx].startswith("FAIL\t"):
                lines[idx] = lines[idx] + "。" + "。".join(notes)
                break
        else:
            lines.append(f"FAIL\t{name}\t" + "。".join(notes))
        printed = "\n".join(lines) + "\n"
    safe_image_urls: list[str] | None = None
    if isinstance(meta.get("image_urls"), list):
        cleaned_imgs = [
            s
            for u in meta["image_urls"]  # type: ignore[union-attr]
            if isinstance(u, str)
            for s in [sanitize_resolved_url_for_log(u, institution_profile=institution_profile)]
            if s
        ]
        if cleaned_imgs:
            safe_image_urls = cleaned_imgs
    fetch.record_fetch(
        sources_dir,
        name,
        redacted_target,
        printed,
        via=via,
        resolved_url=sanitized_resolved,
        origin=checked_origin,
        published=checked_published,
        pdf_state=str(meta["pdf_state"]) if meta.get("pdf_state") else None,
        fail_kind=str(meta["fail_kind"]) if meta.get("fail_kind") else None,
        handoff=str(meta["handoff"]) if meta.get("handoff") else None,
        image_urls=safe_image_urls,
    )
    if rc == 0:
        return True, ""
    fail_lines = [ln for ln in printed.splitlines() if ln.startswith("FAIL\t")]
    reason = fail_lines[-1].split("\t", 2)[2] if fail_lines and len(fail_lines[-1].split("\t", 2)) >= 3 else "検証不合格"
    return False, redact_secrets(reason, institution_profile=institution_profile)


def _read_jsonl_safe(real_topic: Path, filename: str) -> list[dict[str, object]]:
    path = real_topic / filename
    if not path.exists() and not path.is_symlink():
        return []
    if path.is_symlink() or Path(os.path.realpath(path)).parent != real_topic:
        raise ValueError(f"{filename} が symlink または topic_dir 外を指している")
    with io.FileIO(path, "rb") as f:
        data = f.read(MAX_JSONL_BYTES + 1)
    if len(data) > MAX_JSONL_BYTES:
        raise ValueError(f"{filename} が上限サイズを超えている")
    rows: list[dict[str, object]] = []
    for raw in data.split(b"\n"):
        raw = raw.rstrip(b"\r")
        if not raw.strip():
            continue
        with contextlib.suppress(ValueError):
            obj = json.loads(raw.decode("utf-8"))
            if isinstance(obj, dict):
                rows.append(obj)
    return rows


def _already_saved_sets(real_topic: Path) -> tuple[set[str], set[str], dict[str, set[str]]]:
    """fetch-log.jsonl と sources/ の実ファイル存在から保存済み (names, url_keys, name_to_dois) を返す。"""
    sources_dir = real_topic / SOURCES_DIR_NAME
    if sources_dir.is_symlink() or not sources_dir.is_dir():
        return set(), set(), {}
    real_sources = Path(os.path.realpath(sources_dir))
    saved_names: set[str] = set()
    saved_ukeys: set[str] = set()
    saved_name_dois: dict[str, set[str]] = {}
    for entry in _read_jsonl_safe(real_topic, FETCH_LOG_FILE):
        if entry.get("status") != "OK":
            continue
        fname = entry.get("file")
        if not isinstance(fname, str) or not fname or fname != Path(fname).name or fname.startswith("."):
            continue
        fpath = real_sources / fname
        try:
            st = os.lstat(fpath)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode) or Path(os.path.realpath(fpath)).parent != real_sources:
            continue
        nm = entry.get("name")
        row_dois: set[str] = set()
        for key_field in ("url", "origin"):
            u = entry.get(key_field)
            if isinstance(u, str) and u and u != _core.UNKNOWN_ORIGIN:
                uk = _core.normalize_url_key(u)
                if uk:
                    saved_ukeys.add(uk)
                d_ex = fetch.extract_doi(u)
                if d_ex:
                    row_dois.add(d_ex)
        if isinstance(nm, str) and nm:
            saved_names.add(nm)
            if row_dois:
                saved_name_dois.setdefault(nm, set()).update(row_dois)
    return saved_names, saved_ukeys, saved_name_dois


def merge_browser_metadata_into_candidates(
    real_topic: Path,
    *,
    doi: str | None,
    target_url: str,
    expected_name: str,
    meta: dict[str, object],
    now: str,
    institution_profile: dict[str, object] | None = None,
) -> None:
    """着地ページから抽出した正式誌名・巻号・公開日・著者・抄録を candidates.jsonl へ冪等にマージする（仕様 4.3）。"""
    cand_path = real_topic / CANDIDATES_FILE
    lock_path = real_topic / f".{CANDIDATES_FILE}.lock"
    norm_doi = fetch.normalize_doi(doi or str(meta.get("doi") or "")) or None
    canonical_url = _safe_canonical_origin(
        norm_doi, target_url, institution_profile=institution_profile
    )
    target_ukey = "" if canonical_url == _core.UNKNOWN_ORIGIN else _core.normalize_url_key(canonical_url)
    target_wkey = _core.sanitize_work_key(
        _core.doi_key(norm_doi) if norm_doi else (target_ukey or f"url:{expected_name}"),
        norm_doi,
        institution_profile=institution_profile,
    )

    with _core.topic_lock(lock_path):
        if cand_path.is_symlink():
            raise ValueError(f"{CANDIDATES_FILE} が symlink のため更新しない")
        rows = _read_jsonl_safe(real_topic, CANDIDATES_FILE)
        matched_idx: int | None = None
        existing_cand_names: set[str] = {
            str(r.get("expected_source_name") or "").strip()
            for r in rows
            if str(r.get("expected_source_name") or "").strip()
        }
        for idx, row in enumerate(rows):
            row_doi = fetch.normalize_doi(str(row.get("doi") or "")) or None
            row_ukey = _core.normalize_url_key(str(row.get("primary_url") or ""))
            if norm_doi and row_doi:
                if row_doi == norm_doi:
                    matched_idx = idx
                    break
                continue
            if (
                row.get("work_key") == target_wkey
                or (norm_doi and row_doi == norm_doi)
                or (target_ukey and row_ukey == target_ukey)
                or (expected_name and row.get("expected_source_name") == expected_name)
            ):
                matched_idx = idx
                break

        def _clean_meta_text(val: object) -> str:
            return redact_secrets(val, institution_profile=institution_profile)

        def _clean_authors(raw_authors: object) -> list[dict[str, str]]:
            if not isinstance(raw_authors, list):
                return []
            cleaned_list: list[dict[str, str]] = []
            for au in raw_authors:
                if not isinstance(au, dict):
                    continue
                fam = _clean_meta_text(au.get("family"))
                giv = _clean_meta_text(au.get("given"))
                if fam or giv:
                    cleaned_list.append({"family": fam, "given": giv})
            return cleaned_list

        if matched_idx is None:
            alloc_cand_name = expected_name
            if alloc_cand_name in existing_cand_names:
                digest6 = hashlib.sha256(target_wkey.encode("utf-8")).hexdigest()[:6]
                base_n = (alloc_cand_name[:72].strip("-") or "item")
                cand_n = f"{base_n}-{digest6}"
                seq = 2
                while cand_n in existing_cand_names or not fetch.valid_source_name(cand_n):
                    cand_n = f"{base_n[:68].strip('-') or 'item'}-{digest6}-{seq}"
                    seq += 1
                alloc_cand_name = cand_n
            new_row: dict[str, object] = {
                "schema_version": SCHEMA_VERSION,
                "work_key": target_wkey,
                "doi": norm_doi,
                "external_ids": {"pmid": None, "pmcid": None, "arxiv": None, "openalex": None, "crid": None},
                "title": _clean_meta_text(meta.get("title")) or alloc_cand_name,
                "authors": _clean_authors(meta.get("authors")),
                "year": meta.get("year"),
                "published": _clean_meta_text(meta.get("published")) or None,
                "venue": _clean_meta_text(meta.get("venue")) or None,
                "volume": _clean_meta_text(meta.get("volume")) or None,
                "issue": _clean_meta_text(meta.get("issue")) or None,
                "pages": _clean_meta_text(meta.get("pages")) or None,
                "publisher_hint": _core.publisher_hint(norm_doi, canonical_url),
                "cited_by_count": 0,
                "cited_by": {},
                "abstract": _clean_meta_text(meta.get("abstract") or ""),
                "is_oa": False,
                "primary_url": canonical_url,
                "oa_urls": [],
                "tdm_links": [],
                "found_in_dbs": ["publisher_landing"],
                "expected_source_name": alloc_cand_name,
                "first_seen_at": now,
                "round": 1,
                "query": "",
            }
            rows.append(new_row)
        else:
            cur = dict(rows[matched_idx])
            effective_doi = norm_doi or fetch.normalize_doi(str(cur.get("doi") or "")) or None
            if norm_doi and not cur.get("doi"):
                cur["doi"] = norm_doi
            cur["work_key"] = _core.sanitize_work_key(
                cur.get("work_key") or target_wkey,
                effective_doi,
                institution_profile=institution_profile,
            )
            if isinstance(cur.get("query"), str):
                cur["query"] = redact_secrets(
                    cur["query"], institution_profile=institution_profile
                )
            cur["primary_url"] = _safe_canonical_origin(
                effective_doi,
                str(cur.get("primary_url") or target_url),
                institution_profile=institution_profile,
            )
            if isinstance(cur.get("oa_urls"), list):
                cur["oa_urls"] = [
                    _core.redact_logged_url(str(u), institution_profile=institution_profile)
                    for u in cur["oa_urls"]  # type: ignore[union-attr]
                    if isinstance(u, str)
                    and not _core.is_proxy_host(u, institution_profile=institution_profile)
                ]
            for field in ("venue", "volume", "issue", "pages"):
                inc = _clean_meta_text(meta.get(field))
                if inc and not cur.get(field):
                    cur[field] = inc
                elif isinstance(cur.get(field), str) and cur.get(field):
                    cur[field] = _clean_meta_text(cur[field])
            inc_title = _clean_meta_text(meta.get("title"))
            cur_title = _clean_meta_text(cur.get("title") or "")
            cur["title"] = inc_title if len(inc_title) > len(cur_title) else cur_title
            inc_authors = _clean_authors(meta.get("authors"))
            cur_authors = _clean_authors(cur.get("authors"))
            cur["authors"] = inc_authors if len(inc_authors) > len(cur_authors) else cur_authors
            inc_pub = _clean_meta_text(meta.get("published"))
            cur_pub = _clean_meta_text(cur.get("published") or "")
            if inc_pub and len(inc_pub) > len(cur_pub):
                cur["published"] = inc_pub
            elif cur_pub:
                cur["published"] = cur_pub
            if cur.get("year") is None and type(meta.get("year")) is int:
                cur["year"] = meta["year"]
            inc_abs = _clean_meta_text(meta.get("abstract") or "")
            cur_abs = _clean_meta_text(cur.get("abstract") or "")
            cur["abstract"] = inc_abs if len(inc_abs) > len(cur_abs) else cur_abs
            cur_hint = cur.get("publisher_hint")
            if isinstance(cur_hint, str) and cur_hint and (
                _core.is_proxy_host(cur_hint, institution_profile=institution_profile)
                or _core.redact_private_hosts_in_text(cur_hint, institution_profile=institution_profile) != cur_hint
            ):
                cur["publisher_hint"] = _core.publisher_hint(effective_doi, canonical_url)
            elif not cur_hint:
                cur["publisher_hint"] = _core.publisher_hint(effective_doi, canonical_url)
            rows[matched_idx] = cur

        body = "".join(json.dumps(r, ensure_ascii=False, allow_nan=False) + "\n" for r in rows)
        _core.atomic_write_text(cand_path, body)


def _upsert_paywall_queue_entry(
    real_topic: Path,
    *,
    name: str,
    doi: str | None,
    canonical_url: str,
    published: str | None,
    title: str | None,
    venue: str | None,
    status: str,
    reason: str | None,
    via: str | None = None,
    now: str,
    manual_only: bool = False,
    institution_profile: dict[str, object] | None = None,
) -> None:
    """paywall-queue.json の状態を更新し、未取得・契約外時は inbox/<name>.meta.json 雛形も正規 URL で維持する。"""
    queue_path = real_topic / PAYWALL_QUEUE_FILE
    lock_path = real_topic / f".{PAYWALL_QUEUE_FILE}.lock"
    norm_doi = fetch.normalize_doi(doi or "") or None
    safe_canon = _safe_canonical_origin(
        norm_doi, canonical_url, institution_profile=institution_profile
    )
    checked_canon = fetch.check_origin(safe_canon)
    canon_ukey = "" if checked_canon == _core.UNKNOWN_ORIGIN else _core.normalize_url_key(checked_canon)
    work_key = _core.doi_key(norm_doi) if norm_doi else (canon_ukey or f"url:{name}")

    checked_pub = ""
    if published:
        with contextlib.suppress(ValueError):
            checked_pub = fetch.check_published(published)

    with _core.topic_lock(lock_path):
        if queue_path.is_symlink():
            raise ValueError(f"{PAYWALL_QUEUE_FILE} が symlink のため更新しない")
        payload: dict[str, object]
        if queue_path.exists():
            raw = queue_path.read_text(encoding="utf-8")
            loaded = _strict_json_loads(raw)
            payload = dict(loaded) if isinstance(loaded, dict) else {}
        else:
            if status == "saved":
                return
            payload = {
                "schema_version": SCHEMA_VERSION,
                "generated_at": now,
                "inbox_dir": INBOX_DIR_NAME,
                "ingest_command": (
                    f"{_core.python_command()} skills/imozuru/scripts/ingest.py {real_topic}/sources "
                    f"--inbox {real_topic}/inbox --move-processed"
                ),
                "items": [],
            }

        items_raw = payload.get("items")
        items: list[dict[str, object]] = [dict(x) for x in items_raw if isinstance(x, dict)] if isinstance(items_raw, list) else []
        clean_reason = (
            redact_secrets(reason, institution_profile=institution_profile)
            if reason
            else None
        )
        matched = False
        effective_name = name
        saved_names_set, _, _ = _already_saved_sets(real_topic)
        blocked_saved = saved_names_set if status != "saved" else set()
        used_names: set[str] = {
            str(it.get("expected_name") or "") for it in items if it.get("expected_name")
        } | blocked_saved
        for idx, item in enumerate(items):
            item_doi = fetch.normalize_doi(str(item.get("doi") or "")) or None
            if norm_doi and item_doi:
                is_match = item_doi == norm_doi
            elif norm_doi and item_doi is None and str(item.get("work_key") or "").startswith("doi:"):
                is_match = item.get("work_key") == _core.doi_key(norm_doi)
            elif item_doi and norm_doi is None and work_key.startswith("doi:"):
                is_match = work_key == _core.doi_key(item_doi)
            else:
                is_match = bool(
                    item.get("expected_name") == name
                    or item.get("work_key") == work_key
                )
            if is_match:
                other_names = {
                    str(it.get("expected_name") or "")
                    for j, it in enumerate(items)
                    if j != idx and it.get("expected_name")
                } | blocked_saved
                sync_name = name
                if sync_name in other_names or not fetch.valid_source_name(sync_name):
                    cur_en = str(item.get("expected_name") or "").strip()
                    if cur_en and fetch.valid_source_name(cur_en) and cur_en not in other_names:
                        sync_name = cur_en
                    else:
                        digest6 = hashlib.sha256(work_key.encode("utf-8")).hexdigest()[:6]
                        base_n = sync_name[:72].strip("-") or "item"
                        cand_n = f"{base_n}-{digest6}"
                        seq = 2
                        while cand_n in other_names or not fetch.valid_source_name(cand_n):
                            cand_n = f"{base_n[:68].strip('-') or 'item'}-{digest6}-{seq}"
                            seq += 1
                        sync_name = cand_n
                item["expected_name"] = sync_name
                item["expected_files"] = [f"inbox/{sync_name}.pdf", f"inbox/{sync_name}.html"]
                item["sidecar_meta"] = f"inbox/{sync_name}.meta.json"
                effective_name = sync_name
                item["status"] = status
                if clean_reason:
                    item["last_fail_reason"] = clean_reason
                if via:
                    item["saved_via"] = via
                if venue and not item.get("venue"):
                    item["venue"] = redact_secrets(
                        venue, institution_profile=institution_profile
                    )
                if title and not item.get("title"):
                    item["title"] = redact_secrets(
                        title, institution_profile=institution_profile
                    )
                if checked_pub and not item.get("published"):
                    item["published"] = checked_pub
                if manual_only:
                    item["manual_only"] = True
                    item["proxy_url"] = None
                matched = True
                break

        if not matched and status != "saved":
            if effective_name in used_names:
                digest6 = hashlib.sha256(work_key.encode("utf-8")).hexdigest()[:6]
                base_n = effective_name[:72].strip("-") or "item"
                cand_n = f"{base_n}-{digest6}"
                seq = 2
                while cand_n in used_names or not fetch.valid_source_name(cand_n):
                    cand_n = f"{base_n[:68].strip('-') or 'item'}-{digest6}-{seq}"
                    seq += 1
                effective_name = cand_n
            items.append({
                "work_key": work_key,
                "expected_name": effective_name,
                "expected_files": [f"inbox/{effective_name}.pdf", f"inbox/{effective_name}.html"],
                "sidecar_meta": f"inbox/{effective_name}.meta.json",
                "title": redact_secrets(title, institution_profile=institution_profile) or effective_name,
                "venue": redact_secrets(venue, institution_profile=institution_profile) or None,
                "published": checked_pub or None,
                "doi": norm_doi,
                "canonical_url": checked_canon,
                "publisher_hint": _core.publisher_hint(norm_doi, checked_canon),
                "proxy_url": None,
                "manual_only": manual_only,
                "last_fail_reason": clean_reason,
                "status": status,
            })

        if status != "saved":
            inbox_dir = real_topic / INBOX_DIR_NAME
            if inbox_dir.is_symlink():
                raise ValueError("inbox が symlink のため書き込めない")
            inbox_dir.mkdir(exist_ok=True)
            if Path(os.path.realpath(inbox_dir)).parent != real_topic:
                raise ValueError("inbox が topic_dir 外を指している")
            sidecar_path = inbox_dir / f"{effective_name}.meta.json"
            if not sidecar_path.is_symlink():
                should_write_meta = not sidecar_path.exists()
                if not should_write_meta:
                    with contextlib.suppress(OSError, ValueError):
                        cur_meta = _strict_json_loads(sidecar_path.read_text(encoding="utf-8"))
                        if isinstance(cur_meta, dict) and norm_doi:
                            cur_orig_doi = fetch.extract_doi(str(cur_meta.get("origin") or cur_meta.get("url") or ""))
                            if cur_orig_doi and cur_orig_doi != norm_doi:
                                should_write_meta = True
                if should_write_meta:
                    _core.atomic_write_json(
                        sidecar_path,
                        {
                            "name": effective_name,
                            "url": checked_canon,
                            "origin": checked_canon,
                            "published": checked_pub,
                            "short_ok": False,
                        },
                    )

        payload["items"] = items
        _core.atomic_write_json(queue_path, payload)


# ---------------------------------------------------------------------------
# F. 統合取得オーケストレータ（優先順位決定木: OA → 層2B TDM → 層2A Browser → 層4 Queue）
# ---------------------------------------------------------------------------

def _default_oa_probe(
    real_topic: Path,
    name: str,
    oa_urls: list[str],
    canonical_origin: str,
    published: str | None,
    *,
    institution_profile: dict[str, object] | None = None,
) -> bool:
    """候補が明示的な無料 OA URL を持つ場合、有料 TDM/ブラウザを使う前に無料取得を試みる。"""
    if not oa_urls:
        return False
    sources_dir = real_topic / SOURCES_DIR_NAME
    sources_dir.mkdir(parents=True, exist_ok=True)
    checked_origin = fetch.check_origin(canonical_origin)
    checked_pub: str | None = None
    if published:
        with contextlib.suppress(ValueError):
            checked_pub = fetch.check_published(published)

    for oa_url in oa_urls:
        if (
            _core.is_pirate_host(oa_url)
            or _core.is_proxy_host(oa_url, institution_profile=institution_profile)
            or _core._text_has_private_or_proxy_url(oa_url, institution_profile=institution_profile)
            or fetch.url_problem(oa_url)
        ):
            continue
        buf = io.StringIO()
        meta: dict[str, object] = {}
        with tempfile.TemporaryDirectory(prefix=".imozuru-access-oa-", dir=sources_dir) as tmp, \
                contextlib.redirect_stdout(buf):
            rc = fetch.fetch_source(Path(tmp), name, oa_url, sources_dir, allow_fallback=True, meta=meta)
        if rc == 0:
            logged_url = (
                _core.UNKNOWN_ORIGIN
                if _core.is_proxy_host(oa_url, institution_profile=institution_profile)
                else _core.redact_logged_url(oa_url, institution_profile=institution_profile)
            )
            sanitized_resolved = sanitize_resolved_url_for_log(
                str(meta.get("resolved_url") or oa_url),
                institution_profile=institution_profile,
            )
            safe_imgs: list[str] | None = None
            if isinstance(meta.get("image_urls"), list):
                cleaned_imgs = [
                    s
                    for u in meta["image_urls"]  # type: ignore[union-attr]
                    if isinstance(u, str)
                    for s in [sanitize_resolved_url_for_log(u, institution_profile=institution_profile)]
                    if s
                ]
                if cleaned_imgs:
                    safe_imgs = cleaned_imgs
            fetch.record_fetch(
                sources_dir,
                name,
                logged_url,
                buf.getvalue(),
                via=str(meta.get("via") or "oa-direct"),
                resolved_url=sanitized_resolved,
                origin=checked_origin,
                published=checked_pub,
                pdf_state=str(meta["pdf_state"]) if meta.get("pdf_state") else None,
                image_urls=safe_imgs,
            )
            return True
    return False


# オフライン試験から差し替え可能な無料 OA プローブ関数。
OA_FETCHER: Callable[[Path, str, list[str], str, str | None], bool] = _default_oa_probe


def _derive_safe_name(doi: str | None, url: str, used: set[str]) -> str:
    basis = doi or url
    tokens = [w for w in re.split(r"[^A-Za-z0-9]+", basis.lower()) if w]
    stem = "-".join(tokens[-3:])[:42].strip("-") or "paper"
    digest6 = hashlib.sha256(basis.encode("utf-8")).hexdigest()[:6]
    cand = f"{stem}-{digest6}".strip(" .-")
    if cand.lower().endswith(".pages") or not fetch.valid_source_name(cand):
        cand = f"paper-{digest6}"
    seq = 2
    while cand in used or not fetch.valid_source_name(cand):
        cand = f"paper-{digest6}-{seq}"
        seq += 1
    used.add(cand)
    return cand


_ELSEVIER_STATUS_BLOCK_MARKERS = (
    "not entitled",
    "not_entitled",
    "preview",
    "abstract",
    "limited",
    "denied",
    "unauthorized",
)
_ELSEVIER_PDF_PREVIEW_MARKERS = (
    "first page preview",
    "article preview",
    "preview only",
    "full text is not available",
    "full-text access is not available",
    "this is a preview",
)
_FULLTEXT_SECTION_MARKERS = (
    "introduction",
    "methods",
    "materials and methods",
    "results",
    "discussion",
    "conclusion",
    "references",
)


def _check_elsevier_pdf_preview(pdf_bytes: bytes, resp_headers: dict[str, str]) -> str | None:
    """Elsevier TDM PDF が未契約1ページ目プレビュー等でないか検査し、不適なら理由を返す。"""
    els_status = str(resp_headers.get("x-els-status") or "").strip().lower()
    if els_status and any(tok in els_status for tok in _ELSEVIER_STATUS_BLOCK_MARKERS):
        return f"not_entitled:elsevier_x_els_status:{els_status}"

    try:
        text = _extract_pdf_text_from_bytes(pdf_bytes)
    except (OSError, ValueError):
        return None
    low = text.lower()
    hit_marker = next((m for m in _ELSEVIER_PDF_PREVIEW_MARKERS if m in low), None)
    if hit_marker:
        return f"not_entitled:elsevier_preview_pdf:{hit_marker}"

    page_idx = fetch.build_pdf_page_index(text, "elsevier.pdf")
    if page_idx is not None:
        pages = page_idx.get("pages")
        if isinstance(pages, list) and len(pages) == 1:
            # Elsevier TDM の未契約応答は1ページ目（Abstract＋Introduction 冒頭を含む数千字）だけを返すことがあるため、1ページ PDF は全文採用しない。
            return "not_entitled:elsevier_single_page_preview"
    return None


def _try_tdm_for_item(
    real_topic: Path,
    transport: _TdmTransport,
    *,
    name: str,
    doi: str | None,
    target_url: str,
    canonical_origin: str,
    published: str | None,
) -> tuple[bool, str | None, str]:
    """該当出版社の TDM キーが設定されている場合に公式 TDM API 取得を実行する。

    Returns:
        (saved_ok, via_label, last_note)
    """
    norm_doi = fetch.normalize_doi(doi or "")
    if not norm_doi:
        return False, None, "tdm_requires_doi"
    pub = _core.publisher_hint(norm_doi, target_url)

    if pub == "elsevier":
        els_key = os.environ.get("IMOZURU_ELSEVIER_API_KEY", "").strip()
        if not els_key:
            return False, None, "tdm_key_not_configured:elsevier"
        inst_tok = os.environ.get("IMOZURU_ELSEVIER_INSTTOKEN", "").strip()
        base = transport.base_url("elsevier")
        quoted_doi = urllib.parse.quote(norm_doi, safe="/")
        base_hdrs = {"X-ELS-APIKey": els_key}
        if inst_tok:
            base_hdrs["X-ELS-Insttoken"] = inst_tok

        # 1) PDF 取得を試行し、非対応または XML 応答時は 2) view=FULL XML を試行する。
        pdf_api_url = f"{base}/content/article/doi/{quoted_doi}"
        last_err = ""
        try:
            body, _ctype, final_u, resp_hdrs = transport.request_with_headers(
                "elsevier", pdf_api_url, headers={**base_hdrs, "Accept": "application/pdf"}
            )
            if body[:5] == b"%PDF-":
                preview_err = _check_elsevier_pdf_preview(body, resp_hdrs)
                if preview_err:
                    last_err = preview_err
                else:
                    ok, reason = _save_verified_bytes(
                        real_topic,
                        name=name,
                        target_url=canonical_origin,
                        payload=body,
                        is_pdf=True,
                        via="tdm-elsevier",
                        resolved_url=final_u,
                        origin=canonical_origin,
                        published=published,
                    )
                    if ok:
                        return True, "tdm-elsevier", ""
                    last_err = reason
        except urllib.error.HTTPError as exc:
            exc.close()
            last_err = f"Elsevier TDM PDF HTTP {exc.code}"
            if exc.code in (401, 403):
                # 406 等の形式不一致と異なり、PDF のみ不可で FULL XML が許可される契約もあるため XML を1回試す。
                pass
        except (OSError, ValueError, fetch.UnsafeURL) as exc:
            if isinstance(exc, fetch.UnsafeURL):
                return False, None, f"tdm_unsafe_redirect:{redact_secrets(exc)}"
            last_err = redact_secrets(exc)

        xml_api_url = f"{base}/content/article/doi/{quoted_doi}?view=FULL"
        try:
            xml_body, _ctype, final_xml_u = transport.request(
                "elsevier", xml_api_url, headers={**base_hdrs, "Accept": "text/xml"}
            )
            md_text = elsevier_full_xml_to_md(
                xml_body,
                canonical_url=canonical_origin,
                redacted_api_url=final_xml_u,
                expected_doi=norm_doi,
            )
            ok, reason = _save_verified_bytes(
                real_topic,
                name=name,
                target_url=canonical_origin,
                payload=md_text.encode("utf-8"),
                is_pdf=False,
                via="tdm-elsevier",
                resolved_url=final_xml_u,
                origin=canonical_origin,
                published=published,
            )
            if ok:
                return True, "tdm-elsevier", ""
            return False, None, reason
        except urllib.error.HTTPError as exc:
            exc.close()
            return False, None, f"Elsevier TDM HTTP {exc.code}"
        except (OSError, ValueError, fetch.UnsafeURL) as exc:
            return False, None, redact_secrets(exc) or last_err

    if pub == "springer_nature":
        oa_key = os.environ.get("IMOZURU_SPRINGER_OA_API_KEY", "").strip()
        tdm_key = os.environ.get("IMOZURU_SPRINGER_TDM_API_KEY", "").strip()
        if not oa_key and not tdm_key:
            return False, None, "tdm_key_not_configured:springer"
        base = transport.base_url("springer")
        endpoints_to_try: list[str] = []
        if oa_key:
            qs = urllib.parse.urlencode({"q": f"doi:{norm_doi}", "api_key": oa_key})
            endpoints_to_try.append(f"{base}/openaccess/jats?{qs}")
        if tdm_key:
            qs = urllib.parse.urlencode({"q": f"doi:{norm_doi}", "api_key": tdm_key})
            endpoints_to_try.append(f"{base}/xmldata/jats?{qs}")

        last_note = "springer_tdm_failed"
        for req_url in endpoints_to_try:
            redacted_req = _core.redact_secret_url(req_url)
            try:
                xml_bytes, _ctype, final_u = transport.request(
                    "springer", req_url, headers={"Accept": "application/xml, text/xml"}
                )
                article_xml = extract_validated_springer_jats_article(xml_bytes)
                md_text = fetch.jats_to_md(
                    article_xml,
                    canonical_origin,
                    final_u or redacted_req,
                    expected_doi=norm_doi,
                )
                ok, reason = _save_verified_bytes(
                    real_topic,
                    name=name,
                    target_url=canonical_origin,
                    payload=md_text.encode("utf-8"),
                    is_pdf=False,
                    via="tdm-springer",
                    resolved_url=final_u or redacted_req,
                    origin=canonical_origin,
                    published=published,
                )
                if ok:
                    return True, "tdm-springer", ""
                last_note = reason
            except urllib.error.HTTPError as exc:
                exc.close()
                last_note = f"Springer TDM HTTP {exc.code}"
            except (OSError, ValueError, fetch.UnsafeURL) as exc:
                if isinstance(exc, fetch.UnsafeURL):
                    return False, None, f"tdm_unsafe_redirect:{redact_secrets(exc)}"
                last_note = redact_secrets(exc)
        return False, None, last_note

    if pub == "wiley":
        wiley_tok = os.environ.get("IMOZURU_WILEY_TDM_TOKEN", "").strip()
        if not wiley_tok:
            return False, None, "tdm_key_not_configured:wiley"
        base = transport.base_url("wiley")
        encoded_doi = urllib.parse.quote(norm_doi, safe="")
        api_url = f"{base}/onlinelibrary/tdm/v1/articles/{encoded_doi}"
        try:
            body, _ctype, final_u = transport.request(
                "wiley",
                api_url,
                headers={"Wiley-TDM-Client-Token": wiley_tok, "Accept": "application/pdf"},
            )
            if body[:5] != b"%PDF-":
                return False, None, "Wiley TDM 応答が PDF ではない"
            ok, reason = _save_verified_bytes(
                real_topic,
                name=name,
                target_url=canonical_origin,
                payload=body,
                is_pdf=True,
                via="tdm-wiley",
                resolved_url=final_u,
                origin=canonical_origin,
                published=published,
            )
            if ok:
                return True, "tdm-wiley", ""
            return False, None, reason
        except urllib.error.HTTPError as exc:
            exc.close()
            return False, None, f"Wiley TDM HTTP {exc.code}"
        except (OSError, ValueError, fetch.UnsafeURL) as exc:
            return False, None, redact_secrets(exc)

    return False, None, "tdm_unsupported_publisher"


def _doi_prefix(doi: str | None) -> str | None:
    norm = fetch.normalize_doi(doi or "")
    if not norm or "/" not in norm:
        return None
    return norm.partition("/")[0]


def _breaker_keys_for(doi: str | None, url: str, landing_url: str = "") -> set[str]:
    """サーキットブレーカーとドメイン単位待機の照合キー集合を返す（doi.org 自体は共有しない）。"""
    keys: set[str] = set()
    pub = _core.publisher_hint(doi, landing_url or url)
    if pub:
        keys.add(f"pub:{pub}")
    for u in (url, landing_url):
        if not u:
            continue
        with contextlib.suppress(ValueError):
            host = (urllib.parse.urlsplit(u).hostname or "").lower().rstrip(".")
            if host and host not in ("doi.org", "dx.doi.org"):
                keys.add(f"host:{host}")
    return keys



def _platform_for_target(doi: str | None, url: str) -> object | None:
    """DOI プレフィックスと URL ホストの双方からプラットフォーム分類を引く（manual_only を優先）。"""
    plats = _core.resolve_platforms(doi, url)
    return plats[0] if plats else None


def _custom_db_for_url(
    url: str | None,
    institution_profile: dict[str, object] | None,
) -> dict[str, object] | None:
    """institution_profile の custom_databases からパス境界・クエリ境界で該当 DB を返す。"""
    return _core.match_custom_database(url, institution_profile)


def _evaluate_target_policy(
    *,
    doi: str | None,
    url: str | None,
    institution_profile: dict[str, object] | None,
    q_manual_only: bool = False,
    q_platform_id: str | None = None,
) -> tuple[str | None, _core.Platform | None, list[str], str | None]:
    """対象 DOI/URL に対する manual_only と機関プロファイル利用可否を検査する。"""
    plats = list(
        _core.resolve_platforms(doi, url, institution_profile=institution_profile)
    )
    if q_platform_id and q_platform_id in _core._BY_ID:
        qp = _core._BY_ID[q_platform_id]
        if qp not in plats:
            plats.append(qp)
    plats.sort(key=lambda p: 0 if p.manual_only else 1)
    primary_plat = plats[0] if plats else None

    warnings: list[str] = []
    for p in plats:
        for warn in p.warnings:
            if warn not in warnings:
                warnings.append(warn)

    custom_db = _custom_db_for_url(url, institution_profile)
    cdb_plat = (
        _core._BY_ID.get(str(custom_db.get("platform_family") or ""))
        if custom_db is not None
        else None
    )
    if cdb_plat is not None:
        for warn in cdb_plat.warnings:
            if warn not in warnings:
                warnings.append(warn)
    is_custom_manual = bool(
        custom_db is not None
        and (custom_db.get("manual_only") or (cdb_plat is not None and cdb_plat.manual_only))
    )
    manual_plat = next((p for p in plats if p.manual_only), None)
    if q_manual_only or is_custom_manual or manual_plat is not None:
        chosen = manual_plat or cdb_plat or primary_plat
        label = (
            chosen.name
            if chosen is not None
            else (str(custom_db.get("title")) if custom_db is not None else "対象")
        )
        reason = (
            f"manual_only: {label} は自動取得経路を作らない分類のため、"
            "TDM / 機関ブラウザでの取得を拒否しました。"
            "無料 OA 版の取得か、ユーザーの手動保存（inbox 取り込み）を使ってください。"
        )
        return "manual_only", chosen, warnings, reason

    inst_ids = _core.profile_platform_ids(institution_profile)
    if inst_ids is not None:
        disallowed = [p for p in plats if p.id not in inst_ids]
        if disallowed:
            bad_p = disallowed[0]
            inst_id = (institution_profile or {}).get("id")
            reason = (
                f"not_at_institution: {bad_p.name} は機関プロファイル "
                f"{inst_id!r} の利用可能系統に含まれていないため、"
                "TDM / 機関ブラウザでの取得をしません。"
                "無料 OA 版の取得か、ユーザーの手動保存（inbox 取り込み）を使ってください。"
            )
            return "not_at_institution", bad_p, warnings, reason

    return None, primary_plat, warnings, None


def access_status(
    topic: Path,
    *,
    profile: str = "default",
    profile_dir: Path | str | None = None,
    institution_profile: dict[str, object] | None = None,
) -> dict[str, object]:
    """設定状態・環境変数キーの有無（真偽値のみ・生値は絶対に出さない）・プロファイル状態を返す。"""
    real_topic = _require_topic_dir(topic)
    cfg: dict[str, object] | None = None
    cfg_err: str | None = None
    cfg_exists = False
    try:
        cfg = load_access_config(real_topic)
        cfg_exists = True
    except FileNotFoundError:
        cfg_exists = False
    except ValueError as exc:
        cfg_exists = True
        cfg_err = redact_secrets(exc)

    prof_path_str: str | None = None
    prof_exists = False
    prof_secure = False
    prof_error: str | None = None
    try:
        resolved_prof = resolve_profile_dir(profile, profile_dir, topic_dir=real_topic)
        prof_path_str = str(resolved_prof)
        if resolved_prof.exists() or resolved_prof.is_symlink():
            prof_exists = True
            verify_profile_permissions(resolved_prof)
            prof_secure = True
    except ProfileSecurityError as exc:
        prof_error = exc.message

    queue_pending = 0
    queue_path = real_topic / PAYWALL_QUEUE_FILE
    if queue_path.is_file() and not queue_path.is_symlink():
        with contextlib.suppress(ValueError, OSError):
            qdata = _strict_json_loads(queue_path.read_text(encoding="utf-8"))
            if isinstance(qdata, dict) and isinstance(qdata.get("items"), list):
                queue_pending = sum(
                    1 for x in qdata["items"]
                    if isinstance(x, dict) and x.get("status") == "pending"
                )

    return {
        "topic": str(real_topic),
        "config_exists": cfg_exists,
        "config": cfg,
        "config_error": cfg_err,
        "institution": _core.profile_summary(institution_profile),
        "platform_routes": {
            plat.id: {
                "route_type": plat.primary_route,
                "manual_only": plat.manual_only,
                "tdm_env_configured": {
                    env: bool(os.environ.get(env, "").strip())
                    for env in (*plat.tdm_env, *plat.optional_env)
                },
                "warnings": list(plat.warnings),
            }
            for plat in _core.PLATFORMS
            if (_core.profile_platform_ids(institution_profile) is None
                or plat.id in (_core.profile_platform_ids(institution_profile) or set()))
            and (plat.tdm_env or plat.optional_env or plat.warnings or plat.manual_only)
        },
        "tdm_keys_configured": {
            "elsevier_api_key": bool(os.environ.get("IMOZURU_ELSEVIER_API_KEY", "").strip()),
            "elsevier_insttoken": bool(os.environ.get("IMOZURU_ELSEVIER_INSTTOKEN", "").strip()),
            "springer_oa_api_key": bool(os.environ.get("IMOZURU_SPRINGER_OA_API_KEY", "").strip()),
            "springer_tdm_api_key": bool(os.environ.get("IMOZURU_SPRINGER_TDM_API_KEY", "").strip()),
            "wiley_tdm_token": bool(os.environ.get("IMOZURU_WILEY_TDM_TOKEN", "").strip()),
        },
        "playwright_available": importlib.util.find_spec("playwright") is not None,
        "profile": profile,
        "profile_dir": prof_path_str,
        "profile_exists": prof_exists,
        "profile_permissions_ok": prof_secure,
        "profile_error": prof_error,
        "paywall_queue_pending": queue_pending,
    }


def fetch_access(
    topic: Path,
    *,
    doi: str | None = None,
    url: str | None = None,
    name: str | None = None,
    from_queue: bool = False,
    no_browser: bool = False,
    max_items: int | None = None,
    profile: str = "default",
    profile_dir: Path | str | None = None,
    now: str | None = None,
    tdm_base_urls: dict[str, str] | None = None,
    browser_driver: BrowserSessionDriver | None = None,
    oa_fetcher: Callable[[Path, str, list[str], str, str | None], bool] | None = None,
    institution_profile: dict[str, object] | None = None,
    resolver: Callable[[str], list[str]] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
    jitter_fn: Callable[[], float] | None = None,
) -> tuple[int, dict[str, object]]:
    """オプトイン境界を検証したうえで、優先順位決定木に従って文献を取得する。

    Returns:
        (exit_code, report_dict)
    """
    real_topic = _require_topic_dir(topic)
    stamp = _utc_iso(now)

    # 1. 入力値・保存名・海賊版ホストの事前検証（通信前に実行、tests/test_file_boundaries.py 準拠）。
    if name is not None and name != "":
        try:
            _reject_no_nul_or_bidi(name, "--name")
        except ValueError as exc:
            return EXIT_ERROR, {"status": "invalid_target", "reason": str(exc), "results": []}
        if not fetch.valid_source_name(name):
            return EXIT_ERROR, {
                "status": "invalid_target",
                "reason": f"不正な保存名: {sanitize_text(name)!r}（単一の安全なファイル名を指定してください）",
                "results": [],
            }
    if max_items is not None:
        if type(max_items) is not int or not (1 <= max_items <= MAX_BROWSER_FETCHES_CAP):
            raise ValueError(f"--max-items は 1〜{MAX_BROWSER_FETCHES_CAP} の整数で指定する")

    norm_arg_doi: str | None = None
    if doi is not None:
        try:
            _reject_no_nul_or_bidi(doi, "--doi")
        except ValueError as exc:
            return EXIT_ERROR, {"status": "invalid_target", "reason": str(exc), "results": []}
        norm_arg_doi = fetch.normalize_doi(doi)
        if not norm_arg_doi:
            return EXIT_ERROR, {
                "status": "invalid_target",
                "reason": f"DOI の形式が不正: {sanitize_text(doi)!r}",
                "results": [],
            }

    clean_arg_url: str | None = None
    if url is not None:
        try:
            _reject_no_nul_or_bidi(url, "--url")
        except ValueError as exc:
            return EXIT_ERROR, {"status": "invalid_target", "reason": str(exc), "results": []}
        clean_arg_url = url.strip()
        if any(ord(c) < 0x20 or ord(c) == 0x7F for c in clean_arg_url):
            return EXIT_ERROR, {"status": "invalid_target", "reason": "URL に制御文字が含まれている", "results": []}
        try:
            up = urllib.parse.urlsplit(clean_arg_url)
            _ = up.port
        except ValueError:
            return EXIT_ERROR, {"status": "invalid_target", "reason": "URL の構文が壊れている", "results": []}
        if up.scheme.lower() not in ("http", "https") or not up.hostname or up.username or up.password:
            return EXIT_ERROR, {
                "status": "invalid_target",
                "reason": "URL は資格情報を含まない http(s):// で指定する",
                "results": [],
            }
        if _core.is_pirate_host(clean_arg_url):
            return EXIT_ERROR, {
                "status": "invalid_target",
                "reason": "海賊版・シャドウライブラリのドメインは拒否する",
                "results": [],
            }

    # 2. access-config.json の fail-closed 検査（未作成・未承認は終了コード 3、破損・未知キー・symlink は終了コード 1）。
    try:
        config = load_access_config(real_topic)
    except FileNotFoundError:
        return EXIT_REJECTED, {
            "status": "opt_in_required",
            "reason": (
                f"{CONFIG_FILE} が未作成です。"
                "ユーザー自身が利用規約を確認した上で access.py init-config <topic_dir> --allow-tdm-api / --allow-browser-session --i-accept-terms を実行してください。"
            ),
            "guidance": MANUAL_FALLBACK_GUIDANCE,
            "results": [],
        }
    except ValueError as exc:
        return EXIT_ERROR, {
            "status": "invalid_config",
            "reason": redact_secrets(exc),
            "results": [],
        }

    if config.get("terms_acknowledged") is not True:
        return EXIT_REJECTED, {
            "status": "opt_in_required",
            "reason": "利用規約確認フラグ terms_acknowledged: true が設定されていません。",
            "guidance": MANUAL_FALLBACK_GUIDANCE,
            "results": [],
        }

    use_tdm = bool(config["allow_tdm_api"])
    use_browser = bool(config["allow_browser_session"]) and not no_browser
    if not use_tdm and not use_browser:
        return EXIT_REJECTED, {
            "status": "opt_in_required",
            "reason": "有効な取得経路がありません（allow_tdm_api または allow_browser_session を有効化してください）。",
            "guidance": MANUAL_FALLBACK_GUIDANCE,
            "results": [],
        }

    # 3. ブラウザ連携が有効な場合、通信開始前にプロファイルパス境界と既存フォルダ権限（0700）を検査する。
    resolved_profile: Path | None = None
    profile_ready = False
    if use_browser:
        try:
            resolved_profile = resolve_profile_dir(profile, profile_dir, topic_dir=real_topic)
            if resolved_profile.exists() or resolved_profile.is_symlink():
                verify_profile_permissions(resolved_profile)
                profile_ready = True
        except ProfileSecurityError as exc:
            return EXIT_REJECTED, {
                "status": "profile_rejected",
                "code": exc.code,
                "reason": exc.message,
                "guidance": MANUAL_FALLBACK_GUIDANCE,
                "results": [],
            }

    # 4. 取得対象リストの組み立て（既に saved_verified のものは冪等にスキップ）。
    candidates = _read_jsonl_safe(real_topic, CANDIDATES_FILE)
    cand_by_doi: dict[str, dict[str, object]] = {}
    cand_by_name: dict[str, dict[str, object]] = {}
    for c in candidates:
        cdoi = fetch.normalize_doi(str(c.get("doi") or ""))
        if cdoi:
            cand_by_doi[cdoi] = c
        cname = str(c.get("expected_source_name") or "").strip()
        if cname:
            cand_by_name[cname] = c

    def _lookup_cand_ref(target_doi: str | None, target_name: str | None) -> dict[str, object]:
        if target_doi and target_doi in cand_by_doi:
            return cand_by_doi[target_doi]
        if target_name and target_name in cand_by_name:
            by_n = cand_by_name[target_name]
            by_n_doi = fetch.normalize_doi(str(by_n.get("doi") or "")) or None
            # 対象に DOI があるのに名前一致候補が別 DOI を持つ場合は誤結合（OA URL 横取り）を防ぐため採用しない。
            if target_doi and by_n_doi and by_n_doi != target_doi:
                return {}
            return by_n
        return {}
    saved_names, saved_ukeys, saved_name_dois = _already_saved_sets(real_topic)

    def _is_target_already_saved(tname: str, tdoi: str | None, tukey: str) -> bool:
        if tukey and tukey in saved_ukeys:
            return True
        if tdoi and _core.doi_key(tdoi) in saved_ukeys:
            return True
        if tname and tname in saved_names:
            if tdoi and saved_name_dois.get(tname):
                return tdoi in saved_name_dois[tname]
            return True
        return False

    queue_path = real_topic / PAYWALL_QUEUE_FILE
    queue_items: list[dict[str, object]] = []
    if queue_path.is_symlink() or (queue_path.exists() and Path(os.path.realpath(queue_path)).parent != real_topic):
        if from_queue:
            return EXIT_ERROR, {"status": "invalid_queue", "reason": "paywall-queue.json が不正なリンク", "results": []}
    elif queue_path.exists():
        try:
            qdata = _strict_json_loads(queue_path.read_text(encoding="utf-8"))
        except ValueError:
            qdata = None
        if isinstance(qdata, dict) and isinstance(qdata.get("items"), list):
            queue_items = [x for x in qdata["items"] if isinstance(x, dict)]
        elif from_queue:
            return EXIT_ERROR, {"status": "invalid_queue", "reason": "paywall-queue.json の構造が不正", "results": []}

    existing_queue_names: set[str] = {
        str(qi.get("expected_name") or "").strip()
        for qi in queue_items
        if str(qi.get("expected_name") or "").strip()
    }
    used_names = set(saved_names) | set(cand_by_name.keys()) | existing_queue_names

    targets: list[dict[str, object]] = []

    if from_queue:
        for q_idx, qitem in enumerate(queue_items):
            qstatus = str(qitem.get("status") or "pending")
            # 既に saved や not_entitled と確定済みの項目は無駄に再試行しない（仕様 4.1）。
            if qstatus in ("saved", "not_entitled"):
                continue
            qname = str(qitem.get("expected_name") or "").strip()
            if not qname or not fetch.valid_source_name(qname):
                continue
            qdoi = fetch.normalize_doi(str(qitem.get("doi") or "")) or None
            qurl = str(qitem.get("canonical_url") or (f"https://doi.org/{qdoi}" if qdoi else "")).strip()
            if not qurl or _core.is_pirate_host(qurl):
                continue
            qukey = "" if qurl == _core.UNKNOWN_ORIGIN else _core.normalize_url_key(qurl)
            if _is_target_already_saved(qname, qdoi, qukey):
                continue
            other_q_names = {
                str(qi.get("expected_name") or "").strip()
                for j, qi in enumerate(queue_items)
                if j != q_idx and str(qi.get("expected_name") or "").strip()
            }
            if qname in saved_names or qname in other_q_names:
                qname = _derive_safe_name(qdoi, qurl, used_names | other_q_names)
                used_names.add(qname)
            cand_ref = _lookup_cand_ref(qdoi, qname)
            q_plat_id = str(qitem.get("platform_id") or "").strip() or None
            q_plat = _core._BY_ID.get(q_plat_id) if q_plat_id else None
            q_manual_only = (
                bool(qitem.get("manual_only"))
                or qitem.get("route_type") == _core.ROUTE_MANUAL
                or bool(q_plat and q_plat.manual_only)
            )
            raw_proxy_u = str(qitem.get("proxy_url") or "").strip() or None
            valid_proxy_u: str | None = None
            if raw_proxy_u and not _core.is_pirate_host(raw_proxy_u):
                try:
                    _core.validate_url(raw_proxy_u, "proxy_url")
                    valid_proxy_u = raw_proxy_u
                except _core.Reject:
                    valid_proxy_u = None
            nav_url = qurl
            if qurl == _core.UNKNOWN_ORIGIN and not q_manual_only and valid_proxy_u:
                nav_url = valid_proxy_u
            targets.append({
                "name": qname,
                "doi": qdoi,
                "url": nav_url,
                "canonical_origin": _safe_canonical_origin(
                    qdoi, qurl, institution_profile=institution_profile
                ),
                "published": qitem.get("published") or cand_ref.get("published"),
                "title": qitem.get("title") or cand_ref.get("title"),
                "venue": qitem.get("venue") or cand_ref.get("venue"),
                "oa_urls": list(cand_ref.get("oa_urls") or []) if not qitem.get("last_fail_reason") else [],  # type: ignore[arg-type]
                "q_manual_only": q_manual_only,
                "q_platform_id": q_plat_id,
            })
            if max_items is not None and len(targets) >= max_items:
                break
    else:
        item_doi = norm_arg_doi or (fetch.extract_doi(clean_arg_url) if clean_arg_url else None)
        cand_ref = _lookup_cand_ref(item_doi, name)
        req_name = name.strip() if name else ""
        if req_name:
            effective_name = req_name
        else:
            cand_ename = str(cand_ref.get("expected_source_name") or "").strip()
            effective_name = (
                cand_ename
                if (cand_ename and cand_ename not in saved_names)
                else _derive_safe_name(item_doi, clean_arg_url or f"https://doi.org/{item_doi}", used_names)
            )
        if not fetch.valid_source_name(effective_name):
            return EXIT_ERROR, {"status": "invalid_target", "reason": "安全な保存名を決定できない", "results": []}
        target_u = clean_arg_url or f"https://doi.org/{item_doi}"
        canon_orig = _safe_canonical_origin(
            item_doi, target_u, institution_profile=institution_profile
        )
        targets.append({
            "name": effective_name,
            "doi": item_doi,
            "url": target_u,
            "canonical_origin": canon_orig,
            "published": cand_ref.get("published"),
            "title": cand_ref.get("title"),
            "venue": cand_ref.get("venue"),
            "oa_urls": list(cand_ref.get("oa_urls") or []),  # type: ignore[arg-type]
            "q_manual_only": False,
            "q_platform_id": None,
        })

    if not targets:
        return EXIT_OK, {
            "status": "ok",
            "saved": 0,
            "not_entitled": 0,
            "queued": 0,
            "failed": 0,
            "results": [],
        }

    # 5. 通信・ドライバ準備
    effective_tdm_bases = {**TDM_BASE_URLS, **(tdm_base_urls or {})}
    tdm_transport = _TdmTransport(
        effective_tdm_bases, sleep_fn=sleep_fn, monotonic_fn=monotonic_fn
    )
    oa_probe = OA_FETCHER if oa_fetcher is None else oa_fetcher
    next_jitter = jitter_fn or (lambda: random.uniform(BROWSER_JITTER_MIN_SECONDS, BROWSER_JITTER_MAX_SECONDS))

    browser_cap = min(
        int(config["max_browser_fetches"]),  # type: ignore[arg-type]
        max_items if max_items is not None else MAX_BROWSER_FETCHES_CAP,
        MAX_BROWSER_FETCHES_CAP,
    )
    browser_fetches_used = 0
    tripped_breakers: dict[str, tuple[str, str]] = {}
    prefix_to_hosts: dict[str, set[str]] = {}
    last_domain_browser_at: dict[str, float] = {}
    active_driver: BrowserSessionDriver | None = None
    policy_stop_code: str | None = None
    policy_stop_reason: str | None = None
    policy_stop_class: str | None = None
    broken_at_idx: int | None = None

    results: list[dict[str, object]] = []
    route_warnings: list[str] = []
    manual_only_count = 0
    saved_count = 0
    not_entitled_count = 0
    queued_count = 0
    failed_count = 0

    def _record_policy_block(
        *,
        block_status: str,
        plat: _core.Platform | None,
        warns: list[str],
        reason: str,
        iname: str,
        idoi: str | None,
        iorigin: str,
        ipub: str | None,
        ititle: str | None,
        ivenue: str | None,
    ) -> None:
        nonlocal manual_only_count, queued_count
        for w in warns:
            if w not in route_warnings:
                route_warnings.append(w)
        is_manual = block_status == "manual_only"
        if is_manual:
            manual_only_count += 1
        queued_count += 1
        _upsert_paywall_queue_entry(
            real_topic,
            name=iname,
            doi=idoi,
            canonical_url=iorigin,
            published=ipub,
            title=ititle,
            venue=ivenue,
            status="pending",
            reason=reason,
            now=stamp,
            manual_only=is_manual,
            institution_profile=institution_profile,
        )
        entry: dict[str, object] = {
            "name": iname,
            "doi": idoi,
            "status": block_status,
            "platform_id": plat.id if plat is not None else None,
            "reason": reason,
        }
        if is_manual:
            entry["route_type"] = plat.primary_route if plat is not None else _core.ROUTE_MANUAL
            entry["warnings"] = list(warns)
        results.append(entry)

    try:
        for item_idx, item in enumerate(targets):
            iname = str(item["name"])
            idoi = str(item["doi"]) if item.get("doi") else None
            iurl = str(item["url"])
            iorigin = str(item["canonical_origin"])
            ipub = str(item["published"]) if item.get("published") else None
            ititle = str(item["title"]) if item.get("title") else None
            ivenue = str(item["venue"]) if item.get("venue") else None
            ioa_urls = [str(u) for u in (item.get("oa_urls") or []) if isinstance(u, str)]  # type: ignore[union-attr]
            q_manual_only = bool(item.get("q_manual_only"))
            q_platform_id = str(item["q_platform_id"]) if item.get("q_platform_id") else None

            ukey = _core.normalize_url_key(iorigin)
            if _is_target_already_saved(iname, idoi, ukey):
                saved_count += 1
                results.append({"name": iname, "doi": idoi, "status": "already_saved"})
                continue
            if iname in saved_names:
                iname = _derive_safe_name(idoi, iurl, used_names)
                used_names.add(iname)

            # 段階1: 無料 OA 候補があれば先に試す
            oa_saved = False
            if ioa_urls:
                try:
                    sig_params = inspect.signature(oa_probe).parameters
                    supports_inst = (
                        "institution_profile" in sig_params
                        or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values())
                    )
                except (TypeError, ValueError):
                    supports_inst = False
                oa_saved = (
                    oa_probe(
                        real_topic,
                        iname,
                        ioa_urls,
                        iorigin,
                        ipub,
                        institution_profile=institution_profile,  # type: ignore[call-arg]
                    )
                    if supports_inst
                    else oa_probe(real_topic, iname, ioa_urls, iorigin, ipub)
                )
            if oa_saved:
                saved_count += 1
                saved_names.add(iname)
                if ukey:
                    saved_ukeys.add(ukey)
                _upsert_paywall_queue_entry(
                    real_topic,
                    name=iname,
                    doi=idoi,
                    canonical_url=iorigin,
                    published=ipub,
                    title=ititle,
                    venue=ivenue,
                    status="saved",
                    reason=None,
                    via="oa-direct",
                    now=stamp,
                    institution_profile=institution_profile,
                )
                results.append({"name": iname, "doi": idoi, "status": "saved", "via": "oa-direct"})
                continue

            # 出版社分類・機関プロファイル境界の強制（通信前検査）
            block_status, target_plat, target_warns, block_reason = _evaluate_target_policy(
                doi=idoi,
                url=iurl,
                institution_profile=institution_profile,
                q_manual_only=q_manual_only,
                q_platform_id=q_platform_id,
            )
            for warn in target_warns:
                if warn not in route_warnings:
                    route_warnings.append(warn)
            if block_status is not None and block_reason is not None:
                _record_policy_block(
                    block_status=block_status,
                    plat=target_plat,
                    warns=target_warns,
                    reason=block_reason,
                    iname=iname,
                    idoi=idoi,
                    iorigin=iorigin,
                    ipub=ipub,
                    ititle=ititle,
                    ivenue=ivenue,
                )
                continue

            if iurl == _core.UNKNOWN_ORIGIN:
                queued_count += 1
                note = "canonical_url が不明で proxy_url も無いため手動保存待ち（inbox 取り込み）"
                _upsert_paywall_queue_entry(
                    real_topic,
                    name=iname,
                    doi=idoi,
                    canonical_url=iorigin,
                    published=ipub,
                    title=ititle,
                    venue=ivenue,
                    status="pending",
                    reason=note,
                    now=stamp,
                    institution_profile=institution_profile,
                )
                results.append({"name": iname, "doi": idoi, "status": "queued", "reason": note})
                continue

            # 段階2: 層2B 出版社公式 TDM API
            tdm_note = ""
            if use_tdm and idoi:
                tdm_ok, tdm_via, tdm_note = _try_tdm_for_item(
                    real_topic,
                    tdm_transport,
                    name=iname,
                    doi=idoi,
                    target_url=iurl,
                    canonical_origin=iorigin,
                    published=ipub,
                )
                if tdm_ok and tdm_via:
                    saved_count += 1
                    saved_names.add(iname)
                    if ukey:
                        saved_ukeys.add(ukey)
                    _upsert_paywall_queue_entry(
                        real_topic,
                        name=iname,
                        doi=idoi,
                        canonical_url=iorigin,
                        published=ipub,
                        title=ititle,
                        venue=ivenue,
                        status="saved",
                        reason=None,
                        via=tdm_via,
                        now=stamp,
                        institution_profile=institution_profile,
                    )
                    results.append({"name": iname, "doi": idoi, "status": "saved", "via": tdm_via})
                    continue

            # 段階3: 層2A 専用永続ブラウザセッション
            if not use_browser:
                queued_count += 1
                note = tdm_note or "browser_disabled"
                _upsert_paywall_queue_entry(
                    real_topic,
                    name=iname,
                    doi=idoi,
                    canonical_url=iorigin,
                    published=ipub,
                    title=ititle,
                    venue=ivenue,
                    status="pending",
                    reason=note,
                    now=stamp,
                    institution_profile=institution_profile,
                )
                results.append({"name": iname, "doi": idoi, "status": "queued", "reason": note})
                continue

            if not profile_ready or resolved_profile is None:
                queued_count += 1
                note = "専用ブラウザプロファイルが未ログイン（access.py login を実行するか inbox/ を利用）"
                _upsert_paywall_queue_entry(
                    real_topic,
                    name=iname,
                    doi=idoi,
                    canonical_url=iorigin,
                    published=ipub,
                    title=ititle,
                    venue=ivenue,
                    status="pending",
                    reason=note,
                    now=stamp,
                    institution_profile=institution_profile,
                )
                if not use_tdm:
                    policy_stop_code = "profile_not_logged_in"
                    policy_stop_reason = note
                results.append({"name": iname, "doi": idoi, "status": "queued", "reason": note})
                continue

            pre_keys = _breaker_keys_for(idoi, iurl)
            doi_pref = _doi_prefix(idoi)
            if doi_pref and doi_pref in prefix_to_hosts:
                pre_keys.update(prefix_to_hosts[doi_pref])
            tripped_hit = next((tripped_breakers[k] for k in pre_keys if k in tripped_breakers), None)
            if tripped_hit is not None:
                b_kind, b_msg = tripped_hit
                results.append({
                    "name": iname,
                    "doi": idoi,
                    "status": "circuit_breaker_skipped",
                    "classification": b_kind,
                    "reason": b_msg,
                })
                continue

            if browser_fetches_used >= browser_cap:
                queued_count += 1
                note = f"1実行あたりのブラウザ取得上限（{browser_cap} 件）に到達"
                _upsert_paywall_queue_entry(
                    real_topic,
                    name=iname,
                    doi=idoi,
                    canonical_url=iorigin,
                    published=ipub,
                    title=ititle,
                    venue=ivenue,
                    status="pending",
                    reason=note,
                    now=stamp,
                    institution_profile=institution_profile,
                )
                results.append({"name": iname, "doi": idoi, "status": "browser_cap_reached", "reason": note})
                continue

            # ブラウザ起動（初回必要時のみ遅延起動）
            if active_driver is None:
                try:
                    active_driver = (
                        browser_driver
                        if browser_driver is not None
                        else PlaywrightBrowserDriver(
                            institution_profile=institution_profile,
                            resolver=resolver,
                        )
                    )
                    active_driver.start(resolved_profile, headless=True)
                except AccessPolicyError as exc:
                    policy_stop_code = exc.code
                    policy_stop_reason = exc.message
                    break

            # 同一出版社・同一ドメインへの連続アクセスでは 8.0〜15.0 秒の直列ジッター待機を挟む（仕様 5.2）。
            wait_needed = 0.0
            for dk in pre_keys:
                prev_t = last_domain_browser_at.get(dk)
                if prev_t is not None:
                    elapsed = monotonic_fn() - prev_t
                    gap = max(BROWSER_JITTER_MIN_SECONDS, min(BROWSER_JITTER_MAX_SECONDS, float(next_jitter())))
                    if gap - elapsed > wait_needed:
                        wait_needed = gap - elapsed
            if wait_needed > 0:
                sleep_fn(wait_needed)

            allowed_nav, nav_reason = check_browser_request_route(
                iurl,
                resource_type="document",
                is_navigation=True,
                institution_profile=institution_profile,
                resolver=resolver,
                host_cache=None,
            )
            if not allowed_nav:
                failed_count += 1
                results.append({
                    "name": iname,
                    "doi": idoi,
                    "status": "failed",
                    "classification": "route_blocked",
                    "reason": f"ブラウザ遷移先を遮断した（{nav_reason}）",
                })
                continue

            browser_fetches_used += 1
            now_mono = monotonic_fn()
            for dk in pre_keys:
                last_domain_browser_at[dk] = now_mono

            try:
                page_res = active_driver.open_article(iurl)
            except fetch.UnsafeURL as exc:
                msg_unsafe = redact_secrets(exc, institution_profile=institution_profile)
                if "manual_only_blocked" in str(exc):
                    _record_policy_block(
                        block_status="manual_only",
                        plat=None,
                        warns=[],
                        reason=msg_unsafe,
                        iname=iname,
                        idoi=idoi,
                        iorigin=iorigin,
                        ipub=ipub,
                        ititle=ititle,
                        ivenue=ivenue,
                    )
                    continue
                if "not_at_institution_blocked" in str(exc):
                    _record_policy_block(
                        block_status="not_at_institution",
                        plat=None,
                        warns=[],
                        reason=msg_unsafe,
                        iname=iname,
                        idoi=idoi,
                        iorigin=iorigin,
                        ipub=ipub,
                        ititle=ititle,
                        ivenue=ivenue,
                    )
                    continue
                failed_count += 1
                results.append({
                    "name": iname,
                    "doi": idoi,
                    "status": "failed",
                    "classification": "route_blocked",
                    "reason": msg_unsafe,
                })
                continue
            except AccessPolicyError as exc:
                policy_stop_code = exc.code
                policy_stop_reason = exc.message
                break
            except Exception as exc:  # noqa: BLE001
                failed_count += 1
                results.append({
                    "name": iname,
                    "doi": idoi,
                    "status": "failed",
                    "reason": redact_secrets(exc, institution_profile=institution_profile),
                })
                continue

            pre_land_block, pre_land_plat, pre_land_warns, pre_land_reason = _evaluate_target_policy(
                doi=idoi,
                url=page_res.final_url,
                institution_profile=institution_profile,
            )
            if pre_land_block is not None and pre_land_reason is not None:
                _record_policy_block(
                    block_status=pre_land_block,
                    plat=pre_land_plat,
                    warns=pre_land_warns,
                    reason=pre_land_reason,
                    iname=iname,
                    idoi=idoi,
                    iorigin=iorigin,
                    ipub=ipub,
                    ititle=ititle,
                    ivenue=ivenue,
                )
                continue

            ok_landing, landing_reason = check_browser_request_route(
                page_res.final_url,
                resource_type="document",
                is_navigation=True,
                institution_profile=institution_profile,
                resolver=resolver,
                host_cache=None,
            )
            if not ok_landing:
                failed_count += 1
                results.append({
                    "name": iname,
                    "doi": idoi,
                    "status": "failed",
                    "classification": "route_blocked",
                    "reason": f"ブラウザ着地先を遮断した（{landing_reason}）",
                })
                continue

            all_keys = _breaker_keys_for(idoi, iurl, page_res.final_url)
            if doi_pref:
                learned_hosts = {k for k in all_keys if k.startswith("host:")}
                if learned_hosts:
                    prefix_to_hosts.setdefault(doi_pref, set()).update(learned_hosts)
            for dk in all_keys:
                last_domain_browser_at[dk] = monotonic_fn()

            # ナビゲーション自体が直接 PDF バイナリを返した場合です。
            # HTTP エラー応答に PDF らしいバイト列が付いていても、取得成功とは扱いません。
            if (
                page_res.direct_pdf_bytes
                and is_pdf_payload(page_res.direct_pdf_bytes)
                and 200 <= page_res.status_code < 300
            ):
                req_doi = idoi
                if not idoi:
                    url_doi = fetch.extract_doi(page_res.final_url)
                    if url_doi:
                        idoi = url_doi
                        iorigin = f"https://doi.org/{url_doi}"
                        ukey = _core.normalize_url_key(iorigin)
                # (a) 着地先 URL と URL 由来 DOI に対する再検査
                land_block, land_plat, land_warns, land_reason = _evaluate_target_policy(
                    doi=idoi,
                    url=page_res.final_url,
                    institution_profile=institution_profile,
                )
                if land_block is not None and land_reason is not None:
                    _record_policy_block(
                        block_status=land_block,
                        plat=land_plat,
                        warns=land_warns,
                        reason=land_reason,
                        iname=iname,
                        idoi=idoi,
                        iorigin=iorigin,
                        ipub=ipub,
                        ititle=ititle,
                        ivenue=ivenue,
                    )
                    continue
                if req_doi:
                    final_u_unquoted = urllib.parse.unquote(page_res.final_url)
                    url_has_req = _has_doi_boundary_match(
                        final_u_unquoted, req_doi, allow_whitespace=False
                    )
                    url_dois = _extract_dois_from_text(final_u_unquoted)
                    extracted_direct_txt = _extract_pdf_text_from_bytes(page_res.direct_pdf_bytes)
                    body_has_req = _has_doi_boundary_match(
                        extracted_direct_txt, req_doi, allow_whitespace=True
                    )
                    body_dois = _extract_dois_from_text(extracted_direct_txt)
                    all_dois = set(url_dois) | set(body_dois)
                    prob_kind_direct, _ = fetch.content_problem(extracted_direct_txt, is_pdf=True)
                    if (all_dois and not (url_has_req or body_has_req)) or (
                        not url_has_req and not body_has_req and prob_kind_direct is None
                    ):
                        failed_count += 1
                        mismatch_msg = (
                            f"直接 PDF の DOI（{','.join(sorted(all_dois)) or 'なし'}）が"
                            f"要求 DOI（{req_doi}）と一致しない"
                        )
                        results.append({
                            "name": iname,
                            "doi": req_doi,
                            "status": "failed",
                            "classification": "doi_mismatch",
                            "reason": mismatch_msg,
                        })
                        continue
                ok, reason = _save_verified_bytes(
                    real_topic,
                    name=iname,
                    target_url=iorigin,
                    payload=page_res.direct_pdf_bytes,
                    is_pdf=True,
                    via="auth-browser",
                    resolved_url=page_res.final_url,
                    origin=iorigin,
                    published=ipub,
                    institution_profile=institution_profile,
                )
                if ok:
                    saved_count += 1
                    saved_names.add(iname)
                    if ukey:
                        saved_ukeys.add(ukey)
                    _upsert_paywall_queue_entry(
                        real_topic,
                        name=iname,
                        doi=idoi,
                        canonical_url=iorigin,
                        published=ipub,
                        title=ititle,
                        venue=ivenue,
                        status="saved",
                        reason=None,
                        via="auth-browser",
                        now=stamp,
                        institution_profile=institution_profile,
                    )
                    results.append({"name": iname, "doi": idoi, "status": "saved", "via": "auth-browser"})
                    continue
                # 直接 PDF の検証・抽出に失敗した場合は、空の HTML として先へ進めず理由つきで失敗にします。
                failed_count += 1
                queued_count += 1
                _upsert_paywall_queue_entry(
                    real_topic,
                    name=iname,
                    doi=idoi,
                    canonical_url=iorigin,
                    published=ipub,
                    title=ititle,
                    venue=ivenue,
                    status="pending",
                    reason=f"pdf_extraction_failed: {reason}",
                    now=stamp,
                    institution_profile=institution_profile,
                )
                results.append({
                    "name": iname,
                    "doi": idoi,
                    "status": "failed",
                    "classification": "pdf_extraction_failed",
                    "reason": reason,
                })
                continue

            extracted_meta = extract_academic_metadata(page_res.html, page_res.final_url)
            if not idoi:
                discovered_doi = fetch.normalize_doi(str(extracted_meta.get("doi") or "")) or None
                if discovered_doi:
                    idoi = discovered_doi
                    iorigin = f"https://doi.org/{discovered_doi}"
                    ukey = _core.normalize_url_key(iorigin)

            # (a)/(b) 着地先 URL と回収 DOI に対する manual_only / 機関境界の再検査
            land_block, land_plat, land_warns, land_reason = _evaluate_target_policy(
                doi=idoi,
                url=page_res.final_url,
                institution_profile=institution_profile,
            )
            if land_block is not None and land_reason is not None:
                _record_policy_block(
                    block_status=land_block,
                    plat=land_plat,
                    warns=land_warns,
                    reason=land_reason,
                    iname=iname,
                    idoi=idoi,
                    iorigin=iorigin,
                    ipub=ipub,
                    ititle=ititle,
                    ivenue=ivenue,
                )
                continue

            # 1) CAPTCHA / Challenge と 2) SSO ログイン切れを先に検査し、該当時は同実行のブラウザループを即停止する。
            barrier_kind, barrier_msg = classify_browser_barrier(
                page_res.final_url, page_res.html, extracted_meta
            )
            if barrier_kind in ("challenge_detected", "session_expired"):
                relogin_url = (
                    _core.UNKNOWN_ORIGIN
                    if _core.is_proxy_host(iurl, institution_profile=institution_profile)
                    else _core.redact_secret_url(iurl)
                )
                full_msg = (
                    f"{barrier_msg}。access.py login --url \"{relogin_url}\" でログインを更新するか、"
                    "inbox/ へ手動保存して ingest.py --inbox を実行してください。"
                )
                for dk in all_keys:
                    tripped_breakers[dk] = (barrier_kind, full_msg)
                policy_stop_code = "relogin_or_manual_required"
                policy_stop_reason = full_msg
                policy_stop_class = barrier_kind
                broken_at_idx = item_idx
                _upsert_paywall_queue_entry(
                    real_topic,
                    name=iname,
                    doi=idoi,
                    canonical_url=iorigin,
                    published=ipub,
                    title=ititle,
                    venue=ivenue,
                    status="pending",
                    reason=f"{barrier_kind}: {barrier_msg}",
                    now=stamp,
                    institution_profile=institution_profile,
                )
                results.append({
                    "name": iname,
                    "doi": idoi,
                    "status": "stopped",
                    "classification": barrier_kind,
                    "reason": full_msg,
                })
                break

            if page_res.status_code in (401, 403) and barrier_kind != "not_entitled":
                msg_403 = f"着地ページが HTTP {page_res.status_code} を返したため当該ドメインへの自動アクセスを停止した"
                for dk in all_keys:
                    tripped_breakers[dk] = ("http_401_403", msg_403)
                queued_count += 1
                _upsert_paywall_queue_entry(
                    real_topic,
                    name=iname,
                    doi=idoi,
                    canonical_url=iorigin,
                    published=ipub,
                    title=ititle,
                    venue=ivenue,
                    status="pending",
                    reason=msg_403,
                    now=stamp,
                    institution_profile=institution_profile,
                )
                results.append({
                    "name": iname,
                    "doi": idoi,
                    "status": "stopped",
                    "classification": "http_401_403",
                    "reason": msg_403,
                })
                continue

            if page_res.status_code >= 400 and not (
                page_res.status_code in (401, 403) and barrier_kind == "not_entitled"
            ):
                # 404・429・5xx 等のエラー応答は、メタデータが読めても取得成功とは扱いません。
                # 401/403 で未購読と判定できた場合は、従来どおりメタデータ回収と未購読記録へ進みます。
                # 429 は同一ドメインへの連続アクセスを止めるためブレーカーも立てます。
                msg_http = f"着地ページが HTTP {page_res.status_code} を返した"
                classification = "http_429" if page_res.status_code == 429 else f"http_{page_res.status_code}"
                if page_res.status_code == 429:
                    for dk in all_keys:
                        tripped_breakers[dk] = ("http_429", msg_http)
                failed_count += 1
                queued_count += 1
                _upsert_paywall_queue_entry(
                    real_topic,
                    name=iname,
                    doi=idoi,
                    canonical_url=iorigin,
                    published=ipub,
                    title=ititle,
                    venue=ivenue,
                    status="pending",
                    reason=f"{classification}: {msg_http}",
                    now=stamp,
                    institution_profile=institution_profile,
                )
                results.append({
                    "name": iname,
                    "doi": idoi,
                    "status": "failed",
                    "classification": classification,
                    "reason": msg_http,
                })
                continue

            # 3) 要求が DOI 指定の場合、抽出された DOI 群と完全一致することを強制検証する（仕様 4.3）。
            found_dois = list(extracted_meta.get("dois") or [])  # type: ignore[arg-type]
            if idoi and idoi not in found_dois:
                failed_count += 1
                mismatch_msg = (
                    f"着地ページの DOI（{','.join(found_dois) or 'なし'}）が要求 DOI（{idoi}）と一致しない"
                )
                results.append({
                    "name": iname,
                    "doi": idoi,
                    "status": "failed",
                    "classification": "doi_mismatch",
                    "reason": mismatch_msg,
                })
                continue

            # 4) DOI 一致確認後、公開されている論文誌情報・巻号・公開日・抄録を candidates.jsonl へ回収する。
            merge_browser_metadata_into_candidates(
                real_topic,
                doi=idoi,
                target_url=iurl,
                expected_name=iname,
                meta=extracted_meta,
                now=stamp,
                institution_profile=institution_profile,
            )
            effective_pub = str(extracted_meta.get("published") or ipub or "") or None
            effective_title = str(extracted_meta.get("title") or ititle or "") or None
            effective_venue = str(extracted_meta.get("venue") or ivenue or "") or None

            # 5) PDF URL 候補を優先順に辿って検証保存する。
            pdf_candidates = classify_candidate_pdf_urls(page_res.final_url, idoi, extracted_meta)
            if not pdf_candidates and barrier_kind == "not_entitled":
                not_entitled_count += 1
                _upsert_paywall_queue_entry(
                    real_topic,
                    name=iname,
                    doi=idoi,
                    canonical_url=iorigin,
                    published=effective_pub,
                    title=effective_title,
                    venue=effective_venue,
                    status="not_entitled",
                    reason=f"not_entitled: {barrier_msg}",
                    now=stamp,
                    institution_profile=institution_profile,
                )
                results.append({
                    "name": iname,
                    "doi": idoi,
                    "status": "not_entitled",
                    "classification": "not_entitled",
                    "metadata_recovered": True,
                    "reason": barrier_msg,
                })
                continue

            pdf_saved = False
            pdf_stop_kind: str | None = None
            pdf_policy_blocked = False
            pdf_mismatch_seen = False
            pdf_extraction_failed_seen = False
            pdf_last_reason = barrier_msg or "PDF 導線が見つからないか契約外"
            pdf_attempts = 0
            pdf_seen_urls = {u for u, _k in pdf_candidates}
            cand_idx = 0

            while cand_idx < len(pdf_candidates) and pdf_attempts < MAX_PDF_CANDIDATE_ATTEMPTS:
                cand_pdf_url, cand_pdf_kind = pdf_candidates[cand_idx]
                cand_idx += 1
                pdf_attempts += 1
                # (c) PDF 候補 URL に対する manual_only / 機関境界検査
                cand_block, cand_plat, cand_warns, cand_reason = _evaluate_target_policy(
                    doi=idoi,
                    url=cand_pdf_url,
                    institution_profile=institution_profile,
                )
                if cand_block is not None and cand_reason is not None:
                    _record_policy_block(
                        block_status=cand_block,
                        plat=cand_plat,
                        warns=cand_warns,
                        reason=cand_reason,
                        iname=iname,
                        idoi=idoi,
                        iorigin=iorigin,
                        ipub=effective_pub,
                        ititle=effective_title,
                        ivenue=effective_venue,
                    )
                    pdf_policy_blocked = True
                    break
                ok_pdf_route, pdf_route_reason = check_browser_request_route(
                    cand_pdf_url,
                    resource_type="fetch",
                    is_navigation=False,
                    institution_profile=institution_profile,
                    resolver=resolver,
                    host_cache=None,
                )
                if not ok_pdf_route:
                    pdf_last_reason = f"PDF URL を遮断した（{pdf_route_reason}）"
                    continue
                try:
                    pdf_res = active_driver.fetch_pdf(cand_pdf_url, referer=page_res.final_url)
                except fetch.UnsafeURL as exc:
                    msg_pdf_unsafe = redact_secrets(exc, institution_profile=institution_profile)
                    if "manual_only_blocked" in str(exc):
                        _record_policy_block(
                            block_status="manual_only",
                            plat=None,
                            warns=[],
                            reason=msg_pdf_unsafe,
                            iname=iname,
                            idoi=idoi,
                            iorigin=iorigin,
                            ipub=effective_pub,
                            ititle=effective_title,
                            ivenue=effective_venue,
                        )
                        pdf_policy_blocked = True
                        break
                    if "not_at_institution_blocked" in str(exc):
                        _record_policy_block(
                            block_status="not_at_institution",
                            plat=None,
                            warns=[],
                            reason=msg_pdf_unsafe,
                            iname=iname,
                            idoi=idoi,
                            iorigin=iorigin,
                            ipub=effective_pub,
                            ititle=effective_title,
                            ivenue=effective_venue,
                        )
                        pdf_policy_blocked = True
                        break
                    pdf_last_reason = msg_pdf_unsafe
                    continue
                except Exception as exc:  # noqa: BLE001
                    pdf_last_reason = redact_secrets(exc, institution_profile=institution_profile)
                    continue

                # (c) PDF リダイレクト着地 URL に対する manual_only / 機関境界検査
                pfin_block, pfin_plat, pfin_warns, pfin_reason = _evaluate_target_policy(
                    doi=idoi,
                    url=pdf_res.final_url,
                    institution_profile=institution_profile,
                )
                if pfin_block is not None and pfin_reason is not None:
                    _record_policy_block(
                        block_status=pfin_block,
                        plat=pfin_plat,
                        warns=pfin_warns,
                        reason=pfin_reason,
                        iname=iname,
                        idoi=idoi,
                        iorigin=iorigin,
                        ipub=effective_pub,
                        ititle=effective_title,
                        ivenue=effective_venue,
                    )
                    pdf_policy_blocked = True
                    break

                ok_pdf_final, pdf_final_reason = check_browser_request_route(
                    pdf_res.final_url,
                    resource_type="fetch",
                    is_navigation=False,
                    institution_profile=institution_profile,
                    resolver=resolver,
                    host_cache=None,
                )
                if not ok_pdf_final:
                    pdf_last_reason = f"PDF 最終 URL を遮断した（{pdf_final_reason}）"
                    continue

                if pdf_res.status_code in (401, 403):
                    decoded_err = fetch.decode_text(pdf_res.data[:16384], pdf_res.content_type)
                    err_meta = extract_academic_metadata(decoded_err, pdf_res.final_url)
                    sub_kind, sub_msg = classify_browser_barrier(pdf_res.final_url, decoded_err, err_meta)
                    if sub_kind in ("challenge_detected", "session_expired"):
                        pdf_stop_kind = sub_kind
                        pdf_last_reason = sub_msg
                        for dk in all_keys:
                            tripped_breakers[dk] = (sub_kind, sub_msg)
                        policy_stop_code = "relogin_or_manual_required"
                        policy_stop_reason = sub_msg
                        policy_stop_class = sub_kind
                        break
                    # HTTP 401/403 は同一ドメイン連続叩きを止めるためブレーカーも立て、未購読として記録する。
                    pdf_stop_kind = "not_entitled"
                    pdf_last_reason = sub_msg or f"PDF 取得が HTTP {pdf_res.status_code}（未購読または権限なし）"
                    for dk in all_keys:
                        tripped_breakers[dk] = ("http_401_403", pdf_last_reason)
                    break

                if not (200 <= pdf_res.status_code < 300):
                    # エラー応答は、PDF らしいバイト列が付いていても保存しません。
                    pdf_last_reason = f"PDF 取得が HTTP {pdf_res.status_code} を返した"
                    continue

                if is_pdf_payload(pdf_res.data):
                    req_doi_for_save: str | None = None
                    if cand_pdf_kind == "generic_pdf_link" and idoi:
                        extracted_pdf_txt = _extract_pdf_text_from_bytes(pdf_res.data)
                        if extracted_pdf_txt.strip():
                            if not _has_doi_boundary_match(extracted_pdf_txt, idoi, allow_whitespace=True):
                                pdf_mismatch_seen = True
                                pdf_last_reason = f"pdf_doi_mismatch: 汎用 pdf_links の PDF 本文に要求 DOI（{idoi}）が含まれない"
                                continue
                        else:
                            # 外部 PDF 抽出器不在・例外等で本文が空のときは doi_mismatch 扱いせず、
                            # _save_verified_bytes へ進めて抽出失敗（inbox/<name>.unverified.pdf 保持）にする。
                            req_doi_for_save = idoi
                    ok_save, save_reason = _save_verified_bytes(
                        real_topic,
                        name=iname,
                        target_url=iorigin,
                        payload=pdf_res.data,
                        is_pdf=True,
                        via="auth-browser",
                        resolved_url=pdf_res.final_url,
                        origin=iorigin,
                        published=effective_pub,
                        institution_profile=institution_profile,
                        require_doi=req_doi_for_save,
                    )
                    if ok_save:
                        pdf_saved = True
                        saved_count += 1
                        saved_names.add(iname)
                        if ukey:
                            saved_ukeys.add(ukey)
                        _upsert_paywall_queue_entry(
                            real_topic,
                            name=iname,
                            doi=idoi,
                            canonical_url=iorigin,
                            published=effective_pub,
                            title=effective_title,
                            venue=effective_venue,
                            status="saved",
                            reason=None,
                            via="auth-browser",
                            now=stamp,
                            institution_profile=institution_profile,
                        )
                        results.append({
                            "name": iname,
                            "doi": idoi,
                            "status": "saved",
                            "via": "auth-browser",
                            "metadata_recovered": True,
                        })
                        break
                    if save_reason.startswith("pdf_doi_mismatch:"):
                        pdf_mismatch_seen = True
                    elif (real_topic / INBOX_DIR_NAME / f"{iname}.unverified.pdf").is_file():
                        pdf_extraction_failed_seen = True
                    pdf_last_reason = save_reason
                else:
                    # PDF URL が HTML を返した場合です。HTML を PDF として保存はしません。
                    decoded_html = fetch.decode_text(pdf_res.data[:262144], pdf_res.content_type)
                    sub_meta = extract_academic_metadata(decoded_html, pdf_res.final_url)
                    sub_kind, sub_msg = classify_browser_barrier(pdf_res.final_url, decoded_html, sub_meta)
                    if sub_kind in ("challenge_detected", "session_expired"):
                        pdf_stop_kind = sub_kind
                        pdf_last_reason = sub_msg
                        for dk in all_keys:
                            tripped_breakers[dk] = (sub_kind, sub_msg)
                        policy_stop_code = "relogin_or_manual_required"
                        policy_stop_reason = sub_msg
                        policy_stop_class = sub_kind
                        break
                    if sub_kind == "not_entitled":
                        pdf_stop_kind = "not_entitled"
                        pdf_last_reason = sub_msg
                        continue
                    sub_dois = list(sub_meta.get("dois") or [])  # type: ignore[arg-type]
                    if idoi and sub_dois and idoi not in sub_dois:
                        pdf_mismatch_seen = True
                        pdf_last_reason = (
                            f"pdf_doi_mismatch: 二段目 HTML の DOI（{','.join(sub_dois)}）"
                            f"が要求 DOI（{idoi}）と一致しない"
                        )
                        continue
                    if not idoi:
                        sub_doi = fetch.normalize_doi(str(sub_meta.get("doi") or "")) or None
                        if sub_doi:
                            sub_block, sub_plat, sub_warns, sub_reason = _evaluate_target_policy(
                                doi=sub_doi,
                                url=pdf_res.final_url,
                                institution_profile=institution_profile,
                            )
                            if sub_block is not None and sub_reason is not None:
                                _record_policy_block(
                                    block_status=sub_block,
                                    plat=sub_plat,
                                    warns=sub_warns,
                                    reason=sub_reason,
                                    iname=iname,
                                    idoi=sub_doi,
                                    iorigin=f"https://doi.org/{sub_doi}",
                                    ipub=effective_pub,
                                    ititle=effective_title,
                                    ivenue=effective_venue,
                                )
                                pdf_policy_blocked = True
                                break
                            idoi = sub_doi
                            iorigin = f"https://doi.org/{sub_doi}"
                            ukey = _core.normalize_url_key(iorigin)
                    # ePDF ビューア等の HTML 内に本物の PDF 導線がある場合は、試行上限の範囲で追います。
                    nested = classify_candidate_pdf_urls(pdf_res.final_url, idoi, sub_meta)
                    added_nested = False
                    for nested_url, nested_kind in nested:
                        if len(pdf_candidates) >= MAX_PDF_CANDIDATE_ATTEMPTS * 3:
                            break
                        if nested_url not in pdf_seen_urls:
                            pdf_seen_urls.add(nested_url)
                            effective_nested_kind = (
                                "generic_pdf_link"
                                if cand_pdf_kind == "generic_pdf_link"
                                else nested_kind
                            )
                            pdf_candidates.append((nested_url, effective_nested_kind))
                            added_nested = True
                    pdf_last_reason = (
                        "PDF リンク先が HTML ビューアだったため、内部の PDF 導線を追跡する"
                        if added_nested
                        else "PDF リンク先が PDF ではない HTML を返した（マジックバイト不一致）"
                    )

            if pdf_saved or pdf_policy_blocked:
                continue

            if pdf_stop_kind in ("challenge_detected", "session_expired"):
                broken_at_idx = item_idx
                _upsert_paywall_queue_entry(
                    real_topic,
                    name=iname,
                    doi=idoi,
                    canonical_url=iorigin,
                    published=effective_pub,
                    title=effective_title,
                    venue=effective_venue,
                    status="pending",
                    reason=f"{pdf_stop_kind}: {pdf_last_reason}",
                    now=stamp,
                    institution_profile=institution_profile,
                )
                results.append({
                    "name": iname,
                    "doi": idoi,
                    "status": "stopped",
                    "classification": pdf_stop_kind,
                    "metadata_recovered": True,
                    "reason": pdf_last_reason,
                })
                break

            # 6) PDF が取れなくても、着地 HTML 自体が本文を含む場合は HTML 本文を保存します。
            # 抄録のみ・購入案内・ログイン画面は assess_html_fulltext と障壁判定で弾きます。
            html_fulltext_reason = ""
            if barrier_kind is None:
                is_fulltext, html_fulltext_reason, _html_stats = assess_html_fulltext(
                    page_res.html, extracted_meta
                )
                if is_fulltext:
                    ok_html, html_reason = _save_verified_bytes(
                        real_topic,
                        name=iname,
                        target_url=iorigin,
                        payload=page_res.html.encode("utf-8"),
                        is_pdf=False,
                        via="auth-browser",
                        resolved_url=page_res.final_url,
                        origin=iorigin,
                        published=effective_pub,
                        payload_is_html=True,
                        institution_profile=institution_profile,
                    )
                    if ok_html:
                        saved_count += 1
                        saved_names.add(iname)
                        if ukey:
                            saved_ukeys.add(ukey)
                        _upsert_paywall_queue_entry(
                            real_topic,
                            name=iname,
                            doi=idoi,
                            canonical_url=iorigin,
                            published=effective_pub,
                            title=effective_title,
                            venue=effective_venue,
                            status="saved",
                            reason=None,
                            via="auth-browser",
                            now=stamp,
                            institution_profile=institution_profile,
                        )
                        results.append({
                            "name": iname,
                            "doi": idoi,
                            "status": "saved",
                            "via": "auth-browser",
                            "metadata_recovered": True,
                            "format": "html",
                        })
                        continue
                    pdf_last_reason = html_reason

            if pdf_mismatch_seen and barrier_kind != "not_entitled" and pdf_stop_kind is None:
                failed_count += 1
                results.append({
                    "name": iname,
                    "doi": idoi,
                    "status": "failed",
                    "classification": "pdf_doi_mismatch",
                    "metadata_recovered": True,
                    "reason": pdf_last_reason,
                })
                continue

            if pdf_extraction_failed_seen and barrier_kind != "not_entitled" and pdf_stop_kind is None:
                failed_count += 1
                queued_count += 1
                _upsert_paywall_queue_entry(
                    real_topic,
                    name=iname,
                    doi=idoi,
                    canonical_url=iorigin,
                    published=effective_pub,
                    title=effective_title,
                    venue=effective_venue,
                    status="pending",
                    reason=f"pdf_extraction_failed: {pdf_last_reason}",
                    now=stamp,
                    institution_profile=institution_profile,
                )
                results.append({
                    "name": iname,
                    "doi": idoi,
                    "status": "failed",
                    "classification": "pdf_extraction_failed",
                    "metadata_recovered": True,
                    "reason": pdf_last_reason,
                })
                continue

            if barrier_kind == "not_entitled" or pdf_stop_kind == "not_entitled":
                not_entitled_count += 1
                _upsert_paywall_queue_entry(
                    real_topic,
                    name=iname,
                    doi=idoi,
                    canonical_url=iorigin,
                    published=effective_pub,
                    title=effective_title,
                    venue=effective_venue,
                    status="not_entitled",
                    reason=f"not_entitled: {pdf_last_reason}",
                    now=stamp,
                    institution_profile=institution_profile,
                )
                results.append({
                    "name": iname,
                    "doi": idoi,
                    "status": "not_entitled",
                    "classification": "not_entitled",
                    "metadata_recovered": True,
                    "reason": pdf_last_reason,
                })
                continue

            # 未購読の証拠が無いまま本文を確認できなかった場合は、未購読と確定せず
            # 再試行可能な保留として理由つきで記録します（抄録のみの場合を含みます）。
            failed_count += 1
            queued_count += 1
            fail_reason = pdf_last_reason
            if html_fulltext_reason:
                fail_reason = f"{fail_reason}。HTML本文判定: {html_fulltext_reason}"
            _upsert_paywall_queue_entry(
                real_topic,
                name=iname,
                doi=idoi,
                canonical_url=iorigin,
                published=effective_pub,
                title=effective_title,
                venue=effective_venue,
                status="pending",
                reason=f"fulltext_not_confirmed: {fail_reason}",
                now=stamp,
                institution_profile=institution_profile,
            )
            results.append({
                "name": iname,
                "doi": idoi,
                "status": "failed",
                "classification": "fulltext_not_confirmed",
                "metadata_recovered": True,
                "reason": fail_reason,
            })
        if policy_stop_code == "relogin_or_manual_required" and broken_at_idx is not None:
            for rem_item in targets[broken_at_idx + 1:]:
                results.append({
                    "name": str(rem_item["name"]),
                    "doi": str(rem_item["doi"]) if rem_item.get("doi") else None,
                    "status": "stopped_after_circuit_break",
                    "classification": policy_stop_class,
                    "reason": policy_stop_reason,
                })
    finally:
        if active_driver is not None:
            active_driver.close()

    if policy_stop_code is not None:
        exit_stop = (
            EXIT_RELOGIN_REQUIRED if policy_stop_code == "relogin_or_manual_required" else EXIT_REJECTED
        )
        return exit_stop, {
            "status": policy_stop_code,
            "reason": redact_secrets(policy_stop_reason, institution_profile=institution_profile),
            "guidance": MANUAL_FALLBACK_GUIDANCE,
            "saved": saved_count,
            "not_entitled": not_entitled_count,
            "queued": queued_count,
            "failed": failed_count,
            "manual_only": manual_only_count,
            "warnings": route_warnings,
            "results": results,
        }

    if manual_only_count and saved_count == 0 and manual_only_count == len(targets):
        return EXIT_REJECTED, {
            "status": "manual_only",
            "reason": "対象はすべて manual-only 分類のため自動取得を拒否しました。",
            "guidance": MANUAL_FALLBACK_GUIDANCE,
            "saved": saved_count,
            "not_entitled": not_entitled_count,
            "queued": queued_count,
            "failed": failed_count,
            "manual_only": manual_only_count,
            "warnings": route_warnings,
            "results": results,
        }

    if not from_queue:
        exit_code = EXIT_OK if saved_count == len(targets) else EXIT_ERROR
    else:
        exit_code = EXIT_OK if saved_count >= 1 else EXIT_ERROR

    overall_status = (
        "ok"
        if saved_count == len(targets)
        else ("partial" if saved_count >= 1 else "failed")
    )
    return exit_code, {
        "status": overall_status,
        "saved": saved_count,
        "not_entitled": not_entitled_count,
        "queued": queued_count,
        "failed": failed_count,
        "manual_only": manual_only_count,
        "warnings": route_warnings,
        "results": results,
    }


# ---------------------------------------------------------------------------
# CLI パーサーとエントリポイント（allow_abbrev=False）
# ---------------------------------------------------------------------------

def _ascii_int_arg(label: str, low: int, high: int) -> Callable[[str], int]:
    def parse(raw: str) -> int:
        if not _ASCII_DIGITS.fullmatch(raw):
            raise argparse.ArgumentTypeError(f"{label} には ASCII の整数を指定する")
        val = int(raw)
        if not (low <= val <= high):
            raise argparse.ArgumentTypeError(f"{label} は {low}〜{high} の範囲で指定する")
        return val

    return parse


def _iso_arg(raw: str) -> str:
    try:
        return _utc_iso(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def _profile_arg(raw: str) -> str:
    if not PROFILE_NAME_RE.fullmatch(raw):
        raise argparse.ArgumentTypeError("--profile は [A-Za-z0-9_-]{1,32} で指定する")
    return raw


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="本人契約ベースの公式 TDM API および機関ログイン済み専用ブラウザで論文を取得する。",
        allow_abbrev=False,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser(
        "init-config",
        help="access-config.json を作成する（既定は全経路閉鎖の fail-closed）",
        allow_abbrev=False,
    )
    p_init.add_argument("topic", type=Path, help="対象の topic_dir")
    p_init.add_argument("--allow-tdm-api", action="store_true", help="公式 TDM API の使用を許可する")
    p_init.add_argument("--allow-browser-session", action="store_true", help="専用永続ブラウザ連携を許可する")
    p_init.add_argument(
        "--i-accept-terms",
        action="store_true",
        help="ユーザー自身が利用規約を確認した上で許可することを明示する（有効化時は必須）",
    )
    p_init.add_argument(
        "--max-browser-fetches",
        type=_ascii_int_arg("--max-browser-fetches", 1, MAX_BROWSER_FETCHES_CAP),
        default=DEFAULT_MAX_BROWSER_FETCHES,
        help=f"1実行あたりのブラウザ取得上限（1〜{MAX_BROWSER_FETCHES_CAP}、既定 {DEFAULT_MAX_BROWSER_FETCHES}）",
    )
    p_init.add_argument("--overwrite", action="store_true", help="既存の access-config.json を上書きする")
    p_init.add_argument("--now", type=_iso_arg, default=None, help="確認日時の固定（ISO 8601）")
    p_init.add_argument("--json", action="store_true", help="JSON で出力する")

    p_stat = sub.add_parser("status", help="設定・TDM キー有無・プロファイル状態を表示する", allow_abbrev=False)
    p_stat.add_argument("topic", type=Path, help="対象の topic_dir")
    p_stat.add_argument("--profile", type=_profile_arg, default="default", help="ブラウザプロファイル名（既定: default）")
    p_stat.add_argument("--profile-dir", type=Path, default=None, help="プロファイル保存先の明示パス")
    p_stat.add_argument("--institution-profile", help="機関プロファイル JSON")
    p_stat.add_argument("--institution", help="機関プロファイル id")
    p_stat.add_argument("--json", action="store_true", help="JSON で出力する")

    p_login = sub.add_parser("login", help="専用永続プロファイルで可視ブラウザを開き SSO ログインする", allow_abbrev=False)
    p_login.add_argument("--url", default=DEFAULT_LOGIN_URL, help="最初に開く出版社・機関ログイン URL")
    p_login.add_argument("--profile", type=_profile_arg, default="default", help="ブラウザプロファイル名（既定: default）")
    p_login.add_argument("--profile-dir", type=Path, default=None, help="プロファイル保存先の明示パス")
    p_login.add_argument("--json", action="store_true", help="JSON で出力する")

    p_logout = sub.add_parser("logout", help="専用永続プロファイルを物理削除してセッションを破棄する", allow_abbrev=False)
    p_logout.add_argument("--profile", type=_profile_arg, default="default", help="ブラウザプロファイル名（既定: default）")
    p_logout.add_argument("--profile-dir", type=Path, default=None, help="プロファイル保存先の明示パス")
    p_logout.add_argument("--json", action="store_true", help="JSON で出力する")

    p_fetch = sub.add_parser("fetch", help="オプトイン済みの TDM API / 専用ブラウザで論文を取得する", allow_abbrev=False)
    p_fetch.add_argument("topic", type=Path, help="対象の topic_dir")
    target_grp = p_fetch.add_mutually_exclusive_group(required=True)
    target_grp.add_argument("--doi", default=None, help="取得対象の DOI")
    target_grp.add_argument("--url", default=None, help="取得対象の記事 URL")
    target_grp.add_argument("--from-queue", action="store_true", help="paywall-queue.json の未取得項目を順に処理する")
    p_fetch.add_argument("--name", default=None, help="--doi または --url 指定時の保存名")
    p_fetch.add_argument("--no-browser", action="store_true", help="ブラウザセッションを使わず TDM API のみに限定する")
    p_fetch.add_argument(
        "--max-items",
        type=_ascii_int_arg("--max-items", 1, MAX_BROWSER_FETCHES_CAP),
        default=None,
        help=f"今回の最大処理件数（1〜{MAX_BROWSER_FETCHES_CAP}）",
    )
    p_fetch.add_argument("--profile", type=_profile_arg, default="default", help="ブラウザプロファイル名（既定: default）")
    p_fetch.add_argument("--profile-dir", type=Path, default=None, help="プロファイル保存先の明示パス")
    p_fetch.add_argument("--institution-profile", help="機関プロファイル JSON")
    p_fetch.add_argument("--institution", help="機関プロファイル id")
    p_fetch.add_argument("--now", type=_iso_arg, default=None, help="記録日時の固定（ISO 8601）")
    p_fetch.add_argument("--json", action="store_true", help="結果を JSON で出力する")
    return parser


def _emit(payload: dict[str, object], *, as_json: bool, summary: str) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(summary)


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)

    if args.command == "fetch" and args.from_queue and args.name:
        parser.error("--name は --doi または --url と併用してください（--from-queue ではキュー内の expected_name を使います）")

    try:
        if args.command == "init-config":
            if (args.allow_tdm_api or args.allow_browser_session) and not args.i_accept_terms:
                print(
                    "エラー: ユーザー自身が利用規約を確認した上で --i-accept-terms を明示指定して実行してください。",
                    file=sys.stderr,
                )
                return EXIT_USAGE
            cfg = init_access_config(
                args.topic.expanduser(),
                allow_tdm_api=args.allow_tdm_api,
                allow_browser_session=args.allow_browser_session,
                max_browser_fetches=args.max_browser_fetches,
                terms_acknowledged=bool(args.i_accept_terms),
                overwrite=args.overwrite,
                now=args.now,
            )
            _emit(
                cfg,
                as_json=True,
                summary="",
            )
            return EXIT_OK

        if args.command == "status":
            st = access_status(
                args.topic.expanduser(),
                profile=args.profile,
                profile_dir=args.profile_dir,
                institution_profile=_core.load_institution_profile(
                    args.institution_profile, args.institution),
            )
            if args.json:
                print(json.dumps(st, ensure_ascii=False, indent=2))
            else:
                cfg_obj = st["config"] if isinstance(st["config"], dict) else {}
                print(
                    f"status\tconfig={st['config_exists']}\ttdm={cfg_obj.get('allow_tdm_api', False)}\t"
                    f"browser={cfg_obj.get('allow_browser_session', False)}\t"
                    f"profile_ready={st['profile_permissions_ok']}\tqueue_pending={st['paywall_queue_pending']}"
                )
            return EXIT_ERROR if st["config_error"] else EXIT_OK

        if args.command == "login":
            res = access_login(
                url=args.url,
                profile=args.profile,
                profile_dir=args.profile_dir,
            )
            _emit(
                res,
                as_json=args.json,
                summary=f"OK\tlogin\tprofile={res['profile']}\tdir={res['profile_dir']}",
            )
            return EXIT_OK

        if args.command == "logout":
            res = access_logout(
                profile=args.profile,
                profile_dir=args.profile_dir,
            )
            _emit(
                res,
                as_json=args.json,
                summary=f"OK\tlogout\tprofile={res['profile']}\tremoved={res['removed']}",
            )
            return EXIT_OK

        rc, report = fetch_access(
            args.topic.expanduser(),
            doi=args.doi,
            url=args.url,
            name=args.name,
            from_queue=args.from_queue,
            no_browser=args.no_browser,
            max_items=args.max_items,
            profile=args.profile,
            profile_dir=args.profile_dir,
            now=args.now,
            institution_profile=_core.load_institution_profile(
                args.institution_profile, args.institution),
        )
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            if rc == EXIT_REJECTED:
                print(f"STOP\t{report.get('status')}\t{report.get('reason')}", file=sys.stderr)
                if report.get("guidance"):
                    print(str(report["guidance"]), file=sys.stderr)
            elif rc != EXIT_OK:
                reason_text = report.get("reason") or (
                    report["results"][0].get("reason") if report.get("results") else "取得失敗"  # type: ignore[index]
                )
                print(f"FAIL\t{report.get('status')}\t{reason_text}", file=sys.stderr)
            else:
                print(
                    f"OK\tfetch\tsaved={report.get('saved', 0)}\t"
                    f"not_entitled={report.get('not_entitled', 0)}\tqueued={report.get('queued', 0)}"
                )
        return rc

    except _core.Reject as exc:
        payload = {
            "status": "unsupported",
            "reason": redact_secrets(str(exc)),
            "guidance": MANUAL_FALLBACK_GUIDANCE,
        }
        if getattr(args, "json", False):
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"拒否: {payload['reason']}", file=sys.stderr)
        return EXIT_REJECTED
    except AccessPolicyError as exc:
        payload = {
            "status": exc.code,
            "reason": redact_secrets(exc.message),
            "guidance": MANUAL_FALLBACK_GUIDANCE,
        }
        if getattr(args, "json", False):
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"拒否 ({exc.code}): {payload['reason']}", file=sys.stderr)
        return EXIT_REJECTED
    except (FileExistsError, ValueError, OSError) as exc:
        print(f"失敗: {type(exc).__name__}: {redact_secrets(exc)}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    _core.ensure_utf8_stdio()
    sys.exit(main())
