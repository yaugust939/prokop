"""Тесты IMAP-клиента на фейковом соединении (без сети)."""

from __future__ import annotations

import imaplib
import logging
from email.header import Header

import pytest

from prokop.mail.accounts import Account
from prokop.mail.config import MailRuntimeError, MailUsageError
from prokop.mail.imap import (
    MailImap,
    build_search_criteria,
    imap_date,
    normalize_uid,
    validate_folder_name,
    validate_search_tokens,
)

PASSWORD = "IMAP-SECRET-PASSWORD-42"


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


def make_account(**extra) -> Account:
    data = {
        "name": "work",
        "login": "ivan@example.com",
        "password": PASSWORD,
        "imap_host": "imap.example.com",
        "imap_port": 993,
        "smtp_host": "smtp.example.com",
        "smtp_port": 465,
    }
    data.update(extra)
    return Account(**data)


def header_bytes(subject: str, *, sender: str = "Иван <ivan@example.com>", to: str = "user@example.com", message_id: str = "<mid@example.com>") -> bytes:
    encoded_subject = Header(subject, "utf-8").encode()
    encoded_from = Header(sender, "utf-8").encode()
    lines = [
        "Date: Wed, 17 Dec 2026 10:00:00 +0300",
        f"From: {encoded_from}",
        f"To: {to}",
        f"Subject: {encoded_subject}",
        f"Message-ID: {message_id}",
        "",
        "",
    ]
    return "\r\n".join(lines).encode("utf-8")


