"""imozuru の取得・照合・集計が共有する、標準ライブラリだけの共通部品。

fetch.py・watch.py・report.py・dashboard.py が、それぞれ写して持っていた判定を1か所に集める。
写しが分かれていると、片方だけ直して食い違う（宛先の検査と引用の照合で実際に起きた）。
通信はここに置かない（名前を引く処理は呼び手から受け取る）。ファイルの書き込みは、
第7群の原子的な書き込み（temp → fsync → replace）だけを置く。

中身は次の9群。
1. 安全なネットワーク境界（宛先の検査・Fake-IP の許可・IP リテラルの判定・ホスト名の ASCII 化）
2. 出典の正規化（normalize_origin・doi_key）
3. Markdown の隠し（mask_markup）
4. 抜き書きの照合（verify_quote_lines・verify_quote_file）
5. sources/ の本数とハッシュ（sources_snapshot ほか）
6. 文字種を見る読み取りの単位（reading_units）
7. v4 の W2〜W7 が共有する、落ちても壊れない書き込みと URL 4状態の定数・ID の検査
8. v3.1.0 の学術 DB 検索・出典判定・資格情報マスクの補助（redact_secret_url・publisher_hint・is_pirate_host）
9. 大学図書館 DB・出版社プラットフォーム表と取得ルート計画（PLATFORMS・build_route_plan・catalog_search）

他のスクリプトからは `sys.path` にフォルダを追加して `import _core` する。
このモジュールは同じフォルダの他のスクリプトを import しない（循環を作らない）。
"""

from __future__ import annotations

import sys

if sys.version_info < (3, 10):  # 以降の型注釈が 3.9 以下では TypeError になる
    raise SystemExit("imozuru には Python 3.10 以上が必要です（例: uv run --python 3.12 python ...）")

import contextlib
import functools
import errno
import hashlib
import io
import ipaddress
import json
import os
import re
import shlex
import stat
import tempfile
import time
import unicodedata
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from types import MappingProxyType
from typing import Callable, Iterator, NamedTuple

try:  # POSIX。Windows には無く、そのときは msvcrt の範囲ロックへ回す（topic_lock）
    import fcntl
except ImportError:  # pragma: no cover - Windows だけ
    fcntl = None
    import msvcrt


