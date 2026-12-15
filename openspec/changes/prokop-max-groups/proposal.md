# Change: prokop-max-groups

## Why

PROKOP 0.17.0 умеет вести гейтвей в личных диалогах RU-стека, но работа в
сообществах MAX — группах и каналах — закрыта не полностью: нет белого списка
чатов (бот отвечает в любой группе, куда его добавили при `allow_all`), нет
переопределения `require_mention` по платформам, события `bot_started`,
`bot_added`, `bot_removed`, `message_edited` и собственный эхо-цикл не
обрабатываются по контракту, у события нет `message_id` для цитирования
ответа, а встроенные команды `/start`, `/help`, `/id` уходят в модель. Кроме
того, агент не может отправить собранный документ (PDF из `document_create` /
`prokop docs build`) в чат: инструмента `send_file` в тулсете `chat` нет.

Волна 0.18.0 закрывает работу MAX в группах, чатах и каналах и даёт агенту
отправку файлов в текущий чат.

## What Changes

- **Новые события MAX.** `bot_started` превращается в синтетическое событие
  `/start` в ЛС; `bot_added`/`bot_removed` пишутся только в лог (без сообщения
  в чат); `message_edited` и неизвестные типы игнорируются; собственное
  сообщение бота (`sender.user_id == bot.user_id`) отбрасывается до дедупа и
  адресации. `resolve_chat_type` различает диалог, группу и канал; событие
  несёт `message_id` (mid), callback адресован боту (`reply_to_bot=True`).
- **Контракт ядра.** `InboundEvent.message_id: str | None = None` в конце
  dataclass (позиционная совместимость). `SenderGate` получает белый список
  чатов: `allow_chat(platform, chat_id)` и `authorize(platform, user_id, *,
  chat_id=None)`; чат вне непустого списка запрещён даже при `allow_all`,
  старый вызов без `chat_id` работает как раньше, пустой список — без
  ограничений. Конфигурация: `allowed_chats` и per-platform `require_mention`
  (строгий разбор, `null` — наследовать глобальное),
  `GatewayConfig.addressing_policy(platform=None)`, `build_authorizer` раздаёт
  `allowed_chats`.
- **Команды и маршрутизация.** Новый `gateway/commands.py`:
  `handle_builtin_command(event)` для `/start`, `/help`, `/id` без вызова
  модели; `/id` показывает платформу, вид чата, chat_id, user_id и подсказку
  про `allowed_chats`/`require_mention` для группы/канала. Рантайм выбирает
  политику адресации по платформе, передаёт `event_command_handler` и
  цитирует исходное сообщение (`message_id` → `reply_to`) только в первой
  части ответа; `bot_started`/callback идут без ссылки. Ответ в группу/канал
  уходит в `chat_id`, а не в `user_id`.
- **Отправка файлов из чата (T10).** Инструмент `send_file(path, caption="")`
  в новом тулсете `chat` (не входит в умолчание, включается через
  `toolsets.enabled`). Контекст доставки привязывается к обработке события
  (contextvars) и сбрасывается в `finally`; путь только внутри рабочей
  области, секретные имена запрещены, потолок 50 МБ, вне чата — ошибка.
- **Навык `max-community`.** Шаблон `docs/skills/max-community/SKILL.md`:
  адресация, команды, доступ и YAML, каналы, лимит 4000, вложения,
  ограничения, диагностика.
- **CLI.** `prokop gateway status` отражает `allowed_chats` и
  `require_mention` по платформам и `toolsets.enabled` (включая `chat`).

## Capabilities

### New Capabilities

Новых capability нет: волна уточняет существующие `gateway`, `messaging`,
`cli`, `tools`.

### Modified Capabilities

- `gateway`: встроенные команды бота, белый список чатов и per-platform
  адресация, цитирование исходного сообщения при ответе, изоляция сессий по
  чатам.
- `messaging`: поле `message_id` события, новые события и эхо-цикл MAX,
  авторизация с учётом `allowed_chats`, адресация ответа в чат/канал,
  отправка файла из чата через адаптер.
- `cli`: `gateway status` показывает `allowed_chats`, per-platform
  `require_mention` и включённые тулсеты (включая `chat`).
- `tools`: тулсет `chat` и инструмент `send_file`.

## Impact

- **Код:** `gateway/events.py`, `gateway/auth.py`, `gateway/config.py`,
  `gateway/max.py`, новый `gateway/commands.py`, `gateway/engine.py`,
  `gateway/runtime.py`, новый `gateway/chat_scope.py`, новый
  `tools/chat_file.py`, `tools/toolsets.py`, `cli/*` (status и проводка).
- **Документация:** `docs/skills/max-community/SKILL.md`.
- **Конфиг профиля:** `gateway.platforms.<name>.allowed_chats`,
  `gateway.platforms.<name>.require_mention`, `toolsets.enabled` с `chat`.
- **Зависимости:** новых нет.
- **Совместимость:** старый конструктор `InboundEvent`, вызов
  `authorize(platform, user_id)` и `addressing_policy()` без аргументов не
  меняются; новые поля и ключи имеют безопасные умолчания.
- **Тесты:** без сети (MockTransport/фейковые адаптеры).

## Non-Goals

- Скачивание входящих медиа MAX (`fetch_attachment` для MAX — `None`;
  отдельный change).
- Ответы на сообщения в треды тем MAX: треды платформа в отправке не
  поддерживает, цитирование — только `link` типа `reply`.
- Отправка файлов в VK и неподдерживающие платформы — `{"error": ...}`.
- Публикация бота в группы/каналы без прав администратора — платформа
  отклоняет, гейтвей сообщает категорию ошибки.
- Live-проверка упоминаний и прав администратора на боевом боте — после
  релиза.