class FakeConnection:
    """Минимальная имитация ``imaplib.IMAP4_SSL`` для тестов."""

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
                b'(\\HasNoChildren \\Sent) "/" "&BBIERQQ+BDQETwRJBDgENQ-"',
                b'(\\Noselect) NIL ""',
            ],
        )
        self.search_response = ("OK", [b"101 102 103"])
        self.headers: dict[str, bytes] = {}
        self.bodies: dict[str, tuple[bytes, int]] = {}
        self.reply_headers: dict[str, bytes] = {}
        self.select_ok = True
        self.store_ok = True
        self.copy_ok = True
        self.search_ok = True
        self.login_error: Exception | None = None
        self.uid_error: Exception | None = None
        self.list_error: Exception | None = None
        self.empty_fetch = False
        self.capabilities: list[str] = ["IMAP4rev1", "UIDPLUS", "MOVE"]
        self.capability_response = None
        self.capability_error: Exception | None = None
        self.move_ok = True
        self.move_response = None
        self.uid_expunge_ok = True
        self.uid_expunges: list[str] = []
        self.capability_calls = 0

    def login(self, login: str, password: str):
        self.login_calls.append((login, password))
        if self.login_error is not None:
            raise self.login_error
        return ("OK", [b"logged in"])

    def logout(self):
        self.logout_calls += 1
        return ("BYE", [b"bye"])

    def list(self):
        if self.list_error is not None:
            raise self.list_error
        return self.list_response

    def select(self, mailbox: str = "INBOX", readonly: bool = False):
        self.selects.append((mailbox, readonly))
        if not self.select_ok:
            return ("NO", [b"mailbox does not exist"])
        return ("OK", [b"1"])

    def uid(self, command: str, *args):
        self.uid_calls.append((command, args))
        if self.uid_error is not None:
            raise self.uid_error
        cmd = command.upper()
        if cmd == "SEARCH":
            if not self.search_ok:
                return ("NO", [b"search failed"])
            return self.search_response
        if cmd == "FETCH":
            if self.empty_fetch:
                return ("OK", [None])
            uid_csv = str(args[0])
            query = str(args[1]) if len(args) > 1 else ""
            items = []
            for uid in [part.strip() for part in uid_csv.split(",") if part.strip()]:
                if "HEADER.FIELDS (DATE FROM TO SUBJECT MESSAGE-ID)" in query:
                    if uid not in self.headers:
                        continue
                    raw = self.headers[uid]
                    meta = (
                        f'1 (UID {uid} FLAGS (\\Seen \\Flagged) RFC822.SIZE {len(raw)} '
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
            if not self.store_ok:
                return ("NO", [b"store failed"])
            return ("OK", [b"1"])
        if cmd == "COPY":
            if not self.copy_ok:
                return ("NO", [b"[TRYCREATE] no such mailbox"])
            return ("OK", [b"[COPYUID 2 1 2]"])
        if cmd == "MOVE":
            if self.move_response is not None:
                return self.move_response
            if not self.move_ok:
                return ("NO", [b"move failed"])
            return ("OK", [b"[COPYUID 2 1 2]"])
        if cmd == "EXPUNGE":
            self.uid_expunges.append(str(args[0]) if args else "")
            if not self.uid_expunge_ok:
                return ("NO", [b"[NO] expunge failed"])
            return ("OK", [b"1"])
        return ("OK", [b""])

    def capability(self):
        self.capability_calls += 1
        if self.capability_error is not None:
            raise self.capability_error
        if self.capability_response is not None:
            return self.capability_response
        return ("OK", [" ".join(self.capabilities).encode("ascii")])

    def expunge(self):
        self.expunges += 1
        return ("OK", [b"1"])


def open_imap(conn: FakeConnection, **kwargs):
    captured: dict = {}

    def factory(host, port, ssl_context=None, timeout=None):
        captured.update(
            host=host,
            port=port,
            ssl_context=ssl_context,
            timeout=timeout,
            calls=captured.get("calls", 0) + 1,
        )
        return conn

    imap = MailImap(make_account(), factory=factory, **kwargs)
    return imap, captured


# ── базовое соединение ──────────────────────────────────────────────────────


def test_context_manager_login_logout_and_factory():
    conn = FakeConnection()
    imap, captured = open_imap(conn, timeout=15.0)
    with imap:
        assert conn.login_calls == [("ivan@example.com", PASSWORD)]
    assert conn.logout_calls == 1
    assert captured["host"] == "imap.example.com"
    assert captured["port"] == 993
    assert captured["timeout"] == 15.0
    assert captured["ssl_context"] is not None
    assert captured["calls"] == 1


def test_context_manager_logout_on_exception():
    conn = FakeConnection()
    imap, _ = open_imap(conn)
    with pytest.raises(MailUsageError):
        with imap:
            imap.fetch_message("INBOX", "abc", 1000)
    assert conn.logout_calls == 1


def test_login_error_generic_without_secrets(caplog):
    conn = FakeConnection()
    conn.login_error = imaplib.IMAP4.error(f"LOGIN failed for password {PASSWORD}")
    imap, _ = open_imap(conn)
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(MailRuntimeError) as exc_info:
            with imap:
                pass
    message = str(exc_info.value)
    assert message == "IMAP: не удалось войти в аккаунт work"
    assert PASSWORD not in message
    assert PASSWORD not in caplog.text
    assert conn.logout_calls == 1  # best-effort после отказа входа


def test_connect_error_generic():
    def factory(host, port, ssl_context=None, timeout=None):
        raise OSError("connection refused: secret detail")

    imap = MailImap(make_account(), factory=factory)
    with pytest.raises(MailRuntimeError) as exc_info:
        with imap:
            pass
    assert "IMAP: не удалось подключиться" in str(exc_info.value)
    assert "secret detail" not in str(exc_info.value)


def test_operation_error_generic():
    conn = FakeConnection()
    conn.uid_error = OSError(f"network down {PASSWORD}")
    imap, _ = open_imap(conn)
    with pytest.raises(MailRuntimeError) as exc_info:
        with imap:
            imap.list_messages("INBOX", 5)
    message = str(exc_info.value)
    assert "IMAP: операция не удалась" in message
    assert PASSWORD not in message


def test_require_connection_without_context():
    imap = MailImap(make_account())
    with pytest.raises(MailRuntimeError):
        imap.list_folders()


# ── папки ───────────────────────────────────────────────────────────────────


def test_list_folders_mutf7_and_parse():
    conn = FakeConnection()
    imap, _ = open_imap(conn)
    with imap:
        folders = imap.list_folders()
    assert folders[0] == {
        "name": "INBOX",
        "raw": "INBOX",
        "flags": ["\\HasNoChildren"],
        "separator": "/",
    }
    assert folders[1]["name"] == "Входящие"
    assert folders[1]["raw"] == "&BBIERQQ+BDQETwRJBDgENQ-"
    assert folders[1]["flags"] == ["\\HasNoChildren", "\\Sent"]
    assert folders[2] == {
        "name": "",
        "raw": "",
        "flags": ["\\Noselect"],
        "separator": "",
    }


def test_list_folders_garbage_skipped():
    conn = FakeConnection()
    conn.list_response = ("OK", [b"garbage line", None, b'(\\HasNoChildren) NIL "INBOX"'])
    imap, _ = open_imap(conn)
    with imap:
        folders = imap.list_folders()
    assert len(folders) == 1 and folders[0]["name"] == "INBOX"


# ── список и поиск ──────────────────────────────────────────────────────────


def test_list_messages_readonly_peek_and_order():
    conn = FakeConnection()
    conn.search_response = ("OK", [b"101 102 103"])
    conn.headers = {
        "101": header_bytes("Первое"),
        "102": header_bytes("Второе"),
        "103": header_bytes("Третье"),
    }
    imap, _ = open_imap(conn)
    with imap:
        messages = imap.list_messages("INBOX", 2)
    assert conn.selects == [('"INBOX"', True)]
    assert conn.uid_calls[0] == ("SEARCH", (None, "ALL"))
    fetch_cmd, fetch_args = conn.uid_calls[1]
    assert fetch_cmd == "FETCH"
    assert fetch_args[0] == "103,102"
    assert "BODY.PEEK[HEADER.FIELDS (DATE FROM TO SUBJECT MESSAGE-ID)]" in fetch_args[1]
    assert [m["uid"] for m in messages] == [103, 102]
    assert messages[0]["subject"] == "Третье"
    assert messages[0]["from"] == "Иван <ivan@example.com>"
    assert messages[0]["to"] == "user@example.com"
    assert messages[0]["message_id"] == "<mid@example.com>"
    assert messages[0]["date"].startswith("Wed, 17 Dec 2026")
    assert messages[0]["flags"] == ["\\Seen", "\\Flagged"]
    assert messages[0]["size"] > 0
    # никаких STORE — \Seen не ставится
    assert all(cmd.upper() != "STORE" for cmd, _ in conn.uid_calls)


def test_list_messages_unread_only_and_empty():
    conn = FakeConnection()
    conn.headers = {"101": header_bytes("A")}
    imap, _ = open_imap(conn)
    with imap:
        messages = imap.list_messages("INBOX", 5, unread_only=True)
    assert conn.uid_calls[0] == ("SEARCH", (None, "UNSEEN"))
    assert conn.selects == [('"INBOX"', True)]
    assert len(messages) == 1

    conn2 = FakeConnection()
    conn2.search_response = ("OK", [b""])
    imap2, _ = open_imap(conn2)
    with imap2:
        assert imap2.list_messages("INBOX", 5) == []


def test_list_messages_chunks_of_25():
    conn = FakeConnection()
    uids = " ".join(str(i) for i in range(1, 31))
    conn.search_response = ("OK", [uids.encode()])
    conn.headers = {str(i): header_bytes(f"Письмо {i}") for i in range(1, 31)}
    imap, _ = open_imap(conn)
    with imap:
        messages = imap.list_messages("INBOX", 30)
    fetch_calls = [(cmd, args) for cmd, args in conn.uid_calls if cmd == "FETCH"]
    assert len(fetch_calls) == 2
    assert len(fetch_calls[0][1][0].split(",")) == 25
    assert len(fetch_calls[1][1][0].split(",")) == 5
    assert len(messages) == 30
    assert messages[0]["uid"] == 30 and messages[-1]["uid"] == 1


def test_search_messages_criteria_and_readonly():
    conn = FakeConnection()
    conn.search_response = ("OK", [b"500"])
    conn.headers = {"500": header_bytes("Найдено")}
    imap, _ = open_imap(conn)
    with imap:
        messages = imap.search_messages(
            "INBOX",
            ['FROM "ivan@example.com"', "SINCE 17-Dec-2026", "UNSEEN"],
            10,
        )
    assert conn.selects == [('"INBOX"', True)]
    search_call = [c for c in conn.uid_calls if c[0] == "SEARCH"][0]
    assert search_call[1] == (
        None,
        'FROM "ivan@example.com"',
        "SINCE 17-Dec-2026",
        "UNSEEN",
    )
    assert messages[0]["uid"] == 500
    assert messages[0]["subject"] == "Найдено"
    assert all(cmd.upper() != "STORE" for cmd, _ in conn.uid_calls)


def test_search_messages_rejects_bad_criteria():
    conn = FakeConnection()
    imap, _ = open_imap(conn)
    with pytest.raises(MailUsageError):
        with imap:
            imap.search_messages("INBOX", ['FROM "a"b"'], 10)
    assert conn.uid_calls == []


def test_list_limit_validation():
    conn = FakeConnection()
    imap, _ = open_imap(conn)
    with imap:
        for bad in (0, -1, True, 1.5, "5"):
            with pytest.raises(MailUsageError):
                imap.list_messages("INBOX", bad)
        with pytest.raises(MailUsageError):
            imap.list_messages("INBOX", 1, unread_only="yes")
    assert conn.uid_calls == []


# ── критерии и даты ─────────────────────────────────────────────────────────


def test_imap_date():
    assert imap_date("2026-12-17") == "17-Dec-2026"
    assert imap_date("2026-01-05") == "05-Jan-2026"
    for bad in ("2026-13-01", "2026-02-30", "17.12.2026", "20261217", "", 123):
        with pytest.raises(MailUsageError):
            imap_date(bad)


def test_build_search_criteria():
    assert build_search_criteria() == ["ALL"]
    assert build_search_criteria(
        text="договор",
        from_="ivan@example.com",
        to="petr@example.com",
        subject="счёт",
        since="2026-12-01",
        before="2026-12-17",
        unread=True,
        flagged=True,
    ) == [
        'TEXT "договор"',
        'FROM "ivan@example.com"',
        'TO "petr@example.com"',
        'SUBJECT "счёт"',
        "SINCE 01-Dec-2026",
        "BEFORE 17-Dec-2026",
        "UNSEEN",
        "FLAGGED",
    ]
    # пустые строки игнорируются
    assert build_search_criteria(text="  ", subject=None) == ["ALL"]
    for bad in ('a"b', "a\r\nb", "a\x00b"):
        with pytest.raises(MailUsageError):
            build_search_criteria(text=bad)
    with pytest.raises(MailUsageError):
        build_search_criteria(from_=123)  # type: ignore[arg-type]
    with pytest.raises(MailUsageError):
        build_search_criteria(since="2026-99-99")
    with pytest.raises(MailUsageError):
        build_search_criteria(unread="yes")  # type: ignore[arg-type]
    with pytest.raises(MailUsageError):
        build_search_criteria(flagged=1)  # type: ignore[arg-type]
    with pytest.raises(MailUsageError):
        build_search_criteria(text="x" * 501)


def test_validate_search_tokens():
    assert validate_search_tokens(["UNSEEN", 'from "a@b.ru"']) == [
        "UNSEEN",
        'FROM "a@b.ru"',
    ]
    assert validate_search_tokens("SINCE 01-dec-2026") == ["SINCE 01-Dec-2026"]
    assert validate_search_tokens([]) == ["ALL"]
    for bad in [
        ['FROM "a"b"'],
        ["SINCE 2026-12-01"],
        ["SINCE 31-Feb-2026"],
        ["BEFORE 99-Xxx-2026"],
        ["BOGUS"],
        ["FROM \"a\r\nb\""],
    ]:
        with pytest.raises(MailUsageError):
            validate_search_tokens(bad)
    with pytest.raises(MailUsageError):
        validate_search_tokens([123])
    with pytest.raises(MailUsageError):
        validate_search_tokens(42)


# ── письмо и заголовки ──────────────────────────────────────────────────────


def test_fetch_message_readonly_and_peek():
    conn = FakeConnection()
    raw = b"Subject: Test\r\n\r\nBody"
    conn.bodies = {"7": (raw, len(raw))}
    imap, _ = open_imap(conn)
    with imap:
        data = imap.fetch_message("INBOX", 7, 1000)
    assert data == raw
    assert conn.selects == [('"INBOX"', True)]
    fetch_call = conn.uid_calls[0]
    assert fetch_call[0] == "FETCH"
    assert fetch_call[1] == ("7", "(RFC822.SIZE BODY.PEEK[])")
    assert all(cmd.upper() != "STORE" for cmd, _ in conn.uid_calls)


def test_fetch_message_too_large_and_missing():
    conn = FakeConnection()
    conn.bodies = {"7": (b"x" * 500, 5000)}
    imap, _ = open_imap(conn)
    with pytest.raises(MailRuntimeError) as exc_info:
        with imap:
            imap.fetch_message("INBOX", "7", 1000)
    assert str(exc_info.value) == "письмо больше лимита mail.max_message_bytes"

    # фактический размер больше лимита, даже если RFC822.SIZE меньше
    conn2 = FakeConnection()
    conn2.bodies = {"7": (b"x" * 2000, 100)}
    imap2, _ = open_imap(conn2)
    with pytest.raises(MailRuntimeError) as exc_info:
        with imap2:
            imap2.fetch_message("INBOX", "7", 1000)
    assert str(exc_info.value) == "письмо больше лимита mail.max_message_bytes"

    conn3 = FakeConnection()
    imap3, _ = open_imap(conn3)
    with pytest.raises(MailUsageError) as exc_info:
        with imap3:
            imap3.fetch_message("INBOX", "999", 1000)
    assert "письмо не найдено" in str(exc_info.value)


def test_fetch_message_uid_validation():
    for bad in ("abc", "", "12a", "../1", True, None, -1):
        with pytest.raises(MailUsageError):
            normalize_uid(bad)
    assert normalize_uid(42) == "42"
    assert normalize_uid(" 42 ") == "42"


def test_fetch_headers_readonly():
    conn = FakeConnection()
    raw = b"Message-ID: <a@b>\r\nReferences: <r@b>\r\nSubject: Re: x\r\n\r\n"
    conn.reply_headers = {"9": raw}
    imap, _ = open_imap(conn)
    with imap:
        data = imap.fetch_headers("INBOX", "9")
    assert data == raw
    assert conn.selects == [('"INBOX"', True)]
    fetch_call = conn.uid_calls[0]
    assert "BODY.PEEK[HEADER.FIELDS (MESSAGE-ID REFERENCES SUBJECT)]" in fetch_call[1][1]
    assert all(cmd.upper() != "STORE" for cmd, _ in conn.uid_calls)


def test_fetch_headers_missing():
    conn = FakeConnection()
    imap, _ = open_imap(conn)
    with pytest.raises(MailUsageError):
        with imap:
            imap.fetch_headers("INBOX", "9")


# ── папки: MUTF-7 и запреты ─────────────────────────────────────────────────


def test_folder_validation_and_mutf7_quoting():
    assert validate_folder_name("Входящие") == "Входящие"
    for bad in ("", "   ", 'a"b', "a:b", "a\rb", "a\nb", "a\x00b", None, 5):
        with pytest.raises(MailUsageError):
            validate_folder_name(bad)
    conn = FakeConnection()
    conn.headers = {"1": header_bytes("x")}
    imap, _ = open_imap(conn)
    with imap:
        imap.list_messages("Входящие", 1)
    assert conn.selects[0] == ('"&BBIERQQ+BDQETwRJBDgENQ-"', True)


def test_select_missing_folder_is_usage():
    conn = FakeConnection()
    conn.select_ok = False
    imap, _ = open_imap(conn)
    with pytest.raises(MailUsageError) as exc_info:
        with imap:
            imap.list_messages("Нет такой", 1)
    assert "папка не найдена" in str(exc_info.value)


# ── явные операции записи ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    "flag,op,imap_flag",
    [
        ("seen", "+FLAGS", "(\\Seen)"),
        ("unseen", "-FLAGS", "(\\Seen)"),
        ("flagged", "+FLAGS", "(\\Flagged)"),
        ("unflagged", "-FLAGS", "(\\Flagged)"),
    ],
)
def test_set_flag(flag, op, imap_flag):
    conn = FakeConnection()
    imap, _ = open_imap(conn)
    with imap:
        assert imap.set_flag("INBOX", "5", flag) is True
    assert conn.selects == [('"INBOX"', False)]
    assert conn.uid_calls[0] == ("STORE", ("5", op, imap_flag))


