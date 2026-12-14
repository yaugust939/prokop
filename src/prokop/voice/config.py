"""Конфигурация голосового контура (секция ``voice``).

Голос выключен по умолчанию: сеть, микрофон и внешние движки включаются
человеком явно. Разбор секции строгий — опечатка в ключе, неверный движок,
лишний для направления ключ или внешний URL без ``allow_remote: true`` дают
:class:`prokop.config.ConfigError`.

Схема секции::

    voice:
      enabled: true
      language: ru
      max_bytes: 20971520
      allow_remote: false
      stt:
        engine: http            # http | command
        url: http://127.0.0.1:8080/transcribe
        token_env: PROKOP_STT_TOKEN
        timeout: 60
      tts:
        engine: command         # http | command
        command: ["piper", "--model", "ru.onnx", "--output_file", "{output}"]
        timeout: 30
        format: wav

Значения токенов в конфиге не хранятся: ``token_env`` — только имя
переменной окружения. Адреса по умолчанию не подставляются: движок ``http``
без явного ``url`` — ошибка конфигурации.
"""

from __future__ import annotations

import ipaddress
import math
import re
from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import urlsplit

from prokop.config import ConfigError

#: Язык распознавания и синтеза по умолчанию (RU приоритет).
DEFAULT_LANGUAGE = "ru"

#: Предел размера входящего аудио по умолчанию — 20 MiB.
DEFAULT_MAX_BYTES = 20 * 1024 * 1024

#: Таймауты движков по умолчанию, секунд.
DEFAULT_STT_TIMEOUT = 60
DEFAULT_TTS_TIMEOUT = 30

#: Формат синтезированного аудио по умолчанию.
DEFAULT_TTS_FORMAT = "wav"

#: Внешние адреса запрещены, пока человек не подтвердил их явно.
DEFAULT_ALLOW_REMOTE = False

#: Допустимые движки.
ENGINES = frozenset({"http", "command"})

#: Ключи секции ``voice``.
VOICE_KEYS = frozenset(
    {"enabled", "language", "max_bytes", "allow_remote", "stt", "tts"}
)

#: Ключи описания STT-движка.
#: ``language``/``model`` — необязательные поля OpenAI-совместимого запроса.
STT_KEYS = frozenset(
    {"engine", "url", "command", "token_env", "timeout", "language", "model"}
)

#: Ключи описания TTS-движка (``format``, ``model``, ``voice`` — синтеза).
TTS_KEYS = frozenset(
    {
        "engine",
        "url",
        "command",
        "token_env",
        "timeout",
        "format",
        "model",
        "voice",
    }
)

#: Расширения аудиофайлов, которые принимает голосовой контур (нижний регистр).
AUDIO_EXTENSIONS = frozenset(
    {
        ".ogg",
        ".oga",
        ".opus",
        ".mp3",
        ".m4a",
        ".wav",
        ".flac",
        ".aac",
        ".webm",
        ".amr",
    }
)

#: Форматы, которые может вернуть TTS.
TTS_FORMATS = frozenset({"wav", "mp3", "ogg", "oga", "opus", "flac"})

#: Имя переменной окружения: только буквы, цифры и подчёркивание.
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_TRUE_STRINGS = frozenset({"1", "true", "yes", "on", "y", "да"})
_FALSE_STRINGS = frozenset({"0", "false", "no", "off", "n", "нет", "выкл", ""})


def is_loopback_url(url: str) -> bool:
    """Является ли адрес локальным (``localhost``, ``127.0.0.0/8``, ``::1``).

    Функция проверяет только хост; схему адреса проверяет разбор конфигурации.
    """
    if not isinstance(url, str) or not url.strip():
        return False
    try:
        parsed = urlsplit(url.strip())
        host = parsed.hostname
    except ValueError:
        return False
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return False
    if not host:
        return False
    host = host.strip().lower().rstrip(".")
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _as_bool(value: Any, *, name: str, default: bool = False) -> bool:
    """Разобрать флаг из bool/строки/числа; мусор — ошибка конфигурации."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in _TRUE_STRINGS:
            return True
        if text in _FALSE_STRINGS:
            return False
        raise ConfigError(f"voice.{name}: ожидается логическое значение, получено {value!r}")
    if isinstance(value, (int, float)):
        return bool(value)
    raise ConfigError(f"voice.{name}: ожидается логическое значение, получено {value!r}")


def _as_max_bytes(value: Any) -> int:
    """Разобрать положительный предел размера в байтах."""
    if isinstance(value, bool) or value is None:
        raise ConfigError(f"voice.max_bytes: ожидается положительное целое, получено {value!r}")
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ConfigError(f"voice.max_bytes: ожидается положительное целое, получено {value!r}")
    if number <= 0:
        raise ConfigError("voice.max_bytes: значение должно быть больше нуля")
    return number


def _as_timeout(value: Any, *, name: str) -> float | int:
    """Разобрать положительный таймаут в секундах."""
    if isinstance(value, bool) or value is None:
        raise ConfigError(f"voice.{name}.timeout: ожидается положительное число секунд")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ConfigError(
            f"voice.{name}.timeout: ожидается число секунд, получено {value!r}"
        )
    if not math.isfinite(number) or number <= 0:
        raise ConfigError(f"voice.{name}.timeout: значение должно быть больше нуля")
    return int(number) if number.is_integer() else number


def _optional_string(value: Any, *, name: str) -> Optional[str]:
    """Необязательная строка (язык, модель, голос): пусто/не строка — ошибка."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"voice.{name}: ожидается непустая строка")
    return value.strip()


