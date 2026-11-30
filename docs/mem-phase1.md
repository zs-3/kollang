# Phase 1 — ownership type metadata and clone/drop glue

## Objective

Replace scattered, shallow cleanup decisions with a single recursive ownership
description that code generation can use consistently for initialization,
assignment, parameter passing, returns, containers, and scope cleanup.

## Implemented foundation

- `compiler/ownership.py` builds a pure ownership layout from parsed type ASTs.
- The code generator now records field-level type keys for structs and enum
  payloads, including list and nested-list fields.
- Generated field-wise clone/drop functions recursively handle strings,
  lists, structs, and enum payloads. Recursive list-of-struct shapes terminate
  through named generated helpers and forward declarations.
- Generic runtime array callbacks let generated code deep-clone or recursively
  drop each owned element without hard-coded list-depth cases.
- String storage no longer contains a reference count. `kol_str_clone` makes
  an owned copy and `kol_str_drop` releases it; generated string assignment,
  return, list insertion/replacement, and aggregate construction use those
  operations.
- Lists remain value containers: copying a list clones its backing allocation
  and recursively clones elements when those elements own resources.
- Regression fixtures (b)–(e) now exercise the intended clone/drop paths.

This is the first ownership implementation slice, not the end of the migration.
Concurrency objects (`KolObj` handles) still use reference counts because
they are intentionally shared runtime handles. A complete static move/borrow
analysis, allocator integration, cleanup on every expression/control-flow
edge, and sanitizer-clean standard-library coverage remain future work. Do
not declare the whole project ARC-free or the memory overhaul complete yet.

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
