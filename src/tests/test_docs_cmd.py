"""Тесты CLI документов: ``prokop docs build|templates``.

Проверяются: ``docs templates --json`` (3 шаблона), ``docs --help``,
сборка html/pdf/docx из файла в ``tmp_path``, ``--json`` контракт, заголовок
по умолчанию — stem файла, коды возврата 0/1 и понятные ошибки (неизвестный
шаблон/формат, нет файла, несовпадение расширения, пустой Markdown, битая
таблица, политика путей, шрифт из профиля). Сеть не используется.
"""

from __future__ import annotations

import io
import json
from dataclasses import dataclass
from pathlib import Path

import pytest

from prokop.cli.commands import Context
from prokop.cli.main import main
from prokop.config import Config
from prokop.documents import build as build_mod
from prokop.security.policy import Decision, PolicyDecision, reset_policy

MD_10 = "\n\n".join(
    f"## Раздел {index}\n\nТекст раздела {index} с кириллицей." for index in range(1, 11)
)


@dataclass
class CliRun:
    code: int
    stdout: str
    stderr: str


def make_ctx(tmp_path: Path) -> Context:
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    return Context(
        home=home,
        profile="test",
        env={},
        stdin=io.StringIO(),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        config_loader=lambda _home: Config(),
    )


def run_cli(ctx: Context, args: list[str]) -> CliRun:
    code = main(args, context=ctx)
    return CliRun(code, ctx.stdout.getvalue(), ctx.stderr.getvalue())


@pytest.fixture(autouse=True)
def _reset_security_policy():
    reset_policy()
    yield
    reset_policy()


def _write_md(tmp_path: Path, name: str = "input.md", text: str = MD_10) -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def test_docs_templates_json_and_text(tmp_path):
    ctx = make_ctx(tmp_path)
    res = run_cli(ctx, ["docs", "templates", "--json"])
    assert res.code == 0
    payload = json.loads(res.stdout)
    assert payload["count"] == 3
    assert [item["name"] for item in payload["templates"]] == [
        "report",
        "spec",
        "guide",
    ]
    assert [item["title"] for item in payload["templates"]] == [
        "Отчёт",
        "ТЗ",
        "Инструкция",
    ]

    ctx2 = make_ctx(tmp_path)
    res = run_cli(ctx2, ["docs", "templates"])
    assert res.code == 0
    for name in ("report", "spec", "guide"):
        assert name in res.stdout
    assert "Отчёт" in res.stdout


def test_docs_help_and_missing_subcommand(tmp_path, capsys):
    res = run_cli(make_ctx(tmp_path), ["docs", "--help"])
    assert res.code == 0
    help_text = capsys.readouterr().out
    assert "build" in help_text and "templates" in help_text
    assert "usage: prokop docs" in help_text

    res = run_cli(make_ctx(tmp_path), ["docs"])
    assert res.code == 1
    assert "укажите подкоманду" in res.stderr

    res = run_cli(make_ctx(tmp_path), ["docs", "bogus"])
    assert res.code == 1


@pytest.mark.parametrize(
    "fmt,magic",
    [
        ("html", b"<!DOCTYPE html>"),
        ("pdf", b"%PDF-"),
        ("docx", b"PK"),
    ],
)
def test_docs_build_all_formats(tmp_path, fmt, magic):
    src = _write_md(tmp_path)
    out = tmp_path / f"report.{fmt}"
    res = run_cli(
        make_ctx(tmp_path),
        [
            "docs",
            "build",
            "--input",
            str(src),
            "--out",
            str(out),
            "--format",
            fmt,
            "--template",
            "report",
            "--title",
            "Итоговый отчёт",
            "--author",
            "Автор",
            "--date",
            "2026-12-15",
            "--version",
            "1.0",
            "--lang",
            "ru",
            "--json",
        ],
    )
    assert res.code == 0, res.stderr
    payload = json.loads(res.stdout)
    assert payload["ok"] is True
    assert payload["path"] == str(out.resolve())
    assert payload["format"] == fmt
    assert payload["template"] == "report"
    assert payload["sections"] == 10
    assert payload["bytes"] == out.stat().st_size
    if fmt == "pdf":
        assert isinstance(payload["pages"], int) and payload["pages"] >= 1
    else:
        assert payload["pages"] is None
    data = out.read_bytes()
    assert data.startswith(magic)
    if fmt == "html":
        text = data.decode("utf-8")
        assert "Итоговый отчёт" in text
        assert "Автор" in text
        assert "2026-12-15" in text
        assert "1.0" in text
        assert "1. Раздел 1" in text


