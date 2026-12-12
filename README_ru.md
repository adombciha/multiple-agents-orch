# Multi-Agent Orchestrator

[English](README.md) | [繁體中文](README_zh-TW.md) | [日本語](README_ja.md) | [简体中文](README_zh-CN.md) | [Русский](README_ru.md)

Рабочий процесс разработки на Python с несколькими агентами и детерминированной машиной состояний для планирования, реализации, QA, проверки кода и итогового отчёта.

## Системные требования и установка

Выполняйте эти команды из оболочки. Для рабочего процесса Git worktree по умолчанию нужен Git; проект требует Python 3. Проект использует `requests` и `litellm`, а тесты также используют `pytest`.

```bash
git clone https://github.com/adombciha/multiple-agents-orch.git
cd multiple-agents-orch
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python orchestrator.py --help
```

Последняя команда проверяет загрузку CLI. Она не подключается к AI backend и не создаёт worktree. Опции `--version` нет.

Для запуска AI workflow установите и авторизуйте выбранный CLI backend (`codex` или `agy`) либо запустите Ollama для роли `ollama`. Устанавливайте `use_worktree` в `false` только если изоляция Git worktree недоступна или не нужна.

## Workflow и файлы

`start` сохраняет запрос и сбрасывает состояние в `PLANNING`. Обычный поток состояний:

```text
PLANNING → DEVELOPING_PLAN → REVIEWING_PLAN → IMPLEMENTING
→ TESTING → REVIEWING_CODE → WAITING_FOR_DELIVERY → COMPLETED
```

PM анализирует требования и при необходимости привлекает специалистов. Их вывод передаётся Architect для проверки плана. RD реализует задачи, QA запускает настроенную команду тестов и сообщает результаты, Reviewer оценивает требования, план, тесты, выводы специалистов и Git diff, а Assistant после завершения создаёт `CHANGELOG.md`.

`init` создаёт каталог запуска: в Git-репозитории `.ai-company-<folder>-<branch>/` (например, `.ai-company-myapp-main/` для папки `myapp` в ветке `main`; символы вне `A-Za-z0-9._-` заменяются на `-`), вне Git — `.ai-company/`. Переключение ветки выбирает другой каталог. `init` выводит точные пути (`Created config: …`), а `ls -d .ai-company*` их перечисляет. Он включает `config.json`, `state.json`, `request.md`, `requirements.json`, созданный для людей файл `requirements.md`, `implementation_plan.md`, `action_items.json`, выводы агентов, `test_results.txt`, `qa_report.md`, `reviewer_output.json`, `reviewer_output.md`, `specialist_reviews.md`, `human_report.md` и `final_report.md`. Для обмена между машинами по возможности используется JSON, а человекочитаемый вывод записывается в Markdown.

## Конфигурация

Run `python3 orchestrator.py init` before editing `.ai-company-*/config.json`. Missing keys use the defaults in `orchestrator/core/config.py`.

| Key                                                                     | Purpose and default behavior                                                                                                                        |
| ----------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------- |
| `ollama_url`, `ollama_model`                                            | Ollama endpoint and default model (`auto`, `gemma4:latest`).                                                                                        |
| `test_command`, `max_revisions`                                         | QA command and automatic plan/code revision limit; defaults are `python3 -m pytest -q` and `2`.                                                     |
| `max_plan_escalations`                                                  | Сколько раз Manager может перепланировать работу после исчерпания code revisions, прежде чем приостановить процесс для владельца; по умолчанию `1`. |
| `backends`                                                              | Backend assigned to roles.                                                                                                                          |
| `model_tiers`, `role_models`, `role_model_backends`, `role_model_tiers` | Model lists and per-role model/backend routing.                                                                                                     |
| `use_ponytail`, `use_worktree`                                          | Minimalist prompting and Git-worktree isolation; both default to `false` and `true` respectively.                                                   |
| `backend_escalation_path`, `staffing_limits`                            | Backend escalation and RD/QA staffing limits.                                                                                                       |
| `telemetry_enabled`, `llm_usage_log`                                    | LiteLLM token metadata logging and JSONL path; defaults to `llm_usage.jsonl` in the workflow directory and does not store prompts or outputs.       |

