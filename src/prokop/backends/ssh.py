"""Удалённый терминальный бэкенд SSH (opt-in).

Каждая команда исполняется системным клиентом ``ssh`` через ``subprocess``:
одно соединение на вызов, ``-T`` (без TTY), ``BatchMode=yes`` (никаких
интерактивных запросов пароля или пароля ключа), stdin закрыт. Ни paramiko,
ни иных зависимостей не требуется — используется клиент операционной
системы, поэтому его политика (конфиг, agent, known_hosts) действует как
есть и не подменяется своей реализацией.

Границы выбраны сознательно:

* **Только явное включение.** Бэкенд создаётся по явной секции конфигурации
  (``type: ssh``) и никогда не выбирается автоматически. Тихий откат на
  локальное исполнение запрещён: человек, попросивший удалённое исполнение,
  должен получить ошибку, а не команду, незаметно исполненную на его машине.
* **Окружение не форвардится вообще.** SSH не передаёт переменные удалённой
  стороне без явной настройки ``SendEnv``/``AcceptEnv`` на обоих концах,
  поэтому бэкенд не делает вид, что умеет: непустой ``env`` — инфраструктурная
  ошибка. Значения переменных машины не попадают ни в argv, ни в удалённую
  оболочку, ни в журналы.
* **Секреты не читаются и не логируются.** Файл ключа передаётся клиенту
  только путём (``-i``), его содержимое и парольная фраза бэкенду неизвестны.
  Причина сбоя в сообщении об ошибке обрезается, полный вывод — только в
  файл-свалке результата команды.
* **Рабочий каталог — абсолютный POSIX-путь на сервере.** Локальный каталог
  запуска отображается в него относительным путём от корня рабочей копии.
  Файлы бэкенд не синхронизирует: если каталога на сервере нет, команда
  завершается понятной инфраструктурной ошибкой, а не тихим исполнением в
  домашнем каталоге.
* **Удалённая сторона обязана иметь POSIX-оболочку** (``sh``, ``bash``,
  ``dash``): команда передаётся одной строкой
  ``cd <каталог> || { echo <маркер> >&2 ; exit 1 ; } && exec …``. Отказ
  перехода поднимает уникальный маркер в stderr, по которому бэкенд отличает
  «каталога нет» от любого кода возврата удалённой команды.
  ``csh``/``fish`` и экзотические оболочки не поддерживаются.
* ``ControlMaster``/мультиплексирование соединений вне этой версии: одно
  соединение на вызов, как и «спавн на вызов» у остальных бэкендов.
"""

from __future__ import annotations

import os
import posixpath
import re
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

__all__ = [
    "ALLOWED_SSH_OPTIONS",
    "CD_MISSING_MARKER",
    "DEFAULT_TIMEOUT",
    "FORBIDDEN_SSH_OPTIONS",
    "KNOWN_OPTION_KEYS",
    "SSH_FAILURE",
    "SSHBackend",
    "SSHOptions",
    "build_remote_command",
    "build_ssh_argv",
    "client_env",
    "validate_remote_workdir",
]

DEFAULT_TIMEOUT = 120.0

#: Код, которым OpenSSH сообщает о сбое самого соединения (а не команды).
#: Коды 0..254 принадлежат удалённой команде, 255 зарезервирован клиентом.
SSH_FAILURE = 255

#: Значения ``strict_host_key_checking``. По умолчанию ``yes``: незнакомый
#: хост — ошибка, а не молчаливое доверие (fail-closed).
STRICT_HOST_KEY_VALUES = ("yes", "accept-new", "no")

DEFAULT_STRICT_HOST_KEY_CHECKING = "yes"

#: Тайм-ауты keepalive: соединение не висит вечно при пропавшей сети.
SERVER_ALIVE_INTERVAL = 15
SERVER_ALIVE_COUNT_MAX = 3

#: Ключи секции ``backends.ssh``; неизвестный ключ — ошибка конфигурации.
KNOWN_OPTION_KEYS = frozenset(
    {
        "host",
        "port",
        "user",
        "identity_file",
        "remote_workdir",
        "connect_timeout",
        "known_hosts",
        "strict_host_key_checking",
        "ssh_bin",
        "ssh_options",
    }
)

