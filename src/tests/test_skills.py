"""Тесты навыков."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from prokop.skills.model import parse_skill_file, SkillError, validate_related_path
from prokop.skills.access import SkillsAccess, ensure_inside, validate_name
from prokop.skills.discovery import discover_skills, SkillStore
from prokop.skills.index import SkillsIndex
from prokop.skills.curator import Curator
from prokop.skills.model import Skill, SkillMeta

SKILL_TEXT = """---
name: demo-skill
description: Демонстрационный навык для тестов.
platforms: []
metadata:
  prokop:
    tags: [тест]
---
# Демо
Делает что-то полезное.
"""


def test_parse_skill_file_valid():
    meta, body = parse_skill_file(SKILL_TEXT)
    assert meta.name == "demo-skill"
    assert "Делает" in body
    assert meta.index_description().endswith(".")


def test_parse_skill_file_rejects_missing_name():
    with pytest.raises(SkillError):
        parse_skill_file("---\ndescription: без имени\n---\nтекст")


def test_parse_skill_file_name_limit():
    with pytest.raises(SkillError):
        parse_skill_file(f"---\nname: {'x' * 65}\ndescription: ок\n---\n")


def test_related_path_traversal_blocked(tmp_path):
    with pytest.raises(SkillError):
        validate_related_path(tmp_path, "../etc/passwd")
    with pytest.raises(SkillError):
        validate_related_path(tmp_path, "scripts/../../secret")


@pytest.fixture()
def access(tmp_path):
    return SkillsAccess(tmp_path / "skills")


def test_create_list_view_patch_delete(access):
    created = json.loads(access.manage("create", "demo-skill", content=SKILL_TEXT))
    assert created["ok"] is True

    listing = json.loads(access.list_skills())
    assert listing[0]["name"] == "demo-skill"

    text = access.view("demo-skill")
    assert "Демо" in text

    patched = json.loads(access.manage(
        "patch", "demo-skill",
        old_string="что-то полезное", new_string="ещё больше пользы",
    ))
    assert patched["ok"] is True
    assert "ещё больше пользы" in access.view("demo-skill")

    deleted = json.loads(access.manage("delete", "demo-skill"))
    assert deleted["ok"] is True
    assert json.loads(access.list_skills()) == []


def test_patch_requires_unique_match(access):
    access.manage("create", "dup", content="---\nname: dup\ndescription: d\n---\nодна и та же строка, одна и та же строка")
    with pytest.raises(SkillError):
        access.manage("patch", "dup", old_string="одна и та же строка", new_string="другое")
    ok = json.loads(access.manage("patch", "dup", old_string="одна и та же строка",
                                  new_string="другое", replace_all=True))
    assert ok["ok"] is True


def test_write_and_remove_related_file(access):
    access.manage("create", "demo-skill", content=SKILL_TEXT)
    access.manage("write_file", "demo-skill", file_path="scripts/run.sh", file_content="#!/bin/sh")
    text = access.view("demo-skill", file_path="scripts/run.sh")
    assert text.startswith("#!/bin/sh")
    access.manage("remove_file", "demo-skill", file_path="scripts/run.sh")
    with pytest.raises(SkillError):
        access.view("demo-skill", file_path="scripts/run.sh")


def test_discovery_filters_disabled_and_platform(tmp_path):
    access = SkillsAccess(tmp_path / "skills")
    access.manage("create", "demo-skill", content=SKILL_TEXT)
    store = SkillStore(tmp_path / "skills", provenance="user")
    found = discover_skills([store])
    assert {s.name for s in found} == {"demo-skill"}
    found = discover_skills([store], disabled=["demo-skill"])
    assert found == []


def test_index_invalidation(tmp_path):
    index = SkillsIndex(home=tmp_path)
    meta, _ = parse_skill_file(SKILL_TEXT)
    skill = Skill(meta=meta, path=tmp_path)
    first = index.build([skill])
    assert "demo-skill" in first
    index.invalidate()
    generation = index.generation
    index.build([skill])
    assert index.generation == generation


def test_curator_protects_builtin_and_pinned(tmp_path):
    curator = Curator(tmp_path / "skills")
    builtin = Skill(
        meta=SkillMeta(name="builtin-skill", description="d"),
        path=tmp_path / "skills" / "builtin-skill",
        provenance="builtin",
    )
    pinned = Skill(
        meta=SkillMeta(name="pinned-skill", description="d"),
        path=tmp_path / "skills" / "pinned-skill",
        provenance="agent",
        pinned=True,
    )
    assert curator._protected(builtin)
    assert curator._protected(pinned)
    assert curator.delete(pinned) is False


# --- инструменты доступа (набор `skills`) ---------------------------------


def _skill_tools_registry():
    """Свежий реестр с зарегистрированными инструментами навыков."""
    from prokop.skills import tools as skill_tools
    from prokop.tools.registry import get_registry, reset_registry

    reset_registry()
    registry = get_registry()
    skill_tools.register_tools(registry)
    return registry


@pytest.fixture()
def skill_registry():
    from prokop.tools.registry import reset_registry

    registry = _skill_tools_registry()
    yield registry
    reset_registry()


def test_skill_tools_registered_in_skills_toolset(home, skill_registry):
    from prokop.tools.toolsets import resolve_toolset

    for name in ("skills_list", "skill_view", "skill_manage"):
        tool = skill_registry.get(name)
        assert tool is not None, f"инструмент {name} не зарегистрирован"
        assert tool.toolset == "skills"

    names = set(resolve_toolset("skills"))
    assert {"skills_list", "skill_view", "skill_manage"} <= names
    # ядро включает набор навыков
    assert {"skills_list", "skill_view", "skill_manage"} <= set(resolve_toolset("core"))


def test_skill_tools_create_and_view(home, skill_registry):
    from prokop import paths

    created = json.loads(
        skill_registry.get("skill_manage").handler(
            action="create", name="demo-skill", content=SKILL_TEXT
        )
    )
    assert created["ok"] is True
    assert (paths.resolve_home() / "skills" / "demo-skill" / "SKILL.md").exists()

    viewed = json.loads(skill_registry.get("skill_view").handler(name="demo-skill"))
    assert "Демо" in viewed["content"]

    listing = json.loads(skill_registry.get("skills_list").handler())
    assert [item["name"] for item in listing] == ["demo-skill"]


def test_skill_tool_path_traversal_returns_json_error(home, skill_registry):
    skill_registry.get("skill_manage").handler(
        action="create", name="demo-skill", content=SKILL_TEXT
    )

    payload = json.loads(
        skill_registry.get("skill_view").handler(
            name="demo-skill", file_path="../../secret.txt"
        )
    )
    assert "error" in payload
    assert "content" not in payload

    written = json.loads(
        skill_registry.get("skill_manage").handler(
            action="write_file",
            name="demo-skill",
            file_path="../../../escape.txt",
            file_content="нет",
        )
    )
    assert "error" in written


def test_skill_tool_unknown_skill_returns_json_error(home, skill_registry):
    payload = json.loads(skill_registry.get("skill_view").handler(name="нет-такого"))
    assert "error" in payload


def test_skill_tool_manage_unknown_action_returns_json_error(home, skill_registry):
    payload = json.loads(
        skill_registry.get("skill_manage").handler(action="переименовать", name="x")
    )
    assert "error" in payload


# --- путь: обход каталога навыков (B1) ------------------------------------

BAD_NAMES = ["../../escape", "a/b", "a\\b", r"C:\Windows\temp", "/etc/passwd", "..", "*", "a.b"]


@pytest.mark.parametrize("name", BAD_NAMES)
def test_create_rejects_unsafe_name(name, tmp_path):
    access = SkillsAccess(tmp_path / "skills")
    with pytest.raises(SkillError):
        access.manage("create", name, content=SKILL_TEXT)
    assert not (tmp_path / "escape").exists()
    assert not (tmp_path / "etc").exists()


def test_create_rejects_category_traversal(tmp_path):
    access = SkillsAccess(tmp_path / "skills")
    with pytest.raises(SkillError):
        access.manage("create", "ok-name", content=SKILL_TEXT, category="../outside")
    assert not (tmp_path / "outside").exists()


def test_skill_tools_reject_unsafe_names(home, skill_registry, tmp_path):
    """Инструменты отвечают JSON-ошибкой и не создают файлов вне корня навыков."""
    for name in BAD_NAMES:
        payload = json.loads(
            skill_registry.get("skill_manage").handler(
                action="create", name=name, content=SKILL_TEXT
            )
        )
        assert "error" in payload, name

    for candidate in (tmp_path / "escape", Path(home) / "escape", tmp_path / "etc"):
        assert not candidate.exists()


def test_skill_tools_do_not_read_or_delete_skill_outside_root(home, skill_registry):
    """view/edit/delete/write_file по имени с ``..`` не трогают навык вне корня."""
    from prokop import paths

    root = paths.resolve_home() / "skills"
    victim = root.parent / "victim"  # <профиль>/victim — рядом с корнем, но вне его
    victim.mkdir(parents=True)
    (victim / "SKILL.md").write_text(SKILL_TEXT, encoding="utf-8")

    viewed = json.loads(skill_registry.get("skill_view").handler(name="../victim"))
    assert "error" in viewed

    # edit получает валидный SKILL.md: падение возможно только на гарде пути,
    # а не на разборе frontmatter («подмена» без метаданных падала бы иначе).
    for action, extra in (
        ("edit", {"content": SKILL_TEXT}),
        ("delete", {}),
        ("write_file", {"file_path": "scripts/run.sh", "file_content": "rm -rf /"}),
        ("remove_file", {"file_path": "SKILL.md"}),
    ):
        payload = json.loads(
            skill_registry.get("skill_manage").handler(
                action=action, name="../victim", **extra
            )
        )
        assert "error" in payload, action

    assert (victim / "SKILL.md").read_text(encoding="utf-8") == SKILL_TEXT
    assert not (victim / "scripts").exists()

    # Причина отказа — именно гард имени, а не «навык не найден»/frontmatter.
    access = SkillsAccess(root)
    for call in (
        lambda: access.view("../victim"),
        lambda: access.manage("edit", "../victim", content=SKILL_TEXT),
        lambda: access.manage("delete", "../victim"),
        lambda: access.manage("write_file", "../victim", file_path="scripts/x", file_content="x"),
    ):
        with pytest.raises(SkillError, match="Недопустимое имя"):
            call()


# --- второй слой: containment ---------------------------------------------


def test_ensure_inside_rejects_outside_path(tmp_path):
    with pytest.raises(SkillError):
        ensure_inside(tmp_path, tmp_path.parent)


def test_ensure_inside_accepts_nested_path(tmp_path):
    target = tmp_path / "a" / "b"
    assert ensure_inside(tmp_path, target) == target


def test_valid_name_outside_root_is_not_found(tmp_path):
    """Имя проходит `validate_name`, но навык вне корня всё равно не находится."""
    root = tmp_path / "skills"
    access = SkillsAccess(root)
    assert validate_name("valid-name") == "valid-name"

    outside = tmp_path / "outer" / "valid-name"
    outside.mkdir(parents=True)
    (outside / "SKILL.md").write_text(SKILL_TEXT, encoding="utf-8")

    with pytest.raises(SkillError):
        access.view("valid-name")
    with pytest.raises(SkillError):
        ensure_inside(root, outside)


def test_symlink_in_root_does_not_expose_outside_skill(home, skill_registry, tmp_path):
    """Симлинк внутри корня на внешний каталог: view/edit → JSON error, файл цел."""
    from prokop import paths

    root = paths.resolve_home() / "skills"
    root.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "SKILL.md").write_text(SKILL_TEXT, encoding="utf-8")

    link = root / "linked"
    try:
        os.symlink(outside, link, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"симлинки недоступны: {exc}")

    viewed = json.loads(skill_registry.get("skill_view").handler(name="linked"))
    assert "error" in viewed, "view через симлинк не должен отдавать файл снаружи"

    edited = json.loads(
        skill_registry.get("skill_manage").handler(
            action="edit", name="linked", content=SKILL_TEXT
        )
    )
    assert "error" in edited, "edit через симлинк не должен писать файл снаружи"

    assert (outside / "SKILL.md").read_text(encoding="utf-8") == SKILL_TEXT


# --- зарезервированные имена устройств Windows ----------------------------


@pytest.mark.parametrize("name", ["NUL", "con", "PRN", "aux", "COM1", "lpt9"])
def test_device_names_rejected(name, tmp_path):
    access = SkillsAccess(tmp_path / "skills")
    with pytest.raises(SkillError, match="устройства"):
        access.manage("create", name, content=SKILL_TEXT)
    # «NUL» на Windows отвечает на stat как устройство, поэтому проверяем листинг.
    assert name not in {path.name for path in (tmp_path / "skills").iterdir()}


def test_device_name_tool_returns_json_error(home, skill_registry):
    from prokop import paths

    root = paths.resolve_home() / "skills"
    payload = json.loads(
        skill_registry.get("skill_manage").handler(
            action="create", name="NUL", content=SKILL_TEXT
        )
    )
    assert "error" in payload
    assert "NUL" not in {path.name for path in root.iterdir()}


@pytest.mark.parametrize("name", ["COM¹", "LPT²", "ＣＯＮ", "ＣＯＭ１"])
def test_superscript_and_fullwidth_device_names_rejected(name, tmp_path):
    """NFKC-нормализация не даёт обойти denylist устройств Windows."""
    access = SkillsAccess(tmp_path / "skills")
    with pytest.raises(SkillError, match="устройства"):
        access.manage("create", name, content=SKILL_TEXT)


@pytest.mark.parametrize("name", ["console", "null", "COM0", "lpt10", "com10"])
def test_similar_names_are_allowed(name, tmp_path):
    """Ложных отказов нет: похожие, но не зарезервированные имена проходят."""
    access = SkillsAccess(tmp_path / "skills")
    payload = json.loads(access.manage("create", name, content=SKILL_TEXT.replace("demo-skill", "ok")))
    assert payload["ok"] is True
    assert payload["created"] == name


# --- нормализованное имя в ответе -----------------------------------------


def test_manage_response_returns_normalized_name(tmp_path):
    """Ответ инструмента содержит нормализованное имя, а не сырую строку."""
    access = SkillsAccess(tmp_path / "skills")
    payload = json.loads(access.manage("create", "  demo-norm \n", content=SKILL_TEXT))
    assert payload["ok"] is True
    assert payload["created"] == "demo-norm"
    assert (tmp_path / "skills" / "demo-norm" / "SKILL.md").exists()

    deleted = json.loads(access.manage("delete", " demo-norm\t"))
    assert deleted["deleted"] == "demo-norm"


def test_skill_view_returns_normalized_name(home, skill_registry):
    """`skill_view` отдаёт нормализованное имя, как и `skill_manage`."""
    created = json.loads(
        skill_registry.get("skill_manage").handler(
            action="create",
            name="demo-view",
            content=SKILL_TEXT.replace("demo-skill", "demo-view"),
        )
    )
    assert created["ok"] is True

    payload = json.loads(skill_registry.get("skill_view").handler(name="  demo-view \n"))
    assert payload["name"] == "demo-view"
    assert "Демо" in payload["content"]


# --- метрики навыков, provenance и куратор по метрикам (M-3) ---------------

DAY = 24 * 3600


def _skills_root(home) -> Path:
    from prokop import paths

    return paths.resolve_home() / "skills"


def _write_skill(
    root: Path,
    name: str,
    *,
    provenance: str | None = None,
    pinned: bool = False,
    age_days: int = 0,
) -> Path:
    """Создать навык на диске (метаданные -- из ``metadata.prokop``)."""
    path = root / name
    path.mkdir(parents=True, exist_ok=True)
    lines = ["---", f"name: {name}", "description: тестовый навык"]
    if provenance or pinned:
        lines += ["metadata:", "  prokop:"]
        if provenance:
            lines.append(f"    provenance: {provenance}")
        if pinned:
            lines.append("    pinned: true")
    lines += ["---", "# Тело", "Шаг."]
    skill_file = path / "SKILL.md"
    skill_file.write_text("\n".join(lines), encoding="utf-8")
    if age_days:
        stamp = time.time() - age_days * DAY
        os.utime(skill_file, (stamp, stamp))
    return path


def _metrics(root: Path) -> dict:
    from prokop.skills import metrics as metrics_store

    return metrics_store.load(root)


def test_skill_view_increments_use_count(home, skill_registry):
    root = _skills_root(home)
    skill_registry.get("skill_manage").handler(
        action="create", name="demo-skill", content=SKILL_TEXT
    )
    assert _metrics(root)["demo-skill"]["use_count"] == 0

    # Листинг счётчики не трогает.
    skill_registry.get("skills_list").handler()
    assert _metrics(root)["demo-skill"]["use_count"] == 0

    skill_registry.get("skill_view").handler(name="demo-skill")
    entry = _metrics(root)["demo-skill"]
    assert entry["use_count"] == 1
    assert entry["last_used"] > 0

    skill_registry.get("skill_view").handler(name="demo-skill")
    assert _metrics(root)["demo-skill"]["use_count"] == 2


def test_patch_increments_patch_count(home, skill_registry):
    root = _skills_root(home)
    skill_registry.get("skill_manage").handler(
        action="create", name="demo-skill", content=SKILL_TEXT
    )
    for _ in range(2):
        skill_registry.get("skill_manage").handler(
            action="patch",
            name="demo-skill",
            old_string="что-то полезное",
            new_string="что-то полезное",
        )
    assert _metrics(root)["demo-skill"]["patch_count"] == 2


def test_curator_fresh_last_used_is_not_stale(tmp_path):
    from prokop.skills import metrics as metrics_store

    root = tmp_path / "skills"
    path = _write_skill(root, "agent-skill", provenance="agent", age_days=60)
    metrics_store.record(root, "agent-skill", last_used=time.time())
    skill = Skill(
        meta=SkillMeta(name="agent-skill", description="d"),
        path=path,
        provenance="agent",
    )
    assert Curator(root).is_stale(skill) is False


def test_curator_legacy_without_metrics_not_archived(tmp_path):
    """Legacy-навык без записи в метриках не архивируется (0 архивов)."""
    root = tmp_path / "skills"
    path = _write_skill(root, "legacy-agent", provenance="agent", age_days=90)
    skill = Skill(
        meta=SkillMeta(name="legacy-agent", description="d"),
        path=path,
        provenance="agent",
    )
    curator = Curator(root)
    assert curator.is_stale(skill) is False
    assert curator.run([skill]) == []
    assert path.exists()


def test_curator_pinned_builtin_hub_not_archived(tmp_path):
    from prokop.skills import metrics as metrics_store

    root = tmp_path / "skills"
    pinned = _write_skill(root, "pinned-agent", provenance="agent", pinned=True, age_days=90)
    builtin = _write_skill(root, "builtin-skill", provenance="builtin", age_days=90)
    hub = _write_skill(root, "hub-skill", provenance="hub", age_days=90)
    control = _write_skill(root, "stale-agent", provenance="agent", age_days=90)
    for name in ("pinned-agent", "builtin-skill", "hub-skill", "stale-agent"):
        metrics_store.seed(root, name)  # запись есть, использования не было → mtime

    curator = Curator(root)
    skills = [
        Skill(meta=SkillMeta(name=name, description="d"), path=root / name, provenance=prov)
        for name, prov in (
            ("pinned-agent", "agent"),
            ("builtin-skill", "builtin"),
            ("hub-skill", "hub"),
            ("stale-agent", "agent"),
        )
    ]
    # pinned читается из метаданных при обнаружении, но куратор смотрит на поле.
    skills[0].pinned = True
    archived = curator.run(skills)
    assert archived == ["stale-agent"]
    assert pinned.exists() and builtin.exists() and hub.exists()
    assert not control.exists()


def test_curate_dry_run_does_not_touch_disk(home, tmp_path):
    """`skills curate` без `--apply` ничего не переносит; с `--apply` — архивирует."""
    import io

    from prokop.cli import commands
    from prokop.skills import metrics as metrics_store

    root = _skills_root(home)
    _write_skill(root, "stale-agent", provenance="agent", age_days=90)
    metrics_store.seed(root, "stale-agent")

    ctx = commands.Context(
        home=_skills_root(home).parent,
        profile="test",
        env={},
        stdin=io.StringIO(""),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
    )
    dry = commands.skills_curate(ctx, apply=False)
    assert dry.data["count"] == 1
    assert dry.data["archived"] == []
    assert not (root / ".archive").exists()
    assert (root / "stale-agent").exists()

    applied = commands.skills_curate(ctx, apply=True)
    assert applied.data["archived"] == ["stale-agent"]
    assert (root / ".archive" / "stale-agent" / "SKILL.md").exists()
    assert not (root / "stale-agent").exists()


def test_discovery_reads_provenance_pinned_and_metrics(tmp_path):
    from prokop.skills import metrics as metrics_store

    root = tmp_path / "skills"
    _write_skill(root, "agent-skill", provenance="agent", pinned=True)
    metrics_store.record(root, "agent-skill", use=2)

    found = discover_skills([SkillStore(root, provenance="user")])
    skill = found[0]
    assert skill.provenance == "agent"
    assert skill.pinned is True
    assert skill.use_count == 2
    assert skill.last_used > 0


# --- origin агента при create/edit, скрытый архив --------------------------


def test_create_marks_agent_origin(home, skill_registry):
    """`skill_manage create` помечает навык как агентский — иначе куратор слеп."""
    root = _skills_root(home)
    skill_registry.get("skill_manage").handler(
        action="create", name="demo-skill", content=SKILL_TEXT
    )
    text = (root / "demo-skill" / "SKILL.md").read_text(encoding="utf-8")
    assert "origin: agent" in text
    # Прочие поля frontmatter (tags) сохранены.
    assert "tags:" in text

    found = discover_skills([SkillStore(root, provenance="user")])
    assert found[0].provenance == "agent"


def test_create_origin_survives_edit(home, skill_registry):
    """`edit` без metadata.prokop не теряет origin: навык остаётся агентским."""
    root = _skills_root(home)
    skill_registry.get("skill_manage").handler(
        action="create", name="demo-skill", content=SKILL_TEXT
    )
    stripped = "---\nname: demo-skill\ndescription: без метаданных\n---\n# Текст\n"
    skill_registry.get("skill_manage").handler(
        action="edit", name="demo-skill", content=stripped
    )
    text = (root / "demo-skill" / "SKILL.md").read_text(encoding="utf-8")
    assert "origin: agent" in text
    found = discover_skills([SkillStore(root, provenance="user")])
    assert found[0].provenance == "agent"


def test_archive_directory_is_not_discovered(tmp_path):
    """Архив куратора скрыт: не попадает в обнаружение, список и индекс."""
    root = tmp_path / "skills"
    _write_skill(root, "live-skill")
    archived = root / ".archive" / "old-skill"
    archived.mkdir(parents=True)
    (archived / "SKILL.md").write_text(
        "---\nname: old-skill\ndescription: архивный\n---\n", encoding="utf-8"
    )

    names = {skill.name for skill in discover_skills([SkillStore(root)])}
    assert names == {"live-skill"}

    from prokop.skills.access import SkillsAccess

    with pytest.raises(SkillError):
        SkillsAccess(root).view("old-skill")


def test_archive_never_deletes_existing_target(tmp_path):
    """Существующий архив не затирается: перенос идёт с суффиксом."""
    from prokop.skills import metrics as metrics_store

    root = tmp_path / "skills"
    path = _write_skill(root, "stale-agent", provenance="agent", age_days=90)
    metrics_store.seed(root, "stale-agent")

    previous = root / ".archive" / "stale-agent"
    previous.mkdir(parents=True)
    (previous / "SKILL.md").write_text("СТАРЫЙ АРХИВ", encoding="utf-8")

    skill = Skill(
        meta=SkillMeta(name="stale-agent", description="d"),
        path=path,
        provenance="agent",
    )
    archived = Curator(root).run([skill])

    assert archived == ["stale-agent"]
    assert (previous / "SKILL.md").read_text(encoding="utf-8") == "СТАРЫЙ АРХИВ"
    copies = [p for p in (root / ".archive").glob("stale-agent.*")]
    assert len(copies) == 1
    assert (copies[0] / "SKILL.md").exists()




