"""Model context and output limits available without a catalog connection."""

from ..core.context import ContextLimits


# Model limits from the official model pages checked on 2026-11-30.
MODEL_LIMITS = {
    ("anthropic", "claude-haiku-5-5"): ContextLimits(1_000_000, max_output_tokens=128_000),
    ("openai", "gpt-6.2-sol"): ContextLimits(1_050_000, 922_000, 128_000),
    # Gemini 3 has independent input and output budgets. Using their sum here
    # lets allowed_input reserve the output while keeping the entire input cap.
    # https://aistudio.google.com/docs/models/gemini-3.8-flash and
    # https://aistudio.google.com/docs/tokens#context-window, checked 2026-12-01.
    ("gemini", "gemini-3.8-flash"): ContextLimits(1_048_576 + 65_536, 1_048_576, 65_536),
}
