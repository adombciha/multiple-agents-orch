# Multi-Agent Orchestrator

[English](README.md) | [繁體中文](README_zh-TW.md) | [日本語](README_ja.md) | [简体中文](README_zh-CN.md) | [Русский](README_ru.md)

計画、実装、QA、コードレビュー、最終報告を決定論的な状態機械で行う Python のマルチエージェント開発ワークフローです。

## 要件とインストール

shell で次のコマンドを実行します。デフォルトの Git worktree workflow には Git が必要で、Python 3、`requests`、`litellm` が必要です。テストには `pytest` を使用します。

```bash
git clone https://github.com/adombciha/multiple-agents-orch.git
cd multiple-agents-orch
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python orchestrator.py --help
```

任意で、同梱の agy plugin を `agy plugin install <repo>/plugins/multi-agents-guard` でインストールできます（`python3` が `PATH` 上にある必要があります）。orchestrator の呼び出し中、agy のコマンドおよびファイル書き込みツールを拒否し、その理由をモデルに伝えます。詳細は `plugins/multi-agents-guard/README.md` を参照してください。

## ワークフローとファイル

`start` は request を保存し、state を `PLANNING` に reset します。通常の state flow は次のとおりです。

```text
PLANNING → DEVELOPING_PLAN → REVIEWING_PLAN → IMPLEMENTING
→ TESTING → REVIEWING_CODE → WAITING_FOR_DELIVERY → COMPLETED
```

PM は要件を分析して任意の specialists を配置します。その結果は Architect の plan review に渡されます。RD はタスクを実装し、QA は設定済みの test command を実行して結果を報告します。Reviewer は要件、計画、tests、specialist の結果、Git diff を評価し、Assistant は完了時に `CHANGELOG.md` を作成します。

`init` は実行ディレクトリを作成します: Git repository 内では `.ai-company-<folder>-<branch>/`（例: folder `myapp`、branch `main` の場合は `.ai-company-myapp-main/`。`A-Za-z0-9._-` 以外の文字は `-` になります）、Git の外では `.ai-company/` です。branch を切り替えると別のディレクトリが選ばれます。`init` は正確なパスを表示し（`Created config: …`）、`ls -d .ai-company*` で一覧できます。これには `config.json`、`state.json`、`request.md`、`requirements.json`、プログラムが生成する人間向けの `requirements.md`、`implementation_plan.md`、`action_items.json`、agent outputs、`test_results.txt`、`qa_report.md`、`plan_review.json`、`plan_review.md`、`reviewer_output.json`、`reviewer_output.md`、`specialist_reviews.md`、`human_report.md`、`final_report.md` が含まれます。機械間のデータ交換には可能な限り JSON を使い、人間向けの出力には Markdown を使います。

## 設定

`.ai-company-*/config.json` を編集する前に `python3 orchestrator.py init` を実行してください。存在しない key には `orchestrator/core/config.py` のデフォルト値が使用されます。

| Key                                                                     | 用途とデフォルト動作                                                                                                                 |
| ----------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------ |
| `ollama_url`, `ollama_model`                                            | Ollama endpoint とデフォルト model（`auto`、`gemma4:latest`）。                                                                      |
| `test_command`, `max_revisions`                                         | QA command と自動 plan/code revision の上限。デフォルトは `python3 -m pytest -q` と `2` です。                                       |
| `max_plan_escalations`                                                  | code revision を使い切った後、owner review の前に Manager が再計画できる回数。デフォルトは `1`。                                     |
| `backends`                                                              | roles に割り当てる backend。                                                                                                         |
| `model_tiers`, `role_models`, `role_model_backends`, `role_model_tiers` | model のリストと role ごとの model/backend routing。                                                                                 |
| `use_ponytail`, `use_worktree`                                          | 簡潔な prompting と Git-worktree isolation。デフォルトはそれぞれ `false` と `true` です。                                            |
| `backend_escalation_path`, `staffing_limits`                            | backend escalation と RD/QA staffing の上限。                                                                                        |
| `telemetry_enabled`, `llm_usage_log`                                    | LiteLLM の token metadata 記録と JSONL path。デフォルトは workflow directory の `llm_usage.jsonl` で、prompt/output は保存しません。 |

既定の `ollama_url: "auto"` は loopback を先に確認し、失敗した場合は Windows／WSL の現在のデフォルトゲートウェイを取得して確認します。検出したアドレスはメモリ内だけに保持し、接続失敗時にモデルキャッシュとともに破棄して再検出します。中断した推論は自動再送せず、明示した URL の接続先は維持します。

```bash
python3 orchestrator.py set-ollama-url auto
```

## 自動モデル選択

