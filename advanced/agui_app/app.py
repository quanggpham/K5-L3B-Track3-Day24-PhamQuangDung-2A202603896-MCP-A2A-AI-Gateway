from __future__ import annotations

import asyncio
import re
import unicodedata
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, suppress
from functools import cache
from pathlib import Path
from typing import Any
from uuid import uuid4

from ag_ui.core import (
    BaseEvent,
    RunAgentInput,
    RunErrorEvent,
    RunFinishedEvent,
    RunStartedEvent,
    StateDeltaEvent,
    StateSnapshotEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
)
from ag_ui.encoder import EventEncoder
from anyio import CancelScope
from sse_starlette.sse import EventSourceResponse
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Route

from student_agent.cases import load_case_set
from student_agent.config import Settings
from student_agent.contracts import Contracts
from student_agent.mcp_gateway import connect_gateway
from student_agent.resilience import EvidenceSource
from student_agent.workflow import solve_case

from .observing import Emit, ObservingGateway, ObservingTrace

ROOT = Path(__file__).resolve().parents[2]
INDEX = Path(__file__).with_name("static") / "index.html"
CASE_TOKEN = re.compile(r"\bL3[A-Z]_[A-Z0-9_-]+\b", re.IGNORECASE)
SourceFactory = Callable[[], AbstractAsyncContextManager[EvidenceSource]]
Solver = Callable[[dict[str, Any], ObservingGateway, ObservingTrace], Awaitable[dict[str, Any]]]


def requested_case(run: RunAgentInput) -> str | None:
    for candidate in (run.forwarded_props, run.state):
        if (
            isinstance(candidate, dict)
            and isinstance(candidate.get("case_id"), str)
            and (case_id := candidate["case_id"].strip())
        ):
            return case_id.upper()
    return None


def refund_answer(output: dict) -> str:
    amount = output["financial_resolution"]["recommended_refund_brl"]
    return f"Hoàn tiền đề xuất {amount:,.2f} BRL."


def summary(output: dict) -> str:
    assessment = output["assessment"]
    return (
        f"Hồ sơ {output['case_id']} có kết luận {assessment['primary_issue']} "
        f"với trạng thái {assessment['case_status']}. {refund_answer(output)}"
    )


def reply(question: str, output: dict) -> str:
    normalized = unicodedata.normalize("NFKD", question.casefold()).replace("đ", "d")
    normalized = "".join(char for char in normalized if not unicodedata.combining(char))
    answers = []
    if any(word in normalized for word in ("hoan", "bao nhieu", "refund")):
        answers.append(refund_answer(output))
    if any(word in normalized for word in ("trach nhiem", "responsib", "who")):
        parties = output["root_cause_analysis"]["responsible_parties"]
        names = ", ".join(part["party_type"] for part in parties)
        answers.append(f"Bên chịu trách nhiệm theo kết luận: {names or 'chưa xác định'}.")
    if any(word in normalized for word in ("bang chung", "evidence")):
        refs = output["evidence_refs"]
        answers.append(
            "Bằng chứng được trích dẫn: " + ", ".join(refs) if refs
            else "Kết quả hiện chưa trích dẫn bằng chứng."
        )
    return "\n".join(answers) if answers else summary(output)


def emit_message(emit: Emit, message: str) -> None:
    message_id = uuid4().hex
    emit(TextMessageStartEvent(message_id=message_id, role="assistant"))
    emit(TextMessageContentEvent(message_id=message_id, delta=message))
    emit(TextMessageEndEvent(message_id=message_id))


def emit_error(emit: Emit, code: str, message: str) -> None:
    emit(StateDeltaEvent(delta=[{"op": "replace", "path": "/status", "value": "error"}]))
    emit(RunErrorEvent(code=code, message=message))


