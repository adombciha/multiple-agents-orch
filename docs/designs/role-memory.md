# 角色記憶（Role Memory）

- **Author:** adombciha
- **Status:** Accepted（2026-12-11 經 EGM 審查第 5–9 階段，老闆決定與修正已套入）
- **Date:** 2026-12-11

---

## Overview

目前只有走 ollama 的 Developer 讀得到過去的失敗紀錄，而且讀到的是原始錯誤訊息。走 codex 或 agy 的角色什麼都讀不到，老闆說過的話也只在當次 run 有效。

本設計讓每個角色家族在每次呼叫時帶著三樣東西：

- **老闆的決定**：老闆寫下就生效，每次呼叫都注入，所有後端都一樣。
- **提醒**：同一個失敗在不同嘗試重複出現後，由模型寫成一行提醒。只在相同的觸發條件再出現時注入，靠成績決定轉正或淘汰。
- **專業經驗**：每次呼叫最多 1 條，依任務文字挑選。

提醒只是過渡。已轉正的提醒由老闆升級成測試或 lint 規則，由程式強制執行。

系統從第一個 PR 起就記錄指標。模型學到的記憶（提醒、專業經驗）要累積 20 次嘗試的基準後才開始注入；老闆的決定不受這個限制。

記憶存在每個 workspace 的 `brain.db`（SQLite），注入 codex、agy、ollama 三種後端。

## 名詞

| 名詞             | 意思                                                                                                                                                                                                                     |
| ---------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| 後端             | 實際回答的服務：`codex`、`agy`、`ollama`。                                                                                                                                                                               |
| 路由             | 一個角色在 `role_model_routes` 設定的「後端＋模型」清單。呼叫時依序嘗試，前一條失敗就換下一條，這叫 fallback。                                                                                                           |
| 角色家族         | 共用記憶的角色群組。`developer_senior`、`developer_middle`、`developer_junior` 合為 `developer`；`qa_senior`、`qa_middle`、`qa_junior` 合為 `qa`；其他角色各自一個家族。assistant、router 和檢討專用角色不屬於任何家族。 |
| 嘗試             | 一個 run 從規劃到結局的一次執行。同一個 run 被老闆用 `reject` 退回重新規劃，`run_id` 不變，`state["run_attempt"]` 加 1。                                                                                                 |
| 結局             | 一次嘗試的結果：`completed`、`rejected`、`failed`、`abandoned`。research 模式的 run 記為 `research`，不算進指標。                                                                                                        |
| 觸發鍵           | 用來判斷「同一個失敗又發生」的字串：失敗測試的 pytest node ID，或正規化後的 Developer 錯誤簽章。                                                                                                                         |
| 決定             | 老闆寫下的原文規則（kind `decision`）。不計分。                                                                                                                                                                          |
| 提醒             | 模型針對某個觸發鍵寫的一行建議（kind `lesson`）。                                                                                                                                                                        |
| 專業經驗         | 模型或老闆寫的一條做事心得（kind `expertise`），依任務文字挑選。                                                                                                                                                         |
| 學到的記憶       | 提醒和專業經驗的合稱。                                                                                                                                                                                                   |
| `ai_dir`         | 每個 workspace 加分支一個的工作目錄（`.ai-company-<workspace>-<branch>`），放 `state.json` 和報告。                                                                                                                      |
| `target_files`   | Manager 計畫中每個任務要修改的檔案清單。                                                                                                                                                                                 |
| 函式長度 ratchet | `tests/docs/test_function_length_ratchet.py`：`function_length_baseline.json` 列出的函式不能變長，其他函式不能超過 50 行。                                                                                               |

## The Problem

### 1. 同一個錯一再發生

- Developer 失敗時，程式用 `brain.remember` 記下錯誤，但只有走 ollama 的 Developer 會讀回來（`developer.py:1544-1547`）。
- 預設路由下，`developer_senior`、`developer_middle`、Manager、Architect、Reviewer 的第一條路由都是 codex，讀不到這些紀錄。
- 讀得到的部分是原始錯誤訊息，不是整理過的提醒。
- 現有的失敗簽章 `developer_error_signature`（`state.py:59-61`）已經去掉數字，但它存在每個任務自己的 state 裡（`developer.py:1162-1166`），而且 `clear_run_state` 會清掉（`main.py:135`）。所以程式認不出「這個錯在上一次嘗試也發生過」。

### 2. 老闆要一再重講

- 老闆對計畫的回饋（`review revise --reason`）只在當次 run 有效。
- 沒有地方可以寫下「以後都這樣做」。

### 3. 寫在 prompt 裡的提醒不可靠

- 模型可以不照提醒做，提醒也會讓 prompt 變長。
- 輸入超過模型的上下文時，`InputContextExceeded` 會讓呼叫改走下一條路由（`state.py:2603`）。下一條路由也是老闆設定的，但這次切換是記憶造成的，而且沒有被記錄成記憶的後果。
- 真正能擋住同一個錯的，是測試或 lint 規則。

### 4. 無法判斷改進有沒有用

- 沒有跨 run 的指標。
- 不先量基準就加上學到的記憶，之後無法分辨變好是因為記憶，還是因為換了模型或任務比較簡單。前後比較本身也分不開這兩者，所以報告會附上每次嘗試實際用到的後端，判斷由老闆做。

### 守規矩

老闆的優先順序是「守規矩勝過快」：系統照設定的模型、路由和老闆決定執行。記憶不能在沒有紀錄的情況下改變路由、模型、effort 或核准流程。

本設計有一個老闆核准的例外：

- QA 執行 pytest 時，程式透過環境變數 `PYTEST_ADDOPTS` 加上 `--junitxml=<絕對路徑> -o junit_family=xunit1`，取得機器可讀的測試結果。
- 老闆設定的 `test_command` 字串不改動；原本的 `PYTEST_ADDOPTS` 保留在前面。
- 每次加上這些參數，都寫進 log 和 `test_results.txt`。

## Goals

- **G1 老闆決定**
  - 老闆用 `brain remember --role <家族|all> "<原文>"`，或 `review revise --reason "<原文>" --remember`，寫下一條決定。
  - 寫入後，該家族的每一次模型呼叫，不論後端，system prompt 都包含這條原文，直到老闆刪除。不受 20 次基準限制。
  - 寫入時檢查額度：所有決定加起來，必須放得進該家族所有路由中最小的記憶額度。超過就拒絕寫入並說明原因。執行時不會丟掉決定。
- **G2 重複失敗變成提醒**
  - 觸發鍵：QA 的失敗測試 node ID（來自 JUnit XML），或 Developer 的錯誤簽章。
  - 同一個觸發鍵在兩次不同的嘗試都失敗時，developer 家族排一次檢討，產生一條 300 字元以內的提醒，狀態是試用。
  - 提醒在兩種情況下注入：任務的 `target_files` 碰到它的觸發檔案，或本次嘗試已經發生同一個觸發鍵的失敗（重試）。
  - 被淘汰的提醒，同一個觸發鍵不會再產生新提醒，直到老闆用 `brain restore` 救回。
- **G3 專業經驗**
  - developer 家族的檢討也可以產生專業經驗。
  - 其他家族在本次嘗試有負面事件時（見「負面事件」表），檢討一次，只產生專業經驗。
  - 每個家族每次呼叫最多注入 1 條。
  - QA、Reviewer、Architect 的學到的記憶，要老闆用 `brain approve` 核准後才注入。
- **G4 提醒升級成檢查**
  - 已轉正、而且有觸發鍵的提醒列為候選。
  - 老闆用 `brain enforce <id>` 送出「加入能防止這個失敗的測試或 lint 規則」的一般需求，走完整的計畫、核准、QA、Reviewer 流程。
- **G5 老闆看得到**
  - 每次記錄結局、或決定有變動時，程式產生 `memory_report.md`，GUI 的報告區顯示它。
  - `brain list`、`brain show <id>`、`brain report` 可以查每條記憶的出處、判定紀錄、淘汰原因，以及指標。
- **G6 先量基準**
  - 從第一個 PR 起，每次嘗試的結局和事件都記錄下來，指標在報告時計算。
  - 學到的記憶累積 20 次記錄過結局的嘗試（不含 research）後，注入與檢討才開始。
- **G7 守規矩**
  - 記憶不改變路由、模型、effort 或核准流程。
  - 學到的記憶放不下時，先丟專業經驗，再丟提醒；每一項都寫進報告。決定永遠不丟。
- **G8 存訓練資料**
  - 每次角色呼叫的 system prompt、prompt、輸出、實際回答的後端與模型，以及 `run_id` 和嘗試次數，存在本機的 `brain-training.db`。
  - 只保留最近 20 個 run；相同的 prompt 內容只存一份。
  - 不交付、不上傳；供日後評估是否微調本地角色。

## Non-Goals

- 跨專案共享記憶。每個 workspace 的 `brain.db` 各自獨立，老闆的決定要在每個專案各寫一次。
- 向量搜尋或語意比對。
- 讓模型在任務中自己查記憶。
- GUI 的記憶管理畫面。只有 CLI，GUI 只顯示報告。
- 寫入 Hindsight。
- 訓練或微調任何模型。
- 隨機對照組、把成功範例放進 prompt。
- 依關鍵字注入提醒。提醒只走觸發式注入；只有專業經驗保留 1 個依任務文字挑選的名額。
- 未經老闆核准，就把 QA、Reviewer、Architect 學到的記憶注入。
- 改動老闆設定的 `test_command` 字串。
- 非 pytest 測試工具的測試 ID。這類專案只有 Developer 錯誤簽章會產生觸發鍵，QA 失敗不產生觸發鍵。

## 已決事項

以下都是老闆在 2026-12-11 做的決定。

- **Q1 測試觸發鍵的來源**：JUnit XML，由程式透過 `PYTEST_ADDOPTS` 自動附加。指令可能是 `pytest -q && ruff check .` 這種組合，所以不改字串。審查後老闆再次確認保留，並加上 `-o junit_family=xunit1`，讓測試 ID 能拼成 pytest node ID。
- **Q2 專業經驗**：保留，每個家族每次呼叫 1 個名額。非 developer 家族在有負面事件時也檢討。
- **Q3 基準算哪些嘗試**：全部結局都算，包括被 reset 放棄的。research 模式不算（審查後補充）。
- **Q4 reject 後重做**：`run_id` 不變，另外記嘗試次數，帳本的鍵是 `ai_dir` + `run_id` + 嘗試次數。
- **寫入方式**：模型提案，成績決定。QA、Reviewer、Architect 學到的記憶另外要老闆核准。
- **淘汰後**：擋住同一個觸發鍵重提，老闆可以救回；淘汰紀錄永遠不刪。
- **升級候選**：只有已轉正的提醒。已知限制寫在「計分與轉正淘汰」。
- **上線**：累積 20 次基準後自動開啟學到的記憶；老闆的決定不受限制。
- **訓練資料**：保留，加上保留上限和去重。
- **範圍**：不拆分，完整實作。

