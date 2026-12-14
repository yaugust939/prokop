"""Unit-тесты удалённого бэкенда SSH (без сети).

Реальный клиент ssh не нужен и не запускается: он подменяется скриптом в
``tmp_path``, который записывает argv и окружение и отвечает по маркеру
``MODE=<режим>`` в удалённой команде. Так проверяются контракт argv,
POSIX-цитирование, отображение каталогов, коды и категории ``255`` без
внешних зависимостей. Отдельная проверка исполняет собранную команду реальной
POSIX-оболочкой — она идёт только там, где ``sh`` есть (ubuntu/macos).
"""

from __future__ import annotations

import dataclasses
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from prokop.backends import ssh as ssh_module
from prokop.backends.errors import InfrastructureError
from prokop.backends.ssh import (
    ALLOWED_SSH_OPTIONS,
    CD_MISSING_MARKER,
    FORBIDDEN_SSH_OPTIONS,
    KNOWN_OPTION_KEYS,
    SSHBackend,
    SSHOptions,
    SSH_FAILURE,
    build_remote_command,
    build_ssh_argv,
    validate_remote_workdir,
)

#: Текущий интерпретатор: `python` на хосте может отсутствовать.
PYTHON = sys.executable

#: Тело файла ключа: не должно всплывать ни в argv, ни в ошибках.
KEY_BODY = "-----BEGIN OPENSSH PRIVATE KEY----- s3cr3t-body-must-not-leak"

#: Фейковый клиент ssh. Пишет argv и окружение рядом с собой.
FAKE_CLI = '''\
"""Фейковый клиент ssh для тестов бэкенда (без сети)."""

import json
import os
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).with_name("calls.jsonl")
ENV = Path(__file__).with_name("env.json")
args = sys.argv[1:]

with HERE.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args, ensure_ascii=False) + "\\n")
ENV.write_text(json.dumps(dict(os.environ), ensure_ascii=False), encoding="utf-8")

if "-G" in args:
    print("hostname fake.example.com")
    print("port 2222")
    sys.exit(0)

remote = args[-1]
match = re.search(r"MODE=([a-z0-9]+)", remote)
mode = match.group(1) if match else "ok"

if mode == "ok":
    print("ran: " + remote)
    sys.exit(0)
if mode == "code126":
    sys.exit(126)
if mode == "code254":
    sys.exit(254)
if mode == "unknown255":
    print("strange failure", file=sys.stderr)
    sys.exit(255)
if mode == "nocwd":
    # как настоящая dash/sh: cd выходит с кодом 1, а маркер печатает префикс
    print("sh: 1: cd: can't cd to /srv/w", file=sys.stderr)
    print("prokop:remote-workdir-missing", file=sys.stderr)
    sys.exit(1)
if mode == "nocwd255":
    # как bash при отсутствии каталога: код 1 и текст оболочки без маркера
    print("bash: line 1: cd: /srv/w: No such file or directory", file=sys.stderr)
    sys.exit(1)
if mode == "nocwdunmarked":
    # 255 без маркера (например, сама команда вернула 255 и написала про cd):
    # это результат команды, а не «каталога нет»
    print("bash: line 1: cd: /srv/w: No such file or directory", file=sys.stderr)
    sys.exit(255)
if mode == "nocwdmarker255":
    # маркер при коде 255 (клиент/оболочка вернули 255): всё равно «каталога нет»
    print("prokop:remote-workdir-missing", file=sys.stderr)
    sys.exit(255)
if mode == "network":
    print("ssh: connect to host fake.example.com port 22: Connection refused", file=sys.stderr)
    sys.exit(255)
if mode == "networklong":
    print("connection refused " + "x" * 500, file=sys.stderr)
    sys.exit(255)
if mode == "auth":
    print("deploy@fake.example.com: Permission denied (publickey).", file=sys.stderr)
    sys.exit(255)
if mode == "hostkey":
    print("Host key verification failed.", file=sys.stderr)
    sys.exit(255)
if mode == "identity":
    key = args[args.index("-i") + 1] if "-i" in args else "?"
    print("Warning: Identity file " + key + " not accessible: bad permissions", file=sys.stderr)
    sys.exit(255)
if mode == "config":
    print("command-line line 0: Bad configuration option: foo", file=sys.stderr)
    sys.exit(255)
if mode == "sleep":
    time.sleep(30)
    sys.exit(0)
if mode == "big":
    print("x" * 5000)
    sys.exit(0)
print("unhandled mode " + mode, file=sys.stderr)
sys.exit(99)
'''


