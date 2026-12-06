"""Configuration: defaults, optional JSON file, validation. Nothing here is site specific."""
import json
import math
import os
import re

from . import pricing


GROUP_NAMES = ("main", "sub-orchestrator", "review", "specialist", "bridge", "plugin", "builtin")

DEFAULTS = {
    "claude_home": "~/.claude",
    "port": 8765,
    "live_seconds": 120,
    "max_sessions": 200,
    "concurrency_cap": None,  # None = gauge off
    "boards": [],  # [{"title": "...", "path": "~/notes/*.md"}]
    "allowed_hosts": [],  # extra Host header values, e.g. for an unusual tunnel port
    # status rules (A1). A run counts as "running" if written within live_seconds (or it has an
    # open tool / a running child), "stale" once quiet for stale_minutes.
    "stale_minutes": 10,
    "session_active_minutes": 30,  # a session is "active" if written this recently
    "long_run_minutes": 30,  # a running run older than this is flagged as unusually long
    "tool_open_minutes": 5,  # a non-spawn tool call open this long is flagged
    "permission_seconds": 30,  # an open tool quiet this long may be waiting on a permission prompt
    "many_errors": 5,  # failed tool calls in one run before it is flagged
    # agent graph grouping: exact name -> group, then regex rules (first match), then structure decides
    "agent_groups": {},
    "agent_group_patterns": [],  # [{"pattern": "(?i)review", "group": "review"}]
    "routing_files": [],  # CLAUDE.md-style files whose routing tables are shown (read-only)
    "extra_agent_dirs": [],  # more directories of agent .md files (for example another plugin's agents/)
    "read_only": False,  # true refuses every edit (same as --read-only)
    "data_dir": "~/.agentdeck",  # where backups/ and trash/ of edited files go (0700)
    "graph_layout": {"pins": {}, "hidden": []},  # saved from the graph view: pinned positions, hidden agents
    "socket": None,  # path of a Unix socket to listen on instead of TCP (mode 0600)
    # WSL: a Windows browser reaches us through the localhost relay, a root-owned socket with no process
    # (or one missing from this Linux's table), so the same-user check cannot match it. null/true = accept
    # that relay (uid 0 or not found) on WSL only; false = refuse it.
    "allow_wsl_windows_clients": None,
    # tokens and cost (estimates). Entries here override the built-in price table per model id;
    # see agentdeck/pricing.py for the shape. A model with no price shows "price unknown".
    "prices": {},
    "context_windows": {},  # model id -> context window in tokens (for the context-fill gauge)
    "budget": None,  # {"period": "day"|"week", "tokens": N and/or "usd": X}; rolling 24 h / 7 d
    "search_max_files": 200,
    "search_max_bytes_per_file": 5000000,
}


class ConfigError(ValueError):
    pass


def _finite(v):
    """math.isfinite, but an int too large for a float (OverflowError) counts as not finite."""
    try:
        return math.isfinite(v)
    except OverflowError:
        return False


def default_config_path():
    env = os.environ.get("AGENTDECK_CONFIG")
    if env:
        return os.path.expanduser(env)
    return os.path.expanduser("~/.config/agentdeck/config.json")


