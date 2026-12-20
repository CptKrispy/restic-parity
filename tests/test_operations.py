"""Phase 8: verify --deep / sync --deep, the format 1 -> 2 manifest upgrade,
verify --subset, sync --accept-config and status --prometheus."""

import json
import re
import shutil
import sqlite3
import subprocess
import unittest
from datetime import date
from unittest import mock

from harness import TestRepo, corrupt, events, make_sample_data, parity_files, run_cli, sha256_of
from restic_parity import commands
from restic_parity.repo import Repo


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



class TestSubset(OperationsTestCase):
    def slice_of(self, relpath, m):
        return next(n for n in range(1, m + 1) if commands.in_slice(relpath, n, m))

    def test_slices_cover_every_file_exactly_once(self):
        files = Repo(self.repo.repo).protected_files()
        for m in (2, 3, 7):
            seen = []
            for n in range(1, m + 1):
                seen += [f for f in files if commands.in_slice(f, n, m)]
            self.assertEqual(sorted(seen), sorted(files), f"m={m}")   # no file twice, none skipped

    def test_checked_counts_add_up_to_the_whole_repo(self):
        total = 0
        for n in (1, 2, 3):
            code, out, _ = self.cli("verify", "--subset", f"{n}/3", "--json")
            self.assertEqual(code, 0)
            answer = json.loads(out)
            self.assertEqual(answer["subset"], f"{n}/3")
            total += answer["checked"]
        self.assertEqual(total, len(Repo(self.repo.repo).protected_files()))

    def test_damage_is_found_only_in_its_own_slice(self):
        corrupt(self.pack, n_bytes=4, seed=4)
        home = self.slice_of(self.rel, 3)
        for n in (1, 2, 3):
            code, _, err = self.cli("verify", "--subset", f"{n}/3")
            self.assertEqual(code, 1 if n == home else 0, f"slice {n}")
            self.assertEqual("CORRUPT" in err, n == home)

    def test_only_the_slice_is_read(self):
        # The point of --subset is reading less. Count what gets hashed.
        files = Repo(self.repo.repo).protected_files()
        in_slice = {f for f in files if commands.in_slice(f, 2, 3)}
        real = commands.sha256_of
        with mock.patch("restic_parity.commands.sha256_of", side_effect=real) as hashed:
            self.cli("verify", "--subset", "2/3")
        read = {path.relative_to(self.repo.repo).as_posix() for (path,), _ in hashed.call_args_list}
        self.assertEqual(read, in_slice)

    def test_missing_files_are_found_by_every_slice(self):
        self.pack.unlink()
        for n in (1, 2, 3):
            self.assertEqual(self.cli("verify", "--subset", f"{n}/3")[0], 3, f"slice {n}")

    def test_auto_picks_the_slice_from_the_date(self):
        # 2026-01-05 is day 5 of the year: 5 % 7 + 1 = 6.
        self.assertEqual(commands.parse_subset("auto/7", today=date(2026, 1, 5)), (6, 7))
        self.assertEqual(commands.parse_subset("3/7"), (3, 7))

    def test_bad_subset_is_a_usage_error(self):
        for bad in ("0/7", "8/7", "x/7", "7"):
            with self.assertRaises(SystemExit) as stop:
                self.cli("verify", "--subset", bad)
            self.assertEqual(stop.exception.code, 64, bad)


