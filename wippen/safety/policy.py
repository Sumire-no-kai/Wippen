"""Pure decisions for one tool invocation and its canonical resource."""

from dataclasses import dataclass
import os
from pathlib import Path
from typing import Literal
from unicodedata import normalize

Effect = Literal["allow", "ask", "deny", "human"]
EDIT_ACTIONS = frozenset({"edit_file", "write_file"})
PATH_ACTIONS = EDIT_ACTIONS | {"read_file", "run_command"}
MODES = ("default", "auto-accept-edits", "plan")


def within(path: Path, root: Path, *, restrictive: bool = False) -> bool:
    """Also recognize alternate casing on a case-insensitive filesystem.

    Compare directory identities when the spellings only differ in case. This
    preserves distinct trees on case-sensitive volumes and covers new leaf files.
    """
    if os.name == "nt":
        if path.drive.lower() == root.drive.lower() and path.parts[1:len(root.parts)] == root.parts[1:]:
            return True
    elif path.is_relative_to(root):
        return True
    for candidate in (path, *path.parents):
        if normalize("NFC", str(candidate)).casefold() == normalize("NFC", str(root)).casefold():
            try:
                return candidate.samefile(root)
            except OSError:
                # A not-yet-created restricted name has no identity. Enforce
                # its restriction for either spelling until it exists.
                return restrictive
    return False


@dataclass(frozen=True)
class Resource:
    """A canonical policy target and its representation in the tool arguments."""

    key: str
    path: Path
    argument: str
    parent_identity: tuple[int, int]
    file_identity: tuple[int, int] | None

    @classmethod
    def capture(cls, key: str, path: Path, argument: str) -> "Resource":
        """Bind approval to the parent and leaf identities, including an absent leaf."""
        parent = path.parent.stat()
        try:
            info = path.lstat()
        except FileNotFoundError:
            identity = None
        else:
            identity = (info.st_dev, info.st_ino)
        return cls(key, path, argument, (parent.st_dev, parent.st_ino), identity)


@dataclass(frozen=True)
class Rule:
    action: str
    effect: Effect
    resource: Path | None = None

    def matches(self, action: str, resource: Path | None) -> bool:
        return self.action == action and (
            self.resource is None or resource is not None and within(resource, self.resource, restrictive=self.effect != "allow")
        )


@dataclass(frozen=True)
class Decision:
    effect: Effect
    reason: str
    source: str
    rule: Rule | None = None


@dataclass(frozen=True)
class PermissionPolicy:
    mode: str = "default"
    rules: tuple[Rule, ...] = ()

    def decide(
        self, action: str, *, read_only: bool, resource: Path | None = None,
        boundary: str | None = None, needs_human: bool = False,
    ) -> Decision:
        """Priority is independent of rule order, including across config layers."""
        if boundary:
            return Decision("deny", boundary, "hard_boundary")
        if self.mode == "plan" and not read_only:
            return Decision("deny", "Plan mode only admits read-only tools.", "plan_mode")
        matched = {}
        for rule in self.rules:
            if rule.matches(action, resource):
                matched.setdefault(rule.effect, rule)
        if "deny" in matched:
            return Decision("deny", "A permission rule denies this action.", "deny_rule", matched["deny"])
        if needs_human:
            return Decision("human", "This action requires human approval for this invocation.", "mandatory_human")
        if "ask" in matched:
            return Decision("ask", "A permission rule requires approval.", "ask_rule", matched["ask"])
        if "allow" in matched:
            return Decision("allow", "Allowed by session policy.", "allow_rule", matched["allow"])
        if read_only or (self.mode == "auto-accept-edits" and action in EDIT_ACTIONS):
            return Decision("allow", "Allowed by session policy.", "mode_default")
        return Decision("ask", "This action requires approval.", "mode_default")

    def may_need_approval(self, action: str) -> bool:
        """Keep restricted reads on the session writer, where decisions are logged."""
        return any(rule.action == action and rule.effect in ("ask", "deny") for rule in self.rules)
