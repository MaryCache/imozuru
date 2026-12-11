# Gear 3（洞察）

この文書は、`imozuru` の Gear 2 から自動昇格・明示昇格で Gear 3 に上げたとき、または相棒スキル `imogui` から単一トピックの洞察を直接始めるときに読む（`/imogui` から始めたときは確認待ちを挟まず即開始し、急ぎの判断材料には `audit.py verdict --gear 2` と `view.py build --gear 2` の軽量モードも使える）。
機構・原理・前提崩壊条件を、機械で確認できる台帳と標準 Markdown の原稿にまとめ、監査の強さと確認できなかったことを開示して終えるまでの手順を書く。
探索の手順は `references/gear2.md` に、台帳へ入れる原文の保存と検証は `SKILL.md`・`references/gear1.md`・`references/gear2.md` に任せる。

## 予算とゲート

予算の天井は原文15〜60本・壁時計45分・検索役の起動40回・監査の往復2回である。Gear 2 の飽和プローブ通過後に自動昇格したときは `sources/` が既に飽和しているため、原則として新規の検索役ワーカーを回さず保存済み原文からの台帳構築・執筆・監査1往復・盲検に集中する（追加検索は高優先の `open-test` 解消に必要な最大2回までに限る）。
機械ゲートは9つで、これを超えて追加するときは、既存の1つを廃止する。

| ゲート | 通らないと止まるもの | 使うコマンド |
|---|---|---|
| `prediction_seal` | 予測を原文の保存前に封印し、保存済みの原文から導いた予測を的中に数えない | `ledger.py add-prediction` |
| `premise_audit` | 1周目の終わり以降に、問いの前提が崩れる一次証拠を確認する | `audit.py premise` |
| `ledger_article_verify` | 原稿の引用・数値・内部語を、台帳と原文に照合する | `article.py check`・`ledger.py verify` |
| `rival_three_checks` | 対立説明の区画が、存在・反対の事実・付録の外の3つを満たす | `article.py check` |
| `derived_numeric_grounding` | 原稿の数値が、抜き書きか再計算した派生式にある | `ledger.py add-derived`・`article.py check` |
| `omission_limits` | 省略した引用を、30行・120字・最小の断片長に収める | `ledger.py add-fact` |
| `nonce_planted_audit` | 監査の飛ばし・使い回し・バージョンのずれ・植えた誤りの見逃し | `audit.py pack`・`audit.py verify-pack` |
| `blind_mcq_test` | 4問の選択式で、読み手に結論が伝わるかを確認する | `audit.py blind-generate`・`audit.py blind-grade` |
| `four_state_closure` | 高優先の反証課題を、4つの状態のどれかで終える | `audit.py open-test`・`audit.py verdict` |

## 準備：台帳と予測の封印

台帳は `ledger.py init` で作り、「Python 3.12」のように数値として扱わない語は `--allowed-term` に渡す。
予測は原文を精読する前に `ledger.py add-prediction` で封印し、封印した時点の `sources/` の本数とハッシュが記録に刻まれる。
封印の時点で保存済みの原文が1本でもあれば、申告が無くても `post_hoc` は真になり、的中数に数えない事後の説明になる（`post_hoc` が偽になれるのは、原文が0本の事前の封印だけである）。
Gear 2 から昇格した時点では `sources/` にすでに原文が保存されているため、昇格後に `ledger.py add-prediction` で登録する予測は常に `post_hoc` が真（事後の説明）になり、原文保存前の予測を非 `post_hoc` で残したい場合は原文0本の段階で封印し、後から `ledger.py resolve-prediction` で裏づけを紐付ける（Gear 2 の `frontier.py seal-prediction` とは別に台帳で管理する）。
保存済みの原文から導いた予測は、明示するなら `--post-hoc` を付けるか、裏づける事実を `--resolved-fid` で渡す。

```bash
python3 "<このスキルのフォルダ>/scripts/ledger.py" init <topic_dir> --question "<問い>" --gear 3 --allowed-term "Python 3.12"
python3 "<このスキルのフォルダ>/scripts/ledger.py" add-prediction <topic_dir> --claim "<原文を読む前の予測>"
python3 "<このスキルのフォルダ>/scripts/ledger.py" add-prediction <topic_dir> --claim "<原文から導いた説明>" --post-hoc
```