По умолчанию `ollama_url: "auto"` сначала проверяет loopback, затем определяет и проверяет текущий шлюз Windows/WSL. Адрес хранится только в памяти; сбой соединения очищает его и кеш моделей для повторного обнаружения. Прерванный запрос инференса автоматически не повторяется. Явно заданный URL сохраняет свой адрес назначения.

```bash
python3 orchestrator.py set-ollama-url auto
```

## Automatic model selection

Codex `auto` uses the installed CLI's recommended model. AGY `auto:gemini-neon-medium` reads `agy models`, selects the newest listed Gemini Neon Medium, and caches the list for 5 minutes. For each call, the D3 router may rank the family's low, medium and high versions and pick another effort; if the router gives no ranking, the selector's own effort is used, or the nearest lower listed effort when it is missing (the nearest higher one if no lower effort is listed). Other selectors include `auto:gemini-neon-low`, `auto:gemini-hydrogen-medium`, `auto:claude-sonnet-medium`, and `auto:claude-opus-medium`. Any AGY model ID listed by `agy models` can also be pinned explicitly, including Gemini Neon, Gemini Hydrogen, Claude Sonnet, and Claude Opus. An explicit ID stays pinned. Claude models are available through AGY; the separate Claude Code backend and Grok backend are removed.

```bash
agy models
```

### Динамическая маршрутизация моделей

Для локального выполнения через Ollama модель `d3:4b` используется только как маршрутизатор решений через endpoint Ollama `/v1/systemone` (она не выполняет задачи через `/api/chat`).

- **Обнаружение моделей**: установленные модели динамически определяются через `/api/tags` настроенного endpoint Ollama. Модели не загружаются и не удаляются автоматически.
- **Конфиденциальность**: маршрутизатор получает только роль, краткое описание задачи и сведения о кандидатах; полный task prompt ему не передаётся.
- **Проверка и fallback**: проверяются выбор, confidence и вероятности для всех установленных кандидатов; локальные модели вызываются в порядке убывания вероятности. Низкая confidence записывается в журнал, но не отменяет допустимое ранжирование. Если endpoint или маршрутизатор недоступен либо ответ недопустим, используется фиксированный порядок локальных моделей.
- **Выбор облачной модели во время выполнения**: D3 также ранжирует настроенные backend для каждой задачи. Модели Codex `auto` и поддерживаемые уровни рассуждения берутся из `codex debug models`, кандидаты AGY `auto:*` — из `agy models`. Локальному маршрутизатору передаётся только краткое описание задачи. Явно заданные модели остаются неизменными; при сбое обнаружения или оценки сохраняются прежний порядок маршрутов и поведение auto.

## Автоматическая и человеческая проверка

Автоматическая проверка и проверка владельцем используют разные имена результатов и переходы.

| Producer  | Result        | Effect                                                                                                                                                                                                                                 |
| --------- | ------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| QA        | `PASSED`      | Continue from `TESTING` to `REVIEWING_CODE`.                                                                                                                                                                                           |
| QA        | `FAILED`      | Создать QA fix task и вернуться в `IMPLEMENTING`; при `max_revisions` вернуться в `DEVELOPING_PLAN` для перепланирования Manager (до `max_plan_escalations`, по умолчанию `1`); после этого приостановить в `WAITING_FOR_OWNER`.       |
| Reviewer  | `APPROVED`    | Continue to completion.                                                                                                                                                                                                                |
| Reviewer  | `REJECTED`    | Создать reviewer fix task и вернуться в `IMPLEMENTING`; при `max_revisions` вернуться в `DEVELOPING_PLAN` для перепланирования Manager (до `max_plan_escalations`, по умолчанию `1`); после этого приостановить в `WAITING_FOR_OWNER`. |
| Architect | plan revision | План исправляется до `max_revisions`, затем процесс переходит в `WAITING_FOR_OWNER` и ждёт явного решения владельца.                                                                                                                   |

