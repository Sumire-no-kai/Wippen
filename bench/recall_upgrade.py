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

from bench.recall_queries import fixture, tokenizer
from wippen.core.memory_privacy import redact_memory
from wippen.core.messages import ToolCall
from wippen.core.saved_outputs import OutputStore
from wippen.core.tool_registry import ToolContext
from wippen.tools import recall_index as index
from wippen.tools.recall import Recall, fold
from wippen.tools.recall_past import search_past


def ask(current, probe):
    context = ToolContext(current.stem, 1, lambda: False, lambda *_: False, output_store=OutputStore(current))
    call = ToolCall("query", "recall", {"scope": "past", "query": probe.query})
    return Recall("all").invoke(call, context)


def lookup(current, probe, mode="character"):
    if mode == "trigram" and len(fold(probe.query)) < 3:
        result = search_past(current, fold(probe.query), None, scope="all", scrub=redact_memory)
    else:
        result = ask(current, probe)
    route = "scan"
    if "index candidates" in result:
        route = "partial" if "coverage may be partial" in result else "index"
    found = set(re.findall(r"Session (\w+), sequence (\d+)\n", result))
    if found - {(probe.session_id, str(probe.sequence))}:
        raise AssertionError("Unexpected reference")
    return route, bool(found)


def build(current, count):
    start = perf_counter()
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
    return dict(ms=round(elapsed, 2), bytes=(current.parent / index.INDEX_NAME).stat().st_size, passes=timings)


def restore_legacy_column(current):
    # The control uses the old table order and FTS tokenizer. Restore its
    # old column name before handing it to the unmodified recall tool.
    with closing(index._connect(current.parent)) as db:
        db.execute("ALTER TABLE sessions RENAME COLUMN character_revision TO revision")


def upgrade(current, count, probe):
    restore_legacy_column(current)
    calls, passes = [], []
    total = 0
    while total < count:
        start = perf_counter()
        result = ask(current, probe)
        calls.append(round((perf_counter() - start) * 1000, 2))
        refreshed = re.search(r"Refreshed (\d+) sessions", result)
        if not refreshed or not int(refreshed[1]):
            raise AssertionError("The upgrade did not advance")
        passes.append(int(refreshed[1]))
        total += passes[-1]
        if total < count and "Some logs are not yet indexed." not in result:
            raise AssertionError("An incomplete upgrade was not disclosed")
    start = perf_counter()
    complete = ask(current, probe)
    warm = round((perf_counter() - start) * 1000, 2)
    if "Refreshed 0 sessions" not in complete or "not yet indexed" in complete or probe.session_id not in complete:
        raise AssertionError("The complete index must find the same probe without rebuilding")
    return dict(ms=round(sum(calls), 2), bytes=(current.parent / index.INDEX_NAME).stat().st_size,
                passes=passes, calls_ms=calls, complete_ms=warm)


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
                with tokenizer(mode):
                    stats = upgrade(current, count, probes[0]) if mode == "upgrade" else build(current, count)
                    builds[mode].append(stats)
                    verified = []
                    for i, probe in enumerate(probes):
                        start = perf_counter()
                        route, hit = lookup(current, probe, mode)
                        times[mode, probe.kind].append((perf_counter() - start) * 1000)
                        expected = "scan" if mode == "trigram" and probe.kind == "short" else "index"
                        if route != expected:
                            raise AssertionError("Unexpected warm path")
                        if hit:
                            verified.append(i)
                    matches[mode].append(verified)
    for mode, runs in builds.items():
        latency = {}
        if mode == "upgrade":
            latency = dict(first_ms=median(r["calls_ms"][0] for r in runs),
                           complete_ms=median(r["complete_ms"] for r in runs))
        yield dict(mode=mode, sessions=count, runs=runs, median_ms=median(r["ms"] for r in runs), **latency,
                   median_bytes=median(r["bytes"] for r in runs), matched=matches[mode],
                   lookup_ms={kind: round(median(values), 2) for (name, kind), values in times.items()
                              if name == mode})


def overlap(current, probes):
    """Pause after one insertion. No sleep or assumption about disk speed."""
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
            with tokenizer("trigram"):
                build(current, count)
            restore_legacy_column(current)
            print(json.dumps(overlap(current, probes)))
    else:
        for result in measure(count, repeats=3):
            print(json.dumps(result))
