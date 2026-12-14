# Tasks: prokop-voice

Задачи 1–6 выполнены в ветке `feat/voice` (версия 0.13.0). Задача 7 — архив change (не входит в эту волну).

## 1. OpenSpec change `prokop-voice`

- [x] 1.1 Создать `openspec/changes/prokop-voice/{.openspec.yaml, proposal.md, design.md, tasks.md}` с Non-Goals (ответ голосом в мессенджерах, MAX/VK загрузка аудио, микрофон/стриминг, облачные движки по умолчанию, новые зависимости)
- [x] 1.2 Дельта `specs/voice/spec.md`: новая capability (opt-in, строгий конфиг, loopback/`allow_remote`, движки http/command, ошибки/категории, `VoiceService`, `VoiceIngest`)
- [x] 1.3 Дельты `specs/cli/spec.md` (`voice transcribe|say`, `doctor`, коды) и `specs/gateway/spec.md` (seam `fetch_attachment`, AUDIO → транскрипт, ошибка → ответ и счётчик, без `voice_ingest` поведение 0.12.0)
- [x] 1.4 Проверить `openspec validate prokop-voice --strict` и `openspec validate --all --strict` (0 failed)

## 2. Конфигурация `voice` и ошибки

- [x] 2.1 `src/prokop/voice/errors.py`: `VoiceErrorCategory` (`timeout|network|invalid|auth|engine|unsupported`), `VoiceError(category, message)`, `retryable` только для `timeout`/`network`
- [x] 2.2 `src/prokop/voice/config.py`: `SttConfig`, `TtsConfig`, `VoiceConfig`, `voice_config_from_dict(data)`, `is_loopback_url(url)`, `AUDIO_EXTENSIONS`, `TTS_FORMATS`; умолчания `enabled=false`, `language="ru"`, `max_bytes=20971520`, `stt.timeout=60`, `tts.timeout=30`, `tts.format="wav"`, `allow_remote=false`
- [x] 2.3 Строгие правила: неизвестный ключ любого уровня → `ConfigError`; лишние для направления ключи → `ConfigError`; `engine` обязателен ∈ `{http, command}`; `enabled: true` требует `stt`/`tts`; `http` — `url` (`http|https`), не-loopback только с `allow_remote: true`, `command` запрещён; `command` — непустой список непустых строк (строка → `ConfigError`), `url`/`token_env` запрещены, TTS `{output}` обязателен; `token_env` — только имя переменной; дефолтных URL нет
- [x] 2.4 `src/prokop/voice/__init__.py`: экспорты пакета
- [x] 2.5 `src/prokop/config.py`: поле `Config.voice: dict[str, Any]`, `_parse_voice` (не-dict → `ConfigError`), `to_dict()["voice"] == {}` при пустой секции
- [x] 2.6 `src/tests/test_voice_config.py`: все правила разбора, ошибки, loopback, `Config.from_dict({})`, `voice: "да"` → `ConfigError`

## 3. Шов гейтвея

- [x] 3.1 `src/prokop/gateway/adapters.py`: `FetchedAttachment(data, filename, content_type=None)`; необязательный `PlatformAdapter.fetch_attachment(attachment) -> Optional[FetchedAttachment]` по умолчанию `None` (аддитивно)
- [x] 3.2 `src/prokop/gateway/telegram.py`: `fetch_attachment` — `getFile`, GET `{base_url}/file/bot{token}/{file_path}`, лимит `MAX_ATTACHMENT_BYTES = 20 MiB`, `filename` из `file_path`, ошибки/сеть/превышение → `None` + warning без токена
- [x] 3.3 `src/prokop/gateway/runtime.py`: `voice_ingest=None`; в `_process` после `_typing` для `MessageType.AUDIO` с вложениями — транскрипт через `replace(event, text=...)`; при исключении — warning (класс/категория, без аудио), `state.bump("voice_failures")`, ответ `VOICE_FAILURE_TEXT`, ход не запускается; без `voice_ingest` — поведение 0.12.0
- [x] 3.4 `src/tests/test_gateway_voice.py`: фейковый адаптер/`voice_ingest`, Telegram `fetch_attachment` через `MockTransport` (успех, 404/сеть/лимит → `None`, токен не в логах), ошибка ingest → ответ + `voice_failures == 1` + `run_turn` не вызван, `voice_ingest=None` — как 0.12.0
- [x] 3.5 Прогон `tests/test_voice_config.py tests/test_gateway_voice.py tests/test_telegram_adapter.py tests/test_gateway_runtime.py tests/test_gateway.py` и полного набора `tests` без сети

