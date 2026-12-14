"""Голосовой сервис: проверки входа и вызовы STT/TTS-движков.

Сервис не знает про платформы и HTTP: он принимает байты/файл для
распознавания и текст для синтеза, проверяет лимиты и расширения и
делегирует движку. Ошибки входа — ``VoiceError(invalid)``; ненастроенное
или выключенное направление — ``VoiceError(unsupported)``.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Mapping, Optional

import httpx

from prokop import paths
from prokop.voice.config import AUDIO_EXTENSIONS, VoiceConfig
from prokop.voice.engines import (
    SttEngine,
    TtsEngine,
    build_stt_engine,
    build_tts_engine,
)
from prokop.voice.errors import VoiceError, VoiceErrorCategory

#: Предел длины текста для синтеза (символов).
MAX_TTS_INPUT_CHARS = 10_000


class VoiceService:
    """Распознавание и синтез речи по настройкам ``VoiceConfig``."""

    def __init__(
        self,
        config: VoiceConfig,
        *,
        stt_engine: Optional[SttEngine] = None,
        tts_engine: Optional[TtsEngine] = None,
    ) -> None:
        self.config = config
        self.stt_engine = stt_engine
        self.tts_engine = tts_engine

    # --- распознавание ----------------------------------------------------

    async def transcribe_bytes(
        self, audio: bytes, filename: str = "audio.ogg"
    ) -> str:
        """Распознать байты аудио; проверить размер, расширение и непустоту."""
        if not isinstance(audio, (bytes, bytearray)) or len(audio) == 0:
            raise VoiceError(VoiceErrorCategory.INVALID, "пустое аудио")
        if len(audio) > self.config.max_bytes:
            raise VoiceError(
                VoiceErrorCategory.INVALID,
                f"аудио больше предела {self.config.max_bytes} байт",
            )
        name = str(filename or "")
        suffix = Path(name).suffix.lower()
        if suffix not in AUDIO_EXTENSIONS:
            raise VoiceError(
                VoiceErrorCategory.INVALID,
                f"неподдерживаемое расширение аудио {suffix or '(нет)'}",
            )
        if not self.config.enabled or self.stt_engine is None:
            raise VoiceError(
                VoiceErrorCategory.UNSUPPORTED,
                "распознавание речи не настроено или голос выключен",
            )
        text = await self.stt_engine.transcribe(bytes(audio), filename=name)
        result = str(text or "").strip()
        if not result:
            raise VoiceError(
                VoiceErrorCategory.INVALID, "пустой результат распознавания"
            )
        return result

    async def transcribe_file(self, path: Path | str) -> str:
        """Распознать файл: размер проверяется по stat до чтения."""
        source = Path(path)
        try:
            stat = source.stat()
        except OSError:
            raise VoiceError(VoiceErrorCategory.INVALID, "аудиофайл не найден") from None
        if not source.is_file():
            raise VoiceError(VoiceErrorCategory.INVALID, "путь не является файлом")
        suffix = source.suffix.lower()
        if suffix not in AUDIO_EXTENSIONS:
            raise VoiceError(
                VoiceErrorCategory.INVALID,
                f"неподдерживаемое расширение аудио {suffix or '(нет)'}",
            )
        if stat.st_size == 0:
            raise VoiceError(VoiceErrorCategory.INVALID, "пустой аудиофайл")
        if stat.st_size > self.config.max_bytes:
            raise VoiceError(
                VoiceErrorCategory.INVALID,
                f"аудио больше предела {self.config.max_bytes} байт",
            )
        try:
            audio = source.read_bytes()
        except OSError as exc:
            raise VoiceError(
                VoiceErrorCategory.INVALID,
                f"аудиофайл не прочитан ({type(exc).__name__})",
            ) from None
        return await self.transcribe_bytes(audio, source.name)

    # --- синтез -----------------------------------------------------------

    async def synthesize(self, text: str) -> bytes:
        """Синтезировать текст в байты аудио."""
        if not isinstance(text, str) or not text.strip():
            raise VoiceError(VoiceErrorCategory.INVALID, "пустой текст для синтеза")
        if len(text) > MAX_TTS_INPUT_CHARS:
            raise VoiceError(
                VoiceErrorCategory.INVALID,
                f"текст длиннее {MAX_TTS_INPUT_CHARS} символов",
            )
        if not self.config.enabled or self.tts_engine is None:
            raise VoiceError(
                VoiceErrorCategory.UNSUPPORTED,
                "синтез речи не настроен или голос выключен",
            )
        audio = await self.tts_engine.synthesize(text)
        if not isinstance(audio, (bytes, bytearray)) or len(audio) == 0:
            raise VoiceError(
                VoiceErrorCategory.ENGINE, "движок синтеза вернул пустой результат"
            )
        return bytes(audio)

    async def synthesize_to_file(
        self, text: str, out_path: Path | str
    ) -> Path:
        """Синтезировать и атомарно записать результат в файл."""
        target = Path(out_path)
        audio = await self.synthesize(text)
        tmp_name: Optional[str] = None
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                dir=str(target.parent),
                prefix=f".{target.name}.",
                suffix=".tmp",
            )
            with os.fdopen(fd, "wb") as handle:
                handle.write(audio)
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except OSError:
                    pass
            paths.replace_file(tmp_name, target)
            tmp_name = None
        except OSError as exc:
            raise VoiceError(
                VoiceErrorCategory.INVALID,
                f"не удалось записать файл результата ({type(exc).__name__})",
            ) from None
        finally:
            if tmp_name is not None and os.path.exists(tmp_name):
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
        return target


def build_voice_service(
    config: VoiceConfig,
    env: Optional[Mapping[str, str]] = None,
    *,
    client: Optional[httpx.AsyncClient] = None,
) -> VoiceService:
    """Собрать сервис из ``VoiceConfig``: движки только для включённого голоса.

    Если контур выключен (``enabled: false``) или направление не задано,
    сервис всё равно возвращается, но вызов этого направления поднимает
    ``VoiceError(unsupported)``: фабрика не падает на «выключенном» профиле.
    """
    if not isinstance(config, VoiceConfig):
        raise VoiceError(
            VoiceErrorCategory.INVALID, "ожидается VoiceConfig"
        )
    if not config.enabled:
        return VoiceService(config)
    stt_engine = (
        build_stt_engine(config, env, client=client)
        if config.stt is not None
        else None
    )
    tts_engine = (
        build_tts_engine(config, env, client=client)
        if config.tts is not None
        else None
    )
    return VoiceService(config, stt_engine=stt_engine, tts_engine=tts_engine)
