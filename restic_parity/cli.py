"""Command-line interface: parse arguments, call commands.py, print results,
and turn outcomes into exit codes that cron and scripts can act on."""

import argparse
import sys
import traceback
from pathlib import Path

from restic_parity import __version__, commands
from restic_parity.par2 import Par2Error


def human_bytes(n):
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024 or unit == "GiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def build_parser():
    parser = argparse.ArgumentParser(
        prog="restic-parity",
        description="Add par2 recovery data to a restic repository.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init", help="set up a parity folder for a repo")
    p.add_argument("--repo", required=True, help="path to the restic repository")
    p.add_argument("--parity", required=True, help="new or empty folder for parity data (outside the repo)")
    p.add_argument("--redundancy", type=int, default=10, help="recovery data, percent of each file (default 10)")

    p = sub.add_parser("sync", help="add parity for new repo files, drop it for removed ones")
    p.add_argument("--parity", required=True)

    p = sub.add_parser("verify", help="hash-check every protected file (exit codes for cron)")
    p.add_argument("--parity", required=True)

    p = sub.add_parser("repair", help="rebuild damaged files from parity (dry run unless --apply)")
    p.add_argument("--parity", required=True)
    p.add_argument("--apply", action="store_true",
                   help="swap verified fixes into the repo (damaged originals go to quarantine)")

    p = sub.add_parser("wrap", help="verify, run a restic command, then sync (the safe order)",
                       description="Example: restic-parity wrap --parity P -- restic -r REPO forget --prune")
    p.add_argument("--parity", required=True)
    p.add_argument("--skip-verify", action="store_true",
                   help="don't verify first (faster for nightly backups; never use it for prune)")
    # Not "command": that name already holds which subcommand was chosen.
    p.add_argument("restic_command", nargs=argparse.REMAINDER, metavar="-- COMMAND",
                   help="the restic command line, after --")

    p = sub.add_parser("status", help="show coverage and parity size")
    p.add_argument("--parity", required=True)
    return parser


def run_init(args):
    parity = commands.init(args.repo, args.parity, args.redundancy)
    print(f"Initialized {parity.root} ({args.redundancy}% redundancy). Next: restic-parity sync --parity {parity.root}")
    return commands.EXIT_OK


def run_sync(args):
    result = commands.sync(args.parity)
    print_sync(result)
    return commands.EXIT_REFUSED if result.refused else commands.EXIT_OK


def print_sync(result):
    print(f"Added parity for {len(result.added)} file(s), removed {len(result.removed)}.")
    if result.vanished:
        print(f"Skipped {len(result.vanished)} file(s) that disappeared mid-sync (pruned?).")
    if result.rebuilt:
        print(f"Rebuilt missing parity for {len(result.rebuilt)} file(s).")
    if result.orphans_cleaned:
        print(f"Cleaned up {result.orphans_cleaned} leftover file(s) from an interrupted sync.")
    for relpath, reason in result.refused:
        print(f"REFUSED {relpath}: {reason}", file=sys.stderr)
    if result.refused:
        print("Run 'restic check --read-data' on the repo: refused files were damaged before parity existed.",
              file=sys.stderr)


def run_verify(args):
    result = commands.verify(args.parity)
    print_verify(result, args.parity)
    return result.exit_code()


def print_verify(result, parity_path):
    # Problems go to stderr, so cron mail or a log shows them even when
    # stdout is discarded.
    for relpath in result.missing:
        print(f"MISSING     {relpath} (cannot be repaired: parity fixes damaged files, not absent ones)",
              file=sys.stderr)
    for relpath, verdict in result.corrupt:
        print(f"CORRUPT     {relpath} ({verdict})", file=sys.stderr)
    for relpath in result.unprotected:
        print(f"UNPROTECTED {relpath} (par2 set is gone: run sync)", file=sys.stderr)
    for relpath in result.pending:
        print(f"PENDING     {relpath} (no parity yet: run sync)", file=sys.stderr)

    print(f"Checked {result.checked} file(s): {len(result.corrupt)} corrupt, {len(result.missing)} missing, "
          f"{len(result.unprotected) + len(result.pending)} without parity.")
    if result.corrupt:
        print(f"Next: restic-parity repair --parity {parity_path}   (a dry run; add --apply to fix)",
              file=sys.stderr)


