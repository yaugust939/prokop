"""Подмена сетевого слоя транспорта replay-сценарием.

Подменяется **только** `ChatCompletionsTransport.call`: остальной путь
(`AgentTurn`, инструменты, память, политика) остаётся настоящим. Включение —
только при `PROKOP_BENCH_REPLAY=1`; иначе `install()` отказывает, чтобы обычный
прогон не потерял сеть незаметно (см. `specs/bench-gate/spec.md`).

Каждый вызов пишется в `<run_dir>/replay.jsonl` (номер, tool_calls после
подстановки, content). Журнал детерминирован: без метки времени.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Mapping

from .script import ReplayScript

#: Флаг включения replay в окружении.
ENV_FLAG = "PROKOP_BENCH_REPLAY"

#: Имя журнала вызовов внутри каталога прогона.
JOURNAL_NAME = "replay.jsonl"


class ReplayRefused(RuntimeError):
    """Replay-подмена запрошена без включённого флага."""


class ReplayShim:
    """Состояние подмены: сценарий, номер вызова, журнал."""

    def __init__(
        self,
        script: ReplayScript,
        run_dir: Path | str | None = None,
        environ: Mapping[str, str] | None = None,
        *,
        journal_path: Path | str | None = None,
    ) -> None:
        self.script = script
        self.run_dir = Path(run_dir) if run_dir is not None else None
        self.environ = environ
        self._journal_path = Path(journal_path) if journal_path is not None else None
        self.index = 0
        self._installed = False
        self._transport_cls: Any = None
        self._original_call: Any = None

    # ------------------------------------------------------------- вызовы
    def reset(self) -> None:
        self.index = 0

    def next_entry(self) -> dict[str, Any]:
        """Следующий ответ сценария (с подстановками) + запись в журнал."""
        entry = self.script.prepared_response(self.index, self.environ)
        self.index += 1
        self._journal(entry, self.index)
        return entry

    def call(self, config: Any):
        """Ответ модели на один вызов транспорта."""
        entry = self.next_entry()
        return self.script.to_model_response(entry)

    # ------------------------------------------------------------- журнал
    def journal_path(self) -> Path | None:
        if self._journal_path is not None:
            return self._journal_path
        if self.run_dir is None:
            return None
        return self.run_dir / JOURNAL_NAME

    def _journal(self, entry: dict[str, Any], seq: int) -> None:
        path = self.journal_path()
        if path is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "seq": seq,
            "content": entry.get("content"),
            "tool_calls": entry.get("tool_calls") or [],
        }
        with open(path, "a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False) + "\n")

    # ------------------------------------------------------------ установка
    def assert_factory(self, factory: Any) -> None:
        """Канарейка: фабрика транспорта контекста — та же, что подменена.

        Если ядро соберёт транспорт другой фабрикой, подмена не сработает и ход
        молча уйдёт в сеть. Поэтому факт совпадения проверяется явно.
        """
        if not self._installed or self._transport_cls is None:
            raise ReplayRefused("replay-подмена не установлена: фабрику не проверить")
        if factory is not self._transport_cls:
            raise ReplayRefused(
                "фабрика транспорта не совпадает с подменённой "
                f"({factory!r} != {self._transport_cls!r}): ход мог бы уйти в сеть"
            )

    def install(self) -> "ReplayShim":
        if self._installed:
            return self
        if os.environ.get(ENV_FLAG) != "1":
            raise ReplayRefused(
                f"replay-подмена запрещена: задайте {ENV_FLAG}=1 "
                "(обычный прогон не должен терять сеть незаметно)"
            )
        from prokop.transport.http_transport import ChatCompletionsTransport

        self._transport_cls = ChatCompletionsTransport
        self._original_call = ChatCompletionsTransport.call
        shim = self

        async def _patched_call(transport_self: Any, config: Any):
            return shim.call(config)

        ChatCompletionsTransport.call = _patched_call  # type: ignore[method-assign]
        self._installed = True
        return self

    def uninstall(self) -> None:
        if self._installed and self._transport_cls is not None:
            self._transport_cls.call = self._original_call
        self._installed = False

    @property
    def installed(self) -> bool:
        return self._installed

    def __enter__(self) -> "ReplayShim":
        return self.install()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.uninstall()


def install(
    script: ReplayScript,
    run_dir: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
    *,
    journal_path: Path | str | None = None,
) -> ReplayShim:
    """Установить подмену и вернуть управляющий объект (для `uninstall`)."""
    return ReplayShim(
        script, run_dir=run_dir, environ=environ, journal_path=journal_path
    ).install()


__all__ = [
    "ENV_FLAG",
    "JOURNAL_NAME",
    "ReplayRefused",
    "ReplayShim",
    "install",
]
