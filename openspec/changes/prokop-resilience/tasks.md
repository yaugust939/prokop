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

## T02 — Транспорт (M) — выполнено

- [x] T02.1 `transport/http_transport.py`: при статусе ≥400 и сетевых ошибках `httpx` поднимать `ProviderError` через `classify_status`/`classify_exception`/`parse_retry_after`; `Retry-After` пробрасывается в `retry_after`; значения ключа не попадают в `str(exc)`
- [x] T02.2 `transport/base.py` + `http_transport.py`: аддитивное `ModelResponse.usage_present: bool = False`; HTTP ставит `True`, когда в JSON есть `usage`; токены остаются `int`
- [x] T02.3 Одна попытка на вызов модели (никаких ретраев в транспорте); строковые ошибки `RuntimeError("429: ...")` в `loop/errors.py` не ломаются — маппинг `ProviderError` в `ErrorKind` делает T08
- [x] T02.4 Тесты без сети (`test_http_transport_errors.py`): 503 → 1 запрос и `transient/503`, 429 + `Retry-After: 7`, 401/403 `auth`, 400 `invalid`, `usage_present`, секрет не в `str(exc)`

## T03 — Пул ключей (M) — выполнено

- [x] T03.1 `providers/keypool.py`: `KeyPool` поверх `profile.env_vars`, `ProviderSettings.env_vars`/`keys` и явных аргументов; ссылки `env:ИМЯ` нормализуются; значения читаются из переданного `env` (пустой env не падает); стратегии `fill_first`/`round_robin`
- [x] T03.2 `acquire()/next()`, `mark_rate_limited(key_id, retry_after)` (кулдаун до `now+retry_after` с потолком `retry_after_cap_s`, без `Retry-After` — от 30 с с удвоением), `mark_auth_failed` (disable до `reset`), `mark_ok`; если все ключи недоступны — `acquire()` возвращает `None`; инъекция часов `now_fn`
- [x] T03.3 `snapshot()`/`repr`/логи/ошибки содержат только `key_id`, состояние и `cooldown_until`; канареечные значения ключей не встречаются
- [x] T03.4 Тесты без сети (`test_keypool.py`): 429 → следующий ключ без ожидания, `Retry-After` и потолок, 401 → disable, `fill_first` vs `round_robin`, одиночный ключ, пустой env

## T04 — Конфиг и пути (M) — выполнено

- [x] T04.1 `config.py`: сырые секции `providers`/`trace`/`hooks` в `Config`, `_parse_*` (не-dict → `ConfigError`), `from_dict`/`to_dict`; `Config.from_dict({})` не падает, `to_dict()` содержит пустые секции
- [x] T04.2 `providers/config.py`: строгий `ProvidersConfig` (`retry`, настройки провайдера `keys/env_vars/key_strategy`, `fallback{chain,triggers,cooldown_s,max_cooldown_s,max_wait_s}`), дефолты 0.13.0, `env:`-ссылки, запрет `invalid`/`context` в триггерах, неизвестные ключи → `ConfigError`
- [x] T04.3 `trace/config.py`: `TraceConfig` (`enabled=false`, `capture=redacted`, `retention_days=30`, `max_mb=500`, `max_value_bytes=2048`), строгий разбор
- [x] T04.4 `hooks/config.py`: `HooksConfig` (`queue_size=1000`, `timeout_s=30`, `drain_timeout_s=10`); `command`/`exec`/`plugins` не исполняются, запоминаются в `unsupported`, словарь отклоняется; неизвестные ключи → `ConfigError`
- [x] T04.5 `paths.py`: `TRACES_DIR`, `STATE_DIR`, `HEALTH_FILENAME`, `resolve_traces_path`/`resolve_state_path`/`resolve_health_path` по профилю (без создания каталогов)
- [x] T04.6 Тесты `test_resilience_config.py`: дефолты, строгий разбор, round-trip YAML, пути по профилю различаются

## T05 — `ResilientTransport`, здоровье и фабрика (L) — выполнено

