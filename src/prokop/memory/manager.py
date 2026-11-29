"""Менеджер памяти.

Встроенный провайдер всегда первый; максимум один внешний провайдер
одновременно. Фан-аут вызовов ко всем провайдерам: сбой одного не
блокирует остальных. Фоновый воркер сериализует записи «ход N раньше
хода N+1».
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
from typing import Any, Optional

from prokop.logging_setup import get_logger
from prokop.memory.provider import BuiltinMemoryProvider, MemoryProvider, normalize_key, render_parts

log = get_logger("memory.manager")

#: Максимум внешних провайдеров одновременно.
MAX_EXTERNAL_PROVIDERS = 1

#: Допустимые виды структурной части предзагрузки.
PART_KINDS = ("fact", "digest", "text")


class MemoryManager:
    """Оркестрация провайдеров памяти."""

    def __init__(self, builtin: Optional[MemoryProvider] = None) -> None:
        self.builtin = builtin or BuiltinMemoryProvider()
        self.external: Optional[MemoryProvider] = None
        self._queue: asyncio.Queue[tuple[int, str, tuple, dict]] = asyncio.Queue()
        self._worker: Optional[asyncio.Task] = None
        self._turn_counter = 0

    # --- состав -------------------------------------------------------

    def providers(self) -> list[MemoryProvider]:
        """Список активных провайдеров: встроенный первый."""
        if self.external is not None:
            return [self.builtin, self.external]
        return [self.builtin]

    def set_external(self, provider: MemoryProvider) -> None:
        """Подключить внешний провайдер (не более одного)."""
        self.external = provider

    async def init(self, **kwargs: Any) -> None:
        """Инициализировать все активные провайдеры."""
        for provider in self.providers():
            with contextlib.suppress(Exception):
                provider.init(**kwargs)

    # --- системный промпт ----------------------------------------------

    def system_prompt_block(self) -> str:
        """Статичный блок системного промпта от всех провайдеров."""
        blocks = [p.system_prompt_block() for p in self.providers()]
        return "\n".join(b for b in blocks if b)

    # --- префетч ---------------------------------------------------------

    @staticmethod
    def _valid_part(part: Any) -> Optional[dict[str, Any]]:
        """Проверить структурную часть; невалидная → ``None`` (пропускается)."""
        if not isinstance(part, dict):
            return None
        kind = part.get("kind")
        if kind not in PART_KINDS:
            return None
        text = part.get("text")
        if not isinstance(text, str):
            return None
        key = part.get("key")
        if key is not None and not isinstance(key, str):
            return None
        return {"kind": kind, "key": key, "text": text}

    async def _fallback_text(self, provider: MemoryProvider, query: str) -> list[dict[str, Any]]:
        """Текстовый fallback: непустой ``prefetch`` одной частью ``kind="text"``."""
        try:
            text = provider.prefetch(query)
            if inspect.isawaitable(text):
                text = await text
        except Exception as exc:  # noqa: BLE001 — сбой не блокирует остальных
            log.warning("prefetch провайдера %s не удался: %s", provider.name, exc)
            return []
        if not isinstance(text, str) or not text.strip():
            return []
        return [{"kind": "text", "key": None, "text": text}]

    async def _provider_parts(self, provider: MemoryProvider, query: str) -> list[dict[str, Any]]:
        """Структурные части провайдера; без контракта — текст как есть.

        Каждая часть валидируется: невалидная (не ``dict``, неизвестный ``kind``,
        нестроковый ``text``) пропускается с предупреждением — одна плохая часть
        не должна лишать ход памяти остальных провайдеров.
        """
        structured = type(provider).prefetch_parts is not MemoryProvider.prefetch_parts
        if structured:
            try:
                result = provider.prefetch_parts(query)
                if inspect.isawaitable(result):
                    result = await result
            except Exception as exc:  # noqa: BLE001 — сбой не блокирует остальных
                log.warning("prefetch_parts провайдера %s не удался: %s", provider.name, exc)
                return []

            if not isinstance(result, list):
                log.warning(
                    "Провайдер %s: prefetch_parts вернул %s вместо списка; часть отброшена",
                    provider.name,
                    type(result).__name__,
                )
                return []

            parts: list[dict[str, Any]] = []
            for part in result:
                checked = self._valid_part(part)
                if checked is None:
                    log.warning(
                        "Провайдер %s: невалидная часть предзагрузки отброшена: %r",
                        provider.name,
                        part,
                    )
                    continue
                parts.append(checked)
            if parts:
                return parts
            # Пустой структурный ответ: возможно, у провайдера переопределён
            # только `prefetch` — тогда его текст не теряется.
            return await self._fallback_text(provider, query)

        log.debug(
            "Провайдер %s без prefetch_parts: используется текстовый fallback",
            provider.name,
        )
        return await self._fallback_text(provider, query)

    @staticmethod
    def _dedupe_facts(
        collected: list[tuple[bool, list[dict[str, Any]]]],
    ) -> list[dict[str, Any]]:
        """Схлопнуть факты по нормализованному ключу; приоритет — у писателя.

        Сначала дубли внутри одного провайдера (побеждает последняя запись —
        она свежее), затем конфликты между провайдерами: ключ забирает писатель
        (файл переживает рестарт). Порядок вывода сохраняется.
        """
        prepared: list[tuple[bool, list[dict[str, Any]]]] = []
        for is_writer, parts in collected:
            latest: dict[str, int] = {}
            for index, part in enumerate(parts):
                if part.get("kind") == "fact":
                    key = normalize_key(part.get("key"))
                    if key:
                        latest[key] = index
            deduped: list[dict[str, Any]] = []
            for index, part in enumerate(parts):
                if part.get("kind") == "fact":
                    key = normalize_key(part.get("key"))
                    if key and latest.get(key) != index:
                        continue
                deduped.append(part)
            prepared.append((is_writer, deduped))

        claimed: set[str] = set()
        owned: list[set[str]] = [set() for _ in prepared]
        for writer_pass in (True, False):
            for index, (is_writer, parts) in enumerate(prepared):
                if is_writer is not writer_pass:
                    continue
                for part in parts:
                    if part.get("kind") != "fact":
                        continue
                    key = normalize_key(part.get("key"))
                    if not key or key in claimed:
                        continue
                    claimed.add(key)
                    owned[index].add(key)

        result: list[dict[str, Any]] = []
        for index, (_is_writer, parts) in enumerate(prepared):
            for part in parts:
                if part.get("kind") == "fact":
                    key = normalize_key(part.get("key"))
                    if key and key not in owned[index]:
                        continue
                result.append(part)
        return result

    async def prefetch(self, query: str) -> str:
        """Предзагрузка контекста перед ходом (объединённая).

        Части собираются структурно (:meth:`MemoryProvider.prefetch_parts`);
        дедуплицируются только факты по настоящему ключу, при совпадении
        побеждает провайдер-писатель (файл переживает рестарт). Дайджесты,
        текст и списки внутри значений не конфликтуют между собой.
        """
        writers = {id(provider) for provider in self.write_targets()}
        collected: list[tuple[bool, list[dict[str, Any]]]] = []
        for provider in self.providers():
            parts = await self._provider_parts(provider, query)
            collected.append((id(provider) in writers, parts))
        return render_parts(self._dedupe_facts(collected))

    async def queue_prefetch(self, query: str) -> None:
        """Фоновая предзагрузка на следующий ход."""
        for provider in self.providers():
            with contextlib.suppress(Exception):
                await provider.queue_prefetch(query)

    # --- синхронизация ходов (сериализованная) --------------------------

    async def sync_turn(
        self,
        user_message: str,
        assistant_message: str,
        messages: list[dict[str, Any]],
    ) -> None:
        """Запланировать синхронизацию хода в фоновом воркере.

        Записи сериализуются: ход N обрабатывается раньше хода N+1.
        """
        self._turn_counter += 1
        await self._queue.put((self._turn_counter, "sync_turn", (user_message, assistant_message, messages), {}))
        self._ensure_worker()

    def _ensure_worker(self) -> None:
        if self._worker is None or self._worker.done():
            self._worker = asyncio.get_event_loop().create_task(self._run())

    def write_targets(self) -> list[MemoryProvider]:
        """Кому пишем состояние хода.

        Одна запись: внешний провайдер (переживает рестарт). Без внешнего —
        встроенный, чтобы память продолжала работать в пределах процесса.
        Миграции «встроенный → файл» нет: встроенная память при рестарте
        теряется, терять нечего.
        """
        if self.external is not None:
            return [self.external]
        return [self.builtin]

    async def _run(self) -> None:
        while not self._queue.empty():
            _seq, method, args, kwargs = await self._queue.get()
            for provider in self.write_targets():
                try:
                    await getattr(provider, method)(*args, **kwargs)
                except Exception as exc:  # noqa: BLE001
                    log.warning("%s провайдера %s не удался: %s", method, provider.name, exc)

    # --- инструменты ------------------------------------------------------

    def tool_schemas(self) -> list[dict[str, Any]]:
        """Схемы инструментов хода: только у провайдеров, ведущих память.

        Модель не должна видеть write-инструмент провайдера, который не пишет
        на диск: иначе факт «сохраняется» только в памяти процесса и теряется
        при рестарте.
        """
        schemas: list[dict[str, Any]] = []
        for provider in self.write_targets():
            schemas.extend(provider.get_tool_schemas())
        return schemas

    @staticmethod
    def _tool_names(provider: MemoryProvider) -> set[str]:
        return {schema["function"]["name"] for schema in provider.get_tool_schemas()}

    async def handle_tool_call(self, name: str, args: dict[str, Any]) -> Optional[str]:
        """Маршрутизация вызова инструмента провайдера памяти.

        Инструменты провайдера-неписателя отвергаются понятной ошибкой: писать
        в память процесса, которая теряется при рестарте, нельзя.
        """
        for provider in self.write_targets():
            if name in self._tool_names(provider):
                return await provider.handle_tool_call(name, args)
        for provider in self.providers():
            if name in self._tool_names(provider):
                writer = self.write_targets()[0]
                available = ", ".join(sorted(self._tool_names(writer))) or "—"
                log.warning(
                    "Инструмент памяти %s принадлежит провайдеру %s, память ведёт %s",
                    name,
                    provider.name,
                    writer.name,
                )
                return json.dumps(
                    {
                        "error": (
                            f"инструмент {name} недоступен: постоянную память ведёт "
                            f"провайдер {writer.name}; используйте {available}"
                        )
                    },
                    ensure_ascii=False,
                )
        return None

    # --- остановка ---------------------------------------------------------

    async def shutdown(self) -> None:
        """Ограниченный дренаж очереди и остановка провайдеров."""
        if self._worker is not None:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._worker, timeout=5.0)
        for provider in self.providers():
            with contextlib.suppress(Exception):
                await provider.shutdown()
