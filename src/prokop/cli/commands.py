"""Реализация команд CLI — тонкий слой над модулями ядра.

Здесь нет логики хода, хранения, расписаний или навыков: команды собирают
зависимости из ядра (`AgentTurn`, `SessionStore`, `JobStore`/`Ticker`,
`discover_skills`, `ProviderRegistry`, `load_config`) и форматируют результат.

Зависимости вынесены в :class:`Context` полями-фабриками, чтобы тесты
подменяли их без сети, без ключей и без реального профиля.
"""

from __future__ import annotations

import asyncio
import importlib.util
import inspect
import json
import os
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass, field, replace
from datetime import timedelta
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, TextIO
from uuid import uuid4

from prokop.checkpoints.store import CheckpointError, CheckpointStore
from prokop.config import Config, ConfigError, config_path, load_config
from prokop.cron.model import Job, new_job_id, validate_job
from prokop.cron.schedule import parse_schedule
from prokop.cron.store import JobStore
from prokop.cron.ticker import Ticker, add_job
from prokop.gates.decide import GateRuntime
from prokop.gates.store import GateStore
from prokop.gateway.cache import AgentCache
from prokop.gateway.commands import handle_builtin_command
from prokop.gateway.config import (
    GatewayConfig,
    build_adapters,
    build_authorizer,
    gateway_config_from_dict,
)
from prokop.gateway.origin import current_turn_origin, origin_from_session_key
from prokop.gateway.runtime import GatewayConnectionError, GatewayRuntime
from prokop.gateway.state import LOCK_FILENAME, STATE_FILENAME, GatewayState
from prokop.gateway.vision import MediaIngest, OpenAIVisionDescriber
from prokop.graph.model import Graph
from prokop.graph.runner import (
    RUN_DENIED,
    RUN_FAILED,
    RUN_PAUSED,
    GraphResult,
    GraphRunError,
    GraphRunner,
    NodeResult,
)
from prokop.graph.state import ResumeRejected
from prokop.graph.state import load as load_graph_state
from prokop.graph.validate import format_issue, validate
from prokop.home import home_dir, profile_name
from prokop.hooks.config import HooksConfig, hooks_config_from_dict
from prokop.hooks.dispatcher import HookDispatcher
from prokop.hooks.events import SessionEndEvent
from prokop.learning.candidate import (
    CandidateError,
    candidates_today,
    collect_turn_candidate,
    list_candidates,
    promote_candidate,
)
from prokop.learning.nudge import NudgeHook
from prokop.learning.practices import import_practices
from prokop.lockfile import FileLock, LockError
from prokop.logging_setup import get_logger
from prokop.loop.turn import AgentTurn
from prokop.mcp.client import McpClient
from prokop.mcp.config import McpServerConfig, parse_servers
from prokop.mcp.runtime import tool_name
from prokop.memory.factory import (
    BUILTIN,
    available_providers,
    build_default_provider,
    build_manager,
    resolve_provider_name,
)
from prokop.memory.file_provider import FileMemoryProvider
from prokop.memory.manager import MemoryManager
from prokop.memory.provider import MemoryProvider
from prokop.memory.recall import ALL as RECALL_ALL
from prokop.memory.recall import format_recall_block, recall as recall_sessions
from prokop.memory.session_summary import update_session_summary
from prokop.memory.settings import SessionsConfig, SourcesConfig
from prokop.memory.sources import SourceMemory, SourceStore, parse_source_key
from prokop.paths import (
    GATEWAY_DIR,
    HEALTH_FILENAME,
    STATE_DIR,
    TASKS_DIR,
    TRACES_DIR,
    database_path,
    sources_database_path,
)
from prokop.providers.config import (
    ProvidersConfig,
    providers_config_from_dict,
)
from prokop.providers.factory import build_provider_transport
from prokop.providers.health import HealthState
from prokop.providers.registry import ProviderRegistry
from prokop.routing.budget import (
    BudgetExhaustedError,
    CostBudget,
    cost_ledger_path,
    read_ledger,
)
from prokop.routing.classifier import TaskRequest
from prokop.routing.config import router_config_from_dict
from prokop.routing.pricing import price_of
from prokop.routing.router import (
    Router,
    RoutingError,
    build_routing_session,
    resolve_api_key,
)
from prokop.runs import export as run_export
from prokop.runs import state as turn_state
from prokop.runs.store import RunStore
from prokop.security.audit import DEFAULT_TAIL, AuditLog
from prokop.security.policy import SCOPE_NOTICE, Decision, SecurityPolicy
from prokop.security.redact import env_secret_values, mask_text
from prokop.skills import metrics as skill_metrics
from prokop.skills.curator import Curator
from prokop.skills.discovery import SkillStore, discover_skills
from prokop.store.journal import TurnJournal
from prokop.store.search import (
    ensure_fts,
    search_journal,
    search_sessions,
    search_summaries,
)
from prokop.store.sessions import LEGACY_DB_FILENAME, SessionStore
from prokop.subagents.pump import deliver_pending, deliver_waiting
from prokop.tasks.config import tasks_config_from_dict as _tasks_config_from_dict
from prokop.tasks.model import Task as _TaskRecord
from prokop.tasks.model import validate_dependencies as _validate_task_dependencies
from prokop.subagents.runtime import SessionRuntime
from prokop.subagents.tool import DELEGATION_TOOL_NAME, bind_engine, reset_engine
from prokop.tools.registry import ToolRegistry
from prokop.tools.toolsets import build_toolbelt, restrict_registry
from prokop.timeutil import utcnow
from prokop.trace.config import TraceConfig, trace_config_from_dict
from prokop.trace.reader import export_trace, read_events
from prokop.trace.retention import apply_retention
from prokop.trace.schema import TraceValidationError, TraceVersionError
from prokop.trace.writer import TraceWriter
from prokop.transport.http_transport import ChatCompletionsTransport
from prokop.ocr import (
    DeepSeekOcrEngine,
    OcrConfig,
    guess_content_type,
    ocr_config_from_dict,
)
from prokop.ocr.config import MAX_CHARS_MAX, MAX_CHARS_MIN
from prokop.voice import (
    VoiceError,
    VoiceErrorCategory,
    VoiceIngest,
    VoiceConfig,
    build_voice_service,
    voice_config_from_dict,
)

#: Код возврата: ошибка пользователя или конфигурации.
EXIT_USAGE = 1
#: Код возврата: ошибка исполнения (модель, инфраструктура).
EXIT_RUNTIME = 2
#: Код возврата: ход встал на гейт и ждёт ответа человека.
EXIT_PAUSED = 3

#: Идентичность агента для CLI-ходов.
DEFAULT_IDENTITY = "Ты — PROKOP, универсальный помощник. Отвечай кратко и по делу."

#: Имя каталога пользовательских навыков внутри профиля.
SKILLS_DIR = "skills"

#: Команды выхода в интерактивном режиме.
_EXIT_WORDS = frozenset({"exit", "quit", ":q", ":quit"})

log = get_logger("cli.commands")


class CliError(Exception):
    """Ошибка CLI, несущая код возврата."""

    def __init__(self, message: str, code: int = EXIT_USAGE) -> None:
        super().__init__(message)
        self.code = code


@dataclass
class Result:
    """Итог команды: данные для `--json`, текст для человека и код возврата."""

    data: Any = None
    text: str = ""
    #: Код возврата процесса (0 — успех; пауза хода — ``EXIT_PAUSED``).
    code: int = 0


def default_skill_discovery(home: Path, config: Config) -> list[Any]:
    """Навыки профиля из каталога ``<профиль>/skills``."""
    return discover_skills([SkillStore(home / SKILLS_DIR, provenance="user")])


@dataclass
class Context:
    """Окружение команды: пути, потоки, переменные и фабрики ядра."""

    home: Path
    profile: str
    env: Mapping[str, str]
    stdin: TextIO
    stdout: TextIO
    stderr: TextIO
    config_loader: Callable[[Path], Config] = load_config
    registry_factory: Callable[[], ProviderRegistry] = ProviderRegistry
    session_store_factory: Callable[[Path], SessionStore] = SessionStore
    job_store_factory: Callable[[Path], JobStore] = JobStore
    ticker_factory: Callable[[JobStore, Path], Ticker] = Ticker
    skill_discovery: Callable[[Path, Config], list[Any]] = default_skill_discovery
    transport_factory: Callable[..., Any] = ChatCompletionsTransport
    turn_factory: Callable[..., Any] = AgentTurn
    #: Тарифы токенов от обвязки доступа (фабрика); ``None`` — не заданы.
    #: Без тарифов ядро не считает себестоимость (0.0), поэтому обвязка,
    #: которой нужен потолок запроса, обязана их передать.
    pricing_provider: Optional[Callable[[], Any]] = None
    #: Бюджеты хода от обвязки доступа: фабрика вызывается на каждый ход.
    budget_provider: Optional[Callable[[], Any]] = None
    #: Фабрика транспорта ребёнка-субагента (тесты/обвязка); ``None`` — штатный
    #: HTTP-транспорт из конфигурации модели.
    subagents_transport_factory: Optional[Callable[..., Any]] = None
    #: Фабрика хранилища гейтов по хранилищу сессий (тесты подменяют).
    gate_store_factory: Callable[[SessionStore], GateStore] = GateStore
    #: Фабрика журналов прогонов ``(home, SessionStore)`` (тесты подменяют).
    run_store_factory: Callable[[Path, SessionStore], RunStore] = RunStore
    #: Фабрика runtime графа ``() -> runtime`` (тесты подменяют); ``None`` —
    #: собрать по конфигурации делегирования на первом шаге графа.
    graph_runtime_factory: Optional[Callable[[], Any]] = None
    #: Фабрика рантайма гейтвея ``() -> runtime`` (тесты подменяют); ``None`` —
    #: собрать адаптеры и рантайм по секции ``gateway`` профиля.
    gateway_runtime_factory: Optional[Callable[..., Any]] = None
    #: Фабрика голосового сервиса ``(VoiceConfig, env) -> VoiceService``
    #: (тесты и обвязка подменяют); ``None`` — штатная сборка из конфигурации.
    voice_service_factory: Optional[Callable[..., Any]] = None
    #: Фабрика OCR-движка ``(OcrConfig, env) -> engine`` (тесты подменяют);
    #: ``None`` — штатный ``DeepSeekOcrEngine`` по секции ``ocr``.
    ocr_engine_factory: Optional[Callable[..., Any]] = None
    #: Фабрика исполнителя Task Engine ``(ctx, provider=None, model=None) ->
    #: TaskRunner`` (тесты подменяют); ``None`` — штатный ``CliTaskRunner``
    #: (ход через существующий ``_turn_async``/``run_turn_resume``).
    task_runner_factory: Optional[Callable[..., Any]] = None


def make_context(
    *,
    env: Optional[Mapping[str, str]] = None,
    stdin: Optional[TextIO] = None,
    stdout: Optional[TextIO] = None,
    stderr: Optional[TextIO] = None,
) -> Context:
    """Собрать контекст по умолчанию (реальные пути ядра и потоки процесса)."""
    return Context(
        home=home_dir(),
        profile=profile_name(),
        env=os.environ if env is None else env,
        stdin=stdin if stdin is not None else sys.stdin,
        stdout=stdout if stdout is not None else sys.stdout,
        stderr=stderr if stderr is not None else sys.stderr,
    )


# --- модель и ключ -------------------------------------------------------


def _key_vars(config: Config, profile: Any) -> list[str]:
    """Переменные окружения, в которых может лежать ключ (в порядке поиска)."""
    candidates = [config.model.api_key_env, *profile.env_vars]
    out: list[str] = []
    for name in candidates:
        if name and name not in out:
            out.append(name)
    return out


def resolve_credentials(
    ctx: Context,
    *,
    provider: Optional[str] = None,
    model: Optional[str] = None,
) -> tuple[Any, str, str]:
    """Определить профиль провайдера, ключ и имя модели.

    Бросает :class:`CliError` с кодом ``1``, если провайдер не найден, режим
    API не поддержан, ключ отсутствует или модель не задана.
    """
    config = ctx.config_loader(ctx.home)
    registry = ctx.registry_factory()
    registry.discover()

    name = provider or config.model.provider or "deepseek"
    profile = registry.get(name)
    if profile is None:
        known = ", ".join(registry.names()) or "—"
        raise CliError(f"провайдер {name!r} не найден в реестре. Доступны: {known}")
    if profile.api_mode != "chat_completions":
        raise CliError(
            f"режим API {profile.api_mode!r} пока не поддержан транспортом; "
            "доступен chat_completions"
        )

    key_vars = _key_vars(config, profile)
    api_key = ""
    for var in key_vars:
        value = ctx.env.get(var)
        if value:
            api_key = value
            break
    if not api_key:
        where = " или ".join(key_vars) if key_vars else "переменную окружения с ключом"
        raise CliError(f"нет ключа модели: задайте {where}")

    model_name = model or config.model.model or (
        profile.fallback_models[0] if profile.fallback_models else None
    )
    if not model_name:
        raise CliError(
            "модель не задана: укажите --model или ключ model.model в конфигурации профиля"
        )
    return profile, api_key, model_name


def _cli_providers_config(config: Config) -> Optional[ProvidersConfig]:
    """Разобрать секцию ``providers``; пустая/отсутствующая — ``None`` (0.13.0)."""
    section = getattr(config, "providers", None)
    if isinstance(section, ProvidersConfig):
        return section
    if isinstance(section, dict) and section:
        return providers_config_from_dict(section)
    return None


def _cli_health_path(ctx: Context) -> Path:
    """Путь ``state/health.json`` профиля контекста (без создания каталогов)."""
    return Path(ctx.home) / STATE_DIR / HEALTH_FILENAME


def _new_cli_health_state(ctx: Context, config: Config) -> Optional[HealthState]:
    """Общее на процесс состояние здоровья, только если секция ``providers`` задана."""
    if _cli_providers_config(config) is None:
        return None
    return HealthState(path=_cli_health_path(ctx))


def _build_cli_resilient_transport(
    ctx: Context,
    config: Config,
    profile: Any,
    api_key: str,
    model_name: str,
    *,
    registry: Optional[Any] = None,
    pconfig: Optional[ProvidersConfig] = None,
    chain: bool = True,
    health: Optional[Any] = None,
    health_path: Optional[Path] = None,
) -> Any:
    """Собрать ``ResilientTransport`` для CLI-хода; без секции ``providers`` — ``None``."""
    cfg = pconfig if pconfig is not None else _cli_providers_config(config)
    if cfg is None:
        return None
    if registry is None:
        registry = ctx.registry_factory()
        registry.discover()
    return build_provider_transport(
        profile,
        model=model_name,
        api_key=api_key,
        env=ctx.env,
        providers_config=cfg,
        registry=registry,
        transport_factory=ctx.transport_factory,
        timeout=180.0,
        chain=None if chain else [],
        health=health,
        health_path=None if health is not None else (health_path or _cli_health_path(ctx)),
    )


def _router_transport_factory(
    ctx: Context,
    pconfig: ProvidersConfig,
    *,
    health: Optional[Any] = None,
) -> Any:
    """Фабрика кандидатов роутера: оборачивает транспорт в ``ResilientTransport``.

    Цепочка ``providers.fallback`` не используется (``chain=[]``): при
    включённом роутере переключением владеет ``RoutedTransport``. Исходный
    ``ctx.transport_factory`` не подменяется. Фабрика помечается
    ``handles_retries=True``: роутер владеет повторами кандидатов, и цикл хода
    не оборачивает вызов в старую тройку попыток.
    """
    base_factory = ctx.transport_factory

    def factory(profile: Any, api_key: Optional[str] = None, timeout: Any = None, **kwargs: Any) -> Any:
        return build_provider_transport(
            profile,
            api_key=api_key,
            env=ctx.env,
            providers_config=pconfig,
            transport_factory=base_factory,
            timeout=180.0 if timeout is None else timeout,
            chain=[],
            health=health,
            health_path=None if health is not None else _cli_health_path(ctx),
        )

    factory.handles_retries = True  # type: ignore[attr-defined]
    return factory


def _trace_secrets_from_env(env: Mapping[str, Any]) -> list[str]:
    values: list[str] = []
    for name, value in (env or {}).items():
        if not value:
            continue
        upper = str(name).upper()
        if upper.endswith(("KEY", "TOKEN", "SECRET", "PASSWORD")):
            values.append(str(value))
    return values


def _configured_secret_names(config: Config, registry: Optional[Any] = None) -> list[str]:
    """Имена переменных-секретов из явной конфигурации (без эвристики имени)."""
    names: list[str] = []

    def _add(raw: Any) -> None:
        text = str(raw or "").strip()
        if text.lower().startswith("env:"):
            text = text[4:].strip()
        if text and text not in names:
            names.append(text)

    try:
        pconfig = _cli_providers_config(config)
    except Exception:  # noqa: BLE001 — битая секция не мешает собрать имена
        pconfig = None
    if pconfig is not None:
        for settings in pconfig.providers.values():
            for item in settings.keys:
                _add(item)
            for item in settings.env_vars:
                _add(item)
    raw_section = getattr(config, "providers", None)
    if isinstance(raw_section, dict):
        for value in raw_section.values():
            if not isinstance(value, dict):
                continue
            for field in ("keys", "env_vars"):
                items = value.get(field)
                if isinstance(items, (list, tuple)):
                    for item in items:
                        _add(item)
    try:
        model_section = getattr(config, "model", None)
        _add(getattr(model_section, "api_key_env", None))
    except Exception:  # noqa: BLE001
        pass
    if registry is not None:
        try:
            for profile in registry.list():
                for item in getattr(profile, "env_vars", None) or ():
                    _add(item)
        except Exception:  # noqa: BLE001 — реестр только обогащает список
            pass
    return names


def _trace_registry_for_secrets(ctx: Context, config: Config) -> Optional[Any]:
    """Реестр для имён env-секретов: кеш на контексте/конфиге, discover один раз."""
    cached = getattr(ctx, "_trace_registry_cache", None)
    if isinstance(cached, tuple) and len(cached) == 2 and cached[0] is config:
        return cached[1]
    registry: Optional[Any] = None
    try:
        registry = ctx.registry_factory()
        if hasattr(registry, "discover"):
            registry.discover()
    except Exception:  # noqa: BLE001 — редакция не зависит от реестра
        registry = None
    try:
        setattr(ctx, "_trace_registry_cache", (config, registry))
    except Exception:  # noqa: BLE001 — кеш не обязателен
        pass
    return registry


def _trace_secrets(
    ctx: Context,
    config: Config,
    registry: Optional[Any] = None,
    *,
    discover: bool = False,
) -> list[str]:
    """Значения секретов для редакции: явно настроенные имена + эвристика env.

    На горячем пути (``discover=False`` по умолчанию) реестр провайдеров не
    создаётся и ``discover()`` не вызывается: используются имена из конфигурации
    профиля и эвристика env. ``discover=True`` — только холодный путь создания
    писателя трассы; реестр кешируется на контексте по объекту конфигурации.
    """
    if registry is None and discover:
        registry = _trace_registry_for_secrets(ctx, config)
    names = _configured_secret_names(config, registry)
    values = env_secret_values(ctx.env, names=names)
    for value in _trace_secrets_from_env(ctx.env):
        if value not in values:
            values.append(value)
    return sorted(set(values), key=len, reverse=True)


def _hooks_have_observers(hooks: Any) -> bool:
    """Есть ли у hooks зарегистрированные наблюдатели (дешёвая проверка)."""
    if hooks is None:
        return False
    registry = getattr(hooks, "registry", None)
    if registry is not None and callable(getattr(registry, "has_hooks", None)):
        try:
            return bool(registry.has_hooks())
        except Exception:  # noqa: BLE001
            return False
    # Нестандартный приёмник (например, тестовый Recorder) — считаем, что может
    # читать response, и редакцию текста делаем без discover.
    return True


def _prepare_trace_writer(
    ctx: Context,
    config: Config,
    *,
    session_id: Optional[str] = None,
    turn_id: Optional[str] = None,
    registry: Optional[Any] = None,
) -> tuple[Optional[TraceWriter], TraceConfig, Optional[str]]:
    """Создать opt-in писатель трассы и применить ретеншн (best-effort)."""
    trace_cfg = trace_config_from_dict(getattr(config, "trace", None))
    if not trace_cfg.enabled:
        return None, trace_cfg, turn_id
    if turn_id is None:
        turn_id = uuid4().hex
    traces_dir = Path(ctx.home) / TRACES_DIR
    secrets = _trace_secrets(ctx, config, registry, discover=True)
    if session_id:
        writer = TraceWriter(
            traces_dir,
            session_id,
            turn_id=turn_id,
            config=trace_cfg,
            secrets=secrets,
        )
    else:
        writer = TraceWriter(
            traces_dir,
            turn_id=turn_id,
            config=trace_cfg,
            secrets=secrets,
        )
    try:
        writer._prokop_secrets = list(secrets)  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        pass
    try:
        apply_retention(traces_dir, trace_cfg, active_path=writer.path)
    except Exception as exc:  # noqa: BLE001 — ретеншн не роняет CLI
        log.warning("Ретеншн трасс не выполнен: %s", exc)
    return writer, trace_cfg, turn_id


#: Публичный псевдоним единой фабрики трассы для TUI/источников ходов.
prepare_trace_writer = _prepare_trace_writer


def _cli_hooks(config: Config) -> tuple[HookDispatcher, HooksConfig]:
    hooks_cfg = hooks_config_from_dict(getattr(config, "hooks", None))
    return HookDispatcher(hooks_cfg), hooks_cfg


def _finish_cli_hooks(
    dispatcher: HookDispatcher,
    hooks_cfg: HooksConfig,
    *,
    session_id: Optional[str],
    reason: str,
    turns: int = 1,
) -> None:
    """Опубликовать on_session_end и слить очередь hooks (best-effort)."""
    try:
        dispatcher.emit(
            SessionEndEvent(
                session_id=session_id or "",
                reason=reason,
                turns=turns,
                source="cli",
            )
        )
        dispatcher.drain(hooks_cfg.drain_timeout_s)
    except Exception as exc:  # noqa: BLE001 — hooks не роняют CLI
        log.warning("hooks: завершение CLI-сеанса не доставлено: %s", exc)
    finally:
        try:
            dispatcher.close()
        except Exception:  # noqa: BLE001
            pass


def _transport_resilience_counters(transport: Any) -> tuple[int, int]:
    """Суммарные retries/provider_switches вложенных устойчивых транспортов."""
    if transport is None:
        return 0, 0
    retries = int(getattr(transport, "retries", 0) or 0)
    switches = int(getattr(transport, "provider_switches", 0) or 0)
    nested = getattr(transport, "_transports", None)
    if isinstance(nested, dict):
        for inner in nested.values():
            inner_retries, inner_switches = _transport_resilience_counters(inner)
            retries += inner_retries
            switches += inner_switches
    inner_transport = getattr(transport, "_inner", None)
    if inner_transport is not None and not isinstance(nested, dict):
        inner_retries, inner_switches = _transport_resilience_counters(inner_transport)
        retries = max(retries, inner_retries)
        switches = max(switches, inner_switches)
    return retries, switches


def _attach_transport_counters(result: Any, transport: Any) -> None:
    """Дописать в результат CLI-хода счётчики вложенных ResilientTransport."""
    if transport is None or result is None:
        return
    try:
        retries, switches = _transport_resilience_counters(transport)
        if not int(getattr(result, "retries", 0) or 0) and retries:
            setattr(result, "retries", retries)
        if not int(getattr(result, "provider_switches", 0) or 0) and switches:
            setattr(result, "provider_switches", switches)
    except Exception:  # noqa: BLE001 — счётчики не отменяют ход
        pass


def _usage_payload(
    result: Any,
    *,
    trace_fallback: Optional[str] = None,
    transport: Any = None,
) -> dict[str, Any]:
    """Аддитивный блок ``usage`` хода (старые поля + retries/switches/trace_path)."""
    trace_path = getattr(result, "trace_path", None)
    if trace_path is None:
        trace_path = trace_fallback
    retries = int(getattr(result, "retries", 0) or 0)
    switches = int(getattr(result, "provider_switches", 0) or 0)
    if transport is not None and (retries == 0 or switches == 0):
        nested_retries, nested_switches = _transport_resilience_counters(transport)
        if retries == 0:
            retries = nested_retries
        if switches == 0:
            switches = nested_switches
    return {
        "iterations": getattr(result, "api_calls", 0),
        "tokens_in": getattr(result, "tokens_in", 0),
        "tokens_out": getattr(result, "tokens_out", 0),
        "tool_calls": getattr(result, "tool_calls", 0),
        "wall_s": getattr(result, "wall_s", 0.0),
        "retries": retries,
        "provider_switches": switches,
        "trace_path": trace_path,
    }


@dataclass
class TurnTarget:
    """Цель хода: профиль/ключ/модель и (при роутере) транспорт и маршрут."""

    profile: Any
    #: Ключ модели не попадает в repr (секрет).
    api_key: str = field(repr=False)
    model_name: str
    #: Готовый транспорт хода (``RoutedTransport`` при включённом роутере).
    transport: Any = None
    #: Краткое решение роутера для ``--json``: task_kind/model/provider/reason.
    route_info: Optional[dict[str, Any]] = None
    #: Сессия модельного роутера (``None`` — роутер выключен или явный выбор).
    routing: Any = None


def _turn_request(config: Config, text: str) -> TaskRequest:
    """Запрос хода для роутера: ``has_tools`` — есть ли инструменты у хода."""
    has_tools = False
    try:
        _, schemas = build_turn_tools(config)
        has_tools = bool(schemas)
    except ConfigError:
        raise
    except Exception as exc:  # noqa: BLE001 — классификация не отменяет ход
        log.warning("Инструменты хода не собраны для классификации: %s", exc)
    return TaskRequest(text=text, has_tools=has_tools)


