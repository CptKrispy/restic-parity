"""Test helpers: throwaway restic repos, sample data, and deliberate corruption.

Everything here works inside a temporary folder that this module creates and
marks. Nothing in this file may touch a real backup repository (ground rule 1),
and corrupt() enforces that in code rather than trusting the caller.
"""

import contextlib
import io
import json
import os
import random
import secrets
import shutil
import subprocess
import tempfile
from pathlib import Path

from restic_parity import cli
from restic_parity.manifest import Manifest
from restic_parity.repo import HASHED_FOLDERS, sha256_of  # noqa: F401 (re-exported for tests)

# A file with this name marks a folder as "made by the test harness".
# corrupt() refuses to touch anything that isn't inside such a folder.
MARKER_NAME = ".restic-parity-test"

# Tests read the repo password from this environment variable (ground rule 5).
PASSWORD_ENV = "RESTIC_PARITY_TEST_PASSWORD"

def test_password():
    """Get the test password from the environment, or make a random one.

    The random password exists only in this process's memory and in the
    environment handed to restic. It is never written to disk or printed.
    """
    password = os.environ.get(PASSWORD_ENV)
    if not password:
        password = secrets.token_hex(16)
        os.environ[PASSWORD_ENV] = password
    return password


@contextlib.contextmanager
def marked_folder():
    """A marked temp folder with no repo in it, for tests that only need
    somewhere corrupt() is allowed to work. Skips the slow restic init."""
    root = Path(tempfile.mkdtemp(prefix="restic-parity-test-"))
    (root / MARKER_NAME).write_text("created by the restic-parity test harness\n")
    try:
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