def test_docs_build_default_title_is_input_stem(tmp_path):
    src = _write_md(tmp_path, "my-report.md", "# Раздел\n\nТекст.")
    out = tmp_path / "stem.html"
    res = run_cli(
        make_ctx(tmp_path),
        [
            "docs",
            "build",
            "--input",
            str(src),
            "--out",
            str(out),
            "--format",
            "html",
            "--json",
        ],
    )
    assert res.code == 0, res.stderr
    html = out.read_text(encoding="utf-8")
    assert '<h1 class="doc-title">my-report</h1>' in html
    assert '<title>my-report</title>' in html


def test_docs_build_text_output_and_templates(tmp_path):
    src = _write_md(tmp_path, "t.md", "# Раздел\n\nТекст.")
    out = tmp_path / "spec.pdf"
    res = run_cli(
        make_ctx(tmp_path),
        [
            "docs",
            "build",
            "--input",
            str(src),
            "--out",
            str(out),
            "--format",
            "pdf",
            "--template",
            "spec",
            "--title",
            "ТЗ",
        ],
    )
    assert res.code == 0, res.stderr
    assert "Документ создан" in res.stdout
    assert str(out.resolve()) in res.stdout
    assert out.read_bytes().startswith(b"%PDF-")


def test_docs_build_english_labels(tmp_path):
    src = _write_md(tmp_path, "en.md", "# Section\n\nBody.")
    out = tmp_path / "en.html"
    res = run_cli(
        make_ctx(tmp_path),
        [
            "docs",
            "build",
            "--input",
            str(src),
            "--out",
            str(out),
            "--format",
            "html",
            "--template",
            "guide",
            "--title",
            "Guide",
            "--lang",
            "en",
        ],
    )
    assert res.code == 0, res.stderr
    html = out.read_text(encoding="utf-8")
    assert "Contents" in html
    assert "Guide" in html
    assert "Оглавление" not in html


@pytest.mark.parametrize(
    "args_suffix,needle",
    [
        (["--format", "html", "--template", "nope"], "invalid choice"),
        (["--format", "txt"], "invalid choice"),
        (["--format", "html", "--lang", "de"], "invalid choice"),
        (["--format", "html", "--out", "{tmp}/x.txt"], "расширение"),
    ],
)
def test_docs_build_usage_errors(tmp_path, args_suffix, needle):
    src = _write_md(tmp_path)
    out = tmp_path / "x.html"
    args = ["docs", "build", "--input", str(src)]
    if "--out" not in args_suffix:
        args += ["--out", str(out)]
    args += [part.replace("{tmp}", str(tmp_path)) for part in args_suffix]
    res = run_cli(make_ctx(tmp_path), args)
    assert res.code == 1
    assert "ошибка" in res.stderr
    if needle:
        assert needle in res.stderr
    assert not out.exists()
    assert not (tmp_path / "x.txt").exists()


def test_docs_build_missing_required_out_is_usage_error(tmp_path):
    src = _write_md(tmp_path)
    res = run_cli(
        make_ctx(tmp_path),
        ["docs", "build", "--input", str(src), "--format", "html"],
    )
    assert res.code == 1
    assert "ошибка" in res.stderr
    assert "--out" in res.stderr


