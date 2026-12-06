# synthesis.json の形式と検査の仕様

`imogui.py` は、`synthesis.json` を10の検査にかけ、すべてに通ったときだけ `insight.md` と `insight.html` を書く。
1つでも落ちると何も書かずに止まるため、`synthesis.json` は、実装と同じフィールド名と許容値で書く必要がある。
統合の考え方と手順は synthesis-method.md にあり、ここでは扱わない。

## コマンドと終了コード

サブコマンドは `init`・`check`・`build`・`catalog`・`shelf` の5つである。

| コマンド | 書式 | 動作 |
|---|---|---|
| `init` | `imogui.py init <topic_dir> [--synthesis PATH] [--topics T1 T2 ...] [--category CAT] [--force]` | 書き出し先の検証を終えてから、`topic_dir` が無ければ作り、最小の骨組みを書く。ファイルが既にあれば、`--force` が無い限り終了コード2で止まる（`--force` が無いときは排他的に作るので、検査の後に現れたファイルも上書きしない）。書き出し先が symlink のとき、`sources/` の中を指すときも終了コード2で止まる |
| `check` | `imogui.py check <topic_dir> [--synthesis PATH] [--sources DIR \| --research-dir DIR] [--strict] [--json]` | 検査だけを行い、何も書かない |
| `build` | `imogui.py build <topic_dir> [--synthesis PATH] [--sources DIR \| --research-dir DIR] [--strict] [--json]` | 検査に通れば `insight.md` と `insight.html` を `topic_dir` に書く |
| `catalog` | `imogui.py catalog <research_dir> [--json]` | 既存の洞察（`insights/*` と各トピック直下）・階層カテゴリ・未分類トピック・原文更新の有無を一覧する（着手前の使い回し確認用） |
| `shelf` | `imogui.py shelf init\|set\|remove\|tree <research_dir> ...` | 論理階層カテゴリ棚（`<research_dir>/shelf.json`）を作成する・親カテゴリを付け替える・トピックや洞察を紐づける・木構造を表示する（循環参照・予約語 `insights`/`none`/`null` は拒否） |

`shelf` サブコマンドの書式は次の4つである。

- `imogui.py shelf init <research_dir> [--force]` — 空の `shelf.json` を作成する
- `imogui.py shelf set <research_dir> <category_id> [--name NAME] [--parent PARENT] [--summary TEXT] [--add-topic SLUG ...] [--remove-topic SLUG ...] [--add-insight SLUG ...] [--remove-insight SLUG ...]` — カテゴリの作成・更新（`--parent none` または `""` で親を外す）
- `imogui.py shelf remove <research_dir> <category_id>` — 子カテゴリの無いカテゴリを削除する
- `imogui.py shelf tree <research_dir> [--json]` — 階層と未分類トピックの一覧を出す

| オプション | 対象 | 意味 |
|---|---|---|
| `--synthesis PATH` | `init`・`check`・`build` | `synthesis.json` の場所。既定は `<topic_dir>/synthesis.json` で、`topic_dir` の内側だけを指すことができる。相対パスはカレントディレクトリから解決する |
| `--sources DIR` | `check`・`build` | 単一トピック時の原文の保存先。既定は `<topic_dir>/sources` で、`topic_dir` の内側だけを指すことができる（`--research-dir` と併用不可） |
| `--research-dir DIR` | `check`・`build` | 複数トピック横断モードで、`synthesis.json` の `topics` に宣言した各トピックの `<research_dir>/<topic>/sources/` を解決する（symlink と予約名 `insights` は拒否） |
| `--topics SLUGS` | `init` | 複数トピック横断モードの対象トピック名一覧を骨組みへ入れる |
| `--category CAT` | `init` | 紐づけるカテゴリ ID を骨組みへ入れる |
| `--strict` | `check`・`build` | 警告も FAIL にする |
| `--json` | `check`・`build`・`catalog` | 結果を JSON で標準出力へ出す（`shelf tree` でも指定できる） |
| `--force` | `init` | 既にあるファイルを上書きする（`shelf init` でも指定できる） |

終了コードは、0が PASS、1が検査の FAIL、2が実行エラーである。
`--strict` を付けると、警告があるときも終了コードが1になる。
終了コードが2になるのは、引数の誤り、ファイルや JSON の破損、`topic_dir` の外を指す境界の違反であり、検査の FAIL とは区別する。
`--json` を付けても終了コードは同じで、結果の `status` は `PASS`・`FAIL`・`ERROR` のどれかになる。引数の誤りも、`--json` があれば `status` が `ERROR` の JSON を標準出力に出して終了コード2で終わる。

## synthesis.json の形式

