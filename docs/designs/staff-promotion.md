# 員工升遷（Staff Promotion）v1

- **Author:** adombciha
- **Status:** Accepted（2026-12-12 經 EGM 審查第 5–9 階段；Stage 9 第二輪的發現由步驟 1–3 的 issue 補正）
- **Date:** 2026-12-12

---

## Overview

老闆把 multi-agents 比喻成自己經營的公司：每個角色是一個職位。職位由本機 `ollama` 模型負責時稱為「員工」（免費），由 `agy`（Gemini，每週有額度）負責時稱為「外包」。升遷的單位是「具名的 ollama 模型」：把它從 junior 或 middle 升到上一級職位，讓員工接下原本外包做的工作。

成長的衡量方式：員工接手比例（G1）上升，而且同難度任務的一次就過比例、轉手比例（G2、G6）沒有變差。

v1 只做兩件事：

- **報告**：從每個任務的結果紀錄，算出每個模型在每一級負責了多少任務、通過多少、一次就過多少、轉手多少，列出升遷候選，並附上套用指令。
- **手動套用與復原**：老闆執行一行指令就套用一次升遷，或把它復原。指令會同時改好 `backends`、`role_model_backends`、`role_model_tiers`、`role_model_routes`、`fixed_route_order`，並把升遷紀錄和改之前、改之後的設定存進 `brain.db`。

公司只提案，老闆執行指令就是核准。v1 沒有狀態機，不會自動升遷，也不會自動降職。

本設計使用[角色記憶](./role-memory.md)步驟 13（#144）產生的每個任務結果紀錄（`task_result`）。

## 名詞

| 名詞                        | 意思                                                                                                                                                           |
| --------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 員工、外包                  | 職位目前由 ollama 負責就是員工，由 agy 負責就是外包。判斷依據是 `get_backend(角色)`，班表、救火、Manager 規劃都用它。                                          |
| 等級                        | Developer 的 junior、middle、senior，對應角色 `developer_junior`、`developer_middle`、`developer_senior`。                                                     |
| run、嘗試                   | 一個需求從 `start` 到交付是一個 run；同一個 run 被退回重做時，每一輪是一次嘗試。每次嘗試有一個結局，例如 `completed`、`rejected`（見角色記憶「嘗試與結局」）。 |
| 第一條路由（`first_route`） | 任務在這次 run 第一次排定的（角色、後端、模型、時間）。router 的排序和救火覆寫都已套用；額度冷卻的跳過還沒發生。之後的重試、被轉上級、被救火都不改它。         |
| 通過                        | 任務的 `status` 是 `completed`，而且所屬嘗試的結局是 `completed`。                                                                                             |
| 轉手                        | 最後交付的（角色、後端、模型）跟第一條路由不同。包含被轉上級、被救火、同一次呼叫掉到下一條路由。                                                               |
| 一次就過                    | 通過、`revisions` 是 0，而且沒有轉手。                                                                                                                         |
| 被轉上級                    | 任務失敗後被 `escalate_developer_backend` 轉給上一級 Developer。                                                                                               |
| 救火                        | `maybe_hire_vendor` 把員工做不好的任務改派給外包。                                                                                                             |
| 備援交付                    | 第一條路由不是 ollama，最後卻由 ollama 交付，例如 agy 失敗或額度用完。                                                                                         |
| router                      | 本機的一個小模型。角色有多個後端時，它在每次呼叫前重排後端順序，也在多個 ollama 模型中挑選。                                                                   |
| 照順序走                    | 角色列在 `fixed_route_order` 裡時，router 不重排它的後端順序。                                                                                                 |
| 分支、`ai_dir`              | 每個 git 分支有自己的 `.ai-company-<專案>-<分支>/` 目錄（`ai_dir`），裡面有那個分支的 `config.json`。`brain.db` 在 workspace 根目錄，所有分支共用。            |

## The Problem

### 1. 看不出自己的員工能不能接更多工作

- 沒有任何紀錄能回答「這個任務先由哪一級、哪個模型負責，結果如何」：
  - `llm_usage.jsonl` 沒有任務和等級。
  - `delivered_backends` 每個角色只留最後一筆，而且重設時會被清掉（`RESET_DROPPED_STATE_KEYS`，`main.py:85-91`）。
  - 角色記憶的 `attempts` 一次嘗試只有一列。
- 信任權重（`worker_weights`）不是品質紀錄：
  - 它混了一次就過 +1、QA 失敗 −0.5、被升走 −1.5，以及 Manager 每個 run 最多 ±0.3 的調整。
  - Manager 的考核 prompt 明寫不推論品質（`manager.py:793`）。
  - README:199 說 QA 通過和 Reviewer 核准會加分，但程式裡只有一次就過會加分。
- 角色記憶步驟 13（#144）會補上每個任務的結果紀錄，包含第一條路由、狀態與難度。本設計使用那筆資料，不另建帳本。

### 2. 要讓員工接更高一級的工作，要改的地方分散，容易改漏

一個角色是員工還是外包、用哪個模型，分散在好幾個設定：

- `backends[role]`：`get_backend` 讀它（`backends.py:169-197`）。班表、救火、Manager 規劃都靠它判斷這個角色是員工還是外包。
- `role_model_backends`、`role_model_tiers`、`role_models`：決定用哪個模型。
- `role_model_routes`：呼叫時實際嘗試的順序。

只改其中一個會出問題：

- 只改路由：`get_backend` 還是說它是外包。`maybe_hire_vendor` 在 `get_backend != "ollama"` 時直接返回（`backends.py:1584`），救火不會執行，也不會報錯。
- 用 `set-backend` 改：它會刪掉其他後端的路由（`main.py:1292-1325`），連 agy 備援和救火一起刪掉。

### 3. 就算設定改對了，也不一定照順序走

