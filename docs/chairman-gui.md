# Chairman GUI 應用程序手冊

## 起動方式

要啟動本機 Chairman GUI，請按照以下步驟操作：

1. 確保已安裝專案所需的依賴。
2. 在專案根目錄打開終端或命令提示符。
3. 執行以下命令：

   ```bash
   python3 orchestrator.py gui
   ```

預設會在本機連接埠 `8765` 提供 GUI；也可以使用 `--port` 指定 `1` 至 `65535` 之間的有效連接埠。

## 單任務限制

Chairman GUI 在任何時刻只能執行一個任務。如果用戶嘗試啟動多個任務，系統將會提示錯誤。

## 暫停與恢復

執行中的任務可在 GUI 中按「目前步驟完成後停止」，或執行 `python3 orchestrator.py pause`。系統會以持久化請求要求工作流程在下一個安全步驟邊界暫停，不會直接將執行中的狀態改為 `FAILED`。

GUI 依狀態顯示操作：審核否決時可按「提交修訂」；「接受目前結果並繼續」需要明確確認覆核本次否決。Developer 重試額度耗盡時可按「繼續目前任務」，或確認「清除失敗路由並重試」。後者會重新嘗試格式失敗的模型，可能增加額度消耗。

QA 回覆格式無效而暫停時，來源顯示 `QA_RESPONSE`，按「重試 QA 驗證」會重跑 `TESTING`，不接受無效回覆為通過，也不建立假修復任務。

需求產生或規劃前若發現需求漏掉原始 request 明確列出的 Python／Markdown 目標檔案，會以 `Requirements` 暫停並提供「重新產生需求」，回到 `PLANNING`。此檢查只比對支援的明確檔案清單，不代表完整語意驗證。提交任務時應填入要完成的需求；狀態畫面或錯誤訊息本身不會被視為隱含的程式開發需求。

操作受理後會顯示「準備中」或「執行中」。耗時準備在背景執行，不以十秒準備時間冒充鎖衝突。背景失敗會顯示錯誤並保存到 workflow 目錄的 `gui_worker.json`，GUI 重啟後仍能查看。連線中斷時請先重新載入確認狀態，避免重複操作。

任務仍在執行時，GUI 會顯示「目前步驟完成後暫停」；停止請求不會中斷正在執行的模型或測試。

安全暫停後，狀態會保存為 `WAITING_FOR_OWNER`，重啟後仍會保留暫停請求。必須由用戶明確核准或提交人工審查決定後才會恢復，例如：

```bash
python3 orchestrator.py approve --run
python3 orchestrator.py review pass --run
```

恢復操作必須先取得與 CLI 共用的跨程序執行鎖，再於鎖內讀取最新狀態、驗證仍可恢復，並清除暫停請求。若 CLI 已在執行，GUI 不得提前清除暫停請求；操作被拒絕時，原請求必須保留。

不要直接編輯 `.ai-company/state.json` 來模擬狀態轉換；請使用上述 CLI 或 GUI 操作。

## 逐項驗收

計畫等待擁有者核准時，Chairman 會顯示各驗收項目的需求、驗證方式與對應任務。核准前可按「要求調整驗收項目」並輸入修訂內容。CLI 提供相同操作。

```bash
python3 orchestrator.py review preview-plan
python3 orchestrator.py review revise --reason '請調整 AC-01 的驗證步驟' --run
python3 orchestrator.py approve --run
```

到達交付階段後，先按「展示 Git 影響」。展示內容會列出每個驗收項目的結果和證據。人工項目可記錄通過或未通過，並填入觀察結果與驗證環境。每次記錄後都要重新展示快照。

核准的驗收項目包含 pytest 時，內建預設 `pytest -q` 會改用 `pytest -v`，以記錄具名測試結果。本次測試有可讀的 JUnit 報告時，逐項結果依報告判定，輸出中印出的 `PASSED` 行不算數，`FAILED` 或 `ERROR` 行仍記為失敗；一個命令執行多次 pytest 時，報告只含最後一次，只在前幾次通過的項目維持待驗證。沒有可讀的報告時，才從輸出文字判定，自訂測試命令須輸出對應 pytest 測試項目的名稱與結果，證據中也會註明判定來源是輸出文字。

有未通過項目時，請勾選要處理的項目並按「提交所選項目的修訂」。系統會將所選項目對應的核准檔案送回實作，再執行驗證和審查。只剩待驗證項目時，擁有者可在確認交付時說明接受理由。交付紀錄會保留各項結果及理由。

核准範圍內的檔案變更後，舊的通過結果需要重驗。已知失敗會持續阻擋交付，直到同一項目有新的通過證據。

```bash
python3 orchestrator.py deliver --verify AC-01 passed --snapshot <SNAPSHOT_ID> --reason '記錄觀察結果與驗證環境'
python3 orchestrator.py deliver
python3 orchestrator.py deliver --revise AC-02 --revise AC-03 --snapshot <SNAPSHOT_ID> --reason '描述所選項目的修訂內容'
python3 orchestrator.py continue
```

若展示結果仍有待驗證項目，可使用 `python3 orchestrator.py deliver --confirm <SNAPSHOT_ID> --reason '接受待驗證項目的理由'`。有逐項驗收資料時，以快照列出的各項證據判斷交付；沒有逐項驗收資料的既有執行沿用原本的交付流程。

