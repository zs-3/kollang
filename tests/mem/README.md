# Memory regression reproductions

Each regression has a Kol source and expected-output file. The expected output
describes the result required after its underlying bug is fixed. Phase 0 runs
these separately from the ordinary suite without weakening existing tests.

| Case | Regression | Baseline note |
|---|---|---|
| (b) struct copy | Copy a struct holding a long heap string | Reported ASan use-after-free |
| (c) string replacement | Repeated concatenation into a heap string | Reported leak of 200 allocations |
| (d) struct in list | Push a struct with a heap string into a list | Reported leak; fixture requires confirmation |
| (e) nested heap field | A struct stores a list field | Reported generated-C compile failure |
| (f) list semantics | Assignment and call-copy behavior | Control case; preserve output |
| (g) enum payload ownership | Copy an enum with an owned string payload | Verify active-variant clone/drop glue |
| (h) recursive aggregate | Struct containing a list of itself | Verify recursive helper prototypes and value cleanup |
| (i) call argument lifetime | Fresh owned strings passed to functions and branch conditions | Verify caller-side temporary cleanup and branch-local lowering |
| (j) owned list pop | Remove a struct containing a heap string | Transfer the removed element to the caller without leak or double drop |
| (k) loop condition ownership | Fresh owned arguments in a short-circuit while condition | Run condition preludes on each iteration and preserve short-circuiting |
| (l) string method temporaries | Fresh string receivers and arguments to methods | Drop temporary receivers/arguments after method execution |
| (m) fresh list receiver | Use a new string list to call `.len()` | Drop the temporary list and its elements after the call |
| (n) fresh struct receiver | Call a method on a newly constructed struct | Drop the temporary receiver after the method returns |
| (o) discarded result | Ignore a function's owned string result | Drop an owned expression when no consumer receives it |
| (p) owned loop iterable | Iterate over a freshly created string list | Drop the array and its string elements after the loop |

Never remove or weaken these fixtures to make a gate pass. Fixed defects must
continue to pass output checks and sanitizer checks.
