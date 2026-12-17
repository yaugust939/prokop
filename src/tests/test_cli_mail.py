"""Тесты CLI почты: ``prokop mail accounts|folders|list|search|read|flag|send``.

Сеть не используется: сервис подменяется фейком через
``prokop.cli.mail_cmd.build_mail_service`` (monkeypatch); для проверки
кредов и путей используется реальный ``MailService`` с временным профилем
(``accounts``/``resolve_account`` работают без сети до обращения к IMAP).
"""

from __future__ import annotations

import io
import json
import logging
from pathlib import Path
from typing import Any, Optional

import pytest

from prokop.cli import mail_cmd
from prokop.cli.commands import EXIT_RUNTIME, EXIT_USAGE, Context
from prokop.cli.main import EXIT_OK, build_parser, main
from prokop.config import Config
from prokop.mail import MailConfig, MailRuntimeError, MailUsageError
from prokop.security.policy import SecurityPolicy

PASSWORD = "SuperSecretMailPass123!"

ACCOUNTS_DATA: dict[str, Any] = {
    "accounts": [
        {
            "account": "work",
            "login": "user@example.com",
            "from_name": "Иван",
            "imap_host": "imap.example.com",
            "imap_port": 993,
            "smtp_host": "smtp.example.com",
            "smtp_port": 465,
            "smtp_starttls": False,
            "default": True,
        }
    ],
    "default": "work",
    "allow_write": False,
    "count": 1,
}

FOLDERS_DATA: dict[str, Any] = {
    "account": "work",
    "folders": [
        {"name": "INBOX", "raw": "INBOX", "flags": [], "separator": "/"},
        {
            "name": "Отправленные",
            "raw": "&BB4EQgQ,BEAEMAQyBDsENQQ9BD0ESwQ1-",
            "flags": ["\\Sent"],
            "separator": "/",
        },
    ],
    "count": 2,
}

MESSAGE: dict[str, Any] = {
    "uid": 10,
    "date": "Thu, 17 Dec 2026 10:00:00 +0300",
    "from": "Ivan <ivan@example.com>",
    "to": "user@example.com",
    "subject": "Отчёт",
    "message_id": "<m1@example.com>",
    "flags": [],
    "size": 1234,
}

LIST_DATA: dict[str, Any] = {
    "account": "work",
    "folder": "INBOX",
    "messages": [MESSAGE],
    "count": 1,
}

SEARCH_DATA: dict[str, Any] = {
    "account": "work",
    "folder": "INBOX",
    "criteria": ['TEXT "отчёт"'],
    "messages": [MESSAGE],
    "count": 1,
}

READ_DATA: dict[str, Any] = {
    "account": "work",
    "folder": "INBOX",
    "uid": 10,
    "date": "Thu, 17 Dec 2026 10:00:00 +0300",
    "from": "Ivan <ivan@example.com>",
    "to": "user@example.com",
    "cc": "",
    "subject": "Отчёт",
    "message_id": "<m1@example.com>",
    "attachments": [
        {"filename": "doc.pdf", "content_type": "application/pdf", "size": 100}
    ],
    "text": "Тело письма",
    "truncated": False,
}

SEND_DATA: dict[str, Any] = {
    "ok": True,
    "sent": True,
    "account": "work",
    "to": "a@b.ru",
    "cc": "",
    "subject": "Тема",
    "message_id": "<m2@example.com>",
    "attachments": 2,
}


