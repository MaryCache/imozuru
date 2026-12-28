"""機関プロファイル（所属に依存しない DB 設定）のテスト。通信しない。"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "skills" / "imozuru" / "scripts"))
import _core  # noqa: E402

SAMPLE = {
    "default": "my-library",
    "profiles": [
        {"id": "my-library", "name": "My Library",
         "proxy_template": "https://ezproxy.example.org/login?url={url_encoded}",
         "platforms": ["ebscohost"],
         "databases": [{"title": "ACM Digital Library",
                        "entry_url": "https://example.org/db/acm"}],
         "custom_databases": [
             {"title": "Example Local Database", "platform_family": "gale",
              "entry_url": "https://example.org/custom-db", "manual_only": False}],
         "entry_url_overrides": {}},
        {"id": "other-library", "name": "Other Library", "platforms": ["scopus"]},
    ],
}


def write_sample(tmp: str) -> str:
    path = Path(tmp) / "institutions.json"
    path.write_text(json.dumps(SAMPLE), encoding="utf-8")
    return str(path)


class InstitutionProfileTests(unittest.TestCase):
    def test_load_default_and_switch(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_sample(tmp)
            self.assertEqual(_core.load_institution_profile(path)["id"], "my-library")
            self.assertEqual(
                _core.load_institution_profile(path, "other-library")["id"],
                "other-library")
            with self.assertRaises(_core.Reject):
                _core.load_institution_profile(path, "no-such")

    def test_env_selection(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_sample(tmp)
            old = {k: os.environ.get(k) for k in
                   ("IMOZURU_INSTITUTION_PROFILE_FILE", "IMOZURU_INSTITUTION_ID")}
            try:
                os.environ["IMOZURU_INSTITUTION_PROFILE_FILE"] = path
                os.environ["IMOZURU_INSTITUTION_ID"] = "other-library"
                self.assertEqual(_core.load_institution_profile()["id"], "other-library")
            finally:
                for k, v in old.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_catalog_filtered_custom_and_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            prof = _core.load_institution_profile(write_sample(tmp))
            entries = _core.catalog_search(profile=prof)
            titles = [e["title"] for e in entries]
            self.assertIn("ACM Digital Library", titles)
            self.assertIn("Example Local Database", titles)
            self.assertLess(len(entries), 426)
            acm = _core.find_catalog_entry("ACM Digital Library", prof)
            self.assertEqual(acm["entry_url"], "https://example.org/db/acm")
            custom = _core.find_catalog_entry("Example Local Database", prof)
            # gale は manual-only 系統。プロファイルで弱められない。
            self.assertTrue(custom["manual_only"])
            self.assertEqual({p.id for p in _core.platform_catalog_search(profile=prof)},
                             {"ebscohost", "gale", "acm_dl"})

    def test_route_available_proxy_and_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            prof = _core.load_institution_profile(write_sample(tmp))
            plan = _core.build_route_plan(db="EBSCOhost", title="brain computer interface",
                                          institution_profile=prof)
            self.assertEqual(plan["institution"]["id"], "my-library")
            self.assertTrue(any(u["purpose"] == "institution_proxy"
                                and u["url"].startswith("https://ezproxy.example.org/")
                                for u in plan["urls_to_try"]))
            plan2 = _core.build_route_plan(doi="10.1109/example.123",
                                           institution_profile=prof)
            self.assertFalse(plan2["platform_available_at_institution"])
            self.assertNotIn("institutional_browser",
                             [s["route_type"] for s in plan2["steps"]])
            self.assertNotIn("publisher_tdm", [s["route_type"] for s in plan2["steps"]])

    def test_no_profile_keeps_all(self):
        self.assertEqual(len(_core.catalog_search()), 426)
        self.assertEqual(len(_core.platform_catalog_search()), 112)
        plan = _core.build_route_plan(db="EBSCOhost", title="x")
        self.assertIsNone(plan["institution"])

    def test_invalid_profile_rejected(self):
        with self.assertRaises(_core.Reject):
            _core.normalize_institution_profile(
                {"id": "x", "platforms": ["no_such_platform"]})
        with self.assertRaises(_core.Reject):
            _core.normalize_institution_profile(
                {"id": "x", "proxy_template": "https://example.org/login"})

    def test_cli_catalog_and_search_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_sample(tmp)
            out = subprocess.run(
                [sys.executable, str(ROOT / "skills/imozuru/scripts/scholar.py"),
                 "catalog", "--institution-profile", path, "--json"],
                capture_output=True, text=True, encoding="utf-8", timeout=60)
            self.assertEqual(out.returncode, 0, out.stderr)
            data = json.loads(out.stdout)
            self.assertEqual(data["institution"]["id"], "my-library")
            self.assertLess(data["total"], 426)
            out2 = subprocess.run(
                [sys.executable, str(ROOT / "skills/imozuru/scripts/scholar.py"),
                 "search-url", "--platform", "IEEE Xplore", "--query", "p300",
                 "--institution-profile", path],
                capture_output=True, text=True, encoding="utf-8", timeout=60)
            self.assertEqual(out2.returncode, 3)
            self.assertFalse(json.loads(out2.stdout)["supported"])


if __name__ == "__main__":
    unittest.main()
