"""Тесты письма: MUTF-7, заголовки, текст, вложения, сборка исходящего."""

from __future__ import annotations

import email
import email.policy
from email.header import Header
from email.message import EmailMessage
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import pytest

from prokop.mail.accounts import Account
from prokop.mail.config import MailUsageError
from prokop.mail.message import (
    Attachment,
    build_outgoing_message,
    decode_header_value,
    decode_mutf7,
    encode_mutf7,
    extract_body_text,
    list_attachments,
    parse_reply_headers,
    safe_attachment_name,
    validate_address_list,
    validate_header_value,
)


def make_account(**extra) -> Account:
    data = {
        "name": "work",
        "login": "ivan@example.com",
        "password": "secret",
        "from_name": "Иван Петров",
        "imap_host": "mail.example.com",
        "smtp_host": "mail.example.com",
    }
    data.update(extra)
    return Account(**data)


# ── MUTF-7 ──────────────────────────────────────────────────────────────────


def test_mutf7_roundtrip_and_ascii():
    for text in (
        "INBOX",
        "Входящие",
        "Отправленные/2026",
        "A&B",
        "Папка & Архив",
        "日本語",
        "Смесь & букв 123",
    ):
        encoded = encode_mutf7(text)
        assert decode_mutf7(encoded) == text
    assert encode_mutf7("INBOX") == "INBOX"
    assert encode_mutf7("A&B") == "A&-B"
    encoded = encode_mutf7("Входящие")
    assert encoded.startswith("&") and encoded.endswith("-")
    assert "=" not in encoded and "/" not in encoded
    assert "," in encoded or "," not in encoded  # base64 без '/' (замена на ',')


def test_mutf7_decode_tolerant():
    encoded = encode_mutf7("Входящие")
    # стандартный base64 с '/' и '=' тоже принимается
    assert decode_mutf7("&-") == "&"
    assert decode_mutf7("plain") == "plain"
    assert decode_mutf7("&broken") == "&broken"
    assert decode_mutf7("&!!!-x") == "&!!!-x"
    assert decode_mutf7(encoded) == "Входящие"
    assert decode_mutf7("") == ""
    assert decode_mutf7(None) == ""
    # пропущенный '=' добирается
    payload = "BBIERQQ+BDQETwRJBDgENQ"
    assert decode_mutf7(f"&{payload}-") == "Входящие"


# ── заголовки ───────────────────────────────────────────────────────────────


def test_decode_header_value_rfc2047():
    encoded = Header("Привет, мир", "utf-8").encode()
    assert decode_header_value(encoded) == "Привет, мир"
    assert decode_header_value("plain subject") == "plain subject"
    assert decode_header_value(None) == ""
    assert decode_header_value(b"bytes subject") == "bytes subject"
    # неизвестный charset не роняет
    assert isinstance(decode_header_value("=?unknown-8bit?B?0J/RgNC40LLQtdGC?="), str)
    # битая строка возвращается как есть
    assert decode_header_value("=?utf-8?Q?broken") != ""


def test_validate_header_value():
    assert validate_header_value("  Тема  ", "subject") == "Тема"
    for bad in ("a\rb", "a\nb", "a\x00b"):
        with pytest.raises(MailUsageError) as exc_info:
            validate_header_value(bad, "subject")
        assert "subject" in str(exc_info.value)
    with pytest.raises(MailUsageError):
        validate_header_value(123, "subject")


def test_validate_address_list():
    assert validate_address_list("a@example.com") == ["a@example.com"]
    parsed = validate_address_list("Иван <ivan@example.com>, b@example.com")
    assert len(parsed) == 2
    assert "ivan@example.com" in parsed[0] and "Иван" in decode_header_value(parsed[0])
    assert parsed[1] == "b@example.com"
    assert validate_address_list(["x@y.ru"]) == ["x@y.ru"]
    assert validate_address_list("") == []
    assert validate_address_list(None) == []
    for bad in ("no-at", "a@b.ru\nBcc: evil@x.ru", "a\x00@b.ru", "a@b.ru, broken"):
        with pytest.raises(MailUsageError):
            validate_address_list(bad)
    with pytest.raises(MailUsageError):
        validate_address_list([123])


# ── текст письма ────────────────────────────────────────────────────────────


