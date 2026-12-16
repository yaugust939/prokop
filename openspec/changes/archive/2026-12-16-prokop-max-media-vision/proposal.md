# Change: prokop-max-media-vision

## Why

В MAX пользователь прислал боту фото — Прокопий его не видит, а в журнале LXC
ход в сессии `max:dm:...` упал с `list index out of range`. Три причины:

1. `MaxAdapter.fetch_attachment` не реализован (наследует заглушку `None`), а
   `_content` разбирал вложения как `token or url`, хотя MAX присылает
   временный прямой `url` и `token`; скачать вложение по одному токену нельзя.
2. `GatewayRuntime._process` обрабатывает только голос (`voice_ingest`), а
   фото без подписи проходит в модель с пустым текстом.
3. Нет vision-пути: основная модель текстовая, слот `auxiliary.vision` в
   конфигурации есть, но не подключён.

## What Changes

- **MAX (`gateway/max.py`).** `_content` предпочитает `payload.url` и
  оставляет `payload.token` fallback-ом. Новый `fetch_attachment` скачивает
  URL вложения с хостов MAX/CDN (`platform-api2.max.ru`,
  `platform-api.max.ru`, `max.ru`, `oneme.ru`, `okcdn.ru` и поддомены),
  `Authorization` уходит только на них; лимит 20 MiB по `content-length` и
  потоково; литеральный IP, не-HTTP(S) схема, чужой хост, HTTP-ошибка и
  сетевой сбой дают `None` и предупреждение без токена и query URL.
- **Зрение (`gateway/vision.py`).** `VisionDescriber` (протокол),
  `OpenAIVisionDescriber` (OpenAI-совместимый `POST {base_url}/chat/completions`
  с `image_url` data URL `base64`, `Authorization` только при заданном ключе,
  ошибки → `None` без секретов/base64, `aclose()`) и `MediaIngest`: для
  `MessageType.PHOTO` с вложениями скачивает первое вложение, просит описание
  с таймаутом и возвращает `dataclasses.replace(event, text=...)` с подписью и
  блоком `[Изображение: ...]` либо непустой заглушкой в квадратных скобках.
- **Рантайм (`gateway/runtime.py`).** Необязательный `media_ingest=None` в
  конце `__init__`; в `_process` после голоса и до `gateway.handle` для фото с
  вложениями вызывается `media_ingest.ingest` в `try/except`, пустой текст
  заменяется на `[Пользователь прислал изображение]`. Без `media_ingest`
  поведение 0.18.1 сохраняется.
- **Конфиг и проводка (`config.py`, `cli/commands.py`).**
  `AuxiliaryModelConfig.api_key_env` и строгий разбор `auxiliary.<name>` с
  `ConfigError` на неизвестные ключи и неверные типы. `_build_gateway_runtime`
  по `auxiliary.vision.model` собирает `OpenAIVisionDescriber` (дефолтный
  `base_url` по провайдеру: `gigachat`, `openai-compatible`, `openrouter`) и
  всегда передаёт `MediaIngest(describer)`; `gateway_run` best-effort закрывает
  describer.
- **Тесты.** `src/tests/test_gateway_vision.py` (юниты описателя, шва,
  интеграция MAX + рантайм на `MockTransport`, проводка CLI, разбор конфига) и
  дополнение `src/tests/test_max_adapter.py` (приоритет URL, `fetch_attachment`).
- **OpenSpec change** `prokop-max-media-vision` с дельтой требований
  `gateway` и `messaging`.

## Capabilities

### New Capabilities

Нет: новых capability не создаётся, расширяется поведение существующих
`gateway` и `messaging`.

### Modified Capabilities

- `gateway`: приём входящих фото (`MediaIngest`), описание изображений через
  `auxiliary.vision` (`OpenAIVisionDescriber`), непустые заглушки при
  ненастроенном зрении или сбое.
- `messaging`: входящие вложения MAX — приоритет `payload.url`, скачивание
  `fetch_attachment` только с хостов MAX/CDN, лимит 20 MiB, `None` при сбое.

## Impact

- **Код:** `src/prokop/gateway/max.py`, `src/prokop/gateway/vision.py` (новый),
  `src/prokop/gateway/runtime.py`, `src/prokop/config.py`,
  `src/prokop/cli/commands.py`.
- **Тесты:** `src/tests/test_gateway_vision.py` (новый),
  `src/tests/test_max_adapter.py`.
- **Контракты:** новые зависимости не вводятся (httpx уже есть); сигнатуры
  `GatewayRuntime` и `MaxAdapter` расширены только необязательными
  аргументами/методом; существующие адаптеры и тесты не ломаются.
- **Секреты/сеть:** тесты без сети (`MockTransport`); токен MAX, ключ API,
  base64 и содержимое изображения не логируются.
- **Вне изменения:** версия/CHANGELOG/README/GUIDE/доки (волна 0.20.0 после
  мержа 0.19.0), `gigachat-proxy` (SERV_AGENTS), деплой на LXC.

## Non-Goals

- Видео, аудио-документы и голосовые в MAX сверх уже существующего
  `voice_ingest`.
- Собственный клиент GigaChat с загрузкой `/v1/files`: прокси остаётся
  OpenAI-совместимым (`image_url` data URL).
- Изменение версии, CHANGELOG, README, GUIDE и других доков.
- Архивирование change и тег в этой задаче.
