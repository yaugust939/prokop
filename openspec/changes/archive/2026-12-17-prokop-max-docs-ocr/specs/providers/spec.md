# providers (delta)

Волна 0.23.0 добавляет встроенный декларативный профиль `gigachat`
(локальный OpenAI-совместимый `gigachat-proxy`).

## ADDED Requirements

### Requirement: Встроенный профиль провайдера gigachat

Реестр провайдеров после `discover()` SHALL содержать встроенный профиль
`gigachat` со значениями: `api_mode="chat_completions"`, алиасы
`["gigachat-proxy", "giga"]`, `env_vars=["GIGACHAT_PROXY_KEY"]`,
`base_url="http://127.0.0.1:8787/v1"`,
`models_url="http://127.0.0.1:8787/v1/models"`, `hostname="127.0.0.1"`,
`supports_health_check=true`, `supports_vision=true`,
`default_max_tokens=4096`. Поиск по имени и алиасам, а также
`resolve_provider_by_url` для `http://127.0.0.1:8787/v1` MUST возвращать
этот профиль. `resolve_credentials` с `model.provider: gigachat` и
переменной `GIGACHAT_PROXY_KEY=local` MUST возвращать профиль `gigachat`,
ключ `local` и модель из конфигурации без сетевых запросов.
Пользовательский плагин с именем `gigachat` по-прежнему имеет приоритет
над встроенным профилем.

#### Scenario: Поиск и алиасы

- **WHEN** выполнен `registry.discover()`
- **THEN** `registry.get("gigachat")`, `registry.get("gigachat-proxy")` и `registry.get("giga")` возвращают профиль `gigachat` с `base_url == "http://127.0.0.1:8787/v1"` и `supports_vision is True`

#### Scenario: Учётные данные из окружения

- **WHEN** конфигурация задаёт `model.provider: gigachat`, `model.model: GigaChat-2-Max`, а окружение — `GIGACHAT_PROXY_KEY=local`
- **THEN** `resolve_credentials` возвращает профиль `gigachat`, ключ `local` и модель `GigaChat-2-Max` без обращения к сети

#### Scenario: Разрешение по URL

- **WHEN** передан `base_url` `http://127.0.0.1:8787/v1`
- **THEN** `resolve_provider_by_url` возвращает профиль `gigachat`
