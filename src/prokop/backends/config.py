"""Выбор терминального бэкенда из конфигурации профиля.

Секция ``backends`` профиля задаёт тип бэкенда (``local``, ``docker`` или
``ssh``), признак включённости и настройки исполнения (``backends.docker``,
``backends.ssh``). Не-локальный бэкенд включается только явно: если он выбран,
но выключен или недоступен, сборка бэкенда поднимает инфраструктурную
ошибку — тихий откат на локальное исполнение запрещён, потому что он снимает
заявленную изоляцию или подменяет машину исполнения.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Optional

from prokop.backends.base import TerminalBackend
from prokop.backends.docker import DockerBackend, DockerOptions
from prokop.backends.errors import InfrastructureError
from prokop.backends.local import LocalBackend
from prokop.backends.ssh import SSHBackend, SSHOptions

if TYPE_CHECKING:  # конфигурация профиля импортируется лениво: без цикла пакетов
    from prokop.config import Config

#: Значение по умолчанию.
DEFAULT_BACKEND_TYPE = "local"

#: Строки, которые считаются «ложью» при разборе флага включённости.
_FALSE_STRINGS = frozenset({"0", "false", "no", "off", "n", "нет", "выкл", ""})


def _enabled(value: Any, default: bool = True) -> bool:
    """Разобрать флаг ``enabled`` из bool/строки/числа."""
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() not in _FALSE_STRINGS
    return bool(value)


@dataclass
class BackendConfig:
    """Конфигурация секции терминала."""

    type: str = DEFAULT_BACKEND_TYPE
    #: Явное включение бэкенда: ``false`` у выбранного docker/ssh — ошибка.
    enabled: bool = True
    workdir: Optional[str] = None
    timeout: Optional[float] = None
    #: Специфичные для бэкендов настройки (хосты и т.д.).
    extra: dict = field(default_factory=dict)
    #: Настройки контейнера; ``None`` — секция ``backends.docker`` не задана.
    docker: Optional[DockerOptions] = None
    #: Настройки удалённого хоста; ``None`` — секция ``backends.ssh`` не задана.
    ssh: Optional[SSHOptions] = None

    def __post_init__(self) -> None:
        self.type = str(self.type or DEFAULT_BACKEND_TYPE).strip().lower()
        self.enabled = _enabled(self.enabled)
        if self.extra is None:
            self.extra = {}


def resolve_backend(
    config: BackendConfig,
    *,
    snapshot_path: Optional[str] = None,
    dump_dir: Optional[str] = None,
) -> TerminalBackend:
    """Построить бэкенд по конфигурации.

    Неизвестный тип, выключенный или недоступный не-локальный бэкенд —
    инфраструктурный сбой (не путать со сбоем команды): подменять бэкенд
    молча запрещено, в том числе исполнять на хосте команду, которую просили
    отправить на удалённую машину.
    """
    backend_type = config.type or DEFAULT_BACKEND_TYPE
    if backend_type == "local":
        return LocalBackend(
            workdir=config.workdir,
            timeout=config.timeout,
            snapshot_path=snapshot_path,
            dump_dir=dump_dir,
        )
    if backend_type == "docker":
        if not config.enabled:
            raise InfrastructureError(
                "Docker выбран, но выключен: backends.enabled=false "
                "(тихий откат на local запрещён)"
            )
        return DockerBackend(
            workspace=config.workdir,
            options=config.docker or DockerOptions(),
            timeout=config.timeout,
            dump_dir=dump_dir,
        )
    if backend_type == "ssh":
        if not config.enabled:
            raise InfrastructureError(
                "SSH выбран, но выключен: backends.enabled=false "
                "(тихий откат на local запрещён)"
            )
        return SSHBackend(
            workspace=config.workdir,
            options=config.ssh or SSHOptions(),
            timeout=config.timeout,
            dump_dir=dump_dir,
        )
    raise InfrastructureError(f"Неизвестный тип бэкенда: {config.type}")


def backend_config_from_dict(data: dict | None) -> BackendConfig:
    """Собрать конфигурацию бэкенда из секции ``backends`` профиля.

    Секции ``backends.docker`` и ``backends.ssh`` разбираются строго: ошибка
    конфигурации поднимается здесь, до запуска команд. Секция ssh не имеет
    осмысленных умолчаний (ни хоста, ни удалённого каталога угадать нельзя),
    поэтому ``type: ssh`` без настроек — ошибка «хост ssh не задан», а не
    бэкенд с пустым адресом.
    """
    if not data:
        return BackendConfig()
    if not isinstance(data, dict):
        raise InfrastructureError("секция backends должна быть словарём")

    backend_type = str(data.get("type") or DEFAULT_BACKEND_TYPE).strip().lower()
    docker_raw = data.get("docker")
    docker: Optional[DockerOptions]
    if docker_raw is not None:
        if not isinstance(docker_raw, dict):
            raise InfrastructureError("секция backends.docker должна быть словарём")
        docker = DockerOptions.from_dict(docker_raw)
    elif backend_type == "docker":
        docker = DockerOptions()
    else:
        docker = None

    ssh_raw = data.get("ssh")
    ssh: Optional[SSHOptions]
    if ssh_raw is not None:
        if not isinstance(ssh_raw, dict):
            raise InfrastructureError("секция backends.ssh должна быть словарём")
        ssh = SSHOptions.from_dict(ssh_raw)
    elif backend_type == "ssh":
        # Обязательные host и remote_workdir проверит сам SSHOptions: тихого
        # бэкенда с пустым адресом не бывает.
        ssh = SSHOptions.from_dict({})
    else:
        ssh = None

    return BackendConfig(
        type=backend_type,
        enabled=_enabled(data.get("enabled"), True),
        workdir=data.get("workdir"),
        timeout=data.get("timeout"),
        extra={
            key: value
            for key, value in data.items()
            if key
            not in ("type", "enabled", "workdir", "timeout", "docker", "ssh")
        },
        docker=docker,
        ssh=ssh,
    )


def profile_config() -> "Config":
    """Конфигурация активного профиля (ленивый импорт против цикла пакетов)."""
    from prokop.config import load_config
    from prokop.home import home_dir

    return load_config(home_dir())


def backend_from_profile(
    *,
    workdir: Optional[str] = None,
    timeout: Optional[float] = None,
    config: Optional["Config"] = None,
    snapshot_path: Optional[str] = None,
    dump_dir: Optional[str] = None,
) -> TerminalBackend:
    """Собрать бэкенд по секции ``backends`` профиля.

    Это единственная точка, через которую инструмент терминала и условие
    графа узнают выбранный бэкенд: конфигурация профиля читается здесь, а не
    в вызывающем коде, поэтому выбор нельзя обойти по недосмотру.

    Приоритет рабочих значений: явный аргумент (``workdir``/``timeout``)
    побеждает значение из секции ``backends``; если аргумент ``None``,
    действует значение секции (``backends.workdir``/``backends.timeout``),
    иначе — умолчание самого бэкенда. Инструмент терминала передаёт рабочий
    каталог явно (``PROKOP_WORKSPACE``), поэтому ``backends.workdir`` в
    ``run_command`` не участвует, но остаётся значением по умолчанию для
    прямых вызовов. Не-словарная секция — инфраструктурная ошибка, а не
    локальное исполнение.
    """
    if config is None:
        config = profile_config()
    section = getattr(config, "backends", None) or {}
    if not isinstance(section, dict):
        raise InfrastructureError("секция backends должна быть словарём")
    data: dict[str, Any] = dict(section)
    if workdir is not None:
        data["workdir"] = workdir
    if timeout is not None:
        data["timeout"] = timeout
    return resolve_backend(
        backend_config_from_dict(data),
        snapshot_path=snapshot_path,
        dump_dir=dump_dir,
    )
