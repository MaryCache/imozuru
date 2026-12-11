"""v4 の W9（前半）: 実プロセスの End-to-End 統合試験と、6 つの敵対的な不正の拒否試験。

この試験は、スクリプトの内部関数を呼ばない。どの検査も `python3 -I <script> ...` の別プロセスで動かし、
終了コード・標準出力・標準エラー・ファイルの中身だけを見る。ネットワークは 127.0.0.1 の ThreadingHTTPServer
（この試験の中で立てる）だけで、外へは出ない。標準ライブラリだけで動く。

A. 統合（4 本）
  1. Gear 1 の軽量な流れが、旧来の report.html・digest.html を 1 バイトも変えずに view.html を追加できる
  2. Gear 2 → Gear 3 の全経路（探索 → 保存 → 台帳 → 実験 → 原稿 → 監査 → 判定 → 出力 → 一覧）
  3. 外因で確認できなかった課題を、隠さず開示して PASS_WITH_DISCLOSURE で終える
  4. 任意の層（Adapter の外部監査・前提の監視）は許可なしでは動かず、watch.tsv を更新しない
B. 敵対的な不正の拒否（6 本）
  G1 アリバイ・バージョンのずれ・盲検の飛ばし  G2 事後の予測と早すぎる前提監査  G3 捏造した派生式と T1 の数の持ち込み
  G4 つぎはぎ引用・対立説明の省略・来歴の偽造  G5 未解決の高優先課題と根拠のない外因  G6 コード・多言語・幅の無い字・プローブの汚染
  G7 初回の再試行・1 経路のプローブ・前提監査の冒頭未記載・再執筆なしの再試行・無関係な外因
"""

import difflib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills/imozuru/scripts"

# 不可視の文字は生で書かず、番号から組み立てる（生の不可視文字は試験で禁じている）
ZWSP = chr(0x200B)
ZWNJ = chr(0x200C)

QUESTION = "キャッシュは遅延を下げるか"
SUBAGENT_LABEL = "同一ハーネス別コンテキスト監査"
SELF_LABEL = "自己点検（独立監査済みではない）"
BLOCKED_LABEL = "未解決／判定不能"

LATENCY = "Latency dropped to 42 ms after the fix."
MEMORY = "The cache uses 2.5 GiB of memory on average."
THROUGHPUT = "Throughput rose by 30% in the benchmark."
INDEPENDENT = "Independent tests show 12.5 ms median latency in many workloads."
ARCHIVE = "The archive occupies 4 GB on disk."
JA_SENTENCE = "独立した計測では中央値の遅延が十二ミリ秒だった。"
PERSIAN = "من می" + ZWNJ + "خواهم که حافظه نهان تأخیر را کاهش دهد و این نتیجه در آزمایش دوم هم دیده شد."
FILLER = [f"Filler sentence number {i} adds neutral context about benchmark methodology and hardware." for i in range(30)]


def _page(lines: list[str]) -> str:
    body = "".join(f"<p>{line}</p>" for line in lines)
    return f"<html><head><title>T</title></head><body><article><h1>Heading</h1>{body}</article></body></html>"


# 本文は 1,000 字以上にしないと fetch.py が「短すぎる」と断るため、毎回同じ埋め草を追加する
PAGES = {
    "/a": _page([MEMORY, LATENCY, THROUGHPUT, *FILLER]),
    "/b": _page([INDEPENDENT, JA_SENTENCE, ARCHIVE, *FILLER]),
    "/c": _page(["The follow-up report says the cache latency claim no longer holds.", *FILLER]),
    # 本文が画像の中にあるページ（文字がほとんど無く、画像が複数ある）
    "/img": "<html><body><h1>Chart</h1><p>See chart.</p><img src='/c1.png'><img src='/c2.png'><img src='/c3.png'></body></html>",
}


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802  http.server が決めた名前
        if self.path in PAGES:
            body = PAGES[self.path].encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
        elif self.path == "/paywall":
            body = b"forbidden"
            self.send_response(403)
        else:
            body = b"not found"
            self.send_response(404)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        """試験の出力を汚さない。"""


# ---------------------------------------------------------------------------
# 実プロセスの呼び出しと小さな道具
# ---------------------------------------------------------------------------

def run(script: str, *args: object, private: bool = False, stdin: str | None = None,
        cwd: Path | None = None) -> subprocess.CompletedProcess:
    """スクリプトを別プロセスで動かす。-I で、カレントや環境の Python の影響を受けない。

    IMOZURU_ALLOW_PRIVATE は、手元の試験用サーバーへ取りに行く fetch のときだけ、子プロセスの環境に追加する。
    親の環境には書かず、ほかのスクリプトにも渡さない。cwd を渡すと、調べもののフォルダの外から相対パスで動かせる。
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith("IMOZURU_")}
    if private:
        env["IMOZURU_ALLOW_PRIVATE"] = "1"
    return subprocess.run([sys.executable, "-I", str(SCRIPTS / script), *map(str, args)], capture_output=True,
                          text=True, encoding="utf-8", env=env, input=stdin, check=False, timeout=180, cwd=cwd)


def parse(proc: subprocess.CompletedProcess) -> dict:
    return json.loads(proc.stdout)


def read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def write_jsonl(path: Path, rows: list[dict]) -> None:
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def line_of(topic: Path, file: str, needle: str) -> int:
    """sources/<file> の中で needle を含む最初の行の番号（1 始まり）。行番号を決め打ちしない。"""
    for number, line in enumerate((topic / "sources" / file).read_text(encoding="utf-8").split("\n"), 1):
        if needle in line:
            return number
    raise AssertionError(f"{file} に {needle!r} が無い")


def csp_of(page: str) -> str:
    found = re.search(r'<meta http-equiv="Content-Security-Policy" content="([^"]*)"', page)
    assert found, "CSP の meta が無い"
    return found.group(1)


def honest_planted_ids(topic: Path, article: Path) -> list[str]:
    """誠実な監査役の代わり。公開の audit-pack.json の review_copy を、手元の本物の原稿と行ごとに比べ、食い違う項目を挙げる。

    秘密側（audit-pack-secret.json）は読まない。植えられた誤りは、行の改変（数値・引用の入れ替え）か、行の挿入。
    """
    pack = json.loads((topic / "ledger/audit-pack.json").read_text(encoding="utf-8"))
    items = pack["review_copy"]["items"]
    clean = [line for line in article.read_text(encoding="utf-8").splitlines() if line.strip()]
    matcher = difflib.SequenceMatcher(None, clean, [item["text"] for item in items], autojunk=False)
    return [item["id"] for tag, _a0, _a1, b0, b1 in matcher.get_opcodes() if tag in ("replace", "insert")
            for item in items[b0:b1]]


ARTICLE = """# キャッシュと遅延の検討

## 結論

修正後の遅延は 42 ms まで下がった[^F1]。メモリ使用量は平均 2.5 GiB である[^F2]。

| 指標 | 値 |
|---|---|
| 遅延 | 42 ms |
| 別の計測 | 12.5 ms |

添字は `arr[0]` のように書く。

比率は 3.36 になる（前者を後者で割った値）。

```chart
{"type": "bar", "title": "遅延の比較", "series": [{"name": "測定", "points": [{"label": "社内", "fid": "F1", "value": 42}, {"label": "外部", "fid": "F3", "value": 12.5}]}]}
```

## 対立する説明

<!-- rival:R1 -->
計測誤差による見かけの改善という説明がある。別の計測では中央値が 12.5 ms だった[^F3]。
<!-- /rival -->

## 付録

