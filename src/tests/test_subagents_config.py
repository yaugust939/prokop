"""Тесты конфигурации, профилей ролей и моделей данных субагентов (W10-1).

Проверяют: дефолты «всё выключено», границы глубины 1..5 с двойной проверкой,
нормализацию режима памяти и бюджетов, толерантный разбор секции ``subagents``,
круг ``from_dict``/``to_dict`` (в том числе через YAML-файл профиля), профили
ролей со срезом бюджета, ``ChildSpec`` и разделяемый ``TreeBudget``.
"""

from __future__ import annotations

import threading
from dataclasses import FrozenInstanceError

import pytest

from prokop.config import Config, load_config, save_config
from prokop.subagents.config import (
    CHILD_MEMORY_INHERIT,
    CHILD_MEMORY_OFF,
    MAX_MAX_DEPTH,
    MIN_MAX_DEPTH,
    ROLE_PROFILES,
    ChildBudget,
    SubagentsConfig,
    clamp_max_depth,
    normalize_child_memory,
    role_profile,
)
from prokop.subagents.model import ChildSpec, TreeBudget
from prokop.subagents.roles import DepthError, Role, validate_depth


# --- 1. дефолты: всё выключено, модель наследуется --------------------------


def test_defaults_keep_current_behaviour():
    config = SubagentsConfig()
    assert config.enabled is False
    assert config.max_depth == 1
    assert config.orchestration_enabled is False
    assert config.max_children == 4
    assert config.child_model is None  # inherit
    assert config.child_memory == CHILD_MEMORY_OFF
    assert config.child_iteration_budget is None
    assert config.child_wall_seconds is None
    assert config.child_cost_budget is None
    assert config.tree_iteration_budget is None
    assert config.tree_wall_seconds is None
    assert config.tree_cost_budget is None
    assert config.tree_max_children is None
    assert config.delivery_max_turns == 3
    assert config.verify == "off"
    assert config.verify_model is None


# --- 2. глубина: границы 1..5 и двойная проверка ----------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        (0, 1),
        (-4, 1),
        (1, 1),
        (3, 3),
        (5, 5),
        (6, 5),
        (99, 5),
        ("4", 4),
        ("x", 1),
        (None, 1),
        (3.9, 3),
    ],
)
def test_clamp_max_depth(raw, expected):
    assert clamp_max_depth(raw) == expected


def test_depth_bounds_constants():
    assert (MIN_MAX_DEPTH, MAX_MAX_DEPTH) == (1, 5)


def test_config_clamps_depth_to_bounds():
    assert SubagentsConfig(max_depth=9).max_depth == MAX_MAX_DEPTH
    assert SubagentsConfig(max_depth=-2).max_depth == MIN_MAX_DEPTH
    assert SubagentsConfig(max_depth=3).max_depth == 3


def test_depth_is_checked_twice():
    """Первая проверка — конфигурация, вторая — жёсткий отказ перед порождением."""
    config = SubagentsConfig(max_depth=99)
    assert config.max_depth == MAX_MAX_DEPTH  # приведено при разборе
    validate_depth(MAX_MAX_DEPTH, config.max_depth)  # на границе — можно
    with pytest.raises(DepthError):  # глубже — отказ
        validate_depth(MAX_MAX_DEPTH + 1, config.max_depth)


# --- 3. нормализация значений ------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("inherit", CHILD_MEMORY_INHERIT),
        (" INHERIT ", CHILD_MEMORY_INHERIT),
        ("off", CHILD_MEMORY_OFF),
        ("bogus", CHILD_MEMORY_OFF),
        (None, CHILD_MEMORY_OFF),
        (5, CHILD_MEMORY_OFF),
    ],
)
def test_child_memory_normalized(raw, expected):
    assert normalize_child_memory(raw) == expected


def test_config_normalizes_child_memory_and_floors():
    config = SubagentsConfig(
        child_memory="INHERIT", max_children=0, delivery_max_turns=0
    )
    assert config.child_memory == CHILD_MEMORY_INHERIT
    assert config.max_children == 1
    assert config.delivery_max_turns == 1
    assert SubagentsConfig(tree_max_children=0).tree_max_children is None


