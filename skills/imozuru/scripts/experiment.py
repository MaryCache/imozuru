#!/usr/bin/env python3
"""実験ノード（kind: "X"）を 3 段階の隔離（T0・T1・T2）で実行し、台帳の隣に不変の ID で残す（v4 の W5）。

実験の出力は「計算した結果」であって、独立した出典ではない。そのため、すべての記録に
counts_as_independent_origin=False を刻み、独立系統の数へ算入しない。

    T0（run_t0）… コードを実行しない。ledger.evaluate_spec の安全な式の評価だけで、承認なしにいつでも使える
    T1（run_t1）… トピックごとのユーザー承認のあとで、別プロセス（python -I・空の環境変数・一時の空フォルダ・
                  時間と出力の上限）で動かす。事故防止であって、セキュリティ境界ではない
    T2（run_t2）… OS／VM の隔離を、アダプタが検証して強制できたときだけ。できなければ capability_unavailable で
                  終え、T1 へ黙って格下げしない

コードの中の数は、検証済みの引用か許可定数から来たものに限る（validate_t1_code の数値リテラル参照ゲート）。
ドメインの数を直接書いて「実験した」ことにする数値洗浄を、構文木の段階で止めるため。T1 と T2 は同じゲートを通す。

    <topic>/ledger/experiments.jsonl         … 実験の記録 X<n>（成功した実行だけ）
    <topic>/ledger/experiment-approval.json  … T1 のユーザー承認（トピックごと）
    <topic>/ledger/experiments-meta.json     … 使った ID の高水位（末尾の記録を消しても番号を使い回さない）
    experiment.py approve <topic> --by 名前 [--note 備考]
    experiment.py run-t0  <topic> --expr 式 --inputs J [--round-digits N] [--expected 値] [--label 名] [--unit 単位]
    experiment.py run-t1  <topic> (--code 文 | --code-file パス) --inputs J [--timeout 秒]
    experiment.py run-t2  <topic> (--code 文 | --code-file パス) --inputs J   … アダプタ経由だけで成立する
    experiment.py verify  <topic>
終了コードは 0=成功、1=検査に失敗・実行に失敗、2=引数の使い方（argparse）、3=T1 の承認が無い、4=T2 の隔離が無い。
inputs は {"x":{"fid":"F1","number":"2.5","unit":"GiB"}} の JSON（ledger.add_derived と同じ形）。
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _core  # noqa: E402
import ledger  # noqa: E402

SCHEMA_VERSION = 1
EXPERIMENTS_FILE = ledger.EXPERIMENTS_FILE
APPROVAL_FILE = "experiment-approval.json"
META_FILE = ledger.EXPERIMENTS_META_FILE
ISOLATION_TIERS = ("T0", "T1", "T2")

T1_ALLOWED_IMPORTS = frozenset({"math", "statistics", "fractions", "decimal", "json", "csv", "re",
                                "collections", "itertools", "functools", "datetime"})
T1_FORBIDDEN_CALLS = frozenset({"open", "exec", "eval", "compile", "__import__", "getattr", "setattr", "delattr",
                                "globals", "locals", "vars", "breakpoint", "input", "memoryview", "type", "object"})
# 許可したモジュールが内側で再公開している危険なモジュール（collections の _sys・functools の operator など）。
# import の名前・別名・from の取り込み名・属性のどれに出ても断る（子のラッパーの guarded_import も同じ表を使う）
T1_DANGEROUS_MODULES = frozenset({"sys", "os", "codecs", "operator", "builtins", "importlib", "subprocess", "io",
                                  "pathlib", "ctypes", "inspect", "shutil", "socket", "urllib", "http", "signal",
                                  "threading", "multiprocessing", "tempfile", "gc", "types", "weakref"})
# 許可したモジュールが内側で持っている別モジュール（statistics.sys など）や、フレーム・属性の抽出・書式の評価へ抜ける道を断つ。
# 先頭が _ の属性は名前によらず visit_Attribute が断る
T1_FORBIDDEN_ATTRS = frozenset({"modules", "system", "popen", "gi_frame", "gi_code", "f_globals", "f_locals",
                                "f_back", "f_builtins", "tb_frame", "cr_frame", "ag_frame", "attrgetter",
                                "methodcaller", "open", "format", "format_map", "globals", "locals", "vars",
                                "getattr", "setattr", "delattr", "eval", "exec", "compile", "breakpoint", "type",
                                "mro", "subclasses"}) | T1_DANGEROUS_MODULES
# 添字・符号・直前直後の比較のためだけの整数。ドメインの数は検証済みの inputs か定数から入れる
T1_STRUCTURAL_INTS = frozenset({-1, 0, 1, 2})

DEFAULT_TIMEOUT_SECONDS = 10
MAX_TIMEOUT_SECONDS = 30
MAX_OUTPUT_BYTES = 65536
MAX_CODE_BYTES = 32768
MAX_INPUTS = 32
MEMORY_LIMIT_BYTES = 1024 * 1024 * 1024
# 子のプロセスは、ファイルへ 1 バイトも書かせない（書く道を OS 側でも塞ぐ。結果は stdout のパイプで返すため支障はない）
FILE_LIMIT_BYTES = 0
APPROVER_MAX_CHARS = 120
NOTE_MAX_CHARS = 500
UNIT_MAX_CHARS = 16

T2_REQUIRED_CAPABILITIES = ("network_disabled", "read_only_root", "no_credentials", "process_tree_kill")

# 段階ごとの (security_boundary, 開示文)。記録にも検査にも同じ表を使い、文面が食い違わないようにする
TIER_STAMPS: dict[str, tuple[bool, str]] = {
    "T0": (False, "コード実行なし（安全式評価のみ・独立系統数へ算入しない）"),
    "T1": (False, "事故防止実行でありセキュリティ境界ではない（ユーザー承認済み・独立系統数へ算入しない）"),
    "T2": (True, "OS/VM隔離を強制（再現条件・隔離方式を保存・独立系統数へ算入しない）"),
}

_EXPERIMENT_ID = re.compile(r"X[1-9][0-9]*")
# 英字の直後でない数字を含む文字列（"42.5"・"2026-01-01"・"_4_2"・"a_4_2"）は、数を文字列で持ち込む抜け道になる。
# 下線の直後の数字も数として読む（x1 のような識別子は通すが、x_1・label_2 は通さない）
_NUMERIC_TEXT = re.compile(r"(?<![A-Za-z])\d")
# 数へ読み替える関数。文字列リテラルやその切り出しを渡すと、検査に見えない数を作れる（int("x42"[1:])）
_NUMBER_PARSERS = frozenset({"int", "float", "Decimal", "Fraction", "complex"})
# 構造整数だけの算術で作る数の、桁と指数の上限（巨大な累乗で検査自体を止めさせない）
_FOLD_MAX_BITS = 64

SandboxRunner = Callable[[dict], dict]


# ---------------------------------------------------------------------------
# 1. 台帳フォルダの入出力（audit.py も同じ口を使う）
# ---------------------------------------------------------------------------

def ledger_file(topic: Path, name: str, *, create_dir: bool = False) -> Path:
    """<topic>/ledger/<name> の実体。ledger/ の外へ出る道・symlink・通常でないファイルは断る。"""
    path = ledger.ledger_dir(topic, create=create_dir) / name
    if path.is_symlink():
        raise ValueError(f"{name} が symlink")
    if path.exists() and not path.is_file():
        raise ValueError(f"{name} が通常のファイルでない")
    return path


def read_ledger_text(topic: Path, name: str) -> str | None:
    """台帳フォルダのファイルを UTF-8 で読む。無ければ None。"""
    data = ledger.read_ledger_bytes(topic, name)
    if data is None:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{name} が UTF-8 でない: {exc}") from exc


def read_json_object(topic: Path, name: str) -> dict | None:
    """台帳フォルダの JSON オブジェクトを読む。無ければ None。キー重複・NaN・オブジェクト以外は断る。"""
    text = read_ledger_text(topic, name)
    if text is None:
        return None
    value = ledger.strict_json_loads(text)
    if not isinstance(value, dict):
        raise ValueError(f"{name} が JSON のオブジェクトでない")
    return value


def write_json_object(topic: Path, name: str, obj: dict) -> None:
    """台帳フォルダへ JSON を原子的に書く（ledger/ が無ければ作る）。"""
    _core.atomic_write_json(ledger_file(topic, name, create_dir=True), obj)


def read_jsonl_records(topic: Path, name: str) -> list[dict]:
    """台帳フォルダの JSONL を読む。1 行でも壊れていれば、行番号つきで断る（正本は黙って捨てない）。"""
    text = read_ledger_text(topic, name)
    if text is None:
        return []
    records: list[dict] = []
    for number, line in enumerate(text.split("\n"), start=1):
        if not line.strip():
            continue
        try:
            record = ledger.strict_json_loads(line)
        except ValueError as exc:
            raise ValueError(f"{name} {number} 行目: {exc}") from exc
        if not isinstance(record, dict):
            raise ValueError(f"{name} {number} 行目: JSON のオブジェクトでない")
        records.append(record)
    return records


def write_jsonl_records(topic: Path, name: str, records: list[dict]) -> None:
    """台帳フォルダへ JSONL を原子的に書く。"""
    body = "".join(json.dumps(r, ensure_ascii=False, allow_nan=False) + "\n" for r in records)
    _core.atomic_write_text(ledger_file(topic, name, create_dir=True), body)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def canonical_json(value: object) -> str:
    """ハッシュに使う正規形（キー順固定・区切り最小・ASCII）。同じ内容なら同じ文字列になる。"""
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False)


# ---------------------------------------------------------------------------
# 2. 数値リテラル参照ゲート（validate_t1_code）
# ---------------------------------------------------------------------------

class _T1Gate(ast.NodeVisitor):
    """構文木を歩いて、T1・T2 のコードが守る決まりの違反を集める。

    ここは事故を防ぐ網であり、悪意のあるコードを止める境界ではない。len("abcdefg") のように、
    数値リテラルを使わずに数を作る道は残る。止めたいのは、うっかりと、数を直書きして検証を飾ることである。
    """

    def __init__(self) -> None:
        self.problems: list[str] = []
        self.inputs_used = False

    def _bad(self, node: ast.AST, message: str) -> None:
        self.problems.append(f"{getattr(node, 'lineno', '?')} 行目: {message}")

    def _check_module(self, node: ast.AST, name: str) -> None:
        parts = name.split(".")
        if parts[0] not in T1_ALLOWED_IMPORTS:
            self._bad(node, f"import できるのは {sorted(T1_ALLOWED_IMPORTS)} だけ（{name}）")
        elif any(_hidden_name(part) for part in parts):
            self._bad(node, f"{name} は import できない（内部の名前・危険なモジュールの再公開）")

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self._check_module(node, alias.name)
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.level:
            self._bad(node, "相対 import は使えない")
        elif node.module is None:
            self._bad(node, "import 元が読めない")
        else:
            self._check_module(node, node.module)
        if any(alias.name == "*" for alias in node.names):
            self._bad(node, "import * は使えない")
        self.generic_visit(node)

    def visit_alias(self, node: ast.alias) -> None:
        """取り込む名前と別名。先頭が _ の名前（_sys）と危険なモジュールの再公開（codecs・operator）を断つ。"""
        for name in (node.name, node.asname):
            if name and name != "*" and any(_hidden_name(part) for part in name.split(".")):
                self._bad(node, f"{name} は取り込めない（先頭が _ の名前・危険なモジュールの再公開）")

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._bad(node, "class は使えない（型の細工で禁止名を迂回できるため）")

    def visit_Name(self, node: ast.Name) -> None:
        if node.id == "INPUTS":
            self.inputs_used = True
        if node.id in T1_FORBIDDEN_CALLS:
            self._bad(node, f"{node.id} は使えない（呼び出さなくても、別名に取るだけで抜け道になる）")
        elif _is_dunder(node.id):
            self._bad(node, f"{node.id} は使えない（__ で囲んだ名前）")

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr.startswith("_") or _is_dunder(node.attr) or node.attr in T1_FORBIDDEN_ATTRS:
            self._bad(node, f".{node.attr} は使えない（内部の名前やモジュール・フレームへ抜ける道）")
        self.generic_visit(node)

    def visit_MatchClass(self, node: ast.MatchClass) -> None:
        """match 文のクラスパターン（case C(_x=...)）は、属性を名前で読む。属性の禁止と同じ基準で断つ。"""
        for attr in node.kwd_attrs:
            if attr.startswith("_") or attr in T1_FORBIDDEN_ATTRS:
                self._bad(node, f"パターンの属性 {attr} は使えない（.{attr} の禁止と同じ）")
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        name = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", None)
        if name in _NUMBER_PARSERS and any(_derives_from_text(arg) for arg in [*node.args, *(k.value for k in node.keywords)]):
            self._bad(node, f"{name}() に文字列リテラル（またはその切り出し）を渡して数を作ることはできない")
        self.generic_visit(node)

    def visit_BinOp(self, node: ast.BinOp) -> None:
        """INPUTS に依存しない、構造整数だけの算術。(2 + 2) * 3 のように、許可した整数の外の値を作れてしまう。"""
        try:
            folded = _fold_structural(node)
        except ZeroDivisionError:
            folded = None  # 0 で割る式は、実行時に失敗するだけで、数を作らない
        except (ValueError, OverflowError):
            self._bad(node, "構造整数だけの算術が大きすぎる・計算できない")
            self.generic_visit(node)
            return
        if folded is None:
            self.generic_visit(node)
            return
        if folded.denominator != 1 or int(folded) not in T1_STRUCTURAL_INTS:
            self._bad(node, f"数値リテラルだけの算術で {folded} を作っている"
                            "（許可した 0・1・-1・2 の外の数は、検証済みの inputs か CONSTANTS から取る）")
        for leaf in ast.walk(node):  # 式全体を 1 件として数えるため、中の BinOp は畳み直さず、リテラルだけを検査する
            if isinstance(leaf, ast.Constant):
                self.visit_Constant(leaf)

    def visit_Constant(self, node: ast.Constant) -> None:
        value = node.value
        if type(value) is bool:
            return
        if isinstance(value, (int, float, complex)):
            # 2.0 in {2} は真になるため、型まで int に限って比べる
            if not (type(value) is int and value in T1_STRUCTURAL_INTS):
                self._bad(node, f"数値リテラル {value!r} は直書きできない"
                                "（検証済みの inputs か CONSTANTS から取る。添字・符号の 0・1・-1・2 だけ可）")
        elif isinstance(value, (str, bytes)):
            text = value if isinstance(value, str) else value.decode("latin-1")
            if _NUMERIC_TEXT.search(text):
                self._bad(node, "数として読める文字列は直書きできない（float('42.5') のような持ち込みを断つ）")
            if "__" in text:
                self._bad(node, "__ を含む文字列は書けない（'{a.__init__}'.format のような、属性名を文字列で渡す道を断つ）")


def _is_dunder(name: str) -> bool:
    return name.startswith("__") or name.endswith("__")


def _hidden_name(name: str) -> bool:
    """先頭が _ の名前か、危険なモジュールの名前。"""
    return name.startswith("_") or name in T1_DANGEROUS_MODULES


def _derives_from_text(node: ast.AST) -> bool:
    """式が、文字列・バイト列のリテラルを土台にしているか（"x42"[1:]・"a4".strip("a")・f"..." など）。

    INPUTS["x"] の添字のキーは土台でない。添字の「対象」・呼び出しのメソッドの「持ち主」・演算の両辺だけを辿る。
    """
    if isinstance(node, ast.Constant):
        return isinstance(node.value, (str, bytes))
    if isinstance(node, ast.JoinedStr):
        return True
    if isinstance(node, (ast.Subscript, ast.Attribute)):
        return _derives_from_text(node.value)
    if isinstance(node, ast.Call):
        return isinstance(node.func, ast.Attribute) and _derives_from_text(node.func.value)
    if isinstance(node, ast.BinOp):
        return _derives_from_text(node.left) or _derives_from_text(node.right)
    return False


_FOLD_BINARY = {
    ast.Add: lambda a, b: a + b, ast.Sub: lambda a, b: a - b, ast.Mult: lambda a, b: a * b,
    ast.Div: lambda a, b: Fraction(a) / Fraction(b),
}
_FOLD_INTEGER_ONLY = {
    ast.FloorDiv: lambda a, b: a // b, ast.Mod: lambda a, b: a % b, ast.LShift: lambda a, b: a << b,
    ast.RShift: lambda a, b: a >> b, ast.BitOr: lambda a, b: a | b, ast.BitAnd: lambda a, b: a & b,
    ast.BitXor: lambda a, b: a ^ b,
}


def _fold_structural(node: ast.AST) -> Fraction | None:
    """整数リテラルと演算だけでできた式の値。名前・呼び出し・添字などを含む式は None。

    巨大な累乗や大きなシフトで検査自体が止まらないよう、桁が _FOLD_MAX_BITS を超えたら ValueError。
    """
    if isinstance(node, ast.Constant):
        return Fraction(node.value) if type(node.value) in (int, bool) else None
    if isinstance(node, ast.UnaryOp) and type(node.op) in (ast.UAdd, ast.USub, ast.Invert):
        inner = _fold_structural(node.operand)
        if inner is None:
            return None
        if isinstance(node.op, ast.Invert):
            return Fraction(~_whole(inner))
        return inner if isinstance(node.op, ast.UAdd) else -inner
    if isinstance(node, ast.BinOp):
        left, right = _fold_structural(node.left), _fold_structural(node.right)
        if left is None or right is None:
            return None
        return _fold_pair(type(node.op), left, right)
    return None


def _whole(value: Fraction) -> int:
    if value.denominator != 1:
        raise ValueError("整数でない値に整数の演算")
    return int(value)


def _fold_pair(op: type, left: Fraction, right: Fraction) -> Fraction:
    if op in _FOLD_BINARY:
        result = _FOLD_BINARY[op](left, right)
    elif op is ast.Pow:
        exponent = _whole(right)
        if abs(exponent) > _FOLD_MAX_BITS or abs(left.numerator).bit_length() * abs(exponent) > _FOLD_MAX_BITS:
            raise ValueError("累乗が大きすぎる")
        result = left ** exponent
    elif op in _FOLD_INTEGER_ONLY:
        if op in (ast.LShift, ast.RShift) and not 0 <= _whole(right) <= _FOLD_MAX_BITS:
            raise ValueError("シフトが大きすぎる")
        result = Fraction(_FOLD_INTEGER_ONLY[op](_whole(left), _whole(right)))
    else:
        raise ValueError("対応しない演算")
    if abs(result.numerator).bit_length() > _FOLD_MAX_BITS or result.denominator.bit_length() > _FOLD_MAX_BITS:
        raise ValueError("結果が大きすぎる")
    return result


def validate_t1_code(source: object) -> list[str]:
    """T1・T2 で動かすコードを構文木で検査する。違反が無ければ空のリスト。

    - import できるのは T1_ALLOWED_IMPORTS だけ（相対 import・import *・先頭が _ の名前・危険な再公開も断る）
    - T1_FORBIDDEN_CALLS の名前は、呼び出しでなくても参照した時点で断る。__ で囲んだ名前・先頭が _ の属性も断る
    - 数値リテラルは、添字・符号のための整数 0・1・-1・2 だけ通す。ドメインの数は検証済みの inputs
      （INPUTS["x"]）か許可定数（CONSTANTS["GIB"]）から取る
    - 数へ読み替える関数（int・float・Decimal）に文字列を渡す道と、整数だけの算術で別の数を作る道を断つ
    - INPUTS を 1 回も参照しないコードは、検証済みの数に依らない計算のため断る
    """
    if not isinstance(source, str) or not source.strip():
        return ["コードが空"]
    if len(source.encode("utf-8")) > MAX_CODE_BYTES:
        return [f"コードが大きすぎる（{MAX_CODE_BYTES} バイトまで）"]
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:
        return [f"コードを読めない: {exc}"]
    gate = _T1Gate()
    gate.visit(tree)
    if not gate.inputs_used:
        gate.problems.append("INPUTS を 1 回も参照していない（検証済みの事実の数から計算する）")
    return gate.problems


# ---------------------------------------------------------------------------
# 3. 入力の検証と、記録の組み立て
# ---------------------------------------------------------------------------

def resolve_inputs(topic: Path, inputs: object) -> tuple[dict[str, str], list[str]]:
    """inputs を活きた事実の抜き書きと照合し、({名前: 数の文字列}, 問題) を返す。

    入力 1 件ごとに ledger.evaluate_spec を通すため、数が抜き書きに無い・事実が墓標・単位の取り違えは
    派生式と同じ基準で断る。
    """
    if not isinstance(inputs, dict) or not inputs:
        return {}, ["inputs が空（検証済みの事実の数を 1 つ以上渡す）"]
    if len(inputs) > MAX_INPUTS:
        return {}, [f"inputs は {MAX_INPUTS} 件まで"]
    facts = ledger.active_facts(topic)
    values: dict[str, str] = {}
    problems: list[str] = []
    for name, item in inputs.items():
        _, exact, bad = ledger.evaluate_spec({"expr": name, "inputs": {name: item}}, facts)
        problems += bad
        if exact is not None and not bad:
            values[name] = exact
    return values, problems


def constants_payload() -> dict[str, int]:
    """ラッパーへ渡す許可定数。ALLOWED_CONSTANTS は全部整数のため、JSON にそのまま載せられる。"""
    return {name: int(value) for name, value in ledger.ALLOWED_CONSTANTS.items()}


def _id_numbers(records: list[dict]) -> list[int]:
    return [int(r["id"][1:]) for r in records if isinstance(r.get("id"), str) and _EXPERIMENT_ID.fullmatch(r["id"])]


def _high_water(topic: Path) -> int:
    """使った ID の最大の番号。台帳の meta.json とは別のファイルに置く。このファイルも監査の束に含まれる（ledger.ledger_hashes）。"""
    meta = read_json_object(topic, META_FILE) or {}
    value = meta.get("high_water", 0)
    return value if type(value) is int and value >= 0 else 0


def _record(topic: Path, tier: str, now: datetime | str | None, **fields: object) -> dict:
    """実験の記録を作って保存する。独立した出典として数えないフラグと、段階の刻印はここで必ず付ける。

    「読む→番号を決める→書く」を台帳と同じ排他ロックの下で行い、並列の実行で X<n> が重複したり、記録が消えたりしない。
    """
    boundary, disclosure = TIER_STAMPS[tier]
    with ledger.ledger_lock(topic, create=True):
        records = read_jsonl_records(topic, EXPERIMENTS_FILE)
        number = max(_high_water(topic), *_id_numbers(records), 0) + 1
        record = {"schema_version": SCHEMA_VERSION, "id": f"X{number}", "kind": "X", "tier": tier,
                  "created_at": ledger.now_text(now), "counts_as_independent_origin": False,
                  "security_boundary": boundary, "isolation_disclosure": disclosure, **fields}
        # 高水位を先に保存する。途中で落ちても、使った番号は戻らない
        write_json_object(topic, META_FILE, {"schema_version": SCHEMA_VERSION, "high_water": number})
        write_jsonl_records(topic, EXPERIMENTS_FILE, [*records, record])
    return record


def _checked_timeout(timeout: object) -> float:
    if type(timeout) not in (int, float) or not 0 < timeout <= MAX_TIMEOUT_SECONDS:
        raise ValueError(f"timeout は 0 より大きく {MAX_TIMEOUT_SECONDS} 秒以下の数")
    return float(timeout)


def _result_size_problem(result: object) -> str | None:
    """結果が JSON にでき、上限に収まるか。"""
    try:
        text = json.dumps(result, ensure_ascii=True, allow_nan=False, default=str)
    except (TypeError, ValueError) as exc:
        return f"結果を JSON にできない: {exc}"
    if len(text) > MAX_OUTPUT_BYTES:
        return f"結果が {MAX_OUTPUT_BYTES} バイトを超える"
    return None


def _prepare_run(topic: Path, code: object, inputs: object) -> tuple[dict[str, str], list[str]]:
    """T1・T2 に共通の前段。コードのゲートと、inputs の照合をまとめる。"""
    problems = validate_t1_code(code)
    values, bad = resolve_inputs(topic, inputs)
    return values, [*problems, *bad]


# ---------------------------------------------------------------------------
# 4. T0（コードを実行しない安全式評価）
# ---------------------------------------------------------------------------

def run_t0(topic: Path, *, expr: str, inputs: dict, round_digits: int | None = None, expected: object = None,
           label: str = "", unit: str = "", now: datetime | str | None = None) -> dict:
    """型つきの式を ledger.evaluate_spec で評価して記録する。コードは実行しないため、承認は不要。

    unit は、結果の単位（GB・% など）。宣言すると、原稿はその単位の数としてだけ、この結果を根拠にできる。
    """
    if not isinstance(unit, str) or len(unit) > UNIT_MAX_CHARS:
        raise ValueError(f"unit は {UNIT_MAX_CHARS} 字までの文字列")
    spec = {"expr": expr.strip() if isinstance(expr, str) else expr, "inputs": inputs,
            "round_digits": round_digits, "expected": expected}
    computed, exact, problems = ledger.evaluate_spec(spec, ledger.active_facts(topic))
    if problems or computed is None:
        return {"status": "invalid", "tier": "T0", "problems": problems or ["式を評価できない"]}
    record = _record(topic, "T0", now, label=str(label), unit=unit.strip(), expr=spec["expr"], inputs=inputs,
                     round_digits=round_digits, expected=expected, computed=computed, exact=exact,
                     result=computed)
    return {"status": "ok", "tier": "T0", "record": record}


# ---------------------------------------------------------------------------
# 5. T1 の承認
# ---------------------------------------------------------------------------

def approve_t1(topic: Path, *, approved_by: str, note: str = "", now: datetime | str | None = None) -> dict:
    """このトピックで T1（制限つきのコード実行）を使うことへの、ユーザーの承認を保存する。

    approved_by は、承認した人が自分で名乗る名前。Core は本人確認をしない（記録を残すだけ）。
    """
    if not isinstance(approved_by, str) or not approved_by.strip() or len(approved_by) > APPROVER_MAX_CHARS:
        raise ValueError(f"approved_by は 1〜{APPROVER_MAX_CHARS} 字の名前")
    if not isinstance(note, str) or len(note) > NOTE_MAX_CHARS:
        raise ValueError(f"note は {NOTE_MAX_CHARS} 字までの文字列")
    ledger.load_meta(topic)
    approval = {"schema_version": SCHEMA_VERSION, "scope": "T1", "approved": True,
                "approved_by": approved_by.strip(), "note": note, "approved_at": ledger.now_text(now)}
    write_json_object(topic, APPROVAL_FILE, approval)
    return approval


def load_t1_approval(topic: Path) -> dict | None:
    """有効な承認だけを返す。無い・壊れている・scope や approved が違うときは None（承認なしとして扱う）。"""
    try:
        approval = read_json_object(topic, APPROVAL_FILE)
    except (ValueError, OSError):
        return None
    if (approval is None or approval.get("scope") != "T1" or approval.get("approved") is not True
            or not isinstance(approval.get("approved_by"), str) or not approval["approved_by"].strip()):
        return None
    return approval


# ---------------------------------------------------------------------------
# 6. T1 の子プロセス
# ---------------------------------------------------------------------------

# 子の中で動くラッパー。信頼するのはこの文面だけで、利用者のコードは JSON で stdin から受ける。
# 組み込み関数を許可したものだけに絞り、import も許可リストの中だけに通す（構文木の検査が落とした抜けの二重の網）。
_WRAPPER = r'''
import builtins, json, sys
from decimal import Decimal

ALLOWED_IMPORTS = frozenset(__ALLOWED__)
DANGEROUS_MODULES = frozenset(__DANGEROUS__)
SAFE_NAMES = ("abs", "all", "any", "bool", "dict", "divmod", "enumerate", "filter", "float", "frozenset", "int",
              "isinstance", "len", "list", "map", "max", "min", "pow", "range", "reversed", "round", "set",
              "sorted", "str", "sum", "tuple", "zip", "Exception", "ValueError", "TypeError", "KeyError",
              "IndexError", "ArithmeticError", "ZeroDivisionError")
MAX_OUTPUT = __MAX_OUTPUT__


def emit(payload):
    sys.stdout.buffer.write(json.dumps(payload, ensure_ascii=True, allow_nan=False).encode("ascii"))
    sys.stdout.buffer.flush()


def set_limits(cpu_seconds, memory, file_size):
    """OS の資源制限を掛け、{名前: 掛けられたか} を返す（resource が無い Windows などは全部 False）。"""
    applied = {"RLIMIT_CPU": False, "RLIMIT_AS": False, "RLIMIT_FSIZE": False}
    try:
        import resource
    except ImportError:
        return applied
    for name, value in (("RLIMIT_CPU", cpu_seconds), ("RLIMIT_AS", memory), ("RLIMIT_FSIZE", file_size)):
        try:
            resource.setrlimit(getattr(resource, name), (value, value))
            applied[name] = True
        except (ValueError, OSError, AttributeError):
            pass
    return applied


def guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
    if level != 0 or name.split(".")[0] not in ALLOWED_IMPORTS:
        raise ImportError("import が許可されていない: " + name)
    for item in fromlist or ():
        text = str(item)
        if text.startswith("_") or text in DANGEROUS_MODULES:
            raise ImportError("取り込めない名前: " + text)
    return builtins.__import__(name, globals, locals, fromlist, level)


def main():
    request = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    rlimits = set_limits(request["cpu_seconds"], request["memory_bytes"], request["file_bytes"])
    safe = {name: getattr(builtins, name) for name in SAFE_NAMES}
    safe["__import__"] = guarded_import
    namespace = {"__builtins__": safe, "Decimal": Decimal,
                 "INPUTS": {k: Decimal(v) for k, v in request["inputs"].items()},
                 "CONSTANTS": {k: Decimal(v) for k, v in request["constants"].items()}}
    try:
        exec(compile(request["code"], "<experiment>", "exec"), namespace)
        if "RESULT" not in namespace:
            raise ValueError("RESULT が設定されていない")
        text = json.dumps(namespace["RESULT"], ensure_ascii=True, allow_nan=False, default=str)
        if len(text) > MAX_OUTPUT:
            raise ValueError("RESULT が大きすぎる")
        emit({"ok": True, "result": json.loads(text), "rlimits": rlimits})
    except BaseException as exc:
        emit({"ok": False, "error": (type(exc).__name__ + ": " + str(exc))[:500], "rlimits": rlimits})


main()
'''


def _wrapper_source() -> str:
    return (_WRAPPER.replace("__ALLOWED__", repr(sorted(T1_ALLOWED_IMPORTS)))
            .replace("__DANGEROUS__", repr(sorted(T1_DANGEROUS_MODULES)))
            .replace("__MAX_OUTPUT__", str(MAX_OUTPUT_BYTES)))


def _child_env() -> dict[str, str]:
    """子へ渡す環境変数。秘密や PATH を引き継がない。Windows は起動に SYSTEMROOT が必要なため、それだけ渡す。

    PYTHONHASHSEED は渡すが、-I は PYTHON* の環境変数を無視するため、作用しない。実行の決定性は保証しない。
    """
    env = {"PYTHONHASHSEED": "0"}
    if sys.platform == "win32" and os.environ.get("SYSTEMROOT"):
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    return env


def _kill_group(proc: subprocess.Popen) -> None:
    """子と、子が増やしたプロセスをまとめて止める。別のプロセスグループにしてあるため、親を巻き込まない。"""
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except (ProcessLookupError, PermissionError, OSError):
        pass


class _Capture:
    """子の出力をスレッドで読み、上限を 1 バイトでも超えたら子を止める。巨大な出力でメモリを使い切らせない。"""

    def __init__(self, stream, proc: subprocess.Popen) -> None:
        self.data = bytearray()
        self.overflow = False
        self._stream = stream
        self._proc = proc
        self._thread = threading.Thread(target=self._pump, daemon=True)
        self._thread.start()

    def _pump(self) -> None:
        try:
            while True:
                chunk = self._stream.read(4096)
                if not chunk:
                    return
                self.data += chunk[: MAX_OUTPUT_BYTES + 1 - len(self.data)]
                if len(self.data) > MAX_OUTPUT_BYTES:
                    self.overflow = True
                    _kill_group(self._proc)
                    return
        except (OSError, ValueError):
            return

    def finish(self) -> bytes:
        self._thread.join(timeout=2)
        return bytes(self.data)


def _feed_stdin(stream, payload: bytes) -> None:
    try:
        stream.write(payload)
    except (BrokenPipeError, OSError):
        pass
    finally:
        try:
            stream.close()
        except OSError:
            pass


def _run_child(payload: dict, timeout: float) -> dict:
    """ラッパーを別プロセスで動かし、(exit_code・stdout・stderr・timed_out・overflow) を返す。

    cwd は新しい空の一時フォルダ。start_new_session で別のプロセスグループにし、時間切れや出力超過のときは
    グループごと止める（SEC-10-D3）。
    """
    command = [sys.executable, "-I", "-c", _wrapper_source()]
    with tempfile.TemporaryDirectory(prefix="imozuru-x-") as workdir:
        kwargs: dict = {"start_new_session": True} if os.name == "posix" else {}
        proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                cwd=workdir, env=_child_env(), **kwargs)
        out, err = _Capture(proc.stdout, proc), _Capture(proc.stderr, proc)
        feeder = threading.Thread(target=_feed_stdin, args=(proc.stdin, json.dumps(payload).encode("utf-8")),
                                  daemon=True)
        feeder.start()
        timed_out = False
        try:
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                _kill_group(proc)
                proc.wait()
        finally:
            # 正常に終わった子も、孫のプロセスを残していることがある（出力のパイプを掴んだまま居座る）。
            # 時間切れ・例外・中断のどれでも、最後にグループごと止める
            _kill_group(proc)
        feeder.join(timeout=2)
        stdout, stderr = out.finish(), err.finish()
    return {"exit_code": proc.returncode, "stdout": stdout, "stderr": stderr, "timed_out": timed_out,
            "overflow": out.overflow or err.overflow}


def _child_payload(code: str, values: dict[str, str], timeout: float) -> dict:
    return {"code": code, "inputs": values, "constants": constants_payload(), "cpu_seconds": int(timeout) + 1,
            "memory_bytes": MEMORY_LIMIT_BYTES, "file_bytes": FILE_LIMIT_BYTES}


def _interpret_child(outcome: dict) -> dict:
    """子の終わり方を {status, result|error} にする。"""
    if outcome["timed_out"]:
        return {"status": "timeout", "error": "時間切れで子のプロセスグループを止めた"}
    if outcome["overflow"]:
        return {"status": "output_limit", "error": f"出力が {MAX_OUTPUT_BYTES} バイトを超えたため止めた"}
    try:
        reply = json.loads(outcome["stdout"].decode("ascii"))
    except (ValueError, UnicodeDecodeError):
        reply = None
    if outcome["exit_code"] != 0 or not isinstance(reply, dict) or "ok" not in reply:
        tail = outcome["stderr"].decode("utf-8", errors="replace")[-300:]
        return {"status": "failed", "error": f"子が正常に終わらなかった（終了 {outcome['exit_code']}）: {tail}"}
    if reply["ok"] is not True:
        return {"status": "failed", "error": str(reply.get("error", "不明な失敗"))}
    return {"status": "ok", "result": reply.get("result"), "rlimits_applied": _rlimits_report(reply.get("rlimits"))}


def _rlimits_report(value: object) -> dict[str, bool]:
    """子が申告した資源制限の適用結果。名前と真偽値だけを通し、無い・壊れていれば空（適用を確認できなかった）にする。"""
    if not isinstance(value, dict):
        return {}
    return {name: flag for name, flag in value.items() if isinstance(name, str) and name.startswith("RLIMIT_")
            and isinstance(flag, bool)}


def run_t1(topic: Path, *, code: str, inputs: dict, timeout: float = DEFAULT_TIMEOUT_SECONDS,
           now: datetime | str | None = None) -> dict:
    """承認済みのトピックで、制限つきの別プロセスにコードを動かし、成功した実行だけ記録する。

    コードは RESULT に結果（JSON にできる値）を代入する。承認が無ければ approval_required で何も動かさない。
    """
    limit = _checked_timeout(timeout)
    if load_t1_approval(topic) is None:
        return {"status": "approval_required", "tier": "T1",
                "message": "T1 はトピックごとのユーザー承認が必要（experiment.py approve）"}
    values, problems = _prepare_run(topic, code, inputs)
    if problems:
        return {"status": "invalid", "tier": "T1", "problems": problems}
    reply = _interpret_child(_run_child(_child_payload(code, values, limit), limit))
    if reply["status"] != "ok":
        return {"tier": "T1", **reply}
    record = _record(topic, "T1", now, code=code, code_sha256=sha256_text(code), inputs=inputs,
                     inputs_sha256=sha256_text(canonical_json(inputs)), timeout=limit, result=reply["result"],
                     rlimits_applied=reply["rlimits_applied"])
    return {"status": "ok", "tier": "T1", "record": record}


# ---------------------------------------------------------------------------
# 7. T2（OS／VM 隔離のアダプタ）
# ---------------------------------------------------------------------------

def _capability_report(report: object) -> tuple[dict | None, list[str]]:
    """アダプタの申告から、必須の隔離能力 4 つが全部真かを確認する。(整えた申告, 足りないもの) を返す。"""
    if not isinstance(report, dict):
        return None, list(T2_REQUIRED_CAPABILITIES)
    missing = [name for name in T2_REQUIRED_CAPABILITIES if report.get(name) is not True]
    method = report.get("method")
    if not isinstance(method, str) or not method.strip():
        missing.append("method")
    if missing:
        return None, missing
    return {"method": method.strip(), **{name: True for name in T2_REQUIRED_CAPABILITIES}}, []


def _t2_unavailable(missing: list[str], reason: str) -> dict:
    return {"status": "capability_unavailable", "tier": "T2", "required": list(T2_REQUIRED_CAPABILITIES),
            "missing": missing, "message": reason}


def _probe_sandbox(sandbox_runner: SandboxRunner | None) -> tuple[dict | None, dict | None]:
    """(確認できた隔離の申告, 使えない理由の結果)。どちらか一方だけが入る。"""
    if sandbox_runner is None:
        return None, _t2_unavailable(list(T2_REQUIRED_CAPABILITIES),
                                     "OS/VM 隔離のアダプタが無い。T1 へは格下げしない")
    try:
        caps, missing = _capability_report(sandbox_runner({"action": "capabilities"}))
    except Exception as exc:  # アダプタの不具合も、隔離できなかったことと同じに扱う
        return None, _t2_unavailable(list(T2_REQUIRED_CAPABILITIES), f"アダプタが隔離能力を答えられない: {exc}")
    if caps is None:
        return None, _t2_unavailable(missing, "必須の隔離能力が確認できない")
    return caps, None


def _t2_reply_problem(reply: object, caps: dict) -> str | None:
    """アダプタの実行結果が、確認済みの隔離のもとで成功したものかを確認する。問題があればその文。"""
    if not isinstance(reply, dict) or reply.get("status") != "ok" or "result" not in reply:
        return "アダプタの実行が成功しなかった"
    enforced, missing = _capability_report(reply.get("capabilities"))
    if enforced is None or enforced != caps:
        return f"実行時の隔離が確認と一致しない（足りない: {missing}）"
    return _result_size_problem(reply["result"])


def run_t2(topic: Path, *, code: str, inputs: dict, sandbox_runner: SandboxRunner | None = None,
           timeout: float = DEFAULT_TIMEOUT_SECONDS, now: datetime | str | None = None) -> dict:
    """OS／VM の隔離を確認できたアダプタ経由でだけ実行し、段階を T2 と刻む。

    sandbox_runner は 1 引数の dict を受けて dict を返す関数。{"action": "capabilities"} には
    {"method", "network_disabled", "read_only_root", "no_credentials", "process_tree_kill"} を、
    {"action": "run", ...} には {"status": "ok", "result": ..., "capabilities": 同じ申告} を返す。
    4 つの能力のどれかが真でなければ capability_unavailable で終え、T1 の実行へ格下げしない。
    """
    limit = _checked_timeout(timeout)
    caps, unavailable = _probe_sandbox(sandbox_runner)
    if unavailable is not None:
        return unavailable
    values, problems = _prepare_run(topic, code, inputs)
    if problems:
        return {"status": "invalid", "tier": "T2", "problems": problems}
    request = {"action": "run", "code": code, "inputs": values, "constants": constants_payload(),
               "timeout": limit, "max_output_bytes": MAX_OUTPUT_BYTES}
    try:
        reply = sandbox_runner(request)
    except Exception as exc:
        return {"status": "failed", "tier": "T2", "error": f"アダプタの実行が例外で終わった: {exc}"}
    problem = _t2_reply_problem(reply, caps)
    if problem is not None:
        return {"status": "failed", "tier": "T2", "error": problem}
    reproducibility = {"sandbox_method": caps["method"], "code_sha256": sha256_text(code),
                       "inputs_sha256": sha256_text(canonical_json(inputs)), "capabilities": caps}
    record = _record(topic, "T2", now, code=code, code_sha256=reproducibility["code_sha256"], inputs=inputs,
                     inputs_sha256=reproducibility["inputs_sha256"], timeout=limit, result=reply["result"],
                     reproducibility=reproducibility)
    return {"status": "ok", "tier": "T2", "record": record}


# ---------------------------------------------------------------------------
# 8. 記録の検査
# ---------------------------------------------------------------------------

def _common_problems(record: dict) -> list[str]:
    """段階によらない決まり。独立した出典として数えないフラグ・種別・段階の刻印。"""
    problems = []
    if record.get("kind") != "X":
        problems.append('kind が "X" でない')
    if record.get("counts_as_independent_origin") is not False:
        problems.append("counts_as_independent_origin が False でない（実験の出力は独立系統に算入しない）")
    tier = record.get("tier")
    if tier not in TIER_STAMPS:
        return [*problems, f"tier が {ISOLATION_TIERS} のどれでもない"]
    boundary, disclosure = TIER_STAMPS[tier]
    if record.get("security_boundary") is not boundary:
        problems.append(f"{tier} の security_boundary は {boundary} でなければならない")
    if record.get("isolation_disclosure") != disclosure:
        problems.append(f"{tier} の isolation_disclosure が決まった文面と違う")
    return problems


def _t0_problems(topic: Path, record: dict) -> list[str]:
    """T0 は、式と入力から評価し直して、保存した値と突き合わせる（保存した値は信じない）。"""
    spec = {key: record.get(key) for key in ("expr", "inputs", "round_digits", "expected")}
    computed, _, problems = ledger.evaluate_spec(spec, ledger.active_facts(topic))
    if problems:
        return [f"再評価に失敗: {p}" for p in problems]
    return [] if computed == record.get("computed") else [f"computed {record.get('computed')} が再計算値 {computed} と違う"]


def _code_problems(topic: Path, record: dict) -> list[str]:
    """T1・T2 に共通。保存したコードを再検査し、ハッシュと入力が合うかを確認する。"""
    code = record.get("code")
    problems = [f"コード: {p}" for p in validate_t1_code(code)]
    if isinstance(code, str) and record.get("code_sha256") != sha256_text(code):
        problems.append("code_sha256 がコードと合わない")
    _, bad = resolve_inputs(topic, record.get("inputs"))
    problems += [f"入力: {p}" for p in bad]
    if record.get("inputs_sha256") != sha256_text(canonical_json(record.get("inputs"))):
        problems.append("inputs_sha256 が入力と合わない")
    return problems


def _t1_problems(topic: Path, record: dict) -> list[str]:
    problems = _code_problems(topic, record)
    if load_t1_approval(topic) is None:
        problems.append("T1 のユーザー承認が無い")
    return problems


def _t2_problems(topic: Path, record: dict) -> list[str]:
    problems = _code_problems(topic, record)
    repro = record.get("reproducibility")
    if not isinstance(repro, dict):
        return [*problems, "reproducibility が無い"]
    caps, missing = _capability_report({"method": repro.get("sandbox_method"), **(repro.get("capabilities") or {})})
    if caps is None:
        problems.append(f"隔離能力の記録が足りない: {missing}")
    for key in ("code_sha256", "inputs_sha256"):
        if repro.get(key) != record.get(key):
            problems.append(f"reproducibility.{key} が記録と合わない")
    return problems


_TIER_CHECKS: dict[str, Callable[[Path, dict], list[str]]] = {"T0": _t0_problems, "T1": _t1_problems,
                                                              "T2": _t2_problems}


def _record_problems(topic: Path, record: dict) -> list[str]:
    problems = _common_problems(record)
    tier = record.get("tier")
    if tier in _TIER_CHECKS:
        problems += _TIER_CHECKS[tier](topic, record)
    return problems


def verify_experiments(topic: Path) -> dict:
    """実験の記録をすべて、保存した入力と台帳から最初から検査し直す。

    見るのは、独立した出典として数えないフラグ・段階ごとの刻印・ID の形と重複・T0 の再評価・T1 と T2 のコードの再検査
    （数値リテラル参照ゲート）・入力が今も活きた事実の抜き書きにあるか・T1 の承認。
    """
    errors: list[str] = []
    try:
        records = read_jsonl_records(topic, EXPERIMENTS_FILE)
    except (ValueError, OSError) as exc:
        return {"ok": False, "errors": [str(exc)], "warnings": [], "counts": {t: 0 for t in ISOLATION_TIERS}}
    seen: set[str] = set()
    for record in records:
        identifier = record.get("id")
        if not (isinstance(identifier, str) and _EXPERIMENT_ID.fullmatch(identifier)):
            errors.append(f"{identifier!r}: ID の形が X<n> でない")
        elif identifier in seen:
            errors.append(f"{identifier}: ID が重複している")
        seen.add(str(identifier))
        errors += [f"{identifier}: {p}" for p in _record_problems(topic, record)]
    errors += _high_water_problems(topic, records)
    counts = {tier: sum(1 for r in records if r.get("tier") == tier) for tier in ISOLATION_TIERS}
    return {"ok": not errors, "errors": errors, "warnings": [], "counts": counts, "total": len(records)}


def _high_water_problems(topic: Path, records: list[dict]) -> list[str]:
    """高水位より小さい番号で終わっているときは、末尾の実験の記録が消されている。"""
    try:
        high = _high_water(topic)
    except (ValueError, OSError) as exc:
        return [f"{META_FILE}: {exc}"]
    newest = max(_id_numbers(records), default=0)
    if newest < high:
        return [f"X{high} まで使った番号が記録に無い（実験の記録が消された）"]
    return []


def verified_experiment_ids(topic: Path) -> set[str]:
    """検査を通る実験の ID。open_test の解決の根拠に使える実験だけを返す。"""
    try:
        records = read_jsonl_records(topic, EXPERIMENTS_FILE)
    except (ValueError, OSError):
        return set()
    return {r["id"] for r in records if isinstance(r.get("id"), str) and not _record_problems(topic, r)}


# ---------------------------------------------------------------------------
# 9. コマンドライン
# ---------------------------------------------------------------------------

_EXIT_CODES = {"ok": 0, "approval_required": 3, "capability_unavailable": 4}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="実験ノード（T0・T1・T2）", allow_abbrev=False)
    sub = parser.add_subparsers(dest="command", required=True)

    def command(name: str, text: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=text, allow_abbrev=False)
        p.add_argument("topic", type=Path)
        return p

    p = command("approve", "T1 の実行を、このトピックで承認する")
    p.add_argument("--by", required=True, help="承認した人の名前")
    p.add_argument("--note", default="")
    p = command("run-t0", "コードを実行しない安全式で評価する")
    p.add_argument("--expr", required=True)
    p.add_argument("--inputs", required=True)
    p.add_argument("--round-digits", type=int)
    p.add_argument("--expected")
    p.add_argument("--label", default="", help="実験の名前（記録の label に入る）")
    p.add_argument("--unit", default="", help="結果の単位（GB・%% など。原稿が単位つきの数として根拠にする）")
    for name, text in (("run-t1", "制限つきの別プロセスでコードを動かす"), ("run-t2", "OS/VM 隔離のアダプタ経由で動かす")):
        p = command(name, text)
        group = p.add_mutually_exclusive_group(required=True)
        group.add_argument("--code")
        group.add_argument("--code-file", type=Path)
        p.add_argument("--inputs", required=True)
        p.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS)
    p = command("verify", "実験の記録を検査する")
    p.add_argument("--json", action="store_true", help="結果を JSON で出す（既定で JSON のため互換用）")
    return parser


def _code_from(args: argparse.Namespace) -> str:
    if args.code is not None:
        return args.code
    return Path(args.code_file).read_text(encoding="utf-8")


def _cmd_approve(args: argparse.Namespace) -> dict:
    return {"status": "ok", "approval": approve_t1(args.topic, approved_by=args.by, note=args.note)}


def _cmd_t0(args: argparse.Namespace) -> dict:
    return run_t0(args.topic, expr=args.expr, inputs=ledger.strict_json_loads(args.inputs),
                  round_digits=args.round_digits, expected=args.expected, label=args.label, unit=args.unit)


def _cmd_t1(args: argparse.Namespace) -> dict:
    return run_t1(args.topic, code=_code_from(args), inputs=ledger.strict_json_loads(args.inputs),
                  timeout=args.timeout)


def _cmd_t2(args: argparse.Namespace) -> dict:
    # コマンドラインからは隔離のアダプタを渡せない。アダプタを持つ呼び手が run_t2 を直接呼ぶ
    return run_t2(args.topic, code=_code_from(args), inputs=ledger.strict_json_loads(args.inputs),
                  sandbox_runner=None, timeout=args.timeout)


def _cmd_verify(args: argparse.Namespace) -> dict:
    report = verify_experiments(args.topic)
    return {"status": "ok" if report["ok"] else "invalid", **report}


_HANDLERS = {"approve": _cmd_approve, "run-t0": _cmd_t0, "run-t1": _cmd_t1, "run-t2": _cmd_t2,
             "verify": _cmd_verify}


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    try:
        result = _HANDLERS[args.command](args)
    except (ValueError, OSError) as exc:
        print(f"失敗: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return _EXIT_CODES.get(result.get("status"), 1)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
