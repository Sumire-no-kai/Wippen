"""Discover local extension metadata and load content only on demand."""

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from ..core.file_versions import FileTracking
from ..core.tool_registry import Tool, ToolDefinition, ToolError
from ..safety.policy import Resource
from .file_tools import record_read_version
from .workspace import TEXT_LIMIT, ReadError, is_environment_path, open_text, read_text

_SKILL_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_COMMAND_NAME = re.compile(r"[A-Za-z0-9_-]+")
_RESOURCE_PREFIX = "skill:"


class ExtensionError(ValueError):
    """Configured extension content cannot be safely used."""


def _within(path: Path, root: Path) -> Path:
    """Resolve links within the selected extension directory."""
    try:
        target = path.resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ExtensionError("Extension file cannot be opened.") from exc
    if not target.is_relative_to(root):
        raise ExtensionError("Extension path is outside its configured directory.")
    if is_environment_path(path) or is_environment_path(target):
        raise ExtensionError("Environment files are private.")
    return target


def _children(directory: Path) -> tuple[Path, ...]:
    """List one discovery root in deterministic order, treating missing roots as empty."""
    try:
        return tuple(sorted(directory.iterdir()))
    except (FileNotFoundError, NotADirectoryError):
        return ()


def _frontmatter(path: Path) -> tuple[str, int]:
    """Read YAML lines and count their decoded characters without loading the body."""
    lines = []
    try:
        with open_text(path) as stream:
            start = stream.readline(TEXT_LIMIT + 1)
            if start.rstrip("\n") != "---":
                raise ExtensionError("A skill must start with YAML frontmatter.")
            chars = len(start)
            while line := stream.readline(TEXT_LIMIT + 1):
                chars += len(line)
                if chars > TEXT_LIMIT:
                    raise ExtensionError(f"Skill frontmatter exceeds {TEXT_LIMIT} characters.")
                if line.rstrip("\n") == "---":
                    return "".join(lines), chars
                lines.append(line)
    except (OSError, UnicodeError) as exc:
        raise ExtensionError("The skill file must be readable UTF-8.") from exc
    raise ExtensionError("Skill frontmatter has no closing delimiter.")


@dataclass(frozen=True)
class Skill:
    """Catalog entries contain metadata and a local source path."""

    name: str
    description: str
    bundle: Path


def _read_skill(path: Path, root: Path, check_private: Callable[[Path], None] | None) -> Skill:
    """Validate one bundle and parse its metadata with the safe YAML loader."""
    import yaml

    bundle = _within(path, root)
    file = _within(bundle / "SKILL.md", bundle)
    if check_private is not None:
        check_private(file)
    if not file.is_file():
        raise ExtensionError("A skill needs a regular SKILL.md file.")
    header, _ = _frontmatter(file)
    try:
        metadata = yaml.safe_load(header)
    except (yaml.YAMLError, ValueError, RecursionError) as exc:
        raise ExtensionError("Skill frontmatter must be valid YAML.") from exc
    if not isinstance(metadata, dict):
        raise ExtensionError("Skill metadata must be a mapping.")
    name = metadata.get("name")
    description = metadata.get("description")
    if not isinstance(name, str) or len(name) > 64 or not _SKILL_NAME.fullmatch(name) or name != path.name:
        raise ExtensionError("Skill metadata must use a valid name matching its directory.")
    if not isinstance(description, str) or not description.strip() or len(description) > 1024:
        raise ExtensionError("Skill metadata requires a nonempty description of at most 1024 characters.")
    return Skill(name, description.strip(), bundle)


