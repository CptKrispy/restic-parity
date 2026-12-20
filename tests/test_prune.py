"""Phase 6: prune, and wrap (verify -> restic command -> sync)."""

import os
import random
import unittest
from pathlib import PurePosixPath
from unittest import mock

from harness import (TestRepo, compare_trees, corrupt, events, make_sample_data, parity_files,
                     repo_fingerprint, run_cli, test_password)
from restic_parity import par2
from restic_parity.manifest import Manifest
from restic_parity.repo import Repo


def protected(test_repo):
    return set(Repo(test_repo.repo).protected_files())


TEMPLATE = None


def setUpModule():
    """One template for every class in this file: two backups with files
    deleted and added in between, synced after each (the nightly routine).
    Nothing pruned yet. Built once; each test works on a clone."""
    global TEMPLATE
    t = TEMPLATE = TestRepo()
    make_sample_data(t.source)
    t.backup()
    run_cli("init", "--repo", t.repo, "--parity", t.parity)
    run_cli("sync", "--parity", t.parity)

    # Delete four blobs (leaving their old packs partly unused) and add three.
    for name in ("dir1/blob1.bin", "dir1/blob4.bin", "dir2/blob5.bin", "dir0/blob9.bin"):
        (t.source / name).unlink()
    rng = random.Random(99)
    for i in range(3):
        (t.source / f"new{i}.bin").write_bytes(rng.randbytes(700 * 1024))
    t.backup()
    code, _, err = run_cli("sync", "--parity", t.parity)
    assert code == 0, err


def tearDownModule():
    TEMPLATE.cleanup()


class PruneTestCase(unittest.TestCase):
    def setUp(self):
        self.template = TEMPLATE
        self.repo = TEMPLATE.clone()
        self.addCleanup(self.repo.cleanup)
        # restic, run by wrap, reads the password from the environment.
        self.enterContext(mock.patch.dict(os.environ, {"RESTIC_PASSWORD": test_password()}))

    def restic_command(self, *args):
        return ["restic", "--no-cache", "--quiet", "-r", str(self.repo.repo), *args]

    def prune_command(self):
        # --max-unused 0: repack every partly used pack, so the test reliably
        # gets brand-new packs as well as deleted ones.
        return self.restic_command("forget", "--keep-last", "1", "--prune", "--max-unused", "0")

    def wrap(self, *command, skip_verify=False):
        flags = ["--skip-verify"] if skip_verify else []
        return run_cli("wrap", "--parity", self.repo.parity, *flags, "--", *command)

    def snapshot_count(self):
        return len(self.repo.files_in("snapshots"))


class TestWrappedPrune(PruneTestCase):
    def test_prune_through_wrap_keeps_parity_in_step(self):
        before = protected(self.repo)
        code, out, err = self.wrap(*self.prune_command())
        self.assertEqual(code, 0, err)
        after = protected(self.repo)

        # The prune really rewrote the repo: packs both removed and added.
        removed, added = before - after, after - before
        self.assertTrue([p for p in removed if p.startswith("data/")], "prune removed no packs")
        self.assertTrue([p for p in added if p.startswith("data/")], "prune added no packs")
        self.assertEqual(self.snapshot_count(), 1)

        # Manifest rows, par2 sets and repo files are exactly the same set.
        manifest = Manifest(self.repo.parity / "manifest.db")
        self.assertEqual(manifest.paths(), after)
        manifest.close()
        # par2/data/ab/<id>.vol000+200.par2 protects data/ab/<id>.
        sets = set()
        for f in parity_files(self.repo):
            path = PurePosixPath(f).relative_to("par2")
            sets.add((path.parent / par2.protected_name(path.name)).as_posix())
        self.assertEqual(sets, after)

        # Every removal was logged, and no empty folders were left behind.
        logged = {e["path"] for e in events(self.repo, "sync", "removed")}
        self.assertEqual(logged, removed)
        empty = [p for p in (self.repo.parity / "par2").rglob("*") if p.is_dir() and not any(p.iterdir())]
        self.assertEqual(empty, [])

        self.assertIn("(100.0%)", run_cli("status", "--parity", self.repo.parity)[1])
        self.assertEqual(run_cli("verify", "--parity", self.repo.parity)[0], 0)

        # The repacked data is real: restic agrees, and a restore matches.
        check = self.repo.check_read_data()
        self.assertEqual(check.returncode, 0, check.stderr)
        restored = self.repo.root / "restored"
        # A clone's snapshots still record the template's source path.
        self.repo.restic("restore", f"latest:{self.template.source}", "--target", str(restored))
        self.assertEqual(compare_trees(self.repo.source, restored), [])

    def test_damage_blocks_the_prune(self):
        corrupt(self.repo.data_packs()[0], n_bytes=8, seed=3)
        before = repo_fingerprint(self.repo.repo)
        code, out, err = self.wrap(*self.prune_command())
        self.assertEqual(code, 65)
        self.assertIn("CORRUPT", err)               # you're shown which file
        self.assertIn("repair", err)
        self.assertEqual(repo_fingerprint(self.repo.repo), before)   # prune never ran
        self.assertEqual(self.snapshot_count(), 2)

    def test_locked_repo_runs_nothing(self):
        lock = self.repo.repo / "locks" / ("0" * 64)
        lock.parent.mkdir(exist_ok=True)
        lock.write_bytes(b"restic is busy")
        code, _, _ = self.wrap(*self.prune_command())
        self.assertEqual(code, 75)
        self.assertEqual(self.snapshot_count(), 2)


