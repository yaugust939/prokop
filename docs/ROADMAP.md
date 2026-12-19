# Дорожная карта PROKOP

> Актуальная последовательность этапов и версий — `docs/EVOLUTION.md` (2026-11-29).
> Этот файл остаётся описанием двух дорожек A (движок) и B (концепция).

Обновлено: 2026-11-22. Ведёт: владелец проекта + `SERV_ORCESTRATOR` (заказчик).
Две дорожки идут **параллельно** и не блокируют друг друга.

---

## A. Движок (продукт)

| Веха | Содержание | Артефакт | Оценка |
|---|---|---|---|
| **M0. Проект как проект** | рабочая копия в `PRO_PROKOPII_AGENT`, паспорт, ветки, CI, `pip install -e src`, 537 тестов зелёные | этот репозиторий, `ПРОЕКТ.md` | сделано 22.11 |
| **M1. Слоты и изоляция** | `slots/` (capacity: `opencode:3`, `browser:1`, `provider:4`, FIFO, holders) + `isolation/` (`copy` / `worktree` / `container`, env слота) | `v0.2.0` | 3,5 дня |
| **M2. Гейты и журнал** | `gates/` (durable-пауза в `state.db`, продолжение после ответа/рестарта) + `runs/` (`log.jsonl` с курсором, выгрузка в `journal` и `handoff`) | `v0.5.0` | сделано 13.12 |
| **M3. Граф процесса** | Python-DSL: `step`, `fan_out(branches, limit)`, `when(pred)`, `wait(attention)`, `loop(until_bash)` + валидатор (15 кодов), раннер (порядок, fail-closed, общий семафор, лимиты), пауза/резюме по `structure_hash`, CLI `graph` | `v0.6.0` | сделано 13.12 |
| **M4. Два роя на рабочих данных** | `sweep-domains` (13 доменов) и `legal-deadlines` (сроки) на реальных контурах | `v0.7.0` | сделано 16.12 |
| **M5? — кандидаты** | запись в чужой контур по подтверждению человека (payload → apply), WHOIS-сбор дат продления, прогон роя в CI на фикстурах | — | не начата; состав не утверждён |

> **Примечание (2026-12-13):** фактическая нумерация: `v0.3.0` — **W9 MVP оркестрации**
> (headless-сессии opencode, задачи, реестр/роутер, reporter), `v0.4.0` — **W10 субагенты**
> (секция конфига, дерево-бюджеты, глубина, изолированный дочерний ход, инструмент
> `delegate`, сессионная доставка сводки), `v0.4.1` — **остаток оркестрации** (реестр
> проектов/сессий из `opencode.db` read-only, роутер проекта и агента без LLM, очередь с
> семафором 2–3 и сериализацией по проекту, sweeper осиротевших `opencode run`,
> cron-цель `opencode`). Веха **M2 «Гейты и журнал»** перенесена в
> `v0.5.0`. Строки таблицы по вехам M2–M4 оставлены как исходный план.
>
> **Примечание (2026-12-13, релиз 0.5.0):** веха **M2 «Гейты и журнал»
> закрыта** в `v0.5.0` — durable-пауза (`gates`), продолжение `turns resume`,
> журнал прогона и экспорт `journal`/`handoff` (`runs`), схема `state.db` v2,
> CLI `gates`/`turns`/`runs` и код возврата `3`. Следующая веха — **M3 «Граф
> процесса»**, перенесена в `v0.6.0`; за ней M4 — `v0.7.0`.
>
> **Примечание (2026-12-13, релиз 0.6.0):** веха **M3 «Граф процесса»
> закрыта** в `v0.6.0` — пакет `graph` (DSL `step`/`fan_out`/`when`/`wait`/
> `loop`, `needs`, `structure_hash`), валидатор с 15 кодами и путём узла,
> раннер (порядок Кана, fail-closed, `max_steps` по фактическим шагам,
> `fan_out` под общим семафором `min(limit, subagents.max_children)`),
> durable-пауза `wait` поверх `gates` (код возврата `3`) и продолжение
> `graph resume` по `structure_hash` через снимок в `turns.state`, CLI `graph
> validate|run|resume|show`; `until_bash` проходит политику и аудит.
> Следующая веха — **M4 «Два роя на рабочих данных»**, `v0.7.0`.
>
> **Примечание (2026-12-16, релиз 0.7.0):** веха **M4 «Два роя на рабочих
> данных» закрыта** в `v0.7.0` — два графа из штатного DSL на реальных контурах:
> `sweep-domains` (13 хостов реестра доменов, `fan_out` с лимитом 3, сведение
> 13 досье, отчёт вебмастеру) и `legal-deadlines` (сроки картотеки `DL`: триаж →
> развилка «есть просрочка» → отчёт; 148 карточек, 54 просрочки), read-only
> профиль прогона, гейт `wait("approve_write")` для записи (payload, без
> исполнения), детерминированные сборщики данных (`probe_domains`,
> `collect_deadlines`, `fingerprint`), независимый чекер отчёта, адресация
> сводок по `subagent_id` (фикс зависания `graph run`). Харнесс и отчёты —
> `experiments/2026-12-16_M4-swarms/`. Следующий шаг — **M5?** (кандидаты:
> запись по подтверждению, WHOIS, рой в CI), состав не утверждён.

