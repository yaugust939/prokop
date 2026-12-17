# Change: prokop-reasoning-0250

## Why

Независимая оценка модуля размышления показала: `reasoning_effort` описан в
`ModelConfig`/`AuxiliaryModelConfig`, транспорт умеет отправлять поле и
разбирать `reasoning`, но:
- `model.reasoning_effort` не доходил до `AgentTurn`/`TransportConfig` (кроме
  пути `router.models.<name>`);
- `auxiliary.vision.reasoning_effort` не доходил до vision-запросa;
- не было валидации уровней и Provider-контракта (`supports_reasoning`,
  поле/значения, поведение для неподдерживающих провайдеров);
- наблюдаемость/редакция reasoning не были зафиксированы тестами.

Волна 0.25.0 закрывает сквозной контракт «конфиг → вызов → провайдер → ответ
→ хранение/трасса» без изменения поведения при незаданном параметре.

## What Changes

- **Конфигурация (`config.py`, `routing/config.py`).**
  `REASONING_EFFORTS = ("low", "medium", "high")`, публичный
  `normalize_reasoning_effort` (None/пусто → None, trim/lower, иное →
  `ConfigError`); строгая валидация `model.reasoning_effort`,
  `auxiliary.<slot>.reasoning_effort` и `router.models.<name>.reasoning_effort`
  с путями ошибок.
- **Ход и суб-агенты (`loop/turn.py`, `cli/commands.py`,
  `routing/routed_transport.py`, `subagents/`).** `AgentTurn(..., reasoning_effort=None)`
  передаёт значение в `TransportConfig`; `run_turn_once` прокидывает
  `config.model.reasoning_effort` (только если не None); суб-агенты получают
  опциональный pass-through; `RoutedTransport` отдаёт приоритет
  `spec.reasoning_effort` маршрута, при None сохраняя значение вызова.
  Reasoning-сообщения по-прежнему не сериализуются в API и не пишутся в journal.
- **Провайдерский контракт (`providers/profile.py`, `providers/builtin.py`,
  `transport/base.py`).** `ProviderProfile`: `supports_reasoning=False`,
  `reasoning_effort_field="reasoning_effort"`, `reasoning_effort_values=("low","medium","high")`
  (нормализация/валидация, запрет reserved-полей); builtin
  `openai-compatible`/`openrouter`/`deepseek`/`gigachat` — True,
  `anthropic-messages`/`ollama` — False. `prepare_request` пишет поле под
  именем профиля только при поддержке и допустимом значении; иначе warning
  без секретов и поле не отправляется.
- **Вспомогательная модель зрения (`gateway/vision.py`, `cli/commands.py`).**
  `OpenAIVisionDescriber(..., reasoning_effort=None)` добавляет поле в payload
  только при непустом значении; `_build_vision_describer` передаёт
  `auxiliary.vision.reasoning_effort`.
- **Наблюдаемость и редакция.** Зафиксировано тестами: reasoning сохраняется
  в истории/`runs`, но не попадает в journal и API; trace `full` маскирует
  секреты в `response.reasoning`, `metadata` вырезает reasoning/response,
  `redacted` усекает с sha256/preview.
- **OpenSpec change `prokop-reasoning-0250`.** Delta: `providers`,
  `transport`, `agent-loop`, `cli`, `gateway` (ADDED требования).

## Capabilities

### New Capabilities

- (нет новых capability)

### Modified Capabilities

- `providers`: декларативный контракт reasoning и флаги встроенных профилей.
- `transport`: передача `reasoning_effort` в `TransportConfig` и теле запроса
  с fail-safe по профилю.
- `agent-loop`: сквозная передача из хода, приоритет роутера, редакция/журнал.
- `cli`: `model.reasoning_effort` в `run_turn_once`.
- `gateway`: `auxiliary.vision.reasoning_effort` в payload зрения.

## Impact

- Код: `src/prokop/config.py`, `routing/{config,routed_transport}.py`,
  `loop/turn.py`, `cli/commands.py`, `subagents/{child,runtime}.py`,
  `providers/{profile,builtin}.py`, `transport/base.py`,
  `gateway/vision.py`.
- Тесты: `test_loop.py`, `test_home_config.py`, `test_routing_config.py`,
  `test_routing_transport.py`, `test_cli.py`, `test_providers.py`,
  `test_provider_gigachat.py`, `test_gateway_vision.py`,
  `test_trace_writer.py`, `test_store_journal.py`, `test_subagents_*`.
- При `reasoning_effort=None` тело запроса и поведение байт-в-байт прежние.
  Осознанное сужение: значение уходит только провайдерам с
  `supports_reasoning=True`; уровни — только `low|medium|high`.

## Non-Goals

- Провайдерские форматы вне OpenAI-совместимого поля (Anthropic `thinking`,
  иные API) — `supports_reasoning=False` до отдельной реализации.
- Оценка качества/стоимости reasoning на живых моделях, UI-показ мыслей
  оператору, стриминг reasoning в TUI/CLI.
- Изменение хранения reasoning в `runs`/SQLite (остаётся как было).
