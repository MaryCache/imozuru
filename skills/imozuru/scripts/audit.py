#!/usr/bin/env python3
"""前提監査・nonce つきの監査パック・4 問の盲検・高優先の反証課題と、最終の終了契約を扱う（v4 の W5）。

一番の狙いは、「確認できなかったこと」を理由に出力が止まって動けなくなる状態を作らずに、
確認できなかった事実を隠さないことである。確認した根拠のある外因の行き止まりは、影響する結論だけを
「未解決／判定不能」へ降格して開示つきで出力する（PASS_WITH_DISCLOSURE・終了コード 0）。
根拠のない未解決と、監査の飛ばし・バージョンのずれ・植えた誤りの見逃しは Hard Error（終了コード 1）で止める。

    <topic>/ledger/premise-audit.json        … 前提監査（元の問いは書き換えない）
    <topic>/ledger/audit-pack.json           … 監査役へ渡す束（nonce・ハッシュ束・番号つきの校閲用の写し）
    <topic>/ledger/audit-pack-secret.json    … 植えた誤りの答え（nonce で刻んだハッシュだけ）
    <topic>/ledger/audit-receipt.json        … 検証済みの監査役の返答
    <topic>/ledger/blind-quiz.json・blind-key.json・blind-result.json … 4 問選択式の盲検
    <topic>/ledger/open-tests.jsonl・open-tests-registry.json         … 高優先の反証課題と、登録時の優先度の刻み

監査の保証強度は self・subagent・adapter・human の 4 段階で、報告の冒頭に刻む。nonce の監査が防げるのは、監査の飛ばし忘れ・
過去の監査の使い回し・改稿後のバージョンのずれ・植えた誤り 1〜2 件の見逃しまで。同じ権限を持つ単一の親による偽造と、同族モデルの
共通の盲点は防げない。この限界は、パックにも判定にも毎回載せる。

使い方（標準ライブラリと、同じフォルダの _core・corpus・frontier・ledger・experiment・article だけを使う）:
    audit.py premise <topic> --quote 引用 --refuting-fid F1 --round N [--non-interactive] [--approved]
    audit.py pack <topic> [--article パス] [--nonce 16進]
    audit.py verify-pack <topic> --response-file JSON [--article パス]
    audit.py blind-generate <topic> --spec-file JSON
    audit.py blind-grade <topic> --answers J --attempt N [--article パス]
    audit.py open-test register|update|list <topic> ...
    audit.py verdict <topic> [--gear 1|2|3] [--article パス] [--json]
終了コードは 0=成功（verdict は PASS か PASS_WITH_DISCLOSURE）、1=決まりにより断った・Hard Error、2=引数の使い方（argparse）。
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import re
import secrets
import sys
import unicodedata
from datetime import datetime
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _core  # noqa: E402
import article  # noqa: E402
import corpus  # noqa: E402
import experiment  # noqa: E402
import frontier  # noqa: E402
import ledger  # noqa: E402

SCHEMA_VERSION = 1
PREMISE_FILE = "premise-audit.json"
PACK_FILE = "audit-pack.json"
SECRET_FILE = "audit-pack-secret.json"
RECEIPT_FILE = "audit-receipt.json"
BLIND_QUIZ_FILE = "blind-quiz.json"
BLIND_KEY_FILE = "blind-key.json"
BLIND_RESULT_FILE = "blind-result.json"
OPEN_TESTS_FILE = "open-tests.jsonl"
OPEN_TESTS_REGISTRY_FILE = "open-tests-registry.json"
QUERIES_FILE = "queries.jsonl"

ASSURANCE_TIERS = ("self", "subagent", "adapter", "human")
ASSURANCE_LABELS = {
    "self": "自己点検（独立監査済みではない）",
    "subagent": "同一ハーネス別コンテキスト監査",
    "adapter": "外部アダプタ異系統監査",
    "human": "人間レビュー済み",
}
THREAT_MODEL = {
    "defends_against": ["監査の飛ばし忘れ", "過去監査の使い回し", "改稿後の版ずれ", "植えた誤り1〜2件の見逃し"],
    "cannot_defend_against": ["同一権限の単一親による偽造", "同族モデルの共通盲点"],
}
OPENING_REQUIREMENT = "冒頭第1節で元の問いの前提不成立を一次証拠で証明する"
# 発動済みの前提監査が取りうる状態。run_premise_audit が記録する状態は approved / active_non_interactive の 2 つで、
# 前提を覆した結果の 2 つと同じく、原稿の冒頭第 1 節に反証の事実の引用（非対話なら冒頭の刻印も）を求める
PREMISE_OUTCOME_STATUSES = ("premise_refuted", "question_reframed", "approved", "active_non_interactive")
DOWNGRADE_LABEL = "未解決／判定不能"

PLANT_KINDS = ("number_shift", "citation_swap", "polarity_insert")
MAX_EXTRA_DETECTIONS = 3
MAX_AUDIT_ROUNDS = 2
CONCERN_RESOLUTIONS = ("open", "resolved", "rebutted", "accepted", "unverifiable")

BLIND_QUESTIONS = ("q1_thesis", "q2_conditions", "q3_rival", "q4_collapse")
BLIND_LABELS = {"q1_thesis": "結論の向き", "q2_conditions": "適用条件", "q3_rival": "主要反論",
                "q4_collapse": "崩壊時の代替結論"}
BLIND_LETTERS = ("A", "B", "C", "D")
MAX_BLIND_RETRIES = 2
BLIND_PASS_MARK = 3
BLIND_FAIL_LABEL = "盲検不合格"
MAX_OPTION_CHARS = 300

OPEN_TEST_STATES = ("open", "resolved", "externally_blocked", "budget_exhausted")
OPEN_TEST_PRIORITIES = ("high", "medium", "low")
_PRIORITY_RANK = {name: rank for rank, name in enumerate(OPEN_TEST_PRIORITIES)}
MAX_DESCRIPTION_CHARS = 500
MAX_LIST_ITEMS = 50
MAX_TEXT_CHARS = 300
MAX_URL_CHARS = 2048
MIN_SEARCH_ROUTES = 2
_PROOF_KEYS = frozenset({"fetch_fail_urls", "search_attempts", "frontier_budget_exhausted", "note"})
# 根拠つきで未解決のまま開示へ回す課題の状態（影響する結論を降格する）
_DISCLOSED_STATES = ("externally_blocked", "budget_exhausted")

_NONCE = re.compile(r"[0-9a-f]{8,64}")
_ITEM_ID = re.compile(r"L[1-9][0-9]*")
_NUMBER = re.compile(r"(?<![A-Za-z0-9_.])(\d+(?:\.\d+)?)(?![\d.])")
_FACT_OR_EXPERIMENT = re.compile(r"[FX][1-9][0-9]*")
_MAX_QUERIES_BYTES = 64 * 1024 * 1024


def _problem(code: str, message: str) -> dict:
    return {"code": code, "message": message}


def _rejected(problems: list[dict]) -> dict:
    return {"status": "rejected", "errors": problems}


def _same_secret(left: object, right: object) -> bool:
    """文字列の秘密（nonce）を、時間に差の出ない比較で突き合わせる（bytes にそろえてから）。"""
    if not isinstance(left, str) or not isinstance(right, str):
        return False
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


def _nonce_or_new(nonce: str | None) -> str:
    if nonce is None:
        return secrets.token_hex(12)
    if not isinstance(nonce, str) or _NONCE.fullmatch(nonce) is None:
        raise ValueError("nonce は 8〜64 桁の小文字の 16 進")
    return nonce


# ---------------------------------------------------------------------------
# 1. 前提監査（Premise Audit）
# ---------------------------------------------------------------------------

def _topic_question(topic: Path) -> str:
    """元の問い。meta.json に topic_question があればそれを、無ければ台帳が持つ question を使う。"""
    meta = ledger.load_meta(topic)
    for key in ("topic_question", "question"):
        value = meta.get(key)
        if isinstance(value, str) and value.strip():
            return value
    raise ValueError("台帳に問いが無い")


def _verified_primary_count(topic: Path) -> int:
    rows = corpus.read_corpus_rows(topic)
    return sum(1 for r in rows if r.get("url_state") == "saved_verified"
               and r.get("provenance_tier") == "verified_primary")


def _quote_problems(original: str, question_quote: object) -> list[dict]:
    if not isinstance(question_quote, str) or not question_quote.strip():
        return [_problem("question_quote_empty", "question_quote が空")]
    if question_quote not in original:
        return [_problem("question_quote_not_verbatim", "question_quote が元の問いの字句どおりの一部ではない"
                         "（問いを黙って言い換えない）")]
    return []


def _refuting_problems(topic: Path, refuting_fids: object) -> list[dict]:
    if not isinstance(refuting_fids, list) or not refuting_fids or not all(isinstance(f, str) for f in refuting_fids):
        return [_problem("refuting_fids_empty", "refuting_fids は事実 ID の空でない一覧")]
    facts = ledger.active_facts(topic)
    problems = []
    for fid in refuting_fids:
        fact = facts.get(fid)
        if fact is None:
            problems.append(_problem("refuting_fid_not_active", f"{fid} は活きた事実でない"))
        elif fact.get("provenance_tier") != "verified_primary":
            problems.append(_problem("refuting_fid_not_primary", f"{fid} は直接保存した一次の事実でない"))
    return problems


def round_evidence(topic: Path) -> bool:
    """1 周目を実際に回した記録があるか。frontier.json の探索（seq か試行の数）・検索の記録・取得の記録のどれか。

    round_completed は自己申告で、これだけでは空の調べものでも名乗れる。記録を読んで裏づける。
    """
    try:
        state = frontier.load_frontier(topic)
        nodes = state.get("nodes", {})
        if state.get("seq", 0) >= 1 or any(isinstance(n, dict) and n.get("attempts_count", 0) >= 1
                                           for n in nodes.values()):
            return True
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    try:
        if _read_queries(topic) or corpus.load_fetch_log(topic)[0]:
            return True
    except (OSError, ValueError):
        pass
    return False


def _premise_problems(topic: Path, original: str, question_quote: object, refuting_fids: object,
                      round_completed: object) -> list[dict]:
    problems = []
    if type(round_completed) is not int or round_completed < 1:
        problems.append(_problem("round_not_completed", "1 周目が終わる前は前提監査を発動できない"))
    elif not round_evidence(topic):
        problems.append(_problem("round_not_evidenced", "1 周目の実績（探索の試行・検索の記録・取得の記録）が記録に無い"
                                 "（round の自己申告だけでは発動できない）"))
    if _verified_primary_count(topic) < 1:
        problems.append(_problem("no_verified_primary_source", "保存済みの一次の原文が 1 本も無いうちは発動できない"))
    return [*problems, *_quote_problems(original, question_quote), *_refuting_problems(topic, refuting_fids)]


def _original_issues(topic: Path) -> list:
    """frontier.json の論点の写し。前提監査はこれを書き換えない（読み取りだけ）。"""
    try:
        return list(frontier.load_frontier(topic).get("issues", []))
    except (OSError, ValueError):
        return []


def _premise_status(interactive: bool, user_approved: bool) -> str:
    if not interactive:
        return "active_non_interactive"
    return "approved" if user_approved else "pending_approval"


def _opening_stamp(question_quote: str, refuting_fids: list[str]) -> str:
    cites = "".join(f"[^{fid}]" for fid in refuting_fids)
    return (f"【前提監査（非対話の環境で発動・ユーザーの承認なし）】元の問いの「{question_quote}」という前提は、"
            f"一次の証拠{cites}により成立しない。")


def run_premise_audit(topic: Path, *, question_quote: str, refuting_fids: list[str], round_completed: int,
                      interactive: bool = True, user_approved: bool = False,
                      now: datetime | str | None = None) -> dict:
    """前提監査を発動する。通れば premise-audit.json に書いて記録を返し、断るときは status: rejected。

    発動できるのは、1 周目が終わったあとで、保存済みの一次の原文が 1 本以上あり、依頼文の字句どおりの引用と、
    直接保存した一次の事実による反証が付いたときだけ。元の問いと論点は書き換えず、そのまま保存する。
    対話の環境は、ユーザーの承認（user_approved）があるまで pending_approval のままで、発動しない。
    非対話の環境は発動して、冒頭の刻印（opening_stamp）を必ず付ける。
    """
    if not isinstance(interactive, bool) or not isinstance(user_approved, bool):
        raise ValueError("interactive と user_approved は真偽値")
    original = _topic_question(topic)
    problems = _premise_problems(topic, original, question_quote, refuting_fids, round_completed)
    if problems:
        return _rejected(problems)
    status = _premise_status(interactive, user_approved)
    record = {"schema_version": SCHEMA_VERSION, "status": status, "original_question": original,
              "original_issues": _original_issues(topic), "question_quote": question_quote,
              "refuting_fids": list(refuting_fids), "round_completed": round_completed,
              "interactive": interactive, "user_approved": user_approved and interactive,
              "change_penalty_waived": round_completed == 1, "opening_section_requirement": OPENING_REQUIREMENT,
              "opening_stamp": _opening_stamp(question_quote, refuting_fids) if not interactive else None,
              "audited_at": ledger.now_text(now)}
    experiment.write_json_object(topic, PREMISE_FILE, record)
    return record


# ---------------------------------------------------------------------------
# 2. 監査パック（nonce・植えた誤り・ハッシュ束）
# ---------------------------------------------------------------------------

def _blank_citations(text: str) -> str:
    return article.CITATION.sub(lambda m: " " * len(m.group(0)), text)


def _plantable(entries: list[dict]) -> list[int]:
    """誤りを植えてよい行。コード・コメントの中（マスク後に空）・見出し・すでに植えた行は除く。"""
    return [i for i, e in enumerate(entries) if not e["planted"] and e["masked"].strip()
            and not e["masked"].lstrip().startswith("#")]


def _splice(entry: dict, start: int, end: int, new: str) -> None:
    for key in ("text", "masked"):
        entry[key] = entry[key][:start] + new + entry[key][end:]
    entry["planted"] = True


def _shifted_number(original: str, seed: int, forbidden: set[Decimal]) -> str | None:
    """元と同じ桁数で、別の数にする。台帳や本文の別の数と偶然一致する値は避ける。"""
    value = Decimal(original)
    places = max(0, -value.as_tuple().exponent)
    unit = Decimal(1).scaleb(-places)
    first = 3 + seed % 7
    for step in range(first, first + 20):
        text = format(value + unit * step, f".{places}f")
        if Decimal(text) not in forbidden:
            return text
    return None


def _plant_number(entries: list[dict], seed: int, ctx: dict) -> bool:
    """引用つきの行にある、台帳が接地している数だけを変える。

    単位のない整数・日付・バージョンは article.py が接地の対象にしない。それを変えても、誠実な監査役が
    台帳と突き合わせて誤りと判定できないため、植える対象にしない。
    """
    spots = [(i, m) for i in _plantable(entries) if article.CITATION.search(entries[i]["masked"])
             for m in _NUMBER.finditer(_blank_citations(entries[i]["masked"])) if Decimal(m.group(1)) in ctx["grounded"]]
    for offset in range(len(spots)):
        index, match = spots[(seed + offset) % len(spots)]
        new = _shifted_number(match.group(1), seed, ctx["forbidden"])
        if new is not None:
            _splice(entries[index], match.start(1), match.end(1), new)
            return True
    return False


def _plant_citation_swap(entries: list[dict], seed: int, ctx: dict) -> bool:
    spots = [(i, m) for i in _plantable(entries) for m in article.CITATION.finditer(entries[i]["masked"])]
    for offset in range(len(spots)):
        index, match = spots[(seed + offset) % len(spots)]
        cited = {m.group(1) for m in article.CITATION.finditer(entries[index]["masked"])}
        others = [fid for fid in sorted(ctx["facts"]) if fid not in cited]
        if others:
            _splice(entries[index], match.start(1), match.end(1), others[seed % len(others)])
            return True
    return False


# 増減・優劣・肯定否定の語を、逆の語へ。原文の主張を自然な文のまま反転させ、固定の文末で見つけられないようにする
_POLARITY_SWAPS = (
    ("increased", "decreased"), ("increase", "decrease"), ("rose", "fell"), ("risen", "fallen"), ("rise", "fall"),
    ("improved", "worsened"), ("improves", "worsens"), ("higher", "lower"), ("faster", "slower"), ("more", "less"),
    ("better", "worse"), ("larger", "smaller"), ("greater", "smaller"), ("outperform", "underperform"),
    ("reduced", "raised"), ("dropped", "climbed"), ("works", "fails"),
    ("上がっ", "下がっ"), ("上昇", "低下"), ("増え", "減っ"), ("増加", "減少"), ("向上", "低下"), ("改善", "悪化"),
    ("高速", "低速"), ("短縮", "延長"), ("高く", "低く"), ("速く", "遅く"), ("多く", "少なく"), ("成功", "失敗"),
    ("優れ", "劣っ"), ("超え", "下回っ"),
)
# 反転できる語が無い主張に使う、自然な否定の言い回し。{f} は原文の抜粋。並びのどれを使うかは seed で決める
_POLARITY_FRAMES = (
    "「{f}」とは言えず、むしろ逆の傾向が測定されている。",
    "報告されている「{f}」は、今回の確認では当てはまらなかった。",
    "「{f}」という結果は再現できなかった。",
    "「{f}」を支える測定は見つかっていない。",
)


def _invert_polarity(fragment: str) -> str | None:
    """文中の肯定・増減・優劣の語を逆にした文。反転できる語が 1 つも無ければ None。語は先に見つかった種類を 1 つだけ反転する。"""
    lowered = fragment.lower()
    for left, right in _POLARITY_SWAPS:
        for source, target in ((left, right), (right, left)):
            at = lowered.find(source)
            if at >= 0 and (not source.isascii() or not _word_char(lowered, at - 1)
                            and not _word_char(lowered, at + len(source))):
                return fragment[:at] + target + fragment[at + len(source):]
    return None


def _word_char(text: str, at: int) -> bool:
    return 0 <= at < len(text) and (text[at].isalnum() and text[at].isascii())


def _plant_polarity(entries: list[dict], seed: int, ctx: dict) -> bool:
    """引用した事実と食い違う（逆向きの）文を 1 行挿入する。固定の言い回しを使わず、事実の文を自然に反転させる。"""
    facts = ctx["facts"]
    spots = _plantable(entries)
    if not spots or not facts:
        return False
    fid = sorted(facts)[seed % len(facts)]
    fragment = " ".join(facts[fid]["text"].split())[:60]
    inverted = _invert_polarity(fragment)
    body = (inverted if inverted.endswith(("。", ".")) else inverted + "。") if inverted else \
        _POLARITY_FRAMES[seed % len(_POLARITY_FRAMES)].format(f=fragment)
    line = f"{body}[^{fid}]"
    entries.insert(spots[seed % len(spots)] + 1, {"text": line, "masked": line, "planted": True})
    return True


_PLANTERS = {"number_shift": _plant_number, "citation_swap": _plant_citation_swap,
             "polarity_insert": _plant_polarity}


def _plant_all(entries: list[dict], seed_bytes: bytes, ctx: dict) -> list[str]:
    """決定的に 1〜2 件の誤りを植え、植えた種類を返す。2 件目は、事実が 2 件以上あるときだけ、別の種類を優先する。"""
    first = int.from_bytes(seed_bytes[:4], "big") % len(PLANT_KINDS)
    order = [*PLANT_KINDS[first:], *PLANT_KINDS[:first]]
    planted: list[str] = []
    for index in range(2):
        if index == 1 and len(ctx["facts"]) < 2:
            break
        seed = int.from_bytes(seed_bytes[4 * index: 4 * index + 4], "big")
        for kind in [*(k for k in order if k not in planted), *(k for k in order if k in planted)]:
            if _PLANTERS[kind](entries, seed, ctx):
                planted.append(kind)
                break
    return planted


def _plant_context(topic: Path, facts: dict, raw_text: str) -> dict:
    """誤りを植えるための材料。grounded は台帳が根拠にできる数（事実の抜き書き・派生式）、
    forbidden は、植えた数と偶然一致させない値（grounded と、本文にすでにある数）。"""
    grounded: set[Decimal] = set()
    for fact in facts.values():
        grounded |= ledger.numbers_in_text(fact["text"])
    for record in ledger.read_records(topic, "D"):
        if record.get("status") == ledger.STATUS_ACTIVE:
            grounded |= ledger.derived_values(record, facts)
    in_article = {Decimal(m.group(1)) for m in _NUMBER.finditer(_blank_citations(raw_text))}
    return {"facts": facts, "grounded": grounded, "forbidden": grounded | in_article}


def _read_article_text(topic: Path, article_path: Path | None) -> str:
    path = article.confined_path(topic, article_path or Path(topic) / article.ARTICLE_FILE, must_exist=True)
    if path.stat().st_size > article.MAX_ARTICLE_BYTES:
        raise ValueError("原稿が大きすぎる")
    return path.read_bytes().decode("utf-8")


def _numbered_items(entries: list[dict]) -> tuple[list[dict], list[str]]:
    """空行を除いて L1・L2…の公開の項目 ID を振る。(項目, 植えた項目の ID) を返す。"""
    items: list[dict] = []
    planted_ids: list[str] = []
    for entry in entries:
        if not entry["text"].strip():
            continue
        item_id = f"L{len(items) + 1}"
        items.append({"id": item_id, "text": entry["text"]})
        if entry["planted"]:
            planted_ids.append(item_id)
    return items, planted_ids


def _planted_hash(nonce: str, item_id: str) -> str:
    return experiment.sha256_text(f"{nonce}:{item_id}")


def _pack_problems(compiled: dict, facts: dict) -> list[dict]:
    problems = [_problem("article_not_ok", f"原稿の検査が通らない: {e}") for e in compiled["errors"][:5]]
    if not facts:
        problems.append(_problem("no_facts", "活きた事実が無く、誤りを植えられない"))
    return problems


def create_audit_pack(topic: Path, *, article_path: Path | None = None, nonce: str | None = None,
                      now: datetime | str | None = None) -> dict:
    """監査役へ渡す束を作る。nonce・台帳と原稿のハッシュ束・番号つきの校閲用の写し（1〜2 件の誤りを植えたもの）。

    植えた誤りは校閲用の写しにだけ入れ、本物の原稿と台帳は書き換えない。どの項目が植えたものかは、
    nonce で刻んだハッシュだけを audit-pack-secret.json に残し、パックには書かない。
    原稿の検査が通らないとき、事実が 0 件のときは、パックを作らず status: rejected を返す。
    """
    compiled = article.compile_article(topic, article_path=article_path)
    facts = ledger.active_facts(topic)
    problems = _pack_problems(compiled, facts)
    if problems:
        return _rejected(problems)
    nonce = _nonce_or_new(nonce)
    raw = _read_article_text(topic, article_path)
    bundle = compiled["bundle_hashes"]
    seed = hashlib.sha256(f"{nonce}{experiment.canonical_json(bundle)}".encode("utf-8")).digest()
    entries = [{"text": t, "masked": m, "planted": False}
               for t, m in zip(raw.split("\n"), _core.mask_markup(raw, mask_comments=True).split("\n"))]
    kinds = _plant_all(entries, seed, _plant_context(topic, facts, raw))
    if not kinds:
        return _rejected([_problem("cannot_plant", "誤りを植えられる行が無い")])
    items, planted_ids = _numbered_items(entries)
    stamp = ledger.now_text(now)
    limit = len(planted_ids) + min(MAX_EXTRA_DETECTIONS, max(1, len(items) // 10))
    pack = {"schema_version": SCHEMA_VERSION, "created_at": stamp, "nonce": nonce, "bundle_hashes": bundle,
            "review_copy": {"items": items}, "planted_count": len(planted_ids), "max_reported_ids": limit,
            "threat_model": THREAT_MODEL, "assurance_labels": ASSURANCE_LABELS,
            "instructions": ("review_copy の各項目を、台帳の事実・原文と突き合わせる。台帳や原文と食い違う項目の ID を "
                             "detected_planted_ids に挙げ、nonce・bundle_hashes・assurance_tier・concerns を添えて返す。"
                             "挙げる ID は planted_count と max_reported_ids の範囲に収める")}
    secret = {"schema_version": SCHEMA_VERSION, "nonce": nonce, "created_at": stamp, "kinds": kinds,
              "planted_hashes": sorted(_planted_hash(nonce, item_id) for item_id in planted_ids)}
    experiment.write_json_object(topic, SECRET_FILE, secret)
    experiment.write_json_object(topic, PACK_FILE, pack)
    return {"status": "created", **pack}


# ---------------------------------------------------------------------------
# 3. 監査役の返答の検証と、受領証
# ---------------------------------------------------------------------------

def _load_pack_pair(topic: Path) -> tuple[dict, dict]:
    pack = experiment.read_json_object(topic, PACK_FILE)
    secret = experiment.read_json_object(topic, SECRET_FILE)
    if pack is None or secret is None:
        raise ValueError("audit-pack が無い（先に audit.py pack を実行する）")
    return pack, secret


def _nonce_problems(response: dict, pack: dict, secret: dict) -> list[dict]:
    if not _same_secret(response.get("nonce"), pack.get("nonce")) \
            or not _same_secret(pack.get("nonce"), secret.get("nonce")):
        return [_problem("nonce_mismatch", "nonce が現在の監査パックと合わない（使い回しか、パックの作り直し後の返答）")]
    return []


def _bundle_drift(left: object, right: object) -> list[str]:
    if not isinstance(left, dict) or not isinstance(right, dict):
        return ["bundle_hashes"]
    return sorted(k for k in set(left) | set(right) if left.get(k) != right.get(k))


def _bundle_problems(response_bundle: object, pack: dict, live: dict | None) -> list[dict]:
    """返答の束が、パックの束とも、いま作り直した束とも一致するか。監査のあとに原稿・台帳・原文を直すと、ここで落ちる。"""
    problems = []
    if _bundle_drift(response_bundle, pack.get("bundle_hashes")):
        problems.append(_problem("bundle_hash_mismatch", "返答の bundle_hashes が監査パックと合わない"))
    if live is None:
        problems.append(_problem("bundle_unavailable", "いまの原稿の束を作れない"))
    elif _bundle_drift(pack.get("bundle_hashes"), live):
        drift = _bundle_drift(pack.get("bundle_hashes"), live)
        problems.append(_problem("bundle_hash_mismatch", f"監査のあとに変わった: {', '.join(drift)}（再監査が必要）"))
    return problems


def _detected_ids(response: dict) -> list | None:
    ids = response.get("detected_planted_ids", response.get("detected_planted_errors"))
    return ids if isinstance(ids, list) else None


def _planted_missed(secret: dict, ids: list[str]) -> int:
    """挙げられなかった植えた誤りの数。ハッシュで突き合わせ、答えそのものは持たない。"""
    nonce = secret.get("nonce")
    reported = {_planted_hash(nonce, item_id) for item_id in ids}
    return sum(1 for h in secret.get("planted_hashes", []) if h not in reported)


def _planted_problems(response: dict, pack: dict, secret: dict) -> list[dict]:
    ids = _detected_ids(response)
    if ids is None or not all(isinstance(i, str) and _ITEM_ID.fullmatch(i) for i in ids):
        return [_problem("detected_ids_invalid", "detected_planted_ids は L<n> の形の文字列の一覧")]
    problems = []
    if len(set(ids)) > pack.get("max_reported_ids", 0):
        problems.append(_problem("too_many_detections", "挙げた ID が多すぎる（全項目に印を付けても通さない）"))
    missed = _planted_missed(secret, ids)
    if missed:
        problems.append(_problem("planted_error_missed", f"植えた誤りを {missed} 件見逃した"))
    return problems


def _concern_problems(concerns: object) -> list[dict]:
    """懸念の形。往復の上限（MAX_AUDIT_ROUNDS）を超えた懸念は断る。"""
    if not isinstance(concerns, list):
        return [_problem("concerns_invalid", "concerns は一覧")]
    problems = []
    seen: set[str] = set()
    for concern in concerns:
        problems += _one_concern_problems(concern, seen)
    return problems


def _one_concern_problems(concern: object, seen: set[str]) -> list[dict]:
    if not isinstance(concern, dict):
        return [_problem("concerns_invalid", "懸念は {id, summary, resolution, round} の形")]
    cid = concern.get("id")
    problems = []
    if not isinstance(cid, str) or not cid.strip() or cid in seen:
        problems.append(_problem("concerns_invalid", f"懸念の id が空か重複: {cid!r}"))
    seen.add(str(cid))
    return [*problems, *_concern_field_problems(cid, concern), *_round_problems(cid, concern)]


def _concern_field_problems(cid: object, concern: dict) -> list[dict]:
    problems = []
    if not isinstance(concern.get("summary"), str) or not concern["summary"].strip():
        problems.append(_problem("concerns_invalid", f"{cid}: summary が空"))
    if concern.get("resolution") not in CONCERN_RESOLUTIONS:
        problems.append(_problem("concerns_invalid", f"{cid}: resolution は {CONCERN_RESOLUTIONS} のどれか"))
    claims = concern.get("affected_claims", [])
    if not isinstance(claims, list) or not all(isinstance(c, str) for c in claims):
        problems.append(_problem("concerns_invalid", f"{cid}: affected_claims は文字列の一覧"))
    return problems


def _round_problems(cid: object, concern: dict) -> list[dict]:
    rnd = concern.get("round")
    if type(rnd) is not int or rnd < 1:
        return [_problem("concerns_invalid", f"{cid}: round は 1 以上の整数")]
    if rnd > MAX_AUDIT_ROUNDS:
        return [_problem("concern_round_exceeded", f"{cid}: 往復は {MAX_AUDIT_ROUNDS} 回まで")]
    return []


def _live_bundle(topic: Path, article_path: Path | None) -> dict | None:
    try:
        return article.check_article(topic, article_path=article_path)["bundle_hashes"]
    except (ValueError, OSError):
        return None


def _response_problems(topic: Path, response: object, pack: dict, secret: dict,
                       article_path: Path | None) -> list[dict]:
    if not isinstance(response, dict):
        return [_problem("response_invalid", "返答は JSON のオブジェクト")]
    problems = _nonce_problems(response, pack, secret)
    if response.get("assurance_tier") not in ASSURANCE_TIERS:
        problems.append(_problem("assurance_tier_invalid", f"assurance_tier は {ASSURANCE_TIERS} のどれか"))
    problems += _bundle_problems(response.get("bundle_hashes"), pack, _live_bundle(topic, article_path))
    problems += _planted_problems(response, pack, secret)
    return [*problems, *_concern_problems(response.get("concerns", []))]


def verify_audit_response(topic: Path, response: dict, *, article_path: Path | None = None,
                          now: datetime | str | None = None) -> dict:
    """監査役の返答を検証し、通れば audit-receipt.json に書く。通らなければ status: rejected（受領証は書かない）。

    見るのは、nonce の一致（時間に差の出ない比較）・返答の束がパックといまの原稿・台帳・原文の三者と一致すること
    （監査のあとに直すと落ちる）・植えた誤りの全件の検出・保証強度の種別・懸念の形。
    懸念が open のままでも受領証は書くが、結果の open_concerns に出し、最終判定（evaluate_closure）で Hard Error にする。
    """
    pack, secret = _load_pack_pair(topic)
    problems = _response_problems(topic, response, pack, secret, article_path)
    if problems:
        return _rejected(problems)
    concerns = list(response.get("concerns", []))
    receipt = {"schema_version": SCHEMA_VERSION, "nonce": pack["nonce"], "bundle_hashes": pack["bundle_hashes"],
               "assurance_tier": response["assurance_tier"],
               "assurance_label": ASSURANCE_LABELS[response["assurance_tier"]],
               "detected_planted_ids": sorted(set(_detected_ids(response) or [])), "concerns": concerns,
               "reviewer": str(response.get("reviewer", ""))[:experiment.APPROVER_MAX_CHARS],
               "threat_model": THREAT_MODEL, "verified_at": ledger.now_text(now)}
    experiment.write_json_object(topic, RECEIPT_FILE, receipt)
    open_concerns = [c for c in concerns if c["resolution"] == "open"]
    return {"status": "verified", "ok": not open_concerns, "open_concerns": open_concerns, "receipt": receipt}


# ---------------------------------------------------------------------------
# 4. 4 問選択式の盲検
# ---------------------------------------------------------------------------

def _clean_option(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_OPTION_CHARS:
        raise ValueError(f"{label} は 1〜{MAX_OPTION_CHARS} 字の文字列")
    return value.strip()


def _question_options(qid: str, item: object) -> tuple[str, list[str]]:
    """spec の 1 問から (問い文, 正解を先頭にした 4 つの選択肢) を抽出する。"""
    if not isinstance(item, dict):
        raise ValueError(f"{qid} は {{prompt, correct, distractors}} の形")
    distractors = item.get("distractors")
    if not isinstance(distractors, list) or len(distractors) != len(BLIND_LETTERS) - 1:
        raise ValueError(f"{qid} の distractors は {len(BLIND_LETTERS) - 1} 件")
    options = [_clean_option(item.get("correct"), f"{qid} の correct"),
               *(_clean_option(d, f"{qid} の distractors") for d in distractors)]
    if len({o.casefold() for o in options}) != len(options):
        raise ValueError(f"{qid} の選択肢が重複している")
    return _clean_option(item.get("prompt"), f"{qid} の prompt"), options


def _arrange(qid: str, nonce: str, options: list[str]) -> tuple[dict[str, str], str]:
    """選択肢を nonce で決定的に並べ替える。(文字→選択肢, 正解の文字)。正解の位置を固定しない。"""
    ordered = sorted(options, key=lambda text: experiment.sha256_text(f"{nonce}:{qid}:{text}"))
    return dict(zip(BLIND_LETTERS, ordered)), BLIND_LETTERS[ordered.index(options[0])]


def generate_blind_quiz(topic: Path, *, spec: dict, nonce: str | None = None,
                        now: datetime | str | None = None) -> dict:
    """台帳の結論から作った 4 問（結論の向き・適用条件・主要反論・崩壊時の代替結論）の選択式の盲検を作る。

    spec は問いごとの {prompt, correct, distractors（3 件）}。選択肢の並びは nonce で決まり、正解は blind-key.json にだけ置く。
    読み手に渡す blind-quiz.json に答えは入れない。
    """
    ledger.load_meta(topic)
    if not isinstance(spec, dict) or set(spec) != set(BLIND_QUESTIONS):
        raise ValueError(f"spec のキーは {BLIND_QUESTIONS} の 4 つ")
    nonce = _nonce_or_new(nonce)
    questions: list[dict] = []
    answers: dict[str, str] = {}
    for qid in BLIND_QUESTIONS:
        prompt, options = _question_options(qid, spec[qid])
        lettered, answers[qid] = _arrange(qid, nonce, options)
        questions.append({"id": qid, "label": BLIND_LABELS[qid], "prompt": prompt, "options": lettered})
    stamp = ledger.now_text(now)
    quiz_hash = experiment.sha256_text(experiment.canonical_json(questions))
    quiz = {"schema_version": SCHEMA_VERSION, "created_at": stamp, "quiz_sha256": quiz_hash, "questions": questions}
    experiment.write_json_object(topic, BLIND_KEY_FILE, {"schema_version": SCHEMA_VERSION, "nonce": nonce,
                                                         "created_at": stamp, "quiz_sha256": quiz_hash,
                                                         "answers": answers})
    experiment.write_json_object(topic, BLIND_QUIZ_FILE, quiz)
    return quiz


def grade_answers(key_answers: dict, answers: dict) -> dict:
    """採点だけを行う純粋な関数。4 問中 3 問以上かつ結論（q1）が正解のときだけ合格。保存した判定欄を信じず、再採点にも使う。"""
    per_question = {qid: answers.get(qid) == key_answers.get(qid) for qid in BLIND_QUESTIONS}
    correct = sum(per_question.values())
    thesis_correct = per_question["q1_thesis"]
    return {"per_question": per_question, "correct_count": correct, "thesis_correct": thesis_correct,
            "passed": correct >= BLIND_PASS_MARK and thesis_correct}


def _clean_answers(answers: object) -> dict[str, str]:
    if not isinstance(answers, dict) or set(answers) != set(BLIND_QUESTIONS):
        raise ValueError(f"answers のキーは {BLIND_QUESTIONS} の 4 つ")
    if any(value not in BLIND_LETTERS for value in answers.values()):
        raise ValueError(f"answers の値は {BLIND_LETTERS} のどれか")
    return dict(answers)


def _expected_attempt(topic: Path) -> int:
    """次に採点できる試行の番号。直前が retry_required のときだけ続きの番号で、それ以外は 1 から。"""
    previous = experiment.read_json_object(topic, BLIND_RESULT_FILE)
    if previous is not None and previous.get("status") == "retry_required" and type(previous.get("attempt")) is int:
        return previous["attempt"] + 1
    return 1


def _blind_status(passed: bool, attempt: int) -> str:
    if passed:
        return "passed"
    return "retry_required" if attempt <= MAX_BLIND_RETRIES else "failed_after_retries"


def article_sha256(topic: Path, article_path: Path | None = None) -> str | None:
    """原稿（article.md）の SHA-256。無ければ None。article.check_article の bundle_hashes と同じバイト列から取る。"""
    path = article.confined_path(topic, article_path or Path(topic) / article.ARTICLE_FILE, must_exist=False)
    if not path.is_file():
        return None
    if path.stat().st_size > article.MAX_ARTICLE_BYTES:
        raise ValueError("原稿が大きすぎる")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _rewrite_problem(previous: dict | None, attempt: int, current: str | None) -> str | None:
    """再試行（attempt >= 2）が、原稿を直さない再採点でないか。直前の試行と原稿のハッシュが同じなら理由を返す。"""
    if attempt < 2:
        return None
    before = previous.get("article_sha256") if isinstance(previous, dict) else None
    if before == current:
        return "原稿が直前の試行と同じ（再執筆してから再採点する。同じ原稿のまま答えだけ替えて回さない）"
    return None


def grade_blind_quiz(topic: Path, answers: dict, *, attempt: int = 1, article_path: Path | None = None,
                     now: datetime | str | None = None) -> dict:
    """盲検の答えを採点し、採点時の原稿のハッシュとともに blind-result.json に書く。

    合格は「3 問以上正解かつ結論（q1）が正解」。1 回目と、再執筆後の 2 回（計 3 回）まで試せ、
    上限を超えても不合格なら failed_after_retries（「盲検不合格」と刻んで出力できる。止まって動けなくならない）。
    試行の番号は、前の結果から決まる値と完全に一致させる（初回に 3 回目と名乗って再執筆を飛ばさない）。
    再試行は、原稿が直前の試行から変わっているときだけ採点する。
    """
    if type(attempt) is not int or not 1 <= attempt <= MAX_BLIND_RETRIES + 1:
        raise ValueError(f"attempt は 1〜{MAX_BLIND_RETRIES + 1}")
    expected = _expected_attempt(topic)
    if attempt != expected:
        raise ValueError(f"attempt は {expected} でなければならない（試行の番号は前の結果から決まる。飛ばさず、数え直さない）")
    key = experiment.read_json_object(topic, BLIND_KEY_FILE)
    if key is None:
        raise ValueError("盲検が未生成（先に blind-generate）")
    current = article_sha256(topic, article_path)
    problem = _rewrite_problem(experiment.read_json_object(topic, BLIND_RESULT_FILE), attempt, current)
    if problem:
        raise ValueError(problem)
    clean = _clean_answers(answers)
    graded = grade_answers(key["answers"], clean)
    status = _blind_status(graded["passed"], attempt)
    result = {"schema_version": SCHEMA_VERSION, "status": status, "attempt": attempt, "answers": clean,
              "quiz_sha256": key["quiz_sha256"], "article_sha256": current, **graded,
              "disclosure_label": BLIND_FAIL_LABEL if status == "failed_after_retries" else None,
              "graded_at": ledger.now_text(now)}
    experiment.write_json_object(topic, BLIND_RESULT_FILE, result)
    return result


# ---------------------------------------------------------------------------
# 5. 高優先の反証課題（open_tests）
# ---------------------------------------------------------------------------

def _read_open_tests(topic: Path) -> list[dict]:
    return experiment.read_jsonl_records(topic, OPEN_TESTS_FILE)


def _load_registry(topic: Path) -> dict:
    registry = experiment.read_json_object(topic, OPEN_TESTS_REGISTRY_FILE)
    return registry if registry is not None else {"schema_version": SCHEMA_VERSION, "registered": {}}


def _clean_text_list(values: object, label: str, *, limit: int) -> list[str]:
    if values is None:
        return []
    if not isinstance(values, list) or len(values) > MAX_LIST_ITEMS:
        raise ValueError(f"{label} は {MAX_LIST_ITEMS} 件までの文字列の一覧")
    for value in values:
        if not isinstance(value, str) or not value.strip() or len(value) > limit:
            raise ValueError(f"{label} の各要素は 1〜{limit} 字の文字列")
    return [v.strip() for v in values]


def register_open_test(topic: Path, *, test_id: str, description: str, priority: str = "high",
                       dependent_claims: list[str] | None = None, target_urls: list[str] | None = None,
                       now: datetime | str | None = None) -> dict:
    """反証課題を登録する。ID と登録時の優先度を別ファイルへ刻み、あとから消す・格下げする改竄を検査で見つけられるようにする。"""
    _core.validate_safe_id(test_id, label="test_id")
    if priority not in OPEN_TEST_PRIORITIES:
        raise ValueError(f"priority は {OPEN_TEST_PRIORITIES} のどれか")
    if not isinstance(description, str) or not description.strip() or len(description) > MAX_DESCRIPTION_CHARS:
        raise ValueError(f"description は 1〜{MAX_DESCRIPTION_CHARS} 字")
    ledger.load_meta(topic)
    claims = _clean_text_list(dependent_claims, "dependent_claims", limit=MAX_TEXT_CHARS)
    urls = _clean_text_list(target_urls, "target_urls", limit=MAX_URL_CHARS)
    with ledger.ledger_lock(topic):  # 使用済みの ID の確認と、登録簿・課題の追記を 1 つの塊にする
        registry = _load_registry(topic)
        if test_id in registry["registered"]:
            raise ValueError(f"{test_id} は使用済み（消した ID も使い回さない）")
        stamp = ledger.now_text(now)
        record = {"schema_version": SCHEMA_VERSION, "test_id": test_id, "description": description.strip(),
                  "priority": priority, "status": "open", "proof": None, "resolved_fids": [],
                  "dependent_claims": claims, "target_urls": urls, "created_at": stamp, "updated_at": stamp}
        registry["registered"][test_id] = priority
        experiment.write_json_object(topic, OPEN_TESTS_REGISTRY_FILE, registry)
        experiment.write_jsonl_records(topic, OPEN_TESTS_FILE, [*_read_open_tests(topic), record])
    return record


def _resolved_problems(topic: Path, resolved_fids: object) -> list[str]:
    if not isinstance(resolved_fids, list) or not resolved_fids:
        return ["resolved には、解決の根拠の事実 ID か実験 ID（resolved_fids）が必要"]
    facts = ledger.active_facts(topic)
    verified = experiment.verified_experiment_ids(topic)
    problems = []
    for ref in resolved_fids:
        if not isinstance(ref, str) or _FACT_OR_EXPERIMENT.fullmatch(ref) is None:
            problems.append(f"{ref!r} は F<n> か X<n> の形でない")
        elif ref not in facts and ref not in verified:
            problems.append(f"{ref} は活きた事実でも、検査を通る実験でもない")
    return problems


def _read_queries(topic: Path) -> list[dict]:
    """検索の記録（queries.jsonl）。topic の外へ出る道は断り、壊れた行は読み飛ばす。"""
    path = article.confined_path(topic, Path(topic) / QUERIES_FILE, must_exist=False)
    if not path.is_file() or path.stat().st_size > _MAX_QUERIES_BYTES:
        return []
    records = []
    for line in path.read_bytes().split(b"\n"):
        try:
            value = json.loads(line.decode("utf-8")) if line.strip() else None
        except (ValueError, UnicodeDecodeError):
            continue
        if isinstance(value, dict):
            records.append(value)
    return records


def _fetch_fail_problems(topic: Path, urls: object, target_urls: object = None) -> list[str]:
    """取得の記録が FAIL で、その後に保存できていない URL だけを認める。再取得に成功した URL は、ふさがれていない。

    課題が target_urls（その課題が確認したい資料の URL）を持つときは、FAIL の URL もその中のものに限る。
    課題と関係のない 404 の URL を並べて、外因の行き止まりにしない。
    """
    if not isinstance(urls, list) or not urls or not all(isinstance(u, str) for u in urls):
        return ["fetch_fail_urls は URL の空でない一覧"]
    records, _ = corpus.load_fetch_log(topic)
    failed = {_core.normalize_url_key(r["url"]) for r in records
              if r.get("status") == "FAIL" and isinstance(r.get("url"), str)}
    saved = {r["url_key"] for r in corpus.read_corpus_rows(topic) if r.get("url_state") == "saved_verified"}
    targets = {_core.normalize_url_key(u) for u in target_urls if isinstance(u, str)} - {""} \
        if isinstance(target_urls, list) else set()
    problems = [p for p in (_fetch_url_problem(url, failed, saved) for url in urls) if p]
    if targets:
        problems += [f"{url} は、この課題の target_urls（確かめたい資料の URL）に無い" for url in urls
                     if _core.normalize_url_key(url) not in targets]
    return problems


def _fetch_url_problem(url: str, failed: set[str], saved: set[str]) -> str | None:
    key = _core.normalize_url_key(url)
    if not key or key not in failed:
        return f"{url} は取得の記録に FAIL として無い"
    return f"{url} はその後に保存できている" if key in saved else None


class _SearchEvidence:
    """別ルートの空振りを確認するための、検索の記録・保存済みの URL・frontier の状態。"""

    def __init__(self, topic: Path) -> None:
        self.queries = _read_queries(topic)
        rows = corpus.read_corpus_rows(topic)
        self.saved = {r["url_key"] for r in rows if r.get("url_state") == "saved_verified"}
        try:
            self.nodes = frontier.load_frontier(topic).get("nodes", {})
        except (OSError, ValueError):
            self.nodes = {}

    def route_of(self, attempt: object) -> tuple[tuple | None, str | None]:
        """((記録の識別, ルート), 問題)。検索の記録か frontier の枝に、接地 0 件の記録が実在するときだけ返す。

        ルートは記録（枝）が持つ値だけを採る。申告のルートで足りない分を補うと、1 本の記録を別名で数えられる。
        """
        if not isinstance(attempt, dict):
            return None, "search_attempts の各要素は {source, ...} の形"
        source = attempt.get("source") or ("frontier" if "node_id" in attempt else "queries")
        if source == "queries":
            return self._query_route(attempt)
        if source == "frontier":
            return self._node_route(attempt)
        return None, "source は queries か frontier"

    def _query_route(self, attempt: dict) -> tuple[tuple | None, str | None]:
        query, declared = attempt.get("query"), attempt.get("route")
        if not isinstance(query, str) or not query.strip():
            return None, "queries の証明には query が必要"
        wanted = declared.strip().casefold() if isinstance(declared, str) else ""
        for record in self.queries:
            recorded = str(record.get("route", "")).strip().casefold()
            if record.get("query") != query or not recorded or wanted not in ("", recorded):
                continue
            grounded, broken = self._hits_state(record)
            if broken:
                return None, f"検索「{query}」の記録が壊れている（{broken}）"
            if grounded:
                return None, f"検索「{query}」には保存できたヒットがあり、空振りではない"
            return (("query", query, recorded), recorded), None
        return None, f"検索「{query}」（route={declared!r}）に合う、route つきの記録が queries.jsonl に無い"

    def _hits_state(self, record: dict) -> tuple[bool, str | None]:
        """(保存できたヒットがあるか, 記録の壊れの理由)。hits[].also が一覧でないなど、形が壊れた記録は理由を返す（例外にしない）。"""
        hits = record.get("hits")
        for hit in hits if isinstance(hits, list) else []:
            if not isinstance(hit, dict):
                continue
            also = hit.get("also")
            if also is not None and not (isinstance(also, list) and all(isinstance(u, str) for u in also)):
                return False, "hits[].also が文字列の一覧でない"
            urls = [hit.get("url"), *(also or [])]
            if any(isinstance(u, str) and _core.normalize_url_key(u) in self.saved for u in urls):
                return True, None
        return False, None

    def _node_route(self, attempt: dict) -> tuple[tuple | None, str | None]:
        node = self.nodes.get(attempt.get("node_id")) if isinstance(attempt.get("node_id"), str) else None
        if not isinstance(node, dict):
            return None, f"枝 {attempt.get('node_id')!r} が frontier.json に無い"
        counts = node.get("outcome_counts", {})
        if node.get("attempts_count", 0) < 1 and not sum(counts.values()):
            return None, f"枝 {attempt['node_id']} はまだ探索していない"
        if counts.get("grounded", 0) or node.get("grounded_new_origins"):
            return None, f"枝 {attempt['node_id']} には接地した記録がある"
        route = str(node.get("route", "")).strip().casefold()
        return (("node", attempt["node_id"]), route), None


def _search_problems(topic: Path, attempts: object) -> list[str]:
    """別のルートの空振りを 2 本以上、記録から確認する。"""
    if not isinstance(attempts, list) or len(attempts) < MIN_SEARCH_ROUTES:
        return [f"search_attempts は {MIN_SEARCH_ROUTES} 件以上の一覧"]
    evidence = _SearchEvidence(topic)
    routes: set[str] = set()
    used: set[tuple] = set()
    problems: list[str] = []
    for attempt in attempts:
        found, bad = evidence.route_of(attempt)
        if bad:
            problems.append(bad)
        elif found[0] in used:
            problems.append("同じ記録を 2 回数えている")
        else:
            used.add(found[0])
            routes.add(found[1])
    if not problems and len(routes) < MIN_SEARCH_ROUTES:
        problems.append(f"別のルートが {MIN_SEARCH_ROUTES} 本そろっていない（{len(routes)} 本）")
    return problems


def _blocked_problems(topic: Path, proof: object, target_urls: object = None) -> list[str]:
    """externally_blocked の根拠。取得の FAIL 記録か、別ルート 2 本の接地 0 件の記録の、どちらか 1 つが成り立てばよい。"""
    if not isinstance(proof, dict):
        return ["externally_blocked には proof が必要"]
    if "fetch_fail_urls" in proof and not isinstance(proof["fetch_fail_urls"], list):
        return ["proof.fetch_fail_urls は配列である必要がある"]
    if "search_attempts" in proof and not isinstance(proof["search_attempts"], list):
        return ["proof.search_attempts は配列である必要がある"]
    results = []
    if "fetch_fail_urls" in proof:
        results.append(_fetch_fail_problems(topic, proof["fetch_fail_urls"], target_urls))
    if "search_attempts" in proof:
        results.append(_search_problems(topic, proof["search_attempts"]))
    if not results:
        return ["proof に fetch_fail_urls か search_attempts が無い"]
    if any(not r for r in results):
        return []
    return [p for r in results for p in r]


def _budget_problems(topic: Path, proof: object) -> list[str]:
    """budget_exhausted の根拠は、frontier.json の予算が実際に尽きていること（申告でなく、いま読み直して確認する）。"""
    if not isinstance(proof, dict) or proof.get("frontier_budget_exhausted") is not True:
        return ["budget_exhausted には proof.frontier_budget_exhausted=true が必要"]
    try:
        state = frontier.load_frontier(topic)
    except (OSError, ValueError):
        return ["frontier.json を読めないため、予算の消費を確かめられない"]
    if frontier.budget_status(state)["remaining"] > 0:
        return ["frontier.json の予算はまだ残っている"]
    return []


def _proof_shape_problems(proof: object) -> list[str]:
    if proof is None:
        return []
    if not isinstance(proof, dict) or not set(proof) <= _PROOF_KEYS:
        return [f"proof のキーは {sorted(_PROOF_KEYS)} だけ"]
    return []


def _state_problems(topic: Path, status: str, proof: object, resolved_fids: object,
                    target_urls: object = None) -> list[str]:
    """状態に必要な根拠を、いまの記録から確認する。open には根拠が不要。"""
    if status == "resolved":
        return _resolved_problems(topic, resolved_fids)
    if status == "externally_blocked":
        return _proof_shape_problems(proof) or _blocked_problems(topic, proof, target_urls)
    if status == "budget_exhausted":
        return _proof_shape_problems(proof) or _budget_problems(topic, proof)
    return []


def _checked_priority(record: dict, priority: str | None) -> str:
    """優先度は上げられるが、下げられない（「確認しにくいから low」と課題を薄めない）。"""
    if priority is None:
        return record["priority"]
    if priority not in OPEN_TEST_PRIORITIES:
        raise ValueError(f"priority は {OPEN_TEST_PRIORITIES} のどれか")
    if _PRIORITY_RANK[priority] > _PRIORITY_RANK[record["priority"]]:
        raise ValueError("優先度は格下げできない")
    return priority


def update_open_test(topic: Path, test_id: str, *, status: str, proof: dict | None = None,
                     resolved_fids: list[str] | None = None, priority: str | None = None,
                     now: datetime | str | None = None) -> dict:
    """反証課題の状態を変える。削除と、優先度の格下げはできない。

    resolved は活きた事実か検査を通る実験を指すこと、externally_blocked は取得の FAIL 記録か別ルート 2 本の接地 0 件の記録、
    budget_exhausted は frontier.json の予算の消費を、いまの記録で確認できたときだけ通す。resolved から先へは戻れない。
    """
    if status not in OPEN_TEST_STATES:
        raise ValueError(f"status は {OPEN_TEST_STATES} のどれか")
    with ledger.ledger_lock(topic):  # 読んで確認して書き戻すまでを 1 つの塊にし、並列の更新を失わない
        records = _read_open_tests(topic)
        record = next((r for r in records if r.get("test_id") == test_id), None)
        if record is None:
            raise ValueError(f"{test_id} は登録されていない")
        if record["status"] == "resolved":
            raise ValueError("resolved の課題は動かせない")
        new_priority = _checked_priority(record, priority)
        problems = _state_problems(topic, status, proof, resolved_fids, record.get("target_urls"))
        if new_priority == "high" and status in _DISCLOSED_STATES and not record.get("dependent_claims"):
            problems.append("高優先の課題を外因終了・予算到達にするには、影響する結論（dependent_claims）を登録しておく"
                            "（結論を未解決／判定不能へ降格できないまま、開示へ回さない）")
        if problems:
            raise ValueError("状態を変えられない: " + "; ".join(problems))
        record.update(status=status, priority=new_priority, updated_at=ledger.now_text(now),
                      proof=proof if status in _DISCLOSED_STATES else None,
                      resolved_fids=list(resolved_fids or []) if status == "resolved" else [])
        if new_priority == "high":
            registry = _load_registry(topic)
            registry["registered"][test_id] = "high"
            experiment.write_json_object(topic, OPEN_TESTS_REGISTRY_FILE, registry)
        experiment.write_jsonl_records(topic, OPEN_TESTS_FILE, records)
    return record


# ---------------------------------------------------------------------------
# 6. 最終の終了契約（evaluate_closure）
# ---------------------------------------------------------------------------

class _Closure:
    """最終判定の入れ物。Hard Error・警告・開示・降格した結論・ユーザー向けの URL を集める。"""

    def __init__(self) -> None:
        self.hard: list[dict] = []
        self.warnings: list[str] = []
        self.disclosures: list[dict] = []
        self.downgrades: dict[str, dict] = {}
        self.handoff_urls: set[str] = set()
        self.handoffs: list[dict] = []
        self.article_text: str | None = None
        self.tier: str | None = None

    def fail(self, code: str, message: str) -> None:
        self.hard.append(_problem(code, message))

    def fail_all(self, problems: list[dict]) -> None:
        self.hard.extend(problems)

    def disclose(self, kind: str, message: str, **extra: object) -> None:
        self.disclosures.append({"kind": kind, "message": message, **extra})

    def downgrade(self, claims: list[str], reason: str) -> None:
        for claim in claims:
            entry = self.downgrades.setdefault(claim, {"claim": claim, "label": DOWNGRADE_LABEL, "reasons": []})
            if reason not in entry["reasons"]:
                entry["reasons"].append(reason)


_CHECK_ERRORS = (ValueError, OSError, KeyError, TypeError, AttributeError, IndexError)
_CLI_ERRORS = _CHECK_ERRORS


def _safely(closure: _Closure, label: str, check, *args) -> object:
    """検査 1 つを実行する。手で壊した記録で検査が例外になっても、判定を返せるよう Hard Error に変える。"""
    try:
        return check(closure, *args)
    except _CHECK_ERRORS as exc:
        closure.fail("check_failed", f"{label}の検査が、壊れた記録で止まった: {type(exc).__name__}: {exc}")
        return None


def _guarded(closure: _Closure, label: str, action) -> object:
    """読めないファイルや壊れた記録は、検査が落ちる理由として Hard Error に変える（例外で終わらせない）。"""
    try:
        return action()
    except (ValueError, OSError) as exc:
        closure.fail("unreadable", f"{label}を読めない: {exc}")
        return None


def _check_article(closure: _Closure, topic: Path, article_path: Path | None) -> dict | None:
    compiled = _guarded(closure, "原稿", lambda: article.compile_article(topic, article_path=article_path))
    if compiled is None:
        return None
    for error in compiled["errors"]:
        closure.fail("article", error)
    closure.warnings += compiled["warnings"]
    try:
        closure.article_text = _read_article_text(topic, article_path)
    except (ValueError, OSError):
        closure.article_text = None  # 原稿を読めない失敗は、上の compile_article が別に報告している
    return compiled


def _check_experiments(closure: _Closure, topic: Path) -> None:
    report = experiment.verify_experiments(topic)
    for error in report["errors"]:
        closure.fail("experiment", error)


def _check_receipt_problems(topic: Path, receipt: dict, live: dict | None) -> list[dict]:
    """受領証を、保存した判定欄でなく、パック・秘密・いまの束から導き直す。"""
    try:
        pack, secret = _load_pack_pair(topic)
    except ValueError as exc:
        return [_problem("audit_pack_missing", str(exc))]
    problems = _nonce_problems(receipt, pack, secret)
    problems += _bundle_problems(receipt.get("bundle_hashes"), pack, live)
    if receipt.get("assurance_tier") not in ASSURANCE_TIERS:
        problems.append(_problem("assurance_tier_invalid", "受領証の assurance_tier が不正"))
    problems += _planted_problems(receipt, pack, secret)
    return [*problems, *_concern_problems(receipt.get("concerns", []))]


def _apply_concerns(closure: _Closure, concerns: list[dict]) -> None:
    for concern in concerns:
        resolution = concern.get("resolution")
        if resolution == "open":
            closure.fail("audit_concern_open", f"監査の懸念 {concern.get('id')} が open のまま: {concern.get('summary')}")
        elif resolution in ("unverifiable", "accepted"):
            claims = [c for c in concern.get("affected_claims", []) if isinstance(c, str)]
            closure.disclose(f"concern_{resolution}", f"監査の懸念 {concern.get('id')} は {resolution} として残る"
                             f"（{concern.get('summary')}）", affected_claims=claims)
            if resolution == "unverifiable":
                closure.downgrade(claims, f"監査の懸念 {concern.get('id')} を確かめられなかった")


def _check_rivals_present(closure: _Closure, topic: Path, gear: int) -> None:
    """Gear 3 は、台帳に活きた対立説明を 1 件以上持つ（反対の見方を 1 つも検討していない調べを通さない）。"""
    if gear < 3:
        return
    rivals = _guarded(closure, "対立説明", lambda: ledger.read_records(topic, "R"))
    if rivals is not None and not any(r.get("status") == ledger.STATUS_ACTIVE for r in rivals):
        closure.fail("rivals_missing", "Gear 3 は活きた対立説明が 1 件以上要る（ledger.py add-rival）")


def _check_receipt(closure: _Closure, topic: Path, gear: int, live: dict | None) -> None:
    receipt = _guarded(closure, "監査の受領証", lambda: experiment.read_json_object(topic, RECEIPT_FILE))
    if receipt is None:
        if gear >= 3:
            closure.fail("audit_receipt_missing", "Gear 3 は監査の受領証が必要（audit.py pack → 監査 → verify-pack）")
        else:
            closure.warnings.append("監査の受領証が無い（Gear 1・2 では必須でない）")
        return
    problems = _check_receipt_problems(topic, receipt, live)
    closure.fail_all(problems)
    if receipt.get("assurance_tier") in ASSURANCE_TIERS:
        closure.tier = receipt["assurance_tier"]
    if not problems and isinstance(receipt.get("concerns"), list):
        _apply_concerns(closure, [c for c in receipt["concerns"] if isinstance(c, dict)])


def _check_blind(closure: _Closure, topic: Path, gear: int = 1, live: dict | None = None) -> None:
    result = _guarded(closure, "盲検の結果", lambda: experiment.read_json_object(topic, BLIND_RESULT_FILE))
    if result is None:
        if gear >= 3:
            closure.fail("blind_missing", "Gear 3 は盲検の採点結果が必要（audit.py blind-generate → blind-grade）")
        else:
            closure.warnings.append("盲検が未実施")
        return
    key = _guarded(closure, "盲検の正解", lambda: experiment.read_json_object(topic, BLIND_KEY_FILE))
    if key is None or result.get("quiz_sha256") != key.get("quiz_sha256"):
        closure.fail("blind_result_stale", "盲検の結果が、いまの問いと対応していない（問いを作り直したら採点し直す）")
        return
    _check_blind_article(closure, result, gear, live)
    answers = result.get("answers") if isinstance(result.get("answers"), dict) else {}
    attempt = result.get("attempt") if type(result.get("attempt")) is int else 0
    expected = _blind_status(grade_answers(key.get("answers", {}), answers)["passed"], attempt)
    if result.get("status") != expected:
        closure.fail("blind_result_tampered", "盲検の判定が、保存した答えからの再採点と合わない")
    elif expected == "retry_required":
        closure.fail("blind_retry_required", "盲検が不合格で、再執筆して再採点する回数が残っている")
    elif expected == "failed_after_retries":
        closure.disclose("blind_failed", BLIND_FAIL_LABEL)


def _check_blind_article(closure: _Closure, result: dict, gear: int, live: dict | None) -> None:
    """盲検を採点したときの原稿が、いまの原稿と同じか。違う原稿に対する合格は、いまの原稿の合格ではない。

    採点時のハッシュは、記録があれば Gear によらず照合し、Gear 3 では記録の無い結果も断る。
    いまの原稿の束を作れないとき（原稿の検査が別に失敗している）は、照合を飛ばす。
    """
    recorded = result.get("article_sha256")
    if live is None or (recorded is None and gear < 3):
        return
    if recorded != live.get("article_sha256"):
        closure.fail("blind_article_changed", "盲検を採点したあとに原稿が変わった（再採点が必要）"
                     if recorded else "盲検の結果に、採点した原稿のハッシュが無い（再採点が必要）")


def _opening_section(text: str) -> str:
    """原稿の冒頭第 1 節。表題（# 1 つ）があれば、表題の次の見出しまでを本文の第 1 節として、そこまでを返す。"""
    headings = [m for m in re.finditer(r"(?m)^(#{1,6})[ \t]+\S", _core.mask_markup(text))]
    if not headings:
        return text
    index = 1 if len(headings[0].group(1)) == 1 and len(headings) > 1 else 0
    return text[:headings[index + 1].start()] if index + 1 < len(headings) else text


