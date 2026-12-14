"""Тесты ядра верификации сводки субагента (W11-2).

Проверяют: нормализацию режима (регистр не важен, мусор → ``off``), вердикт и
терпимый разбор JSON вокруг объекта, описание проверяющего ребёнка (та же
глубина, без инструментов, ``purpose=verify``, ``verify=off``), единый блок
форматирования для насоса/графа и дешёвую предпроверку сводки. Сеть не нужна.
"""

from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest

from prokop.subagents.config import SubagentsConfig
from prokop.subagents.model import ChildSpec, SubagentResult, SubagentStatus
from prokop.subagents.roles import Role
from prokop.subagents.verify import (
    DEFAULT_VERIFY_MODE,
    MIN_SUMMARY_CHARS,
    REPLAY_EXHAUSTED_MARKER,
    REVIEWER_INSTRUCTIONS,
    SELF_CHECK_PROMPT,
    VERIFY_MODES,
    VERIFY_OFF,
    VERIFY_REVIEWER,
    VERIFY_SELF,
    ReviewerSpec,
    VerifyVerdict,
    build_reviewer_spec,
    deterministic_precheck,
    format_verify_block,
    normalize_verify_mode,
    parse_verdict,
)


# --- 1. режимы ---------------------------------------------------------------


def test_mode_constants():
    assert VERIFY_MODES == ("off", "self", "reviewer")
    assert DEFAULT_VERIFY_MODE == VERIFY_OFF == "off"
    assert VERIFY_SELF == "self"
    assert VERIFY_REVIEWER == "reviewer"


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("off", VERIFY_OFF),
        ("self", VERIFY_SELF),
        ("reviewer", VERIFY_REVIEWER),
        ("REVIEWER", VERIFY_REVIEWER),
        ("  Self  ", VERIFY_SELF),
        ("", VERIFY_OFF),
        ("bogus", VERIFY_OFF),
        (None, VERIFY_OFF),
        (5, VERIFY_OFF),
        (True, VERIFY_OFF),
        (["reviewer"], VERIFY_OFF),
    ],
)
def test_normalize_verify_mode(raw, expected):
    assert normalize_verify_mode(raw) == expected


# --- 2. вердикт и его разбор -------------------------------------------------


def test_verdict_defaults_and_mapping():
    verdict = VerifyVerdict(ok=True)
    assert verdict.ok is True
    assert verdict.rejected is False
    assert verdict.issues == ()
    assert verdict.corrected is None
    assert verdict.to_dict() == {"ok": True, "issues": [], "corrected": None}
    assert VerifyVerdict(ok=False).rejected is True


def test_verdict_is_immutable():
    verdict = VerifyVerdict(ok=True)
    with pytest.raises(FrozenInstanceError):
        verdict.ok = False  # type: ignore[misc]


def test_parse_clean_verdict():
    verdict = parse_verdict('{"ok": false, "issues": ["a", "b"]}')
    assert verdict is not None
    assert verdict.ok is False
    assert verdict.issues == ("a", "b")
    assert verdict.corrected is None


def test_parse_verdict_allows_prose_around_object():
    text = (
        "Вот результат проверки:\n"
        '{"ok": false, "issues": ["не указан адрес"], "corrected": "адрес: ЛО"}\n'
        "Готово."
    )
    verdict = parse_verdict(text)
    assert verdict is not None
    assert verdict.ok is False
    assert verdict.issues == ("не указан адрес",)
    assert verdict.corrected == "адрес: ЛО"


def test_parse_verdict_tolerates_trailing_commas():
    verdict = parse_verdict('{"ok": false, "issues": ["a",],}')
    assert verdict is not None
    assert verdict.ok is False
    assert verdict.issues == ("a",)


def test_parse_verdict_tolerates_python_literals():
    verdict = parse_verdict("{'ok': True, 'issues': ['x']}")
    assert verdict is not None
    assert verdict.ok is True
    assert verdict.issues == ("x",)


