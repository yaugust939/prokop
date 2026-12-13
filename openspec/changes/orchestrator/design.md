## Context

Оркестратор — кросс-проектный слой поверх opencode для автономного выполнения задач в любом проекте и сессии. Существующее состояние:

- **opencode CLI 1.19.6** (npm, глобально) поддерживает headless-режим: `opencode run "<промпт>" --dir <путь> --agent <имя> --format json [--session X --continue|--fork] [--auto]`. Все сессии хранятся в одном SQLite `~/.local/share/opencode/opencode.db` (WAL); таблицы 1.19.6: `project`, `project_directory`, `session`, `session_v2`, `session_message`, `session_part`, `todo`, `permission`, `job` — **таблицы `session_input` нет**.
- **MCP-сервер prokop** (`~/.config/opencode/mcp-servers/prokop_mcp.py`) предоставляет `agent_turn`, `agent_schedule_job`, `agent_list_jobs`, `agent_run_ticker`, `agent_run_command`, `prokop_orchestrate`, `prokop_orchestrate_status`, `computer_use`. Ядро — пакет `src/prokop` (Python 3.11, asyncio).
- **Трекер-зеркало fin-memory** (`http://127.0.0.1:8771/s/fin-memory`, MCP поверх HTTP) — общий трекер `tasks.md`: требует `Accept: application/json, text/event-stream`, отдаёт SSE, держит `Mcp-Session-Id`, статусы `active|waiting|done|blocked`, id в тексте `OK: #<id> …`; в read-only варианте запись запрещена (`PROKOP_TRACKER_READONLY=1`).
- **Планировщик prokop** уже существует: `JobStore` (`~/.prokop/cron/jobs.json`, файловая блокировка), `Ticker.tick()` различает agent-задания и `no_agent`-скрипты.
- **PROKOP** — проектный диспетчер, ведёт трекеры `tasks.md` (глобальный `~/.prokop/tasks.md`, локальные по проектам). Формат строк: `- [статус] P<0..2> · <исполнитель> · <описание> (#id)`. проекты на дисках пользователя уже инициализированы.

Ограничение среды: Windows (quoting, кириллица в путях, кодировка JSON-вывода opencode — UTF-16 при редиректе PowerShell), интерактивный TUI может быть открыт одновременно с headless-вызовами.

## Goals / Non-Goals

**Goals:**
- Единая точка входа «дал задачу — получил результат» поверх всех проектов и сессий: из TUI (любая папка) и из headless-вызова.
- Автономная маршрутизация: запрос → проект → агент → headless-сессия → результат → трекер.
- Периодические задачи исполняются без открытой сессии opencode (через планировщик prokop + Windows Task Scheduler).
- Реестр проектов и сессий как единая картина состояния (источник истины `opencode.db`).
- Надёжность на Windows: таймауты, retry, kill зависших процессов, атомарная запись реестра и трекеров.

**Non-Goals:**
- Не заменяет PROKOP (проектный диспетчер остаётся как есть).
- Не управляет десктоп-приложением opencode (desktop-app) — это отдельная система.
- Не плодит второй планировщик — расширяется существующий Ticker prokop.
- Не вводит новых внешних зависимостей/Python-пакетов.
- Полный GUI-контроль и постоянный демон-раннер — вне скоупа (опционально на этапе 4).

## Decisions

### D1: Основной канал — headless-spawn, а не постоянный serve+attach
`opencode run --format json` запускается отдельным процессом под каждую задачу.

- *Рационально*: изоляция (зависший процесс убивается `taskkill /T /F`, не задевая остальное), параллельность (N задач = N процессов), сбор результата через финальное событие `result` (sessionId/cost/tokens/durationMs), минимальная интерференция с TUI. Континуитет сессий уже обеспечивает общий `opencode.db` (WAL) — холодный старт ~1–2 с.
- *Альтернатива (serve+attach)*: отвергнута как основной канал — нужен постоянный демон, один раннер = узкое место, падение сервера роняет attach-сессии, общий console со всеми сессиями. Остаётся опцией для редких длинных runner-сессий (этап 4).

