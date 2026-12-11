"""Read saved Day 24 results and expose them to an MCP Apps review view."""

import argparse
import json
import os
import re
from collections import defaultdict
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock

from mcp.server import MCPServer
from mcp.server.apps import Apps
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, TextContent
from starlette.requests import Request
from starlette.responses import FileResponse

from student_agent.cases import CASE_ID_PATTERN

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
RESOURCE_URI = "ui://case-review/review.html"
REASON_CODE_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{2,79}$")


def read_jsonl(path: Path) -> Iterator[dict]:
    try:
        stream = path.open(encoding="utf-8")
    except FileNotFoundError:
        return
    with stream:
        for line in stream:
            if line.strip():
                yield json.loads(line)


def select_fields(item: dict, *fields: str) -> dict:
    return {field: item.get(field) for field in fields}


def result(message: str, data: dict) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=message)],
        structured_content=data,
    )


def build_server(
    outputs_dir: Path | None = None,
    traces_file: Path | None = None,
    flags_file: Path | None = None,
) -> MCPServer:
    outputs_dir = outputs_dir or Path(os.getenv("CASE_REVIEW_OUTPUTS_DIR", ROOT / "outputs"))
    traces_file = traces_file or Path(
        os.getenv("CASE_REVIEW_TRACES_FILE", ROOT / "traces/trace.jsonl")
    )
    flags_file = flags_file or Path(
        os.getenv("CASE_REVIEW_FLAGS_FILE", ROOT / "review/flags.jsonl")
    )
    flags_lock = Lock()
    apps = Apps()
    apps.add_html_resource(RESOURCE_URI, (HERE / "review.html").read_text(encoding="utf-8"))

    def output_path(case_id: str) -> Path:
        if not CASE_ID_PATTERN.fullmatch(case_id):
            raise ToolError("Invalid case_id")
        path = outputs_dir.resolve() / f"{case_id}.json"
        if path.resolve() != path or not path.is_file():
            raise ToolError(f"No output found for {case_id}")
        return path

    def flag_path() -> Path:
        path = flags_file.resolve()
        if path.is_relative_to(outputs_dir.resolve()) or path == traces_file.resolve():
            raise ToolError("Flags must be stored outside case output and trace data")
        return path

    @apps.tool(resource_uri=RESOURCE_URI)
    def review_case(case_id: str) -> CallToolResult:
        """Review a saved case, its trace timeline and evidence consumers."""
        output = json.loads(output_path(case_id).read_text(encoding="utf-8"))
        events = []
        consumers = defaultdict(set)
        for event in read_jsonl(traces_file):
            if event["case_id"] != case_id:
                continue
            events.append(
                select_fields(event, "actor", "event_type", "decision_code", "occurred_at")
            )
            if event["event_type"] == "tool_result_consumed":
                for ref in event.get("evidence_refs", []):
                    consumers[ref].add(event["actor"])
        events.sort(key=lambda event: datetime.fromisoformat(event["occurred_at"]))

        evidence = [
            {
                "evidence_ref": ref,
                "consumed_by": sorted(consumers[ref]),
                "status": "linked" if consumers[ref] else "unlinked",
            }
            for ref in output["evidence_refs"]
        ]
        assessment = select_fields(
            output["assessment"], "primary_issue", "case_status", "confidence"
        )
        financial = output["financial_resolution"]
        refund = select_fields(financial, "currency", "recommended_refund_brl")
        data = {
            "case_id": case_id,
            "assessment": assessment,
            "refund": refund,
            "refund_lines": [
                select_fields(line, "reason_code", "amount_brl", "entity_id")
                for line in financial["refund_lines"]
            ],
            "responsible_parties": [
                select_fields(party, "party_type", "party_id")
                for party in output["root_cause_analysis"]["responsible_parties"]
            ],
            "data_conflicts": [
                select_fields(conflict, "field", "sources", "selected_source", "resolution_code")
                for conflict in output["data_conflicts"]
            ],
            "timeline": events,
            "evidence_refs": evidence,
        }
        unlinked = sum(ref["status"] == "unlinked" for ref in evidence)
        return result(
            f'{case_id}: {assessment["primary_issue"]} ({assessment["case_status"]}, '
            f'confidence {assessment["confidence"]:.0%}). '
            f'Recommended refund: {refund["currency"]} {refund["recommended_refund_brl"]:.2f}. '
            f'{len(data["data_conflicts"])} data conflicts, {len(events)} trace events, '
            f"{len(evidence)} evidence refs ({unlinked} unlinked).",
            data,
        )

    @apps.tool(resource_uri=RESOURCE_URI, visibility=["app"])
    def flag_case(case_id: str, reason_code: str) -> CallToolResult:
        """Flag an existing case for human follow-up. Repeated flags are ignored."""
        if not REASON_CODE_PATTERN.fullmatch(reason_code):
            raise ToolError("Invalid reason_code")
        output_path(case_id)
        path = flag_path()
        key = {"case_id": case_id, "reason_code": reason_code}
        with flags_lock:
            for saved in read_jsonl(path):
                if select_fields(saved, *key) == key:
                    return result(
                        f"{case_id} already flagged for {reason_code}.",
                        {**key, "flagged_at": saved["flagged_at"], "created": False},
                    )
            flag = {**key, "flagged_at": datetime.now(UTC).isoformat()}
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(flag) + "\n")
        return result(f"{case_id} flagged for {reason_code}.", {**flag, "created": True})

    server = MCPServer("case-review", extensions=[apps])

    @server.tool()
    def list_cases() -> CallToolResult:
        """List case IDs with saved outputs."""
        directory = outputs_dir.resolve()
        cases = sorted(
            path.stem for path in directory.glob("*.json")
            if CASE_ID_PATTERN.fullmatch(path.stem)
            and path.resolve() == path
            and path.is_file()
        )
        return result(", ".join(cases) or "No saved cases.", {"case_ids": cases})

    @server.tool()
    def list_flagged() -> CallToolResult:
        """List cases flagged for human follow-up and their reasons."""
        with flags_lock:
            flags = [
                select_fields(flag, "case_id", "reason_code", "flagged_at")
                for flag in read_jsonl(flag_path())
            ]
        summary = ", ".join(f'{flag["case_id"]} ({flag["reason_code"]})' for flag in flags)
        return result(summary or "No flagged cases.", {"flags": flags})

    @server.custom_route("/", methods=["GET"])
    async def demo_host(request: Request) -> FileResponse:
        return FileResponse(HERE / "demo_host.html", media_type="text/html")

    return server


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--http", action="store_true", help="Serve MCP and the demo over HTTP")
    parser.add_argument("--port", type=int, default=8002)
    args = parser.parse_args()
    server = build_server()
    if args.http:
        import uvicorn

        app = server.streamable_http_app(json_response=True, stateless_http=True)
        uvicorn.run(app, host="127.0.0.1", port=args.port)
    else:
        server.run()


if __name__ == "__main__":
    main()
