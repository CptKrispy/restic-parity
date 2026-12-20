"""Phase 9: the recovery procedures in docs/RUNBOOK.md, run step by step, so
the runbook can't promise something the code doesn't do.

(Undoing an accepted config is tested in test_operations.py,
TestAcceptConfig.test_rot_accepted_by_mistake_can_still_be_undone.)
"""

import shutil
import unittest
from unittest import mock

from harness import TestRepo, corrupt, make_sample_data, run_cli, sha256_of
from restic_parity import par2

REAL_PAR2_REPAIR = par2.repair


class RunbookTestCase(unittest.TestCase):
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

    def cli(self, command, *extra):
        return run_cli(command, "--parity", self.repo.parity, *extra)


class TestProcedureManifestDamaged(RunbookTestCase):
    def test_restore_backup_then_sync(self):
        # A backup copy older than the parity on disk: what you'd have if a
        # sync built parity and then died before refreshing manifest.db.bak.
        backup = self.repo.parity / "manifest.db.bak"
        older = self.repo.root / "older.bak"
        shutil.copy(backup, older)
        (self.repo.source / "later.bin").write_bytes(b"synced after the backup copy " * 30000)
        self.repo.backup()
        self.assertEqual(self.cli("sync")[0], 0)
        shutil.copy(older, backup)

        # The damage, then the runbook's steps.
        with open(self.repo.parity / "manifest.db", "r+b") as f:
            f.write(b"\x00" * 64)
        self.assertEqual(self.cli("verify")[0], 4)                           # 1. exit 4
        shutil.copy(backup, self.repo.parity / "manifest.db")                # 2. restore the copy
        code, out, err = self.cli("sync")                                    # 3. sync
        self.assertEqual(code, 0, err)
        self.assertIn("Cleaned up", out)    # parity the old copy didn't know about: rebuilt cleanly
        self.assertEqual(self.cli("verify", "--deep")[0], 0)                 # 4. verify --deep is clean
        self.assertIn("(100.0%)", self.cli("status")[1])


class TestProcedureStagingLeftovers(RunbookTestCase):
    def test_delete_leftover_staging_then_repair_again(self):
        pack = self.repo.data_packs()[0]
        corrupt(pack, n_bytes=8, seed=1)

        def bad_repair(base_dir, par2_file, target):
            REAL_PAR2_REPAIR(base_dir, par2_file, target)
            target.write_bytes(b"wrong")
            return par2.VERIFY_OK

        with mock.patch("restic_parity.par2.repair", side_effect=bad_repair):
            self.assertEqual(self.cli("repair", "--apply")[0], 1)
        leftovers = list((self.repo.parity / "staging").iterdir())
        self.assertEqual(len(leftovers), 1)                                  # 1. status shows it

        shutil.rmtree(leftovers[0])                                          # 2. delete it
        code, _, err = self.cli("repair", "--apply")                         # 3. repair again
        self.assertEqual(code, 0, err)
        self.assertEqual(sha256_of(pack), pack.name)
        self.assertEqual(self.repo.check_read_data().returncode, 0)          # 4. restic agrees


if __name__ == "__main__":
    unittest.main()
