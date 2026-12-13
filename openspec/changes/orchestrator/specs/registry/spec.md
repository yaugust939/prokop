## ADDED Requirements

### Requirement: Реестр синхронизируется из opencode.db

Оркестратор SHALL поддерживать реестр проектов и сессий, в котором источником истины является база `opencode.db` (только чтение), а обогащённый снимок хранится в файле `~/.prokop/registry.json`. Синхронизация SHALL выполняться методом `registry.refresh()`: чтение фактических таблиц opencode 1.19.6 — `project`, `project_directory`, `session` (поля `id`, `project_id`, `directory`, `title`, `agent`, `model`, `cost`, `tokens_*`, `time_created`, `time_updated`), при необходимости `session_v2`, `session_message`, `session_part`; таблицы `session_input` в 1.19.6 нет. Далее diff → merge в снимок. Перезапись снимка MUST быть атомарной (запись во временный файл + `os.replace`). Оперативный реестр исполняемых задач SHALL вестись отдельно — `orchestrator/tasks.json`.

#### Scenario: Обновление реестра отражает новые сессии

- **WHEN** в `opencode.db` появилась новая запись `session`
- **THEN** после `registry.refresh()` снимок `registry.json` содержит эту сессию со статусом из БД

#### Scenario: Схема opencode меняется

- **WHEN** в `opencode.db` отсутствует ожидаемая таблица (например `session_input` в 1.19.6)
- **THEN** `registry.refresh()` не падает: читает доступные таблицы и сохраняет последний известный снимок (graceful degrade)

#### Scenario: Атомарная перезапись при сбое

- **WHEN** `registry.refresh()` записывает снимок и процесс прерывается
- **THEN** старый `registry.json` остаётся неповреждённым (перезапись через временный файл и атомарный replace)

#### Scenario: Ошибка чтения opencode.db не роняет оркестратор

- **WHEN** структура `opencode.db` изменилась или база недоступна
- **THEN** `registry.refresh()` завершается без исключения и возвращает/сохраняет последний известный снимок (graceful degrade)

### Requirement: Реестр хранит проекты с алиасами и ключами маршрутизации

Снимок реестра SHALL содержать по каждому проекту: путь, алиас, `default_agent`, список `routing_keywords`, путь к трекеру `tasks.md`, признак инициализации трекера и статус. Также SHALL поддерживаться виртуальный проект `global` с глобальным трекером.

#### Scenario: Проект зарегистрирован с ключами маршрутизации

- **WHEN** проект `D:\OBS_API_Kladez` внесён в реестр с алиасом `kladez` и `routing_keywords: ["api","витрина","ключи","gibdd","webhook"]`
- **THEN** запись проекта в `registry.json` содержит эти поля, и маршрутизатор может использовать их для выбора проекта

#### Scenario: Сканирование проектов-кандидатов

- **WHEN** выполняется `prokop_registry_refresh`
- **THEN** оркестратор сканирует `D:\OBS_*` и `D:\opencode` на наличие `.prokop\tasks.md` и добавляет инициализированные проекты в реестр

### Requirement: Реестр хранит задачи и статусы выполнения

Оперативное состояние задач SHALL храниться в `orchestrator/tasks.json` с полями `task_id`, `project`, `agent`, `prompt_hash`, `status`, `pid`, `session_id`, `cost`, `tokens_input`, `tokens_output`, `started_at`, `finished_at`, `log_path`; статусы — `queued|running|done|blocked|failed`. Снимок `registry.json` MAY дублировать сводку задач (`session_id`, `project`, `status`, `pid`, времена) для маршрутизации и отчётов.

#### Scenario: Статус задачи обновляется в реестре

- **WHEN** воркер взял задачу из очереди
- **THEN** в `tasks.json` у задачи устанавливается `status: running` и сохраняется `pid`

#### Scenario: Битый реестр задач не теряет данные

- **WHEN** `orchestrator/tasks.json` содержит невалидный JSON
- **THEN** файл переносится в `tasks.json.broken-<ts>`, запись отклоняется, а реестр не затирается пустым
