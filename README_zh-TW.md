# Multi-Agent Orchestrator

[English](README.md) | [繁體中文](README_zh-TW.md) | [日本語](README_ja.md) | [简体中文](README_zh-CN.md) | [Русский](README_ru.md)

這是一個基於 Python 的多代理開發流程，使用確定性狀態機完成規劃、實作、QA、程式碼審查和最終報告。

## 系統要求與安裝

請在 shell 中執行以下命令。預設 Git worktree 流程需要 Git；專案需要 Python 3。專案使用 `requests`、`litellm`，測試也使用 `pytest`。

```bash
git clone https://github.com/adombciha/multiple-agents-orch.git
cd multiple-agents-orch
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python orchestrator.py --help
```

最後一條命令只驗證 CLI 能載入，不會連線至 AI backend 或建立 worktree。專案沒有 `--version` 選項。

要執行 AI workflow，請安裝並登入選定的 CLI backend（`codex` 或 `agy`），或為 `ollama` role 執行 Ollama 服務。只有在 Git worktree 隔離不可用或不需要時，才將 `use_worktree` 設為 `false`。

可選擇使用 `agy plugin install <repo>/plugins/multi-agents-guard` 安裝隨附的 agy plugin（需要 `python3` 位於 `PATH` 上）。在 orchestrator 呼叫期間，它會拒絕 agy 的命令與檔案寫入工具，並告知模型原因；任一角色使用 `agy` 時，`python3 orchestrator.py doctor` 會回報缺少的 plugin。詳見 `plugins/multi-agents-guard/README.md`。若 `plan` 或結構化 JSON 的 `agy` 呼叫在 sandbox 拒絕工具後仍以結束碼 0 回傳 `SUCCESS` 空白最終回覆，orchestrator 會在同一路由與同一模型重試一次並明確提醒不可呼叫工具，若仍為空才判定為嚴格契約失敗。

## Workflow 與檔案

`start` 儲存 request 並將 state 重設為 `PLANNING`。正常 state 流程如下：

```text
PLANNING → DEVELOPING_PLAN → REVIEWING_PLAN → IMPLEMENTING
→ TESTING → REVIEWING_CODE → WAITING_FOR_DELIVERY → COMPLETED
```

PM 分析需求並安排可選 specialists。其結果會提供給 Architect 進行 plan review。RD 實作任務，QA 執行設定的 test command 並報告結果，Reviewer 評估需求、計畫、測試、specialist 結果和 Git diff，Assistant 在完成後建立 `CHANGELOG.md`。

`init` 建立執行目錄：在 Git repository 中為 `.ai-company-<folder>-<branch>/`（例如 folder `myapp`、branch `main` 為 `.ai-company-myapp-main/`；`A-Za-z0-9._-` 以外的字元會變成 `-`），Git 之外則為 `.ai-company/`。切換 branch 會選到不同目錄。`init` 會印出確切路徑（`Created config: …`），`ls -d .ai-company*` 可列出。其中包括 `config.json`、`state.json`、`request.md`、`requirements.json`、由程式產生的人類可讀 `requirements.md`、`implementation_plan.md`、`action_items.json`、agent 輸出、`test_results.txt`、`qa_report.md`、`plan_review.json`、`plan_review.md`、`reviewer_output.json`、`reviewer_output.md`、`specialist_reviews.md`、`human_report.md` 和 `final_report.md`。機器交換資料優先使用 JSON，人類閱讀使用 Markdown。

## 設定

編輯 `.ai-company-*/config.json` 前先執行 `python3 orchestrator.py init`。缺少的鍵會使用 `orchestrator/core/config.py` 中的預設值。

| Key                                                                     | 用途與預設行為                                                                                                     |
| ----------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------ |
| `ollama_url`、`ollama_model`                                            | Ollama endpoint 與預設 model（`auto`、`gemma4:latest`）。                                                          |
| `ollama_keep_alive`                                                     | Ollama model 在回覆後保留於記憶體的時間；預設 `0`，每次回覆後立即卸載以釋放 VRAM。                                 |
| `test_command`、`max_revisions`                                         | QA command 與自動 plan/code revision 上限；預設值為 `python3 -m pytest -q` 和 `2`。                                |
| `max_plan_escalations`                                                  | code revision 用盡後，所有者審核前 Manager 可重新規劃的次數；預設 `1`。                                            |
| `backends`                                                              | 分配給各 role 的 backend。                                                                                         |
| `model_tiers`、`role_models`、`role_model_backends`、`role_model_tiers` | legacy model 清單及每個 role 的主要 model/backend 路由。                                                           |
| `role_model_routes`                                                     | 每個既有 role 的跨 backend model 回退鏈；依表格順序嘗試，quota 耗盡的 backend 會在本次 workflow 跳過。             |
| `use_ponytail`、`use_worktree`                                          | 極簡提示與 Git-worktree 隔離；預設分別為 `false` 和 `true`。                                                       |
| `backend_escalation_path`、`staffing_limits`                            | backend 升級路徑及 RD/QA staffing 限制。                                                                           |
| `telemetry_enabled`、`llm_usage_log`                                    | LiteLLM token metadata 記錄開關與 JSONL 路徑；預設記錄到 workflow 目錄的 `llm_usage.jsonl`，不保存 prompt/output。 |

預設 `ollama_url: "auto"` 會先測試 loopback，失敗後即時讀取並測試 Windows／WSL 的預設閘道。偵測位址只保留在記憶體；連線失敗會清除位址與模型快取，後續呼叫會重新偵測。中斷的推論不會自動重送；手動指定網址仍使用原目的地。

```bash
python3 orchestrator.py set-ollama-url auto
```

## 建議角色與模型路由

下表保留早期本機實測的路由範例，不代表目前安裝模型或執行順序。執行時以現有 config、可用模型探索與 D3 排序為準；不要因範例列出某個模型就下載或固定使用它。