只要角色設定了多個後端，router 每次呼叫都會重排它的路由順序（`state.py:2345-2363`）。老闆核准「員工排第一」，實際執行的順序可能不同，前後成績就無法歸因到老闆核准的設定。

### 4. 成績比較很容易被誤讀

- 升上去之後接的任務難度分布不同。直接跟自己升遷前的總成績比，會把難度差異誤算成模型差異。
- 比例容易被高估：
  - 以呼叫次數算的話，ollama 的重試和 router 呼叫都會撐高比例。
  - agy 額度用完時，工作會自動落到 ollama。比例上升，但不代表本機模型能接更多工作。
- 只算最後交付者的話，模型自己的失敗會算到接手的人身上，自己的轉手比例看起來接近 0。

### 原則：守規矩

老闆的優先順序是「守規矩勝過快」。v1 的設定變更只在老闆執行指令時發生，而且一次改齊。不會出現 `backends` 是 agy、路由第一順位卻是 ollama 這類不一致的設定；也不會默默蓋掉老闆的手動修改。

## Goals

- **G1 員工接手比例**：
  - 報告顯示最近 1 次和最近 20 次嘗試的員工接手比例：由 ollama 交付、通過、而且不是備援交付的任務數，除以通過的任務數。
  - 只算任務，不算呼叫次數。
  - 備援交付另外列出：算在分母、不算在分子。
- **G2 成績對照**：依「第一條路由的等級 × 具名模型 × 任務難度（`complexity`）」分組，每格列出負責的任務數 n，以及通過、一次就過、轉手的件數與比例。同一種難度才互相比較。
- **G3 升遷候選**：
  - 某個具名 ollama 模型在 junior 或 middle 這一級負責了至少 10 個任務，一次就過比例 ≥ 0.7、轉手比例 ≤ 0.2，而且上一級目前在這個分支不是員工時，報告列為候選。
  - 候選附上這個模型在上一級已經做過的成績（router 先派給它的任務），以及可以直接執行的套用指令。
- **G4 一次改齊的套用指令**：
  - `staff promote <角色> --model <具名模型>`：一次改好 `backends`、`role_model_backends`、`role_model_tiers`、`role_model_routes`（員工排第一，原本的外包路由留在後面當備援），並把這個角色加進 `fixed_route_order`。
  - 改之前與改之後的設定、升遷時間寫進 `brain.db`。
- **G5 復原**：
  - `staff revert <升遷 id>`：把相關設定換回升遷前的樣子，包括升遷前不存在的鍵。
  - 套用之後老闆手動改過這些設定時，拒絕復原並列出差異；老闆確認後可以用 `--force` 直接寫回。
- **G6 試用期報告**：
  - 每個還沒復原的升遷，依難度分組並排三欄：升遷後的成績、這個模型升遷前在原等級的成績、這個職位升遷前（現任者）的成績。
  - 每格都附 n。升遷後某個難度組不滿 10 個任務時，顯示「樣本不足（n/10）」；基準欄沒有任務時，顯示「沒有基準」。
  - 現任者欄只供參考，不當門檻。降不降職由老闆決定，用 G5 的指令執行。

## Non-Goals

- 自動升遷或自動降職、試用合約、停損：等樣本夠了再做。
- 改動 Manager 調權重、外包救火、班表改派這三個既有的自動行為。
- 影子試跑：本機只有 6GB 顯示記憶體。
- 升遷 Reviewer：它是唯一的外部裁判，換成本機就變成本機模型審本機模型。QA 本來就全在本機，也不在範圍內。
- 招募新的本機模型：之後另外設計。
- 跨分支同步：設定在每個分支的 `config.json`，其他分支要各自套用。
- 改動程式預設的路由（本機已移除 codex，2026-12-11）。

## 已決事項

老闆在 2026-12-11 的 brainstorm 與 2026-12-12 的審查中決定：

- **決定權**：公司只提案，老闆執行指令才生效（A1、A4）。既有的自動行為維持現狀（A2）。v1 只做報告加手動套用（A3）。
- **單位**：等級加具名模型，升遷時把模型固定住（A14）。被升遷的角色固定路由順序，其他角色不變（A8）。
- **設定位置**：設定寫 `config.json`，紀錄寫 `brain.db`；只改本機這份設定（A7）。
- **比較方式**：同難度分組比較（A13）。候選設門檻，預設 10 個任務、一次就過 0.7、轉手 0.2，可以在設定改（A12）。
- **品質基準**：主要跟自己升遷前比；另列現任者欄，只呈現、不當門檻（A10，2026-12-12 部分採用）。
- **歸屬**：router 讓任務先走 ollama、由 ollama 完成時，算員工的工作，不算備援交付（2026-12-12）。

## Critical User Journeys (CUJs)

### CUJ 1：看出自己的員工接了多少工作

- **Given**：角色記憶步驟 13 已合併，最近 20 次嘗試共有 60 個通過的 developer 任務。
- **When**：老闆執行 `staff report`，或打開 GUI 報告區的 `staff`。
- **Then**：
  - 報告第一段是員工接手比例：由 ollama 交付、通過、而且不是備援交付的任務數，除以通過的任務數。最近 1 次和最近 20 次各一個數字。
  - 備援交付另列件數。

### CUJ 2：報告提出升遷候選，老闆一行指令套用

- **Given**：
  - `granite4.2:8b` 以 developer_middle 為第一條路由的任務有 12 個，其中一次就過 9 個（75%），轉手 1 個（8%）。
  - 這個分支的 developer_senior 目前是外包（agy）。
  - router 曾讓 3 個 senior 任務先走 `granite4.2:8b`，其中 2 個一次就過。
