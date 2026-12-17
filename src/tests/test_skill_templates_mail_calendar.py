"""Тесты шаблонов навыков ``mail`` и ``calendar`` (docs/skills)."""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

import pytest
import yaml

from prokop.skills.discovery import SkillStore, discover_skills
from prokop.skills.model import MAX_DESCRIPTION_LENGTH, parse_skill_file

REPO_ROOT = Path(__file__).resolve().parents[2]
MAIL_DIR = REPO_ROOT / "docs" / "skills" / "mail"
CALENDAR_DIR = REPO_ROOT / "docs" / "skills" / "calendar"
MAIL_FILE = MAIL_DIR / "SKILL.md"
CALENDAR_FILE = CALENDAR_DIR / "SKILL.md"

JSON_BLOCK_RE = re.compile(r"```json\s*\n(.*?)\n```", re.DOTALL)


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _frontmatter(text: str) -> dict:
    assert text.startswith("---")
    parts = text.split("---", 2)
    assert len(parts) == 3
    data = yaml.safe_load(parts[1])
    assert isinstance(data, dict)
    return data


def _json_blocks(text: str) -> list[str]:
    return JSON_BLOCK_RE.findall(text)


@pytest.mark.parametrize(
    "path,name", [(MAIL_FILE, "mail"), (CALENDAR_FILE, "calendar")]
)
def test_skill_files_exist_and_frontmatter_valid(path: Path, name: str):
    assert path.is_file(), f"нет файла {path}"
    text = _text(path)
    data = _frontmatter(text)
    assert data["name"] == name
    assert isinstance(data["description"], str) and data["description"].strip()
    assert len(data["description"]) <= MAX_DESCRIPTION_LENGTH
    prokop = data["metadata"]["prokop"]
    assert prokop["origin"] == "template"

    meta, body = parse_skill_file(text)
    assert meta.name == name
    assert meta.description
    assert meta.metadata["prokop"]["origin"] == "template"
    for heading in ("## Когда вызывать", "## Как вызывать", "## Безопасность"):
        assert heading in body


@pytest.mark.parametrize(
    "path", [MAIL_FILE, CALENDAR_FILE]
)
def test_skill_json_examples_are_valid(path: Path):
    blocks = _json_blocks(_text(path))
    assert len(blocks) >= 2
    for block in blocks:
        parsed = json.loads(block)
        assert isinstance(parsed, (dict, list))


def test_mail_skill_tokens():
    text = _text(MAIL_FILE)
    for token in (
        "mail.enabled",
        "allow_write",
        "MAIL_CREDS",
        "mail.json",
        "prokop mail accounts",
        "prokop mail folders",
        "prokop mail list",
        "prokop mail search",
        "prokop mail read",
        "prokop mail flag",
        "prokop mail send",
        "mail_accounts",
        "mail_folders",
        "mail_list",
        "mail_search",
        "mail_read",
        "mail_attachments",
        "mail_flag",
        "mail_move",
        "mail_send",
        "reply_to_uid",
        "--json",
    ):
        assert token in text, f"нет токена {token!r} в mail/SKILL.md"


def test_calendar_skill_tokens():
    text = _text(CALENDAR_FILE)
    for token in (
        "calendar.enabled",
        "allow_write",
        "YANDEX_CALENDAR_CREDS",
        "yandex_calendar.json",
        "confirm=true",
        "caldav.yandex.ru",
        "prokop calendar list",
        "prokop calendar events",
        "prokop calendar today",
        "prokop calendar week",
        "prokop calendar create",
        "prokop calendar update",
        "prokop calendar delete",
        "--confirm",
        "cal_calendars",
        "cal_events",
        "cal_event_get",
        "cal_today",
        "cal_week",
        "cal_create",
        "cal_update",
        "cal_delete",
        "--json",
    ):
        assert token in text, f"нет токена {token!r} в calendar/SKILL.md"


@pytest.mark.parametrize(
    "directory,name", [(MAIL_DIR, "mail"), (CALENDAR_DIR, "calendar")]
)
def test_skill_copy_in_profile_is_discovered(tmp_path: Path, directory: Path, name: str):
    store_root = tmp_path / "skills"
    shutil.copytree(directory, store_root / name)
    found = discover_skills([SkillStore(store_root, provenance="user")])
    assert name in [skill.name for skill in found]