def _flat(text: str) -> str:
    """空白と全角半角の違いを無視して比べるための写し。"""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))


def _premise_opening_problems(audit: dict, text: str | None) -> list[dict]:
    """前提を覆した前提監査は、原稿の冒頭第 1 節で、反証の事実の引用（非対話なら冒頭の刻印も）を示していること。"""
    if text is None:
        return []
    opening = _opening_section(text)
    cited = {m.group(1) for m in article.CITATION.finditer(opening)}
    fids = [f for f in audit.get("refuting_fids", []) if isinstance(f, str)]
    problems = []
    missing = [f for f in fids if f not in cited]
    if missing:
        problems.append(_problem("premise_opening_missing", "前提を覆した前提監査なのに、冒頭第 1 節が反証の事実を引いていない: "
                                 + ", ".join(missing)))
    stamp = audit.get("opening_stamp")
    if audit.get("interactive") is False and (not isinstance(stamp, str) or _flat(stamp) not in _flat(opening)):
        problems.append(_problem("premise_stamp_not_in_opening", "非対話で発動した前提監査の刻印（opening_stamp）が、冒頭第 1 節に無い"))
    return problems


def _check_premise(closure: _Closure, topic: Path) -> None:
    audit = _guarded(closure, "前提監査", lambda: experiment.read_json_object(topic, PREMISE_FILE))
    if audit is None:
        return
    original = _guarded(closure, "元の問い", lambda: _topic_question(topic))
    if original is not None and audit.get("original_question") != original:
        closure.fail("premise_question_rewritten", "前提監査が持つ元の問いが、台帳の問いと違う（問いを書き換えない）")
    problems = _refuting_problems(topic, audit.get("refuting_fids"))
    closure.fail_all([_problem("premise_refutation_invalid", p["message"]) for p in problems])
    if type(audit.get("round_completed")) is not int or audit["round_completed"] < 1 or not round_evidence(topic):
        closure.fail("premise_round_unproven", "前提監査が名乗る 1 周目の実績が、記録（探索・検索・取得）に無い")
    status = audit.get("status")
    if status == "pending_approval":
        closure.fail("premise_pending_approval", "前提監査がユーザーの承認待ちのまま。承認するか、前提監査を取り下げてから出力する")
    elif status == "active_non_interactive" and not audit.get("opening_stamp"):
        closure.fail("premise_stamp_missing", "非対話で発動した前提監査に、冒頭の刻印が無い")
    elif status in PREMISE_OUTCOME_STATUSES:
        closure.fail_all(_premise_opening_problems(audit, closure.article_text))
    else:
        closure.fail("premise_status_invalid", f"前提監査の status が不正: {status!r}")


