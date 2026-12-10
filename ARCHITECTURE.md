# Architecture Record · Day 24 · Track 3

Tài liệu mô tả kiến trúc thực tế của hệ thống multi-agent điều tra khiếu nại trong `src/student_agent/`. Mọi chi tiết đều đối chiếu trực tiếp với mã nguồn; không chứa prompt, chain-of-thought hay API key.

## 1. System overview

Luồng xử lý từ file khiếu nại `inputs/<case_id>.json` qua CLI (`src/student_agent/cli.py`), điều phối viên và các specialist agent (`src/student_agent/workflow.py`), lớp gateway chịu lỗi (`src/student_agent/resilience.py`, `src/student_agent/mcp_gateway.py`), bộ kiểm tra chéo (`_verify_output`) đến đầu ra `outputs/<case_id>.json`, `traces/trace.jsonl` và `results/runs.csv`:

```mermaid
flowchart TB
    IN[/"inputs/&lt;case_id&gt;.json"/] --> CLI["cli.py::_run()<br/>tuần tự 100 case · case_received"]
    CLI --> COORD["coordinator<br/>workflow.py::solve_case()"]

    subgraph AGENTS["Specialist agents (workflow.py)"]
        direction LR
        ORD["order-agent<br/>_run_order_agent"]
        REF["refund-agent<br/>_run_refund_agent"]
        PAY["payment-agent<br/>_run_payment_agent"]
        SHIP["shipment-agent<br/>_run_shipment_agent"]
        POL["policy-agent<br/>_run_policy_agent"]
    end

    COORD -- "task_assigned" --> AGENTS
    AGENTS -- "handoff (dataclass)" --> COORD
    AGENTS -- "try_call()" --> RG["ResilientGateway (resilience.py)<br/>idempotency · retry · timeout"]
    RG --> MCP["EvidenceGateway (mcp_gateway.py)<br/>validate mcp-evidence-response-v1"]
    MCP -- "HTTP + Bearer MCP_API_KEY" --> SRV["MCP Evidence Gateway<br/>day24 mock-server"]

    COORD --> VER["verifier<br/>_verify_output()"]
    VER -- "verification_completed" --> TRACE[/"traces/trace.jsonl"/]
    AGENTS -- "tool_result_consumed / policy_decided" --> TRACE
    VER --> VALID["cli.py: validate_output + forget_case<br/>case_finalized"]
    VALID --> OUT[/"outputs/&lt;case_id&gt;.json"/]
    CLI --> CSV[/"results/runs.csv"/]
```

**Thứ tự ưu tiên phân loại thực tế trong `solve_case` (`src/student_agent/workflow.py`)**:

1. **Order not found / lỗi tra cứu đơn (`_run_order_agent`)**: nếu thiếu `referenced_order_ids`, lỗi gọi tool, hoặc `order_data.get("found", True)` là `False` -> dừng sớm, trả `insufficient_evidence` (`ORDER_NOT_FOUND` hoặc `TOOL_<KIND>`), trích dẫn `order_ref` (bằng chứng vắng mặt khi `found=False`).
2. **Đơn `canceled` / `unavailable`**:
   - Kiểm tra **refund trước** (`_run_refund_agent`): nếu `refunds` không rỗng -> `_finalize_refund_case` (`_run_payment_agent(need_items=False)` + `_classify_refund_case` ưu tiên `refund_failed` trước `refund_pending` + `_run_policy_agent("refund_sla")`).
   - Nếu `refunds` rỗng -> gọi `_run_payment_agent(need_items=True)` -> `_classify_payment_case` phân loại `canceled_order_paid` / `unavailable_order_paid` (khi `captured_total > 0`) trước các nhánh payment khác -> `_run_policy_agent("refund")`.
