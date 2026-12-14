"""Рантайм гейтвея: опрос платформ, обработка событий, доставка, дренаж.

Собирает :class:`~prokop.gateway.engine.Gateway` с обёрткой хода, которая
отмечает статус сессии в состоянии профиля, и ведёт цикл:

опрос адаптера → нормализация → дедупликация по ``event_id`` → адресация →
индикатор набора → ход гейтвея → отправка ответа → сохранение курсора.

Три решения, которые здесь важны:

- **Сериализация по сессии.** На одну сессию одновременно идёт одна задача.
  Режим ``interrupt`` отменяет предыдущий ход сессии, режим ``queue`` ставит
  новый в хвост, поэтому порядок ответов детерминирован. Это закрывает
  неоднозначность движка, который сам прерывание не выполняет (он только
  сообщает его через защиту сессии).
- **Ретрай доставки только там, где он безопасен.** Повтор отправки после
  неоднозначного сетевого сбоя может дать дубль сообщения, поэтому он
  включается флагом адаптера ``retry_safe`` (VK — да: платформа склеивает
  повторы по ``random_id``).
- **Дренаж вместо обрыва.** ``stop`` перестаёт принимать события, ждёт
  активные ходы в пределах окна, не успевшие помечает «ожидает возобновления»,
  отключает адаптеры, сохраняет состояние и освобождает блокировку. Следующий
  запуск сам подхватывает ожидающие сессии синтетическим ходом продолжения.

Текст события уходит в ход байт-в-байт (``event.text``): упоминание бота не
вырезается — контекст решает агент, а не транспорт.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable, Iterable
from typing import Any, Optional

from prokop.gateway.adapters import PlatformAdapter, SendResult
from prokop.gateway.addressing import AddressingPolicy, is_addressed
from prokop.gateway.auth import SenderGate
from prokop.gateway.engine import Gateway, HandleResult
from prokop.gateway.events import InboundEvent
from prokop.gateway.guard import SessionGuard, TurnMode
from prokop.gateway.state import GatewayState
from prokop.lockfile import FileLock, LockError
from prokop.logging_setup import get_logger
from prokop.timeutil import utcnow

log = get_logger("gateway.runtime")

#: Синтетический ход возобновления после дренажа (автопродолжение).
DEFAULT_RESUME_PROMPT = (
    "Продолжи прерванный ход с того места, где он остановился. "
    "Не повторяй уже сделанное, заверши работу и дай итог."
)

#: Паузы между попытками отправки, секунды (только для ``retry_safe``).
SEND_BACKOFF: tuple[float, ...] = (0.5, 1.0, 2.0)

#: Предел попыток отправки одного ответа.
MAX_SEND_ATTEMPTS = 3


def response_text(raw: Any) -> str:
    """Текст итога хода из возврата колбэка (строка или объект хода)."""
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    text = getattr(raw, "final_response", None)
    if text is None:
        error = getattr(raw, "error", None)
        return f"Не удалось выполнить ход: {error}" if error else ""
    return str(text)


def parse_session_key(session: str) -> Optional[tuple[str, str]]:
    """Платформа и чат из ключа сессии ``platform:вид:чат[:тред]``."""
    parts = str(session or "").split(":")
    if len(parts) < 3 or not parts[0] or not parts[2]:
        return None
    return parts[0], parts[2]


class GatewayRuntime:
    """Долгоживущий процесс гейтвея поверх набора адаптеров."""

    def __init__(
        self,
        adapters: Iterable[PlatformAdapter],
        *,
        run_turn: Callable[[str, str], Awaitable[Any]],
        state: GatewayState,
        authorizer: Optional[SenderGate] = None,
        guard: Optional[SessionGuard] = None,
        agent_factory: Optional[Callable[[str], object]] = None,
        addressing: Optional[AddressingPolicy] = None,
        poll_timeout: int = 25,
        drain_seconds: float = 30.0,
        max_concurrent_turns: int = 4,
        max_response_length: Optional[int] = None,
        resume_prompt: str = DEFAULT_RESUME_PROMPT,
        sleeper: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        logger: Any = log,
        lock: Optional[FileLock] = None,
    ) -> None:
        self.adapters: list[PlatformAdapter] = list(adapters)
        self.run_turn = run_turn
        self.state = state
        self.guard = guard if guard is not None else SessionGuard()
        self.addressing = (
            addressing if addressing is not None else AddressingPolicy()
        )
        self.poll_timeout = max(int(poll_timeout), 1)
        self.drain_seconds = max(float(drain_seconds), 0.0)
        self.max_concurrent_turns = max(int(max_concurrent_turns), 1)
        self.resume_prompt = resume_prompt
        self.sleeper = sleeper
        self.log = logger
        #: Блокировка единственного писателя профиля; ``None`` — без блокировки.
        self.lock = lock
        self.gateway = Gateway(
            self._tracked_turn,
            authorizer=authorizer,
            guard=self.guard,
            agent_factory=agent_factory,
            max_response_length=max_response_length,
        )
        self._semaphore: Optional[asyncio.Semaphore] = None
        #: Хвост задач по сессии (сериализация и порядок ответов).
        self._tails: dict[str, asyncio.Task] = {}
        self._tasks: set[asyncio.Task] = set()
        self._stopping = False
        self._drained = False
        self._lock_held = False

    # --- состояние процесса -------------------------------------------------

    @property
    def stats(self) -> dict[str, int]:
        """Счётчики рантайма (живут в состоянии профиля)."""
        return self.state.stats

    @property
    def stopping(self) -> bool:
        return self._stopping

    def _sem(self) -> asyncio.Semaphore:
        if self._semaphore is None:
            self._semaphore = asyncio.Semaphore(self.max_concurrent_turns)
        return self._semaphore

    # --- запуск цикла -------------------------------------------------------

    async def run(self, once: bool = False) -> None:
        """Опрашивать платформы до остановки; ``once=True`` — один проход."""
        self._acquire_lock()
        self._stopping = False
        self._drained = False
        self._mark_started()
        try:
            await self.resume_pending()
            while not self._stopping:
                await self._poll_round()
                if once:
                    break
                await asyncio.sleep(0)
        finally:
            # Дренаж отдельной задачей под shield: внешняя отмена (сигнал,
            # отмена вызывающего) не должна оставить адаптеры подключёнными
            # и блокировку профиля занятой.
            drain = asyncio.ensure_future(self.stop())
            try:
                await asyncio.shield(drain)
            except asyncio.CancelledError:
                self.log.warning("рантайм отменён: дренаж продолжится отдельно")

    def _mark_started(self) -> None:
        self.state.pid = os.getpid()
        self.state.started_at = utcnow().isoformat()

    def _acquire_lock(self) -> None:
        """Взять блокировку профиля; занята — ``LockError`` наружу."""
        if self.lock is None or self._lock_held:
            return
        if not self.lock.acquire():
            raise LockError(
                "ACQUIRE_FAILED: гейтвей профиля уже запущен "
                f"(блокировка {self.lock.path.name} занята)"
            )
        self._lock_held = True

    def _release_lock(self) -> None:
        if self.lock is None or not self._lock_held:
            return
        self._lock_held = False
        self.lock.release()

    # --- опрос --------------------------------------------------------------

    async def _poll_round(self) -> None:
        """Один проход по всем адаптерам."""
        for adapter in self.adapters:
            if self._stopping:
                return
            await self._poll_adapter(adapter)

    async def _poll_adapter(self, adapter: PlatformAdapter) -> None:
        try:
            updates = await adapter.get_updates(timeout=self.poll_timeout)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — сбой платформы не рушит цикл
            self.log.warning("опрос %s не удался: %s", adapter.platform, exc)
            self.state.bump("poll_failures")
            return

        for update in updates or []:
            self._accept(adapter, update)

        self.state.set_cursor(adapter.platform, getattr(adapter, "cursor", None))

    def _accept(self, adapter: PlatformAdapter, update: Any) -> None:
        """Нормализовать обновление и, если оно адресовано, поставить в работу."""
        try:
            event = adapter.normalize(update)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — мусорное обновление не рушит цикл
            self.log.warning("нормализация %s не удалась: %s", adapter.platform, exc)
            self.state.bump("normalize_failures")
            return
        if not isinstance(event, InboundEvent):
            return

        self.state.bump("events")
        if event.event_id is not None and not self.state.remember_event(event.event_id):
            self.state.bump("duplicates")
            return
        if not is_addressed(event, self.addressing):
            self.state.bump("not_addressed")
            return
        self._schedule(adapter, event)

    # --- сериализация по сессии --------------------------------------------

    def _schedule(self, adapter: PlatformAdapter, event: InboundEvent) -> None:
        """Поставить событие в работу с сохранением порядка по сессии."""
        if self._stopping:
            return
        session = event.session_key
        previous = self._tails.get(session)
        mode = getattr(self.guard, "mode", TurnMode.INTERRUPT)
        if mode is TurnMode.QUEUE:
            task = asyncio.create_task(
                self._queued(previous, adapter, event), name=f"gateway:{session}"
            )
        else:
            if previous is not None and not previous.done():
                # Режим «прервать»: предыдущий ход сессии отменяется.
                previous.cancel()
                self.state.bump("interrupted")
            task = asyncio.create_task(
                self._process(adapter, event), name=f"gateway:{session}"
            )
        self._tails[session] = task
        self._tasks.add(task)
        task.add_done_callback(lambda done, key=session: self._forget(key, done))

    def _forget(self, session: str, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if self._tails.get(session) is task:
            self._tails.pop(session, None)

    async def _queued(
        self,
        previous: Optional[asyncio.Task],
        adapter: PlatformAdapter,
        event: InboundEvent,
    ) -> None:
        """Режим «в очередь»: сначала дождаться предыдущего хода сессии."""
        if previous is not None and not previous.done():
            await asyncio.wait({previous})
        await self._process(adapter, event)

    # --- обработка одного события ------------------------------------------

    async def _process(self, adapter: PlatformAdapter, event: InboundEvent) -> None:
        async with self._sem():
            await self._typing(adapter, event)
            try:
                result = await self.gateway.handle(event)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — один ход не рушит цикл
                self.log.warning("ход в сессии %s упал: %s", event.session_key, exc)
                self.state.bump("turn_errors")
                return
            text = result.text if isinstance(result, HandleResult) else None
            if not text:
                return
            await self._deliver(
                adapter,
                session=event.session_key,
                chat_id=event.source.chat_id,
                text=text,
            )

    async def _typing(self, adapter: PlatformAdapter, event: InboundEvent) -> None:
        """Показать индикатор набора; сбой или неумение платформы — не беда."""
        try:
            await adapter.set_typing(event.source.chat_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — индикатор не влияет на ответ
            self.log.debug("индикатор набора %s: %s", event.session_key, exc)

    # --- доставка -----------------------------------------------------------

    async def _deliver(
        self,
        adapter: PlatformAdapter,
        *,
        session: str,
        chat_id: str,
        text: str,
    ) -> bool:
        """Отправить текст; повтор — только если адаптер объявил ``retry_safe``."""
        attempts = MAX_SEND_ATTEMPTS if getattr(adapter, "retry_safe", False) else 1
        for attempt in range(attempts):
            result = await self._send(adapter, chat_id, text)
            if result is not None and result.ok:
                self.state.bump("delivered")
                return True
            retryable = bool(result is not None and result.retryable)
            if attempt + 1 >= attempts or not retryable:
                break
            await self.sleeper(SEND_BACKOFF[attempt])
            self.state.bump("send_retries")
        self.state.bump("send_failures")
        self.log.warning("доставка в сессию %s не удалась", session)
        return False

    async def _send(
        self, adapter: PlatformAdapter, chat_id: str, text: str
    ) -> Optional[SendResult]:
        try:
            return await adapter.send_text(chat_id, text)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — сбой отправки не поднимаем
            self.log.warning("отправка %s упала: %s", adapter.platform, exc)
            return None

    # --- автопродолжение ----------------------------------------------------

    async def resume_pending(self) -> int:
        """Продолжить сессии, ожидающие возобновления; вернуть их число.

        Ход продолжения — синтетический: в ``run_turn`` уходит ``resume_prompt``,
        ответ отправляется в тот же чат. Успешно продолженная сессия переходит
        в ``idle``; сбой оставляет её ожидающей, чтобы попробовать в следующий
        запуск.
        """
        resumed = 0
        for session in self.state.list_pending():
            parsed = parse_session_key(session)
            if parsed is None:
                self.log.warning("ожидающая сессия с нечитаемым ключом: %s", session)
                continue
            platform, chat_id = parsed
            adapter = self._adapter_for(platform)
            if adapter is None:
                self.log.warning("нет адаптера для платформы %s", platform)
                continue
            try:
                raw = await self._tracked_turn(session, self.resume_prompt)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — оставляем сессию ожидающей
                self.log.warning("возобновление %s не удалось: %s", session, exc)
                self.state.bump("resume_failures")
                # Обёртка хода отметила сессию свободной; возвращаем её в очередь
                # возобновления, иначе неудачное продолжение потеряется молча.
                self.state.mark_pending(session, "возобновление не удалось")
                continue
            text = response_text(raw)
            if text:
                await self._deliver(
                    adapter, session=session, chat_id=chat_id, text=text
                )
            self.state.mark_idle(session)
            self.state.bump("resumed")
            resumed += 1
        return resumed

    def _adapter_for(self, platform: str) -> Optional[PlatformAdapter]:
        for adapter in self.adapters:
            if getattr(adapter, "platform", None) == platform:
                return adapter
        return None

    # --- ход под учётом состояния ------------------------------------------

    async def _tracked_turn(self, session: str, text: str, **kwargs: Any) -> Any:
        """Ход с отметкой статуса сессии (``running`` до, ``idle`` после)."""
        self.state.mark_running(session)
        self.state.bump("turn_started")
        try:
            return await self.run_turn(session, text, **kwargs)
        finally:
            self.state.mark_idle(session)

    # --- остановка ----------------------------------------------------------

    async def stop(self) -> None:
        """Дренаж: не принимать события, дождаться ходов, отключить адаптеры."""
        if self._drained:
            return
        self._stopping = True
        self._drained = True
        await self._drain()

    async def _drain(self) -> None:
        try:
            await self._wait_turns()
            for adapter in self.adapters:
                try:
                    await adapter.disconnect()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 — дренаж не отменяем
                    self.log.warning(
                        "отключение %s не удалось: %s", adapter.platform, exc
                    )
            try:
                self.state.save()
            except OSError as exc:  # noqa: BLE001 — блокировку снимем всё равно
                self.log.warning("состояние не сохранено: %s", exc)
        finally:
            self._release_lock()

    async def _wait_turns(self) -> None:
        """Дождаться ходов в окне дренажа; не успевшие — прервать и пометить."""
        running = {task for task in self._tasks if not task.done()}
        if not running:
            return

        # Сессии фиксируем до отмены: колбэк завершения уберёт задачу из ``_tails``.
        stuck = {
            session: task
            for session, task in self._tails.items()
            if task in running
        }
        _done, still = await asyncio.wait(running, timeout=self.drain_seconds)
        stuck = {
            session: task for session, task in stuck.items() if task in still
        }
        for task in still:
            task.cancel()
        # Отмена должна дойти до `finally` хода, поэтому ждём и её.
        for task in still:
            await asyncio.wait({task}, timeout=1.0)

        for session in stuck:
            self.state.mark_pending(session, "дренаж: ход не завершён")
            self.state.bump("drain_pending")
