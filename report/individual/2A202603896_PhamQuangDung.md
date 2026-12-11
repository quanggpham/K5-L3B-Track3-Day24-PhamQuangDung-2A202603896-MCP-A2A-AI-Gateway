# Báo cáo Day 24 · Track 3 · Phạm Quang Dũng · 2A202603896

Fork: https://github.com/quanggpham/K5-L3B-Track3-Day24-PhamQuangDung-2A202603896-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: `6cca0b8`

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Vì sao |
|---|---|---|---|
| `fault=0` | 0 | 0 | Server không tiêm lỗi nên không có gì để retry. Lần chạy `dev` gần nhất cho `requests=542`, `server_calls=452`, `cache_hits=90`: idempotency đã gộp 90 lời gọi trùng, nên số lời gọi duy nhất tới server là N=452. |
| `fault=0.05` | ≈ 24 (khoảng 15–33) | 0 | Mỗi lời gọi duy nhất hỏng độc lập với xác suất p (`server.py`), gateway thử tối đa 3 lần. Retry kỳ vọng mỗi lời gọi là p + p², nên 452 × (0,05 + 0,0025) ≈ 24. Xác suất bỏ cuộc mỗi lời gọi là p³ = 0,000125, tổng ≈ 0,06 lời gọi (xác suất có ít nhất 1 lỗi cả 3 lần ≈ 6%). |
| `fault=0.2` | ≈ 108 (khoảng 86–130) | 0 (nhưng `failures` ≈ 3–4 kiểu `transient`) | Retry kỳ vọng 452 × (0,2 + 0,04) ≈ 108. Bỏ cuộc 452 × 0,2³ ≈ 3,6 lời gọi. `solve_case` dùng `gateway.try_call` ở mọi chỗ nên lời gọi bỏ cuộc làm case tự hạ xuống `needs_investigation` bên trong, không ném `GatewayError` ra `cli.py`. Vì vậy cột `fallback_cases` vẫn là 0 dù khoảng 3–4 case bị hạ cấp; thiệt hại thật nằm ở cột `failures`. Thời gian chạy dự kiến khoảng 1,5 phút do backoff. |

Giả định: các lần gọi hỏng độc lập nhau; một lời gọi hỏng không làm giảm đáng kể số lời gọi sau đó của case.

Sau khi chạy: dự đoán nào sai, sai vì cơ chế gì?

- `fault=0`: đúng (0 retry, 0 failure, 0 fallback; `server_calls=452` đúng bằng số lời gọi duy nhất đã đếm).
- `fault=0.05`: `retries=18` (dự đoán ≈ 24, nằm trong khoảng 15–33), `failures={}` đúng dự đoán. `server_calls=470 = 452 + 18`.
- `fault=0.2`: `retries=104` (dự đoán ≈ 108, nằm trong khoảng 86–130), `fallback_cases=0` đúng dự đoán và cơ chế (`try_call` hạ cấp bên trong `solve_case`, không ném `GatewayError` ra `cli.py`).
- Sai ở hai chỗ nhỏ:
  - `failures` thực tế là `{"transient": 6}`, cao hơn dự đoán 3–4. Kỳ vọng 3,6 với phân phối gần Poisson cho P(≥6) ≈ 20%, nên một lần chạy chưa đủ để kết luận mô hình p³ sai.
  - `requests` giảm từ 542 xuống 524. Tôi đã giả định lời gọi hỏng không làm giảm số lời gọi sau đó. Thực tế case bị hạ cấp dừng sớm, không gọi các agent sau, nên mất 18 request.

## 1. Thí nghiệm độ bền

Số lấy từ `results/runs.csv` (cột `note`, `requests`, `server_calls`, `retries`, `failures`,
`fallback_cases`).

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | `665b438d6bb6` | 542 | 452 | 0 | `{}` | 0 |
| `fault=0.05` | `665b438d6bb6` | 542 | 470 | 18 | `{}` | 0 |
| `fault=0.2` | `665b438d6bb6` | 524 | 542 | 104 | `{"transient": 6}` | 0 |

Giải thích bằng số (nêu metric và điều kiện cho mọi so sánh):

