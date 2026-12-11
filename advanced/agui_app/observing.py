from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

from ag_ui.core import (
    BaseEvent,
    StateDeltaEvent,
    StepFinishedEvent,
    StepStartedEvent,
    ToolCallArgsEvent,
    ToolCallEndEvent,
    ToolCallResultEvent,
    ToolCallStartEvent,
)

from student_agent.contracts import Contracts
from student_agent.resilience import EvidenceSource, ResilientGateway
from student_agent.trace import TraceWriter

Emit = Callable[[BaseEvent], None]


class ObservingGateway(ResilientGateway):
    def __init__(self, source: EvidenceSource, emit: Emit) -> None:
        super().__init__(source, sleep=self._retry_wait)
        self._emit = emit

    async def _retry_wait(self, delay: float) -> None:
        self._emit(StateDeltaEvent(delta=[{
            "op": "replace", "path": "/retries", "value": self.stats.retries,
        }]))
        await asyncio.sleep(delay)

    async def call(self, tool_name: str, *, case_id: str, **arguments: str) -> dict[str, Any]:
        tool_call_id = uuid4().hex
        self._emit(ToolCallStartEvent(tool_call_id=tool_call_id, tool_call_name=tool_name))
        safe_args = {
            name: value if name == "topic" else "[redacted]"
            for name, value in arguments.items()
        }
        self._emit(ToolCallArgsEvent(
            tool_call_id=tool_call_id, delta=json.dumps({"case_id": case_id, **safe_args}),
        ))
        self._emit(ToolCallEndEvent(tool_call_id=tool_call_id))
        summary: dict[str, Any] = {"evidence_ref": None, "domain": None, "found": None}
        try:
            evidence = await super().call(tool_name, case_id=case_id, **arguments)
            data = evidence.get("data")
            found = data.get("found", True) if isinstance(data, dict) else True
            summary = {
                "evidence_ref": evidence["evidence_ref"],
                "domain": evidence["domain"],
                "found": found if isinstance(found, bool) else None,
            }
            return evidence
        finally:
            self._emit(ToolCallResultEvent(
                tool_call_id=tool_call_id, message_id=uuid4().hex,
                role="tool", content=json.dumps(summary),
            ))


class ObservingTrace(TraceWriter):
    def __init__(self, path: Path, contracts: Contracts, emit: Emit) -> None:
        super().__init__(path, contracts)
        self._emit = emit
        self._active_steps: dict[str, int] = {}
        self.timeline: list[dict[str, Any]] = []

    def emit(self, **kwargs: Any) -> dict[str, Any]:
        event = super().emit(**kwargs)
        if event["event_type"] == "task_assigned" and (target := event.get("target")):
            self._active_steps[target] = self._active_steps.get(target, 0) + 1
            self._emit(StepStartedEvent(step_name=target))
        if event["event_type"] == "handoff":
            self._finish_step(event["actor"])
        public_event = {key: value for key, value in event.items() if key != "attributes"}
        self.timeline.append(public_event)
        self._emit(StateDeltaEvent(delta=[{
            "op": "add", "path": "/timeline/-", "value": public_event,
        }]))
        return event

    def _finish_step(self, step_name: str) -> None:
        if self._active_steps.get(step_name, 0) > 0:
            self._active_steps[step_name] -= 1
            self._emit(StepFinishedEvent(step_name=step_name))

    def close_steps(self) -> None:
        for step, count in self._active_steps.items():
            for _ in range(count):
                self._finish_step(step)
