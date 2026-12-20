"""Run the whole test suite with one command, test files in parallel:

    python3 tests/run_all.py

Each test file runs as its own process. They're independent (every test
works in its own temp folder), so running them side by side is safe, and
the suite takes about as long as its slowest file instead of the sum of
all of them. Exits non-zero if anything fails.
"""

import os
import re
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# The slowest file takes under 30 s. A file still running after this is
# stuck, and its output so far shows which test (-v names each one).
TIMEOUT_SECONDS = 300


def run_file(test_file):
    started = time.monotonic()
    # Own process group, so a timeout can stop the tests *and* any restic or
    # par2 they started (those would otherwise keep the output pipe open).
    # Files already run side by side, one per CPU; par2 grabbing every CPU
    # as well made CI (4 CPUs) 10-25x slower than running one file alone.
    env = dict(os.environ, RESTIC_PARITY_PAR2_THREADS="1")
    process = subprocess.Popen(
        [sys.executable, "-m", "unittest", "discover", "-v", "-s", "tests", "-p", test_file.name],
        cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, start_new_session=True, env=env,
    )
    try:
        output, _ = process.communicate(timeout=TIMEOUT_SECONDS)
        code = process.returncode
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        output, _ = process.communicate()
        output += f"\n*** stopped after {TIMEOUT_SECONDS} s: the last test named above is the stuck one ***"
        code = -1
    ran = re.search(r"Ran (\d+) tests?", output)
    return test_file.name, code, int(ran.group(1)) if ran else 0, time.monotonic() - started, output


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
