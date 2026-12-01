// SPDX-License-Identifier: GPL-2.0-only
/*
 * freq - measure the TSC frequency against CLOCK_MONOTONIC.
 *
 * Usage: freq [seconds]
 *
 * Sleeps for the given time (default DEFAULT_SECS, must be above 0) and
 * prints the TSC delta divided by the CLOCK_MONOTONIC time that elapsed,
 * in MHz. The result is only independent of the TSC when the kernel
 * clocksource is not the TSC. With the TSC as clocksource, both sides come
 * from the same counter and the number means nothing.
 *
 * Feature tested: Secure TSC (tsc-frequency). The "Detected ... MHz" line
 * in dmesg is the value the kernel took from the platform, not a
 * measurement. This program measures the rate the TSC really runs at.
 * When the requested frequency differs from the host TSC rate, a
 * matching result shows the guest TSC is scaled by Secure TSC and not
 * passed through from the host.
 *
 * Exit status: 0 on success, 2 on a bad argument or a failed clock call.
 * The caller judges the printed value.
 */
#define _GNU_SOURCE
#include <linux/types.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <x86intrin.h>

#define DEFAULT_SECS	5.0
#define NSEC_PER_SEC	1000000000ULL

/* Convert a timespec to nanoseconds, so elapsed time is one subtraction. */
static __u64 ts_to_ns(const struct timespec *ts)
{
	return (__u64)ts->tv_sec * NSEC_PER_SEC + ts->tv_nsec;
}

int main(int argc, char **argv)
{
	/* atof() returns 0 for non-numeric input, which the check below
	 * rejects.
	 */
	double secs = argc > 1 ? atof(argv[1]) : DEFAULT_SECS;
	struct timespec start, end, req;
	__u64 t0, t1;
	double elapsed;
	int ret;

	if (secs <= 0) {
		fprintf(stderr, "usage: freq [seconds above 0]\n");
		return 2;
	}

	/* Split the seconds into whole seconds and nanoseconds for
	 * clock_nanosleep().
	 */
	req.tv_sec = (time_t)secs;
	req.tv_nsec = (long)((secs - (long)secs) * NSEC_PER_SEC);

	if (clock_gettime(CLOCK_MONOTONIC, &start)) {
		perror("clock_gettime");
		return 2;
	}

	/* The TSC is read just before and just after the sleep, so the TSC
	 * window matches the monotonic window as closely as possible.
	 */
	t0 = __rdtsc();
	/* Not retried on EINTR: a signal ends the measurement with an error
	 * rather than producing a shorter, wrong window.
	 */
	ret = clock_nanosleep(CLOCK_MONOTONIC, 0, &req, NULL);
	t1 = __rdtsc();

	if (clock_gettime(CLOCK_MONOTONIC, &end)) {
		perror("clock_gettime");
		return 2;
	}
	if (ret) {
		fprintf(stderr, "clock_nanosleep: %s\n", strerror(ret));
		return 2;
	}

	/* Elapsed monotonic seconds. Always above 0, because the sleep
	 * lasted at least secs, so the division below is safe.
	 */
	elapsed = (double)(ts_to_ns(&end) - ts_to_ns(&start)) / NSEC_PER_SEC;

	/* cycles / seconds / 1e6 = MHz */
	printf("%.3f\n", (double)(t1 - t0) / elapsed / 1e6);

	return 0;
}