Codex の `auto` は CLI の推奨モデルを使用します。AGY の `auto:gemini-neon-medium` は `agy models` を読み、一覧にある最新の Gemini Neon Medium を選択して、一覧を 5 分間キャッシュします。呼び出しごとに D3 ルーターがそのファミリーの low、medium、high のバージョンを順位付けし、別の effort を選ぶことがあります。ルーターが順位を返さない場合は、セレクターが指定した effort を使用します。その effort が一覧にない場合は、それより低い最も近い effort を使い、低いものがなければ高い最も近い effort を使います。`auto:gemini-neon-low`、`auto:gemini-hydrogen-medium`、`auto:claude-sonnet-medium`、`auto:claude-opus-medium` も使用できます。`agy models` に表示される任意の AGY モデル ID は明示指定でき、Gemini Neon、Gemini Hydrogen、Claude Sonnet、Claude Opus を含みます。明示指定した ID は固定されます。Claude モデルは AGY で利用できます。削除したのは独立した Claude Code と Grok backend です。

```bash
agy models
```

### 動的モデルルーティング

ローカル Ollama の実行では、`d3:4b` を Ollama の `/v1/systemone` endpoint 経由の判断専用ルーターとして使用します（`/api/chat` のタスク実行モデルとしては使用しません）。

- **モデルの検出**：設定済み Ollama endpoint の `/api/tags` からインストール済みモデルを動的に検出します。モデルの pull や削除は行いません。
- **プライバシー**：候補選択には role、短いタスク要約、候補モデルの説明のみを送信し、完全な task prompt はルーターに送信しません。
- **検証と fallback**：選択結果、confidence、インストール済み候補それぞれの確率を検証し、確率の高い順にローカルモデルを試します。低 confidence は記録しますが、有効な順位付けは使用します。endpoint／ルーターが利用できない場合や応答が無効な場合は、ローカルモデルの固定順序を使用します。タイムアウトが 3 回連続し、その間に成功した順位付けがない場合は、コマンドをまたいで数えたうえで、そのリクエストの残りでは router をスキップします。新しいリクエストを開始するか、Ollama アドレス、`ollama_router_model`、`ollama_router_timeout` を変更すると、再び試します。
- **任意の Gemini ルーター**：`config.json` で `"router_backend": "gemini"` を設定すると、同じ簡潔なリクエスト（role、タスク要約、候補モデルの説明）をローカルルーターではなく Google の Decisions API に送信します（`gemini_router_model`、既定値 `gemini-decision-1`）。API key は環境変数 `GEMINI_API_KEY` からのみ読み取ります。無料枠のデータは Google の製品改善に使われるため、有料枠の key を使用し、AI Studio で予算の上限またはアラートを設定してください。key がない場合、ルーターは警告を 1 回だけ記録し、固定順序を使用します。worker のサブプロセスは環境変数を引き継ぐため、key を参照できます。インストール済みモデルの検出には引き続き Ollama endpoint を使用し、モデルが見つからない場合はルーティングを行いません。
- **クラウドのレビューはクラウドに残す**：`architect` または `reviewer` の最初に設定された backend が `ollama` 以外の場合、ルーターがローカルモデルを先頭に順位付けしても、判定はローカルモデルが行いません。どのクラウドルートも応答できない場合、実行は `WAITING_FOR_OWNER` で一時停止します。`continue` はクラウドルートを再試行し、`set-backend <role> ollama` の後に `continue` を実行すると、ローカルのレビューを受け入れます（このロールのクラウドルートは削除されます）。
- **実行時のクラウド選択**：D3 はタスクごとに設定済み backend も順位付けします（`fixed_route_order` に列挙されたロールを除く）。Codex `auto` の候補モデルと推論強度は `codex debug models`、AGY `auto:*` の候補は `agy models` から取得します。ルーターに送るのは短いタスク要約のみです。明示指定モデルは固定し、検出や評価に失敗した場合は従来の route 順序と auto 動作を維持します。

## 自動 review と human review

Automatic review と owner review は異なる result 名と transition を使用します。

| 生成元    | Result        | 効果                                                                                                                                                                                                                           |
| --------- | ------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| QA        | `PASSED`      | `TESTING` から `REVIEWING_CODE` へ進みます。                                                                                                                                                                                   |
| QA        | `FAILED`      | QA fix task を作成して `IMPLEMENTING` に戻ります。`max_revisions` 到達時は `DEVELOPING_PLAN` に戻り Manager が再計画します（`max_plan_escalations` 回まで、デフォルト `1`）。その後は `WAITING_FOR_OWNER` で停止します。       |
| Reviewer  | `APPROVED`    | 完了まで進みます。                                                                                                                                                                                                             |
| Reviewer  | `REJECTED`    | reviewer fix task を作成して `IMPLEMENTING` に戻ります。`max_revisions` 到達時は `DEVELOPING_PLAN` に戻り Manager が再計画します（`max_plan_escalations` 回まで、デフォルト `1`）。その後は `WAITING_FOR_OWNER` で停止します。 |
| Architect | plan revision | `max_revisions` まで計画を修正し、その後は `WAITING_FOR_OWNER` で所有者の明示的な判断を待ちます。                                                                                                                              |

