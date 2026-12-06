#!/usr/bin/env python3
"""
bench_all.py - Chạy benchmark Stock xv6 vs SMP Scheduler (1..8 CPU) rồi vẽ biểu đồ.

Một file làm cả hai việc:
  1) RUN : với mỗi kernel x workload x số CPU -> mở QEMU, gõ lệnh `benchmark ...`
           trong shell xv6, thu các dòng CSV  -> results.csv
  2) PLOT: đọc results.csv -> bảng tóm tắt + biểu đồ PNG + summary.csv

Chạy trong thư mục gốc của repo (xv6-smp-scheduler):

    # chạy + vẽ (stock tự tạo từ tag baseline-xv6 bằng git worktree)
    python3 bench_all.py --workload cpu,alloc,fork,pingpong,burst --cpus 1-8 --runs 5

    # chỉ định thư mục stock có sẵn
    python3 bench_all.py --stock ~/xv6-stock --mod .

    # chỉ vẽ lại từ CSV có sẵn (không chạy QEMU)
    python3 bench_all.py --plot-only --csv results.csv

    # chạy thử nhanh
    python3 bench_all.py --workload burst --cpus 1,2,4 --runs 2 --out quick

Yêu cầu: qemu-system-riscv64 (>= 7.2), toolchain riscv64, python3, matplotlib.
Đơn vị thời gian = tick của xv6. Speedup so sánh Stock/Modified luôn tính TẠI CÙNG
số CPU:  speedup(N) = T_stock(N) / T_modified(N)   (>1 nghĩa là modified nhanh hơn).
"""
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

ROW_RE = re.compile(r"^CSV,([^,\s]+),([^,\s]+),(\d+),(\d+),(\d+)\s*$")
FIELDS = ["kernel", "workload", "cpus", "run", "time"]
PROG = "benchmark"  # user/benchmark.c -> $U/_benchmark


# --------------------------------------------------------------------------
# Tiện ích
# --------------------------------------------------------------------------
def parse_cpus(s):
    out = []
    for part in s.split(","):
        if "-" in part:
            a, b = part.split("-")
            out += range(int(a), int(b) + 1)
        else:
            out.append(int(part))
    return sorted(set(out))


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def in_uprogs(text, prog):
    return re.search(r"\$U/_" + re.escape(prog) + r"(?![A-Za-z0-9_])", text) is not None