| 角色                | 何時 invoke                                | 主要模型                      | 回退 1                        | 回退 2             |
| ------------------- | ------------------------------------------ | ----------------------------- | ----------------------------- | ------------------ |
| PM                  | 每次任務                                   | Codex `auto`                  | AGY `auto:gemini-neon-medium` | `qwen3:8b`         |
| Architect           | 每次任務                                   | Codex `auto`                  | AGY `auto:gemini-neon-medium` | `gemma4:latest`    |
| RD Senior           | 跨模組／架構／高風險實作                   | Codex `auto` (`low`)          | `gpt-oss:20b`                 | `granite4.1:8b`    |
| RD Middle           | 一般功能實作                               | `granite4.1:8b`               | `codegemma:7b`                | `qwen2.5-coder:7b` |
| RD Junior           | 重複、明確、小修改                         | `gemma4:latest`               | `qwen2.5-coder:7b`            | `codegemma:7b`     |
| QA Senior           | 安全、架構、複雜流程                       | `gemma4:latest`               | `qwen2.5-coder:7b`            | —                  |
| QA Middle           | 整合與一般功能驗證                         | `gemma4:latest`               | `qwen2.5-coder:7b`            | —                  |
| QA Junior           | 格式、文件、基本 regression                | `gemma4:latest`               | `codegemma:7b`                | `qwen2.5-coder:7b` |
| Reviewer            | 最終程式碼審查                             | Codex `auto`                  | AGY `auto:gemini-neon-medium` | `gemma4:latest`    |
| Security            | auth、secrets、PII、payment、攻擊面        | `deepseek-coder:6.7b`         | `gemma4:latest`               | `qwen2.5-coder:7b` |
| DevOps              | CI/CD、Docker、release、rollback、pipeline | `granite4.1:8b`               | `qwen2.5-coder:7b`            | `gemma4:latest`    |
| RA                  | 法規、合規、產業規範                       | AGY `auto:gemini-neon-medium` | `qwen3:8b`                    | `gemma4:latest`    |
| Sales               | 競品、商業需求、客戶價值                   | AGY `auto:gemini-neon-medium` | `qwen3:8b`                    | `gemma4:latest`    |
| UI/UX               | UI、流程、a11y、wireframe                  | `granite4.1:8b`               | `gemma4:latest`               | —                  |
| UI/UX Visual Review | 有 screenshot／mockup 時                   | `qwen3-vl:4b`                 | —                             | —                  |
| FAE                 | 客戶環境、SDK、設備、驗收                  | `granite4.1:8b`               | `gemma4:latest`               | —                  |
| Integration         | 外部 API、設備協定、第三方平台             | `deepseek-coder:6.7b`         | `granite4.1:8b`               | `gemma4:latest`    |
| Assistant           | changelog、摘要、文件整理                  | `granite4.1:8b`               | `gemma4:latest`               | `ministral-3:3b`   |

模型分析不能取代實體硬體、客戶環境或實際部署驗證。涉及設備、客戶或 pipeline 發布時，FAE、Integration 和 DevOps 的輸出應列出需由人或執行環境確認的項目。

本機驗證顯示 `gpt-oss:20b` 能穩定遵守檔案 block 協議，但較慢，適合 Senior/Middle 的高品質 fallback；`codegemma:7b` 是 Junior 寫檔主力。`qwen3.6:latest` 能回覆但耗時較長，保留作手動高價值審核；`granite4.1-guardian:8b` 僅適合作為 PHI／安全分類 gate，不作一般聊天或程式角色。`medgemma1.5:4b` 可作 PCR、生醫檢測與 HIPAA 相關的醫療語境輔助研究，不取代 RA、Security 或真人法規審核。

使用 `start` 的 `--image` 可提供 screenshot 或 mockup（可重複指定），UI/UX Visual Review 會將它送至 Ollama vision API。圖片任務必須使用 vision-capable model，不可降級到純文字 fallback：

```bash
python3 orchestrator.py start "Review the settings screen" --image /absolute/path/to/screenshot.png
```

視覺審查只會附上 `--image` 指定的檔案；上下文裡寫的 `[IMAGE: 路徑]` 文字不會讓程式讀取任何檔案。`start` 之後若圖片被刪除或移動，視覺審查會報錯並列出找不到的檔案；這個專家角色是選用的，失敗只記入日誌，執行繼續。

## 自動選型說明

Codex role 預設使用 `auto`：執行時讀取 `codex debug models`（快取 5 分鐘），篩選出允許的清單項目（`visibility: "list"` 且 `supported_in_api`，排除禁用系列如 `fable`、`carbon`、`xhigh`、`argon`、`astra` 與 `gemini-pro-orchestrator`，並將 Developer 限定為 senior/middle 的 `-luna`/`-sol` 或其他角色的 `-luna`），再交由已設定的 router（本機 Ollama 或選用的 Gemini Decisions API）排序；router 沒有給出排序時，退回第一個允許的模型。若探索失敗或沒有可用模型，該路由會直接失敗並改試下一路由，不會退回 CLI 的隱含預設模型。針對選定模型支援的推理強度（僅 `low`、`medium`、`high`），若支援兩種以上，由 router 排序並採用最高排名；`config.json` 的 `reasoning_effort` 只在 router 未給出有效排序時作為備用值（若該強度受支援，否則退回模型的 `default_reasoning_level`，再退回第一個支援的強度）。若只支援一種強度則直接使用（不呼叫 router）；若沒有任何支援的強度則不傳遞 `model_reasoning_effort`。明確指定的 Codex 模型 ID 會略過執行時目錄探索與 router 評分（仍受允許清單限制），直接傳遞 `reasoning_effort`。AGY role 預設使用 `auto:gemini-neon-medium`，執行時透過 `agy models` 選擇清單中最新的 Gemini Neon Medium，清單快取 5 分鐘。每次呼叫時，D3 路由器可能會對該系列的 low、medium、high 版本排序並選用其他 effort；若路由器未給出排序，則使用選擇器指定的 effort；清單中沒有時退到最接近的較低 effort，沒有更低的才用最接近的較高 effort。也可以用 `auto:gemini-neon-low`、`auto:gemini-hydrogen-medium`、`auto:claude-sonnet-medium`、`auto:claude-opus-medium` 等系列選擇器。

