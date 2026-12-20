"""The work behind each command. cli.py handles arguments and printing;
this module does the work and raises ParityError when it has to stop."""

import contextlib
import hashlib
import fcntl
import json
import os
import secrets
import shutil
import sqlite3
import subprocess
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path

from restic_parity import par2
from restic_parity.manifest import FORMAT_VERSION, Manifest, now_utc
from restic_parity.repo import HASH_NAME, Repo, sha256_of

# Exit codes (see CLAUDE.md). 64 and 75 come from the BSD sysexits
# convention: 64 = "you used it wrong", 75 = "temporary, try again later".
EXIT_OK = 0
EXIT_REFUSED = 1        # sync: a file was already corrupt before parity existed
EXIT_CORRUPT = 1        # verify: a protected file fails its hash
EXIT_PENDING = 2        # verify: files without parity (run sync)
EXIT_MISSING = 3        # verify: a protected file is gone (can't be repaired)
EXIT_MANIFEST_DAMAGED = 4   # the manifest can't be trusted: nothing else can either
EXIT_NEEDS_REPAIR = 65   # wrap: verify found damage, command not run (EX_DATAERR)
EXIT_USAGE = 64
EXIT_INTERNAL = 70      # EX_SOFTWARE: the tool (or par2) broke; your data isn't the problem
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
        self.manifest_backup = self.root / "manifest.db.bak"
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

    def last_event(self, command, event):
        """The newest event of one kind from logs/events.jsonl, or None."""
        log = self.logs / "events.jsonl"
        if not log.is_file():
            return None
        newest = None
        for line in log.read_text().splitlines():
            record = json.loads(line)
            if record["command"] == command and record["event"] == event:
                newest = record
        return newest

    def event(self, command, event, **fields):
        """Append one event to logs/events.jsonl: one JSON object per line,
        so scripts, jq and agents can read the history without parsing prose.
        Read it with:  jq . logs/events.jsonl"""
        record = {"time": now_utc(), "command": command, "event": event, **fields}
        with open(self.logs / "events.jsonl", "a") as f:
            f.write(json.dumps(record) + "\n")


def hash_is_right(repo, relpath, stored_hash, actual_hash):
    """Every file must match the hash recorded at sync. Hash-named files must
    also match their own name (config has no name to check); requiring both
    catches a damaged manifest too."""
    name_hash = repo.expected_hash(relpath)
    return actual_hash == stored_hash and (name_hash is None or actual_hash == name_hash)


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


LOCK_NAME = "restic-parity.lock"


