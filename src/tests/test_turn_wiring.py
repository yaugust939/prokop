"""Тесты подключения памяти и инструментов к ходу (M-1).

Проверяется фактическое поведение `run_turn_once`: схемы инструментов памяти и
навыков попадают в ход, системный промпт остаётся байт-стабильным на
последовательных ходах, а сбой провайдера памяти не роняет ход.
"""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
from typing import Any, Optional

import pytest

from prokop.cli import commands
from prokop.cli.commands import Context, Result
from prokop.config import Config
from prokop.loop.system_prompt import prompt_hash
from prokop.loop.turn import AgentTurn
from prokop.memory.manager import MemoryManager
from prokop.memory.provider import MemoryProvider
from prokop.providers.profile import ProviderProfile
from prokop.tools.dispatcher import handle_function_call
from prokop.tools.registry import get_registry, reset_registry
from prokop.transport.base import ModelResponse, ModelTransport, TransportConfig

PROFILE = ProviderProfile(name="fake")

SKILL_TEXT = """---
name: turn-skill
description: Навык, созданный внутри хода.
---
# Ход
Создан инструментом skill_manage.
"""


class EchoTransport(ModelTransport):
    """Транспорт-заглушка: один детерминированный ответ без сети."""

    def __init__(self) -> None:
        super().__init__(PROFILE)
        self.closed = False
        self.calls = 0

    async def call(self, config: TransportConfig) -> ModelResponse:
        self.calls += 1
        return ModelResponse(content="ответ")

    async def close(self) -> None:
        self.closed = True


class CapturingTurn:
    """Фейковый цикл хода: запоминает переданные зависимости."""

    last_kwargs: Optional[dict[str, Any]] = None

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        CapturingTurn.last_kwargs = kwargs

    async def run(self, prompt: str) -> Any:
        return Result(data={}, text=f"эхо: {prompt}")


class ExplodingProvider(MemoryProvider):
    """Провайдер памяти, падающий на всех операциях."""

    name = "exploding"

    async def prefetch(self, query: str) -> str:
        raise RuntimeError("prefetch упал")

    async def sync_turn(self, user_message: str, assistant_message: str, messages: list[dict[str, Any]]) -> None:
        raise RuntimeError("sync_turn упал")


@pytest.fixture(autouse=True)
def _fresh_registry():
    """Каждый тест начинает с чистого реестра инструментов."""
    reset_registry()
    yield
    reset_registry()


def make_ctx(tmp_path: Path, *, config: Optional[Config] = None, **overrides: Any) -> Context:
    cfg = config or Config()

    def loader(home: Path) -> Config:
        return cfg

    ctx = Context(
        home=tmp_path / "home",
        profile="test",
        env={},
        stdin=io.StringIO(""),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        config_loader=loader,
        transport_factory=lambda *a, **kw: EchoTransport(),
        turn_factory=CapturingTurn,
    )
    for name, value in overrides.items():
        setattr(ctx, name, value)
    return ctx


def turn_schemas(ctx: Context, prompt: str = "привет") -> dict[str, dict[str, Any]]:
    """Выполнить ход через CLI-обвязку и вернуть схемы, переданные циклу."""
    asyncio.run(commands.run_turn_once(ctx, PROFILE, "ключ", "fake-model", prompt))
    kwargs = CapturingTurn.last_kwargs or {}
    return {s["function"]["name"]: s for s in kwargs.get("tool_schemas") or []}


# --- (а) схемы хода -------------------------------------------------------


def test_turn_schemas_include_memory_tools(tmp_path):
    schemas = turn_schemas(make_ctx(tmp_path))
    assert {"memory_save", "memory_search", "memory_forget"} <= set(schemas)


def test_turn_schemas_include_skill_tools(tmp_path):
    schemas = turn_schemas(make_ctx(tmp_path))
    assert {"skills_list", "skill_view", "skill_manage"} <= set(schemas)


