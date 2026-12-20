# restic-parity

Adds [par2](https://github.com/Parchive/par2cmdline) recovery data to a
[restic](https://restic.net) repository, so bit rot inside repository files
can be **detected and repaired**, without the repository password.

```
$ restic-parity verify --parity /srv/restic-parity
CORRUPT     data/20/204d3e57b038973face11681d36ada1b24716a350d471781846c138468d81289 (repairable)
Checked 8 file(s): 1 corrupt, 0 missing, 0 without parity.

$ restic-parity repair --parity /srv/restic-parity --apply
REPAIRED      data/20/204d3e57b038973face11681d36ada1b24716a350d471781846c138468d81289
Damaged originals kept in quarantine/20261219T182130Z-a3f9/. Next: restic check --read-data on the repo.
```

> **Status: alpha.** Built carefully and tested hard (91 tests, each safety
> check deliberately broken to prove a test catches it), but it has not yet
> run against years of real repositories. Keep your other backups.

## Why

restic is careful with your data, but a disk that silently flips bits will
damage the repository files restic wrote. `restic check --read-data` will
*find* that damage. Fixing it is harder:

| Tool | Finds damage | Brings the original bytes back |
|---|---|---|
| `restic check --read-data` | ✅ | ❌ |
| `restic repair packs` | — | ❌ keeps the intact blobs and removes the damaged pack; what was in the damaged blobs comes back only if you back up the original files again (impossible if they're gone) |
| a second repository | — | ✅ but packs aren't interchangeable between repos (each repo has its own encryption key), so you restore and re-back-up, not copy |
| **restic-parity** | ✅ | ✅ rebuilds the exact damaged file from parity, in place |

## How it works

restic writes every repository file **once** and names it by the **SHA-256
of its contents**. That gives this tool three things for free:

1. **Checking a file needs no password:** hash it and compare to its name.
2. **A file's parity never goes stale:** files never change, so each par2
   set is built once, when the file first appears, and deleted when restic
   prunes the file. Nightly work grows with what changed, not with the repo.
3. **A repair proves itself:** a rebuilt file must hash to its own name
   before it is allowed anywhere near the repository.

(`config` is the one file not named by its hash, so its hash is stored.)

```
restic repo (untouched)               parity folder (everything we write)
├── config                            ├── manifest.db        hashes, settings (SQLite)
├── data/20/204d3e57…   ── par2 ──>   ├── par2/data/20/204d3e57….par2 + .vol000+200.par2
├── index/…                           ├── staging/           repairs are built here first
├── snapshots/…                       ├── quarantine/        damaged originals, never deleted
└── keys/…                            └── logs/events.jsonl  one JSON event per line
```

## What it does *not* do

Said plainly, because a backup tool that oversells itself is worse than none:

- **It can't bring back a missing file.** Parity rebuilds damage *inside* a
  file. A deleted pack is reported (exit 3) but can't be recovered here.
- **It doesn't survive the drive dying** if the parity folder is on the same
  drive as the repository. That's bit rot protection, not a second copy.
  Keep a second copy of your repository elsewhere for that.
- **Local repositories only** (a path on disk). No sftp, S3 or rest-server.
- **It can't tell a prune from an accidental deletion** on its own: both look
  like "file gone". Run things in the order below (or through `wrap`) and an
  accident is reported before parity for it is forgotten.
- **Damage beyond the redundancy** (10% by default) can't be repaired. It is
  detected and reported as "beyond parity", and nothing is touched.

## Install

Needs Linux, Python 3.11+, `par2` (par2cmdline; tested with 1.1.1 and 2.0.0)
and, of course, restic. CI runs the tests on Python 3.11 to 3.15.

```sh
sudo pacman -S par2cmdline restic          # Arch
sudo apt install par2 restic               # Debian/Ubuntu

git clone https://github.com/Cptkrispy/restic-parity
cd restic-parity
uv tool install .        # or: pipx install .
```

Or run it in place without installing: `python3 -m restic_parity ...`

## Quick start

```sh
restic-parity init   --repo /srv/restic-repo --parity /srv/restic-parity   # parity folder must be outside the repo
restic-parity sync   --parity /srv/restic-parity      # build parity for every repo file
restic-parity status --parity /srv/restic-parity      # coverage and size
restic-parity verify --parity /srv/restic-parity      # hash everything; exit code says what it found
restic-parity repair --parity /srv/restic-parity      # dry run: build and verify fixes in staging
restic-parity repair --parity /srv/restic-parity --apply   # swap verified fixes in
```

After `init`, every command needs only `--parity`.

## Commands

| Command | What it does |
|---|---|
| `init --repo R --parity P [--redundancy 10]` | Set up a parity folder for a repo. Refuses a parity folder inside the repo. |
| `sync [--deep] [--accept-config]` | Build parity for new repo files, drop it for removed ones, rebuild lost sets. Safe to rerun. `--deep` also rebuilds sets whose par2 files fail their check. `--accept-config` records a deliberately changed `config` (after `restic migrate`). |
| `verify [--deep] [--subset N/M]` | Hash every protected file. `--deep` also checks the par2 files. `--subset 3/7` (or `auto/7`) hashes one seventh of the repo, so a nightly run covers it weekly. |
| `repair [--apply]` | Rebuild damaged files. Dry run unless `--apply`. |
| `wrap [--skip-verify] -- restic …` | Verify, run a restic command, then sync: the safe order, every time. Refuses to run the command if verify found damage. `--skip-verify` skips the slow read but still refuses if a protected file is missing, so the sync can't quietly forget it. |
| `status [--prometheus FILE]` | Coverage, sizes, quarantine. Optionally writes metrics for node_exporter. |

`sync`, `verify`, `repair`, `wrap` and `status` take `--json` for one
machine-readable object on stdout.

### Exit codes

| Code | Meaning |
|---|---|
| 0 | All good |
| 1 | Corruption found (or `sync` refused to protect an already-corrupt file) |
| 2 | Files without parity, or damaged parity: run `sync` (or `sync --deep`). Your data is fine. |
| 3 | A protected file is missing (can't be repaired) |
| 4 | The manifest is damaged: see [docs/RUNBOOK.md](docs/RUNBOOK.md) |
| 64 | Usage error |
| 65 | `wrap` refused: verify found damage, repair first |
| 70 | Internal error (details in `logs/errors.log`); never confused with 1 |
| 75 | Busy: restic holds a lock, or another restic-parity is running. Try later. |

With several problems at once, the worst decides: 4 > 3 > 1 > 2. `repair`'s
exit code describes the repository *after* the run. `wrap` returns restic's
own exit code if restic failed, else sync's.

## Running it unattended

The order matters: **verify before anything that removes files**, so a file
lost by accident is reported before `sync` forgets its parity. `wrap` does
this for you. A crontab:

```cron
RESTIC_PASSWORD_FILE=/root/.config/restic/password
P=/srv/restic-parity

# 01:00  read and check one seventh of the repo, so all of it every week
0 1 * * *  restic-parity verify --parity $P --subset auto/7
# 02:00  back up, then protect the new files (refuses if a protected file went missing)
0 2 * * *  restic-parity wrap --parity $P --skip-verify -- restic -r /srv/restic-repo backup /home
# Sunday 03:00  prune, with a full verify first (wrap refuses to prune a damaged repo)
0 3 * * 0  restic-parity wrap --parity $P -- restic -r /srv/restic-repo forget --keep-daily 7 --keep-weekly 4 --prune
# 1st of the month: check the parity files too
0 5 1 * *  restic-parity verify --parity $P --deep
# every 15 minutes: metrics for Prometheus / Grafana
*/15 * * * *  restic-parity status --parity $P --prometheus /var/lib/node_exporter/textfile_collector/restic_parity.prom >/dev/null
```

restic reads its password from the environment as usual; restic-parity never
reads it. par2 uses every CPU by default. On a shared server, set
`RESTIC_PARITY_PAR2_THREADS=1` (or 2) in the crontab: building parity takes
longer but uses less than half the total CPU time. If two jobs overlap, the later one exits 75 ("try later") rather
than racing.

The same nightly backup as a systemd service and timer:

```ini
# /etc/systemd/system/restic-backup.service
[Unit]
Description=restic backup, then restic-parity sync

[Service]
Type=oneshot
Environment=RESTIC_PASSWORD_FILE=/root/.config/restic/password
ExecStart=/usr/local/bin/restic-parity wrap --parity /srv/restic-parity --skip-verify -- restic -r /srv/restic-repo backup /home

# /etc/systemd/system/restic-backup.timer
[Timer]
OnCalendar=*-*-* 02:00
Persistent=true

[Install]
WantedBy=timers.target
```

For alerts, point Prometheus at the metrics file and alert on
`restic_parity_last_verify_exit_code != 0` and on
`time() - restic_parity_last_verify_timestamp_seconds > 2 * 86400`
(verify stopped running). The verify metrics are absent, not zero, until
verify has run once, so "never set up" doesn't look like "all clean".

When something does go wrong, [docs/RUNBOOK.md](docs/RUNBOOK.md) has a
step-by-step for every exit code.

## Cost

Measured on one laptop (4-core Intel i7-1185G7, NVMe SSD), so treat these as ballpark:

- **Space:** at the default 10% redundancy, a 16 MiB pack (restic's default
  size) costs **12.2%** in parity. Repos full of tiny files cost more (around
  20% on the small test repos), because par2 has a fixed overhead per file.
- **Building parity:** about **55 MB/s**. A night that adds 2 GB of packs
  costs roughly 40 seconds.
- **verify:** hashing runs at about 1.3 GB/s, so verify is limited by the
  disk: minutes on an SSD, roughly 8 hours per TB on a USB 2 drive. That's
  what `--subset` is for.

## Safety design

The rules this tool is built around, and where the code enforces them:

1. **Nothing is written inside the repository**, except `repair --apply`
   swapping in a fix that has already proved itself. `init` refuses a parity
   folder inside the repo.
2. **Repair is a dry run unless `--apply`.** Fixes are built in `staging/`,
   must match their SHA-256 before use, and the damaged original is copied to
   `quarantine/` (and the copy checked) before the swap. Quarantine is never
   deleted. The swap is an atomic rename within the same folder, flushed to
   disk.
3. **Never touch a busy repository.** Any file in restic's `locks/` makes the
   tool exit 75, checked at the start and again right before each repair swap.
   restic-parity holds its own lock too, so two runs never interleave.
4. **Never build parity from rot.** A new file that already fails its hash is
   refused; a lost par2 set is only rebuilt from a file that still matches.
5. **Never need the password.** Files are treated as sealed, self-checking
   blobs.

## Development

```sh
python3 tests/run_all.py          # the whole suite, test files in parallel (~30 s)
```

The tests need restic 0.17 or newer (they restore with `latest:/path`).

```sh
python3 -m unittest discover -s tests -p test_verify.py    # one file
```

The tests build throwaway restic repositories in temp folders and damage them
on purpose (`tests/harness.py`). Habits worth keeping, described in
[CONTRIBUTING.md](CONTRIBUTING.md): plan before coding, and after adding a
safety check, break it on purpose and confirm a test fails.

## License

MIT. See [LICENSE](LICENSE).
