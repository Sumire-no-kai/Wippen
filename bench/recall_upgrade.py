"""Compare cold builds, in-place upgrades and searches under a held refresh."""

import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import re
from statistics import median
from tempfile import TemporaryDirectory
from threading import Event
from time import perf_counter

from bench.recall_queries import fixture
from wippen.core.memory_privacy import redact_memory
from wippen.tools import recall_index as index
from wippen.tools.recall import fold
from wippen.tools.recall_past import search_past


def lookup(current, probe):
    query = fold(probe.query)
    result = index.search_index(current, query, None, scrub=redact_memory)
    if result is None:
        route = "scan"
        result = search_past(current, query, None, scope="all", scrub=redact_memory)
    else:
        route = "partial" if "coverage may be partial" in result else "index"
    found = set(re.findall(r"Session (\w+), sequence (\d+)\n", result))
    if found - {(probe.session_id, str(probe.sequence))}:
        raise AssertionError("Unexpected reference")
    return route, bool(found)


def build(current, count, mode):
    database = current.parent / index.INDEX_NAME
    if database.is_file() != (mode == "upgrade"):
        raise AssertionError("Only an upgrade starts from an existing index")
    start = perf_counter()
    if mode != "trigram":
        index.set_character_index(current.parent, enabled=True)
    timings = []
    with closing(index._database(current.parent)) as db:
        total = 0
        while total < count:
            n, _, unreadable, skipped, large, stopped = index._refresh(db, current, redact_memory)
            total += n
            timings.append(n)
            if unreadable or skipped or large or not n or (total < count and not stopped):
                raise RuntimeError("Incomplete fixture build")
        if db.execute("SELECT count(*) FROM sessions").fetchone() != (count,):
            raise AssertionError("Unexpected session count")
    elapsed = (perf_counter() - start) * 1000
    return dict(ms=round(elapsed, 2), bytes=database.stat().st_size, passes=timings)


def measure(count, repeats):
    builds = defaultdict(list)
    matches = defaultdict(list)
    times = defaultdict(list)
    with TemporaryDirectory() as tmp:
        current, probes = fixture(Path(tmp), count)
        for run in range(repeats):
            # An upgrade always follows a warm trigram database. Alternate
            # whether the independent character build comes before or after it.
            modes = ["trigram", "upgrade", "character"]
            if run % 2:
                modes.insert(0, modes.pop())
            for mode in modes:
                if mode != "upgrade":
                    (current.parent / index.INDEX_NAME).unlink(missing_ok=True)
                builds[mode].append(build(current, count, mode))
                verified = []
                for i, probe in enumerate(probes):
                    start = perf_counter()
                    route, hit = lookup(current, probe)
                    times[mode, probe.kind].append((perf_counter() - start) * 1000)
                    expected = "scan" if mode == "trigram" and probe.kind == "short" else "index"
                    if route != expected:
                        raise AssertionError("Unexpected warm path")
                    if hit:
                        verified.append(i)
                matches[mode].append(verified)
    for mode, runs in builds.items():
        yield dict(mode=mode, sessions=count, runs=runs, median_ms=median(r["ms"] for r in runs),
                   median_bytes=median(r["bytes"] for r in runs), matched=matches[mode],
                   lookup_ms={kind: round(median(values), 2) for (name, kind), values in times.items()
                              if name == mode})


def overlap(current, probes):
    """Pause after one insertion. No sleep or assumption about disk speed."""
    index.set_character_index(current.parent, enabled=True)
    ready, release = Event(), Event()

    def writer():
        with closing(index._database(current.parent)) as db:
            def scrub(text):
                if not ready.is_set() and db.execute("SELECT 1 FROM sessions LIMIT 1").fetchone():
                    ready.set()
                    if not release.wait(30):
                        raise TimeoutError("Reader did not finish")
                return redact_memory(text)

            index._refresh(db, current, scrub)

    selected = [probes[i] for i in (0, 1, -4, -3)]
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(writer)
        try:
            if not ready.wait(10):
                raise TimeoutError("Writer did not reach its second log")
            during = [lookup(current, p) for p in selected]
        finally:
            release.set()
            pending.result()
    # Searches may themselves finish a partial rebuild on the next pass.
    after = [lookup(current, p) for p in selected]
    return dict(during=during, after=after)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--overlap", action="store_true")
    args = parser.parse_args()
    count = 1024
    if args.overlap:
        with TemporaryDirectory() as tmp:
            current, probes = fixture(Path(tmp), count)
            build(current, count, "trigram")
            print(json.dumps(overlap(current, probes)))
    else:
        for result in measure(count, repeats=3):
            print(json.dumps(result))
