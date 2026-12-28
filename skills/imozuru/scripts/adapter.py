#!/usr/bin/env python3
"""任意の Adapter 層。並列の隔離サブエージェントへの枝の配り方と、明示許可つきの異系統 CLI 監査を持つ（v4 の W7）。

Core（_core・fetch・corpus・jobs・frontier・ledger・article・experiment・audit・view）の上に載る。
Core はこのファイルを import しない。Adapter を消しても Core は同じように動く（Core 独立の不変条件）。
このファイルが使うのは標準ライブラリと、同じフォルダの _core.py・jobs.py・frontier.py・audit.py だけ。

1. 並列ディスパッチ（dispatch_batch）
   枝を frontier.select_next で決定論的に選び、1枝ずつ 15 分の貸出（frontier.acquire_lease）を取り、
   jobs/<job_id>/<attempt_id>/request.json に依頼を置いてから、ワーカーを並列に走らせる。
   ワーカーに渡すのは自分の依頼の写し1つだけで、frontier.json にも jobs/ にも触れさせない。
   返答の JSONL は Adapter が受け取り、jobs.commit_attempt で確定する（1ノード=1ファイルの原子的な受け渡し）。
   ワーカーが偽の saved_verified を書いても commit_attempt が opened_unverified に落とす。
   確定は frontier.json のロックの下で貸出と突き合わせる。期限切れ・別の試行へ貸し直し済みのワーカー（ゾンビ）の
   結果は aborted で確定して Core を汚さず、すぐ失敗した試行は貸出をその場で解放する。
2. 落ちたワーカーの回収（resume_expired_leases）
   期限（既定 15 分）を過ぎても確定していない貸出を数え、枝を貸し出せる状態に戻す。途中のファイルは消さない。
3. 異系統 CLI 監査（run_external_audit）
   adapter-config.json で allow_external_cli_audit: true を明示した調べものだけが、外部の CLI へ
   audit-pack.json の公開部分を stdin で渡せる。設定が無い・壊れている・許可が無いときは、
   プロセスを1つも起動せず opt_in_required を返す。返答は assurance_tier を adapter に固定し、
   audit.verify_audit_response で検証する（nonce の食い違い・原稿のずれ・植えた誤りの見逃しは落ちる）。

使い方:
    adapter.py init-config <topic> [--overwrite] [--max-parallel N] [--lease-seconds N] [--worker-timeout N]
                           [--audit-timeout N] [--allow-external-cli-audit] [--audit-command-json J]
                           [--allowed-bin 名 ...]
    adapter.py dispatch    <topic> --worker-cmd-json '[...]' [--max-parallel N] [--today YYYY-MM-DD] [--now 時刻]
    adapter.py status      <topic> [--now 時刻] [--json]
    adapter.py resume      <topic> [--now 時刻] [--json]
    adapter.py audit-external <topic> [--article パス] [--nonce 16進] [--now 時刻]
終了コードは 0=成功、1=入力・ファイルの誤り、2=引数の使い方（argparse）、3=許可が無い・決まりにより断った。
"""

from __future__ import annotations

import argparse
import concurrent.futures
import copy
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _core  # noqa: E402
import audit  # noqa: E402
import frontier  # noqa: E402
import jobs  # noqa: E402

SCHEMA_VERSION = 1
CONFIG_FILE = "adapter-config.json"
DEFAULT_LEASE_SECONDS = 900  # 15 分。frontier の既定と同じ値を、設定の既定として持つ
DEFAULT_MAX_PARALLEL = 4
MAX_PARALLEL_CAP = 8
DEFAULT_WORKER_TIMEOUT = 180
DEFAULT_AUDIT_TIMEOUT = 180

EXIT_REJECTED = 3
OPT_IN_REASON = "異系統CLI監査には adapter-config.json で allow_external_cli_audit: true の明示許可が必要"

_MAX_CONFIG_BYTES = 64 * 1024
_MAX_LIST_ITEMS = 32
_MAX_ITEM_CHARS = 512
_MAX_COMMAND_ARGS = 256
_MAX_TIMEOUT_SECONDS = 3600
_MAX_LEASE_SECONDS = 86400
_PIPE_CHUNK = 65536
_JOIN_SECONDS = 5
_KEY_TYPES = {
    "max_parallel": int, "lease_seconds": int, "worker_timeout_seconds": int, "audit_timeout_seconds": int,
    "allow_external_cli_audit": bool, "external_audit_command": list, "external_audit_allowed_bins": list,
}

Runner = Callable[[dict], str]
CliRunner = Callable[[list[str], bytes, int], "bytes | str"]


# ---------------------------------------------------------------------------
# 時刻と JSON の入口
# ---------------------------------------------------------------------------

def _utc_text(now: datetime | str | None) -> str:
    """ISO 8601 の時刻文字列にそろえる。タイムゾーンの無い時刻は frontier.parse_timestamp が断る。"""
    if now is None:
        return datetime.now(timezone.utc).isoformat(timespec="seconds")
    text = now.isoformat(timespec="seconds") if isinstance(now, datetime) else now
    frontier.parse_timestamp(text)
    return text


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
    """キー重複と NaN・Infinity を断る JSON 読み。外から来る返答も設定も、これで読む。"""
    try:
        return json.loads(text, object_pairs_hook=_reject_duplicate_keys, parse_constant=_reject_constant)
    except (RecursionError, json.JSONDecodeError) as exc:
        raise ValueError(f"JSON として読めない: {exc}") from exc


