"""Контейнерный бэкенд Docker (opt-in).

Одна команда — один одноразовый контейнер: ``docker run --rm`` на вызов,
рабочий каталог смонтирован в ``/workspace``, ограничения задаются уровнем
изоляции. Бэкенд включается только явно в конфигурации профиля: тихий откат
на локальное исполнение запрещён, потому что он снимает заявленную изоляцию.

Секреты в командную строку не попадают: окружение контейнера задаётся
именами (``-e NAME``), значения передаются самому docker CLI через его
окружение и не видны в argv.
"""

from __future__ import annotations

import os
import posixpath
import re
import secrets
import shlex
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from prokop.backends.base import TerminalBackend
from prokop.backends.errors import InfrastructureError
from prokop.backends.execution import (
    CD_RE,
    OUTPUT_ENCODING,
    _SHELL_META,
    child_env,
    kill_tree,
)
from prokop.backends.result import (
    DEFAULT_MAX_OUTPUT_CHARS,
    CommandResult,
    truncate_output,
    write_dump,
)

#: Образ по умолчанию; допускается закрепление дайджестом (``image@sha256:…``).
DEFAULT_IMAGE = "python:3.12-slim"

DEFAULT_TIMEOUT = 120.0

#: Точка монтирования рабочего каталога внутри контейнера.
WORKSPACE = "/workspace"

#: Уровни изоляции контейнера.
LEVELS = ("restricted", "workspace", "privileged")

#: Допустимые режимы сети.
NETWORKS = ("none", "bridge", "host")

#: Сеть по умолчанию для уровня.
DEFAULT_NETWORK = {"restricted": "none", "workspace": "none", "privileged": "bridge"}

#: Сети, которые уровень вправе запросить явно.
ALLOWED_NETWORKS = {
    "restricted": ("none",),
    "workspace": ("none", "bridge"),
    "privileged": NETWORKS,
}

#: Корневая файловая система только на чтение.
READ_ONLY_ROOT = {"restricted": True, "workspace": True, "privileged": False}

#: Временная файловая система для уровней с корнем только на чтение.
DEFAULT_TMPFS = ("/tmp:rw,nosuid,nodev,size=64m",)

#: Потолок уборки контейнера после таймаута.
CLEANUP_TIMEOUT = 10.0

#: Код docker, означающий сбой самого CLI/демона, а не команды в контейнере.
DOCKER_CLI_FAILURE = 125

#: Ключи секции ``backends.docker``; неизвестный ключ — ошибка конфигурации.
KNOWN_OPTION_KEYS = frozenset(
    {
        "image",
        "level",
        "docker_bin",
        "network",
        "user",
        "read_only",
        "tmpfs",
        "pids_limit",
        "cpus",
        "memory",
        "mounts",
    }
)

#: Допустимое имя переменной окружения: docker получает только имена, а имя с
#: ``=`` протащило бы значение прямо в argv.
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

#: Переменные, нужные самому docker CLI (значения остаются в окружении, не в argv).
_CLI_ENV_KEYS = (
    "PATH",
    "HOME",
    "USERPROFILE",
    "SystemRoot",
    "COMSPEC",
    "TEMP",
    "TMP",
    "LANG",
    "LC_ALL",
    "DOCKER_HOST",
    "DOCKER_CONFIG",
    "DOCKER_CONTEXT",
    "DOCKER_TLS_VERIFY",
    "DOCKER_CERT_PATH",
)


def container_name() -> str:
    """Имя одноразового контейнера: ``prokop-<hex12>``."""
    return f"prokop-{secrets.token_hex(6)}"


#: Символы, ломающие синтаксис ``--mount type=bind,source=…,target=…``.
_MOUNT_FORBIDDEN = (",", '"')


def validate_mount_path(value: str, *, what: str) -> str:
    """Проверить путь монтирования: без запятой, кавычки и UNC.

    Docker разбирает ``--mount`` как список ``ключ=значение`` через запятую,
    поэтому такой путь нельзя передать без экранирования, которого у флага
    нет; молчаливая подмена пути недопустима.
    """
    text = str(value or "").strip()
    if not text:
        raise InfrastructureError(f"{what} не задан")
    for symbol in _MOUNT_FORBIDDEN:
        if symbol in text:
            name = "запятую" if symbol == "," else "кавычку"
            raise InfrastructureError(
                f"{what} не может содержать {name}: {text}"
            )
    if text.startswith("\\\\") or text.startswith("//"):
        raise InfrastructureError(
            f"UNC-путь не поддерживается docker --mount: {text}"
        )
    return text


