# prokop — продуктовая спецификация

Версия: 0.32.0 · Статус: публичный релиз · Лицензия: MIT

## 1. Обзор продукта

**prokop** — **универсальный агент-оркестратор-ассистент**: ядро для построения автономных агентов. Поставляется как
Python-пакет (`pip install -e src`), Docker-образ и интеграция с [opencode](https://opencode.ai)
(MCP-сервер `prokop` + агент `prokop`). Реализовано по поведенческой спецификации
(`openspec/`), покрыто 5157 тестами (3 skipped, собрано 5160) и проверкой установки в контейнере.

### 1.1 Цель
Дать разработчику готовое, расширяемое, проверенное ядро агента (цикл, инструменты,
память, планировщик, делегирование, исполнение команд), не привязанное к конкретной модели.

### 1.2 Не-цели (0.1)
- Графический интерфейс / десктоп-приложение.
- Реальные адаптеры мессенджеров (гейтвей даёт только абстракцию).
- Обучение/дообучение моделей.

## 2. Пользователи и сценарии

| Роль | Сценарий |
|---|---|
| Разработчик агентов | Встраивает `prokop` как библиотеку, добавляет свои инструменты |
| Инженер автоматизации | Планирует отложенные задания, исполняет команды |
| Пользователь opencode | Общается с агентом `prokop`, зовёт `prokop_agent_turn` и др. |

## 3. Функциональные требования

### 3.1 Ядро
- **Цикл хода (`loop`)**: пролог → итеративный вызов модели с инструментами → финализация.
  Прерывание/steer/redirect, стриминг дельт, бюджеты итераций и настенных часов,
  ретраи с классификацией ошибок, аренда сессии от параллельных ходов.
- **Инструменты (`tools`)**: декларативный реестр, наборы (toolsets) с композицией,
  коэрция аргументов по схеме, разрешения и жёсткий блок-лист опасных команд,
  прогрессивное раскрытие при разрастании поверхности.
- **Навыки (`skills`)**: процедурная память — структура навыка, доступ,
  создание/патч, куратор жизненного цикла (архив без удаления).
- **Самообучение (`learning`)**: сигналы сложности хода (`signals`), nudge в
  конце хода как tool-сообщение (системный промпт байт-стабилен), кандидаты в
  навыки (`candidate`: статусы, ключи, `seen_count`, лимит в день), явный
  `prokop skills promote` (автопубликация запрещена), импорт карточек практик
  (`practices`, стык с SERV_PRACTICA), редакция секретов (`redact`), куратор
  по метрикам.
- **Политики безопасности (`security`)**: `security/policy.py` — правила
  `allow`/`ask`/`deny` для команд и путей, единая точка решения с
  фиксированным приоритетом; `security/audit.py` — журнал решений JSONL;
  `security/redact.py` — маскирование секретов; CLI `security show|check|audit`.
  Слой политик, не песочница.
- **Память (`memory`)**: контракт провайдеров, менеджер (встроенный первый,
  максимум один внешний), впрыск контекста в пользовательское сообщение.
- **Память 3.0 (`memory.sessions`/`memory.sources`, 0.19.0, opt-in)**:
  по умолчанию `enabled: false` — поведение 0.18.1 байт-в-байт.
  - *журнал сообщений* (`TurnJournal`): роли `user`/`assistant`/`tool`,
    метаданные `message_meta` (source, channel, chat_type, chat_id, thread_id,
    author_id, author_name), `user` без `<memory-context>`, `assistant` с
    сокращёнными отредактированными `tool_calls`, `tool` — однострочная сводка
    (`tool_summary_chars=600`), `delegate` → `source="subagent"`; суффикс
    `result.messages` после `history`, при `resume` без дубля `user`,
    fallback для `FakeTurn`; редакция `redact_for_storage`, лимиты
    `message_max_chars=20000`/`max_messages_per_session=5000`, best-effort;
    аддитивные таблицы `state.db` (`message_meta`, `session_summaries` + FTS5
    и триграммы), `SCHEMA_VERSION` остаётся 2, `messages` не менялась;
  - *саммари сессий без LLM* (`memory/session_summary.py`): детерминированные
    разделы `Сессия`/`Источник`/`Период`/`Тема`/`Участники`/`Что сделано`/
    `Открытые вопросы`/`Факты`, бюджет `summary_max_chars=1200`, редакция
    секретов и ключевых слов;
  - *recall* (`memory/recall.py`): `parse_time_window` RU/EN/ISO («сегодня»,
    «вчера», «N дней назад», «неделю назад», «на прошлой неделе», `YYYY-MM-DD`),
    поиск по окну/FTS саммари и сообщений, scope `ALL`/`LOCAL`/`source_key`,
    `format_recall_block` → «Из прошлых сессий:» (`recall_budget_chars=800`,
    `recall_limit=5`), впрыск через `prefetch_parts` в `<memory-context>`;
  - *память источников* (`memory/sources.py`, `<профиль>/sources.db`,
    `user_version=1`, WAL): `sources`/`participants`/`source_events`/
    `source_notes`/`source_meta`, `source_key="<platform>:<chat_type>:<chat_id>"`;
    текст сообщений не хранится; `SourceMemory.observe_event` из gateway до
    адресации, `observe_update` (MAX `bot_added`/`bot_removed`, Telegram
    `my_chat_member`/`chat_member`, VK — `None`), `chat_info` один раз на
    новый источник (таймаут 5 с, кулдаун 24 ч), `render_card` ≤
    `prompt_budget_chars=600`, участники ≤ `max_participants_in_prompt=10`,
    `role="unknown"`; инструменты `source_note`/`source_read` только при
    `memory.sources.enabled` и только в gateway-чате;
  - *scope и приватность*: `memory_records.source` (nullable, идемпотентный
    `ALTER TABLE`), `allowed_sources` (группа/канал/ЛС — `{None, "", свой
    source_key}`, CLI/TUI/chat — `{None, ""}`, операторский `memory search` —
    без фильтра), изоляция групп/каналов/ЛС/CLI, редакция секретов/ПДн и логи
    без текста сообщений;
  - *CLI*: `sessions summary <id> [--refresh]`, `sessions recall <query>
    [--limit] [--json]`, `sessions prune [--days N]`, `memory sources
    list|show|note`, `memory forget --source|--platform|--purge` (`--all`
    сохраняет `removed == {"jsonl","index","messages"}`, `messages.content` не
    удаляется; `--purge` удаляет журнал), `memory search --json` + `journal`/
    `journal_count`/`summaries`, `doctor` — read-only чек «память 3.0»;
  - *проводка*: TUI/CLI/gateway/tasks; при включённом журнале `TurnJournal` —
    единственный писатель, при выключенном — прежнее поведение; ходы `graph`
    через `GraphRunner` журнал не пишут.
  - *вне 0.19.0*: LLM-саммаризация, embeddings, rerank, семантический поиск,
    web-UI/TUI-экраны, межпрофильный обмен, отдельные сессии субагентов,
    авто-вызовы списков участников/ролей сверх одного `chat_info`, медиа и
    голос.
- **Хранилище сессий (`store`)**: SQLite + полнотекстовый поиск (FTS5, стандартный
  и триграммный индексы), поиск по сессиям с якорным окном, экспорт/импорт;
  в 0.19.0 — журнал ходов (`store/journal.py`), аддитивные `message_meta` и
  `session_summaries` (FTS саммари и поиск журнала в `store/search.py`).
- **Провайдеры моделей (`providers`)**: декларативные профили, реестр с приоритетами,
  провайдер-агностичное переключение модели без правки кода. **Устойчивость
  (0.14.0, opt-in)**: классификация ошибок `ProviderError` (`rate_limit`, `auth`,
  `transient`, `network`, `invalid`, `context`), `ResilientTransport` —
  единственный владелец ретраев (полный jitter, `Retry-After`, `max_wait_s`),
  пул ключей `providers.<имя>.keys`/`env_vars`/`key_strategy`, фолбэк-цепочка
  `providers.fallback.chain` с триггерами, кулдаунами, залипанием в ходе и
  `state/health.json`, однократное исполнение инструментов (`exec_id`).
- **Модельный роутер (`routing`, 0.11.0, opt-in)**: локальный эвристический
  классификатор (`text`/`code`/`long_context`/`tools`/`vision`/`subagent`, без
  сети и LLM), `Router`/`RoutedTransport` с fallback по `ErrorKind`, липким
  кандидатом и байт-стабильным промптом, стоимость по `usage` в единицах
  `*_per_1k`, `CostBudget` сессии/дня (`refuse`/`downgrade`) с ledger
  `<профиль>/usage/cost.json`, CLI `models list|route`, `usage`, чек `router`
  в `doctor`; TUI и явные `--model`/`--provider` без роутера.
- **Трасса хода и hooks (0.14.0, opt-in)**: JSONL `traces/<session_id>.jsonl`
  при `trace.enabled: true` (`capture: metadata|redacted|full`, редакция
  секретов на записи, ретеншн, `trace show|export`); hooks-наблюдатели
  `on_tool_result`/`on_turn_end`/`on_session_end` с очередью, таймаутом,
  сливом и изоляцией ошибок (`command`/`exec`/`plugins` не исполняются);
  `usage.{retries,provider_switches,trace_path}` в `turn --json` всегда.
- **Task Engine (`tasks`, 0.15.0, opt-in)**: отдельный пакет `tasks/` и каталог
  `<профиль>/tasks/` (реестр `tasks.json` `{"version": 1, "seq": N, "tasks": [...]}`
  атомарно под `FileLock`, карантин битого `tasks.json.broken-<ts>`,
  `prompts/<id>.txt`, `journal/<id>.jsonl`, `results/<id>.txt`;
  `orchestrator/tasks.json` не участвует). Модель `Task` с 9 статусами (`created`,
  `planned`, `running`, `waiting`, `review`, `completed`, `failed`, `cancelled`,
  `paused`), терминальные `completed`/`failed`/`cancelled`, жёсткая таблица
  переходов и условные правила (готовые `needs`, retry `failed → planned` при
  `attempts < max_attempts`, `recover` зависшей `running` → `failed`),
  зависимости `needs` — DAG, `task_id` `[A-Za-z0-9][A-Za-z0-9._-]{0,63}` без
  `..`, в записи только `prompt_hash = sha256[:16]`, `max_wall_s` и `budget` —
  потолки хода, `acceptance` — метаданные; строгая секция `tasks`
  (`enabled=false`, `max_parallel` 1..3, `max_attempts` 1..10,
  `max_wall_s=1800`, `review=false`, `max_tasks=1000`, `retention_days=30`,
  `stale_after_s=3600`); движок одного хода (`executor: "turn"`, `TaskEngine`/
  `TaskRunner`/`TaskRunOutcome`/`RunResult`, lease, идемпотентность,
  `max_parallel`, `max_wall_s`, `deadline` (`deadline_exceeded`), `budget`,
  `review`, пауза гейта `waiting` + `resume`, `recover`, изоляция ошибок runner'а,
  `TaskBusyError`); CLI `tasks add|list|show|run|resume|accept|reject|pause|
  cancel|retry|recover|prune` с `--json` (коды `0/1/2/3`; `add`/`list`/`show` без
  opt-in и без сети; `run`/`resume` требуют `tasks.enabled: true`, ход — через
  существующие `_turn_async`/`run_turn_resume` с `source="task"` и `Budgets`);
  чек `doctor` `задачи` (секция и реестр; битый — предупреждение, код `0`).
- **Веб-поиск и чтение страниц (`web`, 0.16.0, opt-in)**: строгая секция
  `web` (`enabled: false` авторитетен, `provider` `ddg|searxng|mojeek|brave|serpapi`,
  `base_url`, `api_key_env` — только имя переменной, лимиты `timeout_s`
  1..30/`max_results` 1..10/`max_fetch_chars` 200..20000/`max_fetch_bytes`
  1024..10000000/`max_calls_per_turn` 1..50/`cache_ttl_s` 0..3600/
  `cache_max_entries` 1..1000). Набор `web`: `web_search(query, limit)` →
  `[{title, url, snippet, published_at}]`, `web_fetch(url, max_chars)` →
  `{title, text, url, truncated}`, ошибки — JSON `{"error": ...}` без
  исключений наружу. SSRF: только `http`/`https`, запрет `user:pass@`, все
  разрешённые IP публичные (явные сети IPv4/IPv6 + IPv4-mapped), pinned IP
  (URL с IP + `Host` + SNI), `follow_redirects=False`, `trust_env=False`,
  ручные редиректы ≤3, whitelist content-type, потоковое чтение до лимита
  байт, очистка HTML stdlib и `<title>`. Кэш in-process `OrderedDict` (ключ
  с `session_id`/`turn_id`, TTL, ≤ `cache_max_entries`, глобально ≤512);
  лимит K с учётом кэш-хитов и scope хода (`ContextVar`, bind/reset в
  `AgentTurn.run`/`resume`); логи без запроса/содержимого/ключей; `doctor`
  чек `веб` без сети.
- **Браузерный провайдер и JS-рендер (`web.browser`, `fetch_render`, 0.17.0,
  opt-in extra `browser`)**: явный `provider: browser` (движок только `bing`,
  `search_url` — http/https шаблон ровно с одним `{query}`, локаль `ru-RU`,
  viewport 1366×768, один браузер и контекст на вызов, закрытие в `finally`,
  пула нет); выдача Bing из `li.b_algo` (`h2 a` + первый `p`, раскрытие
  `bing.com/ck/a?...&u=a1<base64url>`, только http/https) → тот же JSON
  `[{title, url, snippet, published_at}]`; `fetch_render: off|fallback|always`
  (порог 200 символов, без фолбэка при ошибках HTTP-пути/SSRF/таймауте;
  `always` — без HTTP-вызова) → `{title, text, url, truncated}`; SSRF
  браузерного пути: `BrowserGuard` проверяет старт и `page.url`, route-хендлер
  абортирует навигацию/субресурсы на приватные адреса и `file:`/`javascript:`
  (`WebBlockedError`), `image`/`media`/`font` не загружаются; ошибки Playwright
  маскируются («браузер: не удалось открыть страницу» / «браузер: ошибка
  рендера»), таймаут — «таймаут браузера (Xs)»; Playwright импортируется
  лениво (optional extra `browser`: `playwright>=1.45,<2`, плюс вручную
  `playwright install chromium`); `doctor` проверяет наличие `playwright`, если
  задействован браузер (`provider: browser` или `fetch_render != off`), без
  импорта и сети; кэш/K/scope и схемы инструментов не меняются.
- **Документы (`documents`, 0.16.0)**: парсер Markdown-подмножества
  (заголовки 1–3, абзацы, списки, pipe-таблицы с `|---|`, код, инлайн),
  нумерация `1`/`1.1`/`1.1.1` с якорями `sec-…`, `DocumentError`; шаблоны
  `report` («Отчёт»), `spec` («ТЗ»), `guide` («Инструкция») с подписями
  RU/EN и CSS A4; HTML5 с титулом/TOC/экранированием и без номеров страниц;
  PDF (ReportLab лениво, встраиваемый TTF `/FontFile2`, `TableOfContents` +
  `multiBuild`, колонтитул «Стр. N из M») и DOCX (python-docx лениво,
  `Heading 1..3`, `List Bullet`/`List Number`, `Table Grid`, `Courier New`,
  поле `TOC`, `PAGE`/`NUMPAGES`, Calibri) — optional extra `docs`
  (`reportlab>=4.0,<6`, `python-docx>=1.1,<2`), без extra — понятная
  `DocumentError`; `documents.font_path` + автопоиск TTF; `build_document`
  (валидация, workspace/политика путей, дата по умолчанию, атомарная
  запись, только `DocumentError`); инструмент `document_create` (набор
  `documents`) и CLI `prokop docs build|templates`; `doctor` чек `документы`.
- **Транспорт (`transport`)**: вызовы модели в режиме `chat_completions`
  (сериализация tool_calls в OpenAI-формат для корректного кругового вызова).
- **Гейты и журнал (`gates`, `runs`)**: durable-пауза подтверждения в
  `state.db` (ответ и продолжение хода отдельной командой, код возврата `3`),
  журнал прогона `log.jsonl` с байтовым курсором и экспортом
  `journal`/`handoff`; секреты маскируются на записи и экспорте.
- **Граф шагов (`graph`)**: Python-DSL плана (`step`, `fan_out(branches,
  limit)`, `when(pred, then, else_)`, `wait(attention)`, `loop(body, until,
  until_bash)`), зависимости `needs` и структурный хеш; валидатор с 15
  кодами и путём узла до запуска; раннер с топологическим порядком,
  fail-closed, общим семафором прогона и `max_steps` по фактическим шагам;
  пауза `wait` поверх `gates` (код возврата `3`) и продолжение `resume` по
  `structure_hash` через снимок в `turns.state`; CLI
  `graph validate|run|resume|show`. `until_bash` проходит политику и аудит
  так же, как `run_command`.

### 3.2 Обвес
- **Планировщик (`cron`)**: разбор расписаний (длительность / «каждые …» / крон /
  ISO-время), тикер, исполнение «без агента» (скрипт), доставка результата,
  переживание перезапуска.
- **Субагенты (`subagents`)**: делегирование через инструмент `delegate` (набор
  `subagents`, по умолчанию выключен), изоляция ребёнка, роли лист/оркестратор,
  глубина 1..5, бюджеты ребёнка и дерева в исполнении, асинхронная сессионная
  доставка сводки, read-only наследование памяти.
- **Командная строка (`cli`)**: команда `prokop` — `turn`, `chat`, `tui`,
  `sessions`, `skills`, `providers`, `config`, `doctor`, `cron`, `mcp`,
  `checkpoints`, `security`, `memory` (в 0.19.0 — подкоманда `sources` и
  `sessions summary|recall|prune`), `graph`, `tasks`, `docs`, `gateway`,
  `voice`, `trace`, `models`, `usage`,
  `runs`, `gates`, `turns`; `--json`, фиксированные коды возврата 0/1/2/3,
  кроссплатформенный stdio; локальные команды без ключа и сети.
- **Терминальный интерфейс (`tui`, extra `tui`)**: `prokop tui` на
  `prompt_toolkit` (ленивый импорт, без extra — деградация): редактирование,
  история, статусная строка, слэш-команды, потоковый вывод, запись сессии;
  при включённом журнале 0.19.0 сообщения пишет `TurnJournal`, при
  выключенном — прежнее поведение.
- **MCP-клиент (`mcp`)**: JSON-RPC 2.0 поверх stdio (без MCP SDK), секция
  `mcp.servers` профиля (по умолчанию выключены), инструменты серверов в
  реестре ядра под именами `mcp__<сервер>__<инструмент>`, CLI
  `mcp list|tools|call`.
- **Снимки состояния и откат (`checkpoints`)**: `prokop checkpoints
  list|create|restore|prune` — снимки путей, безопасный откат (лишние файлы
  только по флагу), страховочный снимок, потолки и игнорирование; инструмент
  `checkpoint` для агента (тулсет `checkpoints`).
- **Голос (`voice`, 0.13.0, opt-in)**: секция `voice` (`enabled: false`,
  `language="ru"`, `max_bytes=20 MiB`, `allow_remote=false`, `token_env` —
  имя переменной); движки `http` (OpenAI-совместимые `/audio/transcriptions`
  multipart и `/audio/speech` JSON, loopback по умолчанию) и `command`
  (argv без shell, `{input}`/`{language}`/`{output}`, stdin TTS, allowlist
  `engine_env`, `kill_tree`); `VoiceService`/`VoiceIngest`, входящий голос
  Telegram → транскрипт в ход (`voice_failures` при сбое); CLI
  `voice transcribe|say`, чек `doctor` без сети; MAX/VK — `unsupported`.
- **Оркестрация (`orchestrator`, W9)**: заменяет ручной спавн headless-сессий
  opencode — `spawn`/`collect`/`reporter` (репорт в трекер `off`/`file`/`mcp`),
  реестр проектов/сессий из `opencode.db` read-only и детерминированный роутер
  (`#project:<alias>`, ключевые слова, `cwd`), очередь с семафором 2–3 и
  сериализацией по проекту, sweeper осиротевших `opencode run`, cron-цель
  `opencode`; инструменты `prokop_orchestrate`/`_status`.
- **Терминальные бэкенды (`backends`)**: локальный бэкенд — спавн на команду,
  снимок окружения, обрезка вывода «голова+хвост» со свалкой; Docker
  (**opt-in**, 0.9.0) и SSH (**opt-in**, 0.12.0) — см. «Ограничения».
- **GUI-автоматизация (`computer`)**: захват экрана/окон (som/vision/ax),
  клики и ввод по индексам элементов или координатам, скролл/драг, клавиши,
  окна и фокус; бэкенды — cua-driver (Windows/macOS/Linux) и локальный
  Windows; мультимодальная доставка скриншотов модели.
- **Гейтвей (`gateway`)**: ключ сессии, нормализованное событие, контракт адаптера,
  авторизация отправителя, защита от параллельных ходов, кэш агентов, подготовка
  ответа; ограничения хода — домен-нейтральный шов `hooks` и `budget_factory`.
  Квоты, промокоды и планы в ядро не входят: пакет `prokop_access` (0 портов).
  В 0.18.0 (**MAX-группы, каналы и файлы**, `prokop-max-groups`): белый список
  чатов `allowed_chats` (чат вне непустого списка запрещён даже при `allow_all`),
  per-platform `require_mention` (наследование глобального), встроенные команды
  `/start`/`/help`/`/id` без модели (`/id` показывает и `chat_id`, и `user_id`),
  события MAX `bot_started` → `/start`, `bot_added`/`bot_removed` только в лог,
  `message_edited`/self-loop игнор, `message_id`/`is_callback`, ответ в `chat_id`
  с `reply_to` только в первой части; тулсет `chat` и инструмент
  `send_file(path, caption)` (только в чате, путь внутри `workspace_root`,
  denylist секретов, ≤50 МБ, подпись ≤1024, тулсет не в `DEFAULT_ENABLED`);
  фикс загрузки MAX (multipart с boundary без ручного `Content-Type`, имя ≤200,
  MIME части, токен из `token`/`fileId`/`url`/`photos.photoIds`, ретраи
  `attachment.not.ready`/`errors.process.attachment.file.not.processed`
  5/15/45/90 с с инъекцией `sleep_fn`); CLI `gateway status` показывает
  `allowed_chats`, эффективный `require_mention` и `toolsets.enabled`; шаблон
  навыка `docs/skills/max-community/SKILL.md`.
  В 0.20.0 (**MAX входящие фото и зрение**, `prokop-max-media-vision`):
  `MaxAdapter._content` предпочитает `payload.url` из Update (fallback —
  `token`); `fetch_attachment` — только `http(s)://`, хосты MAX/CDN
  (`MAX_TOKEN_HOSTS` + поддомены), `Authorization` только на них, literal
  IP/чужой хост/не-URL отклоняются до запроса, лимит 20 MiB по
  `content-length` и потоково, `filename`/`content_type`, сбой → `None` +
  warning без токена/URL; `gateway/vision.py`: `VisionDescriber`,
  `OpenAIVisionDescriber` (OpenAI-совместимый `/chat/completions`,
  `image_url` data URL, ключ только из `api_key_env`) и `MediaIngest`
  (`PHOTO` → fetch → describe → `[Изображение: описание]` с сохранением
  подписи; заглушки без зрения/при сбое); `GatewayRuntime(media_ingest=...)`
  вызывает ingest для `PHOTO` до хода (`media_ingest=None` — поведение
  0.19.0); конфиг `auxiliary.vision` (`provider`/`model`/`base_url`/`timeout`/
  `api_key_env`, дефолты `base_url`: `gigachat` → `http://127.0.0.1:8787/v1`,
  `openai-compatible`, `openrouter`; строгий разбор `auxiliary`), проводка
  `_build_gateway_runtime`/`gateway_run`.
  В 0.21.0 (**OCR через DeepSeek OCR API**, `prokop-ocr`, **opt-in**):
  секция `ocr` (`enabled: false` по умолчанию — поведение 0.20.0
  байт-в-байт; `provider: deepseek`, `api_key_env: DEEPSEEK_API_KEY`,
  `base_url: https://api.deepseek.com/v1`, `timeout_s: 180`, `max_chars:
  12000`, `purpose: text_recognition|rich_layout_recognition`,
  `fallback_vision: true`, `min_text_chars: 20`, `max_file_bytes: 104857600`;
  строгий `OcrConfig`/`ocr_config_from_dict`, `api_key` в конфиге запрещён);
  `DeepSeekOcrEngine` (`POST {base_url}/tools/ocr`, multipart `file` +
  `purpose`, `Authorization: Bearer` из `api_key_env`, `pages[].text`,
  `page_count`, `truncated`, error-in-200, ретраи только транзиентных
  429/500/503/504/сеть/таймаут/сообщений, 400/402/408/413 и «did not
  finish» без ретраев, `strip_layout_tokens`, без утечек ключа/байтов/
  текста, `CancelledError` пробрасывается, `aclose` только своего клиента);
  `MediaIngest` для `PHOTO`: fetch → OCR (таймаут `timeout_s + 5`) → при
  тексте ≥ `min_text_chars` блок `[Текст на изображении: …]` (подпись
  сохраняется, describer не вызывается), иначе/ошибка/пусто →
  `fallback_vision` + describer → прежний `[Изображение: …]`, без describer —
  заглушка; подсказка «таблиц/table/разметк/структур» → `rich_layout_
  recognition`; `ocr=None` — поведение 0.20.0 байт-в-байт; проводка
  `_build_gateway_runtime`/`gateway_run` (создание движка при
  `ocr.enabled`, закрытие best-effort); CLI `prokop ocr <file> [--layout]
  [--purpose …] [--max-chars N] [--json]` (требует `ocr.enabled: true`,
  ключ из env, проверки файла/лимита, коды 0/1, JSON `ok/purpose/
  page_count/text/pages/truncated` или `ok:false,error`); тулсет `ocr`
  (`includes: ["core"]`, инструмент `ocr_recognize(path, purpose?,
  max_chars?)`, не в `DEFAULT_ENABLED`, путь только в workspace + denylist
  секретов + лимит, при `ocr.enabled=false` — JSON error, ошибки — JSON без
  исключений; `build_toolbelt(Config())` не изменился).
  В 0.23.0 (**MAX документы → OCR**, `prokop-max-docs-ocr`): `MediaIngest`
  обрабатывает `DOCUMENT` (первое вложение через `fetch_attachment`; имя из
  вложения/URL или `file.<ext>` по content-type; PDF/DOC/DOCX/PPT/PPTX и
  JPEG/PNG/GIF/WebP/BMP/TIFF; OCR с таймаутом `timeout_s + 5`): при тексте
  ≥ `min_text_chars` — `[Текст из файла: …]` (подпись сохраняется, describer
  не вызывается); заглушки — «распознавание документов не настроено» (без
  OCR, без скачивания), «формат не поддерживается для OCR», «текст
  распознать не удалось», `[Пользователь прислал файл; загрузка не удалась]`;
  `GatewayRuntime` вызывает `media_ingest` для `PHOTO` и `DOCUMENT`
  (запасной `[Пользователь прислал файл]`, `media_ingest=None` — прежнее
  поведение), адресация не менялась; `MaxAdapter._attachment_filename` для
  офисных типов и изображений. OCR-улучшения: подсказка `table` по границе
  слова (`\btable\b`), один повтор `rich_layout_recognition` →
  `text_recognition` при пустом/коротком тексте, усечение `pages` по
  `max_chars` в движке и инструменте, CLI `--max-chars` 200..200000.
  Встроенный профиль провайдера `gigachat` (`gigachat-proxy`/`giga`,
  `http://127.0.0.1:8787/v1`, `GIGACHAT_PROXY_KEY`, `supports_vision`,
  `supports_health_check`) в `providers/builtin.py`.
- **Почта (`mail`, 0.22.0, opt-in)** (`prokop-mail-calendar`): секция `mail`
  (`enabled: false` авторитетен, `credentials_path`, `allow_write: false`,
  `timeout_s: 20.0`, `max_list: 20`, `max_chars: 20000`,
  `max_search_results: 50`, `max_attachments: 10`,
  `max_attachment_bytes: 10485760`, `max_message_bytes: 5242880`; строгий
  `MailConfig`/`mail_config_from_dict`, секретов в секции нет);
  `mail.json`-совместимые креды (`default`, `accounts`: `login`, `password`,
  `from_name`, `password_kind`, `imap_host`/`imap_port`,
  `smtp_host`/`smtp_port`, `smtp_starttls`), путь `credentials_path` →
  `MAIL_CREDS` → `<профиль>/secrets/mail.json`; stdlib IMAP/SMTP (MUTF-7
  папки, `SELECT readonly` + `BODY.PEEK[]` — чтение не ставит `\Seen`,
  поиск ISO→`DD-Mon-YYYY`, `In-Reply-To`/`References`, `SMTP_SSL`/
  `STARTTLS`); вложения только внутри workspace/из workspace (безопасные
  имена, `_2`, лимиты, `skipped`); 9 инструментов `mail_*` (async через
  `to_thread`, JSON-ошибки, схемы без `"type": [...]`); CLI `prokop mail
  accounts|folders|list|search|read|flag|send`; `doctor` чек «почта»;
  навык `docs/skills/mail/SKILL.md`.
- **Яндекс.Календарь (`calendar`, 0.22.0, opt-in)** (`prokop-mail-calendar`):
  секция `calendar` (`enabled: false`, `provider: yandex|yandex_calendar` →
  `yandex`, `credentials_path`, `allow_write: false`, `base_url:
  https://caldav.yandex.ru`, `token_url: https://oauth.yandex.ru/token`,
  `timeout_s: 20.0`, `default_days: 7`, `max_events: 100`,
  `max_description_chars: 4000`; строгий `CalendarConfig`, URL без
  userinfo); `yandex_calendar.json` + OAuth refresh (атомарная запись под
  `FileLock`, `chmod 600`, сохранение `redirect_uri`/прочих ключей,
  400/401 → «нужна повторная авторизация»); CalDAV на `httpx` + stdlib XML
  (discover home, PROPFIND календарей, REPORT `calendar-query`, PUT
  `If-None-Match`/`If-Match`, DELETE, 401 → один refresh+повтор); ручной
  ICS (timed в UTC, all-day `VALUE=DATE`, TZID-карта 11 зон + MSK, RRULE,
  VALARM, складки, битый ICS не падает); 8 инструментов `cal_*`; CLI
  `prokop calendar list|events|today|week|create|update|delete`; `doctor`
  чек «календарь»; навык `docs/skills/calendar/SKILL.md`. Общее: opt-in
  авторитетен (без флагов не помогают `toolsets.enabled: [all]`/`["*"]`,
  `disabled` сильнее), порядок `web → ocr → mail → calendar → subagents`,
  `delegate` последний, `build_toolbelt(Config())` не изменился.

  В 0.24.0 (**надёжность по аудиту**, `prokop-audit-0240`): `mail move` —
  `UID MOVE` или `UIDPLUS` (`COPY`+`STORE \Deleted`+`UID EXPUNGE <uid>`),
  иначе отказ без мутаций, папочный `EXPUNGE` не используется; `calendar
  update_event` патчит исходный `raw_ics`/GET, сохраняя неизвестные поля
  (`ATTENDEE`/`EXDATE`/`RECURRENCE-ID`/`CATEGORIES`/`X-*`/VALARM/другие
  VEVENT), неизвестные ключи отклоняются, `find_event` — REPORT UID с
  фактическим href/etag/raw_ics; `cron`: `JobStoreError` без перезаписи
  реестра, `.bak`, `run_id`/`run_state`, claim до эффекта, выполнение и
  доставка вне блокировки, outbox с повтором, `store_error`/
  `delivery_errors`/`delivery_pending`/`interrupted`/`warnings`, отказ
  prompt-only без `opencode…` и неподдерживаемых целей, `cron add --target`;
  `TaskJournal.read` ловит `OSError`; `tzdata>=2024.1` и warning неизвестной
  зоны; CI `smoke` + `src[dev,docs]`, hygiene только production, Dockerfile
  multi-stage test/runtime. Ограничения: cron at-least-once, outbox без
  TTL/лимита попыток, legacy prompt-задания с предупреждением; живые
  IMAP/CalDAV и Docker build не тестировались локально.

  В 0.25.0 (**модуль размышления**, `prokop-reasoning-0250`):
  `REASONING_EFFORTS = ("low","medium","high")`, `normalize_reasoning_effort`
  и строгая валидация `model.reasoning_effort`,
  `auxiliary.<slot>.reasoning_effort`, `router.models.<name>.reasoning_effort`;
  `run_turn_once` → `AgentTurn(..., reasoning_effort)` → `TransportConfig` →
  `prepare_request`; `RoutedTransport` отдаёт приоритет
  `spec.reasoning_effort` над глобальным значением; суб-агенты pass-through;
  `ProviderProfile`: `supports_reasoning`, `reasoning_effort_field`,
  `reasoning_effort_values` (builtin openai-compatible/openrouter/deepseek/
  gigachat True; anthropic/ollama False), неподдерживающим поле не
  отправляется с warning; `OpenAIVisionDescriber(..., reasoning_effort)` +
  `auxiliary.vision.reasoning_effort`; reasoning не пишется в journal/API,
  trace full маскирует секреты, metadata вырезает, redacted усекает.
  Ограничения: уровни только low|medium|high, провайдерские форматы Anthropic
  thinking не реализованы, плагины без `supports_reasoning` поле не получают,
  UI/стриминг reasoning и live-оценка вне релиза.

  В 0.27.0 (**календарь без потери данных**, `prokop-calendar-0270`):
  `CalendarService.update` передаёт в `update_event` только явно запрошенные
  поля. При правке не-датовых полей ICS патчится точечно: `DTSTART`/`DTEND`
  и `TZID` остаются прежними, а исходные `VALARM` (включая `ACTION:EMAIL`,
  `REPEAT`, `DURATION`, `X-*`, параметры `TRIGGER`), `ATTENDEE`, `EXDATE`,
  `CATEGORIES`, `X-*` сохраняются дословно. При правке `start`/`end`
  пересчитываются только `DTSTART`/`DTEND` (в UTC) и `all_day` (если передан),
  `VALARM` и прочие неизменённые свойства сохраняются. Явный `reminders`
  заменяет будильники простыми `DISPLAY`-напоминаниями. Проверка — сквозной
  путь `CalendarService.update` → `CalDavClient` PUT → чтение ICS обратно
  через тестовый CalDAV-обработчик.

  В 0.28.0 (**защита журнала аудита**, `prokop-audit-0280`): `AuditLog`
  маскирует известные секреты при записи и просмотре старых записей;
  `security audit` читает JSONL с конца блоками по 64 КиБ, пропускает
  повреждённые строки и записи больше 1 МиБ; ошибки сериализации не прерывают
  операцию; новые файлы POSIX создаются с правами до `0600`.

  В 0.29.0 (**сохранность результата cron**, `prokop-cron-0290`):
  `_finalize_run` записывает outbox с итоговыми `run_state`/`run_error` под
  блокировкой реестра до сохранения завершения задания. При остановке
  процесса или ошибке сохранения `jobs.json` следующий тик восстанавливает
  состояние из outbox (`recovered`) и доставляет результат без повторного
  исполнения скрипта. Ошибка записи outbox не помечает задание завершённым.

  В 0.30.0 (**изоляция профилей**, `prokop-profile-isolation-0300`): имя
  профиля — один безопасный сегмент каталога (`PROKOP_PROFILE=../escape`
  отклоняется CLI до создания каталогов); `home.resolve()` не выходит за
  домашний каталог; `SecurityPolicy.check_path` жёстко запрещает путь другого
  профиля в том же `PROKOP_HOME`, даже если его покрывает `path_allow`;
  `send_file` и `ocr_recognize` отклоняют файлы чужого профиля; у каждого
  профиля собственные сессии, память, гейты, cron и состояние шлюза.

  В 0.31.0 (**аудит и резервные копии**, `prokop-audit-backup-0310`):
  `security.jsonl` ротируется под межпроцессной блокировкой по
  `security.audit.max_bytes` (по умолчанию 10 МиБ) и `backup_count`
  (по умолчанию 5 копий `.1`…`.N`); `security audit` читает хвост из текущего
  файла и архивов. Пропуски записи считаются в `logs/security.dropped.json`
  и в памяти, видны в `security audit --json` (`dropped`) и предупреждением в
  тексте и логе ядра. `prokop backup create|verify|restore` создаёт ZIP с
  манифестом SHA-256 и согласованным снимком SQLite, проверяет целостность и
  восстанавливает только в новый пустой каталог (не поверх активного профиля),
  отклоняя zip-slip и лишние/недостающие записи. 0.31.1: каталог или спецфайл
  на месте `logs/security.jsonl` считается ошибкой записи (счётчик пропусков),
  а не поводом для ротации.

  В 0.32.0 (**минимальные привилегии сервисов**,
  `prokop-least-privilege-0320`): в `deploy/systemd/` добавлены шаблоны
  `prokop-gateway.service` и `gigachat-proxy.service` с разными системными
  пользователями без входа (`prokop`, `prokop-proxy`), `ProtectSystem=strict`,
  `ProtectHome=yes`, `NoNewPrivileges=yes`, пустым `CapabilityBoundingSet`,
  `PrivateTmp`/`PrivateDevices`, `RestrictAddressFamilies` и `UMask=0077`.
  Шлюз пишет только в `/var/lib/prokop/home`, прокси — только в
  `/opt/gigachat-proxy/logs`; код, venv и сертификаты доступны только на
  чтение; секреты шлюза — в `/etc/prokop/prokop-gateway.env` (`0600
  root:root`), прокси — в `.env` (`0640 root:prokop-proxy`). Порядок миграции
  и откат — в `deploy/systemd/README.md` (включая перенос `SSL_CERT_FILE` из
  `/root` при `ProtectHome=yes`).

### 3.3 Интеграция с opencode (MCP-сервер `prokop`)
| Инструмент | Назначение |
|---|---|
| `prokop_agent_turn` | Один независимый агентный ход (через модель) |
| `prokop_agent_schedule_job` | Создать задание планировщика |
| `prokop_agent_list_jobs` | Список заданий |
| `prokop_agent_run_ticker` | Исполнить наступившие задания |
| `prokop_agent_run_command` | Команда через терминальный бэкенд |
| `prokop_computer_use` | GUI-автоматизация (захват, клики, ввод, окна) |

Агент **`prokop`** в переключателе opencode — универсальный помощник
(личность — `SOUL.md`), использующий эти инструменты.

## 4. Архитектура (высокоуровнево)

```
                      ┌────────────────────────────┐
                      │        prokop (ядро)       │
                      │  loop · tools · skills     │
                      │  memory · store · providers│
                      └──────────────┬─────────────┘
                                     │
        ┌───────────────┬────────────┼───────────────┬───────────────┐
        ▼               ▼            ▼               ▼               ▼
      cron           subagents    backends        gateway        transport
 (планировщик)   (делегирование) (команды)   (мессенджеры)    (вызов модели)
                                     │
                                     ▼
                          MCP-сервер prokop → opencode
```

- Модель подключается через слой провайдеров (по умолчанию — DeepSeek).
- Данные сессий/планировщика — в домашнем каталоге профиля (`~/.prokop`).
- Обвес использует ядро; ядро не зависит от обвеса.

## 5. Нефункциональные требования

- **Тестируемость:** на Windows 5157 passed (3 skipped, собрано 5160); чистая установка в контейнере прогоняет тесты в сборке.
- **Переносимость:** Python 3.11+; работа на локальной машине и в контейнере.
- **Безопасность:** жёсткий блок-лист опасных команд; секреты — только через переменные
  окружения / `.env` (не в коде и не в git); приватные права на файлы снимков/свалок.
- **Расширяемость:** инструменты, навыки, провайдеры и бэкенды добавляются декларативно.
- **Надёжность:** ретраи транзиентных ошибок, аренда сессии, переживание перезапуска планировщика.
- **Прозрачность:** поведение зафиксировано спецификацией `openspec/`.

## 6. Требования к установке

- Python **3.11+**.
- Зависимости: `httpx`, `PyYAML` (+ `pytest` для тестов).
- Опционально: extra `docs` — `reportlab>=4.0,<6`, `python-docx>=1.1,<2`
  (PDF/DOCX-экспорт; импортируются лениво).
- Опционально: extra `browser` — `playwright>=1.45,<2` (браузерный провайдер
  `browser` и JS-рендер `web_fetch`; импортируется лениво, Chromium ставится
  вручную `playwright install chromium`).
- Опционально: Docker (для контейнерной установки/проверки).
- Для живых ходов — ключ модели (`DEEPSEEK_API_KEY`).

## 7. Ограничения (известные)

- Гейтвей **не только абстракция**: реализованы адаптеры Telegram, MAX и VK
  (Bots Long Poll API), рантайм `prokop gateway run|status` с дренажом и
  автопродолжением. Ограничения волны 0.10: медиа VK не поддержано
  (`UNSUPPORTED`), демонизации нет (процесс живёт на переднем плане — systemd
  или аналог держит вызывающий), Discord/Slack вне горизонта, для ответов
  обязательны `allowed`/`allow_all`.
- Терминальный бэкенд — локальный по умолчанию; Docker — opt-in
  (`backends.type: docker`, уровни `restricted`/`workspace`/`privileged`); SSH —
  opt-in (`backends.type: ssh`, системный клиент `ssh`, `remote_workdir`, коды
  `255` по категориям, `doctor` без сети; синхронизации воркспейса и
  `ControlMaster` нет) — бэкенды `local`/`docker`/`ssh` закрыты; серверлесс — в
  роадмапе.
- Планировщик исполняет «без агента» (скрипт); агентный ход в кроне — отложен.
- Модельный роутер выключен по умолчанию; TUI и явные `--model`/`--provider`
  идут по явному выбору; классификатор только эвристический (без LLM), прайс
  задаёт профиль.
- Голос (0.13.0) — **opt-in** (`voice.enabled: false`): STT/TTS `http`
  (OpenAI-совместимый протокол, loopback по умолчанию, внешний URL только с
  `allow_remote: true`) или `command` (argv без shell, stdin TTS); лимиты
  `max_bytes`/20 MiB входящего аудио, TTS-файл ≤50 MiB, текст ≤10000 символов;
  движки не устанавливаются, живые движки в CI не проверяются. Входящий голос
  в мессенджерах — только Telegram (`AUDIO` → транскрипт в ход; ошибка →
  ответ и `voice_failures`); MAX/VK аудио не загружают (`unsupported`).
  Ответ голосом в мессенджерах, голос в `turn`/`chat`/TUI (микрофон) и
  wake-word/live-стриминг — нет; command-движок синхронный в async-контексте.
- Устойчивость (0.14.0) — **opt-in** (`providers`/`trace`/`hooks`; без секций
  запросы байт-идентичны, `traces/` и `state/health.json` не создаются).
  Hooks-команды `command`/`exec` и плагины `plugins` из конфига не исполняются
  (только наблюдатели из кода); стриминг токенов в транспорте и `stream_reset`
  вне 0.14.0; схема `session_model_usage` не меняется; продолжение хода после
  аварии процесса и экспорт трасс во внешние системы — нет; `ReplayTransport`
  требует `capture: full` с записанным ответом модели в `model_call` (запись
  тела ответа в трассу — следующий шаг); при `router.enabled: true` без явных
  `--provider/--model` `providers.fallback` игнорируется (владеет
  `RoutedTransport`).
- Task Engine (0.15.0) — **opt-in** (`tasks.enabled: false`; без секции каталог
  `tasks/` не создаётся, поведение 0.14.0 сохранено). Исполнитель только
  `turn` — один существующий ход; `graph`/`subagent`/shell, демон/расписание,
  слияние с `cron` и `orchestrator`, MCP-инструменты задач для агента и TUI — вне
  0.15.0; `acceptance` — метаданные без машинной автопроверки; живые ходы модели в
  CI не проверяются. Схема `state.db` v2 не меняется, новых зависимостей нет;
  секреты в журнале и выводе маскируются `***`; `run`/`resume` без
  `tasks.enabled: true` — код `1`.
- Веб и документы (0.16.0) — **opt-in** (`web.enabled: false` по умолчанию,
  без секции `web` поведение 0.15.0 сохраняется; набор `web` вычитается из
  схем даже при `toolsets.enabled: [all]`). Браузерный провайдер `browser` и
  JS-рендер `fetch_render` (0.17.0) — **только как opt-in extra `browser`**
  (ленивый импорт Playwright, `playwright install chromium` вручную, из кода
  браузер не скачивается): капчи/anti-bot не обходятся, селекторы выдачи Bing
  хрупкие (провайдер конфигурируем через `browser.search_url`), Chromium
  занимает 200–500 МБ памяти, один браузер на вызов (без пула и фонового
  процесса), остаточный DNS-TOCTOU внутри Chromium (guard + post-check;
  изоляция — отдельный контур), нет авто-fallback `web.fallback` и движков
  кроме Bing. Нет авторизации/капч/соцсетей, истории поиска на диске, платных
  API по умолчанию (только явный `brave`/`serpapi` + ключ из env), диаграмм/
  ЭЦП/совместного редактирования, конвертации DOCX→PDF/LibreOffice;
  WeasyPrint/Jinja2/trafilatura/bs4/markdown не в зависимостях; `allow_private`
  нет — SSRF-блокировка безусловна; сетевые тесты не используются (браузер и
  сеть в тестах не запускаются). HTML не содержит
  номеров страниц (они в PDF/DOCX), DOCX-оглавление обновляется в Word;
  PDF/DOCX требуют extra `docs` (без него — `DocumentError` с подсказкой).
  Системный промпт байт-стабилен, новых обязательных зависимостей ядра нет.
- MAX-группы, каналы и файлы (0.18.0): входящие медиа MAX не скачиваются
  (`fetch_attachment` → `None`, голос MAX — `unsupported`), webhook/`PATCH
  /me/commands`/pairing нет (длинный опрос), авто-приветствия на `bot_added`
  нет (только лог), один бот на токен, для публикации в канал нужны права
  администратора, `send_file` доступен только в чате (тулсет `chat` не входит
  в `DEFAULT_ENABLED`), подпись ≤ 1024 символов, файл ≤ 50 МБ, квота платформы
  30 rps / 2 msg/s; живые упоминания и права администратора проверяются после
  релиза, тесты без сети.
- Память 3.0 (0.19.0) — **opt-in** (`memory.sessions.enabled: false`,
  `memory.sources.enabled: false`; без новых ключей поведение 0.18.1
  байт-в-байт, `state.db` `SCHEMA_VERSION` = 2, `memory.db` `schema_version`
  = 2, имена инструментов памяти прежние). Вне 0.19.0: LLM-саммаризация,
  embeddings, rerank и семантический/векторный поиск (саммари и recall
  детерминированные, без сети и платных вызовов); web-UI и TUI-экраны
  источников/саммари; межпрофильный обмен и синхронизация источников;
  отдельные сессии субагентов (в журнал родителя идёт tool-сводка `delegate` с
  `source="subagent"`); ходы `graph` через `GraphRunner` журнал не пишут;
  автоматические сетевые вызовы списков участников/ролей сверх одного
  `chat_info` на новый источник (роли — `role="unknown"`); медиа-источники и
  голос; изменение схемы `messages`. В `sources.db` текст сообщений не
  хранится; секреты/ПДн маскируются, логи без текста сообщений и токенов.
  Включение в профилях `default`/`max-test` — после релиза (в коде дефолт
  opt-in).
- MAX входящие фото и зрение (0.20.0): во зрение идут только `PHOTO` —
  документы/видео/аудио MAX не обрабатываются, голос MAX по-прежнему
  `unsupported`; одно изображение на сообщение (лишние вложения не
  отправляются); файлы > 20 MiB не скачиваются; временный URL MAX может
  истечь до скачивания (тогда заглушка, ход не падает); vision — отдельный
  вызов модели (токены/биллинг на стороне провайдера); без `auxiliary.vision`
  бот получает заглушку и не падает (в том числе фото без подписи в ЛС);
  провайдер `gigachat` требует поднятый OpenAI-совместимый прокси
  (`gigachat-proxy`) с поддержкой `image_url` data URL (`/v1/files` →
  `attachments`); сбои только warning без токена, query URL и содержимого.
- OCR через DeepSeek OCR API (0.21.0 + 0.23.0, `prokop-ocr` /
  `prokop-max-docs-ocr`, **opt-in** `ocr.enabled: false`): OCR только при
  `ocr.enabled: true`; форматы PDF/DOC/DOCX/PPT/PPTX и изображения
  PNG/JPEG/WebP/GIF/BMP/TIFF — по возможностям DeepSeek OCR API (лимиты
  100 MiB / 1000 страниц / 180 с / 15 параллельных; цена $0.225/1000
  страниц — тариф провайдера, не наши расчёты); данные уходят в DeepSeek
  (вне РФ) — для РФ-контура оставлять vision GigaChat/локальные варианты
  (Tesseract/веса DeepSeek-OCR) вне; `rich_layout_recognition` зависит от
  изображения (на скриншотах может вернуть только image-бокс — проверять на
  документах/таблицах), при коротком результате — один повтор
  `text_recognition`; один OCR-движок (`deepseek`), без кэша/дедупликации
  файлов; несколько вложений — только первое; голос/видео/аудио MAX в OCR
  не идут; `auxiliary.vision` не менялся; CalDAV отклоняет абсолютные
  `href` чужого origin; IMAP запрещает `\` в значениях поиска/папках.
- Почта и Яндекс.Календарь (0.22.0, `prokop-mail-calendar`, **opt-in**
  `mail.enabled: false` / `calendar.enabled: false`): почта — без
  OAuth/XOAUTH2 для ящиков (логин/пароль или пароль приложения), без
  IDLE/push, черновиков и правил; CLI `prokop mail move` и `prokop mail
  attachments` нет (только инструменты `mail_move`/`mail_attachments`).
  Календарь — только `provider: yandex`, без Яндекс.Диска/материалов,
  `cal_from_agenda`/`cal_import_ics`, MKCALENDAR, `ATTENDEE`/приглашений,
  воркера напоминаний и развёртывания RRULE-серий; произвольные TZ не
  поддерживаются (MSK + карта 11 зон при чтении); повторяющиеся
  показываются мастером; `rich_layout_recognition`-капчи и пр. — вне
  0.22.0. Безопасность: секреты только в JSON-файлах/env (в `Config` их
  нет), пароли/токены не в логах/ошибках/`--json`, `allow_write: false` по
  умолчанию (запись только при `true`; удаление события — ещё и
  `confirm=true`), вложения/пути только внутри workspace, TLS-проверка не
  отключается. **Предупреждение про MAX-бота:** при
  `gateway.platforms.max.allow_all: true` включать `allow_write: true`
  нельзя без ограничения `allowed`/`allowed_chats` — иначе любой
  отправитель сможет отправлять письма и создавать события.

- Надёжность по независимому аудиту (0.24.0, `prokop-audit-0240`,
  **исправления**): безопасный `mail move` (`MOVE`/`UIDPLUS` + `UID EXPUNGE`,
  без папочного `EXPUNGE`), сохранение полей ICS и фактический href/REPORT UID
  в календаре, fail-closed `JobStore` и состояние запуска/outbox в cron,
  отказ native prompt-only и неподдерживаемых целей доставки,
  `TaskJournal.read` при `OSError`, `tzdata` и диагностика зоны, CI
  `smoke`/`[dev,docs]`/hygiene production, Docker multi-stage test/runtime.
  Ограничения: at-least-once cron с видимым `interrupted`; outbox без
  TTL/лимита попыток; legacy prompt-задания остаются с предупреждением;
  живые IMAP/CalDAV и Docker build не тестировались локально. 5019
  passed, 3 skipped, 0 failed (собрано 5022; +58 к
  0.23.0).

- Модуль размышления: сквозной `reasoning_effort` (0.25.0,
  `prokop-reasoning-0250`): валидация уровней `low|medium|high` в
  `model`/`auxiliary`/`router.models`, проводка `run_turn_once` → `AgentTurn`
  → `TransportConfig` → тело запроса, приоритет `router.models` над
  глобальным значением, суб-агенты pass-through, `auxiliary.vision` payload,
  контракт `ProviderProfile` (`supports_reasoning`/поле/значения) с fail-safe
  warning для неподдерживающих, редакция reasoning в trace/journal
  закреплена тестами. Ограничения: уровни только low|medium|high,
  Anthropic/ollama/плагины без флага поле не получают, UI/стриминг и
  live-оценка качества/стоимости вне релиза. 5053 passed, 3 skipped,
  0 failed (собрано 5056; +34 к 0.24.0).
- Надёжность cron (0.26.0, `prokop-cron-0260`): аренда запуска с продлением,
  поштучный claim перед эффектом, `interrupted` после истечения аренды,
  fencing устаревшего завершения (`stale_completions`), `active` в отчёте
  тика; outbox хранит `attempts`/`next_attempt_at`/`terminal_reason`, backoff
  30→3600 с, лимит 5 попыток и TTL 24 ч, `delivery_exhausted`. Ограничения:
  at-least-once (возможный дубль у неидемпотентного получателя), `jobs.json`
  и outbox без общей транзакции. 5091 passed, 3 skipped, 0 failed
  (собрано 5094; +38 к 0.25.0).
- Календарь без потери данных (0.27.0, `prokop-calendar-0270`):
  `CalendarService.update` отправляет только явно запрошенные поля; правка
  заголовка/описания/места сохраняет `DTSTART`, `TZID`, `VALARM`, `X-*`,
  `ATTENDEE`, `EXDATE`, `CATEGORIES`; правка `start`/`end` пересчитывает
  только `DTSTART`/`DTEND` (в UTC) и `all_day` (если передан), сохраняя
  `VALARM` и прочие свойства; явный `reminders` заменяет будильники простыми
  `DISPLAY`. 5094 passed, 3 skipped, 0 failed (собрано 5097; +3 к 0.26.0).
- Журнал безопасности (0.28.0, `prokop-audit-0280`): маскировка известных
  секретов при записи и просмотре без изменения исходных данных, чтение хвоста
  JSONL блоками, пропуск повреждённых строк, best-effort при ошибках
  сериализации, права новых файлов POSIX до `0600`.
  5100 passed, 3 skipped, 0 failed (собрано 5103; +6 к 0.27.0).
- Сохранность результата cron (0.29.0, `prokop-cron-0290`): outbox с итоговыми
  `run_state`/`run_error` пишется под блокировкой реестра до сохранения
  завершения задания; при остановке процесса или ошибке сохранения реестра
  тик восстанавливает состояние из outbox (`recovered`) и доставляет
  результат без повторного исполнения; ошибка записи outbox не помечает
  задание `done`. 5107 passed, 3 skipped, 0 failed (собрано 5110; +7 к 0.28.0).
- Изоляция профилей (0.30.0, `prokop-profile-isolation-0300`): имя профиля
  валидируется как один безопасный сегмент (`PROKOP_PROFILE=../escape` → ошибка
  пользователя без создания каталогов); `home.resolve()` не выходит за
  домашний каталог; политика путей жёстко запрещает путь другого профиля в том
  же `PROKOP_HOME` (даже при `path_allow`); `send_file` и `ocr_recognize`
  отклоняют файлы чужого профиля; сессии, память, гейты, cron и шлюз
  разделены по каталогам профилей.
  5135 passed, 3 skipped, 0 failed (собрано 5138; +28 к 0.29.0).
- Аудит и резервные копии (0.31.0, `prokop-audit-backup-0310`): ротация
  `security.jsonl` (`max_bytes`/`backup_count`) под блокировкой, чтение хвоста
  по архивам, счётчик пропусков `security.dropped.json` + память и
  предупреждение в `security audit`; `prokop backup create|verify|restore` —
  ZIP с манифестом SHA-256, согласованный снимок SQLite, защита от zip-slip,
  запрет восстановления поверх активного профиля и в непустой каталог.
  5154 passed, 3 skipped, 0 failed (собрано 5157; +19 к 0.30.0).
- Минимальные привилегии сервисов (0.32.0, `prokop-least-privilege-0320`):
  шаблоны systemd `deploy/systemd/prokop-gateway.service` и
  `gigachat-proxy.service` — разные системные пользователи `prokop` и
  `prokop-proxy`, `ProtectSystem=strict`, `ProtectHome=yes`,
  `NoNewPrivileges=yes`, пустой `CapabilityBoundingSet`, `UMask=0077`,
  единственный `ReadWritePaths`; код и venv только чтение; секреты вне доступа
  сервисных пользователей; миграция и проверка после перезапуска в
  `deploy/systemd/README.md`; стенд LXC 103 переведён и перепроверен.
  5157 passed, 3 skipped, 0 failed (собрано 5160; +22 к 0.30.0).

## 8. Роадмап

Последовательность этапов и версий — `docs/EVOLUTION.md`. Кратко:

- **0.1.1** — границы ядра: домен доступа (`quota`/`promo`) вынесен в пакет
  `prokop_access` (**0 портов** в ядре), дефолт `Gateway` без квот, шов
  `hooks`/`budget_factory`, `run_command` в наборе `coding`; закрыты fail-open
  `reserve` и TOCTOU кампании.
- **0.2** — память 2.0: индекс FTS5, гибридный recall, дедуп/TTL, полное забывание.
- **0.3** — Learning Loop: nudge, кандидаты в навыки + `promote`, куратор по метрикам; пуш в `origin/main`.
- **0.4** — надёжность: цепочка провайдеров и пул ключей, retry, trace JSONL, hooks, `usage`.
- **0.5** — durable-гейты и журнал прогонов (M2): пауза/продолжение хода,
  `runs` (журнал, курсор, экспорт `journal`/`handoff`), схема `state.db` v2,
  `security/redact.py`, CLI `gates`/`turns`/`runs`, код возврата `3`.
- **0.6** — граф шагов (M3): DSL `step`/`fan_out`/`when`/`wait`/`loop`,
  валидатор с 15 кодами, раннер (порядок Кана, fail-closed, семафор, лимиты),
  пауза/продолжение по `structure_hash`, CLI `graph`.
- **0.7** — два роя на реальных данных (M4): `sweep-domains` и
  `legal-deadlines`, read-only профили, гейт на запись.
- **0.8** — верификация сводок субагентов (W11): режимы `off`/`self`/`reviewer`,
  блок замечаний в доставке и графе, `usage.subagents.verify`.
- **0.9** — контейнерный бэкенд Docker (**opt-in**): секция `backends`,
  `DockerBackend` и `build_docker_argv`, уровни `restricted`/`workspace`/
  `privileged`, `doctor`, `run_command`/`until_bash` через выбранный бэкенд,
  дополнительные `mounts`.
- **0.10** — гейтвей RU в рантайме: адаптеры **VK** (Bots Long Poll, `random_id`,
  конверт ошибок), MAX и Telegram доведены до общего контракта опроса
  (`PollingAdapter`, курсор в адаптере), поля `event_id`/`mentions_bot`/
  `reply_to_bot`, адресация в группах, состояние профиля (`state.json`,
  кольцо событий, ожидающие сессии) под файловой блокировкой, рантайм
  `GatewayRuntime` (сериализация по сессии, ретраи доставки, дренаж,
  автопродолжение), секция `gateway` (opt-in, токены только из окружения) и
  CLI `gateway run|status`. Медиа VK — `UNSUPPORTED`, демонизации нет.
- **0.11** — модельный роутер (**opt-in**, `router.enabled: false`): локальный
  эвристический классификатор задач (`text`/`code`/`long_context`/`tools`/
  `vision`/`subagent`, без сети и LLM), выбор модели/провайдера по маршруту с
  причинами пропуска (`no_key`, `unsupported_api`, `no_vision`,
  `context_length`, `no_price`), fallback-цепочка по `ErrorKind` с липким
  кандидатом и байт-стабильным промптом, стоимость по `usage` в единицах
  `*_per_1k` без валюты, бюджет сессии/дня (`refuse` по умолчанию или
  `downgrade`) с дневным ledger `<профиль>/usage/cost.json` под `FileLock`,
  роутинг субагентов по маршруту `subagent` (явный `child_model`/`verify_model`
  важнее), CLI `models list|route`, `usage`, чек `router` в `doctor`,
  аддитивные поля `usage`/`route` в `turn --json` и события `model.route`/
  `model.fallback` в журнале прогонов. Ограничения: TUI и явные
  `--model`/`--provider` без роутера, прайс задаёт профиль, автообновления
  прайса и LLM-классификатора нет.
- **0.12** — удалённый бэкенд SSH (**opt-in**, `backends.type: ssh`): системный
  клиент `ssh` через `subprocess` (без paramiko), один процесс на команду
  (`-T`, `BatchMode=yes`, `StrictHostKeyChecking=yes` по умолчанию),
  `remote_workdir` с отображением `cwd` и POSIX-цитированием `cd … && exec …`,
  env не форвардится, коды `255` по категориям stderr (`host_key` — с
  `ssh-keyscan`), белый список опций `-o`, строгая секция `backends.ssh`, чек
  `doctor` без сети (`ssh -G`); без синхронизации воркспейса и `ControlMaster`.
  Бэкенды `local`/`docker`/`ssh` закрыты.
- **0.13** — голосовой контур (**opt-in**, `voice.enabled: false`): строгая
  секция `voice` (`language="ru"`, `max_bytes=20 MiB`, `allow_remote=false`,
  `token_env` — имя переменной), движки `http` (OpenAI-совместимые
  `/audio/transcriptions` multipart и `/audio/speech` JSON, loopback по
  умолчанию) и `command` (argv без shell, `{input}`/`{language}`/`{output}`,
  stdin UTF-8, allowlist `engine_env`, `kill_tree` по таймауту),
  `VoiceService` (stat до чтения, расширения, ≤10000 символов, атомарная
  запись), `VoiceIngest`, шов гейтвея (Telegram `AUDIO` → `getFile` +
  скачивание 20 MiB → транскрипт в ход; сбой → ответ + `voice_failures`; без
  `voice_ingest` поведение 0.12.0), CLI `voice transcribe|say` (коды 1/2),
  чек `voice` в `doctor` без сети. Ограничения: только входящий Telegram;
  MAX/VK — `unsupported`; ответ голосом, микрофон, wake-word, live-стриминг —
  нет; движки не устанавливаются; command синхронный в async-контексте.
- **0.14** — отказоустойчивость (**opt-in**, `prokop-resilience`): строгие
  секции `providers`/`trace`/`hooks`; `ProviderError` и классификация,
  `ResilientTransport` (jitter, `Retry-After`, `max_wait_s`), пул ключей,
  `providers.fallback.chain` с триггерами/кулдаунами/health, трасса хода JSONL
  (`trace.enabled: false`, `capture: redacted|metadata|full`, редакция,
  ретеншн), hooks-наблюдатели с очередью/таймаутом/сливом, `exec_id`;
  CLI `providers health`, `trace show|export` (`--turn`/`--type`/`--format`),
  `doctor` (цепочка, ключи, трасса, конфликт с роутером, `--live` с
  предупреждением о токенах), аддитивные `usage.retries`/
  `provider_switches`/`trace_path` всегда (`0/0/null`). Ограничения:
  hooks-команды/плагины не исполняются, стриминга/`stream_reset` нет,
  `ReplayTransport` требует `capture: full` с телом ответа.
- **0.15** — Task Engine (**opt-in**, `prokop-task-engine`): отдельный пакет
  `tasks/` и каталог `<профиль>/tasks/` (реестр/журнал/цели/результаты), 9 статусов
  и жёсткие переходы, DAG зависимостей `needs`, строгая секция `tasks`, движок
  одного хода (`executor: turn`, `TaskRunner`/`TaskEngine`, lease/идемпотентность/
  `recover`, `deadline_exceeded`, изоляция ошибок), CLI
  `tasks add|list|show|run|resume|accept|reject|pause|cancel|retry|recover|prune` с
  кодами `0/1/2/3` и `--json`; `add`/`list`/`show` без opt-in; проводка к
  `_turn_async`/`run_turn_resume` и чек `doctor` `задачи`. Ограничения: нет
  исполнителей `graph`/`subagent`/shell, демона/расписаний, MCP/TUI-инструментов
  задач, `acceptance` — метаданные; `orchestrator`/`cron`/`graph`/`subagents` и
  `state.db` не тронуты.
- **0.16** — веб-поиск и документы (`prokop-web-documents`, **opt-in**
  `web.enabled: false`): набор `web` (`web_search`/`web_fetch`, провайдеры
  `ddg` по умолчанию/`searxng`/`mojeek`/`brave`/`serpapi`, `api_key_env`,
  SSRF + pinned IP, ручные редиректы ≤3, whitelist content-type, потоковый
  лимит байт, очистка HTML stdlib, in-process кэш `OrderedDict`, лимит K с
  кэш-хитами, scope хода в `AgentTurn.run`/`resume`, логи без содержимого);
  набор `documents` (парсер Markdown, нумерация/TOC, шаблоны `report`/`spec`/
  `guide`, HTML5/PDF/DOCX через extra `docs`, `build_document` с workspace/
  политикой и атомарной записью, инструмент `document_create`, CLI `docs
  build|templates`, `documents.font_path`); проводка секций `web`/`documents`
  в `Config`, тулсеты `web`/`documents` (`subagents` последним,
  `ConfigError` из `build_turn_tools`), чеки `doctor` `веб`/`документы`,
  шаблон навыка `docs/skills/documents/SKILL.md`. Ограничения: без
  Playwright/JS, авторизации/капч/соцсетей, истории поиска и платных API по
  умолчанию, диаграмм/ЭЦП/совместного редактирования, DOCX→PDF/LibreOffice;
  WeasyPrint/Jinja2/trafilatura/bs4/markdown не добавлялись.
- **0.17** — браузерный провайдер и JS-рендер (`prokop-browser-web`, **opt-in**
  `web.provider: browser` / `web.fetch_render: off|fallback|always`, optional
  extra `browser` — `playwright>=1.45,<2` + `playwright install chromium`):
  `web.browser` (`engine` только `bing`, `search_url`, `headless`,
  `timeout_s` 1..60), один браузер+контекст на вызов (локаль `ru-RU`, viewport
  1366×768, закрытие в `finally`, пула нет), `parse_bing` (`li.b_algo`,
  первый `h2 a` + первый `p`, раскрытие `ck/a?...&u=a1<base64url>`),
  `fetch_render` (порог 200 символов, без фолбэка на ошибках/SSRF/таймауте),
  `BrowserGuard` (старт, `page.url`, route-аборт приватных/`file:`/
  `javascript:`, `image`/`media`/`font` не загружаются), маскированные
  ошибки Playwright, проводка в `WebSession`/`tools` (`browser_driver`, ключ
  кэша `browser` с `search_url`/Bing, схемы инструментов 0.16.0 не меняются),
  `doctor`-чек `playwright` при задействованном браузере. Ограничения: капчи/
  anti-bot, хрупкость селекторов Bing, память Chromium 200–500 МБ, остаточный
  DNS-TOCTOU внутри Chromium, нет `web.fallback` и движков кроме Bing,
  `playwright install` из кода не запускается; сеть и браузер в тестах не
  используются.
- **0.18** — MAX-группы, каналы и файлы в чат (`prokop-max-groups`):
  `allowed_chats` и per-platform `require_mention`, встроенные команды
  `/start`/`/help`/`/id` без модели, события MAX (`bot_started` → `/start`,
  `bot_added`/`bot_removed` только лог, `message_edited`/self-loop игнор,
  `message_id`/`is_callback`), ответ в `chat_id` с `reply_to` только в первой
  части, тулсет `chat` и `send_file` (только в чате, workspace, denylist,
  ≤50 МБ, подпись ≤1024), навык `docs/skills/max-community/SKILL.md`, CLI
  `gateway status` (`allowed_chats`, эффективный `require_mention`,
  `toolsets.enabled`); фикс загрузки MAX (multipart с boundary без ручного
  `Content-Type`, имя ≤200, MIME части, токен из `token`/`fileId`/`url`/
  `photos.photoIds`, ретраи `attachment.not.ready` 5/15/45/90 с с инъекцией
  `sleep_fn`; живой тест на LXC — PDF доставлен в ЛС владельца). Ограничения:
  входящие медиа MAX не скачиваются (`fetch_attachment` → `None`), webhook/
  `PATCH /me/commands`/pairing нет, авто-приветствия на `bot_added` нет, один
  бот на токен, права администратора канала нужны, квота MAX 30 rps / 2 msg/s.
- **0.18.1** — MAX: нативное markdown-форматирование (`prokop-max-markdown`):
  `MaxAdapter.send_text` отправляет каждую часть с `{"text": part, "format":
  "markdown"}`, MAX разбирает разметку нативно (`body.markup`), неизвестные
  конструкции/таблицы деградируют в текст без ошибки, разбиение >4000
  сохраняет `format` на всех частях; `split_text`/`send_media`/команды не
  менялись.
- **0.19** — память 3.0 (`prokop-memory-sessions`, **opt-in**
  `memory.sessions`/`memory.sources`): журнал сообщений всех источников
  (`TurnJournal`: user/assistant/tool, meta source/channel/chat_id/thread_id/
  author, редакция/лимиты, best-effort, `delegate` → `source="subagent"`),
  аддитивные таблицы `state.db` (`message_meta`, `session_summaries` + FTS5 и
  триграммы; схема v2 не поднята, `messages` не менялась); саммари сессий без
  LLM (`session_summary.py`: Тема/Участники/Что сделано/Открытые вопросы/
  Факты, детерминизм); recall (`recall.py`: `parse_time_window` RU/EN/ISO,
  окно/FTS, scope `ALL`/`LOCAL`/`source_key`, блок «Из прошлых сессий:»);
  память источников (`sources.db`: sources/participants/events/notes,
  `observe_event` из gateway до адресации, `observe_update` MAX/Telegram,
  `chat_info` один раз, `render_card` ≤ бюджета, текст сообщений не хранится,
  инструменты `source_note`/`source_read` только при `sources.enabled`);
  scope/приватность (`memory_records.source`, `allowed_sources`, изоляция
  групп/CLI/DM, редакция секретов/ПДн); CLI `sessions summary|recall|prune`,
  `memory sources list|show|note`, `memory forget --source|--platform|--purge`
  (`--all` сохраняет W2-семантику, `--purge` удаляет журнал), `memory search
  --json` + журнал/саммари, `doctor` чек «память 3.0»; проводка
  TUI/CLI/gateway/tasks. Ограничения: без LLM-саммаризации/embeddings/rerank/
  семантического поиска, web-UI/TUI-экранов, межпрофильного обмена, отдельных
  сессий субагентов, медиа/голоса; `graph`-ходы журнал не пишут. 4117 passed,
  3 skipped.
- **0.20** — MAX входящие фото и зрение (`prokop-max-media-vision`):
  `_content` предпочитает `payload.url` (fallback `token`), `fetch_attachment`
  (хосты MAX/CDN, `Authorization` только на них, literal IP/чужой хост/не-URL
  до запроса, лимит 20 MiB по `content-length` и потоково, `filename`/
  `content_type`, сбой → `None` + warning без секретов); `gateway/vision.py`
  (`VisionDescriber`, `OpenAIVisionDescriber` — OpenAI-совместимый
  `image_url` data URL, `MediaIngest`: `PHOTO` → fetch → describe →
  `[Изображение: описание]` с подписью, заглушки без зрения/при сбое);
  `GatewayRuntime(media_ingest=...)` для `PHOTO` до хода (`None` — поведение
  0.19.0); конфиг `auxiliary.vision` (`provider`/`model`/`base_url`/`timeout`/
  `api_key_env`, дефолты `base_url` по провайдеру, строгий разбор
  `auxiliary`); проводка `_build_gateway_runtime`/`gateway_run`. Ограничения:
  только `PHOTO`, одно изображение на сообщение, > 20 MiB не скачиваются,
  временный URL может истечь, vision — отдельный вызов модели, `gigachat`
  требует прокси с `image_url`. 4164 passed, 3 skipped.
- **0.21** — OCR через DeepSeek OCR API (`prokop-ocr`, **opt-in**
  `ocr.enabled: false`): `OcrConfig`/строгий разбор секции `ocr`,
  `DeepSeekOcrEngine` (`POST {base_url}/tools/ocr`, multipart `file` +
  `purpose`, `purpose` `text_recognition|rich_layout_recognition`,
  ретраи только транзиентных, `strip_layout_tokens`, `truncated`),
  интеграция в `MediaIngest` для `PHOTO` (`[Текст на изображении: …]`,
  fallback vision, подсказка «таблица» → `rich_layout_recognition`,
  `ocr=None` — 0.20.0 байт-в-байт), проводка
  `_build_gateway_runtime`/`gateway_run`, CLI `prokop ocr`, тулсет `ocr` и
  инструмент `ocr_recognize`. Ограничения: OCR только при `ocr.enabled:
  true`; форматы и лимиты — по возможностям DeepSeek OCR API (100 MiB /
  1000 страниц / 180 с / 15 параллельных; $0.225/1000 страниц — тариф
  провайдера); данные уходят в DeepSeek (вне РФ) — локальные варианты
  (Tesseract/DeepSeek-OCR веса) вне 0.21.0; один движок, без кэша; OCR
  только для `PHOTO` MAX; `auxiliary.vision` не менялся. 4306 passed,
  3 skipped (собрано 4309).
- **0.22** — Почта и Яндекс.Календарь (`prokop-mail-calendar`, **opt-in**
  `mail.enabled: false` / `calendar.enabled: false`): секция `mail`
  (`credentials_path`, `allow_write`, `timeout_s`, `max_list`, `max_chars`,
  `max_search_results`, `max_attachments`, `max_attachment_bytes`,
  `max_message_bytes`), `mail.json`-совместимые креды, stdlib IMAP/SMTP
  (MUTF-7, `SELECT readonly` + `BODY.PEEK[]` без `\Seen`, поиск ISO→
  `DD-Mon-YYYY`, `In-Reply-To`/`References`, `SMTP_SSL`/`STARTTLS`),
  вложения только внутри workspace/из workspace (безопасные имена, `_2`,
  лимиты, `skipped`), 9 инструментов `mail_*`, CLI `prokop mail
  accounts|folders|list|search|read|flag|send`, `doctor` чек «почта»;
  секция `calendar` (`provider: yandex|yandex_calendar`, `credentials_path`,
  `allow_write`, `base_url`, `token_url`, `timeout_s`, `default_days`,
  `max_events`, `max_description_chars`), `yandex_calendar.json` + OAuth
  refresh (атомарная запись под `FileLock`, `chmod 600`, 400/401 → нужна
  повторная авторизация), CalDAV на `httpx` + stdlib XML (discover,
  PROPFIND, REPORT `calendar-query`, PUT `If-None-Match`/`If-Match`,
  DELETE, 401 → один refresh+повтор), ручной ICS (UTC/all-day, TZID-карта
  11 зон + MSK, RRULE, VALARM, складки, битый ICS не падает), 8
  инструментов `cal_*`, CLI `prokop calendar
  list|events|today|week|create|update|delete`, `doctor` чек «календарь»;
  навыки `docs/skills/mail/SKILL.md` и `docs/skills/calendar/SKILL.md`;
  opt-in авторитетен, порядок `web → ocr → mail → calendar → subagents`,
  `delegate` последний, `build_toolbelt(Config())` не изменился.
  Ограничения: почта без OAuth/XOAUTH2, IDLE/push, черновиков, правил, CLI
  `mail move`/`mail attachments` нет; календарь только `provider: yandex`,
  без Я.Диска/материалов, `cal_from_agenda`/`cal_import_ics`, MKCALENDAR,
  `ATTENDEE`/приглашений, воркера напоминаний, развёртывания RRULE-серий,
  произвольных TZ; повторяющиеся показываются мастером;
  `rich_layout_recognition`-капчи и пр. вне. Предупреждение MAX:
  `allow_all: true` + `allow_write: true` без `allowed`/`allowed_chats`
  недопустимы. 4898 passed, 3 skipped, 0 failed (собрано 4901; +592 к
  0.21.0).
- **0.23** — MAX документы → OCR, встроенный провайдер `gigachat` и
  хардненинг 0.22.0 (`prokop-max-docs-ocr`): `MediaIngest` для `DOCUMENT`
  (PDF/DOC/DOCX/PPT/PPTX и изображения → `[Текст из файла: …]`, заглушки
  для выключенного OCR/неподдерживаемого формата/сбоя/загрузки),
  `GatewayRuntime` для `PHOTO`/`DOCUMENT`, `_attachment_filename` для
  офисных типов; OCR — `\btable\b` по границе слова, повтор
  `rich_layout_recognition` → `text_recognition`, усечение `pages`,
  `--max-chars` 200..200000; builtin-профиль `gigachat` (`gigachat-proxy`,
  `127.0.0.1:8787`, `GIGACHAT_PROXY_KEY`, `supports_vision`);
  CalDAV origin-check абсолютных `href`; IMAP запрет `\` в поиске/папках.
  Ограничения: несколько вложений — только первое; DOC/PPT по возможностям
  DeepSeek OCR API; голос MAX — `unsupported`; `gigachat` требует прокси;
  почта/календарь без OAuth/IDLE и новых CLI-команд. 4961 passed, 3 skipped,
  0 failed (собрано 4964; +63 к 0.22.0).
- **0.24** — Надёжность по независимому аудиту (`prokop-audit-0240`):
  безопасный `mail move`, сохранение полей `calendar update`/REPORT UID,
  fail-closed cron store + claim/outbox/`interrupted` + валидация заданий,
  `TaskJournal.read` при `OSError`, `tzdata` + warning зоны, CI
  `smoke`/`[dev,docs]`/hygiene production, Dockerfile multi-stage test/runtime.
  Ограничения: at-least-once cron; outbox без TTL/лимита попыток; legacy
  prompt-задания с предупреждением; живые IMAP/CalDAV и Docker build — на
  стенде/CI. 5019 passed, 3 skipped, 0 failed (собрано
  5022; +58 к 0.23.0).
- **0.25** — Модуль размышления: сквозной `reasoning_effort`
  (`prokop-reasoning-0250`): уровни `low|medium|high` и `ConfigError` на
  прочее в `model`/`auxiliary`/`router.models`; `run_turn_once` → `AgentTurn`
  → `TransportConfig`; приоритет `router.models`; суб-агенты pass-through;
  `auxiliary.vision.reasoning_effort`; `ProviderProfile`
  (`supports_reasoning`/поле/значения, fail-safe warning); reasoning не в
  journal/API, trace full маскирует/metadata вырезает/redacted усекает.
  Ограничения: уровни только low|medium|high, Anthropic/ollama/плагины без
  флага поле не получают, UI/стриминг и live-оценка вне релиза.
  5053 passed, 3 skipped, 0 failed (собрано 5056;
  +34 к 0.24.0).
- **0.26** — Надёжность cron: аренда запуска и fencing, outbox с расписанием
  повторов, TTL и лимитом, `active`/`stale_completions`/`delivery_exhausted`.
  5091 passed, 3 skipped, 0 failed (собрано 5094; +38 к 0.25.0).
- **0.27** — Календарь без потери данных: `CalendarService.update` передаёт
  только явно запрошенные поля, сохраняя `VALARM` и неизвестные свойства.
  5094 passed, 3 skipped, 0 failed (собрано 5097; +3 к 0.26.0).
- **0.28** — Аудит: маскировка при записи и просмотре, обработка повреждённых строк, обратное чтение блоками, права новых файлов на POSIX до 0600.
- **0.29** — Сохранность результата cron: outbox до финализации задания, восстановление `done`/`failed` из outbox (`recovered`) без повторного исполнения, ошибка outbox не помечает задание завершённым.
- **0.30** — Изоляция профилей: строгая валидация имени профиля, запрет путей чужого профиля в политике путей и инструментах чтения, раздельные сессии, память, гейты, cron и состояние шлюза.
- **0.31** — Аудит и резервные копии: ротация журнала аудита, счётчик пропусков и предупреждение, `backup create|verify|restore` с манифестом SHA-256 и защитой восстановления.
- **0.32** — Минимальные привилегии сервисов: шаблоны systemd с разными непривилегированными пользователями, песочницей, единственным `ReadWritePaths` и секретами вне доступа сервисов.
- **1.0** — Skills Hub, плагины, `prokop setup`, локальные модели, стабильный API, PyPI.

Ограничения: платные вызовы моделей для памяти и recall запрещены; Discord/Slack вне горизонта.

## 9. Критерии приёмки релиза

- Все тесты зелёные (`pytest`).
- Контейнерная сборка проходит и прогоняет тесты.
- `import prokop` и живой ход через модель работают.
- MCP-сервер `prokop` отдаёт все 5 инструментов; агент `prokop` доступен в opencode.
- Документация (README, GUIDE, FAQ, SOUL) актуальна.
