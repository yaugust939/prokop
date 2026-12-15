"""Пул ключей провайдера: ротация, кулдауны и маскировка значений.

Пул — надстройка над существующим списком ``profile.env_vars`` и новой секцией
``providers.<имя>.keys`` / ``env_vars`` / ``key_strategy``. Имена переменных
окружения собираются в порядке: ``profile.env_vars`` → ``settings.env_vars`` →
``settings.keys`` → явные ``env_vars``/``keys`` аргументы конструктора; повторы
убираются. Ссылки ``env:ИМЯ`` принимаются и нормализуются к имени переменной.
Значения читаются из переданного ``env`` (по умолчанию ``os.environ``) на
построении пула; пустые и отсутствующие переменные пропускаются. Если ключей
нет вовсе, пул пуст и :meth:`acquire` возвращает ``None`` (не падает).

Стратегии:

- ``fill_first`` — первый доступный ключ в порядке объявления используется
  повторно, пока не уйдёт в кулдаун/не станет нерабочим; после 429/401/403
  берётся следующий доступный ключ;
- ``round_robin`` — каждый :meth:`acquire` переходит к следующему доступному
  ключу по кругу.

Состояния ключа: ``available``, ``cooldown`` (после 429, до ``now +
retry_after`` с потолком ``retry_after_cap_s``; без ``Retry-After`` — от 30 с
с удвоением) и ``disabled`` (после 401/403 — до перезапуска процесса или
:meth:`reset`). Если все ключи в кулдауне или отключены, :meth:`acquire`
возвращает ``None`` — ожидание внутри пула не выполняется, решение о
повторе/фолбэке принимает вызывающий код.

Значения ключей никогда не попадают в ``repr``/``str``/``snapshot``/логи/
ошибки: снаружи видны только ``key_id`` (первые 8 символов sha256 значения),
состояние и ``cooldown_until``.
"""

from __future__ import annotations

import math
import os
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping, Optional

from prokop.logging_setup import get_logger
from prokop.providers.config import (
    DEFAULT_KEY_STRATEGY,
    DEFAULT_RETRY_AFTER_CAP_S,
    KEY_STRATEGIES,
)
from prokop.providers.errors import key_id_of

log = get_logger("providers.keypool")

#: Кулдаун ключа по умолчанию при 429 без ``Retry-After`` (секунды).
DEFAULT_KEY_COOLDOWN_S = 30.0