class SkillCatalog:
    """Keep discovery metadata for the lifetime of one tool registry."""

    def __init__(self, directories: Sequence[Path], *, check_private: Callable[[Path], None] | None = None):
        self._check_private = check_private
        self._entries: dict[str, Skill] = {}
        self.diagnostics: list[str] = []
        for directory in directories:
            try:
                root = directory.resolve()
                paths = _children(root)
            except (OSError, RuntimeError):
                self.diagnostics.append("A configured skill directory could not be listed.")
                continue
            for path in paths:
                try:
                    if not path.is_dir() or not (path / "SKILL.md").exists():
                        continue
                    skill = _read_skill(path, root, self._check_private)
                except (ExtensionError, ReadError) as exc:
                    self.diagnostics.append(str(exc))
                    continue
                except OSError:
                    self.diagnostics.append("A skill directory could not be read.")
                    continue
                self._entries[skill.name] = skill

    def wrap_tools(self, reader: Tool) -> tuple[Tool, ...]:
        """Register one metadata-only skill loader and route skill resource reads."""
        if not self._entries:
            return (reader,)
        names = sorted(self._entries)
        listing = "\n".join(f"- {name}: {self._entries[name].description}" for name in names)
        load_definition = ToolDefinition(
            "use_skill", "Load the instructions of a local skill by name. Available skills:\n" + listing,
            {
                "type": "object", "properties": {"name": {"type": "string", "enum": names}},
                "required": ["name"], "additionalProperties": False,
            },
            source="skill",
        )
        reader_definition = replace(
            reader.definition,
            description=reader.definition.description + " Skill resources use skill:<name>/<path>.",
        )

        def read(arguments: dict, *, tracking: FileTracking | None = None) -> str:
            path = arguments["path"]
            if path.startswith(_RESOURCE_PREFIX):
                offset = arguments.get("offset")
                return self._resource(
                    path.removeprefix(_RESOURCE_PREFIX), 0 if offset is None else offset, tracking,
                )
            return reader.handler(arguments, tracking=tracking) if tracking is not None else reader.handler(arguments)

        return replace(reader, definition=reader_definition, handler=read), Tool(load_definition, self._activate)

    def _activate(self, arguments: dict) -> str:
        """Turn one bundle's instruction page into an ordinary tool result."""
        skill = self._entries[arguments["name"]]
        try:
            file = _within(skill.bundle / "SKILL.md", skill.bundle)
            if self._check_private is not None:
                self._check_private(file)
            _, offset = _frontmatter(file)
            body = read_text(skill.bundle, "SKILL.md", offset, expected=file)
        except (ExtensionError, ReadError) as exc:
            raise ToolError(str(exc)) from exc
        return (
            f"Skill {skill.name}. Read relative resources using skill:{skill.name}/<path>. "
            f"To continue these instructions, read skill:{skill.name}/SKILL.md using next_offset when present.\n\n{body}"
        )

    def bind_resource(self, uri: str) -> Resource:
        """Give policy the filesystem destination while preserving the skill namespace."""
        name, slash, resource = uri.removeprefix(_RESOURCE_PREFIX).partition("/")
        if not slash or not resource or name not in self._entries:
            raise ToolError("Use skill:<name>/<path> with a discovered skill name and relative path.")
        bundle = self._entries[name].bundle
        try:
            target = _within(bundle / resource, bundle)
        except ExtensionError as exc:
            raise ToolError(str(exc)) from exc
        relative = target.relative_to(bundle).as_posix()
        return Resource.capture("path", target, f"{_RESOURCE_PREFIX}{name}/{relative}")

    def _resource(self, path: str, offset: int, tracking: FileTracking | None) -> str:
        """Use the same bundle reader for direct and policy-admitted resource reads."""
        uri = _RESOURCE_PREFIX + path
        binding = self.bind_resource(uri)
        if uri != binding.argument:
            raise ToolError("The skill resource changed after admission. Check the path and retry.")
        name, _, relative = path.partition("/")
        try:
            initial = binding.path.stat() if tracking is not None else None
            text = read_text(self._entries[name].bundle, relative, offset, expected=binding.path)
            if initial is not None:
                # Resource URIs and workspace paths must observe the same file version.
                record_read_version(binding.path, initial, tracking)
        except ReadError as exc:
            raise ToolError(str(exc)) from exc
        except OSError as exc:
            raise ToolError("Unable to read this skill resource.") from exc
        return text


class CommandCatalog:
    """Discover Markdown command paths and expand the selected template as text."""

    def __init__(self, directories: Sequence[Path]):
        self._entries: dict[str, tuple[Path, Path]] = {}
        for directory in directories:
            try:
                root = directory.resolve()
                for path in _children(root):
                    if path.suffix == ".md" and _COMMAND_NAME.fullmatch(path.stem) and path.is_file():
                        self._entries[path.stem] = (root, path)
            except (OSError, RuntimeError) as exc:
                raise ExtensionError("A configured command directory could not be listed.") from exc

    @property
    def names(self) -> tuple[str, ...]:
        """Return discovered names for a command dispatcher or completion."""
        return tuple(sorted(self._entries))

    def expand(self, prompt: str) -> str | None:
        """Expand a recognized command, substituting arguments literally."""
        words = prompt.split(maxsplit=1)
        if not words or not words[0].startswith("/"):
            return None
        entry = self._entries.get(words[0][1:])
        if entry is None:
            return None
        root, path = entry
        target = _within(path, root)
        try:
            if not target.is_file():
                raise ExtensionError("The selected command must be a regular file.")
            template = target.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise ExtensionError("The selected command must be readable UTF-8.") from exc
        return template.replace("$ARGUMENTS", words[1] if len(words) > 1 else "")