def ensure_stock(stock, mod, ref):
    """Nếu thư mục stock chưa có thì tạo bằng `git worktree add` từ tag/branch `ref`."""
    if os.path.isdir(stock):
        return
    log(f"[stock] tạo worktree '{ref}' -> {stock}")
    r = subprocess.run(["git", "-C", mod, "worktree", "add", "--detach", stock, ref],
                       capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit(f"Không tạo được worktree stock từ '{ref}':\n{r.stderr}\n"
                 f"Hãy dùng --stock <thư mục xv6 gốc> hoặc --stock-ref <tag/branch>.")


def install_bench(kdir, source):
    """Copy benchmark.c vào kernel dir và thêm $U/_benchmark vào UPROGS nếu thiếu."""
    dst = os.path.join(kdir, "user", PROG + ".c")
    if os.path.abspath(dst) != os.path.abspath(source):
        shutil.copyfile(source, dst)
    mk = os.path.join(kdir, "Makefile")
    with open(mk) as f:
        text = f.read()
    if not in_uprogs(text, PROG):
        new = text.replace("UPROGS=\\\n", "UPROGS=\\\n\t$U/_" + PROG + "\\\n", 1)
        if new == text:
            sys.exit(f"Không thấy 'UPROGS=\\' trong {mk}; hãy thêm $U/_{PROG} thủ công.")
        with open(mk, "w") as f:
            f.write(new)
        log(f"[install] đã thêm $U/_{PROG} vào {mk}")


def check_installed(kdir):
    with open(os.path.join(kdir, "Makefile")) as f:
        ok = in_uprogs(f.read(), PROG)
    if not ok or not os.path.exists(os.path.join(kdir, "user", PROG + ".c")):
        sys.exit(f"'{kdir}' chưa có {PROG}. Chạy lại với --install.")


# --------------------------------------------------------------------------
# RUN: một phiên QEMU
# --------------------------------------------------------------------------
def run_qemu(kdir, ncpu, command, toolprefix, boot_to, run_to, idle_to, make_cmd="make"):
    """Trả về (log, lỗi); lỗi = None nếu thành công."""
    cmd = [make_cmd, "qemu", f"CPUS={ncpu}"]
    if toolprefix:
        cmd.append(f"TOOLPREFIX={toolprefix}")
    p = subprocess.Popen(cmd, cwd=kdir, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, start_new_session=True)
    fd = p.stdout.fileno()
    buf, sent, err = "", False, None
    t_start = time.time()
    t_sent = t_last = t_start
    try:
        while True:
            now = time.time()
            if not sent and now - t_start > boot_to:
                err = f"quá {boot_to}s mà xv6 chưa lên shell (build/boot lỗi?)"
                break
            if sent and now - t_sent > run_to:
                err = f"benchmark chạy quá {run_to}s (--run-timeout)"
                break
            if sent and now - t_last > idle_to:
                err = f"không có output trong {idle_to}s (kernel treo/deadlock, hoặc total quá lớn)"
                break
            ready, _, _ = select.select([fd], [], [], 1.0)
            if ready:
                chunk = os.read(fd, 65536)
                if not chunk:
                    err = "make/QEMU thoát sớm (lỗi build? xem --log-dir)"
                    break
                buf += chunk.decode(errors="replace")
                t_last = time.time()
            if not sent and "init: starting sh" in buf and buf.rstrip().endswith("$"):
                try:
                    p.stdin.write((command + "\n").encode())
                    p.stdin.flush()
                except OSError:
                    err = "không ghi được lệnh vào QEMU"
                    break
                sent = True
                t_sent = t_last = time.time()
            if re.search(r"^(panic|usertrap|kerneltrap)", buf, re.M):
                err = "kernel panic / trap"
                break
            if f"exec {PROG} failed" in buf:
                err = f"xv6 không tìm thấy chương trình {PROG}"
                break
            if re.search(r"^BENCH_DONE", buf, re.M):
                break
            if sent:
                pos = buf.rfind(command)
                if pos >= 0 and buf[pos + len(command):].rstrip().endswith("$"):
                    err = f"{PROG} thoát mà không in BENCH_DONE (sai tham số? xem dòng 'usage')"
                    break
    finally:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(p.pid, sig)
                p.wait(timeout=5)
                break
            except Exception:
                continue
    return buf, err


def load_done(csv_path):
    """Các cấu hình (kernel, workload, cpus) đã có đủ dữ liệu trong CSV -> để --resume."""
    done = defaultdict(int)
    if os.path.exists(csv_path):
        with open(csv_path, newline="") as f:
            for r in csv.DictReader(f):
                done[(r["kernel"], r["workload"], int(r["cpus"]))] += 1
    return done


def do_run(args, kernels, workloads, cpus, csv_path):
    host = os.cpu_count() or 1
    if max(cpus) > host:
        log(f"[cảnh báo] máy host chỉ có {host} core nhưng chạy tới {max(cpus)} CPU: "
            f"speedup ở mức đó phản ánh QEMU/host, không phải kernel.")
    totals = dict(t.split("=") for t in args.total)
    done = load_done(csv_path) if args.resume else {}
    mode = "a" if (args.resume and os.path.exists(csv_path)) else "w"
    if args.log_dir:
        os.makedirs(args.log_dir, exist_ok=True)

    failures = []
    with open(csv_path, mode, newline="") as out:
        w = csv.writer(out, lineterminator="\n")
        if mode == "w":
            w.writerow(FIELDS)
        for kname, kdir in kernels:
            for wl in workloads:
                for n in cpus:
                    if done.get((kname, wl, n), 0) >= args.runs:
                        log(f"[bỏ qua] {kname}/{wl}/cpus={n} đã có đủ {args.runs} lần")
                        continue
                    cmd = f"{PROG} {kname} {wl} {n} {args.runs}"
                    if wl in totals:
                        cmd += f" {totals[wl]}"
                    tag = f"{kname}/{wl}/cpus={n}"
                    log(f"[{kname}] {wl} cpus={n} ...")
                    text, err = run_qemu(kdir, n, cmd, args.toolprefix, args.boot_timeout,
                                         args.run_timeout, args.idle_timeout, args.make)
                    if args.log_dir:
                        with open(os.path.join(args.log_dir, f"{kname}_{wl}_{n}.log"), "w") as lf:
                            lf.write(text)
                    lines = [l.strip() for l in text.splitlines()]
                    rows = [m.groups() for m in map(ROW_RE.match, lines) if m]
                    for note in (l for l in lines if l.startswith("# ")):
                        log(f"    {note}")
                    for r in rows:
                        w.writerow(r)
                    out.flush()
                    if err or not rows:
                        err = err or "không thu được dòng CSV nào"
                        failures.append((tag, err))
                        log(f"    [LỖI] {tag}: {err}")
                        for l in lines[-15:]:
                            log(f"    | {l}")
                        if not args.keep_going:
                            sys.exit(f"Dừng vì lỗi (thêm --keep-going để chạy tiếp). "
                                     f"Kết quả đã đo nằm ở {csv_path}")
    if failures:
        log(f"{len(failures)} cấu hình lỗi:")
        for tag, err in failures:
            log(f"  - {tag}: {err}")


# --------------------------------------------------------------------------
# PLOT
# --------------------------------------------------------------------------
def load_csv(path):
    data = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))  # wl -> kernel -> cpus -> [t]
    dropped = 0
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            t = float(r["time"])
            if t <= 0:
                dropped += 1
                continue
            data[r["workload"].strip()][r["kernel"].strip()][int(r["cpus"])].append(t)
    if dropped:
        log(f"[cảnh báo] bỏ {dropped} dòng time<=0 (tăng --total để đo chính xác hơn)")
    if not data:
        sys.exit("CSV không có dữ liệu hợp lệ.")
    return data


