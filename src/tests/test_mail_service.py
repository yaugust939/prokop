"""Тесты ``MailService``: лимиты, allow_write, вложения, секреты в логах.

Сеть не используется: IMAP и SMTP — фейковые фабрики; рабочая область —
``tmp_path``; политика — фейковая.
"""

from __future__ import annotations

import json
import logging
from email.header import Header
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace

import pytest

from prokop.mail.config import MailConfig, MailRuntimeError, MailUsageError
from prokop.mail.service import MailService

PASSWORD = "SERVICE-SECRET-PASSWORD-777"
LOGIN = "ivan@example.com"
BODY_SECRET = "BODY-SECRET-TEXT-999"
SUBJECT_SECRET = "SUBJECT-SECRET-888"


# ── фейковые зависимости ────────────────────────────────────────────────────


def header_bytes(
    subject: str,
    *,
    sender: str = "Иван <ivan@example.com>",
    to: str = "user@example.com",
    message_id: str = "<mid@example.com>",
) -> bytes:
    lines = [
        "Date: Wed, 17 Dec 2026 10:00:00 +0300",
        f"From: {Header(sender, 'utf-8').encode()}",
        f"To: {to}",
        f"Subject: {Header(subject, 'utf-8').encode()}",
        f"Message-ID: {message_id}",
        "",
        "",
    ]
    return "\r\n".join(lines).encode("utf-8")


def build_raw_message(
    subject: str = "Тема",
    body: str = "Текст письма",
    *,
    html: str | None = None,
    cc: str = "",
    from_: str = "Иван <ivan@example.com>",
    to: str = "user@example.com",
    message_id: str = "<msg@example.com>",
    attachments: tuple = (),
) -> bytes:
    msg = EmailMessage()
    msg["Date"] = "Wed, 17 Dec 2026 10:00:00 +0300"
    msg["From"] = from_
    msg["To"] = to
    if cc:
        msg["Cc"] = cc
    msg["Subject"] = subject
    msg["Message-ID"] = message_id
    if html is not None and body:
        msg.set_content(body)
        msg.add_alternative(html, subtype="html")
    elif html is not None:
        msg.set_content(html, subtype="html")
    else:
        msg.set_content(body)
    for item in attachments:
        name, data, maintype, subtype = item
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
    return msg.as_bytes()


class FakeImapConnection:
    def __init__(self) -> None:
        self.login_calls: list[tuple[str, str]] = []
        self.logout_calls = 0
        self.selects: list[tuple[str, bool]] = []
        self.uid_calls: list[tuple[str, tuple]] = []
        self.expunges = 0
        self.list_response = (
            "OK",
            [
                b'(\\HasNoChildren) "/" "INBOX"',
                b'(\\HasNoChildren) "/" "&BBIERQQ+BDQETwRJBDgENQ-"',
            ],
        )
        self.search_response = ("OK", [b"101 102 103"])
        self.headers: dict[str, bytes] = {}
        self.bodies: dict[str, tuple[bytes, int]] = {}
        self.reply_headers: dict[str, bytes] = {}
        self.uid_error: Exception | None = None
        self.select_ok = True

    def login(self, login: str, password: str):
        self.login_calls.append((login, password))
        return ("OK", [b"ok"])

    def logout(self):
        self.logout_calls += 1
        return ("BYE", [b"bye"])

    def list(self):
        return self.list_response

    def select(self, mailbox: str = "INBOX", readonly: bool = False):
        self.selects.append((mailbox, readonly))
        if not self.select_ok:
            return ("NO", [b"no"])
        return ("OK", [b"1"])

    def uid(self, command: str, *args):
        self.uid_calls.append((command, args))
        if self.uid_error is not None:
            raise self.uid_error
        cmd = command.upper()
        if cmd == "SEARCH":
            return self.search_response
        if cmd == "FETCH":
            uid_csv = str(args[0])
            query = str(args[1]) if len(args) > 1 else ""
            items = []
            for uid in [part.strip() for part in uid_csv.split(",") if part.strip()]:
                if "HEADER.FIELDS (DATE FROM TO SUBJECT MESSAGE-ID)" in query:
                    if uid not in self.headers:
                        continue
                    raw = self.headers[uid]
                    meta = (
                        f'1 (UID {uid} FLAGS (\\Seen) RFC822.SIZE {len(raw)} '
                        f"BODY[HEADER.FIELDS (DATE FROM TO SUBJECT MESSAGE-ID)] {{{len(raw)}}}"
                    ).encode("ascii")
                    items.append((meta, raw))
                elif "BODY.PEEK[]" in query:
                    if uid not in self.bodies:
                        continue
                    raw, size = self.bodies[uid]
                    meta = (
                        f"1 (UID {uid} RFC822.SIZE {size} BODY[] {{{len(raw)}}}"
                    ).encode("ascii")
                    items.append((meta, raw))
                elif "HEADER.FIELDS (MESSAGE-ID REFERENCES SUBJECT)" in query:
                    if uid not in self.reply_headers:
                        continue
                    raw = self.reply_headers[uid]
                    meta = (
                        f"1 (UID {uid} BODY[HEADER.FIELDS (MESSAGE-ID REFERENCES SUBJECT)] "
                        f"{{{len(raw)}}}"
                    ).encode("ascii")
                    items.append((meta, raw))
            if not items:
                return ("OK", [None])
            return ("OK", items)
        if cmd == "STORE":
            return ("OK", [b"1"])
        if cmd == "COPY":
            return ("OK", [b"[COPYUID 2 1 2]"])
        if cmd == "MOVE":
            return ("OK", [b"[COPYUID 2 1 2]"])
        if cmd == "EXPUNGE":
            return ("OK", [b"1"])
        return ("OK", [b""])

    def capability(self):
        return ("OK", [b"IMAP4rev1 MOVE UIDPLUS"])

    def expunge(self):
        self.expunges += 1
        return ("OK", [b"1"])


