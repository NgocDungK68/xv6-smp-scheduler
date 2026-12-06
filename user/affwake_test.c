#include "kernel/types.h"
#include "kernel/schedstats.h"
#include "user/user.h"

#define WORKERS 4
#define ROUNDS  1000
#define BLOCK   128

struct command {
  int round;
  uint mask;
  char data[BLOCK];
};

struct result {
  int round;
  int before;
  int after;
  int settled;
  int data_ok;
};

static int
allowed(uint mask, int cpu)
{
  return cpu >= 0 && cpu < NCPU && (mask & (1U << cpu)) != 0;
}

static int
read_full(int fd, void *buf, int size)
{
  int offset = 0;

  while (offset < size) {
    int n = read(fd, (char *)buf + offset, size - offset);

    if (n <= 0)
      return -1;

    offset += n;
  }

  return 0;
}

static int
write_full(int fd, const void *buf, int size)
{
  int offset = 0;

  while (offset < size) {
    int n = write(fd, (const char *)buf + offset, size - offset);

    if (n <= 0)
      return -1;

    offset += n;
  }

  return 0;
}

static char
pattern(int id, int round, int index)
{
  return (char)((id + round + index) & 0xFF);
}

static void
worker(int id, int startfd, int ackfd, uint mask)
{
  if (sched_setaffinity(0, mask) < 0)
    exit(1);

  if (pause(1) < 0)
    exit(1);

  for (int round = 0; round < ROUNDS; round++) {
    struct command cmd;
    struct result r;

    r.round = round;
    r.before = getcpu();
    r.after = -1;
    r.settled = -1;
    r.data_ok = 1;

    // Verify the current affinity before waiting.
    if (!allowed(mask, r.before)) {
      printf("BEFORE FAIL: worker=%d round=%d cpu=%d\n", id, round, r.before);
      exit(1);
    }

    // Notify parent that this worker is ready.
    if (write_full(ackfd, &r.before, sizeof(r.before)) < 0)
      exit(1);

    // Wait for parent to update affinity and send data.
    if (read_full(startfd, &cmd, sizeof(cmd)) < 0)
      exit(1);

    // Observe CPU immediately after reading the pipe.
    r.after = getcpu();

    if (cmd.round != round)
      r.data_ok = 0;

    for (int j = 0; j < BLOCK; j++) {
      if (cmd.data[j] != pattern(id, round, j)) {
        r.data_ok = 0;
        break;
      }
    }

    // Check affinity again after a scheduling opportunity.
    if (pause(1) < 0)
      exit(1);

    r.settled = getcpu();

    if (write_full(ackfd, &r, sizeof(r)) < 0)
      exit(1);

    if (!r.data_ok || !allowed(cmd.mask, r.settled))
      exit(1);

    mask = cmd.mask;
  }

  close(startfd);
  close(ackfd);
  exit(0);
}

