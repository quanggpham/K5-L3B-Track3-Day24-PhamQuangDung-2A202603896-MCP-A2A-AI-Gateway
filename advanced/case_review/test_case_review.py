import asyncio
import json

import pytest
from mcp import Client
from server import RESOURCE_URI, ROOT, build_server

LINKED = "ev_linked_00000000000000000"
UNLINKED = "ev_unlinked_000000000000000"


@pytest.fixture
def review_data(tmp_path):
    outputs = tmp_path / "outputs"
    outputs.mkdir()
    for case_id, refs in [("CASE_CLEAN", [LINKED]), ("CASE_GAP", [LINKED, UNLINKED])]:
        output = {
            "case_id": case_id,
            "assessment": {
                "primary_issue": "duplicate_charge",
                "case_status": "action_required",
                "confidence": 0.9,
                "private_prompt": "test redaction",
            },
            "financial_resolution": {
                "currency": "BRL",
                "recommended_refund_brl": 42.1,
                "refund_lines": [
                    {"reason_code": "DUPLICATE_CAPTURE", "amount_brl": 42.1, "entity_id": "pay-1"},
                ],
            },
            "root_cause_analysis": {
                "responsible_parties": [{"party_type": "payment_provider", "party_id": None}],
            },
            "data_conflicts": [{
                "field": "amount_brl",
                "sources": ["payment", "order"],
                "selected_source": "payment",
                "resolution_code": "PAYMENT_AUTHORITATIVE",
            }],
            "evidence_refs": refs,
        }
        (outputs / f"{case_id}.json").write_text(json.dumps(output), encoding="utf-8")

    events = [
        ("CASE_CLEAN", "case_finalized", "coordinator", [], "2026-12-10T10:30:22.30Z"),
        ("CASE_CLEAN", "tool_result_consumed", "payment-agent", [LINKED], "2026-12-10T10:30:22Z"),
        ("CASE_GAP", "tool_result_consumed", "payment-agent", [LINKED], "2026-12-10T10:30:22Z"),
        ("CASE_GAP", "tool_result_consumed", "refund-agent", [LINKED], "2026-12-10T10:30:22.34Z"),
        ("CASE_GAP", "handoff", "coordinator", [UNLINKED], "2026-12-10T10:30:22.36Z"),
        ("OTHER_CASE", "tool_result_consumed", "order-agent", [UNLINKED], "2026-12-10T10:30:23Z"),
    ]
    trace = tmp_path / "traces" / "trace.jsonl"
    trace.parent.mkdir()
    with trace.open("w", encoding="utf-8") as stream:
        for case_id, event_type, actor, refs, time in events:
            stream.write(json.dumps({
                "case_id": case_id, "actor": actor, "event_type": event_type,
                "evidence_refs": refs, "occurred_at": time, "decision_code": "TEST_DECISION",
                "attributes": {"private_prompt": "test redaction"},
            }) + "\n")
    return outputs, trace, tmp_path / "review" / "flags.jsonl"


def test_app_discovery_and_resource(review_data):
    async def check():
        async with Client(build_server(*review_data)) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            assert set(tools) == {"review_case", "flag_case", "list_cases", "list_flagged"}
            assert tools["review_case"].meta["ui"]["resourceUri"] == RESOURCE_URI
            assert tools["flag_case"].meta["ui"]["visibility"] == ["app"]
            [resource] = (await client.read_resource(RESOURCE_URI)).contents
            assert resource.mime_type == "text/html;profile=mcp-app"
            assert "ui/initialize" in resource.text
            assert "innerHTML" not in resource.text
            cases = await client.call_tool("list_cases")
            assert cases.structured_content == {"case_ids": ["CASE_CLEAN", "CASE_GAP"]}

    asyncio.run(check())