class ImapFactory:
    def __init__(self, conn: FakeImapConnection) -> None:
        self.conn = conn
        self.calls: list[dict] = []

    def __call__(self, host, port, ssl_context=None, timeout=None):
        self.calls.append(
            {"host": host, "port": port, "ssl_context": ssl_context, "timeout": timeout}
        )
        return self.conn


class FakeSmtpClient:
    def __init__(self, factory, host, port, timeout=None, context=None) -> None:
        self.factory = factory
        self.host = host
        self.port = port
        self.timeout = timeout
        self.context = context
        self.started_tls = False
        self.login_calls: list[tuple[str, str]] = []
        self.sent: list = []
        self.quit_calls = 0

    def starttls(self, context=None):
        self.started_tls = True
        self.tls_context = context

    def login(self, login: str, password: str):
        self.login_calls.append((login, password))
        if self.factory.fail_login is not None:
            raise self.factory.fail_login

    def send_message(self, message):
        if self.factory.fail_send is not None:
            raise self.factory.fail_send
        self.sent.append(message)
        return {}

    def quit(self):
        self.quit_calls += 1


class SmtpFactory:
    def __init__(self) -> None:
        self.clients: list[FakeSmtpClient] = []
        self.fail_login: Exception | None = None
        self.fail_send: Exception | None = None

    def __call__(self, host, port, timeout=None, context=None):
        client = FakeSmtpClient(self, host, port, timeout=timeout, context=context)
        self.clients.append(client)
        return client


class AllowPolicy:
    def __init__(self, allowed: bool = True) -> None:
        self.allowed = allowed
        self.calls: list[tuple[str, str]] = []

    def check_path(self, path, mode="write"):
        self.calls.append((str(path), mode))
        return SimpleNamespace(allowed=self.allowed)


# ── фикстуры ────────────────────────────────────────────────────────────────


def write_accounts_file(tmp_path: Path, **overrides) -> Path:
    account = {
        "login": LOGIN,
        "password": PASSWORD,
        "from_name": "Иван",
        "imap_host": "imap.example.com",
        "smtp_host": "smtp.example.com",
    }
    account.update(overrides)
    path = tmp_path / "mail.json"
    path.write_text(
        json.dumps({"default": "work", "accounts": {"work": account}}, ensure_ascii=False),
        encoding="utf-8",
    )
    return path


