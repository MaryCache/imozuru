#!/usr/bin/env python3
"""検証済みの原稿・台帳・学習用の digest.json から、読み物の HTML（view.html）を 1 つ組む（v4 の W6）。

材料は 1 つ（台帳＋標準 Markdown 原稿＋既存の digest.json）で、3 つの見せ方を切り替える。LLM は 1 回も呼ばない。

    洞察ビュー     … 保証強度と開示の帯・Markdown 本文（表・太字・コード・対立区画・chart）・引用の前後行のカード
    監査証跡ビュー … 事実・派生式・実験・対立説明・反証課題・監査の懸念・盲検・ハッシュ束
    学習ビュー     … 既存の digest.json（Lv1 初級・Lv2 中級・Lv3 専門）。Gear 1 だけ自動で付き、Gear 2・3 は --include-study

既存の report.html・digest.html・insight.html は上書きしない（出力名に使うと断る）。出力は topic の直下の .html だけで、
symlink と topic の外へ出る道は断る。大きさは未圧縮 2 MiB・初期 DOM 1,500 ノードを上限にし、超えるときは
監査証跡を view-audit.html へ分け、引用の前後行を絞り、最後の手段として本文を途中で切る（どれも開示つきで出力する）。

安全の決まり: 原稿・台帳・原文由来の文字列は必ずエスケープし、URL は http(s) だけをリンクにする。書き手の生 HTML・生 SVG は
一切出さない。図は検証済みの chart の値から、このファイルが決まった形で描く。CSP は skin.page のもの（スクリプトはハッシュで許可）。

使い方（標準ライブラリと、同じフォルダの _core・corpus・ledger・article・audit・experiment・skin だけを使う）:
    view.py build <topic> [--gear 1|2|3] [--include-study] [--include-quiz] [--article パス] [--out パス] [--json]
--out の相対パスは topic からの相対で、topic の直下の .html だけが書き出し先になる。
終了コードは 0=成功、1=Hard Error か断った・読めない、2=引数の使い方（argparse）。
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _core  # noqa: E402
import article  # noqa: E402
import audit  # noqa: E402
import corpus  # noqa: E402
import experiment  # noqa: E402
import frontier  # noqa: E402
import ledger  # noqa: E402
import skin  # noqa: E402

SCHEMA_VERSION = 1
VIEW_FILE = "view.html"
AUDIT_SPLIT_FILE = "view-audit.html"
DIGEST_FILE = "digest.json"
# 旧世代の出力。v4 の出力が上書きすると、既存の成果物を失うため、出力名に使うことを断る
PROTECTED_LEGACY_FILES = frozenset({"report.html", "digest.html", "insight.html"})
# 未圧縮の HTML の上限（2 MiB）と、開いた直後の DOM の要素数の上限
MAX_HTML_BYTES = 2 * 1024 * 1024
MAX_INITIAL_DOM_NODES = 1500
MAX_SOURCE_BYTES = 32 * 1024 * 1024
MAX_DIGEST_BYTES = 8 * 1024 * 1024
SNAPSHOT_META_NAME = "imozuru-sources-snapshot"
VIEW_IDS = ("insight", "audit", "study")
VIEW_LABELS = {"insight": "洞察", "audit": "監査証跡", "study": "学習"}
STUDY_LEVELS = (("lv1", "Lv1 初級"), ("lv2", "Lv2 中級"), ("lv3", "Lv3 専門"))
TIER_LABELS = {"verified_primary": "一次（直接保存）", "unverified_secondary": "二次（未裏取り）",
               "unknown_origin": "出所不明"}
VERDICT_CLASSES = {"PASS": "v-pass", "PASS_WITH_DISCLOSURE": "v-disclose", "HARD_ERROR": "v-error"}
VERDICT_LABELS = {"PASS": "検証済み", "PASS_WITH_DISCLOSURE": "検証済み（開示あり）", "HARD_ERROR": "要修正"}
CARD_TEXT_CAP = 160
# 一覧の表示数の既定の上限。超える分は件数だけ示す（DOM の数を抑える）
LIST_CAP = 30


@dataclass(frozen=True)
class Detail:
    """表示の細かさ。上限を超えたとき、番号の大きいほうへ段階的に絞る。"""

    context: int  # 引用カードに載せる前後の行数。-1 は原文を読まず、台帳に残した抜き書きだけを載せる
    line_cap: int  # 1 行あたりの最大字数
    study_quotes: bool  # 学習ビューに、文ごとの根拠の引用を載せるか
    max_items: int | None  # 一覧の最大件数（None は制限なし）


DETAIL_LEVELS = (Detail(3, 600, True, None), Detail(1, 300, True, None), Detail(0, 160, False, None),
                 Detail(-1, CARD_TEXT_CAP, False, None), Detail(-1, CARD_TEXT_CAP, False, 40))


def _e(value: object) -> str:
    return html.escape(str(value), quote=True)


def _link(url: object, text: object) -> str:
    """絶対の http(s) URL だけをリンクにする。それ以外（javascript:・相対遷移・資格情報つきなど）は文字のまま。

    Why: 台帳の文字列を unescape してから検査し、検査を通った正規の URL を 1 回だけ escape して出す。
    検査前の文字列をそのまま escape すると、`&#x68;ttps://…` が `&amp;#x68;…` になって相対リンクへ化ける。
    """
    if isinstance(url, str):
        canonical = html.unescape(url)
        if skin._safe_url(html.escape(canonical, quote=True)):
            return f'<a href="{_e(canonical)}" target="_blank" rel="noopener noreferrer">{_e(text or canonical)}</a>'
    return _e(text or url or "")


def _cap(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:max(0, limit - 1)] + "…"


def _limited(items: list, detail: Detail) -> tuple[list, int]:
    """一覧を上限で切る。返すのは（残した一覧・省いた件数）。"""
    limit = detail.max_items
    if limit is None or len(items) <= limit:
        return items, 0
    return items[:limit], len(items) - limit


def _omitted(count: int) -> str:
    return f'<p class="note">ほか {count} 件は省略しました（上限を超えたため）。</p>' if count else ""


# ---------------------------------------------------------------------------
# 1. DOM の数え方と、出力先の守り
# ---------------------------------------------------------------------------

class _NodeCounter(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.count = 0

    def handle_starttag(self, tag: str, attrs: list) -> None:
        self.count += 1


def count_dom_nodes(html_text: str) -> int:
    """HTML の要素の開始タグの数（標準ライブラリの HTMLParser で数える）。script・style の中身は要素に数えない。"""
    counter = _NodeCounter()
    counter.feed(html_text)
    counter.close()
    return counter.count


def audit_file_name(main_name: str) -> str:
    """分離した監査証跡の名前。語幹に連動させる（view.html → view-audit.html、custom.html → custom-audit.html）。"""
    return f"{Path(main_name).stem}-audit.html"


def resolve_output(topic: Path, out_path: Path | None) -> tuple[Path, Path]:
    """書き出し先（view.html 相当）と、分離した監査証跡の書き出し先を決めて返す。

    topic の直下の .html だけを許す。旧世代の HTML の名前・symlink・topic の外・sources/ や ledger/ の中は断る。
    """
    topic_real = Path(os.path.realpath(topic))
    target = Path(out_path) if out_path is not None else Path(VIEW_FILE)
    if not target.is_absolute():
        target = topic_real / target
    real = article.confined_path(topic_real, target, must_exist=False)
    name = real.name.lower()
    if name in PROTECTED_LEGACY_FILES or target.name.lower() in PROTECTED_LEGACY_FILES:
        raise ValueError(f"既存の {target.name} は上書きしない（出力名を変える）")
    if name == AUDIT_SPLIT_FILE:
        raise ValueError(f"{AUDIT_SPLIT_FILE} は分離した監査証跡の名前（別の名前を使う）")
    if real.suffix.lower() != ".html" or real.parent != topic_real:
        raise ValueError("出力先は topic の直下の .html だけ")
    return real, article.confined_path(topic_real, real.with_name(audit_file_name(real.name)), must_exist=False)


# ---------------------------------------------------------------------------
# 2. 原文の前後の行（引用カード）
# ---------------------------------------------------------------------------

class SourceReader:
    """sources/ の原文を、引用の前後の行を取るために読む。symlink と sources/ の外は読まない。"""

    def __init__(self, topic: Path) -> None:
        self.root = Path(os.path.realpath(topic)) / corpus.SOURCES_DIR
        self._cache: dict[str, list[str] | None] = {}

    def lines(self, name: object) -> list[str] | None:
        if not isinstance(name, str) or name in self._cache:
            return self._cache.get(name) if isinstance(name, str) else None
        self._cache[name] = self._read(name)
        return self._cache[name]

    def _safe_path(self, name: str) -> Path | None:
        """sources/ の直下の通常ファイルだけ。symlink・別の階層・隠しファイル・巨大なものは None。"""
        if not name or "/" in name or "\\" in name or name.startswith(".") or _core.is_sidecar_index(name):
            return None  # <名前>.pages.json は PDF の付属の索引で、原文として引用に載せない
        path = self.root / name
        try:
            inside = not path.is_symlink() and Path(os.path.realpath(path)).parent == self.root and path.is_file()
            return path if inside and path.stat().st_size <= MAX_SOURCE_BYTES else None
        except OSError:
            return None

    def _read(self, name: str) -> list[str] | None:
        path = self._safe_path(name)
        if path is None:
            return None
        try:
            text = path.read_bytes().decode("utf-8", errors="replace")
        except OSError:
            return None
        lines = [line.rstrip("\r") for line in text.split("\n")]
        # 末尾の改行の後ろは行ではない（行は改行の数で数える）
        return lines[:-1] if lines and lines[-1] == "" else lines

    def window(self, fact: dict, around: int) -> list[tuple[int, str, bool]] | None:
        """（行番号・本文・抜き書きの範囲か）の並び。原文を読めないときは None。"""
        source = self.lines(fact.get("file"))
        line = fact.get("line")
        if source is None or type(line) is not int or not 1 <= line <= len(source):
            return None
        end = fact.get("end") if type(fact.get("end")) is int else line
        end = min(max(end, line), len(source))
        low, high = max(1, line - around), min(len(source), end + around)
        return [(no, source[no - 1], line <= no <= end) for no in range(low, high + 1)]


def _clean_window_lines(window: list[tuple[int, str, bool]], line_cap: int) -> list[tuple[int, str, bool]]:
    """PDF の段組み抽出で入る極端な行頭余白を、表示だけ整えて読みやすくする。

    Why: 原文ファイルや台帳は変更せず、40 文字もの共通インデントで横へ吹き飛ぶ見た目だけを抑える。
    """
    non_empty = [text for _, text, _ in window if text.strip()]
    common = min((len(t) - len(t.lstrip(" \t")) for t in non_empty), default=0)
    cleaned: list[tuple[int, str, bool]] = []
    for no, text, inside in window:
        body = text[common:] if common > 0 and len(text) >= common else text
        # 1 行だけ大きく右へ寄った PDF 表・見出し行の余剰スペースも 2 空白へ畳む
        body = re.sub(r"^[ \t]{6,}", "  ", body)
        cleaned.append((no, _cap(body, line_cap), inside))
    return cleaned


def _quote_pre(fact: dict, reader: SourceReader, detail: Detail) -> str:
    """原文の前後の行（等幅ブロック）。前後の行を読めれば前後つき、読めなければ台帳の抜き書きだけ。"""
    window = reader.window(fact, detail.context) if detail.context >= 0 else None
    sample = fact.get("text") if isinstance(fact.get("text"), str) else ""
    if window is None:
        return f'<p class="qtext"{skin.lang_attr(sample)}>{_e(_cap(sample, detail.line_cap))}</p>'
    groups: list[tuple[bool, list[str]]] = []
    for no, text, inside in _clean_window_lines(window, detail.line_cap):
        row = f"{no:>4}  {text}"
        if groups and groups[-1][0] == inside:
            groups[-1][1].append(row)
        else:
            groups.append((inside, [row]))
    body = "".join(f"<mark>{_e(chr(10).join(rows))}</mark>\n" if inside else f"{_e(chr(10).join(rows))}\n"
                   for inside, rows in groups)
    return f'<pre class="qctx"{skin.lang_attr(sample)}>{body}</pre>'


def _short_url_label(text: str) -> str:
    """出典の表示名を、長いスキーム無しの簡潔な形へ整える（href の宛先 URL は変えない）。"""
    label = re.sub(r"^https?://(?:www\.)?", "", text).rstrip("/")
    return _cap(label, 72) if label else text


def _origin_label(fact: dict) -> str:
    raw = str(fact.get("origin") or fact.get("url") or fact.get("origin_key") or "出所不明")
    return _short_url_label(raw) if raw.startswith(("http://", "https://")) else raw


def _quote_body(fact: dict, reader: SourceReader, detail: Detail) -> str:
    """引用 1 件の本文。まず該当の抜粋を明朝で示し、前後の生テキストは既定で折りたたむ。

    Why: 前後の等幅テキストを全件広げると、ページの大半がコードダンプのように埋まり、
    読み物としての本文より引用の塊が勝ってしまう。
    """
    sample = fact.get("text") if isinstance(fact.get("text"), str) else ""
    window = reader.window(fact, detail.context) if detail.context >= 0 else None
    if window is None:
        return f'<blockquote class="qlead"{skin.lang_attr(sample)}>{_e(_cap(sample, detail.line_cap))}</blockquote>'
    lead = f'<blockquote class="qlead"{skin.lang_attr(sample)}>{_e(_cap(sample, detail.line_cap))}</blockquote>' if sample else ""
    return (f'{lead}<details class="qraw"><summary>原文の前後行を見る</summary>'
            f'{_quote_pre(fact, reader, detail)}</details>')


def _quote_card(number: int, fact: dict, reader: SourceReader, detail: Detail) -> str:
    published = fact.get("published") or "公開日不明"
    tier = TIER_LABELS.get(fact.get("provenance_tier"), str(fact.get("provenance_tier")))
    where = f'{fact.get("file")}:{fact.get("line")}'
    # 200 件を超える密な台帳の縮約段（context < 0）では span を 1 つへまとめて DOM 上限内に収める
    if detail.context >= 0:
        meta = f' <span class="qmeta">{_e(where)}</span> <span class="qmeta">{_e(published)} ・ {_e(tier)}</span>'
    else:
        meta = f' <span class="qmeta">{_e(where)} ・ {_e(published)} ・ {_e(tier)}</span>'
    head = f'<p class="qhead"><b class="qnum">[{number}]</b> {_link(fact.get("url"), _origin_label(fact))}{meta}</p>'
    return f'<div class="qcard" id="q-{number}">{head}{_quote_body(fact, reader, detail)}</div>'


# ---------------------------------------------------------------------------
# 3. Markdown 本文（見出し・表・コード・対立区画・chart）
# ---------------------------------------------------------------------------

_FENCE_OPEN = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_COMMENT = re.compile(r"<!--(.*?)-->", re.S)
_RIVAL_OPEN = re.compile(r"\s*rival:(R[1-9][0-9]*)\s*")
_RIVAL_CLOSE = re.compile(r"\s*/rival\s*")
_TAG_SPLIT = re.compile(r"(<[^>]*>)")
_TAG_NAME = re.compile(r"<(/?)([A-Za-z][A-Za-z0-9]*)")
_OPAQUE_TAGS = ("pre", "code", "a")
# 斜体の前後は、英数字・下線・記号の続きを除く。和文は語の区切りが無いため、字が続いていても斜体として扱う
_ITALIC_STAR = re.compile(r"(?<![*A-Za-z0-9_])\*([^*\s][^*]*?)\*(?![*A-Za-z0-9_])")
_ITALIC_UNDER = re.compile(r"(?<![A-Za-z0-9_])_([^_\s][^_]*?)_(?![A-Za-z0-9_])")
_CITE = re.compile(r"\[(\d{1,4})\]")
_LANG_CLASS = re.compile(r"[A-Za-z0-9_+-]{1,20}")
_H1 = re.compile(r"^#[ \t]+(.+?)[ \t]*$")


def _fence_end(lines: list[str], start: int, marker: str) -> int | None:
    close = re.compile(rf" {{0,3}}{re.escape(marker[0])}{{{len(marker)},}}[ \t\r]*")
    return next((j for j in range(start + 1, len(lines)) if close.fullmatch(lines[j])), None)


def _comment_segments(text: str) -> list[tuple]:
    """フェンスの外の文を、本文・対立区画の開閉・（捨てる）その他のコメントに分ける。

    Why: コメントの位置は、インラインコードを隠した文字列で探す。生の文字列で探すと、
    インラインコードの `<!--` を本物のコメントの始まりと見て、それ以降の本文が丸ごと消える。
    """
    segments: list[tuple] = []
    masked = _core.mask_markup(text, mask_comments=False)
    pos = 0
    for found in _COMMENT.finditer(masked):
        if text[pos:found.start()].strip():
            segments.append(("md", text[pos:found.start()]))
        body = _COMMENT.fullmatch(text[found.start():found.end()]).group(1)
        opened = _RIVAL_OPEN.fullmatch(body)
        if opened:
            segments.append(("rival_open", opened.group(1)))
        elif _RIVAL_CLOSE.fullmatch(body):
            segments.append(("rival_close",))
        pos = found.end()
    tail = text[pos:]
    cut = masked[pos:].find("<!--")
    tail = tail if cut < 0 else tail[:cut]
    if tail.strip():
        segments.append(("md", tail))
    return segments


def split_segments(text: str) -> list[tuple]:
    """本文を、md・fence（info・本文・開始行）・rival_open・rival_close の並びに分ける。"""
    segments: list[tuple] = []
    buffer: list[str] = []
    lines = text.split("\n")
    index = 0
    while index < len(lines):
        found = _FENCE_OPEN.match(lines[index])
        if not found or (found.group(1)[0] == "`" and "`" in found.group(2)):
            buffer.append(lines[index])
            index += 1
            continue
        segments += _comment_segments("\n".join(buffer))
        buffer = []
        end = _fence_end(lines, index, found.group(1))
        stop = end if end is not None else len(lines)
        segments.append(("fence", found.group(2).strip(), "\n".join(lines[index + 1:stop]), index + 1))
        index = stop + 1
    return segments + _comment_segments("\n".join(buffer))


def _decorate_text(text: str, known: set[int]) -> str:
    """エスケープ済みの本文の断片に、斜体と引用のリンクを追加する。"""
    text = _ITALIC_STAR.sub(r"<em>\1</em>", text)
    text = _ITALIC_UNDER.sub(r"<em>\1</em>", text)

    def cite(found: re.Match) -> str:
        number = int(found.group(1))
        return f'<a class="cite" href="#q-{number}">[{number}]</a>' if number in known else found.group(0)
    return _CITE.sub(cite, text)


def decorate(rendered: str, known: set[int]) -> str:
    """skin.md_html が組んだ HTML の本文の文字だけに、斜体と引用のリンクを追加する（code・pre・a の中は触らない）。"""
    depth = dict.fromkeys(_OPAQUE_TAGS, 0)
    out = []
    for token in _TAG_SPLIT.split(rendered):
        if token.startswith("<") and token.endswith(">"):
            name = _TAG_NAME.match(token)
            if name and name.group(2).lower() in depth:
                depth[name.group(2).lower()] += -1 if name.group(1) else 1
            out.append(token)
        else:
            out.append(token if any(v > 0 for v in depth.values()) else _decorate_text(token, known))
    return "".join(out)


def _fence_html(info: str, body: str, line: int, charts: dict[int, dict]) -> str:
    """フェンス付きコード。chart は検証済みの値から決まった形で描き、それ以外はコードとして文字のまま出す。"""
    kind = info.split(" ")[0].lower() if info else ""
    if kind == "chart" and line in charts:
        return chart_html(charts[line])
    css = f' class="language-{kind}"' if _LANG_CLASS.fullmatch(kind) and kind != "chart" else ""
    return f"<pre><code{css}>{_e(body)}</code></pre>"


def _rival_heading_overlap(segments: list[tuple], index: int, title: str) -> tuple[bool, bool]:
    """対立区画直後の見出しが題名や「対立」ラベルと重なるかを（題名重複, 対立語あり）で返す。"""
    if index + 1 >= len(segments) or segments[index + 1][0] != "md":
        return False, False
    first = next((line.strip() for line in segments[index + 1][1].splitlines() if line.strip()), "")
    heading = re.match(r"^#{2,6}\s+(.+)$", first)
    if not heading:
        return False, False
    raw_h = heading.group(1)
    has_rival_word = "対立" in raw_h
    if not title:
        return False, has_rival_word
    norm = lambda s: re.sub(r"[\s　（）()：:・、。？?！!—―-]+", "", s).lower()
    h, t = norm(raw_h), norm(title)
    if not h or not t:
        return False, has_rival_word
    prefix = min(len(t), 8)
    dup = t in h or h in t or (prefix >= 6 and t[:prefix] in h)
    return dup, has_rival_word


def render_markdown(text: str, *, known: set[int], charts: dict[int, dict], rival_titles: dict[str, str]) -> str:
    """番号つきの原稿（[1] 形式の引用）を HTML にする。生 HTML は出さない（全部エスケープ）。"""
    out: list[str] = []
    in_rival = False
    segments = split_segments(text)
    for idx, segment in enumerate(segments):
        kind = segment[0]
        if kind == "md":
            out.append(decorate(skin.md_html(segment[1]), known))
        elif kind == "fence":
            out.append(_fence_html(segment[1], segment[2], segment[3], charts))
        elif kind == "rival_open":
            out.append("</aside>" if in_rival else "")
            title = rival_titles.get(segment[1], "")
            dup_title, has_rival_word = _rival_heading_overlap(segments, idx, title)
            if dup_title and has_rival_word:
                # 本文側の見出しが既に「対立説明…」と題名の両方を名乗るため、上の見出しラベルを省く
                out.append('<aside class="rival" role="note" aria-label="対立する説明">')
            else:
                show_title = bool(title) and not dup_title
                out.append(f'<aside class="rival" role="note"><p class="rival-tag">対立する説明'
                           f'{"：" + _e(title) if show_title else ""}</p>')
            in_rival = True
        elif in_rival:
            out.append("</aside>")
            in_rival = False
    return "".join(out) + ("</aside>" if in_rival else "")


# ---------------------------------------------------------------------------
# 4. chart（検証済みの値から決まった形で描く）
# ---------------------------------------------------------------------------

_SVG_W, _SVG_H = 640, 320
_BAR_SVG_W = 420
_SVG_LEFT, _SVG_RIGHT, _SVG_TOP, _SVG_BOTTOM = 56, 24, 20, 64
_SVG_LABEL_LIMIT = 40
_TABLE_LIMIT = 24


def _chart_grid(chart: dict) -> tuple[list[str], list[dict[str, str]]]:
    """（ラベルの並び・系列ごとの ラベル→値の文字列）。同じラベルが重なれば先の値を採る。"""
    labels: list[str] = []
    values: list[dict[str, str]] = []
    for series in chart["series"]:
        mapping: dict[str, str] = {}
        for point in series["points"]:
            mapping.setdefault(point["label"], point["value"])
            if point["label"] not in labels:
                labels.append(point["label"])
        values.append(mapping)
    return labels, values


def _num(text: str) -> float:
    try:
        return float(Decimal(text))
    except (InvalidOperation, ValueError):
        return 0.0


def _chart_table(chart: dict) -> str:
    labels, values = _chart_grid(chart)
    head = "".join(f"<th>{_e(s['name'])}</th>" for s in chart["series"])
    rows = "".join(f"<tr><th scope=\"row\">{_e(label)}</th>"
                   + "".join(f"<td>{_e(v.get(label, '—'))}</td>" for v in values) + "</tr>" for label in labels)
    return (f'<div class="tablewrap"><table><thead><tr><th></th>{head}</tr></thead><tbody>{rows}</tbody></table></div>')


def _y_scale(numbers: list[float], *, include_zero: bool) -> tuple[float, float]:
    low, high = min(numbers), max(numbers)
    if include_zero:
        low, high = min(low, 0.0), max(high, 0.0)
    if high == low:
        return low - 1.0, high + 1.0
    return low, high


def _series_coords(mapping: dict[str, str], labels: list[str], low: float, high: float) -> list[tuple[float, float, str]]:
    """1 系列の（x・y・値の文字列）。X はラベルの並び、Y は値の大きさに比例させる。"""
    plot_w, plot_h = _SVG_W - _SVG_LEFT - _SVG_RIGHT, _SVG_H - _SVG_TOP - _SVG_BOTTOM
    return [(_SVG_LEFT + (position + 0.5) * plot_w / len(labels),
             _SVG_TOP + plot_h - (_num(mapping[label]) - low) / (high - low) * plot_h, mapping[label])
            for position, label in enumerate(labels) if label in mapping]


def _series_marks(coords: list[tuple[float, float, str]], cls: str, *, connect: bool, show_values: bool) -> list[str]:
    parts = []
    if connect and len(coords) > 1:
        parts.append(f'<polyline class="ln {cls}" fill="none" points="{" ".join(f"{x:.1f},{y:.1f}" for x, y, _ in coords)}"/>')
    for x, y, text in coords:
        parts.append(f'<circle class="pt {cls}" cx="{x:.1f}" cy="{y:.1f}" r="4"/>')
        if show_values:
            parts.append(f'<text class="vl" x="{x:.1f}" y="{y - 8:.1f}" text-anchor="middle">{_e(text)}</text>')
    return parts


def _plot_points(chart: dict, labels: list[str], values: list[dict[str, str]]) -> tuple[list[str], str]:
    """折れ線と散布図。X はラベルの並び、Y は値（軸の数字は載せない＝検証していない数を作らない）。"""
    numbers = [_num(v) for mapping in values for v in mapping.values()]
    low, high = _y_scale(numbers, include_zero=False)
    plot_w = _SVG_W - _SVG_LEFT - _SVG_RIGHT
    parts: list[str] = []
    for index, mapping in enumerate(values):
        parts += _series_marks(_series_coords(mapping, labels, low, high), f"s{index % 5}",
                               connect=chart["type"] == "line", show_values=len(numbers) <= _SVG_LABEL_LIMIT)
    axis = [f'<text class="xl" x="{_SVG_LEFT + (i + 0.5) * plot_w / len(labels):.1f}" y="{_SVG_H - _SVG_BOTTOM + 18}" '
            f'text-anchor="middle">{_e(_cap(label, 12))}</text>' for i, label in enumerate(labels)] if len(labels) <= 16 else []
    return parts + axis, f'<line class="axis" x1="{_SVG_LEFT}" y1="{_SVG_H - _SVG_BOTTOM}" x2="{_SVG_W - _SVG_RIGHT}" y2="{_SVG_H - _SVG_BOTTOM}"/>'


def _plot_bars(labels: list[str], values: list[dict[str, str]], series_count: int) -> tuple[list[str], int]:
    """横棒。項目名を棒の上段に左揃えで置き、背景トラックを置かずゼロ線と棒だけで組む。

    Why: 背景トラックを全幅に敷くと負の数値ラベルと衝突し進捗バーのように見える。
    項目名を上段 x=0 に揃えて基準幅を 500 に絞ると、デスクトップでもスマホでも見切れず読める。
    """
    numbers = [_num(v) for mapping in values for v in mapping.values()]
    low, high = _y_scale(numbers, include_zero=True)
    has_neg = low < 0.0
    pad_l = 54 if has_neg else 0
    pad_r = 62
    plot_w = _BAR_SVG_W - pad_l - pad_r
    zero_x = pad_l + (0.0 - low) / (high - low) * plot_w
    bar_h, bar_gap = 12, 18
    block_h = 26 + series_count * bar_gap + 12
    top_margin = 8
    parts: list[str] = []
    axis_bottom = top_margin + len(labels) * block_h - 8
    # 項目ごとの薄い水平区切り線（進捗トラックではなく図譜の目盛り罫）
    for row in range(1, len(labels)):
        sep_y = top_margin + row * block_h - 6
        parts.append(f'<line class="rule" x1="0" y1="{sep_y}" x2="{_BAR_SVG_W}" y2="{sep_y}"/>')
    # ゼロ基準線だけを引き、未検証の目盛り数字は作らない
    parts.append(f'<line class="axis" x1="{zero_x:.1f}" y1="{top_margin}" x2="{zero_x:.1f}" y2="{axis_bottom}"/>')
    for row, label in enumerate(labels):
        y0 = top_margin + row * block_h
        parts.append(f'<text class="xl" x="0" y="{y0 + 16}">{_e(_cap(label, 28))}</text>')
        for index, mapping in enumerate(values):
            if label not in mapping:
                continue
            val = _num(mapping[label])
            x = pad_l + (val - low) / (high - low) * plot_w
            bar_x, bar_w = min(x, zero_x), max(2.0, abs(x - zero_x))
            y = y0 + 23 + index * bar_gap
            # 単系列で負の値を含むグラフは、正と負を色相（琥珀と墨混ぜ紅紫）で分ける
            cls = "s-neg" if series_count == 1 and val < 0 else f"s{index % 5}"
            parts.append(f'<rect class="bar {cls}" x="{bar_x:.1f}" y="{y}" width="{bar_w:.1f}" height="{bar_h}" rx="2"/>')
            if val < 0:
                parts.append(f'<text class="vl" x="{bar_x - 7:.1f}" y="{y + 11}" text-anchor="end">{_e(mapping[label])}</text>')
            else:
                parts.append(f'<text class="vl" x="{bar_x + bar_w + 7:.1f}" y="{y + 11}" text-anchor="start">{_e(mapping[label])}</text>')
    return parts, axis_bottom + 10


def _chart_svg(chart: dict) -> str:
    labels, values = _chart_grid(chart)
    if chart["type"] == "bar":
        parts, height = _plot_bars(labels, values, len(values))
        width, extra, kind_cls = _BAR_SVG_W, "", " chart-bar"
    else:
        parts, extra = _plot_points(chart, labels, values)
        width, height, kind_cls = _SVG_W, _SVG_H, ""
    total = sum(len(m) for m in values)
    summary = f'{chart["title"]}（{len(values)} 系列・{total} 点）'
    return (f'<div class="chart-scroll"><svg class="chart-svg{kind_cls}" role="img" aria-label="{_e(summary)}" '
            f'viewBox="0 0 {width} {height}" width="{width}" height="{height}" xmlns="http://www.w3.org/2000/svg">'
            f'{extra}{"".join(parts)}</svg></div>')


def _chart_legend(chart: dict) -> str:
    if len(chart["series"]) < 2:
        return ""
    return '<p class="legend">' + " ".join(f'<span class="k s{i % 5}">■</span>{_e(s["name"])}'
                                           for i, s in enumerate(chart["series"])) + "</p>"


def chart_html(chart: dict) -> str:
    """検証済みの chart（article.check_article の charts の 1 件）を、表か決まった形の SVG にする。書き手の生 SVG は使わない。"""
    caption = f"<figcaption>{_e(chart['title'])}</figcaption>"
    if chart["type"] == "table":
        return f'<figure class="chart">{caption}{_chart_table(chart)}</figure>'
    points = sum(len(s["points"]) for s in chart["series"])
    data = (f'<details class="chart-data"><summary>数値の表</summary>{_chart_table(chart)}</details>'
            if points <= _TABLE_LIMIT else "")
    return f'<figure class="chart">{caption}{_chart_svg(chart)}{_chart_legend(chart)}{data}</figure>'


# ---------------------------------------------------------------------------
# 5. 材料の収集
# ---------------------------------------------------------------------------

def _safe_json(topic: Path, name: str) -> dict | None:
    try:
        return experiment.read_json_object(topic, name)
    except (ValueError, OSError):
        return None


def _safe_records(topic: Path, name: str) -> list[dict]:
    try:
        return experiment.read_jsonl_records(topic, name)
    except (ValueError, OSError):
        return []


def read_digest(topic: Path) -> dict | None:
    """topic の digest.json を読むだけ（変更しない）。無ければ None、symlink・巨大・壊れたものは ValueError。"""
    path = Path(os.path.realpath(topic)) / DIGEST_FILE
    raw = Path(topic) / DIGEST_FILE
    if raw.is_symlink():
        raise ValueError("digest.json が symlink")
    if not path.exists():
        return None
    if not path.is_file() or path.stat().st_size > MAX_DIGEST_BYTES:
        raise ValueError("digest.json を読めない（通常のファイルでない・大きすぎる）")
    try:
        data = json.loads(path.read_bytes().decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError(f"digest.json を読めない: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("digest.json の最上位がオブジェクトでない")
    return data


def effective_gear(topic: Path, gear: int | None, *, has_article: bool) -> int:
    """gear の指定が無いときは、台帳の meta の gear（無ければ、原稿があれば 3・無ければ 1）。"""
    if gear is not None:
        if type(gear) is not int or gear not in ledger.GEARS:
            raise ValueError("gear は 1・2・3 のどれか")
        return gear
    if not has_article:
        return 1
    try:
        value = ledger.load_meta(topic).get("gear")
    except ValueError:
        return 3
    return value if type(value) is int and value in ledger.GEARS else 3


def study_enabled(include_study: bool | None, gear: int, has_digest: bool) -> bool:
    """学習ビューを付けるか。指定が無ければ Gear 1 で digest.json があるときだけ。明示の指定が最優先。"""
    if include_study is None:
        return gear == 1 and has_digest
    return bool(include_study)


class Material:
    """ページを組むための材料。原稿・台帳・監査・digest をここへ集める。"""

    def __init__(self, topic: Path) -> None:
        self.topic = Path(os.path.realpath(topic))
        self.reader = SourceReader(self.topic)
        self.closure: dict | None = None
        self.compiled: dict | None = None
        self.facts: dict[str, dict] = {}
        self.digest: dict | None = None
        self.include_quiz = False
        self.gear = 1
        self.views: list[str] = []
        self.title = self.topic.name
        self.question = ""
        self._body_cache: dict[int | None, str] = {}
        self._body_text = ""

    @property
    def has_audit(self) -> bool:
        return "audit" in self.views

    @property
    def order(self) -> dict[str, int]:
        return (self.compiled or {}).get("citation_map", {})

    def cards(self) -> list[tuple[int, dict]]:
        rows = (self.compiled or {}).get("citations", [])
        return [(row["n"], self.facts[row["fid"]]) for row in rows if row.get("fid") in self.facts]

    def rival_titles(self) -> dict[str, str]:
        return {r["id"]: r.get("title", "") for r in (self.compiled or {}).get("rivals", []) if "id" in r}

    def body_lines(self) -> list[str]:
        return self._body_text.split("\n")

    def adopt_title(self) -> None:
        """原稿の最初の H1 を、ページの題にして本文から外す（見出しが 2 つ並ばないように）。"""
        lines = (self.compiled or {}).get("numbered_markdown", "").split("\n")
        heading = next((i for i, line in enumerate(lines) if line.strip()), None)
        found = _H1.match(lines[heading]) if heading is not None else None
        if found:
            self.title = found.group(1)
            lines = lines[:heading] + [""] + lines[heading + 1:]
        self._body_text = "\n".join(lines)

    def body_html(self, keep_lines: int | None = None) -> str:
        if keep_lines in self._body_cache:
            return self._body_cache[keep_lines]
        lines = self.body_lines()
        text = "\n".join(lines if keep_lines is None else lines[:keep_lines])
        charts = {c["line"]: c for c in (self.compiled or {}).get("charts", [])}
        rendered = render_markdown(text, known=set(self.order.values()), charts=charts, rival_titles=self.rival_titles())
        self._body_cache[keep_lines] = rendered
        return rendered


def _load_article_side(material: Material, gear: int, article_path: Path | None, allow_hard_error: bool) -> dict | None:
    """原稿・台帳・監査の材料を集める。Hard Error で書き出さないときは、その結果の辞書を返す。"""
    material.closure = audit.evaluate_closure(material.topic, gear=gear, article_path=article_path)
    if material.closure["verdict"] == "HARD_ERROR" and not allow_hard_error:
        return {"ok": False, "refused": True, "path": None, "verdict": "HARD_ERROR", "gear": gear,
                "hard_errors": material.closure["hard_errors"], "audit_split": False, "audit_file": None}
    material.compiled = article.check_article(material.topic, article_path=article_path)
    material.facts = ledger.active_facts(material.topic)
    material.adopt_title()
    material.views += ["insight", "audit"]
    material.question = str(_ledger_question(material.topic))
    return None


def _attach_study(material: Material, include_quiz: bool, *, has_article: bool) -> None:
    digest = material.digest or {}
    material.views.append("study")
    material.include_quiz = bool(include_quiz)
    material.question = material.question or str(digest.get("question") or "")
    if not has_article:
        material.title = str(digest.get("title") or material.title)


def gather(topic: Path, *, gear: int | None, include_study: bool | None, include_quiz: bool,
           article_path: Path | None, allow_hard_error: bool) -> Material | dict:
    """材料を集める。Hard Error のとき（allow_hard_error でなければ）、書き出さない結果の辞書を返す。"""
    material = Material(topic)
    has_article = article_path is not None or (material.topic / article.ARTICLE_FILE).is_file()
    use_gear = effective_gear(material.topic, gear, has_article=has_article)
    material.digest = read_digest(material.topic)
    if has_article:
        refused = _load_article_side(material, use_gear, article_path, allow_hard_error)
        if refused is not None:
            return refused
    study = study_enabled(include_study, use_gear, material.digest is not None)
    if study and material.digest is None:
        raise ValueError("学習ビューを求められたが、digest.json が無い")
    if study:
        _attach_study(material, include_quiz, has_article=has_article)
    if not material.views:
        raise ValueError("表示できるものが無い（article.md と台帳、または digest.json が必要）")
    material.gear = use_gear
    return material


def _ledger_question(topic: Path) -> str:
    try:
        return ledger.load_meta(topic).get("question", "")
    except ValueError:
        return ""


# ---------------------------------------------------------------------------
# 6. 洞察ビュー（開示の帯・本文・引用カード）
# ---------------------------------------------------------------------------

def _verdict_html(closure: dict) -> str:
    verdict = closure["verdict"]
    count = closure.get("disclosure_count", 0)
    assurance = closure.get("assurance_label", "監査なし")
    cls = VERDICT_CLASSES.get(verdict, "v-error")
    ja = VERDICT_LABELS.get(verdict, verdict)
    count_html = f'<span class="badge">開示 {count} 件</span>' if count else ""
    return (f'<p class="verdict {cls}">'
            f'<span class="v-head"><span class="v-status"><span class="v-dot" aria-hidden="true"></span>'
            f'<b class="v-ja">{_e(ja)}</b></span> <span class="v-code">{_e(verdict)}</span></span>'
            f'<span class="assurance">監査の保証強度: <b>{_e(assurance)}</b></span>'
            f'{count_html}</p>')


def _assurance_html(closure: dict) -> str:
    model = closure.get("threat_model") or audit.THREAT_MODEL
    defends = "".join(f"<li>{_e(x)}</li>" for x in model.get("defends_against", []))
    cannot = "".join(f"<li>{_e(x)}</li>" for x in model.get("cannot_defend_against", []))
    return (f'<details class="threat"><summary>この保証が防げること・防げないこと</summary>'
            f'<div class="threat-body"><p class="blk-title">防げること</p><ul>{defends}</ul>'
            f'<p class="blk-title">防げないこと（正直な限界）</p><ul>{cannot}</ul></div></details>')


def _disclosures_details_html(m: Material, closure: dict, detail: Detail) -> str:
    """開示と注意を折りたたみで収め、ファーストビューで本文の結論が読める高さに保つ。

    Why: 開示の箇条書きを冒頭で全件展開すると、結論の見出しが画面外へ押し出される。
    ただし盲検不合格などの重大開示だけは、折りたたみの外にも短い告知行を添える。
    """
    items = _disclosure_items(m, closure)
    warnings = [_e(public_text(w, m.order)) for w in closure.get("warnings", [])]
    if not items and not warnings:
        return ""
    count = closure.get("disclosure_count", len(items))
    label = f"開示の詳細（{count} 件）" if items else f"注意（{len(warnings)} 件）"
    inner = (_list_html("開示", items, detail, "disclosures")
             + _list_html("注意", warnings, detail, "warnings"))
    return f'<details class="banner-disclosures"><summary>{_e(label)}</summary>{inner}</details>'


def _critical_disclosure_html(m: Material, closure: dict) -> str:
    """盲検不合格など、折りたたまず読者に即座に伝えるべき開示だけを 1 行で出す。"""
    urgent = [d for d in closure.get("disclosures", []) if d.get("kind") == "blind_failed"]
    if not urgent:
        return ""
    lines = "".join(f"<li>{_e(public_text(d.get('message', ''), m.order))}</li>" for d in urgent)
    return f'<div class="blk urgent"><p class="blk-title">重大な開示</p><ul>{lines}</ul></div>'


def _list_html(title: str, items: list[str], detail: Detail, cls: str = "") -> str:
    if not items:
        return ""
    shown, hidden = _limited(items, detail)
    return (f'<div class="blk {cls}"><p class="blk-title">{_e(title)}</p><ul>'
            + "".join(f"<li>{item}</li>" for item in shown) + f"</ul>{_omitted(hidden)}</div>")


# F 事実・D 派生・P 予測・A 反証・R 対立説明・X 実験。本文に出すと内部の台帳の番号が露出する
_INTERNAL_ID = re.compile(r"(?<![A-Za-z0-9_])[FDPARX][1-9][0-9]*(?![A-Za-z0-9_])")


def public_text(text: object, order: dict[str, int]) -> str:
    """開示の文から内部 ID を外す。引用した事実は表示番号 [n]、それ以外は「一部の記録」に言い換える。"""
    return _INTERNAL_ID.sub(lambda f: f"[{order[f.group(0)]}]" if f.group(0) in order else "一部の記録", str(text))


def _disclosure_items(m: Material, closure: dict) -> list[str]:
    return [_e(public_text(d.get("message", ""), m.order)) for d in closure.get("disclosures", [])]


def _downgrade_items(m: Material, closure: dict) -> list[str]:
    return [f'<b>{_e(d["claim"])}</b> <span class="tag">{_e(d.get("label", audit.DOWNGRADE_LABEL))}</span>'
            f' <small>{_e(public_text("／".join(d.get("reasons", [])), m.order))}</small>'
            for d in closure.get("downgraded_claims", [])]


def _structured_handoffs(m: Material, closure: dict) -> list[dict]:
    """構造化した引き継ぎ（{url, kind, handoff, image_urls, reason}）。閉包に無ければ frontier.json から読む（読むだけ）。"""
    listed = closure.get("handoffs")
    if isinstance(listed, list):
        return [h for h in listed if isinstance(h, dict)]
    try:
        loaded = frontier.load_frontier(m.topic).get("handoffs", [])
    except (OSError, ValueError):
        return []
    return [h for h in loaded if isinstance(h, dict)]


def _handoff_items(closure: dict, m: Material | None = None) -> list[str]:
    """手で確認してほしい URL の一覧。構造化した引き継ぎは区分と画像の URL も添え、URL だけの入力（handoff_urls）も受ける。"""
    structured = _structured_handoffs(m, closure) if m is not None else [h for h in closure.get("handoffs", []) if isinstance(h, dict)]
    items: list[str] = []
    seen: set[str] = set()
    seen_nodes: set[tuple[str, str, str]] = set()
    for h in structured:
        url = h.get("url")
        if not isinstance(url, str):
            continue
        node_id = h["node_id"] if isinstance(h.get("node_id"), str) else ""
        if url:
            if url in seen:
                continue
            seen.add(url)
            target = _link(url, url)
        else:
            # ノード単位の引き継ぎ（URL が無い）。空の <a href=""> にせず、枝の名前で示す
            node_key = (url, node_id, str(h.get("kind", "")))
            if node_key in seen_nodes:
                continue
            seen_nodes.add(node_key)
            target = f"<span>枝 {_e(node_id)}</span>" if node_id else "<span>引き継ぎ</span>"
        vision = h.get("handoff") == "vision_required" or h.get("kind") == "image_locked" or h.get("needs") == "vision"
        tag = '<span class="tag">画像を見て確かめる</span> ' if vision else ""
        reason = f' <small>{_e(h["reason"])}</small>' if isinstance(h.get("reason"), str) and h["reason"] else ""
        images = [u for u in h.get("image_urls", []) if isinstance(u, str)][:10] if isinstance(h.get("image_urls"), list) else []
        image_html = (" <small>画像: " + " ".join(_link(u, f"[{i}]") for i, u in enumerate(images, 1)) + "</small>") if images else ""
        items.append(f"{tag}{target}{reason}{image_html}")
    items += [_link(url, url) for url in closure.get("handoff_urls", []) if isinstance(url, str) and url and url not in seen]
    return items


def _premise_html(m: Material) -> str:
    premise = _safe_json(m.topic, audit.PREMISE_FILE)
    if not premise:
        return ""
    status = premise.get("status")
    if status == "pending_approval":
        return '<div class="blk premise"><p class="blk-title">前提監査</p><p>前提監査はユーザーの承認待ちで、まだ発動していません。</p></div>'
    stamp = premise.get("opening_stamp") or "依頼文の前提を、一次の証拠で確かめ直した"
    cites = " ".join(f'<a class="cite" href="#q-{m.order[f]}">[{m.order[f]}]</a>'
                     for f in premise.get("refuting_fids", []) if f in m.order)
    return (f'<div class="blk premise"><p class="blk-title">前提監査（この調べは、元の問いの前提から確かめ直した）</p>'
            f'<p>{_e(stamp)}</p><p>元の問い: {_e(premise.get("original_question", ""))}</p>'
            f'<p>依頼文の引用: {_e(premise.get("question_quote", ""))} {cites}</p></div>')


def banner_html(m: Material, detail: Detail) -> str:
    closure = m.closure
    if closure is None:
        return ""
    errors = [_e(public_text(e.get("message", ""), m.order)) for e in closure.get("hard_errors", [])]
    toggles = _disclosures_details_html(m, closure, detail) + _assurance_html(closure)
    parts = [_verdict_html(closure),
             f'<div class="colophon-toggles">{toggles}</div>',
             _critical_disclosure_html(m, closure),
             _premise_html(m),
             _list_html("未解決／判定不能に下げた結論", _downgrade_items(m, closure), detail, "downgrades"),
             _list_html("手で確かめてほしい URL（取得できなかった資料）", _handoff_items(closure, m), detail, "handoffs"),
             _list_html("Hard Error", errors, detail, "errors")]
    return f'<section class="banner" aria-label="保証と開示">{"".join(parts)}</section>'


def insight_panel(m: Material, detail: Detail, *, keep_lines: int | None = None) -> str:
    cards = "".join(_quote_card(n, fact, m.reader, detail) for n, fact in m.cards())
    notice = ('<p class="note">本文が表示の上限を超えたため、途中までを表示しています。全文は article.md にあります。</p>'
              if keep_lines is not None else "")
    sources = f'<section class="cards"><h2>引用</h2>{cards}</section>' if cards else ""
    return f'{banner_html(m, detail)}<div class="md body">{m.body_html(keep_lines)}{notice}</div>{sources}'


# ---------------------------------------------------------------------------
# 7. 監査証跡ビュー
# ---------------------------------------------------------------------------

def _fact_heading(fid: str, order: dict[str, int]) -> str:
    return f"{fid} → [{order[fid]}]" if fid in order else f"{fid}（原稿では未引用）"


def _fact_entry(fid: str, fact: dict, m: Material, detail: Detail) -> str:
    published = fact.get("published") or "公開日不明"
    tier = TIER_LABELS.get(fact.get("provenance_tier"), str(fact.get("provenance_tier")))
    where = f'{fact.get("file")}:{fact.get("line")}'
    origin_label = _origin_label(fact)
    origin_key = str(fact.get("origin_key") or "")
    short_key = _short_url_label(origin_key) if origin_key.startswith(("http://", "https://")) else origin_key
    key_item = "origin_key: 同上" if short_key and short_key == origin_label else f"origin_key: {short_key}"
    # 200 件を超える縮約段（context < 0）では span を増やさず DOM 上限内に収める
    if detail.context >= 0:
        meta = (f'<p class="meta"><span>{_link(fact.get("url"), origin_label)}</span>'
                f'<span>{_e(key_item)}</span>'
                f'<span>{_e(tier)}（{_e(fact.get("provenance_tier"))}）</span>'
                f'<span>{_e(published)}</span>'
                f'<span>{_e(where)}</span></p>')
    else:
        meta = (f'<p class="meta">{_link(fact.get("url"), origin_label)} ・ {_e(key_item)}'
                f' ・ {_e(tier)}（{_e(fact.get("provenance_tier"))}） ・ {_e(published)} ・ {_e(where)}</p>')
    warns = "".join(f'<p class="warn">省略の警告: {_e(w)}</p>' for w in fact.get("omission_warnings", []) or [])
    anchor = f'id="f-{_e(fid)}"'
    return (f'<article class="fact" {anchor}><h4>{_e(_fact_heading(fid, m.order))}</h4>{meta}'
            f'{_quote_body(fact, m.reader, detail)}{warns}</article>')


def _ordered_facts(m: Material) -> list[tuple[str, dict]]:
    cited = sorted((fid for fid in m.facts if fid in m.order), key=lambda f: m.order[f])
    rest = sorted((fid for fid in m.facts if fid not in m.order), key=lambda f: int(f[1:]) if f[1:].isdigit() else 0)
    return [(fid, m.facts[fid]) for fid in [*cited, *rest]]


def _facts_section(m: Material, detail: Detail) -> str:
    shown, hidden = _limited(_ordered_facts(m), detail)
    body = "".join(_fact_entry(fid, fact, m, detail) for fid, fact in shown)
    return f'<section><h3>検証済みの事実</h3>{body or "<p>なし</p>"}{_omitted(hidden)}</section>'


def _derived_entry(record: dict, facts: dict[str, dict]) -> str:
    spec = {k: record.get(k) for k in ("expr", "inputs", "round_digits", "expected")}
    computed, _, problems = ledger.evaluate_spec(spec, facts)
    inputs = "、".join(f'{name} = {item.get("fid")} の {item.get("number")} {item.get("unit", "")}'.strip()
                      for name, item in sorted((record.get("inputs") or {}).items()) if isinstance(item, dict))
    state = ("再計算できない: " + "；".join(problems)) if problems else (
        f'再計算値 {computed} {record.get("unit", "")}'.strip()
        + ("" if computed == record.get("computed") else "（台帳の値と食い違う）"))
    return (f'<li><b>{_e(record.get("id"))}</b> {_e(record.get("label", ""))}: <code>{_e(record.get("expr"))}</code>'
            f' <small>{_e(inputs)}</small> → {_e(state)}</li>')


def _derived_section(m: Material, detail: Detail) -> str:
    records = [r for r in ledger.read_records(m.topic, "D")
               if r.get("status") == ledger.STATUS_ACTIVE and isinstance(r.get("id"), str)]
    shown, hidden = _limited(records, detail)
    if not records:
        return ""
    return f'<section><h3>派生式</h3><ul>{"".join(_derived_entry(r, m.facts) for r in shown)}</ul>{_omitted(hidden)}</section>'


def _experiment_entry(record: dict) -> str:
    """実験 1 件。T0 は式を、T1・T2 は式を持たないため、コードのハッシュ（先頭 12 桁）で何を走らせたかを示す。"""
    expr = record.get("expr")
    sha = record.get("code_sha256")
    if isinstance(expr, str) and expr:
        what = f" <code>{_e(expr)}</code>"
    elif isinstance(sha, str) and sha:
        what = f" <small>コード SHA-256 <code>{_e(sha[:12])}</code></small>"
    else:
        what = ""
    return (f'<li><b>{_e(record.get("id"))}</b> {_e(record.get("tier"))} {_e(record.get("label", ""))}'
            f'{what} → {_e(record.get("result", ""))}'
            f'<br><small>{_e(record.get("isolation_disclosure", ""))}。独立系統数へ算入しない</small></li>')


def _experiments_section(m: Material, detail: Detail) -> str:
    records = _safe_records(m.topic, experiment.EXPERIMENTS_FILE)
    if not records:
        return ""
    shown, hidden = _limited(records, detail)
    return f'<section><h3>実験</h3><ul>{"".join(_experiment_entry(r) for r in shown)}</ul>{_omitted(hidden)}</section>'


def _rival_entry(record: dict, order: dict[str, int]) -> str:
    opposing = " ".join(f"[{order[f]}]" if f in order else _e(f) for f in record.get("opposing_fids", []) if isinstance(f, str))
    return (f'<li><b>{_e(record.get("id"))}</b> {_e(record.get("title", ""))}: 反論の対象「{_e(record.get("target_claim", ""))}」'
            f' ・ 反対の事実 {opposing}</li>')


def _rivals_section(m: Material, detail: Detail) -> str:
    records = [r for r in ledger.read_records(m.topic, "R") if r.get("status") == ledger.STATUS_ACTIVE]
    if not records:
        return ""
    shown, hidden = _limited(records, detail)
    return f'<section><h3>対立する説明</h3><ul>{"".join(_rival_entry(r, m.order) for r in shown)}</ul>{_omitted(hidden)}</section>'


def _proof_text(proof: object) -> str:
    if not isinstance(proof, dict):
        return "証明なし"
    parts = []
    fails = proof.get("fetch_fail_urls")
    if isinstance(fails, list) and fails:
        parts.append(f"取得失敗 {len(fails)} 件")
    attempts = proof.get("search_attempts")
    if isinstance(attempts, list) and attempts:
        parts.append(f"検索の記録 {len(attempts)} 件")
    if proof.get("frontier_budget_exhausted"):
        parts.append("予算の使い切り")
    return "・".join(parts) or "証明の内容なし"


def _open_test_entry(record: dict) -> str:
    return (f'<li><b>{_e(record.get("test_id"))}</b> [{_e(record.get("status"))}・優先度 {_e(record.get("priority"))}]'
            f' {_e(record.get("description", ""))}<br><small>証明: {_e(_proof_text(record.get("proof")))}</small></li>')


def _open_tests_section(m: Material, detail: Detail) -> str:
    records = _safe_records(m.topic, audit.OPEN_TESTS_FILE)
    if not records:
        return ""
    shown, hidden = _limited(records, detail)
    return f'<section><h3>反証課題（4 状態）</h3><ul>{"".join(_open_test_entry(r) for r in shown)}</ul>{_omitted(hidden)}</section>'


def _concern_entry(concern: dict) -> str:
    claims = "、".join(c for c in concern.get("affected_claims", []) if isinstance(c, str))
    return (f'<li><b>{_e(concern.get("id"))}</b> [{_e(concern.get("resolution"))}] {_e(concern.get("summary", ""))}'
            f'{"<br><small>影響する結論: " + _e(claims) + "</small>" if claims else ""}</li>')


def _concerns_section(m: Material, detail: Detail) -> str:
    receipt = _safe_json(m.topic, audit.RECEIPT_FILE)
    concerns = [c for c in (receipt or {}).get("concerns", []) if isinstance(c, dict)]
    if not concerns:
        return ""
    shown, hidden = _limited(concerns, detail)
    return f'<section><h3>監査の懸念（4 つの決着）</h3><ul>{"".join(_concern_entry(c) for c in shown)}</ul>{_omitted(hidden)}</section>'


def _blind_section(m: Material) -> str:
    result = _safe_json(m.topic, audit.BLIND_RESULT_FILE)
    if not result:
        return ""
    label = result.get("disclosure_label") or ("合格" if result.get("passed") else "未合格")
    return (f'<section><h3>盲検</h3><p>結果: <b>{_e(label)}</b>（状態 {_e(result.get("status"))}・'
            f'試行 {_e(result.get("attempt"))} 回目・正解 {_e(result.get("correct_count", result.get("correct", "")))}）</p></section>')


def _hashes_section(m: Material) -> str:
    hashes = (m.compiled or {}).get("bundle_hashes", {})
    rows = "".join(f"<li><b>{_e(k)}</b>: <code>{_e(v)}</code></li>" for k, v in sorted(hashes.items()))
    return f'<section><h3>ハッシュ束</h3><ul>{rows}</ul></section>' if rows else ""


def audit_panel(m: Material, detail: Detail) -> str:
    """監査証跡ビューの中身（事実・派生式・実験・対立説明・反証課題・監査の懸念・盲検・ハッシュ束）。"""
    sections = (_facts_section(m, detail), _derived_section(m, detail), _experiments_section(m, detail),
                _rivals_section(m, detail), _open_tests_section(m, detail), _concerns_section(m, detail),
                _blind_section(m), _hashes_section(m))
    return "".join(sections)


# ---------------------------------------------------------------------------
# 8. 学習ビュー（既存の digest.json から）
# ---------------------------------------------------------------------------

def _sentences(value: object) -> list[tuple[str, list[dict]]]:
    out = []
    for item in value if isinstance(value, list) else []:
        if isinstance(item, str):
            out.append((item, []))
        elif isinstance(item, dict) and isinstance(item.get("text"), str):
            quotes = [q for q in item.get("quotes", []) if isinstance(q, dict)]
            out.append((item["text"], quotes))
    return out


def _quote_blocks(quotes: list[dict], detail: Detail) -> str:
    rows = "".join(f'<blockquote{skin.lang_attr(str(q.get("text", "")))}><p>{_e(_cap(str(q.get("text", "")), detail.line_cap))}</p>'
                   f'<footer>{_e(q.get("file", ""))}:{_e(q.get("line", ""))}</footer></blockquote>' for q in quotes)
    return f'<details class="sq"><summary>原文 {len(quotes)} 件</summary>{rows}</details>'


def _sentence_html(text: str, quotes: list[dict], detail: Detail) -> str:
    if quotes and detail.study_quotes:
        return f'<div class="sent"><p>{_e(text)}</p>{_quote_blocks(quotes, detail)}</div>'
    count = f' <span class="qmeta">原文 {len(quotes)} 件</span>' if quotes else ""
    return f'<div class="sent"><p>{_e(text)}{count}</p></div>'


def _sentences_html(value: object, detail: Detail) -> str:
    shown, hidden = _limited(_sentences(value), detail)
    return "".join(_sentence_html(t, q, detail) for t, q in shown) + _omitted(hidden)


def _level_terms(level: dict, detail: Detail) -> str:
    terms = [t for t in level.get("terms", []) if isinstance(t, dict)]
    if not terms:
        return ""
    shown, hidden = _limited(terms, detail)
    body = "".join(f'<dt>{_e(t.get("term", ""))}</dt><dd>{_sentences_html(t.get("sentences"), detail)}</dd>' for t in shown)
    return f"<h4>用語</h4><dl>{body}</dl>{_omitted(hidden)}"


def _level_answers(level: dict, detail: Detail) -> str:
    answers = [a for a in level.get("answers", []) if isinstance(a, dict)]
    shown, hidden = _limited(answers, detail)
    body = "".join(f'<h5>{_e(a.get("claim", ""))}</h5>{_sentences_html(a.get("sentences"), detail)}' for a in shown)
    return f"<h4>論点ごとの解説</h4>{body}{_omitted(hidden)}" if answers else ""


def _level_quiz(level: dict, detail: Detail) -> str:
    quiz = [q for q in level.get("quiz", []) if isinstance(q, dict) and isinstance(q.get("q"), str)]
    shown, hidden = _limited(quiz, detail)
    body = "".join(f'<div class="quiz"><p class="q">{_e(q["q"])}</p><details class="ans"><summary>答えを見る</summary>'
                   f'{_sentences_html(q.get("answer"), detail)}</details></div>' for q in shown)
    return f"<h4>理解の確認</h4>{body}{_omitted(hidden)}" if quiz else ""


def levels_of(digest: dict) -> list[tuple[str, str, dict]]:
    """digest.json のレベルごとの編を（キー・見出し・編）で返す。2 レベルだけの旧い形も、並べ替えずそのまま出せる。"""
    raw = digest.get("levels")
    if isinstance(raw, list):
        raw = {key: value for (key, _), value in zip(STUDY_LEVELS, raw)}
    if not isinstance(raw, dict):
        return []
    return [(key, label, raw[key]) for key, label in STUDY_LEVELS if isinstance(raw.get(key), dict)]


def _level_html(key: str, label: str, level: dict, m: Material, detail: Detail, first: bool) -> str:
    summary = _sentences_html(level.get("summary"), detail)
    quiz = _level_quiz(level, detail) if m.include_quiz else ""
    return (f'<details class="level" id="study-{key}"{" open" if first else ""}><summary><b>{_e(label)}</b></summary>'
            f'<h4>要旨</h4>{summary}{_level_terms(level, detail)}{_level_answers(level, detail)}{quiz}</details>')


def study_panel(m: Material, detail: Detail) -> str:
    digest = m.digest or {}
    levels = levels_of(digest)
    if not levels:
        return "<p>学習用の水準の編が digest.json に無い。</p>"
    claims = [c for c in digest.get("claims", []) if isinstance(c, dict)]
    shown, hidden = _limited(claims, detail)
    status = "".join(f'<li>{_e(c.get("claim", ""))} <span class="tag">{_e(c.get("status", ""))}</span></li>' for c in shown)
    head = f'<h3>論点の状態</h3><ul>{status}</ul>{_omitted(hidden)}' if claims else ""
    body = "".join(_level_html(k, lab, lv, m, detail, i == 0) for i, (k, lab, lv) in enumerate(levels))
    return f'{head}<div class="study">{body}</div>'


# ---------------------------------------------------------------------------
# 9. ページの組み立て
# ---------------------------------------------------------------------------

VIEW_CSS = """
.view-root{padding-top:2.5rem}
.view a{color:var(--accent);text-decoration-thickness:1px;text-underline-offset:.22em;text-decoration-color:color-mix(in oklch,var(--accent) 45%,transparent);overflow-wrap:anywhere}
.view a:hover{text-decoration-color:currentColor}
.view a:focus-visible,.view summary:focus-visible{outline:2px solid var(--accent);outline-offset:2px;border-radius:2px}
.view-head{margin:0 0 1rem}
.view-head h1{font-size:1.65rem;line-height:1.38;margin:0 0 .45rem;word-break:auto-phrase;line-break:strict}
.view-head .question{margin:.2rem 0 .4rem;font-size:.95rem;color:var(--sub);overflow-wrap:anywhere;word-break:auto-phrase}
.view-tabs{display:flex;flex-wrap:wrap;gap:0 1.4rem;margin:0 0 .15rem;border-bottom:1px solid var(--line)}
.view-tabs [role=tab]{min-height:44px;min-width:44px;padding:.5rem .2rem;font-family:var(--head);font-size:1rem;font-weight:500;letter-spacing:.04em;color:var(--sub);background:none;
border:0;border-bottom:2px solid transparent;margin-bottom:-1px;cursor:pointer;transition:color .2s,border-color .2s}
.view-tabs [role=tab]:hover{color:var(--ink)}
.view-tabs [role=tab][aria-selected=true]{color:var(--ink);border-bottom-color:color-mix(in oklch,var(--beni) 78%,var(--ink));font-weight:700}
.view-tabs [role=tab]:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.view-panel[hidden]{display:none}
.view-panel{min-width:0}
/* 保証と開示はタブの下罫を共有する奥付・検印の帯として静かに組む（二重罫や入れ子の角丸箱にしない） */
.banner{border-bottom:1px solid var(--line);padding:.65rem 0 .35rem;margin:0 0 1.8rem}
.banner p,.banner li{font-size:.95rem;margin:.25rem 0;overflow-wrap:anywhere}
.verdict{display:flex;flex-wrap:wrap;align-items:baseline;gap:.25rem 1.05rem;font-size:.92rem;line-height:1.5;margin:0 0 .15rem;color:var(--sub)}
.v-head{display:inline-flex;flex-wrap:wrap;align-items:baseline;gap:.15rem .45rem;max-width:100%}
.v-status{display:inline-flex;align-items:baseline;gap:.35rem;white-space:nowrap}
.v-dot{display:inline-block;width:.48em;height:.48em;border-radius:50%;background:var(--accent);flex:none}
.verdict.v-pass .v-dot{background:var(--accent)}
.verdict.v-disclose .v-dot{background:var(--brass-dark)}
.verdict.v-error .v-dot{background:color-mix(in oklch,var(--beni) 78%,var(--ink))}
.v-ja{font-family:var(--head);font-weight:700;color:var(--ink)}
.v-code{font-family:"EB Garamond",var(--serif);font-size:.875rem;letter-spacing:.04em;color:var(--sub);overflow-wrap:anywhere}
.assurance{overflow-wrap:anywhere}
.assurance b{color:var(--ink);font-weight:600}
.badge{color:color-mix(in oklch,var(--beni) 78%,var(--ink));font-weight:600;font-size:.875rem;white-space:nowrap}
.tag{display:inline-block;font-size:.875rem;padding:0 .45em;border:1px solid var(--line);border-radius:2px;color:var(--sub);background:none}
.colophon-toggles{display:flex;flex-wrap:wrap;gap:0 1.4rem;align-items:flex-start}
.colophon-toggles>details{max-width:100%}
.banner-disclosures summary,.threat summary{cursor:pointer;min-height:44px;display:inline-flex;align-items:center;font-size:.875rem;color:var(--sub)}
.banner-disclosures summary:hover,.threat summary:hover{color:var(--ink)}
.threat-body{padding:.2rem 0 .5rem 1rem;border-left:1px solid var(--line);margin:.2rem 0 .4rem}
.blk{margin:.55rem 0;padding:.45rem 0 0;border-top:1px solid color-mix(in oklch,var(--line) 65%,transparent)}
.banner-disclosures .blk:first-of-type{border-top:0;padding-top:.1rem}
.blk.urgent,.blk.errors,.blk.downgrades{border-top:1px solid color-mix(in oklch,var(--beni) 78%,var(--ink));padding-top:.55rem}
.blk-title{font-family:var(--head);font-weight:700;font-size:.92rem;color:var(--ink);margin:.3rem 0 .25rem}
.note,.qmeta,.meta,.banner small,.view-panel small{font-size:.875rem;color:var(--sub)}
.warn{font-size:.875rem;color:color-mix(in oklch,var(--beni) 78%,var(--ink))}
/* 本文の見出しと表。明朝の余白を保ち、カタカナ語の途中分断を防ぐ */
.body h2{font-size:1.28rem;line-height:1.42;margin:2.2rem 0 .7rem;padding-bottom:.3rem;border-bottom:1px solid var(--line);word-break:auto-phrase;line-break:strict}
.body h2:first-child{margin-top:.2rem}
.body h3{font-size:1.06rem;line-height:1.45;margin:1.7rem 0 .45rem;word-break:auto-phrase;line-break:strict}
.body p{margin:.75rem 0}
.view .md table{font-size:.9rem;font-variant-numeric:tabular-nums;margin:.7rem 0}
.view .md code{font-size:.875em}
a.cite{color:color-mix(in oklch,var(--beni) 78%,var(--ink));text-decoration:none;font-size:.875em;padding:0 .12em;font-variant-numeric:tabular-nums}
a.cite:hover{text-decoration:underline}
/* 対立する説明は角丸カード＋左太線ではなく、学術書の囲みとして上下罫と淡い紙色で組む */
.rival{margin:1.6rem 0;padding:.9rem 1.15rem;border-top:2px solid var(--brass-dark);border-bottom:1px solid var(--line);background:color-mix(in oklch,var(--hit) 32%,transparent)}
.rival-tag{font-family:var(--head);font-size:.875rem;font-weight:700;letter-spacing:.06em;color:var(--brass-dark);margin:0 0 .35rem}
.rival .rival-tag+h3,.rival .rival-tag+h4,.rival>h3:first-child,.rival>h4:first-child{margin-top:.1rem}
.rival>h3:first-child,.rival>h4:first-child{color:var(--brass-dark)}
.rival>:last-child{margin-bottom:0}
/* 図譜（検証済みの値だけで組む SVG） */
.chart{margin:1.8rem 0;padding:1rem 0 .7rem;border-top:1px solid var(--line);border-bottom:1px solid var(--line)}
.chart figcaption{font-family:var(--head);font-size:1rem;font-weight:700;letter-spacing:.03em;margin:0 0 .7rem;color:var(--ink)}
.chart-scroll{overflow-x:auto;-webkit-overflow-scrolling:touch}
.chart-svg{width:100%;max-width:100%;height:auto;display:block}
.chart-svg.chart-bar{max-width:460px}
.chart-svg text{font-size:15px;fill:var(--ink);font-family:var(--serif)}
.chart-svg .xl{font-size:15px;fill:var(--ink)}
.chart-svg .vl{font-size:15px;fill:var(--sub);font-variant-numeric:tabular-nums}
.chart-svg .rule{stroke:color-mix(in oklch,var(--line) 55%,transparent);stroke-width:1}
.chart-svg .axis{stroke:var(--sub);stroke-width:1}
.chart-svg .s0{fill:var(--accent);stroke:var(--accent)}
.chart-svg .s-neg{fill:color-mix(in oklch,var(--beni) 78%,var(--ink));stroke:color-mix(in oklch,var(--beni) 78%,var(--ink))}
.chart-svg .s1{fill:color-mix(in oklch,var(--beni) 78%,var(--ink));stroke:color-mix(in oklch,var(--beni) 78%,var(--ink));stroke-dasharray:6 3}
.chart-svg .s2{fill:var(--sub);stroke:var(--sub);stroke-dasharray:2 3}
.chart-svg .s3{fill:var(--pin-dark);stroke:var(--pin-dark);stroke-dasharray:10 3 2 3}
.chart-svg .s4{fill:var(--umbra);stroke:var(--umbra);stroke-dasharray:1 4}
.chart-svg .bar{stroke:none}
.chart-svg .ln{fill:none;stroke-width:2}
.chart-svg text.s0,.chart-svg text.s1,.chart-svg text.s2,.chart-svg text.s3,.chart-svg text.s4{fill:var(--ink);stroke:none}
.legend{font-size:.875rem;color:var(--sub);margin:.5rem 0 .2rem}
.legend .k{margin:0 .25rem 0 .7rem}
.chart-data summary{cursor:pointer;min-height:44px;display:inline-flex;align-items:center;font-size:.875rem;color:var(--sub)}
.chart-data summary:hover{color:var(--ink)}
/* 引用一覧と監査証跡（角丸カードを重ねず、細い罫線と字下げで組む） */
.cards{margin-top:2.4rem}
.cards h2{font-size:1.2rem;margin:0 0 .4rem;padding-bottom:.3rem;border-bottom:1px solid var(--line)}
.qcard{border-top:1px solid var(--line);padding:.9rem 0 .45rem;margin:0}
.qcard:first-of-type{border-top:0}
.qcard:target,.fact:target{outline:2px solid color-mix(in oklch,var(--beni) 78%,var(--ink));outline-offset:4px;border-radius:2px}
.qhead{display:flex;flex-wrap:wrap;align-items:baseline;gap:.15rem .55rem;margin:0 0 .35rem}
.qhead a{overflow-wrap:anywhere}
.qmeta{white-space:nowrap}
.qnum{color:color-mix(in oklch,var(--beni) 78%,var(--ink));font-variant-numeric:tabular-nums}
.qlead{margin:.35rem 0 .15rem;padding:.15rem 0 .15rem .95rem;border-left:2px solid var(--line);color:var(--ink);font-family:var(--serif);line-height:1.75;overflow-wrap:anywhere}
.qlead[lang="en"]{font-family:"EB Garamond",var(--serif);font-size:1.06rem;line-height:1.62}
.qtext{margin:.35rem 0;overflow-wrap:anywhere}
.qraw summary{cursor:pointer;min-height:44px;display:inline-flex;align-items:center;font-size:.875rem;color:var(--sub)}
.qraw summary:hover{color:var(--ink)}
.qctx,.view .md pre{font-size:.875rem;line-height:1.65;white-space:pre-wrap;overflow-wrap:anywhere;margin:.35rem 0 .2rem;padding:.65rem .85rem;background:var(--card);border:1px solid var(--line);border-radius:3px}
.qctx mark{display:block;background:var(--hit);color:var(--ink);padding:.1rem .45rem;margin:.05rem -.45rem}
.fact{border-top:1px solid var(--line);padding:.85rem 0 .4rem}
.fact:first-of-type{border-top:0;padding-top:.35rem}
.fact h4{margin:0 0 .25rem;font-family:var(--head)}
.fact .meta{display:flex;flex-wrap:wrap;gap:.15rem .85rem;margin:0 0 .35rem}
.fact .meta span{overflow-wrap:anywhere}
.view-panel h3{font-size:1.12rem;margin:2rem 0 .5rem;padding-bottom:.25rem;border-bottom:1px solid var(--line);word-break:auto-phrase}
.view-panel h3:first-child{margin-top:.3rem}
.view-panel h4{font-size:1rem;margin:1rem 0 .2rem}
.view-panel h5{font-size:1rem;margin:.8rem 0 .2rem}
.view-panel li,.view-panel dd{overflow-wrap:anywhere}
.level{border-top:1px solid var(--line);padding:.4rem 0;margin:0}
.level:first-of-type{border-top:0}
.level>summary{min-height:44px;display:flex;align-items:center;font-size:1.05rem;font-family:var(--head)}
.sent p{margin:.45rem 0}
.sq summary,.ans summary{cursor:pointer;min-height:44px;display:inline-flex;align-items:center;font-size:.875rem;color:var(--sub)}
.sq blockquote{margin:.35rem 0;padding-left:.85rem;border-left:2px solid var(--line);font-size:.92rem}
.sq footer{font-size:.875rem;color:var(--sub)}
.quiz{border-left:2px solid var(--line);padding-left:.85rem;margin:1rem 0}
.quiz .q{font-weight:600;margin:.2rem 0}
.split-link{display:inline-flex;align-items:center;min-height:44px}
.view-foot{font-size:.875rem;color:var(--on-cork);margin:1.2rem 0 0}
@media (max-width:600px){
.view-root{padding-top:1.9rem}
.view-head h1{font-size:1.28rem;line-height:1.42}
.verdict{flex-direction:column;align-items:flex-start;gap:.3rem}
.colophon-toggles{gap:0 1rem}
.rival{padding:.75rem .85rem}
}
@media (prefers-reduced-motion:reduce){.view-tabs [role=tab]{transition:none}}
@media print{.view-tabs{display:none!important}.view-panel[hidden]{display:none!important}.qraw{display:none!important}.view-foot{color:var(--sub)}}
"""

NOSCRIPT = "<noscript><style>.view-panel[hidden]{display:block}.view-tabs{display:none}</style></noscript>"

# タブの切り替え。矢印キー・Home・End で移り、URL の # が隠れた枠の中を指すときは、その枠を開く
TAB_JS = ("(function(){var tl=document.querySelector('[role=tablist]');if(!tl)return;"
          "var tabs=[].slice.call(tl.querySelectorAll('[role=tab]'));"
          "function show(t,focus){tabs.forEach(function(x){var on=x===t;x.setAttribute('aria-selected',on?'true':'false');"
          "x.tabIndex=on?0:-1;var p=document.getElementById(x.getAttribute('aria-controls'));if(p)p.hidden=!on});if(focus)t.focus()}"
          "tabs.forEach(function(t,i){t.addEventListener('click',function(){show(t,false)});"
          "t.addEventListener('keydown',function(e){var k=e.key,n=-1;"
          "if(k==='ArrowRight')n=(i+1)%tabs.length;else if(k==='ArrowLeft')n=(i+tabs.length-1)%tabs.length;"
          "else if(k==='Home')n=0;else if(k==='End')n=tabs.length-1;"
          "if(n>=0){e.preventDefault();show(tabs[n],true)}})});"
          "function fromHash(){var h=location.hash.slice(1);if(!h)return;var el;try{el=document.getElementById(decodeURIComponent(h))}catch(e){return}"
          "var p=el&&el.closest('[role=tabpanel]');if(!p)return;"
          "var t=tabs.filter(function(x){return x.getAttribute('aria-controls')===p.id})[0];if(t)show(t,false)}"
          "addEventListener('hashchange',fromHash);fromHash()})();")


def _head_extra(m: Material) -> str:
    snapshot = _core.sources_snapshot(m.topic / corpus.SOURCES_DIR)
    meta = f'<meta name="{SNAPSHOT_META_NAME}" content="{_e(snapshot)}">' if snapshot else ""
    return f"{meta}<style>{skin.CSS}{VIEW_CSS}</style>{NOSCRIPT}"


def _same_heading(title: str, question: str) -> bool:
    """題名と問いが実質同じ文のときは、冒頭の二重表示を避ける。"""
    norm = lambda s: re.sub(r"[\s　（）()：:・、。？?！!—―-]+", "", s).lower()
    t, q = norm(title), norm(question)
    return bool(t and q and (t == q or t.startswith(q) or q.startswith(t)))


def _header_html(m: Material) -> str:
    show_q = bool(m.question) and not _same_heading(m.title, m.question)
    question = f'<p class="question">問い: {_e(m.question)}</p>' if show_q else ""
    return f'<header class="view-head"><h1>{_e(m.title)}</h1>{question}</header>'


def _stub_audit(detail: Detail, audit_name: str = AUDIT_SPLIT_FILE) -> str:
    return ('<p>監査証跡は量が多いため、別のページに分けました。</p>'
            f'<p><a class="split-link" href="{_e(audit_name)}">監査証跡を開く</a></p>')


def _tabs_html(views: list[str]) -> str:
    tabs = "".join(f'<button type="button" role="tab" id="tab-{v}" aria-controls="panel-{v}" '
                   f'aria-selected="{"true" if i == 0 else "false"}" tabindex="{0 if i == 0 else -1}">{VIEW_LABELS[v]}</button>'
                   for i, v in enumerate(views))
    return f'<div class="view-tabs" role="tablist" aria-label="見せ方の切り替え">{tabs}</div>'


def _panels_html(m: Material, detail: Detail, *, split: bool, keep_lines: int | None,
                 audit_name: str = AUDIT_SPLIT_FILE) -> str:
    bodies = {"insight": lambda: insight_panel(m, detail, keep_lines=keep_lines),
              "audit": lambda: _stub_audit(detail, audit_name) if split else audit_panel(m, detail),
              "study": lambda: study_panel(m, detail)}
    return "".join(f'<section role="tabpanel" id="panel-{v}" aria-labelledby="tab-{v}" class="view-panel"'
                   f'{"" if i == 0 else " hidden"}>{bodies[v]()}</section>' for i, v in enumerate(m.views))


def render_main(m: Material, detail: Detail, *, split: bool, keep_lines: int | None = None,
                audit_name: str = AUDIT_SPLIT_FILE) -> str:
    body = (f'<div class="sheet view view-root">{_header_html(m)}{_tabs_html(m.views)}'
            f'{_panels_html(m, detail, split=split, keep_lines=keep_lines, audit_name=audit_name)}</div>'
            '<footer class="view-foot">台帳と原稿から組んだページ。原文はこのページと同じ場所の sources/ にある。</footer>')
    return skin.page(m.title, body, extra_head=_head_extra(m), scripts=(TAB_JS,))


def render_audit_page(m: Material, detail: Detail, main_name: str = VIEW_FILE) -> str:
    """分離した監査証跡のページ。戻りリンクは、呼び出し元（--out で決めた名前）の本体ページを指す。"""
    body = (f'<div class="sheet view view-root">{_header_html(m)}'
            f'<p><a class="split-link" href="{_e(main_name)}">洞察ビューへ戻る</a></p>'
            f'<section class="view-panel"><h2>監査証跡</h2>{audit_panel(m, detail)}</section></div>'
            '<footer class="view-foot">台帳と原稿から組んだ監査証跡ページ。</footer>')
    return skin.page(f"{m.title}（監査証跡）", body, extra_head=_head_extra(m))


def within_budget(page: str) -> bool:
    return len(page.encode("utf-8")) <= MAX_HTML_BYTES and count_dom_nodes(page) <= MAX_INITIAL_DOM_NODES


def _attempts(m: Material) -> list[tuple[bool, Detail]]:
    """分離の前に、まず全部を載せたバージョンを試す。入らなければ監査証跡を分け、その上で前後の行を段階的に絞る。"""
    plan = [(False, DETAIL_LEVELS[0])] + [(m.has_audit, level) for level in DETAIL_LEVELS]
    return list(dict.fromkeys(plan))


def _truncate_body(m: Material, split: bool, audit_name: str = AUDIT_SPLIT_FILE) -> tuple[str, int]:
    """最後の手段。本文を行の途中まで残し、入る最大の行数を二分探索で探す。"""
    detail = DETAIL_LEVELS[-1]
    low, high, best = 0, len(m.body_lines()), None
    while low <= high:
        mid = (low + high) // 2
        page = render_main(m, detail, split=split, keep_lines=mid, audit_name=audit_name)
        if within_budget(page):
            best, low = (page, mid), mid + 1
        else:
            high = mid - 1
    if best is None:
        raise ValueError("上限（2 MiB・初期 DOM 1,500 ノード）に収められない")
    return best


def fit_main(m: Material, audit_name: str = AUDIT_SPLIT_FILE) -> tuple[str, bool, bool]:
    """（view.html の全文・監査証跡を分けたか・本文を途中で切ったか）。"""
    for split, detail in _attempts(m):
        page = render_main(m, detail, split=split, audit_name=audit_name)
        if within_budget(page):
            return page, split, False
    page, _ = _truncate_body(m, m.has_audit, audit_name)
    return page, m.has_audit, True


# 一覧の件数を、ここまで縮めても入らないときの段階（0 は件数のまとめだけ）
_AUDIT_SHRINK_ITEMS = (20, 10, 5, 0)


def fit_audit(m: Material, main_name: str = VIEW_FILE) -> str:
    """分離する監査証跡のページを、必ず上限（2 MiB・1,500 ノード）に収めて返す。収まらないときは ValueError。

    Why: 全段階が上限を超えたとき、超過したページをそのまま返すと「上限を守る」という出力の約束が破れる。
    最後は一覧の件数を 0 まで縮め、省いた件数のまとめだけを出す。
    """
    last = DETAIL_LEVELS[-1]
    levels = list(DETAIL_LEVELS) + [Detail(last.context, last.line_cap, last.study_quotes, n) for n in _AUDIT_SHRINK_ITEMS]
    for detail in levels:
        page = render_audit_page(m, detail, main_name)
        if within_budget(page):
            return page
    raise ValueError("監査証跡のページが上限（2 MiB・初期 DOM 1,500 ノード）に収められない")


# ---------------------------------------------------------------------------
# 10. 組み立てと書き出し
# ---------------------------------------------------------------------------

def _remove_stale_audit(audit_target: Path) -> None:
    """単一ページに収まったとき、前回の分離で残った監査証跡を消す（古い証跡と新しい本体のバージョンずれを残さない）。

    自分が出したページだけを消す。同じ名前で人が置いたファイルは、目印（view-root と分離ページの戻りリンク）が無いため触らない。
    """
    try:
        if audit_target.is_symlink() or not audit_target.is_file():
            return
        text = audit_target.read_text(encoding="utf-8", errors="replace")
        if 'class="sheet view view-root"' in text and 'class="split-link"' in text:
            audit_target.unlink()
    except OSError:
        return


def build_view(topic: Path, *, gear: int | None = None, include_study: bool | None = None, include_quiz: bool = False,
               article_path: Path | None = None, out_path: Path | None = None, allow_hard_error: bool = False) -> dict:
    """view.html（と、入りきらないときの view-audit.html）を書き出し、結果を返す。

    終了契約が HARD_ERROR のときは、allow_hard_error が真でない限り、何も書き出さず ok を偽にして返す。
    出力先・材料が決まりに反するときは ValueError。
    """
    target, audit_target = resolve_output(topic, out_path)
    material = gather(topic, gear=gear, include_study=include_study, include_quiz=include_quiz,
                      article_path=article_path, allow_hard_error=allow_hard_error)
    if isinstance(material, dict):
        return material
    page, split, truncated = fit_main(material, audit_target.name)
    # 書き出しの前に両方を組み終える。分離ページが上限に収まらないとき、片方だけ新しいバージョンずれを残さない
    audit_page = fit_audit(material, target.name) if split else None
    if audit_page is not None:
        _core.atomic_write_text(audit_target, audit_page)
    else:
        _remove_stale_audit(audit_target)
    _core.atomic_write_text(target, page)
    closure = material.closure or {}
    return {"ok": True, "refused": False, "path": str(target), "views": list(material.views),
            "gear": material.gear, "verdict": closure.get("verdict"), "assurance_label": closure.get("assurance_label"),
            "disclosure_count": closure.get("disclosure_count", 0), "html_bytes": len(page.encode("utf-8")),
            "dom_nodes": count_dom_nodes(page), "audit_split": split,
            "audit_file": audit_target.name if split else None, "body_truncated": truncated,
            "study_quiz": bool(material.include_quiz and "study" in material.views)}


# ---------------------------------------------------------------------------
# 11. コマンドライン
# ---------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="検証済みの原稿・台帳・digest.json から view.html を組む", allow_abbrev=False)
    sub = parser.add_subparsers(dest="command", required=True)
    build = sub.add_parser("build", help="view.html を書き出す", allow_abbrev=False)
    build.add_argument("topic", type=Path)
    build.add_argument("--gear", type=int, choices=(1, 2, 3))
    build.add_argument("--include-study", action="store_true", help="Gear 2・3 でも学習ビューを付ける")
    build.add_argument("--include-quiz", action="store_true", help="学習ビューに理解の確認（クイズ）を付ける")
    build.add_argument("--article", type=Path)
    build.add_argument("--out", type=Path)
    build.add_argument("--json", action="store_true")
    return parser


def _print_result(result: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif result.get("ok"):
        print(f'{result["path"]}: {result["verdict"]} ・ ビュー {", ".join(result["views"])} ・ '
              f'{result["html_bytes"]} バイト・{result["dom_nodes"]} ノード'
              f'{" ・ 監査証跡を " + result["audit_file"] + " へ分離" if result["audit_split"] else ""}')
    else:
        print("書き出さなかった: " + "; ".join(e.get("message", "") for e in result.get("hard_errors", [])))


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        result = build_view(args.topic, gear=args.gear, include_study=True if args.include_study else None,
                            include_quiz=args.include_quiz, article_path=args.article, out_path=args.out)
    except (ValueError, OSError) as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        else:
            print(f"断った: {exc}", file=sys.stderr)
        return 1
    _print_result(result, args.json)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    _core.ensure_utf8_stdio()
    sys.exit(main())
