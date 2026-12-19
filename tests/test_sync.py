"""Phase 2: init, sync and status."""

import contextlib
import io
import unittest

from harness import TestRepo, corrupt, make_sample_data, sha256_of
from restic_parity import cli, par2


def run_cli(*args):
    """Run the CLI in-process. Returns (exit code, stdout, stderr)."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main([str(a) for a in args])
    return code, out.getvalue(), err.getvalue()


def repo_fingerprint(repo_root):
    """Everything about a repo's files we promise not to change: the listing
    (folders included), and each file's hash, size, permissions and mtime."""
    print_ = {}
    for path in sorted(repo_root.rglob("*")):
        rel = path.relative_to(repo_root).as_posix()
        st = path.stat()
        if path.is_dir():
            print_[rel] = ("dir", st.st_mode, st.st_mtime_ns)
        else:
            print_[rel] = (sha256_of(path), st.st_size, st.st_mode, st.st_mtime_ns)
    return print_


def parity_files(test_repo):
    return sorted(p.relative_to(test_repo.parity).as_posix()
                  for p in (test_repo.parity / "par2").rglob("*.par2"))


class SyncTestCase(unittest.TestCase):
    """Each test gets a fresh backed-up repo; sync tests change things."""

    def setUp(self):
        self.repo = TestRepo()
        self.addCleanup(self.repo.cleanup)
        make_sample_data(self.repo.source)
        self.repo.backup()

    def init(self, *extra):
        return run_cli("init", "--repo", self.repo.repo, "--parity", self.repo.parity, *extra)

    def sync(self):
        return run_cli("sync", "--parity", self.repo.parity)


class TestInit(SyncTestCase):
    def test_init_creates_parity_folder(self):
        code, out, _ = self.init()
        self.assertEqual(code, 0)
        self.assertTrue((self.repo.parity / "manifest.db").is_file())
        for folder in ("par2", "tmp", "staging", "quarantine", "logs"):
            self.assertTrue((self.repo.parity / folder).is_dir(), folder)

    def test_refuses_parity_inside_repo(self):
        fingerprint = repo_fingerprint(self.repo.repo)
        code, _, err = run_cli("init", "--repo", self.repo.repo, "--parity", self.repo.repo / "parity")
        self.assertEqual(code, 64)
        self.assertIn("outside the repo", err)
        self.assertEqual(repo_fingerprint(self.repo.repo), fingerprint)

    def test_refuses_folder_that_is_not_a_repo(self):
        code, _, err = run_cli("init", "--repo", self.repo.source, "--parity", self.repo.parity)
        self.assertEqual(code, 64)
        self.assertIn("doesn't look like a restic repo", err)

    def test_refuses_non_empty_parity_folder(self):
        self.repo.parity.mkdir()
        (self.repo.parity / "something.txt").write_text("hi")
        code, _, err = self.init()
        self.assertEqual(code, 64)
        self.assertIn("not empty", err)


