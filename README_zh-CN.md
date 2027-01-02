# Multi-Agent Orchestrator

[English](README.md) | [繁體中文](README_zh-TW.md) | [日本語](README_ja.md) | [简体中文](README_zh-CN.md) | [Русский](README_ru.md)

这是一个基于 Python 的多代理开发流程，使用确定性状态机完成规划、实现、QA、代码审查和最终报告。

## 系统要求与安装

请在 shell 中执行以下命令。默认 Git worktree 流程需要 Git；项目需要 Python 3。项目使用 `requests` 和 `litellm`，测试还使用 `pytest`。

```bash
git clone https://github.com/adombciha/multiple-agents-orch.git
cd multiple-agents-orch
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python orchestrator.py --help
```

最后一条命令只验证 CLI 能加载，不会连接 AI backend 或创建 worktree。项目没有 `--version` 选项。

要运行 AI workflow，请安装并登录选定的 CLI backend（`codex` 或 `agy`），或为 `ollama` role 运行 Ollama 服务。仅在 Git worktree 隔离不可用或不需要时将 `use_worktree` 设为 `false`。

可选地，使用 `agy plugin install <repo>/plugins/multi-agents-guard` 安装随附的 agy plugin（需要 `python3` 位于 `PATH` 上）。在 orchestrator 调用期间，它会拒绝 agy 的命令和文件写入工具，并告知模型原因；任一角色使用 `agy` 时，`python3 orchestrator.py doctor` 会报告缺失的 plugin。参见 `plugins/multi-agents-guard/README.md`。若 `plan` 或结构化 JSON 的 `agy` 调用在 sandbox 拒绝工具后仍以退出码 0 返回 `SUCCESS` 空最终回复，orchestrator 会在同一路由与同一模型重试一次并明确提醒不可调用工具，若仍为空才判定为严格契约失败。

## Workflow 与文件

`start` 保存请求并进入 `PLANNING`，拒绝覆盖正在进行或尚未交付的流程。默认交付流程如下：

```text
PLANNING → DEVELOPING_PLAN → REVIEWING_PLAN → IMPLEMENTING
→ TESTING → REVIEWING_CODE → WAITING_FOR_DELIVERY → COMPLETED
```

PM 产生需求，Architect 审核计划，Developer 实作，QA 验证，Reviewer 审核代码。通过后先准备报告和 CHANGELOG，等待人工确认 Git 影响，成功交付后才标记 `COMPLETED`。研究模式不需要 Git 交付。

## 配置

编辑 `.ai-company-*/config.json` 前先运行 `python3 orchestrator.py init`。缺少的键会使用 `orchestrator/core/config.py` 中的默认值。

| Key                                                                     | 用途与默认行为                                                                                                     |
| ----------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------ |
| `ollama_url`、`ollama_model`                                            | Ollama endpoint 与默认 model（`auto`、`gemma4:latest`）。                                                          |
| `test_command`、`max_revisions`                                         | QA command 与自动 plan/code revision 上限；默认值为 `python3 -m pytest -q` 和 `2`。                                |
| `max_plan_escalations`                                                  | code revision 用尽后，所有者审核前 Manager 可重新规划的次数；默认 `1`。                                            |
| `backends`                                                              | 分配给各 role 的 backend。                                                                                         |
| `model_tiers`、`role_models`、`role_model_backends`、`role_model_tiers` | model 列表及每个 role 的 model/backend 路由。                                                                      |
| `use_ponytail`、`use_worktree`                                          | 极简提示与 Git-worktree 隔离；默认分别为 `false` 和 `true`。                                                       |
| `backend_escalation_path`、`staffing_limits`                            | backend 升级路径及 RD/QA staffing 限制。                                                                           |
| `telemetry_enabled`、`llm_usage_log`                                    | LiteLLM token metadata 记录开关与 JSONL 路径；默认记录到 workflow 目录的 `llm_usage.jsonl`，不保存 prompt/output。 |

默认 `ollama_url: "auto"` 先测试 loopback，失败后实时读取并测试 Windows／WSL 默认网关。检测地址仅保存在内存中；连接失败会清除地址与模型缓存，后续调用重新检测。中断的推理不会自动重发；手动指定的 URL 保持原目的地。

```bash
python3 orchestrator.py set-ollama-url auto
```

## 自动选择模型

