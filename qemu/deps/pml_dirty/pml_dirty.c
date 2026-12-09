// SPDX-License-Identifier: GPL-2.0-or-later
/*
 * pml_dirty - dirty a memory working set in a verifiable pattern
 *
 * Guest-side helper of the kvm_amd_pml_migration tp-qemu test.
 *
 * Why this exists
 * ===============
 * The test live-migrates a guest while the host counts the PML buffer
 * flushes of its vCPUs.
 * Page Modification Logging (PML) only logs a page when it is written, so
 * the guest has to keep writing memory during the migration. Just as
 * important, the test must show that no write was lost: if the dirty
 * logging done by the hardware (PML) or by KVM is wrong, a page that was
 * modified in the guest is not copied again and the destination keeps a
 * stale copy. This helper produces the writes and checks for that.
 *
 * What it does
 * ============
 * The helper maps an anonymous working set of N pages and sweeps over it
 * until it is told to stop. In sweep number E, page i is stamped, one page
 * after the other, with the pair { epoch = E, index = i }. Before the first
 * sweep every page carries { epoch = 0, index = i }.
 *
 * When SIGUSR1 arrives the helper completes the page store it is doing and
 * stops, at position P of sweep E. A consistent memory image then looks
 * like this:
 *
 *   pages 0 .. P       epoch E      (already written by sweep E)
 *   pages P+1 .. N-1   epoch E - 1  (not yet reached by sweep E)
 *
 * and every page still carries its own index. A page with any other
 * content is a modification that was lost on the way to the destination.
 *
 * Write pattern
 * =============
 * The helper writes page after page. When a rate is given, it sleeps after
 * every PACE_PAGES pages to keep the average at that rate. The rate has to
 * stay below the migration speed: if the guest dirties memory faster than
 * the migration copies it, the migration never converges.
 *
 * Usage
 * =====
 *   pml_dirty -s <size in MiB> [-r <rate in MiB/s>]
 *
 *   -s  working set size, 1 .. MAX_SIZE_MIB
 *   -r  average write rate, up to MAX_RATE_MIB; 0 or omitted means
 *       "as fast as possible"
 *
 * Output (one line each, flushed immediately, parsed by the test):
 *   READY pages=<n> page_size=<bytes>
 *   RESULT PASS|FAIL pages=<n> epoch=<E> pos=<P> bad=<count>
 *
 * Diagnostics for bad pages go to stderr. Exit status is EXIT_SUCCESS on
 * PASS and EXIT_FAILURE on FAIL, on a usage error or on a setup failure.
 *
 * The program is a standalone helper that the test builds inside the
 * guest with plain gcc. It is not a kselftest, so it does not use
 * kselftest.h; its READY/RESULT lines are the protocol with the test.
 */
#include <errno.h>
#include <inttypes.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/timerfd.h>
#include <unistd.h>

/* Units: bytes in one MiB, nanoseconds in one second. */
#define MIB			(1024ULL * 1024ULL)
#define NSEC_PER_SEC		1000000000ULL

/*
 * Upper limits for -s (1 TiB) and -r (1 TiB/s). They catch a mistyped
 * value early and keep the size and rate arithmetic far from overflow.
 */
#define MAX_SIZE_MIB		(1ULL << 20)
#define MAX_RATE_MIB		(1ULL << 20)

/*
 * Pages written between two sleeps of the rate limiter. With 4 KiB pages,
 * 256 pages is 1 MiB, small enough for a smooth write rate.
 */
#define PACE_PAGES		256

/* Do not flood the log if a whole working set is corrupted. */
#define MAX_REPORTED_BAD	8

/*
 * Marker stored at the start of every page. Two 64-bit words are enough:
 * dirty tracking works on whole pages, so touching one cache line of a
 * page makes the page dirty just as touching all of it would.
 */
struct page_tag {
	_Atomic uint64_t epoch;	/* sweep that wrote the page last */
	_Atomic uint64_t index;	/* position of the page in the working set */
};

/*
 * Set to 1 by the SIGUSR1 handler, checked by the writer loop. 0 means
 * "keep writing", 1 means "finish the current page and stop".
 */
static volatile sig_atomic_t stop_requested;

/*
 * Called by the kernel when the test sends SIGUSR1 (kill -USR1 <pid>).
 * It only sets the flag. Anything more (printf, malloc, ...) is not safe
 * to do inside a signal handler.
 */
static void handle_usr1(int sig)
{
	(void)sig;		/* the signal number is not needed */
	stop_requested = 1;
}

/*
 * parse_ull - parse a plain decimal number
 * @str: string from the command line
 * @val: where the result is stored
 *
 * Reject empty strings, trailing garbage and values that do not fit.
 * Return 0 on success, -1 on error.
 */
