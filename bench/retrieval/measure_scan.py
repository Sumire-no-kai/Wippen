"""Measure the bounded substring scanner over synthetic cross-project logs."""

import argparse
import json
import re
from collections import defaultdict
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from bench.retrieval.fixtures import make_logs
from wippen.tools.recall import fold
from wippen.tools.recall_past import search_past


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sessions", type=int, nargs="+", default=[10, 100, 1_000])
    sizes = parser.parse_args().sessions
    for count in sizes:
        grouped = defaultdict(list)
        with TemporaryDirectory() as directory:
            current, probes = make_logs(Path(directory), count)
            for probe in probes:
                if probe.kind != "exact":
                    continue
                start = perf_counter()
                result = search_past(current, fold(probe.query), None, scope="all")
                elapsed = (perf_counter() - start) * 1_000
                read = re.search(r"read ([\d,]+) bytes", result)
                grouped[probe.age].append((
                    f"Session {probe.session_id}, sequence {probe.sequence}\n" in result,
                    elapsed, int(read[1].replace(",", "")), "budget was reached" in result
                    or "skipped 0" not in result,
                ))
            print(json.dumps({"sessions": count, "age_bands": [
                {"age": age, "hits": sum(row[0] for row in rows), "queries": len(rows),
                 "median_ms": round(median(row[1] for row in rows), 2),
                 "bytes": int(median(row[2] for row in rows)), "budget_bound": sum(row[3] for row in rows)}
                for age, rows in sorted(grouped.items())
            ]}))


if __name__ == "__main__":
    main()
