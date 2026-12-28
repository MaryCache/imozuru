#!/usr/bin/env python3
"""原文の索引 corpus.jsonl を fetch-log.jsonl と sources/ から作り直し、URL の4状態を決める。

層の分け方（v4）:
  fetch-log.jsonl … 取得の記録の正本（fetch.py・ingest.py が追記する。ここでは読むだけで書き換えない）
  sources/        … 原文の実ファイル（読むだけ）
  corpus.jsonl    … 上の2つから毎回作り直せる索引。消しても rebuild で同じ中身に戻る

URL の状態は candidate → opened_unverified → fetch_attempted → saved_verified の順に進む。
後ろ2つは Core だけが決める。fetch_attempted は fetch-log.jsonl に記録がある URL、
saved_verified は記録が OK で、しかも sources/ に実ファイル（symlink でない通常ファイル）がある URL。
ワーカーの返答（jobs/）がこの2つを名乗っていても採らず、opened_unverified に落とす。

二次資料が「一次出典はこの URL」と指していて、その一次の URL が直接は保存されていない原文は、
provenance_tier を unverified_secondary（未裏取り系統）にして、保存済みの一次資料と分けて数える。

使い方:
    corpus.py rebuild <topic> [--json]
    corpus.py states  <topic> [--json]
標準ライブラリと、同じフォルダの _core.py・jobs.py だけを使う。
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import stat
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _core  # noqa: E402
import jobs  # noqa: E402

SCHEMA_VERSION = 1
FETCH_LOG_FILE = "fetch-log.jsonl"
CORPUS_FILE = "corpus.jsonl"
QUERIES_FILE = "queries.jsonl"
SOURCES_DIR = "sources"
MAX_LOG_BYTES = 64 * 1024 * 1024
# ハッシュを取る原文 1 本の上限。これを超える原文は保存済みと認めない
MAX_SOURCE_BYTES = 256 * 1024 * 1024
_HASH_CHUNK = 1024 * 1024
_STATE_RANK = {state: rank for rank, state in enumerate(_core.URL_STATES)}


# ---------------------------------------------------------------------------
# JSONL を読む
# ---------------------------------------------------------------------------

def _read_topic_file(topic: Path, filename: str) -> bytes | None:
    """topic 直下のファイルを上限つきで読む。無ければ None。

    symlink で topic の外を指す・通常ファイルでない・大きすぎるときは ValueError。
    """
    path = topic / filename
    if not path.exists() and not path.is_symlink():
        return None
    if path.is_symlink() and not jobs.path_confined(path, topic):
        raise ValueError(f"{filename} が topic の外を指す symlink")
    if not path.is_file():
        raise ValueError(f"{filename} が通常ファイルではない")
    with io.FileIO(path, "rb") as f:
        data = f.read(MAX_LOG_BYTES + 1)
    if len(data) > MAX_LOG_BYTES:
        raise ValueError(f"{filename} が {MAX_LOG_BYTES:,} バイトを超える")
    return data


def _parse_jsonl(data: bytes) -> tuple[list[dict], list[dict]]:
    """JSONL を行ごとに読み、(オブジェクトの行, 壊れた行の一覧) に分ける。

    壊れた行（JSON でない・オブジェクトでない・UTF-8 でない）は一覧に回し、ほかの行は読み続ける。
    """
    records: list[dict] = []
    malformed: list[dict] = []
    for number, raw in enumerate(data.split(b"\n"), start=1):
        raw = raw.rstrip(b"\r")
        if not raw.strip():
            continue
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError) as e:  # UnicodeDecodeError も ValueError の仲間
            malformed.append({"line": number, "error": f"{type(e).__name__}"})
            continue
        if isinstance(obj, dict):
            records.append(obj)
        else:
            malformed.append({"line": number, "error": "JSON のオブジェクトではない"})
    return records, malformed


def _read_jsonl(topic: Path, filename: str) -> tuple[list[dict], list[dict]]:
    """topic 直下の JSONL を (正常な行, 壊れた行の一覧) で返す。ファイルが無ければどちらも空。"""
    data = _read_topic_file(topic, filename)
    return ([], []) if data is None else _parse_jsonl(data)


def load_fetch_log(topic: Path) -> tuple[list[dict], list[dict]]:
    """fetch-log.jsonl を (正常な記録, 壊れた行の一覧) に分けて返す。ファイルは書き換えない。"""
    return _read_jsonl(topic, FETCH_LOG_FILE)


# ---------------------------------------------------------------------------
# 原文の実ファイルの確認
# ---------------------------------------------------------------------------

def _sources_root(topic: Path) -> Path | None:
    """sources/ の実体。無い・symlink・topic の外を指すときは None（何も保存済みと認めない）。"""
    root = topic / SOURCES_DIR
    if root.is_symlink() or not root.is_dir() or not jobs.path_confined(root, topic):
        return None
    return Path(os.path.realpath(root))


def _plain_file_name(value: object) -> bool:
    """sources/ の直下に置くファイルの名前として扱えるか（パスの区切り・隠しファイル・NUL は除く）。"""
    return (isinstance(value, str) and bool(value) and value == Path(value).name
            and not value.startswith(".") and "\x00" not in value)


def _verified_file(root: Path | None, name: object, *, sidecar: bool = False) -> Path | None:
    """sources/ の直下にある、symlink でない通常ファイルの実体を返す。条件を満たさなければ None。

    原文として確認するときは、ページ索引のサイドカー（<名前>.pages.json）を除く。sidecar=True は、
    そのサイドカー自身の有無を確認するときだけ使う。
    """
    if root is None or not _plain_file_name(name) or (not sidecar and _core.is_sidecar_index(name)):
        return None
    path = root / name
    try:
        info = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_SOURCE_BYTES:
        return None
    return path if Path(os.path.realpath(path)).parent == root else None


def _entry_saved_file(root: Path | None, entry: dict,
                      digests: dict[Path, tuple[str, int, int]] | None = None) -> Path | None:
    """記録 1 本が指す原文の実ファイル。保存済みと認められるときだけ返し、そうでなければ None。

    認める条件は、記録が OK・実ファイルが sources/ 直下の通常ファイル・持ち主を失っていない（_collapse_log）・
    記録に sha256 があれば、いまのファイルの中身と一致する（あとから別の内容に置き換わっていない）こと。
    digests を渡すと、確認のために出した (sha256, バイト数, 行数) をそこへ入れる（呼び手が同じファイルを読み直さないため）。
    """
    if entry["status"] != "OK" or entry.get("ownership_lost"):
        return None
    path = _verified_file(root, entry.get("file"))
    if path is None:
        return None
    recorded = entry.get("sha256")
    if isinstance(recorded, str) and recorded:
        try:
            digest = _digest_file(path)
        except OSError:
            return None
        if digest[0] != recorded.lower():
            return None
        if digests is not None:
            digests[path] = digest
    return path


def _digest_file(path: Path) -> tuple[str, int, int]:
    """(sha256, バイト数, 行数) を 1 回の読み込みで出す。行数は「\\n」で割った数（splitlines ではない）。"""
    sha = hashlib.sha256()
    size = newlines = 0
    with io.FileIO(path, "rb") as f:
        while chunk := f.read(_HASH_CHUNK):
            sha.update(chunk)
            size += len(chunk)
            newlines += chunk.count(b"\n")
    # 文字列の split("\n") は改行の数より 1 つ多い要素を返す。UTF-8 では 0x0A が改行以外に現れない
    return sha.hexdigest(), size, newlines + 1


# ---------------------------------------------------------------------------
# 取得の記録をまとめる
# ---------------------------------------------------------------------------

def _valid_log_record(record: dict) -> bool:
    return (isinstance(record.get("name"), str) and isinstance(record.get("url"), str)
            and record.get("status") in ("OK", "FAIL"))


def _collapse_log(records: list[dict]) -> tuple[list[dict], list[dict]]:
    """同じ (name, url_key) の再取得を 1 本にまとめる。(まとめた記録, 形の悪い記録) を返す。

    まとめ方は 3 つ。
    1. 最後の記録を採る。ただし、あとの一時的な FAIL（再取得の失敗）で、前に OK だった組を fetch_attempted へ
       戻さない（URL の状態は一方向にしか進まない）。そのときは直前の OK の記録を採る
    2. 実ファイルの持ち主を、記録の順に追う。別の URL が同じファイルを OK で上書きしたら、前の持ち主の
       組には ownership_lost を立てる（ファイルの中身は別の URL が置いた内容で、保存済みとは認めない）。
       sha256 を持たない古い記録でも、同じ file を指す複数の URL は、最後に OK になった 1 つだけが持ち主
    3. 持ち主を失った組で、最後が FAIL なら、その FAIL の記録を採る（前の OK に戻さない）
    記録には attempts（その組の記録の数）と url_key を追加する。入力は書き換えない。
    """
    latest: dict[tuple[str, str], dict] = {}
    latest_ok: dict[tuple[str, str], dict] = {}
    owner: dict[str, tuple[str, str]] = {}
    attempts: dict[tuple[str, str], int] = {}
    bad: list[dict] = []
    for number, record in enumerate(records, start=1):
        if not _valid_log_record(record):
            bad.append({"record": number, "error": "name・url・status のどれかが無い・形が違う"})
            continue
        key = (record["name"], _core.normalize_url_key(record["url"], strict=False))
        latest[key] = record
        attempts[key] = attempts.get(key, 0) + 1
        if record["status"] == "OK":
            latest_ok[key] = record
            if isinstance(record.get("file"), str) and record["file"]:
                owner[record["file"]] = key
    merged: list[dict] = []
    for key, record in latest.items():
        entry = latest_ok[key] if record["status"] == "FAIL" and key in latest_ok else record
        file = entry.get("file") if entry["status"] == "OK" else None
        lost = isinstance(file, str) and owner.get(file, key) != key
        if lost and entry is not record:
            entry, lost = record, False  # 持ち主を失ったあとの FAIL は、そのまま FAIL として見せる
        extra = {"ownership_lost": True} if lost else {}
        merged.append({**entry, "url_key": key[1], "attempts": attempts[key], **extra})
    return merged, bad


def _entry_origin(entry: dict) -> tuple[str | None, str]:
    """(origin の原文, origin_key) を返す。origin を書いていない記録は、その URL 自身が一次とみなす。

    「不明」と記録したものと、正規化できなかった値は、一次が不明なものとして UNKNOWN_ORIGIN にする。
    URL が無く origin も書いていない記録（url_key が空）も、一次が不明なものとして UNKNOWN_ORIGIN にする。
    """
    if "origin" not in entry or entry["origin"] is None:
        # URL の無い資料（ローカルで取り込んだファイル）は、自分自身を一次の URL とみなせない。一次が不明な資料にする
        return None, entry["url_key"] or _core.UNKNOWN_ORIGIN
    raw = entry["origin"]
    try:
        if _core.normalize_origin(raw) == _core.UNKNOWN_ORIGIN:
            return raw, _core.UNKNOWN_ORIGIN
    except ValueError:
        return raw, _core.UNKNOWN_ORIGIN
    return raw, _core.normalize_url_key(raw)  # url_key と同じ鍵（http と https の違いも畳む）にそろえる


def _classify(row: dict, saved: bool, direct_keys: set[str]) -> str:
    """保存済みの原文を、直接保存した一次・未裏取りの二次・一次が不明、のどれかに分ける。保存していなければ not_saved。"""
    if not saved:
        return "not_saved"
    origin_key = row["origin_key"]
    if origin_key == _core.UNKNOWN_ORIGIN:
        return "unknown_origin"
    if origin_key != row["url_key"] and origin_key not in direct_keys:
        return "unverified_secondary"
    return "verified_primary"


def _direct_saved_keys(rows: list[dict], saved_flags: list[bool]) -> set[str]:
    """一次として直接保存した URL の鍵。別の一次出典を指していない保存済みの行だけを数える。"""
    return {r["url_key"] for r, saved in zip(rows, saved_flags)
            if saved and r["url_key"] and r["origin_key"] in (r["url_key"], _core.UNKNOWN_ORIGIN)}


# ---------------------------------------------------------------------------
# corpus.jsonl
# ---------------------------------------------------------------------------

def _pdf_state(root: Path, file_path: Path, logged: object) -> object:
    """記録された pdf_state。PDF の本文（.txt）の隣にページ索引があれば page_index_available に進める。"""
    if file_path.suffix == ".txt":
        sidecar = _verified_file(root, f"{file_path.stem}{_core.PAGES_INDEX_SUFFIX}", sidecar=True)
        if sidecar is not None:
            return "page_index_available"
    return logged


def _text_or_none(value: object) -> str | None:
    """記録の文字列の欄。文字列でなければ None（形の悪い値を、そのまま索引へ入れない）。"""
    return value if isinstance(value, str) else None


def _image_urls(value: object) -> list[str] | None:
    """記録の image_urls。文字列の一覧だけを通す。無い・形が違うときは None。"""
    if not isinstance(value, list):
        return None
    return [v for v in value if isinstance(v, str)]


def _build_entry(entry: dict, root: Path | None) -> tuple[dict, bool]:
    """まとめた記録 1 本から corpus の行（tier 以外）を作る。(行, 保存済みか) を返す。"""
    digests: dict[Path, tuple[str, int, int]] = {}
    file_path = _entry_saved_file(root, entry, digests)
    saved = file_path is not None
    origin, origin_key = _entry_origin(entry)
    row = {
        "schema_version": SCHEMA_VERSION,
        "name": entry["name"],
        "url": entry["url"],
        "url_key": entry["url_key"],
        "status": entry["status"],
        "url_state": "saved_verified" if saved else "fetch_attempted",
        "attempts": entry["attempts"],
        "last_at": entry.get("at"),
        "via": entry.get("via"),
        "file": entry.get("file") if saved else None,
        "origin": origin,
        "origin_key": origin_key,
        "published": entry.get("published"),
        "pdf_state": entry.get("pdf_state"),
        # 取れなかった理由と、画像を目で見る引き継ぎ（画像ロック）。下流（frontier・audit・view）が
        # vision_required と image_urls を落とさないよう、行にそのまま残す。無いものは None
        "reason": _text_or_none(entry.get("reason")),
        "fail_kind": _text_or_none(entry.get("fail_kind")),
        "handoff": _text_or_none(entry.get("handoff")),
        "image_urls": _image_urls(entry.get("image_urls")),
        "sha256": None,
        "bytes": None,
        "line_count": None,
    }
    if saved:
        row["sha256"], row["bytes"], row["line_count"] = digests.get(file_path) or _digest_file(file_path)
        row["pdf_state"] = _pdf_state(root, file_path, row["pdf_state"])
    return row, saved


def _build_rows(topic: Path) -> tuple[list[dict], int]:
    """fetch-log.jsonl と sources/ から corpus の行を作る。(行, 読めなかった記録の数) を返す。"""
    records, malformed = load_fetch_log(topic)
    merged, bad = _collapse_log(records)
    root = _sources_root(topic)
    built = [_build_entry(entry, root) for entry in merged]
    rows = [row for row, _ in built]
    saved_flags = [saved for _, saved in built]
    direct = _direct_saved_keys(rows, saved_flags)
    for row, saved in zip(rows, saved_flags):
        row["provenance_tier"] = _classify(row, saved, direct)
    rows.sort(key=lambda r: (r["name"], r["url_key"]))
    return rows, len(malformed) + len(bad)


def read_corpus_rows(topic: Path) -> list[dict]:
    """corpus の行を fetch-log.jsonl と sources/ から作って返す。corpus.jsonl は書かない。

    frontier.py が、保存済みの原文の origin と来歴の層（provenance_tier）を、索引の書き換えなしで読むための口。
    """
    return _build_rows(topic)[0]


def rebuild_corpus(topic: Path) -> dict:
    """fetch-log.jsonl と sources/ から corpus.jsonl を作り直す。fetch-log.jsonl と sources/ は書き換えない。

    行は (name, url_key) の昇順で、同じ入力からは毎回同じバイト列になる。要約を返す。
    """
    rows, malformed_count = _build_rows(topic)
    body = "".join(json.dumps(r, ensure_ascii=False, allow_nan=False) + "\n" for r in rows)
    _core.atomic_write_text(topic / CORPUS_FILE, body)
    return {
        "schema_version": SCHEMA_VERSION,
        "corpus_path": str(topic / CORPUS_FILE),
        "total": len(rows),
        "saved_verified": sum(1 for r in rows if r["url_state"] == "saved_verified"),
        "fetch_attempted": sum(1 for r in rows if r["url_state"] == "fetch_attempted"),
        "unverified_secondary": sum(1 for r in rows if r["provenance_tier"] == "unverified_secondary"),
        "malformed_log_lines": malformed_count,
        "entries": rows,
    }


# ---------------------------------------------------------------------------
# URL の4状態
# ---------------------------------------------------------------------------

def _raise_state(states: dict[str, dict], url: object, state: str, evidence: str, *,
                 forged: bool = False, name: str | None = None) -> None:
    """URL の状態を、より進んだ状態にだけ更新する（後戻りしない）。根拠と偽装の申告は積み上げる。"""
    if not isinstance(url, str):
        return
    key = _core.normalize_url_key(url, strict=False)
    if not key:
        return
    node = states.setdefault(key, {"state": "candidate", "evidence": [], "names": [], "forged_claim_rejected": False})
    if _STATE_RANK[state] > _STATE_RANK[node["state"]]:
        node["state"] = state
    if evidence not in node["evidence"]:
        node["evidence"].append(evidence)
    if name is not None and name not in node["names"]:
        node["names"].append(name)
    node["forged_claim_rejected"] = node["forged_claim_rejected"] or forged


def _apply_queries(topic: Path, states: dict[str, dict]) -> None:
    """検索の記録（queries.jsonl）の hits[].url と also[] を candidate にする。"""
    records, _ = _read_jsonl(topic, QUERIES_FILE)
    for record in records:
        for hit in record.get("hits") if isinstance(record.get("hits"), list) else []:
            if not isinstance(hit, dict):
                continue
            _raise_state(states, hit.get("url"), "candidate", "queries")
            for alt in hit.get("also") if isinstance(hit.get("also"), list) else []:
                _raise_state(states, alt, "candidate", "queries")


def _worker_state(node: dict) -> tuple[str, bool]:
    """ワーカーの1要素が申告した状態を、(Core が認める状態, 偽装の申告があったか) にする。

    認めるのは candidate と opened_unverified だけ。Core 専用の状態（書き方を変えたものも含む）や、
    知らない値は採らない。偽装の申告は、Core 専用の状態を名乗ったとき、または commit 時に印が付いたとき。
    """
    claimed = [str(node.get(k)).strip().casefold() for k in ("url_state", "state") if isinstance(node.get(k), str)]
    forged = node.get("forged_state_rejected") is True or any(c in _core.CORE_ONLY_URL_STATES for c in claimed)
    if forged or "opened_unverified" in claimed:
        return "opened_unverified", forged
    return "candidate", False


def _worker_nodes(record: dict) -> list[dict]:
    """返答 1 件の中の、URL を持つ要素（返答の直下と hits[]）。"""
    nodes = [record]
    if isinstance(record.get("hits"), list):
        nodes += [h for h in record["hits"] if isinstance(h, dict)]
    return nodes


def _apply_jobs(topic: Path, states: dict[str, dict]) -> int:
    """確定したジョブの返答を candidate・opened_unverified にする。偽装の申告の数を返す。"""
    forged_total = 0
    for attempt in jobs.list_committed_attempts(topic):
        evidence = f"jobs/{attempt['meta']['job_id']}/{attempt['meta']['attempt_id']}"
        for record in attempt["records"]:
            for node in _worker_nodes(record):
                state, forged = _worker_state(node)
                forged_total += int(forged)
                _raise_state(states, node.get("url"), state, evidence, forged=forged)
                for alt in node.get("also") if isinstance(node.get("also"), list) else []:
                    _raise_state(states, alt, "candidate", evidence)  # 代替リンクは、開いた証拠にならない
    return forged_total


def _apply_fetch_log(topic: Path, states: dict[str, dict]) -> None:
    """取得の記録と実ファイルから、Core 専用の状態（fetch_attempted・saved_verified）を決める。"""
    records, _ = load_fetch_log(topic)
    merged, _ = _collapse_log(records)
    root = _sources_root(topic)
    for entry in merged:
        saved = _entry_saved_file(root, entry) is not None
        _raise_state(states, entry["url"], "saved_verified" if saved else "fetch_attempted",
                     "fetch-log", name=entry["name"])


def resolve_url_states(topic: Path) -> dict:
    """URL ごとの状態を、検索の記録・確定したジョブ・取得の記録から決める。

    状態は saved_verified > fetch_attempted > opened_unverified > candidate の順に強いほうを残す。
    ワーカーの返答は candidate・opened_unverified までしか上げられない。
    """
    states: dict[str, dict] = {}
    _apply_queries(topic, states)
    forged_total = _apply_jobs(topic, states)
    _apply_fetch_log(topic, states)
    counts = {state: 0 for state in _core.URL_STATES}
    for node in states.values():
        node["evidence"].sort()
        node["names"].sort()
        counts[node["state"]] += 1
    return {"schema_version": SCHEMA_VERSION, "states": dict(sorted(states.items())),
            "counts": counts, "forged_claims_count": forged_total}


# ---------------------------------------------------------------------------
# コマンドライン
# ---------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="原文の索引と URL の4状態", allow_abbrev=False)
    sub = parser.add_subparsers(dest="command", required=True)
    for name, text in (("rebuild", "corpus.jsonl を作り直す"), ("states", "URL の4状態を出す")):
        p = sub.add_parser(name, help=text, allow_abbrev=False)
        p.add_argument("topic", type=Path)
        p.add_argument("--json", action="store_true", help="JSON で出す")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    try:
        if args.command == "rebuild":
            result = rebuild_corpus(args.topic)
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                print(f"{result['corpus_path']}\t全{result['total']}件 保存{result['saved_verified']}"
                      f" 取得試行{result['fetch_attempted']} 未裏取り二次{result['unverified_secondary']}"
                      f" 壊れた記録{result['malformed_log_lines']}")
            return 0
        result = resolve_url_states(args.topic)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print("\t".join(f"{k}={v}" for k, v in result["counts"].items())
                  + f"\tforged={result['forged_claims_count']}")
        return 0
    except (ValueError, OSError) as e:
        print(f"失敗: {type(e).__name__}: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
