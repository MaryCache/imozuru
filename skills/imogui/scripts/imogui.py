#!/usr/bin/env python3
"""imogui: 調べ終えた内容の「統合」（synthesis.json）を機械で検査し、読み物（insight.md / insight.html）に組む。

imozuru が原文を集めるのに対し、imogui は集めた原文の「点」を「線（価値）」に変える側を受け持つ。
統合の中身（主張・理論・前提・対立説明）を書くのはエージェントで、このスクリプトは書かれた内容が
「原文どおりか」「出典系統が足りているか」「論の抜けや内部の言葉の漏れが無いか」だけを決定論で確かめる。
言い換えや創作が紛れ込んだ読み物を出さないため、1つでも検査に落ちたら何も書かずに止まる。

使い方:
    imogui.py init  <topic_dir> [--synthesis PATH] [--force]   … 最小の骨組みを書く
    imogui.py check <topic_dir> [--synthesis PATH] [--sources DIR] [--strict] [--json]
    imogui.py build <topic_dir> [--synthesis PATH] [--sources DIR] [--strict] [--json]

終了コード: 0=PASS / 1=検証 FAIL（--strict では警告も FAIL）/ 2=引数・ファイル・JSON 破損・境界違反などの実行エラー。
--json を付けても同じ。標準ライブラリだけで動き、imozuru 側のスクリプトを import しない
（skills/imogui/ だけをコピーしても動かすため）。

synthesis.json の形（init が同じ骨組みを書く）:
    {"schema_version": 1, "title", "question", "profile": "light|standard|deep", "date": "YYYY-MM-DD", "period",
     "allowed_terms"?: ["F1"]  … 本文に意図して使う語（実在する ID と偶然重なる F1・S3・M1 など）を、内部の言葉の漏れから外す,
     "thesis": {"statement", "core_mechanism"},
     "naive_questions": [{"id"?: "Q0-1", "question", "answer"?}  または 文字列],
     "frameworks": [{"id": "M1", "name", "summary"?,
                     "predictions": [{"pid": "M1.p1", "statement",
                                      "registered": "before_facts|after_facts",
                                      "verdict": "supported|contradicted|inconclusive|pending", "fact_ids"?: ["F1"]}]}],
     "facts": [{"id": "F1", "claim", "value"?, "source_type": "一次|実証|二次|三次|不明",
                "origin": "出典（URL・arxiv:ID・名前）。空か「不明」は不明の1系統", "url"?: "http(s) のリンク",
                "quote": {"file": "sources/ からの相対", "line": 1, "end"?: 1, "text"}}],
     "insights": [{"id": "I1", "level": "observation|mechanism|principle", "statement",
                   "status": "draft|partial|confirmed|weakened|refuted",
                   "closure": "確定|条件付き|局所的|棄却|未解決", "fact_ids": ["F1"],
                   "frames"?: ["M1"], "predicts"?: ["M1.p1"]}],
     "assumptions": [{"id": "A1", "statement", "is_conventional": true, "status"?, "if_broken"}],
     "steps": [{"id": "S1", "question", "conclusion", "assumption_ids": ["A1"], "support_fids": ["F1"],
                "insight_ids"?: ["I1"],
                "rejected_alternative": {"name", "strongest_case", "why_rejected"}}],
     "audit": {"auditor_context": "independent_subagent|independent_model|independent_thread",
               "findings": [{"id"?: "R1", "finding", "resolution"?}]},
     "report": {"summary": {"answer", "key_points": [], "next"?: []},
                "sections": [{"step_id": "S1", "heading", "paragraphs": []}],
                "footnotes": [{"n": 1, "text", "fact_ids": ["F1"]}],
                "topic_coverage": [{"request", "section_heading"}]}}
本文（summary・sections・footnotes）には、この synthesis.json に実在する内部の ID（F1・S1 など）や仕組みの言葉を出さず、
出典は [n] の注で示す。--synthesis と --sources の相対パスは、topic_dir ではなくカレントディレクトリから解決する。
"""

from __future__ import annotations

import argparse
import base64
import datetime
import hashlib
import html
import io
import json
import os
import re
import stat
import sys
import tempfile
import unicodedata
from pathlib import Path, PureWindowsPath
from urllib.parse import unquote, urlsplit

SCHEMA_VERSION = 1
# check / build / catalog が読める synthesis.json のバージョン。v3 の資産（schema_version 2、またはバージョンの欠落）も同じ検査に通す
READABLE_SCHEMA_VERSIONS = (1, 2)
PAGES_INDEX_SUFFIX = ".pages.json"  # PDF の付属の索引。原文ではない（imozuru の _core.is_sidecar_index と同じ条件）
SHELF_VERSION = 1
SHELF_FILENAME = "shelf.json"
INSIGHTS_DIRNAME = "insights"
RESERVED_SLUGS = frozenset({INSIGHTS_DIRNAME, "none", "null"})
SLUG_RE = re.compile(r"^[\w-]{1,120}$")
SNAPSHOT_META_RE = re.compile(
    r'<meta\s+name="imogui-sources-snapshot"\s+content="(v1:\d+:[0-9a-f]{16}|v2:\d+:\d+:[0-9a-f]{16})"\s*/?>'
)
TOPICS_META_RE = re.compile(r'<meta\s+name="imogui-topics"\s+content="([^"]*)"\s*/?>')
PROFILES = ("light", "standard", "deep")
LEVELS = ("observation", "mechanism", "principle")
STATUSES = ("draft", "partial", "confirmed", "weakened", "refuted")
CLOSURES = ("確定", "条件付き", "局所的", "棄却", "未解決")
SOURCE_TYPES = ("一次", "実証", "二次", "三次", "不明")
STRONG_TYPES = ("一次", "実証")
REGISTERED = ("before_facts", "after_facts")
VERDICTS = ("supported", "contradicted", "inconclusive", "pending")
AUDIT_CONTEXTS = ("independent_subagent", "independent_model", "independent_thread")
UNKNOWN = "不明"

# 読み込む JSON と原文の大きさの上限。細工された巨大なファイルでメモリを食い尽くされないため
MAX_JSON_BYTES = 8 * 1024 * 1024
MAX_SOURCE_BYTES = 64 * 1024 * 1024
# 注の中で見せる、抜き書きの前後の行数（report.py と同じ）
CONTEXT_LINES = 6

# Why: 桁数を 6 までに絞る。巨大な数字の ID は、並べ替えの int() 変換が上限（4300 桁）を超えて落ちる
ID_PATTERNS = {
    "fact": re.compile(r"F[0-9]{1,6}"), "insight": re.compile(r"I[0-9]{1,6}"), "framework": re.compile(r"M[0-9]{1,6}"),
    "pid": re.compile(r"M[0-9]{1,6}\.p[0-9]{1,6}"), "assumption": re.compile(r"A[0-9]{1,6}"), "step": re.compile(r"S[0-9]{1,6}"),
    "finding": re.compile(r"R[0-9]{1,6}"), "question": re.compile(r"Q0-[0-9]{1,6}"),
}


class CliError(Exception):
    """引数・ファイル・JSON・境界の違反。終了コード 2 にする（検証 FAIL の 1 とは分ける）"""


# --- 文字の安全 ----------------------------------------------------------------
# Why: ファイル名や出典に制御文字・Bidi 制御が入ると、表示と実体がずれる（Trojan Source）。
# 本文は改行とタブ、方向を示す印（LRM・RLM・ALM）を許す。アラビア語・ヘブライ語の原文の引用を止めないため。
# パスは一切許さない。
# 孤立サロゲートは UTF-8 に符号化できず、書き出しや表示の途中で落ちるため、制御文字と同じく止める
_CTRL_TEXT = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff]")
_BIDI_OVERRIDE = re.compile(r"[\u202a-\u202e\u2066-\u2069]")
_BIDI_ALL = re.compile(r"[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]")
_CTRL_NAME = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff]")
# 診断や HTML に出す文字列のうち、見えない制御・Bidi の上書き・孤立サロゲートを \uXXXX の文字に置く（RLM などの通常の方向印は残す）
_INVISIBLE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069\ud800-\udfff]")


def unsafe_text(s: str) -> bool:
    return bool(_CTRL_TEXT.search(s) or _BIDI_OVERRIDE.search(s))


def unsafe_name(s: str) -> bool:
    return bool(_CTRL_NAME.search(s) or _BIDI_ALL.search(s))


def valid_slug(s) -> bool:
    """トピック・カテゴリ・洞察のフォルダ名として安全な単一セグメントか。"""
    return isinstance(s, str) and not unsafe_name(s) and bool(SLUG_RE.fullmatch(s)) and not s.startswith(".")


def visible(s, keep_tab: bool = False) -> str:
    """見えない文字を \\uXXXX の文字にして、診断と HTML の原文の表示で表示と実体がずれないようにする"""
    return _INVISIBLE.sub(lambda m: m.group() if keep_tab and m.group() == "\t" else f"\\u{ord(m.group()):04x}", str(s))


def iter_strings(obj, path="$", depth=0):
    """JSON の全ての文字列を（場所つきで）たどる。深さに上限を置き、細工された入れ子で止まらないようにする"""
    if depth > 40:
        yield path, None
    elif isinstance(obj, str):
        yield path, obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield from iter_strings(k, f"{path}.<key>", depth + 1)
            yield from iter_strings(v, f"{path}.{k}", depth + 1)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from iter_strings(v, f"{path}[{i}]", depth + 1)


def is_text(x) -> bool:
    return isinstance(x, str) and x.strip() != ""


# --- パスの境界 ----------------------------------------------------------------
def real(p) -> Path:
    return Path(os.path.realpath(p))


def inside(child: Path, parent: Path) -> bool:
    return child == parent or child.is_relative_to(parent)


def resolve_source(sources_real: Path, rel) -> tuple[Path | None, str]:
    """quote.file（sources/ からの相対）を実ファイルに引く。引けなければ理由を返す。
    Why: 絶対パス・`..`・Windows のドライブ・バックスラッシュ（POSIX では1つの名前になって `a\\..\\b` が通る）・
    外向き symlink のどれでも sources/ の外が読め、手元の秘密が読み物に写る。realpath で解決した後で境界を見る"""
    if not isinstance(rel, str) or not rel.strip():
        return None, "file が空"
    if unsafe_name(rel):
        return None, "制御文字か Bidi 制御文字を含む"
    if "\\" in rel or ":" in rel:
        return None, "バックスラッシュかコロンを含む"
    if rel.endswith(PAGES_INDEX_SUFFIX):
        return None, "ページ索引（.pages.json）は原文でない"
    if rel.startswith("/") or Path(rel).is_absolute() or PureWindowsPath(rel).drive or PureWindowsPath(rel).anchor:
        return None, "絶対パス"
    if any(part in ("", "..") for part in rel.split("/")):
        return None, "`..` か空の区切りを含む"
    target = real(sources_real / rel)
    if not target.is_relative_to(sources_real):
        return None, "sources/ の外を指す（外向き symlink）"
    if not target.is_file():
        return None, "通常のファイルが無い"
    return target, ""


def sources_snapshot(sources_real: Path | None) -> str:
    """生成時点の sources/ の本数と内容ハッシュを返す（形式: v1:<本数>:<16桁hex>）。
    Why: 後日の再調査で原文が増減・差し替えられたトピックを dashboard.py から検知するため。
    dashboard.py はこのスクリプトを import できないため、同じ仕様で独立に計算する。
    symlink は境界の外へ抜ける経路になるため辿らず、隠しファイルも省く。"""
    if sources_real is None or os.path.islink(sources_real) or not sources_real.is_dir():
        return ""
    base = real(sources_real)
    overall = hashlib.sha256()
    stems: set[tuple[str, str]] = set()
    for dirpath, dirs, files in os.walk(base, followlinks=False):
        dirs[:] = sorted(
            d for d in dirs
            if not d.startswith(".") and not os.path.islink(os.path.join(dirpath, d))
        )
        cur_dir = Path(dirpath)
        rel_dir = "" if cur_dir == base else cur_dir.relative_to(base).as_posix()
        for fname in sorted(files):
            # <名前>.pages.json は PDF の付属の索引で原文ではない。imozuru 側の _core.sources_snapshot と本数・ハッシュをそろえる
            if fname.startswith(".") or fname.endswith(PAGES_INDEX_SUFFIX):
                continue
            full = cur_dir / fname
            if os.path.islink(full):
                continue
            rel = f"{rel_dir}/{fname}" if rel_dir else fname
            try:
                st = os.lstat(full)
                if not stat.S_ISREG(st.st_mode):
                    continue
                fh = hashlib.sha256()
                # Why: io.FileIO を使い、バイナリ読み込みで encoding 未指定検査に誤反応させずチャンク読みする
                with io.FileIO(full, "rb") as f:
                    for chunk in iter(lambda: f.read(65536), b""):
                        fh.update(chunk)
                stems.add((rel_dir, full.stem))
                overall.update(f"{rel}\0{st.st_size}\0{fh.hexdigest()}\n".encode("utf-8"))
            except OSError:
                overall.update(f"{rel}\0err\n".encode("utf-8"))
    return f"v1:{len(stems)}:{overall.hexdigest()[:16]}"


def sources_snapshot_multi(sources_map: dict[str, Path]) -> str:
    """複数トピック横断時のスナップショット（形式: v2:<トピック数>:<総原文数>:<16桁hex>）。
    Why: 対象トピックのいずれかに原文の追加・変更があれば dashboard.py と catalog で検知するため。"""
    overall = hashlib.sha256()
    total = 0
    for topic in sorted(sources_map):
        snap = sources_snapshot(sources_map[topic])
        parts = snap.split(":")
        cnt = int(parts[1]) if len(parts) == 3 and parts[1].isdigit() else 0
        total += cnt
        overall.update(f"{topic}\0{snap}\n".encode("utf-8"))
    return f"v2:{len(sources_map)}:{total}:{overall.hexdigest()[:16]}"


