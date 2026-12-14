# Design: prokop-voice

## Context

- Репозиторий PROKOP 0.12.0, ядро `src/prokop`, тесты `src/tests` (2408 passed, 3 skipped). Уже есть `httpx` и `PyYAML`, новых зависимостей change не вводит.
- Гейтвей имеет контракт `PlatformAdapter` (`src/prokop/gateway/adapters.py`), Telegram-адаптер (`gateway/telegram.py`), MAX и VK-адаптеры, рантайм (`gateway/runtime.py`). Событие с голосовым сообщением Telegram нормализуется в `MessageType.AUDIO` с `file_id` в `attachments`.
- Секции `gateway`, `router`, `backends` в `Config` хранятся сырым словарём: форма проверяется в `Config`, а строгий разбор ключей — в своём модуле (`gateway/config.py`, `routing/config.py`, `backends/config.py`). Секция `voice` устроена так же.
- Принципы, подтверждённые владельцем: входящий голос в 0.13.0 — только Telegram (`getFile` + скачивание); MAX/VK `fetch_attachment` не реализуют (`None` → `unsupported`); ответ голосом в мессенджерах — non-goal; command-движок — argv-список без shell, плейсхолдеры по элементу argv, текст TTS на stdin (UTF-8); без зашитых облачных URL (loopback по умолчанию, внешний только с `allow_remote: true`); opt-in (`voice.enabled: false`); RU приоритет; тесты без сети.

## Goals / Non-Goals

**Goals**

1. Включить голос явно, без побочных сетевых вызовов при выключенной секции.
2. Дать предсказуемый строгий разбор конфигурации: опечатка и лишний ключ — `ConfigError`, а не тихое поведение.
3. Поддержать два вида движков без новых зависимостей: локальный HTTP и локальный CLI (argv).
4. Встроить входящий голос в гейтвей так, чтобы при `voice_ingest=None` поведение 0.12.0 осталось байт-в-байт.
5. Не допустить утечки токенов и аудиоданных в логи, ошибки и состояние.

**Non-Goals:** см. `proposal.md` (раздел Non-Goals).

## Decisions

### D1. Секция `voice` и строгий разбор

YAML-формат:

```yaml
voice:
  enabled: true              # opt-in, по умолчанию false
  language: ru               # язык STT/TTS, по умолчанию "ru"
  max_bytes: 20971520        # предел входящего аудио, 20 MiB
  allow_remote: false        # внешние http-адреса запрещены по умолчанию
  stt:
    engine: http             # http | command
    url: http://127.0.0.1:8080/transcribe
    token_env: PROKOP_STT_TOKEN   # только имя переменной окружения
    timeout: 60
  tts:
    engine: command
    command: ["piper", "--model", "ru.onnx", "--output_file", "{output}"]
    timeout: 30
    format: wav              # wav | mp3 | ogg | oga | opus | flac
```

Правила (`prokop.voice.config.voice_config_from_dict`):

- `None`/`{}` → выключенный `VoiceConfig()` с умолчаниями.
- Не словарь в секции → `ConfigError` (в `Config.from_dict` — `_parse_voice`).
- Неизвестный ключ любого уровня → `ConfigError`; `format` есть только у `tts`; ключи `url`/`command`/`token_env` проверяются по движку.
- `engine` обязателен и входит в `{http, command}`.
- `enabled: true` требует хотя бы один из `stt`/`tts`.
- `token_env` — только имя переменной окружения (`^[A-Za-z_][A-Za-z0-9_]*$`), значение токена в конфиге не хранится.
- Адресов по умолчанию нет: `http` без `url` — ошибка.
- `max_bytes > 0`; `timeout > 0`; `language` — непустая строка; умолчания: `stt.timeout=60`, `tts.timeout=30`, `tts.format="wav"`.
- Модуль `prokop.config` не импортирует движки: он хранит `Config.voice` сырым словарём, как `gateway`/`router`.

### D2. Ошибки и категории

