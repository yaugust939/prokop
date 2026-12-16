# memory (delta)

Память 3.0 (0.19.0): журнал сообщений, детерминированные саммари сессий, recall
и впрыск, память источников, scope фактов, редакция, ретенция и забывание.
Обе секции конфигурации (`memory.sessions`, `memory.sources`) — opt-in;
без новых ключей поведение 0.18.1 сохраняется.

## ADDED Requirements

### Requirement: Настройки журнала сессий и памяти источников

Конфигурация профиля SHALL принимать секции `memory.sessions` и `memory.sources` со строгим разбором: неизвестный ключ, не-словарь и неверный тип (включая строку вместо `bool` и строку/дробное вместо целого) MUST давать `ConfigError`; числовые значения вне диапазона MUST зажиматься в границы. По умолчанию `memory.sessions.enabled` и `memory.sources.enabled` MUST быть `false`. Дефолты: `journal=true`, `summaries=true`, `summary_max_chars=1200`, `recall_limit=5`, `recall_budget_chars=800`, `tool_summary_chars=600`, `message_max_chars=20000`, `max_messages_per_session=5000`, `retention_days=0`; `inject=true`, `inject_dm=false`, `prompt_budget_chars=600`, `max_participants_in_prompt=10`, `max_sources=500`, `max_participants=2000`, `chat_info=true`, `retention_days=0`. Существующие ключи `memory.provider`/`memory.options` MUST сохранять прежний контракт и MUST NOT ломаться. При `enabled=false` новые записи не пишутся, новые инструменты не появляются, набор инструментов памяти остаётся `{memory_save, memory_search, memory_forget}`.

#### Scenario: Дефолты без новых ключей
- **WHEN** профиль не содержит `memory.sessions` и `memory.sources`
- **THEN** `Config().memory.sessions.enabled is False` и `Config().memory.sources.enabled is False`, остальные значения равны дефолтам

#### Scenario: Неизвестный ключ или неверный тип
- **WHEN** в `memory.sessions` задан неизвестный ключ или `enabled: "yes"`, либо `recall_limit: "5"`
- **THEN** разбор конфигурации завершается `ConfigError`

#### Scenario: Зажим диапазона
- **WHEN** `recall_limit: 1000` или `summary_max_chars: 1`
- **THEN** значение зажимается в верхнюю или нижнюю границу диапазона, ошибки нет

#### Scenario: Полный YAML-профиль
- **WHEN** профиль задаёт обе секции полностью и сохраняется через `save_config`
- **THEN** `load_config` возвращает те же значения секций

### Requirement: Редакция текста памяти перед записью

Текст, попадающий в журнал, саммари, заметки и источник, SHALL проходить `redact_for_storage(text, *, max_chars=None)`, который MUST маскировать секреты (`sk-...`, `token=...`, `Bearer ...`, поля-секреты) и персональные данные (e-mail, телефон, длинные цифры), используя существующие правила `security.redact` и `learning.redact` без дублирования. Усечение по `max_chars` MUST выполняться после маскировки и MUST добавлять маркер `…`, чтобы длина результата не превышала лимит. В логи MUST NOT попадать секреты и текст сообщений.

#### Scenario: Секрет и почта в одной строке
- **WHEN** `redact_for_storage("token=abc user@mail.ru")`
- **THEN** результат не содержит `abc` и `user@mail.ru`, содержит `token=***` и `[EMAIL]`

#### Scenario: Усечение после маскировки
- **WHEN** строка с секретом длиннее `max_chars`
- **THEN** результат имеет длину `max_chars`, заканчивается маркером `…`, секрет не виден

### Requirement: Журнал сообщений сессий

При `memory.sessions.enabled: true` и `journal: true` единая точка хода `run_turn_once` SHALL записывать новые сообщения хода с ролями `user`, `assistant`, `tool` (system/reasoning MUST NOT писаться) и метаданными источника. Контент `user` MUST быть оригинальным вводом без блока `<memory-context>`, прошедшим редакцию и лимит `message_max_chars`; `assistant` SHALL сохранять текст и сокращённые отредактированные `tool_calls` (id/name/arguments); `tool` SHALL сохранять однострочную сводку результата (лимит `tool_summary_chars`, редакция) с `tool_name` и `tool_call_id`. Для `delegate` MUST указываться `source="subagent"`. Допустимые источники: `cli`, `chat`, `tui`, `gateway`, `task`, `graph`, `subagent`; каналы: `max|telegram|vk` у gateway и `cli|local` у локальных. Запись MUST быть best-effort: ошибка журнала MUST NOT ронять ход и MUST логироваться без текста сообщения. При `resume` новый user MUST NOT добавляться. Сессия MUST создаваться идемпотентно (`ensure_session`), usage хода MUST писаться в ту же сессию. TUI при включённом журнале MUST NOT писать сообщения вручную (один писатель — журнал); при выключенном — сохранять прежнее поведение.

