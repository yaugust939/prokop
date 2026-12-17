"""Тесты ``mail.json``: загрузка, валидация, выбор аккаунта, редакция."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from prokop.mail.accounts import (
    Account,
    AccountsFile,
    account_names,
    load_accounts_file,
    password_scrubber,
    resolve_account,
)
from prokop.mail.config import MailUsageError

PASSWORD = "P@ssw0rd-SECRET-123"


def write_mail_json(tmp_path: Path, payload, *, encoding: str = "utf-8-sig") -> Path:
    path = tmp_path / "mail.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding=encoding)
    return path


def sample_account(**extra):
    data = {"login": "ivan@example.com", "password": PASSWORD}
    data.update(extra)
    return data


def test_load_defaults_and_public(tmp_path):
    path = write_mail_json(
        tmp_path,
        {
            "default": "work",
            "accounts": {"work": sample_account(), "home": sample_account(login="h@mail.ru")},
        },
    )
    accounts = load_accounts_file(path)
    assert accounts.default == "work"
    assert account_names(accounts) == ["work", "home"]
    acc = accounts.accounts["work"]
    assert acc.login == "ivan@example.com"
    assert acc.password == PASSWORD
    assert acc.imap_host == "mail.example.com"
    assert acc.imap_port == 993
    assert acc.smtp_host == "mail.example.com"
    assert acc.smtp_port == 465
    assert acc.smtp_starttls is False
    assert acc.from_name == ""
    assert acc.password_kind == "password"
    public = acc.public()
    assert public == {
        "account": "work",
        "login": "ivan@example.com",
        "from_name": "",
        "imap_host": "mail.example.com",
        "imap_port": 993,
        "smtp_host": "mail.example.com",
        "smtp_port": 465,
        "smtp_starttls": False,
    }
    assert PASSWORD not in json.dumps(public)
    assert "password" not in public and "password_kind" not in public
    assert PASSWORD not in repr(acc)


def test_load_explicit_fields(tmp_path):
    path = write_mail_json(
        tmp_path,
        {
            "accounts": {
                "work": sample_account(
                    from_name="Иван",
                    password_kind="app",
                    imap_host="imap.yandex.ru",
                    imap_port=993,
                    smtp_host="smtp.yandex.ru",
                    smtp_port=465,
                    smtp_starttls=False,
                )
            }
        },
    )
    accounts = load_accounts_file(path)
    assert accounts.default is None
    acc = accounts.accounts["work"]
    assert acc.from_name == "Иван"
    assert acc.password_kind == "app"
    assert acc.imap_host == "imap.yandex.ru"
    assert acc.smtp_host == "smtp.yandex.ru"
    assert acc.smtp_starttls is False
    # smtp_host по умолчанию равен imap_host
    path2 = write_mail_json(
        tmp_path,
        {
            "accounts": {
                "work": sample_account(imap_host="imap.custom.ru", smtp_starttls=True)
            }
        },
    )
    acc2 = load_accounts_file(path2).accounts["work"]
    assert acc2.smtp_host == "imap.custom.ru"
    assert acc2.smtp_starttls is True


def test_missing_file(tmp_path):
    with pytest.raises(MailUsageError) as exc_info:
        load_accounts_file(tmp_path / "nope.json")
    assert "mail.json" in str(exc_info.value) and "не найден" in str(exc_info.value)


def test_broken_json_no_content_leak(tmp_path):
    path = tmp_path / "mail.json"
    path.write_text('{"accounts": {"work": {"password": "' + PASSWORD + '"', encoding="utf-8")
    with pytest.raises(MailUsageError) as exc_info:
        load_accounts_file(path)
    assert "JSON" in str(exc_info.value)
    assert PASSWORD not in str(exc_info.value)


def test_top_level_validation(tmp_path):
    with pytest.raises(MailUsageError) as exc:
        load_accounts_file(write_mail_json(tmp_path, []))
    assert "объект" in str(exc.value)

    with pytest.raises(MailUsageError) as exc:
        load_accounts_file(write_mail_json(tmp_path, {"accounts": {"w": sample_account()}, "token": PASSWORD}))
    message = str(exc.value)
    assert "неизвестный ключ" in message and "token" in message
    assert PASSWORD not in message

    for bad_accounts in ({}, [], "x", None):
        with pytest.raises(MailUsageError) as exc:
            load_accounts_file(write_mail_json(tmp_path, {"accounts": bad_accounts}))
        assert "accounts" in str(exc.value)

    with pytest.raises(MailUsageError) as exc:
        load_accounts_file(
            write_mail_json(
                tmp_path,
                {"default": "ghost", "accounts": {"work": sample_account()}},
            )
        )
    assert "ghost" in str(exc.value)
    assert PASSWORD not in str(exc.value)

    with pytest.raises(MailUsageError):
        load_accounts_file(
            write_mail_json(
                tmp_path, {"default": 5, "accounts": {"work": sample_account()}}
            )
        )


def test_account_unknown_key(tmp_path):
    path = write_mail_json(
        tmp_path,
        {"accounts": {"work": sample_account(smtp_ssl=True)}},
    )
    with pytest.raises(MailUsageError) as exc_info:
        load_accounts_file(path)
    assert str(exc_info.value) == "mail.json: accounts.work.smtp_ssl: неизвестный ключ"
    assert PASSWORD not in str(exc_info.value)


@pytest.mark.parametrize(
    "bad_account",
    [
        {"password": PASSWORD},
        {"login": "", "password": PASSWORD},
        {"login": "no-at-sign", "password": PASSWORD},
        {"login": "bad login@example.com", "password": PASSWORD},
        {"login": "ivan@example.com"},
        {"login": "ivan@example.com", "password": ""},
        {"login": "ivan@example.com", "password": 123},
        {"login": "ivan@example.com", "password": PASSWORD, "imap_port": 0},
        {"login": "ivan@example.com", "password": PASSWORD, "imap_port": 70000},
        {"login": "ivan@example.com", "password": PASSWORD, "imap_port": True},
        {"login": "ivan@example.com", "password": PASSWORD, "smtp_port": "465"},
        {"login": "ivan@example.com", "password": PASSWORD, "smtp_starttls": "yes"},
        {"login": "ivan@example.com", "password": PASSWORD, "from_name": "a\nb"},
        {"login": "ivan@example.com", "password": PASSWORD, "imap_host": "bad host"},
        {"login": "ivan@example.com", "password": PASSWORD, "password_kind": ""},
    ],
)
def test_account_invalid_fields(tmp_path, bad_account):
    path = write_mail_json(tmp_path, {"accounts": {"work": bad_account}})
    with pytest.raises(MailUsageError) as exc_info:
        load_accounts_file(path)
    message = str(exc_info.value)
    assert message.startswith("mail.json:")
    assert PASSWORD not in message


def test_account_not_object(tmp_path):
    path = write_mail_json(tmp_path, {"accounts": {"work": "string"}})
    with pytest.raises(MailUsageError) as exc_info:
        load_accounts_file(path)
    assert "accounts.work" in str(exc_info.value)


def test_resolve_account(tmp_path):
    path = write_mail_json(
        tmp_path,
        {
            "default": "work",
            "accounts": {"work": sample_account(), "home": sample_account(login="h@mail.ru")},
        },
    )
    accounts = load_accounts_file(path)
    assert resolve_account(accounts).name == "work"
    assert resolve_account(accounts, "home").name == "home"
    with pytest.raises(MailUsageError) as exc_info:
        resolve_account(accounts, "nope")
    assert "неизвестный аккаунт: nope" in str(exc_info.value)
    assert "work" in str(exc_info.value) and "home" in str(exc_info.value)
    assert PASSWORD not in str(exc_info.value)
    with pytest.raises(MailUsageError):
        resolve_account(accounts, "  ")


def test_resolve_single_and_multiple_without_default(tmp_path):
    single = load_accounts_file(
        write_mail_json(tmp_path, {"accounts": {"only": sample_account()}})
    )
    assert resolve_account(single).name == "only"

    multi = load_accounts_file(
        write_mail_json(
            tmp_path,
            {
                "accounts": {
                    "a": sample_account(),
                    "b": sample_account(login="b@mail.ru"),
                }
            },
        )
    )
    with pytest.raises(MailUsageError) as exc_info:
        resolve_account(multi)
    assert "не выбран аккаунт" in str(exc_info.value)
    assert "a" in str(exc_info.value) and "b" in str(exc_info.value)


def test_password_scrubber():
    accounts = AccountsFile(
        default="a",
        accounts={
            "a": Account(
                name="a",
                login="a@example.com",
                password=PASSWORD,
                imap_host="mail.example.com",
                smtp_host="mail.example.com",
            )
        },
    )
    scrub = password_scrubber(accounts)
    text = scrub(f"ошибка: пароль {PASSWORD} не подошёл, логин a@example.com")
    assert PASSWORD not in text
    assert "***" in text
    assert "a@example.com" in text