def test_set_flag_validation():
    conn = FakeConnection()
    imap, _ = open_imap(conn)
    with imap:
        with pytest.raises(MailUsageError):
            imap.set_flag("INBOX", "5", "deleted")
        with pytest.raises(MailUsageError):
            imap.set_flag('bad"folder', "5", "seen")
    assert conn.uid_calls == []


def test_move_prefers_server_move_uid():
    conn = FakeConnection()
    conn.capabilities = ["IMAP4rev1", "UIDPLUS", "MOVE"]
    imap, _ = open_imap(conn)
    with imap:
        assert imap.move("INBOX", "5", "Archive") is True
    assert conn.capability_calls == 1
    assert conn.selects == [('"INBOX"', False)]
    assert conn.uid_calls == [("MOVE", ("5", '"Archive"'))]
    # MOVE не делает COPY/STORE и никаких EXPUNGE (в т.ч. папочных)
    assert conn.expunges == 0
    assert conn.uid_expunges == []


def test_move_uidplus_copy_store_uid_expunge_only():
    conn = FakeConnection()
    conn.capabilities = ["IMAP4rev1", "UIDPLUS"]
    imap, _ = open_imap(conn)
    with imap:
        assert imap.move("INBOX", "5", "Archive") is True
    assert conn.selects == [('"INBOX"', False)]
    assert [cmd for cmd, _ in conn.uid_calls] == ["COPY", "STORE", "EXPUNGE"]
    assert conn.uid_calls[0] == ("COPY", ("5", '"Archive"'))
    assert conn.uid_calls[1] == ("STORE", ("5", "+FLAGS", "(\\Deleted)"))
    # UID EXPUNGE строго нужного UID; папочный expunge() не вызывается,
    # поэтому соседние письма с \Deleted не затрагиваются
    assert conn.uid_calls[2] == ("EXPUNGE", ("5",))
    assert conn.uid_expunges == ["5"]
    assert conn.expunges == 0


