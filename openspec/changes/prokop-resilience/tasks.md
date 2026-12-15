# Tasks: prokop-resilience (0.14.0)

Соответствие бэклогу `BACKLOG_ASSISTANT.md`: пункты R1.1–R1.6 отмечены в скобках.
Факты аудита: `main` `fb3f6c3` — **2563 passed, 3 skipped**; `backoff_delay` уже с
джиттером; `store.record_usage` уже вызывается; секции `providers` в конфиге нет
(вводится); стриминга токенов в транспорте нет → `stream_reset` вне 0.14; схема
`session_model_usage` не меняется.

## T00 — Синхронизировать change с 0.14 (S) — выполнено

- [x] T00.1 Зафиксировать в proposal/design факты аудита: 2563 passed / 3 skipped, `backoff_delay` с джиттером, `record_usage` уже вызывается, секции `providers` нет, стриминга в транспорте нет, схема `session_model_usage` не меняется
- [x] T00.2 Зафиксировать решения владельца: трасса opt-in (`trace.enabled: false`, при включении `capture: redacted`); аддитивные поля `usage.retries`/`usage.provider_switches`/`usage.trace_path` всегда присутствуют (`0/0/null`); приоритет роутера и `providers.fallback`
- [x] T00.3 Сузить спеки `transport` и `agent-loop`: убрать `stream_reset`/повторы стрима из 0.14, описать non-goals
- [x] T00.4 Переписать `specs/providers`, `specs/store`, `specs/cli`, `specs/turn-trace`, `specs/lifecycle-hooks`, `specs/provider-resilience` под 0.14 и решения владельца
- [x] T00.5 Свести задачи T01–T13, критерии приёмки и non-goals; `openspec validate prokop-resilience --strict` и `--all --strict` — 27 passed, 0 failed

## T01 — `providers/errors.py` + тесты (S) — выполнено

- [x] T01.1 `ProviderError(category, status, retry_after, provider, key_id, message)`, категории `rate_limit|auth|transient|network|invalid|context`, `retryable`
- [x] T01.2 `classify_status` по HTTP-статусу (429/401/403/408/5xx/400/413 с контекстом/прочие 4xx) и `classify_exception` по типу исключения `httpx`
- [x] T01.3 `parse_retry_after` (секунды, строка, HTTP-date, mapping заголовков), `key_id_of = sha256[:8]`, `scrub_secret`
- [x] T01.4 `str`/`repr` ошибки не содержат значений ключей; тесты без сети (`test_provider_errors.py`)

## T02 — Пул ключей (M)

- [ ] T02.1 `providers/keypool.py`: пул поверх `profile.env_vars` и `providers.<имя>.keys` (ссылки `env:ИМЯ`), стратегии `fill_first`/`round_robin`
- [ ] T02.2 429: ключ на кулдаун (по `Retry-After` или экспоненциально от 30 с), немедленный следующий ключ без смены провайдера
- [ ] T02.3 401/403: ключ помечается нерабочим до перезапуска/`doctor`, событие в трассу и health
- [ ] T02.4 Совместимость: одиночный `*_API_KEY` и `src/.env` — пул из одного ключа; `key_id` вместо значений; тесты без сети

## T03 — Здоровье провайдеров (M)

- [ ] T03.1 `providers/health.py`: состояние провайдеров/ключей в памяти (кулдауны с удвоением до `max_cooldown_s`, нерабочие ключи, пробный запрос)
- [ ] T03.2 Best-effort атомарная запись `state/health.json` (без создания `state/` без нужды); чтение из другого процесса
- [ ] T03.3 Повреждённый/недоступный файл не прерывает ход (ошибка в лог, состояние в памяти)
- [ ] T03.4 Тесты: кулдаун и удвоение, пробный запрос, отсутствие значений ключей в файле

## T04 — Конфиг и пути (M) — выполнено

- [x] T04.1 `config.py`: сырые секции `providers`/`trace`/`hooks` в `Config`, `_parse_*` (не-dict → `ConfigError`), `from_dict`/`to_dict`; `Config.from_dict({})` не падает, `to_dict()` содержит пустые секции
- [x] T04.2 `providers/config.py`: строгий `ProvidersConfig` (`retry`, настройки провайдера `keys/env_vars/key_strategy`, `fallback{chain,triggers,cooldown_s,max_cooldown_s,max_wait_s}`), дефолты 0.13.0, `env:`-ссылки, запрет `invalid`/`context` в триггерах, неизвестные ключи → `ConfigError`
- [x] T04.3 `trace/config.py`: `TraceConfig` (`enabled=false`, `capture=redacted`, `retention_days=30`, `max_mb=500`, `max_value_bytes=2048`), строгий разбор
- [x] T04.4 `hooks/config.py`: `HooksConfig` (`queue_size=1000`, `timeout_s=30`, `drain_timeout_s=10`); `command`/`exec`/`plugins` не исполняются, запоминаются в `unsupported`, словарь отклоняется; неизвестные ключи → `ConfigError`
- [x] T04.5 `paths.py`: `TRACES_DIR`, `STATE_DIR`, `HEALTH_FILENAME`, `resolve_traces_path`/`resolve_state_path`/`resolve_health_path` по профилю (без создания каталогов)
- [x] T04.6 Тесты `test_resilience_config.py`: дефолты, строгий разбор, round-trip YAML, пути по профилю различаются