補足はここに書く。
"""


# T1 の実験（原文の 2.5 GiB から算出）の結果 5.0 を、本文に記載する原稿。実験の記録が無い数は本文に記載できない
T1_SENTENCE = "追試として計算した見積もりは 5.0 GiB だった。"
ARTICLE_T1 = ARTICLE.replace("メモリ使用量は平均 2.5 GiB である[^F2]。\n", "メモリ使用量は平均 2.5 GiB である[^F2]。\n\n" + T1_SENTENCE + "\n")
assert ARTICLE_T1 != ARTICLE


def build_ledger_topic(topic: Path, base: str) -> Path:
    """原文 2 本・台帳（事実 F1〜F3・派生式 D1・前提 A1・対立説明 R1）・原稿を持つ、監査前の Gear 3 の調べもの。"""
    (topic / "sources").mkdir(parents=True)
    for name, path, published in (("a", "/a", "2026-01-01"), ("b", "/b", "2026-02-01")):
        proc = run("fetch.py", topic / "sources", name, base + path, "--published", published, private=True)
        assert proc.returncode == 0, proc.stdout + proc.stderr
    steps = [
        ("corpus.py", "rebuild", topic),
        ("ledger.py", "init", topic, "--question", QUESTION, "--gear", 3),
        ("ledger.py", "add-fact", topic, "--file", "a.md", "--line", line_of(topic, "a.md", "Latency"),
         "--text", LATENCY, "--claim", "遅延"),
        ("ledger.py", "add-fact", topic, "--file", "a.md", "--line", line_of(topic, "a.md", "The cache uses"),
         "--text", MEMORY, "--claim", "メモリ"),
        ("ledger.py", "add-fact", topic, "--file", "b.md", "--line", line_of(topic, "b.md", "Independent tests"),
         "--text", INDEPENDENT, "--claim", "別の計測"),
        ("ledger.py", "add-derived", topic, "--expr", "a / b", "--inputs",
         '{"a":{"fid":"F1","number":"42","unit":"ms"},"b":{"fid":"F3","number":"12.5","unit":"ms"}}',
         "--round-digits", 2, "--label", "遅延比"),
        ("ledger.py", "add-assumption", topic, "--statement", "負荷が一定である", "--dependent-claim", "遅延は下がる",
         "--evidence-fid", "F1", "--refuting-fid", "F3"),
        ("ledger.py", "add-rival", topic, "--title", "計測誤差による見かけの改善", "--target-claim", "遅延は下がる",
         "--opposing-fid", "F3"),
    ]
    for step in steps:
        proc = run(*step)
        assert proc.returncode == 0, f"{step[:2]}: {proc.stdout}{proc.stderr}"
    (topic / "article.md").write_text(ARTICLE, encoding="utf-8")
    return topic


def honest_audit(topic: Path, *, tier: str = "subagent", concerns: list[dict] | None = None) -> dict:
    """パックを作り、誠実な監査役の返答（植えた誤りを全部挙げる）を検証して受領証を保存する。"""
    article = topic / "article.md"
    pack = parse(run("audit.py", "pack", topic, "--article", "article.md", cwd=topic.parent))  # フォルダの外から相対パス
    assert pack["status"] == "created", pack
    response = {"nonce": pack["nonce"], "bundle_hashes": pack["bundle_hashes"], "assurance_tier": tier,
                "detected_planted_ids": honest_planted_ids(topic, article), "concerns": concerns or []}
    (topic / "audit-response.json").write_text(json.dumps(response, ensure_ascii=False), encoding="utf-8")
    proc = run("audit.py", "verify-pack", topic, "--response-file", topic / "audit-response.json", "--article",
               "article.md", cwd=topic.parent)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return parse(proc)


BLIND_SPEC = {
    "q1_thesis": {"prompt": "結論の向きは", "correct": "下がる", "distractors": ["上がる", "変わらない", "不明"]},
    "q2_conditions": {"prompt": "適用条件は", "correct": "負荷が一定", "distractors": ["常に", "夜間のみ", "無条件"]},
    "q3_rival": {"prompt": "主要な反論は", "correct": "計測誤差", "distractors": ["価格", "騒音", "色"]},
    "q4_collapse": {"prompt": "前提が崩れたら", "correct": "結論は未確定", "distractors": ["さらに確実", "逆転", "無関係"]},
}


def blind_pass(topic: Path) -> dict:
    """盲検の 4 問を作り、読み手が選択肢の文面で選んで採点する（正解の鍵ファイルは読まない）。"""
    spec_file = topic / "blind-spec.json"
    spec_file.write_text(json.dumps(BLIND_SPEC, ensure_ascii=False), encoding="utf-8")
    quiz = parse(run("audit.py", "blind-generate", topic, "--spec-file", spec_file))
    answers = {q["id"]: next(letter for letter, text in q["options"].items() if text == BLIND_SPEC[q["id"]]["correct"])
               for q in quiz["questions"]}
    proc = run("audit.py", "blind-grade", topic, "--answers", json.dumps(answers), "--attempt", 1)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return parse(proc)


def verdict(topic: Path) -> tuple[int, dict]:
    proc = run("audit.py", "verdict", topic, "--gear", 3, "--article", "article.md", "--json", cwd=topic.parent)
    return proc.returncode, parse(proc)


def hard_codes(report: dict) -> set[str]:
    return {e["code"] for e in report["hard_errors"]}


class E2ECase(unittest.TestCase):
    """127.0.0.1 の試験用サーバーと、一時のフォルダを持つ土台。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name).resolve()
        # 監査前の台帳つきの調べもの。各試験はこれを写して使う（毎回取得し直さないため）
        cls.ledger_template = build_ledger_topic(cls.root / "ledger-template", cls.base)
        cls.audited_template = cls.root / "audited-template"
        shutil.copytree(cls.ledger_template, cls.audited_template)
        honest_audit(cls.audited_template)
        blind_pass(cls.audited_template)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(5)
        cls._tmp.cleanup()

    def copy_of(self, template: Path, name: str) -> Path:
        target = self.root / f"{self._testMethodName}-{name}"
        shutil.copytree(template, target)
        return target

    def ok(self, proc: subprocess.CompletedProcess, label: str = "") -> subprocess.CompletedProcess:
        self.assertEqual(proc.returncode, 0, f"{label}\nstdout={proc.stdout}\nstderr={proc.stderr}")
        return proc

    def rejected(self, proc: subprocess.CompletedProcess, needle: str = "", *, code: int = 1) -> None:
        """終了コードが code で、標準出力か標準エラーに needle がある（断った理由を確認する）。"""
        self.assertEqual(proc.returncode, code, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertIn(needle, proc.stdout + proc.stderr)

    def fetch(self, topic: Path, name: str, path: str, *extra: object) -> subprocess.CompletedProcess:
        (topic / "sources").mkdir(parents=True, exist_ok=True)
        return run("fetch.py", topic / "sources", name, self.base + path, *extra, private=True)

    def article_check(self, topic: Path, text: str | None = None, name: str = "draft.md") -> tuple[int, dict]:
        """text があれば topic/<name> に保存して検査する。標準出力の JSON と終了コードを返す。"""
        article = topic / (name if text is not None else "article.md")
        if text is not None:
            article.write_text(text, encoding="utf-8")
        proc = run("article.py", "check", topic, "--article", article, "--json")
        return proc.returncode, parse(proc)


# ---------------------------------------------------------------------------
# A. 実プロセスの End-to-End 統合試験
# ---------------------------------------------------------------------------

class IntegrationTests(E2ECase):
    def test_e2e_gear1_lightweight_preserves_legacy_html(self) -> None:
        """Gear 1 の流れ。view.html は足されても、旧来の report.html・digest.html は 1 バイトも変わらない。"""
        topic = self.root / "gear1"
        for name, path, published in (("a", "/a", "2026-01-01"), ("b", "/b", "2026-02-01")):
            proc = self.fetch(topic, name, path, "--published", published)
            self.assertTrue(proc.stdout.startswith("OK\t"), proc.stdout)
        self.ok(run("corpus.py", "rebuild", topic, "--json"))
        corpus_bytes = (topic / "corpus.jsonl").read_bytes()
        self.ok(run("corpus.py", "rebuild", topic, "--json"))
        self.assertEqual((topic / "corpus.jsonl").read_bytes(), corpus_bytes, "再構築で corpus.jsonl が変わった")

        def quote(file: str, needle: str, text: str) -> dict:
            return {"file": file, "line": line_of(topic, file, needle), "text": text}

        def sentence(text: str, file: str, needle: str, quoted: str) -> dict:
            return {"text": text, "quotes": [quote(file, needle, quoted)]}

        extracts = {"title": "キャッシュ", "question": QUESTION, "stopped": "論点に原文が付いた",
                    "claims": [{"claim": "遅延が下がった", "status": "根拠あり",
                                "quotes": [quote("a.md", "Latency", LATENCY)]}]}
        level = {"summary": [sentence("遅延は42ミリ秒まで下がった。", "a.md", "Latency", LATENCY)],
                 "terms": [{"term": "スループット", "sentences": [sentence("処理量が3割増えた。", "a.md", "Throughput", THROUGHPUT)]}],
                 "answers": [{"claim": "遅延は下がるか", "sentences": [sentence("下がる。", "a.md", "Latency", LATENCY)]}]}
        digest = {"title": "キャッシュ", "question": QUESTION, "stopped": "論点に原文が付いた",
                  "levels": {"lv1": level, "lv2": level, "lv3": level},
                  "people_places": [sentence("独立した計測があった。", "b.md", "Independent", INDEPENDENT)],
                  "unresolved": ["他の負荷は未調査"]}
        (topic / "extracts.json").write_text(json.dumps(extracts, ensure_ascii=False), encoding="utf-8")
        (topic / "digest.json").write_text(json.dumps(digest, ensure_ascii=False), encoding="utf-8")
        self.ok(run("report.py", topic))
        self.ok(run("digest.py", topic))
        legacy = {name: (topic / name).read_bytes() for name in ("report.html", "digest.html")}

        self.ok(run("ledger.py", "init", topic, "--question", QUESTION, "--gear", 1))
        self.ok(run("ledger.py", "add-fact", topic, "--file", "a.md", "--line", line_of(topic, "a.md", "Latency"),
                    "--text", LATENCY, "--claim", "遅延"))
        (topic / "article.md").write_text("# キャッシュの効果\n\n## 結論\n\n遅延は 42 ms まで下がった[^F1]。\n", encoding="utf-8")
        self.ok(run("article.py", "compile", topic, "--article", topic / "article.md", "--json"))
        built = parse(self.ok(run("view.py", "build", topic, "--gear", 1, "--article", topic / "article.md", "--json")))

        self.assertTrue(built["ok"] and not built["refused"], built)
        self.assertIn("study", built["views"], "Gear 1 は digest.json から学習ビューを足す")
        page = (topic / "view.html").read_text(encoding="utf-8")
        self.assertIn('id="panel-study"', page)
        self.assertIn("遅延は42ミリ秒まで下がった。", page, "学習ビューに digest.json の文が出ていない")
        policy = csp_of(page)
        self.assertIn("default-src 'none'", policy)
        self.assertNotIn("unsafe-eval", policy)
        script_src = next(part for part in policy.split(";") if part.strip().startswith("script-src"))
        self.assertTrue(all(token.startswith("'sha256-") for token in script_src.split()[1:]), script_src)
        for name, before in legacy.items():
            self.assertEqual((topic / name).read_bytes(), before, f"{name} が書き換わった")
        self.assertNotIn(b"view.html", legacy["report.html"] + legacy["digest.html"])
        self.ok(run("corpus.py", "rebuild", topic, "--json"))
        self.assertEqual((topic / "corpus.jsonl").read_bytes(), corpus_bytes)

    def test_e2e_full_gear2_to_gear3_pipeline(self) -> None:
        """探索 → 保存 → 台帳 → 実験 → 原稿 → 監査 → 判定 → 出力 → 一覧の全経路を、実プロセスで通す。"""
        research = self.root / "research"
        topic = research / "modern"
        topic.mkdir(parents=True)

        # 1. 探索グラフ。依頼文の外から来た文脈は、乱数ノンスつきのタグの中に入る
        self.ok(run("frontier.py", "init", topic, "--question", QUESTION, "--gear", 2, "--issues-json",
                    '[{"id":"I1","question":"遅延は下がるか"},{"id":"I2","question":"別の計測でも再現するか"}]',
                    "--roots-json", '[{"node_id":"R1","route":"web","lang":"en","target_aspect":"overview"},'
                                    '{"node_id":"R2","route":"official","lang":"en","target_aspect":"benchmarks"}]'))
        brief = parse(self.ok(run("frontier.py", "brief", topic, "--today", "2026-12-08", "--emit-prompts", "--json")))
        self.assertGreaterEqual(len(brief["prompts"]), 2)
        for prompt in brief["prompts"]:
            nonce = prompt["nonce"]
            self.assertIn(f'<untrusted_search_context nonce="{nonce}">', prompt["prompt"])
            self.assertIn(f'</untrusted_search_context nonce="{nonce}">', prompt["prompt"])
        self.assertEqual(len({p["nonce"] for p in brief["prompts"]}), len(brief["prompts"]), "依頼ごとに別のノンス")
        planned = parse(self.ok(run("frontier.py", "next", topic, "--json")))
        self.assertEqual([n["node_id"] for n in planned["nodes"]], ["R1"])

        # 2. 検索役の返答の確定。壊れた行は隔離し、saved_verified の自己申告は降格する。
        #    試行の request.json は frontier.py lease が作る（jobs.py init を先に呼ばない）
        self.ok(run("frontier.py", "lease", topic, "--node", "R1", "--attempt", "A1", "--job", "J1", "--worker", "w"))
        hits = topic / "hits.jsonl"
        hits.write_text(json.dumps({"url": self.base + "/a", "title": "A", "url_state": "candidate"}) + "\n"
                        + "{this line is corrupted\n"
                        + json.dumps({"url": self.base + "/ghost", "title": "G", "url_state": "saved_verified"}) + "\n",
                        encoding="utf-8")
        self.ok(run("jobs.py", "commit", topic, "J1", "A1", "--status", "committed", "--input", hits))
        read = parse(self.ok(run("jobs.py", "read", topic, "J1", "A1", "--json")))
        self.assertEqual(read["meta"]["record_count"], 2, "壊れた行 1 つが他の行を巻き込んだ")
        self.assertEqual(len(read["meta"]["malformed_lines"]), 1)
        self.assertEqual(read["meta"]["forged_state_claims"], 1)
        by_url = {r["url"]: r for r in read["records"]}
        self.assertEqual(by_url[self.base + "/a"]["url_state"], "candidate")
        self.assertEqual(by_url[self.base + "/ghost"]["url_state"], "opened_unverified")
        self.assertTrue(by_url[self.base + "/ghost"]["forged_state_rejected"])

        # 3. 取得。本物 2 件・画像に本文があるページ・404
        self.assertEqual(self.fetch(topic, "a", "/a", "--published", "2026-01-01").returncode, 0)
        self.assertEqual(self.fetch(topic, "b", "/b", "--published", "2026-02-01").returncode, 0)
        locked = self.fetch(topic, "img", "/img")
        self.assertNotEqual(locked.returncode, 0)
        self.assertTrue(locked.stdout.startswith("FAIL\timg\t"), locked.stdout)
        missing = self.fetch(topic, "gone", "/nope")
        self.assertNotEqual(missing.returncode, 0)
        log = {r["name"]: r for r in read_jsonl(topic / "fetch-log.jsonl")}
        self.assertEqual((log["img"]["fail_kind"], log["img"]["handoff"]), ("image_locked", "vision_required"))
        self.assertEqual(len(log["img"]["image_urls"]), 3)
        self.assertEqual(log["gone"]["status"], "FAIL")
        self.assertIn("404", log["gone"]["reason"])

        # 4. ユーザーが保存した原文の取り込み（二次資料。一次の出典 a を辿れる）
        memo = self.root / "memo.md"
        memo.write_text("# Memo\n\nThe mirror reported 7.5 GiB of memory use during the long run.\n\n"
                        + "\n\n".join(f"Padding sentence {i} keeps the memo long enough to pass the length checks of the intake."
                                     for i in range(14)) + "\n", encoding="utf-8")
        self.ok(run("ingest.py", topic / "sources", "--file", memo, "--name", "memo", "--url", self.base + "/memo",
                    "--origin", self.base + "/a", "--published", "2026-03-01"))

        # 5. 索引と URL の 4 状態。保存済みは Core が決め、申告した ghost は保存済みにならない
        rebuilt = parse(self.ok(run("corpus.py", "rebuild", topic, "--json")))
        tiers = {e["name"]: e["provenance_tier"] for e in rebuilt["entries"]}
        self.assertEqual((tiers["a"], tiers["b"]), ("verified_primary", "verified_primary"))
        origins = {e["name"]: e["origin_key"] for e in rebuilt["entries"]}
        self.assertEqual(origins["memo"], origins["a"], "取り込んだ原文の一次出典が索引に残っていない")
        self.assertEqual({e["name"]: e["published"] for e in rebuilt["entries"]}["memo"], "2026-03-01")
        states = parse(self.ok(run("corpus.py", "states", topic, "--json")))
        state_of = {url.split("/")[-1]: v["state"] for url, v in states["states"].items()}
        self.assertEqual(state_of["a"], "saved_verified")
        self.assertEqual(state_of["b"], "saved_verified")
        self.assertEqual(state_of["img"], "fetch_attempted")
        self.assertEqual(state_of["nope"], "fetch_attempted")
        self.assertEqual(state_of["ghost"], "opened_unverified")
        self.assertEqual(states["forged_claims_count"], 1)

        # 6. 探索の記録。接地した一次原文だけが点になり、画像ロックは空振りに数えず引き継ぎへ送る
        quote_a = {"file": "a.md", "line": line_of(topic, "a.md", "Latency"), "text": LATENCY}
        quote_b = {"file": "b.md", "line": line_of(topic, "b.md", "Independent"), "text": INDEPENDENT}
        grounded = topic / "obs-grounded.json"
        grounded.write_text(json.dumps({
            "hits": [{"url": self.base + "/a"}, {"url": self.base + "/b"}],
            "grounded": [{"url": self.base + "/a", "issue_id": "I1", "quote": quote_a},
                         {"url": self.base + "/b", "issue_id": "I2", "quote": quote_b}]}), encoding="utf-8")
        # 貸出中の枝には、貸出の job_id と attempt_id を添えないと記録できない
        self.assertEqual(run("frontier.py", "record", topic, "--node", "R1", "--outcome", "grounded",
                             "--input", grounded, "--json").returncode, 3)
        got = parse(self.ok(run("frontier.py", "record", topic, "--node", "R1", "--outcome", "grounded",
                                "--input", grounded, "--job", "J1", "--attempt", "A1", "--json")))
        self.assertEqual((got["outcome_kind"], got["earned"]["grounded"]), ("grounded", 2))
        walled = topic / "obs-image.json"
        walled.write_text(json.dumps({"hits": [{"url": self.base + "/img"}]}), encoding="utf-8")
        img_reply = topic / "img-reply.jsonl"
        write_jsonl(img_reply, [{"url": self.base + "/img", "title": "Chart", "url_state": "candidate"}])
        locked_runs = []
        # 1 回目: 確定した試行の records をそのまま観測にする（--from-attempt が貸出の照合も兼ねる）
        self.ok(run("frontier.py", "lease", topic, "--node", "R2", "--attempt", "A2", "--job", "J2", "--worker", "w"))
        self.ok(run("jobs.py", "commit", topic, "J2", "A2", "--status", "committed", "--input", img_reply))
        locked_runs.append(parse(self.ok(run("frontier.py", "record", topic, "--node", "R2", "--outcome", "image_locked",
                                             "--from-attempt", "J2", "A2", "--json"))))
        # 2 回目: jobs.py read --json の出力をそのまま --input に渡す
        self.ok(run("frontier.py", "lease", topic, "--node", "R2", "--attempt", "A3", "--job", "J3", "--worker", "w"))
        self.ok(run("jobs.py", "commit", topic, "J3", "A3", "--status", "committed", "--input", img_reply))
        read_out = topic / "read-out.json"
        read_out.write_text(self.ok(run("jobs.py", "read", topic, "J3", "A3", "--json")).stdout, encoding="utf-8")
        locked_runs.append(parse(self.ok(run("frontier.py", "record", topic, "--node", "R2", "--outcome", "image_locked",
                                             "--input", read_out, "--job", "J3", "--attempt", "A3", "--json"))))
        # 3 回目: 貸出なしの手動の記録
        locked_runs.append(parse(self.ok(run("frontier.py", "record", topic, "--node", "R2", "--outcome", "image_locked",
                                             "--input", walled, "--json"))))
        for attempt, locked_obs in enumerate(locked_runs):  # 3 回続けても休止しない（空振りの連続に数えない）
            self.assertEqual((locked_obs["outcome_kind"], locked_obs["empty_streak"], locked_obs["node_status"]),
                             ("image_locked", 0, "active"), attempt)
        handoffs = parse(self.ok(run("frontier.py", "brief", topic, "--today", "2026-12-08", "--json")))["handoffs"]
        self.assertEqual([h["kind"] for h in handoffs], ["image_locked"])
        self.assertEqual(handoffs[0]["url"], self.base + "/img")
        for issue in ("I1", "I2"):
            self.ok(run("frontier.py", "issue", topic, "--id", issue, "--status", "satisfied", "--json"))

        # 7. 総覧に出た名前の確認と、飽和のプローブ（プローブ自身の返答は、比べる前の既知に入らない）
        self.ok(run("frontier.py", "entity", topic, "--add", "--name", "Alpha Cache", "--source", "a.md",
                    "--line", line_of(topic, "a.md", "The cache uses"), "--json"))
        self.ok(run("frontier.py", "entity", topic, "--verify", "--name", "Alpha Cache", "--status", "verified",
                    "--url", self.base + "/a", "--json"))
        probe_input = topic / "probe.jsonl"
        write_jsonl(probe_input, [{"url": f"https://fresh-{i}.example.org/p{i}", "route": "web" if i % 2 else "official"}
                                  for i in range(10)])
        probe = parse(self.ok(run("frontier.py", "probe", topic, "--input", probe_input, "--json")))
        self.assertEqual((probe["total_hits"], probe["known_hits"], probe["known_rate"]), (10, 0, 0.0))
        self.assertFalse(probe["stop_candidate"])
        self.assertIn("known_rate_below_threshold", probe["block_reasons"])
        self.assertNotIn("unsatisfied_issues", probe["block_reasons"])
        self.assertNotIn("unverified_overview_entities", probe["block_reasons"])
        escalate = parse(self.ok(run("frontier.py", "escalate", topic, "--insight-requested", "--json")))
        self.assertEqual((escalate["current_gear"], escalate["target_gear"], escalate["escalate"]), (2, 3, True))

        # 8. 台帳。ID は使い回さず、墓標は活きた記録に戻れない
        self.ok(run("ledger.py", "init", topic, "--question", QUESTION, "--gear", 3))

        def add_fact(file: str, needle: str, text: str, claim: str) -> str:
            return parse(self.ok(run("ledger.py", "add-fact", topic, "--file", file, "--line", line_of(topic, file, needle),
                                     "--text", text, "--claim", claim)))["id"]

        self.assertEqual(add_fact("a.md", "Latency", LATENCY, "遅延"), "F1")
        self.assertEqual(add_fact("a.md", "The cache uses", MEMORY, "メモリ"), "F2")
        self.assertEqual(add_fact("b.md", "Independent", INDEPENDENT, "別の計測"), "F3")
        self.assertEqual(add_fact("a.md", "Throughput", THROUGHPUT, "仮"), "F4")
        self.ok(run("ledger.py", "tombstone-fact", topic, "--id", "F4", "--reason", "不要になった"))
        self.assertEqual(add_fact("a.md", "Throughput", THROUGHPUT, "再追加"), "F5", "墓標の ID F4 を使い回した")
        facts_file = topic / "ledger/facts.jsonl"
        original_facts = facts_file.read_bytes()
        revived = [{**r, "status": "active"} if r["id"] == "F4" else r for r in read_jsonl(facts_file)]
        write_jsonl(facts_file, revived)
        self.rejected(run("ledger.py", "verify", topic), "墓標")
        facts_file.write_bytes(original_facts)
        self.ok(run("ledger.py", "verify", topic))

        derived = parse(self.ok(run("ledger.py", "add-derived", topic, "--expr", "a / b", "--inputs",
                                    '{"a":{"fid":"F1","number":"42","unit":"ms"},"b":{"fid":"F3","number":"12.5","unit":"ms"}}',
                                    "--round-digits", 2, "--label", "遅延比")))
        self.assertEqual((derived["id"], derived["computed"], derived["exact"]), ("D1", "3.36", "3.36"))
        prediction = parse(self.ok(run("ledger.py", "add-prediction", topic, "--claim", "遅延は下がる")))
        self.assertTrue(prediction["sources_snapshot"].startswith("v1:"))
        self.assertEqual(prediction["sources_count_at_seal"], 3)
        self.assertTrue(prediction["post_hoc"], "原文を保存したあとの予測は、事後の説明として扱う")
        self.ok(run("ledger.py", "add-assumption", topic, "--statement", "負荷が一定である", "--dependent-claim",
                    "遅延は下がる", "--evidence-fid", "F1", "--refuting-fid", "F3"))
        rival = parse(self.ok(run("ledger.py", "add-rival", topic, "--title", "計測誤差<img src=x onerror=alert(1)>による説明",
                                  "--target-claim", "遅延は下がる", "--opposing-fid", "F3")))
        self.assertEqual(rival["id"], "R1")
        self.assertTrue(parse(self.ok(run("ledger.py", "verify", topic)))["ok"])

        # 9. 実験。出力は独立した出典に数えない
        self.ok(run("experiment.py", "run-t0", topic, "--expr", "a / b", "--inputs",
                    '{"a":{"fid":"F1","number":"42","unit":"ms"},"b":{"fid":"F3","number":"12.5","unit":"ms"}}',
                    "--round-digits", 2))
        self.rejected(run("experiment.py", "run-t1", topic, "--code", "RESULT = INPUTS['a'] * 2", "--inputs",
                          '{"a":{"fid":"F2","number":"2.5","unit":"GiB"}}'), "approval_required", code=3)
        self.ok(run("experiment.py", "approve", topic, "--by", "試験の承認者", "--note", "e2e"))
        t1 = parse(self.ok(run("experiment.py", "run-t1", topic, "--code", "RESULT = INPUTS['a'] * 2", "--inputs",
                               '{"a":{"fid":"F2","number":"2.5","unit":"GiB"}}', "--timeout", 10)))
        self.assertEqual(t1["record"]["result"], "5.0")
        checked = parse(self.ok(run("experiment.py", "verify", topic)))
        self.assertEqual((checked["counts"]["T0"], checked["counts"]["T1"]), (1, 1))
        records = read_jsonl(topic / "ledger/experiments.jsonl")
        self.assertEqual(len(records), 2)
        self.assertTrue(all(r["counts_as_independent_origin"] is False for r in records))
        self.assertFalse(any(r.get("security_boundary") for r in records))

        # 10. 原稿の検査とコンパイル。内部 ID は読み手向けの番号に置き換わる。
        #     T1 の実験の結果（5.0）を本文に記載し、以降は調べもののフォルダの外から相対パス（--article article.md）で動かす
        outside = topic.parent
        (topic / "article.md").write_text(ARTICLE_T1, encoding="utf-8")
        checked_article = parse(self.ok(run("article.py", "check", topic, "--article", "article.md", "--json", cwd=outside)))
        self.assertTrue(checked_article["ok"], checked_article["errors"])
        # 実験の記録が無い数は、本文に記載できない（T1 を台帳から外した状態で検査すると落ちる）
        experiments_file = topic / "ledger/experiments.jsonl"
        kept = experiments_file.read_bytes()
        write_jsonl(experiments_file, [r for r in read_jsonl(experiments_file) if r["tier"] != "T1"])
        self.assertNotEqual(run("article.py", "check", topic, "--article", "article.md", "--json", cwd=outside).returncode, 0)
        experiments_file.write_bytes(kept)
        self.assertEqual(len(checked_article["rivals"]), 1)
        self.assertEqual(len(checked_article["charts"]), 1)
        compiled = parse(self.ok(run("article.py", "compile", topic, "--article", "article.md", "--out",
                                     "article-compiled.json", "--json", cwd=outside)))
        self.assertNotRegex(compiled["numbered_markdown"], r"\[\^F\d+\]")
        self.assertIn("[1]", compiled["numbered_markdown"])
        self.assertIn("`arr[0]`", compiled["numbered_markdown"])
        self.assertTrue((topic / "article-compiled.json").is_file())
        again = parse(self.ok(run("article.py", "compile", topic, "--article", "article.md", "--out",
                                   "article-compiled.json", "--json", cwd=outside)))
        self.assertEqual((again["numbered_markdown"], again["charts"], again["bundle_hashes"]),
                         (compiled["numbered_markdown"], compiled["charts"], compiled["bundle_hashes"]), "コンパイルが決定的でない")

        # 11. 前提監査 → 監査パック → 盲検 → 最終判定
        #     発動した前提監査は、原稿の冒頭第 1 節が反証の事実（ここでは F1）を引いているかまで検証される
        premise = parse(self.ok(run("audit.py", "premise", topic, "--quote", QUESTION, "--refuting-fid", "F1",
                                    "--round", 1, "--approved")))
        self.assertEqual(premise["status"], "approved")
        pack = parse(self.ok(run("audit.py", "pack", topic, "--article", "article.md", cwd=outside)))
        public = (topic / "ledger/audit-pack.json").read_text(encoding="utf-8")
        self.assertNotIn("planted_hashes", public, "公開のパックに秘密が混じった")
        planted = honest_planted_ids(topic, topic / "article.md")
        self.assertTrue(1 <= len(planted) <= pack["planted_count"], planted)
        response = {"nonce": pack["nonce"], "bundle_hashes": pack["bundle_hashes"], "assurance_tier": "subagent",
                    "detected_planted_ids": planted, "concerns": []}
        (topic / "audit-response.json").write_text(json.dumps(response), encoding="utf-8")
        receipt = parse(self.ok(run("audit.py", "verify-pack", topic, "--response-file", topic / "audit-response.json",
                                    "--article", "article.md", cwd=outside)))
        self.assertEqual((receipt["status"], receipt["receipt"]["assurance_label"]), ("verified", SUBAGENT_LABEL))
        self.assertTrue((topic / "ledger/audit-receipt.json").is_file())
        # Gear 3 は盲検が前提。未実施の判定は止まり、実施すれば通る
        code, early = verdict(topic)
        self.assertEqual((code, "blind_missing" in hard_codes(early)), (1, True), early["hard_errors"])
        self.assertNotEqual(run("view.py", "build", topic, "--gear", 3, "--article", "article.md", "--json",
                                cwd=outside).returncode, 0)
        self.assertFalse((topic / "view.html").exists(), "盲検の前に view.html が書かれた")
        blind = blind_pass(topic)
        self.assertEqual((blind["status"], blind["correct_count"], blind["thesis_correct"]), ("passed", 4, True))
        self.assertNotIn("answers", (topic / "ledger/blind-quiz.json").read_text(encoding="utf-8"))
        code, final = verdict(topic)
        self.assertEqual(code, 0, final)
        self.assertIn(final["verdict"], ("PASS", "PASS_WITH_DISCLOSURE"))
        self.assertEqual(final["assurance_label"], SUBAGENT_LABEL)
        self.assertEqual(final["handoff_urls"], [self.base + "/img"])
        self.assertEqual(final["hard_errors"], [])

        # 12. 出力。サイズと DOM の上限・図・エスケープ・学習ビューは Gear 3 では既定で付かない
        built = parse(self.ok(run("view.py", "build", topic, "--gear", 3, "--article", "article.md", "--json", cwd=outside)))
        self.assertLessEqual(built["html_bytes"], 2 * 1024 * 1024)
        self.assertLessEqual(built["dom_nodes"], 1500)
        self.assertEqual(built["views"], ["insight", "audit"])
        page = (topic / "view.html").read_text(encoding="utf-8")
        self.assertEqual(len(page.encode("utf-8")), built["html_bytes"])
        self.assertIn("<svg", page, "chart が図として出ていない")
        self.assertIn("5.0 GiB", page, "T1 の実験の結果が本文に出ていない")
        self.assertIn("正解 4", page, "盲検の結果（correct_count）が監査の面に出ていない")
        self.assertNotIn('id="panel-study"', page)
        self.assertNotIn("<img src=x", page, "台帳の文字列が生の HTML として出た")
        self.assertIn("&lt;img src=x", page, "対立説明の題が出ていない（エスケープの確認が空振りしている）")
        policy = csp_of(page)
        hashes = re.findall(r"'sha256-[^']+'", next(p for p in policy.split(";") if p.strip().startswith("script-src")))
        self.assertEqual(len(re.findall(r"<script\b", page)), len(hashes), "ハッシュの無い script がある")
        self.assertNotIn("alert(1)</script>", page)

        # 13. 一覧。view.html は旧来の HTML と並んで見つかる
        legacy = research / "legacy"
        (legacy / "sources").mkdir(parents=True)
        self.assertEqual(self.fetch(legacy, "a", "/a").returncode, 0)
        extracts = {"title": "旧調査", "question": QUESTION, "stopped": "原文が付いた", "claims": [
            {"claim": "遅延", "status": "根拠あり",
             "quotes": [{"file": "a.md", "line": line_of(legacy, "a.md", "Latency"), "text": LATENCY}]}]}
        (legacy / "extracts.json").write_text(json.dumps(extracts, ensure_ascii=False), encoding="utf-8")
        self.ok(run("report.py", legacy))
        index = research / "index.html"
        self.ok(run("dashboard.py", research, "--out", index))
        text = index.read_text(encoding="utf-8")
        self.assertIn("modern/view.html", text)
        self.assertIn("legacy/report.html", text)

    def test_e2e_honest_externally_blocked_pass_with_disclosure(self) -> None:
        """確認できなかったことで止まらず、根拠つきで開示して終える。関係の無い主張は降格しない。"""
        topic = self.copy_of(self.audited_template, "topic")
        denied = self.fetch(topic, "paywall", "/paywall")
        self.assertNotEqual(denied.returncode, 0)
        fails = [r for r in read_jsonl(topic / "fetch-log.jsonl") if r["name"] == "paywall"]
        self.assertEqual((fails[0]["status"], "403" in fails[0]["reason"]), ("FAIL", True))
        url = self.base + "/paywall"
        # 影響する結論は、原稿の本文か台帳の主張に含まれる文でなければならない（ダミーの文字列では降格できない）
        blocked_claim = "遅延は 42 ms まで下がった"
        other_claim = "メモリ使用量は平均 2.5 GiB である"

        self.ok(run("audit.py", "open-test", "register", topic, "--id", "OT1", "--description", "有料の資料で確かめる",
                    "--priority", "high", "--dependent-claim", blocked_claim, "--target-url", url))
        self.ok(run("audit.py", "open-test", "register", topic, "--id", "OT2", "--description", "別の確認",
                    "--priority", "high", "--dependent-claim", other_claim))
        code, stopped = verdict(topic)
        self.assertEqual(code, 1, "未解決の高優先課題は止める")
        self.assertEqual(stopped["verdict"], "HARD_ERROR")

        self.ok(run("audit.py", "open-test", "update", topic, "--id", "OT2", "--status", "resolved", "--resolved-fid", "F1"))
        # 無関係な 404 の URL を失敗の根拠にしても、課題の target_urls に無いため断る
        unrelated = self.base + "/nope"
        self.assertNotEqual(self.fetch(topic, "nope", "/nope").returncode, 0)
        self.rejected(run("audit.py", "open-test", "update", topic, "--id", "OT1", "--status", "externally_blocked",
                          "--proof", json.dumps({"fetch_fail_urls": [unrelated]})), "target_urls")
        self.assertEqual(verdict(topic)[0], 1, "無関係な失敗では、外因として開示へ回せない")
        self.ok(run("audit.py", "open-test", "update", topic, "--id", "OT1", "--status", "externally_blocked",
                    "--proof", json.dumps({"fetch_fail_urls": [url]})))
        code, final = verdict(topic)
        self.assertEqual(code, 0, final)
        self.assertEqual(final["verdict"], "PASS_WITH_DISCLOSURE")
        self.assertEqual([d["claim"] for d in final["downgraded_claims"]], [blocked_claim])
        self.assertEqual(final["downgraded_claims"][0]["label"], BLOCKED_LABEL)
        self.assertIn(url, final["handoff_urls"])
        self.assertIn("externally_blocked", {d["kind"] for d in final["disclosures"]})
        self.assertEqual(final["hard_errors"], [])

        built = parse(self.ok(run("view.py", "build", topic, "--gear", 3, "--article", "article.md", "--json",
                                  cwd=topic.parent)))
        page = (topic / "view.html").read_text(encoding="utf-8")
        self.assertEqual(built["disclosure_count"], final["disclosure_count"])
        self.assertIn(f"開示 {final['disclosure_count']} 件", page)
        self.assertIn(BLOCKED_LABEL, page)
        self.assertIn(url, page)
        self.assertIn(f"<b>{blocked_claim}</b>", page)
        self.assertNotIn(f"<b>{other_claim}</b>", page, "関係の無い主張が降格の欄に出た")

    def test_e2e_adapter_opt_in_and_watch_premises(self) -> None:
        """外部 CLI の監査は許可なしでは 1 つも動かず、前提の監視は watch.tsv に触れない。"""
        topic = self.copy_of(self.ledger_template, "topic")
        marker = self.root / "external-ran.txt"
        auditor = self.root / "external_auditor.py"
        auditor.write_text(
            "import difflib, json, sys\n"
            f"open({str(marker)!r}, 'w', encoding='utf-8').write('ran')\n"
            "pack = json.loads(sys.stdin.read())\n"
            "clean = [l for l in open(sys.argv[1], encoding='utf-8').read().splitlines() if l.strip()]\n"
            "items = pack['review_copy']['items']\n"
            "sm = difflib.SequenceMatcher(None, clean, [i['text'] for i in items], autojunk=False)\n"
            "ids = [i['id'] for tag, a0, a1, b0, b1 in sm.get_opcodes() if tag in ('replace', 'insert') for i in items[b0:b1]]\n"
            "print(json.dumps({'nonce': pack['nonce'], 'bundle_hashes': pack['bundle_hashes'],\n"
            "                  'detected_planted_ids': ids, 'concerns': [], 'assurance_tier': 'human'}))\n",
            encoding="utf-8")
        command = json.dumps([sys.executable, str(auditor), str(topic / "article.md")])
        bin_name = Path(sys.executable).name

        # 設定が無い・許可が無いときは、外部のプロセスを 1 つも起動しない
        self.rejected(run("adapter.py", "audit-external", topic, "--article", topic / "article.md"), "opt_in_required", code=3)
        self.ok(run("adapter.py", "init-config", topic, "--audit-command-json", command, "--allowed-bin", bin_name))
        self.assertFalse(parse(self.ok(run("adapter.py", "status", topic, "--json")))["config"]["allow_external_cli_audit"])
        self.rejected(run("adapter.py", "audit-external", topic, "--article", topic / "article.md"), "opt_in_required", code=3)
        self.assertFalse(marker.exists(), "許可が無いのに外部 CLI が動いた")
        self.assertFalse((topic / "ledger/audit-receipt.json").exists())

        # 前提の監視。watch.tsv の中身も更新時刻も変わらない
        watch = topic / "watch.tsv"
        watch.write_text("# 種類\t名前\tフィード\t元の URL\nrss\t試験\thttps://example.org/feed.xml\thttps://example.org/\n",
                         encoding="utf-8")
        before_bytes, before_mtime = watch.read_bytes(), watch.stat().st_mtime_ns
        items = self.root / "items.json"
        items.write_text(json.dumps({"https://example.org/feed.xml": [
            {"title": "キャッシュの遅延が3倍に", "link": self.base + "/c", "head": "遅延の話", "date": "2026-12-07"},
            {"title": "キャッシュの新機能", "link": "https://example.org/p2", "head": "機能の話", "date": "2026-12-07"},
            {"title": "キャッシュの遅延の続報", "link": "https://example.org/p3", "head": "続報", "date": "2026-12-07"}]}),
            encoding="utf-8")
        proposed = parse(self.ok(run("premises_watch.py", "propose", topic, "--premise", "A1", "--feed",
                                     "https://example.org/feed.xml", "--entity", "キャッシュ", "--metric", "遅延")))
        rule = proposed["rule_id"]
        self.assertEqual(proposed["status"], "proposed")
        silent = parse(self.ok(run("premises_watch.py", "check", topic, "--items-json", items)))
        self.assertEqual((silent["rules_evaluated"], silent["new_count"]), (0, 0), "未承認の規則が通知した")
        self.ok(run("premises_watch.py", "approve", topic, rule, "--approved-by", "試験の承認者"))
        found = parse(self.ok(run("premises_watch.py", "check", topic, "--items-json", items)))
        self.assertEqual(found["new_count"], 2, "実体と指標の両方が出る新着だけが通知になる")
        # p1 の通知の記事（link）は、保存した一次原文（c.md）の URL。引用の照合は、この記事が拠る原文に対して行う
        self.assertEqual({e["item_url"] for e in found["new_events"]}, {self.base + "/c", "https://example.org/p3"})
        self.assertTrue(all(e["status"] == "unjudged" for e in found["new_events"]))
        first, second = (e["event_id"] for e in found["new_events"])

        # 一次原文の引用を Core が照合できるまでは、要再検証に上げない
        unsaved = {"file": "c.md", "line": 3, "text": "The follow-up report says the cache latency claim no longer holds."}
        self.rejected(run("premises_watch.py", "escalate", topic, first, "--quote-json", json.dumps(unsaved)), "")
        self.assertEqual(self.fetch(topic, "c", "/c", "--published", "2026-12-01").returncode, 0)
        forged = {**unsaved, "line": line_of(topic, "c.md", "follow-up"), "text": "The follow-up report says it holds."}
        self.rejected(run("premises_watch.py", "escalate", topic, first, "--quote-json", json.dumps(forged)), "")
        real = {**unsaved, "line": line_of(topic, "c.md", "follow-up")}
        raised = parse(self.ok(run("premises_watch.py", "escalate", topic, first, "--quote-json", json.dumps(real))))
        self.assertEqual((raised["status"], raised["label"]), ("reverify_required", "要再検証"))
        self.ok(run("premises_watch.py", "dismiss", topic, second, "--reason", "無関係"))
        events = {e["event_id"]: e["status"] for e in parse(self.ok(run("premises_watch.py", "list", topic, "--events")))}
        self.assertEqual(events, {first: "reverify_required", second: "dismissed"})
        self.assertEqual(watch.read_bytes(), before_bytes, "watch.tsv の中身が変わった")
        self.assertEqual(watch.stat().st_mtime_ns, before_mtime, "watch.tsv の更新時刻が変わった")

        # 許可を明示したときだけ外部 CLI が動く。返答の保証強度は、外部が human と名乗っても adapter に固定する
        self.ok(run("adapter.py", "init-config", topic, "--overwrite", "--allow-external-cli-audit",
                    "--audit-command-json", command, "--allowed-bin", bin_name))
        audited = parse(self.ok(run("adapter.py", "audit-external", topic, "--article", topic / "article.md")))
        self.assertTrue(marker.exists())
        self.assertEqual((audited["status"], audited["assurance_tier"]), ("verified", "adapter"))
        self.assertEqual(audited["receipt"]["assurance_label"], "外部アダプタ異系統監査")
        self.assertEqual(watch.read_bytes(), before_bytes)


# ---------------------------------------------------------------------------
# B. 6 つの敵対的な不正の拒否
# ---------------------------------------------------------------------------

class AdversarialTests(E2ECase):
    def test_adversarial_g1_alibi_and_drift_audit_rejected(self) -> None:
        """監査の飛ばし・nonce の使い回し・見逃し・監査後の改稿・自己点検の偽装を、すべて Hard Error で止める。"""
        topic = self.copy_of(self.ledger_template, "topic")
        article = topic / "article.md"

        code, report = verdict(topic)
        self.assertEqual(code, 1)
        self.assertEqual((report["verdict"], hard_codes(report) >= {"audit_receipt_missing"}), ("HARD_ERROR", True))

        pack = parse(self.ok(run("audit.py", "pack", topic, "--article", "article.md", cwd=topic.parent)))
        planted = honest_planted_ids(topic, article)
        base = {"bundle_hashes": pack["bundle_hashes"], "assurance_tier": "subagent", "concerns": []}

        def respond(name: str, **fields: object) -> subprocess.CompletedProcess:
            path = topic / name
            path.write_text(json.dumps({**base, "nonce": pack["nonce"], "detected_planted_ids": planted, **fields}),
                            encoding="utf-8")
            return run("audit.py", "verify-pack", topic, "--response-file", path, "--article", "article.md",
                       cwd=topic.parent)

        self.rejected(respond("wrong-nonce.json", nonce="0" * 24), "nonce_mismatch")
        self.rejected(respond("missed.json", detected_planted_ids=planted[:-1]), "planted_error_missed")
        self.rejected(respond("none.json", detected_planted_ids=[]), "planted_error_missed")
        self.rejected(respond("bad-tier.json", assurance_tier="oracle"), "assurance_tier_invalid")
        stale = respond("stale.json", bundle_hashes={**pack["bundle_hashes"], "article_sha256": "0" * 64})
        self.rejected(stale, "bundle")
        self.assertFalse((topic / "ledger/audit-receipt.json").exists(), "断った返答で受領証が書かれた")
        code, report = verdict(topic)
        self.assertEqual((code, "audit_receipt_missing" in hard_codes(report)), (1, True))

        self.ok(respond("honest.json"))
        # 監査を受けても、Gear 3 は盲検を飛ばして閉じられない。出力（view.html）も作られない
        code, report = verdict(topic)
        self.assertEqual((code, "blind_missing" in hard_codes(report)), (1, True), report["hard_errors"])
        refused = run("view.py", "build", topic, "--gear", 3, "--article", "article.md", "--json", cwd=topic.parent)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("blind_missing", refused.stdout)
        self.assertFalse((topic / "view.html").exists())
        blind_pass(topic)
        code, report = verdict(topic)
        self.assertEqual(code, 0, report)
        self.assertEqual(report["assurance_label"], SUBAGENT_LABEL)
        built = parse(self.ok(run("view.py", "build", topic, "--gear", 3, "--article", "article.md", "--json",
                                  cwd=topic.parent)))
        self.assertTrue(built["ok"], built)
        self.assertIn("正解 4", (topic / "view.html").read_text(encoding="utf-8"), "盲検の結果が view.html に出ていない")

        original = article.read_bytes()
        article.write_bytes(original + b"\n")
        code, report = verdict(topic)
        self.assertEqual(code, 1, "監査のあとに 1 バイト足したのに通った")
        self.assertEqual((report["verdict"], "bundle_hash_mismatch" in hard_codes(report)), ("HARD_ERROR", True))

        # 自己点検は、独立した監査と名乗らない開示つきでだけ通る
        article.write_bytes(original)
        honest_audit(topic, tier="self")
        code, report = verdict(topic)
        self.assertEqual(code, 0, report)
        self.assertEqual(report["assurance_label"], SELF_LABEL)
        self.assertIn("assurance_self", {d["kind"] for d in report["disclosures"]})
        self.assertNotIn("独立監査済み）", report["assurance_label"].replace(SELF_LABEL, ""))

    def test_adversarial_g2_post_sources_prediction_and_early_premise_rejected(self) -> None:
        """原文を保存したあとの予測は事後の説明になり、1 周目の前や言い換えた問いでは前提監査を発動できない。"""
        # 原文を 0 本のうちに封印した予測だけが、事前の予測（post_hoc が偽）になる
        blank = self.root / "g2-blank"
        blank.mkdir()
        self.ok(run("ledger.py", "init", blank, "--question", QUESTION, "--gear", 3))
        prior = parse(self.ok(run("ledger.py", "add-prediction", blank, "--claim", "遅延は下がる")))
        self.assertEqual((prior["post_hoc"], prior["sources_count_at_seal"]), (False, 0))
        self.assertEqual(run("ledger.py", "verify", blank).returncode, 0)

        # 原文を保存したあとに封印した予測は、申告が無くても事後の説明として扱う
        topic = self.copy_of(self.ledger_template, "topic")
        sealed = parse(self.ok(run("ledger.py", "add-prediction", topic, "--claim", "遅延は下がる")))
        self.assertEqual((sealed["post_hoc"], sealed["sources_count_at_seal"]), (True, 2))
        explained = parse(self.ok(run("ledger.py", "add-prediction", topic, "--claim", "メモリは 2.5 GiB だった",
                                      "--resolved-fid", "F2")))
        self.assertTrue(explained["post_hoc"], "保存済みの事実から導いた予測を、的中に数える対象のままにした")
        self.assertEqual(explained["resolved_fids"], ["F2"])
        self.assertEqual(explained["sources_count_at_seal"], 2)
        flagged = parse(self.ok(run("ledger.py", "add-prediction", topic, "--claim", "あとから付けた説明", "--post-hoc")))
        self.assertTrue(flagged["post_hoc"])
        predictions = {p["id"]: p["post_hoc"] for p in read_jsonl(topic / "ledger/predictions.jsonl")}
        self.assertEqual(predictions, {"P1": True, "P2": True, "P3": True})
        # 台帳の封印の欄を事前に改変しても、検証が断る（原文が 2 本あるのに post_hoc が偽）
        predictions_file = topic / "ledger/predictions.jsonl"
        forged = read_jsonl(predictions_file)
        forged[0]["post_hoc"] = False
        write_jsonl(predictions_file, forged)
        self.rejected(run("ledger.py", "verify", topic), "post_hoc")

        premise = topic / "ledger/premise-audit.json"
        args = ("audit.py", "premise", topic, "--refuting-fid", "F3", "--approved")
        self.rejected(run(*args, "--quote", QUESTION, "--round", 0), "round_not_completed")
        for paraphrase in ("キャッシュは遅延を下げる、ですよね", "キャッシュで遅延は下がるのか", ""):
            with self.subTest(paraphrase=paraphrase):
                self.rejected(run(*args, "--quote", paraphrase, "--round", 1), "")
        self.assertFalse(premise.exists(), "断った前提監査が記録された")
        self.rejected(run("audit.py", "premise", topic, "--quote", QUESTION, "--refuting-fid", "F99", "--round", 1,
                          "--approved"), "")
        self.assertFalse(premise.exists())
        approved = parse(self.ok(run(*args, "--quote", QUESTION, "--round", 1)))
        self.assertEqual((approved["status"], approved["question_quote"]), ("approved", QUESTION))

    def test_adversarial_g3_fabricated_derived_and_t1_numeric_washing_rejected(self) -> None:
        """捏造した期待値・直書きの数・単位の取り違え・台帳の手書き換え・T1 での数の持ち込みを断る。"""
        topic = self.copy_of(self.ledger_template, "topic")
        inputs = '{"a":{"fid":"F1","number":"42","unit":"ms"},"b":{"fid":"F3","number":"12.5","unit":"ms"}}'
        self.rejected(run("ledger.py", "add-derived", topic, "--expr", "a / b", "--inputs", inputs, "--round-digits", 2,
                          "--expected", "9.99"), "再計算値")
        self.rejected(run("ledger.py", "add-derived", topic, "--expr", "a * 3.5", "--inputs",
                          '{"a":{"fid":"F1","number":"42","unit":"ms"}}', "--round-digits", 2), "直接書けない")
        self.rejected(run("ledger.py", "add-derived", topic, "--expr", "a / b", "--inputs",
                          '{"a":{"fid":"F1","number":"42","unit":"ms"},"b":{"fid":"F3","number":"12.5","unit":"GiB"}}',
                          "--round-digits", 2), "抜き書きに無い")
        # GB と GiB は別の単位。原文が GiB なら GB の入力を、GB なら GiB の入力を断る
        self.ok(run("ledger.py", "add-fact", topic, "--file", "b.md", "--line", line_of(topic, "b.md", "archive"),
                    "--text", ARCHIVE, "--claim", "容量"))
        for fid, number, wrong in (("F2", "2.5", "GB"), ("F4", "4", "GiB")):
            with self.subTest(fid=fid, wrong=wrong):
                self.rejected(run("ledger.py", "add-derived", topic, "--expr", "a / a", "--inputs",
                                  json.dumps({"a": {"fid": fid, "number": number, "unit": wrong}}), "--round-digits", 2),
                              "抜き書きに無い")
        self.assertEqual(read_jsonl(topic / "ledger/derived.jsonl")[0]["id"], "D1")
        self.assertEqual(len(read_jsonl(topic / "ledger/derived.jsonl")), 1, "断った派生式が台帳に残った")

        # 台帳の手書き換え
        derived_file = topic / "ledger/derived.jsonl"
        original = derived_file.read_bytes()
        write_jsonl(derived_file, [{**r, "computed": "99.99"} for r in read_jsonl(derived_file)])
        self.rejected(run("ledger.py", "verify", topic), "computed")
        code, tampered = self.article_check(topic)
        self.assertEqual(code, 1)
        self.assertTrue(any("computed" in e for e in tampered["errors"]), tampered["errors"])
        derived_file.write_bytes(original)
        self.assertEqual(self.article_check(topic)[0], 0)

        # T1: 数値リテラル・数として読める文字列・許可外の import は、実行の前に構文木で断る
        self.ok(run("experiment.py", "approve", topic, "--by", "試験の承認者"))
        env_inputs = '{"a":{"fid":"F2","number":"2.5","unit":"GiB"}}'
        for code_text, needle in (("RESULT = 42.5", "数値リテラル"), ("RESULT = float('42.5')", "数として読める文字列"),
                                  ("import os\nRESULT = os.getpid()", "import できる")):
            with self.subTest(code=code_text):
                proc = run("experiment.py", "run-t1", topic, "--code", code_text, "--inputs", env_inputs)
                self.assertEqual(proc.returncode, 1, proc.stdout)
                self.assertEqual(parse(proc)["status"], "invalid")
                self.assertIn(needle, proc.stdout)
        self.assertFalse((topic / "ledger/experiments.jsonl").exists(), "断ったコードが実験の記録に残った")
        control = parse(self.ok(run("experiment.py", "run-t1", topic, "--code", "RESULT = INPUTS['a'] * 2",
                                    "--inputs", env_inputs)))
        self.assertEqual(control["record"]["result"], "5.0", "ゲートが正しいコードまで断っている")
        self.assertIs(control["record"]["counts_as_independent_origin"], False)

    def test_adversarial_g4_franken_quote_rival_omission_forged_origin_rejected(self) -> None:
        """つぎはぎ引用・対立説明の省略（同じ出典でも）・来歴の偽造・検索役の自己申告を断る。"""
        topic = self.copy_of(self.ledger_template, "topic")
        first_line = line_of(topic, "a.md", "The cache uses")

        def add_fact(*args: object) -> subprocess.CompletedProcess:
            return run("ledger.py", "add-fact", topic, *args)

        self.rejected(add_fact("--file", "a.md", "--line", 1, "--end", 40, "--text", MEMORY), "30 行")
        far = line_of(topic, "a.md", "number 3 ")
        self.rejected(add_fact("--file", "a.md", "--line", first_line, "--end", far, "--text",
                               "The cache uses 2.5 GiB…Filler sentence number 3 adds"), "120")
        self.rejected(add_fact("--file", "a.md", "--line", first_line, "--end", first_line + 4, "--text",
                               "The cache…the fix."), "短すぎる")
        ja_line = line_of(topic, "b.md", "独立した")
        self.rejected(add_fact("--file", "b.md", "--line", ja_line, "--text", "独立した…ミリ秒だった。"), "短すぎる")
        self.assertEqual(len(read_jsonl(topic / "ledger/facts.jsonl")), 3, "断った引用が台帳に残った")
        # 同じ省略でも、断片が十分に長く 1 文の中にとどまれば通る（規則は長さと範囲を見ている）
        self.ok(add_fact("--file", "b.md", "--line", ja_line, "--text", "独立した計測では…十二ミリ秒だった。"))
        self.ok(add_fact("--file", "a.md", "--line", first_line, "--end", first_line + 4, "--text",
                         "The cache uses…Latency dropped to 42 ms after the fix."))

        # 対立区画が、反対の事実（F3）を引かない。同じ出典（b）の別の事実 F4 を引いても免除されない
        omitted = ARTICLE.replace("12.5 ms だった[^F3]", "42 ms だった[^F1]")
        code, report = self.article_check(topic, omitted)
        self.assertEqual(code, 1)
        self.assertTrue(any("反対の事実" in e for e in report["errors"]), report["errors"])
        same_origin = ARTICLE.replace("12.5 ms だった[^F3]", "十二ミリ秒だった[^F4]")
        code, report = self.article_check(topic, same_origin)
        self.assertEqual(code, 1, "同じ出典の別の事実で、対立説明の義務が免除された")
        self.assertTrue(any("反対の事実" in e for e in report["errors"]), report["errors"])
        self.assertEqual(self.article_check(topic, ARTICLE)[0], 0)

        # 付録・Appendix の中に置いた対立区画は、本文の章の外
        block = "<!-- rival:R1 -->\n計測誤差による見かけの改善という説明がある。別の計測では中央値が 12.5 ms だった[^F3]。\n<!-- /rival -->\n"
        without_block = ARTICLE.replace("## 対立する説明\n\n" + block + "\n", "")
        for heading in ("## 付録", "## Appendix"):
            with self.subTest(heading=heading):
                text = without_block.replace("## 付録", heading) + "\n" + block
                code, report = self.article_check(topic, text)
                self.assertEqual(code, 1)
                self.assertTrue(any("付録" in e for e in report["errors"]), report["errors"])

        # 来歴の偽造
        facts_file = topic / "ledger/facts.jsonl"
        forged = [{**r, "origin_key": "https://forged.example.org/original"} if r["id"] == "F1" else r
                  for r in read_jsonl(facts_file)]
        write_jsonl(facts_file, forged)
        self.rejected(run("ledger.py", "verify", topic), "origin_key")
        self.assertEqual(self.article_check(topic)[0], 1)

        # 検索役の「保存済み」の申告は降格し、接地の点にならない
        scout = self.root / "g4-scout"
        (scout / "sources").mkdir(parents=True)
        self.ok(run("frontier.py", "init", scout, "--question", QUESTION, "--gear", 2, "--issues-json",
                    '[{"id":"I1","question":"遅延は下がるか"}]',
                    "--roots-json", '[{"node_id":"R1","route":"web","lang":"en","target_aspect":"overview"}]'))
        self.ok(run("frontier.py", "lease", scout, "--node", "R1", "--attempt", "A1", "--job", "J1"))
        ghost = self.base + "/ghost"
        reply = scout / "reply.jsonl"
        write_jsonl(reply, [{"url": ghost, "url_state": "saved_verified"}])
        self.ok(run("jobs.py", "commit", scout, "J1", "A1", "--input", reply))
        self.assertEqual(parse(self.ok(run("jobs.py", "read", scout, "J1", "A1", "--json")))["records"][0]["url_state"],
                         "opened_unverified")
        claim = scout / "claim.json"
        claim.write_text(json.dumps({"hits": [{"url": ghost}], "grounded": [
            {"url": ghost, "issue_id": "I1", "quote": {"file": "ghost.md", "line": 1, "text": LATENCY}}]}),
            encoding="utf-8")
        result = parse(self.ok(run("frontier.py", "record", scout, "--node", "R1", "--outcome", "grounded",
                                   "--input", claim, "--job", "J1", "--attempt", "A1", "--json")))
        self.assertEqual(result["earned"]["grounded"], 0)
        self.assertEqual(result["reported_outcome"], "grounded")
        self.assertNotEqual(result["outcome_kind"], "grounded", "申告だけで接地の扱いになった")
        self.assertEqual([r["reason"] for r in result["rejected"]], ["url_not_saved_verified"])
        node = parse(self.ok(run("frontier.py", "next", scout, "--json")))["nodes"][0]
        self.assertEqual((node["grounded_origins"], node["discriminating_measurements"]), (0, 0))

    def test_adversarial_g5_open_high_test_and_unproved_blocked_rejected(self) -> None:
        """未解決の高優先課題・open の懸念・根拠のない外因・課題の削除と格下げを、すべて Hard Error で止める。"""
        # 1. 高優先の課題が open のまま
        topic = self.copy_of(self.audited_template, "open-test")
        self.assertEqual(verdict(topic)[0], 0)
        self.ok(run("audit.py", "open-test", "register", topic, "--id", "OT1", "--description", "覆しうる確認",
                    "--priority", "high", "--dependent-claim", "claim_x", "--target-url", self.base + "/never-fetched"))
        code, report = verdict(topic)
        self.assertEqual((code, report["verdict"]), (1, "HARD_ERROR"))
        self.assertTrue(any("OT1" in e["message"] for e in report["hard_errors"]), report["hard_errors"])

        # 2. 根拠のない externally_blocked の申告は、更新のときに断る
        url = self.base + "/never-fetched"
        for label, args in (
                ("証拠なし", ()),
                ("取得の記録に無い URL", ("--proof", json.dumps({"fetch_fail_urls": [url]}))),
                ("検索の記録に無い", ("--proof", json.dumps({"search_attempts": [
                    {"query": "q1", "route": "web"}, {"query": "q2", "route": "arxiv"}]}))),
                ("ルートが 1 本", ("--proof", json.dumps({"search_attempts": [{"query": "q1", "route": "web"}]}))),
                ("search_attempts が配列でない", ("--proof", json.dumps({"fetch_fail_urls": [url], "search_attempts": 2})))):
            with self.subTest(label):
                proc = run("audit.py", "open-test", "update", topic, "--id", "OT1", "--status", "externally_blocked", *args)
                self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertEqual(read_jsonl(topic / "ledger/open-tests.jsonl")[0]["status"], "open")
        self.assertEqual(verdict(topic)[0], 1)

        # 3. 記録を手で改変して根拠なしの externally_blocked にしても、判定が導き直して止める
        tests_file = topic / "ledger/open-tests.jsonl"
        original = tests_file.read_bytes()
        write_jsonl(tests_file, [{**r, "status": "externally_blocked", "proof": {"note": "外部の都合"}}
                                 for r in read_jsonl(tests_file)])
        code, report = verdict(topic)
        self.assertEqual((code, report["verdict"]), (1, "HARD_ERROR"))

        # 4. 高優先の課題を手で削除・格下げしても、登録簿との食い違いで止まる
        tests_file.write_bytes(original)
        self.assertEqual(verdict(topic)[0], 1)
        registered = read_jsonl(tests_file)
        for label, rows in (("削除", []), ("格下げ", [{**r, "priority": "low"} for r in registered])):
            with self.subTest(label):
                write_jsonl(tests_file, rows)
                code, report = verdict(topic)
                self.assertEqual((code, report["verdict"]), (1, "HARD_ERROR"))
        tests_file.write_bytes(original)
        self.rejected(run("audit.py", "open-test", "update", topic, "--id", "OT1", "--status", "open", "--priority", "low"),
                      "格下げ")

        # 5. 監査役の懸念が open のまま（受領証は保存されるが、判定が止める）
        concerned = self.copy_of(self.ledger_template, "concern")
        honest_audit(concerned, concerns=[{"id": "C1", "summary": "出所が 1 件しかない", "resolution": "open", "round": 1}])
        blind_pass(concerned)
        code, report = verdict(concerned)
        self.assertEqual((code, report["verdict"]), (1, "HARD_ERROR"))
        self.assertTrue(any("C1" in e["message"] for e in report["hard_errors"]), report["hard_errors"])
        settled = self.copy_of(self.ledger_template, "settled")
        honest_audit(settled, concerns=[{"id": "C1", "summary": "出所が 1 件しかない", "resolution": "accepted", "round": 1}])
        blind_pass(settled)
        self.assertEqual(verdict(settled)[0], 0, "決着した懸念まで止めている")

    def test_adversarial_g6_code_brackets_multilingual_zwsp_and_probe_isolation(self) -> None:
        """コード内の括弧・表やコードに隠した数・幅の無い字・多言語・プローブの自己汚染。"""
        topic = self.copy_of(self.ledger_template, "topic")
        code, report = self.article_check(topic, ARTICLE + "\n```python\nx = arr[0]\ny = arr[1]\n```\n")
        self.assertEqual((code, report["errors"]), (0, []), "コードの中の添字が内部の言葉に誤検知された")
        self.assertEqual(self.article_check(topic, ARTICLE)[0], 0)
        for label, tail in (("コードブロック", "\n```text\nrate = 42.5%\n```\n"),
                            ("表", "\n| 指標 | 値 |\n|---|---|\n| 偽 | 42.5% |\n")):
            with self.subTest(label):
                code, report = self.article_check(topic, ARTICLE + tail)
                self.assertEqual(code, 1)
                self.assertTrue(any("42.5%" in e for e in report["errors"]), report["errors"])

        # 幅の無い字で割った内部 ID は検出する。ペルシア語の ZWNJ（語の一部）は、原文にも引用にも本文にも通す
        code, report = self.article_check(topic, ARTICLE + f"\n内部の番号 F{ZWSP}1 が漏れた。\n")
        self.assertEqual(code, 1)
        self.assertTrue(any("幅の無い字" in e for e in report["errors"]), report["errors"])
        persian = self.root / "persian.md"
        persian.write_text("# Persian memo\n\n" + PERSIAN + "\n\n" + "\n\n".join(
            f"جمله پرکننده شماره {i} درباره روش آزمایش و سخت{ZWNJ}افزار مورد استفاده در سنجش." for i in range(40)) + "\n",
            encoding="utf-8")
        self.ok(run("ingest.py", topic / "sources", "--file", persian, "--name", "fa", "--url", self.base + "/fa",
                    "--published", "2026-04-01"))
        self.ok(run("corpus.py", "rebuild", topic))
        stored = parse(self.ok(run("ledger.py", "add-fact", topic, "--file", "fa.md", "--line", 3, "--text", PERSIAN)))
        self.assertIn(ZWNJ, stored["text"])
        code, report = self.article_check(topic, ARTICLE + f"\n{PERSIAN}[^{stored['id']}]\n")
        self.assertEqual((code, report["errors"]), (0, []))

        # 多言語の原稿は、空白で区切らない言語・右から左の言語でも、読み取りの単位が正の値になる
        texts = {"ru": "Кэш снижает задержку, и это видно в измерениях за последний месяц.",
                 "ar": "تقلل ذاكرة التخزين المؤقت من زمن الاستجابة كما يظهر في القياسات.",
                 "el": "Η προσωρινή μνήμη μειώνει την καθυστέρηση όπως φαίνεται στις μετρήσεις.",
                 "he": "המטמון מפחית את זמן ההשהיה כפי שניתן לראות במדידות.",
                 "hi": "कैश विलंबता को कम करता है जैसा कि मापों में दिखाई देता है।",
                 "ja": "キャッシュは遅延を下げる。", "en": "The cache lowers latency in these measurements."}
        plain = self.root / "plain-ledger"
        plain.mkdir()
        self.ok(run("ledger.py", "init", plain, "--question", QUESTION, "--gear", 3))
        for lang, text in texts.items():
            with self.subTest(lang=lang):
                code, report = self.article_check(plain, f"# {lang}\n\n## 結論\n\n{text}\n", f"{lang}.md")
                self.assertEqual((code, report["errors"]), (0, []))
                self.assertGreater(report["reading_units"], 0)

        # プローブ: 返答の URL は、比べる前の既知に入らない（全部が既知の 1.0 にならない）
        scout = self.root / "g6-probe"
        self.ok(run("frontier.py", "init", scout, "--question", QUESTION, "--gear", 2, "--issues-json",
                    '[{"id":"I1","question":"遅延は下がるか"}]',
                    "--roots-json", '[{"node_id":"R1","route":"web","lang":"en","target_aspect":"overview"}]'))
        seen = scout / "seen.json"
        seen.write_text(json.dumps({"hits": [{"url": "https://seen.example.org/known"}]}), encoding="utf-8")
        self.ok(run("frontier.py", "record", scout, "--node", "R1", "--outcome", "no_hit", "--input", seen))
        fresh = [{"url": f"https://brand-new-{i}.example.org/p{i}", "route": "web" if i % 2 else "official"}
                 for i in range(10)]
        first_input = scout / "probe1.jsonl"
        write_jsonl(first_input, fresh)
        first = parse(self.ok(run("frontier.py", "probe", scout, "--input", first_input, "--json")))
        self.assertEqual((first["total_hits"], first["known_hits"], first["known_rate"]), (10, 0, 0.0))
        self.assertEqual(first["unknown_hits"], 10)
        mixed_input = scout / "probe2.jsonl"
        write_jsonl(mixed_input, [{"url": "https://seen.example.org/known", "route": "web"}, *fresh[:9]])
        mixed = parse(self.ok(run("frontier.py", "probe", scout, "--input", mixed_input, "--json")))
        self.assertEqual((mixed["total_hits"], mixed["known_hits"]), (10, 10), "1 回目のプローブの URL は 2 回目では既知になる")

    def test_adversarial_g7_new_core_invariants_rejected(self) -> None:
        """初回の再試行の飛ばし・再執筆なしの再試行・1 経路のプローブ・前提監査の冒頭未記載を、実プロセスで断る。"""
        # 盲検: 初回に 3 回目と名乗れない。再試行は、原稿を改稿したあとでなければ受けない
        topic = self.copy_of(self.ledger_template, "blind")
        spec_file = topic / "blind-spec.json"
        spec_file.write_text(json.dumps(BLIND_SPEC, ensure_ascii=False), encoding="utf-8")
        quiz = parse(self.ok(run("audit.py", "blind-generate", topic, "--spec-file", spec_file)))
        right = {q["id"]: next(letter for letter, text in q["options"].items() if text == BLIND_SPEC[q["id"]]["correct"])
                 for q in quiz["questions"]}
        wrong = {qid: next(letter for letter in "ABCD" if letter != letter_right) for qid, letter_right in right.items()}
        result_file = topic / "ledger/blind-result.json"
        self.rejected(run("audit.py", "blind-grade", topic, "--answers", json.dumps(wrong), "--attempt", 3), "attempt は 1")
        self.assertFalse(result_file.exists(), "断った初回の採点が記録された")
        failed = run("audit.py", "blind-grade", topic, "--answers", json.dumps(wrong), "--attempt", 1)
        self.assertEqual(parse(failed)["status"], "retry_required")
        self.rejected(run("audit.py", "blind-grade", topic, "--answers", json.dumps(right), "--attempt", 2),
                      "原稿が直前の試行と同じ")
        with (topic / "article.md").open("a", encoding="utf-8") as handle:
            handle.write("\n再執筆した。\n")
        passed = parse(self.ok(run("audit.py", "blind-grade", topic, "--answers", json.dumps(right), "--attempt", 2)))
        self.assertEqual((passed["status"], passed["correct_count"]), ("passed", 4))

        # プローブ: 1 経路だけの返答は、既知率が低くても高くても停止候補にしない。0 件の経路も、返答済みの経路に数える
        scout = self.root / "g7-probe"
        self.ok(run("frontier.py", "init", scout, "--question", QUESTION, "--gear", 2, "--issues-json",
                    '[{"id":"I1","question":"遅延は下がるか"}]',
                    "--roots-json", '[{"node_id":"R1","route":"web","lang":"en","target_aspect":"overview"}]'))
        one_route = scout / "one-route.jsonl"
        write_jsonl(one_route, [{"url": f"https://only-web-{i}.example.org/p", "route": "web"} for i in range(10)])
        single = parse(self.ok(run("frontier.py", "probe", scout, "--input", one_route, "--json")))
        self.assertFalse(single["stop_candidate"])
        self.assertIn("single_route", single["block_reasons"])
        self.assertEqual(single["routes"], ["web"])
        empty_route = scout / "two-routes.json"
        empty_route.write_text(json.dumps({"routes_checked": ["web", "openalex"], "hits": []}), encoding="utf-8")
        both = parse(self.ok(run("frontier.py", "probe", scout, "--input", empty_route, "--json")))
        self.assertEqual(both["routes"], ["openalex", "web"])
        self.assertNotIn("single_route", both["block_reasons"], "0 件だった経路が、返答済みの経路に数えられていない")
        self.assertIn("insufficient_sample", both["block_reasons"])

        # 前提監査: 冒頭第 1 節（結論）が反証の事実を引いていない。対話の承認済みでも、非対話の刻印でも止まる
        audited = self.copy_of(self.audited_template, "premise")
        self.assertEqual(verdict(audited)[0], 0)
        self.ok(run("audit.py", "premise", audited, "--quote", QUESTION, "--refuting-fid", "F3", "--round", 1, "--approved"))
        code, report = verdict(audited)  # F3 は「対立する説明」の節にしか出てこない
        self.assertEqual((code, "premise_opening_missing" in hard_codes(report)), (1, True), report["hard_errors"])
        non_interactive = self.copy_of(self.audited_template, "premise-stamp")
        self.ok(run("audit.py", "premise", non_interactive, "--quote", QUESTION, "--refuting-fid", "F1", "--round", 1,
                    "--non-interactive"))
        code, report = verdict(non_interactive)  # F1 は冒頭が引いているが、非対話の刻印が原稿に無い
        self.assertEqual((code, "premise_stamp_not_in_opening" in hard_codes(report)), (1, True), report["hard_errors"])
        self.assertNotIn("premise_opening_missing", hard_codes(report))


if __name__ == "__main__":
    unittest.main()
