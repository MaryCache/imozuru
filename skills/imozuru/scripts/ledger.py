#!/usr/bin/env python3
"""構造台帳 ledger/ を作り、事実・派生式・予測・前提・対立説明を不変の ID で持つ（v4 の層2）。

単一の synthesis.json に17のキーを押し込む代わりに、台帳を種類ごとの JSONL に分ける。
本文（article.md）は標準の Markdown で別に書き、台帳の ID（[^F12] など）で引く（article.py が検査する）。

    <topic>/ledger/meta.json         … 問い・ギア・許可語・ID の高水位・墓標の一覧
    <topic>/ledger/facts.jsonl       … 事実 F<n>。原文の行から抜き書きを Core が照合し、出典は fetch-log から機械継承
    <topic>/ledger/derived.jsonl     … 派生式 D<n>。単位換算・比率を Decimal／有理数で再計算して照合
    <topic>/ledger/predictions.jsonl … 予測 P<n>。封印時の sources のハッシュと本数を刻む
    <topic>/ledger/assumptions.jsonl … 前提 A<n>
    <topic>/ledger/rivals.jsonl      … 対立説明 R<n>。反対の事実 ID を必ず持つ

ID は一度使ったら二度と使い回さない。削除は墓標（status: tombstone）にして記録を残し、
meta.json の高水位が下がることも、墓標が活きた記録へ戻ることも verify が止める。

使い方（標準ライブラリと、同じフォルダの _core.py・corpus.py だけを使う）:
    ledger.py init <topic> --question 問い [--gear 1|2|3] [--allowed-term 語 ...]
    ledger.py add-fact <topic> --file 原文 --line N [--end N] --text 抜き書き [--claim 主張] [--origin URL]
    ledger.py tombstone-fact <topic> --id F1 --reason 理由   （派生式は tombstone-derived --id D1）
    ledger.py add-derived <topic> --expr 式 --inputs J [--unit 単位] [--round-digits N] [--expected 値]
    ledger.py add-prediction <topic> --claim 主張 [--resolved-fid F1 ...] [--post-hoc]
    ledger.py resolve-prediction <topic> <予測ID> --resolved-fid F1|X1 ...   （封印後に裏づけを紐付ける。post_hoc は変えない）
    ledger.py add-assumption <topic> --statement 前提 [--dependent-claim 主張 ...]
    ledger.py add-rival <topic> --title 題 --target-claim 主張 --opposing-fid F1 ...
    ledger.py verify <topic>
終了コードは 0=成功、1=決まりにより断った・検査に失敗（理由を出力する）、2=引数の使い方（argparse）。
J は JSON の文字列。出力は JSON。
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import functools
import hashlib
import json
import operator
import os
import re
import sys
import unicodedata
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, localcontext
from fractions import Fraction
from pathlib import Path
from typing import Iterator

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _core  # noqa: E402
import corpus  # noqa: E402

SCHEMA_VERSION = 1
LEDGER_DIR = "ledger"
META_FILE = "meta.json"
FACTS_FILE = "facts.jsonl"
DERIVED_FILE = "derived.jsonl"
PREDICTIONS_FILE = "predictions.jsonl"
ASSUMPTIONS_FILE = "assumptions.jsonl"
RIVALS_FILE = "rivals.jsonl"
# 実験の記録（experiment.py が書く）。台帳の束（ledger_hashes）に含め、監査の後の改竄を束のずれで見つけるために名前だけここで持つ
EXPERIMENTS_FILE = "experiments.jsonl"
EXPERIMENTS_META_FILE = "experiments-meta.json"
# 台帳の読み書きの排他に使うロックファイル。内容は無く、記録とは別のファイルに掛ける（置き換えで inode が変わるため）
LOCK_FILE = ".ledger.lock"

# ID の頭文字と、それを持つファイル。F=事実・D=派生式・P=予測・A=前提・R=対立説明
KIND_FILES = {"F": FACTS_FILE, "D": DERIVED_FILE, "P": PREDICTIONS_FILE, "A": ASSUMPTIONS_FILE, "R": RIVALS_FILE}
LEDGER_FILES = (META_FILE, *KIND_FILES.values())
# 監査の束に含めるファイル。LEDGER_FILES に実験の記録を追加したもの
BUNDLED_FILES = (*LEDGER_FILES, EXPERIMENTS_FILE, EXPERIMENTS_META_FILE)
# 台帳 1 ファイルの読む上限。これを超える台帳は人が読める量ではなく、壊れているか悪意がある
MAX_LEDGER_BYTES = 32 * 1024 * 1024
STATUS_ACTIVE = "active"
STATUS_TOMBSTONE = "tombstone"
# 出典の来歴は、台帳が自分で記入せず corpus.py（fetch-log.jsonl の正本）から継ぐ
PROVENANCE_FIELDS = ("url", "url_key", "origin", "origin_key", "published", "provenance_tier")
MAX_ALLOWED_TERMS = 200
MAX_TERM_CHARS = 64
MAX_ROUND_DIGITS = 15
ASSUMPTION_STATUSES = (STATUS_ACTIVE, "refuted", "superseded", STATUS_TOMBSTONE)
RIVAL_STATUSES = (STATUS_ACTIVE, "withdrawn", STATUS_TOMBSTONE)
GEARS = (1, 2, 3)


# ---------------------------------------------------------------------------
# 1. 厳密な JSON・時刻・パスの囲い込み
# ---------------------------------------------------------------------------

def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict:
    """同じキーが 2 回ある JSON を断る。後勝ちで先の値が消えると、検査を通した値と使う値が食い違う。"""
    out: dict = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"JSON のキーが重複している: {key}")
        out[key] = value
    return out


def _reject_constant(name: str) -> object:
    raise ValueError(f"JSON に NaN・Infinity は書けない: {name}")


def strict_json_loads(text: str, *, decimals: bool = False):
    """キー重複と NaN・Infinity を断る JSON 読み。decimals が真なら小数を Decimal で受ける（丸めの誤差を避ける）。"""
    try:
        return json.loads(text, object_pairs_hook=_reject_duplicate_keys, parse_constant=_reject_constant,
                          parse_float=Decimal if decimals else float)
    except (RecursionError, json.JSONDecodeError) as exc:
        raise ValueError(f"JSON として読めない: {exc}") from exc


def now_text(now: datetime | str | None = None) -> str:
    """時刻の文字列。now を渡せば固定でき（試験用）、渡さなければ UTC の現在時刻。"""
    if isinstance(now, str):
        return now
    stamp = now if now is not None else datetime.now(timezone.utc)
    return stamp.isoformat(timespec="seconds")


def ledger_dir(topic: Path, *, create: bool = False) -> Path:
    """<topic>/ledger の実体。symlink・topic の外へ出る道は断る。create なら無ければ作る。"""
    topic_real = Path(os.path.realpath(topic))
    if not topic_real.is_dir():
        raise ValueError(f"調べもののフォルダが無い: {topic}")
    directory = topic_real / LEDGER_DIR
    if directory.is_symlink():
        raise ValueError("ledger/ が symlink（台帳は topic の内側の実フォルダだけ）")
    if create:
        directory.mkdir(exist_ok=True)
    if directory.exists() and (not directory.is_dir() or Path(os.path.realpath(directory)).parent != topic_real):
        raise ValueError("ledger/ が topic の内側の実フォルダでない")
    return directory


def _ledger_file(topic: Path, name: str, *, create_dir: bool = False) -> Path:
    path = ledger_dir(topic, create=create_dir) / name
    if path.is_symlink():
        raise ValueError(f"{name} が symlink")
    if path.exists() and not path.is_file():
        raise ValueError(f"{name} が通常のファイルでない")
    return path


@contextlib.contextmanager
def ledger_lock(topic: Path, *, create: bool = False) -> Iterator[None]:
    """台帳の「読む→確認→書く」を 1 つの塊にする排他ロック（<topic>/ledger/.ledger.lock）。

    並列の書き込みが同じ記録を読んで追記し合うと、ID の重複や片方の更新の消失（Lost Update）が起きる。
    ロックは入れ子にできない（同じプロセスでも 2 つ目は待つ）ため、ロックを持つ関数から別のロック付きの関数を呼ばない。
    台帳のフォルダがまだ無い間（init の前）は守る記録が無いため、ロックなしで通す（各操作が load_meta で断る）。
    """
    directory = ledger_dir(topic, create=create)
    if not directory.is_dir():
        yield
        return
    with _core.topic_lock(directory / LOCK_FILE):
        yield


def _locked(func):
    """台帳へ書く関数を ledger_lock の下で動かす。引数の最初（topic）で台帳を特定する。"""
    @functools.wraps(func)
    def wrapper(topic, *args, **kwargs):
        with ledger_lock(topic):
            return func(topic, *args, **kwargs)
    return wrapper


def read_ledger_bytes(topic: Path, name: str) -> bytes | None:
    """台帳ファイルの中身。無ければ None。symlink・巨大ファイルは断る。"""
    path = _ledger_file(topic, name)
    if not path.exists():
        return None
    if path.stat().st_size > MAX_LEDGER_BYTES:
        raise ValueError(f"{name} が大きすぎる（{MAX_LEDGER_BYTES} バイトまで）")
    return path.read_bytes()


def _decode(data: bytes, name: str) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{name} が UTF-8 でない: {exc}") from exc


# ---------------------------------------------------------------------------
# 2. meta.json と記録の読み書き
# ---------------------------------------------------------------------------

def load_meta(topic: Path) -> dict:
    """meta.json を読む。無いときは init を促す。schema_version が新しすぎるものは断る。"""
    data = read_ledger_bytes(topic, META_FILE)
    if data is None:
        raise ValueError("台帳が未初期化（先に ledger.py init を実行する）")
    meta = strict_json_loads(_decode(data, META_FILE))
    _check_schema_version(meta, META_FILE)
    _check_meta_shape(meta)
    return meta


def _check_meta_shape(meta: dict) -> None:
    """高水位と墓標の一覧の形。ここが壊れていると ID の使い回しを止められないため、読む時点で断る。"""
    marks = meta.get("high_water")
    if not isinstance(marks, dict) or any(type(marks.get(kind)) is not int or marks[kind] < 0 for kind in KIND_FILES):
        raise ValueError("meta.json の high_water が壊れている")
    for key, default in (("tombstoned", None), ("allowed_terms", [])):
        value = meta.get(key, default)
        if not isinstance(value, list) or not all(isinstance(i, str) for i in value):
            raise ValueError(f"meta.json の {key} が壊れている")


def _check_schema_version(record: object, label: str) -> None:
    if not isinstance(record, dict):
        raise ValueError(f"{label} の中身がオブジェクトでない")
    version = record.get("schema_version")
    if type(version) is not int or version < 1:
        raise ValueError(f"{label} の schema_version が整数でない")
    if version > SCHEMA_VERSION:
        raise ValueError(f"{label} の schema_version={version} はこの版（{SCHEMA_VERSION}）より新しい")


def read_records(topic: Path, kind: str) -> list[dict]:
    """台帳の記録を、ファイルの順で読む。1 行でも壊れていれば、行番号つきで断る（正本の台帳は黙って捨てない）。"""
    name = KIND_FILES[kind]
    data = read_ledger_bytes(topic, name)
    if data is None:
        return []
    records: list[dict] = []
    for number, line in enumerate(_decode(data, name).split("\n"), start=1):
        if not line.strip():
            continue
        try:
            record = strict_json_loads(line)
            _check_schema_version(record, f"{name} {number} 行目")
        except ValueError as exc:
            raise ValueError(f"{name} {number} 行目: {exc}") from exc
        records.append(record)
    return records


def _write_records(topic: Path, kind: str, records: list[dict]) -> None:
    body = "".join(json.dumps(r, ensure_ascii=False, allow_nan=False) + "\n" for r in records)
    _core.atomic_write_text(_ledger_file(topic, KIND_FILES[kind]), body)


def _write_meta(topic: Path, meta: dict, now: datetime | str | None) -> None:
    meta["updated_at"] = now_text(now)
    _core.atomic_write_json(_ledger_file(topic, META_FILE), meta)


def _id_number(identifier: str) -> int:
    return int(identifier[1:])


def _allocate_id(meta: dict, records: list[dict], kind: str, explicit: str | None) -> str:
    """次の ID を決める。自動は「これまで使った最大＋1」、明示は一度も使っていない番号だけ。

    高水位（meta.json）と記録の最大の大きいほうを下限にするため、記録の行を消されても番号は戻らない。
    """
    high = max([meta["high_water"][kind], *(_id_number(r["id"]) for r in records if _is_id(r.get("id"), kind))])
    if explicit is None:
        return f"{kind}{high + 1}"
    if not _is_id(explicit, kind):
        raise ValueError(f"ID は {kind}<1以上の整数>（先頭ゼロなし）: {explicit}")
    if _id_number(explicit) <= high:
        raise ValueError(f"{explicit} は使用済みか欠番の下（使い回さない）。次は {kind}{high + 1} 以降")
    return explicit


def _is_id(value: object, kind: str) -> bool:
    return isinstance(value, str) and re.fullmatch(rf"{kind}[1-9][0-9]*", value) is not None


def _commit_new(topic: Path, meta: dict, kind: str, records: list[dict], record: dict,
                now: datetime | str | None) -> None:
    """新しい記録を追加する。meta の高水位を先に保存するため、途中で落ちても番号は戻らない。"""
    meta["high_water"][kind] = max(meta["high_water"][kind], _id_number(record["id"]))
    _write_meta(topic, meta, now)
    _write_records(topic, kind, [*records, record])


def init_ledger(topic: Path, question: str, *, gear: int = 3, allowed_terms: list[str] | None = None,
                now: datetime | str | None = None) -> dict:
    """台帳を作る。すでに有るときは断る（高水位と墓標を上書きしないため）。作った meta を返す。"""
    if not isinstance(question, str) or not question.strip():
        raise ValueError("question が空")
    if gear not in GEARS or type(gear) is not int:
        raise ValueError("gear は 1・2・3 のどれか")
    terms = _clean_terms(allowed_terms or [])
    with ledger_lock(topic, create=True):
        if _ledger_file(topic, META_FILE).exists():
            raise ValueError("台帳は初期化済み")
        stamp = now_text(now)
        meta = {"schema_version": SCHEMA_VERSION, "question": question.strip(), "gear": gear,
                "allowed_terms": terms, "created_at": stamp, "updated_at": stamp,
                "high_water": {kind: 0 for kind in KIND_FILES}, "tombstoned": []}
        _core.atomic_write_json(_ledger_file(topic, META_FILE), meta)
    return meta


def _clean_terms(terms: list[str]) -> list[str]:
    if len(terms) > MAX_ALLOWED_TERMS:
        raise ValueError(f"allowed_terms は {MAX_ALLOWED_TERMS} 件まで")
    for term in terms:
        if not isinstance(term, str) or not term.strip() or len(term) > MAX_TERM_CHARS:
            raise ValueError(f"allowed_terms は 1〜{MAX_TERM_CHARS} 字の文字列だけ")
    return sorted({t.strip() for t in terms})


# ---------------------------------------------------------------------------
# 3. 事実 F<n>（出典の機械継承・抜き書きの照合・墓標）
# ---------------------------------------------------------------------------

def _saved_row(topic: Path, file: str) -> dict:
    """file を saved_verified で持つ corpus の行。無ければ断る（保存の記録と実ファイルの両方で確認済みのものだけ）。"""
    if not isinstance(file, str) or not file:
        raise ValueError("file は原文のファイル名")
    row = saved_rows_by_file(topic).get(file)
    if row is None:
        raise ValueError(f"原文 {file} は fetch-log.jsonl と sources/ で saved_verified と確認できない")
    return row


def saved_rows_by_file(topic: Path) -> dict[str, dict]:
    """保存済み（saved_verified）の行を、原文のファイル名で引ける形にする。

    同じファイルを指す行が複数あるときは、corpus の並び順（name・url_key の昇順）で先のものを採る。
    add_fact と verify_ledger が同じ選び方を使うため、改竄していない台帳が「正本と食い違う」と落ちない。
    """
    rows: dict[str, dict] = {}
    for row in corpus.read_corpus_rows(topic):
        if row.get("url_state") == "saved_verified" and isinstance(row.get("file"), str):
            rows.setdefault(row["file"], row)
    return rows


def _origin_key_of(origin: object) -> str:
    """origin の自己申告を corpus.py と同じ規則で鍵にする。不明は UNKNOWN_ORIGIN。"""
    if _core.normalize_origin(origin) == _core.UNKNOWN_ORIGIN:
        return _core.UNKNOWN_ORIGIN
    return _core.normalize_url_key(origin)


def _check_origin_claim(row: dict, origin: object) -> None:
    if origin is None:
        return
    try:
        claimed = _origin_key_of(origin)
    except ValueError as exc:
        raise ValueError(f"origin を読めない: {exc}") from exc
    if claimed != row["origin_key"]:
        raise ValueError(f"origin の自己申告が fetch-log の正本（{row['origin_key']}）と食い違う")


def _quote_of(fact: dict) -> dict:
    return {"file": fact["file"], "line": fact["line"], "end": fact.get("end"), "text": fact["text"]}


@_locked
def add_fact(topic: Path, *, file: str, line: int, end: int | None = None, text: str, claim: str = "",
             fact_id: str | None = None, origin: str | None = None, now: datetime | str | None = None) -> dict:
    """事実を台帳へ追加する。出典は corpus.py から機械継承し、抜き書きは原文と厳密に突き合わせる。

    origin は、書き手の自己申告と正本の食い違いを検出するためだけに受け取る（値は正本のものを使う）。
    strict_omission で「…」の範囲・断片の長さ・行の範囲を縛り、省略部の否定語は警告として残す。
    """
    if not isinstance(claim, str) or not isinstance(text, str):
        raise ValueError("claim と text は文字列")
    meta = load_meta(topic)
    row = _saved_row(topic, file)
    _check_origin_claim(row, origin)
    quote = {"file": file, "line": line, "end": end, "text": text}
    check = _core.verify_quote_file(Path(os.path.realpath(topic)) / corpus.SOURCES_DIR, quote, strict_omission=True)
    if not check.ok:
        raise ValueError(f"抜き書きを原文と照合できない: {check.reason}")
    records = read_records(topic, "F")
    record = {"schema_version": SCHEMA_VERSION, "id": _allocate_id(meta, records, "F", fact_id),
              "status": STATUS_ACTIVE, "created_at": now_text(now), **quote, "claim": claim,
              **{key: row[key] for key in PROVENANCE_FIELDS}, "omission_warnings": list(check.warnings)}
    _commit_new(topic, meta, "F", records, record, now)
    return record


@_locked
def tombstone_entry(topic: Path, kind: str, entry_id: str, *, reason: str,
                    now: datetime | str | None = None) -> dict:
    """記録を墓標にする。行は消さず status と理由を書き、ID は二度と使えない。依存する活きた記録の ID も返す。"""
    if kind not in KIND_FILES or not _is_id(entry_id, kind):
        raise ValueError(f"{kind} の ID として読めない: {entry_id}")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("墓標には理由が要る")
    meta = load_meta(topic)
    records = read_records(topic, kind)
    target = next((r for r in records if r.get("id") == entry_id), None)
    if target is None:
        raise ValueError(f"{entry_id} は台帳に無い")
    if target.get("status") == STATUS_TOMBSTONE:
        raise ValueError(f"{entry_id} はすでに墓標")
    target.update({"status": STATUS_TOMBSTONE, "deleted_at": now_text(now), "reason": reason.strip()})
    meta["tombstoned"] = sorted({*meta["tombstoned"], entry_id}, key=lambda i: (i[0], _id_number(i)))
    _write_meta(topic, meta, now)
    _write_records(topic, kind, records)
    return {"id": entry_id, "status": STATUS_TOMBSTONE, "dependents": _dependents(topic, entry_id)}


def tombstone_fact(topic: Path, fact_id: str, *, reason: str, now: datetime | str | None = None) -> dict:
    """事実を墓標にする（tombstone_entry を事実に使う形）。"""
    return tombstone_entry(topic, "F", fact_id, reason=reason, now=now)


def tombstone_derived(topic: Path, derived_id: str, *, reason: str, now: datetime | str | None = None) -> dict:
    """派生式を墓標にする（tombstone_entry を派生式に使う形）。"""
    return tombstone_entry(topic, "D", derived_id, reason=reason, now=now)


def _references_of(record: dict) -> set[str]:
    """記録が指す事実 ID。"""
    refs: set[str] = set()
    for item in (record.get("inputs") or {}).values():
        if isinstance(item, dict):
            refs.add(str(item.get("fid")))
    for key in ("evidence_fids", "refuting_fids", "opposing_fids", "resolved_fids"):
        value = record.get(key)
        if isinstance(value, list):
            refs.update(str(v) for v in value)
    by = record.get("resolved_by")  # 実験 X<n> は事実の台帳の外にあるため、事実 ID だけを依存として数える
    if isinstance(by, list):
        refs.update(v for v in by if isinstance(v, str) and v.startswith("F"))
    return refs


def _dependents(topic: Path, entry_id: str) -> list[str]:
    out: list[str] = []
    for kind in ("D", "P", "A", "R"):
        for record in read_records(topic, kind):
            if record.get("status") != STATUS_TOMBSTONE and entry_id in _references_of(record):
                out.append(str(record.get("id")))
    return out


def active_facts(topic: Path) -> dict[str, dict]:
    """活きている事実を ID で引ける形で返す。"""
    return {r["id"]: r for r in read_records(topic, "F")
            if r.get("status") == STATUS_ACTIVE and isinstance(r.get("id"), str) and isinstance(r.get("text"), str)}


# ---------------------------------------------------------------------------
# 4. 数値の抽出と、数字が抜き書きにあるかの照合
# ---------------------------------------------------------------------------

# 区切りの無い数・3桁区切りの数・小数。直前が数字・「.」「,」なら別の数の途中として取らない
# 符号は、英数字の直後でないときだけ負号とする（「GPT-5」の「-」は語の中のハイフン）
_NUMBER_ANY = re.compile(r"(?<![\d.])(?:(?<![A-Za-z0-9_])([-−]))?((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)")
_NUMBER_LITERAL = re.compile(r"[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?")
SI_BYTE_UNITS = ("kB", "KB", "MB", "GB", "TB")
IEC_BYTE_UNITS = ("KiB", "MiB", "GiB", "TiB")


# 組版で負号に使われる en-dash（U+2013）。直前が英数字でなく、直後に数字（または小数点と数字）が続くときだけ負号とする。
# 直前が数字の「10–20」は範囲の区切りで、負号にしない
_EN_DASH_MINUS = re.compile(r"(?<![A-Za-z0-9_])–(?=[.．]?\d)")


def minus_normalized(text: str) -> str:
    """負号の字（U+2212 と、数の前の en-dash）を半角ハイフンにそろえる。NFKC のあとの文字列に使う。

    en-dash の負号を読み落とすと「–12.5%」（減少）が 12.5（増加）の根拠として通り、符号が反転する。
    """
    return _EN_DASH_MINUS.sub("-", text.replace("−", "-"))


def _nfkc(text: str) -> str:
    """全角の数字・記号を半角にそろえる（NFC でなく NFKC。数の照合だけに使い、保存する文字列には使わない）。"""
    return minus_normalized(unicodedata.normalize("NFKC", text))


def number_spans(text: str) -> tuple[str, list[tuple[Decimal, int, int]]]:
    """NFKC にそろえた文字列と、その中の数の (値, 始まり, 終わり)。numbers_in_text と同じ規則で数える。

    終わりの位置は、数の直後の単位（GB・%・ms）を読むのに使う。始まりは符号（負号）を含む。
    """
    norm = _nfkc(text)
    spans = []
    for m in _NUMBER_ANY.finditer(norm):
        value = Decimal(m.group(2).replace(",", ""))
        spans.append((-value if m.group(1) else value, m.start(), m.end()))
    return norm, spans


def numbers_in_text(text: str) -> set[Decimal]:
    """文中の数の値の集合。「−5」は -5。範囲の「2019-2020」の 2020 は正の数として取る。"""
    return {value for value, _, _ in number_spans(text)[1]}


def parse_number_literal(number: str) -> Fraction:
    """派生式に入れる数の書き方を有理数にする。3桁区切りは許す。読めない書き方は ValueError。"""
    if not isinstance(number, str):
        raise ValueError("number は文字列で書く（小数の誤差を避けるため）")
    literal = _nfkc(number).strip()
    if _NUMBER_LITERAL.fullmatch(literal) is None:
        raise ValueError(f"数として読めない: {number}")
    return Fraction(Decimal(literal.replace(",", "")))


def _number_stands_alone(hay: str, at: int, length: int, signed: bool) -> bool:
    """hay[at:at+length] が、別の数の一部（15 の 5・2.5 の 5・-5 の 5）でないか。"""
    if signed:
        if hay[at - 1:at].isalnum() and at > 0:
            return False
    elif _core.inside_number(hay, at) or _core.after_minus(hay, at):
        return False
    tail = hay[at + length:at + length + 2]
    return not (tail[:1].isdigit() or (tail[:1] in (".", ",") and tail[1:2].isdigit()))


def _standalone_ends(hay: str, needle: str):
    """hay の中で needle が独立した数として現れる所の、終わりの位置を順に返す。"""
    at = hay.find(needle)
    while at >= 0:
        if _number_stands_alone(hay, at, len(needle), needle[:1] in "+-"):
            yield at + len(needle)
        at = hay.find(needle, at + 1)


def number_in_quote(number: str, text: str, unit: str = "") -> bool:
    """number が抜き書き text に、独立した数として記載されているか。unit がバイトの単位なら、直後にその単位がある。"""
    hay, needle = _nfkc(_core.norm_quote(text)), _nfkc(number).strip()
    unit_rx = re.compile(rf"\s?{re.escape(unit)}(?![A-Za-z])") if unit_family(unit) else None
    return any(unit_rx is None or unit_rx.match(hay, end) for end in _standalone_ends(hay, needle))


_BYTE_UNIT_AFTER = re.compile(r"\s?(KiB|MiB|GiB|TiB|kB|KB|MB|GB|TB)(?![A-Za-z])")


def quote_byte_unit(number: str, text: str) -> str:
    """抜き書きで number の直後にあるバイトの単位。無ければ空文字。unit を省いた入力の単位を、抜き書きから決めるのに使う。"""
    hay, needle = _nfkc(_core.norm_quote(text)), _nfkc(number).strip()
    for end in _standalone_ends(hay, needle):
        found = _BYTE_UNIT_AFTER.match(hay, end)
        if found:
            return found.group(1)
    return ""


def unit_family(unit: str) -> str | None:
    """バイトの単位の系統。SI（1000 進）か IEC（1024 進）。それ以外の単位は None。"""
    if unit in SI_BYTE_UNITS:
        return "SI"
    if unit in IEC_BYTE_UNITS:
        return "IEC"
    return None


# ---------------------------------------------------------------------------
# 5. 派生式 D<n>（コードを実行しない、正確な評価器）
# ---------------------------------------------------------------------------

# 数の書き込みを式の中に許さず、名前つきの定数と検証済みの事実の数だけで式を組ませる。
# SI（KB=1000 の累乗）と IEC（KIB=1024 の累乗）は別の名前にして、GB と GiB の取り違えを式の上で見えるようにする
ALLOWED_CONSTANTS: dict[str, Fraction] = {
    "KB": Fraction(10**3), "MB": Fraction(10**6), "GB": Fraction(10**9), "TB": Fraction(10**12),
    "KIB": Fraction(1024), "MIB": Fraction(1024**2), "GIB": Fraction(1024**3), "TIB": Fraction(1024**4),
    # IEC の正式な綴り（KiB・MiB・GiB・TiB）。全大文字の KIB 系と必ず同じ値にする別名
    "KiB": Fraction(1024), "MiB": Fraction(1024**2), "GiB": Fraction(1024**3), "TiB": Fraction(1024**4),
    "PERCENT": Fraction(100), "BITS_PER_BYTE": Fraction(8), "MS_PER_SECOND": Fraction(1000),
    "SECONDS_PER_MINUTE": Fraction(60), "SECONDS_PER_HOUR": Fraction(3600), "SECONDS_PER_DAY": Fraction(86400),
    "DAYS_PER_YEAR": Fraction(365), "DAYS_PER_LEAP_YEAR": Fraction(366), "MONTHS_PER_YEAR": Fraction(12),
    "MM_PER_M": Fraction(1000), "CM_PER_M": Fraction(100), "M_PER_KM": Fraction(1000),
    "G_PER_KG": Fraction(1000), "KG_PER_TON": Fraction(1000),
}
SI_CONSTANTS = frozenset({"KB", "MB", "GB", "TB"})
IEC_CONSTANTS = frozenset({"KIB", "MIB", "GIB", "TIB"})
# 小文字混じりの別名から、基準の全大文字の名前へ。単位の取り違えの検査は基準の名前にそろえてから見る
CONSTANT_ALIASES = {"KiB": "KIB", "MiB": "MIB", "GiB": "GIB", "TiB": "TIB"}
# 入力のバイトの単位と、その数を換算するのに式へ必要な定数
UNIT_CONSTANT = {"kB": "KB", "KB": "KB", "MB": "MB", "GB": "GB", "TB": "TB",
                 "KiB": "KIB", "MiB": "MIB", "GiB": "GIB", "TiB": "TIB"}
MAX_EXPR_CHARS = 400
MAX_AST_DEPTH = 16
MAX_AST_NODES = 64
_VAR_NAME = re.compile(r"[a-z][a-z0-9_]{0,31}")
_BIN_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}
_UNARY_OPS = {ast.UAdd: operator.pos, ast.USub: operator.neg}


def parse_expression(expr: str) -> ast.Expression:
    """式を構文木にする。eval は使わない。長さ・節の数・深さの上限を超える式は断る。"""
    if not isinstance(expr, str) or not expr.strip():
        raise ValueError("expr が空")
    if len(expr) > MAX_EXPR_CHARS:
        raise ValueError(f"expr は {MAX_EXPR_CHARS} 字まで")
    try:
        tree = ast.parse(expr.strip(), mode="eval")
    except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:
        raise ValueError(f"expr を式として読めない: {exc}") from exc
    # 数えるのは項（名前・演算）だけ。演算子と Load の節は、項の数から決まるため数えない
    terms = sum(1 for n in ast.walk(tree) if not isinstance(n, (ast.operator, ast.unaryop, ast.expr_context)))
    if terms > MAX_AST_NODES:
        raise ValueError(f"expr の節が {MAX_AST_NODES} を超える")
    return tree


def expression_names(expr: str) -> set[str]:
    """式が参照する名前。"""
    return {n.id for n in ast.walk(parse_expression(expr)) if isinstance(n, ast.Name)}


def _eval_binop(node: ast.BinOp, env: dict[str, Fraction], depth: int) -> Fraction:
    left, right = _eval_node(node.left, env, depth + 1), _eval_node(node.right, env, depth + 1)
    if isinstance(node.op, ast.Div) and right == 0:
        raise ValueError("0 で割る式")
    return _BIN_OPS[type(node.op)](left, right)


def _eval_name(node: ast.Name, env: dict[str, Fraction]) -> Fraction:
    if node.id not in env:
        raise ValueError(f"未知の名前: {node.id}（入力か ALLOWED_CONSTANTS だけを使える）")
    return env[node.id]


def _eval_node(node: ast.AST, env: dict[str, Fraction], depth: int) -> Fraction:
    if depth > MAX_AST_DEPTH:
        raise ValueError(f"式の入れ子が {MAX_AST_DEPTH} 段を超える")
    if isinstance(node, ast.BinOp) and type(node.op) in _BIN_OPS:
        return _eval_binop(node, env, depth)
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
        return _UNARY_OPS[type(node.op)](_eval_node(node.operand, env, depth + 1))
    if isinstance(node, ast.Name):
        return _eval_name(node, env)
    if isinstance(node, ast.Constant):
        raise ValueError("式に数を直接書けない（検証済みの事実の数か、名前つきの定数を使う）")
    raise ValueError(f"許可されない式の要素: {type(node).__name__}")


def _to_fraction(value: object) -> Fraction:
    if isinstance(value, bool) or not isinstance(value, (Decimal, Fraction, int)):
        raise ValueError("inputs の値は Decimal・Fraction・整数だけ")
    try:
        return Fraction(value)
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"inputs の値が有限の数でない: {exc}") from exc


def _round_half_away(value: Fraction) -> int:
    """0 から遠いほうへ丸める整数（-2.5 → -3）。浮動小数点を経由しない。"""
    magnitude = int(abs(value) + Fraction(1, 2))
    return -magnitude if value < 0 else magnitude


def fraction_to_decimal(value: Fraction, round_digits: int | None = None) -> Decimal:
    """有理数を Decimal にする。round_digits があれば、その桁へ正確に丸める（末尾の 0 も残す）。

    無いときは有効数字 60 桁で割る（割り切れる値は正確、割り切れない値は 60 桁の近似）。
    """
    if round_digits is not None:
        rounded = _round_half_away(value * Fraction(10) ** round_digits)
        return Decimal(f"{rounded}E{-round_digits}")
    if value.denominator == 1:
        return Decimal(value.numerator)
    with localcontext() as ctx:
        ctx.prec = 60
        return Decimal(value.numerator) / Decimal(value.denominator)


def decimal_text(value: Decimal) -> str:
    """Decimal の決まった文字列（指数表記にしない・負のゼロは 0）。"""
    if value == 0:
        value = abs(value)
    return format(value, "f")


def evaluate_fraction(expr: str, inputs: dict[str, Decimal | Fraction], *,
                      constants: dict[str, Fraction] | None = None) -> Fraction:
    """式を、有理数の正確な計算で評価する（丸めない）。evaluate_derived の本体。"""
    table = ALLOWED_CONSTANTS if constants is None else {k: _to_fraction(v) for k, v in constants.items()}
    env = {name: _to_fraction(value) for name, value in inputs.items()}
    clash = sorted(set(env) & set(table))
    if clash:
        raise ValueError(f"入力の名前が定数と衝突: {', '.join(clash)}")
    return _eval_node(parse_expression(expr).body, {**table, **env}, 1)


def evaluate_derived(expr: str, inputs: dict[str, Decimal | Fraction], *,
                     constants: dict[str, Fraction] | None = None, round_digits: int | None = None) -> Decimal:
    """式を、有理数の正確な計算で評価して Decimal を返す。

    許す節は 四則（+ - * /）・単項の + -・名前（inputs か constants）だけ。数の直書き・呼び出し・属性・
    添字・比較・冪乗はすべて断る。数を直書きできないため、書き手は「検証した事実の数」か「名前つきの定数」
    しか式に入れられず、出典の無い数を計算に混ぜる抜け道が閉じる。
    """
    return fraction_to_decimal(evaluate_fraction(expr, inputs, constants=constants), round_digits)


def _check_round_digits(round_digits: object) -> int | None:
    if round_digits is None:
        return None
    if type(round_digits) is not int or not 0 <= round_digits <= MAX_ROUND_DIGITS:
        raise ValueError(f"round_digits は 0〜{MAX_ROUND_DIGITS} の整数")
    return round_digits


def _expected_text(expected: object) -> str | None:
    if expected is None:
        return None
    if isinstance(expected, bool) or not isinstance(expected, (str, int, Decimal)):
        raise ValueError("expected は文字列・整数・Decimal（float は誤差が入るので断る）")
    return str(expected).strip()


def _input_shape_problems(name: object, item: object) -> list[str]:
    """入力 1 件の形（変数名・{fid, number, unit} の型）の問題。"""
    if not isinstance(name, str) or _VAR_NAME.fullmatch(name) is None:
        return [f"入力名 {name!r} は英小文字で始まる小文字・数字・_ の 32 字まで"]
    if name.upper() in ALLOWED_CONSTANTS:
        return [f"入力名 {name} は定数名と衝突する"]
    if not isinstance(item, dict) or not {"fid", "number"} <= set(item) or not set(item) <= {"fid", "number", "unit"}:
        return [f"入力 {name} は {{fid, number, unit}} の形"]
    if not all(isinstance(item.get(k, ""), str) for k in ("fid", "number", "unit")):
        return [f"入力 {name} の fid・number・unit は文字列"]
    return []


def _check_input(name: str, item: object, facts: dict[str, dict]) -> tuple[Fraction | None, str, list[str]]:
    """入力 1 件（変数名・事実 ID・数・単位）を検査して (値, 実効の単位, 問題) を返す。

    実効の単位は、申告した unit。省いたときは抜き書きで数の直後にあるバイトの単位（申告を省いても GB と GiB を取り違えられない）。
    """
    problems = _input_shape_problems(name, item)
    if problems:
        return None, "", problems
    fact = facts.get(item["fid"])
    if fact is None or not isinstance(fact.get("text"), str):
        return None, "", [f"入力 {name} の {item['fid']} は活きた事実でない（無い・墓標）"]
    unit = item.get("unit", "")
    try:
        value = parse_number_literal(item["number"])
    except ValueError as exc:
        return None, "", [f"入力 {name}: {exc}"]
    if not number_in_quote(item["number"], fact["text"], unit):
        return None, "", [f"入力 {name} の数 {item['number']}{unit} が {item['fid']} の抜き書きに無い"]
    return value, unit or quote_byte_unit(item["number"], fact["text"]), []


def check_unit_hygiene(names: set[str], units: dict[str, str]) -> list[str]:
    """バイトの単位の取り違えを止める。GiB の数に GB の定数（1000 進）を掛ける、のような式を断る。

    式が SI か IEC のバイトの定数を 1 つでも使っているとき、バイトの単位を持つ各入力には、その単位に対応する定数
    （GiB なら GIB、GB なら GB）が式に必要。GiB から GB への換算（x * GIB / GB）は両方を持つため通る。
    """
    names = {CONSTANT_ALIASES.get(name, name) for name in names}
    if not names & (SI_CONSTANTS | IEC_CONSTANTS):
        return []
    return [f"入力 {name} の単位 {unit} に対応する定数 {UNIT_CONSTANT[unit]} が式に無い（GB は 1000 進・GiB は 1024 進）"
            for name, unit in sorted(units.items()) if unit in UNIT_CONSTANT and UNIT_CONSTANT[unit] not in names]


def _check_expected(expected: str | None, exact: Fraction, round_digits: int | None) -> list[str]:
    """expected が再計算値と合うか。丸めがあれば「その桁に丸めて一致する」まで、無ければ厳密に一致。"""
    if expected is None:
        return []
    try:
        claimed = parse_number_literal(expected)
    except ValueError:
        return [f"expected を数として読めない: {expected}"]
    tolerance = Fraction(0) if round_digits is None else Fraction(1, 2) / Fraction(10) ** round_digits
    if abs(claimed - exact) > tolerance:
        return [f"expected={expected} が再計算値と合わない（再計算値は {decimal_text(fraction_to_decimal(exact, round_digits))}）"]
    return []


def evaluate_spec(spec: dict, facts: dict[str, dict]) -> tuple[str | None, str | None, list[str]]:
    """派生式の記録（expr・inputs・round_digits・expected）を最初から検査し直し、(丸めた値, 丸める前の値, 問題) を返す。

    add_derived と verify_ledger が同じ関数を通すため、台帳の computed を手で変更しても verify が落とす。
    """
    problems: list[str] = []
    try:
        round_digits = _check_round_digits(spec.get("round_digits"))
        names = expression_names(spec["expr"])
    except (KeyError, ValueError) as exc:
        return None, None, [str(exc)]
    inputs = spec.get("inputs")
    if not isinstance(inputs, dict) or not inputs:
        return None, None, ["inputs が空（事実を 1 つも使わない式は派生式にしない）"]
    values: dict[str, Fraction] = {}
    units: dict[str, str] = {}
    for name, item in inputs.items():
        value, unit, bad = _check_input(name, item, facts)
        problems += bad
        if value is not None:
            values[name], units[name] = value, unit
    problems += check_unit_hygiene(names, units)
    if problems:
        return None, None, problems
    try:
        exact = evaluate_fraction(spec["expr"], values)
    except ValueError as exc:
        return None, None, [str(exc)]
    return (decimal_text(fraction_to_decimal(exact, round_digits)), decimal_text(fraction_to_decimal(exact)),
            _check_expected(spec.get("expected"), exact, round_digits))


def derived_values(record: dict, facts: dict[str, dict]) -> set[Decimal]:
    """派生式の記録が根拠にできる数（丸めた値と、丸める前の値）。

    記録に保存した computed・exact は読まず、式と入力から評価し直した値だけを返す（手で書き換えた値を根拠にしない）。
    評価に失敗する記録は空の集合を返す。
    """
    spec = {k: record.get(k) for k in ("expr", "inputs", "round_digits", "expected")}
    computed, exact, problems = evaluate_spec(spec, facts)
    if problems or computed is None or exact is None:
        return set()
    try:
        return {Decimal(computed), Decimal(exact)}
    except InvalidOperation:
        return set()


@_locked
def add_derived(topic: Path, *, expr: str, inputs: dict, unit: str = "", round_digits: int | None = None,
                expected: object = None, label: str = "", derived_id: str | None = None,
                now: datetime | str | None = None) -> dict:
    """派生式を台帳へ追加する。入力はすべて活きた事実の抜き書きにある数で、式は数の直書きを持たない。"""
    if not isinstance(unit, str) or not isinstance(label, str):
        raise ValueError("unit と label は文字列")
    meta = load_meta(topic)
    spec = {"expr": expr.strip() if isinstance(expr, str) else expr, "inputs": inputs,
            "round_digits": round_digits, "expected": _expected_text(expected)}
    computed, exact, problems = evaluate_spec(spec, active_facts(topic))
    if problems or computed is None:
        raise ValueError("; ".join(problems))
    records = read_records(topic, "D")
    record = {"schema_version": SCHEMA_VERSION, "id": _allocate_id(meta, records, "D", derived_id),
              "status": STATUS_ACTIVE, "created_at": now_text(now), **spec,
              "inputs": {k: {"fid": v["fid"], "number": v["number"], "unit": v.get("unit", "")}
                         for k, v in sorted(inputs.items())},
              "unit": unit, "label": label, "computed": computed, "exact": exact}
    _commit_new(topic, meta, "D", records, record, now)
    return record


# ---------------------------------------------------------------------------
# 6. 予測 P・前提 A・対立説明 R
# ---------------------------------------------------------------------------

def _require_active_facts(topic: Path, fids: object, label: str, *, non_empty: bool = False) -> list[str]:
    """fids が、活きた事実の ID の一覧か。そうでなければ ValueError。"""
    if fids is None:
        fids = []
    if not isinstance(fids, list) or not all(isinstance(f, str) for f in fids):
        raise ValueError(f"{label} は事実 ID の一覧")
    if non_empty and not fids:
        raise ValueError(f"{label} が空（同じ出典の言い換えで済ませず、反対の事実を 1 件以上持つ）")
    facts = active_facts(topic)
    missing = [f for f in fids if f not in facts]
    if missing:
        raise ValueError(f"{label} に活きた事実でない ID: {', '.join(missing)}")
    return list(dict.fromkeys(fids))


def _non_empty(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} が空")
    return value.strip()


@_locked
def add_prediction(topic: Path, *, claim: str, prediction_id: str | None = None, post_hoc: bool = False,
                   resolved_fids: list[str] | None = None, now: datetime | str | None = None) -> dict:
    """予測を封印する。その時点の sources/ のハッシュ・本数・保存済み URL の鍵を刻み、後から原文が増えても封印時点を判別できる。

    封印の時点で保存済みの原文が 1 本でもあれば、書き手の申告（post_hoc）や裏づけの事実（resolved_fids）が無くても
    post_hoc を真にする。原文を読んだあとの予測は「事後の説明」で、的中数に数えない（W5 が使う）。
    原文が 0 本の事前の封印だけが post_hoc を偽にでき、封印後に見つけた裏づけは resolve_prediction で紐付ける。
    """
    meta = load_meta(topic)
    fids = _require_active_facts(topic, resolved_fids, "resolved_fids")
    sources = Path(os.path.realpath(topic)) / corpus.SOURCES_DIR
    records = read_records(topic, "P")
    count = _core.count_sources(sources)
    record = {"schema_version": SCHEMA_VERSION, "id": _allocate_id(meta, records, "P", prediction_id),
              "status": STATUS_ACTIVE, "created_at": now_text(now), "claim": _non_empty(claim, "claim"),
              "sealed_at": now_text(now), "sources_snapshot": _core.sources_snapshot(sources),
              "sources_count_at_seal": count, "sealed_url_keys": sorted(saved_url_keys(topic)),
              "post_hoc": bool(post_hoc) or bool(fids) or count > 0, "resolved_fids": fids}
    _commit_new(topic, meta, "P", records, record, now)
    return record


def saved_url_keys(topic: Path) -> set[str]:
    """いま保存済み（saved_verified）の出典の URL の鍵。予測の封印時の原文の範囲を記録するのに使う。"""
    return {row["url_key"] for row in corpus.read_corpus_rows(topic)
            if row.get("url_state") == "saved_verified" and isinstance(row.get("url_key"), str)}


_RESOLVE_REF = re.compile(r"[FX][1-9][0-9]*")


@_locked
def resolve_prediction(topic: Path, prediction_id: str, *, resolved_fids: list[str],
                       now: datetime | str | None = None) -> dict:
    """封印した予測へ、あとから裏づけの事実 ID（F<n>）か検証済みの実験 ID（X<n>）を紐付ける。

    封印時の post_hoc・resolved_fids・sealed_url_keys は書き換えない。紐付けは resolved_by（追記だけ・重複なし）と
    resolved_at に残るため、事前の封印だった予測が、その後に見つけた事実で「当たった」と数えられるかを後から判別できる。
    """
    if not _is_id(prediction_id, "P"):
        raise ValueError(f"P の ID として読めない: {prediction_id}")
    if not isinstance(resolved_fids, list) or not resolved_fids or not all(
            isinstance(r, str) and _RESOLVE_REF.fullmatch(r) for r in resolved_fids):
        raise ValueError("resolved_fids は F<n> か X<n> の空でない一覧")
    meta = load_meta(topic)
    records = read_records(topic, "P")
    target = next((r for r in records if r.get("id") == prediction_id), None)
    if target is None:
        raise ValueError(f"{prediction_id} は台帳に無い")
    if target.get("status") != STATUS_ACTIVE:
        raise ValueError(f"{prediction_id} は活きた予測でない（墓標）")
    _require_resolution_refs(topic, resolved_fids)
    already = target.get("resolved_by") if isinstance(target.get("resolved_by"), list) else []
    target["resolved_by"] = list(dict.fromkeys([*already, *resolved_fids]))
    target["resolved_at"] = now_text(now)
    _write_meta(topic, meta, now)
    _write_records(topic, "P", records)
    return target


def _require_resolution_refs(topic: Path, refs: list[str]) -> None:
    """F<n> は活きた事実、X<n> は検査を通る実験でなければ断る。"""
    facts = active_facts(topic)
    experiments: set[str] | None = None
    for ref in refs:
        if ref.startswith("F"):
            if ref not in facts:
                raise ValueError(f"{ref} は活きた事実でない")
            continue
        if experiments is None:
            import experiment  # noqa: PLC0415 - experiment.py が ledger を import するため、循環を避けて使う時に読む
            experiments = experiment.verified_experiment_ids(topic)
        if ref not in experiments:
            raise ValueError(f"{ref} は検査を通る実験でない")


@_locked
def add_assumption(topic: Path, *, statement: str, dependent_claims: list[str] | None = None,
                   status: str = STATUS_ACTIVE, evidence_fids: list[str] | None = None,
                   refuting_fids: list[str] | None = None, assumption_id: str | None = None,
                   now: datetime | str | None = None) -> dict:
    """前提を追加する。依存する主張の一覧と、支える・反する事実を持つ。"""
    if status not in ASSUMPTION_STATUSES[:-1]:
        raise ValueError(f"status は {', '.join(ASSUMPTION_STATUSES[:-1])} のどれか")
    claims = dependent_claims or []
    if not isinstance(claims, list) or not all(isinstance(c, str) and c.strip() for c in claims):
        raise ValueError("dependent_claims は空でない文字列の一覧")
    meta = load_meta(topic)
    records = read_records(topic, "A")
    record = {"schema_version": SCHEMA_VERSION, "id": _allocate_id(meta, records, "A", assumption_id),
              "status": status, "created_at": now_text(now), "statement": _non_empty(statement, "statement"),
              "dependent_claims": claims,
              "evidence_fids": _require_active_facts(topic, evidence_fids, "evidence_fids"),
              "refuting_fids": _require_active_facts(topic, refuting_fids, "refuting_fids")}
    _commit_new(topic, meta, "A", records, record, now)
    return record


@_locked
def add_rival(topic: Path, *, title: str, target_claim: str, opposing_fids: list[str],
              status: str = STATUS_ACTIVE, rival_id: str | None = None, now: datetime | str | None = None) -> dict:
    """対立説明を追加する。反対の事実 ID が 1 件以上要る（同じ出典の言い換えでも免除しない）。"""
    if status not in RIVAL_STATUSES[:-1]:
        raise ValueError(f"status は {', '.join(RIVAL_STATUSES[:-1])} のどれか")
    meta = load_meta(topic)
    records = read_records(topic, "R")
    record = {"schema_version": SCHEMA_VERSION, "id": _allocate_id(meta, records, "R", rival_id),
              "status": status, "created_at": now_text(now), "title": _non_empty(title, "title"),
              "target_claim": _non_empty(target_claim, "target_claim"),
              "opposing_fids": _require_active_facts(topic, opposing_fids, "opposing_fids", non_empty=True)}
    _commit_new(topic, meta, "R", records, record, now)
    return record


# ---------------------------------------------------------------------------
# 7. 台帳の検査
# ---------------------------------------------------------------------------

class _Report:
    """検査の結果の入れ物。errors は Hard Error、warnings は開示するだけの注意。"""

    def __init__(self) -> None:
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self.omission_warnings: list[str] = []


def _load_kind(topic: Path, kind: str, rep: _Report) -> list[dict]:
    try:
        return read_records(topic, kind)
    except (ValueError, OSError) as exc:
        rep.errors.append(str(exc))
        return []


def _verify_meta(topic: Path, rep: _Report) -> dict:
    try:
        return load_meta(topic)
    except (ValueError, OSError) as exc:
        rep.errors.append(str(exc))
        return {"high_water": {kind: 0 for kind in KIND_FILES}, "tombstoned": [], "allowed_terms": []}


def _verify_ids(kind: str, records: list[dict], meta: dict, rep: _Report) -> None:
    """ID の形・重複・墓標の整合・高水位。墓標が活きた記録に戻る・記録の行が消える改竄を止める。"""
    seen: dict[str, str] = {}
    for record in records:
        identifier = record.get("id")
        if not _is_id(identifier, kind):
            rep.errors.append(f"{KIND_FILES[kind]}: ID が {kind}<n> の形でない: {identifier!r}")
            continue
        if identifier in seen:
            rep.errors.append(f"{identifier}: ID が重複している（墓標の復活・二重登録）")
        seen[identifier] = str(record.get("status"))
    tombstoned = {i for i in meta["tombstoned"] if _is_id(i, kind)}
    for identifier in sorted(tombstoned):
        if seen.get(identifier) != STATUS_TOMBSTONE:
            rep.errors.append(f"{identifier}: meta.json は墓標とするが、台帳には墓標として無い（復活か行の削除）")
    top = max((_id_number(i) for i in seen), default=0)
    if top > meta["high_water"][kind]:
        rep.errors.append(f"{kind}: 記録の最大の番号 {top} が meta.json の高水位 {meta['high_water'][kind]} を超える")


def _verify_tombstone_shape(record: dict, rep: _Report) -> bool:
    """墓標の記録に理由と日時があるか。墓標なら True（以降の検査を飛ばす）。"""
    if record.get("status") != STATUS_TOMBSTONE:
        return False
    for key in ("deleted_at", "reason"):
        if not isinstance(record.get(key), str) or not record[key].strip():
            rep.errors.append(f"{record.get('id')}: 墓標に {key} が無い")
    return True


def _fact_shape_problems(fact: dict) -> list[str]:
    problems = []
    if fact.get("status") != STATUS_ACTIVE:
        problems.append(f"status が不正: {fact.get('status')!r}")
    if not isinstance(fact.get("file"), str) or not isinstance(fact.get("text"), str):
        problems.append("file と text が文字列でない")
    if type(fact.get("line")) is not int or fact.get("end") is not None and type(fact["end"]) is not int:
        problems.append("line・end が整数でない")
    missing = [k for k in PROVENANCE_FIELDS if k not in fact]
    if missing:
        problems.append(f"出典の欄が無い: {', '.join(missing)}")
    return problems


def _verify_fact_paper_integrity(topic: Path, fid: object, fact: dict, row: dict | None, rep: _Report) -> None:
    """paper-checks.json が存在するとき、活きた事実が異常判定論文を参照していないか確認する。"""
    checks_path = topic / "paper-checks.json"
    if not checks_path.exists() and not checks_path.is_symlink():
        return
    # 台帳単体試験の静的インポート検査と整合を保ち、検証ファイルがある時だけ読む
    import paper_check  # noqa: PLC0415

    raw_urls = tuple(
        v for v in (
            fact.get("doi"),
            fact.get("origin"),
            fact.get("url"),
            row.get("origin") if row else None,
            row.get("url") if row else None,
        )
        if isinstance(v, str) and v.strip()
    )
    try:
        paper_check.collect_reference_dois(topic, source_file=fact["file"], raw_urls=raw_urls)
        entry = paper_check.lookup_paper_integrity(topic, source_file=fact["file"], urls=raw_urls)
    except (paper_check.CheckUsageError, OSError) as exc:
        rep.errors.append(f"{fid}: {paper_check.CHECKS_FILE} を読めない: {exc}")
        return
    if entry is not None and entry.get("status") == paper_check.STATUS_ANOMALY:
        rep.errors.append(
            f"{fid}: 参照論文 {entry.get('key') or fact['file']} に"
            f"{paper_check.format_integrity_line(entry)}"
        )


def _verify_fact(topic: Path, fact: dict, rows: dict[str, dict], rep: _Report) -> None:
    fid = fact.get("id")
    shape = _fact_shape_problems(fact)
    if shape:
        rep.errors += [f"{fid}: {p}" for p in shape]
        return
    check = _core.verify_quote_file(Path(os.path.realpath(topic)) / corpus.SOURCES_DIR, _quote_of(fact),
                                    strict_omission=True)
    if not check.ok:
        rep.errors.append(f"{fid}: 抜き書きを原文と照合できない: {check.reason}")
    rep.omission_warnings += [f"{fid}: {w}" for w in check.warnings]
    row = rows.get(fact["file"])
    _verify_fact_paper_integrity(topic, fid, fact, row, rep)
    if row is None:
        rep.errors.append(f"{fid}: 原文 {fact['file']} が saved_verified でない（記録か実ファイルが無い）")
        return
    for key in PROVENANCE_FIELDS:
        if fact[key] != row[key]:
            rep.errors.append(f"{fid}: {key} が fetch-log の正本と食い違う（台帳 {fact[key]!r}／正本 {row[key]!r}）")
    if row["provenance_tier"] != "verified_primary":
        rep.warnings.append(f"{fid}: 出典の層は {row['provenance_tier']}（直接保存した一次ではない）")


def _verify_facts(topic: Path, facts: list[dict], rep: _Report) -> None:
    try:
        rows = saved_rows_by_file(topic)
    except (ValueError, OSError) as exc:
        rep.errors.append(f"原文の正本を読めない: {exc}")
        return
    for fact in facts:
        if not _verify_tombstone_shape(fact, rep):
            _verify_fact(topic, fact, rows, rep)


def _verify_derived(derived: list[dict], facts: dict[str, dict], rep: _Report) -> None:
    for record in derived:
        if _verify_tombstone_shape(record, rep):
            continue
        spec = {k: record.get(k) for k in ("expr", "inputs", "round_digits", "expected")}
        computed, exact, problems = evaluate_spec(spec, facts)
        rep.errors += [f"{record.get('id')}: {p}" for p in problems]
        for key, value in (("computed", computed), ("exact", exact)):
            if value is not None and value != record.get(key):
                rep.errors.append(f"{record.get('id')}: {key}={record.get(key)!r} が再計算値 {value} と合わない")


def _verify_references(records: list[dict], facts: dict[str, dict], rep: _Report) -> None:
    """予測・前提・対立説明が指す事実が、活きた事実か。"""
    for record in records:
        if _verify_tombstone_shape(record, rep):
            continue
        for ref in sorted(_references_of(record) - set(facts)):
            rep.errors.append(f"{record.get('id')}: 活きた事実でない {ref} を指している")


def _verify_predictions(predictions: list[dict], rep: _Report) -> None:
    for record in predictions:
        if record.get("status") == STATUS_TOMBSTONE:
            continue
        if (not isinstance(record.get("sources_snapshot"), str) or type(record.get("sources_count_at_seal")) is not int
                or type(record.get("post_hoc")) is not bool):
            rep.errors.append(f"{record.get('id')}: 封印の欄（sources_snapshot・sources_count_at_seal・post_hoc）が壊れている")
        elif record.get("resolved_fids") and not record["post_hoc"]:
            rep.errors.append(f"{record.get('id')}: 封印時に裏づけの事実があるのに post_hoc が偽")
        elif record["sources_count_at_seal"] > 0 and not record["post_hoc"]:
            rep.errors.append(f"{record.get('id')}: 封印時に保存済みの原文が {record['sources_count_at_seal']} 本あるのに post_hoc が偽")
        keys = record.get("sealed_url_keys")
        if keys is not None and not (isinstance(keys, list) and all(isinstance(k, str) for k in keys)):
            rep.errors.append(f"{record.get('id')}: sealed_url_keys が文字列の一覧でない")


def verify_ledger(topic: Path) -> dict:
    """台帳の全記録を、原文と fetch-log の正本から最初から検査し直す。

    事実は抜き書き（strict_omission）と出典の継承、派生式は評価のやり直し、ID は重複・墓標の復活・高水位を調べる。
    omission_warnings（省略部の否定語）は警告として errors と分けて返す。
    """
    rep = _Report()
    meta = _verify_meta(topic, rep)
    loaded = {kind: _load_kind(topic, kind, rep) for kind in KIND_FILES}
    for kind, records in loaded.items():
        _verify_ids(kind, records, meta, rep)
    _verify_facts(topic, loaded["F"], rep)
    facts = {r["id"]: r for r in loaded["F"] if r.get("status") == STATUS_ACTIVE and isinstance(r.get("id"), str)}
    _verify_derived(loaded["D"], facts, rep)
    _verify_predictions(loaded["P"], rep)
    for kind in ("P", "A", "R"):
        _verify_references(loaded[kind], facts, rep)
    counts = {kind: {"active": sum(1 for r in recs if r.get("status") != STATUS_TOMBSTONE),
                     "tombstone": sum(1 for r in recs if r.get("status") == STATUS_TOMBSTONE)}
              for kind, recs in loaded.items()}
    return {"schema_version": SCHEMA_VERSION, "ok": not rep.errors, "errors": rep.errors,
            "warnings": rep.warnings, "omission_warnings": rep.omission_warnings, "counts": counts}


def ledger_hashes(topic: Path) -> dict[str, str]:
    """台帳と実験の記録の各ファイルの SHA-256 と、いまの sources/ のスナップショット。監査の束（W5）に使う。

    実験の記録（experiments.jsonl・experiments-meta.json）も含めるため、監査の受領証を出したあとに実験の結果を
    書き換えると束がずれる。ファイルが無いときは "absent"（空ファイルのハッシュと区別するため）。
    """
    out = {}
    for name in BUNDLED_FILES:
        data = read_ledger_bytes(topic, name)
        out[name] = "absent" if data is None else hashlib.sha256(data).hexdigest()
    out["sources_snapshot"] = _core.sources_snapshot(Path(os.path.realpath(topic)) / corpus.SOURCES_DIR)
    return out


# ---------------------------------------------------------------------------
# 8. コマンドライン
# ---------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="構造台帳 ledger/", allow_abbrev=False)
    sub = parser.add_subparsers(dest="command", required=True)

    def command(name: str, text: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=text, allow_abbrev=False)
        p.add_argument("topic", type=Path)
        return p

    p = command("init", "台帳を作る")
    p.add_argument("--question", required=True)
    p.add_argument("--gear", type=int, default=3)
    p.add_argument("--allowed-term", action="append", default=[])
    p = command("add-fact", "事実を追加する")
    p.add_argument("--file", required=True)
    p.add_argument("--line", type=int, required=True)
    p.add_argument("--end", type=int)
    p.add_argument("--text", required=True)
    p.add_argument("--claim", default="")
    p.add_argument("--origin")
    p.add_argument("--id", dest="fact_id")
    for name in ("tombstone-fact", "tombstone-derived"):
        p = command(name, "墓標にする")
        p.add_argument("--id", required=True)
        p.add_argument("--reason", required=True)
    p = command("add-derived", "派生式を追加する")
    p.add_argument("--expr", required=True)
    p.add_argument("--inputs", required=True, help='JSON: {"x":{"fid":"F1","number":"2.5","unit":"GiB"}}')
    p.add_argument("--unit", default="")
    p.add_argument("--round-digits", type=int)
    p.add_argument("--expected")
    p.add_argument("--label", default="")
    p = command("add-prediction", "予測を封印する")
    p.add_argument("--claim", required=True)
    p.add_argument("--post-hoc", action="store_true")
    p.add_argument("--resolved-fid", action="append", default=[])
    p = command("resolve-prediction", "封印した予測へ裏づけを紐付ける")
    p.add_argument("prediction_id")
    p.add_argument("--resolved-fid", action="append", default=[], required=True)
    p = command("add-assumption", "前提を追加する")
    p.add_argument("--statement", required=True)
    p.add_argument("--dependent-claim", action="append", default=[])
    p.add_argument("--evidence-fid", action="append", default=[])
    p.add_argument("--refuting-fid", action="append", default=[])
    p = command("add-rival", "対立説明を追加する")
    p.add_argument("--title", required=True)
    p.add_argument("--target-claim", required=True)
    p.add_argument("--opposing-fid", action="append", default=[])
    p = command("verify", "台帳を検査する")
    p.add_argument("--json", action="store_true", help="結果を JSON で出す（既定で JSON のため互換用）")
    return parser


def _run(args: argparse.Namespace) -> object:
    topic = args.topic
    cmd = args.command
    if cmd == "init":
        return init_ledger(topic, args.question, gear=args.gear, allowed_terms=args.allowed_term)
    if cmd == "add-fact":
        return add_fact(topic, file=args.file, line=args.line, end=args.end, text=args.text, claim=args.claim,
                        fact_id=args.fact_id, origin=args.origin)
    if cmd in ("tombstone-fact", "tombstone-derived"):
        kind = "F" if cmd == "tombstone-fact" else "D"
        return tombstone_entry(topic, kind, args.id, reason=args.reason)
    if cmd == "add-derived":
        return add_derived(topic, expr=args.expr, inputs=strict_json_loads(args.inputs), unit=args.unit,
                           round_digits=args.round_digits, expected=args.expected, label=args.label)
    if cmd == "add-prediction":
        return add_prediction(topic, claim=args.claim, post_hoc=args.post_hoc, resolved_fids=args.resolved_fid)
    if cmd == "resolve-prediction":
        return resolve_prediction(topic, args.prediction_id, resolved_fids=args.resolved_fid)
    if cmd == "add-assumption":
        return add_assumption(topic, statement=args.statement, dependent_claims=args.dependent_claim,
                              evidence_fids=args.evidence_fid, refuting_fids=args.refuting_fid)
    if cmd == "add-rival":
        return add_rival(topic, title=args.title, target_claim=args.target_claim, opposing_fids=args.opposing_fid)
    return verify_ledger(topic)


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    try:
        result = _run(args)
    except (ValueError, OSError) as exc:
        print(f"失敗: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return 1 if args.command == "verify" and not result["ok"] else 0


if __name__ == "__main__":
    _core.ensure_utf8_stdio()
    sys.exit(main())
