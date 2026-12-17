"""Тесты ``doctor``: чеки ``почта`` и ``календарь`` (без сети).

Проверяются: выключенные секции → ``OK почта: выключен (mail.enabled: false)``
и ``OK календарь: выключен (calendar.enabled: false)``; включённые секции с
временными кредами в ``tmp_path`` → ``ok=True``, в detail есть число
аккаунтов/``default``/``allow_write`` и состояние ``access_token``; нет файла
кредов → ``ok=False`` с предупреждением; битая секция → ``ok=False``
``секция ... некорректна``; битый файл кредов → ``ok=False`` без содержимого;
пароли/токены не встречаются в stdout/stderr/caplog; doctor не обращается к
сети и не создаёт файлы/каталоги.
"""

from __future__ import annotations

import io
import json
import time
from typing import Any, Optional

from prokop.cli.commands import Context
from prokop.cli.main import main
from prokop.config import Config

PASSWORD_A = "pw-secret-alpha-123"
PASSWORD_B = "pw-secret-beta-456"
REFRESH = "refresh-secret-xyz"
ACCESS = "access-secret-abc"
CLIENT_SECRET = "client-secret-def"

SECRETS = (PASSWORD_A, PASSWORD_B, REFRESH, ACCESS, CLIENT_SECRET)


def make_ctx(
    tmp_path: Any,
    config: Optional[Config] = None,
    *,
    env: Optional[dict[str, str]] = None,
) -> Context:
    cfg = config if config is not None else Config()
    return Context(
        home=tmp_path / "home",
        profile="test",
        env=env if env is not None else {},
        stdin=io.StringIO(),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        config_loader=lambda _home: cfg,
    )


def run_doctor(
    ctx: Context, caplog: Any = None
) -> tuple[int, str, dict[str, Any], str]:
    if caplog is not None:
        caplog.set_level("DEBUG")
    code = main(["doctor", "--json"], context=ctx)
    json_out = ctx.stdout.getvalue() + ctx.stderr.getvalue()
    payload = json.loads(ctx.stdout.getvalue())
    checks = {item["check"]: item for item in payload["checks"]}
    ctx.stdout = io.StringIO()
    ctx.stderr = io.StringIO()
    text_code = main(["doctor"], context=ctx)
    assert text_code == code
    text = ctx.stdout.getvalue()
    combined = json_out + text + ctx.stderr.getvalue()
    if caplog is not None:
        combined += caplog.text
        for record in caplog.records:
            combined += record.getMessage()
    return code, text, checks, combined


def _check(checks: dict[str, Any], name: str) -> dict[str, Any]:
    assert name in checks, f"нет чека {name!r}: {sorted(checks)}"
    return checks[name]


def _write_mail_creds(home: Any) -> None:
    secrets_dir = home / "secrets"
    secrets_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "default": "work",
        "accounts": {
            "work": {"login": "work@example.com", "password": PASSWORD_A},
            "home": {"login": "home@example.com", "password": PASSWORD_B},
        },
    }
    (secrets_dir / "mail.json").write_text(
        json.dumps(payload), encoding="utf-8"
    )


def _write_calendar_creds(home: Any, *, expires_at: int, access: str = ACCESS) -> None:
    secrets_dir = home / "secrets"
    secrets_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "refresh_token": REFRESH,
        "client_id": "client-id-public",
        "client_secret": CLIENT_SECRET,
        "access_token": access,
        "expires_at": expires_at,
    }
    (secrets_dir / "yandex_calendar.json").write_text(
        json.dumps(payload), encoding="utf-8"
    )


def test_doctor_default_mail_and_calendar_disabled(tmp_path):
    code, text, checks, _ = run_doctor(make_ctx(tmp_path))
    assert code == 0

    mail = _check(checks, "почта")
    assert mail["ok"] is True
    assert mail["detail"] == "выключен (mail.enabled: false)"
    assert "OK почта: выключен (mail.enabled: false)" in text

    cal = _check(checks, "календарь")
    assert cal["ok"] is True
    assert cal["detail"] == "выключен (calendar.enabled: false)"
    assert "OK календарь: выключен (calendar.enabled: false)" in text


def test_doctor_checks_order_after_documents(tmp_path):
    _, _, checks, _ = run_doctor(make_ctx(tmp_path))
    names = list(checks)
    assert names.index("документы") < names.index("почта") < names.index("календарь")


