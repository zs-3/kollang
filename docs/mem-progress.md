# Kol memory model overhaul — progress

## Current phase

**Phase 0 functional gate: DONE. Overall migration status: PARTIAL pending
the required trunk-branch decision. Phase 1 has not started.**

## Repository state

- Repository: zs-3/kollang.
- Starting commit: e8c9013fb74d841a35928acc49d6dacf78548567.
- GitHub has no branch named main. The configured default branch is
  jules-14546415081099000002-dbb40726.
- Work is isolated on mem-phase0; the configured default branch is untouched.
- Phase 0 changes are committed on mem-phase0. Latest commit:
  f14448c7f6cd9e09c1330cda1a79124aaa06aaa0.
- The supplied strategy requires Phases 0–2 to commit directly to main.
  That exact requirement is not met because main does not exist. Ask the
  repository owner whether to create main from the current default branch
  or use the existing default branch as trunk before starting Phase 1.

## Done

- Added KOL_SANITIZE=1 (AddressSanitizer) and KOL_SANITIZE=thread
  (ThreadSanitizer) compiler flags to kol run and kol build.
- Added tests/run_sanitized.py. It discovers tests/*.kol, tests/std/*.kol
  and tests/mem/*.kol; checks normal output separately; builds and executes
  sanitizer binaries in isolated temporary directories. Python shebang
  scripts are recorded as not applicable instead of false C compile errors.
- Added five .kol/.expected memory regression pairs for prompt cases (b)–(f).
- Added bugs/mem_baseline.md with real ASan/TSan outputs and the current
  issue list.
- Added benchmarks/baseline_arc.md with preserved historical values and
  fresh CI results.
- Rebuilt the concurrency benchmark harness with C source, build.py and
  executable launch wrapper. run.py works independently of the caller's cwd.

## Test gates (GitHub Actions run 46419432521)

- Main suite: **90 passed, 0 failed out of 90**.
- Standard-library suite: **24 passed, 0 failed out of 24**.
- Main ARC benchmarks and the concurrency benchmark suite completed.
- The normal suite passed without weakening or deleting tests.

## Sanitizer baseline (same run)

ASan: 109 targets total — 59 clean, 44 leaking, 2 memory errors, 1 compile
error, and 3 Python shebang scripts not applicable.

Breakdown:
- tests/*.kol: 80 entries; 57 clean, 19 leaking, 1 memory error, 3 scripts
  not applicable. This is 77 actual Kol programs: 57 clean, 19 leaking,
  1 use-after-free.
- tests/std/*.kol: 24 entries; all 24 report leaks.
- tests/mem/*.kol: 2 clean, 1 leak, 1 use-after-free, 1 compile error.

TSan: 9 concurrency targets — 8 clean, 1 memory error. No data-race
classification was emitted. The affected test is concurrency_std_interop.

Reproduction details and exact source locations are in bugs/mem_baseline.md.
The known struct-in-list leak is not reproduced by the minimal fixture and
remains unconfirmed.

## Fresh ARC benchmark results

Measured on Ubuntu 24.04.5 with Python 3.12.16, GCC 13.3.0, Go 1.24.13
and Nim 1.6.14. Main benchmarks were run once by benchmarks/bench.py;
concurrency comparisons use the harness's RUNS=3 medians.

- Main benchmark: fibonacci 0.0020s, 10M loop 0.0007s, string build
  0.0007s, method dispatch 0.0007s; compile time 149ms.
- Concurrency: fan-out (50k tasks) Kol 0.040s / 7.9MB, C 1.040s /
  407.4MB, Go 0.010s / 6.9MB; CPU split and channel comparisons are
  tabulated in benchmarks/baseline_arc.md.
- The sequential-await "spawn" row is not a real spawn benchmark because
  the generated Kol program uses a plain call compiled as a direct call.

## Known issues / gate status

- Phase 0 functional gate is complete and baseline reports are committed.
- Git strategy remains pending: there is no main branch, so Phase 0 work
  sits on mem-phase0 rather than directly on main. Do not start Phase 1
  until the owner resolves the trunk branch.
- Existing ARC defects remain visible by design; Phase 3's target will be
  zero leaks, double frees and use-after-free after the ownership rewrite.
- Current minimal repro (d) does not reproduce the reported list-of-struct
  leak. Keep it, but don't claim that leak has been confirmed or fixed.
- No data ownership changes or allocator work have started.
