# Gear 2（深い探索）

この文書は、`SKILL.md` の昇格の条件を満たして Gear 1 から Gear 2 に上げたとき、または依頼が最初から Gear 2 の条件を満たして `--gear 2` で始めるときだけ読む。
現行バージョン・最新動向・条件の比較・網羅を調べるための枝の選択・保存・飽和の確認の手順を書き、Gear 3 の台帳・原稿・監査は `references/gear3.md` に任せる。

## 予算とゲート

予算の天井は原文6〜20本・壁時計15分・検索役の起動20回で、`frontier.py` が `max_workers` と `wall_seconds` で数える。
機械ゲートは4つで、これを超えて追加するときは、既存の1つを廃止する。

| ゲート | 通らないと止まるもの | 使うコマンド |
|---|---|---|
| `frontier_selection` | 次に探す枝を、乱数を使わない決まった式で選ぶ | `frontier.py next` |
| `freshness_check` | 依頼日つきの依頼で、日付順に並ぶ場から既出の最新公開日以降を探す | `frontier.py brief --emit-prompts --today` |
| `primary_source_preservation` | 保存済みの一次原文の抜き書きだけを接地として数える | `corpus.py states`・`frontier.py record` |
| `saturation_probe` | 独立した2経路のプローブの既知率で、飽和の停止を決める | `frontier.py probe` |

## 開始

Gear 1 から昇格した時点では `SKILL.md` の `frontier.py init` により `frontier.json` が作成済みであるため、まず `corpus.py rebuild` で `fetch-log.jsonl` と `sources/` から索引 `corpus.jsonl` を作り直し、`corpus.py states` で状態を確認する。
依頼が最初から Gear 2 の条件を満たして始めるときは、`frontier.py init` に `--gear 2` を付け、起点の枝を `--roots-json` に渡して初期化する（最初から洞察・判断材料を求める依頼には `--insight-requested`、原文収集だけで止めたいときは `--no-auto-gear3` を添える）。

```bash
python3 "<このスキルのフォルダ>/scripts/corpus.py" rebuild <topic_dir> --json
python3 "<このスキルのフォルダ>/scripts/corpus.py" states <topic_dir> --json
python3 "<このスキルのフォルダ>/scripts/frontier.py" init <topic_dir> --question "<問い>" --gear 2 --issues-json '[{"id":"I1","question":"<論点>"}]' --roots-json '[{"node_id":"R1","route":"web","lang":"en","target_aspect":"overview"}]'
```

`corpus.py states` は URL を `candidate`・`opened_unverified`・`fetch_attempted`・`saved_verified` の4状態で出し、後ろの2つは `fetch-log.jsonl` の記録と `sources/` の実ファイルから標準ライブラリだけで動く中核スクリプト（以下 Core）だけが決める。
検索役が `fetch_attempted` や `saved_verified` を名乗っても採らず、`opened_unverified` に落とす。
二次資料が指す一次の URL が保存されていない原文は `unverified_secondary` として、保存済みの一次資料と分けて数える。

## 1周の流れ

1周は次の順で進め、同時に貸し出す枝は `--limit` で絞る。
試行の準備（`jobs/<job_id>/<attempt_id>/request.json`）は `frontier.py lease` が内部で `jobs.init_attempt` を呼んで行うため、`jobs.py init` を先に呼ばず、`lease` 1つに一本化する。
貸出中の枝の `record` には貸出と同じ `--job <job_id> --attempt <attempt_id>` が要り、無いか食い違うと `lease_expired_or_mismatch`（終了コード3）で断られる。

```bash
python3 "<このスキルのフォルダ>/scripts/frontier.py" next <topic_dir> --limit 2 --json
python3 "<このスキルのフォルダ>/scripts/frontier.py" brief <topic_dir> --emit-prompts --today 2026-12-08 --max-prompts 2
python3 "<このスキルのフォルダ>/scripts/frontier.py" lease <topic_dir> --node <枝> --attempt <attempt_id> --job <job_id> --worker <名前> --ttl 900
python3 "<このスキルのフォルダ>/scripts/jobs.py" commit <topic_dir> <job_id> <attempt_id> --status committed --input result.jsonl
python3 "<このスキルのフォルダ>/scripts/jobs.py" read <topic_dir> <job_id> <attempt_id> --json
python3 "<このスキルのフォルダ>/scripts/fetch.py" <sources_dir> <name> <url> --origin <一次資料の URL> --published <日付>
python3 "<このスキルのフォルダ>/scripts/frontier.py" record <topic_dir> --node <枝> --outcome grounded --input obs.json --job <job_id> --attempt <attempt_id>
python3 "<このスキルのフォルダ>/scripts/frontier.py" record <topic_dir> --node <枝> --outcome no_hit --from-attempt <job_id> <attempt_id>
```