3. **Đơn trạng thái khác (ví dụ `delivered`)**:
   - Kiểm tra **payment trước** (`_run_payment_agent(need_items=True)` -> `_classify_payment_case`): lần lượt `duplicate_charge` (`_find_duplicate_captures`) -> `payment_mismatch` (`captured_total - items_total > 0.01`) -> `valid_split_payment` (`len(captured) > 1` và `|captured_total - items_total| <= 0.01`) -> `_run_policy_agent("payments")`.
   - Nếu không có bất thường thanh toán -> kiểm tra **refund** (`_run_refund_agent`): nếu `refunds` không rỗng -> `_finalize_refund_case` (tái sử dụng `pay_res` đã có).
   - Nếu không có refund -> kiểm tra **shipment** (`_run_shipment_agent` -> `_classify_delivery_case`): đối chiếu `order.order_delivered_customer_date` với `shipment.delivered_at` để phát hiện `data_conflicts` (ưu tiên `shipment`); so ngày lịch `delivered_at.date() <= estimated_delivery_date.date()` -> `unsupported_claim`; nếu trễ ngày lịch, so đầy đủ ngày+giờ `handed_to_carrier_at > max(shipping_limit_date)` -> `late_delivery_seller`, ngược lại -> `late_delivery_logistics`; gọi `_run_policy_agent("late_delivery")` và gọi thêm `_run_policy_agent("data_sources")` nếu có `data_conflicts`.
4. **Verifier (`_verify_output`)**: kiểm tra chéo các bất biến trên bản nháp trước khi trả về CLI.

## 2. Agent ownership

| Actor | Input | Trách nhiệm | Output/handoff |
| --- | --- | --- | --- |
| `coordinator` (`solve_case`, `workflow.py`) | `case` (`case_id`, `received_at`, `customer_id`, `referenced_order_ids`, `customer_message`) và dataclass kết quả từ các specialist | Điều phối tuần tự theo `order_status` và kết quả từng bước; gọi `_classify_refund_case`, `_classify_payment_case`, `_classify_delivery_case`; ghép draft qua `_assemble_output` / `_degraded_output`; chuyển cho `verifier`. **Không gọi MCP tool.** | Emit `task_assigned` cho từng specialist (`cli.py` emit `case_received` và `case_finalized`); trả dict output sau xác minh cho CLI. |
| `order-agent` (`_run_order_agent`, `workflow.py`) | `case_id`, `order_id` (`referenced_order_ids[0]`) | Gọi `get_order`; dừng sớm nếu `found=False`; hoãn `get_order_items` khi `order_status == "canceled"` (tránh trích evidence item thừa cho case refund); với trạng thái khác gọi `get_order_items` và tính `items_total`, `freight_total`, `item_ids`, `seller_ids` qua `_extract_item_metrics`. **Tool được gọi: `get_order`, `get_order_items`.** | Trả `_OrderResult`; emit `tool_result_consumed` và `handoff` (`ORDER_FOUND`, `ORDER_FOUND_CANCELED`, `ORDER_NOT_FOUND`, `MISSING_ORDER_ID`, hoặc `TOOL_<KIND>`). |
| `refund-agent` (`_run_refund_agent`, `workflow.py`) | `case_id`, `order_id` | Truy vấn danh sách bản ghi hoàn tiền để phát hiện hoàn tiền lỗi hoặc đang chờ xử lý. **Tool được gọi: `get_refunds`.** | Trả `_RefundResult`; emit `tool_result_consumed` và `handoff` (`REFUNDS_FOUND`, `NO_REFUNDS_FOUND`, hoặc `TOOL_<KIND>`). |
| `payment-agent` (`_run_payment_agent`, `workflow.py`) | `case_id`, `order_id`, cờ `need_items: bool` | Gọi `get_payments`, lọc các bản ghi `status == "captured"`, tính `captured_total` và trích `payment_references`; khi `need_items=True` gọi thêm `get_order_items` (tận dụng cache gateway nếu đã gọi) để tính `items_total`, `item_ids`, `seller_ids`. **Tool được gọi: `get_payments`, `get_order_items` (khi `need_items=True`).** | Trả `_PaymentResult`; emit `tool_result_consumed` và `handoff` (`PAYMENTS_ANALYZED` hoặc `TOOL_<KIND>`). |
| `shipment-agent` (`_run_shipment_agent`, `workflow.py`) | `case_id`, `order_id` | Gọi `get_shipment`; nếu có vận đơn thì gọi thêm `get_order_items` (qua cache gateway) để lấy `shipping_limit_date`, `freight_total`, `item_ids`, `seller_ids`, `shipment_ids`. **Tool được gọi: `get_shipment`, `get_order_items`.** | Trả `_ShipmentResult`; emit `tool_result_consumed` và `handoff` (`SHIPMENT_ANALYZED`, `SHIPMENT_NOT_FOUND`, hoặc `TOOL_<KIND>`). |
| `policy-agent` (`_run_policy_agent`, `workflow.py`) | `case_id`, `topic` (`refund`, `refund_sla`, `payments`, `late_delivery`, `data_sources`) | Truy vấn chính sách nghiệp vụ chính thức theo đúng chủ đề cần chứng minh cho kết luận. **Tool được gọi: `get_policy`.** | Trả `_PolicyResult`; emit `tool_result_consumed`, `policy_decided` (`POLICY_<TOPIC>`), và `handoff` (`POLICY_<TOPIC>_APPLIED` hoặc `TOOL_<KIND>`). |
| `verifier` (`_verify_output`, `workflow.py`) | `case_id`, bản nháp `draft`, `ts.consumed_refs`, `expected_freight_brl` (khi `late_delivery_*`) | Kiểm tra chéo 12 bất biến về confidence, tổng tiền, trạng thái/hành động, quyền sở hữu evidence, trách nhiệm seller/logistics, giao trễ và `data_conflicts`; hạ cấp nếu có sai lệch. **Không gọi MCP tool.** | Emit `verification_completed` (`PASS` hoặc `DOWNGRADED_<FAILURE>`); trả output cuối cùng (bản gốc hoặc bản hạ cấp). |

