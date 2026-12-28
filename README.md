# imozuru

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/brand/logo/imozuru-lockup-light.svg">
  <img alt="imozuru" src="assets/brand/logo/imozuru-lockup.svg" width="420">
</picture>

日本語 | [English](README.en.md)

imozuruは知らない分野を原文にたどりつくまで芋づる式に掘るClaude Codeのスキルです。
Batesのberrypicking、Ellisの探索行動のモデル、Kuhlthauの探索過程の研究など、図書館情報学の情報探索の研究から考え方を応用しています。

AIの判断能力は形式知・ノウハウを収集することで強化されます。
原文に書かれた形式知・ノウハウを集めて、AIの判断の材料にすることが、imozuruの元からの役割です。

2.0のメジャーアップデートでは、人間が読むことに重点を置いて強化しました。
調べた分野を読み手のレベルに合わせて解説する詳細レポートと、すべての調査を1枚で見返せるダッシュボードを追加しています。

3.0の大型アップデートでは、探し方の強化と、集めた原文を検証済みの洞察・知識の地図へ統合する相棒スキル `imogui` の追加という2枚看板へ刷新しました。
`imozuru` は探す場所を決める6つの問い・2階層掘り・一次出典（`origin`）と行き止まりの記録に加え、軽い探索（Gear 1）と深い探索（Gear 2）を段階ロードする構成になり、入口の `SKILL.md` を8,000バイト未満に保ちながらClaude Code・Codex CLI・Antigravityで軽快に動きます。
`imogui` は「芋を食う」に由来する名前で、掘った原文を食べて血肉にするスキルです（画面操作のGUIツールではありません）。
単一トピックでは台帳・数値接地・対立説明・nonce監査・4問盲検を経て紙面風の `view.html` を生成し、複数トピックでは `shelf.json` による知識の地図と横断洞察を担います。

3.1では、有料出版誌が主流のバイオ・神経科学・人文系を含む学術分野へ対応するため、標準ライブラリ完結の学術検索・書誌記録コア（`scholar.py`・`biblio.py`）と、本人契約に基づく独立オプトイン取得拡張（`access.py`）の2層を追加しました。
7つのオープン学術DBの横断検索、BibTeX/RIS書き出し、PRISMA-S 16項目準拠の探索記録、未取得有料文献のキュー出力を標準機能として備え、利用規約を確認して明示的に有効化した場合のみ公式TDM APIと機関SSOログイン済みの専用ブラウザから契約範囲の論文を取得します。