`max_revisions` のデフォルトは `2` ですが、実際の値は現在の `.ai-company-*/config.json` が制御します。QA と Reviewer の失敗は `code_revisions` を増やします。QA または Reviewer が `max_revisions` を使い切った場合、あるいは Developer が同じエラーを 3 回繰り返した場合やタスクごとの呼び出し上限を使い切った場合、workflow は `code_revisions` と `plan_revisions` を `0` にリセットして Manager の再計画のために `DEVELOPING_PLAN` に戻ります（最大 `max_plan_escalations` 回、デフォルト `1`）。owner review は、それらの再計画を使い切った後にのみ作成されます。AI backend failure、test-command の非ゼロ exit status、その他の command error は execution failure です。owner による明示的な `reject` decision とは異なります。

`WAITING_FOR_OWNER` では `approve` または `review` を使用します。

| Decision | 意味                               | 後続の動作                                                                                                                                |
| -------- | ---------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------- |
| `pass`   | 保存済みの通過パスを受け入れます。 | 記録済みの `pass_state` から再開し、必要なら `--run` で続行します。                                                                       |
| `revise` | もう一度の実装を要求します。       | `code_revisions` を増やし、`HUMAN-REVIEW-N` を追加して `IMPLEMENTING` に移動します。以前の automatic retry threshold には妨げられません。 |
| `reject` | この workflow 結果を拒否します。   | `FAILED` に移動し、通常の実行は停止します。                                                                                               |

`approve` は停止中の通過パス用のショートカットです。成功した `review` output は次の内容で識別できます。

```text
Human review '<decision>' recorded; workflow moved to <STATE>.
```

現在の state と revision counts は `python3 orchestrator.py status` で確認します。繰り返しの timeout により router をスキップしている間は、`Ollama router: off` で始まる行も表示されます。`--run` は選択した decision の後に実行可能な workflow が残る場合だけ loop を続け、`reject` の後は実行しません。

## 操作と障害からの復帰

`python3 orchestrator.py pause` はステップ終了後に停止します。`python3 orchestrator.py deliver` は交付スナップショットを表示します。トップレベルの `python3 orchestrator.py reject` は worktree を削除して計画に戻ります。実行を終了する `review reject` とは異なるため、明示的に判断してください。

QA 応答の先頭行は `QA_STATUS: PASSED` または `QA_STATUS: FAILED` とし、否決には失敗の証拠と修正内容が必要です。無効な応答は一度だけ訂正を要求し、それでも無効なら `QA_RESPONSE` として一時停止します。続行時は `TESTING` を再実行し、不具合タスクの追加や Developer の減点は行いません。テストの終了コードが非ゼロなら合格にはなりません。

GUI は状態に応じて、審査に基づく修正、明示的な承認、現在のタスクの再試行、ステップ終了後の停止を提示します。失敗した経路を消去して再試行する操作は別途確認が必要で、token を追加消費する可能性があります。操作受付後もバックグラウンドで準備中の場合があります。再試行前に状態とエラーを確認してください。交付は Git の影響表示後に二度目の確認が必要です。通常の続行ではマージしません。

Architect／Manager の修正理由は再起動後も保持し、新しい計画の保存成功後に消費します。試行回数とは独立して管理します。ステップ間で `config.json` または状態の再読み込みに失敗した場合（例: 実行途中で設定が壊れた場合）、`run` は `WAITING_FOR_OWNER` で一時停止し、エラーを `human_report.md` に書き出します。修正してから `continue` を使用してください。

```bash
python3 orchestrator.py gui
python3 orchestrator.py status
python3 orchestrator.py continue --clear-route-failures
```

[GUI 操作](docs/chairman-gui.md)と[状態遷移](docs/workflow-fsm.md)を参照してください。`python3 verify_alignment.py` は共通の実行例、コードフェンス、ローカル／共通リンク、CLI リファレンス表のコマンド一覧を検査します。翻訳の意味や外部 URL の到達性は保証しません。オフライン CI は Python 3.12／3.13 で一時 Git worktree と実際の交付を検証します。実モデルの互換性は別途確認が必要です。

## CLI リファレンス

現在の command list は `python3 orchestrator.py --help` で確認します。以下の command はすべて repository root から実行します。`init`、`start`、`--help` 以外は初期化済みの `.ai-company-*/` directory（上記の run directory）が必要です。

