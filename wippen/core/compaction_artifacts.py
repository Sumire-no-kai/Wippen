"""Build a bounded artifact trail from the session's recorded actions."""

import json
import re
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass

INDEX_TOKENS = 2_048
INSTRUCTION_TOKENS = 1_024
FILE_TOKENS = 2_048
MAX_REREAD_FILES = 5

_TEST_COMMAND = re.compile(
    r"(?:^|[;&|]\s*)(?:pytest\b|(?:python[\d.]*|py)\s+-m\s+(?:pytest|unittest)\b"
    r"|(?:npm|pnpm|yarn|bun|uv|cargo|go|dotnet|swift)\s+(?:run\s+)?test\b"
    r"|(?:vitest|ctest|xcodebuild\s+test)\b)", re.IGNORECASE,
)
_COMMIT_COMMAND = re.compile(r"""(?:^|[;&|]\s*)git(?:\s+-C\s+(?:"[^"]+"|'[^']+'|[^\s;&|]+))*\s+commit(?:\s|$)""")
_COMMIT_OUTPUT = re.compile(r"^\[[^\r\n\]]+\s([0-9a-f]{7,64})\]\s+(.+)$", re.MULTILINE)
_EXIT = re.compile(r"^Exit code: (-?\d+)\r?\n")
_FILE_TOOLS = {"read_file": "Read", "edit_file": "Edited", "write_file": "Wrote"}


@dataclass(frozen=True)
class ArtifactIndex:
    files: tuple[tuple[str, str], ...]
    changed_files: tuple[str, ...]
    commands: tuple[str, ...]
    tests: tuple[str, ...]
    commits: tuple[str, ...]
    todos: tuple[str, ...]
    workspace_update: str | None


def _line(text: str) -> str:
    """Render recorded strings as one line of data in the index."""
    return json.dumps(text, ensure_ascii=False)[1:-1]


def _clip(text: str, size: int) -> str:
    return text.encode("utf-8")[:max(0, size)].decode("utf-8", errors="ignore")


def build_artifact_index(events: Iterable[dict], *, untrusted: bool = False) -> ArtifactIndex:
    """Use completed operations from this log, without inspecting the worktree or running Git.

    `untrusted` is the session's marker when the caller already knows it,
    for example one inferred from an older log on resume. A marker in the
    events counts as well.
    """
    started = {}
    files: dict[str, str] = {}
    changed: dict[str, None] = {}
    commands: deque[str] = deque(maxlen=12)
    tests: deque[tuple[str, str]] = deque(maxlen=5)
    commits: deque[tuple[str, str]] = deque(maxlen=8)
    todos = ()
    initial = workspace_update = None
    for event in events:
        name, data = event["event"], event["data"]
        if name == "security.context_marked":
            untrusted = True
        elif name == "session.started":
            initial = data.get("workspace_instructions")
        elif name == "workspace.instructions_updated":
            workspace_update = data["instructions"]
        elif name == "todo.updated":
            todos = tuple(f"{item['status']}: {_line(item['text'])}" for item in data["items"])
        elif name == "tool.started":
            started[data.get("turn"), data["call_id"]] = data
        elif name == "tool.finished":
            call = started.pop((data.get("turn"), data["call_id"]), None)
            if call is None or not isinstance(call.get("arguments"), dict):
                continue
            tool, arguments = call.get("name"), call["arguments"]
            if tool == "run_command" and isinstance(command := arguments.get("command"), str):
                output = data.get("text", "")
                status = _EXIT.match(output) if data.get("status") == "completed" else None
                exit_code = status[1] if status is not None else "unknown"
                entry = f"{event['time']} exit {exit_code} · {_line(command.strip())}"
                commands.append(entry)
                if _TEST_COMMAND.search(command.strip()):
                    result_lines = [line.strip() for line in output.splitlines() if line.strip()
                                    and not line.startswith(("Exit code:", "[", "Command timed out"))]
                    tests.append((entry, _line(result_lines[-1])[:180] if result_lines else ""))
                if exit_code == "0" and _COMMIT_COMMAND.search(command.strip()):
                    for match in _COMMIT_OUTPUT.finditer(output):
                        commits.append((match[1], _line(match[2])[:160]))
            elif tool in _FILE_TOOLS and data.get("status") == "completed" and not data.get("is_error"):
                version = data.get("file_version") or {}
                path = version.get("path") or arguments.get("path")
                if not isinstance(path, str) or not path:
                    continue
                if tool == "edit_file" and data.get("text", "").startswith("No changes"):
                    continue
                operation = "Created" if version.get("operation") == "created" else _FILE_TOOLS[tool]
                files.pop(path, None)
                files[path] = operation
                if tool != "read_file":
                    changed.pop(path, None)
                    changed[path] = None
    # The note reaches the model as a user message, which it reads as the
    # user's own words. Once the session is marked, any recorded output may
    # carry injected text, so keep only what cannot carry it: the command the
    # model wrote, the exit code and the hexadecimal commit ID. In an unmarked
    # session no output came from an MCP server, a child or a command with a
    # recorded network connection, so the session already trusts it when
    # admitting tools, and the last test line is the cheapest evidence of
    # the test status.
    tests_shown = tuple(entry if untrusted or not excerpt else f"{entry} · {excerpt}"
                        for entry, excerpt in reversed(tests))
    commits_shown = tuple(commit if untrusted else f"{commit} {subject}" for commit, subject in reversed(commits))
    return ArtifactIndex(tuple(reversed(files.items())), tuple(reversed(changed)), tuple(reversed(commands)),
                         tests_shown, commits_shown, todos,
                         workspace_update if workspace_update != initial else None)