AGY 的 Gemini Neon、Gemini Hydrogen、Claude Sonnet 與 Claude Opus 型號也都可以直接指定 ID；手動指定就維持固定版本。Claude 模型可透過 AGY 使用；獨立的 Claude Code 與 Grok backend 已移除。

```bash
agy models
```

### 動態模型路由

針對本機 Ollama 角色執行，系統採用 `d3:4b` 專門透過 Ollama `/v1/systemone` 端點作為決策路由器（絕對不透過 `/api/chat` 作為任務執行者）：

- **端點模型探索**：透過已設定的 Ollama 端點（`/api/tags`）動態探索本機已安裝模型，絕不自動 pull 或刪除模型。
- **隱私與精簡摘要**：在候選模型間選型時，僅傳送角色名稱、精簡任務摘要與候選模型特點描述，絕不將完整任務 prompt 傳送給路由器。
- **結果驗證與安全回退**：驗證選型結果、信心分數與每個已安裝候選模型的機率，依機率由高至低嘗試本機模型。低信心會記錄，但有效排序仍可使用；端點或路由器不可用、回覆無效時，則使用本機模型的固定順序。連續 3 次路由器逾時且其間沒有成功排序時（跨指令累計），本次請求剩餘部分會略過路由器。開始新請求，或變更 Ollama 位址、`ollama_router_model` 或 `ollama_router_timeout`，會再次嘗試。
- **選用的 Gemini 路由器**：在 `config.json` 設定 `"router_backend": "gemini"`，會把同一份精簡請求（角色、任務摘要與候選模型描述）改送到 Google 的 Decisions API，而不是本機路由器（`gemini_router_model`，預設 `gemini-decision-1`）。API key 只從環境變數 `GEMINI_API_KEY` 讀取。請使用付費方案的 key，因為免費方案的資料會被用來改進 Google 的產品；並在 AI Studio 設定預算上限或警示。沒有 key 時，路由器只記錄一次警告並使用固定順序。worker 子行程會繼承環境變數，因此看得到這把 key。已安裝模型仍透過 Ollama 端點探索，找不到任何模型時會略過路由。
- **雲端優先審查與本機降級標記**：當 `architect` 或 `reviewer` 設定的第一個 backend 不是 `ollama` 時，即使路由器把本機模型排在首位，系統仍會優先嘗試雲端路由。若所有雲端路由都失敗或處於配額冷卻中，會降級改用已設定的 Ollama 路由，並將 `{backend, model, route_index, attempts, fallback}` 記錄在狀態、快照與報告中，同時在 GUI 顯示醒目的本機降級警告。嚴格 JSON 契約失敗仍會直接停止而不降級。
- **執行時雲端選型**：D3 也會為每項任務排序已設定的後端，但 `fixed_route_order` 列出的角色除外。Codex `auto` 的候選模型與推理強度來自 `codex debug models`；AGY `auto:*` 的候選來自 `agy models`。路由器只接收精簡任務摘要；明確指定的模型不變。評分失敗時，保留既有路由順序與備用選型（Codex `auto` 使用第一個允許的目錄模型與 `reasoning_effort`／模型預設；AGY `auto:*` 使用選擇器的備用 effort）；探索失敗或允許目錄為空時，該路由會失敗，不會退回 CLI 隱含預設模型。
- **本機 context 預算保護**：對第一路由為 Ollama 的專家與 Developer，輸入超過 `ollama_num_ctx` 目標預算時會先拆分過大的多檔任務，並在不截斷任務描述與目標檔的前提下精簡參考文件區塊、核准基準清單與依專長排序的 diff；若仍超出某條本機路由上限，會在呼叫前直接略過並保留完整未壓縮 prompt 供改派或升級使用，同時在最終報告記錄 Context Reassignments（小輸入與雲端優先角色維持不變）。

載入舊設定時，已移除的 Grok／Claude Code backend 會遷移至該角色的新預設；Ollama 仍只使用本機已安裝的模型，不會自動下載。

`set-backend` 支援 `ollama`、`codex`、`agy`。RA 輸出是 model review，不是經過驗證的法律研究；specialist 仍由 PM 依任務需求選擇。

## 自動 review 與 human review

Automatic review 與 owner review 使用不同的 result 名稱和 transition。

| 產生者    | Result        | 影響                                                                                                                                                                                          |
| --------- | ------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| QA        | `PASSED`      | 從 `TESTING` 繼續到 `REVIEWING_CODE`。                                                                                                                                                        |
| QA        | `FAILED`      | 建立 QA fix task 並返回 `IMPLEMENTING`；達到 `max_revisions` 後返回 `DEVELOPING_PLAN` 由 Manager 重新規劃（最多 `max_plan_escalations` 次，預設 `1`）；之後暫停在 `WAITING_FOR_OWNER`。       |
| Reviewer  | `APPROVED`    | 繼續完成流程。                                                                                                                                                                                |
| Reviewer  | `REJECTED`    | 建立 reviewer fix task 並返回 `IMPLEMENTING`；達到 `max_revisions` 後返回 `DEVELOPING_PLAN` 由 Manager 重新規劃（最多 `max_plan_escalations` 次，預設 `1`）；之後暫停在 `WAITING_FOR_OWNER`。 |
| Architect | plan revision | 修訂計畫直到 `max_revisions`，再暫停於 `WAITING_FOR_OWNER`，等待擁有者明確決策。                                                                                                              |