# ---------------------------------------------------------------------------
# A. 設定（fail-closed）
# ---------------------------------------------------------------------------

def _default_config() -> dict:
    return {
        "schema_version": SCHEMA_VERSION, "max_parallel": DEFAULT_MAX_PARALLEL,
        "lease_seconds": DEFAULT_LEASE_SECONDS, "worker_timeout_seconds": DEFAULT_WORKER_TIMEOUT,
        "audit_timeout_seconds": DEFAULT_AUDIT_TIMEOUT,
        # 外部への送信は、調べものの持ち主が書き換えたときだけ開く。既定は閉じる
        "allow_external_cli_audit": False, "external_audit_command": [], "external_audit_allowed_bins": [],
    }


def _has_control(text: str) -> bool:
    """制御文字・書式文字・未割り当て文字（NUL・改行・向きを変える字・幅の無い字）を含むか。"""
    return any(unicodedata.category(ch).startswith("C") for ch in text)


def _plain_int(value: object, label: str, *, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{label} は {low}〜{high} の整数で指定する")
    return value


def _text_list(value: object, label: str) -> list[str]:
    if not isinstance(value, list) or len(value) > _MAX_LIST_ITEMS:
        raise ValueError(f"{label} は {_MAX_LIST_ITEMS} 件までの文字列の配列で指定する")
    for item in value:
        if not isinstance(item, str) or not item or len(item) > _MAX_ITEM_CHARS or _has_control(item):
            raise ValueError(f"{label} の要素は 1〜{_MAX_ITEM_CHARS} 字の制御文字の無い文字列にする")
    return list(value)


def validate_config(raw: object) -> dict:
    """設定を検査して、足りないキーを既定で埋めた写しを返す。

    知らないキーは、綴りの間違いを黙って許さないために断る。schema_version が 1 より新しいときも断る
    （読めない将来の設定は、許可が無いものとして扱わず、読めないと報告する）。
    """
    if not isinstance(raw, dict):
        raise ValueError("adapter-config.json は JSON のオブジェクトで書く")
    version = raw.get("schema_version", SCHEMA_VERSION)
    if type(version) is not int or version != SCHEMA_VERSION:
        raise ValueError(f"schema_version {version!r} は読めない（この版は {SCHEMA_VERSION}）")
    unknown = sorted(set(raw) - set(_KEY_TYPES) - {"schema_version"})
    if unknown:
        raise ValueError(f"知らないキー: {', '.join(k[:40] for k in unknown)}")
    config = _default_config()
    config.update({k: v for k, v in raw.items() if k != "schema_version"})
    return _check_config_values(config)


def _check_config_values(config: dict) -> dict:
    _plain_int(config["max_parallel"], "max_parallel", low=1, high=MAX_PARALLEL_CAP)
    _plain_int(config["lease_seconds"], "lease_seconds", low=1, high=_MAX_LEASE_SECONDS)
    _plain_int(config["worker_timeout_seconds"], "worker_timeout_seconds", low=1, high=_MAX_TIMEOUT_SECONDS)
    _plain_int(config["audit_timeout_seconds"], "audit_timeout_seconds", low=1, high=_MAX_TIMEOUT_SECONDS)
    if type(config["allow_external_cli_audit"]) is not bool:
        raise ValueError("allow_external_cli_audit は true か false で指定する")
    config["external_audit_command"] = _text_list(config["external_audit_command"], "external_audit_command")
    config["external_audit_allowed_bins"] = _text_list(config["external_audit_allowed_bins"],
                                                       "external_audit_allowed_bins")
    for name in config["external_audit_allowed_bins"]:
        if _basename(name) != name:
            raise ValueError("external_audit_allowed_bins にはパスでなく実行ファイル名だけを書く")
    return config


def _basename(path_text: str) -> str:
    """区切りが / でも \\ でも、末尾の名前だけを返す（実行環境が違っても同じ判定にするため）。"""
    return re.split(r"[\\/]", path_text)[-1]


def _config_path(topic: Path) -> Path:
    return topic / CONFIG_FILE


def _read_config_bytes(path: Path, topic: Path) -> bytes:
    """設定ファイルを、topic の中の通常ファイルとして読む。symlink・外を指す道・大きすぎるものは ValueError。"""
    if path.is_symlink():
        raise ValueError("adapter-config.json が symlink のため読まない")
    real_topic = Path(os.path.realpath(topic))
    if Path(os.path.realpath(path)).parent != real_topic:
        raise ValueError("adapter-config.json が topic の外を指している")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError("adapter-config.json が通常のファイルではない")
        data = handle.read(_MAX_CONFIG_BYTES + 1)
    if len(data) > _MAX_CONFIG_BYTES:
        raise ValueError(f"adapter-config.json が {_MAX_CONFIG_BYTES:,} バイトを超える")
    return data


def load_adapter_config(topic: Path) -> dict:
    """<topic>/adapter-config.json を読んで検査して返す。無ければ FileNotFoundError、壊れていれば ValueError。"""
    data = _read_config_bytes(_config_path(topic), topic)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("adapter-config.json が UTF-8 ではない") from None
    return validate_config(_strict_loads(text))


def init_adapter_config(topic: Path, *, overwrite: bool = False, **fields: object) -> dict:
    """既定の設定（外部送信は閉じたまま）を書く。fields で既定の一部を上書きできる。既にあれば FileExistsError。"""
    path = _config_path(topic)
    if (path.exists() or path.is_symlink()) and not overwrite:
        raise FileExistsError("adapter-config.json は既にある（作り直すときは overwrite）")
    unknown = sorted(set(fields) - set(_KEY_TYPES))
    if unknown:
        raise ValueError(f"知らないキー: {', '.join(k[:40] for k in unknown)}")
    config = validate_config({"schema_version": SCHEMA_VERSION, **fields})
    topic.mkdir(parents=True, exist_ok=True)
    _core.atomic_write_json(path, config)
    return config


def _config_or_default(topic: Path) -> dict:
    """ディスパッチ用。設定ファイルが無ければ既定。あるのに壊れているなら、黙って既定にせず ValueError。"""
    try:
        return load_adapter_config(topic)
    except FileNotFoundError:
        return _default_config()


# ---------------------------------------------------------------------------
# 子プロセス（作業の上限・プロセスグループの後始末）
# ---------------------------------------------------------------------------

class BoundedRun(NamedTuple):
    """子プロセスの結果。timed_out と truncated はどちらも、返答として使ってはいけない合図。"""

    returncode: int | None
    stdout: bytes
    timed_out: bool
    truncated: bool


def _kill_group(proc: subprocess.Popen) -> None:
    """子と、その子が生んだ孫まで止める。start_new_session で別グループにしてあるため、親は巻き込まない。

    リーダーが終わったあとでもグループに残りがいれば、その残りを止める（プロセスの取り残しを防ぐ）。
    """
    try:
        if hasattr(os, "killpg"):
            os.killpg(proc.pid, signal.SIGKILL)
        else:  # pragma: no cover - Windows にはプロセスグループの送信が無い
            proc.kill()
    except (ProcessLookupError, PermissionError):
        pass


def _feed(proc: subprocess.Popen, payload: bytes) -> None:
    """stdin へ渡して閉じる。子が先に終わって書けなくなっても、呼び手へは伝えない（結果は終了コードで見る）。"""
    try:
        proc.stdin.write(payload)
        proc.stdin.close()
    except OSError:
        pass


def _drain(proc: subprocess.Popen, max_bytes: int, sink: dict) -> None:
    """stdout を max_bytes まで貯める。超えたら、メモリを使い切られる前にグループごと止める。"""
    fd = proc.stdout.fileno()
    while True:
        try:
            chunk = os.read(fd, _PIPE_CHUNK)
        except OSError:
            return
        if not chunk:
            return
        sink["size"] += len(chunk)
        if sink["size"] > max_bytes:
            sink["truncated"] = True
            _kill_group(proc)
            return
        sink["chunks"].append(chunk)


# 子プロセスへ渡す環境変数。API キーや、許可を開く IMOZURU_ALLOW_PRIVATE のような親の設定を、外部の CLI や
# ワーカーへ漏らさないため、名前で許す最小の一覧だけを渡す（それ以外は渡さない）
_CHILD_ENV_ALLOWLIST = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "TEMP", "TMP", "TERM", "USER",
                        "LOGNAME", "TZ", "SYSTEMROOT", "PATHEXT")


