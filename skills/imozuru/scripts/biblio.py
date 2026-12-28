#!/usr/bin/env python3
"""収集済み文献から BibTeX/RIS・PRISMA-S 16項目探索記録・ペイウォールキューを完全ローカルで生成する。

外部通信は一切行わず、層1（sources/・fetch-log.jsonl・corpus.jsonl）と層2（candidates.jsonl）および
層4（queries.jsonl）を読み取って、層4成果物と層2 inbox/<stem>.meta.json 雛形を原子的に書き出す。

使い方:
    biblio.py export <topic_dir> [--format bib|ris|both] [--scope saved|candidates] [--out-dir <dir>] [--json]
    biblio.py prisma <topic_dir> [--now ISO] [--json]
    biblio.py queue  <topic_dir> [--proxy-template URL_TPL] [--overwrite-meta] [--now ISO] [--json]
    biblio.py route  [--doi DOI] [--url URL] [--title TITLE] [--db NAME] [--oa-url URL ...]
                     [--topic-dir DIR] [--name NAME] [--write-queue] [--now ISO]
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import sys
import unicodedata
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _core  # noqa: E402
import corpus  # noqa: E402
import fetch  # noqa: E402

SCHEMA_VERSION = 1
CANDIDATES_FILE = "candidates.jsonl"
QUERIES_FILE = "queries.jsonl"
BIB_FILE = "bibliography.bib"
RIS_FILE = "bibliography.ris"
PRISMA_JSON_FILE = "prisma-s.json"
PRISMA_MD_FILE = "prisma-s.md"
PAYWALL_QUEUE_FILE = "paywall-queue.json"
INBOX_DIR_NAME = "inbox"
MAX_METADATA_BYTES = 64 * 1024 * 1024

# PRISMA-S 項目1・2で混同を避けるため、DB名とプラットフォーム／API名を対で固定する。
DATABASE_PLATFORM_LABELS: dict[str, str] = {
    "openalex": "OpenAlex (OpenAlex REST API /works)",
    "crossref": "Crossref (Crossref REST API /works)",
    "pubmed": "PubMed (NCBI E-utilities esearch/efetch API)",
    "s2": "Semantic Scholar (Academic Graph REST API v1)",
    "arxiv": "arXiv (arXiv Atom API)",
    "jstage": "J-STAGE (JST WebAPI service=3)",
    "cinii": "CiNii Research (NII OpenSearch API v2)",
}

CINII_PRISMA_SKIP_NOTE = (
    "IMOZURU_CINII_APPID 未設定のため skipped_no_appid（国立情報学研究所の無料アプリケーション ID 登録で有効化）"
)
NO_LIMITS_TEXT = "制限なし（発行年・言語・OAフィルタ未適用）"
DEDUP_ALGORITHM_LABEL = "imozuru-dedup-v1 (doi_key + external_id + norm_title_author_year)"

_BIDI_CODEPOINTS = frozenset({
    *range(0x202A, 0x202F),
    *range(0x2066, 0x206A),
    0x061C,
    0x200E,
    0x200F,
})
_PRESERVED_FORMAT_CODEPOINTS = frozenset({0x200C, 0x200D, *range(0xFE00, 0xFE10)})
_CITATION_KEY_RE = re.compile(r"^[A-Za-z0-9_:-]{1,64}$")
_URL_IN_TEXT = re.compile(r"https?://[^\s\"'<>)\]]+")
_REGISTRY_HOSTS = frozenset({
    "clinicaltrials.gov",
    "umin.ac.jp",
    "upload.umin.ac.jp",
    "crd.york.ac.uk",
    "chictr.org.cn",
    "isrctn.com",
    "euclinicaltrials.eu",
})
_SECRET_ENV_NAMES = (
    "IMOZURU_NCBI_API_KEY",
    "IMOZURU_OPENALEX_API_KEY",
    "IMOZURU_S2_API_KEY",
    "IMOZURU_CINII_APPID",
)

# 1パス変換で置換後の文字列にある \ や {} を二重エスケープさせず、LaTeX コマンド注入を完全に封じる。
_BIBTEX_ESCAPE_TABLE = str.maketrans({
    "\\": r"\textbackslash{}",
    "{": r"\{",
    "}": r"\}",
    "%": r"\%",
    "$": r"\$",
    "&": r"\&",
    "#": r"\#",
    "_": r"\_",
    "~": r"\textasciitilde{}",
    "^": r"\textasciicircum{}",
})


# doi / url は biblatex の verbatim 扱いとするため _ % & # ~ ^ は保持し、TeX 構文を壊す 3 文字だけ除去する
_BIBTEX_VERBATIM_STRIP_TABLE = str.maketrans({
    "\\": "",
    "{": "",
    "}": "",
})


# ---------------------------------------------------------------------------
# 文字サニタイズ・エスケープ・境界確認
# ---------------------------------------------------------------------------

def sanitize_biblio_text(value: object) -> str:
    """制御文字・ESC・Bidi・不可視空白を除去し、ZWJ/ZWNJ/異体字セレクタを保った単一行文字列にする。"""
    if value is None:
        return ""
    out: list[str] = []
    for ch in str(value):
        cp = ord(ch)
        if cp in _PRESERVED_FORMAT_CODEPOINTS:
            out.append(ch)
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
    return " ".join("".join(out).split())


def redact_text_secrets(text: object) -> str:
    """自由文やエラー文字列の中の URL クエリ秘密鍵・連絡先メール・プロキシURLおよび環境変数の生秘密値をマスクする。"""
    cleaned = sanitize_biblio_text(text)

    def _mask_url(match: re.Match[str]) -> str:
        raw_url = match.group(0)
        if _core.is_proxy_host(raw_url):
            return "[REDACTED_PROXY_URL]"
        return _core.redact_logged_url(raw_url)

    cleaned = _URL_IN_TEXT.sub(_mask_url, cleaned)
    for env_name in _SECRET_ENV_NAMES:
        secret = os.environ.get(env_name, "").strip()
        if secret:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    return cleaned


def escape_bibtex(value: object) -> str:
    """サニタイズ後の文字列に対し TeX 特殊10文字を一括エスケープする。"""
    return sanitize_biblio_text(value).translate(_BIBTEX_ESCAPE_TABLE)


def escape_bibtex_verbatim(value: object) -> str:
    """doi/url 用: リンクを壊す _ % & # ~ ^ は保持し、TeX 命令注入の起点となる \\ { } と制御文字のみ除去する。"""
    return sanitize_biblio_text(value).translate(_BIBTEX_VERBATIM_STRIP_TABLE)


def sanitize_ris_value(value: object) -> str:
    """RIS の行頭タグ偽装（\\r・\\n・U+2028・U+2029 による ER/TY 注入）を無害化する。"""
    return sanitize_biblio_text(value)


def safe_canonical_url(doi: object, fallback_url: object) -> str | None:
    """DOI があれば正規 DOI URL を優先し、無ければ http(s)・非海賊版・非プロキシ・秘密除去済みの URL のみ返す。

    機関プロキシ URL（ezproxy / OpenAthens / Shibboleth 等）が fallback_url に入っていても、
    DOI がある文献は https://doi.org/<doi> へ正規化し、DOI 無しなら None を返して公開漏洩を防ぐ。
    """
    norm_doi = fetch.normalize_doi(str(doi or ""))
    if norm_doi:
        return f"https://doi.org/{norm_doi}"
    if not isinstance(fallback_url, str) or not fallback_url.strip():
        return None
    raw = fallback_url.strip()
    try:
        _core.normalize_origin(raw)
        parts = urllib.parse.urlsplit(raw)
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return None
    if parts.username or parts.password or _core.is_pirate_host(raw) or _core.is_proxy_host(raw):
        return None
    return _core.redact_logged_url(raw)


def _require_topic_dir(topic: Path) -> Path:
    if topic.is_symlink():
        raise ValueError(f"topic_dir に symlink は指定できない: {topic}")
    if not topic.exists() or not topic.is_dir():
        raise ValueError(f"topic_dir が存在しないかフォルダではない: {topic}")
    return Path(os.path.realpath(topic))


