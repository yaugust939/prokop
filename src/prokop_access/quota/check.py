"""Проверка квот: окна, резерв перед ходом, коммит и возврат.

Порядок проверки задан ``RESOURCE_ORDER``: ``cost`` → ``heavy`` → ``doc`` →
``msg``; внутри ресурса окна ``час`` → ``сутки`` → ``неделя`` → ``месяц``;
отказ формируется по первому превышенному окну. Часовое окно скользящее
(последние 3 600 секунд), остальные — календарные.

Резерв списывает ``msg`` (или ``doc`` при загрузке документа) сразу и виден
соседнему запросу, поэтому два одновременных хода не проскочат последний
лимит. ``commit`` корректирует ``cost`` по факту, ``release`` возвращает всё
списанное (например, при таймауте модели) и помечает события ``reversed=1``.
Живой резерв живёт не дольше ``STALE_REQUEST_SECONDS`` (для тяжёлой операции —
``HEAVY_STALE_REQUEST_SECONDS``): затем его возвращает реапер, чтобы падение
процесса не съедало квоту навсегда. Реапер смотрит только резервы того же
пользователя, а долгий ход продлевает свой резерв :meth:`QuotaGuard.touch`.
"""

from __future__ import annotations

import math
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Optional

from prokop.logging_setup import get_logger
from prokop_access.quota.policy import (
    WINDOWS,
    PlanLimits,
    QuotaPolicy,
    WindowLimits,
    calendar_start,
    load_policy,
    next_reset,
    resolve_timezone,
)
from prokop_access.quota.store import QuotaStore
from prokop.timeutil import utcnow

log = get_logger("quota.check")

#: Сколько секунд открытый резерв считается живым. Старше — возвращается
#: реапером: падение процесса не должно съедать квоту навсегда.
STALE_REQUEST_SECONDS = 15 * 60

#: Порог реапа для тяжёлой операции (глубокий разбор): долгий ход не должен
#: попадать под возврат, пока он действительно работает.
HEAVY_STALE_REQUEST_SECONDS = 60 * 60

#: Порог мягкого предупреждения (доля использованного окна).
SOFT_THRESHOLD = 0.80

#: Погрешность сравнения вещественных сумм (рубли).
EPSILON = 1e-9

_MONTHS_GENITIVE = (
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
)

_RESOURCE_TITLES = {
    "msg": ("сообщение", "сообщения"),
    "heavy": ("тяжёлая операция", "тяжёлые операции"),
    "doc": ("документ", "документы"),
    "cost": ("расход", "расход"),
}

_WINDOW_TITLES = {
    "hour": "Лимит часа",
    "day": "Лимит на сегодня",
    "week": "Лимит на неделю",
    "month": "Лимит на месяц",
}

_WINDOW_SHORT = {
    "hour": "в час",
    "day": "на сегодня",
    "week": "на неделю",
    "month": "на месяц",
}


def _fmt(value: float) -> str:
    """Число без лишних нулей: 4, 4.5, 12.40 → 12.4."""
    if abs(value - round(value)) < EPSILON:
        return str(int(round(value)))
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _plural(minutes: int) -> str:
    if minutes % 10 == 1 and minutes % 100 != 11:
        return "минуту"
    if 2 <= minutes % 10 <= 4 and not 12 <= minutes % 100 <= 14:
        return "минуты"
    return "минут"


def _resource_title(resource: str, amount: float = 1) -> str:
    one, many = _RESOURCE_TITLES.get(resource, (resource, resource))
    return one if abs(amount) <= 1 else many


@dataclass(frozen=True)
class QuotaRefusal:
    """Отказ по конкретному ресурсу и окну."""

    resource: str
    window: str
    limit: float
    used: float
    resets_at: datetime
    message: str


@dataclass
class QuotaDecision:
    """Итог проверки и резерва."""

    allowed: bool
    request_id: str
    user_key: str
    plan: str
    cost_reserved: float = 0.0
    warnings: list[str] = field(default_factory=list)
    refusal: Optional[QuotaRefusal] = None
    message: str = ""

    @property
    def deny_text(self) -> str:
        """Готовый текст отказа (пусто, если запрос разрешён)."""
        return "" if self.allowed else (self.message or (self.refusal.message if self.refusal else ""))


