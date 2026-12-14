"""Ошибки голосового контура.

Каждая ошибка голоса сводится к категории: от неё зависят ретраи (повтор
имеет смысл только для ``timeout`` и ``network``), код возврата CLI и текст
предупреждения гейтвея. Тексты ошибок не содержат токенов и аудиоданных.
"""

from __future__ import annotations

from enum import Enum


class VoiceErrorCategory(str, Enum):
    """Категория ошибки голосового движка или приёма аудио."""

    TIMEOUT = "timeout"
    NETWORK = "network"
    INVALID = "invalid"
    AUTH = "auth"
    ENGINE = "engine"
    UNSUPPORTED = "unsupported"


#: Категории, для которых повтор операции оправдан.
RETRYABLE_CATEGORIES = frozenset(
    {VoiceErrorCategory.TIMEOUT, VoiceErrorCategory.NETWORK}
)


class VoiceError(Exception):
    """Ошибка голосового контура с категорией и безопасным сообщением."""

    def __init__(
        self,
        category: VoiceErrorCategory | str,
        message: str,
    ) -> None:
        self.category = (
            category
            if isinstance(category, VoiceErrorCategory)
            else VoiceErrorCategory(str(category))
        )
        self.message = str(message)
        super().__init__(self.message)

    @property
    def retryable(self) -> bool:
        """Можно ли повторить операцию при данной категории ошибки."""
        return self.category in RETRYABLE_CATEGORIES

    def __str__(self) -> str:
        return self.message
