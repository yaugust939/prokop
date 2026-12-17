"""Креды почты: ``mail.json`` и аккаунты.

Формат совместим с ``~/.config/opencode/secrets/mail.json``::

    {
      "default": "work",
      "accounts": {
        "work": {
          "login": "user@example.com",
          "password": "...",
          "from_name": "Имя",
          "password_kind": "password",
          "imap_host": "imap.example.com",
          "imap_port": 993,
          "smtp_host": "smtp.example.com",
          "smtp_port": 465,
          "smtp_starttls": false
        }
      }
    }

Файл читается ``utf-8-sig``. Ошибки не содержат содержимое файла и
значения секретов; в тексте ошибки может быть имя аккаунта и имя ключа.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from prokop.mail.config import MailError, MailRuntimeError, MailUsageError
from prokop.security.redact import make_scrubber

#: Допустимые поля аккаунта.
ACCOUNT_KEYS = frozenset(
    {
        "login",
        "password",
        "from_name",
        "password_kind",
        "imap_host",
        "imap_port",
        "smtp_host",
        "smtp_port",
        "smtp_starttls",
    }
)

#: Допустимые ключи верхнего уровня.
TOP_LEVEL_KEYS = frozenset({"default", "accounts"})

_WHITESPACE_RE = re.compile(r"\s")
_HOST_RE = re.compile(r"^[A-Za-z0-9._\-\[\]:]+$")


@dataclass(frozen=True)
class Account:
    """Почтовый аккаунт из ``mail.json``."""

    name: str
    login: str
    password: str = field(repr=False)
    from_name: str = ""
    password_kind: str = "password"
    imap_host: str = ""
    imap_port: int = 993
    smtp_host: str = ""
    smtp_port: int = 465
    smtp_starttls: bool = False

    def public(self) -> dict[str, Any]:
        """Публичные поля аккаунта — без пароля и ``password_kind``."""
        return {
            "account": self.name,
            "login": self.login,
            "from_name": self.from_name,
            "imap_host": self.imap_host,
            "imap_port": self.imap_port,
            "smtp_host": self.smtp_host,
            "smtp_port": self.smtp_port,
            "smtp_starttls": self.smtp_starttls,
        }


@dataclass
class AccountsFile:
    """Разобранный ``mail.json``: аккаунты по имени и аккаунт по умолчанию."""

    default: Optional[str]
    accounts: dict[str, Account]


def _fail(message: str) -> MailUsageError:
    return MailUsageError(message)


def _check_str_no_ctrl(
    value: Any, *, error: str, allow_empty: bool = False
) -> str:
    if not isinstance(value, str):
        raise _fail(error)
    if any(ch in value for ch in ("\r", "\n", "\x00")):
        raise _fail(error)
    if not allow_empty and not value.strip():
        raise _fail(error)
    return value.strip() if not allow_empty else value


def _as_port(value: Any, *, name: str, default: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise _fail(f"mail.json: accounts.{name}: порт должен быть целым числом 1..65535")
    if value < 1 or value > 65535:
        raise _fail(f"mail.json: accounts.{name}: порт должен быть целым числом 1..65535")
    return value


def _validate_host(value: Any, *, name: str, label: str) -> str:
    if not isinstance(value, str):
        raise _fail(f"mail.json: accounts.{name}.{label}: ожидается строка")
    text = value.strip()
    if not text or "\x00" in text or "\r" in text or "\n" in text or _WHITESPACE_RE.search(text):
        raise _fail(f"mail.json: accounts.{name}.{label}: недопустимый хост")
    return text


def _parse_account(name: str, raw: Any) -> Account:
    if not isinstance(raw, dict):
        raise _fail(f"mail.json: accounts.{name}: ожидается объект")
    unknown = sorted(str(key) for key in raw if key not in ACCOUNT_KEYS)
    if unknown:
        raise _fail(f"mail.json: accounts.{name}.{unknown[0]}: неизвестный ключ")

    login_raw = raw.get("login")
    if not isinstance(login_raw, str):
        raise _fail(f"mail.json: accounts.{name}.login: ожидается строка с @")
    login = login_raw.strip()
    if (
        not login
        or any(ch in login for ch in ("\r", "\n", "\x00"))
        or _WHITESPACE_RE.search(login)
    ):
        raise _fail(f"mail.json: accounts.{name}.login: ожидается строка с @")
    local, sep, domain = login.rpartition("@")
    if not sep or not local or not domain:
        raise _fail(f"mail.json: accounts.{name}.login: ожидается строка с @")

    password = raw.get("password")
    if not isinstance(password, str) or not password:
        raise _fail(f"mail.json: accounts.{name}.password: ожидается непустая строка")
    if "\x00" in password:
        raise _fail(f"mail.json: accounts.{name}.password: NUL недопустим")

    from_name_raw = raw.get("from_name")
    if from_name_raw is None:
        from_name = ""
    else:
        from_name = _check_str_no_ctrl(
            from_name_raw,
            error=f"mail.json: accounts.{name}.from_name: ожидается строка без переводов строк",
            allow_empty=True,
        )

    password_kind_raw = raw.get("password_kind")
    if password_kind_raw is None:
        password_kind = "password"
    else:
        password_kind = _check_str_no_ctrl(
            password_kind_raw,
            error=f"mail.json: accounts.{name}.password_kind: ожидается непустая строка",
        )

    default_imap_host = f"mail.{domain.lower()}"
    imap_host_raw = raw.get("imap_host")
    if imap_host_raw is None:
        imap_host = default_imap_host
    else:
        imap_host = _validate_host(imap_host_raw, name=name, label="imap_host")

    imap_port = _as_port(raw.get("imap_port"), name=f"{name}.imap_port", default=993)

    smtp_host_raw = raw.get("smtp_host")
    if smtp_host_raw is None:
        smtp_host = imap_host
    else:
        smtp_host = _validate_host(smtp_host_raw, name=name, label="smtp_host")

    smtp_port = _as_port(raw.get("smtp_port"), name=f"{name}.smtp_port", default=465)

    starttls_raw = raw.get("smtp_starttls")
    if starttls_raw is None:
        smtp_starttls = False
    elif isinstance(starttls_raw, bool):
        smtp_starttls = starttls_raw
    else:
        raise _fail(
            f"mail.json: accounts.{name}.smtp_starttls: ожидается логическое значение"
        )

    return Account(
        name=name,
        login=login,
        password=password,
        from_name=from_name,
        password_kind=password_kind,
        imap_host=imap_host,
        imap_port=imap_port,
        smtp_host=smtp_host,
        smtp_port=smtp_port,
        smtp_starttls=smtp_starttls,
    )


def load_accounts_file(path: str | Path) -> AccountsFile:
    """Прочитать и строго проверить ``mail.json``."""
    file_path = Path(path)
    try:
        text = file_path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        raise _fail("mail.json: файл не найден") from None
    except OSError:
        raise _fail("mail.json: не удалось прочитать файл") from None
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        raise _fail("mail.json: не удалось разобрать JSON") from None
    if not isinstance(data, dict):
        raise _fail("mail.json: ожидается объект")
    unknown = sorted(str(key) for key in data if key not in TOP_LEVEL_KEYS)
    if unknown:
        raise _fail(f"mail.json: неизвестный ключ {unknown[0]}")

    accounts_raw = data.get("accounts")
    if not isinstance(accounts_raw, dict) or not accounts_raw:
        raise _fail("mail.json: accounts должен быть непустым объектом")

    accounts: dict[str, Account] = {}
    for raw_name, raw_account in accounts_raw.items():
        name = str(raw_name).strip()
        if not name:
            raise _fail("mail.json: пустое имя аккаунта")
        accounts[name] = _parse_account(name, raw_account)

    default_raw = data.get("default")
    if default_raw is None:
        default: Optional[str] = None
    elif isinstance(default_raw, str) and default_raw.strip():
        default = default_raw.strip()
        if default not in accounts:
            raise _fail(f"mail.json: default указывает на неизвестный аккаунт {default}")
    else:
        raise _fail("mail.json: default должен быть строкой или null")

    return AccountsFile(default=default, accounts=accounts)


def account_names(accounts_file: AccountsFile) -> list[str]:
    """Имена аккаунтов в порядке файла."""
    return list(accounts_file.accounts.keys())


def resolve_account(
    accounts_file: AccountsFile, name: Optional[str] = None
) -> Account:
    """Выбрать аккаунт по имени, ``default`` или единственный."""
    if name is not None:
        if not isinstance(name, str) or not name.strip():
            raise _fail("mail.json: неверное имя аккаунта")
        key = name.strip()
        account = accounts_file.accounts.get(key)
        if account is None:
            known = ", ".join(account_names(accounts_file))
            raise _fail(f"неизвестный аккаунт: {key}; есть: {known}")
        return account
    if accounts_file.default and accounts_file.default in accounts_file.accounts:
        return accounts_file.accounts[accounts_file.default]
    if len(accounts_file.accounts) == 1:
        return next(iter(accounts_file.accounts.values()))
    known = ", ".join(account_names(accounts_file))
    raise _fail(f"не выбран аккаунт: укажите account или default в mail.json (есть: {known})")


def password_scrubber(accounts_file: AccountsFile) -> Callable[[Any], str]:
    """Функция редакции, скрывающая пароли всех аккаунтов."""
    secrets = [acc.password for acc in accounts_file.accounts.values()]
    return make_scrubber(secrets)


__all__ = [
    "ACCOUNT_KEYS",
    "TOP_LEVEL_KEYS",
    "Account",
    "AccountsFile",
    "account_names",
    "load_accounts_file",
    "password_scrubber",
    "resolve_account",
]
