"""Терминальные бэкенды: абстракция окружения исполнения."""

from prokop.backends.base import TerminalBackend
from prokop.backends.errors import InfrastructureError
from prokop.backends.local import LocalBackend
from prokop.backends.docker import DockerBackend, DockerOptions, build_docker_argv
from prokop.backends.result import CommandResult
from prokop.backends.snapshot import SessionSnapshot
from prokop.backends.config import BackendConfig, resolve_backend

__all__ = [
    "TerminalBackend",
    "InfrastructureError",
    "LocalBackend",
    "DockerBackend",
    "DockerOptions",
    "build_docker_argv",
    "CommandResult",
    "SessionSnapshot",
    "BackendConfig",
    "resolve_backend",
]