- **When**：老闆看到候選列（附 middle 的成績和 senior 的 2/3），複製後執行 `staff promote developer_senior --model granite4.2:8b`。
- **Then**：
  - developer_senior 的 `backends`、`role_model_backends` 改成 ollama，`role_model_tiers` 改成 `["granite4.2:8b"]`。
  - 路由改成 `["ollama", "granite4.2:8b"]` 排第一，原本的 agy 路由留在後面當備援。
  - developer_senior 加進 `fixed_route_order`，router 不再重排它。
  - `brain.db` 多一筆升遷紀錄，含改之前與改之後的設定。
  - 指令印出升遷 id 和復原指令。

### CUJ 3：試用期報告與復原

- **Given**：上述升遷之後，developer_senior 以 `granite4.2:8b` 為第一條路由的任務有 14 個：routine 10、moderate 4、complex 0。
- **When**：老闆看 `staff report`。
- **Then**：
  - routine 組三欄並排：升遷後 10 個；`granite4.2:8b` 升遷前在 middle 的 routine；升遷前 senior（agy）的 routine。每格都附 n。
  - moderate 組顯示「樣本不足（4/10）」，仍列出數字。
  - complex 組升遷後沒有樣本。
  - 某個基準欄沒有任務時，顯示「沒有基準」。
  - 老闆決定降回時執行 `staff revert <id>`，設定回到升遷前的樣子。
  - 如果老闆中間手動改過 developer_senior 的設定，復原被拒絕並列出哪些值不同；老闆確認後用 `--force` 寫回。

## Technical Plan (Architecture)

### 元件分工

- **`orchestrator/core/staff.py`**（新增）：
  - 讀 `task_result` 事件並分組計算。
  - 挑升遷候選、整理試用期。
  - 產生升遷和復原要寫的設定值。
  - 產生報告文字。
- **`orchestrator/staff_cli.py`**（新增）：`staff report`、`staff promote`、`staff revert` 的處理函式。
- **`orchestrator/core/brain.py`**：資料表 `staff_promotions`。
- **`orchestrator/core/scoring.py`**：新增 `restore_config_keys`，可以刪鍵。
- **既有程式的掛載點**：
  - `call_role_model_routes`：照順序走的角色，跳過 router 的後端重排。
  - `main.py`：新增 `staff` 子指令；`main()` 的鎖判斷加上 `staff promote`、`staff revert`。
  - GUI 的 `_reports()`：加一筆 `staff`，內容在讀取時才計算。

### 資料流

```text
 角色記憶步驟 13（#144）                          員工升遷（本設計）
 ───────────────────────                          ────────────────
 call_role_model_routes → task_first_routes       staff report / GUI 讀取報告時
 _record_delivery       → task_deliveries           │
 結局記錄 → task_result 事件 ─────────────────→  staff.load_results()（去重、略過無法歸屬的）
           （status、planned_level、complexity、     │ 依（第一條路由的等級、後端、模型、難度）分組
            first_route、role、backend、model、      │ 加上所屬嘗試的結局
            revisions、escalated、firefighted、      v
            fix_task）                            staff.share() / groups() / candidates() / trials()
                                                    → staff.render_report() → 印出或回傳給 GUI
 老闆執行指令
 ────────────
 staff promote R --model M → 讀 config.json 磁碟上的值當 before，算出 after
                           → brain.db: staff_promotions（先寫）
                           → scoring.restore_config_keys(config.json, after)（失敗就刪掉剛寫的列）
 staff revert ID           → 磁碟上現在的值 == after？
                             是：restore_config_keys(config.json, before)，再填 reverted_at
                             否：拒絕並列出差異（--force 才寫回）
```

### 資料

- **`task_result` 事件**（角色記憶步驟 13）的 `detail` JSON 欄位：
  - `status`、`planned_level`、`complexity`
  - `first_route`：`[role, backend, model, time]`
  - `role`、`backend`、`model`：最後交付者
  - `escalated`、`firefighted`、`revisions`、`fix_task`
- **`staff_promotions` 表**（`brain.db`）：
  - 在 `brain._connect` 用 `CREATE TABLE IF NOT EXISTS` 建立，跟 `memories` 表相同。不改 `user_version`，不依賴角色記憶的資料表。
  - 表名不用 `promotions`：程式裡的 `developer_promotions`、`task_developer_promotions` 指的是任務被轉上級。

| 欄位            | 型別                              | 內容                                                                                                                                                                                                        |
| --------------- | --------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `id`            | INTEGER PRIMARY KEY AUTOINCREMENT | 升遷 id                                                                                                                                                                                                     |
| `ai_dir`        | TEXT NOT NULL                     | 套用在哪個分支的設定                                                                                                                                                                                        |
| `role`          | TEXT NOT NULL                     | 被升遷的職位，`developer_middle` 或 `developer_senior`                                                                                                                                                      |
| `model`         | TEXT NOT NULL                     | 具名的 ollama 模型                                                                                                                                                                                          |
| `from_role`     | TEXT NOT NULL                     | 證據來自哪一級：senior 對 middle、middle 對 junior                                                                                                                                                          |
| `config_before` | TEXT NOT NULL                     | JSON：升遷前 `config.json` 磁碟上的四個鍵（`backends`、`role_model_backends`、`role_model_tiers`、`role_model_routes` 在 R 的值，不存在記成 `{"absent": true}`），以及 R 在不在 `fixed_route_order`（布林） |
| `config_after`  | TEXT NOT NULL                     | JSON：同樣的欄位，升遷後的值                                                                                                                                                                                |
| `applied_at`    | REAL NOT NULL                     | `time.time()`                                                                                                                                                                                               |
| `reverted_at`   | REAL                              | 空表示仍生效                                                                                                                                                                                                |

### 計算規則

- **讀取**：
  - 讀所有分支的 `task_result` 事件，依（`ai_dir`、`run_id`、`attempt`、`key`）只留 `seq` 最小的一筆（`record_outcome` 對同一次嘗試可能跑不只一次）。
  - 丟掉 `fix_task` 為真的修正任務。
  - `detail` 無法解析或沒有 `first_route` 的事件不計，報告列「無法歸屬（n）」。
  - 沒有 `complexity` 的歸到 `unknown`：參加候選統計，不參加試用期比較。