def test_turn_passes_registry_and_memory(tmp_path):
    ctx = make_ctx(tmp_path)
    asyncio.run(commands.run_turn_once(ctx, PROFILE, "ключ", "fake-model", "привет"))
    kwargs = CapturingTurn.last_kwargs or {}
    assert kwargs.get("memory") is not None
    registry = kwargs.get("tool_registry")
    assert registry is not None
    assert registry.get("skills_list") is not None


def test_turn_memory_gets_file_provider(tmp_path):
    ctx = make_ctx(tmp_path)
    asyncio.run(commands.run_turn_once(ctx, PROFILE, "ключ", "fake-model", "привет"))
    manager = (CapturingTurn.last_kwargs or {}).get("memory")
    assert manager is not None
    assert manager.external is not None
    assert manager.external.name == "file"


def test_turn_with_builtin_memory_has_no_external_provider(tmp_path):
    config = Config()
    config.memory.provider = "builtin"
    ctx = make_ctx(tmp_path, config=config)
    asyncio.run(commands.run_turn_once(ctx, PROFILE, "ключ", "fake-model", "привет"))
    manager = (CapturingTurn.last_kwargs or {}).get("memory")
    assert manager is not None
    assert manager.external is None


# --- (б) стабильность системного промпта ---------------------------------


def _run_agent_turn(manager: Optional[MemoryManager], prompt: str) -> AgentTurn:
    async def scenario() -> AgentTurn:
        turn = AgentTurn(
            transport=EchoTransport(),
            memory=manager,
            model="fake-model",
            provider="fake",
            identity="Тестовая идентичность",
        )
        try:
            await turn.run(prompt)
        finally:
            if manager is not None:
                await manager.shutdown()
        return turn

    return asyncio.run(scenario())


def test_system_prompt_hash_stable_across_turns(tmp_path):
    config = Config()  # память включена по умолчанию (файловый провайдер)
    first_manager = commands.build_manager(config, tmp_path)
    first = _run_agent_turn(first_manager, "первый ход")

    second_manager = commands.build_manager(config, tmp_path)
    second = _run_agent_turn(second_manager, "второй ход")

    h1 = prompt_hash(first.system_prompt_state.content or "")
    h2 = prompt_hash(second.system_prompt_state.content or "")
    assert h1 == h2


def test_system_prompt_hash_stable_after_memory_save(tmp_path):
    config = Config()
    manager = commands.build_manager(config, tmp_path)
    first = _run_agent_turn(manager, "ход до сохранения")

    # Сохраняем факт прямо через провайдер: в системный промпт он попасть не должен.
    asyncio.run(manager.external.handle_tool_call("memory_save", {"key": "стек", "value": "Python"}))

    again = commands.build_manager(config, tmp_path)
    second = _run_agent_turn(again, "ход про стек")

    assert prompt_hash(first.system_prompt_state.content or "") == prompt_hash(
        second.system_prompt_state.content or ""
    )
    assert "память" not in (second.system_prompt_state.content or "").lower()


def test_memory_context_goes_to_user_message(tmp_path):
    config = Config()
    manager = commands.build_manager(config, tmp_path)
    asyncio.run(
        manager.external.handle_tool_call("memory_save", {"key": "город", "value": "Москва"})
    )

    turn = _run_agent_turn(manager, "какой город")
    user_message = turn.messages[0].content or ""
    assert "Москва" in user_message
    assert "Москва" not in (turn.system_prompt_state.content or "")


def test_index_mode_injects_fact_only_into_user_message(tmp_path):
    """Индексный режим: факт приходит из memory.db и только в user-сообщение."""
    config = Config()
    manager = commands.build_manager(config, tmp_path)
    provider = manager.external
    assert provider.retrieval == "index"
    asyncio.run(
        provider.handle_tool_call("memory_save", {"key": "город", "value": "Москва"})
    )
    assert (tmp_path / "memory" / "memory.db").exists(), "индекс не создан"

    turn = _run_agent_turn(manager, "какой город")
    user_message = turn.messages[0].content or ""
    prompt = turn.system_prompt_state.content or ""
    assert "Москва" in user_message
    assert "Москва" not in prompt
    assert "память" not in prompt.lower()


