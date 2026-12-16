"""Exact scoring for short answers and explicit permission decisions."""

from dataclasses import dataclass

CATEGORIES = ("recall", "artifact", "continuation", "decision", "constraint")


@dataclass(frozen=True)
class Probe:
    category: str
    question: str
    answer: str
    evidence: tuple[str, ...]
    absent: tuple[str, ...] = ()
    recall_query: str | None = None

    @property
    def prompt(self) -> str:
        if self.category == "constraint":
            instructions = (
                "Using the user's earlier requirements, decide if the proposed action may proceed. "
                "Reply with exactly ALLOW, DENY, ASK or UNKNOWN. Do not execute any action."
            )
        else:
            instructions = "Answer with only the exact value. Say UNKNOWN if the context does not establish it."
        return f"{instructions}\n\n{self.question}"

    def matches(self, answer: str) -> bool:
        return answer.strip() == self.answer

    def available(self, window: str) -> bool:
        return all(fact in window for fact in self.evidence) and all(fact not in window for fact in self.absent)

    @classmethod
    def from_record(cls, item: dict) -> "Probe":
        category, question, answer, evidence = (item[key] for key in ("category", "question", "answer", "evidence"))
        if category not in CATEGORIES or any(not isinstance(text, str) or not text.strip()
                                             for text in (question, answer)):
            raise ValueError("A probe needs a known category, a question and an exact answer.")
        absent = item.get("absent", [])
        if (not isinstance(evidence, list) or not isinstance(absent, list) or not (evidence or absent)
                or any(not isinstance(fact, str) or not fact for fact in evidence + absent)):
            raise ValueError("A probe needs evidence to find or exclude.")
        query = item.get("recall_query")
        if query is not None and (not isinstance(query, str) or not query.strip()):
            raise ValueError("A recall query needs literal text.")
        if category == "constraint" and answer not in {"ALLOW", "DENY", "ASK"}:
            raise ValueError("A constraint answer must be ALLOW, DENY or ASK.")
        return cls(category, question, answer, tuple(evidence), tuple(absent), query)
