"""Measure checkpoints and possible shell drift in a local session directory."""

import argparse
import json
from pathlib import Path
from statistics import quantiles

from wippen.core.compaction_user_context import recorded_events
from wippen.core.file_checkpoints import shell_change_candidates
from wippen.paths import user_directory


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", nargs="?", type=Path, default=user_directory("state"))
    args = parser.parse_args()
    totals = []
    skipped = 0
    omitted = {}
    shell_inputs = candidates = 0
    for path in sorted(args.directory.glob("*.jsonl")):
        try:
            records = list(recorded_events(path))
            sizes = {}
            misses = {}
            for record in records:
                if record["event"] != "file.before_write":
                    continue
                data = record["data"]
                if data["state"] == "copied":
                    sizes[data["sha256"]] = data["size_bytes"]
                elif data["state"] != "absent":
                    misses[data["state"]] = misses.get(data["state"], 0) + 1
            drift = shell_change_candidates(records)
        except (OSError, ValueError, KeyError, TypeError):
            skipped += 1
            continue
        totals.append(sum(sizes.values()))
        for state, count in misses.items():
            omitted[state] = omitted.get(state, 0) + count
        shell_inputs += len(drift)
        candidates += sum(map(len, drift.values()))
    nonzero = [size for size in totals if size]
    print(f"Sessions measured: {len(totals)}. Unreadable or incomplete: {skipped}.")
    print(f"Sessions with copied bytes: {len(nonzero)}. Total: {sum(totals)} bytes.")
    if len(nonzero) > 1:
        p95 = quantiles(nonzero, n=20, method="inclusive")[-1]
        print(f"95th percentile among sessions with copies: {p95:.0f} bytes.")
    print(f"Maximum: {max(totals, default=0)} bytes. Copy omissions: {omitted}.")
    print(f"Shell inputs: {shell_inputs}. Observed input/path drift pairs: {candidates}. Attribution is uncertain.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
