"""Тесты контейнерного бэкенда Docker (без реального Docker).

Реальный демон в тестах не нужен: docker CLI подменяется скриптом, который
записывает полученный argv и отвечает предсказуемо. Так проверяется контракт
флагов, отображение каталогов и обработка кодов без внешних зависимостей.
"""

from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path

import pytest

from prokop.backends.docker import (
    DEFAULT_IMAGE,
    WORKSPACE,
    DockerBackend,
    DockerOptions,
    build_docker_argv,
)
from prokop.backends.errors import InfrastructureError

#: Текущий интерпретатор: `python` на хосте может отсутствовать.
PYTHON = sys.executable

#: Фейковый docker CLI. Пишет argv в `calls.jsonl` рядом с собой.
FAKE_CLI = '''\
"""Фейковый docker CLI для тестов бэкенда."""

import json
import os
import sys
import time
from pathlib import Path

LOG = Path(__file__).with_name("calls.jsonl")
args = sys.argv[1:]

with LOG.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args, ensure_ascii=False) + "\\n")

if args and args[0] == "rm":
    sys.exit(0)

image = os.environ.get("FAKE_IMAGE", "python:3.12-slim")
tail = args[args.index(image) + 1:] if image in args else []

if tail[:1] == ["exit"]:
    sys.exit(int(tail[1]))
if tail[:1] == ["sleep"]:
    time.sleep(30)
if tail[:1] == ["show"]:
    print(os.environ.get(tail[1], ""))
    sys.exit(0)
if tail[:1] == ["big"]:
    print("x" * 400)
    sys.exit(0)

print("ran: " + " ".join(tail))
'''


