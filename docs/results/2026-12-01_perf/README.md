# Đo và tối ưu hiệu năng, 2026-12-01

Máy: laptop RTX 3050 Ti 4 GB, Intel i5-12500H (16 luồng), Windows 11. Mô hình `qwen2.5:3b` qua Ollama, mô hình nhúng
`paraphrase-multilingual-MiniLM-L12-v2`, cấu hình agent mặc định. Script: `tools/perf_probe.py`.

40 câu hỏi một lượt lấy xoay vòng từ `eval/cases.json` (bỏ nhóm nhật ký vì cần DB có số đo, bỏ ca nhiều lượt), câu đầu
tiên là khởi động và không tính. Trước mỗi lượt đo, mô hình được gỡ khỏi GPU (`keep_alive: 0`) để hai lượt cùng điều kiện.
`raw.json` chỉ chứa mã ca, nhóm, cờ và thời gian từng agent, không chứa nội dung câu hỏi hay câu trả lời.

## Phát hiện

1. **Advisor (mô hình ngôn ngữ) chiếm 97,5% thời gian một lượt.** Mười agent còn lại cộng lại khoảng 130 ms
   (Retriever 75 ms, Predictor 39 ms, các agent khác dưới 10 ms).
2. **Khoảng 2,1 giây mỗi lượt bị mất trước khi Ollama nhận yêu cầu.** Ollama báo 3,2 giây nhưng Advisor đo 5,2 giây.
   Nguyên nhân: mã gọi `http://localhost:11434`. Trên Windows, `localhost` phân giải ra `::1` (IPv6) trước; Ollama chỉ
   nghe `127.0.0.1`, nên mỗi lần gọi phải chờ thử IPv6 hỏng rồi mới sang IPv4. Đo trực tiếp: 2.090–2.204 ms qua
   `localhost`, 2–14 ms qua `127.0.0.1`.
3. **Lượt đầu tiên sau khi khởi động mất 9–10 giây chỉ để nạp mô hình vào GPU** (`load_duration` của Ollama).
4. **Khởi động lạnh bị chi phối bởi việc import thư viện `transformers`** (qua `sentence_transformers`): 21–46 giây
   tuỳ lần đo trên máy này, dao động mạnh nên không dùng để so trước và sau. Riêng bước nạp mô hình nhúng tốn thêm
   khoảng 4,7 giây vì hỏi Hugging Face qua mạng dù mô hình đã có sẵn trong máy.

## Sửa đổi

| Sửa | Tệp |
|---|---|
| Gọi Ollama qua `127.0.0.1`; URL `localhost` do người dùng đặt cũng được đổi tự động | `src/diacare/llm.py`, `src/diacare/factory.py` |
| Hâm nóng mô hình ở luồng nền ngay khi API hoặc Streamlit khởi động | `llm.py` (`warm`, `warm_in_background`), `src/api/main.py`, `src/app.py` |
| Nạp mô hình nhúng offline khi đã có trong bộ nhớ đệm, không có thì tải như cũ | `llm.py` (`sbert_embed_fn`) |
| Ghi thêm thời gian từng pha của Ollama (nạp, đọc ngữ cảnh, sinh chữ) vào `usage` | `llm.py` |

## Kết quả (40 câu, cùng máy, cùng bộ câu hỏi)

| Chỉ số | Trước | Sau |
|---|---:|---:|
| Thời gian một lượt, trung vị | 5,14 s | **2,88 s** |
| Thời gian một lượt, p95 | 5,97 s | **3,61 s** |
| Tới chữ đầu tiên, trung vị | 2,69 s | **0,44 s** |
| Tới chữ đầu tiên, p95 | 2,84 s | **0,55 s** |
| Lượt đầu tiên sau khởi động | 12,5 s (nạp mô hình 9,1 s) | **3,9 s** (nạp 6 ms) |
| Tỉ lệ thời gian GPU bận trong lúc chạy | 59% | **95%** |
| Mức dùng GPU trung bình trong bước Advisor | 55% | **88%** |
| Tốc độ sinh chữ | 76 token/s | 76 token/s |

Nạp mô hình nhúng, đo lặp 3 lần mỗi kiểu trong tiến trình mới: **8,7 s (online) → 4,0 s (offline)**.

Kiểm tra qua API thật (không phải script): sau khi API báo sẵn sàng, Ollama tự nạp mô hình trong 6 giây mà chưa có câu hỏi
nào. Câu hỏi đầu tiên qua luồng SSE hiện chữ sau 1,5 giây và xong sau 3,8 giây; các câu sau hiện chữ sau 0,7–0,8 giây (API
gom chữ thành câu trọn vẹn và lọc an toàn trước khi gửi, nên chậm hơn số của script một chút).

Chất lượng không đổi: mô hình, lời dặn và mô hình nhúng giữ nguyên. `eval/retrieval_eval.py` cho đúng số cũ ở chế độ mặc
định (dense, ngưỡng 0,2): recall@1 0,676, recall@4 0,794, MRR 0,725.

## Còn lại và không làm

- **Mỗi lượt giờ gần như chỉ còn GPU sinh chữ** (khoảng 190 token ở 76 token/s ≈ 2,5 s). Muốn nhanh hơn nữa phải trả lời
  ngắn hơn, dùng mô hình lượng tử hoá mạnh hơn hoặc nhỏ hơn. Cả ba đều có thể làm giảm chất lượng và phải chạy lại
  benchmark 62 ca, nên để người dùng quyết định.
- **Import `transformers` 21–46 giây khi khởi động.** Có thể bỏ hẳn bằng cách chạy mô hình nhúng qua `onnxruntime` và
  `tokenizers` (import dưới 1 giây), nhưng cần xuất mô hình sang ONNX trên từng máy và chứng minh embedding giống hệt.
  Chỉ ảnh hưởng lúc khởi động, không ảnh hưởng từng lượt hỏi.
- **Chưa đo khi nhiều người dùng cùng lúc** và chưa đo giọng nói, nhận diện món ăn.
