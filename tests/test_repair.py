"""Phase 4: repair, dry run and --apply, and the guards around the swap."""

import unittest
from unittest import mock

from harness import TestRepo, corrupt, events, make_sample_data, repo_fingerprint, run_cli, sha256_of
from restic_parity import par2

REAL_PAR2_REPAIR = par2.repair


class RepairTestCase(unittest.TestCase):
    """Each test gets a clone of one backed-up, synced template."""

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

    def repair(self, *extra):
        return run_cli("repair", "--parity", self.repo.parity, *extra)

    def damage(self, path=None, n_bytes=16, seed=11):
        """Corrupt a file (the first pack by default); return its damaged hash."""
        corrupt(path or self.pack, n_bytes=n_bytes, seed=seed)
        return sha256_of(path or self.pack)

    def folder_is_empty(self, name):
        folder = self.repo.parity / name
        return not any(folder.rglob("*"))

    def quarantined(self, rel=None):
        return sorted((self.repo.parity / "quarantine").glob(f"*/{rel or self.rel}"))


class TestRepair(RepairTestCase):
    def test_clean_repo_has_nothing_to_repair(self):
        code, out, _ = self.repair("--apply")
        self.assertEqual(code, 0)
        self.assertIn("Nothing to repair", out)

    def test_dry_run_changes_nothing(self):
        self.damage()
        before = repo_fingerprint(self.repo.repo)
        code, out, _ = self.repair()
        self.assertEqual(code, 1)   # still corrupt: it was only a dry run
        self.assertIn(f"WOULD REPAIR  {self.rel}", out)
        self.assertEqual(repo_fingerprint(self.repo.repo), before)
        self.assertTrue(self.folder_is_empty("staging"))
        self.assertTrue(self.folder_is_empty("quarantine"))

    def test_apply_fixes_the_file_and_restic_agrees(self):
        mode_before = self.pack.stat().st_mode
        damaged_hash = self.damage()
        code, out, err = self.repair("--apply")
        self.assertEqual(code, 0, err)
        self.assertIn(f"REPAIRED      {self.rel}", out)

        self.assertEqual(sha256_of(self.pack), self.pack.name)
        self.assertEqual(self.pack.stat().st_mode, mode_before)
        check = self.repo.check_read_data()
        self.assertEqual(check.returncode, 0, check.stderr)

        # The damaged original is kept, byte for byte.
        [kept] = self.quarantined()
        self.assertEqual(sha256_of(kept), damaged_hash)
        self.assertTrue(self.folder_is_empty("staging"))
        self.assertFalse(list(self.repo.repo.rglob("*.restic-parity-tmp")))
        [repaired] = events(self.repo, "repair", "repaired")
        self.assertEqual(repaired["path"], self.rel)

        code, _, err = run_cli("verify", "--parity", self.repo.parity)
        self.assertEqual(code, 0, err)

    def test_beyond_parity_is_left_alone(self):
        self.damage(n_bytes=1000)
        before = repo_fingerprint(self.repo.repo)
        code, _, err = self.repair("--apply")
        self.assertEqual(code, 1)
        self.assertIn(f"CANNOT REPAIR {self.rel}: damage is beyond parity", err)
        self.assertEqual(repo_fingerprint(self.repo.repo), before)
        self.assertTrue(self.folder_is_empty("quarantine"))

    def test_config_is_repaired_from_stored_hash(self):
        config = self.repo.repo / "config"
        good_hash = sha256_of(config)
        self.damage(config, n_bytes=2)
        code, out, err = self.repair("--apply")
        self.assertEqual(code, 0, err)
        self.assertEqual(sha256_of(config), good_hash)
        self.assertEqual(self.repo.check_read_data().returncode, 0)

    def test_missing_file_repairs_the_rest_and_exits_3(self):
        gone = self.repo.data_packs()[1]
        gone.unlink()
        self.damage()
        code, out, err = self.repair("--apply")
        self.assertEqual(code, 3)
        self.assertIn(f"REPAIRED      {self.rel}", out)
        self.assertIn("MISSING", err)

    def test_each_run_keeps_its_own_quarantine(self):
        self.damage(seed=1)
        self.assertEqual(self.repair("--apply")[0], 0)
        self.damage(seed=2)
        self.assertEqual(self.repair("--apply")[0], 0)
        kept = self.quarantined()
        self.assertEqual(len(kept), 2)
        self.assertNotEqual(sha256_of(kept[0]), sha256_of(kept[1]))


class TestRepairGuards(RepairTestCase):
    """Failures that can't be caused for real, forced by wrapping par2.repair
    so we can prove our own checks catch them."""

    def test_wrong_fix_is_refused(self):
        def bad_repair(base_dir, par2_file, target):
            REAL_PAR2_REPAIR(base_dir, par2_file, target)
            target.write_bytes(b"par2 says it worked, but these bytes are wrong")
            return par2.VERIFY_OK

        self.damage()
        before = repo_fingerprint(self.repo.repo)
        with mock.patch("restic_parity.par2.repair", side_effect=bad_repair):
            code, _, err = self.repair("--apply")
        self.assertEqual(code, 1)
        self.assertIn("failed its SHA-256 check", err)
        self.assertEqual(repo_fingerprint(self.repo.repo), before)
        self.assertTrue(self.folder_is_empty("quarantine"))

    def test_file_changed_after_staging_is_left_alone(self):
        def repair_then_meddle(base_dir, par2_file, target):
            outcome = REAL_PAR2_REPAIR(base_dir, par2_file, target)
            corrupt(self.pack, n_bytes=4, seed=99)   # something else touches the original
            return outcome

        self.damage()
        with mock.patch("restic_parity.par2.repair", side_effect=repair_then_meddle):
            code, _, err = self.repair("--apply")
        meddled = sha256_of(self.pack)
        self.assertEqual(code, 1)
        self.assertIn("changed after it was staged", err)
        self.assertEqual(sha256_of(self.pack), meddled)
        self.assertTrue(self.folder_is_empty("quarantine"))

    def test_lock_appearing_mid_run_stops_before_swap(self):
        def repair_then_lock(base_dir, par2_file, target):
            outcome = REAL_PAR2_REPAIR(base_dir, par2_file, target)
            lock = self.repo.repo / "locks" / ("0" * 64)
            lock.parent.mkdir(exist_ok=True)
            lock.write_bytes(b"restic started meanwhile")
            return outcome

        damaged_hash = self.damage()
        with mock.patch("restic_parity.par2.repair", side_effect=repair_then_lock):
            code, _, err = self.repair("--apply")
        self.assertEqual(code, 75)
        self.assertEqual(sha256_of(self.pack), damaged_hash)
        self.assertTrue(self.folder_is_empty("quarantine"))
        [stopped] = events(self.repo, "repair", "stopped")
        self.assertEqual(stopped["reason"], "repo locked")


if __name__ == "__main__":
    unittest.main()
