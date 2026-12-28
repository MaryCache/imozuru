"""文書（SKILL.md・references/）に書かれたコマンド・例・リンクと、実装の契約が一致することを検証する。

対象は skills/imogui/ と skills/imozuru/。文書だけを直して実装を直し忘れる（またはその逆）事故を、
標準ライブラリだけで機械的に止める。見る契約は次の5つ。

1. imogui.py のサブコマンドとオプションが、文書の記述と実際の --help で一致する
2. schema-and-checks.md の最小例 JSON が、実際に check --strict を通る
3. fetch.py・ingest.py・digest.py の新しい指定（--origin・--published・route・deadends）を、実装が受ける
4. Markdown のリンクと、本文が名指す references/・scripts/ のファイルが実在する
5. skills/・tests/・tools/ の .py に、双方向制御文字などの不可視文字が混じっていない
"""

from __future__ import annotations

import importlib.util
import json
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IMOGUI_DIR = ROOT / "skills" / "imogui"
IMOZURU_DIR = ROOT / "skills" / "imozuru"
IMOGUI_PY = IMOGUI_DIR / "scripts" / "imogui.py"
IMOGUI_SKILL = IMOGUI_DIR / "SKILL.md"
IMOGUI_SCHEMA = IMOGUI_DIR / "references" / "schema-and-checks.md"
IMOZURU_DOCS = [
    IMOZURU_DIR / "SKILL.md",
    IMOZURU_DIR / "references" / "gear1.md",
    IMOZURU_DIR / "references" / "tools.md",
    IMOZURU_DIR / "references" / "search-routes.md",
]
SUBCOMMANDS = ("init", "check", "build", "catalog", "shelf")
# 文書が「トップレベルサブコマンドが受けるオプション」として約束している8つ。--help の側とも突き合わせる
IMOGUI_OPTIONS = {"--synthesis", "--sources", "--research-dir", "--topics", "--category", "--strict", "--json", "--force"}

# 禁止する不可視文字のコードポイント（Bidi の埋め込み・上書き・分離、ALM、LRM・RLM、行・段落区切り、ゼロ幅スペース、BOM）。
# この試験ファイル自体に生の文字を置かないよう、数値から組み立てる
INVISIBLE_CODEPOINTS = [*range(0x202A, 0x202F), *range(0x2066, 0x206A),
                        0x061C, 0x200E, 0x200F, 0x2028, 0x2029, 0x200B, 0xFEFF]
INVISIBLE_RE = re.compile("[" + "".join(chr(c) for c in INVISIBLE_CODEPOINTS) + "]")

