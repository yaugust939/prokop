# Design: prokop-max-groups

## Context

PROKOP 0.17.0 — гейтвей с адаптерами Telegram, MAX, VK, длинным опросом,
адресацией в группах и рантаймом (`gateway/runtime.py`). Контракт события —
`InboundEvent` с `event_id`, `mentions_bot`, `reply_to_bot`. Конфигурация
гейтвея строгая: `gateway.platforms.<name>` знает `enabled`, `token_env`,
`group_id`, `allow_all`, `allowed`. Доступ — `SenderGate` с белым списком
отправителей и глобальным `allow_all`. Команды — управляющие (`/new`,
`/reset`, `/stop`) в движке и внешний `command_handler(text, platform,
user_id)`. Инструменты — декларативные тулсеты (`core`, `skills`, `coding`,
`gui`, `checkpoints`, `subagents`, `web`, `documents`, `pro`).

Дыры волны: MAX-сообщества не имеют белого списка чатов, эхо бота и служебные
события не обрабатываются, событие не несёт `message_id`, встроенных команд
нет, а агенту нечем отправить файл в чат.

## Goals / Non-Goals

**Goals**

1. Безопасная работа MAX в группах и каналах: белый список чатов и
   per-platform `require_mention`.
2. Встроенные команды `/start`, `/help`, `/id` без модельного хода.
3. Полный разбор событий MAX: `bot_started`, `bot_added`/`bot_removed` (лог),
   `message_edited`, self-loop, `message_id`, callback.
4. Ответ в группу/канал — в `chat_id` с цитированием исходного сообщения
   только в первой части.
5. Отправка файла из чата инструментом `send_file` (тулсет `chat`) с
   ограничениями безопасности.
6. Навык `max-community` как чистая реплика под стек PROKOP.

**Non-Goals** — см. `proposal.md`.

## Decisions

### D1. `allowed_chats` в `SenderGate`, а не в движке

Белый список чатов — часть авторизации, поэтому живёт в `SenderGate` рядом с
`allowed`. `authorize(platform, user_id, *, chat_id=None)` сначала проверяет
чат: если у платформы есть непустой список `allowed_chats` и `chat_id`
передан, чат вне списка получает `allowed=False` с политикой `IGNORE` и
причиной «чат вне белого списка» — даже при `allow_all`. Затем работает
прежняя логика отправителя. Старый вызов без `chat_id` сохраняет поведение,
пустой список ограничений не вводит. `build_authorizer` раздаёт
`allowed_chats` через `allow_chat`.

### D2. Per-platform `require_mention` с наследованием

`PlatformConfig.require_mention: bool | None = None`: `None` — наследовать
глобальный `gateway.require_mention`, `true/false` — переопределить.
`GatewayConfig.addressing_policy(platform=None)` возвращает
`AddressingPolicy` для платформы (при `platform=None` — глобальную). Рантайм
строит словарь `addressing_by_platform` и выбирает политику по
`adapter.platform`. Строгий разбор: строка `allowed_chats` — `ConfigError`,
элемент не int/str — `ConfigError`; `require_mention` принимает bool,
строку-флаг или `null`.

### D3. `message_id` и `is_callback` в конце `InboundEvent`

Поля `message_id: str | None = None` и `is_callback: bool = False`
добавляются последними в dataclass: позиционные конструкторы и старые
потребители не ломаются. Адаптер MAX заполняет `message_id` из `body.mid`
сообщения; для callback — из `update.message.body.mid`, если объект есть, и
ставит `is_callback=True`, чтобы ответ на нажатие кнопки уходил без ссылки. Рантайм передаёт `reply_to`
только адаптерам, принимающим этот аргумент; MAX уже поддерживает
`link={"type": "reply", "mid": ...}` и ставит ссылку только на первую часть.
Синтетическое `/start` от `bot_started` и callback уходят без ссылки.

### D4. Встроенные команды до модели и legacy `command_handler`

`gateway/commands.py`: `handle_builtin_command(event) -> str | None` —
чистая функция над событием для `/start`, `/help`, `/id`; в `/id` — строки
`platform`, `chat_type`, `chat_id`, `user_id`, а для группы/канала — подсказка
про `allowed_chats` и `require_mention`. Движок вызывает
`event_command_handler` после управляющих команд и до `command_handler`,
кэша и хода; непустой ответ даёт `HandleOutcome.COMMAND`. Авторизация идёт
раньше: неавторизованный отправитель получает `IGNORED`. Legacy
`command_handler(text, platform, user_id)` сохраняется для доменных команд
(тарифы/промокоды). Callback адресован боту (`reply_to_bot=True`).

### D5. События MAX: нормализация и фильтры

