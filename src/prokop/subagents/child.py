"""Сборка и прогон дочернего хода.

Ребёнок получает свежий разговор (``history=[]``), свежий транспорт под свою
модель (или наследует модель родителя), собственный системный промпт из цели и
контекста, тулсеты родителя за вычетом заблокированных (память — по префиксу
``memory_``) и бюджет из среза ``child_*``; итерации идут в общий счётчик
дерева. Память по умолчанию ``off`` (``turn.memory is None``); ``inherit``
подключает read-only обёртку, где запись и ``sync_turn`` — no-op. ``run_child``
переводит исход хода в статус субагента: провал → ``FAILED``, исчерпанный
бюджет (ребёнка или дерева) без содержательного ответа → ``TRUNCATED``,
отмена → ``STOPPED``. В режиме ``verify = "self"`` успешный ребёнок делает
второй ход с ``SELF_CHECK_PROMPT``: сводка остаётся сводкой первого хода, а
вердикт только дополняет результат.
"""

from __future__ import annotations

import asyncio
from typing import Any, Iterable, Optional

from prokop.loop.budgets import Budgets
from prokop.loop.system_prompt import SystemPromptState, build_tail_part, prompt_hash
from prokop.loop.turn import DEFAULT_MAX_ITERATIONS, AgentTurn, TurnResult
from prokop.providers.config import ProvidersConfig, providers_config_from_dict
from prokop.providers.factory import build_provider_transport
from prokop.providers.profile import ProviderProfile
from prokop.subagents.budget import IterationBudget
from prokop.subagents.config import CHILD_MEMORY_INHERIT, SubagentsConfig
from prokop.subagents.isolation import build_child_system_prompt, filter_child_tools
from prokop.subagents.model import ChildSpec, SubagentResult, SubagentStatus
from prokop.subagents.tool import delegation_tool_schema
from prokop.subagents.verify import (
    SELF_CHECK_PROMPT,
    VERIFY_OFF,
    VERIFY_PURPOSE,
    VERIFY_SELF,
    deterministic_precheck,
    log_verify_skip,
    normalize_verify_mode,
    parse_verdict,
)
from prokop.tools.registry import ToolRegistry
from prokop.tools.toolsets import restrict_registry
from prokop.transport.base import ModelTransport
from prokop.transport.http_transport import ChatCompletionsTransport

#: Предел длины сводки ребёнка (символы); длиннее — обрезается с многоточием.
SUMMARY_MAX_CHARS = 4000

#: Идентичность ребёнка по умолчанию (уходит в промпт только при пересборке).
CHILD_IDENTITY = "Субагент"

#: Платформа ребёнка: отделяет хвост системного промпта от родительского.
CHILD_PLATFORM = "subagent"

#: Текст сводки, если бюджет исчерпан без содержательного ответа.
TRUNCATED_SUMMARY = "работа усечена по бюджету итераций"

#: Текст сводки, если ребёнок остановлен владельцем.
STOPPED_SUMMARY = "остановлен владельцем"

#: Read-only инструменты памяти, доступные ребёнку в режиме ``inherit``.
READONLY_MEMORY_TOOL_NAMES = frozenset({"memory_search"})


class TreeBudgets(Budgets):
    """Бюджеты хода ребёнка, итерации которых идут в общий счётчик дерева.

    Итерация разрешена, только если её допускает и личный бюджет ребёнка
    (``TreeBoundBudget``), и бюджет дерева; каждый вызов модели учитывается
    движком дерева. Настенный лимит и потолок стоимости — из секции
    ``subagents``, как у обычного хода.
    """

    def __init__(
        self,
        iteration: Optional[IterationBudget],
        *,
        run_budget_seconds: Optional[float] = None,
        cost_budget: Optional[float] = None,
    ) -> None:
        super().__init__(
            iteration_budget=getattr(iteration, "limit", None),
            run_budget_seconds=run_budget_seconds,
            cost_budget=cost_budget,
        )
        self._iteration = iteration

    def can_call_model(self) -> bool:
        if self._iteration is not None and not self._iteration.can_call_model():
            return False
        return super().can_call_model()

    def consume_iteration(self) -> None:
        super().consume_iteration()
        if self._iteration is not None:
            self._iteration.consume_iteration()


