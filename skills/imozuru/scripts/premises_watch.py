#!/usr/bin/env python3
"""前提の監視（承認式の信念維持）。承認した規則に当たる新着だけを、未判定として知らせる（v4 の W7）。

ledger/assumptions.jsonl の前提に、承認ずみのフィード（watch.tsv）の新着が「作用しそうか」を監視する。
新着が前提を崩すかどうかは、この道具では決めない。決められるのは、保存ずみの一次原文の抜き書きを
Core が原文と突き合わせて確認できたときだけ（escalate_event）。

守ること:
- watch.tsv の4列を変えず、書き込みもしない。規則と通知は、別のファイルに置く。
    <topic>/watch-premises.jsonl       … 規則（proposed → approved／rejected／paused）
    <topic>/watch-premise-events.jsonl … 通知（unjudged → reverify_required／dismissed）
- 承認していない規則（proposed・rejected・paused）は、通知を出さない。承認はユーザーの明示でだけ進む。
- 通知の条件は「実体（entities）と指標（metrics）の両方が、題と冒頭に現れる」こと（片方だけでは出さない）。
- 通知は1回の実行で最大 MAX_NOTIFICATIONS_PER_RUN 件。あふれた分は次の実行へ回り、消えない。
- 通知の初期状態は常に「関連新着あり（未判定）」。要再検証へは、保存ずみの原文と抜き書きの確認が通るまで上げない。

使い方（標準ライブラリと、同じフォルダの _core.py・watch.py・corpus.py・ledger.py だけを使う）:
    premises_watch.py propose  <topic> --premise A1 --feed URL --entity 語 ... --metric 語 ... [--note 文]
    premises_watch.py approve  <topic> RULE_ID [--approved-by 名]
    premises_watch.py reject   <topic> RULE_ID [--reason 理由]
    premises_watch.py pause    <topic> RULE_ID
    premises_watch.py list     <topic> [--status 状態] [--events]
    premises_watch.py check    <topic> [--items-json J] [--now 時刻]
    premises_watch.py escalate <topic> EVENT_ID --quote-json J
    premises_watch.py dismiss  <topic> EVENT_ID [--reason 理由]
J は JSON の文字列か、JSON のファイルのパス。--items-json は {フィードの URL: [{title, link, head, date}]} で、
ネットワークに出ずに判定したいとき（試験・手元の確認）に使う。
終了コードは 0=成功、1=入力・ファイルの誤り・決まりにより断った、2=引数の使い方（argparse）。
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import stat
import sys
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Callable

try:  # POSIX だけ。無い環境（Windows）では排他ロックを掛けず、書く人は1人という前提に戻る
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _core  # noqa: E402
import corpus  # noqa: E402
import ledger  # noqa: E402
import watch  # noqa: E402

SCHEMA_VERSION = 1
PREMISES_FILE = "watch-premises.jsonl"
EVENTS_FILE = "watch-premise-events.jsonl"
LOCK_FILE = ".watch-premises.lock"
MAX_NOTIFICATIONS_PER_RUN = 5
RULE_STATUSES = ("proposed", "approved", "rejected", "paused")
EVENT_STATUSES = ("unjudged", "reverify_required", "dismissed")
LABEL_UNJUDGED = "関連新着あり（未判定）"
LABEL_REVERIFY = "要再検証"
LABEL_DISMISSED = "棄却"

_MAX_FILE_BYTES = 32 * 1024 * 1024
_MAX_TERMS = 20
_MAX_TERM_CHARS = 100
_MAX_NOTE_CHARS = 300
_MAX_TITLE_CHARS = 300
_MAX_REASON_CHARS = 300
_MAX_NAME_CHARS = 64
_PREMISE_ID = re.compile(r"A[1-9][0-9]*")
_RULE_ID = re.compile(r"PW[1-9][0-9]*")
_EVENT_ID = re.compile(r"PEV[1-9][0-9]*")
_QUOTE_KEYS = ("file", "line", "end", "text")

ItemFetcher = Callable[[str], list]


# ---------------------------------------------------------------------------
# 文字列と時刻の検査
# ---------------------------------------------------------------------------

def _stamp(now: datetime | str | None) -> str:
    """時刻の文字列。now を渡せば固定でき（試験用）、形が ISO 8601 でなければ ValueError。"""
    text = ledger.now_text(now)
    try:
        datetime.fromisoformat(text[:-1] + "+00:00" if text[-1:] in ("Z", "z") else text)
    except ValueError:
        raise ValueError(f"時刻が ISO 8601 の形でない: {text[:40]}") from None
    return text


def _has_control(text: str) -> bool:
    return any(unicodedata.category(ch).startswith("C") for ch in text)


def _plain_text(value: object, label: str, limit: int, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not value.strip() and not allow_empty) or len(value) > limit \
            or _has_control(value):
        raise ValueError(f"{label} は {limit} 字以内の、制御文字の無い{'' if allow_empty else '空でない'}文字列にする")
    return value.strip()


def _clean_terms(value: object, label: str) -> list[str]:
    """実体・指標の一覧を整える。空の配列は、広すぎる通知を生むため断る。重複は先に現れたものだけ残す。"""
    if not isinstance(value, list) or not value or len(value) > _MAX_TERMS:
        raise ValueError(f"{label} は 1〜{_MAX_TERMS} 件の空でない文字列の配列で指定する")
    terms: list[str] = []
    for item in value:
        text = unicodedata.normalize("NFC", _plain_text(item, f"{label} の要素", _MAX_TERM_CHARS))
        if _fold(text) not in {_fold(t) for t in terms}:
            terms.append(text)
    return terms


def _fold(text: str) -> str:
    """大文字小文字と合成の違いを無視して比べるための形（NFC のうえで casefold）。"""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", text).casefold())


def _clean_title(value: object) -> str:
    """外のフィードから来る題から、制御文字・向きを変える字を落とし、空白を畳んで切り詰める。"""
    if not isinstance(value, str):
        return ""
    text = "".join(" " if unicodedata.category(ch).startswith("C") else ch for ch in value)
    return " ".join(text.split())[:_MAX_TITLE_CHARS]


# ---------------------------------------------------------------------------
# ファイルの読み書き（JSONL・排他ロック）
# ---------------------------------------------------------------------------

def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict:
    out: dict = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"JSON のキーが重複している: {key[:40]}")
        out[key] = value
    return out


def _reject_constant(name: str) -> object:
    raise ValueError(f"JSON に無い値 {name}")


def _strict_loads(text: str) -> object:
    try:
        return json.loads(text, object_pairs_hook=_reject_duplicate_keys, parse_constant=_reject_constant)
    except (RecursionError, json.JSONDecodeError) as exc:
        raise ValueError(f"JSON として読めない: {exc}") from exc


def _read_topic_text(topic: Path, name: str) -> str | None:
    """topic 直下の通常ファイルを読む。無ければ None。symlink・通常でないもの・大きすぎるものは ValueError。"""
    path = topic / name
    if path.is_symlink():
        raise ValueError(f"{name} が symlink のため読まない")
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError(f"{name} が通常のファイルではない")
        data = handle.read(_MAX_FILE_BYTES + 1)
    if len(data) > _MAX_FILE_BYTES:
        raise ValueError(f"{name} が {_MAX_FILE_BYTES:,} バイトを超える")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError(f"{name} が UTF-8 ではない") from None


def _read_records(topic: Path, name: str) -> list[dict]:
    """JSONL を行番号つきの検査で読む。1行でも壊れていれば断る（黙って捨てて、上書きで失わないため）。"""
    text = _read_topic_text(topic, name)
    records: list[dict] = []
    for number, line in enumerate((text or "").split("\n"), start=1):
        if not line.strip():
            continue
        try:
            record = _strict_loads(line)
            if not isinstance(record, dict):
                raise ValueError("JSON のオブジェクトではない")
            version = record.get("schema_version")
            if type(version) is not int or version != SCHEMA_VERSION:
                raise ValueError(f"schema_version {version!r} は読めない")
        except ValueError as exc:
            raise ValueError(f"{name} {number} 行目: {exc}") from exc
        records.append(record)
    return records


def _write_records(topic: Path, name: str, records: list[dict]) -> None:
    body = "".join(json.dumps(r, ensure_ascii=False, allow_nan=False) + "\n" for r in records)
    _core.atomic_write_text(topic / name, body)


@contextlib.contextmanager
def _locked(topic: Path):
    """読んで書き換えて保存するまでの間、同じ topic の別プロセスを待たせる（POSIX の flock）。"""
    if fcntl is None:
        yield
        return
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(topic / LOCK_FILE, flags, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)  # 閉じるとロックも外れる


def _next_id(prefix: str, records: list[dict], key: str) -> str:
    numbers = [int(r[key][len(prefix):]) for r in records
               if isinstance(r.get(key), str) and r[key][len(prefix):].isdigit()]
    return f"{prefix}{max(numbers, default=0) + 1}"


# ---------------------------------------------------------------------------
# 承認済みフィードと前提の照合
# ---------------------------------------------------------------------------

def _registered_feed_keys(topic: Path) -> set[str]:
    """watch.tsv にあるフィード（3列目）の照合用の鍵。watch.tsv は読むだけで、書かない。"""
    return {_core.normalize_url_key(row[2]) for row in watch.load_watch(topic)} - {""}


def _check_feed_registered(topic: Path, feed_url: object) -> str:
    if not isinstance(feed_url, str) or not feed_url.strip() or _has_control(feed_url):
        raise ValueError("feed_url は制御文字の無い URL の文字列で指定する")
    key = _core.normalize_url_key(feed_url)
    if not key or key not in _registered_feed_keys(topic):
        raise ValueError("feed_url が watch.tsv に無い（承認ずみのフィードだけを指せる）")
    return feed_url.strip()


def _check_premise(topic: Path, premise_id: object, require_ledger: bool) -> str:
    if not isinstance(premise_id, str) or _PREMISE_ID.fullmatch(premise_id) is None:
        raise ValueError("premise_id は A1・A2 のような前提の ID で指定する")
    if require_ledger:
        live = {r.get("id") for r in ledger.read_records(topic, "A") if r.get("status") != ledger.STATUS_TOMBSTONE}
        if premise_id not in live:
            raise ValueError(f"前提 {premise_id} が ledger/assumptions.jsonl に無い")
    return premise_id


def _rule_fields(topic: Path, premise_id: object, feed_url: object, entities: object, metrics: object,
                 note: object, require_ledger: bool) -> dict:
    return {"premise_id": _check_premise(topic, premise_id, require_ledger),
            "feed_url": _check_feed_registered(topic, feed_url),
            "entities": _clean_terms(entities, "entities"), "metrics": _clean_terms(metrics, "metrics"),
            "note": _plain_text(note, "note", _MAX_NOTE_CHARS, allow_empty=True)}


def _same_rule(left: dict, right: dict) -> bool:
    """同じ前提・同じフィード・同じ語の規則か（順序と大文字小文字は無視）。"""
    def sig(rule: dict) -> tuple:
        return (rule["premise_id"], _core.normalize_url_key(rule["feed_url"]),
                frozenset(_fold(t) for t in rule["entities"]), frozenset(_fold(t) for t in rule["metrics"]))
    return sig(left) == sig(right)


def _new_rule_id(rules: list[dict], rule_id: str | None) -> str:
    if rule_id is None:
        return _next_id("PW", rules, "rule_id")
    if not isinstance(rule_id, str) or _RULE_ID.fullmatch(rule_id) is None:
        raise ValueError("rule_id は PW1・PW2 のような形で指定する")
    if any(r.get("rule_id") == rule_id for r in rules):
        raise ValueError(f"rule_id {rule_id} は既にある")
    return rule_id


# ---------------------------------------------------------------------------
# A. 提案と、明示の承認
# ---------------------------------------------------------------------------

def propose_rule(topic: Path, *, premise_id: str, feed_url: str, entities: list[str], metrics: list[str],
                 note: str = "", rule_id: str | None = None, require_ledger: bool = True,
                 now: datetime | str | None = None) -> dict:
    """規則を proposed で保存する。承認されるまで、通知は1件も出さない。

    feed_url は watch.tsv にあるフィードだけ（watch.tsv は書かない）。entities と metrics は、
    広すぎる通知を避けるため、どちらも1件以上が必要。require_ledger が真なら、前提が台帳にあることも確認する。
    """
    fields = _rule_fields(topic, premise_id, feed_url, entities, metrics, note, require_ledger)
    stamp = _stamp(now)
    with _locked(topic):
        rules = _read_records(topic, PREMISES_FILE)
        record = {"schema_version": SCHEMA_VERSION, "rule_id": _new_rule_id(rules, rule_id), **fields,
                  "status": "proposed", "created_at": stamp, "updated_at": stamp}
        if any(r["status"] != "rejected" and _same_rule(r, record) for r in rules):
            raise ValueError("同じ前提・フィード・語の規則が既にある")
        _write_records(topic, PREMISES_FILE, [*rules, record])
    return record


def _transition(topic: Path, rule_id: str, allowed_from: tuple[str, ...], new_status: str,
                changes: dict, *, recheck_feed: bool = False) -> dict:
    """規則の状態を1つ進める。許されない遷移・無い規則は ValueError で、ファイルは書き換えない。"""
    with _locked(topic):
        rules = _read_records(topic, PREMISES_FILE)
        rule = next((r for r in rules if r.get("rule_id") == rule_id), None)
        if rule is None:
            raise ValueError(f"規則 {str(rule_id)[:20]} が無い")
        if rule["status"] not in allowed_from:
            raise ValueError(f"規則 {rule_id} は {rule['status']} のため {new_status} にできない")
        if recheck_feed:
            _check_feed_registered(topic, rule["feed_url"])
        rule.update(changes, status=new_status)
        _write_records(topic, PREMISES_FILE, rules)
    return rule


def approve_rule(topic: Path, rule_id: str, *, approved_by: str = "user",
                 now: datetime | str | None = None) -> dict:
    """proposed・paused の規則を approved にする。承認の時点で、フィードがまだ watch.tsv にあることも確認する。"""
    who = _plain_text(approved_by, "approved_by", _MAX_NAME_CHARS)
    stamp = _stamp(now)
    return _transition(topic, rule_id, ("proposed", "paused"), "approved",
                       {"approved_by": who, "approved_at": stamp, "updated_at": stamp}, recheck_feed=True)


def reject_rule(topic: Path, rule_id: str, *, reason: str = "", now: datetime | str | None = None) -> dict:
    """規則を rejected にする。以後は通知を出さず、承認もできない。"""
    why = _plain_text(reason, "reason", _MAX_REASON_CHARS, allow_empty=True)
    stamp = _stamp(now)
    return _transition(topic, rule_id, ("proposed", "approved", "paused"), "rejected",
                       {"rejected_reason": why, "rejected_at": stamp, "updated_at": stamp})


def pause_rule(topic: Path, rule_id: str, *, now: datetime | str | None = None) -> dict:
    """approved の規則を一時停止にする。再開は approve_rule。"""
    stamp = _stamp(now)
    return _transition(topic, rule_id, ("approved",), "paused", {"paused_at": stamp, "updated_at": stamp})


def list_rules(topic: Path, *, status: str | None = None) -> list[dict]:
    """規則を、作った順に返す。status で絞れる。"""
    if status is not None and status not in RULE_STATUSES:
        raise ValueError(f"status は {', '.join(RULE_STATUSES)} のどれか")
    return [r for r in _read_records(topic, PREMISES_FILE) if status is None or r["status"] == status]


def list_events(topic: Path, *, status: str | None = None) -> list[dict]:
    """通知を、出た順に返す。status で絞れる。"""
    if status is not None and status not in EVENT_STATUSES:
        raise ValueError(f"status は {', '.join(EVENT_STATUSES)} のどれか")
    return [e for e in _read_records(topic, EVENTS_FILE) if status is None or e["status"] == status]


# ---------------------------------------------------------------------------
# B. 実体 AND 指標の一致と、上限つきの未判定通知
# ---------------------------------------------------------------------------

def _default_fetcher(feed_url: str) -> list:
    """フィードを取りに行き、記事の一覧にする（watch.py と同じ取得・同じ安全の検査）。"""
    return watch.items(watch.fetch(feed_url)[0])


def _matched_terms(text_key: str, terms: list[str]) -> list[str]:
    return [t for t in terms if _fold(t) in text_key]


def _item_url_key(item: dict) -> str:
    link = item.get("link")
    if not isinstance(link, str):
        return ""
    try:
        return _core.normalize_url_key(link, strict=True)
    except ValueError:
        return ""


def _item_date(item: dict) -> str | None:
    date = item.get("date")
    if isinstance(date, datetime):
        return date.isoformat()
    return date if isinstance(date, str) else None


def _matches_in_feed(rule: dict, items: list, seen: set[tuple[str, str]]) -> list[dict]:
    """1つの規則に当たる記事を、フィードの並び順のまま返す。実体と指標が両方現れ、まだ通知していないものだけ。"""
    found: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        key = _item_url_key(item)
        if not key or (rule["rule_id"], key) in seen:
            continue
        title, head = item.get("title"), item.get("head")
        text_key = _fold(f"{title if isinstance(title, str) else ''}\n{head if isinstance(head, str) else ''}")
        entities, metrics = _matched_terms(text_key, rule["entities"]), _matched_terms(text_key, rule["metrics"])
        if entities and metrics:
            seen.add((rule["rule_id"], key))
            found.append({"rule": rule, "item": item, "key": key, "entities": entities, "metrics": metrics})
    return found


def _event_from(match: dict, event_id: str, stamp: str) -> dict:
    rule, item = match["rule"], match["item"]
    return {"schema_version": SCHEMA_VERSION, "event_id": event_id, "rule_id": rule["rule_id"],
            "premise_id": rule["premise_id"], "feed_url": rule["feed_url"], "item_url": item["link"].strip(),
            "item_url_key": match["key"], "title": _clean_title(item.get("title")),
            "item_date": _item_date(item), "matched_entities": match["entities"],
            "matched_metrics": match["metrics"], "status": "unjudged", "label": LABEL_UNJUDGED,
            "detected_at": stamp}


def _feed_items(feed_url: str, items_by_feed: dict | None, fetcher: ItemFetcher,
                warnings: list[dict]) -> list:
    """1つのフィードの記事を得る。取得の失敗は警告にして、ほかのフィードの判定を止めない。"""
    if items_by_feed is not None:
        by_key = {_core.normalize_url_key(url): items for url, items in items_by_feed.items()}
        items = by_key.get(_core.normalize_url_key(feed_url))
        if items is None:
            warnings.append({"code": "feed_not_supplied", "feed_url": feed_url})
            return []
        return items
    try:
        return fetcher(feed_url)
    except (Exception, SystemExit) as exc:  # noqa: BLE001 - フィードは他人のサーバーで、watch.discover は SystemExit も投げる
        warnings.append({"code": "feed_failed", "feed_url": feed_url,
                         "error": f"{type(exc).__name__}: {str(exc)[:120]}"})
        return []


def _approved_matches(topic: Path, rules: list[dict], events: list[dict], items_by_feed: dict | None,
                      fetcher: ItemFetcher, warnings: list[dict]) -> list[dict]:
    """承認ずみの規則だけを評価し、新しく当たった記事を、規則の順・フィードの並び順で返す。"""
    registered = _registered_feed_keys(topic)
    seen = {(e["rule_id"], e["item_url_key"]) for e in events}
    cache: dict[str, list] = {}
    matches: list[dict] = []
    for rule in rules:
        if rule["status"] != "approved":
            continue
        if _core.normalize_url_key(rule["feed_url"]) not in registered:
            warnings.append({"code": "feed_unregistered", "rule_id": rule["rule_id"], "feed_url": rule["feed_url"]})
            continue
        if rule["feed_url"] not in cache:
            cache[rule["feed_url"]] = _feed_items(rule["feed_url"], items_by_feed, fetcher, warnings)
        matches += _matches_in_feed(rule, cache[rule["feed_url"]], seen)
    return matches


def _check_items_by_feed(items_by_feed: object) -> None:
    """items_by_feed が {フィードの URL: 記事の配列} の形か。外から渡る JSON は、形が違えば AttributeError でなく ValueError にする。"""
    if items_by_feed is None:
        return
    if not isinstance(items_by_feed, dict):
        raise ValueError("items_by_feed は {フィードの URL: 記事の配列} のオブジェクトで指定する")
    for url, items in items_by_feed.items():
        if not isinstance(url, str) or not isinstance(items, list):
            raise ValueError("items_by_feed のキーは URL の文字列、値は記事の配列にする")


def check_premises(topic: Path, *, items_by_feed: dict | None = None, fetcher: ItemFetcher | None = None,
                   now: datetime | str | None = None) -> dict:
    """承認ずみの規則に当たる新着を、未判定の通知として記録する。1回に出すのは MAX_NOTIFICATIONS_PER_RUN 件まで。

    items_by_feed（{フィードの URL: 記事の一覧}）を渡せば、ネットワークに出ずにそれだけで判定する。
    あふれた分は deferred_count に数え、記録しない。次の実行で、同じ規則・同じ記事がまた新着として現れる。
    """
    stamp = _stamp(now)
    _check_items_by_feed(items_by_feed)
    warnings: list[dict] = []
    with _locked(topic):
        rules = _read_records(topic, PREMISES_FILE)
        events = _read_records(topic, EVENTS_FILE)
        matches = _approved_matches(topic, rules, events, items_by_feed, fetcher or _default_fetcher, warnings)
        taken = matches[:MAX_NOTIFICATIONS_PER_RUN]
        new_events: list[dict] = []
        for match in taken:
            new_events.append(_event_from(match, _next_id("PEV", [*events, *new_events], "event_id"), stamp))
        if new_events:
            _write_records(topic, EVENTS_FILE, [*events, *new_events])
    return {"status": "checked", "checked_at": stamp,
            "rules_evaluated": sum(r["status"] == "approved" for r in rules),
            "new_events": new_events, "new_count": len(new_events),
            "deferred_count": len(matches) - len(taken), "warnings": warnings}


# ---------------------------------------------------------------------------
# C. 原文で裏づけた昇格と、棄却
# ---------------------------------------------------------------------------

def _clean_quote(quote: object) -> dict:
    if not isinstance(quote, dict) or not {"file", "line", "text"} <= set(quote):
        raise ValueError("quote は {file, line, text}（必要なら end）の形で指定する")
    unknown = set(quote) - set(_QUOTE_KEYS)
    if unknown:
        raise ValueError(f"quote に知らないキー: {', '.join(sorted(k[:20] for k in unknown))}")
    return dict(quote)


def _saved_row(topic: Path, file: object) -> dict:
    """quote の原文が、取得の記録と実ファイルで裏づいた保存ずみの一次原文の行か。無ければ ValueError。

    二次資料（未裏取り系統）の原文では、要再検証へ上げられない。
    """
    for row in corpus.read_corpus_rows(topic):
        if row.get("file") == file and row.get("url_state") == "saved_verified":
            if row.get("provenance_tier") != "verified_primary":
                raise ValueError("quote の原文が一次資料（verified_primary）ではない。二次資料では要再検証へ上げられない")
            return row
    raise ValueError("quote の原文が保存ずみ（saved_verified）ではない。原文を取得して保存してから昇格する")


def _event_targets_row(topic: Path, event: dict, row: dict) -> bool:
    """quote の原文が、この通知の記事そのものか、その記事が拠る一次原文か。

    記事の URL の鍵と一致するか、記事の corpus の行に記録された origin_key（その記事が拠る元）と一致するとき真。
    通知と無関係な保存ずみの一次原文を引いて、前提を要再検証へ上げることはできない。
    """
    item_key = event.get("item_url_key")
    if row.get("url_key") == item_key:
        return True
    item_row = next((r for r in corpus.read_corpus_rows(topic) if r.get("url_key") == item_key), None)
    origin = item_row.get("origin_key") if item_row else None
    if not origin or origin == _core.UNKNOWN_ORIGIN:
        return False
    return origin in (row.get("url_key"), row.get("origin_key"))


def _find_event(events: list[dict], event_id: object) -> dict:
    event = next((e for e in events if e.get("event_id") == event_id), None)
    if event is None:
        raise ValueError(f"通知 {str(event_id)[:20]} が無い")
    if event["status"] != "unjudged":
        raise ValueError(f"通知 {event_id} は {event['status']} のため、未判定のものだけが対象の操作はできない")
    return event


def escalate_event(topic: Path, event_id: str, *, quote: dict, now: datetime | str | None = None) -> dict:
    """未判定の通知を「要再検証」へ上げる。上げられるのは、保存ずみの原文の抜き書きを Core が確認できたときだけ。

    確認すること: ① quote の file が corpus で saved_verified かつ一次資料（verified_primary）② その原文が通知の記事
    （item_url_key）か、記事が拠る origin ③ sources/ の原文と、抜き書きが verify_quote_file（strict_omission）で
    一致する。どれかが通らなければ ValueError で、通知は未判定のまま。
    """
    clean = _clean_quote(quote)
    stamp = _stamp(now)
    with _locked(topic):
        events = _read_records(topic, EVENTS_FILE)
        event = _find_event(events, event_id)
        row = _saved_row(topic, clean["file"])
        if not _event_targets_row(topic, event, row):
            raise ValueError("quote の原文が、この通知の記事（またはその記事が拠る一次原文）ではない")
        check = _core.verify_quote_file(topic / "sources", clean, strict_omission=True)
        if not check.ok:
            raise ValueError(f"quote が原文と一致しない: {check.reason}")
        event.update(status="reverify_required", label=LABEL_REVERIFY, escalated_at=stamp,
                     evidence={"quote": clean, "url_key": row.get("url_key"), "sha256": row.get("sha256")})
        _write_records(topic, EVENTS_FILE, events)
    return event


def dismiss_event(topic: Path, event_id: str, *, reason: str = "", now: datetime | str | None = None) -> dict:
    """未判定の通知を、前提に作用しないものとして棄却する。"""
    why = _plain_text(reason, "reason", _MAX_REASON_CHARS, allow_empty=True)
    stamp = _stamp(now)
    with _locked(topic):
        events = _read_records(topic, EVENTS_FILE)
        event = _find_event(events, event_id)
        event.update(status="dismissed", label=LABEL_DISMISSED, dismissed_at=stamp, dismissed_reason=why)
        _write_records(topic, EVENTS_FILE, events)
    return event


# ---------------------------------------------------------------------------
# コマンドライン
# ---------------------------------------------------------------------------

def _json_arg(value: str) -> object:
    """JSON の文字列か、JSON のファイルのパスを読む。"""
    path = Path(value)
    if len(value) < 4096 and path.is_file():
        text = path.read_text(encoding="utf-8")
    else:
        text = value
    return _strict_loads(text)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="前提の監視（承認式・未判定通知）", allow_abbrev=False)
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name: str, help_text: str) -> argparse.ArgumentParser:
        cmd = sub.add_parser(name, help=help_text, allow_abbrev=False)
        cmd.add_argument("topic", type=Path)
        return cmd

    propose = add("propose", "規則を提案する（承認までは通知しない）")
    propose.add_argument("--premise", required=True)
    propose.add_argument("--feed", required=True)
    propose.add_argument("--entity", action="append", required=True, dest="entities")
    propose.add_argument("--metric", action="append", required=True, dest="metrics")
    propose.add_argument("--note", default="")
    propose.add_argument("--rule-id", dest="rule_id")
    propose.add_argument("--skip-ledger-check", action="store_true", dest="skip_ledger")
    approve = add("approve", "規則を承認する")
    approve.add_argument("rule_id")
    approve.add_argument("--approved-by", default="user", dest="approved_by")
    reject = add("reject", "規則を却下する")
    reject.add_argument("rule_id")
    reject.add_argument("--reason", default="")
    add("pause", "承認ずみの規則を一時停止する").add_argument("rule_id")
    lst = add("list", "規則（--events で通知）を見る")
    lst.add_argument("--status")
    lst.add_argument("--events", action="store_true")
    check = add("check", "承認ずみの規則で新着を判定する")
    check.add_argument("--items-json", dest="items_json")
    check.add_argument("--now")
    escalate = add("escalate", "原文の抜き書きで要再検証へ上げる")
    escalate.add_argument("event_id")
    escalate.add_argument("--quote-json", required=True, dest="quote_json")
    dismiss = add("dismiss", "未判定の通知を棄却する")
    dismiss.add_argument("event_id")
    dismiss.add_argument("--reason", default="")
    return parser


def _run(args: argparse.Namespace) -> object:
    topic = args.topic
    if args.command == "propose":
        return propose_rule(topic, premise_id=args.premise, feed_url=args.feed, entities=args.entities,
                            metrics=args.metrics, note=args.note, rule_id=args.rule_id,
                            require_ledger=not args.skip_ledger)
    if args.command == "approve":
        return approve_rule(topic, args.rule_id, approved_by=args.approved_by)
    if args.command == "reject":
        return reject_rule(topic, args.rule_id, reason=args.reason)
    if args.command == "pause":
        return pause_rule(topic, args.rule_id)
    if args.command == "list":
        return list_events(topic, status=args.status) if args.events else list_rules(topic, status=args.status)
    if args.command == "check":
        items = _json_arg(args.items_json) if args.items_json else None
        return check_premises(topic, items_by_feed=items, now=args.now)
    if args.command == "escalate":
        return escalate_event(topic, args.event_id, quote=_json_arg(args.quote_json))
    return dismiss_event(topic, args.event_id, reason=args.reason)


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    try:
        print(json.dumps(_run(args), ensure_ascii=False, indent=2))
        return 0
    except (ValueError, OSError) as exc:
        print(f"失敗: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    _core.ensure_utf8_stdio()
    sys.exit(main())
