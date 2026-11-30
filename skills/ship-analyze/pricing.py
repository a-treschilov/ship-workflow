"""Offline estimates using public standard token prices per million tokens."""

import json
import math
from pathlib import Path

# Input, cache read, cache write, output. Public prices checked 2026-11-30.
# https://developers.openai.com/api/docs/pricing
# https://platform.claude.com/docs/en/about-claude/pricing
# https://docs.z.ai/guides/overview/pricing
# https://api-docs.deepseek.com/quick_start/pricing/
RATES = {
    "gpt-6.2-sol": (2, .1, 2.5, 10), "gpt-6.2-astra": (8, .4, 10, 40),
    "gpt-6-astra": (10, 1, 12.5, 50), "gpt-6.1-terra": (1, .05, 1.25, 5),
    "gpt-6-luna": (.1, .01, .125, .5),
    "claude-opus-5-5": (4, .2, 5, 20), "claude-sonnet-5-5": (2, .1, 2.5, 10),
    "claude-haiku-5-5": (.1, .01, .125, .5),
    "glm-5.3": (1.4, .26, 1.4, 4.4), "glm-5.3-flash": (.15, .03, .15, .5),
    "deepseek-v4-flash": (.3, .006, .3, 1.2), "deepseek-v4-pro": (1.32, .044, 1.32, 3.96),
}
FIELDS = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")


def rates_for(workspace):
    rates = dict(RATES)
    path = Path(workspace) / ".agents/model-pricing.json"
    try:
        overrides = json.loads(path.read_text())
        for model, values in overrides.items():
            if isinstance(values, dict) and all(type(values.get(f)) in (int, float) and math.isfinite(values[f]) and values[f] >= 0 for f in FIELDS):
                rates[model] = tuple(values[f] for f in FIELDS)
    except (OSError, ValueError, AttributeError):
        pass
    return rates


def calculate(items, expected, complete, rates):
    total = 0.0
    priced = 0
    reasons = set()
    for item in items:
        models = item.get("models") or []
        model = models[0].rsplit("/", 1)[-1].split("[", 1)[0] if len(models) == 1 else None
        rate = rates.get(models[0]) if len(models) == 1 else None
        rate = rate or rates.get(model)
        usage = item.get("usage") or {}
        values = [usage.get(field) for field in FIELDS]
        if rate is None or any(type(value) is not int or value < 0 for value in values):
            reasons.add("Unknown model, price or token counters")
            continue
        if item.get("host") == "codex":
            values[0] -= values[2]
            if values[0] < 0:
                reasons.add("Cache write exceeds uncached input")
                continue
        threshold = 100000 if model == "claude-haiku-5-5" else 272000 if model and model.startswith("gpt-6") else None
        if threshold and sum(values[:3]) > threshold:
            multipliers = (5, 5, 5, 5) if model == "claude-haiku-5-5" else (2, 2, 2, 1.5)
            rate = tuple(value * multiplier for value, multiplier in zip(rate, multipliers))
        total += sum(value * price for value, price in zip(values, rate)) / 1_000_000
        priced += 1
    is_complete = bool(complete and type(expected) is int and expected > 0 and priced == expected)
    if not is_complete:
        reasons.add("Request coverage or pricing incomplete")
    return {"estimated_usd": total if is_complete else None, "known_usd": total if priced else None,
            "priced_requests": priced, "complete": is_complete, "reasons": sorted(reasons)}