int
main(void)
{
  struct sched_stats stats;

  int cpus[NCPU];
  int ncpu = 0;

  int start[WORKERS][2];
  int ack[WORKERS][2];
  int pids[WORKERS];
  int before[WORKERS];

  int created = 0;
  int completed = 0;
  int stopped = 0;

  int passed = 0;
  int failures = 0;
  int immediate_errors = 0;
  int affinity_errors = 0;
  int data_errors = 0;
  int cpu_changes = 0;

  printf("=== COMBINED AFFINITY WAKEUP TEST ===\n");

  // Validate Scheduler Statistics API V2.
  if (sched_getstats(&stats, sizeof(stats)) < 0 ||
      stats.version != SCHED_STATS_VERSION || stats.size != sizeof(stats)) {
    printf("ERROR: scheduler statistics API mismatch\n");
    exit(1);
  }

  for (int i = 0; i < NCPU; i++) {
    if (stats.online_mask & (1U << i))
      cpus[ncpu++] = i;
  }

  if (ncpu == 0) {
    printf("ERROR: no online CPU\n");
    exit(1);
  }

  printf("API version: %d\n", stats.version);
  printf("Online mask: 0x%x\n", stats.online_mask);
  printf("Online CPUs: %d\n", ncpu);
  printf("IPI enabled: %s\n", (stats.features & SCHED_FEAT_IPI) ? "YES" : "NO");

  printf("Workers=%d rounds=%d block=%d\n", WORKERS, ROUNDS, BLOCK);

  // Create pipes sequentially to respect NOFILE.
  for (int i = 0; i < WORKERS; i++) {
    if (pipe(start[i]) < 0) {
      failures++;
      stopped = 1;
      break;
    }

    if (pipe(ack[i]) < 0) {
      close(start[i][0]);
      close(start[i][1]);
      failures++;
      stopped = 1;
      break;
    }

    int pid = fork();

    if (pid < 0) {
      close(start[i][0]);
      close(start[i][1]);
      close(ack[i][0]);
      close(ack[i][1]);
      failures++;
      stopped = 1;
      break;
    }

    if (pid == 0) {
      // Close inherited pipes belonging to other workers.
      for (int j = 0; j < i; j++) {
        close(start[j][1]);
        close(ack[j][0]);
      }

      close(start[i][1]);
      close(ack[i][0]);

      worker(i, start[i][0], ack[i][1], 1U << cpus[i % ncpu]);

      exit(1);
    }

    close(start[i][0]);
    close(ack[i][1]);

    pids[i] = pid;
    created++;
  }

  for (int round = 0; round < ROUNDS && !stopped; round++) {

    // Wait for READY from every worker.
    for (int i = 0; i < WORKERS; i++) {
      uint oldmask = 1U << cpus[(round + i) % ncpu];

      if (read_full(ack[i][0], &before[i], sizeof(before[i])) < 0 ||
          !allowed(oldmask, before[i])) {
        printf("READY FAIL: worker=%d round=%d\n", i, round);
        failures++;
        stopped = 1;
        break;
      }
    }

    if (stopped)
      break;

    // Give workers an opportunity to block in pipe read.
    if (pause(2) < 0) {
      failures++;
      stopped = 1;
      break;
    }

    // Update affinity and wake every worker.
    for (int i = 0; i < WORKERS; i++) {
      struct command cmd;

      cmd.round = round;
      cmd.mask = 1U << cpus[(round + i + 1) % ncpu];

      for (int j = 0; j < BLOCK; j++)
        cmd.data[j] = pattern(i, round, j);

      if (sched_setaffinity(pids[i], cmd.mask) < 0) {
        printf("SET FAIL: worker=%d round=%d\n", i, round);
        failures++;
        stopped = 1;
        break;
      }

      if (write_full(start[i][1], &cmd, sizeof(cmd)) < 0) {
        printf("WRITE FAIL: worker=%d round=%d\n", i, round);
        failures++;
        stopped = 1;
        break;
      }
    }

    if (stopped)
      break;

    // Collect results from every worker.
    for (int i = 0; i < WORKERS; i++) {
      struct result r;
      uint mask = 1U << cpus[(round + i + 1) % ncpu];

      if (read_full(ack[i][0], &r, sizeof(r)) < 0) {
        printf("ACK FAIL: worker=%d round=%d\n", i, round);
        failures++;
        stopped = 1;
        break;
      }

      int ok = 1;

      if (r.round != round || r.before != before[i])
        ok = 0;

      if (!r.data_ok) {
        data_errors++;
        ok = 0;
      }

      if (!allowed(mask, r.after)) {
        immediate_errors++;
        ok = 0;
      }

      if (!allowed(mask, r.settled)) {
        affinity_errors++;
        ok = 0;
      }

      if (r.before != r.settled)
        cpu_changes++;

      if (ok) {
        passed++;
      } else {
        printf("CHECK FAIL: worker=%d round=%d mask=0x%x\n", i, round, mask);
        printf("CPU before=%d after=%d settled=%d data=%d\n", r.before, r.after,
               r.settled, r.data_ok);

        failures++;
        stopped = 1;
        break;
      }
    }

    if ((round + 1) % 100 == 0) {
      printf("Progress: %d/%d rounds, checks=%d\n", round + 1, ROUNDS, passed);
    }
  }

  // Terminate workers on failure and close all pipes.
  for (int i = 0; i < created; i++) {
    if (stopped)
      kill(pids[i]);

    close(start[i][1]);
    close(ack[i][0]);
  }

  for (int i = 0; i < created; i++) {
    int status = -1;

    if (wait(&status) > 0 && status == 0)
      completed++;
  }

  int expected = WORKERS * ROUNDS;
  int expected_changes = ncpu > 1 ? expected : 0;

  int ok = !stopped && failures == 0 && immediate_errors == 0 &&
           affinity_errors == 0 && data_errors == 0 && passed == expected &&
           completed == WORKERS && cpu_changes == expected_changes;

  printf("\n=== FINAL SUMMARY ===\n");
  printf("Online CPUs: %d\n", ncpu);
  printf("Combined checks: %d/%d\n", passed, expected);
  printf("Failures: %d\n", failures);
  printf("Immediate affinity errors: %d\n", immediate_errors);
  printf("Post-schedule affinity errors: %d\n", affinity_errors);
  printf("Data mismatches: %d\n", data_errors);
  printf("Workers completed: %d/%d\n", completed, WORKERS);
  printf("Observed CPU changes: %d/%d\n", cpu_changes, expected_changes);

  if (ncpu == 1)
    printf("Inter-CPU migration: N/A (single CPU)\n");
  else
    printf("Inter-CPU migration: %s\n",
           cpu_changes == expected_changes ? "PASS" : "FAIL");

  printf("COMBINED AFFINITY WAKEUP TEST: %s\n", ok ? "PASS" : "FAIL");

  exit(ok ? 0 : 1);
}
