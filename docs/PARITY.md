# Паритет с аналогами

Документ фиксирует, где `prokop` не уступает зрелому аналогу, а где отстаёт.
Обновлять при закрытии крупных гэпов.

## Метод

- **prokop**: исходники `src/prokop` (~7.7 тыс. строк) и пакета доступа
  `src/prokop_access` (квоты/промо/планы — вне ядра, 0 портов), 5051 passed (3 skipped),
  поведенческие спеки в `openspec/specs`.
- **Аналог**: публичная документация и агентский гайд зрелого
  аналогичного ядра (разделы возможностей и платформы обмена сообщениями).
- **Бенчмарк**: `BACKLOG.md` — 9/9 задач у PROKOP, Hermes Agent v0.20.5 и OpenClaw (31.08.2026, k=1, один движок deepseek-v4-flash; детали — `benchmark/RESULTS.md`).

Сравнивается **поведенческая полнота ядра**, а не объём продукта: аналог —
это продукт с UX-надстройкой, `prokop` — ядро, на котором такой продукт
собирается.

## Где паритет (ядро не хуже)

| Возможность | prokop | Примечание |
|---|---|---|
| Цикл хода, стриминг, steer/redirect | `loop/*` | байт-стабильный системный промпт, бюджеты итераций и настенных часов |
| Инструменты и наборы | `tools/*` | декларативный реестр, коэрция, разрешения, блок-листы, прогрессивное раскрытие |
| Навыки (процедурная память) | `skills/*` | структура, доступ, самоулучшение, куратор жизненного цикла |
| Память | `memory/*` | контракт провайдеров, менеджер, впрыск контекста; **0.19.0, opt-in** — память 3.0: журнал сообщений (`TurnJournal`), саммари сессий без LLM, recall прошлых сессий, память источников (`sources.db`), scope/приватность и редакция |
| Сессии и поиск | `store/*` | SQLite + FTS5, переносимость |
| Провайдеры моделей | `providers/*`, `transport/*` | профили, реестр, смена модели без правки кода; **0.23.0** — встроенный профиль `gigachat` (алиасы `gigachat-proxy`/`giga`, OpenAI-совместимый `http://127.0.0.1:8787/v1`, `GIGACHAT_PROXY_KEY`, `supports_vision`, `supports_health_check`); **0.25.0** — сквозной `reasoning_effort` (`low|medium|high`, валидация `model`/`auxiliary`/`router.models`, приоритет маршрута, `ProviderProfile.supports_reasoning`/поле/значения, fail-safe warning для неподдерживающих, `auxiliary.vision.reasoning_effort`); **устойчивость (0.14.0, opt-in)**: `ProviderError` (`rate_limit`/`auth`/`transient`/`network`/`invalid`/`context`), единый владелец ретраев `ResilientTransport` (jitter, `Retry-After`, `max_wait_s`), пул ключей, фолбэк-цепочка, `state/health.json`; при `router.enabled` без явных флагов переключением владеет `RoutedTransport` |
| Сжатие контекста | `loop/compressor.py` | есть; у аналога — с кэшированием промпта |
| Планировщик | `cron/*` | разбор расписаний, тикер, «без агента», доставка, переживание перезапуска; **0.24.0** — `JobStoreError` без перезаписи реестра, `.bak`, `run_id`/`run_state`, claim до эффекта, выполнение/доставка вне блокировки, outbox с повтором, `interrupted`, валидация prompt-only/целей (`локально`/`opencode…`), `cron add --target`; границы: at-least-once, outbox без TTL/лимита попыток, legacy prompt-задания с предупреждением |
| Делегирование | `subagents/*` | W10 (0.4.0): инструмент `delegate` (набор `subagents`, по умолчанию выключен), изоляция, роли лист/оркестратор, глубина 1..5, бюджеты ребёнка/дерева в исполнении, сессионная доставка сводки, read-only `inherit` |
| Очередь задач (Task Engine) | `tasks/*` | **0.15.0, opt-in** (`tasks.enabled: false`): 9 статусов и жёсткие переходы, DAG зависимостей `needs`, строгая секция `tasks`, каталог `<профиль>/tasks/` (реестр/журнал/результаты/цели), движок одного хода (`executor: turn`, lease/идемпотентность/`recover`, `Task.max_wall_s`/бюджеты), CLI `tasks add\|list\|show\|run\|resume\|accept\|reject\|pause\|cancel\|retry\|recover\|prune` (коды 0/1/2/3), чек `doctor` `задачи`; `orchestrator/tasks.json` и очередь не участвуют; без `graph`/`subagent`/shell, демона и расписаний; `acceptance` — метаданные |
| Веб-поиск и документы | `web/*`, `documents/*` | **0.16.0–0.17.0, opt-in** (`web.enabled: false`): `web_search`/`web_fetch` (провайдеры `ddg` по умолчанию/`searxng`/`mojeek`/`brave`/`serpapi`, `api_key_env`, SSRF + pinned IP, ручные редиректы ≤3, whitelist content-type, потоковый лимит байт, очистка HTML stdlib, in-process кэш, лимит K с кэш-хитами, scope хода); **0.17.0 — браузерный провайдер `browser`** (явный, движок `bing`, Playwright/Chromium через extra `browser`, `search_url`, `li.b_algo` + раскрытие `ck/a`, один браузер на вызов) и **JS-рендер `fetch_render: off\|fallback\|always`** (порог 200, без фолбэка на ошибках/SSRF), `BrowserGuard` (старт, `page.url`, route-аборт приватных/`file:`/`javascript:`, `image`/`media`/`font`), `doctor`-чек `playwright`; `documents`: Markdown-парсер, нумерация/TOC, шаблоны `report`/`spec`/`guide` RU/EN, HTML5/PDF (ReportLab, TTF) / DOCX (python-docx) через extra `docs`, `build_document`, `document_create`, CLI `docs build\|templates`, `doctor` чеки `веб`/`документы`. Границы: капчи/anti-bot, пул контекстов, `web.fallback`, движки кроме Bing, авторизация/соцсети, история поиска, диаграммы/ЭЦП |
| Почта (IMAP/SMTP, opt-in) | `mail/*` | **0.22.0** (`mail.enabled: false`): `mail.json`-совместимые креды, stdlib IMAP/SMTP (MUTF-7 папки, `SELECT readonly` + `BODY.PEEK[]` — чтение не ставит `\Seen`, поиск с ISO→`DD-Mon-YYYY`, `In-Reply-To`/`References`, `SMTP_SSL`/`STARTTLS`), вложения только внутри workspace/из workspace (безопасные имена, `_2`, лимиты, `skipped`), 9 инструментов `mail_*` (async `to_thread`, JSON-ошибки), CLI `prokop mail accounts\|folders\|list\|search\|read\|flag\|send`, `doctor` чек «почта», навык `docs/skills/mail/SKILL.md`; `allow_write: false` по умолчанию. **0.24.0** — безопасный `move`: `UID MOVE` (RFC 6851) или `UIDPLUS` (`COPY`+`STORE \Deleted`+`UID EXPUNGE <uid>`), иначе отказ до `SELECT`, папочный `EXPUNGE` удалён, классификация «папка не найдена» сужена. Границы: без OAuth/XOAUTH2, IDLE/push, черновиков, правил; CLI `mail move`/`mail attachments` нет |
| Яндекс.Календарь (CalDAV, opt-in) | `calendar/*` | **0.22.0** (`calendar.enabled: false`): `provider: yandex`, `yandex_calendar.json` + OAuth refresh (атомарная запись под `FileLock`, `chmod 600`, 400/401 → нужна повторная авторизация), CalDAV на `httpx` + stdlib XML (discover home, PROPFIND, REPORT `calendar-query`, PUT `If-None-Match`/`If-Match`, DELETE, 401 → один refresh+повтор), ручной ICS (UTC/all-day, TZID-карта 11 зон + MSK, RRULE, VALARM, складки, битый ICS не падает), 8 инструментов `cal_*`, CLI `prokop calendar list\|events\|today\|week\|create\|update\|delete`, `doctor` чек «календарь», навык `docs/skills/calendar/SKILL.md`; `allow_write: false`, удаление — `confirm=true`. **0.24.0** — `update_event` патчит исходный `raw_ics`/GET по href (сохраняет `ATTENDEE`/`EXDATE`/`RECURRENCE-ID`/`CATEGORIES`/`X-*`/VALARM/другие VEVENT, неизвестные поля — отказ), `find_event` — REPORT UID с фактическим href/etag/raw_ics, origin-check сохранён. Границы: только Яндекс, без Я.Диска/материалов, `cal_from_agenda`/`cal_import_ics`, MKCALENDAR, `ATTENDEE`/приглашений, воркера напоминаний, развёртывания RRULE-серий, произвольных TZ; повторяющиеся показываются мастером |
| Терминальные бэкенды | `backends/*` | спавн на команду, снимок окружения, обрезка вывода со свалкой; Docker **opt-in** (0.9.0): одноразовый контейнер на команду, уровни `restricted`/`workspace`/`privileged`, выбор секцией `backends`, `doctor`; SSH **opt-in** (0.12.0): системный клиент `ssh` на команду, `remote_workdir` с POSIX-цитированием `cd … || { … } && exec …`, env не форвардится, коды `255` по категориям, `doctor` без сети (`ssh -G`), синхронизации воркспейса и `ControlMaster` нет. Границы: серверлесс — нет; изоляция ≠ песочница |
| Гейтвей (ядро) | `gateway/*` | ключ сессии, нормализованное событие, авторизация, защита от параллельных ходов, кэш агентов; ограничения хода — шов `hooks`, квоты/промо — вне ядра (`prokop_access`). **0.18.0 — MAX-группы/каналы**: `allowed_chats` (чат вне списка запрещён даже при `allow_all`), per-platform `require_mention`, команды `/start`/`/help`/`/id` без модели, события `bot_started`/`bot_added`/`bot_removed`/`message_edited`/self-loop, `message_id`/`is_callback`, ответ в `chat_id` с `reply_to` только в первой части; тулсет `chat`/`send_file` (только в чате, workspace, denylist, ≤50 МБ); MAX upload: multipart с boundary без ручного `Content-Type`, имя ≤200, MIME части, ретраи `attachment.not.ready` 5/15/45/90 с. **0.20.0 — MAX входящие фото и зрение**: `_content` предпочитает `payload.url` (fallback `token`), `fetch_attachment` (хосты MAX/CDN, `Authorization` только на них, лимит 20 MiB, сбой → `None`), `MediaIngest`/`OpenAIVisionDescriber` (`auxiliary.vision`: OpenAI-совместимый `image_url` data URL) → `[Изображение: описание]` в тексте хода, заглушки без зрения/при сбое. **0.23.0 — входящие документы MAX → OCR**: `DOCUMENT` скачивается и распознаётся (`[Текст из файла: …]`, подпись сохраняется, describer не вызывается), заглушки для выключенного OCR/неподдерживаемого формата/сбоя/загрузки, `GatewayRuntime` для `PHOTO`/`DOCUMENT` (запасной `[Пользователь прислал файл]`), `_attachment_filename` для PDF/DOC/DOCX/PPT/PPTX/изображений; CalDAV origin-check абсолютных `href`; IMAP запрет `\` в поиске/папках. Границы: только первое вложение; видео/аудио MAX — нет, голос MAX — `unsupported`; DOC/PPT по возможностям DeepSeek OCR API; > 20 MiB не скачиваются, vision — отдельный вызов модели, `gigachat` требует прокси; webhook/pairing нет, один бот на токен, права админа канала нужны |
| GUI-автоматизация | `computer/*` | som/vision/ax, элементы и координаты; cua-driver + локальный Windows |
| Кросс-проектная диспетчеризация | `orchestrator/*` | W9 (0.3.0 MVP + 0.4.1): очередь задач `orchestrator/tasks.json` + detached-воркер, `prokop_orchestrate`/`_status` (async), отчёт в трекер (режимы `off`/`file`/`mcp`); в 0.4.1 — реестр проектов/сессий из `opencode.db` (read-only), роутер проекта и агента без LLM (`#project:<alias>`), очередь с семафором 2–3 и сериализацией по проекту, sweeper осиротевших `opencode run`, cron-цель `opencode`. Границы: семафор не применён к крон-воркеру (берёт задачу по id), `cron/outputs` получает квитанцию тика, а не итог прогона |
| Командная строка | `cli/*` | команда `prokop`: `turn`, `chat`, `sessions`, `skills`, `providers`, `config`, `doctor`, `cron`, `mcp`; `--json`, коды возврата |
| MCP-клиент | `mcp/*` | общий клиент внешних MCP-серверов по stdio; инструменты серверов в реестре ядра (`mcp__<сервер>__<инструмент>`) |
| Терминальный интерфейс | `tui/*` | `prokop tui`: редактирование, история, статусная строка, слэш-команды, потоковый вывод, запись сессии; extra `tui` |
| Снимки и откат | `checkpoints/*` | `prokop checkpoints list\|create\|restore\|prune`; безопасный откат (лишние файлы только по флагу), страховочный снимок, потолки; инструмент `checkpoint` |
| Политики безопасности | `security/*` | `prokop security show\|check\|audit`; deny/allow для команд и путей, единая точка решения, журнал JSONL. Границы: не песочница |
| Реализация памяти | `memory/file_provider.py` | провайдер `file`: постоянные факты и дайджесты ходов в профиле, подгрузка по ключевым словам, инструменты `memory_save`/`memory_search`/`memory_forget` |
| Реализация адаптера платформы | `gateway/telegram.py`, `gateway/max.py` | Telegram: контракт `PlatformAdapter` целиком. MAX: то же для Bot API `platform-api2.max.ru` — категории ошибок, разбиение длинных сообщений, двухшаговая загрузка медиа, нормализация входящих, длинный опрос с указателем |

## Гэпы (что есть у аналога, а у prokop нет)

Приоритет: **P1** — мешает называться «не хуже», **P2** — расширение охвата.

| Возможность | Аналог | prokop | Приоритет |
|---|---|---|---|
| CLI | `cli.md` | **закрыт**: команда `prokop` (`turn`, `chat`, `sessions`, `skills`, `providers`, `config`, `doctor`, `cron`) | — |
| TUI | `tui.md` | **закрыт**: `prokop tui` — редактирование, история, статусная строка, слэш-команды, запись сессии; extra `tui` (prompt_toolkit), без него — деградация | — |
| MCP-**клиент** | `features/mcp.md` | **закрыт**: общий клиент MCP по stdio (`src/prokop/mcp/`), инструменты серверов в реестре ядра, подкоманда `prokop mcp` | — |
| Реализации memory-провайдеров | `memory-providers.md` | **закрыт**: провайдер `file` (постоянная память профиля, релевантная подгрузка, инструменты), фабрика подключает `memory.provider` | — |
| Конкретные адаптеры мессенджеров | 35 платформ | **выбрано ядро RU-стека**: Telegram, **MAX**, VK (0.6.0); Discord/Slack и остальные — вне горизонта 1.0 | **P1** |
| Слой безопасности/песочница | `security.md` | **частично закрыт**: слой политик (deny/allow для команд и путей, аудит, инспекция) + контейнерная изоляция исполнения команд (**opt-in**, 0.9.0: уровни `restricted`/`workspace`/`privileged`). Полной песочницы продукта (сеть/ФС/ресурсы для любых инструментов) нет | **P2** |
| Checkpoints и откат | `checkpoints-and-rollback.md` | **закрыт**: `prokop checkpoints` — снимки путей, откат со страховочным снимком, потолки и игнорирование; инструмент `checkpoint` для агента | — |
| Web-search / X-search / browser | `web-search.md`, `x-search.md`, `browser.md` | **частично (0.17.0)**: `web_search`/`web_fetch` (opt-in, `ddg`/`searxng`/`mojeek`/`brave`/`serpapi`, `browser` — Bing через Playwright extra `browser`, SSRF/pinned IP + `BrowserGuard`) и JS-рендер `fetch_render: off\|fallback\|always`, сборка документов HTML/PDF/DOCX; нет X-search, обхода капч/авторизации/соцсетей, истории поиска, пула браузерных контекстов и движков кроме Bing | **P2** (частично) |
| OCR текста/таблиц и документов | `ocr` (DeepSeek OCR API) | **частично закрыт (0.21.0 + 0.23.0, opt-in `ocr.enabled: false`)**: `DeepSeekOcrEngine` (`POST {base_url}/tools/ocr`, multipart `file` + `purpose`, `purpose` `text_recognition\|rich_layout_recognition`, ретраи только транзиентных, `strip_layout_tokens`, `truncated` с усечением `pages`), `MediaIngest` для `PHOTO` MAX (`[Текст на изображении: …]`, fallback на vision) и **для `DOCUMENT` MAX** (`[Текст из файла: …]`, PDF/DOC/DOCX/PPT/PPTX + изображения, заглушки для выключенного OCR/неподдерживаемого формата/сбоя/загрузки, повтор `rich_layout_recognition` → `text_recognition`, `\btable\b` по границе слова), CLI `prokop ocr` (`--max-chars` 200..200000), тулсет `ocr`/`ocr_recognize`; PDF/DOCX/PPTX и изображения PNG/JPEG/WebP/GIF/BMP/TIFF — по возможностям DeepSeek OCR API (100 MiB / 1000 страниц / 180 с / 15 параллельных; $0.225/1000 страниц); данные уходят в DeepSeek (вне РФ), локальный OCR (Tesseract/веса DeepSeek-OCR) и кэш/дедупликация вне; голос/видео/аудио MAX в OCR не идут | **P2** (частично) |
| Vision / TTS / voice / wake-word / image-gen | 5 разделов | **частично (0.13.0 + 0.20.0)**: голос opt-in — STT/TTS `http` OpenAI-совместимый и `command`, `VoiceService`/`VoiceIngest`, входящий голос Telegram → транскрипт, CLI `voice transcribe|say`, чек `doctor`; **0.20.0 — vision для входящих фото MAX** (`MediaIngest` + `OpenAIVisionDescriber`, OpenAI-совместимый `image_url` data URL, конфиг `auxiliary.vision` с `api_key_env`, описание в тексте хода, заглушки без зрения/при сбое); нет ответа голосом в мессенджерах, MAX/VK аудио, микрофона/стриминга, wake-word; vision — только фото MAX (видео/аудио нет; документы MAX — через OCR в 0.23.0), одно изображение на сообщение, нужен прокси для `gigachat` | **P2** (частично) |
| Плагины и hooks | `plugins.md`, `hooks.md` | **частично (0.14.0)**: hooks-наблюдатели `on_tool_result`/`on_turn_end`/`on_session_end` из кода (асинхронная очередь, таймаут, слив, изоляция ошибок); `command`/`exec`/`plugins` из конфига не исполняются (предупреждение `doctor`); сторонние плагины — нет | **P2** (частично) |
| API-server (OpenAI-совместимый) | `api-server.md` | нет | **P2** |
| Web-dashboard | `web-dashboard.md` | нет | **P2** |
| ACP | `acp.md` | нет | **P2** |
| Credential pools | `credential-pools.md` | **закрыт (0.14.0)**: `providers.<имя>.keys` (`env:ИМЯ`)/`env_vars`/`key_strategy: fill_first\|round_robin`, 429 → следующий ключ без ожидания, 401/403 → ключ нерабочий, `key_id=sha256[:8]` без значений секретов, `prokop providers health` | — |
| Fallback-провайдеры, роутинг | `fallback-providers.md`, `provider-routing.md` | **закрыт (0.14.0 + 0.11.0)**: `providers.fallback.chain`/`triggers`/кулдауны/залипание в ходе, `state/health.json`, классификация ошибок и `Retry-After`; роутинг — `routing/*` (0.11.0), при `router.enabled: true` без явных флагов владеет `RoutedTransport`, с явными — `providers.fallback` | — |
| Code-execution (песочница кода) | `code-execution.md` | нет | **P2** |
| LSP | `lsp.md` | нет | **P2** |
| Batch-processing, deliverable-mode | 2 раздела | нет | **P2** |
| Профиль-дистрибутивы, multi-profile gateway | 2 раздела | профили есть, дистрибутивов нет | **P2** |
| Kanban / goals / heartbeat / loops / MoA | 5 разделов | нет | **P2** |
| Git worktrees | `git-worktrees.md` | нет | **P2** |
| Импорт из других агентов | `import-from-other-agents.md` | нет | **P2** |
| Document extraction, context-files/references, tool-search | 4 раздела | нет | **P2** |

## Вывод

- **Ядро агента у prokop на уровне**: цикл хода, инструменты, навыки, память,
  сессии, планировщик, делегирование, терминальные бэкенды, гейтвей-ядро,
  GUI-автоматизация и командная строка закрыты собственными спеками и
  тестами; бенчмарк 9/9.
- **Отставание — в интеграциях и UX-обвязке**, а не в качестве ядра. Это
  ожидаемо: аналог — продукт, `prokop` — ядро.
- Чтобы «не хуже» стало проверяемым утверждением, а не лозунгом, закрывать
  гэпы нужно по приоритету: изоляция исполнения доведена до контейнера
  (**opt-in**, 0.9.0), песочница уровня продукта (любые инструменты, сеть, ФС,
  ресурсы) — платформенно-специфична и остаётся гэпом; остальные платформы
  обмена сообщениями — по запросу (контракт проверен на Telegram и MAX).

## Закрытые гэпы

| Гэп | Изменение | Что сделано |
|---|---|---|
| CLI | `prokop-cli` | команда `prokop` с локальными и сетевыми командами, `--json`, фиксированные коды возврата, кроссплатформенный stdio |
| MCP-клиент | `mcp-client` | общий клиент MCP по stdio, секция `mcp.servers` в профиле, мост инструментов в реестр ядра, подкоманда `prokop mcp` |
| TUI | `prokop-tui` | `prokop tui`: редактирование, история, статусная строка, слэш-команды, потоковый вывод, запись сессии; опциональный extra `tui` |
| Checkpoints и откат | `prokop-checkpoints` | снимки путей, откат со страховочным снимком, безопасное поведение по умолчанию, потолки и игнорирование, инструмент `checkpoint` |
| Слой политик безопасности | `prokop-security` | deny/allow для команд и путей, единая точка решения с фиксированным приоритетом, аудит решений, инспекция из CLI. Границы слоя заявлены явно |
| Реализации контрактов | `prokop-integrations` | файловый провайдер памяти (постоянная память профиля + инструменты) и адаптер Telegram (полный контракт платформы); `memory.provider` наконец подключён |
| Адаптер MAX | `max-adapter` | полноценная реализация контракта платформы для российского мессенджера: подключение, отправка с разбиением, индикатор набора, медиа в два шага, длинный опрос с указателем, нормализация событий, адресация диалога через `user:` |
| Контейнерный бэкенд | `prokop-docker-backend` | Docker **opt-in**: секция `backends`, одноразовый контейнер на команду, уровни `restricted`/`workspace`/`privileged`, окружение по именам, `cwd` в `/workspace`, выбор бэкенда профилем для `run_command`/`until_bash`, чек `doctor`. Серверлесс остаётся гэпом |
| Провайдеры: фолбэк и пул ключей | `prokop-resilience` | `providers.fallback.chain` с триггерами и кулдаунами, `providers.<имя>.keys`/`env_vars`/`key_strategy`, `ResilientTransport` как единственный владелец ретраев (jitter + `Retry-After`), `ProviderError` с категориями, `state/health.json`, `providers health`; при `router.enabled` без явных флагов `providers.fallback` игнорируется |
| Трасса хода (opt-in) | `prokop-resilience` | `trace.enabled: false` по умолчанию; JSONL в `traces/` с событиями `turn_start`/`model_call`/`retry`/`provider_switch`/`tool_call`/`compression`/`hook_error`/`turn_end`, редакция секретов на записи (`metadata`/`redacted`/`full`), ретеншн, `trace show|export` (`--turn`/`--type`/`--format`), `usage.trace_path` |
| Hooks жизненного цикла (наблюдатели) | `prokop-resilience` | `on_tool_result`/`on_turn_end`/`on_session_end` из кода, ограниченная очередь, таймаут, слив (`drain_timeout_s`), изоляция ошибок (`hook_error`); `command`/`exec`/`plugins` из конфига не исполняются — остаётся гэпом |
| Task Engine (очередь задач) | `prokop-task-engine` | opt-in секция `tasks` и отдельный каталог `<профиль>/tasks/`: 9 статусов, жёсткие переходы, DAG `needs`, `Task`/`TaskError` (`max_wall_s`, `acceptance`), реестр `tasks.json` (атомарно, карантин битого), журнал `journal/<id>.jsonl`, цели `prompts/<id>.txt`, результаты `results/<id>.txt`, движок одного хода `executor: turn` с lease/идемпотентностью/`recover`/`deadline`, CLI `tasks add\|list\|show\|run\|resume\|accept\|reject\|pause\|cancel\|retry\|recover\|prune` (коды 0/1/2/3), проводка к `_turn_async`/`run_turn_resume` и чек `doctor` `задачи`; `add`/`list`/`show` работают без opt-in; `orchestrator/tasks.json`/`cron`/`graph`/`subagents` и `state.db` не тронуты; MCP/TUI-инструментов задач нет, `acceptance` — метаданные |
| Память 3.0: сессии и источники | `prokop-memory-sessions` | opt-in секции `memory.sessions`/`memory.sources` (по умолчанию `enabled: false` — 0.18.1 байт-в-байт): журнал сообщений всех источников `TurnJournal` (`state.db`: `message_meta`, `session_summaries` + FTS/триграммы, схема v2 без изменения `messages`, редакция/лимиты, best-effort, `delegate` → `source="subagent"`), саммари сессий без LLM (детерминированно, разделы Тема/Участники/Что сделано/Открытые вопросы/Факты), recall («что делал 3 дня назад», RU/EN/ISO-окно, FTS, scope ALL/LOCAL/source_key, блок «Из прошлых сессий:»), память источников (`sources.db`: sources/participants/source_events/source_notes, `observe_event` из gateway, `observe_update` MAX/Telegram, `chat_info` один раз, текст сообщений не хранится, `source_note`/`source_read`), scope/приватность (`memory_records.source`, `allowed_sources`, изоляция групп/CLI/ЛС, редакция секретов/ПДн), CLI `sessions summary\|recall\|prune`, `memory sources list\|show\|note`, `memory forget --source\|--platform\|--purge`, `memory search --json` + журнал/саммари, `doctor` чек «память 3.0». Границы: без LLM-саммаризации/embeddings/rerank/семантического поиска, web-UI/TUI-экранов, межпрофильного обмена, отдельных сессий субагентов, медиа/голоса; `graph`-ходы журнал не пишут |

## Как закрывать

Крупные гэпы — только через OpenSpec (`/opsx-propose` → `/opsx-apply`), по
одному изменению на гэп, со синхронизацией спек в `openspec/specs` и
архивацией по завершении. Операционные задачи — в `.prokop/tasks.md`.
