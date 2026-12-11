# AG-UI · Điều tra khiếu nại

Chạy từ thư mục gốc đã cài `.[dev,advanced]`, có dữ liệu case và mock Evidence Gateway.
Ứng dụng dùng `MCP_API_KEY` và `MCP_ENDPOINT` từ `.env` qua `Settings.load`.

```powershell
.\.venv\Scripts\python.exe -m uvicorn advanced.agui_app.app:app --host 127.0.0.1 --port 8000
```

Mở <http://127.0.0.1:8000>, chọn hoặc nhập `L3A_MOCK_022` và chạy điều tra. Khi có kết quả,
hỏi về tiền hoàn, trách nhiệm hoặc bằng chứng. Nút chạy mở thread mới. Các câu hỏi tiếp theo
dùng lại `threadId` và kết quả đã lưu trong bộ nhớ của một tiến trình ASGI.

`POST /agent` nhận `RunAgentInput` và trả `text/event-stream`. Đặt `case_id` trong
`forwardedProps` hoặc `state` để chạy điều tra. Một thread mới cũng nhận mã hồ sơ trong tin nhắn
người dùng. Sau khi thread đã có kết quả, gửi câu hỏi với cùng `threadId` và bỏ trường `case_id`.

Mỗi stream bắt đầu với `RUN_STARTED` và một `STATE_SNAPSHOT`. Trong lúc điều tra, `STEP_*`
theo dõi giao việc và bàn giao, `TOOL_CALL_*` hiển thị các lần gọi logic và bản tóm tắt
`{evidence_ref, domain, found}`. `STATE_DELTA` cập nhật timeline, số retry, trạng thái và
output. `TEXT_MESSAGE_*` gửi tóm tắt hoặc câu trả lời. `RUN_FINISHED` hoặc `RUN_ERROR`
đóng stream. Trace demo ghi vào `traces/agui-trace.jsonl`.

Để demo retry, mở PowerShell riêng cho mock server. Chọn đường dẫn audit riêng cho lần demo.

```powershell
.\.venv\Scripts\day24.exe mock-server --port 8011 --fault-rate 0.05 --audit "$env:TEMP/agui-fault-audit.jsonl"
```

Trong PowerShell chạy ứng dụng, ghi đè endpoint rồi chạy lại lệnh `uvicorn` ở trên.

```powershell
$env:MCP_ENDPOINT = 'http://127.0.0.1:8011/mcp'
```

Chạy vài hồ sơ cho đến khi timeline hiện “MCP thử lại”. Lỗi được tiêm ngẫu nhiên ở từng lời gọi.

```powershell
.\.venv\Scripts\pytest.exe advanced/agui_app -q
```