@pytest.fixture(autouse=True)
def _capture_prokop_logs():
    """Другие тесты могли перенастроить логгер ``prokop`` (level/propagate)."""
    prokop_logger = logging.getLogger("prokop")
    previous_level = prokop_logger.level
    previous_propagate = prokop_logger.propagate
    prokop_logger.setLevel(logging.DEBUG)
    prokop_logger.propagate = True
    yield
    prokop_logger.setLevel(previous_level)
    prokop_logger.propagate = previous_propagate


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("PROKOP_WORKSPACE", str(ws))
    return ws


@pytest.fixture
def conn():
    return FakeImapConnection()


@pytest.fixture
def imap_factory(conn):
    return ImapFactory(conn)


@pytest.fixture
def smtp_factory():
    return SmtpFactory()


@pytest.fixture
def policy():
    return AllowPolicy()


@pytest.fixture
def accounts_path(tmp_path):
    return write_accounts_file(tmp_path)


@pytest.fixture
def make_service(accounts_path, workspace, imap_factory, smtp_factory, policy):
    def factory(**cfg_overrides) -> MailService:
        values = {
            "enabled": True,
            "allow_write": True,
            "timeout_s": 10.0,
            "max_list": 5,
            "max_chars": 1000,
            "max_search_results": 4,
            "max_attachments": 2,
            "max_attachment_bytes": 100,
            "max_message_bytes": 10_000,
        }
        values.update(cfg_overrides)
        return MailService(
            MailConfig(**values),
            accounts_path,
            imap_factory=imap_factory,
            smtp_factory=smtp_factory,
            workspace_root_fn=lambda: workspace,
            policy_getter=lambda: policy,
        )

    return factory


@pytest.fixture
def service(make_service):
    return make_service()


# ── включённость и аккаунты ─────────────────────────────────────────────────


def test_disabled_service(accounts_path, workspace):
    with pytest.raises(MailUsageError) as exc_info:
        MailService(MailConfig(), accounts_path)
    assert str(exc_info.value) == "почта выключена (mail.enabled: true)"


def test_accounts_without_network(make_service, imap_factory, smtp_factory):
    svc = make_service()
    result = svc.accounts()
    assert imap_factory.calls == [] and smtp_factory.clients == []
    assert result["count"] == 1
    assert result["default"] == "work"
    assert result["allow_write"] is True
    entry = result["accounts"][0]
    assert entry["account"] == "work"
    assert entry["login"] == LOGIN
    assert entry["from_name"] == "Иван"
    assert entry["imap_host"] == "imap.example.com"
    assert entry["imap_port"] == 993
    assert entry["smtp_host"] == "smtp.example.com"
    assert entry["smtp_port"] == 465
    assert entry["smtp_starttls"] is False
    assert entry["default"] is True
    assert PASSWORD not in json.dumps(result, ensure_ascii=False)
    assert "password" not in entry and "password_kind" not in entry


def test_accounts_bad_file_usage(tmp_path, workspace, imap_factory):
    bad = tmp_path / "mail.json"
    bad.write_text("{not json", encoding="utf-8")
    svc = MailService(
        MailConfig(enabled=True),
        bad,
        imap_factory=imap_factory,
        workspace_root_fn=lambda: workspace,
        policy_getter=lambda: AllowPolicy(),
    )
    with pytest.raises(MailUsageError) as exc_info:
        svc.accounts()
    assert "mail.json" in str(exc_info.value)
    assert imap_factory.calls == []


def test_unknown_account_usage(service):
    with pytest.raises(MailUsageError) as exc_info:
        service.folders(account="ghost")
    assert "неизвестный аккаунт: ghost" in str(exc_info.value)
    assert PASSWORD not in str(exc_info.value)


# ── папки ───────────────────────────────────────────────────────────────────


def test_folders(service, conn, imap_factory):
    result = service.folders()
    assert result["account"] == "work"
    assert result["count"] == 2
    assert [f["name"] for f in result["folders"]] == ["INBOX", "Входящие"]
    assert imap_factory.calls[0]["host"] == "imap.example.com"
    assert imap_factory.calls[0]["timeout"] == 10.0
    assert conn.login_calls == [(LOGIN, PASSWORD)]
    assert conn.logout_calls == 1


