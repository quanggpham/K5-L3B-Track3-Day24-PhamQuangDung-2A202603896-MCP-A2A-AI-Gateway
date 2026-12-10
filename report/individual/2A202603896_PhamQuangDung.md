# Báo cáo Day 24 · Track 3 · Phạm Quang Dũng · 2A202603896

Fork: https://github.com/quanggpham/K5-L3B-Track3-Day24-PhamQuangDung-2A202603896-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: <điền mã commit>

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Vì sao |
|---|---|---|---|
| `fault=0` | 0 | 0 | Server không tiêm lỗi nên không có gì để retry. Lần chạy `dev` gần nhất cho `requests=542`, `server_calls=452`, `cache_hits=90`: idempotency đã gộp 90 lời gọi trùng, nên số lời gọi duy nhất tới server là N=452. |
| `fault=0.05` | ≈ 24 (khoảng 15–33) | 0 | Mỗi lời gọi duy nhất hỏng độc lập với xác suất p (`server.py`), gateway thử tối đa 3 lần. Retry kỳ vọng mỗi lời gọi là p + p², nên 452 × (0,05 + 0,0025) ≈ 24. Xác suất bỏ cuộc mỗi lời gọi là p³ = 0,000125, tổng ≈ 0,06 lời gọi (xác suất có ít nhất 1 lỗi cả 3 lần ≈ 6%). |
| `fault=0.2` | ≈ 108 (khoảng 86–130) | 0 (nhưng `failures` ≈ 3–4 kiểu `transient`) | Retry kỳ vọng 452 × (0,2 + 0,04) ≈ 108. Bỏ cuộc 452 × 0,2³ ≈ 3,6 lời gọi. `solve_case` dùng `gateway.try_call` ở mọi chỗ nên lời gọi bỏ cuộc làm case tự hạ xuống `needs_investigation` bên trong, không ném `GatewayError` ra `cli.py`. Vì vậy cột `fallback_cases` vẫn là 0 dù khoảng 3–4 case bị hạ cấp; thiệt hại thật nằm ở cột `failures`. Thời gian chạy dự kiến khoảng 1,5 phút do backoff. |

Giả định: các lần gọi hỏng độc lập nhau; một lời gọi hỏng không làm giảm đáng kể số lời gọi sau đó của case.

Sau khi chạy: dự đoán nào sai, sai vì cơ chế gì?

<điền đối chiếu>

## 1. Thí nghiệm độ bền

Số lấy từ `results/runs.csv` (cột `note`, `requests`, `server_calls`, `retries`, `failures`,
`fallback_cases`).

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | <điền> | <điền> | <điền> | <điền> | <điền> | <điền> |
| `fault=0.05` | <điền> | <điền> | <điền> | <điền> | <điền> | <điền> |
| `fault=0.2` | <điền> | <điền> | <điền> | <điền> | <điền> | <điền> |

Giải thích bằng số (nêu metric và điều kiện cho mọi so sánh):

- Retry che được lỗi tới mức `fault` nào? <điền>
- Vì sao `server_calls` lớn hơn `requests` khi có lỗi, và lớn hơn bao nhiêu? <điền>
- Case nào bị fallback ở `fault=0.2`, và điều đó ảnh hưởng gì tới kết luận của case? <điền>

## 2. Naive so với resilient (`day24 simulate`)

<điền bảng kết quả `day24 simulate`>

Một kịch bản naive crash hoặc gọi trùng, và cơ chế nào trong `resilience.py` sửa nó: <điền>

## 3. Phân tích 3 case

Mỗi case: lời khách nói gì, agent nào gọi tool nào, `evidence_ref` nào, kết luận và confidence.

### 3.1 Một case `insufficient_evidence`

<điền case_id và phân tích>

### 3.2 Một case có `data_conflicts`

<điền case_id và phân tích>

### 3.3 Một case bạn làm sai hoặc không chắc

<điền case_id, vì sao sai hoặc không chắc, sẽ sửa thế nào>

## 4. Giới hạn

Bài là **mô phỏng**. Với mỗi phần, nêu một hệ quả cụ thể cho kết luận của bạn:

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist, có tình huống được tiêm thêm | <điền> |
| Lời khiếu nại sinh từ mẫu câu | <điền> |
| Gateway chạy local, lỗi tiêm ngẫu nhiên theo `--fault-rate` | <điền> |
| Chấm bằng scorer so với đáp án có sẵn | <điền> |

## 5. Ghi nhận hỗ trợ

AI đã dùng (công cụ, cho phần nào), tài liệu đã đọc, người đã trao đổi:

<điền>

## 6. Bonus (nếu làm)

<điền: bài nào, thư mục `advanced/...`, cách chạy, ảnh chụp hoặc GIF, test>