## Critical User Journeys (CUJs)

### CUJ 1：老闆只講一次

- **Given**：Reviewer 的第一條路由是 codex。
- **When**：老闆執行 `brain remember --role reviewer "不接受沒有測試的修 bug PR"`。
- **Then**：
  - 下一次 Reviewer 呼叫的 system prompt 包含這句原文，路由和模型不變。不論基準收集到第幾次都一樣。
  - `brain list` 列出這條決定，種類 `decision`，出處 `owner`。
  - 如果這條決定會讓 reviewer 家族的決定總長超過最小額度，指令失敗並印出目前用量和上限，什麼都不寫入。

### CUJ 2：重複失敗變成提醒

- **Given**：基準已滿 20 次。第 1 次嘗試中，Developer 修改 `src/api.py` 後，`tests/test_api.py::test_timeout` 失敗；之後另一次嘗試（同一個 run 被 reject 後重做，或另一個 run），同一個測試又失敗。
- **When**：第二次失敗的那次嘗試記錄結局。
- **Then**：
  - 檢討佇列多一筆。下一個 run 開始時，`memory_retro_developer` 角色產生一條試用提醒，觸發鍵是這個 node ID，觸發檔案是 `tests/test_api.py`。
  - 之後的任務，`target_files` 包含 `tests/test_api.py` 時注入；或同一次嘗試中這個測試已經失敗過，在重試時注入。
  - 注入之後這個測試有執行而且沒有失敗，記一次「有幫助」；注入之後又失敗，記一次「沒幫助」；注入之後測試沒有執行，不判定。

### CUJ 3：提醒升級成檢查

- **Given**：一條提醒已轉正。
- **When**：老闆執行 `brain enforce <id>`。
- **Then**：
  - 系統用和 `start` 相同的入口送出一般需求：「加入能防止〈提醒內容〉的測試或 lint 規則」。這個需求跟其他需求一樣要經過老闆核准。
  - 目前不能開始新需求時（例如有進行中的 run），只印出需求文字和原因，不改變任何狀態，回傳非 0。

### CUJ 4：先量基準，再開啟學到的記憶

- **Given**：剛安裝這個功能的專案。
- **When**：記錄完第 1 到第 20 次嘗試的結局，包括被 reset 放棄的。
- **Then**：
  - 每次嘗試的結局和事件都記錄下來；提醒、專業經驗的注入與檢討都不執行；報告顯示「基準收集中（n/20）」。
  - 老闆的決定在這段期間照常注入。
  - 第 21 次嘗試起，學到的記憶開始注入、檢討開始執行，報告顯示已開啟。

### CUJ 5：學到的記憶放不下

- **Given**：基準已滿；ollama 角色的記憶額度扣掉決定後，放不下所有符合條件的提醒和專業經驗。
- **When**：這個角色被呼叫。
- **Then**：
  - 先丟專業經驗，再從最新的試用提醒開始丟，直到放得下。決定不丟。
  - 每丟一項寫一則 warning，並寫進這次嘗試的 `memory_report.md`。
  - 呼叫照原路由、原模型執行。

## Technical Plan (Architecture)

### 元件分工

- **`orchestrator/core/brain.py`**：只負責儲存，包含資料表、版本遷移和讀寫。舊的 `memories` 表保留給 `brain search`。
- **`orchestrator/core/role_memory.py`**（新增）：家族對應、事件、結局記錄、基準門檻、計分與轉正淘汰。
- **`orchestrator/core/memory_inject.py`**（新增）：挑選記憶、組裝記憶區塊、額度。
- **`orchestrator/core/memory_retro.py`**（新增）：檢討佇列、檢討的 prompt 與守門。
- **`orchestrator/core/memory_report.py`**（新增）：指標與 `memory_report.md`。
- **`orchestrator/core/junit_report.py`**（新增）：判斷要不要附加 `PYTEST_ADDOPTS`、解析 JUnit XML。
- **`orchestrator/core/training_log.py`**（新增）：`brain-training.db` 的寫入與保留上限。
- **`orchestrator/brain_cli.py`**（新增）：`brain` 子指令的處理函式。`main.py` 已經 1524 行，不再往裡面加。
- **既有程式的掛載點**：每個掛載點都寫在實作計畫裡。已在 ratchet 上限的函式，同一個 PR 內要拆出 helper，讓函式淨增行數 ≤ 0。

### 資料流

```text
 事件（發生當下就寫入，只新增不覆寫）
 ─────────────────────────────────────
 QA 跑測試 ──PYTEST_ADDOPTS──> junit.xml ──解析──> 失敗 node ID ──┐
 Developer 失敗（exception）──分類、正規化──> 錯誤簽章 ─────────────┤
 負面事件、老闆回饋 ─────────────────────────────────────────────┤
                                                              v
                                        role_memory.record_event()
                                        → brain.db: memory_events（seq 遞增）

 注入（每次 call_agent）
 ───────────────────────
 call_agent ──> _system_prompt_for(orch, role, system_prompt)
                  ├─ 決定（家族＋all，全部）
                  ├─ 提醒（基準已滿；檔案重疊或重試；最多 3 條）
                  ├─ 專業經驗（基準已滿；最多 1 條）
                  └─ 額度：家族所有路由中最小的額度；只裁學到的記憶
              → system prompt 的 [ROLE_MEMORY] 段落
              → brain.db: memory_injections（每次嘗試每條記憶一筆，記首次 seq）

 結局（每次嘗試只記一次）
 ──────────────────────
 clear_run_state（reject / reset）──┐
 新 run 開始前（讀上一份 state.json）─┴─> role_memory.record_outcome()  ← 不呼叫模型
                                         ├─ attempts：結局、生效的決定 id
                                         ├─ 判定本次注入過的學到的記憶
                                         ├─ 轉正／淘汰
                                         ├─ 需要檢討的家族 → pending_retrospectives
                                         └─ 重寫 memory_report.md

 檢討（工作流程執行緒，run_to_end 開始時）
 ──────────────────────────────────────
 處理佇列：每次最多 2 次呼叫，角色 memory_retro_<家族>（只有一條路由）
   → 程式守門 → role_memories（試用；QA/Reviewer/Architect 另待核准）
```

### 資料（`brain.db`，`PRAGMA user_version = 2`）

| 表                       | 用途         | 欄位                                                                                                                                                                                                                                                                                                                                                                     |
| ------------------------ | ------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `role_memories`          | 記憶本身     | `id` 主鍵、`family`、`kind`（decision/lesson/expertise）、`content`、`status`（pending_approval/trial/active/retired）、`trigger_kind`（test/error/NULL）、`trigger_key`、`trigger_files`（JSON）、`injected_attempts`、`helped`、`not_helped`、`source`（owner/retro）、`source_events`（JSON）、`retired_reason`（evidence/expired/owner）、`created_at`、`updated_at` |
| `role_memories_fts`      | 專業經驗搜尋 | FTS5 external content，`tokenize='trigram'`，由寫入函式同步                                                                                                                                                                                                                                                                                                              |
| `memory_events`          | 事件流水帳   | `seq` 主鍵（遞增）、`ai_dir`、`run_id`、`attempt`、`family`、`event_type`、`key`、`files`（JSON）、`detail`（最多 500 字元）、`created_at`                                                                                                                                                                                                                               |
| `memory_injections`      | 注入紀錄     | 唯一鍵（`ai_dir`、`run_id`、`attempt`、`memory_id`）、`first_seq`                                                                                                                                                                                                                                                                                                        |
| `attempts`               | 結局帳本     | 唯一鍵（`ai_dir`、`run_id`、`attempt`）、`outcome`、`recorded_at`、`decision_ids`（JSON）、`learned_enabled`、`first_pass_tasks`、`counted_tasks`（指標 2 用）                                                                                                                                                                                                           |
| `pending_retrospectives` | 檢討佇列     | `id` 主鍵、`ai_dir`、`run_id`、`attempt`、`family`、`trigger_key`、`event_seqs`（JSON）、`failed_tries`、`created_family_attempt`                                                                                                                                                                                                                                        |

- 指標不另存，`brain report` 和 `memory_report.md` 從 `attempts` 與 `memory_events` 計算。
- FTS 表在獨立的步驟建立。SQLite 不支援 trigram（3.34 以前）時，FTS 表不建立，其他表照常；專業經驗改用 `LIKE`，報告標示「trigram 不可用」。
- **訓練資料**放在 `brain.db` 旁邊的 `brain-training.db`：
  - 表 `calls`：`ai_dir`、`run_id`、`attempt`、`role`、`family`、`backend`、`model`、`system_sha`、`prompt_sha`、`output_sha`、`ok`、`created_at`。
  - 表 `blobs`：`sha256` 主鍵、`text`。相同內容只存一份。
  - 寫入時刪掉最近 20 個 `run_id` 以外的資料，再刪掉沒被引用的 blobs。
  - `_orchestrator_owned` 排除這個檔案和它的 `-journal`、`-wal`、`-shm`。

### 嘗試與結局

- `state["run_attempt"]` 預設 1；舊的 `state.json` 沒有這個欄位時視為 1。
- 結局只在兩個地方記錄，兩者都從當下的 state 推算，重複呼叫也只記一次：

| 入口                                        | 記錄的時機                                                    | 結局                                                                                                  |
| ------------------------------------------- | ------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------- |
| CLI `reject`、GUI 退回規劃（`/api/reject`） | `clear_run_state(reason="reject")`，記錄後 `run_attempt` 加 1 | 狀態是 FAILED 時 `failed`，否則 `rejected`                                                            |
| CLI `reset`、GUI reset（`/api/reset`）      | `clear_run_state(reason="reset")`                             | 狀態是 FAILED 時 `failed`，否則 `abandoned`                                                           |
| 新 run 開始（CLI `start`、GUI 新任務）      | 建立新 state 之前，讀上一份 `state.json`                      | `delivery.delivered` 為真時 `completed`；research 時 `research`；FAILED 時 `failed`；其他 `abandoned` |

- `review reject` 只把狀態設成 FAILED，結局在之後的 reject、reset 或新 run 開始時記錄為 `failed`。
- GUI 的退回規劃只接受 FAILED 的 run，所以它記的結局一定是 `failed`。
- 交付完成的程式路徑有好幾條（`manager.py`、`delivery.py`），都不需要掛載點：結局在下一次開始時從 `delivery.delivered` 讀出。
- 結局只看自己 `ai_dir` 的 `state.json`，不會碰到其他分支的嘗試。
- 寫入 `brain.db` 失敗時寫 warning；下一次開始時，封存目錄裡的 `state.json` 還在，會再補記一次。

### 觸發鍵