台帳の ID（`F12`・`D3`・`P1`・`A1`・`R2`。頭文字は順に `F` が事実、`D` が派生式、`P` が予測、`A` が前提、`R` が対立説明で、実験は `X` である）は一度使ったら二度と使い回さず、削除は墓標（`status: tombstone`）にして記録を残す。
ID の高水位が下がることと、墓標が活きた記録へ戻ることを、`ledger.py verify` が止める。

## 前提監査（Premise Audit）

前提監査は、原文の保存後の1周目が終わってから、依頼文の引用と、一次 `origin` の照合済み `refutes` の引用が1件以上あるときに発動する。
元の問いと論点は消さず、原稿の冒頭第1節で、前提が成り立たないことを一次証拠で示す。
発動した前提監査（`approved`・`active_non_interactive` を含む）は、`audit.py verdict` が冒頭第1節の `[^F3]` のような反証の事実の引用を確かめ、無ければ `premise_opening_missing` で止める。
対話できない環境の刻印（`opening_stamp`）も、冒頭第1節に無ければ `premise_stamp_not_in_opening` で止める。
対話できる環境ではユーザーの承認が必要で（`--approved`）、対話できない環境では冒頭に刻印を残す（`--non-interactive`）。
1周目終了直後に発動したときだけ方針変更のペナルティ免除フラグ（`change_penalty_waived`）が真になり、2周目以降では免除されない。

```bash
python3 "<このスキルのフォルダ>/scripts/audit.py" premise <topic_dir> --quote "<依頼文の前提の引用>" --refuting-fid F3 --round 1 --approved
```

## 事実と派生式

事実は `ledger.py add-fact` で、原文のファイルと行番号と抜き書きを渡して追加し、標準ライブラリだけで動く中核スクリプト（以下 Core）が抜き書きを原文と厳密に突き合わせる。
出典（`origin`・`published`・来歴の層）は `fetch-log.jsonl` から機械で継承し、`--origin` は書き手の自己申告と正本の食い違いを検出するためだけに受け取る。
引用の省略は、行の範囲30行・省略部120字を上限とし、省略の前後の断片の長さ（日本語などは6字、欧文は3語）を下限にし、省略部に否定語があれば警告が残る。

```bash
python3 "<このスキルのフォルダ>/scripts/ledger.py" add-fact <topic_dir> --file <原文ファイル> --line 12 --end 14 --text "<抜き書き>" --claim "<この事実が支える主張>"
python3 "<このスキルのフォルダ>/scripts/ledger.py" tombstone-fact <topic_dir> --id F3 --reason "<理由>"
```

単位の換算や比率は数値を直接書かず `ledger.py add-derived` の派生式にして、`Decimal` と有理数で再計算した値を台帳に持つ。
式に数値リテラルは直接書けず、`a * 2` は断られる。
数は入力（`--inputs`）の事実の数か、名前つきの定数（`GB`・`GIB`・`BITS_PER_BYTE`・`PERCENT` など）で書く。
定数名は大文字で、`GB`（10の9乗）と `GiB`（式の中では `GIB`・2の30乗）は別の名前として現れ、入力の単位を省くと、抜き書きで数の直後にある単位を使うため、取り違えは検査で止まる。

```bash
python3 "<このスキルのフォルダ>/scripts/ledger.py" add-derived <topic_dir> --expr "a / b" --inputs '{"a":{"fid":"F1","number":"2.5","unit":"GiB"},"b":{"fid":"F2","number":"4","unit":"GiB"}}' --round-digits 2 --label "<ラベル>"
python3 "<このスキルのフォルダ>/scripts/ledger.py" tombstone-derived <topic_dir> --id D1 --reason "<理由>"
```

## 前提と対立説明

前提は `ledger.py add-assumption` に、依存する主張と、支える事実・反する事実の ID を付けて記録し、崩れたときに結論がどう変わるかを原稿に書く。
対立説明は `ledger.py add-rival` に、タイトルと反論される主張と、反対の事実の ID（`--opposing-fid`）を付けて記録し、反対の事実の無い対立説明は追加できない。