### D2: Ядро — детерминированный Python-модуль + тонкий LLM-агент
Оркестратор = `src/prokop/orchestrator/` (`spawn`, `collect`, `tasks`, `worker`, `reporter`; в 0.3.1 добавляются `registry`, `router`, `queue`, `sweeper`) — вся механика детерминированная. LLM (агент `orchestrator`) отвечает только за неоднозначную маршрутизацию (1 уточняющий вопрос) и резюме результатов.

- *Рационально*: тестируемость, предсказуемость, дешёвая работа по расписанию (без LLM в цикле для тривиального).

### D3: Реестр — двухслойная модель (opencode.db + registry.json)
Источник истины — `opencode.db` (только чтение): фактическая схема 1.19.6 — `project`, `project_directory`, `session`/`session_v2` (в `session`: `id`, `project_id`, `directory`, `title`, `agent`, `model`, `cost`, `tokens_*`, `time_created`, `time_updated`), `session_message`, `session_part`. Таблицы `session_input` в 1.19.6 нет — сессии читаются из `session`. Обогащённый снимок — `~/.prokop/registry.json` (алиасы проектов, routing_keywords, статусы задач, PIDs). Синхронизация `registry.refresh()`: SELECT → diff → merge, перезапись atomic (tmp + `os.replace`). Оперативный реестр *исполняемых* задач живёт отдельно — `orchestrator/tasks.json` (см. D11).

- *Рационально*: не дублируем владение данными opencode; registry.json — аугментация для маршрутизации и оперативного состояния.
- *Риск*: структура `opencode.db` может меняться между версиями → запросы к БД через `SELECT` с защитой от ошибок (graceful degrade: пустой реестр, не падение).

### D4: Маршрутизация — порядочные правила в router.py
1. Явное (имя проекта/путь/`session_id` → `--session X --continue`) → 2. `routing_keywords` проекта (substring, регистронезависимо) → 3. `#project:<alias>` из крона/автозадач → 4. системное/кросс-проектное → `global` → 5. по умолчанию `cwd` вызова или 1 уточняющий вопрос LLM-агента.

- *Рационально*: детерминизм для крона, гибкость для неоднозначных запросов из TUI.

### D5: Запуск через subprocess списком аргументов
`subprocess.Popen(["opencode","run","<промпт>","--dir",project,"--agent",a,"--format","json","--auto","--title",title], stdout=PIPE, stderr=STDOUT, encoding="utf-8", errors="replace")`. Платформенные флаги добавляются точечно: `creationflags=CREATE_NO_WINDOW` только при `os.name == "nt"`, `start_new_session=True` на POSIX (ребёнок — лидер своей группы процессов). `--auto` отключается для задач с деструктивными действиями (флаг в задаче).

- *Рационально*: передача аргументами, а не строкой консоли, надёжно сохраняет кириллицу и пробелы в путях на любой платформе. Кодировка stdout — `utf-8` + `errors="replace"` (JSON NDJSON).

### D6: Сбор результатов — построчный парсинг NDJSON
Читаем stdout построчно, копим последний `message.updated` (текст) и финальное `result`. Timeout по приоритету: P0–60 мин, P1–30 мин, P2–15 мин (конфиг). При таймауте — 1 retry с `--fork`, затем принудительное завершение дерева процессов: `taskkill /PID <pid> /T /F` на Windows, `killpg(SIGKILL)` с откатом на `SIGTERM` на POSIX.

- *Рационально*: `--format json` даёт машиночитаемый поток; retry с fork сохраняет контекст сессии.
- *Ограничение 1.19.6*: `--fork` принимается **только** вместе с `--session <id>` или `--continue`. Поэтому сессия первой попытки подставляется явно; если её нет — повтор идёт без `--fork` (иначе CLI отвергает аргументы и задача падает вместо повтора). Разбор проверен на синтетической фикстуре этого формата (BOM, мусорные строки, `message.updated`, финальный `result` с cost/tokens/durationMs).

