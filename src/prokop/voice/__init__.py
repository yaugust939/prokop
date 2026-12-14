"""Голосовой контур PROKOP (0.13.0).

Пакет собирает конфигурацию, ошибки, движки речи (OpenAI-совместимый HTTP и
локальная команда argv), сервис распознавания/синтеза и приём входящего
голоса из гейтвея.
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
from prokop.voice.engines import (
    MAX_TTS_OUTPUT_BYTES,
    CommandSttEngine,
    CommandTtsEngine,
    HttpSttEngine,
    HttpTtsEngine,
    SttEngine,
    TtsEngine,
    audio_mime_type,
    build_stt_engine,
    build_tts_engine,
    engine_env,
)
from prokop.voice.errors import VoiceError, VoiceErrorCategory
from prokop.voice.ingest import VoiceIngest
from prokop.voice.service import (
    MAX_TTS_INPUT_CHARS,
    VoiceService,
    build_voice_service,
)

__all__ = [
    "AUDIO_EXTENSIONS",
    "TTS_FORMATS",
    "MAX_TTS_INPUT_CHARS",
    "MAX_TTS_OUTPUT_BYTES",
    "SttConfig",
    "TtsConfig",
    "VoiceConfig",
    "VoiceError",
    "VoiceErrorCategory",
    "SttEngine",
    "TtsEngine",
    "HttpSttEngine",
    "HttpTtsEngine",
    "CommandSttEngine",
    "CommandTtsEngine",
    "VoiceService",
    "VoiceIngest",
    "audio_mime_type",
    "build_stt_engine",
    "build_tts_engine",
    "build_voice_service",
    "engine_env",
    "is_loopback_url",
    "voice_config_from_dict",
]
