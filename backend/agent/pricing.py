"""
Estimated cost of an agent run, in US dollars, from the token counts the providers report.

Prices are USD per million tokens (input, output). Only prices taken from the providers' published
price lists are built in; any other model is "unknown" (cost None) until you add it with the
MODEL_PRICES environment variable, a JSON object, e.g.
    MODEL_PRICES={"gpt-5": [1.25, 10], "gemini-3-flash": [0.3, 2.5]}
Free engines (Vasco Cloud, Ollama, Vasco LLM on this machine) cost 0.
"""
import json
import os
from typing import Dict, Optional, Tuple

# Anthropic first-party API prices (per 1M tokens), from the Claude API reference (2026-11).
BUILTIN_PRICES: Dict[str, Tuple[float, float]] = {
    "claude-fable-5-2": (8.00, 40.00),
    "claude-fable-5-1": (10.00, 50.00),
    "claude-fable-5": (10.00, 50.00),
    "claude-opus-5-5": (4.00, 20.00),
    "claude-opus-5": (5.00, 25.00),
    "claude-opus-4-8": (5.00, 25.00),
    "claude-opus-4-7": (5.00, 25.00),
    "claude-opus-4-6": (5.00, 25.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-sonnet-5": (2.00, 10.00),
    "claude-sonnet-4-6": (3.00, 15.00),
    "claude-haiku-5-5": (0.10, 0.50),  # prompts up to 100K tokens
    "claude-haiku-4-5": (1.00, 5.00),
}
FREE_PROVIDERS = {"vasco_free", "ollama", "vasco_llm"}


def _overrides() -> Dict[str, Tuple[float, float]]:
    raw = os.getenv("MODEL_PRICES", "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return {str(k): (float(v[0]), float(v[1])) for k, v in data.items()}
    except (ValueError, TypeError, IndexError, KeyError):
        return {}


def price_of(model: str) -> Optional[Tuple[float, float]]:
    prices = {**BUILTIN_PRICES, **_overrides()}
    if model in prices:
        return prices[model]
    # Dated or suffixed variants ("gpt-5-2026-01-01", "claude-opus-5-5-fast"): longest known prefix.
    for known in sorted(prices, key=len, reverse=True):
        if model.startswith(known):
            return prices[known]
    return None


def estimate_cost(provider: str, model: str, input_tokens: int, output_tokens: int) -> Optional[float]:
    """Dollars for this usage, 0.0 for free engines, None when the model's price is unknown."""
    if provider in FREE_PROVIDERS:
        return 0.0
    price = price_of(model)
    if price is None:
        return None
    return round((input_tokens * price[0] + output_tokens * price[1]) / 1_000_000, 6)
