# Kol memory management — implementation and launch gate

## Goal

Replace implicit ARC for ordinary values with compile-time ownership, deterministic typed clone/drop glue, safe moves, explicit shared-object lifetime, arena regions, and checked concurrency transfers.

## Repository / branch

- Repository: `zs-3/kollang`; development branch: `main`.
- `mem-phase0` is retained as the recovery/reference branch.
- The GitHub repository's default branch setting may still need to be switched to `main` in Settings; creating `main` did not change that setting.

## Implemented on main

### Compile-time ownership and value semantics
- Recursive ownership layouts cover primitives, strings, shared handles, weak handles, lists, maps, structs, enums, optional strings, fallible values, and recursive aggregates.
- Typed clone/drop glue handles struct fields, active enum payloads, typed list elements, owned string-key maps, weak handles, and optional-string payloads.
- Ordinary strings are deep/value-owned (`kol_str_clone` / `kol_str_drop`), not string-level ARC.
- Last-use liveness moves proven-final local reads, zeros moved-from locals, and clones values that remain live. Branch joins are conservative; repeated loop reads are not destructive move candidates.
- Cleanup is generated for owned call/method arguments, temporary receivers, interpolation values, pipe arguments, discarded results, deferred-call results, list iterables, map keys, and owned comparison operands.
- Owned map values clone/drop recursively. Duplicate map-key insertion consumes and releases the incoming duplicate key. Map values can be cloned, moved, nested in lists/structs, and returned fallibly.
- Optional-string values can be stored in fields/locals/parameters, cloned when borrowed, transferred when owned, and unwrapped with lazy fallback evaluation.
- Fallible results support scalar, string, list, map, pointer/shared-handle, and arbitrary typed aggregate payloads. Aggregate values use a typed byte box so their C representation and nested ownership are preserved.
- Fallible calls must be explicitly consumed by `or` or `?`, or propagated by returning the result. Task functions returning fallible results are currently rejected until task result/error ownership is specified end-to-end.

### Shared objects and weak references
- Runtime `KolObj` uses signed 64-bit strong counts: positive live counts, negative frozen/immortal state, and zero triggers typed destruction.
- Shared runtime handles use retain/release; freeze marks an immortal shared value. Frozen objects are registered in a process-lifetime root so leak detection recognizes their intentional lifetime.
- Weak references maintain independent weak bookkeeping, support safe upgrade, and keep the control allocation valid until the final weak handle is released.
- Runtime tests exercise local and threaded retain/release, weak-upgrade races, frozen objects, typed channel element destruction, future-result cleanup, maps, optional strings, fallible error cleanup, and typed aggregate result boxes.

### Arenas and concurrency boundaries
- Arena regions initialize/reclaim lexically, including cleanup on loop break/continue.
- Codegen rejects common pointer escapes: returns, outer-scope assignment, aggregate storage, deferred/escaping calls, and channel sends. This remains a syntax/name-taint analysis rather than a full pointer-provenance proof.
- Task/channel sendability recursively rejects raw pointers and opaque/non-sendable aggregate layouts; ownership is moved at final-use boundaries or cloned when still live.
- Channel queues have typed element drop callbacks; task arguments/results and future cleanup have ownership-aware lowering.

## Current validation