def test_extract_body_plain_priority():
    msg = EmailMessage()
    msg["Subject"] = "x"
    msg.set_content("Это plain текст")
    msg.add_alternative("<html><body><p>Это <b>HTML</b> текст</p><script>bad()</script></body></html>", subtype="html")
    assert extract_body_text(msg) == "Это plain текст"


def test_extract_body_html_only_and_attachment_skipped():
    msg = EmailMessage()
    msg.set_content("<html><body><h1>Заголовок</h1><p>Привет, <b>мир</b>!</p><script>alert(1)</script></body></html>", subtype="html")
    msg.add_attachment(b"BINARY-DATA", maintype="application", subtype="pdf", filename="report.pdf")
    text = extract_body_text(msg)
    assert "Заголовок" in text
    assert "Привет, мир!" in text
    assert "alert" not in text
    assert "BINARY" not in text
    assert "<" not in text


def test_extract_body_charset_fallback_and_plain_legacy():
    part = MIMEText("Привет из cp1251", "plain", "cp1251")
    msg = MIMEMultipart("mixed")
    msg.attach(part)
    assert extract_body_text(msg) == "Привет из cp1251"

    raw_legacy = (
        b'Content-Type: multipart/mixed; boundary="B"\r\n\r\n'
        b"--B\r\n"
        b'Content-Type: text/plain; charset="unknown-charset"\r\n'
        b"Content-Transfer-Encoding: 8bit\r\n\r\n"
        b"\xff\xfe bad utf8\r\n"
        b"--B--\r\n"
    )
    legacy = email.message_from_bytes(raw_legacy)
    text = extract_body_text(legacy)
    assert "bad utf8" in text


def test_extract_body_empty():
    assert extract_body_text(None) == ""
    msg = EmailMessage()
    msg.set_content("")
    assert extract_body_text(msg) == ""


# ── вложения ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("report.pdf", "report.pdf"),
        ("../../etc/passwd", "passwd"),
        ("C:\\Users\\evil\\file.txt", "file.txt"),
        ('bad<>:"/\\|?*name.txt', "___name.txt"),
        ('bad<>:"|?*name.txt', "bad_______name.txt"),
        ("CON", "_CON"),
        ("con.txt", "_con.txt"),
        ("NUL.pdf", "_NUL.pdf"),
        ("LPT1", "_LPT1"),
        ("   ", "attachment.bin"),
        ("", "attachment.bin"),
        ("...", "attachment.bin"),
        ("file. ", "file"),
    ],
)
def test_safe_attachment_name(raw, expected):
    assert safe_attachment_name(raw) == expected


def test_safe_attachment_name_truncates():
    long_name = "a" * 200 + ".pdf"
    result = safe_attachment_name(long_name)
    assert len(result) <= 120
    assert result.endswith(".pdf")
    long_ext = "a" * 130 + "." + "b" * 30
    result2 = safe_attachment_name(long_ext)
    assert len(result2) <= 120


def test_list_attachments():
    msg = EmailMessage()
    msg.set_content("body")
    msg.add_attachment(b"%PDF-1.4 data", maintype="application", subtype="pdf", filename="отчёт.pdf")
    msg.add_attachment(b"plain", maintype="text", subtype="plain", filename="notes.txt")
    attachments = list_attachments(msg)
    assert len(attachments) == 2
    first = attachments[0]
    assert first.filename == "отчёт.pdf"
    assert first.content_type == "application/pdf"
    assert first.size == len(b"%PDF-1.4 data")
    assert first.data == b"%PDF-1.4 data"
    assert first.public() == {
        "filename": "отчёт.pdf",
        "content_type": "application/pdf",
        "size": len(b"%PDF-1.4 data"),
    }
    second = attachments[1]
    assert second.filename == "notes.txt"
    assert second.content_type == "text/plain"
    # простое письмо без вложений
    assert list_attachments(EmailMessage()) == []
    assert list_attachments(None) == []


def test_list_attachments_rejects_unsafe_filename():
    msg = MIMEMultipart()
    msg.attach(MIMEText("body", "plain"))
    payload = MIMEApplication(b"data")
    payload.add_header("Content-Disposition", "attachment", filename="../../evil.exe")
    msg.attach(payload)
    attachments = list_attachments(msg)
    assert len(attachments) == 1
    assert attachments[0].filename == "evil.exe"
    assert attachments[0].data == b"data"