| コマンド      | 構文                                                                                                                                                                         | 必須 arguments                                                                                | 任意 arguments / デフォルト                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       | 出力、前提条件、例                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| ------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Help          | `python3 orchestrator.py --help`                                                                                                                                             | None                                                                                          | `-h`, `--help`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    | commands を出力して終了します。`python3 orchestrator.py --help`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `init`        | `python3 orchestrator.py init`                                                                                                                                               | None                                                                                          | None                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              | `.ai-company-*/config.json` と state files を作成します。`python3 orchestrator.py init`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `start`       | `python3 orchestrator.py start <prompt> [--image PATH] [--research]`                                                                                                         | `prompt`: development request                                                                 | `--image PATH`: UI/UX のビジュアルレビュー用のスクリーンショットまたはモックアップのパス。繰り返し指定可能。`--research`: Sales と RA の調査のみを実行し、コード交付 role をスキップして Git 交付なしで完了します                                                                                                                                                                                                                                                                                                                                                                                                                 | 初期化して request を保存し、`PLANNING` に reset します。agents は実行しません。`python3 orchestrator.py start "Add a command and tests"`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `step`        | `python3 orchestrator.py step`                                                                                                                                               | None                                                                                          | None                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              | state-machine step を 1 回実行します。選択した AI CLIs、Ollama、Git worktree support が必要になる場合があります。`python3 orchestrator.py step`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `run`         | `python3 orchestrator.py run`                                                                                                                                                | None                                                                                          | None                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              | `COMPLETED`、`WAITING_FOR_OWNER`、`FAILED` まで実行します。`COMPLETED` に到達した直後の run の最終ステップが失敗した場合は `Could not finish the completed run: ...` を出力して終了コード 1 で終了します。原因を修正してから再度実行してください（`continue` は完了済みの run を受け付けません）。`python3 orchestrator.py run`                                                                                                                                                                                                                                                                                                         |
| `continue`    | `python3 orchestrator.py continue [--clear-route-failures]`                                                                                                                  | None                                                                                          | `--clear-route-failures`: 続行前に、アクティブな task の一時的および contract の route failure キャッシュを消去します（追加の token を消費する場合があります）                                                                                                                                                                                                                                                                                                                                                                                                                                                                    | 既存の approve/revise の決定を使って自動的に再開します。`COMPLETED` と `FAILED` の run は拒否し（`Workflow cannot be continued from its terminal state.`）、delivery 待ちの run も拒否します。その場合は `deliver` で preview を表示します。`require_delivery_confirmation: false`、acceptance criteria がなく worktree もない run では、`continue` と `deliver` のどちらでも、確認なしでその run を完了します。`python3 orchestrator.py continue`                                                                                                                                                                                      |
| `pause`       | `python3 orchestrator.py pause [--cancel] [--cancel-model]`                                                                                                                  | None                                                                                          | `--cancel`: 保留中の pause request を取り消す；`--cancel-model`: 現在の CLI model call を取り消して pause します（`--cancel` と併用できません）                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   | 現在の workflow step の後に pause するよう要求します。`--cancel-model` を指定しない限り、実行中の model call は中断しません。`python3 orchestrator.py pause`                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `deliver`     | `python3 orchestrator.py deliver [--confirm TOKEN] [--verify CRITERION STATUS] [--revise CRITERION] [--snapshot ID] [--reason TEXT]`                                         | None                                                                                          | `--confirm TOKEN`: 以前に表示された preview を確認する；`--verify CRITERION STATUS`: criterion の手動受け入れ結果（`passed` または `failed`）を記録する；`--revise CRITERION`: criterion の修正を要求する（繰り返し可）；`--snapshot ID`: verification または revisions 用に表示された snapshot ID；`--reason TEXT`: 観察された証拠、修正指示、または保留中の criteria を受け入れる理由。`--confirm`、`--verify`、`--revise` は同時に使用できません                                                                                                                                                                               | token なしでは現在の Git preview を表示して保存します。表示された token を指定すると、内容が最新かを再確認して merge します。内容が変わった場合は新しい preview と確認が必要です。`python3 orchestrator.py deliver --confirm 0123456789ab`                                                                                                                                                                                                                                                                                                                                                                                              |
| `gui`         | `python3 orchestrator.py gui [--port PORT]`                                                                                                                                  | None                                                                                          | `--port`: デフォルトは `gui_port`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 | 同一 origin からのリクエストのみを受け付ける dashboard を起動します（`Host`/`Origin` の確認に加え、`POST` では CSRF cookie と header を要求）。`127.0.0.1` のみに bind します。`python3 orchestrator.py gui`                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `status`      | `python3 orchestrator.py status`                                                                                                                                             | None                                                                                          | None                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              | state、revision counters、選択済み backends、test command、action items を出力します。`python3 orchestrator.py status`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `approve`     | `python3 orchestrator.py approve [--run] [--clear-route-failures]`                                                                                                           | None                                                                                          | `--run`: approval 後に続行、デフォルトは off。`--clear-route-failures`: approval の前に、アクティブな task の一時的および contract の route failure キャッシュを消去します（追加の token を消費する場合があります）                                                                                                                                                                                                                                                                                                                                                                                                               | `WAITING_FOR_OWNER` でのみ有効です。記録済み state から再開します。`python3 orchestrator.py approve --run`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `review`      | `python3 orchestrator.py review {pass,revise,reject,preview-plan,preview-existing,accept-existing} [--reason TEXT] [--snapshot ID] [--run] [--reset-revisions] [--remember]` | `decision`: `pass`、`revise`、`reject`、`preview-plan`、`preview-existing`、`accept-existing` | `--reason TEXT`: `revise` の plan feedback（他の decision では拒否されます）。`--snapshot ID`: `accept-existing` 用に `preview-existing` が表示する snapshot ID。`--run`: `pass`、`revise`、`accept-existing` の後に続行、デフォルトは off。`--reset-revisions`: Architect/Manager 以外の pause で `revise` を使う場合に code revision counter を先にクリアし、auto-revise loop に新しい `max_revisions` の予算を与えます（すぐに再 pause しません）。現在の worktree と tasks は保持されます（`reset` と異なります）; `--remember`：`revise --reason` と併用すると、理由を `manager` family の owner decision としても保存します | `WAITING_FOR_OWNER` でのみ有効です。`preview-plan` は plan approval を待つ間、提案された acceptance criteria を表示します。`preview-existing` は既存の変更と snapshot ID を表示します。`accept-existing --snapshot ID` でそれらを受け入れます。pause が Architect または Manager から来た場合、`revise` は implementation approval を取り消し、feedback を plan revision に戻し、plan revision count を 0 にリセットします（code は修正しません）。この `reject` decision は run を `FAILED`（終了状態）にします。下記のトップレベル `reject` command とは別の操作です。`python3 orchestrator.py review revise --run --reset-revisions` |
| `reject`      | `python3 orchestrator.py reject [--run]`                                                                                                                                     | None                                                                                          | `--run`: reject 後に続行、デフォルトは off                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        | project 全体を `PLANNING` に戻しますが、**保存済みの request prompt は保持する**ため、同じ依頼から再計画され、再入力は不要です。dirty な worktree または未マージの branch は、先に `.ai-company-archive/` にバックアップされてから削除されます。`reset` と同じです。以前の plan と code review のファイル（`plan_review.*`、`reviewer_output.*`）は削除されます。`WAITING_FOR_OWNER` に限らず、どの state でも使えます。`python3 orchestrator.py reject --run`                                                                                                                                                                          |
| `reset`       | `python3 orchestrator.py reset [--state STATE]`                                                                                                                              | None                                                                                          | `--state STATE`: デフォルトは `PLANNING`。既知の workflow state（例: `PLANNING`、`IMPLEMENTING`）である必要があり、それ以外の値は何もリセットされる前に拒否されます                                                                                                                                                                                                                                                                                                                                                                                                                                                               | revision/runtime routing data を消去し、worktree を merge せず削除し、以前の plan と code review のファイルを削除して、選択した state を保存します。`python3 orchestrator.py reset --state DEVELOPING_PLAN`                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `set-backend` | `python3 orchestrator.py set-backend <role> <backend>`                                                                                                                       | `role`、`backend`                                                                             | None                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              | config の `backends` を更新し、そのロールの `role_model_routes` を選択した backend のみに設定します（その backend 上の既存 route は固定モデルを維持）。そのため D3 と fallback route が呼び出しを別の backend に送ることはありません。roles: `manager`、`architect`、`developer`、`reviewer`、`qa`、`assistant`、`ra`、`security`、`sales`、`sre`、`devops`、`uiux`、`uiux_visual_review`、`fae`、`integration`。backends: `ollama`、`codex`、`agy`。`developer` と `qa` は senior/middle/junior routes を更新します。`python3 orchestrator.py set-backend reviewer agy`                                                                |
| `staff`       | `python3 orchestrator.py staff <subcommand>`                                                                                                                                 | `subcommand`：`report`、`promote`、`revert` のいずれか                                        | `promote` は `<role>`（`developer_middle` または `developer_senior`）と `--model` が必須。`revert` は `<id>` が必須で、`--force` は任意                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           | `promote` は developer レベルを指定した Ollama モデルに割り当てて `brain.db` に記録し、`revert` はロールの以前の設定を戻し、`report` はスタッフ担当率、成績、昇格候補、試用期間、昇格の一覧を表示します。 `python3 orchestrator.py staff report`                                                                                                                                                                                                                                                                                                                                                                                        |
| `doctor`      | `python3 orchestrator.py doctor`                                                                                                                                             | None                                                                                          | None                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              | 読み取り専用の環境チェック：設定で使われているのに `PATH` にない backend CLI、設定されているのに `/api/tags` に未インストールの Ollama モデル（または到達・読み取りできない Ollama 端点）、さらに worktree で実行する Git workspace で `test_command` に `PYTHONPATH` が設定されていない場合に `.venv`／`venv`／`$VIRTUAL_ENV` 内でこの checkout を指している editable install を報告します。モデルは呼び出さず、ファイルも書き込みません。問題がなければ終了コード 0、あれば 1 を返します。`python3 orchestrator.py doctor`                                                                                                            |
| `task`        | `python3 orchestrator.py task --role ROLE --prompt-file FILE --workspace DIR [--json]`                                                                                       | None                                                                                          | `--role`、`--prompt-file`、`--workspace`：すべて必須；`--json`：通常の返信の代わりに 1 行の JSON（`status`、`backend`、`model`、`result`、`files_changed`、`reason`）を出力                                                                                                                                                                                                                                                                                                                                                                                                                                                       | 外部 pipeline 向けの 1 回のモデル呼び出しで、テキストのみを返します。カレントディレクトリの project（`init` を実行した場所）の config を読み、ロールに設定された route と router を使い、ロールの既定 backend には fallback しません。state、config、status、使用量、ロールメモリ、スコアは書き込まず、developer、architect、reviewer ロールは拒否します。テキストのみで、ファイルは変更しません。成功は終了コード 0、モデルが実行されなかった場合は 3、それ以外の失敗は 1 です。 `python3 orchestrator.py task --role assistant --prompt-file prompt.txt --workspace . --json`                                                         |

