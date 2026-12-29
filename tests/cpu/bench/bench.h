#ifndef MESI_EX_BENCH_H
#define MESI_EX_BENCH_H

int benchmark(unsigned threads, unsigned size, unsigned repeats);
int run_threads(unsigned threads, void (*worker)(unsigned, unsigned));
void sync_threads(void);

#ifdef TIER_BENCH
#include <stddef.h>
// One contiguous work set per process. The mapping lives until exit.
void *tier_arena(size_t bytes);
#define release_data(ptr) ((void)(ptr))
#else
#define release_data(ptr) free(ptr)
#endif

#endif
