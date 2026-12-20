"""Phase 8: verify --deep / sync --deep, the format 1 -> 2 manifest upgrade,
verify --subset, sync --accept-config and status --prometheus."""

import sqlite3
import unittest

from harness import TestRepo, corrupt, events, make_sample_data, parity_files, run_cli


class OperationsTestCase(unittest.TestCase):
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

    def cli(self, command, *extra):
        return run_cli(command, "--parity", self.repo.parity, *extra)

    def volume_of(self, relpath):
        """The recovery volume (.volNNN+NNN.par2) protecting a repo file."""
        [volume] = (self.repo.parity / "par2" / relpath).parent.glob(f"{relpath.rsplit('/', 1)[-1]}.vol*.par2")
        return volume

    def manifest_sql(self, *statements):
        conn = sqlite3.connect(self.repo.parity / "manifest.db")
        with conn:
            rows = [conn.execute(s).fetchall() for s in statements]
        conn.close()
        return rows


class TestDeep(OperationsTestCase):
    def test_damaged_volume_found_only_by_deep_then_rebuilt(self):
        corrupt(self.volume_of(self.rel), n_bytes=4, seed=1)
        self.assertEqual(self.cli("verify")[0], 0)   # the data is fine; plain verify can't see this

        code, _, err = self.cli("verify", "--deep")
        self.assertEqual(code, 2)
        self.assertIn(f"PARITY DAMAGED {self.rel}", err)
        self.assertNotIn("CORRUPT", err)

        code, out, _ = self.cli("sync", "--deep")
        self.assertEqual(code, 0)
        self.assertIn("Rebuilt missing parity for 1 file(s)", out)
        self.assertEqual(self.cli("verify", "--deep")[0], 0)

    def test_missing_volume_with_index_still_present(self):
        # Plain verify sees a set (its .par2 index is there) and is satisfied.
        self.volume_of(self.rel).unlink()
        self.assertEqual(self.cli("verify")[0], 0)
        code, _, err = self.cli("verify", "--deep")
        self.assertEqual(code, 2)
        self.assertIn("is missing", err)

    def test_sync_deep_never_rebuilds_from_rot(self):
        corrupt(self.volume_of(self.rel), n_bytes=4, seed=2)
        corrupt(self.pack, n_bytes=4, seed=3)
        code, _, err = self.cli("sync", "--deep")
        self.assertEqual(code, 1)
        self.assertIn(f"REFUSED {self.rel}: parity is gone or damaged and the file no longer matches", err)


class TestFormatUpgrade(OperationsTestCase):
    def make_format_1(self):
        """Turn this clone's manifest back into what format 1 looked like."""
        self.manifest_sql("DROP TABLE parity_files",
                          "UPDATE settings SET value = '1' WHERE key = 'format_version'")

    def format_version(self):
        return self.manifest_sql("SELECT value FROM settings WHERE key = 'format_version'")[0][0][0]

    def test_format_1_upgrades_once_and_passes_deep_verify(self):
        self.make_format_1()
        self.assertEqual(self.cli("verify")[0], 0)
        self.assertEqual(self.format_version(), "2")
        [recorded] = self.manifest_sql("SELECT count(*) FROM parity_files")
        self.assertEqual(recorded[0][0], len(parity_files(self.repo)))

        self.assertEqual(self.cli("verify", "--deep")[0], 0)
        self.assertEqual(len(events(self.repo, "upgrade", "manifest_upgraded")), 1)   # not again

    def test_status_does_not_upgrade(self):
        # status takes no lock, so it must not write the manifest.
        self.make_format_1()
        self.assertEqual(self.cli("status")[0], 0)
        self.assertEqual(self.format_version(), "1")

    def test_newer_format_is_refused(self):
        self.manifest_sql("UPDATE settings SET value = '99' WHERE key = 'format_version'")
        code, _, err = self.cli("verify")
        self.assertEqual(code, 64)
        self.assertIn("newer restic-parity", err)


if __name__ == "__main__":
    unittest.main()
