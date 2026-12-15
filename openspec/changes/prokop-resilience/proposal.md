# Change: prokop-resilience

## Why

Ход агента упирается в ограничения устойчивости: нет фолбэка провайдеров (429/5xx на единственном `deepseek-v4-flash` останавливает ход), нет пула ключей (один лимит блокирует всё), нет структурированной трассы (журнал есть только у слоя безопасности) и нет точек расширения хода.

Аудит кода перед 0.14.0 (`main` `fb3f6c3`, **2563 passed, 3 skipped**) уточнил факты, на которых строится объём:

- Ретраи живут только в `loop/errors.py`: `retry_transient` (база 0.5 с, потолок 30 с, `max_attempts = 3`); `backoff_delay` **уже с джиттером**, но без `Retry-After`, а классификация — по подстроке. Транспорт сам не ретраит и бросает неструктурированный `RuntimeError("429: …")`.
- `transport/http_transport.py` уже разбирает `prompt_tokens`/`completion_tokens` в `ModelResponse`; при отсутствии `usage` сейчас подставляет `0`, в 0.14 недоступные значения должны быть `null`.
- `store.record_usage`/`get_usage` **уже вызываются** из CLI (`_record_turn_usage` в `cli/commands.py`), таблица `session_model_usage` существует. Схему этой таблицы в 0.14 **не меняем**.
- Результаты инструментов кладутся в историю сразу в ходе (`loop/turn.py`), поэтому риск двойного исполнения есть только при смене провайдера посреди хода и при отбрасывании недочитанного ответа.
- `profile.env_vars` — уже список имён переменных окружения (берётся первый непустой). Секции `providers` в `Config` **нет** — она вводится в 0.14 вместе с `trace` и `hooks`.
- В транспорте **нет стриминга токенов**: `StreamCallbacks` в `loop/streaming.py` — колбэки слоя цикла, а HTTP-транспорт получает ответ целиком. Поэтому `stream_reset` вынесен за рамки 0.14 (сужается спека `transport`/`agent-loop`).
- Трасса делается **opt-in**: `trace.enabled: false` по умолчанию (при включении `capture: redacted`); без секции каталог `traces/` не создаётся.
- Совместимость `turn --json`: аддитивные поля `usage.retries`, `usage.provider_switches`, `usage.trace_path` присутствуют всегда (`0`, `0`, `null` без новых секций). «Прежнее поведение» = байт-идентичные запросы к модели и отсутствие побочных эффектов, плюс старые поля `usage` не меняются.

## What Changes

- **Классификация ошибок провайдера.** `providers/errors.py`: `ProviderError` с категориями `rate_limit|auth|transient|network|invalid|context`, разбор статуса и исключений `httpx`, `Retry-After` (секунды и HTTP-date), `key_id` как `sha256[:8]`, редакция секретов.
- **Единый владелец ретраев.** `ResilientTransport` с политикой экспоненциального бэкоффа с jitter и учётом `Retry-After`; `retry_transient` в `_call_model` отключается, чтобы попытки не перемножались. Транспорт выполняет ровно одну попытку на вызов.
- **Пул ключей.** Расширение `profile.env_vars`: секция `providers.<имя>.keys` (ссылки `env:ИМЯ`, без `env:` — имя переменной), `env_vars`, `key_strategy: fill_first|round_robin`; ротация при 429, пометка нерабочим при 401/403; значения ключей не попадают в логи, трассу, health и ошибки.
- **Фолбэк-цепочка и здоровье.** `providers.fallback`: `chain[{provider, model}]`, `triggers` (по умолчанию `rate_limit, transient, network, auth`, запрещены `invalid`/`context`), `cooldown_s`, `max_cooldown_s`, `max_wait_s`; залипание в пределах хода; `state/health.json` с атомарной записью; `providers health`.
- **Трасса хода (JSONL, opt-in).** `trace.enabled: false` по умолчанию; при включении `capture: redacted`, режимы `metadata|redacted|full`, редакция секретов на записи, усечение с sha256, ретеншн `retention_days=30`, `max_mb=500`, `max_value_bytes=2048`. Без секции `trace` каталог `traces/` не создаётся.
- **Сводка использования в `prokop turn --json`.** Блок `usage` дополняется `retries`, `provider_switches`, `trace_path` (всегда присутствуют, по умолчанию `0`/`0`/`null`); прежние поля `usage` не меняются; `store.record_usage` уже вызывается, схема `session_model_usage` не меняется.
- **Hooks (минимум).** `on_turn_end`, `on_tool_result`, `on_session_end`; наблюдатели, асинхронная очередь (`queue_size=1000`), таймаут (`timeout_s=30`), слив (`drain_timeout_s=10`), изоляция ошибок. Ключи `command`/`exec`/`plugins` не исполняются, запоминаются как `unsupported` для предупреждения `doctor`.
- **CLI.** `prokop trace show|export`, `prokop providers health`, расширенный `doctor` (цепочка, ссылки на ключи, каталог трасс, предупреждения о `providers.fallback` при включённом роутере и о неподдерживаемых hooks; `--live` с предупреждением о расходе токенов).
- **Совместимость с роутером.** При `router.enabled: true` без явных `--provider/--model` переключением владеет `RoutedTransport`, `providers.fallback` игнорируется (doctor предупреждает); с явными флагами роутер обходится и применяется `providers.fallback`.
- **Тестовая оснастка.** `FaultInjectingTransport`, `ReplayTransport` (для трасс с `capture: full`), мини-сервер chat-completions на stdlib для интеграционных тестов без сети.

