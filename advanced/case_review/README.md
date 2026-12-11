# Case Review · MCP Apps

Chạy từ thư mục gốc repo với môi trường đã cài `.[dev,advanced]`.

```powershell
.\.venv\Scripts\python.exe advanced/case_review/server.py --http
```

Mở [demo tại 127.0.0.1:8002](http://127.0.0.1:8002/). Chọn lần lượt
`L3A_MOCK_007`, `L3A_MOCK_022`, `L3A_MOCK_033`. Nhập mã như `NEEDS_REVIEW` và
bấm **Đánh dấu xem lại**. Demo đọc resource MCP vào iframe sandbox và chuyển tiếp
các lời gọi tool qua `/mcp`. Có thể mở thẳng một case bằng `/?case=L3A_MOCK_022`.
Với host hỗ trợ MCP Apps, kết nối tới `http://127.0.0.1:8002/mcp` hoặc dùng lệnh
stdio dưới đây, rồi gọi `review_case` để mở giao diện.

```powershell
.\.venv\Scripts\python.exe advanced/case_review/server.py
```

| Tool | Kết quả |
| --- | --- |
| `list_cases()` | Danh sách case đã xuất |
| `review_case(case_id)` | Kết luận, hoàn tiền, trách nhiệm, xung đột, timeline và agent đã dùng từng evidence ref |
| `flag_case(case_id, reason_code)` | Tool cho giao diện, lưu một dòng cho mỗi cặp case và lý do |
| `list_flagged()` | Danh sách case đã đánh dấu và lý do |

Server đọc `outputs/` và `traces/trace.jsonl`. Ref được đánh dấu **Không liên kết**
khi trace của chính case thiếu sự kiện `tool_result_consumed` cho ref đó. Server dùng
mẫu ID từ `student_agent.cases` và kiểm tra mã lý do theo `^[A-Z][A-Z0-9_]{2,79}$`.
Một tiến trình server xử lý ghi đồng thời vào `review/flags.jsonl`.
Có thể đặt `CASE_REVIEW_OUTPUTS_DIR`, `CASE_REVIEW_TRACES_FILE` và
`CASE_REVIEW_FLAGS_FILE` để đổi đường dẫn.

```powershell
.\.venv\Scripts\pytest.exe advanced/case_review -q
```

Xem [MCP Apps 2026-01-26](https://github.com/modelcontextprotocol/ext-apps/blob/main/specification/2026-01-26/apps.mdx)
để biết hợp đồng giữa view và host.