class TestSync(SyncTestCase):
    def test_sync_covers_every_file_and_leaves_repo_untouched(self):
        self.init()
        before = repo_fingerprint(self.repo.repo)
        code, out, _ = self.sync()
        self.assertEqual(code, 0, out)

        # Ground rule 2: not one byte, timestamp or folder changed.
        self.assertEqual(repo_fingerprint(self.repo.repo), before)

        # Every protected file has its .par2 index and one recovery volume.
        protected = ["config"] + [p.relative_to(self.repo.repo).as_posix()
                                  for folder in ("data", "index", "snapshots", "keys")
                                  for p in self.repo.files_in(folder)]
        files = parity_files(self.repo)
        for relpath in protected:
            self.assertIn(f"par2/{relpath}.par2", files)
            volumes = [f for f in files if f.startswith(f"par2/{relpath}.vol")]
            self.assertEqual(len(volumes), 1, relpath)

    def test_second_sync_changes_nothing(self):
        self.init()
        self.sync()
        files_before = parity_files(self.repo)
        code, out, _ = self.sync()
        self.assertEqual(code, 0)
        self.assertIn("Added parity for 0 file(s), removed 0", out)
        self.assertEqual(parity_files(self.repo), files_before)

    def test_new_backup_adds_only_new_files(self):
        self.init()
        self.sync()
        before = set(parity_files(self.repo))
        (self.repo.source / "new.bin").write_bytes(b"fresh data " * 50000)
        self.repo.backup()
        code, out, _ = self.sync()
        self.assertEqual(code, 0)
        after = set(parity_files(self.repo))
        self.assertTrue(before < after)   # strict superset: nothing lost, something gained
        self.assertNotIn("Added parity for 0", out)

    def test_forgotten_snapshot_loses_its_parity(self):
        self.init()
        self.sync()
        snapshot = self.repo.files_in("snapshots")[0].name
        self.repo.restic("forget", snapshot)
        code, out, _ = self.sync()
        self.assertEqual(code, 0)
        self.assertIn("removed 1", out)
        self.assertFalse([f for f in parity_files(self.repo) if snapshot in f])
        self.assertIn(f"removed parity for snapshots/{snapshot}",
                      (self.repo.parity / "logs" / "sync.log").read_text())

    def test_locked_repo_is_refused(self):
        self.init()
        lock = self.repo.repo / "locks" / ("0" * 64)
        lock.parent.mkdir(exist_ok=True)
        lock.write_bytes(b"pretend restic is running")
        code, _, err = self.sync()
        self.assertEqual(code, 75)
        self.assertIn("locks", err)
        self.assertEqual(parity_files(self.repo), [])

    def test_already_corrupt_file_is_refused_others_protected(self):
        self.init()
        pack = self.repo.data_packs()[0]
        bad = pack.relative_to(self.repo.repo).as_posix()
        corrupt(pack, n_bytes=4, seed=1)
        code, _, err = self.sync()
        self.assertEqual(code, 1)
        self.assertIn(f"REFUSED {bad}", err)
        files = parity_files(self.repo)
        self.assertFalse([f for f in files if bad in f])
        other = self.repo.data_packs()[1].relative_to(self.repo.repo).as_posix()
        self.assertIn(f"par2/{other}.par2", files)

    def test_interrupted_sync_leftovers_are_cleaned(self):
        self.init()
        self.sync()
        # Fake what a crash leaves: a set with no manifest row, and tmp junk.
        orphan = self.repo.parity / "par2" / "data" / "ff" / ("f" * 64 + ".par2")
        orphan.parent.mkdir(parents=True, exist_ok=True)
        orphan.write_bytes(b"half-made")
        (self.repo.parity / "tmp" / "junk").mkdir()
        code, out, _ = self.sync()
        self.assertEqual(code, 0)
        self.assertIn("Cleaned up 1 leftover", out)
        self.assertFalse(orphan.exists())
        self.assertEqual(list((self.repo.parity / "tmp").iterdir()), [])


class TestStatus(SyncTestCase):
    def test_status_before_and_after_sync(self):
        self.init()
        code, out, _ = run_cli("status", "--parity", self.repo.parity)
        self.assertEqual(code, 0)
        self.assertIn("(0.0%)", out)
        self.assertIn("Pending:", out)
        self.assertIn("nothing covered yet", out)

        self.sync()
        code, out, _ = run_cli("status", "--parity", self.repo.parity)
        self.assertEqual(code, 0)
        self.assertIn("(100.0%)", out)
        self.assertNotIn("Pending:", out)

    def test_status_needs_init(self):
        code, _, err = run_cli("status", "--parity", self.repo.parity)
        self.assertEqual(code, 64)
        self.assertIn("run init first", err)


class TestPar2Names(unittest.TestCase):
    def test_protected_name(self):
        self.assertEqual(par2.protected_name("ab12.par2"), "ab12")
        self.assertEqual(par2.protected_name("ab12.vol000+200.par2"), "ab12")
        self.assertEqual(par2.protected_name("config.vol00+05.par2"), "config")
        self.assertIsNone(par2.protected_name("notes.txt"))


if __name__ == "__main__":
    unittest.main()