# 許容リストは空を既定とする。生の不可視・双方向制御文字は 1 件でもあれば落とす
PENDING_FIX: set[tuple[str, int]] = set()


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def run_py(script: Path, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess:
    """スクリプトを分離モード（-I）の子プロセスで動かす。文字コードは明示する。"""
    return subprocess.run(
        [sys.executable, "-I", str(script), *args],
        capture_output=True, text=True, encoding="utf-8", input=stdin, timeout=60)


def help_options(script: Path, *sub: str) -> set[str]:
    """--help に出る「--で始まる」オプション名を集める（-h/--help は除く）。"""
    out = run_py(script, *sub, "--help")
    assert out.returncode == 0, out.stderr
    return set(re.findall(r"--[a-z][a-z-]*", out.stdout)) - {"--help"}


def prose_without_fences(text: str) -> str:
    """コードブロックを除いた本文。リンクの検査に使う。"""
    return re.sub(r"```.*?```", "", text, flags=re.S)


def fenced_blocks(text: str, lang: str) -> list[str]:
    return re.findall(rf"```{lang}\n(.*?)```", text, flags=re.S)


def load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class ImoguiCliContractTest(unittest.TestCase):
    """契約1: 文書のサブコマンド・オプションが実際の --help と一致する。"""

    def test_top_level_help_lists_the_documented_subcommands(self) -> None:
        out = run_py(IMOGUI_PY, "--help")
        self.assertEqual(out.returncode, 0, out.stderr)
        listed = re.search(r"\{([a-z,]+)\}", out.stdout)
        self.assertIsNotNone(listed, out.stdout)
        self.assertEqual(set(listed.group(1).split(",")), set(SUBCOMMANDS))

    def test_option_set_in_help_is_exactly_the_documented_five(self) -> None:
        actual: set[str] = set()
        for sub in SUBCOMMANDS:
            actual |= help_options(IMOGUI_PY, sub)
        self.assertEqual(actual, IMOGUI_OPTIONS)

    def test_command_table_lists_each_subcommand_with_its_exact_options(self) -> None:
        """schema-and-checks.md の「コマンド」表の書式が、各サブコマンドの --help のオプションと過不足なく一致する。"""
        text = read(IMOGUI_SCHEMA)
        for sub in SUBCOMMANDS:
            rows = re.findall(rf"`imogui\.py {sub}([^`]*)`", text)
            self.assertTrue(rows, f"{sub} の書式が表に無い")
            documented = set(re.findall(r"--[a-z][a-z-]*", rows[0]))
            self.assertEqual(documented, help_options(IMOGUI_PY, sub), f"{sub} の書式の表と --help が違う")

    def test_option_table_names_the_subcommands_that_really_accept_each_option(self) -> None:
        """「オプション」表の「対象」欄が、実際にそのオプションを受けるトップレベルサブコマンドと一致する。"""
        text = read(IMOGUI_SCHEMA)
        accepted = {sub: help_options(IMOGUI_PY, sub) for sub in SUBCOMMANDS}
        seen: set[str] = set()
        for flag, scope in re.findall(r"^\| `(--[a-z-]+)(?: [A-Z]+)?` \| ([^|]+) \|", text, flags=re.M):
            seen.add(flag)
            named = set(re.findall(r"`(init|check|build|catalog|shelf)`", scope))
            actual = {sub for sub in SUBCOMMANDS if flag in accepted[sub]}
            self.assertEqual(named, actual, f"{flag} の対象が文書と実装で違う")
        self.assertEqual(seen, IMOGUI_OPTIONS)

    def test_every_documented_command_line_uses_only_real_subcommands_and_options(self) -> None:
        shelf_subs = ("init", "set", "remove", "tree")
        shelf_opts = {s: help_options(IMOGUI_PY, "shelf", s) for s in shelf_subs}
        for doc in (IMOGUI_SKILL, IMOGUI_SCHEMA):
            matched = 0
            for sub, rest in re.findall(r'imogui\.py"?\s+(\w+)([^\n`]*)', read(doc)):
                matched += 1
                self.assertIn(sub, SUBCOMMANDS, f"{doc.name}: 存在しないサブコマンド {sub}")
                if sub == "shelf":
                    m = re.match(r"\s+(init|set|remove|tree)\b(.*)", rest)
                    if m:
                        flags = set(re.findall(r"--[a-z][a-z-]*", m.group(2)))
                        self.assertLessEqual(flags, shelf_opts[m.group(1)], f"{doc.name}: shelf {m.group(1)} に無いオプション")
                    continue
                flags = set(re.findall(r"--[a-z][a-z-]*", rest))
                self.assertLessEqual(flags, help_options(IMOGUI_PY, sub), f"{doc.name}: {sub} に無いオプション")
            self.assertGreater(matched, 0, f"{doc.name} に imogui.py のコマンド例が無い")

    def test_skill_md_mentions_every_subcommand_and_the_strict_json_check(self) -> None:
        text = read(IMOGUI_SKILL)
        for sub in SUBCOMMANDS:
            self.assertRegex(text, rf'imogui\.py"? {sub}\b')
        self.assertIn('imogui.py" check <topic_dir> --strict --json', text)


class ImoguiMinimalExampleTest(unittest.TestCase):
    """契約2: schema-and-checks.md の最小例が、本当に check --strict を通り、build できる。"""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.topic = Path(tmp.name) / "topic"
        (self.topic / "sources").mkdir(parents=True)
        blocks = fenced_blocks(read(IMOGUI_SCHEMA), "json")
        self.assertTrue(blocks, "最小例の JSON ブロックが無い")
        self.example = json.loads(blocks[0])
        quote = self.example["facts"][0]["quote"]
        # 例が名指す原文（a.md の quote.line 行目）を、その一節だけで作る
        lines = ["見出し"] + ["補助の行"] * (quote["line"] - 2) + [quote["text"]]
        (self.topic / "sources" / quote["file"]).write_text("\n".join(lines) + "\n", encoding="utf-8")
        (self.topic / "synthesis.json").write_text(
            json.dumps(self.example, ensure_ascii=False), encoding="utf-8")

    def test_minimal_example_passes_check_strict(self) -> None:
        out = run_py(IMOGUI_PY, "check", str(self.topic), "--strict", "--json")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual(json.loads(out.stdout)["status"], "PASS")

    def test_minimal_example_builds_both_outputs(self) -> None:
        out = run_py(IMOGUI_PY, "build", str(self.topic), "--strict")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertTrue((self.topic / "insight.md").is_file())
        self.assertTrue((self.topic / "insight.html").is_file())

    def test_example_declares_the_light_profile_it_claims(self) -> None:
        """文書は「profile を light にした最小の形」と説明している。説明と例が食い違わない。"""
        self.assertEqual(self.example["profile"], "light")

    def test_init_skeleton_is_rejected_until_filled(self) -> None:
        """文書の「空欄のままの骨組みは check が落とす」という約束。"""
        blank = self.topic.parent / "blank"
        self.assertEqual(run_py(IMOGUI_PY, "init", str(blank)).returncode, 0)
        out = run_py(IMOGUI_PY, "check", str(blank), "--json")
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        self.assertEqual(run_py(IMOGUI_PY, "init", str(blank)).returncode, 2)  # --force 無しの上書きは実行エラー
        self.assertEqual(run_py(IMOGUI_PY, "init", str(blank), "--force").returncode, 0)


class ImozuruProvenanceAndRouteContractTest(unittest.TestCase):
    """契約3: 文書にある fetch.py / ingest.py / digest.py の新しい指定を、実装が受け付ける。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.fetch = load_module(IMOZURU_DIR / "scripts" / "fetch.py", "docs_fetch_under_test")
        cls.docs = {p.name: read(p) for p in IMOZURU_DOCS}

    def test_every_doc_mentions_the_new_options(self) -> None:
        for name in ("SKILL.md", "tools.md"):
            for token in ("--origin", "--published", "deadends", "route"):
                self.assertIn(token, self.docs[name], f"{name} に {token} が無い")
        for token in ("--origin", "--published", "deadends", "route"):
            self.assertIn(token, self.docs["search-routes.md"])

    def test_fetch_parser_accepts_documented_options(self) -> None:
        args = self.fetch._parse_args(
            ["src", "n", "https://example.test/a", "--no-fallback",
             "--origin", "https://origin.example/x", "--published", "2026-12"])
        self.assertIsNotNone(args)
        self.assertFalse(args.allow_fallback)
        self.assertEqual(args.origin, "https://origin.example/x")
        self.assertEqual(args.published, "2026-12")
        unknown = self.fetch._parse_args(["src", "n", "https://example.test/a", "--origin=不明", "--published=不明"])
        self.assertEqual((unknown.origin, unknown.published), ("不明", "不明"))

    def test_fetch_rejects_bad_values_before_any_network_access(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            script = IMOZURU_DIR / "scripts" / "fetch.py"
            for bad in (["--origin", "ftp://example.test/x"], ["--published", "2026-13-40"],
                        ["--origin", "https://user:pw@example.test/x"]):
                out = run_py(script, tmp, "n", "https://example.invalid/a", *bad)
                self.assertEqual(out.returncode, 2, f"{bad}: {out.stdout}{out.stderr}")
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_documented_command_lines_use_only_supported_options(self) -> None:
        ingest_help = run_py(IMOZURU_DIR / "scripts" / "ingest.py", "--help").stdout
        supported = {
            "fetch.py": {"--no-fallback", "--wayback", *self.fetch._VALUE_OPTIONS},
            "ingest.py": set(re.findall(r"--[a-z][a-z-]*", ingest_help)) - {"--help"},
            "digest.py": {"--round", "--by", "--check", "--strict-paper-check"},
        }
        checked = 0
        for name, text in self.docs.items():
            for script, rest in re.findall(r"scripts/(fetch\.py|ingest\.py|digest\.py)([^\n`]*)", text):
                flags = set(re.findall(r"--[a-z][a-z-]*", rest))
                self.assertLessEqual(flags, supported[script], f"{name}: {script} に無いオプション {flags - supported[script]}")
                checked += 1
        self.assertGreater(checked, 0)

    def test_ingest_supports_origin_and_published_for_file_but_not_inbox(self) -> None:
        script = IMOZURU_DIR / "scripts" / "ingest.py"
        with tempfile.TemporaryDirectory() as tmp:
            out = run_py(script, str(Path(tmp) / "sources"), "--inbox", tmp, "--origin", "https://o.example/x")
            self.assertEqual(out.returncode, 2, out.stdout + out.stderr)
            out = run_py(script, str(Path(tmp) / "sources"), "--file", str(Path(tmp) / "none.md"),
                         "--published", "2026-99")
            self.assertEqual(out.returncode, 2, out.stdout + out.stderr)

    def test_digest_add_stores_route_and_deadends_from_the_documented_example(self) -> None:
        """search-routes.md の JSON 例をそのまま標準入力へ渡し、route と deadends が保存されること。"""
        example = next(b for b in fenced_blocks(self.docs["search-routes.md"], "json") if "deadends" in b)
        with tempfile.TemporaryDirectory() as tmp:
            out = run_py(IMOZURU_DIR / "scripts" / "digest.py", "add", tmp, "--round", "2", "--by", "検索役A",
                         stdin=example)
            self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
            saved = [json.loads(line) for line in read(Path(tmp) / "queries.jsonl").splitlines()]
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["route"], "R5")
        self.assertEqual(saved[0]["deadends"][0]["where"], "<探した場所>")
        self.assertEqual((saved[0]["round"], saved[0]["by"]), (2, "検索役A"))

    def test_digest_add_rejects_malformed_route_and_saves_nothing(self) -> None:
        bad_batches = [
            [{"query": "q1", "hits": []}, {"query": "q2", "hits": [], "route": 5}],
            [{"query": "q1", "hits": []}, {"query": "q2", "hits": [], "deadends": [{"note": "場所なし"}]}],
            [{"query": "q1", "hits": []}, {"query": "q2", "hits": [], "deadends": "なし"}],
        ]
        for batch in bad_batches:
            with tempfile.TemporaryDirectory() as tmp:
                out = run_py(IMOZURU_DIR / "scripts" / "digest.py", "add", tmp, stdin=json.dumps(batch))
                self.assertEqual(out.returncode, 1, f"{batch}: {out.stdout}{out.stderr}")
                self.assertFalse((Path(tmp) / "queries.jsonl").exists(), "誤った回の記録が1件でも残っている")

    def test_blank_route_is_not_saved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = run_py(IMOZURU_DIR / "scripts" / "digest.py", "add", tmp, "--round", "1",
                         stdin=json.dumps([{"query": "q", "hits": [], "route": "   "}]))
            self.assertEqual(out.returncode, 0, out.stderr)
            saved = json.loads(read(Path(tmp) / "queries.jsonl").splitlines()[0])
        self.assertNotIn("route", saved)


class MarkdownLinkTest(unittest.TestCase):
    """契約4: Markdown のリンクと、本文が名指すファイルが実在する。"""

    @staticmethod
    def markdown_files() -> list[Path]:
        files: list[Path] = []
        for skill in (IMOZURU_DIR, IMOGUI_DIR):
            for path in sorted(skill.rglob("*.md")):
                # *.tsuzuri/ は執筆の記録の置き場で、読み手に配るリンクではない
                if not any(part.endswith(".tsuzuri") for part in path.relative_to(skill).parts):
                    files.append(path)
        return files

    def test_markdown_files_are_found(self) -> None:
        names = {p.name for p in self.markdown_files()}
        self.assertTrue({"SKILL.md", "schema-and-checks.md", "search-routes.md", "tools.md"} <= names)

    def test_relative_links_point_to_existing_files(self) -> None:
        broken: list[str] = []
        for md in self.markdown_files():
            for target in re.findall(r"\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)", prose_without_fences(read(md))):
                if re.match(r"(?:[a-z][a-z0-9+.-]*:|#)", target, flags=re.I):
                    continue  # http(s)・mailto・同じページ内の見出し
                path = target.split("#", 1)[0]
                if path and not (md.parent / path).exists():
                    broken.append(f"{md.relative_to(ROOT)} -> {target}")
        self.assertEqual(broken, [])

    def test_named_references_and_scripts_exist(self) -> None:
        """本文が `references/x.md`・`scripts/x.py` と名指すファイルが、そのスキルの下に実在する。"""
        missing: list[str] = []
        for skill in (IMOZURU_DIR, IMOGUI_DIR):
            for md in (p for p in self.markdown_files() if skill in p.parents):
                # 「../imozuru/references/gear3.md」のように、他のスキルを指すパスは、この skill の下に無くてよい
                for rel in set(re.findall(r"(?<![\w./-])((?:references|scripts)/[\w.-]+\.(?:md|py))", read(md))):
                    if not (skill / rel).exists():
                        missing.append(f"{md.relative_to(ROOT)} -> {rel}")
        self.assertEqual(missing, [])

    def test_imogui_skill_links_both_references(self) -> None:
        links = set(re.findall(r"\]\((references/[\w.-]+\.md)\)", read(IMOGUI_SKILL)))
        self.assertEqual(links, {"references/synthesis-method.md", "references/schema-and-checks.md"})


V4_SCRIPTS = ("corpus", "jobs", "frontier", "ledger", "article", "experiment", "audit", "view", "adapter",
              "premises_watch")
GEAR1_DOCS = (IMOZURU_DIR / "SKILL.md", IMOZURU_DIR / "references" / "gear1.md",
              IMOZURU_DIR / "references" / "search-routes.md",
              IMOZURU_DIR / "references" / "output-formats.md")
GEAR2_DOC = IMOZURU_DIR / "references" / "gear2.md"
GEAR3_DOC = IMOZURU_DIR / "references" / "gear3.md"
CLI_DOCS = (IMOZURU_DIR / "SKILL.md", IMOZURU_DIR / "references" / "gear1.md",
            GEAR2_DOC, GEAR3_DOC, IMOZURU_DIR / "references" / "tools.md")


def byte_size(path: Path) -> int:
    return len(path.read_bytes())


def top_level_subcommands(script: Path) -> set[str]:
    """トップレベルの --help に出る {a,b,c} のサブコマンド名を集める。"""
    out = run_py(script, "--help")
    assert out.returncode == 0, out.stderr
    listed = re.search(r"\{([a-z0-9,-]+)\}", out.stdout)
    assert listed, out.stdout
    return set(listed.group(1).split(","))


class ProgressiveDisclosureAndV4DocsTest(unittest.TestCase):
    """契約6（W8）: 段階ロードの大きさの上限・ゲートの上限・v4 の CLI の例が、文書と実装で一致する。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.core = load_module(IMOZURU_DIR / "scripts" / "_core.py", "docs_core_under_test")
        cls.budgets = cls.core.DOC_BUDGETS

    def test_entry_skill_md_fits_its_budget(self) -> None:
        self.assertLessEqual(byte_size(IMOZURU_DIR / "SKILL.md"), self.budgets["skill_md"])

    def test_gear1_cumulative_fits_its_budget(self) -> None:
        total = sum(byte_size(p) for p in GEAR1_DOCS)
        self.assertLessEqual(total, self.budgets["gear1_total"], f"Gear 1 の累計 {total} バイト")

    def test_gear1_procedure_links_fit_the_always_read_budget(self) -> None:
        """Gear 1 の手順が呼ぶ references/ を SKILL.md から機械で抽出して合算し、上限に収める。

        tools.md は必要なときだけ引く補助の辞書で、Gear 1 の手順から常時の誘導を張らない（張ると 65 KB 近くになる）。
        海外言語の題材だけで読む multilingual.md は、その条件の文の中にあるときだけ常時の読み込みから外す。
        """
        text = read(IMOZURU_DIR / "SKILL.md")
        start = text.index("## Gear 1 の手順")
        section = text[start:text.index("\n## ", start + 1)]
        linked = set(re.findall(r"references/[\w.-]+\.md", section))
        self.assertNotIn("references/tools.md", linked, "Gear 1 の手順から tools.md へ常時誘導しない")
        conditional = {name for name in linked if re.search(rf"海外言語は `{re.escape(name)}` を読む", section)}
        self.assertLessEqual(conditional, {"references/multilingual.md"})
        always = linked - conditional
        self.assertEqual({IMOZURU_DIR / name for name in always}, {p for p in GEAR1_DOCS if p.name != "SKILL.md"},
                         "Gear 1 の手順が常時読む文書と、予算の対象（GEAR1_DOCS）が食い違っている")
        total = byte_size(IMOZURU_DIR / "SKILL.md") + sum(byte_size(IMOZURU_DIR / name) for name in always)
        self.assertLessEqual(total, self.budgets["gear1_total"], f"Gear 1 の常時の読み込み {total} バイト")

    def test_gear2_addition_and_cumulative_fit_their_budgets(self) -> None:
        added = byte_size(GEAR2_DOC)
        self.assertLessEqual(added, self.budgets["gear2_add"])
        total = sum(byte_size(p) for p in GEAR1_DOCS) + added
        self.assertLessEqual(total, self.budgets["gear2_total"], f"Gear 2 の累計 {total} バイト")

    def test_gear3_addition_and_cumulative_fit_their_budgets(self) -> None:
        added = byte_size(GEAR3_DOC)
        self.assertLessEqual(added, self.budgets["gear3_add"])
        total = sum(byte_size(p) for p in GEAR1_DOCS) + byte_size(GEAR2_DOC) + added
        self.assertLessEqual(total, self.budgets["gear3_total"], f"Gear 3 の累計 {total} バイト")

    def test_imogui_skill_md_fits_its_budget(self) -> None:
        self.assertLessEqual(byte_size(IMOGUI_SKILL), self.budgets["imogui_skill_md"])

    def test_budgets_are_ordered_and_immutable(self) -> None:
        b = self.budgets
        self.assertLessEqual(b["skill_md"], b["gear1_total"])
        self.assertLessEqual(b["gear1_total"] + b["gear2_add"], b["gear2_total"] + 1024)
        self.assertLess(b["gear2_total"], b["gear3_total"])
        with self.assertRaises(TypeError):
            b["skill_md"] = 1  # type: ignore[index]
        with self.assertRaises(TypeError):
            self.core.GEAR_GATE_CAPS[1] = 2  # type: ignore[index]

    def test_gate_registry_respects_the_caps_1_4_9(self) -> None:
        caps, gates = self.core.GEAR_GATE_CAPS, self.core.GEAR_GATES
        self.assertEqual(dict(caps), {1: 1, 2: 4, 3: 9})
        for gear in (1, 2, 3):
            self.assertLessEqual(len(gates[gear]), caps[gear])
            self.assertEqual(len(set(gates[gear])), len(gates[gear]))
        all_names = [name for gear in (1, 2, 3) for name in gates[gear]]
        self.assertEqual(len(set(all_names)), len(all_names), "同じゲートを2つのギアに置かない")

    def test_frontier_budgets_use_the_same_gate_caps(self) -> None:
        source = read(IMOZURU_DIR / "scripts" / "frontier.py")
        found = [int(n) for n in re.findall(r'"max_gates":\s*(\d+)', source)]
        self.assertEqual(found, [self.core.GEAR_GATE_CAPS[g] for g in (1, 2, 3)])

    def test_docs_declare_exactly_the_registered_gates(self) -> None:
        """gear2.md・gear3.md の「予算とゲート」の表が挙げるゲートの名前は、登録簿のそのギアのものと過不足なく一致する。

        登録簿にある名前だけに絞る（積集合を取る）と、表に余計なゲートや未登録のゲートが混じっても気づけない。
        表の節から抽出した名前の集合を、そのまま登録簿と比べる。
        """
        gates = self.core.GEAR_GATES
        every = {name for names in gates.values() for name in names}
        for gear, doc in ((2, GEAR2_DOC), (3, GEAR3_DOC)):
            section = re.search(r"^## 予算とゲート\n(.*?)(?=^## )", read(doc), flags=re.M | re.S)
            self.assertIsNotNone(section, f"{doc.name} に「予算とゲート」の節が無い")
            declared = set(re.findall(r"^\| `([a-z_]+)` \|", section.group(1), flags=re.M))
            self.assertEqual(declared, set(gates[gear]), f"{doc.name} のゲートの表")
            self.assertLessEqual(len(declared), self.core.GEAR_GATE_CAPS[gear])
        entry = read(IMOZURU_DIR / "SKILL.md")
        self.assertFalse(set(re.findall(r"`([a-z_]+)`", entry)) & every, "入口はゲートの名前を宣言しない（数だけを書く）")

    def test_entry_table_states_the_same_caps(self) -> None:
        rows = re.findall(r"^\| ([123]) \|(.+)$", read(IMOZURU_DIR / "SKILL.md"), flags=re.M)
        self.assertEqual([r[0] for r in rows], ["1", "2", "3"])
        stated = [int(re.match(r"\s*(\d+)", row.split("|")[2]).group(1)) for _, row in rows]
        self.assertEqual(stated, [self.core.GEAR_GATE_CAPS[g] for g in (1, 2, 3)])

    def test_entry_lazy_pointers_and_required_terms(self) -> None:
        text = read(IMOZURU_DIR / "SKILL.md")
        for token in ("references/gear1.md", "references/gear2.md", "references/gear3.md", "references/tools.md",
                      "references/search-routes.md", "references/output-formats.md", "references/multilingual.md",
                      "references/watch.md", "references/theory.md", "map.md", "見張り", "飽和", "空振り",
                      "fetch-log.jsonl", "corpus.jsonl", "frontier.json", "ledger/", "article.md", "view.html",
                      "watch-premises.jsonl", "report.html", "digest.html", "watch.tsv"):
            self.assertIn(token, text, f"SKILL.md に {token} が無い")
        self.assertRegex(text, r"(?m)^name: imozuru$")
        self.assertRegex(text, r"(?m)^license: MIT$")

    def test_v4_command_examples_match_real_help(self) -> None:
        subs = {name: top_level_subcommands(IMOZURU_DIR / "scripts" / f"{name}.py") for name in V4_SCRIPTS}
        nested = {"open-test": ("audit", {"register", "update", "list"})}
        seen: dict[str, int] = dict.fromkeys(V4_SCRIPTS, 0)
        pattern = re.compile(rf'scripts/({"|".join(V4_SCRIPTS)})\.py"?\s+([a-z][a-z0-9-]*)([^\n`]*)')
        for doc in CLI_DOCS:
            for name, sub, rest in pattern.findall(read(doc)):
                script = IMOZURU_DIR / "scripts" / f"{name}.py"
                self.assertIn(sub, subs[name], f"{doc.name}: {name}.py に無いサブコマンド {sub}")
                chain = [sub]
                if sub in nested and nested[sub][0] == name:
                    action = rest.split()[0] if rest.split() else ""
                    self.assertIn(action, nested[sub][1], f"{doc.name}: {name}.py {sub} に無い操作 {action}")
                    chain.append(action)
                flags = set(re.findall(r"--[a-z][a-z-]*", rest))
                self.assertLessEqual(flags, help_options(script, *chain),
                                     f"{doc.name}: {name}.py {' '.join(chain)} に無いオプション")
                seen[name] += 1
        self.assertEqual([n for n, c in seen.items() if c == 0], [], "文書に例が1つも無い v4 スクリプト")

    def test_fetch_and_chain_examples_use_only_real_options(self) -> None:
        fetch = load_module(IMOZURU_DIR / "scripts" / "fetch.py", "docs_fetch_wayback_under_test")
        supported = {"--no-fallback", "--wayback", *fetch._VALUE_OPTIONS}
        checked = 0
        for doc in CLI_DOCS:
            for rest in re.findall(r'scripts/fetch\.py"?\s+([^\n`]*)', read(doc)):
                self.assertLessEqual(set(re.findall(r"--[a-z][a-z-]*", rest)), supported, f"{doc.name}: {rest}")
                checked += 1
        self.assertGreaterEqual(checked, 3)
        wayback = [r for doc in CLI_DOCS for r in re.findall(r"--wayback", read(doc))]
        self.assertGreaterEqual(len(wayback), 3, "--wayback を SKILL.md・gear2.md・tools.md が説明する")
        for doc in CLI_DOCS:
            for rest in re.findall(r"scripts/chain\.py\s+(?:find|refs|cites|author)([^\n`]*)", read(doc)):
                self.assertLessEqual(set(re.findall(r"--[a-z][a-z-]*", rest)), {"--log", "--round"})

    def test_sources_snapshot_ignores_pages_index_identically_in_core_and_imogui(self) -> None:
        imogui = load_module(IMOGUI_PY, "docs_imogui_snapshot_under_test")
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "sources"
            (src / "sub").mkdir(parents=True)
            (src / "a.md").write_text("原文a\n", encoding="utf-8")
            (src / "sub" / "b.md").write_text("原文b\n", encoding="utf-8")
            (src / "c.pdf").write_bytes(b"%PDF-1.4 fake")
            (src / "c.txt").write_text("c の本文\n", encoding="utf-8")
            before_core, before_imogui = self.core.sources_snapshot(src), imogui.sources_snapshot(src)
            self.assertEqual(before_core, before_imogui)
            (src / "c.pages.json").write_text('{"pages": [1, 2]}', encoding="utf-8")
            (src / "sub" / "b.pages.json").write_text("{}", encoding="utf-8")
            after_core, after_imogui = self.core.sources_snapshot(src), imogui.sources_snapshot(src)
            self.assertEqual(after_core, after_imogui)
            self.assertEqual(after_core, before_core, ".pages.json は本数にもハッシュにも数えない")
            self.assertTrue(after_core.startswith("v1:3:"), after_core)

    def test_gear3_makes_no_signature_claim(self) -> None:
        text = read(GEAR3_DOC)
        self.assertNotIn("署名", text)
        self.assertNotIn("signature", text.lower())
        for tier in ("self", "subagent", "adapter", "human"):
            self.assertIn(f"`{tier}`", text)
        for gap in ("同族モデルの共通の盲点", "同じ権限を持つ単一の親による偽造"):
            self.assertIn(gap, text, "防げない範囲を正直に書く")

    def test_env_overrides_are_documented_as_user_only(self) -> None:
        for path in (IMOZURU_DIR / "SKILL.md", IMOZURU_DIR / "references" / "tools.md"):
            text = read(path)
            for env in ("IMOZURU_ALLOW_FAKE_IP", "IMOZURU_ALLOW_PRIVATE"):
                self.assertIn(env, text, f"{path.name} に {env} が無い")
            self.assertRegex(text, r"(エージェントは自分では設定しない|ユーザーだけが設定し)")
        self.assertIn("198.18.0.0/15", read(IMOZURU_DIR / "SKILL.md"))
        self.assertIn("IP リテラル", read(IMOZURU_DIR / "SKILL.md"))

    def test_no_personal_paths_in_tracked_skill_documents(self) -> None:
        offenders: list[str] = []
        # この試験ファイル自身が個人語・手元固有スキル名を持たないよう、字を分けて組み立てる
        needles = ("cache" + "08", "~/." + "claude", "CLAUDE" + ".md",
                   "yomi" + "yasu", "/tsu" + "zuri", "/me" + "kiki")
        for skill in (IMOZURU_DIR, IMOGUI_DIR):
            targets = [*skill.rglob("*.md"), *(skill / "evals").glob("*.json")]
            for doc in targets:
                if any(part.endswith(".tsuzuri") for part in doc.relative_to(skill).parts):
                    continue
                text = read(doc)
                for needle in needles:
                    if needle in text:
                        offenders.append(f"{doc.relative_to(ROOT)}: {needle}")
        self.assertEqual(offenders, [])

    def test_python_cli_scripts_keep_the_executable_bit(self) -> None:
        import os
        for name in (*V4_SCRIPTS, "fetch", "ingest", "chain", "paper_check"):
            path = IMOZURU_DIR / "scripts" / f"{name}.py"
            self.assertTrue(os.access(path, os.X_OK), f"{path.name} の実行ビットが無い")


DOC_PLACEHOLDERS = {"<枝>": "R1", "<attempt_id>": "A1", "<job_id>": "J1", "<名前>": "w"}
QUOTE_LINE = "The cache uses 2.5 GB of memory on average."


def doc_commands(doc: Path) -> list[str]:
    """文書の bash ブロックにある `python3 ".../scripts/<name>.py" ...` の行（文書の順）。"""
    lines = [line for block in fenced_blocks(read(doc), "bash") for line in block.splitlines()]
    return [line for line in lines if line.startswith('python3 "<このスキルのフォルダ>/scripts/')]


def pick_doc_command(doc: Path, script: str, sub: str, *, without: str = "") -> str:
    """文書の最初の `<script>.py <sub>` の例（without を含む行は除く）。無ければ試験を落とす。"""
    pattern = re.compile(rf'/scripts/{script}\.py" {re.escape(sub)}(\s|$)')
    for line in doc_commands(doc):
        if pattern.search(line) and not (without and without in line):
            return line
    raise AssertionError(f"{doc.name} に {script}.py {sub} の例が無い")


class DocCommandSmokeTest(unittest.TestCase):
    """文書の代表的なコマンド例を、調べもののフォルダの外のカレントから実プロセスで動かして通す。

    文書の例と実装が食い違う（例の式が実際は断られる・パスの指定が通らない）事故を、コマンドの綴りの照合
    （test_v4_command_examples_match_real_help）とは別に、実行の結果で止める。
    """

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.outside = self.root / "elsewhere"
        self.outside.mkdir()

    def make_topic(self, name: str) -> Path:
        topic = self.root / name
        (topic / "sources").mkdir(parents=True)
        (topic / "sources" / "a.md").write_text(QUOTE_LINE + "\nLatency dropped to 42 ms after the fix.\n", encoding="utf-8")
        record = {"status": "OK", "at": "2026-12-08T00:00:00+00:00", "name": "a", "url": "https://example.com/a",
                  "file": "a.md", "published": "2026-01-01"}
        (topic / "fetch-log.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")
        return topic

    def run_doc(self, line: str, topic: Path, *, article_relative: bool = False) -> subprocess.CompletedProcess:
        """文書の1行の例を、プレースホルダを埋めて outside から動かす。"""
        text = line.replace("<このスキルのフォルダ>", str(IMOZURU_DIR))
        if article_relative:
            text = text.replace("<topic_dir>/", "")
        text = text.replace("<topic_dir>", str(topic))
        for placeholder, value in DOC_PLACEHOLDERS.items():
            text = text.replace(placeholder, value)
        return subprocess.run(shlex.split(text.replace("python3 ", f"{sys.executable} -I ", 1)), capture_output=True,
                              text=True, encoding="utf-8", cwd=self.outside, timeout=60, check=False)

    def ok(self, line: str, topic: Path, **kwargs: bool) -> subprocess.CompletedProcess:
        proc = self.run_doc(line, topic, **kwargs)
        self.assertEqual(proc.returncode, 0, f"{line}\nstdout={proc.stdout}\nstderr={proc.stderr}")
        return proc

    def test_gear3_examples_run_from_outside_the_topic(self) -> None:
        topic = self.make_topic("gear3")
        self.ok(pick_doc_command(GEAR3_DOC, "ledger", "init"), topic)
        self.ok(pick_doc_command(IMOZURU_DIR / "references" / "gear2.md", "corpus", "rebuild"), topic)
        added = run_py(IMOZURU_DIR / "scripts" / "ledger.py", "add-fact", str(topic), "--file", "a.md", "--line", "1",
                       "--text", QUOTE_LINE, "--claim", "メモリ")
        self.assertEqual(added.returncode, 0, added.stdout + added.stderr)
        (topic / "article.md").write_text("# 検討\n\n## 結論\n\nメモリ使用量は平均 2.5 GB である[^F1]。\n", encoding="utf-8")
        for relative in (False, True):  # 明示パスの例と、`article.md` だけの相対パスの両方を通す
            with self.subTest(relative=relative):
                self.ok(pick_doc_command(GEAR3_DOC, "article", "check"), topic, article_relative=relative)
                self.ok(pick_doc_command(GEAR3_DOC, "article", "compile"), topic, article_relative=relative)
                self.assertTrue((topic / "article-compiled.json").is_file())
        experiment = self.ok(pick_doc_command(GEAR3_DOC, "experiment", "run-t0"), topic)
        self.assertEqual(json.loads(experiment.stdout)["record"]["result"], "20.0")

    def test_gear2_examples_run_from_outside_the_topic(self) -> None:
        topic = self.make_topic("gear2")
        gear2 = IMOZURU_DIR / "references" / "gear2.md"
        for script, sub, without in (("corpus", "rebuild", ""), ("corpus", "states", ""), ("frontier", "init", ""),
                                     ("frontier", "next", ""), ("frontier", "brief", "--probe"),
                                     ("frontier", "lease", ""), ("frontier", "seal-prediction", "")):
            with self.subTest(command=f"{script}.py {sub}"):
                self.ok(pick_doc_command(gear2, script, sub, without=without), topic)
        self.assertTrue((topic / "jobs" / "J1" / "A1" / "request.json").is_file(),
                        "lease だけで試行の request.json ができる（jobs.py init を先に呼ばない）")

    def test_gear2_loop_does_not_call_jobs_init_before_lease(self) -> None:
        lines = doc_commands(IMOZURU_DIR / "references" / "gear2.md")
        self.assertFalse([line for line in lines if "/scripts/jobs.py\" init" in line], "jobs.py init と lease が衝突する順序")

    def test_record_examples_carry_the_lease_ids(self) -> None:
        records = [line for line in doc_commands(IMOZURU_DIR / "references" / "gear2.md") if "frontier.py\" record" in line]
        self.assertTrue(records)
        for line in records:
            self.assertTrue("--job" in line and "--attempt" in line or "--from-attempt" in line, line)


class InvisibleCharacterTest(unittest.TestCase):
    """契約5: .py に生の双方向制御文字・不可視文字が無い（Trojan Source・不可視文字の混入）。"""

    def test_no_invisible_or_bidi_characters_in_python_sources(self) -> None:
        offenders: list[str] = []
        files = sorted([*(ROOT / "skills").rglob("*.py"), *(ROOT / "tests").rglob("*.py"), *(ROOT / "tools").glob("*.py")])
        self.assertGreater(len(files), 10)
        for path in files:
            if "__pycache__" in path.parts:
                continue
            rel = path.relative_to(ROOT).as_posix()
            # splitlines は U+2028 などでも行を割るので使わない。行番号は \n だけで数える
            for number, line in enumerate(read(path).split("\n"), 1):
                for match in INVISIBLE_RE.finditer(line):
                    if (rel, ord(match.group())) not in PENDING_FIX:
                        offenders.append(f"{rel}:{number} U+{ord(match.group()):04X}")
        self.assertEqual(offenders, [])

    def test_pending_fix_list_names_only_real_files(self) -> None:
        for rel, _ in PENDING_FIX:
            self.assertTrue((ROOT / rel).is_file(), f"{rel} が無い。表から消す")

    def test_this_file_itself_has_no_raw_invisible_characters(self) -> None:
        """PENDING_FIX の許容が、この試験ファイル自身を見逃す抜け道にならない。"""
        self.assertIsNone(INVISIBLE_RE.search(read(Path(__file__))))

    def test_detector_catches_each_listed_character(self) -> None:
        """検出器が空振りしていないことの確かめ。列挙した全てのコードポイントで当たる。"""
        for cp in INVISIBLE_CODEPOINTS:
            self.assertIsNotNone(INVISIBLE_RE.search(f"x{chr(cp)}y"), f"U+{cp:04X} を検出できない")
        self.assertEqual(len(INVISIBLE_CODEPOINTS), 16)
        self.assertIsNone(INVISIBLE_RE.search("ふつうの日本語 abc 123\t\n"))


if __name__ == "__main__":
    unittest.main()
