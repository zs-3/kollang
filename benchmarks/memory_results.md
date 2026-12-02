# List parameter memory/runtime benchmark

- ARC reference: mem-phase0 (484a989186ec2744fd63a0f1a2f01cf962184e59)
- Main commit: 6b4c6d50a0dd0bbc8bab7b831ef5bff546639669
- Runs per case: 7 after one warm-up; median wall time reported.

| Workload | ARC median | Main median | Delta | Main / ARC |
|---|---:|---:|---:|---:|
| readonly list parameter, 200k calls | 0.680 ms | 0.674 ms | -0.006 ms | 0.991x |
| list clone/push/drop, 50k calls | 2.573 ms | 2.526 ms | -0.047 ms | 0.982x |

## Generated C parameter ABI

- readonly list parameter, 200k calls
  - ARC: _kol_fn_read_len(kol_array_t xs)
  - Main: _kol_fn_read_len(const kol_array_t * xs)
- list clone/push/drop, 15k calls
  - ARC: _kol_fn_clone_push(kol_array_t xs)
  - Main: _kol_fn_clone_push(const kol_array_t * xs)

No allocator, arena, slab, single-allocation-string, or static-literal optimization is included. These measurements are the gate for any such work.