def _open_test_problems(topic: Path) -> list[dict]:
    """登録時の刻みと現在の記録を突き合わせる。消された高優先の課題と、格下げされた課題を見つける。"""
    records = _read_open_tests(topic)
    registry = _load_registry(topic)
    by_id = {r.get("test_id"): r for r in records}
    problems = []
    for test_id, original in registry["registered"].items():
        record = by_id.get(test_id)
        if record is None and original == "high":
            problems.append(_problem("open_test_deleted", f"高優先の課題 {test_id} が消されている"))
        elif record is not None and _PRIORITY_RANK.get(record.get("priority"), 99) > _PRIORITY_RANK[original]:
            problems.append(_problem("open_test_downgraded", f"課題 {test_id} の優先度が {original} から下げられている"))
    return problems


def _blocked_disclosure(closure: _Closure, record: dict) -> None:
    """根拠つきの外因の行き止まり。影響する結論だけを降格し、ユーザーが手で当たる URL を出す。"""
    claims = [c for c in record.get("dependent_claims", []) if isinstance(c, str)]
    proof = record.get("proof") if isinstance(record.get("proof"), dict) else {}
    reason = f"課題 {record['test_id']} が {record['status']}"
    closure.disclose(record["status"], f"高優先の課題 {record['test_id']} は {record['status']}（根拠つき）: "
                     f"{record['description']}", test_id=record["test_id"], dependent_claims=claims)
    closure.downgrade(claims, reason)
    closure.handoff_urls.update(u for u in [*record.get("target_urls", []), *proof.get("fetch_fail_urls", [])]
                                if isinstance(u, str))


