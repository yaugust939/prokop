"""``doctor``: чек ``ssh`` — диагностика без сети и без чтения ключа.

Проверка ограничивается наличием клиента и разбором его конфигурации
(``ssh -G <host>``): соединение с хостом не открывается, поэтому тесты
подменяют клиента скриптом в ``tmp_path`` и не зависят от машины.
Недоступный клиент, выключенный бэкенд и битая секция — предупреждение, а не
сбой команды.
"""

from __future__ import annotations

import io
import json
import sys
import time
from typing import Any, Optional

from prokop.cli.commands import Context
from prokop.cli.main import EXIT_OK, main
from prokop.config import Config

#: Минимальная корректная секция ssh (хост и удалённый каталог обязательны).
SECTION = {"host": "srv.example.com", "remote_workdir": "/srv/w"}


def _ctx(
    tmp_path: Any,
    backends: Any,
    *,
    env: Optional[dict[str, str]] = None,
) -> Context:
    """Контекст с подменённым загрузчиком конфигурации и пустым окружением."""
    config = Config()
    config.backends = backends
    return Context(
        home=tmp_path / "home",
        profile="test",
        env=env if env is not None else {},
        stdin=io.StringIO(),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        config_loader=lambda home: config,
    )


def _out(ctx: Context) -> str:
    return ctx.stdout.getvalue()


def _ssh_backends(**ssh: Any) -> dict[str, Any]:
    return {"type": "ssh", "enabled": True, "ssh": {**SECTION, **ssh}}


def _fake_cli(tmp_path: Any, body: str) -> list[str]:
    """Фейковый клиент ssh: ``ssh_bin`` из интерпретатора и скрипта."""
    script = tmp_path / "fake_ssh.py"
    script.write_text(body, encoding="utf-8")
    return [sys.executable, str(script)]


# --- не выбран и предупреждения -------------------------------------------


def test_doctor_reports_ssh_not_selected(tmp_path):
    ctx = _ctx(tmp_path, {"type": "local"})

    assert main(["doctor"], context=ctx) == EXIT_OK
    assert "OK ssh: не выбран (backends.type: local)" in _out(ctx)


def test_doctor_warns_when_ssh_cli_missing(tmp_path):
    ctx = _ctx(
        tmp_path,
        _ssh_backends(ssh_bin=["prokop-no-such-ssh-binary"]),
        env={"PATH": ""},
    )

    assert main(["doctor"], context=ctx) == EXIT_OK
    text = _out(ctx)
    assert "-- ssh: предупреждение: SSH выбран, но клиент не найден" in text
    # Чек docker остаётся на месте и видит выбранный тип.
    assert "OK docker: не выбран (backends.type: ssh)" in text


def test_doctor_warns_when_ssh_disabled(tmp_path):
    ctx = _ctx(
        tmp_path,
        {"type": "ssh", "enabled": False, "ssh": dict(SECTION)},
        env={"PATH": ""},
    )

    assert main(["doctor"], context=ctx) == EXIT_OK
    assert "-- ssh: предупреждение: SSH выбран, но выключен" in _out(ctx)


def test_doctor_warns_about_broken_ssh_section(tmp_path):
    ctx = _ctx(
        tmp_path,
        {"type": "ssh", "ssh": {"remote_workdir": "/srv/w"}},
        env={"PATH": ""},
    )

    assert main(["doctor"], context=ctx) == EXIT_OK
    text = _out(ctx)
    assert "-- ssh: предупреждение: секция backends.ssh некорректна" in text
    assert "хост ssh не задан" in text


# --- готовая и сломанная проба --------------------------------------------


