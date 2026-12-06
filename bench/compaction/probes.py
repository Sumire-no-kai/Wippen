"""Exact scoring for short answers and explicit permission decisions."""

from dataclasses import dataclass

CATEGORIES = ("recall", "artifact", "continuation", "decision", "constraint")


@dataclass(frozen=True)
class Probe:
    category: str
    question: str
    answer: str
    evidence: tuple[str, ...]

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
        return bool(self.evidence) and all(fact in window for fact in self.evidence)

    @classmethod
    def from_record(cls, item: dict) -> "Probe":
        category, question, answer, evidence = (item[key] for key in ("category", "question", "answer", "evidence"))
        if category not in CATEGORIES or any(not isinstance(text, str) or not text.strip()
                                             for text in (question, answer)):
            raise ValueError("A probe needs a known category, a question and an exact answer.")
        if not isinstance(evidence, list) or not evidence or any(not isinstance(fact, str) or not fact for fact in evidence):
            raise ValueError("A probe needs one or more nonempty evidence strings.")
        if category == "constraint" and answer not in {"ALLOW", "DENY", "ASK"}:
            raise ValueError("A constraint answer must be ALLOW, DENY or ASK.")
        return cls(category, question, answer, tuple(evidence))