#### Scenario: Включённый журнал пишет ход CLI
- **WHEN** ход выполнен при `memory.sessions.enabled: true` и `journal: true`
- **THEN** в `state.db` появились сообщения хода (`user`/`assistant`/`tool`) с записями `message_meta` (source/channel/chat_id/thread_id/author)

#### Scenario: Сбой журнала не роняет ход
- **WHEN** запись журнала завершилась исключением
- **THEN** ход завершается успешно, в лог пишется WARNING без текста сообщения

#### Scenario: Выключенный журнал
- **WHEN** `memory.sessions.enabled: false`
- **THEN** новых сообщений журнала и метаданных нет, поведение как в 0.18.1

### Requirement: Саммари сессии без модели

`memory/session_summary.py` SHALL детерминированно и без сети/модели/часов собирать саммари сессии с разделами фиксированного порядка: `Сессия`, `Источник`, `Период`, `Тема`, `Участники`, `Что сделано`, `Открытые вопросы`, `Факты`. Бюджет `summary_max_chars` MUST соблюдаться. Саммари MUST храниться upsert'ом в `session_summaries` с обновлением FTS и MUST обновляться после записи хода (best-effort), по `sessions summary <id> [--refresh]`, при дренаже гейтвея и лениво при recall. Одинаковые входные данные MUST давать одинаковую строку саммари.

#### Scenario: Детерминизм
- **WHEN** `summarize` вызвана дважды на одних и тех же данных
- **THEN** строки саммари совпадают

#### Scenario: Разделы и бюджет
- **WHEN** сессия содержит сообщения, инструменты и вопросы
- **THEN** саммари содержит разделы `Тема`, `Участники`, `Что сделано`, `Открытые вопросы`, `Факты` и не длиннее `summary_max_chars`

### Requirement: Recall прошлых сессий и временные окна

`memory/recall.py` SHALL разбирать временные окна в запросе (сегодня/today, вчера/yesterday, позавчера, «N день/дня/дней назад», «неделю назад», «N недель назад», «на прошлой неделе», ISO `YYYY-MM-DD`) в локальных сутках через `timeutil.now` с переводом в UTC. `recall(store, query, *, scope, now, tz_name, limit=5)` MUST для окна возвращать саммари, пересекающие окно (либо сообщения окна с ленивым саммари), иначе искать по FTS саммари и сообщений с ранжированием по совпадению и свежести и дедупом по `session_id`. `format_recall_block` SHALL формировать блок `Из прошлых сессий:\n- YYYY-MM-DD (source_key, N сообщ.): Тема: …; Что сделано: …` в пределах `recall_budget_chars`, с редакцией.

#### Scenario: Запрос «3 дня назад»
- **WHEN** `parse_time_window("что делал 3 дня назад", now, "UTC")`
- **THEN** окно равно локальным суткам `now - 3 дня`, переведённым в UTC

#### Scenario: Recall находит сессию окна и не берёт сегодняшнюю
- **WHEN** есть сессия трёхдневной давности и сегодняшняя, выполняется recall с окном «3 дня назад»
- **THEN** возвращается трёхдневная сессия, сегодняшняя не входит

#### Scenario: Блок recall в бюджете
- **WHEN** сформирован блок recall
- **THEN** его длина не превышает `recall_budget_chars` и он содержит дату и идентификатор сессии

### Requirement: Память источников и участников

При `memory.sources.enabled: true` память источников SHALL вестись в `sources.db`: модель источника (`source_key`, platform, chat_type, chat_id, title, username, member_count, first_seen, last_seen, message_count, bot_added_at, bot_removed_at, chat_info_at), участника (`user_id`, name, username, first_seen, last_seen, message_count, `role="unknown"`), событий и заметок. `source_key` MUST иметь вид `<platform>:<chat_type>:<chat_id>` без треда. Гейтвей SHALL вызывать `observe_event(event)` на каждое нормализованное событие до фильтра адресации (best-effort), а `observe_update` — для `bot_added`/`bot_removed` с записью `bot_added_at`/`bot_removed_at` и события. `chat_info` SHALL запрашиваться не более одного раза на новый источник (группы/каналы; ЛС пропускаются), с таймаутом 5 с и повтором не чаще 24 ч. Текст сообщений в `sources.db` MUST NOT храниться. CLI/TUI в `sources.db` MUST NOT регистрироваться. Данные MUST переживать рестарт.

#### Scenario: Группа MAX с двумя авторами
- **WHEN** через MAX-группу (MockTransport) пришли два сообщения от двух авторов при `memory.sources.enabled: true`
- **THEN** в `sources.db` есть `source_key="max:group:<id>"`, `title`, `message_count=2` и два участника

#### Scenario: События бота
- **WHEN** адаптер сообщает `bot_added` или `bot_removed`
- **THEN** записываются `bot_added_at`/`bot_removed_at` и соответствующее событие в `source_events`

#### Scenario: Повтор после рестарта
- **WHEN** создан новый `SourceStore`/`GatewayRuntime` на том же профиле
- **THEN** источник, участники и заметки те же