def ensure_utf8_stdio() -> None:
    """標準出力・標準エラーを UTF-8 に固定する。

    日本語ロケール（cp932）の Windows で --json をリダイレクトすると、
    UTF-8 前提の下流が読めない文字化けになるため、CLI 入口で呼ぶ。
    差し替え済みのストリーム（StringIO 等、reconfigure が無いもの）は触らない。
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                pass


def python_command() -> str:
    """生成する次手順コマンド先頭の Python 表記。

    Windows 既定では python3 が Microsoft Store のシムに取られて起動しないため、
    実行中インタプリタ（sys.executable）からプラットフォーム表記を決める。
    """
    exe = Path(sys.executable).name.lower() if sys.executable else ""
    if os.name == "nt":
        return "python"
    return exe if exe.startswith("python3") else "python3"

# ---------------------------------------------------------------------------
# 1. 安全なネットワーク境界
# ---------------------------------------------------------------------------

# Clash・Surge などの Fake-IP モードは、外の名前をこの帯域（ベンチマーク用の予約）へ引く。
# 帯域そのものは手元の宛先ではないが、一般の公開 IP でもないため、既定では止める
FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")

_ALLOW_PRIVATE_ENV = "IMOZURU_ALLOW_PRIVATE"
_ALLOW_FAKE_IP_ENV = "IMOZURU_ALLOW_FAKE_IP"

# ホスト名のラベル（RFC 1123）。英数字で始まり終わり、間にハイフンを許す
_LDH_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
# 「host:port」の port 部分が ASCII の数字だけ（空も可）のとき一致する。IPv6 の「[::1]:80」にも使う
_PORT_TEXT = re.compile(r"(?:\[[^\]]*\]|[^:\[\]]*)(?::[0-9]*)?")
# inet_aton が受け付ける数の書き方。10進・8進（先頭 0）・16進（0x）。ラベルごとに見る
_NUMERIC_LABEL = re.compile(r"[0-9]+|0[xX][0-9a-fA-F]*")

_IPV6_EMBED_NETS = (
    ipaddress.ip_network("::/96"),
    ipaddress.ip_network("64:ff9b::/96"),
    ipaddress.ip_network("64:ff9b:1::/48"),
)


def addresses_inside(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> list:
    """IP と、その IPv6 の中に埋め込まれた IPv4 を返す。

    64:ff9b::7f00:1（NAT64）や ::127.0.0.1 は IPv6 としては「インターネット上」に数えられるが、
    中の IPv4 は 127.0.0.1。NAT64 のある回線では手元へ届く（2026-10-20 の2回目のレビュー）。
    """
    found = [ip]
    if ip.version == 6:
        low32 = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if ip.ipv4_mapped:
            found.append(ip.ipv4_mapped)
        if ip.sixtofour:
            found.append(ip.sixtofour)
        if ip.teredo:
            found.extend(ip.teredo)
        if any(ip in net for net in _IPV6_EMBED_NETS):
            found.append(low32)
    return found


def ascii_host(host: str) -> str:
    """ホスト名を ASCII にする。ASCII ならそのまま、非 ASCII なら IDNA（Punycode）に直して返す。

    空・制御文字を含む・IDNA に直せない（空のラベルや長すぎるラベル）ときは ValueError。
    直した結果が IP リテラルでなければ、各ラベルが LDH（英数字とハイフン・両端はハイフンでない・63 字まで）かも確認する。
    全角の「％」（NFKC で「%」になる）や NBSP のように、IDNA の変換を通っても ASCII の記号や空白で残る字を、
    ホストとして通さないため。FQDN の末尾の「.」は1個だけ許す。
    標準の idna 符号化（IDNA 2003）を使うのは、外のパッケージを入れず、http.client が
    つなぐときに使う変換と同じ結果にそろえるため。
    """
    if not host or any(ord(c) < 0x20 or ord(c) == 0x7F for c in host):
        raise ValueError("ホスト名が空か、制御文字を含む")
    if host.isascii():
        converted = host
    else:
        try:
            converted = host.encode("idna").decode("ascii")
        except UnicodeError as e:
            raise ValueError(f"ホスト名を IDNA に直せない（{e}）") from e
    try:
        ipaddress.ip_address(converted)
    except ValueError:
        labels = converted.split(".")
        if len(labels) > 1 and labels[-1] == "":
            labels.pop()  # FQDN の末尾の「.」
        if not all(_LDH_LABEL.fullmatch(label) for label in labels):
            raise ValueError("ホスト名のラベルが LDH（英数字とハイフン）でない") from None
    return converted


def ascii_url(url: str) -> str:
    """パスとクエリにそのまま入った日本語の字などを % で符号化し、国際化ドメイン名を Punycode にする。

    urllib は要求の行を ASCII で組むため、辞書の項目名や自治体のファイル名を符号化せずに
    書いたリンクは UnicodeEncodeError で止まる（和竿の漆塗りの試行で 36 本中 2 本）。
    safe に % を入れるため、符号化済みの URL は変わらない。
    ホストが非 ASCII なら、検査と同じ ascii_host の結果に差し替える（ポートは残す）。
    「@」か「%」を含む netloc は検査が断るため、ここでも触らない。
    """
    p = urllib.parse.urlsplit(url)
    path = urllib.parse.quote(p.path, safe="/%:@!$&'()*+,;=~")
    query = urllib.parse.quote(p.query, safe="=&%/:+?@!$'()*,;~")
    netloc = p.netloc
    host = p.hostname
    if host and not host.isascii() and "@" not in netloc and "%" not in netloc:
        port = p.port  # 範囲外のポートは ValueError。検査済みの URL では起きない
        netloc = ascii_host(host) + (f":{port}" if port is not None else "")
    return urllib.parse.urlunsplit((p.scheme, netloc, path, query, p.fragment))


def is_ip_literal(host: str) -> bool:
    """ホストが IP アドレスそのものの書き方か。名前を引いた結果ではなく、書かれた形で見る。

    Fake-IP の許可は「名前を引いたら 198.18.0.0/15 に当たった」場合だけに限る。
    宛先を 198.18.0.1 と直接書いた URL まで通すと、手元のサービスへの入口が増えるため。
    IPv4・IPv6（角括弧・末尾の「.」・ゾーン ID の有無を問わない）に加え、inet_aton が数として読む
    省略形（3323068417・0xc6120001・198.18.1・8進）も IP とみなす。
    ラベルがすべて数の形のときだけ true にし、example.com や 0xdeadbeef.com のような実在しうる
    ホスト名は false にする。判断がつかない形は IP とみなす側（止める側）へ倒す。
    """
    h = unicodedata.normalize("NFKC", host).replace("。", ".").replace("｡", ".").strip()
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    if h.endswith(".") and not h.endswith(".."):
        h = h[:-1]
    if not h:
        return False
    try:
        ipaddress.ip_address(h.split("%", 1)[0])
        return True
    except ValueError:
        pass
    labels = h.split(".")
    return all(_NUMERIC_LABEL.fullmatch(label) for label in labels)


def is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """一般のインターネット宛先か。マルチキャスト・未指定・予約済みも拒否する。"""
    return ip.is_global and not (ip.is_multicast or ip.is_unspecified or ip.is_reserved)


def _fake_ip_env() -> bool:
    return os.environ.get(_ALLOW_FAKE_IP_ENV) == "1"


def _private_env() -> bool:
    return os.environ.get(_ALLOW_PRIVATE_ENV) == "1"


def _in_fake_net(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """IPv4 が Fake-IP の帯域か。IPv4-mapped の IPv6 は中の IPv4 を見る。"""
    if ip.version == 6:
        mapped = ip.ipv4_mapped
        return mapped is not None and mapped in FAKE_IP_NET
    return ip in FAKE_IP_NET


def is_blocked_ip(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
    *,
    host_is_literal: bool = False,
    allow_fake_ip: bool | None = None,
) -> bool:
    """この IP へつないではいけないか。

    公開 IP は通す。Fake-IP の許可（allow_fake_ip、None なら環境変数 IMOZURU_ALLOW_FAKE_IP=1）が
    あるときだけ、名前を引いて 198.18.0.0/15 に当たった IP を通す。ホストが IP リテラルなら許可しない。
    """
    if is_public_ip(ip):
        return False
    if allow_fake_ip is None:
        allow_fake_ip = _fake_ip_env()
    if allow_fake_ip and not host_is_literal and _in_fake_net(ip):
        return False
    return True


def check_resolved_ips(
    host: str,
    addrs: list[str],
    *,
    allow_private: bool | None = None,
    allow_fake_ip: bool | None = None,
) -> tuple[ipaddress.IPv4Address | ipaddress.IPv6Address, bool] | None:
    """名前を引いた先の全部を検査する。止めるべき IP があれば (その IP, Fake-IP の許可で通せる形か) を返す。

    1つでも止める IP があれば全体を止める。[198.18.0.1, 127.0.0.1] のように Fake-IP と手元の宛先が
    混ざる答えを、Fake-IP の許可だけで通さないため。IPv6 に埋め込まれた IPv4 も全部見る。
    戻り値の2つ目は、止めた IP が Fake-IP の帯域で、かつホストが IP リテラルでないこと。
    呼び手が「IMOZURU_ALLOW_FAKE_IP=1 で通せる」と案内するかを決めるのに使う。
    allow_private が真（None なら IMOZURU_ALLOW_PRIVATE=1）なら検査を全部外す。
    """
    if allow_private is None:
        allow_private = _private_env()
    if allow_private:
        return None
    literal = is_ip_literal(host)
    for addr in addrs:
        for ip in addresses_inside(ipaddress.ip_address(addr.split("%", 1)[0])):  # IPv6 の %eth0 を外す
            if is_blocked_ip(ip, host_is_literal=literal, allow_fake_ip=allow_fake_ip):
                return ip, (not literal and _in_fake_net(ip))
    return None


def check_url_safety(url: str, *, resolver: Callable[[str], list[str]]) -> str | None:
    """取りに行ってはいけない URL なら理由を、よければ None を返す。

    URL も転送の先も、検索結果のページを書いた他人が決める。127.0.0.1 や社内の宛先を書かれると、
    手元で動いているサービス（開発用のサーバー・ローカルの AI・ブラウザのデバッグ口）の中身を
    sources/ に写してしまう（2026-10-20 のレビュー）。名前を引いた先が全部インターネット上の
    宛先のときだけ通す。10進や16進で書いた IP も、名前を引けば 127.0.0.1 などになるため同じく止まる。
    名前を引いてから接続するまでの間に引き先を変える手（DNS rebinding）は、つなぐ直前に
    引き直して確認した IP へじかにつなぐこと（呼び手の _pinned_connection）で防ぐ。
    プロキシを通すときは名前をプロキシが引くため、この固定では DNS rebinding を防げない。

    ホストの部分に「@」か「%」があれば断る。urlsplit は「x@a.example」の a.example を見るが、
    urllib は x@a.example をそのまま引き、「%61」は urllib だけが a に戻す。検査とつなぐ先がずれる。
    VPN などで外の名前まで内側の宛先に引ける環境では、環境変数 IMOZURU_ALLOW_PRIVATE=1 で
    宛先の検査だけを外せる（http(s) の検査は残る）。Fake-IP の環境では、名前を引いた先が
    198.18.0.0/15 のときだけ IMOZURU_ALLOW_FAKE_IP=1 で通せる（IP を直接書いた URL は通さない）。
    resolver は名前を引く関数で、テストが差し替えられるよう呼び手から受け取る。
    """
    # urlsplit は \t・\r・\n を黙って外し、NUL は resolver やソケットへ渡る。検査と接続の見る URL がずれるため、
    # 制御文字（NUL・改行・タブなど）を含む URL は構文を読む前に断る
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in url):
        return "URL の形が壊れている"
    try:
        p = urllib.parse.urlsplit(url)
        host = p.hostname
        # 範囲外（:99999）や数字でないポート（:abc・全角の :８０）は、ここで ValueError にして断る。
        # 全角の数字は古い Python の int() が通すため、ASCII の数字だけかも自分で見る
        if p.port is not None and p.port > 65535:
            raise ValueError("ポートが範囲外")
        if not _PORT_TEXT.fullmatch(p.netloc.rpartition("@")[2]):
            raise ValueError("ポートが ASCII の数字でない")
    except ValueError:
        return "URL の形が壊れている"
    if p.scheme.lower() not in {"http", "https"}:
        return "http(s) の URL だけを取りに行く"
    if not host:
        return "URL にホストが無い"
    if "@" in p.netloc or "%" in p.netloc:
        return "URL のホストに「@」か「%」が入っている"
    # 国際化ドメイン名は、検査より前に Punycode（ASCII）へ1回だけ直す。検査も接続（ascii_url）も
    # この直した名前を使うため、検査した宛先とつなぐ宛先がずれない。全角の「。」や全角の数字で
    # 書いた 127.0.0.1 も、直せば普通の 127.0.0.1 になって下の検査で止まる。
    # ASCII のホストも同じ関数で LDH を確認する（空白や制御文字を含む名前を resolver に渡さない）
    try:
        host = ascii_host(host)
    except ValueError:
        return "URL の形が壊れている"
    if _private_env():
        return None
    try:
        addrs = resolver(host)
    except (OSError, UnicodeError, ValueError) as e:
        return f"ホストを引けない（{e}）"
    hit = check_resolved_ips(host, addrs, allow_private=False)
    if hit is None:
        return None
    ip, fake_candidate = hit
    if fake_candidate:
        return (f"手元や内側の宛先（{ip}）には取りに行かない"
                "（Clash・Surge などの Fake-IP 環境なら IMOZURU_ALLOW_FAKE_IP=1、"
                "VPN などで外の名前も内側に引ける環境なら IMOZURU_ALLOW_PRIVATE=1 で外せる）")
    return (f"手元や内側の宛先（{ip}）には取りに行かない"
            "（VPN などで外の名前も内側に引ける環境なら IMOZURU_ALLOW_PRIVATE=1 で外せる）")


# ---------------------------------------------------------------------------
# 2. 出典の正規化
# ---------------------------------------------------------------------------

UNKNOWN_ORIGIN = "不明"

# 値に入れない字。制御文字・向きを変える字・幅の無い空白・行と段落の区切り・サロゲート
_ORIGIN_UNSAFE = re.compile(
    "[\x00-\x1f\x7f-\x9f\u061c\u200b\u200e\u200f\u2028-\u202e\u2060-\u2069\ufeff\ud800-\udfff]")
_URL_FORBIDDEN = re.compile(r"[\s\"'<>\\]")
_SCHEME_HEAD = re.compile(r"([A-Za-z][A-Za-z0-9+.\-]*):(.*)", re.S)
# 「scheme:本文」の形で、リンクにすると危ない道。スペースが続けば「Data: 総務省…」のような文として扱う
_DANGEROUS_SCHEMES = frozenset({
    "javascript", "data", "vbscript", "file", "blob", "about", "ftp", "mailto", "tel", "sms", "intent", "view-source",
})
_TRACKING_PARAM = re.compile(r"(?:utm_.*|fbclid|gclid|mc_cid|mc_eid|ref_src)", re.I)
# arXiv の ID。新形式（2401.12345）と旧形式（hep-th/9901001・cond-mat.mes-hall/9901001・math.AG/0601001）
_ARXIV_NEW = r"[0-9]{4}\.[0-9]{4,5}"
_ARXIV_OLD = r"[A-Za-z]+(?:-[A-Za-z]+)*(?:\.[A-Za-z]+(?:-[A-Za-z]+)*)?/[0-9]{7}"
_ARXIV_ID = re.compile(rf"({_ARXIV_NEW}|{_ARXIV_OLD})(?:v[0-9]+)?")
_ARXIV_PATH = re.compile(rf"/(?:abs|html|pdf)/({_ARXIV_NEW}|{_ARXIV_OLD})(?:v[0-9]+)?(?:\.pdf)?")
_ARXIV_HOSTS = frozenset({"arxiv.org", "export.arxiv.org", "ar5iv.org", "ar5iv.labs.arxiv.org"})
_DOI_BODY = re.compile(r"10\.[0-9]{4,9}/[^\s\"'<>\\]+")
_DOI_HOSTS = frozenset({"doi.org", "dx.doi.org"})
_ARXIV_DOI_PREFIX = "10.48550/arxiv."


_PERCENT_RUN = re.compile(r"(?:%[0-9A-Fa-f]{2})+")
_UNRESERVED = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")


def _canon_percent(text: str) -> str:
    """`%XX` の書き方をそろえる。同じパスの別の書き方（%e3%81%82・%E3%81%82・あ）を同じ文字列にするため。

    UTF-8 として読める非 ASCII の字と、予約されていない ASCII（英数字と -._~）は字に戻し、
    それ以外の `%XX` は 16 進を大文字にして残す。「%2F」を「/」に戻さないのは、パスの区切りに
    変わると別のページを指すため。読めないバイト列と、制御文字・向きを変える字・空白になる字は
    `%XX` のまま残し、origin に入れない字（_ORIGIN_UNSAFE）が復号で紛れ込まないようにする。
    """
    def decode(match: re.Match[str]) -> str:
        raw = bytes.fromhex(match.group(0).replace("%", ""))
        out: list[str] = []
        for ch in raw.decode("utf-8", errors="surrogateescape"):
            code = ord(ch)
            if 0xDC80 <= code <= 0xDCFF:  # surrogateescape が、不正なバイトの代わりに入れた字の範囲
                out.append(f"%{code - 0xDC00:02X}")
            elif ch in _UNRESERVED:
                out.append(ch)
            elif code >= 0x80 and unicodedata.category(ch)[0] in "LNMSP" and not _ORIGIN_UNSAFE.match(ch):
                out.append(ch)
            else:
                out.extend(f"%{b:02X}" for b in ch.encode("utf-8"))
        return "".join(out)

    return unicodedata.normalize("NFC", _PERCENT_RUN.sub(decode, text))


def _arxiv_key(raw: str) -> str:
    """arXiv の ID から版（v2）を外し、小文字の `arxiv:<id>` にする。版違いを同じ出典として数えるため。"""
    m = _ARXIV_ID.fullmatch(raw)
    if m is None:
        raise ValueError("arXiv の ID の形ではない")
    return f"arxiv:{m.group(1).lower()}"


def doi_key(ident: str) -> str:
    """DOI を比べるための鍵にする。`doi:10.xxxx/yyy`（小文字・末尾の「/」と「.」を外す）を返す。

    arXiv が自分の論文に振る DOI（10.48550/arxiv.<ID>）は、同じ論文の arXiv URL と同じ出典のため
    `arxiv:<ID>` にそろえる。空白・引用符・山括弧・制御文字を含む値や、DOI の形でない値は ValueError。
    """
    if not isinstance(ident, str):
        raise ValueError("DOI は文字列で指定する")
    s = ident.strip()
    s = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", s, flags=re.I)
    s = re.sub(r"^doi:", "", s, flags=re.I)
    if _ORIGIN_UNSAFE.search(s) or _URL_FORBIDDEN.search(s):
        raise ValueError("DOI に空白・引用符・山括弧・制御文字は使えない")
    s = _canon_percent(s).rstrip("/.").lower()
    if not _DOI_BODY.fullmatch(s):
        raise ValueError("DOI の形ではない")
    if s.startswith(_ARXIV_DOI_PREFIX):
        return _arxiv_key(s[len(_ARXIV_DOI_PREFIX):])
    return f"doi:{s}"


def _normalize_http_origin(value: str) -> str:
    """http(s) の URL を、同じページを指す別の書き方が同じ文字列になる形にする。"""
    if _URL_FORBIDDEN.search(value):
        raise ValueError("origin の URL に空白・引用符・山括弧・バックスラッシュは使えない")
    try:
        parts = urllib.parse.urlsplit(value)
        port = parts.port  # 範囲外のポートは、読んだ時点で ValueError になる
    except ValueError as e:
        raise ValueError(f"origin の URL を読めない（{e}）") from None
    # 空の「@」（http://@host/）も資格情報の入口のため断る
    if "@" in parts.netloc:
        raise ValueError("origin の URL に資格情報を含めない")
    if not parts.hostname:
        raise ValueError("origin にホストのある http(s) の URL を指定する")
    if port == 0:
        raise ValueError("origin の URL のポートが 0")
    scheme = parts.scheme.lower()
    host = parts.hostname.lower().rstrip(".")
    for prefix in ("www.", "m."):
        # 残りにドットが無い（www.com・m.jp）ときは、ホスト名そのもののため外さない
        if host.startswith(prefix) and "." in host[len(prefix):]:
            host = host[len(prefix):]
    path = urllib.parse.unquote(parts.path) if host in _DOI_HOSTS else _canon_percent(parts.path)
    if host in _DOI_HOSTS:
        try:
            return doi_key(path.lstrip("/"))
        except ValueError:
            pass  # DOI の形でなければ普通の URL として残す
    elif host in _ARXIV_HOSTS:
        m = _ARXIV_PATH.fullmatch(path.rstrip("/"))
        if m:
            return _arxiv_key(m.group(1))
    if ":" in host:
        host = f"[{host}]"
    default = 80 if scheme == "http" else 443
    netloc = host if port is None or port == default else f"{host}:{port}"
    kept = [_canon_percent(q) for q in parts.query.split("&")
            if q and not _TRACKING_PARAM.fullmatch(urllib.parse.unquote_plus(q.partition("=")[0]))]
    # 並びだけが違う同じ問い合わせを同じ鍵にする。同じ名前の複数指定（a=2&a=1）は、並びに意味があるため入れ替えない
    kept.sort(key=lambda q: q.partition("=")[0])
    return urllib.parse.urlunsplit((scheme, netloc, path.rstrip("/"), "&".join(kept), ""))


def normalize_origin(value: object) -> str:
    """一次出典の値を、同じ出典なら同じ文字列になる形にそろえる。

    - None・空・「不明」・unknown は「不明」
    - 文字列でない値と、制御文字・向きを変える字・サロゲートを含む値は ValueError
    - arXiv（arxiv: 表記・arxiv.org・ar5iv の abs/html/pdf）は `arxiv:<ID>`（版と .pdf は外す）
    - DOI（doi: 表記・doi.org・arXiv の DOI）は `doi:<DOI>`（arXiv の DOI は `arxiv:<ID>`）
    - http(s) の URL は、ホストの小文字化・www.／m. の除去・既定ポートの除去・追跡用パラメータと
      フラグメントと末尾の「/」の除去。資格情報・ポート 0・空白や引用符・http(s) 以外の危ない書き方は ValueError
    - それ以外は URL でない自由文として、空白をそろえて casefold する（「Data: 総務省統計局 2023」など）
    """
    if value is None:
        return UNKNOWN_ORIGIN
    if not isinstance(value, str):
        raise ValueError("origin は文字列で指定する")
    if _ORIGIN_UNSAFE.search(value):
        raise ValueError("origin に制御文字・向きを変える字は使えない")
    v = unicodedata.normalize("NFC", value).strip()
    if not v or v == UNKNOWN_ORIGIN or v.lower() == "unknown":
        return UNKNOWN_ORIGIN
    head = _SCHEME_HEAD.fullmatch(v)
    if head is not None:
        scheme, rest = head.group(1).lower(), head.group(2)
        if scheme == "arxiv":
            return _arxiv_key(rest.strip())
        if scheme == "doi":
            return doi_key(rest)
        if rest.startswith("//"):
            if scheme not in ("http", "https"):
                raise ValueError(f"origin の {scheme}:// は使えない（http(s) の URL か出典の名前にする）")
            return _normalize_http_origin(v)
        if scheme in _DANGEROUS_SCHEMES and not rest[:1].isspace():
            raise ValueError(f"origin に {scheme}: の書き方は使えない")
    return " ".join(v.split()).casefold()


# ---------------------------------------------------------------------------
# 3. Markdown の隠し
# ---------------------------------------------------------------------------

_FENCE_OPEN = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_BLANK_LINE = re.compile(r"\n[ \t\r]*\n")
# 1つのリンク先の長さの上限。閉じていない「](」が文書の終わりまで探し続けないため
_LINK_TARGET_MAX = 2048
# リンクの見出し（`[` から `]` まで）をさかのぼって探す長さの上限。長い 1 行で探索が二乗にならないため
_LINK_LABEL_MAX = 4096


def mask_markup(text: str, *, mask_comments: bool = False) -> str:
    """Markdown の「本文でない部分」を空白に置き換える。字数と改行の位置は変えない。

    隠すのは、フェンス付きコードブロック（3つ以上のバッククォートかチルダ）・インラインコード
    （CommonMark どおり、同じ長さのバッククォートの並びで閉じるもの）・リンクと画像の URL 部分
    `](...)`（入れ子の括弧は釣り合うまで）。mask_comments が真なら HTML コメントも隠す。
    角括弧・脚注・内部語の検査が、コードや URL の中の `arr[0]` や `[x]` に反応しないために使う。
    位置を保つため、隠した後の文字列で見つけた位置を、元の文章の行と列にそのまま使える。
    """
    out = list(text)

    def blank(start: int, end: int) -> None:
        for k in range(start, end):
            if out[k] != "\n":
                out[k] = " "

    lines = text.split("\n")
    offsets: list[int] = []
    pos = 0
    for line in lines:
        offsets.append(pos)
        pos += len(line) + 1
    block_start: int | None = None  # フェンスの外の連続した行の始まり（行の番号）
    fence: tuple[str, int] | None = None
    for idx, line in enumerate(lines):
        if fence is None:
            m = _FENCE_OPEN.match(line)
            if m and not (m.group(1)[0] == "`" and "`" in m.group(2)):
                if block_start is not None:
                    _mask_inline(text, offsets[block_start], offsets[idx], blank, mask_comments)
                    block_start = None
                fence = (m.group(1)[0], len(m.group(1)))
                blank(offsets[idx], offsets[idx] + len(line))
            elif block_start is None:
                block_start = idx
        else:
            blank(offsets[idx], offsets[idx] + len(line))
            close = re.fullmatch(rf" {{0,3}}{re.escape(fence[0])}{{{fence[1]},}}[ \t\r]*", line)
            if close:
                fence = None
    if fence is None and block_start is not None:
        _mask_inline(text, offsets[block_start], len(text), blank, mask_comments)
    return "".join(out)


def _mask_inline(text: str, start: int, end: int, blank: Callable[[int, int], None], comments: bool) -> None:
    """フェンスの外の text[start:end] で、インラインコード・リンク先・（任意で）HTML コメントを隠す。"""
    i = start
    while i < end:
        c = text[i]
        if c == "\\":
            i += 2  # エスケープされた字（\` や \] ）は区切りに使わない
            continue
        if c == "`":
            run_end = i
            while run_end < end and text[run_end] == "`":
                run_end += 1
            width = run_end - i
            limit = _BLANK_LINE.search(text, run_end, end)
            limit_at = limit.start() if limit else end  # コードは空行をまたげない
            found = _find_backtick_run(text, run_end, limit_at, width)
            if found is None:
                i = run_end
            else:
                blank(i, found + width)
                i = found + width
            continue
        if c == "]" and text[i + 1:i + 2] == "(" and _link_label_opens(text, i, start):
            limit = min(end, i + 2 + _LINK_TARGET_MAX)
            close = _link_target_end(text, i + 1, limit)
            if close is None:
                # 「java\tscript:x」のように、タブや改行で割ったリンク先は、ブラウザが空白を外して辿る。
                # 空白（U+0020）と「<」を含まない括弧の中身なら、リンク先として隠す
                close = _matching_paren(text, i + 1, limit)
                if close is not None and re.search("[ <]", text[i + 2:close]):
                    close = None
            if close is not None:
                blank(i + 1, close + 1)
                i = close + 1
                continue
        if comments and text.startswith("<!--", i):
            close = text.find("-->", i + 4, end)
            stop = end if close < 0 else close + 3
            blank(i, stop)
            i = stop
            continue
        i += 1


def _find_backtick_run(text: str, start: int, end: int, width: int) -> int | None:
    """start 以降で、ちょうど width 個のバッククォートが続く場所の位置。長さが違う並びは飛ばす。"""
    i = start
    while i < end:
        if text[i] != "`":
            i += 1
            continue
        run_end = i
        while run_end < end and text[run_end] == "`":
            run_end += 1
        if run_end - i == width:
            return i
        i = run_end
    return None


def _is_escaped(text: str, at: int) -> bool:
    """text[at] の直前に、奇数個のバックスラッシュが続いているか（その字がエスケープされているか）。"""
    n = 0
    while at - 1 - n >= 0 and text[at - 1 - n] == "\\":
        n += 1
    return n % 2 == 1


def _link_label_opens(text: str, close_at: int, start: int) -> bool:
    """text[close_at] の「]」に釣り合う「[」が同じ段落にあり、リンクの見出しになれるか。

    対の「[」が無い「]」と、脚注の参照 `[^F1]` は、続く「(...)」が本文の括弧のため、リンク先として隠さない。
    探すのは start（フェンスの外の塊の頭）・空行・_LINK_LABEL_MAX 字前までで、入れ子の「[」「]」は釣り合わせる。
    """
    depth = 1
    lower = max(start, close_at - _LINK_LABEL_MAX)
    j = close_at - 1
    while j >= lower:
        c = text[j]
        if c == "\n":
            prev_nl = text.rfind("\n", start, j)
            if not text[prev_nl + 1:j].strip():  # 直前の行が空白だけ＝段落の頭を越えた
                return False
        elif c in "[]" and not _is_escaped(text, j):
            depth += 1 if c == "]" else -1
            if depth == 0:
                return text[j + 1:j + 2] != "^"
        j -= 1
    return False


def _matching_paren(text: str, open_at: int, limit: int) -> int | None:
    """text[open_at] の「(」に釣り合う「)」の位置。空行・上限・閉じないときは None。"""
    depth = 0
    i = open_at
    while i < limit:
        c = text[i]
        if c == "\\":
            i += 2
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i
        elif c == "\n" and text[i + 1:i + 2] in ("\n", ""):
            return None  # リンク先は空行をまたげない
        i += 1
    return None


def _skip_blank(text: str, i: int, limit: int) -> int | None:
    """i から空白・タブ・改行を読み飛ばした位置。改行が 2 つ以上（空行）なら None。"""
    newlines = 0
    while i < limit and text[i] in " \t\r\n":
        if text[i] == "\n":
            newlines += 1
            if newlines > 1:
                return None
        i += 1
    return i


def _link_target_end(text: str, open_at: int, limit: int) -> int | None:
    """text[open_at] の「(」から始まる `(リンク先 "題")` の、閉じの「)」の位置。リンクの形でなければ None。

    CommonMark のインラインリンクの形だけを通す。リンク先は `<...>` か、空白と制御文字を含まず括弧が
    釣り合う連なり。題は空白をはさんだ "..."・'...'・(...)。本文の括弧（`(補足: F12 と <script>)` のように
    空白で語が続くもの）は、題の形でないため None で、隠さない。空行・上限・閉じないときも None。
    """
    i = _skip_blank(text, open_at + 1, limit)
    if i is None or i >= limit:
        return None
    if text[i] == "<":
        i += 1
        while True:
            if i >= limit:
                return None
            c = text[i]
            if c == "\\":
                i += 2
                continue
            if c in "\n<":
                return None
            i += 1
            if c == ">":
                break
    else:
        depth = 0
        while i < limit:
            c = text[i]
            if c == "\\":
                i += 2
                continue
            if c in " \t\r\n" or ord(c) < 0x20:
                break
            if c == "(":
                depth += 1
            elif c == ")":
                if depth == 0:
                    break
                depth -= 1
            i += 1
        if depth:
            return None
    after_target = i
    i = _skip_blank(text, i, limit)
    if i is None or i >= limit:
        return None
    if text[i] == ")":
        return i
    opener = text[i]
    if i == after_target or opener not in "\"'(":
        return None  # 題の前には空白が必要。題でない語が続くなら、本文の括弧
    closer = ")" if opener == "(" else opener
    i += 1
    while i < limit:
        c = text[i]
        if c == "\\":
            i += 2
            continue
        if c == closer:
            break
        if c == "(" and opener == "(":
            return None
        if c == "\n" and text[i + 1:i + 2] in ("\n", ""):
            return None
        i += 1
    else:
        return None
    i = _skip_blank(text, i + 1, limit)
    if i is None or i >= limit or text[i] != ")":
        return None
    return i


# ---------------------------------------------------------------------------
# 4. 抜き書きの照合
# ---------------------------------------------------------------------------

# 抜き書きが指せる行数の上限。これを超える範囲は「どこを写したか」を言えなくなる
MAX_QUOTE_LINE_SPAN = 30
# 「…」で省いてよい長さ。これを超える省略は、同じ文の中でなければ認めない
MAX_OMISSION_CHARS = 120
# 「…」で区切った断片の最小の長さ。短い断片は、無関係な場所に偶然一致する
MIN_ELLIPSIS_FRAGMENT_CJK = 6
MIN_ELLIPSIS_FRAGMENT_WORDS = 3

# 負号として扱う字。PDF は U+2212 を、和文は全角の U+FF0D を、組版された英文は en dash（U+2013）を使うことがある
MINUS = ("-", "−", "－", "–")
# 符号つきの数の始まり。「.」だけでは数にしない（「- .NET 8」の「.NET」を負号の後ろと見なさない）
SIGNED_NUMBER = re.compile(r"[.．]?\d")
# 負号の直前にこの字があれば、語の中のハイフンか範囲（COVID-19・18-65・50%–60%・行末で切った「period-」）として扱う。
# 和文の「気温は－5度」を通さないよう、仮名や漢字は含めない。
# アクセント付きのラテン文字（é・ü・ñ）・ギリシャ文字・キリル文字は、英数字と同じ語の字として数える
# （「Covid‑19」と同じく「año-5」の「-」は語の中のハイフンで、負号ではない）。
# ラテン文字の範囲から乗算記号 ×（U+00D7）と除算記号 ÷（U+00F7）は除く（「2×−5」の「−」は負号）。
# ベトナム語や大文字のエスツェットを含む拡張ラテン文字（U+1E00〜1EFF）は追加する（「thế-5」の「-」は語の中のハイフン）
WORD_CHAR = re.compile(
    r"[A-Za-z0-9０-９Ａ-Ｚａ-ｚ%％°À-ÖØ-öø-ɏḀ-ỿͰ-ϿЀ-ӿ]")

# 「…」で省いた部分にあると、引用の意味が逆になりうる語（否定・逆接）。警告だけで、失敗にはしない
_NEGATION_JA = "ない|なかっ|なく|なし|ず|ぬ|ませ|でなく|ではなく|否定|誤り|誤っ|しかし|ただし|ただ|一方|反面"
_NEGATION_EN = ("not|never|no|neither|nor|without|cannot|can[’']t|won[’']t|didn[’']t|doesn[’']t|isn[’']t|"
                "aren[’']t|wasn[’']t|couldn[’']t|wouldn[’']t|hasn[’']t|however|but|except|unless")
_NEGATION_CUE = re.compile(rf"(?<![A-Za-z])(?:{_NEGATION_EN})(?![A-Za-z])|{_NEGATION_JA}", re.I)
# 文の切れ目。全角のピリオド（．）と、行の切れ目（改行・ページ区切りは _norm_with_breaks が別に記録する）を含む
_SENTENCE_BOUNDARY = re.compile(r"[。！？．.!?\n]")
# 負号と数のあいだに入りうる通貨記号（-$500・-¥1,000）。数の始まりにもなる
CURRENCY_SIGNS = "$¥￥€£₩"
_QUOTE_NUMBER_START = re.compile(rf"(?:[{re.escape(CURRENCY_SIGNS)}]\s*)?[.．]?\d")
# 改行を含む空白の連なりを、行の切れ目と見なす字（改行・復帰・垂直タブ・改ページ・段落の区切りなど）
_LINE_BREAK_CHARS = frozenset("\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029")


class QuoteCheck(NamedTuple):
    """抜き書き1件の照合結果。context は前後の行、c0・c1 はその行番号の範囲（1始まり）。"""

    ok: bool
    reason: str
    context: list[str]
    c0: int
    c1: int
    warnings: list[str]


def norm_quote(s: str) -> str:
    """照合用に空白・改行・箇条書きの印をそろえる。文字の意味は変えない。
    数が続く行頭の「- 」は負号かもしれないため残す（#19）。
    先頭で NFC にそろえるのは、仏・独・西・韓の原文が é を「e＋結合アクセント」の分解形で持つことがあり、
    抜き書きの合成形と見た目が同じなのに一致しなくなるため。NFKC にしないのは、全角と半角・
    上付きの数字などを同じにすると、別の文字の引用まで通してしまうため"""
    s = unicodedata.normalize("NFC", s)
    s = re.sub(r"(?m)^\s*(?:\*|-(?!\s*[.．]?\d))\s+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


_BULLET_AT_LINE_START = r"^\s*(?:\*|-(?!\s*[.．]?\d))\s+"
# 行の切れ目の次に来ると、段落・見出し・箇条書き・表の頭と見なす語（空白で割った 1 語）。
# 折り返しだけの行の切れ目（文の途中）は、ここに当たらない限り文の切れ目にしない
_STRUCTURE_START = re.compile(r"(?:#{1,6}|[>•・●▪◦‣*+-]|[0-9]{1,3}[.)．）]|[①-⑳])\Z|\|")
# 行頭の記号を消すとき、消した場所へ入れて段落の切れ目として覚えておく字（改ページ。_LINE_BREAK_CHARS の 1 字）
_STRONG_BREAK = "\x0c"


def _is_structural_break(run: str, following: str) -> bool:
    """空白の連なり run が、文の切れ目に当たる行の切れ目か。following は連なりの次の語。

    改行を含まない連なりは切れ目でない。次のどれかなら切れ目: 空行（改行が 2 つ以上）・改ページ・
    次の語が見出し／箇条書き／番号／表の頭（_STRUCTURE_START）。PDF や整形で折り返しただけの改行は、
    文の途中のため切れ目にしない。
    """
    chars = [c for c in run.replace("\r\n", "\n") if c in _LINE_BREAK_CHARS]
    if not chars:
        return False
    return len(chars) >= 2 or _STRONG_BREAK in run or _STRUCTURE_START.match(following) is not None


def _norm_with_breaks(s: str, *, bullet_each_line: bool) -> tuple[str, frozenset[int]]:
    """norm_quote と同じ形にそろえた文字列と、文の切れ目に当たる行の切れ目の位置（そろえたあとの添字）を返す。

    norm_quote は改行も空白 1 つに畳むため、「…」で省いた部分が段落・見出し・箇条書き・表の境をまたいだことを、
    そろえたあとでは見分けられない。省略の検査（verify_quote_lines）は、返す位置で切れ目を見る。
    切れ目の判定は _is_structural_break。bullet_each_line が偽なら行頭の記号は先頭だけ、真なら norm_quote と同じく
    各行の頭で消し、消した記号は段落の切れ目として覚える。
    """
    s = unicodedata.normalize("NFC", s)
    if bullet_each_line:
        s = re.sub("(?m)" + _BULLET_AT_LINE_START, _STRONG_BREAK, s)
    else:
        s = re.sub(_BULLET_AT_LINE_START, " ", s, count=1)
    tokens = [(m.group(0), m.group(0).isspace()) for m in re.finditer(r"\s+|\S+", s)]
    while tokens and tokens[0][1]:
        tokens.pop(0)
    while tokens and tokens[-1][1]:
        tokens.pop()
    out: list[str] = []
    breaks: set[int] = set()
    length = 0
    for index, (text, blank) in enumerate(tokens):
        if blank:
            if _is_structural_break(text, tokens[index + 1][0]):
                breaks.add(length)
            text = " "
        out.append(text)
        length += len(text)
    return "".join(out), frozenset(breaks)


def after_minus(region: str, at: int) -> bool:
    """region の at の直前（空白を除く）が負号か。英数字の直後のハイフンは語の一部のため負号にしない"""
    head = region[:at].rstrip()
    spaced = len(head) != at
    # 通貨記号をはさんだ負号（-$500・-¥1,000）。「$」の手前から見る
    if head and head[-1] in CURRENCY_SIGNS:
        stripped = head[:-1]
        head = stripped.rstrip()
        spaced = len(head) != len(stripped)
    if not head.endswith(MINUS):
        return False
    # 空白をはさむ en dash は範囲（2019 – 2020）か挿入のダッシュ。負号の en dash は数に接する（–0.5）。
    # ハイフンは空白があっても負号とする（Markdown の「- 5 mg」・#19）
    if head.endswith("–") and spaced:
        return False
    return not WORD_CHAR.fullmatch(head[-2:-1] or " ")


def inside_number(region: str, at: int) -> bool:
    """region の at が、数の途中か（15 の「5」・2.5 の「5」・1,200 の「200」）。

    「5 mg」という抜き書きが「15 mg」や「2.5 mg」の途中に一致して通ると、別の量を写したことになる。
    """
    if at <= 0:
        return False
    if region[at] in ".．":
        # 「.5」という書き写しが「-0.5」「0.5」の小数点から始まるとき、整数部を落として別の数に見せる
        return region[at - 1].isdigit()
    if not region[at].isdigit():
        return False
    prev = region[at - 1]
    if prev.isdigit():
        return True
    return prev in ".,．，" and at >= 2 and region[at - 2].isdigit()


def _match_positions(pieces: list[str], region: str) -> list[tuple[int, int]] | None:
    """区切りが前の区切りより後ろに順に現れるときの (開始, 終了) の並び。現れなければ None。
    数で始まる区切りは、負号の直後と数の途中では数えない（「- 5 mg」の中の「5 mg」・「15 mg」の「5 mg」を通さない）。
    数で終わる区切りは、直後に数が続く所では数えない（「125 ms」の「12」・「0.95」の「0」を通さない）"""
    found: list[tuple[int, int]] = []
    pos = 0
    for piece in pieces:
        number = bool(_QUOTE_NUMBER_START.match(piece))
        at = region.find(piece, pos)
        while at >= 0 and ((number and (after_minus(region, at) or inside_number(region, at)))
                           or _cuts_number_tail(region, at + len(piece))):
            at = region.find(piece, at + 1)
        if at < 0:
            return None
        found.append((at, at + len(piece)))
        pos = at + len(piece)
    return found


def _cuts_number_tail(region: str, end: int) -> bool:
    """region[:end] が数字で終わり、直後に数の続き（数字・「.」「,」と数字）があるか。数の途中で切った一致を見つける。"""
    if end <= 0 or end >= len(region) or not region[end - 1].isdigit():
        return False
    after = region[end]
    return after.isdigit() or (after in ".．,，" and region[end + 1:end + 2].isdigit())


def in_order(pieces: list[str], region: str) -> bool:
    """区切りがどれも、前の区切りより後ろに region の中で現れるか。"""
    return _match_positions(pieces, region) is not None


_NONSPACED_RANGES = (
    (0x1100, 0x11FF), (0x3040, 0x30FF), (0x3130, 0x318F), (0x31F0, 0x31FF), (0x3400, 0x4DBF),
    (0x4E00, 0x9FFF), (0xA960, 0xA97F), (0xAC00, 0xD7FF), (0xF900, 0xFAFF), (0xFF66, 0xFF9F),
    (0x20000, 0x2FA1F), (0x0E00, 0x0EFF), (0x1000, 0x109F), (0x1780, 0x17FF), (0x3100, 0x312F),
    (0xA9E0, 0xA9FF), (0xAA60, 0xAA7F), (0x19E0, 0x19FF),
)


def _is_nonspaced(ch: str) -> bool:
    """語を空白で区切らない文字体系（漢字・仮名・ハングル・タイ・ラオ・クメール・ミャンマー・注音）の字か。"""
    cp = ord(ch)
    return any(lo <= cp <= hi for lo, hi in _NONSPACED_RANGES)


def _substantive(ch: str) -> bool:
    """文字か数字か（Unicode の一般カテゴリが L か N）。記号・区切り・空白は実質の字に数えない。"""
    return unicodedata.category(ch)[0] in "LN"


def _fragment_long_enough(piece: str) -> bool:
    """「…」で区切った断片が、偶然の一致を避けられる長さか。
    語を空白で区切らない字を含む断片は文字・数字が 6 字以上、そうでなければ文字・数字を含む語が 3 語以上。
    「・・・・・・」や「| | |」のような記号だけの並びは、字数が足りても実質の字が無いため通さない"""
    if any(_is_nonspaced(c) and _substantive(c) for c in piece):
        return sum(1 for c in piece if _substantive(c)) >= MIN_ELLIPSIS_FRAGMENT_CJK
    return sum(1 for word in piece.split() if any(_substantive(c) for c in word)) >= MIN_ELLIPSIS_FRAGMENT_WORDS


def _omission_crosses_sentence(region: str, breaks: frozenset[int], lo: int, hi: int) -> bool:
    """region[lo:hi] の省略が MAX_OMISSION_CHARS を超え、しかも文・行の切れ目を含むか。

    切れ目は、文末の記号（。！？．.!?）か、_norm_with_breaks が記録した行の切れ目（段落・見出し・箇条書き・表の境）。
    省略の端にある切れ目（省いた部分が見出しや箇条書きの頭から始まる場合）も数える。
    """
    body = region[lo:hi].strip()
    if len(body) <= MAX_OMISSION_CHARS:
        return False
    return bool(_SENTENCE_BOUNDARY.search(body)) or any(lo <= b < hi for b in breaks)


def verify_quote_lines(
    lines: list[str],
    suffix: str,
    q: dict,
    *,
    context_lines: int = 3,
    strict_omission: bool = False,
) -> QuoteCheck:
    """抜き書きが原文の指定の行（前後2行の余裕つき）にそのまま在るか。前後の文脈も返す。

    lines は原文を「\\n」だけで分けたもの（splitlines() はページ区切り \\f も改行に数え、grep・sed と行番号がずれる）。
    suffix は原文の拡張子（".md" なら行ごとに箇条書きの印を消した形でも照らす）。
    strict_omission が真のとき、次も満たさない抜き書きを落とす。
    - 行の範囲が MAX_QUOTE_LINE_SPAN 行以内
    - 「…」で区切った断片がそれぞれ十分に長い（_fragment_long_enough）
    - 断片のあいだの省略が MAX_OMISSION_CHARS 字以内か、同じ1文の中（文の切れ目を含まない）
    「…」で省いた部分に否定・逆接の語があれば warnings に書く（失敗にはしない）。
    """
    fail = QuoteCheck(False, "", [], 0, 0, [])
    text = q.get("text")
    if not isinstance(text, str) or not text.strip():
        return fail._replace(reason="抜き書きの本文が空")
    # 0 や負の行・end が line より前の指定は、前後2行の余裕で原文の頭に寄せると通ってしまい、
    # 指していない行を「照合済み」と見せる（2026-10-20 のレビュー）。原文の中の行だけを受け付ける
    # end が無いか null なら1行だけ（null は前から通っていたため受け付け続ける）
    first = q.get("line")
    last = first if q.get("end") is None else q["end"]
    if not all(type(n) is int for n in (first, last)) or not 1 <= first <= last <= len(lines):
        return fail._replace(reason="行の指定が原文の範囲に無い")
    if strict_omission and last - first + 1 > MAX_QUOTE_LINE_SPAN:
        return fail._replace(reason=f"抜き書きの範囲が {MAX_QUOTE_LINE_SPAN} 行を超える")
    # ここから先は、検査を通った first・last だけを使う
    start = max(1, first - 2)
    end = min(len(lines), last + 2)
    # スペースでつないでから整えると、行頭の印は1行目のものしか消えない。2行目より後の「- 」が残り、
    # 箇条書きにまたがる抜き書きが落ちた（penpenguin の記事・2026-10-17）。
    # Markdown の原文に限り、行ごとに印を消した形でも照らす。Markdown の行頭の「- 」はリストの印で、
    # HTML から起こした .md は段落が1行にまとまる。従来の形を残すのは、印ごと写した前からの抜き書きを落とさないため。
    # 行頭の「- 」は負号のことがあり、消すと「- 5 mg」を「5 mg」と写した抜き書きまで通る（2026-10-26 のレビュー）。
    # 拡張子では見分けられない。fetch.py は text/plain も .md で保存し、「- 5 mg」は Markdown としても
    # 負号か印か決まらない（#19）。そこで norm_quote() は数字の前の「- 」を消さず、_match_positions() は
    # 負号の直後から始まる抜き書きを通さない。数字で始まる項目は「- 」ごと写さないと照合できないが、符号を落とすよりよい
    window = lines[start - 1:end]
    # 行の切れ目の位置も持つ（省略が箇条書き・表・見出しをまたぐかを、あとで見るため）
    regions = [_norm_with_breaks("\n".join(window), bullet_each_line=False)]
    if suffix.lower() == ".md":
        regions.append(_norm_with_breaks("\n".join(window), bullet_each_line=True))
    # 2段組の PDF は左右の段が1行に混ざり、何行かにまたがる文はそのままでは照合できない
    # （Yoshida 2008 で起きた）。抜き書きを「…」で区切れば、区切りごとに順に照らす。
    # 区切りはページにも「…」として残るため、省いたことが読む人に見える。
    pieces = [norm_quote(p) for p in text.split("…") if norm_quote(p)]
    c0 = max(1, first - context_lines)
    c1 = min(len(lines), last + context_lines)
    context = lines[c0 - 1:c1]
    # 原文そのものに「…」がある（「Wait… what」）なら、省略として割る前に、字面のとおりの一致を先に見る。
    # 割って照らすと、原文どおりの写しが「断片が短すぎる」で落ちる
    if "…" in text:
        whole = norm_quote(text)
        if whole and any(_match_positions([whole], region) is not None for region, _ in regions):
            return QuoteCheck(True, "", context, c0, c1, [])
    matched: list[tuple[int, int]] | None = None
    matched_region = ""
    matched_breaks: frozenset[int] = frozenset()
    for region, breaks in regions:
        matched = _match_positions(pieces, region) if pieces else None
        if matched is not None:
            matched_region, matched_breaks = region, breaks
            break
    if matched is None:
        return QuoteCheck(False, "指定の行の前後に抜き書きが見つからない", context, c0, c1, [])
    warnings: list[str] = []
    if "…" in text:
        if strict_omission:
            for piece in pieces:
                if not _fragment_long_enough(piece):
                    return QuoteCheck(False, f"「…」で区切った断片が短すぎる（{piece[:20]}）", context, c0, c1, [])
            # 隣の断片とのあいだに加え、最初の断片の終わりから最後の断片の始まりまでの全体でも見る。
            # 短い省略を重ねて、文をまたぐ長い省略を通す手を防ぐ
            spans = [(a_end, b_start) for (_, a_end), (b_start, _) in zip(matched, matched[1:])]
            if len(matched) > 2:
                spans.append((matched[0][1], matched[-1][0]))
            if any(_omission_crosses_sentence(matched_region, matched_breaks, lo, hi) for lo, hi in spans):
                return QuoteCheck(False, f"「…」で省いた部分が {MAX_OMISSION_CHARS} 字を超え、文をまたいでいる",
                                  context, c0, c1, [])
        for (_, prev_end), (next_start, _) in zip(matched, matched[1:]):
            cue = _NEGATION_CUE.search(matched_region[prev_end:next_start])
            if cue:
                warnings.append(f"「…」で省いた部分に否定・逆接の語（{cue.group(0)}）がある。意味が逆でないか原文で確かめる")
    return QuoteCheck(True, "", context, c0, c1, warnings)


def verify_quote_file(
    src_dir: Path,
    q: dict,
    *,
    context_lines: int = 3,
    strict_omission: bool = False,
) -> QuoteCheck:
    """q["file"] の原文を src_dir から安全に開き、verify_quote_lines で照合する。

    ファイル名は src_dir の中の通常のファイルだけを指せる。絶対パス・「..」・symlink で外へ抜ける道・
    調べもの1件のフォルダ（src_dir の親）の外は、照合の前に断る。
    """
    fail = QuoteCheck(False, "原文のファイルを開けない", [], 0, 0, [])
    name = q.get("file")
    if not isinstance(name, str) or not name:
        return fail
    relative = Path(name)
    if relative.is_absolute() or PureWindowsPath(name).is_absolute() or ".." in relative.parts:
        return fail
    # <名前>.pages.json はページの索引で、原文ではない。索引の JSON の文字列に一致する抜き書きを、
    # 原文の裏付けとして通さない
    if is_sidecar_index(relative.name.lower()):
        return fail._replace(reason="付属の索引（.pages.json）は原文ではない")
    try:
        root = src_dir.resolve()
        topic = src_dir.parent.resolve()
        path = (src_dir / relative).resolve()
    except (OSError, RuntimeError, ValueError):
        return fail
    if root == topic or not root.is_relative_to(topic):
        return fail
    if not path.is_relative_to(root) or not path.is_file():
        return fail
    # splitlines() はページ区切り（\f）も改行に数え、grep・sed と行番号がずれる。改行だけで数える
    lines = path.read_text(encoding="utf-8", errors="replace").split("\n")
    return verify_quote_lines(lines, path.suffix, q, context_lines=context_lines, strict_omission=strict_omission)


# ---------------------------------------------------------------------------
# 5. sources/ の本数とハッシュ
# ---------------------------------------------------------------------------

# fetch.py が PDF の隣に置くページ索引。原文ではなく索引のため、本数にもハッシュにも数えない
# （数えると、PDF の索引を追加しただけで「原文が増えた」と見えて、洞察の鮮度の印が誤って立つ）
PAGES_INDEX_SUFFIX = ".pages.json"


def is_sidecar_index(filename: str) -> bool:
    """ファイル名が、原文でなく付属の索引（<名前>.pages.json）か。"""
    return filename.endswith(PAGES_INDEX_SUFFIX)


def _walk_sources(src: Path):
    """sources/ の原文を (相対ディレクトリ, ファイル名, パス) で、決まった順に返す。

    symlink は境界の外へ抜ける経路になるため辿らず、隠しファイルと付属の索引も省く。
    """
    base = Path(os.path.realpath(src))
    for dirpath, dirs, files in os.walk(base, followlinks=False):
        dirs[:] = sorted(
            d for d in dirs
            if not d.startswith(".") and not os.path.islink(os.path.join(dirpath, d))
        )
        cur_dir = Path(dirpath)
        rel_dir = "" if cur_dir == base else cur_dir.relative_to(base).as_posix()
        for fname in sorted(files):
            if fname.startswith(".") or is_sidecar_index(fname):
                continue
            full = cur_dir / fname
            if os.path.islink(full):
                continue
            yield rel_dir, fname, full


def count_sources(src: Path) -> int:
    """原文の本数。sources_snapshot_tuple と同じ走査規則（再帰・隠しファイル除外・symlink 除外・同語幹1本）で数える。"""
    if src.is_symlink() or not src.is_dir():
        return 0
    stems: set[tuple[str, str]] = set()
    for rel_dir, _, full in _walk_sources(src):
        try:
            if stat.S_ISREG(os.lstat(full).st_mode):
                stems.add((rel_dir, full.stem))
        except OSError:
            continue
    return len(stems)


def sources_snapshot_tuple(src: Path) -> tuple[int, str]:
    """sources/ の本数と内容ハッシュ（16桁の16進）を返す。無いフォルダは (0, 空のハッシュ)。"""
    overall = hashlib.sha256()
    if not src.is_dir() or src.is_symlink():
        return 0, overall.hexdigest()[:16]
    stems: set[tuple[str, str]] = set()
    for rel_dir, fname, full in _walk_sources(src):
        rel = f"{rel_dir}/{fname}" if rel_dir else fname
        try:
            st = os.lstat(full)
            if not stat.S_ISREG(st.st_mode):
                continue
            fh = hashlib.sha256()
            # io.FileIO を使うのは、バイナリ読みを encoding 未指定の検査に誤検出させず、チャンクで読むため
            with io.FileIO(full, "rb") as f:
                for chunk in iter(lambda: f.read(65536), b""):
                    fh.update(chunk)
            stems.add((rel_dir, full.stem))
            overall.update(f"{rel}\0{st.st_size}\0{fh.hexdigest()}\n".encode("utf-8"))
        except OSError:
            overall.update(f"{rel}\0err\n".encode("utf-8"))
    return len(stems), overall.hexdigest()[:16]


def sources_snapshot(src: Path | None) -> str:
    """生成時点の sources/ の本数と内容ハッシュを返す（形式: v1:<本数>:<16桁hex>）。無いフォルダや symlink は空文字。
    後日の再調査で原文が増減・差し替えられたトピックを、洞察のページの側から検知するために使う。"""
    if src is None or os.path.islink(src) or not src.is_dir():
        return ""
    count, digest = sources_snapshot_tuple(src)
    return f"v1:{count}:{digest}"


def sources_snapshot_multi(sources_map: dict[str, Path]) -> str:
    """複数トピック横断時のスナップショット（形式: v2:<トピック数>:<総原文数>:<16桁hex>）。
    対象トピックのどれかに原文の追加・変更があれば検知できる。"""
    overall = hashlib.sha256()
    total = 0
    for topic in sorted(sources_map):
        snap = sources_snapshot(sources_map[topic])
        parts = snap.split(":")
        total += int(parts[1]) if len(parts) == 3 and parts[1].isdigit() else 0
        overall.update(f"{topic}\0{snap}\n".encode("utf-8"))
    return f"v2:{len(sources_map)}:{total}:{overall.hexdigest()[:16]}"


# ---------------------------------------------------------------------------
# 6. 文字種を見る読み取りの単位
# ---------------------------------------------------------------------------

# 幅の無い字の最小の組。strip_zero_width_for_id_check は、これに加えて Unicode の Cf 全般も外す
_ZERO_WIDTH = str.maketrans("", "", "\u200b\u200c\u200d\u2060\ufeff")
# Cf ではないが、見えない字として文字のあいだに挟める字。ソフトハイフン・結合文字の接合子・異体字選択子（VS1〜16）
_INVISIBLE_EXTRA = frozenset("\u00ad\u034f") | frozenset(chr(c) for c in range(0xFE00, 0xFE10))


def reading_units(text: str) -> int:
    """読み取りの量を、文字体系に合わせた単位で数える。

    語を空白で区切らない体系（漢字・仮名・ハングル・タイ・ラオ・クメール・ミャンマー）は1字を1単位、
    空白で区切る体系（ラテン・キリル・アラビア・ギリシャ・ヘブライ・デーヴァナーガリーなど）は
    続く文字と数字のまとまりを1語として1単位とする。字数だけで数えると、空白区切りの言語は
    語が見えず、語数だけで数えると和文が 0 になる。文字の種類は Unicode の一般カテゴリで見る。
    """
    units = 0
    in_word = False
    for ch in text:
        cat = unicodedata.category(ch)
        if _is_nonspaced(ch) and cat[0] in "LN":
            units += 1
            in_word = False
        elif cat[0] in "LNM":
            if not in_word:
                units += 1
                in_word = True
        else:
            in_word = False
    return units


def strip_zero_width_for_id_check(text: str) -> str:
    """見えない字（Unicode の Cf 全般・U+00AD・U+034F・U+FE00〜FE0F）を外した写しを返す。

    内部の ID（F-01 など）や数が文中にあるかを調べるときだけ使う。「F\\u200b-01」のように幅の無い字で
    割った書き方が、検査をすり抜けるため。Cf は U+200B〜200F・U+202A〜202E・U+2060〜2064・U+FEFF・
    タグ文字（U+E0000〜）などで、従来の 5 字（U+200B・U+200C・U+200D・U+2060・U+FEFF）を含む。
    保存した原文や抜き書きの文字列は書き換えない。
    """
    text = text.translate(_ZERO_WIDTH)
    if text.isascii():
        return text
    return "".join(c for c in text if c not in _INVISIBLE_EXTRA and unicodedata.category(c) != "Cf")


# ---------------------------------------------------------------------------
# 7. URL 4状態・ID の検査・原子的な書き込み（v4 の W2 以降が共有する）
# ---------------------------------------------------------------------------

# URL の状態は一方向にしか進まない。後ろ2つは Core（取得を実行する側）だけが発行する。
# ワーカーが「保存した」と申告しても、fetch-log.jsonl と実ファイルの裏付けが無ければ採らない
URL_STATES = ("candidate", "opened_unverified", "fetch_attempted", "saved_verified")
WORKER_ALLOWED_URL_STATES = frozenset({"candidate", "opened_unverified"})
CORE_ONLY_URL_STATES = frozenset({"fetch_attempted", "saved_verified"})

# 段階ロードの文書の上限（UTF-8 のバイト数）。tests/test_docs.py が数える。
# 「起動時に読む量」を機械で縛るのは、SKILL.md がバージョンを重ねるたびに肥っていくのを止めるため。
#   skill_md           … 単一入口 SKILL.md 1本
#   gear1_total        … SKILL.md + references/search-routes.md + references/output-formats.md（Gear 1 で読む全部）
#   gear2_add／total   … Gear 2 に上げたとき references/gear2.md が追加する量と、Gear 1 からの累計
#   gear3_add／total   … Gear 3 に上げたとき references/gear3.md が追加する量と、Gear 2 からの累計
#   imogui_skill_md    … 相棒スキル skills/imogui/SKILL.md（Codex 上限と同じ 8,000 B 未満）
DOC_BUDGETS = MappingProxyType({
    "skill_md": 8000,
    "gear1_total": 50 * 1024,
    "gear2_add": 20 * 1024,
    "gear2_total": 75 * 1024,
    "gear3_add": 30 * 1024,
    "gear3_total": 110 * 1024,
    "imogui_skill_md": 8000,
})

# ギアごとの機械ゲートの上限（1 / 4 / 9）。ゲートを追加するときは、既存の1つを廃止して数を保つ。
# frontier.py の GEAR_BUDGETS の max_gates と同じ数で、試験が食い違いを止める
GEAR_GATE_CAPS = MappingProxyType({1: 1, 2: 4, 3: 9})
GEAR_GATES = MappingProxyType({
    1: ("quote_verification",),
    2: ("frontier_selection", "freshness_check", "primary_source_preservation", "saturation_probe"),
    3: ("prediction_seal", "premise_audit", "ledger_article_verify", "rival_three_checks",
        "derived_numeric_grounding", "omission_limits", "nonce_planted_audit", "blind_mcq_test",
        "four_state_closure"),
})

# 先頭は英数字。「.」始まりは隠しファイルや「..」になるため入れない
_SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_WRITE_MODE = 0o644


def validate_safe_id(value: str, *, label: str = "id") -> str:
    """ジョブ ID・試行 ID のように、ファイル名へそのまま使う識別子を検査して返す。

    英数字で始まり、英数字と「._-」だけの 64 字以内に限る。「..」・パスの区切り・NUL・制御文字・
    向きを変える字・幅の無い字は、この形に入らない。末尾の「.」は Windows が黙って外し、
    別の名前と衝突するため断る。違反は ValueError（label を含める）。
    """
    if not isinstance(value, str):
        raise ValueError(f"{label} は文字列で指定する")
    if _SAFE_ID.fullmatch(value) is None or ".." in value or value.endswith("."):
        raise ValueError(f"{label} は英数字で始まる 64 字以内の英数字と . _ - だけにする")
    return value


def fsync_dir(path: Path) -> None:
    """ディレクトリの変更（改名・新規作成）を、できる範囲でディスクへ書き切る。

    ディレクトリを開けない環境（Windows）や fsync を断る環境では、何もせず戻る。
    ファイル本体の fsync は呼び手が済ませている。ここが失敗しても書き込み自体は成功として扱う。
    """
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        fd = os.open(path, flags)
    except (OSError, AttributeError):
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """同じフォルダの一時ファイルへ書き、fsync してから os.replace で置き換える。

    途中で落ちても、読み手は更新前の完全な内容か更新後の完全な内容のどちらかだけを見る。
    書き込みに失敗したら一時ファイルを消す。置き換え先が symlink なら、リンクの先を
    書き換えてしまうため断る（OSError）。
    """
    if path.is_symlink():
        raise OSError(f"symlink には書かない: {path.name}")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.chmod(tmp, _WRITE_MODE)  # mkstemp は 0600 で作るため、他の原文と同じ権限に直す
        except OSError:
            pass
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    fsync_dir(path.parent)


def atomic_write_text(path: Path, text: str, *, newline: str = "\n") -> None:
    """UTF-8 の文字列を atomic_write_bytes で書く。newline は文中の改行を置き換える先。"""
    if newline != "\n":
        text = text.replace("\n", newline)
    atomic_write_bytes(path, text.encode("utf-8"))


def atomic_write_json(path: Path, obj: object, *, indent: int | None = 2) -> None:
    """JSON（末尾に改行 1 つ）を atomic_write_text で書く。NaN・Infinity は JSON に無いため ValueError。"""
    text = json.dumps(obj, ensure_ascii=False, allow_nan=False, indent=indent)
    atomic_write_text(path, text + "\n")


# 排他ロックを待つ長さの上限（秒）。Windows の範囲ロックは待ち続ける呼び出しが無く、短い間隔で取り直す
LOCK_TIMEOUT_SECONDS = 60.0
_LOCK_POLL_SECONDS = 0.05
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)  # Windows には無い。symlink の拒否は事前の lstat で補う


def _open_nofollow(path: Path, flags: int) -> int:
    """symlink を辿らずに開く。POSIX は O_NOFOLLOW（検査と開く間の差し替えも防ぐ）、Windows は事前に lstat で断る。"""
    if not _O_NOFOLLOW and path.is_symlink():
        raise OSError(f"symlink には書かない: {path.name}")
    try:
        return os.open(path, flags | _O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), _WRITE_MODE)
    except OSError as e:
        if _O_NOFOLLOW and e.errno in (getattr(errno, "ELOOP", -1), getattr(errno, "EMLINK", -1)):
            raise OSError(f"symlink には書かない: {path.name}") from e
        raise


@contextlib.contextmanager
def topic_lock(lock_path: Path | str, *, timeout: float = LOCK_TIMEOUT_SECONDS) -> Iterator[None]:
    """専用のロックファイルの排他ロック（POSIX は flock(LOCK_EX)、Windows は msvcrt の 1 バイト）を持つ間だけ yield する。

    同じ調べもの（topic）のフォルダへ、複数のプロセスが同時に読み・追記・置き換えをしても、
    「読んで確認してから追記する」までを 1 つの塊にするために使う。ロックは、守る対象のファイル自身ではなく
    専用のファイルに掛ける（atomic_write の置き換えで、掛けた先の inode が入れ替わるため）。
    ロックファイルは symlink なら断り（OSError）、無ければ作る。内容は読み書きしない。
    プロセスが落ちると OS がロックを外す。timeout 秒待っても取れなければ TimeoutError。
    ロックの範囲は 1 つのファイル記述子で、同じプロセスの中でも、開き直した 2 つ目は待つ（入れ子にしない）。
    """
    fd = _open_nofollow(Path(lock_path), os.O_RDWR | os.O_CREAT)
    try:
        _acquire(fd, timeout)
        try:
            yield
        finally:
            _release(fd)
    finally:
        os.close(fd)


def _acquire(fd: int, timeout: float) -> None:
    if fcntl is not None:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("ロックを取れない（別のプロセスが掴んだまま）") from None
                time.sleep(_LOCK_POLL_SECONDS)
    deadline = time.monotonic() + timeout  # pragma: no cover - Windows だけ
    while True:  # pragma: no cover
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return
        except OSError:
            if time.monotonic() >= deadline:
                raise TimeoutError("ロックを取れない（別のプロセスが掴んだまま）") from None
            time.sleep(_LOCK_POLL_SECONDS)


def _release(fd: int) -> None:
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_UN)
        else:  # pragma: no cover - Windows だけ
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    except OSError:
        pass  # fd を閉じれば OS がロックを外す


def locked_append_jsonl(path: Path | str, record: object, *, lock_path: Path | str | None = None) -> None:
    """JSONL（1 行 1 件）へ、ロックを持ったまま 1 件を追記する。locked_append_jsonl_batch の 1 件版。"""
    locked_append_jsonl_batch(path, [record], lock_path=lock_path)


def locked_append_jsonl_batch(path: Path | str, records: list, *, lock_path: Path | str | None = None) -> None:
    """JSONL（1 行 1 件）へ、1 つのロックの下で records を順に追記する。

    lock_path の既定は同じフォルダの「.<名前>.lock」。path が symlink なら O_NOFOLLOW で断る（OSError）。
    末尾が改行で終わっていない（前の書き込みが途中で落ちた）ときは、先に改行を入れて、新しい行を
    壊れた行へ連結しない。全件を 1 回の write にまとめて書き、fsync まで済ませてから戻る。
    NaN・Infinity は JSON に無いため ValueError（1 件も書かない）。書けなかった OSError は呼び手へ返す
    （黙って捨てず、どう扱うかは呼び手が決める）。
    """
    path = Path(path)
    body = "".join(json.dumps(r, ensure_ascii=False, allow_nan=False) + "\n" for r in records).encode("utf-8")
    if not body:
        return
    lock = Path(lock_path) if lock_path is not None else path.with_name(f".{path.name}.lock")
    with topic_lock(lock):
        fd = _open_nofollow(path, os.O_RDWR | os.O_APPEND | os.O_CREAT)
        try:
            size = os.fstat(fd).st_size
            prefix = b""
            if size:
                os.lseek(fd, size - 1, os.SEEK_SET)
                if os.read(fd, 1) != b"\n":
                    prefix = b"\n"
            view = memoryview(prefix + body)
            while view:
                view = view[os.write(fd, view):]  # O_APPEND のため、位置に関わらず末尾へ書く
            os.fsync(fd)
        finally:
            os.close(fd)


def normalize_url_key(url: str, *, strict: bool = False) -> str:
    """URL を、同じ出典なら同じ文字列になる照合用の鍵にする。normalize_origin に任せる。

    http と https は同じ鍵にそろえる（「https://」で返す）。www.／m.・既定ポート・末尾の「/」・
    フラグメント・追跡用パラメータ・arXiv の abs／pdf／バージョン・DOI の URL は normalize_origin が畳む。
    strict=False（表示や照合の呼び手向け）は、読めない値でも落とさず、前後の空白を外した文字列を返す。
    空・不明は空文字列（鍵なし）。strict=True は、読めない値・http(s)／DOI／arXiv 以外の値を ValueError にする。
    """
    try:
        key = normalize_origin(url)
    except ValueError:
        if strict:
            raise
        return url.strip() if isinstance(url, str) else ""
    if key == UNKNOWN_ORIGIN:
        if strict:
            raise ValueError("URL が空か不明")
        return ""
    if key.startswith("http://"):
        key = "https://" + key[len("http://"):]
    if strict and not key.startswith(("https://", "doi:", "arxiv:")):
        raise ValueError("http(s) の URL・DOI・arXiv のどれでもない")
    return key


# ---------------------------------------------------------------------------
# 8. 学術 DB 検索・出典判定・資格情報マスクの補助（v3.1.0）
# ---------------------------------------------------------------------------

# ログ・台帳・エラー出力へ資格情報がそのまま残るのを防ぐため、
# URL デコード・小文字化後のクエリキーとして秘密扱いする名前を定義する
SECRET_QUERY_KEYS: frozenset[str] = frozenset({
    "api_key",
    "apikey",
    "appid",
    "token",
    "insttoken",
    "access_token",
    "key",
})

# 礼儀パラメータに含まれる連絡先メールは公開ログやレポートに残さないため別に定義する
PRIVACY_QUERY_KEYS: frozenset[str] = frozenset({
    "mailto",
    "email",
})

_USERINFO_RE = re.compile(r"(://)[^/?#\s]+@")
_FALLBACK_QUERY_PARAM_RE = re.compile(r"(?:^|(?<=[?&\s]))([^=&#?\s/]+)=([^&#\s]*)")

# 契約 API の振り分けに使う登録者プレフィックスと出版社識別子の対応表
_DOI_PUBLISHER_PREFIXES: MappingProxyType[str, str] = MappingProxyType({
    "10.1007/": "springer_nature",
    "10.1038/": "springer_nature",
    "10.1186/": "springer_nature",
    "10.1057/": "springer_nature",
    "10.1016/": "elsevier",
    "10.1053/": "elsevier",
    "10.1067/": "elsevier",
    "10.1078/": "elsevier",
    "10.1002/": "wiley",
    "10.1111/": "wiley",
    "10.1046/": "wiley",
    "10.1093/": "oup",
    "10.2307/": "jstor",
    "10.1126/": "aaas",
})

# DOI が無い、または学協会プレフィックス等で決まらないときにホスト名から出版社を補う対応表
_HOST_PUBLISHER_MAP: MappingProxyType[str, str] = MappingProxyType({
    "link.springer.com": "springer_nature",
    "www.nature.com": "springer_nature",
    "nature.com": "springer_nature",
    "api.springernature.com": "springer_nature",
    "biomedcentral.com": "springer_nature",
    "springeropen.com": "springer_nature",
    "www.sciencedirect.com": "elsevier",
    "sciencedirect.com": "elsevier",
    "api.elsevier.com": "elsevier",
    "www.cell.com": "elsevier",
    "cell.com": "elsevier",
    "www.thelancet.com": "elsevier",
    "thelancet.com": "elsevier",
    "onlinelibrary.wiley.com": "wiley",
    "api.wiley.com": "wiley",
    "academic.oup.com": "oup",
    "www.jstor.org": "jstor",
    "jstor.org": "jstor",
    "www.science.org": "aaas",
    "science.org": "aaas",
    "www.jstage.jst.go.jp": "jstage",
    "jstage.jst.go.jp": "jstage",
    "api.jstage.jst.go.jp": "jstage",
    "arxiv.org": "arxiv",
    "export.arxiv.org": "arxiv",
})

# シャドウライブラリは TLD を頻繁に変えるため、ドメイン本体側のラベル集合で捉える
PIRATE_HOST_LABELS: frozenset[str] = frozenset({
    "sci-hub",
    "scihub",
    "libgen",
    "annas-archive",
    "z-library",
    "z-lib",
    "1lib",
    "booksc",
    "b-ok",
    "zlibrary",
    "singlelogin",
})

_PIRATE_NUMBERED_LABEL_RE = re.compile(
    r"^(?:" + "|".join(re.escape(lbl) for lbl in sorted(PIRATE_HOST_LABELS, key=len, reverse=True)) + r")[0-9]+$"
)

PIRATE_DOMAIN_SUFFIXES: frozenset[str] = frozenset({
    "sci-hub.se",
    "sci-hub.st",
    "sci-hub.ru",
    "scihub.ru",
    "libgen.rs",
    "libgen.is",
    "libgen.st",
    "libgen.li",
    "library.lol",
    "annas-archive.org",
    "annas-archive.se",
    "annas-archive.li",
    "z-lib.org",
    "z-library.sk",
    "z-library.se",
    "1lib.sk",
    "booksc.org",
    "b-ok.cc",
    "zlibrary.to",
    "singlelogin.re",
    "singlelogin.se",
})

_PROXY_ACADEMIC_LABELS: frozenset[str] = frozenset({
    "lib",
    "library",
    "univ",
    "university",
    "college",
    "campus",
    "scholar",
})
_IDP_LABEL_RE = re.compile(r"^idp(?:-[a-z0-9-]+|[0-9]+)?$")
_PROXY_PREFIX_LABEL_RE = re.compile(r"^(?:proxy[0-9]*|proxy-[a-z0-9-]+|[a-z0-9-]+-proxy)$")


def _redact_query_string(query: str, *, redact_keys: frozenset[str] = SECRET_QUERY_KEYS) -> str:
    """非秘密パラメータの順序とエンコード表記を保つため、parse_qsl/urlencode を使わず & 区切りで処理する。"""
    if not query:
        return query
    redacted: list[str] = []
    for item in query.split("&"):
        raw_key, sep, _ = item.partition("=")
        if sep and urllib.parse.unquote(raw_key).lower() in redact_keys:
            redacted.append(f"{raw_key}=[REDACTED]")
        else:
            redacted.append(item)
    return "&".join(redacted)


def _redact_fallback_params(text: str, *, redact_keys: frozenset[str] = SECRET_QUERY_KEYS) -> str:
    """urlsplit が失敗した文字列や裸のクエリ形式文字列から秘密情報だけを伏せる。"""
    def replace(match: re.Match[str]) -> str:
        raw_key = match.group(1)
        if urllib.parse.unquote(raw_key).lower() in redact_keys:
            return f"{raw_key}=[REDACTED]"
        return match.group(0)

    return _FALLBACK_QUERY_PARAM_RE.sub(replace, _USERINFO_RE.sub(r"\1", text))


def redact_secret_url(url: str, *, include_privacy: bool = False) -> str:
    """URL 内の秘密クエリパラメータ値を [REDACTED] に置換し、authority の userinfo を除去する。

    API キー等を保持した URL をログ・台帳・エラーメッセージに安全に出力するために使う。
    include_privacy=True の場合は mailto/email 等の連絡先クエリも伏せる。
    空文字や不正な URL が渡されても例外で落とさず、可能な範囲でマスクした文字列を返す。
    """
    if not isinstance(url, str) or not url:
        return ""
    redact_keys = (SECRET_QUERY_KEYS | PRIVACY_QUERY_KEYS) if include_privacy else SECRET_QUERY_KEYS
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return _redact_fallback_params(url, redact_keys=redact_keys)

    netloc = parts.netloc
    if "@" in netloc:
        netloc = netloc.rpartition("@")[2]

    if parts.query:
        query = _redact_query_string(parts.query, redact_keys=redact_keys)
        return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))

    if "?" in url or parts.scheme or netloc:
        if netloc != parts.netloc:
            return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, "", parts.fragment))
        return url

    # スキーム・authority・? が無い裸のクエリ形式（例: "api_key=secret&q=1"）を補う
    return _redact_fallback_params(url, redact_keys=redact_keys)


_HOST_LIKE_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9-])(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,63}(?![A-Za-z0-9-]|\.[A-Za-z0-9-])"
)


def _redact_proxy_hosts_in_fragment(
    text: str,
    institution_profile: dict[str, object] | None = None,
) -> str:
    """文字列断片中の機関固有非公開ホストおよび汎用プロキシホスト名をマスクする。"""
    if not text:
        return text
    out = redact_private_hosts_in_text(text, institution_profile=institution_profile)

    def _mask_token(m: re.Match[str]) -> str:
        tok = m.group(0)
        if is_proxy_host(tok, institution_profile=institution_profile):
            return "[REDACTED_PROXY_HOST]"
        return tok

    return _HOST_LIKE_TOKEN_RE.sub(_mask_token, out)


def _text_has_private_or_proxy_url(
    text: str,
    institution_profile: dict[str, object] | None = None,
) -> bool:
    """文字列または公開 URL の path/query/fragment に非公開・プロキシ URL/ホストが含まれるかを判定する。"""
    if not text:
        return False
    # 完全な URL が渡された場合は path / query / fragment も個別に分離して埋め込みプロキシを検出する。
    if "://" in text or text.startswith("//"):
        try:
            parts = urllib.parse.urlsplit(text)
        except ValueError:
            parts = None
        if parts is not None and (parts.scheme or parts.netloc):
            if parts.hostname and is_proxy_host(parts.hostname, institution_profile=institution_profile):
                return True
            for sub in (parts.path, parts.query, parts.fragment):
                if sub and _text_has_private_or_proxy_url(sub, institution_profile=institution_profile):
                    return True
    unq1 = urllib.parse.unquote(text)
    unq2 = urllib.parse.unquote(unq1)
    variants: list[str] = []
    for cand in (text, unq1, unq2):
        if cand and cand not in variants:
            variants.append(cand)
    for candidate in variants:
        if _redact_proxy_hosts_in_fragment(candidate, institution_profile=institution_profile) != candidate:
            return True
        for m in re.finditer(r"https?://[^\s\"'<>&#?]+", candidate, re.IGNORECASE):
            if is_proxy_host(m.group(0), institution_profile=institution_profile):
                return True
    return False


def redact_logged_url(
    url: str,
    *,
    institution_profile: dict[str, object] | None = None,
) -> str:
    """ログ・台帳・公開成果物へ残す URL から秘密鍵・連絡先・機関非公開プロキシホストを伏せる。"""
    if not isinstance(url, str) or not url:
        return ""
    if is_proxy_host(url, institution_profile=institution_profile):
        return "[REDACTED_PROXY_URL]"
    out = redact_secret_url(url, include_privacy=True)
    try:
        parts = urllib.parse.urlsplit(out)
    except ValueError:
        return _redact_proxy_hosts_in_fragment(out, institution_profile=institution_profile)
    query = parts.query
    if query:
        q_items: list[str] = []
        for item in query.split("&"):
            raw_key, sep, raw_val = item.partition("=")
            key_has_priv = _text_has_private_or_proxy_url(raw_key, institution_profile=institution_profile)
            if sep:
                val_has_priv = _text_has_private_or_proxy_url(raw_val, institution_profile=institution_profile)
                if key_has_priv and val_has_priv:
                    q_items.append("[REDACTED]=[REDACTED]")
                elif key_has_priv:
                    q_items.append(f"[REDACTED]={raw_val}")
                elif val_has_priv:
                    q_items.append(f"{raw_key}=[REDACTED]")
                else:
                    q_items.append(item)
            elif key_has_priv:
                q_items.append("[REDACTED]")
            else:
                q_items.append(item)
        query = "&".join(q_items)
    path = parts.path
    if path and _text_has_private_or_proxy_url(path, institution_profile=institution_profile):
        segs: list[str] = []
        for seg in path.split("/"):
            if seg and _text_has_private_or_proxy_url(seg, institution_profile=institution_profile):
                unq_seg = urllib.parse.unquote(urllib.parse.unquote(seg))
                masked_seg = _redact_proxy_hosts_in_fragment(unq_seg, institution_profile=institution_profile)
                if _text_has_private_or_proxy_url(masked_seg, institution_profile=institution_profile):
                    segs.append("[REDACTED_PROXY_HOST]")
                else:
                    segs.append(urllib.parse.quote(masked_seg, safe=":@!$&'()*+,;=-._~[]"))
            else:
                segs.append(seg)
        path = "/".join(segs)
    frag = parts.fragment
    if frag and _text_has_private_or_proxy_url(frag, institution_profile=institution_profile):
        frag = "[REDACTED]"
    out = urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, query, frag))
    return _redact_proxy_hosts_in_fragment(out, institution_profile=institution_profile)


def redact_private_hosts_in_text(
    text: str,
    institution_profile: dict[str, object] | None = None,
) -> str:
    """文字列中の機関固有非公開ホストおよびそのサブドメインをマスクする。"""
    if not text or institution_profile is None:
        return text
    priv = institution_private_hosts(institution_profile)
    if not priv:
        return text
    out = text
    for host in sorted(priv, key=len, reverse=True):
        pat = re.compile(
            r"(?<![A-Za-z0-9-])(?:[A-Za-z0-9-]+\.)*"
            + re.escape(host)
            + r"(?![A-Za-z0-9-]|\.[A-Za-z0-9-])",
            re.IGNORECASE,
        )
        out = pat.sub("[REDACTED_PROXY_HOST]", out)
    return out


def sanitize_work_key(
    raw_key: object,
    doi: str | None = None,
    *,
    institution_profile: dict[str, object] | None = None,
) -> str:
    """work_key にプロキシ/機関固有ホストが含まれる場合、DOI キーまたはハッシュ化キーへ浄化する。"""
    wk = str(raw_key or "").strip()
    if not wk:
        return doi_key(doi) if doi else ""
    stripped = wk
    for prefix in ("url:", "saved:", "proxy:"):
        if stripped.lower().startswith(prefix):
            stripped = stripped[len(prefix):].strip()
            break
    has_private = (
        is_proxy_host(wk, institution_profile=institution_profile)
        or (bool(stripped) and is_proxy_host(stripped, institution_profile=institution_profile))
        or redact_private_hosts_in_text(wk, institution_profile=institution_profile) != wk
    )
    if not has_private:
        return wk
    if doi:
        return doi_key(doi)
    digest = hashlib.sha256(wk.encode("utf-8")).hexdigest()[:12]
    return f"url:redacted-{digest}"


def _iter_domain_suffixes(host: str) -> Iterator[str]:
    """evil-nature.com 等の部分一致誤認を避けるため、ラベル境界ごとの接尾辞を長い順に返す。"""
    candidate = host
    while candidate:
        yield candidate
        _, dot, candidate = candidate.partition(".")
        if not dot:
            break


def publisher_hint(doi: str | None, url: str | None = None) -> str | None:
    """正規化 DOI プレフィックスと URL ホスト名から出版社識別子を返す純関数。

    DOI で一意に決まらない場合は URL のホスト名（小文字化・末尾ドット除去）で補う。
    該当しない場合や不正入力は None を返す。
    """
    if isinstance(doi, str):
        stripped_doi = doi.strip()
        if stripped_doi:
            if (
                stripped_doi.lower().startswith("arxiv:")
                and len(stripped_doi) > 6
                and not _ORIGIN_UNSAFE.search(stripped_doi)
                and not _URL_FORBIDDEN.search(stripped_doi)
            ):
                return "arxiv"
            try:
                key = doi_key(stripped_doi)
            except ValueError:
                key = ""
            if key.startswith("arxiv:"):
                return "arxiv"
            if key.startswith("doi:"):
                prefix = key[4:].partition("/")[0] + "/"
                pub = _DOI_PUBLISHER_PREFIXES.get(prefix)
                if pub is not None:
                    return pub

    if isinstance(url, str):
        stripped_url = url.strip()
        if stripped_url and not _ORIGIN_UNSAFE.search(stripped_url):
            try:
                parts = urllib.parse.urlsplit(stripped_url)
                host = parts.hostname
            except ValueError:
                return None
            if host and parts.scheme.lower() in {"http", "https", ""}:
                normalized_host = host.lower().rstrip(".")
                for suffix in _iter_domain_suffixes(normalized_host):
                    pub = _HOST_PUBLISHER_MAP.get(suffix)
                    if pub is not None:
                        return pub
    return None


def _extract_candidate_host(url_or_host: str) -> str | None:
    """URL またはホスト名単体から ASCII・小文字・末尾ドット除去済みのホスト名を抽出する。"""
    if not isinstance(url_or_host, str):
        return None
    s = url_or_host.strip()
    if not s or any(ord(c) < 0x20 or ord(c) == 0x7F for c in s):
        return None
    if "://" not in s and not s.startswith("//"):
        head = _SCHEME_HEAD.fullmatch(s)
        if head is not None and head.group(1).lower() in _DANGEROUS_SCHEMES:
            return None
        candidate = f"//{s}"
    else:
        candidate = s
    try:
        parts = urllib.parse.urlsplit(candidate)
        host = parts.hostname
        if parts.port is not None and parts.port > 65535:
            return None
        if not _PORT_TEXT.fullmatch(parts.netloc.rpartition("@")[2]):
            return None
    except ValueError:
        return None
    if not host:
        return None
    try:
        ascii_name = ascii_host(host)
    except ValueError:
        return None
    return ascii_name.lower().rstrip(".")


def is_pirate_host(url_or_host: str) -> bool:
    """海賊版・シャドウライブラリ系ドメインかをラベル境界で判定する純関数。

    URL とホスト名単体の双方を受け付け、空文字・不正文字列・IP リテラルは False を返す。
    """
    host = _extract_candidate_host(url_or_host)
    if not host:
        return False
    # IP アドレス直接指定はシャドウライブラリのドメイン判定対象外とする
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        pass
    labels = host.split(".")
    if len(labels) < 2:
        return False
    if any(
        label in PIRATE_HOST_LABELS or _PIRATE_NUMBERED_LABEL_RE.fullmatch(label) is not None
        for label in labels[:-1]
    ):
        return True
    return any(suffix in PIRATE_DOMAIN_SUFFIXES for suffix in _iter_domain_suffixes(host))


def _is_academic_proxy_domain(labels: list[str]) -> bool:
    if labels[-1] == "edu":
        return True
    if len(labels) >= 3 and labels[-2] in ("ac", "edu") and len(labels[-1]) == 2:
        return True
    return any(lbl in _PROXY_ACADEMIC_LABELS for lbl in labels[:-1])


def institution_private_hosts(
    institution_profile: dict[str, object] | None,
) -> frozenset[str]:
    """機関プロファイル固有の非公開ホスト集合を返す（公開出版社ホストは除外）。"""
    if not isinstance(institution_profile, dict):
        return frozenset()
    urls: list[str] = []
    proxy_tpl = institution_profile.get("proxy_template")
    if isinstance(proxy_tpl, str) and proxy_tpl.strip():
        probe = proxy_tpl.strip().replace(
            "{url_encoded}", "https%3A%2F%2Fdoi.org%2F10.1000%2Ftest"
        ).replace("{url}", "https://doi.org/10.1000/test")
        urls.append(probe)
    for key in ("databases", "custom_databases"):
        entries = institution_profile.get(key)
        if isinstance(entries, list):
            for entry in entries:
                if isinstance(entry, dict) and isinstance(entry.get("entry_url"), str):
                    urls.append(entry["entry_url"])
    overrides = institution_profile.get("entry_url_overrides")
    if isinstance(overrides, dict):
        for val in overrides.values():
            if isinstance(val, str):
                urls.append(val)

    private: set[str] = set()
    for raw in urls:
        host = _extract_candidate_host(raw)
        if not host or host in ("doi.org", "dx.doi.org"):
            continue
        # プロキシ書き換えホスト（例: academic-oup-com.gate.my-org.org）は公開ホスト扱いせず秘匿対象に残す。
        if _find_direct_platform_by_host(host) is not None:
            continue
        private.add(host)
    return frozenset(private)


def is_proxy_host(
    url_or_host: str,
    institution_profile: dict[str, object] | None = None,
) -> bool:
    """機関プロキシ・認証基盤（EZproxy・OpenAthens・Shibboleth/学認等）や機関固有入口ホストかを判定する純関数。

    公開成果物への所属機関ドメイン漏洩を防ぐために使う。正当な出版社ホストは False を返す。
    """
    host = _extract_candidate_host(url_or_host)
    if not host:
        return False
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        pass
    if institution_profile is not None:
        priv = institution_private_hosts(institution_profile)
        if host in priv or any(suf in priv for suf in _iter_domain_suffixes(host)):
            return True
    labels = host.split(".")
    if len(labels) < 2:
        return False
    if any(suffix in ("openathens.net", "idm.oclc.org") for suffix in _iter_domain_suffixes(host)):
        return True
    sub_labels = labels[:-1]
    for label in sub_labels:
        if (
            label in ("ezproxy", "ezp", "openathens", "shibboleth", "gakunin", "libproxy")
            or label.startswith(("ezproxy", "ezp-", "libproxy", "openathens-", "shibboleth-", "gakunin-"))
            or label.endswith(("-ezproxy", "-ezp", "-libproxy", "-openathens", "-shibboleth", "-gakunin"))
            or re.fullmatch(r"ezp[0-9]+(?:-[a-z0-9-]+)?|[a-z0-9-]+-ezp[0-9]+", label) is not None
            or _IDP_LABEL_RE.fullmatch(label) is not None
        ):
            return True
    if any(_PROXY_PREFIX_LABEL_RE.fullmatch(label) is not None for label in sub_labels):
        return _is_academic_proxy_domain(labels)
    return False

# ---------------------------------------------------------------------------
# 9. 大学図書館 DB・出版社プラットフォーム表と取得ルート計画
# ---------------------------------------------------------------------------
# scholar.py（catalog / search-url）・biblio.py（route / queue）・access.py
# （取得時の分類強制）が共有する。計画生成は通信せず、認証情報にも触れない。
# 実際の取得は fetch.py（無料 OA）／access.py（本人オプトイン済みの公式 TDM・
# 機関ログイン済み専用ブラウザ）／ingest.py（手動保存の取り込み）が受け持つ。
# カタログ実データは references/db-catalog.json（426 件）と
# references/publisher-routes.json（34 系統）に置く。

ROUTE_SCHEMA_VERSION = 1
ROUTE_PAYWALL_QUEUE_FILE = "paywall-queue.json"
ROUTE_INBOX_DIR_NAME = "inbox"

ROUTE_OA = "oa_fetch"
ROUTE_TDM = "publisher_tdm"
ROUTE_INST = "institutional_browser"
ROUTE_MANUAL = "manual_inbox"
ROUTE_UNSUPPORTED = "unsupported"
ROUTE_TYPES = (ROUTE_OA, ROUTE_TDM, ROUTE_INST, ROUTE_MANUAL, ROUTE_UNSUPPORTED)

ROUTE_EXIT_OK = 0
ROUTE_EXIT_USAGE = 2
ROUTE_EXIT_UNSUPPORTED = 3

# 双方向制御文字・ゼロ幅文字など。入力に混じっていたら計画を作らず拒否する。
_UNSAFE_TEXT = re.compile(
    "[\x00-\x1f\x7f"
    "\u200b-\u200f\u2028\u2029\u202a-\u202e\u2066-\u2069\ufeff]"
)
_DOI_RE = re.compile(r"^10\.\d{4,9}/[^\s\"'<>]+$")
# シャドウライブラリ系ラベル。URL に含まれていたら経路を作らない。
_PIRATE_LABELS = frozenset({
    "sci-hub", "scihub", "libgen", "annas-archive", "z-library", "z-lib",
    "1lib", "booksc", "b-ok", "zlibrary", "singlelogin",
})

BOUNDARIES = [
    "ルート計画（biblio.py route / scholar.py catalog）は通信しない。取得は fetch.py / access.py / ingest.py が行う。",
    "ペイウォール回避・海賊版サイト・CAPTCHA 回避は使わない。",
    "認証情報（パスワード・MFA・Cookie）は扱わない。SSO ログインはユーザー本人が行う。",
    "契約 DB の一括スクレイピング・系統的ダウンロードはしない。1 件ずつ、契約範囲で取得する。",
    "機関経路は access.py のオプトイン（init-config --i-accept-terms と login、どちらもユーザー専用操作）が前提。",
    "公式 TDM は access.py 対応の出版社（Elsevier / Springer Nature / Wiley、およびそのインプリントである Cell Press / Nature）のみ、既存の環境変数経由。",
    "manual-only のプラットフォームでは自動取得経路を作らない。OA 版の取得と、ユーザーの手動保存のみ。",
    "保存した原文は再配布しない。",
]


class Platform(NamedTuple):
    """プラットフォーム 1 件の静的カタログ行。"""

    id: str
    name: str
    kind: str  # publisher | aggregator | index | open_db | domestic_db | portal
    primary_route: str
    aliases: tuple[str, ...] = ()
    hosts: tuple[str, ...] = ()
    doi_prefixes: tuple[str, ...] = ()
    home_url: str | None = None
    # {q} に URL エンコード済み検索語が入る。None は安定した検索ディープリンク無し。
    search_url_template: str | None = None
    # {doi} 等の識別子プレースホルダを含む本文・PDF URL の一般形。
    # manual-only 系統では pdf_url_template を持たない（自動取得経路を作らない）。
    article_url_template: str | None = None
    pdf_url_template: str | None = None
    # テンプレートの検証状態: verified_official / verified_observed / unverified。
    template_verification: str = "unverified"
    tdm_env: tuple[str, ...] = ()
    optional_env: tuple[str, ...] = ()
    manual_only: bool = False
    warnings: tuple[str, ...] = ()
    notes: str = ""


def _p(**kw: object) -> Platform:
    return Platform(**kw)  # type: ignore[arg-type]


PLATFORMS: tuple[Platform, ...] = (
    _p(
        id="elsevier_sciencedirect", name="Elsevier / ScienceDirect", kind="publisher",
        primary_route=ROUTE_TDM,
        aliases=("elsevier", "sciencedirect", "science direct", "lancet"),
        hosts=("sciencedirect.com", "thelancet.com", "api.elsevier.com"),
        doi_prefixes=("10.1016/", "10.1053/", "10.1067/", "10.1078/"),
        home_url="https://www.sciencedirect.com/",
        search_url_template="https://www.sciencedirect.com/search?qs={q}",
        tdm_env=("IMOZURU_ELSEVIER_API_KEY",),
        optional_env=("IMOZURU_ELSEVIER_INSTTOKEN",),
        notes="公式 TDM API は access.py 対応。OA 版があれば fetch.py を先に試す。",
    ),
    _p(
        id="springer_nature", name="Springer Nature / SpringerLink", kind="publisher",
        primary_route=ROUTE_TDM,
        aliases=("springer", "springerlink", "springer nature", "biomed central", "bmc"),
        hosts=("link.springer.com", "biomedcentral.com", "springeropen.com",
               "api.springernature.com"),
        doi_prefixes=("10.1007/", "10.1186/", "10.1057/", "10.1023/"),
        home_url="https://link.springer.com/",
        search_url_template="https://link.springer.com/search?query={q}",
        tdm_env=("IMOZURU_SPRINGER_TDM_API_KEY",),
        optional_env=("IMOZURU_SPRINGER_OA_API_KEY",),
        notes="公式 TDM API は access.py 対応。OA 誌は fetch.py で直接取れることが多い。",
    ),
    _p(
        id="wiley", name="Wiley Online Library", kind="publisher",
        primary_route=ROUTE_TDM,
        aliases=("wiley", "wiley online library", "onlinelibrary"),
        hosts=("onlinelibrary.wiley.com", "api.wiley.com"),
        doi_prefixes=("10.1002/", "10.1111/", "10.1046/"),
        home_url="https://onlinelibrary.wiley.com/",
        search_url_template="https://onlinelibrary.wiley.com/action/doSearch?AllField={q}",
        tdm_env=("IMOZURU_WILEY_TDM_TOKEN",),
        notes="公式 TDM API は access.py 対応（10 秒間隔レートを access.py が守る）。",
    ),
    _p(
        id="taylor_francis", name="Taylor & Francis Online", kind="publisher",
        primary_route=ROUTE_MANUAL,
        manual_only=True,
        aliases=("taylor & francis", "taylor and francis", "tandfonline", "routledge", "crc press"),
        hosts=("tandfonline.com",),
        doi_prefixes=("10.1080/", "10.4324/"),
        home_url="https://www.tandfonline.com/",
        search_url_template="https://www.tandfonline.com/action/doSearch?AllField={q}",
        notes="manual-only。自動取得経路は作らず、OA 版の取得と手動保存のみ。",
    ),
    _p(
        id="sage", name="SAGE Journals", kind="publisher",
        primary_route=ROUTE_INST,
        aliases=("sage", "sage journals", "sagepub"),
        hosts=("journals.sagepub.com", "sagepub.com"),
        doi_prefixes=("10.1177/", "10.4135/"),
        home_url="https://journals.sagepub.com/",
        search_url_template="https://journals.sagepub.com/action/doSearch?AllField={q}",
        notes="自動取得は Crossref 経由 TDM（非商用・適法アクセス分のみ）の条件付き経路のみで、"
              "access.py の TDM 対象外。機関ログイン済み専用ブラウザか手動 inbox が既定。",
        warnings=("SAGE 本文の AI 利用（生成 AI / RAG / LLM 学習を含む）は、適法アクセスに加えて"
                  "SAGE のライセンスが別途必要とされる。LLM ワークフローへ入れる前に確認すること。",),
    ),
    _p(
        id="oxford_academic", name="Oxford Academic (OUP)", kind="publisher",
        primary_route=ROUTE_MANUAL,
        manual_only=True,
        aliases=("oxford academic", "oup", "oxford university press", "academic.oup.com"),
        hosts=("academic.oup.com",),
        doi_prefixes=("10.1093/",),
        home_url="https://academic.oup.com/",
        search_url_template="https://academic.oup.com/journals/search-results?q={q}",
        warnings=("Oxford Academic 本文の TDM / AI 利用（生成 AI / RAG / LLM 学習を含む）は"
                  "権利留保されており、明示許可なしに LLM ワークフローへ入れないこと。",),
        notes="manual-only。自動取得経路は作らず、OA 版の取得と手動保存のみ。",
    ),
    _p(
        id="cambridge_core", name="Cambridge Core", kind="publisher",
        primary_route=ROUTE_MANUAL,
        manual_only=True,
        aliases=("cambridge core", "cambridge university press", "cup"),
        hosts=("cambridge.org",),
        doi_prefixes=("10.1017/",),
        home_url="https://www.cambridge.org/core/",
        search_url_template="https://www.cambridge.org/core/search?q={q}",
        notes="manual-only。自動取得経路は作らず、OA 版の取得と手動保存のみ。",
    ),
    _p(
        id="ieee_xplore", name="IEEE Xplore", kind="publisher",
        primary_route=ROUTE_INST,
        aliases=("ieee", "ieee xplore", "ieeexplore"),
        hosts=("ieeexplore.ieee.org",),
        doi_prefixes=("10.1109/",),
        home_url="https://ieeexplore.ieee.org/",
        search_url_template="https://ieeexplore.ieee.org/search/searchresult.jsp?queryText={q}",
        optional_env=("IEEE_XPLORE_API_KEY",),
        warnings=("IEEE Xplore 公式 API で取れる全文は OA 分のみ。非 OA 全文は別途承認・契約が要る。",),
        notes="公式 API は書誌・要旨と OA 全文のみ。非 OA 全文は標準 API に無く、"
              "TDM は別途承認・契約が必要。access.py の TDM 対象外。"
              "著者版が機関リポジトリにある場合は OA 経路を優先。",
    ),
    _p(
        id="acm_dl", name="ACM Digital Library", kind="publisher",
        primary_route=ROUTE_INST,
        aliases=("acm", "acm digital library", "acm dl", "dl.acm.org"),
        hosts=("dl.acm.org",),
        doi_prefixes=("10.1145/",),
        home_url="https://dl.acm.org/",
        search_url_template="https://dl.acm.org/action/doSearch?AllField={q}",
        notes="公開APIなし。機関SSOログイン済み専用ブラウザ（access.py、本人オプトイン）で取得する。",
    ),
    _p(
        id="jstor", name="JSTOR", kind="aggregator",
        primary_route=ROUTE_INST,
        aliases=("jstor",),
        hosts=("jstor.org",),
        doi_prefixes=("10.2307/",),
        home_url="https://www.jstor.org/",
        search_url_template="https://www.jstor.org/action/doBasicSearch?Query={q}",
        notes="一括ダウンロードは規約上不可。TDM はデータセット申請方式（別途審査）で、"
              "通常取得は 1 件ずつ機関経路か手動 inbox。",
    ),
    _p(
        id="ebscohost", name="EBSCOhost", kind="aggregator",
        primary_route=ROUTE_INST,
        aliases=("ebsco", "ebscohost", "academic search", "business source", "cinahl",
                 "psycinfo", "eric", "medline complete", "econlit"),
        hosts=("search.ebscohost.com", "ebscohost.com", "research.ebsco.com"),
        home_url="https://search.ebscohost.com/",
        search_url_template=(
            "https://search.ebscohost.com/login.aspx?direct=true"
            "&bquery={q}&type=1&searchMode=Standard&site=ehost-live"
        ),
        notes="集約 DB。公式 API は検索・書誌・リンク解決のみで、全文一括取得は不可。"
              "検索 URL はユーザーのブラウザ用。scholar.py 自身は開かない。"
              "見つけた論文の DOI が分かれば route で出版社経路へ回し直す。",
    ),
    _p(
        id="proquest", name="ProQuest", kind="aggregator",
        primary_route=ROUTE_INST,
        aliases=("proquest", "abi/inform", "pqdt", "proquest dissertations"),
        hosts=("proquest.com", "search.proquest.com"),
        home_url="https://www.proquest.com/",
        search_url_template="https://www.proquest.com/results?query={q}",
        notes="集約 DB。通常製品の TDM は禁止で、公式経路は別契約の TDM Studio（分析は内部完結、"
              "全文コーパスの書き出し不可）。検索 URL はユーザーのブラウザ用。学位論文は著者公開版も探す。",
    ),
    _p(
        id="gale", name="Gale", kind="aggregator",
        primary_route=ROUTE_MANUAL,
        manual_only=True,
        aliases=("gale", "gale onefile", "gale academic", "infotrac"),
        hosts=("go.gale.com", "gale.com"),
        home_url="https://www.gale.com/",
        search_url_template=None,
        notes="manual-only。公式 TDM はプラットフォーム内分析（Digital Scholar Lab）で、"
              "全文一括ダウンロード API は無い。安定した検索ディープリンクも無いため、"
              "大学図書館データベース一覧から入って手で検索する。",
    ),
    _p(
        id="web_of_science", name="Web of Science", kind="index",
        primary_route=ROUTE_INST,
        aliases=("web of science", "wos", "clarivate", "science citation index"),
        hosts=("webofscience.com",),
        home_url="https://www.webofscience.com/",
        search_url_template=None,
        notes="索引 DB。本文は持たない。DOI を特定して route で出版社経路へ回す。"
              "一括エクスポートは契約条件の範囲でのみ、ここでは行わない。",
    ),
    _p(
        id="scopus", name="Scopus", kind="index",
        primary_route=ROUTE_INST,
        aliases=("scopus",),
        hosts=("scopus.com",),
        home_url="https://www.scopus.com/",
        search_url_template=None,
        notes="索引 DB。本文は持たない。DOI を特定して route で出版社経路へ回す。",
    ),
    _p(
        id="pubmed_pmc", name="PubMed / PMC", kind="open_db",
        primary_route=ROUTE_OA,
        aliases=("pubmed", "pmc", "pubmed central", "medline", "ncbi"),
        hosts=("pubmed.ncbi.nlm.nih.gov", "pmc.ncbi.nlm.nih.gov", "ncbi.nlm.nih.gov"),
        home_url="https://pubmed.ncbi.nlm.nih.gov/",
        search_url_template="https://pubmed.ncbi.nlm.nih.gov/?term={q}",
        optional_env=("IMOZURU_NCBI_API_KEY",),
        notes="PubMed は書誌・要旨、PMC に全文があれば fetch.py（Europe PMC 経由）で取得。"
              "横断検索は scholar.py --db pubmed。",
    ),
    _p(
        id="cinii", name="CiNii Research / CiNii Books", kind="open_db",
        primary_route=ROUTE_OA,
        aliases=("cinii", "cinii research", "cinii books", "cinii articles"),
        hosts=("cir.nii.ac.jp", "ci.nii.ac.jp", "nii.ac.jp"),
        home_url="https://cir.nii.ac.jp/",
        search_url_template="https://cir.nii.ac.jp/all?q={q}",
        optional_env=("IMOZURU_CINII_APPID",),
        notes="書誌中心。本文リンク先（機関リポジトリ等）が OA なら fetch.py。"
              "横断検索は scholar.py --db cinii（appid 未設定時はスキップ）。",
    ),
    _p(
        id="jstage", name="J-STAGE", kind="open_db",
        primary_route=ROUTE_OA,
        aliases=("j-stage", "jstage", "j stage"),
        hosts=("jstage.jst.go.jp",),
        home_url="https://www.jstage.jst.go.jp/",
        search_url_template=(
            "https://www.jstage.jst.go.jp/result/global/-char/ja?globalSearchKey={q}"
        ),
        notes="多くは OA で fetch.py 直接取得可。有料誌は機関経路か手動 inbox へ落とす。"
              "横断検索は scholar.py --db jstage。",
    ),
    _p(
        id="nikkei_telecon", name="日経テレコン", kind="domestic_db",
        primary_route=ROUTE_MANUAL,
        manual_only=True,
        aliases=("日経テレコン", "nikkei telecon", "日経テレコン21"),
        hosts=("t21.nikkei.co.jp", "telecom21.nikkei.co.jp"),
        home_url="https://t21.nikkei.co.jp/",
        search_url_template=None,
        notes="国内契約 DB（manual-only）。自動取得はしない。規約上、電子保存が制限される場合が"
              "あるため、印刷・引用の範囲を確認し、許される場合のみ手で保存して inbox へ。",
    ),
    _p(
        id="asahi_cross_search", name="朝日新聞クロスサーチ", kind="domestic_db",
        primary_route=ROUTE_MANUAL,
        manual_only=True,
        aliases=("朝日新聞クロスサーチ", "クロスサーチ", "聞蔵", "asahi cross search"),
        hosts=("xsearch.asahi.com", "database.asahi.com"),
        home_url="https://xsearch.asahi.com/",
        search_url_template=None,
        notes="国内契約 DB（manual-only）。自動取得はしない。電子複製や生成 AI への利用が"
              "規約で禁止される場合があるため、印刷・引用の範囲を確認すること。",
    ),
    _p(
        id="ichushi", name="医中誌Web", kind="domestic_db",
        primary_route=ROUTE_MANUAL,
        manual_only=True,
        aliases=("医中誌", "医中誌web", "ichushi"),
        hosts=("search.jamas.or.jp", "jamas.or.jp"),
        home_url="https://search.jamas.or.jp/",
        search_url_template=None,
        notes="国内契約 DB。書誌から DOI・J-STAGE 等の本文経路へ回すのが基本。",
    ),
    _p(
        id="jdream", name="JDreamIII", kind="domestic_db",
        primary_route=ROUTE_MANUAL,
        manual_only=True,
        aliases=("jdream", "jdreamiii", "jdream3"),
        hosts=("jdream3.com",),
        home_url="https://jdream3.com/",
        search_url_template=None,
        notes="国内契約 DB。自動取得はしない。書誌から本文経路へ回す。",
    ),

    _p(
        id="nature", name="Nature / Nature Portfolio", kind="publisher",
        primary_route=ROUTE_TDM,
        aliases=("nature", "nature portfolio", "nature.com"),
        hosts=("nature.com",),
        doi_prefixes=("10.1038/",),
        home_url="https://www.nature.com/",
        search_url_template="https://www.nature.com/search?q={q}",
        tdm_env=("IMOZURU_SPRINGER_TDM_API_KEY",),
        optional_env=("IMOZURU_SPRINGER_OA_API_KEY",),
        notes="Springer Nature のインプリント。公式 API は Springer Nature の OA / Full Text API 経由で、"
              "access.py の springer 経路を使う。OA 記事は fetch.py を先に試す。",
    ),
    _p(
        id="cell_press", name="Cell Press", kind="publisher",
        primary_route=ROUTE_TDM,
        aliases=("cell press", "cell", "cell.com"),
        hosts=("cell.com",),
        doi_prefixes=(),
        home_url="https://www.cell.com/",
        search_url_template="https://www.cell.com/search?q={q}",
        tdm_env=("IMOZURU_ELSEVIER_API_KEY",),
        optional_env=("IMOZURU_ELSEVIER_INSTTOKEN",),
        notes="Elsevier のインプリント。公式 TDM は Elsevier Article Retrieval API 経由で、"
              "access.py の elsevier 経路を使う（DOI 接頭辞は ScienceDirect と共通のためホストで判定）。",
    ),
    _p(
        id="acs", name="ACS Publications", kind="publisher",
        primary_route=ROUTE_MANUAL, manual_only=True,
        aliases=("acs", "acs publications", "american chemical society"),
        hosts=("pubs.acs.org",),
        doi_prefixes=("10.1021/",),
        home_url="https://pubs.acs.org/",
        search_url_template="https://pubs.acs.org/action/doSearch?AllField={q}",
        notes="manual-only。自己申込型の公開 API は無く、TDM は別契約。OA 版の取得と手動保存のみ。",
    ),
    _p(
        id="rsc", name="RSC (Royal Society of Chemistry)", kind="publisher",
        primary_route=ROUTE_INST,
        aliases=("rsc", "royal society of chemistry"),
        hosts=("pubs.rsc.org", "rsc.org"),
        doi_prefixes=("10.1039/",),
        home_url="https://pubs.rsc.org/",
        search_url_template="https://pubs.rsc.org/en/results?searchtext={q}",
        optional_env=("RSC_TDM_API_KEY",),
        notes="TDM は事前連絡とライセンス付与が前提の条件付き経路で、access.py の TDM 対象外。"
              "既定は機関ログイン済み専用ブラウザか手動 inbox。OA 誌は fetch.py。",
    ),
    _p(
        id="iop", name="IOP Publishing", kind="publisher",
        primary_route=ROUTE_MANUAL, manual_only=True,
        aliases=("iop", "iop publishing", "iopscience"),
        hosts=("iopscience.iop.org",),
        doi_prefixes=("10.1088/",),
        home_url="https://iopscience.iop.org/",
        search_url_template="https://iopscience.iop.org/nsearch?terms={q}",
        notes="manual-only。系統的ダウンロードは遮断され、TDM は出版社への申請方式。OA 版と手動保存のみ。",
    ),
    _p(
        id="aip", name="AIP Publishing", kind="publisher",
        primary_route=ROUTE_MANUAL, manual_only=True,
        aliases=("aip", "aip publishing"),
        hosts=("pubs.aip.org",),
        doi_prefixes=("10.1063/",),
        home_url="https://pubs.aip.org/",
        search_url_template="https://pubs.aip.org/search-results?q={q}",
        notes="manual-only。公開された全文/TDM API は無く、系統的・プログラム的複製は禁止。OA 版と手動保存のみ。",
    ),
    _p(
        id="aps", name="APS (American Physical Society)", kind="publisher",
        primary_route=ROUTE_INST,
        aliases=("aps", "american physical society", "physical review"),
        hosts=("journals.aps.org", "harvest.aps.org"),
        doi_prefixes=("10.1103/",),
        home_url="https://journals.aps.org/",
        search_url_template="https://journals.aps.org/search?q={q}",
        optional_env=("APS_HARVEST_API_KEY",),
        notes="公式 Harvest API があるが、全文は OA か付与されたキー/IP 権限の範囲のみで、"
              "access.py の TDM 対象外。既定は機関ログイン済み専用ブラウザか手動 inbox。",
    ),
    _p(
        id="science_aaas", name="Science / AAAS", kind="publisher",
        primary_route=ROUTE_MANUAL, manual_only=True,
        aliases=("science", "aaas", "science.org"),
        hosts=("science.org",),
        doi_prefixes=("10.1126/",),
        home_url="https://www.science.org/",
        search_url_template="https://www.science.org/action/doSearch?AllField={q}",
        notes="manual-only。公式 API は無く、自動クロール・ダウンロードは禁止。OA 版と手動保存のみ。",
    ),
    _p(
        id="pnas", name="PNAS", kind="publisher",
        primary_route=ROUTE_OA,
        aliases=("pnas", "proceedings of the national academy of sciences"),
        hosts=("pnas.org",),
        doi_prefixes=("10.1073/",),
        home_url="https://www.pnas.org/",
        search_url_template="https://www.pnas.org/action/doSearch?AllField={q}",
        notes="OA 中心。全論文が刊行後 6 か月以内に無料化され PMC へ寄託される。"
              "直近分で取れない場合は機関経路か手動 inbox へ落とす。",
    ),
    _p(
        id="bmj", name="BMJ", kind="publisher",
        primary_route=ROUTE_INST,
        aliases=("bmj", "bmj open"),
        hosts=("bmj.com", "bmjopen.bmj.com"),
        doi_prefixes=("10.1136/",),
        home_url="https://www.bmj.com/",
        search_url_template="https://www.bmj.com/search/{q}",
        notes="公開された全文/TDM API は無い。OA 記事は PMC 経由の fetch.py を優先し、"
              "購読分は機関ログイン済み専用ブラウザか手動 inbox。系統的ダウンロードは禁止。",
    ),
    _p(
        id="nejm", name="NEJM", kind="publisher",
        primary_route=ROUTE_MANUAL, manual_only=True,
        aliases=("nejm", "new england journal of medicine"),
        hosts=("nejm.org",),
        doi_prefixes=("10.1056/",),
        home_url="https://www.nejm.org/",
        search_url_template="https://www.nejm.org/search?q={q}",
        notes="manual-only。スクレイピング・系統的取得・AI 処理は明示許可なしに禁止。OA 版と手動保存のみ。",
    ),
    _p(
        id="arxiv", name="arXiv", kind="open_db",
        primary_route=ROUTE_OA,
        aliases=("arxiv", "arxiv.org"),
        hosts=("arxiv.org", "export.arxiv.org"),
        doi_prefixes=("10.48550/",),
        home_url="https://arxiv.org/",
        search_url_template="https://arxiv.org/search/?query={q}&searchtype=all",
        notes="プレプリントは OA で fetch.py 直接取得可。横断検索は scholar.py --db arxiv。",
    ),
    _p(
        id="yomidas", name="ヨミダス", kind="domestic_db",
        primary_route=ROUTE_MANUAL, manual_only=True,
        aliases=("ヨミダス", "yomidas", "読売新聞データベース"),
        hosts=("database.yomiuri.co.jp", "yomidas.yomiuri.co.jp"),
        home_url=None,
        search_url_template=None,
        notes="国内契約 DB（manual-only）。電子保存が制限され印刷中心の規約のため、自動取得はしない。",
    ),
    _p(
        id="maisaku", name="毎索", kind="domestic_db",
        primary_route=ROUTE_MANUAL, manual_only=True,
        aliases=("毎索", "マイサク", "maisaku", "毎日新聞データベース"),
        hosts=("mainichi.jp",),
        home_url=None,
        search_url_template=None,
        notes="国内契約 DB（manual-only）。電子複製や AI 学習利用が禁止される規約のため、自動取得はしない。",
    ),
    _p(
        id="medical_online", name="メディカルオンライン", kind="domestic_db",
        primary_route=ROUTE_MANUAL, manual_only=True,
        aliases=("メディカルオンライン", "medical online", "medicalonline"),
        hosts=("medicalonline.jp",),
        home_url="https://www.medicalonline.jp/",
        search_url_template=None,
        notes="国内契約 DB（manual-only）。機械的・大量ダウンロードは契約違反となり得るため、"
              "自動取得はしない。1 件ずつ手で保存して inbox へ。",
    ),
    _p(
        id="db_navi", name="大学図書館データベース一覧", kind="portal",
        primary_route=ROUTE_MANUAL,
        aliases=("dbナビ", "db navi", "database navi", "データベース一覧"),
        hosts=(),
        home_url=None,
        search_url_template=None,
        notes="契約 DB の入口一覧。ここから各 DB へ入る。カタログは references/db-catalog.json（426 件）。",
    ),
    _p(
        id='adam_matthew', name='Adam Matthew Digital（推測を含む）', kind='archive',
        primary_route='manual_inbox', manual_only=True,
        hosts=('www.amdigital.co.uk',), home_url='https://www.amdigital.co.uk/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='一次資料アーカイブ系です。提供元は題名・内容からの推測を含むため、自動取得は行わず手動保存のみとします。',
    ),
    _p(
        id='aiaa_arc', name='AIAA Aerospace Research Central', kind='publisher',
        primary_route='institutional_browser', manual_only=False,
        hosts=('arc.aiaa.org',), home_url='https://arc.aiaa.org/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='学協会出版プラットフォーム。公式TDM APIは確認できておらず、機関アクセスで1件ずつ取得する前提です。',
    ),
    _p(
        id='airiti', name='Airiti Library', kind='aggregator',
        primary_route='institutional_browser', manual_only=False,
        hosts=('www.airitilibrary.com',), home_url='https://www.airitilibrary.com/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='台湾刊行誌の集約DBです。公式APIは確認できておらず機関ブラウザ前提です。',
    ),
    _p(
        id='bibliography_tool', name='文献管理ツール', kind='tool',
        primary_route='unsupported', manual_only=False,
        hosts=(), home_url=None,
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='文献管理専用ツールです。検索・本文取得の対象ではありません。',
    ),
    _p(
        id='biomedical_open_db', name='医学・生命科学公開DB', kind='open_db',
        primary_route='oa_fetch', manual_only=False,
        hosts=('clinicaltrials.gov', 'pubchem.ncbi.nlm.nih.gov', 'www.omim.org'), home_url='https://clinicaltrials.gov/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='公開DBです。公式API・ダウンロードの範囲で取得できます。',
    ),
    _p(
        id='brepols_bibliography', name='Brepols Bibliographies', kind='index',
        primary_route='institutional_browser', manual_only=False,
        hosts=('www.brepolis.net',), home_url='https://www.brepolis.net/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='文献索引です。本文は持たず、書誌から本文経路へ回します。',
    ),
    _p(
        id='brill', name='Brill', kind='publisher',
        primary_route='institutional_browser', manual_only=False,
        hosts=('brill.com',), home_url='https://brill.com/',
        search_url_template='https://brill.com/search?q={q}',
        article_url_template='https://doi.org/{doi}', pdf_url_template=None,
        template_verification='unverified',
        notes='出版社プラットフォームです。公式TDM APIは確認できておらず機関ブラウザ前提です。',
    ),
    _p(
        id='britannica', name='Britannica', kind='dictionary',
        primary_route='manual_inbox', manual_only=True,
        hosts=('academic.eb.com',), home_url='https://academic.eb.com/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='百科事典です。項目参照が中心で自動取得は行いません。',
    ),
    _p(
        id='cairn', name='CAIRN.info', kind='aggregator',
        primary_route='institutional_browser', manual_only=False,
        hosts=('www.cairn.info',), home_url='https://www.cairn.info/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='フランス語学術誌・図書の集約プラットフォームです。機関ブラウザ前提です。',
    ),
    _p(
        id='cas_scifinder', name='CAS SciFinder', kind='index',
        primary_route='institutional_browser', manual_only=False,
        hosts=('scifinder-n.cas.org',), home_url='https://scifinder-n.cas.org/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='化学文献・物質の索引です。本文はDOI等から別経路へ回します。',
    ),
    _p(
        id='catalog_portal_open', name='所蔵目録・横断検索（公開）', kind='portal',
        primary_route='oa_fetch', manual_only=False,
        hosts=('calil.jp', 'search.worldcat.org'), home_url='https://calil.jp/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='所蔵目録です。メタデータのみで本文は持ちません。',
    ),
    _p(
        id='chinese_classics_archive', name='中国古典籍・漢籍DB', kind='archive',
        primary_route='manual_inbox', manual_only=True,
        hosts=(), home_url=None,
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='漢籍・古典籍DBです。自動取得は行わず手動保存のみとします。提供元は項目ごとに異なります。',
    ),
    _p(
        id='chinese_epigraphy_db', name='中国石刻・墓誌銘DB', kind='archive',
        primary_route='manual_inbox', manual_only=True,
        hosts=(), home_url=None,
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='石刻・墓誌銘DBです。自動取得は行わず手動保存のみとします。',
    ),
    _p(
        id='chinese_government_archive', name='中国政府・党資料DB', kind='archive',
        primary_route='manual_inbox', manual_only=True,
        hosts=(), home_url=None,
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='中国政府・党資料DBです。自動取得は行わず手動保存のみとします。',
    ),
    _p(
        id='clarivate_analytics', name='Clarivate 研究分析ツール', kind='tool',
        primary_route='manual_inbox', manual_only=True,
        hosts=('incites.clarivate.com', 'jcr.clarivate.com'), home_url='https://incites.clarivate.com/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='研究評価・分析ツールです。本文は持たず、指標の参照と手動保存のみとします。',
    ),
    _p(
        id='clinical_decision_tool', name='診療支援ツール', kind='tool',
        primary_route='manual_inbox', manual_only=True,
        hosts=('www.uptodate.com',), home_url='https://www.uptodate.com/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='診療支援ツールです。本文ダウンロードの対象ではなく、参照と手動保存のみとします。',
    ),
    _p(
        id='cnki', name='CNKI', kind='aggregator',
        primary_route='institutional_browser', manual_only=False,
        hosts=('www.cnki.net',), home_url='https://www.cnki.net/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='中国学術文献の集約DBです。公式APIは確認できておらず、機関ブラウザで1件ずつ取得する前提です。',
    ),
    _p(
        id='cognet_publisher', name='CogNet（学術出版社プラットフォーム）', kind='publisher',
        primary_route='institutional_browser', manual_only=False,
        hosts=(), home_url=None,
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='学術出版社プラットフォームです。機関ブラウザ前提です。',
    ),
    _p(
        id='company_info_open', name='企業開示情報（公開）', kind='open_db',
        primary_route='oa_fetch', manual_only=False,
        hosts=('www.sec.gov', 'disclosure2.edinet-fsa.go.jp'), home_url='https://www.sec.gov/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='公開開示情報です。公式取得の範囲で扱えます。',
    ),
    _p(
        id='corpus_db', name='言語コーパスDB', kind='dictionary',
        primary_route='manual_inbox', manual_only=True,
        hosts=(), home_url=None,
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='言語コーパスです。検索結果の参照が中心で、本文の自動取得は行いません。',
    ),
    _p(
        id='degruyter', name='De Gruyter', kind='publisher',
        primary_route='institutional_browser', manual_only=False,
        hosts=('www.degruyter.com',), home_url='https://www.degruyter.com/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='出版社プラットフォームです。公式TDM APIは確認できておらず機関ブラウザ前提です。',
    ),
    _p(
        id='domestic_dictionary', name='国内辞書・事典DB（単独提供）', kind='dictionary',
        primary_route='manual_inbox', manual_only=True,
        hosts=(), home_url=None,
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='辞書・事典です。項目参照が中心で自動取得は行いません。代表ホストは未確認です。',
    ),
    _p(
        id='domestic_journal_db', name='国内雑誌・記事DB（単独提供）', kind='domestic_db',
        primary_route='institutional_browser', manual_only=False,
        hosts=(), home_url=None,
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='国内雑誌・記事の契約DBです。機関ブラウザで1件ずつ取得する前提です。提供元は項目ごとに異なります。',
    ),
    _p(
        id='domestic_law_db', name='国内法令・判例DB（単独提供）', kind='domestic_db',
        primary_route='manual_inbox', manual_only=True,
        hosts=(), home_url=None,
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='国内法令・判例の契約DBです。自動取得は行わず手動保存のみとします。代表ホストは未確認です。',
    ),
    _p(
        id='domestic_medical_journal_db', name='国内医学雑誌DB（単独提供）', kind='domestic_db',
        primary_route='institutional_browser', manual_only=False,
        hosts=(), home_url=None,
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='国内医学雑誌の契約DBです。機関ブラウザで1件ずつ取得する前提です。',
    ),
    _p(
        id='domestic_newspaper_db', name='国内新聞・ニュースDB（単独提供）', kind='newspaper',
        primary_route='manual_inbox', manual_only=True,
        hosts=(), home_url=None,
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='新聞・ニュースDBです。自動取得は行わず、検索URL生成とメタデータ、手動保存のみとします。',
    ),
    _p(
        id='ebook_domestic', name='国内電子ブックプラットフォーム', kind='ebook',
        primary_route='manual_inbox', manual_only=True,
        hosts=('kinoden.kinokuniya.co.jp', 'elib.maruzen.co.jp'), home_url='https://kinoden.kinokuniya.co.jp/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='電子ブックです。DRM・閲覧中心のため自動ダウンロードは行わず手動保存のみとします。',
    ),
    _p(
        id='exam_question_db', name='国家試験問題DB（単独提供）', kind='ebook',
        primary_route='manual_inbox', manual_only=True,
        hosts=(), home_url=None,
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='試験問題DBです。自動取得は行わず手動保存のみとします。',
    ),
    _p(
        id='financial_data_db', name='金融・企業情報DB', kind='statistics',
        primary_route='manual_inbox', manual_only=True,
        hosts=('www.bloomberg.com', 'www.capitaliq.com', 'www.lseg.com'), home_url='https://www.bloomberg.com/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='金融・企業情報の契約DB／端末です。データの自動取得・書き出しは行わず手動保存のみとします。',
    ),
    _p(
        id='foreign_newspaper_archive', name='海外新聞アーカイブ（単独提供）', kind='newspaper',
        primary_route='manual_inbox', manual_only=True,
        hosts=(), home_url=None,
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='新聞DBです。自動取得は行わず、検索URL生成とメタデータ、手動保存のみとします。提供元は項目ごとに異なります。',
    ),
    _p(
        id='garnier', name='Classiques Garnier Numérique', kind='publisher',
        primary_route='institutional_browser', manual_only=False,
        hosts=('www.classiques-garnier.com',), home_url='https://www.classiques-garnier.com/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='出版社プラットフォームです。機関ブラウザ前提です。',
    ),
    _p(
        id='german_bibliography_index', name='ドイツ語圏文献索引（単独提供）', kind='index',
        primary_route='institutional_browser', manual_only=False,
        hosts=(), home_url=None,
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='文献索引です。本文は持たず書誌のみを扱います。代表ホストは未確認です。',
    ),
    _p(
        id='german_law_db', name='ドイツ法令・判例DB', kind='domestic_db',
        primary_route='institutional_browser', manual_only=False,
        hosts=('beck-online.beck.de', 'www.juris.de'), home_url='https://beck-online.beck.de/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='ドイツ法の契約DBです。機関ブラウザ前提です。',
    ),
    _p(
        id='government_open_japan', name='国内政府・法令情報（公開）', kind='open_db',
        primary_route='oa_fetch', manual_only=False,
        hosts=('www.e-gov.go.jp', 'kokkai.ndl.go.jp', 'kanpou.npb.go.jp', 'www.courts.go.jp'), home_url='https://www.e-gov.go.jp/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='公開された政府・法令情報です。個別取得の範囲で扱えます。',
    ),
    _p(
        id='government_primary_archive', name='政府・議会一次資料アーカイブ', kind='archive',
        primary_route='manual_inbox', manual_only=True,
        hosts=(), home_url=None,
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='政府・議会文書アーカイブです。自動取得は行わず手動保存のみとします。提供元は項目ごとに異なります。',
    ),
    _p(
        id='guideline_db', name='診療ガイドライン情報DB', kind='open_db',
        primary_route='manual_inbox', manual_only=True,
        hosts=(), home_url=None,
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='ガイドライン情報です。リンク先の条件を確認し、手動保存を既定とします。',
    ),
    _p(
        id='heinonline', name='HeinOnline', kind='publisher',
        primary_route='institutional_browser', manual_only=False,
        hosts=('heinonline.org',), home_url='https://heinonline.org/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='法学雑誌プラットフォームです。機関ブラウザ前提です。',
    ),
    _p(
        id='icpsr', name='ICPSR', kind='statistics',
        primary_route='manual_inbox', manual_only=True,
        hosts=(), home_url=None,
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='社会調査データです。利用申請・条件確認が必要なため自動取得は行いません。',
    ),
    _p(
        id='institutional_repository', name='機関リポジトリ・機関内リスト', kind='portal',
        primary_route='manual_inbox', manual_only=True,
        hosts=(), home_url=None,
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='機関内リポジトリ・リストです。公開範囲が項目ごとに異なるため、確認のうえ手動保存を既定とします。',
    ),
    _p(
        id='japanknowledge', name='JapanKnowledge Lib', kind='dictionary',
        primary_route='manual_inbox', manual_only=True,
        hosts=('japanknowledge.com',), home_url='https://japanknowledge.com/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='辞書・事典の契約DBです。項目参照が中心で自動取得は行いません。',
    ),
    _p(
        id='jove', name='JoVE', kind='publisher',
        primary_route='institutional_browser', manual_only=False,
        hosts=('www.jove.com',), home_url='https://www.jove.com/',
        search_url_template='https://www.jove.com/search?q={q}',
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='動画ジャーナルです。視聴が中心で、動画ファイルの自動ダウンロードは行いません。',
    ),
    _p(
        id='korean_academic_db', name='韓国学術DB', kind='aggregator',
        primary_route='institutional_browser', manual_only=False,
        hosts=('www.dbpia.co.kr', 'kiss.kstudy.com', 'scholar.kyobobook.co.kr', 'www.riss.kr'), home_url='https://www.dbpia.co.kr/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='韓国学術誌の集約DBです。機関ブラウザで1件ずつ取得する前提です。提供元は項目ごとに異なります。',
    ),
    _p(
        id='learntechlib', name='LearnTechLib', kind='aggregator',
        primary_route='institutional_browser', manual_only=False,
        hosts=('www.learntechlib.org',), home_url='https://www.learntechlib.org/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='教育系デジタルライブラリです。機関ブラウザ前提です。',
    ),
    _p(
        id='lexisnexis', name='LexisNexis / Lexis+ / Nexis Uni', kind='aggregator',
        primary_route='manual_inbox', manual_only=True,
        hosts=('www.lexisnexis.com', 'advance.lexis.com'), home_url='https://www.lexisnexis.com/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='法令・判例・新聞の契約DBです。自動取得は行わず、検索URL生成とメタデータ、手動保存のみとします。',
    ),
    _p(
        id='maruzen_digital_archive', name='国内デジタルアーカイブ（丸善系と推測）', kind='archive',
        primary_route='manual_inbox', manual_only=True,
        hosts=('j-dac.jp',), home_url='https://j-dac.jp/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='国内一次資料アーカイブです。提供元は推測を含むため、自動取得は行わず手動保存のみとします。',
    ),
    _p(
        id='materials_fact_db', name='物質・材料・試薬ファクトDB', kind='open_db',
        primary_route='manual_inbox', manual_only=True,
        hosts=(), home_url=None,
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='ファクトデータDBです。本文ダウンロードの対象ではなく、参照と手動保存のみとします。',
    ),
    _p(
        id='mathscinet', name='MathSciNet', kind='index',
        primary_route='institutional_browser', manual_only=False,
        hosts=('mathscinet.ams.org',), home_url='https://mathscinet.ams.org/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='数学文献索引です。本文は持たず、書誌から本文経路へ回します。',
    ),
    _p(
        id='music_streaming', name='音楽ストリーミング', kind='tool',
        primary_route='manual_inbox', manual_only=True,
        hosts=('www.naxosmusiclibrary.com',), home_url='https://www.naxosmusiclibrary.com/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='音楽ストリーミングです。ダウンロードの対象ではなく参照のみとします。',
    ),
    _p(
        id='national_geographic_archive', name='National Geographic Archive', kind='archive',
        primary_route='manual_inbox', manual_only=True,
        hosts=('www.nationalgeographic.com',), home_url='https://www.nationalgeographic.com/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='雑誌アーカイブです。自動取得は行わず手動保存のみとします。',
    ),
    _p(
        id='ndl_digital', name='国立国会図書館デジタル系', kind='open_db',
        primary_route='oa_fetch', manual_only=False,
        hosts=('dl.ndl.go.jp', 'ndlsearch.ndl.go.jp', 'id.ndl.go.jp'), home_url='https://dl.ndl.go.jp/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='公開デジタルコレクション・書誌です。送信・閲覧制限のある資料は手動保存へ落とします。',
    ),
    _p(
        id='open_fulltext_archive', name='公開全文アーカイブ', kind='open_db',
        primary_route='oa_fetch', manual_only=False,
        hosts=('www.hathitrust.org', 'www.biodiversitylibrary.org'), home_url='https://www.hathitrust.org/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='公開全文アーカイブです。権利状態を確認し、公開分のみ取得します。',
    ),
    _p(
        id='open_index_api', name='公開学術索引・検索', kind='index',
        primary_route='oa_fetch', manual_only=False,
        hosts=('scholar.google.com', 'www.eric.ed.gov', 'www.osti.gov'), home_url='https://scholar.google.com/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='公開索引です。メタデータ取得が中心で、本文はリンク先のOA版へ回します。',
    ),
    _p(
        id='ovid', name='Ovid', kind='aggregator',
        primary_route='institutional_browser', manual_only=False,
        hosts=('ovidsp.ovid.com',), home_url='https://ovidsp.ovid.com/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='医学系集約プラットフォームです。電子ブックは閲覧中心で自動ダウンロードは行いません。',
    ),
    _p(
        id='patent_open', name='特許情報（公開）', kind='open_db',
        primary_route='oa_fetch', manual_only=False,
        hosts=('worldwide.espacenet.com', 'patents.google.com', 'www.j-platpat.inpit.go.jp', 'patentscope.wipo.int'), home_url='https://worldwide.espacenet.com/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='公開特許DBです。公式検索・個別取得の範囲で扱えます。一括取得は行いません。',
    ),
    _p(
        id='pressreader', name='PressReader', kind='newspaper',
        primary_route='manual_inbox', manual_only=True,
        hosts=('www.pressreader.com',), home_url='https://www.pressreader.com/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='新聞閲覧サービスです。自動取得は行わず手動保存のみとします。',
    ),
    _p(
        id='project_muse', name='Project MUSE', kind='aggregator',
        primary_route='institutional_browser', manual_only=False,
        hosts=(), home_url=None,
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='学術雑誌プラットフォームです。機関ブラウザ前提です。',
    ),
    _p(
        id='quanguo_baokan_suoyin', name='全国報刊索引', kind='archive',
        primary_route='manual_inbox', manual_only=True,
        hosts=('www.cnbksy.com',), home_url='https://www.cnbksy.com/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='近代中国定期刊行物・新聞アーカイブです。新聞系のため自動取得は行わず手動保存のみとします。',
    ),
    _p(
        id='readex_newsbank', name='Readex / NewsBank', kind='archive',
        primary_route='manual_inbox', manual_only=True,
        hosts=('www.readex.com', 'infoweb.newsbank.com'), home_url='https://www.readex.com/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='新聞・一次資料アーカイブです。自動取得は行わず、検索URL生成とメタデータ、手動保存のみとします。',
    ),
    _p(
        id='reference_dictionary_biography', name='人名事典・専門事典（単独提供）', kind='dictionary',
        primary_route='manual_inbox', manual_only=True,
        hosts=(), home_url=None,
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='人名事典・専門事典です。項目参照が中心で自動取得は行いません。提供元は項目ごとに異なります。',
    ),
    _p(
        id='repository_open_japan', name='国内公開リポジトリ・論文索引', kind='open_db',
        primary_route='oa_fetch', manual_only=False,
        hosts=(), home_url=None,
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='公開リポジトリ・索引です。公開分のみ取得し、本文リンク先の条件を確認します。',
    ),
    _p(
        id='research_info_open', name='研究情報（公開）', kind='open_db',
        primary_route='oa_fetch', manual_only=False,
        hosts=('kaken.nii.ac.jp', 'researchmap.jp', 'jglobal.jst.go.jp'), home_url='https://kaken.nii.ac.jp/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='公開研究情報です。公式検索・APIの範囲でメタデータを取得できます。本文は持ちません。',
    ),
    _p(
        id='sae', name='SAE MOBILUS / Technical Papers', kind='publisher',
        primary_route='institutional_browser', manual_only=False,
        hosts=('www.sae.org',), home_url='https://www.sae.org/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='学協会テクニカルペーパーです。機関ブラウザ前提です。',
    ),
    _p(
        id='scholarly_ebook_archive', name='学術電子ブック・著作集アーカイブ', kind='ebook',
        primary_route='manual_inbox', manual_only=True,
        hosts=(), home_url=None,
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='電子ブック・著作集です。閲覧中心のため自動ダウンロードは行いません。提供元は項目ごとに異なります。',
    ),
    _p(
        id='spie', name='SPIE Digital Library', kind='publisher',
        primary_route='institutional_browser', manual_only=False,
        hosts=('www.spiedigitallibrary.org',), home_url='https://www.spiedigitallibrary.org/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='学協会出版プラットフォームです。機関ブラウザ前提です。',
    ),
    _p(
        id='statistics_domestic_contract', name='契約統計・地域データDB', kind='statistics',
        primary_route='manual_inbox', manual_only=True,
        hosts=(), home_url=None,
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='国内統計の契約DBです。自動取得は行わず手動保存のみとします。',
    ),
    _p(
        id='statistics_open', name='国際機関・政府統計（公開）', kind='statistics',
        primary_route='oa_fetch', manual_only=False,
        hosts=('data.worldbank.org', 'www.imf.org', 'data-explorer.oecd.org', 'comtradeplus.un.org'), home_url='https://data.worldbank.org/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='公開統計です。公式ダウンロード・APIの範囲で取得できます。',
    ),
    _p(
        id='tkc_law', name='TKCローライブラリー', kind='domestic_db',
        primary_route='institutional_browser', manual_only=False,
        hosts=('www.tkc.jp',), home_url='https://www.tkc.jp/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='国内法学DBです。機関ブラウザで1件ずつ取得する前提です。',
    ),
    _p(
        id='video_collection', name='動画コレクション', kind='archive',
        primary_route='manual_inbox', manual_only=True,
        hosts=('www.bbc.co.uk',), home_url='https://www.bbc.co.uk/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='動画アーカイブです。ダウンロードの対象ではなく視聴と手動保存のみとします。',
    ),
    _p(
        id='westlaw', name='Westlaw', kind='domestic_db',
        primary_route='manual_inbox', manual_only=True,
        hosts=('www.westlawjapan.com', '1.next.westlaw.com'), home_url='https://www.westlawjapan.com/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='法令・判例の契約DBです。自動取得は行わず手動保存のみとします。',
    ),
    _p(
        id='world_bank_open', name='World Bank 公開文書・リポジトリ', kind='open_db',
        primary_route='oa_fetch', manual_only=False,
        hosts=('documents.worldbank.org', 'openknowledge.worldbank.org'), home_url='https://documents.worldbank.org/',
        search_url_template=None,
        article_url_template=None, pdf_url_template=None,
        template_verification='unverified',
        notes='公開文書・リポジトリです。公式取得の範囲で扱えます。',
    ),
    _p(
        id='clinicalkey', name='ClinicalKey', kind='aggregator',
        primary_route='institutional_browser', manual_only=False,
        hosts=('clinicalkey.com',), home_url='https://clinicalkey.com/',
        search_url_template=None,
        article_url_template=None,
        pdf_url_template=None,
        template_verification='unverified',
        notes="カタログ由来の追加系統。安定した検索ディープリンクが無い場合は大学図書館データベース一覧から入る。",
    ),
    _p(
        id='nexis_uni', name='Nexis Uni', kind='aggregator',
        primary_route='manual_inbox', manual_only=True,
        hosts=('advance.lexis.com',), home_url='https://advance.lexis.com/',
        search_url_template=None,
        article_url_template=None,
        pdf_url_template=None,
        template_verification='unverified',
        notes="カタログ由来の追加系統。安定した検索ディープリンクが無い場合は大学図書館データベース一覧から入る。",
    ),
    _p(
        id='zhonghua_shike', name='中華石刻数拠庫', kind='archive',
        primary_route='manual_inbox', manual_only=True,
        hosts=(), home_url=None,
        search_url_template=None,
        article_url_template=None,
        pdf_url_template=None,
        template_verification='unverified',
        notes="カタログ由来の追加系統。安定した検索ディープリンクが無い場合は大学図書館データベース一覧から入る。",
    ),
    _p(
        id='eric', name='ERIC', kind='open_db',
        primary_route='oa_fetch', manual_only=False,
        hosts=('eric.ed.gov',), home_url='https://eric.ed.gov/',
        search_url_template='https://eric.ed.gov/?q={q}',
        article_url_template='https://eric.ed.gov/?id={eric_id}',
        pdf_url_template='https://files.eric.ed.gov/fulltext/{eric_id}.pdf',
        template_verification='verified_observed',
        notes="カタログ由来の追加系統。安定した検索ディープリンクが無い場合は大学図書館データベース一覧から入る。",
    ),
)

# 本文・PDF URL テンプレート（調査記録 research 側の根拠に基づく。未検証は明記）
_ARTICLE_PDF_TEMPLATES: dict[str, tuple[str | None, str | None, str]] = {
    'elsevier_sciencedirect': ('https://www.sciencedirect.com/science/article/pii/{pii}', 'https://api.elsevier.com/content/article/doi/{doi}?httpAccept=application/pdf', 'verified_observed'),
    'springer_nature': ('https://link.springer.com/article/{doi}', 'https://link.springer.com/content/pdf/{doi}.pdf', 'verified_observed'),
    'wiley': ('https://onlinelibrary.wiley.com/doi/full/{doi}', 'https://api.wiley.com/onlinelibrary/tdm/v1/articles/{doi_url_encoded}', 'verified_observed'),
    'taylor_francis': ('https://doi.org/{doi}', None, 'verified_observed'),
    'sage': ('https://journals.sagepub.com/doi/{doi}', 'https://journals.sagepub.com/doi/pdf/{doi}', 'verified_observed'),
    'oxford_academic': ('https://doi.org/{doi}', None, 'verified_observed'),
    'cambridge_core': ('https://doi.org/{doi}', None, 'verified_observed'),
    'ieee_xplore': ('https://ieeexplore.ieee.org/document/{article_number}', 'https://ieeexplore.ieee.org/stamp/stamp.jsp?tp=&arnumber={article_number}', 'verified_observed'),
    'acm_dl': ('https://dl.acm.org/doi/{doi}', 'https://dl.acm.org/doi/pdf/{doi}', 'verified_observed'),
    'jstor': ('https://www.jstor.org/stable/{stable_id}', 'https://www.jstor.org/stable/pdf/{stable_id}.pdf', 'unverified'),
    'ebscohost': ('https://search.ebscohost.com/login.aspx?direct=true&db={db_code}&AN={accession_number}&site=ehost-live', None, 'verified_observed'),
    'proquest': ('https://www.proquest.com/docview/{docview_id}', None, 'verified_observed'),
    'gale': (None, None, 'unverified'),
    'web_of_science': (None, None, 'unverified'),
    'scopus': (None, None, 'unverified'),
    'pubmed_pmc': ('https://pubmed.ncbi.nlm.nih.gov/{pmid}/', 'https://pmc.ncbi.nlm.nih.gov/articles/PMC{pmcid}/pdf/', 'verified_observed'),
    'cinii': ('https://cir.nii.ac.jp/crid/{crid}', None, 'verified_observed'),
    'jstage': ('https://www.jstage.jst.go.jp/article/{journal_code}/{volume}/{issue}/{article_id}/_article/-char/ja', 'https://www.jstage.jst.go.jp/article/{journal_code}/{volume}/{issue}/{article_id}/_pdf/-char/ja', 'verified_observed'),
    'nikkei_telecon': (None, None, 'unverified'),
    'asahi_cross_search': (None, None, 'unverified'),
    'ichushi': (None, None, 'unverified'),
    'jdream': (None, None, 'unverified'),
    'nature': ('https://www.nature.com/articles/{doi_suffix}', 'https://www.nature.com/articles/{doi_suffix}.pdf', 'verified_observed'),
    'cell_press': ('https://www.cell.com/{journal_slug}/fulltext/{pii}', 'https://api.elsevier.com/content/article/doi/{doi}?httpAccept=application/pdf', 'unverified'),
    'acs': ('https://doi.org/{doi}', None, 'verified_observed'),
    'rsc': ('https://doi.org/{doi}', None, 'verified_observed'),
    'iop': ('https://doi.org/{doi}', None, 'verified_observed'),
    'aip': ('https://doi.org/{doi}', None, 'verified_observed'),
    'aps': ('https://journals.aps.org/{journal_code}/abstract/{doi}', 'https://journals.aps.org/{journal_code}/pdf/{doi}', 'verified_observed'),
    'science_aaas': ('https://doi.org/{doi}', None, 'verified_observed'),
    'pnas': ('https://www.pnas.org/doi/{doi}', 'https://www.pnas.org/doi/pdf/{doi}', 'verified_observed'),
    'bmj': ('https://doi.org/{doi}', None, 'verified_observed'),
    'nejm': ('https://doi.org/{doi}', None, 'verified_observed'),
    'arxiv': ('https://arxiv.org/abs/{arxiv_id}', 'https://arxiv.org/pdf/{arxiv_id}', 'verified_observed'),
    'yomidas': (None, None, 'unverified'),
    'maisaku': (None, None, 'unverified'),
    'medical_online': (None, None, 'unverified'),
    'db_navi': (None, None, 'unverified'),
    'cnki': (None, None, 'unverified'),
    'lexisnexis_lexisplus': (None, None, 'unverified'),
    'nexis_uni': (None, None, 'unverified'),
    'ovid': (None, None, 'unverified'),
    'clinicalkey': (None, None, 'unverified'),
    'jove': (None, None, 'unverified'),
    'brill': ('https://doi.org/{doi}', None, 'unverified'),
    'japanknowledge_lib': (None, None, 'unverified'),
    'kinoden': (None, None, 'unverified'),
    'tkc_law_library': (None, None, 'unverified'),
    'cas_scifinder': (None, None, 'unverified'),
    'sp_capital_iq': (None, None, 'unverified'),
    'lseg_workspace': (None, None, 'unverified'),
    'readex': (None, None, 'unverified'),
    'quanguo_baokan_suoyin': (None, None, 'unverified'),
    'zhonghua_shike': (None, None, 'unverified'),
    'clinicaltrials_gov': ('https://clinicaltrials.gov/study/{nct_id}', None, 'verified_observed'),
    'world_bank_open_data': ('https://data.worldbank.org/indicator/{indicator_code}', None, 'verified_observed'),
    'eric': ('https://eric.ed.gov/?id={eric_id}', 'https://files.eric.ed.gov/fulltext/{eric_id}.pdf', 'verified_observed'),
}
PLATFORMS = tuple(
    p._replace(article_url_template=_ARTICLE_PDF_TEMPLATES[p.id][0],
               pdf_url_template=_ARTICLE_PDF_TEMPLATES[p.id][1],
               template_verification=_ARTICLE_PDF_TEMPLATES[p.id][2])
    if p.id in _ARTICLE_PDF_TEMPLATES else p for p in PLATFORMS)

_BY_ID = {p.id: p for p in PLATFORMS}


def _norm_key(text: str) -> str:
    """照合用に小文字化・空白と記号の揺れを吸収する。"""
    s = unicodedata.normalize("NFKC", text).lower()
    return re.sub(r"[\s\-_/・&]+", "", s)


def find_platform_by_name(name: str) -> Platform | None:
    """id・表示名・エイリアスの完全一致（正規化後）で引く。部分一致はしない。"""
    key = _norm_key(name)
    if not key:
        return None
    for p in PLATFORMS:
        if key in {_norm_key(p.id), _norm_key(p.name)}:
            return p
        if any(key == _norm_key(a) for a in p.aliases):
            return p
    return None


def _find_direct_platform_by_host(host: str) -> Platform | None:
    host = host.lower().rstrip(".")
    best: Platform | None = None
    best_len = -1
    for p in PLATFORMS:
        for h in p.hosts:
            if (host == h or host.endswith("." + h)) and len(h) > best_len:
                best, best_len = p, len(h)
    return best


def _find_proxy_rewritten_platform_by_host(
    host: str,
    institution_profile: dict[str, object] | None = None,
) -> Platform | None:
    """EZproxy 書き換えホスト（ドット区切り・ハイフン置換）から元のプラットフォームを復元する。"""
    if not is_proxy_host(host, institution_profile=institution_profile):
        return None
    labels = host.split(".")
    for idx in range(1, len(labels)):
        proxy_suffix = ".".join(labels[idx:])
        if not is_proxy_host(proxy_suffix, institution_profile=institution_profile):
            continue
        left_labels = labels[:idx]
        direct = _find_direct_platform_by_host(".".join(left_labels))
        if direct is not None:
            return direct
        left_tok = left_labels[-1]
        best: Platform | None = None
        best_len = -1
        for p in PLATFORMS:
            for h in p.hosts:
                h_hyph = h.replace(".", "-")
                if (left_tok == h_hyph or left_tok.endswith("-" + h_hyph)) and len(h) > best_len:
                    best, best_len = p, len(h)
        if best is not None:
            return best
    return None


def find_platform_by_host(
    host: str,
    institution_profile: dict[str, object] | None = None,
) -> Platform | None:
    normalized = host.lower().rstrip(".")
    if not normalized:
        return None
    direct = _find_direct_platform_by_host(normalized)
    if direct is not None:
        return direct
    return _find_proxy_rewritten_platform_by_host(
        normalized, institution_profile=institution_profile
    )


def find_platform_by_doi(doi: str) -> Platform | None:
    for p in PLATFORMS:
        if any(doi.startswith(prefix) for prefix in p.doi_prefixes):
            return p
    return None


_PROXY_EMBEDDED_URL_PARAMS = frozenset({"url", "qurl", "target", "dest", "u"})


def resolve_platforms(
    doi: str | None = None,
    url: str | None = None,
    *,
    institution_profile: dict[str, object] | None = None,
) -> tuple[Platform, ...]:
    """DOI プレフィックスと URL（EZproxy 書き換えホスト・プロキシ ?url= 埋め込み含む）から系統列を返す。"""
    found: list[Platform] = []

    def _add(plat: Platform | None) -> None:
        if plat is not None and plat not in found:
            found.append(plat)

    if doi:
        _add(find_platform_by_doi(doi))
    if url:
        host = _extract_candidate_host(url)
        if host and host not in ("doi.org", "dx.doi.org"):
            _add(find_platform_by_host(host, institution_profile=institution_profile))
        if is_proxy_host(url, institution_profile=institution_profile):
            try:
                parts = urllib.parse.urlsplit(url.strip())
                params = urllib.parse.parse_qs(parts.query, keep_blank_values=False)
            except ValueError:
                params = {}
            for key, values in params.items():
                if key.lower() not in _PROXY_EMBEDDED_URL_PARAMS:
                    continue
                for val in values:
                    inner = val.strip()
                    if not inner.lower().startswith(("http://", "https://")):
                        continue
                    inner_doi = doi_from_url(inner)
                    if inner_doi:
                        _add(find_platform_by_doi(inner_doi))
                    inner_host = _extract_candidate_host(inner)
                    if inner_host and inner_host not in ("doi.org", "dx.doi.org"):
                        _add(find_platform_by_host(inner_host, institution_profile=institution_profile))
    found.sort(key=lambda p: 0 if p.manual_only else 1)
    return tuple(found)


def platform_catalog_search(query: str | None = None,
                            route: str | None = None,
                            profile: dict[str, object] | None = None) -> list[Platform]:
    """埋め込みプラットフォーム表を検索する。profile 指定時はその機関の系統だけ。"""
    allowed = profile_platform_ids(profile) if profile else None
    out = []
    q = _norm_key(query) if query else ""
    for p in PLATFORMS:
        if allowed is not None and p.id not in allowed:
            continue
        if route and p.primary_route != route:
            continue
        if q:
            hay = _norm_key(" ".join(
                [p.id, p.name, p.kind, *p.aliases, *p.hosts, *p.doi_prefixes]))
            if q not in hay:
                continue
        out.append(p)
    return out


# ---------------------------------------------------------------------------
# 大学図書館データベース一覧カタログ（426 件）と出版社経路データ
# ---------------------------------------------------------------------------

_DATA_DIR = Path(__file__).resolve().parent.parent / "references"
CATALOG_FILE = _DATA_DIR / "db-catalog.json"
PUBLISHER_ROUTES_FILE = _DATA_DIR / "publisher-routes.json"

ROUTE_HINT_TO_ROUTE = {
    "oa_free": ROUTE_OA,
    "official_api_possible": ROUTE_OA,
    "institutional_browser": ROUTE_INST,
    "manual_only": ROUTE_MANUAL,
    "non_article": ROUTE_MANUAL,
}
ROUTE_TO_HINTS = {
    ROUTE_OA: ("oa_free", "official_api_possible"),
    ROUTE_INST: ("institutional_browser",),
    ROUTE_MANUAL: ("manual_only", "non_article"),
    ROUTE_TDM: (),
    ROUTE_UNSUPPORTED: (),
}


@functools.lru_cache(maxsize=1)
def load_catalog() -> tuple[dict[str, object], ...]:
    """426 件カタログを読む。読めなければ空（fail-closed で計画は保守的になる）。"""
    try:
        data = json.loads(CATALOG_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ()
    entries = data.get("entries") if isinstance(data, dict) else data
    if not isinstance(entries, list):
        return ()
    return tuple(e for e in entries if isinstance(e, dict) and e.get("title"))


@functools.lru_cache(maxsize=1)
def load_publisher_routes() -> tuple[dict[str, object], ...]:
    try:
        data = json.loads(PUBLISHER_ROUTES_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ()
    routes = data.get("routes") if isinstance(data, dict) else data
    if not isinstance(routes, list):
        return ()
    return tuple(r for r in routes if isinstance(r, dict) and r.get("id"))


def catalog_search(query: str | None = None, route: str | None = None,
                   route_hint: str | None = None,
                   profile: dict[str, object] | None = None) -> list[dict[str, object]]:
    """カタログを検索する。profile 指定時はその機関で利用可能な DB だけ（独自 DB 含む）。"""
    q = _norm_key(query) if query else ""
    out: list[dict[str, object]] = []
    for e in (profile_catalog_entries(profile) if profile else load_catalog()):
        if route_hint is not None and e.get("route_hint") != route_hint:
            continue
        if route is not None and e.get("route") != route:
            continue
        if q:
            hay = _norm_key(" ".join([
                str(e.get("title") or ""), str(e.get("subtitle") or ""),
                str(e.get("platform") or ""), str(e.get("platform_family") or ""), str(e.get("route_hint") or ""),
                " ".join(e.get("material_types") or []),
                " ".join(e.get("fields") or []),
                " ".join(e.get("icons") or []),
            ]))
            if q not in hay:
                continue
        out.append(e)
    return out


def find_catalog_entry(name: str,
                       profile: dict[str, object] | None = None) -> dict[str, object] | None:
    """DB 題名の完全一致、次に部分一致（最短題名を優先）で引く。"""
    key = _norm_key(name)
    if not key:
        return None
    entries = profile_catalog_entries(profile) if profile else load_catalog()
    for e in entries:
        if _norm_key(str(e["title"])) == key:
            return e
    partial = [e for e in entries
               if key in _norm_key(str(e["title"]))
               or _norm_key(str(e["title"])) in key]
    if not partial:
        return None
    partial.sort(key=lambda e: len(str(e["title"])))
    return partial[0]


_CATALOG_PLATFORM_MAP = {
    "ebscohost": "ebscohost", "ebsco": "ebscohost", "proquest": "proquest",
    "gale primary sources": "gale", "gale literature": "gale",
    "gale power search": "gale", "gale ebooks": "gale",
    "cinii": "cinii", "j-stage": "jstage", "ieee xplore": "ieee_xplore",
    "jstor": "jstor", "web of science": "web_of_science", "wiley": "wiley",
    "arxiv": "arxiv", "clinicalkey": "clinicalkey",
    "ovid": None, "cnki": None,
}
_TITLE_PLATFORM_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("acm digital library", "acm_dl"), ("日経テレコン", "nikkei_telecon"),
    ("朝日新聞クロスサーチ", "asahi_cross_search"), ("ヨミダス", "yomidas"),
    ("毎索", "maisaku"), ("メディカルオンライン", "medical_online"),
    ("医中誌", "ichushi"), ("jdream", "jdream"),
    ("science direct", "elsevier_sciencedirect"), ("sciencedirect", "elsevier_sciencedirect"),
    ("springer", "springer_nature"), ("taylor & francis", "taylor_francis"),
    ("cambridge", "cambridge_core"), ("oxford", "oxford_academic"),
    ("scopus", "scopus"), ("pubmed", "pubmed_pmc"), ("cinii", "cinii"),
    ("j-stage", "jstage"), ("arxiv", "arxiv"), ("jstor", "jstor"),
    ("ebsco", "ebscohost"), ("proquest", "proquest"), ("gale", "gale"),
)


def platform_for_catalog_entry(entry: dict[str, object]) -> Platform | None:
    family = str(entry.get("platform_family") or "").strip()
    if family in _BY_ID:
        return _BY_ID[family]
    plat = str(entry.get("platform") or "").strip().lower()
    if plat in _CATALOG_PLATFORM_MAP:
        pid = _CATALOG_PLATFORM_MAP[plat]
        return _BY_ID.get(pid) if pid else None
    title = str(entry.get("title") or "").lower()
    if "springermaterials" in title.replace(" ", ""):  # SpringerLink とは別サイト
        return None
    for kw, pid in _TITLE_PLATFORM_KEYWORDS:
        if kw in title:
            return _BY_ID.get(pid)
    return None


_PUBLISHER_ROUTE_ID = {
    "elsevier_sciencedirect": "elsevier_sciencedirect",
    "springer_nature": "springer_nature", "wiley": "wiley",
    "taylor_francis": "taylor_francis", "sage": "sage",
    "oxford_academic": "oxford_academic", "cambridge_core": "cambridge_core",
    "nature": "nature", "cell_press": "cell_press",
    "ieee_xplore": "ieee-xplore", "acm_dl": "acm-digital-library",
    "acs": "acs-publications", "rsc": "rsc", "iop": "iop-publishing",
    "aip": "aip-publishing", "aps": "aps", "science_aaas": "science-aaas",
    "pnas": "pnas", "jstor": "jstor", "ebscohost": "ebscohost",
    "proquest": "proquest", "gale": "gale",
    "web_of_science": "web_of_science", "scopus": "scopus",
    "bmj": "bmj", "nejm": "nejm", "nikkei_telecon": "nikkei-telecom",
    "asahi_cross_search": "asahi-xsearch", "yomidas": "yomidas",
    "maisaku": "maisaku", "cinii": "cinii-research", "jstage": "jstage",
    "medical_online": "medical-online", "ichushi": "ichushi-web",
}


def publisher_route_for(platform: Platform | None) -> dict[str, object] | None:
    if platform is None:
        return None
    rid = _PUBLISHER_ROUTE_ID.get(platform.id)
    if not rid:
        return None
    for r in load_publisher_routes():
        if r.get("id") == rid:
            out = {k: r.get(k) for k in
                   ("id", "name", "route", "automation_allowed", "api_env",
                    "auth", "notes", "source_urls")}
            # データ側のキー名は search_url_template だが、{doi} 入りは本文着地 URL である。
            tpl = str(r.get("search_url_template") or "")
            out["article_url_template"] = tpl if "{doi}" in tpl else None
            return out
    return None


def platform_dict(p: Platform) -> dict[str, object]:
    return {
        "id": p.id,
        "name": p.name,
        "kind": p.kind,
        "primary_route": p.primary_route,
        "aliases": list(p.aliases),
        "hosts": list(p.hosts),
        "doi_prefixes": list(p.doi_prefixes),
        "home_url": p.home_url,
        "search_url_template": p.search_url_template,
        "article_url_template": p.article_url_template,
        "pdf_url_template": p.pdf_url_template,
        "template_verification": p.template_verification,
        "tdm_env": list(p.tdm_env),
        "optional_env": list(p.optional_env),
        "manual_only": p.manual_only,
        "warnings": list(p.warnings),
        "notes": p.notes,
    }


def build_search_url(platform: Platform, query: str) -> str | None:
    if not platform.search_url_template:
        return None
    return platform.search_url_template.replace(
        "{q}", urllib.parse.quote(query, safe=""))


def build_template_url(template: str | None, **identifiers: str) -> str | None:
    """本文・PDF URL テンプレートの識別子を埋める。未指定の識別子が残れば None。"""
    if not template:
        return None
    out = template
    for key, value in identifiers.items():
        if value:
            out = out.replace("{" + key + "}", urllib.parse.quote(value, safe="/"))
            out = out.replace("{" + key + "_url_encoded}",
                              urllib.parse.quote(value, safe=""))
    if "{" in out:
        return None
    return out


def build_article_url(platform: Platform, doi: str | None = None) -> str | None:
    if not doi:
        return None
    suffix = doi.split("/", 1)[1] if "/" in doi else doi
    return build_template_url(platform.article_url_template, doi=doi,
                              doi_suffix=suffix)


def build_pdf_url(platform: Platform, doi: str | None = None) -> str | None:
    """PDF URL の一般形。manual-only 系統では常に None（自動取得経路を作らない）。"""
    if platform.manual_only or not doi:
        return None
    suffix = doi.split("/", 1)[1] if "/" in doi else doi
    return build_template_url(platform.pdf_url_template, doi=doi,
                              doi_suffix=suffix)


def _validate_proxy_template_str(
    raw: object,
    field: str = "proxy_template",
) -> str | None:
    """機関プロキシ URL テンプレートが https://・非 IP・有効プレースホルダを持つことを検証する。"""
    if raw is None:
        return None
    proxy = _clean_text(str(raw), field, max_len=2000)
    if not proxy:
        return None
    if "{url}" not in proxy and "{url_encoded}" not in proxy:
        raise Reject("proxy_template には {url} または {url_encoded} が必要です")
    probe = proxy.replace(
        "{url_encoded}", "https%3A%2F%2Fdoi.org%2F10.1000%2Ftest"
    ).replace("{url}", "https://doi.org/10.1000/test")
    validate_url(probe, field)
    parts = urllib.parse.urlsplit(probe)
    if parts.scheme.lower() != "https":
        raise Reject("proxy_template は https:// で指定してください")
    host_l = ascii_host(parts.hostname or "").lower().rstrip(".")
    if is_ip_literal(host_l):
        raise Reject("proxy_template に IP リテラルは指定できません")
    return proxy


def build_proxy_url(proxy_template: str | None, target_url: str) -> str | None:
    """機関プロキシ経由 URL を組み立てる。

    プロキシ基底はユーザーが設定する値であり、特定機関のドメインは
    コードに埋め込まない。テンプレート例（プレースホルダ）:
    https://ezproxy.example.ac.jp/login?url={url_encoded}
    https://go.openathens.net/redirector/example.ac.jp?url={url_encoded}
    {url} がクエリ値位置にある場合や対象 URL に & / # を含む場合は、
    外側クエリの汚染を防ぐためパーセント符号化して展開する。
    """
    try:
        valid_tpl = _validate_proxy_template_str(proxy_template, "--proxy-template")
        valid_target = validate_url(target_url, "--url")
    except Reject:
        return None
    if not valid_tpl or valid_target is None:
        return None
    encoded_target = urllib.parse.quote(valid_target, safe="")
    out = valid_tpl.replace("{url_encoded}", encoded_target)
    if "{url}" in out:
        in_query = "{url}" in out.partition("?")[2]
        needs_encode = in_query or "&" in valid_target or "#" in valid_target
        out = out.replace("{url}", encoded_target if needs_encode else valid_target)
    try:
        return validate_url(out, "--proxy-template")
    except Reject:
        return None


# ---------------------------------------------------------------------------
# 入力検証（fail-closed）
# ---------------------------------------------------------------------------

class Reject(ValueError):
    """境界拒否。route_type=unsupported の JSON にして終了コード 3 で返す。"""


def _clean_text(value: str | None, field: str, *, max_len: int = 500) -> str | None:
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    if len(text) > max_len or _UNSAFE_TEXT.search(text):
        raise Reject(f"{field} に使えない文字が含まれているか、長すぎます")
    return text


def normalize_doi(raw: str | None) -> str | None:
    text = _clean_text(raw, "--doi", max_len=300)
    if text is None:
        return None
    low = text.lower()
    for prefix in ("https://doi.org/", "http://doi.org/", "doi.org/", "doi:"):
        if low.startswith(prefix):
            text = text[len(prefix):].strip()
            break
    text = urllib.parse.unquote(text).strip().rstrip(".")
    if not _DOI_RE.match(text):
        raise Reject(f"DOI の形が不正です: {raw!r}")
    return text.lower()


def validate_url(raw: str | None, field: str = "--url") -> str | None:
    text = _clean_text(raw, field, max_len=2000)
    if text is None:
        return None
    try:
        parts = urllib.parse.urlsplit(text)
        host = parts.hostname
        port = parts.port  # 不正ポートはここで ValueError
        if port is not None and port > 65535:
            raise ValueError("ポートが範囲外")
        if not _PORT_TEXT.fullmatch(parts.netloc.rpartition("@")[2]):
            raise ValueError("ポートが ASCII 数字でない")
    except ValueError:
        raise Reject(f"{field} の URL が不正です") from None
    if parts.scheme.lower() not in ("http", "https") or not host:
        raise Reject(f"{field} は http(s) URL のみ受け付けます")
    if parts.username or parts.password or "@" in parts.netloc or "%" in parts.netloc:
        raise Reject(f"{field} に認証情報や不正なホスト表記を含めないでください")
    try:
        host_ascii = ascii_host(host)
    except ValueError:
        raise Reject(f"{field} のホスト名が不正です") from None
    host_l = host_ascii.lower().rstrip(".")
    if host_l in ("localhost", "localhost.localdomain") or host_l.endswith(".local"):
        raise Reject(f"{field} が手元・内側の宛先を指しています")
    try:
        ip = ipaddress.ip_address(host_l.split("%", 1)[0])
    except ValueError:
        ip = None
    if ip is not None:
        if any(not is_public_ip(inner) for inner in addresses_inside(ip)):
            raise Reject(f"{field} が手元・内側の宛先を指しています")
    elif is_ip_literal(host_l):
        raise Reject(f"{field} が手元・内側の宛先を指しています")
    if is_pirate_host(host_l):
        raise Reject("海賊版サイトへの経路は作りません")
    return text



# ---------------------------------------------------------------------------
# 機関プロファイル（所属に依存しない DB 設定）
# ---------------------------------------------------------------------------
# 利用者が自分の機関ごとに JSON で定義する。特定機関の名前・ドメインは
# コードにもサンプルにも埋め込まない（サンプルは example.org のみ）。
# 形式:
#   {"default": "my-library",
#    "profiles": [{"id": "my-library", "name": "表示名（任意）",
#                  "proxy_template": "https://ezproxy.example.org/login?url={url_encoded}",
#                  "platforms": ["ebscohost", "proquest"],
#                  "databases": ["カタログ題名", {"title": "題名",
#                                 "entry_url": "https://example.org/db"}],
#                  "custom_databases": [{"title": "独自 DB", "platform_family": "gale",
#                                        "entry_url": "https://example.org/custom",
#                                        "manual_only": false}],
#                  "entry_url_overrides": {"カタログ題名": "https://example.org/entry"}}]}
# 単一プロファイルのオブジェクト（{"id": ..., "platforms": [...]}) も受け付ける。
# databases / platforms のどちらも無ければ「プロキシだけの設定」として全件を対象にする。
# manual-only の分類はプロファイルで弱められない（custom で false にしても
# 系統が manual-only なら manual-only のまま）。

INSTITUTION_PROFILE_FILE_ENV = "IMOZURU_INSTITUTION_PROFILE_FILE"
INSTITUTION_ID_ENV = "IMOZURU_INSTITUTION_ID"


def _profile_str_list(value: object, field: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise Reject(f"機関プロファイルの {field} は文字列の配列にしてください")
    return [v.strip() for v in value if v.strip()]


def normalize_institution_profile(raw: object) -> dict[str, object]:
    """機関プロファイル 1 件を検証・正規化する。不正なら Reject（fail-closed）。"""
    if not isinstance(raw, dict):
        raise Reject("機関プロファイルは JSON オブジェクトにしてください")
    pid = _clean_text(str(raw.get("id") or ""), "institution id", max_len=100)
    if not pid or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_\-]{0,99}", pid):
        raise Reject("機関プロファイルの id は英数字・ハイフン・アンダースコアで指定してください")
    name = _clean_text(str(raw.get("name") or pid), "institution name", max_len=200)
    proxy = _validate_proxy_template_str(raw.get("proxy_template"), "proxy_template")
    platforms = _profile_str_list(raw.get("platforms"), "platforms")
    unknown = [x for x in platforms if x not in _BY_ID]
    if unknown:
        raise Reject(f"機関プロファイルの platforms に未知の系統があります: {unknown}")
    databases: list[dict[str, object]] = []
    raw_dbs = raw.get("databases") or []
    if not isinstance(raw_dbs, list):
        raise Reject("機関プロファイルの databases は配列にしてください")
    for item in raw_dbs:
        if isinstance(item, str):
            databases.append({"title": _clean_text(item, "databases.title", max_len=300)})
        elif isinstance(item, dict):
            databases.append({
                "title": _clean_text(str(item.get("title") or ""), "databases.title", max_len=300),
                "entry_url": validate_url(str(item["entry_url"]), "databases.entry_url")
                if item.get("entry_url") else None,
            })
        else:
            raise Reject("機関プロファイルの databases は題名か {title, entry_url} にしてください")
    if any(not d["title"] for d in databases):
        raise Reject("機関プロファイルの databases に題名の無い項目があります")
    custom: list[dict[str, object]] = []
    raw_custom = raw.get("custom_databases") or []
    if not isinstance(raw_custom, list):
        raise Reject("機関プロファイルの custom_databases は配列にしてください")
    for item in raw_custom:
        if not isinstance(item, dict):
            raise Reject("custom_databases は {title, platform_family, entry_url} にしてください")
        title = _clean_text(str(item.get("title") or ""), "custom_databases.title", max_len=300)
        if not title:
            raise Reject("custom_databases に題名の無い項目があります")
        raw_family = item.get("platform_family")
        if raw_family is not None and not isinstance(raw_family, str):
            raise Reject("custom_databases.platform_family は文字列で指定してください")
        family_raw = raw_family.strip() if isinstance(raw_family, str) else ""
        plat: Platform | None = None
        if family_raw:
            plat = _BY_ID.get(family_raw) or find_platform_by_name(family_raw)
            if plat is None:
                raise Reject(f"custom_databases.platform_family に未知の系統があります: {family_raw!r}")
            family: str | None = plat.id
        else:
            family = None
        entry_url = (
            validate_url(str(item["entry_url"]), "custom_databases.entry_url")
            if item.get("entry_url")
            else None
        )
        proxy_hint_profile = {"proxy_template": proxy} if proxy else None
        host_plats = (
            resolve_platforms(url=entry_url, institution_profile=proxy_hint_profile)
            if (plat is None and entry_url)
            else ()
        )
        host_plat = host_plats[0] if host_plats else None
        manual = (
            bool(item.get("manual_only"))
            or bool(plat and plat.manual_only)
            or bool(host_plat and host_plat.manual_only)
        )
        custom.append({
            "title": title,
            "platform_family": family,
            "entry_url": entry_url,
            "manual_only": manual,
        })
    overrides: dict[str, str] = {}
    raw_over = raw.get("entry_url_overrides") or {}
    if not isinstance(raw_over, dict):
        raise Reject("entry_url_overrides は {題名: URL} にしてください")
    for k, v in raw_over.items():
        url = validate_url(str(v), "entry_url_overrides")
        if url:
            overrides[_norm_key(str(k))] = url
    return {"id": pid, "name": name, "proxy_template": proxy or None,
            "platforms": platforms, "databases": databases,
            "custom_databases": custom, "entry_url_overrides": overrides}


def load_institution_profile(path: str | None = None,
                             profile_id: str | None = None) -> dict[str, object] | None:
    """機関プロファイルを読む。未指定なら環境変数、それも無ければ None（全件対象）。"""
    file = path or os.environ.get(INSTITUTION_PROFILE_FILE_ENV, "").strip() or None
    wanted = profile_id or os.environ.get(INSTITUTION_ID_ENV, "").strip() or None
    if not file:
        if wanted:
            raise Reject(f"{INSTITUTION_ID_ENV} だけでは機関を特定できません。"
                         f"{INSTITUTION_PROFILE_FILE_ENV} か --institution-profile も指定してください")
        return None
    try:
        data = json.loads(Path(os.path.expanduser(file)).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise Reject(f"機関プロファイルを読めません: {file} ({exc.__class__.__name__})") from None
    if isinstance(data, dict) and isinstance(data.get("profiles"), list):
        profiles = [normalize_institution_profile(p) for p in data["profiles"]]
        if not profiles:
            raise Reject("機関プロファイルが 1 件もありません")
        wanted = wanted or str(data.get("default") or "") or None
        if wanted:
            for prof in profiles:
                if prof["id"] == wanted:
                    return prof
            raise Reject(f"機関プロファイル {wanted!r} がありません"
                         f"（あるのは {[p['id'] for p in profiles]}）")
        if len(profiles) == 1:
            return profiles[0]
        raise Reject("機関プロファイルが複数あります。--institution か "
                     f"{INSTITUTION_ID_ENV}、または default で選んでください")
    prof = normalize_institution_profile(data)
    if wanted and prof["id"] != wanted:
        raise Reject(f"機関プロファイル {wanted!r} がありません（あるのは {[prof['id']]}）")
    return prof


def profile_catalog_entries(profile: dict[str, object]) -> list[dict[str, object]]:
    """その機関で利用可能な DB だけを返す（カタログ選択＋独自 DB、入口 URL 上書き付き）。"""
    platforms = set(profile.get("platforms") or [])  # type: ignore[arg-type]
    chosen = { _norm_key(str(d["title"])): d for d in profile.get("databases") or [] }  # type: ignore[union-attr]
    custom = profile.get("custom_databases") or []  # type: ignore[assignment]
    restrict = bool(platforms or chosen or custom)
    overrides = profile.get("entry_url_overrides") or {}
    out: list[dict[str, object]] = []
    for entry in load_catalog():
        family = str(entry.get("platform_family") or "")
        hit = chosen.get(_norm_key(str(entry.get("title") or "")))
        if restrict and not hit and family not in platforms:
            continue
        e = dict(entry)
        entry_url = (hit or {}).get("entry_url") or overrides.get(_norm_key(str(e.get("title") or "")))  # type: ignore[union-attr]
        if entry_url:
            e["entry_url"] = entry_url
        e["institution_id"] = profile["id"]
        out.append(e)
    for c in custom:  # type: ignore[union-attr]
        plat = _BY_ID.get(str(c.get("platform_family") or ""))
        host_plats = (
            resolve_platforms(url=str(c["entry_url"]), institution_profile=profile)
            if (plat is None and c.get("entry_url"))
            else ()
        )
        host_plat = host_plats[0] if host_plats else None
        manual = (
            bool(c.get("manual_only"))
            or bool(plat and plat.manual_only)
            or bool(host_plat and host_plat.manual_only)
        )
        out.append({
            "title": c["title"], "subtitle": None,
            "platform": plat.name if plat else None,
            "platform_family": c.get("platform_family"),
            "entry_url": c.get("entry_url"),
            "route_hint": "manual_only" if manual else "institutional_browser",
            "route": ROUTE_MANUAL if manual else (plat.primary_route if plat else ROUTE_INST),
            "fulltext_route": ROUTE_MANUAL if manual else (plat.primary_route if plat else ROUTE_INST),
            "manual_only": manual, "search_possible": True,
            "route_reason": "機関プロファイルの独自 DB",
            "material_types": [], "fields": [], "icons": [],
            "institution_id": profile["id"], "custom": True,
        })
    return out


def match_custom_database(
    url: str | None,
    institution_profile: dict[str, object] | None,
) -> dict[str, object] | None:
    """institution_profile の custom_databases からパス境界・クエリ境界で該当 DB を返す。"""
    if not url or not isinstance(institution_profile, dict):
        return None
    raw_custom = institution_profile.get("custom_databases")
    if not isinstance(raw_custom, list) or not raw_custom:
        return None
    try:
        u_parts = urllib.parse.urlsplit(url.strip())
        u_port = u_parts.port
    except ValueError:
        return None
    u_scheme = u_parts.scheme.lower()
    u_host = (u_parts.hostname or "").lower().rstrip(".")
    if u_scheme not in ("http", "https") or not u_host:
        return None
    u_eff_port = u_port if u_port is not None else (443 if u_scheme == "https" else 80)
    u_path = u_parts.path or "/"
    u_query = u_parts.query or ""

    matches: list[dict[str, object]] = []
    for cdb in raw_custom:
        if not isinstance(cdb, dict):
            continue
        entry_url = str(cdb.get("entry_url") or "").strip()
        if not entry_url:
            continue
        try:
            e_parts = urllib.parse.urlsplit(entry_url)
            e_port = e_parts.port
        except ValueError:
            continue
        e_scheme = e_parts.scheme.lower()
        e_host = (e_parts.hostname or "").lower().rstrip(".")
        if e_scheme not in ("http", "https") or not e_host:
            continue
        e_eff_port = e_port if e_port is not None else (443 if e_scheme == "https" else 80)
        if u_eff_port != e_eff_port and u_scheme == e_scheme:
            continue
        if u_port is not None and e_port is not None and u_port != e_port:
            continue

        e_path = e_parts.path or ""
        e_query = e_parts.query or ""
        # 入口 URL がホスト直下（空パスまたは / のみ、かつクエリ無し）のときだけ同一ホスト＋サブドメイン一致とする。
        if e_path in ("", "/") and not e_query:
            if u_host == e_host or u_host.endswith("." + e_host):
                matches.append(cdb)
            continue

        if u_host != e_host:
            continue
        if e_query:
            if u_path.rstrip("/") == e_path.rstrip("/") and (
                u_query == e_query or u_query.startswith(e_query + "&")
            ):
                matches.append(cdb)
        else:
            e_base = e_path.rstrip("/")
            if u_path == e_base or u_path.startswith(e_base + "/"):
                matches.append(cdb)

    if not matches:
        return None
    for cdb in matches:
        plat = _BY_ID.get(str(cdb.get("platform_family") or ""))
        if bool(cdb.get("manual_only")) or bool(plat and plat.manual_only):
            return cdb
    return matches[0]


def profile_platform_ids(profile: dict[str, object] | None) -> set[str] | None:
    """その機関で利用可能な系統 id の集合。制限が無ければ None（全系統）。"""
    if not profile:
        return None
    platforms = set(profile.get("platforms") or [])  # type: ignore[arg-type]
    chosen = profile.get("databases") or []
    custom = profile.get("custom_databases") or []
    if not platforms and not chosen and not custom:
        return None
    ids = set(platforms)
    for entry in profile_catalog_entries(profile):
        family = str(entry.get("platform_family") or "")
        if family in _BY_ID:
            ids.add(family)
        else:
            plat = platform_for_catalog_entry(entry)
            if plat:
                ids.add(plat.id)
    return ids


def profile_summary(profile: dict[str, object] | None) -> dict[str, object] | None:
    if not profile:
        return None
    ids = profile_platform_ids(profile)
    return {"id": profile["id"], "name": profile["name"],
            "proxy_template_configured": bool(profile.get("proxy_template")),
            "databases": len(profile_catalog_entries(profile)),
            "platforms": len(ids) if ids is not None else len(PLATFORMS),
            "custom_databases": len(profile.get("custom_databases") or [])}  # type: ignore[arg-type]


def doi_from_url(url: str | None) -> str | None:
    if not url:
        return None
    m = re.search(r"(10\.\d{4,9}/[^\s\"'<>?#]+)", urllib.parse.unquote(url))
    if not m:
        return None
    cand = m.group(1).rstrip(").,;")
    return cand.lower() if _DOI_RE.match(cand) else None


def slugify_name(title: str | None, doi: str | None, platform: Platform | None) -> str:
    """fetch.py / ingest.py が受け付ける保存名（英小文字・数字・ハイフン）を作る。"""
    if title:
        ascii_title = unicodedata.normalize("NFKD", title).encode(
            "ascii", "ignore").decode("ascii").lower()
        words = re.findall(r"[a-z0-9]+", ascii_title)
        if words:
            return "-".join(words)[:60].strip("-") or "route-item"
    seed = doi or (platform.id if platform else "unknown")
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:8]
    base = platform.id.replace("_", "-") if platform else "route"
    return f"{base}-{digest}"


def _script(name: str) -> str:
    """実行場所から見たスクリプトの相対パス。外側にある場合は置換用の目印を返す。"""
    path = Path(__file__).resolve().parent / name
    try:
        return str(path.relative_to(Path.cwd().resolve()))
    except ValueError:
        return f"<skill_dir>/scripts/{name}"


def search_url_for(platform: Platform | None, entry: dict[str, object] | None,
                   query: str | None) -> str | None:
    """検索 URL を作る。辞書・電子ブック等を出版社の論文検索へ誤誘導しない。"""
    if platform is None or not query:
        return None
    if entry is not None and entry.get("route_hint") == "non_article" \
            and platform.kind == "publisher":
        return None
    return build_search_url(platform, query)


def _cmd(parts: list[str]) -> str:
    return " ".join(shlex.quote(p) if p != "<topic_dir>" else p for p in parts)


# ---------------------------------------------------------------------------
# ルート計画
# ---------------------------------------------------------------------------

def _env_entries(platform: Platform | None, route_type: str) -> list[dict[str, object]]:
    entries: list[dict[str, object]] = []
    seen: set[str] = set()

    def add(name: str, purpose: str, required_for: str) -> None:
        if name in seen:
            return
        seen.add(name)
        entries.append({
            "name": name,
            "purpose": purpose,
            "required_for": required_for,
            # 値は決して出さない。有無だけ。
            "present": bool(os.environ.get(name, "").strip()),
        })

    if platform is not None:
        for name in platform.tdm_env:
            add(name, f"{platform.name} 公式 TDM API キー（access.py が使う）", ROUTE_TDM)
        for name in platform.optional_env:
            add(name, f"{platform.name} の任意キー（無くても経路は成立する）", "optional")
    if route_type in (ROUTE_INST, ROUTE_MANUAL):
        add("IMOZURU_PROXY_TEMPLATE",
            "機関プロキシ URL テンプレート（biblio.py queue が paywall-queue.json 内でのみ使う）",
            "optional")
    if route_type == ROUTE_INST:
        add("IMOZURU_BROWSER_PROFILE_DIR",
            "access.py 専用ブラウザプロファイルの置き場所（任意）", "optional")
    return entries


def _opt_in_steps(route_type: str, topic: str) -> list[str]:
    if route_type == ROUTE_TDM:
        return [
            _cmd([python_command(), _script("access.py"), "init-config", topic,
                  "--allow-tdm-api", "--i-accept-terms"])
            + "  # ユーザー専用操作（利用規約を確認して本人が実行）",
        ]
    if route_type == ROUTE_INST:
        return [
            _cmd([python_command(), _script("access.py"), "init-config", topic,
                  "--allow-browser-session", "--i-accept-terms"])
            + "  # ユーザー専用操作（利用規約を確認して本人が実行）",
            _cmd([python_command(), _script("access.py"), "login"])
            + "  # ユーザー専用操作（SSO/MFA は本人が入力）",
        ]
    return []


def build_route_plan(
    *,
    doi: str | None = None,
    url: str | None = None,
    title: str | None = None,
    db: str | None = None,
    oa_urls: list[str] | None = None,
    topic_dir: str | None = None,
    name: str | None = None,
    now: str | None = None,
    institution_profile: dict[str, object] | None = None,
) -> dict[str, object]:
    """入力から取得ルート計画 JSON を作る。通信はしない。"""
    doi_n = normalize_doi(doi)
    url_n = validate_url(url)
    title_n = _clean_text(title, "--title")
    db_n = _clean_text(db, "--db", max_len=200)
    raw_oa_list = [u for u in (validate_url(u, "--oa-url") for u in (oa_urls or [])) if u]
    oa_list: list[str] = []
    warnings: list[str] = []
    excluded_private_oa = False
    for u in raw_oa_list:
        if is_proxy_host(u, institution_profile=institution_profile) or _text_has_private_or_proxy_url(
            u, institution_profile=institution_profile
        ):
            excluded_private_oa = True
        else:
            oa_list.append(u)
    if excluded_private_oa:
        warnings.append(
            "非公開・プロキシホストを含む --oa-url は無料 OA 候補から除外しました。"
        )
    if doi_n is None:
        doi_n = doi_from_url(url_n)
    if not (doi_n or url_n or title_n or db_n):
        raise Reject("--doi / --url / --title / --db のどれかが必要です")

    topic = (os.path.expanduser(topic_dir.strip())
             if topic_dir and topic_dir.strip() else "<topic_dir>")
    if _UNSAFE_TEXT.search(topic):
        raise Reject("--topic-dir に使えない文字が含まれています")

    platform: Platform | None = None
    matched_by: str | None = None
    catalog_entry: dict[str, object] | None = None
    if db_n:
        catalog_entry = find_catalog_entry(db_n, institution_profile)
        platform = find_platform_by_name(db_n)
        matched_by = "db" if platform else None
        # 部分一致で別 DB の行（例: APS に対する ERIC）を拾ったら捨てる。
        if platform is not None and catalog_entry is not None \
                and platform_for_catalog_entry(catalog_entry) is not platform \
                and _norm_key(str(catalog_entry["title"])) != _norm_key(db_n):
            catalog_entry = None
        if platform is None and catalog_entry is not None:
            platform = platform_for_catalog_entry(catalog_entry)
            matched_by = "catalog_db" if platform else "catalog_entry"
        if platform is None and catalog_entry is None:
            warnings.append(
                f"DB 名 {db_n!r} はカタログに無いため、出版社・ホストから判定します。"
                "大学図書館データベース一覧で契約有無を確認してください。")
    db_platform = platform
    host_plats = (
        resolve_platforms(url=url_n, institution_profile=institution_profile)
        if url_n
        else ()
    )
    host_platform = host_plats[0] if host_plats else None
    doi_platform = find_platform_by_doi(doi_n) if doi_n else None
    if doi_platform is not None and doi_platform.manual_only:
        work_platform: Platform | None = doi_platform
    elif host_platform is not None and host_platform.manual_only:
        work_platform = host_platform
    else:
        work_platform = host_platform or doi_platform
    use_work_route = (
        work_platform is not None
        and (
            db_platform is None
            or db_platform.kind in ("aggregator", "index", "open_db", "portal")
            or work_platform.manual_only
        )
    )
    if use_work_route:
        platform = work_platform
        matched_by = "url_host" if work_platform is host_platform else "doi_prefix"

    profile_ids = profile_platform_ids(institution_profile)
    platform_available = profile_ids is None or platform is None or platform.id in profile_ids
    if institution_profile and db_n and catalog_entry is None and not platform_available:
        warnings.append(f"DB {db_n!r} は機関プロファイル {institution_profile['id']!r} の"
                        "利用可能 DB に含まれていません。")
    elif institution_profile and platform is not None and not platform_available:
        warnings.append(f"{platform.name} は機関プロファイル {institution_profile['id']!r} の"
                        "利用可能系統に含まれていないため、機関経路・公式 TDM 段は作りません。"
                        "無料 OA と手動 inbox のみです。")
    url_is_private = bool(
        url_n
        and (
            is_proxy_host(url_n, institution_profile=institution_profile)
            or _text_has_private_or_proxy_url(url_n, institution_profile=institution_profile)
        )
    )
    if doi_n:
        canonical_url: str | None = f"https://doi.org/{doi_n}"
    elif url_n:
        canonical_url = (
            UNKNOWN_ORIGIN
            if url_is_private
            else redact_logged_url(url_n, institution_profile=institution_profile)
        )
    else:
        canonical_url = None
    source_name = name.strip() if name and name.strip() else slugify_name(
        title_n, doi_n, platform)
    if not re.fullmatch(r"[a-z0-9][a-z0-9\-]{0,79}", source_name):
        raise Reject("--name は英小文字・数字・ハイフンのみで指定してください")

    search_url = search_url_for(platform, catalog_entry, title_n)

    for plat_warn in (db_platform, platform, work_platform):
        if plat_warn is not None:
            for warn in plat_warn.warnings:
                if warn not in warnings:
                    warnings.append(warn)
    matched_custom_manual: dict[str, object] | None = None
    for cand_url in ([url_n] if url_n else []) + raw_oa_list:
        cdb = match_custom_database(cand_url, institution_profile)
        if cdb is None:
            continue
        cdb_plat = _BY_ID.get(str(cdb.get("platform_family") or ""))
        if bool(cdb.get("manual_only")) or bool(cdb_plat is not None and cdb_plat.manual_only):
            matched_custom_manual = cdb
            break

    catalog_hint = str(catalog_entry.get("route_hint") or "") if catalog_entry else ""
    catalog_route = str(catalog_entry.get("route") or "") if catalog_entry else ""
    manual_only = (
        bool(catalog_entry and catalog_entry.get("manual_only"))
        or bool(matched_custom_manual is not None)
        or bool(db_platform is not None and db_platform.manual_only)
        or bool(platform is not None and platform.manual_only)
        or bool(work_platform is not None and work_platform.manual_only)
        or (catalog_hint in ("manual_only", "non_article"))
    )
    if catalog_hint == "non_article":
        warnings.append("カタログ分類は non_article（新聞・統計・辞書・電子ブック等）であり、"
                        "論文全文の自動取得対象ではない。手動確認のみ。")
    elif catalog_hint == "manual_only":
        warnings.append("カタログ分類は manual_only であり、自動取得経路は作らない。")
    elif matched_custom_manual is not None and catalog_entry is None:
        warnings.append(
            f"独自 DB {matched_custom_manual.get('title')!r} は manual_only のため、"
            "TDM・機関ブラウザの自動取得経路は作らない。"
        )

    # 主経路の決定。OA URL が明示されていれば、出版社が有料系でも OA を先に試す。
    if catalog_route == ROUTE_UNSUPPORTED and not oa_list:
        route_type = ROUTE_UNSUPPORTED
        warnings.append("カタログ分類は unsupported（提供元未確認または文献管理ツール）であり、"
                        "検索・本文取得の経路は作らない。理由は catalog_entry.route_reason を参照。")
    elif oa_list:
        route_type = ROUTE_OA
    elif manual_only:
        route_type = ROUTE_MANUAL
    elif use_work_route:
        route_type = work_platform.primary_route  # type: ignore[union-attr]
    elif catalog_route in ROUTE_TYPES and catalog_route != ROUTE_UNSUPPORTED:
        route_type = catalog_route
    elif platform is not None:
        route_type = platform.primary_route
    elif catalog_hint in ROUTE_HINT_TO_ROUTE:
        route_type = ROUTE_HINT_TO_ROUTE[catalog_hint]
    elif doi_n or url_n:
        # 出版社不明の DOI/URL: まず OA として fetch.py（OA 補完付き）を試し、
        # 失敗したら機関経路→手動へ落とす計画にする。
        route_type = ROUTE_OA
        warnings.append("出版社を特定できませんでした。OA 取得を先に試し、"
                        "失敗時は機関経路・手動 inbox へ落としてください。")
    else:
        route_type = ROUTE_MANUAL
        warnings.append("題名だけでは取得先を決められません。scholar.py で DOI を"
                        "特定してから route を作り直してください。")

    if not platform_available and route_type in (ROUTE_INST, ROUTE_TDM):
        route_type = ROUTE_OA if (oa_list or doi_n or url_n) else ROUTE_MANUAL
    fetch_target = oa_list[0] if oa_list else (
        (None if url_is_private else url_n)
        or (canonical_url if canonical_url != UNKNOWN_ORIGIN else None)
    )
    steps: list[dict[str, object]] = []

    def step(route: str, action: str, command: str | None,
             opt_in: bool = False, notes: str = "") -> None:
        steps.append({
            "order": len(steps) + 1,
            "route_type": route,
            "action": action,
            "command": command,
            "requires_user_opt_in": opt_in,
            "notes": notes,
        })

    domestic = platform is not None and platform.kind in ("domestic_db", "portal")
    # 1. 無料 OA（国内契約 DB を除き常時最初。fetch.py には OA 補完もある）
    if fetch_target and not domestic:
        step(ROUTE_OA, "無料 OA 版を fetch.py で取得する（OA 補完付き）",
             _cmd([python_command(), _script("fetch.py"),
                   f"{topic}/sources", source_name, fetch_target]),
             notes="ログイン画面・有料壁・短すぎる本文は FAIL として記録され、次段へ進む。")
    elif title_n and not domestic and catalog_hint != "non_article":
        step(ROUTE_OA, "scholar.py で DOI・OA URL を特定する",
             _cmd([python_command(), _script("scholar.py"), "search", title_n,
                   "--topic", topic, "--log", "--round", "1"]),
             notes="候補の oa_urls があれば route --oa-url で計画を作り直す。")

    # 2. 公式 TDM（access.py 対応出版社のみ、かつ manual-only では絶対に出さない）
    if (
        platform_available
        and not manual_only
        and platform is not None
        and platform.primary_route == ROUTE_TDM
        and doi_n
    ):
        step(ROUTE_TDM, f"{platform.name} 公式 TDM API で取得する（access.py）",
             _cmd([python_command(), _script("access.py"), "fetch", topic,
                   "--doi", doi_n, "--name", source_name]),
             opt_in=True,
             notes="前提: ユーザーが init-config --allow-tdm-api --i-accept-terms 済みで、"
                   "TDM キー環境変数が設定済みであること。未設定なら access.py が止まる。")

    # 3. 機関ログイン済み専用ブラウザ（国内契約 DB・manual-only は手動 inbox が主経路）
    if platform_available and not domestic and not manual_only:
        target_args = (["--doi", doi_n] if doi_n else
                       ["--url", url_n] if url_n else [])
        if target_args:
            step(ROUTE_INST, "機関ログイン済み専用ブラウザで取得する（access.py）",
                 _cmd([python_command(), _script("access.py"), "fetch", topic,
                       *target_args, "--name", source_name]),
                 opt_in=True,
                 notes="前提: ユーザーが init-config --allow-browser-session "
                       "--i-accept-terms と login（SSO/MFA 本人入力）済みであること。"
                       "CAPTCHA・再ログイン画面では access.py が即停止する。")
        elif platform is not None and (search_url or platform.primary_route == ROUTE_INST
                                       or platform.kind in ("aggregator", "index")):
            step(ROUTE_INST,
                 f"{platform.name} をユーザーの機関ログイン済みブラウザで検索し、"
                 "DOI を特定して route を作り直す",
                 None, opt_in=True,
                 notes=("検索 URL: " + search_url) if search_url else
                       "大学図書館データベース一覧から入って手で検索する。一括取得はしない。")
        elif platform is None and catalog_hint == "institutional_browser":
            step(ROUTE_INST,
                 f"{db_n} を大学図書館データベース一覧から開いて手で検索し、"
                 "DOI を特定して route を作り直す", None, opt_in=True,
                 notes="検索ディープリンク未登録。一括取得はしない。")

    # 4. 手動 inbox（常時最後の受け皿）
    manual_search = ""
    if manual_only or domestic:
        manual_search = ("ユーザー自身のブラウザで検索する: " + search_url + " 。") if search_url else \
            "大学図書館データベース一覧から入って手で検索する。"
        if platform is not None and platform.notes:
            manual_search += platform.notes + " "
    step(ROUTE_MANUAL, "ユーザーが自分のブラウザで保存し、inbox 経由で取り込む",
         _cmd([python_command(), _script("ingest.py"), f"{topic}/sources",
               "--inbox", f"{topic}/inbox", "--move-processed"]),
         notes=manual_search + f"保存先は {topic}/inbox/{source_name}.pdf（または .html）。"
               "biblio.py route --write-queue で .meta.json 雛形を作れる。"
               + (f"入口: {platform.home_url}（大学図書館データベース一覧経由で契約確認）"
                  if domestic and platform and platform.home_url else ""))

    urls_to_try: list[dict[str, object]] = []
    for u in oa_list:
        urls_to_try.append({"url": u, "purpose": "oa_full_text",
                            "route_type": ROUTE_OA, "requires_opt_in": False})
    if url_n and not url_is_private and url_n not in oa_list:
        urls_to_try.append({"url": url_n, "purpose": "given_url",
                            "route_type": ROUTE_OA, "requires_opt_in": False})
    if canonical_url and canonical_url != UNKNOWN_ORIGIN and canonical_url not in oa_list and canonical_url != url_n:
        urls_to_try.append({"url": canonical_url, "purpose": "canonical_doi",
                            "route_type": ROUTE_OA, "requires_opt_in": False})
    if search_url:
        urls_to_try.append({"url": search_url, "purpose": "platform_search_user_browser",
                            "route_type": ROUTE_MANUAL if manual_only else ROUTE_INST,
                            "requires_opt_in": not manual_only})
    if platform is not None and doi_n:
        article_url = build_article_url(platform, doi_n)
        if article_url and article_url not in {u["url"] for u in urls_to_try}:
            urls_to_try.append({"url": article_url, "purpose": "platform_article",
                                "route_type": route_type,
                                "requires_opt_in": route_type == ROUTE_INST,
                                "template_verification": platform.template_verification})
        pdf_url = None if manual_only else build_pdf_url(platform, doi_n)
        if pdf_url and pdf_url not in {u["url"] for u in urls_to_try}:
            urls_to_try.append({"url": pdf_url, "purpose": "platform_pdf",
                                "route_type": route_type,
                                "requires_opt_in": route_type in (ROUTE_INST, ROUTE_TDM),
                                "template_verification": platform.template_verification})

    entry_url = str(catalog_entry.get("entry_url") or "") if catalog_entry else ""
    if entry_url and entry_url not in {u["url"] for u in urls_to_try}:
        urls_to_try.append({"url": entry_url, "purpose": "institution_entry",
                            "route_type": ROUTE_MANUAL if manual_only else ROUTE_INST,
                            "requires_opt_in": not manual_only})
    proxy_template = (str(institution_profile.get("proxy_template") or "")
                      if institution_profile else os.environ.get("IMOZURU_PROXY_TEMPLATE", ""))
    proxy_url = None
    if proxy_template and not manual_only and platform_available:
        proxy_canon = canonical_url if (canonical_url and canonical_url != UNKNOWN_ORIGIN) else None
        for target in (search_url, entry_url or None,
                       platform.home_url if platform else None, proxy_canon):
            if target:
                proxy_url = build_proxy_url(proxy_template, target)
                if proxy_url:
                    urls_to_try.append({"url": proxy_url, "purpose": "institution_proxy",
                                        "route_type": ROUTE_INST, "requires_opt_in": True})
                    break
    if proxy_url is None and url_is_private and not manual_only and platform_available and url_n:
        proxy_url = redact_secret_url(url_n, include_privacy=True)
    queue_item: dict[str, object] | None = None
    if canonical_url:
        work_key = (
            f"doi:{doi_n}"
            if doi_n
            else (
                f"proxy:{hashlib.sha256(url_n.encode('utf-8')).hexdigest()[:12]}"
                if (url_is_private and url_n)
                else canonical_url
            )
        )
        queue_item = {
            "work_key": work_key,
            "expected_name": source_name,
            "expected_files": [f"inbox/{source_name}.pdf", f"inbox/{source_name}.html"],
            "sidecar_meta": f"inbox/{source_name}.meta.json",
            "title": title_n,
            "venue": None,
            "published": None,
            "doi": doi_n,
            "canonical_url": canonical_url,
            "publisher_hint": platform.id if platform else None,
            "proxy_url": None if manual_only else proxy_url,
            "last_fail_reason": None,
            "status": "pending",
            "route_type": route_type,
            "platform_id": platform.id if platform else None,
            "manual_only": manual_only,
        }

    next_command = None
    for s in steps:
        if s["command"]:
            next_command = s["command"]
            break

    return {
        "schema_version": ROUTE_SCHEMA_VERSION,
        "tool": "biblio.py route",
        "generated_at": now or datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "input": {"doi": doi_n, "url": url_n, "title": title_n, "db": db_n,
                  "oa_urls": oa_list},
        "platform": ({**platform_dict(platform), "matched_by": matched_by}
                     if platform else None),
        "catalog_entry": catalog_entry,
        "publisher_route": publisher_route_for(platform),
        "institution": profile_summary(institution_profile),
        "platform_available_at_institution": platform_available,
        "route_type": route_type,
        "search_url": search_url,
        "platform_home_url": platform.home_url if platform else None,
        "search_possible": bool(catalog_entry.get("search_possible"))
        if catalog_entry else search_url is not None,
        "fulltext_route": (
            route_type
            if (manual_only or use_work_route)
            else (
                str(catalog_entry.get("fulltext_route"))
                if catalog_entry and catalog_entry.get("fulltext_route")
                else route_type
            )
        ),
        "urls_to_try": urls_to_try,
        "steps": steps,
        "required_user_opt_in": _opt_in_steps(
            ROUTE_TDM if route_type == ROUTE_TDM else route_type, topic)
        + (_opt_in_steps(ROUTE_INST, topic)
           if route_type == ROUTE_TDM else []),
        "env_vars": _env_entries(platform, route_type),
        "next_command": next_command,
        "queue_item": queue_item,
        "boundaries": BOUNDARIES,
        "warnings": warnings,
    }


def unsupported_plan(reason: str, now: str | None = None) -> dict[str, object]:
    return {
        "schema_version": ROUTE_SCHEMA_VERSION,
        "tool": "biblio.py route",
        "generated_at": now or datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "input": {"doi": None, "url": None, "title": None, "db": None, "oa_urls": []},
        "platform": None,
        "catalog_entry": None,
        "publisher_route": None,
        "route_type": ROUTE_UNSUPPORTED,
        "search_url": None,
        "urls_to_try": [],
        "steps": [],
        "required_user_opt_in": [],
        "env_vars": [],
        "next_command": None,
        "queue_item": None,
        "boundaries": BOUNDARIES,
        "warnings": [reason],
    }


