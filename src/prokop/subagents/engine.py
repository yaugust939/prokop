"""Движок делегирования: роли, глубина, дерево-бюджет, реестр и параллельность.

Порождение ребёнка инжектируется колбэком. Предпочтителен
``spawn_child(spec: ChildSpec)``: ребёнок получает самодостаточное описание
(цель, контекст, роль, глубину, снимок конфигурации и бюджет дерева) и не читает
состояние родителя. Старый ``spawn_fn(goal, context, role)`` поддержан для
совместимости.

Резервирование детей идёт через общий :class:`DelegationTree`: при исчерпании
бюджета дерева порождение отклоняется с ``ok: false`` и текстом
«бюджет дерева исчерпан». Логика глубины, ролей, потолка детей, реестра, очереди
завершений и параллельного исполнения пакета реализована автономно.

Верификация сводки (``subagents.verify = "reviewer"``) выполняется после
статуса ребёнка и до постановки сводки в очередь завершений: отдельный
``leaf``-ребёнок без инструментов получает вердикт в границах бюджета дерева.
Отказ не меняет статус и не блокирует доставку — результат лишь получает поля
``verified``/``verify_issues``/``verify_correction``.
"""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any, Awaitable, Callable, Optional

from prokop.subagents.config import SubagentsConfig
from prokop.subagents.model import (
    ChildSpec,
    SubagentRecord,
    SubagentResult,
    SubagentStatus,
    new_subagent_id,
)
from prokop.subagents.queue import CompletionQueue
from prokop.subagents.registry import RegistrySaturatedError, SubagentRegistry
from prokop.subagents.roles import Role, RoleError, resolve_role, validate_depth
from prokop.subagents.tree import DelegationTree, TreeExhaustedError
from prokop.subagents.verify import (
    VERIFY_OFF,
    VERIFY_PURPOSE,
    VERIFY_REVIEWER,
    build_reviewer_spec,
    deterministic_precheck,
    log_verify_skip,
    normalize_verify_mode,
    parse_verdict,
)

#: Колбэк порождения ребёнка (совместимость): (цель, контекст, роль) -> результат.
SpawnFn = Callable[[str, str, str], Awaitable[SubagentResult]]

#: Предпочтительный колбэк: описание ребёнка -> результат.
ChildSpawnFn = Callable[[ChildSpec], Awaitable[SubagentResult]]


