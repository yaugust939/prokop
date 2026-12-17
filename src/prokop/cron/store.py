"""Файловый магазин заданий планировщика.

Плоский JSON-файл в домашнем каталоге профиля. Запись атомарная
(временный файл + переименование); критические секции защищены
межпроцессной файловой блокировкой с таймаутом ожидания.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional

from prokop.cron.model import Job

JOBS_FILENAME = "jobs.json"
LOCK_FILENAME = "jobs.lock"
BACKUP_FILENAME = "jobs.json.bak"

#: Таймаут ожидания блокировки, секунд.
LOCK_TIMEOUT_SECONDS = 10.0


class LockError(RuntimeError):
    """Не удалось взять файловую блокировку за отведённое время.

    Тело под блокировкой при этом НЕ выполняется: иначе запись пошла бы
    без сериализации и данные потерялись бы.
    """


class JobStoreError(RuntimeError):
    """Не удалось прочитать или сохранить ``jobs.json``.

    Поднимается при повреждённом/недоступном файле. Сообщение содержит
    только класс ошибки (без содержимого файла и полезного груза заданий).
    Вызывающий НЕ должен сохранять поверх такого файла: иначе старые
    задания были бы молча потеряны.
    """


class JobStore:
    """Магазин заданий в каталоге планировщика профиля."""

    def __init__(self, home: Path) -> None:
        self.dir = Path(home) / "cron"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / JOBS_FILENAME
        self.backup_path = self.dir / BACKUP_FILENAME
        self.lock_path = self.dir / LOCK_FILENAME

    # --- блокировка -----------------------------------------------------

    @contextmanager
    def locked(self, timeout: float = LOCK_TIMEOUT_SECONDS) -> Iterator[None]:
        """Межпроцессная блокировка с таймаутом ожидания.

        Если блокировку не удалось взять за ``timeout`` — ``LockError``:
        тело под блокировкой не выполняется (иначе запись потеряется).
        """
        lock = _FileLock(self.lock_path, timeout=timeout)
        if not lock.acquire():
            raise LockError(
                f"ACQUIRE_FAILED: блокировка {self.lock_path.name} не взята за {timeout:g} с"
            )
        try:
            yield
        finally:
            lock.release()

    # --- чтение/запись ----------------------------------------------------

    def load(self) -> list[Job]:
        """Загрузить все задания.

        Отсутствие файла — это пустой список. Повреждённый или недоступный
        файл — ``JobStoreError``: поднимать пустой список было бы опасно,
        потому что следующий ``save`` затёр бы задания.
        """
        try:
            exists = self.path.exists()
        except OSError as exc:
            raise JobStoreError(
                f"Не удалось проверить {JOBS_FILENAME}: {exc.__class__.__name__}"
            ) from exc
        if not exists:
            return []
        try:
            raw = self.path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, ValueError, UnicodeError) as exc:
            raise JobStoreError(
                f"Не удалось прочитать {JOBS_FILENAME}: {exc.__class__.__name__}"
            ) from exc
        if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
            raise JobStoreError(
                f"Повреждён формат {JOBS_FILENAME}: ожидается объект с массивом jobs"
            )
        try:
            return [Job.from_dict(item) for item in data["jobs"]]
        except (TypeError, ValueError, KeyError, AttributeError) as exc:
            raise JobStoreError(
                f"Повреждён формат {JOBS_FILENAME}: {exc.__class__.__name__}"
            ) from exc

    def _backup_current(self) -> None:
        """Атомарно сохранить копию предыдущего валидного ``jobs.json``."""
        try:
            if not self.path.exists():
                return
            content = self.path.read_bytes()
        except OSError as exc:
            raise JobStoreError(
                f"Не удалось прочитать {JOBS_FILENAME} для резервной копии: "
                f"{exc.__class__.__name__}"
            ) from exc
        fd, tmp_name = tempfile.mkstemp(dir=str(self.dir), suffix=".bak.tmp")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(content)
            os.replace(tmp_name, self.backup_path)
        except OSError as exc:
            raise JobStoreError(
                f"Не удалось сохранить резервную копию {BACKUP_FILENAME}: "
                f"{exc.__class__.__name__}"
            ) from exc
        finally:
            if os.path.exists(tmp_name):
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass

    def save(self, jobs: list[Job]) -> None:
        """Атомарно сохранить все задания.

        Перед заменой ``jobs.json`` предыдущий валидный файл копируется в
        ``jobs.json.bak``. При ошибке записи ``jobs.json`` не подменяется.
        """
        payload = {"jobs": [job.to_dict() for job in jobs]}
        fd, tmp_name = tempfile.mkstemp(dir=str(self.dir), suffix=".tmp")
        try:
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, ensure_ascii=False, indent=2)
            except OSError as exc:
                raise JobStoreError(
                    f"Не удалось записать {JOBS_FILENAME}: {exc.__class__.__name__}"
                ) from exc
            self._backup_current()
            try:
                os.replace(tmp_name, self.path)
            except OSError as exc:
                raise JobStoreError(
                    f"Не удалось заменить {JOBS_FILENAME}: {exc.__class__.__name__}"
                ) from exc
        finally:
            if os.path.exists(tmp_name):
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass

    # --- операции -----------------------------------------------------------

    def get(self, job_id: str) -> Optional[Job]:
        for job in self.load():
            if job.id == job_id:
                return job
        return None

    def upsert(self, job: Job) -> None:
        """Добавить или обновить задание (под блокировкой)."""
        with self.locked():
            jobs = self.load()
            for i, existing in enumerate(jobs):
                if existing.id == job.id:
                    jobs[i] = job
                    break
            else:
                jobs.append(job)
            self.save(jobs)

    def remove(self, job_id: str) -> bool:
        """Удалить задание; возвращает, было ли оно."""
        with self.locked():
            jobs = self.load()
            remaining = [j for j in jobs if j.id != job_id]
            if len(remaining) == len(jobs):
                return False
            self.save(remaining)
            return True


class _FileLock:
    """Межпроцессная файловая блокировка (lock-файл рядом с данными).

    ``acquire`` ждёт до ``timeout`` и возвращает ``False`` **только** по
    исчерпании дедлайна: исчезнувший маркер (``FileNotFoundError``) и занятый
    файл — повод повторить попытку, а не сдаться. Иначе вызывающий выполнил
    бы тело без блокировки и записи потерялись бы.
    """

    #: Пауза между попытками взять блокировку, секунды.
    POLL_SECONDS = 0.02

    def __init__(self, path: Path, timeout: float = LOCK_TIMEOUT_SECONDS) -> None:
        self.path = path
        self.timeout = timeout
        self._fd: Optional[int] = None

    def acquire(self) -> bool:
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
                try:
                    stale = time.time() - self.path.stat().st_mtime > self.timeout
                except FileNotFoundError:
                    # Маркер сняли между попытками — сразу пробуем снова.
                    continue
                except OSError:
                    stale = False
                if stale:
                    try:
                        self.path.unlink()
                    except FileNotFoundError:
                        continue
                    except OSError:
                        # Файл держат (PermissionError) — повторим после паузы.
                        pass
                    else:
                        continue
            except OSError:
                # Файл занят/недоступен на миг — ждём до дедлайна.
                pass
            if time.monotonic() >= deadline:
                return False
            time.sleep(self.POLL_SECONDS)

    def release(self) -> None:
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
