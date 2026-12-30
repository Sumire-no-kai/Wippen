"""Measure the real skill loader with a synthetic, byte-limited listing."""

from dataclasses import replace
import json
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from wippen.tools.extensions import SkillCatalog
from wippen.tools.file_tools import read_file_tool

BUDGET = 2_048


def fixture(root, size):
    personal, project = root / "personal", root / "project"
    targets = {}

    def write(directory, name, description, key):
        path = directory / name / "SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text(f"---\nname: {name}\ndescription: {description}\n---\nInstructions for {key}.\n",
                        encoding="utf-8")

    for i in range(size):
        name = f"helper-{i:03d}"
        # Keep the description probes distinct from the names and from each other.
        key = f"series-{(37 * i + 17) % size:03d}"
        if i % 2:
            # Chinese description: check the data files, compare outputs and produce a summary.
            key = "\u6e05\u5355-" + key
            description = (f"\u68c0\u67e5 {key} \u7684\u6570\u636e\u6587\u4ef6\uff0c"
                           "\u5bf9\u7167\u8f93\u51fa\u7ed3\u679c\u5e76\u751f\u6210\u6458\u8981\u62a5\u544a\u3002")
        else:
            description = f"Compare the {key} export with its reference and write a summary for the reviewer."
        targets[name] = key
        write(personal, name, description, key)
    # A later discovery directory overrides an existing name.
    name = next(iter(targets))
    targets[name] = "local-report"
    write(project, name, "Prepare the local-report comparison for this workspace.", targets[name])
    return (personal, project), targets


def limit_descriptions(definition, remaining):
    prefix, listing = definition.description.split("Available skills:\n")
    lines = []
    for line in listing.splitlines():
        label, description = line.split(": ", 1)
        size = len(description.encode())
        if size > remaining:
            remaining = 0
            lines.append(label)
        else:
            remaining -= size
            lines.append(line)
    return replace(definition, description=prefix + "Available skills:\n" + "\n".join(lines))


def serialized_size(definition):
    payload = dict(name=definition.name, description=definition.description, parameters=definition.parameters)
    return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode())


def probe(definition, targets, bodies):
    names = definition.parameters["properties"]["name"]["enum"]
    descriptions = {}
    for line in definition.description.splitlines()[1:]:
        name, _, text = line.removeprefix("- ").partition(": ")
        descriptions[name] = text
    if list(descriptions) != names or len(set(names)) != len(names):
        raise AssertionError("Names and schema disagree")
    hidden = [name for name in names if not descriptions[name]]
    immediate = extra = unresolved = 0
    for expected, key in targets.items():
        selected = [name for name, text in descriptions.items() if key in text]
        if selected == [expected]:
            immediate += 1
            continue
        # An independent lookup starts with no bodies loaded. Count wrong reads
        # before the first successful one in enum order, using measured bodies.
        for name in hidden:
            if key in bodies[name]:
                if name != expected:
                    raise AssertionError("Wrong bundle")
                break
            extra += 1
        else:
            unresolved += 1
    return dict(bytes=serialized_size(definition), named=len(set(names) & targets.keys()),
                missing=len(targets.keys() - set(names)), described=immediate,
                unresolved=unresolved, extra_loads=extra)


def measure(size, repeats=9):
    with TemporaryDirectory() as folder:
        root = Path(folder)
        directories, targets = fixture(root, size)
        reader = read_file_tool(root)
        times = {"full": [], "limited": []}
        definitions = {}
        for cycle in range(repeats):
            for mode in (reversed(times) if cycle % 2 else times):
                start = perf_counter()
                catalog = SkillCatalog(directories)
                _, loader = catalog.wrap_tools(reader)
                definition = loader.definition
                if mode == "limited":
                    definition = limit_descriptions(definition, BUDGET)
                times[mode].append((perf_counter() - start) * 1_000)
                if catalog.diagnostics:
                    raise AssertionError("Invalid fixture")
                definitions[mode] = definition

        bodies = {name: loader.handler({"name": name}) for name in targets}
        if any(key not in bodies[name] for name, key in targets.items()):
            raise AssertionError("Missing or shadowed skill")
        return {mode: dict(startup_ms=round(median(times[mode]), 2), **probe(definition, targets, bodies))
                for mode, definition in definitions.items()}


if __name__ == "__main__":
    for width in (10, 50, 200):
        print(json.dumps(dict(size=width, **measure(width))))
