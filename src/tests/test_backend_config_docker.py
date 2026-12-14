"""Секция ``backends`` профиля: выбор бэкенда и строгая валидация Docker.

Проверяется: локальный режим по умолчанию, запрет тихого отката при
выбранном, но выключенном Docker, разбор секции ``backends.docker`` и
round-trip через файл профиля, а также тексты ошибок конфигурации (уровень,
сеть, пути монтирования, обязательный ``user`` на уровне ``restricted``).
"""

from __future__ import annotations

import sys

import pytest

from prokop.backends.config import (
    BackendConfig,
    backend_config_from_dict,
    backend_from_profile,
    profile_config,
    resolve_backend,
)
from prokop.backends.docker import DockerBackend, DockerMount, DockerOptions
from prokop.backends.errors import InfrastructureError
from prokop.backends.local import LocalBackend
from prokop.config import Config, CONFIG_FILENAME, ConfigError, load_config, save_config

# --- выбор бэкенда ---------------------------------------------------------


def test_default_config_is_local():
    backend = resolve_backend(BackendConfig())
    assert isinstance(backend, LocalBackend)
    assert backend.name == "local"


def test_docker_disabled_is_infra_error():
    """Выбранный, но выключенный Docker не откатывается на local."""
    with pytest.raises(InfrastructureError) as exc:
        resolve_backend(BackendConfig(type="docker", enabled=False))

    message = str(exc.value)
    assert "выключен" in message
    assert "тихий откат" in message


def test_unknown_type_is_still_infra_error():
    with pytest.raises(InfrastructureError) as exc:
        resolve_backend(BackendConfig(type="singularity"))

    assert "Неизвестный тип бэкенда" in str(exc.value)


def test_docker_enabled_builds_docker_backend(tmp_path):
    config = backend_config_from_dict(
        {
            "type": "docker",
            "enabled": True,
            "workdir": str(tmp_path / "work"),
            "docker": {"image": "alpine:3.20", "level": "workspace"},
        }
    )
    backend = resolve_backend(config)

    assert isinstance(backend, DockerBackend)
    assert backend.name == "docker"
    assert backend.options.image == "alpine:3.20"
    assert backend.options.level == "workspace"


# --- разбор и round-trip секции -------------------------------------------


def test_backend_config_from_dict_parses_docker_section(tmp_path):
    source = tmp_path / "data"
    source.mkdir()
    config = backend_config_from_dict(
        {
            "type": "docker",
            "enabled": "false",
            "workdir": str(tmp_path / "work"),
            "timeout": 5,
            "docker": {
                "image": "python:3.12-slim@sha256:" + "a" * 64,
                "level": "privileged",
                "network": "host",
                "pids_limit": 64,
                "cpus": "1.5",
                "memory": "512m",
                "mounts": [{"source": str(source), "target": "/data"}],
            },
        }
    )

    assert config.type == "docker"
    assert config.enabled is False
    assert config.workdir == str(tmp_path / "work")
    assert config.timeout == 5
    assert isinstance(config.docker, DockerOptions)
    assert config.docker.level == "privileged"
    assert config.docker.network == "host"
    assert config.docker.pids_limit == 64
    assert config.docker.mounts == (DockerMount(source=str(source), target="/data"),)


def test_backend_config_from_empty_dict_is_local():
    config = backend_config_from_dict(None)

    assert config.type == "local"
    assert config.enabled is True
    assert config.docker is None


def test_backends_section_round_trips_through_profile_file(tmp_path):
    section = {
        "type": "docker",
        "enabled": True,
        "docker": {"image": "alpine:3.20", "level": "workspace"},
    }
    config = Config.from_dict({"backends": section})
    assert config.backends == section

    home = tmp_path / "home"
    save_config(config, home)
    loaded = load_config(home)

    assert loaded.backends == section
    assert Config().to_dict()["backends"] == {}


def test_config_without_backends_section_defaults_to_local():
    config = Config.from_dict({"model": {"provider": "deepseek"}})

    assert config.backends == {}
    assert Config.from_dict(config.to_dict()).backends == {}


# --- профиль как источник выбора ------------------------------------------