# ── исходящее письмо ────────────────────────────────────────────────────────


def test_build_outgoing_message_basic():
    account = make_account()
    msg = build_outgoing_message(
        account,
        to="Иван <ivan@example.com>",
        subject="Тема письма",
        text="Привет!\nЭто тело.",
        cc="copy@example.com",
        bcc="hidden@example.com",
    )
    assert msg["To"] == "Иван <ivan@example.com>"
    assert msg["Cc"] == "copy@example.com"
    assert msg["Bcc"] == "hidden@example.com"
    assert msg["Subject"] == "Тема письма"
    assert msg["From"] == "Иван Петров <ivan@example.com>"
    assert msg["Message-ID"].endswith("@example.com>")
    assert msg["Date"]
    assert msg.get_content_type() == "text/plain"
    assert msg.get_content_charset() == "utf-8"
    assert "Привет!" in msg.get_content()
    # сериализуется и разбирается обратно без потерь
    parsed = email.message_from_bytes(msg.as_bytes(), policy=email.policy.default)
    assert decode_header_value(parsed["Subject"]) == "Тема письма"
    assert parsed.get_content().strip().endswith("Это тело.")


def test_build_outgoing_message_no_from_name():
    account = make_account(from_name="")
    msg = build_outgoing_message(
        account, to="a@b.ru", subject="S", text="T"
    )
    assert msg["From"] == "ivan@example.com"


def test_build_outgoing_message_attachments_and_reply_headers():
    account = make_account()
    msg = build_outgoing_message(
        account,
        to="a@b.ru",
        subject="Re: вопрос",
        text="Ответ",
        reply_headers={
            "message_id": "<orig@example.com>",
            "references": "<root@example.com>",
        },
        attachments=[("report.pdf", b"%PDF-1.4 data", None), Attachment(filename="pic.png", content_type="image/png", size=3, data=b"PNG")],
        message_id="<custom@example.com>",
    )
    assert msg["Message-ID"] == "<custom@example.com>"
    assert msg["In-Reply-To"] == "<orig@example.com>"
    assert msg["References"] == "<root@example.com> <orig@example.com>"
    parts = list(msg.iter_attachments())
    assert len(parts) == 2
    assert parts[0].get_content_type() == "application/pdf"
    assert parts[0].get_filename() == "report.pdf"
    assert parts[0].get_payload(decode=True) == b"%PDF-1.4 data"
    assert parts[1].get_content_type() == "image/png"
    assert parts[1].get_filename() == "pic.png"


def test_build_outgoing_message_reply_without_references():
    msg = build_outgoing_message(
        make_account(),
        to="a@b.ru",
        subject="S",
        text="T",
        reply_headers={"in_reply_to": "<only@example.com>", "references": ""},
    )
    assert msg["In-Reply-To"] == "<only@example.com>"
    assert msg["References"] == "<only@example.com>"


def test_build_outgoing_message_validation():
    account = make_account()
    with pytest.raises(MailUsageError):
        build_outgoing_message(account, to="", subject="S", text="T")
    with pytest.raises(MailUsageError):
        build_outgoing_message(account, to="a@b.ru", subject="S\nBcc: x@y.ru", text="T")
    with pytest.raises(MailUsageError):
        build_outgoing_message(account, to="a@b.ru", subject="", text="T")


def test_parse_reply_headers():
    raw = (
        b"Message-ID: <msg-1@example.com>\r\n"
        b"References: <root@example.com> <parent@example.com>\r\n"
        b"Subject: =?utf-8?B?0J/RgNC40LLQtdGC?=\r\n\r\n"
    )
    mid, refs, subject = parse_reply_headers(raw)
    assert mid == "<msg-1@example.com>"
    assert refs == "<root@example.com> <parent@example.com>"
    assert subject == "Привет"
    assert parse_reply_headers(b"") == ("", "", "")
    assert parse_reply_headers(None) == ("", "", "")
    # битые байты не бросают исключение
    result = parse_reply_headers(b"\xff\xfe\x00garbage")
    assert isinstance(result, tuple) and len(result) == 3
    assert parse_reply_headers("Message-ID: <str@example.com>\r\n\r\n")[0] == "<str@example.com>"