class ReadOnlyMemory:
    """Память ребёнка в режиме ``inherit``: чтение разрешено, запись — no-op.

    ``prefetch``/``memory_search`` идут в память родителя, ``sync_turn`` и
    инструменты записи ничего не делают: ребёнок не меняет общую память.
    """

    def __init__(self, parent: Any) -> None:
        self._parent = parent

    async def init(self, **kwargs: Any) -> None:
        return None

    async def prefetch(self, query: str) -> str:
        return await self._parent.prefetch(query)

    async def queue_prefetch(self, query: str) -> None:
        return None

    def tool_schemas(self) -> list[dict[str, Any]]:
        try:
            schemas = self._parent.tool_schemas()
        except Exception:  # noqa: BLE001 — память не отменяет ход
            return []
        return [
            schema
            for schema in schemas
            if _schema_name(schema) in READONLY_MEMORY_TOOL_NAMES
        ]

    async def handle_tool_call(self, name: str, args: dict[str, Any]) -> Optional[str]:
        if name in READONLY_MEMORY_TOOL_NAMES:
            return await self._parent.handle_tool_call(name, args)
        return None

    async def sync_turn(self, *args: Any, **kwargs: Any) -> None:
        return None

    async def shutdown(self) -> None:
        return None

    def system_prompt_block(self) -> str:
        return ""


def _schema_name(schema: Any) -> str:
    if not isinstance(schema, dict):
        return ""
    function = schema.get("function")
    if not isinstance(function, dict):
        return ""
    return str(function.get("name") or "")


def build_child_memory(spec: ChildSpec, parent_memory: Optional[Any]) -> Optional[Any]:
    """Память ребёнка по режиму ``child_memory``.

    ``off`` — собственной памяти нет (``None``); ``inherit`` — read-only
    обёртка над памятью родителя. Без памяти родителя наследовать нечего.
    """
    if parent_memory is None:
        return None
    config = spec.config or SubagentsConfig()
    if config.child_memory == CHILD_MEMORY_INHERIT:
        return ReadOnlyMemory(parent_memory)
    return None


def _visible_schemas(
    schemas: list[dict[str, Any]],
    tool_registry: Optional[ToolRegistry],
    memory: Optional[Any],
) -> list[dict[str, Any]]:
    """Оставить только схемы с обработчиком (реестр или память ребёнка).

    Без реестра фильтровать нечем — схемы доверяются вызывающему.
    """
    if tool_registry is None:
        return schemas
    memory_names = {
        _schema_name(schema) for schema in (memory.tool_schemas() if memory else [])
    }
    visible: list[dict[str, Any]] = []
    for schema in schemas:
        name = _schema_name(schema)
        if tool_registry.get(name) is not None or name in memory_names:
            visible.append(schema)
    return visible


def _coerce_providers_config(value: Any) -> ProvidersConfig:
    if value is None:
        return ProvidersConfig()
    if isinstance(value, ProvidersConfig):
        return value
    if isinstance(value, dict):
        return providers_config_from_dict(value)
    if hasattr(value, "providers") and not hasattr(value, "retry"):
        return providers_config_from_dict(getattr(value, "providers"))
    if hasattr(value, "retry") and hasattr(value, "fallback"):
        return value  # type: ignore[return-value]
    return ProvidersConfig()


def build_child_transport(
    profile: ProviderProfile,
    *,
    api_key: Optional[str] = None,
    providers_config: Optional[Any] = None,
    model: Optional[str] = None,
    env: Optional[Any] = None,
    transport_factory: Optional[Any] = None,
    health: Optional[Any] = None,
    health_path: Optional[Any] = None,
    now_fn: Optional[Any] = None,
    sleep_fn: Optional[Any] = None,
) -> ModelTransport:
    """Свежий транспорт ребёнка: ``ResilientTransport`` с пулом ключей.

    Цепочка провайдеров для ребёнка не строится (``chain=[]``): повторы и
    ротация ключей внутри своего провайдера. Без новых секций конфигурации
    поведение прежнее (те же запросы, health-файл не создаётся).
    """
    factory = transport_factory or ChatCompletionsTransport
    pconfig = _coerce_providers_config(providers_config)
    return build_provider_transport(
        profile,
        model=model,
        api_key=api_key,
        env=env,
        providers_config=pconfig,
        transport_factory=factory,
        health=health,
        health_path=health_path,
        now_fn=now_fn,
        sleep_fn=sleep_fn,
        chain=[],
    )