def _claim_text(text: str) -> str:
    """主張の文を、照合用にそろえる（NFKC・空白なし）。"""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))


def _ledger_claim_texts(topic: Path) -> list[str]:
    """台帳が持つ主張の文（事実の claim・対立説明の対象の主張・前提の依存する主張・派生式の題）。"""
    texts: list[str] = []
    for kind, keys in (("F", ("claim",)), ("R", ("target_claim", "title")), ("A", ("statement",)), ("D", ("label",))):
        for record in ledger.read_records(topic, kind):
            if record.get("status") != ledger.STATUS_TOMBSTONE:
                texts += [record[k] for k in keys if isinstance(record.get(k), str)]
    for record in ledger.read_records(topic, "A"):
        texts += [c for c in record.get("dependent_claims", []) if isinstance(c, str)]
    return [_claim_text(t) for t in texts if t.strip()]


def _dependent_claim_problems(topic: Path, record: dict, article_text: str | None) -> list[str]:
    """開示へ回す高優先の課題が、降格する結論を持つか。空・本文にも台帳にも無いダミーの文字列だけなら断る。

    結論の文が、原稿の本文（引用のマーカーを除いたもの）か、台帳の主張の文のどちらかに含まれる（または含む）ことを求める。
    原稿を読めないときは、関係の確認だけを飛ばす（原稿の失敗は別に報告される）。
    """
    claims = [c for c in record.get("dependent_claims", []) if isinstance(c, str) and c.strip()]
    if not claims:
        return ["影響する結論（dependent_claims）が空で、降格する結論が無い"]
    if article_text is None:
        return []
    body = _claim_text(article.CITATION.sub("", article_text))
    known = _ledger_claim_texts(topic)
    related = [c for c in claims if _claim_text(c) in body
               or any(_claim_text(c) in k or (len(k) >= 6 and k in _claim_text(c)) for k in known)]
    return [] if related else ["影響する結論が、原稿の本文にも台帳の主張にも見つからない（降格する結論を指していない）"]


