# voice

Голосовой контур PROKOP: opt-in конфигурация, локальные движки `http` и `command`, категории ошибок, сервис распознавания/синтеза и приём входящего аудио из гейтвея.

## ADDED Requirements

### Requirement: Секция конфигурации `voice` и opt-in

Голосовой контур SHALL быть выключен по умолчанию: при отсутствии секции `voice` или `enabled: false` обращения к STT/TTS-движкам и сети MUST NOT выполняться, а голосовые команды CLI MUST завершаться ошибкой конфигурации. Разбор секции SHALL быть строгим: неизвестный ключ любого уровня, неверный тип секции или направления, отсутствие или недопустимое значение `engine` (допустимы только `http` и `command`), `enabled: true` без хотя бы одного из `stt`/`tts` MUST давать ошибку конфигурации `ConfigError`. Умолчания SHALL быть: `enabled=false`, `language="ru"`, `max_bytes=20971520`, `allow_remote=false`, `stt.timeout=60`, `tts.timeout=30`, `tts.format="wav"`. Поле `token_env` SHALL содержать только имя переменной окружения; значение токена MUST NOT храниться в файле конфигурации, попадать в логи или текст ошибки.

#### Scenario: Секции `voice` нет
- **WHEN** в конфигурации профиля отсутствует секция `voice`
- **THEN** голос выключен, `Config.voice` — пустой словарь, умолчания применяются без обращения к движкам

#### Scenario: `enabled: true` без направлений
- **WHEN** в секции `voice` указано `enabled: true`, но нет ни `stt`, ни `tts`
- **THEN** разбор завершается `ConfigError` с указанием, что нужен хотя бы один из `stt`/`tts`

#### Scenario: Неизвестный ключ или лишний ключ направления
- **WHEN** в секции `voice` или в `stt`/`tts` указан неизвестный ключ (например, `format` у `stt`)
- **THEN** разбор завершается `ConfigError` с именем ключа

#### Scenario: Неверный движок
- **WHEN** в направлении указан `engine` вне множества `http` и `command` или `engine` отсутствует
- **THEN** разбор завершается `ConfigError`

#### Scenario: `token_env` — не имя переменной
- **WHEN** в `token_env` передано значение, похожее на токен, или пустая строка
- **THEN** разбор завершается `ConfigError`, значение не сохраняется и не выводится

#### Scenario: Умолчания применяются
- **WHEN** задана минимальная секция с `stt` по `http` на loopback-адресе
- **THEN** `language` равен `ru`, `max_bytes` равен `20971520`, `allow_remote` ложен, `stt.timeout` равен `60`, а `tts.format` по умолчанию равен `wav`

### Requirement: Строгий разбор направлений `stt` и `tts`

Направления `stt` и `tts` SHALL разбираться по отдельным наборам ключей: `stt` допускает `engine`, `url`, `command`, `token_env`, `timeout`, `language`, `model`; `tts` допускает `engine`, `url`, `command`, `token_env`, `timeout`, `format`, `model`, `voice`. `timeout` MUST быть положительным числом, `max_bytes` — положительным целым, `language` — непустой строкой, необязательные `language`/`model`/`voice` при задании MUST быть непустыми строками. `format` SHALL входить в множество `TTS_FORMATS` (`wav`, `mp3`, `ogg`, `oga`, `opus`, `flac`). Не-словарь в секции или направлении MUST давать `ConfigError`. Адресов и движков по умолчанию подставлять MUST NOT: `http` без явного `url` — ошибка.

#### Scenario: `format` у `stt`
- **WHEN** в `stt` указан ключ `format`
- **THEN** разбор завершается `ConfigError`

#### Scenario: Неверный `timeout` или `max_bytes`
- **WHEN** `timeout` не положителен или не число, либо `max_bytes` не положителен
- **THEN** разбор завершается `ConfigError`

#### Scenario: Неподдерживаемый формат TTS
- **WHEN** `tts.format` указан значением вне `TTS_FORMATS`
- **THEN** разбор завершается `ConfigError`

### Requirement: Движок `http` и сетевые ограничения

