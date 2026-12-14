"""Межпроцессная файловая блокировка (lock-файл рядом с данными).

Публичный порт блокировки планировщика (``prokop.cron.store._FileLock``):
поведение то же, но модуль не тянет за собой ``cron`` и годится любому
владельцу файла состояния — гейтвею, оркестратору, отчётам.

Две ветки:

- POSIX — ``flock`` на дескрипторе; lock-файл после освобождения **не
  удаляется** (иначе ожидающий процесс возьмёт блокировку на удалённом inode
  и записи пойдут одновременно);
- Windows — атомарное создание маркера (``O_CREAT | O_EXCL``) с устареванием
  по ``mtime``. Механизм опирается на свойство NTFS: открытый файл нельзя
  удалить, пока его держат, поэтому попытка снять маркер живого держателя
  падает с ``OSError`` и блокировка не вытесняется. Кроме того, порог
  устаревания (:data:`DEFAULT_STALE_SECONDS`) отделён от таймаута ожидания:
  иначе ожидающий объявлял бы живую блокировку устаревшей ровно к своему
  дедлайну и забирал её у работающего процесса.

``acquire`` ждёт до ``timeout`` и возвращает ``False`` **только** по исчерпании
дедлайна: исчезнувший маркер — повод повторить попытку, а не сдаться без
блокировки. Контекстный менеджер вместо ``False`` поднимает :class:`LockError`:
тело под блокировкой при этом НЕ выполняется.
"""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Optional

#: Таймаут ожидания блокировки по умолчанию, секунд.
LOCK_TIMEOUT_SECONDS = 10.0

#: Порог устаревания маркера по умолчанию (Windows), секунд.
#:
#: Отделён от таймаута ожидания намеренно: иначе ожидающий процесс «устаревал»
#: бы живую блокировку ровно к своему дедлайну и забирал её у работающего
#: держателя. Порог обязан быть больше самой длинной критической секции
#: (запись состояния — миллисекунды), но меньше времени реакции дежурного.
DEFAULT_STALE_SECONDS = 60.0

#: Пауза между попытками взять блокировку, секунды.
POLL_SECONDS = 0.02


class LockError(RuntimeError):
    """Не удалось взять файловую блокировку за отведённое время.

    Тело под блокировкой при этом НЕ выполняется: иначе запись пошла бы без
    сериализации и данные потеряли бы.
    """


class FileLock:
    """Файловая блокировка с ожиданием и устареванием маркера.

    ``acquire()`` возвращает ``True``/``False``; ``locked()`` и ``with``
    вместо ``False`` поднимают :class:`LockError`. На Windows маркер старше
    ``stale_seconds`` (по умолчанию :data:`DEFAULT_STALE_SECONDS`) снимается
    как хвост упавшего процесса.
    """

    POLL_SECONDS = POLL_SECONDS

    def __init__(
        self,
        path: Path | str,
        timeout: float = LOCK_TIMEOUT_SECONDS,
        *,
        stale_seconds: Optional[float] = None,
    ) -> None:
        self.path = Path(path)
        self.timeout = timeout
        self.stale_seconds = (
            DEFAULT_STALE_SECONDS if stale_seconds is None else stale_seconds
        )
        self._fd: Optional[int] = None

    # --- получение/освобождение ---------------------------------------------

    @property
    def held(self) -> bool:
        """Держит ли этот объект блокировку."""
        return self._fd is not None

    def acquire(self) -> bool:
        """Взять блокировку; ``False`` — дедлайн истёк."""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            # Каталог создать не удалось — дальше решает попытка открытия.
            pass
        try:
            import fcntl  # POSIX
        except ImportError:
            return self._acquire_windows()
        return self._acquire_posix(fcntl)

    def _acquire_posix(self, fcntl_module: Any) -> bool:
        """POSIX: ``flock`` на дескрипторе; неудачный flock закрывает fd."""
        deadline = time.monotonic() + self.timeout
        while True:
            fd: Optional[int] = None
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_RDWR)
                fcntl_module.flock(fd, fcntl_module.LOCK_EX | fcntl_module.LOCK_NB)
                self._fd = fd
                return True
            except OSError:
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                if time.monotonic() >= deadline:
                    return False
                time.sleep(self.POLL_SECONDS)

    def _acquire_windows(self) -> bool:
        """Windows: атомарное создание маркера (``O_CREAT | O_EXCL``)."""
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_RDWR)
                self._fd = fd
                return True
            except FileExistsError:
                # Маркер есть: либо живой держатель, либо хвост упавшего процесса.
                if self._take_over_stale():
                    continue
            except FileNotFoundError:
                # Маркер сняли между попытками — повторим после короткой паузы.
                pass
            except OSError:
                # Файл занят/недоступен на миг — ждём до дедлайна.
                pass
            if time.monotonic() >= deadline:
                return False
            time.sleep(self.POLL_SECONDS)

    def _take_over_stale(self) -> bool:
        """Снять маркер, если он старше порога устаревания."""
        try:
            age = time.time() - self.path.stat().st_mtime
        except FileNotFoundError:
            return True  # маркер исчез — повторяем попытку
        except OSError:
            return False
        if age <= self.stale_seconds:
            return False
        try:
            self.path.unlink()
        except FileNotFoundError:
            return True
        except OSError:
            # Файл держат (PermissionError) — повторим после паузы.
            return False
        return True

    def release(self) -> None:
        """Освободить блокировку; повторный вызов безопасен."""
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
        if os.name != "nt":
            # На POSIX блокировка снимается закрытием fd. Удалять lock-файл
            # нельзя: ожидающий процесс может держать fd на уже удалённом
            # inode, взять «блокировку» на нём и писать одновременно с нами.
            return
        try:
            self.path.unlink()
        except OSError:
            pass

    # --- контекстные формы --------------------------------------------------

    def __enter__(self) -> FileLock:
        if not self.acquire():
            raise LockError(
                f"ACQUIRE_FAILED: блокировка {self.path.name} не взята за {self.timeout:g} с"
            )
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.release()

    @contextmanager
    def locked(self) -> Iterator[FileLock]:
        """Контекст под блокировкой; без блокировки — :class:`LockError`."""
        if not self.acquire():
            raise LockError(
                f"ACQUIRE_FAILED: блокировка {self.path.name} не взята за {self.timeout:g} с"
            )
        try:
            yield self
        finally:
            self.release()
