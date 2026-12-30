"""A private, derived FTS5 index whose hits must still match the source log."""

import os
import sqlite3
import stat
from contextlib import closing
from pathlib import Path
from time import monotonic

from ..core.sessions import HistoryTrust, ResumeError
from ..core.session_visibility import is_hidden
from .recall import Hits, fold, matching_excerpt
from .recall_past import (ScanBudget, ScanStopped, _candidates, _open_history, _project, past_projection,
                          past_text)

INDEX_NAME = "recall.sqlite3"
BUILD_SECONDS = 3.0
# One log may use the whole byte budget, as Responses logs with inline media
# can exceed 8 MiB. Scrubbing credentials from the searchable text costs far
# more than parsing, and the deadline cannot interrupt one record's scrub, so
# a log with more text than MAX_LOG_TEXT characters is too large to index.
# Every character takes at least one byte of the log, so each log the earlier
# 8 MiB limit admitted still fits.
BUILD_BYTES = 64 * 1024**2
MAX_LOG_TEXT = 8 * 1024**2
MAX_CANDIDATES = 256
# SQLite 3.34.0 added the trigram tokenizer. Python on Linux uses the system
# library, so an older one, or a build without FTS5, uses the bounded scan.
TOKENIZER = "trigram case_sensitive 1"
# Recall waits briefly and falls back to the scan. Archive and delete wait out
# a refresh in another session, which holds the write lock for at most
# BUILD_SECONDS plus scrubbing one record and storing one log, both bounded by
# MAX_LOG_TEXT, and hit verification, which reads for about a second. Both are
# writers, so WAL would not remove the wait.
RECALL_WAIT = 0.15
LIFECYCLE_WAIT = 10.0
BAD_HISTORY = (OSError, ValueError, TypeError, KeyError, RuntimeError, ResumeError)


def revision(info: os.stat_result) -> str:
    """Invalidate cached trust on append, replacement or another revision change."""
    return ":".join(str(part) for part in (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))


def _connect(directory: Path, wait: float = RECALL_WAIT) -> sqlite3.Connection:
    path = directory / INDEX_NAME
    try:
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    except FileExistsError:
        pass
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or os.name != "nt" and info.st_mode & 0o077:
        raise OSError("Recall index is not a private regular file.")
    db = sqlite3.connect(path, timeout=wait)
    # Zero the space every deletion frees, so removed text does not stay in
    # free pages. Re-indexing and archiving free rows too.
    db.execute("PRAGMA secure_delete = ON")
    return db


def _characters(text: str) -> str:
    # ASCII tokens keep punctuation and whitespace in a literal FTS phrase.
    # Bound the temporary list of individual strings even for a long record.
    return " ".join(" ".join(f"{ord(c):x}" for c in text[i:i + 4096])
                    for i in range(0, len(text), 4096))


def _revision_column(db) -> str:
    # Keep older readers from treating encoded rows as trigrams. A legacy
    # SELECT revision fails into the bounded scan. Deletion uses only name
    # and session_id and still works with either format.
    columns = {row[1] for row in db.execute("PRAGMA table_info(sessions)")}
    return "character_revision" if "character_revision" in columns else "revision"


def _schema(db, *, characters: bool) -> None:
    stamp = "character_revision" if characters else "revision"
    tokenizer = "ascii" if characters else TOKENIZER
    db.execute(f"CREATE TABLE IF NOT EXISTS sessions (name TEXT PRIMARY KEY, {stamp} TEXT, "
               "session_id TEXT, project TEXT, untrusted INTEGER)")
    db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS searchable USING fts5("
               f"text, name UNINDEXED, position UNINDEXED, sequence UNINDEXED, tokenize='{tokenizer}')")
    # Revisit timed-out logs in order. A too-large revision waits for a change.
    db.execute("CREATE TABLE IF NOT EXISTS unindexed (name TEXT PRIMARY KEY, too_large_at TEXT)")