- **員工接手比例**：
  - 分子：通過、最後由 ollama 交付、而且不是備援交付的任務。
  - 分母：通過的任務。
  - 視窗：依 `attempts.recorded_at` 排序的最近 1 次和最近 20 次嘗試，所有分支一起算，任何結局的嘗試都算一次。
- **分組**：依第一條路由的（等級、後端、模型、難度）。等級從第一條路由的角色取，例如 `developer_middle` 的等級是 middle。每格：負責的任務數 n，通過、一次就過、轉手的件數。沒有完成的任務也算在 n 裡。
- **候選**：
  - 對象：某個 ollama 模型 M 在 junior 或 middle 這一級，不分難度合計。
  - 門檻（都要符合，可以在設定改）：
    - n ≥ `staff_promotion_min_tasks`（10）。
    - 一次就過件數 / n ≥ `staff_promotion_min_first_pass`（0.7）。
    - 轉手件數 / n ≤ `staff_promotion_max_handoff`（0.2）。
  - 只有上一級 R 在目前分支的 `get_backend(R)` 不是 ollama 時才列出。R 已經是員工時，升遷不會增加員工接手比例。
  - R 在目前分支有還沒復原的升遷時不列。
  - 每個候選另外列出 M 在 R 這一級已經做過的成績（第一條路由是（R、ollama、M）的任務），只列 n 與件數，不算進門檻。
- **試用期**：每個目前分支還沒復原的升遷，依難度分組列三欄，每格附 n：
  - **升遷後**：目前分支，第一條路由是（R、ollama、M），時間 ≥ `applied_at`。
  - **升遷前的自己**：所有分支，第一條路由是（`from_role`、ollama、M），時間 < `applied_at`。
  - **現任者**：目前分支，第一條路由的角色是 R，時間 < `applied_at`，任何後端。
  - 升遷後某組 n < 10 時顯示「樣本不足（n/10）」；基準欄 n = 0 時顯示「沒有基準」。
  - 另列這個升遷之後 R 的備援交付件數，以及 `complexity` 是程式預設值的比例。
- 只有 developer 有 `task_result`，所以候選和 `staff promote` 只接受 `developer_middle`、`developer_senior`。

### 套用與復原

- `staff promote R --model M`：
  - 檢查，任何一項不符就回傳 1、什麼都不改：
    - R 是 `developer_middle` 或 `developer_senior`。
    - `discover_ollama_chat_models(force_refresh=True)` 的結果有和 M 完全相同的鍵。結果是空的時，訊息是「無法連到 Ollama」，不是「沒有安裝」。
    - R 在目前分支沒有還沒復原的升遷。
  - 提示，不擋：
    - M 不在候選清單上時，印出「不在候選清單」。
    - `get_backend(R)` 已經是 ollama 時，印出「這個等級已經是員工，升遷不會增加員工接手比例」。
  - `config_before`：讀 `config.json` 磁碟上的 JSON，不是合併過預設值的設定。
  - `config_after`：
    - `backends[R]`、`role_model_backends[R]` 設成 `ollama`。
    - `role_model_tiers[R]` 設成 `[M]`。`role_model_backends[R]` 是 ollama 時，`ollama_allowed_models` 只允許 tiers 列出的模型（`backends.py:334-345`），`call_role_model_routes` 再把 ollama 路由換成這些模型，所以只會用 M。tiers 也優先於 `role_models`（`backends.py:213-218`），所以 `role_models` 不改。
    - `role_model_routes[R]` 設成 `[["ollama", M]]`，加上目前生效路由中所有不是 ollama 的路由（例如 agy），保留外包備援。
    - R 加進 `fixed_route_order`。
  - 順序：
    1. 先寫 `staff_promotions`。失敗就回傳 1，設定不動。
    2. 再用 `scoring.restore_config_keys` 寫設定。失敗就刪掉剛寫的那一列，回傳 1。
  - 成功後印出升遷 id 與復原指令。
- `staff revert ID [--force]`：
  - id 不存在、已經復原、或屬於其他分支時，回傳 1，`--force` 也一樣。
  - 讀磁碟上現在的值，跟 `config_after` 比較。不同時回傳 1 並列出不同的欄位，什麼都不改；加 `--force` 才繼續。
  - 用 `restore_config_keys` 寫回 `config_before`：標成不存在的鍵刪掉，`fixed_route_order` 只加入或移除 R。
  - 再填 `reverted_at`。失敗就把設定改回 `config_after`，回傳 1。
- `scoring.restore_config_keys(path, role, values)`：
  - 讀磁碟上的 JSON，對四個鍵設定或刪除 `[key][role]`，對 `fixed_route_order` 加入或移除 role。
  - 用現有的 `_write_atomic` 寫出。
  - 不經過 `merge_defaults`：`write_config_changes` 只能新增或覆寫，不能刪鍵，而且 `get_backend` 會看鍵在不在磁碟上（`state.py:495`、`backends.py:184-189`）。
- `staff promote`、`staff revert` 在執行鎖內執行。

### 照順序走

- 新設定 `fixed_route_order`：角色清單，預設空的。
- `call_role_model_routes` 判斷要不要讓 router 重排後端時（state.py:2345），多一個條件：角色不在 `fixed_route_order` 裡。
- router 仍會被叫來在 ollama 模型中挑選，但 `role_model_tiers[R]` 只有 M，它只能挑 M（state.py:2304-2316）。
- 其他角色的行為不變。

## Risks & Mitigations