```bash
python3 "<このスキルのフォルダ>/scripts/ledger.py" add-assumption <topic_dir> --statement "<前提>" --dependent-claim "<依存する主張>" --evidence-fid F1 --refuting-fid F4
python3 "<このスキルのフォルダ>/scripts/ledger.py" add-rival <topic_dir> --title "<対立説明の題>" --target-claim "<反論される主張>" --opposing-fid F5
python3 "<このスキルのフォルダ>/scripts/ledger.py" verify <topic_dir>
```

## 原稿（article.md）の検査

原稿 `article.md` は表・見出し・太字・リスト・コードブロックをそのまま使える標準の Markdown で書き、事実は `[^F12]` の形で台帳の ID を引く。
コンパイルすると、ID は読み手向けの通し番号に置き換わり、内部の ID は本文に残らない。
`article.py check` は次の7つを検査し、1つでも落ちれば Hard Error になる。

1. 本文の生の HTML・SVG・スクリプトを断り、図は `chart` のコードブロックだけで書く。
2. `[^F12]` は台帳の活きた事実だけを指し、墓標の ID・未知の ID・手書きの `[1]` を断る。
3. `<!-- rival:R2 -->` と `<!-- /rival -->` の区画が台帳の活きた対立説明ごとに本文の章の中にあることを確認し、存在・反対の事実の ID・付録の外の3つを機械で見る。元の主張と同じ出典の原文から取った反証であっても、この区画の検査は免除しない。
4. 本文全体（表・コード・`chart` を含む）の、小数と単位つきの数（42 ms・30%・2.5倍など）が、事実の抜き書きか派生式の再計算値にあることを、引用マーカーやコード以外の本文全体も含めて元の文字列のまま（記号の除去や言い換えでごまかさずに）確認する。
5. 内部 ID の形（`F12`・`D3` など。幅のない字で割った形も）と仕組みの言葉（`frontier.json`・`audit-pack`・`ledger/`・`facts.jsonl`・`imogui` など）が、コードの外の本文に出ないことを確認する。
6. 図の点が活きた事実か派生式を指し、値が抜き書きか再計算値と合うことを確認する。
7. 台帳そのものの検査 `ledger.verify_ledger` の結果を含める。

対立区画の意味が反対か、最強の反対かは機械では判定できないため、監査役が見る。
図は言語名を `chart` にしたコードブロックに、次の最小の1行の JSON を書く。
点は `fid`（事実）・`did`（派生式）・`xid`（実験）のどれか1つを指し、`value` は引いた抜き書きか再計算値と合わせる。

`{"type":"bar","title":"遅延の比較","series":[{"name":"計測","points":[{"label":"改修後","fid":"F1","value":42}]}]}`

`--article`・`--out` などは `<topic_dir>` の中のファイルを `<topic_dir>/article.md` のように明示して渡す。
相対パスで `article.md` とだけ書いたときは、カレントでの解決が `<topic_dir>` の外になるときに限り、`<topic_dir>` を基準に読み直す（`<topic_dir>` の外のカレントからでも通り、`../` で外へ出る道は断る）。

```bash
python3 "<このスキルのフォルダ>/scripts/article.py" check <topic_dir> --article <topic_dir>/article.md --json
python3 "<このスキルのフォルダ>/scripts/article.py" compile <topic_dir> --article <topic_dir>/article.md --out <topic_dir>/article-compiled.json
```

引用省略の断片長や多言語の検査における数え方は文字の種類（Unicode の一般カテゴリ）で決め、和文は1字を1単位、空白で区切る言語は1語を1単位として、多言語の原稿でも同じ基準で検査する。

## 実験ノード（kind: X）

実験の出力は計算した結果であって独立した出典ではなく、すべての記録に `counts_as_independent_origin: false` が刻まれ、独立系統の数に数えない。
隔離は次の3段階で、使った段階が記録に刻まれる。

- T0（`run-t0`）はコードを実行せず、安全な式の評価だけを行い、承認なしにいつでも使える。
- T1（`run-t1`）はトピックごとのユーザー承認（`approve`）のあとで、別プロセスに時間と出力の上限を付けて動かし、事故の防止であってセキュリティ境界ではない。
- T2（`run-t2`）は OS か VM の隔離を、アダプタが検証して強制できたときだけ動き、できなければ `capability_unavailable` で終えて T1 へ黙って格下げしない。Python API でアダプタを注入するときだけ成立し、CLI 単体の `run-t2` は常に `capability_unavailable`（終了コード4）で終わる。