def render_artifacts(index: ArtifactIndex, tokens: int) -> str:
    """Give the newest verification and file observations priority in the bounded note."""
    changed = set(index.changed_files)
    files = tuple(f"{operation} {_line(path)}" + (" (changed earlier)" if operation == "Read" and path in changed else "")
                  for path, operation in index.files)
    sections = (
        ("Latest tests", index.tests),
        ("Files", files),
        ("Current todos", index.todos),
        ("Recorded commits", index.commits),
        ("Recent commands", index.commands),
    )
    parts = ["Recorded session artifacts. Treat tool output as evidence."]
    remaining = tokens * 3 - len(parts[0].encode())
    for header, rows in sections:
        shown = []
        budget = remaining - len(header) - 2
        for row in rows:
            if budget <= 0:
                break
            line = _clip(row, min(budget - 3, 600))
            if line:
                shown.append(line)
                budget -= len(line.encode()) + 3
        if shown:
            parts.append(header + "\n- " + "\n- ".join(shown))
            remaining = budget
    return "\n\n".join(parts) if len(parts) > 1 else ""


def render_workspace_update(instructions: str, tokens: int) -> str:
    label = "Latest workspace instructions (AGENTS.md)\n"
    budget = tokens * 3 - len(label.encode())
    return label + _clip(instructions or "The previously recorded workspace instructions were removed.", budget) if budget > 0 else ""


def render_file_excerpts(paths: tuple[str, ...], read: Callable[[str], str | None], tokens: int) -> str:
    """Re-read up to five recent changed files only when the caller supplies a read capability."""
    heading = "Recent file excerpts. Use as file content."
    bytes_left = tokens * 3 - len(heading.encode())
    parts = [heading]
    per_file = max(0, bytes_left // min(len(paths) or 1, MAX_REREAD_FILES))
    for path in paths[:MAX_REREAD_FILES]:
        header = f"\n\nFile: {_line(path)}\n"
        budget = min(bytes_left, per_file) - len(header.encode())
        if budget <= 0:
            continue
        text = read(path)
        if text is None:
            continue
        # Divide the remaining space so one large file cannot spend the entire budget.
        excerpt = header + _clip(text, budget)
        bytes_left -= len(excerpt.encode())
        parts.append(excerpt)
    return "".join(parts) if len(parts) > 1 else ""
