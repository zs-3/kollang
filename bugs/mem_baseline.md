# ARC memory baseline

## Historical sweep stated in the migration request

The supplied migration specification reports an earlier ASan sweep of
tests/*.kol: 57 clean, 20 leaking, 77 total. The named leaking tests are:
args_raw, array_string_memory, array_value_semantics, collections,
concurrency_std_interop, crypto, crypto_vectors, fallible_array,
fn_list_param, for_list, list_methods, memory, method_interp, nested_arrays,
select_basic, spawn_await, std_new, str_concat_chain, test_std_test, and
use_std_list.

These are historical figures from the request, not a fresh run against the
current repository head.

## Repository-known issue

bugs/log.md also records a known AddressSanitizer heap-use-after-free in
tests/concurrency_std_interop.kol inside kol_future_wait. This may change the
current baseline relative to the historical leak-only report.

## Fresh sweep

The Phase 0 workflow uploads the JSON file produced by tests/run_sanitized.py.
Normal output comparison is performed separately from the sanitized run
because LeakSanitizer may terminate through _exit and discard buffered stdout.
Do not publish fresh clean/leak/error counts before inspecting that artifact.