def _clean_child_env() -> dict[str, str]:
    """親の環境変数から、許可した名前だけを写した子プロセス用の環境。"""
    return {name: os.environ[name] for name in _CHILD_ENV_ALLOWLIST if name in os.environ}


def run_bounded(command: list[str], payload: bytes, *, timeout_seconds: int,
                max_bytes: int = jobs.MAX_JOB_BYTES) -> BoundedRun:
    """シェルを通さずに子を走らせ、時間と出力の上限を守る。時間切れ・超過ではグループごと止める。

    子には最小の環境変数（_CHILD_ENV_ALLOWLIST）だけを渡す。
    """
    proc = subprocess.Popen(list(command), shell=False, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, start_new_session=True, env=_clean_child_env())
    sink: dict = {"chunks": [], "size": 0, "truncated": False}
    threads = [threading.Thread(target=_drain, args=(proc, max_bytes, sink), daemon=True),
               threading.Thread(target=_feed, args=(proc, payload), daemon=True)]
    for thread in threads:
        thread.start()
    timed_out = False
    try:
        proc.wait(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        timed_out = True
    finally:
        _kill_group(proc)
        proc.wait()
    for thread in threads:
        thread.join(_JOIN_SECONDS)
    proc.stdout.close()
    return BoundedRun(proc.returncode, b"".join(sink["chunks"]), timed_out, sink["truncated"])


def _checked_stdout(result: BoundedRun, label: str) -> str:
    """正常に終わった出力だけを文字列にする。時間切れ・超過・異常終了は例外にして、返答として使わせない。"""
    if result.timed_out:
        raise TimeoutError(f"{label} が時間内に終わらなかった")
    if result.truncated:
        raise ValueError(f"{label} の出力が上限を超えた")
    if result.returncode != 0:
        raise RuntimeError(f"{label} が異常終了した（終了コード {result.returncode}）")
    return result.stdout.decode("utf-8", errors="replace")


def _validated_command(command: object) -> list[str]:
    """子プロセスの argv を検査する。python -c のように改行を含む引数も正当なため、拒むのは NUL だけにする。

    外部 CLI の呼び出し（設定の external_audit_command）は、設定を読む段階で制御文字も断っている。
    """
    if not isinstance(command, list) or not command or len(command) > _MAX_COMMAND_ARGS:
        raise ValueError(f"command は 1〜{_MAX_COMMAND_ARGS} 個の文字列の配列で指定する")
    for arg in command:
        if not isinstance(arg, str) or "\x00" in arg:
            raise ValueError("command の要素は NUL を含まない文字列にする")
    if not command[0]:
        raise ValueError("command の先頭（実行ファイル）が空")
    return list(command)


def make_subprocess_runner(command: list[str], *, timeout_seconds: int = DEFAULT_WORKER_TIMEOUT) -> Runner:
    """依頼を stdin の JSON で渡し、stdout の JSONL を返すワーカーの呼び手を作る（shell=False）。"""
    argv = _validated_command(command)
    limit = _plain_int(timeout_seconds, "timeout_seconds", low=1, high=_MAX_TIMEOUT_SECONDS)

    def runner(request: dict) -> str:
        payload = json.dumps(request, ensure_ascii=False).encode("utf-8")
        return _checked_stdout(run_bounded(argv, payload, timeout_seconds=limit), "ワーカー")

    return runner


# ---------------------------------------------------------------------------
# B. 並列ディスパッチ
# ---------------------------------------------------------------------------

def _resolve_limits(config: dict, max_parallel: int | None, lease_seconds: int | None) -> tuple[int, int]:
    parallel = _plain_int(config["max_parallel"] if max_parallel is None else max_parallel, "max_parallel",
                          low=1, high=MAX_PARALLEL_CAP)
    lease = _plain_int(config["lease_seconds"] if lease_seconds is None else lease_seconds, "lease_seconds",
                       low=1, high=_MAX_LEASE_SECONDS)
    return parallel, lease


def _attempt_ids(node_id: str, stamp: str, attempts_count: int = 0) -> tuple[str, str]:
    """枝・時刻・その枝の貸出済みの回数から、同じ入力なら同じになる job_id・attempt_id を作る（乱数を使わず、試験で固定できる）。

    回数を含めるのは、同じ秒（試験では固定の時刻）に同じ枝を貸し直したとき、前の試行と ID が重なって
    FileExistsError にならないようにするため。回数は貸出のたびに増える。
    """
    digest = hashlib.sha256(f"{node_id}\n{stamp}\n{attempts_count}".encode("utf-8")).hexdigest()
    return (_core.validate_safe_id(f"job-{digest[:12]}", label="job_id"),
            _core.validate_safe_id(f"att-{digest[12:24]}", label="attempt_id"))


def _build_request(row: dict, prompt: dict, job_id: str, attempt_id: str, expires_at: str) -> dict:
    """ワーカーへ渡す依頼。ワーカーが知ってよいのは、自分の枝・依頼文・返答の形・自分の試行の ID だけ。"""
    return {"node_id": row["node_id"], "route": row["route"], "lang": row["lang"],
            "target_aspect": row["target_aspect"], "issue_id": row.get("issue_id"),
            "job_id": job_id, "attempt_id": attempt_id, "lease_expires_at": expires_at,
            "prompt": prompt["prompt"], "schema_contract": prompt["schema_contract"]}


def _lease_and_init(topic: Path, row: dict, prompt: dict, stamp: str, lease_seconds: int) -> dict:
    """1枝ぶんの貸出を取り、依頼を jobs/ へ置く。貸し出せない・置けないときは skipped と理由を返す。"""
    node_id = row["node_id"]
    job_id, attempt_id = _attempt_ids(node_id, stamp, int(row.get("attempts_count", 0)))
    lease = frontier.acquire_lease(topic, node_id, attempt_id, job_id, worker="adapter",
                                   ttl_seconds=lease_seconds, now=stamp)
    if not lease["ok"]:
        return {"node_id": node_id, "status": "skipped", "reason": lease["reason"]}
    request = _build_request(row, prompt, job_id, attempt_id, lease["lease"]["expires_at"])
    try:
        # acquire_lease が置いた最小の依頼を、依頼文つきの完全な依頼に置き換える（確定前は作り直せる）
        jobs.init_attempt(topic, job_id, attempt_id, request, now=stamp)
    except (ValueError, OSError) as exc:
        return {"node_id": node_id, "status": "skipped", "reason": f"request_write_failed: {exc}"[:200]}
    return {"node_id": node_id, "status": "leased", "job_id": job_id, "attempt_id": attempt_id, "request": request}


def _run_worker(runner: Runner, request: dict) -> tuple[str | None, str | None]:
    """ワーカーを1つ走らせる。例外は握りつぶさず、(None, 理由) に変えて返す（兄弟のワーカーを巻き込まない）。"""
    try:
        raw = runner(copy.deepcopy(request))
        if not isinstance(raw, str):
            raise TypeError("ワーカーは JSONL の文字列を返す")
        return raw, None
    except Exception as exc:  # noqa: BLE001 - ワーカーは外のコードで、何を投げても1件の失敗に閉じ込める
        return None, f"{type(exc).__name__}: {str(exc)[:200]}"


def _write_attempt(topic: Path, attempt: dict, raw: str | None, error: str | None, stamp: str,
                   lease_valid: bool) -> dict:
    """jobs/ へ確定を書く。貸出が有効なら committed（失敗なら failed）、無効なら aborted。書けなければ uncommitted。"""
    status = "aborted" if not lease_valid else ("committed" if error is None else "failed")
    job_id, attempt_id = attempt["job_id"], attempt["attempt_id"]
    summary = {"node_id": attempt["node_id"], "job_id": job_id, "attempt_id": attempt_id}
    if not lease_valid:
        error = error or "lease_expired_or_mismatch: 貸出が期限切れか別の試行へ移ったため、結果を採らない"
    try:
        meta = jobs.commit_attempt(topic, job_id, attempt_id, raw or "", status=status, now=stamp)
    except (ValueError, OSError) as exc:
        error = error or f"commit_failed: {exc}"[:200]
        try:
            meta = jobs.commit_attempt(topic, job_id, attempt_id, "", status="failed" if lease_valid else "aborted",
                                       now=stamp)
        except (ValueError, OSError):
            return {**summary, "status": "uncommitted", "record_count": 0, "forged_state_claims": 0, "error": error}
    return {**summary, "status": meta["status"], "record_count": meta["record_count"],
            "forged_state_claims": meta["forged_state_claims"], "error": error}


def _commit_attempt(topic: Path, attempt: dict, raw: str | None, error: str | None, stamp: str,
                    completed_at: str | None = None) -> dict:
    """返答を確定する。枝の貸出と突き合わせてから書く（同じ排他ロックの下）。

    貸出が同じ試行のもので期限内なら、返答を committed で確定する。期限切れ・別の試行へ貸し直し済みのワーカー
    （ゾンビ）は aborted で確定し、Core に採らせない。ワーカーが失敗した試行は failed で確定し、貸出をすぐ解放する。
    """
    written: list[tuple[dict, bool]] = []

    def commit(lease_valid: bool) -> str:
        written.append((_write_attempt(topic, attempt, raw, error, stamp, lease_valid), lease_valid))
        return written[0][0]["status"]

    try:
        frontier.settle_attempt(topic, attempt["node_id"], attempt["job_id"], attempt["attempt_id"],
                                completed_at=completed_at or stamp, commit=commit)
    except (ValueError, OSError) as exc:  # 1件の確定の失敗で、兄弟の試行の確定を止めない
        note = f"settle_failed: {type(exc).__name__}: {str(exc)[:160]}"
        if written:  # jobs/ へは書けたが、貸出の解放などで落ちた。書けた結果は残す
            return {**written[0][0], "lease_valid": written[0][1], "error": written[0][0]["error"] or note}
        return {"node_id": attempt["node_id"], "job_id": attempt["job_id"], "attempt_id": attempt["attempt_id"],
                "status": "uncommitted", "record_count": 0, "forged_state_claims": 0, "error": note,
                "lease_valid": False}
    return {**written[0][0], "lease_valid": written[0][1]}


def _select_prompts(topic: Path, today: str, limit: int, stamp: str) -> list[tuple[dict, dict]]:
    """貸し出す枝と、その枝の依頼文の組を返す。期限切れの貸出は select_next が外してから選ぶ。"""
    plan = frontier.select_next(topic, limit=limit, now=stamp)
    if not plan["nodes"]:
        return []
    brief = frontier.compile_brief(topic, today=today, emit_prompts=True, max_prompts=limit, now=stamp)
    prompts = {p["node_id"]: p for p in brief["prompts"]}
    return [(row, prompts[row["node_id"]]) for row in plan["nodes"] if row["node_id"] in prompts]


def _run_all(topic: Path, leased: list[dict], runner: Runner, stamp: str, parallel: int,
             clock: Callable[[], str]) -> list[dict]:
    """貸出ずみの試行を並列に走らせ、終わった順に確定する。ワーカーは jobs/ にも frontier.json にも書かない。

    確定のときの時刻は、ワーカーが終わった時点の clock()。貸出の期限を過ぎてから戻ったワーカーは採らない。
    """
    results: list[dict] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(parallel, len(leased)))) as pool:
        futures = {pool.submit(_run_worker, runner, a["request"]): a for a in leased}
        for future in concurrent.futures.as_completed(futures):
            raw, error = future.result()
            results.append(_commit_attempt(topic, futures[future], raw, error, stamp, clock()))
    return sorted(results, key=lambda r: r["node_id"])