Các tool còn lại trên MCP server (`get_customer`, `get_seller`, `get_product`) **không được agent nào gọi** trong `workflow.py` nhằm giữ phạm vi truy vấn tối thiểu và tránh làm giảm độ chính xác của `evidence_refs`.

## 3. Giao tiếp giữa các agent

- **Message envelope thực tế** (`_TraceSession` trong `workflow.py` và `TraceWriter.emit` trong `trace.py`, được validate ngay theo `contracts/schemas/trace-event-v1.schema.json`):
  - **Giao việc (`task_assigned`)**: `actor="coordinator"`, `target="<agent>"`, `decision_code` thuộc tập `LOOKUP_ORDER`, `CHECK_REFUNDS`, `CHECK_PAYMENTS`, `CHECK_SHIPMENT`, `CHECK_POLICY_<TOPIC>`. Dữ liệu truyền trực tiếp qua tham số hàm (`case_id`, `order_id` hoặc `topic`, `gateway`, `ts`).
  - **Bàn giao (`handoff`)**: `actor="<agent>"`, `target="coordinator"`, `decision_code` (`ORDER_FOUND`, `ORDER_FOUND_CANCELED`, `ORDER_NOT_FOUND`, `MISSING_ORDER_ID`, `REFUNDS_FOUND`, `NO_REFUNDS_FOUND`, `PAYMENTS_ANALYZED`, `SHIPMENT_ANALYZED`, `SHIPMENT_NOT_FOUND`, `POLICY_<TOPIC>_APPLIED`, hoặc `TOOL_<ERROR_KIND>`). Dữ liệu kết quả trả về qua các dataclass định kiểu rõ ràng (`_OrderResult`, `_RefundResult`, `_PaymentResult`, `_ShipmentResult`, `_PolicyResult`).
  - **Sự kiện bổ trợ**: `tool_result_consumed` (`actor`, `tool_name`, `evidence_refs=[ref]`), `policy_decided` (`actor="policy-agent"`, `decision_code`, `evidence_refs=[ref]`), `verification_completed` (`actor="verifier"`, `decision_code`, `evidence_refs[:20]`). Không ghi prompt hay chain-of-thought vào trace.