class FakeMailService:
    def __init__(self) -> None:
        self.errors: dict[str, Exception] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def _maybe_raise(self, name: str) -> None:
        exc = self.errors.get(name)
        if exc is not None:
            raise exc

    def accounts(self) -> dict[str, Any]:
        self.calls.append(("accounts", {}))
        self._maybe_raise("accounts")
        return dict(ACCOUNTS_DATA)

    def folders(self, account: Optional[str] = None) -> dict[str, Any]:
        self.calls.append(("folders", {"account": account}))
        self._maybe_raise("folders")
        return dict(FOLDERS_DATA)

    def list_messages(
        self,
        account: Optional[str] = None,
        folder: str = "INBOX",
        limit: Optional[int] = None,
        unread_only: bool = False,
    ) -> dict[str, Any]:
        self.calls.append(
            (
                "list_messages",
                {
                    "account": account,
                    "folder": folder,
                    "limit": limit,
                    "unread_only": unread_only,
                },
            )
        )
        self._maybe_raise("list_messages")
        return dict(LIST_DATA)

    def search(
        self,
        account: Optional[str] = None,
        folder: str = "INBOX",
        text: Optional[str] = None,
        from_: Optional[str] = None,
        to: Optional[str] = None,
        subject: Optional[str] = None,
        since: Optional[str] = None,
        before: Optional[str] = None,
        unread: bool = False,
        flagged: bool = False,
        limit: Optional[int] = None,
    ) -> dict[str, Any]:
        self.calls.append(
            (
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
        )
        self._maybe_raise("search")
        return dict(SEARCH_DATA)

    def read(
        self,
        uid: Any,
        folder: str = "INBOX",
        account: Optional[str] = None,
        max_chars: Optional[int] = None,
    ) -> dict[str, Any]:
        self.calls.append(
            (
                "read",
                {
                    "uid": uid,
                    "folder": folder,
                    "account": account,
                    "max_chars": max_chars,
                },
            )
        )
        self._maybe_raise("read")
        return dict(READ_DATA)

    def flag(
        self,
        uid: Any,
        flag: str,
        folder: str = "INBOX",
        account: Optional[str] = None,
    ) -> dict[str, Any]:
        self.calls.append(
            (
                "flag",
                {"uid": uid, "flag": flag, "folder": folder, "account": account},
            )
        )
        self._maybe_raise("flag")
        return {
            "ok": True,
            "account": account or "work",
            "folder": folder,
            "uid": int(uid),
            "flag": flag,
        }

    def send(
        self,
        to: Any,
        subject: Any,
        text: Any,
        cc: Any = "",
        bcc: Any = "",
        reply_to_uid: Any = None,
        folder: str = "INBOX",
        attachments: Any = None,
        account: Optional[str] = None,
    ) -> dict[str, Any]:
        self.calls.append(
            (
                "send",
                {
                    "to": to,
                    "subject": subject,
                    "text": text,
                    "cc": cc,
                    "bcc": bcc,
                    "reply_to_uid": reply_to_uid,
                    "folder": folder,
                    "attachments": list(attachments)
                    if attachments is not None
                    else None,
                    "account": account,
                },
            )
        )
        self._maybe_raise("send")
        return dict(SEND_DATA)


def context_loader(mail: Any = None):
    def loader(home: Path) -> Config:
        config = Config()
        if mail is not None:
            config.mail = mail
        return config

    return loader


def make_ctx(
    tmp_path: Path,
    *,
    mail: Any = None,
    env: Optional[dict[str, str]] = None,
) -> Context:
    return Context(
        home=tmp_path / "home",
        profile="test",
        env=env if env is not None else {},
        stdin=io.StringIO(),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        config_loader=context_loader(mail if mail is not None else {}),
    )


def out(ctx: Context) -> str:
    return ctx.stdout.getvalue()


def err(ctx: Context) -> str:
    return ctx.stderr.getvalue()


def patch_mail(
    monkeypatch: pytest.MonkeyPatch,
    fake: FakeMailService,
    calls: Optional[list] = None,
) -> None:
    def factory(ctx: Context, cfg: MailConfig) -> FakeMailService:
        if calls is not None:
            calls.append((ctx, cfg))
        return fake

    monkeypatch.setattr(mail_cmd, "build_mail_service", factory)


def write_creds(home: Path, *, password: str = PASSWORD) -> Path:
    target = home / "secrets" / "mail.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(
            {
                "default": "work",
                "accounts": {
                    "work": {
                        "login": "user@example.com",
                        "password": password,
                        "imap_host": "imap.example.com",
                    }
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return target


# --- парсер ----------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        ["mail", "accounts"],
        ["mail", "folders", "--account", "work"],
        ["mail", "list", "--limit", "5", "--unread", "--folder", "INBOX"],
        [
            "mail",
            "search",
            "--text",
            "q",
            "--from",
            "a@b.ru",
            "--to",
            "c@d.ru",
            "--subject",
            "s",
            "--since",
            "2026-12-01",
            "--before",
            "2026-12-17",
            "--unread",
            "--flagged",
            "--limit",
            "3",
        ],
        ["mail", "read", "10", "--max-chars", "1000"],
        ["mail", "flag", "10", "seen"],
        [
            "mail",
            "send",
            "--to",
            "a@b.ru",
            "--subject",
            "S",
            "--text",
            "T",
            "--attach",
            "a.pdf",
            "--attach",
            "b.pdf",
        ],
        [
            "mail",
            "send",
            "--to",
            "a@b.ru",
            "--subject",
            "S",
            "--text-file",
            "body.txt",
        ],
    ],
)
def test_parser_knows_mail_subcommands(argv):
    args = build_parser().parse_args(argv)
    assert args.command == "mail"
    assert args.mail_command == argv[1]


def test_mail_missing_and_unknown_subcommand_is_code_1(tmp_path):
    ctx = make_ctx(tmp_path, mail={"enabled": True})
    assert main(["mail"], context=ctx) == EXIT_USAGE
    assert "укажите подкоманду" in err(ctx)

    ctx2 = make_ctx(tmp_path, mail={"enabled": True})
    assert main(["mail", "move", "10", "Archive"], context=ctx2) == EXIT_USAGE
    assert "ошибка" in err(ctx2)

    ctx3 = make_ctx(tmp_path, mail={"enabled": True})
    assert main(["mail", "attachments", "10", "--dest", "."], context=ctx3) == EXIT_USAGE
    assert "ошибка" in err(ctx3)


def test_mail_send_requires_text_or_text_file(tmp_path, monkeypatch):
    fake = FakeMailService()
    patch_mail(monkeypatch, fake)
    ctx = make_ctx(tmp_path, mail={"enabled": True, "allow_write": True})
    assert main(["mail", "send", "--to", "a@b.ru", "--subject", "S"], context=ctx) == EXIT_USAGE
    assert fake.calls == []
    assert "ошибка" in err(ctx)


# --- выключено / конфигурация ---------------------------------------------


def test_mail_disabled_is_usage_error(tmp_path, monkeypatch):
    fake = FakeMailService()
    calls: list = []
    patch_mail(monkeypatch, fake, calls)
    ctx = make_ctx(tmp_path, mail={"enabled": False})
    assert main(["mail", "list"], context=ctx) == EXIT_USAGE
    assert "почта выключена" in err(ctx)
    assert calls == [] and fake.calls == []


def test_mail_default_section_disabled(tmp_path, monkeypatch):
    fake = FakeMailService()
    calls: list = []
    patch_mail(monkeypatch, fake, calls)
    ctx = make_ctx(tmp_path)
    assert main(["mail", "accounts"], context=ctx) == EXIT_USAGE
    assert "почта выключена" in err(ctx)
    assert calls == []


def test_mail_broken_section_is_config_error(tmp_path, monkeypatch):
    fake = FakeMailService()
    calls: list = []
    patch_mail(monkeypatch, fake, calls)
    ctx = make_ctx(tmp_path, mail={"enabled": True, "password": "x"})
    assert main(["mail", "accounts"], context=ctx) == EXIT_USAGE
    assert "ошибка конфигурации" in err(ctx)
    assert "mail.password" in err(ctx)
    assert calls == []


def test_mail_non_dict_section_is_config_error(tmp_path, monkeypatch):
    fake = FakeMailService()
    calls: list = []
    patch_mail(monkeypatch, fake, calls)
    ctx = make_ctx(tmp_path, mail="bad")
    assert main(["mail", "list"], context=ctx) == EXIT_USAGE
    assert "ошибка конфигурации" in err(ctx)
    assert calls == []


def test_mail_factory_receives_ctx_and_cfg(tmp_path, monkeypatch):
    fake = FakeMailService()
    calls: list = []
    patch_mail(monkeypatch, fake, calls)
    ctx = make_ctx(tmp_path, mail={"enabled": True, "allow_write": False})
    assert main(["mail", "accounts"], context=ctx) == EXIT_OK
    assert len(calls) == 1
    seen_ctx, cfg = calls[0]
    assert seen_ctx is ctx
    assert isinstance(cfg, MailConfig)
    assert cfg.enabled is True
    assert cfg.allow_write is False


def test_build_mail_service_uses_creds_path(tmp_path):
    ctx = make_ctx(tmp_path, mail={"enabled": True})
    service = mail_cmd.build_mail_service(ctx, MailConfig(enabled=True))
    assert Path(service.accounts_path) == ctx.home / "secrets" / "mail.json"

    override = tmp_path / "custom.json"
    ctx2 = make_ctx(tmp_path, mail={"enabled": True}, env={"MAIL_CREDS": str(override)})
    service2 = mail_cmd.build_mail_service(ctx2, MailConfig(enabled=True))
    assert Path(service2.accounts_path) == override


# --- креды и реальный сервис ----------------------------------------------


def test_mail_accounts_real_service_without_network_and_no_secret_leak(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    ctx = make_ctx(tmp_path, mail={"enabled": True})
    write_creds(ctx.home)
    assert main(["mail", "accounts", "--json"], context=ctx) == EXIT_OK
    payload = json.loads(out(ctx))
    assert payload["count"] == 1
    assert payload["default"] == "work"
    assert payload["allow_write"] is False
    entry = payload["accounts"][0]
    assert entry["account"] == "work"
    assert entry["login"] == "user@example.com"
    assert entry["default"] is True
    assert "password" not in entry and "password_kind" not in entry
    assert PASSWORD not in out(ctx) and PASSWORD not in err(ctx)
    assert PASSWORD not in caplog.text
    assert err(ctx) == ""

    ctx_text = make_ctx(tmp_path, mail={"enabled": True})
    assert main(["mail", "accounts"], context=ctx_text) == EXIT_OK
    text = out(ctx_text)
    assert "work" in text
    assert "user@example.com" in text
    assert "default" in text
    assert "allow_write=false" in text
    assert PASSWORD not in text


def test_mail_no_creds_is_usage_error(tmp_path):
    ctx = make_ctx(tmp_path, mail={"enabled": True})
    assert main(["mail", "accounts"], context=ctx) == EXIT_USAGE
    assert "ошибка:" in err(ctx)
    assert "mail.json" in err(ctx)


def test_mail_unknown_account_is_usage_error_without_network(tmp_path):
    ctx = make_ctx(tmp_path, mail={"enabled": True})
    write_creds(ctx.home)
    assert main(["mail", "list", "--account", "nope"], context=ctx) == EXIT_USAGE
    assert "ошибка:" in err(ctx)
    assert "nope" in err(ctx)
    assert PASSWORD not in err(ctx)


# --- чтение через фейк -----------------------------------------------------


def test_mail_folders_json_and_text(tmp_path, monkeypatch):
    fake = FakeMailService()
    patch_mail(monkeypatch, fake)
    ctx = make_ctx(tmp_path, mail={"enabled": True})
    assert main(["mail", "folders", "--account", "work", "--json"], context=ctx) == EXIT_OK
    payload = json.loads(out(ctx))
    assert payload == FOLDERS_DATA
    assert fake.calls[0] == ("folders", {"account": "work"})

    ctx_text = make_ctx(tmp_path, mail={"enabled": True})
    assert main(["mail", "folders"], context=ctx_text) == EXIT_OK
    text = out(ctx_text)
    assert "INBOX" in text
    assert "Отправленные" in text


def test_mail_list_json_contract_and_text(tmp_path, monkeypatch):
    fake = FakeMailService()
    patch_mail(monkeypatch, fake)
    ctx = make_ctx(tmp_path, mail={"enabled": True})
    assert (
        main(
            [
                "mail",
                "list",
                "--account",
                "work",
                "--folder",
                "INBOX",
                "--limit",
                "5",
                "--unread",
                "--json",
            ],
            context=ctx,
        )
        == EXIT_OK
    )
    payload = json.loads(out(ctx))
    assert set(payload) == {"account", "folder", "messages", "count"}
    assert payload["count"] == 1
    assert payload["messages"][0]["uid"] == 10
    assert fake.calls[0][1] == {
        "account": "work",
        "folder": "INBOX",
        "limit": 5,
        "unread_only": True,
    }

    ctx_text = make_ctx(tmp_path, mail={"enabled": True})
    assert main(["mail", "list"], context=ctx_text) == EXIT_OK
    text = out(ctx_text)
    assert "10" in text
    assert "Отчёт" in text
    assert "ivan@example.com" in text
    assert "Thu, 17 Dec 2026 10:00:00 +0300" in text


def test_mail_search_json_contract_and_args(tmp_path, monkeypatch):
    fake = FakeMailService()
    patch_mail(monkeypatch, fake)
    ctx = make_ctx(tmp_path, mail={"enabled": True})
    argv = [
        "mail",
        "search",
        "--account",
        "work",
        "--folder",
        "Архив",
        "--text",
        "отчёт",
        "--from",
        "ivan@example.com",
        "--to",
        "user@example.com",
        "--subject",
        "Отчёт",
        "--since",
        "2026-12-01",
        "--before",
        "2026-12-17",
        "--unread",
        "--flagged",
        "--limit",
        "7",
        "--json",
    ]
    assert main(argv, context=ctx) == EXIT_OK
    payload = json.loads(out(ctx))
    assert set(payload) == {"account", "folder", "criteria", "messages", "count"}
    assert payload["count"] == 1
    assert fake.calls[0][1] == {
        "account": "work",
        "folder": "Архив",
        "text": "отчёт",
        "from_": "ivan@example.com",
        "to": "user@example.com",
        "subject": "Отчёт",
        "since": "2026-12-01",
        "before": "2026-12-17",
        "unread": True,
        "flagged": True,
        "limit": 7,
    }

    ctx_text = make_ctx(tmp_path, mail={"enabled": True})
    assert main(["mail", "search", "--text", "отчёт"], context=ctx_text) == EXIT_OK
    assert "Отчёт" in out(ctx_text)


def test_mail_read_json_and_text(tmp_path, monkeypatch):
    fake = FakeMailService()
    patch_mail(monkeypatch, fake)
    ctx = make_ctx(tmp_path, mail={"enabled": True})
    assert (
        main(["mail", "read", "10", "--max-chars", "1000", "--json"], context=ctx)
        == EXIT_OK
    )
    payload = json.loads(out(ctx))
    assert payload == READ_DATA
    assert fake.calls[0][1] == {
        "uid": "10",
        "folder": "INBOX",
        "account": None,
        "max_chars": 1000,
    }

    ctx_text = make_ctx(tmp_path, mail={"enabled": True})
    assert main(["mail", "read", "10"], context=ctx_text) == EXIT_OK
    text = out(ctx_text)
    assert "Тема: Отчёт" in text
    assert "Тело письма" in text
    assert "doc.pdf" in text
    assert "application/pdf" in text


def test_mail_flag_json_and_text(tmp_path, monkeypatch):
    fake = FakeMailService()
    patch_mail(monkeypatch, fake)
    for flag in ("seen", "unseen", "flagged", "unflagged"):
        ctx = make_ctx(tmp_path, mail={"enabled": True, "allow_write": True})
        assert (
            main(
                ["mail", "flag", "10", flag, "--folder", "INBOX", "--json"],
                context=ctx,
            )
            == EXIT_OK
        )
        payload = json.loads(out(ctx))
        assert payload == {
            "ok": True,
            "account": "work",
            "folder": "INBOX",
            "uid": 10,
            "flag": flag,
        }
    assert fake.calls[-1][1]["flag"] == "unflagged"

    ctx_text = make_ctx(tmp_path, mail={"enabled": True, "allow_write": True})
    assert main(["mail", "flag", "10", "seen"], context=ctx_text) == EXIT_OK
    assert out(ctx_text).startswith("OK · seen")

    ctx_bad = make_ctx(tmp_path, mail={"enabled": True})
    assert main(["mail", "flag", "10", "bad"], context=ctx_bad) == EXIT_USAGE
    assert "ошибка" in err(ctx_bad)


# --- отправка и workspace --------------------------------------------------


def _workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    monkeypatch.setenv("PROKOP_WORKSPACE", str(ws))
    monkeypatch.setattr(mail_cmd, "get_policy", lambda: SecurityPolicy())
    return ws


def test_mail_send_text_json_and_human(tmp_path, monkeypatch):
    fake = FakeMailService()
    patch_mail(monkeypatch, fake)
    ws = _workspace(tmp_path, monkeypatch)
    (ws / "doc.pdf").write_bytes(b"%PDF-1")
    (ws / "body.txt").write_text("Текст из файла", encoding="utf-8-sig")

    ctx = make_ctx(tmp_path, mail={"enabled": True, "allow_write": True})
    argv = [
        "mail",
        "send",
        "--to",
        "a@b.ru",
        "--cc",
        "copies@b.ru",
        "--bcc",
        "hidden@b.ru",
        "--subject",
        "Тема",
        "--text",
        "Привет",
        "--attach",
        "doc.pdf",
        "--attach",
        "body.txt",
        "--reply-to-uid",
        "10",
        "--folder",
        "INBOX",
        "--account",
        "work",
    ]
    assert main(argv, context=ctx) == EXIT_OK
    assert out(ctx).startswith("OK · отправлено")
    assert "a@b.ru" in out(ctx)
    call = fake.calls[-1][1]
    assert call["to"] == "a@b.ru"
    assert call["subject"] == "Тема"
    assert call["text"] == "Привет"
    assert call["cc"] == "copies@b.ru"
    assert call["bcc"] == "hidden@b.ru"
    assert call["reply_to_uid"] == "10"
    assert call["folder"] == "INBOX"
    assert call["account"] == "work"
    assert call["attachments"] == ["doc.pdf", "body.txt"]

    ctx_json = make_ctx(tmp_path, mail={"enabled": True, "allow_write": True})
    assert (
        main(
            [
                "mail",
                "send",
                "--to",
                "a@b.ru",
                "--subject",
                "Тема",
                "--text-file",
                "body.txt",
                "--json",
            ],
            context=ctx_json,
        )
        == EXIT_OK
    )
    payload = json.loads(out(ctx_json))
    assert payload["ok"] is True
    assert payload["sent"] is True
    assert payload["message_id"] == "<m2@example.com>"
    assert payload["attachments"] == 2
    assert fake.calls[-1][1]["text"] == "Текст из файла"


def test_mail_send_text_file_outside_workspace_is_code_1(tmp_path, monkeypatch):
    fake = FakeMailService()
    patch_mail(monkeypatch, fake)
    ws = _workspace(tmp_path, monkeypatch)
    outer = tmp_path / "outer.txt"
    outer.write_text("снаружи", encoding="utf-8")
    (ws / ".env").write_text("SECRET=1", encoding="utf-8")

    ctx = make_ctx(tmp_path, mail={"enabled": True, "allow_write": True})
    assert (
        main(
            [
                "mail",
                "send",
                "--to",
                "a@b.ru",
                "--subject",
                "S",
                "--text-file",
                str(outer),
            ],
            context=ctx,
        )
        == EXIT_USAGE
    )
    assert "--text-file" in err(ctx)
    assert fake.calls == []

    ctx2 = make_ctx(tmp_path, mail={"enabled": True, "allow_write": True})
    assert (
        main(
            [
                "mail",
                "send",
                "--to",
                "a@b.ru",
                "--subject",
                "S",
                "--text-file",
                ".env",
            ],
            context=ctx2,
        )
        == EXIT_USAGE
    )
    assert "--text-file" in err(ctx2)
    assert fake.calls == []


def test_mail_send_attach_workspace_checks(tmp_path, monkeypatch):
    fake = FakeMailService()
    patch_mail(monkeypatch, fake)
    ws = _workspace(tmp_path, monkeypatch)
    outer = tmp_path / "outer.pdf"
    outer.write_bytes(b"%PDF")
    (ws / "passwords.txt").write_text("secret", encoding="utf-8")
    (ws / "ok.pdf").write_bytes(b"%PDF")

    for bad in (str(outer), "passwords.txt"):
        ctx = make_ctx(tmp_path, mail={"enabled": True, "allow_write": True})
        assert (
            main(
                [
                    "mail",
                    "send",
                    "--to",
                    "a@b.ru",
                    "--subject",
                    "S",
                    "--text",
                    "T",
                    "--attach",
                    bad,
                ],
                context=ctx,
            )
            == EXIT_USAGE
        )
        assert "--attach" in err(ctx)
    assert fake.calls == []

    ctx_policy = make_ctx(tmp_path, mail={"enabled": True, "allow_write": True})
    monkeypatch.setattr(
        mail_cmd, "get_policy", lambda: SecurityPolicy(path_deny=("*deny*",))
    )
    (ws / "deny-me.pdf").write_bytes(b"%PDF")
    assert (
        main(
            [
                "mail",
                "send",
                "--to",
                "a@b.ru",
                "--subject",
                "S",
                "--text",
                "T",
                "--attach",
                "deny-me.pdf",
            ],
            context=ctx_policy,
        )
        == EXIT_USAGE
    )
    assert "политикой" in err(ctx_policy)
    assert fake.calls == []


# --- коды ошибок -----------------------------------------------------------


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (MailUsageError("почта: запись выключена (mail.allow_write: true)"), EXIT_USAGE),
        (MailRuntimeError("IMAP: не удалось войти в аккаунт work"), EXIT_RUNTIME),
        (ValueError("неверный аргумент"), EXIT_USAGE),
    ],
)
def test_mail_errors_map_to_exit_codes(tmp_path, monkeypatch, exc, expected):
    fake = FakeMailService()
    fake.errors["list_messages"] = exc
    patch_mail(monkeypatch, fake)
    ctx = make_ctx(tmp_path, mail={"enabled": True})
    assert main(["mail", "list"], context=ctx) == expected
    assert f"ошибка: {exc}" in err(ctx)
    assert out(ctx) == ""