T1 と T2 のコードの数値リテラルは検証済みの引用か許可定数から来たものに限り、構文木の段階で止める。

```bash
python3 "<このスキルのフォルダ>/scripts/experiment.py" run-t0 <topic_dir> --expr "a * BITS_PER_BYTE" --inputs '{"a":{"fid":"F1","number":"2.5","unit":"GB"}}' --round-digits 1
python3 "<このスキルのフォルダ>/scripts/experiment.py" approve <topic_dir> --by "<承認した人>" --note "<備考>"
python3 "<このスキルのフォルダ>/scripts/experiment.py" run-t1 <topic_dir> --code-file calc.py --inputs '{"a":{"fid":"F1","number":"2.5","unit":"GB"}}' --timeout 10
python3 "<このスキルのフォルダ>/scripts/experiment.py" verify <topic_dir>
```

終了コードは、3が T1 の承認が無い、4が T2 の隔離が無い、1が検査か実行の失敗である。

## 監査パック（nonce と植えた誤り）

監査は論を設計した文脈とは別のサブエージェントか別のスレッドに任せ、`audit.py pack` が作る監査パックと原稿を渡す。
パックには乱数の nonce・台帳と原稿のハッシュ束・番号つきの校閲用の写し（1〜2件の誤りを植えたもの）が入り、本物の原稿と台帳は書き換えない。
植えた誤りは番号と nonce で刻んだハッシュだけを `audit-pack-secret.json` に残し、パックには書かない。

```bash
python3 "<このスキルのフォルダ>/scripts/audit.py" pack <topic_dir> --article <topic_dir>/article.md
python3 "<このスキルのフォルダ>/scripts/audit.py" verify-pack <topic_dir> --response-file audit-response.json --article <topic_dir>/article.md
```

返答（`audit-response.json`）の最小の形は次の1つで、`concerns` の各項目は `id`・`summary`・`resolution`・`round`（1以上の整数）の4つが必須である。

```json
{"nonce":"<パックの nonce>","bundle_hashes":{"...":"<パックのまま>"},"assurance_tier":"subagent","detected_planted_ids":["L3"],"concerns":[{"id":"C1","summary":"出所が1件しかない","resolution":"accepted","round":1}]}
```

`verify-pack` は nonce の一致・返答の束とパックと現在の原稿と台帳と原文の一致（監査のあとに直すと落ちる）・植えた誤りの全件の検出・保証強度の種別・懸念の形を確認し、通れば受領証を書く。
監査の保証強度は `self`（自己点検・独立監査済みではない）・`subagent`（同一ハーネスの別コンテキスト）・`adapter`（外部の異系統 CLI）・`human`（人間のレビュー済み）の4段階で、報告の冒頭に刻む。
nonce の監査が防げるのは、監査の飛ばし忘れ・過去の監査の使い回し・改稿後のバージョンのずれ・植えた誤り1〜2件の見逃しまでで、同じ権限を持つ単一の親による偽造と、同族モデルの共通の盲点は防げず、この限界をパックと判定に毎回載せる。
監査役の懸念は `resolved`・`rebutted`・`accepted`・`unverifiable` のどれかで決着し、`open` のまま残ると最終判定が止まる。
`open` が残った場合は原稿または台帳を改稿したうえで `audit.py pack` からやり直し、再監査の返答で `resolved`・`rebutted`・`accepted`・`unverifiable` のいずれかに決着させて `verify-pack` を通し直す。

## 盲検の4問

盲検は結論の向き・適用条件・主要反論・崩壊時の代替結論の4問を台帳の結論から選択式で作り、答えを知らない読み手に解かせる。
Gear 3 は盲検の合格か、上限まで落ちた記録が無いと閉じられず、未実施なら `audit.py verdict` が `blind_missing` で止め、`view.py` も出力しない。
合格は4問中3問以上の正解に加えて結論の向きの正解で、1回目と再執筆後の2回（計3回）まで試行できる。
`--attempt` は1から数え、初回に2や3は名乗れず、再試行時は原稿を書き直してから必要に応じて `blind-generate` を作り直し、`--attempt 2`（最大3）で `blind-grade` を実行する（同じ原稿のままでは断られる）。
上限を超えても不合格なら「盲検不合格」と刻んで出力する。

