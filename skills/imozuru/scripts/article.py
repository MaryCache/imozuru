#!/usr/bin/env python3
"""標準 Markdown の原稿 article.md を、台帳 ledger/ と突き合わせて検査・コンパイルする（v4 の層3）。

本文は、表・見出し・太字・リスト・コードブロックをそのまま使える標準の Markdown で執筆する。検査するのは次の7つ。

1. 生 HTML の禁止  … 本文の <svg>・<script> などは断る（コードの中は対象外）。図は ```chart のブロックだけ
2. 事実の引用      … [^F12] は台帳の活きた事実だけを指す。墓標 ID・未知の ID・手書きの [1] は断る
3. 対立区画        … <!-- rival:R2 --> … <!-- /rival --> が、台帳の活きた対立説明ごとに本文の章の中にある
4. 数値の接地      … 本文全体（表・コード・chart を含む）の数値が、事実の抜き書きか派生式の再計算値にある
5. 内部の言葉の漏れ … 内部 ID の形（F12・D3 など。幅の無い字で割った形も）と仕組みの言葉が、コードの外の本文に出ない
6. chart の接地    … 図の点が、活きた事実・派生式・検証済みの実験（fid・did・xid）を指し、値が抜き書きか再計算値と合う
7. 台帳そのもの    … ledger.verify_ledger の結果をそのまま含める

対立区画の検査は「存在・反対の事実 ID・付録の外」の3つの機械検査だけで、意味が反対か・最強の反対かは監査役が見る。
数値の接地は、小数と単位つきの数（42 ms・30%・100円・$15,000・2.5倍など）が対象で、単位のない整数は対象にしない。
単位つきの数は、値だけでなく単位（%・GB・ms など）も根拠と合うときだけ通す（容量 8 GB は、障害率 8% の根拠にならない）。
根拠にできるのは、事実の抜き書き・派生式の再計算値・検査を通った実験（X<n>）の結果の数。
英字・下線の直後（Qwen2.5・H100）と、英字とハイフンの直後（GPT-5.2）の、単位が付かない数は、製品名の一部として対象にしない。
バージョン番号・日付・URL・引用のマークは数値として扱わない。「Python 3.12」のような語は meta.json の allowed_terms に置く。

使い方（標準ライブラリと、同じフォルダの _core.py・corpus.py・ledger.py・experiment.py だけを使う）:
    article.py check   <topic> [--article パス] [--json]
    article.py compile <topic> [--article パス] [--out パス] [--json]
終了コードは 0=成功、1=Hard Error か読めない、2=引数の使い方（argparse）。

chart ブロックの形（JSON。キーの重複・NaN は断る）:
    {"type": "bar", "title": "題",
     "series": [{"name": "系列", "points": [{"label": "A", "fid": "F1", "value": 42.5}, {"label": "B", "did": "D2", "value": "3"},
                                            {"label": "C", "xid": "X1", "value": "2.5"}]}]}
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import sys
import unicodedata
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _core  # noqa: E402
import experiment  # noqa: E402
import ledger  # noqa: E402

SCHEMA_VERSION = 1
ARTICLE_FILE = "article.md"
COMPILED_FILE = "article-compiled.json"
CHART_TYPES = ("bar", "line", "scatter", "table")
MAX_ARTICLE_BYTES = 8 * 1024 * 1024
MAX_CHART_SERIES = 20
MAX_CHART_POINTS = 200
# 同じ種類の指摘を並べる上限。超えた分は件数だけ載せる
MAX_LISTED = 25

CITATION = re.compile(r"\[\^(F[1-9][0-9]*)\]")
_FOOTNOTE_LIKE = re.compile(r"\[\^[^\]\n]*\]")
_HAND_FOOTNOTE = re.compile(r"(?<![A-Za-z0-9_)\]])\[\d{1,3}\]")
_COMMENT = re.compile(r"<!--(.*?)(-->|\Z)", re.S)
_RIVAL_OPEN = re.compile(r"\s*rival:(R[1-9][0-9]*)\s*")
_RIVAL_CLOSE = re.compile(r"\s*/rival\s*")
_DANGEROUS_TAG = re.compile(
    r"<\s*/?\s*(?:svg|script|iframe|style|object|embed|img|link|meta|base|form|input|button|video|audio|source|"
    r"math|template|frame|frameset|applet)(?![A-Za-z0-9])", re.I)
# タグの属性は改行をまたげる（<a\nhref="...">）。ただし空行はまたげない（_raw_tags で除く）
_GENERIC_TAG = re.compile(r"</?[A-Za-z][A-Za-z0-9-]*(?:\s[^<>]*)?/?>")
# リンク先に許すスキーム。これ以外のスキーム（javascript:・data:・file: など）は、書き方によらず断る
_SAFE_SCHEMES = ("http", "https")
_SCHEME_HEAD = re.compile(r"[a-z][a-z0-9+.-]*:")
_REFERENCE_DEF = re.compile(r"(?m)^ {0,3}\[[^\]\n]+\]:[ \t]*(\S+)")
# 山括弧の中の、空白を含まない連なり。<https://...> だけでなく、実体参照で綴った <&#x6a;avascript:...> も対象にする
_AUTOLINK = re.compile(r"<\s*([^<>\s]+)>")
_APPENDIX_HEADING = re.compile(
    r"(?im)^#{1,6}[ \t]*(?:付録|補遺|参考文献|出典一覧|参考資料|(?:appendix|references|bibliography)(?![A-Za-z]))")
_FENCE_OPEN = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


# ---------------------------------------------------------------------------
# 1. 入出力と検査の入れ物
# ---------------------------------------------------------------------------

class _Findings:
    """指摘の入れ物。errors は Hard Error、warnings は開示するだけの注意。"""

    def __init__(self) -> None:
        self.errors: list[str] = []
        self.warnings: list[str] = []

    def error_list(self, label: str, items: list[str]) -> None:
        """同じ種類の指摘を MAX_LISTED 件までと、超えた件数で追加する。"""
        self.errors += [f"{label}: {item}" for item in items[:MAX_LISTED]]
        if len(items) > MAX_LISTED:
            self.errors.append(f"{label}: ほか {len(items) - MAX_LISTED} 件")


def _line_of(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _blank(pattern: re.Pattern, text: str) -> str:
    """pattern に当たる部分を、改行以外を空白にして消す。位置と行番号は変えない。"""
    return pattern.sub(lambda m: re.sub(r"[^\n]", " ", m.group(0)), text)


def confined_path(topic: Path, path: Path, *, must_exist: bool) -> Path:
    """topic の内側の通常ファイルの実体。symlink・topic の外へ出る道は断る。

    相対パスは、カレントでの解決が topic の外になるときだけ、topic を基準に読み直す（topic の外のカレントからでも
    `--article article.md` が通る。`../outside` のように topic の外へ出る道は、読み直しても断る）。
    """
    topic_real = Path(os.path.realpath(topic))
    candidate = Path(path)
    if not candidate.is_absolute() and not Path(os.path.realpath(candidate)).is_relative_to(topic_real):
        candidate = topic_real / candidate
    if candidate.is_symlink():
        raise ValueError(f"symlink は使えない: {candidate.name}")
    real = Path(os.path.realpath(candidate))
    if not real.is_relative_to(topic_real):
        raise ValueError(f"topic の外のパスは使えない: {candidate}")
    if must_exist and not real.is_file():
        raise ValueError(f"原稿が無い: {candidate}")
    if real.exists() and not real.is_file():
        raise ValueError(f"通常のファイルでない: {candidate}")
    return real


def _read_article(topic: Path, article_path: Path | None) -> tuple[str, bytes]:
    path = confined_path(topic, article_path or Path(topic) / ARTICLE_FILE, must_exist=True)
    if path.stat().st_size > MAX_ARTICLE_BYTES:
        raise ValueError(f"原稿が大きすぎる（{MAX_ARTICLE_BYTES} バイトまで）")
    data = path.read_bytes()
    try:
        return data.decode("utf-8"), data
    except UnicodeDecodeError as exc:
        raise ValueError(f"原稿が UTF-8 でない: {exc}") from exc


class _Context:
    """検査が共有する材料。隠した写しは、コード・リンク先・コメントの位置を空白にしただけで字数と改行を保つ。"""

    def __init__(self, topic: Path, text: str, led: dict) -> None:
        self.topic = topic
        self.text = text
        self.plain = _core.mask_markup(text, mask_comments=True)
        self.keep_comments = _core.mask_markup(text, mask_comments=False)
        self.facts = led["facts"]
        self.derived = led["derived"]
        self.rivals = led["rivals"]
        self.all_ids = led["all_ids"]
        self.allowed_terms = led["allowed_terms"]
        self.experiments = led["experiments"]


def _named_records(topic: Path, kind: str) -> list[dict]:
    """ID を持つ台帳の記録だけ（ID の無い壊れた行は、台帳の検査が別に指摘する）。"""
    return [r for r in ledger.read_records(topic, kind) if isinstance(r.get("id"), str)]


def _load_ledger_view(topic: Path, rep: _Findings) -> dict:
    """検査に使う台帳の材料。読めないときは空にして理由を errors に残す（台帳検査の結果が別に出る）。"""
    view = {"facts": {}, "derived": [], "rivals": [], "all_ids": set(), "allowed_terms": [], "experiments": {}}
    try:
        view["allowed_terms"] = list(ledger.load_meta(topic).get("allowed_terms", []))
        view["facts"] = ledger.active_facts(topic)
        view["derived"] = [r for r in _named_records(topic, "D") if r.get("status") == ledger.STATUS_ACTIVE]
        view["rivals"] = _named_records(topic, "R")
        for kind in ledger.KIND_FILES:
            view["all_ids"].update(r["id"] for r in ledger.read_records(topic, kind) if isinstance(r.get("id"), str))
    except (ValueError, OSError) as exc:
        rep.errors.append(f"台帳を読めない: {exc}")
    _load_experiments(topic, view, rep)
    return view


def _load_experiments(topic: Path, view: dict, rep: _Findings) -> None:
    """実験の記録。ID は漏れの検査に、検査を通った実験の結果は数値の接地に使う。壊れた記録は根拠にしない。"""
    try:
        records = experiment.read_jsonl_records(topic, experiment.EXPERIMENTS_FILE)
        verified = experiment.verified_experiment_ids(topic)
    except (ValueError, OSError) as exc:
        rep.errors.append(f"実験の記録を読めない: {exc}")
        return
    view["all_ids"].update(r["id"] for r in records if isinstance(r.get("id"), str))
    view["experiments"] = {r["id"]: r for r in records if r.get("id") in verified}


# ---------------------------------------------------------------------------
# 2. 生 HTML・危険なリンク・コメント
# ---------------------------------------------------------------------------

def _raw_tags(plain: str, pattern: re.Pattern) -> list[re.Match]:
    """タグの形の一致。空行をまたぐものは、段落をまたいだ「<」と「>」の取り違えのため、タグとして数えない。"""
    return [m for m in pattern.finditer(plain) if not re.search(r"\n[ \t\r]*\n", m.group(0))]


def _check_raw_html(ctx: _Context, rep: _Findings) -> None:
    found = [f"L{_line_of(ctx.plain, m.start())}: {' '.join(m.group(0).split())[:40]}"
             for pattern in (_DANGEROUS_TAG, _GENERIC_TAG) for m in _raw_tags(ctx.plain, pattern)]
    seen: set[str] = set()
    unique = [item for item in found if not (item in seen or seen.add(item))]
    rep.error_list("生の HTML は書けない（図は ```chart ブロックだけ。< を文字で書くときは &lt;）", unique)


def _is_bad_scheme(target: str) -> bool:
    """リンク先が、http・https・スキームなし（相対・アンカー）以外か。

    実体参照（&#x6a;）・空白・制御文字・幅の無い字で割った書き方は、復号して取り除いてから見る。
    先頭の 80 字だけでなく、リンク先の全体を渡すこと。許可リスト方式のため、知らないスキームは危険として断る。
    """
    cleaned = target
    for _ in range(3):  # &amp;#x6a; のような二重の実体参照も復号が止まるまで解く
        decoded = html.unescape(cleaned)
        if decoded == cleaned:
            break
        cleaned = decoded
    cleaned = re.sub(r"[\x00-\x20\x7f]", "", _core.strip_zero_width_for_id_check(cleaned)).lower().lstrip("<")
    found = _SCHEME_HEAD.match(cleaned)
    return found is not None and found.group(0)[:-1] not in _SAFE_SCHEMES


def _link_targets(ctx: _Context) -> list[tuple[int, str]]:
    """コードの外のリンク先（位置と全体）。インライン・参照定義・自動リンクを集める。"""
    targets = []
    i = ctx.text.find("](")
    while i >= 0:
        # mask_markup は「](…)」の「(」以降を空白にする。「]」が残って「(」が消えた所が、コードの外のリンク
        if ctx.plain[i] == "]" and ctx.plain[i + 1] == " ":
            end = _core._link_target_end(ctx.text, i + 1, len(ctx.text))  # noqa: SLF001 - mask_markup と同じ判定でリンク先を切る
            targets.append((i, ctx.text[i + 2:end if end is not None else len(ctx.text)]))
        i = ctx.text.find("](", i + 1)
    targets += [(m.start(1), m.group(1)) for m in _REFERENCE_DEF.finditer(ctx.plain)]
    targets += [(m.start(1), m.group(1)) for m in _AUTOLINK.finditer(ctx.plain)]
    return targets


def _check_links(ctx: _Context, rep: _Findings) -> None:
    bad = [f"L{_line_of(ctx.text, pos)}" for pos, target in _link_targets(ctx) if _is_bad_scheme(target)]
    rep.error_list("危険なリンク先（http・https・相対以外のスキーム。javascript:・data: など）", bad)


def _parse_markers(ctx: _Context, rep: _Findings) -> list[tuple[str, str, int, int]]:
    """HTML コメントを読む。使えるのは rival の開始と終了だけ。(種類, 対立説明 ID, 開始位置, 終了位置) の並び。"""
    markers = []
    for m in _COMMENT.finditer(ctx.keep_comments):
        line = _line_of(ctx.text, m.start())
        if not m.group(2):
            rep.errors.append(f"L{line}: 閉じていない HTML コメント")
        elif open_m := _RIVAL_OPEN.fullmatch(m.group(1)):
            markers.append(("open", open_m.group(1), m.start(), m.end()))
        elif _RIVAL_CLOSE.fullmatch(m.group(1)):
            markers.append(("close", "", m.start(), m.end()))
        else:
            rep.errors.append(f"L{line}: 使えない HTML コメント（使えるのは <!-- rival:R<n> --> と <!-- /rival --> だけ）")
    return markers


# ---------------------------------------------------------------------------
# 3. 事実の引用と手書きの脚注
# ---------------------------------------------------------------------------

def _check_footnote_syntax(ctx: _Context, rep: _Findings) -> None:
    """[^F<n>] 以外の脚注・脚注の定義・手書きの [1] を断る。"""
    bad = []
    for m in _FOOTNOTE_LIKE.finditer(ctx.plain):
        defined = ctx.plain[m.end():m.end() + 1] == ":" and (m.start() == 0 or ctx.plain[m.start() - 1] == "\n")
        if CITATION.fullmatch(m.group(0)) is None or defined:
            bad.append(f"L{_line_of(ctx.text, m.start())}: {m.group(0)}")
    rep.error_list("脚注は [^F<n>] の形だけ（定義は書かない。出典は台帳が持つ）", bad)
    hand = [f"L{_line_of(ctx.text, m.start())}: {m.group(0)}" for m in _HAND_FOOTNOTE.finditer(ctx.plain)
            if ctx.text[m.end():m.end() + 1] not in ("(", "[", ":")]
    rep.error_list("手書きの脚注番号は書けない（[^F<n>] を使う。番号はビルド時に振る）", hand)


def _check_citations(ctx: _Context, rep: _Findings) -> dict[str, int]:
    """引用のマーカーを台帳と照らし、最初に出た順の表示番号を返す。"""
    order: dict[str, int] = {}
    bad = []
    for m in CITATION.finditer(ctx.plain):
        fid = m.group(1)
        if fid not in ctx.facts:
            kind = "墓標" if fid in ctx.all_ids else "台帳に無い"
            bad.append(f"L{_line_of(ctx.text, m.start())}: [^{fid}]（{kind}）")
        elif fid not in order:
            order[fid] = len(order) + 1
    rep.error_list("活きた事実でない引用", bad)
    return order


def _numbered_markdown(ctx: _Context, order: dict[str, int]) -> str:
    """[^F12] を表示番号 [n] に置き換えた本文。コードの中・コメントの中は変えず、article.md も書き換えない。"""
    pieces, last = [], 0
    for m in CITATION.finditer(ctx.plain):
        if m.group(1) in order:
            pieces += [ctx.text[last:m.start()], f"[{order[m.group(1)]}]"]
            last = m.end()
    return "".join(pieces) + ctx.text[last:]


# ---------------------------------------------------------------------------
# 4. 対立区画
# ---------------------------------------------------------------------------

def _rival_blocks(markers: list[tuple[str, str, int, int]], ctx: _Context, rep: _Findings) -> list[dict]:
    """開始と終了のマーカーを区画にまとめる。入れ子・開かない終了・閉じない開始は断る。"""
    blocks: list[dict] = []
    current: dict | None = None
    for kind, rid, start, end in markers:
        line = _line_of(ctx.text, start)
        if kind == "open" and current is not None:
            rep.errors.append(f"L{line}: 対立区画の入れ子（{current['id']} が閉じていない）")
        elif kind == "open":
            current = {"id": rid, "start": start, "content_start": end, "line": line}
        elif current is None:
            rep.errors.append(f"L{line}: 開始の無い <!-- /rival -->")
        else:
            blocks.append({**current, "content_end": start, "end": end})
            current = None
    if current is not None:
        rep.errors.append(f"L{current['line']}: 閉じていない対立区画 {current['id']}")
    return blocks


def _opposing_fids(record: dict) -> list[str]:
    """対立説明の反対の事実 ID。壊れた記録（一覧でない・文字列でない要素）は空にする。"""
    value = record.get("opposing_fids")
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def _check_one_rival(block: dict, ctx: _Context, active: dict[str, dict], appendix_at: int | None,
                     main_cited: set[str], rep: _Findings) -> dict:
    """区画 1 つの検査（存在の中身・反対の事実 ID・主根拠の流用・付録の外）。出力用の要約を返す。"""
    rid, where = block["id"], f"L{block['line']} {block['id']}"
    cited = sorted({m.group(1) for m in CITATION.finditer(ctx.plain[block["content_start"]:block["content_end"]])})
    if not ctx.text[block["content_start"]:block["content_end"]].strip():
        rep.errors.append(f"{where}: 対立区画が空")
    if rid not in active:
        rep.errors.append(f"{where}: 活きた対立説明でない（台帳に無い・取り下げ・墓標）")
    elif not set(cited) & set(_opposing_fids(active[rid])):
        rep.errors.append(f"{where}: 区画が、この対立説明の反対の事実（{', '.join(_opposing_fids(active[rid]))}）を 1 件も引いていない")
    else:
        _check_rival_independence(where, cited, _opposing_fids(active[rid]), main_cited, ctx, rep)
    if appendix_at is not None and block["start"] > appendix_at:
        rep.errors.append(f"{where}: 対立区画が付録・参考文献の見出しより後ろにある（本文の章の中に置く）")
    title = (active.get(rid) or {}).get("title", "")
    return {"id": rid, "title": title, "line": block["line"], "cited_fids": cited}


def _origin_of(ctx: _Context, fid: str) -> str:
    return str(ctx.facts[fid].get("origin_key")) if fid in ctx.facts else ""


def _check_rival_independence(where: str, cited: list[str], opposing: list[str], main_cited: set[str],
                              ctx: _Context, rep: _Findings) -> None:
    """対立区画が、本文の主張を支える事実の使い回しで済んでいないか。

    反対の事実のうち、区画の外の本文が主根拠として引いていないものを 1 件以上引くこと。
    引いた反対の事実の出所（origin）が、主根拠の出所だけに収まり、台帳に別の出所の活きた事実があるのに使っていないなら、
    同じ出典の言い換えで済ませているとみなす。
    """
    own = [fid for fid in cited if fid in opposing and fid not in main_cited]
    if not own:
        rep.errors.append(f"{where}: 区画が引く反対の事実は、本文の主張の根拠と同じ事実だけ（区画独自の反対の事実が 1 件も無い）")
        return
    main_origins = {_origin_of(ctx, fid) for fid in main_cited} - {""}
    block_origins = {_origin_of(ctx, fid) for fid in own} - {""}
    other_origins = {str(f.get("origin_key")) for f in ctx.facts.values()} - main_origins
    if block_origins and block_origins <= main_origins and other_origins:
        rep.errors.append(f"{where}: 区画の反対の事実が、本文の主張と同じ出所（origin）だけ。"
                          "台帳には別の出所の活きた事実があるため、同じ出典の言い換えで済ませない")


def _main_citations(ctx: _Context, blocks: list[dict]) -> set[str]:
    """対立区画の外の本文が引いている事実 ID（主張の根拠）。"""
    spans = [(b["start"], b["end"]) for b in blocks]
    return {m.group(1) for m in CITATION.finditer(ctx.plain)
            if m.group(1) in ctx.facts and not any(a <= m.start() < z for a, z in spans)}


def _check_rivals(ctx: _Context, markers: list[tuple[str, str, int, int]], rep: _Findings) -> list[dict]:
    blocks = _rival_blocks(markers, ctx, rep)
    active = {r["id"]: r for r in ctx.rivals if r.get("status") == ledger.STATUS_ACTIVE}
    appendix = _APPENDIX_HEADING.search(ctx.plain)
    appendix_at = appendix.start() if appendix else None
    main_cited = _main_citations(ctx, blocks)
    out, seen = [], set()
    for block in blocks:
        if block["id"] in seen:
            rep.errors.append(f"L{block['line']} {block['id']}: 同じ対立区画が 2 つある")
        seen.add(block["id"])
        out.append(_check_one_rival(block, ctx, active, appendix_at, main_cited, rep))
    rep.errors += [f"{rid}: 活きた対立説明に、本文の対立区画が無い" for rid in sorted(active) if rid not in seen]
    return out


# ---------------------------------------------------------------------------
# 5. 数値の接地（隠す前の全文を見る）
# ---------------------------------------------------------------------------

_SPACED_UNITS = (
    "%", "‰", "ms", "μs", "us", "ns", "sec", "min", "hr", "Hz", "kHz", "MHz", "GHz", "kB", "KB", "MB", "GB", "TB",
    "PB", "KiB", "MiB", "GiB", "TiB", "bps", "kbps", "Mbps", "Gbps", "bit", "bits", "px", "pt", "dpi", "fps",
    "mm", "cm", "km", "kg", "mg", "ml", "mL", "W", "kW", "V", "Wh", "kWh", "mAh", "dB", "°C", "°F", "°",
    "USD", "JPY", "EUR", "tokens", "token", "words", "円", "ドル", "ユーロ", "倍", "割", "秒", "分", "時間", "日",
    "週", "年", "ヶ月", "か月", "カ月", "ヵ月", "ミリ秒", "件", "人", "個", "回", "台", "社", "本", "点", "歳",
    # 英語の原文の単位語。日本語の原稿の単位（秒・日・年・倍）と同じ単位として照合する
    "second", "seconds", "minute", "minutes", "hour", "hours", "day", "days", "week", "weeks", "month", "months",
    "year", "years", "times",
    "万", "億", "兆", "字", "文字", "行", "ページ", "ポイント",
    # 複合の単位（毎秒・毎秒あたりの量）と、カナの単位
    "percent", "pct", "パーセント", "req/s", "qps", "QPS", "rps", "RPS", "tps", "TPS", "ops/s", "tokens/s",
    "token/s", "KB/s", "MB/s", "GB/s", "TB/s", "KiB/s", "MiB/s", "GiB/s", "Mb/s", "Gb/s", "ms/req", "IOPS",
    "FLOPS", "KFLOPS", "MFLOPS", "GFLOPS", "TFLOPS", "PFLOPS", "TOPS", "ギガバイト", "メガバイト", "テラバイト",
    "キロバイト", "バイト", "ミリ秒", "マイクロ秒", "ナノ秒", "ビット", "ピクセル", "フレーム", "メートル",
    "キロメートル", "キログラム", "グラム", "リットル", "ワット", "ヘルツ", "ボルト",
)
# 数字の直後にだけ付く 1 字の単位。空白をはさむと「3 x 4」のような式や語頭の字を単位と取り違える
_TIGHT_UNITS = ("s", "h", "d", "m", "g", "t", "x", "×", "K", "M", "G", "T", "B", "b", "k")
_MULTIPLIERS = {"万": 10**4, "億": 10**8, "兆": 10**12}
# 数える対象を表す助数詞。英語の原文の「1,200 developers」は、単位語を持たない数として残るため、
# 日本語の原稿の「1,200人」は、同じ値の単位の無い数にも照合する（%・GB・ms などの測る単位は、単位を要する）
_COUNTERS = frozenset({"人", "件", "個", "回", "台", "社", "本", "点", "歳", "字", "文字", "行", "ページ"})
_NUM = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
# 単位の表記ゆれをそろえる表。ここに無い単位は、書かれたままを同じ単位として扱う
_UNIT_ALIASES = {
    "percent": "%", "pct": "%", "パーセント": "%", "sec": "s", "s": "s", "秒": "s", "min": "min", "分": "min",
    "hr": "h", "h": "h", "時間": "h", "d": "d", "日": "d", "ミリ秒": "ms", "マイクロ秒": "μs", "us": "μs",
    "ナノ秒": "ns", "KB": "kB", "ギガバイト": "GB", "メガバイト": "MB", "テラバイト": "TB", "キロバイト": "kB",
    "バイト": "B", "ビット": "bit", "bits": "bit", "ピクセル": "px", "ヘルツ": "Hz", "ワット": "W", "ボルト": "V",
    "か月": "ヶ月", "カ月": "ヶ月", "ヵ月": "ヶ月", "ドル": "USD", "ユーロ": "EUR", "JPY": "円", "token": "tokens",
    "qps": "req/s", "QPS": "req/s", "rps": "req/s", "RPS": "req/s", "tps": "tps", "TPS": "tps",
    "キロメートル": "km", "メートル": "m", "キログラム": "kg", "グラム": "g", "リットル": "L",
    "second": "s", "seconds": "s", "minute": "min", "minutes": "min", "hour": "h", "hours": "h", "day": "d",
    "days": "d", "week": "週", "weeks": "週", "month": "ヶ月", "months": "ヶ月", "year": "年", "years": "年",
    "times": "回", "x": "倍", "×": "倍",
}
# 通貨の記号・コード。数の前に付く書き方（$15,000・USD 9,999）も単位として扱う
_CURRENCY_SYMBOLS = {"$": "USD", "¥": "円", "€": "EUR", "£": "GBP", "₩": "KRW"}
_CURRENCY_CODES = ("USD", "JPY", "EUR", "GBP", "KRW", "CNY")
_CURRENCY_BEFORE = re.compile(r"(?:([$¥€£₩])|\b(" + "|".join(_CURRENCY_CODES) + r")[ \t]?)$")


def unit_key(unit: str) -> str:
    """単位を、照合用の正規形にする。無単位は空文字。%・パーセント・percent は同じ、GB と GiB は別。"""
    cleaned = unit.strip()
    return _UNIT_ALIASES.get(cleaned, cleaned)


def _unit_alternatives(units: tuple[str, ...]) -> str:
    """長い単位を先に並べる。英字で終わる単位は、後ろに英字が続く（語の一部）ときは単位にしない。"""
    parts = []
    for unit in sorted(dict.fromkeys(units), key=len, reverse=True):
        tail = r"(?![A-Za-z])" if unit[-1].isascii() and unit[-1].isalpha() else ""
        parts.append(re.escape(unit) + tail)
    return "|".join(parts)


_UNIT_RX = f"(?:[ \\t]?(?:{_unit_alternatives(_SPACED_UNITS)})|(?:{_unit_alternatives(_TIGHT_UNITS)}))"
# 直前が英字・下線（Qwen2.5・H100・GPT-5.2）なら name_prefix が空の一致になる。単位が付かない数だけ、名前の一部として外す
_MEASURED = re.compile(
    rf"(?<![0-9.])(?P<cur>[$¥€£₩]|(?:{'|'.join(_CURRENCY_CODES)})[ \t]?)?"
    rf"(?P<name_prefix>(?<=[A-Za-z_])|(?<=[A-Za-z_]-))?(?P<sign>[-−])?(?P<num>{_NUM})"
    rf"(?P<unit>{_UNIT_RX})?")
_UNIT_AFTER = re.compile(_UNIT_RX)
_RANGE_BEFORE = re.compile(rf"(?<![A-Za-z0-9_.])(?P<num>{_NUM})\s?[〜~～–\-−]\s?$")

# 数値として扱わない記法。URL は ASCII の URL 文字だけ（空白・和文・閉じ括弧・表の区切りの手前で止まり、
# URL の直後の和文や表のセルの数を巻き込んで消さない）。括弧は 1 階層の釣り合いだけ URL に含める
_URL_CHARS = r"A-Za-z0-9\-._~:/?#@!$&'*+,;=%"
_URL = re.compile(rf"https?://(?:[{_URL_CHARS}]|\([{_URL_CHARS}]*\))+")
_NON_MEASUREMENTS = (
    _URL,
    re.compile(r"\[\^[A-Za-z]*\d+\]"),
    re.compile(r"(?<![0-9])\d{4}[-/]\d{1,2}[-/]\d{1,2}(?![0-9])"),
    re.compile(r"(?<![0-9])\d{4}年"),
    re.compile(r"(?<![0-9])\d{1,2}月(?:\d{1,2}日)?"),
    re.compile(r"(?<![0-9A-Za-z.])v?\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?(?![0-9])"),
)
_BEFORE_ALLOWED_TERMS = 2  # allowed_terms の前に空白にする記法の数（URL・脚注）。残りは後
# 見出しの章番号（「## 3.2 設計」「## 1. はじめに」）。章番号は 1 から始まる 1〜2 桁の整数を「.」でつないだもの。
# 「0.05」のように 0 で始まる数や、3 桁以上の部分を持つ数は、章番号でなく小数のため、数値として調べる。
# 番号に単位が続く見出し（「## 99.9 ms の改善」）も、章番号とみなさない
_HEADING_NUMBER = re.compile(
    rf"(?m)^(#{{1,6}}[ \t]+)[1-9]\d?(?:\.[1-9]\d?)*[.)]?(?=\s)(?![ \t]?(?:{_unit_alternatives(_SPACED_UNITS)}))")


def _blank_spans(text: str, spans: list[tuple[int, int]]) -> str:
    """text の [始まり, 終わり) を、改行以外を空白にして消す。"""
    pieces, last = [], 0
    for start, end in sorted(spans):
        pieces += [text[last:start], re.sub(r"[^\n]", " ", text[start:end])]
        last = max(last, end)
    return "".join(pieces) + text[last:]


def _scan_text(text: str, allowed_terms: list[str], blank_spans: list[tuple[int, int]] | None = None) -> str:
    """数値の走査用の写し。全角を半角にし、幅の無い字（数字の偽装）を外し、数値でない記法を空白にする。

    blank_spans は、読み込む前の text での位置。対立区画のマーカー（<!-- rival:R1 --> など、検査を通ったもの）だけを消す。
    コメント全般を正規表現で消すと、コードの中の「<!--」と別の所の「-->」のあいだの本文が丸ごと消えるため。
    """
    scan = ledger.minus_normalized(_core.strip_zero_width_for_id_check(
        unicodedata.normalize("NFKC", _blank_spans(text, blank_spans or []))))
    for pattern in _NON_MEASUREMENTS[:_BEFORE_ALLOWED_TERMS]:
        scan = _blank(pattern, scan)
    for term in sorted((unicodedata.normalize("NFKC", t) for t in allowed_terms), key=len, reverse=True):
        scan = scan.replace(term, " " * len(term))
    for pattern in _NON_MEASUREMENTS[_BEFORE_ALLOWED_TERMS:]:
        scan = _blank(pattern, scan)
    return _HEADING_NUMBER.sub(lambda m: m.group(1) + " " * (len(m.group(0)) - len(m.group(1))), scan)


def _decimal_of(num: str, sign: str | None) -> Decimal:
    value = Decimal(num.replace(",", ""))
    return -value if sign else value


def _currency_unit(cur: str) -> str:
    """通貨の記号・コード（空白つきを含む）を、単位の正規形にする。"""
    cleaned = cur.strip()
    return _CURRENCY_SYMBOLS.get(cleaned, cleaned)


def _measured_item(m: re.Match) -> dict | None:
    """一致 1 件を、根拠を要する数にする。要さない数（単位の無い整数・名前の一部の数）は None。"""
    unit = (m.group("unit") or "").strip()
    currency = _currency_unit(m.group("cur")) if m.group("cur") else ""
    prefixed = m.group("name_prefix") is not None and not currency
    if not unit and not currency and ("." not in m.group("num") or prefixed):
        return None  # 単位の無い整数と、「GPT-5.2」「Qwen2.5」のような名前の一部のバージョン番号（単位が付く数は名前の一部にしない）
    sign = None if prefixed else m.group("sign")  # 英字の直後のハイフンは負号でない
    return {"pos": m.start(), "text": m.group(0).strip(), "unit": unit or currency,
            "value": _decimal_of(m.group("num"), sign)}


def _range_partner(scan: str, item: dict) -> dict | None:
    """「10〜20%」の 20% に対する 10。範囲の前の数は、単位を共有するため根拠を要する。"""
    low = _RANGE_BEFORE.search(scan[max(0, item["pos"] - 48):item["pos"]]) if item["unit"] else None
    if low is None:
        return None
    at = item["pos"] - len(low.group(0))
    return {"pos": at, "text": low.group("num"), "unit": item["unit"], "value": _decimal_of(low.group("num"), None)}


# 見出しが単位だけで終わる形（「遅延 ms」）は、測る単位の記号に限る。「年」「days」「人」のような語は、
# 暦の列・個数の列の見出しにも使うため、括弧つきの形（「期間 (年)」）のときだけ単位とする
_BARE_HEADER_UNITS = (
    "%", "‰", "ms", "μs", "us", "ns", "Hz", "kHz", "MHz", "GHz", "kB", "KB", "MB", "GB", "TB", "PB", "KiB", "MiB",
    "GiB", "TiB", "bps", "kbps", "Mbps", "Gbps", "px", "dpi", "fps", "mm", "cm", "km", "kg", "mg", "ml", "mL", "kW",
    "Wh", "kWh", "mAh", "dB", "°C", "°F", "USD", "JPY", "EUR", "円", "ドル", "req/s", "qps", "QPS", "rps", "RPS",
    "tps", "TPS", "KB/s", "MB/s", "GB/s", "TB/s", "KiB/s", "MiB/s", "GiB/s", "Mb/s", "Gb/s", "IOPS", "FLOPS",
    "GFLOPS", "TFLOPS", "PFLOPS",
)
_HEADER_UNIT = re.compile(
    rf"(?:[(（\[［]\s*(?P<a>{_unit_alternatives(_SPACED_UNITS)})\s*[)）\]］])"
    rf"|(?:(?:^|[\s/・,，])(?P<b>{_unit_alternatives(_BARE_HEADER_UNITS)})\s*$)")
_BARE_CELL = re.compile(rf"(?P<sign>-)?(?P<num>{_NUM})")


def _cells(line: str) -> list[tuple[int, str]]:
    """表の 1 行を、(行の中の始まり, セルの文字列) に分ける。両端の「|」の外側は数えない。"""
    cells, start = [], 0
    for i, ch in enumerate(line):
        if ch == "|":
            cells.append((start, line[start:i]))
            start = i + 1
    cells.append((start, line[start:]))
    if line.lstrip().startswith("|"):
        cells = cells[1:]
    if line.rstrip().endswith("|"):
        cells = cells[:-1]
    return cells


def _is_table_separator(line: str) -> bool:
    """表の見出しの下の区切り行（|---|:---:|）か。"""
    cells = [cell for _, cell in _cells(line)]
    return "|" in line and bool(cells) and all(re.fullmatch(r"\s*:?-+:?\s*", cell) for cell in cells)


def _table_items(scan: str) -> list[dict]:
    """数値の単位を持つ列見出し（「遅延 (ms)」）の下にある、単位の無い整数のセル。

    本文では単位の無い整数は調べないが、表のセルは列見出しが単位を持つため、単位つきの数として調べる。
    """
    lines = scan.split("\n")
    offsets, pos = [], 0
    for line in lines:
        offsets.append(pos)
        pos += len(line) + 1
    items: list[dict] = []
    idx = 0
    while idx + 1 < len(lines):
        if "|" not in lines[idx] or not _is_table_separator(lines[idx + 1]):
            idx += 1
            continue
        units = {}
        for col, (_, header) in enumerate(_cells(lines[idx])):
            found = _HEADER_UNIT.search(header.strip())
            if found:
                units[col] = found.group("a") or found.group("b")
        row = idx + 2
        while row < len(lines) and "|" in lines[row] and lines[row].strip():
            for col, (begin, cell) in enumerate(_cells(lines[row])):
                found = _BARE_CELL.fullmatch(cell.strip()) if col in units else None
                if found:
                    at = offsets[row] + begin + (len(cell) - len(cell.lstrip()))
                    items.append({"pos": at, "text": cell.strip(), "unit": units[col],
                                  "value": _decimal_of(found.group("num"), found.group("sign"))})
            row += 1
        idx = row
    return items


def extract_measured(scan: str) -> list[dict]:
    """走査用の写しから、根拠を要する数（小数・単位つきの数・通貨つきの数・範囲の片割れ・単位つき列の表のセル）を抽出する。"""
    found: dict[int, dict] = {}
    for m in _MEASURED.finditer(scan):
        item = _measured_item(m)
        if item is None:
            continue
        found[item["pos"]] = item
        partner = _range_partner(scan, item)
        if partner is not None:
            found.setdefault(partner["pos"], partner)
    for cell in _table_items(scan):
        existing = found.get(cell["pos"])
        if existing is None or not existing["unit"]:
            found[cell["pos"]] = cell  # 本文の規則で単位の無い小数として検出した数も、列見出しの単位を付けて調べ直す
    return [found[k] for k in sorted(found)]


def _pairs_in_text(text: str) -> set[tuple[Decimal, str]]:
    """文中の数と、その数の直後（または直前の通貨記号）の単位の組。単位が無い数は単位が空文字。"""
    norm, spans = ledger.number_spans(text)
    pairs: set[tuple[Decimal, str]] = set()
    for value, start, end in spans:
        after = _UNIT_AFTER.match(norm, end)
        key = unit_key(after.group(0)) if after else ""
        if not key:
            before = _CURRENCY_BEFORE.search(norm[max(0, start - 6):start])
            if before:
                key = _currency_unit(before.group(1) or before.group(2))
        pairs.add((value, key))
    return pairs


def _experiment_pairs(record: dict) -> set[tuple[Decimal, str]]:
    """実験の結果の数と単位。単位は、記録の unit か、結果の {"value": .., "unit": ..} の形で明示されたものだけ。"""
    pairs: set[tuple[Decimal, str]] = set()

    def walk(node: object, hint: str) -> None:
        if isinstance(node, bool):
            return
        if isinstance(node, (int, float)):
            pairs.add((Decimal(repr(node)), hint))
        elif isinstance(node, str):
            pairs.update((value, hint) for value in ledger.numbers_in_text(node))
        elif isinstance(node, dict):
            unit = node.get("unit")
            here = unit_key(unit) if isinstance(unit, str) else hint
            for value in node.values():
                walk(value, here)
        elif isinstance(node, list):
            for value in node:
                walk(value, hint)

    own = record.get("unit")
    base = unit_key(own) if isinstance(own, str) else ""
    for key in ("result", "computed", "exact"):
        walk(record.get(key), base)
    return pairs


class _Grounding:
    """数値の根拠。pairs は (値, 正規化した単位)、values は単位を問わない値、wild は単位を宣言していない派生式・実験の値。"""

    def __init__(self, ctx: _Context) -> None:
        self.pairs: set[tuple[Decimal, str]] = set()
        self.values: set[Decimal] = set()
        self.wild: set[Decimal] = set()
        for fact in ctx.facts.values():
            self.pairs |= _pairs_in_text(fact["text"])
            self.values |= ledger.numbers_in_text(fact["text"])
        for record in ctx.derived:
            key = unit_key(str(record.get("unit") or ""))
            self._add({(v, key) for v in ledger.derived_values(record, ctx.facts)})
        for record in ctx.experiments.values():
            self._add(_experiment_pairs(record))

    def _add(self, pairs: set[tuple[Decimal, str]]) -> None:
        """単位を宣言した値は、その単位でだけ根拠になる。宣言の無い値は、単位を問わず根拠になる。"""
        self.pairs |= pairs
        self.values |= {value for value, _ in pairs}
        self.wild |= {value for value, key in pairs if not key}

    def covers(self, item: dict) -> bool:
        """数 1 件に根拠があるか。単位つきの数は、値と単位の両方が合うときだけ。"""
        value, raw = item["value"], item["unit"]
        key = unit_key(raw)
        if not key:
            return value in self.values
        if raw in _MULTIPLIERS:  # 「3万」は 3万 とも 30000 とも照らす（万・億・兆は単位でなく位取り）
            return (value, key) in self.pairs or value * _MULTIPLIERS[raw] in self.values
        if key in _COUNTERS:  # 助数詞は、単位語を持たない同じ値（英語の原文の個数）にも照合する
            return (value, key) in self.pairs or (value, "") in self.pairs or value in self.wild
        return (value, key) in self.pairs or value in self.wild


def grounded_values(ctx: _Context) -> set[Decimal]:
    """根拠にできる数（単位は問わない）。活きた事実の抜き書きにある数・派生式を評価し直した値・検査を通った実験の結果の数。"""
    return _Grounding(ctx).values


def _check_numbers(ctx: _Context, rep: _Findings, markers: list[tuple[str, str, int, int]] | None = None) -> None:
    grounding = _Grounding(ctx)
    scan = _scan_text(ctx.text, ctx.allowed_terms, [(start, end) for _, _, start, end in markers or []])
    bad, seen = [], set()
    for item in extract_measured(scan):
        if grounding.covers(item) or item["text"] in seen:
            continue
        seen.add(item["text"])
        bad.append(f"L{_line_of(scan, item['pos'])}: 「{item['text']}」")
    rep.error_list("根拠の無い数値（事実の抜き書き・派生式・検証済みの実験にある数だけ書ける。単位つきの数は単位も合うこと。語は allowed_terms）", bad)


# ---------------------------------------------------------------------------
# 6. 内部の言葉の漏れ
# ---------------------------------------------------------------------------

# 内部 ID の頭文字。F=事実・D=派生式・P=予測・A=前提・R=対立説明・X=実験
_ID_LIKE = re.compile(r"(?<![A-Za-z0-9_])([FDPARX][1-9][0-9]*)(?![A-Za-z0-9_])")
MECHANISM_WORDS = ("synthesis.json", "frontier.json", "audit-pack", "imogui", "ledger/", "facts.jsonl",
                   "derived.jsonl", "predictions.jsonl", "assumptions.jsonl", "rivals.jsonl", "fetch-log.jsonl",
                   "experiments.jsonl", "experiments-meta.json", "experiment-approval.json")
# 内部 ID と同じ形だが、ふつうの語として使われる組。続く語まで合わせて見る（F1 だけでは通さない）
_COMMON_PHRASES = (
    re.compile(r"F1\s?(?:スコア|score|値)", re.I), re.compile(r"A[0-9]\s?(?:用紙|サイズ|判|版|paper)", re.I),
    re.compile(r"R2\s?(?:スコア|score|値)", re.I), re.compile(r"D3(?:\.js|js)", re.I),
)
# 台帳に無く、内部 ID の形に見えるが、ふつうの語として使われる語（A4 の用紙など）。台帳にある ID なら、これでも漏れとして扱う
_COMMON_TERMS = frozenset({"A3", "A4", "A5", "A6", "F1", "F2", "P2", "D3", "R2", "X11", "X86", "X64"})


def _invisible_chars(text: str) -> str:
    """text にある、見えない字（Cf 全般・ソフトハイフン・結合文字の接合子・異体字選択子）。"""
    return "".join(sorted(c for c in set(text) if not c.isascii() and not _core.strip_zero_width_for_id_check(c)))


def _split_id_leaks(text: str) -> list[str]:
    """見えない字で割った内部 ID の形（「F\u00ad12」）。台帳にあるかどうかによらず、正当な本文では起きない書き方。"""
    invisible = _invisible_chars(text)
    if not invisible:
        return []
    gap = "".join(re.escape(c) for c in invisible)
    pattern = re.compile(rf"(?<![A-Za-z0-9_])[FDPARX][{gap}]*[1-9](?:[{gap}]*[0-9])*")
    return [f"L{_line_of(text, m.start())}: {_core.strip_zero_width_for_id_check(m.group(0))}（幅の無い字・見えない字で割った ID）"
            for m in pattern.finditer(text) if any(c in invisible for c in m.group(0))]


def _leak_scan_text(text: str, allowed_terms: list[str]) -> str:
    """漏れの走査用の写し。見えない字を外し、よくある語組と許可語を空白にする。"""
    text = _core.strip_zero_width_for_id_check(text)
    for pattern in _COMMON_PHRASES:
        text = _blank(pattern, text)
    for term in sorted((unicodedata.normalize("NFKC", t) for t in allowed_terms), key=len, reverse=True):
        text = text.replace(term, " " * len(term))
    return text


def _check_leaks(ctx: _Context, rep: _Findings) -> None:
    """コードの外の本文に、内部 ID の形と仕組みの語が出ていないか。

    引用のマーカーを空白にしたあとで NFKC にそろえ（全角の「Ｆ１２」を F12 にする）、見えない字を外すため、
    「[^F\u200b12]」「F\u00ad12」「Ｆ１２」は引用でなく漏れとして残る。
    台帳にある ID（実験の X<n> を含む）は必ず漏れ。台帳に無くても内部 ID の形（F77 など）は、許可語・よくある語でなければ漏れとする。
    """
    raw = unicodedata.normalize("NFKC", _blank(_URL, _blank(CITATION, ctx.plain)))
    leaks = _split_id_leaks(raw)
    text = _leak_scan_text(raw, ctx.allowed_terms)
    for m in _ID_LIKE.finditer(text):
        if m.group(1) in ctx.all_ids or m.group(1) not in _COMMON_TERMS:
            leaks.append(f"L{_line_of(text, m.start())}: {m.group(1)}")
    lowered = text.lower()
    leaks += [f"L{_line_of(text, lowered.find(w.lower()))}: {w}" for w in MECHANISM_WORDS if w.lower() in lowered]
    rep.error_list("本文に内部の言葉が出ている（ID・仕組みの語。必要な語は allowed_terms）", leaks)


# ---------------------------------------------------------------------------
# 7. chart ブロック
# ---------------------------------------------------------------------------

def _fenced_blocks(text: str) -> list[dict]:
    """フェンス付きコードブロックを (info・本文・開始行) で返す。閉じないブロックは文末まで。"""
    blocks, lines = [], text.split("\n")
    idx = 0
    while idx < len(lines):
        m = _FENCE_OPEN.match(lines[idx])
        if not m or (m.group(1)[0] == "`" and "`" in m.group(2)):
            idx += 1
            continue
        close = re.compile(rf" {{0,3}}{re.escape(m.group(1)[0])}{{{len(m.group(1))},}}[ \t\r]*")
        end = next((j for j in range(idx + 1, len(lines)) if close.fullmatch(lines[j])), None)
        body = "\n".join(lines[idx + 1:end if end is not None else len(lines)])
        blocks.append({"info": m.group(2).strip(), "body": body, "line": idx + 1, "closed": end is not None})
        idx = (end if end is not None else len(lines)) + 1
    return blocks


def _chart_number(value: object) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, Decimal, str)):
        raise ValueError("value は数（数値か数の文字列）")
    if isinstance(value, str):
        fraction = ledger.parse_number_literal(value)
        with localcontext() as context:
            context.prec = 60
            return Decimal(fraction.numerator) / Decimal(fraction.denominator)
    return Decimal(value)


_CHART_REFS = (("fid", "活きた事実"), ("did", "活きた派生式"), ("xid", "検査を通った実験"))


def _chart_reference(point: dict, ctx: _Context, derived_values: dict[str, set[Decimal]]) -> tuple[str, set[Decimal]]:
    """点が指す事実・派生式・実験と、その根拠になる数の集合。指せないときは ValueError。"""
    field, kind = next((f, k) for f, k in _CHART_REFS if f in point)
    ref = point[field]
    grounded: set[Decimal] | None = None
    if isinstance(ref, str):
        if field == "fid" and ref in ctx.facts:
            grounded = ledger.numbers_in_text(ctx.facts[ref]["text"])
        elif field == "did":
            grounded = derived_values.get(ref)
        elif field == "xid" and ref in ctx.experiments:
            grounded = {value for value, _ in _experiment_pairs(ctx.experiments[ref])}
    if grounded is None:
        raise ValueError(f"{point['label']}: {ref} は{kind}でない")
    return ref, grounded


def _chart_point(point: object, ctx: _Context, derived_values: dict[str, set[Decimal]]) -> dict:
    """点 1 つを検査し、出力用の形にする。問題は ValueError。"""
    if not isinstance(point, dict) or not {"label", "value"} <= set(point) or not set(point) <= {
            "label", "value", "fid", "did", "xid"}:
        raise ValueError("点は {label, value, fid か did か xid} の形")
    label = point["label"]
    if not isinstance(label, str) or not label.strip() or "<" in label or ">" in label:
        raise ValueError("label は < > を含まない空でない文字列")
    if sum(1 for field, _ in _CHART_REFS if field in point) != 1:
        raise ValueError(f"{label}: fid・did・xid のどれか 1 つだけを指す")
    value = _chart_number(point["value"])
    ref, grounded = _chart_reference(point, ctx, derived_values)
    if value not in grounded:
        raise ValueError(f"{label}: 値 {value} が {ref} の根拠（抜き書き・再計算値）に無い")
    return {"label": label, "ref": ref, "value": format(value, "f")}


def _chart_series(series: object, ctx: _Context, derived_values: dict[str, set[Decimal]]) -> dict:
    if not isinstance(series, dict) or set(series) != {"name", "points"} or not isinstance(series["name"], str):
        raise ValueError("series の要素は {name, points} の形")
    if "<" in series["name"] or ">" in series["name"]:
        raise ValueError("name に < > は使えない")
    points = series["points"]
    if not isinstance(points, list) or not 1 <= len(points) <= MAX_CHART_POINTS:
        raise ValueError(f"points は 1〜{MAX_CHART_POINTS} 件の一覧")
    return {"name": series["name"], "points": [_chart_point(p, ctx, derived_values) for p in points]}


def _chart_header(spec: object) -> tuple[str, str, list]:
    """chart の最上位（type・title・series）の形を検査して返す。"""
    if not isinstance(spec, dict) or set(spec) != {"type", "title", "series"}:
        raise ValueError("chart は {type, title, series} の形")
    if spec["type"] not in CHART_TYPES:
        raise ValueError(f"type は {', '.join(CHART_TYPES)} のどれか")
    title, series = spec["title"], spec["series"]
    if not isinstance(title, str) or not title.strip() or "<" in title or ">" in title:
        raise ValueError("title は < > を含まない空でない文字列")
    if not isinstance(series, list) or not 1 <= len(series) <= MAX_CHART_SERIES:
        raise ValueError(f"series は 1〜{MAX_CHART_SERIES} 件の一覧")
    return spec["type"], title, series


def _verify_chart(block: dict, ctx: _Context, derived_values: dict[str, set[Decimal]]) -> dict:
    """chart ブロック 1 つを検査して、出力用の形にする。問題は ValueError（行番号は呼び手が付ける）。"""
    chart_type, title, series = _chart_header(ledger.strict_json_loads(block["body"], decimals=True))
    return {"line": block["line"], "type": chart_type, "title": title,
            "series": [_chart_series(s, ctx, derived_values) for s in series]}


def _check_charts(ctx: _Context, rep: _Findings) -> list[dict]:
    derived_values = {r["id"]: ledger.derived_values(r, ctx.facts) for r in ctx.derived}
    charts = []
    for block in _fenced_blocks(ctx.text):
        if block["info"].split(" ")[0].lower() != "chart":
            continue
        try:
            if not block["closed"]:
                raise ValueError("フェンスが閉じていない")
            charts.append(_verify_chart(block, ctx, derived_values))
        except (ValueError, InvalidOperation) as exc:
            rep.errors.append(f"L{block['line']}: chart: {exc}")
    return charts


# ---------------------------------------------------------------------------
# 8. 検査とコンパイル
# ---------------------------------------------------------------------------

def _derived_summary(ctx: _Context) -> list[dict]:
    return [{"id": r["id"], "label": r.get("label", ""), "expr": r.get("expr"), "unit": r.get("unit", ""),
             "computed": r.get("computed")} for r in ctx.derived]


def _citation_rows(ctx: _Context, order: dict[str, int]) -> list[dict]:
    keys = ("file", "line", "end", "url", "origin", "published", "provenance_tier")
    return [{"n": n, "fid": fid, **{k: ctx.facts[fid].get(k) for k in keys}} for fid, n in order.items()]


def _warn_secondary(ctx: _Context, order: dict[str, int], rep: _Findings) -> None:
    for fid in order:
        tier = ctx.facts[fid].get("provenance_tier")
        if tier != "verified_primary":
            rep.warnings.append(f"{fid}: 出典の層は {tier}（直接保存した一次ではない）。確度を下げて書く")


def check_article(topic: Path, *, article_path: Path | None = None) -> dict:
    """原稿を台帳と突き合わせて検査し、コンパイルの結果（書き出しは別）を返す。

    原稿を読めない・topic の外を指すときは ValueError。それ以外の違反は errors に入り、ok が偽になる。
    台帳の検査（ledger.verify_ledger）の結果も含め、台帳側の指摘は「台帳: 」を頭に付ける。
    """
    text, raw = _read_article(topic, article_path)
    rep = _Findings()
    led_result = ledger.verify_ledger(topic)
    rep.errors += [f"台帳: {e}" for e in led_result["errors"]]
    rep.warnings += [f"台帳: {w}" for w in led_result["warnings"] + led_result["omission_warnings"]]
    ctx = _Context(topic, text, _load_ledger_view(topic, rep))
    markers = _parse_markers(ctx, rep)
    _check_raw_html(ctx, rep)
    _check_links(ctx, rep)
    _check_footnote_syntax(ctx, rep)
    order = _check_citations(ctx, rep)
    rivals = _check_rivals(ctx, markers, rep)
    _check_numbers(ctx, rep, markers)
    _check_leaks(ctx, rep)
    charts = _check_charts(ctx, rep)
    _warn_secondary(ctx, order, rep)
    return {"schema_version": SCHEMA_VERSION, "ok": not rep.errors, "errors": rep.errors, "warnings": rep.warnings,
            "citation_map": order, "citations": _citation_rows(ctx, order),
            "numbered_markdown": _numbered_markdown(ctx, order), "rivals": rivals, "charts": charts,
            "derived": _derived_summary(ctx),
            "reading_units": _core.reading_units(_blank(CITATION, ctx.plain)),
            "bundle_hashes": {"article_sha256": hashlib.sha256(raw).hexdigest(), **ledger.ledger_hashes(topic)}}


def compile_article(topic: Path, *, article_path: Path | None = None, out_path: Path | None = None) -> dict:
    """check_article の結果を返し、out_path があって ok のときだけ、原子的に JSON として書き出す。"""
    # 書き出し先は、通らない原稿でも先に確認する（外へ書き出す指定を、たまたま失敗した日だけ見逃さない）
    target = confined_path(topic, out_path, must_exist=False) if out_path is not None else None
    result = check_article(topic, article_path=article_path)
    if target is not None and result["ok"]:
        _core.atomic_write_json(target, result)
    return result


# ---------------------------------------------------------------------------
# 9. コマンドライン
# ---------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="標準 Markdown 原稿の検査とコンパイル", allow_abbrev=False)
    sub = parser.add_subparsers(dest="command", required=True)
    for name, text in (("check", "検査する"), ("compile", "検査して、通れば JSON に書き出す")):
        p = sub.add_parser(name, help=text, allow_abbrev=False)
        p.add_argument("topic", type=Path)
        p.add_argument("--article", type=Path)
        p.add_argument("--json", action="store_true", help="結果を JSON で出す")
        if name == "compile":
            p.add_argument("--out", type=Path, help=f"書き出し先（既定: <topic>/{COMPILED_FILE}）")
    return parser


def _print_summary(result: dict) -> None:
    print("OK" if result["ok"] else "NG", f"errors={len(result['errors'])} warnings={len(result['warnings'])}"
          f" citations={len(result['citation_map'])} reading_units={result['reading_units']}")
    for kind, items in (("ERROR", result["errors"]), ("WARN", result["warnings"])):
        for item in items:
            print(f"{kind}\t{item}")


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    try:
        if args.command == "check":
            result = check_article(args.topic, article_path=args.article)
        else:
            result = compile_article(args.topic, article_path=args.article,
                                     out_path=args.out or Path(args.topic) / COMPILED_FILE)
    except (ValueError, OSError) as exc:
        print(f"失敗: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        _print_summary(result)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
