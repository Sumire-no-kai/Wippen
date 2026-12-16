"""Load personal rules and turn restrictions into ordinary permission rules."""

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from ..safety.policy import PATH_ACTIONS, PermissionPolicy, Rule

ITEM_LIMIT = 1_000
SESSION_LIMIT = 10_000
FILE_SCOPES = ("all", "project")
SCOPE_NAMES = {"all": "All projects", "project": "This project, me only", "chat": "This conversation"}
_ACTION = re.compile(r"[A-Za-z0-9_-]+")


class RuleError(ValueError):
    """A rules operation failed with a message suitable for the user."""


def project_identity(start: Path) -> Path:
    """Use the common Git directory so separate worktrees share personal rules.

    The identity also selects the past sessions that recall may search, so a
    `.git` file shares its Git directory's identity only when that directory
    links back to it, as Git records for linked worktrees and submodules. A
    Git directory that records no work tree, as `git init --separate-git-dir`
    makes, gives the work tree its own identity, which borrows nothing from
    another repository. A missing target, or one that belongs to another work
    tree, fails closed, since a worktree or submodule whose link broke would
    otherwise lose its repository's restrictions without notice.
    """
    start = start.resolve()
    for directory in (start, *start.parents):
        marker = directory / ".git"
        if marker.is_dir():
            # Git writes commondir only into a linked worktree's directory,
            # so here it could only point this work tree at another repository.
            if (marker / "commondir").exists():
                raise RuleError(f"{marker} contains a commondir file, which Git writes only for linked worktrees.")
            return marker.resolve()
        if marker.is_file():
            return _linked_identity(marker)
    return start


def _linked_identity(marker: Path) -> Path:
    line = _pointer(marker, "Git directory pointer")
    if not line.startswith("gitdir: ") or not line[8:]:
        raise RuleError(f"Invalid Git directory pointer in {marker}.")
    gitdir = (marker.parent / line[8:]).resolve()
    if not gitdir.is_dir():
        raise RuleError(f"{marker} names a missing Git directory, {gitdir}.")
    unlinked = RuleError(f"{marker} names {gitdir}, which does not link back to it.")
    if (gitdir / "commondir").is_file():
        # Git keeps a linked worktree's directory in <common>/worktrees and
        # records the worktree's .git file in it, relative to that directory
        # when worktree.useRelativePaths is set.
        common = (gitdir / _pointer(gitdir / "commondir", "common Git directory pointer")).resolve()
        link = gitdir / "gitdir"
        if (gitdir.parent != common / "worktrees" or not link.is_file()
                or (gitdir / _pointer(link, "worktree link")).resolve() != marker.resolve()):
            raise unlinked
        return common
    # A submodule's Git directory records its work tree in core.worktree.
    worktree = _core_worktree(gitdir / "config")
    if worktree is None:
        # A main Git directory kept apart from its work tree records no work
        # tree, so any number of pointers could name it. Each gets its own
        # directory instead of the Git directory's identity.
        return marker.parent
    if (gitdir / worktree).resolve() != marker.parent:
        raise unlinked
    return gitdir


def _pointer(path: Path, label: str) -> str:
    """Read a one-line Git pointer file.

    A decoding error is a ValueError the CLI does not report, so it would
    end startup with a traceback instead of naming the file.
    """
    try:
        value = path.read_text(encoding="utf-8").strip()
    except UnicodeDecodeError as exc:
        raise RuleError(f"Invalid {label} in {path}.") from exc
    if not value or "\n" in value:
        raise RuleError(f"Invalid {label} in {path}.")
    return value


def _core_worktree(config: Path) -> str | None:
    """Read the plain `worktree = PATH` line Git writes in a submodule's [core] section.

    Any other spelling reads as absent, which gives the work tree its own
    identity and so still never selects another work tree's.
    """
    try:
        lines = config.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return None
    except UnicodeDecodeError as exc:
        raise RuleError(f"Invalid Git configuration in {config}.") from exc
    section = worktree = None
    for line in map(str.strip, lines):
        if line.startswith("["):
            section = line[1:].split("]", 1)[0].strip().lower()
        elif section == "core":
            key, separator, value = line.partition("=")
            if separator and key.strip().lower() == "worktree":
                value = value.strip()
                worktree = value[1:-1] if len(value) > 1 and value[0] == value[-1] == '"' else value
    return worktree or None


