"""Приём входящего голоса из гейтвея: вложение → транскрипт.

``VoiceIngest`` соединяет событие платформы и ``VoiceService``: скачивает
первое вложение через необязательный ``adapter.fetch_attachment`` (duck
typing, без импорта гейтвея), проверяет его сервисом и возвращает текст для
замены текста события. Если у события есть подпись (``event.text``), она
сохраняется перед расшифровкой. Все ошибки — :class:`VoiceError`.
"""

from __future__ import annotations

import asyncio
from typing import Any, Optional

from prokop.voice.errors import VoiceError, VoiceErrorCategory
from prokop.voice.service import VoiceService


class VoiceIngest:
    """Превращает входящее аудиособытие в текст (или ``None``)."""

    def __init__(self, service: VoiceService) -> None:
        self.service = service

    async def ingest(self, adapter: Any, event: Any) -> Optional[str]:
        """Скачать вложение события и распознать его.

        Возвращает ``None``, если событие не аудио или без вложений.
        Отсутствие поддержки загрузки у адаптера — ``VoiceError(unsupported)``,
        ошибки входа — ``VoiceError(invalid)``.
        """
        message_type = getattr(event, "message_type", None)
        attachments = list(getattr(event, "attachments", None) or [])
        if getattr(message_type, "value", message_type) != "audio" or not attachments:
            return None

        fetch = getattr(adapter, "fetch_attachment", None)
        if not callable(fetch):
            raise VoiceError(
                VoiceErrorCategory.UNSUPPORTED,
                "адаптер не поддерживает загрузку вложений",
            )
        try:
            fetched = await fetch(attachments[0])
        except asyncio.CancelledError:
            raise
        except VoiceError:
            raise
        except Exception as exc:  # noqa: BLE001 — сбой адаптера не роняет цикл
            raise VoiceError(
                VoiceErrorCategory.NETWORK,
                f"не удалось загрузить вложение ({type(exc).__name__})",
            ) from None
        if fetched is None:
            raise VoiceError(
                VoiceErrorCategory.UNSUPPORTED,
                "платформа не поддерживает загрузку вложений",
            )

        data = getattr(fetched, "data", None)
        filename = str(getattr(fetched, "filename", "") or "audio.ogg")
        if not isinstance(data, (bytes, bytearray)) or len(data) == 0:
            raise VoiceError(VoiceErrorCategory.INVALID, "пустое вложение")
        transcript = await self.service.transcribe_bytes(
            bytes(data), filename=filename
        )
        caption = str(getattr(event, "text", "") or "").strip()
        if caption:
            return f"{caption}\n{transcript}"
        return transcript