# ── список и поиск ──────────────────────────────────────────────────────────


def test_list_messages_limit_and_order(service, conn):
    conn.search_response = ("OK", [b"1 2 3 4 5 6 7 8 9 10"])
    conn.headers = {str(i): header_bytes(f"Письмо {i}") for i in range(1, 11)}
    result = service.list_messages(limit=99)
    assert result["account"] == "work"
    assert result["folder"] == "INBOX"
    assert result["count"] == 5  # потолок max_list
    assert [m["uid"] for m in result["messages"]] == [10, 9, 8, 7, 6]
    assert conn.selects == [('"INBOX"', True)]
    assert all(cmd.upper() != "STORE" for cmd, _ in conn.uid_calls)

    conn.uid_calls.clear()
    result2 = service.list_messages(limit=2)
    assert [m["uid"] for m in result2["messages"]] == [10, 9]
    fetch_cmd, fetch_args = conn.uid_calls[1]
    assert fetch_args[0] == "10,9"


def test_list_messages_unread_only(service, conn):
    conn.search_response = ("OK", [b"5"])
    conn.headers = {"5": header_bytes("Непрочитанное")}
    result = service.list_messages(unread_only=True)
    assert result["count"] == 1
    search_call = [c for c in conn.uid_calls if c[0] == "SEARCH"][0]
    assert search_call[1] == (None, "UNSEEN")


def test_list_messages_validation(service, conn, imap_factory):
    for bad_limit in (0, -1, True, "5", 1.5):
        with pytest.raises(MailUsageError):
            service.list_messages(limit=bad_limit)
    with pytest.raises(MailUsageError):
        service.list_messages(unread_only="yes")
    with pytest.raises(MailUsageError):
        service.list_messages(folder="bad:folder")
    assert imap_factory.calls == []
    assert conn.uid_calls == []


def test_search_criteria_limit_and_response(service, conn):
    conn.search_response = ("OK", [b"101 102 103 104 105 106"])
    conn.headers = {str(i): header_bytes(f"Найдено {i}") for i in range(101, 107)}
    result = service.search(
        text="договор",
        from_="ivan",
        subject="счёт",
        since="2026-12-01",
        before="2026-12-17",
        unread=True,
        flagged=True,
        limit=99,
    )
    assert result["criteria"] == [
        'TEXT "договор"',
        'FROM "ivan"',
        'SUBJECT "счёт"',
        "SINCE 01-Dec-2026",
        "BEFORE 17-Dec-2026",
        "UNSEEN",
        "FLAGGED",
    ]
    assert result["count"] == 4  # потолок max_search_results
    assert [m["uid"] for m in result["messages"]] == [106, 105, 104, 103]
    search_call = [c for c in conn.uid_calls if c[0] == "SEARCH"][0]
    assert search_call[1] == (None, *result["criteria"])
    assert all(cmd.upper() != "STORE" for cmd, _ in conn.uid_calls)


def test_search_empty_criteria_is_all(service, conn):
    conn.search_response = ("OK", [b""])
    result = service.search()
    assert result["criteria"] == ["ALL"]
    assert result["messages"] == [] and result["count"] == 0


def test_search_rejects_bad_arguments(service, conn):
    with pytest.raises(MailUsageError):
        service.search(since="01.01.2026")
    with pytest.raises(MailUsageError):
        service.search(text='a"b')
    with pytest.raises(MailUsageError):
        service.search(to="a\x00b")
    with pytest.raises(MailUsageError):
        service.search(limit=0)
    assert conn.uid_calls == []


# ── чтение письма ───────────────────────────────────────────────────────────