- Retry che được lỗi tới mức `fault` nào? Ở `fault=0.05` che hết: 18 retry, 0 lời gọi bỏ cuộc, đủ 100 case giữ nguyên kết luận. Ở `fault=0.2` che gần hết: 104 retry xử lý được phần lớn lỗi, nhưng 6 lời gọi vẫn lỗi cả 3 lần (`failures.transient=6`), tức khoảng 1,4% trên 438 lời gọi duy nhất. Giới hạn của retry: xác suất bỏ cuộc mỗi lời gọi là p³ (0,0125% ở p=0,05; 0,8% ở p=0,2), không bao giờ bằng 0.
- Vì sao `server_calls` lớn hơn `requests` khi có lỗi, và lớn hơn bao nhiêu? `server_calls` đếm số lần thực sự chạm server, mỗi retry là một lần gọi thêm. Ở `fault=0.05`: 470 = 452 lời gọi duy nhất + 18 retry. Ở `fault=0.2`: 542 = 438 lời gọi duy nhất + 104 retry. Ở `fault=0` thì `server_calls` (452) nhỏ hơn `requests` (542) vì `cache_hits=90` gộp các lời gọi trùng (idempotency). Ở `fault=0.2` `server_calls` (542) lại lớn hơn `requests` (524): retry cộng thêm lớn hơn phần cache tiết kiệm. Số lời gọi duy nhất ở `fault=0.2` là 438, thấp hơn 452, vì case bị hạ cấp dừng sớm.
- Case nào bị fallback ở `fault=0.2`, và điều đó ảnh hưởng gì tới kết luận của case? `fallback_cases=0` vì `solve_case` dùng `try_call`, nên không có case nào đi qua đường fallback của `cli.py`. Tuy vậy 6 case bị hạ cấp thành `insufficient_evidence` (15 case loại này, so với 9 case gốc vì đơn không tồn tại): L3A_MOCK_001 (đúng ra `canceled_order_paid`, hoàn 56,47), 032 (`late_delivery_logistics`, 12,57), 037 (`canceled_order_paid`, 242,67), 045 (`unsupported_claim`, 0), 047 (`refund_failed`, 517,64), 048 (`late_delivery_logistics`, 15,43). Hậu quả: 5 trong 6 case đáng lẽ phải hoàn tiền, tổng 844,78 BRL bị bỏ sót nếu chấm theo lần chạy này. Vì vậy bài nộp phải dựa trên lần chạy `final` với server không lỗi (`runs.csv`, dòng `final`: 0 retry, 0 failure). Cột `fallback_cases` không phản ánh được thiệt hại này; cột `failures` mới phản ánh.

## 2. Naive so với resilient (`day24 simulate`)

```text
scenario           naive   calls | resilient calls retry dedup llm           detail
happy_path         OK          4 | OK            4     0     0 -
transient_timeout  CRASH       2 | OK            3     1     0 -             naive: TimeoutError: MCP tool get_payments timed out
server_503_twice   CRASH       1 | OK            4     2     0 -             naive: RuntimeError: MCP tool get_order failed: 503 service unavailable
hung_call          OK          2 | OK            3     1     0 -
full_outage        CRASH       2 | FALLBACK      4     2     0 -             transient -> insufficient_evidence
not_found          CRASH       1 | FALLBACK      1     0     0 -             not_found -> insufficient_evidence
bad_response       CRASH       2 | FALLBACK      2     0     0 -             invalid_response -> insufficient_evidence
duplicate_calls    OK          5 | OK            2     0     3 -
llm_primary_down   CRASH       1 | OK            1     0     0 secondary     naive: LLMError: overloaded
llm_bad_json       CRASH       1 | OK            1     0     0 secondary     naive: ValueError: no JSON object in response
llm_all_down       CRASH       1 | FALLBACK      1     0     0 rule_fallback LLM down -> rule
```

Kịch bản `server_503_twice`: hệ naive gọi `get_order` một lần, nhận 503 và crash (1 lời gọi). Hệ resilient gọi 4 lần, trong đó 2 là retry (cột `retry=2`), và hoàn tất. Cơ chế sửa: `ResilientGateway._call_with_retry` trong `resilience.py` phân loại lỗi 503 là `TRANSIENT` (`classify`), chờ backoff mũ có jitter (`RetryPolicy.delay`, 0,5s rồi 1s), thử lại tối đa 3 lần. Kịch bản `duplicate_calls`: naive gọi 5 lần, resilient chỉ 2 lần với 3 lời gọi được gộp (`dedup=3`) nhờ cache idempotency theo khóa `(case_id, tool, arguments)` (`idempotency_key`).

## 3. Phân tích 3 case

