"""A thin wrapper around the par2 command-line program (par2cmdline).

par2 writes one small index file (NAME.par2) plus recovery volumes
(NAME.vol000+200.par2 and so on) for each set. We keep one set per repo file.
"""

import os
import re
import shutil
import subprocess
from pathlib import Path

# Matches "NAME.par2" and "NAME.vol000+200.par2", capturing NAME.
PAR2_FILE = re.compile(r"^(?P<name>.+?)(\.vol\d+\+\d+)?\.par2$")


class Par2Error(Exception):
    pass


THREADS_ENV = "RESTIC_PARITY_PAR2_THREADS"


def thread_args():
    """par2 uses every CPU by default: fastest when the machine is idle, but
    it burns over twice the total CPU time doing it. Setting
    RESTIC_PARITY_PAR2_THREADS=N passes -tN, for a shared server, or a test
    runner already running several files at once. Unset: par2's default."""
    value = os.environ.get(THREADS_ENV, "").strip()
    if not value:
        return []
    if not value.isdigit() or int(value) < 1:
        raise ValueError(f"{THREADS_ENV} must be a whole number of 1 or more, not {value!r}")
    return [f"-t{int(value)}"]


def require_par2():
    if shutil.which("par2") is None:
        raise Par2Error("par2 not found: install par2cmdline (on Arch: sudo pacman -S par2cmdline)")


def create(base_dir, source, par2_file, redundancy):
    """Make a par2 set for one file.

    base_dir: the folder par2 records paths relative to (the repo root), so
              the set remembers 'data/ab/ab12...' and can later repair a copy
              of that file under any other base folder (staging).
    source:   the file to protect, inside base_dir.
    par2_file: where to write NAME.par2; the volumes land next to it.
    """
    command = [
        "par2", "create",
        "-q", "-q",            # quiet: only errors
        *thread_args(),        # -tN if RESTIC_PARITY_PAR2_THREADS is set
        f"-r{redundancy}",     # recovery data as a percentage of the file
        "-n1",                 # one recovery volume file, not a dozen
        "-B", str(base_dir),
        str(par2_file), str(source),
    ]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0:
        raise Par2Error(f"par2 create failed for {source}: {result.stderr.strip() or result.returncode}")


# What par2 verify's exit code means (par2cmdline 2.0.0, checked by hand).
VERIFY_OK = "ok"
VERIFY_REPAIRABLE = "repairable"
VERIFY_UNREPAIRABLE = "beyond parity"


def verify(base_dir, par2_file, target):
    """Ask par2 whether target can be rebuilt from its set. Read-only:
    par2 verify never writes, which the phase 3 tests check."""
    command = ["par2", "verify", "-q", "-q", *thread_args(), "-B", str(base_dir), str(par2_file), str(target)]
    result = subprocess.run(command, capture_output=True, text=True)
    outcomes = {0: VERIFY_OK, 1: VERIFY_REPAIRABLE, 2: VERIFY_UNREPAIRABLE}
    if result.returncode not in outcomes:
        raise Par2Error(f"par2 verify failed for {target}: {result.stderr.strip() or result.returncode}")
    return outcomes[result.returncode]


def repair(base_dir, par2_file, target):
    """Rebuild target in place from its set. Only ever called on a copy in
    staging: par2 renames the damaged file to NAME.1 and writes the fix as
    NAME. Returns the same verdicts as verify (ok means it was repaired)."""
    command = ["par2", "repair", "-q", "-q", *thread_args(), "-B", str(base_dir), str(par2_file), str(target)]
    result = subprocess.run(command, capture_output=True, text=True)
    outcomes = {0: VERIFY_OK, 1: VERIFY_REPAIRABLE, 2: VERIFY_UNREPAIRABLE}
    if result.returncode not in outcomes:
        raise Par2Error(f"par2 repair failed for {target}: {result.stderr.strip() or result.returncode}")
    return outcomes[result.returncode]


def set_files(folder, name):
    """Every par2 file belonging to the set NAME inside folder."""
    folder = Path(folder)
    if not folder.is_dir():
        return []
    return sorted(
        p for p in folder.iterdir()
        if p.is_file() and (m := PAR2_FILE.match(p.name)) and m["name"] == name
    )


def protected_name(par2_filename):
    """'ab12.vol000+200.par2' -> 'ab12'; None if it isn't a par2 file."""
    match = PAR2_FILE.match(par2_filename)
    return match["name"] if match else None