def test_read_message_without_seen_and_truncation(service, conn):
    long_body = BODY_SECRET + " " + "x" * 1200
    conn.bodies["7"] = (
        build_raw_message(
            subject=SUBJECT_SECRET,
            body=long_body,
            cc="copy@example.com",
            attachments=(("отчёт.pdf", b"%PDF-1.4 data", "application", "pdf"),),
        ),
        len(build_raw_message(subject=SUBJECT_SECRET, body=long_body, cc="copy@example.com")),
    )
    result = service.read(uid="7", max_chars=500)
    assert result["account"] == "work"
    assert result["folder"] == "INBOX"
    assert result["uid"] == 7
    assert result["subject"] == SUBJECT_SECRET
    assert result["from"] == "Иван <ivan@example.com>"
    assert result["to"] == "user@example.com"
    assert result["cc"] == "copy@example.com"
    assert result["message_id"] == "<msg@example.com>"
    assert "17 Dec 2026" in result["date"] and "+0300" in result["date"]
    assert len(result["text"]) == 500
    assert result["truncated"] is True
    assert result["attachments"] == [
        {"filename": "отчёт.pdf", "content_type": "application/pdf", "size": len(b"%PDF-1.4 data")}
    ]
    # \Seen не ставится: readonly SELECT + BODY.PEEK[]
    assert conn.selects == [('"INBOX"', True)]
    assert all(cmd.upper() != "STORE" for cmd, _ in conn.uid_calls)
    fetch_call = [c for c in conn.uid_calls if c[0] == "FETCH"][0]
    assert "BODY.PEEK[]" in fetch_call[1][1]


def test_read_not_truncated_and_max_chars_clamped(service, conn):
    conn.bodies["7"] = (build_raw_message(body="short body"), 10)
    result = service.read(uid=7)
    assert result["text"] == "short body"
    assert result["truncated"] is False
    # max_chars больше потолка конфига — режется до max_chars конфига
    long_body = "z" * 1500
    conn.bodies["8"] = (build_raw_message(body=long_body), 10)
    result2 = service.read(uid=8, max_chars=5000)
    assert len(result2["text"]) == 1000
    assert result2["truncated"] is True


def test_read_html_only_and_invalid_uid(service, conn):
    conn.bodies["9"] = (
        build_raw_message(body="", html="<html><body><p>HTML текст</p><script>x()</script></body></html>"),
        10,
    )
    result = service.read(uid="9")
    assert "HTML текст" in result["text"]
    assert "x()" not in result["text"]
    for bad in ("abc", "", None, True):
        with pytest.raises(MailUsageError):
            service.read(uid=bad)
    with pytest.raises(MailUsageError):
        service.read(uid="7", max_chars=0)


# ── сохранение вложений ─────────────────────────────────────────────────────


def test_attachments_saved_dedup_skip_and_limits(service, conn, workspace, policy):
    raw = build_raw_message(
        body="body",
        attachments=(
            ("a.txt", b"first", "text", "plain"),
            ("big.bin", b"B" * 150, "application", "octet-stream"),
            ("a.txt", b"second", "text", "plain"),
            ("c.txt", b"third", "text", "plain"),
        ),
    )
    conn.bodies["10"] = (raw, len(raw))
    # существующий файл не перезаписывается
    (workspace / "incoming").mkdir()
    (workspace / "incoming" / "a.txt").write_text("old", encoding="utf-8")

    result = service.attachments(uid="10", dest="incoming")
    assert result["account"] == "work"
    assert result["uid"] == 10
    assert result["count"] == 2  # max_attachments=2
    assert [s["filename"] for s in result["saved"]] == ["a_2.txt", "a_3.txt"]
    assert (workspace / "incoming" / "a.txt").read_text(encoding="utf-8") == "old"
    assert (workspace / "incoming" / "a_2.txt").read_bytes() == b"first"
    assert (workspace / "incoming" / "a_3.txt").read_bytes() == b"second"
    for saved in result["saved"]:
        assert Path(saved["path"]).is_relative_to(workspace)
        assert saved["size"] == len((Path(saved["path"]).read_bytes()))
    skipped = {item["filename"]: item["reason"] for item in result["skipped"]}
    assert "big.bin" in skipped
    assert "mail.max_attachment_bytes" in skipped["big.bin"]
    assert "c.txt" in skipped
    assert "mail.max_attachments" in skipped["c.txt"]
    # политика проверена на запись, каталог внутри workspace
    assert any(mode == "write" and str(workspace) in path for path, mode in policy.calls)
    # readonly чтение
    assert all(readonly is True for _, readonly in conn.selects)


