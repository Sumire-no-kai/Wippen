"""Rules from AGENTS.md that a check can enforce.

These tests use only the standard library and do not import Wippen, so they
also run for pull requests that change documentation alone.
"""

import ast
import re
import subprocess
import unicodedata
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# The four template names that workspace.is_environment_path leaves readable.
ENV_TEMPLATES = {".env.example", ".env.sample", ".env.template", ".env.dist"}

# Han, kana, Hangul, CJK punctuation and full-width forms: the scripts this
# project's authors write in. This is not a general language detector.
NON_ENGLISH = re.compile("[　-ヿ㐀-䶿一-鿿가-힯＀-￯]")
LINK_TARGET = re.compile(r"\]\(([^)\s]+)\)")


def tracked_files() -> list[Path]:
    try:
        listed = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True).stdout
    except (FileNotFoundError, subprocess.CalledProcessError) as exc:
        raise unittest.SkipTest("requires a Git checkout") from exc
    return [ROOT / name for name in listed.decode().split("\0") if name]


def python_modules(package: str) -> list[Path]:
    return sorted((ROOT / package).rglob("*.py"))


def without_code_blocks(text: str) -> str:
    # Fenced examples are not rendered as links or headings.
    return re.sub(r"^```.*?^```", "", text, flags=re.M | re.S)


def heading_anchors(text: str) -> set[str]:
    """GitHub's heading anchors: lowercase letters, digits, '-' and '_', spaces as '-'."""
    anchors, seen = set(), {}
    for line in without_code_blocks(text).splitlines():
        match = re.match(r"#{1,6}\s+(.*?)\s*#*\s*$", line)
        if not match:
            continue
        heading = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", match.group(1))
        heading = heading.replace("`", "").replace("*", "").lower()
        slug = "".join(c for c in heading if c in " -_" or unicodedata.category(c)[0] in "LN").replace(" ", "-")
        count = seen.get(slug, 0)
        seen[slug] = count + 1
        anchors.add(slug if count == 0 else f"{slug}-{count}")
    return anchors


class ProviderNeutralCoreTests(unittest.TestCase):
    # Display names in the connection settings dialog. Choosing a provider there
    # changes configuration; it does not branch how a session runs.
    ALLOWED = {ROOT / "wippen" / "repl" / "provider_dialog.py"}

    def provider_names(self) -> set[str]:
        names = set()
        config = ast.parse((ROOT / "wippen" / "config.py").read_text(encoding="utf-8"))
        presets = ast.parse((ROOT / "wippen" / "providers" / "presets.py").read_text(encoding="utf-8"))
        for node in (*ast.walk(config), *ast.walk(presets)):
            if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
                if node.targets[0].id == "PROVIDERS":
                    names.update(ast.literal_eval(node.value))
                elif node.targets[0].id == "CHAT_PRESETS":
                    names.update(key.value for key in node.value.keys)
        self.assertTrue({"anthropic", "openai"} <= names, "provider lists moved; update this test")
        return names

    def test_core_and_repl_neither_import_adapters_nor_name_providers(self):
        names = self.provider_names()
        problems = []
        for path in python_modules("wippen/core") + python_modules("wippen/repl"):
            parts = list(path.relative_to(ROOT).with_suffix("").parts)
            package = parts if parts[-1] == "__init__" else parts[:-1]
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.ImportFrom):
                    base = package[: len(package) - node.level + 1] if node.level else []
                    imported = base + (node.module.split(".") if node.module else [])
                elif isinstance(node, ast.Import):
                    imported = node.names[0].name.split(".")
                else:
                    imported = None
                if imported and imported[:2] in (["wippen", "providers"], ["wippen", "cli"]):
                    problems.append(f"{path.relative_to(ROOT)}:{node.lineno} imports {'.'.join(imported)}")
                if (path not in self.ALLOWED and isinstance(node, ast.Constant) and isinstance(node.value, str)
                        and node.value.lower() in names):
                    problems.append(f"{path.relative_to(ROOT)}:{node.lineno} names provider {node.value!r}")
        self.assertEqual(problems, [])