- **Correlation theo `case_id`**: mọi sự kiện trace đều mang `case_id` cùng `event_id` (`evt_...`) và `occurred_at` (UTC `Z`); mọi lệnh gọi MCP đều truyền `case_id` và đưa `case_id` vào `idempotency_key(case_id, tool_name, arguments)` (`resilience.py`).
- **Điều kiện handoff**: mỗi specialist thực hiện đúng 1 lần `handoff` về `coordinator` ngay khi hoàn tất truy vấn hoặc gặp lỗi `try_call` / thiếu dữ liệu (`found=False`, thiếu `order_id`). Coordinator kiểm tra `ok` / `found` trên dataclass kết quả để quyết định đi tiếp nhánh kế tiếp hay hạ cấp bằng `_degraded_output`.
- **Cách tránh vòng lặp**: `solve_case` thực thi hoàn toàn tuyến tính, không có đệ quy, không có vòng lặp gọi lại specialist và các specialist không gọi chéo nhau. Trong mỗi case: `order-agent`, `refund-agent`, `payment-agent`, `shipment-agent` mỗi agent chạy **tối đa 1 lần** (khi nhánh đơn khác có refund, `_finalize_refund_case` dùng lại `pay_res` đã có và không gọi lại `_run_payment_agent`). `policy-agent` chạy tối đa 1 lần cho policy chính của vấn đề và thêm tối đa 1 lần cho `topic="data_sources"` khi có `data_conflicts` (tối đa 2 lần với 2 topic khác nhau).
- **Timeout thực tế**: không đặt timeout riêng cho từng agent. Timeout được áp ở tầng gọi MCP: `RetryPolicy.call_timeout = 60.0` giây cho mỗi lần gọi server (`asyncio.wait_for` trong `ResilientGateway._call_with_retry`, `resilience.py`) và `httpx2.Timeout(300.0, connect=30.0, write=30.0, pool=30.0)` ở tầng HTTP (`connect_gateway`, `mcp_gateway.py`).

## 4. Evidence lifecycle

1. **Validate MCP response**: `EvidenceGateway.call` (`src/student_agent/mcp_gateway.py`) gửi `tools/call` kèm `case_id`, kiểm tra cờ `is_error`/`isError`, trích `structuredContent`/`structured_content` (hoặc parse JSON nếu trả về đúng 1 text block), sau đó gọi `self._contracts.validate_evidence(evidence, ...)` (`src/student_agent/contracts.py`) đối chiếu `mcp-evidence-response-v1.schema.json`. Response sai schema hoặc JSON hỏng sẽ ném `ContractError`/`ValueError` và được `resilience.py` phân loại là `ErrorKind.INVALID_RESPONSE`.
2. **Idempotency và cô lập giữa các case**: `ResilientGateway.call` (`resilience.py`) tính `idempotency_key(case_id, tool_name, arguments)` bằng SHA-256 có chứa `case_id`, lưu kết quả trong `self._results` và gộp các lời gọi song song qua `self._inflight`, trả về `copy.deepcopy`. Khi kết thúc mỗi case, khối `finally` trong `cli.py::_run` gọi `gateway.forget_case(case_id)` để xoá toàn bộ cache gắn với `case_id` đó, đảm bảo evidence không bao giờ bị tái sử dụng giữa các case.
3. **Lưu `evidence_ref` và emit `tool_result_consumed`**: mỗi case khởi tạo một `_TraceSession` (`workflow.py`) với `consumed_refs: list[str]` và `_seen_refs: set[str]`. Mỗi khi specialist nhận và dùng evidence từ gateway, `ts.consume(actor, tool_name, evidence)` lưu `evidence["evidence_ref"]` vào `consumed_refs` (chống trùng) và gọi `trace.emit(..., event_type="tool_result_consumed", actor=actor, tool_name=tool_name, evidence_refs=[ref])`.
4. **Mapping vào `output.evidence_refs` theo nguyên tắc tối giản**:
   - `_assemble_output` loại trùng và giới hạn tối đa 30 ref (`_unique(cited_refs)[:30]`).
   - Chỉ trích dẫn evidence hỗ trợ trực tiếp cho kết luận: đơn `canceled` hoãn `get_order_items` cho đến khi xác nhận không có refund; nhánh giao hàng (`solve_case`, dòng 1197–1199) chỉ đưa `order`, `items`, `shipment` và `policy` vào `delivery_refs` (không trích dẫn `get_payments` hay `get_refunds` đã kiểm tra trước đó nhưng không có bất thường).
   - `_verify_output` kiểm tra mọi phần tử trong `output.evidence_refs` phải không trùng và đều tồn tại trong `ts.consumed_refs` trước khi chốt output.

## 5. Failure policy