def test_attachments_rejects_outside_workspace(service, conn, workspace, tmp_path, policy):
    raw = build_raw_message(body="x")
    conn.bodies["10"] = (raw, len(raw))
    for bad_dest in ("../escape", "a/../../escape", str(tmp_path / "outside"), "bad\x00dir", ""):
        with pytest.raises(MailUsageError):
            service.attachments(uid="10", dest=bad_dest)
    # политика запретила запись
    policy.allowed = False
    with pytest.raises(MailUsageError) as exc_info:
        service.attachments(uid="10", dest="incoming")
    assert "политикой" in str(exc_info.value)
    assert conn.selects == []


def test_attachments_creates_dest_directory(service, conn, workspace):
    raw = build_raw_message(
        body="body", attachments=(("good.txt", b"ok", "text", "plain"),)
    )
    conn.bodies["11"] = (raw, len(raw))
    result = service.attachments(uid=11, dest="nested/deep")
    assert result["count"] == 1
    target = workspace / "nested" / "deep" / "good.txt"
    assert target.read_bytes() == b"ok"
    assert result["saved"][0]["filename"] == "good.txt"


# ── запись: allow_write=false ───────────────────────────────────────────────


def test_write_disabled_blocks_flag_move_send(make_service, conn, imap_factory, smtp_factory, workspace):
    svc = make_service(allow_write=False)
    with pytest.raises(MailUsageError) as exc_info:
        svc.flag("5", "seen")
    assert str(exc_info.value) == "почта: запись выключена (mail.allow_write: true)"
    with pytest.raises(MailUsageError) as exc_info:
        svc.move("5", "Archive")
    assert str(exc_info.value) == "почта: запись выключена (mail.allow_write: true)"
    with pytest.raises(MailUsageError) as exc_info:
        svc.send("a@b.ru", "Тема", "Текст")
    assert str(exc_info.value) == "почта: запись выключена (mail.allow_write: true)"
    assert imap_factory.calls == []
    assert smtp_factory.clients == []
    assert conn.uid_calls == []


# ── флаги и перемещение ─────────────────────────────────────────────────────


def test_flag_with_allow_write(service, conn):
    result = service.flag(uid="5", flag="seen")
    assert result == {
        "ok": True,
        "account": "work",
        "folder": "INBOX",
        "uid": 5,
        "flag": "seen",
    }
    assert conn.selects == [('"INBOX"', False)]
    assert conn.uid_calls[0] == ("STORE", ("5", "+FLAGS", "(\\Seen)"))


def test_flag_validation(service, conn):
    with pytest.raises(MailUsageError):
        service.flag("5", "deleted")
    with pytest.raises(MailUsageError):
        service.flag("abc", "seen")
    with pytest.raises(MailUsageError):
        service.flag("5", "seen", folder='bad"folder')
    assert conn.uid_calls == []


def test_move_with_allow_write(service, conn):
    result = service.move(uid="5", target="Archive")
    assert result == {
        "ok": True,
        "account": "work",
        "folder": "INBOX",
        "uid": 5,
        "target": "Archive",
    }
    assert conn.selects == [('"INBOX"', False)]
    assert [cmd for cmd, _ in conn.uid_calls] == ["MOVE"]
    assert conn.uid_calls[0][1] == ("5", '"Archive"')
    assert conn.expunges == 0


# ── отправка ────────────────────────────────────────────────────────────────