def test_move_without_safe_capabilities_makes_no_mutations():
    for caps in (["IMAP4rev1"], [], ["IMAP4rev1", "IDLE"]):
        conn = FakeConnection()
        conn.capabilities = caps
        imap, _ = open_imap(conn)
        with pytest.raises(MailRuntimeError) as exc_info:
            with imap:
                imap.move("INBOX", "5", "Archive")
        assert "MOVE/UIDPLUS" in str(exc_info.value)
        assert conn.uid_calls == []
        assert conn.expunges == 0
        assert conn.uid_expunges == []


def test_move_capability_error_treated_as_unsupported():
    conn = FakeConnection()
    conn.capability_error = OSError("capability down")
    imap, _ = open_imap(conn)
    with pytest.raises(MailRuntimeError) as exc_info:
        with imap:
            imap.move("INBOX", "2", "Archive")
    assert "MOVE/UIDPLUS" in str(exc_info.value)
    assert conn.uid_calls == []
    assert conn.expunges == 0


def test_move_capability_parser_variants():
    from prokop.mail.imap import parse_capabilities

    assert parse_capabilities(("OK", [b"IMAP4rev1 move UIDPLUS"])) == {
        "IMAP4REV1",
        "MOVE",
        "UIDPLUS",
    }
    assert parse_capabilities(("OK", ["IMAP4rev1", "MOVE"])) == {"IMAP4REV1", "MOVE"}
    assert parse_capabilities(("OK", "IMAP4rev1 [UIDPLUS]")) == {
        "IMAP4REV1",
        "UIDPLUS",
    }
    assert parse_capabilities(("NO", [b"MOVE"])) == set()
    assert parse_capabilities(("OK", None)) == set()
    assert parse_capabilities(None) == set()
    assert parse_capabilities(("OK", [None, b"MOVE"])) == {"MOVE"}


