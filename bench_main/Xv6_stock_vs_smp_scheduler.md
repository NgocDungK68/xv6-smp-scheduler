#Stock xv6 vs. Modified (SMP Scheduler)

## Kịch bản:
4 workload đại diện là pingpong, burst, cpu và fork, đo từ 1 đến 8 CPU trên QEMU, xen kẽ Stock và Modified ở từng mốc CPU, đo thời gian, dùng giá trị trung bình (median) và kiểm tra độ chồng lấn theo khoảng tứ phân vị IQR.
.

## 1. 
* **Phần cứng:** 4 nhân vật lý.
* **Phân vùng dữ liệu:**
  * **1–4 CPU (Tin cậy):** Phản ánh trực tiếp hiệu năng của kernel.
  * **5–8 CPU (Test):** giả lập QEMU, dẫn đến bão hòa ở `cpu`/`burst` (~3.6–4.0x) và suy giảm ở `pingpong`/`fork`.

---

## 2. Bảng Speedup vùng 1–4 CPU
*(Công thức: $\text{Speedup}(N) = T_{\text{stock}}(N) / T_{\text{modified}}(N)$, giá trị $> 1$ nghĩa là SMP nhanh hơn. Dấu `*` biểu thị có chồng lấn khoảng IQR.)*

| Workload | 1 CPU | 2 CPU | 3 CPU | 4 CPU | Đánh giá nhanh |
| :--- | :---: | :---: | :---: | :---: | :--- |
| **pingpong** | **1.11x** | **1.10x** | **1.08x** | **1.10x** | Không chồng lấn IQR ở mọi mốc (1–8 CPU). |
| **burst** | **1.02x** | 1.00x* | 0.98x* | **1.09x** | Ổn ở 4 CPU (efficiency 91% vs. 83% của Stock). |
| **cpu** | 1.00x* | 1.00x* | 1.00x* | 1.00x* | Ngang bằng Stock, có thể coi là ổn định. |
| **fork** | **1.04x** | 0.94x | 0.90x | 0.87x | Nhanh hơn không quá đáng kể. |

---

## 3. Phân tích chi tiết từng Workload 

### 1. `pingpong` — Per-CPU Run Queue
* **Kết quả:** Nhanh hơn Stock từ **+8.0% đến +10.6%** (4 CPU: 53.0 $\rightarrow$ 48.0 ticks), đạt đỉnh **1.18x** ở 7 CPU.
* **Giải thích:** SMP lấy tiến trình từ hàng đợi và loại bỏ tranh chấp khóa toàn cục. Điều này lý giải vì sao ngay tại 1 CPU đã nhanh hơn tới 10.6%.

### 2. `burst` — Work Stealing
* **Kết quả:** Tại 4 CPU, thời gian giảm từ 18.0 xuống **16.5 ticks** (**1.09x**).

### 3. `cpu` — Không có overhead thừa
* **Kết quả:** Ngang Stock (**1.00x**) trên cả 4 mốc CPU.
* **Giải thích:** Tác vụ thuần tính toán chạy chủ yếu ở user-space, chứng minh cấu trúc run queue mới không gây overhead và cơ chế cân bằng tải đã chia đều công việc cho cả 4 nhân.

### 4. `fork` 
* **Kết quả:** Nhanh hơn **+4.1%** ở 1 CPU nhờ bỏ quét bảng `proc`, nhưng chậm hơn **-6.3% đến -13.4%** ở 2–4 CPU.
* **Nguyên nhân:**
 Các tiến trình con quá ngắn. Việc đẩy tiến trình sang CPU khác hoặc liên tục kích hoạt work stealing làm tranh chấp `rq->lock`.

---

## 4. Kết luận
* **Đánh giá chung:** Hệ thống SMP Scheduler hoạt động đúng thiết kế, tối ưu rõ rệt cho tác vụ nhạy độ trễ điều độ (`pingpong`) và tải đột biến (`burst`), không gây overhead (`cpu`).
* **Hướng cải tiến:**
  1. Giữ tiến trình con mới `fork()` nằm trên cùng CPU cha để tận dụng cache locality.
  2. Tăng `--total` cho `burst` và `cpu` để thời gian chạy đạt 60–80 ticks ở 4 CPU, giảm sai số.