def _read_topic_jsonl(real_topic: Path, filename: str) -> list[dict[str, object]]:
    path = real_topic / filename
    if not path.exists() and not path.is_symlink():
        return []
    if path.is_symlink():
        target = Path(os.path.realpath(path))
        if target != real_topic and real_topic not in target.parents:
            raise ValueError(f"{filename} が topic_dir の外を指す symlink")
    if not path.is_file():
        raise ValueError(f"{filename} が通常ファイルではない")
    with io.FileIO(path, "rb") as f:
        data = f.read(MAX_METADATA_BYTES + 1)
    if len(data) > MAX_METADATA_BYTES:
        raise ValueError(f"{filename} が {MAX_METADATA_BYTES:,} バイトを超える")
    rows: list[dict[str, object]] = []
    for raw in data.split(b"\n"):
        raw = raw.rstrip(b"\r")
        if not raw.strip():
            continue
        try:
            obj = json.loads(raw.decode("utf-8"))
        except ValueError:
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


# ---------------------------------------------------------------------------
# 1. BibTeX / RIS エクスポート
# ---------------------------------------------------------------------------

def build_citation_key(record: dict[str, object], used_keys: set[str]) -> str:
    """[A-Za-z0-9_:-]{1,64} に厳密適合する一意な引用キーを生成し、衝突時は a, b... を付与する。"""
    authors = record.get("authors") if isinstance(record.get("authors"), list) else []
    first_family = ""
    if authors and isinstance(authors[0], dict):
        first_family = str(authors[0].get("family") or "")
    ascii_author = re.sub(r"[^A-Za-z0-9]+", "", unicodedata.normalize("NFKD", first_family)).lower()[:20]
    if not ascii_author:
        ascii_author = re.sub(r"[^A-Za-z0-9]+", "", str(record.get("expected_source_name") or "").split("-")[0]).lower()[:16] or "ref"

    raw_year = record.get("year")
    pub = str(record.get("published") or "")
    if type(raw_year) is int and 1000 <= raw_year <= 9999:
        year_part = str(raw_year)
    elif len(pub) >= 4 and pub[:4].isascii() and pub[:4].isdigit():
        year_part = pub[:4]
    else:
        year_part = "nd"

    title = str(record.get("title") or "")
    ascii_words = [w.lower() for w in re.findall(r"[A-Za-z0-9]{3,}", unicodedata.normalize("NFKD", title))]
    if ascii_words:
        title_part = ascii_words[0][:18]
    else:
        seed = str(record.get("work_key") or record.get("doi") or record.get("primary_url") or title)
        title_part = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:8]

    base = f"{ascii_author}_{year_part}_{title_part}"[:58]
    base = re.sub(r"[^A-Za-z0-9_:-]", "_", base).strip("_") or "ref_nd"

    if base not in used_keys:
        assert _CITATION_KEY_RE.fullmatch(base)
        used_keys.add(base)
        return base

    for code in range(ord("a"), ord("z") + 1):
        cand = f"{base}{chr(code)}"
        if cand not in used_keys:
            assert _CITATION_KEY_RE.fullmatch(cand)
            used_keys.add(cand)
            return cand
    seq = 2
    while True:
        cand = f"{base[:56]}_{seq}"
        if cand not in used_keys:
            assert _CITATION_KEY_RE.fullmatch(cand)
            used_keys.add(cand)
            return cand
        seq += 1


def format_bibtex_entry(record: dict[str, object], citation_key: str) -> str:
    """単一書誌レコードから TeX インジェクション無害化済みの BibTeX エントリ文字列を組む。"""
    if not _CITATION_KEY_RE.fullmatch(citation_key):
        raise ValueError(f"不正な引用キー: {citation_key!r}")
    venue = sanitize_biblio_text(record.get("venue"))
    entry_type = "article" if venue else "misc"

    fields: list[tuple[str, str]] = []
    title = escape_bibtex(record.get("title") or record.get("expected_source_name") or citation_key)
    fields.append(("title", title))

    authors_raw = record.get("authors") if isinstance(record.get("authors"), list) else []
    author_strs: list[str] = []
    for au in authors_raw:
        if not isinstance(au, dict):
            continue
        fam = escape_bibtex(au.get("family"))
        giv = escape_bibtex(au.get("given"))
        if fam:
            author_strs.append(f"{fam}, {giv}" if giv else fam)
    if author_strs:
        fields.append(("author", " and ".join(author_strs)))

    if venue:
        fields.append(("journal" if entry_type == "article" else "howpublished", escape_bibtex(venue)))

    year = record.get("year")
    pub = sanitize_biblio_text(record.get("published"))
    if type(year) is int and 1000 <= year <= 9999:
        fields.append(("year", str(year)))
    elif len(pub) >= 4 and pub[:4].isascii() and pub[:4].isdigit():
        fields.append(("year", pub[:4]))

    for bib_key, rec_key in (("volume", "volume"), ("number", "issue"), ("pages", "pages")):
        val = escape_bibtex(record.get(rec_key))
        if val:
            fields.append((bib_key, val))

    norm_doi = fetch.normalize_doi(str(record.get("doi") or ""))
    if norm_doi:
        clean_doi = escape_bibtex_verbatim(norm_doi)
        if clean_doi:
            fields.append(("doi", clean_doi))

    safe_url = safe_canonical_url(norm_doi or None, record.get("primary_url"))
    if safe_url:
        clean_url = escape_bibtex_verbatim(safe_url)
        if clean_url:
            fields.append(("url", clean_url))

    abstract = escape_bibtex(record.get("abstract"))
    if abstract:
        fields.append(("abstract", abstract))

    lines = [f"@{entry_type}{{{citation_key},"]
    for idx, (k, v) in enumerate(fields):
        comma = "," if idx < len(fields) - 1 else ""
        lines.append(f"  {k} = {{{v}}}{comma}")
    lines.append("}")
    return "\n".join(lines)


def format_ris_entry(record: dict[str, object]) -> str:
    """単一書誌レコードから改行タグ注入を無害化した RIS エントリ文字列を組む。"""
    venue = sanitize_ris_value(record.get("venue"))
    ris_type = "JOUR" if venue else "GEN"
    lines = [f"TY  - {ris_type}"]

    title = sanitize_ris_value(record.get("title") or record.get("expected_source_name") or "Untitled")
    if title:
        lines.append(f"TI  - {title}")

    authors_raw = record.get("authors") if isinstance(record.get("authors"), list) else []
    for au in authors_raw:
        if not isinstance(au, dict):
            continue
        fam = sanitize_ris_value(au.get("family"))
        giv = sanitize_ris_value(au.get("given"))
        if fam:
            lines.append(f"AU  - {fam}, {giv}" if giv else f"AU  - {fam}")

    year = record.get("year")
    pub = sanitize_ris_value(record.get("published"))
    if type(year) is int and 1000 <= year <= 9999:
        lines.append(f"PY  - {year}")
    elif len(pub) >= 4 and pub[:4].isascii() and pub[:4].isdigit():
        lines.append(f"PY  - {pub[:4]}")
    if pub:
        lines.append(f"DA  - {pub}")

    if venue:
        lines.append(f"JO  - {venue}")
    vol = sanitize_ris_value(record.get("volume"))
    if vol:
        lines.append(f"VL  - {vol}")
    iss = sanitize_ris_value(record.get("issue"))
    if iss:
        lines.append(f"IS  - {iss}")

    pages = sanitize_ris_value(record.get("pages"))
    if pages:
        if "-" in pages:
            sp, _, ep = pages.partition("-")
            if sp.strip():
                lines.append(f"SP  - {sp.strip()}")
            if ep.strip():
                lines.append(f"EP  - {ep.strip()}")
        else:
            lines.append(f"SP  - {pages}")

    norm_doi = fetch.normalize_doi(str(record.get("doi") or ""))
    if norm_doi:
        lines.append(f"DO  - {sanitize_ris_value(norm_doi)}")

    safe_url = safe_canonical_url(norm_doi or None, record.get("primary_url"))
    if safe_url:
        lines.append(f"UR  - {sanitize_ris_value(safe_url)}")

    abstract = sanitize_ris_value(record.get("abstract"))
    if abstract:
        lines.append(f"AB  - {abstract}")

    lines.append("ER  - ")
    return "\n".join(lines)


