# Kol memory model overhaul — progress

## Current phase

**Phase 0 functional gate: DONE. Phase 1: generated value ownership implementation in progress.**

## Repository state

- Repository: zs-3/kollang.
- Starting commit: e8c9013fb74d841a35928acc49d6dacf78548567.
- A new main branch was created from the completed Phase 0 commit history.
  Continue the memory overhaul directly on main.
- The configured default branch is still
  jules-14546415081099000002-dbb40726. Branch creation does not change
  GitHub's default-branch setting; switch it to main in Settings -> Branches
  when ready.
- mem-phase0 is preserved as a backup/reference branch at the Phase 0 head.
- The Phase 0 workflow runs on pushes to both main and mem-phase0.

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
- The branch strategy is now established: main is the work branch and
  mem-phase0 remains as the recovery/reference branch. The repository
  default-branch setting should be switched to main in GitHub Settings.
- Existing ARC defects remain visible by design; Phase 3's target will be
  zero leaks, double frees and use-after-free after the ownership rewrite.
- Current minimal repro (d) does not reproduce the reported list-of-struct
  leak. Keep it, but don't claim that leak has been confirmed or fixed.
- No data ownership changes or allocator work have started.


## Phase 1 started

- Added the pure recursive ownership planner in `compiler/ownership.py`.
- Added unit tests for primitive, string, shared-handle, list, struct, enum,
  recursive-list-of-struct, opaque, optional, and fallible type shapes.
- Documented the ownership contract and the implementation boundary in
  `docs/mem-phase1.md`.
- CI runs ownership planner unit tests before the existing functional gates.
- This first slice changes compiler metadata only. Generated C ownership
  behavior is not yet changed, and no Phase 0 sanitizer finding is claimed
  fixed.

 
### Phase 1 implementation update

- Removed per-string reference counts from `KolStrHeap`; strings now use
  explicit deep clone and drop operations.
- Added generic runtime array clone/drop callbacks and generated type-specific
  wrappers for lists.
- Added recursive struct clone/drop glue and active-variant enum payload glue.
- Routed variable initialization, assignment, field construction, list push,
  indexed replacement, borrowed return values, task transfer, and string
  concatenation through explicit clone/drop operations where the current type
  information is available.
- Concurrency handles remain separately refcounted shared runtime objects.
- The full static ownership checker, arena/allocator work, and all-expression
  temporary cleanup are not complete. Sanitizer results must determine which
  of these paths are actually correct before widening the scope.
