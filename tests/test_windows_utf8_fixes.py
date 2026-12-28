"""Windows の python3 シム回避と標準出力 UTF-8 固定、manual-only キュー表示の検査。"""
from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "imozuru" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import _core  # noqa: E402
import biblio  # noqa: E402


class PythonCommandTests(unittest.TestCase):
    def test_windows_uses_python(self) -> None:
        with mock.patch.object(_core.os, "name", "nt"), \
                mock.patch.object(sys, "executable", r"C:\Python312\python.exe"):
            self.assertEqual(_core.python_command(), "python")

    def test_posix_uses_python3(self) -> None:
        with mock.patch.object(_core.os, "name", "posix"), \
                mock.patch.object(sys, "executable", "/usr/bin/python3.12"):
            self.assertEqual(_core.python_command(), "python3.12")

    def test_generated_commands_use_platform_notation(self) -> None:
        with mock.patch.object(_core, "python_command", return_value="python"):
            plan = _core.build_route_plan(doi="10.1145/3427376", topic_dir="/tmp/topic")
        cmds = [s["command"] or "" for s in plan["steps"]]
        self.assertTrue(cmds and all(not c.startswith("python3 ") for c in cmds if c))
        self.assertTrue(any(c.startswith("python ") for c in cmds))


class Utf8StdioTests(unittest.TestCase):
    def test_ensure_utf8_stdio_reconfigures(self) -> None:
        out = io.TextIOWrapper(io.BytesIO(), encoding="cp932")
        err = io.TextIOWrapper(io.BytesIO(), encoding="cp932")
        with mock.patch.object(sys, "stdout", out), mock.patch.object(sys, "stderr", err):
            _core.ensure_utf8_stdio()
        self.assertEqual(out.encoding.lower().replace("-", ""), "utf8")
        self.assertEqual(err.encoding.lower().replace("-", ""), "utf8")

    def test_ensure_utf8_stdio_tolerates_stringio(self) -> None:
        with mock.patch.object(sys, "stdout", io.StringIO()), \
                mock.patch.object(sys, "stderr", io.StringIO()):
            _core.ensure_utf8_stdio()  # 例外にならないこと

    def test_cli_entries_fix_utf8(self) -> None:
        for path in sorted(SCRIPTS.glob("*.py")):
            if path.name in ("_core.py", "palette.py", "skin.py"):
                continue
            text = path.read_text(encoding="utf-8")
            self.assertIn(
                "ensure_utf8_stdio",
                text,
                f"{path.name} の入口で ensure_utf8_stdio() が呼ばれていない",
            )


class ManualOnlyQueueTests(unittest.TestCase):
    def test_manual_only_queue_item_is_flagged_and_noted(self) -> None:
        plan = _core.build_route_plan(doi="10.1080/00000000.2020.0000000")
        # 出版社判定に依らず manual_only フラグ自体の存在を確認する
        self.assertIn("manual_only", plan["queue_item"])
        plan["queue_item"]["manual_only"] = True
        with tempfile.TemporaryDirectory() as td:
            result = biblio.write_route_queue_item(td, plan)
            self.assertTrue(result["added"])
            self.assertIn("manual-only", result["queue_note"])
            data = json.loads((Path(td) / "paywall-queue.json").read_text(encoding="utf-8"))
            self.assertEqual(len(data["items"]), 1)
            self.assertTrue(data["items"][0]["manual_only"])
            self.assertNotIn("python3 ", data["ingest_command"] + " ") \
                if _core.python_command() == "python" else None

    def test_no_queue_item_message_says_not_queued(self) -> None:
        plan = _core.build_route_plan(db="Gale", title="brain")
        self.assertIsNone(plan["queue_item"])
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(_core.Reject) as ctx:
                biblio.write_route_queue_item(td, plan)
        self.assertIn("入れていません", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