`max_revisions` по умолчанию равен `2`, но фактическое значение определяется текущим `.ai-company-*/config.json`. Ошибки QA и Reviewer увеличивают `code_revisions`. Когда QA или Reviewer исчерпывает `max_revisions`, либо Developer повторяет одну и ту же ошибку 3 раза или исчерпывает лимит вызовов на задачу, workflow сбрасывает `code_revisions` и `plan_revisions` в `0` и возвращается в `DEVELOPING_PLAN` для перепланирования Manager (до `max_plan_escalations` раз, по умолчанию `1`); owner review создаётся только после использования всех перепланирований. Сбой AI backend, ненулевой код завершения test-command или другая ошибка команды является execution failure. Это не то же самое, что явное решение владельца `reject`.

In `WAITING_FOR_OWNER`, use `approve` or `review`:

| Decision | Meaning                              | Next behavior                                                                                                                              |
| -------- | ------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------ |
| `pass`   | Accept the saved passing path.       | Resume at the recorded `pass_state`, then optionally continue with `--run`.                                                                |
| `revise` | Request another implementation pass. | Increment `code_revisions`, add `HUMAN-REVIEW-N`, and move to `IMPLEMENTING`; it is not blocked by the previous automatic retry threshold. |
| `reject` | Reject this workflow result.         | Move to `FAILED`; normal execution stops.                                                                                                  |

`approve` is the shortcut for the paused passing path. Successful `review` output is identifiable as:

```text
Human review '<decision>' recorded; workflow moved to <STATE>.
```

Use `python3 orchestrator.py status` to see the current state and revision counts. `--run` continues the loop only when the selected decision leaves a runnable workflow; it does not run after `reject`.

## Надёжная работа и восстановление

`python3 orchestrator.py pause` останавливает процесс после шага; `python3 orchestrator.py deliver` показывает снимок для доставки. Команда верхнего уровня `python3 orchestrator.py reject` очищает worktree и возвращает к планированию. Она отличается от `review reject`, завершающей процесс; обе требуют явного решения.

Первая строка ответа QA должна быть `QA_STATUS: PASSED` или `QA_STATUS: FAILED`. Отказ должен содержать свидетельство ошибки и требуемое исправление. Некорректный ответ получает одну попытку исправления, затем процесс приостанавливается с источником `QA_RESPONSE`. Продолжение повторяет `TESTING`, не создавая задачу исправления и не снижая оценку Developer. Ненулевой код завершения тестов по-прежнему запрещает успешный результат.

GUI предлагает действия по текущему состоянию: исправление по замечаниям, явное принятие результата, повтор текущей задачи или остановку после шага. Очистка отказавших маршрутов требует отдельного подтверждения и может расходовать дополнительные токены. После принятия операции подготовка может продолжаться в фоне; перед повтором проверьте состояние и ошибку. Для доставки сначала просмотрите изменения Git, затем подтвердите их второй раз. Обычное продолжение не выполняет слияние.

Замечания Architect／Manager сохраняются при перезапуске до успешного сохранения нового плана, независимо от счётчика попыток. Если перезагрузка `config.json` или состояния завершается ошибкой между шагами (например, конфигурация была испорчена во время выполнения), `run` приостанавливается в `WAITING_FOR_OWNER` и записывает ошибку в `human_report.md`; исправьте её и используйте `continue`.

```bash
python3 orchestrator.py gui
python3 orchestrator.py status
python3 orchestrator.py continue --clear-route-failures
```

См. [операции GUI](docs/chairman-gui.md) и [состояния процесса](docs/workflow-fsm.md). `python3 verify_alignment.py` проверяет общие исполняемые примеры, блоки кода, локальные／общие ссылки и список команд в справочной таблице CLI, но не смысл перевода и не доступность внешних URL. Офлайн CI проверяет временные Git worktree и реальную доставку на Python 3.12／3.13. Совместимость реальных моделей проверяется отдельно.

