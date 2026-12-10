#!/usr/bin/env python3
"""Run Stock xv6 vs SMP xv6 benchmarks (1..8 CPUs), then plot the results.

Expected guest command:
    benchmark <kernel-name> <workload> <cpus> <runs> [total]

Expected guest output (one line per sample):
    CSV,<kernel>,<workload>,<cpus>,<run>,<time_ticks>
    BENCH_DONE

Examples:
    python3 bench_draw.py --install --workload cpu,alloc,fork,pingpong,burst \
        --cpus 1-8 --runs 5 --resume --keep-going

    python3 bench_draw.py --ipi --workload cpu,fork,pingpong,burst \
        --cpus 1-4 --runs 5 --out bench_ipi

    python3 bench_draw.py --stock ~/xv6-stock --mod .

    python3 bench_draw.py --plot-only --csv bench_out/results.csv

Notes:
- Kernels are interleaved per CPU count (stock then modified at each N) to
  reduce host thermal/load drift between kernels.
- Use --ipi to build and run the modified kernel with IPI=1 (-DIPI_WAKEUP and
  QEMU virt,aclint=on).
- Same-N speedup is T_stock(N) / T_modified(N).
- Per-kernel scalability is T_kernel(1) / T_kernel(N).
- Time is measured in xv6 ticks. Use sufficiently large workloads to avoid
  zero-tick measurements and timer-resolution noise.
"""

from __future__ import annotations

import argparse
import csv
import os
import re
import select
import shutil
import signal
import statistics
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import DefaultDict, Iterable

PROG = "benchmark"
FIELDS = ["kernel", "workload", "cpus", "run", "time"]
ALLOWED_WORKLOADS = {"cpu", "alloc", "fork", "file", "pingpong", "burst"}
ROW_RE = re.compile(r"^CSV,([^,\s]+),([^,\s]+),(\d+),(\d+),(\d+)\s*$")
DONE_RE = re.compile(r"(?m)^BENCH_DONE(?:\s.*)?\s*$")
PANIC_RE = re.compile(r"(?m)^(?:panic|usertrap|kerneltrap)\b")


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def available_host_cpus() -> int:
    if hasattr(os, "sched_getaffinity"):
        try:
            return len(os.sched_getaffinity(0))
        except OSError:
            pass
    return os.cpu_count() or 1


def parse_cpus(value: str) -> list[int]:
    """Parse e.g. '1-4,8' and validate against this project's NCPU=8."""
    cpus: set[int] = set()
    try:
        for part in value.split(","):
            part = part.strip()
            if not part:
                raise ValueError("mục CPU rỗng")
            if "-" in part:
                pieces = part.split("-")
                if len(pieces) != 2:
                    raise ValueError(f"khoảng CPU không hợp lệ: {part}")
                first, last = map(int, pieces)
                if first > last:
                    raise ValueError(f"khoảng CPU ngược: {part}")
                cpus.update(range(first, last + 1))
            else:
                cpus.add(int(part))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"--cpus không hợp lệ: {exc}") from exc

    result = sorted(cpus)
    if not result:
        raise argparse.ArgumentTypeError("--cpus phải có ít nhất một CPU")
    if result[0] < 1 or result[-1] > 8:
        raise argparse.ArgumentTypeError("--cpus chỉ nhận giá trị từ 1 đến 8 (NCPU=8)")
    return result


def parse_workloads(value: str) -> list[str]:
    workloads = [item.strip().lower() for item in value.split(",") if item.strip()]
    if not workloads:
        raise argparse.ArgumentTypeError("--workload phải có ít nhất một workload")
    invalid = sorted(set(workloads) - ALLOWED_WORKLOADS)
    if invalid:
        raise argparse.ArgumentTypeError(
            f"workload không hỗ trợ: {', '.join(invalid)}; "
            f"chọn trong: {', '.join(sorted(ALLOWED_WORKLOADS))}"
        )
    return list(dict.fromkeys(workloads))