`prokop.voice.errors`:

- `VoiceErrorCategory(str, Enum)`: `timeout`, `network`, `invalid`, `auth`, `engine`, `unsupported`.
- `VoiceError(category, message)`: `category` приводится к enum, `message` — безопасный текст; `retryable` истинно только для `timeout` и `network`.
- Тексты ошибок и предупреждений не содержат токенов, аудиобайтов и расшифровки; в лог идут класс исключения, категория и идентификатор сессии/операции.

### D3. Движок `http` и сетевые ограничения

- `url` обязателен, схема только `http` или `https`, хост обязателен.
- `is_loopback_url(url)` истинно для `localhost`, `127.0.0.0/8`, `::1` (схема `http|https`). Не-loopback адрес отклоняется при разборе, пока не задано `voice.allow_remote: true`.
- `command` в `http` запрещён; `url` в `command` запрещён; `token_env` в `command` запрещён.
- Если задан `token_env`, значение берётся из окружения при сборке сервиса и уходит только заголовком `Authorization: Bearer <значение>`; в конфиг, логи и ошибки не попадает. Нет переменной — ошибка сборки с именем переменной.
- **STT HTTP-протокол:** `POST <url>`, тело — байты аудио, заголовки `Content-Type: application/octet-stream`, `X-Voice-Language: <language>`, опционально `Authorization`. Успех — `2xx`; ответ `application/json` с полем `text` (строка) либо `text/plain`. Пустой текст/битый JSON → `invalid`.
- **TTS HTTP-протокол:** `POST <url>`, тело — текст в UTF-8, заголовки `Content-Type: text/plain; charset=utf-8`, `X-Voice-Language: <language>`, `X-Voice-Format: <format>`, опционально `Authorization`. Успех — `2xx`, тело — байты аудио.
- Таймаут клиента — `stt.timeout`/`tts.timeout`. Маппинг ошибок: `httpx.TimeoutException` → `timeout`; прочие `httpx.HTTPError` → `network`; `401/403` → `auth`; `400/404/413/415/422` → `invalid`; `429`, `5xx` и прочие не-2xx → `engine`.

### D4. Движок `command`

- `command` — непустой список непустых строк (argv). Строка вместо списка → `ConfigError`: shell не используется, `subprocess` запускается через `create_subprocess_exec` (argv), без `shell=True`.
- Плейсхолдеры подставляются в каждый элемент argv: `{input}` — путь к входному аудио (STT), `{output}` — путь к файлу результата (TTS), `{language}` — язык из `voice.language`. Если в STT-команде нет `{input}`, путь к входному файлу дописывается последним аргументом.
- Для TTS плейсхолдер `{output}` обязателен при разборе конфигурации.
- Текст для TTS передаётся процессу на **stdin** в UTF-8; процесс не получает текст через argv (не светится в списке процессов).
- STT: stdout (UTF-8) — распознанный текст (обрезается по краям); ненулевой код возврата → `engine`; таймаут → процесс завершается и ошибка `timeout`; отсутствие бинаря → `engine`.
- TTS: результат читается из файла `{output}` после успешного завершения; пустой/отсутствующий файл → `engine`/`invalid`.
- Временные файлы создаются в временном каталоге хода и удаляются в `finally`.

### D5. `VoiceService` и `VoiceIngest`

- `VoiceService` собирается из `VoiceConfig` и окружения; если `enabled` ложен или направление не задано — `VoiceError("invalid", ...)` (или ошибка конфигурации на этапе CLI).
- `transcribe(audio, filename, language=None)`: проверяет непустые байты, `len <= max_bytes`, расширение из `AUDIO_EXTENSIONS` (нижний регистр), язык по умолчанию `config.language` («ru»); вызывает STT-движок и возвращает непустой текст.
- `synthesize(text, format=None, out_path=None)`: проверяет непустой текст, формат из `TTS_FORMATS` (по умолчанию `tts.format`), вызывает TTS-движок; возвращает байты синтеза, при заданном пути атомарно пишет файл.
- `VoiceIngest(service)` с методом `async ingest(adapter, event) -> str`: берёт первое вложение (`event.attachments[0]`), вызывает `adapter.fetch_attachment(id)`; `None`/отсутствие метода → `VoiceError("unsupported", ...)`; скачанные байты проверяются на размер и расширение, затем `service.transcribe(...)`. Возвращает текст; пустой результат — `VoiceError("invalid", ...)`. Аудио и токены не логируются.