- [x] T05.1 `providers/resilient.py`: декоратор над `ModelTransport` (`handles_retries=True`), политика `max_attempts`, полный jitter `random(0, min(cap, base*2^n))`, `Retry-After` с потолком `retry_after_cap_s`, `sleep_fn` инжектируется
- [x] T05.2 `max_wait_s` — общий потолок ожидания на вызов; задержки не превышают бюджет; при превышении — переход по триггерам/ошибка
- [x] T05.3 Ротация ключей через `KeyPool` (429 → кулдаун и следующий ключ без ожидания; 401/403 → disable), фолбэк по `triggers`; `invalid`/`context` не ретраятся и не переключают; залипание запасного провайдера до конца хода, новый экземпляр — снова с первичного; промпт/сообщения backup те же байты
- [x] T05.4 Понятная финальная ошибка исчерпания цепочки: последний `ProviderError` без секретов; `close()` закрывает транспорты; `response.model`/`provider`/`usage_present` от успешного ответа
- [x] T05.5 `providers/health.py`: `ProviderHealth`/`HealthState`, состояние провайдеров/ключей (`state`, `cooldown_until`, `failures`, `last_category`), ключи только по `key_id`; кулдауны с удвоением до `max_cooldown_s`; best-effort атомарная запись `state/health.json` v1 через `replace_file`; битый/отсутствующий файл → warning + пустое состояние; ошибка записи не прерывает ход; `snapshot()` для CLI/doctor
- [x] T05.6 `providers/factory.py`: `build_provider_transport(...)` — первичная цель + `KeyPool` + `ResilientTransport` + цели цепочки; инжектируемая `transport_factory` вызывается как есть и не подменяется; без новых секций — прежние запросы и никаких побочных эффектов (health-файл не создаётся)
- [x] T05.7 Тесты (`test_resilient_transport.py`, `test_health.py`): 503 → ровно `max_attempts` вызовов; 500 → backup и залипание/сброс на новом ходе; 429 key1→key2 без ожидания; `Retry-After` через `sleep_fn`; `invalid`/`context` не переключают; `auth` без ключей → backup/проброс; health валиден/битый/без секретов; точные счётчики `retries`/`provider_switches`

## T06 — Трасса хода и `make_scrubber` (L) — выполнено

- [x] T06.1 `trace/schema.py`: `TRACE_VERSION=1`, типы событий, общие поля, `REQUIRED_FIELDS_BY_TYPE`, `TraceVersionError`/`TraceValidationError`, `validate_event`/`make_event`
- [x] T06.2 `trace/writer.py`: `TraceWriter` append-only JSONL (`ensure_ascii=False`, `\n`), растущий `seq`, flush на запись, файл `<traces_dir>/<session_id>.jsonl` и `turn-<turn_id>.jsonl`, `close()`; ошибка записи не прерывает ход (warning + `trace_write_errors`)
- [x] T06.3 `security/redact.py`: `make_scrubber(secrets)` (значения ключей + `sk-...`/`Bearer`/`Authorization`/`*key*/*token*/*secret*/*password*`); режимы `metadata|redacted|full`, редакция на записи во всех режимах включая `full`
- [x] T06.4 Усечение значений > `max_value_bytes` с `len`/`sha256`/`preview`; `trace/retention.py`: удаление по `retention_days` и `max_mb`, активный файл не трогается; каталог без трассы не создаётся
- [x] T06.5 `trace/reader.py`: чтение событий (`TraceVersionError` при `v != 1`), фильтры по типу/`turn_id`, `export_trace` в `jsonl|md`
- [x] T06.6 Тесты (`test_trace_schema.py`, `test_trace_writer.py`, `test_trace_retention.py`): `seq` растёт, `v=2` → ошибка, канарейка отсутствует во всех режимах, усечение 1 МБ, ретеншн и активный файл, ошибка записи

## T07 — Hooks (M) — выполнено