@dataclass(frozen=True)
class Item:
    """A validated item with its original fields for a lossless file update."""

    record: dict

    @property
    def id(self) -> str:
        return self.record["id"]

    @property
    def text(self) -> str:
        return self.record["text"] if self.record["kind"] == "instruction" else ""

    @classmethod
    def parse(cls, record: object) -> "Item":
        if (not isinstance(record, dict) or not isinstance(record.get("id"), str)
                or not re.fullmatch(r"[A-Za-z0-9_-]+", record["id"])
                or not isinstance(record.get("added_at"), str)):
            raise RuleError("Each rule item needs an ID and an added_at timestamp.")
        try:
            datetime.fromisoformat(record["added_at"])
        except ValueError as exc:
            raise RuleError("Invalid rule timestamp.") from exc
        item = cls(record)
        if record.get("kind") == "instruction":
            if not isinstance(record.get("text"), str) or not item.text.strip():
                raise RuleError("An instruction needs text.")
        elif record.get("kind") == "restriction":
            rule = record.get("rule")
            if (not isinstance(rule, dict) or not isinstance(rule.get("action"), str)
                    or not _ACTION.fullmatch(rule["action"]) or rule.get("effect") not in ("ask", "deny")):
                raise RuleError("A restriction needs an action and an ask or deny effect.")
            if "resource" in rule and (
                rule["action"] not in PATH_ACTIONS or not isinstance(rule["resource"], str)
                or not rule["resource"].strip() or "\0" in rule["resource"]
            ):
                raise RuleError("A restriction resource must name a path for a file tool or shell working directory.")
        else:
            raise RuleError("A rule item must be an instruction or restriction.")
        return item

    def restriction(self, workdir: Path) -> Rule | None:
        if self.record["kind"] != "restriction":
            return None
        rule = self.record["rule"]
        resource = rule.get("resource")
        return Rule(rule["action"], rule["effect"], (workdir / Path(resource).expanduser()).resolve() if resource else None)


def instruction_size(items: tuple[Item, ...]) -> int:
    return sum(len(item.text) for item in items)


def cap_excess(items: tuple[Item, ...]) -> str | None:
    """Describe how a set of items exceeds the caps, or return None when it fits."""
    longer = [item.id for item in items if len(item.text) > ITEM_LIMIT]
    if not longer and instruction_size(items) <= SESSION_LIMIT:
        return None
    detail = f" Longer than that: {', '.join(longer)}." if longer else ""
    return (f"Instructions total {instruction_size(items):,}/{SESSION_LIMIT:,} characters "
            f"with a limit of {ITEM_LIMIT:,} characters per instruction.{detail}")


def check_caps(items: tuple[Item, ...]) -> None:
    """Refuse a new instruction unless the complete set it joins fits the caps."""
    if (excess := cap_excess(items)) is not None:
        raise RuleError(excess)