def test_profile_config_reads_active_profile(tmp_path, monkeypatch):
    from prokop import home as home_mod

    home = tmp_path / "root" / "profile"
    home.mkdir(parents=True)
    save_config(
        Config.from_dict({"backends": {"type": "docker", "docker": {"level": "workspace"}}}),
        home,
    )
    monkeypatch.setenv(home_mod.ENV_HOME, str(tmp_path / "root"))
    monkeypatch.setenv(home_mod.ENV_PROFILE, "profile")
    home_mod.reset_cache()
    try:
        assert profile_config().backends["type"] == "docker"
        backend = backend_from_profile(workdir=str(tmp_path / "work"), timeout=7)
        assert isinstance(backend, DockerBackend)
        assert backend.name == "docker"
        assert backend.timeout == 7
    finally:
        home_mod.reset_cache()


def test_backend_from_profile_without_section_is_local(tmp_path):
    backend = backend_from_profile(workdir=str(tmp_path / "work"), config=Config())

    assert isinstance(backend, LocalBackend)


def test_backend_from_profile_propagates_disabled_docker(tmp_path):
    config = Config.from_dict({"backends": {"type": "docker", "enabled": False}})

    with pytest.raises(InfrastructureError) as exc:
        backend_from_profile(workdir=str(tmp_path / "work"), config=config)

    assert "тихий откат" in str(exc.value)


# --- валидация конфигурации -----------------------------------------------


def test_unknown_level_is_infra_error():
    with pytest.raises(InfrastructureError) as exc:
        backend_config_from_dict({"type": "docker", "docker": {"level": "god-mode"}})

    assert "неизвестный уровень изоляции" in str(exc.value)


def test_unknown_network_is_infra_error():
    with pytest.raises(InfrastructureError) as exc:
        backend_config_from_dict({"type": "docker", "docker": {"network": "vpn"}})

    assert "неизвестный режим сети" in str(exc.value)


def test_restricted_without_user_is_infra_error():
    with pytest.raises(InfrastructureError) as exc:
        backend_config_from_dict({"type": "docker", "docker": {"level": "restricted"}})

    message = str(exc.value)
    assert "restricted" in message and "user" in message


def test_restricted_with_empty_user_is_infra_error():
    with pytest.raises(InfrastructureError) as exc:
        backend_config_from_dict(
            {"type": "docker", "docker": {"level": "restricted", "user": "  "}}
        )

    assert "restricted" in str(exc.value)


def test_restricted_with_user_is_accepted(tmp_path):
    config = backend_config_from_dict(
        {
            "type": "docker",
            "workdir": str(tmp_path / "work"),
            "docker": {"level": "restricted", "user": "1000:1000"},
        }
    )

    assert config.docker is not None
    assert config.docker.user == "1000:1000"
    assert isinstance(resolve_backend(config), DockerBackend)


def test_mount_source_must_exist(tmp_path):
    with pytest.raises(InfrastructureError) as exc:
        backend_config_from_dict(
            {
                "type": "docker",
                "docker": {"mounts": [{"source": str(tmp_path / "нет"), "target": "/data"}]},
            }
        )

    message = str(exc.value)
    assert "источник монтирования не найден" in message
    assert "нет" in message


def test_mount_target_cannot_be_workspace(tmp_path):
    source = tmp_path / "data"
    source.mkdir()

    for target in ("/workspace", "/workspace/data", "/workspace/../workspace"):
        with pytest.raises(InfrastructureError) as exc:
            backend_config_from_dict(
                {"type": "docker", "docker": {"mounts": [{"source": str(source), "target": target}]}}
            )
        assert "занят рабочей копией" in str(exc.value), target


def test_mount_path_with_comma_is_infra_error(tmp_path):
    source = tmp_path / "data,prod"
    source.mkdir()

    with pytest.raises(InfrastructureError) as exc:
        backend_config_from_dict(
            {"type": "docker", "docker": {"mounts": [{"source": str(source), "target": "/data"}]}}
        )

    assert "не может содержать запятую" in str(exc.value)


def test_mount_path_with_quote_is_infra_error(tmp_path):
    source = tmp_path / "data"
    source.mkdir()

    with pytest.raises(InfrastructureError) as exc:
        backend_config_from_dict(
            {"type": "docker", "docker": {"mounts": [{"source": str(source), "target": '/da"ta'}]}}
        )

    assert "не может содержать кавычку" in str(exc.value)


def test_mount_unc_path_is_infra_error():
    with pytest.raises(InfrastructureError) as exc:
        DockerOptions.from_dict(
            {"mounts": [{"source": r"\\server\share", "target": "/data"}]}
        )

    assert "UNC-путь не поддерживается" in str(exc.value)