Trong `workflow.py`, mọi specialist đều gọi `gateway.try_call(...)` (`resilience.py`) thay vì `gateway.call(...)`, nên lỗi gateway được bắt nội bộ thành `ToolOutcome(ok=False, error_kind=...)` để agent tự `handoff` và coordinator hạ cấp kết luận qua `_degraded_output` -> `_verify_output` (vẫn giữ các `evidence_ref` đã lấy được trước đó). Bộ đếm `fallback_cases` của CLI (`cli.py`, ghi vào `results/runs.csv`) **chỉ đếm các `GatewayError` thoát ra ngoài `solve_case`** (và xử lý bằng `fallback.py`); vì `solve_case` dùng `try_call`, lỗi gateway được hạ cấp bên trong workflow nên cần theo dõi song song cột `failures` trong `runs.csv` và các output có `primary_issue == "insufficient_evidence"`.

| Failure | Retry? | Fallback | Trace event/code |
| --- | --- | --- | --- |
| MCP timeout / 5xx / 429 | Có: `RetryPolicy` (`resilience.py`), tối đa 3 lần (`max_attempts=3`), exponential backoff (`base_delay=0.5s`, `max_delay=8.0s`) + `jitter=0.25`, `call_timeout=60.0s` | Hết retry: `try_call` trả `ToolOutcome(ok=False, error_kind=TRANSIENT)`, coordinator hạ cấp `insufficient_evidence` / `needs_investigation` (`confidence=0.2`, hoàn `0 BRL`, giữ ref đã nhận). Nếu `GatewayError` thoát ra CLI: `fallback.py` ghi `insufficient_evidence` và tăng `fallback_cases`. | Trong workflow: `handoff` (`TOOL_TRANSIENT`), `verification_completed` (`PASS` cho output hạ cấp). Fallback ở CLI: `verification_completed`, `FALLBACK_TOOL_TRANSIENT`. |
| Not found | Không: `PERMANENT_KINDS` (`NOT_FOUND`, `INVALID_REQUEST`) không retry và được cache âm trong `ResilientGateway._results` theo `idempotency_key`. Lưu ý: trên mock server, đơn/vận đơn không tồn tại thường trả evidence hợp lệ với `data.found=false` thay vì lỗi 404. | Nếu lỗi `ErrorKind.NOT_FOUND` qua `try_call`: hạ cấp `insufficient_evidence` (`cause_code=TOOL_NOT_FOUND`). Nếu `get_order` trả `data.found=false`: dừng sớm, hạ cấp `insufficient_evidence` (`cause_code=ORDER_NOT_FOUND`), trích dẫn chính `order_ref`. Nếu thoát ra CLI: `fallback.py`. | Trong workflow: `handoff` (`TOOL_NOT_FOUND` hoặc `ORDER_NOT_FOUND` / `SHIPMENT_NOT_FOUND`), `verification_completed` (`PASS`). Fallback ở CLI: `verification_completed`, `FALLBACK_TOOL_NOT_FOUND`. |
| Response sai evidence contract | Không (`ContractError`/`ValueError` phân loại thành `ErrorKind.INVALID_RESPONSE`, không retry, không cache âm) | Không dùng dữ liệu hỏng; `try_call` trả `ok=False`, coordinator hạ cấp `insufficient_evidence` (`cause_code=TOOL_INVALID_RESPONSE`). Nếu thoát ra CLI: `fallback.py`. | Trong workflow: `handoff` (`TOOL_INVALID_RESPONSE`), `verification_completed` (`PASS`). Fallback ở CLI: `verification_completed`, `FALLBACK_TOOL_INVALID_RESPONSE`. |
| LLM lỗi / timeout / JSON hỏng | Không áp dụng trong `workflow.py` hiện tại (hệ thống chạy hoàn toàn rule-based, không gọi LLM; hạ tầng `llm_gateway.py` có sẵn failover provider + circuit breaker nếu tích hợp sau này) | Rule-based mặc định, không phụ thuộc LLM | Không phát sinh sự kiện LLM; không trace prompt hay chain-of-thought |
| Source conflict | Không (sai lệch dữ liệu giữa `order.order_delivered_customer_date` và `shipment.delivered_at`) | `_classify_delivery_case` chọn `shipment.delivered_at` làm nguồn chuẩn theo `get_policy(topic="data_sources")` và ghi `data_conflicts` (`field="delivered_at"`, `sources=["order", "shipment"]`, `selected_source="shipment"`, `resolution_code="CARRIER_TRACKING_AUTHORITATIVE"`). Nếu `get_policy("data_sources")` lỗi thì hạ cấp `insufficient_evidence` (`DATA_SOURCES_POLICY_FAILED` / `TOOL_<KIND>`). | `task_assigned` (`CHECK_POLICY_DATA_SOURCES`), `tool_result_consumed` (`get_policy`), `policy_decided` (`POLICY_DATA_SOURCES`), `handoff` (`POLICY_DATA_SOURCES_APPLIED`), `verification_completed` (`PASS`) |
| Invalid specialist result | Không (không gọi lại specialist; chặn tại `_verify_output`) | `_verify_output` (`workflow.py`) hạ cấp bản nháp xuống `insufficient_evidence` / `needs_investigation` (`confidence=0.2`, hoàn `0 BRL`, `refund_lines=[]`, `resolution_actions=["ESCALATE_TO_MANUAL_REVIEW"]`, `cause_code="VERIFIER_<FAILURE>"`), chỉ giữ các `evidence_refs` đã nằm trong `consumed_refs`. | `verification_completed` với `decision_code="DOWNGRADED_<FAILURE>"` (xem danh sách mã lỗi ở mục 6) |