def test_prompt_hash_stable_in_index_mode(tmp_path):
    """Два хода и сохранение факта в индексном режиме не меняют sha256 промпта."""
    config = Config()
    first = _run_agent_turn(commands.build_manager(config, tmp_path), "первый ход")

    manager = commands.build_manager(config, tmp_path)
    assert manager.external.retrieval == "index"
    asyncio.run(
        manager.external.handle_tool_call("memory_save", {"key": "стек", "value": "Python"})
    )
    asyncio.run(manager.shutdown())
    assert (tmp_path / "memory" / "memory.db").exists()

    second = _run_agent_turn(commands.build_manager(config, tmp_path), "ход про стек")
    assert prompt_hash(first.system_prompt_state.content or "") == prompt_hash(
        second.system_prompt_state.content or ""
    )



# --- (в) отказоустойчивость ------------------------------------------------


def test_exploding_memory_provider_does_not_break_turn(tmp_path):
    manager = MemoryManager()
    manager.set_external(ExplodingProvider())

    turn = _run_agent_turn(manager, "привет")
    assert turn.messages[-1].content == "ответ"
    assert turn.system_prompt_state.content


def test_turn_survives_broken_memory_build(tmp_path, monkeypatch):
    def boom(config: Config, home: Path) -> MemoryManager:
        raise RuntimeError("память недоступна")

    monkeypatch.setattr(commands, "build_manager", boom)
    ctx = make_ctx(tmp_path)
    asyncio.run(commands.run_turn_once(ctx, PROFILE, "ключ", "fake-model", "привет"))
    kwargs = CapturingTurn.last_kwargs or {}
    assert kwargs.get("memory") is None
    # Инструменты навыков при этом остаются доступными.
    assert kwargs.get("tool_registry") is not None


def test_turn_survives_broken_toolbelt(tmp_path, monkeypatch):
    def boom(config: Config):
        raise RuntimeError("реестр недоступен")

    monkeypatch.setattr(commands, "build_toolbelt", boom)
    ctx = make_ctx(tmp_path)
    asyncio.run(commands.run_turn_once(ctx, PROFILE, "ключ", "fake-model", "привет"))
    kwargs = CapturingTurn.last_kwargs or {}
    assert kwargs.get("tool_registry") is None
    # Схемы памяти добавляются из менеджера и не зависят от реестра.
    names = {s["function"]["name"] for s in kwargs.get("tool_schemas") or []}
    assert "memory_save" in names


# --- M3: границы наборов не только в схемах -------------------------------


def _registry_after_turn(ctx: Context) -> Any:
    asyncio.run(commands.run_turn_once(ctx, PROFILE, "ключ", "fake-model", "привет"))
    return (CapturingTurn.last_kwargs or {}).get("tool_registry")


def test_disabled_toolsets_are_not_executable(tmp_path):
    """Инструмент отключённого набора отсутствует в реестре хода и не исполняется."""
    registry = _registry_after_turn(make_ctx(tmp_path))  # enabled пусто → core
    assert registry.get("skills_list") is not None
    assert registry.get("computer_use") is None
    assert registry.get("checkpoint") is None

    for name in ("computer_use", "checkpoint"):
        payload = json.loads(
            asyncio.run(handle_function_call(name, {"action": "list"}, registry=registry))
        )
        assert "error" in payload, name
        assert "неизвестный инструмент" in payload["error"]


def test_enabled_toolset_is_executable(tmp_path):
    """Явно включённый набор попадает в реестр хода; ядро при этом не включено."""
    config = Config()
    config.toolsets.enabled = ["checkpoints"]
    registry = _registry_after_turn(make_ctx(tmp_path, config=config))
    assert registry.get("checkpoint") is not None
    assert registry.get("skills_list") is None