def _default_clock(stamp: str, *, fixed: bool) -> Callable[[], str]:
    """ワーカーが終わった時刻の既定。呼び手が時刻を固定したとき（試験）はそれを、でなければ実時刻を返す。"""
    return (lambda: stamp) if fixed else (lambda: _utc_text(None))


def dispatch_batch(topic: Path, *, today: str, runner: Runner, max_parallel: int | None = None,
                   lease_seconds: int | None = None, now: datetime | str | None = None,
                   clock: Callable[[], str] | None = None) -> dict:
    """次に探す枝を最大 max_parallel 本選び、1枝1ファイルの試行として並列のワーカーに配る。

    runner は、自分の依頼（dict）だけを受け取り、返答の JSONL（文字列）を返す関数。時計を引数で
    受けるのは、試験で貸出の期限と ID を固定するため。clock は、ワーカーが終わった時刻を返す関数で、
    貸出の期限内かの判定に使う。省くと、now を渡したときはその固定の時刻、渡さないときは実時刻。
    戻り値は {dispatched, committed, failed, skipped, attempts, budget_exhausted}。
    failed には、貸出が切れて採らなかった試行（aborted）も数える。
    """
    stamp = _utc_text(now)
    clock = clock or _default_clock(stamp, fixed=now is not None)
    parallel, lease = _resolve_limits(_config_or_default(topic), max_parallel, lease_seconds)
    picked = _select_prompts(topic, today, parallel, stamp)
    outcomes = [_lease_and_init(topic, row, prompt, stamp, lease) for row, prompt in picked]
    leased = [o for o in outcomes if o["status"] == "leased"]
    attempts = _run_all(topic, leased, runner, stamp, parallel, clock) if leased else []
    return {"dispatched": len(leased), "committed": sum(a["status"] == "committed" for a in attempts),
            "failed": sum(a["status"] != "committed" for a in attempts),
            "skipped": [o for o in outcomes if o["status"] == "skipped"], "attempts": attempts,
            "budget_exhausted": not picked}