Codex 的 `auto` 会读取 `codex debug models`（缓存 5 分钟），筛选出允许的目录条目（`visibility: "list"` 且 `supported_in_api`，排除禁用系列如 `fable`、`carbon`、`xhigh`、`argon`、`astra` 和 `gemini-pro-orchestrator`，并将 Developer 限定为 senior/middle 的 `-luna`/`-sol` 或其他角色的 `-luna`），再由已配置的 router（本地 Ollama 或可选的 Gemini Decisions API）排序；router 未给出排序时，退回第一个允许的模型。若发现失败或没有可用模型，该路由直接失败并改试下一路由，不会退回 CLI 的隐含默认模型。对于选定模型支持的推理强度（仅 `low`、`medium`、`high`），支持两种及以上时由 router 排序并取首位；`config.json` 的 `reasoning_effort` 仅在 router 未给出有效排序时作为备用（若受支持，否则退回模型的 `default_reasoning_level`，再退回第一个支持的强度）。仅支持一种强度时直接使用（不调用 router）；无支持强度时不传 `model_reasoning_effort`。明确指定的 Codex 模型 ID 会跳过目录探索与 router 评分（仍遵守允许策略），直接传递 `reasoning_effort`。AGY 的 `auto:gemini-neon-medium` 会通过 `agy models` 选择列表中最新的 Gemini Neon Medium，并缓存 5 分钟。每次调用时，D3 路由器可能会对该系列的 low、medium、high 版本排序并选择其他 effort；若路由器未给出排序，则使用选择器指定的 effort；列表中没有时退到最接近的较低 effort，没有更低的才用最接近的较高 effort。也可使用 `auto:gemini-neon-low`、`auto:gemini-hydrogen-medium`、`auto:claude-sonnet-medium` 或 `auto:claude-opus-medium`。`agy models` 列出的任意 AGY 型号 ID 都可直接指定，包括 Gemini Neon、Gemini Hydrogen、Claude Sonnet 和 Opus。明确指定的 ID 保持固定。Claude 型号可通过 AGY 使用；独立的 Claude Code 和 Grok backend 已移除。

```bash
agy models
```

### 动态模型路由

执行本地 Ollama 任务时，`d3:4b` 仅通过 Ollama `/v1/systemone` endpoint 作为决策路由器使用，不会通过 `/api/chat` 执行任务。

- **模型发现**：通过已配置的 Ollama endpoint 的 `/api/tags` 动态发现已安装模型；不会自动拉取或删除模型。
- **隐私**：路由器只接收角色、精简任务摘要和候选模型说明，不会收到完整 task prompt。
- **验证与回退**：验证所选模型、confidence 和每个已安装候选模型的概率，并按概率从高到低尝试本地模型。低 confidence 会被记录，但有效排序仍可使用；endpoint 或路由器不可用、结果无效时，使用本地模型的固定顺序。连续 3 次路由器超时且其间没有成功排序时（跨命令累计），本次请求剩余部分将跳过路由器。开始新请求，或更改 Ollama 地址、`ollama_router_model` 或 `ollama_router_timeout`，会再次尝试。
- **可选的 Gemini 路由器**：在 `config.json` 设置 `"router_backend": "gemini"`，会把同一份精简请求（角色、任务摘要和候选模型说明）改发到 Google 的 Decisions API，而不是本地路由器（`gemini_router_model`，默认 `gemini-decision-1`）。API key 只从环境变量 `GEMINI_API_KEY` 读取。请使用付费层级的 key，因为免费层级的数据会被用于改进 Google 的产品；并在 AI Studio 设置预算上限或提醒。没有 key 时，路由器只记录一次警告并使用固定顺序。worker 子进程会继承环境变量，因此能看到该 key。已安装模型仍通过 Ollama endpoint 发现，找不到任何模型时会跳过路由。
- **云端优先审查与本地降级标记**：当 `architect` 或 `reviewer` 配置的第一个 backend 不是 `ollama` 时，即使路由器把本地模型排在首位，系统仍会优先尝试云端路由。若所有云端路由均失败或处于配额冷却中，会降级使用已配置的 Ollama 路由，并将 `{backend, model, route_index, attempts, fallback}` 记录在状态、快照与报告中，同时在 GUI 显示醒目的本地降级警告。严格 JSON 契约失败仍会直接停止而不降级。
- **运行时云端选型**：D3 也会按任务排序已配置的后端，但 `fixed_route_order` 中列出的角色除外。Codex `auto` 的候选模型和推理强度来自 `codex debug models`；AGY `auto:*` 的候选来自 `agy models`。路由器只接收精简任务摘要；明确指定的模型保持不变。评分失败时，保留原路由顺序与备用选型（Codex `auto` 使用首个允许的目录模型与 `reasoning_effort`／模型默认；AGY `auto:*` 使用选择器的备用 effort）；发现失败或允许目录为空时，该路由会失败，不会退回 CLI 的隐含默认模型。
- **本地 context 预算保护**：对第一路由为 Ollama 的专家与 Developer，输入超过 `ollama_num_ctx` 目标预算时会先拆分过大的多文件任务，并在不截断任务描述与目标文件的前提下精简参考文档块、审批基线清单与按专长排序的 diff；若仍超出某条本地路由上限，会在调用前直接跳过并保留完整未压缩 prompt 供改派或升级使用，同时在最终报告记录 Context Reassignments（小输入与云端优先角色保持不变）。

## Automatic 与 human review

Automatic review 与 owner review 使用不同的 result 名称和 transition。