### D7: Отчётность в трекер — режимы и единственный владелец строки
Режим выбирается `PROKOP_TRACKER_MODE`:

- `off` — трекер не трогаем (результат `skipped`);
- `file` — строка в `tasks.md` под межпроцессной `_FileLock` (паттерн `prokop/cron/store.py`) плюс локальный `RLock` — файловая блокировка не различает потоки одного процесса;
- `mcp` — MCP-трекер fin-memory: `Accept: application/json, text/event-stream`, `initialize` → `Mcp-Session-Id`, `tools/call` `task_add`/`task_update`, ответ SSE (`data: {json}` или обычный JSON), статусы `active|waiting|done|blocked` (`[~]`→`active`, `[x]`→`done`, `[!]`→`blocked`, `[ ]`→`waiting`), `priority` — целое 0..2, id берётся из ответа `OK: #<id> …`.

`PROKOP_TRACKER_READONLY=1` — зеркало только для чтения: запись отменяется (`blocked`), файл/трекер не меняются. Локальный `#id = max+1` выдаётся **только** при явном `allow_local_ids=True`: по умолчанию номер даёт трекер, иначе строка не пишется (два процесса иначе посчитали бы один и тот же номер).

### D8: Планировщик — расширение Ticker (delivery-target "opencode")
В `prokop/cron/executor.py` добавляется target `"opencode"`: когда задание наступило, Ticker **не держит headless-сессию внутри тика**, а ставит задачу в `orchestrator/tasks.json` и поднимает detached-воркер (`python -m prokop.orchestrator.worker --task <id>`). Промпт может содержать `#project:<alias>`. Результат — NDJSON-лог задачи, `~/.prokop/cron/outputs/<job_id>/<stamp>.txt` и строка в трекере. Триггеры tick'а: `agent_run_ticker` (каждые 10–15 мин) либо планировщик ОС.

### D9: Параллелизм — семафор 2–3 + файловая очередь
`queue.py`: максимум 2–3 одновременных spawn (Windows + лимит модели), очередь `~/.prokop/orchestrator/queue.json`. Задачи по разным проектам не конкурируют; по одному проекту — сериализация. До 0.3.1 роль очереди выполняет реестр задач: взятие — атомарный переход `queued→running` (`claim`/`take_next`) под блокировкой, поэтому одна задача не уходит двум воркерам.

### D10: Асинхронный контур — «поставил и вернулся»
`prokop_orchestrate` не ждёт сессию: задача пишется в `orchestrator/tasks.json` (`queued`), промпт — в `orchestrator/prompts/<id>.txt`, запускается detached-воркер, ответ — `{task_id, status}` сразу. Метрики и итог забирает `prokop_orchestrate_status` (`status`, `session_id`, `cost`, `tokens_input/output`, `result`, `log_path`, последнее событие лога). Причина: headless-сессия дольше MCP-таймаута (45 с), а синхронный инструмент на длинной задаче рвёт вызов.

### D11: Реестр задач и живучесть
`orchestrator/tasks.json` — состояние исполняемых задач (`task_id, project, agent, prompt_hash, status, pid, session_id, cost, tokens_*`, `started_at`, `finished_at`, `log_path`), статусы `queued|running|done|blocked|failed`. Запись атомарная (`tmp`+`os.replace`+`fsync`) под `_FileLock`. Битый файл уводится в карантин `tasks.json.broken-<ts>`, запись отклоняется — пустым файлом не затирается. Блокировка ждёт до дедлайна и при неудаче отдаёт `ACQUIRE_FAILED`, а не выполняет тело без сериализации. Воркер берёт задачу только из `queued`: повторный запуск `done`/`running`/`blocked` отклоняется.

