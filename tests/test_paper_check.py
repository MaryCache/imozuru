"""paper_check.py の決定論検査と report.py / digest.py / ledger.py 統合テスト。"""

from __future__ import annotations

import contextlib
import csv
import importlib.util
import io
import json
import math
import os
import random
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills/imozuru/scripts"
sys.path.insert(0, str(SCRIPTS))


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"pc_test_{name}", SCRIPTS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


paper_check = _load("paper_check")
report = _load("report")
digest = _load("digest")
ledger = _load("ledger")

NOW = "2026-12-29T00:00:00+00:00"
DOI_A = "10.1038/s41586-025-00001-1"
DOI_B = "10.1126/science.abc1234"


def _write_csv(path: Path, headers: list[str], rows: list[list[object]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(headers)
        writer.writerows(rows)


def _build_minimal_xlsx(
    path: Path,
    *,
    sheets: list[dict],
    shared_strings: list[str] | None = None,
    extra_entries: dict[str, bytes] | None = None,
) -> None:
    """外部ライブラリを使わず、標準ライブラリだけで最小の .xlsx を組み立てる。"""
    ss = shared_strings or []
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            "</Types>",
        )
        zf.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            "</Relationships>",
        )
        wb_sheets = []
        rels_items = []
        for idx, sh in enumerate(sheets, start=1):
            state_attr = f' state="{sh["state"]}"' if sh.get("state") else ""
            wb_sheets.append(f'<sheet name="{sh["name"]}" sheetId="{idx}"{state_attr} r:id="rId{idx}"/>')
            rels_items.append(
                f'<Relationship Id="rId{idx}" '
                f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
                f'Target="worksheets/sheet{idx}.xml"/>'
            )
            row_xmls = []
            for r_idx, row in enumerate(sh["rows"], start=1):
                cells_xml = []
                for c_idx, cell in enumerate(row):
                    col_let = chr(ord("A") + c_idx)
                    ref = f"{col_let}{r_idx}"
                    if isinstance(cell, dict):
                        t_attr = f' t="{cell["t"]}"' if cell.get("t") else ""
                        f_el = f'<f>{cell["f"]}</f>' if cell.get("f") else ""
                        v_el = f'<v>{cell["v"]}</v>' if cell.get("v") is not None else ""
                        cells_xml.append(f'<c r="{ref}"{t_attr}>{f_el}{v_el}</c>')
                    elif isinstance(cell, str):
                        if cell not in ss:
                            ss.append(cell)
                        s_i = ss.index(cell)
                        cells_xml.append(f'<c r="{ref}" t="s"><v>{s_i}</v></c>')
                    else:
                        cells_xml.append(f'<c r="{ref}"><v>{cell}</v></c>')
                row_xmls.append(f'<row r="{r_idx}">{"".join(cells_xml)}</row>')
            zf.writestr(
                f"xl/worksheets/sheet{idx}.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                f'<sheetData>{"".join(row_xmls)}</sheetData></worksheet>',
            )
        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<sheets>{"".join(wb_sheets)}</sheets></workbook>',
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f'{"".join(rels_items)}</Relationships>',
        )
        si_xml = "".join(f"<si><t>{text}</t></si>" for text in ss)
        zf.writestr(
            "xl/sharedStrings.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f"{si_xml}</sst>",
        )
        for name, content in (extra_entries or {}).items():
            zf.writestr(name, content)


class TopicFixtureTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.topic = self.root / "topic"
        self.sources = self.topic / "sources"
        self.sources.mkdir(parents=True)

    def run_cli(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = paper_check.main(list(args))
        return code, out.getvalue(), err.getvalue()


class PrngDetectionTests(TopicFixtureTestCase):
    def test_exact_vectors_match_reference(self):
        self.assertEqual(
            list(paper_check._numpy_pcg64_uniform(42, 4)),
            [0.7739560485559633, 0.4388784397520523, 0.8585979199113825, 0.6973680290593639],
        )
        self.assertEqual(
            list(paper_check._numpy_mt_uniform(42, 3)),
            [0.3745401188473625, 0.9507143064099162, 0.7319939418114051],
        )
        r_ref = [
            0.9148060434963554, 0.9370754132978618, 0.2861395347863436,
            0.830447626145329, 0.6417455188930035, 0.5190959491301328,
        ]
        for got, exp in zip(paper_check._r_mt_uniform(42, 6), r_ref):
            self.assertAlmostEqual(got, exp, places=9)
        py_entry = next(
            stream for name, seed, stream in paper_check._prng_catalog()
            if name == "Python random.Random uniform" and seed == 42
        )
        self.assertEqual(
            list(py_entry[:4]),
            [0.6394267984578837, 0.025010755222666936, 0.27502931836911926, 0.22321073814882275],
        )
        self.assertEqual(
            list(paper_check._numpy_mt_gauss(42, 6)),
            [
                0.4967141530112327, -0.13826430117118466, 0.6476885381006925,
                1.5230298564080254, -0.23415337472333597, -0.23413695694918055,
            ],
        )
        self.assertEqual(
            list(paper_check._matlab_mt_rev_uniform(5489, 4)),
            [0.13547700505497817, 0.8350085907115931, 0.9688677648230404, 0.2210340493423928],
        )

    def test_detects_affine_rounded_prng_families(self):
        # 実装関数に依存せず独立した参照数値リテラルで検査する
        cases = [
            (
                "pcg64",
                "NumPy PCG64 uniform",
                42,
                [
                    0.7739560485559633, 0.4388784397520523, 0.8585979199113825, 0.6973680290593639,
                    0.09417734788764953, 0.9756223516367559, 0.761139701990353, 0.7860643052769538,
                ],
            ),
            (
                "mt_uniform",
                "NumPy/MATLAB MT19937 uniform",
                42,
                [
                    0.3745401188473625, 0.9507143064099162, 0.7319939418114051, 0.5986584841970366,
                    0.15601864044243652, 0.15599452033620265, 0.05808361216819946, 0.8661761457749352,
                ],
            ),
            (
                "mt_gauss",
                "NumPy MT19937 normal",
                42,
                [
                    0.4967141530112327, -0.13826430117118466, 0.6476885381006925, 1.5230298564080254,
                    -0.23415337472333597, -0.23413695694918055, 1.5792128155073915, 0.7674347291529088,
                ],
            ),
            (
                "r_mt",
                "R set.seed MT19937 uniform",
                42,
                [
                    0.9148060435, 0.9370754133, 0.2861395348, 0.8304476261,
                    0.6417455189, 0.5190959491, 0.7365883146, 0.1346665972,
                ],
            ),
            (
                "python_random",
                "Python random.Random uniform",
                42,
                [
                    0.6394267984578837, 0.025010755222666936, 0.27502931836911926, 0.22321073814882275,
                    0.7364712141640124, 0.6766994874229113, 0.8921795677048454, 0.08693883262941615,
                ],
            ),
            (
                "matlab_5489_fwd",
                "NumPy/MATLAB MT19937 uniform",
                5489,
                [
                    0.8147236863931789, 0.9057919370756192, 0.12698681629350606, 0.9133758561390194,
                    0.6323592462254095, 0.09754040499940952, 0.2784982188670484, 0.5468815192049838,
                ],
            ),
            (
                "matlab_5489_rev",
                "MATLAB MT19937 uniform (rev)",
                5489,
                [
                    0.13547700505497817, 0.8350085907115931, 0.9688677648230404, 0.2210340493423928,
                    0.30816705251007703, 0.5472205959077209, 0.18838197200371487, 0.9928813021397703,
                ],
            ),
        ]
        for idx, (label, expected_gen, expected_seed, stream) in enumerate(cases):
            with self.subTest(label=label):
                csv_path = self.root / f"{label}.csv"
                rows = [[i + 1, f"{12.5 + 3.2 * z:.4f}"] for i, z in enumerate(stream)]
                _write_csv(csv_path, ["trial", "value"], rows)
                code, out, _ = self.run_cli(
                    "check", str(self.topic), "--name", f"p-{idx}", "--doi", f"10.1000/prng-{idx}",
                    "--data-file", str(csv_path), "--now", NOW, "--fail-on-anomaly",
                )
                self.assertEqual(code, 1)
                payload = json.loads(out)
                self.assertEqual(payload["status"], "anomaly_detected")
                prng_anoms = [a for a in payload["anomalies"] if a["check"] == "prng_seed_match"]
                self.assertTrue(prng_anoms)
                self.assertIn(f"擬似乱数生成器 {expected_gen} (seed={expected_seed},", prng_anoms[0]["detail"])

    def test_ignores_unrelated_measurements_short_or_coarse_series(self):
        # 1) 無関係なシード (987654) の実測値風列
        rng = random.Random(987654)
        csv_ok = self.root / "unrelated.csv"
        _write_csv(csv_ok, ["id", "measurement"], [[i, f"{10.0 + 4.5 * rng.random():.4f}"] for i in range(1, 12)])
        code, out, _ = self.run_cli(
            "check", str(self.topic), "--name", "unrelated", "--data-file", str(csv_ok), "--now", NOW,
        )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["status"], "passed")

        # 2) 短い 3 点列（有効数値列 6 点未満は擬似 passed にせず拒否する）
        stream = [0.7739560485559633, 0.4388784397520523, 0.8585979199113825]
        csv_short = self.root / "short.csv"
        _write_csv(csv_short, ["id", "value"], [[i, f"{12.5 + 3.2 * z:.4f}"] for i, z in enumerate(stream)])
        code, _, _ = self.run_cli(
            "check", str(self.topic), "--name", "short", "--data-file", str(csv_short), "--mekiki", "off", "--now", NOW
        )
        self.assertEqual(code, 2)

        # 3) 小数 1〜2 桁の粗い列
        stream10 = paper_check._numpy_pcg64_uniform(42, 10)
        csv_coarse = self.root / "coarse.csv"
        _write_csv(csv_coarse, ["id", "value"], [[i, f"{12.5 + 3.2 * z:.2f}"] for i, z in enumerate(stream10)])
        code, out, _ = self.run_cli("check", str(self.topic), "--name", "coarse", "--data-file", str(csv_coarse), "--now", NOW)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["status"], "passed")


