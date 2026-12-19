"""The work behind each command. cli.py handles arguments and printing;
this module does the work and raises ParityError when it has to stop."""

import shutil
from dataclasses import dataclass, field
from pathlib import Path

from restic_parity import par2
from restic_parity.manifest import Manifest, now_utc
from restic_parity.repo import Repo, sha256_of

FORMAT_VERSION = "1"

# Exit codes (see CLAUDE.md). 64 and 75 come from the BSD sysexits
# convention: 64 = "you used it wrong", 75 = "temporary, try again later".
EXIT_OK = 0
EXIT_REFUSED = 1
EXIT_USAGE = 64
EXIT_TOOL_FAILED = 70   # EX_SOFTWARE: par2 itself failed
EXIT_LOCKED = 75


class ParityError(Exception):
    """A reason to stop, with the exit code the command should end with."""

    def __init__(self, message, exit_code=EXIT_USAGE):
        super().__init__(message)
        self.exit_code = exit_code


class ParityDir:
    """Where everything restic-parity writes lives. Never inside the repo."""

    def __init__(self, root):
        self.root = Path(root).resolve()
        self.manifest_path = self.root / "manifest.db"
        self.par2_root = self.root / "par2"
        self.tmp = self.root / "tmp"
        self.staging = self.root / "staging"
        self.quarantine = self.root / "quarantine"
        self.logs = self.root / "logs"

    def folders(self):
        return [self.par2_root, self.tmp, self.staging, self.quarantine, self.logs]

    def set_folder(self, relpath):
        """The folder holding the par2 set for one repo file, mirroring the
        repo's layout: data/ab/ab12... -> par2/data/ab/."""
        return (self.par2_root / relpath).parent

    def log(self, name, line):
        with open(self.logs / name, "a") as f:
            f.write(f"{now_utc()} {line}\n")


def _is_inside(child, parent):
    return child == parent or parent in child.parents


def init(repo_path, parity_path, redundancy=10):
    repo = Repo(repo_path)
    parity = ParityDir(parity_path)

    if not repo.looks_like_restic():
        raise ParityError(f"{repo.path} doesn't look like a restic repo (no config file or data/ folder)")
    # Ground rule 2, enforced in code: nothing we write may land in the repo.
    if _is_inside(parity.root, repo.path):
        raise ParityError("the parity folder must be outside the repo")
    if parity.root.exists() and any(parity.root.iterdir()):
        raise ParityError(f"{parity.root} is not empty; pick a new or empty folder")
    if not 1 <= redundancy <= 100:
        raise ParityError("redundancy must be between 1 and 100 percent")

    for folder in parity.folders():
        folder.mkdir(parents=True, exist_ok=True)
    manifest = Manifest(parity.manifest_path)
    manifest.create_schema()
    manifest.set_setting("format_version", FORMAT_VERSION)
    manifest.set_setting("repo_path", repo.path)
    manifest.set_setting("redundancy", redundancy)
    manifest.set_setting("created_at", now_utc())
    manifest.close()
    return parity


def open_parity(parity_path):
    """Open an existing parity folder and the repo it belongs to."""
    parity = ParityDir(parity_path)
    if not parity.manifest_path.is_file():
        raise ParityError(f"{parity.root} is not a restic-parity folder (run init first)")
    manifest = Manifest(parity.manifest_path)
    repo = Repo(manifest.get_setting("repo_path"))
    if not repo.looks_like_restic():
        manifest.close()
        raise ParityError(f"the repo recorded at init ({repo.path}) is missing or isn't a restic repo")
    return parity, manifest, repo


@dataclass
class SyncResult:
    added: list = field(default_factory=list)
    removed: list = field(default_factory=list)
    refused: list = field(default_factory=list)   # (path, reason)
    orphans_cleaned: int = 0


def _clean_leftovers(parity, known):
    """Undo a crashed sync: empty tmp/ and delete par2 files whose repo file
    has no manifest row. Parity is written before its row, so an orphan means
    'never finished', never 'protected'."""
    for item in parity.tmp.iterdir():
        if item.is_dir():
            shutil.rmtree(item)
        else:
            item.unlink()
    cleaned = 0
    for file in sorted(parity.par2_root.rglob("*.par2")):
        name = par2.protected_name(file.name)
        relpath = (file.parent.relative_to(parity.par2_root) / name).as_posix()
        if relpath not in known:
            file.unlink()
            cleaned += 1
    return cleaned