def _route_info(decision: Any) -> dict[str, Any]:
    """Верхний блок ``route`` для ``turn --json`` из решения роутера."""
    return {
        "task_kind": decision.task_kind,
        "model": decision.model,
        "provider": decision.provider,
        "reason": decision.reason,
    }


def _target_from_routing(routing: Any, request: TaskRequest) -> TurnTarget:
    """Собрать цель хода по решению сессии роутера (транспорт — свежий)."""
    try:
        decision = routing.decide(request)
    except RoutingError as exc:
        raise CliError(str(exc), EXIT_USAGE) from exc
    except BudgetExhaustedError as exc:
        raise CliError(str(exc), EXIT_RUNTIME) from exc
    getter = getattr(getattr(routing, "registry", None), "get", None)
    profile = getter(decision.provider) if getter is not None else None
    if profile is None:
        raise CliError(
            f"провайдер {decision.provider!r} не найден в реестре", EXIT_USAGE
        )
    api_key = resolve_api_key(
        profile, getattr(routing, "env", None), getattr(routing, "api_key_env", None)
    ) or ""
    return TurnTarget(
        profile=profile,
        api_key=api_key,
        model_name=decision.model,
        transport=routing.build_transport(decision),
        route_info=_route_info(decision),
        routing=routing,
    )


def _fresh_transport_for_target(
    ctx: Context,
    config: Config,
    target: Optional[TurnTarget],
    *,
    health: Optional[Any] = None,
) -> Any:
    """Транспорт на один ход для не-роутерной цели.

    При заданной секции ``providers`` каждый ход получает свежий
    ``ResilientTransport`` (свой индекс провайдера, счётчики и ключи пула) —
    общий экземпляр между ходами/сессиями не переиспользуется. Для роутера
    ``RoutedTransport`` уже создаётся свежим в :func:`_target_from_routing`.
    """
    if target is None:
        return None
    if getattr(target, "routing", None) is not None:
        return target.transport
    pconfig = _cli_providers_config(config)
    if pconfig is not None:
        return _build_cli_resilient_transport(
            ctx,
            config,
            target.profile,
            target.api_key,
            target.model_name,
            pconfig=pconfig,
            health=health,
        )
    return target.transport


def resolve_turn_target(
    ctx: Context,
    config: Config,
    *,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    request: Optional[TaskRequest] = None,
    health: Optional[Any] = None,
) -> TurnTarget:
    """Определить модель, ключ и транспорт хода.

    Явные ``--provider/--model`` и выключенный роутер идут прежним путём
    (:func:`resolve_credentials`). При включённом роутере решение принимает
    ``Router.decide``, транспорт — ``RoutedTransport``, бюджет — сессия.
    """
    pconfig = _cli_providers_config(config)
    if provider or model:
        profile, api_key, model_name = resolve_credentials(
            ctx, provider=provider, model=model
        )
        transport = (
            _build_cli_resilient_transport(
                ctx,
                config,
                profile,
                api_key,
                model_name,
                pconfig=pconfig,
                health=health,
            )
            if pconfig is not None
            else None
        )
        return TurnTarget(
            profile=profile,
            api_key=api_key,
            model_name=model_name,
            transport=transport,
        )

    registry = ctx.registry_factory()
    registry.discover()
    routing_factory = (
        _router_transport_factory(ctx, pconfig, health=health)
        if pconfig is not None
        else ctx.transport_factory
    )
    routing = build_routing_session(
        config,
        registry,
        ctx.env,
        ctx.home,
        transport_factory=routing_factory,
        config_tz=getattr(config, "timezone", None),
    )
    if routing is None:
        profile, api_key, model_name = resolve_credentials(ctx)
        transport = (
            _build_cli_resilient_transport(
                ctx,
                config,
                profile,
                api_key,
                model_name,
                registry=registry,
                pconfig=pconfig,
                health=health,
            )
            if pconfig is not None
            else None
        )
        return TurnTarget(
            profile=profile,
            api_key=api_key,
            model_name=model_name,
            transport=transport,
        )

    req = request if request is not None else TaskRequest(text="")
    return _target_from_routing(routing, req)


def build_turn_memory(ctx: Context, config: Config) -> Optional[MemoryManager]:
    """Менеджер памяти хода; сбой сборки — предупреждение и ``None``."""
    try:
        return build_manager(config, ctx.home)
    except Exception as exc:  # noqa: BLE001 — память не должна отменять ход
        log.warning("Память не собрана; ход без памяти: %s", exc)
        return None


def _memory_sessions(config: Any) -> SessionsConfig:
    """Секция ``memory.sessions`` конфигурации (по умолчанию выключена)."""
    section = getattr(getattr(config, "memory", None), "sessions", None)
    return section if isinstance(section, SessionsConfig) else SessionsConfig()


def _memory_sources(config: Any) -> SourcesConfig:
    """Секция ``memory.sources`` конфигурации (по умолчанию выключена)."""
    section = getattr(getattr(config, "memory", None), "sources", None)
    return section if isinstance(section, SourcesConfig) else SourcesConfig()


def _local_channel(source: str) -> str:
    """Канал локального источника журнала: ``cli`` или ``local``."""
    if source in ("cli", "task", "graph", "subagent"):
        return "cli"
    return "local"


def _turn_memory_context(source: str, origin: Any) -> tuple[Optional[str], dict[str, Any]]:
    """Платформа и ``agent_context`` для инициализации памяти хода.

    В гейтвее контекст берётся из ``TurnOrigin`` (``source_key``/``chat_type``/
    ``chat_id``), вне гейтвея — локальный (``channel=cli/local``,
    ``chat_type=local``).
    """
    if origin is not None and getattr(origin, "source_key", None):
        return getattr(origin, "platform", None), {
            "source_key": origin.source_key,
            "chat_type": getattr(origin, "chat_type", None),
            "chat_id": getattr(origin, "chat_id", None),
        }
    return None, {
        "channel": _local_channel(source),
        "chat_type": "local",
    }


def _close_store(store: Any) -> None:
    """Закрыть хранилище, не роняя команду."""
    close_fn = getattr(store, "close", None) if store is not None else None
    if close_fn is not None:
        try:
            close_fn()
        except Exception:  # noqa: BLE001 — закрытие не роняет команду
            pass


def _ensure_journal_session(
    ctx: Context, session_id: str, *, source: str, model: Optional[str]
) -> None:
    """Идемпотентно создать сессию журнала до хода (best-effort)."""
    store: Optional[SessionStore] = None
    try:
        store = ctx.session_store_factory(ctx.home)
        store.ensure_session(session_id, source=source, model=model)
    except Exception as exc:  # noqa: BLE001 — журнал не роняет ход
        log.warning("Сессия журнала не создана (%s)", type(exc).__name__)
    finally:
        _close_store(store)


def _update_summary_best_effort(
    ctx: Context, session_id: str, sessions_cfg: SessionsConfig
) -> None:
    """Пересобрать саммари сессии (best-effort, ошибка — WARNING без текста)."""
    store: Optional[SessionStore] = None
    try:
        store = ctx.session_store_factory(ctx.home)
        update_session_summary(store, session_id, sessions_config=sessions_cfg)
    except Exception as exc:  # noqa: BLE001 — саммари не роняет ход
        log.warning("Саммари сессии не обновлено (%s)", type(exc).__name__)
    finally:
        _close_store(store)


def _record_turn_journal(
    ctx: Context,
    sessions_cfg: SessionsConfig,
    *,
    session_id: str,
    prompt: str,
    result: Any,
    history: Any = None,
    resume: bool = False,
    origin: Any = None,
    source: str = "cli",
    model: Optional[str] = None,
) -> None:
    """Записать ход в журнал ``state.db`` (best-effort, не роняет ход).

    Единственная точка записи сообщений хода: CLI turn/chat/TUI/task/gateway.
    При ошибке фабрики/записи — WARNING без текста сообщения.
    """
    store: Optional[SessionStore] = None
    try:
        store = ctx.session_store_factory(ctx.home)
        gateway_origin = origin is not None and (
            getattr(origin, "source", None) == "gateway"
            or getattr(origin, "platform", None) is not None
        )
        updater = None
        if sessions_cfg.summaries:
            def updater(sid: str) -> None:  # noqa: E306
                update_session_summary(store, sid, sessions_config=sessions_cfg)
        journal = TurnJournal(
            store, config=sessions_cfg, summary_updater=updater
        )
        kwargs: dict[str, Any] = {
            "prompt": prompt,
            "result": result,
            "history": history,
            "resume": resume,
            "origin": origin,
            "source": "gateway" if gateway_origin else source,
            "model": model,
        }
        if not gateway_origin:
            kwargs["chat_type"] = "local"
        journal.record_turn(session_id, **kwargs)
    except Exception as exc:  # noqa: BLE001 — журнал не роняет ход
        log.warning("Журнал хода недоступен (%s)", type(exc).__name__)
    finally:
        _close_store(store)


def build_turn_tools(config: Config) -> tuple[Optional[ToolRegistry], list[dict[str, Any]]]:
    """Реестр и схемы инструментов хода; сбой сборки — предупреждение и пусто.

    Ошибка конфигурации (:class:`ConfigError`) MUST пробрасываться: кривая
    секция (например ``web``) — ошибка пользователя (код CLI 1), а не тихий
    пустой тулбелт.
    """
    try:
        return build_toolbelt(config)
    except ConfigError:
        raise
    except Exception as exc:  # noqa: BLE001 — инструменты не должны отменять ход
        log.warning("Инструменты не собраны; ход без инструментов: %s", exc)
        return None, []


def _subagents_enabled(config: Config) -> bool:
    """Включено ли делегирование в профиле (по умолчанию выключено)."""
    section = getattr(config, "subagents", None)
    return bool(section is not None and getattr(section, "enabled", False))


def build_session_runtime(
    ctx: Context,
    config: Config,
    profile: Any,
    api_key: str,
    model_name: str,
    *,
    cost_per_1k_in: float = 0.0,
    cost_per_1k_out: float = 0.0,
    routing: Any = None,
    trace_writer: Optional[Any] = None,
    trace_factory: Optional[Any] = None,
    hooks: Optional[Any] = None,
    parent_turn_id: Optional[str] = None,
    health: Optional[Any] = None,
    health_path: Optional[Any] = None,
) -> Optional[SessionRuntime]:
    """Сессионный runtime делегирования; ``None`` — делегирование выключено."""
    if not _subagents_enabled(config):
        return None
    return SessionRuntime(
        config,
        profile=profile,
        api_key=api_key,
        parent_model=model_name,
        cost_per_1k_in=cost_per_1k_in,
        cost_per_1k_out=cost_per_1k_out,
        transport_factory=ctx.subagents_transport_factory,
        routing=routing,
        trace_writer=trace_writer,
        trace_factory=trace_factory,
        hooks=hooks,
        parent_turn_id=parent_turn_id,
        health=health,
        health_path=health_path,
    )