def _calls(log: Path) -> list[list[str]]:
    if not log.exists():
        return []
    return [
        json.loads(line)
        for line in log.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _make(
    tmp_path: Path,
    *,
    level: str = "workspace",
    workdir: str = "work",
    **option_kwargs,
) -> tuple[DockerBackend, Path]:
    """Собрать бэкенд с фейковым CLI; вернуть бэкенд и журнал вызовов."""
    script = tmp_path / "fake_docker.py"
    script.write_text(FAKE_CLI, encoding="utf-8")
    options = DockerOptions(
        level=level,
        docker_bin=(PYTHON, str(script)),
        **option_kwargs,
    )
    backend = DockerBackend(
        workspace=str(tmp_path / workdir),
        options=options,
        dump_dir=str(tmp_path / "dumps"),
    )
    return backend, script.parent / "calls.jsonl"


def _pair(args: list[str], flag: str) -> list[str]:
    """Значения всех вхождений флага."""
    values = []
    for index, item in enumerate(args):
        if item == flag and index + 1 < len(args):
            values.append(args[index + 1])
    return values


# --- контракт argv ---------------------------------------------------------


def test_run_argv_maps_to_docker_run(tmp_path):
    backend, log = _make(tmp_path)
    result = backend.run_argv(["python", "-c", "print(1)"])

    assert result.ok
    args = _calls(log)[0]

    run_index = args.index("run")
    assert run_index == 0, args[:3]
    assert args[run_index + 1] == "--rm"
    assert args[run_index + 2] == "--init"

    name = _pair(args, "--name")
    assert len(name) == 1
    assert re.fullmatch(r"prokop-[0-9a-f]{12}", name[0])

    # сеть по умолчанию для уровня workspace — none; проброса портов нет
    assert _pair(args, "--network") == ["none"]
    assert "-p" not in args
    assert "--publish" not in args

    # корень только на чтение и сброс capabilities
    assert "--read-only" in args
    assert _pair(args, "--cap-drop") == ["ALL"]
    assert _pair(args, "--security-opt") == ["no-new-privileges"]

    # окружение — по именам, без значений
    assert _pair(args, "-e") == ["PYTHONUTF8"]

    # монтирование рабочего каталога и рабочий каталог
    mount = _pair(args, "--mount")[0]
    assert mount.startswith("type=bind,source=")
    assert mount.endswith(f",target={WORKSPACE}")
    assert ",readonly" not in mount
    assert _pair(args, "-w") == [WORKSPACE]

    # образ и команда — в конце
    tail_index = args.index(DEFAULT_IMAGE)
    assert args[tail_index + 1:] == ["python", "-c", "print(1)"]

    # интерактивность контейнера не запрашивается
    assert "-t" not in args
    assert "-i" not in args
    assert "--tty" not in args
    assert "--interactive" not in args


def test_run_argv_returns_command_output(tmp_path):
    backend, _ = _make(tmp_path)
    result = backend.run_argv(["echo", "привет"])
    assert result.ok
    assert "ran: echo привет" in result.output
    assert result.timed_out is False


def test_run_string_goes_through_argv(tmp_path):
    backend, log = _make(tmp_path)
    result = backend.run("echo hi")
    assert result.ok
    assert "ran: echo hi" in result.output
    args = _calls(log)[0]
    assert args[-2:] == ["echo", "hi"]


# --- уровни изоляции -------------------------------------------------------


def test_restricted_requires_user(tmp_path):
    backend, log = _make(tmp_path, level="restricted")
    with pytest.raises(InfrastructureError):
        backend.run_argv(["echo", "hi"])
    # контейнер не запускался
    assert _calls(log) == []


def test_restricted_level_flags(tmp_path):
    backend, log = _make(tmp_path, level="restricted", user="1000:1000")
    assert backend.run_argv(["echo", "hi"]).ok
    args = _calls(log)[0]

    assert _pair(args, "--network") == ["none"]
    assert _pair(args, "--mount")[0].endswith(",target=/workspace,readonly")
    assert "--read-only" in args
    assert _pair(args, "--cap-drop") == ["ALL"]
    assert _pair(args, "--user") == ["1000:1000"]
    assert _pair(args, "--tmpfs")


def test_workspace_level_is_writable_and_isolated(tmp_path):
    backend, log = _make(tmp_path, level="workspace")
    assert backend.run_argv(["echo", "hi"]).ok
    args = _calls(log)[0]

    assert _pair(args, "--network") == ["none"]
    assert ",readonly" not in _pair(args, "--mount")[0]
    assert "--read-only" in args
    assert _pair(args, "--tmpfs")


def test_privileged_level_relaxes_isolation(tmp_path):
    backend, log = _make(tmp_path, level="privileged")
    assert backend.run_argv(["echo", "hi"]).ok
    args = _calls(log)[0]

    assert _pair(args, "--network") == ["bridge"]
    assert "--read-only" not in args
    assert "--cap-drop" not in args
    assert _pair(args, "--tmpfs") == []


def test_host_network_only_for_privileged(tmp_path):
    backend, log = _make(tmp_path, level="privileged", network="host")
    assert backend.run_argv(["echo", "hi"]).ok
    assert _pair(_calls(log)[0], "--network") == ["host"]

    strict, _ = _make(tmp_path, level="workspace", network="host")
    before = len(_calls(log))
    with pytest.raises(InfrastructureError):
        strict.run_argv(["echo", "hi"])
    assert len(_calls(log)) == before


def test_unknown_level_is_infra_error():
    with pytest.raises(InfrastructureError):
        DockerOptions(level="god-mode")


def test_unknown_network_is_infra_error():
    with pytest.raises(InfrastructureError):
        DockerOptions(network="vpn")


def test_read_only_cannot_be_disabled_outside_privileged(tmp_path):
    backend, _ = _make(tmp_path, level="workspace", read_only=False)
    with pytest.raises(InfrastructureError):
        backend.run_argv(["echo", "hi"])


def test_resource_limits_are_passed(tmp_path):
    backend, log = _make(tmp_path, pids_limit=64, cpus="1.5", memory="512m")
    assert backend.run_argv(["echo", "hi"]).ok
    args = _calls(log)[0]

    assert _pair(args, "--pids-limit") == ["64"]
    assert _pair(args, "--cpus") == ["1.5"]
    assert _pair(args, "--memory") == ["512m"]
    assert _pair(args, "--memory-swap") == ["512m"]


# --- секреты и окружение ---------------------------------------------------


def test_secret_values_never_reach_argv(tmp_path, monkeypatch):
    monkeypatch.setenv("MONKEY_SECRET", "top-secret-value")
    backend, log = _make(tmp_path)

    result = backend.run_argv(["show", "APP_TOKEN"], env={"APP_TOKEN": "s3cr3t-value"})
    assert result.ok

    args = _calls(log)[0]
    joined = " ".join(args)
    assert _pair(args, "-e") == ["PYTHONUTF8", "APP_TOKEN"]
    assert "s3cr3t-value" not in joined
    assert "MONKEY_SECRET" not in args
    assert "top-secret-value" not in joined
    # значение дошло до процесса контейнера только через окружение CLI
    assert result.output.strip() == "s3cr3t-value"


def test_ambient_env_is_not_forwarded(tmp_path, monkeypatch):
    monkeypatch.setenv("PROKOP_AMBIENT_NOISE", "leak")
    backend, log = _make(tmp_path)
    assert backend.run_argv(["echo", "hi"]).ok
    assert "PROKOP_AMBIENT_NOISE" not in _calls(log)[0]


def test_pythonutf8_env_name_is_not_duplicated(tmp_path):
    backend, log = _make(tmp_path)
    assert backend.run_argv(["echo", "hi"], env={"PYTHONUTF8": "1"}).ok
    assert _pair(_calls(log)[0], "-e") == ["PYTHONUTF8"]


# --- рабочий каталог -------------------------------------------------------


def test_cd_moves_tracked_directory(tmp_path):
    backend, log = _make(tmp_path)
    (tmp_path / "work" / "sub").mkdir(parents=True)

    assert backend.run("cd sub").exit_code == 0
    assert Path(backend.cwd) == (tmp_path / "work" / "sub").resolve()
    assert backend.container_cwd == "/workspace/sub"

    assert backend.run_argv(["echo", "hi"]).ok
    assert _pair(_calls(log)[0], "-w") == ["/workspace/sub"]


def test_cwd_argument_is_mapped_into_container(tmp_path):
    backend, log = _make(tmp_path)
    (tmp_path / "work" / "nested").mkdir(parents=True)

    assert backend.run_argv(["echo", "hi"], cwd=str(tmp_path / "work" / "nested")).ok
    assert _pair(_calls(log)[0], "-w") == ["/workspace/nested"]


def test_container_path_is_accepted_as_cwd(tmp_path):
    backend, log = _make(tmp_path)
    (tmp_path / "work" / "nested").mkdir(parents=True)

    assert backend.run_argv(["echo", "hi"], cwd="/workspace/nested").ok
    assert _pair(_calls(log)[0], "-w") == ["/workspace/nested"]


def test_cwd_outside_workspace_is_infra_error(tmp_path):
    backend, log = _make(tmp_path)
    with pytest.raises(InfrastructureError):
        backend.run("cd ..")
    with pytest.raises(InfrastructureError):
        backend.run_argv(["echo", "hi"], cwd=str(tmp_path))
    with pytest.raises(InfrastructureError):
        backend.run("cd /tmp")
    assert _calls(log) == []


def test_cd_to_missing_directory_does_not_break(tmp_path):
    backend, _ = _make(tmp_path)
    before = backend.cwd
    assert backend.run("cd nowhere").exit_code == 0
    assert backend.cwd == before


# --- отказ от оболочки -----------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "echo hi && ls",
        "echo hi; ls",
        "echo hi | wc -l",
        "echo hi > file",
        "echo $(whoami)",
        "echo `whoami`",
        "echo a\necho b",
    ],
)
def test_run_rejects_shell_commands(tmp_path, command):
    backend, log = _make(tmp_path)
    with pytest.raises(InfrastructureError):
        backend.run(command)
    assert _calls(log) == []