## Risks / Trade-offs

- [Windows/quoting и кодировка] → subprocess со списком аргументов, `encoding="utf-8", errors="replace"`, JSON с `ensure_ascii=False`; рег-тест на кириллицу/пробелы (этап 5).
- [Зависшие/orphan-процессы opencode run] → таймауты + `taskkill /T /F`; `sweeper.py` при старте ищет процессы старше порога и убивает; PIDs в `registry.tasks`.
- [Конкуренция с интерактивным TUI (общий opencode.db)] → WAL не блокирует чтения; для активной папки пользователя — `--fork`; эвристика: сессия по проекту обновлялась <5 мин назад → отложить/предупредить.
- [Расход токенов/стоимость] → принудительный `--model` в spawn (по умолчанию дешёвая); суточный лимит токенов `budget.py` (этап 4) — при превышении задачи в очередь с предупреждением.
- [Структура opencode.db меняется между версиями] → защищённые SELECT (graceful degrade), версия реестра в registry.json.
- [Отказ планировщика (нет активной сессии)] → Windows Task Scheduler вызывает tick напрямую; `grace_seconds` уже есть в Ticker.
- [JSON-вывод opencode в редиректе PowerShell — UTF-16] → парсинг учитывает BOM/кодировку; предпочтителен запуск через `subprocess` из Python (не PowerShell-редирект).
- [Контракт MCP-трекера меняется] → клиент понимает оба формата ответа (SSE и JSON), требует оба типа в `Accept`, повторяет вызов с новой сессией на 400/404, ошибку сети возвращает как `blocked` (headless-результат не теряется); контракт закреплён стабом `tests/fakes/fake_tracker_mcp.py`.
- [Трекер-зеркало без права записи] → `PROKOP_TRACKER_READONLY=1` отменяет любую запись (`blocked`), файл остаётся нетронутым; режим `off` вообще не трогает трекер.

## Migration Plan

1. **0.3.0 — MVP W9 (сделано)**: модуль `orchestrator/{spawn,collect,reporter,tasks,worker}.py`, инструменты `prokop_orchestrate`/`prokop_orchestrate_status`, агент `orchestrator.md`, команда `/dispatch`, трекер-адаптер с режимами. Проверено: 1047 автотестов (в т.ч. NDJSON-фикстура 1.19.6, стресс 8×20 → 160/160, контрактный стаб трекера, живой вызов `report_task(mode="mcp")` против fin-memory).
2. **0.3.1**: `registry.py` + `router.py` + `prokop_orchestrate_list`/`prokop_registry_refresh`; выбор проекта и `--continue`; `queue.py` (семафор), `sweeper.py`, delivery-target `opencode` в планировщике; smoke этапа 1 против живого opencode.
3. **0.4.0**: `budget.py`, форсированный `--model`, runner-сессии, `/report`, E2E по всем проектам.

Откат: модуль добавляется параллельно существующему коду (не меняет поведение `agent_turn`/Ticker по умолчанию — target `"opencode"` только для новых заданий); удаление оркестратора не ломает существующие потоки диспетчера и ядра. Задачи регистрируются в отдельном `tasks.json`, поэтому откат не требует миграции данных.

## Open Questions

- Нужен ли оркестратору доступ к `opencode.db` напрямую (SQLite) или лучше API/`opencode list` команды? — Пока: прямое чтение только, с graceful degrade.
- Допустимо ли автоматически ставить `--auto` для задач из TUI (риск деструктивных действий) или только для крона/автозадач? — Пока: флаг в задаче, по умолчанию off для интерактива.
- Кто владеет номером задачи при двух трекерах сразу (file и mcp)? — Пока: номер выдаёт активный трекер; локальный `max+1` — только явным флагом.
- В 0.3.1: держать `registry.json` и `orchestrator/tasks.json` раздельно или свести в один снимок? — Пока: раздельно (реестр проектов/сессий и очередь задач живут разными жизненными циклами).
