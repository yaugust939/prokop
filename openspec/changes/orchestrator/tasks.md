## 1. MVP: spawn + collect + отчёт

- [x] 1.1 Создать пакет `src/prokop/orchestrator/` с `__init__.py` — факт: пакет собран, в нём `spawn`, `collect`, `reporter`, `tasks`, `worker` (+ тесты `test_orchestrator*.py`).
- [x] 1.2 Реализовать `spawn.py`: запуск `opencode run --dir <проект> --agent <имя> --format json --title <title>` через `subprocess.Popen` со списком аргументов, `encoding="utf-8"`, `errors="replace"`; платформенные флаги точечно (`CREATE_NO_WINDOW` на Windows, `start_new_session` на POSIX); поиск бинаря кроссплатформенный (`OPENCODE_BIN` → npm-каталоги ОС → `which`); опциональный флаг `--auto` по конфигу задачи; поддержка `--session X --continue` и `--fork` — факт: реализовано, путь бинаря резолвится с предпочтением прямого бинаря пакета над `.CMD`-обёрткой.
- [x] 1.3 Реализовать `collect.py`: построчный парсинг NDJSON-событий, накопление последнего `message.updated` и финального `result` (sessionId/cost/tokens/durationMs); таймауты по приоритету (P0-60м/P1-30м/P2-15м); 1 retry с `--fork` при таймауте, затем завершение дерева процессов (`taskkill /T /F` на Windows, `killpg(SIGKILL)` с откатом на `SIGTERM` на POSIX) — факт: `--fork` отправляется **только** вместе с `--session <id>` первой попытки или `--continue` (opencode 1.19.6 иначе отвергает аргументы); отсутствие бинаря → `OrchestratorError` без значений окружения.
- [x] 1.4 Реализовать `reporter.py`: атомарная запись/обновление строк в `tasks.md` (глобальном и проектных) с файловой блокировкой `_FileLock` (паттерн из `prokop/cron/store.py`); `[~]` на старте, `[x]`/`[!]` по завершении с резюме и стоимостью в скобках; `#id = max+1` для новых задач — факт: режимы `off`/`file`/`mcp`, `PROKOP_TRACKER_READONLY` — отказ от записи, `#id` выдаёт трекер, локальный `max+1` — только при явном `allow_local_ids=True`.
- [x] 1.5 Добавить в `prokop_mcp.py` инструмент `prokop_orchestrate` (промпт + необязательные project/agent/model/приоритет) — факт: добавлены `prokop_orchestrate` (async) и `prokop_orchestrate_status`; файл живёт вне репозитория (`~/.config/opencode/mcp-servers/prokop_mcp.py`), контракт зафиксирован в `docs/GUIDE.md`.
- [x] 1.6 Создать агент `~/.config/opencode/agent/orchestrator.md` (permission `prokop_*: allow`) — факт: создан, `mode: subagent`.
- [x] 1.7 Создать команду `~/.config/opencode/command/dispatch.md` — факт: создана.
- [ ] 1.8 Smoke-тест этапа 1 против живого opencode (платный прогон `prokop_orchestrate`) — перенесено в 0.3.1: конвейер проверен на синтетической NDJSON-фикстуре и фейковом бинаря, платного прогона не было.

## W9 MVP (0.3.0) — выполнено