def build_child_turn(
    spec: ChildSpec,
    *,
    profile: ProviderProfile,
    api_key: Optional[str] = None,
    parent_model: Optional[str] = None,
    transport: Optional[ModelTransport] = None,
    parent_tools: Iterable[dict] = (),
    tool_registry: Optional[ToolRegistry] = None,
    parent_memory: Optional[Any] = None,
    iteration_budget: Optional[IterationBudget] = None,
    cost_per_1k_in: float = 0.0,
    cost_per_1k_out: float = 0.0,
    identity: str = CHILD_IDENTITY,
    platform: str = CHILD_PLATFORM,
    routing: Optional[Any] = None,
    providers_config: Optional[Any] = None,
    trace_writer: Optional[Any] = None,
    trace_factory: Optional[Any] = None,
    hooks: Optional[Any] = None,
    hook_dispatcher: Optional[Any] = None,
    parent_turn_id: Optional[str] = None,
    depth: Optional[int] = None,
    env: Optional[Any] = None,
    transport_factory: Optional[Any] = None,
    reasoning_effort: Optional[str] = None,
) -> AgentTurn:
    """Собрать изолированный ход ребёнка по его описанию.

    ``transport`` инжектируется в тестах; без него строится свежий транспорт под
    профиль. ``iteration_budget`` — зарезервированный движком ``TreeBoundBudget``:
    итерации ребёнка идут в общий счётчик дерева. Тарифы ``cost_per_1k_*``
    включают счёт себестоимости, чтобы ``child_cost_budget`` реально работал.
    ``parent_memory`` подключается только в режиме ``child_memory = inherit`` и
    только на чтение; в режиме ``off`` ``turn.memory`` остаётся ``None``.

    ``routing`` (``RoutingSession``) включает модельный роутер: если явная
    модель ребёнка (``ChildSpec.model``/``child_model``) не задана, модель и
    провайдер берутся из маршрута ``subagent`` (``TaskRequest(is_subagent=True)``),
    транспорт — :class:`RoutedTransport`. Явная модель важнее роутера, а без
    ``routing`` поведение прежнее.
    """
    config = spec.config or SubagentsConfig()
    parent_tool_list = list(parent_tools)
    explicit_model = spec.effective_model()
    decision: Optional[Any] = None
    if routing is not None and explicit_model is None:
        from prokop.routing.classifier import TaskRequest
        from prokop.routing.router import RoutingError

        decision = routing.decide(
            TaskRequest(
                text=spec.goal or "",
                has_tools=bool(
                    parent_tool_list and getattr(spec, "allow_tools", True)
                ),
                is_subagent=True,
            )
        )
        getter = getattr(getattr(routing, "registry", None), "get", None)
        resolved = getter(decision.provider) if getter is not None else None
        if resolved is None:
            raise RoutingError(
                f"провайдер {decision.provider!r} модели {decision.model!r} "
                "не найден в реестре"
            )
        # Провайдер решения — всегда профиль решения (не родительский):
        # транспорт и хвост системного промпта обязаны быть согласованы.
        profile = resolved
        model = decision.model
    else:
        model = explicit_model or parent_model or "unknown-model"
    provider_name = profile.name
    platform_name = platform

    prompt = build_child_system_prompt(
        goal=spec.goal, context=spec.context, role=spec.role
    )
    tail = build_tail_part(model=model, provider=provider_name, platform=platform_name)
    system_prompt = SystemPromptState(content=prompt, tail_hash=prompt_hash(tail))

    memory = build_child_memory(spec, parent_memory)
    # Проверяющему инструменты не выдаются вовсе: ни схем, ни реестра, ни
    # инструментов памяти. Обычный ребёнок собирает набор как раньше.
    schemas: list[dict[str, Any]] = []
    if getattr(spec, "allow_tools", True):
        schemas = filter_child_tools(
            parent_tool_list,
            role=spec.role,
            orchestration_enabled=config.orchestration_enabled,
            delegation_tool=delegation_tool_schema(),
        )
        if memory is not None:
            schemas = [*schemas, *memory.tool_schemas()]
        schemas = _visible_schemas(schemas, tool_registry, memory)
    registry: Optional[ToolRegistry] = None
    if tool_registry is not None:
        registry = restrict_registry(tool_registry, schemas)

    if iteration_budget is not None:
        budgets: Budgets = TreeBudgets(
            iteration_budget,
            run_budget_seconds=config.child_wall_seconds,
            cost_budget=config.child_cost_budget,
        )
        max_iterations = (
            getattr(iteration_budget, "limit", None)
            or config.child_iteration_budget
            or DEFAULT_MAX_ITERATIONS
        )
    else:
        budgets = Budgets(
            iteration_budget=config.child_iteration_budget,
            run_budget_seconds=config.child_wall_seconds,
            cost_budget=config.child_cost_budget,
        )
        max_iterations = config.child_iteration_budget or DEFAULT_MAX_ITERATIONS
    # Проверяющий выносит вердикт одним вызовом модели.
    if getattr(spec, "purpose", "work") == VERIFY_PURPOSE:
        max_iterations = 1
    if transport is not None:
        child_transport = transport
    elif decision is not None:
        child_transport = routing.build_transport(decision)
    else:
        child_transport = build_child_transport(
            profile,
            api_key=api_key,
            providers_config=providers_config,
            model=model,
            env=env,
            transport_factory=transport_factory,
        )

    child_depth = int(spec.depth if depth is None else max(0, int(depth)))
    return AgentTurn(
        transport=child_transport,
        tool_registry=registry,
        memory=memory,
        system_prompt=system_prompt,
        identity=identity,
        model=model,
        provider=provider_name,
        platform=platform_name,
        tool_schemas=schemas,
        max_iterations=max_iterations,
        budgets=budgets,
        history=[],
        cost_per_1k_in=cost_per_1k_in,
        cost_per_1k_out=cost_per_1k_out,
        trace_writer=trace_writer,
        trace_factory=trace_factory,
        hooks=hooks or hook_dispatcher,
        source=platform_name,
        parent_turn_id=parent_turn_id,
        depth=child_depth,
        reasoning_effort=reasoning_effort,
    )


