"""Routing tables in CLAUDE.md-style files (read-only): which work goes to which agent.

Only files listed under `routing_files` in the config are read, never a path from the browser.
Recognised shapes:
  - a pipe-table row whose first cell is the work and another cell names agents in backticks
  - a list line "- work -> `agent`" (also the arrow, a colon or a dash) naming agents in backticks
Everything shown goes through the secret filter. Files are size-capped.
"""
import hashlib
import hmac
import os
import re

from . import safeio
from .redact import redact

MAX_BYTES = 500000
MAX_ROUTES = 500
_TICK = re.compile(r"`([A-Za-z0-9][A-Za-z0-9._:@-]{0,78})`")
_SEPARATOR_ROW = re.compile(r"^\s*\|?[\s:|-]+\|?\s*$")
_BULLET = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.*)$")


def _clean(text):
    t = _TICK.sub(lambda m: m.group(1), text)
    return " ".join(t.replace("**", "").replace("__", "").split()).strip(" -:>→|")


def parse(text, source):
    """Routes found in one file's text: [{file, line, work, agents}]."""
    routes = []
    for n, line in enumerate(text.splitlines(), 1):
        if len(routes) >= MAX_ROUTES:
            break
        if len(line) > 2000:
            line = line[:2000]
        if line.count("|") >= 2 and not _SEPARATOR_ROW.match(line):
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            agents = [a for c in cells[1:] for a in _TICK.findall(c)]
            if len(cells) >= 2 and agents:
                routes.append({"file": source, "line": n, "work": _clean(cells[0]), "agents": _uniq(agents), "_raw": line})
            continue
        m = _BULLET.match(line)
        if m:
            body = m.group(1)
            agents = _TICK.findall(body)
            first = _TICK.search(body)
            if agents and first:
                work = _clean(body[: first.start()])
                if work:
                    routes.append({"file": source, "line": n, "work": work, "agents": _uniq(agents), "_raw": line})
    return routes


def _uniq(items):
    seen, out = set(), []
    for x in items:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


def line_hash(key, raw):
    """Keyed hash of a routing line: lets a client name a row to remove without ever holding its raw text."""
    return hmac.new(key, raw[:2000].encode("utf-8", "replace"), hashlib.sha256).hexdigest()[:32]


def load(cfg, key=None):
    """All routes from the configured files, plus per-file status. Output is redacted."""
    routes, files = [], []
    for index, path in enumerate(cfg.get("routing_files", [])):
        name = os.path.basename(path)
        text = safeio.read_text(path, MAX_BYTES)
        if text is None:
            files.append({"file": name, "ok": False})
            continue
        found = parse(text, name)
        for r in found:  # redact what is shown, not the whole file: bounded work per route
            raw = r.pop("_raw")
            r["index"] = index
            if key is not None:
                r["hash"] = line_hash(key, raw)
            r["work"] = redact(r["work"])
        files.append({"file": name, "ok": True, "routes": len(found)})
        routes.extend(found)
    return routes[:MAX_ROUTES], files
