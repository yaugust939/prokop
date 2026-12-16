"""Встроенные команды бота: ``/start``, ``/help``, ``/id``.

Команды обрабатываются до модельного хода и без вызова модели: движок
вызывает :func:`handle_builtin_command` после управляющих команд и до legacy
``command_handler``, кэша и агентного хода. Неавторизованный отправитель до
этого места не доходит (авторизация в движке раньше команд).

Точный первый токен: ``/start``, ``/start@username`` (упоминание бота в
команде), аргументы после команды игнорируются. Управляющие ``/new``,
``/reset``, ``/stop`` обрабатывает движок — здесь они не перехватываются.
Ответы не содержат секретов.
"""

from __future__ import annotations

from typing import Optional

from prokop.gateway.events import InboundEvent

#: Встроенные команды (канонические имена без ``/``).
BUILTIN_COMMANDS: tuple[str, ...] = ("start", "help", "id")

#: Виды чатов, где бот отвечает только на адресованные сообщения.
COMMUNITY_KINDS = frozenset({"group", "channel"})


def _command_name(text: str) -> Optional[str]:
    """Имя команды из первого токена: ``/start``, ``/start@bot``, ``/id@bot``."""
    tokens = str(text or "").strip().split(None, 1)
    if not tokens:
        return None
    head = tokens[0]
    if not head.startswith("/") or len(head) < 2:
        return None
    name, _, _target = head[1:].partition("@")
    name = name.strip().lower()
    return name or None


def _is_community(event: InboundEvent) -> bool:
    return str(event.source.chat_type or "") in COMMUNITY_KINDS


def _start_text(event: InboundEvent) -> str:
    lines = [
        "Привет! Я бот PROKOP.",
        "",
        "Команды:",
        "/help — справка по командам и адресации",
        "/id — показать платформу, чат и пользователя",
    ]
    if _is_community(event):
        lines += [
            "",
            "В группе или канале обращайся ко мне через @username, "
            "/команда@username или ответом на моё сообщение.",
        ]
    return "\n".join(lines)


def _help_text(event: InboundEvent) -> str:
    return "\n".join(
        [
            "Команды бота PROKOP:",
            "/start — приветствие",
            "/help — эта справка",
            "/id — platform, chat_type, chat_id и user_id",
            "/new — начать новую сессию",
            "/reset — сбросить историю сессии",
            "/stop — остановить активный ход",
            "",
            "Адресация:",
            "- в личном диалоге сообщение адресовано боту всегда;",
            "- в группе и канале — упоминание @username, команда "
            "/команда@username или ответ на сообщение бота;",
            "- пустой текст без вложений не адресуется;",
            "- при require_mention: false упоминание в группе не требуется.",
        ]
    )


def _id_text(event: InboundEvent) -> str:
    platform = event.source.platform
    lines = [
        f"platform: {platform}",
        f"chat_type: {event.source.chat_type}",
        f"chat_id: {event.source.chat_id}",
        f"user_id: {event.author.user_id}",
    ]
    if _is_community(event):
        lines += [
            "",
            f"Группа/канал: добавьте chat_id в gateway.platforms.{platform}."
            "allowed_chats, чтобы разрешить этот чат.",
            f"Упоминание: gateway.platforms.{platform}.require_mention "
            "(true — нужно @username или ответ; false — без упоминания).",
        ]
    return "\n".join(lines)


def handle_builtin_command(event: InboundEvent) -> Optional[str]:
    """Обработать встроенную команду события; ``None`` — не встроенная команда."""
    name = _command_name(event.text)
    if name == "start":
        return _start_text(event)
    if name == "help":
        return _help_text(event)
    if name == "id":
        return _id_text(event)
    return None
