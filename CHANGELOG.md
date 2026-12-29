# 変更履歴

imozuruのバージョンごとの変更を記録します。
書式は [Keep a Changelog](https://keepachangelog.com/ja/1.1.0/) に、バージョン番号は [セマンティック バージョニング](https://semver.org/lang/ja/) に沿っています。

プラグインの `plugin.json` にバージョン番号を書いています（2.1.0から）。
使っている人へ更新が届くのは、この番号を上げたリリースのときだけです。
日々の直しは `dev` の枝に入れ、リリースのときに `main` へ合わせて、gitのタグ（`v2.1.0` など）とGitHubのリリースを付けます。
2.0.0までは番号を書いておらず、mainにコミットが入るたびに更新が届いていました。

## [未公開]

## [3.2.1] - 2026-12-29

### 修正

- `skills/imozuru/scripts/paper_check.py` の `--composition-cols ratio:...` において、整数表記の `0` や `1` が混在した際に許容誤差が 100% 超へ膨張して構成比超過を素通りする不具合を修正しました。比率スケールでは小数表記セルの最小桁（全セル整数の場合は許容誤差 0）を用いるようにしています。
- `skills/imozuru/scripts/paper_check.py` で DOI 未解決時に `--audit-feed` を指定した場合、照合を行っていないにもかかわらず `checked_items` と表示行へ「既存監査台帳照合」と記録される不具合を修正し、警告を出して未照合として扱うようにしました。
- `skills/imozuru/scripts/paper_check.py` の `_decode_xml_bytes` で UTF-32 LE の BOM 判定が UTF-16 LE の後ろにあり到達不能だった順序を修正しました。
- `skills/imozuru/scripts/fetch.py` の `normalize_doi` が末尾の均衡閉じ括弧 `)` を削って有効な DOI を破損させる不具合を修正し、あわせて ASCII 数字 `[0-9]` 制約と制御文字の拒否を追加しました。
- `skills/imozuru/scripts/fetch.py` の `_TextExtractor` で `<header>` などに未閉じの `<a href>` がある場合に後続 `<main>` 本文が破棄される不具合を修正し、`<main>` 開始・新規 `<a>`・終了時に未閉じリンクをフラッシュするようにしました。

## [3.2.0] - 2026-12-29

### 修正

- `references/output-formats.md` の extracts.json の形に、`scripts/report.py` が受け付けてページに表示する `context_note` を書き足しました。これまでは形の説明に無く、使われないままになっていました（#32）。
- Windows で生成される次手順コマンドの先頭を `python` 表記にしました（既定では `python3` が Microsoft Store のシムに取られて起動しないため。実行中インタプリタからプラットフォーム表記を決めます）。ドキュメント例の読み替えも明記しました。全 CLI の標準出力・標準エラーを UTF-8 に固定し、日本語ロケール（cp932）で `--json` をリダイレクトしたときの文字化けを防ぎます。manual-only のキュー項目には `manual_only` フラグと手動 inbox 用である旨の注記を付け、キューに入れられない場合はその旨を明示します（#33）。

### 追加

- 学術論文を根拠に採用する際の決定論的データ整合性チェッカー `skills/imozuru/scripts/paper_check.py` と手順書 `skills/imozuru/references/paper-check.md` を追加しました。生データ公開有無・定番シード乱数列（NumPy `PCG64`/`RandomState`・R・MATLAB）一致・小数部4桁以上の重複・3点中点/隔点補間・スケーリングコピー・GRIM等の算術整合とファイル重複・既存監査台帳/公式撤回照合を検査して `paper-checks.json` へ記録し、外部検証CLI [mekiki](https://github.com/sahenjp/mekiki) が導入済みの環境では形式証明付き検査結果も自動で合流させます。`report.py`・`digest.py` は必須欄 `データ整合性` を出力し、`異常あり` データの現役根拠採用を `ledger.py verify` とともに機械阻止します。
- 大学図書館のデータベース一覧（426件）と出版社・プラットフォーム34系統への取得ルートを既存道具へ組み込みました。`scholar.py catalog|search-url` がカタログ検索と検索URL生成、`biblio.py route` が無料公開版・公式TDM・機関ブラウザ・手動取り込みの順の取得計画（通信なし）とキュー連携、`access.py` が manual-only 出版社の自動取得拒否とAI利用警告の付与を受け持ちます。機関/TDM経路は既存の本人オプトインを前提とし、自動取得が規約上できないものは手動のみとして明示します。426件すべてへ系統対応付けと経路・本文経路・理由を付け、プラットフォーム表を112系統へ拡張して検索・本文・PDF URLテンプレート（検証状態つき）と機関プロキシ経由URL組み立てを追加しました。`access.py` はPDF検出・保存前検証・ログイン/抄録のみページの失敗判定を系統横断で堅牢化しました。詳細は `skills/imozuru/references/tools.md`（#33）。

## [3.1.0] - 2026-12-15

### 追加

- 7つのオープン学術DB（OpenAlex・Crossref・PubMed・Semantic Scholar・arXiv・J-STAGE・CiNii Research）を1コマンドで横断検索する `skills/imozuru/scripts/scholar.py` を追加しました。
  - 分野別プリセット（`--preset bio|neuro|humanities|ja|all`）・年代フィルタ・OA限定フィルタ・決定論的3段階重複除去（正規化DOI/arXiv ID → PMID・PMCID・CRID → 正規化タイトル＋筆頭著者姓＋年）を備え、`candidates.jsonl` と `queries.jsonl`（`--log`）へ記録します。
  - 単一DBの一時エラーやレート制限、`IMOZURU_CINII_APPID` 未設定時でも他DBを止めずに縮退継続し、URLクエリ内の秘密パラメータおよび連絡先メールアドレス（`mailto=`・`email=`）をログ記録前にマスクします。
- 外部通信なしで書誌・探索記録・未取得キューを機械生成する `skills/imozuru/scripts/biblio.py` を追加しました。
  - `export`: `candidates.jsonl` または検証済み保存原文からBibTeX（`bibliography.bib`）とRIS（`bibliography.ris`）をインジェクション無害化済みUTF-8で書き出します（DOI・URLはそのまま保持）。
  - `prisma`: `queries.jsonl`・`candidates.jsonl`・`fetch-log.jsonl`・`sources/` からPRISMA-S 16項目準拠の `prisma-s.md` と `prisma-s.json` を生成し、件数恒等式を自己検査します。
  - `queue`: 無料OAで未取得の有料文献を `paywall-queue.json` と `inbox/<stem>.meta.json` 雛形へ出力します（既存の `.meta.json` は既定で保護し、`--overwrite-meta` で上書き可能）。機関プロキシURLテンプレートはローカル閲覧用の `paywall-queue.json` にのみ記録し、公開成果物へは正規DOI URLのみを残します。
- 本人契約の範囲で論文全文と論文誌の書誌情報を取得する独立オプトイン拡張 `skills/imozuru/scripts/access.py` を追加しました（コア層からの逆依存なし）。
  - 既定は全経路閉鎖（fail-closed）であり、利用規約を確認したユーザーが手動で `init-config --i-accept-terms` を実行したトピックだけで動作します（`init-config --i-accept-terms` と `login` はエージェントからは実行しないユーザー専用操作）。
  - 公式TDM API（Elsevier・Springer Nature・Wiley）に対応し、未契約1ページ目プレビューや空殻XMLを全文として保存せず次経路へ降格します。
  - 機関SSOログイン済みの専用永続ブラウザ（Playwright、`--profile`・OSユーザー限定権限と所有者検証・識別印 `.imozuru-browser-profile` 検証つき `logout`）に対応し、OSサンドボックス有効・Pipe通信・Service Worker無効化・WebSocket遮断・リダイレクト全hopの宛先再検査・オリジン変化時の認証ヘッダ剥離を強制します。海賊版サイト接続・ペイウォール迂回・CAPTCHA自動突破・日常ブラウザへのデバッグポート接続は行わず、CAPTCHAやログイン切れを検出した時点で即停止します。
  - 取得したPDFと本文は既存の `fetch.py` の検証と来歴記録を経て `sources/` へ合流します。
- `_core.py` に秘密・プライバシーURLマスク（`redact_secret_url`・`redact_logged_url`）、出版社判定（`publisher_hint`）、海賊版ホスト判定（`is_pirate_host`）、機関プロキシホスト判定（`is_proxy_host`）の共通純関数を追加しました。
- `tests/test_v31_core_w1.py`・`test_v31_scholar_w2.py`・`test_v31_biblio_w3.py`・`test_v31_access_tdm_w4.py`・`test_v31_access_browser_w5.py`・`test_v31_e2e_w6.py` を追加しました（新規76テスト、実Playwright統合テストを含む）。

### 変更

- `skills/imozuru/scripts/chain.py` で、環境変数 `IMOZURU_MAILTO` が設定されている場合に検証済みメールアドレスを `User-Agent` へ任意反映するようにしました。
- `skills/imozuru/scripts/dashboard.py` の文書一覧（`DOC_FILES`）に `prisma-s.md`（PRISMA-S探索記録）を追加し、トピック詳細・束書き出し（`--bundle`）・配信対象へ含めました（内部の記録・設定ファイルは束から除外）。
- `skills/imozuru/SKILL.md`（8,000バイト未満を維持）・`skills/imozuru/references/gear2.md`・`skills/imozuru/references/tools.md`・`README.md`・`README.en.md` を 3.1.0 の学術DB横断および本人契約ベース取得へ同期しました。

## [3.0.0] - 2026-12-11

### 追加

- `skills/imozuru/LICENSE` に MIT License を同梱し、`SKILL.md` の frontmatter に `license: MIT` を追加しました。APM や手動で `skills/imozuru/` だけをコピーしたときも、ライセンス文が一緒に配布されるようにします。
- 探索の `imozuru` と統合・洞察の相棒スキル `imogui` の2枚看板構成と、3段階ギア（Gear 1・Gear 2・Gear 3）の段階ロード文書（`skills/imozuru/references/gear1.md`・`gear2.md`・`gear3.md`）を追加しました。
  - `skills/imozuru/SKILL.md` と `skills/imogui/SKILL.md` の両方を 8,000 バイト未満（Codex 互換）へ収め、機械ゲート上限を `1 / 4 / 9`（`_core.py` の `GEAR_GATE_CAPS`・`GEAR_GATES`）に固定しました。
  - ワークスペースを不変原文（層1）・可変探索と台帳（層2）・標準 Markdown 原稿（層3）・生成ページと監視（層4）の4層へ整理しました。
- 探索ルートと検索役の掘り方をまとめた `skills/imozuru/references/search-routes.md` を追加しました。
  - 検索語より先に答えが載っている場所を6つの問い（R1〜R6）で決め、本文を開いて2階層まで掘り、二次資料は一次資料の URL（`origin`）まで遡ります。行き止まり（`deadends`）の引き継ぎ・鮮度確認・反証探索も組み込みました。
- `fetch.py`・`ingest.py`・`digest.py`・`report.py`・`chain.py` を強化しました。
  - `fetch.py`・`ingest.py`: `--origin` と `--published` を追加し、`fetch.py` に HTTP 404・410 時の Internet Archive 保存コピー取得（`--wayback`）、Xpdf `pdftotext` の日本語 PDF 文字化け検出と `pdfminer.six` 優先切替およびページ索引（`.pages.json`・`pdf_state` 記録、#28）、本文が画像中心のページの `image_locked` 判定と `handoff` 出力（#29）、および `IMOZURU_ALLOW_FAKE_IP=1`（`198.18.0.0/15` に解決されるドメイン名のみ許可・IP リテラル不可、#26・eightman999 さんの提案）を追加しました。
  - `digest.py add` に `route` と `deadends`、`report.py` に引用下の一次出典表示、`chain.py` に `--log <topic_dir> --round <周>` を追加しました。
- Gear 2（深い探索）向けスクリプト群を追加しました。
  - `scripts/corpus.py`: `fetch-log.jsonl` と `sources/` の実ファイルから URL を4状態（`candidate`・`opened_unverified`・`fetch_attempted`・`saved_verified`）で索引化し、内容ハッシュと来歴を照合します。
  - `scripts/jobs.py`: 探索試行を `jobs/<job_id>/<attempt_id>/` の不変ディレクトリへ原子的に記録します。
  - `scripts/frontier.py`: 決定的枝選択（`next`）・依頼文生成（`brief`）・貸出と観測記録（`lease`・`record`）・予測封印（`seal-prediction`）・空振り3分類と解凍（`thaw`）・別角度の枝生成（`gen`）・総覧記事からの未検証対象抽出（`entity`）・独立2経路の飽和プローブ（`probe`）・昇格判定（`escalate`）を提供します。飽和プローブ収束かつ独立一次根拠2系統以上で、統合依頼・照合済み反証・2系列以上の測定があれば確認待ちせず Gear 3 へ自動昇格します（`init --no-auto-gear3` で抑止可能）。
- 相棒スキル `skills/imogui/` と Gear 3（洞察・監査・出力）向けスクリプト群を追加しました。
  - 単一トピックの主力として、`scripts/ledger.py`（事実・有理数／`Decimal` 派生式・予測封印・前提・対立説明、`verify --json` 対応）、`scripts/article.py`（標準 Markdown 原稿 `article.md` の引用・数値と単位・対立説明・内部語漏れ・`chart` 検査）、`scripts/experiment.py`（T0/T1/T2 実験ノード・AST 数値リテラル検査、`verify --json` 対応）、`scripts/audit.py`（前提監査・乱数 nonce と植えた誤りの監査パック・4問選択式盲検・高優先反証課題の4状態終結・最終判定再導出）、`scripts/view.py`（LLM 非呼び出しのエディトリアル `view.html` 生成・上限超過証跡の `view-audit.html` 分離・既存 HTML 非上書き、急ぎ向けの軽量 `--gear 2` モード対応）、`scripts/adapter.py`（任意の並列回収と許可トピック限定の外部異系統 CLI 監査）、`scripts/premises_watch.py`（承認制の前提変化監視 `watch-premises.jsonl`）を提供します。
  - 複数トピック横断と棚管理として、ゼロ依存の `skills/imogui/scripts/imogui.py`（`init`・`check`・`build`・`catalog`・`shelf`）を提供します。物理フォルダを動かさずに `shelf.json` の階層棚と `insights/<slug>/` の横断洞察（10の機械検査・`stale` 検知）を管理でき、`skills/imogui/` 単独コピー時のフォールバックとしても動作します。
- `dashboard.py` に `imogui` 側の閲覧導線（`view.html`・`view-audit.html`・`insight.html`・`article.md`・`insight.md` の表示・束書き出し・配信、単一トピックでの `view.html` 優先、原文更新バッジ）、サイドバー上部の円形切替ボタンと虫食いロゴ、ズーム包含円図譜による知識の地図（`shelf.json` 連携）、およびカスタムスクロールバーを追加しました。
- 各モジュールの単体・統合・逆境・文書契約テスト群（`tests/test_imogui.py`・`tests/test_v3_search.py`・`tests/test_*_w*.py`・`tests/test_docs.py`）を追加しました。

### 変更

- 開発用のスクリプト `make_textures.py` と `make_guide_shots.py` を、`skills/imozuru/scripts/` からリポジトリ直下の `tools/` へ移しました。
- `README.md`・`README.en.md`・`skills/imozuru/SKILL.md`・`skills/imogui/SKILL.md`・`references/`・`.claude-plugin/{plugin,marketplace}.json` を 3.0 の2枚看板構成へ同期しました。
- 配布物のコメント・評価データ・試験から個人的な経緯や固有スキル名の記述を整理しました。

### 修正

- 文字コードを指定せずにテキストを読み書きする箇所を `encoding="utf-8"` へ統一し、`EncodingWarning` を検出する試験を追加しました。
- セキュリティ横断監査と異系統コードレビューに基づき、`watch.py`・`dashboard.py`・`imogui.py`・`fetch.py`・`ingest.py` の入力境界・SSRF・CSP・アクセシビリティを堅牢化し、同名ファイル上書き時の原文ハッシュ来歴照合、同一試行の並行 `commit` 排他、期限切れ試行による再貸出 lease 破壊防止、数値の単位・文脈照合、`open-test` 外因証明の `--target-url` 照合、飽和プローブの2経路必須検査、盲検の初回試行番号・改稿必須検証、および `view.html` のエディトリアル組版・モバイル SVG 表示・DOM ノード上限収束を修正しました。

## [2.3.3] - 2026-11-26

### 変更

- `skills/imozuru/SKILL.md` の「検索役のサブエージェント」節を、Claude Code 以外の環境（Antigravity の `invoke_subagent` / `define_subagent`、Codex CLI の `spawn_agent` 等）でもサブエージェントを確実に起動できるよう整理しました。軽量モデルや読み取り専用定義が無いだけで単体検索へフォールバックしない条件と、Web 検索できる型を使う場合の境界を明記しています（#23・#24 での報告への対応）。
- `skills/imozuru/SKILL.md`・`skills/imozuru/references/`（5本）・`README.md` の自然言語文全体を見直し、Markdown 太字の描画崩れ、主述のねじれ、曖昧な指し先、過度な長文・太字ラベル、用語の揺れを改善しました（安全ルール・境界・コマンド引数・仕様・出典は据え置き）。

## [2.3.2] - 2026-11-26

### 修正

- `fetch.py` で `Content-Encoding: gzip`（またはテキスト系レスポンスへの誤配信 gzip）を展開せず文字化けのまま `OK` にしていた不具合を修正しました。`MAX_BYTES` 上限付きの安全な展開（gzip bomb 対策）を行い、壊れた gzip は失敗として扱います。
- `fetch.py` に `hal.science`（および `*.hal.science`）の記録ページがボット確認・壁・短すぎ等で失敗したときの `/document`（PDF 直取り）自動フォールバックを追加しました（`--no-fallback` で無効化、`fetch-log.jsonl` に `via="hal-document"` を記録）。
- `fetch.py` の確認画面判定（`CHALLENGE_PATTERNS`）に OpenEdition や Heidelberg 等の Anubis ボット対策固有の文言を追加しました。

### 変更

- `SKILL.md` と `references/multilingual.md` で、掘る言語圏の選定を親の勘まかせにせず、0周目の論点1（媒体・言語圏）の証拠（多言語版 Wikipedia の脚注の厚さ・著者所属・引用元言語の分布）から決める手順を明記しました。
- `references/multilingual.md` の媒体表に 6 言語圏（計 197 本試行）の実測ノウハウ（HAL `/document`、archive.org `_djvu.txt`、CyberLeninka、Anubis サイト、ドメイン指定検索）を反映しました。

## [2.3.1] - 2026-11-26

### 修正

- `fetch.py` で、動画メタデータの言語（`language`）が空の YouTube 動画に手動字幕（韓国語・中国語など）や元の言語の自動字幕（`-orig`）が存在しても取り逃がしていた不具合を修正しました。`IMOZURU_YT_LANGS` 未指定かつ 1 回目で字幕が取れず言語が空のとき、`yt-dlp` から実際の字幕一覧を調べて安全な手動字幕・`-orig` 自動字幕へフォールバックします（`all`・`live_chat`・不正なキーは除外）。
- `skills/imozuru/references/multilingual.md` の言語圏ごとの媒体表を実測結果に合わせて更新し、`fetch.py` でそのまま取得しやすい媒体と、ボット対策・JS 描画・ログイン壁によりブラウザ取得や `ingest.py` が前提になる媒体を分けました。

## [2.3.0] - 2026-11-26

### 追加

- 海外言語（中国語・韓国語・ドイツ語・フランス語・スペイン語・ロシア語・アラビア語など）の一次資料を深くたどるための多言語対応を追加しました。
  - `skills/imozuru/references/multilingual.md` を新設し、題材に応じた原産言語・言語圏の選定、直訳を避けた現地用語の収集、言語圏ごとの一次情報源・媒体の目安、取得・表示時の運用手順をまとめました。`SKILL.md`・`references/tools.md`・`references/output-formats.md` からも参照できるようにしました。
  - `fetch.py` に HTML の `lang` ヒントを使った主要コードページ（GB18030・Big5・CP949・CP1251・CP1252・CP1256 等）への文字コード自動フォールバック、韓国語ハングルの PDF 短さ下限判定、国際化ドメイン名（IDN）の Punycode 変換（SSRF 境界を維持）、YouTube 動画元言語の手動字幕優先と `IMOZURU_YT_LANGS`、多言語の壁・確認画面パターンを追加しました。
  - `chain.py` の題名検索で全角区切り記号と非分かち書き言語の長題名フォールバックに対応しました。
  - `report.py` の引用照合に Unicode NFC 正規化と欧文・キリル・ギリシャ文字のハイフン判定を追加し、`skin.py` で文字種および任意の `"lang"` フィールドに応じた `lang` 属性・右横書き（`dir="auto"`）・多言語フォントフォールバックに対応しました。
  - `dashboard.py` の一覧検索で欧文のアクセント記号を折りたたんで検索できるようにしました。
- `fetch.py` に一時障害（HTTP 429・503・504・タイムアウト）のジッター付き指数バックオフ再試行を追加しました。`Retry-After` ヘッダを尊重し、上限（15秒）を超える待ち指示は待たずに打ち切ります。400・401・403・404などの恒久エラーは再試行しません。
- `fetch.py` に学術論文向けの公式オープンアクセス補完を追加しました。明示的な DOI または PMCID を持つ URL の取得が失敗したとき、Europe PMC 検索 API と OpenAlex Works API から DOI・PMCID が完全一致する公開版（JATS 全文 XML または OA PDF）だけを取り直し、`fetch-log.jsonl` に取得経路（`via`）と実取得先（`resolved_url`）を残します（`--no-fallback` で無効化できます）。確認画面（Cloudflare 等）の文言検査も広げました。
- ユーザーが自分のブラウザで保存した HTML・PDF・テキストを、サイズ上限・壁検査・LF 正規化・原子的保存を通して `sources/` へ取り込む `scripts/ingest.py`（`--file` / `--inbox`）を追加しました。`fetch-log.jsonl` に `"via": "user-browser"` で記録します。

### 変更

- `skills/imozuru/SKILL.md` を段階的開示（Progressive Disclosure）に沿って `skills/imozuru/references/` 配下（`tools.md`, `output-formats.md`, `watch.md`）へ分割し、各決まりの元になった試行の記録と出典を `references/theory.md` へ整理・追記しました（#23）。`## 境界`、`fetch.py` の検査・安全ルール（#22 の Playwright サンドボックス含む）、引用照合の必須ルール、各決まりの理由、および `description` は `SKILL.md` 本体に維持し、各手順内で参照ファイルを名指しする構成にしています。

## [2.2.1] - 2026-11-19

### 修正

- SKILL.mdの「fetch.py には限界がある」の箇所に、Playwrightで外のページを開くときは、起動時にサンドボックスを明示する決まりを足しました（#22）。Playwrightの既定では `--no-sandbox` が付き、信頼できない外のページをサンドボックスなしで開いていました。サンドボックスつきで起動できない環境では、外さずにユーザーのブラウザで開く手へ切り替えます。手元のChromeを使う `channel="chrome"` を足すかどうかは任意です。

## [2.2.0] - 2026-10-28

### 追加

- Codex CLIでの入れ方と呼び方を、日本語・英語のREADMEに追加しました（#18）。
- `pdftotext` が無い環境で、[pdfminer.six](https://github.com/pdfminer/pdfminer.six) が入っていれば、それでPDFの本文を取り出すようにしました（#15）。popplerを入れられない環境でも、文字の層があるPDFは読めます。`pdftotext` と同じく別の処理として時間の上限つきで動かします。pdfminer.six を読み込めないときは、PATHにある `pdf2txt.py`（pipxで入れた場合など。Windowsでは使いません）を使います。pdfminer.six は `pdftotext` より遅く、大きなPDFは時間の上限（300秒）で止まって `FAIL` になることがあります。文字の層が無いPDFのOCRには、これまでどおり `pdftoppm` と `tesseract` が要ります。

### 修正

- AIエージェント向けのスキルなどを管理する [APM（Agent Package Manager）](https://github.com/microsoft/apm) で、不可視文字の検出によりインストールが止まる問題を直しました。原文のファイル名を検査する正規表現の双方向制御文字を Unicode エスケープで表記し、危険な名前を拒否する動作を変えずに、`--force` なしでインストールできるようにしました。
- 原文の行頭の負号を落とした抜き書きが「照合 OK」になる問題を直しました（#19）。`text/plain` で取ってきた原文は `.md` で保存されるため、2.1.0では箇条書きの印と一緒に負号も消していました。数字の前の行頭の `- ` は消さず、負号の直後から始まる抜き書きは通しません。1行目の負号を落とした抜き書きが通る問題は2.1.0より前からあり、これも直しました。負号として扱う字は `-`・`−`（U+2212）・`－`（全角）・`–`（en dash）です。英数字や `%` の直後のハイフン（`COVID-19`・`18-65`・`50%-60%`・2段組のPDFで行末で切った語）と、空白をはさむ en dash（`2019 – 2020`）は負号として扱わず、その後ろから写した抜き書きはこれまでどおり通ります。数で始まる箇条書きの項目は、`- ` ごと写したときだけ照合が通ります。照合が通らないときは、負号ごと写すよう案内を出します。
  2.1.0で作った調査の抜き書きを照合し直すと、数で始まる箇条書きの項目を `- ` なしで写したものはNGになります（手元の調査では2,053件中4件）。`- ` ごと写し直してください。
- ダッシュボードの一覧で、同じ日に始めた調査が新しい順に並ばない問題を直しました。日付が同じときは調査の名前の逆順で並んでいました。取得の記録（`fetch-log.jsonl`）に時刻を残すようにし、最初に取得した時刻で新しい調査を上に並べます。時刻の無い前の記録は、最初に保存した原文のファイルの時刻で補います。
- 検索や取得の記録に、オブジェクトでない行が1行でもあると、ダッシュボードの一覧が開けなくなる問題を直しました。読めない行と同じく飛ばします。

## [2.1.0] - 2026-10-26

### 追加

- ダッシュボードで文書を開くとき、読み込みに0.8秒以上かかると、枠の中に「読み込んでいます」の札を出すようにしました。これまでは読み込み中もサーバーが止まっているときも枠が白いままで、どちらなのか見分けられませんでした。
- 文書を開けなかったときは、札に理由と次の行動を出します。理由は「サーバーが止まっている」「PCに届かない」「合言葉を確かめられない」「文書が見つからない」に分けます。札のボタンで読み直せます。
- 10秒を超えても読み終わらないときは、サーバーが動いているかを確かめてから、まだ読み込んでいるのか止まっているのかを札に出します。
- サーバーに届かないときの代わりの画面を、端末に置くようにしました。配信した画面（`--serve`）を一度開くとservice workerが入り、次からはサーバーが止まっていても白い画面にならず、理由の札を出します。札は5秒ごとにサーバーを確かめ、戻ったら自動で開き直します。端末に置くのは代わりの画面だけで、調査の中身は置きません。
- 抜き書きと詳細レポートの引用に、元のページへのリンク「元のページを開く」を付けるようにしました（#16、yuki-kogetsuさんの報告と案）。URLはmap.mdの「原文（sources/）」の表の「元の URL」の列から引き、`http://`か`https://`で始まる完全なURLだけをリンクにします。「ファイル」の列は、読点・カンマ・中黒・全角の「／」で並べた書き方、`a.pdf/.txt`のようにPDFとその文字起こしを1つに書いた書き方、括弧の注記、`sources/`付きの書き方を読み分けます。1行にURLが複数あってファイルの数と合わないときは、リンクを付けません。表に無い原文は、取得の記録（fetch-log.jsonl）で取得に成功したURLを使います。抜き書きの`url`で、どちらにも無い原文にもリンクを付けられます。

### 修正

- PCにIPv6の経路が無いとき、原文の取得（fetch.py）と見張り（watch.py）が、IPv6の宛先ごとに接続の待ち時間（fetch.pyは90秒、watch.pyは60秒）いっぱい待ってからIPv4へ進み、IPv6の宛先が4つあるサイト（raw.githubusercontent.comなど）では1件に最大6分かかっていたのを直しました。IPv6とIPv4を交互に試し、次の宛先があるときは1つを10秒まで待って次へ移ります。つないだあとの読み込みの待ち時間は変えていません。
- PCのEdgeなどでアプリとして入れた窓の中に、アプリとして入れる案内（右上のボタンと帯）が出続けていたのを直しました。manifestが無いうちに入れた窓はminimal-uiの表示で開くため、standaloneだけを見ていた判定ではアプリの窓と分かりませんでした。
- 箇条書きの何行かにまたがる抜き書きが、原文のとおりでも照合に落ちていたのを直しました。行をスペースでつないでから箇条書きの印を消していたため、2行目より後の「- 」が残っていました。Markdownの原文（.md）では、印を除いて写した抜き書きも通ります。PDFから起こした.txtでは、行頭の「- 」が負号のことがあるので、これまでどおり印を消さずに照合します。抜き書きのページ（report.py）と詳細レポート（digest.py）の両方の照合が直ります。penpenguinさんの記事で指摘をいただきました。
- Windowsで、保存した原文の改行がCRLFになっていたのを直しました。OSによらずLFで保存します。
- Windowsで、原文の保存先に同じ名前のフォルダがあると、そのフォルダが隠れた名前（`.paper.txt-` で始まる名前）に移されたまま残っていたのを直しました。保存先にフォルダがあるときは、何も動かさずに止まります。
- Windowsで試験の一部が落ちていたのを直しました。シンボリックリンクを作る権限が無い環境ではその試験を飛ばし、Windowsで使えない文字を含むフォルダ名は作らずに検査します。

## [2.0.0] - 2026-10-25

1.0のimozuruは原文を集め、抜き書きとして見せるところまでを受け持っていました。
AIの判断能力は形式知・ノウハウを収集することで強化されます。
原文に書かれた形式知・ノウハウを集めて、AIの判断の材料にすることが、1.0までの主な目的でした。

2.0のメジャーアップデートでは受け持つ範囲を広げ、人間が見ることに重点を置いて強化しました。

### 2.0の要点

- **人間が読んで理解する**: 詳細レポートが調べた分野を読み手の水準に合わせた3編の解説にします。解説の1文ごとに原文の根拠が付きます。
- **人間が見返す**: 調査記録のダッシュボードがすべてのトピックの進み具合と終了理由を1枚のページに並べます。
- **どこからでも見る**: ダッシュボードをスマホから閲覧できます。
- **同じ見た目で読む**: 抜き書き・詳細レポート・map.md・log.mdを、ダッシュボードと同じ見た目で表示します。

### 追加

- **詳細レポート**（`digest.py`・`digest.html`）
  - 調べ終えたあとに、前提知識の違う読み手ごとに3編の解説を書きます（Lv1は前提知識の無い人、Lv2は近い分野を知っている人、Lv3は専門の人）。
  - 解説の1文ごとに原文の引用を付け、引用が原文に在るかを機械で照合します。照合に通らない文が1つでもあれば、ページを作りません。
  - 各編の末尾に、理解を確認する問いを置きます。
  - 検索の全記録（検索語ごとのヒットの全件と、保存・取得失敗・未取得の区別）を、サイトごとの集計と一緒に載せます。
- **検索の記録**（`queries.jsonl`）
  - `digest.py add` と `chain.py --log` が検索語ごとのヒットを全件残します。
- **調査記録のダッシュボード**（`dashboard.py`）
  - 調査の置き場（既定 `~/research`）を読み、トピックごとの記録を1枚のページにまとめます。
  - ホームに、終了理由・原文の取得元・周回数の集計を並べます。
  - サイドバーからトピックを選ぶと、トピック詳細（論点・周回数・原文・文書）が開きます。
  - 詳細レポートや抜き書きは、ダッシュボードの枠の中で開きます。
  - サイドバーの検索は題名・疑問・用語・人物・媒体を対象にします。ひらがな・ローマ字・変換途中の入力でも一致します。
  - サイドバーは画面に収まる分ずつページで送ります（ボタン・ホイール・上下のスワイプ）。
  - スマホでは横のスワイプでサイドバーを開閉し、画面の最上部で下へ引くと記録を再読み込みします。
  - ヘルプに、スマホとパソコンの画面の図と各部の説明を載せています。
- **ダッシュボードの配信**（`dashboard.py --serve`）
  - 127.0.0.1で、合言葉付きのURLとして配信します。Tailscaleなどで中継すれば、スマホから閲覧できます。
  - 受け付けるHostは `127.0.0.1`・`localhost`・`*.ts.net` と、環境変数 `IMOZURU_SERVE_HOSTS` に並べた名前だけです（DNS rebindingへの備え）。
  - `IMOZURU_SERVE_TOKEN` で固定する合言葉は16文字以上にします。短いと起動しません。
  - 調査のフォルダや文書がシンボリックリンクなら、一覧にも配信にも書き出しにも入れません。
  - ホーム画面に追加したときのアイコンと、ブラウザのタブのアイコンを付けました。
- **アプリとして入れる**（`dashboard.py --serve`）
  - パソコンのChrome・Edgeと、スマホで、ダッシュボードをアプリとして入れられます。入れたアプリは合言葉を入力せずに開けます。
  - 右上に入れるボタンを置き、初めて開いたときは画面の下に案内を出します。案内は閉じると二度と出しません。
  - ブラウザが入れる画面を出せないとき（iPhoneのSafariなど）は、そのブラウザでの手順を表示します。
- **PDFで保存**
  - 文書の表示中に、左下のボタンで文書をPDFで保存（印刷）できます。根拠の引用は開いた状態で、枠を付けずに字下げして刷ります。背景の質感や操作のボタンは刷りません。
  - iPhoneとSafariでは、文書だけのページを開いてから印刷の画面を出します。ダッシュボードの枠の中の文書を刷ろうとすると、画面全体が刷られるためです。
  - 抜き書き・詳細レポート・map.md・log.mdは、ブラウザの印刷でも同じ形で刷れます。
- **感想・要望を送る**
  - 右上のボタンから、作者のGoogleフォームへ感想・要望・不具合を送れます。送るのは書いた内容とimozuruのバージョン・ブラウザの種類だけで、調査の題や中身は送りません。
  - 送り先は環境変数 `IMOZURU_FEEDBACK_FORM` で差し替えられ、`off` で消せます。
- **文書だけの書き出し**（`dashboard.py --bundle`）
  - ページと、各トピックの詳細レポート・抜き書き・map.md・log.mdだけを別の場所へ書き出します。原文（`sources/`）は含めません。
- **PMCの記事の全文**（`fetch.py`・#12、@hattorimayumi0105 さん）
  - PMCの記事のURLは、確認画面で止まるため、Europe PMCの全文XMLから取って見出し・段落ごとの .md にします。
  - XMLの実体の宣言は文字コードに関係なく断り、要素の数と入れ子の深さに上限を設けています。
- **map.mdの「題:」と「読み:」**
  - 「題:」はサイドバーとトピック詳細の見出しに使う短い題名です（20字まで）。
  - 「読み:」は、検索で漢字の語をひらがなやローマ字でも一致させるための読みです。
- **文書の共通の見た目**（`skin.py`・`palette.py`）
  - 抜き書き・詳細レポート・map.md・log.mdを、ダッシュボードと同じ見た目で表示します。
  - map.mdとlog.mdは、見出し・箇条書き・表に組んで表示します。

### 変更

- 文書とダッシュボードで内部の呼び名を使っていた所を、読み手に通じる言葉へ置き換えました。
  - 要る主張 → 調査の論点
  - 付いた・一部だけ・付かなかった → 根拠あり・一部のみ・根拠なし
  - 場 → 媒体
  - 古い言葉で書いた `extracts.json` もそのまま読めます。
- 全角の「＃」「：」などを含む壊れたURLが1本あっても、ダッシュボード・詳細レポート・md の表示と取得が止まらないようにしました。
- 原文のリンクはHTMLでもPMCのXMLでも http(s) のものだけを残します。
- 原文を取るときは、つなぐ直前に名前を引き直して同じ宛先の検査をかけ、確かめたIPへじかにつなぎます。名前の引き先を途中で変える手（DNS rebinding）で、手元のサービスの中身を取られないようにしました（#13、@akira0222 さん）。プロキシを通すときは名前をプロキシが引くので、この手は防げません。
- PDFを画像にするpdftoppmが途中で失敗したときは、書き出せたページだけでOCRを成功扱いにせず、OCR全体を失敗にします（#14、@Boba7567 さん）。
- 環境変数 `IMOZURU_DASH_THEME` に知らない値が入っていても、ダッシュボードが起動するようにしました。
- 原文の保存がPDFと文字起こしの2つ目で失敗したときは、前の原文に戻します。
- ページの書き出しの一時ファイルを、毎回別の名前で作るようにしました。
- 抜き書きのページで、英語の引用に英語の言語指定を付けました。読み上げと書体の選択が英語として行われます。
- 抜き書きのページと詳細レポートから、ページの作りを説明する前置きの文（「ここに並ぶ引用は、すべて原文をそのまま切り出したもの」など）を削りました。

## [1.0.0] - 2026-10-21

原文を集め、抜き書きとして見せるバージョンです。
形式知・ノウハウを収集して、AIの判断能力を強化することを目的にしています。
最初に公開したバージョン（2026-10-13）から、利用者のイシューと外部のレビューで直した分までをまとめて1.0.0とします。

### 主な内容

- 知らない分野を、言葉・人・媒体から原文までたどる手順（SKILL.md）と、止めどきの判断（論点の全部に原文が付く・飽和・周回の上限・ログインか有料で取れない・依頼の時間や回数の上限）。
- 原文の取得（`fetch.py`）、引用と著者の追跡（`chain.py`）、新着の見張り（`watch.py`）、抜き書きのページ（`report.py`）。
- Claude Codeのプラグインとして導入できる形。

### 1.0.0までに直したもの

- 取り直しに失敗しても、保存済みの原文を残す（#1・#2）。
- Windows（cp932）とPython 3.10で止まらない（#3）。
- Shift_JIS・EUC-JPのページを、宣言された文字コードで読む。
- YouTubeの自動字幕は動画の元の言語のものだけを取る（#6）。
- http(s) 以外のURLを取りに行かない（#10）。
- 日本語の字を含むURLと、Wで始まる題名で落ちない（#7・#9）。
- 検索結果から来るURL・本文・フィードを、他人が細工したものとして扱う。
- 文字の層が無いPDFのOCRで、言語データから言語を選び、意味をなさない読み取りを失敗として扱う（#11）。

[未公開]: https://github.com/MaryCache/imozuru/compare/v3.2.1...dev
[3.2.1]: https://github.com/MaryCache/imozuru/compare/v3.2.0...v3.2.1
[3.2.0]: https://github.com/MaryCache/imozuru/compare/v3.1.0...v3.2.0
[3.1.0]: https://github.com/MaryCache/imozuru/compare/v3.0.0...v3.1.0
[3.0.0]: https://github.com/MaryCache/imozuru/compare/v2.3.3...v3.0.0
[2.3.3]: https://github.com/MaryCache/imozuru/compare/v2.3.2...v2.3.3
[2.3.2]: https://github.com/MaryCache/imozuru/compare/v2.3.1...v2.3.2
[2.3.1]: https://github.com/MaryCache/imozuru/compare/v2.3.0...v2.3.1
[2.3.0]: https://github.com/MaryCache/imozuru/compare/v2.2.1...v2.3.0
[2.2.1]: https://github.com/MaryCache/imozuru/compare/v2.2.0...v2.2.1
[2.2.0]: https://github.com/MaryCache/imozuru/compare/v2.1.0...v2.2.0
[2.1.0]: https://github.com/MaryCache/imozuru/compare/v2.0.0...v2.1.0
[2.0.0]: https://github.com/MaryCache/imozuru/compare/v1.0.0...v2.0.0
[1.0.0]: https://github.com/MaryCache/imozuru/releases/tag/v1.0.0