def _judge_open_test(closure: _Closure, topic: Path, record: dict) -> None:
    high = record.get("priority") == "high"
    status = record.get("status")
    label = f"課題 {record.get('test_id')}"
    if status not in OPEN_TEST_STATES:
        closure.fail("open_test_status_invalid", f"{label} の status が不正: {status!r}")
        return
    problems = _state_problems(topic, status, record.get("proof"), record.get("resolved_fids"),
                               record.get("target_urls"))
    if status == "open":
        problems = [f"{label} は未解決のまま"]
    if problems and high:
        code = "open_test_unresolved" if status == "open" else "open_test_proof_invalid"
        closure.fail(code, f"{label}: {'; '.join(problems)}")
    elif problems:
        closure.warnings.append(f"{label}: {'; '.join(problems)}")
    elif high and status in _DISCLOSED_STATES:
        claim_problems = _dependent_claim_problems(topic, record, closure.article_text)
        if claim_problems:
            closure.fail("open_test_claims_invalid", f"{label}: {'; '.join(claim_problems)}")
        else:
            _blocked_disclosure(closure, record)


def _check_open_tests(closure: _Closure, topic: Path) -> None:
    records = _guarded(closure, "反証課題", lambda: _read_open_tests(topic))
    if records is None:
        return
    closure.fail_all(_guarded(closure, "反証課題の登録簿", lambda: _open_test_problems(topic)) or [])
    for record in records:
        _judge_open_test(closure, topic, record)