def test_move_uidplus_partial_failures_never_paren_expunge():
    # STORE не OK после успешного COPY: ошибка, UID EXPUNGE не вызывается
    conn = FakeConnection()
    conn.capabilities = ["IMAP4rev1", "UIDPLUS"]
    conn.store_ok = False
    imap, _ = open_imap(conn)
    with pytest.raises(MailRuntimeError):
        with imap:
            imap.move("INBOX", "5", "Archive")
    assert [cmd for cmd, _ in conn.uid_calls] == ["COPY", "STORE"]
    assert conn.uid_expunges == []
    assert conn.expunges == 0

    # UID EXPUNGE не OK: ошибка, папочный expunge не вызывается
    conn2 = FakeConnection()
    conn2.capabilities = ["IMAP4rev1", "UIDPLUS"]
    conn2.uid_expunge_ok = False
    imap2, _ = open_imap(conn2)
    with pytest.raises(MailRuntimeError):
        with imap2:
            imap2.move("INBOX", "5", "Archive")
    assert [cmd for cmd, _ in conn2.uid_calls] == ["COPY", "STORE", "EXPUNGE"]
    assert conn2.expunges == 0


def test_move_command_failures_no_fallback_to_copy():
    # MOVE NO про отсутствие папки → MailUsageError, без COPY/STORE/EXPUNGE
    conn = FakeConnection()
    conn.move_response = ("NO", [b"[TRYCREATE] no such mailbox"])
    imap, _ = open_imap(conn)
    with pytest.raises(MailUsageError) as exc_info:
        with imap:
            imap.move("INBOX", "5", "Missing")
    assert "папка не найдена" in str(exc_info.value)
    assert [cmd for cmd, _ in conn.uid_calls] == ["MOVE"]
    assert conn.expunges == 0

    # MOVE BAD → MailRuntimeError, без fallback
    conn2 = FakeConnection()
    conn2.move_response = ("BAD", [b"bad command"])
    imap2, _ = open_imap(conn2)
    with pytest.raises(MailRuntimeError):
        with imap2:
            imap2.move("INBOX", "5", "Archive")
    assert [cmd for cmd, _ in conn2.uid_calls] == ["MOVE"]
    assert conn2.expunges == 0