def truncate_summary(text: Optional[str], limit: int = SUMMARY_MAX_CHARS) -> str:
    """Обрезать сводку до предела, сохранив многоточие."""
    body = (text or "").strip()
    if limit <= 0 or len(body) <= limit:
        return body
    return body[: max(0, limit - 1)].rstrip() + "…"


def _tree_exhausted(spec: ChildSpec) -> bool:
    """Исчерпан ли общий бюджет дерева (итерации, время или стоимость)."""
    tree = spec.tree
    return bool(tree is not None and getattr(tree, "exhausted", False))


def _budget_exhausted(budgets: Budgets, result: TurnResult) -> bool:
    """Исчерпан ли бюджет ребёнка без содержательного ответа модели.

    Настенный бюджет и стоимость — усечение сразу. Итерации: если лимит выбран
    полностью, ход признаётся усечённым только когда модель не выдала финального
    ответа (в том числе после грациозного вызова) — иначе ребёнок успел закончить.
    """
    if budgets.wall_time_exceeded() or budgets.cost_exceeded():
        return True
    if budgets.iteration_budget is None:
        return False
    if budgets.iterations_used < budgets.iteration_budget:
        return False
    return not (result.final_response or "").strip()


def _last_text(result: TurnResult) -> Optional[str]:
    for message in reversed(result.messages or []):
        if message.role == "assistant" and message.content:
            return message.content
    return None


def effective_verify_mode(spec: ChildSpec) -> str:
    """Режим верификации ребёнка: явный в описании, иначе из секции ``subagents``."""
    raw = spec.verify
    if raw is None:
        config = spec.config
        raw = config.verify if config is not None else VERIFY_OFF
    return normalize_verify_mode(raw)


def _verify_skip_reason(spec: ChildSpec, budgets: Budgets) -> Optional[str]:
    """Причина пропуска самопроверки или ``None``, если бюджет позволяет ход.

    Причина возвращается текстом (статус/лимит), чтобы её можно было записать
    в журнал: исчерпанный бюджет дерева, настенный/стоимостный потолок или
    выбранный лимит итераций означают пропуск верификации.
    """
    tree = spec.tree
    if tree is not None and getattr(tree, "exhausted", False):
        return "бюджет дерева исчерпан"
    if budgets.wall_time_exceeded():
        return "настенный бюджет ребёнка исчерпан"
    if budgets.cost_exceeded():
        return "стоимостный бюджет ребёнка исчерпан"
    limit = getattr(budgets, "iteration_budget", None)
    if limit is not None:
        try:
            ceiling = max(0, int(limit))
        except (TypeError, ValueError):
            ceiling = 0
        if budgets.iterations_used >= ceiling:
            return "лимит итераций ребёнка исчерпан"
    if not budgets.can_call_model():
        return "вызов модели запрещён бюджетом"
    return None