## Справочник CLI

Выполните `python3 orchestrator.py --help`, чтобы получить список команд. Every command below is run from the repository root; commands other than `init`, `start`, and `--help` require an initialized `.ai-company-*/` directory (the run directory described above).

| Command       | Syntax                                                                                                                                                                       | Required arguments                                                                               | Optional arguments / defaults                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   | Output, prerequisites, and example                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| ------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Help          | `python3 orchestrator.py --help`                                                                                                                                             | None                                                                                             | `-h`, `--help`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  | Prints commands and exits. `python3 orchestrator.py --help`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `init`        | `python3 orchestrator.py init`                                                                                                                                               | None                                                                                             | None                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            | Creates `.ai-company-*/config.json` and state files. `python3 orchestrator.py init`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `start`       | `python3 orchestrator.py start <prompt> [--image PATH] [--research]`                                                                                                         | `prompt`: development request                                                                    | `--image PATH`: путь к скриншоту или макету для визуальной проверки UI/UX, можно повторять; `--research`: только исследование Sales и RA, роли доставки кода пропускаются, запуск завершается без доставки через Git                                                                                                                                                                                                                                                                                                                                                                                                                            | Initializes, saves the request, resets to `PLANNING`; it does not run agents. `python3 orchestrator.py start "Add a command and tests"`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `step`        | `python3 orchestrator.py step`                                                                                                                                               | None                                                                                             | None                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            | Runs one state-machine step; selected AI CLIs, Ollama, and Git worktree support may be needed. `python3 orchestrator.py step`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `run`         | `python3 orchestrator.py run`                                                                                                                                                | None                                                                                             | None                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            | Runs until `COMPLETED`, `WAITING_FOR_OWNER`, or `FAILED`. Если последний шаг запуска, только что достигшего `COMPLETED`, завершается ошибкой, выводится `Could not finish the completed run: ...` и процесс завершается с кодом 1; устраните причину и запустите снова (`continue` не принимает завершённый запуск). `python3 orchestrator.py run`                                                                                                                                                                                                                                                                                                                        |
| `continue`    | `python3 orchestrator.py continue [--clear-route-failures]`                                                                                                                  | None                                                                                             | `--clear-route-failures`: очистить кешированные временные и contract-сбои маршрутов для активной задачи перед продолжением (может потребовать дополнительных токенов)                                                                                                                                                                                                                                                                                                                                                                                                                                                                           | Автоматически возобновляет работу по уже принятому решению approve/revise. Отклоняет запуски в `COMPLETED` и `FAILED` (`Workflow cannot be continued from its terminal state.`), а также запуск, ожидающий delivery: для него preview показывает `deliver`. `python3 orchestrator.py continue`                                                                                                                                                                                                                                                                                                                                                                            |
| `pause`       | `python3 orchestrator.py pause [--cancel] [--cancel-model]`                                                                                                                  | None                                                                                             | `--cancel`: отменить ожидающий запрос паузы; `--cancel-model`: отменить текущий вызов модели CLI и приостановить (нельзя сочетать с `--cancel`)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 | Запрашивает паузу после текущего шага workflow; не прерывает активный вызов модели, если не указан `--cancel-model`. `python3 orchestrator.py pause`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `deliver`     | `python3 orchestrator.py deliver [--confirm TOKEN] [--verify CRITERION STATUS] [--revise CRITERION] [--snapshot ID] [--reason TEXT]`                                         | None                                                                                             | `--confirm TOKEN`: подтвердить ранее показанный preview; `--verify CRITERION STATUS`: записать результат ручной приёмки (`passed` или `failed`) для критерия; `--revise CRITERION`: запросить доработку критерия, можно повторять; `--snapshot ID`: ID снимка, показанный для проверки или доработки; `--reason TEXT`: наблюдаемые доказательства, инструкции по доработке или причина принять ожидающие критерии. `--confirm`, `--verify` и `--revise` взаимно исключают друг друга                                                                                                                                                            | Без token показывает и сохраняет текущий Git preview. С показанным token повторно проверяет актуальность и выполняет merge; после изменения содержимого нужны новый preview и подтверждение. `python3 orchestrator.py deliver --confirm 0123456789ab`                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `gui`         | `python3 orchestrator.py gui [--port PORT]`                                                                                                                                  | None                                                                                             | `--port`: по умолчанию `gui_port`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               | Запускает dashboard, который принимает только same-origin запросы (проверка `Host`/`Origin`, а также CSRF cookie и header для `POST`), привязан только к `127.0.0.1`. `python3 orchestrator.py gui`                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `status`      | `python3 orchestrator.py status`                                                                                                                                             | None                                                                                             | None                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            | Prints state, revision counters, selected backends, test command, and action items. `python3 orchestrator.py status`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `approve`     | `python3 orchestrator.py approve [--run] [--clear-route-failures]`                                                                                                           | None                                                                                             | `--run`: продолжить после approval; по умолчанию off. `--clear-route-failures`: очистить кешированные временные и contract-сбои маршрутов для активной задачи перед approval (может потребовать дополнительных токенов)                                                                                                                                                                                                                                                                                                                                                                                                                         | Only valid in `WAITING_FOR_OWNER`; resumes at recorded state. `python3 orchestrator.py approve --run`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `review`      | `python3 orchestrator.py review {pass,revise,reject,preview-plan,preview-existing,accept-existing} [--reason TEXT] [--snapshot ID] [--run] [--reset-revisions] [--remember]` | `decision`: `pass`, `revise`, `reject`, `preview-plan`, `preview-existing`, or `accept-existing` | `--reason TEXT`: plan feedback для `revise` (для других decision отклоняется). `--snapshot ID`: snapshot ID, показанный `preview-existing`, для `accept-existing`. `--run`: продолжить после `pass`, `revise` или `accept-existing`; по умолчанию off. `--reset-revisions`: с `revise` на паузах не из Architect/Manager сначала очищает счётчик code revisions, чтобы auto-revise loop получил новый бюджет `max_revisions`, а не сразу снова приостановился; сохраняет текущий worktree и tasks, в отличие от `reset`; `--remember`: вместе с `revise --reason` дополнительно сохраняет причину как решение владельца для семейства `manager` | Только в `WAITING_FOR_OWNER`. `preview-plan` выводит предлагаемые acceptance criteria, пока ожидается утверждение плана; `preview-existing` показывает существующие изменения и snapshot ID; `accept-existing --snapshot ID` принимает их. Если пауза пришла от Architect или Manager, `revise` отзывает implementation approval, направляет feedback обратно на plan revision и сбрасывает счётчик plan revisions в 0 вместо доработки кода. Обратите внимание: это решение `reject` переводит run в `FAILED` (терминальное состояние) — это другое действие, чем команда верхнего уровня `reject` ниже. `python3 orchestrator.py review revise --run --reset-revisions` |
| `reject`      | `python3 orchestrator.py reject [--run]`                                                                                                                                     | None                                                                                             | `--run`: продолжить после reject; по умолчанию off                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              | Возвращает весь проект в `PLANNING`, но **сохраняет request prompt**, поэтому планирование повторяется по тому же запросу и вводить его заново не нужно. Грязное worktree или неслитая ветка сначала копируются в `.ai-company-archive/`, а затем удаляются, так же как при `reset`. Работает из любого state, не только из `WAITING_FOR_OWNER`. `python3 orchestrator.py reject --run`                                                                                                                                                                                                                                                                                   |
| `reset`       | `python3 orchestrator.py reset [--state STATE]`                                                                                                                              | None                                                                                             | `--state STATE`; по умолчанию `PLANNING`, должно быть известным состоянием workflow (например, `PLANNING`, `IMPLEMENTING`); другие значения отклоняются до какого-либо сброса                                                                                                                                                                                                                                                                                                                                                                                                                                                                   | Clears revision/runtime routing data, removes the worktree without merging it, and stores the selected state. `python3 orchestrator.py reset --state DEVELOPING_PLAN`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `set-backend` | `python3 orchestrator.py set-backend <role> <backend>`                                                                                                                       | `role`, `backend`                                                                                | None                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            | Updates `backends` in config and sets the role's `role_model_routes` to the chosen backend only (existing routes on that backend keep their pinned model), so D3 and fallback routes cannot send the call to another backend. Roles: `manager`, `architect`, `developer`, `reviewer`, `qa`, `assistant`, `ra`, `security`, `sales`, `sre`, `devops`, `uiux`, `uiux_visual_review`, `fae`, `integration`. Backends: `ollama`, `codex`, `agy`. `developer` and `qa` update their senior/middle/junior routes. `python3 orchestrator.py set-backend reviewer agy`                                                                                                            |

