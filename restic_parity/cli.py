"""Command-line interface: parse arguments, call commands.py, print results,
and turn outcomes into exit codes that cron and scripts can act on."""

import argparse
import sys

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

    p = sub.add_parser("status", help="show coverage and parity size")
    p.add_argument("--parity", required=True)
    return parser


def run_init(args):
    parity = commands.init(args.repo, args.parity, args.redundancy)
    print(f"Initialized {parity.root} ({args.redundancy}% redundancy). Next: restic-parity sync --parity {parity.root}")
    return commands.EXIT_OK


def run_sync(args):
    result = commands.sync(args.parity)
    print(f"Added parity for {len(result.added)} file(s), removed {len(result.removed)}.")
    if result.orphans_cleaned:
        print(f"Cleaned up {result.orphans_cleaned} leftover file(s) from an interrupted sync.")
    for relpath, reason in result.refused:
        print(f"REFUSED {relpath}: {reason}", file=sys.stderr)
    if result.refused:
        print("Run 'restic check --read-data' on the repo: refused files were damaged before parity existed.",
              file=sys.stderr)
        return commands.EXIT_REFUSED
    return commands.EXIT_OK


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


def main(argv=None):
    args = build_parser().parse_args(argv)
    handlers = {"init": run_init, "sync": run_sync, "status": run_status}
    try:
        return handlers[args.command](args)
    except commands.ParityError as error:
        print(f"restic-parity: {error}", file=sys.stderr)
        return error.exit_code
    except Par2Error as error:
        print(f"restic-parity: {error}", file=sys.stderr)
        return commands.EXIT_TOOL_FAILED
