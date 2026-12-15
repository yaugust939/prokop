"""Тесты секций конфигурации ``web`` и ``documents`` в ``Config``.

Проверяются: поля по умолчанию (пустые словари), строгая форма секций
(не-словарь → ``ConfigError`` с подсказкой), сохранение/чтение round-trip
через ``from_dict``/``to_dict``/``save_config``/``load_config``. Сеть не
используется.
"""

from __future__ import annotations

import yaml

import pytest

from prokop.config import Config, ConfigError, config_path, load_config, save_config


def test_config_defaults_have_empty_web_and_documents():
    config = Config()
    assert config.web == {}
    assert config.documents == {}
    data = config.to_dict()
    assert data["web"] == {}
    assert data["documents"] == {}


@pytest.mark.parametrize("bad", ["x", 1, [], ["web"]])
def test_web_section_non_dict_raises_config_error(bad):
    with pytest.raises(ConfigError) as excinfo:
        Config.from_dict({"web": bad})
    message = str(excinfo.value)
    assert "секция web должна быть словарём" in message
    assert "web:" in message


@pytest.mark.parametrize("bad", ["x", 1, [], ["documents"]])
def test_documents_section_non_dict_raises_config_error(bad):
    with pytest.raises(ConfigError) as excinfo:
        Config.from_dict({"documents": bad})
    message = str(excinfo.value)
    assert "секция documents должна быть словарём" in message
    assert "font_path" in message


def test_none_sections_become_empty_dicts():
    config = Config.from_dict({"web": None, "documents": None})
    assert config.web == {}
    assert config.documents == {}


def test_web_and_documents_roundtrip_dict():
    web = {"enabled": True, "provider": "ddg", "max_results": 7}
    documents = {"font_path": "C:/fonts/DejaVuSans.ttf"}
    config = Config.from_dict({"web": web, "documents": documents})
    assert config.web == web
    assert config.documents == documents
    serialized = config.to_dict()
    assert serialized["web"] == web
    assert serialized["documents"] == documents
    restored = Config.from_dict(serialized)
    assert restored.web == web
    assert restored.documents == documents


def test_web_and_documents_roundtrip_yaml(tmp_path):
    config = Config()
    config.web = {"enabled": True, "provider": "searxng", "base_url": "https://searx.example"}
    config.documents = {"font_path": "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"}
    save_config(config, tmp_path)
    raw = yaml.safe_load(config_path(tmp_path).read_text(encoding="utf-8"))
    assert raw["web"]["provider"] == "searxng"
    assert raw["documents"]["font_path"].endswith("DejaVuSans.ttf")
    loaded = load_config(tmp_path)
    assert loaded.web == config.web
    assert loaded.documents == config.documents


def test_web_raw_dict_is_copied_not_shared():
    source = {"enabled": True}
    config = Config.from_dict({"web": source})
    source["enabled"] = False
    assert config.web == {"enabled": True}