Движок `http` SHALL требовать явный `url` со схемой `http` или `https` и непустым хостом; ключ `command` в `http` MUST быть запрещён. `url` SHALL трактоваться как корень API без завершающего `/` (нормализуется `rstrip("/")`), к которому дописываются пути OpenAI-совместимого протокола. Локальные адреса (`localhost`, `127.0.0.0/8`, `::1`) SHALL разрешаться по умолчанию; не-loopback адрес MUST отклоняться при разборе, пока явно не задано `allow_remote: true`. STT по HTTP SHALL отправлять `POST {url}/audio/transcriptions` как `multipart/form-data` с полем `file=(filename, bytes, mime)` (MIME по расширению: `wav` → `audio/wav`, `ogg`/`oga`/`opus` → `audio/ogg`, `mp3` → `audio/mpeg`, `m4a` → `audio/mp4`, `flac` → `audio/flac`, иначе `application/octet-stream`), полями `language` (`stt.language` или `voice.language`), `response_format=json` и необязательным `model`; при заданном `token_env` SHALL добавляться `Authorization: Bearer` из переменной окружения. Успешный ответ STT SHALL содержать JSON `{"text": "..."}` либо `text/plain` как fallback; битый JSON или отсутствие/пустота `text` MUST давать `engine`. TTS по HTTP SHALL отправлять `POST {url}/audio/speech` с JSON `{"input": text, "response_format": format}` и необязательными `model`/`voice`; успешный ответ SHALL содержать байты аудио с `content-type` `audio/*`, `application/ogg`, `application/octet-stream` или пустым; иной `content-type` или пустое тело MUST давать `engine`. Таймаут, сетевые ошибки и HTTP-статусы MUST отображаться в категории `VoiceError`: `httpx.TimeoutException` → `timeout`, прочие `httpx.HTTPError` → `network`, `401/403` → `auth`, `400/404/413/415/422` → `invalid`, `408` → `timeout`, `429`, `5xx` и прочие не-2xx → `engine` (автоматически повторяются только `timeout` и `network`).

#### Scenario: `url` отсутствует
- **WHEN** у `stt` указан `engine: http` без `url`
- **THEN** разбор завершается `ConfigError`

#### Scenario: Внешний адрес без разрешения
- **WHEN** `url` указывает на внешний хост, а `allow_remote` ложен
- **THEN** разбор завершается `ConfigError` с упоминанием `allow_remote`

#### Scenario: Внешний адрес с `allow_remote: true`
- **WHEN** задано `allow_remote: true` и `url` указывает на `https`-адрес внешнего хоста
- **THEN** конфигурация принимается

#### Scenario: `command` в HTTP-движке
- **WHEN** у направления с `engine: http` указан ключ `command`
- **THEN** разбор завершается `ConfigError`

#### Scenario: Loopback по умолчанию
- **WHEN** `url` указывает на `http://127.0.0.1:8080` или `http://localhost:9000`
- **THEN** конфигурация принимается без `allow_remote`, а запросы уходят на `/audio/transcriptions` или `/audio/speech`

#### Scenario: OpenAI-совместимый STT-запрос
- **WHEN** STT-движок получает аудио `voice.mp3` с заданным `model` и токеном из `token_env`
- **THEN** отправляется multipart `POST {url}/audio/transcriptions` с `file` MIME `audio/mpeg`, `language`, `response_format=json`, `model` и заголовком `Authorization: Bearer`, а из JSON-ответа возвращается поле `text`

#### Scenario: OpenAI-совместимый TTS-запрос
- **WHEN** TTS-движок получает текст «привет» и формат `mp3`
- **THEN** отправляется JSON `POST {url}/audio/speech` с `input`, `response_format=mp3` и необязательными `model`/`voice`, а ответ `audio/*` возвращается байтами

#### Scenario: Не-аудио ответ TTS
- **WHEN** TTS-сервер вернул `200` с `content-type: application/json`
- **THEN** поднимается `VoiceError` категории `engine`

#### Scenario: HTTP-ошибка авторизации
- **WHEN** STT-сервер отвечает `401`
- **THEN** сервис поднимает `VoiceError` с категорией `auth` и не повторяет запрос автоматически

#### Scenario: Битый JSON в ответе STT
- **WHEN** STT-сервер вернул `200` с `content-type: application/json` и телом не-JSON
- **THEN** поднимается `VoiceError` категории `engine`

### Requirement: Движок `command` без shell и плейсхолдеры