各 subcommand も `--help` をサポートします。例: `python3 orchestrator.py review --help`。無効な role/backend/decision の値は argparse に拒否されます。`.ai-company-*/` がない場合、`status`、`approve`、`review`、`reset`、`set-backend`、`weights`、`roster`、`vendors`、`brain`、`staff`、`doctor` は初期化が必要だと報告します。`approve` と `review` は `WAITING_FOR_OWNER` 以外の state も拒否します。state による拒否、`.ai-company-*/`（または不正な status snapshot）がない場合の `status`、`approve`、`review`、`continue`、`reject`、`reset`、`set-backend`、`weights`、`roster`、`vendors`、`brain`、`doctor`、不正な `start --image`、範囲外の `weights set` 値、およびサブコマンドなしの `brain` は、終了コード 1 で終了します。実行ロックを取る別のコマンドにブロックされた場合（`Another command is running: ...`）や、実行時エラー（例: `continue` が拒否された場合）で失敗した場合、トレースバックなしで理由を表示し、終了コード 1 で終了します。`staff promote` と `staff revert` は実行ロックを取ります。失敗した `staff` コマンドと、サブコマンドなしの `staff` は終了コード 1 で終了します。`task` は実行ロックを取得しないため、ワークフロー実行がロックを保持している間も実行されます。成功時は終了コード 0、モデルが実行されなかった場合（route がない、Ollama に到達できない、またはモデルがない、busy、context が大きすぎる、discovery の失敗）は 3、それ以外は 1 で終了します。`python3 -m orchestrator.main` は `orchestrator.py` と同じ終了コードを返します。

