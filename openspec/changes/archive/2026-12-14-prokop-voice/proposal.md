# Change: prokop-voice

## Why

В 0.12.0 ядро и гейтвей работают только с текстом. Голосовые сообщения Telegram приходят как событие `AUDIO` с идентификатором файла, но скачать и распознать их нечем: шва загрузки вложения в контракте адаптера нет, движков STT/TTS нет, секции `voice` в конфигурации нет. Нужен минимальный локальный голосовой контур: входящий голос в гейтвее (Telegram), распознавание и синтез через локальные HTTP- или CLI-движки без новых зависимостей и без зашитых облачных адресов, выключенный по умолчанию и с приоритетом русского языка.

## What Changes

- Новый пакет `src/prokop/voice/`:
  - `errors.py` — категории ошибок `timeout`, `network`, `invalid`, `auth`, `engine`, `unsupported`; `VoiceError(category, message)`; повтор только для `timeout` и `network`.
  - `config.py` — строгий разбор секции `voice`: `SttConfig`, `TtsConfig`, `VoiceConfig`, `voice_config_from_dict(data)`, `is_loopback_url(url)`, `AUDIO_EXTENSIONS`, `TTS_FORMATS`; умолчания `enabled=false`, `language="ru"`, `max_bytes=20971520`, `stt.timeout=60`, `tts.timeout=30`, `tts.format="wav"`, `allow_remote=false`.
  - `engines.py` — движки `http` и `command`; `http` OpenAI-совместимый (`POST {url}/audio/transcriptions` multipart и `POST {url}/audio/speech` JSON), без зашитых URL, внешний адрес только с `allow_remote: true`; `command` — argv-список без shell, плейсхолдеры `{input}`/`{language}`/`{output}`, текст TTS на stdin (UTF-8), allowlist окружения, таймаут через `kill_tree`.
  - `service.py` — `VoiceService`: `transcribe_bytes`/`transcribe_file` и `synthesize`/`synthesize_to_file`, проверки размера по `stat`/расширения/длины текста, атомарная запись, `build_voice_service`; ошибки входа — `invalid`, ненастроенное направление — `unsupported`.
  - `ingest.py` — `VoiceIngest`: скачать первое вложение через `adapter.fetch_attachment`, проверить размер и расширение, вернуть транскрипт (с подписью события перед ним) или поднять `VoiceError`.
- Секция `voice` в `Config` (`src/prokop/config.py`): сырой словарь, не-словарь — `ConfigError`; строгий разбор в `prokop.voice.config` (включая необязательные `language`/`model`/`voice` для OpenAI-совместимых запросов). Секция выключена по умолчанию, значений токенов в конфиге нет — только имя переменной `token_env`.
- Шов гейтвея:
  - `FetchedAttachment(data, filename, content_type)` и необязательный `PlatformAdapter.fetch_attachment(attachment) -> Optional[FetchedAttachment]` (по умолчанию `None`).
  - `TelegramAdapter.fetch_attachment`: `getFile` → скачивание с `{base_url}/file/bot{token}/{file_path}`, лимит 20 MiB, сбои → `None` с предупреждением без токена.
  - `GatewayRuntime(..., voice_ingest=None)`: для `MessageType.AUDIO` с вложениями транскрипт подменяет текст события до модельного хода; сбой распознавания → предупреждение без аудио, `voice_failures += 1`, ответ `VOICE_FAILURE_TEXT` в чат, ход не запускается. Без `voice_ingest` поведение 0.12.0 не меняется.
- CLI (отдельная задача изменения): `prokop voice transcribe <file>`, `prokop voice say <text|--file>` с `--json`, коды возврата 0/1/2; проверка `voice` в `prokop doctor` без сети и без значений токенов.
- Спецификации: новая capability `voice`; дельты `cli` и `gateway`.

## Capabilities

### New Capabilities

- `voice`: строгая opt-in конфигурация голоса, движки `http` и `command`, ошибки и категории, `VoiceService`, `VoiceIngest`.

### Modified Capabilities

- `cli`: подкоманды `voice transcribe|say`, проверка голоса в `doctor`, коды возврата.
- `gateway`: шов входящего голоса (`fetch_attachment`, транскрипт в ход, ответ и счётчик при сбое, совместимость с 0.12.0).

## Impact

- **Код:** новый пакет `src/prokop/voice/`; правки `src/prokop/config.py`, `src/prokop/gateway/adapters.py`, `src/prokop/gateway/telegram.py`, `src/prokop/gateway/runtime.py`; позже — `cli/*` (отдельная задача).
- **Конфигурация:** новая секция `voice`, по умолчанию выключена; значения токенов только в переменных окружения (`token_env` — имя переменной).
- **Зависимости:** новых нет — используются уже имеющиеся `httpx` и `PyYAML`.
- **Тесты:** новые `tests/test_voice_config.py`, `tests/test_gateway_voice.py` (+ тесты движков/сервиса/CLI в своих задачах); все без сети (фейковые адаптеры и `httpx.MockTransport`).
- **Данные:** временные аудиофайлы только в пределах хода/команды; ключи и аудиосодержимое не пишутся в логи и ошибки.

## Non-Goals

- Ответ голосом в мессенджерах (синтез и отправка voice/audio в чат) — не в 0.13.0.
- Загрузка аудио в MAX и VK (`fetch_attachment` наследуют заглушку `None` → категория `unsupported`).
- Микрофон, потоковый ввод/вывод, wake-word, live-стриминг.
- Облачные движки по умолчанию, зашитые URL и ключи в коде или конфиге.
- Новые зависимости (`pip`/`npm`/lock-файлы).
- Изменение версий существующих адаптеров и поведения гейтвея без `voice_ingest`.
