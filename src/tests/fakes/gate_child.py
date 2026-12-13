"""Фейковый процесс профиля для тестов durability гейтов и журнала (T8).

Процесс запускается из pytest подпроцессом и подменяет **только транспорт
модели**: остальное — настоящий CLI (``prokop.cli.main``) и настоящие
хранилища профиля из ``PROKOP_HOME``/``PROKOP_PROFILE``. Так проверяется
переживание паузы и продолжения границей процесса, а не объектами в памяти.

Окружение:

- ``PROKOP_HOME`` / ``PROKOP_PROFILE`` — профиль (как в бою);
- ``PROKOP_TEST_FIXTURE`` — каталог сценария: ``script.json`` (очередь
  ответов модели), ``requests.jsonl`` (что реально ушло в транспорт),
  ``calls.txt`` (счётчик вызовов модели, общий для процессов);
- ``PROKOP_WORKSPACE`` — рабочий корень инструмента ``run_command``.

Режимы (первый аргумент):

- ``pause`` — ``prokop turn <промпт> --gate`` (ожидается код 3);
- ``resume <turn>`` — ``prokop turns resume <turn>``;
- ``approve <gate>`` — ``prokop gates answer <gate>`` (ход остаётся на паузе);
- ``show <turn>`` — ``prokop turns show <turn>``;
- ``pending`` — ``prokop gates list --status pending``;
- ``export <run> <journal|handoff>`` — ``prokop runs export <run> --to ...``;
- ``runshow <run>`` — ``prokop runs show <run>``;
- ``append <run> <n>`` — дописать ``n`` событий в журнал прогона (проверка
  межпроцессной записи), печатает JSON с ``seq``.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[2]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from prokop.cli.commands import Context
from prokop.cli.main import main
from prokop.config import load_config
from prokop.home import home_dir, profile_name
from prokop.runs.store import RunStore
from prokop.store.sessions import SessionStore
from prokop.transport.base import ModelResponse

#: Промпт хода: содержимое не влияет на паузу, но видно в истории сообщений.
PROMPT = "подтверди запуск проверки"


def _fixture() -> Path:
    raw = os.environ.get("PROKOP_TEST_FIXTURE")
    if not raw:
        raise SystemExit("PROKOP_TEST_FIXTURE не задан")
    return Path(raw)


class ScriptedTransport:
    """Фейковый транспорт: ответы из ``script.json`` по общему счётчику.

    Счётчик и файл запросов лежат в каталоге сценария, поэтому два процесса
    (пауза и продолжение) делят одну очередь ответов модели.
    """

    def __init__(self, fixture: Path) -> None:
        self.fixture = fixture

    async def call(self, config) -> ModelResponse:
        index = self._next_index()
        self._record(index, config)
        entry = self._script(index)
        return ModelResponse(
            content=entry.get("content"),
            tool_calls=[dict(call) for call in entry.get("tool_calls") or []],
            reasoning=entry.get("reasoning"),
        )

    async def close(self) -> None:
        return None

    def _next_index(self) -> int:
        path = self.fixture / "calls.txt"
        try:
            index = int(path.read_text(encoding="utf-8").strip() or "0")
        except (OSError, ValueError):
            index = 0
        path.write_text(str(index + 1), encoding="utf-8")
        return index

    def _script(self, index: int) -> dict:
        data = json.loads((self.fixture / "script.json").read_text(encoding="utf-8"))
        entries = [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []
        if not entries:
            return {"content": "пусто"}
        position = index if index < len(entries) else len(entries) - 1
        return entries[position]

    def _record(self, index: int, config) -> None:
        """Записать, что реально ушло в транспорт (для приёмки system-prompt)."""
        record = {
            "pid": os.getpid(),
            "index": index,
            "model": getattr(config, "model", None),
            "messages": [dict(message) for message in getattr(config, "messages", [])],
            "tools": [
                (schema.get("function") or {}).get("name")
                for schema in (getattr(config, "tools", []) or [])
                if isinstance(schema, dict)
            ],
        }
        target = self.fixture / "requests.jsonl"
        with open(target, "a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")


def _context(fixture: Path) -> Context:
    """Контекст CLI: реальные пути/хранилища профиля, фейковый транспорт."""
    return Context(
        home=home_dir(),
        profile=profile_name(),
        env=os.environ,
        stdin=sys.stdin,
        stdout=sys.stdout,
        stderr=sys.stderr,
        config_loader=load_config,
        transport_factory=lambda *args, **kwargs: ScriptedTransport(fixture),
    )


def _cli_argv(mode: str, rest: list[str]) -> list[str]:
    """Аргументы настоящего CLI по режиму фейка."""
    if mode == "pause":
        return ["--json", "turn", PROMPT, "--gate"]
    if mode == "resume":
        return ["--json", "turns", "resume", rest[0]]
    if mode == "approve":
        return ["--json", "gates", "answer", rest[0]]
    if mode == "show":
        return ["--json", "turns", "show", rest[0]]
    if mode == "pending":
        return ["--json", "gates", "list", "--status", "pending"]
    if mode == "export":
        return ["--json", "runs", "export", rest[0], "--to", rest[1]]
    if mode == "runshow":
        return ["--json", "runs", "show", rest[0]]
    raise SystemExit(f"неизвестный режим: {mode}")


def _append(run_id: str, count: int) -> None:
    """Дописать события в журнал прогона из отдельного процесса."""
    home = home_dir()
    store = SessionStore(home)
    try:
        run_store = RunStore(home, store)
        seqs = [
            run_store.append(run_id, "probe", process=os.getpid(), index=index)
            for index in range(count)
        ]
    finally:
        store.close()
    print(json.dumps({"process": os.getpid(), "seqs": seqs}, ensure_ascii=False))


def run(argv: list[str]) -> int:
    if not argv:
        print("режим не задан", file=sys.stderr)
        return 2
    mode, rest = argv[0], argv[1:]
    if mode == "append":
        _append(rest[0], int(rest[1]))
        return 0
    return main(_cli_argv(mode, rest), context=_context(_fixture()))


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))