### よく使う CLI の手順

最小限のローカル設定とタスク:

```bash
python3 orchestrator.py init
python3 orchestrator.py start "Add contact search and tests"
python3 orchestrator.py step
python3 orchestrator.py status
```

通常の自動 workflow を実行します（設定済み backends と、デフォルトでは Git が必要です）。

```bash
python3 orchestrator.py run
```

サポートされる backend を設定するか、workflow 実行前に AGY モデルを選択します。

```bash
python3 orchestrator.py init
python3 orchestrator.py set-backend reviewer agy
# Edit .ai-company-*/config.json to pin role_model_routes.ra[0][1] if needed.
agy models
```

停止した review を処理します。

```bash
python3 orchestrator.py review pass --run
python3 orchestrator.py review revise --run
python3 orchestrator.py review reject
```

## 自動 weighting と role-play staffing

このシステムは internal staff（Ollama）と有料 vendor（Codex、Agy）の実際の performance に基づき、trust weight と voting influence を調整します。

### Staff と vendor

- **Internal staff**: `ollama` backend に routed された `developer_senior/middle/junior` と `qa_senior/middle/junior` roles は、蓄積する trust weight（`worker_weights`）を持つ無料の長期 staff として扱われます。
- **Paid vendors**：`codex` 和 `agy` CLI backends 由 `vendor_scores` 独立跟踪。
- **スタッフ担当率**：Ollama が納品し、フォールバック納品ではない合格タスクを合格タスクで割った値で、全ブランチの直近 1 回と直近 20 回の試行を対象にします。`staff report` は、最初のルート（レベル、バックエンド、モデル、難易度）ごとの成績、昇格候補（下位レベルの Ollama モデルで、タスク数が `staff_promotion_min_tasks` 以上、一回で通った割合が `staff_promotion_min_first_pass` 以上、引き継ぎ割合が `staff_promotion_max_handoff` 以下、かつ上位レベルが外注のもの）、有効な昇格の試用期間レポート、昇格の一覧、帰属できないタスク結果の件数もあわせて表示します。`brain.db` だけを読み、モデルは呼び出しません。GUI の `staff` レポートも同じ内容を表示します。

### Trust weight と scoring event

- 各 role（`rd`/`qa`）x level（`senior`/`middle`/`junior`）には、`0.2` から `3.0` の trust weight があり、`worker_weights` の値がデフォルトになります。
- スコアリング event は EWMA（exponentially weighted moving average）update を発生させ、時間とともに weight を少しずつ調整します。weight が上がるのは、一回で通ったタスク完了だけです。QA の失敗、Reviewer の差し戻し、上位の developer レベルへのエスカレーションはその developer の weight を下げ、オーナーが QA の失敗を覆すと FAILED に投票した QA レベルの weight が下がります。QA の合格と Reviewer の承認は weight を変えません。vendor は代わりに独自の scorecard を更新するため、両者が互いに干渉することはありません。

