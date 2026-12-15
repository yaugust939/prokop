"""Трасса хода PROKOP: opt-in JSONL, редакция секретов, ретеншн.

Трасса выключена по умолчанию (``trace.enabled: false``); без секции
``trace`` каталог ``traces/`` не создаётся. Пакет даёт схему событий,
append-only писатель, читатель/экспорт и ретеншн.
"""

from prokop.trace.config import (
    CAPTURE_MODES,
    TraceConfig,
    trace_config_from_dict,
)
from prokop.trace.reader import (
    export_trace,
    iter_events,
    read_events,
    read_trace,
)
from prokop.trace.retention import apply_retention
from prokop.trace.schema import (
    COMMON_FIELDS,
    EVENT_REQUIRED_FIELDS,
    EVENT_TYPES,
    REQUIRED_FIELDS,
    REQUIRED_FIELDS_BY_TYPE,
    TRACE_VERSION,
    TraceValidationError,
    TraceVersionError,
    make_event,
    validate_event,
    validate_trace_event,
)
from prokop.trace.writer import TraceWriter, truncate_value

__all__ = [
    "CAPTURE_MODES",
    "COMMON_FIELDS",
    "EVENT_REQUIRED_FIELDS",
    "EVENT_TYPES",
    "REQUIRED_FIELDS",
    "REQUIRED_FIELDS_BY_TYPE",
    "TRACE_VERSION",
    "TraceConfig",
    "TraceValidationError",
    "TraceVersionError",
    "TraceWriter",
    "apply_retention",
    "export_trace",
    "iter_events",
    "make_event",
    "read_events",
    "read_trace",
    "trace_config_from_dict",
    "truncate_value",
    "validate_event",
    "validate_trace_event",
]