`max_revisions` 預設是 `2`，但實際值由目前 `.ai-company-*/config.json` 控制。QA 和 Reviewer 失敗會增加 `code_revisions`。當 QA 或 Reviewer 用盡 `max_revisions`，或 Developer 連續 3 次遇到相同錯誤、或用盡單一任務的呼叫上限時，workflow 會把 `code_revisions` 和 `plan_revisions` 重設為 `0` 並返回 `DEVELOPING_PLAN` 由 Manager 重新規劃（最多 `max_plan_escalations` 次，預設 `1`）；只有在這些重新規劃用盡後才建立 owner review。AI backend failure、test command 非零 exit status 或其他 command error 屬於 execution failure，不等同於 owner 明確作出的 `reject` decision。

在 `WAITING_FOR_OWNER` 中使用 `approve` 或 `review`：

| Decision | 含義                     | 後續行為                                                                                                       |
| -------- | ------------------------ | -------------------------------------------------------------------------------------------------------------- |
| `pass`   | 接受儲存的通過路徑。     | 從記錄的 `pass_state` 恢復，然後可選擇使用 `--run` 繼續。                                                      |
| `revise` | 請求再次實作。           | 增加 `code_revisions`，新增 `HUMAN-REVIEW-N`，並移到 `IMPLEMENTING`；不受之前 automatic retry threshold 阻擋。 |
| `reject` | 拒絕本次 workflow 結果。 | 移到 `FAILED`；正常執行停止。                                                                                  |

`approve` 是暫停的通過路徑的快捷方式。成功的 `review` 輸出可透過以下內容識別：

```text
Human review '<decision>' recorded; workflow moved to <STATE>.
```

使用 `python3 orchestrator.py status` 查看目前 state 和 revision counters。它還會在路由器因反覆逾時而被略過期間，輸出以 `Ollama router: off` 開頭的一行。`--run` 只有在所選 decision 留下可執行 workflow 時才繼續；`reject` 後不會執行。

## 可靠操作與失敗恢復

`python3 orchestrator.py pause` 在步驟結束後暫停；`python3 orchestrator.py deliver` 展示交付快照。頂層 `python3 orchestrator.py reject` 會清理 worktree 並回到規劃，與結束流程的 `review reject` 不同，兩者都應明確決定後才使用。

QA 回覆首行必須是 `QA_STATUS: PASSED` 或 `QA_STATUS: FAILED`；否決須附失敗證據及修正要求。無效回覆只重試修正一次，仍無效時以 `QA_RESPONSE` 暫停，繼續時重跑 `TESTING`；不建立缺陷任務，也不扣 Developer 分數。測試非零退出碼仍會阻止通過。

GUI 依目前狀態提供審核修訂、明確接受通過路徑、重試目前任務或於步驟結束後停止。清除失敗路由須另行確認，可能增加 token 消耗。操作受理後可能仍在背景準備；重試前請查看狀態及錯誤。交付必須先展示 Git 影響，再二次確認；一般繼續不會合併。

Architect／Manager 的修訂理由會跨重啟保留，直到新計畫成功保存；重試額度與審核意見分開記錄。若步驟之間重新載入 `config.json` 或狀態失敗（例如執行途中設定檔被改壞），`run` 會暫停於 `WAITING_FOR_OWNER`，並將錯誤寫入 `human_report.md`；修復後使用 `continue`。

```bash
python3 orchestrator.py gui
python3 orchestrator.py status
python3 orchestrator.py continue --clear-route-failures
```

參閱[GUI 操作](docs/chairman-gui.md)及[流程狀態](docs/workflow-fsm.md)。`python3 verify_alignment.py` 檢查共用可執行範例、程式碼區塊、本機／共用連結及 CLI 參考表格中的命令清單，不代表翻譯語意正確或遠端連結可用。離線 CI 使用 Python 3.12／3.13 驗證臨時 Git worktree 與實際交付；真實模型相容性需另外實測。

## CLI 參考

執行 `python3 orchestrator.py --help` 查看目前 command list。以下每條命令都從 repository root 執行；除 `init`、`start` 和 `--help` 外，其他命令都需要已初始化的 `.ai-company-*/` 目錄（即上文所述的 run directory）。

