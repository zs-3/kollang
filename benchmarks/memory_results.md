# List parameter memory/runtime benchmark

- ARC reference: mem-phase0 (484a989186ec2744fd63a0f1a2f01cf962184e59)
- Main commit: 96efb094f2f58c2e9c3ca06dc92b5a0e03c0bccd
- Runs per case: 7 after one warm-up; median wall time reported.

| Workload | ARC median | Main median | Delta | Main / ARC |
|---|---:|---:|---:|---:|
| readonly list parameter, 200k calls | 0.752 ms | 0.663 ms | -0.089 ms | 0.882x |
| list clone/push/drop, 15k calls | 1.268 ms | 1.260 ms | -0.008 ms | 0.994x |

## Generated C parameter ABI

- readonly list parameter, 200k calls
  - ARC: _kol_fn_read_len(kol_array_t xs)
  - Main: _kol_fn_read_len(const kol_array_t * xs)
- list clone/push/drop, 15k calls
  - ARC: _kol_fn_clone_push(kol_array_t xs)
  - Main: _kol_fn_clone_push(const kol_array_t * xs)

No allocator, arena, slab, single-allocation-string, or static-literal optimization is included. These measurements are the gate for any such work.