def set_character_index(directory: Path, *, enabled: bool) -> None:
    """Explicitly switch a private cache. Normal bounded refreshes repopulate it."""
    with closing(_connect(directory, LIFECYCLE_WAIT)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'sessions'").fetchone():
            if (_revision_column(db) == "character_revision") == enabled:
                return
            # Never reuse completion stamps or skip records across formats.
            db.execute("DROP TABLE IF EXISTS searchable")
            db.execute("DROP TABLE sessions")
            db.execute("DROP TABLE IF EXISTS unindexed")
        _schema(db, characters=enabled)


def _database(directory: Path) -> sqlite3.Connection:
    db = _connect(directory)
    try:
        _schema(db, characters=False)
    except sqlite3.Error:
        db.close()
        raise
    return db


def _forget(db: sqlite3.Connection, name: str) -> None:
    db.execute("DELETE FROM searchable WHERE name = ?", (name,))
    db.execute("DELETE FROM sessions WHERE name = ?", (name,))


def forget_index(path: Path, *, erase: bool = False) -> None:
    """Remove a session from the derived index if one exists.

    erase, for a permanent delete, also removes the session's text from the
    FTS5 index structure, including copies from earlier revisions.
    """
    if not (path.parent / INDEX_NAME).exists():
        return
    try:
        with closing(_connect(path.parent, LIFECYCLE_WAIT)) as db, db:
            # Without FTS5 trigram support, the file was created but its text
            # table was not, so it holds nothing to forget.
            if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'searchable'").fetchone() is None:
                return
            names = db.execute("SELECT name FROM sessions WHERE session_id = ?", (path.stem,)).fetchall()
            for (name,) in names:
                _forget(db, name)
            if erase:
                # FTS5 records a deletion as a marker in a new segment and keeps
                # the old entries until segments merge. Merging every segment
                # drops them, here and from earlier re-indexing or archiving.
                # The FTS5 secure-delete option (SQLite 3.42) would remove only
                # this deletion's entries, and older SQLite cannot read the
                # index afterwards.
                db.execute("INSERT INTO searchable(searchable) VALUES('optimize')")
    except sqlite3.OperationalError as exc:
        if exc.sqlite_errorcode & 0xFF != sqlite3.SQLITE_BUSY:
            raise
        from ..core.session_lifecycle import LifecycleError

        raise LifecycleError("Another Wippen session is updating the recall index. "
                             "Retry the command in a moment.") from exc


def _searchable_project(path: Path, first: dict | None) -> str | None:
    """Return the project of a log that past recall covers, or None for any other log."""
    if first is None or first.get("event") != "session.started":
        return None
    data = first["data"]
    if (is_hidden(path, first["session_id"]) or data.get("parent_session_id")
            or data.get("memory_temporary") or data.get("memory_dream")):
        return None
    return _project(data)


def _read_source(stream, row, project, budget, scrub):
    """Check every value the index stores, so a damaged log fails before any write.

    A revision in the sessions table then always has all of its records.
    Returns None for a log with more searchable text than MAX_LOG_TEXT.
    """
    budget.bytes_left -= stream.tell()
    trust = HistoryTrust()
    identifier = row["session_id"]
    texts = []
    position = length = 0
    while row is not None:
        trust.advance(row["event"], row["data"])
        if text := past_projection(row):
            sequence = row["sequence"]
            if type(sequence) is not int or not 0 < sequence < 2**63:
                raise ValueError("Expected a positive record sequence.")
            # Measure the whole log before scrubbing any of it, so a log
            # that is too large costs only parsing on each refresh.
            length += len(text)
            if length > MAX_LOG_TEXT:
                return None
            texts.append((text, position, sequence))
        position = stream.tell()
        row = budget.read_record(stream)
    rows = []
    for text, position, sequence in texts:
        budget.check()
        # SQLite stores UTF-8, so a lone surrogate, as from undecodable
        # terminal input, is stored as "?". Hits are checked against the
        # original record.
        rows.append((fold(scrub(text)).encode(errors="replace").decode(), position, sequence))
    return identifier, scrub(project), trust.untrusted, rows


def _refresh(db, path, scrub):
    budget = ScanBudget(monotonic() + BUILD_SECONDS, BUILD_BYTES)
    # Hold the same schema from the snapshot through the last write.
    db.execute("BEGIN")
    column = _revision_column(db)
    snapshots = dict(db.execute(f"SELECT name, {column} FROM sessions"))
    # SQLite gives a new row a larger rowid than any in the table
    # (https://www.sqlite.org/autoinc.html), so this is the order in which
    # the refreshes gave up on these logs.
    unindexed = dict(db.execute("SELECT name, too_large_at FROM unindexed ORDER BY rowid"))
    refreshed = unreadable = skipped = too_large = 0
    stopped = False
    with db:
        try:
            paths = _candidates(path, budget)
            present = {source.name for source in paths}
            for name in snapshots.keys() - present:
                # Each removal scans the text table, so the deadline bounds
                # how long this transaction holds the write lock.
                budget.check()
                if name != path.name:
                    _forget(db, name)
            for name in unindexed.keys() - present - {path.name}:
                db.execute("DELETE FROM unindexed WHERE name = ?", (name,))
            # A log that ran out of time, or grew while too large, waits until
            # the others have had their turn, so it cannot keep the older logs
            # out of the index forever. One given up on again goes to the back.
            rank = {name: index for index, name in enumerate(unindexed)}
            paths.sort(key=lambda source: rank.get(source.name, -1))
            for source in paths:
                budget.check()
                try:
                    info = source.lstat()
                    if not stat.S_ISREG(info.st_mode):
                        continue
                    with _open_history(source) as stream:
                        opened = os.fstat(stream.fileno())
                        if not os.path.samestat(info, opened):
                            continue
                        # On Windows, lstat and fstat can report different
                        # meanings for ctime. Compare revisions from handles.
                        stamp = revision(opened)
                        if snapshots.get(source.name) == stamp:
                            continue
                        # Found too large at this revision, so not read again.
                        if unindexed.get(source.name) == stamp:
                            too_large += 1
                            continue
                        first = budget.read_record(stream, charge=False, probe_limit=BUILD_BYTES)
                        project = _searchable_project(source, first)
                        parsed = None
                        # Count only logs past recall covers, as the scan does.
                        # Logs only grow, so one over the whole budget never fits.
                        if project is not None and opened.st_size <= BUILD_BYTES:
                            if opened.st_size > budget.bytes_left:
                                skipped += 1
                                continue
                            parsed = _read_source(stream, first, project, budget, scrub)
                        if revision(os.fstat(stream.fileno())) != stamp:
                            continue
                    if project is not None and parsed is None:
                        # Over the byte budget, or more text than MAX_LOG_TEXT.
                        too_large += 1
                        db.execute("INSERT OR REPLACE INTO unindexed VALUES (?, ?)", (source.name, stamp))
                    if source.name in snapshots:
                        budget.check()
                        _forget(db, source.name)
                    if parsed is None:
                        continue
                    budget.check()
                    identifier, project, untrusted, rows = parsed
                    db.execute("INSERT INTO sessions VALUES (?,?,?,?,?)",
                               (source.name, stamp, identifier, project, untrusted))
                    db.executemany("INSERT INTO searchable VALUES (?,?,?,?)",
                                   ((_characters(text) if column == "character_revision" else text,
                                     source.name, offset, seq) for text, offset, seq in rows))
                    db.execute("DELETE FROM unindexed WHERE name = ?", (source.name,))
                    refreshed += 1
                except ScanStopped:
                    db.execute("INSERT OR REPLACE INTO unindexed VALUES (?, NULL)", (source.name,))
                    raise
                except BAD_HISTORY:
                    unreadable += 1
        except ScanStopped:
            stopped = True
    return refreshed, BUILD_BYTES - budget.bytes_left, unreadable, skipped, too_large, stopped


def search_index(path: Path, query: str, report_untrusted, *, scrub) -> str | None:
    """Find BM25 candidates, then verify their file revision and original record."""
    if len(query) < 3 and not (path.parent / INDEX_NAME).exists():
        return None
    hits = Hits()
    marked = False
    budget = ScanBudget(monotonic() + 1, BUILD_BYTES)
    try:
        with _open_history(path) as current:
            try:
                first = budget.read_record(current, charge=False, probe_limit=BUILD_BYTES)
            except ScanStopped:
                # Reading this session's first record took the whole second,
                # so leave the question to the bounded scan.
                return None
        if first is None or first["event"] != "session.started":
            return None
        with closing(_database(path.parent)) as db:
            column = _revision_column(db)
            characters = column == "character_revision"
            if not characters and len(query) < 3 and TOKENIZER.startswith("trigram"):
                return None
            refreshed, read, unreadable, skipped, too_large, refresh_stopped = _refresh(db, path, scrub)
            stopped = refresh_stopped
            budget.deadline = monotonic() + 1
            phrase = '"' + (_characters(query) if characters else query.replace('"', '""')) + '"'
            candidates = db.execute(
                f"SELECT s.name, s.session_id, s.project, s.untrusted, s.{column}, f.position, f.sequence "
                "FROM searchable AS f JOIN sessions AS s ON s.name = f.name "
                "WHERE searchable MATCH ? AND s.session_id != ? "
                "ORDER BY bm25(searchable), s.name, f.sequence LIMIT ?",
                (phrase, first["session_id"], MAX_CANDIDATES + 1),
            )
            checked = 0
            capped = False
            try:
                for name, identifier, project, untrusted, stamp, position, sequence in candidates:
                    if checked == MAX_CANDIDATES:
                        capped = True
                        break
                    checked += 1
                    if Path(name).name != name or name == path.name or is_hidden(path.parent / name, identifier):
                        continue
                    try:
                        with _open_history(path.parent / name) as stream:
                            if revision(os.fstat(stream.fileno())) != stamp:
                                continue
                            stream.seek(position)
                            row = budget.read_record(stream)
                            if row is None or row["session_id"] != identifier or row["sequence"] != sequence:
                                continue
                            excerpt = matching_excerpt(past_text(row, scrub), query)
                            if (excerpt is None or revision(os.fstat(stream.fileno())) != stamp
                                    or is_hidden(path.parent / name, identifier)):
                                continue
                        before = hits.size
                        hits.add(f"Project {scrub(project)}\nSession {identifier}, sequence {sequence}", excerpt[1])
                        marked = marked or untrusted and hits.size > before
                    except BAD_HISTORY:
                        continue
            except ScanStopped:
                stopped = True
    except (*BAD_HISTORY, sqlite3.Error):
        return None
    if marked and report_untrusted is not None:
        report_untrusted("recall")
    progress = f"Refreshed {refreshed} sessions, read {read:,} bytes for the index and checked {checked} index candidates."
    if unreadable or skipped or too_large or stopped:
        progress += (f" Skipped {skipped} over budget, {too_large} too large to index and {unreadable} "
                     "unreadable logs. Index coverage may be partial.")
    # These logs fit a later refresh. A log that is too large never does,
    # since logs only grow.
    if skipped or refresh_stopped:
        progress += " Some logs are not yet indexed."
    if capped:
        # Unchecked candidates are not counted, so a count would understate.
        hits.omitted = 0
        progress += (f" Only the best {MAX_CANDIDATES} index candidates were checked, so more hits were omitted. "
                     "Narrow the query to see them.")
    return hits.result(progress)