> **Примечание (2026-12-14, релиз 0.9.0):** первый пункт **P2** закрыт частично —
> контейнерный бэкенд **Docker (opt-in)**: секция `backends`, `DockerBackend` и
> `build_docker_argv`, уровни `restricted`/`workspace`/`privileged`, выбор бэкенда
> профилем для `run_command`/`until_bash`, чек `doctor`. Тихий откат на `local`
> запрещён.
>
> **Примечание (2026-12-14, релиз 0.12.0):** **SSH-бэкенд** сделан — opt-in
> (`backends.type: ssh`), системный клиент `ssh`, `remote_workdir` с
> POSIX-цитированием, коды `255` по категориям, `doctor` без сети. Gateway RU
> (0.10.0) и model router (0.11.0) тоже закрыты — бэкенды `local`/`docker`/`ssh`
> закрыты; веха M5 не начата.
>
> **Примечание (2026-12-14, релиз 0.13.0):** **голосовой контур** сделан в ядре
> — opt-in секция `voice` (`enabled: false`, `language="ru"`, loopback по
> умолчанию + `allow_remote`), STT/TTS `http` OpenAI-совместимый
> (`/audio/transcriptions` multipart, `/audio/speech` JSON) и `command` (argv
> без shell, `{input}`/`{language}`/`{output}`, stdin UTF-8, allowlist env,
> `kill_tree`), `VoiceService`/`VoiceIngest`, входящий голос Telegram →
> транскрипт в ход (ошибка → ответ + `voice_failures`), CLI
> `voice transcribe|say`, чек `voice` в `doctor` без сети. В очереди остался
> Task Engine; ответ голосом в мессенджерах, MAX/VK аудио, микрофон и
> wake-word — вне 0.13.0.
>
> **Примечание (2026-12-15, релиз 0.14.0):** **отказоустойчивость** сделана
> в ядре (`prokop-resilience`, opt-in секции `providers`/`trace`/`hooks`):
> классификация ошибок и `Retry-After`, `ResilientTransport` как единый
> владелец ретраев, пул ключей, `providers.fallback.chain` с кулдаунами и
> `state/health.json`, трасса хода JSONL (`trace.enabled: false`), hooks-
> наблюдатели, `exec_id`; CLI `providers health`, `trace show|export`,
> `doctor --live`, аддитивный `usage`. В очереди остался Task Engine;
> hooks-команды/плагины, стриминг/`stream_reset` и восстановление после аварии
> процесса — вне 0.14.0.
>
> **Примечание (2026-12-15, релиз 0.15.0):** **Task Engine** — последний пункт
> P2 — сделан (`prokop-task-engine`, opt-in `tasks.enabled: false`): отдельный
> пакет `tasks/` и каталог `<профиль>/tasks/` (реестр `tasks.json`, журнал,
> результаты), 9 статусов и жёсткая таблица переходов, DAG зависимостей `needs`,
> движок одного хода (`executor: turn`, lease/идемпотентность/`recover`,
> `deadline_exceeded`, изоляция ошибок), CLI
> `tasks add|list|show|run|resume|accept|reject|pause|cancel|retry|recover|prune`
> с кодами 0/1/2/3 (`add`/`list`/`show` без opt-in), проводка к
> `_turn_async`/`run_turn_resume` (`source="task"`, `Budgets`) и чек `doctor`
> `задачи`; 3188 passed, 3 skipped; `orchestrator/tasks.json`, `cron`, `graph`,
> `subagents` и `state.db` v2 не тронуты. Вне 0.15.0: исполнители
> `graph`/`subagent`/shell, демон/расписание, MCP/TUI-инструменты задач,
> машинная проверка `acceptance`.
>
> **Примечание (2026-12-15, релиз 0.16.0):** **веб-поиск и документы** сделаны
> (`prokop-web-documents`, opt-in `web.enabled: false`): набор `web`
> (`web_search`/`web_fetch`, провайдеры `ddg` по умолчанию/`searxng`/
> `mojeek`/`brave`/`serpapi`, SSRF + pinned IP, ручные редиректы ≤3,
> whitelist content-type, потоковый лимит байт, очистка HTML stdlib,
> in-process кэш `OrderedDict`, лимит K с кэш-хитами, scope хода в
> `AgentTurn.run`/`resume`); набор `documents` (Markdown-парсер, нумерация/TOC,
> шаблоны `report`/`spec`/`guide` RU/EN, HTML5/PDF/DOCX через extra `docs`,
> `build_document` с workspace/политикой и атомарной записью,
> `document_create`, CLI `docs build|templates`, `documents.font_path`);
> проводка секций `web`/`documents` в `Config` и тулсетах (`subagents`
> последним, `ConfigError` из `build_turn_tools`), чеки `doctor` `веб`/
> `документы`, шаблон навыка `docs/skills/documents/SKILL.md`; 3595 passed,
> 3 skipped. Вне 0.16.0: Playwright/JS-рендер, авторизация/капча/соцсети,
> история поиска на диск, платные API по умолчанию, диаграммы/ЭЦП/совместное
> редактирование, DOCX→PDF/LibreOffice, WeasyPrint/Jinja2/trafilatura/bs4/
> markdown, `allow_private`, сетевые тесты.
>
> **Примечание (2026-12-15, релиз 0.17.0):** **браузерный провайдер и
> JS-рендер** сделаны (`prokop-browser-web`): явный opt-in `web.provider:
> browser` (Bing/Chromium через Playwright, optional extra `browser`,
> ленивый импорт, `search_url`/`headless`/`timeout_s` 1..60, локаль `ru-RU`,
> один браузер на вызов, закрытие в `finally`), `web.fetch_render:
> off|fallback|always` (порог 200 символов; без фолбэка на ошибках HTTP-пути
> и SSRF), SSRF браузерного пути (`BrowserGuard`: старт, `page.url`,
> route-аборт приватных/`file:`/`javascript:`, аборт `image`/`media`/`font`),
> `parse_bing` (раскрытие `ck/a?...&u=a1...`), проводка в `WebSession`/`tools`
> (`browser_driver`, ключ кэша с `search_url`, K/scope без изменений),
> `doctor`-чек `playwright`, extra `browser` (`playwright>=1.45,<2`) +
> `playwright install chromium`. Вне 0.17.0: капчи/anti-bot и устойчивость к
> смене разметки Bing (конфигурируемый `search_url`), пул контекстов и
> фоновый браузер, `web.fallback`, движки кроме Bing, изоляция остаточного
> DNS-TOCTOU внутри Chromium, авторизация/соцсети/история поиска. 3771
> passed, 3 skipped.
>
> **Примечание (2026-12-16, релиз 0.18.0):** **MAX-группы, каналы и файлы
> в чат** сделаны (`prokop-max-groups`): `allowed_chats` и per-platform
> `require_mention`, встроенные команды `/start`/`/help`/`/id` без модели,
> события MAX (`bot_started` → `/start`, `bot_added`/`bot_removed` в лог,
> `message_edited`/self-loop игнор, `message_id`/`is_callback`), ответ в
> `chat_id` с `reply_to` только в первой части, тулсет `chat` и `send_file`
> (только в чате, workspace, denylist, ≤50 МБ), навык `max-community`, CLI
> `gateway status` с `allowed_chats`/`require_mention`/`toolsets.enabled`;
> фикс загрузки MAX (multipart с boundary без ручного `Content-Type`, имя
> ≤200, MIME части, ретраи `attachment.not.ready` 5/15/45/90 с; живой тест
> на LXC — PDF доставлен в ЛС владельца после повтора). Вне 0.18.0:
> входящие медиа MAX не скачиваются, webhook/`PATCH /me/commands`/pairing
> нет, авто-приветствия на `bot_added` нет, один бот на токен, права
> администратора канала нужны, квота MAX 30 rps / 2 msg/s. 3905 passed,
> 3 skipped.
>
> **Примечание (2026-12-17, релиз 0.19.0):** **память 3.0** сделана
> (`prokop-memory-sessions`, opt-in `memory.sessions`/`memory.sources`, по
> умолчанию `enabled: false`): журнал сообщений всех источников `TurnJournal`
> (`state.db`: `message_meta`, `session_summaries` + FTS/триграммы, схема v2
> не поднята), саммари сессий без LLM, recall («что делал 3 дня назад»),
> память источников (`sources.db`: источники/участники/события/заметки, без
> текста сообщений), scope/приватность (`memory_records.source`,
> `allowed_sources`), CLI `sessions summary|recall|prune`, `memory
> sources list|show|note`, `memory forget --source|--platform|--purge`,
> `memory search --json` + журнал/саммари, `doctor` чек «память 3.0».
> Вне 0.19.0: LLM-саммаризация/embeddings/rerank, web-UI/TUI-экраны,
> межпрофильный обмен, отдельные сессии субагентов, медиа/голос; `graph`-ходы
> журнал не пишут. **4117 passed, 3 skipped** (собрано 4120).
>
> **Примечание (2026-12-17, релиз 0.20.0):** **MAX входящие фото и зрение**
> сделаны (`prokop-max-media-vision`): `_content` предпочитает `payload.url`
> из Update (fallback `token`), `fetch_attachment` качает вложение только с
> хостов MAX/CDN (`Authorization` только на них, literal IP/чужой хост/не-URL
> до запроса, лимит 20 MiB по `content-length` и потоково, сбой → `None` +
> warning без секретов); `gateway/vision.py` (`OpenAIVisionDescriber` —
> OpenAI-совместимый `image_url` data URL, `MediaIngest`: `PHOTO` → fetch →
> describe → `[Изображение: описание]` с подписью, заглушки без зрения/при
> сбое); `GatewayRuntime(media_ingest=...)` до хода для `PHOTO`
> (`media_ingest=None` — поведение 0.19.0); конфиг `auxiliary.vision`
> (`provider`/`model`/`base_url`/`timeout`/`api_key_env`, строгий разбор
> `auxiliary`); проводка `_build_gateway_runtime`/`gateway_run`. Вне 0.20.0:
> только `PHOTO`, одно изображение на сообщение, > 20 MiB не скачиваются,
> временный URL может истечь, vision — отдельный вызов модели, `gigachat`
> требует прокси с поддержкой `image_url`. **4164 passed, 3 skipped**
> (собрано 4167).
>
> **Примечание (2026-12-17, релиз 0.21.0):** **OCR через DeepSeek OCR API**
> сделан (`prokop-ocr`, opt-in `ocr.enabled: false` — поведение 0.20.0
> байт-в-байт): секция `ocr` (строгий `OcrConfig`, `provider: deepseek`,
> `api_key_env: DEEPSEEK_API_KEY`, `base_url: https://api.deepseek.com/v1`,
> `timeout_s: 180`, `max_chars: 12000`, `purpose: text_recognition|
> rich_layout_recognition`, `fallback_vision: true`, `min_text_chars: 20`,
> `max_file_bytes: 104857600`), `DeepSeekOcrEngine` (`POST
> {base_url}/tools/ocr`, multipart `file` + `purpose`, `Authorization:
> Bearer` из окружения, `pages[].text`/`page_count`/`truncated`,
> error-in-200, ретраи только транзиентных, `strip_layout_tokens`, логи без
> ключа/байтов/текста, `aclose` только своего клиента); интеграция в
> `MediaIngest` для `PHOTO` (`fetch_attachment` → OCR → `[Текст на
> изображении: …]` с сохранением подписи и без describer; fallback на
> `[Изображение: …]`; подсказка «таблица/table/разметка/структура» →
> `rich_layout_recognition`; `ocr=None` — 0.20.0 байт-в-байт), проводка
> `_build_gateway_runtime`/`gateway_run`; CLI `prokop ocr <file> [--layout]
> [--purpose …] [--max-chars N] [--json]`; тулсет `ocr` и инструмент
> `ocr_recognize` (не в `DEFAULT_ENABLED`, workspace + denylist + лимит).
> Вне 0.21.0: OCR только при `ocr.enabled: true`; форматы и лимиты — по
> возможностям DeepSeek OCR API (100 MiB / 1000 страниц / 180 с / 15
> параллельных; $0.225/1000 страниц — тариф провайдера); данные уходят в
> DeepSeek (вне РФ) — для РФ-контура vision GigaChat/локальные варианты
> (Tesseract/веса DeepSeek-OCR); один движок, без кэша/дедупликации; OCR
> только для `PHOTO` MAX; `auxiliary.vision` не менялся. **4306 passed,
> 3 skipped** (собрано 4309; +142 к 0.20.0).
>
> **Примечание (2026-12-17, релиз 0.22.0):** **почта и Яндекс.Календарь**
> сделаны (`prokop-mail-calendar`, opt-in `mail.enabled: false` /
> `calendar.enabled: false`): секция `mail` (`credentials_path`,
> `allow_write`, `timeout_s`, `max_list`, `max_chars`, `max_search_results`,
> `max_attachments`, `max_attachment_bytes`, `max_message_bytes`),
> `mail.json`-совместимые креды, stdlib IMAP/SMTP (MUTF-7, `SELECT readonly`
> + `BODY.PEEK[]` — чтение не ставит `\Seen`, поиск ISO→`DD-Mon-YYYY`,
> `In-Reply-To`/`References`, `SMTP_SSL`/`STARTTLS`), вложения только внутри
> workspace/из workspace (безопасные имена, `_2`, лимиты, `skipped`),
> 9 инструментов `mail_*`, CLI `prokop mail
> accounts|folders|list|search|read|flag|send`, `doctor` чек «почта»;
> секция `calendar` (`provider: yandex|yandex_calendar`, `credentials_path`,
> `allow_write`, `base_url`, `token_url`, `timeout_s`, `default_days`,
> `max_events`, `max_description_chars`), `yandex_calendar.json` + OAuth
> refresh (атомарная запись под `FileLock`, `chmod 600`, 400/401 → нужна
> повторная авторизация), CalDAV на `httpx` + stdlib XML, ручной ICS
> (UTC/all-day, TZID-карта 11 зон + MSK, RRULE, VALARM, складки), 8
> инструментов `cal_*`, CLI `prokop calendar
> list|events|today|week|create|update|delete`, `doctor` чек «календарь»;
> навыки `docs/skills/mail/SKILL.md` и `docs/skills/calendar/SKILL.md`;
> opt-in авторитетен, порядок `web → ocr → mail → calendar → subagents`,
> `delegate` последний, `build_toolbelt(Config())` не изменился;
> `allow_write: false` по умолчанию, удаление события — `confirm=true`,
> секреты только в JSON/env и не логируются; **MAX:** при `allow_all: true`
> включать `allow_write: true` нельзя без `allowed`/`allowed_chats`. Вне
> 0.22.0: почта без OAuth/XOAUTH2, IDLE/push, черновиков, правил, CLI
> `mail move`/`mail attachments` нет; календарь только `provider: yandex`,
> без Я.Диска/материалов, `cal_from_agenda`/`cal_import_ics`, MKCALENDAR,
> `ATTENDEE`/приглашений, воркера напоминаний, развёртывания RRULE-серий,
> произвольных TZ; повторяющиеся показываются мастером. **4898 passed,
> 3 skipped** (собрано 4901; +592 к 0.21.0).

