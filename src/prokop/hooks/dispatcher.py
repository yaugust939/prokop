"""Диспетчер hooks: регистрация наблюдателей и асинхронная доставка.

Наблюдатели регистрируются только кодом (``HookRegistry``); команды/плагины
из конфигурации не загружаются и не исполняются. ``emit(event)`` неблокирующий:
событие кладётся в ограниченную очередь (``HooksConfig.queue_size``), а
доставка идёт фоновым потоком-исполнителем на каждый hook. Для каждого вызова
hook действует таймаут ``timeout_s``; исключение или таймаут одного hook не
влияет на другие hooks и на ход — сообщается через ``on_hook_error`` (и
хранится в ``dispatcher.errors``) с ``error`` = ``timeout``, ``queue_full``,
``drain_timeout`` или текстом исключения.

События одного hook доставляются в порядке возникновения (один FIFO-поток на
hook). Без зарегистрированных наблюдателей фоновые потоки не создаются.
``drain(timeout)`` ждёт обработки очереди не дольше таймаута (по умолчанию
``HooksConfig.drain_timeout_s``); при истечении фиксирует ``drain_timeout``.
"""

from __future__ import annotations

import asyncio
import collections.abc
import inspect
import queue
import threading
import time
from typing import Any, Callable, Iterable, Optional

from prokop.hooks.config import HooksConfig
from prokop.hooks.events import EVENT_NAMES, event_type_of
from prokop.logging_setup import get_logger

log = get_logger("hooks.dispatcher")


class _ImmediateCoroutine(collections.abc.Coroutine):
    """Уже выполненный результат, который можно и ждать, и использовать сразу."""

    def __init__(self, value: Any = None) -> None:
        self._value = value
        self._done = False

    def __bool__(self) -> bool:
        return bool(self._value)

    def __await__(self):
        if False:  # pragma: no cover — генератор для протокола await
            yield None
        return self._value

    def send(self, value: Any):
        if not self._done:
            self._done = True
        raise StopIteration(self._value)

    def throw(self, typ: Any, val: Any = None, tb: Any = None):
        if val is None:
            val = typ() if isinstance(typ, type) else typ
        raise val

    def close(self) -> None:
        self._done = True


class HookError(dict):
    """Запись об ошибке hook: словарь с доступом по атрибутам."""

    def __init__(
        self,
        hook: Optional[str] = None,
        event: Optional[str] = None,
        error: Optional[str] = None,
    ) -> None:
        super().__init__(hook=hook, event=event, error=error)

    @property
    def hook(self) -> Optional[str]:
        return self.get("hook")

    @property
    def event(self) -> Optional[str]:
        return self.get("event")

    @property
    def error(self) -> Optional[str]:
        return self.get("error")

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


class _HookTimeout(Exception):
    """Внутренний сигнал таймаута hook."""


class _Envelope:
    """Событие в доставке: сколько наблюдателей ещё не обработали его."""

    __slots__ = ("event_name", "event", "remaining")

    def __init__(self, event_name: str, event: Any, remaining: int) -> None:
        self.event_name = event_name
        self.event = event
        self.remaining = remaining


class _HookWorker:
    """Один FIFO-поток на hook: сохраняет порядок событий одного наблюдателя."""

    def __init__(self, hook: Callable[..., Any]) -> None:
        self.hook = hook
        self.queue: queue.Queue[Any] = queue.Queue()
        self.thread: Optional[threading.Thread] = None

    def ensure_started(self, target: Callable[[_HookWorker], None]) -> None:
        if self.thread is not None and self.thread.is_alive():
            return
        self.thread = threading.Thread(
            target=target,
            args=(self,),
            name=f"prokop-hook-{getattr(self.hook, '__name__', 'observer')}",
            daemon=True,
        )
        self.thread.start()

    @property
    def alive(self) -> bool:
        return self.thread is not None and self.thread.is_alive()


class HookRegistry:
    """Реестр наблюдателей по именам событий (регистрация только кодом)."""

    def __init__(self) -> None:
        self._hooks: dict[str, list[Callable[..., Any]]] = {
            name: [] for name in EVENT_NAMES
        }
        self._lock = threading.RLock()

    @staticmethod
    def _name(event: Any) -> str:
        name = event_type_of(event)
        if not name:
            raise ValueError(f"неизвестное событие hook: {event!r}")
        return name

    def register(
        self, event: Any, hook: Optional[Callable[..., Any]] = None
    ) -> Callable[..., Any]:
        """Зарегистрировать наблюдателя; без ``hook`` вернуть декоратор."""
        if hook is None:
            def _decorator(func: Callable[..., Any]) -> Callable[..., Any]:
                self.register(event, func)
                return func

            return _decorator  # type: ignore[return-value]
        if not callable(hook):
            raise TypeError("hook должен быть вызываемым объектом")
        name = self._name(event)
        with self._lock:
            bucket = self._hooks.setdefault(name, [])
            if hook not in bucket:
                bucket.append(hook)
        return hook

    # Псевдонимы регистрации.
    add = register
    on = register
    subscribe = register

    def unregister(self, event: Any, hook: Callable[..., Any]) -> None:
        name = self._name(event)
        with self._lock:
            bucket = self._hooks.get(name, [])
            if hook in bucket:
                bucket.remove(hook)

    def hooks_for(self, event: Any) -> tuple[Callable[..., Any], ...]:
        name = event_type_of(event) if not isinstance(event, str) else event
        if not name:
            return ()
        with self._lock:
            return tuple(self._hooks.get(name, ()))

    def has_hooks(self, event: Any = None) -> bool:
        with self._lock:
            if event is not None:
                name = event_type_of(event) if not isinstance(event, str) else event
                return bool(self._hooks.get(name or "", ()))
            return any(bool(bucket) for bucket in self._hooks.values())

    def clear(self) -> None:
        with self._lock:
            for bucket in self._hooks.values():
                bucket.clear()

    def __len__(self) -> int:
        with self._lock:
            return sum(len(bucket) for bucket in self._hooks.values())


