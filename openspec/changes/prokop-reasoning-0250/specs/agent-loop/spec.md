# agent-loop (delta)

Волна 0.25.0 доводит `reasoning_effort` из конфигурации до вызова модели и
фиксирует приоритет роутера и редакцию reasoning.

## ADDED Requirements

### Requirement: Сквозная передача reasoning_effort в ходе

`AgentTurn.__init__` SHALL принимать keyword-only `reasoning_effort: Optional[str] = None`, сохранять его и передавать в `TransportConfig` при каждом вызове модели; reasoning-сообщения MUST NOT сериализоваться в API-сообщения. `run_turn_once` в CLI SHALL передавать `config.model.reasoning_effort` в `turn_kwargs` только если значение не `None`; при включённом роутере `RoutedTransport` MUST отдавать приоритет `spec.reasoning_effort` выбранной модели маршрута, если он задан, а при `None` в спеке — сохранять значение из вызова. Суб-агенты SHALL принимать опциональный `reasoning_effort` и прокидывать его в дочерний ход без поломки старых вызовов. Reasoning из ответа MAY храниться в истории/`runs`/SQLite, но MUST NOT попадать в журнал сообщений и обычные API-сообщения; trace `full` MUST маскировать секреты в `response.reasoning`, `metadata` MUST вырезать `response`/`reasoning`, `redacted` MUST усекать длинный reasoning с `truncated/len/bytes/sha256/preview`.

#### Scenario: Ход получает reasoning_effort
- **WHEN** создан `AgentTurn(transport=..., reasoning_effort="high")` и выполнен вызов модели
- **THEN** `TransportConfig.reasoning_effort == "high"`, а `_api_messages()` не содержит поля `reasoning`; при значении по умолчанию передаётся `None`

#### Scenario: Приоритет роутера
- **WHEN** `RoutedTransport` выбрал спеку с `reasoning_effort="low"`, а в `call_config.reasoning_effort="high"`
- **THEN** вызов уходит с `"low"`; если у спеки `None` — сохраняется `"high"` из вызова

#### Scenario: Редакция reasoning в трассе и журнале
- **WHEN** ответ модели содержит `reasoning` с секретом/длинным текстом, а трасса пишется в `full`/`redacted`/`metadata`
- **THEN** `full` маскирует секрет, `redacted` усекает с sha256/preview, `metadata` не содержит reasoning; журнал сообщений не содержит reasoning