3.2では、大学図書館のデータベース一覧（426件・112系統）と機関プロファイルによる取得ルート計画、および論文の公開データ・数表・公式撤回記録を誰が検算しても一致する決定論規則だけで検査する `paper_check.py`（[mekiki](https://github.com/sahenjp/mekiki) 自動合流・必須欄 `データ整合性`・異常論文の現役根拠ブロック）を追加しました。

バージョンごとの変更は [CHANGELOG.md](CHANGELOG.md) に記載しています。

## 既存のAI調査手法との差別化点

スキルなしで「調べて」と依頼すると、LLMは検索上位の数件を読んで要約を返しがちです。
要約はすぐに読めますが、判断に必要な細部が抜け落ちやすくなります。
分野の用語を知らないうちは検索語も選べないため、検索は最初に思いついた言葉の範囲にとどまってしまいます。

imozuruはまず「分野の用語・中心にいる人・知見が集まる媒体」を押さえ、そこから引用やリンク、著者をたどって原文を集めます。
集めた原文は要約せずに保存し、答えに必要な論点ごとに「どのファイルの何行目か」を示すところまでにとどめます。
AIは集めた原文を材料に判断し、ユーザーは示された場所の原文を読んで、その判断の根拠を確認できます。

## スキルのフロー

<img src="assets/figures/flow.webp" alt="imozuruの流れ。1 問いと調査の論点を書く、2 地図づくり（用語・人・媒体）、3 たどる（引用・リンク・著者）、4 原文を保存する。調査の論点に原文が付いたかを確かめ、まだなら3へ戻ってもう一周する。付いたか飽和したら、5 抜き書きと詳細レポートを作り、6 ダッシュボードで見返す" width="720">

Claudeはまず、問いと、答えるために必要な論点を3〜6個書き出します。
次に、探し方を変えた2本の検索役（Webを検索するサブエージェント）で用語・人・媒体を集め、地図（`map.md`）にまとめます。
その後、原文が見つかるまで参考文献や被引用、著者をたどっていきます。
論文のない分野では、記事の中のリンクや「〇〇さんの記事を参考にした」という記述をたどります。

見つけた原文は `sources/` に保存し、404やログインを求めるページは中身を見て除きます。
すべての論点に原文が付くか、新しい資料が出てこなくなったら探すのをやめます。
最後に、原文から切り出した文を論点ごとに並べたページ（抜き書きのページ）と、その分野の解説（詳細レポート）を作ります。

監視モード（`/imozuru watch <話題>`）は、ここまでの調査の流れとは別に動きます。
掘って見つけた媒体（QiitaやZennのタグ、note、YouTube、ブログ、arXiv）の新着をRSSで集めて並べます。

## 3.0で強化した探し方

検索語を言い換えるだけで探すと、同じ場所を繰り返し探し、二次資料の引き写しを複数の根拠と数え、最新の資料を見落としやすくなります。
そこで3.0では、検索語を考える前に、答えが載っている場所を6つの問いで決めます。
6つの問いと、探す場所の例は次のとおりです。

| 番号 | 問い | 探す場所の例 |
|---|---|---|
| R1 | 答えは、一次資料のどの節や付録に記載されているか | 論文の付録や実験設定の節、公式文書の仕様の節、リポジトリのREADMEとdocs |
| R2 | 日付順に並ぶ場は、どこにあるか | arXivの新着、Hugging FaceのPapersとModels、GitHubの更新順、リリースノート |
| R3 | 数値で競い、変更を記録し、PRで議論する場は、どこにあるか | ベンチマークの表、リーダーボード、CHANGELOG、PRの議論 |
| R4 | 界隈の人は、これを何と呼ぶか | 用語集、入門記事、界隈の人が執筆した記事（見つけた俗称や別名は用語に追加して引き直します） |
| R5 | 困って測った人、再現した人は、どこに記録するか | issue、再現の報告、失敗の記録、フォーラムの相談 |
| R6 | 名前を拾うための二次資料は、どこにあるか | まとめ記事、百科事典、awesomeリスト（名前だけ拾い、一次資料へ遡ります） |

2本の検索役には、同じ論点を別の問いに沿って探すよう割り振ります。
どの問いに沿った検索かは、検索記録の `route` にR1〜R6の番号で残します。

検索役は、検索結果の抜粋で止めず、候補のページの本文を開きます。
掘る範囲は、そのページにあるリンク・脚注・付録・変更履歴・issueを開いた先の、2階層までです。
二次資料を読んだときは、根拠にしている一次資料のURLまで遡り、`origin`（一次出典）として記録します。
遡れなかったときは、`origin` を「不明」とし、一次資料を推測で補いません。
`fetch.py` と `ingest.py` は、英語表記の `unknown` も「不明」として受け付けます。
同じ一次資料を引き写した資料は、何本あっても1つの出典系統と数えます。
Claudeは原文を保存するときに、`fetch.py` と `ingest.py` の `--origin` と `--published` で、一次出典と公開日を記録する決まりです。
記録した一次出典は、抜き書きのページ（`report.html`）で、引用の下に「一次出典」として表示されます。

探したが無かった場所は、検索語と何が無かったかを添えて、行き止まりとして記録します。
行き止まりは、`digest.html` の調査記録の末尾に一覧されます。
Claudeは次の周の前にこの記録を読み、検索役への依頼へ書き写すため、同じ場所を探し直しません。
探すのをやめる前には、鮮度確認と反証探索を1回ずつ挟みます。
鮮度確認は、最新の動向や一覧を問う調べもので、既出の最新公開日より後の資料だけを、日付順に並ぶ場で探すものです。
反証探索は、結論に反する資料を探すものです。
どちらも4周の上限の中で行い、行えなかったときは「届かなかったもの」として報告します。

`skills/imozuru/references/search-routes.md` に、手順と検索役への依頼の雛形があります。
各決まりを入れた理由は `skills/imozuru/references/theory.md` にありますが、3.0の強化の効果を数字で測った記録はまだありません。

## 3.0の3ギア構成と機械ゲート

3.0の `imozuru` は調べものを既定でGear 1から始め、最新動向・現行バージョン・条件比較・網羅の要求や照合済みの反証引用が出たときにGear 2へ自動昇格します。
さらにGear 2の飽和プローブが停止候補で収束し、独立した一次根拠が2系統以上ある状態で、統合依頼・照合済み反証・2系列以上の測定のいずれかがそろえば、確認待ちせずそのまま洞察（Gear 3）へ進みます（原文収集だけで止めたいときは `init --no-auto-gear3` で抑止できます）。
すでに集めた原文から洞察を組むだけ・複数トピックを横断するときは、相棒スキル `imogui` から確認待ちなしで直接開始できます。

| ギア・役割 | 主な用途 | 予算の天井 | 機械ゲート上限 | 読む文書 |
|---|---|---|---|---|
| Gear 1（`imozuru` 軽い探索） | 語彙・中心人物・媒体の把握 | 原文2〜6本・3分・検索役4回 | 1（引用照合） | `references/gear1.md` |
| Gear 2（`imozuru` 深い探索） | 現行バージョン・最新動向・条件比較・網羅 | 原文6〜20本・15分・検索役20回 | 4 | `references/gear2.md` |
| Gear 3（`imogui` 単一洞察） | 機構・原理・前提崩壊条件の統合と監査 | 原文15〜60本・45分・検索役40回・監査2往復 | 9 | `references/gear3.md` |

保存先は変更可否で4層に分けており、層1は不変の原文と取得索引（`sources/`・`fetch-log.jsonl`・`corpus.jsonl`）、層2は可変の探索状態と台帳（`map.md`・`log.md`・`frontier.json`・`jobs/`・`ledger/`）、層3は標準Markdownの原稿（`article.md`）、層4は生成ページと監視記録（`extracts.json`・`digest.json`・`report.html`・`digest.html`・`view.html`・`view-audit.html`・`watch.tsv`・`watch-premises.jsonl`）です。

Gear 2では、`corpus.py` が `fetch-log.jsonl` と `sources/` からURLを4状態（`candidate`・`opened_unverified`・`fetch_attempted`・`saved_verified`）で管理し、`frontier.py` が乱数を使わない決まった式で次に探す枝を選びます。
各試行は `jobs.py` で不変のディレクトリに記録し、飽和の判定には既知一覧を渡さない独立2経路プローブ（`frontier.py probe`）と、総覧記事から抽出した未検証の対象を残したまま止めない検査（`frontier.py entity`）を使います。
取得面でも、404・410時にInternet Archiveの保存コピーを試す `fetch.py --wayback`、Xpdfの日本語PDF文字化けを検出して `pdfminer.six` を優先する処理とページ索引（`.pages.json`）、本文が画像中心のページを `image_locked` としてユーザー引き継ぎ（`handoff`）へ送る処理を加えました。

Gear 3（および相棒 `imogui` の単一トピック主力）では、`ledger.py` で事実・派生式・予測・前提・対立説明を台帳へ登録し、標準Markdownで執筆した原稿 `article.md` を `article.py check` で検査して、未照合の引用・根拠のない数値や単位のズレ・対立説明の欠落・内部語の漏れを機械で止めます。
数値の検算や再現は独立出典に数えない実験ノード（`experiment.py` のT0式評価・T1承認付き別プロセス・T2隔離アダプタ）に分離し、`audit.py` が乱数nonceと1〜2件の植えた誤りを含む監査パック、答えを伏せた4問の選択式盲検、および高優先の反証課題を4状態（`open`・`resolved`・`externally_blocked`・`budget_exhausted`）で扱う最終判定を行います。
検証を通った原稿と台帳は `view.py build` が大規模言語モデルを一切呼ばずに `view.html`（規模上限を超える監査証跡は `view-audit.html` へ分離）へ書き出し、既存の `report.html`・`digest.html`・`insight.html` は上書きせず、さらに `premises_watch.py` で結論の前提に関わる新着を承認制の規則で監視できます。

## 3.1の学術DB横断と本人契約ベースの論文取得

arXivなどの無料プレプリント中心の探索だけでは、有料出版誌が主流のバイオ・神経科学・人文系において主要な一次資料を取りこぼしやすくなります。
そこで3.1ではPython標準ライブラリだけで動作するコア層（`scholar.py`・`biblio.py`）と、本人契約のあるユーザーだけが明示的に有効化する独立オプトイン層（`access.py`）の2層に分けて学術探索を拡張しました。

コア層の `scholar.py` はOpenAlex・Crossref・PubMed・Semantic Scholar・arXiv・J-STAGE・CiNii Researchの7つのオープン学術DBを1コマンドで横断検索し、DOI・外部ID・タイトルと筆頭著者と年の3段階で重複を除いた統一書誌を `candidates.jsonl` に保存します。
分野別のプリセット（`--preset bio|neuro|humanities|ja|all`）と `queries.jsonl` への検索記録（`--log`）に対応しており、単一DBの一時障害やCiNii ResearchのアプリケーションID未設定時でも、他のDBを止めずに縮退して検索を継続します。

同じくコア層の `biblio.py` は外部通信を一切行わずに `candidates.jsonl` と保存原文からBibTeX（`bibliography.bib`）とRIS（`bibliography.ris`）を書き出し、PRISMA-S 16項目に準拠した探索記録（`prisma-s.md`・`prisma-s.json`）を機械集計します。
無料オープンアクセスで取得できなかった有料文献は `biblio.py queue` で `paywall-queue.json` と `inbox/<stem>.meta.json` の雛形へ切り出し、ユーザーがPDFを保存したあとに `ingest.py --inbox` で既存の検証済み原文として合流させることができます。

機関購読や個人契約があるユーザー向けの独立オプトイン層 `access.py` は既定で全経路を閉じており（fail-closed）、利用規約を確認したユーザーが `--i-accept-terms` と利用する経路の許可フラグ（`--allow-tdm-api`・`--allow-browser-session`）を指定して `init-config` を実行したトピックだけで、許可済みの公式TDM API（Elsevier・Springer Nature・Wiley）と機関SSOログイン済みの専用永続ブラウザ（Playwright）を順に試行します。
専用ブラウザは普段使いのブラウザへ接続せず、所有者限定の専用永続プロファイル（`--profile`）をOSサンドボックス有効・Pipe通信・WebSocket遮断・リダイレクトごとの宛先検査つきで運用し、取得した本文と論文誌の書誌情報は既存の `fetch.py` と同じ検証と来歴記録を経て `sources/` へ合流します。
海賊版サイトへの接続、ペイウォールの迂回、CAPTCHAの自動突破は一切行わず、CAPTCHAやログイン切れを検出した時点で実行ループを即時停止して手動取り込みへ戻します。

```sh
# コア層（標準ライブラリ完結）
python3 skills/imozuru/scripts/scholar.py search "synaptic plasticity" --preset neuro --topic ~/research/neuro --log --round 1 --route R1
python3 skills/imozuru/scripts/biblio.py queue ~/research/neuro
python3 skills/imozuru/scripts/biblio.py export ~/research/neuro --format both --scope saved
python3 skills/imozuru/scripts/biblio.py prisma ~/research/neuro

# オプトイン層（利用規約確認後・ユーザー本人が手動で有効化した場合のみ）
python3 skills/imozuru/scripts/access.py init-config ~/research/neuro --allow-tdm-api --allow-browser-session --i-accept-terms
python3 skills/imozuru/scripts/access.py login --url https://link.springer.com/
python3 skills/imozuru/scripts/access.py fetch ~/research/neuro --from-queue --max-items 10
```

## 入れ方

### Claude Code のプラグイン

このリポジトリをマーケットプレイスとして追加し、プラグインとして入れます。

```text
/plugin marketplace add MaryCache/imozuru
/plugin install imozuru@imozuru
```

プラグインを入れると、imozuruとimoguiの両方が入ります。
プラグインにはバージョン番号を付けていて、使っている人へ更新が届くのは、番号を上げたリリースのときだけです。
`main` ブランチはいつも最新のリリースと同じ中身で、開発中の修正は `dev` ブランチにあります。
自動で最新にしたいときは、`/plugin` のマーケットプレイスの画面で imozuru の自動更新を入れてください。
手動で更新するときは `claude plugin marketplace update imozuru` を実行します。

### skills のCLI

[skills](https://github.com/vercel-labs/skills) のCLIでも入れられます。

```sh
npx skills add MaryCache/imozuru
```

このリポジトリの `skills/` にある `imozuru` と `imogui` を入れることができます。
手動の場合は、`skills/imozuru/` と `skills/imogui/` を、`~/.claude/skills/` の下にそれぞれコピーしてください。

### Codex CLI

`skills/imozuru/` と `skills/imogui/` の両方を、`~/.agents/skills/` にコピーするか、リンクを作ります。
リポジトリごとに使いたい場合は、そのリポジトリの `.agents/skills/` に両方のスキルを置いてください。

macOS / Linuxでは次のようにリンクを作れます。

```sh
git clone https://github.com/MaryCache/imozuru ~/src/imozuru
mkdir -p ~/.agents/skills
ln -s ~/src/imozuru/skills/imozuru ~/.agents/skills/imozuru
ln -s ~/src/imozuru/skills/imogui ~/.agents/skills/imogui
```

Windows（PowerShell）では `<clone先>` をcloneした場所の絶対パスに置き換えてください。Windowsではコマンド例の `python3` を `python` と読み替えてください（既定では `python3` がMicrosoft Storeのシムに取られて起動しません）。生成される次手順コマンドは実行環境に応じた表記になり、標準出力と標準エラー出力はUTF-8に固定されます。
ジャンクションは管理者権限なしで作れます。

```powershell
New-Item -ItemType Directory -Force -Path "$env:USERPROFILE\.agents\skills"
New-Item -ItemType Junction -Path "$env:USERPROFILE\.agents\skills\imozuru" -Target "<clone先>\skills\imozuru"
New-Item -ItemType Junction -Path "$env:USERPROFILE\.agents\skills\imogui" -Target "<clone先>\skills\imogui"
```

リンクで入れた場合は、clone先で `git pull` を実行すると更新できます。

Codexの対話画面では `/imozuru` の代わりに `$imozuru` を使います。
スキルの一覧は `/skills` で確認でき、スキルの説明に合う依頼なら自動でも選ばれます。

```text
$imozuru 芋づる式に調べて: Reactの状態管理
$imozuru watch react
```

対話画面を開かずに動かすときは `codex exec` を使います。
Web検索と、原文を取得するスクリプトのネットワーク接続が必要です。
次の例は両方を有効にし、結果を作業フォルダ内の `./research/react/` に保存します。

```sh
codex --search exec -s workspace-write -c sandbox_workspace_write.network_access=true '$imozuru 芋づる式に調べて: Reactの状態管理。保存先は ./research/react にして'
```

`codex exec` は、gitリポジトリか信頼済みのフォルダの中で動かします。
それ以外の場所で動かすときは、`exec` のあとに `--skip-git-repo-check` を付けてください。

### Antigravityなどのエージェント

imozuruの `SKILL.md` は、Claude Codeの `Agent`・Codex CLIの `spawn_agent`・Antigravityの `invoke_subagent` など、各エージェントのサブエージェント起動ツールを使う手順を含みます。
`SKILL.md` 形式のスキルを読むことができるエージェントでは、スキルを読み込む場所に、`skills/imozuru/` と `skills/imogui/` の両方を置きます。

## 必要なもの

スクリプトはPython 3.10以上の標準ライブラリだけで動き、次のコマンドは入っていれば使います。

| コマンド | 使う場面 | 入っていない場合 |
|---|---|---|
| `pdftotext`（popplerかXpdf） | PDFから本文を取り出す | [pdfminer.six](https://github.com/pdfminer/pdfminer.six) が入っていれば、代わりにそれで取り出す（スクリプトを動かすPythonに `python3 -m pip install --user pdfminer.six` で入れる。popplerを入れられない環境向け）。PATHにある `pdf2txt.py` でもよい（Windows以外）。pdftotextより遅く、大きなPDFは時間の上限で `FAIL` になることがある。どれも無ければ `FAIL` になる |
| `pdftoppm`（popplerかXpdf）と `tesseract` | 文字の層がない古いPDFをOCRにかける | そのPDFは `FAIL` になる |
| `tesseract` の言語データ `jpn` と `jpn_vert` | 日本語のスキャンPDFを、横書きも縦書きも読む（入っていれば自動で使う。環境変数 `IMOZURU_OCR_LANG` で `jpn+eng` のように指定もできる） | 英語だけで読む。日本語のPDFは読み取りの確信度が低いので `FAIL` になる |
| `yt-dlp` | YouTubeの字幕を取得する | 動画は `FAIL` になる |
| [ax](https://github.com/yusukebe/ax) | HTMLをmarkdownにする | 標準ライブラリで文字だけを取り出す（見出しや表の形はaxのほうがよく残る） |
| [mekiki](https://github.com/sahenjp/mekiki) | `paper_check.py` で形式証明付きの統計・表検査を合流させる | 標準ライブラリ完結の7項目決定論検査だけで動作する |
| `playwright`（PythonパッケージとChromium） | `access.py` の機関ログイン済み専用ブラウザを使う（任意オプトイン） | 専用ブラウザ経路は使わず、無料OA・公式TDM API・`biblio.py queue`＋`inbox/`手動取り込みで動作する |

引用をたどる `chain.py` は [OpenAlex](https://openalex.org/) のAPIを使いますが、APIキーは必要ありません。
学術DB検索の `scholar.py` と引用追跡の `chain.py` は標準ライブラリだけで動作し、連絡先やレート緩和・CiNii Research対応のための環境変数（`IMOZURU_MAILTO`・`IMOZURU_OPENALEX_API_KEY`・`IMOZURU_NCBI_API_KEY`・`IMOZURU_S2_API_KEY`・`IMOZURU_CINII_APPID`）はすべて任意であり、`access.py` の機関ログイン済み専用ブラウザを使う場合のみPlaywrightとChromiumが別途必要です。

## 使い方

Claude Codeでは次のように依頼します。Codex CLIでは依頼の先頭に `$imozuru` を付けられます。

```
芋づる式に調べて: 歌ってみたのMIXで、上手い人がどういう順番で処理しているか
```

```
Gaussian Splattingってよく聞くけど全然わからない。論文とか解説の流れを掘ってほしい
```

```
/imozuru watch react
```

結果は `~/research/<話題>/` に、次の形で保存されます。

```
map.md               問い・題・調査の論点・用語・人・媒体・原文の表・次の手がかり
log.md               周ごとに、何を探して何が出たか・判断とその理由
sources/             保存した原文（不変）
fetch-log.jsonl      取得の記録（URL と OK/FAIL）
corpus.jsonl         取得記録と原文から生成するURL状態索引（Gear 2以降）
frontier.json        探索枝・論点・予算・飽和プローブの状態（Gear 2以降）
jobs/                探索試行の不変ログ（Gear 2以降）
ledger/              事実・派生式・予測・前提・対立説明・実験・監査の台帳（Gear 3）
article.md           標準Markdownの洞察原稿（Gear 3）
extracts.json        抜き書き
report.html          抜き書きのページ
queries.jsonl        検索語ごとのヒットの全件
candidates.jsonl     7学術DB横断検索の重複除去済み統一書誌（scholar.py）
bibliography.bib     BibTeX書誌ファイル（biblio.py export）
bibliography.ris     RIS書誌ファイル（biblio.py export）
prisma-s.md          PRISMA-S 16項目準拠の探索記録（biblio.py prisma、prisma-s.jsonも生成）
paywall-queue.json   未取得有料文献のキュー（biblio.py queue、inbox/*.meta.json雛形も生成）
access-config.json   トピック単位のオプトイン取得設定（access.py init-config、既定は全閉鎖）
paper-checks.json    論文データの決定論的整合性検査の記録（paper_check.py）
digest.json          詳細レポートの解説
digest.html          詳細レポート（Lv1〜Lv3 の解説と、検索の全記録）
view.html            単一トピックの洞察レポート（上限超過の監査証跡は view-audit.html へ分離）
watch-premises.jsonl 結論の前提変化を監視する承認制ルールと通知
synthesis.json       横断洞察・単独動作時の論データ（imogui.py 使用時）
insight.md           横断洞察・単独動作時のレポート（imogui.py 使用時）
insight.html         横断洞察・単独動作時のページ（imogui.py 使用時）
```

## 人間が読む・見返す

集めた原文は、人間が読んで判断できる形で見せます。

### 抜き書きのページ

原文から切り出した文を、調査の論点ごとに並べたページです。
サンプルは `examples/demo/` にあり、次のコマンドでスクリプトだけを試せます。

```sh
python3 skills/imozuru/scripts/report.py examples/demo
```

切り出した文を機械で照合する理由は下の「抜き書きを機械で照合する理由」で説明しています。

### 詳細レポート

調べた分野を、前提知識の違う読み手ごとに3編で解説するページです。
解説の1文ごとに原文の引用が根拠として付き、何を探して何が出たかの全記録も一緒に載ります。

調べ終えたあとにClaudeが解説を書き、`digest.py` が引用を原文と照合してからページにします。
解説と記録の2層に分けた理由は下の「詳細レポートの2層」で説明しています。

### 調査記録のダッシュボード

<img src="assets/screenshots/dashboard.webp" alt="調査記録のダッシュボード。左のサイドバーにトピックが並び、右に選んだトピックの詳細が開いている" width="720">

2.0で追加したページです。
調査の保存先（既定 `~/research`）にあるすべての調査を、トピックごとに1枚のページへまとめます。
トピックは1つの問いを調べたひとまとまりで、`~/research` の中のフォルダ1つに当たります。

```sh
python3 skills/imozuru/scripts/dashboard.py ~/research
```

`~/research/index.html` ができます。

ホームには、調べるのをやめた理由（終了理由）・原文の取得元・引用やリンクをたどった回数（周回数）の集計が並びます。
左のサイドバーからトピックを選ぶと、調査の論点・周回数・原文・文書をまとめたトピック詳細が開き、詳細レポートや抜き書きもその中で読めます。
サイドバーの検索はタイトル・疑問・用語・人物・媒体を対象にし、ひらがなやローマ字でも一致します。
画面の使い方は右上の「?」から開くヘルプにまとめています。
文書は表示中に左下のボタンでPDFに保存でき、右上の吹き出しのボタンからは作者へ感想・要望を送れます。

3.0ではダッシュボードからimoguiの洞察レポート（`view.html`・`view-audit.html`・`insight.html`）と知識の地図も閲覧できるようになりました。
サイドバー上部の円形切替ボタンから、imozuruの調査一覧・集計ホームと、imoguiの洞察一覧・知識の地図を切り替えられます。
知識の地図では `shelf.json`（後述）で整理した親子の棚と、棚に未分類のトピックをズームできる入れ子の円図（Circle Packing）で俯瞰し、横断洞察や各トピックへ直接移動できます。
洞察の生成後に元の原文が更新された場合は、更新バッジ（`原文 +N` など）で再点検の目安を表示します。
3.1ではダッシュボード（`dashboard.py`）において、`biblio.py prisma` が生成したPRISMA-S探索記録（`prisma-s.md`）もトピック詳細の文書欄および束書き出し（`--bundle`）・配信（`--serve`）の対象に加わり、一方で `candidates.jsonl`・`paywall-queue.json`・`access-config.json` などの内部の記録・設定ファイルは束へ含めません。

### スマホで見る

ダッシュボードを配信すると、スマホのブラウザからも閲覧できます。

```sh
IMOZURU_SERVE_TOKEN=<合言葉> python3 skills/imozuru/scripts/dashboard.py ~/research --serve 8765
tailscale serve --bg 8765
```

配信はPCの中（127.0.0.1）だけで待ち受け、合言葉の付いたURLでしか開けません。
スマホからはTailscaleで自分の機器にだけ中継して、`https://<PCの名前>.<tailnet>.ts.net/?k=<合言葉>` を開きます。
`<tailnet>` は、Tailscaleの管理画面に出るネットワークの名前です。

合言葉は環境変数 `IMOZURU_SERVE_TOKEN` で固定できます（16文字以上）。
固定しないと起動のたびに変わり、ホーム画面に追加したアイコンから開けなくなります。

配信した画面はアプリとして入れられます。
スマホでもパソコンのChrome・Edgeでも、右上の入れるボタンを押すと、ブラウザの入れる画面か、そのブラウザでの手順が出ます。
入れたアプリは合言葉を入力せずに開けます。

## 相棒スキルimogui：掘って、食って、血肉にする

imozuruが集めるのは、要約していない原文の「点」です。
点のままでは並べて読むことしかできず、判断や設計にはそのまま使用できません。
そこで相棒スキルimoguiが、ローカルに保存された原文（`sources/`）を食べて、点を一本の論に変えます。
掘る仕事はimozuru、食べる仕事はimoguiが受け持つ2枚看板の設計です。
`/imogui` を直接呼んだときは確認待ちを挟まずすぐ統合を始めます。
単一トピックでは台帳・`article.md`・`view.html` のエンジンを主力として使い（急ぎの判断材料には監査パックと4問盲検を省く軽量 `--gear 2` モードも選べます）、複数トピックを横断する共通原理の整理と `shelf.json` による知識の地図は同梱のゼロ依存スクリプト `imogui.py` で扱います。

imoguiが論を作るときは、次の5つを守ります。

- 依頼の項目ごとに節を立てず、結論を観測・機構・原理の3層で束ねます。
- 事実を読む前に、理論の枠組みが予測する観測を登録します。
- 退けた対立説明を、その説明を信じる人が最も強く主張する形で記述します。
- 前提を一覧にし、成り立たなくなったときに結論がどう変わるかを、前提ごとに記述します。
- 論を設計した会話とは別のサブエージェントか別スレッドに、論理の飛躍や隠れた前提を監査させます。

論に記述する事実は、原文の行と引用を添えて登録します。
`imogui.py` は、その引用が原文の指定の行の近くに実在するかなど10の検査を機械で行い、1つでも落ちると何も書かずに止まります。

imozuruとimoguiを合わせると、同じ調査から3つのページができます。
どのページも、読み手の別の問いに答えます。

| ページ | 作るスキル | 中身 | 答える問い |
|---|---|---|---|
| `report.html`（抜き書き） | imozuru | 原文から切り出した文を、調査の論点ごとに並べたもの | 原文は何と言っているか |
| `digest.html`（詳細レポート） | imozuru | Lv1〜Lv3の解説と、検索の全記録 | この分野で何が起きているか |
| `insight.html`・`insight.md`（洞察レポート） | imogui | 判断や設計に使う、一本の論 | 結論は何で、どの前提が崩れると変わるか |

`insight.html` では、本文の注から、ローカルの原文の前後6行を開くことができます。
`insight.md` は、同じ論をMarkdownで読むことができるようにしたものです。

Claude Codeでは、調べ終えたあとに次のように依頼します。

```
/imogui 集めた原文から洞察を出して
```

Codex CLIでは、依頼の先頭に `$imogui` を付けます。
原文の本数と目的に応じて、3つのプロファイルから選びます。

| プロファイル | 向く場面 |
|---|---|
| `light` | 原文が3〜10本ほどで、短時間の判断材料にするとき |
| `standard`（既定） | 原文が10〜40本ほどの、通常の調査統合 |
| `deep` | 重大な意思決定や、反証と追加検証が必要な題材。監査で出た未検証の前提を、imozuruの追加1周や数値の検算で確認してから論を直します |

論は調査フォルダの `synthesis.json` に組み、検査に通ったものだけが `insight.md` と `insight.html` になります。

imoguiはPython 3.10以上の標準ライブラリだけで動き、imozuruのスクリプトを読み込みません。
そのため `skills/imogui/` だけを写しても動きます。
資料を置いたフォルダの中を `--sources` で指せば、imozuruを使っていない一次資料でも、同じ検査と生成を実行できます。
参照する資料は、UTF-8のテキスト（Markdownや、PDFから抽出済みの `.txt`）で用意します。
`init` が出力する `synthesis.json` の骨組みをエージェントが埋め、`check` で検査し、通ったら `build` で書き出す流れです。

```sh
python3 skills/imogui/scripts/imogui.py init ./topic
python3 skills/imogui/scripts/imogui.py check ./topic --sources ./topic/sources --strict
python3 skills/imogui/scripts/imogui.py build ./topic --sources ./topic/sources
```

`--sources` で指定できるのは、調査フォルダの内側のフォルダだけです。
洞察レポートがあると、`dashboard.py` が各トピックの文書欄の先頭に出し、束の書き出し（`--bundle`）と配信（`--serve`）にも含めます。

### 複数トピックを横断する3層構成

imoguiは1つのトピックだけでなく、調査フォルダ（既定 `~/research`）直下の `shelf.json` による親子の棚と `insights/<slug>/` の横断洞察を組み合わせ、複数トピックから共通原理をまとめる3層構成にも対応しています。
`shelf` サブコマンドを使えば、調査フォルダの配置を変えずに、親子カテゴリと多重所属を `shelf.json` で管理できます。
`catalog` サブコマンドは既存の洞察レポートの一覧と、生成後に原文が更新された洞察（stale）の有無をまとめて表示します。
複数トピックを横断して洞察を作る場合も、`init` が出力した `synthesis.json` の骨組みをエージェントが埋めてから `check` と `build` を実行し、`shelf` と `catalog` で棚の登録や更新有無を管理します。

```sh
python3 skills/imogui/scripts/imogui.py init ~/research/insights/shared-principles --topics topic-a topic-b --category design
# エージェントが synthesis.json の骨組みを埋めてから検査・書き出しを実行
python3 skills/imogui/scripts/imogui.py check ~/research/insights/shared-principles --research-dir ~/research --strict
python3 skills/imogui/scripts/imogui.py build ~/research/insights/shared-principles --research-dir ~/research
python3 skills/imogui/scripts/imogui.py shelf set ~/research design --name 設計 --add-topic topic-a --add-topic topic-b --add-insight shared-principles
python3 skills/imogui/scripts/imogui.py shelf tree ~/research
python3 skills/imogui/scripts/imogui.py catalog ~/research
```

## 設計の考え方

### 要約しない理由

Kuhlthau（1991）は、調べ始めの混乱した段階で詳しくまとめると、早すぎる閉じ（premature closure）を招き、探索の過程が妨げられると述べています。
そのためimozuruは、調べている間は原文の場所を示すところまでにとどめています。
解説を書くのは、止める判定が出たあとの詳細レポートだけです。

### 止めどきの決め方

止める条件は2つです。
1つ目はすべての論点に原文の場所が付くことです。
この条件は、証拠がそろったかで止めどきを決めるRohとHan（2026）のHALTにならいました。
論点が原文を読まずに答えられる形ばかりにならないよう、少なくとも1つは依頼の言葉の条件をそのまま含め、半分以上は原文を読まないと答えられない形にしています。

2つ目は飽和です。
2本の検索役が挙げた資料の7割以上がすでに地図にあれば止めます。
独立した2回の探索の重なりから全体の数を見積もる考え方（Kastner 2007）を借りたもので、7割は試行で決めた仮の目安です。

### 方向を1つに決めない理由

Zhouら（2026）のHypoSearchによると、AIの検索は方向がいくつもありうる段階で1つを選び、後の検索も同じ方向へ重ねて失敗しがちです。
そこで迷ったときは、別の仮説を持たせた検索役を2本並べ、結果を比べてから進みます。

### 論文のない分野の扱い

塗り方やMIXのように論文がほとんどない分野では、知見の多くが個人のブログや動画にあります。
imozuruはそうした記事も論文と同じようにたどるため、保存した原文には次のラベルを付け、どれを信じるかはユーザーに任せています。

- 〔論文〕査読や学会を通ったもの、arXivのプレプリント
- 〔本人〕やった本人の記録（自分で試した、作った、測った過程が書いてあるもの）
- 〔観察〕他人の作品ややり方を見て、特徴を書き出したもの
- 〔まとめ〕他人の知見を集めたり言い換えたりした記事
- 〔公式〕道具や製品を作った側の文書

### 抜き書きを機械で照合する理由

原文を何十本も保存しただけでは、どこから読めばよいか分かりません。
そこでEllisのモデルにある抜き書き（extracting）にならい、論点ごとに原文の該当部分を切り出したページを作ります。
Claudeが切り出すときに言い換えが紛れ込まないよう、`report.py` は切り出した文が原文の指定の行にそのままあるかを照合し、1語でも違えばページを作りません。

### 詳細レポートの2層

詳細レポートは2.0で追加した文書です。
抜き書きだけでは、その分野を知らない人には言葉の意味も読む順も分かりません。
そこで調査を終えたあとに、解説と記録の2層からなる詳細レポートを作ります。
解説は読み手のレベルで3編に分けます。

- Lv1：前提知識の無い人向けに、何が起きているかを書きます。
- Lv2：近い分野を知っている人向けに、仕組みを書きます。
- Lv3：その分野の専門の人向けに、通説の修正や未決着の点を書きます。

どの編も1文ごとに原文からの引用を根拠として付けます。
`digest.py` は抜き書きと同じ方法で引用を照合し、根拠の無い文が1つでもあればページを作りません。
記録は検索語ごとのヒットの全件と取得の結果から機械で組むため、空振りの検索語も含めて、何を探して何が出たかがそのまま見えます。

## 決まりの出典

スキルの各決まりがどの論文のどこから来ているかは、`skills/imozuru/references/theory.md` にまとめています。

## 注意点

- 検索役はWebを検索するため、問いの内容が検索語として外部に送られます。機密情報や個人データが関わる調べものには使わないでください。
- 有料の論文を回避して入手する手段は使わず、取得できなかったものは「届かなかった」と報告します。
- 保存した原文は手元で読むための写しであるため、再配布しないでください。
- 原文を取得するスクリプトは http(s) 以外のURLと、手元や内側の宛先（127.0.0.1、192.168.x.xなど）にはアクセスしません。検索結果に細工したURLを置かれて、手元で動いているサービスの中身を読まれないようにするためです。VPNやプロキシのツールによっては、外部サイトのホスト名が内側のIPアドレスに解決されることがあり、そのときは何も取得できなくなります。その場合だけ、環境変数 `IMOZURU_ALLOW_PRIVATE=1` を設定すると、この宛先の検査を外せます。DNSが `198.18.0.0/15`（ベンチマーク用アドレス帯）を返す特殊なプロキシ環境では `IMOZURU_ALLOW_FAKE_IP=1` を設定できますが、IPリテラル指定は許可せず、`IMOZURU_ALLOW_PRIVATE=1` とあわせてユーザー自身が設定しエージェントからは設定しない決まりです。プロキシ経由ではプロキシ側が名前解決を行うため、検査したIPアドレスへ接続する方式ではDNS rebindingを防げません。
- `access.py init-config --i-accept-terms` と `access.py login` は所属機関および出版社の利用規約を確認したユーザー自身が手動で実行し、エージェントからは実行しない決まりであり、取得した論文は契約範囲内の個人研究利用にとどめてください。

## ライセンス

MIT