def _lease_entry(node_id: str, lease: dict) -> dict:
    return {"node_id": node_id, "job_id": lease["job_id"], "attempt_id": lease["attempt_id"],
            "expires_at": lease["expires_at"]}


def _classify_expired(topic: Path, state: dict, now_dt: datetime) -> tuple[list[dict], list[dict]]:
    """期限を過ぎた貸出を、確定していないもの・確定したものに分ける。ファイルは読むだけで、消さない。"""
    unfinished, finished = [], []
    for node_id, node in sorted(state["nodes"].items()):
        lease = node.get("lease")
        if not lease or frontier.parse_timestamp(lease["expires_at"]) > now_dt:
            continue
        entry = _lease_entry(node_id, lease)
        attempt = jobs.read_attempt(topic, lease["job_id"], lease["attempt_id"])
        # failed・aborted は結果として使えない試行のため、確定扱いにせず、枝を貸し出せる状態へ戻す側に数える
        done = attempt is not None and attempt["meta"].get("status") == "committed"
        (finished if done else unfinished).append(entry)
    return unfinished, finished


def resume_expired_leases(topic: Path, *, now: datetime | str | None = None) -> dict:
    """期限を過ぎても確定していない貸出を数え、その枝をまた貸し出せる状態に戻す。

    落ちたワーカーの途中のファイル（meta.json の無い試行）は、読み手には見えないまま残し、消さない。
    戻す操作は frontier.select_next が行う（試行数は貸出のときに数えてあるため戻らない）。
    """
    stamp = _utc_text(now)
    now_dt = frontier.parse_timestamp(stamp)
    unfinished, finished = _classify_expired(topic, frontier.load_frontier(topic), now_dt)
    plan = frontier.select_next(topic, limit=1000, now=stamp)
    expired_ids = {e["node_id"] for e in unfinished}
    return {"now": stamp, "expired_leases": unfinished,
            "resumable_nodes": [n["node_id"] for n in plan["nodes"] if n["node_id"] in expired_ids],
            "committed_attempts": finished,
            "preserved_attempts": [f"{e['job_id']}/{e['attempt_id']}" for e in unfinished]}