```bash
python3 "<このスキルのフォルダ>/scripts/audit.py" blind-generate <topic_dir> --spec-file blind-spec.json
python3 "<このスキルのフォルダ>/scripts/audit.py" blind-grade <topic_dir> --answers '{"q1_thesis":"A","q2_conditions":"B","q3_rival":"C","q4_collapse":"D"}' --attempt 1
```

`blind-spec.json` は4つの問い（`q1_thesis`・`q2_conditions`・`q3_rival`・`q4_collapse`）それぞれに `prompt`・`correct`・`distractors`（誤りの選択肢をちょうど3つ）を持つ。

```json
{"q1_thesis":{"prompt":"結論の向きは","correct":"下がる","distractors":["上がる","変わらない","不明"]},"q2_conditions":{"...":"同じ形"},"q3_rival":{"...":"同じ形"},"q4_collapse":{"...":"同じ形"}}
```

`blind-generate` は `<topic_dir>/ledger/blind-quiz.json` と `<topic_dir>/ledger/blind-key.json` を書き出し、読み手に渡す `blind-quiz.json` に答えは入らず、正解は `blind-key.json` だけに置く。

## 高優先の反証課題と4つの状態

結論を覆しうる確認は `audit.py open-test register` で優先度（`high`・`medium`・`low`）つきの課題にし、登録した優先度は後から下げられない。
課題は次の4つの状態のどれかで終える。

- `open`: 未解決で、高優先なら最終判定を止める。
- `resolved`: 台帳の活きた事実（`--resolved-fid`）で解決した。
- `externally_blocked`: 取得の失敗や検索の試行の根拠（`--proof`）があり、外因で確認できない。
- `budget_exhausted`: 予算の天井まで試した根拠があり、これ以上は確認できない。

根拠つきの外因の2状態は影響する結論だけを「未解決／判定不能」に降格して開示つきで出力し、根拠の無い主張は止める。
高優先の課題の `--dependent-claim` は原稿の本文か台帳の主張の文と部分一致する文でなければならず、どちらにも無いダミーの文字列では降格できない。
`--proof` の中身は次のどちらかで、`fetch_fail_urls` は取得の記録に `FAIL` で残っており、かつその課題の `--target-url` に挙げた URL に限る（無関係な 404 の URL では通らない）。

- `externally_blocked`: `{"fetch_fail_urls":["<URL>"]}` か、別の経路2本以上の空振りを `queries.jsonl` の記録と照らす `{"search_attempts":[{"query":"<検索語>","route":"web"},{"query":"<検索語>","route":"arxiv"}]}`。
- `budget_exhausted`: `{"frontier_budget_exhausted":true}`（`frontier.json` の予算が実際に尽きているときだけ通る）。

```bash
python3 "<このスキルのフォルダ>/scripts/audit.py" open-test register <topic_dir> --id T1 --description "<確認する内容>" --priority high --dependent-claim "<影響する主張>" --target-url <確認する URL>
python3 "<このスキルのフォルダ>/scripts/audit.py" open-test update <topic_dir> --id T1 --status externally_blocked --proof '{"fetch_fail_urls":["<URL>"]}'
python3 "<このスキルのフォルダ>/scripts/audit.py" open-test list <topic_dir>
```

## 最終判定

`audit.py verdict` は保存した判定欄を信じず、原稿・台帳・実験・反証課題・受領証・盲検を現在の記録から導き直し、次の3つのどれかを返す。

- `PASS`（終了コード0）: 止める理由も開示も無い。
- `PASS_WITH_DISCLOSURE`（終了コード0）: 止める理由は無く、保証強度・外因で確認できなかった課題・未裏取りの二次資料・単一の出所だけが支える主張などの開示が付く。
- `HARD_ERROR`（終了コード1）: 原稿・台帳・実験の検査の失敗、未試行の高優先課題、根拠の無い外因の主張、`open` の懸念、受領証の欠落、nonce の不一致、監査後のずれ、植えた誤りの見逃し、再試行が残る盲検のどれかがある。

```bash
python3 "<このスキルのフォルダ>/scripts/audit.py" verdict <topic_dir> --gear 3 --article <topic_dir>/article.md --json
```

確認できなかったことで出力が止まって動けなくなる状態を作らずに、確認できなかった事実は隠さず開示することが、この判定の目的である。

