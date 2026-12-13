## Why

Сейчас задачи выполняются вручную из той папки, где открыт opencode: PROKOP ведёт трекеры по проектам, но нет единой точки «дал задачу — получил результат» поверх всех проектов и сессий. Чтобы автономно управлять opencode, нужен кросс-проектный слой: он сам решает что/где/кем выполнять, поднимает headless-сессии в нужном проекте, собирает результаты и докладывает в трекер, а также исполняет периодические задачи даже без открытой сессии.

## What Changes

- Новый Python-модуль `src/prokop/orchestrator/` (ядро оркестратора):
  - `spawn.py` — запуск headless-сессии `opencode run --dir <проект> --agent <имя> --format json [--session X --continue|--fork]` через subprocess (список аргументов, CREATE_NO_WINDOW).
  - `collect.py` — построчный парсинг NDJSON-событий, извлечение финального `result`/`cost`/`tokens`/`sessionId`, таймауты по приоритету, retry с `--fork`.
  - `tasks.py` — реестр задач `orchestrator/tasks.json`: атомарная запись под файловой блокировкой, `create/get/update/list/take_next/claim/mark_*`, карантин битого файла.
  - `worker.py` — detached-исполнитель `python -m prokop.orchestrator.worker --task <id>`: NDJSON-лог, статусы `done`/`blocked`, отказ от повторного прогона.
  - `reporter.py` — отчётность в трекер в режимах `off`/`file`/`mcp` (MCP-контракт fin-memory: Accept+SSE+`Mcp-Session-Id`, статусы `active|waiting|done|blocked`, id из `OK: #<id>`), read-only зеркало.
  - `registry.py` (0.3.1) — реестр проектов и сессий: источник истины `opencode.db` (только чтение), обогащённый снимок `~/.prokop/registry.json` (атомарная перезапись).
  - `router.py` (0.3.1) — правила маршрутизации запроса на проект и агента (явное имя/путь/session_id → ключевые слова проекта → `#project:<alias>` → global).
  - `queue.py` / `sweeper.py` (0.3.1) — файловая очередь с семафором 2–3 параллельных spawn и поиск/убийство зависших процессов `opencode run`.
- Расширение `prokop_mcp.py` MCP-инструментами: `prokop_orchestrate` (async — `{task_id, status}`, `wait=true` не дольше 45 с) и `prokop_orchestrate_status` (статус/метрики/лог из `tasks.json`); в 0.3.1 — `prokop_orchestrate_list`, `prokop_registry_refresh`.
- Новый агент `~/.config/opencode/agent/orchestrator.md` (permission `prokop_*: allow`) и команда `/dispatch`.
- Расширение планировщика prokop (0.3.1): delivery-target `"opencode"` — Ticker ставит задачу в реестр и поднимает воркер вместо удержания headless-сессии внутри тика.
- Опционально (0.4.0): суточный лимит токенов `budget.py`, форсированный `--model`, runner-сессии через `--port`/`--attach`, отчёт `/report` по всем проектам.

## Capabilities

### New Capabilities

- `registry`: реестр проектов и сессий — синхронизация из `opencode.db`, обогащённый снимок `registry.json`, сканирование проектов-кандидатов, атомарная перезапись.
- `dispatch`: диспетчеризация задач — роутинг запроса на проект/агента, spawn headless-сессии, сбор JSON-результатов, таймауты/retry, очередь и семафор параллелизма, kill зависших процессов.
- `scheduler-orchestration`: расширение планировщика prokop — delivery-target `"opencode"` для заданий Ticker, запуск headless-сессий по расписанию, доставка результатов в `cron/outputs` и трекер.
- `tracker-reporting`: отчётность в трекеры `tasks.md` — строки `[~]` на старте и `[x]`/`[!]` по завершении с резюме результата, атомарная запись с блокировкой.

### Modified Capabilities

<!-- Greenfield: существующие спеки отсутствуют, изменений требований нет. -->

## Impact

- Новые файлы в `src/prokop/orchestrator/` и в `src/prokop/cron/` (executor.py), доработка `prokop_mcp.py`.
- Конфиг opencode: новый агент и команда в `~/.config/opencode/` (вне git), перезапуск opencode для применения.
- Реестр `~/.prokop/registry.json` — новое состояние на диске пользователя.
- Зависимости: используется существующий Python 3.11 + opencode CLI (npm). Новых внешних пакетов не требуется.
- Риски: кодировка/quoting путей на Windows, зависшие процессы, конкуренция с интерактивным TUI (общий `opencode.db`), расход токенов — обработаны в design.md и tasks.md.
