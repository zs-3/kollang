# Kol compile-time ownership and ARC removal

This is the implementation contract recovered from the original memory-model plan. The goal is not merely to replace one runtime reference counter with another: Kol should decide ownership in the compiler, generate deterministic clone/drop operations, and keep runtime reference counting only for explicitly shared concurrency objects.

## Intended ownership model

### Ownership atoms and liveness

The compiler lowers expressions into ownership-aware atoms:

- **Owned**: fresh allocations/results, explicit clones, and values transferred into a new owner.
- **Borrowed**: reads of a local, parameter, field, or element while another owner remains responsible for it.
- Locals own their values and receive cleanup at lexical scope exit.
- Parameters are borrowed by default. A function must clone/retain a borrowed parameter when it stores it in an owning field/container or returns it.
- Stores evaluate the RHS first. A borrowed RHS is cloned before the old destination is dropped; then the new owned value is installed. This order protects self-assignment and aliases.
- A backwards liveness pass moves an owned local on its final reachable use. If the value remains live, codegen clones it instead. Branch joins are conservative; repeated loop reads cannot be treated as a one-time move.
- Returning a local transfers its ownership; returning a borrowed field/element creates an owned return value.
- Compiler-created expression temporaries are dropped at the end of their statement or branch unless consumed by an owning destination or returned.

### Typed ownership glue

The compiler emits per-type clone/drop functions:

- Struct glue recursively clones and drops each resource-bearing field.
- Enum glue operates only on the active payload variant.
- List clone/drop glue walks elements using generated typed callbacks.
- Recursive aggregates use prototypes and named helpers to avoid infinite compile-time expansion.
- Primitive values are trivially copied and need no drop.
- Raw pointers are unsafe/non-owning and do not imply automatic pointee cleanup.
- Opaque foreign types cannot be silently deep-cloned; their ownership must be supplied explicitly by an integration.

### Shared runtime objects and signed reference counts

The original runtime contract specifies a signed 64-bit object header:

- Positive rc: ordinary owned count, updated non-atomically while confined to its owner thread.
- Negative rc: frozen/immortal shared value; it is never modified.
- rc == 0: run the generated typed drop_T, then free the allocation.
- Each generated drop function releases owned children in reverse field order.
- Weak references use separate weak bookkeeping and a validity/upgrade check; weak handles do not keep the object alive.
- There is **no cycle collector**. Strong ownership cycles are documented leaks; use weak edges to break cycles.

Strings and ordinary local aggregates are value-owned, not shared ARC values. Reference counting is reserved for explicitly shared runtime/concurrency objects. Runtime changes must not reintroduce string-level ARC.

### Arenas and concurrency ownership tiers

Arena allocations use an immortal/arena lifetime representation and are freed as a region. Compile-time checks must reject arena values escaping their region and reject types requiring per-object finalizers from unsupported arena paths.

Concurrency has three statically distinguished tiers:

1. **Local** — confined to one task/thread; fast non-atomic ownership.
2. **Moved** — transferred through spawn, channel, or task result; sender no longer owns the transferred value.
3. **Shared** — explicitly frozen/shared and accessed through atomic, mutex/rwlock, channel, or future synchronization.

The compiler must reject invalid cross-tier ownership and unsafe shared mutation rather than relying on runtime reference-count races.

## Current implementation on main

Implemented and passing CI at the latest verified baseline:

- Recursive type ownership metadata.
- Generated field-wise clone/drop glue for structs and payload enums.
- Recursive list clone/drop callbacks.
- Strings use deep kol_str_clone and explicit kol_str_drop; their heap representation no longer has a reference count.
- Fresh owned call/method/loop temporaries have targeted cleanup coverage.
- Backwards local liveness analysis is connected to codegen for last-use moves in local initialization and local assignment. Branch joins are conservative, loop reads are not move candidates, and moved-from locals are zeroed so lexical cleanup cannot double-drop them.
- Regression tests cover these transfers and clone fallback.

This is still an incremental implementation, not the finished static checker. Ownership moves across every aggregate construction, container mutation, returns, tasks, and all control-flow expressions need broader validation. The signed shared-object header, weak references, arena escape analysis, and complete local/moved/shared concurrency checking are not implemented yet. Sanitizer sweeps currently record outcomes but intentionally do not mask the known baseline.

## Milestones and acceptance gates

1. **Value ownership / compiler glue** — clone/drop glue and final-use moves; retain borrowed values on stores/returns; compile-time ownership diagnostics; all expression temporaries accounted for.
2. **Shared object runtime** — signed header contract, typed destruction, weak references, and tests for local vs frozen/shared object behavior.
3. **Arena and concurrency tiers** — escape/finalizer checks and static local / moved / shared transfer rules.
4. **End-to-end correctness** — AOT and eager MIR/JIT paths agree; functional suites pass; ASan has no unexplained leaks/UAF/double frees; TSan has no lifetime/race defects; benchmark changes are recorded against the preserved Phase 0 baseline.

A milestone is complete only when its tests and build gates pass. Never claim that a memory issue is fixed from code inspection alone; verify its specific reproducer and sanitizer result.