def _file_sha256(path: Path) -> str:
    """原文ファイルの sha256（先頭 16 桁）。複数トピック間の同一ファイル重複を見抜くため。"""
    fh = hashlib.sha256()
    with io.FileIO(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            fh.update(chunk)
    return fh.hexdigest()[:16]


def resolve_topic_sources(research_real: Path, topics: list[str]) -> tuple[dict[str, Path], list[str]]:
    """宣言された topics ホワイトリストを research_real 配下の sources/ に安全解決する。
    Why: 兄弟フォルダへのアクセスを宣言済みトピックの sources/ のみに閉じ、外向き symlink を拒否する。"""
    resolved: dict[str, Path] = {}
    problems: list[str] = []
    for t in topics:
        if not valid_slug(t) or t in RESERVED_SLUGS:
            problems.append(f"topics の名前が使えない: {t!r}")
            continue
        t_raw = research_real / t
        if os.path.islink(t_raw):
            problems.append(f"トピック {t} が symlink（境界外防止のため参照しない）")
            continue
        t_real = real(t_raw)
        if t_real.parent != research_real or not t_real.is_dir():
            problems.append(f"トピックが見つからない: {t}")
            continue
        s_raw = t_real / "sources"
        if os.path.islink(s_raw):
            problems.append(f"トピック {t} の sources/ が symlink（境界外防止のため参照しない）")
            continue
        s_real = real(s_raw)
        if s_real.parent != t_real or not s_real.is_dir():
            problems.append(f"トピック {t} に sources/ が無い")
            continue
        resolved[t] = s_real
    return resolved, problems


def _default_mode() -> int:
    """新しく作るファイルの権限。mkstemp は 0600 で作るので、umask に従う通常の権限（0666 & ~umask）へ戻す"""
    mask = os.umask(0)
    os.umask(mask)
    return 0o666 & ~mask


def _mode_of(path: Path) -> int:
    try:
        return stat.S_IMODE(path.stat().st_mode)
    except OSError:
        return _default_mode()


def _write_temp(path: Path, data: bytes, mode: int) -> str:
    """同じディレクトリに一時ファイルを作り、書いて権限を整える。置き換えは呼び出し側が行う。
    Why: mkstemp は排他的に作るので、仕込まれたリンクを踏まない"""
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
    finally:
        os.close(fd)
    try:
        os.chmod(tmp, mode)
    except OSError:
        pass  # 権限を変えられない場所（一部のファイルシステム）では、作られたままの権限で置く
    return tmp


def write_atomic_pair(items: list[tuple[Path, str]]) -> None:
    """同じディレクトリの一時ファイルに全部書き終えてから置き換える。途中で止まっても前の版を壊さない。
    2 つ目の置き換えが失敗したら、置き換え済みの 1 つ目を元の内容へ戻す（元が無ければ消す）。
    Why: LF 固定で、Windows の改行変換で版が変わらない。権限は既存ファイルのものを引き継ぎ、無ければ umask に従う"""
    tmps: list[tuple[str, Path]] = []
    backups: dict[Path, tuple[bytes, int] | None] = {}
    done: list[Path] = []
    try:
        for path, text in items:
            backups[path] = (path.read_bytes(), _mode_of(path)) if path.is_file() else None
            mode = backups[path][1] if backups[path] else _default_mode()
            fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
            tmps.append((tmp, path))
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
            try:
                os.chmod(tmp, mode)
            except OSError:
                pass  # 権限を変えられない場所では、作られたままの権限で置く
        for tmp, path in tmps:
            os.replace(tmp, path)
            done.append(path)
    except BaseException:
        for path in reversed(done):
            restore = None
            try:
                old = backups[path]
                if old is None:
                    path.unlink(missing_ok=True)
                else:
                    restore = _write_temp(path, old[0], old[1])
                    os.replace(restore, path)
            except OSError:
                if restore:  # 戻せないときも、元の失敗を隠さない
                    try:
                        Path(restore).unlink(missing_ok=True)
                    except OSError:
                        pass
        raise
    finally:
        for tmp, _ in tmps:
            try:
                Path(tmp).unlink(missing_ok=True)
            except OSError:
                pass


# --- JSON の読み込み -----------------------------------------------------------
def _no_dup(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"キーが重複している: {k!r}")
        out[k] = v
    return out


def _no_constant(name):
    raise ValueError(f"JSON に使えない値: {name}")


def _slug_ref(item) -> str | None:
    """トピックの参照（slug の文字列、または {slug|topic|id: 文字列}）から slug の文字列を取る。取れなければ None"""
    if isinstance(item, dict):
        item = next((item[k] for k in ("slug", "topic", "id") if isinstance(item.get(k), str)), None)
    return item if isinstance(item, str) else None


def normalize_compat(data: dict) -> dict:
    """v3 の synthesis.json（schema_version 2）を、検査と組み立てが読む v1 の形へ写した写しを返す。

    Why: 設計書は「v3 の synthesis.json は引き続き check と build ができる」と約束している。v2 は thesis を文字列でも持ち、
    topics を {slug|topic|id} のオブジェクトで持つ。バージョンが 1 か欠落のときは何も変えず、v1 の厳格な検査をそのまま当てる。
    元の dict は変更しない（check は読み取り専用）。core_mechanism が無い thesis は、statement を中心の機構にも使う。
    """
    if type(data.get("schema_version")) is not int or data["schema_version"] != 2:
        return data
    out = dict(data)
    thesis = out.get("thesis")
    if isinstance(thesis, str):
        out["thesis"] = {"statement": thesis, "core_mechanism": thesis}
    elif isinstance(thesis, dict) and not is_text(thesis.get("core_mechanism")) and is_text(thesis.get("statement")):
        out["thesis"] = {**thesis, "core_mechanism": thesis["statement"]}
    topics = out.get("topics")
    if isinstance(topics, list):
        # 取れない要素は、そのまま残して Analysis の検査に「安全なトピック名でない」と言わせる
        out["topics"] = [_slug_ref(t) or t for t in topics]
    return out


def load_synthesis(path: Path) -> dict:
    try:
        if path.stat().st_size > MAX_JSON_BYTES:
            raise CliError(f"synthesis が大きすぎる（{MAX_JSON_BYTES} バイトまで）")
        raw = path.read_bytes()
    except OSError as e:
        raise CliError(f"synthesis を読めない: {e}") from e
    try:
        data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_no_dup, parse_constant=_no_constant)
    except (UnicodeDecodeError, ValueError, RecursionError) as e:
        raise CliError(f"synthesis が正しい JSON でない: {e}") from e
    if not isinstance(data, dict):
        raise CliError("synthesis の最上位がオブジェクトでない")
    return data


# --- 原文の照合（report.py の照合と同じ精度） --------------------------------------
# 負号として扱う字。PDF は U+2212、和文は全角の U+FF0D、組版された英文は en dash（U+2013）を使うことがある
MINUS = ("-", "−", "－", "–")
# 符号つきの数の始まり。「.」だけでは数にしない（「- .NET 8」の「.NET」を負号の後ろと見なさない）
SIGNED_NUMBER = re.compile(r"[.．]?\d")
# 負号の直前にこの字があれば、語の中のハイフンか範囲（COVID-19・18-65）として扱う。和文の「－5度」は負号のまま通す。
# 乗算記号 ×（U+00D7）と除算記号 ÷（U+00F7）は語の字にしない（「2×−5」の「−」は負号）
WORD_CHAR = re.compile(r"[A-Za-z0-9０-９Ａ-Ｚａ-ｚ%％°À-ÖØ-öø-ɏḀ-ỿͰ-ϿЀ-ӿ]")
MINUS_HINT = ("数で始まる抜き書きは、原文でその直前に負号やダッシュ（-・−・－・–）があれば、その記号ごと写す。"
              "数で始まる箇条書きの項目も「- 」ごと写す（負号と見分けられないため）")


