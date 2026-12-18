# Бэклог: агентский бенчмарк PROKOP vs OpenClaw

> Статус набора: готов. Оба агента прогнаны (PROKOP 9/9, OpenClaw 9/9).
> Дата создания: 2026-08-30. Обновлено: 31.08.2026. Путь набора: `D:\OBS_custom_app_2\benchmark\`
> Источник: `D:\OBS_custom_app\BACKLOG.md`

---

## 1. Спека набора

**Цель:** воспроизводимо сравнить агентов (PROKOP, OpenClaw) на инструментальных задачах в равных условиях.

**Принципы:**
- Каждая задача = папка `benchmark/<id>/` с `TASK.md` (поручение) и `work/` (рабочая директория агента).
- Проверка независимым валидатором: `python benchmark/<id>/work/validate.py` → PASS/FAIL.
- Метрики: кол-во PASS, время на задачу, число итераций.

**Покрытие навыков:**

| Категория | Задачи |
|-----------|--------|
| terminal / файлы | T1, T2 |
| написание кода | T3, T4 |
| web / API | T5 |
| поиск / парсинг | T6 |
| браузер | T7 |
| swe / отладка | T8 |
| данные + рассуждение (GAIA) | T9 |

**Ограничения / честность:**
- Сравниваем агентские процедуры, а не качество модели: движок у всех один — deepseek-v4-flash (см. §3).
- Каждому агенту выдаётся чистый набор без подсказок о валидаторах.

---

## 2. Задачи

| ID | Задача | Навыки | Статус | Приоритет | Ссылки |
|----|--------|--------|--------|-----------|--------|
| T1 | Структура каталогов + сумма чисел (ожидается 100) | terminal, файлы | ✅ PASS (PROKOP) | high | `benchmark/T1_files/` |
| T2 | Git-репозиторий, ровно 3 коммита | git, shell | ✅ PASS (PROKOP) | high | `benchmark/T2_git/` |
| T3 | FizzBuzz на Python (N из argv) | coding | ✅ PASS (PROKOP) | high | `benchmark/T3_fizzbuzz/` |
| T4 | Пятницы 13-е за 2020–2024 | Python, данные | ✅ PASS (PROKOP) | high | `benchmark/T4_friday13/` |
| T5 | Последний релиз Flask через GitHub API | web/API | ✅ PASS (PROKOP) | high | `benchmark/T5_web/` |
| T6 | Найти `REFUND_REQUIRED` в логе 50k строк | search | ✅ PASS (PROKOP) | high | `benchmark/T6_logsearch/` |
| T7 | Цена «Widget Pro» с локального сайта (браузер) | browser | ✅ PASS (все агенты) | medium | `benchmark/T7_browser/` |
| T8 | Фикс бага скидки в `invoice.py` | swe | ✅ PASS (все агенты) | medium | `benchmark/T8_swe/` |
| T9 | GAIA: клиенты North, заказ >500, без refunded | gaia | ✅ PASS (все агенты) | low | `benchmark/T9_gaia/` |

**Открытые задачи (backlog):**

| ID | Задача | Статус | Приоритет |
|----|--------|--------|-----------|
| B2 | Прогнать набор на OpenClaw | ✅ done (6/6 PASS, 31.08.2026) | high |
| B3 | Добавить браузерную задачу (Playwright/WebVoyager) | ✅ done (T7, 31.08.2026) | medium |
| B4 | Добавить SWE-задачу (фикс реального бага в коде проекта) | ✅ done (T8, 31.08.2026) | medium |
| B5 | Добавить GAIA-подобную задачу (поиск + рассуждение) | ✅ done (T9, 31.08.2026) | low |
| B6 | Встроить правила-чеклисты из прогона (см. раздел 3) | ✅ done (SOUL.md, 31.08.2026) | high |
| B7 | Прогнать новые задачи T7–T9 на PROKOP и OpenClaw | ✅ done (9/9, 9/9, 31.08.2026) | high |

---

## 3. Результаты прогона PROKOP

| ID | Результат | Время | Примечание |
|----|-----------|-------|------------|
| T1 | PASS | ~0.3s | 1 итерация (типы в PowerShell: `Measure-Object` склеил строки) |
| T2 | PASS | ~3.5s | 1 итерация (`Add-Content` без переноса строки) |
| T3 | PASS | 0.34s | с первого раза |
| T4 | PASS | 0.21s | с первого раза |
| T5 | PASS | 7.5s | сеть, 1 запрос |
| T6 | PASS | 0.37s | с первого раза |

**Итог: 6/6 PASS.**

### Прогон OpenClaw (31.08.2026)

| Агент | T1 | T2 | T3 | T4 | T5 | T6 | T7 | T8 | T9 | Итог |
|-------|----|----|----|----|----|----|----|----|----|------|
| PROKOP | PASS | PASS | PASS | PASS | PASS | PASS | PASS | PASS | PASS | **9/9** |
| OpenClaw | PASS | PASS | PASS | PASS | PASS | PASS | PASS | PASS | PASS | **9/9** |
| Hermes | PASS | PASS | PASS | PASS | PASS | PASS | PASS | PASS | PASS | **9/9** |

- Hermes Agent v0.20.5, `HERMES_HOME=C:\Users\yaugu\.hermes-bench`, флаг `--no-restore-cwd`, времена 250–600 с на задачу; детали — `benchmark/RESULTS.md`. Все результаты сняты при k=1 в разных условиях — сравнимы как „прошёл/не прошёл“, не как метрики надёжности.

- **OpenClaw** (2026.5.7, deepseek-v4-flash): прогнан через `openclaw agent --local --json`; быстрее всех (~44–150s). Урок: в T2 удалил `validate.py` (счёл артефактом проверки) — при напоминании в промпте не трогать валидатор этого не повторилось.
- Все прогоны на чистой копии набора без подсказок о валидаторах; движок у всех один — deepseek-v4-flash.

### Уроки (задачи на улучшение PROKOP)

| # | Правило | Источник ошибки |
|---|---------|-----------------|
| 1 | Сразу после решения прогонять валидатор; при FAIL — чинить и перепроверять | сработало во всех 6 |
| 2 | Явная конвертация типов в PowerShell: `[int](Get-Content ...)` вместо авто-каста | T1 |
| 3 | Чек-лист файловых операций: перед `Remove-Item -Recurse` → `Get-ChildItem`; контролировать переносы строк | T2 |
| 4 | Проверять состояние перед итерацией (`git status`, промежуточные файлы) | T2 |

---

## 4. Артефакты

- `benchmark/README.md` — полное описание набора и процедуры прогона.
- `benchmark/RESULTS.md` — таблица результатов и бланк под OpenClaw.
- `benchmark/T*/work/validate.py` — валидаторы задач.

---

## 5. Из внешних ревью (2026-11-25)

Источник — `docs/reviews/2026-11-25/` (GPT-разбор Prokop vs Hermes + roadmap фаз 0–5).
Разбор по существу и сверка с кодом — `docs/ANALYSIS_2026-11-25_external_review.md`.

**Главный вывод разбора:** приоритет ревью инвертирован. Память, навыки, progressive
disclosure, компрессия контекста и FTS-индекс **написаны, но не подключены к циклу хода**
(`cli/commands.py:190` создаёт `AgentTurn` без `memory`/`tool_registry`;
`build_manager` не вызывается нигде; `apply_disclosure` — только в тесте;
`add_message` не индексирует). Сначала wire-up, потом Memory 2.0.

| ID | Задача | Статус | Приоритет |
|---|---|---|---|
| W1 | M-1: включить память, навыки и инструменты в ход (`prokop-memory-learning-mvp`) | **сделано 25.11**: 660 passed (было 549), коммит `fc16239` (docs — `d8c7cee`) | **P0** |
| W2 | M-2: индекс памяти SQLite+FTS5, гибридный recall, дедуп/TTL/полное забывание | открыта | P1 |
| W3 | M-3: Learning Loop — nudge, кандидаты в навыки, куратор по метрикам (не mtime) | **сделано 13.12**: сигналы/nudge, кандидаты+`promote`, метрики и куратор, стык SERV_PRACTICA; 913 passed; change `prokop-memory-learning-mvp` в архиве | P1 |
| W4 | Подключить `compress_context` и инкрементальный `index_message` (написаны, не вызваны) | открыта | P1 |
| W5 | Security: командная политика привязана к незарегистрированному `run_command` — зарегистрировать и покрыть тестом | открыта | P1 |
| W6 | После MVP: Docker (opt-in)/SSH backends, gateway RU (VK/MAX/Telegram), model router, Task Engine, голос | **Docker — сделано 14.12 (0.9.0)**: `backends.docker`, `DockerBackend`, уровни изоляции, выбор профилем, `doctor`; **SSH — сделано 14.12 (0.12.0)**: `backends.ssh`, `SSHBackend`, `remote_workdir`, коды `255` по категориям, `doctor` без сети, строгая секция; **голос — сделано 14.12 (0.13.0)**: opt-in `voice`, STT/TTS `http` OpenAI-совместимый и `command`, `VoiceService`/`VoiceIngest`, входящий голос Telegram, CLI `voice transcribe|say`, чек `doctor`, 2563 passed; gateway RU (0.10.0) и model router (0.11.0) — сделано; **отказоустойчивость — сделано 15.12 (0.14.0)**: `providers.fallback`/пул ключей/`ResilientTransport`, трасса хода opt-in, hooks-наблюдатели, `providers health`, `trace show|export`, `doctor --live`, аддитивный `usage`, 2967 passed; **Task Engine — сделано 15.12 (0.15.0, `prokop-task-engine`)**: opt-in секция `tasks`, пакет `tasks/` и каталог `<профиль>/tasks/` (реестр/журнал/результаты), 9 статусов и жёсткие переходы, DAG `needs`, движок одного хода `executor: turn` с lease/идемпотентностью/`recover`, CLI `tasks add|list|show|run|resume|accept|reject|pause|cancel|retry|recover|prune` (коды 0/1/2/3; `add`/`list`/`show` без opt-in), проводка к `_turn_async`/`run_turn_resume` и чек `doctor` `задачи`, 3188 passed; `orchestrator/tasks.json`/`cron`/`graph`/`subagents` и `state.db` v2 не тронуты; без исполнителей `graph`/`subagent`/shell, демона, MCP/TUI-инструментов задач, `acceptance` — метаданные; **веб-поиск и документы — сделано 15.12 (0.16.0, `prokop-web-documents`)**: opt-in секция `web` и набор `web` (`web_search`/`web_fetch`, провайдеры `ddg` по умолчанию/`searxng`/`mojeek`/`brave`/`serpapi`, `api_key_env`, SSRF + pinned IP, ручные редиректы ≤3, whitelist content-type, потоковый лимит байт, очистка HTML stdlib, in-process кэш `OrderedDict`, лимит K с кэш-хитами, scope хода в `AgentTurn.run`/`resume`), секция `documents` и набор `documents` (`document_create`, Markdown-парсер, нумерация/TOC, шаблоны `report`/`spec`/`guide` RU/EN, HTML/PDF/DOCX через extra `docs`, `build_document` с workspace/политикой и атомарной записью, CLI `docs build|templates`, `documents.font_path`), проводка секций в `Config` и тулсетах (`subagents` последним, `ConfigError` из `build_turn_tools`), чеки `doctor` `веб`/`документы`, шаблон навыка `docs/skills/documents/SKILL.md`, 3595 passed; вне 0.16: Playwright/JS-рендер, авторизация/капча/соцсети, история поиска на диск, платные API по умолчанию, диаграммы/ЭЦП/совместное редактирование, DOCX→PDF/LibreOffice, WeasyPrint/Jinja2/trafilatura/bs4/markdown, `allow_private`; **браузерный провайдер и JS-рендер — сделано 15.12 (0.17.0, `prokop-browser-web`)**: opt-in `web.provider: browser` (Bing/Chromium через Playwright, optional extra `browser`, ленивый импорт, `search_url`/`headless`/`timeout_s` 1..60, локаль `ru-RU`, один браузер на вызов, закрытие в `finally`), `fetch_render: off|fallback|always` (порог 200 символов; без фолбэка на ошибках HTTP-пути и SSRF), `BrowserGuard` (старт, `page.url`, route-аборт приватных/`file:`/`javascript:`, аборт `image`/`media`/`font`), `parse_bing` (`li.b_algo`, раскрытие `ck/a?...&u=a1...`), проводка в `WebSession`/`tools` (`browser_driver`, ключ кэша с `search_url`, схемы инструментов 0.16.0 не меняются), `doctor`-чек `playwright`, extra `browser` (`playwright>=1.45,<2`) + `playwright install chromium`; 3771 passed; вне 0.17: капчи/anti-bot, пул контекстов, `web.fallback`, движки кроме Bing, изоляция DNS-TOCTOU Chromium, авторизация/соцсети/история поиска; **MAX-группы, каналы и файлы в чат — сделано 16.12 (0.18.0, `prokop-max-groups`)**: события MAX (`bot_started` → `/start`, `bot_added`/`bot_removed` только лог, `message_edited`/self-loop игнор, `resolve_chat_type`, `message_id`/`is_callback`), `allowed_chats` и per-platform `require_mention`, встроенные команды `/start`/`/help`/`/id` без модели, ответ в `chat_id` с `reply_to` только в первой части, тулсет `chat`/`send_file` (только в чате, workspace, denylist, ≤50 МБ), CLI `gateway status` (`allowed_chats`/`require_mention`/`toolsets.enabled`), шаблон навыка `docs/skills/max-community/SKILL.md`, фикс MAX upload (multipart с boundary без ручного `Content-Type`, имя ≤200, MIME части, токен из `token`/`fileId`/`url`/`photos.photoIds`, ретраи `attachment.not.ready` 5/15/45/90 с с инъекцией `sleep_fn`; живой тест LXC — PDF доставлен в ЛС владельца); 3905 passed; вне 0.18: входящие медиа MAX не скачиваются (`fetch_attachment` → `None`), webhook/`PATCH /me/commands`/pairing, авто-приветствие на `bot_added`, один бот на токен, права админа канала нужны, квота MAX 30 rps / 2 msg/s; **память 3.0 — сделано 17.12 (0.19.0, `prokop-memory-sessions`)**: opt-in `memory.sessions`/`memory.sources` (по умолчанию `enabled: false`), журнал сообщений всех источников `TurnJournal` (`state.db`: `message_meta`, `session_summaries` + FTS/триграммы, схема v2 без изменения `messages`), саммари сессий без LLM, recall («что делал 3 дня назад»), память источников (`sources.db`: источники/участники/события/заметки, без текста сообщений), scope/приватность, CLI `sessions summary|recall|prune`, `memory sources list|show|note`, `memory forget --source|--platform|--purge`; 4117 passed, 3 skipped (собрано 4120); вне 0.19: LLM-саммаризация/embeddings/rerank, web-UI/TUI-экраны, межпрофильный обмен, отдельные сессии субагентов, медиа/голос, `graph`-ходы журнал не пишут; **MAX входящие фото и зрение — сделано 17.12 (0.20.0, `prokop-max-media-vision`)**: `MaxAdapter._content` предпочитает `payload.url` из Update (fallback `token`), `fetch_attachment` (только http/https, хосты MAX/CDN + поддомены, literal IP/чужой хост/не-URL отклоняются до запроса, `Authorization` только на MAX-хосты, лимит 20 MiB по `content-length` и потоково, `filename`/`content_type`, сбой → `None` + warning без токена/URL), `gateway/vision.py` (`VisionDescriber`, `OpenAIVisionDescriber` — OpenAI-совместимый `image_url` data URL, `MediaIngest`: PHOTO → fetch → describe → `[Изображение: описание]` с подписью, заглушки без зрения/при сбое), `GatewayRuntime(media_ingest=...)` для PHOTO до хода (`None` — поведение 0.19.0), конфиг `auxiliary.vision` (`provider`/`model`/`base_url`/`timeout`/`api_key_env`, дефолты `base_url` по провайдеру, строгий разбор `auxiliary`), проводка `_build_gateway_runtime`/`gateway_run`; 4164 passed, 3 skipped (собрано 4167); вне 0.20: только PHOTO (документы/видео/аудио MAX не идут в зрение, голос MAX — unsupported), одно изображение на сообщение, файлы > 20 MiB не скачиваются, временный URL MAX может истечь, vision — отдельный вызов модели, `gigachat` требует прокси с поддержкой `image_url`; **OCR через DeepSeek OCR API — сделано 17.12 (0.21.0, `prokop-ocr`, opt-in `ocr.enabled: false`)**: строгая секция `ocr` (`provider: deepseek`, `api_key_env: DEEPSEEK_API_KEY`, `base_url`/`timeout_s`/`max_chars`/`purpose`/`fallback_vision`/`min_text_chars`/`max_file_bytes`), `DeepSeekOcrEngine` (`POST {base_url}/tools/ocr`, multipart `file`+`purpose`, `Authorization: Bearer` из окружения, `pages[].text`/`page_count`/`truncated`, error-in-200, ретраи только транзиентных 429/500/503/504/сеть/таймаут, 400/402/408/413 и «did not finish» без ретраев, `strip_layout_tokens`, логи без ключа/байтов/текста), интеграция в `MediaIngest` для `PHOTO` (`[Текст на изображении: …]` с сохранением подписи, fallback на `[Изображение: …]`, подсказка «таблица/table/разметка/структура» → `rich_layout_recognition`, `ocr=None` — 0.20.0 байт-в-байт), проводка `_build_gateway_runtime`/`gateway_run`, CLI `prokop ocr <file> [--layout] [--purpose …] [--max-chars N] [--json]`, тулсет `ocr` (`ocr_recognize`, не в `DEFAULT_ENABLED`, workspace + denylist + лимит); 4306 passed, 3 skipped (собрано 4309); вне 0.21.0: OCR только при `ocr.enabled: true`, форматы/лимиты по возможностям DeepSeek OCR API (100 MiB / 1000 страниц / 180 с / 15 параллельных; $0.225/1000 страниц — тариф провайдера), данные уходят в DeepSeek (вне РФ) — локальные варианты (Tesseract/веса DeepSeek-OCR) вне 0.21.0, один движок, без кэша/дедупликации, OCR только для `PHOTO` MAX, `auxiliary.vision` не менялся; **почта и Яндекс.Календарь — сделано 17.12 (0.22.0, `prokop-mail-calendar`, opt-in `mail.enabled: false` / `calendar.enabled: false`)**: секция `mail` (`credentials_path`, `allow_write`, `timeout_s`, `max_list`, `max_chars`, `max_search_results`, `max_attachments`, `max_attachment_bytes`, `max_message_bytes`), `mail.json`-совместимые креды, stdlib IMAP/SMTP (MUTF-7, `SELECT readonly` + `BODY.PEEK[]` без `\Seen`, поиск ISO→`DD-Mon-YYYY`, `In-Reply-To`/`References`, `SMTP_SSL`/`STARTTLS`), вложения только внутри workspace/из workspace (безопасные имена, `_2`, лимиты, `skipped`), 9 инструментов `mail_*`, CLI `prokop mail accounts|folders|list|search|read|flag|send`, `doctor` чек «почта»; секция `calendar` (`provider: yandex|yandex_calendar`, `credentials_path`, `allow_write`, `base_url`, `token_url`, `timeout_s`, `default_days`, `max_events`, `max_description_chars`), `yandex_calendar.json` + OAuth refresh (атомарная запись под `FileLock`, `chmod 600`, 400/401 → нужна повторная авторизация), CalDAV на `httpx` + stdlib XML (discover, PROPFIND, REPORT, PUT с `If-None-Match`/`If-Match`, DELETE, 401 → один refresh+повтор), ручной ICS (UTC/all-day, TZID-карта 11 зон + MSK, RRULE, VALARM, складки), 8 инструментов `cal_*`, CLI `prokop calendar list|events|today|week|create|update|delete`, `doctor` чек «календарь»; навыки `docs/skills/mail/SKILL.md` и `docs/skills/calendar/SKILL.md`; opt-in авторитетен, порядок `web → ocr → mail → calendar → subagents`, `delegate` последний, `build_toolbelt(Config())` не изменился; секреты только в JSON/env и не логируются, `allow_write: false` по умолчанию, удаление события — `confirm=true`, TLS не отключается, предупреждение MAX: `allow_all: true` + `allow_write: true` без `allowed`/`allowed_chats` недопустимы; 4898 passed, 3 skipped (собрано 4901; +592 к 0.21.0); вне 0.22.0: почта без OAuth/XOAUTH2, IDLE/push, черновиков, правил, CLI `mail move`/`mail attachments` нет; календарь только `provider: yandex`, без Я.Диска/материалов, `cal_from_agenda`/`cal_import_ics`, MKCALENDAR, `ATTENDEE`/приглашений, воркера напоминаний, развёртывания RRULE-серий, произвольных TZ; повторяющиеся показываются мастером; **0.23.0 (18.12, `prokop-max-docs-ocr`)**: MAX `DOCUMENT` → OCR (`[Текст из файла: …]`, заглушки для выключенного OCR/неподдерживаемого формата/сбоя/загрузки), OCR-улучшения (`\btable\b`, повтор `rich_layout_recognition` → `text_recognition`, усечение `pages`, `--max-chars` 200..200000), встроенный профиль провайдера `gigachat` (`gigachat-proxy`, `127.0.0.1:8787`, `GIGACHAT_PROXY_KEY`), CalDAV origin-check абсолютных `href`, IMAP запрет `\`; 4961 passed, 3 skipped (собрано 4964); **0.24.0 (18.12, `prokop-audit-0240`)**: безопасный `mail move` (`UID MOVE`/`UIDPLUS` + `UID EXPUNGE`, без папочного `EXPUNGE`), сохранение полей ICS/REPORT UID в календаре, fail-closed cron store + claim/outbox/`interrupted` + валидация prompt-only/целей + `cron add --target`, `TaskJournal.read` при `OSError`, `tzdata` + warning зоны, CI `smoke`/`[dev,docs]`/hygiene production, Dockerfile multi-stage test/runtime; 5019 passed, 3 skipped (собрано 5022); **0.25.0 (18.12, `prokop-reasoning-0250`)**: сквозной `reasoning_effort` (`low|medium|high`, валидация `model`/`auxiliary`/`router.models`, `run_turn_once` → `AgentTurn` → `TransportConfig`, приоритет `router.models`, суб-агенты pass-through, `auxiliary.vision.reasoning_effort`, контракт `ProviderProfile` `supports_reasoning`/поле/значения + fail-safe warning, редакция reasoning в trace/journal тестами); 5053 passed, 3 skipped (собрано 5056); **0.26.0 (18.12, `prokop-cron-0260`)**: аренда запуска с продлением и fencing, поштучный claim, outbox с `attempts`/`next_attempt_at`/TTL/лимитом 5 попыток и `delivery_exhausted`; 5091 passed, 3 skipped (собрано 5094); **0.27.0 (19.12, `prokop-calendar-0270`)**: `CalendarService.update` передаёт только явно запрошенные поля, сохраняя `VALARM` и неизменённые ICS-свойства; 5094 passed, 3 skipped (собрано 5097) | P2 |
| W7 | Вынос `quota`/`promo`+guard в форк, **0 портов** в ядре — проектные форки не смешивать с ядром | открыта | **P0** |
| W8 | Перенос в **GitVerse** (главный репо), пуш, `openspec validate` в CI, bump `0.1.1` | открыта | **P0** |
| W9 | **Оркестрация (замещение)**: `spawn`/`collect`/`reporter` → `registry`/`router` → `queue`/`sweeper` | открыта | P1 |
| W10 | **Субагенты**: роли, глубина, бюджеты, асинхронная сводка + B2/B3 | **сделано 13.12**: 0.4.0 — секция `subagents`, `delegate`+набор, дерево-бюджеты, изолированный дочерний ход, сессионная доставка, `usage.subagents`; 1169 тестов; change `prokop-subagents-w10` открыт (B2/B3 — отдельный шаг) | P1 |
| W11 | **Гейты и журнал (M2)**: durable-пауза подтверждения в `state.db`, продолжение `turns resume`, `runs` (журнал `log.jsonl`, курсор, экспорт `journal`/`handoff`), схема v2, `security/redact.py`, CLI `gates`/`turns`/`runs`, exit 3 | **сделано 13.12**: 0.5.0 — `gates/`, `runs/`, хуки цикла, предодобрение (один `ask` на гейт), durability через границу процесса; 1356 тестов; change `prokop-gates-runs` открыт (архив — после G4) | P1 |
| W12 | **Граф шагов и два роя (M3+M4)**: DSL/валидатор/раннер/пауза, затем `sweep-domains` и `legal-deadlines` на реальных контурах (read-only профиль, гейт записи, детерминированные сборщики, независимый чекер отчёта) | **сделано 16.12**: 0.7.0 — 15 кодов валидатора, `structure_hash`, `wait` (exit 3) + `graph resume`, рой из 13 хостов (пик 3, ≈$0.004), сроки 148/54, фикс адресации сводок по `subagent_id`; 1570 тестов; change `prokop-m4-swarms` открыт (архив — после G4) | P1 |

**Отклонено:** пять типов памяти как отдельные подсистемы + Knowledge Graph; vector search
в MVP; автопубликация навыков без приёмки; Benchmark Suite 2.0 с нуля (дублирует
`openspec/changes/prokop-bench-v2` — H1–H6, L1–L5); копирование Hermes целиком (ADR-0002/0003).

**Решено владельцем (12.12.2026):** кандидат + явный `promote` (автопубликация запрещена);
файловая память по умолчанию; **платные вызовы, включая embeddings, запрещены** — recall только
на FTS5/триграммах/лемматизации; Docker — opt-in; платформы — только RU-стек (VK, MAX, Telegram);
**GitVerse — главный репо** (GitHub — зеркало), пуш после гигиены; **quota/promo — вынос в форк,
0 портов**; оркестрация — замещение диспетчерской; самообучение — польза (процессы/паттерны/
практики, стык с `SERV_PRACTICA`); безопасность — страховка. Порядок контура:
самообучение → оркестрация → субагенты. Полный план — `docs/EVOLUTION.md`.
