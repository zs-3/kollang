# ARC baseline (pre-value-model)

This file preserves both the repository's earlier measurements and the
fresh CI measurements collected for Phase 0. Times are seconds; lower is
better. ARC remains the implementation under test—no value-model changes
have been made.

## Historical main benchmark record

Source: benchmarks/results.md, dated 2026-09-21.

| Benchmark | Kol | Python | C | Kol/C |
|---|---:|---:|---:|---:|
| fibonacci_30 | 0.0051 | 0.2262 | 0.0052 | 0.99x |
| loop_10million | 0.0023 | 1.7119 | 0.0023 | 0.99x |
| string_build | 0.0026 | 0.0206 | 0.0023 | 1.12x |
| method_dispatch | 0.0023 | 0.2075 | 0.0024 | 0.93x |

Recorded fibonacci.kol compile time: 283ms.

## Fresh main benchmark — 2026-11-30

Source: Phase 0 GitHub Actions run
https://github.com/zs-3/kollang/actions/runs/46419432521
Commit: f14448c7f6cd9e09c1330cda1a79124aaa06aaa0

Environment: Ubuntu 24.04.5, Python 3.12.16, GCC 13.3.0,
Go 1.24.13, Nim 1.6.14.

| Benchmark | Kol | Python | C | Kol/C |
|---|---:|---:|---:|---:|
| fibonacci_30 | 0.0020 | 0.0747 | 0.0018 | 1.08x |
| loop_10million | 0.0007 | 0.5829 | 0.0006 | 1.09x |
| string_build | 0.0007 | 0.0087 | 0.0006 | 1.16x |
| method_dispatch | 0.0007 | 0.0669 | 0.0006 | 1.08x |

Fresh compile time for fibonacci.kol: **149ms**.

## Historical concurrency record

Sources: benchmarks/concurrency/results.md and benchmarks/concurrency/run.log.
The original report says median of seven runs; its run date is not recorded.

| Benchmark | Kol | C | Go | Nim |
|---|---:|---:|---:|---:|
| Real 50k-task fan-out | 0.038s / 8.1MB | 2.29s | 0.052s / 8.6MB | — |
| CPU split (2 tasks) | ~1.161s | ~1.144s | ~1.389s | ~1.148s |
| CPU split (8 tasks) | ~1.269s | ~1.152s | ~1.420s | ~1.176s |
| CPU split (256 tasks) | ~1.154s | ~1.156s | ~1.412s | ~1.187s |
| Channel, cap 1, 200k messages | 0.132s | 7.892s | 0.039s | 8.105s |
| Buffered channel, cap 1024, 1M messages | 0.223s | — | 0.073s | — |
| Spawn+join, 50k sequential | 0.001s* | 2.481s | 0.034s | 2.559s |

*The original report says await f(x) on a plain call is compiled to a direct
call, so its sequential spawn row is not a real spawn benchmark.

## Fresh concurrency benchmarks — 2026-11-30

The Phase 0 workflow rebuilt the Kol, C, Go and Nim executables and ran the
existing comparison harness with RUNS=3 (wall-time medians below). The raw
JSON report is the kol-phase0-benchmark-reports artifact on the workflow run
linked above.

| Benchmark | Kol | C | Go | Nim |
|---|---:|---:|---:|---:|
| Sequential await/direct-call row, 50k | 0.000s* | 1.880s | 0.020s | 3.180s |
| CPU split, 1 worker | 1.880s | 1.880s | 2.300s | 1.910s |
| CPU split, 2 workers | 0.940s | 0.940s | 1.150s | 0.950s |
| CPU split, 8 workers | 0.570s | 0.510s | 0.630s | 0.530s |
| CPU split, 256 workers | 0.500s | 0.500s | 0.620s | 0.560s |
| Channel, capacity 1, 200k messages | 0.100s | 0.880s | 0.020s | 0.890s |
| 50k-task fan-out | 0.040s / 7.9MB | 1.040s / 407.4MB | 0.010s / 6.9MB | — |
| Buffered channel, capacity 1024, 1M messages | 0.180s | — | 0.040s | — |

*The Kol sequential-await row is not a spawn benchmark: gen_kol.py generates
await noop(i), which this compiler emits as a direct call. Use the true
50k-task fan-out row to compare task-spawn overhead.

The results show genuine tradeoffs. Kol's CPU split is close to C at 1, 2
and 256 workers, while C is faster at 8 workers. Kol's channel handoff is
faster than this C/Nim condition-variable baseline but slower than Go.
Kol's 50k-task fan-out is much faster than this pthread-per-task C baseline,
but slower than Go. The C fan-out baseline reached 407.4MB RSS.

## Reproducibility

Phase 0 adds benchmarks/concurrency/bench.c, build.py and an executable
launch wrapper; run.py now resolves its working directory independently of
the caller's current directory. The concurrency benchmark artifacts are
uploaded by the CI workflow. No value-model code or allocator was introduced
for these measurements.