Each subcommand also supports `--help`, for example `python3 orchestrator.py review --help`. Invalid role/backend/decision values are rejected by argparse. `status`, `approve`, `review`, `reset`, `set-backend`, `weights`, `roster`, `vendors`, and `brain` report that initialization is required when `.ai-company-*/` is absent; `approve` and `review` also reject states other than `WAITING_FOR_OWNER`. Отказы по состоянию, отсутствие `.ai-company-*/` (или неверный snapshot статуса) для `status`, `approve`, `review`, `continue`, `reject`, `reset`, `set-backend`, `weights`, `roster`, `vendors` или `brain`, неверный `start --image`, значение `weights set` вне допустимого диапазона и `brain` без подкоманды завершаются с кодом 1. Если команда, которой нужна блокировка выполнения, заблокирована другой командой (`Another command is running: ...`) или завершается ошибкой выполнения (например, `continue` отклонена), она выводит причину без трассировки и завершается с кодом 1. `python3 -m orchestrator.main` возвращает тот же код выхода, что и `orchestrator.py`.

### Common CLI sequences

Minimal local setup and a task:

```bash
python3 orchestrator.py init
python3 orchestrator.py start "Add contact search and tests"
python3 orchestrator.py step
python3 orchestrator.py status
```

Run the normal automated workflow (requires the configured backends and, by default, Git):