2つ目の `record` は確定した試行の `records` をそのまま観測にし、貸出の照合も兼ねる（`--input` とは同時に使えない）。
`jobs.py read --json` の出力を保存したファイルはそのまま `--input` に渡せる。
その場合も `--job`・`--attempt` を添える。
`record` が貸出を解放するため、続けて同じ枝に書くときは `lease` をやり直す。

`next` は接地した新規 origin（最大2件で1件2点）と判別測定（同じ論点・系列で1回1点）の合計を主成分にし、同点は接地していない新規 origin の数、さらに同点は `node_id` の辞書順で決める。
まだ探していない枝は1.0点で、探した枝は主成分を（1＋試行数）で割る。
`brief --emit-prompts` は依頼日・探索ルートごとの日付順の一覧 URL・学習記憶から固有名詞を列挙することの禁止・返答の JSONL の形を入れた依頼文を作り、`--route` を繰り返して経路を絞れる。
外から来た文脈は依頼ごとの乱数ノンスを付けた `untrusted_search_context` の内側に入れ、閉じタグの偽装を無害にする。
返答は JSONL で1行1件とし、1行が壊れても他の行を捨てず、必須は `url`、任意は `title`・`also`・`query`・`note`・`url_state` である。
`jobs.py` は1試行を `jobs/<job_id>/<attempt_id>/` の1ディレクトリで持ち、`meta.json` を最後に1回書くことで確定し、確定した試行は書き換えない。
落ちた試行は同じ ID でもう一度 `commit` するか、別の `attempt_id` で取り直し、`jobs.py list --all` で失敗した試行も一覧する。

## 点が入る条件

「接地した」とは、保存済み（`saved_verified`）で一次来歴の原文の抜き書きを、Core が原文と突き合わせて確認できたことである。
検索役が何と申告しても、この確認を通らない origin と測定には点が入らない。
`record --input` の観測は `hits`・`grounded`・`measurements`・`refutes` の4つの配列だけを読み、各主張は `url`・`issue_id`（封印した予測を指すときは `prediction_id`）・`quote`（`file`・`line`・`end`・`text`）で書く。
`measurements` の各行だけは同じ論点で何を比べた測定かを表す `series_key` が必須で、無いと点が入らない。
最小の1行は次の形である。

```json
{"measurements":[{"url":"https://example.com/a","issue_id":"I1","series_key":"latency-ms","quote":{"file":"a.md","line":2,"text":"Latency dropped to 42 ms"}}]}
```

予測は探す前に `frontier.py seal-prediction` で封印し、そのときの `sources/` の本数・ハッシュ・保存済み URL の一覧を刻む。
封印より前から保存してあった原文で「当てた」とは数えず、封印のあとに保存した一次原文の抜き書きだけを `prediction_id` つきの `grounded` に書ける。

```bash
python3 "<このスキルのフォルダ>/scripts/frontier.py" seal-prediction <topic_dir> --claim "<予測>" --issue I1
```

論点を `frontier.py issue --id <論点> --status satisfied` で充足にできるのは、接地した origin が1件以上ある論点だけである。

## 空振りの3分類

空振りは `record --outcome` で `no_hit`（ヒットなし）・`irrelevant`（保存したが非接地）・`walled`（有料・ログインの壁・障害）に分け、本文が画像に入っている `image_locked` も壁と同じ側に数える。
前の2つ（`no_hit`・`irrelevant`）が2回連続した枝は休止し、新しい語か問いの再定式化がある `frontier.py thaw` だけが解凍する。
`walled` と `image_locked` は休止させず、ユーザー向けの URL と要ビジョン確認の一覧（`handoff`）へ送り、`next` や `brief` の出力にそのまま出す。