def test_mail_runtime_error_on_send_and_read(tmp_path, monkeypatch):
    fake = FakeMailService()
    patch_mail(monkeypatch, fake)
    _workspace(tmp_path, monkeypatch)
    fake.errors["send"] = MailRuntimeError("SMTP: не удалось отправить письмо (аккаунт work)")
    ctx = make_ctx(tmp_path, mail={"enabled": True, "allow_write": True})
    assert (
        main(
            ["mail", "send", "--to", "a@b.ru", "--subject", "S", "--text", "T"],
            context=ctx,
        )
        == EXIT_RUNTIME
    )
    assert "SMTP" in err(ctx)

    fake.errors["read"] = MailRuntimeError("IMAP: сбой")
    ctx2 = make_ctx(tmp_path, mail={"enabled": True})
    assert main(["mail", "read", "10"], context=ctx2) == EXIT_RUNTIME
    assert "IMAP: сбой" in err(ctx2)


def test_mail_secret_never_in_errors_or_logs(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    secret = "SecretTokenMustNotLeak!"
    fake = FakeMailService()
    fake.errors["folders"] = MailRuntimeError("IMAP: не удалось войти в аккаунт work")
    patch_mail(monkeypatch, fake)
    ctx = make_ctx(tmp_path, mail={"enabled": True})
    write_creds(ctx.home, password=secret)
    assert main(["mail", "folders"], context=ctx) == EXIT_RUNTIME
    assert secret not in out(ctx)
    assert secret not in err(ctx)
    assert secret not in caplog.text
