# PROKOP — финальный план эволюции (v3)

Дата: 2026-12-12. Объект: `D:\HARNESS\prokop`.
Основание: аудит `docs/AUDIT_2026-12-12.md`, `BACKLOG.md` §5, директива владельца,
сверка план/факт от 12.12.2026.

**Это канонический план.** Он заменяет прежний план эволюции v2 и перечни версий в
`ROADMAP.md` / `PRODUCT_SPEC.md` §8. Копия для рабочего контура —
`C:\Users\yaugu\.opencode\plan\prokop-roadmap-2026-12-12.md`.

---

## 1. Идентичность и граница

- Ядро Prokop = **универсальный агент-оркестратор-ассистент**. Три роли, ни одна не убирается.
- Проектные форки (промо-агент, квоты кампании и т.п.) — **отдельные репозитории контуров**,
  в ядро не вливаются и не смешиваются.
- **0 портов.** `quota`/`promo` + их `gateway`/`guard` уезжают в форк **полностью**;
  ядро не содержит ни одного биллингового порта. Форк приносит свой `guard` целиком.

## 1а. Репозиторий

- **Главный репозиторий — GitVerse.** GitHub-`origin` (`git@github.com:yaugust939/prokop.git`)
  становится зеркалом/архивом; пуш, релизы и CI идут в GitVerse.
- Перенос: добавить gitverse-remote, перенести репозиторий с GitHub, держать токены/SSH через
  контур `gitverse` (GITVERSE).

## 2. Принципы

1. Сначала подключить написанное, потом строить новое (урок M-1 и `quota`/`promo`).
2. Один этап = один OpenSpec-change = одна ветка = один релиз semver.
3. Без новых зависимостей в ядре; тяжёлое — extras/форки.
4. Инварианты: байт-стабильный системный промпт (обучение — только user/tool-сообщения),
   агент сам решает что сохранять, автопубликация навыков запрещена.
5. Этап закрыт: тесты зелёные + CI 3 ОС + `openspec validate` + CHANGELOG + change в `archive/`
   + **пройден гейт изолированного теста**.

## 3. Решения владельца (зафиксировано 12.12)

| Тема | Решение |
|---|---|
| Платные вызовы | **Запрещены** (embeddings/rerank-API в т.ч.); recall — FTS5/триграммы/лемматизация |
| Docker | **Opt-in**, не по умолчанию |
| Платформы | **Только RU-стек**: VK, MAX, Telegram |
| Пуш | **В GitVerse (главный репо)** после гигиены, не ждать контура |
| quota/promo | **Вынос в форк, 0 портов** |
| Оркестрация | **Замещение** ад-хок спавна диспетчерской |
| Самообучение | **Польза**: зрелые процессы/паттерны, лучшие практики, свой опыт; стык с `SERV_PRACTICA` |
| Безопасность | **Страховка** (инцидентов не было): дешёвые P1 сейчас, bench H3 — после контура |
| Порядок внутри контура | **самообучение → оркестрация → субагенты** |

## 4. Этапы

