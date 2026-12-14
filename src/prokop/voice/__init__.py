"""Голосовой контур PROKOP (0.13.0, волна 1).

Пакет собирает конфигурацию и ошибки голосового контура. Движки
(``http``/``command``), сервис и приём входящего аудио подключаются
отдельными задачами change ``prokop-voice``.
"""

from prokop.voice.config import (
    AUDIO_EXTENSIONS,
    TTS_FORMATS,
    SttConfig,
    TtsConfig,
    VoiceConfig,
    is_loopback_url,
    voice_config_from_dict,
)
from prokop.voice.errors import VoiceError, VoiceErrorCategory

__all__ = [
    "AUDIO_EXTENSIONS",
    "TTS_FORMATS",
    "SttConfig",
    "TtsConfig",
    "VoiceConfig",
    "VoiceError",
    "VoiceErrorCategory",
    "is_loopback_url",
    "voice_config_from_dict",
]