def test_mount_target_must_be_absolute(tmp_path):
    source = tmp_path / "data"
    source.mkdir()

    with pytest.raises(InfrastructureError) as exc:
        backend_config_from_dict(
            {"type": "docker", "docker": {"mounts": [{"source": str(source), "target": "data"}]}}
        )

    assert "должен быть абсолютным" in str(exc.value)


def test_mount_read_only_defaults_to_true(tmp_path):
    mount = DockerMount(source=str(tmp_path), target="/data")

    assert mount.argv_spec() == f"type=bind,source={tmp_path},target=/data,readonly"


def test_valid_mounts_are_rendered_in_argv(tmp_path):
    from prokop.backends.docker import build_docker_argv

    source = tmp_path / "data"
    source.mkdir()
    options = DockerOptions.from_dict(
        {
            "docker_bin": [sys.executable, "fake.py"],
            "mounts": [
                {"source": str(source), "target": "/data"},
                {"source": str(source), "target": "/write", "read_only": False},
            ],
        }
    )
    argv = build_docker_argv(
        options,
        workspace=str(tmp_path / "work"),
        argv=["echo", "hi"],
        name="prokop-0123456789ab",
    )

    mounts = [argv[i + 1] for i, item in enumerate(argv) if item == "--mount"]
    assert mounts[0].endswith(",target=/workspace")
    assert mounts[1] == f"type=bind,source={source},target=/data,readonly"
    assert mounts[2] == f"type=bind,source={source},target=/write"


# --- форма секции и состав ключей -----------------------------------------


def test_scalar_backends_section_is_config_error():
    """`backends: docker` скаляром — ошибка, а не тихое локальное исполнение."""
    with pytest.raises(ConfigError) as exc:
        Config.from_dict({"backends": "docker"})

    message = str(exc.value)
    assert "backends" in message
    assert "словар" in message


def test_list_backends_section_is_config_error():
    with pytest.raises(ConfigError) as exc:
        Config.from_dict({"backends": ["docker"]})

    assert "backends" in str(exc.value)


def test_absent_backends_section_is_empty_not_error():
    assert Config.from_dict({}).backends == {}
    assert Config.from_dict({"backends": None}).backends == {}


def test_profile_file_with_scalar_backends_is_config_error(tmp_path):
    """Файл профиля с `backends: docker` не становится локальным режимом."""
    home = tmp_path / "home"
    home.mkdir()
    (home / CONFIG_FILENAME).write_text("backends: docker\n", encoding="utf-8")

    with pytest.raises(ConfigError) as exc:
        load_config(home)

    assert "backends" in str(exc.value)


def test_hand_built_scalar_backends_is_not_local(tmp_path):
    """Даже собранный вручную Config со скаляром не даёт локального запуска."""
    config = Config()
    config.backends = "docker"  # type: ignore[assignment]

    with pytest.raises(InfrastructureError) as exc:
        backend_from_profile(workdir=str(tmp_path / "work"), config=config)

    assert "словар" in str(exc.value)


def test_unknown_docker_key_is_infra_error():
    """Опечатка `levle` не оставляет уровень по умолчанию молча."""
    with pytest.raises(InfrastructureError) as exc:
        DockerOptions.from_dict({"levle": "restricted"})

    message = str(exc.value)
    assert "неизвестный ключ" in message
    assert "levle" in message


def test_unknown_docker_key_through_section_is_infra_error():
    with pytest.raises(InfrastructureError) as exc:
        backend_config_from_dict({"type": "docker", "docker": {"mount": []}})

    assert "mount" in str(exc.value)


# --- приоритет рабочих значений -------------------------------------------


def test_section_workdir_and_timeout_apply_when_not_given(tmp_path):
    """Значения секции действуют, если вызывающий не передал свои."""
    config = Config.from_dict(
        {"backends": {"workdir": str(tmp_path / "from-section"), "timeout": 9}}
    )

    backend = backend_from_profile(config=config)
    assert backend.workdir == str(tmp_path / "from-section")
    assert backend.timeout == 9

    explicit = backend_from_profile(
        config=config, workdir=str(tmp_path / "from-call"), timeout=3
    )
    assert explicit.workdir == str(tmp_path / "from-call")
    assert explicit.timeout == 3
