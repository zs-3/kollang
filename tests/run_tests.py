#!/usr/bin/env python3
import sys
import os
import glob
import subprocess

def run_tests():
    test_files = glob.glob("tests/*.kol")
    passed = 0
    failed = 0

    for test_file in sorted(test_files):
        expected_file = test_file.replace(".kol", ".expected")
        print(f"Running {test_file}...", end=" ")

        with open(test_file, "r", encoding="utf-8") as f:
            first_line = f.readline()

        if first_line.startswith("#!"):
            res = subprocess.run([sys.executable, test_file], capture_output=True, text=True)
            if res.returncode == 0:
                print("PASSED")
                passed += 1
            else:
                print("FAILED (Test Script Failed)")
                print(res.stdout + res.stderr)
                failed += 1
            continue

        res = subprocess.run([sys.executable, "kol.py", "run", test_file], capture_output=True, text=True)
        if res.returncode != 0:
            print("FAILED (Compilation/Runtime Error)")
            print(res.stderr)
            failed += 1
            continue

        actual_stdout = res.stdout.strip()

        if os.path.exists(expected_file):
            with open(expected_file, "r", encoding="utf-8") as f:
                expected_stdout = f.read().strip()

            if actual_stdout == expected_stdout:
                print("PASSED")
                passed += 1
            else:
                print("FAILED (Output Mismatch)")
                print(f"Expected:\n{expected_stdout}")
                print(f"Actual:\n{actual_stdout}")
                failed += 1
        else:
            print("PASSED (No .expected file)")
            passed += 1

    py_tests = ["tests/test_invalid_import.py", "tests/unit_feature_guards.py", "tests/test_cross_compile.py", "tests/test_concurrency_runtime.py", "tests/test_kit.py", "tests/test_kit_chibicc.py", "tests/test_kit_sources.py", "tests/test_cli_args.py", "tests/test_net_http.py", "tests/test_when_targets.py"]
    ownership_tests = sorted(glob.glob("tests/test_ownership*.py"))
    ownership_tests.append("tests/test_runtime_ownership.py")
    py_tests.extend(path for path in ownership_tests if path not in py_tests)
    for py_test in py_tests:
        print(f"Running {py_test}...", end=" ")
        res = subprocess.run([sys.executable, py_test], capture_output=True, text=True)
        if res.returncode == 0:
            print("PASSED")
            passed += 1
        else:
            print("FAILED (Python Test Failed)")
            print(res.stdout + res.stderr)
            failed += 1

    total_tests = len(test_files) + len(py_tests)
    print(f"\nSummary: {passed} passed, {failed} failed out of {total_tests} tests.")
    if failed > 0:
        sys.exit(1)

if __name__ == "__main__":
    run_tests()