def _hook_name(hook: Callable[..., Any]) -> str:
    module = getattr(hook, "__module__", None)
    qualname = getattr(hook, "__qualname__", None) or getattr(hook, "__name__", None)
    if qualname:
        return f"{module}.{qualname}" if module else str(qualname)
    return repr(hook)


def _is_async_callable(hook: Callable[..., Any]) -> bool:
    if inspect.iscoroutinefunction(hook):
        return True
    call = getattr(hook, "__call__", None)
    return bool(call is not None and inspect.iscoroutinefunction(call))


class HookDispatcher:
    """Ограниченная очередь и фоновая доставка событий жизненного цикла."""

    def __init__(
        self,
        config: Optional[HooksConfig] = None,
        registry: Optional[HookRegistry] = None,
        *,
        on_hook_error: Optional[Callable[..., Any]] = None,
        queue_size: Optional[int] = None,
        timeout_s: Optional[float] = None,
        drain_timeout_s: Optional[float] = None,
    ) -> None:
        self.config = config or HooksConfig()
        self.registry = registry or HookRegistry()
        self._queue_size = max(
            1, int(queue_size if queue_size is not None else self.config.queue_size)
        )
        self._timeout_s = float(
            timeout_s if timeout_s is not None else self.config.timeout_s
        )
        self._drain_timeout_s = float(
            drain_timeout_s
            if drain_timeout_s is not None
            else self.config.drain_timeout_s
        )
        self.on_hook_error = on_hook_error
        self.errors: list[HookError] = []
        self._condition = threading.Condition(threading.RLock())
        self._pending = 0          # число доставок в очереди/работе (для drain)
        self._queued_events = 0    # число принятых событий (для queue_size)
        self._workers: dict[int, _HookWorker] = {}
        self._closed = False

    # --- регистрация ------------------------------------------------------

    def register(
        self, event: Any, hook: Optional[Callable[..., Any]] = None
    ) -> Callable[..., Any]:
        return self.registry.register(event, hook)

    on = register

    def unregister(self, event: Any, hook: Callable[..., Any]) -> None:
        self.registry.unregister(event, hook)

    @property
    def pending(self) -> int:
        with self._condition:
            return self._pending

    @property
    def worker_count(self) -> int:
        with self._condition:
            return sum(1 for worker in self._workers.values() if worker.alive)

    @property
    def active_tasks(self) -> int:
        """Число фоновых исполнителей (без наблюдателей — 0)."""
        return self.worker_count

    @property
    def closed(self) -> bool:
        return self._closed

    # --- очередь и доставка ----------------------------------------------

    def emit(self, event: Any) -> _ImmediateCoroutine:
        """Неблокирующе поставить событие в ограниченную очередь."""
        name = event_type_of(event)
        if name is None:
            log.warning("hooks: событие без имени проигнорировано")
            return _ImmediateCoroutine(None)
        hooks = self.registry.hooks_for(name)
        if not hooks or self._closed:
            return _ImmediateCoroutine(None)

        overflow = False
        with self._condition:
            if self._queued_events >= self._queue_size:
                overflow = True
            else:
                envelope = _Envelope(name, event, remaining=len(hooks))
                self._queued_events += 1
                self._pending += len(hooks)
                for hook in hooks:
                    key = id(hook)
                    worker = self._workers.get(key)
                    if worker is None:
                        worker = _HookWorker(hook)
                        self._workers[key] = worker
                    worker.ensure_started(self._worker_loop)
                    worker.queue.put(envelope)
        if overflow:
            self._report_error(None, name, "queue_full")
        return _ImmediateCoroutine(None)

    def _worker_loop(self, worker: _HookWorker) -> None:
        while True:
            item = worker.queue.get()
            if item is None:
                try:
                    worker.queue.task_done()
                except ValueError:
                    pass
                return
            envelope: _Envelope = item
            event_name = envelope.event_name
            event = envelope.event
            try:
                self._invoke_hook(worker.hook, event)
            except _HookTimeout:
                self._report_error(_hook_name(worker.hook), event_name, "timeout")
            except Exception as exc:  # noqa: BLE001 — изоляция ошибок hook
                self._report_error(
                    _hook_name(worker.hook),
                    event_name,
                    str(exc) or type(exc).__name__,
                )
            finally:
                try:
                    worker.queue.task_done()
                except ValueError:
                    pass
                with self._condition:
                    self._pending = max(0, self._pending - 1)
                    envelope.remaining -= 1
                    if envelope.remaining <= 0:
                        self._queued_events = max(0, self._queued_events - 1)
                    self._condition.notify_all()

    def _invoke_hook(self, hook: Callable[..., Any], event: Any) -> None:
        timeout = max(0.0, self._timeout_s)
        if _is_async_callable(hook):
            async def _run_async():
                return await asyncio.wait_for(hook(event), timeout=timeout)

            try:
                asyncio.run(_run_async())
            except (asyncio.TimeoutError, TimeoutError) as exc:
                raise _HookTimeout() from exc
            return

        # Синхронный hook исполняется в отдельном daemon-потоке, чтобы таймаут
        # можно было зафиксировать, не блокируя остальные hooks и ход.
        box: dict[str, Any] = {}
        done = threading.Event()

        def _target() -> None:
            try:
                box["result"] = hook(event)
            except BaseException as exc:  # noqa: BLE001 — вернём вызывающему
                box["error"] = exc
            finally:
                done.set()

        thread = threading.Thread(
            target=_target,
            name="prokop-hook-call",
            daemon=True,
        )
        thread.start()
        if not done.wait(timeout):
            raise _HookTimeout()
        if "error" in box:
            raise box["error"]
        result = box.get("result")
        if inspect.isawaitable(result):
            async def _run_awaitable():
                return await asyncio.wait_for(result, timeout=timeout)

            try:
                asyncio.run(_run_awaitable())
            except (asyncio.TimeoutError, TimeoutError) as exc:
                raise _HookTimeout() from exc

    # --- ошибки hooks -----------------------------------------------------

    def _report_error(
        self, hook: Optional[str], event: Optional[str], error: str
    ) -> None:
        record = HookError(hook=hook, event=event, error=str(error))
        self.errors.append(record)
        callback = self.on_hook_error
        if callback is None:
            return
        try:
            result = self._call_error_callback(callback, record)
            if inspect.isawaitable(result):
                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    asyncio.run(result)
                else:  # pragma: no cover — в рабочем потоке петли обычно нет
                    loop.create_task(result)
        except Exception as exc:  # noqa: BLE001 — приёмник не должен ронять ход
            log.warning("hooks: приёмник on_hook_error упал: %s", exc)

    @staticmethod
    def _call_error_callback(callback: Callable[..., Any], record: HookError) -> Any:
        try:
            signature = inspect.signature(callback)
        except (TypeError, ValueError):
            return callback(record)
        params = list(signature.parameters.values())
        names = {param.name for param in params}
        if "hook" in names or "event" in names or "error" in names:
            kwargs = {}
            if "hook" in names:
                kwargs["hook"] = record.hook
            if "event" in names:
                kwargs["event"] = record.event
            if "error" in names:
                kwargs["error"] = record.error
            if kwargs:
                try:
                    return callback(**kwargs)
                except TypeError:
                    pass
        positional = [
            param
            for param in params
            if param.kind
            in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        has_varargs = any(
            param.kind is inspect.Parameter.VAR_POSITIONAL for param in params
        )
        if has_varargs or len(positional) <= 1:
            if len(positional) == 0 and not has_varargs:
                return callback()
            return callback(record)
        if len(positional) == 2:
            return callback(record.event, record.error)
        return callback(record.hook, record.event, record.error)

    # --- слив и закрытие --------------------------------------------------

    def drain(self, timeout: Optional[float] = None) -> _ImmediateCoroutine:
        """Дождаться обработки очереди не дольше ``timeout`` (секунды)."""
        wait_for = self._drain_timeout_s if timeout is None else float(timeout)
        deadline = time.monotonic() + max(0.0, wait_for)
        with self._condition:
            while self._pending > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._condition.wait(remaining)
            completed = self._pending == 0
        if not completed:
            self._report_error(None, None, "drain_timeout")
        return _ImmediateCoroutine(completed)

    def close(self, timeout: Optional[float] = None) -> _ImmediateCoroutine:
        """Остановить фоновых исполнителей (best-effort, идемпотентно)."""
        if timeout is not None:
            self.drain(timeout)
        self._closed = True
        with self._condition:
            workers = list(self._workers.values())
        for worker in workers:
            try:
                worker.queue.put(None)
            except Exception:  # noqa: BLE001
                pass
        join_timeout = 0.2 if timeout is None else max(0.0, min(float(timeout), 1.0))
        for worker in workers:
            if worker.thread is not None:
                worker.thread.join(timeout=join_timeout)
        return _ImmediateCoroutine(None)


__all__ = [
    "HookDispatcher",
    "HookError",
    "HookRegistry",
]