def _candidate_url_keys(cand: dict[str, object]) -> set[str]:
    keys: set[str] = set()
    doi = fetch.normalize_doi(str(cand.get("doi") or ""))
    if doi:
        k = _core.normalize_url_key(f"https://doi.org/{doi}")
        if k:
            keys.add(k)
    prim = cand.get("primary_url")
    if isinstance(prim, str) and prim:
        k = _core.normalize_url_key(prim)
        if k:
            keys.add(k)
    for u in cand.get("oa_urls") if isinstance(cand.get("oa_urls"), list) else []:
        if isinstance(u, str) and u:
            k = _core.normalize_url_key(u)
            if k:
                keys.add(k)
    wk = cand.get("work_key")
    if isinstance(wk, str) and wk.startswith(("doi:", "arxiv:")):
        keys.add(wk)
    return keys


def _collect_export_records(real_topic: Path, scope: str) -> list[dict[str, object]]:
    candidates = _read_topic_jsonl(real_topic, CANDIDATES_FILE)
    queries = _read_topic_jsonl(real_topic, QUERIES_FILE)
    corpus_rows = corpus.read_corpus_rows(real_topic)

    title_by_ukey: dict[str, str] = {}
    for qrow in queries:
        for h in qrow.get("hits") if isinstance(qrow.get("hits"), list) else []:
            if isinstance(h, dict) and isinstance(h.get("url"), str):
                uk = _core.normalize_url_key(h["url"])
                t = sanitize_biblio_text(h.get("title"))
                if uk and t and uk not in title_by_ukey:
                    title_by_ukey[uk] = t

    saved_rows = [r for r in corpus_rows if r.get("url_state") == "saved_verified"]
    saved_ukeys: set[str] = set()
    saved_names: set[str] = set()
    for r in saved_rows:
        if isinstance(r.get("url_key"), str) and r["url_key"]:
            saved_ukeys.add(r["url_key"])
        if isinstance(r.get("origin_key"), str) and r["origin_key"] not in ("", _core.UNKNOWN_ORIGIN):
            saved_ukeys.add(r["origin_key"])
        if isinstance(r.get("name"), str) and r["name"]:
            saved_names.add(r["name"])

    selected: list[dict[str, object]] = []
    covered_ukeys: set[str] = set()
    covered_names: set[str] = set()

    for cand in candidates:
        ckeys = _candidate_url_keys(cand)
        ename = str(cand.get("expected_source_name") or "")
        is_saved = bool((ckeys & saved_ukeys) or (ename and ename in saved_names))
        if scope == "saved" and not is_saved:
            continue
        selected.append(cand)
        covered_ukeys |= ckeys
        if ename:
            covered_names.add(ename)

    # candidates.jsonl 外で直接取得・手動取込された検証済み一次資料も取りこぼさない。
    for r in saved_rows:
        uk = str(r.get("url_key") or "")
        nm = str(r.get("name") or "")
        if (uk and uk in covered_ukeys) or (nm and nm in covered_names):
            continue
        raw_url = str(r.get("origin") or r.get("url") or "")
        doi = fetch.extract_doi(raw_url)
        pub = str(r.get("published") or "")
        year = int(pub[:4]) if len(pub) >= 4 and pub[:4].isascii() and pub[:4].isdigit() else None
        selected.append({
            "work_key": uk or f"saved:{nm}",
            "doi": doi,
            "title": title_by_ukey.get(uk) or nm,
            "authors": [],
            "year": year,
            "published": pub if pub and pub != _core.UNKNOWN_ORIGIN else None,
            "venue": None,
            "primary_url": safe_canonical_url(doi, raw_url) or "",
            "expected_source_name": nm,
        })
        if uk:
            covered_ukeys.add(uk)
        if nm:
            covered_names.add(nm)

    return selected


def export_bibliography(
    topic: Path,
    *,
    fmt: str = "both",
    scope: str = "candidates",
    out_dir: Path | None = None,
) -> dict[str, object]:
    """BibTeX（.bib）および RIS（.ris）を原子的に書き出す。"""
    if fmt not in ("bib", "ris", "both"):
        raise ValueError(f"未対応の --format: {fmt}")
    if scope not in ("saved", "candidates"):
        raise ValueError(f"未対応の --scope: {scope}")
    real_topic = _require_topic_dir(topic)
    target_dir = real_topic if out_dir is None else _require_topic_dir(out_dir)

    records = _collect_export_records(real_topic, scope)
    used_keys: set[str] = set()
    bib_entries: list[str] = []
    ris_entries: list[str] = []

    for rec in records:
        ckey = build_citation_key(rec, used_keys)
        if fmt in ("bib", "both"):
            bib_entries.append(format_bibtex_entry(rec, ckey))
        if fmt in ("ris", "both"):
            ris_entries.append(format_ris_entry(rec))

    written_files: dict[str, str] = {}
    if fmt in ("bib", "both"):
        bib_path = target_dir / BIB_FILE
        bib_body = ("\n\n".join(bib_entries) + "\n") if bib_entries else ""
        _core.atomic_write_text(bib_path, bib_body)
        written_files["bib"] = str(bib_path)
    if fmt in ("ris", "both"):
        ris_path = target_dir / RIS_FILE
        ris_body = ("\n\n".join(ris_entries) + "\n") if ris_entries else ""
        _core.atomic_write_text(ris_path, ris_body)
        written_files["ris"] = str(ris_path)

    return {
        "schema_version": SCHEMA_VERSION,
        "scope": scope,
        "format": fmt,
        "count": len(records),
        "files": written_files,
    }


# ---------------------------------------------------------------------------
# 2. PRISMA-S（16項目）探索記録
# ---------------------------------------------------------------------------

def _format_limits_description(limits: object) -> str:
    if not isinstance(limits, dict):
        return NO_LIMITS_TEXT
    parts: list[str] = []
    yf = limits.get("year_from")
    yt = limits.get("year_to")
    if yf is not None or yt is not None:
        parts.append(f"発行年: {yf or '下限なし'}〜{yt or '上限なし'}")
    if limits.get("oa_only") is True:
        parts.append("OA限定（--oa-only）")
    lang = limits.get("language")
    if isinstance(lang, str) and lang.strip():
        parts.append(f"言語: {sanitize_biblio_text(lang)}")
    return " / ".join(parts) if parts else NO_LIMITS_TEXT


def _classify_failure_bucket(entry: dict[str, object]) -> str:
    fail_kind = str(entry.get("fail_kind") or "").lower()
    reason = str(entry.get("reason") or "")
    reason_low = reason.lower()
    if fail_kind == "image_locked" or "画像ロック" in reason:
        return "image_locked"
    if fail_kind == "garbled" or any(w in reason for w in ("文字化け", "短すぎる", "空の応答", "字幕が無いか")):
        return "short_or_garbled"
    if any(code in reason_low for code in ("404", "410")) and "壁に当たった" not in reason:
        return "not_found_404"
    return "paywall_or_wall"


