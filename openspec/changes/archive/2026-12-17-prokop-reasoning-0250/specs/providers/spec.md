# providers (delta)

Волна 0.25.0 добавляет декларативный контракт reasoning в профиль провайдера
и флаги поддержки у встроенных профилей.

## ADDED Requirements

### Requirement: Контракт reasoning провайдера

`ProviderProfile` SHALL иметь обратно совместимые поля `supports_reasoning: bool = False`, `reasoning_effort_field: str = "reasoning_effort"` и `reasoning_effort_values: tuple[str, ...] = ("low", "medium", "high")`. В `__post_init__` имя поля MUST обрезаться по краям и быть непустой строкой, не входящей в reserved-набор (`model`, `messages`, `tools`, `max_tokens`, `temperature`); значения уровней MUST нормализоваться в tuple строк нижнего регистра, быть непустыми, а при `supports_reasoning=True` список MUST быть непустым. Встроенные профили `openai-compatible`, `openrouter`, `deepseek`, `gigachat` SHALL иметь `supports_reasoning=True`; `anthropic-messages` и `ollama` MUST оставаться с `supports_reasoning=False`.

#### Scenario: Дефолты и валидация профиля
- **WHEN** создан `ProviderProfile(name="custom")`, а затем профиль с `reasoning_effort_field=" thinking_effort "` и `reasoning_effort_values=[" HIGH ", "Low"]`
- **THEN** дефолт даёт `supports_reasoning=False`, поле `reasoning_effort`, значения `("low","medium","high")`, а второй профиль — поле `thinking_effort` и значения `("high","low")`; пустое/reserved-поле или пустые значения дают `ValueError`

#### Scenario: Флаги встроенных профилей
- **WHEN** загружены `BUILTIN_PROFILES`
- **THEN** `openai-compatible`, `openrouter`, `deepseek`, `gigachat` поддерживают reasoning, а `anthropic-messages` и `ollama` — нет
