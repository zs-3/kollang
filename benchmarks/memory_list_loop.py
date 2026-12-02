#!/usr/bin/env python3
"""Reproducible list-parameter runtime benchmark against the preserved ARC branch."""
import argparse
import json
import os
import re
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

READ_SOURCE = """fn read_len(xs: [int]) -> int
    return xs.len()
end

fn main()
    mut values: [int] = [1, 2, 3, 4, 5]
    mut i = 0
    mut total = 0
    while i < 200000
        total = total + read_len(values)
        i = i + 1
    end
    print(total)
end
"""

CLONE_SOURCE = """fn clone_push(xs: [int]) -> [int]
    mut copied = xs
    copied.push(42)
    return copied
end

fn main()
    mut values: [int] = [1, 2, 3, 4, 5]
    mut i = 0
    mut total = 0
    while i < 50000
        let copied = clone_push(values)
        total = total + copied.len()
        i = i + 1
    end
    print(total)
end
"""

CASES = {
    "readonly list parameter, 200k calls": ("memory_list_read", READ_SOURCE, "1000000"),
    "list clone/push/drop, 50k calls": ("memory_list_clone_push", CLONE_SOURCE, "300000"),
}


def run(cmd, cwd):
    result = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    if result.returncode:
        detail = (result.stdout or "") + (result.stderr or "")
        raise RuntimeError(f"command failed ({result.returncode}): {' '.join(map(str, cmd))}\n{detail[-5000:]}")
    return result


def benchmark_repo(repo: Path, runs: int):
    results = {}
    for label, (stem, source, expected) in CASES.items():
        src = repo / "benchmarks" / f"{stem}.kol"
        src.write_text(source, encoding="utf-8")
        run([sys.executable, "kol.py", "build", "--release", str(src.relative_to(repo))], repo)
        binary = repo / stem
        generated = repo / f"{stem}.c"
        c_text = generated.read_text(encoding="utf-8") if generated.exists() else ""
        match = re.search(r"_kol_fn_(?:read_len|clone_push)\([^)]*\)", c_text)
        signature = match.group(0) if match else "signature not found"
        samples = []
        for iteration in range(runs + 1):
            start = time.perf_counter()
            result = run([str(binary)], repo)
            elapsed_ms = (time.perf_counter() - start) * 1000.0
            if result.stdout.strip() != expected:
                raise RuntimeError(f"{label}: expected {expected}, got {result.stdout.strip()!r}")
            if iteration:
                samples.append(elapsed_ms)
        results[label] = {
            "median_ms": statistics.median(samples),
            "min_ms": min(samples),
            "max_ms": max(samples),
            "runs_ms": samples,
            "c_param_signature": signature,
        }
        binary.unlink(missing_ok=True)
        generated.unlink(missing_ok=True)
        src.unlink(missing_ok=True)
    return results


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline-ref", default="mem-phase0")
    parser.add_argument("--runs", type=int, default=int(os.environ.get("MEMORY_BENCH_RUNS", "7")))
    args = parser.parse_args()
    if args.runs < 3:
        raise SystemExit("--runs must be at least 3")

    root = Path(__file__).resolve().parents[1]
    current_sha = run(["git", "rev-parse", "HEAD"], root).stdout.strip()
    run(["git", "fetch", "--depth=1", "origin", args.baseline_ref], root)
    baseline_sha = run(["git", "rev-parse", "FETCH_HEAD"], root).stdout.strip()
    worktree = Path(tempfile.mkdtemp(prefix="kol-arc-memory-"))
    run(["git", "worktree", "add", "--detach", str(worktree), baseline_sha], root)
    try:
        baseline = benchmark_repo(worktree, args.runs)
        current = benchmark_repo(root, args.runs)
    finally:
        subprocess.run(["git", "worktree", "remove", "--force", str(worktree)], cwd=root, capture_output=True, text=True)
        subprocess.run(["git", "worktree", "prune"], cwd=root, capture_output=True, text=True)

    comparison = {}
    for label in CASES:
        old = baseline[label]["median_ms"]
        new = current[label]["median_ms"]
        comparison[label] = {
            "arc_median_ms": old,
            "main_median_ms": new,
            "delta_ms": new - old,
            "ratio_main_over_arc": new / old if old else None,
            "arc_details": baseline[label],
            "main_details": current[label],
        }

    report = {
        "baseline_ref": args.baseline_ref,
        "baseline_sha": baseline_sha,
        "main_sha": current_sha,
        "runs_per_case": args.runs,
        "comparison": comparison,
    }
    (root / "benchmarks" / "memory_results.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    lines = [
        "# List parameter memory/runtime benchmark",
        "",
        f"- ARC reference: {args.baseline_ref} ({baseline_sha})",
        f"- Main commit: {current_sha}",
        f"- Runs per case: {args.runs}, after one warm-up; median wall time reported.",
        "",
        "| Workload | ARC median | Main median | Delta | Main / ARC |",
        "|---|---:|---:|---:|---:|",
    ]
    for label, row in comparison.items():
        lines.append(f"| {label} | {row['arc_median_ms']:.3f} ms | {row['main_median_ms']:.3f} ms | {row['delta_ms']:+.3f} ms | {row['ratio_main_over_arc']:.3f}x |")
    lines.extend(["", "## Generated C parameter ABI", ""])
    for label, row in comparison.items():
        lines.append(f"- {label}")
        lines.append(f"  - ARC: {row['arc_details']['c_param_signature']}")
        lines.append(f"  - Main: {row['main_details']['c_param_signature']}")
    lines.extend([
        "",
        "No allocator, arena, slab, single-allocation-string, or static-literal optimization is included. These measurements are the gate for any such work.",
        "",
    ])
    (root / "benchmarks" / "memory_results.md").write_text("\n".join(lines), encoding="utf-8")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