# --- вспомогательное ------------------------------------------------------


def _calls(log: Path) -> list[list[str]]:
    if not log.exists():
        return []
    return [
        json.loads(line)
        for line in log.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _options(**kwargs) -> SSHOptions:
    """Настройки по умолчанию: хост и удалённый каталог обязательны."""
    base = {"host": "srv.example.com", "remote_workdir": "/srv/w"}
    base.update(kwargs)
    return SSHOptions(**base)


def _fake(
    tmp_path: Path,
    *,
    workdir: str = "work",
    timeout: float | None = 30.0,
    max_output_chars: int | None = None,
    **option_kwargs,
) -> tuple[SSHBackend, Path]:
    """Собрать бэкенд с фейковым клиентом; вернуть бэкенд и журнал вызовов."""
    script = tmp_path / "fake_ssh.py"
    script.write_text(FAKE_CLI, encoding="utf-8")
    options = _options(ssh_bin=(PYTHON, str(script)), **option_kwargs)
    extra = {} if max_output_chars is None else {"max_output_chars": max_output_chars}
    backend = SSHBackend(
        workspace=str(tmp_path / workdir),
        options=options,
        timeout=timeout,
        dump_dir=str(tmp_path / "dumps"),
        **extra,
    )
    return backend, script.parent / "calls.jsonl"


def _values(args: list[str], flag: str) -> list[str]:
    """Значения всех вхождений флага."""
    return [
        args[index + 1]
        for index, item in enumerate(args)
        if item == flag and index + 1 < len(args)
    ]


def _host_index(argv: list[str], host: str = "srv.example.com") -> int:
    return argv.index(host)


def _remote(cwd: str, args: str) -> str:
    """Ожидаемая строка удалённой команды: cd с маркером провала и exec."""
    return (
        f"cd {cwd} || {{ echo {CD_MISSING_MARKER} >&2 ; exit 1 ; }} "
        f"&& exec {args}"
    )


# --- golden argv ----------------------------------------------------------


def test_argv_contract_is_fixed(tmp_path):
    key = tmp_path / "id_ed25519"
    key.write_text(KEY_BODY, encoding="utf-8")
    options = _options(
        port=2222,
        user="deploy",
        identity_file=str(key),
        connect_timeout=7,
    )

    argv = build_ssh_argv(options, remote_workdir="/srv/w", argv=["echo", "a b"])

    assert argv[0] == "ssh"
    assert argv[1] == "-T"
    assert "-o" in argv and "BatchMode=yes" in argv
    assert "StrictHostKeyChecking=yes" in argv
    assert "ConnectTimeout=7" in argv
    assert "IdentitiesOnly=yes" in argv
    assert "ServerAliveInterval=15" in argv
    assert "ServerAliveCountMax=3" in argv
    assert _values(argv, "-p") == ["2222"]
    assert _values(argv, "-i") == [str(key)]
    assert _values(argv, "-l") == ["deploy"]
    assert "-t" not in argv and "-tt" not in argv
    # после хоста ровно один элемент — собранная удалённая команда
    assert len(argv) - argv.index("srv.example.com") - 1 == 1
    assert argv[-1] == _remote("/srv/w", "echo 'a b'")


def test_argv_has_no_client_only_flags_without_key(tmp_path):
    argv = build_ssh_argv(_options(), remote_workdir="/srv/w", argv=["true"])

    assert "IdentitiesOnly=yes" not in argv
    assert _values(argv, "-i") == []
    assert _values(argv, "-l") == []
    assert "-p" in argv and _values(argv, "-p") == ["22"]


@pytest.mark.parametrize("strict", ("yes", "accept-new", "no"))
def test_argv_carries_every_strict_host_key_mode(strict):
    options = _options(strict_host_key_checking=strict)

    argv = build_ssh_argv(options, remote_workdir="/srv/w", argv=["true"])

    assert f"StrictHostKeyChecking={strict}" in argv


def test_options_are_normalised_from_section(tmp_path):
    key = tmp_path / "id_ed25519"
    key.write_text(KEY_BODY, encoding="utf-8")
    hosts = tmp_path / "known_hosts"
    hosts.write_text("", encoding="utf-8")
    options = SSHOptions.from_dict(
        {
            "host": "srv.example.com",
            "port": "2222",
            "user": "deploy",
            "identity_file": str(key),
            "remote_workdir": "/srv/w/",
            "known_hosts": str(hosts),
            "strict_host_key_checking": "ACCEPT-NEW",
            "ssh_bin": "ssh -F /dev/null",
            "ssh_options": {"proxyjump": "bastion"},
        }
    )

    assert options.port == 2222
    assert options.remote_workdir == "/srv/w"
    assert options.strict_host_key_checking == "accept-new"
    assert options.ssh_bin == ("ssh", "-F", "/dev/null")
    assert options.ssh_options == (("ProxyJump", "bastion"),)

    argv = build_ssh_argv(options, remote_workdir=options.remote_workdir, argv=["true"])
    assert f"UserKnownHostsFile={hosts}" in argv
    assert "ProxyJump=bastion" in argv


def test_ssh_options_allowlist_and_order():
    options = _options(
        ssh_options={"proxyjump": "bastion", "serveraliveinterval": "5"}
    )

    argv = build_ssh_argv(options, remote_workdir="/srv/w", argv=["true"])

    assert "ProxyJump=bastion" in argv
    assert "ServerAliveInterval=5" in argv
    # опции пользователя перекрывают стандартные: у клиента действует последняя
    assert argv.index("ServerAliveCountMax=3") < argv.index("ServerAliveInterval=5")
    assert argv.index("ServerAliveInterval=5") < argv.index("-p")
    assert set(ALLOWED_SSH_OPTIONS) == {
        "ProxyJump",
        "ServerAliveInterval",
        "ServerAliveCountMax",
        "TCPKeepAlive",
        "ConnectionAttempts",
    }
    assert set(FORBIDDEN_SSH_OPTIONS) == {
        "proxycommand",
        "localcommand",
        "permitlocalcommand",
        "knownhostscommand",
        "match",
        "hostname",
    }


def test_known_option_keys_have_no_level_and_no_command_timeout():
    assert "level" not in KNOWN_OPTION_KEYS
    assert "command_timeout" not in KNOWN_OPTION_KEYS
    assert KNOWN_OPTION_KEYS == {
        "host",
        "port",
        "user",
        "identity_file",
        "remote_workdir",
        "connect_timeout",
        "known_hosts",
        "strict_host_key_checking",
        "ssh_bin",
        "ssh_options",
    }


def test_options_are_immutable():
    options = _options()

    with pytest.raises(dataclasses.FrozenInstanceError):
        options.host = "other"  # type: ignore[misc]


# --- POSIX-цитирование и инъекции -----------------------------------------


INJECTIONS = (
    "x; rm -rf /",
    "a && b",
    "$(touch /tmp/pwned)",
    "a | b",
    "out>o",
    "`id`",
    "quote'single",
    'quote"double',
    "with space",
    "line\nbreak",
    "back\\slash",
    "tab\there",
)


def test_injections_round_trip_through_shlex():
    argv = ["echo", *INJECTIONS]

    remote = build_remote_command("/srv/w", argv)
    tokens = shlex.split(remote)

    # cd <путь> || { echo <маркер> >&2 ; exit 1 ; } && exec <argv…>
    assert tokens[:4] == ["cd", "/srv/w", "||", "{"]
    assert tokens[tokens.index("&&") + 1] == "exec"
    assert tokens[tokens.index("&&") + 2:] == argv, tokens


def test_remote_command_quotes_workdir_with_space():
    remote = build_remote_command("/srv/w path", ["pwd"])

    assert remote == _remote("'/srv/w path'", "pwd")
    assert shlex.split(remote)[1] == "/srv/w path"


def test_remote_command_requires_argv_and_rejects_nul():
    with pytest.raises(InfrastructureError) as exc:
        build_remote_command("/srv/w", [])
    assert "пустая команда" in str(exc.value)

    with pytest.raises(InfrastructureError) as exc:
        build_remote_command("/srv/w", ["echo", "a\x00b"])
    assert "NUL" in str(exc.value)


def test_run_rejects_shell_syntax_in_string(tmp_path):
    backend, log = _fake(tmp_path)

    with pytest.raises(InfrastructureError) as exc:
        backend.run("echo a; echo b")
    assert "shell-синтаксис" in str(exc.value)

    with pytest.raises(InfrastructureError) as exc:
        backend.run("echo a\necho b")
    assert "shell-синтаксис" in str(exc.value)

    assert _calls(log) == []


@pytest.mark.skipif(os.name == "nt", reason="нужен POSIX sh (ubuntu/macos в tests-full.yml)")
def test_remote_command_runs_under_real_posix_sh(tmp_path):
    work = tmp_path / "work"
    (work / "sub").mkdir(parents=True)
    marker = tmp_path / "pwned"
    payload = f"x; touch {marker.as_posix()}"

    remote = build_remote_command(work.as_posix(), ["echo", payload])
    completed = subprocess.run(
        ["sh", "-c", remote], capture_output=True, text=True, encoding="utf-8"
    )

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == payload
    assert not marker.exists()

    # провал cd-префикса виден оболочке и не превращается в исполнение наугад
    missing = build_remote_command("/no-such-dir-prokop", ["true"])
    failed = subprocess.run(
        ["sh", "-c", missing], capture_output=True, text=True, encoding="utf-8"
    )
    assert failed.returncode == 1
    assert CD_MISSING_MARKER in failed.stderr
    assert "No such file or directory" in failed.stderr or "can't cd to" in failed.stderr


# --- рабочий каталог ------------------------------------------------------


def test_cwd_maps_to_remote_workdir(tmp_path):
    backend, log = _fake(tmp_path)
    (tmp_path / "work" / "sub").mkdir(parents=True)

    backend.run_argv(["true"])
    backend.run_argv(["true"], cwd=str(tmp_path / "work" / "sub"))

    calls = _calls(log)
    assert calls[0][-1] == _remote("/srv/w", "true")
    assert calls[1][-1] == _remote("/srv/w/sub", "true")


def test_cwd_outside_workspace_is_infra_error(tmp_path):
    backend, log = _fake(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()

    with pytest.raises(InfrastructureError) as exc:
        backend.run_argv(["true"], cwd=str(outside))
    assert "вне рабочей копии" in str(exc.value)

    assert _calls(log) == []


def test_cd_changes_remote_cwd_without_connection(tmp_path):
    backend, log = _fake(tmp_path)
    (tmp_path / "work" / "sub").mkdir(parents=True)

    result = backend.run("cd sub")
    assert result.exit_code == 0
    assert result.ok
    assert backend.remote_cwd == "/srv/w/sub"
    assert backend.cwd.endswith("sub")
    assert _calls(log) == []

    # абсолютный удалённый путь принимается как каталог запуска
    result = backend.run("cd /srv/w")
    assert result.exit_code == 0
    assert backend.remote_cwd == "/srv/w"
    assert _calls(log) == []

    # несуществующий каталог не меняет состояние и не считается сбоем
    result = backend.run("cd absent")
    assert result.exit_code == 0
    assert backend.remote_cwd == "/srv/w"
    assert _calls(log) == []


def test_cd_outside_workspace_is_infra_error(tmp_path):
    backend, log = _fake(tmp_path)

    for command in ("cd ..", "cd /srv/other", "cd /tmp"):
        with pytest.raises(InfrastructureError) as exc:
            backend.run(command)
        assert "вне рабочей копии" in str(exc.value), command

    with pytest.raises(InfrastructureError) as exc:
        backend.run("cd")
    assert "домашний каталог" in str(exc.value)

    assert _calls(log) == []


def test_empty_argv_does_not_spawn(tmp_path):
    backend, log = _fake(tmp_path)

    assert backend.run_argv([]).exit_code == 0
    assert backend.run("   ").exit_code == 0
    assert _calls(log) == []


def test_tracked_cd_is_applied_after_successful_command(tmp_path):
    backend, log = _fake(tmp_path)
    (tmp_path / "work" / "sub").mkdir(parents=True)

    result = backend.run("true")
    assert result.ok

    backend.run_argv(["true"], cwd=str(tmp_path / "work" / "sub"))
    assert backend.remote_cwd == "/srv/w"
    assert _calls(log)[1][-1] == _remote("/srv/w/sub", "true")


# --- окружение ------------------------------------------------------------


def test_env_is_rejected_and_never_reaches_client(tmp_path, monkeypatch):
    backend, log = _fake(tmp_path)

    with pytest.raises(InfrastructureError) as exc:
        backend.run_argv(["true"], env={"TOKEN": "s3cr3t"})
    assert "не передаёт окружение" in str(exc.value)
    assert "s3cr3t" not in str(exc.value)

    with pytest.raises(InfrastructureError) as exc:
        backend.run("true", env={"TOKEN": "s3cr3t"})
    assert "не передаёт окружение" in str(exc.value)

    assert _calls(log) == []
    log_text = log.read_text(encoding="utf-8") if log.exists() else ""
    assert "s3cr3t" not in log_text


def test_empty_env_is_allowed(tmp_path):
    backend, log = _fake(tmp_path)

    assert backend.run_argv(["true"], env={}).ok
    assert len(_calls(log)) == 1


def test_client_env_is_allowlisted_only(tmp_path, monkeypatch):
    monkeypatch.setenv("PROKOP_TEST_SECRET", "s3cr3t-token")
    backend, _ = _fake(tmp_path)
    env_log = tmp_path / "env.json"

    assert backend.run_argv(["true"]).ok

    client_env = json.loads(env_log.read_text(encoding="utf-8"))
    assert "PROKOP_TEST_SECRET" not in client_env
    assert "s3cr3t-token" not in json.dumps(client_env)
    allowed = {key.upper() for key in ssh_module._CLI_ENV_KEYS}
    allowed |= {"PYTHONUTF8", "PYTHONIOENCODING"}
    for key in client_env:
        # Windows отдаёт имена переменных в верхнем регистре.
        assert key.upper() in allowed, key


def test_key_body_never_appears_in_argv_or_errors(tmp_path):
    key = tmp_path / "id_ed25519"
    key.write_text(KEY_BODY, encoding="utf-8")
    backend, log = _fake(tmp_path, identity_file=str(key))

    with pytest.raises(InfrastructureError) as exc:
        backend.run_argv(["echo", "MODE=identity"])

    message = str(exc.value)
    assert "ssh identity" in message
    assert str(key) in message
    assert KEY_BODY not in message
    assert "s3cr3t-body-must-not-leak" not in message

    calls_text = log.read_text(encoding="utf-8")
    passed_args = [part for call in _calls(log) for part in call]
    assert str(key) in passed_args, passed_args
    assert KEY_BODY not in calls_text
    assert "s3cr3t-body-must-not-leak" not in calls_text


# --- коды возврата и категории 255 ----------------------------------------


def test_command_exit_codes_are_returned(tmp_path):
    backend, log = _fake(tmp_path)

    assert backend.run_argv(["echo", "MODE=ok"]).exit_code == 0
    assert backend.run_argv(["echo", "MODE=code126"]).exit_code == 126
    assert backend.run_argv(["echo", "MODE=code254"]).exit_code == 254

    result = backend.run_argv(["echo", "MODE=code254"])
    assert result.exit_code == 254
    assert result.timed_out is False
    assert len(_calls(log)) == 4


def test_unrecognised_255_is_a_command_result(tmp_path):
    backend, log = _fake(tmp_path)

    result = backend.run_argv(["echo", "MODE=unknown255"])

    assert result.exit_code == SSH_FAILURE == 255
    assert not result.timed_out
    assert "strange failure" in result.stderr
    assert len(_calls(log)) == 1


@pytest.mark.parametrize(
    "mode, category",
    (
        ("network", "network"),
        ("auth", "auth"),
        ("hostkey", "host_key"),
        ("identity", "identity"),
        ("config", "config"),
    ),
)
def test_failure_categories(tmp_path, mode, category):
    backend, _ = _fake(tmp_path)

    with pytest.raises(InfrastructureError) as exc:
        backend.run_argv(["echo", f"MODE={mode}"])

    message = str(exc.value)
    assert message.startswith(f"ssh {category}: "), message
    reason = message.split(f"ssh {category}: ", 1)[1]
    assert len(reason) <= 200, len(reason)


def test_host_key_error_points_to_ssh_keyscan(tmp_path):
    hosts = tmp_path / "known_hosts"
    hosts.write_text("", encoding="utf-8")
    backend, _ = _fake(tmp_path, port=2222, known_hosts=str(hosts))

    with pytest.raises(InfrastructureError) as exc:
        backend.run_argv(["echo", "MODE=hostkey"])

    message = str(exc.value)
    assert "ssh host_key" in message
    assert "ssh-keyscan -p 2222 srv.example.com" in message
    assert str(hosts) in message
    assert "accept-new" in message


def test_long_reason_is_truncated_to_200_chars(tmp_path):
    backend, _ = _fake(tmp_path)

    with pytest.raises(InfrastructureError) as exc:
        backend.run_argv(["echo", "MODE=networklong"])

    reason = str(exc.value).split("ssh network: ", 1)[1]
    assert len(reason) == 200
    assert reason.startswith("connection refused")


def test_missing_remote_directory_has_its_own_error(tmp_path):
    """Провал cd распознаётся по маркеру при коде оболочки 1, а не 255."""
    backend, _ = _fake(tmp_path)

    with pytest.raises(InfrastructureError) as exc:
        backend.run_argv(["echo", "MODE=nocwd"])

    message = str(exc.value)
    assert "удалённый рабочий каталог не найден: /srv/w" in message
    assert "воркспейс не синхронизирован" in message


def test_cd_marker_wins_over_code_255(tmp_path):
    """Маркер провала cd распознаётся при любом коде возврата, в том числе 255."""
    backend, _ = _fake(tmp_path)

    with pytest.raises(InfrastructureError) as exc:
        backend.run_argv(["echo", "MODE=nocwdmarker255"])

    assert "удалённый рабочий каталог не найден: /srv/w" in str(exc.value)


def test_marker_comes_from_remote_command_prefix(tmp_path):
    """Маркер печатает сам префикс удалённой команды, а не текст оболочки."""
    backend, log = _fake(tmp_path)

    with pytest.raises(InfrastructureError):
        backend.run_argv(["echo", "MODE=nocwd"])

    remote = _calls(log)[-1][-1]
    assert remote.startswith(f"cd /srv/w || {{ echo {CD_MISSING_MARKER} >&2")


def test_unmarked_shell_text_at_255_is_a_command_result(tmp_path):
    """Текст «cd: … No such file» без маркера — результат команды, не ошибка cd."""
    backend, _ = _fake(tmp_path)

    result = backend.run_argv(["echo", "MODE=nocwdunmarked"])

    assert result.exit_code == 255
    assert "No such file or directory" in result.stderr


def test_unmarked_shell_text_at_code_1_is_a_command_result(tmp_path):
    """Код 1 без маркера — код удалённой команды (bash-текст cd не улика)."""
    backend, _ = _fake(tmp_path)

    result = backend.run_argv(["echo", "MODE=nocwd255"])

    assert result.exit_code == 1
    assert "No such file or directory" in result.stderr


def test_missing_client_is_infra_error(tmp_path):
    backend = SSHBackend(
        workspace=str(tmp_path / "work"),
        options=_options(ssh_bin=("prokop-no-such-ssh-binary",)),
    )

    with pytest.raises(InfrastructureError) as exc:
        backend.run_argv(["true"])

    assert "не удалось запустить ssh" in str(exc.value)


def test_timeout_kills_client(tmp_path, monkeypatch):
    calls: list[int] = []
    real_kill = ssh_module.kill_tree

    def spy(proc):
        calls.append(proc.pid)
        real_kill(proc)

    monkeypatch.setattr(ssh_module, "kill_tree", spy)
    backend, _ = _fake(tmp_path, timeout=1.0)

    result = backend.run_argv(["echo", "MODE=sleep"])

    assert result.timed_out is True
    assert result.exit_code == -1
    assert calls, "дерево процессов клиента не убито"


def test_long_output_is_truncated_and_dumped(tmp_path):
    backend, _ = _fake(tmp_path, max_output_chars=100)

    result = backend.run_argv(["echo", "MODE=big"])

    assert result.truncated is True
    assert result.dump_path is not None
    dump = Path(result.dump_path)
    assert dump.is_file()
    assert dump.read_text(encoding="utf-8").strip() == "x" * 5000
    assert len(result.output) <= 200


# --- опции и разбор секции ------------------------------------------------


@pytest.mark.parametrize("host", ("", "   ", "-oProxyCommand=id", "user@host", "host name", "ho\tst", "h\x00"))
def test_bad_hosts_are_rejected(host):
    with pytest.raises(InfrastructureError) as exc:
        _options(host=host)

    assert "хост ssh" in str(exc.value)


@pytest.mark.parametrize("host", ("srv.example.com", "10.0.0.1", "[::1]", "host_name-1"))
def test_good_hosts_are_accepted(host):
    assert _options(host=host).host == host


@pytest.mark.parametrize("port", (0, 65536, -1, "abc", 22.5))
def test_bad_ports_are_rejected(port):
    with pytest.raises(InfrastructureError) as exc:
        _options(port=port)

    assert "порт ssh" in str(exc.value)


@pytest.mark.parametrize("value", (0, 61, -1, 22.5, True, False, "abc", "0"))
def test_bad_connect_timeout_is_rejected(value):
    """connect_timeout — целое 1..60; мусор не уходит в -o ConnectTimeout=…."""
    with pytest.raises(InfrastructureError) as exc:
        _options(connect_timeout=value)

    message = str(exc.value)
    assert "connect_timeout" in message
    assert "backends.ssh.connect_timeout" in message


@pytest.mark.parametrize("value, expected", ((1, 1), (60, 60), ("10", 10), (30, 30)))
def test_good_connect_timeout_is_accepted(value, expected):
    options = _options(connect_timeout=value)

    assert options.connect_timeout == expected
    argv = build_ssh_argv(options, remote_workdir="/srv/w", argv=["true"])
    assert f"ConnectTimeout={expected}" in argv


def test_bad_connect_timeout_through_section():
    with pytest.raises(InfrastructureError) as exc:
        SSHOptions.from_dict(
            {"host": "h", "remote_workdir": "/w", "connect_timeout": "abc"}
        )

    assert "connect_timeout" in str(exc.value)


@pytest.mark.parametrize("value", (42, {"a": 1}, True, "", [123], ["ssh", ""], ["  "]))
def test_bad_ssh_bin_is_infra_error(value):
    """Плохая форма ssh_bin — InfrastructureError, а не сырой TypeError."""
    with pytest.raises(InfrastructureError) as exc:
        _options(ssh_bin=value)

    message = str(exc.value)
    assert "ssh_bin" in message


def test_ssh_bin_string_and_sequence_are_accepted():
    assert _options(ssh_bin="ssh -F /dev/null").ssh_bin == ("ssh", "-F", "/dev/null")
    assert _options(ssh_bin=("ssh", "-T")).ssh_bin == ("ssh", "-T")
    assert _options(ssh_bin=["ssh"]).ssh_bin == ("ssh",)


def test_none_timeout_defaults_to_120(tmp_path):
    """timeout=None не означает «ждать вечно»: действует DEFAULT_TIMEOUT."""
    backend = SSHBackend(
        workspace=str(tmp_path / "work"),
        options=_options(),
        timeout=None,
    )

    assert backend.timeout == 120.0
    assert ssh_module.DEFAULT_TIMEOUT == 120.0


@pytest.mark.parametrize("user", ("root;id", "-root", "root user", "root@host", ""))
def test_bad_users_are_rejected(user):
    with pytest.raises(InfrastructureError) as exc:
        _options(user=user)

    assert "пользовател" in str(exc.value) or "user" in str(exc.value)


@pytest.mark.parametrize(
    "workdir",
    ("relative/w", "~/w", "/w/../etc", "C:/w", "/w\\x", "/w\nx", "/w\x00x", ""),
)
def test_bad_remote_workdirs_are_rejected(workdir):
    with pytest.raises(InfrastructureError) as exc:
        _options(remote_workdir=workdir)

    assert "рабочий каталог" in str(exc.value)


def test_remote_workdir_is_normalised():
    assert validate_remote_workdir("/srv//w/") == "/srv/w"
    assert _options(remote_workdir="/srv/w/").remote_workdir == "/srv/w"


@pytest.mark.parametrize("strict", ("maybe", "true", "off", "YES!"))
def test_bad_strict_host_key_values_are_rejected(strict):
    with pytest.raises(InfrastructureError) as exc:
        _options(strict_host_key_checking=strict)

    assert "strict_host_key_checking" in str(exc.value)


@pytest.mark.parametrize(
    "option",
    (
        "ProxyCommand",
        "LocalCommand",
        "PermitLocalCommand",
        "KnownHostsCommand",
        "Match",
        "Hostname",
        "proxycommand",
    ),
)
def test_forbidden_ssh_options_are_rejected_by_name(option):
    with pytest.raises(InfrastructureError) as exc:
        _options(ssh_options={option: "id"})

    message = str(exc.value)
    assert "запрещена" in message
    assert option in message


@pytest.mark.parametrize(
    "value",
    (
        ("IdentityFile", "/etc/passwd"),
        ("RemoteCommand", "id"),
        ("UserKnownHostsFile", "/tmp/x"),
        ("StrictHostKeyChecking", "no"),
    ),
)
def test_options_outside_allowlist_are_rejected(value):
    with pytest.raises(InfrastructureError) as exc:
        _options(ssh_options={value[0]: value[1]})

    message = str(exc.value)
    assert "не разрешена" in message
    assert value[0] in message
    assert "ProxyJump" in message


@pytest.mark.parametrize("value", ("a b", "a\tb", "a\x00b", ""))
def test_option_values_with_spaces_or_empty_are_rejected(value):
    with pytest.raises(InfrastructureError) as exc:
        _options(ssh_options={"ProxyJump": value})

    assert "опции ssh" in str(exc.value)


@pytest.mark.parametrize(
    "option", ("ProxyJump=bastion", [("ProxyJump", "bastion")])
)
def test_option_forms_are_accepted(option):
    assert _options(ssh_options=option).ssh_options == (("ProxyJump", "bastion"),)


def test_option_string_without_value_is_rejected():
    with pytest.raises(InfrastructureError) as exc:
        _options(ssh_options="ProxyJump")

    assert "Key=Value" in str(exc.value)


def test_unknown_option_form_is_rejected():
    with pytest.raises(InfrastructureError) as exc:
        _options(ssh_options=42)

    assert "опция ssh" in str(exc.value)


@pytest.mark.parametrize("field", ("identity_file", "known_hosts"))
def test_empty_paths_in_section_are_rejected(field):
    with pytest.raises(InfrastructureError) as exc:
        SSHOptions.from_dict(
            {"host": "h", "remote_workdir": "/w", field: ""}
        )

    assert "пустой путь" in str(exc.value)


def test_identity_file_must_be_a_file(tmp_path):
    directory = tmp_path / "keys"
    directory.mkdir()

    with pytest.raises(InfrastructureError) as exc:
        SSHOptions.from_dict(
            {"host": "h", "remote_workdir": "/w", "identity_file": str(directory)}
        )

    assert "файл ключа ssh не найден" in str(exc.value)

    with pytest.raises(InfrastructureError) as exc:
        SSHOptions.from_dict(
            {"host": "h", "remote_workdir": "/w", "identity_file": str(tmp_path / "absent")}
        )
    assert "файл ключа ssh не найден" in str(exc.value)


def test_known_hosts_directory_must_exist(tmp_path):
    with pytest.raises(InfrastructureError) as exc:
        SSHOptions.from_dict(
            {
                "host": "h",
                "remote_workdir": "/w",
                "known_hosts": str(tmp_path / "nope" / "known_hosts"),
            }
        )

    assert "каталог known_hosts не найден" in str(exc.value)


def test_known_hosts_with_space_is_rejected(tmp_path):
    with pytest.raises(InfrastructureError) as exc:
        _options(known_hosts=str(tmp_path / "a b" / "known_hosts"))

    assert "пробелы" in str(exc.value)


def test_known_hosts_is_expanded_and_passed_as_option(tmp_path):
    hosts = tmp_path / "known_hosts"
    hosts.write_text("", encoding="utf-8")
    options = SSHOptions.from_dict(
        {"host": "h", "remote_workdir": "/w", "known_hosts": str(hosts)}
    )

    argv = build_ssh_argv(options, remote_workdir="/w", argv=["true"])

    assert f"UserKnownHostsFile={hosts}" in argv


@pytest.mark.parametrize("key", ("level", "command_timeout"))
def test_unknown_section_keys_are_rejected(key):
    with pytest.raises(InfrastructureError) as exc:
        SSHOptions.from_dict({"host": "h", "remote_workdir": "/w", key: "x"})

    message = str(exc.value)
    assert "неизвестный ключ backends.ssh" in message
    assert key in message


def test_section_must_be_mapping():
    with pytest.raises(InfrastructureError) as exc:
        SSHOptions.from_dict(["host"])  # type: ignore[arg-type]

    assert "должна быть словарём" in str(exc.value)


def test_empty_section_reports_missing_host():
    with pytest.raises(InfrastructureError) as exc:
        SSHOptions.from_dict({})

    assert "хост ssh не задан" in str(exc.value)


def test_missing_remote_workdir_is_reported():
    with pytest.raises(InfrastructureError) as exc:
        SSHOptions(host="h")

    assert "рабочий каталог" in str(exc.value)


def test_empty_ssh_bin_is_rejected():
    with pytest.raises(InfrastructureError) as exc:
        _options(ssh_bin=())

    assert "исполняемый файл ssh" in str(exc.value)