class TestWrapSafetyChecks(PruneTestCase):
    def test_other_repo_is_refused(self):
        other = self.repo.root / "some-other-repo"
        code, _, err = self.wrap("restic", "-r", str(other), "forget", "--keep-last", "1", "--prune")
        self.assertEqual(code, 64)
        self.assertIn("but this parity folder protects", err)
        self.assertEqual(self.snapshot_count(), 2)

    def test_unknown_repo_is_refused(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("RESTIC_REPOSITORY", None)
            code, _, err = self.wrap("restic", "forget", "--keep-last", "1", "--prune")
        self.assertEqual(code, 64)
        self.assertIn("can't tell which repo", err)

    def test_repo_from_environment_is_accepted(self):
        with mock.patch.dict(os.environ, {"RESTIC_REPOSITORY": str(self.repo.repo)}):
            code, _, err = self.wrap("restic", "--no-cache", "--quiet", "list", "locks")
        self.assertEqual(code, 0, err)

    def test_only_restic_commands(self):
        code, _, err = self.wrap("rm", "-rf", str(self.repo.repo))
        self.assertEqual(code, 64)
        self.assertIn("restic commands only", err)
        self.assertTrue((self.repo.repo / "config").is_file())

    def test_failed_restic_command_still_syncs(self):
        code, _, _ = self.wrap(*self.restic_command("backup", str(self.repo.root / "does-not-exist")))
        self.assertNotEqual(code, 0)   # restic's own exit code comes back
        [done] = events(self.repo, "wrap", "done")
        self.assertIsNone(done["sync_error"])   # sync ran, and worked

    def test_skip_verify_runs_even_with_damage(self):
        corrupt(self.repo.data_packs()[0], n_bytes=8, seed=4)
        verifies_before = len(events(self.repo, "verify"))
        code, _, err = self.wrap(*self.restic_command("list", "locks"), skip_verify=True)
        self.assertEqual(code, 0, err)
        self.assertEqual(len(events(self.repo, "verify")), verifies_before)   # verify really didn't run

    def test_skip_verify_still_refuses_when_files_are_missing(self):
        # Otherwise the nightly backup's sync would quietly forget a pack
        # that vanished by accident, and the next verify would look clean.
        pack = self.repo.data_packs()[0]
        pack.unlink()
        code, _, err = self.wrap(*self.restic_command("backup", str(self.repo.source)), skip_verify=True)
        self.assertEqual(code, 65)
        self.assertIn("missing", err)
        self.assertEqual(self.snapshot_count(), 2)                     # restic never ran
        self.assertEqual(events(self.repo, "sync", "removed"), [])     # nothing was forgotten
        self.assertEqual(run_cli("verify", "--parity", self.repo.parity)[0], 3)   # still reported

    def test_wrapped_backup_adds_parity(self):
        (self.repo.source / "tonight.bin").write_bytes(b"nightly " * 60000)
        code, _, err = self.wrap(*self.restic_command("backup", str(self.repo.source)), skip_verify=True)
        self.assertEqual(code, 0, err)
        self.assertIn("(100.0%)", run_cli("status", "--parity", self.repo.parity)[1])


class TestWithoutWrap(PruneTestCase):
    """What happens when the steps are run by hand in the wrong order, and
    the known limit of plain sync. Both are described in the README."""

    def test_verify_between_prune_and_sync_reports_missing(self):
        self.repo.restic("forget", "--keep-last", "1", "--prune", "--max-unused", "0")   # no wrap
        code, _, err = run_cli("verify", "--parity", self.repo.parity)
        self.assertEqual(code, 3)
        self.assertIn("MISSING", err)
        self.assertIn("PENDING", err)

    def test_plain_sync_cannot_tell_accidental_loss_from_prune(self):
        pack = self.repo.data_packs()[0]
        rel = pack.relative_to(self.repo.repo).as_posix()
        pack.unlink()   # an accident, not a prune
        code, out, _ = run_cli("sync", "--parity", self.repo.parity)
        self.assertEqual(code, 0)          # sync can't know the difference...
        self.assertIn("removed 1", out)
        removed = [e["path"] for e in events(self.repo, "sync", "removed")]
        self.assertEqual(removed, [rel])   # ...but it leaves a trail


if __name__ == "__main__":
    unittest.main()