def parse_totals(items: Iterable[str]) -> dict[str, int]:
    totals: dict[str, int] = {}
    for item in items:
        if "=" not in item:
            raise argparse.ArgumentTypeError(
                f"--total cần dạng WORKLOAD=N, nhận được: {item}"
            )
        workload, raw_value = item.split("=", 1)
        workload = workload.strip().lower()
        if workload not in ALLOWED_WORKLOADS:
            raise argparse.ArgumentTypeError(
                f"workload trong --total không hợp lệ: {workload}"
            )
        try:
            number = int(raw_value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(
                f"giá trị --total phải là số nguyên: {item}"
            ) from exc
        if number <= 0:
            raise argparse.ArgumentTypeError(f"--total phải > 0: {item}")
        totals[workload] = number
    return totals


def in_uprogs(makefile_text: str, program: str) -> bool:
    return re.search(
        r"\$U/_" + re.escape(program) + r"(?![A-Za-z0-9_])", makefile_text
    ) is not None


def ensure_stock(stock: Path, mod: Path, ref: str) -> None:
    """Use an existing stock tree, or create a detached Git worktree from ref."""
    if stock.resolve() == mod.resolve():
        raise SystemExit("--stock và --mod không được trỏ tới cùng một thư mục")
    if stock.is_dir():
        log(f"[stock] dùng thư mục có sẵn: {stock}")
        return

    log(f"[stock] tạo worktree '{ref}' -> {stock}")
    result = subprocess.run(
        ["git", "-C", str(mod), "worktree", "add", "--detach", str(stock), ref],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if result.returncode != 0:
        raise SystemExit(
            f"Không tạo được Stock worktree từ '{ref}':\n{result.stderr}\n"
            "Kiểm tra tag/branch hoặc truyền --stock <thư mục xv6 Stock có sẵn>."
        )


def install_bench(kernel_dir: Path, source: Path) -> None:
    """Copy the common benchmark program and register it in the guest filesystem."""
    destination = kernel_dir / "user" / f"{PROG}.c"
    if source.resolve() != destination.resolve():
        if not destination.parent.is_dir():
            raise SystemExit(f"Không tìm thấy thư mục user/: {destination.parent}")
        shutil.copyfile(source, destination)

    makefile = kernel_dir / "Makefile"
    text = makefile.read_text()
    if in_uprogs(text, PROG):
        return

    match = re.search(r"(?m)^UPROGS[ \t]*=[ \t]*\\[ \t]*$", text)
    if not match:
        raise SystemExit(
            f"Không tìm thấy dòng UPROGS=\\ trong {makefile}; "
            f"hãy thêm $U/_{PROG} thủ công."
        )

    insert_at = match.end()
    line_ending = "\r\n" if "\r\n" in text else "\n"
    addition = line_ending + f"\t$U/_{PROG} \\"
    text = text[:insert_at] + addition + text[insert_at:]
    makefile.write_text(text)
    log(f"[install] đã thêm $U/_{PROG} vào {makefile}")


def check_installed(kernel_dir: Path) -> None:
    makefile = kernel_dir / "Makefile"
    source = kernel_dir / "user" / f"{PROG}.c"
    if not source.is_file() or not in_uprogs(makefile.read_text(), PROG):
        raise SystemExit(
            f"'{kernel_dir}' chưa có {PROG} trong source/UPROGS. "
            "Dùng --install để cài benchmark vào cả hai cây."
        )


def prebuild_kernel(
    kernel_dir: Path,
    make_cmd: str,
    toolprefix: str | None,
    make_vars: list[str] | None = None,
    clean_first: bool = False,
) -> None:
    """Build kernel/kernel and fs.img once before running QEMU loops."""
    extra_vars = list(make_vars or [])
    if clean_first:
        clean_cmd = [make_cmd, "clean"]
        log(f"[build] {' '.join(clean_cmd)} trong {kernel_dir} ...")
        clean_res = subprocess.run(
            clean_cmd,
            cwd=kernel_dir,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        if clean_res.returncode != 0:
            raise SystemExit(f"Lỗi clean trong {kernel_dir}:\n{clean_res.stdout[-2000:]}")

    cmd = [make_cmd, "-j", str(available_host_cpus()), "kernel/kernel", "fs.img"]
    if toolprefix:
        cmd.append(f"TOOLPREFIX={toolprefix}")
    cmd.extend(extra_vars)
    log(f"[build] {' '.join(cmd)} trong {kernel_dir} ...")
    res = subprocess.run(
        cmd,
        cwd=kernel_dir,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    if res.returncode != 0:
        raise SystemExit(f"Lỗi build trong {kernel_dir}:\n{res.stdout[-2000:]}")


def stop_process_group(process: subprocess.Popen) -> None:
    """Stop make/QEMU and all children without leaving orphan QEMU processes."""
    if process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        process.wait(timeout=5)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        log("[cảnh báo] process QEMU không thoát sau SIGKILL")


def run_qemu_batch(
    kernel_dir: Path,
    ncpu: int,
    workload_commands: list[tuple[str, str]],
    toolprefix: str | None,
    boot_timeout: int,
    run_timeout: int,
    idle_timeout: int,
    make_cmd: str = "make",
    make_vars: list[str] | None = None,
) -> list[tuple[str, str, float, str | None]]:
    """Boot QEMU once for (kernel, ncpu) and run multiple workloads sequentially.

    Returns list of (workload, console_text, wall_seconds, error).
    """
    cmd = [make_cmd, "qemu", f"CPUS={ncpu}"]
    if toolprefix:
        cmd.append(f"TOOLPREFIX={toolprefix}")
    if make_vars:
        cmd.extend(make_vars)

    try:
        process = subprocess.Popen(
            cmd,
            cwd=kernel_dir,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            bufsize=0,
        )
    except OSError as exc:
        msg = f"không chạy được lệnh {' '.join(cmd)}: {exc}"
        return [(w, "", 0.0, msg) for w, _ in workload_commands]

    assert process.stdout is not None
    assert process.stdin is not None
    fd = process.stdout.fileno()
    boot_buf = bytearray()
    boot_error: str | None = None
    started_at = time.monotonic()

    results: list[tuple[str, str, float, str | None]] = []

    try:
        # 1. Wait for xv6 shell prompt once.
        while True:
            if time.monotonic() - started_at > boot_timeout:
                boot_error = f"quá {boot_timeout}s mà xv6 chưa lên shell (build/boot lỗi?)"
                break
            ready, _, _ = select.select([fd], [], [], 0.5)
            if ready:
                chunk = os.read(fd, 65536)
                if not chunk:
                    boot_error = "make/QEMU thoát sớm khi boot (lỗi build hoặc QEMU)"
                    break
                boot_buf.extend(chunk)
            text = boot_buf.decode(errors="replace")
            if PANIC_RE.search(text):
                boot_error = "phát hiện kernel panic/trap khi boot"
                break
            if "init: starting sh" in text and text.rstrip().endswith("$"):
                break
            if process.poll() is not None and not ready:
                boot_error = "make/QEMU thoát trước khi lên shell"
                break

        if boot_error is not None:
            boot_text = boot_buf.decode(errors="replace")
            return [(w, boot_text, 0.0, boot_error) for w, _ in workload_commands]

        # 2. Run each workload in the same QEMU session.
        for idx, (workload, command) in enumerate(workload_commands):
            output = bytearray()
            done_seen = False
            error: str | None = None
            sent_at = last_output_at = time.monotonic()

            try:
                process.stdin.write((command + "\n").encode())
                process.stdin.flush()
            except OSError as exc:
                error = f"không ghi được lệnh vào QEMU: {exc}"

            while error is None:
                now = time.monotonic()
                if now - sent_at > run_timeout:
                    error = f"benchmark chạy quá {run_timeout}s (--run-timeout)"
                    break
                if now - last_output_at > idle_timeout:
                    error = (
                        f"không có output trong {idle_timeout}s "
                        "(kernel treo/deadlock hoặc workload quá lớn)"
                    )
                    break

                ready, _, _ = select.select([fd], [], [], 0.5)
                if ready:
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        error = "make/QEMU thoát sớm giữa chừng"
                        break
                    output.extend(chunk)
                    last_output_at = time.monotonic()

                text = output.decode(errors="replace")
                tail = text[-500:]

                if PANIC_RE.search(text):
                    error = "phát hiện kernel panic/trap"
                    break
                if f"exec {PROG} failed" in text:
                    error = f"xv6 không tìm thấy chương trình {PROG}"
                    break
                if DONE_RE.search(text):
                    done_seen = True
                if done_seen and tail.rstrip().endswith("$"):
                    break

                if not done_seen:
                    command_pos = text.rfind(command)
                    if command_pos >= 0:
                        after_command = text[command_pos + len(command):]
                        if after_command.rstrip().endswith("$"):
                            error = (
                                f"{PROG} thoát mà không in BENCH_DONE "
                                "(sai tham số hoặc lỗi trong guest program)"
                            )
                            break

                if process.poll() is not None and not ready:
                    error = "make/QEMU đã thoát trước khi benchmark hoàn tất"
                    break

            wall_s = time.monotonic() - sent_at
            results.append((workload, output.decode(errors="replace"), wall_s, error))
            if error is not None:
                for rem_w, _ in workload_commands[idx + 1:]:
                    results.append(
                        (rem_w, "", 0.0, f"bỏ qua do lỗi ở workload trước ({workload})")
                    )
                break
    finally:
        stop_process_group(process)

    return results


def _row_key(row: dict[str, str]) -> tuple[str, str, int]:
    return row["kernel"], row["workload"], int(row["cpus"])


def load_resume_state(csv_path: Path, expected_runs: int) -> set[tuple[str, str, int]]:
    """Keep only complete, non-duplicated batches in a resume CSV."""
    if not csv_path.exists():
        return set()

    with csv_path.open(newline="") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames != FIELDS:
            raise SystemExit(
                f"Header của {csv_path} không đúng. Cần đúng các cột: {','.join(FIELDS)}"
            )
        grouped: DefaultDict[tuple[str, str, int], list[dict[str, str]]] = defaultdict(list)
        malformed = 0
        for row in reader:
            try:
                key = _row_key(row)
                run_id = int(row["run"])
                ticks = int(row["time"])
                if key[2] < 1 or run_id < 0 or ticks <= 0:
                    raise ValueError("giá trị ngoài miền hợp lệ")
                grouped[key].append(row)
            except (KeyError, TypeError, ValueError):
                malformed += 1

    retained: list[dict[str, str]] = []
    complete: set[tuple[str, str, int]] = set()
    removed_batches = 0
    for key, rows in grouped.items():
        run_ids = [int(row["run"]) for row in rows]
        if len(rows) == expected_runs and len(set(run_ids)) == expected_runs:
            retained.extend(rows)
            complete.add(key)
        else:
            removed_batches += 1

    with csv_path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(retained)

    if malformed:
        log(f"[resume] bỏ {malformed} dòng CSV không hợp lệ")
    if removed_batches:
        log(f"[resume] xóa {removed_batches} batch thiếu/trùng mẫu để chạy lại")
    return complete


def validate_batch_rows(
    rows: list[tuple[str, str, str, str, str]],
    kernel: str,
    workload: str,
    cpus: int,
    expected_runs: int,
) -> tuple[list[tuple[str, str, str, str, str]], str | None]:
    """Validate a complete guest batch before appending any data to results.csv."""
    if len(rows) != expected_runs:
        return rows, f"thu được {len(rows)}/{expected_runs} mẫu CSV"

    run_ids: list[int] = []
    for row in rows:
        row_kernel, row_workload, row_cpus, row_run, row_time = row
        try:
            actual_cpus = int(row_cpus)
            run_id = int(row_run)
            ticks = int(row_time)
        except ValueError:
            return rows, f"dòng CSV có số không hợp lệ: {row}"
        if (row_kernel, row_workload, actual_cpus) != (kernel, workload, cpus):
            return rows, f"CSV không khớp cấu hình đang chạy: {row}"
        if run_id < 0 or ticks <= 0:
            return rows, f"run/time không hợp lệ: {row}"
        run_ids.append(run_id)

    if len(set(run_ids)) != expected_runs:
        return rows, f"run ID bị trùng: {run_ids}"
    return rows, None


def do_run(
    args: argparse.Namespace,
    kernels: list[tuple[str, Path, list[str], bool]],
    workloads: list[str],
    cpus: list[int],
    csv_path: Path,
) -> None:
    host_cpus = available_host_cpus()
    if max(cpus) > host_cpus:
        log(
            f"[cảnh báo] yêu cầu {max(cpus)} vCPU nhưng process chỉ được chạy trên "
            f"{host_cpus} CPU host; số đo có thể bị ảnh hưởng bởi overcommit."
        )

    totals = parse_totals(args.total)
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    if args.log_dir:
        Path(args.log_dir).mkdir(parents=True, exist_ok=True)

    if args.resume:
        done = load_resume_state(csv_path, args.runs)
        mode = "a" if csv_path.exists() else "w"
    else:
        done = set()
        mode = "w"

    # Prebuild every kernel once up front before interleaving QEMU runs per CPU count.
    for kernel_name, kernel_dir, make_vars, clean_first in kernels:
        has_pending = any(
            (kernel_name, workload, ncpu) not in done
            for ncpu in cpus
            for workload in workloads
        )
        if has_pending:
            prebuild_kernel(
                kernel_dir,
                args.make,
                args.toolprefix,
                make_vars=make_vars,
                clean_first=clean_first,
            )

    failures: list[tuple[str, str]] = []
    with csv_path.open(mode, newline="") as output_file:
        writer = csv.writer(output_file, lineterminator="\n")
        if mode == "w":
            writer.writerow(FIELDS)
            output_file.flush()

        # Interleave kernels at each CPU count so host drift affects both equally.
        for ncpu in cpus:
            for kernel_name, kernel_dir, make_vars, _ in kernels:
                pending: list[tuple[str, str]] = []
                for workload in workloads:
                    key = (kernel_name, workload, ncpu)
                    if key in done:
                        log(f"[bỏ qua] {kernel_name}/{workload}/cpus={ncpu}: đã đủ {args.runs} mẫu")
                        continue
                    command = f"{PROG} {kernel_name} {workload} {ncpu} {args.runs}"
                    if workload in totals:
                        command += f" {totals[workload]}"
                    pending.append((workload, command))

                if not pending:
                    continue

                w_list = ",".join(w for w, _ in pending)
                vars_note = f" ({' '.join(make_vars)})" if make_vars else ""
                log(f"[{kernel_name}]{vars_note} boot QEMU cpus={ncpu} -> chạy [{w_list}] ...")

                batch_results = run_qemu_batch(
                    kernel_dir,
                    ncpu,
                    pending,
                    args.toolprefix,
                    args.boot_timeout,
                    args.run_timeout,
                    args.idle_timeout,
                    args.make,
                    make_vars=make_vars,
                )

                for workload, console, wall_s, error in batch_results:
                    tag = f"{kernel_name}/{workload}/cpus={ncpu}"
                    if args.log_dir:
                        safe_name = f"{kernel_name}_{workload}_{ncpu}.log"
                        (Path(args.log_dir) / safe_name).write_text(console)

                    lines = [line.strip() for line in console.splitlines()]
                    parsed_rows = [
                        match.groups()
                        for line in lines
                        if (match := ROW_RE.fullmatch(line))
                    ]
                    for note in (line for line in lines if line.startswith("# ")):
                        log(f"    {note}")

                    parsed_rows, validation_error = validate_batch_rows(
                        parsed_rows, kernel_name, workload, ncpu, args.runs
                    )
                    error = error or validation_error

                    if error is None:
                        writer.writerows(parsed_rows)
                        output_file.flush()
                        med = statistics.median(int(r[4]) for r in parsed_rows)
                        log(
                            f"    [OK] {tag}: {args.runs} mẫu | "
                            f"median={med:.1f} ticks | wall={wall_s:.1f}s"
                        )
                    else:
                        failures.append((tag, error))
                        log(f"    [LỖI] {tag}: {error}")
                        for line in lines[-15:]:
                            log(f"    | {line}")
                        if not args.keep_going:
                            raise SystemExit(
                                f"Dừng vì lỗi (thêm --keep-going để chạy tiếp). "
                                f"Kết quả hợp lệ đã lưu tại {csv_path}"
                            )

    if failures:
        log(f"{len(failures)} cấu hình lỗi:")
        for tag, error in failures:
            log(f"  - {tag}: {error}")


def load_csv(csv_path: Path):
    """Load positive-time samples as workload -> kernel -> CPUs -> times (ticks)."""
    data = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))
    dropped = 0
    with csv_path.open(newline="") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames != FIELDS:
            raise SystemExit(
                f"Header CSV không hợp lệ. Cần: {','.join(FIELDS)}; "
                f"nhận được: {reader.fieldnames}"
            )
        for row in reader:
            try:
                workload = row["workload"].strip()
                kernel = row["kernel"].strip()
                ncpu = int(row["cpus"])
                ticks = float(row["time"])
                if not workload or not kernel or ncpu < 1 or ticks <= 0:
                    raise ValueError("empty label or invalid value")
            except (KeyError, ValueError, TypeError):
                dropped += 1
                continue
            data[workload][kernel][ncpu].append(ticks)

    if dropped:
        log(f"[cảnh báo] bỏ {dropped} dòng CSV không hợp lệ/time<=0")
    if not data:
        raise SystemExit("CSV không có dữ liệu hợp lệ.")
    return data


def do_plot(
    csv_path: Path,
    out_dir: Path,
    stock_name: str,
    mod_name: str,
    host_cores: int | None,
    ipi_enabled: bool = False,
) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    data = load_csv(csv_path)
    out_dir.mkdir(parents=True, exist_ok=True)
    summary: list[dict] = []
    colors = {stock_name: "tab:blue", mod_name: "tab:orange"}
    mod_label = "Modified (SMP + IPI)" if ipi_enabled else "Modified (SMP)"
    labels = {stock_name: "Stock xv6", mod_name: mod_label}

    for workload in sorted(data):
        per_kernel = data[workload]
        if stock_name not in per_kernel or mod_name not in per_kernel:
            log(
                f"[bỏ qua] workload '{workload}': thiếu dữ liệu "
                f"'{stock_name}' hoặc '{mod_name}'"
            )
            continue

        common_cpus = sorted(set(per_kernel[stock_name]) & set(per_kernel[mod_name]))
        if not common_cpus:
            log(f"[bỏ qua] workload '{workload}': không có CPU count chung")
            continue

        stats = {
            kernel: {
                ncpu: (
                    statistics.median(per_kernel[kernel][ncpu]),
                    min(per_kernel[kernel][ncpu]),
                    max(per_kernel[kernel][ncpu]),
                )
                for ncpu in common_cpus
            }
            for kernel in (stock_name, mod_name)
        }
        same_n_speedup = {
            ncpu: stats[stock_name][ncpu][0] / stats[mod_name][ncpu][0]
            for ncpu in common_cpus
        }
        overlap = {
            ncpu: not (
                stats[mod_name][ncpu][2] < stats[stock_name][ncpu][1]
                or stats[stock_name][ncpu][2] < stats[mod_name][ncpu][1]
            )
            for ncpu in common_cpus
        }

        for ncpu in common_cpus:
            stock_values = per_kernel[stock_name][ncpu]
            mod_values = per_kernel[mod_name][ncpu]
            stock_median, stock_min, stock_max = stats[stock_name][ncpu]
            mod_median, mod_min, mod_max = stats[mod_name][ncpu]
            summary.append(
                {
                    "workload": workload,
                    "cpus": ncpu,
                    "stock_runs": len(stock_values),
                    "mod_runs": len(mod_values),
                    "stock_median_ticks": stock_median,
                    "stock_min_ticks": stock_min,
                    "stock_max_ticks": stock_max,
                    "mod_median_ticks": mod_median,
                    "mod_min_ticks": mod_min,
                    "mod_max_ticks": mod_max,
                    "saved_ticks": round(stock_median - mod_median, 1),
                    "speedup_same_N": round(same_n_speedup[ncpu], 3),
                    "ranges_overlap": overlap[ncpu],
                }
            )

        fig, axes = plt.subplots(2, 2, figsize=(12, 8.5))

        # (1) Execution time: median with min-max whiskers.
        axis = axes[0][0]
        for kernel in (stock_name, mod_name):
            medians = [stats[kernel][ncpu][0] for ncpu in common_cpus]
            lower = [median - stats[kernel][ncpu][1] for median, ncpu in zip(medians, common_cpus)]
            upper = [stats[kernel][ncpu][2] - median for median, ncpu in zip(medians, common_cpus)]
            axis.errorbar(
                common_cpus,
                medians,
                yerr=[lower, upper],
                marker="o",
                capsize=3,
                color=colors[kernel],
                label=labels[kernel],
            )
        axis.set(
            title=f"{workload}: execution time (median, min-max)",
            xlabel="CPUs",
            ylabel="ticks (lower is better)",
        )
        axis.legend()

        # (2) Direct comparison at the same CPU count.
        axis = axes[0][1]
        bars = axis.bar(
            common_cpus,
            [same_n_speedup[ncpu] for ncpu in common_cpus],
            color=["tab:green" if same_n_speedup[ncpu] >= 1 else "tab:red" for ncpu in common_cpus],
        )
        axis.axhline(1, color="black", linestyle="--", linewidth=1)
        for bar, ncpu in zip(bars, common_cpus):
            value = same_n_speedup[ncpu]
            marker = "*" if overlap[ncpu] else ""
            axis.text(
                bar.get_x() + bar.get_width() / 2,
                bar.get_height(),
                f"{value:.2f}{marker}",
                ha="center",
                va="bottom",
                fontsize=8,
            )
        axis.set(
            title="Same-N speedup = T_stock(N) / T_modified(N)",
            xlabel="CPUs",
            ylabel=">1: modified is faster",
        )

        # (3) True per-kernel scalability: each kernel uses its own 1-CPU baseline.
        axis = axes[1][0]
        if 1 in common_cpus:
            for kernel in (stock_name, mod_name):
                baseline = stats[kernel][1][0]
                axis.plot(
                    common_cpus,
                    [baseline / stats[kernel][ncpu][0] for ncpu in common_cpus],
                    marker="o",
                    color=colors[kernel],
                    label=labels[kernel],
                )
            axis.plot(common_cpus, common_cpus, "k--", linewidth=1, label="Ideal")
            axis.set(
                title="Scalability = T_kernel(1) / T_kernel(N)",
                xlabel="CPUs",
                ylabel="parallel speedup",
            )
            axis.legend()
        else:
            axis.text(0.5, 0.5, "Cần dữ liệu 1 CPU để tính scalability", ha="center", va="center")
            axis.set_axis_off()

        # (4) Parallel efficiency uses the same kernel-specific baseline.
        axis = axes[1][1]
        if 1 in common_cpus:
            for kernel in (stock_name, mod_name):
                baseline = stats[kernel][1][0]
                efficiency = [baseline / stats[kernel][ncpu][0] / ncpu for ncpu in common_cpus]
                axis.plot(
                    common_cpus,
                    efficiency,
                    marker="o",
                    color=colors[kernel],
                    label=labels[kernel],
                )
            axis.axhline(1, color="black", linestyle="--", linewidth=1)
            axis.set(
                title="Parallel efficiency = scalability / N",
                xlabel="CPUs",
                ylabel="efficiency",
                ylim=(0, 1.15),
            )
            axis.legend()
        else:
            axis.text(0.5, 0.5, "Cần dữ liệu 1 CPU để tính efficiency", ha="center", va="center")
            axis.set_axis_off()

        for axis in axes.flat:
            if axis.axison:
                axis.set_xticks(common_cpus)
                axis.grid(alpha=0.3)
                if host_cores and host_cores < max(common_cpus):
                    axis.axvline(host_cores + 0.5, color="gray", linestyle=":", linewidth=1)

        if any(overlap.values()):
            fig.text(
                0.5,
                0.005,
                "* Min-max ranges overlap; this is descriptive only, not a statistical significance test.",
                ha="center",
                fontsize=8,
            )
        if host_cores and host_cores < max(common_cpus):
            fig.text(
                0.5,
                0.019,
                f"Đường chấm xám: process chỉ có {host_cores} CPU host khả dụng; "
                "các điểm bên phải có thể bị ảnh hưởng bởi overcommit.",
                ha="center",
                fontsize=8,
            )

        fig.suptitle(f"Stock vs {mod_label} xv6 - workload '{workload}'")
        fig.tight_layout(rect=(0, 0.045, 1, 0.96))
        image_path = out_dir / f"bench_{workload}.png"
        fig.savefig(image_path, dpi=150)
        plt.close(fig)
        log(f"[plot] {image_path}")

    if not summary:
        raise SystemExit(
            "Không có workload nào có đủ dữ liệu Stock và Modified ở cùng số CPU. "
            "Kiểm tra kernel labels trong CSV và --stock-name/--mod-name."
        )

    workloads_with_results = sorted({row["workload"] for row in summary})
    if len(workloads_with_results) > 1:
        fig, axis = plt.subplots(figsize=(8.5, 5.5))
        for workload in workloads_with_results:
            rows = sorted(
                (row for row in summary if row["workload"] == workload),
                key=lambda row: row["cpus"],
            )
            axis.plot(
                [row["cpus"] for row in rows],
                [row["speedup_same_N"] for row in rows],
                marker="o",
                label=workload,
            )
        axis.axhline(1, color="black", linestyle="--", linewidth=1)
        axis.set(
            title=f"Same-N speedup: Stock / {mod_label} (all workloads)",
            xlabel="CPUs",
            ylabel=">1: modified is faster",
        )
        axis.grid(alpha=0.3)
        axis.legend()
        fig.tight_layout()
        image_path = out_dir / "bench_all_workloads.png"
        fig.savefig(image_path, dpi=150)
        plt.close(fig)
        log(f"[plot] {image_path}")

    summary_path = out_dir / "summary.csv"
    fields = list(summary[0].keys())
    with summary_path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        writer.writerows(summary)

    print(
        f"\n{'workload':<10}{'cpus':>5}{'Stock(t)':>11}{'Mod(t)':>11}"
        f"{'Saved(t)':>11}{'Speedup':>10}{'runs':>10}"
    )
    for row in summary:
        run_text = f"{row['stock_runs']}/{row['mod_runs']}"
        print(
            f"{row['workload']:<10}{row['cpus']:>5}"
            f"{row['stock_median_ticks']:>11.1f}{row['mod_median_ticks']:>11.1f}"
            f"{row['saved_ticks']:>+11.1f}{row['speedup_same_N']:>10.2f}{run_text:>10}"
        )
    log(f"[summary] {summary_path}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--mod", default=".", help="thư mục xv6 đã sửa (mặc định: thư mục hiện tại)")
    parser.add_argument(
        "--stock",
        default=None,
        help="thư mục xv6 Stock (mặc định: ../xv6-stock, tự tạo từ --stock-ref)",
    )
    parser.add_argument("--stock-ref", default="baseline-xv6", help="tag/branch Stock trong repo")
    parser.add_argument("--stock-name", default="stock", help="nhãn kernel Stock trong CSV")
    parser.add_argument("--mod-name", default="smp", help="nhãn kernel Modified trong CSV")
    parser.add_argument(
        "--workload",
        default="cpu,alloc,fork,pingpong,burst",
        help="cpu,alloc,fork,file,pingpong,burst",
    )
    parser.add_argument("--cpus", default="1-8", help="danh sách CPU, ví dụ 1-8 hoặc 1,2,4,8")
    parser.add_argument("--runs", type=int, default=5, help="số mẫu cho mỗi cấu hình")
    parser.add_argument(
        "--total",
        action="append",
        default=[],
        metavar="WORKLOAD=N",
        help="ghi đè workload size, ví dụ --total cpu=84000000",
    )
    parser.add_argument("--toolprefix", default=None, help="ví dụ riscv64-linux-gnu-")
    parser.add_argument("--make", default="make", help="lệnh make, ví dụ gmake")
    parser.add_argument(
        "--ipi",
        action="store_true",
        help="build và chạy kernel Modified với IPI=1 (-DIPI_WAKEUP, virt,aclint=on)",
    )
    parser.add_argument(
        "--install",
        action="store_true",
        help="copy user/benchmark.c và thêm $U/_benchmark vào UPROGS của cả hai cây",
    )
    parser.add_argument("--resume", action="store_true", help="bỏ qua batch đã có đủ mẫu hợp lệ")
    parser.add_argument("--keep-going", action="store_true", help="gặp lỗi thì tiếp tục cấu hình kế tiếp")
    parser.add_argument("--boot-timeout", type=int, default=300)
    parser.add_argument("--run-timeout", type=int, default=900)
    parser.add_argument("--idle-timeout", type=int, default=180)
    parser.add_argument("--log-dir", default=None, help="lưu log QEMU từng cấu hình")
    parser.add_argument("--out", default="bench_out", help="thư mục chứa CSV và biểu đồ")
    parser.add_argument("--csv", default=None, help="đường dẫn CSV (mặc định: <out>/results.csv)")
    parser.add_argument("--plot-only", action="store_true", help="chỉ vẽ từ CSV, không chạy QEMU")
    parser.add_argument("--host-cores", type=int, default=None, help="ghi đè số CPU host khả dụng")
    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()

    if args.runs < 1:
        parser.error("--runs phải >= 1")
    for name in ("boot_timeout", "run_timeout", "idle_timeout"):
        if getattr(args, name) < 1:
            parser.error(f"--{name.replace('_', '-')} phải >= 1")
    if args.stock_name == args.mod_name:
        parser.error("--stock-name và --mod-name phải khác nhau")
    if not re.fullmatch(r"[^,\s]+", args.stock_name) or not re.fullmatch(r"[^,\s]+", args.mod_name):
        parser.error("--stock-name/--mod-name không được chứa dấu phẩy hoặc khoảng trắng")

    try:
        cpus = parse_cpus(args.cpus)
        workloads = parse_workloads(args.workload)
        totals = parse_totals(args.total)
    except argparse.ArgumentTypeError as exc:
        parser.error(str(exc))
    args.total = [f"{workload}={number}" for workload, number in totals.items()]

    out_dir = Path(args.out).expanduser().resolve()
    csv_path = Path(args.csv).expanduser().resolve() if args.csv else out_dir / "results.csv"
    out_dir.mkdir(parents=True, exist_ok=True)

    if not args.plot_only:
        mod_dir = Path(args.mod).expanduser().resolve()
        stock_dir = (
            Path(args.stock).expanduser().resolve()
            if args.stock
            else mod_dir.parent / "xv6-stock"
        )
        source = mod_dir / "user" / f"{PROG}.c"
        if not source.is_file():
            raise SystemExit(
                f"Không tìm thấy {source}. Chạy trong thư mục repo hoặc dùng --mod."
            )
        ensure_stock(stock_dir, mod_dir, args.stock_ref)

        for directory in (stock_dir, mod_dir):
            if directory == stock_dir or args.install:
                install_bench(directory, source)
            else:
                check_installed(directory)

        mod_make_vars = ["IPI=1"] if args.ipi else []
        # Clean the modified tree before rebuilding when --ipi is set so object
        # files previously compiled without -DIPI_WAKEUP are not reused.
        kernels = [
            (args.stock_name, stock_dir, [], False),
            (args.mod_name, mod_dir, mod_make_vars, args.ipi),
        ]

        do_run(args, kernels, workloads, cpus, csv_path)

    do_plot(
        csv_path,
        out_dir,
        args.stock_name,
        args.mod_name,
        args.host_cores or available_host_cpus(),
        ipi_enabled=args.ipi,
    )


if __name__ == "__main__":
    main()