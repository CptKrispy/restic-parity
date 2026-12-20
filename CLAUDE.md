# restic-parity

A standalone Python command-line tool that adds par2 recovery data to restic
repositories, so bit rot inside repository files can be detected and repaired.
It is a portfolio piece written by someone learning Python: keep the code plain,
readable and commented (explain *why*, not *what*), and walk through each diff.

## Ground rules (these beat everything else)
1. Development and tests only use throwaway restic repos created in a temp folder.
   Never point the tool or its tests at a real backup repository.
2. Never write inside a restic repo. Parity files, the manifest, logs and staging
   live in a separate parity folder. The one exception: `repair --apply` swapping
   in an already-verified fix.
3. Repair is a dry run by default. Rebuild a copy in staging, confirm its SHA-256
   matches its filename (or the stored hash, for `config`), and only swap it in
   with `--apply`. Damaged originals go to a quarantine folder and are never deleted.
4. Refuse to run if the repo's `locks/` folder is not empty. `repair --apply`
   re-checks right before each swap.
5. No secrets in code, logs or git. Test repo passwords come from an environment
   variable. The tool itself never needs the repo password: it treats files as
   opaque, content-addressed blobs.
6. Show the plan for each phase before coding, commit after each phase, and stop
   for review in between.

## Design
- Restic writes every repo file once and names it by the SHA-256 of its stored
  (encrypted) bytes; `config` is the only exception, so its hash is stored in the
  manifest. Confirmed against `doc/design.rst` at restic v0.20.0. `locks/` is
  hash-named too, but locks are transient and are never protected.
- Protected folders: `data/`, `index/`, `snapshots/`, `keys/`, plus `config`.
- One par2 set per repo file, mirrored into the parity folder. Default 10%
  redundancy, adjustable. Repo files never change, so each set is built once and
  only removed when prune deletes its file: nightly work scales with what changed.
  Measured overhead at 10%: ~12% for a 16 MiB pack, ~20% on repos of tiny files.
- Manifest: SQLite (standard library `sqlite3`). Transactions keep it consistent if
  a sync is interrupted, and coverage questions are single queries.
- Python 3 standard library only, plus `par2` (par2cmdline) via `subprocess`.
  Tests use `unittest` and need the `restic` binary.
- Commands: `init --repo PATH --parity PATH`, `sync` (add parity for new files,
  remove it for pruned ones, rebuild lost sets, safe to rerun), `verify`,
  `repair [--apply]`, `status` (coverage % and parity size), and
  `wrap [--skip-verify] -- restic ...` (verify, then the restic command, then sync;
  refuses other programs and any repo but the protected one).
- The tool never reads the restic password: it treats repo files as opaque blobs,
  and `wrap` leaves the password in the environment for restic.
- Exit codes: 0 clean; 1 corrupt (sync: refused an already-corrupt file);
  2 files without parity or with damaged parity (--deep); 3 protected file missing; 4 manifest damaged (restore
  manifest.db.bak); 64 usage; 65 wrap refused (repair first); 70 internal error
  (never 1); 75 repo locked or another restic-parity running. With several
  problems the worst wins: 4 > 3 > 1 > 2. repair's code describes the repo after
  the run.
  `wrap` returns restic's own code if restic failed, else sync's.
- Known limit: repairs damage *inside* a file, not a missing file. The README says so
  plainly and explains how this differs from `restic repair packs`.
- The parity folder may share a disk with the repo: that covers bit rot, not drive
  failure. Off-disk copies of the repo are the answer to drive failure.
- Plain `sync` can't tell a prune from an accidental deletion (both are "gone");
  it logs every removal. `wrap` puts verify before the command, so an accident is
  reported (exit 3) before sync forgets it. `--skip-verify` still checks every
  protected file exists (no reading) and refuses with 65 if one is missing.
- Repair stays manual (`--apply`) until real-world logs earn `--auto-repair`.
- Output: `--json` on sync, verify, repair, wrap and status prints one object
  (`schema_version`, `command`, `exit_code`, ...) on stdout; under `wrap --json`
  restic's own output goes to stderr. History is `logs/events.jsonl` (one JSON
  event per line, read with `jq`); tracebacks go to `logs/errors.log`.
- Manifest format 2 (phase 8) also records each par2 file's SHA-256, for
  `verify --deep`; locked commands upgrade format 1 once, status never writes.
- `verify --subset N/M` (or `auto/M`) hashes slice N only; a file's slice is its
  hash name modulo M, fixed for life. Cheap checks still cover every file.
- `sync --accept-config` records a deliberately changed config, keeping the old
  par2 set and a config copy in quarantine (enough to undo accepted rot).
- `status --prometheus FILE` writes node_exporter textfile metrics atomically;
  verify metrics are absent, not zero, until verify has run.
- `RESTIC_PARITY_PAR2_THREADS=N` passes -tN to par2 (unset: par2's default, all
  CPUs). tests/run_all.py sets 1, since it already runs files in parallel.
- restic-parity holds an flock on `parity/restic-parity.lock` for sync, verify,
  repair and wrap; usage errors exit 64 (argparse's default 2 is taken).

## Working habits
- After tests pass, break each new guard on purpose in a scratch copy (mutation
  check) and confirm its test fails. A test that can't fail proves nothing.
- Tests build one template repo per class and give each test a `clone()`.
- Agents (including future Claude sessions) work on the code against throwaway
  repos only. Operating a real repo follows docs/RUNBOOK.md and its approval
  tiers.
- Each RUNBOOK procedure is run by a test (tests/test_runbook.py); change both
  together.

## Phases
Phases 1-9 are done; see `git log`. Published at github.com/CptKrispy/restic-parity.

1. Test harness: throwaway repo, generated sample data, a seeded corrupt helper.
   Show `restic check --read-data` failing after corruption.
2. `init`, `sync`, `status`.
3. `verify`.
4. `repair`, including an over-limit damage test that must refuse and touch nothing.
5. End to end: backup, sync, corrupt, verify flags it, `repair --apply`,
   `restic check --read-data` passes, a restore matches the originals byte for byte.
6. Prune: back up twice, forget and prune, sync. Parity for deleted packs is gone
   and new packs are covered. Also `wrap`. (Done.)
7. Robustness: restic-parity's own lock; catch-all error handling (exit 70, files
   vanishing mid-run count as missing); manifest integrity check and backup copy;
   `--json` output; JSON-lines logs; quarantine size in `status`; unique run IDs;
   faster prune tests.
8. Operations: `verify --deep` (par2 checks parity files too), `verify --subset N/M`,
   `sync --accept-config` (after `restic migrate`), `status --prometheus`.
9. Publish: README, MIT license, tests run with one command, cron/systemd examples,
   docs/RUNBOOK.md (decision tree and approval tiers for operators and agents),
   GitHub Actions CI, issue templates. Do not push until a name and visibility are
   chosen.