- **測試**：
  - `junit_report.pytest_env` 判斷要不要附加參數。`test_command` 含 `pytest`，而且以下地方都沒有 `junitxml` 或 `--junit-xml`，才附加：
    - worktree 裡的 `pytest.ini`、`.pytest.ini`、`pytest.toml`、`.pytest.toml`、`pyproject.toml`（`[tool.pytest.ini_options]`、`[tool.pytest]`）、`tox.ini`、`setup.cfg`
    - 目前的 `PYTEST_ADDOPTS`
    - `test_command` 本身
  - 每次跑測試前刪掉舊的 `junit.xml`。
  - node ID 的組法：`file` 屬性 + `::` + classname 去掉模組路徑後剩下的類別名稱（有的話）+ `::` + `name`。結果和驗收標準使用的 pytest node ID 相同，例如 `tests/test_api.py::TestX::test_timeout[1]`。
  - 觸發檔案只有測試檔本身，不是整個 run 的 `target_files`。
  - 測試輸出顯示環境依賴問題時（`qa_environment_dependency`，`qa.py:57`、`qa.py:410`），這次的失敗不記事件。
  - 沒有 XML 時（非 pytest，或老闆自己設定了 junitxml），不產生測試事件，記一筆 `junit_status`（missing）。
- **Developer 錯誤**：
  - 事件在 `retry_task_or_pause` 記錄。它收到的是文字，有三個來源：模型呼叫的 `RuntimeError`、回應漏掉目標檔案、檔案沒有全部寫出。
  - 以 `All configured routes failed` 開頭的文字不產生事件：timeout、額度用完、後端不能用，都會彙總成這個錯誤。取消（`ModelCallCancelled`）是 `BaseException`，不會到這裡。
  - 新增 `developer_error_key(text)`：取第一行，去掉數字、路徑、引號內容，空白合併，截成 120 字元。這段可讀文字就是 key。
  - `developer_error_signature` 改成對 `developer_error_key` 的結果取 sha256，同一個 run 內的重複偵測也因此認得只差路徑的錯誤。
  - 觸發檔案是失敗任務自己的 `target_files`。
- **重複判定**：同一個 key 在更早的任何一次嘗試（同 workspace，不分 run）也失敗過，就算重複。
- **長期失敗**：一個 key 至少失敗 3 次，而且從第一次失敗起，它有執行的每一次嘗試都失敗；報告另外列出，指標 1 不算它，也不觸發檢討。失敗 2 次（包括連續 2 次）算重複。

### 注入

- 注入點是 `call_agent` 裡呼叫 `inject_ponytail_prompt` 的那段敘述，改成 `_system_prompt_for(self, role, system_prompt)`：先做原本的 ponytail 注入，再附加記憶區塊。`call_agent` 不變長。
- 記憶放在 system prompt，不放在 prompt 開頭，以免被 router 拿去當任務摘要（`state.py:2205-2213`）。
- `family_of(role)` 回傳 None 的角色不注入：assistant、router、`memory_retro_*`。
- 區塊格式：

  ```text
  [ROLE_MEMORY]
  決定：
  - …
  提醒（參考）：
  - …
  經驗（參考）：
  - …
  [/ROLE_MEMORY]
  ```

  記憶文字中出現 `[FILE_START:`、`[ROLE_MEMORY]`、`[/ROLE_MEMORY]` 時，把 `[` 換成全形 `［`。

- **組成**：
  1. 決定：家族與 `all` 的全部決定。
  2. 提醒（基準已滿才有）：`active` 的，加上每個家族最多 1 條 `trial` 的，總數最多 3 條。符合以下任一條件才注入：
     - 觸發檔案和目前任務的 `target_files` 有交集。
     - 本次嘗試的事件裡，同一個觸發鍵已經失敗過（重試）。

     超過 3 條時，重試條件優先，其次依建立時間由舊到新。

  3. 專業經驗（基準已滿才有）：最多 1 條。
     - 查詢詞：`target_files` 的檔名（去掉副檔名）、任務文字中 3 字元以上的英數識別字、中文每 3 個字一組，最多 20 個，各自加引號，用 OR 組成 trigram 查詢。
     - 依 bm25 排序，取第 1 名。
     - 任務文字：developer 家族是目前任務（`state["active_task_id"]` 指到的任務）的描述；其他家族是本次 run 的需求文字（`request.md`）。沒有目前任務時只用需求文字。
     - 「目前任務的 `target_files`」也是指 `active_task_id` 的任務；沒有目前任務時，提醒只靠重試條件注入。
  4. QA、Reviewer、Architect 學到的記憶，狀態是 `pending_approval` 時不注入。
- **額度**：
  - `MEMORY_CHAR_BUDGET` 每個後端一個值：`ollama` 2000、`codex` 6000、`agy` 6000 字元。家族的額度是它所有路由後端中最小的值。
  - 決定在寫入時檢查，不會超過額度。
  - 學到的記憶用剩下的額度，放不下時先丟專業經驗，再從最新的試用提醒開始丟。每丟一項寫 warning，也寫進報告。
- **開關**：
  - `role_memory_enabled=false`：不注入任何記憶、不檢討，事件和結局照記。
  - 學到的記憶：已記錄結局的嘗試（不含 research）達到 `BASELINE_ATTEMPTS = 20`，或設定 `role_memory_baseline_override=true`（只給測試和實機驗證用，不寫進文件的使用說明），才注入和檢討。

### 計分與轉正淘汰

- 決定不計分。
- 只判定本次嘗試注入過的學到的記憶，每條每次嘗試判定一次，只看 `seq` 大於 `first_seq` 的事件：

| 種類     | 有幫助                                                                                     | 沒幫助                 | 不判定                          |
| -------- | ------------------------------------------------------------------------------------------ | ---------------------- | ------------------------------- |
| 測試提醒 | 注入後有 `junit_status`（ok）事件，而且觸發鍵沒有失敗                                      | 注入後觸發鍵又失敗     | 注入後測試沒有執行              |
| 錯誤提醒 | 注入後，碰到觸發檔案的任務有 Developer 結果（`task_completed` 事件），而且觸發鍵沒有再出現 | 注入後觸發鍵又出現     | 注入後沒有相關的 Developer 結果 |
| 專業經驗 | 注入後該家族沒有負面事件                                                                   | 注入後該家族有負面事件 | 嘗試在注入後立刻結束（reset）   |

- `injected_attempts` 只算實際注入過的嘗試。
- **轉正**：`injected_attempts ≥ 3`，而且 `helped − not_helped ≥ 2`。
- **淘汰**：
  - `not_helped − helped ≥ 2`：`retired_reason = evidence`。
  - 試用中、注入過 6 次仍未轉正：`retired_reason = expired`。
  - 老闆 `brain forget`：`retired_reason = owner`。
- 淘汰的紀錄永遠不刪。同一個觸發鍵有淘汰紀錄時，不再產生新提醒；`brain restore <id>` 把那條放回試用、計數歸零，並解除這個觸發鍵的封鎖。
- 等待老闆核准（`pending_approval`）的期間，不注入、不計時。
- **升級候選**：已轉正、而且有觸發鍵的提醒。
  - **已知限制**：提醒沒用時，同一個失敗會一直重複，那條提醒最後被淘汰，不會成為候選。報告的「重複觸發鍵」和「長期失敗」會列出這些 key，老闆可以自己決定寫成測試或決定。

### 負面事件

| 事件                                      | 歸屬家族  | 來源                                                                   |
| ----------------------------------------- | --------- | ---------------------------------------------------------------------- |
| `plan_rejected`：Architect 退回計畫       | manager   | `architect.py` 的 `step_reviewing_plan`                                |
| `plan_revised_by_owner`：老闆 revise 計畫 | manager   | `main.py` 的 `apply_review_decision` revise 分支                       |
| `verdict_overridden`：老闆推翻 QA 判定    | qa        | `main.py` 的 `apply_review_decision` QA 分支（決定是 pass、來源是 QA） |
| `test_failed`、`dev_error`                | developer | QA、Developer                                                          |

- Reviewer 退回程式碼不算 developer 家族的負面事件，以免獎勵寬鬆的把關。
- reviewer 家族沒有自動的負面事件。Reviewer 的暫停有兩種，都不是「老闆推翻判定」：修訂次數用完的暫停，pass 會回到 IMPLEMENTING 繼續修；要老闆決定的暫停，accept-existing 是接受快照。所以 Reviewer 的專業經驗只能由老闆用 `brain remember --kind expertise` 寫入。
- 老闆回饋（`owner_feedback` 事件，指標 3 用）來自兩個地方：計畫的 revise 理由（`acceptance.update_plan_feedback`）和交付的 revise 理由（`acceptance.revise`）。`confirm_delivery` 的 `acceptance_reason` 是接受交付的理由，不是修正，不記錄。

### 檢討

- **觸發**：
  - developer 家族：觸發鍵重複，而且不是長期失敗、沒有被封鎖。
  - 其他家族：本次嘗試有負面事件。
- **佇列**：記錄結局時排入。佇列項目在該家族又經過 6 次嘗試後過期。
- **執行**：
  - 在 `run_to_end` 開始時處理，CLI 和 GUI 都會經過這裡。只在狀態是 PLANNING、而且 `state["memory_retro_attempt"]` 不等於目前的 `run_attempt` 時處理；處理後把它設成目前的 `run_attempt`。所以每次嘗試只處理一次，從暫停恢復不會再處理。CLI `step` 不經過 `run_to_end`，不處理。
  - 每次最多 `MAX_RETROS_PER_ATTEMPT = 2` 次呼叫。優先順序：developer、manager、architect、qa、其他；同一家族內，舊的優先。
  - 呼叫角色 `memory_retro_<家族>`，用 `call_role_model_routes`。預設設定給這些角色各一條路由，照抄家族領頭角色的第一條：developer 抄 `developer_senior`，qa 抄 `qa_senior`，其他抄同名角色。只有一條路由，所以不會 fallback；老闆可以在 config 改。
  - 後端不能用（`backend_available` 為假）時不呼叫、不計次，留到下次。
  - 呼叫失敗才計一次，`MAX_RETRO_TRIES = 3` 次後丟棄並寫進報告。
  - 佇列長度寫進報告。
- **輸入**：觸發事件的摘要、該家族的 `active` 記憶，以及同一個 key 已淘汰的記憶。
- **輸出**：JSON `{"memories":[{"kind":"lesson"|"expertise","content":"…"}]}`，用 `base_agent.extract_json_response` 解析。
- **守門**：
  - 每次最多 3 條，每條最多 `MAX_MEMORY_CHARS = 300` 字元。
  - developer 以外的家族只能產生 `expertise`；`decision` 一律拒絕；家族強制設成被檢討的家族。
  - 內容含 `[FILE_START:`、`[ROLE_MEMORY`、`System Instructions` 的一律丟棄。
  - 至少一個查詢詞（定義同「注入」的專業經驗查詢詞）要出現在觸發事件的文字裡。
  - 專業經驗和同家族任何一條 `active`、`trial`、`retired` 記憶的字元 trigram Jaccard 相似度 ≥ 0.6 時丟棄。
  - 寫入時狀態是 `trial`；QA、Reviewer、Architect 家族是 `pending_approval`。

### 老闆介面（CLI）