Kiểm thử offline: `day24 simulate` và `pytest` (xem `docs/resilience.md`). Mọi retry đều có giới hạn và idempotent; không chuyển missing evidence thành dữ liệu phỏng đoán.

## 6. Verification invariants

Trước khi chốt kết quả, `_verify_output` (`src/student_agent/workflow.py`, dòng 826–932) kiểm tra tuần tự 12 bất biến; vi phạm bất kỳ điều kiện nào sẽ hạ cấp output sang `insufficient_evidence` / `needs_investigation` (`cause_code=VERIFIER_<MÃ_LỖI>`) và emit `verification_completed` với `decision_code=DOWNGRADED_<MÃ_LỖI>`:

1. **Confidence bounds (`INVALID_CONFIDENCE`)**: `0.0 <= float(confidence) <= 1.0`.
2. **Money totals (`REFUND_SUM_MISMATCH`)**: `round(recommended_refund_brl, 2) == round(sum(line["amount_brl"] for line in refund_lines), 2)`.
3. **Nhất quán `no_action` (`NO_ACTION_WITH_REFUND`)**: khi `case_status == "no_action"` thì `refund == 0.0`, `refund_lines == []`, và không có `resolution_actions` nào bắt đầu bằng `REFUND_`, `ISSUE_`, hoặc `REISSUE_`.
4. **Nhất quán `action_required` (`ACTION_REQUIRED_MISSING_RESOLUTION`)**: khi `case_status == "action_required"` thì `refund > 0.0`, `len(refund_lines) > 0`, và `len(resolution_actions) > 0`.
5. **Nhất quán `needs_investigation` (`NEEDS_INVESTIGATION_INCONSISTENT`)**: khi `case_status == "needs_investigation"` thì `refund == 0.0`, `refund_lines == []`, và `float(confidence) <= 0.4`.
6. **Nhất quán `insufficient_evidence` (`INSUFFICIENT_EVIDENCE_HIGH_CONFIDENCE`)**: khi `primary_issue == "insufficient_evidence"` thì `case_status == "needs_investigation"`, `float(confidence) <= 0.4`, `refund == 0.0`, và `refund_lines == []`.
7. **Evidence ownership & linkage (`UNCONSUMED_EVIDENCE_REF`)**: `evidence_refs` không chứa phần tử trùng lặp và mọi ref phải thuộc `ts.consumed_refs` (đã được emit qua `tool_result_consumed` trong chính case này).
8. **Không trùng hành động (`DUPLICATE_RESOLUTION_ACTIONS`)**: `resolution_actions` không có phần tử trùng lặp.
9. **Trách nhiệm seller & `seller_ids` (`INVALID_SELLER_RESPONSIBILITY`)**: mọi `responsible_parties` có `party_type == "seller"` phải có `party_id` không rỗng và `party_id` phải thuộc `affected_entities.seller_ids` (không rỗng).
10. **Trách nhiệm logistics (`INVALID_LOGISTICS_RESPONSIBILITY`)**: mọi `responsible_parties` có `party_type == "logistics_provider"` phải có `party_id` không rỗng.
11. **Kết luận giao trễ — `shipment_ids` & tổng freight (`INVALID_LATE_DELIVERY_RESOLUTION`)**: khi `primary_issue` là `late_delivery_seller` hoặc `late_delivery_logistics` thì `affected_entities.shipment_ids` không được rỗng; `round(refund, 2)` phải bằng `round(expected_freight_brl, 2)` (tổng `freight_value` các item); riêng `late_delivery_seller` phải có ít nhất một `responsible_parties` mang `party_type == "seller"`.
12. **Cấu trúc `data_conflicts` (`INVALID_DATA_CONFLICTS`)**: mọi phần tử trong `data_conflicts` phải là object có `field` và `resolution_code` không rỗng, cùng `sources` là mảng có ít nhất 2 nguồn khác nhau không trùng lặp.