def norm(s: str) -> str:
    """照合用に空白・改行・箇条書きの印をそろえる。文字の意味は変えない。
    NFC にそろえるのは、分解形の é を持つ原文と合成形の抜き書きを同じに見るため。
    NFKC にしないのは、全角と半角・上付きの数字を同じにすると別の文字の引用まで通すため。
    数が続く行頭の「- 」は負号かもしれないので残す"""
    s = unicodedata.normalize("NFC", s)
    s = re.sub(r"(?m)^\s*(?:\*|-(?!\s*[.．]?\d))\s+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _after_minus(region: str, at: int) -> bool:
    head = region[:at].rstrip()
    if not head.endswith(MINUS):
        return False
    # 空白をはさむ en dash は範囲か挿入のダッシュ。負号の en dash は数に接する
    if head.endswith("–") and len(head) != at:
        return False
    return not WORD_CHAR.fullmatch(head[-2:-1] or " ")


# 数の途中（「112」の「12」・「0.5」の「5」）に当たった位置は、数で始まる抜き書きの一致に数えない
_DIGIT_OR_POINT = re.compile(r"[0-9\uff10-\uff19.\uff0e]")


def _inside_number(region: str, at: int) -> bool:
    return at > 0 and bool(_DIGIT_OR_POINT.fullmatch(region[at - 1]))


def _in_order(pieces: list[str], region: str) -> bool:
    """区切り（…）がどれも、前の区切りより後ろに region の中で現れるか。
    数で始まる区切りは、負号の直後の位置と、別の数の途中の位置では数えない
    （「- 5 mg」の中の「5 mg」、「−12 mg」の中の「2 mg」を通さない）"""
    pos = 0
    for piece in pieces:
        number = bool(SIGNED_NUMBER.match(piece))
        at = region.find(piece, pos)
        while at >= 0 and number and (_after_minus(region, at) or _inside_number(region, at)):
            at = region.find(piece, at + 1)
        if at < 0:
            return False
        pos = at + len(piece)
    return True


def verify_quote(lines: list[str], suffix: str, q: dict) -> tuple[bool, str, list[str], int]:
    """抜き書きが原文の指定の行（前後2行の余裕つき）にそのまま在るか。
    戻り値は（合否・理由・前後の文脈の行・文脈の最初の行番号）"""
    first = q.get("line")
    last = first if q.get("end") is None else q.get("end")
    # 0・負・end が line より前・文字列の行は、前後の余裕で原文の頭へ寄せると通ってしまい、
    # 指していない行を「照合済み」と見せる。原文の中の整数の行だけを受け付ける（bool は int だが除く）
    if not all(type(n) is int for n in (first, last)) or not 1 <= first <= last <= len(lines):
        return False, "行番号が原文の範囲外（line・end は 1 以上の整数で、end は line 以上）", [], 0
    text = q.get("text")
    if not is_text(text):
        return False, "text が空", [], 0
    start, end = max(1, first - 2), min(len(lines), last + 2)
    window = lines[start - 1:end]
    regions = [norm(" ".join(window))]
    if suffix.lower() == ".md":
        regions.append(norm("\n".join(window)))
    pieces = [norm(p) for p in text.split("…") if norm(p)]
    ok = bool(pieces) and any(_in_order(pieces, region) for region in regions)
    c0, c1 = max(1, first - CONTEXT_LINES), min(len(lines), last + CONTEXT_LINES)
    reason = "" if ok else "原文に見つからない（言い換えか、行番号のずれ）"
    return ok, reason, lines[c0 - 1:c1], c0


# --- 出典の系統 ----------------------------------------------------------------
_ARXIV_ID = r"(?:\d{4}\.\d{4,5}|[a-z\-]+(?:\.[a-z]{2})?/\d{7})"
_ARXIV_HOSTS = ("arxiv.org", "www.arxiv.org", "export.arxiv.org")
# `//` が無くても危険な形のスキーム。自由記述（「Smith: 2020 の論文」）は止めないため、スキームらしい全部は弾かない
_DANGEROUS = ("javascript", "data", "vbscript", "file", "ftp", "blob", "about", "mailto", "tel", "ws", "wss",
              "chrome", "view-source")


_DOI_HOSTS = ("doi.org", "dx.doi.org")
# 追跡のためだけに付く引数。値が違っても同じページなので、系統の判定から外す
_TRACKING = re.compile(r"(?i)utm_[^=]*|fbclid|gclid")


def _doi_key(ident: str) -> str:
    """DOI を系統の名前にする。arXiv が自分の論文に振る DOI（10.48550/arXiv.ID）は arXiv の系統と同じにする"""
    d = unquote(ident).strip().lower().rstrip("/.")
    if unsafe_name(d):
        raise ValueError("origin の DOI に制御文字か Bidi 制御文字がある")
    m = re.fullmatch(r"10\.48550/arxiv\.(" + _ARXIV_ID + r")(?:v\d+)?", d)
    return "arxiv:" + m.group(1) if m else "doi:" + d


def normalize_origin(value) -> str:
    """出典を系統の名前に正規化する。同じ系統なら同じ文字列になる。不正なら ValueError。
    Why: arXiv の abs・html・pdf と版番号 v2 は同じ論文、doi.org の URL と doi: は同じ DOI、
    URL の末尾の / や #fragment・追跡の引数は同じページ。別の系統と数えると、1つの出典を2つの独立した根拠と見せかけられる。
    空か「不明」は不明の1系統にまとめる"""
    if value is None:
        return UNKNOWN
    if not isinstance(value, str):
        raise ValueError("origin は文字列である必要がある")
    s = unicodedata.normalize("NFC", value).strip()
    if unsafe_name(s):
        raise ValueError("origin に制御文字か Bidi 制御文字がある")
    if not s or s.casefold() in (UNKNOWN, "unknown"):
        return UNKNOWN
    m = re.fullmatch(r"(?i)arxiv:\s*(" + _ARXIV_ID + r")(?:v\d+)?", s)
    if m:
        return "arxiv:" + m.group(1).lower()
    m = re.fullmatch(r"(?i)doi:\s*(10\.\S+)", s)
    if m:
        return _doi_key(m.group(1))
    scheme = re.match(r"([A-Za-z][A-Za-z0-9+.\-]*):", s)
    # コロンの直後が空白なら、スキームではなく自由記述（「Data: 総務省統計局 2023」）として受ける
    if scheme and not s[scheme.end():scheme.end() + 1].isspace() and (
            s[scheme.end():scheme.end() + 2] == "//" or scheme.group(1).lower() in _DANGEROUS):
        if scheme.group(1).lower() not in ("http", "https"):
            raise ValueError(f"許可しない URL のスキーム: {scheme.group(1).lower()}")
        if re.search(r"\s", s):
            raise ValueError("URL に空白がある")
        parts = urlsplit(s)
        host = (parts.hostname or "").lower()
        if not host:
            raise ValueError("URL にホストが無い")
        if parts.username or parts.password:
            raise ValueError("URL に認証情報がある")
        if host in _ARXIV_HOSTS:
            m = re.fullmatch(r"/(?:abs|html|pdf)/(" + _ARXIV_ID + r")(?:v\d+)?(?:\.pdf)?/?", parts.path, re.I)
            if m:
                return "arxiv:" + m.group(1).lower()
        host = host[4:] if host.startswith("www.") else host
        host = host[2:] if host.startswith("m.") and "." in host[2:] else host
        if host in _DOI_HOSTS:
            m = re.fullmatch(r"/(10\.\S+)", parts.path)
            if m:
                return _doi_key(m.group(1))
        port = parts.port
        default = {"http": 80, "https": 443}[parts.scheme.lower()]
        netloc = host + (f":{port}" if port and port != default else "")
        query = "&".join(q for q in parts.query.split("&") if q and not _TRACKING.fullmatch(q.split("=", 1)[0]))
        return netloc + parts.path.rstrip("/") + (f"?{query}" if query else "")
    return " ".join(s.split()).casefold()


def origin_count(fids, origins: dict) -> int:
    """根拠の事実が何本の出典系統に分かれるか（不明は1系統として数える。単独出典の表示に使う）"""
    return len({origins[f] for f in fids if f in origins})


def independent_origin_count(fids, origins: dict) -> int:
    """独立した出典系統の数。不明は「同じかどうか分からない」ため、独立の根拠には数えない"""
    return len({origins[f] for f in fids if f in origins} - {UNKNOWN})


def link_url(url) -> str:
    """リンクにしてよい URL だけを返す。http(s) で、ホストがあり、認証情報・制御文字・空白・引用符・<>・\\ を含まないもの。
    javascript: などは捨てる"""
    if not isinstance(url, str) or unsafe_name(url) or not re.fullmatch(r"https?://[^\s\"'<>\\]+", url):
        return ""
    try:
        parts = urlsplit(url)
        parts.port  # 範囲外の番号は ValueError になる
    except ValueError:
        return ""
    ok = parts.scheme in ("http", "https") and parts.netloc and parts.hostname and not (parts.username or parts.password)
    return url if ok else ""


# --- 本文の清浄さ・脚注・数値 ----------------------------------------------------
# 内部の ID。\b は日本語の「F1によれば」で境界にならないので、ASCII の英数字だけを境に自前で切る
INTERNAL_ID = re.compile(r"(?<![A-Za-z0-9_])(?:F\d+|S\d+|I\d+|M\d+(?:\.p\d+)?|R\d+|A\d+|Q0-\d+)(?![A-Za-z0-9_])")
# 仕組みの言葉は、この仕組み固有の語だけにする。「チェックポイント」「照合済み」のような一般の語は、普通の文章に出るので止めない
MECHANISM_WORDS = ("事実台帳", "インサイトの木", "verdicts.jsonl", "synthesis.json", "facts.jsonl", "sources.tsv")

# 内部 ID に見えて普通の技術語であるもの。正当な文章を止めない（誤検知は読み物を出せなくする）。
# (トークン, 直前12字の条件, 直後14字の条件)。条件が None なら問わない
_AFTER_F = re.compile(r"\s*[-‐‑]?\s*(?:スコア|score|値|measure|キー|key|レース|グランプリ|マシン|カー|チーム|ドライバー|car\b|race|grand|gp\b)", re.I)
_AFTER_M = re.compile(r"\s*(?:チップ|Mac|MacBook|Pro\b|Max\b|Ultra\b|Air\b|mini\b|iPad|プロセッサ|搭載|SoC|chip|シリーズ)", re.I)
_AFTER_PAPER = re.compile(r"\s*(?:サイズ|判|用紙|版|紙|横|縦|size|paper|sheet|\b(?:用紙|paper))", re.I)
_AFTER_STORE = re.compile(r"\s*(?:バケット|bucket|ストレージ|storage|互換|API|オブジェクト|Standard|Glacier)", re.I)
_AFTER_R = re.compile(r"\s*(?:値|乗|score|スコア|バケット|bucket|ストレージ|storage)", re.I)
_ALLOW_RULES = (
    (re.compile(r"F\d+"), None, _AFTER_F),
    (re.compile(r"F\d+"), re.compile(r"(?:macro|micro|weighted)[-‐ ]?$", re.I), None),
    (re.compile(r"M\d{1,2}"), None, _AFTER_M),
    (re.compile(r"M\d{1,2}"), re.compile(r"Apple\s*$", re.I), None),
    (re.compile(r"A[0-6]"), None, _AFTER_PAPER),
    (re.compile(r"A\d"), re.compile(r"(?:セル|cell|ISO\s?|JIS\s?|用紙は?)$", re.I), None),
    (re.compile(r"S\d"), None, _AFTER_STORE),
    (re.compile(r"S\d"), re.compile(r"(?:Amazon|AWS|Galaxy|Samsung)\s*$", re.I), None),
    (re.compile(r"R\d"), None, _AFTER_R),
    (re.compile(r"R\d"), re.compile(r"(?:DeepSeek[-\s]?|Cloudflare\s*)$", re.I), None),
    (re.compile(r"[AS]\d"), re.compile(r"(?:ビタミン|vitamin|ステージ|stage|クラス|class|グレード|grade|ランク|rank)\s*$", re.I), None),
)
# A3・A4 は用紙の大きさとして普通に出る（仕様の許可リスト）。ただし「前提 A4」のような台帳への参照は漏れとして止める
_PAPER_BARE = ("A3", "A4")
_ASSUMPTION_CUE = re.compile(r"前提|仮定|assumption|崩れ|覆", re.I)


def _allowed(text: str, m: re.Match) -> bool:
    tok = m.group(0)
    pre, post = text[max(0, m.start() - 12):m.start()], text[m.end():m.end() + 14]
    if tok in _PAPER_BARE and not _ASSUMPTION_CUE.search(pre + post):
        return True
    for token_re, pre_re, post_re in _ALLOW_RULES:
        if token_re.fullmatch(tok) and (pre_re is None or pre_re.search(pre)) and (post_re is None or post_re.match(post)):
            return True
    return False


def _mask_terms(text: str, terms) -> str:
    """allowed_terms に挙げた語を、同じ長さの空白に置く（前後は ASCII の英数字で区切れているときだけ）"""
    for term in terms:
        pattern = r"(?<![A-Za-z0-9_])" + re.escape(term) + r"(?![A-Za-z0-9_])"
        text = re.sub(pattern, lambda m: " " * len(m.group(0)), text)
    return text


def find_leaks(text: str, ids=None, allowed=()) -> list[str]:
    """本文に漏れた内部の ID と仕組みの言葉。普通の技術語（F1スコア・M1チップ・Amazon S3 など）は数えない。
    ids を渡すと、その synthesis.json に実在する ID だけを漏れとして数える（M365・A100 のような別の語を止めない）。
    allowed には、本文に意図して使う語（実在する ID と偶然重なる F1 など）を渡す"""
    scan = _mask_terms(text, allowed)
    found = []
    for m in INTERNAL_ID.finditer(scan):
        tok = m.group(0)
        known = ids is None or tok in ids or tok.split(".")[0] in ids
        if known and not _allowed(scan, m):
            found.append(tok)
    found += [w for w in MECHANISM_WORDS if w in text]
    return found


FOOTNOTE_CALL = re.compile(r"\[(\d{1,4})\]")


def footnote_calls(text: str) -> list[int]:
    return [int(n) for n in FOOTNOTE_CALL.findall(text)]


# 測定値らしい数。小数・単位つき（%・倍・秒・MB・円 など）。年号と、個数・順位（件・人・位）は測定値として数えない
_UNIT = (r"(?:%|％|パーセント|倍|ミリ秒|ms|秒|分|時間|kg|g|km|m|cm|mm|MiB|GiB|MB|GB|TB|KB|kHz|MHz|GHz|Hz|kW|W|V|"
         r"円|ドル|ユーロ|ppm|dB|°C|℃|度|ポイント|pt|Mbps|Gbps|bps|fps|px|mL|L|トン|キロ|メートル|グラム|リットル|ワット|ボルト)")
_NUMBER = re.compile(r"(?<![A-Za-z0-9_.])(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?(?:\s*(" + _UNIT + r")(?![A-Za-z]))?")
# Why: \w は日本語の字も含むので、「は12.5%」の数が語の続きと見なされて落ちる。前に置いてよくない字は ASCII の英数字だけにする
_NOISE = (re.compile(r"\[\d+\]"), re.compile(r"\d{4}\s*[-/.年]\s*\d{1,2}\s*[-/.月]\s*\d{1,2}\s*日?"),
          re.compile(r"\d{4}\s*年"), re.compile(r"\d{1,2}\s*月\s*\d{1,2}\s*日"), re.compile(r"v?\d+\.\d+\.\d+(?:\.\d+)*"),
          INTERNAL_ID)


def measured_numbers(text: str) -> list[str]:
    """段落の中の測定値らしい数を、カンマを除いた数字だけの形で返す"""
    for noise in _NOISE:
        text = noise.sub(" ", unicodedata.normalize("NFKC", text))
    out = []
    for m in _NUMBER.finditer(unicodedata.normalize("NFKC", text)):
        whole, frac, unit = m.group(1).replace(",", ""), m.group(2) or "", m.group(3)
        if not frac and not unit:
            continue
        out.append(whole + frac)
    return out


def _date_ok(s) -> bool:
    if not isinstance(s, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return False
    try:
        datetime.date.fromisoformat(s)
    except ValueError:
        return False
    return True


# 空疎な「退けた対立説明」。何も言っていない答えを、書いたことにしない
VACUOUS = {"なし", "特になし", "無し", "ない", "該当なし", "na", "n/a", "none", "nothing", "null", "nil", "—", "-", "―", "–", "なし。"}


def vacuous(s) -> bool:
    if not is_text(s):
        return True
    t = unicodedata.normalize("NFKC", s).strip().strip("。.．、,").strip().casefold()
    return t in {v.casefold() for v in VACUOUS} or t == ""


# --- 検査の本体 ----------------------------------------------------------------
class Analysis:
    """synthesis.json を検査した結果と、組み立てに要る検証済みの材料。検査は読み取り専用で、何も書かない"""

    def __init__(self, data: dict, sources_real: Path | None, sources_label: str = "sources",
                 sources_map: dict[str, Path] | None = None, topic_errors: list[str] | None = None):
        self.data = data
        self.sources_real = sources_real
        self.sources_label = sources_label  # 読み物の末尾に出す、原文の置き場の名前（topic_dir からの相対）
        self.sources_map = sources_map  # 横断モードのとき {topic_slug: sources_real}
        self.topic_errors = list(topic_errors or [])
        self.cross_topic = sources_map is not None
        self.topics: tuple[str, ...] = tuple(sorted(sources_map)) if sources_map is not None else ()
        self.category: str | None = None
        self.sources_snapshot = (
            sources_snapshot_multi(sources_map) if sources_map is not None else sources_snapshot(sources_real)
        )
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self.facts: dict[str, dict] = {}
        self.origins: dict[str, str] = {}
        self.verified: dict[str, bool] = {}
        self.context: dict[str, tuple[list[str], int]] = {}
        self._fact_files: dict[str, Path] = {}
        self._file_hashes: dict[Path, str] = {}
        self.preds: dict[str, dict] = {}
        self.pred_owner: dict[str, str] = {}  # 予測の ID → それを持つ枠組みの ID
        self.allowed_terms: tuple[str, ...] = ()
        self.finding_ids: set[str] = set()
        self.question_ids: set[str] = set()
        self.frameworks: set[str] = set()
        self.insights: dict[str, dict] = {}
        self.assumptions: set[str] = set()
        self.steps: dict[str, dict] = {}
        self.footnotes: dict[int, dict] = {}
        self.step_fids: dict[str, list[str]] = {}
        self.note_fids: dict[int, list[str]] = {}
        self.section_headings: set[str] = set()
        self.profile = data.get("profile") if data.get("profile") in PROFILES else None
        self.minus_hint = False
        self._file_cache: dict[Path, list[str] | None] = {}

    # 報告
    # Why: 診断には利用者のデータの文字列（ID・キー・抜き書きの冒頭）が入る。見えない制御・Bidi の上書きは \uXXXX にして出す
    def err(self, n: int, where: str, msg: str) -> None:
        self.errors.append(visible(f"[{n}] {where}: {msg}"))

    def warn(self, n: int, where: str, msg: str) -> None:
        self.warnings.append(visible(f"[{n}] {where}: {msg}"))

    def _items(self, container, key: str, n: int, where: str | None = None) -> list[tuple[int, dict]]:
        v = container.get(key) if isinstance(container, dict) else None
        label = where or key
        if not isinstance(v, list):
            self.err(n, label, "配列である必要がある")
            return []
        out = []
        for i, x in enumerate(v):
            if isinstance(x, dict):
                out.append((i, x))
            else:
                self.err(n, f"{label}[{i}]", "オブジェクトである必要がある")
        return out

    def _id(self, n: int, where: str, value, kind: str, seen) -> str | None:
        if not (isinstance(value, str) and ID_PATTERNS[kind].fullmatch(value)):
            self.err(n, where, f"id は {ID_PATTERNS[kind].pattern} の形である必要がある（{value!r}）")
            return None
        if value in seen:
            self.err(n, where, f"id が重複している: {value}")
            return None
        return value

    def _refs(self, n: int, where: str, value, valid, what: str, minimum: int = 0) -> list[str]:
        if value is None:
            value = []  # 欠けているときは、下の「n 件以上必要」で報告する（型の違いとは分ける）
        if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
            self.err(n, where, "文字列の配列である必要がある")
            return []
        if len(value) < minimum:
            self.err(n, where, f"{what}が {minimum} 件以上必要")
        bad = [x for x in value if x not in valid]
        if bad:
            self.err(n, where, f"実在しない{what}: {', '.join(bad)}")
        return [x for x in value if x in valid]

    def run(self) -> "Analysis":
        d = self.data
        self._top(d)
        self._facts(d)
        self._frameworks(d)
        self._assumptions(d)
        self._insights(d)
        self._steps(d)
        self._audit(d)
        self._report(d)
        return self

    # 検査1: 形と文字の安全
    def _top(self, d: dict) -> None:
        version = d.get("schema_version")
        # バージョンの欠落は v1 以前の資産として通す。ただし "1" や 99 や true は通さない
        if "schema_version" in d and (type(version) is not int or version not in READABLE_SCHEMA_VERSIONS):
            self.err(1, "schema_version", f"{' か '.join(map(str, READABLE_SCHEMA_VERSIONS))}（整数）である必要がある")
        for key in ("title", "question", "period"):
            if not is_text(d.get(key)):
                self.err(1, key, "空でない文字列である必要がある")
        if d.get("profile") not in PROFILES:
            self.err(1, "profile", f"{' | '.join(PROFILES)} のどれかである必要がある")
        if not _date_ok(d.get("date")):
            self.err(1, "date", "YYYY-MM-DD の実在する日付である必要がある")
        thesis = d.get("thesis")
        if not isinstance(thesis, dict):
            self.err(1, "thesis", "オブジェクトである必要がある")
        else:
            for key in ("statement", "core_mechanism"):
                if not is_text(thesis.get(key)):
                    self.err(1, f"thesis.{key}", "空でない文字列である必要がある")
        for key in ("naive_questions", "frameworks", "facts", "insights", "assumptions", "steps"):
            if not isinstance(d.get(key), list):
                self.err(1, key, "配列である必要がある")
        for key in ("audit", "report"):
            if not isinstance(d.get(key), dict):
                self.err(1, key, "オブジェクトである必要がある")
        allowed = d.get("allowed_terms")
        if allowed is not None:
            if isinstance(allowed, list) and all(is_text(t) and len(t) <= 40 for t in allowed) and len(allowed) <= 50:
                self.allowed_terms = tuple(dict.fromkeys(t.strip() for t in allowed))
            else:
                self.err(1, "allowed_terms", "40 字以内の空でない文字列の配列（50 件まで）である必要がある")
        topics_val = d.get("topics")
        if topics_val is not None:
            if not isinstance(topics_val, list) or not topics_val or len(topics_val) > 50 or not all(valid_slug(t) and t not in RESERVED_SLUGS for t in topics_val):
                self.err(1, "topics", "安全なトピック名の配列（1〜50 件、予約名除く）である必要がある")
            elif len(set(topics_val)) != len(topics_val):
                self.err(1, "topics", "トピック名が重複している")
            elif not self.cross_topic:
                self.err(1, "topics", "複数トピック横断（topics 指定）では --research-dir を指定する必要がある")
        cat_val = d.get("category")
        if cat_val is not None:
            if valid_slug(cat_val):
                self.category = cat_val
            else:
                self.err(1, "category", "安全なカテゴリ識別子である必要がある")
        for msg in self.topic_errors:
            self.err(2, "topics", msg)
        for i, q in enumerate(d.get("naive_questions") if isinstance(d.get("naive_questions"), list) else []):
            if not (is_text(q) or (isinstance(q, dict) and is_text(q.get("question")))):
                self.err(1, f"naive_questions[{i}]", "文字列か、question を持つオブジェクトである必要がある")
            elif isinstance(q, dict) and "id" in q and not (isinstance(q["id"], str) and ID_PATTERNS["question"].fullmatch(q["id"])):
                self.err(1, f"naive_questions[{i}].id", "Q0-数字 の形である必要がある")
            elif isinstance(q, dict) and "id" in q:
                self.question_ids.add(q["id"])
        bad = 0
        for path, s in iter_strings(d):
            if s is None:
                self.err(1, path, "入れ子が深すぎる")
                break
            if unsafe_text(s) and bad < 5:
                bad += 1
                self.err(1, path, "制御文字か Bidi の上書き制御文字を含む")

    # 検査2・3: 事実の原文照合と出典系統
    def _read_lines(self, path: Path) -> list[str] | None:
        if path not in self._file_cache:
            try:
                if path.stat().st_size > MAX_SOURCE_BYTES:
                    self._file_cache[path] = None
                else:
                    # splitlines() はページ区切り（\f）も改行に数え、grep・sed と行番号がずれる。改行だけで数える
                    # CRLF・CR の原文でも、行末の \r が抜き書きの照合と表示に残らないよう、改行にそろえてから切る
                    text = path.read_bytes().decode("utf-8", errors="replace")
                    self._file_cache[path] = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
            except OSError:
                self._file_cache[path] = None
        return self._file_cache[path]

    def _facts(self, d: dict) -> None:
        items = self._items(d, "facts", 2)
        if isinstance(d.get("facts"), list) and not d["facts"]:
            self.err(2, "facts", "1 件以上必要（原文の裏づけが無い統合は出さない）")
        if items and not self.cross_topic and self.sources_real is None:
            self.err(2, "sources", "sources ディレクトリが無い（原文の照合ができない）")
        for i, f in items:
            where = f"facts[{i}]"
            fid = self._id(2, where, f.get("id"), "fact", self.facts)
            if fid is None:
                continue
            where = f"facts[{fid}]"
            self.facts[fid] = f
            if not is_text(f.get("claim")):
                self.err(2, where, "claim が空")
            value = f.get("value")
            if value is not None and not (isinstance(value, (str, int, float)) and not isinstance(value, bool)):
                self.err(2, where, "value は文字列か数である必要がある")
            if f.get("source_type") not in SOURCE_TYPES:
                self.err(3, where, f"source_type は {' | '.join(SOURCE_TYPES)} のどれか")
            try:
                self.origins[fid] = normalize_origin(f.get("origin"))
            except ValueError as e:
                self.err(3, where, f"origin: {e}")
                self.origins[fid] = UNKNOWN
            if f.get("url") is not None and not link_url(f.get("url")):
                self.err(1, where, "url は http(s) のリンクである必要がある")
            self.verified[fid] = self._verify_fact(fid, f.get("quote"))
        # 横断モードでは、複数トピック（別のファイルパス）に同じ原文ファイルが複製されていても独立系統に水増ししない。
        # 先頭事実が UNKNOWN でも後続の非 UNKNOWN を代表 origin に採用し、重複ファイルの独立カウント抜けを防ぐ
        if self.cross_topic:
            ordered_fids = sorted(self._fact_files, key=lambda x: int(x[1:]))
            rep_by_hash: dict[str, tuple[str, Path, str]] = {}
            for fid in ordered_fids:
                path = self._fact_files[fid]
                if path not in self._file_hashes:
                    try:
                        self._file_hashes[path] = _file_sha256(path)
                    except OSError:
                        continue
                h = self._file_hashes[path]
                cur_orig = self.origins.get(fid, UNKNOWN)
                if h not in rep_by_hash or (rep_by_hash[h][2] == UNKNOWN and cur_orig != UNKNOWN):
                    rep_by_hash[h] = (fid, path, cur_orig)
            for fid in ordered_fids:
                path = self._fact_files[fid]
                h = self._file_hashes.get(path)
                if not h or h not in rep_by_hash:
                    continue
                first_fid, first_path, first_orig = rep_by_hash[h]
                cur_orig = self.origins.get(fid, UNKNOWN)
                # 同一ファイル内の複数引用（サーベイ論文から別々の一次出典を引く等）は正当なため、別ファイル複製だけ統合する
                if path != first_path and cur_orig != first_orig and first_orig != UNKNOWN:
                    self.origins[fid] = first_orig
                    self.warn(3, f"facts[{fid}]",
                              f"別トピックの {first_fid} と同一内容の原文ファイルだが origin が異なるため同じ出典系統として数えた")

    def _verify_fact(self, fid: str, q) -> bool:
        where = f"facts[{fid}].quote"
        if not isinstance(q, dict):
            self.err(2, where, "オブジェクトである必要がある")
            return False
        if self.cross_topic:
            assert self.sources_map is not None
            topic = q.get("topic")
            if topic is None and len(self.sources_map) == 1:
                topic = next(iter(self.sources_map))
            if not isinstance(topic, str) or topic not in self.sources_map:
                self.err(2, where, f"横断モードでは宣言済み topics に含まれる topic が必要（{topic!r}）")
                return False
            src_root = self.sources_map[topic]
        else:
            if self.sources_real is None:
                return False
            src_root = self.sources_real
        path, why = resolve_source(src_root, q.get("file"))
        if path is None:
            self.err(2, where, f"file が使えない: {why}（{q.get('file')!r}）")
            return False
        lines = self._read_lines(path)
        if lines is None:
            self.err(2, where, "原文が大きすぎて読めない")
            return False
        ok, reason, ctx, c0 = verify_quote(lines, path.suffix, q)
        if not ok:
            head = str(q.get("text"))[:40]
            self.err(2, f"{where}({q.get('file')}:{q.get('line')})", f"{reason}「{head}…」")
            if isinstance(q.get("text"), str) and any(SIGNED_NUMBER.match(norm(p)) for p in q["text"].split("…")):
                self.minus_hint = True
            return False
        self.context[fid] = (ctx, c0)
        self._fact_files[fid] = path
        return True

    # 検査3: 理論の枠組みと予測
    def _frameworks(self, d: dict) -> None:
        for i, m in self._items(d, "frameworks", 3):
            mid = self._id(3, f"frameworks[{i}]", m.get("id"), "framework", self.frameworks)
            if mid is None:
                continue
            self.frameworks.add(mid)
            if not is_text(m.get("name")):
                self.err(3, f"frameworks[{mid}]", "name が空")
            for j, p in self._items(m, "predictions", 3, f"frameworks[{mid}].predictions"):
                where = f"frameworks[{mid}].predictions[{j}]"
                pid = self._id(3, where, p.get("pid"), "pid", self.preds)
                if pid is None:
                    continue
                if not pid.startswith(mid + ".p"):
                    self.err(3, where, f"pid は {mid}.p数字 の形である必要がある")
                self.preds[pid] = p
                self.pred_owner[pid] = mid
                if not is_text(p.get("statement")):
                    self.err(3, where, "statement が空")
                if p.get("registered") not in REGISTERED:
                    self.err(3, where, f"registered は {' | '.join(REGISTERED)} のどれか")
                if p.get("verdict") not in VERDICTS:
                    self.err(3, where, f"verdict は {' | '.join(VERDICTS)} のどれか")
                # 支持・反証と判定する予測は、何の事実で判定したかが無いと、判定が根拠なしの主張になる
                decided = p.get("verdict") in ("supported", "contradicted")
                self._refs(3, f"{where}.fact_ids", p.get("fact_ids"), self.facts, "事実", 1 if decided else 0)

    def _insights(self, d: dict) -> None:
        light = self.profile == "light"
        for i, it in self._items(d, "insights", 3):
            iid = self._id(3, f"insights[{i}]", it.get("id"), "insight", self.insights)
            if iid is None:
                continue
            self.insights[iid] = it
            where = f"insights[{iid}]"
            level, status, closure = it.get("level"), it.get("status"), it.get("closure")
            if not is_text(it.get("statement")):
                self.err(3, where, "statement が空")
            if level not in LEVELS:
                self.err(3, where, f"level は {' | '.join(LEVELS)} のどれか")
            if status not in STATUSES:
                self.err(3, where, f"status は {' | '.join(STATUSES)} のどれか")
            if closure not in CLOSURES:
                self.err(3, where, f"closure は {' | '.join(CLOSURES)} のどれか")
            fids = self._refs(3, f"{where}.fact_ids", it.get("fact_ids"), self.facts, "事実",
                              1 if level in ("observation", "mechanism") else 0)
            frames = self._refs(3, f"{where}.frames", it.get("frames"), self.frameworks, "理論の枠組み",
                                1 if level == "principle" else 0)
            predicts = self._refs(3, f"{where}.predicts", it.get("predicts"), self.preds, "予測",
                                  1 if level == "principle" else 0)
            for pid in predicts:
                if self.pred_owner.get(pid) not in frames:
                    self.err(3, where, f"predicts の {pid} が、frames に挙げた枠組みのどれにも属していない")
            if closure == "確定" and status != "confirmed":
                self.err(3, where, "closure が「確定」なのに status が confirmed でない")
            if closure == "棄却" and status != "refuted":
                self.err(3, where, "closure が「棄却」なのに status が refuted でない")
            if status == "confirmed" and closure == "未解決":
                self.warn(3, where, "status が confirmed なのに closure が「未解決」")
            if status == "confirmed" and level in ("observation", "mechanism"):
                independent = independent_origin_count(fids, self.origins)
                strong = any(self.facts[f].get("source_type") in STRONG_TYPES and self.verified.get(f) for f in fids)
                if independent < 2 and not strong:
                    self.err(3, where, "confirmed には独立した出典系統が 2 つ以上、"
                                       "または一次・実証でローカル照合済みの事実が 1 件以上必要（二次資料 1 系統だけでは確定にできない）")
            if status == "confirmed" and level == "principle":
                before = any(self.preds[p].get("registered") == "before_facts" and self.preds[p].get("verdict") == "supported"
                             for p in predicts)
                if not before:
                    msg = "principle の confirmed には、事実を集める前に登録して支持された予測（before_facts かつ supported）が 1 件以上必要"
                    (self.warn if light else self.err)(3, where, msg)
        if isinstance(d.get("insights"), list) and not any(
                it.get("level") in ("mechanism", "principle") for it in self.insights.values()):
            self.err(4, "insights", "mechanism か principle が 1 件以上必要（観測だけでは 3 層にならない）")

    # 検査4・5: 3 層・対立説明・前提
    def _assumptions(self, d: dict) -> None:
        for i, a in self._items(d, "assumptions", 5):
            aid = self._id(5, f"assumptions[{i}]", a.get("id"), "assumption", self.assumptions)
            if aid is None:
                continue
            self.assumptions.add(aid)
            where = f"assumptions[{aid}]"
            if not is_text(a.get("statement")):
                self.err(5, where, "statement が空")
            if not isinstance(a.get("is_conventional"), bool):
                self.err(5, where, "is_conventional は true か false")
            if vacuous(a.get("if_broken")):
                self.err(5, where, "if_broken（崩れたときに結論がどう変わるか）が空か空疎")
        need = 2 if self.profile == "light" else 4
        if isinstance(d.get("assumptions"), list) and len(self.assumptions) < need and self.profile:
            self.err(5, "assumptions", f"{self.profile} では {need} 行以上必要（{len(self.assumptions)} 行）")
        rows = d["assumptions"] if isinstance(d.get("assumptions"), list) else []
        if self.profile and not any(a.get("is_conventional") is True for a in rows if isinstance(a, dict)):
            (self.warn if self.profile == "light" else self.err)(5, "assumptions", "通説に当たる前提（is_conventional: true）が 1 行以上必要")

    def _steps(self, d: dict) -> None:
        items = self._items(d, "steps", 4)
        if isinstance(d.get("steps"), list) and not d["steps"]:
            self.err(4, "steps", "1 件以上必要")
        for i, s in items:
            sid = self._id(4, f"steps[{i}]", s.get("id"), "step", self.steps)
            if sid is None:
                continue
            self.steps[sid] = s
            where = f"steps[{sid}]"
            for key in ("question", "conclusion"):
                if not is_text(s.get(key)):
                    self.err(4, where, f"{key} が空")
            if isinstance(s.get("assumption_ids"), list):
                self._refs(5, f"{where}.assumption_ids", s["assumption_ids"], self.assumptions, "前提")
            else:
                self.err(5, f"{where}.assumption_ids", "配列である必要がある")
            self._refs(4, f"{where}.insight_ids", s.get("insight_ids"), self.insights, "インサイト")
            fids = self._refs(7, f"{where}.support_fids", s.get("support_fids"), self.facts, "事実", 1)
            self.step_fids[sid] = fids
            alt = s.get("rejected_alternative")
            if not isinstance(alt, dict):
                self.err(4, where, "rejected_alternative（退けた対立説明）が必要")
                continue
            for key in ("name", "strongest_case", "why_rejected"):
                if vacuous(alt.get(key)):
                    self.err(4, f"{where}.rejected_alternative.{key}", "空か「なし」のような空疎な答え（最も強い対立説明を書く）")

    # 検査6: 独立監査
    def _audit(self, d: dict) -> None:
        audit = d.get("audit")
        if not isinstance(audit, dict):
            return
        if audit.get("auditor_context") not in AUDIT_CONTEXTS:
            self.err(6, "audit.auditor_context", f"{' | '.join(AUDIT_CONTEXTS)} のどれか（書いた本人の文脈の監査は数えない）")
        if not isinstance(audit.get("findings"), list):
            self.err(6, "audit.findings", "配列である必要がある")
        else:
            for i, f in enumerate(audit["findings"]):
                if not (is_text(f) or (isinstance(f, dict) and is_text(f.get("finding")))):
                    self.err(6, f"audit.findings[{i}]", "文字列か、finding を持つオブジェクトである必要がある")
                elif isinstance(f, dict) and "id" in f and not (isinstance(f["id"], str) and ID_PATTERNS["finding"].fullmatch(f["id"])):
                    self.err(6, f"audit.findings[{i}].id", "R数字 の形である必要がある")
                elif isinstance(f, dict) and "id" in f:
                    self.finding_ids.add(f["id"])

    # 検査7〜10: 読み物の部分
    def _report(self, d: dict) -> None:
        rep = d.get("report")
        if not isinstance(rep, dict):
            return
        summary = rep.get("summary")
        texts: list[tuple[str, str]] = []  # （場所, 段落）。本文の順
        if not isinstance(summary, dict):
            self.err(8, "report.summary", "オブジェクトである必要がある")
            summary = {}
        if not is_text(summary.get("answer")):
            self.err(8, "report.summary.answer", "空でない文字列である必要がある")
        else:
            texts.append(("report.summary.answer", summary["answer"]))
        for key in ("key_points", "next"):
            v = summary.get(key)
            if v is None and key == "next":
                continue
            if not isinstance(v, list) or not all(is_text(x) for x in v):
                self.err(8, f"report.summary.{key}", "空でない文字列の配列である必要がある")
            else:
                texts += [(f"report.summary.{key}[{i}]", x) for i, x in enumerate(v)]
        sections = self._items(rep, "sections", 7, "report.sections")
        if isinstance(rep.get("sections"), list) and not rep["sections"]:
            self.err(7, "report.sections", "1 件以上必要")
        placed: set[str] = set()
        section_calls: dict[str, set[int]] = {}  # step_id → その節の本文が呼ぶ注の番号
        for i, s in sections:
            where = f"report.sections[{i}]"
            if not is_text(s.get("heading")):
                self.err(7, where, "heading が空")
            else:
                self.section_headings.add(s["heading"])
                texts.append((f"{where}.heading", s["heading"]))
            sid = s.get("step_id")
            if not isinstance(sid, str) or sid not in self.steps:
                self.err(7, where, f"step_id が実在しない: {sid!r}")
            else:
                placed.add(sid)
            paras = s.get("paragraphs")
            if not isinstance(paras, list) or not paras or not all(is_text(x) for x in paras):
                self.err(8, f"{where}.paragraphs", "空でない文字列の配列（1 段落以上）である必要がある")
            else:
                texts += [(f"{where}.paragraphs[{j}]", x) for j, x in enumerate(paras)]
                if isinstance(sid, str) and sid in self.steps:
                    section_calls.setdefault(sid, set()).update(n for x in paras for n in footnote_calls(x))
        for sid in self.steps:
            if sid not in placed:
                self.err(7, f"steps[{sid}]", "report.sections のどこにも置かれていない（論の脱落）")
        # 注
        for i, fn in self._items(rep, "footnotes", 9, "report.footnotes"):
            where = f"report.footnotes[{i}]"
            n = fn.get("n")
            if type(n) is not int or n < 1:
                self.err(9, where, "n は 1 以上の整数である必要がある")
                continue
            if n in self.footnotes:
                self.err(9, where, f"注の番号 {n} が重複している")
                continue
            self.footnotes[n] = fn
            if not is_text(fn.get("text")):
                self.err(9, where, "text が空")
            else:
                texts.append((f"{where}.text", fn["text"]))
            self.note_fids[n] = self._refs(9, f"{where}.fact_ids", fn.get("fact_ids"), self.facts, "事実", 1)
        # 検査7: 各ステップの根拠が注に入っているか
        noted = {f for fids in self.note_fids.values() for f in fids}
        noted_origins = {self.origins[f] for f in noted if f in self.origins} - {UNKNOWN}
        for sid, s in self.steps.items():
            fids = self.step_fids.get(sid, [])
            covered = [f in noted or self.origins.get(f, UNKNOWN) in noted_origins for f in fids]
            if fids and not any(covered):
                self.err(7, f"steps[{sid}].support_fids", "根拠の事実がどの注にも入っていない（同じ出典系統の別の事実も注にない）")
            for f, ok in zip(fids, covered):
                if not ok:
                    self.err(7, f"steps[{sid}].support_fids", f"{f} が注に入っておらず、同じ出典系統の別の事実も注にない")
            # 節ごとの根拠。別の節の注で数えると、この節の主張に出典が付かないまま通ってしまう
            if fids and sid in section_calls:
                sec_facts = {f for n in section_calls[sid] for f in self.note_fids.get(n, [])}
                sec_origins = {self.origins[f] for f in sec_facts if f in self.origins} - {UNKNOWN}
                if not any(f in sec_facts or self.origins.get(f, UNKNOWN) in sec_origins for f in fids):
                    self.err(7, f"steps[{sid}].support_fids",
                             "この step の節が本文で呼ぶ注に、根拠の事実も、同じ出典系統の別の事実も入っていない")
        coverage = self._items(rep, "topic_coverage", 7, "report.topic_coverage")
        if isinstance(rep.get("topic_coverage"), list) and not rep["topic_coverage"]:
            self.err(7, "report.topic_coverage", "1 件以上必要（依頼の項目と節の対応を残す）")
        for i, c in coverage:
            if not is_text(c.get("request")):
                self.err(7, f"report.topic_coverage[{i}]", "request が空")
            heading = c.get("section_heading")
            if not isinstance(heading, str) or heading not in self.section_headings:
                self.err(7, f"report.topic_coverage[{i}]", f"section_heading が report.sections に無い: {heading!r}")
        # 検査8: 内部の言葉の漏れ。この synthesis.json に実在する ID だけを数える（別の語の M365・A100 などは止めない）
        known = (set(self.facts) | set(self.insights) | self.frameworks | set(self.preds) | self.assumptions
                 | set(self.steps) | self.finding_ids | self.question_ids)
        for where, text in texts:
            leaks = find_leaks(text, known, self.allowed_terms)
            if leaks:
                self.err(8, where, f"内部の ID や仕組みの言葉が本文に漏れている: {', '.join(sorted(set(leaks)))}")
        # 検査9: 注の呼び出し
        body = [(w, t) for w, t in texts if not w.endswith(".text") and not w.endswith(".heading")]
        order: list[int] = []
        for _, t in body:
            for n in footnote_calls(t):
                if n not in order:
                    order.append(n)
        called = set(order)
        for n in sorted(called - set(self.footnotes)):
            self.err(9, "report", f"本文が [{n}] を呼んでいるが、その注が無い")
        for n in sorted(set(self.footnotes) - called):
            self.err(9, "report.footnotes", f"注 {n} が本文のどこからも呼ばれていない")
        # 呼ばれた番号と定義された番号が一致するときだけ、初出の順が 1, 2, 3… と飛ばずに続くかを見る
        # （食い違いは上の「無い」「呼ばれていない」で報告済み）
        if called == set(self.footnotes) and order != list(range(1, len(order) + 1)):
            self.err(9, "report", f"注の番号が本文の初出の順に 1, 2, 3… と飛ばずに並んでいない（初出の順: {order}）")
        # 検査10: 数値の根拠（警告）
        for where, t in body:
            nums = measured_numbers(t)
            calls = [n for n in footnote_calls(t) if n in self.footnotes]
            if nums and not footnote_calls(t):
                self.warn(10, where, f"測定値 {', '.join(dict.fromkeys(nums))} があるのに、注の呼び出し [n] が無い")
                continue
            if not nums or not calls:
                continue
            hay_parts = []
            for n in calls:
                for f in self.note_fids.get(n, []):
                    fact = self.facts.get(f, {})
                    q = fact.get("quote") if isinstance(fact.get("quote"), dict) else {}
                    hay_parts += [str(fact.get("claim", "")), str(fact.get("value", "")), str(q.get("text", ""))]
            hay = unicodedata.normalize("NFKC", " ".join(hay_parts)).replace(",", "")
            for num in dict.fromkeys(nums):
                # 部分文字列では、12 が 112 や 0.12 に、1.5 が 11.55 に当たる。数の前後に数字と小数点が続かない位置だけを一致とする
                if not re.search(r"(?<![0-9])(?<![0-9]\.)" + re.escape(num) + r"(?![0-9])(?!\.[0-9])", hay):
                    self.warn(10, where, f"数値 {num} が、注の事実（claim・value・quote）のどこにも現れない")

    # 集計
    def single_steps(self) -> set[str]:
        return {sid for sid in self.steps if origin_count(self.step_fids.get(sid, []), self.origins) == 1}

    def single_insights(self) -> set[str]:
        # fact_ids の要素が文字列でないとき（検査 3 で報告済み）に、辞書の鍵として落ちないよう文字列だけを数える
        return {iid for iid, it in self.insights.items()
                if isinstance(it.get("fact_ids"), list)
                and origin_count([f for f in it["fact_ids"] if isinstance(f, str)], self.origins) == 1}

    def stats(self) -> dict:
        return {"facts": len(self.facts), "quotes_verified": sum(1 for v in self.verified.values() if v),
                "origins": len(set(self.origins.values()) - {UNKNOWN}), "insights": len(self.insights),
                "steps": len(self.steps), "sections": len(self.section_headings),
                "footnotes": len(self.footnotes), "assumptions": len(self.assumptions),
                "single_source_steps": len(self.single_steps()), "single_source_insights": len(self.single_insights()),
                "sources_snapshot": self.sources_snapshot}

    def failed(self, strict: bool) -> bool:
        return bool(self.errors) or (strict and bool(self.warnings))


# --- insight.md ----------------------------------------------------------------
# コードスパン（`...`・``...``）。この中の < は表示されるだけで、HTML としては解釈されない。
# 迷う形はエスケープする側に倒す: 開きの直前がバックスラッシュ（逃がしたバッククォート）のものと、改行をまたぐものは、コードスパンとして扱わない
_CODE_SPAN = re.compile(r"(?<![`\\])(`+)(?!`)([^\n]+?)(?<!`)\1(?!`)")


def md_safe(s) -> str:
    """Markdown の本文に使う文字列の、コードスパンの外の < を &lt; にする。
    Why: insight.md を HTML を通す外部のビューアで開くと、生のタグ（<img onerror=…>・<script>）がそのまま効く"""
    s, out, pos = str(s), [], 0
    for m in _CODE_SPAN.finditer(s):
        out += [s[pos:m.start()].replace("<", "&lt;"), m.group(0)]
        pos = m.end()
    out.append(s[pos:].replace("<", "&lt;"))
    return "".join(out)


def _line(s) -> str:
    return md_safe(" ".join(str(s).split()))


def _cell(s) -> str:
    return _line(s).replace("|", "\\|")


def _origin_text(a: Analysis, fid: str) -> str:
    f = a.facts[fid]
    raw = f.get("origin") if is_text(f.get("origin")) else UNKNOWN
    return _line(raw)


def _fact_url(a: Analysis, fid: str) -> str:
    f = a.facts[fid]
    return link_url(f.get("url")) or link_url(f.get("origin"))


def _fid_list(a: Analysis, fids) -> str:
    return "、".join(fids) if fids else "（なし）"


def _quote_loc(a: Analysis, q: dict) -> str:
    prefix = ""
    if a.cross_topic:
        topic = q.get("topic") or (a.topics[0] if len(a.topics) == 1 else "")
        if topic:
            prefix = f"{topic}/"
    return f"{prefix}{q['file']}:{q['line']}" + (f"-{q['end']}" if q.get("end") else "")


def render_md(a: Analysis) -> str:
    d, rep = a.data, a.data["report"]
    solo_steps, solo_insights = a.single_steps(), a.single_insights()
    meta_parts = [f"調査日: {d['date']}", f"対象期間: {_line(d['period'])}", f"プロファイル: {d['profile']}"]
    if a.topics:
        meta_parts.append(f"対象トピック: {', '.join(a.topics)}")
    if a.category:
        meta_parts.append(f"カテゴリ: {a.category}")
    meta_parts.append(f"中心の機構: {_line(d['thesis']['core_mechanism'])}")
    out = [f"# {_line(d['title'])}", "", " ／ ".join(meta_parts), "", "## 要約", "",
           f"結論: {md_safe(rep['summary']['answer'].strip())}", ""]
    for p in rep["summary"]["key_points"]:
        out.append(f"- {_line(p)}")
    if rep["summary"].get("next"):
        out += ["", "次に見るもの:"] + [f"- {_line(p)}" for p in rep["summary"]["next"]]
    out.append("")
    for s in rep["sections"]:
        out += [f"## {_line(s['heading'])}", ""]
        for p in s["paragraphs"]:
            out += [md_safe(p.strip()), ""]
    out += ["## 前提と覆しうるもの", "", "| 前提 | 通説か | 状態 | 崩れたときの結論変化 |", "|---|---|---|---|"]
    for aid in sorted(a.assumptions, key=lambda x: int(x[1:])):
        row = next(x for x in d["assumptions"] if isinstance(x, dict) and x.get("id") == aid)
        out.append(f"| {_cell(row['statement'])} | {'通説' if row['is_conventional'] else '独自'} | "
                   f"{_cell(row.get('status') or '未確認')} | {_cell(row['if_broken'])} |")
    out += ["", "## 依頼の項目への対応", "", "| 依頼の項目 | 対応する節 |", "|---|---|"]
    for c in rep["topic_coverage"]:
        out.append(f"| {_cell(c['request'])} | {_cell(c['section_heading'])} |")
    out += ["", "## 注", ""]
    for n in sorted(a.footnotes):
        fids = a.note_fids.get(n, [])
        sources = []
        for f in fids:
            url = _fact_url(a, f)
            sources.append(f"{_origin_text(a, f)}（<{url}>）" if url and url != _origin_text(a, f) else _origin_text(a, f))
        out.append(f"[{n}] {_line(a.footnotes[n]['text'])} — 出典: {'、'.join(dict.fromkeys(sources))}")
        out.append("")
    out += ["---", "", "## 付録", "", "### A. 論理の地図", ""]
    if any(is_text(q) or isinstance(q, dict) for q in d["naive_questions"]):
        out.append("素朴な問い:")
        for q in d["naive_questions"]:
            text = q if isinstance(q, str) else _line(q.get("question", ""))
            ans = "" if isinstance(q, str) or not is_text(q.get("answer")) else f" → {_line(q['answer'])}"
            out.append(f"- {_line(text)}{ans}")
        out.append("")
    for sid in sorted(a.steps, key=lambda x: int(x[1:])):
        s, alt = a.steps[sid], a.steps[sid]["rejected_alternative"]
        solo = " ［単独出典］" if sid in solo_steps else ""
        out += [f"#### {sid} {_line(s['question'])}", "", f"- 結論: {_line(s['conclusion'])}",
                f"- 根拠の事実: {_fid_list(a, a.step_fids.get(sid))}{solo}",
                f"- 前提: {_fid_list(a, s.get('assumption_ids'))}",
                f"- 退けた対立説明: {_line(alt['name'])} — 最も強い主張: {_line(alt['strongest_case'])} — 退けた理由: {_line(alt['why_rejected'])}", ""]
    out.append("インサイト:")
    for iid in sorted(a.insights, key=lambda x: int(x[1:])):
        it = a.insights[iid]
        solo = " ［単独出典］" if iid in solo_insights else ""
        out.append(f"- {iid}（{it['level']}・{it['status']}・{it['closure']}）{_line(it['statement'])} 根拠: {_fid_list(a, it.get('fact_ids'))}{solo}")
    out += ["", "### B. 理論・枠組みと予測判定表", ""]
    if a.preds:
        out += ["| 枠組み | 予測 | 内容 | 登録 | 判定 |", "|---|---|---|---|---|"]
        for m in d["frameworks"]:
            for p in m.get("predictions", []):
                out.append(f"| {m['id']} {_cell(m['name'])} | {p['pid']} | {_cell(p['statement'])} | {p['registered']} | {p['verdict']} |")
    else:
        out.append("（理論の枠組みの登録なし）")
    out += ["", "### C. 出典系統と原文行の対応表", "", "| 事実 | 内容 | 出典系統 | 種別 | 原文の行 |", "|---|---|---|---|---|"]
    for fid in sorted(a.facts, key=lambda x: int(x[1:])):
        f = a.facts[fid]
        q = f["quote"]
        loc = _quote_loc(a, q)
        out.append(f"| {fid} | {_cell(f['claim'])} | {_cell(a.origins[fid])} | {f['source_type']} | {_cell(loc)}（照合済み） |")
    audit = d["audit"]
    out += ["", "### D. 独立監査ログ", "", f"- 監査の文脈: {audit['auditor_context']}"]
    for f in audit["findings"]:
        if isinstance(f, str):
            out.append(f"- {_line(f)}")
        else:
            res = f" → {_line(f['resolution'])}" if is_text(f.get("resolution")) else ""
            out.append(f"- {_line(f.get('id') or '指摘')}: {_line(f['finding'])}{res}")
    return "\n".join(out).rstrip("\n") + "\n"


# --- insight.html --------------------------------------------------------------
# imozuru の palette.py の色見本のうち、このページが使う分の写し。
# Why: imozuru 側を import すると skills/imogui/ だけをコピーしたときに動かない。
# 値を直接書き足さないための表で、tests/test_imogui.py が palette.py と1つずつ突き合わせて食い違いを見つける
SWATCH = {
    "ivory-1": "oklch(0.98 0.015 88)", "ivory-2": "oklch(0.94 0.025 85)", "ivory-4": "oklch(0.89 0.06 85)",
    "ivory-5": "oklch(0.82 0.03 80)", "sumi-1": "oklch(0.25 0.04 58)", "sumi-3": "oklch(0.44 0.03 60)",
    "amber-dark": "oklch(0.47 0.1 65)", "cork": "oklch(0.42 0.055 62)", "brass": "oklch(0.7 0.09 82)",
    "umbra": "oklch(0.08 0.02 50)", "glass": "oklch(1 0 0)", "walnut-2": "oklch(0.21 0.03 50)",
}
# 紙の上の役割（palette.DOC_LIGHT と、skin.py の SKIN_VARS と同じ割り当て）
ROLES = {"bg": "ivory-2", "ink": "sumi-1", "sub": "sumi-3", "accent": "amber-dark", "card": "ivory-1", "line": "ivory-5",
         "hit": "ivory-4", "cork": "cork", "umbra": "umbra", "glass": "glass", "brass": "brass",
         "pin-dark": "walnut-2", "on-cork": "ivory-5"}

# 質感の PNG は、隣の imozuru スキルのものがあれば使う。無ければ平らな色のまま
ASSETS = Path(__file__).resolve().parent.parent.parent / "imozuru" / "assets"
MAX_TEXTURE_BYTES = 3 * 1024 * 1024


def _data_uri(name: str) -> str | None:
    png = ASSETS / f"{name}.png"
    try:
        if not png.is_file() or png.stat().st_size > MAX_TEXTURE_BYTES:
            return None
        raw = png.read_bytes()
    except OSError:
        return None
    # 置き場に PNG でないものが入っていても data: に埋め込まない
    return "data:image/png;base64," + base64.b64encode(raw).decode() if raw.startswith(b"\x89PNG\r\n\x1a\n") else None


FONT_LINK = ('<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=EB+Garamond:wght@400;500'
             '&family=Noto+Serif+JP:wght@400;600&family=Shippori+Mincho:wght@500;700&display=swap">')
CSP_BASE = ("default-src 'none'; style-src 'unsafe-inline' https://fonts.googleapis.com; font-src https://fonts.gstatic.com; "
            "img-src data:; base-uri 'none'; form-action 'none'")

CSS = """
:root{@@VARS@@--head:"Shippori Mincho","Hiragino Mincho ProN","Yu Mincho",serif;--serif:"Noto Serif JP","Hiragino Mincho ProN","Yu Mincho",serif;color-scheme:light}
*{box-sizing:border-box}
html{background:var(--cork)}
body{margin:0;background-color:var(--cork);background-image:@@CORK@@;background-size:240px 240px;color:var(--ink);font-family:var(--serif);line-height:1.85;font-size:16px}
main{max-width:48rem;margin:0 auto;padding:2.4rem max(14px,env(safe-area-inset-right,0px)) 6rem max(14px,env(safe-area-inset-left,0px))}
h1,h2,h3,h4{font-family:var(--head);font-weight:700;letter-spacing:.03em}
.sheet{position:relative;background-color:var(--bg);background-image:@@PAPER@@;color:var(--ink);border-radius:3px;padding:2.4rem 2rem 1.6rem;margin:0 0 2.2rem;
box-shadow:0 1px 0 color-mix(in oklch,var(--glass) 50%,transparent) inset,0 0 0 1px color-mix(in oklch,var(--umbra) 16%,transparent),0 1px 2px color-mix(in oklch,var(--umbra) 45%,transparent)}
.sheet::before{content:"";position:absolute;top:8px;left:50%;width:16px;height:16px;margin-left:-8px;border-radius:50%;z-index:1;
background:radial-gradient(circle at 35% 30%,color-mix(in oklch,var(--glass) 80%,transparent),var(--brass) 45%,var(--pin-dark) 100%);box-shadow:1px 2px 2px color-mix(in oklch,var(--umbra) 55%,transparent)}
.sheet::after{content:"";position:absolute;left:3px;right:3px;top:100%;height:9px;pointer-events:none;
background:radial-gradient(farthest-side at 0 0,color-mix(in oklch,var(--umbra) 50%,transparent),transparent) left top/44px 9px no-repeat,
radial-gradient(farthest-side at 100% 0,color-mix(in oklch,var(--umbra) 50%,transparent),transparent) right top/44px 9px no-repeat}
.sheet>:first-child{margin-top:0}
h1{font-size:1.6rem;line-height:1.35;margin:0 0 .65rem}
h2{font-size:1.2rem;margin:0 0 .65rem;padding-bottom:.28rem;border-bottom:1px solid var(--line)}
h3{font-size:1.02rem;margin:1.2rem 0 .35rem}h4{font-size:.95rem;margin:1rem 0 .25rem}
p{margin:.6rem 0}ul,ol{padding-left:1.3rem;margin:.45rem 0}li{margin:.22rem 0;overflow-wrap:anywhere}
dl.meta{display:grid;grid-template-columns:max-content 1fr;gap:.18rem 1rem;font-size:.85rem;color:var(--sub);margin:.4rem 0 1.15rem}
dl.meta dt{font-weight:600}dl.meta dd{margin:0;overflow-wrap:anywhere}
.lead{font-size:1.06rem;padding:.35rem 0 .65rem;margin-bottom:.75rem;border-bottom:1px solid var(--line)}
a{color:var(--accent);overflow-wrap:anywhere}
a:focus-visible,summary:focus-visible{outline:2px solid var(--accent);outline-offset:2px;border-radius:2px}
a.fn{font-size:.72em;vertical-align:super;text-decoration:none;padding:0 .14em;font-family:ui-monospace,"Cascadia Code",monospace;font-variant-numeric:tabular-nums}
.solo{display:inline-block;font-size:.72rem;border:1px dashed var(--sub);color:var(--sub);border-radius:3px;padding:0 .42rem;margin-left:.4rem;vertical-align:middle;white-space:nowrap}
.tablewrap{overflow-x:auto;-webkit-overflow-scrolling:touch;margin:.6rem 0}
table{border-collapse:collapse;font-size:.85rem;min-width:100%;font-variant-numeric:tabular-nums}
th,td{border-bottom:1px solid var(--line);padding:.38rem .52rem;text-align:left;vertical-align:top;overflow-wrap:anywhere}
th{font-weight:600;color:var(--sub);white-space:nowrap}
@media (max-width:600px){table{min-width:34rem}td{min-width:4.5em}}
details{margin:.3rem 0}
summary{cursor:pointer}
details>summary{list-style:none}details>summary::-webkit-details-marker{display:none}
details>summary::before{content:"";display:inline-block;width:0;height:0;margin-right:.5em;vertical-align:.08em;border-style:solid;border-width:.32em 0 .32em .5em;border-color:transparent transparent transparent currentColor;transition:transform .25s cubic-bezier(.2,.8,.2,1)}
details[open]>summary::before{transform:rotate(90deg)}
@media (prefers-reduced-motion:reduce){details>summary::before{transition:none}}
ol.notes{list-style:none;padding:0}
ol.notes>li{border-top:1px solid var(--line);padding:.4rem 0}
details.app{border-top:1px solid var(--line);padding:.55rem 0}
details.app>summary{font-family:var(--head);font-weight:700}
figure.quote{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:.9rem 1.05rem;margin:.8rem 0}
blockquote{margin:0;padding-left:.9rem;border-left:3px solid var(--accent);white-space:pre-wrap}
figcaption{margin-top:.55rem;font-size:.8rem;color:var(--sub);display:flex;flex-wrap:wrap;gap:.5rem}
code{font-family:ui-monospace,"Cascadia Code",monospace;font-size:.78rem}
pre{white-space:pre-wrap;overflow-wrap:anywhere;font-size:.78rem;line-height:1.6;max-height:22rem;overflow:auto;margin:.4rem 0 0}
pre span{display:block}pre span.hit{background:var(--hit)}
pre b{display:inline-block;min-width:3em;color:var(--sub);font-weight:400;font-variant-numeric:tabular-nums}
.quiet{color:var(--sub);font-size:.82rem}
footer{color:var(--on-cork);font-size:.8rem}
html::-webkit-scrollbar{width:10px;height:10px}
html::-webkit-scrollbar-track,html::-webkit-scrollbar-corner{background:var(--cork)}
html::-webkit-scrollbar-button,.sheet pre::-webkit-scrollbar-button,.sheet .tablewrap::-webkit-scrollbar-button{display:none;width:0;height:0}
html::-webkit-scrollbar-thumb{background:color-mix(in oklch,var(--on-cork) 42%,transparent);border-radius:999px;border:2px solid transparent;background-clip:padding-box}
html::-webkit-scrollbar-thumb:hover{background-color:color-mix(in oklch,var(--brass) 70%,var(--on-cork))}
html::-webkit-scrollbar-thumb:active{background-color:var(--brass)}
.sheet pre::-webkit-scrollbar,.sheet .tablewrap::-webkit-scrollbar{width:8px;height:8px}
.sheet pre::-webkit-scrollbar-track,.sheet .tablewrap::-webkit-scrollbar-track,.sheet pre::-webkit-scrollbar-corner,.sheet .tablewrap::-webkit-scrollbar-corner{background:transparent}
.sheet pre::-webkit-scrollbar-thumb,.sheet .tablewrap::-webkit-scrollbar-thumb{background:color-mix(in oklch,var(--sub) 32%,transparent);border-radius:999px;border:2px solid transparent;background-clip:padding-box}
.sheet pre::-webkit-scrollbar-thumb:hover,.sheet .tablewrap::-webkit-scrollbar-thumb:hover{background-color:color-mix(in oklch,var(--sub) 58%,transparent)}
@supports not selector(::-webkit-scrollbar){html{scrollbar-width:thin;scrollbar-color:color-mix(in oklch,var(--on-cork) 48%,transparent) var(--cork)}.sheet pre,.sheet .tablewrap{scrollbar-width:thin;scrollbar-color:color-mix(in oklch,var(--sub) 38%,transparent) transparent}}
@media (max-width:600px){.sheet{padding:2.1rem 1.1rem 1.2rem}main{padding-top:1.6rem}}
@media print{
@page{margin:14mm 12mm}
html,body{background:none!important}
main{max-width:none;padding:0}
.sheet{background:none!important;box-shadow:none!important;border-radius:0;padding:0!important;margin:0 0 9mm}
.sheet::before,.sheet::after,.imz-hud,figure.quote>details{display:none!important}
figure.quote,tr{break-inside:avoid}
h1,h2,h3,h4{break-after:avoid}
a{color:inherit;text-decoration:none}
.hit{-webkit-print-color-adjust:exact;print-color-adjust:exact}
}
@media (prefers-reduced-motion:reduce){*{scroll-behavior:auto!important;transition:none!important;animation:none!important}}
"""

# 注への移動で、閉じている注の <details> を開く。印刷の間は注の <details> だけを開き（付録と原文前後は長いため閉じたまま）、
# 終わったら戻す。JS が無くても、注の見出し（本文）までは移動でき、原文の引用は <details> を押して開ける
SCRIPT = ("(function(){function o(){var h='';try{h=decodeURIComponent(location.hash.slice(1))}catch(e){return}"
          "var e=h&&document.getElementById(h);if(e&&e.tagName==='DETAILS')e.open=true}"
          "addEventListener('hashchange',o);document.addEventListener('click',function(v){"
          "var a=v.target.closest&&v.target.closest('a.fn');if(a)setTimeout(o,0)});o();"
          "var s=[];addEventListener('beforeprint',function(){document.querySelectorAll('ol.notes>li>details:not([open])')"
          ".forEach(function(d){d.open=true;s.push(d)})});addEventListener('afterprint',function(){"
          "s.forEach(function(d){d.open=false});s=[]})})();")


# skills/imozuru/scripts/skin.py の FRAME_JS と同じ働きの写し（imozuru を import しないため、ここに持つ）。
# ダッシュボードの枠（iframe）に開かれたときだけ、指の位置と引っぱって更新の量を親へ送る。
# 枠の上の指の動きは親に届かず、横に引いて一覧を開く操作や、引っぱって更新が効かなかった。
# 横にスクロールできる表と原文の枠の上で始めた操作は送らない（そちらに譲る）。
FRAME_JS = ("(function(){if(window.parent===window)return;var on=false,mode='',x0=0,y0=0,top=false;"
            "function post(o){o.imz='touch';parent.postMessage(o,'*')}"
            "function send(k,e){var p=e.changedTouches[0];post({type:k,x:p.clientX,y:p.clientY})}"
            "addEventListener('touchstart',function(e){var w=e.target.closest&&e.target.closest('.tablewrap,pre');"
            "on=e.touches.length===1&&!(w&&w.scrollWidth>w.clientWidth);mode='';top=scrollY<=0;"
            "if(on){x0=e.touches[0].clientX;y0=e.touches[0].clientY;send('down',e)}},{passive:true});"
            "addEventListener('touchmove',function(e){if(!on)return;var p=e.touches[0],dx=p.clientX-x0,dy=p.clientY-y0;"
            "if(!mode&&Math.hypot(dx,dy)>=10){mode=top&&dy>0&&Math.abs(dy)>Math.abs(dx)?'pull':'free';if(mode==='pull')y0=p.clientY}"
            "if(mode==='pull'){if(e.cancelable)e.preventDefault();post({type:'pull',dy:p.clientY-y0})}else send('move',e)},{passive:false});"
            "function up(e){if(!on)return;on=false;if(mode==='pull')post({type:'pullend'});else send('up',e)}"
            "addEventListener('touchend',up,{passive:true});addEventListener('touchcancel',up,{passive:true})})();")
# CSP は 1 本のスクリプトの中身のハッシュで許すので、2 つを 1 つに連ねる
PAGE_SCRIPT = SCRIPT + FRAME_JS


def _css() -> str:
    vars_ = "".join(f"--{k}:{SWATCH[v]};" for k, v in ROLES.items())
    css = CSS.replace("@@VARS@@", vars_)
    for name, token in (("cork", "@@CORK@@"), ("paper", "@@PAPER@@")):
        uri = _data_uri(name)
        css = css.replace(token, f'url("{uri}")' if uri else "none")
    return css


_RTL = frozenset({"ar", "he", "fa", "ur"})


def _lang_attr(text: str) -> str:
    """外国語の引用に付ける lang。ページは lang="ja" で、名乗らない外国語は日本語の書体と読み上げで扱われるため"""
    if re.search(r"[\u0600-\u06ff]", text):
        return ' lang="ar" dir="auto"'
    if re.search(r"[\u0590-\u05ff]", text):
        return ' lang="he" dir="auto"'
    if re.search(r"[\uac00-\ud7af]", text):
        return ' lang="ko"'
    if re.search(r"[\u0400-\u04ff]", text):
        return ' lang="ru"'
    if re.search(r"[\u3040-\u30ff]", text):
        return ""
    if re.search(r"[\u4e00-\u9fff]", text):
        return ' lang="zh"'
    return ' lang="en"' if re.search(r"[A-Za-z\u00c0-\u024f]", text) else ""


def _esc(s) -> str:
    return html.escape(str(s), quote=True)


def _paragraph(text: str, notes: dict, seen: set) -> str:
    """段落。[n] は、定義のある注へのリンクにする（エスケープした後で置き換えるので、本文の HTML は効かない）"""
    def link(m: re.Match) -> str:
        n = int(m.group(1))
        if n not in notes:
            return m.group(0)
        ident = "" if n in seen else f' id="ref-{n}"'
        seen.add(n)
        return f'<a class="fn" href="#fn-{n}"{ident}>[{n}]</a>'
    return "<p>" + FOOTNOTE_CALL.sub(link, _esc(text.strip())).replace("\n", "<br>") + "</p>"


def _table(head: list[str], rows: list[list[str]]) -> str:
    """セルは組み終わった HTML（呼び出し側でエスケープする）"""
    return ('<div class="tablewrap"><table><thead><tr>' + "".join(f"<th>{h}</th>" for h in head) + "</tr></thead><tbody>"
            + "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows) + "</tbody></table></div>")


def _quote_html(a: Analysis, fid: str) -> str:
    f, (ctx, c0) = a.facts[fid], a.context[fid]
    q = f["quote"]
    last = q["line"] if q.get("end") is None else q["end"]
    loc = _quote_loc(a, q)
    hit = range(q["line"], last + 1)
    # 原文の行には、見えない制御・Bidi の上書きが混じりうる（表示と実体がずれる）。\uXXXX の文字にして出す
    lines = "".join(f'<span class="{"hit" if c0 + i in hit else ""}"><b>{c0 + i}</b> {_esc(visible(t, keep_tab=True))}</span>'
                    for i, t in enumerate(ctx) if t.strip())
    meta = [f"<code>{_esc(loc)}</code>", f"<span>{_esc(f['source_type'])}</span>"]
    url = _fact_url(a, fid)
    if url:
        meta.append(f'<a href="{_esc(url)}" target="_blank" rel="noopener noreferrer">元のページを開く</a>')
    else:
        meta.append(f"<span>{_esc(_origin_text(a, fid))}</span>")
    return (f'<figure class="quote"><blockquote{_lang_attr(q["text"])}>{_esc(q["text"])}</blockquote>'
            f'<figcaption>{" ".join(meta)}</figcaption>'
            f'<details><summary>前後を読む（{c0}〜{c0 + len(ctx) - 1}行）</summary><pre{_lang_attr(" ".join(ctx))}>{lines}</pre></details></figure>')


def render_html(a: Analysis) -> str:
    d, rep = a.data, a.data["report"]
    notes, seen = a.footnotes, set()
    solo_steps, solo_insights = a.single_steps(), a.single_insights()
    solo = '<span class="solo">単独出典</span>'
    extra_dl = ""
    if a.topics:
        extra_dl += f'<dt>対象トピック</dt><dd>{_esc(", ".join(a.topics))}</dd>'
    if a.category:
        extra_dl += f'<dt>カテゴリ</dt><dd>{_esc(a.category)}</dd>'
    body = [f'<section class="sheet"><h1>{_esc(d["title"])}</h1><dl class="meta">'
            f'<dt>調査日</dt><dd>{_esc(d["date"])}</dd><dt>対象期間</dt><dd>{_esc(d["period"])}</dd>'
            f'<dt>プロファイル</dt><dd>{_esc(d["profile"])}</dd>{extra_dl}<dt>中心の機構</dt><dd>{_esc(d["thesis"]["core_mechanism"])}</dd></dl>'
            f'<h2>要約</h2><div class="lead">{_paragraph(rep["summary"]["answer"], notes, seen)}</div><ul>'
            + "".join(f"<li>{_paragraph(p, notes, seen)[3:-4]}</li>" for p in rep["summary"]["key_points"]) + "</ul>"]
    if rep["summary"].get("next"):
        body.append("<h3>次に見るもの</h3><ul>" + "".join(f"<li>{_paragraph(p, notes, seen)[3:-4]}</li>" for p in rep["summary"]["next"]) + "</ul>")
    body.append("</section>")
    for s in rep["sections"]:
        body.append(f'<section class="sheet"><h2>{_esc(s["heading"])}</h2>'
                    + "".join(_paragraph(p, notes, seen) for p in s["paragraphs"]) + "</section>")
    assumptions = [r for r in d["assumptions"] if isinstance(r, dict) and r.get("id") in a.assumptions]
    body.append('<section class="sheet"><h2>前提と覆しうるもの</h2>' + _table(
        ["前提", "通説か", "状態", "崩れたときの結論変化"],
        [[_esc(r["statement"]), "通説" if r["is_conventional"] else "独自", _esc(r.get("status") or "未確認"), _esc(r["if_broken"])]
         for r in assumptions]) + "<h2>依頼の項目への対応</h2>"
        + _table(["依頼の項目", "対応する節"], [[_esc(c["request"]), _esc(c["section_heading"])] for c in rep["topic_coverage"]]) + "</section>")
    items = []
    for n in sorted(notes):
        figures = "".join(_quote_html(a, f) for f in a.note_fids.get(n, []))
        items.append(f'<li><details id="fn-{n}"><summary><b>[{n}]</b> {_esc(notes[n]["text"])}</summary>{figures}'
                     f'<p class="quiet"><a href="#ref-{n}">本文へ戻る</a></p></details></li>')
    body.append('<section class="sheet"><h2>注</h2><ol class="notes">' + "".join(items) + "</ol></section>")
    # 付録（既定で折りたたむ）
    nq = []
    for q in d["naive_questions"]:
        text = q if isinstance(q, str) else q.get("question", "")
        ans = "" if isinstance(q, str) or not is_text(q.get("answer")) else f" → {_esc(q['answer'])}"
        nq.append(f"<li>{_esc(text)}{ans}</li>")
    steps = []
    for sid in sorted(a.steps, key=lambda x: int(x[1:])):
        s, alt = a.steps[sid], a.steps[sid]["rejected_alternative"]
        steps.append([f"{_esc(sid)} {_esc(s['question'])}" + (solo if sid in solo_steps else ""), _esc(s["conclusion"]),
                      _esc(_fid_list(a, a.step_fids.get(sid))), _esc(_fid_list(a, s.get("assumption_ids"))),
                      f"<b>{_esc(alt['name'])}</b><br>最も強い主張: {_esc(alt['strongest_case'])}<br>退けた理由: {_esc(alt['why_rejected'])}"])
    insights = "".join(
        f"<li>{_esc(iid)}（{_esc(it['level'])}・{_esc(it['status'])}・{_esc(it['closure'])}）{_esc(it['statement'])} "
        f"根拠: {_esc(_fid_list(a, it.get('fact_ids')))}{solo if iid in solo_insights else ''}</li>"
        for iid, it in sorted(a.insights.items(), key=lambda kv: int(kv[0][1:])))
    preds = [[f"{_esc(m['id'])} {_esc(m['name'])}", _esc(p["pid"]), _esc(p["statement"]), _esc(p["registered"]), _esc(p["verdict"])]
             for m in d["frameworks"] if isinstance(m, dict) for p in m.get("predictions", []) if isinstance(p, dict)]
    origins = []
    for fid in sorted(a.facts, key=lambda x: int(x[1:])):
        f = a.facts[fid]
        q = f["quote"]
        origins.append([_esc(fid), _esc(f["claim"]), _esc(a.origins[fid]), _esc(f["source_type"]),
                        _esc(_quote_loc(a, q)) + "（照合済み）"])
    audit = d["audit"]
    findings = "".join(
        "<li>" + (_esc(f) if isinstance(f, str) else _esc(f.get("id") or "指摘") + "：" + _esc(f["finding"])
                  + (f" → {_esc(f['resolution'])}" if is_text(f.get("resolution")) else "")) + "</li>" for f in audit["findings"])
    body.append(
        '<section class="sheet"><h2>付録</h2>'
        '<details class="app"><summary>A. 論理の地図</summary>'
        + (f"<h4>素朴な問い</h4><ul>{''.join(nq)}</ul>" if nq else "")
        + _table(["問い", "結論", "根拠の事実", "前提", "退けた対立説明"], steps) + f"<h4>インサイト</h4><ul>{insights}</ul></details>"
        '<details class="app"><summary>B. 理論・枠組みと予測判定表</summary>'
        + (_table(["枠組み", "予測", "内容", "登録", "判定"], preds) if preds else '<p class="quiet">理論の枠組みの登録なし</p>') + "</details>"
        '<details class="app"><summary>C. 出典系統と原文行の対応表</summary>'
        + _table(["事実", "内容", "出典系統", "種別", "原文の行"], origins) + "</details>"
        f'<details class="app"><summary>D. 独立監査ログ</summary><p>監査の文脈: {_esc(audit["auditor_context"])}</p><ul>{findings}</ul></details></section>')
    if a.cross_topic:
        footer_loc = f"原文は対象トピック（{_esc(', '.join(a.topics))}）の各 sources/ にある。"
    else:
        footer_loc = f"原文はこのページと同じ場所の {_esc(visible(a.sources_label))}/ にある。"
    body.append(f"<footer>imogui が、原文の照合を通った統合から組んだページ。{footer_loc}</footer>")
    digest = "'sha256-" + base64.b64encode(hashlib.sha256(PAGE_SCRIPT.encode()).digest()).decode() + "'"
    icon = _data_uri("favicon")
    snap_meta = (f'<meta name="imogui-sources-snapshot" content="{_esc(a.sources_snapshot)}">'
                 if a.sources_snapshot else "")
    topics_meta = f'<meta name="imogui-topics" content="{_esc(",".join(a.topics))}">' if a.topics else ""
    cat_meta = f'<meta name="imogui-category" content="{_esc(a.category)}">' if a.category else ""
    head = (f'<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">'
            f'<meta http-equiv="Content-Security-Policy" content="{CSP_BASE}; script-src {digest}">'
            f'<meta name="format-detection" content="telephone=no">{snap_meta}{topics_meta}{cat_meta}'
            f"<title>{_esc(d['title'])}</title>"
            + (f'<link rel="icon" type="image/png" href="{icon}">' if icon else "")
            + f"{FONT_LINK}<style>{_css()}</style>")
    return f'<!doctype html>\n<html lang="ja"><head>{head}</head>\n<body><main>\n' + "\n".join(body) + f"\n</main><script>{PAGE_SCRIPT}</script></body></html>\n"


# --- CLI -----------------------------------------------------------------------
def skeleton(topics: list[str] | None = None, category: str | None = None) -> dict:
    """init が書く最小の骨組み。空欄のままなら check は FAIL する（埋めてから通す）"""
    sk: dict = {
        "schema_version": SCHEMA_VERSION, "title": "", "question": "", "profile": "standard",
        "date": datetime.date.today().isoformat(), "period": "",
    }
    if topics:
        sk["topics"] = list(topics)
    if category:
        sk["category"] = category
    sk.update({
        "thesis": {"statement": "", "core_mechanism": ""},
        "naive_questions": [], "frameworks": [], "facts": [], "insights": [], "assumptions": [], "steps": [],
        "audit": {"auditor_context": "", "findings": []},
        "report": {"summary": {"answer": "", "key_points": [], "next": []}, "sections": [], "footnotes": [], "topic_coverage": []},
    })
    return sk


# --- 第2層: shelf.json（論理階層フォルダリング）と catalog（使い回し確認） -------------
def _research_root(path_arg: str) -> Path:
    root = Path(path_arg)
    if not root.is_dir():
        raise CliError(f"research_dir が無い: {path_arg}")
    return real(root)


def _shelf_path(research_real: Path) -> Path:
    raw = research_real / SHELF_FILENAME
    if os.path.islink(raw):
        raise CliError(f"{SHELF_FILENAME} が symlink（リンク先には読み書きしない）")
    resolved = real(raw)
    if resolved.parent != research_real or resolved.is_dir():
        raise CliError(f"{SHELF_FILENAME} のパスが使えない")
    return raw


def _validate_shelf(data: dict) -> dict:
    if not isinstance(data, dict) or data.get("schema_version") != SHELF_VERSION or type(data.get("schema_version")) is not int:
        raise CliError(f"{SHELF_FILENAME} の schema_version は {SHELF_VERSION}（整数）である必要がある")
    cats = data.get("categories")
    if not isinstance(cats, dict):
        raise CliError(f"{SHELF_FILENAME} の categories はオブジェクトである必要がある")
    cleaned: dict[str, dict] = {}
    for cid, entry in cats.items():
        if not valid_slug(cid) or cid in RESERVED_SLUGS:
            raise CliError(f"{SHELF_FILENAME}: カテゴリ ID が使えない: {cid!r}")
        if not isinstance(entry, dict) or not is_text(entry.get("name")) or unsafe_text(entry["name"]):
            raise CliError(f"{SHELF_FILENAME}: categories[{cid}].name が不正")
        parent = entry.get("parent")
        if parent is not None and not valid_slug(parent):
            raise CliError(f"{SHELF_FILENAME}: categories[{cid}].parent が不正")
        summary = entry.get("summary", "")
        if not isinstance(summary, str) or unsafe_text(summary):
            raise CliError(f"{SHELF_FILENAME}: categories[{cid}].summary が不正")
        topics = entry.get("topics", [])
        if not isinstance(topics, list) or not all(valid_slug(t) and t not in RESERVED_SLUGS for t in topics):
            raise CliError(f"{SHELF_FILENAME}: categories[{cid}].topics が不正")
        insights = entry.get("insights", [])
        if not isinstance(insights, list) or not all(valid_slug(i) for i in insights):
            raise CliError(f"{SHELF_FILENAME}: categories[{cid}].insights が不正")
        cleaned[cid] = {
            "name": entry["name"].strip(),
            "parent": parent,
            "summary": summary.strip(),
            "topics": list(dict.fromkeys(topics)),
            "insights": list(dict.fromkeys(insights)),
        }
    # 先に全カテゴリの親の存在を確認してから循環参照を辿る（未検査の祖父母による KeyError を防ぐ）
    for cid, entry in cleaned.items():
        if entry["parent"] is not None and entry["parent"] not in cleaned:
            raise CliError(f"{SHELF_FILENAME}: categories[{cid}].parent {entry['parent']!r} が存在しない")
    for cid, entry in cleaned.items():
        seen = {cid}
        cur = entry["parent"]
        while cur is not None:
            if cur in seen:
                raise CliError(f"{SHELF_FILENAME}: カテゴリ {cid} の親参照が循環している")
            seen.add(cur)
            cur = cleaned[cur]["parent"]
    return {"schema_version": SHELF_VERSION, "categories": cleaned}


def load_shelf(research_real: Path, *, required: bool = False) -> dict:
    path = _shelf_path(research_real)
    if not path.is_file():
        if required:
            raise CliError(f"{SHELF_FILENAME} が無い（先に shelf init を実行）")
        return {"schema_version": SHELF_VERSION, "categories": {}}
    return _validate_shelf(load_synthesis(path))


def list_research_topics(research_real: Path) -> list[str]:
    """research_real 直下の調査トピック名一覧（隠しフォルダ・symlink・insights/ を除く）。"""
    out = []
    for p in sorted(research_real.iterdir()):
        if p.name.startswith(".") or p.name in RESERVED_SLUGS or os.path.islink(p):
            continue
        if p.is_dir() and valid_slug(p.name):
            out.append(p.name)
    return out


def _insight_meta_from_html(path: Path) -> tuple[str | None, list[str]]:
    if os.path.islink(path) or not path.is_file():
        return None, []
    try:
        # 日本語 slug 50 件やアイコンを含んでもメタタグが切れないよう上限 64 KiB まで読み、</head> または <style> で切る
        with io.FileIO(path, "rb") as f:
            raw = f.read(65536).decode("utf-8", errors="replace")
    except OSError:
        return None, []
    cut = raw.lower().find("<style")
    head = raw[:cut] if cut >= 0 else raw.split("</head>", 1)[0]
    sm = SNAPSHOT_META_RE.search(head)
    tm = TOPICS_META_RE.search(head)
    topics = [t for t in (tm.group(1).split(",") if tm and tm.group(1) else []) if valid_slug(t)]
    return (sm.group(1) if sm else None), topics


def collect_catalog(research_real: Path) -> dict:
    """既存の全 imogui 洞察と shelf.json の階層カテゴリ・未分類トピックを集計する（Step 0 の使い回し確認用）。"""
    shelf = load_shelf(research_real, required=False)
    all_topics = list_research_topics(research_real)
    assigned: set[str] = set()
    for c in shelf["categories"].values():
        assigned.update(c["topics"])
    unassigned = [t for t in all_topics if t not in assigned]

    insights: list[dict] = []
    # 1) <research_dir>/insights/<slug>/（横断・親カテゴリの洞察）
    ins_root = research_real / INSIGHTS_DIRNAME
    if ins_root.is_dir() and not os.path.islink(ins_root):
        for d in sorted(ins_root.iterdir()):
            if d.name.startswith(".") or os.path.islink(d) or not d.is_dir() or not valid_slug(d.name):
                continue
            synth_p = d / "synthesis.json"
            html_p = d / "insight.html"
            if not (synth_p.is_file() or html_p.is_file()):
                continue
            entry = _catalog_entry(research_real, d, d.name, f"{INSIGHTS_DIRNAME}/{d.name}", cross=True)
            insights.append(entry)
    # 2) <research_dir>/<topic>/insight.html（単一トピック直下）
    for t in all_topics:
        d = research_real / t
        if (d / "insight.html").is_file() and not os.path.islink(d / "insight.html"):
            insights.append(_catalog_entry(research_real, d, t, t, cross=False))
    return {
        "research_dir": str(research_real),
        "insights": insights,
        "categories": shelf["categories"],
        "topic_count": len(all_topics),
        "unassigned_topics": unassigned,
    }


def _catalog_entry(research_real: Path, d: Path, slug: str, location: str, *, cross: bool) -> dict:
    meta: dict = {"slug": slug, "location": location, "cross_topic": cross,
                  "title": "", "question": "", "thesis": "", "date": "", "category": None,
                  "topics": [] if cross else [slug], "has_html": (d / "insight.html").is_file() and not os.path.islink(d / "insight.html"),
                  "stale": False, "missing_topics": []}
    synth_p = d / "synthesis.json"
    if synth_p.is_file() and not os.path.islink(synth_p):
        try:
            sdata = normalize_compat(load_synthesis(synth_p))
            meta["title"] = sdata.get("title", "") if isinstance(sdata.get("title"), str) else ""
            meta["question"] = sdata.get("question", "") if isinstance(sdata.get("question"), str) else ""
            th = sdata.get("thesis")
            if isinstance(th, dict) and isinstance(th.get("statement"), str):
                meta["thesis"] = th["statement"]
            meta["date"] = sdata.get("date", "") if isinstance(sdata.get("date"), str) else ""
            if valid_slug(sdata.get("category")):
                meta["category"] = sdata["category"]
            if cross and isinstance(sdata.get("topics"), list):
                meta["topics"] = list(dict.fromkeys(
                    t for t in sdata["topics"] if valid_slug(t) and t not in RESERVED_SLUGS
                ))[:50]
        except CliError:
            pass
    snap, html_topics = _insight_meta_from_html(d / "insight.html")
    if cross and not meta["topics"] and html_topics:
        meta["topics"] = list(dict.fromkeys(html_topics))[:50]
    if snap:
        if snap.startswith("v2:") and meta["topics"]:
            smap, probs = resolve_topic_sources(research_real, meta["topics"])
            meta["missing_topics"] = [t for t in meta["topics"] if t not in smap]
            if probs or sources_snapshot_multi(smap) != snap:
                meta["stale"] = True
        elif snap.startswith("v1:") and not cross:
            src_dir = d / "sources"
            if os.path.islink(src_dir) or sources_snapshot(src_dir) != snap:
                meta["stale"] = True
    return meta


class ArgError(Exception):
    """--json が指定されているときの引数エラー。argparse の既定（標準エラーに使い方を出して終了）の代わりに JSON で返す"""


class _Parser(argparse.ArgumentParser):
    def __init__(self, *args, json_errors: bool = False, **kwargs):
        super().__init__(*args, **kwargs)
        self._json_errors = json_errors

    def error(self, message):
        if self._json_errors:
            raise ArgError(message)
        super().error(message)


def build_parser(json_errors: bool = False) -> argparse.ArgumentParser:
    # Why: allow_abbrev=False。`--forc` が `--force` に化けると、上書きの意思を確かめずに消してしまう
    parser = _Parser(prog="imogui", allow_abbrev=False, description=__doc__.split("\n\n")[0], json_errors=json_errors,
                     epilog="終了コード: 0=PASS / 1=検証 FAIL / 2=実行エラー（引数・ファイル・JSON・境界）")
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init", allow_abbrev=False, help="最小の synthesis.json の骨組みを書く", json_errors=json_errors)
    init.add_argument("topic_dir")
    init.add_argument("--synthesis", help="書き出し先（既定は <topic_dir>/synthesis.json。topic_dir の内側だけ）")
    init.add_argument("--topics", nargs="+", help="複数トピック横断モードの対象トピック一覧")
    init.add_argument("--category", help="紐づけるカテゴリ ID（shelf.json のカテゴリ）")
    init.add_argument("--force", action="store_true", help="既にあるファイルを上書きする")
    for name, helptext in (("check", "検査だけをする（何も書かない）"), ("build", "検査に通れば insight.md と insight.html を書く")):
        p = sub.add_parser(name, allow_abbrev=False, help=helptext, json_errors=json_errors)
        p.add_argument("topic_dir")
        p.add_argument("--synthesis", help="既定は <topic_dir>/synthesis.json")
        p.add_argument("--sources", help="原文の置き場。既定は <topic_dir>/sources")
        p.add_argument("--research-dir", help="複数トピック横断モードで各トピックの sources/ を引く調査置き場")
        p.add_argument("--strict", action="store_true", help="警告も FAIL にする")
        p.add_argument("--json", action="store_true", help="結果を JSON で標準出力へ出す")
    cat = sub.add_parser("catalog", allow_abbrev=False, help="既存の洞察レポートと階層カテゴリを一覧表示（使い回し確認用）", json_errors=json_errors)
    cat.add_argument("research_dir")
    cat.add_argument("--json", action="store_true", help="結果を JSON で標準出力へ出す")
    sh = sub.add_parser("shelf", allow_abbrev=False, help="階層カテゴリ棚（shelf.json）を管理する", json_errors=json_errors)
    sh_sub = sh.add_subparsers(dest="shelf_command", required=True)
    sh_init = sh_sub.add_parser("init", allow_abbrev=False, help="空の shelf.json を作る", json_errors=json_errors)
    sh_init.add_argument("research_dir")
    sh_init.add_argument("--force", action="store_true", help="既にある shelf.json を上書きする")
    sh_set = sh_sub.add_parser("set", allow_abbrev=False, help="カテゴリを作成・更新する（親の付け替え・トピック追加含む）", json_errors=json_errors)
    sh_set.add_argument("research_dir")
    sh_set.add_argument("category_id")
    sh_set.add_argument("--name", help="カテゴリの表示名（新規作成時は必須）")
    sh_set.add_argument("--parent", help="親カテゴリ ID（'none' か空文字で最上位に戻す）")
    sh_set.add_argument("--summary", help="カテゴリの1行説明")
    sh_set.add_argument("--add-topic", action="append", default=[], help="所属させるトピック名（複数指定可）")
    sh_set.add_argument("--remove-topic", action="append", default=[], help="外すトピック名（複数指定可）")
    sh_set.add_argument("--add-insight", action="append", default=[], help="紐づける洞察スラッグ（複数指定可）")
    sh_set.add_argument("--remove-insight", action="append", default=[], help="外す洞察スラッグ（複数指定可）")
    sh_rm = sh_sub.add_parser("remove", allow_abbrev=False, help="カテゴリを削除する", json_errors=json_errors)
    sh_rm.add_argument("research_dir")
    sh_rm.add_argument("category_id")
    sh_tree = sh_sub.add_parser("tree", allow_abbrev=False, help="階層カテゴリと未分類トピックを表示する", json_errors=json_errors)
    sh_tree.add_argument("research_dir")
    sh_tree.add_argument("--json", action="store_true", help="結果を JSON で標準出力へ出す")
    return parser


def _paths(args, sources: bool) -> tuple[Path, Path, Path | None]:
    topic = Path(args.topic_dir)
    if not topic.is_dir():
        raise CliError(f"topic_dir が無い: {args.topic_dir}")
    topic_real = real(topic)
    synth = real(Path(args.synthesis) if args.synthesis else topic / "synthesis.json")
    if not inside(synth, topic_real) or synth == topic_real:
        raise CliError("synthesis が topic_dir の外を指している")
    if not sources:
        return topic_real, synth, None
    src = real(Path(args.sources) if args.sources else topic / "sources")
    if src == topic_real or not src.is_relative_to(topic_real):
        raise CliError("sources が topic_dir の外か topic_dir そのものを指している（外向き symlink を含む）")
    return topic_real, synth, src if src.is_dir() else None


def _output_path(topic_real: Path, name: str) -> Path:
    target = topic_real / name
    if os.path.islink(target):
        raise CliError(f"{name} の書き出し先が symlink のため使えない")
    resolved = real(target)
    if resolved.parent != topic_real or resolved.is_dir():
        raise CliError(f"{name} の書き出し先が使えない（外向き symlink かディレクトリ）")
    return target


def _emit(args, analysis: Analysis, strict: bool, written: list[str] | None = None) -> None:
    failed = analysis.failed(strict)
    if args.json:
        result = {"status": "FAIL" if failed else "PASS", "profile": analysis.profile, "stats": analysis.stats(),
                  "errors": analysis.errors, "warnings": analysis.warnings, "strict": strict}
        if written is not None:
            result["written"] = written
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    for e in analysis.errors:
        print(f"ERROR {e}")
    for w in analysis.warnings:
        print(f"WARN  {w}")
    if analysis.minus_hint:
        print(MINUS_HINT)
    s = analysis.stats()
    print(f"{'FAIL' if failed else 'PASS'}: 事実 {s['facts']} 件（原文照合 {s['quotes_verified']}）・出典系統 {s['origins']}・"
          f"エラー {len(analysis.errors)}・警告 {len(analysis.warnings)}")
    for path in written or []:
        print(f"→ {path}")


def _analyze(args) -> tuple[Analysis, Path]:
    if getattr(args, "research_dir", None) and getattr(args, "sources", None):
        raise CliError("--research-dir と --sources は同時に指定できない")
    if getattr(args, "research_dir", None):
        topic_real, synth, _ = _paths(args, sources=False)
        research_real = _research_root(args.research_dir)
        data = normalize_compat(load_synthesis(synth))
        raw_topics = data.get("topics")
        if not isinstance(raw_topics, list) or not raw_topics:
            raise CliError("--research-dir を使う横断モードでは synthesis.json に topics（1件以上の配列）が必要")
        valid_list = [t for t in raw_topics if isinstance(t, str)]
        smap, probs = resolve_topic_sources(research_real, valid_list)
        return Analysis(data, None, "sources", sources_map=smap, topic_errors=probs).run(), topic_real
    topic_real, synth, src = _paths(args, sources=True)
    data = normalize_compat(load_synthesis(synth))
    label = src.relative_to(topic_real).as_posix() if src is not None else "sources"
    return Analysis(data, src, label).run(), topic_real


def cmd_init(args) -> int:
    """境界の検証を全部終えてから、ディレクトリを作る（境界の外を指したときに、空のディレクトリを残さない）"""
    topic = Path(args.topic_dir)
    topic_real = real(topic)
    synth_raw = Path(args.synthesis) if args.synthesis else topic / "synthesis.json"
    synth = real(synth_raw)
    if not inside(synth, topic_real) or synth == topic_real:
        raise CliError("synthesis が topic_dir の外を指している")
    # Why: 内向きでも symlink には書かない。リンク先（別の成果物）を、骨組みで黙って上書きするため
    if os.path.islink(synth_raw):
        raise CliError("synthesis の書き出し先が symlink（リンク先には書かない）")
    # sources/ は読み取り専用の置き場。ここへ書くと、原文を骨組みで壊せる
    for protected in {topic_real / "sources", real(topic_real / "sources")}:
        if inside(synth, protected):
            raise CliError("synthesis が sources/ の中を指している（原文の置き場には書かない）")
    if synth.parent != topic_real and not synth.parent.is_dir():
        raise CliError("synthesis の置き場のディレクトリが無い")
    if synth.is_dir():
        raise CliError("書き出し先がディレクトリ")
    if os.path.lexists(synth) and not args.force:
        raise CliError(f"{synth.name} が既にある（上書きするなら --force）")
    if args.topics:
        bad = [t for t in args.topics if not valid_slug(t) or t in RESERVED_SLUGS]
        if bad:
            raise CliError(f"--topics に使えない名前がある: {', '.join(bad)}")
    if args.category and not valid_slug(args.category):
        raise CliError(f"--category の識別子が使えない: {args.category!r}")
    topic.mkdir(parents=True, exist_ok=True)
    text = json.dumps(skeleton(topics=args.topics, category=args.category), ensure_ascii=False, indent=2) + "\n"
    if args.force:
        write_atomic_pair([(synth, text)])
    else:
        # 検査から書くまでの間に別のプロセスが作ったファイルを、上書きしない（排他的に作る）
        try:
            fd = os.open(synth, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o666)
        except FileExistsError as e:
            raise CliError(f"{synth.name} が既にある（上書きするなら --force）") from e
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
    print(f"→ {synth}")
    return 0


def cmd_check(args) -> int:
    analysis, _ = _analyze(args)
    _emit(args, analysis, args.strict)
    return 1 if analysis.failed(args.strict) else 0


def cmd_build(args) -> int:
    analysis, topic_real = _analyze(args)
    if analysis.failed(args.strict):
        _emit(args, analysis, args.strict)
        return 1
    md_path, html_path = _output_path(topic_real, "insight.md"), _output_path(topic_real, "insight.html")
    # 両方を組み終えてから書く。組む途中で落ちても、前の insight.* は触らない
    pair = [(md_path, render_md(analysis)), (html_path, render_html(analysis))]
    write_atomic_pair(pair)
    _emit(args, analysis, args.strict, [str(md_path), str(html_path)])
    return 0


def cmd_catalog(args) -> int:
    research_real = _research_root(args.research_dir)
    cat = collect_catalog(research_real)
    if args.json:
        print(json.dumps(cat, ensure_ascii=False, indent=2))
        return 0
    print(f"洞察レポート: {len(cat['insights'])} 件 ／ カテゴリ: {len(cat['categories'])} 件 ／ "
          f"全トピック: {cat['topic_count']} 件（未分類 {len(cat['unassigned_topics'])} 件）")
    for it in cat["insights"]:
        mark = " [原文更新]" if it["stale"] else ""
        tp = f" topics={','.join(it['topics'])}" if it["cross_topic"] else ""
        cg = f" cat={it['category']}" if it["category"] else ""
        print(f"- {it['location']}: {it['title'] or '(題なし)'}{cg}{tp}{mark}")
        if it["question"]:
            print(f"    問い: {it['question']}")
    return 0


def cmd_shelf(args) -> int:
    research_real = _research_root(args.research_dir)
    sub = args.shelf_command
    if sub == "init":
        path = _shelf_path(research_real)
        if os.path.lexists(path) and not args.force:
            raise CliError(f"{SHELF_FILENAME} が既にある（上書きするなら --force）")
        text = json.dumps({"schema_version": SHELF_VERSION, "categories": {}}, ensure_ascii=False, indent=2) + "\n"
        if args.force:
            write_atomic_pair([(path, text)])
        else:
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o666)
            except FileExistsError as e:
                raise CliError(f"{SHELF_FILENAME} が既にある（上書きするなら --force）") from e
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
        print(f"→ {path}")
        return 0

    if sub == "set":
        cid = args.category_id
        if not valid_slug(cid) or cid in RESERVED_SLUGS:
            raise CliError(f"カテゴリ ID が使えない: {cid!r}")
        shelf = load_shelf(research_real, required=False)
        cats = shelf["categories"]
        existing = cats.get(cid)
        if existing is None and not is_text(args.name):
            raise CliError("新規カテゴリの作成には --name が必要")
        entry = dict(existing) if existing else {"name": "", "parent": None, "summary": "", "topics": [], "insights": []}
        if args.name is not None:
            entry["name"] = args.name.strip()
        if args.parent is not None:
            entry["parent"] = None if args.parent in ("", "none", "null") else args.parent
        if args.summary is not None:
            entry["summary"] = args.summary.strip()
        topics = list(entry["topics"])
        for t in args.add_topic:
            if not valid_slug(t) or t in RESERVED_SLUGS:
                raise CliError(f"トピック名が使えない: {t!r}")
            t_raw = research_real / t
            if os.path.islink(t_raw) or not t_raw.is_dir():
                raise CliError(f"トピックが見つからない: {t}")
            if t not in topics:
                topics.append(t)
        for t in args.remove_topic:
            topics = [x for x in topics if x != t]
        entry["topics"] = topics
        insights = list(entry["insights"])
        for ins in args.add_insight:
            if not valid_slug(ins):
                raise CliError(f"洞察スラッグが使えない: {ins!r}")
            if ins not in insights:
                insights.append(ins)
        for ins in args.remove_insight:
            insights = [x for x in insights if x != ins]
        entry["insights"] = insights
        cats[cid] = entry
        validated = _validate_shelf({"schema_version": SHELF_VERSION, "categories": cats})
        path = _shelf_path(research_real)
        write_atomic_pair([(path, json.dumps(validated, ensure_ascii=False, indent=2) + "\n")])
        print(f"→ {path} ({cid}: {entry['name']}, topics={len(entry['topics'])}, insights={len(entry['insights'])})")
        return 0

    if sub == "remove":
        cid = args.category_id
        shelf = load_shelf(research_real, required=True)
        cats = shelf["categories"]
        if cid not in cats:
            raise CliError(f"カテゴリが見つからない: {cid}")
        children = [k for k, v in cats.items() if v["parent"] == cid]
        if children:
            raise CliError(f"子カテゴリ（{', '.join(children)}）が残っているため削除できない。先に親を付け替える")
        del cats[cid]
        path = _shelf_path(research_real)
        write_atomic_pair([(path, json.dumps(shelf, ensure_ascii=False, indent=2) + "\n")])
        print(f"→ {path} ({cid} を削除)")
        return 0

    if sub == "tree":
        shelf = load_shelf(research_real, required=False)
        cats = shelf["categories"]
        all_topics = list_research_topics(research_real)
        assigned = {t for c in cats.values() for t in c["topics"]}
        unassigned = [t for t in all_topics if t not in assigned]
        if args.json:
            print(json.dumps({"categories": cats, "unassigned_topics": unassigned}, ensure_ascii=False, indent=2))
            return 0
        children_map: dict[str | None, list[str]] = {}
        for k, v in cats.items():
            children_map.setdefault(v["parent"], []).append(k)

        def walk(parent_id: str | None, depth: int) -> None:
            for k in sorted(children_map.get(parent_id, [])):
                c = cats[k]
                pad = "  " * depth
                ins_s = f" insights={len(c['insights'])}" if c["insights"] else ""
                print(f"{pad}- {c['name']} ({k}) [topics={len(c['topics'])}{ins_s}]" + (f" — {c['summary']}" if c["summary"] else ""))
                walk(k, depth + 1)

        if cats:
            walk(None, 0)
        else:
            print("（カテゴリ未登録）")
        print(f"未分類トピック: {len(unassigned)} 件")
        return 0

    raise CliError(f"未対応の shelf コマンド: {sub}")


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    want_json = "--json" in argv
    try:
        args = build_parser(json_errors=want_json).parse_args(argv)
        handlers = {"init": cmd_init, "check": cmd_check, "build": cmd_build, "catalog": cmd_catalog, "shelf": cmd_shelf}
        return handlers[args.command](args)
    except ArgError as e:
        msg = f"引数が正しくない: {e}"
    except CliError as e:
        msg = str(e)
    except (OSError, RecursionError) as e:
        msg = f"{type(e).__name__}: {e}"
    except Exception as e:  # noqa: BLE001  想定外の例外も 2 にする。traceback の終了コード 1 は検証 FAIL と取り違えられるため
        msg = f"内部エラー {type(e).__name__}: {e}"
    msg = visible(msg)
    if want_json:
        print(json.dumps({"status": "ERROR", "profile": None, "stats": {}, "errors": [msg], "warnings": []}, ensure_ascii=False, indent=2))
    else:
        print(f"ERROR {msg}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    # 端末の文字コードに無い字（cp932 の à など）で落ちないようにする
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
