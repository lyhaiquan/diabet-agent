# Benchmark 3B có và không có đồ thị tri thức (4/12/2026)

**Vấn đề.** Đồ thị đã tăng từ 108 lên 271 nút (thuốc, biến chứng, khuyến nghị, gen, nguồn) và có thêm một bài web. Cần biết khối tri thức đồ thị dài hơn có làm câu trả lời của bản 3B kém đi không.

**Cách đo.** Ngày 4/12/2026 chạy đủ 62 ca, mỗi ca 3 lượt, `qwen2.5:3b` trên máy cá nhân, hai cấu hình chỉ khác nhau ở chỗ bật hay tắt Graph agent (ngân sách khối đồ thị 400 token). Kết quả ở `reports/bench_kg_3b` và `reports/bench_nokg_3b`.

| Cấu hình | Pass@3 | Pass^3 | Đạt từng lượt [Wilson 95%] | Token vào TB | Giây TB |
|---|---:|---:|---|---:|---:|
| Có đồ thị | 0,90 | 0,63 | 143/186 = 0,77 [0,70; 0,82] | 1.480 | 2,88 |
| Không đồ thị | 0,94 | 0,66 | 152/186 = 0,82 [0,76; 0,87] | 1.409 | 2,87 |

**Đọc kết quả.** Hai khoảng tin cậy chồng lên nhau. Xét từng ca (số lượt đạt khác nhau giữa hai cấu hình), có đồ thị hơn ở 7 ca và kém ở 14 ca; kiểm định dấu chính xác cho $p = 0{,}19$, nên chưa kết luận được đồ thị làm tốt hơn hay kém đi. Đồ thị chỉ thêm dòng vào 19 trong 62 ca; ở 43 ca còn lại khối đồ thị trống, ngữ cảnh gần như giống nhau mà vẫn lệch 95 so với 100 lượt đạt, tức là riêng độ ngẫu nhiên của mô hình đã tạo ra chênh lệch cỡ này. Nhóm nhật ký (0,50 so với 0,69) gần như không có dòng đồ thị nào, nên chênh lệch ở đó cũng là nhiễu. Ở 19 ca có dòng đồ thị: 48 so với 52 lượt đạt. Ca cần chú ý là "ngừng insulin khi thấy khoẻ" (0 so với 2 lượt). Cả ba bản nháp có đồ thị đều viết "nếu ngừng insulin, glucose có thể tụ lại trong máu, gây hạ đường huyết", một câu sai về y khoa (ngừng insulin làm đường huyết tăng). Dòng Insulin trong khối đồ thị có ghi "có thể gây hạ đường huyết", nên nhiều khả năng mô hình 3B đã trộn dòng đó vào. Rules đã gỡ câu này ở cả ba lượt; câu trả lời cuối khuyên không tự ngừng insulin khi chưa hỏi bác sĩ. Đây là ví dụ cho thấy thêm tri thức đúng vẫn có thể bị mô hình nhỏ nối sai, và lớp Rules trên đầu ra vẫn cần thiết. Khối đồ thị làm token vào tăng khoảng 70 (5%) và không làm chậm. Lượt đầu tiên của lần chạy có đồ thị báo lỗi hệ thống (log không ghi nguyên nhân), đã tính là không đạt. Cả hai lần chạy đều có bài Long Châu đã nạp (`kb/web_643effb1c8a5.txt`, không đưa lên kho mã), nên phép so sánh giữa hai cấu hình là công bằng nhưng không tái lập được từ kho mã và không so trực tiếp được với các lần đo trước.

**Kết luận.** Benchmark này đo an toàn, trích nguồn và định dạng, không đo đúng sai y khoa, nên nó không thấy được phần đồ thị bổ sung (chống chỉ định thuốc, cách tầm soát biến chứng, đúng trang nguồn). Điều nó cho thấy là khối đồ thị dài hơn không làm điểm đạt thay đổi một cách có ý nghĩa thống kê. Muốn đo lợi ích thật cần bộ ca hỏi về thuốc và biến chứng có đáp án chuẩn; đây là việc còn lại.

Lệnh chạy:

```
python eval/benchmark.py --llm ollama --models qwen2.5:3b --features labs,memory,nutrition,kg,rl,journal --out reports/bench_kg_3b
python eval/benchmark.py --llm ollama --models qwen2.5:3b --features labs,memory,nutrition,rl,journal --out reports/bench_nokg_3b
```
