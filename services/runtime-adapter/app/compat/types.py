from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol


@dataclass(frozen=True, slots=True)
class RuntimeToolResult:
    call_id: str
    failed: bool
    result: dict[str, Any] | None


@dataclass(frozen=True, slots=True)
class RuntimeObservation:
    """Bounded Adapter-internal view of one release-specific notification."""

    kind: str
    session_id: str | None = None
    root_session: bool = False
    runtime_activity: bool = False
    event_sequence: int | None = None
    status: str | None = None
    terminal_reason: str | None = None
    failure_code: str | None = None
    failure_retryable: bool = False
    message_id: str | None = None
    answer_text: str | None = None
    assembled_message: bool = False
    fund_scope: str | None = None
    call_id: str | None = None
    tool_name: str | None = None
    registration_key: str | None = field(default=None, repr=False)
    domain_arguments: dict[str, Any] | None = field(default=None, repr=False)
    # Private correlation hints only. Never expose arguments or diagnostic text.
    breadth_scope: tuple[str, bool] | None = field(default=None, repr=False)
    rejected_input_tool: str | None = field(default=None, repr=False)
    tool_failed: bool = False
    tool_result: dict[str, Any] | None = None
    tool_results: tuple[RuntimeToolResult, ...] = ()
    completed_call_ids: tuple[str, ...] = ()
    parent_session_id: str | None = None
    child_session_id: str | None = None
    usage: dict[str, int] = field(default_factory=dict)


class RuntimeCompatibility(Protocol):
    """Internal seam implemented by one exact DSH protocol family."""

    family: str

    def runtime_command(self, runtime_root: Path, node: str) -> tuple[str, ...]: ...

    def build_harness(
        self, *, provider: str, model: str, composition: Path, session_root: Path,
        runtime_command: tuple[str, ...], environment: dict[str, str],
        max_tokens: int | None = None,
    ) -> Any: ...

    def start(self, harness: Any) -> None: ...

    def prepare_prompt(self, harness: Any, session_id: str) -> Any: ...

    def run_prepared_prompt(
        self, session: Any, content: str, on_notification: Callable[[object], None],
    ) -> str: ...

    def prompt(
        self, harness: Any, session_id: str, content: str,
        on_notification: Callable[[object], None],
    ) -> str: ...

    def close(self, harness: Any) -> None: ...

    def observe(self, notification: object, *, root_session_id: str) -> RuntimeObservation: ...