def test_budgets_ignore_non_positive_values():
    config = SubagentsConfig(
        child_iteration_budget=0,
        child_wall_seconds=-1,
        child_cost_budget="abc",
        tree_iteration_budget=0,
        tree_wall_seconds="5.5",
        tree_cost_budget=-2.0,
    )
    assert config.child_iteration_budget is None
    assert config.child_wall_seconds is None
    assert config.child_cost_budget is None
    assert config.tree_iteration_budget is None
    assert config.tree_wall_seconds == 5.5
    assert config.tree_cost_budget is None


# --- 3a. верификация сводки --------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("reviewer", "reviewer"),
        ("REVIEWER", "reviewer"),
        (" Self ", "self"),
        ("off", "off"),
        ("OFF", "off"),
        ("bogus", "off"),
        ("", "off"),
        (None, "off"),
        (5, "off"),
        (True, "off"),
    ],
)
def test_verify_mode_normalized(raw, expected):
    assert SubagentsConfig(verify=raw).verify == expected


def test_verify_mode_from_dict_and_garbage():
    assert SubagentsConfig.from_dict({"verify": "REVIEWER"}).verify == "reviewer"
    assert SubagentsConfig.from_dict({"verify": "мусор"}).verify == "off"
    assert SubagentsConfig.from_dict({}).verify == "off"


def test_verify_model_empty_is_none():
    assert SubagentsConfig(verify_model="").verify_model is None
    assert SubagentsConfig(verify_model="prov/reviewer").verify_model == "prov/reviewer"
    assert SubagentsConfig(verify_model=42).verify_model == "42"


# --- 4. разбор секции --------------------------------------------------------


def test_from_dict_parses_full_section():
    config = SubagentsConfig.from_dict(
        {
            "enabled": "true",
            "max_depth": "4",
            "orchestration_enabled": 1,
            "max_children": 2,
            "child_model": "deepseek/deepseek-chat",
            "child_memory": "inherit",
            "child_iteration_budget": "8",
            "child_wall_seconds": "30.5",
            "child_cost_budget": 1.5,
            "tree_iteration_budget": 100,
            "tree_wall_seconds": 600,
            "tree_cost_budget": 10,
            "tree_max_children": 12,
            "delivery_max_turns": 2,
            "verify": "Reviewer",
            "verify_model": "prov/checker",
            "unknown_key": "ignored",
        }
    )
    assert config.enabled is True
    assert config.max_depth == 4
    assert config.orchestration_enabled is True
    assert config.max_children == 2
    assert config.child_model == "deepseek/deepseek-chat"
    assert config.child_memory == CHILD_MEMORY_INHERIT
    assert config.child_iteration_budget == 8
    assert config.child_wall_seconds == 30.5
    assert config.child_cost_budget == 1.5
    assert config.tree_iteration_budget == 100
    assert config.tree_wall_seconds == 600.0
    assert config.tree_cost_budget == 10.0
    assert config.tree_max_children == 12
    assert config.delivery_max_turns == 2
    assert config.verify == "reviewer"
    assert config.verify_model == "prov/checker"


@pytest.mark.parametrize("raw", [None, [], "nope", 42])
def test_from_dict_malformed_returns_defaults(raw):
    assert SubagentsConfig.from_dict(raw) == SubagentsConfig()


def test_enabled_accepts_strings():
    assert SubagentsConfig.from_dict({"enabled": "false"}).enabled is False
    assert SubagentsConfig.from_dict({"enabled": "0"}).enabled is False
    assert SubagentsConfig.from_dict({"enabled": "нет"}).enabled is False
    assert SubagentsConfig.from_dict({"enabled": "on"}).enabled is True
    assert SubagentsConfig.from_dict({"enabled": "да"}).enabled is True


# --- 5. секция в Config ------------------------------------------------------


def test_config_has_subagents_section_by_default():
    config = Config()
    assert isinstance(config.subagents, SubagentsConfig)
    data = config.to_dict()
    assert "subagents" in data
    assert data["subagents"]["enabled"] is False
    assert data["subagents"]["max_depth"] == 1
    assert data["subagents"]["verify"] == "off"
    assert data["subagents"]["verify_model"] is None