## Capabilities

### New Capabilities

- `provider-resilience`: классификация ошибок, конфигурация и умолчания resilience, ретраи, фолбэк-цепочка, пул ключей, здоровье провайдеров, однократное исполнение инструментов, совместимость с роутером.
- `turn-trace`: opt-in трасса хода, схема событий, редакция, усечение, ретеншн, CLI, сводка использования.
- `lifecycle-hooks`: реестр и доставка событий жизненного цикла хода и сессии, конфигурация hooks.
- `transport`: граница транспорта — структурированная ошибка вызова модели, одна попытка на вызов, разбор `Retry-After` и токенов (стриминг и `stream_reset` — вне 0.14).
- `store`: учёт использования модели в существующей схеме `session_model_usage`, немедленная запись результатов инструментов и ссылка из трассы на сохранённое сообщение.

### Modified Capabilities

- `agent-loop`: владение ретраями передаётся транспорту; цикл не повторяет вызовы; финализация публикует события жизненного цикла и передаёт итоги трассировщику (если трасса включена). `stream_reset` в 0.14 не вводится.
- `providers`: профиль описывает ключи списком имён (уже так) и расширяется пулом через `providers.<имя>.keys`/`key_strategy`; автоматический фолбэк посреди хода не пересобирает системный промпт; приоритет роутера и `providers.fallback` описан явно.
- `cli`: `turn --json` получает аддитивные поля `usage`; `providers health`; локальные `trace show|export`; расширенный `doctor`.

## Impact

- **Код:** новые модули `providers/errors.py`, `providers/config.py`, `providers/keypool.py`, `providers/health.py`, `providers/resilient.py`, `trace/*` (включая `trace/config.py`), `hooks/*` (включая `hooks/config.py`); небольшие правки `config.py` (сырые секции `providers`/`trace`/`hooks`), `paths.py` (`traces/`, `state/health.json`), `transport/http_transport.py` (`ProviderError`, null-токены), `loop/turn.py` (отключение дублирующего `retry_transient`, `exec_id`, сводка), `cli/*` (`turn --json`, `doctor`, `providers health`, `trace show|export`).
- **Конфиг профиля:** новые секции `providers` (`retry`, `<имя>.keys|env_vars|key_strategy`, `fallback`), `trace`, `hooks`. Все по умолчанию безопасны: без секций поведение прежнее (байт-идентичные запросы к модели, побочных эффектов нет).
- **Данные:** каталог `~/.prokop/<профиль>/traces/` создаётся только при `trace.enabled: true`; файл `state/health.json` пишется best-effort атомарно; схема `session_model_usage` не меняется.
- **Зависимости:** новых нет (stdlib, `httpx`, `PyYAML`).
- **Бенчмарк:** адаптер `prokop` в `prokop-bench-v2` читает `usage.retries`, `usage.provider_switches`, `usage.trace_path`; chaos-сценарии добавляются как следующий шаг.
- **Документы:** `README.md` (настройка фолбэка, пула ключей, трассы и hooks), `docs/PARITY.md` (гэпы «Fallback-провайдеры», «Credential pools», «Плагины и hooks»), `CHANGELOG.md`.

## Non-Goals

- Стриминг токенов в транспорте и событие `stream_reset`: в 0.14 транспорт получает ответ целиком; поведение при повторном стриме проектируется вместе с потоковым транспортом и потребителями (TUI/гейтвей) отдельным change.
- Роутинг по стоимости, скорости или возможностям модели (отдельный change, гэп `provider-routing`).
- Изменение схемы `session_model_usage` и сохранение `provider`/`key_id` в БД: в 0.14 они живут в трассе и `state/health.json`.
- Продолжение хода после аварийного завершения процесса (восстановление из журнала).
- Экспорт трасс во внешние системы (OpenTelemetry и т.п.); поля трассы проектируются так, чтобы такой экспорт был возможен позже.
- Hooks-команды из конфигурации (`command`/`exec`) и загрузка сторонних плагинов (`plugins`): небезопасно без модели доверия; ключи принимаются только для предупреждения `doctor`.
- Изменение поведения инструментов и политик безопасности.