| 指令                                                                      | 新增或既有 | 作用                                                                                     |
| ------------------------------------------------------------------------- | ---------- | ---------------------------------------------------------------------------------------- |
| `brain remember --role <家族\|all> [--kind decision\|expertise] "<原文>"` | 新增       | 新增決定或專業經驗；決定超過額度就拒絕                                                   |
| `brain remember --replace <id> "<原文>"`                                  | 新增       | 改寫一條，重新檢查額度                                                                   |
| `review revise --reason "…" --remember`                                   | 新增選項   | 把 reason 存成 manager 家族的決定；必須搭配 `--reason`；額度不足時整個指令失敗，計畫不變 |
| `brain list [--role] [--kind] [--status] [--enforceable] [--all]`         | 新增       | 一行一條；預設不顯示已淘汰的                                                             |
| `brain show <id>`                                                         | 新增       | 出處、每次判定、淘汰原因                                                                 |
| `brain approve <id>`                                                      | 新增       | 核准 QA、Reviewer、Architect 學到的記憶，狀態改成 `trial`                                |
| `brain forget <id>`                                                       | 新增       | 決定：刪除；學到的記憶：標為 `retired`（owner），繼續擋住同一個 key                      |
| `brain restore <id>`                                                      | 新增       | 放回試用、計數歸零、解除觸發鍵封鎖                                                       |
| `brain enforce <id>`                                                      | 新增       | 送出「加入測試或 lint 規則」的需求；不能開始新需求時只印出文字                           |
| `brain report [--runs N]`                                                 | 新增       | 指標與記憶變化                                                                           |
| `brain search`                                                            | 既有       | 不變，查舊的 `memories` 表                                                               |
| `brain prune`                                                             | 既有       | 不變，舊 `memories` 表保留最近 200 筆；新表不刪                                          |

`--role` 接受的值：`all`、`developer`、`qa`、`manager`、`architect`、`reviewer`，以及設定中其他非 developer、非 qa 的角色名稱。

### 報告

- `role_memory.write_report(orch)` 從 `brain.db` 產生 `ai_dir/memory_report.md`，不經過模型。記錄結局、決定變動、檢討處理完之後都會重寫。
- 內容：
  - 基準進度（n/20）或「已開啟」。
  - 生效中的決定數。
  - 上一次嘗試的結局與記憶變化：新增、判定、轉正、淘汰、被丟掉的記憶。
  - 待核准的記憶、檢討佇列長度、被丟棄的檢討。
  - 指標：最近 20 次嘗試。
  - 重複觸發鍵與長期失敗。
  - 升級候選。
  - trigram 是否可用。
- GUI 在 `_reports()` 加一筆 `memory`，報告區就會顯示。
- `brain report` 印出同樣的內容，可以用 `--runs` 指定範圍。

### 指標

- **指標 1 重複失敗**：每次嘗試中，失敗、而且在更早任何一次嘗試也失敗過的不同觸發鍵數量，不含長期失敗。
- **指標 2 一次就過**：
  - 任務：記錄結局時，`task["revisions"] == 0` 的任務占比；不算 `FIX-QA`、`FIX-REV`、`HUMAN-REVIEW` 開頭的任務和唯讀任務。
  - 計畫：本次嘗試沒有 `plan_rejected`、也沒有 `plan_revised_by_owner` 事件。
- **指標 3 老闆重講**：每次老闆回饋（`owner_feedback` 事件），跟所有更早嘗試的回饋比對；正規化（去空白、標點、轉小寫）後完全相同，或字元 trigram Jaccard ≥ 0.6，算一次重講。
- 每次嘗試另外附上：結局、生效的決定 id、學到的記憶是否開啟、各後端的呼叫次數（從 `llm_usage.jsonl` 依 `run_id` 和這次嘗試的時間範圍統計）。
- 報告只呈現數字和比較，保留或關閉由老闆判斷。

## Risks & Mitigations

| 風險                                                           | 影響                                                                                    | 對策                                                                                                                                                                                                |
| -------------------------------------------------------------- | --------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 模型寫的記憶被注入攻擊汙染（錯誤訊息或測試輸出來自 repo 內容） | codex、agy 把 system prompt 當成 `System Instructions` 文字；被汙染的提醒會影響整個家族 | 學到的記憶放在「參考」段落，跟決定分開；內容過濾；300 字元上限；關鍵字必須出自觸發事件；把關角色（QA、Reviewer、Architect）要老闆核准；`brain.py:32-34`「模型輸出不進記憶」的說明改寫成現況         |
| 記憶內容送到外包後端                                           | 公司知識離開本機                                                                        | 老闆已核准；外包本來就看得到整份程式碼。README「vendor 看不到記憶」的說法改掉                                                                                                                       |
| 訓練資料包含檔案內容和密鑰                                     | 外洩                                                                                    | 只放本機；不交付（`_orchestrator_owned`）；報告和 CLI 不印內容；保留最近 20 個 run。老闆自己 `git add -A` 會把 `brain.db` 和 `brain-training.db` 加進 commit，文件建議把它們寫進專案的 `.gitignore` |
| 資料成長                                                       | 硬碟                                                                                    | 訓練資料有保留上限並去重；`memory_events.detail` 最多 500 字元；淘汰的記憶不刪，但每條最多 300 字元                                                                                                 |
| GUI 的 HTTP 執行緒和工作流程執行緒同時寫 `brain.db`            | 寫入失敗                                                                                | 每次寫入用獨立連線和短交易；SQLite `busy_timeout` 5 秒；寫入失敗寫 warning，結局在下次開始時補記                                                                                                    |
| 版本遷移失敗                                                   | 舊功能跟著壞                                                                            | 遷移分步驟，FTS 獨立建立；失敗時舊的 `memories` 表照常可用，報告標示                                                                                                                                |
| SQLite 太舊，不支援 trigram                                    | 專業經驗搜尋失效                                                                        | 改用 `LIKE`，報告標示                                                                                                                                                                               |
| 學到的記憶讓輸入超過上下文                                     | 呼叫改走下一條路由                                                                      | 額度依家族最小的後端計算；超過時裁掉學到的記憶並寫進報告                                                                                                                                            |
| 本機檢討呼叫拖慢 run 開始                                      | 老闆等待                                                                                | 每次最多 2 次；後端不能用時直接跳過                                                                                                                                                                 |

## Alternatives Considered

### 儲存方式

#### A1：每個角色一個 Hindsight bank

- **Pros**：有語意搜尋和內建的記憶整理。
- **Cons**：違反「自動化不寫入 Hindsight」；背景推論會跟前景搶本機 Ollama；無法逐條試用和計分。
- **Reason for Rejection**：Rejected by owner：違反既有規定，也做不到逐條計分。

#### A2：每個角色一個 Markdown 規則檔，或決定放在 `config.json`

- **Pros**：老闆可以直接看、直接改。
- **Cons**：學到的記憶需要逐條狀態；`config.json` 在 `ai_dir` 裡，每個分支一份，決定會綁在分支上。
- **Reason for Rejection**：Rejected by owner：`brain.db` 每個 workspace 一份，同時放得下決定和需要狀態的記憶。

### 誰寫入學到的記憶

#### A3：每條都要老闆核准

- **Pros**：模型的輸出不會未經檢查就進入 prompt。
- **Cons**：老闆成為瓶頸，記憶增加的速度等於老闆審查的速度。
- **Reason for Rejection**：Rejected by owner：改為模型提案、成績決定。把關角色（QA、Reviewer、Architect）仍需核准。

#### A4：只記錄事實，不讓模型寫

- **Pros**：模型輸出不寫入記憶，`brain.py` 原本的說明仍然成立。
- **Cons**：記憶只是日誌，沒有可以照做的提醒或經驗。
- **Reason for Rejection**：Rejected by owner：無法達成「角色自己累積」。

#### A5：縮小成「老闆決定＋重複偵測＋報告」，學到的記憶延後

- **Pros**：規則最少；模型輸出不進入記憶；審查找到的大部分矛盾都不存在。
- **Cons**：角色不會自己累積，重複的失敗要靠老闆寫成測試或決定。
- **Reason for Rejection**：Rejected by owner（2026-12-11 審查後）：選擇完整範圍。

#### A6：模型提案、老闆逐條核准，不計分

- **Pros**：保留「角色自己累積」，又不需要計分和自動淘汰。
- **Cons**：每一條都要老闆核准。
- **Reason for Rejection**：Rejected by owner（2026-12-11 審查後）：選擇完整範圍。

### 注入與計分方式

#### A7：每次依關鍵字注入，計分沿用 `scoring.py` 的 EWMA

- **Pros**：所有記憶都有機會被用到。
- **Cons**：每個事件只讓分數動 0.03（`scoring.py` 的 `EVENT_SCALE` 0.1 乘上 `ALPHA` 0.3），沒有事件的試用記憶會自動轉正；觸發條件不存在的嘗試也會累積「有幫助」；Reviewer 退回會讓 developer 的記憶被扣分，獎勵寬鬆的把關；中文沒有詞的邊界，關鍵字搜尋常常對不到。
- **Reason for Rejection**：Rejected by owner：改走觸發式注入。

#### A8：維持依關鍵字注入，只修計分

- **Pros**：保留原本的範圍。
- **Cons**：注入不相關記憶的雜訊仍在，計分規則更複雜。
- **Reason for Rejection**：Rejected by owner：選擇觸發式注入。

### 觸發鍵的資料來源（Q1）

#### A9：解析現有的 pytest 文字輸出（`qa.py:259-261`）

- **Pros**：不碰測試執行；產生的 ID 已經是 pytest node ID；驗收關卡（`acceptance.py:226-239`）也用同一種格式。
- **Cons**：依賴 pytest 的文字輸出格式；`-q` 以外的輸出模式需要另外處理。
- **Reason for Rejection**：Rejected by owner：選擇結構化的 JUnit XML，並在審查後再次確認。

#### A10：只看檔案加錯誤類別

- **Pros**：任何語言都能用。
- **Cons**：太粗，常改的檔案會一直觸發。
- **Reason for Rejection**：Rejected by owner：只保留給 Developer 錯誤使用。

#### A11：由老闆逐專案設定 `test_report_path`，或核准修改指令

- **Pros**：程式不改動任何執行內容。
- **Cons**：沒設定之前沒有資料；每個新專案都要人工處理。
- **Reason for Rejection**：Rejected by owner：選擇由程式透過 `PYTEST_ADDOPTS` 附加。

### 專業經驗（Q2）

#### A12：不做專業經驗，只靠老闆決定

- **Pros**：不多花呼叫。
- **Cons**：非 developer 家族只能靠老闆手寫。
- **Reason for Rejection**：Rejected by owner：老闆要角色愈做愈熟練（動機之一）。

#### A13：每 10 個 run 由 Reviewer 整理慣例，老闆核准後一律注入

- **Pros**：有人把關，沒有計分雜訊。
- **Cons**：多花外包呼叫和老闆的時間。
- **Reason for Rejection**：Rejected by owner：選擇每個家族 1 個名額。

