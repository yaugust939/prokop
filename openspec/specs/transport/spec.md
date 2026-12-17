# transport Specification

## Purpose
TBD - created by archiving change prokop-resilience. Update Purpose after archive.
## Requirements
### Requirement: Структурированная ошибка вызова модели

Транспорт SHALL при сбое вызова модели поднимать `ProviderError` с категорией, статусом, `retry_after`, именем провайдера и `key_id`, вместо неструктурированного `RuntimeError("429: …")`. Разбор ответа MUST опираться на HTTP-статус и тип исключения `httpx`, а не на текст сообщения; `Retry-After` (секунды или HTTP-date) разбирается в `retry_after`, значения ключей в сообщение не попадают.

#### Scenario: Ответ 429
- **WHEN** провайдер отвечает 429 с `Retry-After: 7`
- **THEN** поднимается `ProviderError` категории `rate_limit` с заполненным `retry_after`, равным 7 секундам

#### Scenario: Разрыв соединения
- **WHEN** `httpx` поднимает сетевую ошибку до получения ответа
- **THEN** поднимается `ProviderError` категории `network`

#### Scenario: Превышение контекста
- **WHEN** провайдер отвечает 400 с признаком «maximum context length»
- **THEN** поднимается `ProviderError` категории `context`

### Requirement: Одна попытка на вызов

Транспорт SHALL выполнять ровно одну попытку на один вызов модели и SHALL NOT повторять запрос самостоятельно; повторные попытки — ответственность `ResilientTransport`.

#### Scenario: Отказ без повторов в транспорте
- **WHEN** провайдер отвечает 503 и вызывающий код не обёрнут в `ResilientTransport`
- **THEN** транспорт возвращает ошибку после одного запроса, а не повторяет вызов

### Requirement: Разбор статистики использования

Транспорт SHALL разбирать `prompt_tokens` и `completion_tokens` из ответа провайдера и SHALL передавать их в `ModelResponse` как целые числа; отсутствие блока `usage` обозначается флагом `ModelResponse.usage_present == False`, при этом `tokens_in` и `tokens_out` остаются `0` (контракт T02.2, не `None`). В трассе (`model_call`) недоступные значения SHALL отображаться как `null` (`None`); в сводке `usage` старые поля `tokens_in`/`tokens_out` не меняются и остаются целыми числами (`0`), решение владельца — не менять контракт 0.13.0.

#### Scenario: Обычный ответ с токенами
- **WHEN** провайдер вернул `usage` с `prompt_tokens` и `completion_tokens`
- **THEN** `ModelResponse` содержит эти значения, `usage_present == True`, и они доступны сводке `usage`

#### Scenario: Статистики нет
- **WHEN** провайдер не вернул `usage`
- **THEN** `ModelResponse.usage_present == False`, `tokens_in == 0` и `tokens_out == 0`; в трассе `model_call` `tokens_in`/`tokens_out` равны `null`, а не нулю; в `prokop turn --json` старые поля `usage.tokens_in`/`usage.tokens_out` остаются `0`

### Requirement: Передача reasoning_effort в TransportConfig и теле запроса

`TransportConfig` SHALL содержать `reasoning_effort: Optional[str] = None`. В `ModelTransport.prepare_request` при `config.reasoning_effort is not None` значение MUST нормализоваться (`strip().lower()`); если `profile.supports_reasoning` истинно и нормализованное значение входит в `profile.reasoning_effort_values`, в тело MUST записываться ключ `profile.reasoning_effort_field` со значением normalized. Иначе поле MUST NOT добавляться в тело, а в лог MUST писаться warning с значением effort и именем профиля без секретов/сообщений/тела запроса. При `reasoning_effort=None` поле MUST отсутствовать и warning MUST NOT писаться; `build_extra_body` применяется после и может переопределить тело.

#### Scenario: Поддерживающий профиль и кастомное поле
- **WHEN** профиль имеет `supports_reasoning=True`, `reasoning_effort_field="thinking_effort"`, а `TransportConfig.reasoning_effort="HIGH"`
- **THEN** тело содержит `"thinking_effort": "high"` и не содержит `"reasoning_effort"`

#### Scenario: Неподдерживающий профиль или недопустимый уровень
- **WHEN** профиль имеет `supports_reasoning=False` или значение вне `reasoning_effort_values` (например `"ultra"`)
- **THEN** поле в теле отсутствует, в лог пишется warning без секретов и без тела запроса

#### Scenario: Параметр не задан
- **WHEN** `TransportConfig.reasoning_effort is None`
- **THEN** тело не содержит поля reasoning, warning не пишется

