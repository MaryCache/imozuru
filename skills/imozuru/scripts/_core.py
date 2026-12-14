"""imozuru の取得・照合・集計が共有する、標準ライブラリだけの共通部品。

fetch.py・watch.py・report.py・dashboard.py が、それぞれ写して持っていた判定を1か所に集める。
写しが分かれていると、片方だけ直して食い違う（宛先の検査と引用の照合で実際に起きた）。
通信はここに置かない（名前を引く処理は呼び手から受け取る）。ファイルの書き込みは、
第7群の原子的な書き込み（temp → fsync → replace）だけを置く。

中身は次の7群。
1. 安全なネットワーク境界（宛先の検査・Fake-IP の許可・IP リテラルの判定・ホスト名の ASCII 化）
2. 出典の正規化（normalize_origin・doi_key）
3. Markdown の隠し（mask_markup）
4. 抜き書きの照合（verify_quote_lines・verify_quote_file）
5. sources/ の本数とハッシュ（sources_snapshot ほか）
6. 文字種を見る読み取りの単位（reading_units）
7. v4 の W2〜W7 が共有する、落ちても壊れない書き込みと URL 4状態の定数・ID の検査
8. v3.1.0 の学術 DB 検索・出典判定・資格情報マスクの補助（redact_secret_url・publisher_hint・is_pirate_host）

他のスクリプトからは `sys.path` にフォルダを追加して `import _core` する。
このモジュールは同じフォルダの他のスクリプトを import しない（循環を作らない）。
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import io
import ipaddress
import json
import os
import re
import stat
import tempfile
import time
import unicodedata
import urllib.parse
from pathlib import Path, PureWindowsPath
from types import MappingProxyType
from typing import Callable, Iterator, NamedTuple

try:  # POSIX。Windows には無く、そのときは msvcrt の範囲ロックへ回す（topic_lock）
    import fcntl
except ImportError:  # pragma: no cover - Windows だけ
    fcntl = None
    import msvcrt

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


def redact_logged_url(url: str) -> str:
    """ログ・台帳・公開成果物へ残す URL から秘密鍵とプライバシーパラメータ（mailto/email）を伏せる。"""
    return redact_secret_url(url, include_privacy=True)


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


def is_proxy_host(url_or_host: str) -> bool:
    """機関プロキシ・認証基盤（EZproxy・OpenAthens・Shibboleth/学認等）のホストかを判定する純関数。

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
