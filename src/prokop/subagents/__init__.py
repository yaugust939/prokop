"""Подсистема субагентов и делегирования (обвес).

Реализовано по ``specs/subagents`` без обращения к эталону. Состав: бюджет
итераций субагента, роли и глубина вложенности, инструмент делегирования,
реестр активных субагентов, очередь завершений, изоляция ребёнка, потолок
одновременных детей, конфигурация и профили ролей, бюджет дерева с
резервированием детей и сборка/прогон дочернего хода.
"""

from prokop.subagents.budget import IterationBudget
from prokop.subagents.child import (
    SUMMARY_MAX_CHARS,
    build_child_transport,
    build_child_turn,
    effective_verify_mode,
    run_child,
    truncate_summary,
)
from prokop.subagents.config import (
    MAX_MAX_DEPTH,
    MIN_MAX_DEPTH,
    ROLE_PROFILES,
    ChildBudget,
    RoleProfile,
    SubagentsConfig,
    clamp_max_depth,
    normalize_child_memory,
    role_profile,
)
from prokop.subagents.engine import (
    ChildSpawnFn,
    DelegationEngine,
    SpawnFn,
    consolidate_batch_results,
)
from prokop.subagents.isolation import (
    BLOCKED_TOOL_NAMES,
    build_child_system_prompt,
    filter_child_tools,
)
from prokop.subagents.model import (
    ChildSpec,
    SubagentRecord,
    SubagentResult,
    SubagentStatus,
    TreeBudget,
    new_subagent_id,
)
from prokop.subagents.pump import deliver_pending, deliver_waiting, format_completion
from prokop.subagents.queue import CompletionQueue
from prokop.subagents.registry import RegistrySaturatedError, SubagentRegistry
from prokop.subagents.roles import (
    DepthError,
    Role,
    RoleError,
    normalize_max_depth,
    resolve_role,
    validate_depth,
)
from prokop.subagents.runtime import USAGE_KEYS, CountingTransport, SessionRuntime
from prokop.subagents.tool import (
    DELEGATION_TOOL_NAME,
    DELEGATION_TOOLSET,
    bind_engine,
    build_delegation_handler,
    current_engine,
    delegation_tool_schema,
    make_delegation_tool,
    register_tools,
    reset_engine,
)
from prokop.subagents.tree import (
    TREE_EXHAUSTED_MESSAGE,
    DelegationTree,
    TreeBoundBudget,
    TreeExhaustedError,
    TreeLimits,
)
from prokop.subagents.verify import (
    DEFAULT_VERIFY_MODE,
    REVIEWER_INSTRUCTIONS,
    SELF_CHECK_PROMPT,
    VERIFY_MODES,
    VERIFY_OFF,
    VERIFY_PURPOSE,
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

__all__ = [
    "IterationBudget",
    "SUMMARY_MAX_CHARS",
    "build_child_transport",
    "build_child_turn",
    "effective_verify_mode",
    "run_child",
    "truncate_summary",
    "MAX_MAX_DEPTH",
    "MIN_MAX_DEPTH",
    "ROLE_PROFILES",
    "ChildBudget",
    "RoleProfile",
    "SubagentsConfig",
    "clamp_max_depth",
    "normalize_child_memory",
    "role_profile",
    "ChildSpawnFn",
    "DelegationEngine",
    "SpawnFn",
    "consolidate_batch_results",
    "BLOCKED_TOOL_NAMES",
    "build_child_system_prompt",
    "filter_child_tools",
    "ChildSpec",
    "SubagentRecord",
    "SubagentResult",
    "SubagentStatus",
    "TreeBudget",
    "new_subagent_id",
    "deliver_pending",
    "deliver_waiting",
    "format_completion",
    "CompletionQueue",
    "RegistrySaturatedError",
    "SubagentRegistry",
    "DepthError",
    "Role",
    "RoleError",
    "normalize_max_depth",
    "resolve_role",
    "validate_depth",
    "USAGE_KEYS",
    "CountingTransport",
    "SessionRuntime",
    "DELEGATION_TOOL_NAME",
    "DELEGATION_TOOLSET",
    "bind_engine",
    "build_delegation_handler",
    "current_engine",
    "delegation_tool_schema",
    "make_delegation_tool",
    "register_tools",
    "reset_engine",
    "TREE_EXHAUSTED_MESSAGE",
    "DelegationTree",
    "TreeBoundBudget",
    "TreeExhaustedError",
    "TreeLimits",
    "DEFAULT_VERIFY_MODE",
    "REVIEWER_INSTRUCTIONS",
    "SELF_CHECK_PROMPT",
    "VERIFY_MODES",
    "VERIFY_OFF",
    "VERIFY_PURPOSE",
    "VERIFY_REVIEWER",
    "VERIFY_SELF",
    "ReviewerSpec",
    "VerifyVerdict",
    "build_reviewer_spec",
    "deterministic_precheck",
    "format_verify_block",
    "normalize_verify_mode",
    "parse_verdict",
]