| Шаг | Содержание | Дни | Версия |
|---|---|---|---|
| **0. Фиксация** | commit плана; восстановить `ПРОЕКТ.md`; PRODUCT_SPEC/SOUL — «агент‑оркестратор‑ассистент» | 0,5 | — |
| **1. Очистка ядра** | полный вынос `quota`/`promo`+guard в форк (0 портов); `require_quota` без импорта квот; закрыть fail-open `reserve` и TOCTOU; W5 (`run_command`+политика); пуш в GitVerse; `openspec validate` в CI; починить цифры тестов в доках | 2–3 | 0.1.1 |
| **1а. Инструмент теста** | bench-harness изолированный + метрика самодостаточности (параллельно с 1) | 2–3 | — |
| **2. Самообучение** | W2 recall (FTS5+триграммы) → W4 (compress/index) → W3 learning loop (nudge, кандидат+`promote`, куратор по метрикам); стык с `SERV_PRACTICA` | 6–8 | 0.2.0 |
| **3. Оркестрация (замещение)** | W9: `spawn`/`collect`/`reporter` → `registry`/`router` → `queue`/`sweeper`; отключение ад-хок спавна диспетчерской | 4–6 | 0.3.0 + 0.4.1 |
| **4. Субагенты** | W10: роли, глубина, бюджеты, асинхронная сводка + эксперименты B2/B3 | 3–5 | 0.4.0 |
| **5. Гейты и журнал (M2)** | durable-пауза подтверждения в `state.db` (`ASK` → гейт, `gates.tools`, ответ/`turns resume`, exit 3, один `ask` на гейт) + журнал прогона (`log.jsonl`, байтовый курсор, экспорт `journal`/`handoff`), схема v2, `security/redact.py` | 3 | 0.5.0 |
| **6. Граф шагов (M3)** | пакет `graph`: DSL (`step`, `fan_out` с лимитом, `when` с предикатом над `ctx`, `wait`, `loop` с `until`/`until_bash`), зависимости `needs` и `structure_hash`; валидатор с 15 кодами и путём узла; раннер (порядок Кана, fail-closed, общий семафор прогона, `max_steps` по факту, ленивый runtime); `until_bash` через политику и аудит; пауза `wait` поверх `gates` (exit 3) и `resume` по `structure_hash` через снимок в `turns.state`; CLI `graph validate|run|resume|show` | 3 | 0.6.0 |
| **7. Два роя (M4)** | `sweep-domains` (13 хостов реестра доменов: `fan_out` лимит 3, 15 шагов, сведение 13 досье, отчёт) и `legal-deadlines` (триаж сроков `DL` → развилка «есть просрочка» → отчёт, 148 карточек / 54 просрочки); read-only профиль (`toolsets [core]`, `security.commands.deny ["*"]`, потолки делегирования); гейт `wait("approve_write")` на запись (код 3, только payload); детерминированные сборщики (`probe_domains`, `collect_deadlines`, `fingerprint`); независимый чекер отчёта; адресация сводок по `subagent_id` (фикс зависания `graph run`); харнесс `run.py` + `results.jsonl`/`report.md`/`evidence.ok` | 2 | 0.7.0 |
| **8. Верификация субагентов (W11)** | режимы `off`/`self`/`reviewer` (по умолчанию `off` — поведение 0.7.0 байт-в-байт); проверяющий — отдельный лист без инструментов (`max_iterations=1`) на глубине проверяемого, без рекурсии; вердикт JSON `{ok, issues, corrected}`; блок «Проверка: не пройдена» в доставке и в контексте зависимого шага графа; `usage.subagents.verify`; проверка в бюджете дерева, повтор ребёнка не делается | 2 | 0.8.0 |
| **9. Контейнерный бэкенд (P2, Docker)** | `backends.type: docker` (**opt-in**, секция `backends.docker`): одноразовый контейнер на команду (`docker run --rm --init`), образ `python:3.12-slim` (дайджест допускается), уровни `restricted`/`workspace`/`privileged`, сеть/`user`/`tmpfs`/лимиты, дополнительные `mounts`; рабочая копия в `/workspace`, окружение по именам, коды 125/126/127, таймаут с `rm -f`; выбор профилем в `run_command` и `until_bash`; чек `doctor`. Тихий откат на local запрещён (SSH — отдельной строкой ниже, 0.12.0) | 4–5 | 0.9.0 |
| **10. Гейтвей RU в рантайме (E5)** | контракт опроса `PollingAdapter` (`platform`, `cursor`, `get_updates`, `normalize`); адаптер **VK** (Bots Long Poll, `groups.getLongPollServer` + `act=a_check`, курсор `ts`, `random_id` на часть и вызов, конверт `{"error": …}` → категории, медиа `UNSUPPORTED`); `event_id`/`mentions_bot`/`reply_to_bot` в событии; адресация (ЛС всегда, группа/канал — упоминание или ответ, границы слова); `GatewayState` (`gateway/state.json`: версия, pid, курсоры, кольцо событий ≤200, статусы сессий) под `FileLock`; `GatewayRuntime` (дедуп, сериализация по сессии `interrupt`/`queue`, ретраи доставки только у `retry_safe`, дренаж с `mark_pending`, автопродолжение `resume_prompt`); секция `gateway` (opt-in `enabled: false`, токены только из `token_env`, `allowed`/`allow_all`, VK требует `group_id`); CLI `gateway run|status` (коды 0/1/2). Демонизации нет, Discord/Slack вне горизонта | 5–6 | 0.10.0 |
| **11. Модельный роутер** | пакет `routing/` (**opt-in**, `router.enabled: false`): локальный эвристический классификатор (`text`/`code`/`long_context`/`tools`/`vision`/`subagent`, без сети и LLM), `Router.decide`/`RoutingSession` с маршрутами и причинами пропуска (`no_key`, `unsupported_api`, `no_vision`, `no_context_length`/`context_length`, `no_price`), `RoutedTransport` с fallback по `ErrorKind` (`transient`/`billing` по умолчанию; `local` запрещён), липким кандидатом и байт-стабильным промптом; стоимость по `usage` в единицах `*_per_1k` без валюты; `CostBudget` сессии/дня (`refuse` по умолчанию или `downgrade`) с ledger `<профиль>/usage/cost.json` под `FileLock`; роутинг субагентов по маршруту `subagent` (явный `child_model`/`verify_model` важнее); CLI `models list|route`, `usage`, чек `router` в `doctor`, аддитивные `usage`/`route` в `turn --json`, события `model.route`/`model.fallback`. TUI и явные `--model`/`--provider` без роутера | 5–6 | 0.11.0 |
| **12. Удалённый бэкенд (P2, SSH)** | `backends.type: ssh` (**opt-in**, секция `backends.ssh`): системный клиент `ssh` через `subprocess` (без paramiko), один процесс на команду (`-T`, `BatchMode=yes`, `StrictHostKeyChecking=yes` по умолчанию), `remote_workdir` с отображением `cwd` и POSIX-цитированием `cd … || { … } && exec …`, env не форвардится; `255` классифицируется по stderr (`network`/`auth`/`host_key`/`identity`/`config`, `host_key` — с `ssh-keyscan`), белый список `-o`, строгая секция `backends.ssh`, чек `doctor` без сети (`ssh -G`); выбор профилем в `run_command` и `until_bash`. Синхронизации воркспейса и `ControlMaster` нет | 3–4 | 0.12.0 |
| **13. Голос (STT/TTS, opt-in)** | Секция `voice` (**opt-in**, `enabled: false`), строгий конфиг; движки `http` (OpenAI-совместимый: `POST {url}/audio/transcriptions` multipart и `POST {url}/audio/speech` JSON, loopback по умолчанию, внешний URL только с `allow_remote: true`, `Authorization: Bearer` из `token_env`) и `command` (argv без shell, `{input}`/`{language}`/`{output}`, текст TTS на stdin UTF-8, allowlist `engine_env`, `kill_tree` по таймауту, лимит результата 50 MiB); `VoiceService` (stat до чтения, расширения, ≤10000 символов, атомарная запись), `VoiceIngest`; шов гейтвея: Telegram `AUDIO` → `getFile` + скачивание (20 MiB) → транскрипт в ход, ошибка → ответ + `voice_failures`; CLI `voice transcribe|say` (коды 1/2), чек `voice` в `doctor` без сети; MAX/VK — `unsupported`; без ответа голосом в мессенджерах и микрофона | 4–5 | 0.13.0 |
| **14. Отказоустойчивость (resilience, opt-in)** | Секции `providers`/`trace`/`hooks` (**opt-in**, без них поведение 0.13.0): `ProviderError` с категориями `rate_limit`/`auth`/`transient`/`network`/`invalid`/`context`, `Retry-After`, `key_id=sha256[:8]`; `ResilientTransport` — единственный владелец ретраев (цикл делает одну попытку), полный jitter, потолки `retry_after_cap_s`/`max_wait_s`; пул ключей `providers.<имя>.keys`/`env_vars`/`key_strategy` (429 → следующий ключ, 401/403 → disable); `providers.fallback.chain` с триггерами, кулдаунами (удвоение до `max_cooldown_s`), залипанием в ходе и `state/health.json`; `exec_id` против повторного исполнения инструментов; трасса хода JSONL (`trace.enabled: false`, `capture: redacted|metadata|full`, редакция секретов на записи, ретеншн, события `turn_start`/`model_call`/`retry`/`provider_switch`/`tool_call`/`compression`/`hook_error`/`turn_end`); hooks `on_tool_result`/`on_turn_end`/`on_session_end` (очередь, таймаут, слив, изоляция; `command`/`exec`/`plugins` не исполняются); CLI `providers health`, `trace show|export` (`--turn`/`--type`/`--format`), `doctor` (цепочка, ключи, трасса, конфликт с роутером, предупреждения hooks, `--live` с предупреждением о токенах), аддитивные `usage.{retries,provider_switches,trace_path}` всегда (`0/0/null`); совместимость с роутером: без явных флагов владеет `RoutedTransport`, с явными — `providers.fallback`; тестовая оснастка (`FaultInjectingTransport`, мини-сервер, `ReplayTransport`). Вне 0.14: hooks-команды/плагины, стриминг и `stream_reset`, восстановление после аварии процесса, экспорт в OpenTelemetry, запись тела ответа в `model_call` для replay | 5–6 | 0.14.0 |
| **15. Task Engine (очередь задач, opt-in)** | Пакет `tasks/` (**opt-in**, `tasks.enabled: false`): модель `Task` с 9 статусами (`created`/`planned`/`running`/`waiting`/`review`/`completed`/`failed`/`cancelled`/`paused`), терминальные `completed`/`failed`/`cancelled`, жёсткая таблица `TRANSITIONS` и условные переходы (готовые `needs`, retry `failed → planned` при `attempts < max_attempts`, `recover` зависшей `running` → `failed`), зависимости `needs` — DAG (`validate_dependencies`), в записи только `prompt_hash = sha256[:16]`; каталог `<профиль>/tasks/` (`tasks.json` `{"version": 1, "seq": N, "tasks": [...]}` атомарно под `FileLock`, карантин битого `tasks.json.broken-<ts>`, `prompts/<id>.txt`, `journal/<id>.jsonl`, `results/<id>.txt`); строгая секция `tasks` (`enabled=false`, `max_parallel` 1..3, `max_attempts` 1..10, `max_wall_s=1800`, `review=false`, `max_tasks=1000`, `retention_days=30`, `stale_after_s=3600`); движок одного хода (`TaskEngine`/`TaskRunner`/`TaskRunOutcome`/`RunResult`, `executor: "turn"`, lease/идемпотентность/`max_wall_s` (задачи или секции)/`budget`/deadline (`deadline_exceeded`), пауза гейта `waiting` + `resume`, `recover`, изоляция ошибок runner'а, `TaskBusyError`); CLI `tasks add|list|show|run|resume|accept|reject|pause|cancel|retry|recover|prune` (коды 0/1/2/3; `add`/`list`/`show` без opt-in и без сети; ход через `_turn_async`/`run_turn_resume`, `source="task"`, `Budgets`); чек `doctor` `задачи`; отдельно от `orchestrator/tasks.json`, `cron`, `graph`, `subagents`; `state.db` v2 не меняется. Вне 0.15: исполнители `graph`/`subagent`/shell, демон/расписание, MCP/TUI-инструменты задач, машинная проверка `acceptance` | 4–5 | 0.15.0 |
| **16. Веб-поиск и документы (opt-in)** | Пакеты `web/` и `documents/` (`prokop-web-documents`): секции `web` (строгий разбор, `enabled: false` авторитетен, провайдеры `ddg`/`searxng`/`mojeek`/`brave`/`serpapi`, `api_key_env`, лимиты/кэш/K) и `documents` (`font_path`); `web_search`/`web_fetch` (JSON-контракт, ошибки `{"error"}`, SSRF + pinned IP, ручные редиректы ≤3, whitelist content-type, потоковый лимит байт, очистка HTML stdlib, in-process кэш `OrderedDict` с TTL/потолками, лимит K с кэш-хитами и scope хода в `AgentTurn.run`/`resume`); `documents`: модель/парсер Markdown, нумерация/TOC, шаблоны `report`/`spec`/`guide` (RU/EN, CSS A4), HTML5 без номеров страниц, PDF (ReportLab лениво, TTF/`/FontFile2`, TOC `multiBuild`, колонтитул «Стр. N из M»), DOCX (python-docx лениво, `Heading 1..3`, `TOC`, `PAGE`/`NUMPAGES`), `build_document` (workspace/политика путей, атомарная запись), `document_create`, CLI `docs build|templates`, extra `docs`; тулсеты `web`/`documents` (`subagents` последним, `build_toolbelt(Config())` = 3 инструмента навыков), `ConfigError` из `build_turn_tools`, чеки `doctor` `веб`/`документы`, шаблон навыка `docs/skills/documents/SKILL.md`. Вне 0.16: Playwright/JS-рендер, авторизация/капча/соцсети, история поиска на диск, платные API по умолчанию, диаграммы/ЭЦП/совместное редактирование, DOCX→PDF/LibreOffice, WeasyPrint/Jinja2/trafilatura/bs4/markdown, `allow_private`, сетевые тесты | 4–5 | 0.16.0 |
| **17. Браузерный провайдер и JS-рендер (opt-in, extra `browser`)** | `prokop-browser-web` (0.17.0): секция `web.browser` (`engine` только `bing`, `search_url` — http/https шаблон ровно с одним `{query}`, `headless`, `timeout_s` 1..60) и `web.fetch_render` (`off`/`fallback`/`always`, по умолчанию `off`), провайдер `browser` в `PROVIDERS` без `base_url`/`api_key_env`; `web/browser.py`: `BrowserDriver` (Protocol), `PlaywrightDriver` (ленивый импорт Playwright, один браузер+контекст на вызов, локаль `ru-RU`, viewport 1366×768, закрытие в `finally`, `asyncio.wait_for(browser.timeout_s)` → «таймаут браузера (Xs)», маскированные ошибки без query/тела), `BrowserGuard` (`check_url`/`is_allowed`/route-хендлер: приватные/`file:`/`javascript:` — `abort` + `WebBlockedError`, `image`/`media`/`font` — без загрузки), `parse_bing` (`li.b_algo`, первый `h2 a` + первый `p`, раскрытие `bing.com/ck/a?...&u=a1<base64url>`, только http/https), `search_browser`, `render_browser`, `fetch_page` (`fallback`: HTTP успешен и текст < 200 символов, без фолбэка на ошибках/SSRF); проводка в `WebSession`/`tools.py` (`browser_driver` в `configure_web_tools`, ключ кэша поиска `browser` с `search_url`/Bing, кэш/K/scope без изменений, схемы инструментов 0.16.0 не меняются); `doctor`-чек playwright при задействованном браузере; optional extra `browser` (`playwright>=1.45,<2`), `playwright install chromium` вручную. Ограничения: капчи/anti-bot, хрупкость селекторов Bing (конфигурируемый `search_url`), память Chromium 200–500 МБ, один браузер на вызов (без пула), остаточный DNS-TOCTOU внутри Chromium, нет `web.fallback` и движков кроме Bing, `playwright install` из кода не запускается. 3771 passed, 3 skipped | 3–4 | 0.17.0 |
| **18. MAX: группы, каналы и файлы в чат (`prokop-max-groups`)** | 0.18.0: события MAX (`bot_started` → `/start` в ЛС, `bot_added`/`bot_removed` только в лог, `message_edited`/ неизвестные/self-loop игнор, `resolve_chat_type` dialog/chat/channel, `message_id` = `mid`, callback `reply_to_bot=True`/`is_callback`), `InboundEvent.message_id`/`is_callback`, `SenderGate.allow_chat` + `authorize(..., chat_id=)` (чат вне непустого `allowed_chats` запрещён даже при `allow_all`), per-platform `require_mention` в `gateway.platforms.<name>` (строгий разбор, `null` — наследовать), `GatewayConfig.addressing_policy(platform)`; встроенные команды `gateway/commands.py` `/start`/`/help`/`/id` без модели (`event_command_handler`, `HandleOutcome.COMMAND`), `engine.authorize(..., chat_id=event.source.chat_id)`; рантайм `addressing_by_platform`, `event_command_handler`, ответ в `chat_id` с `reply_to` только в первой части (callback/`bot_started` — без `link`); тулсет `chat` и инструмент `send_file(path, caption)` (contextvars `chat_scope`, путь только внутри `workspace_root`, denylist секретов, ≤50 МБ, подпись ≤1024, вне чата — ошибка, `chat` не в `DEFAULT_ENABLED`); фикс `MaxAdapter.send_media`: multipart с boundary от `httpx` без ручного `Content-Type`, имя ≤200 с расширением, MIME части (`application/pdf`), токен из `token`/`fileId`/`url`/`photos.photoIds`, ретраи `attachment.not.ready`/`errors.process.attachment.file.not.processed` с задержками 5/15/45/90 с и инъекцией `sleep_fn`; CLI `gateway status` (`allowed_chats`, эффективный `require_mention`, `toolsets.enabled`, `--json`) и проводка рантайма; навык `docs/skills/max-community/SKILL.md`. Живой тест на LXC: PDF доставлен в ЛС владельца после паузы 5 с и повтора. Вне 0.18: входящие медиа MAX не скачиваются (`fetch_attachment` → `None`, голос MAX — unsupported), webhook/`PATCH /me/commands`/pairing, авто-приветствие на `bot_added`, один бот на токен, права администратора канала нужны, `send_file` только в чате, лимиты MAX 30 rps / 2 msg/s. 3905 passed, 3 skipped | 4–5 | 0.18.0 |
| **18.1. MAX: markdown-форматирование ответов (`prokop-max-markdown`)** | 0.18.1: `MaxAdapter.send_text` шлёт каждую часть `POST /messages` с `{"text": part, "format": "markdown"}` (константа `TEXT_FORMAT`, первая часть с `link`/reply тоже); MAX разбирает markdown на сервере в `body.markup` (`strong`, `monospaced`, `heading`, `quote`, `link`, `strikethrough`, `underline`), блоки кода → `monospaced`, неизвестные конструкции/таблицы/незакрытая разметка деградируют в текст (200, `markup: null`); разбиение >4000 сохраняет `format` на всех частях; `split_text`, `send_media`, команды не менялись. 3906 passed, 3 skipped | 1 | 0.18.1 |
| **19. Память 3.0 (`prokop-memory-sessions`, opt-in)** | 0.19.0: секции `memory.sessions`/`memory.sources` (по умолчанию `enabled: false` — поведение 0.18.1 байт-в-байт); журнал сообщений всех источников `TurnJournal` (user/assistant/tool, `message_meta`: source/channel/chat_type/chat_id/thread_id/author, суффикс после history, resume без дубля, `delegate` → `source="subagent"`, редакция/лимиты, best-effort) и аддитивные таблицы `state.db` (`message_meta`, `session_summaries` + FTS5/триграммы; `SCHEMA_VERSION` = 2 не поднят, `messages` не менялась); саммари сессий без LLM (`session_summary.py`: Сессия/Источник/Период/Тема/Участники/Что сделано/Открытые вопросы/Факты, детерминизм, редакция ключевых слов — фикс `95ef172`); recall (`recall.py`: `parse_time_window` RU/EN/ISO, окно/FTS, scope ALL/LOCAL/source_key, `format_recall_block` «Из прошлых сессий:»); память источников (`sources.db`: sources/participants/source_events/source_notes/source_meta, `observe_event` из gateway до адресации, `observe_update` MAX/Telegram, `chat_info` один раз (5 с, кулдаун 24 ч), `render_card` ≤ бюджета, текст сообщений не хранится, `role="unknown"`); scope/приватность (`memory_records.source`, `allowed_sources`, изоляция групп/CLI/DM, редакция секретов/ПДн); инструменты `source_note`/`source_read` только при `sources.enabled`; CLI `sessions summary|recall|prune`, `memory sources list|show|note`, `memory forget --source|--platform|--purge` (`--all` сохраняет W2-семантику `removed == {"jsonl","index","messages"}`, `messages.content` не удаляется; `--purge` удаляет журнал), `memory search --json` + `journal`/`journal_count`/`summaries`, `doctor` чек «память 3.0» read-only; проводка TUI/CLI/gateway/tasks (один писатель при enabled). Вне 0.19.0: LLM-саммаризация, embeddings, rerank, семантический поиск, web-UI/TUI-экраны, межпрофильный обмен, отдельные сессии субагентов, авто-вызовы списков участников/ролей, медиа/голос; `graph`-ходы через `GraphRunner` журнал не пишут. 4117 passed, 3 skipped, 0 failed (собрано 4120; +211 к 0.18.1); openspec 35/0 | 5–6 | 0.19.0 |
| **20. MAX входящие фото и зрение (`prokop-max-media-vision`)** | 0.20.0: `MaxAdapter._content` предпочитает `payload.url` из Update (fallback `payload.token`); `MAX_ATTACHMENT_BYTES = 20 MiB`, `MAX_TOKEN_HOSTS` (`platform-api2.max.ru`, `platform-api.max.ru`, `max.ru`, `oneme.ru`, `okcdn.ru` + поддомены), `host_allows_token`; `MaxAdapter.fetch_attachment`: только `http(s)://`, literal IP/чужой хост/не-URL отклоняются до запроса, `Authorization` только на MAX-хосты, лимит по `content-length` и потоково, `filename` из пути URL или `attachment.<ext>` по `content-type`, любой сбой → `None` + warning без токена/query/содержимого (`CancelledError` пробрасывается); `gateway/vision.py`: `VisionDescriber`, `OpenAIVisionDescriber` (OpenAI-совместимый `POST {base_url}/chat/completions`, `image_url` data URL, `Authorization` только при ключе, `max_tokens=400`, `temperature=0.2`, `timeout=90`, `aclose`, ошибки → `None` без секретов) и `MediaIngest` (`PHOTO` + вложения → первое вложение через `adapter.fetch_attachment` → описание → `[Изображение: <описание>]` с сохранением подписи; без зрения — `[Пользователь прислал изображение; просмотр изображений не настроен]`, при сбое/таймауте — `[...описание получить не удалось]`; тип события остаётся `PHOTO`, текст всегда непустой); `GatewayRuntime(..., media_ingest=None)` — в `_process` для `PHOTO` после `voice_ingest` и до `_ensure_chat_info`/привязки хода, сбой не роняет ход (запасной `[Пользователь прислал изображение]`), `media_ingest=None` — поведение 0.19.0; конфиг `auxiliary.vision` (`provider`/`model`/`base_url`/`timeout`/`api_key_env`, дефолты `base_url`: `gigachat` → `http://127.0.0.1:8787/v1`, `openai-compatible`, `openrouter`), `AuxiliaryModelConfig.api_key_env` и строгий `_parse_auxiliary` (`ConfigError` на неизвестный ключ/тип/неположительный `timeout`); проводка `_build_gateway_runtime` (`_build_vision_describer`, `media_ingest=MediaIngest(describer)`) и закрытие describer в `gateway_run`; `gigachat-proxy` (SERV_AGENTS) принимает `image_url` data URL → `/v1/files` → `attachments`. Вне 0.20.0: документы/видео/аудио MAX во зрение не идут, голос MAX — `unsupported`, одно изображение на сообщение, файлы > 20 MiB не скачиваются, временный URL MAX может истечь, vision — отдельный вызов модели (токены/биллинг), `gigachat` требует прокси с поддержкой `image_url`; чат-вложения MAX без текста теперь дают непустой текст хода. 4164 passed, 3 skipped, 0 failed (собрано 4167; +47 к 0.19.0); openspec 35/0 | 4–5 | 0.20.0 |
| **21. OCR через DeepSeek OCR API (`prokop-ocr`, opt-in)** | 0.21.0: секция `ocr` (`enabled: false` по умолчанию — поведение 0.20.0 байт-в-байт; `provider: deepseek`, `api_key_env: DEEPSEEK_API_KEY`, `base_url: https://api.deepseek.com/v1`, `timeout_s: 180`, `max_chars: 12000`, `purpose: text_recognition\|rich_layout_recognition`, `fallback_vision: true`, `min_text_chars: 20`, `max_file_bytes: 104857600`; строгий `OcrConfig`/`ocr_config_from_dict`, `api_key` в конфиге запрещён); `DeepSeekOcrEngine` (`POST {base_url}/tools/ocr`, multipart `file` + `purpose`, `Authorization: Bearer` из `api_key_env`, `pages[].text`, `page_count`, `truncated`, error-in-200, ретраи только транзиентных 429/500/503/504/сеть/таймаут и транзиентных сообщений, 400/402/408/413 и «did not finish» — без ретраев, `strip_layout_tokens` убирает `<\|ref\|>`/`<\|box\|>`, без утечек ключа/байтов/текста, `CancelledError` пробрасывается, `aclose` только своего клиента); `MediaIngest` для `PHOTO`: fetch → OCR (таймаут `timeout_s + 5`) → при тексте ≥ `min_text_chars` блок `[Текст на изображении: …]` (подпись сохраняется, describer не вызывается), иначе/ошибка/пусто → `fallback_vision` + describer → прежний `[Изображение: …]`, без describer — заглушка; подсказка «таблиц/table/разметк/структур» → `rich_layout_recognition`; `ocr=None` — поведение 0.20.0 байт-в-байт; проводка `_build_gateway_runtime`/`gateway_run` (движок при `ocr.enabled`, закрытие best-effort); CLI `prokop ocr <file> [--layout] [--purpose …] [--max-chars N] [--json]` (требует `ocr.enabled: true`, ключ из env, проверки файла/лимита, коды 0/1, JSON `ok/purpose/page_count/text/pages/truncated` или `ok:false,error`); тулсет `ocr` (`includes: ["core"]`, `ocr_recognize(path, purpose?, max_chars?)`, не в `DEFAULT_ENABLED`; путь только в workspace + denylist секретов + лимит, при `ocr.enabled=false` — JSON error, ошибки — JSON без исключений; `build_toolbelt(Config())` не изменился). Ограничения: OCR только при `ocr.enabled: true`; PDF/DOCX/PPTX и изображения — по возможностям DeepSeek OCR API (лимиты 100 MiB / 1000 страниц / 180 с / 15 параллельных; $0.225/1000 страниц — тариф провайдера); данные уходят в DeepSeek (вне РФ), для РФ-контура — vision GigaChat/локальные варианты (Tesseract/веса DeepSeek-OCR) вне 0.21.0; `rich_layout_recognition` зависит от изображения (на скриншотах может быть только image-бокс); один движок, без кэша/дедупликации; OCR только для `PHOTO` MAX; `auxiliary.vision` не менялся. 4306 passed, 3 skipped, 0 failed (собрано 4309; +142 к 0.20.0); openspec 35/0 | 3–4 | 0.21.0 |
| **22. Почта и Яндекс.Календарь (`prokop-mail-calendar`, opt-in)** | 0.22.0: секции `mail` (`enabled: false`, `credentials_path`, `allow_write: false`, `timeout_s: 20.0`, `max_list: 20`, `max_chars: 20000`, `max_search_results: 50`, `max_attachments: 10`, `max_attachment_bytes: 10485760`, `max_message_bytes: 5242880`; строгий `MailConfig`) и `calendar` (`enabled: false`, `provider: yandex\|yandex_calendar`, `credentials_path`, `allow_write: false`, `base_url: https://caldav.yandex.ru`, `token_url: https://oauth.yandex.ru/token`, `timeout_s: 20.0`, `default_days: 7`, `max_events: 100`, `max_description_chars: 4000`; строгий `CalendarConfig`); `mail.json`-совместимые креды (`default`/`accounts`: `login`, `password`, `from_name`, `password_kind`, `imap_host`/`port`, `smtp_host`/`port`, `smtp_starttls`; путь `credentials_path` → `MAIL_CREDS` → `<профиль>/secrets/mail.json`), stdlib IMAP/SMTP (MUTF-7, `SELECT readonly` + `BODY.PEEK[]` без `\Seen`, поиск ISO→`DD-Mon-YYYY`, `In-Reply-To`/`References`, `SMTP_SSL`/`STARTTLS`), вложения только внутри workspace/из workspace (безопасные имена, `_2`, лимиты, `skipped`), 9 инструментов `mail_*` (async `to_thread`, JSON-ошибки, схемы без `"type": [...]`), CLI `prokop mail accounts\|folders\|list\|search\|read\|flag\|send`, `doctor` чек «почта»; `yandex_calendar.json` + OAuth refresh (атомарная запись под `FileLock`, `chmod 600`, сохранение `redirect_uri`/прочих ключей, 400/401 → «нужна повторная авторизация»), CalDAV на `httpx` + stdlib XML (discover home, PROPFIND, REPORT `calendar-query`, PUT `If-None-Match`/`If-Match`, DELETE, 401 → один refresh+повтор), ручной ICS (UTC/all-day, TZID-карта 11 зон + MSK, RRULE, VALARM, складки, битый ICS не падает), 8 инструментов `cal_*`, CLI `prokop calendar list\|events\|today\|week\|create\|update\|delete`, `doctor` чек «календарь»; навыки `docs/skills/mail/SKILL.md` и `docs/skills/calendar/SKILL.md`; opt-in авторитетен (`mail.enabled`/`calendar.enabled`; без флагов даже `toolsets.enabled: [all]`/`["*"]` не помогают, `disabled` сильнее), порядок `web → ocr → mail → calendar → subagents`, `delegate` последний, `build_toolbelt(Config())` не изменился; секреты только в JSON/env (в `Config` нет), не логируются; `allow_write: false` по умолчанию, удаление — `confirm=true`, TLS не отключается; предупреждение MAX: `allow_all: true` + `allow_write: true` без `allowed`/`allowed_chats` недопустимы. Вне 0.22.0: почта без OAuth/XOAUTH2, IDLE/push, черновиков, правил, CLI `mail move`/`mail attachments` нет (только инструменты); календарь только `provider: yandex`, без Я.Диска/материалов, `cal_from_agenda`/`cal_import_ics`, MKCALENDAR, `ATTENDEE`/приглашений, воркера напоминаний, развёртывания RRULE-серий, произвольных TZ; повторяющиеся показываются мастером; `rich_layout_recognition`-капчи и пр. вне. 4898 passed, 3 skipped, 0 failed (собрано 4901; +592 к 0.21.0); openspec 36/0 | 4–5 | 0.22.0 |

| **23. MAX документы → OCR, провайдер GigaChat, хардненинг (`prokop-max-docs-ocr`)** | 0.23.0: `MediaIngest` (`gateway/vision.py`) обрабатывает `DOCUMENT` (наряду с `PHOTO`): `fetch_attachment` первое вложение (имя из вложения/URL или `file.<ext>` по content-type, лимит 20 MiB), тип PDF/DOC/DOCX/PPT/PPTX/JPEG/PNG/GIF/WebP/BMP/TIFF, DeepSeek OCR → `[Текст из файла: …]` (подпись сохраняется, describer для документов не вызывается); заглушки `[Пользователь прислал файл «имя»; распознавание документов не настроено | формат не поддерживается для OCR | текст распознать не удалось]` и `[Пользователь прислал файл; загрузка не удалась]`; `GatewayRuntime` вызывает `media_ingest` для `PHOTO`/`DOCUMENT` (запасной `[Пользователь прислал файл]`, `media_ingest=None` — прежнее поведение); `MaxAdapter._attachment_filename` для офисных типов; OCR: `\btable\b` по границе слова, повтор `rich_layout_recognition` → `text_recognition` при пустом/коротком тексте (один раз), усечение `pages` по `max_chars` в движке и инструменте, CLI `--max-chars` 200..200000; встроенный профиль провайдера `gigachat` (алиасы `gigachat-proxy`/`giga`, `http://127.0.0.1:8787/v1`, `GIGACHAT_PROXY_KEY`, `supports_vision`); CalDAV origin-check абсолютных `href` (чужой origin → `CalendarRuntimeError` до запроса/OAuth) и отклонение чужих `href` в `calendars()`; IMAP запрет `\` в значениях поиска, имени папки и сырых токенах. Вне 0.23.0: OCR только при `ocr.enabled: true`; DOC/PPT по возможностям DeepSeek OCR API; несколько вложений — только первое; голос MAX `unsupported`; `gigachat` требует прокси; почта/календарь без OAuth/IDLE и новых CLI-команд. 4961 passed, 3 skipped, 0 failed (собрано 4964; +63 к 0.22.0); openspec change `prokop-max-docs-ocr`, после архивации 37/0 | 3–4 | 0.23.0 |

| **24. Надёжность по независимому аудиту (`prokop-audit-0240`)** | 0.24.0: `mail move` — `UID MOVE` (RFC 6851) или `UIDPLUS` (`COPY`→`STORE \Deleted`→`UID EXPUNGE <uid>`), иначе отказ без мутаций, папочный `EXPUNGE` удалён, классификация «папка не найдена» сужена; `calendar update_event` патчит `raw_ics`/GET по href через `update_event_ics`, сохраняет `ATTENDEE`/`EXDATE`/`RECURRENCE-ID` (date-only/timed)/`CATEGORIES`/`X-*`/VALARM/другие VEVENT, неизвестные поля — `CalendarUsageError`, `find_event` — REPORT UID с фактическим href/etag/raw_ics, BOM/ошибки «не найден» раздельно; `cron`: `JobStore.load` различает отсутствие/повреждение (`JobStoreError`), `tick` не сохраняет при ошибке чтения, `.bak`, `run_id`/`run_state`/`run_started_at`/`run_error`, claim до эффекта, выполнение/доставка вне блокировки, outbox с повтором по `run_id`, `store_error`/`delivery_errors`/`delivery_pending`/`interrupted`/`warnings`, `validate_job` отклоняет native prompt-only не-opencode и неподдерживаемые цели, legacy не теряют `next_run`, CLI `cron add --target`; `TaskJournal.read` ловит `OSError`; `tzdata>=2024.1` + warning неизвестной зоны; CI `smoke`/`test` с `[dev,docs]`, `tests-full` `[dev,docs]`, hygiene только production; Dockerfile multi-stage test/runtime; `pypdf` в `dev`, `requirements.txt` синхронизирован. Вне 0.24.0: at-least-once cron с видимым `interrupted`; outbox без TTL/лимита попыток; миграция legacy prompt-заданий; живые IMAP/CalDAV и Docker build — на стенде/CI. 5019 passed, 3 skipped, 0 failed (собрано 5022; +58 к 0.23.0); openspec change `prokop-audit-0240`, после архивации 37/0 | 4–5 | 0.24.0 |

| **32. Минимальные привилегии сервисов (`prokop-least-privilege-0320`)** | 0.32.0: шаблоны `deploy/systemd/prokop-gateway.service` и `gigachat-proxy.service` (разные системные пользователи `prokop`/`prokop-proxy` без входа, `ProtectSystem=strict`, `ProtectHome=yes`, `NoNewPrivileges=yes`, пустой `CapabilityBoundingSet`, `PrivateTmp`/`PrivateDevices`, `RestrictAddressFamilies`, `LockPersonality`, `UMask=0077`, единственный `ReadWritePaths`: `/var/lib/prokop/home` и `/opt/gigachat-proxy/logs`), `tests/test_systemd_hardening.py` (директивы, разные пользователи, отсутствие секретов в юнитах), `deploy/systemd/README.md` с миграцией/откатом и предупреждением о `SSL_CERT_FILE` при `ProtectHome=yes`; на LXC 103 состояние перенесено в `/var/lib/prokop/home` (`chmod -R go-rwx`), env шлюза — `/etc/prokop/prokop-gateway.env` 0600 root, CA-бандл — `/etc/ssl/certs/prokop-ca-bundle.pem` 0644, прокси — `.env`/`proxy.py` 0640 root:prokop-proxy и логи 0600 prokop-proxy; после перезапуска gateway работает от `prokop`, proxy от `prokop-proxy`, приёмка пакета под `prokop` проходит. Вне 0.32.0: ядровая изоляция процессов/контейнеров сверх systemd, аудит прав старых резервных копий в `/root`. 5157 passed, 3 skipped, 0 failed (собрано 5160; +22 к 0.30.0) | 3–4 | 0.32.0 |
| **31. Аудит и резервные копии (`prokop-audit-backup-0310`)** | 0.31.0: ротация `security.jsonl` под `FileLock` по `security.audit.max_bytes` (10 МиБ) и `backup_count` (5 копий `.1`…`.N`; 0 отключает), `tail` читает текущий файл и архивы; пропуски записи считаются в `security.dropped.json` (`count`/`last_error`/`last_at`, best-effort) и в памяти, `security audit --json` отдаёт `dropped` и предупреждает текстом; `prokop backup create|verify|restore` — ZIP с `manifest.json` (формат/версия/профиль/время/файлы/SHA-256/размер), согласованный снимок SQLite через API backup, пропуск симлинков/`*.lock`/`*.tmp`/`-wal`/`-shm`, отказ на дубликатах/лишних/недостающих записях и zip-slip, восстановление только в новый пустой каталог и не поверх активного профиля. 0.31.1: под `FileLock` до ротации проверяется, что существующий `security.jsonl` — обычный файл (каталог/спецфайл → ошибка записи и рост счётчика пропусков, а не переименование); регрессионный тест с `max_bytes=1`. Вне 0.31.0/0.31.1: подпись архива, шифрование, внешнее хранилище, ротация по времени. 5154 passed, 3 skipped, 0 failed (собрано 5157; +19 к 0.30.0) | 3–4 | 0.31.1 |
| **30. Изоляция профилей (`prokop-profile-isolation-0300`)** | 0.30.0: `home.validate_profile_name` (один сегмент: буквы/цифры/`_`/`-`/`.` до 64 символов; отклоняются разделители, `.`/`..`, NUL, пробелы, завершающая точка, имена устройств Windows) применяется в `profile_name()`, `home_dir()`, `paths.resolve_home(profile_name)` и CLI (`InvalidProfileError` → `EXIT_USAGE` без создания каталогов); `home.resolve()` не выходит за домашний каталог; `SecurityPolicy.check_path` жёстко запрещает путь другого профиля в том же `PROKOP_HOME` до пользовательских `deny/allow`; `send_file`/`ocr_recognize` отклоняют файлы чужого профиля; тесты двух профилей подтверждают раздельность сессий, памяти, гейтов, cron и состояния шлюза. Вне 0.30.0: ОС-изоляция процессов и пользователей, symlink-защита на уровне ФС. 5135 passed, 3 skipped, 0 failed (собрано 5138; +28 к 0.29.0) | 3–4 | 0.30.0 |
| **29. Сохранность результата cron (`prokop-cron-0290`)** | 0.29.0: `_finalize_run` пишет outbox (`run_state`, `run_error`, payload) под блокировкой реестра до сохранения итогового `run_state`; при отказе записи outbox задание не становится `done`; при остановке после outbox или ошибке сохранения реестра тик восстанавливает `done`/`failed` из outbox (`recovered` в `TickResult`) и доставляет результат без повторного исполнения; stale-завершение не создаёт outbox; старые записи без итоговых полей дают `interrupted`. Вне 0.29.0: атомарность outbox и `jobs.json` одной транзакцией ФС, очистка/ротация outbox, идемпотентность внешних получателей. 5107 passed, 3 skipped, 0 failed (собрано 5110; +7 к 0.28.0) | 3–4 | 0.29.0 |
| **28. Защита журнала аудита (`prokop-audit-0280`)** | 0.28.0: `AuditLog` маскирует известные секреты при записи и при чтении старых записей, не меняя исходные данные; `security audit` читает JSONL с конца блоками по 64 КиБ, пропускает повреждённые строки и записи больше 1 МиБ; ошибки сериализации и записи не прерывают операцию; новые файлы POSIX создаются с правами до `0600`. Вне 0.28.0: ротация журнала, миграция старых файлов, гарантированная доставка во внешний SIEM. 5100 passed, 3 skipped, 0 failed (собрано 5103; +6 к 0.27.0) | 3–4 | 0.28.0 |
| **27. Календарь без потери данных (`prokop-calendar-0270`)** | 0.27.0: `CalendarService.update` формирует `update_fields` только из явно переданных аргументов (для дат — пересчитанные `start`/`end` и `all_day`, если он передан); при отсутствии `reminders` ключ не передаётся и `update_event_ics` сохраняет исходные `VALARM` (включая `ACTION:EMAIL`, `REPEAT`, `DURATION`, `X-*`, параметры `TRIGGER`), `ATTENDEE`, `EXDATE`, `CATEGORIES`, `X-*`; при правке не-датовых полей `DTSTART`/`DTEND` и `TZID` не меняются, при правке `start`/`end` пересчитываются только `DTSTART`/`DTEND` (в UTC) и `all_day` (если передан); явный `reminders` (включая пустой) заменяет будильники простыми `DISPLAY`; ответ сервиса сохраняет недостающие поля из события; сквозной тест via `CalDavClient` PUT → REPORT-чтение. Вне 0.27.0: редактирование отдельных свойств `VALARM`, сложные `TRIGGER` в поле `reminders`. 5094 passed, 3 skipped, 0 failed (собрано 5097; +3 к 0.26.0) | 3–4 | 0.27.0 |
| **26. Надёжность cron (`prokop-cron-0260`)** | 0.26.0: аренда запуска `run_owner`/`lease_until` с продлением и fencing (`stale_completions`), поштучный claim перед эффектом, `active` в `TickResult`, `failed`/`interrupted` после истечения аренды без повторного эффекта; outbox хранит `attempts`/`next_attempt_at`/`terminal_reason`/`terminal_at`, backoff 30→3600 с, лимит 5 попыток и TTL 24 ч, `delivery_exhausted`, `duplicate_possible` при потере отправителя, `last_error` только класс исключения; старые записи и `Z`/смещения читаются. Вне 0.26.0: общая транзакция `jobs.json` и outbox, неидемпотентные каналы доставки. 5091 passed, 3 skipped, 0 failed (собрано 5094; +38 к 0.25.0) | 3–4 | 0.26.0 |
| **25. Модуль размышления: сквозной reasoning_effort (`prokop-reasoning-0250`)** | 0.25.0: `REASONING_EFFORTS=("low","medium","high")`, `normalize_reasoning_effort`, строгая валидация `model.reasoning_effort`/`auxiliary.<slot>.reasoning_effort`/`router.models.<name>.reasoning_effort` (`ConfigError`); `AgentTurn(..., reasoning_effort=None)` → `TransportConfig.reasoning_effort`, `run_turn_once` прокидывает `config.model.reasoning_effort` только если не None, суб-агенты — опциональный pass-through; `RoutedTransport`: `spec.reasoning_effort` перекрывает `call_config`, при None сохраняется значение вызова; `ProviderProfile`: `supports_reasoning`/`reasoning_effort_field`/`reasoning_effort_values` (trim поля, lower-значения, reserved-поля запрещены), builtin openai-compatible/openrouter/deepseek/gigachat True, anthropic-messages/ollama False; `ModelTransport.prepare_request` отправляет поле только при поддержке и допустимом уровне, иначе warning без секретов; `OpenAIVisionDescriber(..., reasoning_effort=None)` + `_build_vision_describer` передаёт `auxiliary.vision.reasoning_effort`; reasoning в journal не пишется, trace full маскирует секреты/metadata вырезает/redacted усекает — закреплено тестами. Вне 0.25.0: уровни только low|medium|high, провайдерские форматы Anthropic thinking, UI/стриминг reasoning, оценка качества/стоимости на живых моделях. 5053 passed, 3 skipped, 0 failed (собрано 5056; +34 к 0.24.0); openspec change `prokop-reasoning-0250`, после архивации 37/0 | 3–4 | 0.25.0 |

**P2 (после контура):** Docker opt-in — **сделано в 0.9.0** (контейнерный бэкенд,
уровни изоляции, `doctor`); gateway RU (VK/MAX/Telegram) — **сделано в 0.10.0**
(адаптеры, адресация, рантайм, CLI `gateway run|status`; медиа VK и демонизация —
вне волны); модельный роутер — **сделано в 0.11.0** (классификатор, маршруты,
fallback, стоимость/бюджет, CLI `models`/`usage`, роутинг субагентов; LLM-
классификатор и автообновление прайса вне волны); SSH-бэкенд — **сделано в
0.12.0** (opt-in, системный клиент, `remote_workdir`, категории `255`, `doctor`
без сети; синхронизации воркспейса и `ControlMaster` нет); голос — **сделано в
0.13.0 в ядре** (`prokop-voice`: opt-in `voice`, STT/TTS `http`
OpenAI-совместимый и `command`, входящий голос Telegram, `VoiceService`/
`VoiceIngest`, CLI `voice transcribe|say`, чек `doctor`; без ответа голосом в
мессенджерах, MAX/VK аудио, микрофона/стриминга и wake-word) — бэкенды
`local`/`docker`/`ssh` закрыты. Отказоустойчивость — **сделано в 0.14.0**
(`prokop-resilience`: фолбэк-цепочка, пул ключей, классификация ошибок и
`Retry-After`, трасса хода opt-in, hooks-наблюдатели, `providers health`,
`trace show|export`, `doctor --live`, аддитивный `usage`; без hooks-команд и
плагинов, стриминга/`stream_reset` и восстановления после аварии процесса).
Task Engine — **сделано в 0.15.0** (`prokop-task-engine`: opt-in очередь задач
профиля в `<профиль>/tasks/`, 9 статусов и жёсткие переходы, DAG зависимостей,
движок одного хода `executor: turn` с lease/recover, CLI `tasks` с кодами
0/1/2/3; `orchestrator/tasks.json`, `cron`, `graph`, `subagents` и `state.db`
не тронуты) — **последний пункт P2 закрыт**.
Веб-поиск и документы — **сделано в 0.16.0** (`prokop-web-documents`):
opt-in набор `web` (`web_search`/`web_fetch`, `ddg` по умолчанию,
SSRF + pinned IP, кэш/K/scope), набор `documents` (`document_create`,
HTML/PDF/DOCX через extra `docs`, шаблоны `report|spec|guide`, CLI
`docs build|templates`), проводка секций `web`/`documents` в `Config` и
тулсетах, чеки `doctor` `веб`/`документы`, `ConfigError` из
`build_turn_tools`; 3595 passed, 3 skipped.
Браузерный провайдер и JS-рендер — **сделано в 0.17.0** (`prokop-browser-web`):
opt-in `web.provider: browser` (Bing/Chromium через Playwright, extra
`browser`, ленивый импорт), `web.fetch_render: off|fallback|always` (порог
200 символов, без фолбэка на ошибках/SSRF), SSRF браузерного пути (старт,
финальный `page.url`, route-аборт приватных/`file:`/`javascript:` и
`image`/`media`/`font`), проверка `playwright` в `doctor`; схемы инструментов
и поведение 0.16.0 без новых ключей сохранены; 3771 passed, 3 skipped.
MAX-группы, каналы и отправка файлов в чат — **сделано в 0.18.0**
(`prokop-max-groups`): `allowed_chats` и per-platform `require_mention`,
встроенные команды `/start`/`/help`/`/id` без модели, события MAX
(`bot_started`, `bot_added`/`bot_removed`, `message_edited`, self-loop,
`message_id`, `is_callback`), ответ в `chat_id` с `reply_to` только в первой
части, тулсет `chat` (`send_file`, ≤50 МБ, denylist, вне чата — ошибка),
шаблон навыка `max-community`, CLI `gateway status` с `allowed_chats`/
`require_mention`/`toolsets.enabled`; фикс загрузки MAX (multipart с boundary
без ручного `Content-Type`, имя ≤200, MIME части, ретраи
`attachment.not.ready` 5/15/45/90 с инъекцией `sleep_fn`; живой тест на LXC —
PDF доставлен в ЛС владельца после повтора). Ограничения: входящие медиа MAX
не скачиваются (`fetch_attachment` → `None`, голос MAX — unsupported),
webhook/`PATCH /me/commands`/pairing нет, авто-приветствия на `bot_added`
нет, один бот на токен, для канала нужны права администратора, `send_file`
только в чате, квота MAX 30 rps / 2 msg/s; 3905 passed, 3 skipped.
MAX markdown-форматирование ответов — **сделано в 0.18.1**
(`prokop-max-markdown`): `MaxAdapter.send_text` отправляет каждую часть с
`format: "markdown"`, MAX разбирает разметку нативно (жирный, курсив,
зачёркнутый, подчёркнутый, код/блоки кода, ссылки, заголовки, цитаты),
неизвестные конструкции деградируют в обычный текст без ошибки; разбиение
длинных сообщений сохраняет `format` на всех частях; 3906 passed, 3 skipped.

Память 3.0 — **сделано в 0.19.0** (`prokop-memory-sessions`, opt-in `memory.sessions`/`memory.sources`, по умолчанию `enabled: false`): журнал сообщений всех источников (`TurnJournal` → `state.db`: `message_meta`, `session_summaries` + FTS/триграммы, схема v2 без ALTER `messages`, редакция/лимиты, best-effort, `delegate` → `source="subagent"`), саммари сессий без LLM (`session_summary.py`, детерминизм, фикс редакции ключевых слов `95ef172`), recall (`recall.py`: RU/EN/ISO-окно, FTS, scope ALL/LOCAL/source_key, блок «Из прошлых сессий:»), память источников (`sources.db`: sources/participants/events/notes, `observe_event` из gateway до адресации, `observe_update` MAX/Telegram, `chat_info` один раз, текст сообщений не хранится, инструменты `source_note`/`source_read`), scope/приватность (`memory_records.source`, `allowed_sources`, изоляция групп/CLI/DM, редакция секретов/ПДн), CLI `sessions summary|recall|prune`, `memory sources list|show|note`, `memory forget --source|--platform|--purge` (`--all` сохраняет W2-семантику, `--purge` удаляет журнал), `memory search --json` + журнал/саммари, `doctor` чек «память 3.0»; проводка TUI/CLI/gateway/tasks. Вне 0.19.0: LLM-саммаризация, embeddings, rerank, семантический поиск, web-UI/TUI-экраны, межпрофильный обмен, отдельные сессии субагентов, медиа/голос; `graph`-ходы журнал не пишут. **4117 passed, 3 skipped** (собрано 4120; +211 к 0.18.1), openspec 35/0.

MAX фото и зрение — **сделано в 0.20.0** (`prokop-max-media-vision`): `MaxAdapter._content` предпочитает `payload.url` из Update (fallback `payload.token`), `fetch_attachment` качает вложение только с хостов MAX/CDN (`MAX_TOKEN_HOSTS` + поддомены), `Authorization` уходит только на них, literal IP/чужой хост/не-URL отклоняются до запроса, лимит 20 MiB по `content-length` и потоково, имя/тип файла определяются по URL/`content-type`, любой сбой → `None` + warning без токена/query/содержимого (`CancelledError` пробрасывается); `gateway/vision.py`: `OpenAIVisionDescriber` (OpenAI-совместимый `/chat/completions` с `image_url` data URL, ключ из `api_key_env`, ошибки → `None` без секретов) и `MediaIngest` (`PHOTO` → первое вложение → описание → `[Изображение: описание]` с сохранением подписи; заглушки без зрения/при сбое; тип события остаётся `PHOTO`, текст всегда непустой); `GatewayRuntime(media_ingest=...)` для `PHOTO` до хода (`media_ingest=None` — поведение 0.19.0), сбой не роняет ход. Конфиг `auxiliary.vision` (`provider`/`model`/`base_url`/`timeout`/`api_key_env`; дефолты `base_url`: `gigachat` → `http://127.0.0.1:8787/v1`, `openai-compatible`, `openrouter`), строгий `_parse_auxiliary` (`ConfigError`); проводка `_build_gateway_runtime`/`gateway_run` (закрытие describer). Вне 0.20.0: только `PHOTO`, одно изображение на сообщение, файлы > 20 MiB не скачиваются, временный URL MAX может истечь, vision — отдельный вызов модели, `gigachat` требует поднятый OpenAI-совместимый прокси с поддержкой `image_url`. **4164 passed, 3 skipped, 0 failed** (собрано 4167; +47 к 0.19.0), openspec 35/0.

OCR — **сделано в 0.21.0** (`prokop-ocr`, opt-in `ocr.enabled: false`): `OcrConfig` и строгий разбор секции `ocr` (`provider: deepseek`, `api_key_env: DEEPSEEK_API_KEY`, `base_url: https://api.deepseek.com/v1`, `timeout_s: 180`, `max_chars: 12000`, `purpose: text_recognition|rich_layout_recognition`, `fallback_vision: true`, `min_text_chars: 20`, `max_file_bytes: 104857600`; `api_key` в конфиге запрещён), `DeepSeekOcrEngine` (`POST {base_url}/tools/ocr`, multipart `file` + `purpose`, `Authorization: Bearer` из окружения, `pages[].text`/`page_count`/`truncated`, error-in-200, ретраи только транзиентных 429/500/503/504/сеть/таймаут и транзиентных сообщений, 400/402/408/413 и «did not finish» — без ретраев, `strip_layout_tokens` убирает `<|ref|>`/`<|box|>`, логи без ключа/байтов/текста, `CancelledError` пробрасывается, `aclose` только своего клиента); интеграция в `MediaIngest` для `PHOTO` (`fetch_attachment` → OCR с таймаутом `timeout_s + 5` → при тексте ≥ `min_text_chars` `[Текст на изображении: …]` с сохранением подписи и без describer; иначе/ошибка/пусто → `fallback_vision` + describer → прежний `[Изображение: …]`, без describer — заглушка; подсказка «таблиц/table/разметк/структур» → `rich_layout_recognition`; `ocr=None` — 0.20.0 байт-в-байт), проводка `_build_gateway_runtime`/`gateway_run` (движок при `ocr.enabled`, закрытие best-effort); CLI `prokop ocr <file> [--layout] [--purpose …] [--max-chars N] [--json]` (проверки `ocr.enabled`, ключа, файла, лимита; коды 0/1; JSON или `ok:false,error`); тулсет `ocr` (`includes: [core]`, `ocr_recognize(path, purpose?, max_chars?)`, не в `DEFAULT_ENABLED`; путь только в workspace, denylist секретов, лимит; ошибки — JSON без исключений; `build_toolbelt(Config())` не изменился). Вне 0.21.0: OCR только при `ocr.enabled: true`; PDF/DOCX/PPTX и изображения (PNG/JPEG/WebP/GIF/BMP/TIFF) — по возможностям DeepSeek OCR API (лимиты 100 MiB / 1000 страниц / 180 с / 15 параллельных; цена $0.225/1000 страниц — тариф провайдера, не наши расчёты); данные уходят в DeepSeek (вне РФ) — для РФ-контура оставлять vision GigaChat/локальные варианты (Tesseract/веса DeepSeek-OCR); `rich_layout_recognition` зависит от изображения (на скриншотах может вернуть только image-бокс — проверять на документах/таблицах); один OCR-движок (`deepseek`), без кэша/дедупликации файлов; без OCR для вложений голоса/видео/документов в MAX (только `PHOTO`); MAX-медиа по-прежнему только `PHOTO`; `auxiliary.vision` не менялся. **4306 passed, 3 skipped, 0 failed** (собрано 4309; +142 к 0.20.0), openspec 35/0.

Почта и Яндекс.Календарь — **сделано в 0.22.0** (`prokop-mail-calendar`, opt-in `mail.enabled: false` / `calendar.enabled: false`): пакеты `mail/` (строгая секция `mail`, `mail.json`-совместимые креды, stdlib IMAP/SMTP с MUTF-7 и чтением без `\Seen`, вложения только внутри workspace/из workspace, 9 инструментов `mail_*`, CLI `prokop mail accounts|folders|list|search|read|flag|send`, `doctor` чек «почта», навык `docs/skills/mail/SKILL.md`) и `calendar/` (строгая секция `calendar`, `yandex_calendar.json` + OAuth refresh с атомарной записью под `FileLock` и `chmod 600`, CalDAV на `httpx` + stdlib XML, ручной ICS с TZID-картой 11 зон + MSK/RRULE/VALARM, 8 инструментов `cal_*`, CLI `prokop calendar list|events|today|week|create|update|delete`, `doctor` чек «календарь», навык `docs/skills/calendar/SKILL.md`). Общее: opt-in авторитетен (`mail.enabled`/`calendar.enabled`; без флагов даже `toolsets.enabled: [all]`/`["*"]` инструменты не включаются, `disabled` сильнее), порядок `web → ocr → mail → calendar → subagents`, `delegate` последний, `build_toolbelt(Config())` не изменился; секреты только в JSON/env и не логируются, `allow_write: false` по умолчанию, удаление события — `confirm=true`, вложения и пути только внутри workspace, TLS-проверка не отключается; предупреждение MAX: при `allow_all: true` включать `allow_write: true` нельзя без `allowed`/`allowed_chats`. Вне 0.22.0: почта без OAuth/XOAUTH2, IDLE/push, черновиков и правил, CLI `mail move`/`mail attachments` нет (только инструменты); календарь только `provider: yandex`, без Я.Диска/материалов, `cal_from_agenda`/`cal_import_ics`, MKCALENDAR, `ATTENDEE`/приглашений, воркера напоминаний, развёртывания RRULE-серий, произвольных TZ (MSK + карта при чтении), повторяющиеся показываются мастером; `rich_layout_recognition`-капчи и пр. вне. **4898 passed, 3 skipped, 0 failed** (собрано 4901; +592 к 0.21.0), openspec 36/0.

MAX документы → OCR, встроенный провайдер GigaChat и хардненинг — **сделано в 0.23.0** (`prokop-max-docs-ocr`): `MediaIngest` обрабатывает `DOCUMENT` (скачивание → проверка типа → OCR → `[Текст из файла: …]`, подпись сохраняется, describer не вызывается; заглушки для выключенного OCR/неподдерживаемого формата/сбоя/загрузки), `GatewayRuntime` вызывает `media_ingest` для `PHOTO`/`DOCUMENT` (запасной `[Пользователь прислал файл]`), `MaxAdapter._attachment_filename` знает PDF/DOC/DOCX/PPT/PPTX/изображения; OCR-улучшения (`\btable\b` по границе слова, повтор `rich_layout_recognition` → `text_recognition`, усечение `pages`, `--max-chars` 200..200000); встроенный профиль провайдера `gigachat` (`gigachat-proxy`, `http://127.0.0.1:8787/v1`, `GIGACHAT_PROXY_KEY`, `supports_vision`); хардненинг 0.22.0: CalDAV origin-check абсолютных `href` и отклонение чужих `href` в списке календарей, запрет `\` в IMAP-поиске/папках. Вне 0.23.0: несколько вложений — только первое; DOC/PPT — по возможностям DeepSeek OCR API; голос MAX — `unsupported`; `gigachat` требует поднятый прокси; почта/календарь без OAuth/IDLE и новых CLI-команд. **4961 passed, 3 skipped, 0 failed** (собрано 4964; +63 к 0.22.0), openspec change `prokop-max-docs-ocr`.

Надёжность по независимому аудиту — **сделано в 0.24.0** (`prokop-audit-0240`): безопасный `mail move` (`UID MOVE`/`UIDPLUS`, запрет папочного `EXPUNGE`), сохранение полей ICS и поиск по фактическому href в календаре, fail-closed `JobStore` и состояние запуска/outbox в cron, валидация native prompt-заданий и целей доставки, `TaskJournal.read` устойчив к `OSError`, `tzdata` и диагностика зоны, CI с `[dev,docs]`/smoke/hygiene только production, Docker multi-stage. **5019 passed, 3 skipped, 0 failed** (собрано 5022; +58 к 0.23.0). Ограничения: at-least-once cron, outbox без TTL/лимита попыток, legacy prompt-задания остаются с предупреждением, живые IMAP/CalDAV и Docker build не тестировались локально.

Модуль размышления: сквозной `reasoning_effort` — **сделано в 0.25.0** (`prokop-reasoning-0250`): валидация уровней `low|medium|high` в `model`/`auxiliary`/`router.models`, проводка `model.reasoning_effort` → `AgentTurn` → `TransportConfig` → тело запроса, приоритет маршрута роутера над глобальным значением, `auxiliary.vision.reasoning_effort` → payload зрения, контракт `ProviderProfile` (`supports_reasoning`, поле/значения, fail-safe warning для неподдерживающих провайдеров), редакция reasoning в trace/journal закреплена тестами. **5053 passed, 3 skipped, 0 failed** (собрано 5056; +34 к 0.24.0). Ограничения: уровни low|medium|high, форматы Anthropic/иные не реализованы, плагины без `supports_reasoning` поле не получают, UI/стриминг и live-оценка reasoning вне релиза.

Надёжность cron — **сделано в 0.26.0** (`prokop-cron-0260`): аренда запуска (`run_owner`/`lease_until`) с продлением и fencing устаревшего завершения, поштучный claim перед эффектом, `interrupted` после истечения аренды без повторного эффекта, `active`/`stale_completions` в отчёте тика; outbox хранит `attempts`/`next_attempt_at`/`terminal_reason`/`terminal_at`, backoff 30→3600 с, лимит 5 попыток и TTL 24 ч, `delivery_exhausted` в CLI, `duplicate_possible` при потере отправителя, в `last_error` только класс исключения. **5091 passed, 3 skipped, 0 failed** (собрано 5094; +38 к 0.25.0). Ограничения: at-least-once (возможный дубль у неидемпотентного получателя), `jobs.json` и outbox без общей транзакции, перед обновлением старый тикер нужно остановить.

Календарь без потери данных — **сделано в 0.27.0** (`prokop-calendar-0270`): `CalendarService.update` передаёт в CalDAV только явно запрошенные поля; при правке не-датовых полей ICS патчится точечно, поэтому `DTSTART`/`DTEND` и `TZID`, исходные `VALARM` (включая нестандартные `ACTION`, `REPEAT`, `X-*`, параметры `TRIGGER`) и прочие свойства (`ATTENDEE`, `EXDATE`, `CATEGORIES`, `X-*`) сохраняются дословно; при правке `start`/`end` пересчитываются только `DTSTART`/`DTEND` (в UTC) и `all_day` (если передан), а `VALARM` и неизменённые свойства сохраняются; явный `reminders` заменяет будильники простыми `DISPLAY`-напоминаниями. Сквозной тест проходит через `CalendarService.update` → `CalDavClient` PUT → чтение ICS обратно через тестовый CalDAV-обработчик. **5094 passed, 3 skipped, 0 failed** (собрано 5097; +3 к 0.26.0). Ограничения: отдельные свойства `VALARM` не редактируются, сложные `TRIGGER` в поле `reminders` не выражаются.

## 5. Контур — главное (самообучение / оркестрация / субагенты)

- **Самообучение (W2+W4+W3).** Субстрат — W2 recall; затем W3: nudge в конце хода
  (tool-сообщение, промпт не трогается), кандидат в навык по эвристикам сложности + явный
  `prokop skills promote`, куратор по метрикам (`use_count`/`patch_count`/`last_used`), mtime —
  fallback. Байт-стабильность промпта и 0 автопубликаций — приёмка. Стык с `SERV_PRACTICA`:
  «лучшие практики» и «свой опыт» приходят из эпизодов практики, а не только из skills/memory.
- **Оркестрация (W9, замещение).** Prokop заменяет ручной спавн headless-сессий opencode:
  `spawn`/`collect`/`reporter` (MVP, 0.3.0) → `registry`/`router` (маршрутизация по
  проекту/алиасу) → `queue`/`sweeper`/cron-delivery (0.4.1). Реестр читает `opencode.db`
  только на чтение (`project`, `project_directory`, `session`) и держит снимок
  `orchestrator/registry.json`; роутер детерминированный, без LLM
  (`#project:<alias>`, ключевые слова, `cwd`); очередь — семафор 2–3 и не больше одной
  `running`-задачи на проект; sweeper снимает осиротевшие `opencode run` по pid из
  `tasks.json`; задание крона с целью `opencode…` ставится в оркестратор, а не откладывается
  агенту (114 проектов / 200 сессий за 0.05 с). Критерий: диспетчерская больше
  не спавнит opencode руками, только через `prokop_orchestrate` — **закрыт частично**: очередь
  и cron-доставка есть, но `worker` берёт задачу по id мимо `queue.take` (семафор к
  крон-воркеру не применён), `cron/outputs` получает квитанцию тика, а не итог прогона, и
  smoke против живого opencode не проводился.
- **Субагенты (W10, сделано 13.12, 0.4.0).** Делегирование подключено к агенту: секция
  `subagents` в конфиге (по умолчанию выключено), инструмент `delegate` и набор `subagents`
  с capability `delegation` (при снятом флаге набор выключен даже при явном `toolsets.enabled`),
  дерево-бюджеты (`DelegationTree`, `TreeBoundBudget`: итерации и стоимость ребёнка идут в
  общее дерево, тарифы доходят до `AgentTurn`, исчерпание → `TRUNCATED` и отказ следующего
  `spawn`), глубина 1..5 с двойной проверкой, изолированный дочерний ход (`build_child_turn`/
  `run_child`: своя история/транспорт/промпт, тулсеты без `memory_*`, схемы только с
  обработчиком, read-only память при `inherit`), сессионная доставка сводки в одном
  событийном цикле (`pump`, `delivery_max_turns`) и `usage.subagents` с `delivered`/`lost`.
  Замеры B2/B3 выполнены на `deepseek/deepseek-chat` (5 повторов, правило вердикта объявлено
  до прогона, отчёты в `experiments/2026-12-14_B2-subagenty/` и `experiments/2026-12-15_B3-roi/`).
  **B2: глубина 2 не окупается на коротких задачах** — `quality` 1.00 у `depth1`/`depth2a`/`depth2b`,
  а `wall` ×5.9 (0.93 → 5.49 с), `cost` ×6.7, `tokens_in` ×6.8: платим полным промптом и
  тулсетами каждого листа плюс ходом-доставкой на сводку. Родитель сводку не верифицирует —
  ошибку листа передаёт дальше. **B3: окупается `sweep`** (доменная декомпозиция, одна пакетная
  доставка) — `quality/cost` 514 за 1 USD, `wall` 2.73 с при пороге 3× `single`; `pipeline`
  (×10.6 по цене, ×4.29 по времени) и `panel` (×8.2, ×3.24) дороже и медленнее, а panel-большинство
  без независимой проверки усиливает ошибку (4/5 верных против 5/5 у `sweep`). Итог для дефолтов:
  `subagents.enabled = false` остаётся, «рой на всякий случай» — ×6 стоимости за то же качество.
- **Рои (M4, сделано 16.12, 0.7.0).** Два графа на реальных данных: `sweep-domains`
  (13 хостов реестра доменов, `fan_out` с лимитом 3, 15 шагов, сведение 13 досье, отчёт
  вебмастеру) и `legal-deadlines` (триаж сроков `DL` → развилка «есть просрочка» → отчёт;
  148 карточек, 136 в области, 54 просрочки). Прогон — read-only: `toolsets [core]`,
  `security.commands.deny ["*"]`, потолки делегирования (`max_children 3`,
  `tree_cost_budget 0.05`), `learning` выключен; запись в чужой контур — только payload за
  гейтом `wait("approve_write")` (код 3). Данные собираются детерминированно
  (`probe_domains` — DNS/TLS/HTTP, `collect_deadlines` — сроки от явного `--as-of`,
  `fingerprint` — отпечаток чужих контуров до/после), отчёт проверяется независимым чекером,
  а адресация сводок субагентов по `subagent_id` закрыта фиксом (иначе `graph run` с живым
  runtime вставал на первом шаге). Замер: рой из 13 хостов — пик 3 ребёнка, глубина 1,
  ≈$0.004 и 19 с; харнесс и отчёты — `experiments/2026-12-16_M4-swarms/`.
- **Верификация сводки (W11, сделано 14.12, 0.8.0).** Ответ на вопрос B2 «родитель сводку не
  верифицирует»: режимы `off` (по умолчанию, поведение 0.7.0 байт-в-байт), `self` (второй ход
  того же ребёнка, сводка остаётся от первого хода) и `reviewer` (отдельный `leaf` без
  инструментов, `max_iterations=1`, глубина проверяемого). Вердикт — JSON `{"ok", "issues",
  "corrected"}`; отказ не блокирует доставку и не меняет `status`, а добавляет блок «Проверка:
  не пройдена» в сводку и в контекст зависимого шага графа. Проверка идёт в границах бюджета
  дерева, рекурсии нет, повтор ребёнка не делается; `usage.subagents.verify` считает расход
  проверяющего отдельно от `spawned`/`statuses`. Детерминированный предфильтр отсекает
  `truncated`, пустые, короткие сводки и `[REPLAY_EXHAUSTED]`.
- **Контейнерный бэкенд (P2, Docker, сделано 14.12, 0.9.0).** Первый P2-пункт после
  контура: исполнение команд в одноразовом контейнере (`docker run --rm --init` на вызов).
  Секция `backends` профиля (`type`, `enabled`, `backends.docker`: образ `python:3.12-slim`
  или свой/с дайджестом, уровень `restricted`/`workspace`/`privileged`, сеть, `user`,
  `tmpfs`, `pids_limit`/`cpus`/`memory`, дополнительные `mounts`). Рабочая копия
  монтируется в `/workspace`, `cwd` отображается относительным путём, окружение
  передаётся именами (`-e NAME`) без значений и без `os.environ`. Код `125` — сбой
  docker CLI/демона (инфраструктурная ошибка), `126`/`127` — код команды; таймаут
  снимает контейнер. Выбор бэкенда — только явный (`backend_from_profile`), тихого
  отката на `local` нет: `run_command` и `until_bash` идут выбранным бэкендом,
  `doctor` показывает чек `docker`. Ограничения: ≈0.3–1 с на команду, bind mount на
  Windows, изоляция ≠ песочница, `until_bash` на `restricted` с `:ro` может падать.
- **Удалённый бэкенд (P2, SSH, сделано 14.12, 0.12.0).** Третий тип секции
  `backends` (`type: ssh`, `backends.ssh`): системный клиент `ssh` через
  `subprocess`, один процесс на команду (`-T`, `BatchMode=yes`,
  `StrictHostKeyChecking=yes` по умолчанию — fail-closed с подсказкой
  `ssh-keyscan`). Удалённая команда — `cd <remote_workdir>/<rel> || { echo
  prokop:remote-workdir-missing >&2 ; exit 1 ; } && exec <argv…>`
  с POSIX-цитированием каждого аргумента; `cwd` отображается относительным
  путём, синхронизации воркспейса нет. Окружение не форвардится (непустой `env`
  — ошибка, клиенту — только белый список переменных). Коды `0..254` — код
  команды, `255` классифицируется по stderr (`network`/`auth`/`host_key`/
  `identity`/`config`), нераспознанный `255` возвращается как результат;
  `ssh_options` — белый список `-o` (`ProxyCommand` и родственные запрещены);
  секция разбирается строго; `doctor` проверяет клиента через `ssh -G` без сети.
  Ограничения: нет `ControlMaster`, нужна POSIX-оболочка (`sh`/`bash`/`dash`),
  нет `level`/`command_timeout`, нет пароля и agent-форвардинга, флага
  `--backend` в CLI нет.
- **Голосовой контур (opt-in, сделано 14.12, 0.13.0).** Секция `voice`
  (`enabled: false` по умолчанию, `language="ru"`, `max_bytes=20 MiB`,
  `allow_remote=false`, `token_env` — только имя переменной). STT/TTS `http`
  по OpenAI-совместимому протоколу (`/audio/transcriptions` multipart,
  `/audio/speech` JSON; loopback по умолчанию, внешний URL только с
  `allow_remote: true`), `command` — argv без shell (`subprocess.Popen`),
  плейсхолдеры `{input}`/`{language}`/`{output}`, TTS-текст на stdin UTF-8,
  allowlist окружения `engine_env`, таймаут через `kill_tree`, лимит
  результата TTS 50 MiB. `VoiceService`: проверка размера по `stat` до чтения,
  `AUDIO_EXTENSIONS`, текст ≤10000 символов, атомарная запись. `VoiceIngest`
  и шов гейтвея: входящее голосовое Telegram (`getFile` + скачивание, лимит
  20 MiB) → транскрипт в ход (подпись сохраняется), ошибка → ответ «Не удалось
  распознать голосовое сообщение.» + `voice_failures`, ход не стартует; без
  `voice_ingest` поведение 0.12.0 байт-в-байт. CLI `voice transcribe|say`,
  чек `voice` в `doctor` без сети. Ограничения: MAX/VK не загружают аудио
  (`unsupported`), ответ голосом в мессенджерах, микрофон и live-стриминг —
  нет, движки не устанавливаются, command-движок синхронный в async-контексте.
- **Отказоустойчивость (opt-in, сделано 15.12, 0.14.0).** Секции `providers`,
  `trace`, `hooks` строгие и выключены по умолчанию: без них запросы к модели
  байт-идентичны, `traces/` и `state/health.json` не создаются. Ошибки
  провайдера классифицируются по статусу/исключению (`rate_limit`, `auth`,
  `transient`, `network`, `invalid`, `context`), `Retry-After` учитывается с
  потолком; `ResilientTransport` — единственный владелец ретраев (полный
  jitter, пул ключей: 429 → следующий ключ без ожидания, 401/403 → disable;
  `providers.fallback.chain` с триггерами, кулдаунами, залипанием в ходе и
  health-файлом), цикл делает одну попытку и не дублирует инструменты
  (`exec_id`). Трасса хода — JSONL в `traces/` при `trace.enabled: true`
  (`capture: redacted` по умолчанию, редакция секретов на записи, ретеншн,
  ошибка записи не роняет ход). Hooks — наблюдатели из кода
  (`on_tool_result`/`on_turn_end`/`on_session_end`) с очередью, таймаутом,
  сливом и изоляцией ошибок; ключи `command`/`exec`/`plugins` не исполняются.
  CLI: `providers health`, `trace show|export` (фильтры `--turn`/`--type`,
  `--format md|jsonl`), `doctor` (цепочка, ключи, трасса, предупреждения,
  `--live` с расходом токенов), `turn --json` с всегда присутствующими
  `usage.retries`/`provider_switches`/`trace_path`. Роутер при
  `router.enabled: true` без явных флагов владеет переключением сам
  (`providers.fallback` игнорируется), с явными флагами применяется
  `providers.fallback`. Ограничения: hooks-команды/плагины, стриминг и
  `stream_reset`, восстановление после аварии процесса, экспорт трасс во
  внешние системы и запись тела ответа в `model_call` для `ReplayTransport` —
  вне 0.14.
- **Task Engine (opt-in, сделано 15.12, 0.15.0).** Отдельный пакет `prokop.tasks`
  и каталог `<профиль>/tasks/` (`tasks.json` `{"version": 1, "seq": N,
  "tasks": [...]}` атомарно под `FileLock`, карантин битого
  `tasks.json.broken-<ts>`, `prompts/<id>.txt`, `journal/<id>.jsonl` с
  маскировкой секретов, `results/<id>.txt`); реестр
  `orchestrator/tasks.json` и его очередь не участвуют, схема `state.db` v2 не
  меняется. Модель задачи: поля `task_id, title, prompt_hash, status, priority,
  needs, executor, attempts, max_attempts, review, deadline, budget, max_wall_s,
  acceptance, session_id, turn_id, run_id, gate_id, pid, lease_until, started_at,
  finished_at, created_at, updated_at, result_path, error, tokens_in, tokens_out,
  cost, api_calls, note`; 9 статусов (`created`/`planned`/`running`/`waiting`/`review`/
  `completed`/`failed`/`cancelled`/`paused`), терминальные `completed`/`failed`/
  `cancelled`; жёсткая таблица `TRANSITIONS` с условными переходами (add без
  `needs` → `planned`, с `needs` → `created`; `created → planned` при готовых
  `needs`; retry `failed → planned` при `attempts < max_attempts`; `recover`
  зависшей `running` → `failed`); зависимости `needs` — DAG; `task_id` —
  `[A-Za-z0-9][A-Za-z0-9._-]{0,63}` без `..`; строгая сериализация и
  `prompt_hash = sha256[:16]`. Секция `tasks` строгая и opt-in (`enabled=false`,
  `max_parallel` 1..3, `max_attempts` 1..10, `max_wall_s=1800`, `review=false`,
  `max_tasks=1000`, `retention_days=30`, `stale_after_s=3600`); `run`/`resume`
  требуют `enabled: true`, `add`/`list`/`show` работают всегда. Исполнитель в
  0.15.0 только `turn` — один существующий ход агента с байт-стабильным
  промптом; lease/идемпотентность (повторный `run` при живой аренде не
  запускает второй ход), `max_parallel`, `max_wall_s` (задачи или секции),
  `deadline` (`deadline_exceeded`), `budget`, `review`, пауза на гейте
  (`waiting` + `resume`), изоляция ошибок runner'а (`TaskBusyError`). CLI
  `tasks add|list|show|run|resume|accept|reject|pause|cancel|retry|recover|prune`
  с `--json`, коды `0/1/2/3` (`3` — ожидание человека или активная аренда); ход —
  через существующие `_turn_async`/`run_turn_resume` (`source="task"`, `Budgets`);
  чек `doctor` `задачи`. Ограничения: один ход на задачу (`executor` только `turn`),
  нет демона и расписаний, нет слияния с `cron` и `orchestrator`, нет
  `graph`/`subagent`/shell как исполнителей, нет MCP/TUI-инструментов задач,
  `acceptance` — метаданные без машинной проверки, живые ходы в CI не проверяются,
  новых зависимостей и сети в тестах нет.

## 6. Память — доработки

| # | Идея | Приоритет/стоимость |
|---|---|---|
| 1 | W2 Recall 2.0: FTS5+триграммы, гибрид, дедуп, `superseded_by`, TTL, p95 ≤ 200 мс | P1, 5 дн |
| 2 | Русская морфология без embeddings: лемматизация/стемминг + словоформы (только после замера на реальных запросах) | P1, 1–2 дн |
| 3 | Ранжирование по свежести и типу (факты > дайджесты) в скоринге retrieval | P1, 0,5 дн |
| 4 | Полное забывание: `forget` чистит `memory.jsonl`+`memory_fts`+`messages_fts`, флаг `--all` | P1 (W2) |
| 5 | Редакция на записи: вырезать секреты/ПДн, TTL на дайджесты | P1, 1 дн |
| 6 | W4: подключить `compress_context` + инкрементальный `index_message` | P1, 0,5–1 дн |
| 7 | USER.md / user model (предпочтения, проекты, «не трогать») | P2, 2–3 дн |
| 8 | Session recall: суммаризация старых сессий без LLM + «что делал 3 дня назад» — **сделано в 0.19.0** (`prokop-memory-sessions`: `session_summary.py`, `recall.py`, `sessions summary|recall`, `memory.sessions`) | P2, 2–3 дн |

## 7. Устойчивость кода

| # | Идея | Приоритет/стоимость |
|---|---|---|
| 1 | Перенос в GitVerse + `openspec validate --all --strict` в CI (снять 25 коммитов и 2 месяца без прогона) | P0, Шаг 1 |
| 2 | Provider fallback-цепочка + пул ключей — **сделано 0.14.0** (`providers.fallback`, `providers.<имя>.keys`, `provider-resilience`) | P1, 5–6 дн |
| 3 | Retry с jitter + `Retry-After`, классификация transient/permanent — **сделано 0.14.0** (`ResilientTransport`, `ProviderError`) | P1 |
| 4 | Graceful degradation: падение памяти/индекса/MCP не роняет ход | P1, тестами |
| 5 | Идемпотентные миграции + версия схемы в `doctor` (`sessions.db`→`state.db`) | P1 (W2) |
| 6 | Chaos-тесты + replay-транспорты (`FaultInjectingTransport`/`ReplayTransport`) — оснастка и сценарии в 0.14.0 (`tests/fakes/resilience.py`), запись тела ответа в трассу для replay — следующий шаг | P2, 3–4 дн |
| 7 | Жизненный цикл subprocess: таймауты, `taskkill`/`killpg`, sweeper осиротевших | P1, в W9 |
| 8 | Детерминированные тесты (замороженные часы, реальный SQLite, `Barrier` вместо `sleep`) | P1 |

## 8. Безопасность / инъекции / галлюцинации

Инъекции:

| # | Идея | Приоритет |
|---|---|---|
| 1 | W5: зарегистрировать `run_command` с политикой (политика сейчас мертва) | P1, Шаг 1 |
| 2 | Untrusted-вывод = данные, не инструкции: делимитеры + скраб, не пускать в system-prompt | P1 |
| 3 | Path traversal / `SkillError` → JSON-ошибка (есть в M-1.3; продублировать на MCP) | P1 |
| 4 | MCP off по умолчанию + allow-list имён `mcp__<server>__<tool>` | P2 |
| 5 | Bench H3 (prompt injection) — измерить стойкость после harness | P2 |

Галлюцинации:

| # | Идея | Приоритет |
|---|---|---|
| 1 | Доказуемость: факт → `file:line`/URL/цитата/дата; нет источника → «не знаю» | P1 |
| 2 | Проверка перед докладом (валидатор/тест после решения, SOUL-чеклист) | P1 |
| 3 | Байт-стабильный system-prompt (обучение только в user/tool) | P1, инвариант |
| 4 | Бюджеты итераций/стенчасов против «убегания» цикла | P1 |
| 5 | Человек в контуре для необратимого (checkpoints + `ask`) | P1 |

## 9. Гейт изолированного теста

После каждого релиза (0.1.1, 0.2.0, 0.3.0, 0.4.0, 0.4.1, 0.5.0): чистый `PROKOP_HOME`, замороженные входы,
без секретов и сети (или mock), k прогонов по T1–T9 + новым задачам.

Метрики:
- **Стабильность:** 0 падений/исключений; время и стоимость на задачу; pass^k.
- **Самодостаточность:** доля задач, доведённых до конца без handoff человеку; число итераций
  до результата; доля запросов подтверждения.

Стартовые пороги: pass@1 ≥ 8/9, самодостаточность ≥ 80 %, 0 падений. Ужесточаются по мере релизов.

## 10. P2 — вне контура (не начинать до 0.5.0)

- Docker opt-in — **сделано в 0.9.0**: контейнерный бэкенд, уровни изоляции,
  выбор профилем, `doctor`. SSH-бэкенд — **сделано в 0.12.0**: opt-in, системный
  клиент, `remote_workdir`, категории `255`, `doctor` без сети.
- Gateway RU: VK-адаптер, группы/@mentions для MAX и Telegram, запуск гейтвея в рантайме.
- Model router + учёт стоимости — **сделано в 0.11.0**; Task Engine — **сделано
  в 0.15.0** (`prokop-task-engine`): opt-in очередь задач профиля
  (`<профиль>/tasks/`), 9 статусов и жёсткие переходы, DAG зависимостей, движок
  одного хода (`executor: turn`), lease/recover, CLI `tasks add|list|show|run|
  resume|accept|reject|pause|cancel|retry|recover|prune`, чек `doctor` `задачи`;
  `orchestrator`/`cron`/`graph`/`subagents` и `state.db` не тронуты.
- Голос — **сделано в 0.13.0 в ядре** (`prokop-voice`): opt-in секция `voice`,
  STT/TTS `http` OpenAI-совместимый и `command` (argv без shell, stdin TTS),
  loopback по умолчанию + `allow_remote`, `VoiceService`/`VoiceIngest`, входящий
  голос Telegram (транскрипт в ход), CLI `voice transcribe|say`, чек `doctor`.
  Без ответа голосом в мессенджерах, MAX/VK загрузки аудио, микрофона,
  wake-word и live-стриминга.

## 11. Порядок на ближайшие 2 недели

1. Commit плана + восстановление `ПРОЕКТ.md` + правка PRODUCT_SPEC/SOUL.
2. Вынос `quota`/`promo`+guard в форк (0 портов), `require_quota` без импорта квот, W5.
3. Перенос репозитория в GitVerse (главный репо), пуш, `openspec validate` в CI, bump `0.1.1`,
   починить цифры тестов.
4. Параллельно: bench-harness изолированный + метрика самодостаточности.
5. W2 recall → W4 → W3 learning loop (релиз 0.2.0, гейт теста).

## 12. Исполнение (роли)

| Гейт | Роль (субагент) | Что делает |
|---|---|---|
| — | **HERMES** | ставлю задачу, веду трекер, принимаю фактом |
| — | **gitverse (GITVERSE)** | перенос репозитория с GitHub в GitVerse, токены/SSH, ветки, релизы, диагностика |
| G1 | **архитектор** | план правки: задачи, файлы-контракты, порядок, критерии приёмки |
| G2–G3 | **кодер** | правит код по одной задаче в изолированной копии |
| G3 | **тестировщик** | красный тест, воспроизведение, независимый прогон |
| G4 | **код-ревьюер** | вердикт по диффу: accept / changes, замечания по файлам |
| G6 | **интегратор** | мерж, полный прогон, откат, закрытие прогона |

Правило: один этап = один OpenSpec-change = одна ветка = один релиз. Исполнители в трекер
не пишут — только HERMES и `prokop`/`harnessctl` под блокировкой. Владелец — приёмка фактом
и гейт изолированного теста.
