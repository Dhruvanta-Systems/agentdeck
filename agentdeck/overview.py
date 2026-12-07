"""Run collection, status rules, KPIs, attention items and the live feed (all read-only).

A "run" is one main session or one subagent transcript. Status rules (all thresholds are
config keys, none is hard-coded here):
  done     the last record is an assistant turn that ended, or the meta file says finished
  running  not done, and written within stale_minutes (or a child run is running)
  stale    not done, and quiet for stale_minutes or longer
A session is "active" if it was written within session_active_minutes.
"""
import json
import os
import re

from . import routing as R
from . import transcripts as T
from . import usage as U

WINDOWS = {"1h": 3600, "6h": 6 * 3600, "24h": 24 * 3600, "7d": 7 * 24 * 3600}
MAX_FEED = 500


def is_headless(summary):
    """Headless (claude -p / SDK) sessions carry an entrypoint such as sdk-cli, sdk-ts, sdk-py."""
    ep = summary.get("entrypoint")
    return isinstance(ep, str) and ep.startswith("sdk")


def run_state(s, now, cfg, finished=False, child_running=False, main=False):
    if child_running:
        return "running"
    if finished or s["last_event"] == "assistant_end":
        # A main session keeps being written after its last turn ends (hook summaries, queued prompts, a /loop
        # timer firing), so a recent write means it is between turns, not finished.
        if main and now - s["mtime"] < cfg["stale_minutes"] * 60:
            return "idle"
        return "done"
    if now - s["mtime"] >= cfg["stale_minutes"] * 60:
        return "stale"
    return "running"


def _meta(path):
    try:
        with open(path[:-6] + ".meta.json", "r", encoding="utf-8") as fh:
            m = json.load(fh)
            return m if isinstance(m, dict) else {}
    except (OSError, ValueError):
        return {}


def _run(rid, sid, kind, agent_type, desc, s, state, headless, parent=None):
    first, last = s["first_ts"], s["last_ts"] or s["mtime"]
    return {
        "id": rid, "sessionId": sid, "kind": kind, "agentType": agent_type, "description": desc,
        "state": state, "mtime": s["mtime"], "firstTs": first, "lastTs": last,
        "duration": max(0.0, last - first) if first else 0.0,
        "toolCalls": s["tool_calls"], "errorCount": s["error_count"], "lastAction": s["last_action"],
        "model": s["model"], "headless": headless, "parentType": parent, "_s": s,
    }


def collect(store, now, since, session=None, headless=False):
    """Runs whose file was written at or after `since`. Returns (runs, sessions)."""
    cfg = store.cfg
    runs, sessions = [], []
    for mtime, proj, sid, path in store._session_files()[: cfg["max_sessions"]]:
        if session is not None and sid != session:
            continue
        s = T.summarize_file(path)
        if s is None:
            continue
        hl = is_headless(s)
        if hl and not headless:
            continue
        subs = []
        files = store._subagent_files(proj, sid)
        mt = {}
        for fp in files:
            try:
                mt[fp] = os.stat(fp).st_mtime
            except OSError:
                pass
        if any(m >= since for m in mt.values()):
            # who spawned whom needs every sibling's spawns, even ones outside the window
            owners = {sp["toolUseId"]: "session" for sp in s["spawns"]}
            infos = {}
            for fp in mt:
                ss = T.summarize_file(fp)
                if ss is None:
                    continue
                meta = _meta(fp)
                aid = os.path.basename(fp)[len("agent-"):-len(".jsonl")]
                at = T._short(meta.get("agentType"), 80) if isinstance(meta.get("agentType"), str) else "agent"
                infos[fp] = (aid, at, meta, ss)
                for sp in ss["spawns"]:
                    owners[sp["toolUseId"]] = at
            for fp, (aid, at, meta, ss) in infos.items():
                if mt[fp] < since:
                    continue
                desc = meta.get("description") if isinstance(meta.get("description"), str) else ""
                subs.append(_run(sid + "/" + aid, sid, "agent", at, T._short(desc, 160), ss,
                                 run_state(ss, now, cfg, finished=meta.get("finished") is True), hl,
                                 parent=owners.get(meta.get("toolUseId"), "session")))
        for r in subs:
            r["project"] = proj
        child_running = any(r["state"] == "running" for r in subs)
        if mtime >= since or subs:
            title = s["title"] or s["first_prompt"] or sid
            main = _run(sid, sid, "session", "session", T._short(title, 160), s,
                        run_state(s, now, cfg, child_running=child_running, main=True), hl)
            main["active"] = (now - mtime) <= cfg["session_active_minutes"] * 60
            main["cwd"] = s["cwd"]
            main["project"] = proj
            if mtime >= since:
                runs.append(main)
            runs.extend(subs)
            sessions.append(main)
    return runs, sessions