class FractionalAndMidpointTests(TopicFixtureTestCase):
    def test_detects_integer_shift_and_cross_cell_fractional_duplication(self):
        # 列間 +5 定数シフト
        csv_shift = self.root / "shift.csv"
        rows = [
            ["1.2345", "6.2345"],
            ["2.8173", "7.8173"],
            ["3.4917", "8.4917"],
            ["4.6289", "9.6289"],
            ["5.1137", "10.1137"],
        ]
        _write_csv(csv_shift, ["cond_a", "cond_b"], rows)
        code, out, _ = self.run_cli("check", str(self.topic), "--name", "shift", "--data-file", str(csv_shift), "--now", NOW)
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["status"], "anomaly_detected")
        self.assertTrue(any(a["check"] == "fractional_duplication" for a in payload["anomalies"]))

        # 表全体の異なる整数部での同一 4 桁小数部反復
        csv_cross = self.root / "cross.csv"
        rows2 = [
            ["1.7391", "11.1243"],
            ["2.7391", "12.4821"],
            ["3.7391", "13.9187"],
            ["4.7391", "14.2569"],
            ["5.8812", "15.6314"],
        ]
        _write_csv(csv_cross, ["m1", "m2"], rows2)
        code, out, _ = self.run_cli("check", str(self.topic), "--name", "cross", "--data-file", str(csv_cross), "--now", NOW)
        self.assertEqual(code, 0)
        payload2 = json.loads(out)
        self.assertEqual(payload2["status"], "anomaly_detected")
        self.assertTrue(any(a["check"] == "fractional_duplication" for a in payload2["anomalies"]))

    def test_ignores_trailing_zero_padded_and_two_decimal_data(self):
        csv_ok = self.root / "padded.csv"
        rows = [
            ["1.5000", "4.5000", "1.23", "6.23"],
            ["3.5000", "9.5000", "2.45", "7.45"],
            ["2.5000", "6.5000", "3.67", "8.67"],
            ["7.5000", "15.5000", "4.89", "9.89"],
            ["5.5000", "8.5000", "5.12", "10.12"],
            ["11.5000", "21.5000", "6.34", "11.34"],
        ]
        _write_csv(csv_ok, ["z1", "z2", "d1", "d2"], rows)
        code, out, _ = self.run_cli("check", str(self.topic), "--name", "padded", "--data-file", str(csv_ok), "--now", NOW)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["status"], "passed")

        # 等差数列軸（0.1234, 1.1234, ...）も誤検知しない（実測列を併記して表検査を成立させる）
        csv_arith = self.root / "arith_frac.csv"
        meas_vals = ["10.1234", "12.8712", "11.4591", "15.2038", "13.7645", "18.3109"]
        arith_rows = [[f"{i + 0.1234:.4f}", f"{i + 5.1234:.4f}", meas_vals[i]] for i in range(6)]
        _write_csv(csv_arith, ["axis_a", "axis_b", "meas"], arith_rows)
        code_a, out_a, _ = self.run_cli("check", str(self.topic), "--name", "arith_frac", "--data-file", str(csv_arith), "--now", NOW)
        self.assertEqual(code_a, 0)
        self.assertEqual(json.loads(out_a)["status"], "passed")

    def test_detects_three_col_midpoint_and_odd_series_interpolation(self):
        csv_rep = self.root / "rep3.csv"
        rows = [
            ["1.201", "2.502", "3.803"],
            ["2.104", "3.655", "5.206"],
            ["3.407", "4.408", "5.409"],
            ["1.902", "4.053", "6.204"],
            ["4.105", "5.356", "6.607"],
            ["2.308", "3.459", "4.610"],
        ]
        _write_csv(csv_rep, ["rep1", "rep2", "rep3"], rows)
        code, out, _ = self.run_cli("check", str(self.topic), "--name", "rep3", "--data-file", str(csv_rep), "--now", NOW)
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["status"], "anomaly_detected")
        self.assertTrue(any(a["check"] == "midpoint_interpolation" for a in payload["anomalies"]))

        # 時系列の奇数点すべてが前後平均（小数3桁以上）
        xs = [1.001, 1.552, 2.103, 4.104, 6.105, 4.456, 2.807, 6.008, 9.209]
        csv_ts = self.root / "ts.csv"
        _write_csv(csv_ts, ["time_min", "signal"], [[i * 10, f"{v:.3f}"] for i, v in enumerate(xs)])
        code, out, _ = self.run_cli("check", str(self.topic), "--name", "ts", "--data-file", str(csv_ts), "--now", NOW)
        self.assertEqual(code, 0)
        payload2 = json.loads(out)
        self.assertEqual(payload2["status"], "anomaly_detected")
        self.assertTrue(any(a["check"] == "midpoint_interpolation" for a in payload2["anomalies"]))

    def test_ignores_coarse_two_decimal_midpoint_and_scaled_clone(self):
        # 粗い小数2桁の日常測定値（3桁有効数字）では誤検知しない（p_value 列で実質検査を成立させる）
        csv_coarse = self.root / "coarse_mid.csv"
        rows = [
            ["1.20", "1.50", "1.80", "0.123"],
            ["2.10", "3.65", "5.20", "0.245"],
            ["3.40", "4.40", "5.40", "0.312"],
            ["1.90", "4.05", "6.20", "0.489"],
            ["4.10", "5.35", "6.60", "0.512"],
            ["2.30", "3.45", "4.60", "0.634"],
        ]
        _write_csv(csv_coarse, ["r1", "r2", "r3", "p_value"], rows)
        code, out, _ = self.run_cli("check", str(self.topic), "--name", "coarse_mid", "--data-file", str(csv_coarse), "--now", NOW)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["status"], "passed")

    def test_ignores_arithmetic_time_axis_and_accidental_single_row_midpoint(self):
        csv_ok = self.root / "axis_ok.csv"
        rows = [
            [0, "1.101", "1.502", "1.903"],   # 偶然 1 行だけ中点一致
            [10, "2.104", "2.257", "3.906"],
            [20, "3.408", "4.813", "5.109"],
            [30, "1.802", "1.954", "4.205"],
            [40, "5.107", "6.918", "7.302"],
            [50, "2.403", "2.611", "5.908"],
        ]
        _write_csv(csv_ok, ["time", "r1", "r2", "r3"], rows)
        code, out, _ = self.run_cli("check", str(self.topic), "--name", "axis", "--data-file", str(csv_ok), "--now", NOW)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["status"], "passed")


class ScaledCloneAndXlsxTests(TopicFixtureTestCase):
    def test_detects_scaled_clone_series(self):
        xs = [1.23, 2.91, 1.74, 4.82, 3.19, 6.45, 5.12]
        rows = [[f"{x:.3f}", f"{0.85 * x + 1.2:.3f}"] for x in xs]
        csv_path = self.root / "clone.csv"
        _write_csv(csv_path, ["series_a", "series_b"], rows)
        code, out, _ = self.run_cli("check", str(self.topic), "--name", "clone", "--data-file", str(csv_path), "--now", NOW)
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["status"], "anomaly_detected")
        self.assertTrue(any(a["check"] == "scaled_clone_series" for a in payload["anomalies"]))

    def test_xlsx_detects_volatile_random_formula_and_hidden_sheet(self):
        xlsx_path = self.root / "supp.xlsx"
        _build_minimal_xlsx(
            xlsx_path,
            sheets=[
                {
                    "name": "Main",
                    "rows": [
                        ["sample", "score"],
                        ["s1", {"f": "RAND()", "v": "0.4123"}],
                        ["s2", 1.25],
                    ],
                },
                {
                    "name": "Scratch",
                    "state": "hidden",
                    "rows": [["note"], ["hidden_data"]],
                },
            ],
        )
        code, out, _ = self.run_cli("check", str(self.topic), "--name", "xlsx1", "--data-file", str(xlsx_path), "--now", NOW)
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["status"], "anomaly_detected")
        self.assertTrue(any(a["check"] == "volatile_random_formula" and "Main!B2" in a["location"]
                            for a in payload["anomalies"]))
        self.assertTrue(any("Scratch" in w for w in payload["warnings"]))

    def test_rejects_xxe_doctype_and_symlink_data_file(self):
        # UTF-16 で <!DOCTYPE> を埋め込んだ悪意 XML を含む xlsx も拒否する
        evil_xlsx = self.root / "evil.xlsx"
        _build_minimal_xlsx(evil_xlsx, sheets=[{"name": "S1", "rows": [["a"], [1]]}])
        with zipfile.ZipFile(evil_xlsx, "w") as zf:
            utf16_doc = '<?xml version="1.0" encoding="UTF-16"?><!DOCTYPE foo><workbook/>'.encode("utf-16")
            zf.writestr("xl/workbook.xml", utf16_doc)
        code, _, err = self.run_cli("check", str(self.topic), "--name", "evil", "--data-file", str(evil_xlsx), "--now", NOW)
        self.assertEqual(code, 2)
        self.assertIn("DTD", err)

        target = self.root / "real.csv"
        _write_csv(target, ["a"], [[1]])
        sym = self.root / "link.csv"
        try:
            sym.symlink_to(target)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlink unavailable: {exc}")
        code, _, _ = self.run_cli("check", str(self.topic), "--name", "sym", "--data-file", str(sym), "--now", NOW)
        self.assertEqual(code, 2)


class ArithmeticAndFileHashTests(TopicFixtureTestCase):
    def test_grim_inconsistency_and_pass(self):
        code_bad, out_bad, _ = self.run_cli(
            "check", str(self.topic), "--name", "grim_bad", "--grim", "N=12,mean=3.45,label=Table1", "--now", NOW,
        )
        self.assertEqual(code_bad, 0)
        p_bad = json.loads(out_bad)
        self.assertEqual(p_bad["status"], "anomaly_detected")
        self.assertTrue(any("GRIM" in a["location"] for a in p_bad["anomalies"]))

        code_ok, out_ok, _ = self.run_cli(
            "check", str(self.topic), "--name", "grim_ok", "--grim", "N=12,mean=3.42,label=Table1", "--now", NOW,
        )
        self.assertEqual(code_ok, 0)
        self.assertEqual(json.loads(out_ok)["status"], "passed")

    def test_prob_out_of_range_and_composition_vs_percent_of_control(self):
        csv_bad = self.root / "arith_bad.csv"
        _write_csv(
            csv_bad,
            ["group", "p_value", "part_a", "part_b", "pct_of_control"],
            [
                ["g1", "0.021", "45.0", "55.0", "145.2"],
                ["g2", "1.080", "60.0", "50.0", "178.4"],
            ],
        )
        code, out, _ = self.run_cli(
            "check", str(self.topic), "--name", "arith_bad", "--data-file", str(csv_bad),
            "--composition-cols", "part_a,part_b", "--now", NOW,
        )
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["status"], "anomaly_detected")
        self.assertEqual(len(payload["anomalies"]), 2)

        # % of control が 100% 超でも、正常な確率と構成比なら誤検知しない
        csv_ok = self.root / "pct_ctrl_ok.csv"
        _write_csv(
            csv_ok,
            ["group", "p_value", "part_a", "part_b", "pct_of_control"],
            [
                ["g1", "0.021", "45.0", "55.0", "145.2"],
                ["g2", "0.049", "32.5", "67.5", "182.9"],
            ],
        )
        code2, out2, _ = self.run_cli(
            "check", str(self.topic), "--name", "pct_ctrl_ok", "--data-file", str(csv_ok),
            "--composition-cols", "part_a,part_b", "--now", NOW,
        )
        self.assertEqual(code2, 0)
        self.assertEqual(json.loads(out2)["status"], "passed")

    def test_duplicate_file_hash_detected(self):
        img1 = self.root / "fig1.png"
        img2 = self.root / "fig2_copy.png"
        raw = b"\x89PNG\r\n\x1a\n" + b"payload-bytes-1234"
        img1.write_bytes(raw)
        img2.write_bytes(raw)
        code, out, _ = self.run_cli(
            "check", str(self.topic), "--name", "dup_img",
            "--data-file", str(img1), "--data-file", str(img2), "--now", NOW,
        )
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["status"], "anomaly_detected")
        self.assertTrue(any(a["check"] == "file_hash_duplicate" for a in payload["anomalies"]))


class AuditRemoteAndMekikiTests(TopicFixtureTestCase):
    def test_audit_feed_and_remote_retraction_mock(self):
        feed = self.root / "audit.jsonl"
        feed.write_text(json.dumps({"doi": DOI_A, "retracted": True}) + "\n", encoding="utf-8")
        code, out, _ = self.run_cli(
            "check", str(self.topic), "--doi", DOI_A, "--no-open-data",
            "--audit-feed", str(feed), "--mekiki", "off", "--now", NOW,
        )
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["status"], "anomaly_detected")
        self.assertEqual(payload["retraction_state"], "retracted")

        # リモート撤回モック（OpenAlex is_retracted=True）
        class _FakeResp:
            def __init__(self, body: dict, url: str) -> None:
                self._raw = json.dumps(body).encode("utf-8")
                self._url = url

            def read(self, _n: int = -1) -> bytes:
                return self._raw

            def geturl(self) -> str:
                return self._url

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        def fake_open_remote(req, timeout=10):
            u = req.full_url
            if "api.crossref.org" in u:
                return _FakeResp({"status": "ok", "message": {"DOI": DOI_B, "update-to": []}}, u)
            return _FakeResp({"id": "https://openalex.org/W1", "doi": f"https://doi.org/{DOI_B}", "is_retracted": True}, u)

        with patch.object(paper_check, "_open_remote_url", side_effect=fake_open_remote), \
                patch.object(paper_check.fetch, "url_problem", return_value=None):
            code2, out2, _ = self.run_cli(
                "check", str(self.topic), "--doi", DOI_B, "--no-open-data",
                "--check-remote", "--mekiki", "off", "--now", NOW,
            )
        self.assertEqual(code2, 0)
        p2 = json.loads(out2)
        self.assertEqual(p2["status"], "anomaly_detected")
        self.assertEqual(p2["retraction_state"], "retracted")

    def test_mekiki_genuine_cli_vs_unrelated_dummy(self):
        csv_ok = self.root / "ok.csv"
        _write_csv(
            csv_ok,
            ["id", "x"],
            [[1, "1.1234"], [2, "2.8173"], [3, "3.4917"], [4, "4.6289"], [5, "5.1137"], [6, "6.9041"]],
        )

        # 1) 正規の --help を出す擬似 mekiki スクリプト -> scrutinize 結果を合流
        bin_good = self.root / "bin_good"
        bin_good.mkdir()
        mekiki_good = bin_good / "mekiki"
        mekiki_good.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "if '--help' in sys.argv:\n"
            "    print('Usage: mekiki [OPTIONS] COMMAND\\n\\nCommands:\\n  scrutinize  Check table\\n  paper       Check paper\\n  scan-skill  Scan skill')\n"
            "elif sys.argv[1] == 'scrutinize':\n"
            "    print(json.dumps({'verdict': 'fail', 'findings': [{'severity': 'error', 'rule': 'row_mismatch', 'location': 'R2:C2', 'detail': 'mekiki検出異常'}]}))\n",
            encoding="utf-8",
        )
        mekiki_good.chmod(0o755)
        with patch.dict(os.environ, {"PATH": f"{bin_good}:{os.environ.get('PATH', '')}"}):
            code, out, _ = self.run_cli(
                "check", str(self.topic), "--name", "mk1", "--data-file", str(csv_ok), "--mekiki", "auto", "--now", NOW,
            )
        self.assertEqual(code, 0)
        p1 = json.loads(out)
        self.assertTrue(p1["mekiki_used"])
        self.assertEqual(p1["status"], "anomaly_detected")
        self.assertIn("mekiki_scrutinize", p1["checked_items"])

        # 2) 無関係な同名コマンド（--help に Usage / scan-skill 等が無い）-> auto なら安全に無視
        bin_bad = self.root / "bin_bad"
        bin_bad.mkdir()
        mekiki_bad = bin_bad / "mekiki"
        mekiki_bad.write_text("#!/usr/bin/env python3\nprint('unrelated image viewer')\n", encoding="utf-8")
        mekiki_bad.chmod(0o755)
        with patch.dict(os.environ, {"PATH": f"{bin_bad}"}):
            code2, out2, _ = self.run_cli(
                "check", str(self.topic), "--name", "mk2", "--data-file", str(csv_ok), "--mekiki", "auto", "--now", NOW,
            )
            self.assertEqual(code2, 0)
            p2 = json.loads(out2)
            self.assertFalse(p2["mekiki_used"])
            self.assertEqual(p2["status"], "passed")

            code3, _, _ = self.run_cli(
                "check", str(self.topic), "--name", "mk3", "--data-file", str(csv_ok), "--mekiki", "require", "--now", NOW,
            )
            self.assertEqual(code3, 2)