| 風險                                                                                                     | 影響                                                                              | 緩解                                                                                     |
| -------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------- |
| 外包救火（`maybe_hire_vendor`）在升遷後開始對 R 生效                                                     | 升遷前 R 是外包，不會被救火；升遷後會                                             | 被救火的任務記成轉手，算在 M 身上，試用期看得到                                          |
| 任務被轉上級（`escalate_developer_backend`）                                                             | 失敗會轉給上一級                                                                  | 第一條路由不變，轉上級算成 M 的轉手                                                      |
| Manager 調權重、班表改派                                                                                 | 不受影響；R 被當成員工，ollama 離線時照原規則改派                                 | 報告不使用權重                                                                           |
| 升遷後 R 在 token 或額度失敗時不再依 `role_model_tiers` 換模型                                           | tiers 只剩 `[M]`，`token_fallback_model`（`backends.py:1236-1243`）找不到替代模型 | 外包備援仍靠路由上的 agy；revert 後恢復。在 Risks 與 README 寫明                         |
| 升遷後 M 被移除                                                                                          | ollama 路由被跳過，全部落到 agy                                                   | 試用期顯示升遷後沒有新樣本，報告提示 M 不在已安裝清單                                    |
| 6GB 顯示記憶體下 senior 任務逾時                                                                         | 掉到 agy                                                                          | 記成轉手，試用期的轉手比例會升高                                                         |
| 樣本少                                                                                                   | 10 個任務的比例不確定性很大                                                       | 每格都顯示 n 與件數；門檻可以在設定改                                                    |
| `complexity` 由 Manager（LLM）標，缺少時程式補成 `complex`（`developer.py:727-728`），而且跟等級高度相關 | 同難度的基準可能是空的                                                            | 「沒有基準」照實顯示；報告列出預設標籤的比例                                             |
| 老闆在升遷後用 `set-backend` 改 R                                                                        | 其他後端的路由被刪；revert 因值不同而拒絕                                         | revert 列出差異，`--force` 才寫回；報告對有效的升遷提示「不要用 set-backend 改這個角色」 |
| 寫設定或寫紀錄中途失敗                                                                                   | 設定和紀錄不一致                                                                  | promote 先寫紀錄、設定失敗就刪紀錄；revert 寫 `reverted_at` 失敗就把設定改回             |
| 角色記憶只合併一部分                                                                                     | 沒有 `task_result` 時報告沒有成績                                                 | 步驟 3 要等 #144；在那之前 `staff report` 只列升遷紀錄                                   |

## Alternatives Considered

### 決定權

#### A1：公司自己決定升遷，老闆事後糾正

- **Pros**：不需要老闆介入就能升遷。
- **Cons**：會改到模型或路由的事沒有經過老闆；出問題時只能從報告事後發現。
- **Reason for Rejection**：Rejected by owner（已決事項「決定權」）：守規矩勝過快，取捨是成長速度換取老闆對每個改變的控制。

#### A2：把既有的自動行為也改成提案（Manager 調權重、救火、班表改派）

- **Pros**：規則一致：所有改變員工配置的事都要老闆核准。
- **Cons**：員工卡住時 run 會停下來等老闆；要改動已經穩定的程式。
- **Reason for Rejection**：Rejected by owner：這三個行為處理的是單一 run 內的狀況，停下來等核准的代價比它們偶爾做錯更高；新規矩只管會長期改變配置的升遷。

#### A3：自動提案加試用合約（核准時一併核准停損，觸發就自動復原）

- **Pros**：降職不必等老闆；自動復原只回到老闆核准過的設定。
- **Cons**：要做狀態機、合約、冷卻期與自動復原；樣本要好幾個月才夠，現在做也沒有東西可提。
- **Reason for Rejection**：Rejected by owner：先用報告累積樣本與經驗，再決定停損條件該怎麼訂。

#### A4：沉默即同意（提案發出後一段時間沒否決就生效）

- **Pros**：老闆不必逐案處理。
- **Cons**：把沉默當成核准。
- **Reason for Rejection**：Rejected by author：違反「老闆核准才生效」。

### 怎麼套用升遷

#### A5：只調整 `role_model_routes` 的順序

- **Pros**：改一個設定就好。
- **Cons**：`get_backend` 讀的是 `backends`，角色仍被當成外包，救火不會執行（`backends.py:1584`）；router 還會重排順序（`state.py:2345-2363`）。
- **Reason for Rejection**：Rejected by author：會產生問題 2、3 描述的不一致。

#### A6：用現有的 `set-backend` 指令套用

- **Pros**：不必新增指令。
- **Cons**：它會刪掉其他後端的路由，連 agy 備援和救火一起刪掉（`main.py:1292-1325`）；沒有快照，也無法復原。
- **Reason for Rejection**：Rejected by author：保留備援和可以復原比少一個指令重要。

#### A7：升遷存在 `brain.db`，載入設定時蓋在 `config.json` 上，所有分支一起生效

- **Pros**：一次套用，所有分支都有。
- **Cons**：`config.json` 不再是設定的唯一來源，看設定檔看不出實際生效的值。
- **Reason for Rejection**：Rejected by owner（已決事項「設定位置」）：每個分支各自套用的麻煩，換取看設定檔就知道實際設定。

#### A8：所有角色都照設定順序走（關掉 `ollama_router_enabled`）

- **Pros**：所有角色都照設定順序執行。
- **Cons**：改變現在所有角色的行為；router 也負責在多個 ollama 模型中挑選，關掉會一起失去。
- **Reason for Rejection**：Rejected by owner（已決事項「單位」）：只固定被升遷的角色，其他角色保留 router 的好處。

### 證據與比較

#### A9：影子試跑（外包做任務時，員工在旁邊做同一件事但不交付）

- **Pros**：同一個任務直接比較。
- **Cons**：本機推論量加倍，6GB 顯示記憶體下每個 run 都會變慢。
- **Reason for Rejection**：Rejected by owner：改用既有成績加試用期；router 已經先派給 ollama 的 senior 任務，提供部分同級證據（候選列附上）。

