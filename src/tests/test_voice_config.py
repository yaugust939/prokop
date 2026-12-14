"""Тесты конфигурации и ошибок голосового контура (секция ``voice``).

Проверяются правила строгого разбора: opt-in, неизвестные ключи любого
уровня, обязательный движок ``http|command``, запрет внешних URL без
``allow_remote``, argv-список без shell, запрет токенов в конфиге,
loopback по умолчанию. Сеть не используется.
"""

from __future__ import annotations

import pytest

from prokop.config import Config, ConfigError, load_config, save_config
from prokop.voice import (
    AUDIO_EXTENSIONS,
    TTS_FORMATS,
    SttConfig,
    TtsConfig,
    VoiceConfig,
    VoiceError,
    VoiceErrorCategory,
    is_loopback_url,
    voice_config_from_dict,
)

LOOPBACK_URL = "http://127.0.0.1:8080/transcribe"
REMOTE_URL = "https://stt.example.com/v1/transcribe"
TTS_LOOPBACK_URL = "http://localhost:9000/say"


def http_stt(**extra):
    return {"engine": "http", "url": LOOPBACK_URL, **extra}


def http_tts(**extra):
    return {"engine": "http", "url": TTS_LOOPBACK_URL, **extra}


def cmd_stt(command=None, **extra):
    return {
        "engine": "command",
        "command": command if command is not None else ["stt", "{input}"],
        **extra,
    }


def cmd_tts(command=None, **extra):
    return {
        "engine": "command",
        "command": command if command is not None else ["tts", "{output}"],
        **extra,
    }


# --- ошибки голоса --------------------------------------------------------


def test_voice_error_categories_cover_contract():
    assert {item.value for item in VoiceErrorCategory} == {
        "timeout",
        "network",
        "invalid",
        "auth",
        "engine",
        "unsupported",
    }


def test_voice_error_retryable_only_timeout_and_network():
    for category in VoiceErrorCategory:
        error = VoiceError(category, "сбой")
        assert error.category is category
        assert error.message == "сбой"
        assert str(error) == "сбой"
        expected = category in {
            VoiceErrorCategory.TIMEOUT,
            VoiceErrorCategory.NETWORK,
        }
        assert error.retryable is expected


def test_voice_error_accepts_category_string():
    error = VoiceError("timeout", "долго")
    assert error.category is VoiceErrorCategory.TIMEOUT
    assert error.retryable is True


def test_voice_error_rejects_unknown_category():
    with pytest.raises(ValueError):
        VoiceError("mystery", "x")


# --- умолчания и секция Config --------------------------------------------


def test_voice_defaults_are_off_and_safe():
    cfg = voice_config_from_dict(None)
    assert cfg == VoiceConfig()
    assert cfg.enabled is False
    assert cfg.language == "ru"
    assert cfg.max_bytes == 20_971_520
    assert cfg.allow_remote is False
    assert cfg.stt is None
    assert cfg.tts is None


def test_empty_voice_section_gives_defaults():
    assert voice_config_from_dict({}) == VoiceConfig()


def test_config_without_voice_section_is_empty():
    config = Config.from_dict({})
    assert config.voice == {}
    assert config.to_dict()["voice"] == {}


def test_config_rejects_non_dict_voice_section():
    with pytest.raises(ConfigError):
        Config.from_dict({"voice": "да"})


def test_config_voice_roundtrip_through_yaml(home):
    section = {
        "enabled": True,
        "language": "ru",
        "max_bytes": 1024,
        "allow_remote": False,
        "stt": {"engine": "http", "url": LOOPBACK_URL},
        "tts": {"engine": "command", "command": ["tts", "{output}"]},
    }
    config = Config.from_dict({"voice": section})
    save_config(config, home)
    loaded = load_config(home)
    assert loaded.voice == section
    assert Config.from_dict(config.to_dict()).voice == section


def test_voice_config_from_non_dict_rejected():
    with pytest.raises(ConfigError):
        voice_config_from_dict("голос")
    with pytest.raises(ConfigError):
        voice_config_from_dict([])


# --- строгость ключей ------------------------------------------------------


def test_unknown_top_level_key_rejected():
    with pytest.raises(ConfigError):
        voice_config_from_dict({"enabled": True, "stt": http_stt(), "model": "x"})