def test_doctor_mail_enabled_with_creds(tmp_path, caplog):
    _write_mail_creds(tmp_path / "home")
    config = Config()
    config.mail = {"enabled": True, "allow_write": True}
    code, text, checks, combined = run_doctor(make_ctx(tmp_path, config), caplog)
    assert code == 0
    mail = _check(checks, "почта")
    assert mail["ok"] is True
    detail = mail["detail"]
    assert detail.startswith("включён:")
    assert "запись разрешена" in detail
    assert "аккаунтов 2" in detail
    assert "default: work" in detail
    assert "OK почта: включён:" in text
    for secret in SECRETS:
        assert secret not in combined
    assert "work@example.com" not in combined
    assert "home@example.com" not in combined


def test_doctor_mail_enabled_readonly_and_no_default(tmp_path, caplog):
    home = tmp_path / "home"
    secrets_dir = home / "secrets"
    secrets_dir.mkdir(parents=True, exist_ok=True)
    (secrets_dir / "mail.json").write_text(
        json.dumps(
            {
                "accounts": {
                    "solo": {"login": "solo@example.com", "password": PASSWORD_A}
                }
            }
        ),
        encoding="utf-8",
    )
    config = Config()
    config.mail = {"enabled": True}
    _, _, checks, combined = run_doctor(make_ctx(tmp_path, config), caplog)
    mail = _check(checks, "почта")
    assert mail["ok"] is True
    assert "запись выключена" in mail["detail"]
    assert "аккаунтов 1" in mail["detail"]
    assert "default: не задан" in mail["detail"]
    assert PASSWORD_A not in combined


def test_doctor_mail_missing_creds_warns_and_creates_nothing(tmp_path):
    config = Config()
    config.mail = {"enabled": True}
    code, text, checks, _ = run_doctor(make_ctx(tmp_path, config))
    assert code == 0
    mail = _check(checks, "почта")
    assert mail["ok"] is False
    assert mail["detail"].startswith("предупреждение:")
    assert "файл кредов почты не найден" in mail["detail"]
    assert "запись выключена" in mail["detail"]
    assert "-- почта: предупреждение:" in text
    assert not (tmp_path / "home" / "secrets").exists()
    assert not (tmp_path / "home" / "secrets" / "mail.json").exists()


def test_doctor_mail_broken_section_warns(tmp_path):
    for broken in ("not-a-dict", {"enabled": True, "login": "x@example.com"}):
        config = Config()
        config.mail = broken
        code, text, checks, _ = run_doctor(make_ctx(tmp_path, config))
        assert code == 0
        mail = _check(checks, "почта")
        assert mail["ok"] is False
        assert "секция mail некорректна" in mail["detail"]
        assert "-- почта: предупреждение: секция mail некорректна" in text


