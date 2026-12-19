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
  redundancy, adjustable.
- Manifest: SQLite (standard library `sqlite3`). Transactions keep it consistent if
  a sync is interrupted, and coverage questions are single queries.
- Python 3 standard library only, plus `par2` (par2cmdline) via `subprocess`.
  Tests use `unittest` and need the `restic` binary.
- Commands: `init --repo PATH --parity PATH`, `sync` (add parity for new files,
  remove it for pruned ones, safe to rerun), `verify`, `repair [--apply]`, `status`
  (coverage % and parity size).
- `verify` exit codes: 0 clean, 1 corruption found, 2 files without parity,
  3 protected file missing, 64+ usage or runtime errors.
- Known limit: repairs damage *inside* a file, not a missing file. The README says so
  plainly and explains how this differs from `restic repair packs`.
- The parity folder may share a disk with the repo: that covers bit rot, not drive
  failure. Off-disk copies of the repo are the answer to drive failure.

## Phases
1. Test harness: throwaway repo, generated sample data, a seeded corrupt helper.
   Show `restic check --read-data` failing after corruption.
2. `init`, `sync`, `status`.
3. `verify`.
4. `repair`, including an over-limit damage test that must refuse and touch nothing.
5. End to end: backup, sync, corrupt, verify flags it, `repair --apply`,
   `restic check --read-data` passes, a restore matches the originals byte for byte.
6. Prune: back up twice, forget and prune, sync. Parity for deleted packs is gone
   and new packs are covered.
7. README, MIT license, tests run with one command, examples for running sync
   after backups and prunes. Do not push until a name and visibility are chosen.
