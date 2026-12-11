"""v4 の W6: 統合ビュー（view.py）と、旧世代・v4 の全資産を並べて見せる dashboard.py を検査する。

検査すること:
- view.py: 3 つのビュー・厳格な CSP・生 HTML／生 SVG を出さない・chart の決まった形・旧世代 HTML を上書きしない
- 開示の帯: 保証強度・脅威モデル・降格した結論・引き継ぎ URL・盲検不合格・Hard Error では書き出さない
- 学習ビュー: Gear 1 だけ自動・Gear 2/3 は明示・クイズは既定で無し・digest.json を変更しない・2 レベルの旧い形
- 上限: DOM と大きさを超えたとき、監査証跡の分離・前後行の絞り・本文の切り詰めで必ず収める
- a11y と CSS（タブ・hidden・reduced-motion・未定義の CSS 変数が無い）
- dashboard.py: 旧 3 つの HTML・v4 の view.html・両方の同居・synthesis.json の v1/v2
"""

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills/imozuru/scripts"
sys.path.insert(0, str(SCRIPTS))
import audit  # noqa: E402
import experiment  # noqa: E402
import ledger  # noqa: E402
import view  # noqa: E402

spec = importlib.util.spec_from_file_location("dash_w6", SCRIPTS / "dashboard.py")
dash = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dash)

NOW = "2026-12-08T00:00:00+00:00"
NONCE = "00112233aabbccdd"
# 個人のパスや名前、監査の語として使わない語は、この試験ファイル自身には直接含めないために継ぎ合わせて作る
PERSONAL_TOKENS = ("cache" + "08", "~/" + ".claude", "CLAUDE" + ".md")
BANNED_WORDS = ("署" + "名", "sig" + "nature")
INVISIBLE = tuple(chr(code) for code in (0x200B, 0x200C, 0x200D, 0x2060, 0xFEFF, 0x202E, 0x202D, 0x1B))

SOURCE_A = ("The cache uses 2.5 GiB of memory on average.\n"
            "Latency dropped to 42 ms after the fix.\n"
            "Throughput rose by 30% in the benchmark.\n"
            "Line four of the first source.\n"
            "Line five of the first source.\n")
SOURCE_B = "Independent tests show 12.5 ms median latency.\n"
SOURCE_C = "A mirror reports 7.5 GiB of memory.\n"
SOURCE_X = "Danger <script>alert(1)</script> appears 3.5 ms here.\n"
QUESTION = "キャッシュは遅延を下げるか"
ARTICLE = """# メモリと遅延の検討

## 結論

平均のメモリ使用量は **2.5 GiB** である[^F1]。*遅延*は 42 ms まで下がった[^F2]。

| 項目 | 値 |
|---|---|
| メモリ | 2.5 GiB[^F1] |
| 遅延 | 42 ms[^F2] |

- 箇条書きの項目 `inline` を含む
- 次の項目

```python
value = 1
```

<!-- rival:R1 -->
別の見方として、独立した計測の中央値は 12.5 ms だった[^F4]。
<!-- /rival -->

```chart
{"type":"bar","title":"遅延の比較","series":[{"name":"計測","points":[{"label":"改修後","fid":"F2","value":42},{"label":"別計測","fid":"F4","value":"12.5"}]}]}
```
"""


def jsonl(*records: object) -> str:
    return "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)


def run_script(name: str, *args: str) -> subprocess.CompletedProcess:
    """スクリプトを別プロセスで動かす。-I で、カレントや環境の Python の影響を受けない。"""
    return subprocess.run([sys.executable, "-I", str(SCRIPTS / name), *map(str, args)], capture_output=True,
                          text=True, encoding="utf-8", check=False)


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def panel(page: str, name: str) -> str:
    """HTML から、1 つのタブの枠の中身だけを切り出す。"""
    start = page.index(f'id="panel-{name}"')
    end = page.find('<section role="tabpanel"', start + 10)
    return page[start:end if end >= 0 else len(page)]


