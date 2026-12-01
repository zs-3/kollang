# ARC memory baseline and current sanitizer status

## Historical Phase 0 findings

The original Phase 0 sweep on commit `f14448c7f6cd9e09c1330cda1a79124aaa06aaa0` found 57 clean, 19 leaking, and 1 use-after-free among 77 top-level Kol programs; all 24 standard-library programs reported leaks. The separate TSan sweep found a future lifetime use-after-free. These findings are retained below as history and must not be represented as the current state.

## Current full sanitizer sweep

Source: GitHub Actions run
https://github.com/zs-3/kollang/actions/runs/46642396541
Commit: `bdcf362dd808287dfe30732043ed9d22a3b095b2`

The workflow completed successfully with strict sanitizer execution:

| Mode | Applicable targets | Clean | Errors / leaks / races |
|---|---:|---:|---:|
| ASan (including leak detection) | 125 | 125 | 0 |
| TSan | 9 | 9 | 0 |
| Python shebang scripts | 3 | N/A | N/A |

The ASan discovery contained 128 paths; three are Python test scripts and correctly bypass Kol compilation. All 125 Kol targets were clean. TSan selected nine concurrency-related tests and all were clean, including `concurrency_std_interop.kol`, `futures_fanout.kol`, `parallel_await.kol`, and `spawn_await.kol`.

The report artifact is attached to the workflow run as `kol-phase0-sanitizer-report`. The current successful run supersedes the historical baseline for launch tracking. Keep the older failures as historical context until their root-cause fixes and reproductions are independently documented.

## Launch discipline

A green test sweep is evidence for the exact tested commit and target set—not a universal proof of memory safety. Every new memory-lowering or runtime change must rerun the focused sanitizer suite and full workflow. Keep strict sanitizer jobs blocking; never use `continue-on-error` for a current ownership regression gate.
