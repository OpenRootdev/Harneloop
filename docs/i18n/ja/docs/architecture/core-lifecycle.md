<a id="core-lifecycle"></a>
# コアライフサイクル

<a id="harness-unit"></a>
## ハーネスユニット

ハーネスユニットは、再利用可能なハーネス素材とフレームワーク制御ファイルを含むポータブルなディレクトリです。

必須ファイル：

```text
unit/
  unit.yaml
  UNIT_AGENT.md
  operational-map.md
  candidates/
  versions/
  provenance/
```

`operational-map.md` はユニット内の状況把握文書です。改善対象、対象環境の使い方、有用な成果物や証拠、通常の実行・リセット方法、操作エージェントの能力不足、ユニットや対象エージェントのツール、既知の脆弱な箇所、前提、未解決の疑問、過去の証拠の場所について、エージェントの現在の理解を記録します。固定手順にせず、エージェントを案内するものです。

一般的な任意フォルダ：

```text
agent-facing/
observers/
validators/
regression-cases/
infrastructure/
exports/
tools/
memory/
experiments/
```

<a id="candidates"></a>
## 候補

候補はまとまりのある変更群または仮説であり、1 回のファイル編集や Git コミットではありません。一緒にテスト・昇格すべき関連する設定、ツール、指示、バリデーターの変更は 1 つの候補に蓄積できます。対象ハーネスの改善と独立した評価修正など、別々の問題には複数候補を開いたままにできます。

```text
candidates/cand-0001/
  candidate.yaml
  rationale.md
  changes/
  validation/
  evidence/
  notes.md
```

候補変更はフレームワークを通じて適用します。候補オーバーレイは `unit.yaml`、`versions/`、`provenance/`、`.evolve/`、`candidates/` などの保護されたパスを編集できません。

現在の各候補は次を宣言します：

- 影響する領域：`target_harness`、`evaluation`、`infrastructure`、`mixed`；
- 検証レベル：`structural`、`targeted`、`representative`、`full`；
- ライフサイクル段階：`accumulating`、`ready`、`validating`、`needs_rebase`、`promoted`、`rejected`；
- ベースとなる昇格済みハーネスのバージョン。

検証はリスクに比例させます。メタデータのみの変更は構造チェック、独立したインフラや評価器の修正は対象を絞ったチェック、ハーネスの動作変更は代表的な実行が適します。完全な回帰テストは広範な変更とリリース時の確認に使います。より強いレベルを選べますが、設定の小さな変更ごとに成果物ベンチマーク全体を実行するべきではありません。

評価と対象ハーネスの変更は通常別候補にし、変更済みの評価器だけをハーネス改善の証明にしないでください。関連作業をまとめる間は `accumulating` のままとし、検証できる程度にまとまってから `ready` に進めます。

<a id="promotion"></a>
## 昇格

昇格は、準備できた候補オーバーレイをユニットに適用し、`versions/` に復元可能なスナップショットを作成し、来歴を更新します。候補作業が並行でも、昇格済みバージョンは直線的な系列です。

同じベースを持つ候補が 2 つある場合、片方の昇格によって他方は `needs_rebase` になります。ファイルと履歴は保たれますが、昇格前に新しい版との整合を取り、新しい証拠を集める必要があります。過去の証拠は来歴として残り、新しいベースの条件を満たすものにはなりません。

証拠参照は添付時と昇格時に整合性を確認します。宣言した実行と成果物が存在し、成果物の保存ファイルが残り、直接参照した証拠ファイルも存在する必要があります。文章による証拠ではこれらの参照を省略できます。

<a id="run-integrity"></a>
## 実行の整合性

実行は `running` 状態の間だけ変更可能で、その期間に成果物を添付できます。最初に成功した `run finish` の遷移で終了状態となります。それ以降の成果物追加や再終了は拒否され、元の結果の無断書き換えを防ぎます。

<a id="stop-records"></a>
## 停止記録

停止はすべて、対象によるものでもオペレーターによるものでも、`harneloop run stop` で停止記録を一つ書き込みます。一つの実行が持つ停止記録は最大一つで、`runtime/runs/<run-id>/stop.yaml` に保存されます。内容は次のとおりです。