class TestAcceptConfig(OperationsTestCase):
    """restic 0.20 already creates the newest repo format, so there's no real
    restic migrate to run here: the change to config is simulated."""

    def setUp(self):
        super().setUp()
        self.config = self.repo.repo / "config"
        self.original_hash = sha256_of(self.config)

    def migrate(self):
        """Stand-in for restic migrate: every byte of config changes."""
        corrupt(self.config, n_bytes=self.config.stat().st_size, seed=5)

    def test_changed_config_gets_a_hint_then_is_accepted(self):
        self.migrate()
        code, _, err = self.cli("verify")
        self.assertEqual(code, 1)
        self.assertIn("--accept-config", err)

        code, out, err = self.cli("sync", "--accept-config")
        self.assertEqual(code, 0, err)
        self.assertIn("Accepted the changed config", out)
        self.assertEqual(self.cli("verify")[0], 0)

        [accepted] = events(self.repo, "sync", "config_accepted")
        self.assertEqual(accepted["old_sha256"], self.original_hash)
        self.assertEqual(accepted["new_sha256"], sha256_of(self.config))

    def test_rot_accepted_by_mistake_can_still_be_undone(self):
        # The safety net is for this case: a few flipped bytes (rot) accepted
        # as if they were a migration. The old par2 set plus the kept config
        # rebuild the original. (After a real migrate, which rewrites the whole
        # file, par2 can't rebuild the old one, and nothing needs to.)
        corrupt(self.config, n_bytes=2, seed=6)
        self.cli("sync", "--accept-config")
        [accepted] = events(self.repo, "sync", "config_accepted")
        kept = self.repo.parity / accepted["kept"]
        work = self.repo.root / "rescue"
        work.mkdir()
        shutil.copy(kept / "config", work / "config")
        (work / "config").chmod(0o600)
        result = subprocess.run(["par2", "repair", "-q", "-q", "-B", str(work), str(kept / "par2" / "config.par2"),
                                 str(work / "config")], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(sha256_of(work / "config"), self.original_hash)

    def test_unchanged_config_is_refused(self):
        self.migrate()
        self.cli("sync", "--accept-config")
        code, _, err = self.cli("sync", "--accept-config")   # nothing new to accept
        self.assertEqual(code, 64)
        self.assertIn("hasn't changed", err)


def parse_textfile(text):
    """A small reader for the Prometheus text format: returns
    {metric name: {labels string: value}}, and checks every metric has its
    HELP and TYPE lines first, as node_exporter expects."""
    sample = re.compile(r'^([a-z_]+)\{([^}]*)\} (-?[0-9.]+)$')
    declared, metrics = set(), {}
    for line in text.splitlines():
        if line.startswith("# TYPE "):
            declared.add(line.split()[2])
        elif line.startswith("# HELP "):
            continue
        else:
            match = sample.match(line)
            assert match, f"not a valid sample line: {line!r}"
            name, labels, value = match.groups()
            assert name in declared, f"{name} used before its TYPE line"
            metrics.setdefault(name, {})[labels] = float(value)
    return metrics


class TestPrometheus(OperationsTestCase):
    def write_metrics(self):
        prom = self.repo.root / "restic_parity.prom"
        code, _, err = self.cli("status", "--prometheus", prom)
        self.assertEqual(code, 0, err)
        return prom, parse_textfile(prom.read_text())

    def only(self, metrics, name):
        [value] = metrics[name].values()
        return value

    def test_numbers_match_status_json(self):
        _, metrics = self.write_metrics()
        _, out, _ = self.cli("status", "--json")
        answer = json.loads(out)
        self.assertEqual(self.only(metrics, "restic_parity_files_total"), answer["files"]["total"])
        self.assertEqual(self.only(metrics, "restic_parity_files_covered"), answer["files"]["covered"])
        self.assertEqual(self.only(metrics, "restic_parity_parity_bytes"), answer["bytes"]["parity"])
        self.assertIn("restic_parity_last_sync_timestamp_seconds", metrics)
        # Every sample carries the parity folder as a label.
        for samples in metrics.values():
            for labels in samples:
                self.assertIn(f'parity="{self.repo.parity.resolve()}"', labels)

    def test_no_verify_metrics_before_the_first_verify(self):
        # A missing series means "never verified"; a 0 would claim "clean".
        _, metrics = self.write_metrics()
        self.assertNotIn("restic_parity_last_verify_exit_code", metrics)
        self.assertNotIn("restic_parity_verify_problems", metrics)

    def test_verify_results_show_up(self):
        corrupt(self.pack, n_bytes=4, seed=7)
        self.cli("verify")
        _, metrics = self.write_metrics()
        self.assertEqual(self.only(metrics, "restic_parity_last_verify_exit_code"), 1)
        problems = {re.search(r'problem="(\w+)"', k).group(1): v
                    for k, v in metrics["restic_parity_verify_problems"].items()}
        self.assertEqual(problems["corrupt"], 1)
        self.assertEqual(problems["missing"], 0)

    def test_written_atomically(self):
        prom, _ = self.write_metrics()
        leftovers = [p.name for p in prom.parent.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])

if __name__ == "__main__":
    unittest.main()
