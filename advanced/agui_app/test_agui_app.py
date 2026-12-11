import asyncio
import json
from collections import Counter, defaultdict
from contextlib import asynccontextmanager
from itertools import count

import httpx2
import pytest

from student_agent.contracts import Contracts

from .app import ROOT, create_app

CASE = "L3A_MOCK_022"
ORDER_ID = "private-order-identifier"
REF = "ev_" + "e" * 20
PRIVATE = "private customer record"


class FakeEvidence:
    requests = 0

    async def list_tools(self):
        return ["get_order"]

    async def call(self, tool_name, *, case_id, **arguments):
        self.requests += 1
        assert tool_name == "get_order"
        assert case_id == CASE and arguments == {"order_id": ORDER_ID}
        if self.requests == 1:
            raise RuntimeError("503 service unavailable")
        evidence = {
            "schema_version": "day24-mcp-evidence-v1",
            "evidence_ref": REF,
            "result_hash": "sha256:" + "a" * 64,
            "domain": "order",
            "data": {"found": False, "customer_record": PRIVATE},
        }
        Contracts(ROOT / "contracts" / "schemas").validate_evidence(evidence, "fixture")
        return evidence


@pytest.fixture
def demo(tmp_path):
    evidence = FakeEvidence()
    trace = tmp_path / "agui-trace.jsonl"

    @asynccontextmanager
    async def source():
        yield evidence

    def app(**overrides):
        return create_app(
            cases={CASE: {"case_id": CASE, "referenced_order_ids": [ORDER_ID]}},
            source=source, trace_path=trace, **overrides,
        )

    return app, evidence, trace


def client(app):
    return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://test")


RUN_IDS = count(1)


async def run(http, question, *, thread_id="thread-1", state=None, props=None):
    run_id = f"run-{next(RUN_IDS)}"
    request = {
        "threadId": thread_id, "runId": run_id,
        "messages": [{"id": "user-1", "role": "user", "content": question}],
        "state": state or {}, "forwardedProps": props or {}, "context": [], "tools": [],
    }
    async with asyncio.timeout(5):
        response = await http.post("/agent", json=request)
    assert response.is_success, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    lines = response.text.splitlines()
    events = [json.loads(line[6:]) for line in lines if line.startswith("data: ")]
    assert events[0] == {"type": "RUN_STARTED", "threadId": thread_id, "runId": run_id}
    assert events[1]["type"] == "STATE_SNAPSHOT"
    assert events[-1]["type"] in {"RUN_FINISHED", "RUN_ERROR"}
    assert sum(e["type"] in {"RUN_FINISHED", "RUN_ERROR"} for e in events) == 1
    return events


def apply_state(events):
    state = events[1]["snapshot"]
    for event in events:
        if event["type"] != "STATE_DELTA":
            continue
        for patch in event["delta"]:
            if patch["op"] == "add" and patch["path"] == "/timeline/-":
                state["timeline"].append(patch["value"])
            else:
                assert patch["op"] == "replace"
                key = patch["path"][1:]
                assert key in state
                state[key] = patch["value"]
    return state


def check_sequence(events):
    active_steps = Counter()
    messages = defaultdict(list)
    calls = defaultdict(list)
    for event in events:
        kind = event["type"]
        if kind.startswith("TOOL_CALL_"):
            calls[event["toolCallId"]].append(kind)
        elif kind.startswith("TEXT_MESSAGE_"):
            messages[event["messageId"]].append(kind)
        elif kind == "STEP_STARTED":
            active_steps[event["stepName"]] += 1
        elif kind == "STEP_FINISHED":
            active_steps[event["stepName"]] -= 1
            assert active_steps[event["stepName"]] >= 0
    assert not any(active_steps.values())
    for kinds in messages.values():
        assert kinds[0] == "TEXT_MESSAGE_START" and kinds[-1] == "TEXT_MESSAGE_END"
        assert kinds[1:-1] and set(kinds[1:-1]) == {"TEXT_MESSAGE_CONTENT"}
    for kinds in calls.values():
        assert kinds == ["TOOL_CALL_START", "TOOL_CALL_ARGS", "TOOL_CALL_END", "TOOL_CALL_RESULT"]


