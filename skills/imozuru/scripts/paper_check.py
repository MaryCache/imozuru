#!/usr/bin/env python3
"""学術論文の数値・添付ファイル・撤回記録を決定論的に検査し、<topic_dir>/paper-checks.json へ記録する。

専門知識に依存する妥当性（「効率 > 100%」や外れ値の自然さなど）は誤検知を防ぐため一切判定せず、
誰が検算しても白黒が一致する算術・バイト列・PRNG・XML 数式・公式撤回記録のみを検査する。
著者の意図や動機を示す語（「捏造」「不正」「ミス」など）は出力せず、座標と事実だけを残す。

使い方:
    paper_check.py check <topic_dir> [--source FILE | --name STEM | --doi DOI]
                                     [--data-file PATH ... | --no-open-data]
                                     [--grim SPEC ...] [--composition-cols COLS ...]
                                     [--prob-cols COLS ...] [--audit-feed PATH ...]
                                     [--check-remote] [--mekiki {auto,off,require}]
                                     [--fail-on-anomaly] [--now ISO8601] [--json]
    paper_check.py status <topic_dir> [--json]
    paper_check.py verify-topic <topic_dir> [--require-checked] [--json]
"""

from __future__ import annotations

import argparse
import csv
import datetime as _dt
import hashlib
import io
import json
import math
import os
import random
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
import zlib
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN, ROUND_HALF_UP, localcontext
from functools import lru_cache
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _core  # noqa: E402
import fetch  # noqa: E402

SCHEMA_VERSION = 1
CHECKS_FILE = "paper-checks.json"
CHECKS_LOCK = ".paper-checks.lock"
MAX_FILE_BYTES = 32 * 1024 * 1024
MAX_ZIP_ENTRIES = 500
MAX_TABLE_ROWS = 50_000
MAX_TABLE_COLS = 512
MAX_TABLE_CELLS = 500_000
MAX_CELL_CHARS = 65_536
MAX_HEADER_DISPLAY_LEN = 64
MAX_JSON_DEPTH = 32
MAX_JSON_TOKENS = MAX_TABLE_CELLS * 2 + MAX_TABLE_ROWS + MAX_TABLE_COLS + 1024
MAX_XML_DEPTH = 32
MAX_XML_ELEMENTS = 1_200_000
MAX_DECIMAL_PLACES = 15
MAX_TRACKED_DECIMALS = 30
MAX_ABS_EXPONENT = 400
MAX_NUM_LITERAL_LEN = 64
REMOTE_TIMEOUT_SEC = 10
MEKIKI_HELP_TIMEOUT_SEC = 3
MEKIKI_RUN_TIMEOUT_SEC = 30
ALLOWED_REMOTE_HOSTS = frozenset({"api.crossref.org", "api.openalex.org"})

STATUS_UNCHECKED = "unchecked"
STATUS_NO_OPEN_DATA = "no_open_data"
STATUS_PASSED = "passed"
STATUS_ANOMALY = "anomaly_detected"

_STATUS_SEVERITY = {
    STATUS_ANOMALY: 4,
    STATUS_UNCHECKED: 3,
    STATUS_NO_OPEN_DATA: 2,
    STATUS_PASSED: 1,
}

STATUS_LABELS = {
    STATUS_UNCHECKED: "未確認",
    STATUS_NO_OPEN_DATA: "公開データなし",
    STATUS_PASSED: "チェック通過",
    STATUS_ANOMALY: "異常あり",
}

CHECK_ITEM_LABELS = {
    "retraction_notice": "撤回・懸念表明照合",
    "audit_feed": "既存監査台帳照合",
    "prng_seed_match": "乱数シード一致",
    "fractional_duplication": "小数部重複",
    "midpoint_interpolation": "中点・隔点補間",
    "scaled_clone_series": "スケーリングコピー",
    "arithmetic_consistency": "算術整合",
    "file_hash_duplicate": "添付ファイル重複",
    "mekiki_scrutinize": "mekiki統計・表検査",
}

ALL_ANOMALY_LABELS = {
    **CHECK_ITEM_LABELS,
    "volatile_random_formula": "揮発性乱数数式",
}

COMMON_SEEDS = (
    0, 1, 2, 3, 7, 10, 42, 99, 100, 123, 314, 999, 1234, 1337,
    2020, 2021, 2022, 2023, 2024, 2025, 2026, 5489, 12345, 54321,
)
PRNG_STREAM_LEN = 64
PRNG_OFFSET_LIMIT = 32

PROB_COLUMN_NAMES = frozenset({"p_value", "p-value", "pvalue", "prob", "probability"})
TABULAR_EXTENSIONS = frozenset({".csv", ".tsv", ".txt", ".json", ".xlsx"})
VOLATILE_RAND_RE = re.compile(r"\b(?:RAND|RANDBETWEEN|RANDARRAY)\s*\(", re.I)
CELL_REF_RE = re.compile(r"^([A-Z]+)([1-9][0-9]*)$")
NUM_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")
DTD_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.I)
XML_ENC_RE = re.compile(rb'encoding=["\']([A-Za-z0-9._-]+)["\']', re.I)
OLD_CLAIM_STATUS = {"付いた": "根拠あり", "一部だけ": "一部のみ", "付かなかった": "根拠なし"}
_MOTIVE_WORD_RE = re.compile(
    r"(?:fabricat\w*|falsif\w*|fraud\w*|misconduct|plagiar\w*|cheat\w*|"
    r"invent\w*|fake\w*|forger\w*|manipulat\w*|intentional\w*|author\w*|blam\w*|mistak\w*|error_by\w*|"
    r"偽造|捏造|改ざん|不正|盗用|意図的|ミス)",
    re.I,
)
_ALLOWED_EXTERNAL_CODES = frozenset({
    "retracted", "retraction", "concern", "expression_of_concern", "expression-of-concern",
    "grim", "grimmer", "statcheck", "benford", "prng", "duplicate", "hash_duplicate",
    "row_mismatch", "col_mismatch", "sum_mismatch", "mean_mismatch", "sd_mismatch",
    "pvalue_mismatch", "df_mismatch", "formula", "bounds", "scrutinize",
    "anomaly_detected", "flagged", "error", "fail", "warning",
})
_SAFE_RULE_ID_RE = re.compile(r"^(?:[A-Z]{1,8}[-_]?\d{1,5}|(?:check|rule|err|code)[-_]?\d{1,5})$", re.I)
_STRICT_COORD_BODY = (
    r"(?:R[1-9]\d{0,6}(?::?C[1-9]\d{0,4})?(?:[-:]R[1-9]\d{0,6}(?::?C[1-9]\d{0,4})?)?"
    r"|[A-Z]{1,3}[1-9]\d{0,6}(?::[A-Z]{1,3}[1-9]\d{0,6})?"
    r"|(?:[Rr]ow|[Cc]ol|[Ll]ine|[Pp]age|[Ff]ig|[Ff]igure|[Tt]able|[Ss]heet)[_:-]?[1-9]\d{0,6}"
    r"(?:[:,-](?:[Rr]ow|[Cc]ol|[Ll]ine)?[_:-]?[1-9]\d{0,6})?)"
)
_STRICT_COORD_RE = re.compile(
    rf"^(?:doi:10\.\d{{4,9}}/[A-Za-z0-9._;()/:+-]{{1,80}}|(?:[A-Za-z0-9.-]{{1,32}}[:!])?{_STRICT_COORD_BODY})$"
)
_MAP_URL_RE = re.compile(r"https?://[^\s\"'<>|`（）「」、。]+")
_BARE_DOI_RE = re.compile(r"(?<![A-Za-z0-9/.-])(?:doi:\s*)?(10\.\d{4,9}/[^\s\"'<>|`（）「」、，,;。]+)", re.I)
VALID_DECIDED_STATUSES = frozenset({STATUS_PASSED, STATUS_NO_OPEN_DATA, STATUS_ANOMALY})
_MAP_NAME_SEP = re.compile(r"[、,，・／]+|\s+")
_MAP_EXT_ALT = re.compile(r"^(.+?)\.(\w+)((?:/\.\w+)+)$")
_DARWIN_SYSTEM_SYMLINKS = frozenset({"/var", "/tmp", "/etc"})

_MASK32 = 0xFFFFFFFF
_MASK64 = (1 << 64) - 1
_MASK128 = (1 << 128) - 1


class CheckUsageError(ValueError):
    """引数・ファイル境界・破損 JSON など、検査そのものを開始できない実行エラー（終了コード 2）。"""


# ---------------------------------------------------------------------------
# 1. 表示整形・時刻・ファイル安全境界
# ---------------------------------------------------------------------------

def format_integrity_line(entry_or_none: dict | str | None) -> str:
    """論文 1 件のデータ整合性ステータスを UI・検証共通の 1 行へ整形する。"""
    if isinstance(entry_or_none, str):
        text = entry_or_none.strip()
        if not text:
            return f"データ整合性: {STATUS_LABELS[STATUS_UNCHECKED]}"
        return text if text.startswith("データ整合性:") else f"データ整合性: {text}"
    if not isinstance(entry_or_none, dict):
        return f"データ整合性: {STATUS_LABELS[STATUS_UNCHECKED]}"

    status = entry_or_none.get("status") or STATUS_UNCHECKED
    if status == STATUS_UNCHECKED:
        return f"データ整合性: {STATUS_LABELS[STATUS_UNCHECKED]}"
    if status == STATUS_NO_OPEN_DATA:
        return f"データ整合性: {STATUS_LABELS[STATUS_NO_OPEN_DATA]}"
    if status == STATUS_PASSED:
        labels = entry_or_none.get("checked_labels")
        if not isinstance(labels, list) or not labels:
            items = entry_or_none.get("checked_items") or []
            labels = [CHECK_ITEM_LABELS.get(str(i), str(i)) for i in items]
        if labels:
            return f"データ整合性: {STATUS_LABELS[STATUS_PASSED]}（{'・'.join(str(x) for x in labels)}）"
        return f"データ整合性: {STATUS_LABELS[STATUS_PASSED]}"
    if status == STATUS_ANOMALY:
        anomalies = entry_or_none.get("anomalies") or []
        parts: list[str] = []
        for item in anomalies[:3]:
            if not isinstance(item, dict):
                continue
            loc = str(item.get("location") or "").strip()
            detail = str(item.get("detail") or item.get("check") or "").strip()
            if loc and detail:
                parts.append(f"{loc}: {detail}")
            elif detail or loc:
                parts.append(detail or loc)
        if len(anomalies) > 3:
            parts.append(f"ほか {len(anomalies) - 3} 件")
        summary = " / ".join(parts) if parts else "詳細記録あり"
        return f"データ整合性: {STATUS_LABELS[STATUS_ANOMALY]}（{summary}）"
    return f"データ整合性: {STATUS_LABELS[STATUS_UNCHECKED]}"


def _now_iso(now: str | None) -> str:
    if now is not None:
        try:
            _dt.datetime.fromisoformat(now.replace("Z", "+00:00"))
        except ValueError as exc:
            raise CheckUsageError(f"--now が ISO8601 日時でない: {now}") from exc
        return now
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


def _ensure_no_symlink_components(path: Path, *, check_leaf: bool = True) -> None:
    """対象ファイルおよび実在する親ディレクトリに symlink が含まれないことを検証する。"""
    if check_leaf and path.is_symlink():
        raise CheckUsageError(f"symlink は許可しない: {path}")
    abs_path = Path(os.path.abspath(path))
    check_nodes = [abs_path, *abs_path.parents] if check_leaf else list(abs_path.parents)
    for node in check_nodes:
        if str(node) == node.anchor:
            continue
        if sys.platform == "darwin" and str(node) in _DARWIN_SYSTEM_SYMLINKS:
            continue
        if node.is_symlink():
            raise CheckUsageError(f"symlink を含むパスは許可しない: {node}")
    if sys.platform != "darwin":
        probe = abs_path if check_leaf else abs_path.parent
        if probe.exists() and str(probe) != os.path.realpath(probe):
            raise CheckUsageError(f"symlink を経由するパスは許可しない: {path}")


def _require_topic_dir(topic: Path) -> Path:
    _ensure_no_symlink_components(topic, check_leaf=True)
    if not topic.exists() or not topic.is_dir():
        raise CheckUsageError(f"トピックフォルダが存在しない: {topic}")
    real_topic = Path(os.path.realpath(topic))
    for name in (CHECKS_FILE, CHECKS_LOCK):
        child = real_topic / name
        if child.is_symlink():
            raise CheckUsageError(f"{name} が symlink: {child}")
        if os.path.realpath(child.parent) != str(real_topic):
            raise CheckUsageError(f"{name} の親ディレクトリが一致しない: {child}")
    return real_topic


def _read_regular_bytes_nofollow(path: Path, max_bytes: int = MAX_FILE_BYTES) -> bytes:
    """親ディレクトリの symlink 検査と O_NOFOLLOW + fstat で TOCTOU を防ぎつつ通常ファイルを読む。"""
    _ensure_no_symlink_components(path, check_leaf=True)
    abs_path = Path(os.path.abspath(path))
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_BINARY", 0)
    )
    dir_fd: int | None = None
    fd = -1
    try:
        if os.name == "posix" and hasattr(os, "O_DIRECTORY"):
            dir_flags = (
                os.O_RDONLY
                | os.O_DIRECTORY
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_CLOEXEC", 0)
            )
            try:
                dir_fd = os.open(abs_path.parent, dir_flags)
                fd = os.open(abs_path.name, flags, dir_fd=dir_fd)
            except OSError as exc:
                import errno as _errno
                if exc.errno in (getattr(_errno, "ELOOP", -1), getattr(_errno, "EMLINK", -1)):
                    raise CheckUsageError(f"symlink は許可しない: {path}") from exc
                raise CheckUsageError(f"ファイルを読めない: {path} ({exc})") from exc
        else:
            try:
                fd = os.open(abs_path, flags)
            except OSError as exc:
                import errno as _errno
                if exc.errno in (getattr(_errno, "ELOOP", -1), getattr(_errno, "EMLINK", -1)):
                    raise CheckUsageError(f"symlink は許可しない: {path}") from exc
                raise CheckUsageError(f"ファイルを読めない: {path} ({exc})") from exc
    finally:
        if dir_fd is not None:
            os.close(dir_fd)

    try:
        st = os.fstat(fd)
        if stat.S_ISLNK(st.st_mode):
            raise CheckUsageError(f"symlink は許可しない: {path}")
        if not stat.S_ISREG(st.st_mode):
            raise CheckUsageError(f"通常ファイルではない: {path}")
        if st.st_size > max_bytes:
            raise CheckUsageError(f"ファイルサイズが上限 {max_bytes} バイトを超過: {path}")
    except Exception:
        os.close(fd)
        raise

    with os.fdopen(fd, "rb") as fh:
        data = fh.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise CheckUsageError(f"ファイルサイズが上限 {max_bytes} バイトを超過: {path}")
    return data


def _read_regular_file(path: Path, *, max_bytes: int = MAX_FILE_BYTES) -> bytes:
    """symlink・特殊ファイル・巨大ファイルを拒否しつつ通常ファイルのバイト列を読む。"""
    return _read_regular_bytes_nofollow(path, max_bytes=max_bytes)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# 2. paper-checks.json・fetch-log.jsonl・candidates.jsonl の読取・保存と参照
# ---------------------------------------------------------------------------

def _read_jsonl_safe(path: Path) -> list[dict]:
    """fetch-log.jsonl / candidates.jsonl の既存行を読む（壊れた行があっても全体は止めない）。"""
    if not path.exists() or path.is_symlink() or not path.is_file():
        return []
    try:
        raw = _read_regular_file(path, max_bytes=64 * 1024 * 1024)
    except CheckUsageError:
        return []
    rows: list[dict] = []
    for line in raw.split(b"\n"):
        if not line.strip():
            continue
        try:
            obj = json.loads(line.rstrip(b"\r").decode("utf-8"))
        except (ValueError, RecursionError):
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