def test_doctor_mail_broken_creds_file_warns_without_secrets(tmp_path, caplog):
    home = tmp_path / "home"
    secrets_dir = home / "secrets"
    secrets_dir.mkdir(parents=True, exist_ok=True)
    (secrets_dir / "mail.json").write_text(
        json.dumps(
            {
                "default": "work",
                "accounts": {
                    "work": {
                        "login": "work@example.com",
                        "password": PASSWORD_A,
                        "unexpected": "x",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    config = Config()
    config.mail = {"enabled": True}
    _, text, checks, combined = run_doctor(make_ctx(tmp_path, config), caplog)
    mail = _check(checks, "почта")
    assert mail["ok"] is False
    assert "файл кредов почты некорректен" in mail["detail"]
    assert "accounts.work.unexpected" in mail["detail"]
    assert "-- почта: предупреждение:" in text
    assert PASSWORD_A not in combined


def test_doctor_mail_invalid_json_warns(tmp_path):
    home = tmp_path / "home"
    secrets_dir = home / "secrets"
    secrets_dir.mkdir(parents=True, exist_ok=True)
    (secrets_dir / "mail.json").write_text("{broken " + PASSWORD_A, encoding="utf-8")
    config = Config()
    config.mail = {"enabled": True}
    _, _, checks, combined = run_doctor(make_ctx(tmp_path, config))
    mail = _check(checks, "почта")
    assert mail["ok"] is False
    assert "не удалось разобрать JSON" in mail["detail"]
    assert PASSWORD_A not in combined


def test_doctor_calendar_enabled_with_active_token(tmp_path, caplog):
    _write_calendar_creds(
        tmp_path / "home", expires_at=int(time.time()) + 3600
    )
    config = Config()
    config.calendar = {"enabled": True, "allow_write": True}
    code, text, checks, combined = run_doctor(make_ctx(tmp_path, config), caplog)
    assert code == 0
    cal = _check(checks, "календарь")
    assert cal["ok"] is True
    detail = cal["detail"]
    assert detail.startswith("включён:")
    assert "провайдер yandex" in detail
    assert "https://caldav.yandex.ru" in detail
    assert "запись разрешена" in detail
    assert "refresh_token: есть" in detail
    assert "access_token: действует" in detail
    assert "OK календарь: включён:" in text
    for secret in SECRETS:
        assert secret not in combined


def test_doctor_calendar_expired_token_state(tmp_path):
    _write_calendar_creds(tmp_path / "home", expires_at=1)
    config = Config()
    config.calendar = {"enabled": True, "base_url": "https://cal.example.test/"}
    _, _, checks, _ = run_doctor(make_ctx(tmp_path, config))
    cal = _check(checks, "календарь")
    assert cal["ok"] is True
    assert "запись выключена" in cal["detail"]
    assert "https://cal.example.test" in cal["detail"]
    assert "https://cal.example.test/" not in cal["detail"]
    assert "refresh_token: есть" in cal["detail"]
    assert "access_token: истёк — будет обновлён" in cal["detail"]


def test_doctor_calendar_empty_access_token_is_expired(tmp_path):
    _write_calendar_creds(
        tmp_path / "home", expires_at=int(time.time()) + 3600, access=""
    )
    config = Config()
    config.calendar = {"enabled": True}
    _, _, checks, combined = run_doctor(make_ctx(tmp_path, config))
    cal = _check(checks, "календарь")
    assert cal["ok"] is True
    assert "access_token: истёк — будет обновлён" in cal["detail"]
    for secret in (REFRESH, CLIENT_SECRET):
        assert secret not in combined


def test_doctor_calendar_missing_creds_warns_and_creates_nothing(tmp_path):
    config = Config()
    config.calendar = {"enabled": True}
    code, text, checks, _ = run_doctor(make_ctx(tmp_path, config))
    assert code == 0
    cal = _check(checks, "календарь")
    assert cal["ok"] is False
    assert cal["detail"].startswith("предупреждение:")
    assert "файл кредов календаря не найден" in cal["detail"]
    assert "-- календарь: предупреждение:" in text
    assert not (tmp_path / "home" / "secrets").exists()


def test_doctor_calendar_broken_section_warns(tmp_path):
    for broken in (
        "not-a-dict",
        {"enabled": True, "refresh_token": REFRESH},
        {"enabled": True, "base_url": "ftp://bad.example"},
    ):
        config = Config()
        config.calendar = broken
        code, text, checks, combined = run_doctor(make_ctx(tmp_path, config))
        assert code == 0
        cal = _check(checks, "календарь")
        assert cal["ok"] is False
        assert "секция calendar некорректна" in cal["detail"]
        assert "-- календарь: предупреждение: секция calendar некорректна" in text
        assert REFRESH not in combined


def test_doctor_calendar_broken_creds_file_warns_without_secrets(tmp_path, caplog):
    home = tmp_path / "home"
    secrets_dir = home / "secrets"
    secrets_dir.mkdir(parents=True, exist_ok=True)
    (secrets_dir / "yandex_calendar.json").write_text(
        json.dumps(
            {
                "client_id": "client-id-public",
                "client_secret": CLIENT_SECRET,
                "access_token": ACCESS,
                "expires_at": 0,
            }
        ),
        encoding="utf-8",
    )
    config = Config()
    config.calendar = {"enabled": True}
    _, text, checks, combined = run_doctor(make_ctx(tmp_path, config), caplog)
    cal = _check(checks, "календарь")
    assert cal["ok"] is False
    assert "файл кредов календаря некорректен" in cal["detail"]
    assert "refresh_token" in cal["detail"]
    assert "-- календарь: предупреждение:" in text
    for secret in SECRETS:
        assert secret not in combined


def test_doctor_mail_calendar_do_not_touch_network(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):  # pragma: no cover - не должен вызываться
        raise AssertionError("doctor не должен обращаться к сети")

    monkeypatch.setattr("socket.getaddrinfo", forbidden)
    monkeypatch.setattr("socket.create_connection", forbidden)
    _write_mail_creds(tmp_path / "home")
    _write_calendar_creds(tmp_path / "home", expires_at=1)
    config = Config()
    config.mail = {"enabled": True}
    config.calendar = {"enabled": True}
    code, _, checks, _ = run_doctor(make_ctx(tmp_path, config))
    assert code == 0
    assert _check(checks, "почта")["ok"] is True
    assert _check(checks, "календарь")["ok"] is True