@dataclass(frozen=True)
class DockerMount:
    """Дополнительное bind-монтирование внутрь контейнера.

    ``target`` — абсолютный POSIX-путь внутри контейнера; ``/workspace``
    занят рабочей копией и потому запрещён. По умолчанию монтирование
    только на чтение: писать в чужие каталоги контейнер не должен без
    явного ``read_only: false``.
    """

    source: str
    target: str
    read_only: bool = True

    def __post_init__(self) -> None:
        source = validate_mount_path(self.source, what="источник монтирования")
        target = validate_mount_path(self.target, what="целевой путь монтирования")
        if not target.startswith("/"):
            raise InfrastructureError(
                f"целевой путь монтирования должен быть абсолютным: {target}"
            )
        normalized = posixpath.normpath(target)
        if normalized in ("/", WORKSPACE) or normalized.startswith(WORKSPACE + "/"):
            raise InfrastructureError(
                f"целевой путь монтирования не может быть {normalized}: "
                f"{WORKSPACE} занят рабочей копией"
            )
        object.__setattr__(self, "source", source)
        object.__setattr__(self, "target", normalized)

    def argv_spec(self) -> str:
        """Строка для ``--mount`` в формате docker."""
        spec = f"type=bind,source={self.source},target={self.target}"
        if self.read_only:
            spec += ",readonly"
        return spec


@dataclass(frozen=True)
class DockerOptions:
    """Настройки контейнерного бэкенда.

    ``level`` задаёт профиль изоляции, а поля-уточнения (``network``,
    ``read_only``, ``user``, ``tmpfs``, лимиты) позволяют сузить профиль, но
    не расширить его: ослабляющие значения отклоняются инфраструктурной
    ошибкой, а не применяются молча.
    """

    image: str = DEFAULT_IMAGE
    level: str = "workspace"
    docker_bin: tuple[str, ...] = ("docker",)
    network: Optional[str] = None
    user: Optional[str] = None
    read_only: Optional[bool] = None
    tmpfs: Optional[tuple[str, ...]] = None
    pids_limit: Optional[int] = None
    cpus: Optional[str] = None
    memory: Optional[str] = None
    #: Дополнительные bind-монтирования (кроме рабочей копии в ``/workspace``).
    mounts: tuple[DockerMount, ...] = ()

    def __post_init__(self) -> None:
        image = str(self.image or "").strip()
        if not image:
            raise InfrastructureError("образ контейнера не задан")
        object.__setattr__(self, "image", image)

        level = str(self.level or "").strip().lower()
        if level not in LEVELS:
            raise InfrastructureError(
                f"неизвестный уровень изоляции: {self.level!r} (допустимо: {', '.join(LEVELS)})"
            )
        object.__setattr__(self, "level", level)

        if self.network is not None:
            network = str(self.network).strip().lower()
            if network not in NETWORKS:
                raise InfrastructureError(
                    f"неизвестный режим сети: {self.network!r} (допустимо: {', '.join(NETWORKS)})"
                )
            object.__setattr__(self, "network", network)

        bin_parts = self.docker_bin
        if isinstance(bin_parts, str):
            bin_parts = tuple(shlex.split(bin_parts)) or ("docker",)
        bin_parts = tuple(str(part) for part in bin_parts)
        if not bin_parts or not bin_parts[0]:
            raise InfrastructureError("исполняемый файл docker не задан")
        object.__setattr__(self, "docker_bin", bin_parts)

        if self.tmpfs is not None:
            if isinstance(self.tmpfs, str):
                tmpfs: tuple[str, ...] = (self.tmpfs,)
            else:
                tmpfs = tuple(str(item) for item in self.tmpfs if str(item).strip())
            object.__setattr__(self, "tmpfs", tmpfs)

        if self.pids_limit is not None:
            try:
                pids = int(self.pids_limit)
            except (TypeError, ValueError) as exc:
                raise InfrastructureError(f"некорректный --pids-limit: {self.pids_limit!r}") from exc
            if pids <= 0:
                raise InfrastructureError(f"некорректный --pids-limit: {self.pids_limit!r}")
            object.__setattr__(self, "pids_limit", pids)

        if self.cpus is not None:
            object.__setattr__(self, "cpus", str(self.cpus))
        if self.memory is not None:
            memory = str(self.memory).strip()
            if not memory:
                raise InfrastructureError("пустое значение памяти контейнера")
            object.__setattr__(self, "memory", memory)

        object.__setattr__(self, "mounts", _normalize_mounts(self.mounts))

    @classmethod
    def from_dict(cls, data: Optional[Mapping[str, Any]]) -> "DockerOptions":
        """Собрать настройки из секции конфигурации.

        Разбор секции строже конструктора: это граница конфигурации, где
        ошибка обязана всплыть сразу и с точным текстом. Проверяются уровень,
        сеть, обязательность ``user`` на уровне ``restricted``, пути
        дополнительных монтирований (``source`` должен существовать) и состав
        ключей: неизвестный ключ — ошибка с его именем, а не тихое умолчание.
        Опечатка вроде ``levle`` иначе оставила бы уровень ``workspace`` и
        ослабила бы изоляцию без единого сообщения.
        """
        if not data:
            options = cls()
        else:
            unknown = sorted(set(data) - KNOWN_OPTION_KEYS)
            if unknown:
                raise InfrastructureError(
                    "неизвестный ключ backends.docker: "
                    + ", ".join(unknown)
                    + " (допустимо: "
                    + ", ".join(sorted(KNOWN_OPTION_KEYS))
                    + ")"
                )
            values = {
                key: value for key, value in data.items() if value is not None
            }
            options = cls(**values)
        _validate_config_section(options)
        return options


