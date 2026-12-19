"""Phase 5: the whole story through the real command line, ending with a
restore compared byte for byte against the original files."""

import subprocess
import sys
import unittest
from pathlib import Path

from harness import TestRepo, compare_trees, corrupt, make_sample_data, repo_fingerprint, sha256_of

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def tool(*args):
    """Run restic-parity as a separate program, exactly as cron would, so
    exit codes go through sys.exit in __main__.py."""
    command = [sys.executable, "-m", "restic_parity", *map(str, args)]
    return subprocess.run(command, cwd=PROJECT_ROOT, capture_output=True, text=True)


class TestEndToEnd(unittest.TestCase):
    def test_backup_damage_repair_restore(self):
        with TestRepo() as repo:   # built from scratch: nothing inherited
            # 1. Back up.
            make_sample_data(repo.source)
            repo.backup()

            # 2. Protect it.
            self.assertEqual(tool("init", "--repo", repo.repo, "--parity", repo.parity).returncode, 0)
            self.assertEqual(tool("sync", "--parity", repo.parity).returncode, 0)
            self.assertIn("(100.0%)", tool("status", "--parity", repo.parity).stdout)

            # 3. Damage one file of every kind we protect (two packs).
            victims = {
                "pack A": repo.data_packs()[0],
                "pack B": repo.data_packs()[1],
                "index": repo.files_in("index")[0],
                "snapshot": repo.files_in("snapshots")[0],
                "config": repo.repo / "config",
            }
            damaged_hashes = {}
            for seed, path in enumerate(victims.values(), start=100):
                corrupt(path, n_bytes=3, seed=seed)
                damaged_hashes[path.relative_to(repo.repo).as_posix()] = sha256_of(path)

            # 4. Negative control: the damage must matter to restic, or the
            # rest of this test proves nothing.
            self.assertNotEqual(repo.check_read_data().returncode, 0)

            # 5. verify names exactly the damaged files.
            result = tool("verify", "--parity", repo.parity)
            self.assertEqual(result.returncode, 1, result.stderr)
            flagged = {line.split()[1] for line in result.stderr.splitlines() if line.startswith("CORRUPT")}
            self.assertEqual(flagged, set(damaged_hashes))

            # 6. A dry run changes nothing.
            before = repo_fingerprint(repo.repo)
            self.assertEqual(tool("repair", "--parity", repo.parity).returncode, 1)
            self.assertEqual(repo_fingerprint(repo.repo), before)

            # 7. --apply fixes all five.
            result = tool("repair", "--parity", repo.parity, "--apply")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.count("REPAIRED"), len(damaged_hashes))

            # 8 and 9. restic and verify both agree the repo is healthy.
            check = repo.check_read_data()
            self.assertEqual(check.returncode, 0, check.stderr)
            self.assertEqual(tool("verify", "--parity", repo.parity).returncode, 0)

            # 10. The real proof: the files come back, byte for byte.
            restored = repo.root / "restored"
            repo.restic("restore", f"latest:{repo.source}", "--target", str(restored))
            self.assertEqual(compare_trees(repo.source, restored), [])

            # 11. Quarantine kept every damaged original, exactly as it was.
            quarantine = repo.parity / "quarantine"
            kept = {p.relative_to(next(quarantine.iterdir())).as_posix(): sha256_of(p)
                    for p in quarantine.rglob("*") if p.is_file()}
            self.assertEqual(kept, damaged_hashes)


if __name__ == "__main__":
    unittest.main()
