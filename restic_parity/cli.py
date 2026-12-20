"""Command-line interface: parse arguments, call commands.py, print results,
and turn outcomes into exit codes that cron and scripts can act on."""

import argparse
import json
import sys
import traceback
from pathlib import Path

from restic_parity import __version__, commands, prometheus
from restic_parity import par2
from restic_parity.par2 import Par2Error


def human_bytes(n):
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024 or unit == "GiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


JSON_SCHEMA_VERSION = 1


class Parser(argparse.ArgumentParser):
    """argparse exits 2 on a usage error, and 2 already means "files without
    parity". A typo in a cron line must say "usage" (64), not "sync is behind"."""

    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(commands.EXIT_USAGE, f"{self.prog}: error: {message}\n")


def subset_arg(text):
    """argparse type for --subset: a bad value becomes a usage error (64)."""
    try:
        return commands.parse_subset(text)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error))


def build_parser():
    parser = Parser(
        prog="restic-parity",
        description="Add par2 recovery data to a restic repository.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    # parser_class: subcommands get the same exit-64 behavior.
    sub = parser.add_subparsers(dest="command", required=True, parser_class=Parser)
    json_help = "print one JSON object on stdout instead of text (for scripts and agents)"

    p = sub.add_parser("init", help="set up a parity folder for a repo")
    p.add_argument("--repo", required=True, help="path to the restic repository")
    p.add_argument("--parity", required=True, help="new or empty folder for parity data (outside the repo)")
    p.add_argument("--redundancy", type=int, default=10, help="recovery data, percent of each file (default 10)")

    p = sub.add_parser("sync", help="add parity for new repo files, drop it for removed ones")
    p.add_argument("--parity", required=True)
    p.add_argument("--deep", action="store_true",
                   help="also re-hash every par2 file and rebuild sets that fail (after verify --deep)")
    p.add_argument("--accept-config", action="store_true",
                   help="after restic migrate: record the changed config (old parity kept in quarantine)")
    p.add_argument("--json", action="store_true", help=json_help)

    p = sub.add_parser("verify", help="hash-check every protected file (exit codes for cron)")
    p.add_argument("--parity", required=True)
    p.add_argument("--deep", action="store_true",
                   help="also check the par2 files themselves (about 12%% more reading; monthly is plenty)")
    p.add_argument("--subset", type=subset_arg, metavar="N/M",
                   help="hash only slice N of M (auto/M picks by date: the whole repo every M nights)")
    p.add_argument("--json", action="store_true", help=json_help)

    p = sub.add_parser("repair", help="rebuild damaged files from parity (dry run unless --apply)")
    p.add_argument("--parity", required=True)
    p.add_argument("--apply", action="store_true",
                   help="swap verified fixes into the repo (damaged originals go to quarantine)")
    p.add_argument("--json", action="store_true", help=json_help)

    p = sub.add_parser("wrap", help="verify, run a restic command, then sync (the safe order)",
                       description="Example: restic-parity wrap --parity P -- restic -r REPO forget --prune")
    p.add_argument("--parity", required=True)
    p.add_argument("--skip-verify", action="store_true",
                   help="don't verify first (faster for nightly backups; never use it for prune)")
    p.add_argument("--json", action="store_true", help=json_help + "; restic's own output goes to stderr")
    # Not "command": that name already holds which subcommand was chosen.
    p.add_argument("restic_command", nargs=argparse.REMAINDER, metavar="-- COMMAND",
                   help="the restic command line, after --")

    p = sub.add_parser("status", help="show coverage and parity size")
    p.add_argument("--parity", required=True)
    p.add_argument("--prometheus", metavar="FILE",
                   help="also write metrics for node_exporter's textfile collector (FILE should end in .prom)")
    p.add_argument("--json", action="store_true", help=json_help)
    return parser


def emit_json(command, exit_code, **body):
    """The one shape every --json answer has. schema_version lets the format
    grow later without breaking whoever reads it."""
    print(json.dumps({"schema_version": JSON_SCHEMA_VERSION, "command": command,
                      "exit_code": exit_code, **body}, indent=2))


def sync_json(result):
    return {"added": result.added, "removed": result.removed, "rebuilt": result.rebuilt,
            "vanished": result.vanished, "orphans_cleaned": result.orphans_cleaned,
            "config_accepted": result.config_accepted,
            "refused": [{"path": p, "reason": r} for p, r in result.refused]}


def verify_json(result):
    subset = f"{result.subset[0]}/{result.subset[1]}" if result.subset else None
    return {"checked": result.checked, "subset": subset, "problems": result.problems()}


def run_init(args):
    parity = commands.init(args.repo, args.parity, args.redundancy)
    print(f"Initialized {parity.root} ({args.redundancy}% redundancy). Next: restic-parity sync --parity {parity.root}")
    return commands.EXIT_OK


def run_sync(args):
    result = commands.sync(args.parity, deep=args.deep, accept_config=args.accept_config)
    code = commands.EXIT_REFUSED if result.refused else commands.EXIT_OK
    if args.json:
        emit_json("sync", code, **sync_json(result))
    else:
        print_sync(result)
    return code


def print_sync(result):
    if result.config_accepted:
        print(f"Accepted the changed config. Its old parity and a copy of the current config are in "
              f"{result.config_accepted['kept']}.")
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
    result = commands.verify(args.parity, deep=args.deep, subset=args.subset)
    if args.json:
        emit_json("verify", result.exit_code(), **verify_json(result))
    else:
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
    for relpath, detail in result.parity_damaged:
        print(f"PARITY DAMAGED {relpath} ({detail}; the data is fine: run sync --deep)", file=sys.stderr)

    where = f" (slice {result.subset[0]}/{result.subset[1]})" if result.subset else ""
    print(f"Checked {result.checked} file(s){where}: {len(result.corrupt)} corrupt, {len(result.missing)} missing, "
          f"{len(result.unprotected) + len(result.pending)} without parity"
          + (f", {len(result.parity_damaged)} with damaged parity." if result.parity_damaged else "."))
    if any(relpath == "config" for relpath, _ in result.corrupt):
        print("If you changed the repo on purpose (restic migrate), run "
              f"restic-parity sync --parity {parity_path} --accept-config instead of repairing config.",
              file=sys.stderr)
    if result.corrupt:
        print(f"Next: restic-parity repair --parity {parity_path}   (a dry run; add --apply to fix)",
              file=sys.stderr)


def run_repair(args):
    result = commands.repair(args.parity, apply=args.apply)
    if args.json:
        emit_json("repair", result.exit_code(), applied=result.applied, run_id=result.run_id,
                  repaired=result.repaired, would_repair=result.would_repair, missing=result.missing,
                  failed=[{"path": p, "reason": r} for p, r in result.failed])
        return result.exit_code()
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
    if args.json:
        # restic's output goes to stderr (fd 2) so stdout is pure JSON.
        result = commands.wrap(args.parity, args.restic_command, skip_verify=args.skip_verify, command_stdout=2)
        emit_json("wrap", result.exit_code(),
                  verify=verify_json(result.verified) if result.verified else None,
                  restic_exit_code=result.command_code,
                  sync=sync_json(result.synced) if result.synced else None,
                  sync_error=str(result.sync_error) if result.sync_error else None)
        return result.exit_code()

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
    if args.prometheus:
        parity = commands.ParityDir(args.parity)
        text = prometheus.render(s, parity.root, parity.last_event("verify", "done"))
        prometheus.write_atomically(args.prometheus, text)
    if args.json:
        emit_json("status", commands.EXIT_OK, repo=s.repo_path, redundancy=s.redundancy,
                  files={"total": s.total_files, "covered": s.covered_files},
                  bytes={"total": s.total_bytes, "covered": s.covered_bytes, "parity": s.parity_bytes},
                  pending=s.pending, missing=s.missing, last_sync=s.last_sync,
                  quarantine={"runs": s.quarantine_runs, "bytes": s.quarantine_bytes},
                  staging_leftovers=s.staging_leftovers)
        return commands.EXIT_OK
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
    if s.quarantine_runs:
        print(f"Quarantine:  {s.quarantine_runs} repair run(s), {human_bytes(s.quarantine_bytes)} of damaged "
              "originals (never deleted automatically)")
    if s.staging_leftovers:
        print(f"Staging:     left by a failed repair, for inspection: {', '.join(s.staging_leftovers)}")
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
    # A one-line pointer in the event log, so the history shows the crash too.
    commands.ParityDir(folder).event(args.command, "internal_error", message=str(sys.exc_info()[1]),
                                     details="logs/errors.log")
    return log


def main(argv=None):
    args = build_parser().parse_args(argv)
    handlers = {"init": run_init, "sync": run_sync, "verify": run_verify, "repair": run_repair,
                "wrap": run_wrap, "status": run_status}
    try:
        par2.thread_args()   # a bad RESTIC_PARITY_PAR2_THREADS is a usage error, caught up front
    except ValueError as error:
        return report_error(args, str(error), commands.EXIT_USAGE)
    try:
        if args.command in LOCKED_COMMANDS:
            with commands.parity_lock(args.parity):
                return handlers[args.command](args)
        return handlers[args.command](args)
    except commands.ParityError as error:
        return report_error(args, str(error), error.exit_code)
    except Par2Error as error:
        return report_error(args, str(error), commands.EXIT_INTERNAL)
    except Exception as error:
        # Anything unexpected (a disk I/O error, a bug) exits 70, never 1:
        # 1 means "your data is corrupt", and a crash must not cry wolf.
        log = record_crash(args)
        where = f"; details in {log}" if log else ""
        return report_error(args, f"unexpected error: {error}{where}", commands.EXIT_INTERNAL)


def report_error(args, message, exit_code):
    print(f"restic-parity: {message}", file=sys.stderr)
    if getattr(args, "json", False):
        emit_json(args.command, exit_code, error=message)
    return exit_code