def _verify_prisma_counts(counts: dict[str, object]) -> None:
    """PRISMA 2020 フロー図へ転記する全整数の恒等式を正直に自己検査し、食い違いがあれば詳細付きで例外を投げる。"""
    db_raw = int(counts["database_raw_total"])  # type: ignore[arg-type]
    db_dedup = int(counts["duplicates_removed"])  # type: ignore[arg-type]
    unique_total = int(counts["unique_candidates"])  # type: ignore[arg-type]
    other_unique = int(counts["non_database_unique_added"])  # type: ignore[arg-type]
    fetch_attempted = int(counts["fetch_attempted"])  # type: ignore[arg-type]
    saved_verified = int(counts["saved_verified"])  # type: ignore[arg-type]
    via_breakdown = counts["via_breakdown"]
    unretrieved = counts["unretrieved_breakdown"]
    assert isinstance(via_breakdown, dict) and isinstance(unretrieved, dict)

    if "database_raw_by_db" in counts:
        raw_by_db = counts["database_raw_by_db"]
        if not isinstance(raw_by_db, dict):
            raise ValueError("PRISMA-S 件数不整合: database_raw_by_db が辞書でない")
        raw_by_db_sum = sum(int(v) for v in raw_by_db.values())
        if raw_by_db_sum != db_raw:
            raise ValueError(
                f"PRISMA-S 件数不整合: DB別生ヒット合計({raw_by_db_sum}) != database_raw_total({db_raw})"
            )

    db_unique = unique_total - other_unique
    if db_raw < 0 or db_dedup < 0 or unique_total < 0 or other_unique < 0 or db_unique < 0:
        raise ValueError(
            f"PRISMA-S 件数不整合: 負の件数は許容されない "
            f"(database_raw_total={db_raw}, duplicates_removed={db_dedup}, "
            f"database_unique_candidates={db_unique}, unique_candidates={unique_total})"
        )
    if db_raw - db_dedup != db_unique:
        raise ValueError(
            f"PRISMA-S 件数不整合: DB生ヒット合計({db_raw}) - 重複除去数({db_dedup}) != DBユニーク候補数({db_unique})"
        )
    if sum(int(v) for v in via_breakdown.values()) != saved_verified:
        raise ValueError("PRISMA-S 件数不整合: via 内訳合計と saved_verified が一致しない")
    unretrieved_sum = sum(int(v) for v in unretrieved.values())
    if saved_verified + unretrieved_sum != unique_total:
        raise ValueError(
            f"PRISMA-S 件数不整合: saved_verified({saved_verified}) + 未取得合計({unretrieved_sum}) != ユニーク候補数({unique_total})"
        )
    if fetch_attempted != unique_total - int(unretrieved["not_fetched"]):
        raise ValueError("PRISMA-S 件数不整合: fetch_attempted と (unique_candidates - not_fetched) が一致しない")


def build_prisma_report(topic: Path, *, now: str | None = None) -> dict[str, object]:
    """正本ログ群から PRISMA-S 2021 全16項目を機械集計する。推測や手書き要約は一切混ぜない。"""
    real_topic = _require_topic_dir(topic)
    generated_at = now or datetime.now(timezone.utc).isoformat(timespec="seconds")

    queries = _read_topic_jsonl(real_topic, QUERIES_FILE)
    candidates = _read_topic_jsonl(real_topic, CANDIDATES_FILE)
    corpus_rows = corpus.read_corpus_rows(real_topic)

    db_raw_by_id: dict[str, int] = {}
    searched_dbs: list[str] = []
    skipped_cinii = False
    strategies: list[dict[str, object]] = []
    limits_records: list[dict[str, str]] = []
    filter_records: list[str] = []
    search_dates: list[str] = []

    registry_searches: list[dict[str, object]] = []
    online_browsing: list[dict[str, object]] = []
    citation_searches: list[dict[str, object]] = []

    scholar_rows = [q for q in queries if str(q.get("method") or "").startswith("scholar:")]
    for q in queries:
        method = sanitize_biblio_text(q.get("method") or "WebSearch")
        by = sanitize_biblio_text(q.get("by") or "不明")
        q_text = redact_text_secrets(q.get("query") or "")
        hits = q.get("hits") if isinstance(q.get("hits"), list) else []
        at_val = sanitize_biblio_text(q.get("at"))
        if at_val:
            search_dates.append(at_val)

        if method.startswith("scholar:"):
            db_id = method.split(":", 1)[1].strip().lower()
            p_status = str(q.get("provider_status") or "ok")
            deadends = q.get("deadends") if isinstance(q.get("deadends"), list) else []
            is_skipped = p_status == "skipped_no_appid" or any(
                "skipped_no_appid" in str(d.get("note") or "")
                for d in deadends if isinstance(d, dict)
            )
            if db_id == "cinii" and is_skipped:
                skipped_cinii = True
            else:
                if db_id not in searched_dbs:
                    searched_dbs.append(db_id)
                db_raw_by_id[db_id] = db_raw_by_id.get(db_id, 0) + len(hits)

            req_urls = [
                _core.redact_logged_url(str(u))
                for u in (q.get("request_urls") if isinstance(q.get("request_urls"), list) else [])
                if isinstance(u, str) and not _core.is_proxy_host(u)
            ]
            lim_desc = _format_limits_description(q.get("limits"))
            strategies.append({
                "round": q.get("round"),
                "database": db_id,
                "platform": DATABASE_PLATFORM_LABELS.get(db_id, db_id),
                "query": q_text,
                "request_urls": req_urls,
                "limits": lim_desc,
                "searched_at": at_val or None,
                "raw_hits": len(hits),
                "status": "skipped_no_appid" if (db_id == "cinii" and is_skipped) else p_status,
            })
            limits_records.append({"target": f"{db_id} ({q_text})", "limits": lim_desc})
            if isinstance(q.get("limits"), dict) and q["limits"].get("oa_only") is True:  # type: ignore[union-attr]
                filter_records.append(f"{db_id}: オープンアクセス限定フィルタ適用（--oa-only）")
        elif by == "chain.py" or method in ("refs", "cites", "author", "find"):
            citation_searches.append({
                "round": q.get("round"),
                "mode": method,
                "seed": q_text,
                "hits": len(hits),
            })
        else:
            hit_hosts: set[str] = set()
            for h in hits:
                if isinstance(h, dict) and isinstance(h.get("url"), str):
                    try:
                        host = (urllib.parse.urlsplit(h["url"]).hostname or "").lower().removeprefix("www.")
                    except ValueError:
                        host = ""
                    if host and not _core.is_proxy_host(host):
                        hit_hosts.add(host)
            entry_summary = {
                "round": q.get("round"),
                "method": method,
                "query": q_text,
                "hits": len(hits),
                "hosts": sorted(hit_hosts),
            }
            if hit_hosts & _REGISTRY_HOSTS:
                registry_searches.append(entry_summary)
            else:
                online_browsing.append(entry_summary)

    # queries.jsonl 無しで scholar.py --topic のみ実行された場合も candidates.jsonl から DB 内訳と日時を復元する。
    if not scholar_rows and candidates:
        for cand in candidates:
            seen_at = sanitize_biblio_text(cand.get("first_seen_at"))
            if seen_at:
                search_dates.append(seen_at)
            for db_id in cand.get("found_in_dbs") if isinstance(cand.get("found_in_dbs"), list) else []:
                db_str = str(db_id).lower()
                if db_str not in searched_dbs:
                    searched_dbs.append(db_str)
                db_raw_by_id[db_str] = db_raw_by_id.get(db_str, 0) + 1
        limits_records.append({"target": "candidates.jsonl", "limits": NO_LIMITS_TEXT})

    if not limits_records:
        limits_records.append({"target": "全検索", "limits": NO_LIMITS_TEXT})

    if skipped_cinii:
        print(f"案内: {CINII_PRISMA_SKIP_NOTE}", file=sys.stderr)

    # ユニーク候補集合の構築（学術DB候補 + 引用追跡・Web探索で追加されたユニークURL）
    corpus_by_ukey: dict[str, dict[str, object]] = {}
    corpus_by_name: dict[str, dict[str, object]] = {}
    for row in corpus_rows:
        uk = str(row.get("url_key") or "")
        nm = str(row.get("name") or "")
        if uk:
            prev = corpus_by_ukey.get(uk)
            if prev is None or row.get("url_state") == "saved_verified":
                corpus_by_ukey[uk] = row
        if nm:
            prev_n = corpus_by_name.get(nm)
            if prev_n is None or row.get("url_state") == "saved_verified":
                corpus_by_name[nm] = row

    unique_units: list[dict[str, object]] = []
    covered_ukeys: set[str] = set()

    for cand in candidates:
        ckeys = _candidate_url_keys(cand)
        covered_ukeys |= ckeys
        unique_units.append({
            "source_kind": "database",
            "keys": ckeys,
            "name": str(cand.get("expected_source_name") or ""),
        })

    # scholar:* の記録だけがあり candidates.jsonl が未作成のケースにも対応する。
    if not candidates and scholar_rows:
        for q in scholar_rows:
            for h in q.get("hits") if isinstance(q.get("hits"), list) else []:
                if not isinstance(h, dict) or not isinstance(h.get("url"), str):
                    continue
                uk = _core.normalize_url_key(h["url"])
                if uk and uk not in covered_ukeys:
                    alt_keys = {uk}
                    for alt in h.get("also") if isinstance(h.get("also"), list) else []:
                        if isinstance(alt, str):
                            ak = _core.normalize_url_key(alt)
                            if ak:
                                alt_keys.add(ak)
                    covered_ukeys |= alt_keys
                    unique_units.append({"source_kind": "database", "keys": alt_keys, "name": ""})

    db_unique_count = len(unique_units)
    db_raw_total = sum(db_raw_by_id.values())
    duplicates_removed = db_raw_total - db_unique_count

    non_db_added = 0
    for q in queries:
        if str(q.get("method") or "").startswith("scholar:"):
            continue
        for h in q.get("hits") if isinstance(q.get("hits"), list) else []:
            if not isinstance(h, dict) or not isinstance(h.get("url"), str):
                continue
            uk = _core.normalize_url_key(h["url"])
            if uk and uk not in covered_ukeys:
                covered_ukeys.add(uk)
                unique_units.append({"source_kind": "non_database", "keys": {uk}, "name": ""})
                non_db_added += 1

    saved_verified = 0
    fetch_attempted = 0
    via_breakdown: dict[str, int] = {}
    unretrieved: dict[str, int] = {
        "paywall_or_wall": 0,
        "not_found_404": 0,
        "short_or_garbled": 0,
        "image_locked": 0,
        "not_fetched": 0,
    }

    for unit in unique_units:
        matched_rows: list[dict[str, object]] = []
        uname = str(unit["name"])
        if uname and uname in corpus_by_name:
            matched_rows.append(corpus_by_name[uname])
        for k in unit["keys"]:  # type: ignore[union-attr]
            if k in corpus_by_ukey and corpus_by_ukey[k] not in matched_rows:
                matched_rows.append(corpus_by_ukey[k])

        if not matched_rows:
            unretrieved["not_fetched"] += 1
            continue

        fetch_attempted += 1
        saved_row = next((r for r in matched_rows if r.get("url_state") == "saved_verified"), None)
        if saved_row is not None:
            saved_verified += 1
            via_key = str(saved_row.get("via") or "direct")
            via_breakdown[via_key] = via_breakdown.get(via_key, 0) + 1
        else:
            bucket = _classify_failure_bucket(matched_rows[-1])
            unretrieved[bucket] += 1

    counts: dict[str, object] = {
        "database_raw_by_db": dict(sorted(db_raw_by_id.items())),
        "database_raw_total": db_raw_total,
        "duplicates_removed": duplicates_removed,
        "database_unique_candidates": db_unique_count,
        "non_database_unique_added": non_db_added,
        "unique_candidates": len(unique_units),
        "fetch_attempted": fetch_attempted,
        "saved_verified": saved_verified,
        "via_breakdown": dict(sorted(via_breakdown.items())),
        "unretrieved_breakdown": unretrieved,
    }
    _verify_prisma_counts(counts)

    sorted_dates = sorted(set(search_dates))
    has_watch = (real_topic / "watch.tsv").is_file() or (real_topic / "watch-premises.jsonl").is_file()

    db_entries = [
        {"id": db_id, "label": DATABASE_PLATFORM_LABELS.get(db_id, db_id), "raw_records": db_raw_by_id.get(db_id, 0)}
        for db_id in searched_dbs
    ]
    skipped_entries = (
        [{"id": "cinii", "status": "skipped_no_appid", "note": CINII_PRISMA_SKIP_NOTE}]
        if skipped_cinii else []
    )

    items_16: dict[str, object] = {
        "1_database_name": {
            "searched": db_entries,
            "skipped": skipped_entries,
        },
        "2_multi_database_searching": (
            "統合メタ検索画面ではなく、各学術データベース固有の公式APIエンドポイントを個別に直接検索した。"
            if db_entries else "学術データベースAPI検索は未実施。"
        ),
        "3_study_registries": registry_searches if registry_searches else "該当なし（治験・研究登録簿の専用検索は未実施）",
        "4_online_resources_and_browsing": {
            "search_count": len(online_browsing),
            "records": online_browsing,
        },
        "5_citation_searching": {
            "execution_count": len(citation_searches),
            "records": citation_searches,
        },
        "6_contacts": "not_performed_mechanically",
        "7_other_methods": "not_performed_mechanically",
        "8_full_search_strategies": strategies,
        "9_limits_and_restrictions": limits_records,
        "10_search_filters": filter_records if filter_records else ["方法論フィルタ未適用（制限なし）"],
        "11_prior_work": "not_performed_mechanically",
        "12_updates": {
            "first_search_at": sorted_dates[0] if sorted_dates else None,
            "last_search_at": sorted_dates[-1] if sorted_dates else None,
            "monitoring_configured": has_watch,
        },
        "13_dates_of_searches": sorted_dates,
        "14_peer_review": "not_performed_mechanically",
        "15_total_records": {
            "database_raw_by_db": counts["database_raw_by_db"],
            "database_raw_total": db_raw_total,
            "citation_search_hits": sum(int(c["hits"]) for c in citation_searches),
            "online_browsing_hits": sum(int(o["hits"]) for o in online_browsing),
        },
        "16_deduplication_and_outcomes": {
            "deduplication_algorithm": DEDUP_ALGORITHM_LABEL,
            **counts,
        },
    }

    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": generated_at,
        "counts": counts,
        "skipped_databases": skipped_entries,
        "items": items_16,
    }