#: Опции ``-o`` из секции конфигурации, которые разрешено передавать клиенту.
#: Белый список, а не чёрный: чужая опция может изменить способ подключения
#: так, что проверки бэкенда перестанут что-либо значить.
ALLOWED_SSH_OPTIONS = (
    "ProxyJump",
    "ServerAliveInterval",
    "ServerAliveCountMax",
    "TCPKeepAlive",
    "ConnectionAttempts",
)

#: Опции, которые исполняют локальную команду или подменяют проверенный хост.
#: Каждая — локальное исполнение кода из конфигурации, поэтому отказ с именем
#: ключа, а не «опция не разрешена».
FORBIDDEN_SSH_OPTIONS = {
    "proxycommand": "она исполняет произвольную локальную команду из конфигурации",
    "localcommand": "она исполняет произвольную локальную команду при подключении",
    "permitlocalcommand": "она разрешает локальную команду из конфигурации",
    "knownhostscommand": "она исполняет произвольную локальную команду для known_hosts",
    "match": "она управляет разбором конфигурации клиента",
    "hostname": "она подменяет проверенный хост",
}

_ALLOWED_SSH_OPTION_CANON = {name.lower(): name for name in ALLOWED_SSH_OPTIONS}

#: Имя хоста: буквы, цифры, точка, подчёркивание, двоеточие (IPv6), дефис,
#: скобки (``[::1]``). Ни ``@`` (он меняет разбор на ``user@host``), ни
#: пробелов, ни NUL: такие символы клиент разберёт иначе, чем мы проверили.
_HOST_RE = re.compile(r"^[A-Za-z0-9._:\-\[\]]+$")

#: Имя пользователя удалённой стороны.
_USER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9._-]*$")

#: Переменные, нужные самому клиенту ssh (agent, конфиг, локали, PATH).
#: Полное окружение процесса не форвардится: остальное клиенту не нужно, а
#: секрет из окружения иначе ушёл бы в дочерний процесс.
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
    "SSH_AUTH_SOCK",
    "SSH_AGENT_PID",
)

#: Маркер провала префикса ``cd``: каталога на удалённой стороне нет
#: (воркспейс не синхронизирован). Его печатает сама удалённая оболочка в
#: ветке ``||`` — поэтому отказ перехода распознаётся по маркеру при любом
#: коде возврата, а не по коду ``255`` (``sh``/``bash``/``dash`` возвращают
#: из ``cd`` код ``1``) и не по тексту ошибки оболочки, который зависит от
#: оболочки и может совпасть со stderr самой команды.
CD_MISSING_MARKER = "prokop:remote-workdir-missing"


def client_env(ambient: Optional[Mapping[str, str]] = None) -> dict[str, str]:
    """Окружение клиента ssh: белый список клиентских переменных + UTF-8-режим.

    Полное окружение процесса не форвардится: в дочерний процесс клиента
    попадают только ``PATH``, ``HOME``, agent и локаль (``_CLI_ENV_KEYS``) плюс
    UTF-8-режим вывода пакета. Токены и ключи API из окружения машины не видят
    даже клиента ssh. Тот же список использует проба ``doctor`` (``ssh -G``):
    диагностика не должна быть мягче исполнения.
    """
    source: Mapping[str, str] = os.environ if ambient is None else ambient
    resolved: dict[str, str] = {}
    for wanted in _CLI_ENV_KEYS:
        if wanted in source:
            resolved[wanted] = source[wanted]
            continue
        if os.name == "nt":
            # На Windows имена переменных регистронезависимы, а обычный словарь
            # (например, после слияния с env команды) — нет.
            for key in source:
                if str(key).upper() == wanted.upper():
                    resolved[wanted] = source[key]
                    break
    return child_env(resolved)

#: Категории сбоя соединения по stderr клиента. Порядок важен: сначала
#: узкие признаки (ключ, хост), потом общие (``permission denied``).
_SSH_ERROR_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "host_key",
        (
            "host key verification failed",
            "remote host identification has changed",
            "no matching host key",
            "host key for",
            "host key algorithm",
            "no rsa host key is known",
        ),
    ),
    (
        "identity",
        (
            "identity file",
            "no such identity",
            "load key",
            "bad permissions",
            "is not accessible",
            "invalid format",
            "encrypted private key",
        ),
    ),
    (
        "auth",
        (
            "permission denied",
            "authentication failed",
            "too many authentication failures",
            "no supported authentication methods",
            "agent admitted failure",
        ),
    ),
    (
        "network",
        (
            "connection refused",
            "connection timed out",
            "connection reset",
            "network is unreachable",
            "no route to host",
            "could not resolve hostname",
            "name or service not known",
            "temporary failure in name resolution",
            "connection closed by",
            "kex_exchange_identification",
            "ssh_exchange_identification",
            "operation timed out",
            "broken pipe",
        ),
    ),
    (
        "config",
        (
            "bad configuration option",
            "unknown option",
            "unsupported option",
            "unrecognized option",
            "can't open user config",
            "command-line:",
            "terminating, ",
        ),
    ),
)