- `reason`：`criteria_met`、`criteria_unmet_no_approach`、`budget_exhausted`、`environment_blocked`、`input_needed`、`operator_stop`、`error` のいずれか
- `stopped_by`：`target` または `operator`
- 各基準とその `claimed_status`（`met`、`unmet`、`unknown`）、任意の `evidence_ref`、および対象が宣言した任意の `checks`（コマンド文字列、引数リスト、構造化チェックオブジェクト。`--check ID=COMMAND` として `harneloop run stop` に渡せます）
- `budget_used` と `budget_remaining`
- `unverified`：確認しなかった事項の一覧
- `note`：自由記述

停止記録がない実行は `stopped` として終了できません。Harneloop は、停止記録そのものか同じ実行の判定が書き込まれるたびに停止記録を照合します。計算型の判定と矛盾する `criteria_met` の停止には `false_completion` の印が付きます。予算を残した `operator_stop` にはメモが必要です。残り予算が記録されていない場合は、予算が残っているものとみなします。`harneloop state stop` はユニット全体のライフサイクル状態のままで、実行の停止ではありません。

<a id="criteria-and-proofs"></a>
## 基準と証明

ユニットの基準は最初の試行前に `criteria.yaml` で宣言し、`harneloop criteria add`、`harneloop criteria list`、`harneloop criteria snapshot`、`harneloop criteria prove` で管理します。各基準には次を記録します：

- `id`、`statement`、`source`（仕様の行またはユーザーの言葉）；
- `kind`：`computed`、`judged`、`visual` のいずれか；
- `computed` 基準の場合：`command`（シェル文字列または引数リスト）、`expected`（終了コード、stdout 一致、数値の `threshold`）、任意の `timeout_seconds`；
- 計算チェックが拒否しなければならない `negative_controls`：`pristine`（宣言したパス、または `runtime/criteria/snapshots/` に `harneloop criteria snapshot` で記録した読み取り専用スナップショット）、`mutation`（ワークスペースの一時コピーへ適用するスクリプトまたはコマンド）、あるいは `artifact`（一時コピーへ置く劣化または差し替えファイル）；
- チェックが合格しなければならない任意の `positive_controls`（既知良好な `workspace`、`mutation`、`artifact` 入力）。

`harneloop criteria prove` は、実際のワークスペースではなく新しい一時コピーで、すべての計算チェックを各コントロールに対して実行し、`.evolve/criteria/proof.yaml` に `discriminating: true|false`、終了コード、出力抜粋、`criteria.yaml`、チェックコマンドと参照されるチェックファイル、コントロールの SHA-256 ハッシュを書き込みます。ネガティブコントロールのない計算基準は識別力がありません。`criteria.yaml`、チェック、コントロールを変更すると、`harneloop criteria prove` を再実行するまで証明は古くなります。

<a id="profiles-providers-and-trials"></a>
## プロファイル、プロバイダー、試行

対象プロファイルは `profiles/<name>.yaml` に置き、`harneloop profile add`、`harneloop profile list`、`harneloop profile test` で管理します。各プロファイルは実行時の `adapter`（`codex-cli`、`claude-cli`、`command`、将来の `chat-api`）、任意の `model` と `effort`、`capability_tier`（`small`、`mid`、`frontier`）、`isolation` モード（現在実装されているのは `clean` で、`native` と `production` は未実装として記録）、`budget`（`wall_seconds`、`tool_calls`、`tokens`）、完了ゲートの `repair_turns` の任意上書き（`--repair-turns`。能力階層別の既定値は `3`、`2`、`1`）、および `context_policy` を宣言します。`harneloop profile test` は、可能な場合モデル呼び出しを消費せず、アダプターがインストール・認証済みであることを確認します。

ワークスペースプロバイダーは、五つの操作（`create`、`exec`、`export`、`reset`、`restore-pristine`）と、シェル引用ラッパーを介さない直接ファイル書き込みによって試行実行を分離します：

- `local-copy`：基準スナップショットストアを通じて読み取り専用のピュアスナップショットを記録し、実際のソースフォルダを変更せず一時コピーで実行します；
- `docker`：宣言したイメージからコンテナを起動し、ワークスペースを一時コピーからコピーまたはバインドマウントし、ピュアスナップショットを記録して、後でコンテナを削除します；
- `command`：ワークスペース操作を、`workspace_provider` として `environment/contract.yaml` に `harneloop environment connect` で宣言されたユーザー提供スクリプトへ委譲します。

