# ARC memory baseline

## Historical sweep supplied with the migration request

The original specification reports an earlier ASan sweep of tests/*.kol:
**57 clean, 20 leaking, 77 total**. It named:
args_raw, array_string_memory, array_value_semantics, collections,
concurrency_std_interop, crypto, crypto_vectors, fallible_array,
fn_list_param, for_list, list_methods, memory, method_interp, nested_arrays,
select_basic, spawn_await, std_new, str_concat_chain, test_std_test, and
use_std_list.

Those are historical figures, not the current run.

## Fresh Phase 0 sweep

Source: GitHub Actions run
https://github.com/zs-3/kollang/actions/runs/46419432521
Commit: f14448c7f6cd9e09c1330cda1a79124aaa06aaa0

### AddressSanitizer (ASan)

109 targets were discovered: 80 tests/*.kol entries, 24 tests/std/*.kol
entries, and 5 tests/mem/*.kol reproductions.

| Group | Total | Clean | Leaking | Memory error | Compile error | Not applicable |
|---|---:|---:|---:|---:|---:|---:|
| tests/*.kol | 80 | 57 | 19 | 1 | 0 | 3 |
| tests/std/*.kol | 24 | 0 | 24 | 0 | 0 | 0 |
| tests/mem/*.kol | 5 | 2 | 1 | 1 | 1 | 0 |
| **Total** | **109** | **59** | **44** | **2** | **1** | **3** |

The three not-applicable top-level files are Python shebang test scripts:
check_all_unimplemented.kol, check_system_unimplemented.kol, and
run_all_unimplemented.kol. They are run by the normal test runner as Python
scripts and are deliberately not sent to the Kol C compiler.

The 77 actual top-level Kol programs therefore have **57 clean, 19 leaking,
and 1 use-after-free**. The 19 current leak cases are:
args_raw, array_string_memory, array_value_semantics, collections, crypto,
crypto_vectors, fallible_array, fn_list_param, for_list, list_methods,
memory, method_interp, nested_arrays, select_basic, spawn_await, std_new,
str_concat_chain, system_block, and test_std_test.

All 24 std tests currently report leaks under ASan. They remain unchanged;
the Phase 0 suite records the actual existing baseline rather than assuming
those library allocations are clean.

### ThreadSanitizer (TSan)

The separate concurrency sweep ran 9 targets: **8 clean and 1 memory error**.
No data-race classification was emitted. The memory error is a
heap-use-after-free in tests/concurrency_std_interop.kol, inside
kol_future_wait. TSan records a read from the main thread after
kol_future_destroy freed the future from a worker thread
(runtime/kol_conc.h:225); the read is reported in kol_future_wait at
runtime/kol_conc.h:311/321.

### Regression reproductions

- (b) struct copy with a long heap string: **ASan heap-use-after-free**.
  The second release reads the freed refcount in kol_rc_dec
  (runtime/kol_runtime.h:68), called by kol_arc_release_str
  (runtime/kol_runtime.h:261).
- (c) 100 heap-string concatenations: **10,100 bytes leaked in 200
  allocations** (3,200 direct bytes / 100 objects plus 6,900 indirect
  bytes / 100 objects), allocated by kol_str_create at runtime/kol_runtime.h
  lines 128–129.
- (d) struct containing a heap string pushed into a list: the current minimal
  fixture is **ASan-clean**. It does not reproduce the supplied report yet;
  this remains an unconfirmed reproducer, not a confirmed fix.
- (e) struct containing a list field: generated C fails to compile. GCC reports
  an incompatible assignment from kol_array_t to int64_t at generated C
  line 16, plus an implicit _kol_method_len declaration at line 17.
- (f) current list value-semantics control: ASan-clean; output is 1, 7, 9.

The normal stdout comparison runs separately from sanitizer execution because
LeakSanitizer may terminate through _exit and discard buffered stdout. The
normal suite gates passed independently: 90/90 main tests and 24/24 std tests.

## Artifact

The per-test JSON report is attached to the workflow run as the
kol-phase0-sanitizer-report artifact. Do not replace these baseline counts
with the historical figures from the original request.


## Ownership-overhaul verification (December 1, 2026)

The historical Phase 0 failures above were rerun after the ownership/runtime changes at commit
`f08a8edc464c53b32837ce197fc89ce9ca1962ca` in GitHub Actions run
[46612867629](https://github.com/zs-3/kollang/actions/runs/46612867629).

- ASan: **125 clean**, 3 Python shebang scripts not applicable.
- TSan: **9 clean**.
- Main suite, standard-library suite, ownership/liveness/runtime unit tests, and benchmarks all passed.
- No leak, use-after-free, double-free, race, or sanitizer runtime-error classification appeared in the recorded sweep.

This is a new observed verification result, not a rewrite of the original historical baseline. The following CI change makes the complete sanitizer sweep a required gate by removing the former `continue-on-error` setting. The strict-gate workflow itself must pass on its new commit before it is considered verified.
