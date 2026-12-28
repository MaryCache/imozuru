#!/usr/bin/env python3
"""ワーカーとの受け渡しを「1試行 = 1ディレクトリ・確定は meta.json の1回の書き込み」で行う。

保存先は <topic>/jobs/<job_id>/<attempt_id>/。中身は次の3つ。
  request.json … Core が出した依頼（init で書く）
  result.jsonl … ワーカーの返答。1行1件の JSON（commit で書く）
  meta.json    … 確定の印。result.jsonl を書き切った「あと」に最後に書く（sha256 つき）

meta.json が無い試行は「まだ途中」として読まれず、消されもしない。落ちた試行は、同じ ID で
もう一度 commit するか、別の attempt_id で取り直す。確定した試行は書き換えない（FileExistsError）。
同じ試行への init・commit は、job フォルダに置く専用のロックファイル（.<attempt_id>.lock）の排他ロックの下で行う。
「確定済みか確認する → result.jsonl を書く → meta.json を書く」を 1 つの塊にして、同時 commit が
result.jsonl と meta.json の sha256 を食い違わせないようにする。

ワーカーは URL の状態として candidate と opened_unverified だけを申告できる。fetch_attempted と
saved_verified は Core が fetch-log.jsonl と実ファイルから決める状態のため、返答に書かれていたら
opened_unverified に落とし、forged_state_rejected を立てる（sanitize_worker_record）。

使い方:
    jobs.py init   <topic> <job_id> <attempt_id> --request-json <JSON か ファイル>
    jobs.py commit <topic> <job_id> <attempt_id> [--status committed|failed|aborted] [--input <ファイル>]
    jobs.py list   <topic> [--job <job_id>] [--all] [--json]
    jobs.py read   <topic> <job_id> <attempt_id> [--json]
commit の入力は --input を省くと標準入力から読む。標準ライブラリと同じフォルダの _core.py だけを使う。
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import io
import json
import os
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _core  # noqa: E402

SCHEMA_VERSION = 1
JOBS_DIR = "jobs"
REQUEST_FILE = "request.json"
RESULT_FILE = "result.jsonl"
META_FILE = "meta.json"
# 返答 1 件ぶんの上限ではなく、1 試行の result.jsonl 全体の上限
MAX_JOB_BYTES = 16 * 1024 * 1024
# meta.json・request.json の読み取り上限。malformed_lines は 1000 件で打ち切るため、これで足りる
_MAX_SMALL_BYTES = 4 * 1024 * 1024
VALID_STATUSES = ("committed", "failed", "aborted")
# meta.json に残す壊れた行の上限。残りは件数だけを残す（malformed_lines_truncated）
_MAX_MALFORMED_KEPT = 1000
_STATE_KEYS = ("url_state", "state")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# パスの境界
# ---------------------------------------------------------------------------

def _is_plain_dir(path: Path) -> bool:
    """symlink ではない実在のフォルダか。"""
    return path.is_dir() and not path.is_symlink()


def path_confined(path: Path, root: Path) -> bool:
    """path の実体が root の実体の中にあるか（symlink と .. を解決したあとで見る）。"""
    real_root = Path(os.path.realpath(root))
    real = Path(os.path.realpath(path))
    return real == real_root or real_root in real.parents


def _attempt_dir(topic: Path, job_id: str, attempt_id: str, *, create: bool) -> Path | None:
    """試行のフォルダを返す。ID が不正なら ValueError。

    create=True は無ければ作る。symlink や topic の外を指す道があれば ValueError。
    create=False は何も作らず、フォルダが無い・symlink・境界の外なら None を返す。
    """
    _core.validate_safe_id(job_id, label="job_id")
    _core.validate_safe_id(attempt_id, label="attempt_id")
    topic_real = Path(os.path.realpath(topic))
    chain = [topic / JOBS_DIR, topic / JOBS_DIR / job_id, topic / JOBS_DIR / job_id / attempt_id]
    for path in chain:
        if path.is_symlink():
            if create:
                raise ValueError(f"jobs の下に symlink がある: {path.name}")
            return None
        if not path.exists():
            if not create:
                return None
            path.mkdir()
        if not path.is_dir():
            if create:
                raise ValueError(f"フォルダではない: {path.name}")
            return None
    target = chain[-1]
    if not path_confined(target, topic_real / JOBS_DIR):
        if create:
            raise ValueError("試行のフォルダが jobs の外を指している")
        return None
    return target


# ---------------------------------------------------------------------------
# ワーカーの申告の検査
# ---------------------------------------------------------------------------

def _is_core_only(value: object) -> bool:
    """値が Core 専用の状態の名前か。大文字小文字と前後の空白で言い換えた書き方も同じに扱う。"""
    return isinstance(value, str) and value.strip().casefold() in _core.CORE_ONLY_URL_STATES


def _downgrade_node(node: dict) -> int:
    """node の状態の欄に Core 専用の値があれば opened_unverified に直す。直したら 1、無ければ 0。"""
    forged = False
    for key in _STATE_KEYS:
        if _is_core_only(node.get(key)):
            node[key] = "opened_unverified"
            forged = True
    if forged:
        node["forged_state_rejected"] = True
    return int(forged)


def sanitize_worker_record(record: dict) -> tuple[dict, int]:
    """ワーカーの返答 1 件から、Core 専用の状態の申告を取り除いた写しと、取り除いた箇所の数を返す。

    見る場所は、返答の直下と hits[] の各要素の url_state・state。入力は書き換えない。
    箇所の数は、欄ごとでなく「申告のあった要素」ごとに 1 と数える。
    """
    cleaned = copy.deepcopy(record)
    forged = _downgrade_node(cleaned)
    hits = cleaned.get("hits")
    if isinstance(hits, list):
        forged += sum(_downgrade_node(h) for h in hits if isinstance(h, dict))
    return cleaned, forged


# ---------------------------------------------------------------------------
# 書く
# ---------------------------------------------------------------------------

def _attempt_lock(directory: Path, attempt_id: str):
    """試行 1 つの書き込みを排他にするロック。ロックファイルは試行フォルダの外（job フォルダ）に置く。

    試行フォルダの中は request.json・result.jsonl・meta.json だけに保ち、読み手（list_committed_attempts）が
    ロックファイルを試行の一部と見ない。名前が「.」で始まるため、job フォルダの一覧にも出ない。
    """
    return _core.topic_lock(directory.parent / f".{attempt_id}.lock")


def _is_committed(directory: Path) -> bool:
    return (directory / META_FILE).exists() or (directory / META_FILE).is_symlink()


def init_attempt(topic: Path, job_id: str, attempt_id: str, request: dict, *, now: str | None = None) -> Path:
    """試行のフォルダを作り、request.json を書く。確定済みの試行には書かない（FileExistsError）。

    確定前なら、同じ ID で作り直してよい（request.json は原子的に置き換わる）。
    確定済みかの確認と書き込みは、同じ試行の commit_attempt と同じロックの下で行う。
    """
    if not isinstance(request, dict):
        raise ValueError("request は JSON のオブジェクトで指定する")
    directory = _attempt_dir(topic, job_id, attempt_id, create=True)
    with _attempt_lock(directory, attempt_id):
        if _is_committed(directory):
            raise FileExistsError(f"確定済みの試行は書き換えない: {job_id}/{attempt_id}")
        _core.atomic_write_json(directory / REQUEST_FILE, {
            "schema_version": SCHEMA_VERSION,
            "job_id": job_id,
            "attempt_id": attempt_id,
            "created_at": now or _now(),
            "request": request,
        })
    return directory


def _parse_result_lines(raw_jsonl: str | bytes) -> tuple[list[bytes], list[dict], int]:
    """返答を 1 行ずつ読む。(整えた行のバイト列, 壊れた行の一覧, Core 専用の状態の申告の数) を返す。

    壊れた行（JSON でない・オブジェクトでない・NaN を含む・UTF-8 にできない）は一覧に回し、
    ほかの行は捨てない。一覧には行番号と短い理由だけを入れ、行の中身は写さない。
    バイト列で渡されたときは、バイト列のまま「\\n」で割り、1 行ずつ厳密に UTF-8 として読む。
    全体を errors="replace" で読むと、壊れた 1 バイトが U+FFFD に化けて、JSON としては正しい別の値の
    行になり、壊れた行として隔離されずに通ってしまう。
    """
    lines: list[bytes] = []
    malformed: list[dict] = []
    forged_total = 0
    if isinstance(raw_jsonl, bytes):
        raw_lines: list[bytes | str] = list(raw_jsonl.split(b"\n"))
    else:
        raw_lines = list(raw_jsonl.split("\n"))
    for number, raw_line in enumerate(raw_lines, start=1):
        try:
            line = raw_line.rstrip(b"\r").decode("utf-8") if isinstance(raw_line, bytes) else raw_line.rstrip("\r")
        except UnicodeDecodeError:
            if raw_line.strip():
                malformed.append({"line": number, "error": "UnicodeDecodeError: UTF-8 として読めない"})
            continue
        if not line.strip():
            continue
        try:
            obj = json.loads(line, parse_constant=_reject_constant)
            if not isinstance(obj, dict):
                malformed.append({"line": number, "error": "JSON のオブジェクトではない"})
                continue
            cleaned, forged = sanitize_worker_record(obj)
            encoded = (json.dumps(cleaned, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
        except (ValueError, RecursionError) as e:
            malformed.append({"line": number, "error": _short_error(e)})
            continue
        forged_total += forged
        lines.append(encoded)
    return lines, malformed, forged_total


def _reject_constant(name: str) -> object:
    raise ValueError(f"JSON に無い値 {name}")


def _short_error(error: BaseException) -> str:
    """壊れた行の理由。行の中身を含みうる長い文面は、種類と先頭だけに切る。"""
    return f"{type(error).__name__}: {str(error)[:80]}"


def commit_attempt(topic: Path, job_id: str, attempt_id: str, raw_jsonl: str | bytes, *,
                   status: str = "committed", now: str | None = None) -> dict:
    """ワーカーの返答を result.jsonl に書き、最後に meta.json を書いて確定する。meta を返す。

    確定済みの試行（meta.json がある）には書かない（FileExistsError）。result.jsonl を書いたあとで
    落ちても meta.json は無いため、その試行は読み手から見えず、同じ ID でやり直せる。
    「確定済みか確認する → result.jsonl → meta.json」は、同じ試行の init_attempt・commit_attempt と
    同じロックの下で行う（同時に 2 つ commit しても、後から入った側は確定済みを見て FileExistsError になる）。
    raw_jsonl がバイト列なら、1 行ずつ厳密に UTF-8 として読み、読めない行だけを malformed_lines に隔離する。
    """
    if status not in VALID_STATUSES:
        raise ValueError(f"status は {', '.join(VALID_STATUSES)} のどれか")
    if not isinstance(raw_jsonl, (str, bytes)):
        raise ValueError("返答は文字列かバイト列で渡す")
    size = len(raw_jsonl) if isinstance(raw_jsonl, bytes) else len(raw_jsonl.encode("utf-8", errors="replace"))
    if size > MAX_JOB_BYTES:
        raise ValueError(f"返答が {MAX_JOB_BYTES:,} バイトを超える")
    directory = _attempt_dir(topic, job_id, attempt_id, create=True)
    lines, malformed, forged = _parse_result_lines(raw_jsonl)
    body = b"".join(lines)
    with _attempt_lock(directory, attempt_id):
        if _is_committed(directory):
            raise FileExistsError(f"確定済みの試行は書き換えない: {job_id}/{attempt_id}")
        _core.atomic_write_bytes(directory / RESULT_FILE, body)
        meta = {
            "schema_version": SCHEMA_VERSION,
            "job_id": job_id,
            "attempt_id": attempt_id,
            "status": status,
            "committed_at": now or _now(),
            "record_count": len(lines),
            "malformed_lines": malformed[:_MAX_MALFORMED_KEPT],
            "malformed_lines_truncated": len(malformed) > _MAX_MALFORMED_KEPT,
            "forged_state_claims": forged,
            "result_sha256": hashlib.sha256(body).hexdigest(),
        }
        _core.atomic_write_json(directory / META_FILE, meta)
    return meta


# ---------------------------------------------------------------------------
# 読む
# ---------------------------------------------------------------------------

def _read_regular_bytes(path: Path, limit: int) -> bytes | None:
    """通常ファイルだけを、limit バイトまで読む。symlink・無い・大きすぎる・読めないときは None。"""
    try:
        if path.is_symlink() or not stat.S_ISREG(os.stat(path).st_mode):
            return None
        with io.FileIO(path, "rb") as f:
            data = f.read(limit + 1)
    except OSError:
        return None
    return data if len(data) <= limit else None


def _load_json_object(path: Path, limit: int) -> dict | None:
    data = _read_regular_bytes(path, limit)
    if data is None:
        return None
    try:
        obj = json.loads(data.decode("utf-8"), parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        return None
    return obj if isinstance(obj, dict) else None


def _meta_is_valid(meta: dict, job_id: str, attempt_id: str) -> bool:
    """確定の印として読める meta か。将来のバージョン（schema_version が 1 でない）は受け取らない。"""
    version = meta.get("schema_version")
    return (type(version) is int and version == SCHEMA_VERSION
            and meta.get("job_id") == job_id and meta.get("attempt_id") == attempt_id
            and meta.get("status") in VALID_STATUSES
            and isinstance(meta.get("result_sha256"), str))


def _parse_records(body: bytes) -> list[dict]:
    """確定した result.jsonl のオブジェクトの行だけを集める。書き込み時に整えているため、壊れた行は飛ばす。"""
    records = []
    for line in body.decode("utf-8", errors="replace").split("\n"):
        if not line.strip():
            continue
        try:
            obj = json.loads(line, parse_constant=_reject_constant)
        except (ValueError, RecursionError):
            continue
        if isinstance(obj, dict):
            records.append(obj)
    return records


def read_attempt(topic: Path, job_id: str, attempt_id: str) -> dict | None:
    """確定した試行を読む。確定していない・壊れている・改ざんされている試行は None。

    None にするのは、meta.json が無い・読めない・JSON でない・schema_version が 1 でない・
    ID が合わない・result.jsonl が無い・result.jsonl の sha256 が meta と違う、のとき。
    どの場合も、途中のファイルやフォルダは消さない。ID の形が不正なら ValueError。
    戻り値は {"meta": ..., "request": 依頼か None, "records": [...]}。
    """
    directory = _attempt_dir(topic, job_id, attempt_id, create=False)
    if directory is None:
        return None
    meta = _load_json_object(directory / META_FILE, _MAX_SMALL_BYTES)
    if meta is None or not _meta_is_valid(meta, job_id, attempt_id):
        return None
    body = _read_regular_bytes(directory / RESULT_FILE, MAX_JOB_BYTES)
    if body is None or hashlib.sha256(body).hexdigest() != meta["result_sha256"]:
        return None
    return {"meta": meta,
            "request": _load_json_object(directory / REQUEST_FILE, _MAX_SMALL_BYTES),
            "records": _parse_records(body)}


def _safe_child_names(directory: Path) -> list[str]:
    """directory の直下にある、安全な ID の形の実フォルダの名前を昇順で返す（隠し・symlink・不正な名前は除く）。"""
    if not _is_plain_dir(directory):
        return []
    names = []
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return []
    for entry in entries:
        try:
            _core.validate_safe_id(entry.name)
            if entry.is_dir(follow_symlinks=False):
                names.append(entry.name)
        except (ValueError, OSError):
            continue
    return sorted(names)


def list_committed_attempts(topic: Path, *, job_id: str | None = None,
                            statuses: tuple[str, ...] = ("committed",)) -> list[dict]:
    """確定済みで読める試行を、(job_id, attempt_id) の昇順で返す。

    途中の試行（meta.json が無い）・隠しの一時フォルダ・symlink・壊れた試行は黙って飛ばす。
    既定は status が committed のものだけ。failed・aborted も見たいときは statuses を広げる。
    """
    if job_id is not None:
        _core.validate_safe_id(job_id, label="job_id")
    jobs_root = topic / JOBS_DIR
    job_names = [job_id] if job_id is not None else _safe_child_names(jobs_root)
    found = []
    for job in job_names:
        for attempt in _safe_child_names(jobs_root / job):
            result = read_attempt(topic, job, attempt)
            if result is not None and result["meta"]["status"] in statuses:
                found.append(result)
    return found


# ---------------------------------------------------------------------------
# コマンドライン
# ---------------------------------------------------------------------------

def _load_request_arg(value: str) -> dict:
    """--request-json の値を読む。ファイルがあればその中身、無ければ値そのものを JSON として読む。"""
    path = Path(value)
    text = None
    if len(value) < 4096 and path.is_file():
        data = _read_regular_bytes(path, _MAX_SMALL_BYTES)
        if data is None:
            raise ValueError("request のファイルを読めない（大きすぎるか通常ファイルではない）")
        text = data.decode("utf-8")
    try:
        obj = json.loads(text if text is not None else value, parse_constant=_reject_constant)
    except (ValueError, RecursionError) as e:
        raise ValueError(f"request が JSON として読めない（{_short_error(e)}）") from None
    if not isinstance(obj, dict):
        raise ValueError("request は JSON のオブジェクトで指定する")
    return obj


def _read_commit_input(path: Path | None) -> bytes:
    """commit の入力をバイト列のまま読む。壊れた UTF-8 の行があっても全体を落とさず、commit_attempt が行ごとに弾く。

    ここで errors="replace" の文字列にしない。壊れたバイトが U+FFFD に化けて、正常な行として通るため。
    """
    if path is None:
        data = sys.stdin.buffer.read(MAX_JOB_BYTES + 1)
    else:
        data = _read_regular_bytes(path, MAX_JOB_BYTES)
        if data is None:
            raise ValueError("入力ファイルを読めない（無い・通常ファイルではない・大きすぎる）")
    if len(data) > MAX_JOB_BYTES:
        raise ValueError(f"入力が {MAX_JOB_BYTES:,} バイトを超える")
    return data


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="ワーカーとの受け渡し（1試行 = 1ディレクトリ）", allow_abbrev=False)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("init", "commit", "read"):
        p = sub.add_parser(name, allow_abbrev=False)
        p.add_argument("topic", type=Path)
        p.add_argument("job_id")
        p.add_argument("attempt_id")
        if name == "init":
            p.add_argument("--request-json", required=True, help="JSON の文字列か、JSON ファイルのパス")
        elif name == "commit":
            p.add_argument("--status", choices=VALID_STATUSES, default="committed")
            p.add_argument("--input", type=Path, default=None, help="省くと標準入力")
        else:
            p.add_argument("--json", action="store_true")
    lister = sub.add_parser("list", allow_abbrev=False)
    lister.add_argument("topic", type=Path)
    lister.add_argument("--job", default=None)
    lister.add_argument("--all", action="store_true", help="failed・aborted の試行も出す")
    lister.add_argument("--json", action="store_true")
    return parser


def _run(args: argparse.Namespace) -> int:
    if args.command == "init":
        directory = init_attempt(args.topic, args.job_id, args.attempt_id, _load_request_arg(args.request_json))
        print(directory)
        return 0
    if args.command == "commit":
        meta = commit_attempt(args.topic, args.job_id, args.attempt_id, _read_commit_input(args.input),
                              status=args.status)
        print(json.dumps(meta, ensure_ascii=False, indent=2))
        return 0
    if args.command == "read":
        result = read_attempt(args.topic, args.job_id, args.attempt_id)
        if result is None:
            print("確定した試行として読めない（無い・途中・壊れている）", file=sys.stderr)
            return 1
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json
              else f"{args.job_id}/{args.attempt_id}\t{result['meta']['status']}\t{result['meta']['record_count']}件")
        return 0
    statuses = VALID_STATUSES if args.all else ("committed",)
    attempts = list_committed_attempts(args.topic, job_id=args.job, statuses=statuses)
    if args.json:
        print(json.dumps(attempts, ensure_ascii=False, indent=2))
    else:
        for item in attempts:
            m = item["meta"]
            print(f"{m['job_id']}/{m['attempt_id']}\t{m['status']}\t{m['record_count']}件")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    try:
        return _run(args)
    except (ValueError, OSError) as e:
        print(f"失敗: {type(e).__name__}: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