```bash
python3 "<このスキルのフォルダ>/scripts/frontier.py" thaw <topic_dir> --reason "<理由>" --term "<新しい語>" --term "<別の語>"
python3 "<このスキルのフォルダ>/scripts/frontier.py" thaw <topic_dir> --reason "<理由>" --reformulation "<問いの再定式化>"
```

## 別角度の枝（GEN）

別角度の枝は、親が次の5つを満たすときだけ `frontier.py gen` で作れる。
断られたときは理由と終了コード3が返る。

1. 親が接地した origin を1件以上持つ（`parent_ungrounded`）。
2. 親あたり2本までである（`parent_gen_cap`）。
3. 全体はワーカー枠の20%（Gear 2 では4本）までである（`global_gen_budget_cap`）。
4. 経路・言語・観測対象の組が既存の枝に無い（`duplicate_angle`）。
5. 親の系統に失敗がある（`no_child_failure`。子枝が無い初回は親自身に1回以上の失敗があり、子枝がある場合は接地ゼロで失敗した子枝が1本以上あること）。

```bash
python3 "<このスキルのフォルダ>/scripts/frontier.py" gen <topic_dir> --parent <親の枝> --node <新しい枝> --route <経路> --lang <言語> --aspect "<観測対象>" --issue <論点>
```

## 総覧に出た名前の確認

総覧の記事に名前が挙がっていても、その名前の原文を保存していなければ、保存した数だけで飽和と判定すると見落とす。
総覧から抽出した名前は `frontier.py entity` で `unverified` として登録し、確認するか、画像を目で見る必要があれば `handoff` にするまで、飽和の停止を保留する。

```bash
python3 "<このスキルのフォルダ>/scripts/frontier.py" entity <topic_dir> --extract --source <総覧の原文ファイル>
python3 "<このスキルのフォルダ>/scripts/frontier.py" entity <topic_dir> --add --name "<名前>" --source <原文ファイル> --line 12
python3 "<このスキルのフォルダ>/scripts/frontier.py" entity <topic_dir> --verify --name "<名前>" --status verified --url <保存済み原文の URL>
```

## 飽和プローブ

プローブは、未充足の論点が0になったときと、予算の8割を使ったときの最大2回だけ行う。
`brief --emit-prompts --probe` は既知の一覧を渡さない独立した2つの経路（既定は `web` と `official`）の依頼文を作る。
返答のヒットは、検索記録の通し番号 `seq` がプローブより前の、全ヒット・代替 URL・保存済み・`map.md` の URL の集合と照らして既知かを数える。

```bash
python3 "<このスキルのフォルダ>/scripts/frontier.py" brief <topic_dir> --emit-prompts --probe --route web --route official
python3 "<このスキルのフォルダ>/scripts/frontier.py" probe <topic_dir> --input probe-result.jsonl --threshold 0.75
```

返答は独立した2経路のものが必須で、1経路だけでは `single_route` で停止を保留する。
ヒットが0件だった経路も、`{"routes_checked": ["web", "openalex"], "hits": [...]}` のように経路名を挙げれば、返答済みの経路に数える。
ヒットの `route` を2種類以上にそろえる形も同じ扱いで、経路名の無いヒットは1経路としてしか数えない。
次のどれかなら停止候補にせず、保留の理由が出力に並ぶ。

- ヒットの合計が8件未満（`insufficient_sample`）。
- 総覧から抽出した未検証の対象が残っている（`unverified_overview_entities`）。
- 未充足の論点が残っている（`unsatisfied_issues`）。
- 既知率が閾値（既定0.75）を下回る（`known_rate_below_threshold`）。
- 返答のあった経路が1つだけである（`single_route`）。

分子と分母は例「14件中11件が既知」の形で `log.md` に書く。

## 取得の追加機能

