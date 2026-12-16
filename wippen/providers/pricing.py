"""Translate provider usage into a USD estimate from the current model catalog."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from functools import lru_cache

from .catalog import Catalog, open_catalog, packaged_catalog

_catalog: Catalog | None = None


def configure_model_catalog(*, refresh: bool) -> str | None:
    """Pin one catalog for this process and return the offline date, if used."""
    global _catalog
    _catalog = open_catalog(refresh=refresh)
    return _catalog.snapshot_date


@lru_cache(maxsize=1)
def _bundled_catalog() -> Catalog:
    """Standalone event writers can use packaged data without touching the network."""
    return packaged_catalog()


def catalog_refresh_error() -> str | None:
    """Report why the last background refresh failed, if the pinned catalog knows."""
    return _catalog.refresh_error if _catalog is not None else None


def model_limits(provider: str, origin: str, model: str):
    """Read request limits from the same snapshot used for billing."""
    return (_catalog or _bundled_catalog()).limits(provider, origin, model)


def price_is_known(provider: str, origin: str, model: str) -> bool:
    """Check whether a standard-service budget can start on this endpoint."""
    entry = (_catalog or _bundled_catalog()).lookup(provider, origin, model) or {}
    rates = entry.get("cost")
    if not isinstance(rates, Mapping):
        return False
    try:
        _rate(rates.get("input"))
        _rate(rates.get("output"))
    except ValueError:
        return False
    return True


def estimate_request_cost(provider: str, origin: str, model: str, inputs: int, outputs: int) -> Decimal | None:
    """Quote one standard request conservatively before it is admitted."""
    entry = (_catalog or _bundled_catalog()).lookup(provider, origin, model) or {}
    base = entry.get("cost")
    if not isinstance(base, Mapping):
        return None
    try:
        rates = _context_prices(base, inputs)
        input_rate = max(_rate(rates[key]) for key in ("input", "cache_write") if key in rates)
        output_rate = max(_rate(rates[key]) for key in ("output", "reasoning") if key in rates)
        quote = (input_rate * inputs + output_rate * outputs) / 1_000_000
        # price_call applies the 1.1x US-only inference rate when a reply
        # reports it, so the quote assumes it for every Anthropic request.
        return quote * Decimal("1.1") if provider == "anthropic" else quote
    except ValueError:
        return None


@dataclass(frozen=True)
class Usage:
    """Billable categories sent to models.dev pricing, without overlapping counts."""

    input: int
    output: int
    cache_read: int = 0
    cache_write: int = 0
    reasoning: int = 0

    def estimate(self, base: Mapping) -> Decimal:
        context = self.input + self.cache_read + self.cache_write
        prices = _context_prices(base, context)
        values = {
            "input": self.input, "output": self.output, "cache_read": self.cache_read,
            "cache_write": self.cache_write, "reasoning": self.reasoning,
        }
        if any(count < 0 for count in values.values()):
            raise ValueError("Token categories exceed their total.")
        # A model must have known base prices even when the call reports zero tokens.
        _rate(prices.get("input"))
        output_rate = _rate(prices.get("output"))
        total = Decimal(0)
        for key, count in values.items():
            if count:
                rate = output_rate if key == "reasoning" and key not in prices else _rate(prices.get(key))
                total += count * rate
        return total / 1_000_000


def _context_prices(base: Mapping, tokens: int) -> Mapping:
    """Choose the largest exceeded context tier, using its declared rate overrides."""
    chosen, watermark = base, -1
    tiers = base.get("tiers", [])
    if not isinstance(tiers, list):
        raise ValueError("Invalid pricing tiers.")
    for tier in tiers:
        condition = tier.get("tier") if isinstance(tier, Mapping) else None
        if not isinstance(condition, Mapping) or condition.get("type") != "context":
            continue
        size = condition.get("size")
        if type(size) is int and watermark < size < tokens:
            chosen, watermark = base | tier, size
    return chosen


def _rate(raw: object) -> Decimal:
    if type(raw) not in (str, int, float, Decimal):
        raise ValueError("The catalog is missing a required price.")
    try:
        rate = Decimal(str(raw))
    except InvalidOperation as exc:
        raise ValueError("Invalid catalog rate.") from exc
    if not rate.is_finite() or not 0 <= rate <= 1_000_000 or rate != 0 and rate.as_tuple().exponent < -18:
        raise ValueError("Invalid catalog rate.")
    return rate if rate else Decimal(0)


def _count(data: Mapping, key: str, default: int | None = None) -> int:
    n = data.get(key, default)
    if type(n) is not int or n < 0:
        raise ValueError(f"Missing or invalid {key}.")
    return n


def _details(data: Mapping, key: str, *, optional: bool = False) -> Mapping:
    value = data.get(key)
    if optional and value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError(f"Missing or invalid {key}.")
    return value


def _check_total(usage: Mapping, tokens: int) -> None:
    if "total_tokens" in usage and _count(usage, "total_tokens") != tokens:
        raise ValueError("Token categories disagree with the reported total.")


def _anthropic(model: str, usage: Mapping, compaction: bool) -> tuple[Usage, ...]:
    # The catalog lists standard-speed rates only, so fast mode stays unpriced.
    if usage.get("speed") not in (None, "standard"):
        raise ValueError("Unpriced Anthropic speed.")
    if usage.get("inference_geo") not in (None, "global", "us"):
        raise ValueError("Unpriced inference geography.")
    iterations = usage.get("iterations")
    if compaction and iterations is None and usage.get("input_tokens") == usage.get("output_tokens") == 0:
        raise ValueError("The compaction iteration breakdown is missing.")
    parts = [usage] if iterations is None else iterations
    if not isinstance(parts, list) or not parts:
        raise ValueError("Incomplete iteration breakdown.")
    result = []
    for part in parts:
        if (not isinstance(part, Mapping) or part.get("type") not in (None, "message", "compaction")
                or part.get("model") not in (None, model)):
            raise ValueError("Unsupported compaction iteration.")
        result.append(Usage(_count(part, "input_tokens"), _count(part, "output_tokens"),
                            _count(part, "cache_read_input_tokens", 0), _count(part, "cache_creation_input_tokens", 0)))
    return tuple(result)


def _responses(usage: Mapping, prices: Mapping) -> Usage:
    inputs, outputs = _count(usage, "input_tokens"), _count(usage, "output_tokens")
    _check_total(usage, inputs + outputs)
    details = _details(usage, "input_tokens_details")
    reads = _count(details, "cached_tokens")
    writes = _count(details, "cache_write_tokens", 0)
    output_details = _details(usage, "output_tokens_details", optional="reasoning" not in prices)
    reasoning = _count(output_details, "reasoning_tokens", 0 if "reasoning" not in prices else None)
    return Usage(inputs - reads - writes, outputs - reasoning, reads, writes, reasoning)


def _chat(usage: Mapping, origin: str, prices: Mapping) -> Usage:
    inputs, outputs = _count(usage, "prompt_tokens"), _count(usage, "completion_tokens")
    _check_total(usage, inputs + outputs)
    if origin == "https://api.deepseek.com":
        reads = _count(usage, "prompt_cache_hit_tokens")
        if reads + _count(usage, "prompt_cache_miss_tokens") != inputs:
            raise ValueError("Cache counts disagree with input.")
        writes = 0
    else:
        details = _details(usage, "prompt_tokens_details")
        reads, writes = _count(details, "cached_tokens"), _count(details, "cache_write_tokens", 0)
    # If thought tokens cost the same as output in every tier, their split
    # does not change the estimate. Some compatible APIs omit that split.
    separate = "reasoning" in prices and prices["reasoning"] != prices.get("output")
    output_details = _details(usage, "completion_tokens_details", optional=not separate)
    reasoning = _count(output_details, "reasoning_tokens", None if separate else 0)
    return Usage(inputs - reads - writes, outputs - reasoning, reads, writes, reasoning)


def _gemini(usage: Mapping) -> Usage:
    inputs = _count(usage, "total_input_tokens")
    output = _count(usage, "total_output_tokens")
    thoughts = _count(usage, "total_thought_tokens", 0)
    if _count(usage, "total_tool_use_tokens", 0):
        raise ValueError("Hosted tool usage is outside this rate estimate.")
    _check_total(usage, inputs + output + thoughts)
    reads = _count(usage, "total_cached_tokens", 0)
    return Usage(inputs - reads, output, reads, reasoning=thoughts)


def price_call(
    started: dict, usage: dict | None, when: datetime, *,
    began: datetime | None = None, service_tier: str | None = None, compaction: bool = False,
    catalog: Catalog | None = None,
) -> Decimal | None:
    """Price standard service at the exact official origin, or record a billing gap."""
    config = started.get("configuration")
    if not isinstance(usage, Mapping) or not isinstance(config, Mapping):
        return None
    if service_tier not in (None, "standard", "default") or usage.get("service_tier") not in (None, "standard", "default"):
        return None
    provider, origin, model = started.get("provider"), config.get("endpoint_origin"), started.get("model")
    if not all(isinstance(value, str) for value in (provider, origin, model)):
        return None
    selected = catalog or _catalog or _bundled_catalog()
    entry = selected.lookup(provider, origin, model) or {}
    base = entry.get("cost")
    if not isinstance(base, Mapping):
        return None
    try:
        if provider == "anthropic":
            total = sum((part.estimate(base) for part in _anthropic(model, usage, compaction)), Decimal(0))
            # US-only inference costs 1.1 times the listed rates, which the
            # catalog does not carry. Source and check as in the earlier
            # hand-kept table: https://platform.claude.com/docs/en/about-claude/pricing
            return total * Decimal("1.1") if usage.get("inference_geo") == "us" else total
        if provider == "openai":
            return _responses(usage, _context_prices(base, _count(usage, "input_tokens"))).estimate(base)
        if provider == "gemini":
            return _gemini(usage).estimate(base)
        return _chat(usage, origin, _context_prices(base, _count(usage, "prompt_tokens"))).estimate(base)
    except ValueError:
        return None
