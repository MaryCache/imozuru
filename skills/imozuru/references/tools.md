# 道具の詳細仕様とフォールバック手順

スクリプトは Python 3.10 以上の標準ライブラリだけで動く。外部コマンドはあれば使う。Windowsでは例の `python3` を `python` と読み替える（既定では `python3` がMicrosoft Storeのシムに取られて起動しない）。生成される次手順コマンドはプラットフォーム表記になる。標準出力と標準エラーはUTF-8固定。

## 目次

- [fetch.py の詳細仕様](#fetchpy-の詳細仕様)
- [ingest.py（ローカル保存資料の取り込み）](#ingestpyローカル保存資料の取り込み)
- [fetch.py で取れないときのブラウザ取得手順](#fetchpy-で取れないときのブラウザ取得手順)
- [chain.py（OpenAlex）の詳細と注意点](#chainpyopenalexの詳細と注意点)
- [scholar.py（複数オープン学術DB横断検索）と chain.py との使い分け](#scholarpy複数オープン学術db横断検索と-chainpy-との使い分け)
- [biblio.py（BibTeX / RIS・PRISMA-S 探索記録・ペイウォールキュー）](#bibliopybibtex--risprisma-s-探索記録ペイウォールキュー)
- [access.py（オプトイン: 公式 TDM API・機関ログイン済み専用ブラウザ取得）](#accesspyオプトイン-公式-tdm-api機関ログイン済み専用ブラウザ取得)
- [report.py / digest.py / dashboard.py / watch.py](#reportpy--digestpy--dashboardpy--watchpy)
- [Gear 2・3 のスクリプトの一覧](#gear-23-のスクリプトの一覧)

---

## fetch.py の詳細仕様

`scripts/fetch.py <sources_dir> <name> <url> [--no-fallback] [--wayback] [--origin <URL|不明>] [--published <YYYY|YYYY-MM|YYYY-MM-DD|不明>]`: ダウンロードして本物か確かめ、作業用フォルダで検査して通ったものだけを `sources_dir` へ移す。

- PDF: `.pdf` と `.txt` を保存する（`pdftotext -layout`・poppler か Xpdf。無ければ `pdfminer.six`）。Xpdf の `pdftotext` は日本語などの CID フォントの PDF を文字化けさせるため、`pdfminer.six`（か `pdf2txt.py`）があればそれを先に使い、Xpdf しか無く文字化けを検出した本文は保存せず `FAIL` にする（Issue #28）。
  - `fetch-log.jsonl` の `pdf_state` は、`binary_saved`（本体を保存）・`text_available`（本文を抽出できた）・`page_index_available`（ページ索引 `<名前>.pages.json` を書いた）の順に進む。`.pages.json` は付属の索引で、原文の本数にも内容ハッシュにも数えない（`dashboard.py` と `_core.py` と `imogui.py` が同じ計算にそろえている）。
  - 文字の層が無い PDF は `pdftoppm` と `tesseract` で OCR する。言語は tesseract の言語データに `jpn`・`jpn_vert` があれば英語に足し、環境変数 `IMOZURU_OCR_LANG` があればそれを使う（海外言語の例: `chi_sim+eng`、`kor+eng`、`deu+eng`、`fra+eng`、`rus+eng`、`ara+eng`）。
  - 読み取りの確信度が低いとき（言語データが合わず意味のない字の列になったとき）と、読めなかったページがあるときは OCR の結果を使わず、理由を添えて `FAIL` する。必要なコマンドが無いときは、足りないコマンドの名前を書いて `FAIL` する。
- HTML: `.md` を保存する。[ax](https://github.com/yusukebe/ax) があれば ax で、無ければ標準ライブラリで本文を文字にする（見出しや表の形は ax のほうが残る）。取得はいつも `fetch.py` 自身が宛先を確かめながら行い、ax には取ってきた HTML を渡して変換だけさせる。
  - 文字コードは BOM → UTF-8 → 宣言 charset → HTML の `lang` ヒントに基づく言語別コードページ（GB18030・Big5・CP949・CP1251・CP1252・CP1256 等）→ 汎用フォールバックの順で解決する。国際化ドメイン名（IDN）も Punycode 変換したうえで SSRF 検査と取得を行う。
  - HTML のページは User-Agent を変えて再取得を試み、PDF 本体が返ればそちらを残す（HAL はブラウザの User-Agent に閲覧用の HTML を返す）。
- YouTube: 字幕を `[分:秒] 文` の `.md` で保存する（`yt-dlp`・動画は保存しない）。既定では日本語・英語の手動字幕を先に試し、無ければ動画の元言語（`zh-Hans` のようにサブタグつきでも）の手動字幕、それも無ければ元言語の自動字幕を取る。特定言語を優先したいときは環境変数 `IMOZURU_YT_LANGS`（`zh-Hans,en` のような並び）で指定でき、字幕が複数あればその並び順で選ぶ（`all`・`live_chat` は指定不可）。動画の場所は行番号の代わりに時刻で指す（`sources/x.md [12:34]`）。
- PMC（`pmc.ncbi.nlm.nih.gov`）: 記事ページは captcha で取れないため、同じ本文を Europe PMC の全文 XML から取り、見出し・段落・図表の説明・文献を1つずつ1行にした `.md` にする（題名と書誌は冒頭の数行。Europe PMC に全文が無ければ `FAIL`）。
- 一時障害の再試行と公式 OA 補完: 一時障害（HTTP 429・503・504・タイムアウト）は `Retry-After` を尊重して最大2回までジッター付きで再試行する（400・401・403・404 等の恒久エラーは再試行しない）。`--no-fallback` が無ければ、明示的な DOI または PMCID を持つ学術 URL が失敗したときに Europe PMC 検索 API・OpenAlex Works API から DOI・PMCID が完全一致する公開版（JATS 全文 XML・OA PDF・HTML）を取り直す。補完で取得した経路は `fetch-log.jsonl` の `via`・`resolved_url` に残す。
- `--wayback`（オプトイン）: 本体が HTTP 404・410 のときだけ、Internet Archive の保存されたコピーを取り直す。問い合わせと取得は10秒・再試行なしで、既定では使わない。保存されたコピーは元のページと同じとは限らないため、`fetch-log.jsonl` の `via: wayback`・`resolved_url`・`wayback_timestamp` に取得元と保存時刻を残す。
- 画像ロック（`image_locked`、Issue #29）: HTML の本文が短く、本文に使う画像があるページは、短すぎる `FAIL` ではなく `image_locked` として `FAIL` にし、`fetch-log.jsonl` に `fail_kind: image_locked`・`handoff: vision_required`・`image_urls` を残す。文字では取れないため、`frontier.py record --outcome image_locked` でユーザー向けの引き継ぎの一覧へ送る。
- 宛先の許可（環境変数）: `IMOZURU_ALLOW_PRIVATE=1` は手元や内側の宛先を、`IMOZURU_ALLOW_FAKE_IP=1`（PR #26）は Clash・Surge などの Fake-IP が外のドメイン名を引く先の `198.18.0.0/15` を、ユーザーが明示して許すためのものである。後者はドメイン名を引いた結果がその帯域に当たる場合だけで、IP リテラルで書いた宛先は許さない。どちらも**エージェントは自分では設定しない**（`FAIL` の理由に出ても、外すかどうかはユーザーが決める）。
- FAIL 条件: 404・ログインの要求・ボット確認のページ（日英および中・韓・独・仏・西・葡・露・アラビア語の主要文言を含む）・短すぎる本文は `FAIL`（同じ名前の原文がすでにあれば、そのまま残る）。
  - 短さの下限は PDF が 3,000字、HTML が 1,000字。日本語・中国語・韓国語（ハングル）の字が3割を超える PDF は HTML と同じ 1,000字で判定する。
  - X は本文が取れないため取りに行かず `FAIL` とし、URL と検索役が拾った抜粋を（未確認）で `map.md` に残す。
- ファイル名規則: `<著者>-<年>-<短い題>`、arXiv は `arxiv-<番号>-<短い題>`。
- 一次出典と公開日の記録: `--origin` に二次資料から辿った一次資料の URL（ユーザー名・パスワードを含まない http(s) の URL）か「不明」を、`--published` に公開日（YYYY・YYYY-MM・YYYY-MM-DD・「不明」）を指定すると、`fetch-log.jsonl` の該当の行に `origin`・`published` として残る。英語表記の `unknown`（前後の空白・大文字小文字は問わない）は「不明」として受理し、「不明」で記録する。`--published` に YYYY-MM-DD を書くときは、2026-02-31 のように暦に無い日付を断る。指定しなかったときは、この2つのキーは行に入らない。制御文字や向きを変える字を含む値と、形の誤った値は、通信の前に標準エラーへ理由を出して終了コード 2 で止まる。`--origin=<値>` の形も使え、同じ指定の重複は使い方の誤りになる。

---

## ingest.py（ローカル保存資料の取り込み）

`scripts/ingest.py <sources_dir> (--file <path> [--name <name>] [--url <url>] [--origin <URL|不明>] [--published <YYYY|YYYY-MM|YYYY-MM-DD|不明>] | --inbox <dir>) [--short-ok] [--move-processed]`

ユーザーが自分のブラウザで保存したローカルの HTML・PDF・テキストを、サイズ上限・壁と確認画面の検査・LF 正規化・原子的保存を通して `sources/` へ取り込み、`fetch-log.jsonl` に `"via": "user-browser"` で記録する。HTML 先頭の `saved from url=` コメントや `.meta.json` サイドカーから元 URL を引き継ぐ。頁数や描画本文で本当に短いと確認した資料は `--short-ok` で取り込む（壁検査は維持される）。

一次出典（`origin`）と公開日（`published`）の検査は fetch.py と同じで、`fetch-log.jsonl` の記録も同じ形になる。`--origin`・`--published` は `--file` でだけ指定でき、`--inbox` と同時に指定すると引数の誤りになる（`--inbox` では各ファイルに添える `.meta.json` の `origin`・`published` に書く）。`--file` でも、入力ファイルの隣の `.meta.json`（`<ファイル名>.meta.json` か `<語幹>.meta.json`）を読み、引数の値を優先して合わせる（`--move-processed` では `.meta.json` も `_processed/` へ移る）。`.meta.json` の `origin`・`published` が空文字列・空白だけのときは未指定として扱う。引数の値は `.meta.json` の値より優先される。`.meta.json` の値が不正なときは取り込まずに `FAIL` し、引数の値が不正なときは引数の誤りで止まる。

---

## fetch.py で取れないときのブラウザ取得手順

有料や `FAIL` で取れなかった定番は「届かなかった」と書く前に、著者や研究室のページ・その分野のまとめサイト・元になった技術報告・大学のリポジトリ等の別置き場（海賊版サイトは使わない）を探す（2026-10-14 には、DTIC で 403 だった Mann & Thompson と Hovy の原典が SFU の RST サイトに置いてあった）。有料・ログイン・404 でない `FAIL` は次の3つのどれかに当てはまることが多く、届かなかったと書く前に使える道具で取り直すことを勧める。

1. 403 や JavaScript 描画の画面（本文が1字や数十字の `FAIL`）: **Playwright など本物のブラウザ**で開き、返った PDF か描画した本文を保存する（試行では学会の PDF の 403 と、大学のリポジトリの JavaScript の画面が取れた）。
   - サンドボックス明示: Playwright で開くときは、サンドボックスを明示して起動する（Python は `p.chromium.launch(chromium_sandbox=True)`、JavaScript は `chromium.launch({ chromiumSandbox: true })`）。Playwright の既定は `--no-sandbox` で、信頼できない外のページをサンドボックスなしで開くことになる。手元の Chrome があれば `channel="chrome"`（JavaScript は `channel: "chrome"`）を足してもよい。
   - サンドボックスつきで起動できない環境（Docker の root、user namespace を使えない Linux など）でも、`--no-sandbox` を足して開かない（CLI や MCP から起動するときも同じ）。起動できなかったことと理由をユーザーに伝え、下の「ユーザーのブラウザを操作できる道具」か、ユーザーに開いて保存してもらう手に切り替える。
2. 資料が本当に短い（1頁の要約など）: 「短すぎる」の `FAIL` は先に頁数や描画した本文で本当に短いかを確かめる。短いなら、壁検査を保ったまま `scripts/ingest.py --short-ok` で取り込み、原文の表に（短い資料）と書く。
3. Cloudflare などの確認画面: headless のブラウザでも通らない。**ユーザーのブラウザを操作できる道具**（DevTools をつなぐ MCP など）があれば、ユーザーに確かめてからそのブラウザで同じ URL を開き、確認画面が自然に通るのを待って転送先の URL を `fetch.py` に渡す。無ければユーザーに開いてローカルへ保存してもらい、`scripts/ingest.py` で検証付きのまま `sources/` へ取り込む。

どの道具で取ったものも `fetch.py` と同じ検査（PDF なら文字起こしの長さ、確認画面や壁のページでないか）を通してから `sources/` に置き、`fetch-log.jsonl` に取り方を書き添える。手元や内側の宛先へはブラウザでも取りに行かない。確認画面をすり抜ける細工はしない。

---

## chain.py（OpenAlex）の詳細と注意点

`scripts/chain.py find|refs|cites|author [--log <topic_dir> --round N]`: OpenAlex で引用と著者をたどる。`--log` を付けると出した一覧を `queries.jsonl` に足す。

- 無料枠と制限: 1日 1,000回まで無料の枠で、プリペイド残高が 0 なら超えても止まるだけ。**API キーや支払いの登録はしない**。
- 新しい論文: 出て1年ほどの論文は OpenAlex に引用の登録が追いついておらず、0件を返す（試行では出て1年以内の論文で `refs` も `cites` も 0件）。0件は「無い」ではない。後ろ（参考文献）へは保存した本文の参考文献の節を grep し（試行ではこれで目当ての論文が見つかった）、前（被引用）へは検索役に「`<題名>` を引いている論文」を探させる。
- 題名検索の注意: 題名で引くと別の記録や解説記事が出ることがあるため、`chain.py find` の候補を年と題で確かめてから、DOI で引く。
- 同名の著者（author）: `author` は名前の検索の1位を使うため、同名の別人の論文を返すことがある。出力の「`# 別の候補`」に別人の ID が並ぶため、所属と論文数で確かめ、違えば `chain.py author A…` で引き直す。
  - 古い論文ほど OpenAlex の著者の記録は当てにならない。著者の欄に ID が無い論文や、同名の何人もの論文を1人にまとめた記録がある（試行では、情報探索の Ellis の 1989 年の論文には ID が無く、1993 年の論文は所属が国際ポテトセンターで論文289本の記録に入っていた）。著者で追うときは所属先や本人のページにある論文の一覧を検索役に探させ、`chain.py author` の結果はその一覧と突き合わせる。

---

## scholar.py（複数オープン学術DB横断検索）と chain.py との使い分け

`scripts/scholar.py search <query> [--db openalex,crossref,pubmed,s2,arxiv,jstage,cinii | --preset bio|neuro|humanities|ja|all] [--year-from YYYY] [--year-to YYYY] [--limit N] [--oa-only] [--topic <topic_dir>] [--log --round N [--route R1]] [--timeout SEC] [--now ISO] [--json]`

- 役割分担: 1本の起点論文から前後の引用・著者をたどる操作は `chain.py`、キーワードで複数学術DBを一括検索して決定論的3段階重複除去（正規化 DOI / arXiv ID → PMID・PMCID・CRID → 12文字以上の正規化題名＋筆頭著者姓＋年）を行い `<topic_dir>/candidates.jsonl` に統一書誌を蓄える操作は `scholar.py` が受け持つ。`--log --topic <topic_dir> --round N` を付けると DB ごとの検索記録を `queries.jsonl` へ追記する。
- 環境変数（すべて任意・`os.environ` のみ参照）:
  - `IMOZURU_MAILTO`: Crossref・OpenAlex・PubMed の Polite Pool 連絡先メールアドレス。
  - `IMOZURU_OPENALEX_API_KEY`: OpenAlex の無料 API キー（無認証で HTTP 429 が出るときの安定化用）。
  - `IMOZURU_NCBI_API_KEY`: PubMed E-utilities のレート緩和用キー。
  - `IMOZURU_S2_API_KEY`: Semantic Scholar の `x-api-key` ヘッダ用キー。
  - `IMOZURU_CINII_APPID`: CiNii Research OpenSearch v2 の無料アプリケーション ID。未設定時は通信前に `skipped_no_appid` としてスキップし、申請不要の J-STAGE・Crossref・OpenAlex 等で検索を継続する。
- J-STAGE WebAPI 規約遵守: JST の規約（取得生データの24時間超保存禁止・商業利用時の事前申請）に従い、API の生応答 XML キャッシュは一切ディスクへ保存しない。商業目的で利用する場合はユーザー自身が JST へ事前申請を行う。
- 大学図書館DBカタログ（通信しない発見補助）: `scripts/scholar.py catalog [--query TEXT] [--route ROUTE] [--route-hint HINT] [--platforms] [--limit N] [--json]` は、大学図書館データベース一覧の426件（`references/db-catalog.json`。内訳は機関ブラウザ140・無料公開25・公式API候補6・手動のみ4・非論文251）と、出版社・プラットフォーム112系統の表（`--platforms`、経路データ34件は `references/publisher-routes.json`）を検索する。426件すべてに系統対応付け（`platform_family`）・経路（機関ブラウザ106・無料公開56・手動256・未対応8）・本文経路・理由が付いており、系統には検索URL・本文URL・PDF URLテンプレートと検証状態（verified_official／verified_observed／unverified）が付く（manual-only系統にはPDFテンプレートを持たせない）。契約有無は保証しない。`scripts/scholar.py search-url --platform NAME --query TEXT [--plain]` はユーザーのブラウザ用の検索URLを作るだけで開かない。安定したディープリンクが無いDB（Web of Science、Scopus、Gale、国内新聞DB等）は `supported: false`（終了コード3）を返し、一覧または入口URLから入って手で検索する。機関プロキシ経由URLはユーザーが設定する `IMOZURU_PROXY_TEMPLATE`（例 `https://ezproxy.example.ac.jp/login?url={url_encoded}`）で組み立て、特定機関のドメインはコードに埋め込まない。
- 機関プロファイル（所属に依存しない DB 設定）: カタログ426件・112系統は「どの機関でも使える DB の辞書」であり、自分の機関で契約している範囲は利用者が JSON で定義する。`scholar.py catalog` / `search-url`、`biblio.py route`、`access.py status` / `fetch` は `--institution-profile FILE [--institution ID]`（または環境変数 `IMOZURU_INSTITUTION_PROFILE_FILE` と `IMOZURU_INSTITUTION_ID`）で機関を指定でき、指定時はその機関で利用可能な DB・系統だけを対象に経路を返す（含まれない系統は機関経路・公式 TDM 段を作らず、無料 OA と手動 inbox のみ。`access.py fetch` は `not_at_institution` としてキューへ残す）。未指定時は従来どおり全426件・112系統。複数機関は `profiles` 配列に並べ、`default` か `--institution` で切り替える。自分の機関の DB リストから作る手順: (1) 図書館のデータベース一覧で契約 DB を確認する、(2) `scholar.py catalog --platforms --json` で系統 id を引いて `platforms` に列挙するか、カタログ題名を `databases` に列挙する（題名に `entry_url` を付けると入口 URL を上書きできる。`entry_url_overrides` でも可）、(3) カタログに無い DB は `custom_databases` に `{title, platform_family, entry_url}` で追加する、(4) プロキシは図書館案内の形式で `proxy_template` に書く（EZproxy は `https://ezproxy.example.org/login?url={url_encoded}`、OpenAthens は `https://go.openathens.net/redirector/example.org?url={url_encoded}` の形。`{url_encoded}` は符号化して入り、`{url}` もクエリ内や `&`・`#` を含む場合は安全のため符号化される）。`databases` / `platforms` / `custom_databases` のいずれも書かなければプロキシだけの設定として全件が対象になる。manual-only 分類はプロファイルで弱められない（独自 DB で `manual_only: false` にしても系統が manual-only なら手動のみ）。サンプル（架空の機関・プレースホルダのみ）:

  ```json
  {
    "default": "my-library",
    "profiles": [
      {
        "id": "my-library",
        "name": "My Library",
        "proxy_template": "https://ezproxy.example.org/login?url={url_encoded}",
        "platforms": ["ebscohost", "proquest", "web_of_science"],
        "databases": [
          {"title": "ACM Digital Library", "entry_url": "https://example.org/db/acm"}
        ],
        "custom_databases": [
          {"title": "Example Local Database", "platform_family": "gale",
           "entry_url": "https://example.org/custom-db"}
        ],
        "entry_url_overrides": {"JSTOR": "https://example.org/db/jstor"}
      },
      {"id": "other-library", "name": "Other Library",
       "proxy_template": "https://go.openathens.net/redirector/example.org?url={url_encoded}",
       "platforms": ["scopus"]}
    ]
  }
  ```
- 秘密マスク: URL クエリ内の `api_key`・`appid` 等は記録・エラー出力前に `_core.redact_secret_url()` で `[REDACTED]` に置換される。

---

## biblio.py（BibTeX / RIS・PRISMA-S 探索記録・ペイウォールキュー）

- `scripts/biblio.py export <topic_dir> [--format bib|ris|both] [--scope saved|candidates] [--out-dir <dir>] [--json]`: 外部通信を一切行わず、`bibliography.bib` と `bibliography.ris` を TeX コマンド注入・RIS 改行タグ注入を無害化した UTF-8 で出力する。
- `scripts/biblio.py prisma <topic_dir> [--now ISO] [--json]`: 正本ログ（`queries.jsonl`・`candidates.jsonl`・`fetch-log.jsonl`・`sources/`）から PRISMA-S 16項目準拠の `prisma-s.json` と `prisma-s.md` を機械集計し、件数恒等式（DB生ヒット合計 − 重複除去数 ＝ DBユニーク候補数）を自己検査する。
- `scripts/biblio.py queue <topic_dir> [--proxy-template URL_TPL] [--now ISO] [--json]`: 未取得の有料壁・失敗文献を `paywall-queue.json` にまとめ、`<topic_dir>/inbox/<stem>.meta.json` 雛形を出力する。機関プロキシ（`IMOZURU_PROXY_TEMPLATE` または `--proxy-template`、例 `https://ezproxy.example.ac.jp/login?url={url_encoded}`）の URL はローカル閲覧用の `paywall-queue.json` にのみ記録し、`.meta.json`・`fetch-log.jsonl`・`.bib`/`.ris`・`prisma-s.md` には正規 DOI URL のみを残すため所属機関ドメインが公開成果物へ漏れない。

- `scripts/biblio.py route [--doi DOI] [--url URL] [--title TITLE] [--db NAME] [--oa-url URL ...] [--topic-dir DIR] [--name NAME] [--write-queue] [--now ISO]`: DOI・URL・題名・DB名（426件カタログ題名の完全一致・部分一致も可）から取得ルート計画JSONを作る（通信しない）。`steps` は原則 無料OA（`fetch.py`）→ 公式TDM（`access.py`）→ 機関ブラウザ（`access.py`）→ 手動inbox（`ingest.py`）の順で、各段にコマンドと `requires_user_opt_in` が付く。`env_vars` は有無だけを示し値は出さない。`queue_item` の `proxy_url` は機関プロファイル（または `IMOZURU_PROXY_TEMPLATE`）設定時のみ入り、manual-only では常に入らない。`--write-queue` で `paywall-queue.json` へ冪等追記し `.meta.json` 雛形を作る。対応外・境界拒否（海賊版ホスト、内側宛先、認証情報入りURL等）は終了コード3で `route_type: "unsupported"` のJSONを出す。`biblio.py queue` の各項目にも `route_type`・`platform_id`・`manual_only` が付き、manual-only 項目には機関プロキシURLを入れない。
- プラットフォームと主経路: 公式TDMは Elsevier/ScienceDirect、Springer Nature、Wiley とそのインプリント Nature・Cell Press のみ（`publisher_tdm`）。SAGE、IEEE Xplore、ACM DL、RSC、APS、BMJ、EBSCOhost、ProQuest、JSTOR、Web of Science、Scopus は機関ブラウザ（`institutional_browser`）。Taylor & Francis、Oxford Academic、Cambridge Core、ACS、IOP、AIP、Science/AAAS、NEJM、Gale と国内契約DB（日経テレコン、朝日新聞クロスサーチ、ヨミダス、毎索、メディカルオンライン、医中誌Web、JDreamIII）は manual-only（`manual_inbox`）で、公式APIが無いか自動取得・系統的ダウンロード・AI利用が規約で制限されるため自動取得経路を作らず、OA版取得と手動保存のみ。PubMed/PMC、CiNii、J-STAGE、arXiv、PNAS は `oa_fetch`。索引・集約DBは本文を持たないため、DOIを特定して `route --doi` で出版社経路へ回し直す。SAGE・Oxford の本文AI利用は別途ライセンス・明示許可が要る旨、IEEE 公式APIの全文はOA分のみである旨が計画の `warnings` に出る。

---

## access.py（オプトイン: 公式 TDM API・機関ログイン済み専用ブラウザ取得）

パスワード・MFA コード・日常ブラウザの Cookie 復号に一切触れず、ユーザー本人の正規契約範囲だけで全文と論文誌書誌を取得する任意層である。`access-config.json` が無い、または未承認のトピックでは1バイトも通信せず終了コード 3 で停止する（fail-closed）。

1. トピック単位の明示オプトイン（ユーザー専用操作・初回のみ）:
   - `scripts/access.py init-config <topic_dir> [--allow-tdm-api --i-accept-terms] [--allow-browser-session --i-accept-terms] [--max-browser-fetches N] [--overwrite]`（`--allow-tdm-api` または `--allow-browser-session` を有効にする場合は `--i-accept-terms` の明示指定が必須。未指定時は設定を書かず終了コード 2 で拒否する）。
   - `access.py init-config --i-accept-terms` と `access.py login` はユーザー自身が利用規約を確認した上で手動実行するユーザー専用操作であり、エージェントは自動実行しない（`IMOZURU_ALLOW_PRIVATE` と同じ境界）。
   - `scripts/access.py status <topic_dir> [--profile NAME] [--profile-dir DIR] [--json]`（環境変数の生値は出さず設定有無の真偽値のみ表示）。
2. 層2B 出版社公式 TDM API（`--allow-tdm-api`）:
   - 対応環境変数: Elsevier は `IMOZURU_ELSEVIER_API_KEY`（任意で `IMOZURU_ELSEVIER_INSTTOKEN`。PDF 取得時は `X-ELS-Status`・プレビュー文言・ページ数を検証し、未契約1ページ目プレビューを全文として保存せず次経路へ降格する）、Springer Nature は `IMOZURU_SPRINGER_OA_API_KEY` / `IMOZURU_SPRINGER_TDM_API_KEY`（返却 JATS XML 内の `<body>` 実在を検査し、空殻応答は拒否）、Wiley は `IMOZURU_WILEY_TDM_TOKEN`（`onlinelibrary.wiley.com` への 302 転送時にトークンヘッダを自動剥離し、10秒間隔レートを厳守）。
3. 層2A 機関ログイン済み専用永続ブラウザ（`--allow-browser-session`）:
   - `scripts/access.py login [--url URL] [--profile NAME] [--profile-dir DIR]`: OS のユーザー専用状態領域（`<state_root>/imozuru/browser-profiles/<name>`、環境変数 `IMOZURU_BROWSER_PROFILE_DIR` 指定時も `default` を含め `<base>/<name>` に統一。POSIX は `0700` と所有者一致を検証、Windows は `icacls` 本人限定 ACL、`<research_dir>`・トピック・リポジトリ内パスは拒否）で可視ブラウザを起動し、作成時に識別印 `.imozuru-browser-profile` を配置する。既定の `--profile default` で学認（GakuNin）・Shibboleth・OpenAthens 等の SSO セッションを出版社横断で共有でき、複数所属を使い分ける場合のみ `--profile <name>`（`[A-Za-z0-9_-]{1,32}`）で切り替える。セッション破棄は `scripts/access.py logout [--profile NAME]` で権限・所有者・識別印を全検証した上で物理削除できる（同一 OS ユーザー権限で動くマルウェアからは OS 境界上防御できない点に留意する）。
   - `scripts/access.py fetch <topic_dir> (--doi DOI [--name NAME] | --url URL [--name NAME] | --from-queue) [--no-browser] [--max-items N] [--profile NAME] [--profile-dir DIR] [--json]`
   - 安全境界とリダイレクト・記録防御: Playwright は Pipe 接続＋`chromium_sandbox=True`＋`service_workers="block"` を強制し、`--remote-debugging-port` と `--no-sandbox` フォールバックは絶対に行わない。コンテキスト生成時に WebSocket 遮断（`route_web_socket`）を張り、ページ遷移・通信は `_route_interceptor` が永続許可キャッシュを使わず毎回 DNS 解決を検査した上で `route.fetch(max_redirects=0)` により `3xx` の `Location` を解決・検証し、安全な場合のみ `route.fulfill(response=resp)` で返して全 hop を検査する（`route.fetch` 例外時や不正宛先は即 `route.abort()`）。`fetch_pdf` も `max_redirects=0` で最大8 hop を自前追跡し、オリジン変化時に `Referer` と認証系ヘッダを剥離し、着地後・保存前に `final_url` を再検査する。なお、ブラウザ側の実際の通信先解決（Chromium 自身の DNS 解決）と Python 側の事前 DNS 解決検査の間には原理上の TOCTOU 差が残り得るため、OS サンドボックス・プロファイル隔離・全 hop 検査を併用する。
   - 出版社分類の強制: `fetch` は無料OA段の後、プラットフォーム表（`_core.py`）で manual-only と分類された出版社・ホストへのTDM／機関ブラウザ取得を拒否し、キューへ `manual_only` 理由で残す（全件が manual-only なら終了コード3）。SAGE・Oxford のAI利用警告と IEEE のOA限定注記は結果の `warnings` に付く。`status --json` の `platform_routes` は系統ごとの主経路・manual-only・TDM環境変数の有無（真偽値のみ）・警告を示す。
   - メタデータ回収・停止制御・非漏洩: 着地ページの `citation_*`・Dublin Core・JSON-LD から DOI 完全一致を検証して論文誌情報を `candidates.jsonl` へ回収し（汎用 `pdf_links` フォールバック時は抽出本文中の要求 DOI 一致も検査）、1実行上限（既定10・最大25）と同一ドメイン・DOI プレフィックス単位学習ホストの 8〜15 秒待機を守る。CAPTCHA・SSO ログイン切れ検知時は出版社対応表の有無に関わらず同一実行ループを即停止（`break`・終了コード 3）する。また、DOI 非含有のプロキシ URL は `fetch-log.jsonl` / `candidates.jsonl` で「不明」扱い（着地 DOI 取得時のみ昇格）とし、`resolved_url` からはクエリ・フラグメントおよびプロキシ・IdP・一時 CDN ホストを除去する。Playwright 未導入・GUI 不在・サンドボックス起動不可・契約外（`not_entitled`）時は `biblio.py queue` → `<topic_dir>/inbox/` 手動保存 → `scripts/ingest.py <sources_dir> --inbox <inbox_dir> --move-processed` へ縮退する。

---

## report.py / digest.py / dashboard.py / watch.py

- `scripts/report.py <topic_dir> [--check] [--strict-paper-check]`: `extracts.json` の抜き書きを原文と照合し、合えば `report.html` にする。`--check` は照合だけ。
  - 引用の下に一次出典を「一次出典」として表示する。引用の `origin`（`extracts.json`）があればそれを、無ければ `fetch-log.jsonl` の `origin` を使う。表示するのは http(s) の URL か「不明」だけで、「不明」なら「一次出典: 不明」と出し、元のページと同じ URL のときは何も出さない。`published` は読み込むが、ページには表示しない。
- `scripts/digest.py add <topic_dir> [--round N] [--by 誰]`: 標準入力の JSON（検索語ごとのヒット）を `queries.jsonl` に足す。
  - ヒットに保存されるのは `title`・`url`・`also` だけで、ほかのキーは捨てられる。
  - 記録ごとに、探索ルートの id を文字列で `route` に、探したが無かった場所を `deadends`（`[{"where": "…", "query"?: "…", "note"?: "…"}]`。`where` は必須）に付けられる。指定したときだけ保存し、空白だけの `route` は保存しない。形が誤っていると、理由を標準エラーへ出して終了コード 1 で止まり、その回の記録は1件も保存しない。
  - `digest.html` には、検索語の横にルートが、調査記録の末尾に「見つからなかった場所（行き止まり）」の一覧が出る。どちらも無い記録では、従来と同じページになる。
- `scripts/digest.py <topic_dir> [--check] [--strict-paper-check]`: `digest.json` の解説の引用を原文と照合し、合えば検索の記録と合わせて `digest.html` にする。
- `scripts/dashboard.py [research_dir] [--runs runs.md]`: 調査の保存先（既定 `~/research`）を走査して、調べものの履歴のページ `index.html` を作る。ホームには区切った理由・原文を取得した媒体・たどった周の数の集計を表示し、左の一覧から各調査の詳細（論点・周・原文・文書へのリンク）を開ける。数字はフォルダの記録から数え、記録の無い所は「記録なし」と出す。文書の欄には、各調査に `insight.html`（洞察レポート。先頭に並ぶ）と `insight.md` があればそれも出し、束（`--bundle`）と配信（`--serve`）の対象にも入る。
- `scripts/dashboard.py [research_dir] --bundle <dir>`: 履歴のページと各調査の文書（洞察レポート `insight.html`・`insight.md`、詳細レポート、抜き書き、`prisma-s.md`、`map.md`、`log.md`）だけを `<dir>` に写す。原文（`sources/`）や内部台帳（`candidates.jsonl`・`paywall-queue.json`・`access-config.json`）は写さない。入れたファイルの一覧を出す。出力した束（バンドル）には原文からの引用が入るため、公開の場所へは置かない。スマホで見る載せ方は検討中（下書き）。
- `scripts/watch.py add|list|check`: RSS / Atom フィードを監視し、前回からの新着を出す。検索を使わないため費用はかからず結果も揺れない。`DOCTYPE`・`ENTITY` を含むフィードは安全のため読まない。フィードの指定先（URL 等）にタブや改行が含まれる場合は追加しない。

---

## Gear 2・3 のスクリプトの一覧

Gear 1 は上の6本だけで進む。次の表のスクリプトは、昇格したときに読む `references/gear2.md`・`references/gear3.md` に実コマンドの手順があり、引数は各スクリプトの `--help` と一致させている。

| スクリプト | サブコマンド | 手順の文書 |
|---|---|---|
| `scripts/corpus.py` | `rebuild`・`states` | `references/gear2.md` |
| `scripts/jobs.py` | `init`・`commit`・`read`・`list` | `references/gear2.md` |
| `scripts/frontier.py` | `init`・`next`・`lease`・`record`・`gen`・`thaw`・`entity`・`issue`・`escalate`・`probe`・`brief` | `references/gear2.md` |
| `scripts/adapter.py` | `init-config`・`status`・`resume`（Gear 2）、`audit-external`（Gear 3） | `references/gear2.md`・`references/gear3.md` |
| `scripts/ledger.py` | `init`・`add-fact`・`tombstone-fact`・`add-derived`・`tombstone-derived`・`add-prediction`・`add-assumption`・`add-rival`・`verify` | `references/gear3.md` |
| `scripts/article.py` | `check`・`compile` | `references/gear3.md` |
| `scripts/experiment.py` | `approve`・`run-t0`・`run-t1`・`run-t2`・`verify` | `references/gear3.md` |
| `scripts/audit.py` | `premise`・`pack`・`verify-pack`・`blind-generate`・`blind-grade`・`open-test`・`verdict` | `references/gear3.md` |
| `scripts/view.py` | `build` | `references/gear3.md` |
| `scripts/premises_watch.py` | `propose`・`approve`・`reject`・`pause`・`list`・`check`・`escalate`・`dismiss` | `references/gear3.md` |

- `scripts/_core.py` は、宛先の検査・出典の正規化・引用の照合・`sources/` のハッシュ・原子的な書き込みを集めた共通部品で、コマンドではない。段階ロードの上限 `DOC_BUDGETS` とギアごとのゲートの上限 `GEAR_GATE_CAPS`・`GEAR_GATES` もここにあり、`tests/test_docs.py` が文書の大きさを数える。
- 終了コードは、多くのスクリプトで 0 が成功、1 が検査か入力の失敗、2 が引数の使い方の誤りである。`frontier.py` と `adapter.py` の 3 は「決まりにより断った」、`experiment.py` の 3 は T1 の承認が無いこと、4 は T2 の隔離が無いことを表す。
- `IMOZURU_ALLOW_PRIVATE=1` と `IMOZURU_ALLOW_FAKE_IP=1` は、上の `fetch.py` の節のとおりユーザーだけが設定し、エージェントは自分では設定しない。
- `scripts/paper_check.py check|status|verify-topic <topic_dir>`: 論文データの決定論整合性検査と `paper-checks.json` 記録（仕様は `references/paper-check.md`）。
