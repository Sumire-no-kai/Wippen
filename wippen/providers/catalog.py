"""Read prices and limits from a process-stable snapshot of the public catalog."""

import json
import os
from dataclasses import dataclass
from decimal import Decimal
from importlib.resources import files
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Thread
from time import time
from urllib.request import urlopen

from ..core.context import ContextLimits

SOURCE = "https://models.dev/api.json"
CACHE_SECONDS = 24 * 60 * 60
DOWNLOAD_LIMIT = 24 * 1024 * 1024
ENDPOINTS = {
    ("anthropic", "https://api.anthropic.com"): "anthropic",
    ("openai", "https://api.openai.com"): "openai",
    ("gemini", "https://generativelanguage.googleapis.com"): "google",
    ("chat-completions", "https://api.deepseek.com"): "deepseek",
    ("chat-completions", "https://api.moonshot.ai"): "moonshotai",
}
RATE_KEYS = ("input", "output", "cache_read", "cache_write", "reasoning")


@dataclass(frozen=True)
class Catalog:
    models: dict
    snapshot_date: str | None = None

    def lookup(self, provider: str, origin: str, model: str) -> dict | None:
        """Match the original serving origin before accepting a model's metadata."""
        catalog_id = ENDPOINTS.get((provider, origin))
        entry = self.models.get(catalog_id, {}).get(model)
        return entry if isinstance(entry, dict) else None

    def limits(self, provider: str, origin: str, model: str) -> ContextLimits | None:
        entry = self.lookup(provider, origin, model) or {}
        limits = entry.get("limit", {})
        if not isinstance(limits, dict):
            return None
        window, inputs, output = (limits.get(key) for key in ("context", "input", "output"))
        if type(window) is not int or window <= 0:
            return None
        if type(output) is not int or output <= 0:
            return None
        if type(inputs) is not int or inputs <= 0:
            inputs = None
        if provider == "gemini":
            # Google's context field is the input limit for this API. Wippen
            # stores input plus output as its combined reservation window.
            inputs = inputs or window
            window = inputs + output
        return ContextLimits(window, inputs, output)


def trim_catalog(data: object) -> dict:
    """Keep only Wippen's providers and fields used in pricing or admission."""
    if not isinstance(data, dict):
        raise ValueError("Expected a catalog object.")
    result = {}
    for provider_id in ENDPOINTS.values():
        provider = data.get(provider_id, {})
        if not isinstance(provider, dict) or not isinstance(provider.get("models"), dict):
            continue
        records = {}
        for model, item in provider["models"].items():
            if not isinstance(item, dict):
                continue
            entry = {}
            if isinstance(item.get("limit"), dict):
                entry["limit"] = {key: item["limit"][key] for key in ("context", "input", "output")
                                  if type(item["limit"].get(key)) is int and item["limit"][key] > 0}
            if isinstance(item.get("cost"), dict):
                cost = item["cost"]
                prices = {key: cost[key] for key in RATE_KEYS if key in cost}
                tiers = cost.get("tiers")
                if isinstance(tiers, list):
                    prices["tiers"] = [
                        {**{key: tier[key] for key in RATE_KEYS if key in tier}, "tier": tier["tier"]}
                        for tier in tiers if isinstance(tier, dict) and isinstance(tier.get("tier"), dict)
                    ]
                entry["cost"] = prices
            if entry:
                records[model] = entry
        if records:
            result[provider_id] = records
    if not result:
        raise ValueError("No supported providers were found in the catalog.")
    return result


def packaged_catalog() -> Catalog:
    data = json.loads(files(__package__).joinpath("models-dev-snapshot.json").read_text(encoding="utf-8"))
    return Catalog(data["models"], data["date"])


def open_catalog(*, refresh: bool = True, root: Path | None = None) -> Catalog:
    """Use the disk cache immediately. A daemon refresh serves the next invocation."""
    if root is None:
        configured = Path(os.getenv("XDG_CACHE_HOME") or ".")
        root = (configured if configured.is_absolute() else Path.home() / ".cache") / "wippen"
    cache = root / "models-dev.json"
    try:
        with cache.open("rb") as source:
            raw = source.read(DOWNLOAD_LIMIT + 1)
            age = time() - os.fstat(source.fileno()).st_mtime
        if len(raw) > DOWNLOAD_LIMIT:
            raise ValueError("Model catalog cache exceeds the size limit.")
        data = json.loads(raw, parse_float=Decimal)
        if not isinstance(data, dict) or not data or not all(isinstance(entries, dict) for entries in data.values()):
            raise ValueError("Invalid model catalog cache.")
        catalog = Catalog(data)
    except (OSError, ValueError):
        catalog, age = packaged_catalog(), CACHE_SECONDS
    if refresh and (age < 0 or age >= CACHE_SECONDS):
        Thread(target=_refresh_cache, args=(cache,), name="models-dev-refresh", daemon=True).start()
    return catalog


def _download_catalog() -> dict:
    with urlopen(SOURCE, timeout=8) as response:
        raw = response.read(DOWNLOAD_LIMIT + 1)
    if len(raw) > DOWNLOAD_LIMIT:
        raise ValueError("Model catalog exceeds the download limit.")
    return trim_catalog(json.loads(raw, parse_float=Decimal))


def _refresh_cache(cache: Path) -> None:
    """Replace the cache atomically. A failed refresh leaves its last good copy intact."""
    temporary = None
    try:
        data = _download_catalog()
        cache.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=cache.parent, delete=False) as output:
            temporary = Path(output.name)
            json.dump(data, output, default=str, allow_nan=False, separators=(",", ":"))
        temporary.replace(cache)
    except (OSError, ValueError):
        # Startup already selected usable cached or bundled data.
        pass
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