#### A14：非 developer 家族的經驗只能由老闆手寫

- **Pros**：不多花呼叫。
- **Cons**：靠老闆動手。
- **Reason for Rejection**：Rejected by owner：選擇負面事件發生時也檢討。

### 嘗試與基準（Q3、Q4）

#### A15：reject 後不記嘗試次數

- **Pros**：不動任何 state。
- **Cons**：退回前後重複的失敗學不到；被退回的嘗試在指標裡看不到。
- **Reason for Rejection**：Rejected by owner：重做前後的失敗正是要學的東西。

#### A16：reject 後換新的 `run_id`

- **Pros**：每次嘗試獨立。
- **Cons**：改變 `run_id` 的意義，交付紀錄、telemetry、archive、GUI 都要重新檢查。
- **Reason for Rejection**：Rejected by owner：改用 `run_id` + 嘗試次數。

#### A17：基準只算交付完成的嘗試

- **Pros**：雜訊較少。
- **Cons**：一次就過的比例被高估；用 reset 結束的失敗被漏算。
- **Reason for Rejection**：Rejected by owner：所有結局都算。

#### A18：用 hook 在每個交付和失敗的地方結算

- **Pros**：結局馬上記錄。
- **Cons**：交付完成的程式路徑有 4 處以上，GUI 不經過 `run_workflow`，漏掛就會汙染基準。
- **Reason for Rejection**：Rejected by owner（審查後）：改在兩個共用出口從 state 推算。

### 其他

#### A19：為角色訓練或微調模型

- **Pros**：可以改變本地小模型的習慣，例如輸出格式。
- **Cons**：外包模型在訂閱制下不能微調；本機只有 6GB 顯示記憶體；每個角色的資料太少；學錯的東西寫進權重後看不到。
- **Reason for Rejection**：Rejected by owner：先存訓練資料。

#### A20：淘汰的記憶允許自動復活，或淘汰後刪除

- **Pros**：規則較少。
- **Cons**：可能反覆「提案、試用、淘汰」；也查不到淘汰原因。
- **Reason for Rejection**：Rejected by owner：擋住重提，老闆可以救回，紀錄永遠保留。取代原本「淘汰後保留 90 天」的做法。

#### A21：提醒第二次出現就成為升級候選

- **Pros**：沒效的提醒也會被列成候選。
- **Cons**：還沒證明有效的提醒也會被送去寫成測試。
- **Reason for Rejection**：Rejected by owner：只有已轉正的提醒是候選；沒效的重複失敗改由報告的「重複觸發鍵」呈現。

#### A22：隨機對照組、把成功範例放進 prompt

- **Pros**：對照組可以把變化歸因到記憶；示範例子不用訓練就能改善輸出格式。
- **Cons**：一部分嘗試要刻意不注入，轉正變慢；示範例子讓 prompt 變長。
- **Reason for Rejection**：Rejected by owner：先看報告的前後比較。

---

## Non-Functional Requirements

- **隱私與安全**：見 Risks & Mitigations。`telemetry.py:236` 的「Prompt/output content is not stored」改成說明內容存在本機的 `brain-training.db`；`docs/litellm-telemetry.md` 同步修改。
- **成本**：每個 run 開始時最多 2 次檢討呼叫，各走一條固定路由。
- **上線與退回**：
  - 前 20 次嘗試，學到的記憶不注入；決定照常注入。
  - `role_memory_enabled=false` 立即停止注入與檢討，事件照記。
  - `brain.db` 用 `PRAGMA user_version` 管理版本，舊版程式只會用到它認得的 `memories` 表。
  - PR 必須依序合併；要退回時從最新的 PR 開始逐一 revert，最後可以刪除 `brain-training.db`。

## Future Improvements

- 隨機對照組：前後比較看不出結果時再考慮。
- 把成功範例放進 prompt 當示範：資料來自 `brain-training.db`。
- 非 pytest 測試工具的 JUnit XML，例如 jest、gotestsum。
- GUI 的記憶管理畫面。
- 用訓練資料評估是否微調本地角色。

---

## Detailed Implementation Plan

所有行號都以 master `8ec00db` 為準。前面的步驟合併後行號會移動，所以每一處都同時寫出函式名稱。

### 共同規則（每一步都適用）

- **一步一個 PR**，依編號順序合併。每一步的 issue 寫明前置步驟；前置步驟的 issue 還沒關閉，就不要開始做。
- **函式長度 ratchet**：`function_length_baseline.json` 裡的函式不能變長，新函式不能超過 50 行。下面列出要加程式的函式時，同時寫出要抽出去的程式段落，抽出之後函式長度不增加。抽出只搬移程式，不改行為。函式縮短後執行 `python3 -m tests.docs.test_function_length_ratchet --update`。
- **測試**：每一步的新測試都要在 master 上失敗，在這一步的 PR 上通過。測試檔放在 repo 根目錄，命名 `test_role_memory_<主題>.py`。
- **brain.db 寫入失敗**不能讓工作流程失敗：寫 warning 後繼續（沿用 `brain._warn`）。
- **lint**：新增的 `except Exception` 要加 `# noqa: BLE001` 和原因；拿掉某個檔案最後一個 `brain.` 呼叫時，要一起拿掉 `import brain`，否則 ruff 會報 F401。
- **文件**：使用者看得到的行為有變動時，更新 `README.md` 和四個翻譯（`README_zh-TW.md`、`README_ja.md`、`README_ru.md`、`README_zh-CN.md`），並執行 `python verify_alignment.py`。
- **mock**：測試裡 patch `orchestrator.roles.<role>.brain.remember` 的地方（`conftest.py:149`、`conftest.py:180`，以及下面各步列出的測試檔），在該角色拿掉 `brain` import 的那一步，要改成 patch 新的事件函式，或直接刪掉那行 patch。

### 步驟 1：brain.db 第 2 版資料表與事件寫入

- **前置**：無。
- **`orchestrator/core/brain.py`**：
  - `_connect` 設定 `PRAGMA busy_timeout = 5000`。
  - 新增 `_migrate(conn)`：`PRAGMA user_version` 小於 2 時，建立「資料」一節的五個一般表（`role_memories`、`memory_events`、`memory_injections`、`attempts`、`pending_retrospectives`），再把 `user_version` 設成 2。舊的 `memories` 表不動。
  - FTS 表 `role_memories_fts` 在獨立的 try 裡建立；`sqlite3.OperationalError`（trigram 不支援）時跳過，不影響其他表。新增 `trigram_available(orchestrator) -> bool`，查 `sqlite_master` 有沒有這個表。
  - 新增 `write(orchestrator, sql, params) -> int | None`（回傳 `lastrowid`）和 `read(orchestrator, sql, params) -> list[tuple]`。兩者都開獨立連線、短交易；`sqlite3.Error` 時呼叫 `_warn`，`write` 回傳 None，`read` 回傳空清單。
  - `remember`、`recall`、`prune` 不變。
- **`orchestrator/core/role_memory.py`**（新增）：
  - `FAMILIES`；`family_of(role) -> str | None`：`developer_*` 回傳 `developer`，`qa_*` 回傳 `qa`，`assistant`、`router` 和 `memory_retro_*` 回傳 None，其他角色回傳角色本身。
  - `record_event(orchestrator, family, event_type, *, key="", files=(), detail="") -> int | None`：從 `orchestrator.ai_dir`、`state["run_id"]`、`state.get("run_attempt", 1)` 取得歸屬，`detail` 截成 500 字元，寫入 `memory_events`，回傳 `seq`。沒有 `run_id` 時不寫，回傳 None。
- **測試** `test_role_memory_storage.py`：
  - 已有 `memories` 資料的舊 brain.db 升級後，`user_version` 是 2，`brain search` 仍找得到舊資料。
  - `record_event` 連續寫入，`seq` 遞增；沒有 `run_id` 時不寫入。
  - 建立 FTS 表失敗時（monkeypatch 讓 trigram 的 CREATE 丟 `sqlite3.OperationalError`），其他表照常建立，`trigram_available` 是 False。
  - 資料庫路徑不能寫入時，`record_event` 寫 warning 並回傳 None，不丟例外。

### 步驟 2：記錄每次嘗試的次數與結局

- **前置**：步驟 1。
- **`orchestrator/main.py`**：
  - `new_run_state`（main.py:931）加上 `"run_attempt": 1`。
  - `clear_run_state`（main.py:94，baseline 53）：
    - 新增必填的 keyword 參數 `reason`（`"reject"` 或 `"reset"`）。
    - 把 main.py:112-146（重設各個欄位）搬到新函式 `_reset_run_fields(orchestrator)`，原處改成一行呼叫。
    - 在 worktree 檢查（main.py:103-109）之後、`clear_pause_request()` 之前，呼叫 `role_memory.record_outcome(orchestrator, orchestrator.state, reason)`；`reason == "reject"` 時接著把 `state["run_attempt"]` 加 1。worktree 清理失敗時直接丟例外，不會記錄結局。
  - 直接呼叫 `clear_run_state` 的既有測試一律補 `reason="reset"`：`test_delivered_backend_persists.py:90`、`test_existing_changes_acceptance.py:299`、`test_orchestrator.py:6092,8688`、`test_pause_request_reset.py:22,36,83,272,277`、`test_plan_escalation_reset.py:29,100,120,145`、`test_qa_evidence.py:206`、`test_reliability.py:116`、`test_reset_worktree.py:66,121,142,263,508,534,545,678,686,690`；`test_gui.py:1075` 的 `assert_called_once_with` 期望參數加上 `reason="reset"`。
  - 三個呼叫者傳入 reason：`_cmd_reject`（main.py:1251）`"reject"`；`_cmd_reset`（main.py:1268）`"reset"`；`GuiService.reset`（gui.py:618）`"reject" if keep_request else "reset"`。
  - `archive_previous_run`（main.py:149，baseline 128）：
    - 把 main.py:236-276（封存檔案的 try 區塊）搬到新函式 `_archive_run_files(orchestrator, existing) -> bool`，原處改成 `return _archive_run_files(orchestrator, existing)`；main.py:215-235 留在原處。整段 215-276 有 62 行，整段搬會超過 50 行。
    - 在 worktree 檢查通過（main.py:213）之後、封存之前，呼叫 `role_memory.record_outcome(orchestrator, previous_state, "start")`。不要放在 main.py:171-172 的提早 return 之前（那種情況沒有結局），也不要放在封存的 try 裡（例外會被誤報成封存失敗）。
- **`orchestrator/core/role_memory.py`**：
  - `derive_outcome(state, reason) -> str`：
    - `workflow_mode == "research"`：`research`。
    - 狀態是 FAILED：`failed`。
    - `reason == "start"`：`delivery.delivered` 為真時 `completed`，否則 `abandoned`。
    - `reason == "reject"`：`rejected`。
    - `reason == "reset"`：`abandoned`。
  - `record_outcome(orchestrator, state, reason)`：沒有 `run_id` 時不記錄。用 `INSERT OR IGNORE` 寫入 `attempts`，鍵是（`ai_dir`、`run_id`、`state.get("run_attempt", 1)`），所以重複呼叫只記一次。`decision_ids` 先寫空清單、`learned_enabled` 先寫 0，步驟 8 與步驟 11 再填入。