def load_paper_checks(topic: Path) -> dict:
    """<topic>/paper-checks.json を読む。未作成なら空構造を返し、破損時は CheckUsageError。"""
    path = topic / CHECKS_FILE
    if path.is_symlink():
        raise CheckUsageError(f"{CHECKS_FILE} が symlink")
    if os.path.realpath(path.parent) != os.path.realpath(topic):
        raise CheckUsageError(f"{CHECKS_FILE} の親ディレクトリが一致しない: {path}")
    if not path.exists():
        return {"schema_version": SCHEMA_VERSION, "updated_at": None, "papers": {}}
    raw = _read_regular_bytes_nofollow(path)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError, UnicodeDecodeError) as exc:
        raise CheckUsageError(f"{CHECKS_FILE} が破損している: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("papers"), dict):
        raise CheckUsageError(f"{CHECKS_FILE} の形式が不正（papers オブジェクトが無い）")
    for k, entry in data["papers"].items():
        st = entry.get("status") if isinstance(entry, dict) else None
        if not isinstance(entry, dict) or not isinstance(st, str) or st not in STATUS_LABELS:
            raise CheckUsageError(f"{CHECKS_FILE} のエントリ {k!r} の status が不正です")
    return data


def _clean_trailing_punct(token: str) -> str:
    u = token.rstrip(".,;:")
    while u.endswith(")") and u.count(")") > u.count("("):
        u = u[:-1]
    return u


def _extract_dois_from_value(val: object) -> list[str]:
    """URL や裸 DOI・doi: 表記を含む文字列から正規化 DOI を元の出現位置順にすべて抽出する。"""
    if not isinstance(val, str) or not val.strip():
        return []
    text = val.strip()
    positioned: list[tuple[int, str]] = []
    chars = list(text)
    for m in _MAP_URL_RE.finditer(text):
        u = _clean_trailing_punct(m.group(0))
        d = fetch.extract_doi(u) or fetch.normalize_doi(u)
        if d:
            positioned.append((m.start(), d))
        for idx in range(m.start(), m.end()):
            chars[idx] = " "
    rem = "".join(chars)
    for m in _BARE_DOI_RE.finditer(rem):
        raw_d = _clean_trailing_punct(m.group(1))
        d = fetch.normalize_doi(raw_d) or fetch.extract_doi(raw_d)
        if d:
            positioned.append((m.start(), d))
    positioned.sort(key=lambda x: x[0])
    found: list[str] = []
    for _pos, d in positioned:
        if d not in found:
            found.append(d)
    if not found:
        direct = fetch.extract_doi(text) or fetch.normalize_doi(text)
        if direct:
            found.append(direct)
    return found


def _doi_from_record(rec: dict) -> str | None:
    """fetch-log / candidates の 1 行から明示的な DOI を抽出する。"""
    for key in ("doi", "DOI", "origin", "url"):
        dois = _extract_dois_from_value(rec.get(key))
        if dois:
            return dois[0]
    return None


def _all_dois_from_record(rec: dict) -> list[str]:
    """fetch-log / candidates の 1 行から含まれる全正規化 DOI を抽出する。"""
    out: list[str] = []
    for key in ("doi", "DOI", "origin", "url"):
        for d in _extract_dois_from_value(rec.get(key)):
            if d not in out:
                out.append(d)
    return out


def _source_aliases(source_file: str | None) -> tuple[str | None, str | None]:
    if not isinstance(source_file, str) or not source_file.strip():
        return None, None
    cleaned = re.sub(r"^sources/", "", source_file.strip())
    return cleaned, Path(cleaned).stem


def _map_file_groups(cell: str) -> list[list[str]]:
    s = cell.replace("`", "")
    s = re.sub(r"（[^）]*）", " ", s)
    s = re.sub(r"(?<![\w.-])sources/", "", s)
    s = re.sub(r"\s*[/・、,，]\s*(?=\.\w+(?![\w.]))", "/", s)
    groups: list[list[str]] = []
    for token in _MAP_NAME_SEP.split(s):
        m = _MAP_EXT_ALT.match(token)
        if m:
            names = [f"{m.group(1)}.{m.group(2)}"] + [m.group(1) + e for e in re.findall(r"/(\.\w+)", m.group(3))]
        else:
            names = [token] + (token.split("/") if "/" in token else [])
        names = [n for n in names if re.search(r"\.\w+$", n)]
        if names:
            groups.append(names)
    return groups


def extract_map_cell_urls(cell_text: str) -> list[tuple[str, str | None]]:
    """map.md の URL 欄から HTTP(S) URL と裸 DOI / doi: 表記を元の出現位置順に (URL, 正規化DOI) として抽出する。"""
    if not isinstance(cell_text, str) or not cell_text.strip():
        return []
    positioned: list[tuple[int, str, str | None]] = []
    chars = list(cell_text)
    for m in _MAP_URL_RE.finditer(cell_text):
        u = _clean_trailing_punct(m.group(0))
        u_dois = _extract_dois_from_value(u)
        positioned.append((m.start(), u, u_dois[0] if u_dois else None))
        for idx in range(m.start(), m.end()):
            chars[idx] = " "
    rem = "".join(chars)
    for m in _BARE_DOI_RE.finditer(rem):
        raw_d = _clean_trailing_punct(m.group(1))
        d = fetch.normalize_doi(raw_d) or fetch.extract_doi(raw_d)
        if d:
            positioned.append((m.start(), f"https://doi.org/{d}", d))
    positioned.sort(key=lambda x: x[0])
    return [(u, d_opt) for _pos, u, d_opt in positioned]


def deduplicate_map_cell_urls(ordered: list[tuple[str, str | None]]) -> list[str]:
    """(URL, 正規化DOI) 列から同一 DOI および同一 URL の重複を順序維持で除去する。"""
    urls: list[str] = []
    seen_dois: set[str] = set()
    for u, d_opt in ordered:
        if d_opt is not None:
            if d_opt in seen_dois:
                continue
            seen_dois.add(d_opt)
        elif u in urls:
            continue
        urls.append(u)
    return urls


def _iter_map_md_pairs(topic: Path) -> list[tuple[list[str], str]]:
    """map.md の表行から (ファイル名グループ, URL) の組を抽出する。"""
    map_path = topic / "map.md"
    if not map_path.exists() or map_path.is_symlink() or not map_path.is_file():
        return []
    try:
        raw_text = _read_regular_bytes_nofollow(map_path, max_bytes=16 * 1024 * 1024).decode("utf-8", errors="replace")
        text = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    except (CheckUsageError, OSError):
        return []
    out: list[tuple[list[str], str]] = []
    for head in re.finditer(r"^\|[^\n]*\|[ \t]*$", text, re.M):
        cols = [c.strip() for c in head.group(0).strip().strip("|").split("|")]
        if "ファイル" not in cols or "元の URL" not in cols:
            continue
        fi, ui = cols.index("ファイル"), cols.index("元の URL")
        for line in text[head.end():].lstrip("\n").split("\n")[1:]:
            if not line.strip():
                continue
            if not line.startswith("|"):
                break
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if len(cells) <= max(fi, ui):
                continue
            groups = _map_file_groups(cells[fi])
            ordered = extract_map_cell_urls(cells[ui])
            raw_ordered_urls = [u for u, _d in ordered]
            if len(groups) > 1 and len(raw_ordered_urls) == len(groups):
                out.extend(zip(groups, raw_ordered_urls))
                continue
            urls = deduplicate_map_cell_urls(ordered)
            if len(groups) == 1:
                out.extend((groups[0], u) for u in urls)
            elif len(urls) == 1:
                out.extend((g, urls[0]) for g in groups)
            elif urls and len(urls) == len(groups):
                out.extend(zip(groups, urls))
            elif urls and groups:
                out.extend((g, u) for g in groups for u in urls)
    return out


def _collect_map_md_urls(topic: Path, sf: str | None, stem: str | None) -> tuple[list[str], list[str]]:
    """map.md の表から、sf 一致と stem 一致に紐づく URL 一覧を返す。"""
    exact_urls: list[str] = []
    stem_urls: list[str] = []
    wanted = {sf, Path(sf).name} if sf else set()
    for names, u in _iter_map_md_pairs(topic):
        if wanted and any(n in wanted for n in names):
            if u not in exact_urls:
                exact_urls.append(u)
        elif stem and any("*" not in n and Path(n).stem == stem for n in names):
            if u not in stem_urls:
                stem_urls.append(u)
    return exact_urls, stem_urls


def _collect_source_doi_groups(
    topic_dir: Path,
    sf: str | None,
    stem: str | None,
) -> tuple[list[str], list[str]]:
    """fetch-log / candidates / map.md から (sf完全一致DOI一覧, stem/name一致DOI一覧) を返す。"""
    exact_dois: list[str] = []
    stem_dois: list[str] = []
    if not sf and not stem:
        return exact_dois, stem_dois
    for fname in ("fetch-log.jsonl", "candidates.jsonl"):
        for rec in _read_jsonl_safe(topic_dir / fname):
            rec_dois = _all_dois_from_record(rec)
            if not rec_dois:
                continue
            rsf, rstem = _source_aliases(rec.get("file"))
            rname = rec.get("name") if isinstance(rec.get("name"), str) and rec.get("name") else rstem
            if sf and rsf and (rsf == sf or Path(rsf).name == Path(sf).name):
                for d in rec_dois:
                    if d not in exact_dois:
                        exact_dois.append(d)
            elif stem and (rstem == stem or rname == stem):
                for d in rec_dois:
                    if d not in stem_dois:
                        stem_dois.append(d)
    map_exact, map_stem = _collect_map_md_urls(topic_dir, sf, stem)
    for u in map_exact:
        for d in _extract_dois_from_value(u):
            if d not in exact_dois:
                exact_dois.append(d)
    for u in map_stem:
        for d in _extract_dois_from_value(u):
            if d not in stem_dois:
                stem_dois.append(d)
    checks_path = topic_dir / CHECKS_FILE
    if checks_path.exists() or checks_path.is_symlink():
        for entry in load_paper_checks(topic_dir)["papers"].values():
            if not isinstance(entry, dict):
                continue
            edoi = fetch.normalize_doi(str(entry.get("doi") or ""))
            if not edoi:
                continue
            esf, estem = _source_aliases(entry.get("source_file"))
            ename = entry.get("name") if isinstance(entry.get("name"), str) and entry.get("name") else estem
            if sf and esf and (esf == sf or Path(esf).name == Path(sf).name):
                if edoi not in exact_dois:
                    exact_dois.append(edoi)
            elif stem and (estem == stem or ename == stem):
                if edoi not in stem_dois:
                    stem_dois.append(edoi)
    return exact_dois, stem_dois


def _collect_topic_doi_index(topic: Path) -> tuple[dict[str, str], dict[str, str], list[dict]]:
    """トピック内の fetch-log.jsonl / candidates.jsonl から (file->doi, stem->doi, DOI付きレコード一覧) を作る。"""
    by_file: dict[str, str] = {}
    by_stem: dict[str, str] = {}
    doi_records: dict[str, dict] = {}

    for rec in _read_jsonl_safe(topic / "fetch-log.jsonl"):
        doi = _doi_from_record(rec)
        sf, stem = _source_aliases(rec.get("file"))
        name = rec.get("name") if isinstance(rec.get("name"), str) and rec.get("name") else stem
        if doi:
            if sf:
                by_file[sf] = by_file[Path(sf).name] = doi
            if name:
                by_stem[name] = doi
            if stem:
                by_stem[stem] = doi
            doi_records[doi] = {
                "doi": doi,
                "name": name or doi_records.get(doi, {}).get("name"),
                "source_file": sf or doi_records.get(doi, {}).get("source_file"),
            }

    for rec in _read_jsonl_safe(topic / "candidates.jsonl"):
        doi = _doi_from_record(rec)
        if not doi:
            continue
        sf, stem = _source_aliases(rec.get("file"))
        name = rec.get("name") if isinstance(rec.get("name"), str) and rec.get("name") else stem
        if sf:
            by_file.setdefault(sf, doi)
            by_file.setdefault(Path(sf).name, doi)
        if name:
            by_stem.setdefault(name, doi)
        if stem:
            by_stem.setdefault(stem, doi)
        existing = doi_records.setdefault(doi, {"doi": doi, "name": None, "source_file": None})
        if name and not existing.get("name"):
            existing["name"] = name
        if sf and not existing.get("source_file"):
            existing["source_file"] = sf

    for names, u in _iter_map_md_pairs(topic):
        for doi in _extract_dois_from_value(u):
            existing = doi_records.setdefault(doi, {"doi": doi, "name": None, "source_file": None})
            for n in names:
                if "*" in n:
                    continue
                sf, stem = _source_aliases(n)
                if sf:
                    by_file.setdefault(sf, doi)
                    by_file.setdefault(Path(sf).name, doi)
                    if not existing.get("source_file"):
                        existing["source_file"] = sf
                if stem:
                    by_stem.setdefault(stem, doi)
                    if not existing.get("name"):
                        existing["name"] = stem

    return by_file, by_stem, list(doi_records.values())


def collect_reference_dois(
    topic_dir: Path,
    *,
    source_file: str | None = None,
    raw_urls: tuple[object, ...] | list[object] = (),
) -> list[str]:
    """明示 URL/DOI 群と source_file に紐づく fetch-log / candidates / map.md から全正規化 DOI を収集する。"""
    dois: list[str] = []

    def add_doi(d: str) -> None:
        if d and d not in dois:
            dois.append(d)

    for item in raw_urls:
        for d in _extract_dois_from_value(item):
            add_doi(d)

    sf, stem = _source_aliases(source_file)
    if sf or stem:
        exact_dois, stem_dois = _collect_source_doi_groups(topic_dir, sf, stem)
        for d in (*exact_dois, *stem_dois):
            add_doi(d)

    return dois


def resolve_paper_doi(
    topic_dir: Path,
    *,
    source_file: str | None = None,
    origin_or_url: str | None = None,
    doi: str | None = None,
) -> str | None:
    """与えられた参照情報とトピック記録から正規化 DOI を解決する。無ければ None。"""
    raw_urls = tuple(v for v in (doi, origin_or_url) if isinstance(v, str) and v.strip())
    dois = collect_reference_dois(topic_dir, source_file=source_file, raw_urls=raw_urls)
    return dois[0] if dois else None


def lookup_paper_integrity(
    topic_dir: Path,
    *,
    source_file: str | None = None,
    origin_or_url: str | None = None,
    urls: tuple[object, ...] | list[object] = (),
    doi: str | None = None,
) -> dict | None:
    """paper-checks.json から該当論文の検査記録を引く。複数キー不一致時は最も厳しい状態または矛盾異常を返す。"""
    path = topic_dir / CHECKS_FILE
    if not path.exists() and not path.is_symlink():
        return None
    data = load_paper_checks(topic_dir)
    papers = data["papers"]

    raw_urls = tuple(v for v in (doi, origin_or_url, *urls) if isinstance(v, str) and v.strip())
    cited_dois = collect_reference_dois(topic_dir, source_file=None, raw_urls=raw_urls)
    file_dois = collect_reference_dois(topic_dir, source_file=source_file, raw_urls=()) if source_file else []
    all_dois = list(dict.fromkeys([*cited_dois, *file_dois]))

    matched_by_key: dict[str, dict] = {}
    source_matched: list[dict] = []
    stem_matched: list[dict] = []
    unregistered_dois: list[str] = []

    def add_match(k: str, entry: dict) -> None:
        matched_by_key[k] = entry

    for d in all_dois:
        matched_doi = False
        key = f"doi:{d}"
        if key in papers and isinstance(papers[key], dict):
            add_match(key, papers[key])
            matched_doi = True
        for k, entry in papers.items():
            if isinstance(entry, dict) and fetch.normalize_doi(str(entry.get("doi") or "")) == d:
                add_match(k, entry)
                matched_doi = True
        if not matched_doi:
            unregistered_dois.append(d)

    sf, stem = _source_aliases(source_file)
    if sf:
        for key in (f"source:{sf}", f"source:{Path(sf).name}"):
            if key in papers and isinstance(papers[key], dict):
                add_match(key, papers[key])
                source_matched.append(papers[key])
        for k, entry in papers.items():
            if not isinstance(entry, dict):
                continue
            esf, _ = _source_aliases(entry.get("source_file"))
            if esf and (esf == sf or Path(esf).name == Path(sf).name):
                add_match(k, entry)
                if entry not in source_matched:
                    source_matched.append(entry)

    if stem:
        if f"name:{stem}" in papers and isinstance(papers[f"name:{stem}"], dict):
            add_match(f"name:{stem}", papers[f"name:{stem}"])
            stem_matched.append(papers[f"name:{stem}"])
        for k, entry in papers.items():
            if not isinstance(entry, dict):
                continue
            _, estem = _source_aliases(entry.get("source_file"))
            if entry.get("name") == stem or (estem and estem == stem):
                add_match(k, entry)
                if entry not in stem_matched:
                    stem_matched.append(entry)

    # source_file に紐づく登録 DOI と引用側指定 DOI の食い違いを検査し、別論文すり替えバイパスを封じる
    file_entries = source_matched or stem_matched
    source_registered_dois = {
        fetch.normalize_doi(str(e.get("doi") or ""))
        for e in file_entries
        if fetch.normalize_doi(str(e.get("doi") or ""))
    }
    expected_file_dois = source_registered_dois | set(file_dois)
    if source_file and cited_dois and expected_file_dois and any(d not in expected_file_dois for d in cited_dois):
        existing_anomalies: list[dict] = []
        for e in matched_by_key.values():
            for a in e.get("anomalies") or []:
                if isinstance(a, dict):
                    existing_anomalies.append(a)
        conflict_anom = {
            "check": "doi_mismatch",
            "location": sf or (stem or "quote"),
            "detail": "引用の DOI と原文ファイルの登録 DOI が矛盾しているため根拠として使用不可",
        }
        anomalies = [conflict_anom, *existing_anomalies]
        synth = {
            "key": (file_entries[0].get("key") if file_entries else f"source:{sf or stem}"),
            "name": stem,
            "source_file": sf,
            "doi": sorted(expected_file_dois)[0],
            "status": STATUS_ANOMALY,
            "status_label": STATUS_LABELS[STATUS_ANOMALY],
            "anomalies": anomalies,
        }
        synth["status_line"] = format_integrity_line(synth)
        return synth

    if not matched_by_key:
        return None

    # 通過済み DOI と未登録 DOI を併記して --strict-paper-check / --require-checked を抜けるバイパスを封じる
    for d_unreg in unregistered_dois:
        matched_by_key[f"__unregistered_doi__:{d_unreg}"] = {
            "key": f"doi:{d_unreg}",
            "name": stem,
            "source_file": sf,
            "doi": d_unreg,
            "status": STATUS_UNCHECKED,
            "status_label": STATUS_LABELS[STATUS_UNCHECKED],
            "status_line": format_integrity_line(None),
        }

    return max(
        matched_by_key.values(),
        key=lambda e: _STATUS_SEVERITY.get(str(e.get("status") or STATUS_UNCHECKED), 0),
    )


# ---------------------------------------------------------------------------
# 3. 表・XLSX パーサ（標準ライブラリのみ、Zip Bomb・XXE 防御つき）
# ---------------------------------------------------------------------------

class CellValue:
    """元の文字列表記（小数桁数の保持用）と数値解析結果を対で持つセル表現。"""

    __slots__ = ("raw", "num", "decimals", "sig_figs", "decimal_val")

    def __init__(self, raw: str) -> None:
        self.raw = raw
        self.num: float | None = None
        self.decimals: int = 0
        self.sig_figs: int = 0
        self.decimal_val: Decimal | None = None
        s = raw.strip()
        if not s or len(s) > MAX_NUM_LITERAL_LEN or not NUM_RE.fullmatch(s):
            return
        if "e" in s or "E" in s:
            exp_part = s.split("e", 1)[1] if "e" in s else s.split("E", 1)[1]
            try:
                if abs(int(exp_part)) > MAX_ABS_EXPONENT:
                    return
            except ValueError:
                return
        try:
            dec = Decimal(s)
        except (InvalidOperation, ValueError, OverflowError):
            return
        if not dec.is_finite():
            return
        exp = dec.as_tuple().exponent
        if not isinstance(exp, int) or abs(exp) > MAX_ABS_EXPONENT:
            return
        try:
            val = float(dec)
        except (OverflowError, ValueError):
            return
        if not math.isfinite(val):
            return
        self.decimal_val = dec
        self.num = val
        self.decimals = min(max(0, -exp), MAX_TRACKED_DECIMALS)
        mant = s.lstrip("+-").split("e", 1)[0].split("E", 1)[0].replace(".", "").lstrip("0")
        self.sig_figs = len(mant) if mant else 1


class SheetTable:
    """1 枚のシート（または CSV/JSON）を表す軽量表モデル。"""

    def __init__(self, name: str, headers: list[str], rows: list[list[CellValue]],
                 warnings: list[str] | None = None) -> None:
        self.name = name
        self.headers = headers
        self.rows = rows
        self.warnings = warnings or []

    def col_label(self, col_idx: int) -> str:
        if 0 <= col_idx < len(self.headers) and self.headers[col_idx]:
            lbl = self.headers[col_idx]
            if len(lbl) > MAX_HEADER_DISPLAY_LEN:
                return lbl[:MAX_HEADER_DISPLAY_LEN - 3] + "..."
            return lbl
        return f"col{col_idx + 1}"


def _decode_xml_bytes(data: bytes, label: str) -> str:
    """BOM や XML encoding 宣言を見てデコードし、DTD/ENTITY 宣言を解析前に拒否する。"""
    # UTF-32 LE の BOM（FF FE 00 00）は UTF-16 LE（FF FE）を接頭辞に持つため先に判定する。
    if data.startswith(b"\xff\xfe\x00\x00") or data.startswith(b"\x00\x00\xfe\xff"):
        text = data.decode("utf-32")
    elif data.startswith(b"\xff\xfe") or data.startswith(b"\xfe\xff"):
        text = data.decode("utf-16")
    elif data.startswith(b"\xef\xbb\xbf"):
        text = data[3:].decode("utf-8")
    else:
        m = XML_ENC_RE.search(data[:256])
        enc = m.group(1).decode("ascii", errors="ignore") if m else "utf-8"
        try:
            text = data.decode(enc)
        except (LookupError, UnicodeDecodeError):
            text = data.decode("utf-8")
    if DTD_RE.search(text):
        raise CheckUsageError(f"XML に禁止された DTD / ENTITY 宣言が含まれる: {label}")
    return text


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _col_ref_to_idx(letters: str) -> int:
    idx = 0
    for ch in letters:
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _rows_to_table(name: str, raw_rows: list[list[str]], warnings: list[str] | None = None) -> SheetTable:
    if not raw_rows:
        return SheetTable(name, [], [], warnings)
    if len(raw_rows) > MAX_TABLE_ROWS:
        raise CheckUsageError(f"表の行数が上限 {MAX_TABLE_ROWS} を超過: {name}")
    width = max(len(r) for r in raw_rows)
    if width > MAX_TABLE_COLS:
        raise CheckUsageError(f"表の列数が上限 {MAX_TABLE_COLS} を超過: {name}")
    if len(raw_rows) * width > MAX_TABLE_CELLS:
        raise CheckUsageError(f"表のセル数が上限 {MAX_TABLE_CELLS} を超過: {name}")
    padded = [r + [""] * (width - len(r)) for r in raw_rows]
    first = padded[0]
    has_header = len(padded) >= 2 and any(c.strip() and not NUM_RE.fullmatch(c.strip()) for c in first)
    if has_header:
        headers = [c.strip() or f"col{i + 1}" for i, c in enumerate(first)]
        data_rows = padded[1:]
    else:
        headers = [f"col{i + 1}" for i in range(width)]
        data_rows = padded
    cells = [[CellValue(c) for c in row] for row in data_rows]
    return SheetTable(name, headers, cells, warnings)


def _iter_delimited_rows_bounded(text: str, delim: str, label: str) -> list[list[str]]:
    """1 行 1,600 万カンマ等の巨大単一行を中間リスト確保前に遮断する RFC-4180 境界付き分割器。"""
    if not text:
        return []
    token_re = re.compile(f"[{re.escape(delim)}\r\n\"]")
    rows: list[list[str]] = []
    cur_row: list[str] = []
    cur_field: list[str] = []
    cur_len = 0
    in_quotes = False
    closed_quote = False
    at_field_start = True
    raw_cells = 0
    max_width = 0
    i = 0
    n = len(text)

    def push_row() -> None:
        nonlocal raw_cells, max_width, cur_row
        w = len(cur_row)
        if w > MAX_TABLE_COLS:
            raise CheckUsageError(f"表の列数が上限 {MAX_TABLE_COLS} を超過: {label}")
        if len(rows) + 1 > MAX_TABLE_ROWS:
            raise CheckUsageError(f"表の行数が上限 {MAX_TABLE_ROWS} を超過: {label}")
        max_width = max(max_width, w)
        raw_cells += w
        if raw_cells > MAX_TABLE_CELLS or (len(rows) + 1) * max_width > MAX_TABLE_CELLS:
            raise CheckUsageError(f"表のセル数が上限 {MAX_TABLE_CELLS} を超過: {label}")
        rows.append(cur_row)
        cur_row = []

    while i < n:
        if in_quotes:
            next_q = text.find('"', i)
            if next_q == -1:
                raise CheckUsageError(f"表の引用符が閉じられていない: {label}")
            seg_len = next_q - i
            if cur_len + seg_len > MAX_CELL_CHARS:
                raise CheckUsageError(f"表のセル文字数が上限 {MAX_CELL_CHARS} を超過: {label}")
            if seg_len:
                cur_field.append(text[i:next_q])
                cur_len += seg_len
            if next_q + 1 < n and text[next_q + 1] == '"':
                if cur_len + 1 > MAX_CELL_CHARS:
                    raise CheckUsageError(f"表のセル文字数が上限 {MAX_CELL_CHARS} を超過: {label}")
                cur_field.append('"')
                cur_len += 1
                i = next_q + 2
            else:
                in_quotes = False
                closed_quote = True
                i = next_q + 1
            continue

        m = token_re.search(text, i)
        if not m:
            if closed_quote and text[i:]:
                raise CheckUsageError(f"表の閉じ引用符の後ろに不正な文字がある: {label}")
            rem_len = n - i
            if cur_len + rem_len > MAX_CELL_CHARS:
                raise CheckUsageError(f"表のセル文字数が上限 {MAX_CELL_CHARS} を超過: {label}")
            cur_field.append(text[i:])
            cur_len += rem_len
            at_field_start = False
            i = n
            break

        pos = m.start()
        if pos > i:
            if closed_quote:
                raise CheckUsageError(f"表の閉じ引用符の後ろに不正な文字がある: {label}")
            seg_len = pos - i
            if cur_len + seg_len > MAX_CELL_CHARS:
                raise CheckUsageError(f"表のセル文字数が上限 {MAX_CELL_CHARS} を超過: {label}")
            cur_field.append(text[i:pos])
            cur_len += seg_len
            at_field_start = False
        ch = text[pos]
        if ch == '"':
            if at_field_start:
                in_quotes = True
                closed_quote = False
                at_field_start = False
            else:
                raise CheckUsageError(f"表のセル途中にエスケープされていない引用符がある: {label}")
            i = pos + 1
        elif ch == delim:
            cur_row.append("".join(cur_field))
            cur_field = []
            cur_len = 0
            closed_quote = False
            at_field_start = True
            if len(cur_row) >= MAX_TABLE_COLS:
                raise CheckUsageError(f"表の列数が上限 {MAX_TABLE_COLS} を超過: {label}")
            if raw_cells + len(cur_row) + 1 > MAX_TABLE_CELLS:
                raise CheckUsageError(f"表のセル数が上限 {MAX_TABLE_CELLS} を超過: {label}")
            i = pos + 1
        else:
            cur_row.append("".join(cur_field))
            cur_field = []
            cur_len = 0
            closed_quote = False
            at_field_start = True
            push_row()
            if ch == "\r" and pos + 1 < n and text[pos + 1] == "\n":
                i = pos + 2
            else:
                i = pos + 1

    if in_quotes:
        raise CheckUsageError(f"表の引用符が閉じられていない: {label}")
    if cur_row or cur_field or not at_field_start:
        cur_row.append("".join(cur_field))
        push_row()
    return rows


def _parse_delimited_file(path: Path, data: bytes) -> list[SheetTable]:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise CheckUsageError(f"UTF-8 として読めない表ファイル: {path} ({exc})") from exc
    ext = path.suffix.lower()
    if ext == ".tsv":
        delim = "\t"
    elif ext == ".csv":
        delim = ","
    else:
        sample = "\n".join(text[:16384].splitlines()[:10])
        try:
            delim = csv.Sniffer().sniff(sample, delimiters=",\t;|").delimiter
        except (csv.Error, ValueError):
            delim = "\t" if "\t" in sample else ","
    raw_rows = _iter_delimited_rows_bounded(text, delim, path.name)
    return [_rows_to_table(path.name, raw_rows)]


_JSON_OUTSIDE_RE = re.compile(r'["\[\]{},]')


def _check_json_budget(raw_utf8: str, label: str) -> None:
    """json.loads の前に文字列外ネスト深度と構造トークン数を検査して DoS を防ぐ。"""
    depth = 0
    tokens = 0
    in_str = False
    i = 0
    n = len(raw_utf8)
    while i < n:
        if in_str:
            pos = raw_utf8.find('"', i)
            if pos == -1:
                break
            bs = 0
            k = pos - 1
            while k >= i and raw_utf8[k] == "\\":
                bs += 1
                k -= 1
            if bs % 2 == 0:
                in_str = False
            i = pos + 1
            continue
        m = _JSON_OUTSIDE_RE.search(raw_utf8, i)
        if not m:
            break
        pos = m.start()
        ch = raw_utf8[pos]
        if ch == '"':
            in_str = True
        elif ch in ("[", "{"):
            depth += 1
            if depth > MAX_JSON_DEPTH:
                raise CheckUsageError(f"JSON ネスト深度が上限 {MAX_JSON_DEPTH} を超過: {label}")
            tokens += 1
            if tokens > MAX_JSON_TOKENS:
                raise CheckUsageError(f"JSON 構造トークン数が上限 {MAX_JSON_TOKENS} を超過: {label}")
        elif ch in ("]", "}"):
            depth = max(0, depth - 1)
        else:
            tokens += 1
            if tokens > MAX_JSON_TOKENS:
                raise CheckUsageError(f"JSON 構造トークン数が上限 {MAX_JSON_TOKENS} を超過: {label}")
        i = pos + 1


def _parse_json_table(path: Path, data: bytes) -> list[SheetTable]:
    try:
        raw_utf8 = data.decode("utf-8")
        _check_json_budget(raw_utf8, path.name)
        obj = json.loads(raw_utf8)
    except CheckUsageError:
        raise
    except (RecursionError, ValueError, UnicodeDecodeError) as exc:
        raise CheckUsageError(f"JSON として読めないデータファイル: {path} ({exc})") from exc
    if isinstance(obj, list) and obj and all(isinstance(r, dict) for r in obj):
        if len(obj) > MAX_TABLE_ROWS:
            raise CheckUsageError(f"JSON 表の行数が上限 {MAX_TABLE_ROWS} を超過: {path.name}")
        header_map: dict[str, None] = {}
        for r in obj:
            for k in r.keys():
                header_map.setdefault(str(k), None)
                if len(header_map) > MAX_TABLE_COLS:
                    raise CheckUsageError(f"JSON 表の列数が上限 {MAX_TABLE_COLS} を超過: {path.name}")
        headers = list(header_map)
        if len(obj) * len(headers) > MAX_TABLE_CELLS:
            raise CheckUsageError(f"JSON 表のセル数が上限 {MAX_TABLE_CELLS} を超過: {path.name}")
        rows = [[CellValue("" if r.get(h) is None else str(r.get(h))) for h in headers] for r in obj]
        return [SheetTable(path.name, headers, rows)]
    if isinstance(obj, dict) and obj and all(isinstance(v, list) for v in obj.values()):
        headers = [str(k) for k in obj.keys()]
        if len(headers) > MAX_TABLE_COLS:
            raise CheckUsageError(f"JSON 表の列数が上限 {MAX_TABLE_COLS} を超過: {path.name}")
        max_len = max((len(v) for v in obj.values()), default=0)
        if max_len > MAX_TABLE_ROWS:
            raise CheckUsageError(f"JSON 表の行数が上限 {MAX_TABLE_ROWS} を超過: {path.name}")
        if max_len * len(headers) > MAX_TABLE_CELLS:
            raise CheckUsageError(f"JSON 表のセル数が上限 {MAX_TABLE_CELLS} を超過: {path.name}")
        rows = []
        for idx in range(max_len):
            rows.append([CellValue("" if idx >= len(obj[h]) or obj[h][idx] is None else str(obj[h][idx]))
                         for h in headers])
        return [SheetTable(path.name, headers, rows)]
    return []


def _read_zip_entry(zf: zipfile.ZipFile, name: str, budget: list[int]) -> bytes:
    """展開サイズの合計予算を守りながら ZIP エントリを 1 つ読む。"""
    try:
        info = zf.getinfo(name)
    except KeyError as exc:
        raise CheckUsageError(f"XLSX に必要なエントリが無い: {name}") from exc
    if info.file_size > budget[0]:
        raise CheckUsageError(f"XLSX の展開サイズが上限 {MAX_FILE_BYTES} バイトを超過")
    with zf.open(info, "r") as stream:
        data = stream.read(budget[0] + 1)
    if len(data) > budget[0]:
        raise CheckUsageError(f"XLSX の展開サイズが上限 {MAX_FILE_BYTES} バイトを超過")
    budget[0] -= len(data)
    return data


def _parse_xml_bounded(xml_text: str, label: str, elem_budget: list[int]) -> ET.Element:
    """DOM 全件構築前にストリームで要素数とネスト深度を制限し、`<x/>` 連続 XML のメモリ膨張を防ぐ。"""
    parser = ET.XMLPullParser(events=("start", "end"))
    depth = 0
    root: ET.Element | None = None
    chunk_size = 65_536
    for off in range(0, len(xml_text), chunk_size):
        parser.feed(xml_text[off:off + chunk_size])
        for event, elem in parser.read_events():
            if event == "start":
                if root is None:
                    root = elem
                depth += 1
                if depth > MAX_XML_DEPTH:
                    raise CheckUsageError(f"XLSX XML のネスト深度が上限 {MAX_XML_DEPTH} を超過: {label}")
                elem_budget[0] -= 1
                if elem_budget[0] < 0:
                    raise CheckUsageError(f"XLSX XML の総要素数が上限 {MAX_XML_ELEMENTS} を超過: {label}")
            elif event == "end":
                depth -= 1
    closed_root = parser.close()
    for event, elem in parser.read_events():
        if event == "start":
            if root is None:
                root = elem
            depth += 1
            if depth > MAX_XML_DEPTH:
                raise CheckUsageError(f"XLSX XML のネスト深度が上限 {MAX_XML_DEPTH} を超過: {label}")
            elem_budget[0] -= 1
            if elem_budget[0] < 0:
                raise CheckUsageError(f"XLSX XML の総要素数が上限 {MAX_XML_ELEMENTS} を超過: {label}")
        elif event == "end":
            depth -= 1
    if isinstance(closed_root, ET.Element):
        return closed_root
    if root is not None:
        return root
    raise CheckUsageError(f"XLSX XML のルート要素が無い: {label}")


def _parse_xlsx_file(path: Path, data: bytes) -> tuple[list[SheetTable], list[dict]]:
    """標準ライブラリのみで XLSX を読み、数値表と揮発性乱数数式の異常を同時に返す。"""
    anomalies: list[dict] = []
    tables: list[SheetTable] = []
    try:
        with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
            infos = zf.infolist()
            if len(infos) > MAX_ZIP_ENTRIES:
                raise CheckUsageError(f"XLSX のエントリ数が上限 {MAX_ZIP_ENTRIES} を超過: {path}")
            if sum(max(0, i.file_size) for i in infos) > MAX_FILE_BYTES:
                raise CheckUsageError(f"XLSX の合計サイズが上限 {MAX_FILE_BYTES} バイトを超過: {path}")

            budget = [MAX_FILE_BYTES]
            elem_budget = [MAX_XML_ELEMENTS]
            names_set = set(zf.namelist())
            shared_strings: list[str] = []
            if "xl/sharedStrings.xml" in names_set:
                ss_xml = _decode_xml_bytes(_read_zip_entry(zf, "xl/sharedStrings.xml", budget), "xl/sharedStrings.xml")
                ss_root = _parse_xml_bounded(ss_xml, "xl/sharedStrings.xml", elem_budget)
                for si in ss_root:
                    if _local_tag(si.tag) == "si":
                        shared_strings.append("".join(el.text or "" for el in si.iter() if _local_tag(el.tag) == "t"))

            rels_map: dict[str, str] = {}
            if "xl/_rels/workbook.xml.rels" in names_set:
                rels_xml = _decode_xml_bytes(
                    _read_zip_entry(zf, "xl/_rels/workbook.xml.rels", budget), "xl/_rels/workbook.xml.rels")
                rels_root = _parse_xml_bounded(rels_xml, "xl/_rels/workbook.xml.rels", elem_budget)
                for rel in rels_root:
                    if _local_tag(rel.tag) == "Relationship":
                        rid = rel.attrib.get("Id")
                        target = rel.attrib.get("Target", "")
                        if rid and target:
                            norm_target = target.lstrip("/") if target.startswith("/") else f"xl/{target}"
                            norm_target = os.path.normpath(norm_target).replace("\\", "/")
                            if not norm_target.startswith("xl/"):
                                raise CheckUsageError(f"XLSX の内部参照が境界外: {target}")
                            rels_map[rid] = norm_target

            sheet_specs: list[tuple[str, str, str]] = []
            if "xl/workbook.xml" in names_set:
                wb_xml = _decode_xml_bytes(_read_zip_entry(zf, "xl/workbook.xml", budget), "xl/workbook.xml")
                wb_root = _parse_xml_bounded(wb_xml, "xl/workbook.xml", elem_budget)
                for idx, el in enumerate(wb_root.iter(), start=1):
                    if _local_tag(el.tag) != "sheet":
                        continue
                    sname = el.attrib.get("name") or f"Sheet{idx}"
                    state = el.attrib.get("state") or "visible"
                    rid = next((v for k, v in el.attrib.items() if _local_tag(k) == "id"), "")
                    target = rels_map.get(rid) or f"xl/worksheets/sheet{len(sheet_specs) + 1}.xml"
                    sheet_specs.append((sname, state, target))

            if not sheet_specs:
                for member in sorted(names_set):
                    if member.startswith("xl/worksheets/sheet") and member.endswith(".xml"):
                        sheet_specs.append((Path(member).stem, "visible", member))

            total_cells = 0
            total_dense_cells = 0
            for sname, state, target in sheet_specs:
                if target not in names_set:
                    continue
                sheet_warnings = [f"隠しシートを検出: {sname} (state={state})"] if state in ("hidden", "veryHidden") else []
                sh_xml = _decode_xml_bytes(_read_zip_entry(zf, target, budget), target)
                sh_root = _parse_xml_bounded(sh_xml, target, elem_budget)
                grid: dict[int, dict[int, str]] = {}
                max_col = -1
                max_row = -1
                seq_row = 0
                sheet_cells = 0
                for el in sh_root.iter():
                    if _local_tag(el.tag) != "row":
                        continue
                    r_attr = el.attrib.get("r")
                    if r_attr and r_attr.isdigit():
                        r_num = int(r_attr)
                        if r_num <= 0 or r_num > MAX_TABLE_ROWS:
                            raise CheckUsageError(f"XLSX 行番号が上限 {MAX_TABLE_ROWS} を超過: {path.name}:{sname}!row={r_attr}")
                        row_idx = r_num - 1
                    else:
                        row_idx = seq_row
                        if row_idx + 1 > MAX_TABLE_ROWS:
                            raise CheckUsageError(f"XLSX 行数が上限 {MAX_TABLE_ROWS} を超過: {path.name}:{sname}")
                    seq_row = row_idx + 1
                    max_row = max(max_row, row_idx)
                    seq_col = 0
                    row_dict = grid.setdefault(row_idx, {})
                    for c_el in el:
                        if _local_tag(c_el.tag) != "c":
                            continue
                        ref = c_el.attrib.get("r") or ""
                        m = CELL_REF_RE.fullmatch(ref.upper())
                        col_idx = _col_ref_to_idx(m.group(1)) if m else seq_col
                        if col_idx < 0 or col_idx + 1 > MAX_TABLE_COLS:
                            raise CheckUsageError(
                                f"XLSX 列番号が上限 {MAX_TABLE_COLS} を超過: {path.name}:{sname}!{ref or col_idx + 1}"
                            )
                        if m:
                            ref_row = int(m.group(2))
                            if ref_row <= 0 or ref_row > MAX_TABLE_ROWS:
                                raise CheckUsageError(
                                    f"XLSX 行番号が上限 {MAX_TABLE_ROWS} を超過: {path.name}:{sname}!{ref}"
                                )
                        seq_col = col_idx + 1
                        max_col = max(max_col, col_idx)
                        sheet_cells += 1
                        total_cells += 1
                        if sheet_cells > MAX_TABLE_CELLS or total_cells > MAX_TABLE_CELLS:
                            raise CheckUsageError(
                                f"XLSX セル数が上限 {MAX_TABLE_CELLS} を超過: {path.name}:{sname}"
                            )
                        ctype = c_el.attrib.get("t") or ""
                        formula_text = ""
                        val_text = ""
                        inline_text = ""
                        for child in c_el:
                            ctag = _local_tag(child.tag)
                            if ctag == "f" and child.text:
                                formula_text = child.text.strip()
                            elif ctag == "v" and child.text is not None:
                                val_text = child.text
                            elif ctag == "is":
                                inline_text = "".join(t.text or "" for t in child.iter() if _local_tag(t.tag) == "t")
                        if formula_text and VOLATILE_RAND_RE.search(formula_text):
                            coord = ref or f"R{row_idx + 1}C{col_idx + 1}"
                            anomalies.append({
                                "check": "volatile_random_formula",
                                "location": f"{path.name}:{sname}!{coord}",
                                "detail": f"揮発性乱数数式 ({formula_text}) がセルに設定されているため根拠として使用不可",
                            })
                        if ctype == "s" and val_text.isdigit():
                            sidx = int(val_text)
                            cell_str = shared_strings[sidx] if 0 <= sidx < len(shared_strings) else val_text
                        elif ctype == "inlineStr":
                            cell_str = inline_text
                        else:
                            cell_str = val_text
                        row_dict[col_idx] = cell_str

                if grid and max_col >= 0:
                    dense_area = (max_row + 1) * (max_col + 1)
                    grid_area = len(grid) * (max_col + 1)
                    total_dense_cells += grid_area
                    if dense_area > MAX_TABLE_CELLS or grid_area > MAX_TABLE_CELLS or total_dense_cells > MAX_TABLE_CELLS:
                        raise CheckUsageError(
                            f"XLSX 密展開セル数が上限 {MAX_TABLE_CELLS} を超過: {path.name}:{sname}"
                        )
                    raw_rows: list[list[str]] = []
                    for r_idx in sorted(grid):
                        r_map = grid[r_idx]
                        raw_rows.append([r_map.get(c_idx, "") for c_idx in range(max_col + 1)])
                    tables.append(_rows_to_table(f"{path.name}:{sname}", raw_rows, warnings=sheet_warnings))
                elif sheet_warnings:
                    tables.append(SheetTable(f"{path.name}:{sname}", [], [], warnings=sheet_warnings))
    except CheckUsageError:
        raise
    except (
        ET.ParseError, zipfile.BadZipFile, KeyError, ValueError,
        RecursionError, UnicodeDecodeError, RuntimeError, zlib.error, OSError,
    ) as exc:
        raise CheckUsageError(f"XLSX の解析に失敗: {path} ({exc})") from exc

    return tables, anomalies


def _load_data_file(path: Path) -> tuple[bytes, list[SheetTable], list[dict]]:
    data = _read_regular_file(path)
    ext = path.suffix.lower()
    if ext in (".csv", ".tsv", ".txt"):
        return data, _parse_delimited_file(path, data), []
    if ext == ".json":
        return data, _parse_json_table(path, data), []
    if ext == ".xlsx":
        tables, anomalies = _parse_xlsx_file(path, data)
        return data, tables, anomalies
    # 画像やバイナリ資料は重複ハッシュ検査のみを行い、表パースはしない
    return data, [], []


# ---------------------------------------------------------------------------
# 4. 決定論 PRNG 実装（NumPy PCG64 / MT19937 / Python random / R MT19937）
# ---------------------------------------------------------------------------

def _pcg64_seed_seq(seed: int) -> tuple[int, int]:
    """NumPy SeedSequence(seed).generate_state(4, uint64) を 32bit 演算で完全再現する。"""
    init_a, mult_a = 0x43B0D7E5, 0x931E8875
    init_b, mult_b = 0x8B51F9DD, 0x58F38DED
    mix_l, mix_r, xshift = 0xCA01F9DD, 0x4973F715, 16

    def hashmix(v: int, hc: int) -> tuple[int, int]:
        v = (v ^ hc) & _MASK32
        hc = (hc * mult_a) & _MASK32
        v = (v * hc) & _MASK32
        v ^= (v >> xshift)
        return v, hc

    def mix(x: int, y: int) -> int:
        res = ((mix_l * x) - (mix_r * y)) & _MASK32
        return res ^ (res >> xshift)

    pool = [0, 0, 0, 0]
    hc = init_a
    ent = [seed & _MASK32]
    for i in range(4):
        pool[i], hc = hashmix(ent[i] if i < len(ent) else 0, hc)
    for i_src in range(4):
        for i_dst in range(4):
            if i_src != i_dst:
                h, hc = hashmix(pool[i_src], hc)
                pool[i_dst] = mix(pool[i_dst], h)

    hc = init_b
    out32: list[int] = []
    for i in range(8):
        dv = pool[i % 4] ^ hc
        hc = (hc * mult_b) & _MASK32
        dv = (dv * hc) & _MASK32
        dv ^= (dv >> xshift)
        out32.append(dv)
    vals = [(out32[2 * k + 1] << 32) | out32[2 * k] for k in range(4)]
    return (vals[0] << 64) | vals[1], (vals[2] << 64) | vals[3]


def _numpy_pcg64_uniform(seed: int, n: int = PRNG_STREAM_LEN) -> tuple[float, ...]:
    initstate, initseq = _pcg64_seed_seq(seed)
    inc = ((initseq << 1) | 1) & _MASK128
    pcg_mult = (2549297995355413924 << 64) | 4865540595714422341
    state = 0
    state = (state * pcg_mult + inc) & _MASK128
    state = (state + initstate) & _MASK128
    state = (state * pcg_mult + inc) & _MASK128
    out: list[float] = []
    for _ in range(n):
        state = (state * pcg_mult + inc) & _MASK128
        xs = ((state >> 64) ^ state) & _MASK64
        rot = (state >> 122) & 63
        u64 = ((xs >> rot) | ((xs << ((-rot) & 63)) & _MASK64)) & _MASK64
        out.append((u64 >> 11) * (1.0 / 9007199254740992.0))
    return tuple(out)


def _mt19937_u32_stream(init_mt: list[int]):
    n_state, m_period = 624, 397
    matrix_a, upper_mask, lower_mask = 0x9908B0DF, 0x80000000, 0x7FFFFFFF
    mt = list(init_mt)
    mti = n_state

    def next_u32() -> int:
        nonlocal mti
        if mti >= n_state:
            for kk in range(n_state - m_period):
                y = (mt[kk] & upper_mask) | (mt[kk + 1] & lower_mask)
                mt[kk] = mt[kk + m_period] ^ (y >> 1) ^ (matrix_a if (y & 1) else 0)
            for kk in range(n_state - m_period, n_state - 1):
                y = (mt[kk] & upper_mask) | (mt[kk + 1] & lower_mask)
                mt[kk] = mt[kk + (m_period - n_state)] ^ (y >> 1) ^ (matrix_a if (y & 1) else 0)
            y = (mt[n_state - 1] & upper_mask) | (mt[0] & lower_mask)
            mt[n_state - 1] = mt[m_period - 1] ^ (y >> 1) ^ (matrix_a if (y & 1) else 0)
            mti = 0
        y = mt[mti]
        mti += 1
        y ^= (y >> 11)
        y ^= (y << 7) & 0x9D2C5680
        y ^= (y << 15) & 0xEFC60000
        y ^= (y >> 18)
        return y & _MASK32

    return next_u32


def _numpy_mt_state(seed: int) -> list[int]:
    mt = [seed & _MASK32]
    for i in range(1, 624):
        mt.append((1812433253 * (mt[i - 1] ^ (mt[i - 1] >> 30)) + i) & _MASK32)
    return mt


def _numpy_mt_uniform(seed: int, n: int = PRNG_STREAM_LEN) -> tuple[float, ...]:
    u32 = _mt19937_u32_stream(_numpy_mt_state(seed))
    return tuple(((u32() >> 5) * 67108864.0 + (u32() >> 6)) / 9007199254740992.0 for _ in range(n))


def _numpy_mt_gauss(seed: int, n: int = PRNG_STREAM_LEN) -> tuple[float, ...]:
    u32 = _mt19937_u32_stream(_numpy_mt_state(seed))

    def rk_double() -> float:
        return ((u32() >> 5) * 67108864.0 + (u32() >> 6)) / 9007199254740992.0

    out: list[float] = []
    cached: float | None = None
    for _ in range(n):
        if cached is not None:
            out.append(cached)
            cached = None
            continue
        while True:
            x1 = 2.0 * rk_double() - 1.0
            x2 = 2.0 * rk_double() - 1.0
            r2 = x1 * x1 + x2 * x2
            if 0.0 < r2 < 1.0:
                break
        factor = math.sqrt(-2.0 * math.log(r2) / r2)
        cached = factor * x1
        out.append(factor * x2)
    return tuple(out)


def _r_mt_uniform(seed: int, n: int = PRNG_STREAM_LEN) -> tuple[float, ...]:
    s = seed & _MASK32
    for _ in range(50):
        s = (69069 * s + 1) & _MASK32
    # R RNG.c と同じく 625 語生成し、mti=624 で上書きされる i_seed[0] を捨てて i_seed[1:625] を使う
    i_seed: list[int] = []
    for _ in range(625):
        s = (69069 * s + 1) & _MASK32
        i_seed.append(s)
    u32 = _mt19937_u32_stream(i_seed[1:625])
    return tuple(u32() * 2.3283064365386963e-10 for _ in range(n))


def _matlab_mt_rev_uniform(seed: int, n: int = PRNG_STREAM_LEN) -> tuple[float, ...]:
    u32 = _mt19937_u32_stream(_numpy_mt_state(seed))
    out: list[float] = []
    for _ in range(n):
        a = u32()
        b = u32()
        out.append(((b >> 5) * 67108864.0 + (a >> 6)) / 9007199254740992.0)
    return tuple(out)


@lru_cache(maxsize=1)
def _prng_catalog() -> tuple[tuple[str, int, tuple[float, ...]], ...]:
    entries: list[tuple[str, int, tuple[float, ...]]] = []
    for seed in COMMON_SEEDS:
        py_rng = random.Random(seed)
        entries.append(("NumPy PCG64 uniform", seed, _numpy_pcg64_uniform(seed)))
        entries.append(("NumPy/MATLAB MT19937 uniform", seed, _numpy_mt_uniform(seed)))
        entries.append(("MATLAB MT19937 uniform (rev)", seed, _matlab_mt_rev_uniform(seed)))
        entries.append(("NumPy MT19937 normal", seed, _numpy_mt_gauss(seed)))
        entries.append(("Python random.Random uniform", seed, tuple(py_rng.random() for _ in range(PRNG_STREAM_LEN))))
        entries.append(("R set.seed MT19937 uniform", seed, _r_mt_uniform(seed)))
    return tuple(entries)


# ---------------------------------------------------------------------------
# 5. 決定論チェック 7 項目
# ---------------------------------------------------------------------------

def _ulp_float(decimals: int) -> float:
    return 10.0 ** (-min(max(0, decimals), MAX_DECIMAL_PLACES))


def _is_arithmetic_sequence(vals: list[float], decs: list[int]) -> bool:
    """連番・等間隔時刻軸などの独立変数軸を偽陽性から除外するため、厳密な等差数列かを判定する。"""
    if len(vals) < 3:
        return True
    diffs = [vals[i + 1] - vals[i] for i in range(len(vals) - 1)]
    tol = max(_ulp_float(max(decs, default=0)), 1e-12) * 2.5
    return max(diffs) - min(diffs) <= tol


def _column_cells(table: SheetTable, col_idx: int) -> list[tuple[int, CellValue]]:
    out: list[tuple[int, CellValue]] = []
    for r_idx, row in enumerate(table.rows):
        if col_idx < len(row) and row[col_idx].num is not None:
            out.append((r_idx, row[col_idx]))
    return out


def _check_prng_seed_match(table: SheetTable) -> tuple[list[dict], int]:
    anomalies: list[dict] = []
    evaluated = 0
    if not table.rows:
        return anomalies, evaluated
    width = len(table.headers)
    catalog = _prng_catalog()

    for c_idx in range(width):
        col_cells = _column_cells(table, c_idx)
        if len(col_cells) < 6:
            continue
        vals = [c.num for _, c in col_cells]  # type: ignore[misc]
        decs = [c.decimals for _, c in col_cells]
        if len(set(vals)) < 6 or _is_arithmetic_sequence(vals, decs):
            continue

        w = min(len(col_cells), 8)
        win_cells = [c for _, c in col_cells[:w]]
        y = [c.num for c in win_cells]  # type: ignore[misc]
        span = max(y) - min(y)
        if span <= 0.0:
            continue
        if not all(c.decimals >= 3 or (c.sig_figs >= 4 and (0.5 * _ulp_float(c.decimals) / span) <= 1e-3)
                   for c in win_cells):
            continue
        evaluated += 1

        y_mean = sum(y) / w
        dy = [yk - y_mean for yk in y]
        matched = False
        for gen_name, seed, stream in catalog:
            if matched:
                break
            for offset in range(PRNG_OFFSET_LIMIT + 1):
                z = stream[offset:offset + w]
                if len(z) < w or z[0] == z[1]:
                    continue
                z_mean = sum(z) / w
                dz = [zk - z_mean for zk in z]
                s_zz = sum(d * d for d in dz)
                if s_zz <= 0.0:
                    continue
                s_zy = sum(dzk * dyk for dzk, dyk in zip(dz, dy))
                b = s_zy / s_zz
                if b == 0.0 or not math.isfinite(b):
                    continue
                a_ols = y_mean - b * z_mean
                # OLS の二乗平均は端の丸め境界で切片が少し偏るため、L∞ 中心切片も併せて試す
                offsets = [cell.num - b * zk for cell, zk in zip(win_cells, z)]  # type: ignore[operator]
                a_mid = 0.5 * (min(offsets) + max(offsets))
                ok = False
                for a in (a_ols, a_mid):
                    max_span_err = 0.0
                    cand_ok = True
                    for k, cell in enumerate(win_cells):
                        pred = a + b * z[k]
                        dk = min(cell.decimals, MAX_DECIMAL_PLACES)
                        tol = 0.51 * _ulp_float(dk)
                        if abs(cell.num - round(pred, dk)) > tol and abs(cell.num - pred) > tol:  # type: ignore[operator]
                            cand_ok = False
                            break
                        max_span_err = max(max_span_err, abs(cell.num - pred) / span)  # type: ignore[operator]
                        if max_span_err > 2e-3:
                            cand_ok = False
                            break
                    if cand_ok:
                        ok = True
                        break
                if ok:
                    anomalies.append({
                        "check": "prng_seed_match",
                        "location": f"{table.name}:{table.col_label(c_idx)}",
                        "detail": (
                            f"擬似乱数生成器 {gen_name} (seed={seed}, offset={offset}) のアフィン変換丸め列と"
                            f"先頭 {w} 点が一致したため根拠として使用不可"
                        ),
                    })
                    matched = True
                    break
    return anomalies, evaluated


def _fraction_info(cell: CellValue) -> tuple[str, str, int] | None:
    """小数部 4 桁以上かつ末尾が 0 埋めではないセルから (4桁接頭辞, 完全小数部, 符号付き整数部キー) を返す。"""
    if cell.decimal_val is None:
        return None
    s = cell.raw.strip().lstrip("+")
    if "." not in s or "e" in s or "E" in s:
        return None
    int_part, frac_part = s.split(".", 1)
    if len(frac_part) < 4 or frac_part.endswith("0"):
        return None
    return frac_part[:4], frac_part, int(int_part) if int_part not in ("", "-") else 0


def _check_fractional_duplication(table: SheetTable) -> tuple[list[dict], int]:
    anomalies: list[dict] = []
    evaluated = 0
    if not table.rows:
        return anomalies, evaluated
    width = len(table.headers)

    # 等差軸列（例: 0.1234, 1.1234, 2.1234）の誤検知を防ぐため、列単位で事前除外する
    arith_cols: set[int] = set()
    for c_idx in range(width):
        col_cells = _column_cells(table, c_idx)
        if len(col_cells) >= 3:
            vals = [c.num for _, c in col_cells]  # type: ignore[misc]
            decs = [c.decimals for _, c in col_cells]
            if _is_arithmetic_sequence(vals, decs):
                arith_cols.add(c_idx)

    # 1) 列ペア間の整数部定数シフト（値は異なるが小数部 4 桁以上が完全一致）
    col_fracs: list[dict[int, tuple[Decimal, str]]] = []
    for c_idx in range(width):
        mapping: dict[int, tuple[Decimal, str]] = {}
        if c_idx not in arith_cols:
            for r_idx, row in enumerate(table.rows):
                if c_idx >= len(row):
                    continue
                info = _fraction_info(row[c_idx])
                if info is not None and row[c_idx].decimal_val is not None:
                    mapping[r_idx] = (row[c_idx].decimal_val, info[1])
        col_fracs.append(mapping)

    for a_idx in range(width):
        if a_idx in arith_cols:
            continue
        for b_idx in range(a_idx + 1, width):
            if b_idx in arith_cols:
                continue
            common_rows = sorted(set(col_fracs[a_idx]) & set(col_fracs[b_idx]))
            if len(common_rows) < 4:
                continue
            evaluated += 1
            match_rows = [
                r for r in common_rows
                if col_fracs[a_idx][r][0] != col_fracs[b_idx][r][0]
                and col_fracs[a_idx][r][1] == col_fracs[b_idx][r][1]
            ]
            if len(match_rows) >= 4 and len(match_rows) * 2 >= len(common_rows):
                anomalies.append({
                    "check": "fractional_duplication",
                    "location": f"{table.name}:{table.col_label(a_idx)}<->{table.col_label(b_idx)}",
                    "detail": (
                        f"異なる値間で小数点以下4桁以上の小数部が {len(match_rows)}/{len(common_rows)} 行で"
                        "完全一致したため根拠として使用不可"
                    ),
                })

    # 2) 表全体での 4 桁小数部接頭辞の異常反復（異なる整数部を伴う k >= 4 かつ二項尾確率 < 1e-6）
    valid_cells: list[tuple[str, int, int, int]] = []
    for r_idx, row in enumerate(table.rows):
        for c_idx in range(width):
            if c_idx in arith_cols or c_idx >= len(row):
                continue
            info = _fraction_info(row[c_idx])
            if info is not None:
                valid_cells.append((info[0], info[2], r_idx, c_idx))

    total_m = len(valid_cells)
    if total_m >= 8:
        evaluated += 1
        by_prefix: dict[str, list[tuple[int, int, int]]] = {}
        for prefix, int_part, r_idx, c_idx in valid_cells:
            by_prefix.setdefault(prefix, []).append((int_part, r_idx, c_idx))
        log_p = math.log(1e-4)
        log_thresh = math.log(1e-6)
        for prefix, occs in by_prefix.items():
            distinct_ints = {ip for ip, _, _ in occs}
            k = len(distinct_ints)
            if k < 4:
                continue
            log_prob = (
                math.lgamma(total_m + 1) - math.lgamma(k + 1) - math.lgamma(total_m - k + 1)
                + k * log_p
            )
            if log_prob < log_thresh:
                sample_locs = ", ".join(
                    f"R{r_i + 1}:{table.col_label(c_i)}" for _, r_i, c_i in occs[:4]
                )
                anomalies.append({
                    "check": "fractional_duplication",
                    "location": f"{table.name}:frac=.{prefix}",
                    "detail": (
                        f"異なる整数部で同一の小数4桁接頭辞 '.{prefix}' が {k} 種出現"
                        f"（全体 {total_m} セル中, {sample_locs}）したため根拠として使用不可"
                    ),
                })
    return anomalies, evaluated


def _check_midpoint_interpolation(table: SheetTable) -> tuple[list[dict], int]:
    anomalies: list[dict] = []
    evaluated = 0
    if not table.rows:
        return anomalies, evaluated
    width = len(table.headers)

    non_arith_cols: list[int] = []
    for c_idx in range(width):
        col_cells = _column_cells(table, c_idx)
        if len(col_cells) < 5:
            continue
        vals = [c.num for _, c in col_cells]  # type: ignore[misc]
        decs = [c.decimals for _, c in col_cells]
        if not _is_arithmetic_sequence(vals, decs):
            non_arith_cols.append(c_idx)

    # 1) 横方向 3 反復組・3 列組の中点一致（最大 20 列まで全 3 組、それ以上は隣接 3 組）
    if len(non_arith_cols) >= 3:
        if len(non_arith_cols) <= 20:
            triples = [
                (non_arith_cols[i], non_arith_cols[j], non_arith_cols[k])
                for i in range(len(non_arith_cols))
                for j in range(i + 1, len(non_arith_cols))
                for k in range(j + 1, len(non_arith_cols))
            ]
        else:
            triples = [
                (non_arith_cols[i], non_arith_cols[i + 1], non_arith_cols[i + 2])
                for i in range(len(non_arith_cols) - 2)
            ]

        for c0, c1, c2 in triples:
            eligible = 0
            matched = 0
            for row in table.rows:
                cells = [row[c0], row[c1], row[c2]]
                if any(c.num is None for c in cells):
                    continue
                if not all(c.decimals >= 3 or c.sig_figs >= 4 for c in cells):
                    continue
                ordered = sorted(cells, key=lambda c: c.num)  # type: ignore[arg-type,return-value]
                s_min, s_mid, s_max = ordered[0].num, ordered[1].num, ordered[2].num
                ulp = max(_ulp_float(c.decimals) for c in cells)
                span = s_max - s_min  # type: ignore[operator]
                if span <= 0.0 or (span / ulp) < 200.0:
                    continue
                eligible += 1
                mid_ulp = _ulp_float(ordered[1].decimals)
                if abs(s_mid - (s_min + s_max) / 2.0) <= 0.51 * mid_ulp:  # type: ignore[operator]
                    matched += 1
            if eligible >= 5:
                evaluated += 1
            if eligible >= 5 and matched >= 5 and matched * 5 >= eligible * 4:
                cols_lbl = f"{table.col_label(c0)},{table.col_label(c1)},{table.col_label(c2)}"
                anomalies.append({
                    "check": "midpoint_interpolation",
                    "location": f"{table.name}:({cols_lbl})",
                    "detail": (
                        f"3列組の {matched}/{eligible} 行で中央値が残り2列の算術平均と一致したため"
                        "根拠として使用不可"
                    ),
                })

    # 2) 縦方向（時系列）の隔点補間
    for c_idx in non_arith_cols:
        col_cells = _column_cells(table, c_idx)
        if len(col_cells) < 9:
            continue
        cells = [c for _, c in col_cells]
        if not all(c.decimals >= 3 or c.sig_figs >= 4 for c in cells):
            continue
        vals = [c.num for c in cells]  # type: ignore[misc]
        decs = [c.decimals for c in cells]
        max_d = min(max(decs), MAX_DECIMAL_PLACES)
        distinct_diffs = {round(vals[i + 1] - vals[i], max_d) for i in range(len(vals) - 1)}
        if len(distinct_diffs) < 3:
            continue
        span = max(vals) - min(vals)
        ulp = max(_ulp_float(d) for d in decs)
        if span <= 0.0 or (span / ulp) < 200.0:
            continue
        odd_indices = list(range(1, len(cells) - 1, 2))
        if len(odd_indices) < 4:
            continue
        evaluated += 1
        if all(
            abs(vals[i] - (vals[i - 1] + vals[i + 1]) / 2.0) <= 0.51 * _ulp_float(decs[i])
            for i in odd_indices
        ):
            anomalies.append({
                "check": "midpoint_interpolation",
                "location": f"{table.name}:{table.col_label(c_idx)}",
                "detail": (
                    f"縦系列の奇数点全 {len(odd_indices)} 点が前後平均と丸め誤差以内で一致したため"
                    "根拠として使用不可"
                ),
            })

    return anomalies, evaluated


def _check_scaled_clone_series(table: SheetTable) -> tuple[list[dict], int]:
    anomalies: list[dict] = []
    evaluated = 0
    if not table.rows:
        return anomalies, evaluated
    width = len(table.headers)

    eligible_cols: list[int] = []
    for c_idx in range(width):
        col_cells = _column_cells(table, c_idx)
        if len(col_cells) < 6:
            continue
        vals = [c.num for _, c in col_cells]  # type: ignore[misc]
        decs = [c.decimals for _, c in col_cells]
        if len(set(vals)) >= 5 and not _is_arithmetic_sequence(vals, decs):
            eligible_cols.append(c_idx)

    for i in range(len(eligible_cols)):
        for j in range(i + 1, len(eligible_cols)):
            cx, cy = eligible_cols[i], eligible_cols[j]
            pairs = [
                (row[cx], row[cy])
                for row in table.rows
                if row[cx].num is not None and row[cy].num is not None
            ]
            n = len(pairs)
            if n < 6:
                continue
            if not all((p[0].decimals >= 3 or p[0].sig_figs >= 4) and (p[1].decimals >= 3 or p[1].sig_figs >= 4)
                       for p in pairs):
                continue
            xs = [p[0].num for p in pairs]  # type: ignore[misc]
            ys = [p[1].num for p in pairs]  # type: ignore[misc]
            if len(set(xs)) < 5 or len(set(ys)) < 5:
                continue
            span_x = max(xs) - min(xs)
            ulp_x = max(_ulp_float(p[0].decimals) for p in pairs)
            span_y = max(ys) - min(ys)
            ulp_y = max(_ulp_float(p[1].decimals) for p in pairs)
            if span_x <= 0.0 or (span_x / ulp_x) < 200.0 or span_y <= 0.0 or (span_y / ulp_y) < 200.0:
                continue
            x_mean = sum(xs) / n
            y_mean = sum(ys) / n
            dx = [x - x_mean for x in xs]
            dy = [y - y_mean for y in ys]
            s_xx = sum(v * v for v in dx)
            s_yy = sum(v * v for v in dy)
            s_xy = sum(vx * vy for vx, vy in zip(dx, dy))
            if s_xx <= 0.0 or s_yy <= 0.0 or s_xy == 0.0:
                continue
            evaluated += 1
            r = s_xy / math.sqrt(s_xx * s_yy)
            if abs(r) < 0.99995:
                continue
            b = s_xy / s_xx
            a_ols = y_mean - b * x_mean
            offsets = [p[1].num - b * p[0].num for p in pairs]  # type: ignore[operator]
            a_mid = 0.5 * (min(offsets) + max(offsets))
            matched_a = next(
                (
                    a for a in (a_ols, a_mid)
                    if all(abs(p[1].num - (a + b * p[0].num)) <= 0.51 * _ulp_float(p[1].decimals) for p in pairs)  # type: ignore[operator]
                ),
                None,
            )
            if matched_a is not None:
                anomalies.append({
                    "check": "scaled_clone_series",
                    "location": f"{table.name}:{table.col_label(cx)}->{table.col_label(cy)}",
                    "detail": (
                        f"2列が全 {n} 点で線形変換 (a={matched_a:.4g}, b={b:.4g}, r={r:.6f}) と丸め誤差以内で一致したため"
                        "根拠として使用不可"
                    ),
                })
    return anomalies, evaluated


def parse_grim_spec(spec: str) -> tuple[int, str, int, str]:
    """'N=<int>,mean=<decimal>[,items=<int>][,label=<str>]' を厳密に解析する。"""
    kv: dict[str, str] = {}
    for token in spec.split(","):
        if "=" not in token:
            raise CheckUsageError(f"--grim の形式が不正: {spec!r}")
        k, v = token.split("=", 1)
        kv[k.strip()] = v.strip()
    if "N" not in kv or "mean" not in kv:
        raise CheckUsageError(f"--grim には N= と mean= が必須: {spec!r}")
    if len(kv["N"]) > MAX_NUM_LITERAL_LEN or len(kv.get("items", "1")) > MAX_NUM_LITERAL_LEN:
        raise CheckUsageError(f"--grim の N/items 桁数が上限を超過: {spec!r}")
    try:
        n = int(kv["N"])
        items = int(kv.get("items", "1"))
    except ValueError as exc:
        raise CheckUsageError(f"--grim の N/items が整数でない: {spec!r}") from exc
    if n <= 0 or items <= 0:
        raise CheckUsageError(f"--grim の N/items は正の整数: {spec!r}")
    mean_str = kv["mean"]
    if len(mean_str) > MAX_NUM_LITERAL_LEN or not NUM_RE.fullmatch(mean_str) or "e" in mean_str or "E" in mean_str:
        raise CheckUsageError(f"--grim の mean が安全な十進小数表記でない: {spec!r}")
    label = kv.get("label") or f"GRIM(N={n},items={items},mean={mean_str})"
    return n, mean_str, items, label


def _check_grim_specs(specs: list[tuple[int, str, int, str]]) -> tuple[list[dict], int, list[str]]:
    anomalies: list[dict] = []
    grim_warnings: list[str] = []
    evaluated = 0
    for n, mean_str, items, label in specs:
        s_clean = mean_str.strip()
        neg = s_clean.startswith("-")
        unsigned = s_clean.lstrip("+-")
        ip_str, fp_str = unsigned.split(".", 1) if "." in unsigned else (unsigned, "")
        decimals = len(fp_str)
        scale = 10 ** decimals
        k_total = n * items
        if k_total > scale:
            grim_warnings.append(f"GRIM 適用範囲外（N*items={k_total} > 10^{decimals}）のため未評価: {label}")
            continue
        evaluated += 1
        mag_scaled = (int(ip_str) if ip_str else 0) * scale + (int(fp_str) if fp_str else 0)
        target_scaled = -mag_scaled if (neg and mag_scaled != 0) else mag_scaled
        center = (target_scaled * k_total) // scale
        matched = False
        for s_int in range(center - 2, center + 4):
            num = s_int * scale
            sgn = -1 if num < 0 else 1
            q, r = divmod(abs(num), k_total)
            twice_r = 2 * r
            val_half_up = sgn * (q + 1 if twice_r >= k_total else q)
            if twice_r > k_total:
                q_even = q + 1
            elif twice_r < k_total:
                q_even = q
            else:
                q_even = q + 1 if (q & 1) else q
            val_half_even = sgn * q_even
            if val_half_up == target_scaled or val_half_even == target_scaled:
                matched = True
                break
        if not matched:
            anomalies.append({
                "check": "arithmetic_consistency",
                "location": f"GRIM:{label}",
                "detail": (
                    f"GRIM 算術不整合 (N={n}, items={items}, mean={mean_str}): "
                    "いかなる整数合計からも該当丸め平均が得られないため根拠として使用不可"
                ),
            })
    return anomalies, evaluated, grim_warnings


def _resolve_col_indices(table: SheetTable, specs: list[str]) -> list[int]:
    indices: list[int] = []
    for token in specs:
        t = token.strip()
        if not t:
            continue
        if t.isdigit():
            idx = int(t) - 1
            if 0 <= idx < len(table.headers):
                indices.append(idx)
            continue
        for c_idx, h in enumerate(table.headers):
            if h.strip().casefold() == t.casefold():
                indices.append(c_idx)
                break
    return indices


def _parse_composition_group(raw: str) -> tuple[str, list[str]]:
    """'[ratio:|pct:]colA,colB,...' を尺度指定 ("auto"|"ratio"|"percent") と列名群へ分解する。"""
    s = raw.strip()
    scale = "auto"
    if ":" in s:
        prefix, rest = s.split(":", 1)
        p_norm = prefix.strip().lower()
        if p_norm == "ratio":
            scale = "ratio"
        elif p_norm in ("pct", "percent"):
            scale = "percent"
        else:
            raise CheckUsageError(f"--composition-cols の尺度指定が不正 (ratio:/pct: のみ可): {raw!r}")
        s = rest
    cols = [tok.strip() for tok in s.split(",") if tok.strip()]
    if len(cols) < 2:
        raise CheckUsageError(f"--composition-cols は 2 列以上を指定する: {raw!r}")
    return scale, cols


def _validate_column_specs(
    tables: list[SheetTable],
    prob_specs: list[str],
    comp_groups: list[tuple[str, list[str]]],
) -> None:
    """--prob-cols / --composition-cols の存在とグループ内重複を検証する。"""
    seen_prob: set[str] = set()
    for tok in prob_specs:
        norm_tok = tok.strip().casefold()
        if norm_tok in seen_prob:
            raise CheckUsageError(f"--prob-cols に重複指定がある: {tok}")
        seen_prob.add(norm_tok)

    for _scale, grp in comp_groups:
        seen_grp: set[str] = set()
        for tok in grp:
            norm_tok = tok.strip().casefold()
            if norm_tok in seen_grp:
                raise CheckUsageError(f"--composition-cols 内に重複列がある: {grp}")
            seen_grp.add(norm_tok)

    if (prob_specs or comp_groups) and not tables:
        raise CheckUsageError("--prob-cols / --composition-cols の対象となる表がない")

    for tok in prob_specs:
        if not any(_resolve_col_indices(tbl, [tok]) for tbl in tables):
            raise CheckUsageError(f"--prob-cols の列が見つからない: {tok}")

    for tbl in tables:
        resolved_prob = _resolve_col_indices(tbl, prob_specs)
        if len(set(resolved_prob)) != len(resolved_prob):
            raise CheckUsageError(f"--prob-cols が同一列へ重複解決された: {prob_specs}")

    for _scale, grp in comp_groups:
        matched_tables = 0
        for tbl in tables:
            resolved = _resolve_col_indices(tbl, grp)
            if not resolved:
                continue
            if len(set(resolved)) != len(resolved):
                raise CheckUsageError(f"--composition-cols が同一列へ重複解決された: {grp}")
            if len(resolved) != len(grp):
                raise CheckUsageError(f"--composition-cols の一部列が見つからない: {grp}")
            matched_tables += 1
        if matched_tables == 0:
            raise CheckUsageError(f"--composition-cols の列が見つからない: {grp}")


def _check_arithmetic_tables(
    tables: list[SheetTable],
    prob_specs: list[str],
    comp_groups: list[tuple[str, list[str]]],
) -> tuple[list[dict], int]:
    anomalies: list[dict] = []
    evaluated = 0
    for table in tables:
        if not table.rows:
            continue
        # 1) 確率・p 値列の範囲 [0, 1]
        prob_cols = set(_resolve_col_indices(table, prob_specs))
        for c_idx, h in enumerate(table.headers):
            if h.strip().casefold() in PROB_COLUMN_NAMES:
                prob_cols.add(c_idx)
        for c_idx in sorted(prob_cols):
            for r_idx, row in enumerate(table.rows):
                if c_idx >= len(row):
                    continue
                val = row[c_idx].decimal_val
                if val is not None:
                    evaluated += 1
                    if val < Decimal("0") or val > Decimal("1"):
                        anomalies.append({
                            "check": "arithmetic_consistency",
                            "location": f"{table.name}:R{r_idx + 1}:{table.col_label(c_idx)}",
                            "detail": f"確率・p値列の値が範囲 [0, 1] 外 ({row[c_idx].raw}) のため根拠として使用不可",
                        })

        # 2) 明示された相互排他構成比グループ（負値または 100% / 1.0 超過を検出）
        for scale, group in comp_groups:
            cols = _resolve_col_indices(table, group)
            if len(cols) < 2 or len(cols) != len(group):
                continue
            complete_rows: list[tuple[int, list[CellValue]]] = []
            group_vals: list[Decimal] = []
            for r_idx, row in enumerate(table.rows):
                cells = [row[c_idx] for c_idx in cols if c_idx < len(row)]
                if len(cells) != len(cols) or any(c.decimal_val is None for c in cells):
                    continue
                complete_rows.append((r_idx, cells))
                for c in cells:
                    if c.decimal_val is not None:
                        group_vals.append(c.decimal_val)
            if not complete_rows:
                continue
            evaluated += len(complete_rows)

            max_d = min(max((c.decimals for _, cells in complete_rows for c in cells), default=0), MAX_TRACKED_DECIMALS)
            try:
                with localcontext() as ctx:
                    ctx.prec = max(50, max_d + 20)
                    row_sums = [
                        sum((c.decimal_val for c in cells if c.decimal_val is not None), Decimal(0))
                        for _, cells in complete_rows
                    ]
                    if scale == "ratio":
                        is_ratio_scale = True
                    elif scale == "percent":
                        is_ratio_scale = False
                    else:
                        header_hints = any(
                            any(tok in table.col_label(c).lower() for tok in ("%", "pct", "percent"))
                            for c in cols
                        )
                        if header_hints:
                            is_ratio_scale = False
                        else:
                            is_ratio_scale = (
                                all(v <= Decimal("1") for v in group_vals)
                                and any(v > Decimal("0") for v in group_vals)
                            )
                    upper_base = Decimal("1") if is_ratio_scale else Decimal("100")

                    for (r_idx, cells), row_sum in zip(complete_rows, row_sums):
                        cols_lbl = "+".join(table.col_label(c) for c in cols)
                        if any(c.decimal_val is not None and c.decimal_val < Decimal("0") for c in cells):
                            anomalies.append({
                                "check": "arithmetic_consistency",
                                "location": f"{table.name}:R{r_idx + 1}:({cols_lbl})",
                                "detail": "構成比に負の値が含まれるため根拠として使用不可",
                            })
                            continue
                        if is_ratio_scale:
                            # 比率（0..1）では 0 や 1 が整数表記になり得るため、小数表記セルの最小桁を使う。
                            frac_decs = [min(c.decimals, MAX_DECIMAL_PLACES) for c in cells if c.decimals > 0]
                            if frac_decs:
                                d_min = min(frac_decs)
                                tol = Decimal("0.6") * Decimal(len(cols)) * (Decimal(10) ** (-d_min))
                            else:
                                tol = Decimal("0")
                        else:
                            d_min = min((min(c.decimals, MAX_DECIMAL_PLACES) for c in cells), default=0)
                            tol = Decimal("0.6") * Decimal(len(cols)) * (Decimal(10) ** (-d_min))
                        if row_sum > upper_base + tol:
                            anomalies.append({
                                "check": "arithmetic_consistency",
                                "location": f"{table.name}:R{r_idx + 1}:({cols_lbl})",
                                "detail": (
                                    f"構成比合計が {row_sum}（上限 {upper_base + tol} 超過）のため"
                                    "根拠として使用不可"
                                ),
                            })
            except (InvalidOperation, OverflowError, ValueError) as exc:
                raise CheckUsageError(f"構成比の数値計算が範囲外: {group} ({exc})") from exc
    return anomalies, evaluated


# ---------------------------------------------------------------------------
# 6. 監査台帳・リモート撤回照会・mekiki CLI 自動連携
# ---------------------------------------------------------------------------

def _sanitize_code_token(val: object, default: str = "flagged") -> str:
    """外部 JSON のコード値を中立な既知ルール名または規則 ID（例: MK-001, check1）のみに制限する。"""
    if not isinstance(val, str):
        return default
    cleaned = val.strip()
    if not cleaned or _MOTIVE_WORD_RE.search(cleaned):
        return default
    low = cleaned.lower()
    if low in _ALLOWED_EXTERNAL_CODES or _SAFE_RULE_ID_RE.fullmatch(cleaned):
        return cleaned
    return default


def _sanitize_location(val: object, default: str) -> str:
    """外部 JSON の座標をセル・行・列・シート・DOI の構文許可リストで検証し、自由記述を遮断する。"""
    if not isinstance(val, str):
        return default
    cleaned = val.strip()
    if not cleaned or any(ch.isspace() for ch in cleaned) or _MOTIVE_WORD_RE.search(cleaned):
        return default
    if cleaned == default or _STRICT_COORD_RE.fullmatch(cleaned):
        return cleaned
    return default


def _check_audit_feeds(feed_paths: list[Path], norm_doi: str | None) -> tuple[list[dict], str | None]:
    anomalies: list[dict] = []
    retraction_state: str | None = None
    for fpath in feed_paths:
        raw = _read_regular_bytes_nofollow(fpath)
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise CheckUsageError(f"--audit-feed が UTF-8 でない: {fpath}") from exc
        records: list[dict] = []
        if fpath.suffix.lower() == ".jsonl":
            for lineno, line in enumerate(text.splitlines(), start=1):
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except (ValueError, RecursionError) as exc:
                    raise CheckUsageError(f"--audit-feed JSONL 構文エラー ({fpath}:{lineno}): {exc}") from exc
                if isinstance(obj, dict):
                    records.append(obj)
        else:
            try:
                obj = json.loads(text)
            except (ValueError, RecursionError) as exc:
                raise CheckUsageError(f"--audit-feed JSON 構文エラー ({fpath}): {exc}") from exc
            if isinstance(obj, list):
                records.extend(r for r in obj if isinstance(r, dict))
            elif isinstance(obj, dict):
                if isinstance(obj.get("items"), list):
                    records.extend(r for r in obj["items"] if isinstance(r, dict))
                elif isinstance(obj.get("papers"), dict):
                    records.extend(r for r in obj["papers"].values() if isinstance(r, dict))
                else:
                    records.append(obj)

        if not norm_doi:
            continue
        for rec in records:
            rdoi = _doi_from_record(rec)
            if rdoi != norm_doi:
                continue
            retracted = rec.get("retracted") is True or rec.get("is_retracted") is True
            concern = rec.get("expression_of_concern") is True
            rec_anomalies = rec.get("anomalies") if isinstance(rec.get("anomalies"), list) else []
            if retracted:
                retraction_state = "retracted"
                anomalies.append({
                    "check": "audit_feed",
                    "location": f"doi:{norm_doi}",
                    "detail": f"既存監査台帳 ({fpath.name}) で異常フラグ記録あり (status=retracted)",
                })
            elif concern:
                retraction_state = retraction_state or "concern"
                anomalies.append({
                    "check": "audit_feed",
                    "location": f"doi:{norm_doi}",
                    "detail": f"既存監査台帳 ({fpath.name}) で異常フラグ記録あり (status=concern)",
                })
            for item in rec_anomalies:
                if isinstance(item, dict):
                    code = _sanitize_code_token(
                        item.get("check") or item.get("code") or item.get("status") or rec.get("status"),
                        "anomaly_detected",
                    )
                    loc = _sanitize_location(item.get("location"), f"doi:{norm_doi}")
                else:
                    code = _sanitize_code_token(rec.get("status"), "anomaly_detected")
                    loc = f"doi:{norm_doi}"
                anomalies.append({
                    "check": "audit_feed",
                    "location": loc,
                    "detail": f"既存監査台帳で異常フラグ記録あり (status={code})",
                })
            if not retracted and not concern and not rec_anomalies and rec.get("status") == STATUS_ANOMALY:
                anomalies.append({
                    "check": "audit_feed",
                    "location": f"doi:{norm_doi}",
                    "detail": f"既存監査台帳で異常フラグ記録あり (status={STATUS_ANOMALY})",
                })
    return anomalies, retraction_state


def _validate_remote_api_url(url: str, *, check_dns: bool = True, field: str = "remote_api") -> str:
    """公式 API ホスト（HTTPS のみ）と IP 安全性を検証する。"""
    _core.validate_url(url, field=field)
    parts = urllib.parse.urlsplit(url)
    if parts.scheme.lower() != "https":
        raise ValueError(f"{field}: https のみ許可される ({url})")
    host = (parts.hostname or "").lower().rstrip(".")
    if host not in ALLOWED_REMOTE_HOSTS:
        raise ValueError(f"{field}: 許可されていない外部ホスト ({host})")
    if check_dns:
        prob = fetch.url_problem(url)
        if prob:
            raise ValueError(prob)
    return url


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """リダイレクト先も公式 HTTPS ホスト限定と IP 安全性検査に通して SSRF/ダウングレードを防ぐ。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        _validate_remote_api_url(resolved, check_dns=True, field="redirect")
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _open_remote_url(req: urllib.request.Request, timeout: int):
    """テスト時も本番と同じ検査経路を通すための単一 HTTP オープナー。"""
    handlers: list[urllib.request.BaseHandler] = [_SafeRedirectHandler()]
    if hasattr(fetch, "_PinnedHTTPSHandler"):
        handlers.append(fetch._PinnedHTTPSHandler())
    opener = urllib.request.build_opener(*handlers)
    return opener.open(req, timeout=timeout)


def _fetch_remote_json(url: str) -> dict:
    _validate_remote_api_url(url, check_dns=True, field="remote_api")
    req = urllib.request.Request(url, headers={"User-Agent": "imozuru-paper-check/1.0", "Accept": "application/json"})
    with _open_remote_url(req, timeout=REMOTE_TIMEOUT_SEC) as resp:
        final_url = resp.geturl() if hasattr(resp, "geturl") else None
        if isinstance(final_url, str) and final_url.strip():
            _validate_remote_api_url(final_url, check_dns=True, field="redirect")
        raw = resp.read(MAX_FILE_BYTES + 1)
    if len(raw) > MAX_FILE_BYTES:
        raise ValueError("リモート応答が上限サイズを超過")
    obj = json.loads(raw.decode("utf-8"))
    if not isinstance(obj, dict):
        raise ValueError("リモート応答が JSON オブジェクトでない")
    return obj


def _check_remote_retraction(norm_doi: str) -> tuple[list[dict], str, list[str]]:
    """Crossref と OpenAlex から撤回・懸念表明のみを決定論的に照会する。"""
    anomalies: list[dict] = []
    warnings: list[str] = []
    retracted = False
    concern = False
    verified_sources = 0

    cr_url = f"https://api.crossref.org/works/{urllib.parse.quote(norm_doi, safe='')}"
    try:
        cr = _fetch_remote_json(cr_url)
        msg = cr.get("message") if isinstance(cr.get("message"), dict) else None
        if (
            cr.get("status") != "ok"
            or msg is None
            or fetch.normalize_doi(str(msg.get("DOI") or "")) != norm_doi
        ):
            warnings.append("Crossref 応答の DOI または status が対象と不一致")
        else:
            verified_sources += 1
            rel = msg.get("relation") if isinstance(msg.get("relation"), dict) else {}
            if isinstance(rel.get("is-retracted-by"), list) and rel["is-retracted-by"]:
                retracted = True
                anomalies.append({
                    "check": "retraction_notice",
                    "location": f"doi:{norm_doi}",
                    "detail": "Crossref relation.is-retracted-by により撤回記録があるため根拠として使用不可",
                })
            updates = msg.get("update-to") if isinstance(msg.get("update-to"), list) else []
            for upd in updates:
                if not isinstance(upd, dict):
                    continue
                utype = str(upd.get("type") or "").strip().lower()
                if utype == "retraction":
                    retracted = True
                    anomalies.append({
                        "check": "retraction_notice",
                        "location": f"doi:{norm_doi}",
                        "detail": "Crossref update-to(retraction) により撤回記録があるため根拠として使用不可",
                    })
                elif utype in ("expression-of-concern", "expression_of_concern"):
                    concern = True
                    anomalies.append({
                        "check": "retraction_notice",
                        "location": f"doi:{norm_doi}",
                        "detail": "Crossref update-to(expression-of-concern) により懸念表明記録があるため根拠として使用不可",
                    })
    except (OSError, ValueError, urllib.error.URLError) as exc:
        warnings.append(f"Crossref 照会失敗: {exc}")

    oa_url = f"https://api.openalex.org/works/https://doi.org/{urllib.parse.quote(norm_doi, safe='/')}"
    try:
        oa = _fetch_remote_json(oa_url)
        if (
            fetch.normalize_doi(str(oa.get("doi") or "")) != norm_doi
            or not isinstance(oa.get("id"), str)
            or not oa["id"].strip()
            or not isinstance(oa.get("is_retracted"), bool)
        ):
            warnings.append("OpenAlex 応答の DOI またはスキーマが対象と不一致")
        else:
            verified_sources += 1
            if oa["is_retracted"] is True:
                retracted = True
                anomalies.append({
                    "check": "retraction_notice",
                    "location": f"doi:{norm_doi}",
                    "detail": "OpenAlex is_retracted=true により撤回記録があるため根拠として使用不可",
                })
    except (OSError, ValueError, urllib.error.URLError) as exc:
        warnings.append(f"OpenAlex 照会失敗: {exc}")

    if retracted:
        state = "retracted"
    elif concern:
        state = "concern"
    elif verified_sources >= 1:
        state = "clear"
    else:
        state = "unknown"
    return anomalies, state, warnings


def _detect_mekiki_bin(mode: str, *, real_topic: Path | None = None) -> str | None:
    if mode == "off":
        return None
    mekiki_bin = shutil.which("mekiki")
    if not mekiki_bin:
        if mode == "require":
            raise CheckUsageError("--mekiki require 指定だが mekiki が PATH に見つからない")
        return None

    real_bin = Path(os.path.realpath(mekiki_bin))
    abs_bin = Path(os.path.abspath(mekiki_bin))
    real_cwd = Path(os.path.realpath(os.getcwd()))
    abs_cwd = Path(os.path.abspath(os.getcwd()))
    in_topic = real_topic is not None and (real_bin == real_topic or real_topic in real_bin.parents)
    in_cwd = real_bin.parent == real_cwd or abs_bin.parent == abs_cwd or not os.path.isabs(mekiki_bin)
    if in_topic or in_cwd:
        if mode == "require":
            raise CheckUsageError(f"--mekiki require 指定だが安全でない場所のバイナリは実行不可: {mekiki_bin}")
        return None

    try:
        st = os.stat(real_bin)
    except OSError as exc:
        if mode == "require":
            raise CheckUsageError(f"--mekiki require 指定だがバイナリ状態を確認できない: {exc}") from exc
        return None
    if not stat.S_ISREG(st.st_mode):
        if mode == "require":
            raise CheckUsageError(f"--mekiki require 指定だが通常ファイルではない: {mekiki_bin}")
        return None
    if os.name == "posix" and (st.st_mode & 0o002):
        if mode == "require":
            raise CheckUsageError(f"--mekiki require 指定だが world-writable なバイナリは許可しない: {mekiki_bin}")
        return None

    try:
        proc = subprocess.run(
            [str(real_bin), "--help"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=MEKIKI_HELP_TIMEOUT_SEC, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        if mode == "require":
            raise CheckUsageError(f"--mekiki require 指定だが起動に失敗: {exc}") from exc
        return None
    help_text = proc.stdout or ""
    valid_help = (
        proc.returncode == 0
        and re.search(r"(?m)^Usage:[ \t]+mekiki(?:\.exe)?(?=[ \t]|$)", help_text) is not None
        and re.search(r"(?m)^[ \t]+scrutinize(?=[ \t]|$)", help_text) is not None
        and re.search(r"(?m)^[ \t]+paper(?=[ \t]|$)", help_text) is not None
        and re.search(r"(?m)^[ \t]+scan-skill(?=[ \t]|$)", help_text) is not None
    )
    if not valid_help:
        if mode == "require":
            raise CheckUsageError("PATH 上の mekiki は正規検証 CLI（scrutinize/paper/scan-skill 対応）ではない")
        return None
    return str(real_bin)


_MEKIKI_VALID_VERDICTS = frozenset({
    "pass", "passed", "ok", "clean", "warn", "warning", "fail", "failed", "error", "anomaly",
})
_MEKIKI_FAIL_VERDICTS = frozenset({"fail", "failed", "error", "anomaly"})


def _validate_mekiki_payload(subcmd: str, payload: object) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("mekiki 応答スキーマ不一致")
    verdict_raw = payload.get("verdict")
    has_verdict = isinstance(verdict_raw, str) and verdict_raw.strip().lower() in _MEKIKI_VALID_VERDICTS
    has_status_signal = has_verdict or isinstance(payload.get("ok"), bool) or isinstance(payload.get("passed"), bool)
    has_findings = isinstance(payload.get("findings"), list)
    if subcmd == "scrutinize":
        if not (has_findings and has_status_signal):
            raise ValueError("mekiki 応答スキーマ不一致")
    elif subcmd == "paper":
        if not (isinstance(payload.get("is_retracted"), bool) or (has_findings and has_status_signal)):
            raise ValueError("mekiki 応答スキーマ不一致")
    else:
        raise ValueError("mekiki 応答スキーマ不一致")
    return payload


def _collect_mekiki_findings(
    payload: dict,
    default_loc: str,
    anomalies: list[dict],
    *, returncode: int = 0,
) -> bool:
    retracted = payload.get("is_retracted") is True
    findings = payload.get("findings") if isinstance(payload.get("findings"), list) else []
    verdict_str = str(payload.get("verdict") or "").strip().lower()
    is_fail_signal = (
        returncode == 1
        or verdict_str in _MEKIKI_FAIL_VERDICTS
        or payload.get("ok") is False
        or payload.get("passed") is False
    )
    added = False
    safe_default_loc = default_loc
    for f in findings:
        if not isinstance(f, dict):
            continue
        sev = str(f.get("severity") or f.get("level") or "").lower()
        if sev in ("error", "fail", "critical") or is_fail_signal:
            loc = _sanitize_location(f.get("location"), safe_default_loc)
            rule_id = _sanitize_code_token(
                f.get("rule") or f.get("rule_id") or f.get("code") or f.get("check"),
                "scrutinize",
            )
            anomalies.append({
                "check": "mekiki_scrutinize",
                "location": loc,
                "detail": f"mekiki 検査で不整合検出 (rule={rule_id}, location={loc})",
            })
            added = True
    if retracted and not added:
        anomalies.append({
            "check": "mekiki_scrutinize",
            "location": safe_default_loc,
            "detail": f"mekiki 検査で不整合検出 (rule=is_retracted, location={safe_default_loc})",
        })
        added = True
    if is_fail_signal and not added:
        anomalies.append({
            "check": "mekiki_scrutinize",
            "location": safe_default_loc,
            "detail": "mekiki 検査で不整合判定 (verdict=fail) のため根拠として使用不可",
        })
    return retracted


def _run_mekiki(
    mekiki_bin: str,
    mode: str,
    verified_blobs: list[tuple[Path, Path, bytes]],
    norm_doi: str | None,
    check_remote: bool,
) -> tuple[set[Path], bool, bool, list[dict], list[str], bool]:
    anomalies: list[dict] = []
    warnings: list[str] = []
    retracted = False
    scrutinized_paths: set[Path] = set()
    paper_checked = False
    paper_clear = False

    with tempfile.TemporaryDirectory(prefix="imozuru-mekiki-") as tmp_dir:
        os.chmod(tmp_dir, 0o700)
        commands: list[tuple[list[str], str, str, Path | None]] = []
        for idx, (dp, real_dp, raw_bytes) in enumerate(verified_blobs):
            safe_ext = dp.suffix if re.fullmatch(r"\.[A-Za-z0-9]{1,10}", dp.suffix) else ".bin"
            snap_path = os.path.join(tmp_dir, f"input_{idx}{safe_ext}")
            open_flags = (
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_BINARY", 0)
            )
            fd = os.open(snap_path, open_flags, 0o600)
            try:
                view = memoryview(raw_bytes)
                while view:
                    written = os.write(fd, view)
                    view = view[written:]
            finally:
                os.close(fd)
            abs_snap = os.path.abspath(snap_path)
            commands.append(([mekiki_bin, "scrutinize", "--json", "--", abs_snap], dp.name, "scrutinize", real_dp))
        if check_remote and norm_doi:
            commands.append(([mekiki_bin, "paper", "--json", "--", norm_doi], f"doi:{norm_doi}", "paper", None))

        for cmd, loc, subcmd, target_real_dp in commands:
            try:
                proc = subprocess.run(
                    cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                    timeout=MEKIKI_RUN_TIMEOUT_SEC, check=False,
                )
                if proc.returncode not in (0, 1):
                    raise ValueError(f"終了コード異常 ({proc.returncode})")
                payload = _validate_mekiki_payload(subcmd, json.loads(proc.stdout))
            except (OSError, subprocess.SubprocessError, ValueError, RecursionError) as exc:
                if mode == "require":
                    raise CheckUsageError(f"mekiki 実行エラー ({loc}): {exc}") from exc
                warnings.append(f"mekiki 実行スキップ ({loc}): {exc}")
                continue
            before_anom = len(anomalies)
            if _collect_mekiki_findings(payload, loc, anomalies, returncode=proc.returncode):
                retracted = True
            if subcmd == "scrutinize" and target_real_dp is not None:
                scrutinized_paths.add(target_real_dp)
            else:
                paper_checked = True
                if payload.get("is_retracted") is False and len(anomalies) == before_anom:
                    paper_clear = True
    return scrutinized_paths, paper_checked, paper_clear, anomalies, warnings, retracted


# ---------------------------------------------------------------------------
# 7. check / status / verify-topic 実行本体
# ---------------------------------------------------------------------------

def _validate_and_merge_doi_identity(
    topic: Path,
    *,
    sf: str | None,
    explicit_name: str | None,
    norm_doi: str | None,
) -> str | None:
    """ファイル名・ファイル由来 stem・明示 --name それぞれについて複数 DOI 競合と別 DOI 指定を検査する。"""
    file_stem = Path(sf).stem if sf is not None else None
    if sf is not None or file_stem is not None:
        exact_file_dois, file_stem_dois = _collect_source_doi_groups(topic, sf, file_stem)
        if len(exact_file_dois) > 1:
            raise CheckUsageError(
                f"トピック記録内で {sf} に複数の異なる DOI が紐づいているため競合を解消してください"
            )
        if exact_file_dois and file_stem_dois and any(d not in exact_file_dois for d in file_stem_dois):
            raise CheckUsageError(
                f"トピック記録内で {sf or file_stem} と同一ステムの別 DOI が競合しています"
            )
        if len(exact_file_dois) == 1:
            if norm_doi is not None and norm_doi != exact_file_dois[0]:
                raise CheckUsageError(
                    f"指定された --doi ({norm_doi}) はトピック記録の {sf} と別 DOI ({exact_file_dois[0]}) のため指定できません"
                )
            if norm_doi is None:
                norm_doi = exact_file_dois[0]
        elif file_stem_dois:
            if len(file_stem_dois) > 1:
                raise CheckUsageError(
                    f"トピック記録内で {file_stem} に複数の異なる DOI が紐づいているため競合を解消してください"
                )
            if norm_doi is not None and norm_doi != file_stem_dois[0]:
                raise CheckUsageError(
                    f"指定された --doi ({norm_doi}) はトピック記録の {file_stem} と別 DOI ({file_stem_dois[0]}) のため指定できません"
                )
            if norm_doi is None:
                norm_doi = file_stem_dois[0]

    if explicit_name is not None:
        _, name_dois = _collect_source_doi_groups(topic, None, explicit_name)
        if len(name_dois) > 1:
            raise CheckUsageError(
                f"トピック記録内で {explicit_name} に複数の異なる DOI が紐づいているため競合を解消してください"
            )
        if len(name_dois) == 1:
            if norm_doi is not None and norm_doi != name_dois[0]:
                raise CheckUsageError(
                    f"指定された --doi ({norm_doi}) はトピック記録の {explicit_name} と別 DOI ({name_dois[0]}) のため指定できません"
                )
            if norm_doi is None:
                norm_doi = name_dois[0]
    return norm_doi


def _reverse_lookup_doi_targets(topic: Path, norm_doi: str) -> tuple[list[str], list[str]]:
    """指定された DOI に紐づくトピック内の全 source_file と name/stem 候補を収集する。"""
    files: list[str] = []
    names: list[str] = []
    for fname in ("fetch-log.jsonl", "candidates.jsonl"):
        for rec in _read_jsonl_safe(topic / fname):
            if norm_doi not in _all_dois_from_record(rec):
                continue
            rsf, rstem = _source_aliases(rec.get("file"))
            rname = rec.get("name") if isinstance(rec.get("name"), str) and rec.get("name") else rstem
            if rsf and fetch.valid_source_name(Path(rsf).name) and rsf not in files:
                files.append(rsf)
            if rname and fetch.valid_source_name(rname) and rname not in names:
                names.append(rname)
    for grp_names, u in _iter_map_md_pairs(topic):
        if norm_doi not in _extract_dois_from_value(u):
            continue
        for n in grp_names:
            if "*" in n:
                continue
            cleaned_n = re.sub(r"^sources/", "", n.strip())
            if cleaned_n and fetch.valid_source_name(Path(cleaned_n).name):
                if cleaned_n not in files:
                    files.append(cleaned_n)
                st = Path(cleaned_n).stem
                if fetch.valid_source_name(st) and st not in names:
                    names.append(st)
    checks_path = topic / CHECKS_FILE
    if checks_path.exists() or checks_path.is_symlink():
        for entry in load_paper_checks(topic)["papers"].values():
            if not isinstance(entry, dict):
                continue
            if fetch.normalize_doi(str(entry.get("doi") or "")) != norm_doi:
                continue
            esf, estem = _source_aliases(entry.get("source_file"))
            ename = entry.get("name") if isinstance(entry.get("name"), str) and entry.get("name") else estem
            if esf and fetch.valid_source_name(Path(esf).name) and esf not in files:
                files.append(esf)
            if ename and fetch.valid_source_name(ename) and ename not in names:
                names.append(ename)
    return files, names


def _resolve_target_identity(
    topic: Path,
    *,
    source: str | None,
    name: str | None,
    doi: str | None,
) -> tuple[str | None, str | None, str | None]:
    sf: str | None = None
    if source is not None:
        cleaned = re.sub(r"^sources/", "", source.strip())
        if not cleaned or not fetch.valid_source_name(Path(cleaned).name) or "/" in cleaned or "\\" in cleaned:
            raise CheckUsageError(f"--source が安全でないファイル名: {source!r}")
        sf = cleaned

    explicit_name: str | None = None
    if name is not None:
        if not fetch.valid_source_name(name):
            raise CheckUsageError(f"--name が安全でない識別子: {name!r}")
        explicit_name = name

    stem: str | None = explicit_name

    norm_doi: str | None = None
    if doi is not None:
        norm_doi = fetch.normalize_doi(doi)
        if not norm_doi:
            raise CheckUsageError(f"--doi の形式が不正: {doi!r}")

    norm_doi = _validate_and_merge_doi_identity(topic, sf=sf, explicit_name=explicit_name, norm_doi=norm_doi)

    existing_sfs: list[str] = []
    existing_names: list[str] = []
    checks_path = topic / CHECKS_FILE
    if checks_path.exists() or checks_path.is_symlink():
        for entry in load_paper_checks(topic)["papers"].values():
            if not isinstance(entry, dict):
                continue
            edoi = fetch.normalize_doi(str(entry.get("doi") or "")) or None
            esf, _estem = _source_aliases(entry.get("source_file"))
            ename = entry.get("name") if isinstance(entry.get("name"), str) and entry.get("name") else None
            matched_existing = False
            if norm_doi and edoi == norm_doi:
                matched_existing = True
            elif edoi is None and (
                (sf is not None and esf == sf)
                or (explicit_name is not None and ename == explicit_name)
            ):
                matched_existing = True
            if matched_existing:
                if esf and fetch.valid_source_name(Path(esf).name) and esf not in existing_sfs:
                    existing_sfs.append(esf)
                if ename and fetch.valid_source_name(ename) and ename not in existing_names:
                    existing_names.append(ename)

    if norm_doi:
        rev_files, rev_names = _reverse_lookup_doi_targets(topic, norm_doi)
        # 逆引きされた全ファイル・全ステムに対しても複数 DOI 競合検査を強制し、--doi 単独での競合回避を封じる
        for r_sf in rev_files:
            _validate_and_merge_doi_identity(topic, sf=r_sf, explicit_name=None, norm_doi=norm_doi)
        for r_nm in rev_names:
            _validate_and_merge_doi_identity(topic, sf=None, explicit_name=r_nm, norm_doi=norm_doi)

        # --source / --name 未指定時は既存の同一論文登録情報をファイル由来 stem より最優先で引き継ぐ
        if sf is None:
            if len(existing_sfs) == 1:
                sf = existing_sfs[0]
            elif len(rev_files) == 1:
                sf = rev_files[0]
        if stem is None:
            if len(existing_names) == 1:
                stem = existing_names[0]
            elif len(rev_names) == 1:
                stem = rev_names[0]
            elif sf is not None:
                stem = Path(sf).stem
        if sf is not None or stem is not None:
            _validate_and_merge_doi_identity(topic, sf=sf, explicit_name=stem, norm_doi=norm_doi)
    else:
        if sf is None and len(existing_sfs) == 1:
            sf = existing_sfs[0]
        if stem is None:
            if len(existing_names) == 1:
                stem = existing_names[0]
            elif sf is not None:
                stem = Path(sf).stem

    if not any((sf, stem, norm_doi)):
        raise CheckUsageError("--source / --name / --doi のいずれか 1 つ以上を指定する")
    return sf, stem, norm_doi


def _entry_key(sf: str | None, stem: str | None, norm_doi: str | None) -> str:
    if norm_doi:
        return f"doi:{norm_doi}"
    if stem:
        return f"name:{stem}"
    return f"source:{sf}"


def _save_paper_entry(
    topic: Path,
    entry: dict,
    stamp: str,
    *,
    explicit_source: bool = False,
    explicit_name: bool = False,
) -> None:
    lock_path = topic / CHECKS_LOCK
    checks_path = topic / CHECKS_FILE
    if lock_path.is_symlink() or checks_path.is_symlink():
        raise CheckUsageError("paper-checks.json / ロックファイルに symlink は許可しない")
    with _core.topic_lock(lock_path):
        if checks_path.is_symlink() or os.path.realpath(checks_path.parent) != os.path.realpath(topic):
            raise CheckUsageError(f"{CHECKS_FILE} の配置境界が不正")
        data = load_paper_checks(topic)
        papers = data["papers"]
        new_doi = fetch.normalize_doi(str(entry.get("doi") or "")) or None
        new_sf = entry.get("source_file")
        new_name = entry.get("name")

        to_remove: list[str] = []
        for k, old in papers.items():
            if not isinstance(old, dict):
                continue
            old_doi = fetch.normalize_doi(str(old.get("doi") or "")) or None
            old_sf = old.get("source_file")
            old_name = old.get("name")
            same_identity = (
                (bool(new_sf) and old_sf == new_sf)
                or (bool(new_name) and old_name == new_name)
            )
            if new_doi and old_doi:
                if old_doi != new_doi and same_identity:
                    raise CheckUsageError("既存の別 DOI 論文と同じ source_file / name は指定できません")
                if old_doi == new_doi:
                    if not explicit_source and not new_sf and isinstance(old_sf, str) and old_sf:
                        entry["source_file"] = new_sf = old_sf
                    if not explicit_name and isinstance(old_name, str) and old_name:
                        entry["name"] = new_name = old_name
                    entry["key"] = _entry_key(new_sf, new_name, new_doi)
                    if k != entry["key"]:
                        to_remove.append(k)
            elif old_doi and not new_doi and same_identity:
                raise CheckUsageError("既存の DOI 付き論文記録を DOI 無しで上書きできません")
            elif new_doi and not old_doi and same_identity:
                if old.get("status") == STATUS_ANOMALY and entry.get("status") != STATUS_ANOMALY:
                    raise CheckUsageError("異常記録のある DOI 未設定項目へ別状態の DOI 記録は上書きできません")
                if not explicit_source and not new_sf and isinstance(old_sf, str) and old_sf:
                    entry["source_file"] = new_sf = old_sf
                if not explicit_name and isinstance(old_name, str) and old_name:
                    entry["name"] = new_name = old_name
                entry["key"] = _entry_key(new_sf, new_name, new_doi)
                if k != entry["key"]:
                    to_remove.append(k)
            elif not new_doi and not old_doi:
                if same_identity:
                    if not explicit_source and not new_sf and isinstance(old_sf, str) and old_sf:
                        entry["source_file"] = new_sf = old_sf
                    if not explicit_name and isinstance(old_name, str) and old_name:
                        entry["name"] = new_name = old_name
                    entry["key"] = _entry_key(new_sf, new_name, new_doi)
                    if k != entry["key"]:
                        to_remove.append(k)

        for k in to_remove:
            del papers[k]
        papers[entry["key"]] = entry
        data["updated_at"] = stamp
        _core.atomic_write_json(checks_path, data)


def run_check(args: argparse.Namespace) -> tuple[dict, int]:
    topic = _require_topic_dir(args.topic_dir)
    if args.no_open_data and args.data_file:
        raise CheckUsageError("--no-open-data と --data-file は同時指定できない")
    stamp = _now_iso(args.now)
    sf, stem, norm_doi = _resolve_target_identity(topic, source=args.source, name=args.name, doi=args.doi)

    grim_specs = [parse_grim_spec(s) for s in args.grim]
    prob_specs = [tok.strip() for raw in args.prob_cols for tok in raw.split(",") if tok.strip()]
    comp_groups = [
        _parse_composition_group(raw)
        for raw in args.composition_cols
        if raw.strip()
    ]

    feed_paths = [Path(p) for p in args.audit_feed]
    data_paths = [Path(p) for p in args.data_file]

    anomalies: list[dict] = []
    warnings: list[str] = []
    checked_items: list[str] = []

    def add_item(item: str) -> None:
        if item not in checked_items:
            checked_items.append(item)

    retraction_state = "none_reported"
    if feed_paths:
        feed_anom, feed_ret = _check_audit_feeds(feed_paths, norm_doi)
        anomalies.extend(feed_anom)
        if feed_ret:
            retraction_state = feed_ret
        if norm_doi:
            add_item("audit_feed")
        else:
            warnings.append("DOI 未解決のため --audit-feed の照合を省略した")

    if args.check_remote and norm_doi:
        rem_anom, rem_state, rem_warn = _check_remote_retraction(norm_doi)
        anomalies.extend(rem_anom)
        warnings.extend(rem_warn)
        if rem_state == "retracted" or (rem_state == "concern" and retraction_state != "retracted"):
            retraction_state = rem_state
        elif retraction_state == "none_reported":
            retraction_state = rem_state
        if rem_state != "unknown":
            add_item("retraction_notice")

    data_file_records: list[dict] = []
    verified_blobs: list[tuple[Path, Path, bytes]] = []
    per_file_entries: list[tuple[Path, Path, list[SheetTable], list[dict]]] = []
    seen_real_paths: set[Path] = set()
    hash_to_paths: dict[str, list[Path]] = {}
    all_tables: list[SheetTable] = []

    for dp in data_paths:
        raw_bytes, tables, xlsx_anom = _load_data_file(dp)
        digest = _sha256_bytes(raw_bytes)
        real_dp = Path(os.path.realpath(dp))
        if real_dp not in seen_real_paths:
            seen_real_paths.add(real_dp)
            hash_to_paths.setdefault(digest, []).append(dp)
            data_file_records.append({"path": str(dp), "sha256": digest})
            verified_blobs.append((dp, real_dp, raw_bytes))
            per_file_entries.append((dp, real_dp, tables, xlsx_anom))
            anomalies.extend(xlsx_anom)
            for tbl in tables:
                warnings.extend(tbl.warnings)
            all_tables.extend(tables)

    _validate_column_specs(all_tables, prob_specs, comp_groups)

    if len(data_file_records) >= 2:
        add_item("file_hash_duplicate")
        for digest, paths in hash_to_paths.items():
            if len(paths) >= 2:
                names = ", ".join(p.name for p in paths)
                anomalies.append({
                    "check": "file_hash_duplicate",
                    "location": names,
                    "detail": f"異なる添付ファイルが同一 SHA-256 ({digest[:12]}...) のため重複資料の疑いあり",
                })

    eval_prng = eval_frac = eval_mid = eval_clone = eval_arith_tbl = 0
    prng_anom: list[dict] = []
    frac_anom: list[dict] = []
    mid_anom: list[dict] = []
    clone_anom: list[dict] = []
    arith_tbl_anom: list[dict] = []
    per_file_eval: dict[Path, int] = {}
    per_file_anom: dict[Path, bool] = {}

    for _dp, real_dp, f_tables, f_xanom in per_file_entries:
        f_eval = 0
        f_has_anom = bool(f_xanom)
        for tbl in f_tables:
            a1, e1 = _check_prng_seed_match(tbl)
            a2, e2 = _check_fractional_duplication(tbl)
            a3, e3 = _check_midpoint_interpolation(tbl)
            a4, e4 = _check_scaled_clone_series(tbl)
            prng_anom.extend(a1)
            frac_anom.extend(a2)
            mid_anom.extend(a3)
            clone_anom.extend(a4)
            eval_prng += e1
            eval_frac += e2
            eval_mid += e3
            eval_clone += e4
            f_eval += e1 + e2 + e3 + e4
            if a1 or a2 or a3 or a4:
                f_has_anom = True
        if f_tables:
            fa_arith, fe_arith = _check_arithmetic_tables(f_tables, prob_specs, comp_groups)
            arith_tbl_anom.extend(fa_arith)
            eval_arith_tbl += fe_arith
            f_eval += fe_arith
            if fa_arith:
                f_has_anom = True
        per_file_eval[real_dp] = f_eval
        per_file_anom[real_dp] = f_has_anom

    if eval_prng > 0 or prng_anom:
        add_item("prng_seed_match")
    if eval_frac > 0 or frac_anom:
        add_item("fractional_duplication")
    if eval_mid > 0 or mid_anom:
        add_item("midpoint_interpolation")
    if eval_clone > 0 or clone_anom:
        add_item("scaled_clone_series")
    anomalies.extend(prng_anom)
    anomalies.extend(frac_anom)
    anomalies.extend(mid_anom)
    anomalies.extend(clone_anom)
    anomalies.extend(arith_tbl_anom)

    eval_grim = 0
    grim_anom: list[dict] = []
    if grim_specs:
        grim_anom, eval_grim, grim_warn = _check_grim_specs(grim_specs)
        anomalies.extend(grim_anom)
        warnings.extend(grim_warn)
    if eval_grim > 0 or eval_arith_tbl > 0 or grim_anom or arith_tbl_anom:
        add_item("arithmetic_consistency")

    mekiki_used = False
    scrutinized_paths: set[Path] = set()
    mekiki_bin = _detect_mekiki_bin(args.mekiki, real_topic=topic)
    if mekiki_bin and (verified_blobs or (args.check_remote and norm_doi)):
        scrutinized_paths, mk_paper_checked, mk_paper_clear, mk_anom, mk_warn, mk_ret = _run_mekiki(
            mekiki_bin, args.mekiki, verified_blobs, norm_doi, args.check_remote)
        warnings.extend(mk_warn)
        anomalies.extend(mk_anom)
        if mk_ret:
            retraction_state = "retracted"
            add_item("retraction_notice")
        elif mk_paper_clear:
            if retraction_state in ("none_reported", "unknown"):
                retraction_state = "clear"
            add_item("retraction_notice")
        if scrutinized_paths:
            add_item("mekiki_scrutinize")
        mekiki_used = bool(scrutinized_paths) or mk_paper_checked

    if not anomalies:
        for dp, real_dp, _ft, _fx in per_file_entries:
            file_verified = (per_file_eval.get(real_dp, 0) > 0) or (real_dp in scrutinized_paths) or per_file_anom.get(real_dp, False)
            if not file_verified and (dp.suffix.lower() in TABULAR_EXTENSIONS or len(per_file_entries) < 2):
                raise CheckUsageError(
                    f"指定された --data-file から検査可能な精度・長さの数値系列を抽出できません: {dp.name}"
                )

    if data_paths:
        substantive_checked = bool(per_file_entries) and all(
            (per_file_eval.get(rdp, 0) > 0) or (rdp in scrutinized_paths)
            for _dp, rdp, _ft, _fx in per_file_entries
        )
    else:
        substantive_checked = (eval_grim > 0) or (retraction_state == "clear")

    if anomalies:
        status = STATUS_ANOMALY
    elif args.no_open_data:
        status = STATUS_NO_OPEN_DATA
    elif substantive_checked:
        status = STATUS_PASSED
    else:
        status = STATUS_UNCHECKED

    checked_labels = [CHECK_ITEM_LABELS.get(item, item) for item in checked_items]
    entry = {
        "key": _entry_key(sf, stem, norm_doi),
        "name": stem,
        "source_file": sf,
        "doi": norm_doi,
        "status": status,
        "status_label": STATUS_LABELS[status],
        "status_line": "",
        "checked_items": checked_items,
        "checked_labels": checked_labels,
        "data_files": data_file_records,
        "retraction_state": retraction_state,
        "anomalies": anomalies,
        "mekiki_used": mekiki_used,
        "warnings": warnings,
        "checked_at": stamp,
    }
    entry["status_line"] = format_integrity_line(entry)
    _save_paper_entry(
        topic,
        entry,
        stamp,
        explicit_source=args.source is not None,
        explicit_name=args.name is not None,
    )

    exit_code = 1 if (args.fail_on_anomaly and status == STATUS_ANOMALY) else 0
    return entry, exit_code


def topic_status(topic_dir: Path) -> dict:
    topic = _require_topic_dir(topic_dir)
    data = load_paper_checks(topic)
    papers = dict(data["papers"])
    recorded_dois = {
        fetch.normalize_doi(str(e.get("doi") or ""))
        for e in papers.values()
        if isinstance(e, dict) and e.get("doi")
    }
    _, _, doi_recs = _collect_topic_doi_index(topic)
    for rec in doi_recs:
        doi = rec["doi"]
        if doi in recorded_dois:
            continue
        key = f"doi:{doi}"
        if key not in papers:
            entry = {
                "key": key,
                "name": rec.get("name"),
                "source_file": rec.get("source_file"),
                "doi": doi,
                "status": STATUS_UNCHECKED,
                "status_label": STATUS_LABELS[STATUS_UNCHECKED],
                "status_line": format_integrity_line(None),
                "checked_items": [],
                "checked_labels": [],
                "data_files": [],
                "retraction_state": "none_reported",
                "anomalies": [],
                "mekiki_used": False,
                "warnings": [],
                "checked_at": None,
            }
            papers[key] = entry
    return {
        "schema_version": SCHEMA_VERSION,
        "topic": str(topic),
        "papers": papers,
    }


def _inspect_quote_ref(
    topic: Path,
    *,
    source_file: str | None = None,
    origin_or_url: str | None = None,
    urls: tuple[object, ...] | list[object] = (),
    doi: str | None = None,
) -> tuple[dict | None, str | None]:
    raw_urls = tuple(v for v in (doi, origin_or_url, *urls) if isinstance(v, str) and v.strip())
    dois = collect_reference_dois(topic, source_file=source_file, raw_urls=raw_urls)
    resolved_doi = dois[0] if dois else None
    entry = lookup_paper_integrity(
        topic, source_file=source_file, origin_or_url=origin_or_url, urls=urls, doi=doi
    )
    if resolved_doi is None and isinstance(entry, dict) and isinstance(entry.get("doi"), str) and entry["doi"].strip():
        resolved_doi = fetch.normalize_doi(entry["doi"])
    return entry, resolved_doi


def _iter_digest_sentences(data: dict):
    levels = data.get("levels") if isinstance(data.get("levels"), dict) else {}
    for lv_name, lv in levels.items():
        if not isinstance(lv, dict):
            continue
        for idx, s in enumerate(lv.get("summary") or [], start=1):
            yield f"digest.json:{lv_name}.summary[{idx}]", s
        for t in lv.get("terms") or []:
            if isinstance(t, dict):
                for idx, s in enumerate(t.get("sentences") or [], start=1):
                    yield f"digest.json:{lv_name}.terms({t.get('term')})[{idx}]", s
        for a in lv.get("answers") or []:
            if isinstance(a, dict):
                for idx, s in enumerate(a.get("sentences") or [], start=1):
                    yield f"digest.json:{lv_name}.answers({a.get('claim')})[{idx}]", s
        for q in lv.get("quiz") or []:
            if isinstance(q, dict):
                for idx, s in enumerate(q.get("answer") or [], start=1):
                    yield f"digest.json:{lv_name}.quiz[{idx}]", s
    for idx, s in enumerate(data.get("people_places") or [], start=1):
        yield f"digest.json:people_places[{idx}]", s


def verify_topic(topic_dir: Path, *, require_checked: bool = False) -> tuple[dict, int]:
    topic = _require_topic_dir(topic_dir)
    if (topic / CHECKS_FILE).exists() or (topic / CHECKS_FILE).is_symlink():
        load_paper_checks(topic)

    errors: list[str] = []
    warnings: list[str] = []

    def check_quote(where: str, q: dict, *, allow_anomaly: bool = False) -> None:
        if not isinstance(q, dict):
            return
        raw_urls = tuple(
            v for v in (q.get("doi"), q.get("origin"), q.get("url"))
            if isinstance(v, str) and v.strip()
        )
        entry, doi = _inspect_quote_ref(
            topic,
            source_file=q.get("file") if isinstance(q.get("file"), str) else None,
            urls=raw_urls,
        )
        if entry is not None and entry.get("status") == STATUS_ANOMALY:
            if not allow_anomaly:
                errors.append(f"{where}: {entry.get('key')} ({format_integrity_line(entry)}) を現役根拠に使用")
        elif require_checked and doi and (entry is None or entry.get("status") not in VALID_DECIDED_STATUSES):
            errors.append(f"{where}: DOI 論文 {doi} のデータ整合性が未確認（--require-checked）")

    extracts_path = topic / "extracts.json"
    if extracts_path.exists():
        try:
            ext = json.loads(_read_regular_file(extracts_path).decode("utf-8"))
        except (ValueError, RecursionError, UnicodeDecodeError) as exc:
            raise CheckUsageError(f"extracts.json を読めない: {exc}") from exc
        if isinstance(ext, dict):
            for idx, c in enumerate(ext.get("claims") or [], start=1):
                if not isinstance(c, dict):
                    continue
                c_status = OLD_CLAIM_STATUS.get(c.get("status"), c.get("status"))
                downgraded = c_status in ("一部のみ", "根拠なし")
                for q in c.get("quotes") or []:
                    check_quote(f"extracts.json:claims[{idx}] ({c.get('claim', '')})", q, allow_anomaly=downgraded)
            for idx, d in enumerate(ext.get("disagreements") or [], start=1):
                if not isinstance(d, dict):
                    continue
                for q in d.get("quotes") or []:
                    check_quote(f"extracts.json:disagreements[{idx}]", q, allow_anomaly=True)

    digest_path = topic / "digest.json"
    if digest_path.exists():
        try:
            dig = json.loads(_read_regular_file(digest_path).decode("utf-8"))
        except (ValueError, RecursionError, UnicodeDecodeError) as exc:
            raise CheckUsageError(f"digest.json を読めない: {exc}") from exc
        if isinstance(dig, dict):
            for where, s in _iter_digest_sentences(dig):
                if isinstance(s, dict):
                    for q in s.get("quotes") or []:
                        check_quote(where, q, allow_anomaly=False)

    facts_path = topic / "ledger" / "facts.jsonl"
    if facts_path.exists():
        raw_facts = _read_regular_file(facts_path)
        for lineno, line in enumerate(raw_facts.decode("utf-8", errors="replace").splitlines(), start=1):
            if not line.strip():
                continue
            try:
                fact = json.loads(line)
            except (ValueError, RecursionError) as exc:
                raise CheckUsageError(f"ledger/facts.jsonl:{lineno} が破損している: {exc}") from exc
            if not isinstance(fact, dict) or fact.get("status") != "active":
                continue
            fid = fact.get("id") or f"line:{lineno}"
            raw_urls = tuple(
                v for v in (fact.get("doi"), fact.get("origin"), fact.get("url"))
                if isinstance(v, str) and v.strip()
            )
            entry, doi = _inspect_quote_ref(
                topic,
                source_file=fact.get("file") if isinstance(fact.get("file"), str) else None,
                urls=raw_urls,
            )
            if entry is not None and entry.get("status") == STATUS_ANOMALY:
                errors.append(f"ledger/facts.jsonl:{fid}: {entry.get('key')} ({format_integrity_line(entry)}) が active")
            elif require_checked and doi and (entry is None or entry.get("status") not in VALID_DECIDED_STATUSES):
                errors.append(f"ledger/facts.jsonl:{fid}: DOI 論文 {doi} のデータ整合性が未確認（--require-checked）")

    ok = not errors
    result = {
        "schema_version": SCHEMA_VERSION,
        "topic": str(topic),
        "ok": ok,
        "require_checked": require_checked,
        "errors": errors,
        "warnings": warnings,
    }
    return result, 0 if ok else 1


# ---------------------------------------------------------------------------
# 8. CLI エントリポイント
# ---------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="学術論文データ整合性の決定論チェッカー",
        allow_abbrev=False,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_check = sub.add_parser("check", help="単一論文の整合性を検査して paper-checks.json へ記録する", allow_abbrev=False)
    p_check.add_argument("topic_dir", type=Path)
    p_check.add_argument("--source", default=None, help="sources/ 内のファイル名")
    p_check.add_argument("--name", default=None, help="論文識別ステム")
    p_check.add_argument("--doi", default=None, help="DOI")
    p_check.add_argument("--data-file", action="append", default=[], help="生データ・添付ファイル（複数指定可）")
    p_check.add_argument("--no-open-data", action="store_true", help="公開生データが存在しないことを記録")
    p_check.add_argument("--grim", action="append", default=[], help="GRIM 検査仕様 N=...,mean=...[,items=...][,label=...]")
    p_check.add_argument("--composition-cols", action="append", default=[], help="構成比の列名/1始まり列番号群（ratio:/pct: 明示可）")
    p_check.add_argument("--prob-cols", action="append", default=[], help="確率・p値の列名/1始まり列番号")
    p_check.add_argument("--check-remote", action="store_true", help="Crossref / OpenAlex へ撤回・懸念表明を照会")
    p_check.add_argument("--audit-feed", action="append", default=[], help="既存監査台帳 JSON / JSONL パス")
    p_check.add_argument("--mekiki", choices=("auto", "off", "require"), default="auto", help="mekiki CLI 連携モード")
    p_check.add_argument("--fail-on-anomaly", action="store_true", help="異常検出時に終了コード 1 を返す")
    p_check.add_argument("--now", default=None, help="記録時刻の固定（ISO8601）")
    p_check.add_argument("--json", action="store_true", help="JSON 出力（互換フラグ）")

    p_status = sub.add_parser("status", help="トピック内の全論文の整合性状態を表示する", allow_abbrev=False)
    p_status.add_argument("topic_dir", type=Path)
    p_status.add_argument("--json", action="store_true", help="JSON 出力（互換フラグ）")

    p_verify = sub.add_parser("verify-topic", help="異常データ引用や未確認論文をトピック横断で検証する", allow_abbrev=False)
    p_verify.add_argument("topic_dir", type=Path)
    p_verify.add_argument("--require-checked", action="store_true", help="引用 DOI 論文が未確認なら失敗にする")
    p_verify.add_argument("--json", action="store_true", help="JSON 出力（互換フラグ）")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    try:
        if args.command == "check":
            result, code = run_check(args)
        elif args.command == "status":
            result, code = topic_status(args.topic_dir), 0
        else:
            result, code = verify_topic(args.topic_dir, require_checked=args.require_checked)
    except (CheckUsageError, OSError) as exc:
        print(f"エラー: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":
    _core.ensure_utf8_stdio()
    sys.exit(main())