def create_app(
    *,
    cases: dict[str, dict[str, Any]] | None = None,
    source: SourceFactory | None = None,
    trace_path: Path = ROOT / "traces" / "agui-trace.jsonl",
    solver: Solver = solve_case,
) -> Starlette:
    contracts = Contracts(ROOT / "contracts" / "schemas")
    completed: dict[str, dict] = {}
    active: set[str] = set()

    @cache
    def get_cases() -> dict[str, dict[str, Any]]:
        return cases if cases is not None else load_case_set(ROOT).cases

    def mcp_source() -> AbstractAsyncContextManager[EvidenceSource]:
        settings = Settings.load(ROOT)
        return connect_gateway(settings.mcp_endpoint, settings.team_api_key, contracts)

    async def produce(run: RunAgentInput, emit: Emit) -> None:
        ids = {"thread_id": run.thread_id, "run_id": run.run_id}
        emit(RunStartedEvent(**ids))
        previous = completed.get(run.thread_id)
        question = next(
            (m.content for m in reversed(run.messages) if m.role == "user"), "",
        )
        question = question if isinstance(question, str) else ""
        case_id = requested_case(run)
        snapshot = {"status": "running", "timeline": [], "output": None, "retries": 0}
        if case_id is None and previous is not None:
            emit(StateSnapshotEvent(snapshot=previous))
            emit_message(emit, reply(question, previous["output"]))
            emit(RunFinishedEvent(**ids))
            return

        emit(StateSnapshotEvent(snapshot=snapshot))
        if run.thread_id in active:
            emit_error(emit, "THREAD_BUSY", "Hồ sơ đang được điều tra.")
            return

        active.add(run.thread_id)
        trace = None
        stage = "CASE_LOAD"
        try:
            if case_id is None and (match := CASE_TOKEN.search(question)):
                case_id = match[0].upper()
            case = get_cases().get(case_id) if case_id else None
            if case is None:
                emit_error(emit, "UNKNOWN_CASE", "Hãy nhập mã hồ sơ hợp lệ.")
                return
            trace = ObservingTrace(trace_path, contracts, emit)
            trace.emit(case_id=case_id, event_type="case_received", actor="coordinator")
            stage = "MCP_CONNECTION"
            async with (source or mcp_source)() as evidence_source:
                gateway = ObservingGateway(evidence_source, emit)
                stage = "SOLVER_ERROR"
                output = await solver(case, gateway, trace)
                stage = "MCP_CONNECTION"
            stage = "OUTPUT_ERROR"
            contracts.validate_output(output, "AG-UI output")
            if output["case_id"] != case_id:
                raise ValueError("Mismatched case_id")
            trace.close_steps()
            trace.emit(case_id=case_id, event_type="case_finalized", actor="coordinator")
            completed[run.thread_id] = {
                "status": "done", "timeline": trace.timeline, "output": output,
                "retries": gateway.stats.retries,
            }
            emit(StateDeltaEvent(delta=[
                {"op": "replace", "path": "/output", "value": output},
                {"op": "replace", "path": "/status", "value": "done"},
            ]))
            emit_message(emit, summary(output))
        except Exception as exc:
            if trace is not None:
                trace.close_steps()
            message = {
                "CASE_LOAD": "Không thể đọc hồ sơ hoặc ghi trace.",
                "MCP_CONNECTION": "Không thể kết nối Evidence Gateway.",
                "SOLVER_ERROR": "Workflow điều tra dừng do lỗi.",
                "OUTPUT_ERROR": "Kết quả điều tra không hợp lệ.",
            }[stage]
            cause: BaseException = exc
            while isinstance(cause, BaseExceptionGroup) and len(cause.exceptions) == 1:
                cause = cause.exceptions[0]
            emit_error(emit, stage, f"{message} ({type(cause).__name__})")
        else:
            emit(RunFinishedEvent(**ids))
        finally:
            active.discard(run.thread_id)

    async def stream(run: RunAgentInput) -> AsyncIterator[bytes]:
        queue: asyncio.Queue[BaseEvent] = asyncio.Queue()
        encoder = EventEncoder()
        worker = asyncio.create_task(produce(run, queue.put_nowait))
        try:
            while True:
                event = await queue.get()
                yield encoder.encode(event).encode("utf-8")
                if isinstance(event, (RunErrorEvent, RunFinishedEvent)):
                    break
        finally:
            if not worker.done():
                worker.cancel()
            with CancelScope(shield=True), suppress(asyncio.CancelledError):
                await worker

    async def run_agent(request: Request) -> EventSourceResponse | JSONResponse:
        try:
            run = RunAgentInput.model_validate(await request.json())
        except ValueError:
            return JSONResponse({"error": "RunAgentInput không hợp lệ."}, status_code=400)
        return EventSourceResponse(stream(run), ping=0)

    async def index(_: Request) -> FileResponse:
        return FileResponse(INDEX)

    async def case_ids(_: Request) -> JSONResponse:
        try:
            return JSONResponse(sorted(get_cases()))
        except ValueError:
            return JSONResponse({"error": "Không thể đọc danh sách hồ sơ."}, status_code=503)

    return Starlette(routes=[
        Route("/", index), Route("/cases", case_ids), Route("/agent", run_agent, methods=["POST"]),
    ])


app = create_app()