#: Длина причины сбоя в сообщении об ошибке: хвост stderr бывает длинным и
#: содержит пути с локальными именами пользователей.
_MAX_REASON_CHARS = 200


def validate_remote_workdir(value: str) -> str:
    """Проверить удалённый рабочий каталог и вернуть нормализованный путь.

    Требования: абсолютный POSIX-путь, без ``..``, без обратной косой черты и
    буквы диска Windows, без NUL и переводов строк. Тильда запрещена явно:
    каталог подставляется в кавычках, где оболочка её не раскрывает, и путь
    ``~/project`` означал бы буквальный каталог с именем ``~``.
    """
    text = str(value or "").strip()
    if not text:
        raise InfrastructureError("удалённый рабочий каталог не задан (remote_workdir)")
    if "\x00" in text:
        raise InfrastructureError("удалённый рабочий каталог не может содержать NUL")
    if "\n" in text or "\r" in text:
        raise InfrastructureError("удалённый рабочий каталог не может содержать перевод строки")
    if "\\" in text:
        raise InfrastructureError(
            f"удалённый рабочий каталог должен быть POSIX-путём (без '\'): {text}"
        )
    if re.match(r"^[A-Za-z]:", text):
        raise InfrastructureError(
            f"удалённый рабочий каталог не может быть путём Windows: {text}"
        )
    if text.startswith("~"):
        raise InfrastructureError(
            f"удалённый рабочий каталог не раскрывает '~' — укажите абсолютный путь: {text}"
        )
    if not text.startswith("/"):
        raise InfrastructureError(
            f"удалённый рабочий каталог должен быть абсолютным: {text}"
        )
    if ".." in text.split("/"):
        raise InfrastructureError(
            f"удалённый рабочий каталог не может содержать '..': {text}"
        )
    normalized = posixpath.normpath(text)
    if not normalized.startswith("/"):
        raise InfrastructureError(
            f"удалённый рабочий каталог должен быть абсолютным: {text}"
        )
    return normalized


def _bounded_int(value: Any, *, field: str, label: str, low: int, high: int) -> int:
    """Целое в диапазоне ``low..high`` (``bool`` и дробное — ошибка, не округление).

    Молчаливое приведение здесь опаснее отказа: ``22.5`` исполнилось бы на
    порту ``22``, ``True`` — на порту ``1``, а ``"abc"`` ушло бы клиенту
    строкой ``-o ConnectTimeout=abc`` и всплыло бы уже в stderr ssh.
    """
    if isinstance(value, bool) or (
        isinstance(value, float) and not value.is_integer()
    ):
        raise InfrastructureError(
            f"некорректный {label}: {value!r} (backends.ssh.{field})"
        )
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise InfrastructureError(
            f"некорректный {label}: {value!r} (backends.ssh.{field})"
        ) from exc
    if not low <= number <= high:
        raise InfrastructureError(
            f"{label} вне диапазона {low}..{high}: {number} "
            f"(backends.ssh.{field})"
        )
    return number