クリーンな対象アダプターは洗浄された環境で実行されます（`codex-cli` は `codex exec --ephemeral --ignore-user-config --output-schema <file> --json` を一時的な `CODEX_HOME` とともに実行し、その中には `auth.json` のコピーだけを置いて直後に削除します。`claude-cli` は `CLAUDE_*` と `ANTHROPIC_*` を取り除き、空の作業ディレクトリから `--effort` を明示的に渡して実行し、アカウントの拒否を `environment_blocked` 停止に対応付けます。`command` はユーザースクリプトを対象として実行します）。

`harneloop trial run <unit> --profile <p> --arm baseline|candidate [--candidate-id c] --task <ref> --trials N` はワークスペースとピュアスナップショットを準備し、`candidate` アームだけに候補の対象向け素材を注入し、全体予算を強制しながら対象を起動し、有効な場合は候補の完了ゲートを実行し、構造化停止記録を要求し（欠落・不正な出力を `error` 停止に変換し）、エクスポートした成果物に対して `criteria.yaml` の計算基準を判定として実行し、`trials/trial-NNNN/`（`trial.yaml`、`stop.json`、`verdicts.json`、候補アームでは `gate.json`）を `runtime/runs/` とアクティブな試行に関連付けて記録します。`trials/` は候補オーバーレイから保護され、thin パッケージから除外されます。`harneloop trial status` は実行中または中断した試行を報告し、`harneloop trial stop` は `operator_stop` 記録を書き込みます。判定オプション（`--judge-profile`、`--probe-writer-profile`、任意の `--fail-check-derive-profile`）が渡されると、`harneloop trial run` は最終ゲートラウンド後に評価平面で判定者・プローブパイプラインを呼び出し、`judge/`、`probes/`、`executed_probe` 判定を記録します。

<a id="completion-gate-two-planes"></a>
## 完了ゲート（二つの平面）

完了ゲートと判定パイプラインは、分離された二つの平面にあります。

- **対象ハーネス平面（完了ゲート）：** 候補が所有し、その候補が有効な `agent-facing/gate.yaml`（または `gate.yaml`）を `candidates/<id>/changes/` 内で宣言した場合だけ有効になります。`baseline` アームと、有効なゲート設定のない候補では実行されません。コピー可能な参照候補が `examples/completion-gate/` にあります。
- **評価平面（判定パイプライン）：** ゲートの有無にかかわらず同じ方法で、最終ゲートラウンド後にエクスポートされたワークスペースで実行されます。ゲート結果は判定にならず、判定が対象へフィードバックされることもありません。

ゲート付きの対象が `reason: criteria_met` で停止すると、ゲートは対象自身が宣言したチェック計画（`criteria[*].checks`）を、対象ワークスペースと試行のピュアスナップショット両方の新しい一時コピーで、コントロール実行ヘルパーと洗浄済み環境（`HARNELOOP_UNIT` とホストの秘密情報を除去）を使って再実行します。提出物で失敗するチェックは `failing`、ピュアスナップショットでも合格する（または拒否できない）チェックは `non_discriminating`、識別力のある対象チェックのない公開基準は `uncovered` として報告されます。

何か報告された場合、ゲートは同じワークスペースで対象を再起動し、元のタスク、ゲート報告、新しい停止記録を出す提醒を渡します。アダプターは利用可能ならネイティブのセッション再開を再利用し（`codex exec resume` は試行の分離された一時 `CODEX_HOME` 内で、`claude -p --resume` は試行の空の作業ディレクトリ内で）、それ以外ではフィードバックを伴う新規呼び出しにフォールバックします。何も報告されなくなった時点、`repair_turns` に達した時点（プロファイル上書きまたは能力階層の既定値 `3`/`2`/`1`。必要に応じて `max_repair_turns`（`gate.yaml` 内）で上限）、または共有の全体予算（`wall_seconds`、`tool_calls`、`tokens`）が尽きた時点で、修復ターンは停止します。

**漏えいルール：** ゲートが見るのは対象自身が宣言したチェックと公開基準文（`id`、`kind`、`statement`）だけです。`criteria.yaml` のチェックコマンド、期待値、コントロール、証明を実行も開示もしません。各ラウンドの報告、送信したフィードバック、修復ターンメタデータ、新しい停止記録、使用予算は `trials/trial-NNNN/gate.json` に書き込まれ、`trial.yaml` にはゲートが実行されたか、何ラウンド実行されたか、最終ゲート状態が記録されます。