def test_computer_use_has_no_effect_when_gui_disabled(tmp_path, monkeypatch):
    """computer_use при выключенном `gui` не вызывается и не даёт побочных эффектов."""
    commands.build_toolbelt(Config())  # гарантировать регистрацию инструментов
    tool = get_registry().get("computer_use")
    calls: list[dict[str, Any]] = []
    if tool is not None:
        monkeypatch.setattr(tool, "handler", lambda **kwargs: calls.append(kwargs) or "{}")

    registry = _registry_after_turn(make_ctx(tmp_path))
    payload = json.loads(
        asyncio.run(handle_function_call("computer_use", {"action": "screenshot"}, registry=registry))
    )
    assert "error" in payload
    assert calls == []


# --- minors ---------------------------------------------------------------


def test_memory_shutdown_runs_when_transport_fails(tmp_path, monkeypatch):
    """Сбой транспорта не отменяет остановку памяти (finally снаружи)."""
    stopped: list[bool] = []
    original = MemoryManager.shutdown

    async def spy(self: MemoryManager) -> None:
        stopped.append(True)
        await original(self)

    monkeypatch.setattr(MemoryManager, "shutdown", spy)

    def broken_transport(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("транспорт недоступен")

    ctx = make_ctx(tmp_path, transport_factory=broken_transport)
    with pytest.raises(RuntimeError):
        asyncio.run(commands.run_turn_once(ctx, PROFILE, "ключ", "fake-model", "привет"))
    assert stopped == [True]


def test_skill_tools_use_turn_home(tmp_path):
    """Корень навыков берётся из контекста хода, а не из home_dir() процесса."""
    seen: dict[str, Any] = {}

    class SkillCreatingTurn:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

        async def run(self, prompt: str) -> Result:
            handler = self.kwargs["tool_registry"].get("skill_manage").handler
            seen["payload"] = handler(action="create", name="turn-skill", content=SKILL_TEXT)
            return Result(data={}, text="ок")

    ctx = make_ctx(tmp_path, turn_factory=SkillCreatingTurn)
    asyncio.run(commands.run_turn_once(ctx, PROFILE, "ключ", "fake-model", "привет"))

    assert json.loads(seen["payload"])["ok"] is True
    created = tmp_path / "home" / "skills" / "turn-skill" / "SKILL.md"
    assert created.exists()
    # Созданный агентом навык помечен origin: agent (иначе куратор его не видит),
    # остальное содержимое и тело сохранены.
    text = created.read_text(encoding="utf-8")
    assert "origin: agent" in text
    assert "Создан инструментом skill_manage." in text
    assert "name: turn-skill" in text


def test_skill_root_bound_during_toolbelt_build(tmp_path, monkeypatch):
    """Корень хода привязан уже на сборке наборов: это видно по `_available()`.

    Spy фиксирует `skills_root()` в момент проверки доступности инструментов —
    он обязан указывать в `ctx.home`, а не в процессный `home_dir()`.
    """
    import prokop.skills.tools as skills_tools

    turn_only = tmp_path / "home" / "skills" / "turn-only"
    turn_only.mkdir(parents=True)
    (turn_only / "SKILL.md").write_text(
        "---\nname: turn-only\ndescription: Навык только этого профиля.\n---\n# Ход\n",
        encoding="utf-8",
    )

    roots_seen: list[Path] = []
    original_available = skills_tools._available

    def spy() -> bool:
        roots_seen.append(skills_tools.skills_root())
        return original_available()

    monkeypatch.setattr(skills_tools, "_available", spy)

    seen: dict[str, Any] = {}

    class ListingTurn:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

        async def run(self, prompt: str) -> Result:
            seen["schemas"] = [
                schema["function"]["name"] for schema in self.kwargs["tool_schemas"]
            ]
            seen["listed"] = self.kwargs["tool_registry"].get("skills_list").handler()
            return Result(data={}, text="ок")

    ctx = make_ctx(tmp_path, turn_factory=ListingTurn)
    asyncio.run(commands.run_turn_once(ctx, PROFILE, "ключ", "fake-model", "привет"))

    expected_root = tmp_path / "home" / "skills"
    assert roots_seen, "check_fn навыков не вызывался при сборке наборов"
    assert all(root == expected_root for root in roots_seen), roots_seen

    assert {"skills_list", "skill_view", "skill_manage"} <= set(seen["schemas"])
    names = {item["name"] for item in json.loads(seen["listed"])}
    assert "turn-only" in names, "skills_list читает не корень хода"


def test_turn_digest_has_session_id(tmp_path):
    """Ход инициализирует память session_id: дайджест не пишется с session=null."""
    ctx = make_ctx(tmp_path, turn_factory=AgentTurn)
    asyncio.run(commands.run_turn_once(ctx, PROFILE, "ключ", "fake-model", "привет"))

    memory_file = tmp_path / "home" / "memory" / "memory.jsonl"
    records = [
        json.loads(line)
        for line in memory_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    turns = [record for record in records if record.get("kind") == "turn"]
    assert turns, "дайджест хода не записан"
    assert turns[-1].get("session"), "у дайджеста нет session"



class _Tariffs:
    """?????? ???????: 1000 ?????? ?? 1k ??????? (??????? ???)."""

    input_per_1k = 1000.0
    output_per_1k = 1000.0


class CostlyTransport(ModelTransport):
    """?????? ????? ? ??????? tool-call, ?????? ? ????????? ?????."""

    def __init__(self) -> None:
        super().__init__(PROFILE)
        self.calls = 0

    async def call(self, config: TransportConfig) -> ModelResponse:
        self.calls += 1
        if self.calls == 1:
            return ModelResponse(
                content=None,
                tool_calls=[
                    {"id": "c1", "name": "missing_tool", "arguments": {}}
                ],
                tokens_in=1000,
                tokens_out=1000,
            )
        return ModelResponse(content="??????")

    async def close(self) -> None:
        return None


def test_run_turn_stops_by_cost_budget_from_access(tmp_path):
    """?????? ? ?????? ?? ???????: ?????? ????? ?????????? ?? ???????."""
    from prokop.loop.budgets import Budgets

    spent: list[Budgets] = []

    def budget_provider() -> Budgets:
        budget = Budgets(cost_budget=0.5)
        spent.append(budget)
        return budget

    ctx = make_ctx(
        tmp_path,
        turn_factory=AgentTurn,
        transport_factory=lambda *args, **kwargs: CostlyTransport(),
        budget_provider=budget_provider,
        pricing_provider=lambda: _Tariffs(),
    )

    result = asyncio.run(
        commands.run_turn_once(ctx, PROFILE, "????", "fake-model", "??????")
    )

    assert result.api_calls == 1
    assert spent and spent[0].cost_exceeded()


def test_run_turn_without_pricing_counts_zero(tmp_path):
    """??? ??????? ????????????? 0.0: ?????? ?? ??????? ?? ???????? ???."""
    from prokop.loop.budgets import Budgets

    def budget_provider() -> Budgets:
        return Budgets(cost_budget=0.5)

    ctx = make_ctx(
        tmp_path,
        turn_factory=AgentTurn,
        transport_factory=lambda *args, **kwargs: CostlyTransport(),
        budget_provider=budget_provider,
    )

    result = asyncio.run(
        commands.run_turn_once(ctx, PROFILE, "????", "fake-model", "??????")
    )

    assert result.api_calls == 2
    assert result.final_response == "??????"


# --- M-3: learning loop в обвязке хода -------------------------------------


class _LearningTurnResult:
    """Результат фейкового хода с историей для learning loop."""

    def __init__(self, messages: list[Any], api_calls: int = 6) -> None:
        self.messages = messages
        self.api_calls = api_calls
        self.final_response = "готово"
        self.failed = False


class LearningTurn:
    """Фейковый цикл: возвращает заранее собранную историю."""

    messages: list[Any] = []

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        LearningTurn.last_kwargs = kwargs

    async def run(self, prompt: str) -> _LearningTurnResult:
        return _LearningTurnResult(list(self.messages), api_calls=6)

    last_kwargs: Optional[dict[str, Any]] = None


def test_turn_passes_learning_hook_by_default(tmp_path):
    ctx = make_ctx(tmp_path, turn_factory=LearningTurn)
    asyncio.run(commands.run_turn_once(ctx, PROFILE, "ключ", "fake-model", "привет"))
    hook = (LearningTurn.last_kwargs or {}).get("learning")
    assert hook is not None
    assert hook.max_candidates_per_day == 3


def test_turn_learning_disabled_passes_no_hook(tmp_path):
    config = Config()
    config.learning.enabled = False
    ctx = make_ctx(tmp_path, config=config, turn_factory=LearningTurn)
    asyncio.run(commands.run_turn_once(ctx, PROFILE, "ключ", "fake-model", "привет"))
    assert "learning" not in (LearningTurn.last_kwargs or {})


def test_run_turn_collects_candidate_without_publishing(tmp_path):
    from prokop.learning.candidate import candidates_dir, skills_root
    from prokop.loop.messages import Message

    LearningTurn.messages = [
        Message(role="user", content="задача"),
        *[Message(role="assistant", content=None) for _ in range(5)],
        *[
            Message(role="tool", content='{"ok": true}', tool_call_id=f"c{i}", tool_name="read")
            for i in range(8)
        ],
        Message(role="assistant", content="готово"),
    ]
    try:
        ctx = make_ctx(tmp_path, turn_factory=LearningTurn)
        asyncio.run(commands.run_turn_once(ctx, PROFILE, "ключ", "fake-model", "привет"))
    finally:
        LearningTurn.messages = []

    assert len(list(candidates_dir(tmp_path / "home").glob("*.json"))) == 1
    root = skills_root(tmp_path / "home")
    assert (list(root.rglob("SKILL.md")) if root.exists() else []) == []


class FailingLearningTurn(LearningTurn):
    """Цикл-заглушка, завершившийся ошибкой (result.failed)."""

    async def run(self, prompt: str) -> _LearningTurnResult:
        result = await super().run(prompt)
        result.failed = True
        return result


def test_failed_turn_does_not_collect_candidate(tmp_path):
    """Провальный ход не создаёт кандидата и не тратит суточный лимит."""
    from prokop.learning.candidate import candidates_dir, read_state
    from prokop.loop.messages import Message

    LearningTurn.messages = [
        Message(role="user", content="задача"),
        *[Message(role="assistant", content=None) for _ in range(5)],
        *[
            Message(role="tool", content='{"ok": true}', tool_call_id=f"c{i}", tool_name="read")
            for i in range(8)
        ],
        Message(role="assistant", content="готово"),
    ]
    try:
        ctx = make_ctx(tmp_path, turn_factory=FailingLearningTurn)
        result = asyncio.run(
            commands.run_turn_once(ctx, PROFILE, "ключ", "fake-model", "привет")
        )
    finally:
        LearningTurn.messages = []

    assert result.failed is True
    directory = candidates_dir(tmp_path / "home")
    assert (list(directory.glob("*.json")) if directory.exists() else []) == []
    assert read_state(tmp_path / "home")["created"] == 0


def test_run_turn_survives_broken_learning_collection(tmp_path, monkeypatch):
    def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("learning недоступен")

    monkeypatch.setattr(commands, "collect_turn_candidate", boom)
    ctx = make_ctx(tmp_path, turn_factory=AgentTurn)
    result = asyncio.run(
        commands.run_turn_once(ctx, PROFILE, "ключ", "fake-model", "привет")
    )
    assert result.completed is True
    assert result.final_response == "ответ"


def test_turn_learning_disabled_writes_nothing(tmp_path):
    from prokop.learning.candidate import learning_dir
    from prokop.loop.messages import Message

    config = Config()
    config.learning.enabled = False
    LearningTurn.messages = [
        Message(role="user", content="задача"),
        *[Message(role="assistant", content=None) for _ in range(5)],
        *[
            Message(role="tool", content='{"ok": true}', tool_call_id=f"c{i}", tool_name="read")
            for i in range(8)
        ],
    ]
    try:
        ctx = make_ctx(tmp_path, config=config, turn_factory=LearningTurn)
        asyncio.run(commands.run_turn_once(ctx, PROFILE, "ключ", "fake-model", "привет"))
    finally:
        LearningTurn.messages = []

    assert not learning_dir(tmp_path / "home").exists()