@pytest.mark.parametrize("selection", ["state", "forwardedProps", "message"])
def test_investigation_stream(demo, selection):
    make_app, evidence, trace = demo

    async def exercise():
        async with client(make_app()) as http:
            assert (await http.get("/cases")).json() == [CASE]
            assert "Timeline điều tra" in (await http.get("/")).text
            return await run(
                http, f"Điều tra {CASE.lower()}" if selection == "message" else "Điều tra",
                state={"case_id": CASE} if selection == "state" else {},
                props={"case_id": CASE} if selection == "forwardedProps" else {},
            )

    events = asyncio.run(exercise())
    assert events[1]["snapshot"] == {
        "status": "running", "timeline": [], "output": None, "retries": 0,
    }
    assert events[-1]["type"] == "RUN_FINISHED"
    check_sequence(events)
    assert {"STEP_STARTED", "TEXT_MESSAGE_CONTENT", "TOOL_CALL_RESULT"} <= {
        event["type"] for event in events
    }
    assert PRIVATE not in json.dumps(events) and ORDER_ID not in json.dumps(events)
    result = next(e for e in events if e["type"] == "TOOL_CALL_RESULT")
    assert json.loads(result["content"]) == {"evidence_ref": REF, "domain": "order", "found": False}
    retry = next(e for e in events if e.get("delta") == [
        {"op": "replace", "path": "/retries", "value": 1},
    ])
    assert events.index(retry) < events.index(result)
    assert evidence.requests == 2

    state = apply_state(events)
    assert state["status"] == "done" and state["output"]["case_id"] == CASE
    assert state["retries"] == 1
    kinds = [event["event_type"] for event in state["timeline"]]
    assert kinds[0] == "case_received" and kinds[-1] == "case_finalized"
    assert {"task_assigned", "handoff", "verification_completed"} <= set(kinds)
    assert state["timeline"] == [json.loads(line) for line in trace.read_text().splitlines()]


def test_follow_up_uses_saved_output(demo):
    make_app, evidence, _ = demo

    async def exercise():
        async with client(make_app()) as http:
            await run(http, "Điều tra", state={"case_id": CASE})
            questions = {
                "hoàn bao nhiêu?": "0.00 BRL",
                "ai chịu trách nhiệm?": "unknown",
                f"bằng chứng nào cho {CASE}?": REF,
            }
            for question, expected in questions.items():
                events = await run(http, question)
                check_sequence(events)
                assert events[-1]["type"] == "RUN_FINISHED"
                assert apply_state(events)["output"]["case_id"] == CASE
                assert not any(event["type"].startswith("TOOL_CALL_") for event in events)
                content = next(e["delta"] for e in events if e["type"] == "TEXT_MESSAGE_CONTENT")
                assert expected in content
            other_thread = await run(http, "hoàn bao nhiêu?", thread_id="thread-2")
            assert other_thread[-1]["type"] == "RUN_ERROR"

    asyncio.run(exercise())
    assert evidence.requests == 2


@pytest.mark.parametrize("error", [NotImplementedError, RuntimeError])
def test_solver_error_ends_stream(demo, error):
    make_app, _, _ = demo

    async def failing_solver(case, gateway, trace):
        trace.emit(
            case_id=case["case_id"], event_type="task_assigned",
            actor="coordinator", target="order-agent",
        )
        raise error(PRIVATE)

    async def exercise():
        async with client(make_app(solver=failing_solver)) as http:
            return await run(http, "Điều tra", state={"case_id": CASE})

    events = asyncio.run(exercise())
    assert events[-1]["type"] == "RUN_ERROR"
    assert events[-1]["code"] == "SOLVER_ERROR" and error.__name__ in events[-1]["message"]
    assert PRIVATE not in json.dumps(events)
    check_sequence(events)
    state = apply_state(events)
    assert state["status"] == "error" and state["output"] is None