| Command       | Syntax                                                                                                                                                                       | 必填 arguments                                                                                  | 選填 arguments / 預設值                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  | Output、前置條件與範例                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| ------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Help          | `python3 orchestrator.py --help`                                                                                                                                             | None                                                                                            | `-h`、`--help`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           | 輸出 commands 並結束。`python3 orchestrator.py --help`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `init`        | `python3 orchestrator.py init`                                                                                                                                               | None                                                                                            | None                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     | 建立 `.ai-company-*/config.json` 和 state files。`python3 orchestrator.py init`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `start`       | `python3 orchestrator.py start <prompt> [--image PATH] [--research]`                                                                                                         | `prompt`: development request                                                                   | `--image PATH`：UI/UX 視覺審查用的截圖或設計稿路徑，可重複；`--research`：只執行 Sales 和 RA 研究，略過程式交付角色，並在沒有 Git 交付的情況下完成                                                                                                                                                                                                                                                                                                                                                                                       | 初始化、儲存 request 並重設為 `PLANNING`；不會執行 agents。`python3 orchestrator.py start "Add a command and tests"`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `step`        | `python3 orchestrator.py step`                                                                                                                                               | None                                                                                            | None                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     | 執行一個 state-machine step；可能需要選定的 AI CLIs、Ollama 和 Git worktree。`python3 orchestrator.py step`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `run`         | `python3 orchestrator.py run`                                                                                                                                                | None                                                                                            | None                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     | 執行直到 `COMPLETED`、`WAITING_FOR_OWNER` 或 `FAILED`。若剛進入 `COMPLETED` 的執行在最後一步失敗，會印出 `Could not finish the completed run: ...` 並以結束碼 1 退出；修復原因後再次執行（`continue` 不接受已完成的執行）。`python3 orchestrator.py run`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `continue`    | `python3 orchestrator.py continue [--clear-route-failures]`                                                                                                                  | None                                                                                            | `--clear-route-failures`：繼續前清除目前 active task 的暫時性與 contract route failure 快取（可能耗用額外 token）                                                                                                                                                                                                                                                                                                                                                                                                                        | 沿用既有的 approve/revise 決定自動恢復。拒絕 `COMPLETED` 和 `FAILED` 的執行（`Workflow cannot be continued from its terminal state.`），也拒絕等待交付的執行，此時改用 `deliver` 顯示預覽。當 `require_delivery_confirmation: false`、沒有 acceptance criteria 且沒有 worktree 時，`continue` 和 `deliver` 都會在無需確認的情況下完成該執行。`python3 orchestrator.py continue`                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `pause`       | `python3 orchestrator.py pause [--cancel] [--cancel-model]`                                                                                                                  | None                                                                                            | `--cancel`：取消尚未生效的暫停請求；`--cancel-model`：取消目前的 CLI model call 並暫停（不可與 `--cancel` 併用）                                                                                                                                                                                                                                                                                                                                                                                                                         | 請求在目前 workflow step 結束後暫停；除非指定 `--cancel-model`，否則不會中斷進行中的 model call。`python3 orchestrator.py pause`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `deliver`     | `python3 orchestrator.py deliver [--confirm TOKEN] [--verify CRITERION STATUS] [--revise CRITERION] [--snapshot ID] [--reason TEXT]`                                         | None                                                                                            | `--confirm TOKEN`：確認先前顯示的預覽；`--verify CRITERION STATUS`：為某個 criterion 記錄人工驗收結果（`passed` 或 `failed`）；`--revise CRITERION`：要求修改某個 criterion，可重複；`--snapshot ID`：驗證或修改時使用的已顯示 snapshot ID；`--reason TEXT`：觀察到的證據、修改指示，或接受待定 criteria 的理由。`--confirm`、`--verify`、`--revise` 互斥                                                                                                                                                                                | 不帶 token 時顯示並儲存目前的 Git 預覽。帶上顯示過的 token 時，會重新檢查內容是否仍是最新，然後合併；內容變動後需要新的預覽和確認。`python3 orchestrator.py deliver --confirm 0123456789ab`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `gui`         | `python3 orchestrator.py gui [--port PORT]`                                                                                                                                  | None                                                                                            | `--port`：預設為 `gui_port`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              | 啟動只接受 same-origin 請求的 dashboard（檢查 `Host`/`Origin`，並在 `POST` 上要求 CSRF cookie 與 header），只綁定 `127.0.0.1`。`python3 orchestrator.py gui`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `status`      | `python3 orchestrator.py status`                                                                                                                                             | None                                                                                            | None                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     | 輸出 state、revision counters、選定 backends、test command 和 action items。`python3 orchestrator.py status`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `approve`     | `python3 orchestrator.py approve [--run] [--clear-route-failures]`                                                                                                           | None                                                                                            | `--run`：approval 後繼續；預設關閉。`--clear-route-failures`：approval 前清除目前 active task 的暫時性與 contract route failure 快取（可能耗用額外 token）                                                                                                                                                                                                                                                                                                                                                                               | 僅在 `WAITING_FOR_OWNER` 有效；從記錄的 state 恢復。`python3 orchestrator.py approve --run`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `review`      | `python3 orchestrator.py review {pass,revise,reject,preview-plan,preview-existing,accept-existing} [--reason TEXT] [--snapshot ID] [--run] [--reset-revisions] [--remember]` | `decision`：`pass`、`revise`、`reject`、`preview-plan`、`preview-existing` 或 `accept-existing` | `--reason TEXT`：`revise` 的 plan feedback（用於其他 decision 時會被拒絕）。`--snapshot ID`：`accept-existing` 使用 `preview-existing` 顯示的 snapshot ID。`--run`：在 `pass`、`revise` 或 `accept-existing` 後繼續；預設關閉。`--reset-revisions`：搭配非 Architect/Manager 暫停時的 `revise`，先清除 code revision counter，讓 auto-revise loop 取得新的 `max_revisions` 額度，而不是立即再次暫停；與 `reset` 不同，會保留目前 worktree 和 tasks; `--remember`：搭配 `revise --reason`，同時把理由存成 `manager` 家族的 owner decision | 僅在 `WAITING_FOR_OWNER` 有效。`preview-plan` 會在等待 plan approval 時輸出提議的 acceptance criteria；`preview-existing` 顯示既有變更和 snapshot ID；`accept-existing --snapshot ID` 接受它們。若暫停來自 Architect 或 Manager，`revise` 會撤銷 implementation approval、把 feedback 送回 plan revision，並將 plan revision count 重設為 0，而不是修改 code。注意此 `reject` decision 會把 run 標為 `FAILED`（終止狀態），與下方頂層的 `reject` command 是不同動作。`python3 orchestrator.py review revise --run --reset-revisions`                                                                                                                                                                                                                                                                  |
| `reject`      | `python3 orchestrator.py reject [--run]`                                                                                                                                     | None                                                                                            | `--run`：reject 後繼續；預設關閉                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         | 把整個專案送回 `PLANNING`，但**保留已儲存的 request prompt**，會用同一個需求重新規劃，不必重打。工作樹有未提交變更（dirty）或分支尚未合併時，會先備份到 `.ai-company-archive/` 再刪除，與 `reset` 相同。之前的 plan 與 code review 檔案（`plan_review.*`、`reviewer_output.*`）會被刪除。任何 state 都可用，不限 `WAITING_FOR_OWNER`。`python3 orchestrator.py reject --run`                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `reset`       | `python3 orchestrator.py reset [--state STATE]`                                                                                                                              | None                                                                                            | `--state STATE`；預設 `PLANNING`，必須是已知的 workflow state（例如 `PLANNING`、`IMPLEMENTING`）；其他值會在任何重置之前被拒絕                                                                                                                                                                                                                                                                                                                                                                                                           | 清除 revision/runtime routing data，移除 worktree 但不合併，刪除之前的 plan 與 code review 檔案，並儲存選定 state。`python3 orchestrator.py reset --state DEVELOPING_PLAN`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `set-backend` | `python3 orchestrator.py set-backend <role> <backend>`                                                                                                                       | `role`、`backend`                                                                               | None                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     | 更新 config 中的 `backends`，並將該角色的 `role_model_routes` 僅設為所選 backend（該 backend 上既有的 route 保留其固定模型），因此 D3 與 fallback route 無法把呼叫送到其他 backend。roles：`manager`、`architect`、`developer`、`reviewer`、`qa`、`assistant`、`ra`、`security`、`sales`、`sre`、`devops`、`uiux`、`uiux_visual_review`、`fae`、`integration`。backends：`ollama`、`codex`、`agy`。`developer` 和 `qa` 會更新 senior/middle/junior routes。`python3 orchestrator.py set-backend reviewer agy`                                                                                                                                                                                                                                                                                         |
| `staff`       | `python3 orchestrator.py staff <subcommand>`                                                                                                                                 | `subcommand`：`report`、`promote` 或 `revert`                                                   | `promote` 需要 `<role>`（`developer_middle` 或 `developer_senior`）與 `--model`；`revert` 需要 `<id>`，可加 `--force`                                                                                                                                                                                                                                                                                                                                                                                                                    | `promote` 把一個 developer 等級改派給具名的 Ollama 模型並記錄到 `brain.db`，`revert` 復原該角色先前的設定，`report` 顯示員工接手比例、成績、升遷候選、試用期與升遷紀錄。 `python3 orchestrator.py staff report`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `doctor`      | `python3 orchestrator.py doctor`                                                                                                                                             | None                                                                                            | None                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     | 唯讀環境檢查：回報設定中使用但不在 `PATH` 上的 backend CLI、使用 agy 的路由但未在 `~/.gemini/config/plugins/` 中安裝 `multi-agents-guard` agy plugin、設定中指定但未安裝於 `/api/tags` 的 Ollama 模型（或無法連線／讀取的 Ollama 端點），以及在啟用 worktree 的 Git workspace 中，當 `test_command` 未設定 `PYTHONPATH` 時，`.venv`／`venv`／`$VIRTUAL_ENV` 裡指向本 checkout 的 editable install；不呼叫模型也不寫入任何檔案。無問題時結束碼為 0，否則為 1。`python3 orchestrator.py doctor`                                                                                                                                                                                                                                                                                                         |
| `task`        | `python3 orchestrator.py task --role ROLE --prompt-file FILE --workspace DIR [--target PATH] [--json]`                                                                       | None                                                                                            | `--role`、`--prompt-file`、`--workspace`：皆必填；`--target PATH`：回覆可寫入的相對檔案；可重複，預設無（僅文字）；`--json`：改印一行 JSON（`status`、`backend`、`model`、`result`、`files_changed`、`reason`），不印純文字回覆                                                                                                                                                                                                                                                                                                          | 給外部 pipeline 的單次模型呼叫。讀取目前目錄專案（在 `init` 執行處執行）的設定，使用該角色設定的路由與 router，不會退回角色預設的 backend。不寫入 state、config、status、用量、角色記憶或分數，並拒絕 architect 與 reviewer 角色。不帶 `--target` 時只回文字、不修改檔案，並拒絕 developer 角色。帶 `--target` 時，回覆必須只包含列出檔案的 `FILE_START` / `FILE_EDIT_START` 區塊；每個區塊先整體驗證，含任何無效區塊或目標之外檔案的回覆都會被拒絕，寫入失敗則還原目標檔案，因此除非全部有效，否則不會改變任何內容。目標必須是相對路徑，不含 `..`，不經過符號連結，且位於 `.ai-company*` 之外；工作流程持有執行鎖且 `--workspace` 與專案重疊時拒絕執行。成功結束碼 0，沒有模型跑過為 3，其他失敗為 1。 `python3 orchestrator.py task --role assistant --prompt-file prompt.txt --workspace . --json` |