| Producer  | Result        | Effect                                                                                                                                                                                        |
| --------- | ------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| QA        | `PASSED`      | 从 `TESTING` 继续到 `REVIEWING_CODE`。                                                                                                                                                        |
| QA        | `FAILED`      | 创建 QA fix task 并返回 `IMPLEMENTING`；达到 `max_revisions` 后返回 `DEVELOPING_PLAN` 由 Manager 重新规划（最多 `max_plan_escalations` 次，默认 `1`）；之后暂停在 `WAITING_FOR_OWNER`。       |
| Reviewer  | `APPROVED`    | 继续完成流程。                                                                                                                                                                                |
| Reviewer  | `REJECTED`    | 创建 reviewer fix task 并返回 `IMPLEMENTING`；达到 `max_revisions` 后返回 `DEVELOPING_PLAN` 由 Manager 重新规划（最多 `max_plan_escalations` 次，默认 `1`）；之后暂停在 `WAITING_FOR_OWNER`。 |
| Architect | plan revision | 修订计划直到 `max_revisions`，再暂停于 `WAITING_FOR_OWNER`，等待所有者明确决策。                                                                                                              |

`max_revisions` 默认是 `2`，但实际值由当前 `.ai-company-*/config.json` 控制。QA 和 Reviewer 失败会增加 `code_revisions`。当 QA 或 Reviewer 用尽 `max_revisions`，或 Developer 连续 3 次遇到相同错误、或用尽单个任务的调用上限时，workflow 会把 `code_revisions` 和 `plan_revisions` 重置为 `0` 并返回 `DEVELOPING_PLAN` 由 Manager 重新规划（最多 `max_plan_escalations` 次，默认 `1`）；只有在这些重新规划用尽后才创建 owner review。AI backend failure、test command 非零 exit status 或其他 command error 属于 execution failure，不等同于 owner 明确作出的 `reject` decision。

在 `WAITING_FOR_OWNER` 中使用 `approve` 或 `review`：

| Decision | 含义                     | 后续行为                                                                                                       |
| -------- | ------------------------ | -------------------------------------------------------------------------------------------------------------- |
| `pass`   | 接受保存的通过路径。     | 从记录的 `pass_state` 恢复，然后可选择使用 `--run` 继续。                                                      |
| `revise` | 请求再次实现。           | 增加 `code_revisions`，添加 `HUMAN-REVIEW-N`，并移到 `IMPLEMENTING`；不受之前 automatic retry threshold 阻挡。 |
| `reject` | 拒绝本次 workflow 结果。 | 移到 `FAILED`；正常执行停止。                                                                                  |

`approve` 是暂停的通过路径的快捷方式。成功的 `review` 输出可通过以下内容识别：

```text
Human review '<decision>' recorded; workflow moved to <STATE>.
```

使用 `python3 orchestrator.py status` 查看当前 state 和 revision counters。它还会在路由器因反复超时而被跳过期间，输出以 `Ollama router: off` 开头的一行。`--run` 只有在所选 decision 留下可运行 workflow 时才继续；`reject` 后不会运行。

## 可靠操作与失败恢复

`python3 orchestrator.py pause` 在步骤结束后暂停；`python3 orchestrator.py deliver` 展示交付快照。顶层 `python3 orchestrator.py reject` 会清理 worktree 并回到规划，与结束流程的 `review reject` 不同，使用前需要明确决定。

QA 回复首行必须是 `QA_STATUS: PASSED` 或 `QA_STATUS: FAILED`；否决须附失败证据和修正要求。无效回复只重试修正一次，仍无效时以 `QA_RESPONSE` 暂停，继续时重跑 `TESTING`；不创建缺陷任务，也不扣 Developer 分数。测试非零退出码仍会阻止通过。

GUI 根据当前状态提供审核修订、明确接受通过路径、重试当前任务或在步骤结束后停止。清除失败路由需要单独确认，可能增加 token 消耗。操作受理后可能仍在后台准备；重试前请查看状态和错误。交付必须先展示 Git 影响，再二次确认；普通继续不会合并。

Architect／Manager 的修订理由会跨重启保留，直到新计划成功保存；重试额度与审核意见分开记录。若步骤之间重新加载 `config.json` 或状态失败（例如运行途中配置被改坏），`run` 会暂停于 `WAITING_FOR_OWNER`，并将错误写入 `human_report.md`；修复后使用 `continue`。

```bash
python3 orchestrator.py gui
python3 orchestrator.py status
python3 orchestrator.py continue --clear-route-failures
```

参阅[GUI 操作](docs/chairman-gui.md)与[流程状态](docs/workflow-fsm.md)。`python3 verify_alignment.py` 检查共用可执行示例、代码块、本地／共用链接以及 CLI reference 表格中的命令列表，不能证明翻译语义正确或远程链接可用。离线 CI 使用 Python 3.12／3.13 验证临时 Git worktree 和实际交付；真实模型兼容性需要单独实测。

## CLI reference

运行 `python3 orchestrator.py --help` 查看当前 command list。以下每条命令都从 repository root 执行；除 `init`、`start` 和 `--help` 外，其他命令都需要已初始化的 `.ai-company-*/` 目录（即上文所述的 run directory）。