def _render_prisma_markdown(report: dict[str, object]) -> str:
    items = report["items"]
    counts = report["counts"]
    assert isinstance(items, dict) and isinstance(counts, dict)

    item1 = items["1_database_name"]
    assert isinstance(item1, dict)
    searched_list = item1["searched"]
    skipped_list = item1["skipped"]
    assert isinstance(searched_list, list) and isinstance(skipped_list, list)

    lines = [
        "# PRISMA-S 探索記録（自動生成）",
        "",
        f"- 生成日時 (UTC): `{report['generated_at']}`",
        "",
        "## I. 情報源と検索手法（Information Sources and Methods）",
        "",
        "### 1. Database name / 2. Multi-database searching",
        f"- 方式: {items['2_multi_database_searching']}",
    ]
    if searched_list:
        for d in searched_list:
            lines.append(f"- `{d['id']}`: {d['label']} — 生ヒット {d['raw_records']} 件")
    else:
        lines.append("- 実行された学術DB検索なし")
    for sk in skipped_list:
        lines.append(f"- `{sk['id']}` (未実行): {sk['note']}")

    lines.extend([
        "",
        "### 3. Study registries",
        f"- {items['3_study_registries']}" if isinstance(items["3_study_registries"], str)
        else f"- 登録簿検索 {len(items['3_study_registries'])} 回",  # type: ignore[arg-type]
        "",
        "### 4. Online resources and browsing",
        f"- ウェブ検索・ブラウジング回数: {items['4_online_resources_and_browsing']['search_count']} 回",  # type: ignore[index]
        "",
        "### 5. Citation searching",
        f"- 引用追跡（chain.py）実行回数: {items['5_citation_searching']['execution_count']} 回",  # type: ignore[index]
        "",
        "### 6. Contacts / 7. Other methods",
        f"- 6. Contacts（著者照会）: `{items['6_contacts']}`（手動実施時は人間が追記）",
        f"- 7. Other methods（その他手法）: `{items['7_other_methods']}`",
        "",
        "## II. 検索戦略（Search Strategies）",
        "",
        "### 8. Full search strategies / 13. Dates of searches",
    ])
    strategies = items["8_full_search_strategies"]
    assert isinstance(strategies, list)
    if strategies:
        for st in strategies:
            urls_str = ", ".join(f"`{u}`" for u in st["request_urls"]) if st["request_urls"] else "（通信なし）"
            lines.append(
                f"- [Round {st['round']}] **{st['platform']}** | 日時: `{st['searched_at'] or '未記録'}` | "
                f"状態: `{st['status']}` | 検索式: `{st['query']}` | 制限: {st['limits']} | "
                f"ヒット: {st['raw_hits']} 件 | URL: {urls_str}"
            )
    else:
        lines.append("- 記録された学術DB検索式なし")

    lines.append("")
    lines.append("### 9. Limits and restrictions / 10. Search filters")
    for lim in items["9_limits_and_restrictions"]:  # type: ignore[union-attr]
        lines.append(f"- {lim['target']}: {lim['limits']}")
    for flt in items["10_search_filters"]:  # type: ignore[union-attr]
        lines.append(f"- フィルタ: {flt}")

    updates = items["12_updates"]
    assert isinstance(updates, dict)
    lines.extend([
        "",
        "### 11. Prior work / 12. Updates / 14. Peer review",
        f"- 11. Prior work（先行戦略の流用）: `{items['11_prior_work']}`",
        f"- 12. Updates（探索期間）: 初回 `{updates['first_search_at'] or '未記録'}` 〜 最終 `{updates['last_search_at'] or '未記録'}` / 見張り設定: `{updates['monitoring_configured']}`",
        f"- 14. Peer review（PRESS査読）: `{items['14_peer_review']}`",
        "",
        "## III. 件数と重複除去・全文取得内訳（Peer Review & Managing Records）",
        "",
        "### 15. Total records / 16. Deduplication & Retrieval outcomes",
        f"- 重複除去アルゴリズム: `{DEDUP_ALGORITHM_LABEL}`",
        f"- ① 学術DB生ヒット合計: **{counts['database_raw_total']}** 件",
        f"- ② 重複除去数: **{counts['duplicates_removed']}** 件",
        f"- ③ 学術DBユニーク候補数: **{counts['database_unique_candidates']}** 件（DB外追加ユニーク候補: {counts['non_database_unique_added']} 件 → 総ユニーク候補数: **{counts['unique_candidates']}** 件）",
        f"- ④ 全文取得試行（fetch_attempted）: **{counts['fetch_attempted']}** 件",
        f"- ⑤ 検証済み保存数（saved_verified）: **{counts['saved_verified']}** 件（経路内訳: `{json.dumps(counts['via_breakdown'], ensure_ascii=False)}`）",
    ])
    unret = counts["unretrieved_breakdown"]
    assert isinstance(unret, dict)
    lines.append(
        f"- ⑥ 未取得・除外内訳: ペイウォール・壁 `{unret['paywall_or_wall']}` 件 / "
        f"404消失 `{unret['not_found_404']}` 件 / 短文・文字化け `{unret['short_or_garbled']}` 件 / "
        f"画像ロック `{unret['image_locked']}` 件 / 未試行 `{unret['not_fetched']}` 件"
    )
    return "\n".join(lines) + "\n"


