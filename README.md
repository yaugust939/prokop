# prokop — универсальное ядро агента

[![tests](https://github.com/yaugust939/prokop/actions/workflows/tests.yml/badge.svg)](https://github.com/yaugust939/prokop/actions/workflows/tests.yml)
[![license](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

![prokop — универсальное ядро агента](docs/assets/prokop.png)

**prokop** — ядро универсального агента: цикл хода, инструменты, навыки, память,
хранилище сессий, слой модельных провайдеров и обвес (планировщик, субагенты,
терминальные бэкенды, гейтвей). Реализовано по поведенческой спецификации
(OpenSpec) — интерфейс и контракты зафиксированы в [`openspec/`](openspec).

**Версия:** 0.31.1 — ротация журнала аудита и предупреждение о пропусках записей; резервные копии профиля `prokop backup create|verify|restore` с манифестом SHA-256 и защитой восстановления. Патч 0.31.1: каталог/спецфайл на месте `security.jsonl` — ошибка записи (счётчик пропусков), а не ротация.

> **Паспорт проекта, ветки, дорожная карта и правила работы:** [`ПРОЕКТ.md`](ПРОЕКТ.md).
> Две дорожки параллельно: движок (`docs/ROADMAP.md`, вехи M1–M4) и проверка
> мультиагентной концепции (`experiments/`). Решения — `docs/adr/`.


## Возможности

**Ядро (`prokop`):**
- `loop` — цикл хода агента: пролог → «модель → инструменты → модель» → финализация;
  прерывание/steer/redirect, стриминг, байт-стабильный системный промпт,
  бюджеты итераций и настенных часов, ретраи, аренда сессии;
- `tools` — декларативный реестр инструментов и наборы (toolsets), коэрция
  аргументов, разрешения и блок-листы, прогрессивное раскрытие;
- `skills` — навыки (процедурная память): структура, доступ, самоулучшение,
  куратор жизненного цикла;
- `memory` — постоянная память: контракт провайдеров, менеджер, впрыск контекста;
- **память 3.0 (0.19.0, opt-in)** — журнал сообщений всех источников
  (`TurnJournal` → `state.db`), детерминированные саммари сессий без LLM,
  recall прошлых сессий («что делал 3 дня назад»), память источников
  (`sources.db`: чаты/каналы/участники/заметки), scoped-факты и
  `memory.sessions`/`memory.sources`;
- `store` — хранилище сессий (SQLite + FTS5) и полнотекстовый поиск;
- `providers` — слой модельных провайдеров (профили, реестр, смена модели без правки кода);
  в 0.23.0 — встроенный профиль `gigachat` (алиасы `gigachat-proxy`/`giga`,
  `base_url: http://127.0.0.1:8787/v1`, ключ `GIGACHAT_PROXY_KEY`,
  `supports_vision: true`) — ручной entry-point плагин не нужен;
  в 0.25.0 — контракт reasoning (`supports_reasoning`,
  `reasoning_effort_field`, `reasoning_effort_values`) и сквозная передача
  `model.reasoning_effort`/`auxiliary.vision.reasoning_effort`;
- `transport` — транспорт вызовов модели (режим `chat_completions`);
- `graph` — граф шагов: Python-DSL плана (`step`, `fan_out`, `when`, `wait`,
  `loop`), валидатор с фиксированными кодами, раннер с топологическим порядком
  и fail-closed, durable-пауза на человека и продолжение после рестарта.

**Обвес (`prokop`):**
- `cron` — планировщик отложенных/периодических заданий (разбор расписаний,
  тикер, исполнение «без агента», доставка, переживание перезапуска);
- `subagents` — делегирование: инструмент `delegate` (по умолчанию выключен),
  изоляция ребёнка, роли лист/оркестратор, глубина 1..5, бюджеты ребёнка и дерева
  в исполнении, сессионная доставка сводки, read-only наследование памяти;
- `backends` — терминальные бэкенды: локальный (спавн на команду, снимок
  окружения, обрезка вывода), контейнерный Docker (**opt-in**, уровни
  `restricted`/`workspace`/`privileged`, одноразовый контейнер на команду) и
  удалённый SSH (**opt-in**, системный клиент `ssh`, `remote_workdir` с
  POSIX-цитированием, `doctor` без сети);
- `gateway` — ядро гейтвея и абстракция платформ обмена сообщениями (ключ
  сессии, нормализованное событие, контракт адаптера, авторизация, защита от
  параллельных ходов, кэш агентов, подготовка ответа); в 0.18.0 — MAX-группы,
  чаты и каналы (`allowed_chats`, per-platform `require_mention`, встроенные
  команды `/start`/`/help`/`/id`, ответ в `chat_id` с `reply_to`), тулсет
  `chat` с инструментом `send_file` и шаблон навыка `max-community`; в 0.18.1 —
  `format: "markdown"` в `send_text` (нативная разметка MAX); в 0.20.0 —
  входящие фото MAX (`fetch_attachment`, `MediaIngest`) и зрение через
  OpenAI-совместимый `auxiliary.vision`; без него — честная заглушка; в
  0.21.0 — **OCR через DeepSeek OCR API** (`ocr`, opt-in, `enabled: false` по
  умолчанию): `prokop ocr`, инструмент `ocr_recognize` (тулсет `ocr`),
  входящие фото MAX → `[Текст на изображении: …]` с fallback на vision;
  в 0.23.0 — входящие **документы MAX** (PDF/DOCX/PPTX и изображения) → OCR →
  `[Текст из файла: …]`, без OCR/для неподдерживаемых форматов — честные
  заглушки; повтор `rich_layout_recognition` → `text_recognition` при
  пустом/коротком тексте;
- `tasks` — Task Engine (0.15.0, **opt-in**): очередь задач профиля
  (`<профиль>/tasks/`), 9 статусов и жёсткая таблица переходов, зависимости
  `needs` (DAG), один ход на задачу (`executor: turn`), lease/recover, CLI
  `tasks`;
- `web` — веб-поиск и чтение страниц (0.16.0, **opt-in**): набор `web`
  (`web_search`, `web_fetch`), провайдеры `ddg` (по умолчанию)/`searxng`/
  `mojeek`/`brave`/`serpapi`, SSRF + pinned IP, кэш в памяти и лимит вызовов
  на ход (K); в 0.17.0 — явный браузерный провайдер `browser` (Bing/Chromium
  через Playwright, extra `browser`) и JS-рендер `web_fetch` по режиму
  `web.fetch_render: off|fallback|always`;
- `documents` — документы из Markdown (0.16.0, набор `documents`): парсер,
  нумерация и оглавление, шаблоны `report`/`spec`/`guide` (RU/EN), рендер
  HTML/PDF/DOCX (extra `docs`), инструмент `document_create` и CLI
  `prokop docs`;
- `mail` — почта (0.22.0, **opt-in** `mail.enabled: false`): stdlib IMAP/SMTP,
  `mail.json`-совместимые креды, 9 инструментов `mail_*`, CLI `prokop mail`,
  `allow_write: false` по умолчанию, чтение не ставит `\Seen`; в 0.24.0 —
  безопасный перенос (`UID MOVE`/`UIDPLUS` + `UID EXPUNGE`, без папочного
  `EXPUNGE`);
- `calendar` — Яндекс.Календарь (0.22.0, **opt-in** `calendar.enabled: false`):
  CalDAV (httpx + stdlib XML), OAuth refresh `yandex_calendar.json`, ручной
  ICS, 8 инструментов `cal_*`, CLI `prokop calendar`, `allow_write: false` и
  `confirm=true` на удаление; в 0.24.0 — обновление патчит исходный ICS
  (сохраняет `ATTENDEE`/`EXDATE`/`RECURRENCE-ID`/`X-*`), поиск по фактическому
  href через REPORT UID.

## Установка

Требуется Python 3.11+.

```bash
git clone https://github.com/yaugust939/prokop.git
cd prokop
pip install -e src
```

Зависимости: `httpx`, `PyYAML` (плюс `pytest` для тестов).
Для экспорта PDF/DOCX — optional extra `docs` (ReportLab, python-docx):

```bash
pip install -e "src[docs]"
```

Для браузерного провайдера поиска `browser` и JS-рендера `web_fetch` —
optional extra `browser` (Playwright) и однократная установка Chromium
(из кода браузер не скачивается; импорт Playwright ленивый):

```bash
pip install -e "src[browser]"
playwright install chromium
```

## Контейнер (чистая установка)

Проверить установку с нуля и получить готовый образ:

```bash
docker build -t prokop:clean .      # ставит пакет из рабочего дерева, гоняет тесты
docker run --rm prokop:clean        # сообщает установленную версию
```

Сборка сама прогоняет весь набор тестов — если установка битая, билд падает.

## Платформы

Ядро платформенно-нейтрально: раскладка состояния одинакова на Windows,
macOS и Linux (``~/.prokop/<профиль>``, переопределяется ``PROKOP_HOME``).
Ни один модуль ядра не ветвится по ОС ради путей и не хранит личных
абсолютных путей. Отличия окружения собраны в
[`docs/PLATFORM_NOTES.md`](docs/PLATFORM_NOTES.md); CI гоняет тесты на
ubuntu / windows / macos.

## Командная строка

После установки доступна команда `prokop` — ядро самодостаточно, без opencode:

```bash
prokop doctor                        # проверить окружение (профиль, конфиг, ключ, бинари)
prokop config show                   # действующая конфигурация профиля
prokop turn "Сколько будет 17*23?"   # один ход агента
prokop chat                          # интерактивный цикл ходов
prokop tui                           # терминальный интерфейс (extra tui)
prokop sessions list|show|search     # сессии профиля
prokop skills list                   # навыки
prokop providers list                # провайдеры моделей
prokop providers health              # кулдауны и нерабочие ключи (без сети)
prokop trace show|export <сессия>    # просмотр и экспорт трассы хода (opt-in)
prokop cron list|add [--target T]|tick   # планировщик (цель: локально | opencode[:проект])
prokop mcp list|tools|call           # внешние MCP-серверы
prokop checkpoints list|create|restore|prune   # снимки состояния и откат
prokop security show|check|audit     # политики безопасности и журнал решений
prokop memory list|search|forget     # постоянная память профиля
prokop memory sources list|show|note # память источников (0.19.0, opt-in)
prokop sessions summary <id> | recall <запрос> | prune --days N  # память 3.0
prokop graph validate|run|resume|show   # граф шагов: проверка, запуск, продолжение
prokop tasks add|list|show|run|resume|pause|cancel|retry|recover   # очередь задач (opt-in)
prokop docs build --input file.md --out report.pdf --format pdf --title "Отчёт"
prokop docs templates [--json]       # шаблоны документов: report/spec/guide
prokop ocr photo.webp [--layout] [--json]   # OCR текста/таблиц (0.21.0, opt-in)
prokop mail accounts|folders|list|search|read|flag|send   # почта (0.22.0, opt-in)
prokop calendar list|events|today|week|create|update|delete # Яндекс.Календарь (0.22.0, opt-in)
```

Локальные команды (`doctor`, `config`, `sessions`, `skills`, `providers`,
`trace`, `cron`, `mcp`, `checkpoints`, `security`, `memory`, `tasks add|list|show`,
`docs build|templates`)
работают без ключа модели и без сети. Флаг `--json` даёт машиночитаемый вывод, коды возврата
пригодны для скриптов: `0` — успех, `1` — ошибка пользователя/конфигурации,
`2` — ошибка исполнения.

## Отказоустойчивость провайдеров (0.14.0)

Без новых секций конфигурации поведение прежнее: запросы к модели
байт-идентичны, `traces/` не создаётся, `state/health.json` не пишется.
Секции включаются явно:

```yaml
# ~/.prokop/<профиль>/config.yaml
providers:
  retry:
    max_attempts: 3          # попыток на вызов (владелец ретраев — ResilientTransport)
    base_s: 1.0              # экспоненциальный бэкофф с полным jitter
    cap_s: 30.0
    retry_after_cap_s: 60.0  # учитывать Retry-After не дольше этого потолка
  deepseek:
    keys: [env:DEEPSEEK_API_KEY_2, DEEPSEEK_API_KEY_3]  # только имена переменных
    key_strategy: fill_first                            # fill_first | round_robin
  fallback:
    chain:
      - {provider: deepseek-alt, model: deepseek-v4-flash}
      - {provider: backup, model: some-model}
    triggers: [rate_limit, transient, network, auth]    # invalid/context запрещены
    cooldown_s: 60
    max_cooldown_s: 600
    max_wait_s: 120
  trace:
    enabled: true            # opt-in; по умолчанию false
    capture: redacted        # metadata | redacted | full
    retention_days: 30
    max_mb: 500
    max_value_bytes: 2048
  hooks:
    queue_size: 1000         # асинхронная очередь наблюдателей
    timeout_s: 30
    drain_timeout_s: 10
```

- **Пул ключей:** `profile.env_vars` и `providers.<имя>.keys` задают
  переменные окружения (ссылки `env:ИМЯ` или имя переменной); значения ключей
  в конфиге запрещены (`ConfigError`), в логах/трассе/`health` — только
  `key_id` (первых 8 символов sha256). На 429 ключ уходит на кулдаун и берётся
  следующий без ожидания; 401/403 помечает ключ нерабочим до перезапуска.
- **Фолбэк-цепочка:** после исчерпания попыток и ключей по триггеру
  переключается на следующую пару `provider/model`; внутри хода запасной
  провайдер залипает, новый ход снова начинается с первичного (если тот не на
  кулдауне). Системный промпт и история не меняются.
- **Роутер:** при `router.enabled: true` без явных `--provider/--model`
  переключением владеет `RoutedTransport`, а `providers.fallback` игнорируется
  (`doctor` предупреждает); с явными флагами роутер обходится и применяется
  `providers.fallback`.
- **Трасса хода (opt-in):** JSONL-события `turn_start`, `model_call`, `retry`,
  `provider_switch`, `tool_call`, `compression`, `hook_error`, `turn_end` в
  `~/.prokop/<профиль>/traces/<session_id>.jsonl`; секреты редактируются на
  записи во всех режимах, `redacted` — умолчание при включении.
- **Hooks:** `on_tool_result`, `on_turn_end`, `on_session_end` —
  наблюдатели из кода; `command`/`exec`/`plugins` в конфиге не исполняются и
  предупреждаются в `doctor`.

```bash
prokop providers health --json       # без сети и ключа, только key_id
prokop trace show <сессия> --type tool_call --turn <id> --json
prokop trace export <сессия> --format md      # или jsonl
prokop doctor                        # без сети: цепочка, ссылки ключей, трасса, hooks
prokop doctor --live                 # пробный запрос к провайдерам (расходует токены)
```

`prokop turn --json` всегда содержит в `usage` поля `retries`,
`provider_switches` и `trace_path` (`0`, `0`, `null`, если новые секции не
заданы). Ошибки провайдера классифицируются (`rate_limit`, `auth`,
`transient`, `network`, `invalid`, `context`), инструменты не исполняются
повторно при повторах/переключении. Ограничения: hooks-команды и плагины не
загружаются, стриминг токенов в транспорте и `stream_reset` вне 0.14,
`session_model_usage` схема не меняется.

## Task Engine (0.15.0, opt-in)

Собственная очередь задач профиля — отдельный пакет `prokop.tasks` и каталог
`~/.prokop/<профиль>/tasks/` (`tasks.json`, `tasks.lock`, `prompts/<id>.txt`,
`journal/<id>.jsonl`, `results/<id>.txt`). Реестр `orchestrator/tasks.json` и его
очередь не участвуют; схема `state.db` v2 не меняется.

```yaml
# ~/.prokop/<профиль>/config.yaml
tasks:
  enabled: false            # исполнение (run/resume) требует true; add/list/show — всегда
  max_parallel: 1           # 1..3
  max_attempts: 1           # 1..10
  max_wall_s: 1800          # > 0
  review: false
  max_tasks: 1000
  retention_days: 30
  stale_after_s: 3600
```

- **Модель.** 9 статусов: `created`, `planned`, `running`, `waiting`, `review`,
  `completed`, `failed`, `cancelled`, `paused`; терминальные — `completed`,
  `failed`, `cancelled`; жёсткая таблица переходов и условные правила (готовые
  `needs`, retry при `attempts < max_attempts`, `recover` зависшей `running`);
  зависимости `needs` — DAG; в записи только `prompt_hash = sha256[:16]`.
- **Исполнитель.** В 0.15.0 — только `turn` (один существующий ход агента,
  системный промпт байт-стабилен; штатный runner вызывает `_turn_async`/
  `run_turn_resume` с `source="task"` и `Budgets`); lease (`pid`, `lease_until`,
  `stale_after_s`), идемпотентность (повторный `run` при живой аренде второй ход
  не запускает), лимит `max_parallel`, `max_wall_s` (задачи или секции),
  `deadline`, `budget`, `review`, пауза на гейте (`waiting` + `resume`).
- **Коды возврата CLI:** `0` — успех (в т.ч. `run --next` при пустой очереди или
  лимите: `{"ran": false, "reason": "empty|limit"}`); `1` — ошибка пользователя/
  конфигурации (включая `run`/`resume` при `enabled: false`); `2` — исполнение
  задачи завершилось ошибкой (`failed`, в т.ч. `deadline_exceeded`); `3` — задача
  ждёт человека (гейт `waiting` с `gate_id`/`turn_id`/`session_id`, `review`) или
  занята активной арендой (`reason="busy"`). `doctor` показывает чек `задачи`
  (секцию `tasks` и реестр; битый реестр — предупреждение, код `0`).

```bash
prokop tasks add "Собрать отчёт" --needs base --title "Отчёт" --max-cost 1.5 --json
prokop tasks list --status planned
prokop tasks show <id> --json
prokop tasks run <id>          # только при tasks.enabled: true; или run --next
prokop tasks resume <id>       # waiting → running после гейта (--deny/--note)
prokop tasks accept <id>       # review → completed (+ продвижение зависимых)
prokop tasks reject <id> --reason "не то"
prokop tasks pause|cancel|retry|recover <id>
prokop tasks prune --days 30
```

Ограничения: один ход на задачу (`executor` только `turn`), без демона и
фонового расписания, без слияния с `cron` и `orchestrator`, без исполнителей
`graph`/`subagent`/shell, без MCP-инструментов задач для агента и TUI,
`acceptance` — метаданные без машинной проверки, без новых зависимостей;
секреты в журнале и выводе маскируются `***`.

## Веб-поиск и чтение страниц (0.16.0, набор `web`, opt-in; 0.17.0 — браузерный провайдер и JS-рендер)

Веб выключен по умолчанию: `web.enabled: false` авторитетен — без явного
включения набор `web` не попадает в схемы (даже при `toolsets.enabled: [all]`),
а прямой вызов инструмента возвращает ошибку без сети. Инструменты набора:
`web_search(query, limit=5)` → `[{title, url, snippet, published_at}]` и
`web_fetch(url, max_chars=4000)` → `{title, text, url, truncated}`; ошибки —
JSON `{"error": "..."}` без исключений наружу.

```yaml
# ~/.prokop/<профиль>/config.yaml
web:
  enabled: true              # opt-in; false — набор вычитается из схем
  provider: ddg              # ddg (по умолчанию, без ключа) | searxng | mojeek | brave | serpapi | browser
  base_url: null             # обязателен для searxng (http/https, без user:pass)
  api_key_env: null          # имя переменной окружения; обязательно для brave/serpapi
  timeout_s: 10.0            # 1..30
  max_results: 5             # 1..10
  max_fetch_chars: 4000      # 200..20000
  max_fetch_bytes: 2000000   # 1024..10000000
  max_calls_per_turn: 8      # 1..50, вызовов на ход (кэш-хиты тоже считаются)
  cache_ttl_s: 300           # 0..3600; 0 — кэш выключен
  cache_max_entries: 128     # 1..1000 (глобально ≤512 записей в памяти)
  browser:                   # провайдер browser (Playwright/Chromium, extra browser)
    engine: bing             # только bing
    search_url: null         # http/https шаблон с одним {query}; null → Bing
    headless: true
    timeout_s: 20.0          # 1..60
  fetch_render: off          # off | fallback | always — JS-рендер web_fetch
```

- **Провайдеры.** `ddg` — HTML-выдача `html.duckduckgo.com/html/?q=...`
  (редиректы `/l/?uddg=...` раскрываются); `mojeek` — HTML; `searxng` —
  `{base_url}/search?q=...&format=json`; `brave`/`serpapi` — JSON API только
  при явном `provider` и ключе в `os.environ[api_key_env]` (в конфиге только
  имя переменной; ключ `api_key` отвергается). Ключ не попадает в ошибки,
  логи и результат; в выдачу попадают только `http/https` URL.
- **Браузерный провайдер `browser` (0.17.0, opt-in, extra `browser`).**
  Явный `provider: browser` — один браузер Playwright/Chromium и один контекст
  на вызов (локаль `ru-RU`, viewport 1366×768, закрытие в `finally`; пула
  контекстов и `web.fallback` нет). Движок только `bing`:
  `https://www.bing.com/search?q={query}` или свой http/https `browser.search_url`
  ровно с одним `{query}`. Выдача разбирается из `li.b_algo` (первый `h2 a` +
  первый `p`), редиректы `bing.com/ck/a?...&u=a1<base64url>` раскрываются,
  в результаты попадают только `http/https` URL. Playwright импортируется
  лениво; без extra `browser` — ошибка «для браузерного провайдера нужен
  playwright: установите extra browser (pip install 'prokop[browser]') и
  playwright install chromium» (Chromium из кода не скачивается). Таймаут —
  `browser.timeout_s` → «таймаут браузера (Xs)»; ошибки Playwright
  маскируются («браузер: не удалось открыть страницу» / «браузер: ошибка
  рендера») без query и тела страницы.
- **JS-рендер `web_fetch` (`fetch_render`, 0.17.0).** `off` (по умолчанию) —
  поведение 0.16.0 (только `fetch_http`); `fallback` — сначала `fetch_http`,
  рендер браузером только если HTTP-ответ успешен и очищенного текста меньше
  200 символов (ошибки HTTP-пути: SSRF, HTTP 4xx/5xx, таймаут,
  неподдерживаемый content-type — пробрасываются без фолбэка); `always` —
  сразу браузер без HTTP-вызова. Результат — `{url, title, text, truncated}`
  (итоговый URL после редиректов, очистка HTML, обрезка до `max_chars`).
- **SSRF и pinned IP.** Только `http`/`https`, запрет `user:pass@`, порт
  1..65535; хост резолвится один раз на хоп, **все** адреса должны быть
  публичными (блокируются `127/8`, `10/8`, `172.16/12`, `192.168/16`,
  `169.254/16`, `100.64/10`, `::1`, `fc00::/7`, `fe80::/10`, `2001:db8::/32`
  и др., IPv4-mapped IPv6 — как IPv4). `fetch_http` идёт на закреплённый
  проверенный IP с заголовком `Host` исходного хоста и SNI для HTTPS,
  редиректы ручные (≤3) с повторной проверкой на каждом хопе,
  `follow_redirects=False`, `trust_env=False`, whitelist content-type
  (`text/html`, `text/xhtml`, `application/xhtml+xml`, `text/plain`).
  Браузерный путь проверяется так же: стартовый URL и финальный `page.url` —
  `BrowserGuard` (`validate_url` + `check_public_host`), route-хендлер
  `page.route("**/*", ...)` абортирует навигацию/субресурсы на приватные
  адреса и схемы `file:`/`javascript:` (блокировка — `WebBlockedError`),
  `image`/`media`/`font` не загружаются. Остаточный DNS-TOCTOU внутри
  Chromium (браузер резолвит хост сам) снимается только изоляцией — отдельный
  контур.
- **Кэш, K и область хода.** Кэш только в памяти процесса: ключ включает
  владельца (`session_id` или `turn_id`), провайдера/`base_url` (для `browser` —
  `browser.search_url` или Bing-шаблон), нормализованный запрос и эффективный
  лимит (или URL и `max_chars`); TTL `cache_ttl_s`, размер ≤
  `cache_max_entries` и глобально ≤512; TTL=0 выключает. Область хода
  (`tools/scope.py`) привязывается в `AgentTurn.run`/`resume` и сбрасывается в
  `finally`; лимит K учитывает и кэш-хиты, ошибка — «лимит вызовов
  веб-инструментов на ход исчерпан (K=...)» без сети; новый ход начинает
  счётчик с нуля.
- **Ошибки и приватность.** Таймаут — «таймаут чтения (Xs)» / «таймаут
  браузера (Xs)», HTTP ≥400 — «HTTP <code> для <host>», пустая выдача —
  «поиск не дал результатов: <provider>», нет переменной окружения ключа —
  «не задана переменная окружения <ENV> для провайдера <provider>». Логи
  пишут только провайдера, число результатов, host, символы, `truncated`,
  `cached`, `ms` — без текста запроса, содержимого и ключей.
- **`doctor`.** Чек `веб` (без сети): выключен / провайдер и лимиты; для
  `brave`/`serpapi` проверяет переменную окружения; если задействован браузер
  (`provider: browser` или `fetch_render != off`) — наличие пакета
  `playwright` (`find_spec`, без импорта и браузера): есть → `; браузер:
  playwright` (и `; JS-рендер: <режим>`), нет → предупреждение с `pip install
  'prokop[browser]'` и `playwright install chromium`.
- **Ограничения.** Капчи и anti-bot-защита не обходятся, селекторы выдачи
  Bing хрупкие (провайдер конфигурируем: `browser.search_url`); Chromium
  занимает 200–500 МБ памяти, один браузер на вызов (без пула и фонового
  процесса); нет авто-fallback `web.fallback` и движков кроме Bing;
  `playwright install` из кода не запускается; авторизация и соцсети — нет;
  история поиска на диск не пишется; платные API — только явно; флага
  `allow_private` нет. JS-рендер и браузерный провайдер есть только как
  opt-in extra `browser`; пула контекстов нет.

## Документы (0.16.0, набор `documents`, CLI `docs`)

Конвейер Markdown → шаблон → HTML/PDF/DOCX. Тяжёлые библиотеки (ReportLab,
python-docx) вынесены в optional extra `docs` и импортируются лениво; без них
работает HTML, а PDF/DOCX возвращают понятную ошибку с подсказкой
`pip install 'prokop[docs]'`.

```yaml
# ~/.prokop/<профиль>/config.yaml
documents:
  font_path: null            # TTF с кириллицей для PDF; null — автопоиск
```

- **Markdown-подмножество.** Заголовки `#`/`##`/`###` (1–3), абзацы,
  маркированные (`-`, `*`, `+`) и нумерованные (`1.`, `1)`) списки,
  pipe-таблицы с обязательной строкой-разделителем `|---|`, блоки кода в
  тройных обратных кавычках, инлайн `**bold**`, `*italic*`, `` `code` ``.
  Пустой документ и битая таблица (несовпадение колонок) — `DocumentError` с
  понятным сообщением.
- **Нумерация и оглавление.** `1`, `1.1`, `1.1.1`; пропуск уровня
  нормализуется вверх; якоря `sec-1`, `sec-1-1`; в HTML — `<nav class="toc">`
  со ссылками, в PDF — `TableOfContents` с реальными номерами страниц, в DOCX —
  поле `TOC \o "1-3" \h \z \u` (обновите в Word по F9).
- **Шаблоны.** `report` («Отчёт»), `spec` («ТЗ»), `guide` («Инструкция»);
  подписи титула/оглавления RU/EN (`lang: ru|en`), CSS A4 с полями, шрифтами,
  цветами, титульным листом, оглавлением, таблицами и кодом.
- **Титул и экспорт.** Название, автор, дата (пустая — сегодня `YYYY-MM-DD`),
  версия. HTML5 с инлайн-CSS, `<section class="title-page">`, полным
  экранированием текста и **без номеров страниц**. PDF — встраиваемый TTF
  (`/FontFile2`), A4, колонтитул «Стр. N из M» (двухпроходно), таблицы,
  списки, код; шрифт ищется: `documents.font_path` → Windows DejaVu (+Bold) →
  arial → Linux DejaVu → Liberation → macOS Arial. DOCX — `Heading 1..3` с
  явными номерами, `List Bullet`/`List Number`, `Table Grid`, код
  `Courier New`, колонтитул `PAGE`/`NUMPAGES`, свойства title/author, Calibri.
- **Инструмент `document_create`** (набор `documents`, включается через
  `toolsets.enabled` — например `[core, documents]`): аргументы `markdown`,
  `out_path`, `format` (`html|pdf|docx`), `title` (1..200), опции `template`
  (`report|spec|guide`, по умолчанию `report`), `author`, `date`, `version`,
  `lang` (`ru|en`); путь — внутри `PROKOP_WORKSPACE` (выход запрещён),
  ответ — `{"ok": true, "path", "format", "template", "sections", "pages",
  "bytes"}` или `{"error": "..."}`.
- **CLI.**

```bash
prokop docs build --input note.md --out report.pdf --format pdf \
    --template report --title "Отчёт" --author "Автор" --date 2026-12-15 \
    --version 1.0 --lang ru --json
prokop docs templates --json          # 3 шаблона: report, spec, guide
```

  `--title` по умолчанию — stem входного файла; коды `0` успех, `1` — ошибка
  использования/формата/пути/конфигурации/`DocumentError`; сеть не
  используется; путь вывода не ограничен workspace, но политика путей
  профиля (`get_policy().check_path(..., mode="write")`) действует.
  `doctor` показывает чеки `веб` и `документы` (шаблоны, библиотеки extra
  `docs`, найденный шрифт; предупреждения с подсказками).
- **Ограничения.** В HTML нет номеров страниц; DOCX-оглавление нужно обновить
  в Word; нет диаграмм/ЭЦП/совместного редактирования, конвертации
  DOCX→PDF/LibreOffice; WeasyPrint/Jinja2/trafilatura/bs4/markdown не
  используются; шаблон навыка — `docs/skills/documents/SKILL.md`.

## Внешние MCP-серверы

Ядро — MCP-**клиент**: инструменты любого внешнего MCP-сервера попадают в
реестр ядра под именами `mcp__<сервер>__<инструмент>` и вызываются моделью
тем же диспетчером, что и встроенные. Серверы описываются в профиле и по
умолчанию выключены:

```yaml
# ~/.prokop/<профиль>/config.yaml
mcp:
  servers:
    files:
      command: ["python", "-m", "my_mcp_server"]   # список аргументов
      enabled: true
      timeout: 30
```

```bash
prokop mcp list                      # настроенные серверы
prokop mcp tools files               # инструменты сервера
prokop mcp call files read --args '{"path": "."}'
```

MCP SDK не требуется: клиент реализован на стандартной библиотеке
(JSON-RPC 2.0 поверх stdio).

## Память

Постоянная память профиля, переживающая перезапуск, — провайдер `file`:

```yaml
# ~/.prokop/<профиль>/config.yaml
memory:
  provider: file
  options:
    max_records: 2000      # предел записей (старые уплотняются)
    prefetch_limit: 5      # сколько записей подгружать в контекст
```

Агент получает инструменты `memory_save`, `memory_search`, `memory_forget`;
перед ходом релевантные записи подгружаются в контекст по совпадению слов.
Хранилище — `~/.prokop/<профиль>/memory/memory.jsonl` (в профиле, не в
проекте). Наблюдение: `prokop memory list|search|forget`. Неизвестное имя
провайдера даёт предупреждение и оставляет встроенную память.

### Память 3.0 (0.19.0, opt-in)

В 0.19.0 добавлена память 3.0 — **выключена по умолчанию**
(`memory.sessions.enabled: false`, `memory.sources.enabled: false`): без новых
ключей поведение 0.18.1 байт-в-байт, а набор инструментов памяти прежний
(`memory_save`, `memory_search`, `memory_forget`). Включается конфигом:

```yaml
# ~/.prokop/<профиль>/config.yaml
memory:
  sessions:
    enabled: true            # журнал сообщений, саммари сессий, recall
    journal: true
    summaries: true
    summary_max_chars: 1200
    recall_limit: 5
    recall_budget_chars: 800
    tool_summary_chars: 600
    message_max_chars: 20000
    max_messages_per_session: 5000
    retention_days: 0        # 0 — без автоочистки
  sources:
    enabled: true            # память чатов/каналов (gateway)
    inject: true             # карточка источника в группы/каналы
    inject_dm: false         # карточка в ЛС
    prompt_budget_chars: 600
    max_participants_in_prompt: 10
    max_sources: 500
    max_participants: 2000
    chat_info: true          # один chat_info на новый источник
    retention_days: 0
```

Что умеет:

- **журнал сообщений всех источников** (`TurnJournal`): роли
  `user`/`assistant`/`tool`, метаданные source/channel/chat_type/chat_id/
  thread_id/author в `message_meta` (`state.db`, аддитивные таблицы; схема v2
  не поднята, `messages` не менялась), редакция секретов/ПДн, лимиты,
  best-effort запись; `delegate` → tool-сводка с `source="subagent"`;
- **саммари сессий без LLM** (`memory/session_summary.py`): разделы
  `Сессия`/`Источник`/`Период`/`Тема`/`Участники`/`Что сделано`/`Открытые
  вопросы`/`Факты`, детерминированно; `session_summaries` + FTS/триграммы;
- **recall** (`memory/recall.py`): окно времени RU/EN/ISO («3 дня назад»,
  «вчера», «на прошлой неделе»), FTS, scope `ALL`/`LOCAL`/`source_key`, блок
  «Из прошлых сессий:» в `<memory-context>` (промпт байт-стабилен);
- **память источников** (`memory/sources.py` → `sources.db`): источники,
  участники (`role="unknown"`), события (`bot_added`/`bot_removed` MAX,
  `my_chat_member` Telegram), заметки; текст сообщений не хранится; `chat_info`
  один раз на источник (5 с, кулдаун 24 ч); инструменты `source_note(key,
  value)` и `source_read(query?, limit?)` только при `sources.enabled` и
  только в gateway-чате;
- **scope/приватность**: `memory_records.source`, `allowed_sources` (группа
  видит свои и глобальные факты, CLI/TUI — только локальные), изоляция
  групп/каналов/ЛС/CLI, редакция секретов и ПДн.

Команды:

```bash
prokop sessions summary <session_id> [--refresh]
prokop sessions recall "что делал 3 дня назад" [--limit 5] [--json]
prokop sessions prune --days 30
prokop memory sources list [--platform max]
prokop memory sources show <source_key|chat_id> [--platform]
prokop memory sources note <source_key|chat_id> <key> <value>
prokop memory forget --source <source_key|chat_id> [--platform]
prokop memory forget --all [--purge]   # --all: W2-семантика removed={jsonl,index,messages},
                                       # messages.content не удаляется; --purge удаляет журнал
prokop memory search <запрос> --json   # + journal, journal_count, summaries
prokop doctor                          # read-only чек «память 3.0»
```

Границы 0.19.0: без LLM-саммаризации/embeddings/rerank/семантического поиска,
без web-UI/TUI-экранов, без межпрофильного обмена, без отдельных сессий
субагентов, без медиа-источников/голоса; ходы `graph` через `GraphRunner`
журнал не пишут (его ведут CLI turn/chat, TUI, gateway и `tasks`). Подробнее —
`docs/GUIDE.md`, раздел «Память 3.0».

## Адаптеры платформ

Реализованы три адаптера поверх HTTP-API платформ (`httpx`, без новых
зависимостей): **Telegram** (`gateway/telegram.py`), **MAX** (`gateway/max.py`)
и **VK** (`gateway/vk.py`, Bots Long Poll API). Для всех трёх есть общий
контракт опроса (`PollingAdapter`: `platform`, `cursor`, `get_updates`,
`normalize`), политика адресации и рантайм — их можно поднять как процесс
`prokop gateway run` (см. «Гейтвей в рантайме»).

Общее: подключение с проверкой токена, отправка с разбиением по лимиту
платформы, индикатор набора, информация о чате, отправка файлов, длинный опрос
и нормализация входящих в событие гейтвея; ошибки платформы отображаются в
категории контракта (`auth`, `rate_limit`, `transient`, `network`, `invalid`).

```python
from prokop.gateway import Gateway, MaxAdapter, SenderGate

adapter = MaxAdapter(token="<access_token>")
await adapter.connect()                            # GET /me
updates = await adapter.get_updates(timeout=25)    # указатель marker — внутри
event = adapter.normalize(updates[0])              # → InboundEvent
if event is not None:
    # Квоты и лимиты в ядро не входят: они подключаются швом `hooks`
    # (см. docs/GUIDE.md). Без хуков гейтвей просто отвечает.
    gateway = Gateway(run_turn, authorizer=SenderGate(allow_all=True))
    result = await gateway.handle(event)
    await adapter.send_text(event.source.chat_id, result.text or "")
```

Особенности MAX, учтённые в адаптере: база `platform-api2.max.ru`, авторизация
заголовком `Authorization`; указатель длинного опроса `marker`; идентификатор
сообщения — строка; адресация получателя `chat_id` (чат/канал) или `user:<id>`
(диалог); действие «набор текста» доступно только в групповых чатах; медиа
загружается в два шага (`POST /uploads` → multipart-загрузка с boundary от
`httpx` без ручного `Content-Type` → токен вложения `fileId`/`token` или
`photos.photoIds`); имя файла обрезается до 200 символов; отправка вложения
повторяется при `attachment.not.ready` / `errors.process.attachment.file.not.processed`
(задержки 5/15/45/90 с). В 0.18.0 (MAX-группы/каналы): `bot_started` →
`/start` в ЛС, `bot_added`/`bot_removed` только в лог, `message_edited` и
self-loop игнорируются, события несут `message_id`, callback адресован боту
(`is_callback`, ответ без ссылки); ответ в группу/канал уходит в `chat_id`
с цитированием исходного сообщения в первой части.

## Гейтвей в рантайме

`prokop gateway run` поднимает долгоживущий процесс: опрос включённых
платформ, дедупликация событий, адресация (в группе — только по упоминанию или
ответу), ход агента и доставка ответа. Включение — явное, токены берутся из
окружения; в конфигурации только имена переменных.

```yaml
# ~/.prokop/<профиль>/config.yaml
gateway:
  enabled: true
  require_mention: true          # в группе отвечать только по упоминанию/ответу
  turn_mode: interrupt           # interrupt | queue — что делать при втором сообщении
  max_concurrent_turns: 4
  drain_seconds: 30
  poll_timeout: 25
  allow_all: true                # или allowed: ["<user_id>", ...] по платформам
  platforms:
    telegram: {enabled: true, allowed: ["123456789"]}
    max:
      enabled: true
      allowed: ["123456789"]         # user_id владельца/операторов
      allowed_chats: ["-100123456"]  # белый список чатов/каналов (чат вне списка запрещён даже при allow_all)
      require_mention: true          # переопределяет глобальное require_mention (null — наследовать)
    vk:       {enabled: false, group_id: 123456789}
toolsets:
  enabled: [core, chat]          # chat — инструмент send_file (отправка файла в текущий чат)
```

```bash
export PROKOP_TELEGRAM_TOKEN=...       # токен только из окружения
prokop gateway run                     # опрос до остановки (Ctrl+C — дренаж)
prokop gateway run --once              # один проход опроса и дренаж
prokop gateway status                  # состояние: платформы, allowed_chats, упоминание, тулсеты, курсоры
prokop gateway status --json
```

`status` работает без ключа модели и без сети; `run` возвращает `0` после
дренажа, `1` — ошибка конфигурации (в тексте только имя переменной с токеном),
`2` — ошибка исполнения (в том числе занятая блокировка профиля: второй
процесс на тот же профиль не поднимется).

### MAX: группы, каналы, команды и файлы (0.18.0)

- **Адресация.** В ЛС сообщение адресовано всегда. В группе и канале при
  `require_mention: true` бот отвечает на `@username`, команду `/cmd@username`
  и ответ на своё сообщение; пустой текст без вложений не адресуется.
  `require_mention: false` (глобально или у платформы) снимает требование
  упоминания.
- **Доступ.** `allowed` — `user_id` отправителей; `allowed_chats` — белый
  список чатов/каналов (непустой список запрещает чат вне списка даже при
  `allow_all`); `allow_all` открывает гейтвей, но не отменяет `allowed_chats`.
- **Команды без модели:** `/start`, `/help`, `/id` (для группы/канала `/id`
  показывает `platform`, `chat_type`, `chat_id`, `user_id` и подсказку про
  `allowed_chats`/`require_mention`); управляющие `/new`, `/reset`, `/stop`
  работают как раньше. В MAX у ЛС `chat_id` ≠ `user_id` — ответы идут по
  `chat_id` события.
- **Каналы.** Бот должен быть администратором канала с правом публикации:
  ответ уходит в `chat_id` канала, не в `user_id` автора.
- **Форматирование (0.18.1).** Текст ответа уходит с `format: "markdown"`,
  и MAX разбирает его на сервере в `body.markup`: жирный, курсив, зачёркнутый,
  подчёркнутый, код и блоки кода (`monospaced`), ссылки, заголовки, цитаты.
  Неизвестные конструкции, таблицы и незакрытая разметка не дают ошибку —
  платформа возвращает 200 и обычный текст (`markup: null`). Разбиение
  длинного ответа сохраняет `format` на всех частях.
- **Файлы.** Инструмент `send_file(path, caption)` в тулсете `chat`
  (`toolsets.enabled: [core, chat]`) отправляет PDF/документы (`document_create`
  или `prokop docs build`) и файлы рабочей области в текущий чат события: путь
  только внутри `PROKOP_WORKSPACE`, секретные имена запрещены, файл ≤ 50 МБ,
  подпись ≤ 1024; вне чата инструмент недоступен. Для MAX загрузка идёт
  `POST /uploads` → multipart с boundary → `POST /messages?chat_id=…` с
  повторной попыткой при `attachment.not.ready`.
- **Навык.** Скопируйте `docs/skills/max-community/SKILL.md` в
  `~/.prokop/<профиль>/skills/max-community/SKILL.md` — `prokop skills list`
  покажет `max-community`.

### MAX: входящие фото и зрение (0.20.0)

- **Фото в чате.** Вложение `image` MAX приходит с временным `payload.url`
  (fallback — `token`); `MaxAdapter.fetch_attachment` скачивает его только с
  хостов MAX/CDN (`platform-api2.max.ru`, `platform-api.max.ru`, `max.ru`,
  `oneme.ru`, `okcdn.ru` и поддомены), `Authorization` уходит только на них,
  лимит — 20 MiB. Для сообщения `PHOTO` рантайм до хода вызывает `MediaIngest`:
  скачивание → описание через `auxiliary.vision` (OpenAI-совместимый
  `image_url` data URL) → текст хода дополняется блоком
  `[Изображение: <описание>]` с сохранением подписи.
- **Конфиг `auxiliary.vision`.** Провайдер `gigachat` (через поднятый на
  `127.0.0.1:8787` прокси `gigachat-proxy`), `openai-compatible` или
  `openrouter`; `api_key_env` — только имя переменной окружения:
  ```yaml
  auxiliary:
    vision:
      provider: gigachat
      model: GigaChat-2-Max
      base_url: http://127.0.0.1:8787/v1
      timeout: 90
      # api_key_env: GIGACHAT_PROXY_KEY
  ```
- **Заглушки и границы.** Без `auxiliary.vision` фото не скачивается, но ход
  не падает: `[Пользователь прислал изображение; просмотр изображений не
  настроен]`; при сбое скачивания/описания —
  `[Пользователь прислал изображение; описание получить не удалось]`. Во
  зрение идут только `PHOTO` (документы/видео/аудио MAX — нет, голос MAX —
  `unsupported`), одно изображение на сообщение, файлы > 20 MiB не
  скачиваются; временный URL MAX может истечь; vision — отдельный вызов
  модели (токены/биллинг). Подробнее — `docs/GUIDE.md`.

### OCR: текст и таблицы с фото и документов (0.21.0, opt-in)

- **Что это.** Распознавание текста и таблиц через DeepSeek OCR API
  (`POST {base_url}/tools/ocr`, ключ из `DEEPSEEK_API_KEY`). Опция
  **выключена по умолчанию** (`ocr.enabled: false`) — без секции `ocr`
  поведение 0.20.0 байт-в-байт. Фото MAX: `PHOTO` → скачивание → OCR →
  `[Текст на изображении: <текст>]` (подпись сохраняется, vision не
  вызывается); при пустом/коротком/сбойном OCR и `fallback_vision: true` —
  прежний `[Изображение: <описание>]`. Подсказка «таблица/table/разметка/
  структура» в подписи включает `rich_layout_recognition`.
- **Конфиг `ocr`:**
  ```yaml
  ocr:
    enabled: true
    provider: deepseek
    api_key_env: DEEPSEEK_API_KEY
    base_url: https://api.deepseek.com/v1
    timeout_s: 180
    max_chars: 12000
    purpose: text_recognition       # или rich_layout_recognition
    fallback_vision: true
    min_text_chars: 20
    max_file_bytes: 104857600
  ```
- **CLI и инструмент.**
  ```bash
  prokop ocr photo.webp --json       # {"ok": true, "purpose", "page_count", "text", "pages", "truncated"}
  prokop ocr doc.pdf --json
  prokop ocr table.png --layout      # rich_layout_recognition
  ```
  Тулсет `ocr` (`toolsets.enabled: [core, ocr]`) даёт инструмент
  `ocr_recognize(path, purpose?, max_chars?)`: путь только внутри рабочей
  области, denylist секретов, лимит размера, ошибки — JSON.
- **Документы MAX (0.23.0).** Сообщение `DOCUMENT` (`file`) в MAX проходит
  тот же `MediaIngest`: вложение скачивается с хостов MAX/CDN (≤ 20 MiB),
  поддерживаемый формат (PDF/DOC/DOCX/PPT/PPTX или изображение) уходит в OCR,
  и ход получает блок `[Текст из файла: <текст>]` (подпись сохраняется).
  Заглушки: без `ocr.enabled` — `[Пользователь прислал файл «файл»;
  распознавание документов не настроено]`, неподдерживаемый формат —
  `...; формат не поддерживается для OCR]`, сбой/пусто —
  `...; текст распознать не удалось]`, сбой скачивания —
  `[Пользователь прислал файл; загрузка не удалась]`. В группе документ без
  упоминания игнорируется. В `rich_layout_recognition` слово `table`
  ищется по границе слова (`portable`/`stable` не переключают режим); если
  разметка дала пустой/короткий текст — один повтор `text_recognition`.
  При усечении по `max_chars` режутся и `pages`; `--max-chars` —
  200..200000.
- **Границы.** Поддерживаются PDF/DOC/PPT/DOCX/PPTX и изображения
  PNG/JPEG/WebP/GIF/BMP/TIFF — по возможностям DeepSeek OCR API (файл
  ≤ 100 MiB, ≤ 1000 страниц, ≤ 180 с, тариф провайдера $0.225/1000
  страниц). **Данные уходят в DeepSeek (вне РФ)** — для РФ-контура
  остаются vision GigaChat и локальные варианты. Один движок (`deepseek`),
  без кэша/дедупликации; несколько вложений — только первое;
  `auxiliary.vision` не менялся. Подробнее — `docs/GUIDE.md`.

### Почта и Яндекс.Календарь (0.22.0, opt-in)

- **Почта (`mail`).** Выключена по умолчанию (`mail.enabled: false`):
  ```yaml
  mail:
    enabled: true
    credentials_path: null        # или secrets/mail.json; env MAIL_CREDS
    allow_write: false            # send/flag/move только при true
    timeout_s: 20.0
  toolsets:
    enabled: [core, mail]
  ```
  Креды — `mail.json` (`default` + `accounts`: `login`, `password`,
  опционально `from_name`, `password_kind`, `imap_host`/`imap_port`,
  `smtp_host`/`smtp_port`, `smtp_starttls`; `<профиль>/secrets/mail.json`,
  `chmod 600`). 9 инструментов `mail_*` (без `"type": [...]` в схемах,
  ошибки — JSON), CLI:
  ```bash
  prokop mail list --unread --limit 10 --json
  prokop mail read 12345 --json
  prokop mail send --to a@b.ru --subject "Отчёт" --text-file note.txt --json
  ```
  Чтение не ставит `\Seen`; вложения только внутри workspace; без
  OAuth/XOAUTH2, IDLE/push, черновиков и правил; CLI `mail move`/
  `mail attachments` нет (только инструменты). Подробнее — `docs/GUIDE.md`.
- **Яндекс.Календарь (`calendar`).** Выключен по умолчанию
  (`calendar.enabled: false`):
  ```yaml
  calendar:
    enabled: true
    provider: yandex
    credentials_path: null        # или secrets/yandex_calendar.json; env YANDEX_CALENDAR_CREDS
    allow_write: false            # create/update/delete только при true
    default_days: 7
  toolsets:
    enabled: [core, calendar]
  ```
  Креды — `yandex_calendar.json` (`refresh_token`, `client_id`,
  `client_secret`, `access_token`, `expires_at`; `home`/`redirect_uri`
  сохраняются, атомарная запись под `FileLock`, `chmod 600`). 8 инструментов
  `cal_*`; CLI:
  ```bash
  prokop calendar list --json
  prokop calendar today --json
  prokop calendar create --calendar "Рабочий" --summary "Созвон" --start "2026-12-17 15:00" --json
  prokop calendar delete <uid> --confirm --json
  ```
  CalDAV на `httpx` + stdlib XML, ручной ICS (UTC/all-day, TZID-карта 11 зон
  + MSK, RRULE, VALARM), 401 → один refresh+повтор. Удаление — только с
  `confirm: true`; повторяющиеся показываются мастером; только
  `provider: yandex`.
- **Безопасность.** Секреты только в файлах кредов/env (в `Config` их нет),
  не логируются; `allow_write: false` по умолчанию; пути/вложения только
  внутри workspace; TLS-проверка не отключается. **MAX-бот:** при
  `gateway.platforms.max.allow_all: true` не включайте `allow_write: true`
  без `allowed`/`allowed_chats` — иначе любой отправитель сможет слать
  письма и создавать события. `doctor` показывает чеки «почта» и
  «календарь». Подробнее — `docs/GUIDE.md`.

### Надёжность 0.24.0 (по независимому аудиту)

- **Почта.** `mail_move` не удаляет чужие письма: `UID MOVE` (RFC 6851) или
  `COPY` + `STORE \Deleted` + `UID EXPUNGE <uid>` (RFC 4315), иначе отказ;
  папочный `EXPUNGE` не используется.
- **Календарь.** `cal_update` меняет только запрошенные свойства исходного
  ICS, сохраняя участников, исключения, recurrence-id, вложения и X-поля;
  поиск события идёт по фактическому `href` через REPORT UID.
- **Планировщик.** Повреждённый/недоступный `jobs.json` не перезаписывается
  (ошибка видна в `cron tick --json` → `store_error`, есть `jobs.json.bak`);
  выполнение и доставка разнесены, результат доставки — в outbox с повтором;
  native prompt-only без `opencode…` отклоняются, legacy не теряют расписание.
- **Журнал задач и TZ.** `TaskJournal.read()` переживает `OSError`; в
  зависимостях `tzdata`, неизвестная зона recall пишет warning и использует
  UTC.
- **CI/Docker.** `smoke` без extra, `test`/`tests-full` с `src[dev,docs]`,
  hygiene только production; Dockerfile — отдельные test/runtime стадии,
  runtime без dev/docs и исходников.

### Reasoning / размышления (0.25.0)

- **Уровни.** `low`, `medium`, `high` (`REASONING_EFFORTS`); `null`/пусто —
  не отправлять. Строгая валидация в `model.reasoning_effort`,
  `auxiliary.<slot>.reasoning_effort` и `router.models.<name>.reasoning_effort`
  (`ConfigError` на иное значение).
- **Приоритет.** При включённом роутере `router.models.<name>.reasoning_effort`
  перекрывает `model.reasoning_effort`; при `null` остаётся глобальное
  значение. `auxiliary.vision.reasoning_effort` уходит в vision-payload.
- **Провайдеры.** `openai-compatible`, `openrouter`, `deepseek`, `gigachat`
  поддерживают OpenAI-совместимое поле; `anthropic-messages`, `ollama` и
  плагины без `supports_reasoning: true` поле не получают (warning в лог,
  запрос без поля). Кастомный профиль может задать `reasoning_effort_field` и
  `reasoning_effort_values`.
- **Наблюдаемость.** Reasoning хранится в истории/`runs`, не попадает в
  `store/journal` и API-сообщения; trace `full` маскирует секреты,
  `metadata` вырезает reasoning, `redacted` усекает с sha256/preview.

## Политики безопасности

Правила задаются в профиле, решения принимаются в одной точке, каждое решение
попадает в журнал:

```yaml
# ~/.prokop/<профиль>/config.yaml
security:
  commands:
    deny:  ["curl *", "npm publish*"]   # запрещено всегда
    allow: ["rm -rf ./build"]           # снимает подтверждение
  paths:
    deny:  ["*/секреты/*"]              # ядро не тронет эти пути
  audit:
    enabled: true
```

```bash
prokop security show                 # действующие правила
prokop security check "rm -rf ./build"   # решение без выполнения
prokop security audit --limit 20     # журнал решений
```

Инструмент `run_command` живёт в наборе `coding` (в `core` его нет) и
исполняет одну команду **без оболочки**: argv-список или строка, разбираемая
`shlex`; shell-метасимволы запрещены, `cwd` — только внутри рабочего корня
(`PROKOP_WORKSPACE` или текущий каталог), деструктивные команды получают
`DENY/ASK`, а решение пишется в аудит с маской секретов.

Приоритет: жёсткий блок-лист → запрет из конфигурации → разрешение из
конфигурации → подтверждение для опасных команд → разрешение. Жёсткий
блок-лист не переопределяется настройками.

**Границы:** это слой **политик**, а не песочница. Он управляет решениями ядра
и инструментов, но не изолирует процессы и файловую систему — разрешённая
команда действует в пределах прав процесса. `security show` печатает это
указание явно.

## Снимки состояния и откат

Перед рискованной работой снимите состояние — вернуться можно в любой момент:

```bash
prokop checkpoints create ./project --label "до правок"
prokop checkpoints list
prokop checkpoints restore 20260922-201500-ab12cd
prokop checkpoints restore <id> --remove-extra   # + удалить лишние файлы
```

Безопасность по умолчанию: содержимое файлов возвращается, удалённые файлы
воссоздаются, а **лишние файлы не удаляются** — только по явному флагу. Перед
откатом автоматически создаётся страховочный снимок, поэтому откат обратим.
Служебные каталоги (`.git`, `node_modules`, `__pycache__`, кэши, артефакты
сборки) в снимок не попадают; потолки по размеру файла и числу снимков
настраиваются секцией `checkpoints` профиля. Агенту доступен инструмент
`checkpoint` (набор `checkpoints`).

## Терминальный интерфейс

```bash
pip install prokop[tui]              # опциональная зависимость
prokop tui                           # редактирование, история, статусная строка
```

Слэш-команды: `/help`, `/status`, `/model`, `/provider`, `/new`, `/sessions`,
`/clear`, `/quit`; строка без `/` уходит модели. Ход пишется в хранилище
сессий профиля — его видно в `prokop sessions list`. Без `prompt_toolkit`
команда не падает, а подсказывает установку extra и линейный режим
`prokop chat`.

## Использование

Минимальный живой ход через модель (нужен ключ провайдера):

```bash
export DEEPSEEK_API_KEY=sk-...      # или положить в src/.env (в git не попадает)
python src/smoke_live.py
```

Программный ход:

```python
import asyncio
from prokop.providers.registry import ProviderRegistry
from prokop.transport.http_transport import ChatCompletionsTransport
from prokop.loop.turn import AgentTurn

async def main():
    reg = ProviderRegistry(); reg.discover()
    transport = ChatCompletionsTransport(reg.get("deepseek"), api_key="sk-...")
    turn = AgentTurn(transport=transport, model="deepseek-chat",
                     provider="deepseek", identity="Полезный ассистент.")
    print((await turn.run("Привет!")).final_response)

asyncio.run(main())
```

## Интеграция с opencode

Ядро подключается к [opencode](https://opencode.ai) как MCP-сервер `prokop` и
даёт инструменты `prokop_agent_turn`, `prokop_agent_schedule_job`,
`prokop_agent_list_jobs`, `prokop_agent_run_ticker`, `prokop_agent_run_command`.
В переключателе агентов opencode доступен агент **prokop** (универсальный
помощник), использующий эти инструменты.

## Тесты

```bash
cd src
python -m pytest tests -q
```

На Windows — **5154 passed**, 3 skipped (собрано 5157).

## Спецификация

- [`openspec/`](openspec) — поведенческие спецификации, по которым написан код.

Эталонный репозиторий в комплект **не входит** и не требуется для сборки.

## Документация

- [`SOUL.md`](SOUL.md) — личность агента (характер, ценности, стиль, границы).
- [`docs/PLATFORM_NOTES.md`](docs/PLATFORM_NOTES.md) — инварианты путей и точки, где платформа различается.
- [`docs/PARITY.md`](docs/PARITY.md) — паритет с аналогами: где не уступаем, где гэпы.
- [`docs/PRODUCT_SPEC.md`](docs/PRODUCT_SPEC.md) — продуктовая спецификация и роадмап.
- [`docs/GUIDE.md`](docs/GUIDE.md) — руководство: установка, быстрый старт, примеры.
- [`docs/FAQ.md`](docs/FAQ.md) — частые вопросы.
- [`docs/MARKETING.md`](docs/MARKETING.md) — позиционирование и ключевые сообщения.

## Автор и правообладатель

- **Автор / правообладатель:** Вишняков Андрей Владимирович (Andrey Vishniakov, `yaugust939`)
- **ИП:** ИНН 781910285960
- **Репозитории:** [GitVerse](https://gitverse.ru/rightdigits/prokop) · [GitHub](https://github.com/yaugust939/prokop)
- Полная атрибуция — в [`NOTICE`](NOTICE) и [`LICENSE`](LICENSE).

## Лицензия

[MIT](LICENSE).