## T05 — `ResilientTransport` и ретраи (M)

- [ ] T05.1 `providers/resilient.py`: декоратор над `ModelTransport`, политика `max_attempts`, полный jitter `random(0, min(cap, base*2^n))`, `Retry-After` с потолком `retry_after_cap_s`
- [ ] T05.2 Учёт задержек в бюджете настенных часов хода; `max_wait_s` на фолбэк внутри хода
- [ ] T05.3 Ротация ключей и фолбэк по `triggers`; залипание запасного провайдера до конца хода; возврат к первичному в следующем ходе
- [ ] T05.4 Понятная финальная ошибка исчерпания цепочки: статус `failed`, категория, сессия освобождена, секреты вырезаны
- [ ] T05.5 Фабрика транспорта по конфигу: без секций возвращает прежний транспорт (байт-идентичные запросы, без побочных эффектов)
- [ ] T05.6 Тесты: число HTTP-запросов ≤ `max_attempts` (без перемножения), задержки/`Retry-After`, сценарии фолбэка без сети

## T06 — Трасса хода (L)

- [ ] T06.1 `trace/` (кроме `config.py`): схема `v1`, JSONL append-only, сброс после каждого события, общие поля событий, `traces/<session_id>.jsonl`
- [ ] T06.2 Включение только при `trace.enabled: true`; без секции каталог `traces/` не создаётся; `trace_path=null`
- [ ] T06.3 Режимы `metadata|redacted|full`; редакция секретов на записи (`sk-...`, `Bearer`, `*key*/*token*/*secret*/password`, значения env ключей)
- [ ] T06.4 Усечение больших значений по `max_value_bytes` с длиной и sha256 полного; ретеншн по `retention_days` и `max_mb` (активная сессия не затрагивается)
- [ ] T06.5 Ошибка записи не прерывает ход; счётчик `trace_write_errors`; подагенты (`parent_turn_id`, `depth`)
- [ ] T06.6 Тесты: полный ход, все типы событий, `seq` растёт, секреты отсутствуют в любом режиме, диск недоступен, ретеншн

## T07 — Hooks (M)

- [ ] T07.1 `hooks/` (кроме `config.py`): диспетчер, реестр наблюдателей, события `on_tool_result`, `on_turn_end`, `on_session_end`
- [ ] T07.2 Ограниченная очередь (`queue_size`), фоновая доставка, таймаут (`timeout_s`), изоляция исключений, `hook_error` в трассе, `queue_full`
- [ ] T07.3 Неизменяемая нагрузка без секретов (`source`, `depth`, `session_id`, `turn_id`, `parent_turn_id`, статус, usage, `trace_path`); порядок событий одного hook
- [ ] T07.4 Слив очереди в разовых запусках (`drain_timeout_s`), `hook_error: drain_timeout`; без наблюдателей фоновых задач нет
- [ ] T07.5 Тесты: зависший hook не задерживает ход, исключение не ломает ход и других наблюдателей, очередь переполняется без блокировки

## T08 — Транспорт (M)

- [ ] T08.1 `transport/http_transport.py`: при сбое поднимать `ProviderError` (категория, статус, `retry_after`, провайдер, `key_id`) через `classify_status`/`parse_retry_after`, вместо `RuntimeError`
- [ ] T08.2 Ровно одна попытка на вызов модели; повтор — только в `ResilientTransport`
- [ ] T08.3 Статистика: `prompt_tokens`/`completion_tokens` в `ModelResponse`; при отсутствии `usage` — `null` (`None`), а не `0`; совместимость существующих фикстур
- [ ] T08.4 Тесты без сети: 429 с `Retry-After`, 5xx, сетевая ошибка `httpx`, отсутствие повторов в транспорте, `null`-токены

## T09 — Цикл хода и хранилище (M)

