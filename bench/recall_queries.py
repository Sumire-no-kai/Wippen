"""Compare literal cross-project retrieval paths on synthetic session logs."""

from collections import Counter, defaultdict
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import re
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

from bench.retrieval.fixtures import Question, make_logs
from wippen.core.memory_privacy import redact_memory
from wippen.core.session_visibility import archive_marker
from wippen.tools import recall_index as index
from wippen.tools.recall import fold
from wippen.tools.recall_past import search_past

KINDS = ("short", "filename", "version", "mixed")
TERMS = ("\u7d22\u5f15", "\u6e05\u5355", "\u89e3\u6790", "\u5f52\u6863")
MODES = ("trigram", "scan", "word", "character")


def fixture(directory, count):
    current, _ = make_logs(directory, count)
    probes = []
    for i, (term, age) in enumerate(zip(TERMS, (0, count // 3, 2 * count // 3, count - 1))):
        path = directory / f"{age + 1:032x}.jsonl"
        stamp = path.stat().st_mtime_ns
        sequence = len(path.read_bytes().splitlines())
        suffix = f"table_{i}.json"
        version = f"2.{i}.98"
        mixed = f"db{i}\u53d8\u66f4"
        samples = (
            ("\u6267\u884c" + term + "\u4efb\u52a1", term),
            (f"Read ./tmp/{'my' if i % 2 else ''}{suffix}", suffix),
            (f"Require {'v' if i % 2 else ''}{version}", version),
            (f"Review {mixed}{'log' if i % 2 else ''}", mixed),
        )
        with path.open("a", encoding="utf-8") as stream:
            for kind, (text, query) in zip(KINDS, samples):
                sequence += 1
                row = dict(event="user.message", data=dict(text=text), sequence=sequence,
                           session_id=path.stem, version=4, time="2026-11-15T00:00:00+00:00")
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")
                probes.append(Question(query, path.stem, sequence, age, kind))
        os.utime(path, ns=(stamp, stamp))
    return current, probes


@contextmanager
def tokenizer(mode):
    """Only the synthetic controls use plain text. Keep them out of the package."""
    if mode not in ("trigram", "word"):
        yield
        return

    def baseline(db):
        # Use the legacy column order. Keep the revision alias expected by
        # today's refresh until the benchmark hands the database to an upgrade.
        db.execute("CREATE TABLE sessions (name TEXT PRIMARY KEY, character_revision TEXT, "
                   "session_id TEXT, project TEXT, untrusted INTEGER)")
        tokens = "trigram case_sensitive 1" if mode == "trigram" else "unicode61"
        db.execute("CREATE VIRTUAL TABLE searchable USING fts5("
                   f"text, name UNINDEXED, position UNINDEXED, sequence UNINDEXED, tokenize='{tokens}')")
        db.execute("CREATE TABLE unindexed (name TEXT PRIMARY KEY, too_large_at TEXT)")

    with patch.object(index, "_schema", baseline), patch.object(index, "_characters", lambda text: text):
        yield


def search(path, mode, query):
    query = fold(query)
    if mode == "scan" or mode == "trigram" and len(query) < 3:
        result = search_past(path, query, None, scope="all")
    else:
        result = index.search_index(path, query, None, scrub=redact_memory)
        if result is None or "coverage may be partial" in result:
            raise RuntimeError("Expected a complete, supported FTS5 index.")
    return set(re.findall(r"Session (\w+), sequence (\d+)\n", result))


def measure(mode, count=260, repeats=3):
    times = defaultdict(list)
    hits = Counter()
    builds, sizes, passes, hit_sets = [], [], [], []
    with TemporaryDirectory() as directory, tokenizer(mode):
        root = Path(directory)
        current, probes = fixture(root, count)
        for _ in range(repeats):
            if mode != "scan":
                database = root / index.INDEX_NAME
                database.unlink(missing_ok=True)
                start = perf_counter()
                with closing(index._database(root)) as db:
                    total = rounds = 0
                    while total < count:
                        indexed, _, unreadable, skipped, large, stopped = index._refresh(db, current, redact_memory)
                        rounds += 1
                        total += indexed
                        if unreadable or skipped or large or not indexed or (total < count and not stopped):
                            raise RuntimeError("Incomplete rebuild")
                builds.append((perf_counter() - start) * 1_000)
                passes.append(rounds)
                sizes.append(database.stat().st_size)
            verified = set()
            for probe in probes:
                start = perf_counter()
                found = search(current, mode, probe.query)
                times[probe.kind].append((perf_counter() - start) * 1_000)
                if found - {(probe.session_id, str(probe.sequence))}:
                    raise AssertionError("Unexpected reference")
                hits[probe.kind] += bool(found)
                if found:
                    verified.add(probe)
            hit_sets.append(verified)
        # The newest session should fit even when older sources exceed the scan budget.
        for probe, archive in ((probes[1], False), (probes[2], True)):
            path = root / (probe.session_id + ".jsonl")
            if not search(current, mode, probe.query):
                raise AssertionError("No positive control for source check")
            if archive:
                marker = archive_marker(path)
                marker.parent.mkdir(exist_ok=True)
                marker.touch()
            else:
                # Keep the changed log inside the scan budget, even on clocks before the fixture date.
                stamp = path.stat().st_mtime_ns
                path.write_text(path.read_text(encoding="utf-8").replace(probe.query, "gone"), encoding="utf-8")
                os.utime(path, ns=(stamp, stamp))
            if search(current, mode, probe.query):
                raise AssertionError("A stale or hidden source matched")
    return dict(mode=mode, sessions=count, repeats=repeats, hits=hits,
                passes=passes, stable=all(group == hit_sets[0] for group in hit_sets),
                median_ms={kind: round(median(group), 2) for kind, group in times.items()},
                rebuild_ms=round(median(builds), 2) if builds else None, bytes=median(sizes) if sizes else 0)


if __name__ == "__main__":
    for candidate in MODES:
        print(json.dumps(measure(candidate)), flush=True)