def test_parse_verdict_string_ok():
    assert parse_verdict('{"ok": "false"}').ok is False  # type: ignore[union-attr]
    assert parse_verdict('{"ok": "да"}').ok is True  # type: ignore[union-attr]


def test_parse_verdict_issues_without_ok_mean_reject():
    verdict = parse_verdict('{"issues": ["потерян пункт"]}')
    assert verdict is not None
    assert verdict.ok is False
    assert verdict.issues == ("потерян пункт",)


def test_parse_verdict_known_key_only_is_enough():
    verdict = parse_verdict('{"ok": false}')
    assert verdict is not None
    assert verdict.ok is False
    assert verdict.issues == ()
    assert verdict.corrected is None


def test_parse_verdict_blank_corrected_is_none():
    verdict = parse_verdict('{"ok": false, "corrected": "   "}')
    assert verdict is not None
    assert verdict.corrected is None


def test_parse_verdict_issues_as_string_and_scalar():
    as_string = parse_verdict('{"ok": false, "issues": "одно замечание"}')
    assert as_string is not None and as_string.issues == ("одно замечание",)
    as_scalar = parse_verdict('{"ok": false, "issues": 7}')
    assert as_scalar is not None and as_scalar.issues == ("7",)


@pytest.mark.parametrize(
    "raw",
    [
        None,
        5,
        "",
        "   ",
        "нет вердикта",
        "{broken",
        "}no{",
        "[]",
        '{"unknown": 1}',
    ],
)
def test_parse_verdict_unparsed_is_none(raw):
    assert parse_verdict(raw) is None


# --- 3. описание проверяющего ребёнка ---------------------------------------


def test_reviewer_spec_has_no_tools_and_never_verifies_itself():
    spec = build_reviewer_spec("посчитай", "материал", "сводка")
    assert isinstance(spec, ReviewerSpec)
    assert spec.goal == REVIEWER_INSTRUCTIONS
    assert spec.tools == ()
    assert spec.purpose == "verify"
    assert spec.verify == VERIFY_OFF
    assert spec.role == Role.LEAF.value
    assert spec.depth == 1


def test_reviewer_spec_context_sections_order():
    spec = build_reviewer_spec("задача-1", "материал-2", "сводка-3")
    assert "ЗАДАЧА:\nзадача-1" in spec.context
    assert "МАТЕРИАЛ:\nматериал-2" in spec.context
    assert "СВОДКА:\nсводка-3" in spec.context
    assert (
        spec.context.index("ЗАДАЧА:")
        < spec.context.index("МАТЕРИАЛ:")
        < spec.context.index("СВОДКА:")
    )


def test_reviewer_spec_keeps_verified_depth_and_model():
    spec = build_reviewer_spec("t", depth=3, model="prov/reviewer")
    assert spec.depth == 3
    assert spec.model == "prov/reviewer"


@pytest.mark.parametrize("raw,expected", [(0, 1), (-3, 1), (2, 2), (9, 5), ("4", 4)])
def test_reviewer_spec_clamps_depth(raw, expected):
    assert build_reviewer_spec("t", depth=raw).depth == expected


def test_reviewer_spec_converts_to_child_spec():
    spec = build_reviewer_spec("задача", "материал", "сводка", depth=2)
    child = spec.to_child_spec()
    assert isinstance(child, ChildSpec)
    assert child.goal == REVIEWER_INSTRUCTIONS
    assert child.context == spec.context
    assert child.role == Role.LEAF.value
    assert child.depth == 2
    assert child.model is None
    # Контракт проверяющего не теряется: без инструментов, без рекурсии.
    assert child.purpose == "verify"
    assert child.allow_tools is False
    assert child.verify == VERIFY_OFF
    assert isinstance(child.config, SubagentsConfig)


