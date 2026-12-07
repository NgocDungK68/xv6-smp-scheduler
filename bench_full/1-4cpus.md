# Nhận xét kết quả Benchmark xv6: Stock vs Modified (SMP) — Dải 1–4 CPUs

Tài liệu này phân tích bộ kết quả benchmark mới nhất trên dải **1–4 CPUs** do giới hạn phần cứng.

---

## 1. Bảng tổng hợp Same-N Speedup ($\text{Stock} / \text{Modified}$)

*Quy ước: $> 1.0$ nghĩa là bản **Modified (SMP)** chạy nhanh hơn **Stock xv6**; $< 1.0$ nghĩa là chậm hơn.*

| Workload | 1 CPU | 2 CPUs | 3 CPUs | 4 CPUs | Xu hướng từ 1 $\rightarrow$ 4 CPUs |
| :--- | :---: | :---: | :---: | :---: | :--- |
| **burst** | 0.52x | 0.64x | 0.68x | **1.04x*** | Tăng liên tục, vượt Stock tại 4 CPUs |
| **fork** | 0.51x | 0.57x | 0.65x | **1.00x*** | Tăng liên tục, đuổi kịp Stock tại 4 CPUs |
| **pingpong** | 0.55x | 0.68x | 0.71x | 0.72x | Tăng dần nhưng vẫn thua Stock |

*\*Dấu sao biểu thị khoảng min-max của Stock và Modified có giao nhau.*

---

## 2. Phân tích chi tiết từng Workload

### A. Workload `burst`
* **Thời gian chạy (Execution time):** Ở 1 CPU, Modified mất khoảng **290 ticks**, gần gấp đôi Stock (~152 ticks). Tuy nhiên khi tăng lên 4 CPUs, Modified giảm mạnh xuống còn ~80 ticks và vượt nhẹ Stock (~83 ticks, speedup **1.04x**).
* **Khả năng mở rộng (Scalability & Efficiency):** Đây là điểm sáng lớn nhất. Bản Modified mở rộng gần như lý tưởng (**~3.6x** ở 4 CPUs, hiệu suất song song ~90%), trong khi Stock bị chững lại và đi xuống ở 4 CPUs (chỉ đạt **~1.8x**, hiệu suất ~45%).

### B. Workload `fork`
* **Thời gian chạy:** Tương tự `burst`, Modified khởi đầu chậm gần gấp đôi ở 1 CPU (~860 ticks vs ~435 ticks của Stock). Khi lên 4 CPUs, Stock bị phình thời gian chạy mạnh (vọt lên ~782 ticks do lock contention), giúp Modified đuổi kịp (~785 ticks, speedup **1.00x**).
* **Khả năng mở rộng:** Cả hai đều khó mở rộng với `fork`, nhưng Modified vẫn giữ được scalability trên 1.0 (đạt đỉnh ~1.23x ở 3 CPUs, ~1.1x ở 4 CPUs), còn Stock tụt xuống **~0.55x** ở 4 CPUs (chạy 4 core còn chậm hơn chạy 1 core).

### C. Workload `pingpong`
* **Thời gian chạy:** Modified chậm gần gấp đôi ở 1 CPU (~593 ticks vs ~324 ticks). Lên 4 CPUs, Modified giảm xuống ~260 ticks nhưng vẫn chậm hơn Stock (~188 ticks, speedup **0.72x**).
* **Khả năng mở rộng:** Modified mở rộng tốt hơn Stock (**~2.27x** vs **~1.72x** ở 4 CPUs), hiệu suất song song luôn cao hơn rõ rệt.

---