def _handoff_entry(url: str, kind: object, handoff: object, image_urls: object, reason: object) -> dict:
    """構造化した引き継ぎ 1 件。view.py が読む形（url・kind・handoff・image_urls・reason）に整える。"""
    images = [u for u in image_urls if isinstance(u, str)] if isinstance(image_urls, list) else []
    return {"url": url, "kind": kind if isinstance(kind, str) else None,
            "handoff": handoff if isinstance(handoff, str) else None, "image_urls": images,
            "reason": reason if isinstance(reason, str) else ""}


def _collect_handoffs(topic: Path) -> list[dict]:
    """取得できなかった資料の引き継ぎ。frontier.json の handoffs と、取得の記録（corpus）の image_locked を、URL の鍵で重複なく集める。"""
    found: dict[str, dict] = {}
    try:
        listed = frontier.load_frontier(topic).get("handoffs", [])
    except (OSError, ValueError):
        listed = []
    for h in listed if isinstance(listed, list) else []:
        if isinstance(h, dict) and isinstance(h.get("url"), str):
            kind = h.get("kind")
            handoff = h.get("handoff") or ("vision_required" if kind == "image_locked" else None)
            found.setdefault(_core.normalize_url_key(h["url"]) or h["url"],
                             _handoff_entry(h["url"], kind, handoff, h.get("image_urls"), h.get("reason")))
    try:
        rows = corpus.read_corpus_rows(topic)
    except (OSError, ValueError):
        rows = []
    for row in rows:
        if row.get("fail_kind") == "image_locked" and isinstance(row.get("url"), str):
            found.setdefault(row.get("url_key") or _core.normalize_url_key(row["url"]) or row["url"],
                             _handoff_entry(row["url"], "image_locked", row.get("handoff") or "vision_required",
                                            row.get("image_urls"), row.get("reason")))
    return list(found.values())