### D6. Шов гейтвея

- `gateway/adapters.py`: `FetchedAttachment(data: bytes, filename: str, content_type: str | None = None)`; в `PlatformAdapter` необязательный `async fetch_attachment(attachment: str) -> Optional[FetchedAttachment]`, по умолчанию `None`. `PollingAdapter` не расширяется, чтобы фейковые адаптеры и существующие платформы не ломались.
- `gateway/telegram.py`: `fetch_attachment(file_id)`:
  1. `getFile` (POST Bot API) → `result.file_path`; пустой/неуспех/сеть → warning без токена и `None`;
  2. потоковый GET `{base_url}/file/bot{token}/{file_path}`; статус ≠ 200, сеть, `content-length` или накопленный размер > `MAX_ATTACHMENT_BYTES` (20 MiB) → `None` + warning без токена;
  3. `filename` = имя из `file_path`; `content_type` из ответа (если есть).
  Токен присутствует только в URL запроса Bot API; в логах и исключениях его нет (warning пишет класс ошибки/HTTP-статус, описание проходит через редакцию токена).
- `gateway/runtime.py`: параметр `voice_ingest=None`. В `_process` после `_typing`:
  - если `voice_ingest` задан, `event.message_type is MessageType.AUDIO` и `event.attachments` непусты — `text = await voice_ingest.ingest(adapter, event)`;
  - непустой `text` → `dataclasses.replace(event, text=text)` (транскрипт уходит в `run_turn`; исходное событие не мутируется);
  - исключение (кроме `CancelledError`) → warning с классом и категорией без аудио, `state.bump("voice_failures")`, доставка `VOICE_FAILURE_TEXT = "Не удалось распознать голосовое сообщение."` в чат события (с `event_id` и тредом), ход не запускается;
  - при `voice_ingest=None` ветка не выполняется — поведение 0.12.0 байт-в-байт.
- MAX/VK наследуют `fetch_attachment -> None`, поэтому `VoiceIngest` даёт `unsupported`, а рантайм — тот же ответ и счётчик `voice_failures`.

### D7. CLI и `doctor` (отдельная задача change)

- `prokop voice transcribe <file> [--language XX] [--json]` — печатает текст; `--json` → `{"text": ...}`.
- `prokop voice say <text> | --file <path> [--format FMT] [--out PATH] [--json]` — синтез; без `--out` печатает путь/байты по контракту CLI, с `--out` пишет файл.
- Коды: `0` успех; `1` — голос выключен, не настроен, неверные аргументы/вход, `invalid`/`unsupported`; `2` — исполнение (`timeout`, `network`, `auth`, `engine`).
- `prokop doctor` показывает статус `voice` (вкл/выкл, какие направления и движки настроены, имена `token_env`, но не значения), без сетевых запросов.

### D8. Тесты без сети

- Конфигурация и ошибки — `tests/test_voice_config.py` (без сети).
- Гейтвей и Telegram `fetch_attachment` — `tests/test_gateway_voice.py`: фейковый адаптер, фейковый `voice_ingest`, `httpx.MockTransport`; проверяются успех, 404/сеть/лимит → `None`, отсутствие токена в логах, счётчик `voice_failures` и ответ, отсутствие хода, совместимость с 0.12.0 при `voice_ingest=None`.
- Движки `http`/`command` и `VoiceService` тестируются без внешней сети (локальный `MockTransport`/временные скрипты), CLI — с фейковым сервисом.
