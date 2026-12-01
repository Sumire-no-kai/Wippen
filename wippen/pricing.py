"""Public USD list prices for the endpoints and models Wippen has checked."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal


@dataclass(frozen=True)
class Rates:
    """USD per million tokens. Strings keep the provider's decimal prices exact."""

    ordinary: str
    output: str
    cached: str
    short_write: str = "0"
    long_write: str = "0"

    def cost(self, ordinary: int, output: int, cached: int, short: int = 0, long: int = 0) -> Decimal:
        if ordinary < 0:
            raise ValueError("Cache categories exceed the total input.")
        return (
            ordinary * Decimal(self.ordinary) + output * Decimal(self.output)
            + cached * Decimal(self.cached) + short * Decimal(self.short_write)
            + long * Decimal(self.long_write)
        ) / 1_000_000


# First checked snapshot. Dates are UTC. Add dated rows before updating rates,
# so a reader can still price historical calls against the table for their date.
CHECKED_FROM = date(2026, 12, 1)

# claude-haiku-5-5, checked 2026-12-01. Write TTLs are 5 minutes and 1 hour.
# https://platform.claude.com/docs/en/about-claude/pricing
HAIKU = Rates("0.10", "0.50", "0.01", "0.125", "0.20")
HAIKU_OVER_100K = Rates("0.50", "2.50", "0.05", "0.625", "1.00")

# gpt-6.2-sol, Standard, checked 2026-12-01. Write TTLs are 30 minutes and 12 hours.
# https://developers.openai.com/api/docs/models/gpt-6.2-sol
SOL = Rates("2", "10", "0.10", "2.50", "5")
SOL_OVER_272K = Rates("4", "15", "0.20", "5", "10")

# gemini-3.8-flash, standard paid tier, checked 2026-12-01. Google publishes
# a promotional rate through December and a different rate from 2027-01-01.
# https://aistudio.google.com/docs/models/gemini-3.8-flash#pricing
GEMINI_FLASH_2026 = Rates("0.75", "3.75", "0.075")
GEMINI_FLASH_2027 = Rates("1.50", "7.50", "0.15")

# Kimi USD table, checked 2026-12-01. Write TTLs are 5 minutes and 1 hour.
# https://platform.kimi.ai/docs/pricing/chat
KIMI = {
    "kimi-k3.1-pro": Rates("2", "10", "0.20", "2", "4"),
    "kimi-k3.1-pro-highspeed": Rates("4", "20", "0.20", "4", "8"),
    "kimi-k3": Rates("3", "15", "0.30", "3", "6"),
}

# DeepSeek USD off-peak and peak rates, checked 2026-12-01.
# https://api-docs.deepseek.com/quick_start/pricing/
DEEPSEEK = {
    "deepseek-flash": (Rates("0.15", "0.60", "0.003"), Rates("0.30", "1.20", "0.006")),
    "deepseek-v4-pro": (Rates("0.66", "1.98", "0.022"), Rates("1.32", "3.96", "0.044")),
}
# No holidays remain in 2026 after the snapshot starts. Published 2027
# holiday periods (month, first day, last day). Weekends are always off-peak.
# https://english.www.gov.cn/policies/featured/202511/04/content_WS6909c915c6d00ca5f9a074f7.html
# https://english.www.gov.cn/policies/latestreleases/202611/06/content_WS6aed74dcc6d00ca5f9a0e22e.html
HOLIDAYS_2027 = ((1, 1, 3), (2, 5, 13), (4, 3, 5), (5, 1, 5), (6, 9, 9), (9, 15, 15), (10, 1, 7))


def _count(data: Mapping, key: str, default: int | None = None) -> int:
    n = data.get(key, default)
    if type(n) is not int or n < 0:
        raise ValueError(f"Missing or invalid {key}.")
    return n


def _details(data: Mapping, key: str) -> Mapping:
    value = data.get(key)
    if not isinstance(value, Mapping):
        raise ValueError(f"Missing or invalid {key}.")
    return value