class TopicCase(unittest.TestCase):
    """原文・取得の記録・事実 F1〜F6・派生式・対立説明・原稿を持つ調べもの。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.topic = Path(tmp.name).resolve() / "topic"
        (self.topic / "sources").mkdir(parents=True)
        files = {"a.md": SOURCE_A, "b.md": SOURCE_B, "c.md": SOURCE_C, "x.md": SOURCE_X}
        for name, text in files.items():
            (self.topic / "sources" / name).write_text(text, encoding="utf-8")
        ok = {"status": "OK", "at": NOW}
        (self.topic / "fetch-log.jsonl").write_text(jsonl(
            {**ok, "name": "a", "url": "https://example.com/a", "file": "a.md", "published": "2026-01-01"},
            {**ok, "name": "b", "url": "https://example.org/b", "file": "b.md", "published": "2026-02-01"},
            {**ok, "name": "c", "url": "https://example.net/mirror", "file": "c.md",
             "origin": "https://example.com/unsaved-original"},
            {**ok, "name": "x", "url": "https://example.com/x", "file": "x.md", "published": "2026-03-01"},
            {"name": "gone", "url": "https://example.com/gone", "status": "FAIL", "at": NOW, "reason": "HTTP 404"},
        ), encoding="utf-8")
        ledger.init_ledger(self.topic, QUESTION, now=NOW)
        for file, line, text in (("a.md", 1, "The cache uses 2.5 GiB of memory"), ("a.md", 2, "Latency dropped to 42 ms"),
                                 ("a.md", 3, "Throughput rose by 30%"),
                                 ("b.md", 1, "Independent tests show 12.5 ms median latency"),
                                 ("c.md", 1, "A mirror reports 7.5 GiB of memory"),
                                 ("x.md", 1, "Danger <script>alert(1)</script> appears 3.5 ms here")):
            ledger.add_fact(self.topic, file=file, line=line, text=text, now=NOW)
        ledger.add_rival(self.topic, title="独立計測では遅延がさらに低い", target_claim="遅延は 42 ms まで下がった",
                         opposing_fids=["F4"], now=NOW)
        (self.topic / "article.md").write_text(ARTICLE, encoding="utf-8")

    def pass_blind(self) -> None:
        """盲検を作り、全問正解で採点する。Gear 3 の閉包は、いまの原稿に対する盲検の合格を求める。"""
        spec = {qid: {"prompt": f"{qid} の問い", "correct": f"{qid} の正解",
                      "distractors": [f"{qid} の誤り1", f"{qid} の誤り2", f"{qid} の誤り3"]}
                for qid in audit.BLIND_QUESTIONS}
        audit.generate_blind_quiz(self.topic, spec=spec, nonce=NONCE, now=NOW)
        key = json.loads((self.topic / "ledger" / audit.BLIND_KEY_FILE).read_text(encoding="utf-8"))["answers"]
        audit.grade_blind_quiz(self.topic, key, attempt=1, now=NOW)

    def audited(self, tier: str = "subagent", *, blind: bool = True) -> None:
        """原稿が確定してから、先に盲検、次に監査パックの順で受け、誠実な監査役の返答で受領証を保存する。"""
        if blind:
            self.pass_blind()
        pack = audit.create_audit_pack(self.topic, nonce=NONCE, now=NOW)
        secret = json.loads((self.topic / "ledger" / "audit-pack-secret.json").read_text(encoding="utf-8"))
        planted = [item["id"] for item in pack["review_copy"]["items"]
                   if hashlib.sha256(f"{pack['nonce']}:{item['id']}".encode("utf-8")).hexdigest() in set(secret["planted_hashes"])]
        response = {"nonce": pack["nonce"], "bundle_hashes": pack["bundle_hashes"], "assurance_tier": tier,
                    "detected_planted_ids": planted, "concerns": []}
        self.assertEqual(audit.verify_audit_response(self.topic, response, now=NOW)["status"], "verified")

    def build(self, **kwargs) -> dict:
        return view.build_view(self.topic, **kwargs)

    def page(self, name: str = "view.html") -> str:
        return (self.topic / name).read_text(encoding="utf-8")

    def write_digest(self, levels: dict | None = None) -> Path:
        sentence = {"text": "キャッシュは遅延を下げる。", "quotes": [{"file": "a.md", "line": 2, "text": "Latency dropped to 42 ms"}]}
        level = {"summary": [sentence], "terms": [{"term": "遅延", "sentences": [sentence]}],
                 "answers": [{"claim": "遅延は下がるか", "sentences": [sentence]}],
                 "quiz": [{"q": "遅延はどう変わったか", "answer": [sentence]}]}
        data = {"title": "学習用の題", "question": "なぜ速くなるか",
                "levels": levels if levels is not None else {"lv1": level, "lv2": level, "lv3": level}}
        path = self.topic / "digest.json"
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return path


class BuildTests(TopicCase):
    def test_default_views_csp_and_snapshot(self):
        self.audited()
        result = self.build()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["views"], ["insight", "audit"])
        self.assertEqual(Path(result["path"]).name, "view.html")
        page = self.page()
        csp = re.search(r'http-equiv="Content-Security-Policy" content="([^"]+)"', page).group(1)
        for needle in ("default-src 'none'", "base-uri 'none'", "form-action 'none'", "sha256-"):
            self.assertIn(needle, csp)
        self.assertNotIn("unsafe-eval", csp)
        self.assertNotIn("study", result["views"])
        snapshot = re.search(r'<meta name="imozuru-sources-snapshot" content="(v1:\d+:[0-9a-f]{16})"', page)
        self.assertIsNotNone(snapshot)
        count, digest = dash.insight_snapshot(self.topic / "view.html")
        self.assertEqual(snapshot.group(1), f"v1:{count}:{digest}")

    def test_gear_three_view_is_refused_until_the_blind_quiz_passes(self):
        """Gear 3 は盲検の合格が前提。未実施なら view.html を出力せず、実施して監査を受け直せば出力する。"""
        self.audited(blind=False)
        refused = self.build()
        self.assertFalse(refused["ok"])
        self.assertIn("blind_missing", {e["code"] for e in refused["hard_errors"]})
        self.assertFalse((self.topic / "view.html").exists())
        self.pass_blind()
        self.audited(blind=False)
        self.assertTrue(self.build()["ok"])

    def test_no_snapshot_meta_without_sources(self):
        # 原文の保存先（sources/）が無い調査には、スナップショットのメタ情報を付けない
        digest_topic = self.topic.parent / "digest-only"
        digest_topic.mkdir()
        (digest_topic / "digest.json").write_text(json.dumps({"levels": {"lv1": {"summary": []}}}), encoding="utf-8")
        view.build_view(digest_topic)
        self.assertNotIn("imozuru-sources-snapshot", (digest_topic / "view.html").read_text(encoding="utf-8"))

    def test_markdown_body_is_preserved(self):
        self.audited()
        self.build()
        body = panel(self.page(), "insight")
        for needle in ("<h2>結論</h2>", "<strong>2.5 GiB</strong>", "<em>遅延</em>", "<table>", "<th>項目</th>",
                       "<li>箇条書きの項目 <code>inline</code> を含む</li>", '<pre><code class="language-python">value = 1',
                       '<aside class="rival" role="note">', "対立する説明：独立計測では遅延がさらに低い"):
            self.assertIn(needle, body, needle)
        self.assertNotIn("[^F", body)
        self.assertNotIn("<!--", body)
        page = self.page()
        self.assertIn("<title>メモリと遅延の検討</title>", page)
        self.assertEqual(page.count("<h1>"), 1)  # 原稿の最初の H1 はページの題になり、本文で二重にならない
        # 本文に内部 ID を出さない（引用カードは番号だけ）
        self.assertIsNone(re.search(r"\b[FDRPA][1-9][0-9]*\b", body), re.findall(r"\b[FDRPA][1-9][0-9]*\b", body))

    def test_citations_link_to_quote_cards_with_only_surrounding_lines(self):
        self.audited()
        self.build()
        body = panel(self.page(), "insight")
        self.assertIn('<a class="cite" href="#q-1">[1]</a>', body)
        self.assertIn('id="q-2"', body)
        card = re.search(r'<div class="qcard" id="q-2">.*?</div>', body, re.S).group(0)
        # F2 は a.md の 2 行目。前後 3 行までが入り、原文の 5 行目（範囲の外）も入るが、ファイル全体の別資料は入らない
        self.assertIn("Latency dropped to 42 ms", card)
        self.assertIn("The cache uses 2.5 GiB", card)
        self.assertIn("Line five of the first source.", card)
        self.assertNotIn("Independent tests show", card)
        self.assertIn("<mark>", card)

    def test_xss_payload_is_escaped_everywhere(self):
        ledger_article = ARTICLE + "\n追加の記述として 3.5 ms という値もある[^F6]。\n"
        (self.topic / "article.md").write_text(ledger_article, encoding="utf-8")
        self.audited()
        self.build()
        page = self.page()
        self.assertNotIn("<script>alert(1)", page)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page)
        self.assertEqual(page.count("<script>"), 4)  # タブ・開閉・印刷・フレームの 4 つだけ（ハッシュで許可）
        self.assertEqual(view._link("javascript:alert(1)", "x"), "x")
        self.assertIn('rel="noopener noreferrer"', view._link("https://example.com/a", "a"))

    def test_chart_is_deterministic_svg_never_raw(self):
        self.audited()
        self.build()
        first = self.page()
        self.build()
        self.assertEqual(first, self.page())
        body = panel(first, "insight")
        self.assertIn('<figure class="chart">', body)
        self.assertIn("<svg", body)
        self.assertIn('role="img"', body)
        self.assertNotIn("<script", body.split("<figure")[1].split("</figure>")[0])

    def test_all_chart_types_render_from_verified_values_only(self):
        series = [{"name": "A", "points": [{"label": "x", "value": "1.5"}, {"label": "y", "value": "3"}]},
                  {"name": "B", "points": [{"label": "x", "value": "2"}]}]
        for kind, needle in (("bar", "<rect"), ("line", "<polyline"), ("scatter", "<circle"), ("table", "<table")):
            html_text = view.chart_html({"type": kind, "title": f"{kind}<b>", "series": series, "line": 1})
            self.assertIn(needle, html_text, kind)
            self.assertIn(f"{kind}&lt;b&gt;", html_text)
            self.assertNotIn("<b>", html_text)
            self.assertEqual(html_text, view.chart_html({"type": kind, "title": f"{kind}<b>", "series": series, "line": 1}))
        # 軸の数字（検証していない数）は作らない。値の文字は元の文字列のまま
        self.assertIn(">1.5<", view.chart_html({"type": "bar", "title": "t", "series": series}))

    def test_never_overwrites_legacy_html_and_rejects_their_names(self):
        self.audited()
        legacy = {name: f"<p>{name}</p>" for name in ("report.html", "digest.html", "insight.html")}
        for name, text in legacy.items():
            (self.topic / name).write_text(text, encoding="utf-8")
        before = {name: sha(self.topic / name) for name in legacy}
        self.build()
        self.assertEqual(before, {name: sha(self.topic / name) for name in legacy})
        for name in legacy:
            for target in (name, name.upper(), self.topic / name):
                with self.assertRaises(ValueError):
                    self.build(out_path=Path(target))
            result = run_script("view.py", "build", self.topic, "--out", name)
            self.assertEqual(result.returncode, 1)
        self.assertEqual(before, {name: sha(self.topic / name) for name in legacy})

    def test_output_is_confined_to_topic_html(self):
        self.audited()
        outside = self.topic.parent / "outside.html"
        outside.write_text("keep", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.build(out_path=outside)
        for name in ("sub/x.html", "x.txt", "article.md", "view-audit.html", "../escape.html"):
            with self.assertRaises(ValueError, msg=name):
                self.build(out_path=Path(name))
        (self.topic / "view.html").symlink_to(outside)
        with self.assertRaises(ValueError):
            self.build()
        self.assertEqual(outside.read_text(encoding="utf-8"), "keep")

    def test_custom_out_name_and_relative_path(self):
        self.audited()
        result = self.build(out_path=Path("custom.html"))
        self.assertEqual(Path(result["path"]), self.topic / "custom.html")
        self.assertTrue((self.topic / "custom.html").is_file())
        self.assertFalse((self.topic / "view.html").exists())

    def test_counts_dom_nodes(self):
        self.assertEqual(view.count_dom_nodes("<div><p>a</p><br/><img src='x'></div><script>var a='<b>';</script>"), 5)
        self.assertEqual(view.count_dom_nodes(""), 0)


class DisclosureTests(TopicCase):
    def test_self_audit_banner_and_threat_model(self):
        self.audited(tier="self")
        result = self.build()
        self.assertTrue(result["ok"])
        self.assertEqual(result["verdict"], "PASS_WITH_DISCLOSURE")
        self.assertGreaterEqual(result["disclosure_count"], 1)
        self.assertEqual(result["assurance_label"], "自己点検（独立監査済みではない）")
        page = self.page()
        insight = panel(page, "insight")
        for needle in ("PASS_WITH_DISCLOSURE", f'開示 {result["disclosure_count"]} 件', "自己点検（独立監査済みではない）",
                       "この保証が防げること・防げないこと", "同一権限の単一親による偽造", "同族モデルの共通盲点",
                       "監査の飛ばし忘れ"):
            self.assertIn(needle, insight, needle)
        for word in BANNED_WORDS:
            self.assertNotIn(word, page.lower() if word.isascii() else page)

    def test_assurance_labels_by_tier(self):
        labels = {"subagent": "同一ハーネス別コンテキスト監査", "adapter": "外部アダプタ異系統監査",
                  "human": "人間レビュー済み"}
        for tier, label in labels.items():
            with self.subTest(tier=tier):
                receipt = self.topic / "ledger" / "audit-receipt.json"
                if receipt.exists():
                    receipt.unlink()
                (self.topic / "ledger" / "audit-pack.json").unlink(missing_ok=True)
                self.audited(tier=tier)
                self.assertEqual(self.build()["assurance_label"], label)
                self.assertIn(label, self.page())

    def test_blocked_test_downgrades_claim_and_lists_handoff_urls(self):
        self.audited()
        # 影響する結論は原稿の本文か台帳の主張に含まれる文、失敗した URL は課題の target_urls の中から選ぶ
        audit.register_open_test(self.topic, test_id="T1", description="一次の計測を確かめる", priority="high",
                                 dependent_claims=["遅延は 42 ms まで下がった"],
                                 target_urls=["https://example.com/paywalled", "https://example.com/gone"], now=NOW)
        audit.update_open_test(self.topic, "T1", status="externally_blocked",
                               proof={"fetch_fail_urls": ["https://example.com/gone"]}, now=NOW)
        # 課題の登録は原稿・台帳のハッシュ束を変えないため、受領証はそのまま有効
        result = self.build()
        self.assertTrue(result["ok"], result)
        insight = panel(self.page(), "insight")
        self.assertIn("未解決／判定不能", insight)
        self.assertIn("<b>遅延は 42 ms まで下がった</b>", insight)  # 降格した結論の欄
        self.assertIn('href="https://example.com/paywalled"', insight)
        self.assertIn('href="https://example.com/gone"', insight)
        audit_panel = panel(self.page(), "audit")
        self.assertIn("externally_blocked", audit_panel)
        self.assertIn("反証課題", audit_panel)

    def test_blind_failure_is_stamped(self):
        spec = {qid: {"prompt": f"{qid} の問い", "correct": "正解", "distractors": ["外れ1", "外れ2", "外れ3"]}
                for qid in audit.BLIND_QUESTIONS}
        audit.generate_blind_quiz(self.topic, spec=spec, nonce=NONCE, now=NOW)
        key = json.loads((self.topic / "ledger" / "blind-key.json").read_text(encoding="utf-8"))["answers"]
        wrong = {qid: next(letter for letter in audit.BLIND_LETTERS if letter != right) for qid, right in key.items()}
        for attempt in (1, 2, 3):
            if attempt > 1:  # 再試行は、再執筆（原稿の変更）が前提
                with (self.topic / "article.md").open("a", encoding="utf-8") as handle:
                    handle.write(f"\n再執筆その {attempt - 1}\n")
            audit.grade_blind_quiz(self.topic, wrong, attempt=attempt, now=NOW)
        self.audited(blind=False)  # 原稿の確定後に監査を受ける。盲検は上限まで落ちたため、開示つきで出る
        self.build()
        page = self.page()
        self.assertIn("盲検不合格", panel(page, "insight"))
        self.assertIn("盲検", panel(page, "audit"))

    def test_premise_audit_banner(self):
        record = audit.run_premise_audit(self.topic, question_quote="キャッシュは遅延を下げるか", refuting_fids=["F2"],
                                         round_completed=1, interactive=False, now=NOW)
        # 非対話の前提監査は、冒頭第 1 節に刻印を求める。刻印を入れた原稿に対して、盲検と監査を受ける
        (self.topic / "article.md").write_text(record["opening_stamp"] + "\n\n" + ARTICLE, encoding="utf-8")
        self.audited()
        self.build()
        insight = panel(self.page(), "insight")
        self.assertIn("前提監査", insight)
        self.assertIn(QUESTION, insight)

    def test_audit_view_has_every_section(self):
        self.audited()
        self.build()
        page = panel(self.page(), "audit")
        for needle in ("F1 → [1]", "F6（原稿では未引用）", "origin_key", "verified_primary", "2026-01-01", "公開日不明",
                       "ハッシュ束", "article_sha256", "対立する説明", "検証済みの事実"):
            self.assertIn(needle, page, needle)
        self.assertIn("The cache uses 2.5 GiB", page)

    def test_derived_and_experiments_in_audit_view(self):
        inputs = {"a": {"fid": "F1", "number": "2.5", "unit": "GiB"}, "b": {"fid": "F5", "number": "7.5", "unit": "GiB"}}
        ledger.add_derived(self.topic, expr="b - a", inputs=inputs, unit="GiB", label="差", now=NOW)
        experiment.run_t0(self.topic, expr="b - a", inputs=inputs, label="試算", now=NOW)
        self.audited()
        self.build()
        page = panel(self.page(), "audit")
        self.assertIn("派生式", page)
        self.assertIn("再計算値 5", page)
        self.assertIn("実験", page)
        self.assertIn("T0", page)
        self.assertIn("独立系統数へ算入しない", page)

    def test_hard_error_refuses_to_write(self):
        result = self.build()  # Gear 3 は監査の受領証が必須
        self.assertFalse(result["ok"])
        self.assertTrue(result["refused"])
        self.assertEqual(result["verdict"], "HARD_ERROR")
        self.assertFalse((self.topic / "view.html").exists())
        cli = run_script("view.py", "build", self.topic, "--json")
        self.assertEqual(cli.returncode, 1)
        self.assertFalse(json.loads(cli.stdout)["ok"])
        self.assertFalse((self.topic / "view.html").exists())
        forced = self.build(allow_hard_error=True)
        self.assertTrue(forced["ok"])
        self.assertIn("Hard Error", self.page())

    def test_gear2_without_receipt_works_with_warning(self):
        result = self.build(gear=2)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["gear"], 2)
        self.assertEqual(result["assurance_label"], "監査なし")
        self.assertIn("監査の受領証が無い", panel(self.page(), "insight"))


class StudyTests(TopicCase):
    def test_gear1_digest_only_auto_enables_study(self):
        digest_topic = self.topic.parent / "gear1"
        digest_topic.mkdir()
        original = json.dumps({"title": "題", "question": "問い", "levels": {k: {"summary": [{"text": "要旨", "quotes": []}]}
                                                                           for k in ("lv1", "lv2", "lv3")}}, ensure_ascii=False)
        (digest_topic / "digest.json").write_text(original, encoding="utf-8")
        result = view.build_view(digest_topic)
        self.assertEqual(result["views"], ["study"])
        self.assertEqual(result["gear"], 1)
        page = (digest_topic / "view.html").read_text(encoding="utf-8")
        for label in ("Lv1 初級", "Lv2 中級", "Lv3 専門"):
            self.assertIn(label, page)
        self.assertEqual((digest_topic / "digest.json").read_text(encoding="utf-8"), original)
        self.assertFalse((digest_topic / "digest.html").exists())

    def test_gear2_and_3_off_by_default_and_on_with_flag(self):
        self.write_digest()
        before = sha(self.topic / "digest.json")
        self.audited()
        self.assertNotIn("study", self.build()["views"])
        self.assertNotIn("study", self.build(gear=2)["views"])
        self.assertNotIn('id="panel-study"', self.page())
        self.assertEqual(self.build(include_study=True)["views"], ["insight", "audit", "study"])
        self.assertEqual(self.build(gear=2, include_study=True)["views"], ["insight", "audit", "study"])
        self.assertIn("Lv3 専門", panel(self.page(), "study"))
        self.assertEqual(before, sha(self.topic / "digest.json"))

    def test_gear1_with_article_auto_study(self):
        self.write_digest()
        self.audited()
        self.assertEqual(self.build(gear=1)["views"], ["insight", "audit", "study"])

    def test_quiz_off_by_default(self):
        self.write_digest()
        self.audited()
        self.build(include_study=True)
        self.assertNotIn("理解の確認", self.page())
        self.assertNotIn("遅延はどう変わったか", self.page())
        result = self.build(include_study=True, include_quiz=True)
        self.assertTrue(result["study_quiz"])
        study = panel(self.page(), "study")
        self.assertIn("理解の確認", study)
        self.assertIn("遅延はどう変わったか", study)

    def test_quiz_flag_without_study_is_ignored(self):
        self.write_digest()
        self.audited()
        result = self.build(include_quiz=True)
        self.assertFalse(result["study_quiz"])
        self.assertNotIn("理解の確認", self.page())

    def test_legacy_two_level_digest(self):
        level = {"summary": [{"text": "二水準の要旨", "quotes": []}]}
        self.write_digest({"lv1": level, "lv3": level})
        before = sha(self.topic / "digest.json")
        self.audited()
        self.build(include_study=True)
        study = panel(self.page(), "study")
        self.assertIn("Lv1 初級", study)
        self.assertIn("Lv3 専門", study)
        self.assertNotIn("Lv2 中級", study)
        self.assertEqual(before, sha(self.topic / "digest.json"))

    def test_levels_as_list_and_garbage_are_tolerated(self):
        self.write_digest([{"summary": [{"text": "一つ目", "quotes": []}]}, {"summary": ["文字列の文"]}])
        self.audited()
        self.build(include_study=True)
        self.assertIn("文字列の文", panel(self.page(), "study"))
        self.write_digest({"lv1": "壊れた編"})
        self.build(include_study=True)
        self.assertIn("水準の編が digest.json に無い", panel(self.page(), "study"))

    def test_study_requested_without_digest_is_refused(self):
        self.audited()
        with self.assertRaises(ValueError):
            self.build(include_study=True)
        digest = self.topic / "digest.json"
        digest.write_text("[]", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.build(include_study=True)
        digest.unlink()
        digest.symlink_to(self.topic / "article.md")
        with self.assertRaises(ValueError):
            self.build(include_study=True)

    def test_nothing_to_show_is_refused(self):
        empty = self.topic.parent / "empty"
        empty.mkdir()
        with self.assertRaises(ValueError):
            view.build_view(empty)


class BudgetTests(TopicCase):
    def test_audit_is_split_when_dom_exceeds(self):
        self.audited()
        full = self.build()
        self.assertFalse(full["audit_split"])
        self.assertIsNone(full["audit_file"])
        original = view.MAX_INITIAL_DOM_NODES
        view.MAX_INITIAL_DOM_NODES = full["dom_nodes"] - 5
        self.addCleanup(setattr, view, "MAX_INITIAL_DOM_NODES", original)
        split = self.build()
        self.assertTrue(split["audit_split"])
        self.assertEqual(split["audit_file"], "view-audit.html")
        self.assertLessEqual(split["dom_nodes"], view.MAX_INITIAL_DOM_NODES)
        page = self.page()
        self.assertIn('<a class="split-link" href="view-audit.html">', page)
        audit_page = self.page("view-audit.html")
        self.assertIn("F1 → [1]", audit_page)
        self.assertIn('href="view.html"', audit_page)
        self.assertNotIn("F1 → [1]", page)
        self.assertIn("imozuru-sources-snapshot", audit_page)

    def test_byte_budget_trims_quote_context(self):
        self.audited()
        full = self.build()
        original = view.MAX_HTML_BYTES
        view.MAX_HTML_BYTES = full["html_bytes"] - 1500
        self.addCleanup(setattr, view, "MAX_HTML_BYTES", original)
        result = self.build()
        self.assertTrue(result["ok"])
        self.assertLessEqual(result["html_bytes"], view.MAX_HTML_BYTES)
        self.assertTrue(result["audit_split"])
        self.assertFalse(result["body_truncated"] and result["html_bytes"] > view.MAX_HTML_BYTES)

    def test_body_truncated_as_last_resort(self):
        self.audited()
        probe = self.build()
        original = (view.MAX_HTML_BYTES, view.MAX_INITIAL_DOM_NODES)
        self.addCleanup(lambda: (setattr(view, "MAX_HTML_BYTES", original[0]), setattr(view, "MAX_INITIAL_DOM_NODES", original[1])))
        floor = view.count_dom_nodes(view.render_main(view.gather(self.topic, gear=None, include_study=None, include_quiz=False,
                                                                  article_path=None, allow_hard_error=False),
                                                      view.DETAIL_LEVELS[-1], split=True, keep_lines=0))
        view.MAX_INITIAL_DOM_NODES = floor + 6
        result = self.build()
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["body_truncated"])
        self.assertLessEqual(result["dom_nodes"], view.MAX_INITIAL_DOM_NODES)
        self.assertLess(result["dom_nodes"], probe["dom_nodes"])
        self.assertIn("途中までを表示しています", self.page())

    def test_impossible_budget_is_refused_not_overrun(self):
        self.audited()
        original = view.MAX_INITIAL_DOM_NODES
        view.MAX_INITIAL_DOM_NODES = 5
        self.addCleanup(setattr, view, "MAX_INITIAL_DOM_NODES", original)
        with self.assertRaises(ValueError):
            self.build()
        self.assertFalse((self.topic / "view.html").exists())

    def test_large_ledger_stays_within_real_limits(self):
        total = 230
        lines = "".join(f"Measurement {i} reports value {i} ms for case {i}.\n" for i in range(1, total + 1))
        (self.topic / "sources" / "big.md").write_text(lines, encoding="utf-8")
        with (self.topic / "fetch-log.jsonl").open("a", encoding="utf-8") as f:
            f.write(jsonl({"status": "OK", "at": NOW, "name": "big", "url": "https://example.com/big", "file": "big.md",
                           "published": "2026-04-01"}))
        for i in range(1, total + 1):
            ledger.add_fact(self.topic, file="big.md", line=i, text=f"Measurement {i} reports value {i} ms", now=NOW)
        facts = ledger.active_facts(self.topic)
        big = [fid for fid, f in facts.items() if f["file"] == "big.md"]
        paragraph = " ".join(f"ケース {i} は {i} ms だった[^{fid}]。" for i, fid in enumerate(big, start=1))
        (self.topic / "article.md").write_text(ARTICLE + "\n## 一覧\n\n" + paragraph + "\n", encoding="utf-8")
        self.audited()
        result = self.build()
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["audit_split"])
        self.assertLessEqual(result["html_bytes"], 2 * 1024 * 1024)
        self.assertLessEqual(result["dom_nodes"], 1500)
        self.assertTrue((self.topic / "view-audit.html").is_file())
        self.assertIn(f"{big[-1]} → [", self.page("view-audit.html"))


class A11yAndSafetyTests(TopicCase):
    def test_tab_roles_and_hidden_panels(self):
        self.write_digest()
        self.audited()
        self.build(include_study=True)
        page = self.page()
        self.assertEqual(page.count('role="tablist"'), 1)
        self.assertEqual(page.count('role="tab"'), 3)
        self.assertEqual(page.count('role="tabpanel"'), 3)
        self.assertEqual(len(re.findall(r'aria-selected="true"', page)), 1)
        self.assertEqual(len(re.findall(r'aria-controls="panel-(insight|audit|study)"', page)), 3)
        self.assertEqual(len(re.findall(r'class="view-panel" hidden>', page)), 2)
        self.assertIn(".view-panel[hidden]{display:none}", page)
        self.assertIn("ArrowRight", page)
        self.assertIn("'Home'", page)

    def test_css_rules(self):
        self.audited()
        self.build()
        page = self.page()
        self.assertIn("prefers-reduced-motion:reduce", page)
        self.assertIn("flex-wrap:wrap", view.VIEW_CSS)
        self.assertIn("min-height:44px", view.VIEW_CSS)
        for size, unit in re.findall(r"font-size:(\d+(?:\.\d+)?)(rem|px|em)", view.VIEW_CSS):
            self.assertGreaterEqual(float(size) * (1 if unit == "px" else 16), 14, f"{size}{unit}")
        style = "".join(re.findall(r"<style>(.*?)</style>", page, re.S))
        defined = set(re.findall(r"--([a-z0-9-]+):", style))
        used = set(re.findall(r"var\(--([a-z0-9-]+)", style))
        self.assertFalse(used - defined, used - defined)

    def test_no_external_resources_beyond_fonts(self):
        self.audited()
        self.build()
        page = self.page()
        for url in re.findall(r'(?:src|href)="(https?://[^"]+)"', re.sub(r'<a [^>]*>', "", page)):
            self.assertTrue(url.startswith("https://fonts.googleapis.com"), url)

    def test_cli_smoke_and_argparse_strict(self):
        self.audited()
        done = run_script("view.py", "build", self.topic, "--json")
        self.assertEqual(done.returncode, 0, done.stderr)
        data = json.loads(done.stdout)
        self.assertTrue(data["ok"])
        self.assertEqual(data["views"], ["insight", "audit"])
        self.assertTrue((self.topic / "view.html").is_file())
        text = run_script("view.py", "build", self.topic)
        self.assertEqual(text.returncode, 0)
        self.assertIn("view.html", text.stdout)
        self.assertEqual(run_script("view.py", "build", self.topic, "--incl").returncode, 2)
        self.assertEqual(run_script("view.py", "build", self.topic, "--gear", "4").returncode, 2)
        self.assertEqual(run_script("view.py").returncode, 2)
        study = run_script("view.py", "build", self.topic, "--include-study")
        self.assertEqual(study.returncode, 1)

    def test_executable_bits_and_hygiene(self):
        for name in ("view.py", "article.py", "audit.py", "ledger.py", "corpus.py", "experiment.py", "chain.py", "fetch.py"):
            self.assertTrue((SCRIPTS / name).stat().st_mode & stat.S_IXUSR, name)
        for path in (SCRIPTS / "view.py", SCRIPTS / "dashboard.py", Path(__file__)):
            text = path.read_text(encoding="utf-8")
            for token in PERSONAL_TOKENS:
                self.assertNotIn(token, text, f"{path.name}: {token}")
            for char in INVISIBLE:
                self.assertNotIn(char, text, f"{path.name}: {char!r}")


class DashboardW6Tests(unittest.TestCase):
    """旧世代（report・digest・insight）と v4（view・view-audit・article）の資産を、非破壊で並べて見せる。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for slug in ("legacy-topic", "v4-topic", "both-topic"):
            topic = self.root / slug
            (topic / "sources").mkdir(parents=True)
            (topic / "sources" / "a.md").write_text("alpha\n", encoding="utf-8")
            (topic / "map.md").write_text(f"# map: {slug}\n\n問い: {slug} の問い\n", encoding="utf-8")
        for name in ("report.html", "digest.html", "insight.html"):
            (self.root / "legacy-topic" / name).write_text(f"<!doctype html><title>{name}</title><p>{name}</p>", encoding="utf-8")
            (self.root / "both-topic" / name).write_text(f"<!doctype html><title>{name}</title><p>{name}</p>", encoding="utf-8")
        for slug in ("v4-topic", "both-topic"):
            self.write_view(self.root / slug)
            (self.root / slug / "article.md").write_text("# 原稿\n\n本文。\n", encoding="utf-8")

    def write_view(self, topic: Path, *, snapshot: str | None = None) -> None:
        count, digest = dash.sources_snapshot(topic / "sources")
        snap = snapshot or f"v1:{count}:{digest}"
        for name in ("view.html", "view-audit.html"):
            (topic / name).write_text(
                f'<!doctype html><html><head><meta charset="utf-8"><meta name="imozuru-sources-snapshot" content="{snap}">'
                f"<title>{name}</title></head><body><p>{name}</p></body></html>", encoding="utf-8")

    def collect(self) -> dict:
        return {t["slug"]: t for t in dash.collect(self.root, [])}

    def labels(self, slug: str) -> dict[str, str]:
        return dict(self.collect()[slug]["docs"])

    def test_legacy_topic_displays_three_untouched(self):
        before = {n: sha(self.root / "legacy-topic" / n) for n in ("report.html", "digest.html", "insight.html")}
        info = self.collect()["legacy-topic"]
        self.assertEqual([n for n, _ in info["docs"]], ["insight.html", "digest.html", "report.html", "map.md"])
        self.assertTrue(info["has_insight"])
        self.assertFalse(info["has_view"])
        self.assertEqual(info["primary_doc"], "insight.html")
        self.assertEqual(before, {n: sha(self.root / "legacy-topic" / n) for n in before})

    def test_v4_topic_displays_view_files_and_article(self):
        info = self.collect()["v4-topic"]
        self.assertEqual(dict(info["docs"]), {"view.html": "統合ビュー", "view-audit.html": "監査証跡",
                                               "article.md": "article.md", "map.md": "map.md"})
        self.assertTrue(info["has_view"])
        self.assertFalse(info["has_insight"])
        self.assertEqual(info["primary_doc"], "view.html")
        self.assertFalse(info["insight_stale"])
        self.assertFalse(info["view_stale"])

    def test_v4_topic_detects_source_drift_via_meta_tag(self):
        (self.root / "v4-topic" / "sources" / "b.md").write_text("beta\n", encoding="utf-8")
        info = self.collect()["v4-topic"]
        self.assertTrue(info["insight_stale"])
        self.assertTrue(info["view_stale"])
        self.assertEqual(info["insight_delta"], 1)
        page = dash.render(list(self.collect().values()), self.root)
        self.assertIn("原文 +1", page)

    def test_view_without_snapshot_is_not_stale(self):
        (self.root / "v4-topic" / "view.html").write_text("<!doctype html><title>x</title><p>x</p>", encoding="utf-8")
        info = self.collect()["v4-topic"]
        self.assertFalse(info["insight_stale"])
        self.assertFalse(info["view_stale"])

    def test_both_generations_side_by_side(self):
        info = self.collect()["both-topic"]
        self.assertEqual([n for n, _ in info["docs"]],
                         ["insight.html", "view.html", "view-audit.html", "digest.html", "report.html", "article.md", "map.md"])
        self.assertEqual(info["primary_doc"], "view.html")
        self.assertTrue(info["has_insight"] and info["has_view"])
        topic_html = dash.topic_html(info)
        for name in ("insight.html", "view.html", "view-audit.html", "digest.html", "report.html", "article.md"):
            self.assertIn(f'data-doc="both-topic/{name}"', topic_html)

    def test_page_and_map_point_to_primary_doc(self):
        topics = list(self.collect().values())
        page = dash.render(topics, self.root)
        self.assertIn('data-doc-target="v4-topic/view.html"', page)
        self.assertIn('data-doc-target="legacy-topic/insight.html"', page)
        self.assertIn('data-doc-target="both-topic/view.html"', page)
        self.assertIn("<dt>洞察</dt><dd><b>3</b>件</dd>", page)
        data = dash.build_map_data(topics, {}, [])
        docs = {t["slug"]: t["doc"] for t in data["root"]["children"][0]["topics"]}
        self.assertEqual(docs["v4-topic"], "v4-topic/view.html")
        self.assertEqual(docs["legacy-topic"], "legacy-topic/insight.html")

    def test_bundle_copies_all_four_html_files(self):
        dest = self.root.parent / (self.root.name + "-bundle-w6")
        self.addCleanup(lambda: __import__("shutil").rmtree(dest, ignore_errors=True))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(dash.write_bundle(dash.collect(self.root, []), self.root, dest), 0)
        for name in ("insight.html", "view.html", "view-audit.html", "digest.html", "report.html"):
            self.assertTrue((dest / "both-topic" / name).is_file(), name)
        self.assertTrue((dest / "both-topic" / "article.md").is_file())
        self.assertIn('class="imz-hud"', (dest / "both-topic" / "view.html").read_text(encoding="utf-8"))
        # 原文の束は元のまま（変更しない）
        self.assertIn("view.html", (self.root / "both-topic" / "view.html").read_text(encoding="utf-8"))

    def test_serve_returns_view_files(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), dash.make_handler(self.root, [], "kk"))
        server.RequestHandlerClass.log_message = lambda *a: None
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        for rel in ("v4-topic/view.html", "v4-topic/view-audit.html", "both-topic/insight.html"):
            body = urllib.request.urlopen(f"{base}/{rel}?k=kk").read().decode("utf-8")
            self.assertIn(rel.split("/")[1], body)
        md = urllib.request.urlopen(f"{base}/v4-topic/article.md?k=kk").read().decode("utf-8")
        self.assertIn("本文", md)

    def test_symlinked_view_is_not_listed(self):
        outside = self.root.parent / "outside-view.html"
        outside.write_text("<p>secret</p>", encoding="utf-8")
        (self.root / "legacy-topic" / "view.html").symlink_to(outside)
        self.assertNotIn("view.html", self.labels("legacy-topic"))
        outside.unlink()

    def test_synthesis_v1_and_v2_render_without_mutation(self):
        files = {}
        specs = {
            "v1-string": {"title": "旧形式", "question": "問い", "date": "2026-10-01", "thesis": "文字列の主張",
                          "topics": ["legacy-topic"]},
            "v1-dict": {"title": "旧形式の辞書", "thesis": {"statement": "辞書の主張"}, "topics": ["legacy-topic"]},
            "v2": {"schema_version": 2, "title": "新形式", "question": "新しい問い", "date": "2026-12-01",
                   "thesis": {"statement": "新形式の主張", "extra": [1, 2]},
                   "topics": [{"slug": "v4-topic", "role": "main"}, "both-topic", 7, None, {"slug": "../x"}],
                   "category": {"id": "creative"}, "new_field": {"a": 1}},
            "v2-weird": {"schema_version": 2, "thesis": 42, "topics": "not-a-list", "category": ["x"], "title": 5},
            "v1-empty": {},
        }
        for slug, data in specs.items():
            folder = self.root / "insights" / slug
            folder.mkdir(parents=True)
            (folder / "insight.html").write_text(f"<!doctype html><title>{slug}</title><body>{slug}</body>", encoding="utf-8")
            (folder / "synthesis.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            files[slug] = sha(folder / "synthesis.json")
        found = {i["slug"]: i for i in dash.collect_insights(self.root, dash.load_shelf(self.root))}
        self.assertEqual(set(found), set(specs))
        self.assertEqual(found["v1-string"]["thesis"], "文字列の主張")
        self.assertEqual(found["v1-dict"]["thesis"], "辞書の主張")
        self.assertEqual(found["v2"]["thesis"], "新形式の主張")
        self.assertEqual(found["v2"]["topics"], ["v4-topic", "both-topic"])
        self.assertEqual(found["v2"]["title"], "新形式")
        self.assertEqual(found["v2-weird"]["topics"], [])
        self.assertEqual(found["v2-weird"]["thesis"], "")
        self.assertEqual(found["v1-empty"]["title"], "v1-empty")
        page = dash.render(dash.collect(self.root, []), self.root)
        for slug in specs:
            self.assertIn(f'id="i-{slug}"', page)
        self.assertEqual(files, {s: sha(self.root / "insights" / s / "synthesis.json") for s in specs})

    def test_synthesis_fields_accepts_non_dict(self):
        for value in (None, [], "text", 3):
            self.assertEqual(dash.synthesis_fields(value), {})

    def test_broken_synthesis_json_is_ignored(self):
        folder = self.root / "insights" / "broken"
        folder.mkdir(parents=True)
        (folder / "insight.html").write_text("<!doctype html><title>壊れ</title>", encoding="utf-8")
        (folder / "synthesis.json").write_text("{not json", encoding="utf-8")
        found = {i["slug"]: i for i in dash.collect_insights(self.root, {})}
        self.assertEqual(found["broken"]["title"], "壊れ")


class ReviewFixViewTests(TopicCase):
    """異系統レビュー（Wave 1D）の指摘: リンクの検査・コメント分割・分離ページの名前と上限・盲検と実験の表示・引き継ぎ・索引ファイル。"""

    def test_link_validates_the_unescaped_url_then_escapes_once(self):
        self.assertEqual(view._link("&#x68;ttps://example.com/a?b=1&amp;c=2", "資料"),
                         '<a href="https://example.com/a?b=1&amp;c=2" target="_blank" rel="noopener noreferrer">資料</a>')
        self.assertIn('href="https://example.com/x?a=1&amp;b=2"', view._link("https://example.com/x?a=1&b=2", "t"))
        for bad in ("http:../../index.html", "https://user:pw@example.com/", "javascript:alert(1)", "https:///x",
                    "https://example.com/a\x01", "&#x6a;avascript:alert(1)"):
            with self.subTest(url=bad):
                self.assertNotIn("<a ", view._link(bad, "t"))

    def test_inline_code_comment_marker_does_not_swallow_the_body(self):
        text = "前の文。`<!--` は HTML コメントの始まりを表す記号。\n\n後ろの文は残る。"
        segments = view._comment_segments(text)
        self.assertEqual([seg[0] for seg in segments], ["md"])
        self.assertIn("後ろの文は残る。", segments[0][1])
        # 本物の未終了コメントは、そこから後ろだけ捨てる。閉じたコメントの rival 区画は今までどおり読む
        self.assertEqual(view._comment_segments("残る\n<!-- 閉じない\n捨てる"), [("md", "残る\n")])
        self.assertEqual(view._comment_segments("a <!-- rival:R1 --> b <!-- /rival --> c"),
                         [("md", "a "), ("rival_open", "R1"), ("md", " b "), ("rival_close",), ("md", " c")])
        self.assertEqual(view._comment_segments("`<!-- rival:R1 -->` は書き方の例"), [("md", "`<!-- rival:R1 -->` は書き方の例")])

    def test_article_with_inline_comment_marker_builds_whole_body(self):
        (self.topic / "article.md").write_text(ARTICLE.replace("## 結論\n", "## 結論\n\nコードの `<!--` は始まりの記号。\n"),
                                               encoding="utf-8")
        self.audited()
        self.build()
        self.assertIn("平均のメモリ使用量は", self.page())

    def test_pages_json_sidecar_is_not_read_as_a_quote_source(self):
        (self.topic / "sources" / "a.md.pages.json").write_text('{"pages":[1]}', encoding="utf-8")
        reader = view.SourceReader(self.topic)
        self.assertIsNone(reader.lines("a.md.pages.json"))
        self.assertIsNotNone(reader.lines("a.md"))

    def test_blind_correct_count_is_shown(self):
        experiment.write_json_object(self.topic, audit.BLIND_RESULT_FILE,
                                     {"status": "passed", "passed": True, "attempt": 1, "correct_count": 4})
        material = view.gather(self.topic, gear=None, include_study=None, include_quiz=False, article_path=None,
                               allow_hard_error=True)
        html_text = view._blind_section(material)
        self.assertIn("正解 4", html_text)

    def test_experiment_without_expr_shows_tier_and_code_hash(self):
        entry = view._experiment_entry({"id": "X1", "tier": "T1", "label": "再計算", "code_sha256": "ab" * 32, "result": "3.5",
                                        "isolation_disclosure": "隔離の開示"})
        self.assertNotIn("<code></code>", entry)
        self.assertIn("T1", entry)
        self.assertIn("再計算", entry)
        self.assertIn("<code>" + "ab" * 6 + "</code>", entry)
        self.assertNotIn("ab" * 7, entry)
        t0 = view._experiment_entry({"id": "X2", "tier": "T0", "label": "試算", "expr": "b - a", "result": "5"})
        self.assertIn("<code>b - a</code>", t0)

    def test_structured_handoffs_show_vision_required_and_image_urls(self):
        closure = {"handoff_urls": ["https://example.com/plain", "https://example.com/pic"],
                   "handoffs": [{"url": "https://example.com/pic", "kind": "image_locked", "handoff": "vision_required",
                                 "image_urls": ["https://example.com/i1.png", "javascript:alert(1)"], "reason": "画像だけの資料"},
                                {"url": "https://example.com/wall", "kind": "walled", "reason": "ログインが要る"}]}
        items = view._handoff_items(closure)
        joined = "".join(items)
        self.assertIn("画像を見て確かめる", joined)
        self.assertIn('href="https://example.com/i1.png"', joined)
        self.assertNotIn('href="javascript:', joined)
        self.assertIn("画像だけの資料", joined)
        self.assertIn('href="https://example.com/wall"', joined)
        self.assertEqual(joined.count('href="https://example.com/pic"'), 1)  # handoff_urls と重ねて数えない
        self.assertIn('href="https://example.com/plain"', joined)
        # 構造化の引き継ぎが無い従来の入力
        self.assertEqual(len(view._handoff_items({"handoff_urls": ["https://example.com/a"]})), 1)

    def test_node_level_handoff_without_a_url_never_renders_an_empty_link(self):
        """ヒットを伴わない画像ロックの申告は、url が空のまま引き継ぎになる。空の <a href=""> にせず、枝の名前で示す。"""
        closure = {"handoffs": [{"url": "", "kind": "image_locked", "node_id": "R2", "reason": "画像だけの枝"},
                                {"url": "", "kind": "image_locked", "node_id": "R2", "reason": "同じ枝の重複"},
                                {"url": "", "kind": "walled", "node_id": "R3"},
                                {"url": "", "kind": "walled"},
                                {"url": "https://example.com/wall", "kind": "walled"}],
                   "handoff_urls": ["", "https://example.com/wall"]}
        items = view._handoff_items(closure)
        joined = "".join(items)
        self.assertNotIn('href=""', joined)
        self.assertEqual(joined.count("<span>枝 R2</span>"), 1)  # (url, node_id, kind) が同じものは 1 件にまとめる
        self.assertIn("<span>枝 R3</span>", joined)
        self.assertIn("<span>引き継ぎ</span>", joined)
        self.assertIn("画像だけの枝", joined)
        self.assertIn("画像を見て確かめる", joined)
        self.assertEqual(joined.count('href="https://example.com/wall"'), 1)  # URL ありは URL で重複を除く
        self.assertEqual(len(items), 4)

    def test_public_text_hides_experiment_ids(self):
        self.assertEqual(view.public_text("X1 と F2 を使った", {"F2": 1}), "一部の記録 と [1] を使った")
        self.assertEqual(view.public_text("Model X1Carbon と SX5", {}), "Model X1Carbon と SX5")


class ReviewFixBudgetTests(TopicCase):
    def squeeze_dom(self) -> dict:
        full = self.build()
        original = view.MAX_INITIAL_DOM_NODES
        view.MAX_INITIAL_DOM_NODES = full["dom_nodes"] - 5
        self.addCleanup(setattr, view, "MAX_INITIAL_DOM_NODES", original)
        return full

    def test_custom_out_name_links_its_own_audit_page_both_ways(self):
        self.audited()
        self.squeeze_dom()
        result = self.build(out_path=Path("custom.html"))
        self.assertTrue(result["audit_split"])
        self.assertEqual(result["audit_file"], "custom-audit.html")
        self.assertIn('href="custom-audit.html"', self.page("custom.html"))
        self.assertIn('href="custom.html"', self.page("custom-audit.html"))
        self.assertFalse((self.topic / "view-audit.html").exists())

    def test_rebuild_into_one_page_removes_the_stale_split_audit(self):
        self.audited()
        full = self.squeeze_dom()
        self.assertTrue(self.build()["audit_split"])
        self.assertTrue((self.topic / "view-audit.html").is_file())
        view.MAX_INITIAL_DOM_NODES = full["dom_nodes"] + 100
        result = self.build()
        self.assertFalse(result["audit_split"])
        self.assertFalse((self.topic / "view-audit.html").exists())

    def test_rebuild_leaves_a_hand_made_file_of_the_same_name_alone(self):
        self.audited()
        mine = self.topic / "custom-audit.html"
        mine.write_text("<!doctype html><title>手書き</title><p>残す</p>", encoding="utf-8")
        self.assertFalse(self.build(out_path=Path("custom.html"))["audit_split"])
        self.assertEqual(mine.read_text(encoding="utf-8"), "<!doctype html><title>手書き</title><p>残す</p>")

    def test_fit_audit_shrinks_item_counts_until_it_fits_or_refuses(self):
        self.audited()
        material = view.gather(self.topic, gear=None, include_study=None, include_quiz=False, article_path=None,
                               allow_hard_error=False)
        last = view.DETAIL_LEVELS[-1]
        shrunk = view.Detail(last.context, last.line_cap, last.study_quotes, 0)
        full_nodes = view.count_dom_nodes(view.render_audit_page(material, last))
        floor_nodes = view.count_dom_nodes(view.render_audit_page(material, shrunk))
        self.assertLess(floor_nodes, full_nodes)
        original = view.MAX_INITIAL_DOM_NODES
        view.MAX_INITIAL_DOM_NODES = floor_nodes
        self.addCleanup(setattr, view, "MAX_INITIAL_DOM_NODES", original)
        page = view.fit_audit(material)
        self.assertTrue(view.within_budget(page))
        self.assertIn("省略しました", page)
        view.MAX_INITIAL_DOM_NODES = 3
        with self.assertRaises(ValueError):
            view.fit_audit(material)

    def test_impossible_audit_budget_writes_nothing(self):
        self.audited()
        self.squeeze_dom()
        (self.topic / "view.html").unlink()
        view.MAX_INITIAL_DOM_NODES = min(view.MAX_INITIAL_DOM_NODES, 3)
        with self.assertRaises(ValueError):
            self.build()
        self.assertFalse((self.topic / "view-audit.html").exists())
        self.assertFalse((self.topic / "view.html").exists())


class ReviewFixDashboardTests(unittest.TestCase):
    """DashboardW6Tests と同じ材料（legacy・v4・both の3トピック）で、再生成の案内・陳腐化バッジ・索引の除外を確認する。

    継承せずに部品だけ借りる。継承すると、元の試験まで二重に走る。
    """

    setUp = DashboardW6Tests.setUp
    write_view = DashboardW6Tests.write_view
    collect = DashboardW6Tests.collect

    def test_v4_topic_points_to_view_py_for_regeneration(self):
        (self.root / "v4-topic" / "sources" / "b.md").write_text("beta\n", encoding="utf-8")
        info = self.collect()["v4-topic"]
        topic_html = dash.topic_html(info)
        self.assertIn("view.py build", topic_html)
        self.assertNotIn("imogui で再生成", topic_html)

    def test_insight_html_topic_keeps_imogui_hint(self):
        for name in ("report.html", "digest.html", "insight.html"):
            (self.root / "legacy-topic" / name).write_text(f"<!doctype html><title>{name}</title>", encoding="utf-8")
        count, digest = dash.sources_snapshot(self.root / "legacy-topic" / "sources")
        (self.root / "legacy-topic" / "insight.html").write_text(
            f'<!doctype html><html><head><meta name="imogui-sources-snapshot" content="v1:{count}:{digest}"></head></html>',
            encoding="utf-8")
        (self.root / "legacy-topic" / "sources" / "b.md").write_text("beta\n", encoding="utf-8")
        topic_html = dash.topic_html(self.collect()["legacy-topic"])
        self.assertIn("imogui で再生成", topic_html)
        self.assertNotIn("view.py build", topic_html)

    def test_coexisting_view_html_stale_shows_note_and_badge(self):
        (self.root / "both-topic" / "sources" / "b.md").write_text("beta\n", encoding="utf-8")
        info = self.collect()["both-topic"]
        self.assertTrue(info["insight_stale"])  # primary_doc の view.html が古いため stale が立つ
        self.assertTrue(info["view_stale"])
        self.assertTrue(dash.topic_stale(info))
        self.assertIn("view.py build", dash.topic_html(info))
        page = dash.render(list(self.collect().values()), self.root)
        self.assertRegex(page, r'data-slug="both-topic"[^>]*data-stale="1"')
        self.assertIn('<span class="chip stale">原文 +1</span>', page)

    def test_print_selectors_open_view_html_details(self):
        self.assertEqual(dash.PRINT_NOW_JS.count("details.level"), 1)
        page = dash.render(list(self.collect().values()), self.root)
        for selector in ("details.level", "details.sq", "details.threat"):
            self.assertIn(selector, page)

    def test_started_at_ignores_pages_json_sidecar(self):
        topic = self.root / "v4-topic"
        os.utime(topic / "sources" / "a.md", (2_000_000_000, 2_000_000_000))
        sidecar = topic / "sources" / "a.pdf.pages.json"
        sidecar.write_text("{}", encoding="utf-8")
        os.utime(sidecar, (1_000_000_000, 1_000_000_000))
        self.assertEqual(dash.started_at(topic), 2_000_000_000)


class EditorialViewPolishTests(TopicCase):
    """脱 AI Slop（DESIGN-imozuru 準拠の紙面・図譜・折りたたみ・重複抑制）の回帰検査。"""

    def test_view_css_avoids_pill_badges_left_accent_bars_and_raw_colors(self):
        self.assertNotIn("border-radius:999px", view.VIEW_CSS)
        self.assertNotIn("border-left:4px", view.VIEW_CSS)
        self.assertIsNone(re.search(r"[:\s,(]#[0-9a-fA-F]{3,8}\b", view.VIEW_CSS))
        self.assertIsNone(re.search(r"oklch\(", view.VIEW_CSS))

    def test_header_deduplicates_matching_question_and_rival_heading(self):
        article_text = (
            f"# {QUESTION}\n\n## 結論\n\n平均は 2.5 GiB である[^F1]。遅延は 42 ms[^F2]。\n\n"
            "<!-- rival:R1 -->\n### 対立説明1：独立計測では遅延がさらに低い\n\n12.5 ms だった[^F4]。\n<!-- /rival -->\n"
        )
        (self.topic / "article.md").write_text(article_text, encoding="utf-8")
        self.audited()
        self.build()
        page = self.page()
        self.assertNotIn('<p class="question">', page)
        self.assertIn('<aside class="rival" role="note" aria-label="対立する説明"><h3>対立説明1：', page)
        self.assertNotIn('<p class="rival-tag">', page)

    def test_diverging_bar_chart_places_negative_labels_left_with_neg_class(self):
        chart = {"type": "bar", "title": "変化率", "series": [{"name": "差", "points": [
            {"label": "向上", "value": "90.2"}, {"label": "低下", "value": "-70"}]}]}
        html_text = view.chart_html(chart)
        self.assertIn('class="bar s-neg"', html_text)
        self.assertIn('text-anchor="end">-70<', html_text)
        self.assertIn('text-anchor="start">90.2<', html_text)
        self.assertNotIn('class="track"', html_text)

    def test_clean_window_lines_dedents_pdf_indentation(self):
        rows = [(10, "                                        Line A", True),
                (11, "                                        Line B", False)]
        cleaned = view._clean_window_lines(rows, 200)
        self.assertEqual(cleaned, [(10, "Line A", True), (11, "Line B", False)])


if __name__ == "__main__":
    unittest.main()