| Command       | Syntax                                                                                                                                                                       | Required arguments                                                                              | Optional arguments / defaults                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              | Output, prerequisites, and example                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| ------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Help          | `python3 orchestrator.py --help`                                                                                                                                             | None                                                                                            | `-h`、`--help`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             | 输出 commands 并退出。`python3 orchestrator.py --help`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `init`        | `python3 orchestrator.py init`                                                                                                                                               | None                                                                                            | None                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       | 创建 `.ai-company-*/config.json` 和 state files。`python3 orchestrator.py init`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `start`       | `python3 orchestrator.py start <prompt> [--image PATH] [--research]`                                                                                                         | `prompt`: development request                                                                   | `--image PATH`：UI/UX 视觉审查用的截图或设计稿路径，可重复；`--research`：仅运行 Sales 和 RA 研究，跳过代码交付角色，并在没有 Git 交付的情况下完成                                                                                                                                                                                                                                                                                                                                                                                         | 初始化、保存 request 并重置为 `PLANNING`；不会运行 agents。`python3 orchestrator.py start "Add a command and tests"`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `step`        | `python3 orchestrator.py step`                                                                                                                                               | None                                                                                            | None                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       | 执行一个 state-machine step；可能需要选定的 AI CLIs、Ollama 和 Git worktree。`python3 orchestrator.py step`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `run`         | `python3 orchestrator.py run`                                                                                                                                                | None                                                                                            | None                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       | 运行直到 `COMPLETED`、`WAITING_FOR_OWNER` 或 `FAILED`。若刚进入 `COMPLETED` 的运行在最后一步失败，会打印 `Could not finish the completed run: ...` 并以退出码 1 结束；修复原因后再次运行（`continue` 不接受已完成的运行）。`python3 orchestrator.py run`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `continue`    | `python3 orchestrator.py continue [--clear-route-failures]`                                                                                                                  | None                                                                                            | `--clear-route-failures`：继续前清除当前 active task 的临时与 contract route failure 缓存（可能消耗额外 token）                                                                                                                                                                                                                                                                                                                                                                                                                            | 沿用已有的 approve/revise 决定自动恢复。拒绝 `COMPLETED` 和 `FAILED` 的运行（`Workflow cannot be continued from its terminal state.`），也拒绝等待交付的运行，此时改用 `deliver` 显示预览。当 `require_delivery_confirmation: false`、没有 acceptance criteria 且没有 worktree 时，`continue` 和 `deliver` 都会在无需确认的情况下完成该运行。`python3 orchestrator.py continue`                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `pause`       | `python3 orchestrator.py pause [--cancel] [--cancel-model]`                                                                                                                  | None                                                                                            | `--cancel`：取消尚未生效的暂停请求；`--cancel-model`：取消当前 CLI model call 并暂停（不能与 `--cancel` 同时使用）                                                                                                                                                                                                                                                                                                                                                                                                                         | 请求在当前 workflow step 结束后暂停；除非指定 `--cancel-model`，否则不会中断进行中的 model call。`python3 orchestrator.py pause`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `deliver`     | `python3 orchestrator.py deliver [--confirm TOKEN] [--verify CRITERION STATUS] [--revise CRITERION] [--snapshot ID] [--reason TEXT]`                                         | None                                                                                            | `--confirm TOKEN`：确认先前显示的预览；`--verify CRITERION STATUS`：为某个 criterion 记录人工验收结果（`passed` 或 `failed`）；`--revise CRITERION`：要求修改某个 criterion，可重复；`--snapshot ID`：验证或修改时使用的已显示 snapshot ID；`--reason TEXT`：观察到的证据、修改说明，或接受待定 criteria 的理由。`--confirm`、`--verify`、`--revise` 互斥                                                                                                                                                                                  | 不带 token 时显示并保存当前的 Git 预览。带上显示过的 token 时，会重新检查内容是否仍是最新，然后合并；内容变动后需要新的预览和确认。`python3 orchestrator.py deliver --confirm 0123456789ab`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `gui`         | `python3 orchestrator.py gui [--port PORT]`                                                                                                                                  | None                                                                                            | `--port`：默认为 `gui_port`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                | 启动仅接受 same-origin 请求的 dashboard（检查 `Host`/`Origin`，并在 `POST` 上要求 CSRF cookie 与 header），只绑定 `127.0.0.1`。`python3 orchestrator.py gui`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `status`      | `python3 orchestrator.py status`                                                                                                                                             | None                                                                                            | None                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       | 输出 state、revision counters、选定 backends、test command 和 action items。`python3 orchestrator.py status`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `approve`     | `python3 orchestrator.py approve [--run] [--clear-route-failures]`                                                                                                           | None                                                                                            | `--run`：approval 后继续；默认关闭。`--clear-route-failures`：approval 前清除当前 active task 的临时与 contract route failure 缓存（可能消耗额外 token）                                                                                                                                                                                                                                                                                                                                                                                   | 仅在 `WAITING_FOR_OWNER` 有效；从记录的 state 恢复。`python3 orchestrator.py approve --run`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `review`      | `python3 orchestrator.py review {pass,revise,reject,preview-plan,preview-existing,accept-existing} [--reason TEXT] [--snapshot ID] [--run] [--reset-revisions] [--remember]` | `decision`：`pass`、`revise`、`reject`、`preview-plan`、`preview-existing` 或 `accept-existing` | `--reason TEXT`：`revise` 的 plan feedback（用于其他 decision 时会被拒绝）。`--snapshot ID`：`accept-existing` 使用 `preview-existing` 显示的 snapshot ID。`--run`：在 `pass`、`revise` 或 `accept-existing` 后继续；默认关闭。`--reset-revisions`：配合非 Architect/Manager 暂停时的 `revise`，先清除 code revision counter，使 auto-revise loop 获得新的 `max_revisions` 额度，而不是立即再次暂停；与 `reset` 不同，会保留当前 worktree 和 tasks; `--remember`：配合 `revise --reason`，同时把理由保存为 `manager` 家族的 owner decision | 仅在 `WAITING_FOR_OWNER` 有效。`preview-plan` 在等待 plan approval 时输出提议的 acceptance criteria；`preview-existing` 显示已有变更和 snapshot ID；`accept-existing --snapshot ID` 接受它们。若暂停来自 Architect 或 Manager，`revise` 会撤销 implementation approval，把 feedback 交回 plan revision，并将 plan revision count 重置为 0，而不是修改代码。注意此 `reject` decision 会把 run 标记为 `FAILED`（终止状态），与下方顶层的 `reject` command 是不同操作。`python3 orchestrator.py review revise --run --reset-revisions`                                                                                                                                                                                                                                                                     |
| `reject`      | `python3 orchestrator.py reject [--run]`                                                                                                                                     | None                                                                                            | `--run`：reject 后继续；默认关闭                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           | 把整个项目送回 `PLANNING`，但**保留已保存的 request prompt**，会用同一个需求重新规划，不必重新输入。工作树有未提交改动（dirty）或分支未合并时，会先备份到 `.ai-company-archive/` 再删除，与 `reset` 相同。之前的 plan 与 code review 文件（`plan_review.*`、`reviewer_output.*`）会被删除。任何 state 都可用，不限 `WAITING_FOR_OWNER`。`python3 orchestrator.py reject --run`                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `reset`       | `python3 orchestrator.py reset [--state STATE]`                                                                                                                              | None                                                                                            | `--state STATE`；默认 `PLANNING`，必须是已知的 workflow state（例如 `PLANNING`、`IMPLEMENTING`）；其他值会在任何重置之前被拒绝                                                                                                                                                                                                                                                                                                                                                                                                             | 清除 revision/runtime routing data，移除 worktree 但不合并，删除之前的 plan 与 code review 文件，并保存选定 state。`python3 orchestrator.py reset --state DEVELOPING_PLAN`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `set-backend` | `python3 orchestrator.py set-backend <role> <backend>`                                                                                                                       | `role`、`backend`                                                                               | None                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       | 更新 config 中的 `backends`，并将该角色的 `role_model_routes` 仅设为所选 backend（该 backend 上已有的 route 保留其固定模型），因此 D3 和 fallback route 不能把调用发送到其他 backend。roles：`manager`、`architect`、`developer`、`reviewer`、`qa`、`assistant`、`ra`、`security`、`sales`、`sre`、`devops`、`uiux`、`uiux_visual_review`、`fae`、`integration`。backends：`ollama`、`codex`、`agy`。`developer` 和 `qa` 会更新 senior/middle/junior routes。`python3 orchestrator.py set-backend reviewer agy`                                                                                                                                                                                                                                                                                         |
| `staff`       | `python3 orchestrator.py staff <subcommand>`                                                                                                                                 | `subcommand`：`report`、`promote` 或 `revert`                                                   | `promote` 需要 `<role>`（`developer_middle` 或 `developer_senior`）和 `--model`；`revert` 需要 `<id>`，可加 `--force`                                                                                                                                                                                                                                                                                                                                                                                                                      | `promote` 把一个 developer 级别改派给指定的 Ollama 模型并记录到 `brain.db`，`revert` 恢复该角色之前的配置，`report` 显示员工接手比例、成绩、升迁候选、试用期与升迁记录。 `python3 orchestrator.py staff report`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `doctor`      | `python3 orchestrator.py doctor`                                                                                                                                             | None                                                                                            | None                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       | 只读环境检查：报告配置中使用但不在 `PATH` 上的 backend CLI、使用 agy 的路由但未在 `~/.gemini/config/plugins/` 中安装 `multi-agents-guard` agy plugin、配置中指定但未安装于 `/api/tags` 的 Ollama 模型（或无法连接／读取的 Ollama 端点），以及在启用 worktree 的 Git workspace 中，当 `test_command` 未设置 `PYTHONPATH` 时，`.venv`／`venv`／`$VIRTUAL_ENV` 里指向本 checkout 的 editable install；不调用模型也不写入任何文件。无问题时退出码为 0，否则为 1。`python3 orchestrator.py doctor`                                                                                                                                                                                                                                                                                                           |
| `task`        | `python3 orchestrator.py task --role ROLE --prompt-file FILE --workspace DIR [--target PATH] [--json]`                                                                       | None                                                                                            | `--role`、`--prompt-file`、`--workspace`：均必填；`--target PATH`：回复可写入的相对文件；可重复，默认无（仅文本）；`--json`：改为输出一行 JSON（`status`、`backend`、`model`、`result`、`files_changed`、`reason`），不输出纯文本回复                                                                                                                                                                                                                                                                                                      | 供外部 pipeline 使用的单次模型调用。读取当前目录项目（在 `init` 执行处运行）的配置，使用该角色配置的路由与 router，不会退回角色默认的 backend。不写入 state、config、status、用量、角色记忆或分数，并拒绝 architect 与 reviewer 角色。不带 `--target` 时只返回文本、不修改文件，并拒绝 developer 角色。带 `--target` 时，回复必须只包含列出文件的 `FILE_START` / `FILE_EDIT_START` 块；每个块先整体校验，含任何无效块或目标之外文件的回复都会被拒绝，写入失败则恢复目标文件，因此除非全部有效，否则不会改变任何内容。目标必须是相对路径，不含 `..`，不经过符号链接，且位于 `.ai-company*` 之外；工作流持有执行锁且 `--workspace` 与项目重叠时拒绝执行。成功退出码为 0，没有模型运行过为 3，其他失败为 1。 `python3 orchestrator.py task --role assistant --prompt-file prompt.txt --workspace . --json` |