### QA weighted voting

- QA は unanimous agreement を必要としなくなりました。各 level の vote は trust weight で重み付けされ、weighted ratio が `qa_vote_threshold`（デフォルト `0.6`）に達すると run は pass します。test-command の non-zero exit code は、vote にかかわらず run を直ちに fail させます。
- weighted majority が minority の FAILED vote を覆した場合、その dissent は QA report に記録され、Reviewer に second check として提示されます。後で human が QA failure を覆した場合、FAILED と投票した level(s) は false positive として penalty を受けます。

### Manager performance review

- 各 run の終了時に、Manager はその run の telemetry に基づいて、`weight_adjustment_max_delta`（デフォルト `0.3`）以内の小さな（±）weight adjustment を提案します。adjustment は legal range に clamp され、自動的に config に書き戻されます。Vendor scorecard は informational only であり、この review では変更されません。

### Daily roster

- task の staffing 前に、Manager は当日の roster を読み取ります。そこには、どの internal staff role が online か（Ollama に reach 可能か）、どの vendor が利用可能か、各自の current weight または rating が含まれます。
- assigned level が offline の場合、task は最も近い available level に自動 reassignment されます。他の条件が同等なら、より高い weight/rating が優先されます。

### Vendor firefighting

- internal staff が task で継続的に苦戦している場合（revision が少なくなった、trust weight が低下しすぎた、または Ollama に reach できない場合）、システムは `backend_escalation_path` のうち Developer role の `role_model_routes` に含まれる、最も高く rating された利用可能な vendor に task を自動的に引き継がせ、firefight させます。Ollama のみの route を持つ role では task はそのまま保持されます。これは deterministic な decision であり、別の model call ではありません。

### Internal company memory（brain）

- Owner decision（`brain remember`、`review revise --reason … --remember`）は `[ROLE_MEMORY]` ブロックとして、その role family の全 backend（codex、agy、ollama、gpt などの vendor を含む）の system prompt に注入されます。書き込み時に、その family が経路に持つ最も厳しい backend の文字数予算（ollama 2000、codex と agy 6000）で検査し、長すぎる decision は切り詰めずに拒否します。config の `role_memory_enabled` を `false` にすると注入を止められます。
- 旧 `memories` テーブル（`brain search`、`brain prune`）はどの prompt にも注入されなくなりました。
- attempt が記録されるたびに、`.ai-company-*/` の `memory_report.md` が書き直されます（`brain.db` から model を呼ばずに計算した指標と baseline の進捗）。GUI の reports に表示され、新しい run を開始しても保持されます。
- `brain-training.db` は `brain.db` の隣に置かれ、run の model 呼び出し（role、実際の backend、実際に応答した model、成否、system prompt・prompt・出力の本文。同じ本文は 1 回だけ）を保存します。保持するのは直近 20 run だけです。delivery に含まれず承認時の baseline からも除外されますが、ファイル内容や秘密情報を含むことがあります。手動の `git add -A` で commit されないように、プロジェクトの `.gitignore` に `brain.db*` と `brain-training.db*` を追加してください。
- `role_memories` の学習済み memory は、gate 付きの retrospective からだけ作られます。Developer の繰り返し失敗や negative event がキューに入り、次の attempt で 1 本だけの `memory_retro_<family>` route に最大 3 件を求めます。各項目は code が検査し（lesson は Developer のみ、trigger key ごとに 1 本まで、300 文字以内、prompt marker 禁止、trigger event と共通の語を含むこと、近似重複は不可）、trial として書き込みます。QA、Reviewer、Architect の memory は `brain approve` を待ちます。event log（`memory_events`）に書き込むのは固定された code hook だけです。
- baseline（20 回の attempt 記録、または `role_memory_baseline_override`）に達すると、`[ROLE_MEMORY]` block に学習済み memory も入ります。trigger file が task と重なるか、trigger key がこの attempt ですでに失敗した active または trial の Developer lesson を最大 3 件（trial は 1 件まで）、さらに task や request に合う active または trial の expertise を 1 件です。budget が足りないときは学習済み memory から外し（expertise、trial lesson、active lesson の順）、report に載せます。注入された学習済み memory は、最初の注入より後の event で attempt ごとに 1 回評価されます。3 回以上注入され helped が not helped より 2 多ければ active になり、not helped が 2 上回るか、trial のまま 6 回注入されると retired になります。`brain restore <id>` で retired の memory を trial に戻せます。

### New CLI commands