def test_unknown_direction_key_rejected():
    with pytest.raises(ConfigError):
        voice_config_from_dict({"stt": http_stt(extra="x")})
    with pytest.raises(ConfigError):
        voice_config_from_dict({"tts": http_tts(speed=2)})
    with pytest.raises(ConfigError):
        voice_config_from_dict({"stt": http_stt(voice="alloy")})
    with pytest.raises(ConfigError):
        voice_config_from_dict({"tts": http_tts(language="ru")})


def test_optional_language_model_voice_parsed():
    cfg = voice_config_from_dict(
        {
            "enabled": True,
            "language": "ru",
            "stt": http_stt(language="en", model="whisper-1"),
            "tts": http_tts(model="tts-1", voice="alloy"),
        }
    )
    assert cfg.stt.language == "en"
    assert cfg.stt.model == "whisper-1"
    assert cfg.tts.model == "tts-1"
    assert cfg.tts.voice == "alloy"

    bare = voice_config_from_dict({"stt": http_stt(), "tts": http_tts()})
    assert bare.stt.language is None
    assert bare.stt.model is None
    assert bare.tts.model is None
    assert bare.tts.voice is None


def test_optional_engine_fields_validate_strings():
    for bad in ("", "   ", 42):
        with pytest.raises(ConfigError):
            voice_config_from_dict({"stt": http_stt(language=bad)})
        with pytest.raises(ConfigError):
            voice_config_from_dict({"stt": http_stt(model=bad)})
        with pytest.raises(ConfigError):
            voice_config_from_dict({"tts": http_tts(model=bad)})
        with pytest.raises(ConfigError):
            voice_config_from_dict({"tts": http_tts(voice=bad)})


def test_stt_rejects_tts_only_format_key():
    with pytest.raises(ConfigError):
        voice_config_from_dict({"stt": http_stt(format="wav")})


def test_direction_must_be_dict():
    with pytest.raises(ConfigError):
        voice_config_from_dict({"stt": "http"})
    with pytest.raises(ConfigError):
        voice_config_from_dict({"tts": ["tts"]})


def test_language_must_be_non_empty_string():
    with pytest.raises(ConfigError):
        voice_config_from_dict({"language": ""})
    with pytest.raises(ConfigError):
        voice_config_from_dict({"language": 42})


def test_max_bytes_must_be_positive_int():
    with pytest.raises(ConfigError):
        voice_config_from_dict({"max_bytes": 0})
    with pytest.raises(ConfigError):
        voice_config_from_dict({"max_bytes": -1})
    with pytest.raises(ConfigError):
        voice_config_from_dict({"max_bytes": "много"})
    with pytest.raises(ConfigError):
        voice_config_from_dict({"max_bytes": True})


def test_enabled_flag_parses_and_defaults_false():
    cfg = voice_config_from_dict({"stt": http_stt(), "tts": http_tts()})
    assert cfg.enabled is False
    cfg = voice_config_from_dict(
        {"enabled": True, "stt": http_stt(), "tts": http_tts()}
    )
    assert cfg.enabled is True


def test_enabled_true_requires_stt_or_tts():
    with pytest.raises(ConfigError):
        voice_config_from_dict({"enabled": True})
    with pytest.raises(ConfigError):
        voice_config_from_dict({"enabled": "да"})


def test_enabled_true_with_only_stt_or_only_tts_is_allowed():
    assert voice_config_from_dict({"enabled": True, "stt": cmd_stt()}).enabled is True
    assert voice_config_from_dict({"enabled": True, "tts": cmd_tts()}).enabled is True


# --- движок: обязательность и допустимые значения -------------------------


def test_engine_is_required_and_validated():
    with pytest.raises(ConfigError):
        voice_config_from_dict({"enabled": True, "stt": {"url": LOOPBACK_URL}})
    with pytest.raises(ConfigError):
        voice_config_from_dict({"stt": {"engine": "", "command": ["x"]}})
    with pytest.raises(ConfigError):
        voice_config_from_dict({"stt": {"engine": "cloud", "url": LOOPBACK_URL}})
    with pytest.raises(ConfigError):
        voice_config_from_dict({"tts": {"engine": 1, "command": ["x", "{output}"]}})


