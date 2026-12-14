"""v3.1.0 W1: _core.py 共通純関数（redact_secret_url・publisher_hint・is_pirate_host）の単体テスト。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills/imozuru/scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import _core  # noqa: E402


class RedactSecretUrlTests(unittest.TestCase):
    def test_empty_and_no_query(self):
        self.assertEqual(_core.redact_secret_url(""), "")
        self.assertEqual(
            _core.redact_secret_url("https://example.com/articles/1"),
            "https://example.com/articles/1",
        )
        self.assertEqual(
            _core.redact_secret_url("https://example.com/articles/1#section-2"),
            "https://example.com/articles/1#section-2",
        )

    def test_single_secret_key_variants(self):
        expected_keys = ("api_key", "apikey", "appid", "token", "insttoken", "access_token", "key")
        self.assertEqual(_core.SECRET_QUERY_KEYS, frozenset(expected_keys))
        for key in expected_keys:
            with self.subTest(key=key):
                url = f"https://api.example.org/search?{key}=supersecret123"
                self.assertEqual(
                    _core.redact_secret_url(url),
                    f"https://api.example.org/search?{key}=[REDACTED]",
                )

    def test_multiple_secrets_preserve_non_secret_order_and_fragment(self):
        url = (
            "https://api.example.org/v2/items?q=deep+learning&api_key=sec1"
            "&page=2&token=sec2&filter=open,free#results"
        )
        expected = (
            "https://api.example.org/v2/items?q=deep+learning&api_key=[REDACTED]"
            "&page=2&token=[REDACTED]&filter=open,free#results"
        )
        self.assertEqual(_core.redact_secret_url(url), expected)

    def test_percent_encoded_and_mixed_case_keys(self):
        url = "https://api.example.org/search?api%5Fkey=sec1&API_KEY=sec2&%41%70%70%49%64=sec3&q=ok"
        expected = (
            "https://api.example.org/search?api%5Fkey=[REDACTED]"
            "&API_KEY=[REDACTED]&%41%70%70%49%64=[REDACTED]&q=ok"
        )
        self.assertEqual(_core.redact_secret_url(url), expected)

    def test_userinfo_removed_while_preserving_host_port_and_query_at(self):
        self.assertEqual(
            _core.redact_secret_url("https://user:pass@api.example.org:8080/v1?api_key=sec&email=a@b.org#top"),
            "https://api.example.org:8080/v1?api_key=[REDACTED]&email=a@b.org#top",
        )
        self.assertEqual(
            _core.redact_secret_url("https://secret_token@api.example.org/v1/doc#p1"),
            "https://api.example.org/v1/doc#p1",
        )
        self.assertEqual(
            _core.redact_secret_url("https://user:pass@[2001:db8::1]:8443/v1?token=abc"),
            "https://[2001:db8::1]:8443/v1?token=[REDACTED]",
        )

    def test_real_academic_api_url_shapes(self):
        pubmed = (
            "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
            "?db=pubmed&term=crispr[Title]&retmode=json&api_key=ncbi_secret_99"
        )
        self.assertEqual(
            _core.redact_secret_url(pubmed),
            "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
            "?db=pubmed&term=crispr[Title]&retmode=json&api_key=[REDACTED]",
        )
        springer = "https://api.springernature.com/meta/v2/json?q=doi:10.1038/s41586&api_key=sp_secret"
        self.assertEqual(
            _core.redact_secret_url(springer),
            "https://api.springernature.com/meta/v2/json?q=doi:10.1038/s41586&api_key=[REDACTED]",
        )
        cinii = "https://cir.nii.ac.jp/opensearch/all?q=quantum&count=20&appid=cinii_secret"
        self.assertEqual(
            _core.redact_secret_url(cinii),
            "https://cir.nii.ac.jp/opensearch/all?q=quantum&count=20&appid=[REDACTED]",
        )

    def test_schemeless_and_malformed_inputs_never_raise(self):
        self.assertEqual(
            _core.redact_secret_url("api.example.org/search?api_key=sec1&q=test"),
            "api.example.org/search?api_key=[REDACTED]&q=test",
        )
        self.assertEqual(
            _core.redact_secret_url("api_key=sec1&q=test&token=sec2"),
            "api_key=[REDACTED]&q=test&token=[REDACTED]",
        )
        self.assertEqual(
            _core.redact_secret_url("http://user:pass@[::1/broken?api_key=sec1&q=ok#frag"),
            "http://[::1/broken?api_key=[REDACTED]&q=ok#frag",
        )
        self.assertEqual(_core.redact_secret_url("not-a-url"), "not-a-url")

    def test_redact_logged_url_masks_privacy_and_secret_params(self):
        self.assertEqual(_core.PRIVACY_QUERY_KEYS, frozenset({"mailto", "email"}))
        cr_url = "https://api.crossref.org/works?query=neural&mailto=researcher@example.org&rows=10"
        # 既定の redact_secret_url は互換のため mailto を残し、include_privacy / redact_logged_url で伏せる
        self.assertEqual(_core.redact_secret_url(cr_url), cr_url)
        self.assertEqual(
            _core.redact_secret_url(cr_url, include_privacy=True),
            "https://api.crossref.org/works?query=neural&mailto=[REDACTED]&rows=10",
        )
        self.assertEqual(
            _core.redact_logged_url(cr_url),
            "https://api.crossref.org/works?query=neural&mailto=[REDACTED]&rows=10",
        )
        pubmed = (
            "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
            "?db=pubmed&api_key=sec123&EMAIL=user@example.org&%6d%61%69%6c%74%6f=p@example.org"
        )
        self.assertEqual(
            _core.redact_logged_url(pubmed),
            "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
            "?db=pubmed&api_key=[REDACTED]&EMAIL=[REDACTED]&%6d%61%69%6c%74%6f=[REDACTED]",
        )


class PublisherHintTests(unittest.TestCase):
    def test_all_doi_prefixes_and_non_elsevier_cambridge(self):
        cases = {
            "10.1007/s00123-024-00001-x": "springer_nature",
            "10.1038/s41586-024-00001-1": "springer_nature",
            "10.1186/s12915-024-00001-0": "springer_nature",
            "10.1057/s41599-024-00001-0": "springer_nature",
            "10.1016/j.cell.2024.01.001": "elsevier",
            "10.1053/j.gastro.2024.01.001": "elsevier",
            "10.1067/mem.2024.0001": "elsevier",
            "10.1078/0944-7113-00001": "elsevier",
            "10.1017/S000100000000001X": None,
            "10.1002/anie.202400001": "wiley",
            "10.1111/j.1467-985X.2024.00001.x": "wiley",
            "10.1046/j.1365-2958.2024.00001.x": "wiley",
            "10.1093/nar/gkad001": "oup",
            "10.2307/1234567": "jstor",
            "10.1126/science.adj0001": "aaas",
            "10.48550/arXiv.2401.12345": "arxiv",
            "arxiv:2401.12345v2": "arxiv",
        }
        for doi, expected in cases.items():
            with self.subTest(doi=doi):
                self.assertEqual(_core.publisher_hint(doi), expected)

    def test_doi_url_and_mixed_case_normalization(self):
        self.assertEqual(
            _core.publisher_hint("https://doi.org/10.1038/S41586-024-00001-1"),
            "springer_nature",
        )
        self.assertEqual(
            _core.publisher_hint("https://dx.doi.org/10.1016/J.CELL.2024.01.001/"),
            "elsevier",
        )
        self.assertEqual(
            _core.publisher_hint("DOI:10.48550/ARXIV.2401.12345."),
            "arxiv",
        )

    def test_url_host_fallback_and_doi_precedence(self):
        url_cases = {
            "https://link.springer.com/article/10.1007/x": "springer_nature",
            "https://www.nature.com/articles/s41586": "springer_nature",
            "https://nature.com/articles/s41586": "springer_nature",
            "https://api.springernature.com/meta/v2/json": "springer_nature",
            "https://bmcbiol.biomedcentral.com/articles/1": "springer_nature",
            "https://journal.springeropen.com/articles/1": "springer_nature",
            "https://www.sciencedirect.com/science/article/pii/1": "elsevier",
            "https://sciencedirect.com/science/article/pii/1": "elsevier",
            "https://api.elsevier.com/content/article/doi/1": "elsevier",
            "https://www.cell.com/cell/fulltext/1": "elsevier",
            "https://cell.com/cell/fulltext/1": "elsevier",
            "https://www.thelancet.com/journals/lancet/article/1": "elsevier",
            "https://thelancet.com/journals/lancet/article/1": "elsevier",
            "https://onlinelibrary.wiley.com/doi/1": "wiley",
            "https://api.wiley.com/onlinelibrary/tdm/v1/articles/1": "wiley",
            "https://academic.oup.com/nar/article/1": "oup",
            "https://www.jstor.org/stable/123": "jstor",
            "https://jstor.org/stable/123": "jstor",
            "https://www.science.org/doi/1": "aaas",
            "https://science.org/doi/1": "aaas",
            "https://www.jstage.jst.go.jp/article/1": "jstage",
            "https://jstage.jst.go.jp/article/1": "jstage",
            "https://api.jstage.jst.go.jp/searchapi/do": "jstage",
            "https://arxiv.org/abs/2401.12345": "arxiv",
            "https://export.arxiv.org/api/query": "arxiv",
        }
        for url, expected in url_cases.items():
            with self.subTest(url=url):
                self.assertEqual(_core.publisher_hint(None, url), expected)
                self.assertEqual(_core.publisher_hint("10.9999/unknown", url), expected)

        # DOI が決まる場合は URL より DOI を優先する
        self.assertEqual(
            _core.publisher_hint("10.1038/s41586-024-00001-1", "https://www.sciencedirect.com/"),
            "springer_nature",
        )

    def test_subdomain_boundaries_and_spoof_rejection(self):
        self.assertEqual(_core.publisher_hint(None, "https://sub.nature.com./articles/1"), "springer_nature")
        self.assertEqual(_core.publisher_hint(None, "https://sub.academic.oup.com/nar"), "oup")
        for spoof in (
            "https://evil-nature.com/articles/1",
            "https://nature.com.evil.org/articles/1",
            "https://other.oup.com/journal",
            "https://mysciencedirect.com/paper",
            "https://example.org/nature.com",
        ):
            with self.subTest(spoof=spoof):
                self.assertIsNone(_core.publisher_hint(None, spoof))

    def test_none_empty_and_malformed_inputs(self):
        for doi, url in (
            (None, None),
            ("", ""),
            ("   ", "   "),
            ("not-a-doi", "not-a-url"),
            ("10.1038/bad\u202edoi", "https://nature.com/bad\u202epath"),
            (None, "http://[::bad/"),
            (None, "ftp://arxiv.org/abs/2401.12345"),
        ):
            with self.subTest(doi=doi, url=url):
                self.assertIsNone(_core.publisher_hint(doi, url))


class IsPirateHostTests(unittest.TestCase):
    def test_pirate_domains_and_url_forms(self):
        positives = [
            "sci-hub.se",
            "www.sci-hub.st",
            "sub.libgen.rs",
            "annas-archive.org",
            "1lib.sk",
            "z-lib.org",
            "booksc.org",
            "b-ok.cc",
            "zlibrary.to",
            "singlelogin.re",
            "https://sci-hub.se/10.1038/s41586-024-00001-1",
            "http://WWW.SCI-HUB.ST:8080/paper",
            "https://sub.libgen.rs./book/index.php",
            "SCI-HUB.RU:443",
            "https://user:pass@annas-archive.org:8443/md5/123",
            "sci-hub.xn--p1ai",
            "www.sci-hub.\u0440\u0444",
            "\uff53\uff43\uff49\uff0d\uff48\uff55\uff42.se",
            "z-library.sk",
            "https://z-library.se/book/12345",
            "scihub.ru",
            "https://sci-hub2.ru/10.1000/test",
            "library.lol",
            "https://download.library.lol/main/12345",
        ]
        for value in positives:
            with self.subTest(value=value):
                self.assertTrue(_core.is_pirate_host(value))

    def test_legitimate_and_false_positive_boundaries_and_invalid(self):
        negatives = [
            "github.com",
            "doi.org",
            "link.springer.com",
            "my-sci-hub-notes.example.org",
            "notlibgen.example.com",
            "library.example.edu",
            "notlibrary.lol",
            "https://github.com/sci-hub/docs",
            "https://example.org/search?q=libgen",
            "mailto:user@sci-hub.se",
            "javascript:alert(1)",
            "[::1]",
            "https://[::1]:8080/path",
            "127.0.0.1",
            "",
            "   ",
            "sci-hub",
            "sci-hub.se..",
            "sci-hub.se:99999",
            "sci-hub.se\nbad",
            "http://[::bad/",
            None,
        ]
        for value in negatives:
            with self.subTest(value=value):
                self.assertFalse(_core.is_pirate_host(value))


class IsProxyHostTests(unittest.TestCase):
    def test_proxy_and_idp_hosts_detected(self):
        positives = [
            "ezproxy.example.ac.jp",
            "https://nature.com.ezproxy.example.ac.jp/articles/s41586",
            "https://www-sciencedirect-com.ezproxy.lib.utokyo.ac.jp/science/article/pii/1",
            "https://go.openathens.net/redirector/example.edu?url=https://doi.org/10.1000/x",
            "openathens.net",
            "openathens.example.edu",
            "shibboleth.example.ac.jp",
            "wayf.gakunin.nii.ac.jp",
            "gakunin.jp",
            "idp.example.ac.jp",
            "https://idp.example.org/idp/profile/SAML2/Redirect/SSO",
            "proxy.mit.edu",
            "proxy.example.ac.jp",
            "https://proxy.lib.example.org/login?url=https://doi.org/10.1000/x",
            "libproxy.nus.edu.sg",
            "https://www-nature-com.utokyo.idm.oclc.org/articles/x",
            "https://www.sciencedirect.com.ezp.lib.unimelb.edu.au/science/article/pii/1",
            "https://ezp-prod1.hul.harvard.edu/login",
            "https://ezp2.example.edu/login",
        ]
        for value in positives:
            with self.subTest(value=value):
                self.assertTrue(_core.is_proxy_host(value))

    def test_legitimate_publishers_and_invalid_inputs_are_false(self):
        negatives = [
            "doi.org",
            "dx.doi.org",
            "https://link.springer.com/article/10.1007/x",
            "https://www.sciencedirect.com/science/article/pii/1",
            "https://onlinelibrary.wiley.com/doi/1",
            "https://academic.oup.com/nar/article/1",
            "https://www.nature.com/articles/s41586",
            "https://arxiv.org/abs/2401.12345",
            "https://pubmed.ncbi.nlm.nih.gov/38500000/",
            "my-proxy.example.com",
            "127.0.0.1",
            "[::1]",
            "",
            "   ",
            "javascript:alert(1)",
            None,
        ]
        for value in negatives:
            with self.subTest(value=value):
                self.assertFalse(_core.is_proxy_host(value))


if __name__ == "__main__":
    unittest.main()