| Command                                                                 | Description                                                                                                                                                          |
| ----------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `weights`                                                               | 現在の internal staff trust weight を表示します。                                                                                                                    |
| `weights set <role> <level> <value>`                                    | weight を手動で上書きします。                                                                                                                                        |
| `roster`                                                                | 今日利用可能な RD/QA role（staff と vendor）を表示します。                                                                                                           |
| `vendors`                                                               | paid-vendor scorecard を表示します。                                                                                                                                 |
| `brain search <query>`                                                  | internal company memory を検索します。                                                                                                                               |
| `brain prune [--keep N]`                                                | 古い memory を削除し、最新の N 件だけを保持します。                                                                                                                  |
| `brain report [--runs N]`                                               | 直近 N 回の attempt の role memory 指標と baseline の進捗を表示します。                                                                                              |
| `brain list [--role R] [--kind K] [--status S] [--all] [--enforceable]` | role memory を 1 行ずつ一覧表示します。retired は `--all` か `--status` を指定しない限り表示されません。; `--enforceable`: trigger key 付きの active lesson だけ     |
| `brain show <id>`                                                       | 1 件の role memory を、元のイベント、注入履歴、retire 理由とともに表示します。                                                                                       |
| `brain remember [--role R] [--kind K] [--replace ID] <text>`            | owner decision を保存します（`--role` は family または `all`、`--kind` は `decision` か `expertise`）。`--replace ID` で既存の 1 件を書き換えます                    |
| `brain forget <id>`                                                     | owner decision を削除するか、学習済みの memory を理由 `owner` で retire します                                                                                       |
| `brain approve <id>`                                                    | 学習済みの QA/Reviewer/Architect memory を承認し、trial を始めます                                                                                                   |
| `brain restore <id>`                                                    | retired の学習済み memory を、カウントをリセットして trial に戻します                                                                                                |
| `brain enforce <id>`                                                    | trigger key を持つ active な lesson について、テストまたは lint ルールを追加する通常の request を開始します。run が進行中なら request を表示して終了コード 1         |
| `staff report`                                                          | スタッフ担当率、成績、昇格候補、試用期間レポート、`brain.db` に記録されたスタッフ昇格を表示します。                                                                  |
| `staff promote <developer_middle\|developer_senior> --model M`          | その developer レベルをインストール済みの Ollama モデル `M` に割り当て、記録します。`M` がそのレベルの昇格候補でない場合は警告を表示しますが、そのまま適用されます。 |
| `staff revert <id> [--force]`                                           | そのロールの設定を昇格前に戻します。                                                                                                                                 |

### New configuration keys

`worker_weights`、`qa_vote_threshold`、`weight_adjustment_max_delta`、`vendor_scores`、`vendor_hire_min_jobs`、`brain_db`、`fixed_route_order`、`staff_promotion_min_tasks`、`staff_promotion_min_first_pass`、`staff_promotion_max_handoff`（デフォルトは `orchestrator/core/config.py` を参照）。`fixed_route_order` には、router がバックエンドの順序を並べ替えないロールを列挙します。これらのロールは `role_model_routes` の設定順に試行されます。router は引き続き Ollama モデルの中から選択し、その候補は `role_model_tiers` で決まります。`staff promote` はロールをこのリストにも追加します。昇格後のロールは、トークンやクォータの失敗が起きても別の Ollama モデルには切り替わりません。クラウドへのフォールバックは、route に残した agy です。昇格後に `set-backend` でこのロールを変更した場合、`staff revert` は拒否して差分を表示し、`--force` を付けると元の値を書き戻します。

## テストと検証

repository root から test dependencies をインストールし、利用可能な checks を実行します。

```bash
python3 -m pip install requests pytest
python3 -m pytest -q
python3 -m pytest -q test_orchestrator.py
python3 -m pytest -q test_orchestrator.py::test_initialized_orchestrator_fixture_loads_temp_config_and_state
python3 verify_alignment.py
git diff --check
```

tests は mocks、fixtures、temporary directories を使用し、外部 AI 認証は不要です。pytest 成功時の終了コードは `0` です。`git diff --check` で基本的な空白を確認できます。

実際の workflow 実行には、選択した backend CLI と login、`ollama` roles 用にアクセス可能な Ollama server、`use_worktree` が true の場合の Git worktree support が必要です。対象プロジェクトに別の command が必要な場合は、`.ai-company-*/config.json` の `test_command` で test commands を変更できます。

## 範囲と制限

- Specialist selection is dynamic; no CLI command forces RA or Sales for a task.
- AGY auto selectors require `agy models` to succeed; explicit model IDs stay pinned.
- `set-backend` supports only the documented roles and backend values.
- `reset --state` は既知の workflow states のみを受け付けます。未知の値はエラーで終了し、何も変更しません。
- AI workflow commands は対象プロジェクトの Git worktree を変更する可能性があり、provider usage または料金が発生することがあります。

## Future Direction

This project aims to evolve from a deterministic multi-agent orchestration framework into an AI organization simulator capable of dynamically forming engineering teams, allocating responsibilities, and governing autonomous collaboration.
