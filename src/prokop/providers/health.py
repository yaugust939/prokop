"""Состояние здоровья провайдеров и ключей (``state/health.json``, v1).

Состояние ведётся в памяти и best-effort сохраняется атомарно в
``~/.prokop/<профиль>/state/health.json`` (через :func:`prokop.paths.replace_file`):
ошибка записи логируется warning-ом, ход не прерывается, состояние остаётся в
памяти. Повреждённый, недоступный или отсутствующий файл дают warning и пустое
состояние.

Формат файла (версия 1)::

    {
      "version": 1,
      "updated_at": "2026-12-15T10:00:00+00:00",
      "providers": {
        "deepseek": {
          "state": "ok|cooldown|disabled",
          "cooldown_until": null,
          "failures": 0,
          "last_category": null,
          "keys": {
            "abcd1234": {
              "state": "ok|cooldown|disabled",
              "cooldown_until": null,
              "failures": 0,
              "last_category": null
            }
          }
        }
      }
    }

Ключи хранятся только по ``key_id`` (первые 8 символов sha256 значения);
значения ключей в файл, snapshot и логи не попадают.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from prokop.logging_setup import get_logger
from prokop.paths import replace_file, resolve_health_path

log = get_logger("providers.health")

#: Версия формата файла состояния.
HEALTH_VERSION = 1

#: Допустимые состояния провайдера/ключа.
HEALTH_STATES = ("ok", "cooldown", "disabled")

#: Кулдауны по умолчанию (секунды).
DEFAULT_PROVIDER_COOLDOWN_S = 60.0
DEFAULT_PROVIDER_MAX_COOLDOWN_S = 600.0
DEFAULT_KEY_COOLDOWN_S = 30.0


def _now_float(now_fn: Optional[Callable[[], float]]) -> float:
    try:
        return float(now_fn()) if now_fn is not None else time.time()
    except Exception:  # noqa: BLE001 — часы не должны ронять ход
        return time.time()


def _iso_now(now_ts: float) -> str:
    try:
        return datetime.fromtimestamp(now_ts, tz=timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return datetime.now(timezone.utc).isoformat()


def _empty_entry() -> dict[str, Any]:
    return {
        "state": "ok",
        "cooldown_until": None,
        "failures": 0,
        "last_category": None,
    }


def _normalize_entry(raw: Any) -> dict[str, Any]:
    """Привести запись состояния к ожидаемой форме (без значений ключей)."""
    entry = _empty_entry()
    if not isinstance(raw, Mapping):
        return entry
    state = raw.get("state", "ok")
    if state not in HEALTH_STATES:
        state = "ok"
    entry["state"] = state
    cooldown = raw.get("cooldown_until")
    if isinstance(cooldown, bool) or not isinstance(cooldown, (int, float)):
        entry["cooldown_until"] = None
    else:
        entry["cooldown_until"] = float(cooldown)
    failures = raw.get("failures", 0)
    if isinstance(failures, bool) or not isinstance(failures, int) or failures < 0:
        failures = 0
    entry["failures"] = failures
    last_category = raw.get("last_category")
    entry["last_category"] = str(last_category) if last_category is not None else None
    return entry


@dataclass
class ProviderHealth:
    """Состояние одного провайдера и его ключей (ключи — по ``key_id``)."""

    provider: str = ""
    state: str = "ok"
    cooldown_until: Optional[float] = None
    failures: int = 0
    last_category: Optional[str] = None
    keys: dict[str, dict[str, Any]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.state not in HEALTH_STATES:
            self.state = "ok"
        if self.cooldown_until is not None:
            try:
                self.cooldown_until = float(self.cooldown_until)
            except (TypeError, ValueError):
                self.cooldown_until = None
        if not isinstance(self.keys, dict):
            self.keys = {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "cooldown_until": self.cooldown_until,
            "failures": int(self.failures),
            "last_category": self.last_category,
            "keys": {
                str(key_id): _normalize_entry(item)
                for key_id, item in self.keys.items()
            },
        }

    @classmethod
    def from_dict(cls, provider: str, data: Any) -> "ProviderHealth":
        entry = _normalize_entry(data)
        keys: dict[str, dict[str, Any]] = {}
        raw_keys = data.get("keys") if isinstance(data, Mapping) else None
        if isinstance(raw_keys, Mapping):
            for key_id, item in raw_keys.items():
                if not isinstance(key_id, str) or not key_id:
                    continue
                keys[key_id] = _normalize_entry(item)
        return cls(
            provider=str(provider),
            state=entry["state"],
            cooldown_until=entry["cooldown_until"],
            failures=entry["failures"],
            last_category=entry["last_category"],
            keys=keys,
        )

    def snapshot(self, now: Optional[float] = None) -> dict[str, Any]:
        """Снимок записи; истёкшие кулдауны показываются как ``ok``."""
        state = self.state
        cooldown_until = self.cooldown_until
        if state == "cooldown" and cooldown_until is not None and now is not None:
            if cooldown_until <= now:
                state = "ok"
                cooldown_until = None
        keys: dict[str, Any] = {}
        for key_id, raw in self.keys.items():
            entry = _normalize_entry(raw)
            key_state = entry["state"]
            key_cooldown = entry["cooldown_until"]
            if key_state == "cooldown" and key_cooldown is not None and now is not None:
                if key_cooldown <= now:
                    key_state = "ok"
                    key_cooldown = None
            keys[key_id] = {
                "state": key_state,
                "cooldown_until": key_cooldown,
                "failures": entry["failures"],
                "last_category": entry["last_category"],
            }
        return {
            "state": state,
            "cooldown_until": cooldown_until,
            "failures": int(self.failures),
            "last_category": self.last_category,
            "keys": keys,
        }


class HealthState:
    """Состояние здоровья провайдеров/ключей с best-effort персистентностью."""

    def __init__(
        self,
        path: Optional[Path | str] = None,
        *,
        now_fn: Optional[Callable[[], float]] = None,
        persist: bool = True,
    ) -> None:
        self.now_fn: Callable[[], float] = now_fn or time.time
        self.persist = bool(persist)
        if path is not None:
            self.path: Optional[Path] = Path(path)
        elif self.persist:
            self.path = resolve_health_path()
        else:
            self.path = None
        self.version = HEALTH_VERSION
        self.updated_at: Optional[str] = None
        self.providers: dict[str, ProviderHealth] = {}
        self.save_errors = 0
        self.load()

    # --- загрузка/сохранение ---------------------------------------------

    def load(self) -> None:
        """Загрузить состояние из файла (best-effort; ошибка → пустое состояние)."""
        if self.path is None:
            return
        if not self.path.exists():
            log.warning("health: файл состояния %s не найден; пустое состояние", self.path)
            self.providers = {}
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001 — битый файл не роняет ход
            log.warning("health: не удалось прочитать %s: %s; пустое состояние", self.path, exc)
            self.providers = {}
            return
        if not isinstance(data, dict):
            log.warning("health: %s имеет неверную форму; пустое состояние", self.path)
            self.providers = {}
            return
        version = data.get("version", data.get("v"))
        if version != HEALTH_VERSION:
            log.warning(
                "health: неподдерживаемая версия %r в %s; пустое состояние",
                version,
                self.path,
            )
            self.providers = {}
            return
        raw_providers = data.get("providers")
        if raw_providers is not None and not isinstance(raw_providers, dict):
            log.warning("health: секция providers не словарь; пустое состояние")
            self.providers = {}
            return
        providers: dict[str, ProviderHealth] = {}
        for name, raw in (raw_providers or {}).items():
            if not isinstance(name, str) or not name:
                continue
            providers[name] = ProviderHealth.from_dict(name, raw)
        self.providers = providers
        updated = data.get("updated_at")
        self.updated_at = str(updated) if updated is not None else None

    def snapshot(self) -> dict[str, Any]:
        """JSON-совместимый снимок для CLI/doctor (без значений ключей)."""
        now = _now_float(self.now_fn)
        return {
            "version": HEALTH_VERSION,
            "updated_at": self.updated_at,
            "providers": {
                name: record.snapshot(now=now)
                for name, record in sorted(self.providers.items())
            },
        }

    def save(self) -> bool:
        """Атомарно сохранить состояние; ошибка → warning и ``False``."""
        if not self.persist or self.path is None:
            return True
        now = _now_float(self.now_fn)
        self.updated_at = _iso_now(now)
        payload = self.snapshot()
        tmp_name: Optional[str] = None
        try:
            parent = self.path.parent
            parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                dir=str(parent), prefix=".health-", suffix=".tmp"
            )
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                json.dump(payload, fh, ensure_ascii=False, sort_keys=True, indent=2)
                fh.write("\n")
            replace_file(tmp_name, self.path)
            tmp_name = None
            return True
        except Exception as exc:  # noqa: BLE001 — health не роняет ход
            self.save_errors += 1
            log.warning("health: не удалось сохранить %s: %s", self.path, exc)
            return False
        finally:
            if tmp_name and os.path.exists(tmp_name):
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass

    # --- провайдеры -------------------------------------------------------

    def provider(self, name: str, *, create: bool = True) -> Optional[ProviderHealth]:
        record = self.providers.get(name)
        if record is None and create:
            record = ProviderHealth(provider=name)
            self.providers[name] = record
        return record

    def _persist(self) -> None:
        if self.persist:
            self.save()

    def cooldown_remaining(self, provider: str) -> float:
        record = self.providers.get(provider)
        if record is None or record.state != "cooldown" or record.cooldown_until is None:
            return 0.0
        return max(0.0, record.cooldown_until - _now_float(self.now_fn))

    def in_cooldown(self, provider: str) -> bool:
        record = self.providers.get(provider)
        if record is None or record.state != "cooldown" or record.cooldown_until is None:
            return False
        return record.cooldown_until > _now_float(self.now_fn)

    def mark_provider_ok(self, provider: str) -> None:
        record = self.provider(provider)
        assert record is not None
        record.state = "ok"
        record.cooldown_until = None
        record.failures = 0
        record.last_category = None
        self._persist()

    def mark_provider_failure(
        self,
        provider: str,
        category: Optional[str],
        *,
        cooldown_s: float = DEFAULT_PROVIDER_COOLDOWN_S,
        max_cooldown_s: float = DEFAULT_PROVIDER_MAX_COOLDOWN_S,
        retry_after: Optional[float] = None,
    ) -> float:
        """Зафиксировать отказ; вернуть ``cooldown_until`` (удвоение до потолка)."""
        record = self.provider(provider)
        assert record is not None
        now = _now_float(self.now_fn)
        record.failures += 1
        record.last_category = category
        if retry_after is not None:
            try:
                delay = max(0.0, float(retry_after))
            except (TypeError, ValueError):
                delay = float(cooldown_s)
        else:
            try:
                base = max(0.0, float(cooldown_s))
            except (TypeError, ValueError):
                base = DEFAULT_PROVIDER_COOLDOWN_S
            delay = base * (2 ** min(record.failures - 1, 20))
        try:
            cap = max(0.0, float(max_cooldown_s))
        except (TypeError, ValueError):
            cap = DEFAULT_PROVIDER_MAX_COOLDOWN_S
        delay = min(delay, cap)
        record.state = "cooldown"
        record.cooldown_until = now + delay
        self._persist()
        return record.cooldown_until

    # --- ключи ------------------------------------------------------------

    def _key_entry(self, provider: str, key_id: str) -> dict[str, Any]:
        record = self.provider(provider)
        assert record is not None
        entry = record.keys.get(key_id)
        if entry is None:
            entry = _empty_entry()
            record.keys[key_id] = entry
        return entry

    def mark_key_rate_limited(
        self,
        provider: str,
        key_id: str,
        *,
        retry_after: Optional[float] = None,
        cooldown_s: float = DEFAULT_KEY_COOLDOWN_S,
        cap_s: Optional[float] = None,
    ) -> float:
        entry = self._key_entry(provider, key_id)
        now = _now_float(self.now_fn)
        entry["failures"] = int(entry.get("failures", 0)) + 1
        entry["last_category"] = "rate_limit"
        if retry_after is not None:
            try:
                delay = max(0.0, float(retry_after))
            except (TypeError, ValueError):
                delay = float(cooldown_s)
        else:
            delay = float(cooldown_s) * (2 ** min(int(entry["failures"]) - 1, 10))
        if cap_s is not None:
            try:
                delay = min(delay, max(0.0, float(cap_s)))
            except (TypeError, ValueError):
                pass
        entry["state"] = "cooldown"
        entry["cooldown_until"] = now + delay
        self._persist()
        return entry["cooldown_until"]

    def mark_key_auth_failed(self, provider: str, key_id: str) -> None:
        entry = self._key_entry(provider, key_id)
        entry["failures"] = int(entry.get("failures", 0)) + 1
        entry["last_category"] = "auth"
        entry["state"] = "disabled"
        entry["cooldown_until"] = None
        self._persist()

    def mark_key_ok(self, provider: str, key_id: str) -> None:
        entry = self._key_entry(provider, key_id)
        entry["state"] = "ok"
        entry["cooldown_until"] = None
        entry["failures"] = 0
        entry["last_category"] = None
        self._persist()

    # --- псевдонимы -------------------------------------------------------

    record_success = mark_provider_ok
    mark_success = mark_provider_ok
    record_failure = mark_provider_failure
    mark_failure = mark_provider_failure


__all__ = [
    "DEFAULT_KEY_COOLDOWN_S",
    "DEFAULT_PROVIDER_COOLDOWN_S",
    "DEFAULT_PROVIDER_MAX_COOLDOWN_S",
    "HEALTH_STATES",
    "HEALTH_VERSION",
    "HealthState",
    "ProviderHealth",
]
