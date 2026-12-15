# turn-trace Specification

## Purpose
TBD - created by archiving change prokop-resilience. Update Purpose after archive.
## Requirements
### Requirement: Opt-in включение трассы

Трасса SHALL быть выключена по умолчанию (`trace.enabled: false`). Без секции `trace` каталог `~/.prokop/<профиль>/traces/` MUST NOT создаваться, запись не ведётся, побочных эффектов нет. При `trace.enabled: true` режим захвата по умолчанию — `capture: redacted`; допустимые режимы `metadata|redacted|full`. Неизвестный ключ секции, неверный режим захвата или неположительные `retention_days`/`max_mb`/`max_value_bytes` MUST давать `ConfigError`.

#### Scenario: Секции trace нет
- **WHEN** в конфигурации профиля отсутствует секция `trace`
- **THEN** каталог `traces/` не создаётся, трасса не пишется, `usage.trace_path` равен `null`

#### Scenario: Трасса включена без capture
- **WHEN** задано только `trace.enabled: true`
- **THEN** используется `capture: redacted`

#### Scenario: Неверный режим захвата
- **WHEN** `trace.capture` равен значению вне `metadata|redacted|full`
- **THEN** разбор конфигурации завершается `ConfigError`

### Requirement: Схема событий трассы

Ядро SHALL записывать трассу хода как JSONL-файл `~/.prokop/<профиль>/traces/<session_id>.jsonl` (только при включённой трассе); каждая строка SHALL содержать поля `v`, `ts`, `session_id`, `turn_id`, `parent_turn_id`, `depth`, `seq`, `type`. Типы событий: `turn_start`, `model_call`, `retry`, `provider_switch`, `tool_call`, `compression`, `hook_error`, `turn_end`.

#### Scenario: Полный ход
- **WHEN** завершён ход с двумя вызовами модели и одним инструментом при `trace.enabled: true`
- **THEN** в трассе есть `turn_start`, два `model_call`, один `tool_call` и `turn_end`, а `seq` строго возрастает

#### Scenario: Версия схемы
- **WHEN** читатель встречает значение `v`, которое он не поддерживает
- **THEN** он сообщает об этом явно и не интерпретирует события молча

#### Scenario: Итоги хода
- **WHEN** ход завершён
- **THEN** `turn_end` содержит статус (`ok`, `failed`, `aborted`, `budget`), число итераций, `wall_s`, суммарные токены, число вызовов инструментов, ретраев и переключений

### Requirement: События вызова модели и инструментов

`model_call` SHALL содержать `provider`, `model`, `key_id`, `attempt`, `latency_ms`, `tokens_in`, `tokens_out`, `finish_reason`, `error_category`; при `trace.capture: full` `model_call` дополнительно содержит словарь `response` (`content`, `tool_calls`, `reasoning`, `finish_reason`, токены, `model`, `provider`, `usage_present`) для `ReplayTransport` (секреты маскируются на записи). `tool_call` SHALL содержать имя инструмента, решение слоя безопасности, длительность, исход (`ok`, `error`, `denied`), размер и sha256 результата и ссылку на сообщение; в 0.14 ссылка `message_id`/`message_ref` — позиция (индекс) сообщения в истории хода `AgentTurn`, стабильный идентификатор записи `SessionStore` не вводится.

#### Scenario: Отказ политики
- **WHEN** слой безопасности запретил вызов инструмента
- **THEN** `tool_call` имеет исход `denied` и содержит решение политики

#### Scenario: Токены недоступны
- **WHEN** провайдер не вернул статистику использования (`usage_present == False`)
- **THEN** в событии `model_call` трассы `tokens_in` и `tokens_out` равны `null`, а не нулю (в `ModelResponse` — `0` + `usage_present=False`)

### Requirement: Запись не влияет на ход

Запись трассы SHALL быть append-only с сбросом буфера после каждого события; ошибка записи SHALL NOT прерывать ход и SHALL увеличивать счётчик `trace_write_errors`.

#### Scenario: Диск недоступен
- **WHEN** запись в каталог трасс невозможна
- **THEN** ход завершается успешно, ошибка записана в лог процесса

#### Scenario: Трассировка выключена
- **WHEN** `trace.enabled: false` (значение по умолчанию)
- **THEN** накладных расходов на запись нет, каталог `traces/` не создаётся, поведение хода прежнее

### Requirement: Режимы захвата

Конфигурация SHALL поддерживать `trace.capture`: `metadata` (без аргументов и текстов), `redacted` (по умолчанию при включении: значения усечены, секреты вырезаны) и `full` (полные тексты, включается явно).

#### Scenario: Режим по умолчанию
- **WHEN** `trace.enabled: true`, а `trace.capture` не задан
- **THEN** используется `redacted`

#### Scenario: Только метаданные
- **WHEN** задан `metadata`
- **THEN** в трассе нет аргументов инструментов, текстов сообщений и результатов, остаются имена, исходы, размеры и хэши