Sau khi `solve_case` trả kết quả, `cli.py::_run` tiếp tục kiểm tra **schema & entity scope**: gọi `contracts.validate_output(output, f"outputs/{case_id}.json")` theo `contracts/schemas/l3a-output-v2.schema.json` và xác nhận `output.get("case_id") == case_id` trước khi ghi file nguyên tử (`.json.tmp` -> `.json`).

## 7. Reproducibility

- **Mô hình & tính tất định**: `src/student_agent/workflow.py` là hệ thống **rule-based hoàn toàn, không dùng LLM** và **không dùng `random`**. Chỉ `ResilientGateway` (`resilience.py`) dùng `random.Random` để tạo `jitter` cho thời gian chờ retry khi gặp lỗi transient (ở `fault_rate=0` không phát sinh retry).
- **Python & phụ thuộc (`pyproject.toml`)**:
  - Python: `>=3.11` (`requires-python = ">=3.11"`).
  - Phụ thuộc chính: `httpx2>=2,<3`, `jsonschema[format]>=4.25,<5`, `mcp>=2,<3`, `python-dotenv>=1.1,<2`.
  - Phụ thuộc phát triển (`dev`): `pytest>=8.4,<9`, `ruff>=0.12,<1`, `kaggle>=1.7`.
  - Phụ thuộc tuỳ chọn không dùng trong workflow chính: `llm` (`anthropic>=2.18,<3`), `advanced` (`ag-ui-protocol>=1,<2`, `uvicorn>=0.30`).
- **Mức đồng thời & tài nguyên**:
  - `cli.py::_run` chạy **tuần tự từng case (concurrency = 1)** trong vòng lặp `for case_id in case_set.case_ids:`; bên trong `solve_case`, các specialist cũng chạy tuần tự bằng `await`.
  - Chạy hoàn toàn trên CPU, không cần GPU; timeout mỗi lệnh gọi MCP là `60.0s` (`RetryPolicy.call_timeout`), HTTP timeout `300.0s` (`connect=30.0s`, `write=30.0s`, `pool=30.0s`).
  - Cấu hình môi trường trong `.env` (`config.py`): `MCP_API_KEY` (định dạng `sk-team-<MSSV>_<chuỗi>`, không lưu hay ghi key vào repo) và `MCP_ENDPOINT` (mặc định local `http://127.0.0.1:8001/mcp`).
- **Lệnh chạy tái lập đầy đủ**:
  ```powershell
  # 1. Tạo môi trường ảo và cài phụ thuộc
  py -3 -m venv .venv
  .\.venv\Scripts\Activate.ps1
  python -m pip install -e ".[dev]"

  # 2. Tải dữ liệu Olist + bộ case và dựng mock-data/world.json
  # (Windows PowerShell; trên macOS/Linux dùng: sh scripts/download_data.sh)
  powershell -ExecutionPolicy Bypass -File scripts\download_data.ps1

  # 3. Khởi động MCP Evidence Gateway ở terminal riêng (thêm --fault-rate F khi thử nghiệm độ bền)
  day24 mock-server

  # 4. Chạy workflow, kiểm tra schema/trace, đóng gói và xác minh bài nộp
  day24 run --note "final"
  day24 validate
  day24 package
  day24 verify --mssv <MSSV>
  ```
- **Ghi nhận số đo**: sau mỗi lần `day24 run`, `results.record_run` (`src/student_agent/results.py`) tự động nối 1 dòng vào `results/runs.csv` gồm các cột `at`, `note`, `solver`, `workflow_sha` (12 ký tự đầu SHA-256 của `src/student_agent/workflow.py`), `cases`, `requests`, `server_calls`, `cache_hits`, `retries`, `failures`, `fallback_cases`.
