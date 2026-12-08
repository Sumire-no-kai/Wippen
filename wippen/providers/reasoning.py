"""Effort combinations verified against the benchmark reference rows."""

# Google Interactions uses the same effort names under generation_config.
GEMINI_BENCHMARK_EFFORT = {
    "gemini-4-carbon": "high",
    "gemini-4-hydrogen": "high",
    "gemini-4-argon": "high",
    "gemini-4-neon": "xhigh",
}


def supports_gemini_effort(model: str | None, effort: str) -> bool:
    """Admit the model and effort pairs used by the reference trials."""
    return GEMINI_BENCHMARK_EFFORT.get(model) == effort