### Requirement: Редакция секретов на записи

Редакция SHALL применяться при записи, а не при чтении. Значения известных переменных ключей, шаблоны токенов (`sk-...`, `Bearer ...`, содержимое `Authorization`) и значения полей с именами `*key*`, `*token*`, `*secret*`, `password` SHALL заменяться на `***`.

#### Scenario: Ключ в аргументах инструмента
- **WHEN** инструмент вызван с аргументом, содержащим значение подставленного тестового ключа
- **THEN** в файле трассы это значение отсутствует в любом режиме, включая `full`

#### Scenario: Ключ в тексте ответа
- **WHEN** итоговый ответ содержит значение подставленного ключа
- **THEN** в трассе стоит `***`

### Requirement: Усечение больших значений

В режиме `redacted` значения длиннее порога `trace.max_value_bytes` (по умолчанию 2048) SHALL записываться усечёнными вместе с длиной и sha256 полного значения.

#### Scenario: Большой результат инструмента
- **WHEN** результат инструмента занимает 1 МБ
- **THEN** в трассе его начало и конец в пределах порога, а также длина и sha256; полный текст остаётся только в хранилище сессий

### Requirement: Ретеншн

При включённой трассе ядро SHALL удалять трассы старше `trace.retention_days` (по умолчанию 30) и при превышении `trace.max_mb` (по умолчанию 500) удалять самые старые файлы; очистка SHALL выполняться при старте процесса, в гейтвее дополнительно раз в сутки. Без включённой трассы чистка не создаёт каталог `traces/`.

#### Scenario: Превышение размера
- **WHEN** суммарный размер трасс превышает лимит
- **THEN** удаляются самые старые файлы до укладывания в лимит, активная сессия не затрагивается

### Requirement: Подагенты в трассе

События хода подагента SHALL содержать `parent_turn_id` и `depth`, а ход родителя SHALL ссылаться на дочерние ходы.

#### Scenario: Ход с делегированием
- **WHEN** оркестратор запускает двух подагентов
- **THEN** события подагентов имеют `depth` на единицу больше, `parent_turn_id` указывает на ход оркестратора

### Requirement: Просмотр и экспорт трассы

`prokop trace show <session>` SHALL выводить читаемую хронологию с фильтрами по ходу и типу; `prokop trace export <session> --format jsonl|md` SHALL выгружать трассу. Локальные команды SHALL работать без ключа и сети и поддерживать `--json`.

#### Scenario: Фильтр по типу
- **WHEN** запущено `prokop trace show <session> --type tool_call`
- **THEN** выводятся только события инструментов в порядке `seq`

#### Scenario: Сессия без трассы
- **WHEN** трассы для сессии нет
- **THEN** команда завершается кодом 1 с понятным сообщением

### Requirement: Сводка использования в результате хода

`prokop turn --json` SHALL включать блок `usage` с полями `iterations`, `tool_calls`, `tokens_in`, `tokens_out`, `retries`, `provider_switches`, `wall_s`, `trace_path`. Поля `retries`, `provider_switches`, `trace_path` SHALL присутствовать всегда (`0`, `0`, `null` без новых секций). Старые поля `usage.tokens_in`/`usage.tokens_out` SHALL оставаться целыми числами в контракте 0.13.0 (`0` без статистики провайдера) — решение владельца: не менять старые поля `usage`; недоступные токены отображаются как `null` только в событии `model_call` трассы. Добавление блока SHALL NOT ломать существующих потребителей вывода. Без новых секций запросы к модели байт-идентичны, побочных эффектов нет.

#### Scenario: Потребитель бенчмарка
- **WHEN** адаптер `prokop` в бенчмарке читает вывод хода
- **THEN** он получает итерации, токены и число вызовов инструментов из блока `usage`, а также `retries`, `provider_switches`, `trace_path`

#### Scenario: Старый потребитель
- **WHEN** скрипт читает только прежние поля вывода (`response`, `model`, `provider`, `api_calls`) и прежние поля `usage`
- **THEN** его поведение не меняется

#### Scenario: Новых секций нет
- **WHEN** секции `providers`, `trace`, `hooks` отсутствуют
- **THEN** `usage.retries == 0`, `usage.provider_switches == 0`, `usage.trace_path is null`

### Requirement: Воспроизведение для тестов

При `trace.capture: full` трасса SHALL содержать достаточно данных для `ReplayTransport`, воспроизводящего записанные ответы модели в тестах цикла; в режимах `metadata` и `redacted` воспроизведение SHALL отклоняться с явным сообщением.

#### Scenario: Воспроизведение хода
- **WHEN** `ReplayTransport` получает трассу с полным захватом
- **THEN** цикл хода проходит те же итерации и приходит к тому же итоговому ответу без обращения к сети

#### Scenario: Недостаточный захват
- **WHEN** передана трасса в режиме `redacted`
- **THEN** `ReplayTransport` отказывается запускаться и указывает, что нужен `trace.capture: full`

