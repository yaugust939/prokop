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
    url: http://127.0.0.1:8080   # корень OpenAI-совместимого API (без / в конце)
    token_env: PROKOP_STT_TOKEN   # только имя переменной окружения
    timeout: 60
    language: ru             # опционально; перекрывает voice.language
    model: whisper-1         # опционально; поле model в запросе
  tts:
    engine: command
    command: ["piper", "--model", "ru.onnx", "--output_file", "{output}"]
    timeout: 30
    format: wav              # wav | mp3 | ogg | oga | opus | flac
    model: tts-1             # опционально (http)
    voice: alloy             # опционально (http)
```

Необязательные `language` (только `stt`), `model` (`stt`/`tts`), `voice` (только `tts`) проверяются как непустые строки; остальные ключи по-прежнему вне набора → `ConfigError`.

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

### D3. Движок `http` и сетевые ограничения (OpenAI-совместимый протокол, план G1)

- `url` обязателен, схема только `http` или `https`, хост обязателен. `url` — корень API без завершающего `/` (нормализуется `rstrip("/")`); к нему дописываются пути `/audio/transcriptions` и `/audio/speech`. Зашитых URL нет.
- `is_loopback_url(url)` истинно для `localhost`, `127.0.0.0/8`, `::1` (схема `http|https`). Не-loopback адрес отклоняется при разборе, пока не задано `voice.allow_remote: true`.
- `command` в `http` запрещён; `url` в `command` запрещён; `token_env` в `command` запрещён.
- Если задан `token_env`, значение берётся из окружения при сборке движка и уходит только заголовком `Authorization: Bearer <значение>`; в конфиг, логи и ошибки не попадает. Нет переменной — `VoiceError(auth)` с именем переменной (без значения).
- **STT HTTP (OpenAI-совместимый):** `POST {url}/audio/transcriptions`, `multipart/form-data`:
  - `file=(filename, bytes, mime)` — MIME по расширению: `.wav` → `audio/wav`, `.ogg`/`.oga`/`.opus` → `audio/ogg`, `.mp3` → `audio/mpeg`, `.m4a` → `audio/mp4`, `.flac` → `audio/flac`, иначе `application/octet-stream`;
  - поля `language` (`stt.language`, иначе `voice.language`), `response_format=json`, `model` (если задан);
  - опционально `Authorization: Bearer <token_env value>`.
  Успех — `2xx`: JSON `{"text": "..."}` (строка, обрезается по краям) либо `text/plain` как fallback для простых серверов. Битый JSON, не-словарь, отсутствие/пустота `text` → `engine`.
- **TTS HTTP (OpenAI-совместимый):** `POST {url}/audio/speech`, `Content-Type: application/json`: `{"input": text, "response_format": format}` + необязательные `model` и `voice`; опционально `Authorization`. Успех — `2xx`, тело — байты аудио. Content-type ответа: допускаются `audio/*`, `application/ogg`, `application/octet-stream` и пустой/отсутствующий; любой другой (`application/json`, `text/*` и т.п.) → `engine`. Пустое тело → `engine`.
- Таймаут запроса — `stt.timeout`/`tts.timeout`. Маппинг ошибок: `httpx.TimeoutException` → `timeout`; прочие `httpx.HTTPError` → `network`; `401/403` → `auth`; `400/404/413/415/422` → `invalid`; `408` → `timeout`; `429`, `5xx` и прочие не-2xx → `engine` (повторяется только `timeout`/`network`, `429` автоматически не ретраится).

### D4. Движок `command`

- `command` — непустой список непустых строк (argv). Строка вместо списка → `ConfigError`: shell не используется, запуск через `subprocess.Popen(argv, shell=False)`.
- Плейсхолдеры подставляются в каждый элемент argv: `{input}` — путь к временному файлу аудио (STT), `{output}` — путь к файлу результата (TTS), `{language}` — язык (`stt.language` или `voice.language`, для TTS — `voice.language`). Если в STT-команде нет `{input}`, путь к входному файлу дописывается последним аргументом.
- Для TTS плейсхолдер `{output}` обязателен при разборе конфигурации.
- Текст для TTS передаётся процессу на **stdin** в UTF-8; процесс не получает текст через argv (не светится в списке процессов).
- STT: временный файл с суффиксом расширения из `filename` (по умолчанию `.ogg`); stdout читается как UTF-8 (`errors="replace"`), обрезается по краям; пустой stdout → `engine`; ненулевой код возврата → `engine`; `OSError` запуска/нет бинаря → `unsupported`.
- TTS: результат читается из файла `{output}` после успешного завершения; файл должен существовать, быть непустым и не больше `MAX_TTS_OUTPUT_BYTES = 50 MiB`; пустой/отсутствующий/слишком большой файл → `engine`.
- Таймаут: `communicate(timeout=...)`, затем `kill_tree` из `prokop.backends.execution` (дерево процессов) → `VoiceError(timeout)`.
- Окружение дочернего процесса — только allowlist `engine_env`: `PATH, SystemRoot, COMSPEC, TEMP, TMP, HOME, USERPROFILE, LANG, LC_ALL` + `PYTHONUTF8=1`, `PYTHONIOENCODING=utf-8`; секреты и токены родителя в процесс не попадают.
- Временные файлы создаются во временном каталоге/файле и удаляются в `finally` (в том числе при ошибке и таймауте).

### D5. `VoiceService` и `VoiceIngest`

- `VoiceService` собирается из `VoiceConfig` и окружения (`build_voice_service(config, env, *, client=None)`): движки создаются только для включённого голоса (`enabled: true`) и настроенных направлений; при выключенном контуре или ненастроенном направлении сервис всё равно возвращается, а вызов метода поднимает `VoiceError(unsupported)`. Нет переменной `token_env` при сборке HTTP-движка → `VoiceError(auth)` с именем переменной.
- `transcribe_bytes(audio, filename="audio.ogg")`: проверяет непустые байты, `len <= max_bytes`, расширение из `AUDIO_EXTENSIONS` (нижний регистр); вызывает STT-движок `transcribe(audio, filename=...)`; пустой результат → `VoiceError(invalid)`. Все ошибки входа → `VoiceError(invalid)`, движок не вызывается.
- `transcribe_file(path)`: файл существует и является файлом, `stat` до чтения: `0 < size <= max_bytes`, расширение из `AUDIO_EXTENSIONS`; затем читает байты и вызывает `transcribe_bytes`. Нарушения → `VoiceError(invalid)` до чтения/вызова движка.
- `synthesize(text)`: непустой текст, `len <= 10000` символов (иначе `invalid`), вызывает TTS-движок `synthesize(text)`; пустой ответ движка → `engine`.
- `synthesize_to_file(text, out_path)`: `synthesize` + атомарная запись (временный файл в каталоге цели + `paths.replace_file`); при сбое замены старый файл сохраняется, временный удаляется.
- `VoiceIngest(service)` с методом `async ingest(adapter, event) -> str | None`: только `MessageType.AUDIO` и непустые `attachments` (иначе `None`); берёт первое вложение и вызывает `adapter.fetch_attachment(id)` (duck typing); отсутствие метода/`None` → `VoiceError(unsupported)`; пустые байты, неверное расширение и превышение `max_bytes` → `VoiceError(invalid)`; сбой загрузки адаптера → `VoiceError(network)`. Если у события есть подпись (`event.text.strip()`), результат — `caption + "\n" + transcript`, иначе `transcript`. Аудио и токены не логируются.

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

### D7. CLI, `doctor` и проводка гейтвея

- `prokop voice transcribe <audio> [--json]` — распознаёт файл, печатает текст; `--json` → `{"text", "language", "file"}` (`language` — `stt.language` или `voice.language`).
- `prokop voice say <текст> --out <файл> [--json]` — синтез в файл; `--out` обязателен (без него код `1`); `--json` → `{"path", "format", "bytes"}`.
- Сборка: `voice_config_from_dict(config.voice)` (ошибка разбора → `ConfigError`, код `1`), сервис через `ctx.voice_service_factory(voice_cfg, ctx.env)` или `build_voice_service(voice_cfg, ctx.env)`. Выключенный голос → код `1` «голос выключен (voice.enabled: false)»; ненастроенное направление → код `1` «STT не настроен» / «TTS не настроен».
- Коды: `0` успех; `1` — выключено/не настроено/ошибка аргументов/`VoiceError(invalid)`/`ConfigError`; `2` — `VoiceError` категорий `timeout`, `network`, `auth`, `engine`, `unsupported`. Тексты без секретов.
- `prokop doctor` добавляет чек `voice` без сети и без запуска движков: выключен → `OK voice: выключен (voice.enabled: false)`; включён → перечень `STT/TTS: engine (url|бинарь, язык/формат)`; для `command` бинарь ищется `_which_in(ctx, command[0])` (не найден → `-- voice: предупреждение: …`, код `0`); для `http` проверяются только разобранные URL/loopback/`allow_remote`; битая секция → предупреждение, код `0`.
- `_build_gateway_runtime` строго разбирает `voice`: при `voice.enabled` и настроенном `stt` собирает сервис (`voice_service_factory` или `build_voice_service`) и передаёт `voice_ingest=VoiceIngest(service)` в `GatewayRuntime`; иначе `voice_ingest=None`. Ошибка разбора `voice` → `ConfigError` (код `1`, как у `gateway`).

### D8. Тесты без сети

- Конфигурация и ошибки — `tests/test_voice_config.py` (без сети).
- Гейтвей и Telegram `fetch_attachment` — `tests/test_gateway_voice.py`: фейковый адаптер, фейковый `voice_ingest`, `httpx.MockTransport`; проверяются успех, 404/сеть/лимит → `None`, отсутствие токена в логах, счётчик `voice_failures` и ответ, отсутствие хода, совместимость с 0.12.0 при `voice_ingest=None`.
- Движки и сервис — `tests/test_voice_engines.py`, `tests/test_voice_service.py`, `tests/test_voice_ingest.py`: `httpx.MockTransport` для HTTP (форма multipart/JSON, статусы, таймаут, сеть, битый JSON), временные python-скрипты для command (успех, коды, таймаут <5 с, нет бинаря, инъекции в argv, allowlist env, RU round-trip), фейковые движки для сервиса и ingest.
- CLI и проводка — `tests/test_cli_voice.py` (через `voice_service_factory`, коды 1/2, JSON, 4 ветки `doctor`: выключен, фейковый command-бинарь, нет бинаря, битая секция + HTTP без клиента), `tests/test_gateway_voice_wiring.py` (`voice_ingest` / `None`, битый `voice` → код 1); существующие `test_cli.py` и `test_gateway_wiring.py` не меняются.
