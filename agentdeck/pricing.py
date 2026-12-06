"""Per-model price table and cost arithmetic. Every figure produced here is an ESTIMATE.

Defaults are the public list prices (USD per million tokens) as read from the vendor's public
pricing page on PRICES_READ_ON. They are a convenience, not a guarantee: the page changes, and
plans, discounts, batch, fast mode and regional pricing are not modelled. A model that is in
neither these defaults nor the config table has NO price: it is reported as "price unknown"
and is never guessed (matching is by exact model id, never by prefix).

Price entry keys (USD per million tokens): input, output, cache_read, cache_write_5m,
cache_write_1h. An optional "long" entry holds the prices used for prompts over LONG_PROMPT
tokens (only tiered models have one).
"""
import math

PRICES_READ_ON = "2026-12-06"
PRICES_SOURCE = "https://platform.claude.com/docs/en/about-claude/pricing"
KEYS = ("input", "output", "cache_read", "cache_write_5m", "cache_write_1h")

DEFAULT_PRICES = {
    "claude-opus-5-5": {"input": 4, "output": 20, "cache_read": 0.20, "cache_write_5m": 5, "cache_write_1h": 8},
    "claude-opus-5": {"input": 5, "output": 25, "cache_read": 0.50, "cache_write_5m": 6.25, "cache_write_1h": 10},
    "claude-sonnet-5-5": {"input": 2, "output": 10, "cache_read": 0.10, "cache_write_5m": 2.5, "cache_write_1h": 4},
    "claude-haiku-5-5": {
        "input": 0.10, "output": 0.50, "cache_read": 0.01, "cache_write_5m": 0.125, "cache_write_1h": 0.20,
        "long": {"input": 0.50, "output": 2.50, "cache_read": 0.05, "cache_write_5m": 0.625, "cache_write_1h": 1},
    },
}
# Context windows in tokens, from the same page (1M for 4.6+ models other than Haiku 5.5, whose
# window the page does not state, so it is left out and shows as "window unknown").
DEFAULT_WINDOWS = {"claude-opus-5-5": 1000000, "claude-opus-5": 1000000, "claude-sonnet-5-5": 1000000}


def _finite(v):
    try:
        return math.isfinite(v)
    except OverflowError:  # an int too large to convert to a float
        return False


def validate_prices(table):
    """Return an error string, or None. Used by config validation."""
    if not isinstance(table, dict):
        return "prices must be an object of model id -> price entry"
    for model, entry in table.items():
        if not isinstance(model, str) or not model or not isinstance(entry, dict):
            return "each price entry must be an object keyed by a model id"
        for k, v in entry.items():
            if k == "long":
                err = validate_prices({model: v}) if isinstance(v, dict) else "long must be an object"
                if err:
                    return err
                continue
            if k not in KEYS:
                return "unknown price key %r for %s" % (k, model)
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not _finite(v) or v < 0:
                return "price %s.%s must be a number >= 0" % (model, k)
        if [k for k in KEYS if k not in entry]:
            return "price entry for %s needs all of: %s" % (model, ", ".join(KEYS))
    return None


def table(cfg_prices):
    """Defaults, overridden per model by the user's config entries."""
    out = dict(DEFAULT_PRICES)
    out.update(cfg_prices or {})
    return out


def windows(cfg_windows):
    out = dict(DEFAULT_WINDOWS)
    out.update(cfg_windows or {})
    return out


def price_for(prices, model_key):
    """Price entry for 'model' or 'model|long', or None when unknown (never guessed)."""
    model, _, tier = model_key.partition("|")
    entry = prices.get(model)
    if not isinstance(entry, dict):
        return None
    if tier == "long" and isinstance(entry.get("long"), dict):
        return entry["long"]
    return entry


def cost(prices, model_key, row):
    """USD estimate for one usage row [in, out, cache_read, cache_write_5m, cache_write_1h, msgs]
    or None when the model has no price."""
    p = price_for(prices, model_key)
    if p is None:
        return None
    inp, out, cr, w5, w1 = row[:5]
    return (inp * p["input"] + out * p["output"] + cr * p["cache_read"]
            + w5 * p["cache_write_5m"] + w1 * p["cache_write_1h"]) / 1e6
