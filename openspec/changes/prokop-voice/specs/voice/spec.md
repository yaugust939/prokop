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

Направления `stt` и `tts` SHALL разбираться по отдельным наборам ключей: `stt` допускает `engine`, `url`, `command`, `token_env`, `timeout`; `tts` дополнительно допускает только `format`. `timeout` MUST быть положительным числом, `max_bytes` — положительным целым, `language` — непустой строкой. `format` SHALL входить в множество `TTS_FORMATS` (`wav`, `mp3`, `ogg`, `oga`, `opus`, `flac`). Не-словарь в секции или направлении MUST давать `ConfigError`. Адресов и движков по умолчанию подставлять MUST NOT: `http` без явного `url` — ошибка.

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

Движок `http` SHALL требовать явный `url` со схемой `http` или `https` и непустым хостом; ключ `command` в `http` MUST быть запрещён. Локальные адреса (`localhost`, `127.0.0.0/8`, `::1`) SHALL разрешаться по умолчанию; не-loopback адрес MUST отклоняться при разборе, пока явно не задано `allow_remote: true`. STT по HTTP SHALL отправлять `POST` на `url` с байтами аудио, заголовками `Content-Type: application/octet-stream` и `X-Voice-Language`, а при заданном `token_env` — с `Authorization: Bearer` из переменной окружения; успешный ответ SHALL содержать текст в JSON-поле `text` или в теле `text/plain`. TTS по HTTP SHALL отправлять `POST` с текстом в UTF-8, заголовками `Content-Type: text/plain; charset=utf-8`, `X-Voice-Language` и `X-Voice-Format`, а успешный ответ SHALL содержать байты аудио. Сетевые ошибки, таймаут и HTTP-статусы MUST отображаться в категории `VoiceError`: таймаут — `timeout`, сеть — `network`, `401/403` — `auth`, `400/404/413/415/422` — `invalid`, прочие не-2xx — `engine`.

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
- **WHEN** `url` указывает на `http://127.0.0.1:8080/transcribe` или `http://localhost:9000/say`
- **THEN** конфигурация принимается без `allow_remote`

#### Scenario: HTTP-ошибка авторизации
- **WHEN** STT-сервер отвечает `401`
- **THEN** сервис поднимает `VoiceError` с категорией `auth` и не повторяет запрос автоматически

### Requirement: Движок `command` без shell и плейсхолдеры

Движок `command` SHALL запускать процесс по argv-списку без shell: `command` MUST быть непустым списком непустых строк, строка вместо списка MUST давать `ConfigError`. Ключи `url` и `token_env` в `command` MUST быть запрещены. Плейсхолдеры `{input}`, `{language}` и `{output}` SHALL подставляться в элементы argv (посимвольно, без shell-интерпретации). Для STT при отсутствии `{input}` путь к входному файлу MUST дописываться последним аргументом; `{language}` SHALL подставляться из `voice.language`. Для TTS плейсхолдер `{output}` MUST быть обязателен при разборе конфигурации, а текст TTS MUST передаваться процессу на stdin в UTF-8. Ненулевой код возврата или таймаут процесса MUST давать `VoiceError` категории `engine` или `timeout` соответственно.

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

#### Scenario: Таймаут команды
- **WHEN** процесс команды не завершился за `timeout` секунд
- **THEN** процесс завершается, сервис поднимает `VoiceError` категории `timeout`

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

`VoiceService` SHALL выполнять распознавание речи (`transcribe`) и синтез (`synthesize`) по включённой конфигурации `voice`. Распознавание MUST отклонять пустые байты, аудио больше `max_bytes` и файлы с расширением вне `AUDIO_EXTENSIONS`; язык по умолчанию SHALL браться из `voice.language` (приоритет `ru`). Синтез MUST отклонять пустой текст и формат вне `TTS_FORMATS`; при заданном пути результат SHALL записываться в файл атомарно. При выключенном голосе или отсутствии нужного направления вызов MUST завершаться `VoiceError` без обращения к сети. Токены из `token_env` SHALL читаться только из окружения и MUST NOT попадать в логи и исключения.

#### Scenario: Распознавание аудио
- **WHEN** голос включён, файл имеет допустимое расширение и размер в пределах `max_bytes`, движок вернул текст
- **THEN** `transcribe` возвращает непустой текст распознавания

#### Scenario: Слишком большой файл
- **WHEN** размер аудио превышает `max_bytes`
- **THEN** поднимается `VoiceError` категории `invalid`, движок не вызывается

#### Scenario: Неподдерживаемое расширение
- **WHEN** расширение файла отсутствует в `AUDIO_EXTENSIONS`
- **THEN** поднимается `VoiceError` категории `unsupported` или `invalid` без вызова движка

#### Scenario: Синтез с записью в файл
- **WHEN** `synthesize` вызван с допустимым текстом, форматом и путём `out_path`
- **THEN** возвращаются байты аудио, а файл `out_path` содержит тот же результат

#### Scenario: Голос выключен
- **WHEN** `voice.enabled` ложно и вызывается `transcribe` или `synthesize`
- **THEN** поднимается `VoiceError` категории `invalid` без сетевых запросов

### Requirement: Приём входящего голоса `VoiceIngest`

`VoiceIngest` SHALL принимать входящее аудиособытие гейтвея: брать первое вложение из `event.attachments`, скачивать его через `adapter.fetch_attachment`, проверять размер и расширение и возвращать текст расшифровки через `VoiceService.transcribe`. Если адаптер не поддерживает загрузку вложений (`fetch_attachment` вернул `None` или отсутствует), MUST подниматься `VoiceError` категории `unsupported`. Пустой результат распознавания MUST давать `VoiceError` категории `invalid`. Содержимое аудио и токены MUST NOT попадать в логи и тексты ошибок.

#### Scenario: Голосовое сообщение Telegram
- **WHEN** событие `AUDIO` с вложением `file_id` приходит от адаптера, который вернул `FetchedAttachment`
- **THEN** `ingest` возвращает текст расшифровки для замены текста события

#### Scenario: Адаптер без загрузки вложений
- **WHEN** `adapter.fetch_attachment` вернул `None` (MAX, VK или заглушка контракта)
- **THEN** поднимается `VoiceError` категории `unsupported`

#### Scenario: Превышен предел размера
- **WHEN** скачанное вложение больше `max_bytes`
- **THEN** поднимается `VoiceError` категории `invalid`, распознавание не вызывается

#### Scenario: Пустой транскрипт
- **WHEN** движок распознавания вернул пустую строку
- **THEN** поднимается `VoiceError` категории `invalid`