At commit `f08a8edc464c53b32837ce197fc89ce9ca1962ca`, GitHub Actions run [46612867629](https://github.com/zs-3/kollang/actions/runs/46612867629) completed successfully:

- Ownership planner/codegen tests, liveness tests, and shared-runtime ownership tests passed.
- Main language suite and standard-library suite passed.
- ARC/concurrency benchmark jobs completed.
- AddressSanitizer: **125 clean targets**; 3 Python shebang scripts were correctly classified not applicable.
- ThreadSanitizer: **9 clean targets**.
- No sanitizer leak, use-after-free, double-free, or race classification appeared in that sweep.

After that clean run, CI was tightened in commit `0d68f8c7b4c863c10341713f87788b0d048d949f`: the full sanitizer sweep is now a mandatory workflow gate (the prior `continue-on-error` has been removed). A fresh run on the strict-gate workflow is required before treating that new workflow revision as verified.

The older counts in `bugs/mem_baseline.md` are retained as historical Phase 0 findings; they are not the latest results.

## Remaining launch gates

1. **Complete flow-sensitive ownership checking.** Track moved/borrowed/owned state across assignments, returns, closures/defer, branch/match/select joins, and loops. Diagnose use-after-move and illegal borrow escape at source locations. Current liveness and arena checks are useful but not a complete static proof.
2. **Close remaining lowering edges.** Audit every AST expression and statement, including optional/fallible success/error paths, early returns, aliases/self-assignment, recursive aggregates, collection mutation, and every temporary-producing operation.
3. **Arena lifetime contract.** Replace obvious-name taint with pointer provenance/alias analysis; define nested-region behavior and reject or explicitly support resource-owning values/finalizers in regions.
4. **Concurrency contract.** Complete Local/Moved/Shared enforcement for spawn arguments/results, channel send/receive, freeze, and mutable access. Prove shared access synchronization and task-start multithreading initialization safe.
5. **Backend/platform parity.** Verify AOT and eager MIR/JIT ownership behavior wherever those backends are supported; test supported OS/architectures and C compilers.
6. **Release gate.** Keep full functional/std suites, strict ASan/TSan sweeps, focused original reproducers, platform builds, and benchmark deltas green. Do not call the overhaul launch-ready until all gates above are complete.

Strong ownership cycles remain documented leaks; use weak edges to break cycles. No cycle collector is claimed.


## Continued ownership work — 2026-12-02

### Step 1a — represent mutable parameters in the parser/AST
- Added the parameter-level `mut` marker to `Param` and parser handling for ordinary and extern function declarations.
- Added a regression that checks mutable and read-only parameter modifiers survive parsing. First CI attempt exposed a test-only AST root accessor mismatch (`ScriptProgram.statements`, not `Program.declarations`); corrected the accessor without relaxing the assertion.
- This is the syntax/model foundation only. It does **not** claim to fix the parameter use-after-free; ABI borrowing and mutation enforcement remain the next Step 1 work.
- Validation source: corrected main workflow run [46842407555](https://github.com/zs-3/kollang/actions/runs/46842407555), commit `5a54cd114e1b02067793cfa7737236d1fa3ad272`: compile-time ownership unit tests passed; main suite **99/99**; standard-library suite **24/24**; strict sanitizer sweep **ASan 125 clean, 3 Python scripts not applicable; TSan 9 clean**. Benchmark workflow completed successfully. This validates parser syntax only, not the pending parameter lifetime fix.
- The earlier run [46671096047](https://github.com/zs-3/kollang/actions/runs/46671096047) passed functional/std tests and sanitizer but failed during Nim installation with HTTP 503; the corrected run's benchmark toolchain setup succeeded.
- The prior successful sanitizer sweep does not cover the newly requested list/string-list parameter reproducers; those still need to be added and run.

### Latest CI checkpoint

- All jobs green for parser/AST `mut` parameter representation at commit `5a54cd114e1b02067793cfa7737236d1fa3ad272`.
- CI benchmark output reports Kol compile time for `fibonacci.kol` as **174 ms** on the GitHub runner; this is not the requested list-parameter memory benchmark and must not be compared to the 4.2 ms / 6.1 ms values.
- The dedicated parameter UAF reproducers are not yet present; current sanitizer sweep does not establish their safety.


## Step 1b — reject collection mutation through immutable bindings

- Codegen now tracks mutable local/global bindings and restores mutability with lexical scopes.
- List mutators (`push`, `pop`, `reverse`, `sort`) and field/index assignment diagnose immutable roots with source location and a `mut` hint.
- Read-only list parameters are rejected when their body attempts mutation, preventing the known shallow-copy reallocation path from being used implicitly.
- Regression tests cover immutable local mutation, mutable local mutation, readonly list parameters, and index assignment.
- This is the compile-time guard portion of Step 1. Explicit `mut` parameter pointer ABI and duplicate-alias checking are not yet implemented; do not treat this checkpoint as complete.
- CI will validate this commit before the next ownership step.


### Step 1c CI review — generated-C expectations

- The first CI run for borrowed parameter ABI commit `4c8821e1c8c1c00842c185b418a01dac7c2e37f3` reached the ownership tests: **120 tests ran, with 115 passing and 5 failing/erroring**. The failures were stale assertions expecting by-value C argument spellings (`_kol_call_arg`, value parameters) and a loop prelude assertion searching the old temporary name; the generated code now uses address passing and borrow temporaries. Updating those assertions to the new ABI is not relaxing the ownership checks.
- Sanitizer job is still running for that commit; its result is required before the pointer ABI step is accepted.


### Step 1c CI correction — legacy helper/extern assertions

- CI run [46844977505](https://github.com/zs-3/kollang/actions/runs/46844977505) ran 120 ownership tests; the remaining 3 failures were assertions globally changed to expect pointer-borrow temporary names in built-in method and extern calls, which intentionally retain their by-value C ABI. The optional owned parameter assertion also needed to match the generated const-pointer alias signature. Assertions are being scoped to the changed user-function ABI, not removed.


### Step 1c follow-up — task await call site

- The 99-test main suite identified one real ABI call-site omission: `await task_fn(owned_arg)` is lowered as a synchronous direct call, bypassing ordinary owned-call lowering. The concurrency test `tests/concurrency.kol` therefore failed after the parameter pointer change.
- Routed direct `await` calls through the same parameter-aware call lowering so string/list/owned parameters are borrowed by address and temporaries are dropped after return. This is a compiler correctness fix, not a test expectation change.