def run_repair(args):
    result = commands.repair(args.parity, apply=args.apply)
    for relpath in result.repaired:
        print(f"REPAIRED      {relpath}")
    for relpath in result.would_repair:
        print(f"WOULD REPAIR  {relpath} (fix built in staging and verified)")
    for relpath, reason in result.failed:
        print(f"CANNOT REPAIR {relpath}: {reason}", file=sys.stderr)
    for relpath in result.missing:
        print(f"MISSING       {relpath} (parity can't rebuild a file that's gone)", file=sys.stderr)

    if not (result.repaired or result.would_repair or result.failed or result.missing):
        print("Nothing to repair: every protected file checks out.")
    elif result.applied and result.repaired:
        print(f"Damaged originals kept in quarantine/{result.run_id}/. "
              "Next: restic check --read-data on the repo.")
    elif result.would_repair:
        print("Dry run: the repo was not changed. Run again with --apply to swap the fixes in.")
    return result.exit_code()


def run_wrap(args):
    def show_verify(verified):
        print_verify(verified, args.parity)
        print("restic-parity: step 2/3 restic")
        sys.stdout.flush()   # before restic writes to the same terminal

    print("restic-parity: step 1/3 verify" + (" (skipped)" if args.skip_verify else ""))
    if args.skip_verify:
        print("restic-parity: step 2/3 restic")
    sys.stdout.flush()
    result = commands.wrap(args.parity, args.restic_command, skip_verify=args.skip_verify, after_verify=show_verify)
    print(f"restic-parity: restic exited {result.command_code}")
    print("restic-parity: step 3/3 sync")
    if result.sync_error is not None:
        print(f"restic-parity: sync failed: {result.sync_error}", file=sys.stderr)
    else:
        print_sync(result.synced)
    return result.exit_code()


def run_status(args):
    s = commands.status(args.parity)
    print(f"Repo:        {s.repo_path}")
    print(f"Coverage:    {s.covered_files}/{s.total_files} files ({s.percent(s.covered_files, s.total_files):.1f}%), "
          f"{human_bytes(s.covered_bytes)}/{human_bytes(s.total_bytes)} "
          f"({s.percent(s.covered_bytes, s.total_bytes):.1f}%)")
    # With nothing covered there's no ratio to show (0 of 0 isn't "100%").
    ratio = f"{s.percent(s.parity_bytes, s.covered_bytes):.1f}% of covered data" if s.covered_bytes else "nothing covered yet"
    print(f"Parity size: {human_bytes(s.parity_bytes)} ({ratio}; {s.redundancy}% requested)")
    print(f"Last sync:   {s.last_sync}")
    if s.pending:
        print(f"Pending:     {len(s.pending)} file(s) without parity (run sync)")
    if s.missing:
        print(f"Missing:     {len(s.missing)} protected file(s) no longer in the repo (pruned, or lost)")
    return commands.EXIT_OK


# Commands that take the parity folder's lock. status only reads and init
# has no folder yet. wrap holds it for its whole verify -> restic -> sync.
LOCKED_COMMANDS = {"sync", "verify", "repair", "wrap"}


def record_crash(args):
    """Write the full traceback to the parity folder's errors.log, if there
    is one. Returns where it went, for the one-line message."""
    folder = getattr(args, "parity", None)
    if folder is None or not (Path(folder) / "logs").is_dir():
        return None
    log = Path(folder) / "logs" / "errors.log"
    with open(log, "a") as f:
        f.write(f"--- {commands.now_utc()} restic-parity {args.command}\n")
        f.write(traceback.format_exc())
    return log


def main(argv=None):
    args = build_parser().parse_args(argv)
    handlers = {"init": run_init, "sync": run_sync, "verify": run_verify, "repair": run_repair,
                "wrap": run_wrap, "status": run_status}
    try:
        if args.command in LOCKED_COMMANDS:
            with commands.parity_lock(args.parity):
                return handlers[args.command](args)
        return handlers[args.command](args)
    except commands.ParityError as error:
        print(f"restic-parity: {error}", file=sys.stderr)
        return error.exit_code
    except Par2Error as error:
        print(f"restic-parity: {error}", file=sys.stderr)
        return commands.EXIT_INTERNAL
    except Exception as error:
        # Anything unexpected (a disk I/O error, a bug) exits 70, never 1:
        # 1 means "your data is corrupt", and a crash must not cry wolf.
        log = record_crash(args)
        where = f"; details in {log}" if log else ""
        print(f"restic-parity: unexpected error: {error}{where}", file=sys.stderr)
        return commands.EXIT_INTERNAL
