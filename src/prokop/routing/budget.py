"""Бюджет стоимости роутера: сессия и день, дневной ledger под блокировкой.

Лимиты задаются числами в единицах тарифа профиля (валюта в ядре не
зашивается). Сессионный расход живёт в памяти объекта ``CostBudget``,
дневной — в ``<home>/usage/cost.json`` формата ``{"date": "YYYY-MM-DD",
"spent": float}``. Запись ledger атомарная: временный файл рядом +
``os.replace`` под межпроцессной блокировкой :class:`prokop.lockfile.FileLock`.
Сутки определяются по часовому поясу профиля через
:func:`prokop.timeutil.now`; для тестов инъектируется ``today_fn``.

Списывается только известная цена: ``None`` (цена неизвестна) не меняет ни
сессионный, ни дневной расход. Проверка лимита выполняется **до** вызова
модели: при исчерпании — :class:`BudgetExhaustedError` с явным текстом,
поведение ``refuse``/``downgrade`` реализует транспорт/роутер.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional, Union

from prokop.home import home_dir
from prokop.lockfile import FileLock
from prokop.timeutil import now as timeutil_now

#: Политики при исчерпании бюджета.
ON_EXHAUSTED_MODES = ("refuse", "downgrade")

#: Каталог и файл дневного ledger относительно домашнего каталога профиля.
USAGE_DIRNAME = "usage"
COST_FILENAME = "cost.json"
LOCK_FILENAME = "cost.lock"


def cost_ledger_path(home: Union[str, Path]) -> Path:
    """Путь дневного ledger стоимости в профиле."""
    return Path(home) / USAGE_DIRNAME / COST_FILENAME


def _cost_lock_path(home: Union[str, Path]) -> Path:
    return Path(home) / USAGE_DIRNAME / LOCK_FILENAME


def read_ledger(path: Union[str, Path]) -> dict[str, object]:
    """Прочитать ledger как словарь (битый/отсутствующий — пустой расход).

    Возвращает ``{"date": str | None, "spent": float}``. Битый JSON не
    роняет чтение: считается, что за дату ничего не записано.
    """
    file_path = Path(path)
    if not file_path.exists():
        return {"date": None, "spent": 0.0}
    try:
        data = json.loads(file_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"date": None, "spent": 0.0}
    if not isinstance(data, dict):
        return {"date": None, "spent": 0.0}
    date_value = data.get("date")
    today = str(date_value) if isinstance(date_value, str) and date_value else None
    try:
        spent = max(0.0, float(data.get("spent", 0.0)))
    except (TypeError, ValueError):
        spent = 0.0
    return {"date": today, "spent": spent}


def _read_downgrade_flag(path: Path, date: str) -> bool:
    """Отметка «даунгрейд по бюджету уже использован» за дату из ledger."""
    if not path.exists():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    return str(data.get("date")) == date and bool(data.get("downgrade_used"))


def _atomic_write_json(path: Path, payload: dict[str, object]) -> None:
    """Атомарная запись JSON: временный файл рядом + ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


class BudgetExhaustedError(RuntimeError):
    """Бюджет стоимости исчерпан — вызов модели не выполняется.

    Атрибуты ``scope`` (``session``/``daily``), ``limit`` и ``spent`` дают
    вызывающему машинную причину; текст сообщения содержит «бюджет исчерпан»
    (его показывает CLI с кодом 2).
    """

    def __init__(
        self,
        message: str,
        *,
        scope: Optional[str] = None,
        limit: Optional[float] = None,
        spent: Optional[float] = None,
    ) -> None:
        super().__init__(message)
        self.scope = scope
        self.limit = limit
        self.spent = spent