@pytest.mark.parametrize(
    "response,expected",
    [
        (("NO", [b"Mailbox is busy"]), MailRuntimeError),
        (("NO", [b"Unknown error"]), MailRuntimeError),
        (("NO", [b"Folder is locked"]), MailRuntimeError),
        (("NO", [b"[TRYCREATE] no such mailbox"]), MailUsageError),
        (("NO", [b"Mailbox does not exist"]), MailUsageError),
        (("NO", [b"Mailbox doesn't exist"]), MailUsageError),
        (("NO", [b"Folder not found"]), MailUsageError),
        (("NO", ["Нет такой папки"]), MailUsageError),
    ],
)
def test_move_move_no_classification_narrow(response, expected):
    conn = FakeConnection()
    conn.move_response = response
    imap, _ = open_imap(conn)
    with pytest.raises(expected):
        with imap:
            imap.move("INBOX", "5", "Archive")
    assert [cmd for cmd, _ in conn.uid_calls] == ["MOVE"]
    assert conn.expunges == 0


def test_move_validation_and_missing_target():
    conn = FakeConnection()
    imap, _ = open_imap(conn)
    with imap:
        with pytest.raises(MailUsageError):
            imap.move("INBOX", "5", "bad:target")
    assert conn.uid_calls == []

    conn2 = FakeConnection()
    conn2.capabilities = ["IMAP4rev1", "UIDPLUS"]
    conn2.copy_ok = False
    imap2, _ = open_imap(conn2)
    with pytest.raises(MailUsageError) as exc_info:
        with imap2:
            imap2.move("INBOX", "5", "Missing")
    assert "папка не найдена" in str(exc_info.value)
    assert [cmd for cmd, _ in conn2.uid_calls] == ["COPY"]
    assert conn2.expunges == 0


