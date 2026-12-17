"""Тесты секции ``ocr``: дефолты, строгий разбор и сохранение в ``Config``."""

from __future__ import annotations

import pytest

from prokop.config import Config, ConfigError
from prokop.ocr import OcrConfig, ocr_config_from_dict


def test_ocr_defaults_when_section_missing_or_none():
    for data in (None, {}):
        cfg = ocr_config_from_dict(data)
        assert cfg == OcrConfig()
        assert cfg.enabled is False
        assert cfg.provider == "deepseek"
        assert cfg.api_key_env == "DEEPSEEK_API_KEY"
        assert cfg.base_url == "https://api.deepseek.com/v1"
        assert cfg.timeout_s == 180.0
        assert cfg.max_chars == 12000
        assert cfg.purpose == "text_recognition"
        assert cfg.fallback_vision is True
        assert cfg.min_text_chars == 20
        assert cfg.max_file_bytes == 104857600


def test_ocr_full_parse_and_to_dict_roundtrip():
    data = {
        "enabled": True,
        "provider": "deepseek",
        "api_key_env": " MY_OCR_KEY ",
        "base_url": "https://ocr.example.test/v1/",
        "timeout_s": 42,
        "max_chars": 2000,
        "purpose": "rich_layout_recognition",
        "fallback_vision": False,
        "min_text_chars": 0,
        "max_file_bytes": 1048576,
    }
    cfg = ocr_config_from_dict(data)
    assert cfg.enabled is True
    assert cfg.provider == "deepseek"
    assert cfg.api_key_env == "MY_OCR_KEY"
    assert cfg.base_url == "https://ocr.example.test/v1/"
    assert cfg.timeout_s == 42.0
    assert cfg.max_chars == 2000
    assert cfg.purpose == "rich_layout_recognition"
    assert cfg.fallback_vision is False
    assert cfg.min_text_chars == 0
    assert cfg.max_file_bytes == 1048576
    assert ocr_config_from_dict(cfg.to_dict()) == cfg


def test_ocr_integer_float_integral_accepted():
    cfg = ocr_config_from_dict({"max_chars": 500.0, "min_text_chars": 5.0})
    assert cfg.max_chars == 500
    assert cfg.min_text_chars == 5


def test_config_from_dict_preserves_ocr_section_and_defaults():
    config = Config.from_dict({"ocr": {"enabled": True, "max_chars": 500}})
    assert config.ocr == {"enabled": True, "max_chars": 500}
    cfg = ocr_config_from_dict(config.ocr)
    assert cfg.enabled is True
    assert cfg.max_chars == 500

    empty = Config.from_dict({})
    assert empty.ocr == {}
    assert ocr_config_from_dict(empty.ocr).enabled is False

    assert Config.from_dict({"ocr": None}).ocr == {}


def test_config_from_dict_rejects_non_dict_ocr_section():
    with pytest.raises(ConfigError) as excinfo:
        Config.from_dict({"ocr": "deepseek"})
    assert "ocr" in str(excinfo.value)
    with pytest.raises(ConfigError):
        Config.from_dict({"ocr": ["enabled"]})


@pytest.mark.parametrize(
    "data",
    [
        "deepseek",
        ["enabled"],
        123,
    ],
)
def test_ocr_config_non_dict_raises(data):
    with pytest.raises(ConfigError) as excinfo:
        ocr_config_from_dict(data)
    assert "ocr" in str(excinfo.value)


def test_ocr_config_unknown_key_and_api_key_rejected():
    with pytest.raises(ConfigError) as excinfo:
        ocr_config_from_dict({"unknown": 1})
    assert "ocr.unknown" in str(excinfo.value)

    with pytest.raises(ConfigError) as excinfo:
        ocr_config_from_dict({"api_key": "sk-secret"})
    assert "ocr.api_key" in str(excinfo.value)
    assert "api_key_env" in str(excinfo.value)


@pytest.mark.parametrize(
    "data,needle",
    [
        ({"enabled": "true"}, "ocr.enabled"),
        ({"enabled": 1}, "ocr.enabled"),
        ({"fallback_vision": "no"}, "ocr.fallback_vision"),
        ({"provider": "other"}, "ocr.provider"),
        ({"provider": 1}, "ocr.provider"),
        ({"purpose": "unknown"}, "ocr.purpose"),
        ({"purpose": 1}, "ocr.purpose"),
        ({"api_key_env": ""}, "ocr.api_key_env"),
        ({"api_key_env": "   "}, "ocr.api_key_env"),
        ({"api_key_env": 123}, "ocr.api_key_env"),
        ({"api_key_env": "BAD ENV"}, "ocr.api_key_env"),
        ({"base_url": ""}, "ocr.base_url"),
        ({"base_url": "ftp://example.test/v1"}, "ocr.base_url"),
        ({"base_url": "https://user:pass@example.test/v1"}, "ocr.base_url"),
        ({"base_url": "https://"}, "ocr.base_url"),
        ({"base_url": 123}, "ocr.base_url"),
        ({"timeout_s": 9.9}, "ocr.timeout_s"),
        ({"timeout_s": 3600.1}, "ocr.timeout_s"),
        ({"timeout_s": True}, "ocr.timeout_s"),
        ({"timeout_s": "180"}, "ocr.timeout_s"),
        ({"timeout_s": float("nan")}, "ocr.timeout_s"),
        ({"max_chars": 199}, "ocr.max_chars"),
        ({"max_chars": 200001}, "ocr.max_chars"),
        ({"max_chars": True}, "ocr.max_chars"),
        ({"max_chars": "12000"}, "ocr.max_chars"),
        ({"max_chars": 12.5}, "ocr.max_chars"),
        ({"min_text_chars": -1}, "ocr.min_text_chars"),
        ({"min_text_chars": 100001}, "ocr.min_text_chars"),
        ({"max_file_bytes": 1048575}, "ocr.max_file_bytes"),
        ({"max_file_bytes": 104857601}, "ocr.max_file_bytes"),
        ({"max_file_bytes": False}, "ocr.max_file_bytes"),
    ],
)
def test_ocr_config_strict_errors(data, needle):
    with pytest.raises(ConfigError) as excinfo:
        ocr_config_from_dict(data)
    assert needle in str(excinfo.value)
