"""Тесты контракта данных верификации (W11-3).

Проверяют: новые поля ``SubagentResult`` (``verified``/``verify_mode``/
``verify_issues``/``verify_correction``) не меняют словарь 0.7.0 при ``off``,
появляются только с вердиктом и переживают круг ``to_dict``/``from_dict``;
``ChildSpec`` получает ``verify``/``purpose``/``allow_tools`` с безопасными
дефолтами (работа, инструменты разрешены, режим из секции).
"""

from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest

from prokop.subagents.model import ChildSpec, SubagentResult
from prokop.subagents.roles import Role

#: Ключи результата 0.7.0 (до верификации).
BASELINE_KEYS = {
    "goal",
    "context",
    "role",
    "status",
    "summary",
    "api_calls",
    "model",
    "error",
    "subagent_id",
}
VERIFY_KEYS = {"verified", "verify_mode", "verify_issues", "verify_correction"}


# --- 1. SubagentResult: дефолты и словарь -----------------------------------


def test_result_verify_defaults():
    result = SubagentResult(goal="g")
    assert result.verified is None
    assert result.verify_mode == ""
    assert result.verify_issues == []
    assert result.verify_correction == ""


def test_result_baseline_dict_is_unchanged():
    """При ``off`` (``verified is None``) словарь — как в 0.7.0, без verify-полей."""
    data = SubagentResult(goal="g").to_dict()
    assert set(data) == BASELINE_KEYS
    assert VERIFY_KEYS.isdisjoint(data)
    assert len(data) == 9


@pytest.mark.parametrize("verified", [True, False])
def test_result_verify_fields_appear_with_verdict(verified):
    result = SubagentResult(
        goal="g",
        verified=verified,
        verify_mode="reviewer",
        verify_issues=["одно", "два"],
        verify_correction="исправлено",
    )
    data = result.to_dict()
    assert set(data) == BASELINE_KEYS | VERIFY_KEYS
    assert data["verified"] is verified
    assert data["verify_mode"] == "reviewer"
    assert data["verify_issues"] == ["одно", "два"]
    assert data["verify_correction"] == "исправлено"


def test_result_to_dict_copies_issues_list():
    result = SubagentResult(goal="g", verified=False, verify_issues=["x"])
    data = result.to_dict()
    data["verify_issues"].append("подмена")
    assert result.verify_issues == ["x"]


def test_result_default_issue_lists_are_independent():
    first = SubagentResult(goal="a")
    second = SubagentResult(goal="b")
    first.verify_issues.append("x")
    assert second.verify_issues == []
    assert first.verify_issues == ["x"]


def test_result_from_dict_roundtrip_with_verdict():
    original = SubagentResult(
        goal="g",
        summary="итог",
        verified=True,
        verify_mode="self",
        verify_issues=["нет"],
        verify_correction="",
    )
    again = SubagentResult.from_dict(original.to_dict())
    assert again.verified is True
    assert again.verify_mode == "self"
    assert again.verify_issues == ["нет"]
    assert again.verify_correction == ""


def test_result_from_dict_legacy_without_verify_keys():
    legacy = {"goal": "g", "summary": "итог", "status": "done"}
    result = SubagentResult.from_dict(legacy)
    assert result.verified is None
    assert result.to_dict()["summary"] == "итог"


# --- 2. ChildSpec: режим, назначение, инструменты ----------------------------


def test_child_spec_verify_defaults_preserve_behaviour():
    spec = ChildSpec(goal="g")
    assert spec.verify is None  # наследовать из секции subagents
    assert spec.purpose == "work"
    assert spec.allow_tools is True
    assert spec.role == Role.LEAF.value


@pytest.mark.parametrize(
    "raw,expected",
    [
        (None, None),
        ("self", "self"),
        ("REVIEWER", "reviewer"),
        (" Off ", "off"),
        ("мусор", "off"),
        (5, "off"),
    ],
)
def test_child_spec_verify_normalized(raw, expected):
    assert ChildSpec(goal="g", verify=raw).verify == expected


def test_child_spec_reviewer_shape():
    spec = ChildSpec(
        goal="проверь",
        purpose="VERIFY",
        verify="off",
        allow_tools=False,
        depth=2,
    )
    assert spec.purpose == "verify"
    assert spec.verify == "off"
    assert spec.allow_tools is False
    assert spec.depth == 2


@pytest.mark.parametrize(
    "raw,expected",
    [
        (True, True),
        (False, False),
        (0, False),
        ("false", False),
        ("off", False),
        ("1", True),
    ],
)
def test_child_spec_allow_tools_is_normalized(raw, expected):
    assert ChildSpec(goal="g", allow_tools=raw).allow_tools is expected


def test_child_spec_purpose_falls_back_to_work():
    assert ChildSpec(goal="g", purpose="  ").purpose == "work"
    assert ChildSpec(goal="g", purpose=None).purpose == "work"  # type: ignore[arg-type]


def test_child_spec_verify_field_is_immutable():
    spec = ChildSpec(goal="g")
    with pytest.raises(FrozenInstanceError):
        spec.verify = "self"  # type: ignore[misc]