def _check_handoffs(closure: _Closure, topic: Path) -> None:
    handoffs = _collect_handoffs(topic)
    if not handoffs:
        return
    kinds = {kind: sum(1 for h in handoffs if h["kind"] == kind) for kind in ("walled", "image_locked")}
    closure.handoffs = handoffs
    closure.handoff_urls.update(h["url"] for h in handoffs)
    closure.disclose("handoffs", f"取得できなかった資料の引き継ぎ {len(handoffs)} 件（walled {kinds['walled']}・"
                     f"image_locked {kinds['image_locked']}）。ユーザー向けの URL 一覧を参照", count=len(handoffs))


def _single_origin_claims(cited: list[dict]) -> int:
    origins: dict[str, set[str]] = {}
    for fact in cited:
        if isinstance(fact.get("claim"), str) and fact["claim"].strip():
            origins.setdefault(fact["claim"].strip(), set()).add(str(fact.get("origin_key")))
    return sum(1 for keys in origins.values() if len(keys) == 1)


def _citation_disclosures(closure: _Closure, topic: Path, compiled: dict | None) -> None:
    """原稿が引用した事実だけを見て、確度に響く事情を件数つきで開示する（台帳全体は見ない）。"""
    if compiled is None:
        return
    facts = ledger.active_facts(topic)
    cited = [facts[row["fid"]] for row in compiled["citations"] if row["fid"] in facts]
    counts = {
        "unverified_secondary": sum(1 for f in cited if f.get("provenance_tier") == "unverified_secondary"),
        "unknown_origin": sum(1 for f in cited if f.get("provenance_tier") == "unknown_origin"),
        "unknown_date": sum(1 for f in cited if not f.get("published")),
        "single_origin": _single_origin_claims(cited),
    }
    messages = {"unverified_secondary": "未裏取りの二次資料を引用した事実", "unknown_origin": "一次の出所が不明の事実",
                "unknown_date": "公開日が不明の事実", "single_origin": "単一の出所だけが支える主張"}
    for kind, count in counts.items():
        if count:
            closure.disclose(kind, f"{messages[kind]}が {count} 件", count=count)