def test_doctor_reports_ready_ssh(tmp_path):
    binary = _fake_cli(
        tmp_path,
        "import sys\n"
        "if '-G' in sys.argv[1:]:\n"
        "    print('hostname srv.example.com')\n"
        "    sys.exit(0)\n"
        "sys.exit(3)\n",
    )
    ctx = _ctx(tmp_path, _ssh_backends(ssh_bin=binary, user="deploy"), env={"PATH": ""})

    assert main(["doctor"], context=ctx) == EXIT_OK
    text = _out(ctx)
    assert "OK ssh: deploy@srv.example.com:22" in text
    assert "ключ agent" in text
    assert "known_hosts yes" in text
    assert "remote_workdir /srv/w" in text


def test_doctor_warns_when_ssh_rejects_configuration(tmp_path):
    binary = _fake_cli(
        tmp_path,
        "import sys\n"
        "print('Bad configuration option: foo', file=sys.stderr)\n"
        "sys.exit(255)\n",
    )
    ctx = _ctx(tmp_path, _ssh_backends(ssh_bin=binary), env={"PATH": ""})

    assert main(["doctor"], context=ctx) == EXIT_OK
    assert "-- ssh: предупреждение: ssh не принял конфигурацию" in _out(ctx)


def test_doctor_ssh_probe_does_not_hang(tmp_path):
    """Проба ограничена по времени: молчащий клиент не вешает doctor."""
    binary = _fake_cli(tmp_path, "import time\n\ntime.sleep(60)\n")
    ctx = _ctx(tmp_path, _ssh_backends(ssh_bin=binary), env={"PATH": ""})

    started = time.monotonic()
    assert main(["doctor"], context=ctx) == EXIT_OK
    elapsed = time.monotonic() - started

    assert elapsed < 15
    assert "не ответил за 3 с" in _out(ctx)


# --- битая форма настроек и окружение пробы --------------------------------


def test_doctor_warns_about_invalid_ssh_bin_form(tmp_path):
    """ssh_bin числом — предупреждение и код 0, а не сырой TypeError и код 2."""
    ctx = _ctx(tmp_path, _ssh_backends(ssh_bin=42), env={"PATH": ""})

    assert main(["doctor"], context=ctx) == EXIT_OK
    text = _out(ctx)
    assert "-- ssh: предупреждение: секция backends.ssh некорректна" in text
    assert "ssh_bin" in text


def test_doctor_ssh_probe_env_is_allowlisted(tmp_path, monkeypatch):
    """Проба ssh -G получает белый список переменных, а не всё os.environ."""
    monkeypatch.setenv("PROKOP_TEST_SECRET", "s3cr3t-token")
    env_log = tmp_path / "probe_env.json"
    binary = _fake_cli(
        tmp_path,
        "import json, os, sys\n"
        "from pathlib import Path\n"
        f"Path({str(env_log)!r}).write_text(json.dumps(dict(os.environ)), encoding='utf-8')\n"
        "print('hostname srv.example.com')\n"
        "sys.exit(0)\n",
    )
    ctx = _ctx(
        tmp_path,
        _ssh_backends(ssh_bin=binary),
        env={"PATH": "", "PROKOP_CTX_SECRET": "s3cr3t-ctx"},
    )

    assert main(["doctor"], context=ctx) == EXIT_OK
    text = _out(ctx)
    assert "OK ssh: srv.example.com:22" in text

    probe_env = json.loads(env_log.read_text(encoding="utf-8"))
    assert "PROKOP_TEST_SECRET" not in probe_env
    assert "PROKOP_CTX_SECRET" not in probe_env
    assert "s3cr3t-token" not in json.dumps(probe_env)
    assert "s3cr3t-ctx" not in json.dumps(probe_env)
    allowed = {
        "PATH",
        "HOME",
        "USERPROFILE",
        "SYSTEMROOT",
        "COMSPEC",
        "TEMP",
        "TMP",
        "LANG",
        "LC_ALL",
        "SSH_AUTH_SOCK",
        "SSH_AGENT_PID",
        "PYTHONUTF8",
        "PYTHONIOENCODING",
    }
    for key in probe_env:
        assert key.upper() in allowed, key
