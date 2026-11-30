#!/usr/bin/env python3
"""Build the Kol, C, Go and Nim concurrency benchmark executables."""
import pathlib
import subprocess
import sys

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parents[1]
PYTHON = sys.executable

def run(command, cwd=HERE):
    print("+", " ".join(map(str, command)), flush=True)
    subprocess.run(list(map(str, command)), cwd=cwd, check=True)

def main():
    for name in ("kol", "c", "go", "nim"):
        (HERE / name).mkdir(exist_ok=True)
    generator = HERE / "gen_kol.py"
    jobs = [
        ("spawn", ["50000"], "spawn"),
        ("split", ["1", "800000000"], "split1"),
        ("split", ["2", "800000000"], "split2"),
        ("split", ["8", "800000000"], "split8"),
        ("split", ["256", "800000000"], "split256"),
        ("chan", ["200000"], "chan"),
        ("fanout", ["50000"], "fanout"),
        ("chanbuf", ["1000000"], "chanbuf"),
    ]
    for mode, args, name in jobs:
        source = HERE / "kol" / (name + ".kol")
        with source.open("w", encoding="utf-8") as out:
            subprocess.run([PYTHON, str(generator), mode, *args], cwd=HERE,
                           check=True, stdout=out)
        run([PYTHON, ROOT / "kol.py", "build", "--release", source], cwd=HERE / "kol")
    run(["gcc", "-O3", "-pthread", "-o", HERE / "c" / "bench", HERE / "bench.c"])
    run(["go", "build", "-trimpath", "-o", HERE / "go" / "bench", HERE / "bench.go"])
    run(["nim", "c", "--threads:on", "-d:release", "--hints:off",
         "-o:" + str(HERE / "nim" / "bench"), HERE / "bench.nim"])

if __name__ == "__main__":
    main()
