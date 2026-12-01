// SPDX-License-Identifier: GPL-2.0-only
/*
 * hwbp - check that a hardware write breakpoint fires on every write.
 *
 * Arms a perf hardware breakpoint on a variable, enables it only around
 * NR_WRITES writes to the variable and prints how many times it fired.
 *
 * Feature tested: SEV-SNP debug-swap. SEV_STATUS bit 7 only says it is
 * enabled; this shows it works. Without debug-swap, the guest's DR7
 * accesses go through the hypervisor via #VC. With it, the debug
 * registers are part of the guest's own state, so a breakpoint armed
 * here must fire on every write to the variable. A wrong count means
 * the guest debug state is not working as promised.
 *
 * Exit status: 0 if it fired exactly NR_WRITES times, 1 if the count is
 * different, 2 if a perf call or read() failed.
 */
#define _GNU_SOURCE
#include <linux/hw_breakpoint.h>
#include <linux/perf_event.h>
#include <stdio.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/syscall.h>
#include <unistd.h>

/* One hit is expected per write. Fewer means lost breakpoints, more
 * means unexpected hits; both are failures.
 */
#define NR_WRITES	1000

/* The breakpoint target. It is static and never read, so the compiler
 * could drop the stores; barrier() below keeps each one.
 */
static long target;

/* Empty asm with a memory clobber: the compiler must assume memory may
 * change here, so it cannot merge or remove the stores to target.
 */
static inline void barrier(void)
{
	asm volatile("" : : : "memory");
}

int main(void)
{
	struct perf_event_attr attr;
	long long count = 0;
	int fd, i;

	memset(&attr, 0, sizeof(attr));
	attr.type = PERF_TYPE_BREAKPOINT;
	attr.size = sizeof(attr);
	/* Created disabled, so setup and read() are not counted as writes. */
	attr.disabled = 1;
	attr.bp_type = HW_BREAKPOINT_W;
	attr.bp_addr = (unsigned long)&target;
	/* A long is 8 bytes on x86_64, so this watches exactly target. */
	attr.bp_len = HW_BREAKPOINT_LEN_8;

	/* pid 0, cpu -1: watch this thread wherever it runs. */
	fd = syscall(SYS_perf_event_open, &attr, 0, -1, -1, 0);
	if (fd < 0) {
		perror("perf_event_open(HW_BREAKPOINT)");
		return 2;
	}

	if (ioctl(fd, PERF_EVENT_IOC_ENABLE, 0)) {
		perror("PERF_EVENT_IOC_ENABLE");
		return 2;
	}

	/* Each iteration is one write. Every write should trap once. */
	for (i = 0; i < NR_WRITES; i++) {
		target = i;
		barrier();
	}

	if (ioctl(fd, PERF_EVENT_IOC_DISABLE, 0)) {
		perror("PERF_EVENT_IOC_DISABLE");
		return 2;
	}

	/* For a counting event, read() returns the number of hits. */
	if (read(fd, &count, sizeof(count)) != sizeof(count)) {
		perror("read");
		return 2;
	}
	close(fd);

	printf("%lld\n", count);

	return count == NR_WRITES ? 0 : 1;
}
