"""Разрешение провайдера памяти по конфигурации профиля.

Закрывает разрыв, из-за которого `memory.provider` из конфигурации ни на что не
влиял: имя превращается в реализацию и подключается к менеджеру памяти как
внешний провайдер.

Правила: имя не задано → файловый провайдер профиля (память переживает
перезапуск процесса); ``builtin``, ``none`` и ``off`` означают «только
встроенная память»; неизвестное имя даёт предупреждение и тоже оставляет
встроенную память — опечатка в конфигурации не должна ломать запуск агента.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from prokop.config import Config
from prokop.logging_setup import get_logger
from prokop.memory.file_provider import (
    DEFAULT_BUDGET_CHARS,
    DEFAULT_MAX_RECORDS,
    DEFAULT_MIN_SCORE,
    DEFAULT_PREFETCH_LIMIT,
    MEMORY_FILENAME,
    FileMemoryProvider,
)
from prokop.memory.manager import MemoryManager
from prokop.memory.provider import MemoryProvider
from prokop.memory.settings import SessionsConfig, SourcesConfig
from prokop.paths import (
    database_path,
    resolve_memory_index_path,
    sources_database_path,
)

log = get_logger("memory.factory")

#: Имя, означающее «только встроенная память».
BUILTIN = "builtin"

#: Провайдер, подключаемый, когда имя в конфигурации не задано.
DEFAULT_PROVIDER = "file"

#: Имена-псевдонимы, отключающие внешний провайдер (opt-out).
BUILTIN_ALIASES = (BUILTIN, "none", "off")

#: Маркер одноразового уведомления о включении файловой памяти.
NOTICE_FILENAME = ".enabled-notice"

ProviderFactory = Callable[..., MemoryProvider]


def _positive_int(value: Any, default: int) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return int(value) if value > 0 else default


def _retrieval_mode(options: Mapping[str, Any]) -> str:
    """Режим поиска: ``index`` (по умолчанию) или ``legacy``.

    ``index: false`` — тот же откат, что и ``retrieval: legacy``: файл памяти
    читается и пишется как раньше, индекс не создаётся.
    """
    if options.get("index") is False:
        return "legacy"
    return "legacy" if str(options.get("retrieval") or "").strip().lower() == "legacy" else "index"


def _score(value: Any, default: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return min(max(float(value), 0.0), 1.0)


def _sections(
    config: Optional[Config],
) -> tuple[SessionsConfig, SourcesConfig]:
    """Секции ``memory.sessions``/``memory.sources`` (по умолчанию выключены)."""
    memory = getattr(config, "memory", None) if config is not None else None
    sessions = getattr(memory, "sessions", None)
    sources = getattr(memory, "sources", None)
    return (
        sessions if isinstance(sessions, SessionsConfig) else SessionsConfig(),
        sources if isinstance(sources, SourcesConfig) else SourcesConfig(),
    )


def _build_file(
    home: Path,
    options: Mapping[str, Any],
    config: Optional[Config] = None,
) -> MemoryProvider:
    index_path = options.get("index_path")
    sessions_cfg, sources_cfg = _sections(config)
    return FileMemoryProvider(
        home,
        filename=str(options.get("filename") or MEMORY_FILENAME),
        max_records=_positive_int(options.get("max_records"), DEFAULT_MAX_RECORDS),
        prefetch_limit=_positive_int(options.get("prefetch_limit"), DEFAULT_PREFETCH_LIMIT),
        index_path=Path(index_path) if index_path else resolve_memory_index_path(home),
        retrieval=_retrieval_mode(options),
        budget_chars=_positive_int(options.get("budget_chars"), DEFAULT_BUDGET_CHARS),
        digest_ttl_days=_positive_int(options.get("digest_ttl_days"), 0),
        min_score=_score(options.get("min_score"), DEFAULT_MIN_SCORE),
        sessions_config=sessions_cfg,
        sources_config=sources_cfg,
        state_db_path=database_path(home),
        sources_db_path=sources_database_path(home),
    )


#: Доступные внешние провайдеры: имя → фабрика.
PROVIDERS: dict[str, ProviderFactory] = {
    "file": _build_file,
}


def available_providers() -> list[str]:
    """Имена доступных провайдеров (включая встроенный)."""
    return [BUILTIN, *sorted(PROVIDERS)]


def resolve_provider_name(config: Config) -> str:
    """Эффективное имя провайдера с учётом значения по умолчанию.

    Пустое имя означает файловую память профиля; ``builtin``/``none``/``off``
    сводятся к встроенной. Неизвестное имя возвращается как есть — предупреждение
    и откат к встроенной памяти делает :func:`build_default_provider`.
    """
    name = (config.memory.provider or "").strip().lower()
    if not name:
        return DEFAULT_PROVIDER
    if name in BUILTIN_ALIASES:
        return BUILTIN
    return name


def _notify_file_memory(provider: MemoryProvider) -> None:
    """Одно INFO-уведомление о включении файловой памяти (маркер в профиле)."""
    path = getattr(provider, "path", None)
    if path is None:
        return
    marker = Path(path).parent / NOTICE_FILENAME
    try:
        if marker.exists():
            return
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("файловая память включена\n", encoding="utf-8")
    except OSError as exc:  # noqa: BLE001 — уведомление не должно ломать ход
        log.debug("Маркер уведомления о памяти не создан: %s", exc)
        return
    log.info(
        "файловая память включена (%s); отключить: memory.provider: builtin", path
    )


def _make_provider(name: str, config: Config, home: Path) -> Optional[MemoryProvider]:
    """Создать провайдер по имени; неизвестное имя — предупреждение и ``None``."""
    factory = PROVIDERS.get(name)
    if factory is None:
        log.warning(
            "Провайдер памяти %r неизвестен; используется встроенная память. Доступны: %s",
            name,
            ", ".join(available_providers()),
        )
        return None

    try:
        options = config.memory.options or {}
        if factory is _build_file:
            return _build_file(Path(home), options, config)
        return factory(Path(home), options)
    except Exception as exc:  # noqa: BLE001 — сбой провайдера не роняет агента
        log.warning("Провайдер памяти %r не инициализирован: %s", name, exc)
        return None


def build_provider(config: Config, home: Path) -> Optional[MemoryProvider]:
    """Внешний провайдер строго по имени из конфигурации (или ``None``).

    Deprecated: точка входа без дефолта, оставлена для обратной совместимости.
    Пустое имя и ``builtin`` означают отсутствие внешнего провайдера. Решение о
    значении по умолчанию принимает :func:`build_default_provider` — его и
    должен вызывать код хода.
    """
    name = (config.memory.provider or "").strip().lower()
    if not name or name == BUILTIN:
        return None
    return _make_provider(name, config, home)


def build_default_provider(config: Config, home: Path) -> Optional[MemoryProvider]:
    """Внешний провайдер с учётом значения по умолчанию (пусто → файловый)."""
    name = resolve_provider_name(config)
    if name == BUILTIN:
        return None
    return _make_provider(name, config, home)


def build_manager(config: Config, home: Path) -> MemoryManager:
    """Менеджер памяти с подключённым внешним провайдером.

    По умолчанию подключается файловый провайдер профиля; ``builtin``/``none``/
    ``off`` оставляют только встроенную память в пределах процесса.
    """
    manager = MemoryManager()
    provider = build_default_provider(config, home)
    if provider is not None:
        manager.set_external(provider)
        if getattr(provider, "name", "") == DEFAULT_PROVIDER:
            _notify_file_memory(provider)
    return manager
