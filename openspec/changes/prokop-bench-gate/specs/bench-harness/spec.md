# bench-harness

Запуск прогонов бенчмарка: изоляция, проверка результата, адаптеры агентов, равные условия, таймауты по агентам, повторы, многофазные задачи.

## ADDED Requirements

### Requirement: Адаптер prokop на replay-транспорте

Адаптер `prokop` SHALL исполнять настоящий `prokop.cli.main.main()` отдельным процессом в чистом профиле, подменяя только сетевой слой (`ChatCompletionsTransport.call`) replay-сценарием. Окружение ребёнка SHALL не содержать переменных с секретами (`*_API_KEY`, `*_TOKEN`, `*_SECRET`, `*_PASSWORD`, `*_PASS`, `AWS_ACCESS_KEY_ID`, `AZURE_*`) и SHALL задавать `PROKOP_HOME`, `PROKOP_PROFILE`, `PROKOP_WORKSPACE`, `PROKOP_BENCH_REPLAY=1`, `BENCH_REPLAY_SCRIPT`, `BENCH_REPLAY_JOURNAL`, `BENCH_MODEL_KEY`.

`run` SHALL возвращать `exit_code`, `stdout`, `stderr`, `wall_s`, `usage`, `iterations`, `tool_calls`, `trace_path`, `approvals`, `denials`, `replay_calls`, `crashed`. Запись результата SHALL содержать поля `approvals`, `denials`, `replay`, `self_sufficiency`, `crash`. Ошибка конфигурации replay (код 2) SHALL NOT считаться `crash`.

#### Scenario: Replay без сети
- **WHEN** адаптер `prokop` исполняет задачу с `replay.json`
- **THEN** сеть не используется, а результат определяется сценарием и валидатором

#### Scenario: Секреты не утекают ребёнку
- **WHEN** в окружении есть `DEEPSEEK_API_KEY`, `GITHUB_TOKEN`, `DB_PASSWORD`, `AWS_ACCESS_KEY_ID`, `AZURE_CLIENT_SECRET`
- **THEN** ни одна из этих переменных не попадает в окружение процесса агента

#### Scenario: Аварийное завершение
- **WHEN** процесс агента завершился кодом 1
- **THEN** запись содержит `crash: true`

#### Scenario: Ошибка конфигурации replay
- **WHEN** процесс агента завершился кодом 2 (сценарий не прочитан)
- **THEN** `crash` равен `false`, а гейт возвращает код 2

#### Scenario: Смена транспорта не уходит в сеть молча
- **WHEN** ядро собирает транспорт фабрикой, отличной от подменённой
- **THEN** replay-подмена отказывает, а не пропускает вызов в сеть
