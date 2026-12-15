"""Тест шаблона навыка ``max-community``.

Проверяется: ``SKILL.md`` разбирается как валидный навык (имя, описание,
версия, автор, лицензия, метаданные шаблона), копия каталога навыка во
временный профиль видна в ``skills list --json`` и через обнаружение навыков,
в тексте нет названий других агентских систем. Сеть не используется.
"""

from __future__ import annotations

import io
import json
import shutil
from pathlib import Path

from prokop.cli.commands import Context
from prokop.cli.main import EXIT_OK, main
from prokop.config import Config
from prokop.skills.discovery import SkillStore, discover_skills
from prokop.skills.model import MAX_DESCRIPTION_LENGTH, parse_skill_file

REPO_ROOT = Path(__file__).resolve().parents[2]
SKILL_DIR = REPO_ROOT / "docs" / "skills" / "max-community"
SKILL_FILE = SKILL_DIR / "SKILL.md"

#: Названия других агентских систем, которых в шаблоне быть не должно.
FORBIDDEN_NAMES = ("Hermes", "OpenCode", "OpenClaw")


def _skill_text() -> str:
    return SKILL_FILE.read_text(encoding="utf-8")


def test_skill_frontmatter_parses():
    meta, body = parse_skill_file(_skill_text())

    assert meta.name == "max-community"
    assert meta.description
    assert len(meta.description) <= MAX_DESCRIPTION_LENGTH
    assert meta.version == "1.0.0"
    assert meta.author == "prokop"
    assert meta.license == "MIT"

    prokop = meta.metadata["prokop"]
    assert prokop["origin"] == "template"
    assert prokop["category"] == "messaging"
    assert prokop["tags"]
    assert "documents" in prokop["related_skills"]

    for heading in (
        "## Назначение",
        "## Когда применять",
        "## Адресация",
        "## Команды",
        "## Доступ и пример YAML",
        "## Каналы",
        "## Лимит текста и разбивка",
        "## Вложения",
        "## Чего не делать",
        "## Диагностика",
        "## Инструменты PROKOP",
    ):
        assert heading in body


def test_skill_mentions_key_contract_points():
    text = _skill_text()
    for token in (
        "allowed_chats",
        "require_mention",
        "allow_all",
        "token_env",
        "/start",
        "/help",
        "/id",
        "/new",
        "/reset",
        "/stop",
        "4000",
        "send_file",
        "toolset",
        "chat_id",
    ):
        assert token in text


def test_skill_has_no_foreign_agent_names():
    text = _skill_text().lower()
    for name in FORBIDDEN_NAMES:
        assert name.lower() not in text


def test_skill_copy_in_profile_is_discovered(tmp_path):
    store_root = tmp_path / "skills"
    shutil.copytree(SKILL_DIR, store_root / "max-community")

    found = discover_skills([SkillStore(store_root, provenance="user")])
    assert [skill.name for skill in found] == ["max-community"]


def test_skill_copy_in_profile_listed_by_cli(tmp_path):
    home = tmp_path / "home"
    shutil.copytree(SKILL_DIR, home / "skills" / "max-community")
    stdout = io.StringIO()
    ctx = Context(
        home=home,
        profile="test",
        env={},
        stdin=io.StringIO(),
        stdout=stdout,
        stderr=io.StringIO(),
        config_loader=lambda _home: Config(),
    )

    assert main(["--json", "skills", "list"], context=ctx) == EXIT_OK
    payload = json.loads(stdout.getvalue())
    names = [row["name"] for row in payload["skills"]]
    assert "max-community" in names
    assert payload["count"] >= 1