#### A10：跟同一級外包的成績比較

- **Pros**：直接回答「這個職位的品質有沒有掉」。
- **Cons**：沒有 Codex 訂閱，agy 有額度，外包樣本少。
- **Reason for Rejection**：部分採用（2026-12-12）：試用期列出現任者欄，只呈現、不當門檻。升遷前 R 是外包、不會被救火，所以這欄沒有救火偏差；但樣本少，所以主要基準仍是跟自己升遷前比。

#### A11：絕對門檻當品質基準

- **Pros**：不需要任何對照樣本。
- **Cons**：數字是人訂的，跟模型自己的水準無關。
- **Reason for Rejection**：Rejected by owner：試用期的品質跟自己升遷前比；絕對門檻只用在「要不要列為候選」。

#### A12：不設候選門檻，滿 10 個任務就列出

- **Pros**：最簡單，老闆自己判斷。
- **Cons**：候選清單就是成績表，公司沒有真的提案。
- **Reason for Rejection**：Rejected by owner（已決事項「比較方式」）：設門檻讓候選少而有意義，代價是門檻可能要調；門檻放在設定裡。

#### A13：難度加權，或只列總數和難度分布

- **Pros**：加權只給一個數字；只列總數最簡單。
- **Cons**：加權難以解釋，而且一樣需要每種難度都有基準；只列總數會把難度差異誤算成模型差異。
- **Reason for Rejection**：Rejected by owner：同難度分組比較，代價是每組樣本變少、要等更久。

#### A14：以等級為升遷單位（不管實際用哪個模型）

- **Pros**：簡單。
- **Cons**：等級的 ollama 模型設成 `auto`（由 router 挑）時，升上去的不一定是做出成績的那個模型。
- **Reason for Rejection**：Rejected by owner（已決事項「單位」）：升遷時把模型固定住，代價是失去 router 在多個模型中挑選的彈性。

#### A15：用 `worker_weights`、呼叫次數或最後交付者當成績

- **Pros**：資料已經存在，或記錄最簡單。
- **Cons**：權重混了多種加減分，Manager 考核明寫不推論品質；呼叫次數會被重試、router 和額度用完時的備援撐高；最後交付者會把模型自己的失敗算到接手的人身上。
- **Reason for Rejection**：Rejected by author：用每個任務的第一條路由歸屬，失敗也算在分母裡。

### 其他

#### A16：把升遷報告併進角色記憶的 `memory_report.md`，或寫成獨立的報告檔

- **Pros**：併進去少一份報告；報告檔可以離線看。
- **Cons**：併進去會讓兩個功能互相牽動；報告檔要掛在 `record_outcome` 上更新，否則會過期，掛上去又會讓報告的錯誤中斷 reset。
- **Reason for Rejection**：Rejected by author：讀取時才計算，`staff report` 印出、GUI 呼叫同一個函式。

## Non-Functional Requirements

- **守規矩**：設定只在老闆執行 `staff promote` / `staff revert` 時改變，而且一次改齊；任何一步失敗都回到原樣並回傳 1。這是角色記憶「brain.db 寫入失敗只寫 warning」規則的例外。
- **成本**：報告只讀 `brain.db`，不呼叫模型。
- **上線與退回**：沒有任何升遷時，路由與設定行為跟現在相同（`fixed_route_order` 預設是空的）。`brain.db` 多一張 `staff_promotions` 表，舊版程式不讀它。

## Future Improvements

- 自動提案加試用合約（A3）：樣本夠了再做。
- 招募新的本機模型。
- Manager、Architect 的升遷：要先有它們的每次結果紀錄。

---

## Detailed Implementation Plan

行號以 master `0232cd4` 為準。之後的 PR 合併後行號會移動，所以每一處都寫出函式名稱；實作時以函式名稱為準，行號只供參考。

### 共同規則

- 一步一個 PR，依編號順序合併；每一步的 issue 寫明前置 issue。
- 沿用角色記憶設計「共同規則」的全部條目。重點：
  - 函式長度 ratchet：`function_length_baseline.json` 裡的函式不能變長，新函式不超過 50 行。要加程式的 baseline 函式，同一個 PR 內抽出等量的程式，並寫明抽出哪一段；函式變短時執行 `python3 -m tests.docs.test_function_length_ratchet --update`，把 `function_length_baseline.json` 一起提交。
  - 新測試在 master 上失敗，在該步驟的 PR 上通過。
  - `ruff check .`（含 F401）通過。
  - 使用者看得到的行為有變動時，更新 `README.md` 與四份翻譯，並執行 `python verify_alignment.py`。
  - 例外：`staff promote`、`staff revert` 寫 `brain.db` 或設定失敗時，不是只寫 warning，而是回到原樣並回傳 1。

### 步驟 0：角色記憶步驟 13 的修訂（docs）

- PR #147：`docs/designs/role-memory.md` 步驟 13 加上 `first_route`、`status`、`complexity`，`task_result` 改成每個有 `first_route` 的任務都記。
- #144 的 issue 已註明要等 #147 合併才開始。
- 這一步只影響步驟 3；步驟 1、2 不依賴它。

### 步驟 1：照順序走（`fixed_route_order`）

- **前置**：無。
- **`orchestrator/core/config.py`**：預設 `fixed_route_order: []`。
- **`orchestrator/core/state.py`**：`call_role_model_routes`（ratchet baseline 405 行）：
  - 把 state.py:2349-2353 的 `descriptions` dict（5 行）搬成模組常數 `ROUTER_BACKEND_DESCRIPTIONS`。
  - state.py:2345-2348 的條件加上 `and role not in self.config.get("fixed_route_order", [])`。
  - 換行後函式淨變短，執行 `--update`。