def _normalize_env_name(raw: Any) -> Optional[str]:
    """Нормализовать имя переменной окружения (снять префикс ``env:``)."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if text.lower().startswith("env:"):
        text = text[4:].strip()
    return text or None


def _dedupe(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            result.append(item)
    return result


@dataclass
class _KeyEntry:
    """Внутренняя запись ключа; значение хранится только здесь."""

    env_var: str
    key_id: str
    value: str
    disabled: bool = False
    cooldown_until: Optional[float] = None
    rate_failures: int = 0

    def __repr__(self) -> str:
        return (
            f"_KeyEntry(env_var={self.env_var!r}, key_id={self.key_id!r}, "
            f"disabled={self.disabled!r}, cooldown_until={self.cooldown_until!r})"
        )


class KeyPool:
    """Пул ключей одного провайдера с кулдаунами и отключением нерабочих."""

    def __init__(
        self,
        provider: str = "",
        env: Optional[Mapping[str, str]] = None,
        *,
        profile: Any = None,
        settings: Any = None,
        env_vars: Iterable[str] = (),
        keys: Iterable[str] = (),
        strategy: Optional[str] = None,
        retry_after_cap_s: float = DEFAULT_RETRY_AFTER_CAP_S,
        now_fn: Optional[Callable[[], float]] = None,
    ) -> None:
        if profile is not None:
            profile_name = getattr(profile, "name", None)
            if not provider and isinstance(profile_name, str):
                provider = profile_name
        self._provider = str(provider or "")
        self._strategy = strategy or (
            getattr(settings, "key_strategy", None) if settings is not None else None
        ) or DEFAULT_KEY_STRATEGY
        if self._strategy not in KEY_STRATEGIES:
            raise ValueError(
                f"неизвестная стратегия пула ключей {self._strategy!r}; "
                f"допустимы {', '.join(KEY_STRATEGIES)}"
            )
        try:
            cap = float(retry_after_cap_s)
        except (TypeError, ValueError):
            cap = DEFAULT_RETRY_AFTER_CAP_S
        self._retry_after_cap_s = cap if math.isfinite(cap) and cap >= 0 else DEFAULT_RETRY_AFTER_CAP_S
        self._now_fn: Callable[[], float] = now_fn or time.monotonic
        self._rr_index = 0
        self._last_key_id: Optional[str] = None

        raw_names: list[str] = []
        if profile is not None:
            for item in getattr(profile, "env_vars", None) or ():
                raw_names.append(str(item))
        if settings is not None:
            for item in getattr(settings, "env_vars", None) or ():
                raw_names.append(str(item))
            for item in getattr(settings, "keys", None) or ():
                raw_names.append(str(item))
        raw_names.extend(str(item) for item in env_vars)
        raw_names.extend(str(item) for item in keys)
        names = _dedupe(
            name for name in (_normalize_env_name(item) for item in raw_names) if name
        )

        env_map: Mapping[str, str] = os.environ if env is None else env
        entries: list[_KeyEntry] = []
        seen_key_ids: set[str] = set()
        for name in names:
            value = env_map.get(name) if hasattr(env_map, "get") else None
            if not value:
                continue
            text = str(value)
            key_id = key_id_of(text)
            if key_id is None or key_id in seen_key_ids:
                continue
            seen_key_ids.add(key_id)
            entries.append(_KeyEntry(env_var=name, key_id=key_id, value=text))
        self._entries: list[_KeyEntry] = entries

    # --- построение -------------------------------------------------------

    @classmethod
    def from_config(
        cls,
        provider: str,
        *,
        profile: Any = None,
        settings: Any = None,
        env: Optional[Mapping[str, str]] = None,
        strategy: Optional[str] = None,
        retry_after_cap_s: float = DEFAULT_RETRY_AFTER_CAP_S,
        now_fn: Optional[Callable[[], float]] = None,
    ) -> "KeyPool":
        """Собрать пул по профилю провайдера и его настройкам из конфигурации."""
        return cls(
            provider,
            env,
            profile=profile,
            settings=settings,
            strategy=strategy,
            retry_after_cap_s=retry_after_cap_s,
            now_fn=now_fn,
        )

    # --- служебные --------------------------------------------------------

    def _now(self) -> float:
        return float(self._now_fn())

    def _refresh(self, entry: _KeyEntry, now: float) -> None:
        if entry.cooldown_until is not None and entry.cooldown_until <= now:
            entry.cooldown_until = None
            entry.rate_failures = 0

    def _find(self, key_id: Any) -> Optional[_KeyEntry]:
        if key_id is None:
            return None
        text = str(key_id)
        for entry in self._entries:
            if entry.key_id == text:
                return entry
        hashed = key_id_of(text)
        if hashed:
            for entry in self._entries:
                if entry.key_id == hashed:
                    return entry
        return None

    # --- выбор ключа ------------------------------------------------------

    def acquire(self) -> Optional[str]:
        """Выбрать доступный ключ и вернуть его значение (``None`` — нет доступных)."""
        now = self._now()
        count = len(self._entries)
        if count == 0:
            return None
        for entry in self._entries:
            self._refresh(entry, now)
        start = self._rr_index if self._strategy == "round_robin" else 0
        for offset in range(count):
            index = (start + offset) % count
            entry = self._entries[index]
            if entry.disabled or entry.cooldown_until is not None:
                continue
            if self._strategy == "round_robin":
                self._rr_index = (index + 1) % count
            self._last_key_id = entry.key_id
            return entry.value
        return None

    def next(self) -> Optional[str]:
        """Синоним :meth:`acquire`."""
        return self.acquire()

    def current_key_id(self) -> Optional[str]:
        """``key_id`` ключа, выбранного последним :meth:`acquire`."""
        return self._last_key_id

    @property
    def provider(self) -> str:
        return self._provider

    @property
    def strategy(self) -> str:
        return self._strategy

    @property
    def retry_after_cap_s(self) -> float:
        return self._retry_after_cap_s

    def key_ids(self) -> tuple[str, ...]:
        """Идентификаторы всех ключей пула в порядке объявления."""
        return tuple(entry.key_id for entry in self._entries)

    def __len__(self) -> int:
        return len(self._entries)

    # --- обратная связь о ключе ------------------------------------------

    def mark_rate_limited(self, key_id: Any, retry_after: Optional[float] = None) -> bool:
        """Увести ключ на кулдаун: ``now + retry_after`` с потолком ``retry_after_cap_s``.

        ``retry_after`` ``None`` означает экспоненциальный кулдаун от 30 с
        (30, 60, ... с потолком). Неизвестный ``key_id`` — ``False``.
        """
        entry = self._find(key_id)
        if entry is None:
            return False
        now = self._now()
        delay: Optional[float] = None
        if retry_after is not None and not isinstance(retry_after, bool):
            try:
                value = float(retry_after)
            except (TypeError, ValueError):
                value = None
            if value is not None and math.isfinite(value):
                delay = max(0.0, value)
        if delay is None:
            delay = DEFAULT_KEY_COOLDOWN_S * (2 ** min(entry.rate_failures, 10))
            entry.rate_failures += 1
        delay = min(delay, self._retry_after_cap_s)
        entry.cooldown_until = now + delay
        log.debug(
            "keypool %s: ключ %s на кулдауне до %.3f",
            self._provider or "?",
            entry.key_id,
            entry.cooldown_until,
        )
        return True

    def mark_auth_failed(self, key_id: Any) -> bool:
        """Отключить ключ (401/403) до перезапуска процесса или :meth:`reset`."""
        entry = self._find(key_id)
        if entry is None:
            return False
        entry.disabled = True
        entry.cooldown_until = None
        log.warning(
            "keypool %s: ключ %s помечен нерабочим (auth)",
            self._provider or "?",
            entry.key_id,
        )
        return True

    def mark_ok(self, key_id: Any) -> bool:
        """Снять кулдаун после успешного вызова; ``disabled`` не снимается."""
        entry = self._find(key_id)
        if entry is None:
            return False
        entry.cooldown_until = None
        entry.rate_failures = 0
        return True

    def reset(self) -> None:
        """Сбросить кулдауны и пометки нерабочих ключей (перезапуск/doctor)."""
        for entry in self._entries:
            entry.disabled = False
            entry.cooldown_until = None
            entry.rate_failures = 0
        self._rr_index = 0
        self._last_key_id = None

    # --- наблюдаемость без секретов --------------------------------------

    def snapshot(self) -> list[dict[str, Any]]:
        """Состояние ключей: только ``key_id``, ``state`` и ``cooldown_until``."""
        now = self._now()
        result: list[dict[str, Any]] = []
        for entry in self._entries:
            if not entry.disabled:
                self._refresh(entry, now)
            if entry.disabled:
                state = "disabled"
                cooldown_until = None
            elif entry.cooldown_until is not None:
                state = "cooldown"
                cooldown_until = entry.cooldown_until
            else:
                state = "available"
                cooldown_until = None
            result.append(
                {
                    "key_id": entry.key_id,
                    "state": state,
                    "cooldown_until": cooldown_until,
                }
            )
        return result

    def __repr__(self) -> str:
        return (
            f"KeyPool(provider={self._provider!r}, strategy={self._strategy!r}, "
            f"keys={self.snapshot()!r})"
        )

    def __str__(self) -> str:
        return self.__repr__()


#: Псевдоним на случай использования имени ``KeyRing`` в других модулях.
KeyRing = KeyPool


__all__ = ["DEFAULT_KEY_COOLDOWN_S", "KeyPool", "KeyRing"]