def _object(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise RuleError("Duplicate JSON fields.")
    return result


@dataclass(frozen=True)
class RuleFile:
    path: Path
    data: dict
    items: tuple[Item, ...]
    digest: str | None

    @classmethod
    def load(cls, path: Path) -> "RuleFile":
        try:
            try:
                raw = path.read_bytes()
            except FileNotFoundError:
                return cls(path, {}, (), None)
            data = json.loads(raw, object_pairs_hook=_object)
            if not isinstance(data, dict) or not isinstance(data.get("items"), list):
                raise RuleError("Expected an object containing an items list.")
            items = tuple(Item.parse(row) for row in data["items"])
            return cls(path, data, items, hashlib.sha256(raw).hexdigest())
        except (OSError, ValueError, KeyError) as exc:
            raise RuleError(f"Cannot load rules from {path}: {exc}") from exc

    def write(self, items: tuple[Item, ...], *, project: Path | None = None) -> "RuleFile":
        """Publish a private replacement while preserving fields from this file."""
        data = self.data | {"items": [item.record for item in items]}
        if project is not None:
            data["project"] = str(project)
        raw = (json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
        missing = []
        for directory in self.path.parents:
            if directory.exists():
                break
            missing.append(directory)
        for directory in reversed(missing):
            directory.mkdir(mode=0o700, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="wb", dir=self.path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
                stream.close()
                temporary.replace(self.path)
            finally:
                temporary.unlink(missing_ok=True)
        return RuleFile(self.path, data, items, hashlib.sha256(raw).hexdigest())

    def record(self) -> dict:
        return {"ids": [item.id for item in self.items], "digest": self.digest}


@dataclass(frozen=True)
class FileRules:
    all: RuleFile
    project: RuleFile

    @classmethod
    def load(cls, config: Path, workdir: Path) -> "FileRules":
        identity = project_identity(workdir)
        key = hashlib.sha256(os.fsencode(os.path.normcase(identity))).hexdigest()
        files = cls(RuleFile.load(config / "rules.json"), RuleFile.load(config / "projects" / key / "rules.json"))
        if len({item.id for item in files.items}) != len(files.items):
            raise RuleError(f"Duplicate rule ID in {files.all.path} or {files.project.path}.")
        return files

    @property
    def items(self) -> tuple[Item, ...]:
        return self.all.items + self.project.items

    def record(self) -> dict:
        return {scope: getattr(self, scope).record() for scope in FILE_SCOPES}

    def change_fields(self) -> dict:
        """Fields of a rules.changed record, with the instruction text a later compaction restates."""
        instructions = {scope: [item.record for item in getattr(self, scope).items if item.text]
                        for scope in FILE_SCOPES}
        return {"rules": self.record(), "file_instructions": instructions}

    def prompt(self) -> str:
        sections = []
        for scope in FILE_SCOPES:
            lines = [f"- [{item.id}] {item.text}" for item in getattr(self, scope).items if item.text]
            if lines:
                sections.append(f"{SCOPE_NAMES[scope]}:\n" + "\n".join(lines))
        return "\n\nPersonal rules\n" + "\n\n".join(sections) if sections else ""

    def policy(self, base: PermissionPolicy, workdir: Path) -> PermissionPolicy:
        restrictions = tuple(rule for item in self.items if (rule := item.restriction(workdir)) is not None)
        return PermissionPolicy(base.mode, base.rules + restrictions)

    def change_message(self, previous: dict | None) -> str | None:
        """Compare the last applied files so an unchanged resume appends nothing."""
        if previous is None and not self.items:
            return None
        if previous is not None and all(previous.get(scope, {}).get("digest") == getattr(self, scope).digest
                                        for scope in FILE_SCOPES):
            return None
        current = self.prompt() or "\n\nThere are no active personal instructions in the files."
        return "Personal rule files have changed. Use the current rules below going forward." + current


def chat_items(records: list) -> tuple[Item, ...]:
    """Decode a complete snapshot so an interrupted edit needs no special replay."""
    items = tuple(Item.parse(record) for record in records)
    if len({item.id for item in items}) != len(items):
        raise RuleError("Duplicate conversation rule ID.")
    return items


def chat_instructions(items: tuple[Item, ...]) -> str:
    lines = [f"- [{item.id}] {item.text}" for item in items if item.text]
    return "Active conversation rules:\n" + "\n".join(lines) if lines else ""


def restated_rules(events: Iterable[dict]) -> str:
    """Restate from the log the rules that a compaction summary could drop.

    The system prompt keeps the file instructions loaded at session start,
    and every later change is an ordinary message that a summary can lose.
    The note carries active chat instructions and replaces the instructions
    for file scopes whose content changed. Removed IDs are included so that
    stale copies in the prompt or summary stop applying.
    """
    original: dict = {}
    files: dict = {}
    seen: dict[str, None] = {}
    active: set[str] = set()
    chat: list = []
    instructions: dict = {}
    before_input: dict[int, tuple] = {}
    for event in events:
        name, data = event["event"], event["data"]
        if name == "user.message":
            before_input[event["sequence"]] = (chat, files, active, instructions)
        elif name == "conversation.rewound":
            # Replay restores the rules of the selected boundary. The REPL then
            # records any difference between the current files and that state.
            chat, files, active, instructions = before_input[data["input_sequence"]]
        if name not in ("session.started", "rules.changed"):
            continue
        if "chat_rules" in data:
            chat = data["chat_rules"]
            seen.update(dict.fromkeys(record["id"] for record in chat))
        if isinstance(snapshot := data.get("rules"), dict):
            files = snapshot
            active = {identifier for scope in FILE_SCOPES for identifier in snapshot.get(scope, {}).get("ids", ())}
            seen.update(dict.fromkeys(active))
            if name == "session.started":
                original = files
        if name == "rules.changed":
            instructions = data.get("file_instructions") or {}
        else:  # session.started: what a rewind to the task restores.
            before_input[1] = (chat, files, active, instructions)
    current = chat_items(chat)
    sections = []
    for scope in FILE_SCOPES:
        if scope in instructions and files.get(scope) != original.get(scope):
            items = tuple(map(Item.parse, instructions[scope]))
            lines = "\n".join(f"- [{item.id}] {item.text}" for item in items)
            sections.append(f"{SCOPE_NAMES[scope]}:\n" + (lines or "(No active instructions.)"))
    parts = [chat_instructions(current)]
    if sections:
        parts.append("Current personal rules for changed scopes. These replace the previous instructions for "
                     "those scopes, including any in the system prompt:\n" + "\n\n".join(sections))
    kept = active | {item.id for item in current}
    if removed := [identifier for identifier in seen if identifier not in kept]:
        listed = ", ".join(f"[{identifier}]" for identifier in removed)
        parts.append("Personal rules removed since this session started no longer apply, even where the system "
                     f"prompt or earlier messages show them: {listed}.")
    return "\n\n".join(part for part in parts if part)


class SessionRules:
    """The active rules for one session, backed by personal files and its log."""

    def __init__(self, config: Path, workdir: Path, base: PermissionPolicy):
        self.config = config
        self.workdir = workdir
        self.base = base
        self.reload()

    def reload(self, chat: tuple[Item, ...] = ()) -> None:
        self.set_items(FileRules.load(self.config, self.workdir), chat)

    def check(self, chat: tuple[Item, ...]) -> None:
        """Validate a session's conversation items beside the current files without applying them."""
        self.validated_policy(FileRules.load(self.config, self.workdir), chat)

    def set_items(self, files: FileRules, chat: tuple[Item, ...]) -> None:
        self.policy = self.validated_policy(files, chat)
        self.files, self.chat = files, chat

    def validated_policy(self, files: FileRules, chat: tuple[Item, ...]) -> PermissionPolicy:
        if len({item.id for item in files.items + chat}) != len(files.items) + len(chat):
            raise RuleError("A file rule and a conversation rule have the same ID.")
        base = files.policy(self.base, self.workdir)
        restrictions = tuple(rule for item in chat if (rule := item.restriction(self.workdir)) is not None)
        return PermissionPolicy(base.mode, base.rules + restrictions)

    def by_scope(self) -> tuple[tuple[str, tuple[Item, ...]], ...]:
        return (("all", self.files.all.items), ("project", self.files.project.items), ("chat", self.chat))

    def totals(self) -> str:
        items = self.files.items + self.chat
        return f"{len(items)} rules · {instruction_size(items):,}/{SESSION_LIMIT:,} instruction characters"

    def cap_warning(self) -> str | None:
        """Explain a set over the caps, which loads in full but admits no new instruction.

        The files hold only the user's own text, so refusing to start would
        only lock them out of the project. Restrictions are not counted and
        protect the user, so they stay available, as do removals.
        """
        excess = cap_excess(self.files.items + self.chat)
        if excess is None:
            return None
        return (f"Personal rules are over the limit. {excess} All of them are loaded, but no instruction can be "
                "added until /rules remove ID brings them within it.")