- [ ] T09.1 Отключить дублирующий `retry_transient` в `_call_model`; цикл получает результат/структурированную ошибку от транспорта
- [ ] T09.2 Счётчики результата хода: `iterations`, `tool_calls`, `tokens_in/out` (nullable), `retries`, `provider_switches`, `wall_s`, `trace_path`
- [ ] T09.3 Однократное исполнение инструментов: `exec_id` и множество выполненных в ходе; недочитанный/неразобранный ответ отбрасывается целиком, инструменты не запускаются
- [ ] T09.4 Результат инструмента пишется в историю (и ссылка/позиция в store) до следующего вызова модели; `store.record_usage` сохраняется без изменения схемы `session_model_usage`
- [ ] T09.5 Тесты: инструмент выполняется один раз при смене провайдера и ошибке ответа; число запросов соответствует `max_attempts`; байт-идентичные запросы без новых секций

## T10 — CLI (M)

- [ ] T10.1 `turn --json`: `usage.retries`, `usage.provider_switches`, `usage.trace_path` присутствуют всегда (`0/0/null` без новых секций); старые поля и старые поля `usage` не меняются
- [ ] T10.2 `prokop providers health`: кулдауны и нерабочие ключи по `key_id`, без значений ключей, без сети
- [ ] T10.3 `prokop trace show|export <session>`: фильтры `--turn`/`--type`, форматы `jsonl|md`, `--json`, код 1 при отсутствии трассы
- [ ] T10.4 `prokop doctor`: цепочка фолбэка, ссылки на ключи, каталог трасс; предупреждение о `providers.fallback` при `router.enabled: true`; предупреждение о `hooks.command/exec/plugins`; `--live` с предупреждением о расходе токенов
- [ ] T10.5 Тесты CLI: обратная совместимость `--json`, локальные команды без ключа/сети, doctor без сети без `--live`

## T11 — Проводка и совместимость с роутером (M)

- [ ] T11.1 Фабрика транспорта в CLI/чате/TUI/гейтвее/cron/субагентах: `ResilientTransport` только при непустых секциях `providers`
- [ ] T11.2 Роутер: при `router.enabled: true` без явных `--provider/--model` переключением владеет `RoutedTransport`, `providers.fallback` игнорируется; с явными флагами роутер обходится и `providers.fallback` применяется
- [ ] T11.3 Точки вызова hooks: `on_turn_end` после финализации, `on_tool_result` после инструмента (включая `denied`), `on_session_end` при `/new`, выходе CLI/TUI и вытеснении в гейтвее; слив очереди в разовых запусках
- [ ] T11.4 Трасса подключается в цикл и диспетчер инструментов только при `trace.enabled: true`; `state/health.json` пишется best-effort только при наличии health-состояния
- [ ] T11.5 Тесты: системный промпт и история байт-идентичны до/после переключения; запросы без новых секций не меняются; hooks не влияют на результат и время ответа

## T12 — Тестовая оснастка, chaos-тесты и бенчмарк (M)

- [ ] T12.1 `FaultInjectingTransport` со сценариями 429/5xx/таймаут
- [ ] T12.2 Мини-сервер chat-completions на stdlib без сети/ключей; `ReplayTransport` для трасс с `capture: full` (отказ для `metadata`/`redacted`)
- [ ] T12.3 Chaos: основной провайдер отдаёт 500 → ход завершается на запасном, сессия цела, инструменты выполнены один раз
- [ ] T12.4 Chaos: 429 на первом ключе → ход продолжается на втором ключе без переключения провайдера
- [ ] T12.5 Адаптер `prokop` бенчмарка читает `usage.retries`, `usage.provider_switches`, `usage.trace_path`; режим внедрения сбоев — следующий шаг после `prokop-bench-v2`

## T13 — Документация, приёмка и релиз (S)

- [ ] T13.1 `README.md`: настройка `providers.fallback`, пула ключей (`keys`/`env_vars`/`key_strategy`), opt-in трассы и hooks с примерами
- [ ] T13.2 `docs/PARITY.md`: обновить «Fallback-провайдеры, роутинг», «Credential pools», «Плагины и hooks»; `CHANGELOG.md`
- [ ] T13.3 Полный набор тестов зелёный на Ubuntu/Windows/macOS: не меньше 2563 passed, 0 failed, 3 skipped (плюс новые тесты)
- [ ] T13.4 В трассе завершённого хода (при `trace.enabled: true`) есть все типы событий из схемы, секреты не встречаются (проверка на подставленном ключе); без секции `trace` каталог `traces/` не создан
- [ ] T13.5 `prokop turn --json` содержит блок `usage` с `retries`, `provider_switches`, `trace_path`; старые поля сохранены; без новых секций значения `0/0/null`
- [ ] T13.6 `openspec validate prokop-resilience --strict` и `--all --strict` — 27 passed, 0 failed; после приёмки синхронизировать спеки и заархивировать change; версия 0.14.0