def test_send_with_reply_attachment_and_smtp(service, conn, smtp_factory, workspace):
    (workspace / "doc.pdf").write_bytes(b"%PDF-1.4 data")
    conn.reply_headers["42"] = (
        "Message-ID: <orig@example.com>\r\n"
        "References: <root@example.com>\r\n"
        "Subject: Re: вопрос\r\n\r\n"
    ).encode("utf-8")
    result = service.send(
        to="petr@example.com",
        subject="Ответ на письмо",
        text="Тело ответа",
        cc="copy@example.com",
        bcc="hidden@example.com",
        reply_to_uid="42",
        attachments=["doc.pdf"],
    )
    assert result["ok"] is True
    assert result["sent"] is True
    assert result["account"] == "work"
    assert result["to"] == "petr@example.com"
    assert result["cc"] == "copy@example.com"
    assert result["subject"] == "Ответ на письмо"
    assert result["message_id"].startswith("<") and result["message_id"].endswith("@example.com>")
    assert result["attachments"] == 1

    assert len(smtp_factory.clients) == 1
    client = smtp_factory.clients[0]
    assert client.host == "smtp.example.com" and client.port == 465
    assert client.timeout == 10.0 and client.context is not None
    assert client.started_tls is False
    assert client.login_calls == [(LOGIN, PASSWORD)]
    assert client.quit_calls == 1
    assert len(client.sent) == 1
    msg = client.sent[0]
    assert "petr@example.com" in str(msg["To"])
    assert msg["Cc"] == "copy@example.com"
    assert msg["Bcc"] == "hidden@example.com"
    assert msg["Subject"] == "Ответ на письмо"
    assert msg["In-Reply-To"] == "<orig@example.com>"
    assert msg["References"] == "<root@example.com> <orig@example.com>"
    assert LOGIN in str(msg["From"])
    attachments = list(msg.iter_attachments())
    assert len(attachments) == 1
    assert attachments[0].get_filename() == "doc.pdf"
    assert attachments[0].get_content_type() == "application/pdf"
    # заголовки читались readonly
    assert all(readonly is True for _, readonly in conn.selects)
    assert any(
        cmd == "FETCH" and "HEADER.FIELDS (MESSAGE-ID REFERENCES SUBJECT)" in args[1]
        for cmd, args in conn.uid_calls
    )
    assert all(cmd.upper() != "STORE" for cmd, _ in conn.uid_calls)


def test_send_starttls_account(tmp_path, workspace, imap_factory, smtp_factory):
    accounts = write_accounts_file(tmp_path, smtp_starttls=True, smtp_port=587)
    svc = MailService(
        MailConfig(enabled=True, allow_write=True),
        accounts,
        imap_factory=imap_factory,
        smtp_factory=smtp_factory,
        workspace_root_fn=lambda: workspace,
        policy_getter=lambda: AllowPolicy(),
    )
    svc.send("a@b.ru", "Тема", "Текст")
    client = smtp_factory.clients[0]
    assert client.started_tls is True and client.tls_context is not None
    assert client.port == 587


def test_send_validation_errors(service, workspace, tmp_path, smtp_factory, imap_factory):
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"outside")
    (workspace / "small.txt").write_bytes(b"ok")
    (workspace / "big.bin").write_bytes(b"B" * 200)
    (workspace / ".env").write_text("TOKEN=1", encoding="utf-8")
    (workspace / "my_password.txt").write_text("x", encoding="utf-8")
    for name in ("one.txt", "two.txt", "three.txt"):
        (workspace / name).write_bytes(b"x")

    bad_calls = [
        dict(to="", subject="S", text="T"),
        dict(to="no-at", subject="S", text="T"),
        dict(to="a@b.ru", subject="S\nBcc: x@y.ru", text="T"),
        dict(to="a@b.ru", subject="S" * 501, text="T"),
        dict(to="a@b.ru", subject="S", text="T" * 50001),
        dict(to="a@b.ru", subject="S", text="   "),
        dict(to="a@b.ru", subject="S", text="T", attachments=[str(outside)]),
        dict(to="a@b.ru", subject="S", text="T", attachments=["../outside.txt"]),
        dict(to="a@b.ru", subject="S", text="T", attachments=[".env"]),
        dict(to="a@b.ru", subject="S", text="T", attachments=["my_password.txt"]),
        dict(to="a@b.ru", subject="S", text="T", attachments=["big.bin"]),
        dict(to="a@b.ru", subject="S", text="T", attachments=["missing.txt"]),
        dict(to="a@b.ru", subject="S", text="T", attachments=["one.txt", "two.txt", "three.txt"]),
    ]
    for kwargs in bad_calls:
        with pytest.raises(MailUsageError):
            service.send(**kwargs)
    assert smtp_factory.clients == []
    assert imap_factory.calls == []


def test_send_attachment_policy_read_denied(service, workspace, policy, smtp_factory):
    (workspace / "doc.txt").write_bytes(b"ok")
    policy.allowed = False
    with pytest.raises(MailUsageError) as exc_info:
        service.send("a@b.ru", "Тема", "Текст", attachments=["doc.txt"])
    assert "политикой" in str(exc_info.value)
    assert smtp_factory.clients == []