@dataclass(frozen=True)
class SSHOptions:
    """Настройки удалённого бэкенда SSH.

    Конструктор остаётся чистым: он нормализует и проверяет форму значений, но
    не обращается к файловой системе. Существование ``identity_file`` и
    каталога ``known_hosts`` проверяет :func:`_validate_config_section` на
    границе разбора конфигурации — там ошибка обязана всплыть до подключения.

    Уровня изоляции у ssh нет: изоляцию даёт сама машина и учётная запись
    ``user``; выдумывать уровни значило бы обещать то, чего бэкенд не делает.
    """

    host: str = ""
    port: int = 22
    user: Optional[str] = None
    identity_file: Optional[str] = None
    remote_workdir: str = ""
    connect_timeout: int = 10
    known_hosts: Optional[str] = None
    strict_host_key_checking: str = DEFAULT_STRICT_HOST_KEY_CHECKING
    ssh_bin: tuple[str, ...] = ("ssh",)
    ssh_options: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        host = str(self.host or "").strip()
        if not host:
            raise InfrastructureError("хост ssh не задан (backends.ssh.host)")
        if host.startswith("-"):
            raise InfrastructureError(
                f"некорректный хост ssh: {host!r} (имя хоста не может начинаться с '-'): "
                "такое значение клиент принял бы за опцию"
            )
        if not _HOST_RE.match(host):
            raise InfrastructureError(
                f"некорректный хост ssh: {host!r} "
                "(допустимо: буквы, цифры, '.', '_', ':', '-', '[', ']')"
            )
        object.__setattr__(self, "host", host)

        # Дробный или булев порт — ошибка, а не молчаливое округление до
        # целого: `22.5` исполнялось бы на порту `22` без единого сообщения.
        object.__setattr__(
            self,
            "port",
            _bounded_int(self.port, field="port", label="порт ssh", low=1, high=65535),
        )
        object.__setattr__(
            self,
            "connect_timeout",
            _bounded_int(
                self.connect_timeout,
                field="connect_timeout",
                label="connect_timeout ssh",
                low=1,
                high=60,
            ),
        )

        if self.user is not None:
            user = str(self.user).strip()
            if not user:
                raise InfrastructureError("пустое имя пользователя ssh (backends.ssh.user)")
            if not _USER_RE.match(user):
                raise InfrastructureError(
                    f"некорректное имя пользователя ssh: {user!r} "
                    "(допустимо: буквы, цифры, '.', '_', '-')"
                )
            object.__setattr__(self, "user", user)

        for field_name in ("identity_file", "known_hosts"):
            raw = getattr(self, field_name)
            if raw is None:
                continue
            text = str(raw).strip()
            if not text:
                raise InfrastructureError(f"пустой путь {field_name} (backends.ssh.{field_name})")
            if "\x00" in text:
                raise InfrastructureError(f"путь {field_name} не может содержать NUL")
            if field_name == "known_hosts" and any(char.isspace() for char in text):
                # Значение уходит одной строкой `-o UserKnownHostsFile=…`:
                # пробел клиент разберёт как конец значения и вторую опцию.
                raise InfrastructureError(
                    f"путь known_hosts не может содержать пробелы: {text}"
                )
            object.__setattr__(self, field_name, str(Path(text).expanduser()))

        strict = str(self.strict_host_key_checking or "").strip().lower()
        if strict not in STRICT_HOST_KEY_VALUES:
            raise InfrastructureError(
                f"неизвестный режим strict_host_key_checking: "
                f"{self.strict_host_key_checking!r} "
                f"(допустимо: {', '.join(STRICT_HOST_KEY_VALUES)})"
            )
        object.__setattr__(self, "strict_host_key_checking", strict)

        bin_message = (
            "некорректный ssh_bin: ожидается строка команды или список непустых "
            f"строк (backends.ssh.ssh_bin), получено {self.ssh_bin!r}"
        )
        bin_parts = self.ssh_bin
        if isinstance(bin_parts, str):
            try:
                parts = shlex.split(bin_parts)
            except ValueError as exc:
                raise InfrastructureError(bin_message) from exc
            if not parts:
                raise InfrastructureError(
                    "исполняемый файл ssh не задан (backends.ssh.ssh_bin)"
                )
            bin_parts = tuple(parts)
        elif isinstance(bin_parts, (list, tuple)) and all(
            isinstance(part, str) for part in bin_parts
        ):
            bin_parts = tuple(bin_parts)
            if not bin_parts or not bin_parts[0].strip():
                raise InfrastructureError(
                    "исполняемый файл ssh не задан (backends.ssh.ssh_bin)"
                )
            if any(not part.strip() for part in bin_parts):
                raise InfrastructureError(bin_message)
        else:
            # Число, словарь, bool и прочее: иначе получился бы сырой
            # TypeError из недр разбора, а doctor ловит только
            # InfrastructureError и падал бы кодом 2 вместо предупреждения.
            raise InfrastructureError(bin_message)
        object.__setattr__(self, "ssh_bin", bin_parts)

        object.__setattr__(self, "remote_workdir", validate_remote_workdir(self.remote_workdir))
        object.__setattr__(self, "ssh_options", _normalize_ssh_options(self.ssh_options))

    @classmethod
    def from_dict(cls, data: Optional[Mapping[str, Any]]) -> "SSHOptions":
        """Собрать настройки из секции ``backends.ssh`` профиля.

        Разбор строже конструктора: это граница конфигурации. Неизвестный
        ключ — ошибка с его именем (опечатка ``hots`` иначе оставила бы пустой
        хост и сломала бы запуск позже, в непонятном месте), а существование
        файла ключа и каталога ``known_hosts`` проверяется здесь же.
        """
        if data is None:
            options = cls()
        else:
            if not isinstance(data, Mapping):
                raise InfrastructureError("секция backends.ssh должна быть словарём")
            unknown = sorted(set(data) - KNOWN_OPTION_KEYS)
            if unknown:
                raise InfrastructureError(
                    "неизвестный ключ backends.ssh: "
                    + ", ".join(unknown)
                    + " (допустимо: "
                    + ", ".join(sorted(KNOWN_OPTION_KEYS))
                    + ")"
                )
            values = {key: value for key, value in data.items() if value is not None}
            options = cls(**values)
        _validate_config_section(options)
        return options