class CostBudget:
    """Бюджет стоимости: лимит сессии (память) и лимит дня (ledger).

    Args:
        session_limit: лимит расхода сессии/процесса или ``None``.
        daily_limit: дневной лимит или ``None``.
        on_exhausted: политика ``refuse`` (по умолчанию) или ``downgrade``.
        home: домашний каталог профиля (по умолчанию ``prokop.home.home_dir()``).
        timezone: часовой пояс профиля для определения даты (как ``config.timezone``).
        today_fn: инъекция текущей даты (строка ``YYYY-MM-DD`` или ``date``)
            для тестов; по умолчанию дата по ``timeutil.now(timezone)``.
        ignore_ledger: не читать и не писать дневной ledger (предпросмотр
            ``models route``): лимиты остаются признаком конфигурации, но не
            применяются к реальному расходу и файл не меняется.
    """

    def __init__(
        self,
        *,
        session_limit: Optional[float] = None,
        daily_limit: Optional[float] = None,
        on_exhausted: str = "refuse",
        home: Optional[Union[str, Path]] = None,
        timezone: Optional[str] = None,
        today_fn: Optional[Callable[[], object]] = None,
        ignore_ledger: bool = False,
    ) -> None:
        if on_exhausted not in ON_EXHAUSTED_MODES:
            raise ValueError(
                f"on_exhausted: ожидается {' или '.join(ON_EXHAUSTED_MODES)}, "
                f"получено {on_exhausted!r}"
            )
        self.session_limit = None if session_limit is None else float(session_limit)
        self.daily_limit = None if daily_limit is None else float(daily_limit)
        self.on_exhausted = on_exhausted
        self._home = Path(home) if home is not None else None
        self.timezone = timezone
        self._today_fn = today_fn
        self.ignore_ledger = bool(ignore_ledger)
        self._session_spent = 0.0
        self._downgrade_used_date: Optional[str] = None
        self._thread_lock = threading.RLock()

    # --- пути и дата ------------------------------------------------------

    @property
    def home(self) -> Path:
        """Домашний каталог профиля (явный или из окружения)."""
        return self._home if self._home is not None else home_dir()

    @property
    def ledger_path(self) -> Path:
        """Путь дневного ledger ``<home>/usage/cost.json``."""
        return cost_ledger_path(self.home)

    def today(self) -> str:
        """Текущая дата ``YYYY-MM-DD`` (инъекция ``today_fn`` или timeutil)."""
        value: object
        if self._today_fn is not None:
            value = self._today_fn()
        else:
            value = timeutil_now(self.timezone).date()
        if isinstance(value, datetime):
            value = value.date()
        if hasattr(value, "isoformat"):
            return str(value.isoformat())[:10]  # type: ignore[union-attr]
        return str(value)

    # --- чтение/запись дневного ledger ------------------------------------

    def _daily_spent_locked(self, date: str) -> float:
        """Дневной расход из ledger (вызывать под блокировкой)."""
        if self.ignore_ledger:
            return 0.0
        state = read_ledger(self.ledger_path)
        if state.get("date") != date:
            return 0.0
        return float(state.get("spent", 0.0))

    @property
    def downgrade_used(self) -> bool:
        """Использован ли уже разрешённый даунгрейд-вызов за текущие сутки.

        Отметка живёт в памяти сессии и в дневном ledger (поле
        ``downgrade_used``), чтобы следующий CLI-ход/процесс отказал, а не
        получал бесконечный дешёвый вызов при исчерпанном лимите.
        """
        if self.ignore_ledger:
            return False
        with self._thread_lock:
            today = self.today()
            if self._downgrade_used_date == today:
                return True
            return _read_downgrade_flag(self.ledger_path, today)

    def mark_downgrade_used(self) -> None:
        """Отметить израсходованный разрешённый даунгрейд-вызов (память+ledger)."""
        with self._thread_lock:
            today = self.today()
            self._downgrade_used_date = today
            if self.ignore_ledger:
                return
            lock_path = _cost_lock_path(self.home)
            with FileLock(lock_path):
                current = self._daily_spent_locked(today)
                _atomic_write_json(
                    self.ledger_path,
                    {
                        "date": today,
                        "spent": round(current, 10),
                        "downgrade_used": True,
                    },
                )

    def daily_spent(self) -> float:
        """Дневной расход за текущую дату (без изменения файла)."""
        return self._daily_spent_locked(self.today())

    @property
    def session_spent(self) -> float:
        """Расход текущей сессии в памяти."""
        with self._thread_lock:
            return self._session_spent

    # --- лимиты -----------------------------------------------------------

    def exceeded(self) -> Optional[str]:
        """Какая область исчерпана: ``"session"``, ``"daily"`` или ``None``."""
        with self._thread_lock:
            if self.session_limit is not None and self._session_spent >= self.session_limit:
                return "session"
            if self.daily_limit is not None:
                today = self.today()
                spent = self._daily_spent_locked(today)
                if spent >= self.daily_limit:
                    return "daily"
            return None

    def check(self) -> None:
        """Проверить лимиты перед вызовом; при исчерпании — исключение."""
        with self._thread_lock:
            scope = self.exceeded()
            if scope is None:
                return
            if scope == "session":
                limit = self.session_limit
                spent = self._session_spent
                raise BudgetExhaustedError(
                    f"бюджет исчерпан: лимит сессии {limit:g} (израсходовано {spent:g})",
                    scope="session",
                    limit=limit,
                    spent=spent,
                )
            today = self.today()
            limit = self.daily_limit
            spent = self._daily_spent_locked(today)
            raise BudgetExhaustedError(
                f"бюджет исчерпан: дневной лимит {limit:g} за {today} (израсходовано {spent:g})",
                scope="daily",
                limit=limit,
                spent=spent,
            )

    # --- списание ---------------------------------------------------------

    def consume(self, cost: Optional[float]) -> float:
        """Учесть фактическую стоимость; ``None`` (неизвестная цена) — не списывать.

        Возвращает списанную сумму (``0.0`` для неизвестной/нулевой цены).
        Дневной ledger обновляется под :class:`FileLock` атомарной записью.
        """
        if cost is None:
            return 0.0
        try:
            amount = float(cost)
        except (TypeError, ValueError):
            return 0.0
        if amount <= 0.0:
            return 0.0
        with self._thread_lock:
            today = self.today()
            if not self.ignore_ledger:
                lock_path = _cost_lock_path(self.home)
                with FileLock(lock_path):
                    current = self._daily_spent_locked(today)
                    updated = current + amount
                    payload: dict[str, object] = {
                        "date": today,
                        "spent": round(updated, 10),
                    }
                    if self._downgrade_used_date == today or _read_downgrade_flag(
                        self.ledger_path, today
                    ):
                        payload["downgrade_used"] = True
                    _atomic_write_json(self.ledger_path, payload)
            self._session_spent += amount
            return amount

    # --- снимок -----------------------------------------------------------

    def snapshot(self) -> dict[str, object]:
        """Снимок счётчиков и лимитов (для CLI ``usage`` и журнала)."""
        with self._thread_lock:
            today = self.today()
            daily = self._daily_spent_locked(today)
            session = self._session_spent
            return {
                "date": today,
                "active": self.session_limit is not None or self.daily_limit is not None,
                "on_exhausted": self.on_exhausted,
                "session_spent": session,
                "session_limit": self.session_limit,
                "session_exceeded": (
                    self.session_limit is not None and session >= self.session_limit
                ),
                "daily_spent": daily,
                "daily_limit": self.daily_limit,
                "daily_exceeded": (
                    self.daily_limit is not None and daily >= self.daily_limit
                ),
                "ledger_path": str(self.ledger_path),
            }