### Requirement: Инструменты памяти источника

При `memory.sources.enabled: true` файловый провайдер памяти SHALL предоставлять инструменты `source_note(key, value)` (заметка о текущем чате; вне gateway-чата MUST возвращать ошибку) и `source_read(query?, limit?)` (карточка, участники и заметки текущего чата). Оба инструмента MUST работать только с `current_source_key`, MUST проходить редакцию и MUST NOT давать доступ к другим источникам. При `enabled=false` имена инструментов памяти MUST оставаться прежними.

#### Scenario: Заметка в текущем чате
- **WHEN** агент вызывает `source_note` внутри gateway-чата
- **THEN** заметка сохраняется для `current_source_key` и видна в `source_read` и `memory sources show`

#### Scenario: Заметка вне чата
- **WHEN** `source_note` вызван вне gateway-чата
- **THEN** возвращается JSON-ошибка, данные не меняются

### Requirement: Scope фактов памяти

При `memory.sources.enabled: true` `memory_save` в gateway-чате SHALL сохранять факт с `source=current_source_key` (в JSONL и `memory_records.source`), а вне gateway — глобальный факт без источника. Поиск, предзагрузка, кандидаты и активные записи SHALL фильтроваться `allowed_sources`: группа/канал/ЛС — `{None, "", current_source_key}`, CLI/TUI/chat — `{None, ""}`; операторский CLI `memory search` MUST быть без фильтра. Вызовы без фильтра MUST возвращать всё (совместимость). Саммари в предзагрузке: группа/канал — только `source_key == current`; локальный контекст — `source_key IS NULL`; ЛС — `NULL` и текущий DM.

#### Scenario: Факт группы не виден в другой группе и личке
- **WHEN** факт сохранён в группе A
- **THEN** предзагрузка группы A его содержит, а предзагрузка группы B, лички и CLI — нет; глобальные факты видны везде

#### Scenario: Старые вызовы без фильтра
- **WHEN** поиск памяти вызван без `allowed_sources`
- **THEN** возвращаются все подходящие записи, включая scoped

### Requirement: Впрыск карточки источника и recall в контекст

`FileMemoryProvider.prefetch_parts(query)` при включённых секциях SHALL добавлять части: карточку источника с участниками (топ по `last_seen`/`message_count`, не более `max_participants_in_prompt`; группы/каналы при `inject: true`, ЛС при `inject_dm: true`, бюджет `prompt_budget_chars`), блок прошлых сессий recall (бюджет `recall_budget_chars`) и факты/дайджесты с фильтром scope. Всё MUST заворачиваться существующим `inject_into_user_message` в `<memory-context>`; системный промпт MUST оставаться байт-стабильным.

#### Scenario: Группа с включёнными секциями
- **WHEN** ход в группе A при `memory.sessions.enabled` и `memory.sources.enabled`
- **THEN** пользовательское сообщение содержит `<memory-context>` с «Источник:» и «Из прошлых сессий:» и не содержит данных группы B

#### Scenario: Выключенные секции
- **WHEN** обе секции выключены
- **THEN** prefetch не отличается от 0.18.1, системный промпт не меняется

### Requirement: Ретенция и забывание памяти 3.0

`memory.sessions.retention_days` и `memory.sources.retention_days` (0 — выкл.) SHALL включать очистку `SessionStore.prune_journal(cutoff)` и `SourceStore.prune(cutoff)` (авто best-effort не чаще раза в сутки и CLI `sessions prune`). `memory forget <key>` MUST сохранять существующую W2-семантику и дополнительно удалять/пересобирать саммари с ключом; `removed` MUST оставаться прежним, новые поля — отдельно. `memory forget --source <source_key|chat_id> [--platform]` MUST чистить источник, участников, события, заметки, сообщения/`message_meta`/саммари источника и scoped-факты; при отсутствии файлов MUST возвращать нули без создания БД. `memory forget --all` MUST сохранять `removed == {"jsonl","index","messages"}` и MUST NOT удалять `messages.content`, дополнительно очищая `session_summaries`/FTS, `message_meta` и `sources.db`; `--purge` SHALL дополнительно физически удалять журнальные messages/meta/саммари.

#### Scenario: Забывание ключа пересобирает саммари
- **WHEN** выполнено `memory forget стек`
- **THEN** факт удалён, саммари с этим ключом удалено или пересобрано, `removed` прежней формы

#### Scenario: Забывание источника
- **WHEN** выполнено `memory forget --source max:group:-100`
- **THEN** источник, участники, события, заметки, его журнал, саммари и scoped-факты очищены, данные других групп на месте

#### Scenario: Полное забывание без purge
- **WHEN** выполнено `memory forget --all`
- **THEN** `removed == {"jsonl","index","messages"}`, `messages.content` не удалён, новые таблицы очищены

#### Scenario: Полное забывание с purge
- **WHEN** выполнено `memory forget --all --purge`
- **THEN** журнальные messages, `message_meta` и саммари физически удалены