def adapter_status(topic: Path, *, now: datetime | str | None = None) -> dict:
    """設定と、貸出・確定の件数を読むだけで返す（状態は変えない）。"""
    stamp = _utc_text(now)
    now_dt = frontier.parse_timestamp(stamp)
    status: dict = {"now": stamp, "config": None, "config_error": None, "leases": None, "attempts": None}
    try:
        status["config"] = load_adapter_config(topic)
    except FileNotFoundError:
        status["config"] = _default_config()
        status["config_error"] = "adapter-config.json が無い（既定を使う。外部 CLI 監査は許可されない）"
    except (ValueError, OSError) as exc:
        status["config_error"] = str(exc)[:200]
    try:
        state = frontier.load_frontier(topic)
    except FileNotFoundError:
        return status
    unfinished, finished = _classify_expired(topic, state, now_dt)
    live = sum(1 for n in state["nodes"].values()
               if n.get("lease") and frontier.parse_timestamp(n["lease"]["expires_at"]) > now_dt)
    status["leases"] = {"live": live, "expired_unfinished": len(unfinished), "expired_finished": len(finished)}
    attempts = jobs.list_committed_attempts(topic, statuses=jobs.VALID_STATUSES)
    status["attempts"] = {s: sum(a["meta"]["status"] == s for a in attempts) for s in jobs.VALID_STATUSES}
    return status