def test_review_case_links_same_case_consumers_only(review_data):
    async def check():
        async with Client(build_server(*review_data)) as client:
            clean = await client.call_tool("review_case", {"case_id": "CASE_CLEAN"})
            assert not clean.is_error
            assert "BRL 42.10" in clean.content[0].text
            data = clean.structured_content
            assert data["assessment"]["primary_issue"] == "duplicate_charge"
            assert data["refund"] == {"currency": "BRL", "recommended_refund_brl": 42.1}
            assert data["refund_lines"][0]["reason_code"] == "DUPLICATE_CAPTURE"
            assert data["responsible_parties"][0]["party_type"] == "payment_provider"
            assert data["data_conflicts"][0]["selected_source"] == "payment"
            assert data["timeline"][0] == {
                "actor": "payment-agent", "event_type": "tool_result_consumed",
                "decision_code": "TEST_DECISION", "occurred_at": "2026-12-10T10:30:22Z",
            }
            assert data["timeline"][1]["event_type"] == "case_finalized"
            assert "private_prompt" not in json.dumps(data)
            assert data["evidence_refs"] == [{
                "evidence_ref": LINKED, "consumed_by": ["payment-agent"], "status": "linked",
            }]

            gap = await client.call_tool("review_case", {"case_id": "CASE_GAP"})
            assert not gap.is_error
            links = gap.structured_content["evidence_refs"]
            assert links[0]["consumed_by"] == ["payment-agent", "refund-agent"]
            assert links[1] == {
                "evidence_ref": UNLINKED, "consumed_by": [], "status": "unlinked",
            }

    asyncio.run(check())


@pytest.mark.parametrize("case_id", ["../secrets", "case_lowercase", "CASE_CLEAN\n"])
def test_invalid_case_id_is_rejected(review_data, case_id):
    async def check():
        async with Client(build_server(*review_data)) as client:
            reviewed = await client.call_tool("review_case", {"case_id": case_id})
            flagged = await client.call_tool("flag_case", {
                "case_id": case_id, "reason_code": "NEEDS_REVIEW",
            })
            for response in (reviewed, flagged):
                assert response.is_error
                assert "Invalid case_id" in response.content[0].text
            assert not review_data[2].exists()

    asyncio.run(check())


def test_flag_is_idempotent_and_does_not_change_outputs(review_data):
    outputs, trace, flags = review_data
    before = {path.name: path.read_bytes() for path in outputs.iterdir()}
    trace_before = trace.read_bytes()
    args = {"case_id": "CASE_CLEAN", "reason_code": "NEEDS_REVIEW"}

    async def check():
        async with Client(build_server(*review_data)) as client:
            empty = await client.call_tool("list_flagged")
            assert empty.structured_content == {"flags": []}
            first, second = await asyncio.gather(
                client.call_tool("flag_case", args), client.call_tool("flag_case", args),
            )
            assert not first.is_error and not second.is_error
            assert {first.structured_content["created"], second.structured_content["created"]} == {
                True, False,
            }
            invalid = await client.call_tool("flag_case", {**args, "reason_code": "lowercase"})
            assert invalid.is_error
            assert "Invalid reason_code" in invalid.content[0].text
            listed = await client.call_tool("list_flagged")
            [line] = flags.read_text(encoding="utf-8").splitlines()
            assert listed.structured_content == {"flags": [json.loads(line)]}
            assert all(json.loads(line)[key] == value for key, value in args.items())

    asyncio.run(check())
    assert before == {path.name: path.read_bytes() for path in outputs.iterdir()}
    assert trace_before == trace.read_bytes()


def test_review_real_case(tmp_path):
    case_id = "L3A_MOCK_022"
    outputs = ROOT / "outputs"
    if not (outputs / f"{case_id}.json").is_file():
        pytest.skip("Saved output for L3A_MOCK_022 is unavailable")
    expected = json.loads((outputs / f"{case_id}.json").read_text(encoding="utf-8"))

    async def check():
        server = build_server(outputs, ROOT / "traces/trace.jsonl", tmp_path / "flags.jsonl")
        async with Client(server) as client:
            response = await client.call_tool("review_case", {"case_id": case_id})
            assert not response.is_error
            data = response.structured_content
            assert data["assessment"] == expected["assessment"]
            assert data["refund"]["recommended_refund_brl"] == (
                expected["financial_resolution"]["recommended_refund_brl"]
            )
            refs = [ref["evidence_ref"] for ref in data["evidence_refs"]]
            assert refs == expected["evidence_refs"]

    asyncio.run(check())