def write_prisma_files(topic: Path, *, now: str | None = None) -> dict[str, object]:
    """prisma-s.json と prisma-s.md を原子的に書き出して集計辞書を返す。"""
    real_topic = _require_topic_dir(topic)
    report = build_prisma_report(real_topic, now=now)
    json_path = real_topic / PRISMA_JSON_FILE
    md_path = real_topic / PRISMA_MD_FILE
    _core.atomic_write_json(json_path, report)
    _core.atomic_write_text(md_path, _render_prisma_markdown(report))
    return {
        **report,
        "files": {"json": str(json_path), "markdown": str(md_path)},
    }


# ---------------------------------------------------------------------------
# 3. ペイウォールキューと inbox/<stem>.meta.json 雛形生成
# ---------------------------------------------------------------------------

def validate_proxy_template(template: str) -> str:
    """機関プロキシ URL テンプレートが https:// かつ公開ホストでプレースホルダを持つことを検証する。"""
    if not isinstance(template, str):
        raise ValueError("プロキシテンプレートは文字列で指定する")
    if "\x00" in template or any(ord(c) < 0x20 or ord(c) == 0x7F or ord(c) in _BIDI_CODEPOINTS for c in template):
        raise ValueError("プロキシテンプレートに制御文字・双方向制御文字は使えない")
    cleaned = template.strip()
    if "{url_encoded}" not in cleaned and "{url}" not in cleaned:
        raise ValueError("プロキシテンプレートには {url_encoded} または {url} を含める")

    probe = cleaned.replace("{url_encoded}", "https%3A%2F%2Fdoi.org%2F10.1000%2Ftest").replace(
        "{url}", "https://doi.org/10.1000/test"
    )
    parts = urllib.parse.urlsplit(probe)
    if parts.scheme.lower() != "https" or not parts.hostname:
        raise ValueError("プロキシテンプレートは https:// で始まるホスト付き URL にする")
    if parts.username or parts.password or "@" in parts.netloc or "%" in parts.netloc:
        raise ValueError("プロキシテンプレートに資格情報や % ホストは含められない")
    host = _core.ascii_host(parts.hostname).lower()
    if host in ("localhost", "localhost.localdomain") or _core.is_ip_literal(host):
        raise ValueError("プロキシテンプレートに localhost や IP リテラルは指定できない")
    if _core.is_pirate_host(host):
        raise ValueError("海賊版ドメインはプロキシテンプレートに指定できない")
    return cleaned


def _fallback_source_name(seed_title: str, canonical_url: str, used: set[str]) -> str:
    words = [
        "".join(ch for ch in tok if _core._substantive(ch))
        for tok in re.split(r"[\s\-_/:;,.]+", seed_title.lower())
    ]
    words = [w for w in words if w][:4]
    digest6 = hashlib.sha256(canonical_url.encode("utf-8")).hexdigest()[:6]
    base = ("-".join(words)[:40].strip("-") or "paper") + f"-{digest6}"
    if not fetch.valid_source_name(base):
        base = f"paper-{digest6}"
    cand = base
    seq = 2
    while cand in used or not fetch.valid_source_name(cand):
        cand = f"{base[:56]}-{seq}"
        seq += 1
    used.add(cand)
    return cand


def _ensure_safe_inbox(real_topic: Path) -> Path:
    inbox = real_topic / INBOX_DIR_NAME
    if inbox.is_symlink():
        raise ValueError("inbox が symlink のため書き込めない")
    inbox.mkdir(exist_ok=True)
    real_inbox = Path(os.path.realpath(inbox))
    if real_inbox.parent != real_topic:
        raise ValueError("inbox が topic_dir の外を指している")
    return real_inbox


def _write_sidecar_meta(sidecar_path: Path, payload: dict[str, object], *, overwrite: bool) -> None:
    """既存の .meta.json は既定で保持し、--overwrite-meta 明示時のみ上書きする。"""
    if sidecar_path.is_symlink():
        raise ValueError(f"symlink には書き込めない: {sidecar_path.name}")
    if sidecar_path.exists() and not overwrite:
        return
    _core.atomic_write_json(sidecar_path, payload)