`resolve_chat_type(raw)`: `dialog` → `dm`, `channel` → `channel`, иное
непустое → `group`; пусто → `channel` при `update.is_channel`, иначе `dm`.
Self-loop (`sender.user_id == bot.user_id`) отбрасывается до дедупа и
адресации. `bot_started` → синтетическое событие `/start` в ЛС, `event_id =
bot_started:<chat_id>:<timestamp>` при наличии timestamp, иначе `None`,
`message_id=None`. `bot_added`/`bot_removed` — `log.info` с `chat_id`, возврат
`None` (без сообщения в чат). `message_edited` и неизвестные типы — `None`.
`_display_name` учитывает `name`/`first_name`/`username`. Ответ в группу и
канал адресуется по `chat_id` (`POST /messages?chat_id=...`), не по
`user_id` автора.

### D6. `send_file` и контекст доставки

Новый тулсет `chat` (`DEFAULT_TOOLSETS["chat"]`, включает `core`, инструмент
`send_file`; не входит в `DEFAULT_ENABLED`, включается через
`toolsets.enabled`). `tools/chat_file.py` регистрируется на импорте и через
`register_tools`. `gateway/chat_scope.py` на `contextvars`: `bind_chat_delivery`
/ `reset` / `current_chat_delivery`; `GatewayRuntime` связывает scope вокруг
обработки события и обязательно сбрасывает в `finally`, в том числе при
исключении. Вне чата `send_file` возвращает `{"error": "send_file доступен
только в чате"}`. Ограничения: путь только внутри `workspace_root()` (без
`..`, NUL и абсолютных путей вне корня), файл существует и обычный, секретные
имена (`.env`, `id_rsa`, `credentials` и производные) запрещены, размер ≤ 50
МБ, подпись ≤ 1024 символов. Вызов —
`await adapter.send_media(chat_id, path, caption=caption)`; неподдерживающий
адаптер/ошибка → `{"error": ...}`; логи без содержимого. Успех:
`{"ok": true, "path", "chat_id", "platform"}`.

### D6a. Загрузка вложений MAX: multipart без ручного Content-Type и ретраи

`MaxAdapter.send_media` загружает файл на выданный `upload_url` через
`files={"data": (safe_filename(имя), handle, MIME-тип)}` без ручного
заголовка `Content-Type`: `httpx` сам формирует
`multipart/form-data; boundary=…`, иначе сервер MAX не разбирает тело.
MIME-тип части — по расширению (`application/pdf` для PDF, иначе
`application/octet-stream`). Имя файла обрезается до 200 символов с
сохранением расширения (`safe_filename`). Токен извлекается из прямого поля
`token`, форм с `fileId`/`url` и `photos.photoIds` (словарь `token` или
словарь значений с токеном). Отправка сообщения с вложением повторяется при
ответе с `attachment.not.ready` / `errors.process.attachment.file.not.processed`
(400 или 200 с `success: false`) с задержками `(5, 15, 45, 90)` секунд;
`media_ready_delays` и `sleep_fn` инжектируются в `MaxAdapter.__init__`
(по умолчанию `asyncio.sleep`, без блокировки цикла). После исчерпания
повторов возвращается `SendResult.failure` с деталью без тела ответа и
токена. Прочие ошибки не ретраятся. Токен и содержимое файла не логируются.

### D7. Навык `max-community`

Шаблон `docs/skills/max-community/SKILL.md` с frontmatter `name`,
`description` ≤ 1024, `version: 1.0.0`, `author: prokop`, `license: MIT`,
`metadata.prokop.{origin: template, category: messaging, tags,
related_skills}`. Это самостоятельная реплика под стек PROKOP без названий
других агентских систем. Разделы покрывают адресацию, команды, доступ и
YAML, каналы, лимит 4000, вложения, запреты, диагностику и инструменты.

### D8. Изоляция сессий по чатам

`session_key(platform, chat_type, chat_id, thread_id)` уже включает тип и
идентификатор чата: `max:dm:<id>`, `max:group:<id>`, `max:channel:<id>`.
Разные группы — разные сессии и разные агенты; один пользователь в двух
группах не смешивает историю. Контракт закрепляется тестом и требованием.

## Risks / Trade-offs

- Цитирование исходного сообщения в группе зависит от платформы: MAX
  принимает `link` типа `reply`; если платформа отклонит `mid`, ответ не
  уйдёт. Смягчение — ссылка только на первую часть и без ссылки для
  `bot_started`/callback.
- `chat_id` в MAX может быть и строкой, и числом; конфиг приводит к строке,
  адаптер — к числу в параметрах запроса.
- Отправка файла из чата — побочный канал наружу; ограничения пути, имени и
  размера проверяются до вызова адаптера.
- Per-platform `require_mention=false` в шумной группе может участить ответы;
  умолчание остаётся `true`.

## Migration Plan

Обратная совместимость полная: новые поля имеют умолчания, старые вызовы
`authorize`/`addressing_policy`/`InboundEvent` работают без изменений.
Версия 0.18.0 и документация — отдельным шагом (T8).

## Open Questions

Нет: решения владельца зафиксированы (`bot_added`/`bot_removed` — только лог;
live-проверка после релиза; текстовый контракт упоминаний `@username` /
`/cmd@username` и reply).
