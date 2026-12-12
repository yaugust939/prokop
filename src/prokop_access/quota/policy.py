"""Политика квот: лимиты по планам, окна и предохранители кампании.

Числа живут в ``quotas.yaml`` рядом с модулем (или в файле, указанном
``PROKOP_QUOTAS``), а не в коде. Здесь только загрузка, проверка формы и
расчёт границ календарных окон в часовом поясе профиля.

Часовое окно — скользящее (последние 3 600 секунд), поэтому его границу
считает проверка по журналу событий, а не этот модуль. Сутки начинаются в
00:00, неделя — с понедельника, месяц — с 1-го числа местного времени.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, Mapping, Optional

import yaml

from prokop.logging_setup import get_logger

log = get_logger("quota.policy")

#: Переменная окружения с путём к альтернативному ``quotas.yaml``.
ENV_QUOTAS = "PROKOP_QUOTAS"

#: Путь к политике по умолчанию (рядом с модулем).
DEFAULT_PATH = Path(__file__).with_name("quotas.yaml")

#: Ресурсы, по которым ведутся окна.
RESOURCES = ("msg", "heavy", "doc", "cost")

#: Календарные окна (час считается отдельно, скользящим окном).
CALENDAR_WINDOWS = ("day", "week", "month")

#: Все окна в порядке проверки.
WINDOWS = ("hour", "day", "week", "month")

#: Часовой пояс по умолчанию: Москва (МСК с 2014 года — UTC+3 без перехода).
DEFAULT_TIMEZONE = "Europe/Moscow"

#: Резервная политика: используется, если YAML отсутствует или испорчен.
DEFAULT_POLICY_DATA: dict[str, Any] = {
    "version": 1,
    "timezone": DEFAULT_TIMEZONE,
    "plans": {
        "free": {
            "msg": {"hour": 4, "day": 12, "week": 55, "month": 200},
            "heavy": {"hour": 0, "day": 0, "week": 1, "month": 1},
            "doc": {"hour": 1, "day": 1, "week": 3, "month": 10},
            "cost": {"month": 100, "per_request": 5},
        },
        "pro_beta": {
            "msg": {"hour": 5, "day": 10, "week": 60, "month": 200},
            "heavy": {"hour": 1, "day": 1, "week": 2, "month": 5},
            "doc": {"hour": 2, "day": 2, "week": 8, "month": 20},
            "cost": {"month": 135, "per_request": 15},
        },
        "pro": {
            "msg": {"hour": 15, "day": 60, "week": 250, "month": 600},
            "heavy": {"hour": 2, "day": 6, "week": 20, "month": 40},
            "doc": {"hour": 10, "day": 20, "week": 60, "month": 150},
            "cost": {"month": 1500, "per_request": 40},
        },
    },
    "campaign": {
        "budget": 50000,
        "period_days": 180,
        "alerts": [30000, 40000, 45000],
        "stop_activations": 45000,
        "freeze": 50000,
        "start": None,
    },
    # Тарифы пересчёта токенов в рубли: единственный источник чисел для
    # ``cost`` (движок, ход и журнал берут их отсюда, а не из констант в коде).
    "pricing": {"input_per_1k": 0.4, "output_per_1k": 1.2},
    "owners": [],
}


def _number(value: Any, default: float = 0) -> float:
    """Привести значение YAML к числу; мусор → значение по умолчанию."""
    if isinstance(value, bool):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class WindowLimits:
    """Лимиты одного ресурса по четырём окнам."""

    hour: float = 0
    day: float = 0
    week: float = 0
    month: float = 0

    def get(self, window: str) -> float:
        """Лимит по имени окна."""
        if window not in WINDOWS:
            raise ValueError(f"неизвестное окно: {window}")
        return float(getattr(self, window))

    def to_dict(self) -> dict[str, float]:
        return {window: self.get(window) for window in WINDOWS}

    @classmethod
    def from_dict(cls, data: Optional[Mapping[str, Any]]) -> "WindowLimits":
        data = data or {}
        return cls(
            hour=_number(data.get("hour")),
            day=_number(data.get("day")),
            week=_number(data.get("week")),
            month=_number(data.get("month")),
        )


@dataclass(frozen=True)
class PlanLimits:
    """Лимиты одного плана."""

    name: str
    msg: WindowLimits
    heavy: WindowLimits
    doc: WindowLimits
    cost_month: float
    cost_per_request: float

    def limits(self, resource: str) -> WindowLimits:
        """Лимиты ресурса; ``cost`` выражается только месячным окном."""
        if resource == "msg":
            return self.msg
        if resource == "heavy":
            return self.heavy
        if resource == "doc":
            return self.doc
        if resource == "cost":
            return WindowLimits(month=self.cost_month)
        raise ValueError(f"неизвестный ресурс: {resource}")

    @classmethod
    def from_dict(cls, name: str, data: Mapping[str, Any]) -> "PlanLimits":
        cost = data.get("cost") or {}
        return cls(
            name=name,
            msg=WindowLimits.from_dict(data.get("msg")),
            heavy=WindowLimits.from_dict(data.get("heavy")),
            doc=WindowLimits.from_dict(data.get("doc")),
            cost_month=_number(cost.get("month")),
            cost_per_request=_number(cost.get("per_request")),
        )


@dataclass(frozen=True)
class CampaignLimits:
    """Предохранители кампании: бюджет, алерты, стоп-лист, заморозка."""

    budget: float = 50000
    period_days: int = 180
    alerts: tuple[float, ...] = (30000, 40000, 45000)
    stop_activations: float = 45000
    freeze: float = 50000
    start: Optional[datetime] = None

    def alert_for(self, spend: float) -> Optional[float]:
        """Наибольший пересечённый порог алерта (или ``None``)."""
        crossed = [threshold for threshold in self.alerts if spend >= threshold]
        return max(crossed) if crossed else None

    @classmethod
    def from_dict(cls, data: Optional[Mapping[str, Any]]) -> "CampaignLimits":
        data = data or {}
        alerts_raw = data.get("alerts") or (30000, 40000, 45000)
        if not isinstance(alerts_raw, (list, tuple)):
            alerts_raw = (alerts_raw,)
        alerts = tuple(sorted(_number(value) for value in alerts_raw))
        start = data.get("start")
        start_dt: Optional[datetime] = None
        if start:
            try:
                start_dt = datetime.fromisoformat(str(start))
                if start_dt.tzinfo is None:
                    start_dt = start_dt.replace(tzinfo=timezone.utc)
            except ValueError:
                log.warning("Некорректная дата начала кампании: %r", start)
        return cls(
            budget=_number(data.get("budget"), 50000),
            period_days=int(_number(data.get("period_days"), 180)),
            alerts=alerts,
            stop_activations=_number(data.get("stop_activations"), 45000),
            freeze=_number(data.get("freeze"), 50000),
            start=start_dt,
        )


@dataclass(frozen=True)
class PriceTable:
    """Тарифы пересчёта токенов в рубли (₽ за 1 000 токенов).

    Один экземпляр на политику: им пользуются и бюджет хода
    (``Budgets.consume_cost``), и движок гейтвея при фиксации ``cost``.
    """

    input_per_1k: float = 0.4
    output_per_1k: float = 1.2

    def cost(self, tokens_in: int = 0, tokens_out: int = 0) -> float:
        """Себестоимость хода в рублях по фактическим токенам."""
        return (
            max(0, int(tokens_in)) * self.input_per_1k / 1000.0
            + max(0, int(tokens_out)) * self.output_per_1k / 1000.0
        )

    def to_dict(self) -> dict[str, float]:
        return {
            "input_per_1k": self.input_per_1k,
            "output_per_1k": self.output_per_1k,
        }

    @classmethod
    def from_dict(cls, data: Optional[Mapping[str, Any]]) -> "PriceTable":
        data = data or {}
        defaults = DEFAULT_POLICY_DATA["pricing"]
        return cls(
            input_per_1k=_number(data.get("input_per_1k"), defaults["input_per_1k"]),
            output_per_1k=_number(data.get("output_per_1k"), defaults["output_per_1k"]),
        )


@dataclass(frozen=True)
class QuotaPolicy:
    """Полная политика: планы, кампания, тарифы, владельцы."""

    plans: dict[str, PlanLimits]
    campaign: CampaignLimits
    owners: frozenset[str]
    timezone: str = DEFAULT_TIMEZONE
    version: int = 1
    pricing: PriceTable = PriceTable()

    def plan(self, name: str) -> PlanLimits:
        """Лимиты плана; неизвестный план трактуется как ``free``.

        Молчаливый откат выбран намеренно: неизвестное имя плана не должно
        открывать лимиты Pro или ронять ход. Причина фиксируется в логе.
        """
        found = self.plans.get(name)
        if found is not None:
            return found
        log.warning("Неизвестный план %r; применяются лимиты free", name)
        return self.plans["free"]

    def is_owner(self, user_key: str) -> bool:
        """True, если ключу доступны владельческие команды."""
        return user_key in self.owners

    def known(self) -> tuple[str, ...]:
        return tuple(self.plans)

    @classmethod
    def from_dict(cls, data: Optional[Mapping[str, Any]]) -> "QuotaPolicy":
        data = data or {}
        plans: dict[str, PlanLimits] = {}
        plans_data = data.get("plans")
        if not isinstance(plans_data, Mapping):
            plans_data = {}
        for name, spec in plans_data.items():
            if not isinstance(spec, Mapping):
                log.warning("План %r описан не словарём; пропущен", name)
                continue
            plans[str(name)] = PlanLimits.from_dict(str(name), spec)
        if not plans:
            log.warning("В политике нет планов; используется резервная free")
            plans["free"] = PlanLimits.from_dict(
                "free", DEFAULT_POLICY_DATA["plans"]["free"]
            )
        owners = frozenset(str(item) for item in (data.get("owners") or ()))
        return cls(
            plans=plans,
            campaign=CampaignLimits.from_dict(data.get("campaign")),
            owners=owners,
            timezone=str(data.get("timezone") or DEFAULT_TIMEZONE),
            version=int(_number(data.get("version"), 1)),
            pricing=PriceTable.from_dict(data.get("pricing")),
        )


def _policy_path(path: Optional[Path] = None) -> Path:
    if path is not None:
        return Path(path)
    override = os.environ.get(ENV_QUOTAS)
    if override:
        return Path(override).expanduser()
    return DEFAULT_PATH


def load_policy(path: Optional[Path] = None) -> QuotaPolicy:
    """Загрузить политику квот.

    Порядок: явный путь → ``PROKOP_QUOTAS`` → файл рядом с модулем. При
    отсутствии или ошибке разбора возвращается резервная политика (числа
    совпадают с ``quotas.yaml``), чтобы ход не падал из-за конфигурации.
    """
    target = _policy_path(path)
    if not target.exists():
        log.warning("Файл квот %s не найден; используется резервная политика", target)
        return QuotaPolicy.from_dict(DEFAULT_POLICY_DATA)
    try:
        with open(target, "r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
    except (OSError, yaml.YAMLError) as exc:
        log.warning("Не удалось прочитать %s: %s; используется резерв", target, exc)
        return QuotaPolicy.from_dict(DEFAULT_POLICY_DATA)
    if not isinstance(data, Mapping):
        log.warning("Политика квот %s имеет неверную форму; используется резерв", target)
        return QuotaPolicy.from_dict(DEFAULT_POLICY_DATA)
    return QuotaPolicy.from_dict(data)


# --- часовой пояс и границы окон -----------------------------------------


def resolve_timezone(name: Optional[str] = None) -> tzinfo:
    """Часовой пояс политики; при отсутствии tzdata — фиксированный МСК.

    ``ZoneInfo`` на Windows без пакета ``tzdata`` может быть недоступен.
    Москва с 2014 года живёт в UTC+3 без перехода на летнее время, поэтому
    фиксированный сдвиг — точная замена.
    """
    key = name or DEFAULT_TIMEZONE
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(key)
    except Exception:  # noqa: BLE001 — отсутствие tzdata не должно ронять ход
        if key == DEFAULT_TIMEZONE:
            return timezone(timedelta(hours=3), "MSK")
        return timezone.utc


def calendar_start(window: str, now: datetime, tz_name: Optional[str] = None) -> datetime:
    """Начало календарного окна в часовом поясе политики."""
    if window not in CALENDAR_WINDOWS:
        raise ValueError(f"окно {window!r} не календарное")
    local = now.astimezone(resolve_timezone(tz_name))
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    if window == "day":
        return midnight
    if window == "week":
        return midnight - timedelta(days=midnight.weekday())
    return midnight.replace(day=1)


def next_reset(window: str, now: datetime, tz_name: Optional[str] = None) -> datetime:
    """Момент, когда календарное окно освободится."""
    if window == "hour":
        return now + timedelta(hours=1)
    if window not in CALENDAR_WINDOWS:
        raise ValueError(f"неизвестное окно: {window}")
    local = now.astimezone(resolve_timezone(tz_name))
    if window == "day":
        return (local + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
    if window == "week":
        days = 7 - local.weekday()
        return (local + timedelta(days=days)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
    if local.month == 12:
        return local.replace(
            year=local.year + 1, month=1, day=1,
            hour=0, minute=0, second=0, microsecond=0,
        )
    return local.replace(
        month=local.month + 1, day=1,
        hour=0, minute=0, second=0, microsecond=0,
    )
