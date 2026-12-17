"""Рантайм гейтвея: подключение, опрос, обработка событий, доставка, дренаж.

Собирает :class:`~prokop.gateway.engine.Gateway` с обёрткой хода, которая
отмечает статус сессии в состоянии профиля, и ведёт цикл:

подключение адаптеров → восстановление курсоров → опрос → нормализация →
дедупликация по ``event_id`` → адресация → индикатор набора → ход гейтвея →
отправка ответа (с тредом и идентификатором события, если платформа умеет) →
сохранение курсора.

Решения, которые здесь важны:

- **Без подключения нет опроса.** ``connect()`` вызывается до первого запроса
  обновлений: только он заполняет сведения о боте (``TelegramAdapter.bot``,
  ``VkAdapter.group``), а от них зависит распознавание упоминаний и ответов в
  группе. Если хотя бы один адаптер не подключился, гейтвей не стартует:
  уже подключённые отключаются, наружу уходит
  :class:`GatewayConnectionError` (CLI отображает его в код ``2``). Тихого
  старта «наполовину» нет.
- **Курсор переживает рестарт.** После подключения адаптер получает курсор из
  состояния профиля, поэтому первый запрос уходит с той же позиции, а не с
  начала истории.
- **Сериализация по сессии.** На одну сессию одновременно идёт одна задача.
  Режим ``interrupt`` отменяет предыдущий ход сессии, режим ``queue`` ставит
  новый в хвост, поэтому порядок ответов детерминирован. Это закрывает
  неоднозначность движка, который сам прерывание не выполняет (он только
  сообщает его через защиту сессии).
- **Ретрай доставки только там, где он безопасен.** Повтор отправки после
  неоднозначного сетевого сбоя может дать дубль сообщения, поэтому он
  включается флагом адаптера ``retry_safe`` (VK — да: там ``random_id``
  производен от ``event_id``, и повтор платформа считает тем же сообщением).
- **Дренаж вместо обрыва.** ``stop`` перестаёт принимать события, ждёт
  активные ходы в пределах окна, не успевшие помечает «ожидает возобновления»,
  отключает подключённые адаптеры, сохраняет состояние и освобождает
  блокировку. Следующий запуск сам подхватывает ожидающие сессии синтетическим
  ходом продолжения.

Письмо состояния: рантайм пишет туда, откуда читает ``prokop gateway status``,
— в ``state_path`` (в CLI это ``<дом профиля>/gateway/state.json``). Состояние
сохраняется на старте (pid, время) и после дренажа, чтобы ``status`` не
показывал данные прошлого запуска.

Текст события уходит в ход байт-в-байт (``event.text``): упоминание бота не
вырезается — контекст решает агент, а не транспорт.
"""

from __future__ import annotations

import asyncio
import inspect
import os
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any, Optional

from prokop.gateway.adapters import PollingAdapter, SendResult
from prokop.gateway.addressing import AddressingPolicy, is_addressed
from prokop.gateway.auth import SenderGate
from prokop.gateway.chat_scope import bind_chat_delivery, reset_chat_delivery
from prokop.gateway.engine import Gateway, HandleResult
from prokop.gateway.events import InboundEvent, MessageType, SystemEvent
from prokop.gateway.guard import SessionGuard, TurnMode
from prokop.gateway.origin import (
    bind_turn_origin,
    origin_from_event,
    origin_from_session_key,
    reset_turn_origin,
)
from prokop.gateway.state import GatewayState
from prokop.gateway.vision import (
    DOCUMENT_FALLBACK_TEXT,
    MediaIngest,
    PHOTO_FALLBACK_TEXT,
)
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

#: Ответ в чат, если входящее голосовое не удалось распознать.
VOICE_FAILURE_TEXT = "Не удалось распознать голосовое сообщение."

#: Таймаут запроса ``chat_info`` при памяти источников, секунд.
CHAT_INFO_TIMEOUT_SECONDS = 5.0