<a id="judging-probes-and-calibration"></a>
## 判定、プローブ、較正

`harneloop judge run` は、クリーンなアダプター（`claude-cli`、`codex-cli`、`command`）を通じて評価平面で提出成果物を評価します。パケットには公開基準、版付き採点ポリシー（既定は `judge-policy-v6.md`、`judges/policy.md` で上書き可能）、提出成果物、ピュアスナップショットからの差分だけが含まれます。既定では制作者のトランスクリプト、推論、自己報告、キャッシュ済み仕様回答は除外されます。判定者出力は基準ごとの `met`、`violated`、`uncertain` 状態、`verdict` と `p_pass`（分析用に記録され、ルーティングには使われません）、および `scenario`、`observable`、`expect`、`clause`、`strength`、`drives_internals` と名前付き fact を持つ提案プローブを記録します。fact 上で引用された仕様条項はすべて仕様テキストと逐語一致が検証され、レビューは `(artifact_hash, judge_config_hash)` により `.evolve/judge-cache/` 下でキャッシュされます。

**不確実性カテゴリによるルーティング：** `concurrency`、`timing`、`ordering`、`performance`、`numeric_thresholds`、`external_data` に触れる基準（`uncertainty_categories` を `criteria.yaml` で宣言、または基準文から検出）は、判定者の信頼度に関係なく、常にプローブまたは計算へ回されます。このような基準にプローブが提案されない場合、その基準は未解決のままです。

**サンドボックス化プローブとスクリーニング：** `harneloop probe run` は仕様、プローブ契約、提案、`original` スナップショットだけをサンドボックス化プローブ writer に渡し（`submission` や `known_good` は渡しません）、各プローブを `submission`、`original`、任意の `known_good` に対して独自プロセスとタイムアウトで実行し、`observed`、`observed_doc`、`metrics`、予約済み `completion`、`drives_internals`、`wall_s` を記録します（`harneloop probe list` で確認）。スクリーニングは `original` と `known_good` に完了チェックを適用し（`submission` には適用せず、そこでは未測定 fact が `unmeasured` としてエスカレーションされます）、実装依存の `skip` を観察として扱い、`known_good` と照合し（`known_good` がない場合は regression rule を適用し）、`FAIL` を返すのは regression または壊れた `required` fact が `confidence >= 0.7` の場合で、`ESCALATE` を返すのは低信頼度の `required`（`< 0.7`）、引用された `any` の `original` との差分（任意の信頼度）、または `drives_internals` 失敗の場合です（引用なしの `any` 差分はエスカレーションせず表示）。それ以外は `PASS` を返します。

**FAIL チェック：** すべての `FAIL` は blind re-derivation（仕様、シナリオ、fact の意味、引用だけを与え、判定者の期待値は与えません）と、失敗したプローブに対する新しい第 2 writer（2 回実行）の両方で検証されます。両方が確認しなければ `FAIL` は `ESCALATE`（`disputed_fail`）になり、`PASS` にはなりません。また `FAIL` がエスカレーションを隠すことはありません。

**エスカレーションとキャッシュ済み仕様の質問：** エスカレーションは 4 種類（`permitted_behavior_differs`、`low_confidence_spec_edge`、`disputed_fail`、`unmeasured`）に分かれ、`judges/spec-questions.json` で条項とシナリオによりグループ化され、`harneloop judge answer`（`--open` または `--require-value`。`harneloop judge questions` で確認）で一度だけ回答されます。キャッシュ済み回答は判定後のルールとして `known_good` を含むすべての対象に適用され、判定者には渡されません。

**ニアミス較正：** `harneloop judge calibrate` は、少なくとも 1 つのニアミス否定例（`FAIL` しなければならず、ピュアスナップショット単独は否定例として認められません）と任意の `known_good` 入力（`PASS` しなければなりません）で判定者構成を実行し、結果を保護された `judges/<config-id>/calibration.json` に保存します。モデルやプロファイル、採点ポリシー、基準セットが変わると較正は古くなります。

<a id="verdicts-and-derived-outcomes"></a>
## 判定と導出される結果