Mỗi case: lời khách nói gì, agent nào gọi tool nào, `evidence_ref` nào, kết luận và confidence.

### 3.1 Một case `insufficient_evidence`

**L3A_MOCK_007.** Khách nói: "I paid for order 17730abf... and never heard back. What happened?". Trong input `customer_id` là `null`.
- Coordinator ghi `task_assigned` cho `order-agent` (`LOOKUP_ORDER`). `order-agent` gọi `get_order`, server trả `{"order_id": ..., "found": false}` kèm cảnh báo `entity not found in source system`, và cấp `evidence_ref` `ev_MOCK__ZuDFk4VnW4f3m6ppQN2jI6ZVd-dI7Ev`.
- Agent ghi `tool_result_consumed` cho ref đó, rồi `handoff` với mã `ORDER_NOT_FOUND`. Workflow dừng ngay: không gọi `get_payments`, `get_customer` hay policy, vì không có đơn để điều tra (`customer_id` rỗng nên cũng không được gọi `get_customer`).
- Kết luận: `insufficient_evidence`, `needs_investigation`, `confidence=0.2`, hoàn 0 BRL, `affected_entities` rỗng, hành động `ESCALATE_TO_MANUAL_REVIEW`. Verifier ghi `verification_completed` `PASS`.
- Ref của `found=false` vẫn được trích vì đó là bằng chứng của sự vắng mặt: nếu bỏ ref này thì kết luận không có evidence nào đỡ.

### 3.2 Một case có `data_conflicts`

**L3A_MOCK_022.** Khách nói: "arrived 11 days late. I want compensation."
- `order-agent` gọi `get_order` và `get_order_items` (2 item, 2 seller khác nhau). `payment-agent` gọi `get_payments`, `refund-agent` gọi `get_refunds` (không có refund). `shipment-agent` gọi `get_shipment`.
- Hai nguồn lệch nhau: `order_delivered_customer_date` = 2017-05-17 09:30:02, còn `shipment.delivered_at` = 2017-05-18 18:30:02. `policy-agent` gọi `get_policy("data_sources")`: nguồn vận đơn của hãng vận chuyển là chuẩn. Workflow ghi `data_conflicts` = `{field: delivered_at, sources: [order, shipment], selected_source: shipment, resolution_code: CARRIER_TRACKING_AUTHORITATIVE}`.
- Ngày hẹn là 2017-05-12, nên theo ngày lịch đơn trễ 6 ngày (không phải 11 như khách nói). Số ngày khách khai không ảnh hưởng tiền hoàn.
- Seller bị gán lỗi vì `handed_to_carrier_at` = 2017-05-04 11:36:47 muộn hơn `shipping_limit_date` muộn nhất của các item (2017-04-26 21:01:54). Cả hai seller đều nằm trong `seller_ids` và `responsible_parties`.
- Kết luận: `late_delivery_seller`, `action_required`, `confidence=0.92`, hoàn 32,65 BRL (tổng `freight_value` 19,21 + 13,44), 1 dòng `entity_id` = order_id. Output trích 5 ref: `get_order`, `get_order_items`, `get_shipment`, `get_policy("late_delivery")`, `get_policy("data_sources")`, mỗi ref đều có `tool_result_consumed`.

### 3.3 Một case bạn làm sai hoặc không chắc

**L3A_MOCK_008** (`payment_mismatch`) và L3A_MOCK_006 (`valid_split_payment`): tôi không chắc về bên chịu trách nhiệm và về confidence.
- L3A_MOCK_008: khách nói "charged more than the price". Server cho thấy một lần capture lớn hơn tiền hàng cộng phí ship, nên tôi hoàn phần chênh 19,06 BRL (`entity_id` = `payment_reference` của capture đó) theo policy `payments` ("overcharge: refund the difference").
- Điểm không chắc: policy không nói bên nào chịu trách nhiệm. Tôi chọn `payment_provider` (với `payment_mismatch` và `duplicate_charge`) và `customer` (với `valid_split_payment`) dựa trên suy luận, không có evidence nào xác nhận. Nếu đáp án chuẩn là `platform`, phần `responsible_parties` của 9+9 case sẽ sai dù số tiền đúng.
- Confidence: workflow gán cố định 0,92 cho mọi kết luận "chắc", không hiệu chuẩn theo từng case. Với những case có phần suy luận như trên, đây là chỗ quá tự tin.
- Sẽ sửa thế nào: hạ confidence cho case có `responsible_parties` không xuất phát từ policy, hoặc thêm một policy topic nếu server cung cấp. Hiện chưa có cách kiểm chứng vì không có đáp án (điểm thật chỉ biết sau khi chấm).

