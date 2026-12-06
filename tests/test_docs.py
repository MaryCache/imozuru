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
            "fetch.py": {"--no-fallback", *self.fetch._VALUE_OPTIONS},
            "ingest.py": set(re.findall(r"--[a-z][a-z-]*", ingest_help)) - {"--help"},
            "digest.py": {"--round", "--by", "--check"},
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
                for rel in set(re.findall(r"\b((?:references|scripts)/[\w.-]+\.(?:md|py))", read(md))):
                    if not (skill / rel).exists():
                        missing.append(f"{md.relative_to(ROOT)} -> {rel}")
        self.assertEqual(missing, [])

    def test_imogui_skill_links_both_references(self) -> None:
        links = set(re.findall(r"\]\((references/[\w.-]+\.md)\)", read(IMOGUI_SKILL)))
        self.assertEqual(links, {"references/synthesis-method.md", "references/schema-and-checks.md"})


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