`harneloop verdict add` は、終了済み実行の一つの基準について一つの判定を `runtime/runs/<run-id>/verdicts.yaml` に記録します。ソースは判定の裏付けを示します。

| ソース | 必要なもの | 決められること |
| --- | --- | --- |
| `discriminating_check` | 証拠（`criteria.yaml` の証明がない場合はネガティブコントロールも） | どの基準でも不合格。`criteria.yaml` に現在の識別力ある証明がある場合（`criteria.yaml` のないユニットでは指定されたネガティブコントロールがある場合）に合格 |
| `executed_probe` | 証拠 | どの基準でも合格または不合格 |
| `check` | 証拠 | 常に不合格。基準に `criteria.yaml` の現在の識別力ある証明がある場合だけ合格 |
| `judge` | 判定者の構成 | 現在の較正がある場合に、プローブ必須の不確実性カテゴリを持たない純粋な評価型・視覚型基準 |
| `human` | レビュー担当者 | 評価型と視覚型の基準。不合格はどの基準でも有効です |

証拠は実行の成果物 ID か既存のファイルです。Harneloop はその SHA-256 を記録し、後で証拠が変わった合格は数えられなくなります。実行済みプローブは `executed_probe` 判定を書き込みます。判定者の判定は、純粋な `judged` と `visual` 基準で、判定者構成に `judges/<config-id>/calibration.json` の現在の較正がある場合に限り決定力を持ち、計算型またはプローブ必須の基準を判定者 PASS だけで受け入れることはありません。

`harneloop attempt plan` は、`criteria.yaml` がある場合にそこから基準を固定します。明示的な `--criterion ID=KIND:STATEMENT` フラグ（種類は `computed`、`judged`、`visual`）と `--success-check` フォールバック（`check-1`、`check-2` など）は引き続き使えます。停止記録が主張する基準や判定が挙げる基準のうち、計画で宣言されていないものは計算型として扱います。

`harneloop attempt conclude` が結果を導き、エージェントは判断とその理由だけを示します。基準は、決定力のある判定が一つでも不合格なら不合格、決定力のある判定が合格なら合格、それ以外は未決です。`criteria.yaml` があるユニットでは、計算チェックの判定が `accept` を支えるのは、その基準に現在の識別力ある証明がある場合だけです。結果は、すべての基準が合格なら `pass`、一部だけ合格なら `partial`、合格がなく一つ以上が不合格なら `fail`、それ以外は `inconclusive` です。期待する成果物が欠けると `pass` は `partial` になります。`accept` の判断は、結果が `pass` でない限り拒否されます。

旧オプション `--outcome` は非推奨です。警告付きで受け付けますが使われず、`claimed_outcome` として保存されます。今後のリリースで拒否されます。

<a id="drift-in-the-brief"></a>
## ブリーフのドリフト

`harneloop brief` と `.evolve/SESSION_BRIEF.md` は次を示します。

- 試行の結論がなく、候補の証拠にもベンチマーク行にも使われていない終了済み実行
- 現在のベースに対する証拠がないまま N 日を過ぎた未完了の候補（既定は 7 日。`harneloop settings set brief.stale_candidate_days N` または `--stale-after-days N` で設定）
- `false_completion` の停止
- 予算を残したオペレーター停止とそのメモ
- 最終停止時点で完了ゲートのチェックが未カバーまたは非識別のままだった試行
- `criteria.yaml` 内の計算基準で、未証明、識別力がない、または証明が古いもの
- 較正なしで使われた判定者、または較正が古くなった判定者
- 未解決のプローブエスカレーション（種類ごとに集計）と `judges/spec-questions.json` 内の未回答の仕様の質問
- 読み取れない記録

<a id="rollback"></a>
## ロールバック

ロールバックは以前の昇格済みスナップショットを復元します。手作業のコピーではなく、来歴を伴うフレームワーク操作として行います。

<a id="wait-and-stop"></a>
## 待機と停止

実行ライフサイクルは明示的な待機と停止をサポートします。

待機は成果物の遅延、人によるレビュー、ジョブの待ち行列、クールダウン、インフラ再構築に対応します。

停止は十分な証拠、改善の頭打ち、能力限界の問題、許可の必要性、次の有用な手順が人や外部システムに依存する場合に対応します。

成果物に基づく進化ループの全体は [Harneloop の仕組み](../framework-process.md) を参照してください。