每个 subcommand 也支持 `--help`，例如 `python3 orchestrator.py review --help`。无效的 role/backend/decision 值会被 argparse 拒绝。`.ai-company-*/` 缺失时，`status`、`approve`、`review`、`reset`、`set-backend`、`weights`、`roster`、`vendors`、`brain`、`staff` 和 `doctor` 会报告需要初始化；`approve` 和 `review` 也会拒绝非 `WAITING_FOR_OWNER` state。state 拒绝、缺少 `.ai-company-*/`（或无效的 status snapshot）时对 `status`、`approve`、`review`、`continue`、`reject`、`reset`、`set-backend`、`weights`、`roster`、`vendors`、`brain` 或 `doctor` 的调用、无效的 `start --image`、超出范围的 `weights set` 值，以及不带子命令的 `brain`，都以退出码 1 退出。当需要执行锁的命令被其他命令阻塞（`Another command is running: ...`）或因运行时错误失败（例如 `continue` 被拒绝）时，它会打印原因且不输出 traceback，并以退出码 1 退出。`staff promote`、`staff revert` 会获取执行锁；`staff` 命令失败或不带子命令时，以退出码 1 退出。`task` 不获取执行锁，因此在工作流运行持有锁时也能运行（带 `--target` 时，若 `--workspace` 与项目重叠则拒绝）。成功时退出码为 0；没有模型运行（没有路由、Ollama 无法连接或没有模型、忙碌、上下文过大、发现失败）时为 3；其他情况为 1。`python3 -m orchestrator.main` 返回与 `orchestrator.py` 相同的退出码。