def test_timeouts_defaults_and_validation():
    cfg = voice_config_from_dict(
        {"enabled": True, "stt": http_stt(), "tts": http_tts()}
    )
    assert cfg.stt.timeout == 60
    assert cfg.tts.timeout == 30
    assert cfg.tts.format == "wav"

    custom = voice_config_from_dict(
        {
            "enabled": True,
            "stt": http_stt(timeout=12.5),
            "tts": http_tts(timeout=7),
        }
    )
    assert custom.stt.timeout == 12.5
    assert custom.tts.timeout == 7

    for bad in (0, -1, "долго", True, None):
        with pytest.raises(ConfigError):
            voice_config_from_dict({"stt": http_stt(timeout=bad)})


# --- движок http: url, loopback, allow_remote, command запрещён -----------


def test_http_requires_url_with_http_scheme():
    with pytest.raises(ConfigError):
        voice_config_from_dict({"stt": {"engine": "http"}})
    with pytest.raises(ConfigError):
        voice_config_from_dict({"stt": {"engine": "http", "url": ""}})
    with pytest.raises(ConfigError):
        voice_config_from_dict({"stt": {"engine": "http", "url": "ftp://127.0.0.1/x"}})
    with pytest.raises(ConfigError):
        voice_config_from_dict({"stt": {"engine": "http", "url": "file:///tmp/a"}})
    with pytest.raises(ConfigError):
        voice_config_from_dict({"tts": {"engine": "http", "url": "127.0.0.1:8080"}})


def test_http_loopback_allowed_by_default():
    for url in (
        "http://localhost:8080/transcribe",
        "http://127.0.0.1:8080/transcribe",
        "http://127.0.0.2/transcribe",
        "http://[::1]:8080/transcribe",
        "https://localhost/transcribe",
    ):
        cfg = voice_config_from_dict({"stt": {"engine": "http", "url": url}})
        assert cfg.stt.url == url
        assert cfg.allow_remote is False


def test_http_remote_url_rejected_without_allow_remote():
    with pytest.raises(ConfigError) as excinfo:
        voice_config_from_dict({"stt": http_stt(url=REMOTE_URL)})
    assert "allow_remote" in str(excinfo.value)
    with pytest.raises(ConfigError):
        voice_config_from_dict({"tts": http_tts(url=REMOTE_URL)})


def test_http_remote_url_allowed_with_allow_remote_true():
    cfg = voice_config_from_dict(
        {"allow_remote": True, "enabled": True, "stt": http_stt(url=REMOTE_URL)}
    )
    assert cfg.allow_remote is True
    assert cfg.stt.url == REMOTE_URL


def test_http_forbids_command_key():
    with pytest.raises(ConfigError):
        voice_config_from_dict(
            {"stt": http_stt(command=["whisper", "{input}"])}
        )
    with pytest.raises(ConfigError):
        voice_config_from_dict({"tts": http_tts(command=["tts", "{output}"])})


def test_token_env_only_variable_name():
    cfg = voice_config_from_dict({"stt": http_stt(token_env="PROKOP_STT_TOKEN")})
    assert cfg.stt.token_env == "PROKOP_STT_TOKEN"

    for bad in (
        "sk-live-secret",
        "1TOKEN",
        "TOKEN=value",
        "токен",
        "TOKEN VALUE",
        "",
        123,
    ):
        with pytest.raises(ConfigError):
            voice_config_from_dict({"stt": http_stt(token_env=bad)})


def test_tts_format_defaults_and_validation():
    assert voice_config_from_dict({"tts": http_tts()}).tts.format == "wav"
    assert voice_config_from_dict({"tts": http_tts(format="mp3")}).tts.format == "mp3"
    assert voice_config_from_dict({"tts": http_tts(format="OGG")}).tts.format == "ogg"
    with pytest.raises(ConfigError):
        voice_config_from_dict({"tts": http_tts(format="exe")})
    with pytest.raises(ConfigError):
        voice_config_from_dict({"tts": http_tts(format=123)})


# --- движок command: argv-список без shell -------------------------------