def _normalize_ssh_options(value: Any) -> tuple[tuple[str, str], ...]:
    """Привести ``ssh_options`` к кортежу пар «ключ, значение».

    Допустимые формы: словарь, строка ``Key=Value``, список строк
    ``Key=Value``, список пар. Любая другая форма — ошибка: молча
    отброшенная опция оставила бы соединение не таким, как в конфигурации.
    """
    if value is None:
        return ()
    if isinstance(value, Mapping):
        items: list[Any] = list(value.items())
    elif isinstance(value, str):
        items = [value]
    else:
        try:
            items = list(value)
        except TypeError as exc:
            # Число/объект вместо списка: иначе получился бы TypeError из
            # недр разбора, а не ошибка конфигурации с понятным текстом.
            raise InfrastructureError(
                f"опция ssh должна быть словарём, строкой или списком пар: {value!r}"
            ) from exc

    pairs: list[tuple[str, str]] = []
    for item in items:
        if isinstance(item, Mapping):
            for key, item_value in item.items():
                pairs.append(_normalize_ssh_option(key, item_value))
        elif isinstance(item, str):
            key, separator, item_value = item.partition("=")
            if not separator:
                raise InfrastructureError(
                    f"опция ssh должна быть в форме Key=Value: {item!r}"
                )
            pairs.append(_normalize_ssh_option(key, item_value))
        elif isinstance(item, (list, tuple)) and len(item) == 2:
            pairs.append(_normalize_ssh_option(item[0], item[1]))
        else:
            raise InfrastructureError(
                f"опция ssh должна быть парой ключ/значение: {item!r}"
            )
    return tuple(pairs)


def _normalize_ssh_option(key: Any, value: Any) -> tuple[str, str]:
    """Проверить одну опцию ``-o`` по белому списку и вернуть её канонический вид."""
    name = str(key or "").strip()
    if not name:
        raise InfrastructureError("пустое имя опции ssh")
    lowered = name.lower()
    if lowered in FORBIDDEN_SSH_OPTIONS:
        raise InfrastructureError(
            f"опция ssh {name} запрещена: {FORBIDDEN_SSH_OPTIONS[lowered]}"
        )
    canonical = _ALLOWED_SSH_OPTION_CANON.get(lowered)
    if canonical is None:
        raise InfrastructureError(
            f"опция ssh не разрешена: {name} "
            f"(допустимо: {', '.join(ALLOWED_SSH_OPTIONS)})"
        )
    text = str(value if value is not None else "").strip()
    if not text:
        raise InfrastructureError(f"пустое значение опции ssh {canonical}")
    if "\x00" in text or any(char.isspace() for char in text):
        raise InfrastructureError(
            f"значение опции ssh {canonical} не может содержать пробелы и NUL"
        )
    return canonical, text


def _validate_config_section(options: "SSHOptions") -> None:
    """Проверить то, что нельзя проверить в чистом конструкторе.

    Существование файла ключа и каталога файла известных хостов проверяется
    до первого подключения: иначе ``ssh`` вернул бы 255, а причина всплыла бы
    как «сбой соединения» уже после попытки.
    """
    if options.identity_file:
        key_path = Path(options.identity_file).expanduser()
        if not key_path.is_file():
            raise InfrastructureError(
                f"файл ключа ssh не найден: {options.identity_file}"
            )
    if options.known_hosts:
        hosts_dir = Path(options.known_hosts).expanduser().parent
        if not hosts_dir.is_dir():
            raise InfrastructureError(
                f"каталог known_hosts не найден: {hosts_dir}"
            )


