"""chain.py が、キーを OpenAlex の ID・DOI・題名のどれと見なすかを検査する。"""

import contextlib
import http.server
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "skills/imozuru/scripts/chain.py"
SPEC = importlib.util.spec_from_file_location("imozuru_chain", SCRIPT)
chain = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(chain)

WORK = {"id": "https://openalex.org/W2073651707", "display_name": "Weak Bourbaki unmixed rings",
        "publication_year": 2004, "cited_by_count": 10, "doi": None, "best_oa_location": None}


class KeyKindTests(unittest.TestCase):
    """「W」で始まる題名を ID と取り違えない（イシュー #7）。"""

    def paths(self, *argv):
        seen = []

        def get(path, **params):
            seen.append(path)
            return WORK if path.startswith("/works/") else {"results": [WORK]}

        with patch.object(chain, "get", side_effect=get), \
                patch.object(sys, "argv", ["chain.py", *argv]), \
                contextlib.redirect_stdout(io.StringIO()):
            chain.main()
        return seen

    def test_title_starting_with_w_is_searched(self):
        self.assertEqual(self.paths("find", "Weak", "Bourbaki", "unmixed", "rings"), ["/works"])
        with patch.object(chain, "get", return_value={"results": [WORK]}) as get:
            self.assertEqual(chain.resolve("What is exploratory search"), WORK)
        self.assertEqual(get.call_args.args[0], "/works")

    def test_work_id_is_resolved_directly(self):
        self.assertEqual(self.paths("find", "W2073651707"), ["/works/W2073651707"])
        self.assertEqual(self.paths("find", "https://openalex.org/W2073651707"), ["/works/W2073651707"])

    def test_doi_is_resolved_directly(self):
        self.assertEqual(self.paths("find", "10.1016/j.jalgebra.2004.01.001"),
                         ["/works/doi:10.1016/j.jalgebra.2004.01.001"])


SCRIPTS = SCRIPT.parent

# chain.py を本物のサブプロセスで動かし、API の向き先だけを手元のサーバーへ向ける（本物の OpenAlex へは出ない）。
# chain.py のファイルを読み込んで API を書き換えてから main() を呼ぶだけで、取得・転送・記録の経路は本番と同じ
_RUNNER = """
import importlib.util, sys
path, api = sys.argv[1], sys.argv[2]
spec = importlib.util.spec_from_file_location("chain_under_test", path)
chain = importlib.util.module_from_spec(spec)
spec.loader.exec_module(chain)
chain.API = api
sys.argv = ["chain.py", *sys.argv[3:]]
try:
    sys.exit(chain.main())
except (OSError, ValueError) as e:
    print(f"取れなかった: {type(e).__name__}: {chain.clean(e)}", file=sys.stderr)
    sys.exit(1)
"""

CITING = [
    {"id": "https://openalex.org/W201", "display_name": "Citing paper one", "publication_year": 2021,
     "cited_by_count": 30, "doi": "https://doi.org/10.1000/one",
     "best_oa_location": {"pdf_url": "https://repo.example.org/one.pdf"}},
    {"id": "https://openalex.org/W202", "display_name": "Citing paper two", "publication_year": 2022,
     "cited_by_count": 20, "doi": "https://doi.org/10.1000/two", "best_oa_location": None},
    {"id": "https://openalex.org/W203", "display_name": "No DOI, OpenAlex page only", "publication_year": 2023,
     "cited_by_count": 1, "doi": None, "best_oa_location": None},
]


def _make_openalex(other_port):
    """OpenAlex のふりをする小さなサーバー。受けた要求の道筋を hits に残す。"""
    hits = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            path = self.path.split("?")[0]
            if path == "/works/W100":
                body = {"id": "https://openalex.org/W100", "display_name": "Seed", "publication_year": 2000,
                        "cited_by_count": 3, "doi": "https://doi.org/10.1000/seed", "best_oa_location": None}
            elif path == "/works":
                body = {"meta": {"count": len(CITING)}, "results": CITING}
            elif path == "/works/W666":  # 別のサーバーへ転送する（手元のサービスを読ませる手）
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{other_port}/secret")
                self.end_headers()
                return
            else:
                self.send_error(404)
                return
            raw = json.dumps(body).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, hits