def test_command_must_be_list_of_non_empty_strings():
    with pytest.raises(ConfigError):
        voice_config_from_dict({"stt": {"engine": "command"}})
    with pytest.raises(ConfigError):
        voice_config_from_dict({"stt": {"engine": "command", "command": "stt {input}"}})
    with pytest.raises(ConfigError):
        voice_config_from_dict({"stt": {"engine": "command", "command": []}})
    with pytest.raises(ConfigError):
        voice_config_from_dict({"stt": {"engine": "command", "command": ["stt", ""]}})
    with pytest.raises(ConfigError):
        voice_config_from_dict(
            {"stt": {"engine": "command", "command": ["stt", "   "]}}
        )
    with pytest.raises(ConfigError):
        voice_config_from_dict({"stt": {"engine": "command", "command": ["stt", 1]}})


def test_command_forbids_url_and_token_env():
    with pytest.raises(ConfigError):
        voice_config_from_dict(
            {"stt": {**cmd_stt(), "url": "http://127.0.0.1:1/x"}}
        )
    with pytest.raises(ConfigError):
        voice_config_from_dict({"stt": {**cmd_stt(), "token_env": "TOKEN_ENV"}})
    with pytest.raises(ConfigError):
        voice_config_from_dict(
            {"tts": {**cmd_tts(), "url": "http://127.0.0.1:1/x"}}
        )
    with pytest.raises(ConfigError):
        voice_config_from_dict({"tts": {**cmd_tts(), "token_env": "TOKEN_ENV"}})


def test_command_tts_requires_output_placeholder():
    with pytest.raises(ConfigError) as excinfo:
        voice_config_from_dict(
            {"tts": {"engine": "command", "command": ["piper", "--model", "ru.onnx"]}}
        )
    assert "{output}" in str(excinfo.value)

    cfg = voice_config_from_dict(
        {
            "tts": {
                "engine": "command",
                "command": ["piper", "--model", "ru.onnx", "--output_file", "{output}"],
                "timeout": 30,
                "format": "wav",
            }
        }
    )
    assert cfg.tts.command[-1] == "{output}"
    assert cfg.tts.format == "wav"


def test_command_output_placeholder_can_be_embedded_in_arg():
    cfg = voice_config_from_dict(
        {"tts": {"engine": "command", "command": ["tts", "--out={output}"]}}
    )
    assert cfg.tts.command == ["tts", "--out={output}"]


def test_command_stt_input_optional_and_placeholders_kept():
    cfg = voice_config_from_dict(
        {
            "stt": {
                "engine": "command",
                "command": ["whisper", "--language", "{language}", "{input}"],
            }
        }
    )
    assert cfg.stt.command == ["whisper", "--language", "{language}", "{input}"]
    # Без {input} путь дописывается последним аргументом на уровне движка.
    cfg = voice_config_from_dict({"stt": cmd_stt(command=["stt", "--json"])})
    assert cfg.stt.command == ["stt", "--json"]


def test_http_and_command_produce_typed_configs():
    stt = voice_config_from_dict({"stt": http_stt()}).stt
    tts = voice_config_from_dict({"tts": cmd_tts()}).tts
    assert isinstance(stt, SttConfig)
    assert isinstance(tts, TtsConfig)
    assert stt.engine == "http" and stt.url == LOOPBACK_URL
    assert tts.engine == "command" and tts.command == ["tts", "{output}"]


# --- loopback и константы --------------------------------------------------


def test_is_loopback_url():
    for url in (
        "http://localhost/",
        "http://localhost:8080/x",
        "https://LOCALHOST/x",
        "http://127.0.0.1/x",
        "http://127.10.20.30:5000/x",
        "http://[::1]:8080/x",
    ):
        assert is_loopback_url(url) is True, url
    for url in (
        "https://example.com/x",
        "http://192.168.1.5/x",
        "http://0.0.0.0:8080/x",
        "ftp://localhost/x",
        "",
        "не адрес",
    ):
        assert is_loopback_url(url) is False, url


def test_audio_extensions_and_tts_formats_are_sane():
    assert {".ogg", ".oga", ".wav", ".mp3", ".m4a"} <= set(AUDIO_EXTENSIONS)
    assert all(ext.startswith(".") and ext == ext.lower() for ext in AUDIO_EXTENSIONS)
    assert {"wav", "mp3", "ogg", "flac"} <= set(TTS_FORMATS)
    assert all(fmt == fmt.lower() for fmt in TTS_FORMATS)