def _check(cfg):
    def need(key, types, allow_none=False):
        v = cfg[key]
        if v is None and allow_none:
            return
        if isinstance(v, bool) or not isinstance(v, types):
            raise ConfigError("config key %r has the wrong type" % key)

    need("claude_home", str)
    need("port", int)
    need("live_seconds", int)
    need("max_sessions", int)
    need("concurrency_cap", int, allow_none=True)
    need("boards", list)
    need("allowed_hosts", list)
    for k in ("stale_minutes", "session_active_minutes", "long_run_minutes", "tool_open_minutes",
              "permission_seconds", "many_errors", "live_seconds", "max_sessions"):
        need(k, int)
        if cfg[k] < 1:
            raise ConfigError("config key %r must be at least 1" % k)
    need("prices", dict)
    err = pricing.validate_prices(cfg["prices"])
    if err:
        raise ConfigError(err)
    need("context_windows", dict)
    for m, w in cfg["context_windows"].items():
        if not isinstance(m, str) or isinstance(w, bool) or not isinstance(w, int) or w < 1:
            raise ConfigError("context_windows must map model ids to positive integers")
    b = cfg["budget"]
    if b is not None:
        if not isinstance(b, dict) or set(b) - {"period", "tokens", "usd"} or b.get("period") not in ("day", "week"):
            raise ConfigError("budget needs a 'period' of day or week and 'tokens' and/or 'usd'")
        if b.get("tokens") is None and b.get("usd") is None:
            raise ConfigError("budget needs 'tokens' and/or 'usd'")
        for k in ("tokens", "usd"):
            v = b.get(k)
            if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float)) or not _finite(v) or v <= 0):
                raise ConfigError("budget %s must be a positive number" % k)
    need("agent_groups", dict)
    need("agent_group_patterns", list)
    for name, g in cfg["agent_groups"].items():
        if not isinstance(name, str) or g not in GROUP_NAMES:
            raise ConfigError("agent_groups: each group must be one of %s" % ", ".join(GROUP_NAMES))
    for rule in cfg["agent_group_patterns"]:
        if not isinstance(rule, dict) or set(rule) != {"pattern", "group"} or not isinstance(rule["pattern"], str) \
                or len(rule["pattern"]) > 200:
            raise ConfigError("each agent_group_patterns entry needs a short string 'pattern' and a 'group'")
        if rule["group"] not in GROUP_NAMES:
            raise ConfigError("agent_group_patterns: group must be one of %s" % ", ".join(GROUP_NAMES))
        try:
            re.compile(rule["pattern"])
        except re.error as exc:
            raise ConfigError("agent_group_patterns: bad pattern: %s" % exc)
    for key in ("routing_files", "extra_agent_dirs"):
        need(key, list)
        if not all(isinstance(x, str) and x for x in cfg[key]):
            raise ConfigError("%s entries must be non-empty strings" % key)
    if not isinstance(cfg["read_only"], bool):
        raise ConfigError("config key 'read_only' must be true or false")
    need("data_dir", str)
    if not cfg["data_dir"]:
        raise ConfigError("data_dir must be a path")
    gl = cfg["graph_layout"]
    if not isinstance(gl, dict) or set(gl) - {"pins", "hidden"} or not isinstance(gl.get("pins", {}), dict) \
            or not isinstance(gl.get("hidden", []), list):
        raise ConfigError("graph_layout needs 'pins' (an object) and 'hidden' (a list)")
    for name, xy in gl.get("pins", {}).items():
        if (not isinstance(name, str) or not isinstance(xy, dict) or set(xy) != {"x", "y"}
                or any(isinstance(v, bool) or not isinstance(v, (int, float)) or not _finite(v) for v in xy.values())):
            raise ConfigError("graph_layout pins map names to {x, y} numbers")
    if not all(isinstance(h, str) for h in gl.get("hidden", [])):
        raise ConfigError("graph_layout hidden entries must be names")
    need("socket", str, allow_none=True)
    if cfg["allow_wsl_windows_clients"] is not None and not isinstance(cfg["allow_wsl_windows_clients"], bool):
        raise ConfigError("allow_wsl_windows_clients must be true, false or null")
    if cfg["socket"] is not None and not cfg["socket"]:
        raise ConfigError("socket must be a path or null")
    need("search_max_files", int)
    need("search_max_bytes_per_file", int)
    if not 0 <= cfg["port"] <= 65535:
        raise ConfigError("port out of range")
    if cfg["concurrency_cap"] is not None and cfg["concurrency_cap"] < 1:
        raise ConfigError("concurrency_cap must be at least 1 or null")
    for b in cfg["boards"]:
        if not isinstance(b, dict) or not isinstance(b.get("path"), str):
            raise ConfigError("each board needs a string 'path'")
        if "title" in b and not isinstance(b["title"], str):
            raise ConfigError("board title must be a string")
    for h in cfg["allowed_hosts"]:
        if not isinstance(h, str):
            raise ConfigError("allowed_hosts entries must be strings")
    return cfg


def expand(value):
    """~ and $VARS in a path-like string. An unset variable is left as written."""
    return os.path.expanduser(os.path.expandvars(value))


def _expand_paths(cfg):
    if isinstance(cfg.get("claude_home"), str):
        cfg["claude_home"] = expand(cfg["claude_home"])
    if isinstance(cfg.get("socket"), str):
        cfg["socket"] = expand(cfg["socket"])
    if isinstance(cfg.get("data_dir"), str):
        cfg["data_dir"] = expand(cfg["data_dir"])
    for key in ("routing_files", "extra_agent_dirs"):
        if isinstance(cfg.get(key), list):
            cfg[key] = [expand(x) if isinstance(x, str) else x for x in cfg[key]]
    if isinstance(cfg.get("boards"), list):
        cfg["boards"] = [dict(b, path=expand(b["path"])) if isinstance(b, dict) and isinstance(b.get("path"), str) else b
                         for b in cfg["boards"]]
    return cfg


def validate_port(n):
    """Port for the --port override: a real, bindable port (0 is not accepted from the CLI)."""
    if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= 65535:
        raise ConfigError("port must be between 1 and 65535")
    return n


def load(path=None):
    """Load config. A missing default file is fine; a missing explicit file is an error."""
    cfg = dict(DEFAULTS)
    explicit = path is not None
    p = os.path.expanduser(path) if explicit else default_config_path()
    if os.path.exists(p):
        with open(p, "r", encoding="utf-8") as fh:
            try:
                data = json.load(fh)
            except ValueError as exc:
                raise ConfigError("config is not valid JSON: %s" % exc)
        if not isinstance(data, dict):
            raise ConfigError("config must be a JSON object")
        unknown = set(data) - set(DEFAULTS)
        if unknown:
            raise ConfigError("unknown config keys: %s" % ", ".join(sorted(unknown)))
        cfg.update(data)
    elif explicit:
        raise ConfigError("config file not found: %s" % p)
    return _check(_expand_paths(cfg))