# --- коды возврата и сбои ---------------------------------------------------


def test_exit_code_125_is_infra_error(tmp_path):
    backend, _ = _make(tmp_path)
    with pytest.raises(InfrastructureError):
        backend.run_argv(["exit", "125"])


def test_exit_code_126_stays_command_result(tmp_path):
    backend, _ = _make(tmp_path)
    result = backend.run_argv(["exit", "126"])
    assert result.exit_code == 126
    assert not result.ok
    assert result.timed_out is False


def test_regular_exit_code_is_passed_through(tmp_path):
    backend, _ = _make(tmp_path)
    assert backend.run_argv(["exit", "7"]).exit_code == 7


def test_missing_docker_binary_is_infra_error(tmp_path):
    options = DockerOptions(docker_bin=("prokop-no-such-docker-binary",))
    backend = DockerBackend(workspace=str(tmp_path / "work"), options=options)
    with pytest.raises(InfrastructureError):
        backend.run_argv(["echo", "hi"])


# --- таймаут и уборка ------------------------------------------------------


def test_timeout_kills_container_and_removes_it(tmp_path):
    backend, log = _make(tmp_path)
    started = time.monotonic()
    result = backend.run_argv(["sleep"], timeout=0.3)
    elapsed = time.monotonic() - started

    assert result.timed_out is True
    assert not result.ok
    assert result.exit_code == -1
    assert elapsed < 15

    calls = _calls(log)
    name = _pair(calls[0], "--name")[0]
    assert calls[-1] == ["rm", "-f", name]


# --- вывод -----------------------------------------------------------------


def test_output_is_truncated_and_dumped(tmp_path):
    backend, _ = _make(tmp_path)
    backend.max_output_chars = 50
    result = backend.run_argv(["big"])

    assert result.truncated is True
    assert result.dump_path is not None
    dump = Path(result.dump_path)
    assert dump.exists()
    assert len(dump.read_text(encoding="utf-8")) > len(result.output)