- **測試** `test_role_memory_outcomes.py`：
  - CLI `reject`：記錄 `rejected`，`run_attempt` 變成 2，`run_id` 不變。
  - 狀態是 FAILED 時 `reject`：記錄 `failed`。
  - `reset`：記錄 `abandoned`；連續兩次 `reset` 只有一筆。
  - GUI `reset(keep_request=True)`：記錄 `failed`，`run_attempt` 加 1。
  - 已交付的 run 之後 `start`：上一次記錄 `completed`。
  - research run 之後 `start`：記錄 `research`。
  - worktree 清理失敗：不記錄，`run_attempt` 不變。
  - brain.db 寫入失敗：指令照常成功，有 warning。
  - 舊的 `state.json` 沒有 `run_attempt`：視為 1。

### 步驟 3：QA 用 JUnit XML 記錄失敗的測試

- **前置**：步驟 2。
- **`orchestrator/core/junit_report.py`**（新增）：
  - `pytest_env(worktree, test_command, environ) -> dict | None`：`test_command` 不含 `pytest`，或「觸發鍵」一節列出的任一處已經有 `junitxml`、`--junit-xml` 時，回傳 None。否則回傳 `{"PYTEST_ADDOPTS": <原值> + " --junitxml=<絕對路徑> -o junit_family=xunit1"}`，XML 路徑是 `ai_dir/junit.xml`。
  - `failed_node_ids(xml_path) -> list[str] | None`：檔案不存在或無法解析時回傳 None。有 `<failure>` 或 `<error>` 的 testcase，依「觸發鍵」一節的規則組成 node ID。
- **`orchestrator/core/state.py`**：
  - `run_command`（state.py:1764，47 行，不在 baseline）新增 `env: dict | None = None`，傳給 `subprocess.run` 時用 `{**os.environ, **env}`。改完 49 行。
  - `_run_command_with_progress`（state.py:1812，baseline 83）新增 `env=None`，state.py:1834 改成 `env={**os.environ, "PYTHONUNBUFFERED": "1", **(env or {})}`。行數不變。
- **`orchestrator/roles/qa.py`**：
  - 把 `step_testing` 裡 qa.py:351-367（決定測試指令並執行）搬到新的模組函式 `_run_test_command(orchestrator, before) -> tuple[str, int, str]`。新函式另外做四件事：
    - 跑測試前刪掉舊的 `junit.xml`。
    - 用 `pytest_env` 取得 env，有附加參數時寫進 log，並把說明行接在回傳的 `output` 前面，讓 qa.py:369-370 寫 `test_results.txt` 時一起寫出（那裡用 `"w"` 重寫檔案，另外寫會被蓋掉）。
    - 呼叫 `run_command(..., env=env)`。
    - 解析 XML：先呼叫 `qa_environment_dependency(output)`（qa.py:57），為真時不記 `test_failed`，記 `junit_status`（`detail` 是 environment）。否則拿到結果時，每個失敗的 node ID 記一筆 `test_failed` 事件（家族 developer，`files` 是測試檔），再記一筆 `junit_status`（`detail` 是 ok）；拿不到時記 `junit_status`（`detail` 是 missing）。只有 `detail` 是 ok 的 `junit_status` 算「測試有執行」。
  - 拿掉 qa.py:681-685 的 `brain.remember`，以及 qa.py:8 import 裡的 `brain`。
- **mock 要改的測試檔**：`test_acceptance_roles.py:140-145` 的 `run_command.assert_called_once_with(...)` 加上 `env=ANY`；`conftest.py:149`、`test_developer_escalation_scoring.py:213`、`test_run_command_encoding.py:336`、`test_qa_untracked_evidence.py:65,197,352`、`test_rd_penalty_delivered_backend.py:102,163`。
- **測試** `test_role_memory_junit.py`：
  - `pytest_env`：
    - `pytest -q && ruff check .` 會附加參數。
    - 原本的 `PYTEST_ADDOPTS` 保留在前面。
    - `pyproject.toml` 已設定 `junitxml` 時回傳 None。
    - `npm test` 回傳 None。
  - `failed_node_ids`：xunit1 的 XML，類別內的參數化測試組成 `tests/test_api.py::TestX::test_timeout[1]`；檔案不存在回傳 None。
  - QA 跑一次失敗的 pytest：記錄 `test_failed`，key 是 node ID。
  - 環境依賴問題：不記錄 `test_failed`。

### 步驟 4：Developer 失敗記成錯誤簽章事件

- **前置**：步驟 3。
- **`orchestrator/core/state.py`**：新增 `developer_error_key(text) -> str`（規則見「觸發鍵」）。`developer_error_signature`（state.py:59）改成對它的結果取 sha256。
- **`orchestrator/roles/developer.py`**：`retry_task_or_pause`（developer.py:1154，baseline 51）：刪掉 developer.py:1182-1186 的 `brain.remember`，在 developer.py:1166（簽章計數）之後、`if signatures[signature] >= 3` 之前加一行 `role_memory.record_task_error(self.orchestrator, task, error)`。放在提早 return 之前，第三次重複的錯誤才會被記錄。函式淨少 4 行。
- **`orchestrator/core/role_memory.py`**：`record_task_error(orchestrator, task, error)`：文字以 `All configured routes failed` 開頭時不記錄；否則記一筆 `dev_error`，key 是 `developer_error_key(error)`，`files` 是 `task["target_files"]`。
- `developer.py` 這時還有 developer.py:1545 的 `brain.inject_prompt`，所以 `import brain` 留到步驟 8 才拿掉。
- **mock 要改的測試檔**：`conftest.py:180`、`test_developer_escalation_scoring.py:282`、`test_vendor_quota_probe_cleanup_edges.py:194`、`test_model_discovery.py:565`、`test_replan_resets_plan_revisions_edges.py:330`。
- **測試** `test_role_memory_dev_errors.py`：
  - 只差數字、路徑或引號內容的兩段錯誤，`developer_error_key` 相同，`developer_error_signature` 也相同。
  - 模型呼叫失敗（`All configured routes failed for developer_senior: ...`）不記錄。
  - 檔案沒有全部寫出時，記錄 `dev_error`，`files` 是任務的 `target_files`。

### 步驟 5：計畫退回、老闆推翻 QA、老闆回饋記成事件

- **前置**：步驟 4。
- **`orchestrator/roles/architect.py`**：`step_reviewing_plan`（architect.py:37，baseline 82）：把 architect.py:100-118（計畫被退回後的處理）搬到新方法 `_handle_plan_rejection(self, review)`，原處改成一行呼叫。新方法要自己 import `log_info`、`log_warning`，第一行記錄 `plan_rejected` 事件（家族 manager）。`step_reviewing_plan` 的 import（architect.py:42）拿掉不再使用的 `log_warning`，否則 ruff 報 F401。
- **`orchestrator/main.py`**：`apply_review_decision`（main.py:425，baseline 82）：
  - 把 main.py:464-478（程式修訂的 else 分支）搬到 `_queue_human_review_revision(orchestrator, reset_revisions)`。
  - 把 main.py:480-488（QA 誤判扣分）搬到 `_penalize_dissenting_qa(orchestrator)`，並在裡面記錄 `verdict_overridden`（家族 qa）。
  - 在 main.py:455 的 Architect/Manager revise 分支內，記錄 `plan_revised_by_owner`（家族 manager）。
  - 這些事件都必須在 main.py:494 把 `human_review_source` 清掉之前記錄。
- **`orchestrator/core/acceptance.py`**：`update_plan_feedback`（acceptance.py:297）和 `revise`（acceptance.py:311）在寫入理由後，各記一筆 `owner_feedback`（家族 manager，`detail` 是理由原文）。
- **`orchestrator/roles/manager.py`**：拿掉 manager.py:416-420 和 manager.py:632-636 的兩個 `brain.remember("meeting", ...)`，以及 manager.py:9 import 裡的 `brain`。會議紀錄本來就寫在 `meeting_memory.md`。mock 要改：`test_delivery_report_evidence.py:67,122`、`test_gui.py:623,2917`。
- **`orchestrator/core/brain.py`**：`remember` 的 docstring 改成現況：只有舊的 `memories` 表使用，程式已經沒有呼叫者。
- **測試** `test_role_memory_events.py`：
  - Architect 退回計畫：記錄 `plan_rejected`。
  - 老闆對 Architect 暫停的計畫 revise：記錄 `plan_revised_by_owner` 和 `owner_feedback`。
  - 老闆對 QA 暫停 pass：記錄 `verdict_overridden`。
  - `deliver --revise`：記錄 `owner_feedback`。

### 步驟 6：記憶報告與 `brain report`

- **前置**：步驟 5。
- **`orchestrator/core/role_memory.py`**：新增 `completed_attempts(orchestrator)`（不含 research）和 `learned_enabled(orchestrator)`（滿 20 次，或 `role_memory_baseline_override`）。
- **`orchestrator/core/memory_report.py`**（新增）：
  - 依「指標」一節計算三個指標、重複觸發鍵和長期失敗。
  - `write_report(orchestrator)` 寫 `ai_dir/memory_report.md`。
  - `record_outcome` 寫入結局後呼叫 `write_report`。
  - 各後端的呼叫次數從 `llm_usage.jsonl` 統計（沿用 `telemetry` 的讀檔函式）。
- **指標 2 的任務占比**：`record_outcome` 記錄結局時從 state 的 `tasks` 計算，寫入 `attempts` 的 `first_pass_tasks`、`counted_tasks`（步驟 1 已建立這兩個欄位）。
- **`orchestrator/core/state.py`**：`_preserved_run_files`（state.py:324-346）也保留 `memory_report.md`。開始新 run 時 `archive_previous_run` 先寫報告，接著 `clear_run_artifacts`（main.py:989、gui.py:488）會刪掉 `ai_dir` 裡沒被保留的檔案。
- **`orchestrator/gui.py`**：`_reports()`（gui.py:254）加上 `"memory": <ai_dir>/memory_report.md`。
- **`orchestrator/main.py`**：
  - `_build_parser`（main.py:705，baseline 214）：把 main.py:904-916 的 brain 子指令搬到 `_add_brain_parsers(subparsers)`，用一張表定義子指令，新增 `report`。
  - `_cmd_brain`（main.py:1416）改成查表分派到 `orchestrator/brain_cli.py` 的處理函式；`search`、`prune` 的行為不變。
  - `main()` main.py:1500 的 `brain prune` 判斷改成 `sys.argv[2] in _LOCKED_BRAIN_SUBCOMMANDS`，目前只有 `{"prune"}`。之後每一步新增會寫入的子指令時，一併加進這個集合。