def _normalize_mounts(value: Any) -> tuple[DockerMount, ...]:
    """Привести ``mounts`` к кортежу :class:`DockerMount`."""
    if value is None:
        return ()
    if isinstance(value, DockerMount):
        return (value,)
    items = (value,) if isinstance(value, Mapping) else value
    mounts: list[DockerMount] = []
    for item in items:
        if isinstance(item, DockerMount):
            mounts.append(item)
        elif isinstance(item, Mapping):
            unknown = set(item) - {"source", "target", "read_only"}
            if unknown:
                raise InfrastructureError(
                    "неизвестные ключи монтирования: " + ", ".join(sorted(unknown))
                )
            read_only = item.get("read_only", True)
            mounts.append(
                DockerMount(
                    source=str(item.get("source") or ""),
                    target=str(item.get("target") or ""),
                    read_only=True if read_only is None else bool(read_only),
                )
            )
        elif isinstance(item, (list, tuple)) and len(item) in (2, 3):
            read_only = item[2] if len(item) == 3 else True
            mounts.append(
                DockerMount(
                    source=str(item[0]),
                    target=str(item[1]),
                    read_only=bool(read_only),
                )
            )
        else:
            raise InfrastructureError(
                f"монтирование должно быть словарём с source/target: {item!r}"
            )
    return tuple(mounts)


def _validate_config_section(options: "DockerOptions") -> None:
    """Проверить секцию конфигурации: то, что нельзя проверить в конструкторе.

    Конструктор остаётся чистым (без обращения к файловой системе), поэтому
    существование источников монтирования и обязательный ``user`` на уровне
    ``restricted`` проверяются здесь — на границе разбора конфигурации.
    """
    if options.level == "restricted" and not str(options.user or "").strip():
        raise InfrastructureError(
            "уровень restricted требует явного user (U:G) в backends.docker.user"
        )
    for mount in options.mounts:
        source = Path(mount.source).expanduser()
        if not source.exists():
            raise InfrastructureError(
                f"источник монтирования не найден: {mount.source}"
            )