### Common CLI sequences

最小本地设置与任务：

```bash
python3 orchestrator.py init
python3 orchestrator.py start "Add contact search and tests"
python3 orchestrator.py step
python3 orchestrator.py status
```

运行正常的 automatic workflow（需要已配置的 backends，默认还需要 Git）：

```bash
python3 orchestrator.py run
```

设置受支持的 backend，或在运行 workflow 前选择 AGY 型号：

```bash
python3 orchestrator.py init
python3 orchestrator.py set-backend reviewer agy
# Edit .ai-company-*/config.json to pin role_model_routes.ra[0][1] if needed.
agy models
```

处理暂停的 review：

```bash
python3 orchestrator.py review pass --run
python3 orchestrator.py review revise --run
python3 orchestrator.py review reject
```

## Automatic weighting 与 role-play staffing

系统根据内部 staff（Ollama）和付费 vendors（Codex、Agy）的实际表现调整信任权重和投票影响力。

### Staff 与 vendors

- **Internal staff**：路由到 `ollama` backend 的 `developer_senior/middle/junior` 和 `qa_senior/middle/junior` roles，会被视为免费的长期 staff，并累积 trust weight（`worker_weights`）。
- **Paid vendors**：`codex` 和 `agy` CLI backends 由 `vendor_scores` 独立跟踪。
- **员工接手比例**：通过、由 Ollama 交付且不是备援交付的任务，除以通过的任务，窗口是所有分支最近 1 次和最近 20 次尝试。`staff report` 会一并列出按第一条路由（级别、后端、模型、难度）分组的成绩、升迁候选（下一级的 Ollama 模型任务数至少 `staff_promotion_min_tasks`、一次通过比例至少 `staff_promotion_min_first_pass`、转手比例至多 `staff_promotion_max_handoff`，且上一级目前外包）、有效升迁的试用期报告、升迁记录，以及无法归属的任务结果件数。它只读 `brain.db`，不调用模型。GUI 的 `staff` 报告显示相同内容。

