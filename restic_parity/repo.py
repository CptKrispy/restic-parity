"""A read-only view of a restic repository.

Nothing in this module writes to the repo. It lists the files we protect,
hashes them, and checks for locks.
"""

import hashlib
import re
from pathlib import Path

# Folders whose files restic names by the SHA-256 of their contents.
# locks/ is hash-named too, but locks come and go, so we never protect them.
HASHED_FOLDERS = ("data", "index", "snapshots", "keys")

# config is the one repo file not named by its hash; we store its hash instead.
CONFIG = "config"

# A restic file name: exactly 64 lowercase hex characters. Anything else in a
# hashed folder (an editor's swap file, a stray .DS_Store) isn't restic's, so
# we ignore it rather than "protect" it.
HASH_NAME = re.compile(r"^[0-9a-f]{64}$")


def sha256_of(path):
    """Return the SHA-256 of a file as lowercase hex, reading 1 MiB at a time
    so large pack files never have to fit in memory."""
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


class Repo:
    def __init__(self, path):
        # resolve() turns relative paths and symlinks into one canonical path,
        # so "is the parity folder inside the repo?" can't be fooled.
        self.path = Path(path).resolve()

    def looks_like_restic(self):
        return (self.path / CONFIG).is_file() and (self.path / "data").is_dir()

    def protected_files(self):
        """Repo-relative paths (like 'data/ab/ab12...') of every file we protect."""
        found = []
        if (self.path / CONFIG).is_file():
            found.append(CONFIG)
        for folder in HASHED_FOLDERS:
            top = self.path / folder
            if not top.is_dir():
                continue
            for file in top.rglob("*"):
                if file.is_file() and HASH_NAME.match(file.name):
                    # as_posix() keeps '/' separators, so manifest paths look
                    # the same on every operating system.
                    found.append(file.relative_to(self.path).as_posix())
        return sorted(found)

    def full_path(self, relpath):
        return self.path / relpath

    def expected_hash(self, relpath):
        """The hash a file should have, from its name, or None for config
        (whose correct hash only the manifest knows)."""
        if relpath == CONFIG:
            return None
        return Path(relpath).name

    def locks_present(self):
        locks = self.path / "locks"
        return locks.is_dir() and any(p.is_file() for p in locks.rglob("*"))