def build_docker_argv(
    options: DockerOptions,
    *,
    workspace: str,
    argv: Sequence[str],
    name: str,
    workdir: str = "",
    env_names: Sequence[str] = (),
) -> list[str]:
    """Собрать argv запуска контейнера (чистая функция, без побочных эффектов).

    Порядок флагов фиксирован: сначала одноразовость и сеть, затем усиление
    изоляции, окружение, лимиты ресурсов, монтирование и рабочий каталог,
    в конце — образ и команда.

    Путь рабочей копии проверяется тем же правилом, что и прочие монтирования
    (запятая, кавычка, UNC): иначе docker вернул бы невнятный код `125` уже
    после старта. Окружение передаётся только именами переменных.
    """
    workspace = validate_mount_path(workspace, what="путь рабочей копии")

    level = options.level
    if level not in LEVELS:
        raise InfrastructureError(f"неизвестный уровень изоляции: {level!r}")

    network = options.network or DEFAULT_NETWORK[level]
    if network not in NETWORKS:
        raise InfrastructureError(f"неизвестный режим сети: {network!r}")
    if network not in ALLOWED_NETWORKS[level]:
        raise InfrastructureError(
            f"уровень {level} не допускает сеть {network!r} "
            f"(допустимо: {', '.join(ALLOWED_NETWORKS[level])})"
        )

    read_only = READ_ONLY_ROOT[level] if options.read_only is None else bool(options.read_only)
    if read_only is False and READ_ONLY_ROOT[level]:
        raise InfrastructureError(f"уровень {level} требует корень только на чтение")

    writable_mount = level != "restricted"
    if level == "restricted" and not options.user:
        raise InfrastructureError("уровень restricted требует явного --user (U:G)")

    command = list(options.docker_bin)
    command += ["run", "--rm", "--init", "--name", name, "--network", network]
    if read_only:
        command.append("--read-only")
    if level != "privileged":
        command += ["--cap-drop", "ALL", "--security-opt", "no-new-privileges"]

    # Окружение — только по именам: значения не попадают в argv. Имя с `=`
    # или недопустимыми символами не форвардится: оно протащило бы значение.
    command += ["-e", "PYTHONUTF8"]
    for env_name in env_names:
        name = str(env_name or "")
        if not name or name == "PYTHONUTF8":
            continue
        if not _ENV_NAME_RE.match(name):
            continue
        command += ["-e", name]

    tmpfs = options.tmpfs if options.tmpfs is not None else (DEFAULT_TMPFS if read_only else ())
    for mount in tmpfs:
        command += ["--tmpfs", mount]

    if options.pids_limit is not None:
        command += ["--pids-limit", str(options.pids_limit)]
    if options.cpus is not None:
        command += ["--cpus", str(options.cpus)]
    if options.memory is not None:
        command += ["--memory", str(options.memory), "--memory-swap", str(options.memory)]
    if options.user:
        command += ["--user", str(options.user)]

    mount_spec = f"type=bind,source={workspace},target={WORKSPACE}"
    if not writable_mount:
        mount_spec += ",readonly"
    command += ["--mount", mount_spec]
    for extra_mount in options.mounts:
        command += ["--mount", extra_mount.argv_spec()]

    rel = (workdir or "").strip("/")
    command += ["-w", f"{WORKSPACE}/{rel}" if rel else WORKSPACE]
    command.append(options.image)
    command.extend(str(item) for item in argv)
    return command


