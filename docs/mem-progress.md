# Kol compile-time ownership and memory-model progress

This file tracks implementation and validation for the compile-time ownership
migration. The authoritative implementation and regression tests live in
`compiler/ownership.py`, `compiler/ownership_liveness.py`, and the ownership
test modules.

## Completed work

- Added compile-time ownership planning and flow-sensitive last-use analysis.
- Added `kol check --copies` source-located implicit-copy reporting and
  `--strict-copies` rejection. Trivial scalar copies remain allowed.
- Added branch-join, loop, match-arm, defer, closure-capture, shadowing, and
  mutable/readonly parameter regression coverage.
- Added explicit `mut` parameter pointer lowering, const-pointer readonly
  borrows for owning parameters, immutable-caller rejection, and duplicate
  mutable-argument alias rejection.
- Fixed same-scope shadowing such as `let s = s + "x"` with distinct C owner
  names and cleanup.
- Integrated `tests/test_ownership*.py` and
  `tests/test_runtime_ownership.py` into `tests/run_tests.py`.

## Latest verified CI checkpoint

Workflow [46891788453](https://github.com/zs-3/kollang/actions/runs/46891788453)
for commit `8b1dec822598375081fc3f1dc87ea7871b1bc535` completed successfully:
compiler/ownership analysis tests, main suite, standard-library suite,
strict ASan/TSan sweep, memory benchmarks, and build-concurrency benchmarks
all passed.

## Controlled ARC comparison

The benchmark compares the `mem-phase0` ARC baseline
(`484a989186ec2744fd63a0f1a2f01cf962184e59`) with the ownership implementation.
Seven measured runs after warm-up:

| Workload | ARC median | Ownership median | Ratio |
|---|---:|---:|---:|
| Readonly list parameter, 200k calls | 0.680421 ms | 0.673980 ms | 0.991x |
| Clone/push/drop, 50k calls | 2.573119 ms | 2.525630 ms | 0.982x |

The tested readonly ABI changed from by-value `kol_array_t` to
`const kol_array_t *`. These matched workloads show no regression. The
historical 4.2 ms to 6.1 ms slowdown was not reproduced; its original
source/build/run conditions are unavailable, so no root cause is claimed.
No allocator/arena/slab optimization was added without measured evidence.

## Current follow-up

- Expand direct data-flow regression coverage for select-arm control flow.
- Continue auditing branch, loop, match, defer, and closure ownership edges.
- Keep full compiler, stdlib, ASan, and TSan CI gates enabled; do not weaken
  sanitizer or correctness tests.
