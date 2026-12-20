"""Phase 7: --json output, usage errors, run IDs, and status extras."""

import json
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path

from harness import TestRepo, corrupt, events, make_sample_data, run_cli, test_password

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def tool(*args, env=None):
    """The real command line, as a separate process: needed wherever what
    matters is the actual stdout file descriptor or the process exit code."""
    command = [sys.executable, "-m", "restic_parity", *map(str, args)]
    return subprocess.run(command, cwd=PROJECT_ROOT, capture_output=True, text=True, env=env)


class OutputTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.template = TestRepo()
        make_sample_data(cls.template.source)
        cls.template.backup()
        run_cli("init", "--repo", cls.template.repo, "--parity", cls.template.parity)
        code, _, err = run_cli("sync", "--parity", cls.template.parity)
        assert code == 0, err

    @classmethod
    def tearDownClass(cls):
        cls.template.cleanup()

    def setUp(self):
        self.repo = self.template.clone()
        self.addCleanup(self.repo.cleanup)
        self.pack = self.repo.data_packs()[0]
        self.rel = self.pack.relative_to(self.repo.repo).as_posix()

    def json_cli(self, *args):
        """Run a command with --json; return (exit code, parsed JSON)."""
        code, out, err = run_cli(*args, "--parity", self.repo.parity, "--json")
        answer = json.loads(out)   # stdout must be one JSON object, nothing else
        self.assertEqual(answer["schema_version"], 1)
        self.assertEqual(answer["exit_code"], code, "JSON and exit code disagree")
        return code, answer


class TestJson(OutputTestCase):
    def test_verify_clean_and_damaged(self):
        code, answer = self.json_cli("verify")
        self.assertEqual((code, answer["problems"]), (0, []))

        corrupt(self.pack, n_bytes=8, seed=1)
        code, answer = self.json_cli("verify")
        self.assertEqual(code, 1)
        self.assertEqual(answer["problems"], [{"path": self.rel, "problem": "corrupt", "detail": "repairable"}])

    def test_sync(self):
        (self.repo.source / "new.bin").write_bytes(b"tonight " * 50000)
        self.repo.backup()
        code, answer = self.json_cli("sync")
        self.assertEqual(code, 0)
        self.assertTrue(answer["added"])
        self.assertEqual(answer["refused"], [])

    def test_repair_dry_run_then_status_after_apply(self):
        corrupt(self.pack, n_bytes=8, seed=2)
        code, answer = self.json_cli("repair")
        self.assertEqual((code, answer["applied"], answer["would_repair"]), (1, False, [self.rel]))

        run_cli("repair", "--parity", self.repo.parity, "--apply")
        code, answer = self.json_cli("status")
        self.assertEqual(code, 0)
        self.assertEqual(answer["files"]["total"], answer["files"]["covered"])
        self.assertEqual(answer["quarantine"]["runs"], 1)
        self.assertEqual(answer["quarantine"]["bytes"], self.pack.stat().st_size)

    def test_errors_are_json_too(self):
        lock = self.repo.repo / "locks" / ("0" * 64)
        lock.parent.mkdir(exist_ok=True)
        lock.write_bytes(b"busy")
        code, answer = self.json_cli("verify")
        self.assertEqual(code, 75)
        self.assertIn("locks", answer["error"])

    def test_wrap_keeps_stdout_pure_json(self):
        # restic backup without --quiet talks a lot; under --json all of
        # that must land on stderr, or the JSON on stdout won't parse.
        (self.repo.source / "chatty.bin").write_bytes(b"x" * 200000)
        env = {**os.environ, "RESTIC_PASSWORD": test_password()}
        result = tool("wrap", "--parity", self.repo.parity, "--json", "--skip-verify", "--",
                      "restic", "--no-cache", "-r", self.repo.repo, "backup", self.repo.source, env=env)
        answer = json.loads(result.stdout)
        self.assertEqual((result.returncode, answer["exit_code"], answer["restic_exit_code"]), (0, 0, 0))
        self.assertTrue(answer["sync"]["added"])
        self.assertIn("snapshot", result.stderr)   # restic's chatter went here


class TestUsageAndExtras(OutputTestCase):
    def test_usage_error_exits_64_not_2(self):
        # argparse's default 2 would read as "files without parity".
        result = tool("verify")   # --parity missing
        self.assertEqual(result.returncode, 64)
        self.assertIn("required", result.stderr)

    def test_run_ids_differ_within_one_second(self):
        corrupt(self.pack, n_bytes=8, seed=3)
        run_cli("repair", "--parity", self.repo.parity)
        run_cli("repair", "--parity", self.repo.parity)
        ids = [e["run_id"] for e in events(self.repo, "repair", "done")]
        self.assertEqual(len(set(ids)), 2)
        for run_id in ids:
            self.assertRegex(run_id, re.compile(r"^\d{8}T\d{6}Z-[0-9a-f]{4}$"))

    def test_status_shows_quarantine_and_staging_leftovers(self):
        corrupt(self.pack, n_bytes=8, seed=4)
        run_cli("repair", "--parity", self.repo.parity, "--apply")
        (self.repo.parity / "staging" / "20260101T000000Z-dead").mkdir()   # as a failed repair leaves it
        _, out, _ = run_cli("status", "--parity", self.repo.parity)
        self.assertIn("Quarantine:  1 repair run(s)", out)
        self.assertIn("Staging:     left by a failed repair, for inspection: 20260101T000000Z-dead", out)



class TestPar2Threads(unittest.TestCase):
    def test_threads_setting_reaches_par2(self):
        from unittest import mock
        from restic_parity import par2
        with mock.patch.dict("os.environ", {par2.THREADS_ENV: "2"}):
            self.assertEqual(par2.thread_args(), ["-t2"])
        with mock.patch.dict("os.environ", {par2.THREADS_ENV: ""}):
            self.assertEqual(par2.thread_args(), [])   # unset: par2's own default

    def test_bad_threads_setting_is_a_usage_error(self):
        from unittest import mock
        from restic_parity import par2
        with mock.patch.dict("os.environ", {par2.THREADS_ENV: "lots"}):
            code, _, err = run_cli("status", "--parity", "/nonexistent")
        self.assertEqual(code, 64)
        self.assertIn(par2.THREADS_ENV, err)

if __name__ == "__main__":
    unittest.main()
