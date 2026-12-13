"""Навыки (процедурная память)."""

from prokop.skills.model import Skill, SkillMeta, parse_skill_file, SkillError
from prokop.skills.access import SkillsAccess
from prokop.skills.discovery import discover_skills, SkillStore
from prokop.skills.index import SkillsIndex
from prokop.skills.curator import Curator
from prokop.skills import metrics as skill_metrics

# Регистрация инструментов доступа в реестре ядра (набор `skills`).
from prokop.skills import tools as skill_tools  # noqa: F401

__all__ = [
    "Skill",
    "SkillMeta",
    "parse_skill_file",
    "SkillError",
    "SkillsAccess",
    "discover_skills",
    "SkillStore",
    "SkillsIndex",
    "Curator",
    "skill_metrics",
    "skill_tools",
]
