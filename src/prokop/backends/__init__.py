"""Терминальные бэкенды: абстракция окружения исполнения."""

from prokop.backends.base import TerminalBackend
from prokop.backends.errors import InfrastructureError
from prokop.backends.local import LocalBackend
from prokop.backends.docker import (
    DockerBackend,
    DockerMount,
    DockerOptions,
    build_docker_argv,
)
from prokop.backends.ssh import (
    SSHBackend,
    SSHOptions,
    build_ssh_argv,
)
from prokop.backends.result import CommandResult
from prokop.backends.snapshot import SessionSnapshot
from prokop.backends.config import (
    BackendConfig,
    backend_from_profile,
    resolve_backend,
)

__all__ = [
    "TerminalBackend",
    "InfrastructureError",
    "LocalBackend",
    "DockerBackend",
    "DockerMount",
    "DockerOptions",
    "build_docker_argv",
    "SSHBackend",
    "SSHOptions",
    "build_ssh_argv",
    "CommandResult",
    "SessionSnapshot",
    "BackendConfig",
    "backend_from_profile",
    "resolve_backend",
]