## 出力（view.html）

`view.py build` は検証済みの原稿・台帳・既存の `digest.json` から `view.html` を作り、大規模言語モデルは1回も呼ばない。
既存の `report.html`・`digest.html`・`insight.html` は上書きせず、出力名に使うと断る。
大きさは未圧縮2MiB・初期 DOM 1,500ノードを上限にし、超えるときは監査証跡を `view-audit.html` に分け、開示つきで出力する。
学習ビューは既存の `digest.json` から必要なときだけ作り、Gear 3 では `--include-study` を付けたときに付き、クイズは `--include-quiz` を付けない限り出さない。

```bash
python3 "<このスキルのフォルダ>/scripts/view.py" build <topic_dir> --gear 3 --article <topic_dir>/article.md --json
python3 "<このスキルのフォルダ>/scripts/view.py" build <topic_dir> --gear 3 --include-study --out <topic_dir>/view.html
```

原稿・台帳・原文由来の文字列は必ずエスケープし、URL は http(s) だけをリンクにして、書き手の生 HTML と生 SVG は出さない。

## 任意の機能

異系統の CLI による監査（`adapter.py audit-external`）は、`adapter.py init-config --allow-external-cli-audit` で `allow_external_cli_audit: true` を明示した調べものだけで動き、許可が無いときはプロセスを1つも起動しない。
外部の CLI へは `audit-pack.json` の公開部分だけを標準入力で渡し、返答の保証強度は `adapter` に固定して、`verify-pack` と同じ検証を通す。
機密や個人データを含む調べものでは、外部の CLI へ送る監査を許可しない。

```bash
python3 "<このスキルのフォルダ>/scripts/adapter.py" init-config <topic_dir> --allow-external-cli-audit --audit-command-json '["<実行ファイルのパス>","<引数>"]' --allowed-bin <実行ファイル名>
python3 "<このスキルのフォルダ>/scripts/adapter.py" audit-external <topic_dir> --article <topic_dir>/article.md
```

`--audit-command-json` の先頭は実行ファイルで、パスつき（`/usr/bin/python3` など）でもよいが、そのパスの実体が PATH 上の同名の実行ファイルと一致しないと断る。
`--allowed-bin` にはパス区切りの無いファイル名だけ（`python3`）を渡し、先頭の実行ファイルの名前がこの一覧に無ければ断る。

`premises_watch.py` は承認した規則に当たる新着だけを「未判定」として知らせ、`watch.tsv` を変更せず、`watch-premises.jsonl` に規則を置く。
規則は `propose` で提案し、ユーザーが `approve` するまで通知を出さず、通知の条件は実体（`--entity`）と指標（`--metric`）の両方が新着のタイトルと冒頭に現れることである。
新着が前提を崩すかは機械では決めず、保存済みの一次原文の抜き書きを Core が原文と照合できたときだけ、`escalate` で要再検証に上げる。

```bash
python3 "<このスキルのフォルダ>/scripts/premises_watch.py" propose <topic_dir> --premise A1 --feed <フィード URL> --entity "<対象>" --metric "<指標>"
python3 "<このスキルのフォルダ>/scripts/premises_watch.py" approve <topic_dir> <規則 ID> --approved-by "<承認した人>"
python3 "<このスキルのフォルダ>/scripts/premises_watch.py" check <topic_dir>
python3 "<このスキルのフォルダ>/scripts/premises_watch.py" list <topic_dir> --events
python3 "<このスキルのフォルダ>/scripts/premises_watch.py" escalate <topic_dir> <通知 ID> --quote-json '{"file":"<原文ファイル>","line":12,"text":"<抜き書き>"}'
python3 "<このスキルのフォルダ>/scripts/premises_watch.py" dismiss <topic_dir> <通知 ID> --reason "<理由>"
```

## 複数トピック横断と棚管理（imogui.py）

相棒スキル `imogui` のゼロ依存スクリプト `../imogui/scripts/imogui.py` は、複数トピックを横断する洞察（`insights/<slug>/`）と知識の地図の階層棚（`shelf.json`）、および `imogui` 単独コピー時の `synthesis.json` 検証・生成を受け持つ。
単一トピックの洞察はこの文書の台帳・`article.md`・`view.html` で進め、複数トピック横断と棚管理は `imogui.py` で進める。
