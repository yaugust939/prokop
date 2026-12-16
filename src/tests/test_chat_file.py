"""Тесты инструмента ``send_file`` (тулсет ``chat``) и контекста чата.

Проверяется: схема и идемпотентная регистрация; успешная отправка из
контекста чата; вне чата — ошибка; путь вне рабочей области / ``..`` / NUL /
каталог / нет файла / секретное имя / размер / длинная подпись — ошибки
`{"error": ...}` без вызова адаптера; неподдерживающий адаптер и исключение
адаптера — JSON-ошибка без исключения наружу; реальный ``MaxAdapter`` на
``MockTransport`` шлёт файл в ``chat_id`` группы (не в ``user_id``);
``GatewayRuntime`` привязывает контекст чата на время хода и сбрасывает его в
``finally``; тулсет ``chat`` доступен через ``toolsets.enabled`` и не входит в
тулбелт по умолчанию. Сеть не используется.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from prokop.config import Config
from prokop.gateway.adapters import ErrorCategory, SendResult
from prokop.gateway.addressing import AddressingPolicy
from prokop.gateway.auth import SenderGate
from prokop.gateway.chat_scope import (
    bind_chat_delivery,
    current_chat_delivery,
    reset_chat_delivery,
)
from prokop.gateway.events import Author, InboundEvent, Source
from prokop.gateway.max import MaxAdapter
from prokop.gateway.runtime import GatewayRuntime
from prokop.gateway.state import GatewayState
from prokop.tools import chat_file
from prokop.tools.chat_file import (
    CAPTION_MAX_LENGTH,
    SEND_FILE_SCHEMA,
    TOOL_NAME,
    TOOLSET,
    handle_send_file,
)
from prokop.tools.dispatcher import handle_function_call
from prokop.tools.registry import ToolRegistry, get_registry, reset_registry
from prokop.tools.toolsets import (
    DEFAULT_ENABLED,
    DEFAULT_TOOLSETS,
    TOOL_REGISTRARS,
    build_toolbelt,
    resolve_toolset,
)


@pytest.fixture()
def workspace(tmp_path, monkeypatch):
    root = tmp_path / "ws"
    root.mkdir()
    (root / "report.pdf").write_bytes(b"%PDF-1.4 data")
    (root / "sub").mkdir()
    (root / "sub" / "note.txt").write_text("hi", encoding="utf-8")
    monkeypatch.setenv("PROKOP_WORKSPACE", str(root))
    return root


def _payload(raw: str) -> dict:
    assert isinstance(raw, str)
    data = json.loads(raw)
    assert isinstance(data, dict)
    return data


class FakeChatAdapter:
    platform = "max"

    def __init__(self, result=None, error=None) -> None:
        self.calls: list[tuple[str, str, str | None]] = []
        self.result = result if result is not None else SendResult.success("m1")
        self.error = error

    async def send_media(self, chat_id: str, path: str, *, caption=None):
        self.calls.append((chat_id, path, caption))
        if self.error is not None:
            raise self.error
        return self.result


# --- схема и регистрация ----------------------------------------------------


def test_schema_and_registration_idempotent():
    assert TOOLSET == "chat"
    assert TOOL_NAME == "send_file"
    params = SEND_FILE_SCHEMA["parameters"]
    assert params["required"] == ["path"]
    props = params["properties"]
    assert props["path"]["type"] == "string"
    assert props["path"]["minLength"] == 1
    assert props["caption"]["type"] == "string"
    assert props["caption"]["default"] == ""
    assert props["caption"]["maxLength"] == CAPTION_MAX_LENGTH == 1024

    fresh = ToolRegistry()
    chat_file.register_tools(fresh)
    chat_file.register_tools(fresh)
    tool = fresh.get(TOOL_NAME)
    assert tool is not None
    assert tool.toolset == "chat"
    assert tool.is_async is True
    assert fresh.names() == [TOOL_NAME]

    reset_registry()
    chat_file.register_tools()
    assert get_registry().get(TOOL_NAME) is not None


# --- контекст чата ----------------------------------------------------------


def test_outside_chat_is_error(workspace):
    payload = _payload(asyncio.run(handle_send_file(path="report.pdf")))
    assert payload == {"error": "send_file доступен только в чате"}


def test_send_file_success_in_chat_scope(workspace):
    adapter = FakeChatAdapter()
    with bind_chat_delivery(adapter, "-100"):
        payload = _payload(
            asyncio.run(handle_send_file(path="report.pdf", caption="Отчёт"))
        )

    assert payload["ok"] is True
    assert payload["chat_id"] == "-100"
    assert payload["platform"] == "max"
    assert Path(payload["path"]) == (workspace / "report.pdf").resolve()
    assert adapter.calls == [
        ("-100", str((workspace / "report.pdf").resolve()), "Отчёт")
    ]


def test_nested_relative_and_absolute_path_inside_workspace(workspace):
    adapter = FakeChatAdapter()
    with bind_chat_delivery(adapter, "100"):
        nested = _payload(asyncio.run(handle_send_file(path="sub/note.txt")))
        absolute = _payload(
            asyncio.run(handle_send_file(path=str(workspace / "report.pdf")))
        )

    assert nested["ok"] is True
    assert absolute["ok"] is True
    assert len(adapter.calls) == 2


def test_binding_reset_restores_previous_context():
    first = FakeChatAdapter()
    second = FakeChatAdapter()
    assert current_chat_delivery() is None
    binding = bind_chat_delivery(first, "100")
    try:
        assert current_chat_delivery().chat_id == "100"
        with bind_chat_delivery(second, "200"):
            assert current_chat_delivery().chat_id == "200"
        assert current_chat_delivery().chat_id == "100"
    finally:
        reset_chat_delivery(binding)
    assert current_chat_delivery() is None


# --- ограничения пути и файла -----------------------------------------------


@pytest.mark.parametrize(
    "bad",
    ["../escape.pdf", "sub/../report.pdf", "sub", "missing.pdf", ""],
)
def test_bad_paths_are_errors_without_adapter_call(workspace, bad):
    adapter = FakeChatAdapter()
    with bind_chat_delivery(adapter, "100"):
        payload = _payload(asyncio.run(handle_send_file(path=bad)))
    assert "error" in payload
    assert adapter.calls == []


def test_path_outside_workspace_absolute_is_error(workspace, tmp_path):
    outside = tmp_path / "outside.pdf"
    outside.write_bytes(b"data")
    adapter = FakeChatAdapter()
    with bind_chat_delivery(adapter, "100"):
        payload = _payload(asyncio.run(handle_send_file(path=str(outside))))
    assert "вне рабочей области" in payload["error"]
    assert adapter.calls == []


def test_nul_in_path_is_error(workspace):
    adapter = FakeChatAdapter()
    with bind_chat_delivery(adapter, "100"):
        payload = _payload(
            asyncio.run(handle_send_file(path="report.pdf\x00.txt"))
        )
    assert "вне рабочей области" in payload["error"]
    assert adapter.calls == []


@pytest.mark.parametrize(
    "name",
    [".env", ".env.local", "id_rsa", "id_ed25519", "credentials", "auth.json", "kubeconfig", "api_secret.txt"],
)
def test_secret_names_are_refused(workspace, name):
    (workspace / name).write_text("secret", encoding="utf-8")
    adapter = FakeChatAdapter()
    with bind_chat_delivery(adapter, "100"):
        payload = _payload(asyncio.run(handle_send_file(path=name)))
    assert "секрет" in payload["error"].lower()
    assert adapter.calls == []


def test_too_large_file_is_refused(workspace, monkeypatch):
    (workspace / "big.bin").write_bytes(b"x" * 64)
    monkeypatch.setattr(chat_file, "MAX_FILE_BYTES", 10)
    adapter = FakeChatAdapter()
    with bind_chat_delivery(adapter, "100"):
        payload = _payload(asyncio.run(handle_send_file(path="big.bin")))
    assert "больше 50 МБ" in payload["error"]
    assert adapter.calls == []


def test_long_caption_is_refused(workspace):
    adapter = FakeChatAdapter()
    with bind_chat_delivery(adapter, "100"):
        payload = _payload(
            asyncio.run(
                handle_send_file(path="report.pdf", caption="x" * (CAPTION_MAX_LENGTH + 1))
            )
        )
    assert "подпись" in payload["error"]
    assert adapter.calls == []


def test_unsupported_adapter_result_is_error(workspace):
    adapter = FakeChatAdapter(result=SendResult.failure(ErrorCategory.UNSUPPORTED))
    with bind_chat_delivery(adapter, "100"):
        payload = _payload(asyncio.run(handle_send_file(path="report.pdf")))
    assert "не поддерживает" in payload["error"]


def test_adapter_exception_returns_error_json(workspace):
    adapter = FakeChatAdapter(error=RuntimeError("boom"))
    with bind_chat_delivery(adapter, "100"):
        payload = _payload(asyncio.run(handle_send_file(path="report.pdf")))
    assert payload["error"]
    assert "boom" not in payload["error"]


def test_adapter_failure_result_is_error(workspace):
    adapter = FakeChatAdapter(
        result=SendResult.failure(ErrorCategory.AUTH, detail="unauthorized")
    )
    with bind_chat_delivery(adapter, "100"):
        payload = _payload(asyncio.run(handle_send_file(path="report.pdf")))
    assert "не удалось отправить файл" in payload["error"]
    assert "auth" in payload["error"]


# --- реальный MAX-адаптер на MockTransport ----------------------------------


def test_real_max_adapter_sends_file_to_group_chat_id(workspace):
    file_path = workspace / "report.pdf"
    requests: list[httpx.Request] = []

    def responder(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        url = str(request.url)
        if "/uploads" in url:
            return httpx.Response(
                200,
                json={"url": "https://upload.example/media", "token": "up-tok"},
            )
        if url.startswith("https://upload.example/"):
            return httpx.Response(200, json={"token": "up-tok"})
        return httpx.Response(200, json={"message": {"body": {"mid": "media-1"}}})

    adapter = MaxAdapter(
        "test-token",
        client=httpx.AsyncClient(transport=httpx.MockTransport(responder)),
    )
    with bind_chat_delivery(adapter, "-100"):
        payload = _payload(
            asyncio.run(handle_send_file(path="report.pdf", caption="Отчёт"))
        )

    assert payload["ok"] is True
    assert payload["path"] == str(file_path.resolve())
    assert payload["chat_id"] == "-100"
    assert payload["platform"] == "max"

    message_request = requests[-1]
    assert message_request.url.params["chat_id"] == "-100"
    assert "user_id" not in message_request.url.params
    body = json.loads(message_request.content.decode("utf-8"))
    attachment = body["attachments"][0]
    assert attachment["type"] == "file"
    assert attachment["payload"]["token"] == "up-tok"
    assert attachment["text"] == "Отчёт"


# --- рантайм: контекст привязывается на время хода и сбрасывается ----------


class RuntimeAdapter:
    platform = "max"
    retry_safe = False

    def __init__(self, events: list[InboundEvent]) -> None:
        self.batches = [events]
        self.cursor = None
        self.sent: list[tuple[str, str]] = []
        self.sent_kwargs: list[dict] = []
        self.media_calls: list[tuple[str, str, str | None]] = []

    async def connect(self) -> None:
        return None

    async def disconnect(self) -> None:
        return None

    async def get_updates(self, timeout: int = 25):
        return self.batches.pop(0) if self.batches else []

    def normalize(self, update):
        return update

    def set_cursor(self, cursor) -> bool:
        self.cursor = cursor
        return True

    async def send_text(self, chat_id, text, *, reply_to=None, event_id=None, thread_id=None):
        self.sent.append((chat_id, text))
        self.sent_kwargs.append(
            {"reply_to": reply_to, "event_id": event_id, "thread_id": thread_id}
        )
        return SendResult.success("1")

    async def set_typing(self, chat_id, *, action="typing") -> None:
        return None

    async def send_media(self, chat_id, path, *, caption=None):
        self.media_calls.append((chat_id, path, caption))
        return SendResult.success("m1")


def _group_event() -> InboundEvent:
    return InboundEvent(
        text="отправь отчёт",
        author=Author("u1", "Иван"),
        source=Source(platform="max", chat_type="group", chat_id="-100"),
        event_id="e1",
        mentions_bot=True,
        message_id="mid-1",
    )


def test_runtime_binds_chat_scope_for_tool_call(workspace):
    reset_registry()
    chat_file.register_tools()
    adapter = RuntimeAdapter([_group_event()])
    results: list[str] = []

    async def turn(session: str, text: str) -> str:
        raw = await handle_function_call(
            "send_file", {"path": "report.pdf", "caption": "Отчёт"}
        )
        results.append(raw)
        return "отправлено"

    runtime = GatewayRuntime(
        [adapter],
        run_turn=turn,
        state=GatewayState(),
        authorizer=SenderGate(allow_all=True),
        addressing=AddressingPolicy(require_mention=False),
    )
    asyncio.run(runtime.run(once=True))

    payload = _payload(results[0])
    assert payload["ok"] is True
    assert payload["chat_id"] == "-100"
    assert payload["platform"] == "max"
    assert adapter.media_calls == [
        ("-100", str((workspace / "report.pdf").resolve()), "Отчёт")
    ]
    assert current_chat_delivery() is None


def test_runtime_resets_chat_scope_after_turn_error(workspace):
    adapter = RuntimeAdapter([_group_event()])

    async def turn(session: str, text: str) -> str:
        assert current_chat_delivery() is not None
        raise RuntimeError("сбой хода")

    runtime = GatewayRuntime(
        [adapter],
        run_turn=turn,
        state=GatewayState(),
        authorizer=SenderGate(allow_all=True),
        addressing=AddressingPolicy(require_mention=False),
    )
    asyncio.run(runtime.run(once=True))

    assert current_chat_delivery() is None
    assert runtime.stats.get("turn_errors") == 1


# --- тулсет chat ------------------------------------------------------------


def test_chat_toolset_registered_but_not_default():
    assert "chat" not in DEFAULT_ENABLED
    toolset = DEFAULT_TOOLSETS["chat"]
    assert toolset.name == "chat"
    assert toolset.tools == ["send_file"]
    assert toolset.includes == ["core"]

    modules = [module for module, _func in TOOL_REGISTRARS]
    assert "prokop.tools.chat_file" in modules
    assert modules.index("prokop.tools.chat_file") < modules.index("prokop.subagents.tool")

    names = resolve_toolset("chat")
    assert "send_file" in names
    assert "skills_list" in names

    _, schemas = build_toolbelt(Config())
    assert [schema["function"]["name"] for schema in schemas] == [
        "skills_list",
        "skill_view",
        "skill_manage",
    ]

    config = Config.from_dict({"toolsets": {"enabled": ["core", "chat"]}})
    _, schemas = build_toolbelt(config)
    assert "send_file" in [schema["function"]["name"] for schema in schemas]