- **`orchestrator/brain_cli.py`**（新增）：`search`、`prune`、`report` 的處理函式。
- **README**：brain 指令表加上 `report`；說明 `memory_report.md`。
- **測試** `test_role_memory_report.py`：
  - 三次嘗試裡有同一個 key 失敗兩次：指標 1 算出 1。
  - 至少失敗 3 次、而且每次都失敗的 key 列在「長期失敗」，不算進指標 1。
  - `FIX-QA` 開頭的任務不算進指標 2。
  - 兩次老闆回饋只差標點：指標 3 算出 1。
  - 基準進度顯示 `n/20`，research 不算進去。
  - GUI `/api/status` 的報告區有 `memory`。
  - 開始新 run 後，`memory_report.md` 仍在。

### 步驟 7：`brain list`、`brain show`

- **前置**：步驟 6。
- **`orchestrator/brain_cli.py`**：
  - `brain list [--role] [--kind] [--status] [--all]`：一行一條（id、家族、種類、狀態、計數、內容前 80 字元）；預設不顯示 `retired`。
  - `brain show <id>`：出處、`source_events` 對應的事件、每次判定（從 `memory_injections` 和 `memory_events` 推算）、淘汰原因。id 不存在時回傳 1。
- **`orchestrator/main.py`**：`_add_brain_parsers` 的表加上兩列。
- **README**：brain 指令表加上 `list`、`show`。
- **測試** `test_role_memory_cli.py`：
  - `brain list` 預設不顯示 `retired`，加 `--all` 時顯示。
  - `--role qa` 只列 qa 家族。
  - `brain show` 不存在的 id 回傳 1。

### 步驟 8：老闆決定：寫入，並注入所有後端

- **前置**：步驟 7。
- **`orchestrator/core/memory_inject.py`**（新增）：
  - `MEMORY_CHAR_BUDGET = {"ollama": 2000, "codex": 6000, "agy": 6000}`。
  - `family_budget(config, family)`：該家族所有角色的 `role_model_routes` 中，後端額度的最小值。
  - `decisions_for(orchestrator, family)`、`render_block(decisions, lessons, expertise)`：區塊格式和跳脫規則見「注入」。
  - `system_prompt_for(orchestrator, role, system_prompt)`：先做 `inject_ponytail_prompt`，再附加區塊。`role_memory_enabled` 是 false，或 `family_of(role)` 是 None 時，不附加。這一步只附加決定。
- **`orchestrator/core/state.py`**：`call_agent` 的 state.py:2671-2673 三行改成一行 `system_prompt = system_prompt_for(self, role, system_prompt)`。`inject_ponytail_prompt` 的 import 移到 `memory_inject.py`。
- **`orchestrator/roles/developer.py`**：拿掉 developer.py:1544-1547 只給 ollama 用的 `brain.inject_prompt`，以及 `import brain`。mock 要改：`test_delivered_backend_persists.py:134`、`test_developer_score_delivered_backend.py:16`、`test_rd_penalty_delivered_backend.py:274`。
- **`orchestrator/core/brain.py`**：
  - 刪除 `inject_prompt` 和 `MAX_INJECT_CHARS`，以及只測試 `inject_prompt` 的 `test_orchestrator.py::test_brain_inject_prompt_survives_quotes_in_task_description`（函式已刪除，老闆核准刪除這個測試；同一段引號跳脫由 `test_brain_recall_query_of_only_quotes_returns_empty` 繼續涵蓋）。`test_orchestrator.py:6868-6899` 斷言 ollama 的 prompt 含 `[COMPANY_MEMORY]`，斷言改成 `not in`（行為改了，不是刪測試）。`test_orchestrator.py:9650` 的 `monkeypatch.setattr(brain, "inject_prompt", ...)` 刪掉那一行。
  - 檔頭與 `remember` 的說明改成：模型輸出會經過守門寫入 `role_memories`。
- **`orchestrator/brain_cli.py`**：
  - `brain remember --role <家族|all> [--kind decision|expertise] "<原文>"`：用量是 `len(render_block(該家族與 all 的全部決定加上這一條, [], []))`。超過 `family_budget` 時，印出目前用量和上限並回傳 1，不寫入。`--role all` 時對每個家族都檢查，任一家族超過就拒絕。`--role` 只接受「老闆介面」一節列出的值。
  - `brain remember --replace <id> "<原文>"`：重新檢查額度。
  - `brain forget <id>`：決定直接刪除。
  - 把 `remember`、`forget` 加進 `_LOCKED_BRAIN_SUBCOMMANDS`。
- **`orchestrator/main.py`**：
  - `_build_parser` 在步驟 6 `--update` 後的 baseline 是 202，直接加會超過。先把 main.py:798-826（`review` 子指令的 parser）搬到 `_add_review_parser(subparsers)`，`--remember` 加在新函式裡。
  - argparse 本身不能表達「A 需要 B」：在 `_run_cli` 的 `parse_args` 之後加 `if getattr(args, "remember", False) and args.reason is None: parser.error("--remember requires --reason")`。
  - 處理順序：先檢查額度，不足就回傳 1、計畫不變；再 `apply_review_decision`；成功後才寫入 manager 家族的決定。
- **`orchestrator/core/role_memory.py`**：`record_outcome` 寫入當時生效的 `decision_ids`。
- **README**：
  - `README.md:221-222` 改成現況：記憶會送到外包後端；模型輸出經守門後寫入。
  - review 指令表加上 `--remember`；brain 指令表加上 `remember`、`forget`。
  - 四個翻譯同步。
- **測試** `test_role_memory_decisions.py`：
  - codex 角色的呼叫，system prompt 含決定原文，路由與模型不變。
  - `role_memory_enabled=false` 時不含決定原文。
  - 超過額度的決定被拒絕，資料庫沒有新資料。
  - `review revise --remember` 沒有 `--reason` 時失敗。
  - `review revise --remember` 額度不足時，計畫不變。
  - 決定裡的 `[FILE_START:` 被換成全形括號。
  - ollama Developer 的 prompt 不再有 `[COMPANY_MEMORY]`。

### 步驟 9：訓練資料 `brain-training.db`

- **前置**：步驟 8。
- **`orchestrator/core/training_log.py`**（新增）：
  - `record_call(orchestrator, *, role, backend, model, system_prompt, prompt, output, ok)`：依「資料」一節寫入 `calls` 和 `blobs`，再清掉最近 `TRAINING_KEEP_RUNS = 20` 個 `run_id` 以外的資料和沒被引用的 blobs。
  - 寫入失敗只寫 warning。
- **`orchestrator/core/state.py`**：`_call_with_usage`（state.py:2116，baseline 60）：
  - 把兩處幾乎一樣的 `record_call`（state.py:2143-2158 失敗、state.py:2160-2174 成功）和重複的 model 運算式，合併到新方法 `_record_usage(...)`。
  - `_record_usage` 同時呼叫 `telemetry.record_call` 和 `training_log.record_call`。
  - 步驟 13 若已合併，model 運算式改用它新增的 `_actual_model`，不要再寫一份。
  - state.py:2141-2142 的 `LocalResourceBusy` 提早 raise 不記錄，維持原狀。
  - `_orchestrator_owned`（state.py:828）：排除 `brain-training.db` 和它的 `-journal`、`-wal`、`-shm`。兩個資料庫在同一個資料夾。
- **`orchestrator/core/telemetry.py`**：telemetry.py:236 改成「Prompt/output content is stored only in the local brain-training.db.」。
- **`docs/litellm-telemetry.md`**：第 91、109 行和欄位表同步修改。
- **README**：說明 `brain-training.db` 的內容、保留上限，並建議把 `brain.db*`、`brain-training.db*` 寫進專案的 `.gitignore`。
- **測試** `test_role_memory_training.py`：
  - 成功和失敗的呼叫各寫一筆，model 是實際回答的 model。
  - 相同的 prompt 只有一筆 blob。
  - 第 21 個 run 寫入後，最舊 run 的資料和孤立的 blobs 被刪除。
  - 交付時不包含 `brain-training.db`。

### 步驟 10：檢討，產生提醒與專業經驗

- **前置**：步驟 9。
- **`orchestrator/core/config.py`**：預設 `role_model_routes` 新增 `memory_retro_developer`、`memory_retro_qa`、`memory_retro_manager`、`memory_retro_architect`、`memory_retro_reviewer`。每個角色只有一條路由，照抄「檢討」一節指定的領頭角色的第一條。
- **`orchestrator/core/role_memory.py`**：
  - `record_outcome` 寫入結局後，依「檢討」一節的觸發條件排入 `pending_retrospectives`。
  - `learned_enabled` 為假時不排入。
- **`orchestrator/core/memory_retro.py`**（新增）：
  - `drain(orchestrator)`：依「檢討」一節的條件、順序、次數上限處理佇列。
  - 呼叫用 `call_role_model_routes(f"memory_retro_{family}", ...)`，解析用 `extract_json_response`。
  - `guard(family, items, trigger_text, existing)`：實作「檢討」一節的守門規則，回傳要寫入的記憶。
  - 寫入 `role_memories` 時同步 FTS 表。
- **`orchestrator/core/state.py`**：`run_to_end`（state.py:3407，剛好 50 行）：
  - 把 state.py:3446-3456（COMPLETED 收尾）搬到 `_finish_completed(self)`。
  - 在 `_require_known_state()` 之後呼叫 `memory_retro.drain_if_due(self)`，觸發條件見「檢討」。
- **`orchestrator/brain_cli.py`**：
  - 新增 `brain approve <id>`：`pending_approval` 改成 `trial`。
  - 加進 `_LOCKED_BRAIN_SUBCOMMANDS`。
- **報告**：加入待核准的記憶、佇列長度、被丟棄的檢討。
- **測試** `test_role_memory_retro.py`：
  - 同一個 node ID 在兩次嘗試都失敗：排入 developer 家族的檢討；下一次 `run_to_end` 時產生一條 `trial` 提醒，觸發檔案是測試檔。
  - 同一次嘗試從暫停恢復，不再處理佇列。
  - 後端不能用：不呼叫、不計次。
  - 呼叫失敗 3 次後丟棄，並寫進報告。
  - 守門：
    - 含 `System Instructions` 的內容被丟棄。
    - `decision` 被拒絕。
    - 超過 300 字元被拒絕。
    - 和既有記憶 Jaccard ≥ 0.6 的被丟棄。
  - QA 家族的記憶是 `pending_approval`；`brain approve` 之後是 `trial`。
  - 基準未滿時不排入。

### 步驟 11：學到的記憶：注入、計分、轉正與淘汰

- **前置**：步驟 10。
- **`orchestrator/core/memory_inject.py`**：
  - `system_prompt_for` 在 `learned_enabled` 為真時，依「注入」一節加入提醒和專業經驗，並依額度裁減，丟掉的項目寫 warning 和報告。
  - 每條注入的記憶寫入 `memory_injections`，`first_seq` 是當下 `memory_events` 的最大 `seq`。
  - trigram 不可用時，專業經驗改用 `LIKE`。
