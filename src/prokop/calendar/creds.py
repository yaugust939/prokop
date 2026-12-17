"""Креды Яндекс.Календаря: ``yandex_calendar.json`` и обновление токена.

Файл::

    {
      "refresh_token": "...",
      "client_id": "...",
      "client_secret": "...",
      "access_token": "...",
      "expires_at": 1766000000,
      "home": "/calends/.../",
      "redirect_uri": "..."
    }

Обязательные ключи: ``refresh_token``, ``client_id``, ``client_secret``
(непустые строки), ``access_token`` (строка, может быть пустой),
``expires_at`` (целое, unix-секунды, допустим 0). Прочие ключи (включая
``home`` и ``redirect_uri``) сохраняются при перезаписи файла. Файл
читается в ``utf-8-sig``; запись атомарная (``mkstemp`` в каталоге +
``os.replace``) под :class:`prokop.lockfile.FileLock` на ``<creds>.lock``.
Токены не логируются и не попадают в тексты ошибок.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Optional

from prokop.calendar.config import (
    CalendarConfig,
    CalendarError,
    CalendarRuntimeError,
    CalendarUsageError,
)
from prokop.lockfile import FileLock
from prokop.security.redact import make_scrubber

#: Обязательные строковые ключи файла.
REQUIRED_STR_KEYS = ("refresh_token", "client_id", "client_secret")
#: Запас времени, при котором access_token считается ещё действующим, сек.
TOKEN_EXPIRY_SKEW_SECONDS = 120


def _is_nonempty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


_SENTINEL = object()


class CredentialsStore:
    """Хранилище кредов Яндекс.Календаря с атомарной записью."""

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        now_fn: Callable[[], float] = time.time,
        lock_factory: Callable[..., Any] = FileLock,
    ) -> None:
        self.path = Path(path)
        self.now_fn = now_fn
        self.lock_factory = lock_factory
        self._data: Optional[dict[str, Any]] = None

    # ── чтение и валидация ────────────────────────────────────────

    def validate(self, data: Any = _SENTINEL) -> dict[str, Any]:
        """Проверить форму кредов; вернуть словарь без изменений.

        Без аргумента — проверить уже загруженные данные (или загрузить).
        Текст ошибки не содержит значений секретов.
        """
        if data is _SENTINEL:
            if self._data is None:
                return self.load()
            data = self._data
        if not isinstance(data, dict):
            raise CalendarUsageError(
                "yandex_calendar.json: ожидается объект JSON"
            )
        for key in REQUIRED_STR_KEYS:
            if not _is_nonempty_str(data.get(key)):
                raise CalendarUsageError(
                    f"yandex_calendar.json: {key}: ожидается непустая строка"
                )
        if "access_token" not in data or not isinstance(data.get("access_token"), str):
            raise CalendarUsageError(
                "yandex_calendar.json: access_token: ожидается строка"
            )
        expires_at = data.get("expires_at")
        if isinstance(expires_at, bool) or not isinstance(expires_at, int):
            raise CalendarUsageError(
                "yandex_calendar.json: expires_at: ожидается целое число"
            )
        if expires_at < 0:
            raise CalendarUsageError(
                "yandex_calendar.json: expires_at: отрицательное значение"
            )
        home = data.get("home")
        if home is not None and not isinstance(home, str):
            raise CalendarUsageError(
                "yandex_calendar.json: home: ожидается строка"
            )
        return data

    def load(self) -> dict[str, Any]:
        """Прочитать и строго проверить ``yandex_calendar.json``."""
        try:
            text = self.path.read_text(encoding="utf-8-sig")
        except FileNotFoundError:
            raise CalendarUsageError("yandex_calendar.json: файл не найден") from None
        except OSError:
            raise CalendarUsageError(
                "yandex_calendar.json: не удалось прочитать файл"
            ) from None
        try:
            raw = json.loads(text)
        except (ValueError, TypeError):
            raise CalendarUsageError(
                "yandex_calendar.json: не удалось разобрать JSON"
            ) from None
        data = self.validate(raw)
        self._data = data
        return data

    # ── атомарная запись ──────────────────────────────────────────

    def _lock_path(self) -> Path:
        return Path(str(self.path) + ".lock")

    def _write_atomic(self, merge: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
        """Под блокировкой перечитать файл, применить ``merge`` и записать."""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            raise CalendarRuntimeError(
                "yandex_calendar.json: не удалось создать каталог"
            ) from None
        try:
            lock = self.lock_factory(self._lock_path())
        except Exception as exc:  # noqa: BLE001
            raise CalendarRuntimeError(
                f"yandex_calendar.json: не удалось создать блокировку ({type(exc).__name__})"
            ) from None
        try:
            with lock:
                current = self._read_current()
                merge(current)
                self.validate(current)
                tmp_path: Optional[str] = None
                try:
                    fd, tmp_path = tempfile.mkstemp(
                        prefix=self.path.name + ".",
                        suffix=".tmp",
                        dir=str(self.path.parent),
                    )
                    try:
                        with os.fdopen(fd, "w", encoding="utf-8") as handle:
                            json.dump(current, handle, ensure_ascii=False, indent=2)
                            handle.write("\n")
                        try:
                            os.chmod(tmp_path, 0o600)
                        except OSError:
                            pass
                        os.replace(tmp_path, self.path)
                        tmp_path = None
                    finally:
                        if tmp_path is not None:
                            try:
                                os.unlink(tmp_path)
                            except OSError:
                                pass
                except OSError:
                    raise CalendarRuntimeError(
                        "yandex_calendar.json: не удалось сохранить файл"
                    ) from None
                try:
                    os.chmod(self.path, 0o600)
                except OSError:
                    pass
                self._data = current
                return current
        except CalendarError:
            raise
        except Exception as exc:  # noqa: BLE001 — LockError и пр.
            raise CalendarRuntimeError(
                f"yandex_calendar.json: не удалось записать под блокировкой ({type(exc).__name__})"
            ) from None

    def _read_current(self) -> dict[str, Any]:
        """Перечитать файл внутри блокировки (или взять загруженный снимок)."""
        try:
            text = self.path.read_text(encoding="utf-8-sig")
        except OSError:
            if self._data is not None:
                return dict(self._data)
            return dict(self.load())
        try:
            raw = json.loads(text)
        except (ValueError, TypeError):
            if self._data is not None:
                return dict(self._data)
            return dict(self.load())
        if not isinstance(raw, dict):
            if self._data is not None:
                return dict(self._data)
            return dict(self.load())
        return raw

    # ── токен ─────────────────────────────────────────────────────

    def token(
        self,
        force: bool = False,
        *,
        http_client: Any,
        config: CalendarConfig,
    ) -> str:
        """Вернуть действующий access_token, при необходимости обновить.

        Если токен непуст и ``expires_at > now + 120`` — возвращается без
        HTTP-запроса. Иначе выполняется POST на ``config.token_url`` формой
        ``grant_type=refresh_token``. Ошибки не содержат тела ответа и
        значений токенов.
        """
        data = self.load()
        now = float(self.now_fn())
        access_token = data.get("access_token") or ""
        expires_at = int(data.get("expires_at") or 0)
        if not force and access_token and expires_at > now + TOKEN_EXPIRY_SKEW_SECONDS:
            return access_token

        form = {
            "grant_type": "refresh_token",
            "refresh_token": data["refresh_token"],
            "client_id": data["client_id"],
            "client_secret": data["client_secret"],
        }
        try:
            response = http_client.post(
                config.token_url,
                data=form,
                timeout=config.timeout_s,
            )
        except Exception as exc:  # noqa: BLE001 — сеть/таймаут
            raise CalendarRuntimeError(
                f"Yandex OAuth refresh: HTTP ошибка сети ({type(exc).__name__})"
            ) from None
        status = int(getattr(response, "status_code", 0))
        if status in (400, 401):
            raise CalendarUsageError(
                "Yandex OAuth: refresh_token отклонён, нужна повторная авторизация"
            )
        if status != 200:
            raise CalendarRuntimeError(f"Yandex OAuth refresh: HTTP {status}")
        try:
            payload = response.json()
        except Exception:  # noqa: BLE001
            raise CalendarRuntimeError(
                "Yandex OAuth refresh: некорректный ответ сервера"
            ) from None
        if not isinstance(payload, dict):
            raise CalendarRuntimeError(
                "Yandex OAuth refresh: некорректный ответ сервера"
            )
        new_access = payload.get("access_token")
        if not _is_nonempty_str(new_access):
            raise CalendarRuntimeError(
                "Yandex OAuth refresh: в ответе нет access_token"
            )
        expires_in = payload.get("expires_in", 3600)
        if isinstance(expires_in, bool) or not isinstance(expires_in, (int, float)):
            raise CalendarRuntimeError(
                "Yandex OAuth refresh: некорректный expires_in"
            )
        new_refresh = payload.get("refresh_token")
        if not _is_nonempty_str(new_refresh):
            new_refresh = data["refresh_token"]

        def merge(target: dict[str, Any]) -> None:
            target["access_token"] = str(new_access)
            target["refresh_token"] = str(new_refresh)
            target["expires_at"] = int(now + float(expires_in))

        saved = self._write_atomic(merge)
        return str(saved["access_token"])

    def update_home(self, home: str) -> dict[str, Any]:
        """Атомарно сохранить ``home`` (прочие ключи сохраняются)."""
        if not _is_nonempty_str(home):
            raise CalendarUsageError("yandex_calendar.json: home: ожидается непустая строка")
        home_text = home.strip()

        def merge(target: dict[str, Any]) -> None:
            target["home"] = home_text

        return self._write_atomic(merge)

    def scrubber(self) -> Callable[[Any], str]:
        """Функция редакции: скрывает access_token, refresh_token, client_secret."""
        data = self.load()
        secrets = [
            data.get("access_token") or "",
            data.get("refresh_token") or "",
            data.get("client_secret") or "",
        ]
        return make_scrubber([s for s in secrets if isinstance(s, str) and s])


__all__ = [
    "REQUIRED_STR_KEYS",
    "TOKEN_EXPIRY_SKEW_SECONDS",
    "CredentialsStore",
]