class EventDocumentationTests(unittest.TestCase):
    def appended_events(self) -> set[str]:
        events = set()
        for path in python_modules("wippen"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            # A log class such as EventLog writes its own events through self.append(...).
            inside_log_class = {id(node) for cls in ast.walk(tree) if isinstance(cls, ast.ClassDef) and cls.name.endswith("Log")
                                for node in ast.walk(cls)}
            for node in ast.walk(tree):
                if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "append" and node.args):
                    continue
                receiver = ast.unparse(node.func.value).rsplit(".", 1)[-1]
                writes_log = receiver.endswith("log") or receiver == "self" and id(node) in inside_log_class
                event = node.args[0]
                if (writes_log and isinstance(event, ast.Constant) and isinstance(event.value, str)
                        and re.fullmatch(r"[a-z_]+\.[a-z_]+", event.value)):
                    events.add(event.value)
        return events

    def test_every_appended_event_has_a_documented_replay_effect(self):
        text = (ROOT / "docs" / "session-format.md").read_text(encoding="utf-8")
        section = text.split("\n## v1 events\n", 1)[1].split("\n## ", 1)[0]
        rows = re.findall(r"^\| `([a-z_]+\.[a-z_]+)`(?: \(v\d+\))? \|(.*)\|(.*)\|\s*$", section, re.M)
        documented = {name for name, _, _ in rows}
        self.assertEqual([name for name, _, effect in rows if not effect.strip()], [], "missing replay effect")
        events = self.appended_events()
        self.assertGreater(len(events), 10, "the event writer changed; update this test")
        self.assertEqual(sorted(events - documented), [], "events missing from docs/session-format.md")
        self.assertEqual(sorted(documented - events), [], "documented events the code no longer writes")


    def test_log_versions_section_names_every_promotion(self):
        from wippen.core.events import event_log_version

        text = (ROOT / "docs" / "session-format.md").read_text(encoding="utf-8")
        section = text.split("\n### Log versions and resume\n", 1)[1].split("\n#", 1)[0]
        events = self.appended_events()
        promoting = sorted(event for event in events if event_log_version(1, event, False) > 1)
        self.assertEqual([event for event in promoting if f"`{event}`" not in section], [],
                         "promoting events missing from the log version section")
        newest = max(event_log_version(1, event, True) for event in events)
        self.assertIn(f"accept v1 through v{newest}", section)


class RepositoryTextTests(unittest.TestCase):
    def test_repository_text_is_english(self):
        # Test data and the frozen stage 0 sample workspace may use any language.
        problems = []
        for path in tracked_files():
            relative = path.relative_to(ROOT)
            if relative.parts[0] in ("tests", "prototype") or path.suffix not in (".md", ".py", ".toml", ".yml", ".yaml"):
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                # Link targets may point at pages written in other languages.
                line = re.sub(r"https?://\S+", "", LINK_TARGET.sub("]()", line))
                if NON_ENGLISH.search(line):
                    problems.append(f"{relative}:{number}")
        self.assertEqual(problems, [])

    def test_no_environment_file_is_tracked(self):
        tracked = [path.relative_to(ROOT) for path in tracked_files()
                   if (path.name == ".env" or path.name.startswith(".env.")) and path.name not in ENV_TEMPLATES]
        self.assertEqual(tracked, [])

    def test_relative_markdown_links_resolve(self):
        problems = []
        for path in tracked_files():
            if path.suffix != ".md":
                continue
            for target in LINK_TARGET.findall(without_code_blocks(path.read_text(encoding="utf-8"))):
                if re.match(r"[a-z]+:", target):
                    continue
                name, _, anchor = target.partition("#")
                destination = (path.parent / name).resolve() if name else path
                if not destination.is_relative_to(ROOT) or not destination.exists():
                    problems.append(f"{path.relative_to(ROOT)}: missing {target}")
                elif anchor and destination.suffix == ".md" and anchor not in heading_anchors(destination.read_text(encoding="utf-8")):
                    problems.append(f"{path.relative_to(ROOT)}: no heading for {target}")
        self.assertEqual(problems, [])


if __name__ == "__main__":
    unittest.main()