最小の骨組みは `init` が書き、空欄のままの骨組みは `check` が落とす。
次の例は `profile` を `light` にして、`--strict` でも通る最小の形である。

```json
{
  "schema_version": 1,
  "title": "題名", "question": "調べる問い", "profile": "light", "date": "2026-01-01", "period": "2020〜2025",
  "thesis": {"statement": "主張", "core_mechanism": "中心の機構"},
  "naive_questions": ["基本の単位は何か"],
  "frameworks": [{"id": "M1", "name": "枠組み", "predictions": [
    {"pid": "M1.p1", "statement": "予測", "registered": "before_facts", "verdict": "supported", "fact_ids": ["F1"]}]}],
  "facts": [{"id": "F1", "claim": "事実の要約", "source_type": "一次", "origin": "arxiv:2401.00001",
             "quote": {"file": "a.md", "line": 4, "text": "原文の一節がここにある。"}}],
  "insights": [{"id": "I1", "level": "mechanism", "statement": "機構の主張", "status": "confirmed",
                "closure": "確定", "fact_ids": ["F1"]}],
  "assumptions": [
    {"id": "A1", "statement": "前提1", "is_conventional": true, "if_broken": "結論が弱まる"},
    {"id": "A2", "statement": "前提2", "is_conventional": false, "if_broken": "結論が覆る"}],
  "steps": [{"id": "S1", "question": "なぜか", "conclusion": "結論", "assumption_ids": ["A1"], "support_fids": ["F1"],
             "rejected_alternative": {"name": "別の説明", "strongest_case": "最も強い主張", "why_rejected": "退けた理由"}}],
  "audit": {"auditor_context": "independent_subagent", "findings": []},
  "report": {
    "summary": {"answer": "答え[1]", "key_points": ["要点[1]"]},
    "sections": [{"step_id": "S1", "heading": "節の見出し", "paragraphs": ["本文[1]"]}],
    "footnotes": [{"n": 1, "text": "注の文", "fact_ids": ["F1"]}],
    "topic_coverage": [{"request": "依頼の項目", "section_heading": "節の見出し"}]}
}
```

各フィールドの許容値は次の表のとおりで、ID は `F1`・`I1`・`M1`・`M1.p1`・`A1`・`S1`・`R1`・`Q0-1` の形（数字は半角の1〜6桁）に限る。

| フィールド | 許容値・規則 |
|---|---|
| `schema_version` | 整数の `1` |
| `title`・`question`・`period` | 空でない文字列 |
| `profile` | `light`・`standard`・`deep` |
| `date` | 実在する日付の `YYYY-MM-DD` |
| `thesis` | `statement`・`core_mechanism`（どちらも空でない文字列） |
| `allowed_terms` | 任意。本文に意図して使う語の配列（40字以内の空でない文字列を50件まで）。実在する ID と偶然重なる `F1`・`S3` などを、検査8の漏れから外す |
| `topics` | 横断モードで必須（1〜50件の安全なトピック名配列・重複と予約名 `insights` 不可）。`--research-dir` と併用し、各 `facts[].quote` に `topic` を添える |
| `category` | 任意。`shelf.json` のカテゴリ識別子 |
| `naive_questions[]` | 文字列、または `question`（必須）・`answer`・`id`（`Q0-1`）を持つオブジェクト |
| `frameworks[]` | `id`（`M1`）・`name`・`summary`（任意）・`predictions[]` |
| `predictions[]` | `pid`（`M1.p1`。枠組みの ID で始める）・`statement`・`registered`（`before_facts`・`after_facts`）・`verdict`（`supported`・`contradicted`・`inconclusive`・`pending`）・`fact_ids`（任意） |
| `facts[]` | `id`（`F1`）・`claim`・`value`（任意。文字列か数）・`source_type`（`一次`・`実証`・`二次`・`三次`・`不明`）・`origin`・`url`（任意。http(s)）・`quote`（`file`・`line`・`end`（任意）・`text`） |
| `insights[]` | `id`（`I1`）・`level`（`observation`・`mechanism`・`principle`）・`statement`・`status`（`draft`・`partial`・`confirmed`・`weakened`・`refuted`）・`closure`（`確定`・`条件付き`・`局所的`・`棄却`・`未解決`）・`fact_ids`・`frames`・`predicts` |
| `assumptions[]` | `id`（`A1`）・`statement`・`is_conventional`（真偽値）・`status`（任意）・`if_broken` |
| `steps[]` | `id`（`S1`）・`question`・`conclusion`・`assumption_ids`（配列）・`support_fids`・`insight_ids`（任意）・`rejected_alternative`（`name`・`strongest_case`・`why_rejected`） |
| `audit` | `auditor_context`（`independent_subagent`・`independent_model`・`independent_thread`）・`findings[]`（文字列、または `finding`（必須）・`id`（`R1`）・`resolution` を持つオブジェクト） |
| `report` | `summary`（`answer`・`key_points[]`・`next[]`（任意））・`sections[]`（`step_id`・`heading`・`paragraphs[]`）・`footnotes[]`（`n`・`text`・`fact_ids`）・`topic_coverage[]`（`request`・`section_heading`） |

