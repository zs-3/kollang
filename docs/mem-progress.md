# Kol memory model overhaul — progress

## Current phase

**Phase 0 functional gate: DONE. Phase 1 implementation is in progress on `mem-phase1`.**

## Repository state

- Repository: zs-3/kollang.
- Starting commit: e8c9013fb74d841a35928acc49d6dacf78548567.
- A new main branch was created from the completed Phase 0 commit history.
  Phase 1 is isolated on mem-phase1; draft review PR #17 targets main.
- The configured default branch is still
  jules-14546415081099000002-dbb40726. Branch creation does not change
  GitHub's default-branch setting; switch it to main in Settings -> Branches
  when ready.
- mem-phase0 is preserved as a backup/reference branch at the Phase 0 head.
- The memory regression workflow runs on pushes to main, mem-phase0 and mem-phase1.

## Phase 1 in progress

- Work is isolated on `mem-phase1`; Phase 0 remains untouched on `main` and `mem-phase0`.
- The initial ownership slice is implemented: source-level struct field type metadata, recursive clone/drop helpers for structs, strings, handles and typed lists, plus element-aware array clone/free helpers.
- Struct/list ownership is handled on value copies, constructors, borrowed returns, task/future transfers, resource-bearing field/index assignment, and nested list-of-struct paths.
- Regression coverage is in tests/phase1_struct_ownership.kol and covers nested structs, standalone and nested struct lists, string/list fields, struct returns, task transfer, self-assignment, nested field updates and list-element replacement.
- Latest validation: workflow run 46436715175 passed. Main suite 91/91, stdlib suite 24/24 and benchmark jobs succeeded; the Phase 1 regression passed normal execution and ASan.
- The full sanitizer sweep still reports the existing project baseline: ASan 62 clean, 44 leaking, 1 memory error and 3 not-applicable scripts; TSan 8 clean and 1 memory error. The known concurrency finding remains in tests/concurrency_std_interop.kol.

## Phase 0 done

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

## Test gates

Phase 0 baseline run 46419432521:
- Main suite: **90 passed, 0 failed out of 90**.
- Standard-library suite: **24 passed, 0 failed out of 24**.

Latest Phase 1 run 46436715175:
- Main suite: **91 passed, 0 failed out of 91**.
- Standard-library suite: **24 passed, 0 failed out of 24**.
- Main and concurrency benchmark jobs completed successfully.
- The Phase 1 ownership regression passed normal execution and ASan.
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
- Branch strategy: main is the Phase 0 integration base, mem-phase0 is the untouched recovery/reference branch, and mem-phase1 is the isolated Phase 1 work branch. Draft PR #17 targets main.
- The repository default-branch setting still points to the old Jules branch and must be switched to main manually in GitHub Settings.
- Existing ARC defects remain visible by design; Phase 3's target will be
  zero leaks, double frees and use-after-free after the ownership rewrite.
- Current minimal repro (d) does not reproduce the reported list-of-struct
  leak. Keep it, but don't claim that leak has been confirmed or fixed.
- Phase 1 initial slice: recursive struct clone/drop glue, list fields in struct layouts, task transfer, aggregate assignment and struct/list-of-struct ownership regression coverage. This does not remove string ARC or claim the full ownership migration is complete.
- Allocator redesign and removal of ARC have not started.