def test_verify_keys_always_present_in_to_dict():
    for config in (SubagentsConfig(), SubagentsConfig(verify="reviewer")):
        data = config.to_dict()
        assert "verify" in data
        assert "verify_model" in data


def test_config_parses_subagents_from_dict():
    config = Config.from_dict(
        {"subagents": {"max_depth": 2, "child_iteration_budget": 8}}
    )
    assert config.subagents.max_depth == 2
    assert config.subagents.child_iteration_budget == 8


def test_config_legacy_without_subagents_keeps_defaults():
    config = Config.from_dict({"model": {"provider": "deepseek", "model": "x"}})
    assert config.model.provider == "deepseek"
    assert config.subagents == SubagentsConfig()
    assert Config.from_dict({}).subagents.enabled is False
    assert Config.from_dict(None).subagents.max_depth == 1


def test_config_subagents_roundtrip():
    config = Config()
    config.subagents = SubagentsConfig(
        enabled=True,
        max_depth=3,
        child_memory=CHILD_MEMORY_INHERIT,
        child_model="prov/model",
        child_iteration_budget=5,
        tree_max_children=9,
        delivery_max_turns=2,
    )
    again = Config.from_dict(config.to_dict())
    assert again.subagents == config.subagents


def test_config_subagents_roundtrip_through_yaml(home):
    config = Config()
    config.subagents = SubagentsConfig(
        enabled=True, max_depth=4, child_model="prov/model", tree_wall_seconds=120.0
    )
    save_config(config, home)
    loaded = load_config(home)
    assert loaded.subagents.enabled is True
    assert loaded.subagents.max_depth == 4
    assert loaded.subagents.child_model == "prov/model"
    assert loaded.subagents.tree_wall_seconds == 120.0
    assert loaded.subagents.verify == "off"


def test_config_verify_roundtrip():
    config = Config()
    config.subagents = SubagentsConfig(
        enabled=True, verify="Reviewer", verify_model="prov/checker"
    )
    again = Config.from_dict(config.to_dict())
    assert again.subagents.verify == "reviewer"
    assert again.subagents.verify_model == "prov/checker"
    assert again.subagents == config.subagents


# --- 6. профили ролей --------------------------------------------------------


def test_role_profiles_cover_both_roles():
    assert set(ROLE_PROFILES) == {Role.LEAF.value, Role.ORCHESTRATOR.value}
    leaf = ROLE_PROFILES[Role.LEAF.value]
    orchestrator = ROLE_PROFILES[Role.ORCHESTRATOR.value]
    assert leaf.delegation is False
    assert leaf.children is False
    assert orchestrator.delegation is True
    assert orchestrator.children is True


def test_unknown_role_falls_back_to_leaf():
    leaf = ROLE_PROFILES[Role.LEAF.value]
    assert role_profile("bogus") is leaf
    assert role_profile(None) is leaf
    assert role_profile(Role.ORCHESTRATOR) is ROLE_PROFILES[Role.ORCHESTRATOR.value]
    assert role_profile(Role.LEAF.value) is leaf


def test_role_profile_returns_child_budget_slice():
    config = SubagentsConfig(
        child_iteration_budget=6, child_wall_seconds=12.0, child_cost_budget=0.5
    )
    expected = ChildBudget(iterations=6, wall_seconds=12.0, cost=0.5)
    assert config.child_budget() == expected
    for profile in ROLE_PROFILES.values():
        assert profile.budget(config) == expected
    assert ROLE_PROFILES[Role.LEAF.value].budget(SubagentsConfig()) == ChildBudget()


# --- 7. ChildSpec ------------------------------------------------------------


def test_child_spec_defaults():
    spec = ChildSpec(goal="найди ошибку")
    assert spec.role == Role.LEAF.value
    assert spec.depth == 1
    assert spec.context == ""
    assert spec.model is None
    assert spec.tree is None
    assert isinstance(spec.config, SubagentsConfig)
    assert spec.profile is ROLE_PROFILES[Role.LEAF.value]


