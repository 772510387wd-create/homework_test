from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class AgentResult:
    text: str
    status: str
    confidence: float
    escalation_packet: dict[str, Any] | None = None


@dataclass
class SessionState:
    session_id: str
    user_id: str
    trace_log_path: str | None = None
    user_messages: list[str] = field(default_factory=list)
    tool_trace: list[dict[str, Any]] = field(default_factory=list)
    hypotheses: list[str] = field(default_factory=list)
    unresolved_questions: list[str] = field(default_factory=list)
    resolved_actions: list[str] = field(default_factory=list)
