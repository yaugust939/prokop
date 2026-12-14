# Tasks: prokop-gateway-ru

Волна 1 — RU-стек (VK, MAX, Telegram). Волна закрывает запуск гейтвея в рантайме, адресацию в группах, контракт опроса и состояние процесса; медиа VK, Discord/Slack, демонизация и model router — вне волны.

## 0. T00 — OpenSpec change (S)

- [x] 0.1 `proposal.md`: зачем волна, что меняется, impact, non-goals (медиа VK, Discord/Slack, демонизация, model router)
- [x] 0.2 `design.md`: решения D1–D8 (курсор в контракте, `event_id` из платформы, политика адресации, автопродолжение вместо `resume`, один профиль на процесс, VK long poll и `random_id`, медиа VK как non-goal, без новых зависимостей)
- [x] 0.3 Дельта `specs/gateway/spec.md`: запуск в рантайме (подключение до опроса, курсор после рестарта), адресация в группах, доставка (тред там, где поддерживается) и дедупликация, состояние и единственный писатель; MODIFIED «Остановка и переживание рестартов». Требование «несколько профилей в одном процессе» снято — это non-goal
- [x] 0.4 Дельта `specs/messaging/spec.md`: контракт опроса `PollingAdapter` (состав: `platform`, `cursor`, `connect`, `disconnect`, `send_text`, `set_typing`, `get_updates`, `normalize`, `set_cursor`; курсор читается для состояния и восстанавливается через `set_cursor` до первого опроса), адаптер VK (восстановление только `ts`, сброс адреса/ключа при ошибке опроса), нормализация VK; MODIFIED «Нормализованное входящее событие» (`event_id`, `mentions_bot`, `reply_to_bot`)
- [x] 0.5 Дельта `specs/cli/spec.md`: `gateway run|status`, коды возврата
- [x] 0.6 `openspec validate prokop-gateway-ru --strict` → valid

## 1. T01 — контракт опроса и адресация (M)

- [x] 1.1 `gateway/adapters.py`: протокол `PollingAdapter` (`platform`, `cursor`, `get_updates(timeout)`, `normalize(update)`); `PlatformAdapter` и остальное без изменений
- [x] 1.2 `gateway/events.py`: поля `event_id: str | None = None`, `mentions_bot: bool = False`, `reply_to_bot: bool = False`
- [x] 1.3 `gateway/addressing.py`: `AddressingPolicy`, `AddressDecision`, `is_addressed(event)`; ЛС — всегда, группа/канал — упоминание или ответ, границы слова, пустой текст без вложений
- [x] 1.4 `gateway/telegram.py`: `self.offset` как курсор, обновление из `update_id + 1`, `event_id`, `mentions_bot` (entity `mention`/`text_mention`, `/cmd@bot`), `reply_to_bot`
- [x] 1.5 `gateway/max.py`: `event_id` из `mid`/`callback_id`, `mentions_bot` по имени бота из `/me`, `reply_to_bot` по отправителю исходного сообщения
- [x] 1.6 Тесты: `tests/test_gateway_addressing.py`, дополнения `test_telegram_adapter.py`, `test_max_adapter.py`

## 2. T02 — адаптер VK (L)

- [x] 2.1 `gateway/vk.py`: `VkAdapter(PlatformAdapter)`, `platform="vk"`, лимит текста 4096 (документация `messages.send`), `ValueError` на пустой токен
- [x] 2.2 Курсор опроса `{"ts", "server", "key"}`; `connect()` — `groups.getLongPollServer` + best-effort `groups.getById`, сбой → `SendError`; токен заголовком авторизации
- [x] 2.3 `send_text`: `messages.send` (`peer_id`, `message`, `random_id` на часть и вызов, `reply_to` только в первой части), разбивка `split_text`, ошибка части возвращается результатом
- [x] 2.4 `get_updates`: `act=a_check` по сохранённому `ts`; `failed: 1` — новый `ts`, `2` и `3` — перезапрос сервера и ключа; сеть/HTTP → пустая пачка
- [x] 2.5 `normalize`: `message_new` (вид чата по `peer_id`, автор из `from_id`, `event_id` = чат + номер сообщения, упоминание по разметке `[club…|` и `@screen_name`, `reply_to`/`reply_to_bot`, игнор эха)
- [x] 2.6 `set_typing` (`messages.setActivity`, сбой не поднимается), `chat_info` (`messages.getConversationsById` + фолбэк), медиа и карточки → `UNSUPPORTED`
- [x] 2.7 Категории ошибок: HTTP-статус и конверт `{"error": {"error_code", "error_msg"}}`
- [x] 2.8 Тесты `tests/test_vk_adapter.py` без сети (`httpx.MockTransport`)

## 3. T03 — состояние, курсоры, lock, путь (M)

- [x] 3.1 `paths.py`: `GATEWAY_DIR="gateway"`, `resolve_gateway_path(profile=None)` — у профиля свой каталог
- [x] 3.2 `gateway/state.py`: `GatewayState` (`load`/`save` атомарно через `paths.replace_file`, `version/profile/pid/started_at/cursors/seen/sessions/stats`), `set_cursor`, `remember_event` (кольцо 200), `mark_running/mark_idle/mark_pending`, `list_pending`, `pending_count`
- [x] 3.3 Секреты в состоянии не сохраняются: ключ сессии опроса и токены вычищаются из курсора при записи
- [x] 3.4 `lockfile.py`: публичный `FileLock` (порт `cron.store._FileLock`, `cron` не тронут), POSIX `flock`, Windows `O_CREAT|O_EXCL` + устаревание по `mtime`, `LockError`
- [x] 3.5 Тесты `tests/test_gateway_state.py`, `tests/test_lockfile.py`: атомарность, кольцо 200, битый JSON, отсутствие токена, второй lock, повторный захват, разные профили