## 10の検査

出力の `ERROR [n]` と `WARN  [n]` の `n` が次の表の検査の番号に対応する。
検査3は内容が多いため3行に分け、どの行に当たるかは出力の場所とメッセージで見分ける。

| n | 検査 | 落ちる条件（警告は明記） |
|---|---|---|
| 1 | 形と文字 | 上の表の型と許容値に合わない。制御文字、Bidi の上書き制御文字、孤立サロゲートがある。入れ子が深すぎる。`url` が http(s) でないか、認証情報・不正なポート・制御文字を含む。`allowed_terms` が上の形でない |
| 2 | 原文の照合 | `facts` が空。`sources` が無い。`quote.file` が `sources/` からの相対パスでない（絶対パス・`..`・バックスラッシュ・コロン・外向きの symlink）。`line`・`end` が原文の行の範囲外。空白・改行・箇条書きの記号をそろえて比べても、`text` が `line`〜`end` の前後2行の範囲に見つからない（「…」で区切ると断片を順に照合する）。数で始まる抜き書きは、直前の負号やダッシュ（`-`・`−`・`－`・`–`）と、箇条書きの `- ` ごと写す |
| 3 | 出典系統 | `source_type` が許容値でない。`origin` が http(s) 以外のスキームか、認証情報つきか、空白を含む URL。出典は系統に正規化してから数える（arXiv の `abs`・`html`・`pdf` とバージョン番号は同じ論文、DOI は小文字にそろえ、`doi.org`・`dx.doi.org` の URL と `doi:` は同じ DOI とし、arXiv が付ける DOI（`10.48550/arXiv.ID`）は arXiv と同じ系統とする。URL は `www.` と先頭の `m.`、末尾の `/`、`#fragment`、追跡の引数（`utm_*`・`fbclid`・`gclid`）を除く）。コロンの直後が空白の自由記述（`Data: 総務省統計局 2023`）はスキームとして扱わない。空か「不明」は「不明」の1系統にまとめ、独立した出典には数えない |
| 3 | 枠組みと予測 | `pid` が `枠組みの ID.p数字` の形でない。`registered`・`verdict` が許容値でない。`fact_ids` に実在しない ID がある。`verdict` が `supported` か `contradicted` の予測に、実在する事実の `fact_ids` が1件も無い |
| 3 | インサイトの確定 | `level`・`status`・`closure` が許容値でない。`closure` が「確定」なのに `status` が `confirmed` でない、または「棄却」なのに `refuted` でない。`observation`・`mechanism` に `fact_ids` が1件も無い。`principle` で `frames` と `predicts` のどちらかが空（どちらも1件以上必要）。`predicts` の予測が、同じインサイトの `frames` に挙げた枠組みのどれにも属していない。`confirmed` の `observation`・`mechanism` に、独立した出典系統が2つ以上無く、一次・実証で原文照合済みの事実も無い。`confirmed` の `principle` に、`before_facts` かつ `supported` の予測が無い（`light` は警告）。`confirmed` なのに `closure` が「未解決」（警告） |
| 4 | 3層と論の骨格 | `mechanism` と `principle` のインサイトがどちらも無い（観測だけでは3層にならない）。`steps` が空。`question`・`conclusion` が空。`insight_ids` が実在しない。`rejected_alternative` が無いか、3項目が空か、「なし」「特になし」「n/a」のような空疎な答え |
| 5 | 前提台帳 | `assumptions` の行数が足りない（`light` は2行、ほかは4行）。`is_conventional` が真偽値でない。`if_broken` が空か空疎。`is_conventional: true` の行が無い（`light` は警告）。`assumption_ids` が配列でないか、実在しない ID を含む |
| 6 | 独立監査 | `auditor_context` が3つの語のどれでもない。`findings` が配列でない。要素が文字列でも `finding` を持つオブジェクトでもない |
| 7 | 脱落防止 | `report.sections` が空。`heading` が空。`step_id` が文字列でないか実在しない。どの節にも置かれない `steps` がある。`support_fids` が空か実在しない。根拠の事実が、注に入っておらず、同じ出典系統の別の事実も注に無い。step ごとに、その `step_id` の節が本文で呼ぶ注に、`support_fids` の事実か、同じ独立した出典系統の事実が1件も入っていない。`topic_coverage` が空。`topic_coverage` の `section_heading` が文字列でないか、節の `heading` に無い |
| 8 | 本文の清浄さ | `answer` が空。`key_points`・`next` が文字列の配列でない。`paragraphs` が空か、文字列の配列でない。要約・節の見出しと本文・注の文に、この `synthesis.json` に実在する内部の ID（`F1`・`S1`・`I1`・`M1`・`M1.p1`・`R1`・`A1`・`Q0-1` など）か、仕組み固有の語（`事実台帳`・`インサイトの木`・`verdicts.jsonl`・`synthesis.json`・`facts.jsonl`・`sources.tsv`）が含まれる |
| 9 | 注の整合 | `n` が1以上の整数でないか重複する。注の `text` が空。`fact_ids` が空か実在しない。本文が呼ぶ `[n]` の注が無い。呼ばれない注がある。呼ぶ順が 1, 2, 3… と飛ばずに並ばない。注の呼び出しではない `[0]` のような角括弧の数も、注の呼び出しと見なされる（本文には全角の `［0］` と書く） |
| 10 | 数値の根拠（警告のみ） | 本文の測定値らしい数（小数か、単位つきの数。年号と、件・人・位は除く）が、その段落が呼ぶ注の事実の `claim`・`value`・`quote.text` のどこにも現れない（`12` が `112` や `0.12` の中にあっても一致に数えない）。測定値のある段落が、注の呼び出し `[n]` を1つも持たない |