class DownstreamIntegrationTests(TopicFixtureTestCase):
    def setUp(self):
        super().setUp()
        self.src_text = "Sample mean reported as 3.45 in Table 1.\nControl value was 12.0.\n"
        (self.sources / "smith-2025.md").write_text(self.src_text, encoding="utf-8")
        (self.sources / "jones-2025.md").write_text("Clean experiment yielded 3.42.\n", encoding="utf-8")
        (self.topic / "fetch-log.jsonl").write_text(
            json.dumps({
                "name": "smith-2025", "url": f"https://doi.org/{DOI_A}",
                "status": "OK", "file": "smith-2025.md", "at": NOW,
            }) + "\n" + json.dumps({
                "name": "jones-2025", "url": f"https://doi.org/{DOI_B}",
                "status": "OK", "file": "jones-2025.md", "at": NOW,
            }) + "\n",
            encoding="utf-8",
        )

    def _run_report(self, *extra: str) -> int:
        with patch.object(sys, "argv", ["report.py", str(self.topic), *extra]), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return report.main()

    def _run_digest(self, *extra: str) -> int:
        with patch.object(sys, "argv", ["digest.py", str(self.topic), *extra]), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return digest.main()

    def test_report_and_digest_display_integrity_and_block_anomalies(self):
        extracts = {
            "title": "テスト",
            "question": "整合性確認",
            "stopped": "完了",
            "claims": [
                {
                    "claim": "Smith の値",
                    "status": "根拠あり",
                    "quotes": [{"file": "smith-2025.md", "line": 1, "text": "Sample mean reported as 3.45 in Table 1."}],
                },
                {
                    "claim": "Jones の値",
                    "status": "根拠あり",
                    "quotes": [{"file": "jones-2025.md", "line": 1, "text": "Clean experiment yielded 3.42."}],
                },
            ],
        }
        (self.topic / "extracts.json").write_text(json.dumps(extracts, ensure_ascii=False), encoding="utf-8")

        # 未確認状態: report は通常 0 で「データ整合性: 未確認」を出力し、--strict-paper-check では 1 で止まる
        self.assertEqual(self._run_report(), 0)
        html_unchecked = (self.topic / "report.html").read_text(encoding="utf-8")
        self.assertIn("データ整合性: 未確認", html_unchecked)
        self.assertEqual(self._run_report("--strict-paper-check"), 1)

        # Jones を passed、Smith を no_open_data にして確認
        self.run_cli("check", str(self.topic), "--source", "jones-2025.md", "--grim", "N=12,mean=3.42", "--now", NOW)
        self.run_cli("check", str(self.topic), "--source", "smith-2025.md", "--no-open-data", "--now", NOW)
        self.assertEqual(self._run_report("--strict-paper-check"), 0)
        html_mixed = (self.topic / "report.html").read_text(encoding="utf-8")
        self.assertIn("データ整合性: 公開データなし", html_mixed)
        self.assertIn("データ整合性: チェック通過（算術整合）", html_mixed)

        # Smith を GRIM 異常にする -> 根拠あり引用は report/digest/verify-topic でブロック
        self.run_cli("check", str(self.topic), "--source", "smith-2025.md", "--grim", "N=12,mean=3.45", "--now", NOW)
        self.assertEqual(self._run_report(), 1)
        code_v1, _, _ = self.run_cli("verify-topic", str(self.topic))
        self.assertEqual(code_v1, 1)

        # digest も異常論文引用をブロックする
        lv = {
            "summary": [{"text": "要約", "quotes": [{"file": "smith-2025.md", "line": 1, "text": "Sample mean reported as 3.45 in Table 1."}]}],
            "terms": [],
            "answers": [],
        }
        (self.topic / "digest.json").write_text(
            json.dumps({"title": "t", "question": "q", "stopped": "s", "levels": {"lv1": lv, "lv2": lv, "lv3": lv}},
                       ensure_ascii=False),
            encoding="utf-8",
        )
        self.assertEqual(self._run_digest(), 1)

        # extracts の該当 claim を「一部のみ」に格下げし、digest は Jones に差し替えると通過
        extracts["claims"][0]["status"] = "一部のみ"
        extracts["claims"][0]["note"] = "異常データに依存しないため格下げ"
        (self.topic / "extracts.json").write_text(json.dumps(extracts, ensure_ascii=False), encoding="utf-8")
        self.assertEqual(self._run_report(), 0)
        lv_ok = {
            "summary": [{"text": "要約", "quotes": [{"file": "jones-2025.md", "line": 1, "text": "Clean experiment yielded 3.42."}]}],
            "terms": [],
            "answers": [],
        }
        (self.topic / "digest.json").write_text(
            json.dumps({"title": "t", "question": "q", "stopped": "s",
                        "levels": {"lv1": lv_ok, "lv2": lv_ok, "lv3": lv_ok},
                        "unresolved": ["smith-2025 は GRIM 異常のため除外"]},
                       ensure_ascii=False),
            encoding="utf-8",
        )
        self.assertEqual(self._run_digest("--strict-paper-check"), 0)
        self.assertIn("データ整合性: チェック通過（算術整合）", (self.topic / "digest.html").read_text(encoding="utf-8"))
        code_v2, _, _ = self.run_cli("verify-topic", str(self.topic), "--require-checked")
        self.assertEqual(code_v2, 0)

    def test_ledger_verify_blocks_active_anomaly_fact_until_tombstoned(self):
        ledger.init_ledger(self.topic, "検証の問い", now=NOW)
        f1 = ledger.add_fact(
            self.topic, file="smith-2025.md", line=1, text="Sample mean reported as 3.45 in Table 1.", now=NOW,
        )
        self.assertTrue(ledger.verify_ledger(self.topic)["ok"])

        # paper-checks.json に anomaly_detected を登録すると ledger verify が不合格になる
        self.run_cli("check", str(self.topic), "--source", "smith-2025.md", "--grim", "N=12,mean=3.45", "--now", NOW)
        res_fail = ledger.verify_ledger(self.topic)
        self.assertFalse(res_fail["ok"])
        self.assertTrue(any(f1["id"] in err and "異常あり" in err for err in res_fail["errors"]))

        # tombstone-fact すれば verify が再び通る
        ledger.tombstone_fact(self.topic, f1["id"], reason="GRIM 異常のため除外", now=NOW)
        self.assertTrue(ledger.verify_ledger(self.topic)["ok"])
        code_v, _, _ = self.run_cli("verify-topic", str(self.topic))
        self.assertEqual(code_v, 0)

    def test_status_cli_zip_bomb_remote_failure_and_hygiene(self):
        # 1) status は fetch-log.jsonl の未確認 DOI 論文も unchecked として列挙する
        code_st, out_st, _ = self.run_cli("status", str(self.topic), "--json")
        self.assertEqual(code_st, 0)
        st_payload = json.loads(out_st)
        self.assertEqual(st_payload["papers"][f"doi:{DOI_A}"]["status"], "unchecked")
        self.assertEqual(st_payload["papers"][f"doi:{DOI_A}"]["status_line"], "データ整合性: 未確認")

        # 2) --no-open-data と --data-file の排他エラーは終了コード 2
        csv_ok = self.root / "ok2.csv"
        _write_csv(csv_ok, ["a"], [[1]])
        code_mut, _, _ = self.run_cli(
            "check", str(self.topic), "--name", "mut", "--no-open-data", "--data-file", str(csv_ok), "--now", NOW,
        )
        self.assertEqual(code_mut, 2)

        # 3) Zip bomb（501 エントリ）は拒否される
        bomb_xlsx = self.root / "bomb.xlsx"
        _build_minimal_xlsx(
            bomb_xlsx,
            sheets=[{"name": "S1", "rows": [["a"], [1]]}],
            extra_entries={f"extra/{i}.txt": b"x" for i in range(500)},
        )
        code_bomb, _, err_bomb = self.run_cli(
            "check", str(self.topic), "--name", "bomb", "--data-file", str(bomb_xlsx), "--now", NOW,
        )
        self.assertEqual(code_bomb, 2)
        self.assertIn("500", err_bomb)

        # 4) リモート通信失敗時は retraction_state="unknown" を維持し、嘘の clear にしない
        with patch.object(paper_check, "_open_remote_url", side_effect=OSError("offline")), \
                patch.object(paper_check.fetch, "url_problem", return_value=None):
            code_rem, out_rem, _ = self.run_cli(
                "check", str(self.topic), "--doi", DOI_B, "--no-open-data",
                "--check-remote", "--mekiki", "off", "--now", NOW,
            )
        self.assertEqual(code_rem, 0)
        rem_payload = json.loads(out_rem)
        self.assertEqual(rem_payload["retraction_state"], "unknown")
        self.assertNotIn("retraction_notice", rem_payload["checked_items"])
        self.assertTrue(rem_payload["warnings"])

        # 5) 実行権限・シバン・不可視文字なし・stdlib のみを確認する
        pc_path = SCRIPTS / "paper_check.py"
        self.assertTrue(os.access(pc_path, os.X_OK))
        pc_text = pc_path.read_text(encoding="utf-8")
        self.assertEqual(pc_text.splitlines()[0], "#!/usr/bin/env python3")
        invisible = paper_check.re.compile("[\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]")
        for target in (pc_path, SCRIPTS / "report.py", SCRIPTS / "digest.py", SCRIPTS / "ledger.py",
                       ROOT / "tests/test_paper_check.py"):
            self.assertIsNone(invisible.search(target.read_text(encoding="utf-8")), str(target))

        # 6) --help に 3 サブコマンドが表示される
        proc = subprocess.run(
            [sys.executable, "-I", str(pc_path), "--help"],
            capture_output=True, text=True, encoding="utf-8", check=False,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertIn("{check,status,verify-topic}", proc.stdout)


class AuditFindingsRegressionTests(TopicFixtureTestCase):
    def _make_mekiki_script(self, directory: Path, body: str, mode: int = 0o755) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        p = directory / "mekiki"
        p.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
        p.chmod(mode)
        return p

    def test_m1_m2_m3_cross_key_bypass_doi_overwrite_and_multi_url_resolution(self):
        (self.sources / "bad.md").write_text("Bad paper reported 3.45.\n", encoding="utf-8")
        (self.sources / "good.md").write_text("Good paper reported 3.42.\n", encoding="utf-8")
        (self.sources / "maponly.md").write_text("Map-only paper reported 9.99.\n", encoding="utf-8")
        (self.topic / "fetch-log.jsonl").write_text(
            json.dumps({
                "name": "bad", "url": f"https://doi.org/{DOI_A}",
                "origin": "不明", "status": "OK", "file": "bad.md", "at": NOW,
            }) + "\n" + json.dumps({
                "name": "good", "url": f"https://doi.org/{DOI_B}",
                "status": "OK", "file": "good.md", "at": NOW,
            }) + "\n",
            encoding="utf-8",
        )
        doi_c = "10.1000/map-only-c"
        (self.topic / "map.md").write_text(
            "| ファイル | 元の URL |\n|---|---|\n"
            f"| maponly.md | https://doi.org/{doi_c} |\n",
            encoding="utf-8",
        )

        # bad.md (DOI_A) を anomaly_detected、good.md (DOI_B) を passed、maponly.md (doi_c) を anomaly_detected で登録
        self.run_cli("check", str(self.topic), "--source", "bad.md", "--grim", "N=12,mean=3.45", "--now", NOW)
        self.run_cli("check", str(self.topic), "--source", "good.md", "--grim", "N=12,mean=3.42", "--now", NOW)
        self.run_cli("check", str(self.topic), "--source", "maponly.md", "--grim", "N=12,mean=3.45", "--now", NOW)

        # [M2] 別 DOI なのに既存エントリと同じ source_file / name での上書きを拒否し、既存異常記録を保護
        code_ov1, _, err_ov1 = self.run_cli(
            "check", str(self.topic), "--source", "bad.md", "--doi", DOI_B, "--grim", "N=12,mean=3.42", "--now", NOW
        )
        self.assertEqual(code_ov1, 2)
        self.assertIn("別 DOI", err_ov1)
        code_ov2, _, _ = self.run_cli(
            "check", str(self.topic), "--name", "bad", "--doi", DOI_B, "--grim", "N=12,mean=3.42", "--now", NOW
        )
        self.assertEqual(code_ov2, 2)
        saved_checks = paper_check.load_paper_checks(self.topic)
        self.assertEqual(saved_checks["papers"][f"doi:{DOI_A}"]["status"], "anomaly_detected")

        # [M3] origin="不明" でも url / map.md 側の DOI を漏れなく収集できる
        self.assertEqual(
            paper_check.collect_reference_dois(
                self.topic, source_file="bad.md", raw_urls=("不明", f"https://doi.org/{DOI_A}")
            ),
            [DOI_A],
        )
        self.assertEqual(
            paper_check.collect_reference_dois(self.topic, source_file="maponly.md", raw_urls=("不明",)),
            [doi_c],
        )

        # [M1] source_file=bad.md なのに origin=DOI_B(passed) を指定してバイパスしようとしても矛盾異常でブロック
        m1_entry = paper_check.lookup_paper_integrity(
            self.topic, source_file="bad.md", urls=("不明", f"https://doi.org/{DOI_B}")
        )
        self.assertIsNotNone(m1_entry)
        self.assertEqual(m1_entry["status"], "anomaly_detected")
        self.assertIn("引用の DOI と原文ファイルの登録 DOI が矛盾しているため根拠として使用不可", m1_entry["status_line"])

        # source_file 無しで複数 URL（passed と anomaly）を同時に渡した場合も最も厳しい anomaly_detected を採用
        worst_entry = paper_check.lookup_paper_integrity(
            self.topic, urls=(f"https://doi.org/{DOI_B}", f"https://doi.org/{DOI_A}")
        )
        self.assertIsNotNone(worst_entry)
        self.assertEqual(worst_entry["status"], "anomaly_detected")

        # report.py / digest.py / verify-topic / ledger.py すべてでバイパスが封じられる
        extracts = {
            "title": "t",
            "question": "q",
            "stopped": "s",
            "claims": [
                {
                    "claim": "バイパス試み",
                    "status": "根拠あり",
                    "quotes": [
                        {
                            "file": "bad.md",
                            "line": 1,
                            "text": "Bad paper reported 3.45.",
                            "origin": f"https://doi.org/{DOI_B}",
                        }
                    ],
                }
            ],
        }
        (self.topic / "extracts.json").write_text(json.dumps(extracts, ensure_ascii=False), encoding="utf-8")
        lv = {
            "summary": [
                {
                    "text": "要約",
                    "quotes": [
                        {
                            "file": "bad.md",
                            "line": 1,
                            "text": "Bad paper reported 3.45.",
                            "origin": "不明",
                            "url": f"https://doi.org/{DOI_A}",
                        }
                    ],
                }
            ],
            "terms": [],
            "answers": [],
        }
        (self.topic / "digest.json").write_text(
            json.dumps({"title": "t", "question": "q", "stopped": "s", "levels": {"lv1": lv, "lv2": lv, "lv3": lv}},
                       ensure_ascii=False),
            encoding="utf-8",
        )
        with patch.object(sys, "argv", ["report.py", str(self.topic)]), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(report.main(), 1)
        with patch.object(sys, "argv", ["digest.py", str(self.topic)]), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(digest.main(), 1)
        code_vt, _, _ = self.run_cli("verify-topic", str(self.topic))
        self.assertEqual(code_vt, 1)

        ledger.init_ledger(self.topic, "q", now=NOW)
        ledger.add_fact(self.topic, file="bad.md", line=1, text="Bad paper reported 3.45.", now=NOW)
        self.assertFalse(ledger.verify_ledger(self.topic)["ok"])

        # フラグ先行の CLI 指定（report.py / digest.py）と未知オプション拒否の検証
        with patch.object(sys, "argv", ["report.py", "--strict-paper-check", str(self.topic)]), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(report.main(), 1)
        with patch.object(sys, "argv", ["report.py", "--unknown-flag", str(self.topic)]), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(report.main(), 2)
        with patch.object(sys, "argv", ["digest.py", "--strict-paper-check", str(self.topic)]), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(digest.main(), 1)
        with patch.object(sys, "argv", ["digest.py", "--unknown-flag", str(self.topic)]), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(digest.main(), 2)

    def test_m4_symlinks_parent_symlinks_and_fifo_rejected(self):
        # 1) topic_dir 自体が symlink
        sym_topic = self.root / "sym_topic"
        try:
            sym_topic.symlink_to(self.topic)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlink unavailable: {exc}")
        code, _, _ = self.run_cli("status", str(sym_topic))
        self.assertEqual(code, 2)

        # 2) topic_dir の親ディレクトリが symlink
        sym_parent = self.root / "sym_parent"
        sym_parent.symlink_to(self.root)
        code2, _, _ = self.run_cli("status", str(sym_parent / "topic"))
        self.assertEqual(code2, 2)

        # 3) --data-file の親ディレクトリが symlink
        real_dir = self.root / "real_dir"
        real_dir.mkdir()
        real_csv = real_dir / "d.csv"
        _write_csv(real_csv, ["a"], [[i] for i in range(6)])
        code3, _, _ = self.run_cli(
            "check", str(self.topic), "--name", "psym", "--data-file", str(sym_parent / "real_dir" / "d.csv"), "--now", NOW
        )
        self.assertEqual(code3, 2)

        # 4) paper-checks.json が symlink
        dummy_json = self.root / "dummy.json"
        dummy_json.write_text('{"schema_version": 1, "papers": {}}', encoding="utf-8")
        (self.topic / "paper-checks.json").symlink_to(dummy_json)
        code4, _, _ = self.run_cli("status", str(self.topic))
        self.assertEqual(code4, 2)
        (self.topic / "paper-checks.json").unlink()

        # 5) FIFO (名前付きパイプ) を --data-file に渡してもブロックせず拒否
        if hasattr(os, "mkfifo"):
            fifo_path = self.root / "pipe.csv"
            os.mkfifo(fifo_path)
            code5, _, _ = self.run_cli(
                "check", str(self.topic), "--name", "fifo", "--data-file", str(fifo_path), "--now", NOW
            )
            self.assertEqual(code5, 2)

    def test_m5_sparse_xlsx_and_oversized_csv_json_rejected(self):
        # 1) XLSX 巨大番地 <c r="XFD1048576">
        sparse_xlsx = self.root / "sparse.xlsx"
        _build_minimal_xlsx(sparse_xlsx, sheets=[{"name": "S1", "rows": [["a"], [1]]}])
        with zipfile.ZipFile(sparse_xlsx, "r") as zin:
            entries = {n: zin.read(n) for n in zin.namelist() if n != "xl/worksheets/sheet1.xml"}
        entries["xl/worksheets/sheet1.xml"] = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            b'<sheetData><row r="1048576"><c r="XFD1048576"><v>1</v></c></row></sheetData></worksheet>'
        )
        with zipfile.ZipFile(sparse_xlsx, "w") as zout:
            for n, content in entries.items():
                zout.writestr(n, content)
        code1, _, _ = self.run_cli("check", str(self.topic), "--name", "sp1", "--data-file", str(sparse_xlsx), "--now", NOW)
        self.assertEqual(code1, 2)

        # 2) XLSX 行数/列数は上限内だが密展開面積が MAX_TABLE_CELLS 超過 (T50000 -> 20 * 50000 = 1,000,000)
        area_xlsx = self.root / "area.xlsx"
        _build_minimal_xlsx(area_xlsx, sheets=[{"name": "S1", "rows": [["a"], [1]]}])
        with zipfile.ZipFile(area_xlsx, "r") as zin:
            entries2 = {n: zin.read(n) for n in zin.namelist() if n != "xl/worksheets/sheet1.xml"}
        entries2["xl/worksheets/sheet1.xml"] = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            b'<sheetData><row r="50000"><c r="T50000"><v>1</v></c></row></sheetData></worksheet>'
        )
        with zipfile.ZipFile(area_xlsx, "w") as zout:
            for n, content in entries2.items():
                zout.writestr(n, content)
        code2, _, _ = self.run_cli("check", str(self.topic), "--name", "sp2", "--data-file", str(area_xlsx), "--now", NOW)
        self.assertEqual(code2, 2)

        # 3) CSV 列数超過 (513 列)
        wide_csv = self.root / "wide.csv"
        wide_csv.write_text(",".join(f"c{i}" for i in range(513)) + "\n" + ",".join("1" for _ in range(513)) + "\n",
                            encoding="utf-8")
        code3, _, _ = self.run_cli("check", str(self.topic), "--name", "sp3", "--data-file", str(wide_csv), "--now", NOW)
        self.assertEqual(code3, 2)

    def test_m6_mekiki_hardening_and_s4_no_motive_words(self):
        csv_ok = self.root / "ok_mk.csv"
        _write_csv(
            csv_ok,
            ["id", "x"],
            [[i, f"{10.0 + ((i * i * 1.3712 + 0.5173 * i) % 8.0):.4f}"] for i in range(1, 8)],
        )

        # 1) topic_dir 配下の mekiki は auto で無視、require で拒否
        mk_topic = self._make_mekiki_script(
            self.topic,
            "import sys\nprint('Usage: mekiki\\n  scrutinize\\n  paper\\n  scan-skill')\n",
        )
        with patch.dict(os.environ, {"PATH": f"{self.topic}:{os.environ.get('PATH', '')}"}):
            code, out, _ = self.run_cli(
                "check", str(self.topic), "--name", "mk_topic", "--data-file", str(csv_ok), "--mekiki", "auto", "--now", NOW
            )
            self.assertEqual(code, 0)
            self.assertFalse(json.loads(out)["mekiki_used"])
            code_req, _, _ = self.run_cli(
                "check", str(self.topic), "--name", "mk_topic_req", "--data-file", str(csv_ok), "--mekiki", "require", "--now", NOW
            )
            self.assertEqual(code_req, 2)
        mk_topic.unlink()

        # 2) world-writable な mekiki は auto で無視、require で拒否
        ww_dir = self.root / "ww_bin"
        ww_bin = self._make_mekiki_script(
            ww_dir,
            "print('Usage: mekiki\\n  scrutinize\\n  paper\\n  scan-skill')\n",
            mode=0o777,
        )
        ww_bin.chmod(0o777)
        sys_path = f"{os.path.dirname(sys.executable)}:/usr/bin:/bin"
        if os.name == "posix" and (os.stat(ww_bin).st_mode & 0o002):
            with patch.dict(os.environ, {"PATH": f"{ww_dir}:{sys_path}"}):
                code_ww, out_ww, _ = self.run_cli(
                    "check", str(self.topic), "--name", "mk_ww", "--data-file", str(csv_ok), "--mekiki", "auto", "--now", NOW
                )
                self.assertEqual(code_ww, 0)
                self.assertFalse(json.loads(out_ww)["mekiki_used"])
                code_ww_req, _, _ = self.run_cli(
                    "check", str(self.topic), "--name", "mk_ww_req", "--data-file", str(csv_ok), "--mekiki", "require", "--now", NOW
                )
                self.assertEqual(code_ww_req, 2)

        # 3) 異常終了 (returncode=2) は executed に数えない
        bad_rc_dir = self.root / "bad_rc_bin"
        self._make_mekiki_script(
            bad_rc_dir,
            "import sys\n"
            "if '--help' in sys.argv:\n"
            "    print('Usage: mekiki\\n  scrutinize\\n  paper\\n  scan-skill')\n"
            "else:\n"
            "    print('{}')\n"
            "    sys.exit(2)\n",
        )
        with patch.dict(os.environ, {"PATH": f"{bad_rc_dir}:{sys_path}"}):
            code_rc, out_rc, _ = self.run_cli(
                "check", str(self.topic), "--name", "mk_rc2", "--data-file", str(csv_ok), "--mekiki", "auto", "--now", NOW
            )
            self.assertEqual(code_rc, 0)
            self.assertFalse(json.loads(out_rc)["mekiki_used"])

        # 4) 先頭ハイフンファイルも `-- <abs_path>` で安全に渡され、S4 で動機断定語を排除する
        adv_dir = self.root / "adv_bin"
        self._make_mekiki_script(
            adv_dir,
            "import json, sys\n"
            "if '--help' in sys.argv:\n"
            "    print('Usage: mekiki\\n  scrutinize\\n  paper\\n  scan-skill')\n"
            "elif sys.argv[1] == 'scrutinize':\n"
            "    assert sys.argv[2:4] == ['--json', '--'] and sys.argv[4].startswith('/')\n"
            "    print(json.dumps({'verdict': 'fail', 'summary': 'fraud detected', 'findings': [{'severity': 'error', 'code': 'fabrication_rule', 'location': 'R2:C2', 'detail': '論文捏造と不正の疑い'}]}))\n"
            "    sys.exit(1)\n",
        )
        dash_dir = self.root / "dash_cwd"
        dash_dir.mkdir()
        dash_csv = dash_dir / "-dash.csv"
        _write_csv(dash_csv, ["id", "x"], [[i, f"{1.1 + ((i * i * 0.3712 + 0.1931 * i) % 5.0):.4f}"] for i in range(1, 8)])
        old_cwd = os.getcwd()
        try:
            os.chdir(dash_dir)
            with patch.dict(os.environ, {"PATH": f"{adv_dir}:{sys_path}"}):
                code_dash, out_dash, _ = self.run_cli(
                    "check", str(self.topic), "--name", "mk_dash", "--data-file=-dash.csv", "--mekiki", "require", "--now", NOW
                )
        finally:
            os.chdir(old_cwd)
        self.assertEqual(code_dash, 0)
        p_dash = json.loads(out_dash)
        self.assertTrue(p_dash["mekiki_used"])
        self.assertEqual(p_dash["status"], "anomaly_detected")
        serialized_mk = json.dumps(p_dash, ensure_ascii=False)
        for banned in ("捏造", "不正", "fabrication", "fraud"):
            self.assertNotIn(banned, serialized_mk.lower())

        # --audit-feed 由来の動機断定語も転記しない
        adv_feed = self.root / "adv_feed.jsonl"
        adv_feed.write_text(
            json.dumps({
                "doi": DOI_A,
                "status": "fraud",
                "anomalies": [{"code": "fraud_check", "location": "捏造表1", "detail": "データの捏造と不正改ざん"}],
            }, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        code_fd, out_fd, _ = self.run_cli(
            "check", str(self.topic), "--doi", DOI_A, "--no-open-data",
            "--audit-feed", str(adv_feed), "--mekiki", "off", "--now", NOW,
        )
        self.assertEqual(code_fd, 0)
        serialized_fd = out_fd.lower()
        for banned in ("捏造", "不正", "改ざん", "fabrication", "fraud"):
            self.assertNotIn(banned, serialized_fd)

    def test_m7_m8_remote_redirect_and_schema_validation(self):
        # [M7] リダイレクト先が http / 公式外ホスト / プライベートIP なら拒否
        handler = paper_check._SafeRedirectHandler()
        req = paper_check.urllib.request.Request(f"https://api.crossref.org/works/{DOI_A}")
        for bad_url in (
            f"http://api.crossref.org/works/{DOI_A}",
            "https://evil.example/works/10.1000/x",
        ):
            with self.assertRaises(ValueError):
                handler.redirect_request(req, None, 302, "Found", {}, bad_url)
        with patch.object(paper_check.fetch, "resolve", return_value=["127.0.0.1"]):
            with self.assertRaises(ValueError):
                handler.redirect_request(req, None, 302, "Found", {}, f"https://api.openalex.org/works/{DOI_A}")
            with self.assertRaises(ValueError):
                paper_check._fetch_remote_json(f"https://api.crossref.org/works/{DOI_A}")

        class _FakeResp:
            def __init__(self, body: dict, url: str) -> None:
                self._raw = json.dumps(body).encode("utf-8")
                self._url = url

            def read(self, _n: int = -1) -> bytes:
                return self._raw

            def geturl(self) -> str:
                return self._url

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        # [M8] 空 JSON や is_retracted: null のみでは clear にせず unknown のまま
        def fake_empty_or_null(req_obj, timeout=10):
            u = req_obj.full_url
            if "api.crossref.org" in u:
                return _FakeResp({}, u)
            return _FakeResp({"id": "https://openalex.org/W1", "doi": f"https://doi.org/{DOI_B}", "is_retracted": None}, u)

        with patch.object(paper_check, "_open_remote_url", side_effect=fake_empty_or_null), \
                patch.object(paper_check.fetch, "url_problem", return_value=None):
            code_u, out_u, _ = self.run_cli(
                "check", str(self.topic), "--doi", DOI_B, "--no-open-data",
                "--check-remote", "--mekiki", "off", "--now", NOW,
            )
        self.assertEqual(code_u, 0)
        p_u = json.loads(out_u)
        self.assertEqual(p_u["retraction_state"], "unknown")
        self.assertNotIn("retraction_notice", p_u["checked_items"])

        # [M8] 正常スキーマが返れば clear になる
        def fake_valid_clear(req_obj, timeout=10):
            u = req_obj.full_url
            if "api.crossref.org" in u:
                return _FakeResp({"status": "ok", "message": {"DOI": DOI_B, "update-to": []}}, u)
            return _FakeResp({"id": "https://openalex.org/W1", "doi": f"https://doi.org/{DOI_B}", "is_retracted": False}, u)

        with patch.object(paper_check, "_open_remote_url", side_effect=fake_valid_clear), \
                patch.object(paper_check.fetch, "url_problem", return_value=None):
            code_c, out_c, _ = self.run_cli(
                "check", str(self.topic), "--doi", DOI_B, "--no-open-data",
                "--check-remote", "--mekiki", "off", "--now", NOW,
            )
        self.assertEqual(code_c, 0)
        p_c = json.loads(out_c)
        self.assertEqual(p_c["retraction_state"], "clear")
        self.assertIn("retraction_notice", p_c["checked_items"])

    def test_m10_rejects_empty_or_non_numeric_data_files_without_fake_pass(self):
        empty_csv = self.root / "empty.csv"
        empty_csv.write_text("col_a,col_b\n", encoding="utf-8")
        c1, _, _ = self.run_cli(
            "check", str(self.topic), "--name", "emp", "--data-file", str(empty_csv), "--mekiki", "off", "--now", NOW
        )
        self.assertEqual(c1, 2)

        text_json = self.root / "text_only.json"
        text_json.write_text(json.dumps([{"a": "hello", "b": "world"}]), encoding="utf-8")
        c2, _, _ = self.run_cli(
            "check", str(self.topic), "--name", "tjson", "--data-file", str(text_json), "--mekiki", "off", "--now", NOW
        )
        self.assertEqual(c2, 2)

        single_png = self.root / "only_one.png"
        single_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0123")
        c3, _, _ = self.run_cli(
            "check", str(self.topic), "--name", "spng", "--data-file", str(single_png), "--mekiki", "off", "--now", NOW
        )
        self.assertEqual(c3, 2)

        # 画像2枚（別ハッシュ）は重複検査のみ実行され unchecked（passed にしない）
        second_png = self.root / "second.png"
        second_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"9999")
        c4, out4, _ = self.run_cli(
            "check", str(self.topic), "--name", "two_png",
            "--data-file", str(single_png), "--data-file", str(second_png), "--mekiki", "off", "--now", NOW
        )
        self.assertEqual(c4, 0)
        p4 = json.loads(out4)
        self.assertEqual(p4["status"], "unchecked")
        self.assertEqual(p4["checked_items"], ["file_hash_duplicate"])

    def test_s2_s3_extreme_decimals_and_composition_validation(self):
        # [S2] 極端な小数桁数でもアンダーフローや InvalidOperation を起こさない
        tiny_csv = self.root / "tiny.csv"
        _write_csv(
            tiny_csv,
            ["id", "tiny"],
            [[i, f"0.{1357 + (i * i * 173) % 8000:04d}{'0' * 24}{19 + i * 7}"] for i in range(8)],
        )
        c_tiny, out_tiny, _ = self.run_cli(
            "check", str(self.topic), "--name", "tiny", "--data-file", str(tiny_csv), "--now", NOW
        )
        self.assertEqual(c_tiny, 0)
        self.assertEqual(json.loads(out_tiny)["status"], "passed")

        # [M3] 25 桁小数の GRIM 厳密評価（N=9 整合 / N=12 不整合）と粒度不足スキップ時の未確認扱い
        c_grim_ok, out_grim_ok, _ = self.run_cli(
            "check", str(self.topic), "--name", "grim_long_ok",
            "--grim", f"N=9,mean=3.{'1' * 25}", "--now", NOW,
        )
        self.assertEqual(c_grim_ok, 0)
        self.assertEqual(json.loads(out_grim_ok)["status"], "passed")

        c_grim_bad, out_grim_bad, _ = self.run_cli(
            "check", str(self.topic), "--name", "grim_long_bad",
            "--grim", f"N=12,mean=3.{'1' * 25}", "--now", NOW,
        )
        self.assertEqual(c_grim_bad, 0)
        self.assertEqual(json.loads(out_grim_bad)["status"], "anomaly_detected")

        c_grim_skip, out_grim_skip, _ = self.run_cli(
            "check", str(self.topic), "--name", "grim_skip",
            "--grim", "N=50,mean=3.5", "--now", NOW,
        )
        self.assertEqual(c_grim_skip, 0)
        p_grim_skip = json.loads(out_grim_skip)
        self.assertEqual(p_grim_skip["status"], "unchecked")
        self.assertEqual(p_grim_skip["checked_items"], [])
        self.assertTrue(any("GRIM 適用範囲外" in w for w in p_grim_skip["warnings"]))

        # [S3] 存在しない列・重複列は CheckUsageError (exit 2)
        comp_csv = self.root / "comp.csv"
        _write_csv(comp_csv, ["group", "part_a", "part_b"], [["g1", "30.0", "40.0"], ["g2", "25.0", "35.0"]])
        c_miss, _, _ = self.run_cli(
            "check", str(self.topic), "--name", "cmiss", "--data-file", str(comp_csv),
            "--composition-cols", "part_a,missing_col", "--now", NOW,
        )
        self.assertEqual(c_miss, 2)
        c_dup, _, _ = self.run_cli(
            "check", str(self.topic), "--name", "cdup", "--data-file", str(comp_csv),
            "--composition-cols", "part_a,2", "--now", NOW,
        )
        self.assertEqual(c_dup, 2)
        c_pmiss, _, _ = self.run_cli(
            "check", str(self.topic), "--name", "pmiss", "--data-file", str(comp_csv),
            "--prob-cols", "no_such_p", "--now", NOW,
        )
        self.assertEqual(c_pmiss, 2)

        # [S3] 部分内訳（合計 70%, 60%）は誤検知せず passed、比率スケール 1.0 超過と負値は anomaly_detected
        c_part, out_part, _ = self.run_cli(
            "check", str(self.topic), "--name", "cpart", "--data-file", str(comp_csv),
            "--composition-cols", "part_a,part_b", "--now", NOW,
        )
        self.assertEqual(c_part, 0)
        self.assertEqual(json.loads(out_part)["status"], "passed")

        ratio_bad = self.root / "ratio_bad.csv"
        _write_csv(ratio_bad, ["g", "a", "b"], [["r1", "0.45", "0.55"], ["r2", "0.60", "0.50"], ["r3", "-0.10", "0.50"]])
        c_rbad, out_rbad, _ = self.run_cli(
            "check", str(self.topic), "--name", "rbad", "--data-file", str(ratio_bad),
            "--composition-cols", "a,b", "--now", NOW,
        )
        self.assertEqual(c_rbad, 0)
        p_rbad = json.loads(out_rbad)
        self.assertEqual(p_rbad["status"], "anomaly_detected")
        self.assertEqual(len(p_rbad["anomalies"]), 2)



class AuditRound2RegressionTests(TopicFixtureTestCase):
    def _make_mekiki_script(self, directory: Path, body: str, mode: int = 0o755) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        p = directory / "mekiki"
        p.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
        p.chmod(mode)
        return p

    def test_m1_mixed_passed_and_unregistered_doi_returns_unchecked(self):
        self.run_cli("check", str(self.topic), "--doi", DOI_A, "--grim", "N=12,mean=3.42", "--now", NOW)
        unreg_doi = "10.9999/unregistered-paper"

        # 単一の未登録 DOI は従来どおり None
        self.assertIsNone(paper_check.lookup_paper_integrity(self.topic, urls=(f"https://doi.org/{unreg_doi}",)))

        # passed DOI + 未登録 DOI 併記時は passed ではなく unchecked が返る
        mixed = paper_check.lookup_paper_integrity(
            self.topic, urls=(f"https://doi.org/{DOI_A}", f"https://doi.org/{unreg_doi}")
        )
        self.assertIsNotNone(mixed)
        self.assertEqual(mixed["status"], "unchecked")

        # anomaly_detected + 未登録 DOI 併記時は anomaly_detected が維持される
        doi_bad = "10.1000/bad-paper-m1"
        self.run_cli("check", str(self.topic), "--doi", doi_bad, "--grim", "N=12,mean=3.45", "--now", NOW)
        mixed_bad = paper_check.lookup_paper_integrity(
            self.topic, urls=(f"https://doi.org/{doi_bad}", f"https://doi.org/{unreg_doi}")
        )
        self.assertIsNotNone(mixed_bad)
        self.assertEqual(mixed_bad["status"], "anomaly_detected")

        # verify-topic --require-checked / report --strict-paper-check でもバイパス不可
        (self.sources / "a.md").write_text("Clean result 3.42.\n", encoding="utf-8")
        extracts = {
            "title": "t",
            "question": "q",
            "stopped": "s",
            "claims": [
                {
                    "claim": "併記バイパス試行",
                    "status": "根拠あり",
                    "quotes": [
                        {
                            "file": "a.md",
                            "line": 1,
                            "text": "Clean result 3.42.",
                            "origin": f"https://doi.org/{DOI_A}",
                            "url": f"https://doi.org/{unreg_doi}",
                        }
                    ],
                }
            ],
        }
        (self.topic / "extracts.json").write_text(json.dumps(extracts, ensure_ascii=False), encoding="utf-8")
        code_vt, out_vt, _ = self.run_cli("verify-topic", str(self.topic), "--require-checked")
        self.assertEqual(code_vt, 1)
        self.assertFalse(json.loads(out_vt)["ok"])
        with patch.object(sys, "argv", ["report.py", str(self.topic), "--strict-paper-check"]), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(report.main(), 1)

    def test_m2_map_md_only_doi_resolution_and_conflict_rejection(self):
        doi_map = "10.1000/map-only-m2"
        doi_other = "10.1000/other-m2"
        (self.sources / "maponly.md").write_text("Reported mean 3.42.\n", encoding="utf-8")
        (self.topic / "map.md").write_text(
            "| ファイル | 元の URL |\n|---|---|\n"
            f"| maponly.md | https://doi.org/{doi_map} |\n",
            encoding="utf-8",
        )

        # check --source maponly.md で map.md のみの DOI を解決し、--check-remote も実行する
        class _FakeResp:
            def __init__(self, body: dict, url: str) -> None:
                self._raw = json.dumps(body).encode("utf-8")
                self._url = url

            def read(self, _n: int = -1) -> bytes:
                return self._raw

            def geturl(self) -> str:
                return self._url

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        def fake_remote(req, timeout=10):
            u = req.full_url
            if "api.crossref.org" in u:
                return _FakeResp({"status": "ok", "message": {"DOI": doi_map, "update-to": []}}, u)
            return _FakeResp({"id": "https://openalex.org/W2", "doi": f"https://doi.org/{doi_map}", "is_retracted": False}, u)

        with patch.object(paper_check, "_open_remote_url", side_effect=fake_remote), \
                patch.object(paper_check.fetch, "url_problem", return_value=None):
            code, out, _ = self.run_cli(
                "check", str(self.topic), "--source", "maponly.md",
                "--check-remote", "--mekiki", "off", "--now", NOW,
            )
        self.assertEqual(code, 0)
        p = json.loads(out)
        self.assertEqual(p["doi"], doi_map)
        self.assertEqual(p["key"], f"doi:{doi_map}")
        self.assertEqual(p["retraction_state"], "clear")

        # 競合 DOI 指定（--source / --name 両方）を拒否する
        c_sf, _, _ = self.run_cli(
            "check", str(self.topic), "--source", "maponly.md", "--doi", doi_other, "--no-open-data", "--now", NOW
        )
        self.assertEqual(c_sf, 2)
        c_nm, _, _ = self.run_cli(
            "check", str(self.topic), "--name", "maponly", "--doi", doi_other, "--no-open-data", "--now", NOW
        )
        self.assertEqual(c_nm, 2)

        # --doi のみ指定でも map.md の単一ファイル名を補完する
        doi_rev = "10.1000/map-reverse"
        (self.topic / "map.md").write_text(
            "| ファイル | 元の URL |\n|---|---|\n"
            f"| maponly.md | https://doi.org/{doi_map} |\n"
            f"| revfile.md | https://doi.org/{doi_rev} |\n",
            encoding="utf-8",
        )
        c_rev, out_rev, _ = self.run_cli(
            "check", str(self.topic), "--doi", doi_rev, "--no-open-data", "--now", NOW
        )
        self.assertEqual(c_rev, 0)
        p_rev = json.loads(out_rev)
        self.assertEqual(p_rev["source_file"], "revfile.md")
        self.assertEqual(p_rev["name"], "revfile")

        # map.md で同一ファイルに複数 DOI が紐づく場合は拒否する
        (self.topic / "map.md").write_text(
            "| ファイル | 元の URL |\n|---|---|\n"
            f"| dup.md | https://doi.org/{doi_map} |\n"
            f"| dup.md | https://doi.org/{doi_other} |\n",
            encoding="utf-8",
        )
        c_dup, _, _ = self.run_cli(
            "check", str(self.topic), "--source", "dup.md", "--no-open-data", "--now", NOW
        )
        self.assertEqual(c_dup, 2)

    def test_m4_rejects_arithmetic_or_coarse_only_csv_without_fake_pass(self):
        arith_csv = self.root / "seq123456.csv"
        _write_csv(arith_csv, ["id", "x"], [[i, i] for i in range(1, 7)])
        c1, _, err1 = self.run_cli(
            "check", str(self.topic), "--name", "seq", "--data-file", str(arith_csv), "--mekiki", "off", "--now", NOW
        )
        self.assertEqual(c1, 2)
        self.assertIn("精度・長さ", err1)

        coarse_csv = self.root / "coarse1dec.csv"
        _write_csv(coarse_csv, ["x"], [["1.1"], ["2.3"], ["1.8"], ["2.9"], ["1.4"], ["2.6"]])
        c2, _, _ = self.run_cli(
            "check", str(self.topic), "--name", "coarse1", "--data-file", str(coarse_csv), "--mekiki", "off", "--now", NOW
        )
        self.assertEqual(c2, 2)

    def test_m5_m7_s1_mekiki_help_boundary_schema_fallback_and_snapshot(self):
        csv_ok = self.root / "mk_ok.csv"
        _write_csv(
            csv_ok,
            ["id", "x"],
            [[i, f"{10.0 + ((i * i * 1.3712 + 0.5173 * i) % 8.0):.4f}"] for i in range(1, 8)],
        )
        sys_path = f"{os.path.dirname(sys.executable)}:/usr/bin:/bin"

        # [S1] ハイフン付き偽サブコマンド (scrutinize-old / paper-test / scan-skill-extra) を拒否
        bad_help_dir = self.root / "mk_bad_help"
        self._make_mekiki_script(
            bad_help_dir,
            "print('Usage: mekiki\\n  scrutinize-old\\n  paper-test\\n  scan-skill-extra')\n",
        )
        with patch.dict(os.environ, {"PATH": f"{bad_help_dir}:{sys_path}"}):
            c_auto, out_auto, _ = self.run_cli(
                "check", str(self.topic), "--name", "s1_auto", "--data-file", str(csv_ok), "--mekiki", "auto", "--now", NOW
            )
            self.assertEqual(c_auto, 0)
            self.assertFalse(json.loads(out_auto)["mekiki_used"])
            c_req, _, _ = self.run_cli(
                "check", str(self.topic), "--name", "s1_req", "--data-file", str(csv_ok), "--mekiki", "require", "--now", NOW
            )
            self.assertEqual(c_req, 2)

        # [M5] 空 JSON '{}' はスキーマ不一致として拒否し、executed に数えない
        empty_json_dir = self.root / "mk_empty_json"
        self._make_mekiki_script(
            empty_json_dir,
            "import sys\n"
            "if '--help' in sys.argv:\n"
            "    print('Usage: mekiki\\n  scrutinize\\n  paper\\n  scan-skill')\n"
            "else:\n"
            "    print('{}')\n",
        )
        with patch.dict(os.environ, {"PATH": f"{empty_json_dir}:{sys_path}"}):
            c_e_auto, out_e_auto, _ = self.run_cli(
                "check", str(self.topic), "--name", "m5_auto", "--data-file", str(csv_ok), "--mekiki", "auto", "--now", NOW
            )
            self.assertEqual(c_e_auto, 0)
            p_ea = json.loads(out_e_auto)
            self.assertFalse(p_ea["mekiki_used"])
            self.assertTrue(any("スキーマ" in w for w in p_ea["warnings"]))
            c_e_req, _, _ = self.run_cli(
                "check", str(self.topic), "--name", "m5_req", "--data-file", str(csv_ok), "--mekiki", "require", "--now", NOW
            )
            self.assertEqual(c_e_req, 2)

        # [M5 & M7] verdict='fail' かつ findings=[] でも定型異常を追加し、さらに不変スナップショットが渡ることを検証
        snap_dir = self.root / "mk_snap"
        expected_bytes = csv_ok.read_bytes()
        marker_file = self.root / "seen_path.txt"
        self._make_mekiki_script(
            snap_dir,
            "import json, pathlib, sys\n"
            "if '--help' in sys.argv:\n"
            "    print('Usage: mekiki\\n  scrutinize\\n  paper\\n  scan-skill')\n"
            "elif sys.argv[1] == 'scrutinize':\n"
            "    target = pathlib.Path(sys.argv[4])\n"
            f"    pathlib.Path({str(marker_file)!r}).write_text(str(target), encoding='utf-8')\n"
            f"    assert target.read_bytes() == {expected_bytes!r}\n"
            "    print(json.dumps({'verdict': 'fail', 'findings': []}))\n"
            "    sys.exit(1)\n",
        )
        with patch.dict(os.environ, {"PATH": f"{snap_dir}:{sys_path}"}):
            c_sn, out_sn, _ = self.run_cli(
                "check", str(self.topic), "--name", "m5_m7", "--data-file", str(csv_ok), "--mekiki", "require", "--now", NOW
            )
        self.assertEqual(c_sn, 0)
        p_sn = json.loads(out_sn)
        self.assertTrue(p_sn["mekiki_used"])
        self.assertEqual(p_sn["status"], "anomaly_detected")
        self.assertTrue(any(a["check"] == "mekiki_scrutinize" and a["location"] == "mk_ok.csv" for a in p_sn["anomalies"]))
        seen_snap = Path(marker_file.read_text(encoding="utf-8"))
        self.assertNotEqual(seen_snap.resolve(), csv_ok.resolve())
        self.assertFalse(seen_snap.exists())

    def test_m6_s2_remote_doi_mismatch_ignored_and_ssrf_always_checked(self):
        class _FakeResp:
            def __init__(self, body: dict, url: str) -> None:
                self._raw = json.dumps(body).encode("utf-8")
                self._url = url

            def read(self, _n: int = -1) -> bytes:
                return self._raw

            def geturl(self) -> str:
                return self._url

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        # [M6] 別 DOI の Crossref 撤回・OpenAlex 応答は無視され unknown のまま
        def fake_wrong_doi(req, timeout=10):
            u = req.full_url
            if "api.crossref.org" in u:
                return _FakeResp({
                    "status": "ok",
                    "message": {
                        "DOI": "10.9999/completely-different",
                        "relation": {"is-retracted-by": [{"id": "10.9999/retract"}]},
                    },
                }, u)
            return _FakeResp({
                "id": "https://openalex.org/W99",
                "doi": "https://doi.org/10.9999/completely-different",
                "is_retracted": True,
            }, u)

        with patch.object(paper_check, "_open_remote_url", side_effect=fake_wrong_doi), \
                patch.object(paper_check.fetch, "url_problem", return_value=None):
            c_mm, out_mm, _ = self.run_cli(
                "check", str(self.topic), "--doi", DOI_A, "--no-open-data",
                "--check-remote", "--mekiki", "off", "--now", NOW,
            )
        self.assertEqual(c_mm, 0)
        p_mm = json.loads(out_mm)
        self.assertEqual(p_mm["retraction_state"], "unknown")
        self.assertEqual(p_mm["anomalies"], [])
        self.assertEqual(len(p_mm["warnings"]), 2)

        # [S2] urllib.request.urlopen が差し替えられていても DNS/IP 検査をバイパスしない
        with patch.object(paper_check.urllib.request, "urlopen", side_effect=RuntimeError("should not be used")), \
                patch.object(paper_check.fetch, "resolve", return_value=["127.0.0.1"]):
            with self.assertRaises(ValueError):
                paper_check._fetch_remote_json(f"https://api.crossref.org/works/{DOI_A}")

    def test_m8_s5_bounded_csv_json_and_xlsx_error_normalization(self):
        # [M8] 単一行 600 カンマ CSV は行分割中に列数上限で即拒否
        wide_single = self.root / "wide1line.csv"
        wide_single.write_text(",".join(["1"] * 600), encoding="utf-8")
        c1, _, _ = self.run_cli(
            "check", str(self.topic), "--name", "w1", "--data-file", str(wide_single), "--mekiki", "off", "--now", NOW
        )
        self.assertEqual(c1, 2)

        # [M8] 巨大セル（>65,536 文字）拒否
        big_cell = self.root / "bigcell.csv"
        big_cell.write_text("a,b\n1," + ("x" * 70_000) + "\n", encoding="utf-8")
        c2, _, _ = self.run_cli(
            "check", str(self.topic), "--name", "bc", "--data-file", str(big_cell), "--mekiki", "off", "--now", NOW
        )
        self.assertEqual(c2, 2)

        # [M8 & S5] 深ネスト JSON（深度 40 > 32）と過大トークン JSON を事前拒否
        deep_json = self.root / "deep.json"
        deep_json.write_text(("[" * 40) + "1" + ("]" * 40), encoding="utf-8")
        c3, _, err3 = self.run_cli(
            "check", str(self.topic), "--name", "dj", "--data-file", str(deep_json), "--mekiki", "off", "--now", NOW
        )
        self.assertEqual(c3, 2)
        self.assertIn("ネスト深度", err3)

        # [S5] 破損 XML を含む XLSX でも未捕捉トレースバックせず終了コード 2
        broken_xlsx = self.root / "broken.xlsx"
        _build_minimal_xlsx(broken_xlsx, sheets=[{"name": "S1", "rows": [["a"], [1]]}])
        with zipfile.ZipFile(broken_xlsx, "w") as zf:
            zf.writestr("xl/workbook.xml", b"<workbook><unclosed>")
        c4, _, _ = self.run_cli(
            "check", str(self.topic), "--name", "bx", "--data-file", str(broken_xlsx), "--mekiki", "off", "--now", NOW
        )
        self.assertEqual(c4, 2)

    def test_s3_s4_s6_exponent_dos_composition_prefix_and_location_sanitization(self):
        # [S3] 短い超巨大指数 1e-100000000 は即非数値扱いされ精度爆発しない
        self.assertIsNone(paper_check.CellValue("1e-100000000").num)
        self.assertIsNone(paper_check.CellValue("1e-100000000").decimal_val)
        exp_csv = self.root / "exp_dos.csv"
        _write_csv(
            exp_csv,
            ["a", "b", "c"],
            [["0.4", "0.5", "1e-100000000"], ["0.3", "0.6", "1e-350"]],
        )
        c_exp, out_exp, _ = self.run_cli(
            "check", str(self.topic), "--name", "exp_dos", "--data-file", str(exp_csv),
            "--composition-cols", "a,b", "--mekiki", "off", "--now", NOW,
        )
        self.assertEqual(c_exp, 0)
        self.assertEqual(json.loads(out_exp)["status"], "passed")

        # [S4] 比率スケール 0.80, 0.70 (合計 1.50) を自動検出で見逃さず、pct: 明示時は通過、ratio: 明示時は厳格検査
        ratio_over = self.root / "ratio150.csv"
        _write_csv(ratio_over, ["g", "a", "b"], [["r1", "0.80", "0.70"], ["r2", "0.40", "0.50"]])
        c_r1, out_r1, _ = self.run_cli(
            "check", str(self.topic), "--name", "r150", "--data-file", str(ratio_over),
            "--composition-cols", "a,b", "--mekiki", "off", "--now", NOW,
        )
        self.assertEqual(c_r1, 0)
        self.assertEqual(json.loads(out_r1)["status"], "anomaly_detected")

        c_pct, out_pct, _ = self.run_cli(
            "check", str(self.topic), "--name", "r150_pct", "--data-file", str(ratio_over),
            "--composition-cols", "pct:a,b", "--mekiki", "off", "--now", NOW,
        )
        self.assertEqual(c_pct, 0)
        self.assertEqual(json.loads(out_pct)["status"], "passed")

        pct_csv = self.root / "pct60_50.csv"
        _write_csv(pct_csv, ["g", "a", "b"], [["r1", "60.0", "50.0"]])
        c_rat, out_rat, _ = self.run_cli(
            "check", str(self.topic), "--name", "rat_force", "--data-file", str(pct_csv),
            "--composition-cols", "ratio:a,b", "--mekiki", "off", "--now", NOW,
        )
        self.assertEqual(c_rat, 0)
        self.assertEqual(json.loads(out_rat)["status"], "anomaly_detected")

        c_bad_pfx, _, _ = self.run_cli(
            "check", str(self.topic), "--name", "bad_pfx", "--data-file", str(ratio_over),
            "--composition-cols", "unknown:a,b", "--mekiki", "off", "--now", NOW,
        )
        self.assertEqual(c_bad_pfx, 2)

        # [S6] 空白・英文自由記述・動機語を含む外部 location を遮断して安全な default へ置換する
        self.assertEqual(
            paper_check._sanitize_location("author intentionally invented data", "doi:10.1/x"),
            "doi:10.1/x",
        )
        self.assertEqual(
            paper_check._sanitize_location("R2:\tC2", "doi:10.1/x"),
            "doi:10.1/x",
        )
        self.assertEqual(
            paper_check._sanitize_location("Main:R2:C3", "doi:10.1/x"),
            "Main:R2:C3",
        )
        feed_s6 = self.root / "feed_s6.jsonl"
        feed_s6.write_text(
            json.dumps({
                "doi": DOI_A,
                "anomalies": [{"code": "check1", "location": "author intentionally invented data"}],
            }) + "\n",
            encoding="utf-8",
        )
        c_s6, out_s6, _ = self.run_cli(
            "check", str(self.topic), "--doi", DOI_A, "--no-open-data",
            "--audit-feed", str(feed_s6), "--mekiki", "off", "--now", NOW,
        )
        self.assertEqual(c_s6, 0)
        p_s6 = json.loads(out_s6)
        self.assertEqual(p_s6["anomalies"][0]["location"], f"doi:{DOI_A}")


class AuditRound3RegressionTests(TopicFixtureTestCase):
    def test_m2_multi_doi_cell_and_stem_doi_conflict_rejected(self):
        # 1) map.md の 1 ファイルセルに複数 DOI が併記された場合は消失せず競合として拒否する
        (self.sources / "multi.md").write_text("Multi DOI.\n", encoding="utf-8")
        (self.sources / "paper.pdf").write_bytes(b"%PDF-1.4\n")
        (self.sources / "paper.md").write_text("Paper transcript.\n", encoding="utf-8")
        (self.topic / "map.md").write_text(
            "| ファイル | 元の URL |\n|---|---|\n"
            f"| multi.md | https://doi.org/{DOI_A} https://doi.org/{DOI_B} |\n"
            f"| paper.pdf | https://doi.org/{DOI_A} |\n",
            encoding="utf-8",
        )
        c1, _, err1 = self.run_cli("check", str(self.topic), "--source", "multi.md", "--no-open-data", "--now", NOW)
        self.assertEqual(c1, 2)
        self.assertIn("複数の異なる DOI", err1)

        # 2) paper.pdf -> DOI_A がある状態で --source paper.md --doi DOI_B を指定すると stem 競合として拒否する
        c2, _, err2 = self.run_cli(
            "check", str(self.topic), "--source", "paper.md", "--doi", DOI_B, "--no-open-data", "--now", NOW
        )
        self.assertEqual(c2, 2)
        self.assertIn("別 DOI", err2)

    def test_m3_exact_integer_grim_no_double_rounding(self):
        # D=10^40, N=D/2+1, mean=(D/4+2)/D は 60 桁中間除算だと二重丸めで偽通過するが、厳密整数商・余りでは異常検出する
        d = 10 ** 40
        n_val = d // 2 + 1
        mean_str = f"0.{d // 4 + 2:040d}"
        code, out, _ = self.run_cli(
            "check", str(self.topic), "--name", "grim40_bad",
            "--grim", f"N={n_val},mean={mean_str}", "--mekiki", "off", "--now", NOW,
        )
        self.assertEqual(code, 0)
        p_bad = json.loads(out)
        self.assertEqual(p_bad["status"], "anomaly_detected")

        # 実際に s_int = D//8 + 1 で到達する丸め値 (D//4 + 1)/D は厳密通過する
        mean_ok = f"0.{d // 4 + 1:040d}"
        code_ok, out_ok, _ = self.run_cli(
            "check", str(self.topic), "--name", "grim40_ok",
            "--grim", f"N={n_val},mean={mean_ok}", "--mekiki", "off", "--now", NOW,
        )
        self.assertEqual(code_ok, 0)
        self.assertEqual(json.loads(out_ok)["status"], "passed")

    def test_m5_m7_mekiki_paper_only_does_not_pass_unscrutinized_table(self):
        arith_csv = self.root / "arith_only.csv"
        _write_csv(arith_csv, ["step"], [[i] for i in range(1, 8)])
        bin_dir = self.root / "bin_mk_partial"
        bin_dir.mkdir()
        mk_script = bin_dir / "mekiki"
        mk_script.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "if '--help' in sys.argv:\n"
            "    print('Usage: mekiki [OPTIONS] COMMAND\\n\\nCommands:\\n  scrutinize  c\\n  paper       p\\n  scan-skill  s')\n"
            "elif sys.argv[1] == 'scrutinize':\n"
            "    print('{}')\n"
            "elif sys.argv[1] == 'paper':\n"
            "    print(json.dumps({'is_retracted': False}))\n",
            encoding="utf-8",
        )
        mk_script.chmod(0o755)
        with patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}), \
                patch.object(paper_check, "_open_remote_url", side_effect=OSError("offline")), \
                patch.object(paper_check.fetch, "url_problem", return_value=None):
            code, _, _ = self.run_cli(
                "check", str(self.topic), "--doi", DOI_A, "--data-file", str(arith_csv),
                "--check-remote", "--mekiki", "auto", "--now", NOW,
            )
        self.assertEqual(code, 2)

    def test_m8_s5_s6_xml_element_budget_long_header_unclosed_quote_and_strict_location(self):
        # 1) XLSX XML 要素数上限とネスト深度上限
        deep_xml = "<a>" * 35 + "</a>" * 35
        with self.assertRaises(paper_check.CheckUsageError):
            paper_check._parse_xml_bounded(deep_xml, "sheet1.xml", [1000])
        many_xml = "<r>" + ("<x/>" * 50) + "</r>"
        with self.assertRaises(paper_check.CheckUsageError):
            paper_check._parse_xml_bounded(many_xml, "sheet1.xml", [20])

        # 2) 長大ヘッダーの col_label 表示切り詰め
        long_hdr = "H" * 5000
        tbl = paper_check.SheetTable("t.csv", [long_hdr], [])
        self.assertLessEqual(len(tbl.col_label(0)), paper_check.MAX_HEADER_DISPLAY_LEN)

        # 3) 閉じ忘れ引用符 CSV の拒否
        bad_q = self.root / "unclosed.csv"
        bad_q.write_text('prob\n"0.5', encoding="utf-8")
        cq, _, _ = self.run_cli(
            "check", str(self.topic), "--name", "unclosed", "--data-file", str(bad_q), "--mekiki", "off", "--now", NOW
        )
        self.assertEqual(cq, 2)

        # 4) snake_case 自由記述の外部 location / code を遮断する
        self.assertEqual(
            paper_check._sanitize_location("deliberately_altered_data", "data.csv"),
            "data.csv",
        )
        self.assertEqual(
            paper_check._sanitize_code_token("deliberately_altered_data", "flagged"),
            "flagged",
        )
        self.assertEqual(paper_check._sanitize_location("Sheet2!B14:D20", "data.csv"), "Sheet2!B14:D20")
        self.assertEqual(paper_check._sanitize_location("Table3", "data.csv"), "Table3")


