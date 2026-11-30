# Phase 1 — ownership type metadata and clone/drop glue

## Objective

Replace scattered, shallow cleanup decisions with a single recursive ownership
description that code generation can use consistently for initialization,
assignment, parameter passing, returns, containers, and scope cleanup.

## First implementation slice

- `compiler/ownership.py` builds a pure ownership layout from parsed type ASTs.
- It classifies primitive values, strings, shared runtime handles, lists,
  structs, enums, optional/fallible wrappers, and unsupported opaque types.
- Struct fields and enum variant payloads are recursively represented.
- Recursive user types (for example `Node` containing `[Node]`) terminate in
  named reference edges instead of infinite expansion.
- `tests/test_ownership.py` validates the planner without changing generated
  program behavior.

This is compiler metadata only: it deliberately does **not** yet emit clone or
drop C functions, change ARC behavior, or claim to fix any Phase 0 sanitizer
finding. The next implementation slices should use this plan to generate
field-wise clone/drop glue, then replace existing special-case cleanup paths
behind focused sanitizer tests.

## Ownership contract to preserve

- Primitive scalars and raw pointers are bitwise-copyable and require no drop.
- `KolStr` is an owned value with existing retain/release semantics until the
  runtime representation is migrated.
- Concurrency handles are shared runtime objects and use object retain/release.
- Lists own their backing storage and recursively own element values according
  to their element layout.
- User structs own each resource-bearing field recursively.
- Payload enums own only the fields of their active variant.
- Unknown foreign/opaque types must not silently be treated as safely
  deep-cloneable; their operations remain explicitly unsupported.

## Gate

The ownership planner's standard-library unit tests run before the existing
Kol functional and sanitizer baselines in CI. Existing output and sanitizer
tests remain unchanged. No baseline issue is marked fixed by this slice.