## CLI 交付命令

除了通過 GUI 操作，您也可以使用 Orchestrator CLI 建立交付預覽，檢視 Git 影響後再以人工二次確認交付：

```bash
python3 orchestrator.py deliver
python3 orchestrator.py deliver --confirm <SNAPSHOT_ID>
```

`deliver` 會展示目前 Git 影響並輸出快照 ID；檢視後再執行 `deliver --confirm <SNAPSHOT_ID>` 才會重新驗證並交付。交付預覽只能在 Reviewer 通過後建立，且最終報告、CHANGELOG 與其他交付成果會先準備完成。

持久化快照包含來源與目標分支及提交、來源 worktree 的 Git status、索引，以及追蹤／未追蹤檔案內容。重新確認時，任一已綁定資料改變都必須重新展示預覽後才能確認。

## Git 影響確認

Chairman GUI 不會自動確認、提交或合併 Git 變更。請先點擊「展示 Git 影響」檢視持久化預覽，再點擊「確認二次交付」完成人工確認；若工作樹、索引、分支或預覽內容改變，系統會要求重新建立預覽並確認。

以上是預設行為（`require_delivery_confirmation: true`）。設定為 `false` 且本次沒有驗收條件時，沒有 worktree 的執行（非 Git 專案或 `use_worktree: false`）在 Reviewer 通過後，經 `WAITING_FOR_DELIVERY` 寫完最終報告與 CHANGELOG 就進入 `COMPLETED`，不需確認；有 worktree 的執行仍須確認後才會 merge。有驗收條件時仍須展示預覽並確認。

符號連結在預覽中只能記錄連結本身及其 Git 模式，不得追隨連結讀取工作樹外的檔案，也不得把外部目標內容納入交付快照。任何超出來源 worktree 邊界的連結目標都必須被拒絕或排除。

## 任務流程

1. 開始一個新任務時，用戶需要通過 GUI 或 CLI 提交任務。
2. 系統確認任務後，開始執行任務。
3. 用戶可以通過 GUI 或 CLI 查看持久化任務狀態。
4. 如果任務需要暫停，用戶可以點擊 GUI 中的「停止」按鈕，系統會在安全邊界保存 `WAITING_FOR_OWNER`。
5. 用戶必須明確核准或提交審查決定，任務才會恢復執行。
6. Reviewer 通過後，系統先完成最終報告、CHANGELOG 及其他交付成果，不得把這些準備延後到確認階段。
7. 完整成果準備完成後，系統建立並持久化包含完整 Git 快照的影響預覽。
8. 用戶必須人工二次確認仍與快照一致的預覽，系統才會執行實際 commit／merge；預覽失效時必須重新展示並檢視。
9. GUI 確認交付後必須執行等待交付步驟，實際呼叫 Manager 的交付流程完成 commit／merge 並進入 `COMPLETED`；只執行通用 `run_to_end()` 不代表交付已完成。

## 二次交付確認

任務完成不代表 Git 變更已交付。在預設設定（`require_delivery_confirmation: true`）、本次具有驗收條件或有 worktree 時，系統會先準備完整成果，再展示 Git 影響；只有用戶完成二次確認、所有快照驗證通過且 commit／merge 成功後才會標記 `COMPLETED`（例外見上方「Git 影響確認」）。

確認時不得刪除或忽略 `git_status` 比對。若來源 worktree 分支、目標分支、追蹤檔模式、索引、工作樹、Git status 或任何交付檔案內容在確認前改變，原預覽會失效，必須重新展示並確認。

如果交付或合併失敗，系統會保留工作樹與既有修復流程；重試時不得重複寫入 CHANGELOG。既有 `COMPLETED` 但仍有未交付工作樹的執行，必須回到交付確認流程，不能直接再次標記完成。GUI 恢復任務時，必須先取得與 CLI 共用的跨程序執行鎖，再於鎖內讀取最新狀態、驗證可恢復並清除暫停請求；取得鎖失敗時不得清除原請求。

交付測試必須驗證實際 commit／merge 與最終 `COMPLETED`，不能只驗證 mock 被呼叫；也必須保留暫停請求、來源／目標變動、符號連結邊界及 staged 變更的回歸案例。HTTP 測試應透過正式 CLI web 入口啟動，並覆蓋真實 GUI 最終交付與完整封存啟動。所有測試通過前不得核准交付。

## 研究模式

研究流程使用 CLI 的 `start --research` 啟動：`python3 orchestrator.py start --research "研究任務描述"`。

研究模式完成後直接進入 `COMPLETED`，不需要 Git 交付預覽、人工確認、commit 或 merge。

## 共用決策與操作驗證

GUI、CLI 與狀態報告使用相同的下一步決策。「繼續」在已核准計畫時進入實作，審核否決時送回修訂，QA 格式或環境問題則重試測試。後端會在操作前重新核對最新狀態；禁止的操作不會清除暫停或新增核准紀錄。新紀錄不再由 GUI 猜測審核文字；不一致的決策會停止執行。完整條件與測試請參閱[流程決策對照](workflow-decisions.md)。
