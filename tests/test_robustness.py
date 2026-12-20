"""Phase 7: the tool's own lock, unexpected errors, and files that vanish
mid-run."""

import errno
import fcntl
import unittest
from pathlib import Path
from unittest import mock

from harness import TestRepo, make_sample_data, run_cli
from restic_parity import commands

REAL_SHA256 = commands.sha256_of


class RobustnessTestCase(unittest.TestCase):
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

    def vanish_when_hashed(self, victim):
        """A stand-in for sha256_of that deletes victim just before hashing
        it, the way a concurrent prune would."""
        def hash_after_delete(path):
            if Path(path) == victim and victim.exists():
                victim.unlink()
            return REAL_SHA256(path)
        return mock.patch("restic_parity.commands.sha256_of", side_effect=hash_after_delete)


class TestParityLock(RobustnessTestCase):
    def test_second_run_is_refused_while_lock_is_held(self):
        with open(self.repo.parity / commands.LOCK_NAME, "a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)   # pretend another run is busy
            for command in ("sync", "verify", "repair"):
                code, _, err = run_cli(command, "--parity", self.repo.parity)
                self.assertEqual(code, 75, command)
                self.assertIn("another restic-parity is already running", err)
        # Released (as it would be if that process had crashed): runs again.
        self.assertEqual(run_cli("sync", "--parity", self.repo.parity)[0], 0)

    def test_status_needs_no_lock(self):
        with open(self.repo.parity / commands.LOCK_NAME, "a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            self.assertEqual(run_cli("status", "--parity", self.repo.parity)[0], 0)


class TestUnexpectedErrors(RobustnessTestCase):
    def test_io_error_exits_70_with_traceback_logged(self):
        broken_disk = OSError(errno.EIO, "Input/output error")
        with mock.patch("restic_parity.commands.sha256_of", side_effect=broken_disk):
            code, _, err = run_cli("verify", "--parity", self.repo.parity)
        self.assertEqual(code, 70)   # never 1: that would claim corruption
        self.assertIn("unexpected error", err)
        self.assertIn("errors.log", err)
        log = (self.repo.parity / "logs" / "errors.log").read_text()
        self.assertIn("Traceback", log)
        self.assertIn("Input/output error", log)


class TestVanishingFiles(RobustnessTestCase):
    def test_file_deleted_during_verify_counts_as_missing(self):
        victim = self.repo.data_packs()[0]
        with self.vanish_when_hashed(victim):
            code, _, err = run_cli("verify", "--parity", self.repo.parity)
        self.assertEqual(code, 3)
        self.assertIn("MISSING", err)
        self.assertFalse((self.repo.parity / "logs" / "errors.log").exists())

    def test_file_deleted_during_sync_is_skipped(self):
        (self.repo.source / "later.bin").write_bytes(b"new tonight " * 50000)
        before = set(self.repo.data_packs())
        self.repo.backup()
        victim = sorted(set(self.repo.data_packs()) - before)[0]
        with self.vanish_when_hashed(victim):
            code, out, _ = run_cli("sync", "--parity", self.repo.parity)
        self.assertEqual(code, 0)
        self.assertIn("disappeared mid-sync", out)
        self.assertFalse((self.repo.parity / "logs" / "errors.log").exists())
        self.assertFalse(list((self.repo.parity / "tmp").iterdir()))


if __name__ == "__main__":
    unittest.main()