class GatewayConnectionError(RuntimeError):
    """Адаптер платформы не подключился: гейтвей не стартует.

    Это не сбой одного запроса, а отказ входа (токен, доступ к сообществу,
    сеть). Молча продолжать нельзя: без ``connect()`` не заполнены сведения о
    боте, поэтому упоминания и ответы в группе не распознаются.
    """

    def __init__(self, platform: str, detail: str) -> None:
        super().__init__(f"платформа {platform} не подключилась: {detail}")
        self.platform = platform
        self.detail = detail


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
    """Долгоживущий процесс гейтвея поверх набора адаптеров с опросом."""

    def __init__(
        self,
        adapters: Iterable[PollingAdapter],
        *,
        run_turn: Callable[[str, str], Awaitable[Any]],
        state: GatewayState,
        state_path: Path | str | None = None,
        authorizer: Optional[SenderGate] = None,
        guard: Optional[SessionGuard] = None,
        agent_factory: Optional[Callable[[str], object]] = None,
        addressing: Optional[AddressingPolicy] = None,
        addressing_by_platform: Optional[Mapping[str, AddressingPolicy]] = None,
        event_command_handler: Optional[
            Callable[[InboundEvent], Optional[str]]
        ] = None,
        poll_timeout: int = 25,
        drain_seconds: float = 30.0,
        max_concurrent_turns: int = 4,
        max_response_length: Optional[int] = None,
        resume_prompt: str = DEFAULT_RESUME_PROMPT,
        sleeper: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        logger: Any = log,
        lock: Optional[FileLock] = None,
        voice_ingest: Any = None,
        lifecycle_hooks: Optional[Any] = None,
        hooks: Optional[Any] = None,
        trace_retention: Optional[Callable[[], Any]] = None,
        source_memory: Optional[Any] = None,
        summary_updater: Optional[Callable[[str], Any]] = None,
        media_ingest: Optional[MediaIngest] = None,
    ) -> None:
        self.adapters: list[PollingAdapter] = self._polling_adapters(adapters)
        self.run_turn = run_turn
        self.state = state
        #: Приём входящего голоса (``VoiceIngest``); ``None`` — поведение 0.12.0.
        self.voice_ingest = voice_ingest
        #: Приём входящих фото (``MediaIngest``); ``None`` — поведение 0.18.1.
        self.media_ingest = media_ingest
        #: Куда писать состояние; ``None`` — путь профиля по умолчанию.
        self.state_path = Path(state_path) if state_path is not None else None
        self.guard = guard if guard is not None else SessionGuard()
        self.addressing = (
            addressing if addressing is not None else AddressingPolicy()
        )
        #: Политика адресации по платформам (переопределяет общую).
        self.addressing_by_platform: dict[str, AddressingPolicy] = dict(
            addressing_by_platform or {}
        )
        #: Обработчик встроенных команд по событию (``/start``, ``/help``, ``/id``).
        self.event_command_handler = event_command_handler
        self.poll_timeout = max(int(poll_timeout), 1)
        self.drain_seconds = max(float(drain_seconds), 0.0)
        self.max_concurrent_turns = max(int(max_concurrent_turns), 1)
        self.resume_prompt = resume_prompt
        self.sleeper = sleeper
        self.log = logger
        #: Блокировка единственного писателя профиля; ``None`` — без блокировки.
        self.lock = lock
        #: Наблюдатели жизненного цикла (``HookDispatcher``); ``None`` — нет.
        seam_hooks = hooks if hooks is not None and any(
            callable(getattr(hooks, name, None))
            for name in ("before_turn", "after_turn", "abort_turn", "keepalive")
        ) else None
        if lifecycle_hooks is None and hooks is not None and seam_hooks is None:
            lifecycle_hooks = hooks
        self.lifecycle_hooks = lifecycle_hooks
        #: Ретеншн трасс (opt-in): синхронный/асинхронный вызов на старте и раз в сутки.
        self.trace_retention = trace_retention
        self._trace_retention_at: Optional[float] = None
        #: Память источников (``SourceMemory``); ``None`` — поведение 0.18.1.
        self.source_memory = source_memory
        #: Обновление саммари сессии на дренаже (``summary_updater(session_id)``).
        self.summary_updater = summary_updater
        #: Сессии, по которым шли ходы (для обновления саммари на дренаже).
        self._seen_sessions: list[str] = []
        self._seen_session_set: set[str] = set()
        #: Источники, по которым chat_info уже запрашивается (один вызов).
        self._chat_info_inflight: set[str] = set()
        self.gateway = Gateway(
            self._tracked_turn,
            authorizer=authorizer,
            guard=self.guard,
            agent_factory=agent_factory,
            event_command_handler=event_command_handler,
            max_response_length=max_response_length,
            hooks=seam_hooks,
            lifecycle_hooks=lifecycle_hooks,
        )
        self._semaphore: Optional[asyncio.Semaphore] = None
        #: Хвост задач по сессии (сериализация и порядок ответов).
        self._tails: dict[str, asyncio.Task] = {}
        self._tasks: set[asyncio.Task] = set()
        #: Поколение хода по сессии: отменённый ход не затирает статус нового.
        self._generations: dict[str, int] = {}
        self._connected: list[PollingAdapter] = []
        #: Поддержка необязательных аргументов ``send_text`` по адаптеру.
        self._send_caps: dict[int, frozenset[str]] = {}
        self._drain_task: Optional[asyncio.Task] = None
        self._stopping = False
        self._drained = False
        self._lock_held = False

    @staticmethod
    def _polling_adapters(adapters: Iterable[Any]) -> list[PollingAdapter]:
        """Проверить, что каждый адаптер умеет опрос, и не прятать это в лог."""
        result: list[PollingAdapter] = []
        for adapter in adapters:
            if not isinstance(adapter, PollingAdapter):
                platform = getattr(adapter, "platform", type(adapter).__name__)
                raise TypeError(
                    f"адаптер {platform} не поддерживает опрос: нужен контракт "
                    "PollingAdapter (platform, cursor, get_updates, normalize)"
                )
            result.append(adapter)
        return result

    # --- состояние процесса -------------------------------------------------

    @property
    def stats(self) -> dict[str, int]:
        """Счётчики рантайма (живут в состоянии профиля)."""
        return self.state.stats

    @property
    def stopping(self) -> bool:
        return self._stopping

    @property
    def connected(self) -> tuple[str, ...]:
        """Платформы, которые подключены прямо сейчас."""
        return tuple(getattr(item, "platform", "?") for item in self._connected)

    def _sem(self) -> asyncio.Semaphore:
        if self._semaphore is None:
            self._semaphore = asyncio.Semaphore(self.max_concurrent_turns)
        return self._semaphore

    # --- запуск цикла -------------------------------------------------------

    async def _maybe_trace_retention(self, *, force: bool = False) -> None:
        """Запустить ретеншн трасс при старте и не чаще раза в сутки."""
        callback = self.trace_retention
        if callback is None:
            return
        now = time.monotonic()
        if (
            not force
            and self._trace_retention_at is not None
            and now - self._trace_retention_at < 86400.0
        ):
            return
        self._trace_retention_at = now
        try:
            result = callback()
            if inspect.isawaitable(result):
                await result
        except Exception as exc:  # noqa: BLE001 — ретеншн не роняет гейтвей
            self.log.warning("trace retention: ошибка обслуживания: %s", exc)

    async def run(self, once: bool = False) -> None:
        """Подключиться, опрашивать платформы до остановки (``once`` — проход)."""
        self._acquire_lock()
        self._stopping = False
        self._drained = False
        self._drain_task = None
        self._mark_started()
        self._save_state()
        await self._maybe_trace_retention(force=True)
        try:
            await self._connect_all()
            self._restore_cursors()
            await self.resume_pending()
            while not self._stopping:
                await self._maybe_trace_retention()
                await self._poll_round()
                if once:
                    break
                await asyncio.sleep(0)
        finally:
            # stop() создаёт задачу дренажа до первого await, поэтому внешняя
            # отмена не оставит адаптеры подключёнными и профиль залоченным.
            try:
                await self.stop()
            except asyncio.CancelledError:
                self.log.warning("рантайм отменён: дренаж продолжится отдельно")

    def _mark_started(self) -> None:
        self.state.pid = os.getpid()
        self.state.started_at = utcnow().isoformat()

    def _save_state(self) -> None:
        """Сохранить состояние туда, откуда его читает `gateway status`."""
        try:
            self.state.save(self.state_path)
        except OSError as exc:  # noqa: BLE001 — не роняем цикл из-за диска
            self.log.warning("состояние не сохранено: %s", exc)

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

    # --- подключение и курсоры ---------------------------------------------

    async def _connect_all(self) -> None:
        """Подключить все адаптеры; сбой — отказ старта (без тихого отката)."""
        connected: list[PollingAdapter] = []
        try:
            for adapter in self.adapters:
                await adapter.connect()
                connected.append(adapter)
        except asyncio.CancelledError:
            for adapter in connected:
                await self._disconnect(adapter)
            raise
        except Exception as exc:  # noqa: BLE001 — платформа не пустила
            failed = adapter
            for connected_adapter in connected:
                await self._disconnect(connected_adapter)
            platform = getattr(failed, "platform", "?")
            self.state.bump("connect_failures")
            raise GatewayConnectionError(platform, str(exc) or type(exc).__name__) from exc
        self._connected = connected
        self.state.bump("connected", len(connected))

    def _restore_cursors(self) -> None:
        """Применить сохранённые курсоры платформ к адаптерам."""
        for adapter in self.adapters:
            cursor = self.state.cursor_for(adapter.platform)
            if cursor is None:
                continue
            setter = getattr(adapter, "set_cursor", None)
            if not callable(setter):
                self.log.warning(
                    "адаптер %s не умеет восстанавливать курсор", adapter.platform
                )
                continue
            if setter(cursor) is False:
                self.log.warning(
                    "адаптер %s не принял сохранённый курсор %r",
                    adapter.platform,
                    cursor,
                )

    async def _disconnect(self, adapter: PollingAdapter) -> None:
        try:
            await adapter.disconnect()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — отключение не отменяем
            self.log.warning("отключение %s не удалось: %s", adapter.platform, exc)

    async def _disconnect_all(self) -> None:
        connected, self._connected = self._connected, []
        for adapter in connected:
            await self._disconnect(adapter)

    # --- опрос --------------------------------------------------------------

    async def _poll_round(self) -> None:
        """Один проход по всем адаптерам."""
        for adapter in self.adapters:
            if self._stopping:
                return
            await self._poll_adapter(adapter)

    async def _poll_adapter(self, adapter: PollingAdapter) -> None:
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

    def _accept(self, adapter: PollingAdapter, update: Any) -> None:
        """Нормализовать обновление и, если оно адресовано, поставить в работу."""
        self._observe_update(adapter, update)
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
        # Память источников: наблюдение до фильтра адресации (best-effort).
        self._observe_event(event)
        policy = self.addressing_by_platform.get(
            str(getattr(adapter, "platform", "") or ""), self.addressing
        )
        if not is_addressed(event, policy):
            self.state.bump("not_addressed")
            return
        self._schedule(adapter, event)

    # --- память источников (0.19.0, opt-in) ---------------------------------

    def _source_memory_enabled(self) -> bool:
        """Включена ли секция ``memory.sources`` у переданной памяти."""
        if self.source_memory is None:
            return False
        config = getattr(self.source_memory, "config", None)
        if config is None:
            return True
        return bool(getattr(config, "enabled", True))

    def _observe_event(self, event: InboundEvent) -> None:
        """Учесть нормализованное событие в памяти источников (best-effort)."""
        if not self._source_memory_enabled():
            return
        try:
            self.source_memory.observe_event(event)
        except Exception as exc:  # noqa: BLE001 — память не роняет цикл
            self.log.warning(
                "source memory: observe_event не выполнен (%s)", type(exc).__name__
            )

    def _record_system_event(self, system_event: Any) -> None:
        if not self._source_memory_enabled() or system_event is None:
            return
        try:
            self.source_memory.record_system_event(system_event)
        except Exception as exc:  # noqa: BLE001
            self.log.warning(
                "source memory: record_system_event не выполнен (%s)",
                type(exc).__name__,
            )

    async def _consume_observed(self, adapter: PollingAdapter, awaitable: Any) -> None:
        try:
            system_event = await awaitable
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self.log.warning(
                "наблюдение %s не удалось (%s)",
                getattr(adapter, "platform", "?"),
                type(exc).__name__,
            )
            return
        self._record_system_event(system_event)

    def _observe_update(self, adapter: PollingAdapter, update: Any) -> None:
        """Системные события чата из сырого обновления (best-effort)."""
        if not self._source_memory_enabled():
            return
        observer = getattr(adapter, "observe_update", None)
        if not callable(observer):
            return
        try:
            observed = observer(update)
        except Exception as exc:  # noqa: BLE001
            self.log.warning(
                "наблюдение %s не удалось (%s)",
                getattr(adapter, "platform", "?"),
                type(exc).__name__,
            )
            return
        if inspect.isawaitable(observed):
            try:
                asyncio.ensure_future(self._consume_observed(adapter, observed))
            except RuntimeError:
                pass
            return
        if isinstance(observed, SystemEvent) or observed is not None:
            self._record_system_event(observed)

    # --- сериализация по сессии --------------------------------------------

    def _schedule(self, adapter: PollingAdapter, event: InboundEvent) -> None:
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
        adapter: PollingAdapter,
        event: InboundEvent,
    ) -> None:
        """Режим «в очередь»: сначала дождаться предыдущего хода сессии."""
        if previous is not None and not previous.done():
            await asyncio.wait({previous})
        await self._process(adapter, event)

    # --- обработка одного события ------------------------------------------

    async def _process(self, adapter: PollingAdapter, event: InboundEvent) -> None:
        async with self._sem():
            self._remember_session(event.session_key)
            await self._typing(adapter, event)
            if (
                self.voice_ingest is not None
                and event.message_type is MessageType.AUDIO
                and event.attachments
            ):
                event = await self._ingest_voice(adapter, event)
                if event is None:
                    return
            is_document = event.message_type is MessageType.DOCUMENT
            is_media_event = event.message_type is MessageType.PHOTO or (
                is_document and event.source.platform == "max"
            )
            if (
                self.media_ingest is not None
                and is_media_event
                and event.attachments
            ):
                original = event
                try:
                    updated = await self.media_ingest.ingest(adapter, event)
                    if isinstance(updated, InboundEvent):
                        event = updated
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 — сбой медиа не рушит цикл
                    self.log.warning(
                        "приём вложения в сессии %s не удался: %s",
                        event.session_key,
                        type(exc).__name__,
                    )
                    event = original
                if not str(getattr(event, "text", "") or "").strip():
                    fallback = (
                        DOCUMENT_FALLBACK_TEXT
                        if is_document
                        else PHOTO_FALLBACK_TEXT
                    )
                    event = replace(event, text=fallback)
            await self._ensure_chat_info(adapter, event)
            origin_token = bind_turn_origin(origin_from_event(event))
            binding = bind_chat_delivery(adapter, event.source.chat_id)
            try:
                result = await self.gateway.handle(event)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — один ход не рушит цикл
                self.log.warning("ход в сессии %s упал: %s", event.session_key, exc)
                self.state.bump("turn_errors")
                return
            finally:
                reset_chat_delivery(binding)
                reset_turn_origin(origin_token)
            text = result.text if isinstance(result, HandleResult) else None
            if not text:
                return
            await self._deliver(
                adapter,
                session=event.session_key,
                chat_id=event.source.chat_id,
                text=text,
                event_id=event.event_id,
                thread_id=event.source.thread_id,
                reply_to=(
                    None if getattr(event, "is_callback", False) else event.message_id
                ),
            )

    async def _ensure_chat_info(self, adapter: PollingAdapter, event: InboundEvent) -> None:
        """Один запрос ``chat_info`` на новый источник (best-effort, ≤5 с)."""
        source_memory = self.source_memory
        if not self._source_memory_enabled():
            return
        source = event.source
        key = f"{source.platform}:{source.chat_type}:{source.chat_id}"
        if key in self._chat_info_inflight:
            return
        self._chat_info_inflight.add(key)
        try:
            try:
                needed = source_memory.needs_chat_info(key)
            except Exception as exc:  # noqa: BLE001
                self.log.warning(
                    "source memory: needs_chat_info не выполнен (%s)", type(exc).__name__
                )
                return
            if not needed:
                return
            fetch = getattr(adapter, "chat_info", None)
            if not callable(fetch):
                return
            try:
                info = await asyncio.wait_for(
                    fetch(source.chat_id), timeout=CHAT_INFO_TIMEOUT_SECONDS
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — сбой/таймаут не роняет ход
                self.log.warning(
                    "chat_info %s не получен (%s)",
                    getattr(adapter, "platform", "?"),
                    type(exc).__name__,
                )
                try:
                    source_memory.mark_chat_info_attempt(key)
                except Exception as inner:  # noqa: BLE001
                    self.log.warning(
                        "source memory: отметка chat_info не записана (%s)",
                        type(inner).__name__,
                    )
                return
            try:
                source_memory.apply_chat_info(
                    info,
                    platform=source.platform,
                    chat_type=source.chat_type,
                    chat_id=source.chat_id,
                )
            except Exception as exc:  # noqa: BLE001
                self.log.warning(
                    "source memory: chat_info не применён (%s)", type(exc).__name__
                )
        finally:
            self._chat_info_inflight.discard(key)

    def _remember_session(self, session: str) -> None:
        if session and session not in self._seen_session_set:
            self._seen_session_set.add(session)
            self._seen_sessions.append(session)

    async def _update_summaries(self) -> None:
        """Обновить саммари сессий с ходами при дренаже (best-effort)."""
        updater = self.summary_updater
        if updater is None:
            return
        for session in list(self._seen_sessions):
            try:
                result = updater(session)
                if inspect.isawaitable(result):
                    await result
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self.log.warning(
                    "саммари сессии не обновлено (%s)", type(exc).__name__
                )

    async def _ingest_voice(
        self, adapter: PollingAdapter, event: InboundEvent
    ) -> Optional[InboundEvent]:
        """Распознать входящее голосовое; при сбое — ответить и не запускать ход.

        Возвращает событие с текстом-транскриптом либо ``None``, если ход
        запускать нельзя: сбой уже отражён счётчиком ``voice_failures`` и
        сообщением в чат.
        """
        try:
            transcript = await self.voice_ingest.ingest(adapter, event)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — сбой распознавания не рушит цикл
            category = getattr(exc, "category", None)
            category_name = getattr(category, "value", category)
            suffix = f" ({category_name})" if category_name else ""
            self.log.warning(
                "распознавание голоса в сессии %s не удалось: %s%s",
                event.session_key,
                type(exc).__name__,
                suffix,
            )
            self.state.bump("voice_failures")
            await self._deliver(
                adapter,
                session=event.session_key,
                chat_id=event.source.chat_id,
                text=VOICE_FAILURE_TEXT,
                event_id=event.event_id,
                thread_id=event.source.thread_id,
            )
            return None
        if transcript:
            return replace(event, text=str(transcript))
        return event

    async def _typing(self, adapter: PollingAdapter, event: InboundEvent) -> None:
        """Показать индикатор набора; сбой или неумение платформы — не беда."""
        try:
            await adapter.set_typing(event.source.chat_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — индикатор не влияет на ответ
            self.log.debug("индикатор набора %s: %s", event.session_key, exc)

    # --- доставка -----------------------------------------------------------

    def _send_capabilities(self, adapter: PollingAdapter) -> frozenset[str]:
        """Имена необязательных аргументов ``send_text`` конкретного адаптера."""
        key = id(adapter)
        names = self._send_caps.get(key)
        if names is None:
            try:
                params = inspect.signature(adapter.send_text).parameters
            except (TypeError, ValueError):  # pragma: no cover — странный callable
                params = {}
            names = frozenset(
                name
                for name, param in params.items()
                if param.kind
                in (param.POSITIONAL_OR_KEYWORD, param.KEYWORD_ONLY, param.VAR_KEYWORD)
            )
            self._send_caps[key] = names
        return names

    async def _deliver(
        self,
        adapter: PollingAdapter,
        *,
        session: str,
        chat_id: str,
        text: str,
        event_id: Optional[str] = None,
        thread_id: Optional[str] = None,
        reply_to: Optional[str] = None,
    ) -> bool:
        """Отправить текст; повтор — только если адаптер объявил ``retry_safe``."""
        attempts = MAX_SEND_ATTEMPTS if getattr(adapter, "retry_safe", False) else 1
        for attempt in range(attempts):
            result = await self._send(
                adapter,
                chat_id,
                text,
                event_id=event_id,
                thread_id=thread_id,
                reply_to=reply_to,
            )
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
        self,
        adapter: PollingAdapter,
        chat_id: str,
        text: str,
        *,
        event_id: Optional[str] = None,
        thread_id: Optional[str] = None,
        reply_to: Optional[str] = None,
    ) -> Optional[SendResult]:
        """Отправка с теми необязательными аргументами, которые адаптер умеет."""
        capabilities = self._send_capabilities(adapter)
        kwargs: dict[str, Any] = {}
        if event_id is not None and "event_id" in capabilities:
            kwargs["event_id"] = str(event_id)
        if thread_id is not None and "thread_id" in capabilities:
            kwargs["thread_id"] = str(thread_id)
        if reply_to is not None and "reply_to" in capabilities:
            kwargs["reply_to"] = str(reply_to)
        try:
            return await adapter.send_text(chat_id, text, **kwargs)
        except asyncio.CancelledError:
            raise
        except TypeError as exc:
            # Адаптер не принял необязательный аргумент — шлём без него, но
            # не молчим: иначе тред или идемпотентность пропадут незаметно.
            self.log.warning("отправка %s: аргументы не приняты (%s)", adapter.platform, exc)
            try:
                return await adapter.send_text(chat_id, text)
            except asyncio.CancelledError:
                raise
            except Exception as inner:  # noqa: BLE001 — сбой отправки не поднимаем
                self.log.warning("отправка %s упала: %s", adapter.platform, inner)
                return None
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
            origin_token = bind_turn_origin(origin_from_session_key(session))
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
            finally:
                reset_turn_origin(origin_token)
            text = response_text(raw)
            if text:
                await self._deliver(
                    adapter, session=session, chat_id=chat_id, text=text
                )
            self.state.mark_idle(session)
            self.state.bump("resumed")
            resumed += 1
        return resumed

    def _adapter_for(self, platform: str) -> Optional[PollingAdapter]:
        for adapter in self.adapters:
            if getattr(adapter, "platform", None) == platform:
                return adapter
        return None

    # --- ход под учётом состояния ------------------------------------------

    def _begin_turn(self, session: str) -> int:
        """Отметить ход активным; вернуть его поколение."""
        generation = self._generations.get(session, 0) + 1
        self._generations[session] = generation
        self.state.mark_running(session)
        return generation

    def _end_turn(self, session: str, generation: int) -> None:
        """Снять статус только если поколение всё ещё актуально.

        Отменённый ход завершается позже нового и не должен затирать его
        ``running`` — иначе `gateway status` покажет свободную сессию, где идёт
        работа.
        """
        if self._generations.get(session) != generation:
            return
        self.state.mark_idle(session)

    async def _tracked_turn(self, session: str, text: str, **kwargs: Any) -> Any:
        """Ход с отметкой статуса сессии (``running`` до, ``idle`` после)."""
        self._remember_session(session)
        generation = self._begin_turn(session)
        self.state.bump("turn_started")
        try:
            return await self.run_turn(session, text, **kwargs)
        finally:
            self._end_turn(session, generation)

    # --- остановка ----------------------------------------------------------

    async def stop(self) -> None:
        """Дренаж: не принимать события, дождаться ходов, отключить адаптеры."""
        if self._drained:
            return
        # Флаг «не принимаем новое» ставится синхронно: пока создаётся задача
        # дренажа, планировщик ещё может успеть поставить событие в работу.
        self._stopping = True
        if self._drain_task is None:
            # Задача создаётся до первого await: отмена вызывающего не
            # остановит дренаж на середине.
            self._drain_task = asyncio.ensure_future(self._drain_once())
        await asyncio.shield(self._drain_task)

    async def _drain_once(self) -> None:
        self._stopping = True
        try:
            await self._wait_turns()
            await self._update_summaries()
            try:
                await self.gateway.emit_session_end_all("stop")
            except Exception as exc:  # noqa: BLE001 — hooks не мешают остановке
                self.log.warning("lifecycle hooks: session_end не отправлен: %s", exc)
            drain = getattr(self.lifecycle_hooks, "drain", None)
            if callable(drain):
                try:
                    drained = drain()
                    if inspect.isawaitable(drained):
                        await drained
                except Exception as exc:  # noqa: BLE001 — слив hooks не мешает остановке
                    self.log.warning("lifecycle hooks: drain не выполнен: %s", exc)
            close_hooks = getattr(self.lifecycle_hooks, "close", None)
            if callable(close_hooks):
                try:
                    closed = close_hooks()
                    if inspect.isawaitable(closed):
                        await closed
                except Exception as exc:  # noqa: BLE001
                    self.log.warning("lifecycle hooks: close не выполнен: %s", exc)
            await self._disconnect_all()
            self._save_state()
        finally:
            self._release_lock()
        self._drained = True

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