def build_remote_command(remote_workdir: str, argv: Sequence[str]) -> str:
    """Собрать строку удалённой команды: ``cd <каталог> || { … ; exit 1 ; } && exec <argv…>``.

    Удалённая сторона обязана иметь POSIX-оболочку (``sh``, ``bash``,
    ``dash``): именно она разбирает эту строку. Каждый элемент argv
    цитируется отдельно (``shlex.quote``), поэтому аргумент с пробелом,
    ``;``, кавычкой или ``$(…)`` остаётся ровно одним словом и не может
    выполниться как часть оболочки.

    Префикс не просто делает ``cd``: при отсутствии каталога он печатает в
    stderr уникальный маркер :data:`CD_MISSING_MARKER` и выходит с кодом ``1``.
    По маркеру бэкенд отличает «каталога нет на сервере» от любого кода
    возврата удалённой команды — код ``cd`` у ``sh``/``bash``/``dash`` равен
    ``1``, а не ``255``, а текст ошибки оболочки зависит от оболочки и может
    совпасть со stderr самой команды. ``exec`` заменяет оболочку процессом
    команды — иначе сигнал и код возврата терялись бы в подоболочке.
    """
    workdir = validate_remote_workdir(remote_workdir)
    args = [str(item) for item in argv]
    if not args:
        raise InfrastructureError("пустая команда для ssh")
    for item in args:
        if "\x00" in item:
            raise InfrastructureError("аргумент команды не может содержать NUL")
    quoted = " ".join(shlex.quote(item) for item in args)
    guard = (
        f"|| {{ echo {shlex.quote(CD_MISSING_MARKER)} >&2 ; exit 1 ; }} && exec "
    )
    return f"cd {shlex.quote(workdir)} {guard}{quoted}"


def build_ssh_argv(
    options: SSHOptions,
    *,
    remote_workdir: str,
    argv: Sequence[str],
) -> list[str]:
    """Собрать argv запуска клиента ssh (чистая функция).

    Порядок флагов фиксирован и проверяется тестами:

    ``<ssh_bin…> -T -o BatchMode=yes -o StrictHostKeyChecking=<…>
    [-o UserKnownHostsFile=…] -o ConnectTimeout=<n> [-o IdentitiesOnly=yes]
    -o ServerAliveInterval=15 -o ServerAliveCountMax=3 [-o Key=Value…]
    -p <port> [-i <путь>] [-l <user>] <host> <удалённая команда>``

    После хоста ровно один элемент: собранная строка удалённой команды с
    собственным POSIX-цитированием. Стандартные keepalive-опции стоят до
    опций из конфигурации, поэтому явная настройка пользователя их
    перекрывает (у клиента действует последнее значение).
    """
    command = list(options.ssh_bin)
    command += [
        "-T",
        "-o",
        "BatchMode=yes",
        "-o",
        f"StrictHostKeyChecking={options.strict_host_key_checking}",
    ]
    if options.known_hosts:
        command += ["-o", f"UserKnownHostsFile={options.known_hosts}"]
    command += ["-o", f"ConnectTimeout={options.connect_timeout}"]
    if options.identity_file:
        # Явный ключ + отказ от прочих идентичностей: иначе клиент перебирает
        # ключи агента и упирается в MaxAuthTries вместо заявленного ключа.
        command += ["-o", "IdentitiesOnly=yes"]
    command += [
        "-o",
        f"ServerAliveInterval={SERVER_ALIVE_INTERVAL}",
        "-o",
        f"ServerAliveCountMax={SERVER_ALIVE_COUNT_MAX}",
    ]
    for key, value in options.ssh_options:
        command += ["-o", f"{key}={value}"]
    command += ["-p", str(options.port)]
    if options.identity_file:
        command += ["-i", options.identity_file]
    if options.user:
        command += ["-l", options.user]
    command.append(options.host)
    command.append(build_remote_command(remote_workdir, argv))
    return command


