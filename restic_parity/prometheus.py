"""Write status as a Prometheus "textfile": the plain-text format that
node_exporter's textfile collector reads from a folder and serves to
Prometheus, so Grafana can graph coverage and alert when verify fails or
stops running.

Format, one metric per line, with HELP and TYPE comments first:
    # HELP restic_parity_files_total Protected files in the repo.
    # TYPE restic_parity_files_total gauge
    restic_parity_files_total{parity="/srv/parity"} 1234
"""

import os
from datetime import datetime
from pathlib import Path

PROBLEM_KINDS = ("missing", "corrupt", "unprotected", "pending", "parity_damaged")


def _label(value):
    """Escape a label value the way the format requires."""
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _epoch(iso_time):
    return int(datetime.fromisoformat(iso_time).timestamp())


def render(status, parity_root, last_verify):
    """status: commands.Status. last_verify: the newest verify 'done' event,
    or None if verify has never run, in which case the verify metrics are
    left out on purpose: a missing series means "never verified", while
    writing 0 would claim "verified clean"."""
    labels = f'parity="{_label(parity_root)}"'
    lines = []

    def metric(name, help_text, value, extra_labels=""):
        if not any(line.startswith(f"# HELP {name} ") for line in lines):
            lines.append(f"# HELP {name} {help_text}")
            lines.append(f"# TYPE {name} gauge")
        lines.append(f"{name}{{{labels}{extra_labels}}} {value}")

    metric("restic_parity_files_total", "Protected files in the repo.", status.total_files)
    metric("restic_parity_files_covered", "Repo files that have parity.", status.covered_files)
    metric("restic_parity_bytes_total", "Bytes in protected repo files.", status.total_bytes)
    metric("restic_parity_bytes_covered", "Bytes in repo files that have parity.", status.covered_bytes)
    metric("restic_parity_parity_bytes", "Bytes of par2 data.", status.parity_bytes)
    metric("restic_parity_quarantine_bytes", "Bytes of damaged originals kept by repair.", status.quarantine_bytes)
    if status.last_sync != "never":
        metric("restic_parity_last_sync_timestamp_seconds", "When sync last finished (Unix time).",
               _epoch(status.last_sync))

    if last_verify is not None:
        metric("restic_parity_last_verify_timestamp_seconds",
               "When verify last finished (Unix time; may have been one --subset slice).",
               _epoch(last_verify["time"]))
        metric("restic_parity_last_verify_exit_code", "Exit code of the last verify (0 = clean).",
               last_verify["exit_code"])
        counts = {kind: 0 for kind in PROBLEM_KINDS}
        for problem in last_verify["problems"]:
            counts[problem["problem"]] += 1
        for kind in PROBLEM_KINDS:
            metric("restic_parity_verify_problems", "Problems the last verify found, by kind.",
                   counts[kind], f',problem="{kind}"')
    return "\n".join(lines) + "\n"


def write_atomically(path, text):
    """Write to a temp name, then rename over the target, so node_exporter
    never reads half a file. The temp name doesn't end in .prom, so the
    collector ignores it even if a crash leaves it behind."""
    path = Path(path)
    temp = path.with_name(f".{path.name}.tmp")
    temp.write_text(text)
    os.replace(temp, path)