def _parse_token_env(value: Any, *, name: str) -> Optional[str]:
    """Проверить, что ``token_env`` — только имя переменной окружения."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConfigError(
            f"voice.{name}.token_env: ожидается имя переменной окружения, "
            f"получено {type(value).__name__}"
        )
    text = value.strip()
    if not _ENV_NAME_RE.fullmatch(text):
        raise ConfigError(
            f"voice.{name}.token_env: ожидается имя переменной окружения "
            "(буквы, цифры, подчёркивание), значение токена в конфиге не хранится"
        )
    return text


@dataclass
class SttConfig:
    """Настройки распознавания речи (STT)."""

    engine: str
    url: Optional[str] = None
    command: Optional[list[str]] = None
    token_env: Optional[str] = None
    timeout: float = DEFAULT_STT_TIMEOUT
    #: Язык распознавания (перекрывает ``voice.language``, если задан).
    language: Optional[str] = None
    #: Модель движка (необязательное поле OpenAI-совместимого протокола).
    model: Optional[str] = None


@dataclass
class TtsConfig:
    """Настройки синтеза речи (TTS)."""

    engine: str
    url: Optional[str] = None
    command: Optional[list[str]] = None
    token_env: Optional[str] = None
    timeout: float = DEFAULT_TTS_TIMEOUT
    format: str = DEFAULT_TTS_FORMAT
    #: Модель и голос движка (необязательные поля OpenAI-совместимого протокола).
    model: Optional[str] = None
    voice: Optional[str] = None


@dataclass
class VoiceConfig:
    """Конфигурация голосового контура профиля."""

    enabled: bool = False
    language: str = DEFAULT_LANGUAGE
    max_bytes: int = DEFAULT_MAX_BYTES
    allow_remote: bool = DEFAULT_ALLOW_REMOTE
    stt: Optional[SttConfig] = None
    tts: Optional[TtsConfig] = None


def _parse_direction(
    name: str,
    data: Any,
    *,
    allow_remote: bool,
    is_tts: bool,
) -> SttConfig | TtsConfig:
    """Разобрать описание одного направления (``stt`` или ``tts``)."""
    if not isinstance(data, dict):
        raise ConfigError(
            f"voice.{name}: ожидается словарь, получено {type(data).__name__}"
        )
    allowed = TTS_KEYS if is_tts else STT_KEYS
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise ConfigError(f"voice.{name}: неизвестные ключи {', '.join(unknown)}")

    engine_raw = data.get("engine")
    if not isinstance(engine_raw, str) or not engine_raw.strip():
        raise ConfigError(f"voice.{name}.engine: обязателен (http или command)")
    engine = engine_raw.strip().lower()
    if engine not in ENGINES:
        raise ConfigError(
            f"voice.{name}.engine: ожидается http или command, получено {engine_raw!r}"
        )

    timeout = (
        _as_timeout(data["timeout"], name=name)
        if "timeout" in data
        else (DEFAULT_TTS_TIMEOUT if is_tts else DEFAULT_STT_TIMEOUT)
    )
    language = (
        None
        if is_tts
        else _optional_string(data.get("language"), name=f"{name}.language")
    )
    model = _optional_string(data.get("model"), name=f"{name}.model")
    voice = (
        _optional_string(data.get("voice"), name=f"{name}.voice")
        if is_tts
        else None
    )

    if engine == "http":
        if "command" in data:
            raise ConfigError(
                f"voice.{name}: engine http не принимает command (shell не используется)"
            )
        url_raw = data.get("url")
        if not isinstance(url_raw, str) or not url_raw.strip():
            raise ConfigError(f"voice.{name}.url: обязателен для engine http")
        url = url_raw.strip()
        try:
            parsed = urlsplit(url)
            hostname = parsed.hostname
        except ValueError:
            raise ConfigError(f"voice.{name}.url: некорректный адрес")
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc or not hostname:
            raise ConfigError(
                f"voice.{name}.url: ожидается адрес http:// или https://"
            )
        if not is_loopback_url(url) and not allow_remote:
            raise ConfigError(
                f"voice.{name}.url: внешний адрес {hostname} запрещён без "
                "voice.allow_remote: true (по умолчанию только loopback)"
            )
        token_env = _parse_token_env(data.get("token_env"), name=name)
        if is_tts:
            fmt = data.get("format", DEFAULT_TTS_FORMAT)
            if not isinstance(fmt, str) or fmt.strip().lower() not in TTS_FORMATS:
                raise ConfigError(
                    f"voice.tts.format: ожидается одно из {', '.join(sorted(TTS_FORMATS))}"
                )
            return TtsConfig(
                engine=engine,
                url=url,
                token_env=token_env,
                timeout=timeout,
                format=fmt.strip().lower(),
                model=model,
                voice=voice,
            )
        return SttConfig(
            engine=engine,
            url=url,
            token_env=token_env,
            timeout=timeout,
            language=language,
            model=model,
        )

    # engine == "command"
    if "url" in data:
        raise ConfigError(f"voice.{name}: engine command не принимает url")
    if "token_env" in data:
        raise ConfigError(f"voice.{name}: engine command не принимает token_env")
    raw_command = data.get("command")
    if isinstance(raw_command, str):
        raise ConfigError(
            f"voice.{name}.command: ожидается список аргументов argv, "
            "а не строка (shell не используется)"
        )
    if not isinstance(raw_command, (list, tuple)) or not raw_command:
        raise ConfigError(
            f"voice.{name}.command: обязателен непустой список аргументов argv"
        )
    command: list[str] = []
    for index, item in enumerate(raw_command):
        if not isinstance(item, str) or not item.strip():
            raise ConfigError(
                f"voice.{name}.command[{index}]: ожидается непустая строка аргумента"
            )
        command.append(item)
    if is_tts and not any("{output}" in item for item in command):
        raise ConfigError(
            "voice.tts.command: для TTS обязателен плейсхолдер {output} "
            "(путь к файлу результата)"
        )
    if is_tts:
        fmt = data.get("format", DEFAULT_TTS_FORMAT)
        if not isinstance(fmt, str) or fmt.strip().lower() not in TTS_FORMATS:
            raise ConfigError(
                f"voice.tts.format: ожидается одно из {', '.join(sorted(TTS_FORMATS))}"
            )
        return TtsConfig(
            engine=engine,
            command=command,
            timeout=timeout,
            format=fmt.strip().lower(),
            model=model,
            voice=voice,
        )
    return SttConfig(
        engine=engine,
        command=command,
        timeout=timeout,
        language=language,
        model=model,
    )


def voice_config_from_dict(data: Any) -> VoiceConfig:
    """Собрать конфигурацию голоса из секции ``voice`` профиля.

    ``None`` или пустая секция дают выключенный контур с умолчаниями.
    Любая ошибка формы — :class:`prokop.config.ConfigError`.
    """
    if data is None:
        return VoiceConfig()
    if not isinstance(data, dict):
        raise ConfigError(
            "секция voice должна быть словарём, получено "
            f"{type(data).__name__}: ожидается voice: {{enabled: true, stt: ..., tts: ...}}"
        )

    unknown = sorted(set(data) - VOICE_KEYS)
    if unknown:
        raise ConfigError(f"voice: неизвестные ключи {', '.join(unknown)}")

    enabled = _as_bool(data.get("enabled"), name="enabled", default=False)
    allow_remote = _as_bool(
        data.get("allow_remote"), name="allow_remote", default=DEFAULT_ALLOW_REMOTE
    )

    language_raw = data.get("language", DEFAULT_LANGUAGE)
    if not isinstance(language_raw, str) or not language_raw.strip():
        raise ConfigError("voice.language: ожидается непустая строка языка (например, ru)")
    language = language_raw.strip()

    max_bytes = (
        _as_max_bytes(data["max_bytes"])
        if "max_bytes" in data
        else DEFAULT_MAX_BYTES
    )

    stt: Optional[SttConfig] = None
    if data.get("stt") is not None:
        parsed_stt = _parse_direction(
            "stt", data["stt"], allow_remote=allow_remote, is_tts=False
        )
        assert isinstance(parsed_stt, SttConfig)
        stt = parsed_stt

    tts: Optional[TtsConfig] = None
    if data.get("tts") is not None:
        parsed_tts = _parse_direction(
            "tts", data["tts"], allow_remote=allow_remote, is_tts=True
        )
        assert isinstance(parsed_tts, TtsConfig)
        tts = parsed_tts

    if enabled and stt is None and tts is None:
        raise ConfigError(
            "voice.enabled: true требует хотя бы одного из stt или tts"
        )

    return VoiceConfig(
        enabled=enabled,
        language=language,
        max_bytes=max_bytes,
        allow_remote=allow_remote,
        stt=stt,
        tts=tts,
    )