class SSHBackend(TerminalBackend):
    """Бэкенд: каждая команда исполняется клиентом ssh на удалённом хосте."""

    name = "ssh"

    def __init__(
        self,
        *,
        workspace: Optional[str] = None,
        options: Optional[SSHOptions] = None,
        timeout: Optional[float] = DEFAULT_TIMEOUT,
        dump_dir: Optional[str] = None,
        max_output_chars: int = DEFAULT_MAX_OUTPUT_CHARS,
    ) -> None:
        # Без явных настроек (хотя бы host) бэкенд не создаётся: пустой хост —
        # ошибка конфигурации, а не повод исполнить команду локально.
        options = options or SSHOptions()
        if timeout is None:
            # `None` не должен превращаться в «ждать вечно»: у клиента ssh
            # нет своего потолка на время команды, поэтому общий таймаут
            # бэкенда действует всегда.
            timeout = DEFAULT_TIMEOUT
        super().__init__(workdir=workspace, timeout=timeout)
        self.options = options
        self.workspace = Path(str(workspace) if workspace else str(Path.cwd())).resolve()
        self.workspace.mkdir(parents=True, exist_ok=True)
        self._cwd = self.workspace
        self.dump_dir = Path(dump_dir) if dump_dir else (self.workspace / ".prokop_dumps")
        self.max_output_chars = max_output_chars

    # --- публичные операции ----------------------------------------------

    @property
    def cwd(self) -> str:
        """Текущая директория в терминах хоста (внутри рабочей копии)."""
        return str(self._cwd)

    @property
    def remote_cwd(self) -> str:
        """Текущая директория в терминах удалённой машины."""
        return self._remote_path(self._cwd)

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
        бы исполнять на удалённой машине произвольный shell-код без разбора.
        Переход ``cd <путь>`` меняет только отслеживаемый каталог и соединения
        не открывает — паритет с контейнерным бэкендом.
        """
        self._reject_env(env)
        command = (command or "").strip()
        if not command:
            return CommandResult(exit_code=0)
        if _SHELL_META.search(command):
            raise InfrastructureError(
                "ssh-бэкенд не исполняет shell-синтаксис: "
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

        result = self.run_argv(argv, cwd=cwd, timeout=timeout)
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
        """Исполнить argv на удалённой машине.

        Один вызов — одно соединение. Код 0..254 принадлежит удалённой команде
        и возвращается как есть; ``255`` означает сбой самого клиента и
        классифицируется по stderr (или возвращается как результат, если
        причина не распознана). Провал префикса ``cd`` распознаётся по
        маркеру :data:`CD_MISSING_MARKER` при любом коде возврата.
        """
        self._reject_env(env)
        args = [str(item) for item in argv]
        if not args:
            return CommandResult(exit_code=0)

        host_cwd = self._resolve_cwd(cwd)
        remote_cwd = self._remote_path(host_cwd)
        command = build_ssh_argv(
            self.options,
            remote_workdir=remote_cwd,
            argv=args,
        )
        proc, out, err, timed_out = self._spawn(command, timeout=timeout)
        exit_code = -1 if timed_out else (proc.returncode or 0)

        if not timed_out:
            self._raise_remote_failure(remote_cwd, exit_code, err)

        truncated, was_truncated = truncate_output(out, self.max_output_chars)
        dump_path: Optional[str] = None
        if was_truncated:
            dump_path = str(
                write_dump(
                    self.dump_dir,
                    out,
                    f"ssh-{int(time.time())}-{os.getpid()}",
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

    def _reject_env(self, env: Optional[Mapping[str, str]]) -> None:
        """Окружение не форвардится: непустой ``env`` — инфраструктурная ошибка.

        Молча проигнорировать переменные нельзя: команда, рассчитывавшая на
        них, выполнилась бы с другими значениями и без единого сообщения.
        """
        if env:
            raise InfrastructureError(
                "ssh-бэкенд не передаёт окружение удалённой команде "
                f"(задано переменных: {len(env)}): используйте"
                " `env`/`-o SendEnv` на сервере или передайте значения в команде"
            )

    def _spawn(
        self,
        command: list[str],
        *,
        timeout: Optional[float],
    ) -> tuple[subprocess.Popen, str, str, bool]:
        """Запустить клиент ssh и дождаться его."""
        try:
            proc = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding=OUTPUT_ENCODING,
                errors="replace",
                env=self._cli_env(),
                start_new_session=(os.name != "nt"),
            )
        except (OSError, ValueError) as exc:
            raise InfrastructureError(
                f"не удалось запустить ssh: {exc}", cause=exc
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
            timed_out = True
        return proc, out or "", err or "", timed_out

    def _cli_env(self) -> dict[str, str]:
        """Окружение клиента ssh: белый список плюс UTF-8-режим вывода.

        ``os.environ`` целиком не форвардится: клиенту нужны пути, agent и
        локаль, а остальные переменные машины (токены, ключи API) к нему
        отношения не имеют и в дочерний процесс попадать не должны.
        """
        return client_env(os.environ)

    def _raise_remote_failure(
        self, remote_cwd: str, exit_code: int, err: str
    ) -> None:
        """Отличить провал префикса ``cd`` и сбой клиента от кода команды.

        Провал ``cd`` распознаётся по маркеру :data:`CD_MISSING_MARKER` при
        любом коде возврата: удалённая оболочка выходит из ветки ``||`` кодом
        ``1``, а не ``255``, и текст её ошибки зависит от оболочки. Остальные
        категории — только для кода ``255`` (сбой клиента); если признак не
        распознан, бэкенд не выдумывает причину, а возвращает обычный
        результат — вызывающий код увидит ровно то, что сообщил ssh.
        """
        text = (err or "").strip()
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        last = lines[-1] if lines else "причина не сообщена"
        lowered = text.lower()

        if CD_MISSING_MARKER in text:
            raise InfrastructureError(
                f"удалённый рабочий каталог не найден: {remote_cwd} "
                "(воркспейс не синхронизирован)"
            )

        if exit_code != SSH_FAILURE:
            return

        for category, patterns in _SSH_ERROR_PATTERNS:
            if any(pattern in lowered for pattern in patterns):
                reason = last[:_MAX_REASON_CHARS]
                if category == "host_key":
                    raise InfrastructureError(
                        f"ssh host_key: {reason}. Проверьте ключ хоста: "
                        f"ssh-keyscan -p {self.options.port} "
                        f"{self.options.host} >> "
                        f"{self.options.known_hosts or '~/.ssh/known_hosts'} "
                        "(или strict_host_key_checking: accept-new)"
                    )
                raise InfrastructureError(f"ssh {category}: {reason}")

    def _resolve_cwd(self, cwd: Optional[str]) -> Path:
        """Каталог запуска: путь на хосте внутри рабочей копии."""
        if cwd is None:
            host = self._cwd
        else:
            host = self._resolve_target(str(cwd), None)
        self._relative(host)
        return host

    def _resolve_target(self, target: str, cwd: Optional[str]) -> Path:
        """Разрешить путь (хостовый, удалённый или относительный) в путь хоста."""
        root = self.workspace
        raw = (target or "").strip()
        if not raw:
            raise InfrastructureError(
                "переход в домашний каталог не отображается в удалённый рабочий каталог"
            )
        remote_root = self.options.remote_workdir
        if raw == remote_root or raw.startswith(remote_root.rstrip("/") + "/"):
            candidate = root / raw[len(remote_root.rstrip("/")):].lstrip("/")
        else:
            path = Path(raw).expanduser()
            base = Path(cwd) if cwd else self._cwd
            candidate = path if path.is_absolute() else (base / path)
        host = Path(os.path.normpath(str(candidate)))
        self._relative(host)
        return host

    def _relative(self, host: Path) -> str:
        """POSIX-путь внутри рабочей копии (иначе — инфраструктурная ошибка)."""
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
                    f"каталог вне рабочей копии (удалённый корень "
                    f"{self.options.remote_workdir}): {host} (корень: {root})"
                ) from None
        rel_posix = rel.as_posix()
        return "" if rel_posix in ("", ".") else rel_posix

    def _remote_path(self, host: Path) -> str:
        """Удалённый путь для хостового каталога внутри рабочей копии."""
        rel = self._relative(host)
        if not rel:
            return self.options.remote_workdir
        return posixpath.join(self.options.remote_workdir, rel)

    def _remote_target(self, command: str, remote_cwd: str) -> Optional[str]:
        """Итоговый путь ``cd`` в терминах удалённой машины (POSIX)."""
        matches = list(CD_RE.finditer(command or ""))
        if not matches:
            return None
        raw = matches[-1].group(1).strip().strip('"').strip("'")
        if not raw:
            return "/"
        if raw.startswith("/"):
            return posixpath.normpath(raw)
        return posixpath.normpath(posixpath.join(remote_cwd, raw))

    def _apply_cd(self, command: str) -> None:
        """Учесть ``cd`` в отслеживаемой директории (без нового соединения)."""
        target = self._remote_target(command, self.remote_cwd)
        if target is None:
            return
        host = self._resolve_target(target, None)
        if host.is_dir():
            self._cwd = host