検査8は、この `synthesis.json` に無い ID（`NVIDIA A100`・`M365`・`Galaxy S24` など）と、`チェックポイント`・`照合済み` のような一般の語を止めない。
実在する ID と偶然重なる普通の技術語（`F1スコア`・`M1チップ`・`Amazon S3`・`A4用紙`）も、前後の語から技術語と読めるときは止めない。
それでも重なる語を本文に使うときは、`allowed_terms` にその語を書く。仕組み固有の語は、`allowed_terms` に書いても許可されない。
`A3` と `A4` は、直前12字か直後14字の範囲に「前提」「仮定」「崩れ」「覆」「assumption」の語があると、前提の ID として止める。

## 出力物

`build` は、検査に通ると、`topic_dir` に `insight.md` と `insight.html` を書く。
`insight.md` は、要約・各節・前提と依頼の対応表・注の順に組み、付録に論理の地図・予測の判定表・出典系統の対応表・監査の記録を置く。
`insight.html` は、同じ内容を1つのページにまとめ、注から原文の抜き書きと前後の行を開くことができる。
2つのファイルは一時ファイルに書き終えてから同時に置き換えるため、途中で止まっても前のバージョンは壊れない。
2つ目の置き換えが失敗したときは、置き換え済みの1つ目を元の内容へ戻す（元のファイルが無かったときは消す）。
権限は既存のファイルのものを引き継ぎ、新しく作るファイルは umask に従う。
書き出し先が `topic_dir` の外を指す symlink かディレクトリのときは、終了コード2で止まる。
`insight.md` は、本文・見出し・表のセルにある生の HTML のタグを、コードスパン（バッククォートで囲んだ部分）の外では `&lt;` に直して書く。
`insight.html` の末尾には、原文の置き場として実際に使った `--sources` の名前（既定は `sources/`、横断時は対象トピック一覧）を出し、`<head>` には原文スナップショット（単一 `v1:<本数>:<16桁hex>`、横断 `v2:<トピック数>:<総本数>:<16桁hex>`）を埋め込む。
横断モードで複数トピックの `sources/` に同一内容の原文ファイルが重複しているときは、同じ出典系統として数え（異なる `origin` が付いていれば警告）、見かけの独立系統数の水増しを防ぐ。
imozuru のダッシュボードは `topic_dir` の `insight.html` と `<research_dir>/insights/<name>/insight.html`、さらに `<research_dir>/shelf.json` の階層カテゴリを読み込み、`imozuru` ⇄ `imogui` 棚切替・原文更新バッジ・配信・束書き出しへ自動で連動する。

## imozuru なしでの単体利用

imozuru が無い環境でも、`--sources` で原文の保存先を指せば、同じ検査と生成を実行できる。
`imogui.py` は標準ライブラリだけで動き、imozuru のスクリプトを読み込まないため、`skills/imogui/` だけを写しても動く。

```bash
python3 imogui.py init ./topic
python3 imogui.py check ./topic --sources ./topic/sources --strict
python3 imogui.py build ./topic --sources ./topic/sources
```

`--sources` が指すことができるのは `topic_dir` の内側のディレクトリだけで、`topic_dir` そのものや外向きの symlink は終了コード2で止まる。
検査が落ちたときは、出力の `[n]` から上の表の検査を引いて直し、統合の考え方は synthesis-method.md に戻って確認する。
