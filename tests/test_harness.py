"""Phase 1: prove the test harness works and restic's design claim holds."""

import tempfile
import unittest
from pathlib import Path

import shutil

from harness import (HASHED_FOLDERS, TestRepo, compare_trees, corrupt, make_sample_data,
                     marked_folder, sha256_of)


class TestWithRepo(unittest.TestCase):
    """Builds one backed-up repo for the whole class; restic init and backup
    are the slow part, and these tests only read the repo or corrupt a copy."""

    @classmethod
    def setUpClass(cls):
        cls.repo = TestRepo()
        make_sample_data(cls.repo.source)
        cls.repo.backup()

    @classmethod
    def tearDownClass(cls):
        cls.repo.cleanup()

    def test_files_are_named_by_their_sha256(self):
        # The whole tool rests on this: hash a file, compare to its name.
        checked = 0
        for folder in HASHED_FOLDERS:
            for path in self.repo.files_in(folder):
                self.assertEqual(sha256_of(path), path.name, f"{folder}/{path.name}")
                checked += 1
        # Several data packs plus index, snapshot and key files.
        self.assertGreater(len(self.repo.data_packs()), 2)
        self.assertGreater(checked, 5)

    def test_clean_repo_passes_check(self):
        result = self.repo.check_read_data()
        self.assertEqual(result.returncode, 0, result.stderr)


class TestCorruptionIsDetected(unittest.TestCase):
    def test_corrupted_pack_fails_check(self):
        # Its own repo, because this test damages it.
        with TestRepo() as repo:
            make_sample_data(repo.source)
            repo.backup()
            pack = repo.data_packs()[0]
            corrupt(pack, n_bytes=16, seed=42)

            result = repo.check_read_data()
            self.assertNotEqual(result.returncode, 0)
            # The file no longer hashes to its own name: verify's job, later.
            self.assertNotEqual(sha256_of(pack), pack.name)


class TestCorruptHelper(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(marked_folder())

    def _sample_file(self, name):
        path = self.root / name
        path.write_bytes(bytes(range(256)) * 64)  # 16 KiB of known content
        return path

    def test_same_seed_same_damage(self):
        a, b = self._sample_file("a.bin"), self._sample_file("b.bin")
        offsets_a = corrupt(a, n_bytes=10, seed=7)
        offsets_b = corrupt(b, n_bytes=10, seed=7)
        self.assertEqual(offsets_a, offsets_b)
        self.assertEqual(a.read_bytes(), b.read_bytes())

    def test_exactly_n_bytes_change(self):
        path = self._sample_file("c.bin")
        before = path.read_bytes()
        offsets = corrupt(path, n_bytes=10, seed=3)
        after = path.read_bytes()
        changed = [i for i in range(len(before)) if before[i] != after[i]]
        self.assertEqual(changed, offsets)
        self.assertEqual(len(changed), 10)

    def test_refuses_outside_marked_folder(self):
        with tempfile.TemporaryDirectory() as plain:
            victim = Path(plain) / "not-a-test-repo.bin"
            victim.write_bytes(b"\x00" * 1024)
            with self.assertRaises(PermissionError):
                corrupt(victim)
            self.assertEqual(victim.read_bytes(), b"\x00" * 1024)



class TestCompareTrees(unittest.TestCase):
    """compare_trees only ever says "identical" in the end-to-end test, so
    prove here that it notices each kind of difference."""

    def test_finds_every_kind_of_difference(self):
        with marked_folder() as root:
            left = root / "left"
            make_sample_data(left, seed=1)
            right = root / "right"
            shutil.copytree(left, right)
            self.assertEqual(compare_trees(left, right), [])

            corrupt(right / "notes.txt", n_bytes=1, seed=1)
            (right / "duplicate.bin").unlink()
            (right / "extra.txt").write_text("not in the original")
            shutil.rmtree(right / "dir2")
            (right / "dir2").write_text("a file where a folder was")

            problems = compare_trees(left, right)
            self.assertIn("content differs: notes.txt", problems)
            self.assertIn(f"only in {left}: duplicate.bin", problems)
            self.assertIn(f"only in {right}: extra.txt", problems)
            self.assertIn("file vs folder: dir2", problems)

if __name__ == "__main__":
    unittest.main()
