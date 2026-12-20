# restic-parity runbook

What to do when a command doesn't exit 0. Written for people and for AI
agents operating a real repository. Each recovery procedure here is run
step by step by a test (`tests/test_runbook.py`, plus the config rescue in
`tests/test_operations.py`), so the steps are known to work.

In the examples, `P` is the parity folder and `R` the restic repository.

## Approval tiers

| Tier | Commands | Why |
|---|---|---|
| **Run freely** (human or agent, unattended) | `verify` (any flags), `status`, `repair` *without* `--apply`, reading `P/logs/` | Read-only for the repo. `repair` without `--apply` writes only to `P/staging/`. |
| **Run freely while things are clean** | `sync`, `wrap` on a schedule | Normal operation. **Not** right after a verify that exited 1 or 3: see below. |
| **Needs a human yes** | `repair --apply`, `sync --accept-config`, `sync` after an exit 3, restoring `manifest.db.bak`, anything in `P/quarantine/`, deleting `P/staging/` leftovers, `restic unlock`, re-running `init`, schedule changes | Each one changes the repo, forgets something, or decides that damage was intentional. |

An agent that hits a "needs a human yes" step stops, reports the exit code,
the relevant events (below) and the step it would take next, then waits.

## Reading the history

Every command appends one JSON object per line to `P/logs/events.jsonl`.
Tracebacks from internal errors go to `P/logs/errors.log`.

```sh
jq -c 'select(.event == "done")' P/logs/events.jsonl | tail -5     # the last few runs
jq -c 'select(.command == "sync" and (.event == "removed" or .event == "vanished"))' P/logs/events.jsonl   # what sync forgot
restic-parity verify --parity P --json | jq '.problems'            # current problems, one per file
```

## By exit code

### 0: clean
Nothing to do.

### 1: corruption
`verify` found a protected file whose bytes no longer match its hash.

1. Look at the lines: `(repairable)` or `(beyond parity)`.
2. Run `restic-parity repair --parity P` (dry run). It builds each fix in
   staging and checks it. *(run freely)*
3. If the dry run is clean: `restic-parity repair --parity P --apply`.
   *(needs a human yes)* The damaged originals go to `P/quarantine/<run-id>/`.
4. Confirm with `restic -r R check --read-data` (needs the restic password).
5. **Beyond parity:** this tool can't fix it. Use restic's own
   `restic repair packs` / `restic repair snapshots`, or restore from another
   copy of the repo. Don't run `sync` until that's settled.

Also exit 1: `sync` refused to build parity for a *new* file that already
fails its hash. Treat it like corruption that predates protection: check
the repo with `restic check --read-data`.

If the only corrupt file is `config` and someone just ran `restic migrate`,
it isn't rot: see "Accepting a changed config" below.

### 2: files without parity, or damaged parity
Your repository data is fine.

- `pending` / `unprotected`: new files since the last sync. Run
  `restic-parity sync --parity P`. *(run freely)*
- `parity_damaged` (from `verify --deep`): run `sync --deep`, which rebuilds
  the damaged sets, but only from repo files that still match their hash.
  *(run freely)*

### 3: a protected file is missing
A repo file that had parity is gone. Parity can't recreate a missing file.

1. Check whether a prune ran outside `wrap`:
   `restic -r R snapshots` and your own logs. A prune deletes packs on purpose.
2. **If it was a prune:** `restic-parity sync --parity P` forgets the parity
   for the deleted files. *(needs a human yes: sync can't tell a prune from an
   accident, and once it forgets, the report is gone)*
3. **If nobody pruned:** something deleted repo files. Run
   `restic -r R check`, find out what happened, and restore from another copy
   of the repo if needed. Don't run `sync` until then.

### 4: the manifest is damaged
`P/manifest.db` failed SQLite's integrity check, or its rows no longer match
what's on disk. Every `sync` leaves a checked copy in `P/manifest.db.bak`.

1. `cp P/manifest.db P/manifest.db.damaged` (keep it for a bug report).
   *(needs a human yes from here on)*
2. `cp P/manifest.db.bak P/manifest.db`
3. `restic-parity sync --parity P`. Files added after the copy was made get
   their parity rebuilt cleanly ("Cleaned up ... leftover file(s)").
4. `restic-parity verify --parity P --deep` should exit 0.

If `manifest.db.bak` is damaged too: move the whole parity folder aside and
start over with `init` and `sync`. You lose nothing in the repo, only the
time it takes to rebuild parity.

### 64: usage error
A typo or a bad value (for example `--subset 8/7`). The message says which.

### 65: `wrap` refused
`wrap` found damage before running your restic command, and did **not** run
it: either verify found corruption or missing files, or (with `--skip-verify`)
the quick check found a protected file missing. Run `restic-parity verify`,
handle its result (exit 1 or 3 above), then run the job again.

### 70: internal error
A bug or something unexpected (disk full, permissions). Nothing was half
done in the repo: swaps are atomic. Read the end of `P/logs/errors.log`. If
it's a bug, open an issue with that traceback (paths and hostnames removed).

### 75: busy
- **restic holds a lock** (`R/locks/` isn't empty): a backup or prune is
  running. Try again later. If no restic process is running anywhere, the
  lock may be stale: `restic -r R list locks`, then `restic -r R unlock`.
  *(needs a human yes: unlocking under a live restic damages the repo)*
- **another restic-parity is running** on the same parity folder: try later.
  The lock is released automatically when that process ends, even if it
  crashed.

## Procedures

### Leftover staging folders
`status` prints `Staging: left by a failed repair, for inspection: <run-id>`.
A repair built a fix that failed its own check, so nothing was swapped in.

1. Look inside `P/staging/<run-id>/` if you want to know why; a bad fix
   there is never used.
2. Delete the folder. *(needs a human yes)*
3. Run `repair` again (dry run, then `--apply`).
4. Confirm with `restic -r R check --read-data`.

If the second repair fails the same way, open an issue: par2 is producing
fixes that don't hash correctly, and that needs a person to look at it.

### Accepting a changed config
`restic migrate` rewrites `R/config`, so verify reports it corrupt and
suggests this.

1. Make sure the change was deliberate (someone ran `restic migrate`).
2. `restic-parity sync --parity P --accept-config`. *(needs a human yes)*
   The old par2 set and a copy of the current config go to
   `P/quarantine/<run-id>/`.
3. `restic-parity verify --parity P` should exit 0.

**If it was rot after all** (a few bytes flipped, nobody migrated), the
original can still be rebuilt from what quarantine kept:

```sh
K=P/quarantine/<run-id>          # from the sync output, or: jq 'select(.event=="config_accepted")' P/logs/events.jsonl
mkdir /tmp/rescue && cp $K/config /tmp/rescue/ && chmod u+w /tmp/rescue/config
par2 repair -B /tmp/rescue $K/par2/config.par2 /tmp/rescue/config
sha256sum /tmp/rescue/config     # must match old_sha256 in the config_accepted event
```

Then put it back with a human yes: stop restic, copy it over `R/config`,
and run `sync --accept-config` once more to record the original again.

### Quarantine
`P/quarantine/` holds every damaged original that repair replaced, one
folder per run. It is never deleted by the tool. `status` shows its size.
Once `restic check --read-data` has passed and you're satisfied, a person
may delete old runs. *(needs a human yes)*