- **README 與四份翻譯**：設定清單（README.md:237 一帶）加上 `fixed_route_order`，說明它只停用後端重排；ollama 模型的選擇由 `role_model_tiers` 決定。
- **測試** `test_fixed_route_order.py`：
  - 角色在 `fixed_route_order` 裡時：沒有任何一次 router 呼叫帶 `criteria=`（後端排序的那一次），第一條路由先被嘗試。不要斷言「router 完全沒被呼叫」：它仍會被叫來排 ollama 模型（state.py:2311-2315）。
  - 不在清單裡的角色：router 照舊重排（mock router 回傳相反順序時，順序被改）。
  - `ollama_router_enabled=false` 的既有行為不變。

### 步驟 2：`staff_promotions`、`staff promote`、`staff revert`、`staff report`（升遷清單）

- **前置**：步驟 1。不依賴角色記憶。
- **`orchestrator/core/brain.py`**：`_connect` 在建立 `memories` 表之後，執行模組常數 `_STAFF_PROMOTIONS_SQL`（「資料」一節的 `CREATE TABLE IF NOT EXISTS staff_promotions`）。
- **`orchestrator/core/scoring.py`**：新增 `restore_config_keys(path, role, values)`（見「套用與復原」）。
- **`orchestrator/core/staff.py`**（新增）：
  - `FROM_ROLE = {"developer_middle": "developer_junior", "developer_senior": "developer_middle"}`。
  - `snapshot(path, role) -> dict`：讀磁碟上的 JSON，回傳四個鍵在 role 的值（不存在時 `{"absent": True}`）和 `fixed_route_order` 的布林。
  - `promotion_values(orchestrator, role, model) -> dict`：依「套用與復原」算出 `config_after`；目前生效的路由從 `orchestrator.config["role_model_routes"]` 取。
  - `active_promotion(orchestrator, role) -> tuple | None`：目前 `ai_dir`、`reverted_at IS NULL` 的那一列。
  - `promotion_list(orchestrator) -> list[tuple]`：所有分支的升遷紀錄，新的在前。
- **`orchestrator/staff_cli.py`**（新增）：
  - `promote(orchestrator, role, model) -> int`、`revert(orchestrator, promotion_id, force) -> int`：檢查、提示、順序與失敗處理見「套用與復原」。「不在候選清單」的提示在步驟 3 加上。
  - `report(orchestrator) -> int`：這一步只印出升遷清單（id、分支、職位、模型、套用時間、是否已復原）。
- **`orchestrator/main.py`**：
  - `_build_parser`（baseline 214）：把 `roster`、`vendors` 的 parser（main.py:899-902）搬到新函式 `_add_staffing_parsers(subparsers)`，並在裡面新增 `staff` 子指令：
    - `report`。
    - `promote`：`role` 限 `developer_middle`、`developer_senior`，`--model` 必填。
    - `revert`：`id`，`--force`。
  - `_build_parser` 原處改成一行呼叫，函式變短，執行 `--update`。
  - `COMMAND_HANDLERS` 加上 `"staff": _cmd_staff`。`_cmd_staff` 載入設定後分派到 `staff_cli`；沒有子指令時比照 `_cmd_brain` 寫錯誤並回傳 1。
  - `main()` 的 `locked` 判斷加一條：`command == "staff"` 且 `sys.argv[2]` 是 `promote` 或 `revert`。`staff_cli` 內不再拿鎖。
- **README 與四份翻譯**：
  - 「New CLI commands」表（README.md:224-233）加上 `staff report`、`staff promote`、`staff revert`。
  - 鎖與結束碼的段落（README.md:151）加上 `staff promote`、`staff revert`。
  - 說明升遷後 R 不再依 `role_model_tiers` 換模型、外包備援靠路由上的 agy，以及 `set-backend` 會讓 `staff revert` 拒絕。
- **測試** `test_staff_promote.py`：
  - 升遷後的 `config.json`：
    - developer_senior 的 `backends`、`role_model_backends` 是 ollama，`role_model_tiers` 是 `["granite4.2:8b"]`。
    - 路由第一條是 `["ollama", "granite4.2:8b"]`，原本的 agy 路由還在。
    - `fixed_route_order` 含 developer_senior。
    - `get_backend("developer_senior")` 是 ollama。
  - `staff_promotions` 有一筆，`config_before` 是升遷前磁碟上的值，`from_role` 是 developer_middle。
  - 只有 `backends.developer = "agy"`、沒有 developer_senior 任何鍵的設定：promote 再 revert 之後，`config.json` 的位元組和升遷前相同，`get_backend("developer_senior")` 是 agy。
  - 兩個角色先後升遷，復原第一個不影響第二個的設定和 `fixed_route_order` 裡的成員。
  - 寫 `staff_promotions` 失敗（monkeypatch `brain.write` 回傳 None）：`config.json` 不變，回傳 1。
  - 寫設定失敗（monkeypatch `restore_config_keys` 丟 `OSError`）：`staff_promotions` 沒有留下這一列，回傳 1。
  - M 沒有安裝：回傳 1，設定不變。`discover_ollama_chat_models` 回傳空：訊息含「無法連到 Ollama」，回傳 1。
  - 同一個角色在同一個分支已有還沒復原的升遷：回傳 1。
  - 目標已經是 ollama：照常套用，並印出「這個等級已經是員工」提示。
  - `staff revert`：
    - 設定回到升遷前，`reverted_at` 有值。
    - 升遷後用 `set-backend` 改過：回傳 1 並列出差異；加 `--force` 才寫回。
    - id 不存在、已經復原、屬於其他分支：都回傳 1，加 `--force` 也一樣。
    - 寫 `reverted_at` 失敗：設定改回 `config_after`，回傳 1。
  - `staff promote reviewer`：argparse 拒絕。
  - `staff report`：列出升遷清單；沒有紀錄時印出「沒有升遷紀錄」，回傳 0。
  - `staff` 沒有子指令：回傳 1。