class TestRepo:
    """A throwaway restic repository in its own marked temp folder.

    Use it as a context manager so the folder is always cleaned up:

        with TestRepo() as repo:
            repo.backup(some_folder)
    """

    # Tell unittest's discovery this is a helper, not a test case.
    __test__ = False

    def __init__(self, _copy_of=None):
        self.root = Path(tempfile.mkdtemp(prefix="restic-parity-test-"))
        self.repo = self.root / "repo"
        self.parity = self.root / "parity"   # outside the repo, created by init
        self.source = self.root / "source"
        if _copy_of is None:
            (self.root / MARKER_NAME).write_text("created by the restic-parity test harness\n")
            self.source.mkdir()
            self.restic("init")
        else:
            # Copy the marker, source, repo and parity folder as they are.
            shutil.copytree(_copy_of.root, self.root, dirs_exist_ok=True)

    def clone(self):
        """An independent copy of this repo (and its parity folder, if any)
        in a new marked temp folder: milliseconds instead of a restic init
        plus backup. Tests that damage things each work on their own clone."""
        copy = TestRepo(_copy_of=self)
        manifest_path = copy.parity / "manifest.db"
        if manifest_path.is_file():
            # The manifest stores the repo's absolute path, which still points
            # at the template. Point it at the copy instead (test-only tweak).
            manifest = Manifest(manifest_path)
            manifest.set_setting("repo_path", copy.repo.resolve())
            manifest.close()
        return copy

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.cleanup()

    def cleanup(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def restic(self, *args, check=True):
        """Run restic against this repo and return the finished process.

        --no-cache keeps restic from reading or writing ~/.cache/restic, so a
        corrupted pack can't hide behind a cached copy and test runs leave no
        litter behind.
        """
        env = dict(os.environ)
        env["RESTIC_PASSWORD"] = test_password()
        command = ["restic", "--no-cache", "--quiet", "-r", str(self.repo), *args]
        return subprocess.run(command, env=env, capture_output=True, text=True, check=check)

    def backup(self, folder=None):
        # A 4 MiB pack size (restic's minimum) splits our ~12 MiB of sample data
        # into several packs, so there is more than one file worth protecting.
        self.restic("backup", "--pack-size", "4", str(folder or self.source))

    def check_read_data(self):
        """Run a full restic check. Returns the process; check=False so a
        failing check is a result to inspect, not an exception."""
        return self.restic("check", "--read-data", check=False)

    def files_in(self, folder):
        """All files under one repo folder (data/ has two-letter subfolders)."""
        return sorted(p for p in (self.repo / folder).rglob("*") if p.is_file())

    def data_packs(self):
        return self.files_in("data")


def make_sample_data(folder, seed=1234):
    """Fill a folder with repeatable fake files: random binaries, some text,
    nested folders and one exact duplicate (restic should store it once).

    The same seed always produces byte-identical files, so a failing test can
    be rerun with the same data.
    """
    rng = random.Random(seed)
    folder = Path(folder)
    for i in range(12):
        sub = folder / f"dir{i % 3}"
        sub.mkdir(parents=True, exist_ok=True)
        # Random bytes don't compress, so the repo ends up about this big too.
        size = rng.randint(512 * 1024, 1536 * 1024)
        (sub / f"blob{i}.bin").write_bytes(rng.randbytes(size))
    (folder / "notes.txt").write_text("".join(f"line {n}\n" for n in range(2000)))
    shutil.copy(folder / "dir0" / "blob0.bin", folder / "duplicate.bin")


def _inside_marked_folder(path):
    """True if path sits under a folder that contains the harness marker."""
    for parent in Path(path).resolve().parents:
        if (parent / MARKER_NAME).is_file():
            return True
    return False


def corrupt(path, n_bytes=8, seed=0):
    """Flip n_bytes bytes at seeded, distinct offsets in a file, in place.

    Returns the sorted list of offsets that changed. Each byte is XORed with a
    value from 1 to 255, so it is guaranteed to differ from the original.
    Refuses to run on files outside a folder the harness created.
    """
    path = Path(path)
    if not _inside_marked_folder(path):
        raise PermissionError(f"refusing to corrupt {path}: not inside a test-harness folder")

    size = path.stat().st_size
    if n_bytes > size:
        raise ValueError(f"cannot flip {n_bytes} bytes in a {size}-byte file")

    rng = random.Random(seed)
    offsets = sorted(rng.sample(range(size), n_bytes))
    # restic marks repo files read-only; corruption doesn't ask permission.
    # Real bit rot leaves permissions alone, so put them back afterwards.
    original_mode = path.stat().st_mode
    os.chmod(path, 0o644)
    try:
        with open(path, "r+b") as f:
            for offset in offsets:
                f.seek(offset)
                original = f.read(1)[0]
                f.seek(offset)
                f.write(bytes([original ^ rng.randint(1, 255)]))
    finally:
        os.chmod(path, original_mode)
    return offsets


def run_cli(*args):
    """Run the CLI in-process. Returns (exit code, stdout, stderr)."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main([str(a) for a in args])
    return code, out.getvalue(), err.getvalue()


def repo_fingerprint(root, skip=()):
    """Everything about a folder's files we promise not to change: the listing
    (folders included), and each file's hash, size, permissions and mtime.
    skip: top-level names to leave out (the parity folder's logs/)."""
    print_ = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if rel.split("/")[0] in skip:
            continue
        st = path.stat()
        if path.is_dir():
            print_[rel] = ("dir", st.st_mode, st.st_mtime_ns)
        else:
            print_[rel] = (sha256_of(path), st.st_size, st.st_mode, st.st_mtime_ns)
    return print_


def parity_files(test_repo):
    return sorted(p.relative_to(test_repo.parity).as_posix()
                  for p in (test_repo.parity / "par2").rglob("*.par2"))


def compare_trees(left, right):
    """Differences between two folder trees, as a list of strings (empty
    means identical): paths only on one side, file-vs-folder mismatches,
    and files whose SHA-256 differs."""
    left, right = Path(left), Path(right)
    left_paths = {p.relative_to(left).as_posix(): p for p in left.rglob("*")}
    right_paths = {p.relative_to(right).as_posix(): p for p in right.rglob("*")}
    problems = [f"only in {left}: {rel}" for rel in sorted(left_paths.keys() - right_paths.keys())]
    problems += [f"only in {right}: {rel}" for rel in sorted(right_paths.keys() - left_paths.keys())]
    for rel in sorted(left_paths.keys() & right_paths.keys()):
        a, b = left_paths[rel], right_paths[rel]
        if a.is_dir() != b.is_dir():
            problems.append(f"file vs folder: {rel}")
        elif a.is_file() and sha256_of(a) != sha256_of(b):
            problems.append(f"content differs: {rel}")
    return problems


def events(test_repo, command=None, event=None):
    """The parity folder's event log (logs/events.jsonl) as a list of dicts,
    optionally only one command's or one kind of event."""
    path = test_repo.parity / "logs" / "events.jsonl"
    if not path.exists():
        return []
    found = [json.loads(line) for line in path.read_text().splitlines()]
    return [e for e in found if (command is None or e["command"] == command)
            and (event is None or e["event"] == event)]
