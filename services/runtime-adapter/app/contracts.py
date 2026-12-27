from __future__ import annotations

import sys
from pathlib import Path


_HERE = Path(__file__).resolve()
_PACKAGE_ROOT_CANDIDATES = (
    _HERE.parents[3] / "packages" if len(_HERE.parents) > 3 else None,
    _HERE.parents[1] / "packages" if len(_HERE.parents) > 1 else None,
    Path("/app/packages"),
)
for _candidate in _PACKAGE_ROOT_CANDIDATES:
    if _candidate is not None and _candidate.is_dir():
        if str(_candidate) not in sys.path:
            sys.path.insert(0, str(_candidate))
        break

from contracts.workflow_trace import (  # noqa: E402
    MAX_ACTIVITIES_PER_TURN,
    MAX_ANSWER_FRAGMENT_BYTES,
    MAX_CARDS_PER_TURN,
    WORKFLOW_ACTIVITY_VERSION,
    WORKFLOW_ANSWER_VERSION,
    WORKFLOW_CARD_VERSION,
    WorkflowTraceEvent,
    make_workflow_trace_event,
    validate_workflow_trace_event,
)
from contracts.fund_answer import render_fund_answer  # noqa: E402
from contracts.public_projection import (  # noqa: E402
    contains_internal_public_token,
    project_public_answer_text,
)

__all__ = [
    "MAX_ACTIVITIES_PER_TURN",
    "MAX_ANSWER_FRAGMENT_BYTES",
    "MAX_CARDS_PER_TURN",
    "WORKFLOW_ACTIVITY_VERSION",
    "WORKFLOW_ANSWER_VERSION",
    "WORKFLOW_CARD_VERSION",
    "WorkflowTraceEvent",
    "make_workflow_trace_event",
    "validate_workflow_trace_event",
    "contains_internal_public_token",
    "project_public_answer_text",
    "render_fund_answer",
]

from contracts.market_inventory import inventory_answer, UNCONFIRMED  # noqa: E402,F401