## 4. Giới hạn

Bài là **mô phỏng**. Với mỗi phần, nêu một hệ quả cụ thể cho kết luận của bạn:

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist, có tình huống được tiêm thêm | Refund, trừ tiền trùng, thu thừa và xung đột nguồn là dữ liệu sinh, chia đều (10 hoặc 9 case mỗi loại). Luật phân loại của tôi khớp tập này (đủ 11 loại, đúng số lượng) nhưng chưa được thử trên dữ liệu thật, nơi các loại vấn đề lệch tỷ lệ và chồng lấn. Ví dụ thứ tự ưu tiên "refund trước, rồi canceled/unavailable, rồi payment" dựa trên các tình huống tách biệt này. |
| Lời khiếu nại sinh từ mẫu câu | Sau khi sửa ở mốc 3, workflow phân loại hoàn toàn theo dữ liệu MCP và không đọc nội dung lời khách. Việc này an toàn với mẫu câu, nhưng hệ không phát hiện được chênh lệch giữa lời khách và dữ liệu (như "11 ngày" so với 6 ngày thật ở L3A_MOCK_022) và không phân biệt được một khiếu nại nhắm vào vấn đề khác với vấn đề dữ liệu tìm thấy. Tin nhắn thật, đa ngôn ngữ, mơ hồ cần một bước đọc lời khách mà tôi chưa làm. |
| Gateway chạy local, lỗi tiêm ngẫu nhiên theo `--fault-rate` | Server làm hỏng mỗi lời gọi độc lập với xác suất `p`, nên phân tích p³ và kết quả (104 retry, 6 lời gọi bỏ cuộc ở `fault=0.2`) chỉ đúng với lỗi độc lập. Sự cố thật thường tương quan (cả dịch vụ sập vài giây), khi 3 lần thử cách nhau 0,5s và 1s có thể cùng thất bại, và mức che lỗi sẽ thấp hơn các số này. Ngoài ra chỉ một lần chạy mỗi mức, nên chưa đo được độ dao động giữa các lần. |
| Chấm bằng scorer so với đáp án có sẵn | Tôi không có đáp án nên điểm thật chỉ biết sau khi chấm. Các kiểm tra của tôi (`validate`, đếm 11 loại, khớp tổng tiền) chỉ chứng minh tính nhất quán nội bộ, không chứng minh đúng so với đáp án. Phần `responsible_parties` của `payment_mismatch` và `valid_split_payment`, và confidence cố định 0,92, là chỗ có rủi ro bị chấm sai mà tôi không phát hiện được. |

## 5. Ghi nhận hỗ trợ

AI đã dùng (nháp, cần xác nhận lại trước khi nộp):
- Claude Code (Sonnet 5.5): điều phối bài lab, đọc và giải thích tài liệu, lập kế hoạch theo từng mốc, tự chạy lại và kiểm chứng kết quả của các worker (đối chiếu `run`, `validate`, `pytest`, số lượng 11 loại và các case bẫy), chạy thí nghiệm `fault`.
- Antigravity qua Orca, ba worker: `gemini-4-carbon` khảo sát cấu trúc dữ liệu và luật policy (báo cáo `data-findings.md`); `gemini-4-hydrogen` viết `src/student_agent/workflow.py` ở mốc 2 và 3; `gemini-4-neon` soạn `ARCHITECTURE.md`.
- Codex (`gpt-6.2-sol`) qua Orca, hai worker làm phần bonus: server `case-review` (MCP Apps) và app AG-UI trong `advanced/`. Tôi tự chạy lại test, `ruff`, đọc code phần bảo mật và chụp ảnh demo.

Tài liệu đã đọc: `README.md`, `docs/GUIDE.md`, `docs/mock-server.md`, `docs/resilience.md`, `CHECKPOINTS.md`, `RUBRIC.md`, các schema trong `contracts/`.

Người đã trao đổi: chưa ghi (bạn điền nếu có).

## 6. Bonus (nếu làm)

Đã làm cả hai bài. Code nằm trong `advanced/`, mỗi bài có README ngắn và test riêng. Cả hai bài không sửa `workflow.py` (hash vẫn `665b438d6bb6`, khớp lần chạy `final`) và không ghi vào `outputs/` hay `traces/trace.jsonl`.

