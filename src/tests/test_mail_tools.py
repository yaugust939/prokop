"""Тесты инструментов набора ``mail``: схемы, обработчики, ошибки, конфиг.

Сеть не используется: сервис подменяется ``configure_mail_tools(service=...)``
или фейковыми фабриками IMAP/SMTP; ``load_mail_config`` проверяется через
override и YAML профиля.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import subprocess
import sys
import threading
from email.header import Header
from pathlib import Path

import pytest

from prokop.config import ConfigError
from prokop.mail import tools as mail_tools
from prokop.mail.config import MailConfig, MailUsageError, MailRuntimeError
from prokop.tools.registry import ToolRegistry, get_registry

TOOL_NAMES = [
    "mail_accounts",
    "mail_folders",
    "mail_list",
    "mail_search",
    "mail_read",
    "mail_attachments",
    "mail_flag",
    "mail_move",
    "mail_send",
]


def run(coro):
    return asyncio.run(coro)


def parse(text: str) -> dict:
    return json.loads(text)


@pytest.fixture(autouse=True)
def reset_runtime():
    mail_tools.reset_mail_tools()
    prokop_logger = logging.getLogger("prokop")
    previous_level = prokop_logger.level
    previous_propagate = prokop_logger.propagate
    prokop_logger.setLevel(logging.DEBUG)
    prokop_logger.propagate = True
    yield
    prokop_logger.setLevel(previous_level)
    prokop_logger.propagate = previous_propagate
    mail_tools.reset_mail_tools()


class FakeService:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.thread_ids: list[int] = []
        self.error: Exception | None = None
        self.responses: dict[str, dict] = {}

    def _record(self, name: str, kwargs: dict) -> dict:
        self.calls.append((name, kwargs))
        self.thread_ids.append(threading.get_ident())
        if self.error is not None:
            raise self.error
        return self.responses.get(name, {"ok": True, "tool": name})

    def accounts(self) -> dict:
        return self._record("accounts", {})

    def folders(self, account=None) -> dict:
        return self._record("folders", {"account": account})

    def list_messages(self, account=None, folder="INBOX", limit=None, unread_only=False) -> dict:
        return self._record(
            "list_messages",
            {
                "account": account,
                "folder": folder,
                "limit": limit,
                "unread_only": unread_only,
            },
        )

    def search(
        self,
        account=None,
        folder="INBOX",
        text=None,
        from_=None,
        to=None,
        subject=None,
        since=None,
        before=None,
        unread=False,
        flagged=False,
        limit=None,
    ) -> dict:
        return self._record(
            "search",
            {
                "account": account,
                "folder": folder,
                "text": text,
                "from_": from_,
                "to": to,
                "subject": subject,
                "since": since,
                "before": before,
                "unread": unread,
                "flagged": flagged,
                "limit": limit,
            },
        )

    def read(self, uid, folder="INBOX", account=None, max_chars=None) -> dict:
        return self._record(
            "read",
            {"uid": uid, "folder": folder, "account": account, "max_chars": max_chars},
        )

    def attachments(self, uid, folder="INBOX", dest=".", account=None) -> dict:
        return self._record(
            "attachments",
            {"uid": uid, "folder": folder, "dest": dest, "account": account},
        )

    def flag(self, uid, flag, folder="INBOX", account=None) -> dict:
        return self._record(
            "flag",
            {"uid": uid, "flag": flag, "folder": folder, "account": account},
        )

    def move(self, uid, target, folder="INBOX", account=None) -> dict:
        return self._record(
            "move",
            {"uid": uid, "target": target, "folder": folder, "account": account},
        )

    def send(
        self,
        to,
        subject,
        text,
        cc="",
        bcc="",
        reply_to_uid=None,
        folder="INBOX",
        attachments=None,
        account=None,
    ) -> dict:
        return self._record(
            "send",
            {
                "to": to,
                "subject": subject,
                "text": text,
                "cc": cc,
                "bcc": bcc,
                "reply_to_uid": reply_to_uid,
                "folder": folder,
                "attachments": attachments,
                "account": account,
            },
        )


# ── регистрация и схемы ─────────────────────────────────────────────────────


def _check_types(node, path="schema"):
    if isinstance(node, dict):
        if "type" in node:
            assert not isinstance(node["type"], list), f"{path}.type — массив"
        if path.endswith("parameters"):
            assert node.get("type") == "object"
            assert "additionalProperties" not in node
            assert isinstance(node.get("properties"), dict)
            assert isinstance(node.get("required"), list)
        for key, value in node.items():
            _check_types(value, f"{path}.{key}")
    elif isinstance(node, list):
        for index, item in enumerate(node):
            _check_types(item, f"{path}[{index}]")


def test_registration_and_schemas():
    reg = ToolRegistry()
    mail_tools.register_tools(reg)
    assert reg.names() == sorted(TOOL_NAMES)
    mail_tools.register_tools(reg)
    assert reg.names() == sorted(TOOL_NAMES)
    assert mail_tools.TOOLSET == "mail"
    for name in TOOL_NAMES:
        tool = reg.get(name)
        assert tool is not None
        assert tool.toolset == "mail"
        assert tool.is_async is True
        assert inspect.iscoroutinefunction(tool.handler)
        assert tool.result_limit > 0
        schema = tool.schema
        assert schema.get("description")
        _check_types(schema["parameters"])


def test_import_registers_in_global_registry():
    """Импорт модуля в чистом процессе регистрирует 9 инструментов."""
    src = str(Path(__file__).resolve().parents[1])
    code = (
        "import json; import prokop.mail.tools; "
        "from prokop.tools.registry import get_registry; "
        "names = " + json.dumps(TOOL_NAMES) + "; "
        "reg = get_registry(); "
        "print(json.dumps({n: (reg.get(n).toolset if reg.get(n) else None) for n in names}))"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = src + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONIOENCODING"] = "utf-8"
    completed = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        cwd=src,
        check=True,
    )
    data = json.loads(completed.stdout.strip().splitlines()[-1])
    assert data == {name: "mail" for name in TOOL_NAMES}
    # глобальный реестр в текущем процессе тоже доступен (после явной регистрации)
    mail_tools.register_tools()
    for name in TOOL_NAMES:
        tool = get_registry().get(name)
        assert tool is not None and tool.toolset == "mail"


def test_schema_required_and_properties():
    reg = ToolRegistry()
    mail_tools.register_tools(reg)
    required = {
        "mail_accounts": [],
        "mail_folders": [],
        "mail_list": [],
        "mail_search": [],
        "mail_read": ["uid"],
        "mail_attachments": ["uid", "dest"],
        "mail_flag": ["uid", "flag"],
        "mail_move": ["uid", "target"],
        "mail_send": ["to", "subject", "text"],
    }
    for name, required_fields in required.items():
        params = reg.get(name).schema["parameters"]
        assert params["required"] == required_fields
    flag_schema = reg.get("mail_flag").schema["parameters"]["properties"]["flag"]
    assert flag_schema["enum"] == ["seen", "unseen", "flagged", "unflagged"]
    assert reg.get("mail_flag").schema["parameters"]["properties"]["uid"]["pattern"] == r"^\d+$"
    send_params = reg.get("mail_send").schema["parameters"]["properties"]
    assert send_params["subject"]["maxLength"] == 500
    assert send_params["text"]["maxLength"] == 50000
    assert send_params["attachments"]["type"] == "array"
    assert send_params["attachments"]["items"] == {"type": "string"}
    search_props = reg.get("mail_search").schema["parameters"]["properties"]
    for key in ("from", "to", "subject", "since", "before", "unread", "flagged"):
        assert key in search_props


# ── успешные вызовы через fake-сервис ──────────────────────────────────────


def test_all_handlers_success_and_thread(monkeypatch):
    fake = FakeService()
    for name in TOOL_NAMES:
        fake.responses[name.removeprefix("mail_")] = {
            "ok": True,
            "name": name,
        }
    # имена методов сервиса отличаются для accounts/folders/list/search/read/...
    fake.responses.update(
        {
            "accounts": {"accounts": [], "count": 0},
            "folders": {"account": "work", "folders": [], "count": 0},
            "list_messages": {"messages": [], "count": 0},
            "search": {"messages": [], "count": 0, "criteria": []},
            "read": {"text": "hi", "truncated": False},
            "attachments": {"saved": [], "skipped": [], "count": 0},
            "flag": {"ok": True},
            "move": {"ok": True},
            "send": {"ok": True, "sent": True},
        }
    )
    mail_tools.configure_mail_tools(service=fake)
    main_thread = threading.get_ident()

    out = parse(run(mail_tools.handle_mail_accounts()))
    assert out["accounts"] == [] and fake.calls[-1] == ("accounts", {})

    out = parse(run(mail_tools.handle_mail_folders(account="home")))
    assert out["account"] == "work"
    assert fake.calls[-1] == ("folders", {"account": "home"})

    out = parse(
        run(
            mail_tools.handle_mail_list(
                account="home", folder="Archive", limit=3, unread_only=True
            )
        )
    )
    assert out["count"] == 0
    assert fake.calls[-1] == (
        "list_messages",
        {"account": "home", "folder": "Archive", "limit": 3, "unread_only": True},
    )

    out = parse(
        run(
            mail_tools.handle_mail_search(
                **{
                    "account": "work",
                    "folder": "INBOX",
                    "text": "договор",
                    "from": "ivan@example.com",
                    "to": "petr@example.com",
                    "subject": "счёт",
                    "since": "2026-12-01",
                    "before": "2026-12-17",
                    "unread": True,
                    "flagged": True,
                    "limit": 10,
                }
            )
        )
    )
    assert out["criteria"] == []
    assert fake.calls[-1][0] == "search"
    assert fake.calls[-1][1]["from_"] == "ivan@example.com"
    assert fake.calls[-1][1]["text"] == "договор"
    assert fake.calls[-1][1]["unread"] is True and fake.calls[-1][1]["flagged"] is True
    assert fake.calls[-1][1]["limit"] == 10

    out = parse(
        run(
            mail_tools.handle_mail_read(
                uid="42", folder="Archive", max_chars=1000, account="home"
            )
        )
    )
    assert out["text"] == "hi"
    assert fake.calls[-1] == (
        "read",
        {"uid": "42", "folder": "Archive", "account": "home", "max_chars": 1000},
    )

    out = parse(
        run(
            mail_tools.handle_mail_attachments(
                uid=7, folder="INBOX", dest="incoming", account="work"
            )
        )
    )
    assert out["count"] == 0
    assert fake.calls[-1] == (
        "attachments",
        {"uid": "7", "folder": "INBOX", "dest": "incoming", "account": "work"},
    )

    out = parse(
        run(
            mail_tools.handle_mail_flag(
                uid="9", flag="flagged", folder="INBOX", account="work"
            )
        )
    )
    assert out["ok"] is True
    assert fake.calls[-1] == (
        "flag",
        {"uid": "9", "flag": "flagged", "folder": "INBOX", "account": "work"},
    )

    out = parse(
        run(
            mail_tools.handle_mail_move(
                uid="9", target="Archive", folder="INBOX", account="work"
            )
        )
    )
    assert out["ok"] is True
    assert fake.calls[-1] == (
        "move",
        {"uid": "9", "target": "Archive", "folder": "INBOX", "account": "work"},
    )

    out = parse(
        run(
            mail_tools.handle_mail_send(
                to="a@b.ru",
                subject="  Тема  ",
                text="Текст",
                cc="c@d.ru",
                bcc="h@d.ru",
                reply_to_uid="12",
                folder="INBOX",
                attachments=["doc.pdf"],
                account="work",
            )
        )
    )
    assert out["sent"] is True
    assert fake.calls[-1] == (
        "send",
        {
            "to": "a@b.ru",
            "subject": "Тема",
            "text": "Текст",
            "cc": "c@d.ru",
            "bcc": "h@d.ru",
            "reply_to_uid": "12",
            "folder": "INBOX",
            "attachments": ["doc.pdf"],
            "account": "work",
        },
    )

    # блокирующая работа выполнялась не в потоке event loop
    assert all(tid != main_thread for tid in fake.thread_ids)
    assert len(fake.calls) == 9


# ── ошибки ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "error,expected_prefix",
    [
        (MailUsageError("почта: запись выключена (mail.allow_write: true)"), "mail_send: "),
        (MailRuntimeError("SMTP: не удалось отправить письмо (аккаунт work)"), "mail_send: "),
    ],
)
def test_error_json_prefix(error, expected_prefix):
    fake = FakeService()
    fake.error = error
    mail_tools.configure_mail_tools(service=fake)
    result = parse(run(mail_tools.handle_mail_send("a@b.ru", "Тема", "Текст")))
    assert list(result.keys()) == ["error"]
    assert result["error"] == expected_prefix + str(error)


def test_unexpected_error_internal_without_details(caplog):
    fake = FakeService()
    fake.error = RuntimeError("boom SECRET-DATA-BODY")
    mail_tools.configure_mail_tools(service=fake)
    with caplog.at_level(logging.DEBUG):
        result = parse(run(mail_tools.handle_mail_read(uid="1")))
    assert result == {"error": "mail_read: внутренняя ошибка (RuntimeError)"}
    assert "SECRET-DATA-BODY" not in json.dumps(result)
    assert "SECRET-DATA-BODY" not in caplog.text


def test_error_text_masked_in_result_and_log(caplog):
    fake = FakeService()
    fake.error = MailUsageError("утечка Authorization: Bearer TOPSECRET-TOKEN")
    mail_tools.configure_mail_tools(service=fake)
    with caplog.at_level(logging.DEBUG):
        result = parse(run(mail_tools.handle_mail_list()))
    assert "TOPSECRET-TOKEN" not in result["error"]
    assert "TOPSECRET-TOKEN" not in caplog.text
    assert "***" in result["error"]


# ── валидация аргументов ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "coro_factory",
    [
        lambda: mail_tools.handle_mail_accounts(account=123),
        lambda: mail_tools.handle_mail_folders(account=123),
        lambda: mail_tools.handle_mail_read(),
        lambda: mail_tools.handle_mail_read(uid="abc"),
        lambda: mail_tools.handle_mail_read(uid=""),
        lambda: mail_tools.handle_mail_read(uid="12a"),
        lambda: mail_tools.handle_mail_read(uid=True),
        lambda: mail_tools.handle_mail_read(uid="1", folder=""),
        lambda: mail_tools.handle_mail_read(uid="1", max_chars=499),
        lambda: mail_tools.handle_mail_read(uid="1", max_chars=100001),
        lambda: mail_tools.handle_mail_read(uid="1", max_chars=True),
        lambda: mail_tools.handle_mail_read(uid="1", max_chars="500"),
        lambda: mail_tools.handle_mail_attachments(uid="1"),
        lambda: mail_tools.handle_mail_attachments(uid="1", dest=""),
        lambda: mail_tools.handle_mail_attachments(uid="abc", dest="x"),
        lambda: mail_tools.handle_mail_flag(uid="1", flag="deleted"),
        lambda: mail_tools.handle_mail_flag(uid="abc", flag="seen"),
        lambda: mail_tools.handle_mail_flag(flag="seen"),
        lambda: mail_tools.handle_mail_move(uid="1"),
        lambda: mail_tools.handle_mail_move(uid="1", target=""),
        lambda: mail_tools.handle_mail_move(uid="abc", target="Archive"),
        lambda: mail_tools.handle_mail_list(limit=0),
        lambda: mail_tools.handle_mail_list(limit=101),
        lambda: mail_tools.handle_mail_list(limit=True),
        lambda: mail_tools.handle_mail_list(limit="5"),
        lambda: mail_tools.handle_mail_list(unread_only="yes"),
        lambda: mail_tools.handle_mail_search(limit=0),
        lambda: mail_tools.handle_mail_search(limit=201),
        lambda: mail_tools.handle_mail_search(unread="yes"),
        lambda: mail_tools.handle_mail_search(flagged=1),
        lambda: mail_tools.handle_mail_send(),
        lambda: mail_tools.handle_mail_send(to="", subject="S", text="T"),
        lambda: mail_tools.handle_mail_send(to="a@b.ru", subject="S\nBcc: x@y.ru", text="T"),
        lambda: mail_tools.handle_mail_send(to="a@b.ru", subject="S" * 501, text="T"),
        lambda: mail_tools.handle_mail_send(to="a@b.ru", subject="S", text=""),
        lambda: mail_tools.handle_mail_send(to="a@b.ru", subject="S", text="T" * 50001),
        lambda: mail_tools.handle_mail_send(to="a@b.ru", subject="S", text="T", cc=123),
        lambda: mail_tools.handle_mail_send(to="a@b.ru", subject="S", text="T", bcc=123),
        lambda: mail_tools.handle_mail_send(
            to="a@b.ru", subject="S", text="T", reply_to_uid="abc"
        ),
        lambda: mail_tools.handle_mail_send(
            to="a@b.ru", subject="S", text="T", attachments="doc.pdf"
        ),
        lambda: mail_tools.handle_mail_send(
            to="a@b.ru", subject="S", text="T", attachments=[123]
        ),
    ],
)
def test_argument_validation_returns_json_error(coro_factory):
    fake = FakeService()
    mail_tools.configure_mail_tools(service=fake)
    result = parse(run(coro_factory()))
    assert list(result.keys()) == ["error"]
    assert fake.calls == []


# ── конфигурация и выключенная почта ────────────────────────────────────────


def test_disabled_mail_returns_error(tmp_path):
    mail_tools.configure_mail_tools(
        config=MailConfig(enabled=False),
        accounts_path=tmp_path / "mail.json",
    )
    result = parse(run(mail_tools.handle_mail_list()))
    assert result == {
        "error": "mail_list: почта выключена (mail.enabled: true)"
    }


def test_disabled_mail_send_error(tmp_path):
    mail_tools.configure_mail_tools(
        config=MailConfig(enabled=False),
        accounts_path=tmp_path / "mail.json",
    )
    result = parse(run(mail_tools.handle_mail_send("a@b.ru", "Тема", "Текст")))
    assert result["error"].startswith("mail_send: ")
    assert "почта выключена (mail.enabled: true)" in result["error"]


def test_load_mail_config_override_and_yaml(home):
    cfg = MailConfig(enabled=True, max_list=7)
    mail_tools.configure_mail_tools(config=cfg)
    assert mail_tools.load_mail_config() is cfg

    mail_tools.configure_mail_tools(config={"enabled": True, "max_list": 3})
    loaded = mail_tools.load_mail_config()
    assert loaded.enabled is True and loaded.max_list == 3

    mail_tools.configure_mail_tools(config={"bogus": 1})
    with pytest.raises(MailUsageError) as exc_info:
        mail_tools.load_mail_config()
    assert "mail.bogus: неизвестный ключ" in str(exc_info.value)

    # YAML профиля (без override)
    mail_tools.reset_mail_tools()
    from prokop.home import home_dir

    profile_dir = home_dir()
    (profile_dir / "config.yaml").write_text(
        "mail:\n  enabled: true\n  max_list: 4\n", encoding="utf-8"
    )
    loaded = mail_tools.load_mail_config()
    assert loaded.enabled is True and loaded.max_list == 4

    (profile_dir / "config.yaml").write_text(
        "mail:\n  unknown_key: 1\n", encoding="utf-8"
    )
    with pytest.raises(MailUsageError) as exc_info:
        mail_tools.load_mail_config()
    assert "mail.unknown_key: неизвестный ключ" in str(exc_info.value)


def test_load_mail_config_defaults_without_section(home):
    loaded = mail_tools.load_mail_config()
    assert loaded == MailConfig()
    assert loaded.enabled is False


def test_configure_and_reset_runtime():
    cfg = MailConfig(enabled=True)
    fake = FakeService()
    mail_tools.configure_mail_tools(
        config=cfg,
        accounts_path="x.json",
        service=fake,
        imap_factory=object(),
        smtp_factory=object(),
    )
    assert mail_tools._RUNTIME["config"] is cfg
    assert mail_tools._RUNTIME["service"] is fake
    assert mail_tools._RUNTIME["accounts_path"] == "x.json"
    mail_tools.reset_mail_tools()
    assert all(value is None for value in mail_tools._RUNTIME.values())


# ── сквозная проводка к реальному сервису с фейковым IMAP ───────────────────


class TinyImapConnection:
    def __init__(self) -> None:
        self.selects: list[tuple[str, bool]] = []
        self.uid_calls: list[tuple[str, tuple]] = []
        self.login_calls: list[tuple[str, str]] = []
        self.logout_calls = 0

    def login(self, login, password):
        self.login_calls.append((login, password))
        return ("OK", [b"ok"])

    def logout(self):
        self.logout_calls += 1
        return ("BYE", [b"bye"])

    def list(self):
        return ("OK", [b'(\\HasNoChildren) "/" "INBOX"'])

    def select(self, mailbox="INBOX", readonly=False):
        self.selects.append((mailbox, readonly))
        return ("OK", [b"1"])

    def uid(self, command, *args):
        self.uid_calls.append((command, args))
        cmd = command.upper()
        if cmd == "SEARCH":
            return ("OK", [b"55"])
        if cmd == "FETCH":
            uid_csv = str(args[0])
            query = str(args[1]) if len(args) > 1 else ""
            items = []
            for uid in uid_csv.split(","):
                uid = uid.strip()
                raw = (
                    "Date: Thu, 17 Dec 2026 10:00:00 +0300\r\n"
                    f"From: {Header('Иван <ivan@example.com>', 'utf-8').encode()}\r\n"
                    "To: user@example.com\r\n"
                    f"Subject: {Header('Письмо', 'utf-8').encode()}\r\n"
                    "Message-ID: <m@example.com>\r\n\r\n"
                ).encode("utf-8")
                if "HEADER.FIELDS (DATE FROM TO SUBJECT MESSAGE-ID)" in query:
                    meta = (
                        f'1 (UID {uid} FLAGS () RFC822.SIZE {len(raw)} '
                        f"BODY[HEADER.FIELDS (DATE FROM TO SUBJECT MESSAGE-ID)] {{{len(raw)}}}"
                    ).encode("ascii")
                    items.append((meta, raw))
            return ("OK", items or [None])
        return ("OK", [b"1"])

    def expunge(self):
        return ("OK", [b"1"])


def test_tools_wiring_with_real_service_and_fake_imap(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("PROKOP_WORKSPACE", str(ws))
    accounts = tmp_path / "mail.json"
    accounts.write_text(
        json.dumps(
            {
                "default": "work",
                "accounts": {
                    "work": {
                        "login": "ivan@example.com",
                        "password": "PASS-WIRE-SECRET",
                        "imap_host": "imap.example.com",
                        "smtp_host": "smtp.example.com",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    conn = TinyImapConnection()
    mail_tools.configure_mail_tools(
        config=MailConfig(enabled=True, allow_write=False),
        accounts_path=accounts,
        imap_factory=lambda host, port, ssl_context=None, timeout=None: conn,
    )
    result = parse(run(mail_tools.handle_mail_list(limit=1)))
    assert result["account"] == "work"
    assert result["count"] == 1
    assert result["messages"][0]["uid"] == 55
    assert result["messages"][0]["subject"] == "Письмо"
    assert conn.selects == [('"INBOX"', True)]
    assert all(cmd.upper() != "STORE" for cmd, _ in conn.uid_calls)

    # allow_write=false блокирует запись через инструмент
    flag_result = parse(run(mail_tools.handle_mail_flag(uid="55", flag="seen")))
    assert flag_result["error"].startswith("mail_flag: ")
    assert "почта: запись выключена (mail.allow_write: true)" in flag_result["error"]
    assert all(cmd.upper() != "STORE" for cmd, _ in conn.uid_calls)


def test_config_error_type_exists():
    # страховка совместимости импорта ConfigError из tools
    assert issubclass(ConfigError, Exception)