static int parse_ull(const char *str, unsigned long long *val)
{
	char *end;

	/* Clear the global error code, strtoull() sets it only on failure. */
	errno = 0;
	/* Base 10. On return, end points just past the parsed digits. */
	*val = strtoull(str, &end, 10);
	/* Fail on overflow, on no digits, or on trailing junk such as "12x". */
	if (errno || end == str || *end != '\0')
		return -1;
	return 0;
}

/*
 * parse_args - parse and validate the command line
 * @argc: argument count from main()
 * @argv: argument vector from main()
 * @size_mib: working set size in MiB, mandatory
 * @rate_mib: average write rate in MiB/s, 0 means unthrottled
 *
 * Return 0 on success, -1 on any usage error.
 */
static int parse_args(int argc, char **argv, unsigned long long *size_mib,
		      unsigned long long *rate_mib)
{
	int opt;

	*size_mib = 0;		/* 0 means "not given", which is an error */
	*rate_mib = 0;		/* 0 means "no rate limit" */
	/* "s:" and "r:" are the options; the ":" means each takes a value. */
	while ((opt = getopt(argc, argv, "s:r:")) != -1) {
		switch (opt) {
		case 's':
			/* optarg holds the text after -s, e.g. "1024". */
			if (parse_ull(optarg, size_mib))
				return -1;
			break;
		case 'r':
			if (parse_ull(optarg, rate_mib))
				return -1;
			break;
		default:	/* unknown option */
			return -1;
		}
	}

	/* The program takes options only; reject anything left over. */
	if (optind != argc)
		return -1;
	/* Size is mandatory and must be within the limit. */
	if (*size_mib == 0 || *size_mib > MAX_SIZE_MIB)
		return -1;
	/* Rate is optional, but if given it must be within the limit. */
	if (*rate_mib > MAX_RATE_MIB)
		return -1;
	return 0;
}

/* Return a pointer to the marker at the start of page @idx of @buf. */
static struct page_tag *tag_at(char *buf, size_t page_size, size_t idx)
{
	/* buf is a byte pointer, so idx * page_size moves to page idx. */
	return (struct page_tag *)(buf + idx * page_size);
}

/*
 * verify - check the whole working set against the expected image
 * @buf: start of the working set
 * @nr_pages: number of pages in the working set
 * @page_size: size of one page in bytes
 * @epoch: sweep that was running when the writer stopped
 * @pos: last page written in that sweep
 *
 * Pages 0..@pos must carry @epoch and pages @pos+1.. must carry
 * @epoch - 1. Every page must carry its own index. The "@epoch - 1" case
 * cannot underflow: with @epoch == 0 no sweep has started, @pos is the
 * last page and the second range is empty.
 *
 * Return the number of bad pages; the first MAX_REPORTED_BAD are
 * described on stderr.
 */
static size_t verify(char *buf, size_t nr_pages, size_t page_size,
		     uint64_t epoch, size_t pos)
{
	size_t i, bad = 0;
	uint64_t expected, got_epoch, got_index;

	for (i = 0; i < nr_pages; i++) {
		struct page_tag *tag = tag_at(buf, page_size, i);

		/* Pages up to the stop position belong to this sweep. */
		expected = (i <= pos) ? epoch : epoch - 1;
		got_epoch = atomic_load_explicit(&tag->epoch,
						 memory_order_relaxed);
		got_index = atomic_load_explicit(&tag->index,
						 memory_order_relaxed);
		/* Good only if both the epoch and the index match. */
		if (got_epoch == expected && got_index == i)
			continue;

		if (bad < MAX_REPORTED_BAD)
			fprintf(stderr,
				"page %zu: epoch %" PRIu64 " index %" PRIu64
				", expected epoch %" PRIu64 "\n",
				i, got_epoch, got_index, expected);
		bad++;
	}
	return bad;
}

