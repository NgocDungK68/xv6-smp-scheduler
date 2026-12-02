# Hướng dẫn chạy benchmark: Stock xv6 vs SMP Scheduler (1–8 CPU)

**Chạy**:

```bash
python3 bench_all.py \
  --workload cpu,alloc,fork,pingpong,burst \
  --cpus 1-8 --runs 5 \
  --keep-going --log-dir bench_out/logs
```

Nếu toolchain có tiền tố khác mặc định, thêm `--toolprefix riscv64-linux-gnu-`.

**Chạy tiếp sau khi bị ngắt**:

```bash
python3 bench_all.py --workload cpu,alloc,fork,pingpong,burst --cpus 1-8 --runs 5 --resume
```

**Chỉ vẽ lại từ CSV có sẵn** (không chạy QEMU):

```bash
python3 bench_all.py --plot-only --csv bench_out/results.csv --host-cores 8
```


## Các tham số

| Tham số | Mặc định | Ý nghĩa |
|---|---|---|
| `--mod` | `.` | Thư mục xv6 đã sửa |
| `--stock` | `../xv6-stock` | Thư mục xv6 gốc (tự tạo nếu chưa có) |
| `--stock-ref` | `baseline-xv6` | Tag/branch dùng làm stock |
| `--workload` | `cpu,alloc,fork,pingpong,burst` | Thêm `file` nếu muốn đo I/O |
| `--cpus` | `1-8` | Ví dụ `1,2,4,8` hoặc `1-8` |
| `--runs` | `5` | Số lần đo (chưa tính 1 lần warmup) |
| `--total` | theo workload | Ghi đè khối lượng, ví dụ `--total cpu=84000000` |
| `--install` | tắt | Cài `benchmark` cho cả bản modified nếu thiếu |
| `--resume` | tắt | Bỏ qua cấu hình đã đo đủ |
| `--keep-going` | tắt | Gặp lỗi thì chạy tiếp |
| `--log-dir` | không | Lưu log đầy đủ từng phiên QEMU |
| `--host-cores` | `os.cpu_count()` | Số core thật, dùng để vẽ đường cảnh báo |