- [x] W9-01 Retry `--fork` только с `--session` первой попытки или `--continue`; нет сессии → повтор без `--fork`; отсутствие бинаря → `OrchestratorError` без утечки env.
- [x] W9-02 Синтетическая NDJSON-фикстура opencode 1.19.6 (BOM/мусор/`message.updated`/`result`) и тесты разбора без сети и платного прогона.
- [x] W9-03 Реестр задач `orchestrator/tasks.json`: поля из контракта, атомарная запись (`tmp`+`os.replace`) под `_FileLock`, `create/get/update/list/take_next/claim/mark_*`, карантин битого файла.
- [x] W9-04 Атомарная очередь: переход `queued→running` без дублей и потерь; регресс 8 процессов × 20 записей → `tasks.json` 160/160, `tasks.md` 160/160.
- [x] W9-05 Detached-воркер `python -m prokop.orchestrator.worker --task <id>`: NDJSON-лог, статусы `done`/`blocked`, отказ от повторного прогона (только из `queued`).
- [x] W9-06 Надёжная блокировка: `_FileLock` ретраит до дедлайна (исчезнувший маркер, занятый файл), не теряет fd на POSIX, `ACQUIRE_FAILED` вместо записи без блокировки.
- [x] W9-07 MCP-инструменты `prokop_orchestrate` (async: `{task_id, status}`, `wait=true` ≤ 45 с) и `prokop_orchestrate_status` (status/session_id/cost/tokens/result/log_path).
- [x] W9-08 Конфигурация opencode: агент `orchestrator.md` и команда `/dispatch`.
- [x] W9-09 Трекер-адаптер: режимы `off`/`file`/`mcp`, read-only зеркало, контракт fin-memory (Accept `application/json, text/event-stream`, SSE, `Mcp-Session-Id`, статусы `active|waiting|done|blocked`, id из `OK: #<id>`).
- [x] W9-10 Тесты трекера: три режима, read-only, параллельная запись под `Barrier`, сетевые ошибки → `blocked`, контрактный стаб `tests/fakes/fake_tracker_mcp.py`.

## W9b (0.3.1, часть) — реестр и роутер — выполнено

- [x] W9-11 `registry.py`: read-only чтение `opencode.db` — только `project`, `project_directory`, `session` (`ORDER BY time_updated DESC LIMIT n`), без `message`/`part`; graceful degrade (нет файла, чужая схема, битые строки — пусто/прежний снимок без исключения); снимок `home_dir()/orchestrator/registry.json` (`version`, `updated_at`, `projects`, `sessions`, `aliases`) атомарно — `tmp` + `os.replace` под `_FileLock`; `refresh()` → объект с `projects`/`sessions` — факт: на базе владельца 114 проектов / 200 сессий за 0.05 с.
- [x] W9-12 Тесты реестра: подставной sqlite (урезанная схема без `session_input`, без `message`/`part`), отсутствующий файл, битые строки, сохранение ручных алиасов/`routing_keywords`/`default_agent`, атомарность записи (сбой `json.dump` не портит прежний снимок) — факт: прод-БД в тестах не читается (`OPENCODE_DB` на фикстуру).
- [x] W9-13 `router.py`: порядок правил — явный `session_id` → путь → тег `#project:<alias>` → имя/алиас/`routing_keywords` → `global` → `cwd`; возврат `Route(project, agent, reason)`, без LLM; неоднозначность → `None` (`route_with_question` отдаёт один уточняющий вопрос). Тег стоит выше имени/алиаса намеренно: `#project:x` — машинное указание крона, иначе упоминание другого проекта в тексте перебивало бы его.
- [x] W9-14 Тесты роутера: явный путь, алиас, тег (в т.ч. приоритет тега над именем в тексте), `global`, `cwd`, неоднозначность (+ продолжение сессии и `routing_keywords`), детерминированность без сети.

Из пунктов 2.1–2.6 закрыт 2.1; открыты сканирование `D:\OBS_*`/`D:\opencode` (2.2), передача скилов упоминанием в промпте (2.3), MCP-инструменты (`prokop_orchestrate_list`, `prokop_registry_refresh`, 2.4), выбор проекта в `prokop_orchestrate`/`/dispatch` (2.5) и smoke-тест этапа 2 (2.6).

## W9c (0.3.1, часть) — очередь и sweeper — выполнено