class AuditRound4RegressionTests(TopicFixtureTestCase):
    def test_m1_m2_s1_doi_only_conflict_name_override_and_bare_doi_map(self):
        (self.sources / "multi.md").write_text("Multi.\n", encoding="utf-8")
        (self.sources / "paper.pdf").write_bytes(b"%PDF-1.4\n")
        (self.sources / "paper.md").write_text("Transcript.\n", encoding="utf-8")
        # [S1] URL と裸 DOI 併記セルでも両 DOI が抽出される
        (self.topic / "map.md").write_text(
            "| ファイル | 元の URL |\n|---|---|\n"
            f"| multi.md | https://doi.org/{DOI_A} {DOI_B} |\n"
            f"| paper.pdf | https://doi.org/{DOI_A} |\n",
            encoding="utf-8",
        )
        # [M1] --doi 単独指定でも逆引きされた multi.md の複数 DOI 競合を検出して拒否する
        c1, _, err1 = self.run_cli("check", str(self.topic), "--doi", DOI_A, "--no-open-data", "--now", NOW)
        self.assertEqual(c1, 2)
        self.assertIn("複数の異なる DOI", err1)

        # [M2] --source paper.md --name other --doi DOI_B でも Path(sf).stem ("paper") の競合を検出して拒否する
        c2, _, err2 = self.run_cli(
            "check", str(self.topic), "--source", "paper.md", "--name", "other",
            "--doi", DOI_B, "--no-open-data", "--now", NOW,
        )
        self.assertEqual(c2, 2)
        self.assertIn("別 DOI", err2)

    def test_m3_multi_file_requires_every_tabular_file_verified(self):
        prob_csv = self.root / "prob_ok.csv"
        _write_csv(prob_csv, ["prob"], [["0.5"]])
        arith_csv = self.root / "arith_unverified.csv"
        _write_csv(arith_csv, ["step"], [[i] for i in range(1, 8)])
        # 片方の表が検査成立しても、もう片方の表が等差列のみで未検査なら偽通過させず終了コード 2
        c, _, err = self.run_cli(
            "check", str(self.topic), "--name", "mixed_files",
            "--data-file", str(prob_csv), "--data-file", str(arith_csv),
            "--mekiki", "off", "--now", NOW,
        )
        self.assertEqual(c, 2)
        self.assertIn("arith_unverified.csv", err)

    def test_m4_malformed_status_in_paper_checks_json_rejected_everywhere(self):
        (self.sources / "p.md").write_text("Quote line.\n", encoding="utf-8")
        (self.topic / "paper-checks.json").write_text(
            json.dumps({"schema_version": 1, "papers": {f"doi:{DOI_A}": {}}}),
            encoding="utf-8",
        )
        (self.topic / "extracts.json").write_text(
            json.dumps({
                "title": "t", "question": "q", "stopped": "s",
                "claims": [{
                    "claim": "c", "status": "根拠あり",
                    "quotes": [{"file": "p.md", "line": 1, "text": "Quote line.", "origin": f"https://doi.org/{DOI_A}"}],
                }],
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        with self.assertRaises(paper_check.CheckUsageError):
            paper_check.load_paper_checks(self.topic)
        c_vt, _, _ = self.run_cli("verify-topic", str(self.topic), "--require-checked")
        self.assertEqual(c_vt, 2)
        with patch.object(sys, "argv", ["report.py", "--strict-paper-check", str(self.topic)]), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(report.main(), 1)

    def test_round5_registered_unchecked_doi_map_order_and_unhashable_status(self):
        # 1) paper-checks.json にのみ DOI 付き unchecked 記録があり引用側に file のみがある場合も厳格検査でブロックする
        (self.sources / "reg_only.md").write_text("Registered unchecked line.\n", encoding="utf-8")
        c_reg, out_reg, _ = self.run_cli(
            "check", str(self.topic), "--source", "reg_only.md", "--doi", DOI_A, "--mekiki", "off", "--now", NOW
        )
        self.assertEqual(c_reg, 0)
        self.assertEqual(json.loads(out_reg)["status"], "unchecked")

        (self.topic / "extracts.json").write_text(
            json.dumps({
                "title": "t", "question": "q", "stopped": "s",
                "claims": [{
                    "claim": "c", "status": "根拠あり",
                    "quotes": [{"file": "reg_only.md", "line": 1, "text": "Registered unchecked line."}],
                }],
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        lv = {"summary": [{"text": "s", "quotes": [{"file": "reg_only.md", "line": 1, "text": "Registered unchecked line."}]}], "terms": [], "answers": []}
        (self.topic / "digest.json").write_text(
            json.dumps({"title": "t", "question": "q", "stopped": "s", "levels": {"lv1": lv, "lv2": lv, "lv3": lv}}, ensure_ascii=False),
            encoding="utf-8",
        )
        c_vt, _, _ = self.run_cli("verify-topic", str(self.topic), "--require-checked")
        self.assertEqual(c_vt, 1)
        with patch.object(sys, "argv", ["report.py", "--strict-paper-check", str(self.topic)]), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(report.main(), 1)
        with patch.object(sys, "argv", ["digest.py", "--strict-paper-check", str(self.topic)]), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(digest.main(), 1)

        # 2) map.md で複数ファイルと裸 DOI + URL が混在して並ぶとき元の出現位置順に対応付ける
        (self.topic / "map.md").write_text(
            "| ファイル | 元の URL |\n|---|---|\n"
            f"| a.md b.md | {DOI_A} https://doi.org/{DOI_B} |\n",
            encoding="utf-8",
        )
        self.assertEqual(paper_check.collect_reference_dois(self.topic, source_file="a.md"), [DOI_A])
        self.assertEqual(paper_check.collect_reference_dois(self.topic, source_file="b.md"), [DOI_B])

        # 3) status にリスト・辞書などの非ハッシュ型が入っていても TypeError ではなく CheckUsageError (exit 2) になる
        (self.topic / "paper-checks.json").write_text(
            json.dumps({"schema_version": 1, "papers": {f"doi:{DOI_A}": {"status": []}}}),
            encoding="utf-8",
        )
        with self.assertRaises(paper_check.CheckUsageError):
            paper_check.load_paper_checks(self.topic)
        c_bad_st, _, _ = self.run_cli("status", str(self.topic))
        self.assertEqual(c_bad_st, 2)

    def test_round6_doi_recheck_preserves_file_crlf_map_and_dup_doi_zip(self):
        # 1) --source + --doi 登録後に --doi 単独で再検査しても source_file / name が保持され、file のみ引用を厳格検査でブロックする
        (self.sources / "keep_link.md").write_text("Keep link line.\n", encoding="utf-8")
        self.run_cli("check", str(self.topic), "--source", "keep_link.md", "--doi", DOI_A, "--mekiki", "off", "--now", NOW)
        c_re, out_re, _ = self.run_cli("check", str(self.topic), "--doi", DOI_A, "--mekiki", "off", "--now", NOW)
        self.assertEqual(c_re, 0)
        p_re = json.loads(out_re)
        self.assertEqual(p_re["source_file"], "keep_link.md")
        self.assertEqual(p_re["name"], "keep_link")

        (self.topic / "extracts.json").write_text(
            json.dumps({
                "title": "t", "question": "q", "stopped": "s",
                "claims": [{
                    "claim": "c", "status": "根拠あり",
                    "quotes": [{"file": "keep_link.md", "line": 1, "text": "Keep link line."}],
                }],
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        c_vt, _, _ = self.run_cli("verify-topic", str(self.topic), "--require-checked")
        self.assertEqual(c_vt, 1)
        with patch.object(sys, "argv", ["report.py", "--strict-paper-check", str(self.topic)]), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(report.main(), 1)

        # 2) CRLF (\r\n) 形式の map.md でもヘッダー・行が解析され、さらに重複 DOI を含む 3 ファイル×3 トークンも位置順 zip される
        crlf_map = (
            "| ファイル | 元の URL |\r\n"
            "|---|---|\r\n"
            f"| a.md b.md c.md | {DOI_A} https://doi.org/{DOI_A} {DOI_B} |\r\n"
        )
        (self.topic / "map.md").write_bytes(crlf_map.encode("utf-8"))
        self.assertEqual(paper_check.collect_reference_dois(self.topic, source_file="a.md"), [DOI_A])
        self.assertEqual(paper_check.collect_reference_dois(self.topic, source_file="b.md"), [DOI_A])
        self.assertEqual(paper_check.collect_reference_dois(self.topic, source_file="c.md"), [DOI_B])

    def test_round7_doi_recheck_preserves_explicit_alias_and_report_digest_dup_doi_map(self):
        # 1) map.md に p.md -> DOI_A がある状態で --source p.md --name alias --doi DOI_A 登録後、--doi 単独再検査でも alias を維持
        (self.sources / "p.md").write_text("Paper P line.\n", encoding="utf-8")
        (self.sources / "alias.md").write_text("Alias P line.\n", encoding="utf-8")
        (self.sources / "a.md").write_text("Paper A line.\n", encoding="utf-8")
        (self.sources / "b.md").write_text("Paper B line.\n", encoding="utf-8")
        (self.sources / "c.md").write_text("Paper C line.\n", encoding="utf-8")
        (self.topic / "map.md").write_text(
            "| ファイル | 元の URL |\n|---|---|\n"
            f"| p.md | https://doi.org/{DOI_A} |\n"
            f"| a.md b.md c.md | {DOI_A} https://doi.org/{DOI_A} {DOI_B} |\n",
            encoding="utf-8",
        )
        self.run_cli(
            "check", str(self.topic), "--source", "p.md", "--name", "alias", "--doi", DOI_A, "--mekiki", "off", "--now", NOW
        )
        c_re, out_re, _ = self.run_cli("check", str(self.topic), "--doi", DOI_A, "--mekiki", "off", "--now", NOW)
        self.assertEqual(c_re, 0)
        p_re = json.loads(out_re)
        self.assertEqual(p_re["source_file"], "p.md")
        self.assertEqual(p_re["name"], "alias")

        # --source p.md --doi DOI_A および --source p.md 単独での再検査でも既存の別名 alias が p に上書きされない
        c_re2, out_re2, _ = self.run_cli(
            "check", str(self.topic), "--source", "p.md", "--doi", DOI_A, "--mekiki", "off", "--now", NOW
        )
        self.assertEqual(c_re2, 0)
        self.assertEqual(json.loads(out_re2)["name"], "alias")
        c_re3, out_re3, _ = self.run_cli(
            "check", str(self.topic), "--source", "p.md", "--mekiki", "off", "--now", NOW
        )
        self.assertEqual(c_re3, 0)
        self.assertEqual(json.loads(out_re3)["name"], "alias")

        # alias.md 単独引用でも DOI_A (unchecked) が照合され、--strict-paper-check で未確認ブロックされる
        (self.topic / "extracts.json").write_text(
            json.dumps({
                "title": "t", "question": "q", "stopped": "s",
                "claims": [{
                    "claim": "alias_ref", "status": "根拠あり",
                    "quotes": [{"file": "alias.md", "line": 1, "text": "Alias P line."}],
                }],
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        with patch.object(sys, "argv", ["report.py", "--strict-paper-check", str(self.topic)]), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(report.main(), 1)

        # 2) DOI_A と DOI_B を no_open_data で確認済みにした後、c.md 引用で report.py / digest.py が偽の doi_mismatch を起こさず通過する
        self.run_cli("check", str(self.topic), "--doi", DOI_A, "--no-open-data", "--mekiki", "off", "--now", NOW)
        self.run_cli("check", str(self.topic), "--doi", DOI_B, "--no-open-data", "--mekiki", "off", "--now", NOW)
        self.assertEqual(report.source_url(self.sources, "c.md"), f"https://doi.org/{DOI_B}")

        (self.topic / "extracts.json").write_text(
            json.dumps({
                "title": "t", "question": "q", "stopped": "s",
                "claims": [{
                    "claim": "c_ref", "status": "根拠あり",
                    "quotes": [{"file": "c.md", "line": 1, "text": "Paper C line."}],
                }],
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        lv = {"summary": [{"text": "s", "quotes": [{"file": "c.md", "line": 1, "text": "Paper C line."}]}], "terms": [], "answers": []}
        (self.topic / "digest.json").write_text(
            json.dumps({"title": "t", "question": "q", "stopped": "s", "levels": {"lv1": lv, "lv2": lv, "lv3": lv}}, ensure_ascii=False),
            encoding="utf-8",
        )
        with patch.object(sys, "argv", ["report.py", "--strict-paper-check", str(self.topic)]), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(report.main(), 0)
        with patch.object(sys, "argv", ["digest.py", "--strict-paper-check", str(self.topic)]), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(digest.main(), 0)

        # 3) DOI 未設定のトピックでも --source p_nodoi.md --name alias_nodoi 登録後の --source p_nodoi.md 再検査で別名と name: キーを維持
        (self.sources / "p_nodoi.md").write_text("No DOI paper line.\n", encoding="utf-8")
        (self.sources / "alias_nodoi.md").write_text("No DOI alias line.\n", encoding="utf-8")
        self.run_cli(
            "check", str(self.topic), "--source", "p_nodoi.md", "--name", "alias_nodoi",
            "--no-open-data", "--mekiki", "off", "--now", NOW,
        )
        c_nd, out_nd, _ = self.run_cli(
            "check", str(self.topic), "--source", "p_nodoi.md",
            "--grim", "N=12,mean=3.45", "--mekiki", "off", "--now", NOW,
        )
        self.assertEqual(c_nd, 0)
        p_nd = json.loads(out_nd)
        self.assertIsNone(p_nd["doi"])
        self.assertEqual(p_nd["name"], "alias_nodoi")
        self.assertEqual(p_nd["key"], "name:alias_nodoi")
        saved_nd = paper_check.load_paper_checks(self.topic)["papers"]
        self.assertIn("name:alias_nodoi", saved_nd)
        self.assertNotIn("name:p_nodoi", saved_nd)
        looked_nd = paper_check.lookup_paper_integrity(self.topic, source_file="alias_nodoi.md")
        self.assertIsNotNone(looked_nd)
        self.assertEqual(looked_nd["key"], "name:alias_nodoi")
        self.assertEqual(looked_nd["status"], "anomaly_detected")

    def test_imz01_utf32le_bom_decoded_and_dtd_rejected(self) -> None:
        xml_plain = b'<?xml version="1.0"?><root><v>1</v></root>'
        xml_utf32le = b"\xff\xfe\x00\x00" + xml_plain.decode("utf-8").encode("utf-32-le")
        decoded = paper_check._decode_xml_bytes(xml_utf32le, "sheet1.xml")
        self.assertIn("<v>1</v>", decoded)
        self.assertNotIn("\x00", decoded)

        xml_dtd = b'<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY x "y">]><root/>'
        dtd_utf32le = b"\xff\xfe\x00\x00" + xml_dtd.decode("utf-8").encode("utf-32-le")
        with self.assertRaises(paper_check.CheckUsageError):
            paper_check._decode_xml_bytes(dtd_utf32le, "evil.xml")

    def test_imz02_ratio_composition_with_integer_zero_detects_overflow(self) -> None:
        csv_path = self.topic / "ratio_zero.csv"
        csv_path.write_text("a,b,c\n0,0.85,0.85\n", encoding="utf-8")
        code, out, _ = self.run_cli(
            "check", str(self.topic), "--name", "ratio_zero_case",
            "--data-file", str(csv_path), "--composition-cols", "ratio:a,b,c",
            "--mekiki", "off", "--now", NOW,
        )
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["status"], "anomaly_detected")
        self.assertTrue(any(a["check"] == "arithmetic_consistency" for a in payload["anomalies"]))

        csv_int = self.topic / "ratio_int_only.csv"
        csv_int.write_text("a,b,c\n1,1,0\n", encoding="utf-8")
        code2, out2, _ = self.run_cli(
            "check", str(self.topic), "--name", "ratio_int_only_case",
            "--data-file", str(csv_int), "--composition-cols", "ratio:a,b,c",
            "--mekiki", "off", "--now", NOW,
        )
        self.assertEqual(code2, 0)
        self.assertEqual(json.loads(out2)["status"], "anomaly_detected")

    def test_imz04_audit_feed_without_doi_not_marked_checked(self) -> None:
        feed = self.topic / "feed.json"
        feed.write_text(json.dumps([{"doi": "10.1234/retracted", "retracted": True}]), encoding="utf-8")
        csv_ok = self.topic / "ok.csv"
        csv_ok.write_text(
            "x,y\n"
            "1.1234,2.5678\n"
            "1.2345,2.6789\n"
            "1.3456,2.7891\n"
            "1.4567,2.8912\n"
            "1.5678,2.9123\n"
            "1.6789,3.0234\n"
            "1.7891,3.1345\n"
            "1.8912,3.2456\n",
            encoding="utf-8",
        )
        code, out, _ = self.run_cli(
            "check", str(self.topic), "--name", "no_doi_feed_case",
            "--data-file", str(csv_ok), "--audit-feed", str(feed),
            "--mekiki", "off", "--now", NOW,
        )
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertNotIn("audit_feed", payload["checked_items"])
        self.assertTrue(any("--audit-feed" in w for w in payload["warnings"]))


if __name__ == "__main__":
    unittest.main()
