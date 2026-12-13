"""Решение «нужен ли гейт» и рантайм-хук хода.

Порядок решения для вызова инструмента:

1. политика запретила вызов — гейта нет (запрет не подтверждается);
2. политика требует подтверждения (``ask``) и ``gates.pause_on`` содержит
   ``ask`` — гейт с ``trigger="policy"``;
3. инструмент перечислен в ``gates.tools`` — гейт с ``trigger="config"``
   (пауза по настройке, даже если политика разрешила);
4. иначе — гейта нет.

Аудит паузы пишется ровно одной записью на гейт: для ``policy`` — решение
``ask`` (его и считает bench-метрика), для ``config`` — действие
``gate.pause``. Ответ на гейт — действие ``gate.approve`` / ``gate.deny``;
строка ``ask`` при этом не дублируется.

Секция ``gates`` выключена по умолчанию: :class:`GateRuntime` в этом случае
не создаёт гейтов и не пишет аудит, сохраняя текущее поведение.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable, Optional

from prokop.config import GatesConfig
from prokop.gates.store import MAX_SUBJECT, GateAnswer, GateStore, dedupe_key
from prokop.logging_setup import get_logger
from prokop.security.audit import AuditLog, get_audit
from prokop.security.policy import (
    Decision,
    PolicyDecision,
    SecurityPolicy,
    get_policy,
)
from prokop.security.redact import mask_payload, mask_text

log = get_logger("gates.decide")

#: Колбэк события паузы/ответа: ``(event, payload)``.
EventCallback = Callable[[str, dict[str, Any]], None]

#: Имена событий рантайма гейтов.
EVENT_PAUSE = "gate.pause"
EVENT_ANSWER = "gate.answer"


@dataclass(frozen=True)
class GateRequest:
    """Запрос на паузу: что спрашиваем и почему."""

    tool_name: str
    trigger: str
    kind: str = "tool"
    subject: str = ""
    reason: str = ""
    label: str = ""


def gates_section(config: Any) -> GatesConfig:
    """Достать секцию ``gates`` из ``GatesConfig``/``Config``/``None``."""
    if isinstance(config, GatesConfig):
        return config
    section = getattr(config, "gates", None)
    if isinstance(section, GatesConfig):
        return section
    return GatesConfig()


def _command_text(args: Any) -> Optional[str]:
    """Текст команды из аргументов вызова (строка или argv-список)."""
    if not isinstance(args, dict):
        return None
    value = args.get("command")
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        return " ".join(str(part) for part in value)
    return None


def _subject(args: Any) -> tuple[str, str, str]:
    """Предмет гейта: ``(сырой, замаскированный, вид)``.

    Политика классифицирует сырой текст (маскировка не должна менять решение),
    а в базу и журнал идёт замаскированный. Аргументы инструмента маскируются
    структурно (:func:`~prokop.security.redact.mask_payload`): значение под
    ключом ``api_key``/``token`` скрывается целиком, а не только по форме
    текста.
    """
    command = _command_text(args)
    if command is not None:
        return command, mask_text(command)[:MAX_SUBJECT], "command"
    try:
        text = json.dumps(args, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        text = str(args)
    try:
        masked = json.dumps(
            mask_payload(args), ensure_ascii=False, sort_keys=True, default=str
        )
    except (TypeError, ValueError):
        masked = mask_text(text)
    return text, masked[:MAX_SUBJECT], "tool"


def request(
    tool_name: str,
    args: Any,
    config: Any,
    *,
    policy: Optional[SecurityPolicy] = None,
) -> Optional[GateRequest]:
    """Нужен ли гейт для вызова; ``None`` — ход не останавливается.

    Секция ``gates`` проверяется на ``tools``/``pause_on``; флаг ``enabled``
    проверяет рантайм (:class:`GateRuntime`), чтобы решение оставалось
    чистым и тестируемым.
    """
    section = gates_section(config)
    raw, subject, kind = _subject(args)

    active_policy = policy if policy is not None else get_policy()
    decision: Optional[PolicyDecision] = None
    if kind == "command":
        decision = active_policy.check_command(raw)

    if decision is not None and decision.decision is Decision.DENY:
        return None
    if (
        decision is not None
        and decision.decision is Decision.ASK
        and "ask" in section.pause_on
    ):
        return GateRequest(
            tool_name=tool_name,
            trigger="policy",
            kind=kind,
            subject=subject,
            reason=decision.reason,
            label=decision.label or f"Подтвердить {tool_name}",
        )
    if tool_name in section.tools:
        return GateRequest(
            tool_name=tool_name,
            trigger="config",
            kind=kind,
            subject=subject,
            reason="инструмент в списке gates.tools",
            label=f"Подтвердить {tool_name}",
        )
    return None


def decide(
    tool_name: str,
    args: Any,
    config: Any,
    *,
    policy: Optional[SecurityPolicy] = None,
) -> Optional[GateRequest]:
    """Синоним :func:`request` (имя модуля как глагол)."""
    return request(tool_name, args, config, policy=policy)


class GateRuntime:
    """Хук хода: создать гейт, записать аудит, сообщить событие.

    ``store`` — :class:`GateStore`; ``config`` — секция ``gates`` (или
    полный конфиг); ``on_event`` — колбэк ``(event, payload)``, сбой которого
    не отменяет паузу (журнал гейта уже записан).
    """

    def __init__(
        self,
        store: GateStore,
        config: Any = None,
        on_event: Optional[EventCallback] = None,
        *,
        audit: Optional[AuditLog] = None,
        policy: Optional[SecurityPolicy] = None,
    ) -> None:
        self.store = store
        self.config = gates_section(config)
        self.on_event = on_event
        self._audit = audit
        self._policy = policy

    @property
    def enabled(self) -> bool:
        """Включены ли гейты (по умолчанию — нет)."""
        return bool(self.config.enabled)

    def gated(self, tool_name: str) -> bool:
        """Инструмент обязан пройти гейт по настройке (``gates.tools``).

        Нужен ходу для fail-closed: если хук гейта сломался, такой вызов
        нельзя исполнять «как обычный» — пауза обязательна.
        """
        return self.enabled and tool_name in self.config.tools

    @property
    def audit(self) -> AuditLog:
        return self._audit if self._audit is not None else get_audit()

    @property
    def policy(self) -> SecurityPolicy:
        return self._policy if self._policy is not None else get_policy()

    def request(self, tool_name: str, args: Any) -> Optional[GateRequest]:
        """Запрос на гейт без записи (для проверок и тестов)."""
        return request(tool_name, args, self.config, policy=self.policy)

    def __call__(
        self,
        *,
        turn_id: Optional[str],
        session_id: Optional[str],
        tool_name: str,
        args: Any,
        tool_call_id: Optional[str] = None,
        messages: Optional[list[Any]] = None,
    ) -> Optional[dict[str, Any]]:
        """Создать гейт, если он нужен; вернуть запись гейта или ``None``.

        ``messages`` — снимок истории хода на момент вызова (хук хода передаёт
        его перед исполнением инструмента); в записи гейта хранится только
        счётчик, содержимое истории живёт в ``turns``.
        """
        if not self.enabled:
            return None
        req = self.request(tool_name, args)
        if req is None:
            return None

        # Повтор того же вызова (продолжение хода) не должен ни создавать второй
        # гейт, ни писать второй ``ask``: сначала смотрим ключ дедупликации.
        key = dedupe_key(session_id, turn_id, tool_call_id)
        existing = self.store.by_dedupe(key)
        if existing is not None:
            return existing

        gate_id = self.store.create(
            turn_id=turn_id,
            session_id=session_id,
            tool_name=tool_name,
            tool_call_id=tool_call_id,
            subject=req.subject,
            reason=req.reason,
            label=req.label,
            trigger=req.trigger,
        )
        self._audit_pause(req, gate_id, turn_id=turn_id, session_id=session_id)
        self._emit(
            EVENT_PAUSE,
            {
                "gate_id": gate_id,
                "turn_id": turn_id,
                "session_id": session_id,
                "tool_name": tool_name,
                "trigger": req.trigger,
                "label": req.label,
                "messages": len(messages) if messages is not None else None,
            },
        )
        return self.store.get(gate_id)

    def answer(
        self,
        gate_id: str,
        approved: bool,
        by: str = "",
        note: str = "",
    ) -> GateAnswer:
        """Ответить на гейт; аудит ответа — одно действие, без ``ask``."""
        result = self.store.answer(gate_id, approved, by=by, note=note)
        if not result.changed:
            return result
        gate = result.gate or {}
        self.audit.record_action(
            "gate.approve" if approved else "gate.deny",
            actor=by,
            subject=gate.get("subject") or "",
            details={
                "gate_id": gate_id,
                "turn_id": gate.get("turn_id"),
                "tool_name": gate.get("tool_name"),
                "note": mask_text(note),
            },
        )
        self._emit(
            EVENT_ANSWER,
            {
                "gate_id": gate_id,
                "turn_id": gate.get("turn_id"),
                "approved": bool(approved),
                "by": by,
            },
        )
        return result

    def cancel(self, gate_id: str, by: str = "", note: str = "") -> GateAnswer:
        """Отменить гейт (аудит — действие ``gate.cancel`` при переходе)."""
        result = self.store.cancel(gate_id, by=by, note=note)
        if result.changed:
            gate = result.gate or {}
            self.audit.record_action(
                "gate.cancel",
                actor=by,
                subject=gate.get("subject") or "",
                details={"gate_id": gate_id, "note": mask_text(note)},
            )
        return result

    # --- внутреннее -----------------------------------------------------

    def _audit_pause(
        self,
        req: GateRequest,
        gate_id: str,
        *,
        turn_id: Optional[str],
        session_id: Optional[str],
    ) -> None:
        """Ровно одна запись аудита на паузу."""
        if req.trigger == "policy":
            self.audit.record(
                PolicyDecision(
                    decision=Decision.ASK,
                    kind=req.kind,
                    subject=req.subject,
                    reason=req.reason,
                    label=req.label,
                ),
                source=f"gate:{req.tool_name}",
            )
            return
        self.audit.record_action(
            "gate.pause",
            actor="gate",
            subject=req.subject,
            details={
                "gate_id": gate_id,
                "trigger": req.trigger,
                "tool_name": req.tool_name,
                "turn_id": turn_id,
                "session_id": session_id,
            },
        )

    def _emit(self, event: str, payload: dict[str, Any]) -> None:
        """Событие наружу; сбой колбэка не отменяет уже записанную паузу."""
        if self.on_event is None:
            return
        try:
            self.on_event(event, payload)
        except Exception as exc:  # noqa: BLE001 — журнал важнее подписчика
            log.warning("Подписчик события %s упал: %s", event, exc)


__all__ = [
    "EVENT_ANSWER",
    "EVENT_PAUSE",
    "EventCallback",
    "GateRequest",
    "GateRuntime",
    "decide",
    "gates_section",
    "request",
]
