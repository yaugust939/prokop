"""Секция ``backends.ssh``: строгий разбор, выбор бэкенда и запрет отката.

Проверяется граница конфигурации: неизвестный ключ не остаётся незамеченным,
``host`` и ``remote_workdir`` обязательны, выключенный ssh не подменяется
локальным исполнением, а собранный бэкенд говорит на удалённом каталоге.
Сеть не используется: бэкенд только строится, команды не исполняются.
"""

from __future__ import annotations

import pytest

from prokop.backends.config import (
    BackendConfig,
    backend_config_from_dict,
    backend_from_profile,
    resolve_backend,
)
from prokop.backends.errors import InfrastructureError
from prokop.backends.ssh import SSHBackend, SSHOptions
from prokop.config import Config

#: Минимальная корректная секция ssh.
SECTION = {"host": "srv.example.com", "remote_workdir": "/srv/w"}


# --- разбор секции --------------------------------------------------------


def test_ssh_section_parses_and_builds_backend(tmp_path):
    config = backend_config_from_dict(
        {
            "type": "ssh",
            "enabled": True,
            "workdir": str(tmp_path / "work"),
            "ssh": {**SECTION, "user": "deploy", "port": 2222},
        }
    )
    backend = resolve_backend(config)

    assert isinstance(config.ssh, SSHOptions)
    assert config.ssh.remote_workdir == "/srv/w"
    assert isinstance(backend, SSHBackend)
    assert backend.name == "ssh"
    assert backend.options.user == "deploy"
    assert backend.options.port == 2222
    assert backend.remote_cwd == "/srv/w"


def test_ssh_is_not_kept_in_extra():
    config = backend_config_from_dict({"type": "ssh", "ssh": dict(SECTION)})

    assert config.extra == {}


def test_ssh_defaults_are_fail_closed(tmp_path):
    config = backend_config_from_dict({"type": "ssh", "ssh": dict(SECTION)})

    assert config.ssh is not None
    assert config.ssh.strict_host_key_checking == "yes"
    assert config.ssh.connect_timeout == 10
    assert config.ssh.ssh_bin == ("ssh",)


def test_absent_ssh_section_leaves_none():
    config = backend_config_from_dict({"type": "local"})

    assert config.ssh is None


def test_ssh_section_round_trips_through_config():
    section = {"type": "ssh", "ssh": dict(SECTION)}

    assert Config.from_dict({"backends": section}).backends == section


# --- отказы конфигурации --------------------------------------------------


def test_unknown_ssh_key_is_infra_error():
    """Опечатка в ключе не должна оставить бэкенд без настроек молча."""
    with pytest.raises(InfrastructureError) as exc:
        backend_config_from_dict({"type": "ssh", "ssh": {**SECTION, "levle": "x"}})

    message = str(exc.value)
    assert "неизвестный ключ" in message
    assert "levle" in message


def test_ssh_section_without_host_is_infra_error():
    with pytest.raises(InfrastructureError) as exc:
        backend_config_from_dict({"type": "ssh", "ssh": {"remote_workdir": "/srv/w"}})

    assert "хост ssh не задан" in str(exc.value)


def test_ssh_type_without_section_is_infra_error():
    """`type: ssh` без секции — ошибка, а не бэкенд с пустым адресом."""
    with pytest.raises(InfrastructureError) as exc:
        backend_config_from_dict({"type": "ssh"})

    assert "хост ssh не задан" in str(exc.value)


def test_ssh_scalar_section_is_infra_error():
    with pytest.raises(InfrastructureError) as exc:
        backend_config_from_dict({"type": "ssh", "ssh": "srv.example.com"})

    assert "должна быть словарём" in str(exc.value)


def test_ssh_missing_identity_file_is_infra_error(tmp_path):
    with pytest.raises(InfrastructureError) as exc:
        backend_config_from_dict(
            {
                "type": "ssh",
                "ssh": {**SECTION, "identity_file": str(tmp_path / "absent")},
            }
        )

    assert "файл ключа ssh не найден" in str(exc.value)


def test_relative_remote_workdir_is_infra_error():
    with pytest.raises(InfrastructureError) as exc:
        backend_config_from_dict(
            {"type": "ssh", "ssh": {"host": "h", "remote_workdir": "srv/w"}}
        )

    assert "рабочий каталог" in str(exc.value)


# --- выбор бэкенда без тихого отката --------------------------------------


def test_ssh_disabled_is_infra_error():
    """Выбранный, но выключенный ssh не откатывается на локальное исполнение."""
    options = SSHOptions(**SECTION)
    with pytest.raises(InfrastructureError) as exc:
        resolve_backend(BackendConfig(type="ssh", enabled=False, ssh=options))

    message = str(exc.value)
    assert "выключен" in message
    assert "тихий откат" in message


def test_ssh_without_options_is_infra_error():
    with pytest.raises(InfrastructureError) as exc:
        resolve_backend(BackendConfig(type="ssh"))

    assert "хост ssh не задан" in str(exc.value)


def test_ssh_default_timeout_is_applied(tmp_path):
    """Без backends.timeout бэкенд получает DEFAULT_TIMEOUT, а не «ждать вечно»."""
    config = backend_config_from_dict(
        {"type": "ssh", "workdir": str(tmp_path / "work"), "ssh": dict(SECTION)}
    )

    backend = resolve_backend(config)

    assert isinstance(backend, SSHBackend)
    assert backend.timeout == 120.0


def test_backend_from_profile_builds_ssh(tmp_path):
    config = Config.from_dict({"backends": {"type": "ssh", "ssh": dict(SECTION)}})

    backend = backend_from_profile(
        workdir=str(tmp_path / "work"), timeout=5, config=config
    )

    assert isinstance(backend, SSHBackend)
    assert backend.timeout == 5
    assert backend.options.host == "srv.example.com"


def test_backend_from_profile_propagates_disabled_ssh(tmp_path):
    config = Config.from_dict(
        {"backends": {"type": "ssh", "enabled": False, "ssh": dict(SECTION)}}
    )

    with pytest.raises(InfrastructureError) as exc:
        backend_from_profile(workdir=str(tmp_path / "work"), config=config)

    assert "тихий откат" in str(exc.value)