def _protect(parity, repo, manifest, relpath, redundancy):
    """Make and install the par2 set for one repo file. Returns a refusal
    reason, or None on success."""
    source = repo.full_path(relpath)
    size = source.stat().st_size
    actual = sha256_of(source)
    expected = repo.expected_hash(relpath)
    # Parity built from rotten data would faithfully "repair" back to rot.
    if expected is not None and actual != expected:
        return "already corrupt: its SHA-256 doesn't match its name"

    # Build in tmp/ first, so a half-made set never sits in par2/.
    name = Path(relpath).name
    work = parity.tmp / name
    work.mkdir()
    par2.create(repo.path, source, work / f"{name}.par2", redundancy)

    # Then move it into place, and only then record it in the manifest.
    target = parity.set_folder(relpath)
    target.mkdir(parents=True, exist_ok=True)
    parity_bytes = 0
    for file in par2.set_files(work, name):
        parity_bytes += file.stat().st_size
        file.rename(target / file.name)
    work.rmdir()
    manifest.add_file(relpath, size, actual, parity_bytes)
    return None


def sync(parity_path):
    par2.require_par2()
    parity, manifest, repo = open_parity(parity_path)
    try:
        # Ground rule 4: a lock means restic is (or was) busy; files may be
        # mid-write or about to be pruned. Come back later.
        if repo.locks_present():
            raise ParityError("the repo has locks (restic is running, or a stale lock: see 'restic unlock')",
                              EXIT_LOCKED)

        result = SyncResult()
        known = manifest.paths()
        result.orphans_cleaned = _clean_leftovers(parity, known)

        redundancy = int(manifest.get_setting("redundancy"))
        current = set(repo.protected_files())

        for relpath in sorted(current - known):
            reason = _protect(parity, repo, manifest, relpath, redundancy)
            if reason:
                result.refused.append((relpath, reason))
            else:
                result.added.append(relpath)

        # Files restic removed (prune, forget). Their parity has nothing left
        # to protect. Each removal is logged, because sync alone can't tell a
        # prune from a file that vanished by accident.
        for relpath in sorted(known - current):
            for file in par2.set_files(parity.set_folder(relpath), Path(relpath).name):
                file.unlink()
            manifest.remove_file(relpath)
            result.removed.append(relpath)
            parity.log("sync.log", f"removed parity for {relpath} (file no longer in repo)")

        manifest.set_setting("last_sync", now_utc())
        parity.log("sync.log", f"sync: added {len(result.added)}, removed {len(result.removed)}, "
                               f"refused {len(result.refused)}, orphans cleaned {result.orphans_cleaned}")
        for relpath, reason in result.refused:
            parity.log("sync.log", f"refused {relpath}: {reason}")
        return result
    finally:
        manifest.close()


@dataclass
class Status:
    repo_path: str
    redundancy: int
    total_files: int
    covered_files: int
    total_bytes: int
    covered_bytes: int
    parity_bytes: int
    pending: list       # in the repo, no parity yet
    missing: list       # in the manifest, gone from the repo
    last_sync: str

    def percent(self, part, whole):
        # An empty repo is trivially fully covered.
        return 100.0 if whole == 0 else 100.0 * part / whole


def status(parity_path):
    parity, manifest, repo = open_parity(parity_path)
    try:
        rows = {row["path"]: row for row in manifest.files()}
        current = repo.protected_files()
        sizes = {p: repo.full_path(p).stat().st_size for p in current}
        covered = [p for p in current if p in rows]
        return Status(
            repo_path=str(repo.path),
            redundancy=int(manifest.get_setting("redundancy")),
            total_files=len(current),
            covered_files=len(covered),
            total_bytes=sum(sizes.values()),
            covered_bytes=sum(sizes[p] for p in covered),
            parity_bytes=sum(row["parity_bytes"] for row in rows.values()),
            pending=[p for p in current if p not in rows],
            missing=sorted(set(rows) - set(current)),
            last_sync=manifest.get_setting("last_sync", "never"),
        )
    finally:
        manifest.close()
