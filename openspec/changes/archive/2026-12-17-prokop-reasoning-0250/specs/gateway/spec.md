# gateway (delta)

Волна 0.25.0 передаёт `auxiliary.vision.reasoning_effort` во вспомогательную
модель зрения.

## ADDED Requirements

### Requirement: reasoning_effort вспомогательной модели зрения

`OpenAIVisionDescriber.__init__` SHALL принимать keyword-only `reasoning_effort: Optional[str] = None` (пустая/пробельная строка → `None`) без поломки существующих позиционных и именованных вызовов. В `describe` поле `"reasoning_effort"` MUST добавляться в payload запроса `/chat/completions` только при непустом значении; при `None` payload MUST оставаться прежним. `_build_vision_describer` SHALL передавать в описатель `auxiliary.vision.reasoning_effort` из конфигурации профиля; значение уже валидируется `Config.from_dict`.

#### Scenario: Auxiliary vision с reasoning_effort
- **WHEN** в профиле задано `auxiliary.vision.reasoning_effort: high` и построен описатель/рантайм
- **THEN** `OpenAIVisionDescriber.reasoning_effort == "high"` и JSON-тело запроса содержит `"reasoning_effort": "high"` наряду с `model/messages/max_tokens/temperature`

#### Scenario: Без reasoning_effort
- **WHEN** `auxiliary.vision.reasoning_effort` не задан или пуст
- **THEN** описатель имеет `reasoning_effort=None`, а JSON-тело запроса не содержит ключа `reasoning_effort` (payload байт-в-байт прежний)
