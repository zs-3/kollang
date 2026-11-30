# ARC baseline (pre-value-model)

The figures below are copied from existing repository reports. They are
historical baseline values, not measurements rerun by this commit.

## Main benchmark record

Source: benchmarks/results.md, dated 2026-09-21. Times are seconds.

| Benchmark | Kol | Python | C | Kol/C |
|---|---:|---:|---:|---:|
| fibonacci_30 | 0.0051 | 0.2262 | 0.0052 | 0.99x |
| loop_10million | 0.0023 | 1.7119 | 0.0023 | 0.99x |
| string_build | 0.0026 | 0.0206 | 0.0023 | 1.12x |
| method_dispatch | 0.0023 | 0.2075 | 0.0024 | 0.93x |

Recorded fibonacci.kol compile time: 283ms.

## Concurrency benchmark record

Sources: benchmarks/concurrency/results.md and run.log. The raw log reports
per-run ranges; the summary says median of seven. No source date is recorded.

| Benchmark | Kol | C | Go | Nim |
|---|---:|---:|---:|---:|
| Real 50k-task fan-out | 0.038s / 8.1MB | 2.29s | 0.052s / 8.6MB | — |
| CPU split (2 tasks) | ~1.161s | ~1.144s | ~1.389s | ~1.148s |
| CPU split (8 tasks) | ~1.269s | ~1.152s | ~1.420s | ~1.176s |
| CPU split (256 tasks) | ~1.154s | ~1.156s | ~1.412s | ~1.187s |
| Channel, cap 1, 200k messages | 0.132s | 7.892s | 0.039s | 8.105s |
| Buffered channel, cap 1024, 1M messages | 0.223s | — | 0.073s | — |
| Spawn+join, 50k sequential | 0.001s* | 2.481s | 0.034s | 2.559s |

*The existing report says await f(x) on a plain call is compiled as a direct
call, so this is not a real spawn benchmark. Task fan-out is the meaningful
spawn comparison.

## Fresh rerun status

The Phase 0 workflow runs benchmarks/bench.py and uploads its new report.
The concurrency measurement script expects a launch wrapper and prebuilt
binaries absent from the repository, so its fresh rerun remains outstanding.