def _finish(closure: _Closure) -> dict:
    if closure.tier == "self":
        closure.disclose("assurance_self", ASSURANCE_LABELS["self"])
    verdict = "HARD_ERROR" if closure.hard else ("PASS_WITH_DISCLOSURE" if closure.disclosures else "PASS")
    return {"schema_version": SCHEMA_VERSION, "verdict": verdict, "exit_code": 1 if closure.hard else 0,
            "assurance_tier": closure.tier,
            "assurance_label": ASSURANCE_LABELS.get(closure.tier, "監査なし"),
            "threat_model": THREAT_MODEL, "disclosure_count": len(closure.disclosures),
            "disclosures": closure.disclosures, "downgraded_claims": list(closure.downgrades.values()),
            "handoff_urls": sorted(closure.handoff_urls), "handoffs": closure.handoffs, "hard_errors": closure.hard,
            "warnings": closure.warnings}


def evaluate_closure(topic: Path, *, gear: int = 3, article_path: Path | None = None) -> dict:
    """最終の判定。保存した判定欄を信じず、原稿・台帳・実験・反証課題・受領証・盲検を、いまの記録から導き直す。

    HARD_ERROR（終了コード 1）: 原稿・台帳・実験の検査の失敗、未試行の高優先課題、根拠のない外因の主張、課題の削除と格下げ、
    降格する結論を持たない開示（dependent_claims が空・本文にも台帳にも無い）、open の懸念、Gear 3 の受領証・盲検・対立説明の欠落、
    nonce の不一致、監査後の束のずれ、採点後に変わった原稿、植えた誤りの見逃し、再試行が残る盲検、承認待ちのままの前提監査。
    PASS_WITH_DISCLOSURE（終了コード 0）: 上が無く、開示すべきことがある。根拠つきの外因の課題は、影響する結論だけを
    「未解決／判定不能」へ降格する。PASS（終了コード 0）: 上が無く、開示も無い。
    """
    if gear not in ledger.GEARS or type(gear) is not int:
        raise ValueError("gear は 1・2・3 のどれか")
    closure = _Closure()
    compiled = _safely(closure, "原稿", _check_article, topic, article_path)
    live = compiled["bundle_hashes"] if compiled else None
    for label, check, args in (("実験", _check_experiments, ()), ("反証課題", _check_open_tests, ()),
                               ("監査の受領証", _check_receipt, (gear, live)), ("盲検", _check_blind, (gear, live)),
                               ("対立説明", _check_rivals_present, (gear,)),
                               ("前提監査", _check_premise, ()), ("引き継ぎ", _check_handoffs, ()),
                               ("引用の開示", _citation_disclosures, (compiled,))):
        _safely(closure, label, check, topic, *args)
    return _finish(closure)


# ---------------------------------------------------------------------------
# 7. コマンドライン
# ---------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="前提監査・監査パック・盲検・反証課題・最終判定", allow_abbrev=False)
    sub = parser.add_subparsers(dest="command", required=True)

    def command(name: str, text: str, parent=sub) -> argparse.ArgumentParser:
        p = parent.add_parser(name, help=text, allow_abbrev=False)
        p.add_argument("topic", type=Path)
        return p

    p = command("premise", "前提監査を発動する")
    p.add_argument("--quote", required=True)
    p.add_argument("--refuting-fid", action="append", default=[], dest="refuting_fids")
    p.add_argument("--round", type=int, required=True, dest="round_completed")
    p.add_argument("--non-interactive", action="store_true")
    p.add_argument("--approved", action="store_true")
    p = command("pack", "監査パックを作る")
    p.add_argument("--article", type=Path)
    p.add_argument("--nonce")
    p = command("verify-pack", "監査役の返答を検証する")
    p.add_argument("--response-file", type=Path, required=True)
    p.add_argument("--article", type=Path)
    p = command("blind-generate", "盲検の 4 問を作る")
    p.add_argument("--spec-file", type=Path, required=True)
    p = command("blind-grade", "盲検を採点する")
    p.add_argument("--answers", required=True, help='JSON: {"q1_thesis":"A", ...}')
    p.add_argument("--attempt", type=int, default=1)
    p.add_argument("--article", type=Path, help="採点時の原稿（既定: <topic>/article.md。ハッシュを結果に刻む）")
    p = command("verdict", "最終の判定を出す")
    p.add_argument("--gear", type=int, default=3)
    p.add_argument("--article", type=Path)
    p.add_argument("--json", action="store_true")
    _add_open_test_parsers(sub)
    return parser


def _add_open_test_parsers(sub) -> None:
    group = sub.add_parser("open-test", help="反証課題", allow_abbrev=False).add_subparsers(dest="action", required=True)
    p = group.add_parser("register", allow_abbrev=False)
    p.add_argument("topic", type=Path)
    p.add_argument("--id", required=True, dest="test_id")
    p.add_argument("--description", required=True)
    p.add_argument("--priority", default="high", choices=OPEN_TEST_PRIORITIES)
    p.add_argument("--dependent-claim", action="append", default=[])
    p.add_argument("--target-url", action="append", default=[])
    p = group.add_parser("update", allow_abbrev=False)
    p.add_argument("topic", type=Path)
    p.add_argument("--id", required=True, dest="test_id")
    p.add_argument("--status", required=True, choices=OPEN_TEST_STATES)
    p.add_argument("--proof", help="JSON")
    p.add_argument("--resolved-fid", action="append", default=[])
    p.add_argument("--priority", choices=OPEN_TEST_PRIORITIES)
    p = group.add_parser("list", allow_abbrev=False)
    p.add_argument("topic", type=Path)


def _json_arg(text: str | None):
    return None if text is None else ledger.strict_json_loads(text)


def _read_json_file(path: Path) -> object:
    return ledger.strict_json_loads(Path(path).read_text(encoding="utf-8"))


def _cmd_premise(args: argparse.Namespace) -> dict:
    return run_premise_audit(args.topic, question_quote=args.quote, refuting_fids=args.refuting_fids,
                             round_completed=args.round_completed, interactive=not args.non_interactive,
                             user_approved=args.approved)


def _cmd_open_test(args: argparse.Namespace) -> object:
    if args.action == "register":
        return register_open_test(args.topic, test_id=args.test_id, description=args.description,
                                  priority=args.priority, dependent_claims=args.dependent_claim,
                                  target_urls=args.target_url)
    if args.action == "update":
        return update_open_test(args.topic, args.test_id, status=args.status, proof=_json_arg(args.proof),
                                resolved_fids=args.resolved_fid, priority=args.priority)
    return _read_open_tests(args.topic)


def _cmd_verdict(args: argparse.Namespace) -> dict:
    return evaluate_closure(args.topic, gear=args.gear, article_path=args.article)


_HANDLERS = {
    "premise": _cmd_premise,
    "pack": lambda a: create_audit_pack(a.topic, article_path=a.article, nonce=a.nonce),
    "verify-pack": lambda a: verify_audit_response(a.topic, _read_json_file(a.response_file), article_path=a.article),
    "blind-generate": lambda a: generate_blind_quiz(a.topic, spec=_read_json_file(a.spec_file)),
    "blind-grade": lambda a: grade_blind_quiz(a.topic, ledger.strict_json_loads(a.answers), attempt=a.attempt,
                                              article_path=a.article),
    "open-test": _cmd_open_test,
    "verdict": _cmd_verdict,
}


def _summary_lines(result: dict) -> list[str]:
    """判定の冒頭の要約。保証強度・開示・降格した結論・ユーザー向けの URL を、先に読めるようにする。"""
    lines = [f"判定: {result['verdict']}（終了コード {result['exit_code']}）",
             f"監査の保証強度: {result['assurance_label']}",
             "防げる脅威: " + "・".join(result["threat_model"]["defends_against"]),
             "防げない脅威: " + "・".join(result["threat_model"]["cannot_defend_against"]),
             f"開示 {result['disclosure_count']} 件"]
    lines += [f"  - {d['message']}" for d in result["disclosures"]]
    lines += [f"降格: {d['claim']} → {d['label']}" for d in result["downgraded_claims"]]
    lines += [f"手で当たる URL: {url}" for url in result["handoff_urls"]]
    lines += [f"HARD ERROR [{e['code']}] {e['message']}" for e in result["hard_errors"]]
    return [*lines, *[f"WARN {w}" for w in result["warnings"]]]


def _exit_code(command: str, result: object) -> int:
    if command == "verdict":
        return result["exit_code"]
    if isinstance(result, dict) and result.get("status") == "rejected":
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    try:
        result = _HANDLERS[args.command](args)
    except _CLI_ERRORS as exc:  # 手で壊れた記録でも、トレースバックでなく理由を出して終わる
        print(f"失敗: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    if args.command == "verdict" and not args.json:
        print("\n".join(_summary_lines(result)))
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return _exit_code(args.command, result)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
