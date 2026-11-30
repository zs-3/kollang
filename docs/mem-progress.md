# Kol memory model overhaul — progress

## Current phase

**Phase 0 — sanitizer harness and ARC baseline: PARTIAL. Gate not passed.**

## Repository state

- Repository: zs-3/kollang.
- Starting commit: e8c9013fb74d841a35928acc49d6dacf78548567.
- No branch named main exists. The default branch is
  jules-14546415081099000002-dbb40726.
- Work is isolated on mem-phase0, created from the default branch. The
  default branch is untouched.
- The requested plan says Phases 0–2 commit directly to main. That exact
  strategy cannot be followed until main exists or the user selects the
  existing default branch as trunk.

## Done

- Added KOL_SANITIZE=1 for AddressSanitizer and KOL_SANITIZE=thread for
  ThreadSanitizer in both kol run and kol build.
- Added tests/run_sanitized.py. It discovers tests/*.kol, tests/std/*.kol
  and tests/mem/*.kol; compares normal output separately; then builds and
  runs each program in isolated sanitizer processes.
- Added five .kol/.expected memory regression pairs for cases (b)–(f).
- Added the ARC sanitizer baseline and provenance-labelled benchmark record.

## Next

1. Complete python3 tests/run_tests.py and record its exact summary.
2. Complete python3 tests/run_std_tests.py and record its exact summary.
3. Run tests/run_sanitized.py --mode both; inspect and attach its JSON report.
4. Rerun benchmarks/bench.py and preserve the generated report.
5. Make the concurrency benchmark reproducible; run.py expects a launch
   wrapper and prebuilt binaries that are not checked in.
6. Resolve the missing-main branch strategy before Phases 0–2 are committed
   to a trunk branch.

## Known issues / gate

- The historical 57-clean / 20-leak sweep has not been rerun on this head.
- bugs/log.md records a known ASan UAF in tests/concurrency_std_interop.kol
  / kol_future_wait.
- The reported struct-in-list leak fixture requires confirmation.
- Fresh benchmark and sanitizer artifacts remain outstanding.
- No ownership rewrite has started; Phase 1 remains gated by Phase 0.
