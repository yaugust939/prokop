# cli (delta)

Новые голосовые подкоманды `voice transcribe|say`, проверка голоса в `doctor` и коды возврата для ошибок голоса.

## ADDED Requirements

### Requirement: Голосовые команды `voice transcribe|say`

CLI SHALL предоставлять подкоманду `prokop voice` с операциями `transcribe` и `say`. `voice transcribe <audio> [--json]` SHALL распознавать локальный аудиофайл и печатать текст; при `--json` вывод MUST быть валидным JSON с полями `text`, `language`, `file` и кириллицей без экранирования (`language` — `stt.language` или `voice.language`). `voice say <текст> --out <файл> [--json]` SHALL синтезировать речь в указанный файл; отсутствие `--out` MUST завершаться кодом `1`; при `--json` вывод MUST быть валидным JSON с полями `path`, `format`, `bytes`. Секция `voice` SHALL разбираться через `voice_config_from_dict`; сервис собирается через `ctx.voice_service_factory(voice_cfg, env)` или `build_voice_service(voice_cfg, env)`. Отсутствие текста/файла, неверный аргумент, выключенный голос (`voice.enabled: false`), ненастроенное направление («STT не настроен»/«TTS не настроен»), `ConfigError` и `VoiceError(invalid)` MUST завершаться кодом возврата `1`; `VoiceError` категорий `timeout`, `network`, `auth`, `engine`, `unsupported` MUST завершаться кодом `2`. Секреты и значения токенов MUST NOT выводиться в stdout, stderr и JSON.

#### Scenario: Распознавание файла
- **WHEN** голос настроен, файл существует и распознавание успешно
- **THEN** выводится текст и код возврата равен `0`

#### Scenario: Машинный вывод распознавания
- **WHEN** выполнено `prokop voice transcribe <audio> --json`
- **THEN** stdout — валидный JSON с полями `text`, `language`, `file`, кириллица сохранена

#### Scenario: Синтез с записью в файл
- **WHEN** выполнено `prokop voice say "привет" --out out.wav --json`
- **THEN** файл `out.wav` создан, код возврата равен `0`, JSON содержит `path`, `format`, `bytes`

#### Scenario: Синтез без `--out`
- **WHEN** выполнено `prokop voice say "привет"` без флага `--out`
- **THEN** выводится ошибка и код возврата равен `1`

#### Scenario: Голос выключен
- **WHEN** секция `voice` отсутствует или `enabled: false`
- **THEN** выводится «голос выключен», сетевых запросов нет, код возврата равен `1`

#### Scenario: Направление не настроено
- **WHEN** для `transcribe` не задан `stt` или для `say` не задан `tts`
- **THEN** выводится «STT не настроен»/«TTS не настроен», код возврата равен `1`

#### Scenario: Битая секция `voice`
- **WHEN** секция `voice` не проходит строгий разбор
- **THEN** выводится ошибка конфигурации, код возврата равен `1`, сервис не собирается

#### Scenario: Ошибка категории `invalid`
- **WHEN** сервис поднял `VoiceError` категории `invalid`
- **THEN** код возврата равен `1`

#### Scenario: Ошибка исполнения движка
- **WHEN** сервис поднял `VoiceError` категории `timeout`, `network`, `auth`, `engine` или `unsupported`
- **THEN** код возврата равен `2`

#### Scenario: Нет входного файла
- **WHEN** передан несуществующий файл или не передан текст для `say`
- **THEN** выводится сообщение об ошибке, код возврата равен `1`

### Requirement: Проверка голоса в `prokop doctor`

`prokop doctor` SHALL добавлять чек `voice` без обращения к сети и без запуска STT/TTS-движков: выключенный голос даёт `OK voice: выключен (voice.enabled: false)`; включённый — перечень `STT/TTS: engine (url|бинарь, язык/формат)`. Для `command` бинарь SHALL искаться по `PATH` окружения команды (`_which_in(ctx, command[0])`); не найденный бинарь MUST давать предупреждение `-- voice: предупреждение: …` с кодом `0`. Для `http` проверяются только разобранные URL, loopback и `allow_remote`, сетевой запрос MUST NOT выполняться. Битая секция `voice` MUST давать предупреждение с кодом `0`. Значения токенов и аудиоданные MUST NOT выводиться.

#### Scenario: Голос выключен
- **WHEN** выполняется `prokop doctor` без секции `voice`
- **THEN** выводится `OK voice: выключен (voice.enabled: false)`, код возврата равен `0`, сетевых запросов нет

#### Scenario: Голос включён с командным движком
- **WHEN** секция `voice` задана с `stt`/`tts` `engine: command` и бинари существуют
- **THEN** вывод показывает направления, пути бинарей, язык и формат, бинари не запускаются

#### Scenario: Бинарь команды не найден
- **WHEN** `command` указывает на отсутствующий бинарь при пустом `PATH`
- **THEN** выводится `-- voice: предупреждение: …`, код возврата равен `0`

#### Scenario: Битая секция
- **WHEN** секция `voice` не проходит разбор
- **THEN** выводится `-- voice: предупреждение: секция voice некорректна: …`, код возврата равен `0`

#### Scenario: HTTP без сети
- **WHEN** голос включён с `stt`/`tts` `engine: http` на loopback-адресах
- **THEN** вывод показывает URL, язык и формат, HTTP-клиент не создаётся и запросы не выполняются

### Requirement: Проводка голоса в рантайм гейтвея

`_build_gateway_runtime` SHALL строго разбирать секцию `voice` профиля. Если `voice.enabled` истинно и настроен `stt`, рантайм SHALL получать `voice_ingest=VoiceIngest(service)`, где сервис собран через `ctx.voice_service_factory(voice_cfg, env)` или `build_voice_service(voice_cfg, env)`; иначе `voice_ingest` MUST быть `None`. Ошибка разбора `voice` MUST поднимать `ConfigError` и в CLI `gateway run` давать код возврата `1` (как ошибка разбора `gateway`).

#### Scenario: Голос и STT настроены
- **WHEN** профиль имеет `gateway.enabled: true` и `voice.enabled: true` с `stt`
- **THEN** собранный `GatewayRuntime` имеет `voice_ingest` экземпляр `VoiceIngest`

#### Scenario: Голос не настроен
- **WHEN** секция `voice` отсутствует, выключена или не содержит `stt`
- **THEN** `GatewayRuntime.voice_ingest` равен `None`

#### Scenario: Битая секция `voice` в гейтвее
- **WHEN** секция `voice` не проходит разбор
- **THEN** `_build_gateway_runtime` поднимает `ConfigError`, а `prokop gateway run` завершается кодом `1`