def build_paywall_queue(
    topic: Path,
    *,
    proxy_template: str | None = None,
    now: str | None = None,
    overwrite_meta: bool = False,
) -> dict[str, object]:
    """未保存の有料壁・取得失敗文献を抽出し、paywall-queue.json と inbox/<stem>.meta.json を生成する。"""
    real_topic = _require_topic_dir(topic)
    generated_at = now or datetime.now(timezone.utc).isoformat(timespec="seconds")

    raw_tpl = proxy_template if proxy_template is not None else os.environ.get("IMOZURU_PROXY_TEMPLATE", "").strip()
    validated_tpl = validate_proxy_template(raw_tpl) if raw_tpl else None

    candidates = _read_topic_jsonl(real_topic, CANDIDATES_FILE)
    queries = _read_topic_jsonl(real_topic, QUERIES_FILE)
    corpus_rows = corpus.read_corpus_rows(real_topic)
    url_states = corpus.resolve_url_states(real_topic)["states"]

    saved_ukeys = {k for k, info in url_states.items() if info.get("state") == "saved_verified"}
    saved_names = {str(r["name"]) for r in corpus_rows if r.get("url_state") == "saved_verified" and r.get("name")}
    fail_reason_by_ukey: dict[str, str] = {}
    fail_reason_by_name: dict[str, str] = {}
    for row in corpus_rows:
        if row.get("url_state") != "saved_verified" and row.get("reason"):
            reason_clean = redact_text_secrets(row["reason"])
            if row.get("url_key"):
                fail_reason_by_ukey[str(row["url_key"])] = reason_clean
            if row.get("name"):
                fail_reason_by_name[str(row["name"])] = reason_clean

    inbox_dir = _ensure_safe_inbox(real_topic)
    used_names: set[str] = set()
    seen_work_keys: set[str] = set()
    queue_items: list[dict[str, object]] = []

    for cand in candidates:
        ckeys = _candidate_url_keys(cand)
        raw_ename = str(cand.get("expected_source_name") or "").strip()
        if (ckeys & saved_ukeys) or (raw_ename and raw_ename in saved_names):
            continue

        last_fail = fail_reason_by_name.get(raw_ename)
        if not last_fail:
            for k in ckeys:
                if k in fail_reason_by_ukey:
                    last_fail = fail_reason_by_ukey[k]
                    break

        is_oa = cand.get("is_oa") is True
        if is_oa and not last_fail:
            # 無料 OA 候補で未試行のものは先に fetch.py の直接取得対象となるため、失敗後にのみキューへ載せる。
            continue

        doi = fetch.normalize_doi(str(cand.get("doi") or "")) or None
        canonical_url = safe_canonical_url(doi, cand.get("primary_url"))
        if not canonical_url:
            continue
        # ingest.py の check_origin を確実に通る正規 URL のみを採用する。
        canonical_url = fetch.check_origin(canonical_url)

        if raw_ename and fetch.valid_source_name(raw_ename) and raw_ename not in used_names:
            expected_name = raw_ename
            used_names.add(expected_name)
        else:
            expected_name = _fallback_source_name(str(cand.get("title") or ""), canonical_url, used_names)

        work_key = str(cand.get("work_key") or _core.normalize_url_key(canonical_url) or canonical_url)
        if work_key in seen_work_keys:
            continue
        seen_work_keys.add(work_key)

        raw_pub = sanitize_biblio_text(cand.get("published"))
        validated_pub = ""
        if raw_pub:
            try:
                validated_pub = fetch.check_published(raw_pub)
            except ValueError:
                validated_pub = ""
        if not validated_pub and type(cand.get("year")) is int and 1000 <= int(cand["year"]) <= 9999:  # type: ignore[arg-type]
            validated_pub = str(cand["year"])

        proxy_url: str | None = None
        if validated_tpl:
            encoded = urllib.parse.quote(canonical_url, safe="")
            proxy_url = validated_tpl.replace("{url_encoded}", encoded).replace("{url}", canonical_url)

        # .meta.json には正規 DOI URL / 正規公開 URL のみを書き込み、プロキシ URL は一切入れない。
        sidecar_payload = {
            "name": expected_name,
            "url": canonical_url,
            "origin": canonical_url,
            "published": validated_pub,
            "short_ok": False,
        }
        sidecar_path = inbox_dir / f"{expected_name}.meta.json"
        _write_sidecar_meta(sidecar_path, sidecar_payload, overwrite=overwrite_meta)

        pub_hint = cand.get("publisher_hint") or _core.publisher_hint(doi, canonical_url)
        route_plat = _core.find_platform_by_doi(doi) or _core.find_platform_by_host(
            urllib.parse.urlsplit(canonical_url).hostname or "")
        queue_items.append({
            "work_key": work_key,
            "expected_name": expected_name,
            "expected_files": [
                f"inbox/{expected_name}.pdf",
                f"inbox/{expected_name}.html",
            ],
            "sidecar_meta": f"inbox/{expected_name}.meta.json",
            "title": sanitize_biblio_text(cand.get("title")),
            "venue": sanitize_biblio_text(cand.get("venue")) or None,
            "published": validated_pub or None,
            "doi": doi,
            "canonical_url": canonical_url,
            "publisher_hint": pub_hint,
            "route_type": route_plat.primary_route if route_plat else None,
            "platform_id": route_plat.id if route_plat else None,
            "manual_only": bool(route_plat and route_plat.manual_only),
            "proxy_url": None if (route_plat and route_plat.manual_only) else proxy_url,
            "last_fail_reason": last_fail,
            "status": "pending",
        })

    # queries.jsonl に載っていて fetch-log で失敗した DOI 文献（candidates.jsonl 未経由分）も補完する。
    for q in queries:
        for h in q.get("hits") if isinstance(q.get("hits"), list) else []:
            if not isinstance(h, dict) or not isinstance(h.get("url"), str):
                continue
            uk = _core.normalize_url_key(h["url"])
            if not uk or uk in saved_ukeys or uk not in fail_reason_by_ukey:
                continue
            doi = fetch.extract_doi(h["url"])
            canonical_url = safe_canonical_url(doi, h["url"])
            if not canonical_url:
                continue
            wk = _core.doi_key(doi) if doi else uk
            if wk in seen_work_keys:
                continue
            canonical_url = fetch.check_origin(canonical_url)
            seen_work_keys.add(wk)
            title = sanitize_biblio_text(h.get("title"))
            expected_name = _fallback_source_name(title, canonical_url, used_names)

            proxy_url = None
            if validated_tpl:
                encoded = urllib.parse.quote(canonical_url, safe="")
                proxy_url = validated_tpl.replace("{url_encoded}", encoded).replace("{url}", canonical_url)

            sidecar_payload = {
                "name": expected_name,
                "url": canonical_url,
                "origin": canonical_url,
                "published": "",
                "short_ok": False,
            }
            _write_sidecar_meta(inbox_dir / f"{expected_name}.meta.json", sidecar_payload, overwrite=overwrite_meta)
            queue_items.append({
                "work_key": wk,
                "expected_name": expected_name,
                "expected_files": [
                    f"inbox/{expected_name}.pdf",
                    f"inbox/{expected_name}.html",
                ],
                "sidecar_meta": f"inbox/{expected_name}.meta.json",
                "title": title,
                "venue": None,
                "published": None,
                "doi": doi,
                "canonical_url": canonical_url,
                "publisher_hint": _core.publisher_hint(doi, canonical_url),
                "route_type": (_core.find_platform_by_doi(doi).primary_route
                               if _core.find_platform_by_doi(doi) else None),
                "platform_id": (_core.find_platform_by_doi(doi).id
                                if _core.find_platform_by_doi(doi) else None),
                "manual_only": bool(_core.find_platform_by_doi(doi)
                                    and _core.find_platform_by_doi(doi).manual_only),
                "proxy_url": proxy_url,
                "last_fail_reason": fail_reason_by_ukey[uk],
                "status": "pending",
            })

    payload: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": generated_at,
        "inbox_dir": INBOX_DIR_NAME,
        "ingest_command": (
            f"{_core.python_command()} skills/imozuru/scripts/ingest.py {topic}/sources "
            f"--inbox {topic}/inbox --move-processed"
        ),
        "items": queue_items,
    }
    queue_path = real_topic / PAYWALL_QUEUE_FILE
    _core.atomic_write_json(queue_path, payload)
    return payload