# --- настройки -------------------------------------------------------------


def test_options_from_dict():
    options = DockerOptions.from_dict(
        {
            "image": "alpine:3.20@sha256:" + "0" * 64,
            "level": "restricted",
            "docker_bin": "docker",
            "network": "none",
            "user": "1000:1000",
            "read_only": True,
            "tmpfs": ["/tmp"],
            "pids_limit": "128",
            "cpus": "2",
            "memory": "1g",
        }
    )
    assert options.image.startswith("alpine:3.20@sha256:")
    assert options.level == "restricted"
    assert options.docker_bin == ("docker",)
    assert options.network == "none"
    assert options.user == "1000:1000"
    assert options.read_only is True
    assert options.tmpfs == ("/tmp",)
    assert options.pids_limit == 128
    assert options.cpus == "2"
    assert options.memory == "1g"


def test_options_from_empty_dict_are_defaults():
    options = DockerOptions.from_dict(None)
    assert options.image == DEFAULT_IMAGE
    assert options.level == "workspace"
    assert options.docker_bin == ("docker",)


def test_build_docker_argv_is_pure(tmp_path):
    options = DockerOptions(docker_bin=("docker",), level="workspace")
    first = build_docker_argv(
        options, workspace=str(tmp_path), argv=["echo", "hi"], name="prokop-0123456789ab"
    )
    second = build_docker_argv(
        options, workspace=str(tmp_path), argv=["echo", "hi"], name="prokop-0123456789ab"
    )
    assert first == second
    assert first[:2] == ["docker", "run"]
    assert first[-2:] == ["echo", "hi"]


def test_digest_pinned_image_is_allowed(tmp_path):
    image = "python:3.12-slim@sha256:" + "a" * 64
    backend, log = _make(tmp_path, image=image)
    assert backend.run_argv(["echo", "hi"]).ok
    assert image in _calls(log)[0]


def test_image_is_last_argument_before_command(tmp_path):
    backend, log = _make(tmp_path)
    assert backend.run_argv(["echo", "hi"]).ok
    args = _calls(log)[0]
    assert args.index(DEFAULT_IMAGE) == len(args) - 3


def test_command_does_not_run_on_host(tmp_path):
    """Санити: команда уходит в docker CLI, а не исполняется на хосте."""
    backend, log = _make(tmp_path)
    marker = tmp_path / "host_marker"
    assert backend.run_argv(["touch", str(marker)]).ok
    assert not marker.exists()
    assert _calls(log)


# --- путь рабочей копии и имена окружения ----------------------------------


def test_workspace_with_comma_is_infra_error(tmp_path):
    """Запятая ломает `--mount`: ошибка до запуска, а не код 125 от docker."""
    bad = tmp_path / "work,prod"

    with pytest.raises(InfrastructureError) as exc:
        DockerBackend(workspace=str(bad), options=DockerOptions())

    assert "запятую" in str(exc.value)
    assert not bad.exists(), "каталог не должен создаваться до проверки"


def test_workspace_with_quote_is_infra_error(tmp_path):
    bad = tmp_path / 'work"x'

    with pytest.raises(InfrastructureError) as exc:
        DockerBackend(workspace=str(bad), options=DockerOptions())

    assert "кавычку" in str(exc.value)
    assert not bad.exists()


def test_workspace_unc_path_is_infra_error():
    with pytest.raises(InfrastructureError) as exc:
        build_docker_argv(
            DockerOptions(),
            workspace=r"\\server\share",
            argv=["echo", "hi"],
            name="prokop-0123456789ab",
        )

    assert "UNC" in str(exc.value)


def test_env_name_with_equals_does_not_reach_argv(tmp_path):
    """Имя `A=B` не форвардится: иначе значение попало бы прямо в argv."""
    backend, log = _make(tmp_path)

    result = backend.run_argv(["show", "GOOD"], env={"GOOD": "значение", "A=B": "leak"})
    assert result.ok

    args = _calls(log)[0]
    assert _pair(args, "-e") == ["PYTHONUTF8", "GOOD"]
    assert "A=B" not in args
    assert "leak" not in " ".join(args)
    # значение явной переменной дошло до контейнера только через окружение CLI
    assert result.output.strip() == "значение"


def test_invalid_env_name_is_not_forwarded(tmp_path):
    backend, log = _make(tmp_path)

    assert backend.run_argv(["echo", "hi"], env={"1BAD": "x", "GOOD_1": "y"}).ok
    assert _pair(_calls(log)[0], "-e") == ["PYTHONUTF8", "GOOD_1"]
