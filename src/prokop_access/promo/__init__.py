"""Промокоды кампании: формат, выдача, активация, план и стоп-лист."""

from __future__ import annotations

from prokop_access.promo.codes import (
    ALPHABET,
    CHANNELS,
    channel_of,
    generate_code,
    is_valid_code,
    normalize_code,
)
from prokop_access.promo.commands import AccessCommands, CommandRequest, parse_command
from prokop_access.promo.service import (
    ActivationResult,
    CampaignStatus,
    PlanInfo,
    PromoService,
)
from prokop_access.promo.store import PromoStore

__all__ = [
    "ALPHABET",
    "AccessCommands",
    "ActivationResult",
    "CHANNELS",
    "CampaignStatus",
    "CommandRequest",
    "PlanInfo",
    "PromoService",
    "PromoStore",
    "channel_of",
    "generate_code",
    "is_valid_code",
    "normalize_code",
    "parse_command",
]