## 4. Движки, `VoiceService`, `VoiceIngest`

- [x] 4.1 `src/prokop/voice/engines.py`: HTTP OpenAI-совместимый движок STT/TTS (`POST {url}/audio/transcriptions` multipart, `POST {url}/audio/speech` JSON, `url.rstrip("/")`, таймауты, маппинг ошибок), без зашитых URL; `Authorization: Bearer` из `token_env` только при заданной переменной; `language`/`model`/`voice` опционально
- [x] 4.2 `src/prokop/voice/engines.py`: command-движок (`subprocess.Popen(argv, shell=False)`; `{input}`/`{language}`/`{output}` по элементу argv; STT без `{input}` — путь последним аргументом; TTS текст на stdin UTF-8; `kill_tree` по таймауту; `OSError` → `unsupported`; allowlist `engine_env`; `MAX_TTS_OUTPUT_BYTES = 50 MiB`; чистка временных файлов)
- [x] 4.3 `src/prokop/voice/service.py`: `VoiceService` — `transcribe_bytes`/`transcribe_file` (stat до чтения), `synthesize`/`synthesize_to_file` (атомарная запись), лимиты/расширения/длина текста, ошибки входа → `invalid`, ненастроенное направление → `unsupported`, `build_voice_service`
- [x] 4.4 `src/prokop/voice/ingest.py`: `VoiceIngest.ingest(adapter, event)` — только `AUDIO` с вложениями, `adapter.fetch_attachment`, `None` → `unsupported`, проверка размера/расширения, подпись `caption + "\n" + transcript`
- [x] 4.5 Тесты движков/сервиса/ingest без сети (`tests/test_voice_engines.py`, `tests/test_voice_service.py`, `tests/test_voice_ingest.py`): `MockTransport`, временные python-скрипты, фейковый адаптер
- [x] 4.6 Правка протокола: HTTP STT/TTS привести к OpenAI-совместимому плану G1 (`design.md` D3, `specs/voice/spec.md`)

## 5. CLI и `doctor` + проводка gateway

- [x] 5.1 `prokop voice transcribe <audio> [--json]` и `prokop voice say <текст> --out <файл> [--json]`; JSON `{"text","language","file"}` и `{"path","format","bytes"}`; коды: 1 для выключенного/не настроенного/`ConfigError`/`invalid`, 2 для `timeout|network|auth|engine|unsupported`
- [x] 5.2 `prokop doctor`: чек `voice` без сети и без запуска движков (выключен — OK; command — поиск бинаря `_which_in`; HTTP — только разобранные URL; битая секция — предупреждение, код 0)
- [x] 5.3 `_build_gateway_runtime`: строгий разбор `voice`; при `voice.enabled` + `stt` передаётся `voice_ingest=VoiceIngest(service)`, иначе `None`; ошибка разбора — `ConfigError` (код 1)
- [x] 5.4 Тесты `tests/test_cli_voice.py`, `tests/test_gateway_voice_wiring.py` (фейковый сервис/фабрика, без сети); `tests/test_cli.py` и `tests/test_gateway_wiring.py` не изменены и зелёные

## 6. Версия 0.13.0 и документация

- [x] 6.1 Версия 0.13.0 в `src/prokop/__init__.py` и `src/pyproject.toml`
- [x] 6.2 `CHANGELOG.md` `[0.13.0]`: возможности голоса, факт тестов, ограничения
- [x] 6.3 `docs/GUIDE.md` — раздел «Голос (STT/TTS, opt-in)»: YAML, http/command, протокол, команды, `doctor`, коды, ограничения
- [x] 6.4 `docs/EVOLUTION.md`, `docs/PRODUCT_SPEC.md`, `docs/ROADMAP.md`, `BACKLOG.md`, `docs/PARITY.md`, `README.md`, `docs/FAQ.md` — голос 0.13.0 и актуальные цифры тестов (2563 passed)

## 7. Архив

- [ ] 7.1 Архивировать change `prokop-voice` после приёмки (не входит в волну 5–6)