class DockerBackend(TerminalBackend):
    """Бэкенд: каждая команда исполняется в одноразовом контейнере."""

    name = "docker"

    def __init__(
        self,
        *,
        workspace: Optional[str] = None,
        options: Optional[DockerOptions] = None,
        timeout: Optional[float] = DEFAULT_TIMEOUT,
        dump_dir: Optional[str] = None,
        max_output_chars: int = DEFAULT_MAX_OUTPUT_CHARS,
    ) -> None:
        options = options or DockerOptions()
        super().__init__(workdir=workspace, timeout=timeout)
        self.options = options
        raw_workspace = str(workspace) if workspace else str(Path.cwd())
        # Путь рабочей копии уходит в `--mount`: проверяем до создания каталога,
        # чтобы запятая/кавычка/UNC дали внятную ошибку, а не код 125 от docker.
        validate_mount_path(raw_workspace, what="путь рабочей копии")
        self.workspace = Path(raw_workspace).resolve()
        self.workspace.mkdir(parents=True, exist_ok=True)
        self._cwd = self.workspace
        self.dump_dir = Path(dump_dir) if dump_dir else (self.workspace / ".prokop_dumps")
        self.max_output_chars = max_output_chars

    # --- публичные операции ----------------------------------------------

    @property
    def cwd(self) -> str:
        """Текущая директория (путь на хосте, внутри рабочей копии)."""
        return str(self._cwd)

    @property
    def container_cwd(self) -> str:
        """Текущая директория в терминах контейнера."""
        return self._container_path(self._cwd)

    def run(
        self,
        command: str,
        *,
        cwd: Optional[str] = None,
        timeout: Optional[float] = None,
        env: Optional[dict[str, str]] = None,
    ) -> CommandResult:
        """Исполнить строку как argv без оболочки.

        Строка с shell-синтаксисом отклоняется: подставлять ``sh -c`` значило
        бы вернуть на хостовую оболочку ту изоляцию, ради которой выбран
        контейнер. Переход ``cd <путь>`` меняет только отслеживаемую
        директорию и контейнер не запускает.
        """
        command = (command or "").strip()
        if not command:
            return CommandResult(exit_code=0)
        if _SHELL_META.search(command):
            raise InfrastructureError(
                "docker-бэкенд не исполняет shell-синтаксис: "
                "метасимволы, подстановка и переводы строк запрещены"
            )
        argv = shlex.split(command)
        if not argv:
            return CommandResult(exit_code=0)

        if argv[0] == "cd":
            target = argv[1] if len(argv) > 1 else ""
            host = self._resolve_target(target, cwd)
            if host.is_dir():
                self._cwd = host
            return CommandResult(exit_code=0)

        result = self.run_argv(argv, cwd=cwd, timeout=timeout, env=env)
        if result.ok:
            self._apply_cd(command)
        return result

    def run_argv(
        self,
        argv: list[str],
        *,
        cwd: Optional[str] = None,
        timeout: Optional[float] = None,
        env: Optional[dict[str, str]] = None,
    ) -> CommandResult:
        """Исполнить argv в контейнере: метасимволы не интерпретируются."""
        args = [str(item) for item in argv]
        if not args:
            return CommandResult(exit_code=0)

        host_cwd = self._resolve_cwd(cwd)
        name = container_name()
        command = build_docker_argv(
            self.options,
            workspace=str(self.workspace),
            workdir=self._relative(host_cwd),
            argv=args,
            name=name,
            env_names=tuple(env or ()),
        )
        proc, out, err, timed_out = self._spawn(
            command, env=env, timeout=timeout, name=name
        )
        exit_code = -1 if timed_out else (proc.returncode or 0)

        if exit_code == DOCKER_CLI_FAILURE and not timed_out:
            detail = (err or out or "").strip().splitlines()
            reason = detail[-1] if detail else "причина не сообщена"
            raise InfrastructureError(
                f"docker не смог исполнить контейнер {name}: {reason[:400]}"
            )

        truncated, was_truncated = truncate_output(out, self.max_output_chars)
        dump_path: Optional[str] = None
        if was_truncated:
            dump_path = str(
                write_dump(
                    self.dump_dir,
                    out,
                    f"docker-{int(time.time())}-{secrets.token_hex(2)}",
                )
            )
        return CommandResult(
            exit_code=exit_code,
            output=truncated,
            stderr=err,
            truncated=was_truncated,
            dump_path=dump_path,
            timed_out=timed_out,
        )

    # --- вспомогательное -------------------------------------------------

    def _spawn(
        self,
        command: list[str],
        *,
        env: Optional[Mapping[str, str]],
        timeout: Optional[float],
        name: str,
    ) -> tuple[subprocess.Popen, str, str, bool]:
        """Запустить docker CLI и дождаться его."""
        try:
            proc = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding=OUTPUT_ENCODING,
                errors="replace",
                env=self._cli_env(env),
                start_new_session=(os.name != "nt"),
            )
        except OSError as exc:
            raise InfrastructureError(
                f"не удалось запустить docker: {exc}", cause=exc
            ) from exc

        timed_out = False
        limit = timeout if timeout is not None else self.timeout
        try:
            out, err = proc.communicate(timeout=limit)
        except subprocess.TimeoutExpired:
            kill_tree(proc)
            try:
                out, err = proc.communicate()
            except (OSError, ValueError):
                out, err = "", ""
            self._remove_container(name)
            timed_out = True
        return proc, out or "", err or "", timed_out

    def _remove_container(self, name: str) -> None:
        """Best-effort снять контейнер после таймаута (потолок 10 с)."""
        command = [*self.options.docker_bin, "rm", "-f", name]
        try:
            subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=CLEANUP_TIMEOUT,
                env=self._cli_env(None),
            )
        except (OSError, subprocess.TimeoutExpired):
            pass

    def _cli_env(self, env: Optional[Mapping[str, str]]) -> dict[str, str]:
        """Окружение docker CLI: система + явные значения вызывающего кода.

        Полное окружение процесса не форвардится: в argv попадают только имена
        из аргумента команды, поэтому посторонняя переменная машины не может
        оказаться в контейнере.
        """
        ambient = {key: os.environ[key] for key in _CLI_ENV_KEYS if key in os.environ}
        # Явные значения фильтруются по форме имени: имя с `=` протащило бы
        # значение в дочернее окружение как отдельную переменную.
        explicit = {
            str(key): str(value)
            for key, value in (env or {}).items()
            if _ENV_NAME_RE.match(str(key))
        }
        return child_env(ambient, explicit)

    def _resolve_cwd(self, cwd: Optional[str]) -> Path:
        """Каталог запуска: путь на хосте внутри рабочей копии."""
        if cwd is None:
            host = self._cwd
        else:
            host = self._resolve_target(str(cwd), None)
        self._relative(host)
        return host

    def _resolve_target(self, target: str, cwd: Optional[str]) -> Path:
        """Разрешить путь (хостовый, контейнерный или относительный) в путь хоста."""
        root = self.workspace
        raw = (target or "").strip()
        if not raw:
            raise InfrastructureError(
                "переход в домашний каталог не отображается в рабочую копию контейнера"
            )
        if raw == WORKSPACE or raw.startswith(WORKSPACE + "/"):
            candidate = root / raw[len(WORKSPACE):].lstrip("/")
        else:
            path = Path(raw).expanduser()
            base = Path(cwd) if cwd else self._cwd
            candidate = path if path.is_absolute() else (base / path)
        host = Path(os.path.normpath(str(candidate)))
        self._relative(host)
        return host

    def _relative(self, host: Path) -> str:
        """Относительный путь внутри рабочей копии (иначе — инфраструктурная ошибка)."""
        root = self.workspace
        try:
            rel = Path(os.path.normpath(str(host))).relative_to(root)
        except ValueError:
            root_key = os.path.normcase(str(root)) + os.sep
            host_key = os.path.normcase(str(host))
            if host_key == root_key.rstrip(os.sep):
                rel = Path(".")
            elif host_key.startswith(root_key):
                # Регистр в пути не важен: отрезаем по длине исходного пути.
                rel = Path(str(host)[len(str(root)) + 1:])
            else:
                raise InfrastructureError(
                    f"каталог вне рабочей копии контейнера: {host} (корень: {root})"
                ) from None
        rel_posix = rel.as_posix()
        return "" if rel_posix in ("", ".") else rel_posix

    def _container_path(self, host: Path) -> str:
        rel = self._relative(host)
        return f"{WORKSPACE}/{rel}" if rel else WORKSPACE

    def _container_target(self, command: str, container_cwd: str) -> Optional[str]:
        """Итоговый путь ``cd`` в терминах контейнера (POSIX)."""
        matches = list(CD_RE.finditer(command or ""))
        if not matches:
            return None
        raw = matches[-1].group(1).strip().strip('"').strip("'")
        if not raw:
            return "/"
        if raw.startswith("/"):
            return posixpath.normpath(raw)
        return posixpath.normpath(posixpath.join(container_cwd, raw))

    def _apply_cd(self, command: str) -> None:
        """Учесть ``cd`` в отслеживаемой директории (без запуска контейнера)."""
        target = self._container_target(command, self.container_cwd)
        if target is None:
            return
        host = self._resolve_target(target, None)
        if host.is_dir():
            self._cwd = host
