"""Learning loop (M-3): признаки хода, nudge, скраббер и кандидаты в навыки.

Публичный контракт пакета:

* :mod:`prokop.learning.signals` — шесть признаков «сложного хода» и порог;
* :mod:`prokop.learning.nudge` — nudge-сообщение конца хода (модели не уходит);
* :mod:`prokop.learning.redact` — маскировка секретов и персональных данных;
* :mod:`prokop.learning.candidate` — кандидаты в навыки и публикация.

Автопубликации нет: кандидат становится навыком только по
``prokop skills promote <id>``.
"""

from __future__ import annotations

from prokop.learning.candidate import (
    CANDIDATES_DIRNAME,
    DEFAULT_MAX_PER_DAY,
    KINDS,
    STATUSES,
    CandidateError,
    build_candidate,
    candidate_id,
    candidate_key,
    candidates_dir,
    candidates_today,
    collect_turn_candidate,
    learning_dir,
    list_candidates,
    load_candidate,
    promote_candidate,
    read_state,
    save_candidate,
    seed_metrics,
    skills_root,
)
from prokop.learning.nudge import (
    NUDGE_CLOSE,
    NUDGE_MAX_CHARS,
    NUDGE_OPEN,
    NUDGE_THRESHOLD,
    NUDGE_TOOL_CALL_ID,
    NUDGE_TOOL_NAME,
    NudgeHook,
    build_nudge,
    is_nudge_message,
    scrub_nudge,
    wrap_nudge,
)
from prokop.learning.redact import redact
from prokop.learning.signals import (
    FEATURES,
    SIGNAL_THRESHOLD,
    Signals,
    analyze_messages,
    normalize_sequence,
    tool_sequence,
)

__all__ = [
    "CANDIDATES_DIRNAME",
    "DEFAULT_MAX_PER_DAY",
    "FEATURES",
    "KINDS",
    "NUDGE_CLOSE",
    "NUDGE_MAX_CHARS",
    "NUDGE_OPEN",
    "NUDGE_THRESHOLD",
    "NUDGE_TOOL_CALL_ID",
    "NUDGE_TOOL_NAME",
    "NudgeHook",
    "SIGNAL_THRESHOLD",
    "STATUSES",
    "CandidateError",
    "Signals",
    "analyze_messages",
    "build_candidate",
    "build_nudge",
    "candidate_id",
    "candidate_key",
    "candidates_dir",
    "candidates_today",
    "collect_turn_candidate",
    "is_nudge_message",
    "learning_dir",
    "list_candidates",
    "load_candidate",
    "normalize_sequence",
    "promote_candidate",
    "read_state",
    "redact",
    "save_candidate",
    "scrub_nudge",
    "seed_metrics",
    "skills_root",
    "tool_sequence",
    "wrap_nudge",
]
