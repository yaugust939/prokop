# Tasks: prokop-gateway-ru

Волна 1 — RU-стек (VK, MAX, Telegram). Волна закрывает запуск гейтвея в рантайме, адресацию в группах, контракт опроса и состояние процесса; медиа VK, Discord/Slack, демонизация и model router — вне волны.

## 0. T00 — OpenSpec change (S)

- [x] 0.1 `proposal.md`: зачем волна, что меняется, impact, non-goals (медиа VK, Discord/Slack, демонизация, model router)
- [x] 0.2 `design.md`: решения D1–D8 (курсор в контракте, `event_id` из платформы, политика адресации, автопродолжение вместо `resume`, несколько профилей, VK long poll и `random_id`, медиа VK как non-goal, без новых зависимостей)
- [x] 0.3 Дельта `specs/gateway/spec.md`: запуск в рантайме, несколько профилей, адресация в группах, доставка и дедупликация, состояние и единственный писатель; MODIFIED «Остановка и переживание рестартов»
- [x] 0.4 Дельта `specs/messaging/spec.md`: контракт опроса `PollingAdapter`, адаптер VK, нормализация VK; MODIFIED «Нормализованное входящее событие» (`event_id`, `mentions_bot`, `reply_to_bot`)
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

## 4. T04 — рантайм: цикл опроса и доставка (M)

- [ ] 4.1 `gateway/runner.py`: цикл опроса по адаптерам, обработка пачки, сдвиг курсора после обработки
- [ ] 4.2 Дедупликация по `event_id` в пределах сессии (поверх кольца состояния)
- [ ] 4.3 Доставка ответа в исходный чат и тред; неадресованные события не запускают ход
- [ ] 4.4 Тесты цикла на фейковых адаптерах, без сети

## 5. T05 — CLI `gateway run|status` (M)

- [ ] 5.1 Подкоманда `gateway` с операциями `run` и `status`, коды возврата `0`/`1`/`2`
- [ ] 5.2 `status` без сети и без ключа модели, без значений токенов
- [ ] 5.3 Тесты CLI

## 6. T06 — дренаж и автопродолжение (M)

- [ ] 6.1 Остановка по сигналу: запрет новых сообщений, ожидание активных ходов в окне, отключение адаптеров
- [ ] 6.2 Прерывание хода, не уложившегося в окно, и пометка сессии ожидающей возобновления
- [ ] 6.3 Автопродолжение при следующем запуске до приёма новых сообщений
- [ ] 6.4 Тесты дренажа и возобновления

## 7. T07 — версия, документация, приёмка волны (S)

- [ ] 7.1 Версия `0.10.0` в метаданных пакета
- [ ] 7.2 `CHANGELOG.md`, `README.md`, `docs/PARITY.md` по итогам волны
- [ ] 7.3 Полный прогон тестов, `openspec validate --all --strict`, архив change
