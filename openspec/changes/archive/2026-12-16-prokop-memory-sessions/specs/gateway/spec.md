# gateway (delta)

Гейтвей 0.19.0: наблюдение источника для памяти источников, однократный
`chat_info` и происхождение хода (`TurnOrigin`) для журнала. Существующий
`normalize` адаптеров не меняется.

## ADDED Requirements

### Requirement: Наблюдение источника в гейтвее

При наличии `SourceMemory` (когда `memory.sources.enabled: true`) `GatewayRuntime._accept` SHALL после `normalize` и до фильтра `is_addressed` вызывать `observe_event(event)` на каждое нормализованное входящее событие (best-effort, ошибка не роняет приём). `observe_event` MUST обновлять `sources` и `participants` (first_seen/last_seen/message_count), используя `Author.username`, если он заполнен (MAX/Telegram). Адаптеры SHALL иметь опциональный метод `observe_update(update) -> SystemEvent | None` (MAX — `bot_added`/`bot_removed`, Telegram — `my_chat_member`/`chat_member`, VK — `None`); `normalize(bot_added)` MUST возвращать `None`. `SystemEvent` SHALL нести `chat_id`, `chat_type`, `title`, `member_count`, `at`. `resume_pending` SHALL восстанавливать происхождение по `parse_session_key`. CLI/TUI в `sources.db` MUST NOT регистрироваться.

#### Scenario: Два сообщения из группы MAX
- **WHEN** MAX-адаптер (MockTransport) принял два сообщения от двух авторов в группе
- **THEN** `observe_event` вызван дважды до фильтра адресации, в `sources.db` один источник с `message_count=2` и два участника

#### Scenario: Служебное обновление бота
- **WHEN** MAX-адаптер получает `bot_added`
- **THEN** `normalize` возвращает `None`, а `observe_update` отдаёт `SystemEvent`, который пишет `bot_added_at` и событие

#### Scenario: VK без наблюдения обновлений
- **WHEN** у VK-адаптера запрашивают `observe_update`
- **THEN** метод возвращает `None` и не ломает приём

### Requirement: Однократный запрос chat_info

Для групп и каналов (не ЛС) `GatewayRuntime._process` SHALL перед ходом запрашивать `chat_info`, если источник новый или прошло не менее 24 часов с прошлого запроса; вызов MUST быть обёрнут в `asyncio.wait_for(..., 5s)` и MUST быть best-effort (таймаут или ошибка не роняют ход). Результат SHALL обновлять карточку источника (`title`, `member_count`, `chat_info_at`). Для личных диалогов `chat_info` MUST NOT вызываться.

#### Scenario: chat_info ровно один вызов
- **WHEN** в новый MAX-чат поступают два хода подряд
- **THEN** HTTP-вызов `chat_info` выполнен ровно один раз, его данные попали в `sources.title`/`member_count`

#### Scenario: chat_info падает
- **WHEN** `chat_info` завершился ошибкой или таймаутом
- **THEN** ход продолжается, источник сохранён с тем, что известно из события

### Requirement: Происхождение хода для журнала

`gateway/origin.py` SHALL вводить `TurnOrigin` (source, channel, chat_type, chat_id, thread_id, source_key, title, author) и функции `bind_turn_origin`/`current_turn_origin`/`reset_turn_origin`/`origin_from_session_key`. `Gateway._process` MUST связывать `TurnOrigin` (ContextVar) вокруг `gateway.handle(event)`, чтобы `run_turn_once` читал происхождение для `message_meta`; для `resume_pending` MUST использоваться fallback `origin_from_session_key`. Дренаж гейтвея SHALL обновлять саммари активных сессий (best-effort). Не-gateway пути MUST формировать локальное происхождение (`source`, `channel=cli|local`, `chat_type=local`).

#### Scenario: Журнал хода из группы знает чат
- **WHEN** ход выполнен по событию MAX-группы при включённом журнале
- **THEN** `message_meta` содержит `source="gateway"`, `channel="max"`, `chat_type="group"`, `chat_id` и `thread_id`

#### Scenario: Возобновление после рестарта
- **WHEN** ход возобновлён из `resume_pending` без активного `TurnOrigin`
- **THEN** происхождение восстанавливается из ключа сессии (`origin_from_session_key`), метаданные не теряются

#### Scenario: Контекст не течёт между ходами
- **WHEN** ход гейтвея завершён
- **THEN** `current_turn_origin()` в следующем локальном ходе пуст или локальный, данные чата не переносятся