# ── обратный слэш в значениях поиска и имени папки (0.23.0) ─────────────────


def test_backslash_rejected_in_search_criteria_and_folder():
    for bad in ("a\\b", "\\\\", "\\\\Seen"):
        with pytest.raises(MailUsageError):
            build_search_criteria(text=bad)
        with pytest.raises(MailUsageError):
            build_search_criteria(from_=bad)
        with pytest.raises(MailUsageError):
            build_search_criteria(to=bad)
        with pytest.raises(MailUsageError):
            build_search_criteria(subject=bad)
        with pytest.raises(MailUsageError):
            validate_folder_name(bad)
    with pytest.raises(MailUsageError):
        validate_folder_name("Папка\\Вложенная")
    with pytest.raises(MailUsageError):
        validate_folder_name("bad\\", label="target")
    for bad_token in ['FROM "a\\\\b"', 'TEXT "a\\b"', "SUBJECT \"x\\y\""]:
        with pytest.raises(MailUsageError):
            validate_search_tokens([bad_token])


def test_backslash_rejected_before_imap_calls():
    conn = FakeConnection()
    imap, _ = open_imap(conn)
    with imap:
        with pytest.raises(MailUsageError):
            imap.list_messages("Папка\\x", 1)
        with pytest.raises(MailUsageError):
            imap.search_messages("INBOX", ['SUBJECT "a\\b"'], 10)
    assert conn.selects == []
    assert conn.uid_calls == []