### Trust weights 与 scoring events

- 每个 role（`rd`/`qa`）x level（`senior`/`middle`/`junior`）都有介于 `0.2` 和 `3.0` 之间的 trust weight，默认使用 `worker_weights` 中的值。
- 计分事件会触发 EWMA（exponentially weighted moving average）更新，使 weight 随时间逐步调整。只有一次通过的任务完成会加分。QA 失败、Reviewer 驳回和转给更高一级的 developer 会降低该 developer 的 weight；所有者推翻 QA 失败时，投 FAILED 的 QA 级别会被扣分。QA 通过和 Reviewer 批准不改变 weight。vendors 则更新各自的 scorecard，因此两者不会互相影响。

### QA weighted voting

- QA 不再要求 unanimous agreement。每个 level 的 vote 按其 trust weight 加权；weighted ratio 达到 `qa_vote_threshold`（默认 `0.6`）时 run 通过。无论 vote 结果如何，test-command 的非零 exit code 仍会直接使 run 失败。
- 如果 weighted majority 覆盖少数 FAILED vote，该 dissent 会记录在 QA report 中，并作为第二次检查呈现给 Reviewer。如果 human 后续覆盖 QA failure，投了 FAILED 的 level(s) 会因 false positive 受到惩罚。

### Manager performance review

- 每次 run 结束时，Manager 根据该次 run 的 telemetry 提议小幅（±`weight_adjustment_max_delta`，默认 `0.3`）weight adjustments，限制在合法范围内并自动写回 config。Vendor scorecards 仅供参考，不会被此 review 修改。

### Daily roster

- 在为 task staffing 前，Manager 会读取 today's roster：哪些 internal staff roles online（Ollama 是否可访问）、哪些 vendors available，以及每个角色当前的 weight 或 rating。
- 如果 assigned level offline，task 会自动 reassigned 到最近的 available level；在其他条件相同时，优先选择 weight/rating 较高者。

### Vendor firefighting

- 当 internal staff 持续难以完成 task（revisions 即将耗尽、trust weight 已降得过低，或 Ollama 不可访问）时，系统会从 `backend_escalation_path` 中，挑选出 Developer role 的 `role_model_routes` 所包含、rating 最佳的 available vendor，自动将 task 交给其进行 firefighting。仅有 Ollama routes 的 role 则保留 task。这是 deterministic decision，不会进行额外的 model call。

### Internal company memory (brain)

- Owner decision（`brain remember`、`review revise --reason … --remember`）会放进 `[ROLE_MEMORY]` 区块，注入该 role family 每个 backend 的 system prompt（包括 codex、agy、ollama 和 gpt 等 vendor）。写入时会按该家族路由中最严格的 backend 检查字符预算（ollama 2000、codex 和 agy 6000），过长的 decision 会被拒绝，不会被截断。把配置中的 `role_memory_enabled` 设为 `false` 即可停止注入。
- 旧的 `memories` 表（`brain search`、`brain prune`）不再注入任何 prompt。
- 每记录一次尝试，就会重写 `.ai-company-*/` 中的 `memory_report.md`（指标与基准进度，从 `brain.db` 计算，不经过模型）。GUI 的报告区会显示它，开始新 run 时也会保留。
- `brain-training.db` 与 `brain.db` 放在一起，保存一次 run 的模型调用：角色、实际后端、实际回答的模型、成败，以及 system prompt、prompt 和输出文本（相同内容只存一份）。只保留最近 20 个 run。它不会被交付，也不计入批准基线，但可能包含文件内容和密钥：请把 `brain.db*` 和 `brain-training.db*` 加入项目的 `.gitignore`，避免手动 `git add -A` 把它们提交进去。
- `role_memories` 里学到的记忆只来自有关卡的检讨：Developer 重复失败或负面事件会排入队列，下一次尝试向唯一的 `memory_retro_<family>` 路由要最多 3 条。每条都由代码把关（提醒只限 Developer、每个 trigger key 最多一条、最多 300 字符、不能含 prompt 标记、要和触发事件有共同的词、不能和既有记忆近似）后才以试用（trial）写入；QA、Reviewer、Architect 的记忆要等 `brain approve`。事件记录（`memory_events`）只由固定的 code hooks 写入。
- 达到基准（记录 20 次尝试，或设 `role_memory_baseline_override`）后，`[ROLE_MEMORY]` 区块也会带学到的记忆：最多 3 条 active 或 trial 的 Developer 提醒（trial 最多一条），条件是 trigger 文件和任务重叠，或 trigger key 在这次尝试已失败过；另加一条和任务或需求相符的 active 或 trial 经验。预算不够时先拿掉学到的记忆（经验、再 trial 提醒、再 active 提醒），报告会列出来。每条注入的学到记忆在每次尝试依第一次注入后的事件评一次：注入至少 3 次且有帮助比没帮助多 2 次就转为 active；没帮助领先 2 次，或试用注入 6 次仍未转正，就退休。`brain restore <id>` 让退休的记忆重新试用。