def test_send_via_smtp_direct_ssl_context_and_refused(workspace):
    from prokop.mail import smtp as smtp_mod
    from prokop.mail.accounts import Account

    created: list = []

    class Client:
        def __init__(self, host, port, timeout=None, context=None):
            self.host = host
            self.port = port
            self.timeout = timeout
            self.context = context
            self.login_calls: list = []
            self.quit_calls = 0
            self.refused: dict = {}
            created.append(self)

        def login(self, login, password):
            self.login_calls.append((login, password))

        def send_message(self, message):
            return self.refused

        def quit(self):
            self.quit_calls += 1

    account = Account(
        name="work",
        login=LOGIN,
        password=PASSWORD,
        imap_host="imap.example.com",
        smtp_host="smtp.example.com",
    )
    message = build_raw_message()
    custom_context = object()
    assert (
        smtp_mod.send_via_smtp(
            account,
            message,
            timeout=5.0,
            ssl_context=custom_context,
            smtp_ssl_factory=Client,
        )
        is True
    )
    client = created[0]
    assert client.host == "smtp.example.com"
    assert client.port == 465 and client.timeout == 5.0
    assert client.context is custom_context
    assert client.login_calls == [(LOGIN, PASSWORD)]
    assert client.quit_calls == 1

    class RefusingClient(Client):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.refused = {"bad@example.com": (550, b"no")}

    with pytest.raises(MailRuntimeError) as exc_info:
        smtp_mod.send_via_smtp(
            account,
            message,
            timeout=5.0,
            ssl_context=custom_context,
            smtp_ssl_factory=RefusingClient,
        )
    assert str(exc_info.value) == "SMTP: не удалось отправить письмо (аккаунт work)"
    assert created[-1].quit_calls == 1


def test_send_smtp_failure_generic(service, smtp_factory, workspace):
    smtp_factory.fail_send = RuntimeError(f"550 отказ сервера {PASSWORD} {BODY_SECRET}")
    with pytest.raises(MailRuntimeError) as exc_info:
        service.send("a@b.ru", "Тема", "Текст")
    message = str(exc_info.value)
    assert message == "SMTP: не удалось отправить письмо (аккаунт work)"
    assert PASSWORD not in message and BODY_SECRET not in message
    assert smtp_factory.clients[0].quit_calls == 1


# ── безопасность логов и редакция ошибок ────────────────────────────────────


def test_logs_have_no_secrets_body_or_subject(make_service, conn, workspace, caplog):
    svc = make_service()
    body = f"{BODY_SECRET} " + "y" * 100
    conn.bodies["7"] = (build_raw_message(subject=SUBJECT_SECRET, body=body), 10)
    conn.headers = {"7": header_bytes(SUBJECT_SECRET)}
    conn.search_response = ("OK", [b"7"])
    with caplog.at_level(logging.DEBUG):
        svc.list_messages(limit=1)
        svc.read(uid="7")
        svc.send("a@b.ru", SUBJECT_SECRET, BODY_SECRET)
    text = caplog.text
    assert PASSWORD not in text
    assert LOGIN not in text
    assert BODY_SECRET not in text
    assert SUBJECT_SECRET not in text
    assert "mail: list account=work folder=INBOX count=1 ms=" in text
    assert "mail: read account=work folder=INBOX count=1 ms=" in text
    assert "mail: send account=work folder=INBOX count=1 ms=" in text


def test_error_scrubs_password(make_service, conn, caplog):
    svc = make_service()
    conn.uid_error = MailUsageError(f"утечка пароля {PASSWORD} в тексте")
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(MailUsageError) as exc_info:
            svc.list_messages()
    assert PASSWORD not in str(exc_info.value)
    assert "***" in str(exc_info.value)
    assert PASSWORD not in caplog.text


def test_too_large_message_error(make_service, conn):
    svc = make_service(max_message_bytes=50)
    raw = b"x" * 100
    conn.bodies["7"] = (raw, len(raw))
    with pytest.raises(MailRuntimeError) as exc_info:
        svc.read(uid="7")
    assert str(exc_info.value) == "письмо больше лимита mail.max_message_bytes"