int main(int argc, char **argv)
{
	unsigned long long size_mib, rate_mib, bytes, pages_per_sec = 0;
	uint64_t epoch = 0, chunk_ns = 0, ticks;
	size_t page_size, nr_pages, i, pos, bad, in_chunk = 0;
	struct sigaction sa;
	struct itimerspec its;
	int tfd = -1;
	long sys_page_size;
	char *buf;

	/* Read -s and -r. On any error, print usage and exit. */
	if (parse_args(argc, argv, &size_mib, &rate_mib)) {
		fprintf(stderr, "Usage: %s -s <size MiB> [-r <rate MiB/s>]\n",
			argv[0]);
		return EXIT_FAILURE;
	}

	/* A page must be able to hold the marker, and sysconf() can fail. */
	sys_page_size = sysconf(_SC_PAGESIZE);	/* usually 4096 on x86 */
	if (sys_page_size < (long)sizeof(struct page_tag)) {
		fprintf(stderr, "Unusable page size %ld\n", sys_page_size);
		return EXIT_FAILURE;
	}
	page_size = sys_page_size;

	/*
	 * size_mib is at most 2^20, so this cannot overflow 64 bits, but
	 * the result may still be too large for a 32-bit size_t.
	 */
	bytes = size_mib * MIB;		/* MiB -> bytes */
	if (bytes > SIZE_MAX) {
		fprintf(stderr, "Working set of %llu MiB is too large\n",
			size_mib);
		return EXIT_FAILURE;
	}
	nr_pages = bytes / page_size;	/* bytes -> number of pages */

	/*
	 * rate_mib is at most MAX_RATE_MIB, so the product cannot overflow.
	 * The result is only zero for a page size above 1 MiB, which no
	 * supported system has, but a zero would make the division by
	 * pages_per_sec fault, so make it impossible.
	 */
	if (rate_mib) {
		/* Convert the rate from MiB/s to pages/s. */
		pages_per_sec = rate_mib * MIB / page_size;
		if (!pages_per_sec)
			pages_per_sec = 1;
		/* Time PACE_PAGES pages should take, in ns. */
		chunk_ns = PACE_PAGES * NSEC_PER_SEC / pages_per_sec;
	}

	/* Reserve the working set. Pages are only backed once touched. */
	buf = mmap(NULL, nr_pages * page_size, PROT_READ | PROT_WRITE,
		   MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
	if (buf == MAP_FAILED) {
		perror("mmap");
		return EXIT_FAILURE;
	}

	/*
	 * Initial pass: populate every page, which also makes sure the
	 * guest really backs the whole working set, and write epoch 0.
	 */
	for (i = 0; i < nr_pages; i++) {
		struct page_tag *tag = tag_at(buf, page_size, i);

		atomic_store_explicit(&tag->epoch, 0, memory_order_relaxed);
		atomic_store_explicit(&tag->index, i, memory_order_relaxed);
	}

	/*
	 * Install the handler without SA_RESTART so that a blocking call
	 * such as the pacing sleep returns as soon as the signal arrives.
	 */
	memset(&sa, 0, sizeof(sa));	/* flags = 0, so no SA_RESTART */
	sa.sa_handler = handle_usr1;
	sigemptyset(&sa.sa_mask);
	if (sigaction(SIGUSR1, &sa, NULL)) {
		perror("sigaction");
		return EXIT_FAILURE;
	}

	/*
	 * Tell the test the working set is populated and writing starts.
	 * The test waits for this exact line. fflush() sends it out now,
	 * because stdout is buffered when it goes to a file or pipe.
	 */
	printf("READY pages=%zu page_size=%zu\n", nr_pages, page_size);
	fflush(stdout);

	/*
	 * If SIGUSR1 already arrived, the loop below is skipped and the
	 * initial image (epoch 0, everything "written") is what gets
	 * verified, hence pos starts at the last page.
	 */
	pos = nr_pages - 1;
	if (pages_per_sec) {
		/* A periodic timer: one tick per chunk of PACE_PAGES pages. */
		tfd = timerfd_create(CLOCK_MONOTONIC, 0);
		if (tfd < 0) {
			perror("timerfd_create");
			return EXIT_FAILURE;
		}
		its.it_interval.tv_sec = chunk_ns / NSEC_PER_SEC;
		its.it_interval.tv_nsec = chunk_ns % NSEC_PER_SEC;
		its.it_value = its.it_interval;
		if (timerfd_settime(tfd, 0, &its, NULL)) {
			perror("timerfd_settime");
			return EXIT_FAILURE;
		}
	}

	/* Keep sweeping over the working set until the test sends SIGUSR1. */
	while (!stop_requested) {
		epoch++;	/* a new sweep, with a new epoch number */
		for (i = 0; i < nr_pages; i++) {
			struct page_tag *tag = tag_at(buf, page_size, i);

			/* This store is what dirties page i. */
			atomic_store_explicit(&tag->epoch, epoch,
					      memory_order_relaxed);
			pos = i;	/* remember how far this sweep got */

			/* After PACE_PAGES pages, sleep to keep the rate. */
			if (pages_per_sec && ++in_chunk == PACE_PAGES) {
				in_chunk = 0;
				/*
				 * Wait for the next tick. Ticks missed while
				 * the guest was paused are merged into one.
				 * EINTR means SIGUSR1, checked below.
				 */
				if (read(tfd, &ticks, sizeof(ticks)) < 0 &&
				    errno != EINTR) {
					perror("read");
					return EXIT_FAILURE;
				}
			}

			/*
			 * Test the flag only after the store, so that the
			 * page at @pos is always completely written when
			 * the loop stops.
			 */
			if (stop_requested)
				break;
		}
	}

	/* Check every page and print the verdict for the test to read. */
	bad = verify(buf, nr_pages, page_size, epoch, pos);
	printf("RESULT %s pages=%zu epoch=%" PRIu64 " pos=%zu bad=%zu\n",
	       bad ? "FAIL" : "PASS", nr_pages, epoch, pos, bad);
	fflush(stdout);

	/* The mapping is released by the kernel when the process exits. */
	return bad ? EXIT_FAILURE : EXIT_SUCCESS;
}
