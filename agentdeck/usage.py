"""Token accounting and cost ESTIMATES from the per-message usage already parsed per transcript.

Each distinct message id is counted once (see transcripts._add_usage). Cost comes from the price
table in pricing.py; a model without a price contributes tokens but no cost, and is reported in
`unknownModels`. Nothing here is a bill: every cost field is an estimate.
"""
from . import pricing as P
from . import transcripts as T

TOP_N = 10
BURN_BINS = 24


def _tok(row):
    inp, out, cr, w5, w1 = row[:5]
    return {"input": inp, "output": out, "cacheRead": cr, "cacheWrite": w5 + w1,
            "total": inp + out + cr + w5 + w1}


def _add(a, b):
    for i in range(6):
        a[i] += b[i]


def _group(runs, lo, hi, keyfn):
    """{group: {model_key: row}} over usage buckets with lo <= bucket < hi."""
    out = {}
    for r in runs:
        g = keyfn(r)
        if g is None:
            continue
        for t, models in r["_s"]["usage"].items():
            if lo <= t < hi:
                for mk, row in models.items():
                    _add(out.setdefault(g, {}).setdefault(mk, [0] * 6), row)
    return out


def _value(prices, rows):
    """Tokens and estimated cost for {model_key: row}. costUsd is None if nothing was priced."""
    tot, priced, cost_sum, partial = [0] * 6, 0, 0.0, False
    for mk, row in rows.items():
        _add(tot, row)
        c = P.cost(prices, mk, row)
        if c is None:
            partial = partial or sum(row[:5]) > 0
        else:
            priced += 1
            cost_sum += c
    return {"tokens": _tok(tot), "costUsd": round(cost_sum, 6) if priced else None, "partial": partial}


def _all(runs, lo, hi):
    return _group(runs, lo, hi, lambda r: "all").get("all", {})


def _ranked(prices, groups, label=None, n=TOP_N):
    rows = []
    for g, models in groups.items():
        v = _value(prices, models)
        v["name"] = label(g) if label else g
        v["id"] = g
        rows.append(v)
    rows.sort(key=lambda v: (v["costUsd"] is None, -(v["costUsd"] or 0), -v["tokens"]["total"]))
    return rows[:n]


def build(cfg, runs, sessions, now, span):
    prices = P.table(cfg["prices"])
    lo, hi, plo = now - span, now + T.BUCKET_SECONDS, now - 2 * span
    cur, prev = _value(prices, _all(runs, lo, hi)), _value(prices, _all(runs, plo, lo))
    t = cur["tokens"]
    denom = t["input"] + t["cacheRead"] + t["cacheWrite"]
    model_groups = {}
    for r in runs:
        for b, models in r["_s"]["usage"].items():
            if lo <= b < hi:
                for mk, row in models.items():
                    _add(model_groups.setdefault(mk.partition("|")[0], {}).setdefault(mk, [0] * 6), row)
    unknown = sorted(m for m, rows in model_groups.items()
                     if any(P.price_for(prices, mk) is None and sum(row[:5]) > 0 for mk, row in rows.items()))
    width = span / float(BURN_BINS)
    bins = [{} for _ in range(BURN_BINS)]
    for r in runs:
        for b, models in r["_s"]["usage"].items():
            if lo <= b < hi:
                i = min(BURN_BINS - 1, int((b - lo) // width))
                for mk, row in models.items():
                    _add(bins[i].setdefault(mk, [0] * 6), row)
    burn = []
    for i, rows in enumerate(bins):
        v = _value(prices, rows)
        burn.append({"t": lo + i * width, "tokens": v["tokens"]["total"], "costUsd": v["costUsd"]})
    windows = P.windows(cfg["context_windows"])
    fill = []
    for s in sessions:
        lp = s["_s"]["last_prompt"]
        if s.get("active") and lp:
            w = windows.get(lp[0])
            fill.append({"sessionId": s["id"], "name": s["description"], "model": lp[0], "promptTokens": lp[1],
                         "window": w, "pct": round(100.0 * lp[1] / w, 1) if w else None})
    fill.sort(key=lambda f: -(f["pct"] if f["pct"] is not None else -1))
    sess_name = {s["id"]: s["description"] for s in sessions}
    return {
        "estimate": True, "pricesAsOf": P.PRICES_READ_ON, "priceSource": P.PRICES_SOURCE,
        "window": None, "now": now,
        "totals": cur, "previous": prev,
        "cacheHitRate": round(100.0 * t["cacheRead"] / denom, 1) if denom else None,
        "byModel": _ranked(prices, model_groups),
        "byProject": _ranked(prices, _group(runs, lo, hi, lambda r: r.get("project"))),
        "bySession": _ranked(prices, _group(runs, lo, hi, lambda r: r["sessionId"]), lambda g: sess_name.get(g, g)),
        "byAgent": _ranked(prices, _group(runs, lo, hi, lambda r: r["agentType"])),
        "burn": burn, "contextFill": fill[:TOP_N], "unknownModels": unknown,
    }


def run_value(cfg, run):
    """All-time tokens and estimated cost of one run (for the run tables)."""
    rows = {}
    for models in run["_s"]["usage"].values():
        for mk, row in models.items():
            _add(rows.setdefault(mk, [0] * 6), row)
    return _value(P.table(cfg["prices"]), rows)


def budget_status(cfg, runs, now):
    """Gauge for the optional budget over a rolling day or week, or None when none is configured."""
    b = cfg["budget"]
    if not b:
        return None
    span = 86400 if b["period"] == "day" else 7 * 86400
    v = _value(P.table(cfg["prices"]), _all(runs, now - span, now + T.BUCKET_SECONDS))
    gauges, crossed = [], False
    for kind, used in (("tokens", v["tokens"]["total"]), ("usd", v["costUsd"])):
        limit = b.get(kind)
        if limit is None:
            continue
        pct = None if used is None else round(100.0 * used / limit, 1)
        crossed = crossed or (pct is not None and pct >= 100)
        gauges.append({"kind": kind, "used": used, "limit": limit, "pct": pct})
    return {"period": b["period"], "estimate": True, "partial": v["partial"], "crossed": crossed, "gauges": gauges}
