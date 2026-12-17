# transport (delta)

Волна 0.25.0 фиксирует передачу `reasoning_effort` через `TransportConfig` в
тело запроса с проверкой поддержки провайдером.

## ADDED Requirements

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