def test_child_spec_clamps_depth():
    assert ChildSpec(goal="g", depth=0).depth == 1
    assert ChildSpec(goal="g", depth=42).depth == MAX_MAX_DEPTH
    assert ChildSpec(goal="g", depth="3").depth == 3


def test_child_spec_effective_model():
    inherited = ChildSpec(goal="g", config=SubagentsConfig(child_model="prov/m"))
    assert inherited.effective_model() == "prov/m"
    explicit = ChildSpec(
        goal="g", config=SubagentsConfig(child_model="prov/m"), model="other/x"
    )
    assert explicit.effective_model() == "other/x"
    assert ChildSpec(goal="g").effective_model() is None


def test_child_spec_is_immutable_and_can_be_nested():
    spec = ChildSpec(goal="g", role=Role.ORCHESTRATOR.value, depth=1)
    with pytest.raises(FrozenInstanceError):
        spec.goal = "другое"  # type: ignore[misc]
    nested = spec.with_depth(2)
    assert nested.depth == 2
    assert nested.role == Role.ORCHESTRATOR.value
    assert spec.depth == 1


# --- 8. TreeBudget -----------------------------------------------------------


def test_tree_budget_from_config():
    config = SubagentsConfig(
        tree_iteration_budget=10,
        tree_wall_seconds=60.0,
        tree_cost_budget=2.0,
        tree_max_children=3,
    )
    tree = TreeBudget.from_config(config)
    assert tree.iteration_budget == 10
    assert tree.wall_seconds == 60.0
    assert tree.cost_budget == 2.0
    assert tree.max_children == 3
    assert tree.iterations_used == 0
    assert tree.children_spawned == 0
    assert tree.cost_used == 0.0
    assert tree.exhausted is False
    default = TreeBudget.from_config()
    assert default.max_children is None
    assert default.iteration_budget is None
    assert default.can_spawn() is True


def test_tree_budget_children_cap():
    tree = TreeBudget(max_children=2)
    assert tree.can_spawn() is True
    assert tree.register_child() is True
    assert tree.register_child() is True
    assert tree.children_spawned == 2
    assert tree.can_spawn() is False
    assert tree.register_child() is False
    assert tree.children_spawned == 2


def test_tree_budget_iterations_consumption():
    tree = TreeBudget(iteration_budget=3)
    assert tree.can_consume(2) is True
    assert tree.can_consume(4) is False
    tree.consume(2)
    assert tree.iterations_used == 2
    assert tree.exhausted is False
    tree.consume()
    assert tree.exhausted is True
    assert tree.can_spawn() is False


def test_tree_budget_cost_and_wall():
    tree = TreeBudget(cost_budget=1.0)
    assert tree.can_consume(cost=0.5) is True
    tree.consume(0, cost=0.5)
    assert tree.cost_used == 0.5
    assert tree.exhausted is False
    tree.consume(0, cost=0.5)
    assert tree.exhausted is True

    expired = TreeBudget(wall_seconds=0.001)
    expired.started_at -= 5.0
    assert expired.elapsed_seconds() >= 0.001
    assert expired.exhausted is True
    assert expired.can_spawn() is False


def test_tree_budget_is_thread_safe():
    tree = TreeBudget(max_children=10)
    barrier = threading.Barrier(16)
    results: list[bool] = []
    results_lock = threading.Lock()

    def worker() -> None:
        barrier.wait()
        granted = tree.register_child()
        with results_lock:
            results.append(granted)

    threads = [threading.Thread(target=worker) for _ in range(16)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(results) == 16
    assert sum(1 for granted in results if granted) == 10
    assert tree.children_spawned == 10


def test_child_specs_share_one_tree_budget():
    tree = TreeBudget(max_children=2)
    config = SubagentsConfig(max_depth=2, tree_max_children=2)
    first = ChildSpec(goal="a", tree=tree, config=config)
    second = ChildSpec(goal="b", tree=tree, config=config)
    assert first.tree is second.tree
    assert first.tree is not None and first.tree.register_child() is True
    assert second.tree is not None and second.tree.register_child() is True
    assert second.tree.register_child() is False