class ChainSubprocessIntegrationTests(unittest.TestCase):
    """chain.py を実プロセスで動かし、queries.jsonl の記録から corpus.py の URL の状態まで繋ぐ。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.topic = Path(tmp.name) / "topic"
        (self.topic / "sources").mkdir(parents=True)
        self.other, self.other_hits = _make_openalex(0)
        self.api_server, self.api_hits = _make_openalex(self.other.server_address[1])
        for server in (self.other, self.api_server):
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
        self.api = f"http://127.0.0.1:{self.api_server.server_address[1]}"
        self.env = {**os.environ, "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}

    def run_chain(self, *args):
        return subprocess.run([sys.executable, "-I", "-c", _RUNNER, str(SCRIPT), self.api, *args], env=self.env,
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)

    def run_corpus(self, *args):
        return subprocess.run([sys.executable, "-I", str(SCRIPTS / "corpus.py"), *args], env=self.env,
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)

    def test_cites_writes_queries_jsonl_that_corpus_turns_into_candidates(self):
        done = self.run_chain("cites", "W100", "-n", "3", "--log", str(self.topic), "--round", "1")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("全3本中 上位3本", done.stdout)
        self.assertEqual(len(done.stdout.strip().splitlines()), 4)
        rows = [json.loads(line) for line in (self.topic / "queries.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(rows), 1)
        record = rows[0]
        self.assertEqual((record["by"], record["method"], record["round"], record["query"]), ("chain.py", "cites", 1, "W100"))
        self.assertEqual([h["url"] for h in record["hits"]],
                         ["https://doi.org/10.1000/one", "https://doi.org/10.1000/two", "https://openalex.org/W203"])
        self.assertEqual(record["hits"][0]["also"], ["https://repo.example.org/one.pdf"])
        self.assertTrue(any(path.startswith("/works?") and "cites%3AW100" in path for path in self.api_hits))
        # 取得の記録の無い URL は candidate。1 本を fetch.py が保存したことにすると saved_verified になる
        states = json.loads(self.run_corpus("states", str(self.topic), "--json").stdout)
        self.assertEqual(states["counts"]["candidate"], 4)  # 3 本の URL ＋ 無料 PDF の別の道
        (self.topic / "sources" / "one.md").write_text("one text\n", encoding="utf-8")
        (self.topic / "fetch-log.jsonl").write_text(json.dumps(
            {"url": "https://doi.org/10.1000/one", "name": "one", "status": "OK", "file": "one.md"}) + "\n", encoding="utf-8")
        again = json.loads(self.run_corpus("states", str(self.topic), "--json").stdout)
        self.assertEqual(again["states"]["doi:10.1000/one"]["state"], "saved_verified")
        self.assertEqual(again["counts"]["saved_verified"], 1)
        rebuilt = self.run_corpus("rebuild", str(self.topic))
        self.assertEqual(rebuilt.returncode, 0, rebuilt.stderr)
        self.assertEqual(len((self.topic / "corpus.jsonl").read_text(encoding="utf-8").splitlines()), 1)

    def test_two_chain_runs_append_two_whole_records(self):
        for _ in range(2):
            self.assertEqual(self.run_chain("cites", "W100", "--log", str(self.topic), "--round", "1").returncode, 0)
        lines = (self.topic / "queries.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual([json.loads(line)["query"] for line in lines], ["W100", "W100"])

    def test_redirect_to_another_host_is_refused_without_calling_it(self):
        done = self.run_chain("find", "W666", "--log", str(self.topic), "--round", "1")
        self.assertEqual(done.returncode, 1)
        self.assertIn("API の外への転送はたどらない", done.stderr)
        self.assertEqual(self.other_hits, [], "転送先のサーバーには要求を送らない")
        self.assertFalse((self.topic / "queries.jsonl").exists())


class SameOriginRedirectTests(unittest.TestCase):
    """_SameOrigin は、API と同じ場所への転送だけをたどる。"""

    def request(self, newurl):
        handler = chain._SameOrigin()
        req = chain.urllib.request.Request(chain.API + "/works/W1")
        return handler.redirect_request(req, io.BytesIO(b""), 302, "Found", {}, newurl)

    def test_other_hosts_schemes_and_lookalikes_are_refused(self):
        for newurl in ("http://127.0.0.1:8000/secret", "https://evil.example/works/W1", "https://api.openalex.org.evil.example/x",
                       "https://api.openalex.org@evil.example/x", "http://api.openalex.org/works/W1", "file:///etc/passwd",
                       "https://api.openalex.org", "//evil.example/x"):
            with self.subTest(newurl=newurl):
                with self.assertRaises(ValueError):
                    self.request(newurl)

    def test_a_redirect_inside_the_api_is_followed(self):
        redirected = self.request("https://api.openalex.org/works/W2")
        self.assertEqual(redirected.full_url, "https://api.openalex.org/works/W2")


if __name__ == "__main__":
    unittest.main()