class DelegationEngine:
    """Оркестрация порождения и управления субагентами."""

    def __init__(
        self,
        *,
        spawn_fn: Optional[SpawnFn] = None,
        spawn_child: Optional[ChildSpawnFn] = None,
        config: Optional[SubagentsConfig] = None,
        depth: int = 0,
        owner: Optional[str] = None,
        tree: Optional[DelegationTree] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        #: Предпочтительный колбэк (получает ChildSpec).
        self.spawn_child = spawn_child
        #: Старый колбэк: используется, только если новый не задан.
        self.spawn_fn = spawn_fn
        self.config = config or SubagentsConfig()
        #: Глубина вложенности текущего агента (у корня — 0).
        self.depth = depth
        self.owner = owner
        #: Дерево бюджета: по умолчанию собирается из секции ``subagents``.
        self.tree = tree if tree is not None else DelegationTree.from_config(
            self.config, clock=clock
        )
        self.registry = SubagentRegistry(self.config.max_children)
        self.completions = CompletionQueue()
        self._tasks: dict[str, asyncio.Task] = {}
        self._tasks_lock = threading.Lock()
        #: Счётчики верификации сводок (режим ``reviewer`` в этом движке).
        self._verify_stats: dict[str, Any] = {
            "mode": normalize_verify_mode(getattr(self.config, "verify", VERIFY_OFF)),
            "spawned": 0,
            "api_calls": 0,
            "tokens_in": 0,
            "tokens_out": 0,
            "cost": 0.0,
            "ok": 0,
            "rejected": 0,
            "skipped": 0,
            "skipped_reasons": {},
        }

    # --- публичное API ------------------------------------------------------

    async def delegate(
        self,
        *,
        goal: Optional[str] = None,
        context: str = "",
        role: str | Role = Role.LEAF.value,
        tasks: Optional[list[dict[str, Any]]] = None,
    ) -> dict[str, Any]:
        """Породить одиночную цель или пакет задач; вернуть квитанцию."""
        if tasks:
            try:
                return await self._spawn_batch(tasks)
            except TreeExhaustedError as exc:
                return {"ok": False, "error": str(exc)}
        if not goal or not goal.strip():
            return {"ok": False, "error": "пустая цель делегирования"}
        try:
            subagent_id = await self._spawn_single(goal, context, role)
        except TreeExhaustedError as exc:
            return {"ok": False, "error": str(exc)}
        return {
            "ok": True,
            "delegation_id": subagent_id,
            "subagent_ids": [subagent_id],
        }

    async def handle_action(self, action: str, **kwargs: Any) -> dict[str, Any]:
        """Единая точка входа инструмента делегирования."""
        if action == "spawn":
            try:
                return await self.delegate(
                    goal=kwargs.get("goal"),
                    context=kwargs.get("context") or "",
                    role=kwargs.get("role") or Role.LEAF.value,
                    tasks=kwargs.get("tasks"),
                )
            except (RegistrySaturatedError, RoleError) as exc:
                return {"ok": False, "error": str(exc)}
        if action == "list":
            return {"ok": True, "subagents": self.list()}
        if action == "steer":
            ok = self.steer(kwargs.get("subagent_id"), kwargs.get("steer") or "")
            return {"ok": ok}
        if action == "stop":
            ok = self.stop(kwargs.get("subagent_id"))
            return {"ok": ok}
        return {"ok": False, "error": f"неизвестное действие: {action}"}

    # --- управление -----------------------------------------------------------

    def list(self) -> list[dict[str, Any]]:
        """Список активных субагентов."""
        return self.registry.list()

    def stop(self, subagent_id: Optional[str]) -> bool:
        """Остановить субагента: пометить и отменить его задачу."""
        if not subagent_id or not self.registry.stop(subagent_id):
            return False
        task = self._tasks.get(subagent_id)
        if task is not None and not task.done():
            task.cancel()
        return True

    def steer(self, subagent_id: Optional[str], text: str) -> bool:
        """Подрулить субагента текстом."""
        if not subagent_id:
            return False
        return self.registry.steer(subagent_id, text)

    def verify_stats(self) -> dict[str, Any]:
        """Счётчики верификации сводок (режимы ``reviewer`` этого движка).

        ``mode`` — режим из секции; ``spawned``/``api_calls``/``tokens_*``/
        ``cost`` — расход проверяющих; ``ok``/``rejected`` — исходы вердиктов;
        ``skipped`` и ``skipped_reasons`` — сколько проверок не запускалось и
        почему (предфильтр, бюджет, нет вердикта). Токены и стоимость берутся
        из результата проверяющего, если транспорт их отдал.
        """
        stats = dict(self._verify_stats)
        stats["skipped_reasons"] = dict(self._verify_stats["skipped_reasons"])
        return stats

    # --- порождение ------------------------------------------------------------

    async def _spawn_single(self, goal: str, context: str, role: str | Role) -> str:
        self._validate_spawn(role)
        resolved = resolve_role(role, orchestration_enabled=self.config.orchestration_enabled)
        record = SubagentRecord(
            id=new_subagent_id(),
            goal=goal,
            role=resolved.value,
            owner=self.owner,
        )
        self.registry.register(record)
        budget = self.tree.reserve_child(
            child_limit=self.config.child_iteration_budget
        )
        if budget is None:
            self.registry.remove(record.id)
            raise TreeExhaustedError()
        child = self._launch_child(record, goal, context, resolved.value, budget)
        asyncio.create_task(self._deliver(child))
        return record.id

    async def _spawn_batch(self, items: list[dict[str, Any]]) -> dict[str, Any]:
        if not items:
            return {"ok": False, "error": "пустой пакет задач"}
        specs: list[tuple[SubagentRecord, str, str, str]] = []
        try:
            for item in items:
                goal = (item.get("goal") or "").strip()
                if not goal:
                    raise RoleError("в пакете есть задача с пустой целью")
                role = item.get("role") or Role.LEAF.value
                self._validate_spawn(role)
                resolved = resolve_role(
                    role, orchestration_enabled=self.config.orchestration_enabled
                )
                record = SubagentRecord(
                    id=new_subagent_id(),
                    goal=goal,
                    role=resolved.value,
                    owner=self.owner,
                )
                self.registry.register(record)
                specs.append((record, goal, item.get("context") or "", resolved.value))
            if not self.tree.reserve_children(len(specs)):
                raise TreeExhaustedError()
        except (RegistrySaturatedError, RoleError):
            for record, *_ in specs:
                self.registry.remove(record.id)
            raise

        delegation_id = new_subagent_id()
        child_tasks = [
            self._launch_child(record, goal, context, role)
            for record, goal, context, role in specs
        ]
        asyncio.create_task(self._deliver_batch(delegation_id, child_tasks))
        return {
            "ok": True,
            "delegation_id": delegation_id,
            "subagent_ids": [record.id for record, *_ in specs],
            "parallel": True,
        }

    def _validate_spawn(self, role: str | Role) -> None:
        validate_depth(self.depth + 1, self.config.max_depth)

    # --- исполнение ребёнка -------------------------------------------------------

    def _launch_child(
        self,
        record: SubagentRecord,
        goal: str,
        context: str,
        role: str,
        budget: Optional[Any] = None,
    ) -> asyncio.Task:
        task = asyncio.create_task(
            self._run_child(record, goal, context, role, budget)
        )
        with self._tasks_lock:
            self._tasks[record.id] = task
        task.add_done_callback(lambda _t, rid=record.id: self._forget(rid))
        return task

    def _forget(self, subagent_id: str) -> None:
        with self._tasks_lock:
            self._tasks.pop(subagent_id, None)

    async def _spawn(
        self,
        goal: str,
        context: str,
        role: str,
        budget: Optional[Any] = None,
    ) -> SubagentResult:
        """Породить ребёнка предпочтительным колбэком, иначе старым."""
        if self.spawn_child is not None:
            spec = ChildSpec(
                goal=goal,
                context=context,
                role=role,
                depth=self.depth + 1,
                config=self.config,
                tree=self.tree,
                iteration_budget=budget,
            )
            return await self.spawn_child(spec)
        if self.spawn_fn is not None:
            return await self.spawn_fn(goal, context, role)
        raise RuntimeError("не задан колбэк порождения субагента")

    async def _run_child(
        self,
        record: SubagentRecord,
        goal: str,
        context: str,
        role: str,
        budget: Optional[Any] = None,
    ) -> SubagentResult:
        try:
            result = await self._spawn(goal, context, role, budget)
        except asyncio.CancelledError:
            result = SubagentResult(
                goal=goal,
                context=context,
                role=role,
                status=SubagentStatus.STOPPED.value,
                summary="остановлен владельцем",
                subagent_id=record.id,
            )
        except Exception as exc:  # noqa: BLE001 — сбой ребёнка не роняет движок
            result = SubagentResult(
                goal=goal,
                context=context,
                role=role,
                status=SubagentStatus.FAILED.value,
                error=str(exc),
                subagent_id=record.id,
            )
        # Сводку адресуют по идентификатору порождения: без него потребитель
        # (например, GraphRunner) не отличит свою сводку от чужой и будет ждать
        # вечно. Идентификатор здесь и выдаётся (``record.id``) — и он же уходит
        # делегатору; результат ребёнка возвращается из ``_spawn`` уже без id
        # (в ``ChildSpec`` его нет), поэтому переносим id в единственном месте,
        # где совпадают запись реестра и готовый результат.
        result.subagent_id = record.id
        self.registry.remove(record.id)
        # Проверка сводки — после статуса и до ``completions.put``: отказ не
        # меняет статус, не блокирует доставку и лишь дополняет результат.
        return await self._verify_result(goal, context, result)

    def _skip_verify(self, reason: str) -> None:
        """Учесть и залогировать пропуск проверки (причина — без данных сводки)."""
        self._verify_stats["skipped"] += 1
        reasons = self._verify_stats["skipped_reasons"]
        reasons[reason] = reasons.get(reason, 0) + 1
        log_verify_skip(getattr(self.config, "verify", VERIFY_OFF), reason)

    async def _verify_result(
        self, goal: str, context: str, result: SubagentResult
    ) -> SubagentResult:
        """Вынести вердикт проверяющего ребёнка (режим ``reviewer``).

        Проверяющий — отдельный ``leaf``-ребёнок без инструментов на той же
        глубине, что и проверяемый, и без собственной верификации
        (``verify = "off"``), поэтому рекурсии нет. Проверка идёт в границах
        общего бюджета дерева; если резерв не дали, бюджет исчерпан,
        предфильтр не пропустил или вердикт не разобрался — ``verified = None``
        без падения и без изменения текста сводки.
        """
        mode = normalize_verify_mode(getattr(self.config, "verify", VERIFY_OFF))
        if mode != VERIFY_REVIEWER or result.verified is not None:
            return result
        precheck = deterministic_precheck(result)
        if precheck is not None:
            self._skip_verify(precheck)
            return result
        if self.spawn_child is None:
            self._skip_verify("нет колбэка spawn_child")
            return result
        budget = self.tree.reserve_child(
            child_limit=self.config.child_iteration_budget
        )
        if budget is None:
            self._skip_verify("бюджет дерева исчерпан")
            return result
        reviewer = build_reviewer_spec(
            goal,
            context,
            result.summary,
            depth=self.depth + 1,
            model=getattr(self.config, "verify_model", None),
        )
        spec = ChildSpec(
            goal=reviewer.goal,
            context=reviewer.context,
            role=reviewer.role,
            depth=reviewer.depth,
            config=self.config,
            tree=self.tree,
            model=reviewer.model,
            iteration_budget=budget,
            verify=VERIFY_OFF,
            purpose=VERIFY_PURPOSE,
            allow_tools=False,
        )
        self._verify_stats["spawned"] += 1
        try:
            verifier = await self.spawn_child(spec)
        except Exception as exc:  # noqa: BLE001 — сбой проверки не роняет доставку
            self._skip_verify(f"сбой проверяющего ({type(exc).__name__})")
            return result
        self._verify_stats["api_calls"] += max(
            0, int(getattr(verifier, "api_calls", 0) or 0)
        )
        self._verify_stats["tokens_in"] += max(
            0, int(getattr(verifier, "tokens_in", 0) or 0)
        )
        self._verify_stats["tokens_out"] += max(
            0, int(getattr(verifier, "tokens_out", 0) or 0)
        )
        try:
            self._verify_stats["cost"] += max(
                0.0, float(getattr(verifier, "cost", 0.0) or 0.0)
            )
        except (TypeError, ValueError):
            pass
        status = str(getattr(verifier, "status", "") or "")
        if status != SubagentStatus.DONE.value:
            self._skip_verify(f"проверяющий в статусе {status or 'unknown'}")
            return result
        verdict = parse_verdict(str(getattr(verifier, "summary", "") or ""))
        if verdict is None:
            self._skip_verify("вердикт не разобран")
            return result
        result.verified = bool(verdict.ok)
        result.verify_mode = VERIFY_REVIEWER
        result.verify_issues = list(verdict.issues)
        result.verify_correction = "" if verdict.ok else (verdict.corrected or "")
        if verdict.ok:
            self._verify_stats["ok"] += 1
        else:
            self._verify_stats["rejected"] += 1
        return result

    async def _deliver(self, child: asyncio.Task) -> None:
        result = await child
        await self.completions.put(result)

    async def _deliver_batch(self, delegation_id: str, children: list[asyncio.Task]) -> None:
        results = [await child for child in children]
        await self.completions.put(consolidate_batch_results(delegation_id, results))


def consolidate_batch_results(
    delegation_id: str, results: list[SubagentResult]
) -> SubagentResult:
    """Свернуть результаты пакета в одно консолидированное сообщение."""
    if not results:
        return SubagentResult(
            goal=delegation_id,
            status=SubagentStatus.DONE.value,
            summary="пустой пакет",
            subagent_id=delegation_id,
        )
    statuses = {r.status for r in results}
    if SubagentStatus.FAILED.value in statuses:
        status = SubagentStatus.FAILED.value
    elif SubagentStatus.TRUNCATED.value in statuses:
        status = SubagentStatus.TRUNCATED.value
    elif SubagentStatus.STOPPED.value in statuses:
        status = SubagentStatus.STOPPED.value
    else:
        status = SubagentStatus.DONE.value
    summary = "\n".join(
        f"[{r.subagent_id or '?'}, проверка не пройдена] {r.summary}"
        if r.verified is False
        else f"[{r.subagent_id or '?'}] {r.summary}"
        for r in results
        if r.summary or r.verified is False
    )
    models = {r.model for r in results if r.model}
    errors = [r.error for r in results if r.error]
    flags = [r.verified for r in results]
    if any(flag is False for flag in flags):
        verified: Optional[bool] = False
    elif flags and all(flag is True for flag in flags):
        verified = True
    else:
        verified = None
    issues = [issue for r in results for issue in r.verify_issues]
    corrections = [r.verify_correction for r in results if r.verify_correction]
    verify_mode = next((r.verify_mode for r in results if r.verify_mode), "")
    return SubagentResult(
        goal=f"пакет из {len(results)} задач ({delegation_id})",
        status=status,
        summary=summary,
        api_calls=sum(r.api_calls for r in results),
        model=", ".join(sorted(models)),
        error="; ".join(errors) or None,
        subagent_id=delegation_id,
        verified=verified,
        verify_mode=verify_mode,
        verify_issues=issues,
        verify_correction="\n".join(corrections),
    )
