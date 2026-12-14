"""Политика адресации входящих событий боту.

В личном диалоге человек пишет боту — сообщение адресовано всегда. В группе
и канале бот не должен отвечать на каждую реплику: событие адресовано, только
если бота упомянули или ответили на его сообщение. Политика
:class:`AddressingPolicy` позволяет снять требование упоминания для групп,
где бот — единственный участник-робот.

Факты о платформе поставляет адаптер: он заполняет ``mentions_bot`` и
``reply_to_bot`` в событии. Здесь только правило, поэтому проверка не требует
сети и не знает разметки конкретной платформы.

Границы слова — часть правила: упоминание сравнивается с именем бота целиком,
поэтому ``@bot_extra`` не адресует ``@bot``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from prokop.gateway.events import InboundEvent
from prokop.gateway.keys import CHANNEL, DM, GROUP

#: Причины решения об адресации.
REASON_DM = "dm"
REASON_MENTION = "mention"
REASON_REPLY = "reply"
REASON_POLICY_OFF = "policy_off"
REASON_EMPTY = "empty"
REASON_NOT_ADDRESSED = "not_addressed"

#: Виды чатов, где действует правило с требованием упоминания.
GROUP_KINDS = frozenset({GROUP, CHANNEL})


@dataclass(frozen=True)
class AddressingPolicy:
    """Политика адресации бота в групповых чатах.

    ``require_mention=True`` (по умолчанию) — в группе нужен явный признак:
    упоминание бота или ответ на его сообщение.
    """

    require_mention: bool = True


@dataclass(frozen=True)
class AddressDecision:
    """Решение об адресации события."""

    addressed: bool
    reason: str

    def __bool__(self) -> bool:
        return self.addressed


#: Политика по умолчанию: в группе требуется упоминание или ответ.
DEFAULT_POLICY = AddressingPolicy()


def mention_pattern(username: str) -> re.Pattern[str] | None:
    """Шаблон упоминания ``@<username>`` с проверкой границы слова.

    Совпадение не находится, если сразу после имени продолжается слово
    (``@bot_extra``) или перед ``@`` стоит слово (``почта@bot``).
    """
    name = (username or "").strip().lstrip("@")
    if not name:
        return None
    return re.compile(
        rf"(?<![\w@])@{re.escape(name)}(?![\w])",
        re.IGNORECASE,
    )


def has_mention(text: str, username: str) -> bool:
    """Содержит ли текст упоминание ``@<username>`` как отдельное слово."""
    pattern = mention_pattern(username)
    if pattern is None or not text:
        return False
    return pattern.search(text) is not None


def command_mentions_bot(text: str, username: str) -> bool:
    """Адресована ли команда боту явно: ``/start@bot``.

    Сравнение идёт по полному имени: ``/start@bot_extra`` не считается
    обращением к ``bot``.
    """
    name = (username or "").strip().lstrip("@").lower()
    if not name:
        return False
    token = (text or "").strip().split(None, 1)
    if not token:
        return False
    head = token[0]
    if not head.startswith("/") or "@" not in head:
        return False
    _command, _, target = head.partition("@")
    return target.strip().lower() == name


def decide(
    event: InboundEvent,
    policy: AddressingPolicy | None = None,
) -> AddressDecision:
    """Полное решение об адресации события."""
    policy = policy or DEFAULT_POLICY
    if event.source.chat_type == DM:
        return AddressDecision(True, REASON_DM)

    if not policy.require_mention and event.source.chat_type in GROUP_KINDS:
        return AddressDecision(True, REASON_POLICY_OFF)

    if event.reply_to_bot:
        return AddressDecision(True, REASON_REPLY)
    if event.mentions_bot:
        return AddressDecision(True, REASON_MENTION)

    if not event.text.strip() and not event.attachments:
        return AddressDecision(False, REASON_EMPTY)
    return AddressDecision(False, REASON_NOT_ADDRESSED)


def is_addressed(
    event: InboundEvent,
    policy: AddressingPolicy | None = None,
) -> bool:
    """Адресовано ли событие боту с учётом политики."""
    return decide(event, policy).addressed