- [x] W9-15 `queue.py` поверх `tasks.json` (отдельного `queue.json` нет — вторая точка правды не нужна): семафор `PROKOP_ORCH_MAX_PARALLEL` (по умолчанию 2, потолок 3), не больше одной `running`-задачи на проект, `enqueue/take/complete`, выбор и запись под одной блокировкой (`tasks.transaction`) — факт: 3 задачи при лимите 2 → 2 `running` + 1 `queued`; два проекта идут параллельно, два таска одного проекта — последовательно; 4 диспетчера одновременно берут ровно 3 задачи без дублей.
- [x] W9-16 `sweeper.py`: `Get-CimInstance Win32_Process` (Windows) / `ps` (POSIX), без `psutil`; кандидат — `opencode run`, чей pid записан в `tasks.json` (задача уже закрыта либо `running` дольше порога: `--min-age`/`PROKOP_ORCH_ORPHAN_AGE`, по умолчанию 1 ч); kill дерева (`taskkill /T /F` / `killpg` — общий `collect._kill_process_tree`), задача → `blocked` + `note: orphan_killed`, событие `sweeper.orphan_killed` в NDJSON-лог; процессы вне `tasks.json` не трогаются; CLI `python -m prokop.orchestrator.sweeper [--dry-run]` → «кандидатов: N», exit 0 (2 — сканер недоступен).
- [x] W9-17 Тесты: `Barrier` (3 задачи при лимите 2 → 2 одновременно, третий ждёт), сериализация по проекту, конкурентный `take` без дублей, фейковые сканер/убийца (реальные процессы не трогаются), идемпотентность sweep, `--dry-run` не убивает и не меняет статусы, разбор вывода `Get-CimInstance`/`ps`, узкое опознание `opencode run` (десктоп/`serve`/`daemon` не путаются).
- Расхождение с пунктом 3.3 плана: очередь живёт в `tasks.json`, а не в отдельном `queue.json` — второй файл дал бы две точки правды и гонку с реестром. В нумерованном плане 3.3/3.4 закрыты этой работой, 3.1 — в W9-18; 3.2 закрыт частично (квитанция тика, не итог прогона).

## W9d (0.3.1, часть) — крон → оркестратор — выполнено

- [x] W9-18 `cron/ticker.py` + `cron/delivery.py`: цель доставки `opencode…` (`opencode`, `opencode:alias`) больше не уходит в `deferred_agent` — тик ставит задачу в `orchestrator/tasks.json` (промпт + `#project:<alias>` из цели, если тега в промпте нет), поднимает detached-воркер (`worker.launch`), отчитывается в трекер локальным маркером (`[ ]` — ждёт, `[!]` — блок; MCP-режим сам переводит в `waiting`/`blocked`) и кладёт квитанцию в `cron/outputs/<job.id>/<stamp>.txt`; `resolve_delivery("opencode…")` → `LocalDelivery`. Ошибка постановки/запуска → вотчдог + `error_count`, задача `blocked` с `note: launch_failed`; тик не падает. `cron/model.py`, `store.py`, `schedule.py` не менялись.
- [x] W9-19 `tests/test_orchestrator_cron.py` (12 тестов): `opencode`-цель не попадает в `deferred_agent`; задача в `tasks.json` с проектом и агентом из реестра (алиас → `default_agent`), промпт с одним тегом (повторный не дописывается); квитанция в `outputs/`; reporter вызван (стаб) и отдельно — реальный файловый трекер (строка `[ ]` и её можно обновить по id); сбой reporter'а тик не роняет; ошибка запуска → `blocked` + `note: launch_failed` + вотчдог; ошибка постановки → вотчдог; `test_cron.py` зелёный (26 passed).
- Пункт 3.1 закрыт по поведению: реализация в `ticker.py` (так поставлена W9-18), `cron/executor.py` не менялся. Пункт 3.2 закрыт частично: в `outputs/` пишется квитанция тика, а не итог прогона воркера — передачу итога в отчётность закроет связка воркера с cron-outputs (следующий шаг).

## 2. Реестр и маршрутизация — 0.3.1

- [x] 2.1 Реализовать `registry.py`: чтение `opencode.db` (фактическая схема 1.19.6: `project`, `project_directory`, `session`, `session_v2`, `session_message`, `session_part`; таблицы `session_input` нет) только на чтение с graceful degrade; снимок (projects/sessions/aliases); атомарная перезапись (tmp + `os.replace`) — сделано в W9-11 (снимок лежит в `home_dir()/orchestrator/registry.json`, профиль, а не `~/.prokop/registry.json`); `session_v2`/`session_message`/`session_part` не читаются — данные берутся из `session`.
- [ ] 2.2 Реализовать `registry.refresh()`: SELECT → diff → merge; сканирование `D:\OBS_*` и `D:\opencode` на `.prokop\tasks.md` для добавления инициализированных проектов; версия реестра и `updated_at` — SELECT→diff→merge и `version`/`updated_at` сделаны (W9-11), **сканирование `D:\OBS_*`/`D:\opencode` не сделано** (`initialized` только у проектов из базы).
- [ ] 2.3 Реализовать `router.py`: правила маршрутизации в порядке (явное имя/путь/session_id → routing_keywords → `#project:<alias>` → системное/global → cwd/1 уточняющий вопрос); выбор агента (browser/explore/prokop/general) и передача скилов упоминанием в промпте — правила и выбор агента сделаны (W9-13); **передача скилов упоминанием в промпте не реализована** (остаётся на вызывающей стороне).
- [ ] 2.4 Добавить в `prokop_mcp.py` инструменты `prokop_orchestrate_list` и `prokop_registry_refresh` — не сделано (`prokop_mcp.py` вне репозитория).
- [ ] 2.5 Доработать `prokop_orchestrate` и `/dispatch` для выбора проекта и продолжения сессий (`--session X --continue`) — не сделано (MCP/команда вне репозитория).
- [ ] 2.6 Smoke-тест этапа 2: refresh показывает 30+ проектов; «ВАК статья про...» → RANXIGS; «продолжи сессию X» → `--session X --continue` — не проводился (нужен живой opencode/платный прогон).