## 4. T04 — рантайм гейтвея (L)

- [x] 4.1 `gateway/runtime.py`: `GatewayRuntime` (адаптеры, ход, состояние, авторизация, защита сессии, политика адресации, пределы параллельности и дренажа, текст продолжения, инъекция сна и логгера)
- [x] 4.2 Подключение до опроса: `connect()` для каждого адаптера; отказ — `GatewayConnectionError` (CLI → код 2), уже подключённые отключаются, опрос не начинается
- [x] 4.3 Восстановление курсоров: `state.cursor_for(platform)` применяется к адаптеру до первого `get_updates`
- [x] 4.4 Цикл: опрос → нормализация → дедупликация по `event_id` → адресация → индикатор набора → ход гейтвея → отправка ответа (`event_id`, тред) → сохранение курсора
- [x] 4.5 Сериализация по сессии: режим прерывания отменяет предыдущий ход, режим очереди ждёт его; поколение хода не даёт отменённому затереть `running` нового
- [x] 4.6 Ретрай доставки только у адаптеров с `retry_safe` (VK: `random_id` производен от `event_id`), ≤3 попытки, растущие паузы, счётчики `send_failures`/`send_retries`
- [x] 4.7 Дренаж `stop()`: отсечение новых событий, ожидание ходов в окне, пометка не успевших «ожидает возобновления», отключение подключённых адаптеров, сохранение состояния, снятие блокировки в `finally`; повторный вызов идемпотентен
- [x] 4.8 Состояние пишется в `state_path` (в CLI — `<дом профиля>/gateway/state.json`) на старте и после дренажа
- [x] 4.9 `resume_pending()` на старте: синтетический ход продолжения и ответ в тот же чат, статус `idle`
- [x] 4.10 Проверка контракта: адаптер без опроса отвергается явной ошибкой, а не тихо логом
- [x] 4.11 Тесты `tests/test_gateway_runtime.py`: фейковые адаптеры и реальные Telegram/VK на `MockTransport`, без сети; домашний каталог изолирован фикстурой

## 5. T05 — конфигурация и фабрика адаптеров (M)

- [x] 5.1 `gateway/config.py`: `GatewayConfig`, `PlatformConfig`, `gateway_config_from_dict` — строгий разбор ключей секции и платформ, умолчания (выключено, упоминание требуется, режим прерывания)
- [x] 5.2 `build_adapters`: токен только из окружения (`token_env`), имя переменной в ошибке и никогда значение; `vk` требует `group_id`
- [x] 5.3 `build_authorizer`: `allowed` → допуски по платформам, `allow_all` → открытый гейтвей
- [x] 5.4 Секция `gateway` в `prokop/config.py`: поле `gateway: dict`, `_parse_gateway` по образцу `_parse_backends`
- [x] 5.5 Тесты `tests/test_gateway_config.py`: умолчания, round-trip, неизвестные ключи, токен из окружения, доступ, VK без сообщества

## 6. T06 — CLI `gateway run|status` и экспорт пакета (M)

- [x] 6.1 `cli/main.py`: подкоманда `gateway` с `run` (`--once`, `--drain-seconds`, `--json`) и `status` (`--json`), диспетчеризация рядом с `cron`/`graph`
- [x] 6.2 `cli/commands.py`: `gateway_status` (состояние, платформы, курсоры, ожидающие, блокировка; без ключа модели и без сети) и `gateway_run` (`asyncio.run`, `run_turn` = обёртка над `run_turn_once` с историей из `AgentCache`, сборка через `gateway/config`), поле `Context.gateway_runtime_factory`
- [x] 6.3 Коды возврата: `0` успех, `1` конфигурация/использование, `2` исполнение (включая занятую блокировку); секреты не печатаются
- [x] 6.4 `gateway/__init__.py`: экспорт `AddressingPolicy`, `VkAdapter`, `GatewayState`, `GatewayRuntime`, `gateway_config_from_dict`, `build_adapters` без поломки прежних экспортов
- [x] 6.5 Тесты: `tests/test_gateway_wiring.py`, `["gateway","status"]` в параметризации локальных команд `test_cli.py`

## 7. T07 — версия, документация, changelog (S)

- [x] 7.1 Версия `0.10.0` в `src/pyproject.toml` и `src/prokop/__init__.py`
- [x] 7.2 `CHANGELOG.md`: раздел `[0.10.0]` и известные ограничения (медиа VK = `UNSUPPORTED`, демонизации нет, `allowed`/`allow_all` обязательны)
- [x] 7.3 `README.md`, `docs/GUIDE.md`: `gateway run|status`, пример секции `gateway`, пример сервисной обёртки
- [x] 7.4 `docs/PRODUCT_SPEC.md`: §7 (гейтвей больше не «только абстракция») и §8 (0.10); `docs/EVOLUTION.md`: §4 строка 10 и P2
- [x] 7.5 Полный прогон тестов, `openspec validate --all --strict`, проверка гигиены путей