def write_route_queue_item(topic_dir: str, plan: dict[str, object],
                           now: str | None = None) -> dict[str, object]:
    """route 計画の queue_item を paywall-queue.json へ冪等に追記し、meta 雛形を作る。"""
    item = plan.get("queue_item")
    if not isinstance(item, dict):
        raise _core.Reject("キューには入れていません。入れる対象がありません（DOI か URL が必要です。manual-only でも DOI/URL があれば手動 inbox 用に入ります）")
    topic = Path(topic_dir)
    if topic.is_symlink() or not topic.is_dir():
        raise _core.Reject("--topic-dir は実在する通常のフォルダを指定してください")
    real_topic = topic.resolve()
    queue_path = real_topic / PAYWALL_QUEUE_FILE
    if queue_path.is_symlink():
        raise _core.Reject("paywall-queue.json がリンクのため書き込みません")
    if queue_path.exists():
        try:
            data = json.loads(queue_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raise _core.Reject("既存の paywall-queue.json が読めません") from None
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise _core.Reject("既存の paywall-queue.json の構造が不正です")
    else:
        data = {
            "schema_version": SCHEMA_VERSION,
            "generated_at": now or datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "inbox_dir": INBOX_DIR_NAME,
            "ingest_command": (
                f"{_core.python_command()} skills/imozuru/scripts/ingest.py {topic_dir}/sources "
                f"--inbox {topic_dir}/inbox --move-processed"
            ),
            "items": [],
        }
    items = [x for x in data["items"] if isinstance(x, dict)]
    already = any(x.get("work_key") == item["work_key"]
                  or x.get("expected_name") == item["expected_name"] for x in items)
    if not already:
        items.append(item)
        data["items"] = items
        _core.atomic_write_json(queue_path, data)
    inbox = real_topic / INBOX_DIR_NAME
    if inbox.is_symlink():
        raise _core.Reject("inbox がリンクのため書き込みません")
    inbox.mkdir(exist_ok=True)
    meta_path = inbox / f"{item['expected_name']}.meta.json"
    meta_created = False
    if not meta_path.exists() and not meta_path.is_symlink():
        _core.atomic_write_json(meta_path, {
            "name": item["expected_name"],
            "url": item["canonical_url"],
            "origin": item["canonical_url"],
            "published": "",
            "short_ok": False,
        })
        meta_created = True
    return {
        "queue_path": str(queue_path),
        "queue_note": ("manual-only のため自動取得はしません。キュー項目は手動 inbox 用です。"
                       if item.get("manual_only") else
                       "キュー項目を追加しました。" if not already else "既にキューにあります。"),
        "added": not already,
        "already_queued": already,
        "meta_path": str(meta_path),
        "meta_created": meta_created,
        "item": item,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _iso_timestamp(raw: str) -> str:
    text = raw.strip()
    if not text or any(ord(c) < 0x20 or ord(c) in _BIDI_CODEPOINTS for c in text):
        raise argparse.ArgumentTypeError("--now の日時形式が不正")
    try:
        datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise argparse.ArgumentTypeError("--now は ISO 8601 日時で指定する") from None
    return text


def _argparse_proxy_template(raw: str) -> str:
    try:
        return validate_proxy_template(raw)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e)) from None


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="BibTeX/RIS エクスポート・PRISMA-S 探索記録・ペイウォールキューを生成する。",
        allow_abbrev=False,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_exp = sub.add_parser("export", help="BibTeX (.bib) / RIS (.ris) を書き出す", allow_abbrev=False)
    p_exp.add_argument("topic", type=Path, help="対象の topic_dir")
    p_exp.add_argument("--format", dest="fmt", choices=("bib", "ris", "both"), default="both",
                       help="出力形式（既定: both）")
    p_exp.add_argument("--scope", choices=("saved", "candidates"), default="candidates",
                       help="出力範囲（saved: 検証済み保存分のみ / candidates: 全候補）")
    p_exp.add_argument("--out-dir", type=Path, default=None, help="書き出し先フォルダ（既定: topic_dir）")
    p_exp.add_argument("--json", action="store_true", help="結果を JSON で標準出力へ出す")

    p_pri = sub.add_parser("prisma", help="PRISMA-S 16項目準拠の探索記録を生成する", allow_abbrev=False)
    p_pri.add_argument("topic", type=Path, help="対象の topic_dir")
    p_pri.add_argument("--now", type=_iso_timestamp, default=None, help="生成時刻の固定（ISO 8601）")
    p_pri.add_argument("--json", action="store_true", help="prisma-s.json の内容を標準出力へ出す")

    p_que = sub.add_parser("queue", help="未保存文献のペイウォールキューと .meta.json 雛形を作る", allow_abbrev=False)
    p_que.add_argument("topic", type=Path, help="対象の topic_dir")
    p_que.add_argument("--proxy-template", type=_argparse_proxy_template, default=None,
                       help="機関プロキシ URL テンプレート（https://...{url_encoded}）")
    p_que.add_argument("--overwrite-meta", action="store_true",
                       help="既存の inbox/<stem>.meta.json を上書きする（既定は保持）")
    p_que.add_argument("--now", type=_iso_timestamp, default=None, help="生成時刻の固定（ISO 8601）")
    p_que.add_argument("--json", action="store_true", help="paywall-queue.json の内容を標準出力へ出す")

    p_route = sub.add_parser("route", help="DOI/URL/題名/DB から取得ルート計画 JSON を作る（通信しない）",
                             allow_abbrev=False)
    p_route.add_argument("--doi")
    p_route.add_argument("--url")
    p_route.add_argument("--title")
    p_route.add_argument("--db", help="DB・プラットフォーム名（例: EBSCOhost）")
    p_route.add_argument("--oa-url", action="append", default=[],
                         help="既知の無料 OA URL（複数指定可）")
    p_route.add_argument("--topic-dir")
    p_route.add_argument("--name", help="保存名（英小文字・数字・ハイフン）")
    p_route.add_argument("--write-queue", action="store_true",
                         help="計画のキュー項目を --topic-dir の paywall-queue.json へ冪等追記する")
    p_route.add_argument("--institution-profile", help="機関プロファイル JSON（未指定時は環境変数 IMOZURU_INSTITUTION_PROFILE_FILE）")
    p_route.add_argument("--institution", help="機関プロファイル id（複数ある場合の選択）")
    p_route.add_argument("--now", type=_iso_timestamp, default=None, help="生成時刻の固定（ISO 8601）")

    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    if args.command == "route":
        try:
            plan = _core.build_route_plan(
                doi=args.doi, url=args.url, title=args.title, db=args.db,
                oa_urls=args.oa_url, topic_dir=args.topic_dir, name=args.name,
                now=args.now,
                institution_profile=_core.load_institution_profile(
                    args.institution_profile, args.institution))
            if args.write_queue:
                if not args.topic_dir:
                    raise _core.Reject("--write-queue には --topic-dir が必要です")
                result = write_route_queue_item(args.topic_dir, plan, now=args.now)
                print(json.dumps({"schema_version": SCHEMA_VERSION, "tool": "biblio.py route",
                                  "route_type": plan["route_type"], **result},
                                 ensure_ascii=False, indent=2))
            else:
                print(json.dumps(plan, ensure_ascii=False, indent=2))
            return 0
        except _core.Reject as exc:
            print(json.dumps(_core.unsupported_plan(str(exc), now=args.now),
                             ensure_ascii=False, indent=2))
            return _core.ROUTE_EXIT_UNSUPPORTED
    try:
        if args.command == "export":
            out_dir = args.out_dir.expanduser() if args.out_dir is not None else None
            res = export_bibliography(args.topic.expanduser(), fmt=args.fmt, scope=args.scope, out_dir=out_dir)
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                paths = " ".join(str(v) for v in res["files"].values())  # type: ignore[union-attr]
                print(f"OK\texport\t{res['count']}件\t{paths}")
            return 0

        if args.command == "prisma":
            res = write_prisma_files(args.topic.expanduser(), now=args.now)
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                counts = res["counts"]
                print(
                    f"OK\tprisma\traw={counts['database_raw_total']}\t"  # type: ignore[index]
                    f"dedup={counts['duplicates_removed']}\tunique={counts['unique_candidates']}\t"  # type: ignore[index]
                    f"saved={counts['saved_verified']}"  # type: ignore[index]
                )
            return 0

        res = build_paywall_queue(
            args.topic.expanduser(),
            proxy_template=args.proxy_template,
            now=args.now,
            overwrite_meta=args.overwrite_meta,
        )
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            items = res["items"]
            print(f"OK\tqueue\tpending={len(items)}")  # type: ignore[arg-type]
        return 0
    except (OSError, ValueError) as e:
        print(f"失敗: {type(e).__name__}: {redact_text_secrets(e)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