def do_plot(csv_path, out_dir, stock_name, mod_name, host_cores):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    data = load_csv(csv_path)
    os.makedirs(out_dir, exist_ok=True)
    summary = []
    colors = {stock_name: "tab:blue", mod_name: "tab:orange"}
    labels = {stock_name: "Stock xv6", mod_name: "Modified (SMP)"}
    wls = sorted(data)

    for wl in wls:
        per = data[wl]
        if stock_name not in per or mod_name not in per:
            log(f"[bỏ qua] workload '{wl}': thiếu kernel '{stock_name}' hoặc '{mod_name}'")
            continue
        ns = sorted(set(per[stock_name]) & set(per[mod_name]))
        st = {k: {n: (statistics.median(per[k][n]), min(per[k][n]), max(per[k][n])) for n in ns}
              for k in (stock_name, mod_name)}
        sp = {n: st[stock_name][n][0] / st[mod_name][n][0] for n in ns}
        ov = {n: not (st[mod_name][n][2] < st[stock_name][n][1]
                      or st[stock_name][n][2] < st[mod_name][n][1]) for n in ns}
        for n in ns:
            a, b = st[stock_name][n], st[mod_name][n]
            summary.append(dict(workload=wl, cpus=n, stock_median=a[0], stock_min=a[1], stock_max=a[2],
                                mod_median=b[0], mod_min=b[1], mod_max=b[2],
                                speedup_same_N=round(sp[n], 3), ranges_overlap=ov[n]))

        fig, ax = plt.subplots(2, 2, figsize=(12, 8.5))
        # (1) thời gian
        a = ax[0][0]
        for k in (stock_name, mod_name):
            med = [st[k][n][0] for n in ns]
            a.errorbar(ns, med, yerr=[[m - st[k][n][1] for m, n in zip(med, ns)],
                                      [st[k][n][2] - m for m, n in zip(med, ns)]],
                       marker="o", capsize=3, color=colors[k], label=labels[k])
        a.set(title=f"{wl}: execution time (median, min-max)", xlabel="CPUs",
              ylabel="ticks (lower = better)")
        # (2) speedup cùng N
        a = ax[0][1]
        a.bar(ns, [sp[n] for n in ns], color=["tab:green" if sp[n] >= 1 else "tab:red" for n in ns])
        a.axhline(1, color="k", ls="--", lw=1)
        for n in ns:
            a.text(n, sp[n] + 0.01, f"{sp[n]:.2f}" + ("" if not ov[n] else "*"),
                   ha="center", fontsize=8)
        a.set(title="same-N speedup = T_stock / T_modified  (* = ranges overlap)",
              xlabel="CPUs", ylabel=">1: modified faster")
        # (3) speedup tự thân, chuẩn hoá theo T_stock(1)
        a = ax[1][0]
        if 1 in ns:
            t1 = st[stock_name][1][0]
            for k in (stock_name, mod_name):
                a.plot(ns, [t1 / st[k][n][0] for n in ns], marker="o", color=colors[k], label=labels[k])
            a.plot([1, max(ns)], [1, max(ns)], "k--", lw=1, label="Ideal")
            a.set(title="scalability vs T_stock(1 CPU)", xlabel="CPUs", ylabel="T_stock(1) / T(N)")
            a.legend()
        else:
            a.axis("off")
        # (4) efficiency
        a = ax[1][1]
        if 1 in ns:
            t1 = st[stock_name][1][0]
            for k in (stock_name, mod_name):
                a.plot(ns, [t1 / st[k][n][0] / n for n in ns], marker="o", color=colors[k], label=labels[k])
            a.axhline(1, color="k", ls="--", lw=1)
            a.set(title="efficiency = speedup / N", xlabel="CPUs", ylim=(0, 1.15))
        else:
            a.axis("off")
        for a in ax.flat:
            a.set_xticks(ns)
            a.grid(alpha=0.3)
            if host_cores and host_cores < max(ns) and a.axison:
                a.axvline(host_cores + 0.5, color="gray", ls=":", lw=1)
        ax[0][0].legend()
        if host_cores and host_cores < max(ns):
            fig.text(0.5, 0.005, f"Đường chấm xám: host chỉ có {host_cores} core; "
                                 f"bên phải đường này kết quả không phản ánh đúng kernel.",
                     ha="center", fontsize=9)
        fig.suptitle(f"Stock vs Modified scheduler - workload '{wl}'")
        fig.tight_layout(rect=(0, 0.02, 1, 0.97))
        png = os.path.join(out_dir, f"bench_{wl}.png")
        fig.savefig(png, dpi=140)
        plt.close(fig)
        log(f"[plot] {png}")

    # ảnh tổng hợp: speedup cùng N của mọi workload
    s_wls = sorted({r["workload"] for r in summary})
    if len(s_wls) > 1:
        fig, a = plt.subplots(figsize=(8, 5))
        for wl in s_wls:
            rr = [r for r in summary if r["workload"] == wl]
            a.plot([r["cpus"] for r in rr], [r["speedup_same_N"] for r in rr], marker="o", label=wl)
        a.axhline(1, color="k", ls="--", lw=1)
        a.set(title="same-N speedup (Stock / Modified) - all workloads", xlabel="CPUs",
              ylabel=">1: modified faster")
        a.grid(alpha=0.3)
        a.legend()
        fig.tight_layout()
        png = os.path.join(out_dir, "bench_all_workloads.png")
        fig.savefig(png, dpi=140)
        plt.close(fig)
        log(f"[plot] {png}")

    # bảng + CSV tóm tắt
    spath = os.path.join(out_dir, "summary.csv")
    with open(spath, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(summary[0]) if summary else ["none"], lineterminator="\n")
        w.writeheader()
        w.writerows(summary)
    print(f"\n{'workload':<10}{'cpus':>5}{'stock':>9}{'modified':>10}{'speedup':>9}  overlap")
    for r in summary:
        print(f"{r['workload']:<10}{r['cpus']:>5}{r['stock_median']:>9.1f}{r['mod_median']:>10.1f}"
              f"{r['speedup_same_N']:>9.2f}  {'yes' if r['ranges_overlap'] else ''}")
    log(f"[summary] {spath}")