> **Примечание (2026-12-18, релиз 0.23.0):** **MAX документы → OCR,
> встроенный провайдер GigaChat и хардненинг** сделаны
> (`prokop-max-docs-ocr`): `MediaIngest` обрабатывает `DOCUMENT`
> (PDF/DOC/DOCX/PPT/PPTX и изображения) → `[Текст из файла: …]` с
> заглушками для выключенного OCR/неподдерживаемого формата/сбоя/загрузки;
> `GatewayRuntime` для `PHOTO`/`DOCUMENT` (запасной `[Пользователь прислал
> файл]`); `MaxAdapter._attachment_filename` для офисных типов; OCR:
> `\btable\b` по границе слова, повтор `rich_layout_recognition` →
> `text_recognition`, усечение `pages`, `--max-chars` 200..200000; профиль
> провайдера `gigachat` (`gigachat-proxy`, `127.0.0.1:8787`,
> `GIGACHAT_PROXY_KEY`, `supports_vision`) в builtin; CalDAV origin-check
> абсолютных `href`, IMAP запрет `\`. Вне 0.23.0: несколько вложений —
> только первое; DOC/PPT по возможностям DeepSeek OCR API; голос MAX —
> `unsupported`; `gigachat` требует прокси; почта/календарь без
> OAuth/IDLE и новых CLI-команд. **4961 passed, 3 skipped** (собрано 4964;
> +63 к 0.22.0).

> **Примечание (2026-12-18, релиз 0.24.0):** **надёжность по независимому
> аудиту** сделана (`prokop-audit-0240`): безопасный `mail move`
> (`UID MOVE`/`UIDPLUS`, без папочного `EXPUNGE`), `calendar update_event`
> сохраняет поля исходного ICS, `find_event` — REPORT UID с фактическим
> href; cron: `JobStoreError`/`.bak` без перезаписи при ошибке чтения,
> claim/outbox/`interrupted`, отказ native prompt-only и неподдерживаемых
> целей, `cron add --target`; `TaskJournal.read` ловит `OSError`;
> `tzdata>=2024.1` + warning зоны; CI `smoke` + `[dev,docs]`, hygiene только
> production; Dockerfile multi-stage test/runtime. Вне 0.24.0: at-least-once
> cron, outbox без TTL/лимита попыток, legacy prompt-задания, живые
> IMAP/CalDAV и Docker build. **5019 passed, 3 skipped** (собрано
> 5022; +58 к 0.23.0).

> **Примечание (2026-12-18, релиз 0.25.0):** **модуль размышления —
> сквозной `reasoning_effort`** (`prokop-reasoning-0250`): уровни
> `low|medium|high` и `ConfigError` на прочее в `model`/`auxiliary`/
> `router.models`; `run_turn_once` → `AgentTurn` → `TransportConfig` → тело
> запроса; приоритет `router.models` над глобальным значением; суб-агенты
> pass-through; `auxiliary.vision.reasoning_effort` → payload зрения;
> контракт `ProviderProfile` (`supports_reasoning`/поле/значения) и fail-safe
> warning для неподдерживающих провайдеров (Anthropic/ollama/плагины без
> флага поле не получают); reasoning не в journal/API, trace full маскирует,
> metadata вырезает, redacted усекает. Вне 0.25.0: уровни только
> low|medium|high, провайдерские форматы Anthropic thinking, UI/стриминг
> reasoning, live-оценка качества/стоимости. **5053 passed,
> 3 skipped** (собрано 5056; +34 к 0.24.0).

> **0.26.0 — надёжность cron (`prokop-cron-0260`).** Параллельные тики учитывают срок владения запуском; результат просроченного исполнителя не перезаписывает новый статус. Outbox хранит расписание повторов и завершает их при исчерпании попыток или срока. **5091 passed, 3 skipped** (собрано 5094; +38 к 0.25.0).
>
> **0.27.0 — календарь без потери данных (`prokop-calendar-0270`).** `CalendarService.update` передаёт в `update_event` только явно запрошенные поля, поэтому правка заголовка или времени сохраняет исходные `VALARM` и неизменённые ICS-свойства; явный `reminders` заменяет будильники простыми `DISPLAY`. **5094 passed, 3 skipped** (собрано 5097; +3 к 0.26.0).

> **0.28.0 — журнал безопасности (`prokop-audit-0280`).** Маскировка при записи и просмотре, обработка ошибок сериализации и чтение последних записей блоками.

> **0.29.0 — сохранность результата cron (`prokop-cron-0290`).** Outbox пишется до фиксации завершения задания, аварийная остановка восстанавливает состояние из outbox (`recovered`) и доставляет результат без повторного исполнения. **5107 passed, 3 skipped** (собрано 5110; +7 к 0.28.0).

> **0.30.0 — изоляция профилей (`prokop-profile-isolation-0300`).** Имя профиля валидируется как безопасный сегмент каталога, политика путей жёстко запрещает чужой профиль, инструменты чтения не видят чужие файлы, сессии/память/гейты/cron/шлюз разделены по профилям. **5135 passed, 3 skipped** (собрано 5138; +28 к 0.29.0).

> **0.31.0 — аудит и резервные копии (`prokop-audit-backup-0310`).** Ротация `security.jsonl` по размеру под блокировкой, чтение хвоста по архивам, счётчик пропусков `security.dropped.json` и предупреждение в `security audit`; `prokop backup create|verify|restore` — ZIP с манифестом SHA-256, согласованный снимок SQLite, защита от zip-slip и восстановление только в новый пустой каталог. **5154 passed, 3 skipped** (собрано 5157; +19 к 0.30.0). Патч 0.31.1: каталог/спецфайл на месте `security.jsonl` — ошибка записи под `FileLock` до ротации (счётчик пропусков растёт), регрессионный тест с `max_bytes=1`.

> **0.32.0 — минимальные привилегии сервисов (`prokop-least-privilege-0320`).** Шаблоны systemd `deploy/systemd/*.service`: шлюз от `prokop`, прокси от `prokop-proxy`, `ProtectSystem=strict`, `ProtectHome=yes`, `NoNewPrivileges=yes`, пустой `CapabilityBoundingSet`, `UMask=0077`, единственный `ReadWritePaths`, секреты вне доступа сервисных пользователей. Стенд LXC 103 переведён и перепроверен после перезапуска. **5157 passed, 3 skipped** (собрано 5160; +22 к 0.30.0).

### Следующие проверки для корпоративного внедрения

| Приоритет | Риск | Приёмка |
|---|---|---|
| ~~1~~ | ~~Потеря результата cron при остановке между завершением задания и записью outbox~~ — закрыто в 0.29.0 | Аварийная остановка после записи outbox, ошибка сохранения реестра и ошибка записи outbox воспроизводятся тестами, включая остановку отдельного процесса через `os._exit` |
| ~~2~~ | ~~Доступ между профилями~~ — закрыто в 0.30.0 | Два профиля в одном `PROKOP_HOME`: `../escape` отклоняется, политика и инструменты чтения не видят чужой профиль, CLI и шлюз показывают только свои сессии, память, гейты, cron и состояние |
| ~~3~~ | ~~Пропуски в аудите и рост диска~~ — закрыто в 0.31.0 | Ротация `security.jsonl` с лимитами, `dropped.count`/`last_error` в `security.dropped.json` и CLI, предупреждение в логе; `backup create|verify|restore` с манифестом SHA-256 и проверкой восстановления |
| ~~4~~ | ~~Избыточные права процесса на стенде~~ — закрыто в 0.32.0 | `prokop-gateway` работает от системного пользователя `prokop`, `gigachat-proxy` — от `prokop-proxy`; код/venv только чтение, запись только в `/var/lib/prokop/home` и `/opt/gigachat-proxy/logs`, env/секреты недоступны сервисным пользователям; приёмка и приёмочный скрипт пакета пройдены после перезапуска |

**Критерий выхода из вехи:** тесты + запись в `CHANGELOG.md` + OpenSpec change в `archive/` +
зелёный CI на 3 ОС.

---

## B. Концепция (проверка мультиагентности)

| Фаза | Что проверяем | Как | Вывод |
|---|---|---|---|
| **B0. Изоляция сессий** | две параллельные сессии не смешивают состояние | 2 профиля (`PROKOP_PROFILE=s1,s2`), разные `sessions.db`, память не течёт | годность профилей как единицы изоляции |
| **B1. Слоты 3** | сколько параллельных задач держит ПК | 3 слота, свип из 13 доменов, метрики: пик, время, стоимость, ошибки | потолок параллельности |
| **B2. Профильные субагенты** | агент со своим субагентом (роли, глубина, лимиты) | 1 сессия + 2 субагента, замер контекста и качества | глубина 2 достаточна или нет |
| **B3. Рои** | свип/панель/конвейер на реальных объектах | 13 доменов, 38 паспортов проектов, юр-сроки | какой архетип окупается |
| **B4. Гейты** | человек в контуре не ломает прогон | пауза на сутки, ответ, продолжение | пригодность для документов/платежей |
| **B5. Эксперименты** | сравнение промптов/моделей/профилей | варианты × повторы на замороженном входе | что внедряем в профили |

**Правило фазы:** сначала спека (`experiments\<фаза>\spec.yaml`), потом прогон, потом отчёт
с таблицей метрик и вердиктом. Без отчёта фаза не считается пройденной.

---

## Синхронизация дорожек

```
B0 ─► A.M1 (что именно изолировать)        B1 ─► A.M1 (лимит слотов)
B2 ─► A.M3 (глубина и роли в графе)        B4 ─► A.M2 (какие гейты нужны)
B5 ─► профили/промпты (не код движка)      A.M4 ─► B3 (реальные рои на движке)
```

Находки дорожки B попадают в `BACKLOG.md` (раздел «Из концепции»), оттуда — в задачи и в
`openspec/changes/`. Находки дорожки A сразу доступны B как новые возможности.

---

## Риски дорожной карты

| Риск | Мера |
|---|---|
| Дорожка B съедает время A | B идёт на реальных задачах (домены, сроки), а не на синтетике |
| Патчи A ломают профили | тесты изоляции профилей в `src/tests` + прогон B0 после каждого релиза |
| Две правды про движок (репо и локальная копия) | одна рабочая копия (эта папка), старая — архив |
| Расхождение с upstream при force-push | перед работой `git fetch` + сверка `origin/main`; свои ветки — только от свежего `main` |
