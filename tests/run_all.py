"""Run the whole test suite with one command, test files in parallel:

    python3 tests/run_all.py

Each test file runs as its own process. They're independent (every test
works in its own temp folder), so running them side by side is safe, and
the suite takes about as long as its slowest file instead of the sum of
all of them. Exits non-zero if anything fails.
"""

import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def run_file(test_file):
    started = time.monotonic()
    result = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", test_file.name],
        cwd=ROOT, capture_output=True, text=True,
    )
    output = result.stdout + result.stderr
    ran = re.search(r"Ran (\d+) tests?", output)
    return test_file.name, result.returncode, int(ran.group(1)) if ran else 0, time.monotonic() - started, output


def main():
    files = sorted((ROOT / "tests").glob("test_*.py"))
    started = time.monotonic()
    # Threads only wait on child processes, so one per CPU is plenty.
    with ThreadPoolExecutor(max_workers=os.cpu_count() or 2) as pool:
        results = list(pool.map(run_file, files))

    failed = [r for r in results if r[1] != 0]
    for name, code, tests, seconds, _ in results:
        print(f"{'ok  ' if code == 0 else 'FAIL'}  {name:24} {tests:3} tests  {seconds:5.1f} s")
    for name, _, _, _, output in failed:
        print(f"\n===== {name} =====\n{output}")

    total = sum(r[2] for r in results)
    print(f"\n{total} tests in {len(files)} files, {time.monotonic() - started:.1f} s wall clock: "
          + (f"{len(failed)} file(s) FAILED" if failed else "all passed"))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