### 6.1 MCP Apps: `advanced/case_review/`

- Server `case-review` đọc `outputs/` và `traces/`, không gọi Evidence Gateway. Tool: `review_case` (`_meta.ui.resourceUri = ui://case-review/review.html`), `flag_case` (`visibility=["app"]`, idempotent, ghi `review/flags.jsonl`), `list_cases`, `list_flagged`.
- Bảo vệ: `case_id` kiểm bằng `CASE_ID_PATTERN` trước khi đọc file (chặn `../secrets`), `reason_code` theo `^[A-Z][A-Z0-9_]{2,79}$`. UI render bằng `textContent`, không có `innerHTML`, không tải script từ CDN.
- Chạy: `.\.venv\Scripts\python.exe advanced/case_review/server.py --http`, mở `http://127.0.0.1:8002/?case=L3A_MOCK_022` (bỏ `--http` để chạy stdio).
- Test (client in-process, `from mcp import Client`): `.\.venv\Scripts\pytest.exe advanced/case_review -q` cho 7 test pass (tool và `_meta` đúng, MIME resource, phát hiện ref không có `tool_result_consumed`, từ chối `case_id` sai, `flag_case` idempotent và không đổi `outputs/`, case thật).
- Ảnh UI duyệt case `L3A_MOCK_022` (mỗi evidence ref ghi agent nào đã dùng nó): `advanced/case_review/docs/case-review-demo.png`.

![Case review](../../advanced/case_review/docs/case-review-demo.png)

### 6.2 AG-UI: `advanced/agui_app/`

- Backend Starlette phát SSE theo giao thức AG-UI: `RUN_STARTED`, `STATE_SNAPSHOT`, `STEP_*`, `TOOL_CALL_*`, `STATE_DELTA` (`add /timeline/-`, `replace /output`), `TEXT_MESSAGE_*`, `RUN_FINISHED` hoặc `RUN_ERROR`. Chạy `solve_case` của chính tôi qua `ObservingGateway` và `ObservingTrace` (không sửa `solve_case`); trace demo ghi riêng `traces/agui-trace.jsonl`.
- `TOOL_CALL_RESULT` chỉ gồm `{evidence_ref, domain, found}`, tham số tool bị che (`[redacted]`, trừ `topic`). Chat trả lời từ output đã có theo `threadId` (rule-based, không dùng LLM).
- Chạy: `.\.venv\Scripts\python.exe -m uvicorn advanced.agui_app.app:app --host 127.0.0.1 --port 8000`, mở `http://127.0.0.1:8000`.
- Test: `.\.venv\Scripts\pytest.exe advanced/agui_app -q` cho 6 test pass (thứ tự event, áp snapshot + delta ra `status="done"`, câu hỏi tiếp theo trong cùng thread, solver lỗi thành `RUN_ERROR`). Tổng 13 test bonus pass, 65 test gốc vẫn pass, `ruff check .` sạch.
- Demo fault: chạy mock server riêng ở cổng 8011 với `--fault-rate 0.05`, case `L3A_MOCK_022` vẫn `status=done` với 1 retry (do worker chạy, retry xuất hiện trước `TOOL_CALL_RESULT`). Đây là một lần chạy, không phải thống kê.
- Ảnh timeline và chat (case `L3A_MOCK_022`, hỏi "Hoàn bao nhiêu?" được trả lời 32.65 BRL từ output): `advanced/agui_app/docs/agui-demo.png`.

![AG-UI](../../advanced/agui_app/docs/agui-demo.png)

### 6.3 Chưa làm hoặc giới hạn

- MCP Apps: tôi chưa mở UI trong một host MCP Apps thật (ví dụ `examples/basic-host` của repo ext-apps) như tiêu chí demo trong đề. UI được kiểm bằng trang `demo_host.html` mô phỏng host (iframe sandbox và các message JSON-RPC theo bảng giao thức) và test in-process, nên chưa chứng minh được tương thích với mọi host.
- Chưa duyệt 3 case và đánh dấu 1 case trên host thật; việc đánh dấu chỉ được kiểm bằng test (và một lần thử đã dọn file `flags.jsonl`).
- AG-UI: chưa đo hành vi khi người dùng đóng tab giữa chừng ngoài việc stream huỷ tác vụ nền khi kết nối đóng.