def test_reviewer_spec_carries_config_to_child_spec():
    config = SubagentsConfig(verify="reviewer", verify_model="prov/checker")
    spec = build_reviewer_spec("t", "m", "s", config=config)
    child = spec.to_child_spec()
    assert child.config is config
    assert child.config.verify == "reviewer"
    assert child.purpose == "verify"
    assert child.allow_tools is False
    assert child.verify == VERIFY_OFF


def test_prompt_constants_ask_for_json():
    assert '"ok"' in SELF_CHECK_PROMPT
    assert '"issues"' in SELF_CHECK_PROMPT
    assert '"ok"' in REVIEWER_INSTRUCTIONS
    assert "Инструменты" in REVIEWER_INSTRUCTIONS


# --- 4. блок форматирования --------------------------------------------------


def test_block_off_changes_nothing():
    assert format_verify_block(VERIFY_OFF, VerifyVerdict(ok=False)) == ""
    assert format_verify_block("bogus") == ""


def test_block_without_verdict_is_non_blocking():
    block = format_verify_block(VERIFY_REVIEWER, None)
    assert "без изменений" in block
    assert "вердикт не получен" in block


def test_block_accept_has_no_issue_section():
    block = format_verify_block(VERIFY_REVIEWER, VerifyVerdict(ok=True))
    assert block == "Проверка: пройдена"
    assert "не пройдена" not in block
    assert "Предлагаемая" not in block


def test_block_reject_lists_issues_and_correction():
    verdict = VerifyVerdict(
        ok=False, issues=("потерян пункт", "неверная цифра"), corrected="исправлено"
    )
    block = format_verify_block(VERIFY_REVIEWER, verdict)
    assert block.startswith("Проверка: не пройдена (2 замечания)")
    assert "- потерян пункт" in block
    assert "- неверная цифра" in block
    assert "Предлагаемая правка: исправлено" in block


def test_block_reject_without_correction_has_no_correction_section():
    block = format_verify_block(VERIFY_SELF, VerifyVerdict(ok=False, issues=("x",)))
    assert block.startswith("Проверка: не пройдена (1 замечание)")
    assert "Предлагаемая" not in block


# --- 5. детерминированная предпроверка --------------------------------------


def _result(
    status: str = SubagentStatus.DONE.value, summary: str = "содержательная сводка"
) -> SubagentResult:
    return SubagentResult(goal="g", status=status, summary=summary)


def test_precheck_passes_good_summary():
    assert deterministic_precheck(_result()) is None
    assert MIN_SUMMARY_CHARS > 1


@pytest.mark.parametrize(
    "status,needle",
    [
        (SubagentStatus.TRUNCATED.value, "truncated"),
        (SubagentStatus.STOPPED.value, "stopped"),
        (SubagentStatus.FAILED.value, "done"),
        (SubagentStatus.RUNNING.value, "done"),
    ],
)
def test_precheck_skips_not_done(status, needle):
    reason = deterministic_precheck(_result(status=status))
    assert reason is not None
    assert needle in reason


def test_precheck_skips_empty_summary():
    assert "пустая" in (deterministic_precheck(_result(summary="   ")) or "")


def test_precheck_skips_short_summary():
    reason = deterministic_precheck(_result(summary="ok"))
    assert reason is not None
    assert "короче" in reason


def test_precheck_threshold_can_be_relaxed():
    assert deterministic_precheck(_result(summary="ok"), min_chars=1) is None


def test_precheck_bad_threshold_falls_back_to_default():
    reason = deterministic_precheck(
        _result(summary="ok"), min_chars="bad"  # type: ignore[arg-type]
    )
    assert reason is not None
    assert "короче" in reason


def test_precheck_skips_replay_exhausted():
    reason = deterministic_precheck(
        _result(summary=f"частичный ответ {REPLAY_EXHAUSTED_MARKER} дальше")
    )
    assert reason is not None
    assert REPLAY_EXHAUSTED_MARKER in reason
