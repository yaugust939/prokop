# cli (delta)

Волна 0.25.0 передаёт `model.reasoning_effort` в CLI-ход.

## ADDED Requirements

### Requirement: reasoning_effort из конфигурации модели в CLI-ход

`Config.from_dict` SHALL строго валидировать `model.reasoning_effort` и `auxiliary.<slot>.reasoning_effort`: допустимые уровни `low`, `medium`, `high` (trim/lower), `null`/пустая строка → `None`, прочее → `ConfigError` с путём `model.reasoning_effort:` или `auxiliary.<slot>.reasoning_effort:`. Строгий разбор секции `router` (`router_config_from_dict`) SHALL валидировать `router.models.<name>.reasoning_effort` тем же правилом (путь `router.models.<name>.reasoning_effort:`); `Config.from_dict` хранит секцию `router` как сырой словарь и лениво разбирает её при построении роутера. `run_turn_once` SHALL передавать `config.model.reasoning_effort` в `turn_kwargs` только если значение не `None`, сохраняя обратную совместимость с фабриками хода без этого аргумента.

#### Scenario: Валидный и невалидный уровень
- **WHEN** в профиле задано `model.reasoning_effort: " High "`, а затем `"ultra"`
- **THEN** в первом случае значение нормализуется в `"high"` и доходит до `turn_kwargs`, во втором — `ConfigError` с префиксом `model.reasoning_effort:`

#### Scenario: Auxiliary и router
- **WHEN** задано `auxiliary.vision.reasoning_effort: medium` или `router.models.m.reasoning_effort: low`
- **THEN** значения нормализуются и сохраняются; неизвестное значение даёт `ConfigError` с соответствующим путём

#### Scenario: Значение не задано
- **WHEN** `model.reasoning_effort` отсутствует или `null`
- **THEN** `turn_kwargs` не получает лишнего ключа, поведение как в 0.24.0