def _io_counts(usage: Mapping, input_key: str, output_key: str) -> tuple[int, int]:
    inputs = _count(usage, input_key)
    outputs = _count(usage, output_key)
    if "total_tokens" in usage and _count(usage, "total_tokens") != inputs + outputs:
        raise ValueError("Token categories disagree with the reported total.")
    return inputs, outputs


def _write_counts(details: Mapping, short_key: str, long_key: str, total: int) -> tuple[int, int]:
    short = _count(details, short_key)
    long = _count(details, long_key)
    if short + long != total:
        raise ValueError("The two write lifetimes disagree with the total.")
    return short, long


def _anthropic(usage: Mapping, *, compaction: bool) -> Decimal:
    # A native compaction has its own per-iteration usage. Top-level counts
    # may be zero. A generation with iterations likewise uses them only once.
    # https://platform.claude.com/docs/en/build-with-claude/compaction-on-demand#count-compaction-usage
    if usage.get("service_tier") not in (None, "standard") or usage.get("speed") not in (None, "standard"):
        raise ValueError("Unpriced Anthropic tier.")
    geo = usage.get("inference_geo")
    if geo not in (None, "global", "us"):
        raise ValueError("Unpriced inference geography.")
    iterations = usage.get("iterations")
    if compaction and iterations is None and usage.get("input_tokens") == usage.get("output_tokens") == 0:
        raise ValueError("An on-demand compaction needs its billed iteration counts.")
    parts = [usage] if iterations is None else iterations
    if not isinstance(parts, list) or not parts:
        raise ValueError("Incomplete iteration breakdown.")
    total = Decimal(0)
    for part in parts:
        if not isinstance(part, Mapping) or part.get("type") not in (None, "message", "compaction"):
            raise ValueError("Unsupported iteration.")
        if part.get("model") not in (None, "claude-haiku-5-5"):
            raise ValueError("Iteration used a different model.")
        ordinary = _count(part, "input_tokens")
        output = _count(part, "output_tokens")
        hits = _count(part, "cache_read_input_tokens", 0)
        writes = _count(part, "cache_creation_input_tokens", 0)
        short, long = writes, 0  # Wippen requests the default 5-minute TTL.
        if part.get("cache_creation") is not None:
            short, long = _write_counts(
                _details(part, "cache_creation"), "ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens", writes,
            )
        rates = HAIKU_OVER_100K if ordinary + hits + writes > 100_000 else HAIKU
        total += rates.cost(ordinary, output, hits, short, long)
    return total * Decimal("1.1") if geo == "us" else total


def _responses(usage: Mapping) -> Decimal:
    # https://developers.openai.com/api/docs/guides/prompt-caching#monitor-cache-performance
    # /responses/compact reports the same usage breakdown as generation.
    # https://developers.openai.com/api/reference/resources/responses/methods/compact
    inputs, output = _io_counts(usage, "input_tokens", "output_tokens")
    detail = _details(usage, "input_tokens_details")
    hits = _count(detail, "cached_tokens")
    writes = _count(detail, "cache_write_tokens")
    short, long = writes, 0  # The adapter uses default retention.
    if detail.get("cache_write_tokens_details") is not None:
        short, long = _write_counts(
            _details(detail, "cache_write_tokens_details"), "ttl_30m_tokens", "ttl_12h_tokens", writes,
        )
    rates = SOL_OVER_272K if inputs > 272_000 else SOL
    return rates.cost(inputs - hits - writes, output, hits, short, long)


def _peak(when: datetime) -> bool:
    if when.weekday() >= 5 or not (1 <= when.hour < 4 or 6 <= when.hour < 10):
        return False
    if when.year == 2027:
        return not any(month == when.month and first <= when.day <= last for month, first, last in HOLIDAYS_2027)
    if when.year == 2026:
        return True
    raise ValueError("The Chinese holiday calendar for this year has not been checked.")