### 步驟 3：成績、候選與試用期

- **前置**：步驟 2、#144（角色記憶步驟 13，含步驟 0 的修訂）。
- **`orchestrator/core/config.py`**：預設值新增 `staff_promotion_min_tasks: 10`、`staff_promotion_min_first_pass: 0.7`、`staff_promotion_max_handoff: 0.2`。
- **`orchestrator/core/staff.py`**：
  - `load_results(orchestrator) -> tuple[list[dict], int]`：依「計算規則」讀取、去重、排除修正任務，加上所屬嘗試的結局；回傳結果與無法歸屬的件數。
  - `share(orchestrator, results) -> dict`：最近 1 次與最近 20 次的員工接手比例，以及備援交付件數。
  - `groups(results) -> dict`：依（等級、後端、模型、難度）算 n 與通過、一次就過、轉手的件數。
  - `candidates(orchestrator, results) -> list[dict]`：依門檻與條件挑候選，附上 M 在上一級的成績和 `staff promote ...` 指令。
  - `trials(orchestrator, results) -> list[dict]`：依「計算規則」的三欄整理每個目前分支還沒復原的升遷。
  - `render_report(orchestrator) -> str`：依序是員工接手比例、成績表、候選、試用期、升遷清單、無法歸屬件數。每格顯示「件數/n」。有效的升遷附上「不要用 set-backend 改這個角色」提示。沒有任何 `task_result` 時，成績部分寫「還沒有任務紀錄」。
- **`orchestrator/staff_cli.py`**：
  - `report` 改成印出 `render_report`。
  - `promote` 在 M 不在候選清單時，印出「不在候選清單」，照常套用。
- **`orchestrator/gui.py`**：`_reports()` 在現有的檔案報告之後加上 `reports["staff"] = staff.render_report(self.orchestrator)`，失敗時寫 warning 並回傳空字串。不在 `render_page` 的標籤表加項目（它在 ratchet baseline 裡）。
- **README 與四份翻譯**：
  - 「Automatic weighting and role-play staffing」一節說明員工接手比例與 `staff report`。
  - README:199 改成現況：只有一次就過會加分，QA 通過和 Reviewer 核准不加分。
  - 設定清單加上 `staff_promotion_min_tasks`、`staff_promotion_min_first_pass`、`staff_promotion_max_handoff`。
- **測試** `test_staff_report.py`：
  - 員工接手比例：
    - 通過的任務 5 個：3 個第一條路由和交付都是 ollama；1 個是 agy；1 個第一條路由是 agy、由 ollama 交付。比例 3/5，備援交付 1。
    - router 讓 senior 任務先走 ollama、由 ollama 完成：算進分子。
    - 所屬嘗試結局不是 `completed` 的任務不算通過。
    - 21 次嘗試時，「最近 20 次」不含最舊的一次。
  - 去重與略過：
    - 同一個任務在同一次嘗試有兩筆 `task_result`，只算一次。
    - `fix_task` 為真的任務不計。
    - 沒有 `first_route` 的事件計入「無法歸屬」。
    - 沒有 `complexity` 的歸到 `unknown`，不出現在試用期。
  - 歸屬：
    - 第一條路由是（junior、ollama、M）、被轉上級到 middle 的任務：算在 M@junior 的 n 與轉手裡，不算在 middle。
    - 被救火的任務：算在 M 的轉手裡。
  - 候選：
    - M@middle 有 12 個任務、一次就過 9 個、轉手 1 個，developer_senior 目前是 agy：列為候選，附指令與 M@senior 的件數。
    - 一次就過 7 個、或只有 9 個任務、或轉手 3 個：不列。
    - developer_senior 在目前分支已經是 ollama：不列。
    - developer_senior 在目前分支有還沒復原的升遷：不列；在其他分支有：照列。
  - 試用期：
    - 依難度分三欄並附 n。
    - 升遷後某組只有 4 個：顯示「樣本不足（4/10）」。
    - 升遷前的自己在某組沒有任務：顯示「沒有基準」。
    - 現任者欄只算目前分支、`applied_at` 之前、第一條路由角色是 R 的任務。
  - GUI：`/api/status` 的 reports 有 `staff`；`render_report` 丟出例外時，GUI 回傳空字串並寫 warning。
  - `staff promote` 對不在候選清單的模型印出提示。

### Verification

- 每一步：`ruff check .`、`python -m pytest -q -p no:cacheprovider`、`python verify_alignment.py` 都通過；ratchet 沒有函式變長。
- 步驟 2 之後，在測試專案實際操作：
  1. 把 junior、middle 的 `staffing_limits.rd` 設成 0，讓任務一定派到 developer_senior。
  2. `staff promote developer_senior --model <已安裝模型>`。
  3. 送出一個需求，在 `llm_usage.jsonl` 確認 developer_senior 的第一筆呼叫是 ollama 的那個模型。
  4. `staff revert <id>`，確認 `config.json` 的位元組跟升遷前相同。
- 步驟 3 之後：跑幾個 run，`staff report` 和 GUI 的 `staff` 顯示相同的內容。

### Rollout & Rollback

- 依序合併。
  - 步驟 1：新增預設為空清單的 `fixed_route_order`，沒有設定時行為不變。
  - 步驟 2：新增 `staff_promotions` 表與三個指令，不執行 `staff promote` 就不會改任何設定。
  - 步驟 3：新增三個門檻設定與報告內容，不改路由、模型與交付流程。
- 步驟 2 之後要退回：在每個有升遷的分支執行 `staff revert`（`staff report` 列出還沒復原的升遷與所屬分支），再從最新的 PR 開始 revert。`staff_promotions` 表留在 `brain.db` 不影響舊版程式。