# ---------------------------------------------------------------------------
# C. 明示許可つきの異系統 CLI 監査
# ---------------------------------------------------------------------------

def _problem(code: str, message: str) -> dict:
    return {"code": code, "message": message}


def _rejected(problems: list[dict]) -> dict:
    return {"status": "rejected", "errors": problems}


def _opt_in_required(detail: str | None = None) -> dict:
    result = {"status": "opt_in_required", "reason": OPT_IN_REASON}
    if detail:
        result["detail"] = detail
    return result


def _trusted_binary(command0: str, name: str) -> bool:
    """パス付きで書かれた実行ファイルが、信頼できる実体か。

    PATH で名前から引いた実体（shutil.which）か、この Python 自身（sys.executable）の実体と、symlink を
    解決した先が同じときだけ信頼する。/tmp/evil/claude のように、名前だけ許可の一覧に合わせた偽物は通さない。
    """
    real = os.path.realpath(command0)
    trusted = {os.path.realpath(sys.executable)}
    found = shutil.which(name)
    if found:
        trusted.add(os.path.realpath(found))
    return real in trusted


def _audit_command_problems(config: dict) -> list[dict]:
    """外部 CLI の呼び出しの形を検査する。実行ファイル名（パスの末尾）が許可の一覧に無ければ断り、
    パス付きなら、その実体が PATH 上の同名の実行ファイル（か、この Python）であることも確認する。"""
    try:
        command = _validated_command(config["external_audit_command"])
    except ValueError as exc:
        return [_problem("command_invalid", str(exc))]
    name = _basename(command[0])
    if name not in config["external_audit_allowed_bins"]:
        return [_problem("binary_not_allowed", "external_audit_command の実行ファイルが external_audit_allowed_bins に無い")]
    if name != command[0] and not _trusted_binary(command[0], name):
        return [_problem("binary_path_untrusted", "external_audit_command のパスが、PATH 上の同名の実行ファイルと一致しない")]
    return []


def _default_cli_runner(command: list[str], payload: bytes, timeout_seconds: int) -> str:
    return _checked_stdout(run_bounded(command, payload, timeout_seconds=timeout_seconds), "外部 CLI")


def _public_payload(pack_result: dict) -> bytes:
    """外部へ渡す本文。audit.create_audit_pack の返り値から status を除いた、公開の audit-pack.json の中身だけ。

    audit-pack-secret.json（植えた誤りの照合用ハッシュ）は、読みも渡しもしない。
    """
    public = {k: v for k, v in pack_result.items() if k != "status"}
    return json.dumps(public, ensure_ascii=False, sort_keys=True).encode("utf-8")


def _parse_response(raw: bytes | str) -> dict:
    text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    parsed = _strict_loads(text.strip())
    if not isinstance(parsed, dict):
        raise ValueError("返答は JSON のオブジェクト")
    return parsed


def run_external_audit(topic: Path, *, article_path: Path | None = None, cli_runner: CliRunner | None = None,
                       nonce: str | None = None, now: datetime | str | None = None) -> dict:
    """許可された外部 CLI に監査パックの公開部分を渡し、返答を audit.verify_audit_response で検証する。

    許可の関門（先に全部通ったときだけ外へ出る）: adapter-config.json があり、読めて、
    allow_external_cli_audit が true で、コマンドの実行ファイル名が許可の一覧にある。
    どこで落ちても、プロセスは1つも起動せず、1バイトも送らない。
    返答の assurance_tier は adapter に固定する（外部 CLI が human と名乗っても採らない）。
    """
    try:
        config = load_adapter_config(topic)
    except FileNotFoundError:
        return _opt_in_required()
    except (ValueError, OSError) as exc:
        return _opt_in_required(f"設定を読めない: {str(exc)[:160]}")
    if config["allow_external_cli_audit"] is not True:
        return _opt_in_required()
    problems = _audit_command_problems(config)
    if problems:
        return _rejected(problems)
    pack = audit.create_audit_pack(topic, article_path=article_path, nonce=nonce, now=now)
    if pack.get("status") != "created":
        return pack
    return _exchange_and_verify(topic, config, pack, article_path, cli_runner or _default_cli_runner, now)