```bash
python3 orchestrator.py run
```

Set a supported backend or select an AGY model before running the workflow:

```bash
python3 orchestrator.py init
python3 orchestrator.py set-backend reviewer agy
# Edit .ai-company-*/config.json to pin role_model_routes.ra[0][1] if needed.
agy models
```

Resolve a paused review:

```bash
python3 orchestrator.py review pass --run
python3 orchestrator.py review revise --run
python3 orchestrator.py review reject
```

## Автоматическое взвешивание и ролевой штат

Система управляет внутренними сотрудниками (Ollama) и платными поставщиками (Codex, Agy), корректируя доверительные веса на основе результатов.

### Сотрудники и поставщики

- **Внутренние сотрудники**: роли `developer_senior/middle/junior` и `qa_senior/middle/junior`, направленные в backend `ollama`, считаются бесплатными долгосрочными сотрудниками с накапливаемым доверительным весом (`worker_weights`).
- **Платные поставщики**: CLI backend `codex` и `agy` отслеживаются отдельно в `vendor_scores`.

### Доверительные веса и события оценки

- Для каждой комбинации роли (`rd`/`qa`) и уровня (`senior`/`middle`/`junior`) задаётся доверительный вес от `0.2` до `3.0`, по умолчанию используются значения из `worker_weights`.
- Завершение задания, успешный или неуспешный QA, а также события одобрения или отклонения Reviewer запускают обновление EWMA (экспоненциально взвешенного скользящего среднего), постепенно изменяющее вес; для поставщиков вместо этого обновляется собственная карточка, поэтому эти показатели не влияют друг на друга.

### Взвешенное голосование QA

