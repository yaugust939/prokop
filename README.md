# prokop — универсальное ядро агента

[![tests](https://github.com/yaugust939/prokop/actions/workflows/tests.yml/badge.svg)](https://github.com/yaugust939/prokop/actions/workflows/tests.yml)
[![license](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

![prokop — универсальное ядро агента](docs/assets/prokop.png)

**prokop** — ядро универсального агента: цикл хода, инструменты, навыки, память,
хранилище сессий, слой модельных провайдеров и обвес (планировщик, субагенты,
терминальные бэкенды, гейтвей). Реализовано по поведенческой спецификации
(OpenSpec) — интерфейс и контракты зафиксированы в [`openspec/`](openspec).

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
- `store` — хранилище сессий (SQLite + FTS5) и полнотекстовый поиск;
- `providers` — слой модельных провайдеров (профили, реестр, смена модели без правки кода);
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
  параллельных ходов, кэш агентов, подготовка ответа);
- `tasks` — Task Engine (0.15.0, **opt-in**): очередь задач профиля
  (`<профиль>/tasks/`), 9 статусов и жёсткая таблица переходов, зависимости
  `needs` (DAG), один ход на задачу (`executor: turn`), lease/recover, CLI
  `tasks`.

## Установка

Требуется Python 3.11+.

```bash
git clone https://github.com/yaugust939/prokop.git
cd prokop
pip install -e src
```

Зависимости: `httpx`, `PyYAML` (плюс `pytest` для тестов).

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
prokop cron list|add|tick            # планировщик
prokop mcp list|tools|call           # внешние MCP-серверы
prokop checkpoints list|create|restore|prune   # снимки состояния и откат
prokop security show|check|audit     # политики безопасности и журнал решений
prokop memory list|search|forget     # постоянная память профиля
prokop graph validate|run|resume|show   # граф шагов: проверка, запуск, продолжение
prokop tasks add|list|show|run|resume|pause|cancel|retry|recover   # очередь задач (opt-in)
```

Локальные команды (`doctor`, `config`, `sessions`, `skills`, `providers`,
`trace`, `cron`, `mcp`, `checkpoints`, `security`, `memory`, `tasks add|list|show`)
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
загружается в два шага (`POST /uploads` → загрузка → токен вложения).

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
    max:      {enabled: false}
    vk:       {enabled: false, group_id: 123456789}
```

```bash
export PROKOP_TELEGRAM_TOKEN=...       # токен только из окружения
prokop gateway run                     # опрос до остановки (Ctrl+C — дренаж)
prokop gateway run --once              # один проход опроса и дренаж
prokop gateway status                  # состояние: платформы, курсоры, ожидающие
prokop gateway status --json
```

`status` работает без ключа модели и без сети; `run` возвращает `0` после
дренажа, `1` — ошибка конфигурации (в тексте только имя переменной с токеном),
`2` — ошибка исполнения (в том числе занятая блокировка профиля: второй
процесс на тот же профиль не поднимется).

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

На момент публикации — **3188 passed**, 3 skipped (собрано 3191; на Linux/macOS — 2 skipped).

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

## Лицензия

[MIT](LICENSE).