@contextlib.contextmanager
def parity_lock(parity_path):
    """Hold an exclusive lock on the parity folder for one whole command, so
    two runs (a cron sync and a manual repair, say) can never interleave.

    flock belongs to the open file: when the process ends, however it ends,
    the kernel releases it. A crash can't leave a stale lock behind."""
    parity = ParityDir(parity_path)
    if not parity.manifest_path.is_file():
        raise ParityError(f"{parity.root} is not a restic-parity folder (run init first)")
    with open(parity.root / LOCK_NAME, "a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ParityError("another restic-parity is already running on this parity folder", EXIT_LOCKED)
        yield   # the lock is released when the file closes


def refuse_if_locked(repo):
    """Ground rule 4: a lock means restic is (or was) busy; files may be
    mid-write or about to be pruned. Come back later."""
    if repo.locks_present():
        raise ParityError("the repo has locks (restic is running, or a stale lock: see 'restic unlock')",
                          EXIT_LOCKED)


def manifest_damaged(parity, detail):
    hint = (f" A copy from the last good sync is {parity.manifest_backup}."
            if parity.manifest_backup.is_file() else " There is no backup copy yet.")
    return ParityError(f"the manifest {parity.manifest_path} is damaged ({detail}).{hint}",
                       EXIT_MANIFEST_DAMAGED)


def _upgrade_from_format_1(parity, manifest):
    """Format 2 records each par2 file's hash. A format 1 manifest has none,
    so hash the par2 files as they are now: the best available record for
    files that were never recorded."""
    manifest.create_schema()   # adds the parity_files table
    rows = manifest.files()
    for row in rows:
        relpath = row["path"]
        recorded = [(f.relative_to(parity.par2_root).as_posix(), sha256_of(f), f.stat().st_size)
                    for f in par2.set_files(parity.set_folder(relpath), Path(relpath).name)]
        manifest.add_parity_files(relpath, recorded)
    manifest.set_setting("format_version", FORMAT_VERSION)
    parity.event("upgrade", "manifest_upgraded", from_version=1, to_version=FORMAT_VERSION, files=len(rows))


def open_parity(parity_path, upgrade=True):
    """Open an existing parity folder and the repo it belongs to.
    upgrade: allow a one-time format upgrade (writes the manifest, so only
    commands holding the parity lock pass True)."""
    parity = ParityDir(parity_path)
    if not parity.manifest_path.is_file():
        raise ParityError(f"{parity.root} is not a restic-parity folder (run init first)")
    manifest = Manifest(parity.manifest_path)
    try:
        repo_path = manifest.get_setting("repo_path")
        version = int(manifest.get_setting("format_version", "1"))
    except sqlite3.DatabaseError as error:
        manifest.close()
        raise manifest_damaged(parity, error)
    if version > FORMAT_VERSION:
        manifest.close()
        raise ParityError(f"this parity folder was made by a newer restic-parity (format {version}); "
                          "upgrade restic-parity")
    if version == 1 and upgrade:
        _upgrade_from_format_1(parity, manifest)
    repo = Repo(repo_path)
    if not repo.looks_like_restic():
        manifest.close()
        raise ParityError(f"the repo recorded at init ({repo.path}) is missing or isn't a restic repo")
    return parity, manifest, repo


# _protect's answer when the file disappeared while we worked on it.
VANISHED = "vanished while being protected (pruned mid-sync?)"


@dataclass
class SyncResult:
    added: list = field(default_factory=list)
    vanished: list = field(default_factory=list)   # listed, then gone before parity was made
    removed: list = field(default_factory=list)
    refused: list = field(default_factory=list)   # (path, reason)
    rebuilt: list = field(default_factory=list)
    orphans_cleaned: int = 0
    config_accepted: dict = None   # --accept-config: old/new hash and where the old parity went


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


def _remove_empty_folders(root):
    """Delete empty folders below root, deepest first, so par2/data/ab/
    doesn't linger after prune removes the last set in it. root stays."""
    folders = sorted((p for p in root.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True)
    for folder in folders:
        if not any(folder.iterdir()):
            folder.rmdir()


def _protect(parity, repo, manifest, relpath, redundancy):
    """Make and install the par2 set for one repo file. Returns a refusal
    reason, or None on success."""
    source = repo.full_path(relpath)
    try:
        size = source.stat().st_size
        actual = sha256_of(source)
    except FileNotFoundError:
        return VANISHED
    expected = repo.expected_hash(relpath)
    # Parity built from rotten data would faithfully "repair" back to rot.
    if expected is not None and actual != expected:
        return "already corrupt: its SHA-256 doesn't match its name"

    # Build in tmp/ first, so a half-made set never sits in par2/.
    name = Path(relpath).name
    work = parity.tmp / name
    work.mkdir()
    try:
        par2.create(repo.path, source, work / f"{name}.par2", redundancy)
    except par2.Par2Error:
        shutil.rmtree(work)
        if not source.exists():
            return VANISHED
        raise

    # Then move it into place, and only then record it in the manifest.
    target = parity.set_folder(relpath)
    target.mkdir(parents=True, exist_ok=True)
    recorded = []
    for file in par2.set_files(work, name):
        placed = target / file.name
        file.rename(placed)
        recorded.append((placed.relative_to(parity.par2_root).as_posix(), sha256_of(placed),
                         placed.stat().st_size))
    work.rmdir()
    manifest.add_file(relpath, size, actual, recorded)
    return None


def _set_damage(parity, manifest, relpath):
    """verify --deep's check on our own files: does every par2 file recorded
    for relpath still exist and match its recorded hash? Returns what's
    wrong, or None."""
    for row in manifest.parity_files_for(relpath):
        path = parity.par2_root / row["name"]
        if not path.is_file():
            return f"{row['name']} is missing"
        if sha256_of(path) != row["sha256"]:
            return f"{row['name']} is damaged"
    return None


def _accept_config(parity, repo, manifest, redundancy):
    """After a deliberate config change (restic migrate): record the new hash
    and build fresh parity. The tool can't confirm the change was meant
    without the repo password, so first keep a way back: the old par2 set and
    a copy of the current config go to quarantine/<run-id>/. If this was
    really rot, par2 can still rebuild the original from those two."""
    stored = {row["path"]: row["sha256"] for row in manifest.files()}
    if "config" not in stored:
        raise ParityError("config has no parity yet: run a plain sync first")
    current = repo.full_path("config")
    new_hash = sha256_of(current)
    if new_hash == stored["config"]:
        raise ParityError("config hasn't changed since it was protected: nothing to accept")

    run_id = _new_run_id(parity)
    keep = parity.quarantine / run_id
    (keep / "par2").mkdir(parents=True)
    for file in par2.set_files(parity.set_folder("config"), "config"):
        file.rename(keep / "par2" / file.name)
    shutil.copy2(current, keep / "config")

    manifest.remove_file("config")
    _protect(parity, repo, manifest, "config", redundancy)
    accepted = {"old_sha256": stored["config"], "new_sha256": new_hash, "run_id": run_id,
                "kept": f"quarantine/{run_id}/"}
    parity.event("sync", "config_accepted", **accepted)
    return accepted


def sync(parity_path, deep=False, accept_config=False):
    """deep: also re-hash every par2 file and rebuild sets that fail.
    accept_config: record a deliberately changed config (see _accept_config)."""
    par2.require_par2()
    parity, manifest, repo = open_parity(parity_path)
    try:
        refuse_if_locked(repo)
        # Check before writing anything: sync ends by refreshing
        # manifest.db.bak, and a damaged manifest must never overwrite the
        # last good copy.
        problem = manifest.integrity_problem()
        if problem:
            raise manifest_damaged(parity, problem)

        result = SyncResult()
        redundancy = int(manifest.get_setting("redundancy"))
        if accept_config:
            result.config_accepted = _accept_config(parity, repo, manifest, redundancy)
        known = manifest.paths()
        result.orphans_cleaned = _clean_leftovers(parity, known)

        current = set(repo.protected_files())

        # A manifest row whose par2 set has gone (deleted by hand, lost disk
        # sector in the parity folder), or with --deep, whose par2 files fail
        # their recorded hashes. Rebuild it, but only from a file that still
        # matches the hash we recorded: never from rot.
        stored = {row["path"]: row["sha256"] for row in manifest.files()}
        for relpath in sorted(known & current):
            existing = par2.set_files(parity.set_folder(relpath), Path(relpath).name)
            if existing and not (deep and _set_damage(parity, manifest, relpath)):
                continue
            try:
                current_hash = sha256_of(repo.full_path(relpath))
            except FileNotFoundError:
                continue   # gone: the removal step below handles it
            if current_hash != stored[relpath]:
                result.refused.append((relpath, "parity is gone or damaged and the file no longer matches its hash"))
                continue
            for file in existing:   # the damaged set goes; a fresh one replaces it
                file.unlink()
            manifest.remove_file(relpath)
            if _protect(parity, repo, manifest, relpath, redundancy) == VANISHED:
                result.vanished.append(relpath)
            else:
                result.rebuilt.append(relpath)

        for relpath in sorted(current - known):
            reason = _protect(parity, repo, manifest, relpath, redundancy)
            if reason == VANISHED:
                result.vanished.append(relpath)
                parity.event("sync", "vanished", path=relpath)
            elif reason:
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
            parity.event("sync", "removed", path=relpath, reason="no longer in the repo")

        _remove_empty_folders(parity.par2_root)
        manifest.set_setting("last_sync", now_utc())
        manifest.backup_to(parity.manifest_backup)
        for relpath, reason in result.refused:
            parity.event("sync", "refused", path=relpath, reason=reason)
        parity.event("sync", "done", added=len(result.added), removed=len(result.removed),
                     rebuilt=len(result.rebuilt), refused=len(result.refused),
                     vanished=len(result.vanished), orphans_cleaned=result.orphans_cleaned)
        return result
    finally:
        manifest.close()


@dataclass
class VerifyResult:
    checked: int = 0
    missing: list = field(default_factory=list)       # protected, gone from the repo
    corrupt: list = field(default_factory=list)       # (path, par2 verdict)
    unprotected: list = field(default_factory=list)   # in the manifest, par2 set gone
    pending: list = field(default_factory=list)       # in the repo, never synced
    parity_damaged: list = field(default_factory=list)   # --deep: (path, what's wrong with its par2 files)
    subset: tuple = None                              # (n, m) if only one slice was hashed

    def problems(self):
        """Every problem as {path, problem, detail}: the form --json and the
        event log share."""
        found = [{"path": p, "problem": "missing", "detail": "gone from the repo"} for p in self.missing]
        found += [{"path": p, "problem": "corrupt", "detail": verdict} for p, verdict in self.corrupt]
        found += [{"path": p, "problem": "unprotected", "detail": "par2 set is gone"} for p in self.unprotected]
        found += [{"path": p, "problem": "pending", "detail": "no parity yet"} for p in self.pending]
        found += [{"path": p, "problem": "parity_damaged", "detail": d} for p, d in self.parity_damaged]
        return found

    def exit_code(self):
        """The worst problem wins: gone for good, then damaged, then
        housekeeping. Every problem is still listed in the output."""
        if self.missing:
            return EXIT_MISSING
        if self.corrupt:
            return EXIT_CORRUPT
        if self.unprotected or self.pending or self.parity_damaged:
            return EXIT_PENDING   # the data is fine; its parity needs a sync
        return EXIT_OK


def parse_subset(text, today=None):
    """'N/M' -> (N, M); 'auto/M' picks N from the date, so a nightly cron
    line can stay the same every night and still cover the repo every M days."""
    try:
        first, second = text.split("/")
        m = int(second)
        n = (today or date.today()).timetuple().tm_yday % m + 1 if first == "auto" else int(first)
    except ValueError:
        raise ValueError(f"--subset wants N/M or auto/M, like 3/7 (got {text!r})")
    if not 1 <= n <= m:
        raise ValueError(f"--subset {text}: N must be between 1 and M")
    return n, m


def in_slice(relpath, n, m):
    """Is this file in slice n of m? Decided by its name alone (a content hash,
    for every file but config), so a file stays in the same slice for life,
    and slices come out evenly sized because SHA-256 output is uniform."""
    name = Path(relpath).name
    key = name if HASH_NAME.match(name) else hashlib.sha256(relpath.encode()).hexdigest()
    return int(key, 16) % m == n - 1


def scan(parity, manifest, repo, deep=False, subset=None):
    """Hash every protected file and sort out what's wrong. Read-only.
    Shared by verify and repair, so they can't disagree about 'corrupt'.
    deep: also check each par2 file against its recorded hash.
    subset: (n, m) to hash only slice n of m. The cheap checks (missing,
    pending, unprotected) always cover every file."""
    result = VerifyResult(subset=subset)
    rows = manifest.files()
    current = set(repo.protected_files())

    for row in rows:
        relpath = row["path"]
        source = repo.full_path(relpath)
        # Cheap checks first, for every file: is it there, does it have parity?
        if not source.is_file():
            result.missing.append(relpath)
            continue
        name = Path(relpath).name
        set_files = par2.set_files(parity.set_folder(relpath), name)
        if not set_files:
            result.unprotected.append(relpath)

        # Then the expensive part (reading every byte), only for tonight's slice.
        if subset and not in_slice(relpath, *subset):
            continue
        try:
            actual = sha256_of(source)
        except FileNotFoundError:
            result.missing.append(relpath)   # deleted between listing and hashing
            continue
        result.checked += 1
        if set_files and deep:
            damage = _set_damage(parity, manifest, relpath)
            if damage:
                result.parity_damaged.append((relpath, damage))

        if hash_is_right(repo, relpath, row["sha256"], actual):
            continue
        if actual == repo.expected_hash(relpath):
            # The file matches its own name; only the manifest disagrees.
            raise manifest_damaged(parity, f"its stored hash for {relpath} is wrong; the file itself is fine")

        # Damaged: ask par2 if the set can fix it (only reads, never writes).
        if set_files:
            verdict = par2.verify(repo.path, parity.set_folder(relpath) / f"{name}.par2", source)
        else:
            verdict = par2.VERIFY_UNREPAIRABLE
        result.corrupt.append((relpath, verdict))

    result.pending = sorted(current - {row["path"] for row in rows})
    return result


def verify(parity_path, deep=False, subset=None):
    """Hash every protected file and compare. Writes nothing except one
    event to logs/events.jsonl."""
    par2.require_par2()
    parity, manifest, repo = open_parity(parity_path)
    try:
        refuse_if_locked(repo)
        problem = manifest.integrity_problem()
        if problem:
            raise manifest_damaged(parity, problem)
        result = scan(parity, manifest, repo, deep=deep, subset=subset)

        parity.event("verify", "done", deep=deep, subset=f"{subset[0]}/{subset[1]}" if subset else None,
                     checked=result.checked, exit_code=result.exit_code(),
                     problems=result.problems())
        return result
    finally:
        manifest.close()


@dataclass
class RepairResult:
    applied: bool
    run_id: str
    repaired: list = field(default_factory=list)       # fixed in the repo (--apply)
    would_repair: list = field(default_factory=list)   # dry run: fix built and verified
    failed: list = field(default_factory=list)         # (path, reason): still damaged
    missing: list = field(default_factory=list)        # gone: nothing to repair

    def exit_code(self):
        """Like verify: describes the repo *after* the run."""
        if self.missing:
            return EXIT_MISSING
        if self.failed or self.would_repair:
            return EXIT_CORRUPT
        return EXIT_OK


def _new_run_id(parity):
    """Names this run's staging and quarantine folders, and ties its log
    events together: a UTC timestamp plus 4 random hex characters, so two
    runs in the same second still differ. Quarantine is never reused."""
    while True:
        run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(2)
        if not (parity.staging / run_id).exists() and not (parity.quarantine / run_id).exists():
            return run_id


def _fsync(path):
    """Ask the OS to put a file (or a folder's entry list) on disk now,
    not whenever it gets around to it."""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _build_fix(parity, repo, relpath, stored_hash, stage_root):
    """Repair a copy of the damaged file in staging. Never touches the repo.
    Returns (fixed_path, damaged_hash, None) or (None, None, reason)."""
    staged = stage_root / relpath
    staged.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(repo.full_path(relpath), staged)
    os.chmod(staged, 0o600)   # restic's files are read-only; par2 must rewrite the copy
    damaged_hash = sha256_of(staged)   # the exact bytes we're fixing

    name = Path(relpath).name
    outcome = par2.repair(stage_root, parity.set_folder(relpath) / f"{name}.par2", staged)
    if outcome != par2.VERIFY_OK:
        return None, None, f"par2 could not repair it ({outcome})"
    # Ground rule 3: the fix must prove itself before it goes anywhere.
    if not hash_is_right(repo, relpath, stored_hash, sha256_of(staged)):
        return None, None, "the repaired copy failed its SHA-256 check"
    return staged, damaged_hash, None


def _swap_in(parity, repo, relpath, stored_hash, fixed, damaged_hash, run_id):
    """Quarantine the damaged original and put the verified fix in its place.
    The rule 2 exception: the only writes this tool makes inside a repo.
    Returns None on success or a reason the file was left alone."""
    refuse_if_locked(repo)   # restic may have started since the run began

    original = repo.full_path(relpath)
    if sha256_of(original) != damaged_hash:
        return "it changed after it was staged, so it was left alone"

    # Keep the damaged original, and prove the copy is exact.
    quarantined = parity.quarantine / run_id / relpath
    quarantined.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(original, quarantined)
    if sha256_of(quarantined) != damaged_hash:
        return "the quarantine copy didn't match the original, so it was left alone"

    # Write next to the original, then rename over it. A rename within one
    # folder is atomic: restic sees the old file or the new one, never half.
    temp = original.with_name(f".{original.name}.restic-parity-tmp")
    try:
        shutil.copyfile(fixed, temp)
        shutil.copymode(original, temp)
        if os.geteuid() == 0:
            # Running as root (a root-owned repo): keep the original owner.
            # Not covered by the tests, which run as a normal user.
            st = original.stat()
            os.chown(temp, st.st_uid, st.st_gid)
        _fsync(temp)
        os.replace(temp, original)
        _fsync(original.parent)
    finally:
        if temp.exists():
            temp.unlink()

    if not hash_is_right(repo, relpath, stored_hash, sha256_of(original)):
        return "SWAPPED FILE FAILED ITS CHECK: the damaged original is in quarantine"
    return None


def repair(parity_path, apply=False):
    par2.require_par2()
    parity, manifest, repo = open_parity(parity_path)
    try:
        refuse_if_locked(repo)
        found = scan(parity, manifest, repo)
        stored = {row["path"]: row["sha256"] for row in manifest.files()}
        result = RepairResult(applied=apply, run_id=_new_run_id(parity), missing=found.missing)
        stage_root = parity.staging / result.run_id
        mode = "apply" if apply else "dry run"

        for relpath, verdict in found.corrupt:
            if verdict != par2.VERIFY_REPAIRABLE:
                result.failed.append((relpath, f"damage is {verdict}"))
                continue
            fixed, damaged_hash, reason = _build_fix(parity, repo, relpath, stored[relpath], stage_root)
            if reason:
                result.failed.append((relpath, reason))
            elif not apply:
                result.would_repair.append(relpath)
            else:
                try:
                    reason = _swap_in(parity, repo, relpath, stored[relpath], fixed, damaged_hash, result.run_id)
                except ParityError:
                    parity.event("repair", "stopped", run_id=result.run_id, path=relpath, reason="repo locked")
                    raise
                if reason:
                    result.failed.append((relpath, reason))
                else:
                    result.repaired.append(relpath)
                    parity.event("repair", "repaired", run_id=result.run_id, path=relpath,
                                 quarantined=f"quarantine/{result.run_id}/{relpath}")

        for relpath, reason in result.failed:
            parity.event("repair", "failed", run_id=result.run_id, mode=mode, path=relpath, reason=reason)
        parity.event("repair", "done", run_id=result.run_id, mode=mode, repaired=len(result.repaired),
                     would_repair=len(result.would_repair), failed=len(result.failed),
                     missing=len(result.missing), exit_code=result.exit_code())

        # A dry run never keeps its staged copies. An applied run keeps them
        # only when something failed, for a human to look at.
        if stage_root.exists() and (not apply or not result.failed):
            shutil.rmtree(stage_root)
        return result
    finally:
        manifest.close()


def _command_repo(command, env):
    """Which repo a restic command line targets: its -r/--repo option, or
    else RESTIC_REPOSITORY. None if it can't be told (for example
    --repository-file), in which case wrap refuses rather than guess."""
    for i, arg in enumerate(command):
        if arg in ("-r", "--repo"):
            return command[i + 1] if i + 1 < len(command) else None
        if arg.startswith("--repo="):
            return arg.split("=", 1)[1]
    return env.get("RESTIC_REPOSITORY")


@dataclass
class WrapResult:
    verified: VerifyResult = None   # None with --skip-verify
    command_code: int = 0
    synced: SyncResult = None
    sync_error: ParityError = None

    def exit_code(self):
        """The wrapped command's own failure first (it's what you asked
        for), then sync's."""
        if self.command_code != 0:
            return self.command_code
        if self.sync_error is not None:
            return self.sync_error.exit_code
        return EXIT_REFUSED if self.synced.refused else EXIT_OK


def _missing_files(parity_path):
    """Protected files that are no longer in the repo. Only checks that each
    file exists (no reading), so it takes seconds even on a big repo."""
    parity, manifest, repo = open_parity(parity_path)
    try:
        return [relpath for relpath in manifest.paths() if not repo.full_path(relpath).is_file()]
    finally:
        manifest.close()


def wrap(parity_path, command, skip_verify=False, after_verify=None, command_stdout=None):
    """verify, then run a restic command, then sync: the safe order, every
    time. restic reads its own password from the environment; this tool
    never sees it.

    after_verify: optional function called with verify's result as soon as
    it exists, before restic runs, so the caller can show it in order (and
    show it at all when wrap refuses).
    command_stdout: where restic's output goes (None = our stdout). --json
    passes stderr, so stdout carries nothing but the JSON."""
    parity, manifest, repo = open_parity(parity_path)
    manifest.close()   # verify and sync open their own

    if command and command[0] == "--":
        command = command[1:]
    if not command or Path(command[0]).name != "restic":
        raise ParityError("wrap runs restic commands only: restic-parity wrap --parity P -- restic -r REPO ...")
    target = _command_repo(command, os.environ)
    if target is None:
        raise ParityError("can't tell which repo the command uses: pass -r/--repo or set RESTIC_REPOSITORY")
    if Path(target).resolve() != repo.path:
        raise ParityError(f"the command targets {target}, but this parity folder protects {repo.path}")

    result = WrapResult()
    if skip_verify:
        # Skipping verify skips the slow part (reading every file), not the
        # safety order: if a protected file has gone missing, the sync after
        # the command would forget it, and the next verify would look clean.
        parity.event("wrap", "verify_skipped", restic_command=command)
        missing = _missing_files(parity_path)
        if missing:
            parity.event("wrap", "refused", restic_command=command, missing=missing)
            raise ParityError(f"{len(missing)} protected file(s) missing from the repo, e.g. {missing[0]}: "
                              "run 'restic-parity verify' and see docs/RUNBOOK.md (exit 3)",
                              EXIT_NEEDS_REPAIR)
    else:
        result.verified = verify(parity_path)   # refuses a locked repo (75)
        if after_verify is not None:
            after_verify(result.verified)
        if result.verified.exit_code() in (EXIT_CORRUPT, EXIT_MISSING):
            parity.event("wrap", "refused", restic_command=command, verify_exit_code=result.verified.exit_code())
            # Pruning a damaged repo can turn bad packs into lost data.
            raise ParityError("verify found damage: run 'restic-parity repair' before this command",
                              EXIT_NEEDS_REPAIR)

    # restic's output goes straight to the terminal or log, as if run by hand.
    result.command_code = subprocess.run(command, stdout=command_stdout).returncode
    parity.event("wrap", "command_done", restic_command=command, exit_code=result.command_code)

    # Sync even if restic failed: a half-done prune can still leave new
    # files, and sync is safe to rerun.
    try:
        result.synced = sync(parity_path)
    except ParityError as error:
        result.sync_error = error
    parity.event("wrap", "done", sync_error=str(result.sync_error) if result.sync_error else None,
                 exit_code=result.exit_code())
    return result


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
    quarantine_runs: int        # repairs whose damaged originals are kept
    quarantine_bytes: int
    staging_leftovers: list     # run folders a failed repair left for inspection

    def percent(self, part, whole):
        # An empty repo is trivially fully covered.
        return 100.0 if whole == 0 else 100.0 * part / whole


def status(parity_path):
    parity, manifest, repo = open_parity(parity_path, upgrade=False)   # status takes no lock
    try:
        rows = {row["path"]: row for row in manifest.files()}
        current = repo.protected_files()
        sizes = {}
        for p in current:
            try:
                sizes[p] = repo.full_path(p).stat().st_size
            except FileNotFoundError:
                pass   # pruned while we looked
        current = [p for p in current if p in sizes]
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
            quarantine_runs=sum(1 for p in parity.quarantine.iterdir() if p.is_dir()),
            quarantine_bytes=sum(f.stat().st_size for f in parity.quarantine.rglob("*") if f.is_file()),
            staging_leftovers=sorted(p.name for p in parity.staging.iterdir()),
        )
    finally:
        manifest.close()