每個 subcommand 也支援 `--help`，例如 `python3 orchestrator.py review --help`。無效的 role/backend/decision 值會被 argparse 拒絕。`.ai-company-*/` 缺失時，`status`、`approve`、`review`、`reset`、`set-backend`、`weights`、`roster`、`vendors`、`brain`、`staff` 和 `doctor` 會報告需要初始化；`approve` 和 `review` 也會拒絕非 `WAITING_FOR_OWNER` state。state 拒絕、缺少 `.ai-company-*/`（或無效的 status snapshot）時對 `status`、`approve`、`review`、`continue`、`reject`、`reset`、`set-backend`、`weights`、`roster`、`vendors`、`brain` 或 `doctor` 的呼叫、無效的 `start --image`、超出範圍的 `weights set` 值，以及不帶子命令的 `brain`，都以結束碼 1 退出。當需要執行鎖的命令被其他命令阻擋（`Another command is running: ...`）或因執行時期錯誤失敗（例如 `continue` 被拒絕）時，它會印出原因且不輸出 traceback，並以結束碼 1 退出。`staff promote`、`staff revert` 會取得執行鎖；`staff` 命令失敗或不帶子命令時，以結束碼 1 退出。`task` 不取得執行鎖，因此在工作流程執行持有鎖時也能執行（帶 `--target` 時，若 `--workspace` 與專案重疊則拒絕）。成功時結束碼為 0；沒有模型執行（沒有路由、Ollama 無法連線或沒有模型、忙碌、上下文過大、探索失敗）時為 3；其他情況為 1。`python3 -m orchestrator.main` 回傳與 `orchestrator.py` 相同的結束碼。

### 常見 CLI 序列

最小本機設定與任務：

```bash
python3 orchestrator.py init
python3 orchestrator.py start "Add contact search and tests"
python3 orchestrator.py step
python3 orchestrator.py status
```

執行正常的 automatic workflow（需要已設定的 backends，預設也需要 Git）：

```bash
python3 orchestrator.py run
```

設定受支援的 backend，或在執行 workflow 前為 specialist 選擇 AGY 模型：