Движок `command` SHALL запускать процесс по argv-списку без shell (`subprocess.Popen(argv, shell=False)`): `command` MUST быть непустым списком непустых строк, строка вместо списка MUST давать `ConfigError`. Ключи `url` и `token_env` в `command` MUST быть запрещены. Плейсхолдеры `{input}`, `{language}` и `{output}` SHALL подставляться в элементы argv (посимвольно, без shell-интерпретации): метасимволы `;`, `$(...)`, пробелы и кавычки MUST доходить до процесса одним элементом argv. Для STT при отсутствии `{input}` путь к временному файлу с суффиксом расширения MUST дописываться последним аргументом; `{language}` SHALL подставляться из `stt.language` или `voice.language`. Для TTS плейсхолдер `{output}` MUST быть обязателен при разборе конфигурации, а текст TTS MUST передаваться процессу на stdin в UTF-8; временные файлы MUST удаляться в `finally`. Дочерний процесс SHALL получать только allowlist-окружение (`PATH`, `SystemRoot`, `COMSPEC`, `TEMP`, `TMP`, `HOME`, `USERPROFILE`, `LANG`, `LC_ALL` + `PYTHONUTF8=1`, `PYTHONIOENCODING=utf-8`), поэтому секреты родителя MUST NOT попадать в него. Ненулевой код возврата, пустой stdout или пустой/слишком большой (>50 MiB) файл результата MUST давать `VoiceError` категории `engine`; таймаут процесса MUST убивать дерево процессов (`kill_tree`) и давать `timeout`; `OSError` запуска MUST давать `unsupported`.

#### Scenario: Строка вместо argv
- **WHEN** `command` задан строкой `"piper --output {output}"`
- **THEN** разбор завершается `ConfigError`, shell не используется

#### Scenario: Пустой список или пустой аргумент
- **WHEN** `command` — пустой список или содержит пустую строку
- **THEN** разбор завершается `ConfigError`

#### Scenario: TTS без `{output}`
- **WHEN** у `tts` с `engine: command` в argv нет плейсхолдера `{output}`
- **THEN** разбор завершается `ConfigError`

#### Scenario: STT без `{input}`
- **WHEN** у `stt` с `engine: command` в argv нет `{input}`
- **THEN** конфигурация принимается, а путь к файлу дописывается последним аргументом при вызове

#### Scenario: Подстановка языка и текста через stdin
- **WHEN** у TTS-команды есть `{language}` и `{output}`
- **THEN** `{language}` заменяется языком из конфигурации, `{output}` — путём результата, а синтезируемый текст уходит на stdin в UTF-8

#### Scenario: Метасимволы остаются одним аргументом
- **WHEN** в argv команды есть элементы `;`, `$(echo x)`, строка с пробелом и строка с кавычкой
- **THEN** скрипт получает их ровно теми же элементами argv, shell-подстановки не выполняются

#### Scenario: Секрет родителя не попадает в процесс
- **WHEN** в окружении родителя задан секрет, а дочерний скрипт проверяет его наличие
- **THEN** секрет отсутствует в окружении процесса, а `PYTHONUTF8` и `PYTHONIOENCODING` заданы как UTF-8

#### Scenario: Таймаут команды
- **WHEN** процесс команды не завершился за `timeout` секунд
- **THEN** дерево процессов убивается через `kill_tree`, сервис поднимает `VoiceError` категории `timeout`

#### Scenario: Нет бинаря
- **WHEN** исполняемый файл команды не найден (`OSError` при запуске)
- **THEN** поднимается `VoiceError` категории `unsupported`

### Requirement: Ошибки голоса и категории

Голосовой контур SHALL представлять ошибки через `VoiceError(category, message)` с категориями `timeout`, `network`, `invalid`, `auth`, `engine`, `unsupported`. Повтор операции SHALL считаться допустимым только для категорий `timeout` и `network`; для остальных категорий `retryable` MUST быть ложным. Сообщения ошибок и предупреждений MUST NOT содержать токены, аудиобайты и текст расшифровки.

#### Scenario: Повторяемая ошибка
- **WHEN** создаётся `VoiceError` категории `timeout` или `network`
- **THEN** `retryable` истинно

#### Scenario: Неповторяемая ошибка
- **WHEN** создаётся `VoiceError` категории `invalid`, `auth`, `engine` или `unsupported`
- **THEN** `retryable` ложно, а `category` и `message` доступны у исключения

#### Scenario: Неизвестная категория
- **WHEN** в `VoiceError` передана неизвестная категория
- **THEN** поднимается ошибка значения, а не молчаливое создание объекта

### Requirement: Голосовой сервис `VoiceService`

`VoiceService` SHALL выполнять распознавание речи (`transcribe_bytes`, `transcribe_file`) и синтез (`synthesize`, `synthesize_to_file`) по включённой конфигурации `voice`; сборка — `build_voice_service(config, env, *, client=None)` из `VoiceConfig`. Распознавание MUST отклонять пустые байты, аудио больше `max_bytes`, файл с расширением вне `AUDIO_EXTENSIONS` и отсутствующий/пустой файл ошибкой `VoiceError(invalid)` без вызова движка; для `transcribe_file` размер MUST проверяться по `stat` до чтения; язык по умолчанию SHALL браться из `stt.language` или `voice.language` (приоритет `ru`). Синтез MUST отклонять пустой текст, текст длиннее 10000 символов и формат вне `TTS_FORMATS` ошибкой `VoiceError(invalid)`; `synthesize_to_file` SHALL писать результат атомарно (временный файл + `paths.replace_file`), при сбое замены старый файл MUST сохраняться, а временный MUST удаляться. При выключенном голосе или отсутствии нужного направления вызов метода MUST завершаться `VoiceError(unsupported)` без обращения к сети, при этом фабрика `build_voice_service` MUST возвращать сервис, а не падать. Токены из `token_env` SHALL читаться только из окружения и MUST NOT попадать в логи и исключения; отсутствие переменной при сборке HTTP-движка MUST давать `VoiceError(auth)` с именем переменной.