- QA больше не требует единогласия. Голос каждого уровня взвешивается его доверительным весом; запуск считается успешным, когда взвешенное соотношение достигает `qa_vote_threshold` (по умолчанию `0.6`). Ненулевой код выхода команды тестов по-прежнему безусловно означает сбой запуска, независимо от голосования.
- Если взвешенное большинство переопределяет меньшинство с голосом FAILED, это разногласие записывается в отчёт QA и передаётся Reviewer для дополнительной проверки. Если человек впоследствии отменяет неуспешное решение QA, проголосовавший FAILED уровень (или уровни) получает штраф за ложноположительный результат.

### Оценка работы Manager

- В конце каждого запуска Manager предлагает небольшие корректировки весов (±`weight_adjustment_max_delta`, по умолчанию `0.3`) на основе телеметрии этого запуска; значения ограничиваются допустимым диапазоном и автоматически записываются обратно в конфигурацию. Карточки поставщиков имеют только информационный характер и этой проверкой не изменяются.

### Ежедневный состав

- Перед назначением задания Manager читает состав на сегодня: какие роли внутренних сотрудников доступны (доступен ли Ollama), какие поставщики доступны, а также текущий вес или рейтинг каждого из них.
- Если назначенный уровень недоступен, задание автоматически передаётся ближайшему доступному уровню; при прочих равных предпочтение отдаётся более высокому весу или рейтингу.

### Срочная помощь поставщиков

- Если внутренние сотрудники продолжают испытывать трудности с заданием (заканчиваются попытки исправления, доверительный вес опустился слишком низко или Ollama недоступен), система автоматически передаёт задание лучшему доступному поставщику из `backend_escalation_path`, который содержится в `role_model_routes` роли Developer, для срочного решения. Роль, у которой есть только маршруты Ollama, сохраняет задание. Это детерминированное решение, а не отдельный вызов модели.

### Внутренняя память компании (мозг)

- Решения владельца (`brain remember`, `review revise --reason … --remember`) помещаются в блок `[ROLE_MEMORY]` в системном промпте каждого backend этого семейства ролей (включая vendor: codex, agy, ollama и gpt). При записи решение проверяется по лимиту символов самого строгого backend в маршрутах семейства (ollama 2000, codex и agy 6000): слишком длинное решение отклоняется, а не обрезается. Чтобы отключить внедрение, задайте в конфигурации `role_memory_enabled` равным `false`.
- Устаревшая таблица `memories` (`brain search`, `brain prune`) больше не внедряется ни в один промпт.
- После каждой записанной попытки `memory_report.md` в `.ai-company-*/` перезаписывается (метрики и прогресс базового периода, считаются из `brain.db` без вызова модели). GUI показывает его среди отчётов, при старте нового run файл сохраняется.
- `brain-training.db` лежит рядом с `brain.db` и хранит вызовы модели в run: роль, фактический backend, ответившую модель, успех или ошибку, а также тексты системного промпта, промпта и ответа (одинаковый текст хранится один раз). Сохраняются только 20 последних run. Файл никогда не поставляется и не входит в базовый снимок одобрения, но может содержать содержимое файлов и секреты: добавьте `brain.db*` и `brain-training.db*` в `.gitignore` проекта, чтобы ручной `git add -A` не закоммитил их.
- Выученные записи в `role_memories` появляются только из ретроспектив с проверками: повторный сбой Developer или негативное событие ставит ретроспективу в очередь, и следующая попытка запрашивает у единственного маршрута `memory_retro_<family>` не более 3 записей. Код проверяет каждую (lesson только для Developer и не более одного на каждый trigger key, не длиннее 300 символов, без маркеров промпта, с общим словом из событий-триггеров, без почти-дубликатов) и записывает её на испытание (trial); записи QA, Reviewer и Architect ждут `brain approve`. Журнал событий (`memory_events`) пишут только фиксированные хуки кода.
- После базовой линии (20 записанных попыток или `role_memory_baseline_override`) блок `[ROLE_MEMORY]` несёт и выученные записи: до 3 активных или пробных (trial) уроков Developer (не более одного trial), чьи trigger-файлы пересекаются с задачей или чей trigger key уже падал в этой попытке, и одну активную или пробную запись опыта, подходящую к задаче или запросу. Если бюджета не хватает, сначала выпадают выученные записи (опыт, затем trial-уроки, затем активные), и отчёт их перечисляет. Каждая внедрённая выученная запись оценивается раз за попытку по событиям после её первого внедрения: она становится активной после не менее 3 внедрений, если «помогла» на 2 больше, чем «не помогла», и уходит в отставку, если «не помогла» опережает на 2 или после 6 внедрений на испытании. `brain restore <id>` возвращает отставленную запись на испытание.