```bash
python3 orchestrator.py init
python3 orchestrator.py set-backend reviewer agy
# Edit .ai-company-*/config.json to pin role_model_routes.ra[0][1] if needed.
agy models
```

處理暫停的 review：

```bash
python3 orchestrator.py review pass --run
python3 orchestrator.py review revise --run
python3 orchestrator.py review reject
```

## 自動加權與角色扮演式 staffing

系統將內部 staff（Ollama）和付費 vendor（Codex、Agy）視為一家小型公司，根據實際表現調整信任權重與投票影響力。

### Staff 與 vendor

- **Internal staff**：路由至 `ollama` backend 的 `developer_senior/middle/junior` 和 `qa_senior/middle/junior` role，會被視為免費、長期 staff，並累積信任權重（`worker_weights`）。
- **Paid vendors**：`codex` 和 `agy` CLI backend 不計入 internal performance；每個 `backend/model` 配對會以獨立的 **vendor scorecard**（`vendor_scores`）追蹤。
- **員工接手比例**：通過、由 Ollama 交付而且不是備援交付的任務，除以通過的任務，視窗是所有分支最近 1 次和最近 20 次嘗試。`staff report` 會一併列出依第一條路由（等級、後端、模型、難度）分組的成績、升遷候選（下一級的 Ollama 模型任務數至少 `staff_promotion_min_tasks`、一次就過比例至少 `staff_promotion_min_first_pass`、轉手比例至多 `staff_promotion_max_handoff`，而且上一級目前外包）、有效升遷的試用期報告、升遷清單，以及無法歸屬的任務結果件數。它只讀 `brain.db`，不呼叫模型。GUI 的 `staff` 報告顯示相同內容。

### 信任權重與評分事件

- 每個 role（`rd`／`qa`）x level（`senior`／`middle`／`junior`）都有介於 `0.2` 和 `3.0` 之間的信任權重，預設值來自 `worker_weights`。
- 計分事件會觸發 EWMA（exponentially weighted moving average）更新，讓權重隨時間逐步調整。只有一次就過的任務完成會加分。QA 失敗、Reviewer 退回和轉給更高一級的 developer 會降低該 developer 的權重；老闆推翻 QA 失敗時，投 FAILED 的 QA 等級會被扣分。QA 通過和 Reviewer 核准不改變權重。vendor 則更新自己的 scorecard，因此兩者不會互相干擾。

### QA 加權投票

- QA 不再要求一致同意。每個 level 的 vote 依其信任權重加權；加權比例達到 `qa_vote_threshold`（預設 `0.6`）時，該 run 即通過。非零的 test-command exit code 仍會直接使 run 失敗，不受投票結果影響。
- 如果加權多數推翻少數的 FAILED vote，該異議會記錄在 QA report 中，並提供給 Reviewer 作為第二次檢查。如果 human 之後推翻 QA failure，投票為 FAILED 的 level 會因 false positive 受到懲罰。

### Manager performance review

- 每次 run 結束時，Manager 會根據該 run 的 telemetry 提出小幅（±`weight_adjustment_max_delta`，預設 `0.3`）權重調整，限制在合法範圍內並自動寫回 config。Vendor scorecard 僅供參考，不會被這項 review 修改。

### Daily roster

- 在為 task staffing 前，Manager 會讀取今日 roster：哪些 internal staff role 在線（Ollama 是否可連線）、哪些 vendor 可用，以及各自目前的 weight 或 rating。
- 如果 assigned level 離線，task 會自動重新分配給最近的可用 level；在其他條件同樣適合時，優先選擇 weight/rating 較高者。

### Vendor firefighting

- 當 internal staff 持續難以處理 task（revision 快用完、信任權重降得太低，或 Ollama 無法連線）時，系統會從 `backend_escalation_path` 中，挑選出 Developer role 的 `role_model_routes` 所包含、評分最高的可用 vendor，自動將 task 交給其進行 firefighting。僅有 Ollama routes 的 role 則保留 task。這是 deterministic decision，不是額外的 model call。

### Internal company memory（brain）

- Owner decision（`brain remember`、`review revise --reason … --remember`）會放進 `[ROLE_MEMORY]` 區塊，注入該 role family 每個 backend 的 system prompt（包含 codex、agy、ollama 和 gpt 等 vendor）。寫入時會依該家族路由中最嚴格的 backend 檢查字元預算（ollama 2000、codex 和 agy 6000），過長的 decision 會被拒絕，不會被截斷。把設定的 `role_memory_enabled` 設為 `false` 即可停止注入。
- 舊的 `memories` 表（`brain search`、`brain prune`）不再注入任何 prompt。
- 每記錄一次嘗試，就會重寫 `.ai-company-*/` 裡的 `memory_report.md`（指標與基準進度，從 `brain.db` 計算，不經過模型）。GUI 的報告區會顯示它，開始新 run 時也會保留。
- `brain-training.db` 和 `brain.db` 放在一起，儲存一次 run 的模型呼叫：角色、實際後端、實際回答的模型、成敗，以及 system prompt、prompt 和輸出文字（相同內容只存一份）。只保留最近 20 個 run。它不會被交付，也不列入核准基準，但可能含有檔案內容和密鑰：請把 `brain.db*` 和 `brain-training.db*` 加進專案的 `.gitignore`，避免手動 `git add -A` 把它們 commit 進去。
- `role_memories` 裡學到的記憶只來自有關卡的檢討：Developer 重複失敗或負面事件會排入佇列，下一次嘗試向唯一的 `memory_retro_<family>` 路由要最多 3 條。每條都由程式把關（提醒只限 Developer、每個 trigger key 最多一條、最多 300 字元、不能含 prompt 標記、要和觸發事件有共同的詞、不能和既有記憶近似）後才以試用（trial）寫入；QA、Reviewer、Architect 的記憶要等 `brain approve`。事件記錄（`memory_events`）只由固定的 code hooks 寫入。
- 達到基準（記錄 20 次嘗試，或設 `role_memory_baseline_override`）後，`[ROLE_MEMORY]` 區塊也會帶學到的記憶：最多 3 條 active 或 trial 的 Developer 提醒（trial 最多一條），條件是 trigger 檔案和任務重疊，或 trigger key 在這次嘗試已失敗過；另加一條和任務或需求相符的 active 或 trial 經驗。預算不夠時先拿掉學到的記憶（經驗、再 trial 提醒、再 active 提醒），報告會列出來。每條注入的學到記憶在每次嘗試依第一次注入後的事件評一次：注入至少 3 次且有幫助比沒幫助多 2 次就轉為 active；沒幫助領先 2 次，或試用注入 6 次仍未轉正，就退休。`brain restore <id>` 讓退休的記憶重新試用。