#### Scenario: Распознавание аудио
- **WHEN** голос включён, файл имеет допустимое расширение и размер в пределах `max_bytes`, движок вернул текст
- **THEN** `transcribe_bytes`/`transcribe_file` возвращает непустой текст распознавания

#### Scenario: Слишком большой файл
- **WHEN** размер аудио превышает `max_bytes` (для файла — по `stat` до чтения)
- **THEN** поднимается `VoiceError` категории `invalid`, файл не читается и движок не вызывается

#### Scenario: Неподдерживаемое расширение
- **WHEN** расширение файла отсутствует в `AUDIO_EXTENSIONS`
- **THEN** поднимается `VoiceError` категории `invalid` без вызова движка

#### Scenario: Пустой текст или слишком длинный
- **WHEN** `synthesize` вызван с пустым/пробельным текстом или текстом длиннее 10000 символов
- **THEN** поднимается `VoiceError` категории `invalid`, движок не вызывается

#### Scenario: Синтез с записью в файл
- **WHEN** `synthesize_to_file` вызван с допустимым текстом и путём `out_path`
- **THEN** файл `out_path` содержит байты синтеза, временных файлов в каталоге не остаётся, а при сбое замены старый файл сохраняется

#### Scenario: Голос выключен
- **WHEN** `voice.enabled` ложно или направление не настроено
- **THEN** методы сервиса поднимают `VoiceError` категории `unsupported` без сетевых запросов

#### Scenario: Нет переменной токена
- **WHEN** HTTP-движок собирается с `token_env`, а переменная окружения не задана
- **THEN** поднимается `VoiceError` категории `auth` с именем переменной, значение токена не выводится

### Requirement: Приём входящего голоса `VoiceIngest`

`VoiceIngest` SHALL принимать входящее аудиособытие гейтвея: реагировать только на `MessageType.AUDIO` с непустыми `attachments` (иначе возвращать `None`), брать первое вложение, скачивать его через `adapter.fetch_attachment` (duck typing), проверять размер и расширение и возвращать текст расшифровки через `VoiceService.transcribe_bytes`. Если у события есть подпись (`event.text.strip()`), результат MUST быть `caption + "\n" + transcript`, иначе — `transcript`. Если адаптер не поддерживает загрузку вложений (`fetch_attachment` вернул `None` или отсутствует), MUST подниматься `VoiceError` категории `unsupported`; пустые байты, неверное расширение и превышение `max_bytes` — `VoiceError(invalid)`; сбой вызова адаптера — `VoiceError(network)`. Пустой результат распознавания MUST давать `VoiceError(invalid)`. Содержимое аудио, текст ошибки адаптера и токены MUST NOT попадать в логи и тексты ошибок.

#### Scenario: Голосовое сообщение Telegram
- **WHEN** событие `AUDIO` с вложением `file_id` приходит от адаптера, который вернул `FetchedAttachment`
- **THEN** `ingest` возвращает текст расшифровки для замены текста события

#### Scenario: Подпись перед расшифровкой
- **WHEN** у аудиособытия есть подпись «подпись» и расшифровка «транскрипт»
- **THEN** `ingest` возвращает `"подпись\nтранскрипт"` (подпись, перевод строки, транскрипт)

#### Scenario: Адаптер без загрузки вложений
- **WHEN** `adapter.fetch_attachment` вернул `None` (MAX, VK или заглушка контракта) или метод отсутствует
- **THEN** поднимается `VoiceError` категории `unsupported`

#### Scenario: Пустые вложения или не аудио
- **WHEN** событие не является `AUDIO` или `attachments` пуст
- **THEN** `ingest` возвращает `None`, адаптер не вызывается

#### Scenario: Превышен предел размера
- **WHEN** скачанное вложение больше `max_bytes`
- **THEN** поднимается `VoiceError` категории `invalid`, распознавание не вызывается

#### Scenario: Пустой транскрипт
- **WHEN** движок распознавания вернул пустую строку
- **THEN** поднимается `VoiceError` категории `invalid`
