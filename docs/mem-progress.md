# Kol memory management — implementation and launch gate

## Goal

Replace implicit ARC for ordinary values with compile-time ownership, deterministic typed clone/drop glue, safe moves, explicit shared-object lifetime, arena regions, and checked concurrency transfers. This document tracks what is present on `main` and what still blocks a launch-level claim.

## Repository / branch

- Repository: `zs-3/kollang`; development branch: `main`.
- `mem-phase0` is retained as the recovery/reference branch.
- The GitHub repository's configured default branch may still need to be switched to `main` in Settings; creating `main` did not change that setting.

## Implemented on main

### Compile-time ownership and value semantics
- Recursive ownership layouts for primitives, strings, shared handles, weak handles, lists, structs, enums, optional/fallible values, and recursive aggregates.
- Typed recursive clone/drop helpers: structs drop resource fields in reverse order; enum glue handles the active payload; lists use typed element callbacks.
- Ordinary strings are deep/value-owned (`kol_str_clone` / `kol_str_drop`), not string-level ARC.
- Owned expression temporaries, call arguments, method receivers, discarded results, iterable temporaries, and aggregate/container stores have cleanup or transfer lowering.
- Backwards liveness identifies final reads. Codegen moves on proven final uses and zeroes moved-from locals; still-live values clone. Branch joins are conservative and loop reads are not destructive move candidates.
- Ownership planner models `Owned`, `Borrowed`, `Shared`, and `Trivial` atoms and selects copy/clone/move/transfer actions.

### Shared objects and weak references
- Runtime `KolObj` uses signed 64-bit strong counts: positive live counts, negative frozen/immortal state, and zero triggers typed destruction.
- Shared runtime handles use retain/release; freeze marks an immortal shared value.
- Weak references maintain independent weak bookkeeping, support safe upgrade, and keep the control allocation valid until the final weak handle is released.
- Runtime tests exercise local and threaded retain/release, weak-upgrade races, frozen objects, typed channel element destruction, and future-result cleanup.

### Arenas and concurrency boundaries
- Arena regions initialize/reclaim lexically, including cleanup on loop break/continue.
- Codegen rejects common pointer escapes: returns, outer-scope assignment, aggregate storage, deferred/escaping calls, and channel sends.
- Task/channel sendability recursively rejects raw pointers and opaque/non-sendable aggregate layouts; ownership is moved at final-use boundaries or cloned when still live.
- Channel queues have typed element drop callbacks; task arguments/results and future cleanup have ownership-aware lowering.

## Current validation

- Latest observed `main` head: `38ae52265b71e8248ab465ae73773d9c47c28deb`.
- Latest observed GitHub Actions run: [46580129307](https://github.com/zs-3/kollang/actions/runs/46580129307), completed successfully. This validates the workflow at that commit.
- The workflow includes ownership planner/codegen tests, liveness tests, and shared-runtime ownership tests, followed by the language and standard-library suites and benchmarks.
- The historical Phase 0 sanitizer sweep is a *reporting baseline*. Its job currently uses `continue-on-error` because known legacy leaks and lifetime errors remain; a green workflow is not proof that all sanitizer targets are clean.

## Launch blockers — must be completed, not merely documented

1. **Complete static ownership checker.** Track ownership state across assignments, returns, closures/defer, branch/match/select joins, and loops; diagnose invalid moved-from reads, illegal borrow escape, unsupported opaque ownership, and arena lifetime escape with source locations. Existing last-use and arena checks are partial analyses, not a complete proof.
2. **Close value-lowering gaps.** Audit every AST expression and statement, including early returns, optional/fallible paths, recursive aggregates, aliases/self-assignment, collection mutation, and all temporary-producing operations. Add focused regressions for each path.
3. **Arena finalizer policy.** Reject or explicitly support resource-owning values in regions; define pointer provenance/alias behavior and nested-region rules rather than relying on obvious-name taint alone.
4. **Concurrency contract.** Finish Local/Moved/Shared enforcement for task arguments/results, channel send/receive, freeze, and mutable access. Make task-start atomic-mode setup and shared access rules race-safe.
5. **Sanitizer closure.** Fix and rerun every confirmed ASan/TSan reproducer. Split legacy baseline reporting from a strict ownership-regression gate; the strict gate must fail on leaks, UAF, double-free, race, compile failure, or unexpected output.
6. **Release gate.** Run full functional/std suites, strict focused sanitizers, platform builds, and AOT/eager-MIR/JIT parity (where supported). Record actual results and benchmark deltas before calling memory management launch-ready.

Do not mark the overhaul complete until these gates are green.