# --------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mod", default=".", help="thư mục xv6 đã sửa (mặc định: thư mục hiện tại)")
    ap.add_argument("--stock", default=None,
                    help="thư mục xv6 gốc (mặc định: <mod>/../xv6-stock, tự tạo từ --stock-ref)")
    ap.add_argument("--stock-ref", default="baseline-xv6", help="tag/branch của stock xv6 trong repo")
    ap.add_argument("--stock-name", default="stock")
    ap.add_argument("--mod-name", default="smp")
    ap.add_argument("--workload", default="cpu,alloc,fork,pingpong,burst",
                    help="cpu,alloc,fork,file,pingpong,burst")
    ap.add_argument("--cpus", default="1-8")
    ap.add_argument("--runs", type=int, default=5)
    ap.add_argument("--total", action="append", default=[], metavar="WORKLOAD=N",
                    help="ghi đè khối lượng, vd --total cpu=84000000")
    ap.add_argument("--toolprefix", default=None, help="vd riscv64-linux-gnu-")
    ap.add_argument("--make", default="make", help="lệnh make (vd gmake)")
    ap.add_argument("--install", action="store_true",
                    help="copy user/benchmark.c sang kernel stock và thêm vào UPROGS")
    ap.add_argument("--resume", action="store_true", help="bỏ qua cấu hình đã có đủ dữ liệu trong CSV")
    ap.add_argument("--keep-going", action="store_true", help="gặp lỗi thì chạy tiếp")
    ap.add_argument("--boot-timeout", type=int, default=300)
    ap.add_argument("--run-timeout", type=int, default=900)
    ap.add_argument("--idle-timeout", type=int, default=180)
    ap.add_argument("--log-dir", default=None, help="lưu log đầy đủ từng phiên QEMU")
    ap.add_argument("--out", default="bench_out", help="thư mục chứa CSV + biểu đồ")
    ap.add_argument("--csv", default=None, help="đường dẫn CSV (mặc định: <out>/results.csv)")
    ap.add_argument("--plot-only", action="store_true", help="chỉ vẽ từ CSV, không chạy QEMU")
    ap.add_argument("--host-cores", type=int, default=None,
                    help="số core thật của host (mặc định: os.cpu_count())")
    args = ap.parse_args()

    os.makedirs(args.out, exist_ok=True)
    csv_path = args.csv or os.path.join(args.out, "results.csv")

    if not args.plot_only:
        mod = os.path.abspath(os.path.expanduser(args.mod))
        stock = os.path.abspath(os.path.expanduser(args.stock)) if args.stock \
            else os.path.join(os.path.dirname(mod), "xv6-stock")
        source = os.path.join(mod, "user", PROG + ".c")
        if not os.path.exists(source):
            sys.exit(f"Không thấy {source}. Chạy script trong thư mục gốc repo hoặc dùng --mod.")
        ensure_stock(stock, mod, args.stock_ref)
        for d in (stock, mod):
            if args.install or d == stock:
                install_bench(d, source)
            else:
                check_installed(d)
        do_run(args, [(args.stock_name, stock), (args.mod_name, mod)],
               args.workload.split(","), parse_cpus(args.cpus), csv_path)

    do_plot(csv_path, args.out, args.stock_name, args.mod_name, args.host_cores or os.cpu_count())


if __name__ == "__main__":
    main()