def _deepseek(model: str, usage: Mapping, start: datetime, end: datetime) -> Decimal:
    peak = _peak(start)
    # The provider does not specify which rate applies across a tariff change.
    # Check intermediate boundaries too, in case both endpoints are off-peak.
    for offset in range((end.date() - start.date()).days + 1):
        day = start + timedelta(days=offset)
        for hour in (1, 4, 6, 10):
            boundary = day.replace(hour=hour, minute=0, second=0, microsecond=0)
            if start < boundary <= end and _peak(boundary) != peak:
                raise ValueError("Request crossed a peak boundary.")
    inputs, output = _io_counts(usage, "prompt_tokens", "completion_tokens")
    hits = _count(usage, "prompt_cache_hit_tokens")
    misses = _count(usage, "prompt_cache_miss_tokens")
    if hits + misses != inputs:
        raise ValueError("DeepSeek cache counts disagree with the total input.")
    off_peak, on_peak = DEEPSEEK[model]
    return (on_peak if peak else off_peak).cost(misses, output, hits)


def _kimi(model: str, usage: Mapping) -> Decimal:
    # Wippen omits prompt_cache_options, selecting the default 5-minute
    # write price, equal to ordinary input. Only cache hits change the bill.
    # https://platform.kimi.ai/docs/guide/context-caching
    inputs, output = _io_counts(usage, "prompt_tokens", "completion_tokens")
    details = _details(usage, "prompt_tokens_details")
    hits = _count(details, "cached_tokens")
    writes = _count(details, "cache_write_tokens", 0)
    return KIMI[model].cost(inputs - hits - writes, output, hits, writes)


def price_call(
    started: dict, usage: dict | None, when: datetime, *,
    began: datetime | None = None, service_tier: str | None = None, compaction: bool = False,
) -> Decimal | None:
    """Estimate one generation or compaction in USD using its UTC date and official origin.

    A missing price or an incomplete billable breakdown leaves this call
    unpriced. A compatible proxy can charge its own rates for a familiar ID.
    """
    if not isinstance(usage, Mapping) or when.utcoffset() is None:
        return None
    end = when.astimezone(timezone.utc)
    if began is not None and began.utcoffset() is None:
        return None
    start = began.astimezone(timezone.utc) if began is not None else end
    config = started.get("configuration")
    if start > end or start.date() < CHECKED_FROM or not isinstance(config, Mapping):
        return None
    origin = config.get("endpoint_origin")
    provider = started.get("provider")
    model = started.get("model")
    if not isinstance(model, str) or service_tier not in (None, "standard", "default"):
        return None
    try:
        if provider == "anthropic" and origin == "https://api.anthropic.com" and model == "claude-haiku-5-5":
            return _anthropic(usage, compaction=compaction)
        if provider == "openai" and origin == "https://api.openai.com" and model == "gpt-6.2-sol":
            return _responses(usage)
        if provider == "gemini" and origin == "https://generativelanguage.googleapis.com" and model == "gemini-3.8-flash":
            # Stateless Interactions reports visible output and thoughts separately.
            # https://aistudio.google.com/docs/streaming
            inputs = _count(usage, "total_input_tokens")
            hits = _count(usage, "total_cached_tokens")
            output = _count(usage, "total_output_tokens") + _count(usage, "total_thought_tokens", 0)
            if _count(usage, "total_tokens") != inputs + output or _count(usage, "total_tool_use_tokens", 0):
                return None
            rate_change = date(2027, 1, 1)
            if start.date() < rate_change <= end.date():
                return None
            rates = GEMINI_FLASH_2026 if end.date() < rate_change else GEMINI_FLASH_2027
            return rates.cost(inputs - hits, output, hits)
        if provider == "chat-completions":
            if origin == "https://api.deepseek.com" and model in DEEPSEEK:
                return _deepseek(model, usage, start, end)
            if origin == "https://api.moonshot.ai" and model in KIMI:
                return _kimi(model, usage)
    except ValueError:
        # Invalid billing facts are a gap in the report. The raw provider
        # usage remains in the event log and the model run can continue.
        return None
    return None
