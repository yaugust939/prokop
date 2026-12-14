"""Адресация входящих событий боту.

Правило домен-нейтрально: факты об упоминании и ответе поставляет адаптер,
здесь проверяется только решение. ЛС адресовано всегда; в группе и канале
нужен явный признак — упоминание бота или ответ на его сообщение. Границы
слова обязательны: ``@bot_extra`` не адресует ``@bot``.
"""

from __future__ import annotations

from prokop.gateway.addressing import (
    REASON_DM,
    REASON_EMPTY,
    REASON_MENTION,
    REASON_POLICY_OFF,
    REASON_REPLY,
    AddressDecision,
    AddressingPolicy,
    command_mentions_bot,
    decide,
    has_mention,
    is_addressed,
    mention_pattern,
)
from prokop.gateway.auth import SenderGate
from prokop.gateway.engine import Gateway
from prokop.gateway.events import Author, InboundEvent, MessageType, Source

BOT = "prokop_bot"


def event(
    text: str = "привет",
    *,
    chat_type: str = "dm",
    chat_id: str = "100",
    mentions_bot: bool = False,
    reply_to_bot: bool = False,
    attachments: list[str] | None = None,
    event_id: str | None = None,
) -> InboundEvent:
    return InboundEvent(
        text=text,
        author=Author("u1", "Иван"),
        source=Source(platform="telegram", chat_type=chat_type, chat_id=chat_id),
        attachments=list(attachments or []),
        mentions_bot=mentions_bot,
        reply_to_bot=reply_to_bot,
        event_id=event_id,
    )


# --- личный диалог --------------------------------------------------------


def test_dm_is_addressed_without_mention():
    decision = decide(event("просто вопрос"))
    assert decision.addressed is True
    assert decision.reason == REASON_DM


def test_dm_is_addressed_even_when_empty():
    """В ЛС человек пишет боту: пустое сообщение всё равно адресовано."""
    assert is_addressed(event("")) is True
    assert is_addressed(event("   ")) is True


def test_dm_ignores_policy_require_mention():
    policy = AddressingPolicy(require_mention=True)
    assert is_addressed(event("вопрос", chat_type="dm"), policy) is True


# --- группа и канал -------------------------------------------------------


def test_group_without_mention_is_not_addressed():
    assert is_addressed(event("реплика в воздух", chat_type="group")) is False


def test_group_with_mention_is_addressed():
    decision = decide(event("@prokop_bot помоги", chat_type="group", mentions_bot=True))
    assert decision.addressed is True
    assert decision.reason == REASON_MENTION


def test_group_with_reply_to_bot_is_addressed():
    decision = decide(event("уточняю", chat_type="group", reply_to_bot=True))
    assert decision.addressed is True
    assert decision.reason == REASON_REPLY


def test_channel_follows_group_rule():
    assert is_addressed(event("пост", chat_type="channel")) is False
    assert is_addressed(event("пост", chat_type="channel", mentions_bot=True)) is True


def test_group_empty_text_without_attachment_is_not_addressed():
    decision = decide(event("", chat_type="group"))
    assert decision.addressed is False
    assert decision.reason == REASON_EMPTY


def test_group_empty_text_with_attachment_is_not_addressed():
    decision = decide(event("", chat_type="group", attachments=["file-1"]))
    assert decision.addressed is False
    assert decision.reason != REASON_EMPTY


def test_policy_without_mention_requirement_addresses_group():
    policy = AddressingPolicy(require_mention=False)
    decision = decide(event("реплика", chat_type="group"), policy)
    assert decision.addressed is True
    assert decision.reason == REASON_POLICY_OFF


def test_policy_without_mention_requirement_keeps_dm_rule():
    policy = AddressingPolicy(require_mention=False)
    assert decide(event("x", chat_type="dm"), policy).reason == REASON_DM


def test_decision_is_truthy_when_addressed():
    assert bool(AddressDecision(True, REASON_DM)) is True
    assert bool(AddressDecision(False, REASON_EMPTY)) is False


# --- границы слова --------------------------------------------------------


def test_mention_pattern_requires_whole_name():
    assert has_mention("привет @prokop_bot, помоги", BOT) is True
    assert has_mention("@prokop_bot_extra привет", BOT) is False
    assert has_mention("почта@prokop_bot", BOT) is False


def test_mention_is_case_insensitive():
    assert has_mention("@Prokop_Bot привет", BOT) is True


def test_mention_pattern_none_for_empty_name():
    assert mention_pattern("") is None
    assert mention_pattern("@") is None
    assert has_mention("@prokop_bot", "") is False


def test_mention_at_start_and_end_of_text():
    assert has_mention("@prokop_bot", BOT) is True
    assert has_mention("вопрос @prokop_bot", BOT) is True


def test_command_mention_of_bot():
    assert command_mentions_bot("/start@prokop_bot", BOT) is True
    assert command_mentions_bot("/start@PROKOP_BOT", BOT) is True
    assert command_mentions_bot("  /status@prokop_bot  ", BOT) is True


def test_command_mention_of_other_bot():
    assert command_mentions_bot("/start@prokop_bot_extra", BOT) is False
    assert command_mentions_bot("/start@other_bot", BOT) is False


def test_command_without_mention_is_not_addressed():
    assert command_mentions_bot("/start", BOT) is False
    assert command_mentions_bot("start@prokop_bot", BOT) is False
    assert command_mentions_bot("", BOT) is False
    assert command_mentions_bot("/start@prokop_bot", "") is False


def test_similar_username_does_not_address_bot_event():
    """Событие с упоминанием похожего имени не адресуется: признака нет."""
    assert is_addressed(event("@prokop_bot_extra", chat_type="group")) is False


# --- совместимость события ------------------------------------------------


def test_new_fields_default_and_old_construction_works():
    legacy = InboundEvent(
        "привет",
        Author("u1"),
        Source(platform="telegram", chat_type="dm", chat_id="100"),
        MessageType.TEXT,
        ["a"],
        "7",
    )
    assert legacy.event_id is None
    assert legacy.mentions_bot is False
    assert legacy.reply_to_bot is False
    assert legacy.reply_to == "7"
    assert legacy.session_key == "telegram:dm:100"


def test_event_keeps_event_id_and_marks():
    marked = event("@prokop_bot", chat_type="group", mentions_bot=True, event_id="42")
    assert marked.event_id == "42"
    assert marked.mentions_bot is True


def test_gateway_constructs_with_legacy_arguments():
    """Новые поля события не потребовали правок конструктора гейтвея."""

    async def run_turn(session: str, text: str) -> str:
        return "ок"

    gateway = Gateway(run_turn, authorizer=SenderGate(allow_all=True))
    assert gateway is not None