def _exchange_and_verify(topic: Path, config: dict, pack: dict, article_path: Path | None,
                         cli_runner: CliRunner, now: datetime | str | None) -> dict:
    """外部 CLI へ公開パックを渡し、返答を検証する。呼び出しの失敗は、受領証を作らず failed で返す。"""
    try:
        raw = cli_runner(list(config["external_audit_command"]), _public_payload(pack),
                         config["audit_timeout_seconds"])
        response = _parse_response(raw)
    except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
        return {"status": "failed", "reason": f"{type(exc).__name__}: {str(exc)[:200]}"}
    response["assurance_tier"] = "adapter"
    result = audit.verify_audit_response(topic, response, article_path=article_path, now=now)
    return {**result, "assurance_tier": "adapter", "external_command": _basename(config["external_audit_command"][0])}


# ---------------------------------------------------------------------------
# コマンドライン
# ---------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="imozuru の Adapter 層（並列の貸出・回収・異系統 CLI 監査）",
                                     allow_abbrev=False)
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init-config", help="adapter-config.json を書く（外部送信は既定で閉じる）", allow_abbrev=False)
    init.add_argument("topic", type=Path)
    init.add_argument("--overwrite", action="store_true")
    init.add_argument("--max-parallel", type=int, dest="max_parallel")
    init.add_argument("--lease-seconds", type=int, dest="lease_seconds")
    init.add_argument("--worker-timeout", type=int, dest="worker_timeout_seconds")
    init.add_argument("--audit-timeout", type=int, dest="audit_timeout_seconds")
    init.add_argument("--allow-external-cli-audit", action="store_true", dest="allow_external_cli_audit")
    init.add_argument("--audit-command-json", dest="audit_command_json", help="外部 CLI の argv を JSON の配列で")
    init.add_argument("--allowed-bin", action="append", dest="allowed_bins", help="許可する実行ファイル名（複数可）")
    disp = sub.add_parser("dispatch", help="枝を並列のワーカーに配る（標準入力に依頼の JSON を渡す外部コマンド）",
                          allow_abbrev=False)
    disp.add_argument("topic", type=Path)
    disp.add_argument("--worker-cmd-json", required=True, dest="worker_cmd_json",
                      help="ワーカーの argv を JSON の配列で（依頼を stdin の JSON で受け、返答の JSONL を stdout へ）")
    disp.add_argument("--max-parallel", type=int, dest="max_parallel")
    disp.add_argument("--lease-seconds", type=int, dest="lease_seconds")
    disp.add_argument("--today", help="依頼日 YYYY-MM-DD（省くと今日）")
    disp.add_argument("--now")
    for name, help_text in (("status", "設定と貸出・確定の件数を見る"), ("resume", "期限切れの貸出を戻す")):
        cmd = sub.add_parser(name, help=help_text, allow_abbrev=False)
        cmd.add_argument("topic", type=Path)
        cmd.add_argument("--now")
        cmd.add_argument("--json", action="store_true")
    ext = sub.add_parser("audit-external", help="許可された外部 CLI に監査させる", allow_abbrev=False)
    ext.add_argument("topic", type=Path)
    ext.add_argument("--article", type=Path)
    ext.add_argument("--nonce")
    ext.add_argument("--now")
    return parser


def _init_fields(args: argparse.Namespace) -> dict:
    fields = {k: getattr(args, k) for k in ("max_parallel", "lease_seconds", "worker_timeout_seconds",
                                            "audit_timeout_seconds") if getattr(args, k) is not None}
    if args.allow_external_cli_audit:
        fields["allow_external_cli_audit"] = True
    if args.audit_command_json is not None:
        fields["external_audit_command"] = _strict_loads(args.audit_command_json)
    if args.allowed_bins:
        fields["external_audit_allowed_bins"] = args.allowed_bins
    return fields


def _print_json(payload: object) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _audit_exit_code(status: str) -> int:
    if status == "verified":
        return 0
    return EXIT_REJECTED if status in ("opt_in_required", "rejected") else 1


def _dispatch_from_args(args: argparse.Namespace) -> dict:
    """dispatch サブコマンドの本体。ワーカーの argv は設定のタイムアウトで、シェルを通さず走らせる。"""
    command = _strict_loads(args.worker_cmd_json)
    runner = make_subprocess_runner(command, timeout_seconds=_config_or_default(args.topic)["worker_timeout_seconds"])
    return dispatch_batch(args.topic, today=args.today or datetime.now(timezone.utc).date().isoformat(),
                          runner=runner, max_parallel=args.max_parallel, lease_seconds=args.lease_seconds, now=args.now)


def _run(args: argparse.Namespace) -> int:
    if args.command == "init-config":
        _print_json(init_adapter_config(args.topic, overwrite=args.overwrite, **_init_fields(args)))
        return 0
    if args.command == "dispatch":
        _print_json(_dispatch_from_args(args))
        return 0
    if args.command == "status":
        _print_json(adapter_status(args.topic, now=args.now))
        return 0
    if args.command == "resume":
        _print_json(resume_expired_leases(args.topic, now=args.now))
        return 0
    result = run_external_audit(args.topic, article_path=args.article, nonce=args.nonce, now=args.now)
    _print_json(result)
    return _audit_exit_code(result["status"])


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    try:
        return _run(args)
    except (ValueError, OSError) as exc:
        print(f"失敗: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    _core.ensure_utf8_stdio()
    sys.exit(main())