def test_docs_build_missing_input_and_empty_and_broken_markdown(tmp_path):
    out = tmp_path / "out.html"
    res = run_cli(
        make_ctx(tmp_path),
        [
            "docs",
            "build",
            "--input",
            str(tmp_path / "missing.md"),
            "--out",
            str(out),
            "--format",
            "html",
        ],
    )
    assert res.code == 1
    assert "не найден" in res.stderr
    assert not out.exists()

    empty = _write_md(tmp_path, "empty.md", "   \n")
    res = run_cli(
        make_ctx(tmp_path),
        [
            "docs",
            "build",
            "--input",
            str(empty),
            "--out",
            str(out),
            "--format",
            "html",
        ],
    )
    assert res.code == 1
    assert "пустой документ" in res.stderr
    assert not out.exists()

    broken = _write_md(tmp_path, "broken.md", "| A | B |\n|---|---|\n| 1 | 2 | 3 |\n")
    res = run_cli(
        make_ctx(tmp_path),
        [
            "docs",
            "build",
            "--input",
            str(broken),
            "--out",
            str(out),
            "--format",
            "html",
        ],
    )
    assert res.code == 1
    assert "таблица" in res.stderr
    assert not out.exists()


def test_docs_build_directory_input_and_output_errors(tmp_path):
    src_dir = tmp_path / "dir.md"
    src_dir.mkdir()
    out = tmp_path / "x.html"
    res = run_cli(
        make_ctx(tmp_path),
        [
            "docs",
            "build",
            "--input",
            str(src_dir),
            "--out",
            str(out),
            "--format",
            "html",
        ],
    )
    assert res.code == 1
    assert "каталог" in res.stderr

    src = _write_md(tmp_path)
    out_dir = tmp_path / "outdir.html"
    out_dir.mkdir()
    res = run_cli(
        make_ctx(tmp_path),
        [
            "docs",
            "build",
            "--input",
            str(src),
            "--out",
            str(out_dir),
            "--format",
            "html",
        ],
    )
    assert res.code == 1
    assert "каталог" in res.stderr


def test_docs_build_policy_deny_returns_code_1(tmp_path, monkeypatch):
    class DenyPolicy:
        def check_path(self, path, *, mode="write"):
            return PolicyDecision(
                Decision.DENY, "path", str(path), "запрещено политикой профиля (write)"
            )

    monkeypatch.setattr(build_mod, "get_policy", lambda: DenyPolicy())
    src = _write_md(tmp_path)
    out = tmp_path / "denied.html"
    res = run_cli(
        make_ctx(tmp_path),
        [
            "docs",
            "build",
            "--input",
            str(src),
            "--out",
            str(out),
            "--format",
            "html",
        ],
    )
    assert res.code == 1
    assert "политикой" in res.stderr
    assert not out.exists()


def test_docs_build_uses_documents_font_path_from_ctx_home(tmp_path):
    src = _write_md(tmp_path, "f.md", "# R\n\nx")
    ctx = make_ctx(tmp_path)
    (ctx.home / "config.yaml").write_text(
        "documents:\n  font_path: C:/definitely/missing/font.ttf\n",
        encoding="utf-8",
    )
    out = tmp_path / "f.pdf"
    res = run_cli(
        ctx,
        [
            "docs",
            "build",
            "--input",
            str(src),
            "--out",
            str(out),
            "--format",
            "pdf",
        ],
    )
    assert res.code == 1
    assert "не найден TTF-шрифт" in res.stderr
    assert not out.exists()


def test_docs_build_relative_out_path_uses_cwd(tmp_path, monkeypatch):
    src = _write_md(tmp_path, "rel.md", "# R\n\nx")
    workdir = tmp_path / "cwd"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    res = run_cli(
        make_ctx(tmp_path),
        [
            "docs",
            "build",
            "--input",
            str(src),
            "--out",
            "relative.html",
            "--format",
            "html",
            "--json",
        ],
    )
    assert res.code == 0, res.stderr
    payload = json.loads(res.stdout)
    target = (workdir / "relative.html").resolve()
    assert payload["path"] == str(target)
    assert target.is_file()