### Новые команды CLI

| Команда                                                                 | Описание                                                                                                                                                     |
| ----------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `weights`                                                               | Показать текущие доверительные веса внутренних сотрудников                                                                                                   |
| `weights set <role> <level> <value>`                                    | Вручную переопределить вес                                                                                                                                   |
| `roster`                                                                | Показать доступные сегодня роли RD/QA (сотрудники и поставщики)                                                                                              |
| `vendors`                                                               | Показать карточку платных поставщиков                                                                                                                        |
| `brain search <query>`                                                  | Выполнить поиск во внутренней памяти компании                                                                                                                |
| `brain prune [--keep N]`                                                | Удалить старые записи, оставив только последние N                                                                                                            |
| `brain report [--runs N]`                                               | Показать метрики памяти ролей и прогресс базового периода за последние N попыток                                                                             |
| `brain list [--role R] [--kind K] [--status S] [--all] [--enforceable]` | Показать записи памяти ролей по одной на строку; retired скрыты, пока не указан `--all` или `--status`; `--enforceable`: только активные уроки с trigger key |
| `brain show <id>`                                                       | Показать одну запись памяти роли: исходные события, внедрения и причину вывода из использования                                                              |
| `brain remember [--role R] [--kind K] [--replace ID] <text>`            | Сохранить решение владельца (`--role` — семейство или `all`; `--kind` — `decision` или `expertise`); `--replace ID` переписывает существующую запись         |
| `brain forget <id>`                                                     | Удалить решение владельца или вывести из использования выученную запись с причиной `owner`                                                                   |
| `brain approve <id>`                                                    | Одобрить выученную запись QA/Reviewer/Architect, чтобы началось её испытание                                                                                 |
| `brain restore <id>`                                                    | Вернуть отставленную выученную запись на испытание со сброшенными счётчиками                                                                                 |

### Новые ключи конфигурации

`worker_weights`, `qa_vote_threshold`, `weight_adjustment_max_delta`, `vendor_scores`, `vendor_hire_min_jobs`, `brain_db` (значения по умолчанию см. в `orchestrator/core/config.py`).

## Тесты и проверка

From the repository root, install test dependencies and run the available checks:

```bash
python3 -m pip install requests pytest
python3 -m pytest -q
python3 -m pytest -q test_orchestrator.py
python3 -m pytest -q test_orchestrator.py::test_initialized_orchestrator_fixture_loads_temp_config_and_state
python3 verify_alignment.py
git diff --check
```

Тесты используют mocks, fixtures и временные каталоги, поэтому внешняя AI авторизация не требуется. Успешный pytest завершается с кодом `0`; `git diff --check` проверяет пробелы.

Real workflow execution still needs the selected backend CLI and login, an accessible Ollama server for `ollama` roles, and Git worktree support when `use_worktree` is true. Test commands can be changed with `test_command` in `.ai-company-*/config.json` when the target project needs a different command.

## Область и ограничения

- Specialist selection is dynamic; no CLI command forces RA or Sales for a task.
- AGY auto selectors require `agy models` to succeed; explicit model IDs stay pinned.
- `set-backend` supports only the documented roles and backend values.
- `reset --state` принимает только известные состояния workflow; неизвестное значение завершается с ошибкой и ничего не меняет.
- AI workflow commands can modify the target project's Git worktree and can incur provider usage or charges.

## Дальнейшее развитие

Проект стремится развиться из детерминированной платформы оркестрации агентов в симулятор AI-организации, способный динамически формировать инженерные команды, распределять обязанности и управлять автономным сотрудничеством.