async def run_child(
    spec: ChildSpec,
    *,
    profile: ProviderProfile,
    api_key: Optional[str] = None,
    parent_model: Optional[str] = None,
    transport: Optional[ModelTransport] = None,
    parent_tools: Iterable[dict] = (),
    tool_registry: Optional[ToolRegistry] = None,
    parent_memory: Optional[Any] = None,
    iteration_budget: Optional[IterationBudget] = None,
    cost_per_1k_in: float = 0.0,
    cost_per_1k_out: float = 0.0,
    subagent_id: Optional[str] = None,
    routing: Optional[Any] = None,
    providers_config: Optional[Any] = None,
    trace_writer: Optional[Any] = None,
    trace_factory: Optional[Any] = None,
    hooks: Optional[Any] = None,
    hook_dispatcher: Optional[Any] = None,
    parent_turn_id: Optional[str] = None,
    depth: Optional[int] = None,
    env: Optional[Any] = None,
    transport_factory: Optional[Any] = None,
    reasoning_effort: Optional[str] = None,
) -> SubagentResult:
    """Выполнить дочерний ход и вернуть самодостаточный результат.

    Провал вызова модели → ``FAILED``; исчерпанный бюджет ребёнка **или
    дерева** без содержательного ответа → ``TRUNCATED`` с частичной сводкой;
    отмена → ``STOPPED``. Память родителя читается только при
    ``child_memory = inherit`` и никогда не пишется. ``routing`` передаётся в
    :func:`build_child_turn` (модельный роутер для ребёнка без явной модели).
    """
    turn = build_child_turn(
        spec,
        profile=profile,
        api_key=api_key,
        parent_model=parent_model,
        transport=transport,
        parent_tools=parent_tools,
        tool_registry=tool_registry,
        parent_memory=parent_memory,
        iteration_budget=iteration_budget,
        cost_per_1k_in=cost_per_1k_in,
        cost_per_1k_out=cost_per_1k_out,
        routing=routing,
        providers_config=providers_config,
        trace_writer=trace_writer,
        trace_factory=trace_factory,
        hooks=hooks,
        hook_dispatcher=hook_dispatcher,
        parent_turn_id=parent_turn_id,
        depth=depth,
        env=env,
        transport_factory=transport_factory,
        reasoning_effort=reasoning_effort,
    )

    try:
        result = await turn.run(spec.goal)
    except asyncio.CancelledError:
        return SubagentResult(
            goal=spec.goal,
            context=spec.context,
            role=spec.role,
            status=SubagentStatus.STOPPED.value,
            summary=STOPPED_SUMMARY,
            api_calls=turn.budgets.iterations_used,
            model=turn.model,
            subagent_id=subagent_id,
        )

    if result.failed:
        status = SubagentStatus.FAILED.value
    elif _tree_exhausted(spec) or _budget_exhausted(turn.budgets, result):
        status = SubagentStatus.TRUNCATED.value
    else:
        status = SubagentStatus.DONE.value

    summary = truncate_summary(result.final_response or _last_text(result))
    if not summary and status == SubagentStatus.TRUNCATED.value:
        summary = TRUNCATED_SUMMARY
    error = result.error if status == SubagentStatus.FAILED.value else None

    api_calls = result.api_calls
    verified: Optional[bool] = None
    verify_mode = ""
    verify_issues: list[str] = []
    verify_correction = ""

    # Самопроверка (``self``): второй ход того же ребёнка. Доставленная сводка
    # остаётся сводкой первого хода — вердикт лишь дополняет результат.
    if (
        effective_verify_mode(spec) == VERIFY_SELF
        and status == SubagentStatus.DONE.value
    ):
        candidate = SubagentResult(goal=spec.goal, status=status, summary=summary)
        skip_reason = deterministic_precheck(candidate)
        if skip_reason is None:
            skip_reason = _verify_skip_reason(spec, turn.budgets)
        if skip_reason is not None:
            log_verify_skip(VERIFY_SELF, skip_reason, subagent_id=subagent_id)
        else:
            try:
                check = await turn.run(SELF_CHECK_PROMPT)
            except asyncio.CancelledError:
                return SubagentResult(
                    goal=spec.goal,
                    context=spec.context,
                    role=spec.role,
                    status=SubagentStatus.STOPPED.value,
                    summary=STOPPED_SUMMARY,
                    api_calls=turn.budgets.iterations_used,
                    model=turn.model,
                    subagent_id=subagent_id,
                )
            api_calls += check.api_calls
            answer = None
            if not check.failed:
                answer = check.final_response or _last_text(check)
            verdict = parse_verdict(answer)
            if verdict is not None:
                verified = bool(verdict.ok)
                verify_mode = VERIFY_SELF
                verify_issues = list(verdict.issues)
                verify_correction = "" if verdict.ok else (verdict.corrected or "")
            else:
                log_verify_skip(
                    VERIFY_SELF,
                    "вердикт не разобран",
                    subagent_id=subagent_id,
                )

    return SubagentResult(
        goal=spec.goal,
        context=spec.context,
        role=spec.role,
        status=status,
        summary=summary,
        api_calls=api_calls,
        model=turn.model,
        error=error,
        subagent_id=subagent_id,
        verified=verified,
        verify_mode=verify_mode,
        verify_issues=verify_issues,
        verify_correction=verify_correction,
    )
