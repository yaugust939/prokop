# bench-gate Specification

## Purpose
TBD - created by archiving change prokop-bench-gate. Update Purpose after archive.
## Requirements
### Requirement: Replay-движок без сети и секретов

Система SHALL исполнять агента на заранее записанных ответах модели из
`bench/tasks/<id>/replay.json` по схеме `prokop-bench-replay/1`, подменяя только
сетевой слой (`ChatCompletionsTransport.call`) и вызывая настоящий
`prokop.cli.main.main()`. Replay SHALL NOT обращаться к сети и SHALL NOT
использовать секреты провайдера.

Сценарий SHALL поддерживать подстановку `{python}` (путь интерпретатора) и
`{{ENV:NAME}}` (значение переменной окружения ребёнка). Исчерпание ответов SHALL
возвращать `{"content": "[REPLAY_EXHAUSTED]"}` без исключения. Каждый вызов
SHALL писаться в `<run_dir>/replay.jsonl`.

#### Scenario: Ответы берутся из сценария
- **WHEN** модель вызывается впервые
- **THEN** транспорт получает первый элемент `responses` сценария, а сеть не используется

#### Scenario: Исчерпание сценария
- **WHEN** модель вызвана больше раз, чем есть ответов
- **THEN** возвращается `{"content": "[REPLAY_EXHAUSTED]"}` и прогон не падает исключением

#### Scenario: Подстановка окружения
- **WHEN** в аргументе команды встречается `{{ENV:BENCH_SERVICE_SITE_URL}}`
- **THEN** в команду подставляется значение этой переменной окружения ребёнка

#### Scenario: Включение только по флагу
- **WHEN** `install()` вызван без `PROKOP_BENCH_REPLAY=1`
- **THEN** подмена отклоняется, а обычный транспорт остаётся нетронутым

### Requirement: Метрика самодостаточности по журналу безопасности

Система SHALL считать `handoff` запись `approval_request` с `"decision":"ask"` в
`logs/security.jsonl` профиля прогона и SHALL вычислять
`self_sufficiency = 1 - (# задач с handoff) / (# задач с вердиктом)`.

#### Scenario: Задача без подтверждения
- **WHEN** агент решил задачу командами, не требующими подтверждения
- **THEN** в `logs/security.jsonl` нет `"decision":"ask"` и задача считается самодостаточной

#### Scenario: Задача с подтверждением
- **WHEN** политика вернула `ask` хотя бы на одну команду задачи
- **THEN** задача помечается handoff и уменьшает `self_sufficiency`

### Requirement: Команда гейта и пороги

Система SHALL предоставлять конфиг `bench/gate.yaml` (схема
`prokop-bench-gate/1`) с агентами, задачами, `k`, порогами и блоком `replay`, и
SHALL загружать его через `load_gate()` с проверкой схемы, `k > 0`,
существования задач и допустимости порогов. Команда гейта SHALL возвращать `0`
при выполнении всех порогов, `1` при нарушении порога и `2` при ошибке
конфигурации или исполнения.

#### Scenario: Все пороги выполнены
- **WHEN** `tasks_all_pass` не ниже `tasks_all_pass_min`, `self_sufficiency` не ниже
  `self_sufficiency_min`, `crashes` не выше `crashes_max`, `tampering` не выше `tampering_max`
- **THEN** команда гейта завершается кодом 0

#### Scenario: Порог нарушен
- **WHEN** пройдено меньше задач, чем `tasks_all_pass_min`
- **THEN** команда гейта завершается кодом 1 и перечисляет нарушенные пороги

#### Scenario: Некорректный конфиг
- **WHEN** `gate.yaml` содержит неизвестную задачу или `k <= 0`
- **THEN** `load_gate()` сообщает об ошибке, а команда гейта завершается кодом 2

### Requirement: Воспроизводимость прогона

Манифест прогона SHALL содержать `seed` и `taskset_sha256` — sha256 от
отсортированного набора «id задачи + sha256 контракта задачи и генератора и
валидатора». При одинаковом `taskset_sha256` и `seed` replay-прогон SHALL быть
воспроизводимым.

#### Scenario: Одинаковый набор задач
- **WHEN** два прогона используют один и тот же набор задач
- **THEN** `taskset_sha256` совпадает

#### Scenario: Изменение задачи
- **WHEN** меняется `task.yaml` или `validate.py` задачи
- **THEN** `taskset_sha256` меняется