### New CLI commands

| Command                                                                 | Description                                                                                                                 |
| ----------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------- |
| `weights`                                                               | 显示当前 internal staff trust weights                                                                                       |
| `weights set <role> <level> <value>`                                    | 手动覆盖一个 weight                                                                                                         |
| `roster`                                                                | 显示今天可用的 RD/QA roles（staff 和 vendors）                                                                              |
| `vendors`                                                               | 显示 paid-vendor scorecard                                                                                                  |
| `brain search <query>`                                                  | 搜索 internal company memory                                                                                                |
| `brain prune [--keep N]`                                                | 清理旧 memory，仅保留最近的 N 条                                                                                            |
| `brain report [--runs N]`                                               | 显示最近 N 次尝试的角色记忆指标与基准进度                                                                                   |
| `brain list [--role R] [--kind K] [--status S] [--all] [--enforceable]` | 每行列出一条角色记忆；已退役的默认隐藏，加 `--all` 或 `--status` 才显示; `--enforceable`: 只列有 trigger key 的 active 提醒 |
| `brain show <id>`                                                       | 显示单条角色记忆的来源事件、注入记录与退役原因                                                                              |
| `brain remember [--role R] [--kind K] [--replace ID] <text>`            | 保存一条 owner decision（`--role` 为家族或 `all`；`--kind` 为 `decision` 或 `expertise`）；`--replace ID` 改写已有的一条    |
| `brain forget <id>`                                                     | 删除 owner decision，或把学到的记忆以原因 `owner` 退役                                                                      |
| `brain approve <id>`                                                    | 核准学到的 QA/Reviewer/Architect 记忆，让它开始试用                                                                         |
| `brain restore <id>`                                                    | 让退休的学到记忆重新试用，计数归零                                                                                          |
| `brain enforce <id>`                                                    | 为有 trigger key 的 active 提醒发起普通需求，要求新增测试或 lint 规则；已有运行中的工作时打印需求内容，退出码 1             |
| `staff report`                                                          | 显示员工接手比例、成绩、升迁候选、试用期报告，以及 `brain.db` 记录的员工升迁                                                |
| `staff promote <developer_middle\|developer_senior> --model M`          | 把该 developer 级别改派给已安装的 Ollama 模型 `M`，并记录下来；`M` 不是该级别的升迁候选时会给出警告，但仍会生效             |
| `staff revert <id> [--force]`                                           | 把该角色的配置恢复为升迁前                                                                                                  |

### New configuration keys

`worker_weights`、`qa_vote_threshold`、`weight_adjustment_max_delta`、`vendor_scores`、`vendor_hire_min_jobs`、`brain_db`、`fixed_route_order`、`staff_promotion_min_tasks`、`staff_promotion_min_first_pass`、`staff_promotion_max_handoff`（默认值请参阅 `orchestrator/core/config.py`）。`fixed_route_order` 列出 router 永远不重排后端顺序的角色：这些角色按 `role_model_routes` 的配置顺序尝试。router 仍会在 Ollama 模型中挑选，可选范围由 `role_model_tiers` 决定。`staff promote` 也会把角色加进这个列表。升迁后，这个角色在 token 或额度失败时不会换成其他 Ollama 模型，外包备援靠路由上的 agy。升迁后用 `set-backend` 改过这个角色时，`staff revert` 会拒绝并列出差异，确认后加 `--force` 才写回。

## Tests and verification

从 repository root 安装测试依赖并运行可用检查：

```bash
python3 -m pip install requests pytest
python3 -m pytest -q
python3 -m pytest -q test_orchestrator.py
python3 -m pytest -q test_orchestrator.py::test_initialized_orchestrator_fixture_loads_temp_config_and_state
python3 verify_alignment.py
git diff --check
```

测试使用 mocks、fixtures 和 temporary directories，不需要外部 AI 认证。pytest 成功时退出码为 `0`；`git diff --check` 可检查基本空白问题。

真实 workflow 执行仍需要选定的 backend CLI 和登录状态、可访问的 `ollama` role 所需 Ollama server，以及 `use_worktree` 为 true 时的 Git worktree 支持。目标项目需要其他测试时，可在 `.ai-company-*/config.json` 中通过 `test_command` 修改 test command。

## Scope and limitations

- Specialist selection is dynamic; no CLI command forces RA or Sales for a task.
- AGY auto selectors require `agy models` to succeed; explicit model IDs stay pinned.
- `set-backend` supports only the documented roles and backend values.
- `reset --state` 仅接受已知的 workflow states；未知值会以错误退出，且不会更改任何内容。
- AI workflow commands 可能修改目标项目的 Git worktree，并可能产生 provider 使用费用。

## Future Direction

This project aims to evolve from a deterministic multi-agent orchestration framework into an AI organization simulator capable of dynamically forming engineering teams, allocating responsibilities, and governing autonomous collaboration.

## 许可证

本项目采用 [Apache License 2.0](LICENSE) 许可证。
