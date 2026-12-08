"""Synthetic session logs shared by the recall measurements."""

import json
import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Question:
    query: str
    session_id: str
    sequence: int
    age: int
    kind: str


def make_logs(directory: Path, count: int) -> tuple[Path, list[Question]]:
    """Plant exact and paraphrased probes in five age bands across eight projects."""
    directory.mkdir(parents=True, exist_ok=True)
    ages = {0, count // 4, count // 2, count * 3 // 4, count - 1}
    current = directory / ("f" * 32 + ".jsonl")
    phrases = json.loads(Path(__file__).with_name("phrases.json").read_text(encoding="utf-8"))
    common = (
        "The staging export preserves the source row order. Compare the manifest with the dry-run report "
        "before replacing the output. The integration fixtures exercise the ordinary successful case. "
    )

    def write(path, project, records):
        with path.open("w", encoding="utf-8") as stream:
            rows = [("session.started", {"task": None, "workdir": project, "project_identity": project}), *records]
            for sequence, (event, data) in enumerate(rows, 1):
                stream.write(json.dumps({
                    "event": event, "data": data, "sequence": sequence, "session_id": path.stem,
                    "version": 4, "time": "2026-11-15T00:00:00+00:00",
                }, ensure_ascii=False) + "\n")

    write(current, "/synthetic/project-0", [])
    questions = []
    for age in range(count):
        path = directory / f"{age + 1:032x}.jsonl"
        examples = () if age not in ages else (
            (f"E{4300 + age}: input manifest rejected", f"E{4300 + age}: input manifest rejected", "exact"),
            (f"/synthetic/data/shard-{age}/summary.csv", f"/synthetic/data/shard-{age}/summary.csv", "exact"),
            (f"Invoice checksum is {872900 + age}.", str(872900 + age), "exact"),
            (phrases["requirement"].format(age=age), phrases["requirement_query"].format(age=age), "exact"),
            (f"The {age}th backup must finish before rotating the encryption key.",
             f"When may the encryption credential be replaced for copy {age}?", "paraphrase"),
            (phrases["migration"].format(age=age), phrases["migration_query"].format(age=age), "paraphrase"),
        )
        records = [("user.message", {"text": text}) for text, _, _ in examples]
        # Roughly 32 KiB of meaningful-sized records, without repeating the probes.
        records.extend(("user.message", {"text": f"Review {step}. " + common * 3})
                       for step in range(45))
        write(path, f"/synthetic/project-{age % 8}", records)
        stamp = 1_800_000_000 - age
        os.utime(path, (stamp, stamp))
        questions.extend(Question(query, path.stem, sequence, age, kind)
                         for sequence, (_, query, kind) in enumerate(examples, 2))
    return current, questions
