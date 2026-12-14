// Workload for checking LAVD's greedy flag outside CS2.
//   greedy_wl sleeper <secs> <period_us> <work_us> <out.csv>
//     periodic light task (comm wl_sleeper): wake at absolute times, spin work_us,
//     record wake latency (actual - target). Prints percentiles and runqueue wait.
//   greedy_wl hog <n> <secs>
//     n CPU spinners (comm wl_hog) that never sleep.
#define _GNU_SOURCE
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#include <sys/prctl.h>
#include <sys/wait.h>

static long long now_ns(void)
{
	struct timespec ts;
	clock_gettime(CLOCK_MONOTONIC, &ts);
	return ts.tv_sec * 1000000000LL + ts.tv_nsec;
}

static long long run_delay_ns(void)
{
	long long run, delay = 0;
	FILE *f = fopen("/proc/thread-self/schedstat", "r");
	if (f) {
		if (fscanf(f, "%lld %lld", &run, &delay) != 2)
			delay = 0;
		fclose(f);
	}
	return delay;
}

static int cmp(const void *a, const void *b)
{
	long long x = *(const long long *)a, y = *(const long long *)b;
	return (x > y) - (x < y);
}

static int sleeper(int secs, long period_us, long work_us, const char *out)
{
	long n_max = (long)secs * 1000000 / period_us + 16, n = 0;
	long long *lat = calloc(n_max, sizeof(*lat));
	long long period = period_us * 1000, work = work_us * 1000;
	long long start, end, next, t, d0, d1;
	struct timespec ts;

	prctl(PR_SET_NAME, "wl_sleeper");
	prctl(PR_SET_TIMERSLACK, 1);
	d0 = run_delay_ns();
	start = now_ns();
	end = start + (long long)secs * 1000000000LL;
	next = start + period;
	while (next < end && n < n_max) {
		ts.tv_sec = next / 1000000000LL;
		ts.tv_nsec = next % 1000000000LL;
		clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &ts, NULL);
		t = now_ns();
		lat[n++] = t - next;
		while (now_ns() - t < work)
			;
		next += period;
		if (now_ns() > next)	/* overran a whole period: resync */
			next = now_ns() + period;
	}
	d1 = run_delay_ns();

	FILE *f = fopen(out, "w");
	if (f) {
		fprintf(f, "lat_ns\n");
		for (long i = 0; i < n; i++)
			fprintf(f, "%lld\n", lat[i]);
		fclose(f);
	}
	qsort(lat, n, sizeof(*lat), cmp);
	double sum = 0;
	for (long i = 0; i < n; i++)
		sum += lat[i];
#define P(q) (lat[(long)((n - 1) * (q))] / 1000.0)
	printf("wakes %ld  lat_us mean %.1f p50 %.1f p90 %.1f p99 %.1f p99.9 %.1f max %.1f  "
	       "rq_wait_per_wake_us %.1f\n", n, sum / n / 1000.0, P(0.5), P(0.9), P(0.99),
	       P(0.999), lat[n - 1] / 1000.0, (d1 - d0) / 1000.0 / n);
	return 0;
}

static int hogs(int nr, int secs)
{
	for (int i = 0; i < nr; i++) {
		if (fork() == 0) {
			prctl(PR_SET_NAME, "wl_hog");
			long long end = now_ns() + (long long)secs * 1000000000LL;
			volatile unsigned long x = 0;
			while (now_ns() < end)
				for (int j = 0; j < 100000; j++)
					x++;
			_exit(0);
		}
	}
	while (wait(NULL) > 0)
		;
	return 0;
}

int main(int argc, char **argv)
{
	if (argc == 6 && !strcmp(argv[1], "sleeper"))
		return sleeper(atoi(argv[2]), atol(argv[3]), atol(argv[4]), argv[5]);
	if (argc == 4 && !strcmp(argv[1], "hog"))
		return hogs(atoi(argv[2]), atoi(argv[3]));
	fprintf(stderr, "usage: %s sleeper <secs> <period_us> <work_us> <out.csv>\n"
			"       %s hog <n> <secs>\n", argv[0], argv[0]);
	return 1;
}