### New CLI commands

| Command                                                                 | Description                                                                                                                 |
| ----------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------- |
| `weights`                                                               | 顯示目前 internal staff 的信任權重                                                                                          |
| `weights set <role> <level> <value>`                                    | 手動覆寫權重                                                                                                                |
| `roster`                                                                | 顯示今日可用的 RD/QA role（staff 與 vendor）                                                                                |
| `vendors`                                                               | 顯示 paid-vendor scorecard                                                                                                  |
| `brain search <query>`                                                  | 搜尋 internal company memory                                                                                                |
| `brain prune [--keep N]`                                                | 清理舊的 memory，只保留最近的 N 筆                                                                                          |
| `brain report [--runs N]`                                               | 顯示最近 N 次嘗試的角色記憶指標與基準進度                                                                                   |
| `brain list [--role R] [--kind K] [--status S] [--all] [--enforceable]` | 每行列出一筆角色記憶；已退役的預設隱藏，加 `--all` 或 `--status` 才顯示; `--enforceable`: 只列有 trigger key 的 active 提醒 |
| `brain show <id>`                                                       | 顯示單筆角色記憶的來源事件、注入紀錄與退役原因                                                                              |
| `brain remember [--role R] [--kind K] [--replace ID] <text>`            | 儲存一則 owner decision（`--role` 為家族或 `all`；`--kind` 為 `decision` 或 `expertise`）；`--replace ID` 改寫既有的一筆    |
| `brain forget <id>`                                                     | 刪除 owner decision，或把學到的記憶以原因 `owner` 退役                                                                      |
| `brain approve <id>`                                                    | 核准學到的 QA/Reviewer/Architect 記憶，讓它開始試用                                                                         |
| `brain restore <id>`                                                    | 讓退休的學到記憶重新試用，計數歸零                                                                                          |
| `brain enforce <id>`                                                    | 為有 trigger key 的 active 提醒發起一般需求，要求新增測試或 lint 規則；已有執行中的工作時印出需求內容，結束碼 1             |
| `staff report`                                                          | 顯示員工接手比例、成績、升遷候選、試用期報告，以及 `brain.db` 記錄的員工升遷                                                |
| `staff promote <developer_middle\|developer_senior> --model M`          | 把該 developer 等級改派給已安裝的 Ollama 模型 `M`，並記錄下來；`M` 不是該等級的升遷候選時會發出警告，但仍會套用             |
| `staff revert <id> [--force]`                                           | 把該角色的設定復原成升遷前                                                                                                  |

### New configuration keys

`worker_weights`、`qa_vote_threshold`、`weight_adjustment_max_delta`、`vendor_scores`、`vendor_hire_min_jobs`、`brain_db`、`fixed_route_order`、`staff_promotion_min_tasks`、`staff_promotion_min_first_pass`、`staff_promotion_max_handoff`（請參閱 `orchestrator/core/config.py` 中的預設值）。`fixed_route_order` 列出 router 永遠不重排後端順序的角色：這些角色依 `role_model_routes` 的設定順序嘗試。router 仍會在 Ollama 模型中挑選，可選範圍由 `role_model_tiers` 決定。`staff promote` 也會把角色加進這個清單。升遷後，這個角色在 token 或額度失敗時不會換成其他 Ollama 模型，外包備援靠路由上的 agy。升遷後用 `set-backend` 改過這個角色時，`staff revert` 會拒絕並列出差異，確認後加 `--force` 才寫回。

## 測試與驗證

從 repository root 安裝測試相依套件並執行可用檢查：

```bash
python3 -m pip install requests pytest
python3 -m pytest -q
python3 -m pytest -q test_orchestrator.py
python3 -m pytest -q test_orchestrator.py::test_initialized_orchestrator_fixture_loads_temp_config_and_state
python3 verify_alignment.py
git diff --check
```

測試使用 mocks、fixtures 和 temporary directories，因此不需要 external AI credential。pytest 成功時會顯示通過摘要並以 exit code `0` 結束；`verify_alignment.py` 檢查翻譯檔案結構。`git diff --check` 是可用的基本 whitespace/patch 檢查。

真實 workflow 執行仍需要選定的 backend CLI 和登入狀態、可存取的 `ollama` role 所需 Ollama server，以及 `use_worktree` 為 true 時的 Git worktree 支援。目標專案需要其他測試時，可在 `.ai-company-*/config.json` 中透過 `test_command` 修改 test command。

## 範圍與限制

- Specialist 選擇是動態的；沒有 CLI command 可以強制選擇 RA 或 Sales。
- AGY auto selector 需要 `agy models` 成功；手動指定的模型 ID 保持固定。
- `set-backend` 只支援文件列出的 roles 和 backend values。
- `reset --state` 僅接受已知的 workflow states；未知值會以錯誤結束，且不會變更任何內容。
- AI workflow commands 可能修改目標專案的 Git worktree，並可能產生 provider 使用費用。

## Future Direction

This project aims to evolve from a deterministic multi-agent orchestration framework into an AI organization simulator capable of dynamically forming engineering teams, allocating responsibilities, and governing autonomous collaboration.

## 授權條款

本專案採用 [Apache License 2.0](LICENSE) 授權。