- [x] T07.1 `hooks/{events,dispatcher,__init__}.py`: frozen-датаклассы `ToolResultEvent`/`TurnEndEvent`/`SessionEndEvent` (мутация → ошибка), `HookRegistry` (регистрация только кодом; команды/плагины из конфига не исполняются), `HookDispatcher`
- [x] T07.2 `emit(event)` неблокирующий: ограниченная очередь (`queue_size`), фоновая доставка, таймаут (`timeout_s`), изоляция исключений/таймаутов, `HookError`/`on_hook_error` с `error` = `timeout|queue_full|drain_timeout|<текст>`
- [x] T07.3 Неизменяемая нагрузка без секретов (`source`, `depth`, `session_id`, `turn_id`, `parent_turn_id`, статусы/счётчики, `trace_path`); FIFO-порядок событий одного hook
- [x] T07.4 `drain(timeout)` с `drain_timeout_s` и `hook_error: drain_timeout`; `close()` идемпотентен; без наблюдателей фоновые потоки/задачи не создаются
- [x] T07.5 Тесты (`test_hooks.py`): бросающий/зависший hook не влияет на второй и на ход; `queue_full`; порядок событий; `drain_timeout`; мутация нагрузки; быстрый возврат `emit`; приёмник ошибок

## T08 — Цикл хода (L) — выполнено

- [x] T08.1 `loop/errors.py`: `ErrorKind.AUTH`; `classify_error(ProviderError)` → `TRANSIENT` (rate_limit/transient/network), `AUTH`, `INVALID_REQUEST` (invalid/context); строковый fallback `RuntimeError` сохранён
- [x] T08.2 `loop/turn.py`: `retry_transient` убран из `_call_model` (нет в файле); один вызов транспорта при `handles_retries=True`, совместимая обёртка для старых транспортов без флага
- [x] T08.3 Однократность: детерминированный `exec_id` (`turn_id` + `call_id`/индекс), множество выполненных, повторный/дублирующийся вызов не исполняет инструмент повторно и берёт сохранённый результат; fallback после исполненного инструмента не дублирует побочный эффект
- [x] T08.4 `TurnResult.retries`/`provider_switches` из `usage_snapshot()`/атрибутов транспорта; `trace_path` (null без писателя); аддитивные поля не меняют прежние
- [x] T08.5 Точки трассы (при переданном `TraceWriter`/фабрике): `turn_start`, `model_call` (токены null при `usage_present=False`), `retry`/`provider_switch` из отчёта транспорта, `tool_call`, `compression`, `hook_error`, `turn_end`; без писателя ничего не пишется
- [x] T08.6 Hooks: `on_tool_result` после каждого инструмента (включая `denied`/cached), `on_turn_end` после финализации (все исходы); `on_hook_error` → `hook_error` в трассе; ошибка hooks не меняет результат
- [x] T08.7 Остаток настенного бюджета (`Budgets.wall_remaining()`) передаётся транспорту на `max_wait_s` и восстанавливается после вызова
- [x] T08.8 Тесты `test_turn_resilience.py`: таблица ошибок, статическая проверка отсутствия `retry_transient`, однократность/`exec_id`, счётчики, трасса, hooks, бюджет, байт-идентичность сообщений

## T09 — CLI (M) — выполнено

- [x] T09.1 `turn --json`: `usage.retries`, `usage.provider_switches`, `usage.trace_path` присутствуют всегда (`0/0/null` без новых секций); старые поля и старые поля `usage` не меняются
- [x] T09.2 `prokop providers health`: кулдауны и нерабочие ключи по `key_id`, без значений ключей, без сети
- [x] T09.3 `prokop trace show|export <session>`: фильтры `--turn`/`--type`, форматы `jsonl|md`, `--json`, код 1 при отсутствии трассы
- [x] T09.4 `prokop doctor`: цепочка фолбэка, ссылки на ключи, каталог трасс; предупреждение о `providers.fallback` при `router.enabled: true`; предупреждение о `hooks.command/exec/plugins`; `--live` с предупреждением о расходе токенов
- [x] T09.5 Тесты CLI: обратная совместимость `--json`, локальные команды без ключа/сети, doctor без сети без `--live`
- [x] T09.6 Слив hooks (`drain_timeout_s`) и закрытие трассы в разовых запусках

## T10 — Hooks в TUI и гейтвее (M) — выполнено

