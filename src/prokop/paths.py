"""Пути состояния профиля — тонкий слой над ``prokop.home``.

Единственный источник истины о расположении состояния — модуль
:mod:`prokop.home` (``PROKOP_HOME`` или ``~/.prokop``; профиль —
``PROKOP_PROFILE`` или ``default``). Здесь живут только именованные
подкаталоги и файлы профиля (логи, база состояния, память, провайдеры).

Модуль намеренно **не знает о платформе**: раскладка каталогов одинакова на
Windows, macOS и Linux. Различия окружения задаются переменной
``PROKOP_HOME``, а не ветвлением по операционной системе.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

from . import home

#: Имя профиля по умолчанию (реэкспорт из ``home``).
DEFAULT_PROFILE = home.DEFAULT_PROFILE

#: Переменная окружения, переопределяющая базу домашних каталогов.
ENV_HOME = home.ENV_HOME

#: Имя подкаталога с пользовательскими провайдерами (YAML/Python).
PROVIDERS_DIR = "providers"

#: Имя подкаталога с пользовательскими провайдерами памяти.
MEMORY_PROVIDERS_DIR = "memory_providers"

#: Имя подкаталога логов.
LOGS_DIR = "logs"

#: Имя подкаталога памяти профиля (JSONL и индекс памяти).
MEMORY_DIR = "memory"

#: Имя подкаталога прогонов (журнал хода ``log.jsonl``).
RUNS_DIR = "runs"

#: Имя подкаталога сводного журнала прогонов (``journal/<run_id>.jsonl``).
JOURNAL_DIR = "journal"

#: Имя подкаталога карточек передачи (``handoff/<run_id>.json|.md``).
HANDOFF_DIR = "handoff"

#: Имя подкаталога состояния гейтвея (курсоры, сессии, статистика).
GATEWAY_DIR = "gateway"

#: Имя подкаталога трасс хода (``<профиль>/traces/<session_id>.jsonl``).
TRACES_DIR = "traces"

#: Имя подкаталога Task Engine (``<профиль>/tasks/``).
TASKS_DIR = "tasks"

#: Имя подкаталога состояния устойчивости провайдеров и ключей.
STATE_DIR = "state"

#: Имя файла здоровья провайдеров (``state/health.json``).
HEALTH_FILENAME = "health.json"

#: Имя файла базы состояния профиля (сессии, сообщения, мета).
DATABASE_NAME = "state.db"

#: Имя файла индекса памяти профиля (SQLite FTS5).
MEMORY_INDEX_NAME = "memory.db"

#: Имя файла памяти источников профиля (``sources.db``, schema version 1).
SOURCES_DB_NAME = "sources.db"


def resolve_base() -> Path:
    """Возвращает базу домашних каталогов (без профиля)."""
    return home.root_dir()


def resolve_home(profile: str | None = None) -> Path:
    """Возвращает домашний каталог указанного профиля.

    Каталог не создаётся на диске — только вычисляется путь.
    """
    if profile is None or profile == "":
        return home.root_dir() / home.profile_name()
    # Абсолютный путь — уже готовый домашний каталог профиля (его передают
    # фабрики памяти/логов), а не имя профиля.
    candidate = Path(profile)
    if candidate.is_absolute():
        return candidate
    return home.root_dir() / home.validate_profile_name(profile)


def resolve_config_path(profile: str | None = None) -> Path:
    """Возвращает путь к ``config.yaml`` профиля."""
    return resolve_home(profile) / "config.yaml"


def resolve_data_path(profile: str | None = None) -> Path:
    """Возвращает каталог данных профиля (создаётся при записи)."""
    return resolve_home(profile)


def resolve_database_path(profile: str | None = None) -> Path:
    """Возвращает путь к SQLite-базе состояния профиля (``state.db``)."""
    return resolve_home(profile) / DATABASE_NAME


def database_path(home: Path | str) -> Path:
    """Путь к базе состояния в конкретном домашнем каталоге профиля.

    Единственная точка, где имя базы соединяется с каталогом: профиль может
    быть передан и именем (:func:`resolve_database_path`), и готовым каталогом
    (CLI-контекст, тесты) — имя файла в обоих случаях одно.
    """
    return Path(home) / DATABASE_NAME


def replace_file(source: Path | str, target: Path | str, *, attempts: int = 3) -> None:
    """Атомарно подменить файл, переживая кратковременную блокировку.

    ``os.replace`` на Windows может получить отказ, если свежесозданный файл в
    этот момент сканирует антивирус или индексатор. Делается ``attempts``
    попыток с короткой паузой (значение меньше 1 считается одной попыткой), а
    после последней ошибка пробрасывается — молча терять данные нельзя.
    """
    src, dst = str(source), Path(target)
    tries = max(int(attempts), 1)
    for attempt in range(tries):
        try:
            os.replace(src, dst)
            return
        except OSError:
            if attempt == tries - 1:
                raise
            time.sleep(0.05)


def sources_database_path(home: Path | str) -> Path:
    """Путь к базе памяти источников в конкретном домашнем каталоге профиля."""
    return Path(home) / SOURCES_DB_NAME


def resolve_sources_path(profile: str | None = None) -> Path:
    """Возвращает путь к базе памяти источников (``<дом>/sources.db``).

    Каталог/файл не создаётся на диске — только вычисляется путь; база
    появляется лишь при ``memory.sources.enabled: true``.
    """
    return resolve_home(profile) / SOURCES_DB_NAME


def resolve_memory_index_path(profile: str | None = None) -> Path:
    """Возвращает путь к индексу памяти профиля (``<дом>/memory/memory.db``)."""
    return resolve_home(profile) / MEMORY_DIR / MEMORY_INDEX_NAME


def resolve_logs_path(profile: str | None = None) -> Path:
    """Возвращает каталог логов профиля."""
    return resolve_home(profile) / LOGS_DIR


def resolve_providers_dir(profile: str | None = None) -> Path:
    """Возвращает каталог пользовательских провайдеров профиля."""
    return resolve_home(profile) / PROVIDERS_DIR


def resolve_memory_providers_dir(profile: str | None = None) -> Path:
    """Возвращает каталог пользовательских провайдеров памяти профиля."""
    return resolve_home(profile) / MEMORY_PROVIDERS_DIR


def resolve_runs_path(profile: str | None = None) -> Path:
    """Возвращает каталог прогонов профиля (журналы ``runs/<run_id>.jsonl``)."""
    return resolve_home(profile) / RUNS_DIR


def resolve_journal_path(profile: str | None = None) -> Path:
    """Возвращает каталог сводных журналов прогонов профиля."""
    return resolve_home(profile) / JOURNAL_DIR


def resolve_handoff_path(profile: str | None = None) -> Path:
    """Возвращает каталог карточек передачи прогона профиля."""
    return resolve_home(profile) / HANDOFF_DIR


def resolve_gateway_path(profile: str | None = None) -> Path:
    """Возвращает каталог состояния гейтвея профиля (``<дом>/gateway``).

    У каждого профиля свой каталог, поэтому состояние, курсоры и блокировка
    одного профиля не пересекаются с другим. Каталог не создаётся на диске —
    только вычисляется путь.
    """
    return resolve_home(profile) / GATEWAY_DIR


def resolve_traces_path(profile: str | None = None) -> Path:
    """Возвращает каталог трасс профиля (``<дом>/traces``).

    Каталог не создаётся на диске — только вычисляется путь; трасса opt-in и
    создаёт каталог лишь при ``trace.enabled: true``.
    """
    return resolve_home(profile) / TRACES_DIR


def resolve_tasks_path(profile: str | None = None) -> Path:
    """Возвращает каталог Task Engine профиля (``<дом>/tasks``).

    Каталог не создаётся на диске — только вычисляется путь; Task Engine
    opt-in и создаёт каталог лишь при работе с задачами. Реестр
    ``orchestrator/tasks.json`` живёт отдельно и сюда не относится.
    """
    return resolve_home(profile) / TASKS_DIR


def resolve_state_path(profile: str | None = None) -> Path:
    """Возвращает каталог состояния устойчивости профиля (``<дом>/state``).

    Каталог не создаётся на диске — только вычисляется путь.
    """
    return resolve_home(profile) / STATE_DIR


def resolve_health_path(profile: str | None = None) -> Path:
    """Возвращает путь к файлу здоровья провайдеров (``<дом>/state/health.json``)."""
    return resolve_state_path(profile) / HEALTH_FILENAME


def ensure_home(profile: str | None = None) -> Path:
    """Создаёт (при необходимости) и возвращает домашний каталог профиля."""
    path = resolve_home(profile)
    path.mkdir(parents=True, exist_ok=True)
    return path


def ensure_logs_dir(profile: str | None = None) -> Path:
    """Создаёт и возвращает каталог логов профиля."""
    path = resolve_logs_path(profile)
    path.mkdir(parents=True, exist_ok=True)
    return path
