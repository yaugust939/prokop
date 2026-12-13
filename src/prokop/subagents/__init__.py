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
from prokop.subagents.tool import (
    DELEGATION_TOOL_NAME,
    build_delegation_handler,
    delegation_tool_schema,
    make_delegation_tool,
)
from prokop.subagents.tree import (
    TREE_EXHAUSTED_MESSAGE,
    DelegationTree,
    TreeBoundBudget,
    TreeExhaustedError,
    TreeLimits,
)

__all__ = [
    "IterationBudget",
    "SUMMARY_MAX_CHARS",
    "build_child_transport",
    "build_child_turn",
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
    "CompletionQueue",
    "RegistrySaturatedError",
    "SubagentRegistry",
    "DepthError",
    "Role",
    "RoleError",
    "normalize_max_depth",
    "resolve_role",
    "validate_depth",
    "DELEGATION_TOOL_NAME",
    "build_delegation_handler",
    "delegation_tool_schema",
    "make_delegation_tool",
    "TREE_EXHAUSTED_MESSAGE",
    "DelegationTree",
    "TreeBoundBudget",
    "TreeExhaustedError",
    "TreeLimits",
]