def _delegation_last(schemas: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Поставить схему ``delegate`` в конец списка (порядок стабилен)."""
    rest: list[dict[str, Any]] = []
    delegation: list[dict[str, Any]] = []
    for schema in schemas:
        function = schema.get("function") if isinstance(schema, dict) else None
        name = (function or {}).get("name") if isinstance(function, dict) else None
        if name == DELEGATION_TOOL_NAME:
            delegation.append(schema)
        else:
            rest.append(schema)
    return [*rest, *delegation]


def _bind_skills_root(home: Path) -> Any:
    """Привязать корень навыков к контексту хода (fallback в инструменте — home_dir)."""
    try:
        from prokop.skills.tools import set_skills_root

        return set_skills_root(Path(home) / SKILLS_DIR)
    except Exception as exc:  # noqa: BLE001 — привязка не отменяет ход
        log.warning("Корень навыков не привязан к ходу: %s", exc)
        return None


def _unbind_skills_root(token: Any) -> None:
    """Вернуть корень навыков к прежнему значению."""
    if token is None:
        return
    try:
        from prokop.skills.tools import reset_skills_root

        reset_skills_root(token)
    except Exception:  # noqa: BLE001 — сброс не роняет команду
        pass


def build_learning_hook(config: Config) -> Optional[NudgeHook]:
    """Хук learning loop из конфигурации; ``None`` — learning выключен."""
    learning = getattr(config, "learning", None)
    if learning is None or not learning.enabled:
        return None
    return NudgeHook(
        max_candidates_per_day=learning.max_candidates_per_day,
        practices_dir=learning.practices_dir,
    )


def collect_learning_candidates(
    ctx: Context, config: Config, result: Any
) -> Optional[dict[str, Any]]:
    """Собрать кандидата в навык по сообщениям завершённого хода.

    Сбор идёт после ``turn.run`` и никогда не отменяет ход: ошибка learning
    loop — предупреждение в лог. Публикации здесь нет: только файл кандидата.
    """
    learning = getattr(config, "learning", None)
    if learning is None or not learning.enabled:
        return None
    if getattr(result, "failed", False):
        # Провальный ход не тратит суточный лимит кандидатов.
        return None
    messages = getattr(result, "messages", None) or []
    if not messages:
        return None
    try:
        return collect_turn_candidate(
            ctx.home,
            messages,
            max_per_day=learning.max_candidates_per_day,
            api_calls=getattr(result, "api_calls", None),
        )
    except Exception as exc:  # noqa: BLE001 — learning не отменяет ход
        log.warning("learning loop: кандидат не собран: %s", exc)
        return None


def _emit_journal_event(journal: Any, event_type: str, **fields: Any) -> None:
    """Записать событие журнала прогона; сбой журнала не роняет ход."""
    if journal is None:
        return
    try:
        if callable(journal):
            journal(event_type, **fields)
        else:
            journal.append(event_type, **fields)
    except Exception as exc:  # noqa: BLE001 — журнал не отменяет ход
        log.warning("Журнал хода недоступен (%s): %s", event_type, exc)


async def run_turn_once(
    ctx: Context,
    profile: Any,
    api_key: str,
    model_name: str,
    prompt: str,
    *,
    history: Optional[list[Any]] = None,
    callbacks: Any = None,
    budgets: Any = None,
    pricing: Any = None,
    runtime: Optional[SessionRuntime] = None,
    gate: Any = None,
    journal: Any = None,
    turn_id: Optional[str] = None,
    session_id: Optional[str] = None,
    resume: Optional[dict[str, Any]] = None,
    transport: Any = None,
    route_info: Optional[dict[str, Any]] = None,
    routing: Any = None,
    trace_writer: Optional[Any] = None,
    hooks: Optional[Any] = None,
    source: str = "cli",
    parent_turn_id: Optional[str] = None,
    depth: int = 0,
    health: Optional[Any] = None,
    origin: Any = None,
) -> Any:
    """Один ход через транспорт ядра с памятью и инструментами профиля.

    ``budgets`` (``Budgets``) и ``pricing`` (объект с ``input_per_1k``/
    ``output_per_1k``) приходят из обвязки доступа. Ядро само тарифов не
    знает: без ``pricing`` себестоимость хода считается нулевой.

    ``runtime`` (``SessionRuntime``) — живой контур делегирования сессии.
    Если он не передан, а ``subagents.enabled`` включён, runtime создаётся на
    этот ход и возвращается через ``result.session_runtime``; движок
    привязывается к контексту только на время ``turn.run``.
    """
    config = ctx.config_loader(ctx.home)
    pconfig = _cli_providers_config(config)
    turn_id = turn_id or uuid4().hex
    sessions_cfg = _memory_sessions(config)
    sessions_enabled = bool(sessions_cfg.enabled)
    sources_enabled = bool(_memory_sources(config).enabled)
    turn_origin = origin if origin is not None else current_turn_origin()
    if (
        turn_origin is None
        and str(source or "").strip().lower() == "gateway"
        and session_id
    ):
        turn_origin = origin_from_session_key(session_id)
    if sessions_enabled and session_id is None:
        session_id = f"turn-{uuid4().hex[:12]}"

    # Корень навыков привязывается ДО сборки наборов: от него зависят
    # обработчики навыков (чтение/запись профиля хода), а не включение
    # инструментов в схемы.
    skills_token = _bind_skills_root(ctx.home)
    manager: Optional[MemoryManager] = None
    try:
        manager = build_turn_memory(ctx, config)
        registry, schemas = build_turn_tools(config)
        if registry is not None:
            # Исполнение ограничено разрешёнными наборами: схемы фильтруют только
            # то, что видит модель, а вызов инструмента — отдельная граница.
            registry = restrict_registry(registry, schemas)

        if manager is not None:
            try:
                if sessions_enabled or sources_enabled:
                    platform, agent_context = _turn_memory_context(
                        source, turn_origin
                    )
                    await manager.init(
                        session_id=session_id or f"turn-{uuid4().hex[:12]}",
                        home=str(ctx.home),
                        platform=platform,
                        agent_context=agent_context,
                    )
                else:
                    await manager.init(session_id=f"turn-{uuid4().hex[:12]}")
            except Exception as exc:  # noqa: BLE001 — инициализация не отменяет ход
                log.warning("Память не инициализирована: %s", exc)
            try:
                schemas = [*schemas, *manager.tool_schemas()]
            except Exception as exc:  # noqa: BLE001 — сбой схем не отменяет ход
                log.warning("Схемы инструментов памяти недоступны: %s", exc)

        if transport is None:
            if pconfig is not None:
                transport = _build_cli_resilient_transport(
                    ctx,
                    config,
                    profile,
                    api_key,
                    model_name,
                    pconfig=pconfig,
                    health=health,
                )
            if transport is None:
                transport = ctx.transport_factory(
                    profile, api_key=api_key, timeout=180.0
                )
        if route_info is not None:
            _emit_journal_event(journal, "model.route", **dict(route_info))
        # Обвязка доступа передаёт тарифы и бюджеты фабриками контекста:
        # явные аргументы важнее, фабрики — следующий слой.
        if pricing is None and ctx.pricing_provider is not None:
            try:
                pricing = ctx.pricing_provider()
            except Exception as exc:  # noqa: BLE001 — без тарифов ход идёт
                log.warning("Тарифы от обвязки доступа недоступны: %s", exc)
        if budgets is None and ctx.budget_provider is not None:
            try:
                budgets = ctx.budget_provider()
            except Exception as exc:  # noqa: BLE001 — без бюджета ход идёт
                log.warning("Бюджет хода от обвязки доступа недоступен: %s", exc)
        # Тарифы задаёт обвязка доступа; без них ядро не считает деньги.
        if pricing is not None:
            cost_per_1k_in = float(pricing.input_per_1k)
            cost_per_1k_out = float(pricing.output_per_1k)
        else:
            cost_per_1k_in = cost_per_1k_out = 0.0
        # Runtime делегирования: сессионный (передан) или на один ход.
        runtime_parent_turn_id = parent_turn_id or turn_id
        if runtime is None:
            runtime = build_session_runtime(
                ctx,
                config,
                profile,
                api_key,
                model_name,
                cost_per_1k_in=cost_per_1k_in,
                cost_per_1k_out=cost_per_1k_out,
                routing=routing,
                trace_writer=trace_writer,
                hooks=hooks,
                parent_turn_id=runtime_parent_turn_id,
                health=health,
                health_path=_cli_health_path(ctx) if pconfig is not None else None,
            )
        else:
            runtime.update_credentials(
                profile=profile, api_key=api_key, parent_model=model_name
            )
            runtime.cost_per_1k_in = cost_per_1k_in
            runtime.cost_per_1k_out = cost_per_1k_out
            if trace_writer is not None:
                runtime.trace_writer = trace_writer
            if hooks is not None:
                runtime.hooks = hooks
            runtime.parent_turn_id = runtime_parent_turn_id
        if runtime is not None:
            # Схема делегирования — последней: порядок стабилен для кэша.
            schemas = _delegation_last(schemas)
            runtime.set_parent_context(schemas, registry, memory=manager)
        turn_kwargs: dict[str, Any] = {
            "transport": transport,
            "model": model_name,
            "provider": profile.name,
            "identity": DEFAULT_IDENTITY,
            "history": history,
            "callbacks": callbacks,
            "memory": manager,
            "tool_registry": registry,
            "tool_schemas": schemas,
            "cost_per_1k_in": cost_per_1k_in,
            "cost_per_1k_out": cost_per_1k_out,
        }
        if gate is not None:
            turn_kwargs["gate"] = gate
            turn_kwargs["journal"] = journal
        if turn_id is not None and (
            gate is not None or trace_writer is not None or runtime is not None
        ):
            turn_kwargs["turn_id"] = turn_id
        if session_id is not None:
            turn_kwargs["session_id"] = session_id
        if trace_writer is not None:
            turn_kwargs["trace_writer"] = trace_writer
        if hooks is not None:
            turn_kwargs["hooks"] = hooks
            if _hooks_have_observers(hooks):
                try:
                    cached_secrets = getattr(trace_writer, "_prokop_secrets", None)
                    if cached_secrets is not None:
                        turn_kwargs["secrets"] = list(cached_secrets)
                    else:
                        turn_kwargs["secrets"] = _trace_secrets(ctx, config)
                except Exception:  # noqa: BLE001 — редакция hooks не отменяет ход
                    pass
        if source and source != "cli":
            turn_kwargs["source"] = source
        if parent_turn_id is not None:
            turn_kwargs["parent_turn_id"] = parent_turn_id
        if depth:
            turn_kwargs["depth"] = depth
        learning_hook = build_learning_hook(config)
        if learning_hook is not None:
            turn_kwargs["learning"] = learning_hook
        if budgets is not None:
            turn_kwargs["budgets"] = budgets
        model_reasoning_effort = getattr(config.model, "reasoning_effort", None)
        if model_reasoning_effort is not None:
            turn_kwargs["reasoning_effort"] = model_reasoning_effort
        turn = ctx.turn_factory(**turn_kwargs)
        token = bind_engine(runtime.engine) if runtime is not None else None
        try:
            if resume is not None:
                result = await turn.resume(
                    approved=bool(resume.get("approved", True)),
                    note=str(resume.get("note") or ""),
                    gates=resume.get("gates"),
                )
            else:
                result = await turn.run(prompt)
        finally:
            reset_engine(token)
        _attach_transport_counters(result, transport)
        if runtime is not None:
            # Самодостаточный снимок для вызывающего и отчёта `--json`.
            try:
                result.session_runtime = runtime
                result.subagents_usage = runtime.snapshot()
            except AttributeError:  # результат-заглушка без __dict__
                pass
        if route_info is not None:
            try:
                result.route_info = dict(route_info)
            except AttributeError:
                pass
            snapshot_fn = getattr(transport, "usage_snapshot", None)
            if callable(snapshot_fn):
                try:
                    snapshot = snapshot_fn()
                except Exception:  # noqa: BLE001 — снимок не отменяет ход
                    snapshot = None
                for fallback in (snapshot or {}).get("fallbacks") or []:
                    _emit_journal_event(
                        journal,
                        "model.fallback",
                        **dict(fallback),
                    )
        if sessions_enabled:
            _record_turn_journal(
                ctx,
                sessions_cfg,
                session_id=session_id or f"turn-{uuid4().hex[:12]}",
                prompt=prompt,
                result=result,
                history=history,
                resume=resume is not None,
                origin=turn_origin,
                source=source,
                model=model_name,
            )
        collect_learning_candidates(ctx, config, result)
        return result
    finally:
        _unbind_skills_root(skills_token)
        close = getattr(transport, "close", None)
        if close is not None:
            await close()
        if manager is not None:
            try:
                await manager.shutdown()
            except Exception as exc:  # noqa: BLE001 — остановка не роняет команду
                log.warning("Память не остановлена штатно: %s", exc)


# --- команды -------------------------------------------------------------


def config_show(ctx: Context) -> Result:
    """Показать действующую конфигурацию профиля."""
    config = ctx.config_loader(ctx.home)
    path = config_path(ctx.home)
    exists = path.exists()
    data = {
        "profile": ctx.profile,
        "home": str(ctx.home),
        "config_path": str(path),
        "config_exists": exists,
        "config": config.to_dict(),
    }
    text = "\n".join(
        [
            f"Профиль: {ctx.profile}",
            f"Домашний каталог: {ctx.home}",
            f"Конфигурация: {path} "
            f"({'есть' if exists else 'нет — значения по умолчанию'})",
            f"Модель: {config.model.provider or '—'} / {config.model.model or '—'}",
        ]
    )
    return Result(data=data, text=text)


def _database_check(home: Path) -> tuple[bool, str]:
    """Чек ``база``: ``state.db``, версия схемы и след прежнего ``sessions.db``."""
    db_path = database_path(home)
    legacy = home / LEGACY_DB_FILENAME
    warning = (
        f"; предупреждение: рядом остался {legacy.name} — после проверки данных "
        "его можно удалить"
        if legacy.exists()
        else ""
    )
    if not db_path.exists():
        return not warning, f"{db_path} (ещё нет — создастся при первом ходе){warning}"
    try:
        conn = sqlite3.connect(str(db_path))
        try:
            row = conn.execute("PRAGMA user_version").fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return False, f"{db_path} — не читается: {exc}{warning}"
    version = int(row[0]) if row else 0
    return not warning, f"{db_path} (user_version={version}){warning}"


def _memory_index_detail(provider: FileMemoryProvider) -> str:
    """Строка о режиме и индексе памяти для ``doctor``.

    Индекс читается только на чтение (``SELECT``/``PRAGMA``): проверка
    окружения не должна создавать таблицы и менять базу.
    """
    if provider.retrieval != "index":
        return "режим legacy (индекс не используется)"
    path = provider.index_path
    if not path.exists():
        return f"{path.name} ещё нет (появится при первом ходе, режим index)"
    try:
        size = path.stat().st_size
    except OSError:
        return f"{path.name}: размер недоступен"
    try:
        conn = sqlite3.connect(str(path))
        try:
            records = int(
                conn.execute("SELECT COUNT(*) FROM memory_records").fetchone()[0]
            )
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return f"{path.name}: не читается ({exc})"
    return (
        f"{path.name} ({size} Б, {records} записей, "
        f"schema_version={version}, режим index)"
    )


#: Потолок пробы Docker в ``doctor`` (секунды): недоступный демон не должен
#: вешать проверку окружения.
DOCKER_PROBE_TIMEOUT = 3.0

#: Потолок пробы клиента ssh в ``doctor`` (секунды).
SSH_PROBE_TIMEOUT = 3.0


def _which_in(ctx: Context, name: str) -> Optional[str]:
    """Путь к бинарю по ``PATH`` из окружения команды, а не процесса.

    Проверка окружения обязана видеть то же окружение, в котором будет
    работать агент; подстановка ``PATH`` процесса сделала бы результат
    непроверяемым в тестах.
    """
    if os.sep in name or (os.altsep and os.altsep in name):
        return name if Path(name).exists() else None
    path = (ctx.env or {}).get("PATH", "")
    if not path:
        return None
    import shutil

    return shutil.which(name, path=path)


def _docker_check(ctx: Context, config: Config) -> tuple[bool, str]:
    """Чек ``docker`` для ``doctor``: выбран ли бэкенд и отвечает ли демон.

    Проверка не запускает команды агента: только поиск CLI и короткая проба
    демона с потолком :data:`DOCKER_PROBE_TIMEOUT`. Недоступный Docker —
    предупреждение, а не сбой команды.
    """
    from prokop.backends.config import backend_config_from_dict
    from prokop.backends.docker import DockerOptions
    from prokop.backends.errors import InfrastructureError

    section = getattr(config, "backends", None) or {}
    if not isinstance(section, dict):
        return False, "предупреждение: секция backends должна быть словарём"
    backend_type = "local"
    if section.get("type"):
        backend_type = str(section.get("type")).strip().lower()
    if backend_type != "docker":
        return True, f"не выбран (backends.type: {backend_type})"

    try:
        parsed = backend_config_from_dict(section)
    except InfrastructureError as exc:
        return False, f"предупреждение: секция backends некорректна: {exc}"
    if not parsed.enabled:
        return False, (
            "предупреждение: Docker выбран, но выключен (backends.enabled: false)"
        )

    options = parsed.docker or DockerOptions()
    binary = options.docker_bin[0]
    resolved = _which_in(ctx, binary)
    if resolved is None:
        return False, (
            f"предупреждение: Docker выбран, но CLI не найден ({binary}): "
            "установите Docker или верните backends.type: local"
        )

    probe = [
        resolved,
        *options.docker_bin[1:],
        "version",
        "--format",
        "{{.Server.Version}}",
    ]
    env = {**os.environ, **{str(k): str(v) for k, v in (ctx.env or {}).items()}}
    try:
        completed = subprocess.run(
            probe,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=DOCKER_PROBE_TIMEOUT,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return False, (
            f"предупреждение: Docker не ответил за {DOCKER_PROBE_TIMEOUT:g} с "
            "(демон не запущен?)"
        )
    except OSError as exc:
        return False, f"предупреждение: Docker не запускается: {exc}"

    if completed.returncode != 0:
        reason = (completed.stderr or completed.stdout or "").strip().splitlines()
        tail = reason[-1] if reason else "причина не сообщена"
        return False, f"предупреждение: Docker не отвечает: {tail[:200]}"
    version = (completed.stdout or "").strip() or "версия неизвестна"
    return True, (
        f"{resolved} — демон {version}; уровень {options.level}, "
        f"образ {options.image}"
    )


def _ssh_check(ctx: Context, config: Config) -> tuple[bool, str]:
    """Чек ``ssh`` для ``doctor``: выбран ли бэкенд и готов ли клиент.

    Проверка не ходит по сети: клиент опрашивается через ``ssh -G <host>``,
    который только разбирает и печатает конфигурацию, соединение при этом не
    открывается. Файл ключа не читается и не печатается — в выводе только путь
    и режим проверки хоста. Недоступный клиент или отказ разбора — это
    предупреждение, а не сбой команды: `doctor` диагностирует, а не
    исполняет.
    """
    from prokop.backends.config import backend_config_from_dict
    from prokop.backends.errors import InfrastructureError
    from prokop.backends.ssh import SSHOptions, client_env

    section = getattr(config, "backends", None) or {}
    if not isinstance(section, dict):
        return False, "предупреждение: секция backends должна быть словарём"
    backend_type = "local"
    if section.get("type"):
        backend_type = str(section.get("type")).strip().lower()
    if backend_type != "ssh":
        return True, f"не выбран (backends.type: {backend_type})"

    try:
        parsed = backend_config_from_dict(section)
    except InfrastructureError as exc:
        return False, f"предупреждение: секция backends.ssh некорректна: {exc}"
    if not parsed.enabled:
        return False, (
            "предупреждение: SSH выбран, но выключен (backends.enabled: false)"
        )

    options = parsed.ssh or SSHOptions()
    binary = options.ssh_bin[0]
    resolved = _which_in(ctx, binary)
    if resolved is None:
        return False, (
            f"предупреждение: SSH выбран, но клиент не найден ({binary}): "
            "установите OpenSSH или верните backends.type: local"
        )

    if options.known_hosts:
        hosts_dir = Path(options.known_hosts).expanduser().parent
        if not hosts_dir.is_dir():
            return False, f"предупреждение: каталог known_hosts не найден: {hosts_dir}"

    probe = [resolved, *options.ssh_bin[1:], "-G", options.host]
    # Окружение пробы — тот же белый список, что у бэкенда: диагностика не
    # должна отдавать клиенту токены и ключи из окружения машины.
    probe_env = client_env(
        {**os.environ, **{str(k): str(v) for k, v in (ctx.env or {}).items()}}
    )
    try:
        completed = subprocess.run(
            probe,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=SSH_PROBE_TIMEOUT,
            env=probe_env,
        )
    except subprocess.TimeoutExpired:
        return False, f"предупреждение: ssh не ответил за {SSH_PROBE_TIMEOUT:g} с"
    except OSError as exc:
        return False, f"предупреждение: ssh не запускается: {exc}"

    if completed.returncode != 0:
        reason = (completed.stderr or completed.stdout or "").strip().splitlines()
        tail = reason[-1] if reason else "причина не сообщена"
        return False, f"предупреждение: ssh не принял конфигурацию: {tail[:200]}"

    address = options.host if not options.user else f"{options.user}@{options.host}"
    known_hosts = options.strict_host_key_checking
    if options.known_hosts:
        known_hosts += f" ({options.known_hosts})"
    return True, (
        f"{address}:{options.port}, ключ {options.identity_file or 'agent'}, "
        f"known_hosts {known_hosts}, remote_workdir {options.remote_workdir}"
    )


def _router_check(
    ctx: Context, config: Config, registry: ProviderRegistry
) -> tuple[bool, str]:
    """Чек ``router`` для ``doctor``: выключен/валиден/предупреждение."""
    try:
        router_config = router_config_from_dict(
            getattr(config, "router", None), registry=registry
        )
    except ConfigError as exc:
        return False, f"предупреждение: ошибка конфигурации router: {exc}"
    if not router_config.enabled:
        return True, "выключен (router.enabled: false)"
    unpriced = sorted(
        name
        for name, spec in router_config.models.items()
        if spec.input_per_1k is None or spec.output_per_1k is None
    )
    routes = ", ".join(
        f"{kind}:{'→'.join(chain)}"
        for kind, chain in sorted(router_config.routes.items())
    )
    detail = (
        f"включён: моделей {len(router_config.models)} "
        f"(без цены: {len(unpriced)}); маршруты: {routes or '—'}; "
        f"бюджет: {router_config.budget.on_exhausted}"
    )
    if unpriced:
        detail += f"; без цены: {', '.join(unpriced)}"
    return True, detail


def _voice_check(ctx: Context, config: Config) -> tuple[bool, str]:
    """Чек ``voice`` для ``doctor``: без сети и без запуска движков.

    Выключенный голос — ``OK``. Для включённого показываются направления и
    движки; для ``command`` проверяется только наличие бинаря в ``PATH`` из
    окружения команды, для ``http`` — уже проверенные при разборе URL,
    loopback и ``allow_remote``. Битая секция — предупреждение, код 0.
    """
    try:
        voice_cfg = voice_config_from_dict(getattr(config, "voice", None))
    except ConfigError as exc:
        return False, f"предупреждение: секция voice некорректна: {exc}"
    if not voice_cfg.enabled:
        return True, "выключен (voice.enabled: false)"

    parts: list[str] = []
    warnings: list[str] = []
    if voice_cfg.stt is not None:
        stt = voice_cfg.stt
        language = stt.language or voice_cfg.language
        if stt.engine == "http":
            parts.append(f"STT: http ({stt.url}, язык {language})")
        else:
            binary = (stt.command or [""])[0]
            resolved = _which_in(ctx, binary)
            if resolved is None:
                warnings.append(f"STT: command — бинарь не найден ({binary})")
            else:
                parts.append(f"STT: command ({resolved}, язык {language})")
    if voice_cfg.tts is not None:
        tts = voice_cfg.tts
        if tts.engine == "http":
            parts.append(f"TTS: http ({tts.url}, формат {tts.format})")
        else:
            binary = (tts.command or [""])[0]
            resolved = _which_in(ctx, binary)
            if resolved is None:
                warnings.append(f"TTS: command — бинарь не найден ({binary})")
            else:
                parts.append(f"TTS: command ({resolved}, формат {tts.format})")
    if warnings:
        return False, "предупреждение: " + "; ".join(warnings)
    if not parts:
        parts.append("STT/TTS не настроены")
    return True, "включён: " + "; ".join(parts)


def _tasks_check(ctx: Context, config: Config) -> tuple[bool, str]:
    """Чек ``задачи`` для ``doctor``: без сети, без запуска и без карантина.

    Выключенный Task Engine — ``OK``. Для включённого показываются путь
    реестра, число задач и размер файла. Битая секция ``tasks`` или битый
    ``tasks.json`` — предупреждение (``ok=False``) при коде возврата ``doctor``
    ``0``; файл реестра doctor не перемещает и не меняет.
    """
    try:
        tcfg = _tasks_config_from_dict(getattr(config, "tasks", None))
    except ConfigError as exc:
        return False, f"предупреждение: секция tasks некорректна: {exc}"
    root = Path(ctx.home) / TASKS_DIR
    registry = root / "tasks.json"
    if not registry.exists():
        if not tcfg.enabled:
            return True, "выключен (tasks.enabled: false); реестр ещё не создан"
        return True, f"включён: {root}; реестр ещё не создан"
    try:
        size = registry.stat().st_size
    except OSError:
        size = 0
    try:
        raw = registry.read_text(encoding="utf-8")
        payload = json.loads(raw)
        if (
            not isinstance(payload, dict)
            or payload.get("version") != 1
            or not isinstance(payload.get("tasks"), list)
        ):
            raise ValueError("неверный формат реестра")
        seen: set[str] = set()
        tasks: list[_TaskRecord] = []
        for item in payload["tasks"]:
            task = _TaskRecord.from_dict(item)
            if task.task_id in seen:
                raise ValueError(f"повторяется id {task.task_id!r}")
            seen.add(task.task_id)
            tasks.append(task)
        _validate_task_dependencies({task.task_id: task for task in tasks})
    except Exception as exc:  # noqa: BLE001 — doctor не роняет битый реестр
        return (
            False,
            f"предупреждение: реестр задач повреждён: {registry} "
            f"({type(exc).__name__}); файл будет перемещён в карантин при операции",
        )
    mode = "включён" if tcfg.enabled else "выключен (tasks.enabled: false)"
    return (
        True,
        f"{mode}: {registry} (задач: {len(tasks)}, {size} Б)",
    )


def _readonly_table_count(conn: sqlite3.Connection, table: str) -> int:
    """COUNT(*) таблицы на read-only соединении; нет таблицы — ``0``."""
    try:
        return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    except sqlite3.Error:
        return 0


def _memory30_check(ctx: Context, config: Config) -> tuple[bool, str]:
    """Read-only чек памяти 3.0: ``state.db`` журнал/саммари и ``sources.db``.

    Базы не создаются и не изменяются (URI ``mode=ro``); отсутствие файла —
    норма, битый файл — предупреждение (``ok=False``), не сбой ``doctor``.
    """
    sessions_cfg = _memory_sessions(config)
    sources_cfg = _memory_sources(config)
    mode = (
        f"sessions: {'вкл' if sessions_cfg.enabled else 'выкл'}, "
        f"sources: {'вкл' if sources_cfg.enabled else 'выкл'}"
    )
    ok = True
    details: list[str] = []
    state_path = database_path(ctx.home)
    if state_path.exists():
        try:
            conn = sqlite3.connect(
                f"{state_path.resolve().as_uri()}?mode=ro", uri=True
            )
            try:
                version = int(conn.execute("PRAGMA user_version").fetchone()[0])
                meta = _readonly_table_count(conn, "message_meta")
                summaries = _readonly_table_count(conn, "session_summaries")
            finally:
                conn.close()
            details.append(
                f"state.db (user_version={version}, meta {meta}, "
                f"саммари {summaries})"
            )
        except sqlite3.Error as exc:
            ok = False
            details.append(
                f"предупреждение: {state_path.name} не читается ({exc})"
            )
    else:
        details.append("state.db ещё нет")
    sources_path = sources_database_path(ctx.home)
    if sources_path.exists():
        try:
            conn = sqlite3.connect(
                f"{sources_path.resolve().as_uri()}?mode=ro", uri=True
            )
            try:
                version = int(conn.execute("PRAGMA user_version").fetchone()[0])
                sources_count = _readonly_table_count(conn, "sources")
                participants = _readonly_table_count(conn, "participants")
            finally:
                conn.close()
            details.append(
                f"sources.db (user_version={version}, источников {sources_count}, "
                f"участников {participants})"
            )
        except sqlite3.Error as exc:
            ok = False
            details.append(
                f"предупреждение: {sources_path.name} не читается ({exc})"
            )
    else:
        details.append("sources.db ещё нет")
    return ok, f"{mode}; " + "; ".join(details)


def doctor(ctx: Context, *, live: bool = False) -> Result:
    """Проверить окружение профиля, не обращаясь к модели (сеть — только ``live``)."""
    config = ctx.config_loader(ctx.home)
    checks: list[dict[str, Any]] = []

    def add(name: str, ok: bool, detail: str) -> None:
        checks.append({"check": name, "ok": bool(ok), "detail": detail})

    add("профиль", ctx.home.exists(), str(ctx.home))
    add("запись в профиль", os.access(ctx.home, os.W_OK), str(ctx.home))
    path = config_path(ctx.home)
    add(
        "конфигурация",
        True,
        str(path) if path.exists() else f"{path} (нет — значения по умолчанию)",
    )
    add("модель", True, f"{config.model.provider or '—'} / {config.model.model or '—'}")

    add("база", *_database_check(ctx.home))

    memory_name = resolve_provider_name(config)
    if memory_name == BUILTIN:
        add("память", True, "builtin — только встроенная, внешний провайдер отключён")
    elif memory_name not in available_providers():
        log.warning(
            "Провайдер памяти %r неизвестен; используется встроенная память", memory_name
        )
        known = ", ".join(available_providers())
        add(
            "память",
            False,
            f"предупреждение: провайдер {memory_name!r} неизвестен, "
            f"используется встроенная (доступны: {known})",
        )
    else:
        provider = build_default_provider(config, ctx.home)
        if isinstance(provider, FileMemoryProvider):
            try:
                exists = provider.path.exists()
                size_text = f"{provider.path.stat().st_size} Б" if exists else "0 Б"
            except OSError:
                exists = False
                size_text = "размер недоступен"
            state = "есть" if exists else "ещё нет"
            add(
                "память",
                True,
                f"{memory_name} — {provider.path} ({size_text}, {state}); "
                f"индекс: {_memory_index_detail(provider)}; "
                "отключить: memory.provider: builtin",
            )
        elif provider is not None:
            add("память", True, memory_name)
        else:
            add(
                "память",
                False,
                f"{memory_name} — не инициализирован, используется встроенная",
            )

    add("память 3.0", *_memory30_check(ctx, config))

    registry = ctx.registry_factory()
    registry.discover()
    add("провайдеры", bool(registry.names()), ", ".join(registry.names()) or "не найдены")
    add("router", *_router_check(ctx, config, registry))

    missing_key_vars: list[str] = []
    unknown_chain: list[str] = []
    try:
        pconfig = _cli_providers_config(config)
    except ConfigError as exc:
        pconfig = None
        add("провайдеры (resilience)", False, f"ошибка конфигурации providers: {exc}")
    else:
        if pconfig is None:
            add(
                "провайдеры (resilience)",
                True,
                "секция providers не задана (умолчания 0.13.0)",
            )
        else:
            for provider_name, settings in sorted(pconfig.providers.items()):
                for var in settings.keys:
                    if not ctx.env.get(var) and var not in missing_key_vars:
                        missing_key_vars.append(var)
            if missing_key_vars:
                add(
                    "ключи провайдеров",
                    False,
                    "предупреждение: не заданы переменные окружения из "
                    "providers.<имя>.keys: " + ", ".join(missing_key_vars),
                )
            else:
                has_refs = any(bool(s.keys) for s in pconfig.providers.values())
                add(
                    "ключи провайдеров",
                    True,
                    "ссылки providers.<имя>.keys разрешимы"
                    if has_refs
                    else "ссылки providers.<имя>.keys не заданы",
                )
            try:
                rcfg = router_config_from_dict(
                    getattr(config, "router", None), registry=registry
                )
                router_enabled = bool(rcfg.enabled)
            except Exception:  # noqa: BLE001 — отдельная проверка router уже есть
                router_enabled = False
            if pconfig.fallback.chain and router_enabled:
                add(
                    "провайдеры (fallback)",
                    True,
                    "предупреждение: providers.fallback игнорируется при "
                    "router.enabled: true (переключением владеет RoutedTransport)",
                )
            else:
                add(
                    "провайдеры (fallback)",
                    True,
                    f"цепочка: {len(pconfig.fallback.chain)}; "
                    f"триггеры: {', '.join(pconfig.fallback.triggers) or '—'}",
                )
            for entry in pconfig.fallback.chain:
                if registry.get(entry.provider) is None and entry.provider not in unknown_chain:
                    unknown_chain.append(entry.provider)
            if pconfig.fallback.chain:
                if unknown_chain:
                    add(
                        "цепочка провайдеров",
                        False,
                        "предупреждение: провайдеры providers.fallback.chain "
                        "не найдены в реестре: " + ", ".join(unknown_chain),
                    )
                else:
                    add(
                        "цепочка провайдеров",
                        True,
                        "провайдеры цепочки известны реестру: "
                        + ", ".join(f"{e.provider}/{e.model}" for e in pconfig.fallback.chain),
                    )

    try:
        hcfg = hooks_config_from_dict(getattr(config, "hooks", None))
    except ConfigError as exc:
        add("hooks", False, f"ошибка конфигурации hooks: {exc}")
    else:
        if hcfg.unsupported:
            add(
                "hooks",
                True,
                "предупреждение: неподдерживаемые типы hook не исполняются: "
                + ", ".join(hcfg.unsupported),
            )
        else:
            add(
                "hooks",
                True,
                "наблюдатели не зарегистрированы; команды/плагины из конфига "
                "не поддерживаются",
            )

    try:
        tcfg = trace_config_from_dict(getattr(config, "trace", None))
    except ConfigError as exc:
        add("трасса", False, f"ошибка конфигурации trace: {exc}")
    else:
        if not tcfg.enabled:
            add("трасса", True, "выключена (trace.enabled: false)")
        else:
            traces_dir = Path(ctx.home) / TRACES_DIR
            if traces_dir.exists():
                writable = os.access(traces_dir, os.W_OK)
            else:
                writable = os.access(Path(ctx.home), os.W_OK)
            add(
                "трасса",
                bool(writable),
                f"включена: {traces_dir}"
                + ("" if writable else " (нет доступа на запись)"),
            )

    if live:
        add(
            "live-проверка",
            True,
            "предупреждение: --live выполняет пробный запрос к каждому провайдеру "
            "и расходует токены",
        )
        live_targets: list[tuple[str, str, Any, str]] = []
        seen_live: set[str] = set()
        try:
            live_profile, live_key, live_model = resolve_credentials(ctx)
            live_targets.append(
                (live_profile.name, live_model, live_profile, live_key)
            )
            seen_live.add(live_profile.name)
        except Exception as exc:  # noqa: BLE001 — live-проба не роняет doctor
            add(
                "провайдер (live)",
                False,
                f"проверка не выполнена: {mask_text(str(exc))}",
            )
        if pconfig is not None:
            for entry in pconfig.fallback.chain:
                if entry.provider in seen_live:
                    continue
                seen_live.add(entry.provider)
                try:
                    prof, key, mdl = resolve_credentials(
                        ctx, provider=entry.provider, model=entry.model
                    )
                except Exception as exc:  # noqa: BLE001
                    add(
                        f"провайдер {entry.provider} (live)",
                        False,
                        f"проверка не выполнена: {mask_text(str(exc))}",
                    )
                    continue
                live_targets.append((entry.provider, mdl, prof, key))
        for name, model, prof, key in live_targets:
            try:
                live_transport = ctx.transport_factory(
                    prof, api_key=key, timeout=30.0
                )
                try:
                    checker = getattr(live_transport, "health_check", None)
                    if callable(checker):
                        check_result = checker()
                        if inspect.isawaitable(check_result):
                            check_result = asyncio.run(check_result)
                        live_ok = bool(check_result)
                        live_detail = (
                            f"{name}/{model}: "
                            + ("доступен" if live_ok else "проверка не прошла")
                        )
                    else:
                        live_ok = True
                        live_detail = f"{name}/{model}: без health_check"
                finally:
                    close_fn = getattr(live_transport, "close", None)
                    if callable(close_fn):
                        try:
                            closed = close_fn()
                            if inspect.isawaitable(closed):
                                asyncio.run(closed)
                        except Exception:  # noqa: BLE001
                            pass
                add("провайдер (live)", live_ok, live_detail)
            except Exception as exc:  # noqa: BLE001 — live-проба не роняет doctor
                add(
                    "провайдер (live)",
                    False,
                    f"{name}: проверка не выполнена: {mask_text(str(exc))}",
                )

    key_vars: list[str] = []
    for profile in registry.list():
        for var in _key_vars(config, profile):
            if var not in key_vars:
                key_vars.append(var)
    found = [var for var in key_vars if ctx.env.get(var)]
    add(
        "ключ модели",
        bool(found),
        ", ".join(found) if found else f"не задан (ожидается {', '.join(key_vars)})",
    )

    add("python", True, sys.version.split()[0])
    add("docker", *_docker_check(ctx, config))
    add("ssh", *_ssh_check(ctx, config))
    add("voice", *_voice_check(ctx, config))
    add("задачи", *_tasks_check(ctx, config))
    add("веб", *_web_check(ctx, config))
    add("документы", *_documents_check(ctx, config))
    add("почта", *_mail_check(ctx, config))
    add("календарь", *_calendar_check(ctx, config))

    for binary, hint in (("opencode", "оркестратор"), ("cua-driver", "GUI-автоматизация")):
        path_bin = _which(ctx, binary)
        add(f"бинарь {binary}", path_bin is not None, path_bin or f"нет ({hint})")

    text_lines = []
    for check in checks:
        mark = "OK " if check["ok"] else "-- "
        text_lines.append(f"{mark}{check['check']}: {check['detail']}")
    return Result(
        data={"checks": checks},
        text="\n".join(text_lines),
        code=EXIT_USAGE if (missing_key_vars or unknown_chain) else 0,
    )


def _web_check(ctx: Context, config: Config) -> tuple[bool, str]:
    """Чек ``веб`` для ``doctor``: без сети и без чтения ключей.

    Выключенный веб — ``OK``; включённый валидируется строгим разбором
    секции ``web``. Для ``brave``/``serpapi`` проверяется наличие переменной
    окружения ключа (имя из ``api_key_env``) в окружении команды. Если
    задействован браузер (``provider: browser`` или ``fetch_render`` не
    ``off``), проверяется наличие пакета ``playwright`` через
    ``importlib.util.find_spec`` (без импорта и без браузера): нет —
    предупреждение с подсказкой ``prokop[browser]``/``playwright install chromium``.
    """
    try:
        from prokop.web.config import web_config_from_dict

        web_cfg = web_config_from_dict(getattr(config, "web", None))
    except ConfigError as exc:
        return False, f"предупреждение: секция web некорректна: {mask_text(str(exc))}"
    if not web_cfg.enabled:
        return True, "выключен (web.enabled: false)"
    summary = f"включён: провайдер {web_cfg.provider}"
    if web_cfg.base_url:
        summary += f" ({web_cfg.base_url})"
    summary += (
        f"; лимиты: timeout {web_cfg.timeout_s:g}с, результатов {web_cfg.max_results}, "
        f"чтение {web_cfg.max_fetch_chars} симв. / {web_cfg.max_fetch_bytes} Б, "
        f"вызовов на ход {web_cfg.max_calls_per_turn}, "
        f"кэш {web_cfg.cache_ttl_s}с / {web_cfg.cache_max_entries}"
    )
    problems: list[str] = []
    if web_cfg.provider in ("brave", "serpapi"):
        env_name = web_cfg.api_key_env or ""
        if not env_name or not ctx.env.get(env_name):
            problems.append(
                f"предупреждение: провайдер {web_cfg.provider} требует переменную "
                f"окружения {env_name or 'api_key_env'} (не задана)"
            )
    browser_needed = web_cfg.provider == "browser" or web_cfg.fetch_render != "off"
    if browser_needed:
        if _find_spec_available("playwright"):
            summary += "; браузер: playwright"
            if web_cfg.fetch_render != "off":
                summary += f"; JS-рендер: {web_cfg.fetch_render}"
        else:
            problems.append(
                "предупреждение: для браузерного провайдера или JS-рендера нужен "
                "playwright — установите extra browser: pip install 'prokop[browser]' "
                "и playwright install chromium"
            )
    if problems:
        return False, "; ".join(problems) + f"; {summary}"
    return True, summary


def _find_spec_available(name: str) -> bool:
    """Есть ли модуль (``find_spec`` без импорта; битый/заблокированный — нет)."""
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:  # noqa: BLE001 — заблокированный импорт не роняет doctor
        return False


def _documents_check(ctx: Context, config: Config) -> tuple[bool, str]:
    """Чек ``документы`` для ``doctor``: extra ``docs``, шрифт, шаблоны.

    Библиотеки проверяются через ``importlib.util.find_spec`` (без импорта и
    без сети). Отсутствие reportlab/python-docx или TTF-шрифта с кириллицей —
    предупреждение с подсказкой (``prokop[docs]`` / ``documents.font_path``).
    """
    del ctx  # профиль уже разобран в config; сеть не используется
    missing_libs: list[str] = []
    if not _find_spec_available("reportlab"):
        missing_libs.append("reportlab")
    if not _find_spec_available("docx"):
        missing_libs.append("python-docx")
    problems: list[str] = []
    if missing_libs:
        problems.append(
            "предупреждение: не найдены библиотеки "
            + ", ".join(missing_libs)
            + " — установите extra docs: pip install 'prokop[docs]'"
        )
    template_names = ["report", "spec", "guide"]
    try:
        from prokop.documents.templates import TEMPLATES

        template_names = list(TEMPLATES)
    except Exception:  # noqa: BLE001 — реестр шаблонов не должен ронять doctor
        pass
    font_detail = "шрифт не найден"
    section = getattr(config, "documents", None)
    font_path: Optional[str] = None
    if isinstance(section, dict):
        raw_font = section.get("font_path")
        if isinstance(raw_font, str) and raw_font.strip():
            font_path = raw_font.strip()
    try:
        from prokop.documents.fonts import find_font

        font = find_font(font_path)
        font_detail = f"шрифт: {font.regular}"
        if font.bold is not None:
            font_detail += f" (+{font.bold.name})"
    except Exception as exc:  # noqa: BLE001 — DocumentError/сбой поиска шрифта
        problems.append(
            "предупреждение: не найден TTF-шрифт с кириллицей "
            f"({mask_text(str(exc))}); задайте documents.font_path"
        )
    detail = (
        f"шаблоны: {', '.join(template_names)}; "
        f"библиотеки: {'reportlab, python-docx' if not missing_libs else 'нет'}; "
        f"{font_detail}"
    )
    if problems:
        return False, "; ".join(problems) + f"; {detail}"
    return True, detail


def _mail_check(ctx: Context, config: Config) -> tuple[bool, str]:
    """Чек ``почта`` для ``doctor``: секция ``mail`` и файл кредов, без сети.

    Выключенная почта — ``OK``; включённая валидируется строгим разбором
    секции ``mail`` (ошибка — предупреждение). Файл ``mail.json`` только
    читается: отсутствие или битая форма — ``ok=False`` с предупреждением.
    В detail попадают путь, число аккаунтов и имя ``default`` — без логинов,
    паролей и содержимого файла; файлы/каталоги не создаются.
    """
    try:
        from prokop.mail.config import mail_config_from_dict, mail_creds_path

        mail_cfg = mail_config_from_dict(getattr(config, "mail", None))
    except ConfigError as exc:
        return False, f"предупреждение: секция mail некорректна: {mask_text(str(exc))}"
    if not mail_cfg.enabled:
        return True, "выключен (mail.enabled: false)"
    allow_write = "разрешена" if mail_cfg.allow_write else "выключена"
    summary = (
        f"включён: запись {allow_write}; лимиты: timeout {mail_cfg.timeout_s:g}с, "
        f"писем {mail_cfg.max_list}, поиск {mail_cfg.max_search_results}, "
        f"вложений {mail_cfg.max_attachments} / {mail_cfg.max_attachment_bytes} Б, "
        f"письмо {mail_cfg.max_message_bytes} Б"
    )
    creds_path = mail_creds_path(ctx.home, mail_cfg, ctx.env)
    problems: list[str] = []
    creds_detail = f"креды: {creds_path}"
    if not creds_path.exists():
        problems.append(f"предупреждение: файл кредов почты не найден: {creds_path}")
    else:
        try:
            from prokop.mail.accounts import load_accounts_file
            from prokop.mail.config import MailUsageError

            accounts_file = load_accounts_file(creds_path)
        except MailUsageError as exc:
            problems.append(
                "предупреждение: файл кредов почты некорректен: "
                f"{mask_text(str(exc))}"
            )
        else:
            default = accounts_file.default or "не задан"
            creds_detail += (
                f" (аккаунтов {len(accounts_file.accounts)}, default: {default})"
            )
    if problems:
        return False, "; ".join(problems) + f"; {summary}"
    return True, f"{summary}; {creds_detail}"


def _calendar_check(ctx: Context, config: Config) -> tuple[bool, str]:
    """Чек ``календарь`` для ``doctor``: секция ``calendar`` и креды, без сети.

    Выключенный календарь — ``OK``; включённый валидируется строгим разбором
    секции ``calendar`` (ошибка — предупреждение). Файл
    ``yandex_calendar.json`` только читается: отсутствие или битая форма —
    ``ok=False`` с предупреждением; наличие ``refresh_token`` и состояние
    ``access_token`` по ``expires_at`` сообщаются без значений токенов.
    Сеть, запись и обновление токена не выполняются.
    """
    try:
        from prokop.calendar.config import calendar_config_from_dict, calendar_creds_path

        cal_cfg = calendar_config_from_dict(getattr(config, "calendar", None))
    except ConfigError as exc:
        return (
            False,
            f"предупреждение: секция calendar некорректна: {mask_text(str(exc))}",
        )
    if not cal_cfg.enabled:
        return True, "выключен (calendar.enabled: false)"
    allow_write = "разрешена" if cal_cfg.allow_write else "выключена"
    summary = (
        f"включён: провайдер {cal_cfg.provider}, {cal_cfg.base_url}; "
        f"запись {allow_write}; лимиты: timeout {cal_cfg.timeout_s:g}с, "
        f"дней {cal_cfg.default_days}, событий {cal_cfg.max_events}"
    )
    creds_path = calendar_creds_path(ctx.home, cal_cfg, ctx.env)
    problems: list[str] = []
    creds_detail = f"креды: {creds_path}"
    if not creds_path.exists():
        problems.append(
            f"предупреждение: файл кредов календаря не найден: {creds_path}"
        )
    else:
        try:
            from prokop.calendar.config import CalendarUsageError
            from prokop.calendar.creds import (
                TOKEN_EXPIRY_SKEW_SECONDS,
                CredentialsStore,
            )

            creds = CredentialsStore(creds_path).load()
        except CalendarUsageError as exc:
            problems.append(
                "предупреждение: файл кредов календаря некорректен: "
                f"{mask_text(str(exc))}"
            )
        else:
            access = creds.get("access_token") or ""
            expires_at = int(creds.get("expires_at") or 0)
            if access and expires_at > time.time() + TOKEN_EXPIRY_SKEW_SECONDS:
                token_state = "действует"
            else:
                token_state = "истёк — будет обновлён"
            creds_detail += (
                f" (refresh_token: есть; access_token: {token_state})"
            )
    if problems:
        return False, "; ".join(problems) + f"; {summary}"
    return True, f"{summary}; {creds_detail}"


def _which(ctx: Context, name: str) -> Optional[str]:
    """Путь к бинарю: сначала специализированный поиск, затем PATH."""
    if name == "opencode":
        try:
            from prokop.orchestrator.spawn import find_opencode

            return find_opencode()
        except Exception:  # noqa: BLE001 — оркестратор опционален
            pass
    import shutil

    return shutil.which(name)


def sessions_list(ctx: Context, *, limit: int = 50) -> Result:
    """Перечислить сессии профиля."""
    store = ctx.session_store_factory(ctx.home)
    try:
        sessions = store.list_sessions()[:limit]
        summaries = {
            str(s.get("id")): store.get_summary(str(s.get("id")))
            for s in sessions
        }
        meta_counts = {
            str(s.get("id")): store.count_session_meta(str(s.get("id")))
            for s in sessions
        }
    finally:
        store.close()

    rows = [
        {
            "id": s.get("id"),
            "source": s.get("source"),
            "model": s.get("model"),
            "started_at": s.get("started_at"),
            "last_activity": s.get("last_activity"),
            "message_count": s.get("message_count"),
            "has_summary": summaries.get(str(s.get("id"))) is not None,
            "summary": (
                summaries[str(s.get("id"))].get("summary")
                if summaries.get(str(s.get("id"))) is not None
                else None
            ),
            "meta_count": meta_counts.get(str(s.get("id")), 0),
        }
        for s in sessions
    ]
    if rows:
        text = "\n".join(
            f"{r['id']}  {r['last_activity'] or '—'}  "
            f"{r['message_count'] or 0} сообщ.  {r['model'] or '—'}"
            for r in rows
        )
    else:
        text = "Сессий нет."
    return Result(data={"sessions": rows, "count": len(rows)}, text=text)


def sessions_show(ctx: Context, session_id: str) -> Result:
    """Показать одну сессию с сообщениями, метаданными и саммари."""
    store = ctx.session_store_factory(ctx.home)
    try:
        session = store.get_session(session_id)
        if session is None:
            raise CliError(f"сессия {session_id!r} не найдена")
        messages = store.get_messages(session_id)
        meta = store.get_session_meta(session_id)
        summary = store.get_summary(session_id)
    finally:
        store.close()

    rows = [
        {
            "position": m.get("position"),
            "role": m.get("role"),
            "content": m.get("content"),
        }
        for m in messages
    ]
    data = {
        "session": session,
        "messages": rows,
        "count": len(rows),
        "meta": meta,
        "summary": summary,
    }
    if rows:
        text = "\n".join(
            f"[{r['position']}] {r['role']}: {r['content'] or ''}" for r in rows
        )
    else:
        text = f"Сессия {session_id}: сообщений нет."
    if summary and summary.get("summary"):
        text += f"\n\nСаммари:\n{summary['summary']}"
    if meta:
        text += f"\n\nМетаданные: {len(meta)} записей."
    return Result(data=data, text=text)


def sessions_search(ctx: Context, query: str, *, limit: int = 20) -> Result:
    """Полнотекстовый поиск по сообщениям профиля."""
    db_path = database_path(ctx.home)
    if not db_path.exists():
        return Result(data={"results": [], "count": 0}, text="Совпадений нет.")

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        ensure_fts(conn)
        hits = search_sessions(conn, query, limit=limit)
    finally:
        conn.close()

    if hits:
        text = "\n\n".join(
            f"{hit['session_id']} [{hit['position']}] {hit['role']}: {hit['snippet']}"
            for hit in hits
        )
    else:
        text = "Совпадений нет."
    return Result(data={"results": hits, "count": len(hits)}, text=text)


def sessions_summary(
    ctx: Context, session_id: str, *, refresh: bool = False
) -> Result:
    """Собрать или обновить саммари сессии (``session_summaries``)."""
    config = ctx.config_loader(ctx.home)
    sessions_cfg = _memory_sessions(config)
    if not database_path(ctx.home).exists():
        raise CliError(f"сессия {session_id!r} не найдена")
    store = ctx.session_store_factory(ctx.home)
    try:
        session = store.get_session(session_id)
        if session is None:
            raise CliError(f"сессия {session_id!r} не найдена")
        build_cfg = (
            sessions_cfg
            if sessions_cfg.summaries
            else replace(sessions_cfg, summaries=True)
        )
        row = store.get_summary(session_id)
        refreshed = False
        if refresh or row is None:
            update_session_summary(store, session_id, sessions_config=build_cfg)
            row = store.get_summary(session_id)
            refreshed = True
        meta = store.get_session_meta(session_id)
    finally:
        store.close()
    summary_text = str(row.get("summary") or "") if row else ""
    data = {
        "session_id": session_id,
        "session": session,
        "summary": summary_text,
        "record": row,
        "meta": meta,
        "refreshed": refreshed,
    }
    text = (
        summary_text
        if summary_text
        else f"Саммари сессии {session_id} не собрано."
    )
    return Result(data=data, text=text)


def sessions_recall(
    ctx: Context, query: str, *, limit: Optional[int] = None
) -> Result:
    """Найти прошлые сессии (операторский scope ``ALL``) по окну времени/FTS."""
    config = ctx.config_loader(ctx.home)
    sessions_cfg = _memory_sessions(config)
    wanted = int(limit) if limit is not None else int(sessions_cfg.recall_limit)
    if wanted <= 0:
        wanted = 5
    hits: list[dict[str, Any]] = []
    block = ""
    if database_path(ctx.home).exists():
        store = ctx.session_store_factory(ctx.home)
        try:
            hits = recall_sessions(
                store, query, scope=RECALL_ALL, limit=wanted
            )
        finally:
            store.close()
        block = format_recall_block(
            hits, max_chars=sessions_cfg.recall_budget_chars
        )
    data = {"query": query, "hits": hits, "count": len(hits), "block": block}
    text = block if hits else "Совпадений нет."
    return Result(data=data, text=text)


def sessions_prune(ctx: Context, *, days: Optional[int] = None) -> Result:
    """Удалить старые сообщения журнала и саммари (``SessionStore.prune_journal``)."""
    config = ctx.config_loader(ctx.home)
    sessions_cfg = _memory_sessions(config)
    if days is None:
        days = int(sessions_cfg.retention_days or 0)
    try:
        days_value = int(days)
    except (TypeError, ValueError):
        raise CliError("--days: ожидается целое число", EXIT_USAGE) from None
    if days_value <= 0:
        raise CliError(
            "укажите --days N (N > 0) или memory.sessions.retention_days",
            EXIT_USAGE,
        )
    cutoff = (utcnow() - timedelta(days=days_value)).isoformat()
    removed = {"messages": 0, "summaries": 0}
    if database_path(ctx.home).exists():
        store = ctx.session_store_factory(ctx.home)
        try:
            removed = store.prune_journal(cutoff)
        finally:
            store.close()
    data = {
        "days": days_value,
        "cutoff": cutoff,
        "removed": removed,
        "messages": int(removed.get("messages") or 0),
        "summaries": int(removed.get("summaries") or 0),
    }
    text = (
        f"Удалено: сообщений {data['messages']}, саммари {data['summaries']} "
        f"(старше {days_value} дн.)."
    )
    return Result(data=data, text=text)


def skills_list(ctx: Context) -> Result:
    """Перечислить доступные навыки профиля."""
    config = ctx.config_loader(ctx.home)
    skills = ctx.skill_discovery(ctx.home, config)
    rows = [
        {
            "name": skill.name,
            "description": getattr(skill.meta, "description", None),
            "category": getattr(skill, "category", ""),
            "provenance": getattr(skill, "provenance", "user"),
            "path": str(getattr(skill, "path", "")),
        }
        for skill in skills
    ]
    if rows:
        text = "\n".join(f"{r['name']}  [{r['provenance']}]  {r['description'] or ''}" for r in rows)
    else:
        text = "Навыков нет."
    return Result(data={"skills": rows, "count": len(rows)}, text=text)


def skills_candidates(
    ctx: Context,
    *,
    import_cards: bool = False,
    path: Optional[str] = None,
) -> Result:
    """Перечислить кандидатов в навыки (learning loop).

    ``--import-practices``/``--path`` дополнительно переносят карточки практик
    SERV_PRACTICA в кандидатов (источник читается только на чтение).
    """
    config = ctx.config_loader(ctx.home)
    learning = getattr(config, "learning", None)
    imported: Optional[dict[str, Any]] = None
    if import_cards or path:
        imported = import_practices(
            ctx.home,
            practices_dir=getattr(learning, "practices_dir", None) if path is None else None,
            path=path,
            max_per_day=getattr(learning, "max_candidates_per_day", 3),
        )
    items = list_candidates(ctx.home)
    rows = [
        {
            "id": item.get("id"),
            "kind": item.get("kind"),
            "name": item.get("name"),
            "status": item.get("status"),
            "seen_count": item.get("seen_count", 1),
            "signals": item.get("signals", {}),
            "source": item.get("source", {}),
            "created": item.get("created"),
        }
        for item in items
    ]
    if rows:
        text = "\n".join(
            f"{row['id']}  [{row['kind']}/{row['status']}]  {row['name']}  "
            f"seen={row['seen_count']}"
            for row in rows
        )
    else:
        text = "Кандидатов нет."
    if imported is not None:
        text = "\n".join(
            [
                text,
                f"Импорт практик: {imported.get('source') or '—'}; "
                f"карточек {imported.get('cards', 0)}, пропущено "
                f"{imported.get('skipped', 0)}, создано {imported.get('created', 0)}"
                + (f" ({imported['reason']})" if imported.get("reason") else ""),
            ]
        )
    return Result(
        data={
            "candidates": rows,
            "count": len(rows),
            "candidates_today": candidates_today(ctx.home),
            "imported": imported,
        },
        text=text,
    )


def skills_curate(ctx: Context, *, apply: bool = False) -> Result:
    """Показать (по умолчанию) или применить архив устаревших навыков агента."""
    root = ctx.home / SKILLS_DIR
    counters = skill_metrics.load(root)
    skills = discover_skills([SkillStore(root, provenance="user")], metrics=counters)
    curator = Curator(root)
    now_ts = time.time()
    stale = [skill.name for skill in skills if curator.is_stale(skill, counters, now_ts)]
    archived = curator.run(skills) if apply else []
    data = {
        "applied": bool(apply),
        "count": len(stale),
        "stale": stale,
        "archived": archived,
        "archive_dir": str(curator.archive_dir),
        "metrics": str(skill_metrics.metrics_path(root)),
    }
    if not skills:
        text = "Навыков нет."
    elif not stale:
        text = "Устаревших навыков нет."
    elif apply:
        text = "Архивировано: " + (", ".join(archived) or "—")
    else:
        text = "Будут архивированы (dry-run, добавьте --apply): " + ", ".join(stale)
    return Result(data=data, text=text)


def skills_promote(ctx: Context, candidate_id: str) -> Result:
    """Опубликовать кандидата как навык профиля (единственный путь публикации)."""
    try:
        info = promote_candidate(ctx.home, candidate_id)
    except CandidateError as exc:
        raise CliError(str(exc), EXIT_USAGE) from exc
    data = {
        "candidate_id": info["candidate_id"],
        "skill": info["name"],
        "category": info["category"],
        "path": info["path"],
        "generation": info["generation"],
    }
    text = (
        f"Навык {info['name']} опубликован: {info['path']} "
        f"(generation {info['generation']})"
    )
    return Result(data=data, text=text)


def providers_list(ctx: Context) -> Result:
    """Перечислить провайдеры моделей из реестра."""
    registry = ctx.registry_factory()
    registry.discover()
    profiles = sorted(registry.list(), key=lambda p: p.name)
    rows = [
        {
            "name": p.name,
            "display_name": p.display_name,
            "api_mode": p.api_mode,
            "aliases": list(p.aliases),
            "env_vars": list(p.env_vars),
            "base_url": p.base_url,
        }
        for p in profiles
    ]
    if rows:
        text = "\n".join(
            f"{r['name']}  [{r['api_mode']}]  ключ: {', '.join(r['env_vars']) or '—'}"
            for r in rows
        )
    else:
        text = "Провайдеров не найдено."
    return Result(data={"providers": rows, "count": len(rows)}, text=text)


def providers_health(ctx: Context) -> Result:
    """Состояние кулдаунов и нерабочих ключей (``state/health.json``, без сети)."""
    path = Path(ctx.home) / STATE_DIR / HEALTH_FILENAME
    state = HealthState(path=path, persist=False)
    providers = {
        name: record.to_dict() for name, record in sorted(state.providers.items())
    }
    data = {
        "version": state.version,
        "updated_at": state.updated_at,
        "providers": providers,
    }
    lines: list[str] = []
    if not providers:
        lines.append("Состояние провайдеров пусто.")
    for name, record in sorted(providers.items()):
        cooldown = record.get("cooldown_until")
        cooldown_text = f" cooldown_until={cooldown}" if cooldown is not None else ""
        lines.append(
            f"{name}: {record.get('state')} failures={record.get('failures', 0)}"
            f" last_category={record.get('last_category')}{cooldown_text}"
        )
        for key_id, key_info in sorted((record.get("keys") or {}).items()):
            key_cooldown = key_info.get("cooldown_until")
            key_cooldown_text = (
                f" cooldown_until={key_cooldown}" if key_cooldown is not None else ""
            )
            lines.append(
                f"  {key_id}: {key_info.get('state')}"
                f" failures={key_info.get('failures', 0)}"
                f" last_category={key_info.get('last_category')}{key_cooldown_text}"
            )
    return Result(data=data, text="\n".join(lines))


def _resolve_trace_file(ctx: Context, session_id: str) -> Optional[Path]:
    """Найти файл трассы по сессии/ходу (``<id>.jsonl`` или ``turn-<id>.jsonl``)."""
    traces_dir = Path(ctx.home) / TRACES_DIR
    raw = str(session_id or "").strip()
    if not raw:
        return None
    safe = Path(raw).name
    if safe.endswith(".jsonl"):
        candidates = [traces_dir / safe]
    else:
        candidates = [
            traces_dir / f"{safe}.jsonl",
            traces_dir / f"turn-{safe}.jsonl",
        ]
    for candidate in candidates:
        if candidate.exists() and candidate.is_file():
            return candidate
    return None


def trace_show(
    ctx: Context,
    session_id: str,
    *,
    event_type: Optional[str] = None,
    turn_id: Optional[str] = None,
) -> Result:
    """Читаемая хронология трассы (локально, без сети и ключа)."""
    path = _resolve_trace_file(ctx, session_id)
    if path is None:
        raise CliError(f"трасса не найдена: {session_id}", EXIT_USAGE)
    try:
        events = read_events(path, event_type=event_type, turn_id=turn_id)
    except (TraceVersionError, TraceValidationError, OSError, ValueError) as exc:
        raise CliError(f"трасса {session_id!r} не прочитана: {exc}", EXIT_USAGE)
    data = {
        "session": session_id,
        "trace_path": str(path),
        "events": events,
        "count": len(events),
    }
    lines: list[str] = []
    for event in events:
        seq = event.get("seq")
        event_name = event.get("type")
        ts = event.get("ts")
        lines.append(f"{seq}  {event_name}  {ts}")
    return Result(data=data, text="\n".join(lines))


def trace_export(ctx: Context, session_id: str, *, format: str = "md") -> Result:
    """Выгрузить трассу в ``md`` или ``jsonl`` (локально, без сети и ключа)."""
    path = _resolve_trace_file(ctx, session_id)
    if path is None:
        raise CliError(f"трасса не найдена: {session_id}", EXIT_USAGE)
    fmt = (format or "md").strip().lower()
    if fmt not in ("md", "jsonl"):
        raise CliError(
            f"неизвестный формат экспорта трассы {format!r}; допустимы md, jsonl",
            EXIT_USAGE,
        )
    try:
        content = export_trace(path, format=fmt)
    except (TraceVersionError, TraceValidationError, OSError, ValueError) as exc:
        raise CliError(f"трасса {session_id!r} не выгружена: {exc}", EXIT_USAGE)
    return Result(
        data={
            "session": session_id,
            "trace_path": str(path),
            "format": fmt,
            "content": content,
        },
        text=content,
    )


def models_list(ctx: Context) -> Result:
    """Каталог моделей и маршрутов секции ``router`` (без сети и ключа)."""
    config = ctx.config_loader(ctx.home)
    registry = ctx.registry_factory()
    registry.discover()
    router_config = router_config_from_dict(
        getattr(config, "router", None), registry=registry
    )
    rows: list[dict[str, Any]] = []
    for name in sorted(router_config.models):
        spec = router_config.models[name]
        rows.append(
            {
                "name": name,
                "provider": spec.provider,
                "context_length": spec.context_length,
                "vision": spec.vision,
                "input_per_1k": spec.input_per_1k,
                "output_per_1k": spec.output_per_1k,
                "priced": price_of(spec) is not None,
                "max_tokens": spec.max_tokens,
                "temperature": spec.temperature,
                "reasoning_effort": spec.reasoning_effort,
            }
        )
    routes = {
        kind: list(chain) for kind, chain in sorted(router_config.routes.items())
    }
    data = {
        "enabled": router_config.enabled,
        "long_context_tokens": router_config.long_context_tokens,
        "fallback_on": list(router_config.fallback_on),
        "models": rows,
        "routes": routes,
        "budget": {
            "session_limit": router_config.budget.session_limit,
            "daily_limit": router_config.budget.daily_limit,
            "on_exhausted": router_config.budget.on_exhausted,
        },
    }
    lines = [
        f"router: {'включён' if router_config.enabled else 'выключен'} "
        f"(моделей {len(rows)})"
    ]
    if not rows:
        lines.append("модели не заданы")
    for row in rows:
        if row["priced"]:
            price_text = (
                f"{row['input_per_1k']:g}/{row['output_per_1k']:g} за 1k"
            )
        else:
            price_text = "цена не задана"
        lines.append(
            f"  {row['name']} — {row['provider']}; {price_text}; "
            f"vision={'да' if row['vision'] else 'нет'}"
        )
    for kind, chain in routes.items():
        lines.append(f"  маршрут {kind}: {' -> '.join(chain)}")
    return Result(data=data, text="\n".join(lines))


def models_route(
    ctx: Context,
    prompt: str,
    *,
    tools: bool = False,
    vision: bool = False,
    subagent: bool = False,
    tokens: Optional[int] = None,
) -> Result:
    """Показать решение роутера для промпта (без сети и ключа)."""
    config = ctx.config_loader(ctx.home)
    registry = ctx.registry_factory()
    registry.discover()
    router_config = router_config_from_dict(
        getattr(config, "router", None), registry=registry
    )
    if not router_config.enabled:
        # Предпросмотр маршрута полезен и до включения: секция уже настроена.
        router_config = replace(router_config, enabled=True)
    # Предпросмотр не применяет реальный дневной ledger: лимиты — признак
    # конфигурации (on_exhausted/no_price), файл не читается и не меняется.
    budget = CostBudget(
        session_limit=router_config.budget.session_limit,
        daily_limit=router_config.budget.daily_limit,
        on_exhausted=router_config.budget.on_exhausted,
        home=ctx.home,
        timezone=getattr(config, "timezone", None),
        ignore_ledger=True,
    )
    router = Router(
        router_config,
        registry,
        ctx.env,
        api_key_env=getattr(getattr(config, "model", None), "api_key_env", None),
        budget=budget,
    )
    request = TaskRequest(
        text=prompt,
        has_tools=bool(tools),
        has_vision=bool(vision),
        is_subagent=bool(subagent),
        context_chars=(max(0, int(tokens)) * 3 if tokens is not None else None),
    )
    try:
        decision = router.decide(request, require_keys=False)
    except RoutingError as exc:
        raise CliError(str(exc), EXIT_USAGE) from exc
    except BudgetExhaustedError as exc:
        raise CliError(str(exc), EXIT_RUNTIME) from exc
    data = decision.to_dict()
    data["budget"] = {
        "session_limit": router_config.budget.session_limit,
        "daily_limit": router_config.budget.daily_limit,
        "on_exhausted": router_config.budget.on_exhausted,
    }
    chain_text = (
        " -> ".join(f"{item['model']}({item['provider']})" for item in data["chain"])
        or "—"
    )
    text = (
        f"вид: {data['task_kind']}\n"
        f"модель: {data['model']}\n"
        f"провайдер: {data['provider']}\n"
        f"причина: {data['reason']}\n"
        f"цепочка: {chain_text}\n"
        f"бюджет: {router_config.budget.on_exhausted}"
    )
    if data["skipped"]:
        text += "\nпропущены: " + ", ".join(
            f"{item['model']} ({item['reason']})" for item in data["skipped"]
        )
    return Result(data=data, text=text)


def usage_report(ctx: Context) -> Result:
    """Дневной расход стоимости из ledger профиля (без сети и ключа)."""
    from prokop.timeutil import now as timeutil_now

    config = ctx.config_loader(ctx.home)
    today = timeutil_now(getattr(config, "timezone", None)).date().isoformat()
    path = cost_ledger_path(ctx.home)
    state = read_ledger(path)
    spent = float(state["spent"]) if state.get("date") == today else 0.0
    data: dict[str, Any] = {
        "date": today,
        "spent": spent,
        "ledger_path": str(path),
    }
    if state.get("date") and state.get("date") != today:
        data["ledger_date"] = state["date"]
    if path.exists():
        text = f"расход за {today}: {spent:g} ({path})"
    else:
        text = f"расход за {today}: 0 (ledger ещё не создан)"
    return Result(data=data, text=text)


def cron_list(ctx: Context) -> Result:
    """Перечислить задания планировщика."""
    store = ctx.job_store_factory(ctx.home)
    jobs = store.load()
    rows = [
        {
            "id": job.id,
            "name": job.name,
            "schedule": job.schedule.display if job.schedule else None,
            "next_run": job.next_run,
            "paused": job.paused,
            "target": job.delivery_target,
        }
        for job in jobs
    ]
    if rows:
        text = "\n".join(
            f"{r['id']}  {r['schedule'] or '—'}  следующий: {r['next_run'] or '—'}  {r['name']}"
            for r in rows
        )
    else:
        text = "Заданий нет."
    return Result(data={"jobs": rows, "count": len(rows)}, text=text)


def cron_add(
    ctx: Context,
    *,
    name: str,
    schedule: str,
    prompt: Optional[str] = None,
    script: Optional[str] = None,
    no_agent: bool = False,
    target: str = "локально",
) -> Result:
    """Создать задание планировщика."""
    try:
        spec = parse_schedule(schedule)
    except Exception as exc:  # noqa: BLE001 — текст разбора расписания
        raise CliError(f"не удалось разобрать расписание: {exc}") from exc

    job = Job(
        id=new_job_id(),
        name=name,
        prompt=prompt,
        script=script,
        no_agent=no_agent,
        schedule=spec,
        delivery_target=target,
    )
    try:
        validate_job(job)
    except Exception as exc:  # noqa: BLE001 — текст валидации задания
        raise CliError(str(exc)) from exc

    store = ctx.job_store_factory(ctx.home)
    try:
        add_job(store, job)
    except Exception as exc:  # noqa: BLE001 — ошибка магазина заданий
        raise CliError(str(exc)) from exc

    data = {
        "id": job.id,
        "name": job.name,
        "schedule": spec.display,
        "next_run": job.next_run,
        "target": job.delivery_target,
    }
    text = f"Задание создано: {job.id} ({spec.display}), следующий запуск {job.next_run}"
    return Result(data=data, text=text)


def cron_tick(ctx: Context) -> Result:
    """Исполнить наступившие задания (один тик)."""
    store = ctx.job_store_factory(ctx.home)
    ticker = ctx.ticker_factory(store, ctx.home)
    result = ticker.tick()
    data = {
        "executed": list(result.executed),
        "quiet": list(result.quiet),
        "errors": list(result.errors),
        "expired": list(result.expired),
        "deferred_agent": list(result.deferred_agent),
        "queued_orchestrate": list(result.queued_orchestrate),
        "orchestrated": dict(result.orchestrated),
        "store_error": result.store_error,
        "delivery_errors": list(result.delivery_errors),
        "delivery_pending": list(result.delivery_pending),
        "delivery_exhausted": list(result.delivery_exhausted),
        "interrupted": list(result.interrupted),
        "recovered": list(result.recovered),
        "warnings": list(result.warnings),
        "active": list(result.active),
        "stale_completions": list(result.stale_completions),
    }
    text = (
        f"исполнено: {len(data['executed'])}, тихо: {len(data['quiet'])}, "
        f"ошибок: {len(data['errors'])}, просрочено: {len(data['expired'])}, "
        f"отложено агенту: {len(data['deferred_agent'])}"
    )
    if result.store_error:
        text += f", ошибка магазина: {result.store_error}"
    if result.delivery_pending:
        text += f", доставка ожидает: {len(result.delivery_pending)}"
    if result.delivery_exhausted:
        text += f", повторы доставки прекращены: {len(result.delivery_exhausted)}"
    if result.recovered:
        text += f", восстановлено из outbox: {len(result.recovered)}"
    return Result(data=data, text=text)


# --- постоянная память ---------------------------------------------------


def memory_provider(ctx: Context) -> Optional[MemoryProvider]:
    """Внешний провайдер памяти профиля с учётом значения по умолчанию."""
    return build_default_provider(ctx.config_loader(ctx.home), ctx.home)


def _memory_provider_name(ctx: Context) -> str:
    return resolve_provider_name(ctx.config_loader(ctx.home))


def _file_memory(ctx: Context) -> Optional[FileMemoryProvider]:
    provider = memory_provider(ctx)
    return provider if isinstance(provider, FileMemoryProvider) else None


def _memory_unsupported(ctx: Context) -> Result:
    name = _memory_provider_name(ctx)
    return Result(
        data={"provider": name, "facts": [], "records": [], "count": 0},
        text=f"Память профиля не поддерживает перечисление фактов (провайдер: {name}).",
    )


def memory_list(ctx: Context) -> Result:
    """Перечислить факты постоянной памяти."""
    provider = _file_memory(ctx)
    if provider is None:
        return _memory_unsupported(ctx)

    facts = provider.facts()
    if facts:
        text = "\n".join(
            f"{record.get('key')} = {record.get('value')}  ({record.get('at') or '—'})"
            for record in facts
        )
    else:
        text = "Фактов в памяти нет."
    return Result(
        data={"provider": provider.name, "facts": facts, "count": len(facts)}, text=text
    )


def _search_journal_and_summaries(
    ctx: Context, query: str, *, limit: int
) -> dict[str, Any]:
    """Дополнительный поиск по журналу и саммари ``state.db`` (без создания БД)."""
    supplement: dict[str, Any] = {
        "journal": [],
        "summaries": [],
        "journal_count": 0,
    }
    db_path = database_path(ctx.home)
    if not db_path.exists() or not str(query or "").strip():
        return supplement
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        try:
            journal = search_journal(conn, query, limit=limit)
        except sqlite3.Error as exc:
            log.warning("Поиск по журналу не удался: %s", exc)
            journal = []
        try:
            summaries = search_summaries(conn, query, limit=limit)
        except sqlite3.Error as exc:
            log.warning("Поиск по саммари не удался: %s", exc)
            summaries = []
    finally:
        conn.close()
    supplement["journal"] = journal
    supplement["summaries"] = summaries
    supplement["journal_count"] = len(journal)
    return supplement


def memory_search(ctx: Context, query: str, *, limit: int = 10) -> Result:
    """Найти записи в постоянной памяти, журнале ходов и саммари сессий."""
    provider = _file_memory(ctx)
    if provider is None:
        return _memory_unsupported(ctx)

    records = provider.search(query, limit=limit)
    supplement = _search_journal_and_summaries(ctx, query, limit=limit)
    blocks: list[str] = []
    if records:
        blocks.append(
            "\n".join(
                f"{record.get('kind')}: "
                f"{str(record.get('key')) + ' = ' if record.get('key') else ''}"
                f"{record.get('value')}"
                for record in records
            )
        )
    if supplement["journal"]:
        blocks.append(
            "Журнал ходов:\n"
            + "\n".join(
                f"- {hit.get('session_id')} [{hit.get('role')}]: "
                f"{hit.get('snippet')}"
                for hit in supplement["journal"]
            )
        )
    if supplement["summaries"]:
        blocks.append(
            "Саммари сессий:\n"
            + "\n".join(
                f"- {hit.get('session_id')}: "
                f"{str(hit.get('summary') or '')[:200]}"
                for hit in supplement["summaries"]
            )
        )
    text = "\n\n".join(blocks) if blocks else "Совпадений нет."
    return Result(
        data={
            "provider": provider.name,
            "query": query,
            "records": records,
            "count": len(records),
            "journal": supplement["journal"],
            "journal_count": supplement["journal_count"],
            "summaries": supplement["summaries"],
        },
        text=text,
    )


def _resolve_source_key(
    store: SourceStore, target: str, *, platform: Optional[str] = None
) -> Optional[str]:
    """Ключ источника из ``source_key`` или ``chat_id`` (без записи в БД)."""
    text = str(target or "").strip()
    if not text:
        return None
    try:
        parse_source_key(text)
        return text
    except ValueError:
        pass
    row = store.find_source(text, platform=platform)
    if row and row.get("source_key"):
        return str(row["source_key"])
    return None


def memory_forget(
    ctx: Context,
    key: str,
    *,
    all: bool = False,
    source: Optional[str] = None,
    platform: Optional[str] = None,
    purge: bool = False,
) -> Result:
    """Удалить факт из постоянной памяти (``all=True`` — всю память профиля).

    Забывание сквозное: JSONL, индекс памяти и полнотекстовые индексы
    сообщений в ``state.db`` (см. :func:`prokop.memory.resolver.forget`).
    ``source`` — забыть один источник (``source_key`` или ``chat_id``):
    источник/участники/события/заметки, журнал/саммари/мета и scoped-факты.
    ``all=True`` сохраняет W2-семантику ``removed`` и дополнительно чистит
    ``message_meta``/``session_summaries``/``sources.db``; ``purge`` физически
    удаляет журнальные сообщения.
    """
    provider = _file_memory(ctx)
    if provider is None:
        return _memory_unsupported(ctx)

    if source:
        source_store = SourceStore(sources_database_path(ctx.home))
        try:
            source_key = _resolve_source_key(
                source_store, source, platform=platform
            )
            if not source_key:
                removed_zeros = {
                    "jsonl": 0,
                    "index": 0,
                    "messages": 0,
                    "meta": 0,
                    "summaries": 0,
                    "sources": 0,
                    "participants": 0,
                    "events": 0,
                    "notes": 0,
                }
                return Result(
                    data={
                        "provider": provider.name,
                        "mode": provider.retrieval,
                        "source": source,
                        "source_key": None,
                        "found": False,
                        "removed": removed_zeros,
                        "removed_total": 0,
                    },
                    text=f"Источник {source!r} не найден.",
                )
            source_removed = source_store.forget_source(source_key)
        finally:
            source_store.close()
        journal_removed = provider.forget_source(source_key)
        removed = {
            "jsonl": int(journal_removed.get("jsonl") or 0),
            "index": int(journal_removed.get("index") or 0),
            "messages": int(journal_removed.get("messages") or 0),
            "meta": int(journal_removed.get("meta") or 0),
            "summaries": int(journal_removed.get("summaries") or 0),
            "sources": int(source_removed.get("sources") or 0),
            "participants": int(source_removed.get("participants") or 0),
            "events": int(source_removed.get("events") or 0),
            "notes": int(source_removed.get("notes") or 0),
        }
        total = sum(removed.values())
        data = {
            "provider": provider.name,
            "mode": provider.retrieval,
            "source": source,
            "source_key": source_key,
            "found": True,
            "removed": removed,
            "removed_total": total,
        }
        text = (
            f"Источник {source_key} забыт: "
            f"jsonl {removed['jsonl']}, индекс {removed['index']}, "
            f"сообщений {removed['messages']}, мета {removed['meta']}, "
            f"саммари {removed['summaries']}, источников {removed['sources']}, "
            f"участников {removed['participants']}, событий {removed['events']}, "
            f"заметок {removed['notes']}."
        )
        return Result(data=data, text=text)

    report = provider.forget_report(key, all=all)
    removed = {
        "jsonl": report.jsonl,
        "index": report.index,
        "messages": report.messages,
    }
    cleaned: dict[str, int] = {
        "meta": 0,
        "summaries": 0,
        "journal_messages": 0,
        "sources": 0,
        "participants": 0,
        "events": 0,
        "notes": 0,
    }
    if all:
        if database_path(ctx.home).exists():
            store = ctx.session_store_factory(ctx.home)
            try:
                journal_counts = store.delete_all_journal(purge=bool(purge))
            finally:
                store.close()
            cleaned["meta"] = int(journal_counts.get("meta") or 0)
            cleaned["summaries"] = int(journal_counts.get("summaries") or 0)
            cleaned["journal_messages"] = int(journal_counts.get("messages") or 0)
        source_store = SourceStore(sources_database_path(ctx.home))
        try:
            sources_removed = source_store.forget_all()
        finally:
            source_store.close()
        cleaned["sources"] = int(sources_removed.get("sources") or 0)
        cleaned["participants"] = int(sources_removed.get("participants") or 0)
        cleaned["events"] = int(sources_removed.get("events") or 0)
        cleaned["notes"] = int(sources_removed.get("notes") or 0)
    data = {
        "provider": provider.name,
        "mode": provider.retrieval,
        "key": key,
        "all": bool(all),
        "purge": bool(purge),
        "removed": removed,
        "removed_total": report.total,
        "cleaned": cleaned,
    }
    if all:
        text = (
            "Память очищена: "
            f"jsonl {report.jsonl}, индекс {report.index}, "
            f"сообщения {report.messages}."
        )
        if any(cleaned.values()):
            text += (
                f" Журнал: мета {cleaned['meta']}, саммари {cleaned['summaries']}, "
                f"сообщений {cleaned['journal_messages']}; "
                f"источников {cleaned['sources']}."
            )
    elif report.total:
        text = (
            f"Факт {key!r} удалён: "
            f"jsonl {report.jsonl}, индекс {report.index}, "
            f"сообщения {report.messages}."
        )
    else:
        text = f"Факт {key!r} не найден."
    return Result(data=data, text=text)


def memory_sources_list(
    ctx: Context, *, platform: Optional[str] = None
) -> Result:
    """Перечислить источники памяти (``sources.db``) без создания БД."""
    config = ctx.config_loader(ctx.home)
    sources_cfg = _memory_sources(config)
    memory = SourceMemory(
        SourceStore(sources_database_path(ctx.home)), config=sources_cfg
    )
    try:
        rows = memory.list_sources(platform=platform)
        counts = {
            str(row.get("source_key")): memory.store.count_participants(
                str(row.get("source_key"))
            )
            for row in rows
        }
    finally:
        memory.store.close()
    items: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["participants_count"] = counts.get(str(row.get("source_key")), 0)
        items.append(item)
    if items:
        text = "\n".join(
            f"{item.get('source_key')}  "
            f"{item.get('title') or item.get('username') or '—'}  "
            f"сообщений {item.get('message_count') or 0}  "
            f"участников {item.get('participants_count', 0)}"
            for item in items
        )
    else:
        text = "Источников нет."
    return Result(
        data={"sources": items, "count": len(items)}, text=text
    )


def memory_sources_show(
    ctx: Context, target: str, *, platform: Optional[str] = None
) -> Result:
    """Показать источник (карточку, участников, заметки, события)."""
    config = ctx.config_loader(ctx.home)
    sources_cfg = _memory_sources(config)
    store = SourceStore(sources_database_path(ctx.home))
    memory = SourceMemory(store, config=sources_cfg)
    try:
        key = _resolve_source_key(store, target, platform=platform)
        source = memory.get_source(key) if key else None
        found = source is not None
        participants = memory.participants(key) if key else []
        notes = memory.notes(key) if key else []
        events = memory.events(key) if key else []
        card = (
            memory.render_card(
                key, max_chars=sources_cfg.prompt_budget_chars
            )
            if key and found
            else ""
        )
    finally:
        store.close()
    data = {
        "found": found,
        "target": target,
        "source_key": key if found else None,
        "source": source,
        "card": card,
        "participants": participants,
        "notes": notes,
        "events": events,
        "counts": {
            "participants": len(participants),
            "notes": len(notes),
            "events": len(events),
        },
    }
    if not found:
        return Result(
            data=data, text=f"Источник {target!r} не найден."
        )
    lines = [card or f"Источник: {key}"]
    lines.append(f"Участники ({len(participants)}):")
    for row in participants:
        label = row.get("name") or row.get("username") or row.get("user_id")
        lines.append(
            f"- {label} ({row.get('user_id')}; "
            f"сообщений {row.get('message_count') or 0})"
        )
    lines.append(f"Заметки ({len(notes)}):")
    for note in notes:
        lines.append(f"- {note.get('key')}: {note.get('value')}")
    lines.append(f"События ({len(events)}):")
    for event in events:
        detail = event.get("detail")
        lines.append(
            f"- {event.get('at')} {event.get('event')}"
            + (f": {detail}" if detail else "")
        )
    return Result(data=data, text="\n".join(lines))


def memory_sources_note(
    ctx: Context,
    target: str,
    key: str,
    value: str,
    *,
    platform: Optional[str] = None,
) -> Result:
    """Сохранить заметку об источнике (значение редактируется)."""
    config = ctx.config_loader(ctx.home)
    sources_cfg = _memory_sources(config)
    store = SourceStore(sources_database_path(ctx.home))
    memory = SourceMemory(store, config=sources_cfg)
    try:
        source_key = _resolve_source_key(store, target, platform=platform)
        if not source_key:
            raise CliError(
                f"источник {target!r} не найден: укажите source_key или "
                "chat_id известного источника",
                EXIT_USAGE,
            )
        note = memory.set_note(source_key, key, value)
        if note is None:
            raise CliError("пустой ключ или значение заметки", EXIT_USAGE)
    finally:
        store.close()
    data = {"ok": True, "source_key": source_key, "note": note}
    text = (
        f"Заметка сохранена: {source_key} / {note.get('key')} = "
        f"{note.get('value')}"
    )
    return Result(data=data, text=text)


# --- политики безопасности -----------------------------------------------


def security_policy(ctx: Context) -> SecurityPolicy:
    """Политика безопасности профиля по его конфигурации."""
    return SecurityPolicy.from_config(ctx.config_loader(ctx.home).security)


def audit_for(ctx: Context, policy: Optional[SecurityPolicy] = None) -> AuditLog:
    """Журнал решений профиля (в каталоге логов профиля)."""
    active = policy or security_policy(ctx)
    return AuditLog(
        home=ctx.home,
        enabled=active.audit_enabled,
        max_bytes=active.audit_max_bytes,
        backup_count=active.audit_backup_count,
    )


def security_show(ctx: Context) -> Result:
    """Показать действующие правила и границы слоя."""
    policy = security_policy(ctx)
    lines = [
        "Команды:",
        f"  запрет:   {', '.join(policy.command_deny) or '—'}",
        f"  разрешено: {', '.join(policy.command_allow) or '—'}",
        "Пути:",
        f"  запрет:   {', '.join(policy.path_deny) or '—'}",
        f"  разрешено: {', '.join(policy.path_allow) or '—'}",
        f"Аудит: {'включён' if policy.audit_enabled else 'выключен'}",
        f"  ротация: до {policy.audit_max_bytes} Б, копий: {policy.audit_backup_count}",
        "",
        SCOPE_NOTICE,
    ]
    return Result(data=policy.describe(), text="\n".join(lines))


def security_check(ctx: Context, command: str) -> Result:
    """Проверить решение по команде, не выполняя её."""
    policy = security_policy(ctx)
    decision = policy.check_command(command)
    audit_for(ctx, policy).record(decision, source="cli:security-check")
    text = f"{decision.decision.value}: {decision.reason}"
    if decision.label:
        text += f" ({decision.label})"
    return Result(data=decision.to_dict(), text=text)


def security_audit(ctx: Context, *, limit: int = DEFAULT_TAIL) -> Result:
    """Показать последние решения из журнала (включая архивные копии)."""
    audit = audit_for(ctx)
    rows = audit.tail(limit)
    dropped = audit.failure_stats()
    if rows:
        text = "\n".join(
            f"{r.get('at')}  {r.get('decision')}  {r.get('kind')}: "
            f"{r.get('subject')} — {r.get('reason')}"
            for r in rows
        )
    else:
        text = "Записей нет."
    if dropped.get("count"):
        text += (
            f"\nВнимание: пропущено записей аудита: {dropped['count']}"
            f" (последняя ошибка: {dropped.get('last_error') or 'неизвестно'})"
        )
    return Result(
        data={"records": rows, "count": len(rows), "dropped": dropped},
        text=text,
    )


# --- снимки состояния ----------------------------------------------------


def checkpoint_store(ctx: Context) -> CheckpointStore:
    """Хранилище снимков профиля: конфигурация + политика путей."""
    config = ctx.config_loader(ctx.home)
    policy = SecurityPolicy.from_config(config.security)
    audit = audit_for(ctx, policy)

    def guard(path: str) -> Optional[str]:
        decision = policy.check_path(path)
        audit.record(decision, source="checkpoints")
        return None if decision.decision is Decision.ALLOW else decision.reason

    return CheckpointStore.from_config(ctx.home, config.checkpoints, path_guard=guard)


def checkpoints_list(ctx: Context) -> Result:
    """Перечислить снимки профиля."""
    rows = checkpoint_store(ctx).list()
    if rows:
        text = "\n".join(
            f"{r.get('id')}  {r.get('created_at') or '—'}  "
            f"{r.get('files') or 0} файл(ов)  {r.get('bytes') or 0} Б  "
            f"{r.get('label') or ''}".rstrip()
            for r in rows
        )
    else:
        text = "Снимков нет."
    return Result(data={"snapshots": rows, "count": len(rows)}, text=text)


def checkpoints_create(
    ctx: Context,
    paths: list[str],
    *,
    label: Optional[str] = None,
) -> Result:
    """Создать снимок указанных путей."""
    store = checkpoint_store(ctx)
    try:
        snapshot = store.create(paths, label=label or "")
    except CheckpointError as exc:
        raise CliError(str(exc)) from exc

    data = {"snapshot": snapshot.summary()}
    text = (
        f"Снимок создан: {snapshot.id} — записей {len(snapshot.entries)}, "
        f"файлов {snapshot.files}"
    )
    if snapshot.skipped:
        text += f", пропущено {len(snapshot.skipped)}"
    return Result(data=data, text=text)


def checkpoints_restore(
    ctx: Context,
    checkpoint_id: str,
    *,
    remove_extra: bool = False,
) -> Result:
    """Восстановить состояние из снимка."""
    store = checkpoint_store(ctx)
    try:
        report = store.restore(checkpoint_id, remove_extra=remove_extra)
    except CheckpointError as exc:
        raise CliError(str(exc)) from exc

    text = (
        f"Восстановлено: {len(report.restored)}, удалено: {len(report.removed)}, "
        f"ошибок: {len(report.errors)}"
    )
    if report.safety_id:
        text += f"\nстраховочный снимок: {report.safety_id}"
    return Result(data=report.to_dict(), text=text)


def checkpoints_prune(ctx: Context, *, keep: Optional[int] = None) -> Result:
    """Удалить старые снимки, оставив последние."""
    removed = checkpoint_store(ctx).prune(keep)
    return Result(data={"removed": removed}, text=f"Удалено снимков: {len(removed)}")


# --- внешние MCP-серверы -------------------------------------------------


def mcp_servers(ctx: Context) -> dict[str, McpServerConfig]:
    """Настроенные MCP-серверы профиля."""
    return parse_servers(ctx.config_loader(ctx.home).mcp)


def _require_server(ctx: Context, name: str) -> McpServerConfig:
    servers = mcp_servers(ctx)
    server = servers.get(name)
    if server is None:
        known = ", ".join(sorted(servers)) or "—"
        raise CliError(f"MCP-сервер {name!r} не найден в конфигурации. Настроены: {known}")
    return server


async def _with_client(server: McpServerConfig, action: Callable[[McpClient], Any]) -> Any:
    """Поднять сервер, выполнить действие, закрыть процесс."""
    client = McpClient(
        server.name,
        server.command,
        env=server.env,
        cwd=server.cwd,
        timeout=server.timeout,
    )
    try:
        await client.start()
        await client.initialize()
        return await action(client)
    finally:
        await client.close()


def mcp_list(ctx: Context) -> Result:
    """Перечислить настроенные MCP-серверы."""
    servers = mcp_servers(ctx)
    rows = [
        {
            "name": s.name,
            "command": list(s.command),
            "enabled": s.enabled,
            "timeout": s.timeout,
        }
        for s in sorted(servers.values(), key=lambda s: s.name)
    ]
    if rows:
        text = "\n".join(
            f"{'вкл ' if r['enabled'] else 'выкл'}  {r['name']}  {' '.join(r['command'])}"
            for r in rows
        )
    else:
        text = "MCP-серверы не настроены."
    return Result(data={"servers": rows, "count": len(rows)}, text=text)


def mcp_tools(ctx: Context, server_name: str) -> Result:
    """Перечислить инструменты MCP-сервера."""
    server = _require_server(ctx, server_name)
    tools = asyncio.run(_with_client(server, lambda client: client.list_tools()))
    rows = [
        {
            "name": tool.name,
            "registry_name": tool_name(server.name, tool.name),
            "description": tool.description,
        }
        for tool in tools
    ]
    if rows:
        text = "\n".join(
            f"{r['name']}  →  {r['registry_name']}  {r['description']}" for r in rows
        )
    else:
        text = f"Сервер {server.name}: инструментов нет."
    return Result(data={"server": server.name, "tools": rows, "count": len(rows)}, text=text)


def _parse_call_args(raw: Optional[str]) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise CliError(f"--args не является валидным JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise CliError("--args должен быть JSON-объектом")
    return data


def mcp_call(
    ctx: Context,
    server_name: str,
    tool: str,
    raw_args: Optional[str] = None,
) -> Result:
    """Вызвать инструмент MCP-сервера."""
    server = _require_server(ctx, server_name)
    arguments = _parse_call_args(raw_args)
    raw = asyncio.run(_with_client(server, lambda client: client.call_tool(tool, arguments)))
    payload: Any
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        payload = raw

    if isinstance(payload, dict) and payload.get("isError"):
        raise CliError(
            str(payload.get("error") or f"инструмент {tool} вернул ошибку"),
            EXIT_RUNTIME,
        )

    if isinstance(payload, dict) and isinstance(payload.get("content"), list):
        text = "\n".join(str(part) for part in payload["content"])
    elif isinstance(payload, str):
        text = payload
    else:
        text = json.dumps(payload, ensure_ascii=False, default=str)

    data = {"server": server.name, "tool": tool, "result": payload}
    return Result(data=data, text=text)


def tui_command(
    ctx: Context,
    *,
    provider: Optional[str] = None,
    model: Optional[str] = None,
) -> Result:
    """Запустить интерактивный терминальный интерфейс.

    Импорт `prokop.tui.app` ленивый: `prompt_toolkit` — опциональная
    зависимость (extra ``tui``), и её отсутствие не должно ломать импорт CLI.
    """
    from prokop.tui.app import run_tui

    run_tui(ctx, provider=provider, model=model)
    return Result(data={"tui": True}, text="")


def _transport_usage(transport: Any) -> Optional[dict[str, Any]]:
    """Снимок ``usage`` транспорта хода (``None``, если транспорт его не даёт)."""
    snapshot_fn = getattr(transport, "usage_snapshot", None)
    if not callable(snapshot_fn):
        return None
    try:
        snapshot = snapshot_fn()
    except Exception:  # noqa: BLE001 — снимок не отменяет ход
        return None
    return snapshot if isinstance(snapshot, dict) else None


def _record_turn_usage(
    ctx: Context,
    model_name: str,
    result: Any,
    *,
    usage_snapshot: Optional[dict[str, Any]] = None,
    task_kind: Optional[str] = None,
    session_id: Optional[str] = None,
    source: Optional[str] = None,
) -> None:
    """Записать usage хода в хранилище сессий.

    Недоступность store (например, в урезанном контексте) не должна
    ронять команду: молча пропускаем запись. При ``usage.models`` роутера
    пишется строка на модель с ``task=task_kind``; без роутера — прежняя
    одна строка по модели хода. ``session_id`` — писать usage в уже
    созданную сессию хода (журнал включён), иначе создаётся новая (0.18.1).
    """
    store = None
    try:
        store = ctx.session_store_factory(ctx.home)
        if session_id:
            store.ensure_session(
                session_id, source=source or "cli", model=model_name
            )
            target_session = session_id
        else:
            target_session = store.create_session(source="cli", model=model_name)
        models_usage = (usage_snapshot or {}).get("models") or {}
        if models_usage:
            for name, stats in models_usage.items():
                store.record_usage(
                    target_session,
                    name,
                    tokens_in=int(stats.get("tokens_in", 0) or 0),
                    tokens_out=int(stats.get("tokens_out", 0) or 0),
                    task=task_kind,
                )
        else:
            store.record_usage(
                target_session,
                model_name,
                tokens_in=int(getattr(result, "tokens_in", 0) or 0),
                tokens_out=int(getattr(result, "tokens_out", 0) or 0),
            )
        store.end_session(target_session)
    except Exception:  # noqa: BLE001 — учёт usage не роняет ход
        pass
    finally:
        close_fn = getattr(store, "close", None) if store is not None else None
        if close_fn is not None:
            try:
                close_fn()
            except Exception:  # noqa: BLE001 — закрытие не роняет команду
                pass


def turn(
    ctx: Context,
    prompt: str,
    *,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    gate: Optional[bool] = None,
) -> Result:
    """Один ход агента через модель из конфигурации профиля.

    ``gate``: ``True`` — включить паузы на подтверждение независимо от
    конфигурации, ``False`` — выключить, ``None`` — как в ``gates.enabled``.
    При паузе ход персистится и возвращается результат с кодом
    :data:`EXIT_PAUSED`.

    При включённом делегировании после ответа ждёт дерево не дольше
    ``tree_wall_seconds`` и доставляет не больше ``delivery_max_turns`` ходов со
    сводками, затем отменяет оставшихся детей (``STOPPED``) — без сирот.
    """
    return asyncio.run(_turn_async(ctx, prompt, provider=provider, model=model, gate=gate))


def _gate_section(config: Config, gate: Optional[bool]) -> Any:
    """Секция ``gates`` с учётом флага команды (``None`` — как в конфиге)."""
    section = getattr(config, "gates", None)
    from prokop.config import GatesConfig

    base = section if isinstance(section, GatesConfig) else GatesConfig()
    if gate is None:
        return base
    return GatesConfig(
        enabled=bool(gate),
        tools=list(base.tools),
        pause_on=list(base.pause_on),
    )


def _gates_effective(config: Config, gate: Optional[bool]) -> bool:
    """Включать ли гейты: флаг команды важнее секции ``gates.enabled``."""
    return bool(_gate_section(config, gate).enabled)


def _journal_hook(run_store: Optional[RunStore], run_id: Optional[str]) -> Optional[Callable[..., Any]]:
    """Хук журнала прогона для хода (``None`` — журнал выключен)."""
    if run_store is None or run_id is None:
        return None
    return lambda event_type, **fields: run_store.append(run_id, event_type, **fields)


def _gate_runtime(
    ctx: Context,
    config: Config,
    store: SessionStore,
    gate_store: Optional[GateStore] = None,
    section: Any = None,
) -> GateRuntime:
    """Рантайм гейтов профиля: политика и журнал берутся из контекста, не из env."""
    policy = security_policy(ctx)
    return GateRuntime(
        gate_store if gate_store is not None else ctx.gate_store_factory(store),
        section if section is not None else getattr(config, "gates", None),
        audit=audit_for(ctx, policy),
        policy=policy,
    )


def _gate_question(gate: Optional[dict[str, Any]]) -> str:
    """Текст вопроса человеку по записи гейта."""
    if not gate:
        return "требуется подтверждение"
    parts = [gate.get("label") or gate.get("tool_name") or "подтверждение"]
    subject = gate.get("subject")
    if subject:
        parts.append(f"предмет: {subject}")
    reason = gate.get("reason")
    if reason:
        parts.append(f"причина: {reason}")
    return "\n".join(parts)


async def _turn_async(
    ctx: Context,
    prompt: str,
    *,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    gate: Optional[bool] = None,
    budgets: Any = None,
    source: str = "cli",
) -> Result:
    """Тело одноразового хода: ход, доставка дерева, отчёт.

    ``budgets`` (``Budgets``) и ``source`` (``"cli"`` / ``"task"``) —
    аддитивные параметры Task Engine: передаются в ``run_turn_once``; без них
    поведение прежнее.
    """
    config = ctx.config_loader(ctx.home)
    trace_cfg = trace_config_from_dict(getattr(config, "trace", None))
    sessions_enabled = bool(_memory_sessions(config).enabled)
    hooks_dispatcher, hooks_cfg = _cli_hooks(config)
    health_state = _new_cli_health_state(ctx, config)
    target = resolve_turn_target(
        ctx,
        config,
        provider=provider,
        model=model,
        request=_turn_request(config, prompt),
        health=health_state,
    )
    profile, api_key, model_name = target.profile, target.api_key, target.model_name
    gated = _gates_effective(config, gate)
    store: Optional[SessionStore] = None
    run_store: Optional[RunStore] = None
    gate_store: Optional[GateStore] = None
    run_id: Optional[str] = None
    session_id: Optional[str] = None
    turn_id: Optional[str] = None
    gate_runtime: Optional[GateRuntime] = None
    journal: Optional[Callable[..., Any]] = None
    trace_writer: Optional[TraceWriter] = None
    trace_path_fallback: Optional[str] = None
    try:
        if gated:
            if turn_id is None:
                turn_id = uuid4().hex
            store = ctx.session_store_factory(ctx.home)
            session_id = store.create_session(
                source=source or "cli", model=model_name
            )
            runs_enabled = bool(getattr(getattr(config, "runs", None), "enabled", True))
            if runs_enabled:
                run_store = ctx.run_store_factory(ctx.home, store)
                run_id = run_store.start(turn_id, session_id)
            gate_store = ctx.gate_store_factory(store)
            gate_runtime = _gate_runtime(
                ctx, config, store, gate_store, _gate_section(config, gate)
            )
            journal = _journal_hook(run_store, run_id)

        if sessions_enabled:
            generated_session = session_id is None
            try:
                if store is None:
                    store = ctx.session_store_factory(ctx.home)
                if session_id is None:
                    session_id = uuid4().hex
                store.ensure_session(
                    session_id, source=source or "cli", model=model_name
                )
            except Exception as exc:  # noqa: BLE001 — журнал не роняет ход
                log.warning("Сессия журнала не создана (%s)", type(exc).__name__)
                if generated_session:
                    session_id = None

        if trace_cfg.enabled:
            trace_writer, _, trace_turn_id = _prepare_trace_writer(
                ctx, config, session_id=session_id, turn_id=turn_id
            )
            if trace_turn_id is not None and turn_id is None:
                turn_id = trace_turn_id
            if trace_writer is not None:
                trace_path_fallback = str(trace_writer.path)

        result = await run_turn_once(
            ctx,
            profile,
            api_key,
            model_name,
            prompt,
            gate=gate_runtime,
            journal=journal,
            turn_id=turn_id,
            session_id=session_id,
            transport=target.transport,
            route_info=target.route_info,
            routing=target.routing,
            trace_writer=trace_writer,
            hooks=hooks_dispatcher,
            health=health_state,
            budgets=budgets,
            source=source,
        )
        usage_snapshot = (
            _transport_usage(target.transport) if target.route_info is not None else None
        )
        runtime = getattr(result, "session_runtime", None)
        delivered: list[Any] = []
        if runtime is not None:
            history = list(getattr(result, "messages", None) or [])
            try:
                if not getattr(result, "paused", False):
                    delivered = await _deliver_tree(
                        ctx,
                        runtime,
                        profile,
                        api_key,
                        model_name,
                        history,
                        target=target,
                        trace_writer=trace_writer,
                        hooks=hooks_dispatcher,
                        session_id=session_id,
                        health=health_state,
                        source=source if sessions_enabled else "cli",
                    )
            finally:
                await runtime.aclose()
        _record_turn_usage(
            ctx,
            model_name,
            result,
            usage_snapshot=usage_snapshot,
            task_kind=(target.route_info or {}).get("task_kind"),
            session_id=session_id if sessions_enabled else None,
            source=source,
        )

        if getattr(result, "paused", False):
            _finish_cli_hooks(
                hooks_dispatcher,
                hooks_cfg,
                session_id=session_id or turn_id,
                reason="paused",
            )
            gate_row = gate_store.get(result.gate_id) if gate_store and result.gate_id else None
            if store is not None:
                paused = turn_state.TurnState.new(
                    result.turn_id or "",
                    session_id,
                    run_id,
                    messages=list(getattr(result, "messages", None) or []),
                )
                paused.status = "paused"
                paused.gate_id = result.gate_id
                turn_state.save(store, paused)
            if run_store is not None and run_id is not None:
                run_store.finish(run_id, "paused")
            question = _gate_question(gate_row)
            command = f"prokop turns resume {turn_id}"
            data = {
                "status": "paused",
                "turn_id": turn_id,
                "gate_id": result.gate_id,
                "question": question,
                "command": command,
                "session_id": session_id,
                "run_id": run_id,
                "model": model_name,
                "provider": profile.name,
                "api_calls": result.api_calls,
            }
            if target.route_info is not None:
                data["route"] = dict(target.route_info)
            return Result(data=data, text=f"{question}\nПродолжить: {command}", code=EXIT_PAUSED)

        if result.failed:
            if run_store is not None and run_id is not None:
                run_store.finish(run_id, "failed")
            _finish_cli_hooks(
                hooks_dispatcher,
                hooks_cfg,
                session_id=session_id or turn_id,
                reason="failed",
            )
            raise CliError(result.error or "ход не завершён", EXIT_RUNTIME)

        text = result.final_response or ""
        for item in reversed(delivered):
            if not getattr(item, "failed", False) and getattr(item, "final_response", None):
                text = item.final_response
                break
        learning = getattr(config, "learning", None)
        learning_enabled = bool(learning is not None and learning.enabled)
        usage: dict[str, Any] = _usage_payload(
            result,
            trace_fallback=trace_path_fallback,
            transport=target.transport,
        )
        if runtime is not None:
            usage["subagents"] = runtime.snapshot()
        data = {
            "response": text,
            "model": model_name,
            "provider": profile.name,
            "api_calls": result.api_calls,
            "usage": usage,
            "learning": {
                "enabled": learning_enabled,
                "max_candidates_per_day": int(learning.max_candidates_per_day)
                if learning is not None
                else 0,
                "candidates_today": candidates_today(ctx.home) if learning_enabled else 0,
            },
        }
        if usage_snapshot is not None and target.route_info is not None:
            usage["cost"] = usage_snapshot.get("cost")
            usage["cost_known"] = bool(usage_snapshot.get("cost_known"))
            usage["models"] = usage_snapshot.get("models") or {}
            usage["fallbacks"] = usage_snapshot.get("fallbacks") or []
            # Сумма по всем моделям хода остаётся в базовых полях usage.
            usage["tokens_in"] = int(usage_snapshot.get("tokens_in", usage["tokens_in"]))
            usage["tokens_out"] = int(
                usage_snapshot.get("tokens_out", usage["tokens_out"])
            )
            data["route"] = dict(target.route_info)
        if runtime is not None:
            data["delivered"] = len(delivered)
        if turn_id is not None:
            data["turn_id"] = turn_id
            data["status"] = "completed"
        if run_id is not None:
            data["run_id"] = run_id
        if run_store is not None and run_id is not None:
            run_store.finish(run_id, "completed")
        _finish_cli_hooks(
            hooks_dispatcher,
            hooks_cfg,
            session_id=session_id or turn_id,
            reason="completed",
        )
        return Result(data=data, text=text)
    finally:
        if trace_writer is not None:
            try:
                trace_writer.close()
            except Exception:  # noqa: BLE001 — закрытие трассы не роняет команду
                pass
        if store is not None:
            try:
                store.close()
            except Exception:  # noqa: BLE001 — закрытие не роняет команду
                pass


# --- продолжение хода (пауза → ответ на гейт → resume) --------------------


def _reject_graph_turn(ctx: Context, turn_id: str) -> None:
    """Не дать ``turns resume`` продолжить граф: для графа другая команда."""
    store = ctx.session_store_factory(ctx.home)
    try:
        state = turn_state.load(store, turn_id)
    finally:
        store.close()
    if state is None:
        return
    if isinstance(state.state.get("graph"), dict):
        raise CliError(
            f"это запись графа, а не хода: продолжение — prokop graph resume {turn_id}",
            EXIT_USAGE,
        )


def turns_resume(
    ctx: Context,
    turn_id: str,
    *,
    approved: bool = True,
    note: str = "",
    provider: Optional[str] = None,
    model: Optional[str] = None,
) -> Result:
    """Продолжить ход с паузы (по умолчанию — одобрить ожидающий вызов)."""
    _reject_graph_turn(ctx, turn_id)
    return asyncio.run(
        run_turn_resume(
            ctx,
            turn_id,
            approved=approved,
            note=note,
            provider=provider,
            model=model,
        )
    )


async def run_turn_resume(
    ctx: Context,
    turn_id: str,
    *,
    approved: bool = True,
    note: str = "",
    provider: Optional[str] = None,
    model: Optional[str] = None,
    budgets: Any = None,
    source: str = "cli",
) -> Result:
    """Продолжить сохранённый ход: ответ на гейт → claim → resume → состояние.

    Ответ на гейт идёт через :class:`GateRuntime` — иначе аудит
    ``gate.approve``/``gate.deny`` не пишется. Переход ``paused → resuming``
    условный: два процесса не продолжат один ход дважды. ``budgets`` и
    ``source`` аддитивны (Task Engine передаёт ``source="task"``).
    """
    config = ctx.config_loader(ctx.home)
    trace_cfg = trace_config_from_dict(getattr(config, "trace", None))
    sessions_enabled = bool(_memory_sessions(config).enabled)
    hooks_dispatcher, hooks_cfg = _cli_hooks(config)
    health_state = _new_cli_health_state(ctx, config)
    store = ctx.session_store_factory(ctx.home)
    run_store: Optional[RunStore] = None
    trace_writer: Optional[TraceWriter] = None
    trace_path_fallback: Optional[str] = None
    try:
        state = turn_state.load(store, turn_id)
        if state is None:
            raise CliError(f"ход не найден: {turn_id}", EXIT_USAGE)
        last_user = next(
            (
                str(getattr(message, "content", "") or "")
                for message in reversed(list(state.messages or []))
                if getattr(message, "role", "") == "user"
            ),
            "",
        )
        target = resolve_turn_target(
            ctx,
            config,
            provider=provider,
            model=model,
            request=_turn_request(config, last_user),
            health=health_state,
        )
        profile, api_key, model_name = (
            target.profile,
            target.api_key,
            target.model_name,
        )
        if state.status != "paused":
            raise CliError(
                f"ход не на паузе (статус {state.status}); продолжать нечего",
                EXIT_USAGE,
            )

        gate_store = ctx.gate_store_factory(store)
        gate_runtime = _gate_runtime(
            ctx, config, store, gate_store, _gate_section(config, True)
        )
        for gate in gate_store.pending_for_turn(turn_id):
            gate_runtime.answer(gate["id"], approved, by="cli", note=note)

        def gate_decision(call_id: str) -> Optional[dict[str, Any]]:
            """Решение по вызову — из записи гейта, а не из флага команды."""
            return gate_store.find(turn_id, call_id)

        if not turn_state.claim(store, turn_id, "paused", "resuming"):
            raise CliError("ход уже продолжается другим процессом", EXIT_USAGE)

        if state.run_id:
            run_store = ctx.run_store_factory(ctx.home, store)
        journal = _journal_hook(run_store, state.run_id)

        if trace_cfg.enabled:
            trace_writer, _, _ = _prepare_trace_writer(
                ctx,
                config,
                session_id=state.session_id,
                turn_id=turn_id,
            )
            if trace_writer is not None:
                trace_path_fallback = str(trace_writer.path)

        result = await run_turn_once(
            ctx,
            profile,
            api_key,
            model_name,
            "",
            history=list(state.messages),
            gate=gate_runtime,
            journal=journal,
            turn_id=turn_id,
            session_id=state.session_id,
            resume={"approved": approved, "note": note, "gates": gate_decision},
            transport=target.transport,
            route_info=target.route_info,
            routing=target.routing,
            trace_writer=trace_writer,
            hooks=hooks_dispatcher,
            health=health_state,
            budgets=budgets,
            source=source,
        )
        usage_snapshot = (
            _transport_usage(target.transport) if target.route_info is not None else None
        )
        tree_runtime = getattr(result, "session_runtime", None)
        if tree_runtime is not None:
            try:
                await tree_runtime.aclose()
            except Exception:  # noqa: BLE001 — закрытие не роняет продолжение
                pass
        _record_turn_usage(
            ctx,
            model_name,
            result,
            usage_snapshot=usage_snapshot,
            task_kind=(target.route_info or {}).get("task_kind"),
            session_id=state.session_id if sessions_enabled else None,
            source=source,
        )

        paused_again = bool(getattr(result, "paused", False))
        failed = bool(getattr(result, "failed", False))
        final_status = "paused" if paused_again else ("failed" if failed else "completed")
        _finish_cli_hooks(
            hooks_dispatcher,
            hooks_cfg,
            session_id=state.session_id or turn_id,
            reason=final_status,
        )
        state.messages = list(getattr(result, "messages", None) or [])
        state.status = final_status
        state.gate_id = getattr(result, "gate_id", None)
        end_reason: Optional[str] = None
        if final_status == "completed":
            end_reason = "resume"
        elif final_status == "failed":
            end_reason = mask_text(str(getattr(result, "error", "") or "failed"))[:500]
        # Финал — условный переход: два процесса не переведут один ход дважды.
        claimed = turn_state.claim(
            store, turn_id, "resuming", final_status, end_reason=end_reason
        )
        if not claimed:
            log.warning("Статус хода %s не переведён в %s", turn_id, final_status)
        # ended_at уже проставлен claim-ом; save не затирает его (COALESCE).
        state.ended_at = None
        state.end_reason = state.end_reason or end_reason
        turn_state.save(store, state)
        if run_store is not None and state.run_id:
            run_store.finish(state.run_id, final_status)

        if paused_again:
            gate_row = gate_store.get(state.gate_id) if state.gate_id else None
            question = _gate_question(gate_row)
            command = f"prokop turns resume {turn_id}"
            data = {
                "status": "paused",
                "turn_id": turn_id,
                "gate_id": state.gate_id,
                "question": question,
                "command": command,
                "run_id": state.run_id,
                "model": model_name,
                "provider": profile.name,
                "api_calls": result.api_calls,
            }
            if target.route_info is not None:
                data["route"] = dict(target.route_info)
            return Result(data=data, text=f"{question}\nПродолжить: {command}", code=EXIT_PAUSED)

        if failed:
            raise CliError(result.error or "продолжение не завершено", EXIT_RUNTIME)

        text = result.final_response or ""
        usage: dict[str, Any] = _usage_payload(
            result,
            trace_fallback=trace_path_fallback,
            transport=target.transport,
        )
        data = {
            "status": final_status,
            "turn_id": turn_id,
            "gate_id": None,
            "response": text,
            "run_id": state.run_id,
            "model": model_name,
            "provider": profile.name,
            "api_calls": result.api_calls,
            "usage": usage,
        }
        if usage_snapshot is not None and target.route_info is not None:
            usage["cost"] = usage_snapshot.get("cost")
            usage["cost_known"] = bool(usage_snapshot.get("cost_known"))
            usage["models"] = usage_snapshot.get("models") or {}
            usage["fallbacks"] = usage_snapshot.get("fallbacks") or []
            usage["tokens_in"] = int(usage_snapshot.get("tokens_in", usage["tokens_in"]))
            usage["tokens_out"] = int(
                usage_snapshot.get("tokens_out", usage["tokens_out"])
            )
            data["route"] = dict(target.route_info)
        return Result(data=data, text=text)
    finally:
        if trace_writer is not None:
            try:
                trace_writer.close()
            except Exception:  # noqa: BLE001 — закрытие трассы не роняет команду
                pass
        try:
            store.close()
        except Exception:  # noqa: BLE001 — закрытие не роняет команду
            pass


# --- команды гейтов, ходов и прогонов -------------------------------------


def gates_list(ctx: Context, *, status: Optional[str] = None, limit: int = 50) -> Result:
    """Перечислить гейты профиля (свежие сверху)."""
    store = ctx.session_store_factory(ctx.home)
    try:
        rows = ctx.gate_store_factory(store).list(status=status, limit=limit)
    finally:
        store.close()
    data = {"count": len(rows), "gates": rows}
    if not rows:
        return Result(data=data, text="Гейтов нет")
    lines = [
        f"{row['id']}  {row['status']:<9}  {row.get('tool_name') or '—'}  "
        f"{row.get('label') or ''}"
        for row in rows
    ]
    return Result(data=data, text="\n".join(lines))


def gates_show(ctx: Context, gate_id: str) -> Result:
    """Показать один гейт."""
    store = ctx.session_store_factory(ctx.home)
    try:
        gate = ctx.gate_store_factory(store).get(gate_id)
    finally:
        store.close()
    if gate is None:
        raise CliError(f"гейт не найден: {gate_id}", EXIT_USAGE)
    lines = [
        f"Гейт: {gate['id']}",
        f"Статус: {gate['status']}",
        f"Инструмент: {gate.get('tool_name') or '—'}",
        f"Причина: {gate.get('reason') or '—'} (trigger: {gate.get('trigger') or '—'})",
        f"Предмет: {gate.get('subject') or '—'}",
        f"Ход: {gate.get('turn_id') or '—'}",
    ]
    if gate.get("answered_by"):
        lines.append(f"Ответил: {gate['answered_by']} ({gate.get('answered_at') or '—'})")
    return Result(data={"gate": gate}, text="\n".join(lines))


def gates_answer(
    ctx: Context,
    gate_id: str,
    *,
    approved: bool = True,
    note: str = "",
    by: str = "cli",
) -> Result:
    """Ответить на гейт через рантайм (пишет аудит ``gate.approve``/``gate.deny``)."""
    config = ctx.config_loader(ctx.home)
    store = ctx.session_store_factory(ctx.home)
    try:
        runtime = _gate_runtime(ctx, config, store)
        answer = runtime.answer(gate_id, approved, by=by, note=note)
    finally:
        store.close()
    if answer.gate is None:
        raise CliError(f"гейт не найден: {gate_id}", EXIT_USAGE)
    data = {
        "gate_id": gate_id,
        "status": answer.gate["status"],
        "changed": answer.changed,
    }
    text = (
        f"Гейт {gate_id}: {answer.gate['status']}"
        if answer.changed
        else f"Гейт {gate_id} уже {answer.gate['status']} — без изменений"
    )
    return Result(data=data, text=text)


def turns_list(
    ctx: Context,
    *,
    status: Optional[str] = None,
    limit: int = 50,
) -> Result:
    """Перечислить ходы профиля (свежие сверху)."""
    store = ctx.session_store_factory(ctx.home)
    try:
        rows = turn_state.list_turns(store, status=status, limit=limit)
    finally:
        store.close()
    data = {"count": len(rows), "turns": rows}
    if not rows:
        return Result(data=data, text="Ходов нет")
    lines = [
        f"{row['id']}  {row['status']:<9}  гейт: {row.get('gate_id') or '—'}  "
        f"{row.get('run_id') or '—'}"
        for row in rows
    ]
    return Result(data=data, text="\n".join(lines))


def turns_show(ctx: Context, turn_id: str) -> Result:
    """Показать сохранённый ход (без полной истории, но со счётчиком)."""
    store = ctx.session_store_factory(ctx.home)
    try:
        state = turn_state.load(store, turn_id)
    finally:
        store.close()
    if state is None:
        raise CliError(f"ход не найден: {turn_id}", EXIT_USAGE)
    pending: list[dict[str, Any]] = []
    store = ctx.session_store_factory(ctx.home)
    try:
        pending = ctx.gate_store_factory(store).pending_for_turn(turn_id)
    finally:
        store.close()
    data = {
        "turn": {
            "id": state.id,
            "session_id": state.session_id,
            "run_id": state.run_id,
            "status": state.status,
            "gate_id": state.gate_id,
            "created_at": state.created_at,
            "updated_at": state.updated_at,
            "ended_at": state.ended_at,
            "end_reason": state.end_reason,
            "messages": len(state.messages),
        },
        "pending_gates": [gate["id"] for gate in pending],
    }
    lines = [
        f"Ход: {state.id}",
        f"Статус: {state.status}",
        f"Сессия: {state.session_id or '—'}",
        f"Прогон: {state.run_id or '—'}",
        f"Гейт: {state.gate_id or '—'}",
        f"Сообщений: {len(state.messages)}",
    ]
    if pending:
        lines.append("Ожидают ответа: " + ", ".join(gate["id"] for gate in pending))
    return Result(data=data, text="\n".join(lines))


def runs_list(
    ctx: Context,
    *,
    status: Optional[str] = None,
    limit: int = 50,
) -> Result:
    """Перечислить прогоны профиля (свежие сверху)."""
    store = ctx.session_store_factory(ctx.home)
    try:
        rows = ctx.run_store_factory(ctx.home, store).list(status=status, limit=limit)
    finally:
        store.close()
    data = {"count": len(rows), "runs": rows}
    if not rows:
        return Result(data=data, text="Прогонов нет")
    lines = [
        f"{row['id']}  {row.get('status') or '—':<9}  события: {row.get('events', 0)}  "
        f"курсор: {row.get('cursor', 0)}"
        for row in rows
    ]
    return Result(data=data, text="\n".join(lines))


def runs_show(ctx: Context, run_id: str) -> Result:
    """Показать прогон и его последние события от курсора."""
    store = ctx.session_store_factory(ctx.home)
    try:
        run_store = ctx.run_store_factory(ctx.home, store)
        run = run_store.get(run_id)
        if run is None:
            raise CliError(f"прогон не найден: {run_id}", EXIT_USAGE)
        events, _ = run_store.read_since(run_id, int(run.get("cursor") or 0))
    finally:
        store.close()
    data = {"run": run, "events": events}
    lines = [
        f"Прогон: {run['id']}",
        f"Статус: {run.get('status') or '—'}",
        f"Ход: {run.get('turn_id') or '—'}",
        f"Журнал: {run.get('log_path') or '—'}",
        f"Событий: {run.get('events', 0)} (курсор {run.get('cursor', 0)})",
    ]
    for event in events:
        lines.append(f"  {event.get('seq')}. {event.get('type')}")
    return Result(data=data, text="\n".join(lines))


def runs_export(ctx: Context, run_id: str, *, to: str = "journal") -> Result:
    """Экспорт прогона: сводный журнал (``journal``) или карточка (``handoff``)."""
    if to not in ("journal", "handoff"):
        raise CliError(f"неизвестный формат экспорта: {to}", EXIT_USAGE)
    config = ctx.config_loader(ctx.home)
    store = ctx.session_store_factory(ctx.home)
    try:
        run_store = ctx.run_store_factory(ctx.home, store)
        run = run_store.get(run_id)
        if run is None:
            raise CliError(f"прогон не найден: {run_id}", EXIT_USAGE)

        if to == "journal":
            events, offset = run_store.read_since(run_id, 0)
            path = run_export.to_journal(ctx.home, run_id, events)
            paths = [str(path)]
        else:
            events, offset = run_store.read_since(run_id, int(run.get("cursor") or 0))
            state = None
            gate = None
            if run.get("turn_id"):
                state = turn_state.load(store, str(run["turn_id"]))
            if state is not None:
                gate_store = ctx.gate_store_factory(store)
                if state.gate_id:
                    gate = gate_store.get(state.gate_id)
                if gate is None:
                    pending = gate_store.pending_for_turn(state.id)
                    gate = pending[0] if pending else None
            json_path, md_path = run_export.to_handoff(
                ctx.home,
                run_id,
                run=run,
                state=state.to_dict() if state is not None else None,
                gate=gate,
                events=events,
                command=f"prokop turns resume {state.id}" if state is not None else "",
                limit=int(getattr(config.runs, "export_events", 200)),
            )
            paths = [str(json_path), str(md_path)]

        run_store.set_cursor(run_id, offset)
    finally:
        store.close()
    data = {"run_id": run_id, "to": to, "paths": paths, "events": len(events)}
    return Result(data=data, text="\n".join(paths))


# --- граф шагов (M3): validate / run / resume / show ----------------------


def load_graph_file(path: str) -> Graph:
    """Собрать граф из python-файла: ``build() -> Graph`` или ``graph``/``GRAPH``."""
    target = Path(path).expanduser()
    if not target.is_absolute():
        target = Path.cwd() / target
    target = target.resolve()
    if not target.is_file():
        raise CliError(f"файл графа не найден: {path}", EXIT_USAGE)
    module_name = f"prokop_graph_{uuid4().hex}"
    spec = importlib.util.spec_from_file_location(module_name, target)
    if spec is None or spec.loader is None:
        raise CliError(f"файл графа не загружается: {path}", EXIT_USAGE)
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception as exc:  # noqa: BLE001 — ошибка файла графа видна человеку
        raise CliError(f"файл графа не загрузился: {path}: {exc}", EXIT_USAGE) from exc
    builder = getattr(module, "build", None)
    graph = builder() if callable(builder) else None
    if graph is None:
        graph = getattr(module, "graph", None) or getattr(module, "GRAPH", None)
    if not isinstance(graph, Graph):
        raise CliError(
            f"файл графа {path} должен определить build() -> Graph", EXIT_USAGE
        )
    return graph


def _graph_runtime_factory(ctx: Context, config: Config) -> Callable[[], Any]:
    """Фабрика runtime графа: шов из контекста или делегирование по конфигу."""
    if ctx.graph_runtime_factory is not None:
        return ctx.graph_runtime_factory

    def factory() -> Any:
        try:
            target = resolve_turn_target(ctx, config)
        except CliError as exc:
            raise GraphRunError(f"runtime недоступен: {exc}") from exc
        runtime = build_session_runtime(
            ctx,
            config,
            target.profile,
            target.api_key,
            target.model_name,
            routing=target.routing,
        )
        if runtime is None:
            raise GraphRunError(
                "runtime недоступен: делегирование выключено (subagents.enabled)"
            )
        return runtime

    return factory


def _nested_node_ids(nodes: list[NodeResult]) -> set[str]:
    """Идентификаторы узлов, которые печатаются внутри контейнеров."""
    nested: set[str] = set()

    def collect(node: NodeResult) -> None:
        for branch in node.branches:
            nested.add(branch.id)
            collect(branch)

    for node in nodes:
        collect(node)
    return nested


def _top_level_nodes(nodes: list[NodeResult]) -> list[NodeResult]:
    """Только узлы верхнего уровня: вложенные уже есть внутри веток."""
    nested = _nested_node_ids(nodes)
    return [node for node in nodes if node.id not in nested]


def _graph_payload(result: GraphResult) -> dict[str, Any]:
    """Итог прогона графа для ``--json`` (вложенные узлы — внутри веток)."""
    return {
        "status": result.status,
        "run_id": result.run_id,
        "graph": result.graph_name,
        "structure_hash": result.structure_hash,
        "steps": result.steps,
        "gate_id": result.gate_id,
        "paused_at": result.paused_at,
        "error": result.error,
        "exit_code": result.exit_code,
        "nodes": [node.to_dict() for node in _top_level_nodes(list(result.nodes))],
    }


def _graph_text(result: GraphResult) -> str:
    """Человеческий итог прогона: что вышло и что делать дальше."""
    lines = [
        f"граф: {result.graph_name}",
        f"статус: {result.status}",
        f"прогон: {result.run_id}",
        f"шагов: {result.steps}",
    ]
    if result.status == RUN_PAUSED:
        lines.append(f"пауза: узел {result.paused_at or '-'}, гейт {result.gate_id or '-'}")
        lines.append(f"продолжить: prokop graph resume {result.run_id}")
    if result.status in (RUN_FAILED, RUN_DENIED) and result.error:
        lines.append(f"ошибка: {result.error}")
    for node in _top_level_nodes(list(result.nodes)):
        lines.append(f"  {node.id:<16} {node.status:<8} {node.error or node.summary}")
    return "\n".join(lines)


def _graph_result(result: GraphResult) -> Result:
    """Финальный ``Result`` CLI: код возврата по статусу графа."""
    return Result(data=_graph_payload(result), text=_graph_text(result), code=result.exit_code)


def graph_validate(ctx: Context, path: str) -> Result:
    """Проверить файл графа, не исполняя его."""
    graph = load_graph_file(path)
    issues = validate(graph)
    data = {
        "ok": not issues,
        "graph": graph.name,
        "structure_hash": graph.structure_hash(),
        "codes": [issue.code for issue in issues],
        "issues": [
            {"code": issue.code, "path": list(issue.path), "message": issue.message}
            for issue in issues
        ],
    }
    if not issues:
        return Result(data=data, text=f"граф корректен: {graph.name} ({path})")
    return Result(
        data=data,
        text="\n".join(format_issue(issue) for issue in issues),
        code=EXIT_USAGE,
    )


def graph_run(ctx: Context, path: str, *, run_id: Optional[str] = None) -> Result:
    """Исполнить граф из файла; пауза — код ``3`` и ``gate_id``."""
    graph = load_graph_file(path)
    issues = validate(graph)
    if issues:
        data = {
            "status": "invalid",
            "graph": graph.name,
            "codes": [issue.code for issue in issues],
            "issues": [
                {"code": issue.code, "path": list(issue.path), "message": issue.message}
                for issue in issues
            ],
        }
        return Result(
            data=data,
            text="\n".join(format_issue(issue) for issue in issues),
            code=EXIT_USAGE,
        )

    config = ctx.config_loader(ctx.home)
    store = ctx.session_store_factory(ctx.home)
    try:
        session_id = store.create_session(source="graph")
        runner = GraphRunner(
            _graph_runtime_factory(ctx, config),
            store=store,
            run_id=run_id or uuid4().hex,
            session_id=session_id,
            gate_store=ctx.gate_store_factory(store),
            config=config,
            source=str(Path(path).expanduser().resolve()),
        )
        result = asyncio.run(runner.run(graph))
    finally:
        store.close()
    return _graph_result(result)


def graph_resume(
    ctx: Context,
    run_id: str,
    *,
    path: Optional[str] = None,
) -> Result:
    """Продолжить приостановленный граф; чужой граф отклоняется по ``structure_hash``."""
    config = ctx.config_loader(ctx.home)
    store = ctx.session_store_factory(ctx.home)
    try:
        snapshot = load_graph_state(store, run_id)
        if snapshot is None:
            raise CliError(f"нет состояния графа: {run_id}", EXIT_USAGE)
        source = path or snapshot.source
        if not source:
            raise CliError(
                f"неизвестен файл графа прогона {run_id}: укажите путь", EXIT_USAGE
            )
        graph = load_graph_file(source)
        runner = GraphRunner(
            _graph_runtime_factory(ctx, config),
            store=store,
            run_id=run_id,
            session_id=snapshot.session_id,
            gate_store=ctx.gate_store_factory(store),
            config=config,
            source=str(Path(source).expanduser().resolve()),
        )
        try:
            result = asyncio.run(runner.resume(graph, run_id))
        except ResumeRejected as exc:
            raise CliError(str(exc), EXIT_USAGE) from exc
    finally:
        store.close()
    return _graph_result(result)


def graph_show(ctx: Context, run_id: str) -> Result:
    """Показать снимок графа: узлы, статусы, паузу и гейт."""
    store = ctx.session_store_factory(ctx.home)
    try:
        snapshot = load_graph_state(store, run_id)
    finally:
        store.close()
    if snapshot is None:
        raise CliError(f"нет состояния графа: {run_id}", EXIT_USAGE)

    nodes = [
        NodeResult.from_dict(data)
        for data in snapshot.results.values()
        if isinstance(data, dict)
    ]

    def node_row(node: NodeResult, depth: int = 0) -> list[dict[str, Any]]:
        row = {
            "id": node.id,
            "kind": node.kind,
            "status": node.status,
            "summary": node.summary,
            "error": node.error,
            "depth": depth,
        }
        rows = [row]
        for branch in node.branches:
            rows.extend(node_row(branch, depth + 1))
        return rows

    rows = [row for node in _top_level_nodes(nodes) for row in node_row(node)]
    data = {
        "run_id": snapshot.run_id,
        "graph": snapshot.name,
        "status": snapshot.status,
        "steps": snapshot.steps,
        "paused_at": snapshot.paused_at,
        "gate_id": snapshot.gate_id,
        "structure_hash": snapshot.structure_hash,
        "updated_at": snapshot.updated_at,
        "source": snapshot.source,
        "nodes": rows,
    }
    lines = [
        f"граф: {snapshot.name}",
        f"статус: {snapshot.status}",
        f"прогон: {snapshot.run_id}",
        f"шагов: {snapshot.steps}",
    ]
    if snapshot.paused_at:
        lines.append(f"пауза: узел {snapshot.paused_at}, гейт {snapshot.gate_id or '-'}")
    for row in rows:
        indent = "  " * (int(row["depth"]) + 1)
        tail = row["error"] or row["summary"]
        lines.append(f"{indent}{row['id']:<16} {row['status']:<8} {tail}".rstrip())
    return Result(data=data, text="\n".join(lines))



async def _deliver_tree(
    ctx: Context,
    runtime: SessionRuntime,
    profile: Any,
    api_key: str,
    model_name: str,
    history: list[Any],
    *,
    target: Optional[TurnTarget] = None,
    trace_writer: Optional[Any] = None,
    hooks: Optional[Any] = None,
    session_id: Optional[str] = None,
    health: Optional[Any] = None,
    source: str = "cli",
) -> list[Any]:
    """Дождаться дерева в рамках бюджетов сессии и доставить сводки."""
    current_config = ctx.config_loader(ctx.home)

    async def run_turn(prompt: str, hist: list[Any]) -> Any:
        turn_target = target
        if (
            turn_target is not None
            and turn_target.routing is not None
            and turn_target.route_info is not None
        ):
            turn_target = _target_from_routing(
                turn_target.routing,
                _turn_request(current_config, prompt),
            )
        transport = _fresh_transport_for_target(
            ctx, current_config, turn_target, health=health
        )
        return await run_turn_once(
            ctx,
            turn_target.profile if turn_target is not None else profile,
            turn_target.api_key if turn_target is not None else api_key,
            turn_target.model_name if turn_target is not None else model_name,
            prompt,
            history=hist,
            runtime=runtime,
            transport=transport,
            route_info=turn_target.route_info if turn_target is not None else None,
            routing=turn_target.routing if turn_target is not None else None,
            trace_writer=trace_writer,
            hooks=hooks,
            session_id=session_id,
            health=health,
            **({"source": source} if source and source != "cli" else {}),
        )

    section = runtime.subagents
    return await deliver_waiting(
        runtime,
        run_turn,
        history,
        limit=getattr(section, "delivery_max_turns", 0),
        timeout=getattr(section, "tree_wall_seconds", None),
    )


def _is_tty(stream: TextIO) -> bool:
    isatty = getattr(stream, "isatty", None)
    if isatty is None:
        return False
    try:
        return bool(isatty())
    except (ValueError, OSError):
        return False


def _read_line(ctx: Context) -> Optional[str]:
    """Прочитать строку; ``None`` — конец потока ввода."""
    if _is_tty(ctx.stdin):
        print("> ", end="", file=ctx.stdout, flush=True)
    line = ctx.stdin.readline()
    if line == "":
        return None
    return line


def chat(
    ctx: Context,
    *,
    provider: Optional[str] = None,
    model: Optional[str] = None,
) -> Result:
    """Линейный цикл «запрос → ход → ответ» в рамках одной сессии."""
    config = ctx.config_loader(ctx.home)
    health_state = _new_cli_health_state(ctx, config)
    target = resolve_turn_target(
        ctx, config, provider=provider, model=model, health=health_state
    )
    return asyncio.run(
        _chat_async(
            ctx,
            target.profile,
            target.api_key,
            target.model_name,
            target=target,
            provider=provider,
            model=model,
            health=health_state,
        )
    )


async def _chat_async(
    ctx: Context,
    profile: Any,
    api_key: str,
    model_name: str,
    *,
    target: Optional[TurnTarget] = None,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    health: Optional[Any] = None,
) -> Result:
    """Сессия чата: один событийный цикл на всю сессию.

    Движок, дерево и очередь завершений создаются один раз и живут между
    ходами; готовые сводки субагентов доставляются отдельными ходами сразу
    после ответа, пока сессия свободна. Чтение строки — в рабочем потоке,
    чтобы цикл не блокировался.
    """
    config = ctx.config_loader(ctx.home)
    trace_cfg = trace_config_from_dict(getattr(config, "trace", None))
    sessions_enabled = bool(_memory_sessions(config).enabled)
    hooks_dispatcher, hooks_cfg = _cli_hooks(config)
    chat_session_id = uuid4().hex
    if sessions_enabled:
        _ensure_journal_session(
            ctx, chat_session_id, source="chat", model=model_name
        )
    trace_writer: Optional[TraceWriter] = None
    if trace_cfg.enabled:
        trace_writer, _, _ = _prepare_trace_writer(
            ctx, config, session_id=chat_session_id
        )
    if target is None:
        target = TurnTarget(profile=profile, api_key=api_key, model_name=model_name)
    if health is None:
        health = _new_cli_health_state(ctx, config)
    runtime = build_session_runtime(
        ctx,
        config,
        profile,
        api_key,
        model_name,
        routing=target.routing,
        trace_writer=trace_writer,
        hooks=hooks_dispatcher,
        parent_turn_id=None,
        health=health,
        health_path=_cli_health_path(ctx) if _cli_providers_config(config) else None,
    )
    history: Optional[list[Any]] = None
    turns = 0
    delivered_total = 0
    last_model = model_name
    finish_reason = "completed"
    try:
        while True:
            line = await asyncio.to_thread(_read_line, ctx)
            if line is None:
                break
            text = line.strip()
            if not text:
                continue
            if text.lower() in _EXIT_WORDS:
                break
            turn_target = target
            if (
                target.routing is not None
                and target.route_info is not None
                and not (provider or model)
            ):
                turn_target = _target_from_routing(
                    target.routing, _turn_request(config, text)
                )
            last_model = turn_target.model_name
            transport = _fresh_transport_for_target(
                ctx, config, turn_target, health=health
            )
            chat_extras: dict[str, Any] = {}
            if sessions_enabled:
                chat_extras["source"] = "chat"
            result = await run_turn_once(
                ctx,
                turn_target.profile,
                turn_target.api_key,
                turn_target.model_name,
                text,
                history=history,
                runtime=runtime,
                transport=transport,
                route_info=turn_target.route_info,
                routing=turn_target.routing,
                session_id=chat_session_id,
                trace_writer=trace_writer,
                hooks=hooks_dispatcher,
                health=health,
                **chat_extras,
            )
            if result.failed:
                raise CliError(result.error or "ход не завершён", EXIT_RUNTIME)
            history = list(result.messages or [])
            turns += 1
            print(result.final_response or "", file=ctx.stdout, flush=True)
            if runtime is not None:
                delivered = await _deliver_pending_turns(
                    ctx,
                    runtime,
                    turn_target.profile,
                    turn_target.api_key,
                    turn_target.model_name,
                    history,
                    target=target,
                    trace_writer=trace_writer,
                    hooks=hooks_dispatcher,
                    session_id=chat_session_id,
                    health=health,
                    source="chat" if sessions_enabled else None,
                )
                delivered_total += len(delivered)
                for item in delivered:
                    if getattr(item, "failed", False):
                        print(
                            f"ошибка доставки: {item.error or 'сводка не доставлена'}",
                            file=ctx.stdout,
                            flush=True,
                        )
                    elif getattr(item, "final_response", None):
                        print(item.final_response, file=ctx.stdout, flush=True)
    except BaseException:
        finish_reason = "failed"
        raise
    finally:
        if runtime is not None:
            await runtime.aclose()
        if trace_writer is not None:
            try:
                trace_writer.close()
            except Exception:  # noqa: BLE001
                pass
        _finish_cli_hooks(
            hooks_dispatcher,
            hooks_cfg,
            session_id=chat_session_id,
            reason=finish_reason,
            turns=turns,
        )

    return Result(
        data={"turns": turns, "delivered": delivered_total, "model": last_model},
        text="",
    )


async def _deliver_pending_turns(
    ctx: Context,
    runtime: SessionRuntime,
    profile: Any,
    api_key: str,
    model_name: str,
    history: list[Any],
    *,
    target: Optional[TurnTarget] = None,
    trace_writer: Optional[Any] = None,
    hooks: Optional[Any] = None,
    session_id: Optional[str] = None,
    health: Optional[Any] = None,
    source: Optional[str] = None,
) -> list[Any]:
    """Доставить готовые сводки ходами, пока сессия свободна."""
    current_config = ctx.config_loader(ctx.home)

    async def run_turn(prompt: str, hist: list[Any]) -> Any:
        turn_target = target
        if (
            turn_target is not None
            and turn_target.routing is not None
            and turn_target.route_info is not None
        ):
            turn_target = _target_from_routing(
                turn_target.routing,
                _turn_request(current_config, prompt),
            )
        transport = _fresh_transport_for_target(
            ctx, current_config, turn_target, health=health
        )
        return await run_turn_once(
            ctx,
            turn_target.profile if turn_target is not None else profile,
            turn_target.api_key if turn_target is not None else api_key,
            turn_target.model_name if turn_target is not None else model_name,
            prompt,
            history=hist,
            runtime=runtime,
            transport=transport,
            route_info=turn_target.route_info if turn_target is not None else None,
            routing=turn_target.routing if turn_target is not None else None,
            trace_writer=trace_writer,
            hooks=hooks,
            session_id=session_id,
            health=health,
            **({"source": source} if source is not None else {}),
        )

    return await deliver_pending(
        runtime,
        run_turn,
        history,
        getattr(runtime.subagents, "delivery_max_turns", 0),
    )

# --- гейтвей -------------------------------------------------------------


class _GatewaySession:
    """История одной сессии гейтвея (агент в смысле ``AgentCache``).

    Гейтвей держит по объекту на сессию: история хода переиспользуется между
    сообщениями, поэтому префикс промпта остаётся в кэше провайдера. Выгрузка
    кэша просто отпускает историю — освобождать нечего.
    """

    def __init__(self, active_paths: Optional[set] = None) -> None:
        self.history: Optional[list[Any]] = None
        #: Писатель трассы сессии (открывается при первом ходе, если trace включён).
        self.trace_writer: Optional[Any] = None
        self._active_paths = active_paths

    def close(self) -> None:
        writer = self.trace_writer
        self.trace_writer = None
        if writer is None:
            return
        if self._active_paths is not None:
            try:
                self._active_paths.discard(getattr(writer, "path", None))
            except Exception:  # noqa: BLE001
                pass
        try:
            writer.close()
        except Exception:  # noqa: BLE001 — закрытие трассы не роняет гейтвей
            pass

    #: Псевдоним для AgentCache._unload (проверяет unload/close).
    unload = close


def _voice_cli_error(exc: VoiceError) -> CliError:
    """Код CLI для ошибки голоса: ``invalid`` → 1, остальные → 2."""
    code = EXIT_USAGE if exc.category is VoiceErrorCategory.INVALID else EXIT_RUNTIME
    return CliError(str(exc), code)


def _build_voice_service_for(ctx: Context, voice_cfg: VoiceConfig) -> Any:
    """Голосовой сервис: фабрика контекста или штатная сборка по конфигурации."""
    if ctx.voice_service_factory is not None:
        return ctx.voice_service_factory(voice_cfg, ctx.env)
    return build_voice_service(voice_cfg, ctx.env)


def _voice_settings(
    ctx: Context, config: Config, *, direction: str
) -> tuple[VoiceConfig, Any]:
    """Разобрать секцию ``voice`` и собрать сервис для нужного направления."""
    voice_cfg = voice_config_from_dict(getattr(config, "voice", None))
    if not voice_cfg.enabled:
        raise CliError("голос выключен (voice.enabled: false)", EXIT_USAGE)
    if direction == "stt" and voice_cfg.stt is None:
        raise CliError("STT не настроен (voice.stt)", EXIT_USAGE)
    if direction == "tts" and voice_cfg.tts is None:
        raise CliError("TTS не настроен (voice.tts)", EXIT_USAGE)
    try:
        service = _build_voice_service_for(ctx, voice_cfg)
    except VoiceError as exc:
        raise _voice_cli_error(exc) from exc
    return voice_cfg, service


def voice_transcribe(ctx: Context, path: str) -> Result:
    """Распознать аудиофайл в текст (``prokop voice transcribe``)."""
    config = ctx.config_loader(ctx.home)
    voice_cfg, service = _voice_settings(ctx, config, direction="stt")
    try:
        text = asyncio.run(service.transcribe_file(path))
    except VoiceError as exc:
        raise _voice_cli_error(exc) from exc
    language = voice_cfg.language
    if voice_cfg.stt is not None and voice_cfg.stt.language:
        language = voice_cfg.stt.language
    data = {"text": text, "language": language, "file": str(path)}
    return Result(data=data, text=text)


def voice_say(ctx: Context, text: str, out: Optional[str] = None) -> Result:
    """Синтезировать текст в аудиофайл (``prokop voice say --out``)."""
    if not out or not str(out).strip():
        raise CliError("укажите файл результата: --out <файл>", EXIT_USAGE)
    config = ctx.config_loader(ctx.home)
    voice_cfg, service = _voice_settings(ctx, config, direction="tts")
    try:
        asyncio.run(service.synthesize_to_file(text, out))
    except VoiceError as exc:
        raise _voice_cli_error(exc) from exc
    fmt = voice_cfg.tts.format if voice_cfg.tts is not None else "wav"
    try:
        size = Path(out).stat().st_size
    except OSError:
        size = 0
    data = {"path": str(out), "format": fmt, "bytes": size}
    return Result(data=data, text=f"Сохранено: {out} ({size} Б, {fmt})")


#: Допустимые режимы ``prokop ocr --purpose``.
OCR_PURPOSES = ("text_recognition", "rich_layout_recognition")


def ocr_recognize(
    ctx: Context,
    path: str,
    *,
    purpose: Optional[str] = None,
    layout: bool = False,
    max_chars: Optional[int] = None,
) -> Result:
    """Распознать текст с файла через DeepSeek OCR API (``prokop ocr``)."""
    config = ctx.config_loader(ctx.home)
    ocr_cfg = ocr_config_from_dict(getattr(config, "ocr", None))
    if not ocr_cfg.enabled:
        raise CliError("OCR выключен: ocr.enabled: false", EXIT_USAGE)

    resolved_purpose = ocr_cfg.purpose
    if layout:
        resolved_purpose = "rich_layout_recognition"
    if purpose is not None:
        candidate = str(purpose).strip().lower()
        if candidate not in OCR_PURPOSES:
            raise CliError(
                "OCR: --purpose должен быть text_recognition или "
                "rich_layout_recognition",
                EXIT_USAGE,
            )
        if not layout:
            resolved_purpose = candidate

    eff_max_chars = ocr_cfg.max_chars
    if max_chars is not None:
        if (
            isinstance(max_chars, bool)
            or not isinstance(max_chars, int)
            or max_chars < MAX_CHARS_MIN
            or max_chars > MAX_CHARS_MAX
        ):
            raise CliError(
                f"OCR: --max-chars должен быть целым числом {MAX_CHARS_MIN}..{MAX_CHARS_MAX}",
                EXIT_USAGE,
            )
        eff_max_chars = max_chars

    source = Path(str(path or "")).expanduser()
    if not source.exists():
        raise CliError(f"файл не найден: {path}", EXIT_USAGE)
    if not source.is_file():
        raise CliError(f"путь не является обычным файлом: {path}", EXIT_USAGE)
    try:
        size = source.stat().st_size
    except OSError:
        raise CliError(f"файл недоступен: {path}", EXIT_USAGE) from None
    if size > ocr_cfg.max_file_bytes:
        raise CliError(
            f"файл больше лимита OCR ({ocr_cfg.max_file_bytes} байт): {path}",
            EXIT_USAGE,
        )
    try:
        data = source.read_bytes()
    except OSError as exc:
        raise CliError(
            f"не удалось прочитать {path}: {type(exc).__name__}", EXIT_USAGE
        ) from exc

    key = str(ctx.env.get(ocr_cfg.api_key_env) or "").strip()
    if not key:
        raise CliError(
            f"нет ключа OCR: задайте переменную окружения {ocr_cfg.api_key_env}",
            EXIT_USAGE,
        )

    effective_cfg = replace(
        ocr_cfg, purpose=resolved_purpose, max_chars=eff_max_chars
    )
    engine = _build_ocr_engine(ctx, effective_cfg)

    async def _run() -> Any:
        try:
            return await engine.recognize(
                data,
                filename=source.name,
                content_type=guess_content_type(source.name),
                purpose=resolved_purpose,
            )
        finally:
            aclose = getattr(engine, "aclose", None)
            if callable(aclose):
                try:
                    closed = aclose()
                    if inspect.isawaitable(closed):
                        await closed
                except Exception:  # noqa: BLE001 — закрытие не роняет команду
                    pass

    try:
        result = asyncio.run(_run())
    except asyncio.CancelledError:
        raise CliError("OCR отменён", EXIT_RUNTIME) from None
    except Exception as exc:  # noqa: BLE001 — сбой OCR не роняет CLI
        log.warning("ocr: сбой распознавания (%s)", type(exc).__name__)
        result = None

    if result is None:
        message = "OCR не вернул текст (ошибка, пустой ответ или превышен лимит)"
        return Result(
            data={"ok": False, "error": message},
            text=message,
            code=EXIT_USAGE,
        )

    pages = list(getattr(result, "pages", ()) or ())
    text = str(getattr(result, "text", "") or "")
    payload = {
        "ok": True,
        "purpose": str(getattr(result, "purpose", resolved_purpose) or resolved_purpose),
        "page_count": int(getattr(result, "page_count", len(pages)) or 0),
        "text": text,
        "pages": pages,
        "truncated": bool(getattr(result, "truncated", False)),
    }
    return Result(data=payload, text=text)


def _gateway_dir(ctx: Context) -> Path:
    """Каталог состояния гейтвея профиля (по ``ctx.home``, не по окружению)."""
    return ctx.home / GATEWAY_DIR


def _gateway_state_file(ctx: Context) -> Path:
    return _gateway_dir(ctx) / STATE_FILENAME


def _gateway_lock_file(ctx: Context) -> Path:
    return _gateway_dir(ctx) / LOCK_FILENAME


def _gateway_config(ctx: Context) -> tuple[Config, GatewayConfig]:
    """Конфигурация профиля и разобранная секция гейтвея."""
    config = ctx.config_loader(ctx.home)
    return config, gateway_config_from_dict(getattr(config, "gateway", None))


def _gateway_locked(ctx: Context) -> bool:
    """Держит ли блокировку профиля живой процесс гейтвея.

    Проба честная: пытаемся взять блокировку без ожидания. Взяли — свободно
    (и сразу отпускаем); не взяли — гейтвей запущен. Никаких значений токенов
    и содержимого состояния здесь не читается.
    """
    probe = FileLock(_gateway_lock_file(ctx), timeout=0.0)
    if probe.acquire():
        probe.release()
        return False
    return True


def _gateway_platforms(
    gw: GatewayConfig, state: GatewayState, env: Mapping[str, str]
) -> list[dict[str, Any]]:
    """Состояние платформ: включена ли, задан ли токен (только имя), курсор."""
    rows: list[dict[str, Any]] = []
    for name in sorted(gw.platforms):
        platform = gw.platforms[name]
        token_present = bool((env.get(platform.token_env) or "").strip())
        rows.append(
            {
                "platform": name,
                "enabled": platform.enabled,
                "token_env": platform.token_env,
                "token_present": token_present,
                "group_id": platform.group_id,
                "allowed_chats": list(platform.allowed_chats),
                "require_mention": gw.addressing_policy(name).require_mention,
                "cursor": state.cursor_for(name),
            }
        )
    return rows


def _gateway_text(
    ctx: Context,
    gw: GatewayConfig,
    state: GatewayState,
    platforms: list[dict[str, Any]],
    running: bool,
    toolsets: Optional[list[str]] = None,
) -> str:
    """Человеческий отчёт о состоянии гейтвея (без секретов)."""
    lines = [
        f"гейтвей: {'включён' if gw.enabled else 'выключен (gateway.enabled)'}",
        f"профиль: {ctx.profile}",
        f"режим хода: {gw.turn_mode}, упоминание {'требуется' if gw.require_mention else 'не требуется'}",
        f"тулсеты: {', '.join(toolsets) if toolsets else 'по умолчанию (core)'}",
    ]
    if running:
        pid = f", pid {state.pid}" if state.pid else ""
        lines.append(f"процесс: запущен{pid}")
    else:
        lines.append("процесс: не запущен")
    if platforms:
        lines.append("платформы:")
        for row in platforms:
            mark = "+" if row["token_present"] else "-"
            flag = "вкл" if row["enabled"] else "выкл"
            cursor = row["cursor"] if row["cursor"] is not None else "—"
            mention = "требуется" if row.get("require_mention", gw.require_mention) else "не требуется"
            line = (
                f"  {flag} {row['platform']}: токен {mark} {row['token_env']}, "
                f"курсор {cursor}, упоминание {mention}"
            )
            chats = row.get("allowed_chats") or []
            if chats:
                line += f", чаты: {', '.join(chats)}"
            lines.append(line)
    else:
        lines.append("платформы: не настроены")
    pending = state.list_pending()
    lines.append(f"ожидают возобновления: {len(pending)}")
    for session in pending:
        lines.append(f"  {session}")
    if state.pid and not running:
        lines.append("состояние: прошлый процесс не остановился штатно (дренаж не выполнен)")
    return "\n".join(lines)


def gateway_status(ctx: Context) -> Result:
    """Состояние гейтвея профиля: без ключа модели и без сети.

    Проба блокировки честная (пытаемся взять и сразу отпускаем), поэтому
    команда может создать каталог ``gateway`` и пустой lock-файл. Состояние
    (``state.json``) она только читает.
    """
    config, gw = _gateway_config(ctx)
    state = GatewayState.load(_gateway_state_file(ctx))
    running = _gateway_locked(ctx)
    platforms = _gateway_platforms(gw, state, ctx.env)
    toolsets = [
        str(name)
        for name in (getattr(getattr(config, "toolsets", None), "enabled", None) or [])
    ]

    data = {
        "profile": ctx.profile,
        "enabled": gw.enabled,
        "running": running,
        "pid": state.pid,
        "started_at": state.started_at,
        "turn_mode": gw.turn_mode,
        "require_mention": gw.require_mention,
        "toolsets": toolsets,
        "platforms": platforms,
        "pending": state.list_pending(),
        "seen": len(state.seen),
        "stats": dict(state.stats),
        "state_path": str(_gateway_state_file(ctx)),
        "lock_path": str(_gateway_lock_file(ctx)),
    }
    return Result(
        data=data,
        text=_gateway_text(ctx, gw, state, platforms, running, toolsets),
    )


def _gateway_run_turn(
    ctx: Context,
    cache: AgentCache,
    profile: Any,
    api_key: Optional[str] = None,
    model_name: Optional[str] = None,
    *,
    target: Optional[TurnTarget] = None,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    config: Optional[Config] = None,
    hooks: Optional[Any] = None,
    health_state: Optional[Any] = None,
    active_trace_paths: Optional[set] = None,
) -> Callable[[str, str], Any]:
    """Ход гейтвея: история сессии из кэша агентов, текст — байт-в-байт.

    Возвращается объект хода целиком: движок гейтвея сам различает успех и
    сбой (``failed``/``final_response``) и решает, что отправить в чат.
    Каждый ход получает свежий транспорт (при секции ``providers``) и свой
    ``turn_id``; трасса и hooks прокидываются в ход и подагентов.
    """
    if target is None:
        target = TurnTarget(
            profile=profile, api_key=api_key or "", model_name=model_name or ""
        )
    gateway_config = config if config is not None else ctx.config_loader(ctx.home)
    trace_cfg = trace_config_from_dict(getattr(gateway_config, "trace", None))

    async def run_turn(session: str, text: str) -> Any:
        holder = cache.get(session)
        if holder is None:
            holder = _GatewaySession(active_trace_paths)
            cache.put(session, holder)
        writer = holder.trace_writer
        if trace_cfg.enabled and writer is None:
            writer, _, _ = _prepare_trace_writer(
                ctx, gateway_config, session_id=session
            )
            holder.trace_writer = writer
            if writer is not None and active_trace_paths is not None:
                try:
                    active_trace_paths.add(writer.path)
                except Exception:  # noqa: BLE001
                    pass
        turn_target = target
        if (
            target.routing is not None
            and target.route_info is not None
            and not (provider or model)
        ):
            turn_target = _target_from_routing(
                target.routing, _turn_request(gateway_config, text)
            )
        transport = _fresh_transport_for_target(
            ctx, gateway_config, turn_target, health=health_state
        )
        origin = current_turn_origin()
        if origin is None:
            origin = origin_from_session_key(session)
        result = await run_turn_once(
            ctx,
            turn_target.profile,
            turn_target.api_key,
            turn_target.model_name,
            text,
            history=holder.history,
            transport=transport,
            route_info=turn_target.route_info,
            routing=turn_target.routing,
            session_id=session,
            trace_writer=writer,
            hooks=hooks,
            source="gateway",
            health=health_state,
            origin=origin,
        )
        holder.history = list(getattr(result, "messages", None) or [])
        return result

    return run_turn


#: Базовые URL OpenAI-совместимого зрения по имени провайдера.
VISION_BASE_URLS: dict[str, str] = {
    "gigachat": "http://127.0.0.1:8787/v1",
    "openai-compatible": "https://api.openai.com/v1",
    "openrouter": "https://openrouter.ai/api/v1",
}


def _build_vision_describer(config: Config) -> Optional[OpenAIVisionDescriber]:
    """Собрать описание изображений по слоту ``auxiliary.vision``.

    ``None`` — слот не настроен (``model`` пуст) или неизвестен провайдер
    без ``base_url``: медиа получит заглушку, ход не упадёт. Ключ берётся
    только из переменной окружения ``api_key_env`` (в файл не пишется).
    """
    aux = config.aux("vision")
    model = getattr(aux, "model", None)
    if not model:
        return None
    provider = str(getattr(aux, "provider", None) or "").strip().lower()
    base_url = getattr(aux, "base_url", None) or VISION_BASE_URLS.get(provider)
    if not base_url:
        log.warning(
            "auxiliary.vision: не задан base_url и неизвестен провайдер %r — зрение выключено",
            provider or "не задан",
        )
        return None
    api_key_env = getattr(aux, "api_key_env", None)
    api_key = os.environ.get(api_key_env) if api_key_env else None
    timeout = getattr(aux, "timeout", None) or 90.0
    return OpenAIVisionDescriber(
        str(base_url),
        str(model),
        api_key=api_key,
        timeout=float(timeout),
        reasoning_effort=getattr(aux, "reasoning_effort", None),
    )


def _close_media_resource(obj: Any) -> None:
    """Best-effort закрыть объект с ``aclose()`` (sync/async)."""
    aclose = getattr(obj, "aclose", None)
    if not callable(aclose):
        return
    try:
        closed = aclose()
        if inspect.isawaitable(closed):
            asyncio.run(closed)
    except Exception:  # noqa: BLE001 — закрытие не роняет остановку
        pass


def _close_vision_describer(runtime: Any) -> None:
    """Best-effort закрыть описатель зрения и OCR-движок после гейтвея."""
    media_ingest = getattr(runtime, "media_ingest", None)
    _close_media_resource(getattr(media_ingest, "describer", None))
    _close_media_resource(getattr(media_ingest, "ocr", None))


def _build_ocr_engine(ctx: Context, cfg: OcrConfig) -> Any:
    """Собрать OCR-движок по секции ``ocr`` (или фабрикой контекста)."""
    if ctx.ocr_engine_factory is not None:
        return ctx.ocr_engine_factory(cfg, ctx.env)
    key = ""
    if cfg.api_key_env:
        key = str(ctx.env.get(cfg.api_key_env) or "").strip()
        if not key:
            key = str(os.environ.get(cfg.api_key_env) or "").strip()
    return DeepSeekOcrEngine(
        base_url=cfg.base_url,
        api_key=key or None,
        api_key_env=cfg.api_key_env,
        timeout=cfg.timeout_s,
        purpose=cfg.purpose,
        max_chars=cfg.max_chars,
        max_file_bytes=cfg.max_file_bytes,
    )


def _build_gateway_runtime(
    ctx: Context,
    gw: GatewayConfig,
    *,
    drain_seconds: Optional[float] = None,
) -> GatewayRuntime:
    """Собрать рантайм гейтвея по секции профиля.

    Порядок проверок — от дешёвых к дорогим: выключенная секция и пустой набор
    платформ отсекаются до чтения ключа модели, чтобы `gateway run` без
    настроек не выглядел как сбой провайдера.
    """
    if not gw.enabled:
        raise CliError(
            "гейтвей выключен: задайте gateway.enabled: true и платформы в конфигурации",
            EXIT_USAGE,
        )
    adapters = build_adapters(gw, ctx.env)  # без токена — ConfigError с именем переменной
    if not adapters:
        raise CliError(
            "гейтвей включён, но ни одна платформа не включена "
            "(gateway.platforms.<платформа>.enabled)",
            EXIT_USAGE,
        )
    config = ctx.config_loader(ctx.home)
    trace_cfg = trace_config_from_dict(getattr(config, "trace", None))
    sessions_cfg = _memory_sessions(config)
    sources_cfg = _memory_sources(config)
    source_memory: Optional[SourceMemory] = None
    if sources_cfg.enabled:
        try:
            source_memory = SourceMemory(
                SourceStore(sources_database_path(ctx.home)),
                config=sources_cfg,
            )
        except Exception as exc:  # noqa: BLE001 — память источников не роняет запуск
            log.warning(
                "Память источников не собрана (%s)", type(exc).__name__
            )
            source_memory = None
    summary_updater: Optional[Callable[[str], Any]] = None
    if sessions_cfg.enabled and sessions_cfg.summaries:
        def summary_updater(session_id: str) -> None:  # noqa: E306
            _update_summary_best_effort(ctx, session_id, sessions_cfg)
    hooks_dispatcher, hooks_cfg = _cli_hooks(config)
    health_state = _new_cli_health_state(ctx, config)
    trace_retention: Optional[Callable[[], Any]] = None
    active_trace_paths: set[Path] = set()
    if trace_cfg.enabled:
        traces_dir = Path(ctx.home) / TRACES_DIR

        def _retention() -> Any:
            # Защищаем все активные трассы сессий, а не только одну.
            return apply_retention(
                traces_dir, trace_cfg, active_paths=set(active_trace_paths)
            )

        trace_retention = _retention
    voice_cfg = voice_config_from_dict(getattr(config, "voice", None))
    voice_ingest = None
    if voice_cfg.enabled and voice_cfg.stt is not None:
        try:
            voice_service = _build_voice_service_for(ctx, voice_cfg)
        except VoiceError as exc:
            raise _voice_cli_error(exc) from exc
        voice_ingest = VoiceIngest(voice_service)
    vision_describer = _build_vision_describer(config)
    ocr_cfg = ocr_config_from_dict(getattr(config, "ocr", None))
    if ocr_cfg.enabled:
        ocr_engine = _build_ocr_engine(ctx, ocr_cfg)
        media_ingest = MediaIngest(
            vision_describer, ocr=ocr_engine, ocr_config=ocr_cfg
        )
    else:
        media_ingest = MediaIngest(vision_describer)
    target = resolve_turn_target(ctx, config, health=health_state)
    cache = AgentCache()
    runtime = GatewayRuntime(
        adapters,
        run_turn=_gateway_run_turn(
            ctx,
            cache,
            target.profile,
            target.api_key,
            target.model_name,
            target=target,
            config=config,
            hooks=hooks_dispatcher,
            health_state=health_state,
            active_trace_paths=active_trace_paths,
        ),
        state=GatewayState.load(_gateway_state_file(ctx)),
        # Пишем туда же, откуда читает `gateway status`.
        state_path=_gateway_state_file(ctx),
        authorizer=build_authorizer(gw),
        guard=gw.session_guard(),
        addressing=gw.addressing_policy(),
        addressing_by_platform={
            platform.name: gw.addressing_policy(platform.name)
            for platform in gw.enabled_platforms()
        },
        event_command_handler=handle_builtin_command,
        poll_timeout=gw.poll_timeout,
        drain_seconds=gw.drain_seconds if drain_seconds is None else drain_seconds,
        max_concurrent_turns=gw.max_concurrent_turns,
        resume_prompt=gw.resume_prompt,
        lock=FileLock(_gateway_lock_file(ctx), timeout=0.0),
        voice_ingest=voice_ingest,
        lifecycle_hooks=hooks_dispatcher,
        trace_retention=trace_retention,
        source_memory=source_memory,
        summary_updater=summary_updater,
        media_ingest=media_ingest,
    )
    # Для слива/закрытия dispatcher в gateway_run (вне конструктора runtime).
    runtime._prokop_cli_hooks = (hooks_dispatcher, hooks_cfg)  # type: ignore[attr-defined]
    runtime._prokop_cli_sources = source_memory  # type: ignore[attr-defined]
    return runtime


def gateway_run(
    ctx: Context,
    *,
    once: bool = False,
    drain_seconds: Optional[float] = None,
) -> Result:
    """Запустить гейтвей: подключение, опрос платформ (``once`` — один проход)."""
    config, gw = _gateway_config(ctx)
    if ctx.gateway_runtime_factory is not None:
        runtime = ctx.gateway_runtime_factory()
    else:
        runtime = _build_gateway_runtime(ctx, gw, drain_seconds=drain_seconds)

    try:
        asyncio.run(runtime.run(once=once))
    except LockError as exc:
        raise CliError(f"гейтвей уже запущен: {exc}", EXIT_RUNTIME) from exc
    except GatewayConnectionError as exc:
        # Отказ входа в платформу — сбой исполнения (код 2), не конфигурации:
        # токен может быть верным, а доступа/сети нет.
        raise CliError(str(exc), EXIT_RUNTIME) from exc
    finally:
        pair = getattr(runtime, "_prokop_cli_hooks", None)
        if pair is not None:
            dispatcher, hooks_cfg = pair
            try:
                dispatcher.drain(hooks_cfg.drain_timeout_s)
            except Exception:  # noqa: BLE001 — слив hooks не роняет остановку
                pass
            try:
                dispatcher.close()
            except Exception:  # noqa: BLE001
                pass
        source_memory = getattr(runtime, "_prokop_cli_sources", None)
        close_sources = getattr(
            getattr(source_memory, "store", None), "close", None
        )
        if callable(close_sources):
            try:
                close_sources()
            except Exception:  # noqa: BLE001 — закрытие источников не роняет остановку
                pass
        _close_vision_describer(runtime)

    state = getattr(runtime, "state", None)
    platforms = [adapter.platform for adapter in getattr(runtime, "adapters", [])]
    data = {
        "profile": ctx.profile,
        "once": bool(once),
        "platforms": platforms,
        "stats": dict(getattr(state, "stats", {}) or {}),
        "pending": state.list_pending() if state is not None else [],
        "model": getattr(config.model, "model", None),
    }
    text = "гейтвей остановлен"
    if state is not None and state.pending_count():
        text += f": сессий ожидает возобновления — {state.pending_count()}"
    return Result(data=data, text=text)
