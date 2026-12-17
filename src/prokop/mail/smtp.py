"""Отправка письма через SMTP (stdlib ``smtplib``).

Два режима: ``smtp_starttls: false`` — ``smtplib.SMTP_SSL`` с
``ssl.create_default_context()``; ``smtp_starttls: true`` —
``smtplib.SMTP`` + ``starttls(context=ctx)``. Проверка сертификата не
отключается. Любая ошибка → :class:`MailRuntimeError` с обобщённым
текстом без ответа сервера, пароля и содержимого письма; соединение
закрывается best-effort.
"""

from __future__ import annotations

import smtplib
import ssl
from typing import Any, Optional

from prokop.logging_setup import get_logger
from prokop.mail.config import MailError, MailRuntimeError

log = get_logger("mail.smtp")


def send_via_smtp(
    account: Any,
    message: Any,
    *,
    timeout: float,
    ssl_context: Optional[ssl.SSLContext] = None,
    smtp_ssl_factory: Optional[Any] = None,
    smtp_factory: Optional[Any] = None,
) -> bool:
    """Отправить ``message`` через SMTP аккаунта; вернуть ``True``."""
    ctx = ssl_context if ssl_context is not None else ssl.create_default_context()
    ssl_factory = smtp_ssl_factory or smtplib.SMTP_SSL
    plain_factory = smtp_factory or smtplib.SMTP
    client: Any = None
    try:
        if getattr(account, "smtp_starttls", False):
            client = plain_factory(
                account.smtp_host, account.smtp_port, timeout=timeout
            )
            client.starttls(context=ctx)
        else:
            client = ssl_factory(
                account.smtp_host,
                account.smtp_port,
                timeout=timeout,
                context=ctx,
            )
        client.login(account.login, account.password)
        refused = client.send_message(message)
        if refused:
            raise MailRuntimeError(
                f"SMTP: не удалось отправить письмо (аккаунт {account.name})"
            )
        return True
    except MailError:
        raise
    except Exception as exc:  # noqa: BLE001 — сеть/SSL/логин/SMTP без утечки ответа
        log.warning(
            "mail smtp send failed account=%s error=%s",
            getattr(account, "name", "-"),
            type(exc).__name__,
        )
        raise MailRuntimeError(
            f"SMTP: не удалось отправить письмо (аккаунт {account.name})"
        ) from None
    finally:
        if client is not None:
            try:
                client.quit()
            except Exception:  # noqa: BLE001 — best-effort
                pass


__all__ = ["send_via_smtp"]
