"""Phase 3: verify, and sync rebuilding a lost par2 set."""

import shutil
import unittest

from harness import TestRepo, corrupt, events, make_sample_data, repo_fingerprint, run_cli


class VerifyTestCase(unittest.TestCase):
    """Each test gets its own clone of one backed-up and synced template:
    a clean baseline, built once per class."""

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

    def verify(self):
        return run_cli("verify", "--parity", self.repo.parity)

    def relpath(self, path):
        return path.relative_to(self.repo.repo).as_posix()


class TestVerify(VerifyTestCase):
    def test_clean_repo_and_nothing_written(self):
        repo_before = repo_fingerprint(self.repo.repo)
        parity_before = repo_fingerprint(self.repo.parity, skip=("logs",))
        code, out, err = self.verify()
        self.assertEqual(code, 0, err)
        self.assertIn("0 corrupt, 0 missing, 0 without parity", out)
        # Read-only means read-only: repo and parity (apart from the log) unchanged.
        self.assertEqual(repo_fingerprint(self.repo.repo), repo_before)
        self.assertEqual(repo_fingerprint(self.repo.parity, skip=("logs",)), parity_before)
        self.assertEqual(events(self.repo, "verify", "done")[-1]["exit_code"], 0)

    def test_small_damage_is_corrupt_and_repairable(self):
        pack = self.repo.data_packs()[0]
        corrupt(pack, n_bytes=16, seed=5)
        parity_before = repo_fingerprint(self.repo.parity, skip=("logs",))
        code, _, err = self.verify()
        self.assertEqual(code, 1)
        self.assertIn(f"CORRUPT     {self.relpath(pack)} (repairable)", err)
        # par2 verify ran on the damaged file and still wrote nothing.
        self.assertEqual(repo_fingerprint(self.repo.parity, skip=("logs",)), parity_before)

    def test_heavy_damage_is_beyond_parity(self):
        # 1,000 scattered flips hit far more par2 blocks than 10% can rebuild.
        pack = self.repo.data_packs()[0]
        corrupt(pack, n_bytes=1000, seed=6)
        code, _, err = self.verify()
        self.assertEqual(code, 1)
        self.assertIn(f"CORRUPT     {self.relpath(pack)} (beyond parity)", err)

    def test_corrupt_config_uses_stored_hash(self):
        # config isn't named by its hash: only the manifest knows it's wrong.
        corrupt(self.repo.repo / "config", n_bytes=2, seed=7)
        code, _, err = self.verify()
        self.assertEqual(code, 1)
        self.assertIn("CORRUPT     config", err)

    def test_missing_pack(self):
        pack = self.repo.data_packs()[0]
        pack.unlink()
        code, _, err = self.verify()
        self.assertEqual(code, 3)
        self.assertIn(f"MISSING     {self.relpath(pack)}", err)

    def test_new_backup_without_sync_is_pending(self):
        (self.repo.source / "later.bin").write_bytes(b"added after sync " * 40000)
        self.repo.backup()
        code, _, err = self.verify()
        self.assertEqual(code, 2)
        self.assertIn("PENDING", err)

    def test_lost_par2_set_is_unprotected_then_rebuilt(self):
        pack = self.repo.data_packs()[0]
        rel = self.relpath(pack)
        set_folder = self.repo.parity / "par2" / rel
        for file in set_folder.parent.glob(f"{pack.name}*.par2"):
            file.unlink()
        code, _, err = self.verify()
        self.assertEqual(code, 2)
        self.assertIn(f"UNPROTECTED {rel}", err)

        code, out, _ = run_cli("sync", "--parity", self.repo.parity)
        self.assertEqual(code, 0)
        self.assertIn("Rebuilt missing parity for 1 file(s)", out)
        code, _, err = self.verify()
        self.assertEqual(code, 0, err)

    def test_lost_par2_set_not_rebuilt_from_rot(self):
        pack = self.repo.data_packs()[0]
        shutil.rmtree(self.repo.parity / "par2" / "data")   # every data pack's parity, gone
        corrupt(pack, n_bytes=4, seed=8)
        code, _, err = run_cli("sync", "--parity", self.repo.parity)
        self.assertEqual(code, 1)
        self.assertIn(f"REFUSED {self.relpath(pack)}: parity is gone", err)

    def test_locked_repo_is_refused(self):
        lock = self.repo.repo / "locks" / ("0" * 64)
        lock.parent.mkdir(exist_ok=True)
        lock.write_bytes(b"pretend restic is running")
        code, _, err = self.verify()
        self.assertEqual(code, 75)

    def test_worst_problem_decides_exit_code(self):
        # Pick two synced packs, then back up (restic won't back up into a
        # repo we've already damaged), then do the damage.
        missing, damaged = self.repo.data_packs()[:2]
        (self.repo.source / "later.bin").write_bytes(b"pending " * 40000)
        self.repo.backup()
        missing.unlink()
        corrupt(damaged, n_bytes=8, seed=9)
        code, _, err = self.verify()
        self.assertEqual(code, 3)
        # ...and every problem is still reported.
        self.assertIn("MISSING", err)
        self.assertIn("CORRUPT", err)
        self.assertIn("PENDING", err)


if __name__ == "__main__":
    unittest.main()