def _attention(r, now, cfg):
    s, out = r["_s"], []
    if r["state"] in ("done", "idle"):
        return out

    def item(kind, severity, text):
        out.append({"id": kind + ":" + r["id"], "kind": kind, "severity": severity, "text": text,
                    "runId": r["id"], "sessionId": r["sessionId"], "agentType": r["agentType"],
                    "ts": r["lastTs"]})

    if s["waiting"]:
        item("waiting", "high", "Waiting for your answer (%s)" % s["waiting"]["tool"])
    blocking = [o for o in s["open_tools"].values()
                if o["name"] not in T.SPAWN_TOOLS and o["name"] not in T.USER_WAIT_TOOLS]
    if blocking:
        oldest = min(o["ts"] or r["mtime"] for o in blocking)
        age = now - oldest
        if age >= cfg["tool_open_minutes"] * 60:
            item("tool_open", "medium", "A tool call has been open for %d min" % (age // 60))
        elif age >= cfg["permission_seconds"] and s["last_event"] == "assistant_tool":
            item("permission", "high", "May be waiting for a permission prompt")
    if r["state"] == "stale":
        item("stale", "medium", "Quiet for %d min" % ((now - r["mtime"]) // 60))
    if r["errorCount"] >= cfg["many_errors"]:
        item("errors", "medium", "%d failed tool calls" % r["errorCount"])
    if r["state"] == "running" and r["duration"] >= cfg["long_run_minutes"] * 60:
        item("long", "low", "Running for %d min" % (r["duration"] // 60))
    return out


def _public(r, cfg=None):
    out = {k: v for k, v in r.items() if not k.startswith("_")}
    if cfg is not None:
        v = U.run_value(cfg, r)
        out["tokens"], out["costUsd"], out["costPartial"] = v["tokens"]["total"], v["costUsd"], v["partial"]
    return out


def _totals(runs):
    calls = sum(r["toolCalls"] for r in runs)
    errs = sum(r["errorCount"] for r in runs)
    return len(runs), calls, errs


def overview(store, window, session=None, headless=False):
    now, cfg = store.clock(), store.cfg
    span = WINDOWS[window]
    runs, sessions = collect(store, now, now - 2 * span, session, headless)
    cur = [r for r in runs if r["mtime"] >= now - span]
    prev = [r for r in runs if r["mtime"] < now - span]
    n, calls, errs = _totals(cur)
    pn, pcalls, perrs = _totals(prev)
    rate = round(100.0 * errs / calls, 1) if calls else 0.0
    prate = round(100.0 * perrs / pcalls, 1) if pcalls else 0.0
    running = [r for r in runs if r["state"] == "running"]
    attention = []
    for r in cur:
        attention.extend(_attention(r, now, cfg))
    order = {"high": 0, "medium": 1, "low": 2}
    attention.sort(key=lambda a: (order[a["severity"]], -(a["ts"] or 0)))
    active = {}
    for r in running:
        a = active.setdefault(r["agentType"], {"agentType": r["agentType"], "count": 0, "lastAction": None})
        a["count"] += 1
        a["lastAction"] = a["lastAction"] or r["lastAction"]
    recent = sorted(cur, key=lambda r: -r["mtime"])[:15]
    usage = U.build(cfg, runs, sessions, now, span)
    budget = None
    if cfg["budget"]:
        bspan = 86400 if cfg["budget"]["period"] == "day" else 7 * 86400
        bruns, _ = collect(store, now, now - bspan, None, True)  # spend is spend: all sessions
        budget = U.budget_status(cfg, bruns, now)
        if budget and budget["crossed"]:
            attention.insert(0, {"id": "budget:" + budget["period"], "kind": "budget", "severity": "high",
                                 "text": "Budget crossed for the last %s (estimate)" % budget["period"],
                                 "runId": None, "sessionId": None, "agentType": "budget", "ts": now})
    return {
        "window": window, "now": now,
        "kpi": {
            "runningNow": len(running),
            "activeSessions": sum(1 for x in sessions if x.get("active")),
            "runsInWindow": n, "prevRunsInWindow": pn,
            "errorRate": rate, "prevErrorRate": prate,
            "toolCalls": calls, "failedToolCalls": errs,
        },
        "attention": attention,
        "activeAgents": sorted(active.values(), key=lambda a: -a["count"]),
        "recentRuns": [_public(r, cfg) for r in recent],
        "usage": {"tokens": usage["totals"]["tokens"]["total"], "prevTokens": usage["previous"]["tokens"]["total"],
                  "costUsd": usage["totals"]["costUsd"], "prevCostUsd": usage["previous"]["costUsd"],
                  "costPartial": usage["totals"]["partial"], "cacheHitRate": usage["cacheHitRate"],
                  "unknownModels": usage["unknownModels"], "estimate": True},
        "budget": budget,
    }


def usage_view(store, window, session=None, headless=False):
    now, cfg = store.clock(), store.cfg
    span = WINDOWS[window]
    runs, sessions = collect(store, now, now - 2 * span, session, headless)
    out = U.build(cfg, runs, sessions, now, span)
    out["window"] = window
    return out


def feed(store, window, session=None, headless=False, limit=100):
    now = store.clock()
    runs, _ = collect(store, now, now - WINDOWS[window], session, headless)
    lines = []
    for r in runs:
        for f in r["_s"]["feed"]:
            if f["ts"] is not None and f["ts"] >= now - WINDOWS[window]:
                lines.append({"ts": f["ts"], "runId": r["id"], "sessionId": r["sessionId"],
                              "agentType": r["agentType"], "tool": f["tool"],
                              "summary": f["summary"], "error": f["error"]})
    lines.sort(key=lambda x: -x["ts"])
    return {"window": window, "now": now, "lines": lines[: max(1, min(limit, MAX_FEED))]}


# ---- messages -------------------------------------------------------------
MESSAGE_KINDS = ("dispatch", "result", "message")


def messages(store, window, session=None, headless=False, kind=None, agent=None, limit=100):
    """Dispatch prompts, agent results and agent-to-agent messages, newest first."""
    now = store.clock()
    since = now - WINDOWS[window]
    runs, _ = collect(store, now, since, session, headless)
    out, names = [], set()
    for r in runs:
        for m in r["_s"]["messages"]:
            if m["ts"] is None or m["ts"] < since:
                continue
            frm, to = (m.get("from"), r["agentType"]) if m["kind"] == "result" else (r["agentType"], m["to"])
            names.update(x for x in (frm, to) if x)
            if (kind and m["kind"] != kind) or (agent and agent not in (frm, to)):
                continue
            out.append({"ts": m["ts"], "kind": m["kind"], "from": frm, "to": to, "text": m["text"],
                        "status": m["status"], "runId": r["id"], "sessionId": r["sessionId"]})
    out.sort(key=lambda x: -x["ts"])
    return {"window": window, "now": now, "agents": sorted(names)[:200],
            "messages": out[: max(1, min(limit, MAX_FEED))]}


# ---- agent graph ----------------------------------------------------------
GROUPS = ("main", "sub-orchestrator", "review", "specialist", "bridge", "plugin", "builtin")
MAX_NODES = 200
MAX_EDGES = 600
MIN_DECLARED_NAME = 4  # shorter names would match ordinary words in descriptions


def agent_group(name, entry, cfg):
    """Group for one agent: config map, then regex patterns (first match), then structure."""
    g = cfg["agent_groups"].get(name)
    if g:
        return g
    for rule in cfg["agent_group_patterns"]:
        if re.search(rule["pattern"], name):
            return rule["group"]
    if name == "session":
        return "main"
    if entry is not None and entry.get("source") == "builtin":
        return "builtin"
    if (entry is not None and entry.get("source") == "plugin") or ":" in name:
        return "plugin"
    if entry is not None and any(t in T.SPAWN_TOOLS for t in entry["tools"]):
        return "sub-orchestrator"
    return "specialist"


def declared_links(catalogue):
    """(from, to) where the description of `from` names another agent. Whole-word match only."""
    names = [a["name"] for a in catalogue if len(a["name"]) >= MIN_DECLARED_NAME]
    out = []
    for a in catalogue:
        desc = a["description"] or ""
        for n in names:
            if n != a["name"] and re.search(r"(?<![\w-])" + re.escape(n) + r"(?![\w-])", desc):
                out.append((a["name"], n))
    return out


def _resolve(name, known):
    """Map a name used in a routing table to a catalogue name (plugin agents may be written bare)."""
    if name in known:
        return name
    hits = [k for k in known if k.endswith(":" + name)]
    return hits[0] if len(hits) == 1 else name


def graph(store, window, session=None, headless=False):
    now, cfg = store.clock(), store.cfg
    runs, _ = collect(store, now, now - WINDOWS[window], session, headless)
    cat = {}
    for a in store.catalogue(builtins=True):
        cat.setdefault(a["name"], a)
    routes, _files = R.load(cfg)
    nodes, edges = {}, {}

    def node(name):
        n = nodes.get(name)
        if n is None:
            e = cat.get(name)
            n = nodes[name] = {"id": name, "label": name, "group": agent_group(name, e, cfg),
                               "runs": 0, "running": 0, "errors": 0, "toolCalls": 0,
                               "known": name in cat or name == "session",
                               "description": (e["description"][:300] if e else ""),
                               "source": e["source"] if e else None}
        return n

    node("session")
    for r in runs:
        if r["kind"] == "session":
            n = node("session")
        else:
            n = node(r["agentType"])
            k = ("observed", r["parentType"] or "session", r["agentType"])
            edges[k] = edges.get(k, 0) + 1
            node(r["parentType"] or "session")
        n["runs"] += 1
        n["running"] += 1 if r["state"] == "running" else 0
        n["errors"] += r["errorCount"]
        n["toolCalls"] += r["toolCalls"]
    for a, b in declared_links(list(cat.values())):
        node(a)
        node(b)
        edges.setdefault(("declared", a, b), 0)
    for rt in routes:  # a routing table is the main session's declared hand-offs
        for name in rt["agents"]:
            name = _resolve(name, cat)
            node(name)
            edges.setdefault(("declared", "session", name), 0)
    ns = sorted(nodes.values(), key=lambda n: (GROUPS.index(n["group"]) if n["group"] in GROUPS else 99, n["id"]))
    keep = set(n["id"] for n in ns[:MAX_NODES])
    es = [{"kind": k, "from": f, "to": t, "count": c} for (k, f, t), c in sorted(edges.items())
          if f in keep and t in keep][:MAX_EDGES]
    return {"window": window, "now": now, "groups": list(GROUPS), "nodes": ns[:MAX_NODES], "edges": es,
            "layout": cfg["graph_layout"], "agentGroups": cfg["agent_groups"]}


# ---- insights and routing checks -------------------------------------------
_WORD = re.compile(r"[a-z][a-z0-9-]{3,}")
MAX_OVERLAP_AGENTS = 300
OVERLAP_MIN = 0.6
IDLE_CHECK_WINDOWS = ("24h", "7d")


def _median(xs):
    xs = sorted(xs)
    n = len(xs)
    return 0.0 if not n else (xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2.0)


def _overlaps(cat):
    """Agent pairs whose descriptions share most of their words (Jaccard >= OVERLAP_MIN)."""
    items = []
    for a in cat[:MAX_OVERLAP_AGENTS]:
        if a.get("source") == "builtin":
            continue
        words = set(_WORD.findall((a["description"] or "").lower()))
        if len(words) >= 6:
            items.append((a["name"], words))
    out = []
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            u = len(items[i][1] | items[j][1])
            sim = len(items[i][1] & items[j][1]) / float(u) if u else 0.0
            if sim >= OVERLAP_MIN:
                out.append((items[i][0], items[j][0], round(sim, 2)))
    out.sort(key=lambda x: -x[2])
    return out[:20]


def routing_checks(cat, routes, used, window):
    """Checks tying routing tables, the catalogue and what actually ran together."""
    known = set(a["name"] for a in cat)
    checks = []
    routed = set(_resolve(n, known) for r in routes for n in r["agents"])
    for r in routes:
        for n in r["agents"]:
            if _resolve(n, known) not in known:
                checks.append({"kind": "missing_agent", "severity": "high", "agent": n,
                               "text": "Route \"%s\" (%s:%d) names `%s`, which is not an agent you have" % (
                                   r["work"][:80], r["file"], r["line"], n)})
    if routes:
        for name in sorted(used):
            if name != "session" and name not in routed:
                checks.append({"kind": "no_route", "severity": "medium", "agent": name,
                               "text": "%s ran but no routing table names it" % name})
        if window in IDLE_CHECK_WINDOWS:
            for name in sorted(routed & known):
                if name not in used:
                    checks.append({"kind": "routed_idle", "severity": "low", "agent": name,
                                   "text": "%s is routed to but did not run in the last %s" % (name, window)})
    for a, b, sim in _overlaps(cat):
        checks.append({"kind": "overlap", "severity": "low", "agent": a,
                       "text": "%s and %s have very similar descriptions (%d%% shared words)" % (a, b, int(sim * 100))})
    return checks


def insights(store, window, session=None, headless=False):
    now, cfg = store.clock(), store.cfg
    runs, _ = collect(store, now, now - WINDOWS[window], session, headless)
    cat = store.catalogue(builtins=True)
    routes, files = R.load(cfg)
    per = {}
    for r in runs:
        a = per.setdefault(r["agentType"], {"agent": r["agentType"], "runs": 0, "durations": [], "toolCalls": 0,
                                            "errors": 0, "running": 0, "tools": {}})
        a["runs"] += 1
        a["durations"].append(r["duration"])
        a["toolCalls"] += r["toolCalls"]
        a["errors"] += r["errorCount"]
        a["running"] += 1 if r["state"] == "running" else 0
        for t, c in r["_s"]["tools"].items():
            t = t[:T.MAX_TOOL_NAME]
            a["tools"][t] = a["tools"].get(t, 0) + c
    rows = []
    for a in per.values():
        top = sorted(a["tools"].items(), key=lambda kv: (-kv[1], kv[0]))[:5]
        rows.append({"agent": a["agent"], "runs": a["runs"], "running": a["running"],
                     "medianDuration": round(_median(a["durations"]), 1), "maxDuration": round(max(a["durations"]), 1),
                     "toolCalls": a["toolCalls"], "errors": a["errors"],
                     "errorRate": round(100.0 * a["errors"] / a["toolCalls"], 1) if a["toolCalls"] else None,
                     "topTools": [{"tool": t, "count": c} for t, c in top]})
    rows.sort(key=lambda x: (-x["runs"], x["agent"]))
    unused = sorted(a["name"] for a in cat if a["source"] != "builtin" and a["name"] not in per)
    return {"window": window, "now": now, "agents": rows, "unused": unused,
            "routingConfigured": bool(cfg.get("routing_files")), "routingFiles": files,
            "checks": routing_checks(cat, routes, set(per), window)}


def routing_view(store, key=None):
    cfg = store.cfg
    cat = store.catalogue(builtins=True)
    known = set(a["name"] for a in cat)
    routes, files = R.load(cfg, key)
    out = []
    for r in routes:
        agents = [{"name": n, "exists": _resolve(n, known) in known} for n in r["agents"]]
        out.append({"file": r["file"], "line": r["line"], "work": r["work"], "agents": agents,
                    "ok": all(a["exists"] for a in agents), "hash": r.get("hash"), "index": r.get("index")})
    return {"files": files, "routes": out, "configured": bool(cfg.get("routing_files"))}