- **`orchestrator/core/role_memory.py`**：
  - `record_outcome` 依「計分與轉正淘汰」一節判定本次嘗試注入過的記憶，更新計數，處理轉正和淘汰。
  - `attempts.learned_enabled` 寫入當時的值。
  - 排入檢討時，跳過已被淘汰紀錄封鎖的 key。
- **`orchestrator/brain_cli.py`**：
  - `brain forget` 對學到的記憶改成標記 `retired`（`retired_reason = owner`）。
  - 新增 `brain restore <id>`，加進 `_LOCKED_BRAIN_SUBCOMMANDS`。
  - `brain list --enforceable` 列出升級候選。
- **README**：brain 指令表加上 `approve`、`restore`；說明基準與學到的記憶。
- **測試** `test_role_memory_learning.py`：
  - 基準未滿時不注入提醒；`role_memory_baseline_override` 為真時注入。
  - 任務的 `target_files` 碰到觸發檔案時注入；沒碰到、本次嘗試也沒失敗過時不注入。
  - 注入之後測試通過：記一次「有幫助」。
  - 注入之後測試沒執行：不判定。
  - 注入之前發生的失敗不算「沒幫助」。
  - 注入 3 次、有幫助比沒幫助多 2 次：轉正。
  - 注入 6 次仍未轉正：淘汰，原因 `expired`。
  - 被淘汰的 key 不再排入檢討；`brain restore` 之後解除封鎖。
  - ollama 額度放不下時：先丟專業經驗，決定保留。

### 步驟 12：`brain enforce`，把提醒升級成測試或 lint 規則

- **前置**：步驟 11。
- **`orchestrator/main.py`**：
  - 從 `_cmd_start`（main.py:967，baseline 63）抽出 `start_request(orchestrator, text, *, image_paths=(), research=False) -> bool`，內容是 main.py:986-996 加上 main.py:1014-1026；圖片檢查留在 `_cmd_start`。
  - 從 `archive_previous_run` 抽出 main.py:163-170 和 main.py:173-178 成 `_start_blocker(orchestrator, previous_state) -> str | None`。main.py:171-172（PLANNING 且沒有 request 時 `return True`，沒有東西要封存）不是阻擋條件，留在 `archive_previous_run` 原處，順序不變；`can_start_request` 也把這種狀態視為可以開始。
  - 新增 `can_start_request(orchestrator) -> str | None`：直接讀 `state.json`，不呼叫 `load_config_and_state`，因為它可能寫檔。檢查 main.py:976-985 和 `_start_blocker` 的條件，回傳不能開始的原因。
- **`orchestrator/brain_cli.py`**：
  - `brain enforce <id>`：只接受已轉正、有觸發鍵的提醒。
  - `_cmd_brain` 在 main.py:1418 `load_config_and_state()` 之前就把 `enforce` 分派出去，因為那個函式可能改寫 `state.json`（state.py:538-543）。`enforce` 直接讀 `config.json` 取得 brain_db 路徑。
  - `can_start_request` 回傳原因時，印出需求文字和原因，回傳 1，不改任何狀態。
  - 可以開始時才呼叫 `load_config_and_state()` 和 `start_request`。
  - 需求文字是「加入能防止〈提醒內容〉的測試或 lint 規則」。
  - 加進 `_LOCKED_BRAIN_SUBCOMMANDS`。
- **README**：brain 指令表加上 `enforce`。
- **測試** `test_role_memory_enforce.py`：
  - 有進行中的 run 時，印出需求文字並回傳 1，`state.json` 不變。
  - 沒有 run 時，建立新的 PLANNING state，`request.md` 是需求文字。
  - 試用中的提醒被拒絕。
  - `start` 的既有行為不變（既有測試全部通過）。

### 步驟 13：每個任務的結果紀錄（`task_result`）

- **前置**：步驟 2（用到 `record_outcome`）。這一步可以排在步驟 2 之後的任何位置；越早合併，員工升遷報告（設計中，`docs/designs/staff-promotion.md`）越早有樣本。
- **目的**：記下「哪個任務先由哪一級、哪個後端與模型負責，最後由誰交付，結果如何」。角色記憶的 `attempts` 一次嘗試只有一列，`delivered_backends` 每個角色只留最後一筆，`llm_usage.jsonl` 沒有任務，都回答不了這個問題。
- **`orchestrator/core/state.py`**：
  - 新增 `_actual_model(self, backend, model) -> str`：內容是 state.py:2147-2151 與 state.py:2164-2168 重複的 model 運算式；兩處 `record_call` 改用它。`_call_with_usage`（baseline 60）因此變短，下一行的改動不會讓它變長。
  - `_record_delivery`（state.py:2183）新增參數 `model`；state.py:2175 的呼叫傳入 `self._actual_model(backend, model)`。ollama 路由傳進來的 `model` 若是 `auto` 而不是實際模型名稱，要改傳實際解析出的模型。
  - `_record_delivery` 在 `role` 以 `developer_` 開頭、而且 `state["active_task_id"]` 有值時，另外寫入 `state.setdefault("task_deliveries", {})[task_id] = [run_id, role, backend, model]`。同一個任務重試時以最後一次成功的呼叫為準。
  - **第一條路由（`first_route`）**：記下每個任務第一次排定的路由，失敗、被轉上級、被救火也都算在它身上。
    - 在 `call_role_model_routes`（baseline 405）裡，把 state.py:2367-2371（`contract_failures = (...)` 五行）搬到新方法 `_start_task_routes(self, task_id, role, effective_routes) -> dict`，原處改成一行呼叫，函式淨少 4 行。
    - `_start_task_routes` 先照原本的邏輯回傳 `contract_failures`。另外在 `task_id` 有值、`role` 以 `developer_` 開頭、`effective_routes` 不是空的時候，寫入 `state.setdefault("task_first_routes", {})[task_id] = [run_id, role, backend, model, time.time()]`，`backend`、`model` 取 `effective_routes[0]`。
    - 只在這個任務還沒有紀錄、或紀錄的 `run_id` 跟目前不同時寫入。同一次 run 裡之後的呼叫（重試、被轉上級、被救火）都不覆寫。
    - 這時 router 的排序和救火覆寫都已套用，ollama 的模型也已經是具體名稱。額度冷卻的路由要到後面的迴圈才被跳過，所以 agy 額度用完時，`first_route` 仍是 agy。
- **`orchestrator/roles/developer.py`**：拆分任務時（developer.py:1320）讓子任務繼承母任務紀錄的那個 tuple 加上 `"task_first_routes"`。
- **`orchestrator/main.py`**：`RESET_DROPPED_STATE_KEYS`（main.py:85）加上 `task_deliveries`、`task_first_routes`，跟 `delivered_backends` 一起在重設時清掉。結局在重設之前記錄，所以不受影響。
- **`orchestrator/core/role_memory.py`**：`record_outcome` 寫入結局後，對 `state["tasks"]` 裡每個在 `task_first_routes` 有紀錄、而且 `run_id` 相符的任務記一筆 `task_result` 事件（家族 developer，`key` 是任務 id，`files` 是 `target_files`）。沒有完成的任務也要記，失敗才會留在分母裡。`detail` 是 JSON：
  - `status`：任務的 `status`。
  - `planned_level`：任務的 `rd_level`。
  - `complexity`：任務的 `complexity`（`routine`、`moderate`、`complex`）。
  - `first_route`：`task_first_routes` 的紀錄，去掉 `run_id`，即 `[role, backend, model, time]`。
  - `role`、`backend`、`model`：`task_deliveries` 的紀錄（`run_id` 不符時為 null）。
  - `escalated`：任務出現在 `task_developer_promotions`。
  - `firefighted`：任務出現在 `task_backend_overrides`（`maybe_hire_vendor` 換給外包）。
  - `revisions`：`task["revisions"]`。
  - `fix_task`：任務 id 以 `FIX-QA`、`FIX-REV`、`HUMAN-REVIEW` 開頭。
  - QA 與 Reviewer 的結果是整次嘗試的，從同一次嘗試的事件和結局讀，不重複存在每一列。
  - `detail` 的 JSON 要放得進 500 字元的上限：`first_route` 的時間取到秒，`model` 名稱超過 80 字元時截斷。
- **測試** `test_role_memory_task_results.py`：
  - 一個由 `developer_junior` 經 ollama 完成、一次就過的任務：結局記錄後有一筆 `task_result`，`backend` 是 ollama，`model` 是實際模型名稱，`revisions` 是 0。
  - 被 `maybe_hire_vendor` 換給 agy 的任務：`firefighted` 為真，`backend` 是 agy。
  - 被 escalate 到 middle 的任務：`escalated` 為真，`role` 是 `developer_middle`。
  - `reset` 之後 `task_deliveries` 被清掉，但結局與 `task_result` 已經記下。
  - 上一個 run 的 `task_deliveries`（`run_id` 不同）不會被算進這一次。
  - `first_route`：
    - 由 junior 經 ollama 開始、被 escalate 到 middle 的任務：`first_route` 的角色仍是 `developer_junior`，`role` 是 `developer_middle`。
    - 先走 ollama、再被 `maybe_hire_vendor` 換給 agy 的任務：`first_route` 的後端是 ollama。
    - router 把 ollama 排在 agy 前面時：`first_route` 的後端是 ollama。
    - agy 在額度冷卻中被跳過、由 ollama 完成時：`first_route` 的後端是 agy。
    - 拆分出來的子任務繼承母任務的 `first_route`。
    - 上一個 run 留下、`run_id` 不同的紀錄會被這次覆寫。
  - 沒有完成的任務也有一筆 `task_result`，`status` 不是 `completed`。
  - `detail` 有 `complexity`。
  - `call_role_model_routes` 沒有變長（ratchet 通過）。

### Verification

- 每一步：`ruff check .`、`python -m pytest -q -p no:cacheprovider`、`python verify_alignment.py`（CI 的三個檢查）都通過；ratchet 沒有變長的函式。
- 步驟 2 之後：在一個測試專案跑 `start`、`reject`、`reset`，用 `sqlite3 brain.db "select * from attempts"` 確認結局和嘗試次數。
- 步驟 8 之後：`brain remember --role reviewer "…"`，跑一次 run，在 `llm_usage.jsonl` 確認 Reviewer 的路由沒有改變，並在 `brain-training.db`（步驟 9 之後）確認 system prompt 含這句原文。
- 步驟 11 之後：設定 `role_memory_baseline_override=true`，故意讓同一個測試在兩次嘗試失敗，確認產生提醒、下一次注入、判定寫進報告。

### Rollout & Rollback

- 依序合併；每一步都可以單獨 revert，從最新的一步開始。
- `brain.db` 的 `user_version` 只往上升，舊版程式只讀 `memories` 表，不受新表影響。
- 步驟 8 之後要關閉注入，設定 `role_memory_enabled=false`；事件和結局照記。
