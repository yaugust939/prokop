"""Тесты конфигурации Task Engine (секция ``tasks``) и путей.

Проверяются умолчания (opt-in, поведение 0.14.0), строгий разбор секции,
диапазоны, совместимость с ``Config`` и изоляция каталога ``tasks/`` по
профилям. Сеть не используется.
"""

from __future__ import annotations

import pytest

from prokop.config import Config, ConfigError, load_config, save_config
from prokop.paths import TASKS_DIR, resolve_home, resolve_tasks_path
from prokop.tasks import TasksConfig, tasks_config_from_dict
from prokop.tasks.config import (
    DEFAULT_ENABLED,
    DEFAULT_MAX_ATTEMPTS,
    DEFAULT_MAX_PARALLEL,
    DEFAULT_MAX_TASKS,
    DEFAULT_MAX_WALL_S,
    DEFAULT_RETENTION_DAYS,
    DEFAULT_REVIEW,
    DEFAULT_STALE_AFTER_S,
    TASKS_KEYS,
)


# --- сырая секция в Config -------------------------------------------------


def test_config_without_tasks_section_keeps_defaults():
    config = Config.from_dict({})
    assert config.tasks == {}
    assert Config.from_dict(None).tasks == {}
    assert Config().to_dict()["tasks"] == {}


@pytest.mark.parametrize("bad", ["строка", ["список"], 7, True])
def test_config_rejects_non_dict_tasks_section(bad):
    with pytest.raises(ConfigError):
        Config.from_dict({"tasks": bad})


def test_config_keeps_unknown_tasks_keys_for_strict_layer():
    config = Config.from_dict({"tasks": {"bogus": 1}})
    assert config.tasks == {"bogus": 1}
    with pytest.raises(ConfigError):
        tasks_config_from_dict(config.tasks)


def test_config_tasks_section_roundtrip_through_yaml(home):
    section = {
        "enabled": True,
        "max_parallel": 2,
        "max_attempts": 3,
        "max_wall_s": 600,
        "review": True,
        "max_tasks": 50,
        "retention_days": 7,
        "stale_after_s": 120,
    }
    config = Config.from_dict({"tasks": section})
    save_config(config, home)
    loaded = load_config(home)
    assert loaded.tasks == section
    assert Config.from_dict(config.to_dict()).tasks == section


# --- умолчания и строгий разбор -------------------------------------------


def test_tasks_defaults_match_014_behavior():
    for data in (None, {}):
        cfg = tasks_config_from_dict(data)
        assert isinstance(cfg, TasksConfig)
        assert cfg.enabled is False
        assert cfg.max_parallel == 1
        assert cfg.max_attempts == 1
        assert cfg.max_wall_s == 1800
        assert cfg.review is False
        assert cfg.max_tasks == 1000
        assert cfg.retention_days == 30
        assert cfg.stale_after_s == 3600
    assert (
        DEFAULT_ENABLED,
        DEFAULT_MAX_PARALLEL,
        DEFAULT_MAX_ATTEMPTS,
        DEFAULT_MAX_WALL_S,
        DEFAULT_REVIEW,
        DEFAULT_MAX_TASKS,
        DEFAULT_RETENTION_DAYS,
        DEFAULT_STALE_AFTER_S,
    ) == (False, 1, 1, 1800, False, 1000, 30, 3600)
    assert TASKS_KEYS == set(tasks_config_from_dict({}).to_dict())


def test_tasks_full_section_parses():
    cfg = tasks_config_from_dict(
        {
            "enabled": True,
            "max_parallel": 3,
            "max_attempts": 10,
            "max_wall_s": 60,
            "review": True,
            "max_tasks": 5,
            "retention_days": 1,
            "stale_after_s": 10,
        }
    )
    assert cfg == TasksConfig(
        enabled=True,
        max_parallel=3,
        max_attempts=10,
        max_wall_s=60,
        review=True,
        max_tasks=5,
        retention_days=1,
        stale_after_s=10,
    )


def test_tasks_string_booleans_parse():
    cfg = tasks_config_from_dict({"enabled": "true", "review": "да"})
    assert cfg.enabled is True
    assert cfg.review is True
    cfg = tasks_config_from_dict({"enabled": "false", "review": "0"})
    assert cfg.enabled is False
    assert cfg.review is False


@pytest.mark.parametrize("bad", ["строка", ["список"], 7, True, 1.5])
def test_tasks_rejects_non_dict(bad):
    with pytest.raises(ConfigError):
        tasks_config_from_dict(bad)


@pytest.mark.parametrize("key", ["bogus", "max_parallels", "Enabled", ""])
def test_tasks_rejects_unknown_keys(key):
    with pytest.raises(ConfigError):
        tasks_config_from_dict({key: 1})


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("max_parallel", 0),
        ("max_parallel", 4),
        ("max_parallel", -1),
        ("max_parallel", "два"),
        ("max_parallel", True),
        ("max_parallel", 1.5),
        ("max_attempts", 0),
        ("max_attempts", 11),
        ("max_attempts", "много"),
        ("max_attempts", False),
        ("max_wall_s", 0),
        ("max_wall_s", -5),
        ("max_wall_s", "долго"),
        ("max_tasks", 0),
        ("max_tasks", -1),
        ("retention_days", 0),
        ("retention_days", -3),
        ("stale_after_s", 0),
        ("stale_after_s", -10),
        ("enabled", "может быть"),
        ("enabled", 2),
        ("review", []),
        ("review", "иногда"),
    ],
)
def test_tasks_rejects_out_of_range_and_wrong_types(key, value):
    with pytest.raises(ConfigError):
        tasks_config_from_dict({key: value})


# --- пути -----------------------------------------------------------------


def test_tasks_dir_constant_and_profile_paths(home):
    assert TASKS_DIR == "tasks"
    assert resolve_tasks_path().resolve() == home.resolve() / "test" / "tasks"
    assert resolve_tasks_path("other").resolve() == home.resolve() / "other" / "tasks"
    assert resolve_tasks_path("test") != resolve_tasks_path("other")
    # каталог только вычисляется, на диске не создаётся
    assert not resolve_tasks_path().exists()
    assert resolve_tasks_path() == resolve_home() / "tasks"