`fetch.py --wayback` は既定では使わず、本体が HTTP 404・410 のときだけ Internet Archive の保存されたコピーを10秒・再試行なしで取り直し、取得元と保存時刻を `fetch-log.jsonl` の `via`・`resolved_url`・`wayback_timestamp` に残す。
PDF は `fetch-log.jsonl` の `pdf_state` が `binary_saved`（本体を保存）・`text_available`（本文を抽出できた）・`page_index_available`（ページ索引 `<名前>.pages.json` を書いた）の順に進み、`.pages.json` は原文の本数に数えない。
Xpdf の `pdftotext` は日本語の PDF を文字化けさせるため、`pdfminer.six` があればそれを先に使い、Xpdf しか無く文字化けを検出した本文は保存せず `FAIL` にする。
HTML の本文が短く、本文に使う画像があるページは `image_locked` として `FAIL` にし、`handoff` に `vision_required` と `image_urls` を記録して、`record --outcome image_locked` で引き継ぎへ送る。
`chain.py` は `--log <topic_dir> --round <周>` を付けると、論文の代替リンクを `fetch.py` と同じ正規化に通して `queries.jsonl` に記録する。
学術分野の網羅調査では、`scholar.py search` に `--topic <topic_dir> --log --round <周> --route <経路>` を付けて複数オープン学術DBの重複除去済み候補を `candidates.jsonl` と `queries.jsonl` に記録し、無料 OA を保存したあとの有料壁候補を `biblio.py queue` で `paywall-queue.json` と `inbox/*.meta.json` に出す。
`access.py init-config --i-accept-terms` と `access.py login` はユーザー自身が利用規約を確認して手動実行し、エージェントは実行しない（`IMOZURU_ALLOW_PRIVATE` と同じくユーザー専用操作）。ユーザーが事前にオプトインしている場合のみ `access.py fetch <topic_dir> --from-queue` で公式 TDM API・機関ログイン済み専用ブラウザから取得し、契約外で残った文献は `inbox/` への手動保存後に `ingest.py`（`--inbox`・`--move-processed`）で合流させ、最後に `biblio.py export` と `biblio.py prisma` で書誌（`.bib`/`.ris`）と PRISMA-S 探索記録（`prisma-s.md`）を書き出す（詳細と環境変数は `references/tools.md`）。

```bash
python3 "<このスキルのフォルダ>/scripts/scholar.py" search "<検索式>" --preset all --topic <topic_dir> --log --round 1 --route R1
python3 "<このスキルのフォルダ>/scripts/biblio.py" queue <topic_dir>
python3 "<このスキルのフォルダ>/scripts/access.py" fetch <topic_dir> --from-queue --max-items 10
python3 "<このスキルのフォルダ>/scripts/biblio.py" export <topic_dir> --format both --scope saved
python3 "<このスキルのフォルダ>/scripts/biblio.py" prisma <topic_dir>
```

## 並列の貸出と回収（任意）

`scripts/adapter.py` は任意の層で、Core はこれを import せず、削除しても Gear 2 の手順は同じように動く。
貸出は既定で15分で、期限を過ぎても確定していない貸出は `adapter.py resume` が貸し出せる状態に戻し、途中のファイルは消さない。

```bash
python3 "<このスキルのフォルダ>/scripts/adapter.py" init-config <topic_dir> --max-parallel 4 --lease-seconds 900
python3 "<このスキルのフォルダ>/scripts/adapter.py" status <topic_dir> --json
python3 "<このスキルのフォルダ>/scripts/adapter.py" resume <topic_dir> --json
```

## 終了と返す項目

次のどれかに着いたら Gear 2 を終える。

- 未充足の論点が0で、プローブが停止候補を返した（このとき独立一次根拠が2系統以上あり、`--insight-requested`・照合済み反証・2系列以上の測定のいずれかがあれば、確認待ちせず自動で Gear 3 へ上がる。原文収集だけで止めたいときは `init --no-auto-gear3` で抑止する）。
- 予算の天井（検索役20回か15分）に着いた。
- プローブ収束による自動昇格のほかに、ユーザーが統合・洞察を依頼するか承認したときも `frontier.py escalate --insight-requested` か `--user-approved` で Gear 3（相棒スキル `imogui` と共通の洞察手順）へ上げられる。

ユーザーには `references/gear1.md` の「4. 引用を照合して渡す」にある7項目に加えて、プローブの分子と分母、`handoff` の URL の一覧、未検証のまま残った総覧の対象を返す。