@dataclass(frozen=True)
class CommitResult:
    """Итог фиксации резерва.

    ``ok=False`` — факт ``cost`` не записан (резерв вернул явный ``release``
    после сбоя хода): движок обязан пометить ход как «квота не учтена».
    ``state = "released"`` при ``ok=True`` означает, что резерв успел вернуть
    реапер, но ``cost`` записан отдельным событием: сообщение не списывается
    вторым разом, а расход не теряется.
    """

    ok: bool
    state: str
    cost_recorded: float = 0.0
    note: str = ""


@dataclass(frozen=True)
class WindowSnapshot:
    """Состояние одного окна ресурса."""

    resource: str
    window: str
    limit: float
    used: float
    resets_at: Optional[datetime] = None

    @property
    def remaining(self) -> float:
        return max(0.0, self.limit - self.used)

    def to_dict(self) -> dict[str, Any]:
        return {
            "limit": self.limit,
            "used": self.used,
            "remaining": self.remaining,
            "resets_at": self.resets_at.isoformat() if self.resets_at else None,
        }


class QuotaGuard:
    """Проверка всех окон, резерв/коммит/возврат и отчёты по остаткам."""

    #: Порядок ресурсов при проверке: деньги, тяжёлые операции, документы,
    #: сообщения. Он же задаёт, какой отказ пользователь увидит первым.
    RESOURCE_ORDER = ("cost", "heavy", "doc", "msg")

    def __init__(
        self,
        policy: QuotaPolicy,
        store: QuotaStore,
        *,
        plan_resolver: Optional[Callable[[str], Any]] = None,
        clock: Optional[Callable[[], datetime]] = None,
        stale_after_seconds: Optional[float] = STALE_REQUEST_SECONDS,
        heavy_stale_after_seconds: Optional[float] = HEAVY_STALE_REQUEST_SECONDS,
    ) -> None:
        self.policy = policy
        self.store = store
        self._plan_resolver = plan_resolver or (lambda user_key: "free")
        self._clock = clock or utcnow
        #: Сколько живёт открытый резерв до автоматического возврата
        #: (``None`` отключает реапер).
        self.stale_after_seconds = stale_after_seconds
        #: То же для тяжёлой операции (глубокий разбор): порог больше.
        self.heavy_stale_after_seconds = heavy_stale_after_seconds

    # --- план ------------------------------------------------------------

    def plan_for(self, user_key: str) -> str:
        """План пользователя через резолвер (по умолчанию ``free``)."""
        try:
            resolved = self._plan_resolver(user_key)
        except Exception as exc:  # noqa: BLE001 — сбой резолвера не открывает Pro
            log.warning("Не удалось определить план %s: %s; применяется free", user_key, exc)
            return "free"
        if isinstance(resolved, str):
            return resolved
        plan = getattr(resolved, "plan", None)
        return str(plan) if plan else "free"

    # --- проверка и резерв ----------------------------------------------

    def reserve(
        self,
        user_key: str,
        *,
        request_id: Optional[str] = None,
        plan: Optional[str] = None,
        heavy: bool = False,
        doc: bool = False,
        cost_estimate: Optional[float] = None,
        now: Optional[datetime] = None,
    ) -> QuotaDecision:
        """Проверить все окна и зарезервировать ресурсы хода.

        Проверка и запись идут в одной транзакции: если соседний запрос уже
        занял последнее сообщение часа, этот получит отказ, а не превысит
        лимит. Повторный вызов с тем же ``request_id`` идемпотентен, пока
        резерв открыт; по закрытому (``release``/``reap``) — отказ.

        ``doc=True`` — это загрузка документа: она списывает ресурс ``doc``
        (лимиты 10/20/150 в месяц у free/pro_beta/pro), а не ``msg``.

        ``cost_estimate=None`` — резервируется потолок запроса плана
        (``cost.per_request``): несколько параллельных ходов не могут вместе
        перелететь месячный ``cost``. ``commit`` корректирует резерв по факту.
        """
        moment = now or self._clock()
        request = request_id or uuid.uuid4().hex
        plan_name = plan or self.plan_for(user_key)
        limits = self.policy.plan(plan_name)
        estimate = self._cost_estimate(limits, cost_estimate)
        stale_after = self._stale_after(heavy)

        with self.store.transaction():
            # Реапер — только по резервам этого пользователя: чужой живой ход
            # (долгий разбор) не должен терять резерв из-за соседа.
            self.reap_stale(user_key=user_key, now=moment)
            existing = self.store.request_state(request)
            if existing == "open":
                # Идемпотентность живого резерва: повтор того же запроса не
                # списывает ресурсы второй раз. Но только для владельца:
                # чужой ``request_id`` не даёт разрешения на списание.
                row = self.store.get_request(request)
                owner = str((row or {}).get("user_key") or "")
                if row is not None and owner != user_key:
                    log.warning(
                        "Резерв %s принадлежит %s: повтор от %s отклонён",
                        request,
                        owner,
                        user_key,
                    )
                    return QuotaDecision(
                        allowed=False,
                        request_id=request,
                        user_key=user_key,
                        plan=plan_name,
                        message=(
                            "Резерв принадлежит другому пользователю: "
                            "повторное разрешение не выдаётся."
                        ),
                    )
                return QuotaDecision(
                    allowed=True,
                    request_id=request,
                    user_key=user_key,
                    plan=plan_name,
                    cost_reserved=0.0,
                )
            if existing is not None:
                # Fail-closed: по мёртвому резерву (release/reap) разрешение
                # не выдаётся — иначе списание прошло бы без учёта.
                log.warning(
                    "Резерв %s уже закрыт (%s): повторный запрос отклонён",
                    request,
                    existing,
                )
                return QuotaDecision(
                    allowed=False,
                    request_id=request,
                    user_key=user_key,
                    plan=plan_name,
                    message=(
                        f"Резерв {request} уже закрыт ({existing}): повторное "
                        "разрешение по нему не выдаётся."
                    ),
                )
            refusal = self._first_breach(
                user_key, limits, plan_name, heavy=heavy, doc=doc,
                cost_estimate=estimate, now=moment,
            )
            if refusal is not None:
                return QuotaDecision(
                    allowed=False,
                    request_id=request,
                    user_key=user_key,
                    plan=plan_name,
                    refusal=refusal,
                    message=refusal.message,
                )
            self.store.create_request(
                request,
                user_key,
                msg_reserved=0 if doc else 1,
                cost_reserved=estimate,
                created_at=moment,
                plan=plan_name,
                stale_after=stale_after,
                touched_at=moment,
            )
            charged = "doc" if doc else "msg"
            self.store.record_event(
                user_key,
                charged,
                1,
                ts=moment,
                request_id=request,
                plan=plan_name,
            )
            if heavy:
                self.store.record_event(
                    user_key, "heavy", 1, ts=moment, request_id=request, plan=plan_name
                )
            if estimate > 0:
                self.store.record_event(
                    user_key,
                    "cost",
                    float(estimate),
                    ts=moment,
                    request_id=request,
                    plan=plan_name,
                )

        decision = QuotaDecision(
            allowed=True,
            request_id=request,
            user_key=user_key,
            plan=plan_name,
            cost_reserved=estimate,
        )
        # Предупреждение — не причина оставить резерв без владельца: сбой
        # подсчёта не должен превращать выданный резерв в утечку.
        try:
            decision.warnings = self.soft_warnings(
                user_key, plan=plan_name, now=moment
            )
        except Exception as exc:  # noqa: BLE001 — мягкое предупреждение необязательно
            log.warning("Мягкое предупреждение не посчитано: %s", exc)
        return decision

    def check(
        self,
        user_key: str,
        *,
        plan: Optional[str] = None,
        heavy: bool = False,
        doc: bool = False,
        cost_estimate: Optional[float] = None,
        now: Optional[datetime] = None,
    ) -> QuotaDecision:
        """Проверить окна без резерва (предпросмотр для отчётов и тестов)."""
        moment = now or self._clock()
        plan_name = plan or self.plan_for(user_key)
        limits = self.policy.plan(plan_name)
        refusal = self._first_breach(
            user_key,
            limits,
            plan_name,
            heavy=heavy,
            doc=doc,
            cost_estimate=self._cost_estimate(limits, cost_estimate),
            now=moment,
        )
        return QuotaDecision(
            allowed=refusal is None,
            request_id="",
            user_key=user_key,
            plan=plan_name,
            refusal=refusal,
            message=refusal.message if refusal else "",
        )

    def commit(
        self,
        request_id: str,
        *,
        cost: Optional[float] = None,
        now: Optional[datetime] = None,
    ) -> bool:
        """Зафиксировать резерв; ``cost`` — фактическая себестоимость хода."""
        return self.commit_detailed(request_id, cost=cost, now=now).ok

    def commit_detailed(
        self,
        request_id: str,
        *,
        cost: Optional[float] = None,
        now: Optional[datetime] = None,
    ) -> CommitResult:
        """Зафиксировать резерв и вернуть подробный итог.

        Если резерв успел вернуть реапер (процесс считался зависшим), факт
        ``cost`` всё равно пишется отдельным событием: сообщение второй раз не
        списывается, но расход не теряется. Явный ``release`` (сбой хода) —
        наоборот: ``ok=False``, чтобы движок пометил ход как «квота не учтена».
        """
        moment = now or self._clock()
        actual = None if cost is None else max(0.0, float(cost))
        with self.store.transaction():
            request = self.store.get_request(request_id)
            if request is None:
                return CommitResult(False, "missing", note="резерв не найден")
            state = str(request["state"])
            if state == "committed":
                return CommitResult(True, "committed")
            if state == "open":
                if actual is not None:
                    self.store.adjust_cost(request_id, actual, now=moment)
                self.store.set_request_state(request_id, "committed")
                return CommitResult(True, "committed", actual or 0.0)
            kind = str(request.get("release_kind") or "")
            if kind == "reap":
                if actual is not None:
                    self.store.adjust_cost(request_id, actual, now=moment)
                self.store.set_request_state(request_id, "committed")
                log.warning(
                    "Резерв %s был возвращён реапером; cost %s ₽ записан "
                    "отдельным событием, msg не списан повторно",
                    request_id,
                    actual,
                )
                return CommitResult(
                    True,
                    "released",
                    actual or 0.0,
                    note="резерв вернул реапер: cost записан отдельным событием",
                )
            return CommitResult(
                False,
                "released",
                note="резерв возвращён после сбоя хода: cost не пишется",
            )

    def release(self, request_id: str) -> bool:
        """Вернуть резерв (ошибка сервиса/таймаут) и пометить события."""
        with self.store.transaction():
            request = self.store.get_request(request_id)
            if request is None:
                return False
            if str(request["state"]) == "committed":
                return False
            if str(request["state"]) == "released":
                return True
            self.store.reverse_request(request_id)
            self.store.set_request_state(request_id, "released", kind="release")
            return True

    def touch(
        self, request_id: str, *, now: Optional[datetime] = None
    ) -> bool:
        """Продлить живой резерв (heartbeat долгого хода)."""
        moment = now or self._clock()
        with self.store.transaction():
            return self.store.touch_request(request_id, now=moment)

    def reap_stale(
        self,
        *,
        user_key: Optional[str] = None,
        now: Optional[datetime] = None,
        max_age_seconds: Optional[float] = None,
    ) -> list[str]:
        """Вернуть резервы, открытые дольше допустимого (падение процесса).

        Без реапера авария между ``reserve`` и ``commit``/``release`` съедала
        бы квоту навсегда: сообщение часа и деньги месяца оставались занятыми.
        Вызывается в начале :meth:`reserve` — всегда со своим ``user_key``,
        поэтому чужой живой ход не теряет резерв. Порог берётся у запроса
        (``stale_after``: у тяжёлой операции он больше), а возраст считается
        от последнего heartbeat (``touched_at``). ``None``/0 отключает проверку.
        """
        default_age = (
            self.stale_after_seconds if max_age_seconds is None else max_age_seconds
        )
        if max_age_seconds is not None and not max_age_seconds:
            return []
        moment = now or self._clock()
        released: list[str] = []
        with self.store.transaction():
            for request in self.store.open_requests(user_key):
                threshold = request.get("stale_after")
                max_age = default_age if threshold is None else float(threshold)
                if not max_age:
                    continue
                base = request.get("touched_at") or request.get("created_at")
                if not base:
                    continue
                try:
                    base_at = datetime.fromisoformat(str(base))
                except ValueError:
                    continue
                if base_at.tzinfo is None:
                    base_at = base_at.replace(tzinfo=moment.tzinfo)
                if base_at >= moment - timedelta(seconds=float(max_age)):
                    continue
                request_id = str(request["request_id"])
                self.store.reverse_request(request_id)
                self.store.set_request_state(request_id, "released", kind="reap")
                released.append(request_id)
        if released:
            log.warning(
                "Возвращены зависшие резервы пользователя %s: %d",
                user_key or "—",
                len(released),
            )
        return released

    # --- поиск превышения -------------------------------------------------

    @staticmethod
    def _cost_estimate(limits: PlanLimits, value: Optional[float]) -> float:
        """Резерв ``cost``: явная оценка или потолок запроса плана.

        ``None`` — не «ноль», а «резервируй ``cost.per_request``»: иначе
        параллельные ходы вместе перелетают месячный потолок.
        """
        if value is None:
            return max(0.0, float(limits.cost_per_request))
        return max(0.0, float(value))

    def _stale_after(self, heavy: bool) -> Optional[float]:
        """Порог реапа для нового резерва: у тяжёлой операции он больше."""
        if heavy:
            return self.heavy_stale_after_seconds
        return self.stale_after_seconds

    def _first_breach(
        self,
        user_key: str,
        limits: PlanLimits,
        plan_name: str,
        *,
        heavy: bool,
        doc: bool = False,
        cost_estimate: float,
        now: datetime,
    ) -> Optional[QuotaRefusal]:
        # Порядок ресурсов — из RESOURCE_ORDER; что именно списывается,
        # зависит от типа хода: документ вместо сообщения, плюс тяжёлая
        # операция и оценка денег.
        charged = "doc" if doc else "msg"
        checks: list[tuple[str, tuple[str, ...], float]] = []
        for resource in self.RESOURCE_ORDER:
            if resource == "cost":
                checks.append(("cost", ("month",), max(0.0, float(cost_estimate))))
            elif resource == "heavy" and heavy:
                checks.append(("heavy", WINDOWS, 1.0))
            elif resource == charged:
                checks.append((resource, WINDOWS, 1.0))

        for resource, windows, amount in checks:
            resource_limits = limits.limits(resource)
            for window in windows:
                limit = self._limit(user_key, resource_limits, resource, window, now)
                if limit <= 0:
                    if self._zero_is_open(resource, resource_limits, window):
                        continue
                    used = self._used(user_key, resource, window, now)
                    return self._refusal(
                        user_key, limits, plan_name, resource, window,
                        limit, used, now,
                    )
                used = self._used(user_key, resource, window, now)
                exceeded = (
                    used + amount > limit + EPSILON
                    if amount > 0
                    else used >= limit - EPSILON
                )
                if exceeded:
                    return self._refusal(
                        user_key, limits, plan_name, resource, window,
                        limit, used, now,
                    )
        return None

    @staticmethod
    def _zero_is_open(resource: str, limits: WindowLimits, window: str) -> bool:
        """Нулевое младшее окно не блокирует, если старшее окно непустое.

        У Free ``heavy`` час и сутки равны нулю, а неделя и месяц — единице:
        иначе демо-разбор месяца был бы недостижим. Ноль здесь означает
        «отдельного резерва на это окно нет», а не «запрещено полностью».
        Для ``msg`` ноль всегда запрет.
        """
        if resource == "msg":
            return False
        index = WINDOWS.index(window)
        return any(limits.get(later) > 0 for later in WINDOWS[index + 1:])

    def _limit(
        self,
        user_key: str,
        limits: WindowLimits,
        resource: str,
        window: str,
        now: datetime,
    ) -> float:
        limit = limits.get(window)
        if window == "month":
            limit += self.store.active_grants(user_key, resource, now=now)
        return limit

    def _used(
        self, user_key: str, resource: str, window: str, now: datetime
    ) -> float:
        if window == "hour":
            return self.store.hour_usage(user_key, resource, now=now)
        start = calendar_start(window, now, self.store.tz_name)
        return self.store.window_usage(user_key, resource, window, start)

    # --- текст отказа -----------------------------------------------------

    def _refusal(
        self,
        user_key: str,
        limits: PlanLimits,
        plan_name: str,
        resource: str,
        window: str,
        limit: float,
        used: float,
        now: datetime,
    ) -> QuotaRefusal:
        resets_at = self._resets_at(user_key, resource, window, now)
        head = self._head_line(resource, window, limit, used)
        reset = self._reset_line(window, resets_at, now)
        others = self._others_line(user_key, limits, resource, window, now)
        hint = self._hint(resource, plan_name, window)
        message = f"{head} {reset}\n{others}\nМожно: {hint}"
        return QuotaRefusal(
            resource=resource,
            window=window,
            limit=limit,
            used=used,
            resets_at=resets_at,
            message=message,
        )

    def _resets_at(
        self, user_key: str, resource: str, window: str, now: datetime
    ) -> datetime:
        if window == "hour":
            oldest = self.store.hour_oldest_ts(user_key, resource, now=now)
            if oldest is not None:
                return oldest + timedelta(hours=1)
            return now + timedelta(hours=1)
        return next_reset(window, now, self.store.tz_name)

    @staticmethod
    def _head_line(resource: str, window: str, limit: float, used: float) -> str:
        if resource == "cost":
            return f"Лимит месяца: {_fmt(used)} из {_fmt(limit)} ₽."
        title = _WINDOW_TITLES[window]
        return f"{title}: {_fmt(used)} из {_fmt(limit)} ({_resource_title(resource, limit)})."

    def _reset_line(self, window: str, resets_at: datetime, now: datetime) -> str:
        tz = resolve_timezone(self.store.tz_name)
        local = resets_at.astimezone(tz)
        if window == "hour":
            total = max(0, int(math.ceil((resets_at - now).total_seconds() / 60)))
            return f"Свободно с {local:%H:%M} (через {total} {_plural(total)})."
        if window == "day":
            return f"Свободно с 00:00 {local.day} {_MONTHS_GENITIVE[local.month - 1]}."
        if window == "week":
            return (
                f"Свободно с понедельника, {local.day} "
                f"{_MONTHS_GENITIVE[local.month - 1]}, 00:00."
            )
        return f"Свободно с 1 {_MONTHS_GENITIVE[local.month - 1]} 00:00."

    def _others_line(
        self,
        user_key: str,
        limits: PlanLimits,
        resource: str,
        breached: str,
        now: datetime,
    ) -> str:
        resource_limits = limits.limits(resource)
        parts: list[str] = []
        for window in ("day", "week", "month"):
            if window == breached:
                continue
            limit = self._limit(user_key, resource_limits, resource, window, now)
            if limit <= 0:
                continue
            used = self._used(user_key, resource, window, now)
            parts.append(
                f"{_fmt(max(0.0, limit - used))} из {_fmt(limit)} {_WINDOW_SHORT[window]}"
            )
        if not parts:
            return "Осталось: других окон с запасом нет."
        prefix = "Осталось"
        if resource != "msg":
            prefix += f" ({_resource_title(resource, 2)})"
        return f"{prefix}: {', '.join(parts)}."

    @staticmethod
    def _hint(resource: str, plan_name: str, window: str) -> str:
        pro = plan_name == "pro"
        if resource == "msg":
            if pro:
                return "дождаться сброса окна или попросить бонус у владельца."
            return "посмотреть, что уже собрано в деле; в Pro — 15 сообщений в час."
        if resource == "heavy":
            if pro:
                return "дождаться сброса окна или попросить бонус у владельца."
            return (
                "посмотреть готовые разборы в деле; разборы договоров — "
                "в Pro (40 операций в месяц)."
            )
        if resource == "doc":
            return "прислать файл позже; в Pro — 150 документов в месяц."
        return "дождаться нового месяца или попросить бонус у владельца."

    # --- мягкий порог -----------------------------------------------------

    def soft_warnings(
        self,
        user_key: str,
        *,
        plan: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> list[str]:
        """Одна строка, если любое окно заполнено на 80 % и больше."""
        moment = now or self._clock()
        plan_name = plan or self.plan_for(user_key)
        limits = self.policy.plan(plan_name)
        for resource in ("msg", "heavy", "doc", "cost"):
            resource_limits = limits.limits(resource)
            for window in ("day", "hour", "week", "month"):
                limit = self._limit(user_key, resource_limits, resource, window, moment)
                if limit <= 0:
                    continue
                used = self._used(user_key, resource, window, moment)
                if used / limit < SOFT_THRESHOLD:
                    continue
                suffix = "" if resource == "msg" else f" ({_resource_title(resource, 2)})"
                return [
                    f"Осталось {_fmt(max(0.0, limit - used))} из {_fmt(limit)} "
                    f"{_WINDOW_SHORT[window]}{suffix}."
                ]
        return []

    # --- отчёты -----------------------------------------------------------

    def state(
        self,
        user_key: str,
        *,
        plan: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> dict[str, Any]:
        """Остатки по всем ресурсам и окнам (для ``/quota``)."""
        moment = now or self._clock()
        plan_name = plan or self.plan_for(user_key)
        limits = self.policy.plan(plan_name)
        resources: dict[str, dict[str, dict[str, Any]]] = {}
        grants: dict[str, float] = {}
        for resource in ("msg", "heavy", "doc", "cost"):
            resource_limits = limits.limits(resource)
            resources[resource] = {}
            for window in WINDOWS:
                limit = self._limit(user_key, resource_limits, resource, window, moment)
                used = self._used(user_key, resource, window, moment)
                snapshot = WindowSnapshot(
                    resource=resource,
                    window=window,
                    limit=limit,
                    used=used,
                    resets_at=self._resets_at(user_key, resource, window, moment),
                )
                resources[resource][window] = snapshot.to_dict()
            grant = self.store.active_grants(user_key, resource, now=moment)
            if grant:
                grants[resource] = grant
        return {
            "plan": plan_name,
            "user_key": user_key,
            "resources": resources,
            "grants": grants,
        }

    def format_state(
        self,
        user_key: str,
        *,
        plan: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> str:
        """Текст ``/quota``: остатки по всем окнам и время сброса."""
        data = self.state(user_key, plan=plan, now=now)
        tz = resolve_timezone(self.store.tz_name)
        lines = [f"План: {data['plan']}"]
        titles = {
            "msg": "Сообщения",
            "heavy": "Тяжёлые операции",
            "doc": "Документы",
            "cost": "Расход",
        }
        for resource, windows in data["resources"].items():
            parts: list[str] = []
            for window in WINDOWS:
                item = windows[window]
                unit = " ₽" if resource == "cost" else ""
                piece = (
                    f"{_fmt(item['used'])}/{_fmt(item['limit'])}{unit} "
                    f"{_WINDOW_SHORT[window]}"
                )
                if window == "hour" and item.get("resets_at"):
                    resets = datetime.fromisoformat(item["resets_at"]).astimezone(tz)
                    piece += f" (до {resets:%H:%M})"
                parts.append(piece)
            lines.append(f"{titles.get(resource, resource)}: " + " · ".join(parts))
        for resource, amount in (data.get("grants") or {}).items():
            lines.append(
                f"Бонусы: {_resource_title(resource, 2)} +{_fmt(amount)} к месяцу"
            )
        return "\n".join(lines)


def open_quota(
    home: Path,
    policy: Optional[QuotaPolicy] = None,
    *,
    plan_resolver: Optional[Callable[[str], Any]] = None,
    clock: Optional[Callable[[], datetime]] = None,
    path: Optional[Path] = None,
) -> QuotaGuard:
    """Собрать проверку квот для профиля (политика → хранилище → guard)."""
    resolved = policy or load_policy(path)
    store = QuotaStore(home, tz_name=resolved.timezone)
    return QuotaGuard(
        resolved,
        store,
        plan_resolver=plan_resolver,
        clock=clock,
    )