- [x] T10.1 TUI (`tui/app.py`): `/new` → `on_session_end` (причина `new`, число ходов, session_id); выход (`/quit`, EOF) → `on_session_end` (причина `exit`); принимает `hooks`/`lifecycle_hooks` (и источник на контексте); ошибка hooks не влияет на TUI
- [x] T10.2 `Gateway` (`gateway/engine.py`): аддитивный `lifecycle_hooks` (и алиас `hooks` для диспетчера); `on_turn_end` после каждого хода (ok/failed) с итерациями/счётчиками/токенами/`trace_path`; `CONTROL_NEW`/`CONTROL_RESET` → `on_session_end` (причина `new`/`reset`, число ходов); вытеснение из кэша → `on_session_end` (`evicted`); `emit_session_end_all("stop")`
- [x] T10.3 `GatewayRuntime` (`gateway/runtime.py`): аддитивные `lifecycle_hooks`/`hooks=None`; при остановке (`stop`/дренаж) → `on_session_end` (`stop`) для известных сессий; без hooks поведение прежних путей не меняется
- [x] T10.4 Тесты `test_hooks_sources.py`: `/new`/выход TUI, `CONTROL_NEW`/`RESET`/остановка/вытеснение/`on_turn_end`, ошибка hook не ломает ход; существующие gateway/tui-тесты зелёные

## T11 — Проводка и совместимость с роутером (M) — выполнено

- [x] T11.1 Фабрика транспорта в CLI/чате/TUI/гейтвее/cron: `ResilientTransport` по конфигу, роутер и `providers.fallback` по решению владельца
- [x] T11.2 Роутер: при `router.enabled: true` без явных `--provider/--model` переключением владеет `RoutedTransport`, `providers.fallback` игнорируется; с явными флагами роутер обходится и `providers.fallback` применяется
- [x] T11.3 Системный промпт и история байт-идентичны до/после переключения; запросы без новых секций не меняются
- [x] T11.4 Тестовая оснастка/chaos: `FaultInjectingTransport`, мини-сервер chat-completions, `ReplayTransport`, chaos-сценарии 500→backup и 429→key2

## T12 — Субагенты (S) — выполнено

- [x] T12.1 `subagents/child.py`: `build_child_transport` возвращает `ResilientTransport` (ретраи + `KeyPool`, `chain=[]` — без цепочки провайдеров), `providers_config` пробрасывается (или дефолты); без новых секций прежние запросы/health-файл не создаётся
- [x] T12.2 `subagents/runtime.py`: дефолтная фабрика получает `providers_config`; `CountingTransport` прозрачно делегирует `handles_retries`/`retries`/`provider_switches`/`usage_snapshot`; кастомные фабрики вызываются как прежде
- [x] T12.3 Трасса подагента: `trace_writer`/`trace_factory`, `hooks`, `parent_turn_id` и `depth` прокидываются в `AgentTurn`; без writer событий нет
- [x] T12.4 Тесты `test_subagents_resilience.py`: 503 → 3 попытки, 429 key1→key2 без ожидания, `ProviderError` → `FAILED`, `parent_turn_id`/`depth` в трассе; существующие `test_subagents*` зелёные (проверки типа транспорта минимально обновлены на обёртку)

## T13 — Документация, приёмка и релиз (S) — выполнено (архивация change — на приёмке интегратором)

- [x] T13.1 `README.md`: настройка `providers.fallback`, пула ключей (`keys`/`env_vars`/`key_strategy`), opt-in трассы и hooks с примерами
- [x] T13.2 `docs/PARITY.md`: обновить «Fallback-провайдеры, роутинг», «Credential pools», «Плагины и hooks»; `CHANGELOG.md`
- [x] T13.3 Полный набор тестов зелёный на Ubuntu/Windows/macOS: не меньше 2563 passed, 0 failed, 3 skipped (плюс новые тесты)
- [x] T13.4 В трассе завершённого хода (при `trace.enabled: true`) есть все типы событий из схемы, секреты не встречаются (проверка на подставленном ключе); без секции `trace` каталог `traces/` не создан
- [x] T13.5 `prokop turn --json` содержит блок `usage` с `retries`, `provider_switches`, `trace_path`; старые поля сохранены; без новых секций значения `0/0/null`
- [x] T13.6 `openspec validate prokop-resilience --strict` и `--all --strict` — 27 passed, 0 failed; версия 0.14.0; синхронизация спек и архивация change — после приёмки (интегратор), change не архивирован
