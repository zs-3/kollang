# Kol compile-time ownership and memory management

This file records the design contract and implementation status for the memory-model overhaul. The aim is to eliminate implicit ARC for ordinary values and make ownership decisions visible to the compiler, while keeping runtime reference counting only for explicit shared concurrency objects.

## Ownership model

- **Owned**: fresh allocations/results, explicit clones, and values transferred into a new owner.
- **Borrowed**: reads of locals, parameters, fields, or elements while another owner remains responsible.
- Locals own their values and receive cleanup at lexical scope exit.
- Parameters are borrowed by default. Storing or returning a borrowed value into an owning destination requires clone/retain.
- A store evaluates its RHS first; it clones a borrowed RHS before dropping the previous destination, then installs the new owner. This protects self-assignment and aliasing.
- Backwards liveness moves an owned local on its final proven read. Live values clone. Branch joins are conservative; loop reads cannot be treated as a single final use.
- Returning a local transfers it; returning a borrowed field/element materializes an owned result.
- Compiler-generated temporaries must be consumed or dropped on every control-flow exit.

## Typed clone/drop glue

- Structs recursively clone/drop resource-bearing fields.
- Enums operate only on the active payload.
- Lists use typed element clone/drop callbacks.
- String-key maps have explicit ownership: insertion takes keys, duplicate-key replacement drops the incoming key, and map clone/drop recursively own key allocations.
- Optional strings have explicit payload clone/drop operations and generated field/parameter/local handling.
- Fallible results carry scalar/string/list/map/pointer/handle values directly and transfer arbitrary aggregates through typed result boxes; error strings are dropped when consumed by `or`.
- Recursive layouts use named helper/prototype edges.
- Trivial values copy; raw pointers do not own pointees.
- Opaque foreign types require explicit ownership/sendability integration; they must not be silently deep-cloned or sent across tasks.

## Explicit shared runtime objects

The runtime implementation on `main` already includes:

- A signed 64-bit strong count in `KolObj`: positive for live owners, negative for frozen/immortal objects, and zero for destruction.
- Typed destruction on final strong release.
- Separate weak counts; weak handles do not keep objects alive but preserve the control allocation, and upgrade acquires a strong reference only while valid.
- Atomic count operations after multithreading is enabled, and a non-atomic confined fast path.
- Shared runtime handle types for channels/futures/mutexes/atomics; ordinary strings and local aggregates remain value-owned.
- No cycle collector. Strong cycles remain a documented leak; use weak edges to break them.

Runtime ownership tests cover final release, weak-upgrade races, freeze, typed channel-buffer destruction/receive transfer, unawaited future-result cleanup, map clone/drop, fallible error cleanup, and generic typed result boxes. A full application sanitizer sweep at commit `f08a8edc464c53b32837ce197fc89ce9ca1962ca` passed: ASan 125 clean targets (3 Python scripts not applicable) and TSan 9 clean targets. The following workflow change removes `continue-on-error` so sanitizer failures now fail CI.

## Arenas and task boundaries

- Arena scopes use region allocation/reclamation and emit cleanup for normal exit and loop break/continue.
- Existing codegen checks reject several obvious pointer escapes (return, outer assignment, aggregate storage, deferred/escaping calls, channel send). This is a conservative syntax/taint check, not yet complete pointer-provenance analysis.
- The ownership planner classifies Local/Moved/Shared boundary behavior and recursively checks sendability.
- Spawn and channel operations have transfer/clone and typed-drop lowering. Raw pointers and opaque values are rejected at task/channel boundaries.
- Full compile-time mutability/shared-access rules, all alias and closure paths, and arena finalizer policy remain incomplete. Current moved-from diagnostics and last-use move tests are being expanded as part of the flow-sensitive checker.

## Implementation status

**Implemented foundations; not yet launch-complete.**

Current `main` has recursive ownership metadata/glue, value-owned strings, explicit temporary cleanup, last-use move lowering, map and optional-string ownership, typed fallible result boxes, explicit handling checks for fallible calls, task/channel ownership support, signed shared-object and weak-reference runtime, arena region cleanup/escape checks, and sendability checks. Regression coverage and CI are active.

## Required launch gates

1. Complete flow-sensitive ownership diagnostics for moved-from use, borrow escape, ownership joins, closure/defer capture, and unsupported lifetime conversions.
2. Audit every AST operation and every early/error/optional/fallible exit for exactly-once cleanup or transfer.
3. Complete arena provenance and resource-finalizer rules, including nested regions and aliases.
4. Enforce Local/Moved/Shared and safe mutation rules consistently across spawn, channels, futures, freeze, and all shared handles.
5. The current full sanitizer sweep passed at `bdcf362dd808287dfe30732043ed9d22a3b095b2` (125 ASan targets and 9 TSan targets clean). Preserve the old Phase 0 defect list as history only. Keep ASan/TSan blocking and rerun the full sweep plus focused reproductions after every runtime or ownership change.
6. Verify functional and standard-library suites, supported backend parity, platform builds, and benchmarks.

A milestone is complete only when its acceptance tests pass. Never claim a sanitizer defect fixed from code inspection alone; run its reproducer and report the observed result.