## 3. Планировщик, параллельность, устойчивость — 0.3.1

- [x] 3.1 Расширить `prokop/cron/executor.py`: delivery-target `"opencode"` — при наступлении задания Ticker ставит задачу в `orchestrator/tasks.json` и поднимает воркер (не держит headless-сессию внутри тика); учёт тега `#project:<alias>` (иначе `global`) — сделано в `cron/ticker.py` (+ `cron/delivery.py`), `executor.py` не менялся (так поставлена W9-18).
- [ ] 3.2 Сохранять результат заданий в `~/.prokop/cron/outputs/<job_id>/<stamp>.txt` (механизм `LocalDelivery`) и передавать в отчётность трекера — частично: `LocalDelivery` пишет квитанцию тика (задача/проект/агент) и строка уходит в трекер; **итог прогона воркера в `outputs/` не попадает**.
- [x] 3.3 Реализовать `queue.py`: файловая очередь, семафор 2–3 одновременных spawn, сериализация задач по одному проекту — сделано поверх `orchestrator/tasks.json` (отдельного `queue.json` нет: вторая точка правды), см. W9-15.
- [x] 3.4 Реализовать `sweeper.py`: поиск процессов `opencode run` старше порога и их завершение (кроссплатформенно: `psutil` либо нативные средства ОС — `wmic`/`Get-Process` на Windows, `ps` на POSIX); PIDs задач в реестре — сделано нативно, без `psutil` (`Get-CimInstance Win32_Process` / `ps`), см. W9-16.
- [ ] 3.5 Настроить триггер tick'а вне сессии opencode: планировщик ОС (Windows Task Scheduler / `cron` на POSIX, например каждые 10 минут: `python -c "from prokop.cron.ticker import ..."`) — не настроено.
- [ ] 3.6 Smoke-тест этапа 3: `agent_schedule_job("каждые 2ч проверь git status... #project:kladez", "*/2 * * * *")` → `agent_run_ticker` → результат в `~/.prokop/cron/outputs/` и отметка в `tasks.md` — не проводился (живой opencode/платный прогон).

## 4. Полный цикл — 0.3.1 / 0.4.0

- [ ] 4.1 Реализовать `budget.py`: суточный лимит токенов (сумма tokens_input/output за день из реестра), при превышении — задачи в очередь с предупреждением в трекере
- [ ] 4.2 Принудительный `--model` в spawn (по умолчанию дешёвая модель как у prokop), переопределяемый в задаче
- [ ] 4.3 Опциональный режим runner-сессии: `--port` + `--attach` для длинных сессий
- [ ] 4.4 Отчёт `/report` по всем проектам (агрегация реестра: статусы задач, стоимость, последние сессии)
- [ ] 4.5 Smoke-тест этапа 4: продолжение прежней сессии, срабатывание лимита бюджета с предупреждением в трекере

## 5. Стабилизация — 0.4.0

- [ ] 5.1 E2E-прогон по всем инициализированным проектам (выполнение типовых задач через оркестратор)
- [ ] 5.2 Рег-тест на кириллицу/пробелы в путях проектов и промптов (частично закрыто: фикстура и тесты на путях `tmp_path`)
- [ ] 5.3 Профилирование времени холодного старта headless-сессии
- [ ] 5.4 Документация: шаблон проекта и README в `D:\opencode`
