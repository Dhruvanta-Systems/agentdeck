"""Read-only discovery over the Claude home directory."""
import glob
import json
import os
import re
import time

from . import safeio
from . import transcripts as T
from .redact import redact


BUILTIN_AGENTS = ("general-purpose", "Explore", "Plan", "claude-code-guide", "statusline-setup")


class Store:
    def __init__(self, cfg, clock=time.time):
        self.cfg = cfg
        self.clock = clock
        self.home = os.path.abspath(os.path.expanduser(cfg["claude_home"]))
        self.projects = os.path.join(self.home, "projects")

    # ---- sessions ----
    def _session_files(self):
        out = []
        try:
            projs = os.listdir(self.projects)
        except OSError:
            return out
        for p in projs:
            pdir = os.path.join(self.projects, p)
            try:
                entries = os.scandir(pdir)
            except OSError:
                continue
            with entries:
                for e in entries:
                    if e.name.endswith(".jsonl") and e.is_file():
                        out.append((e.stat().st_mtime, p, e.name[:-6], e.path))
        out.sort(reverse=True)
        return out

    def _subagent_dir(self, proj, sid):
        return os.path.join(self.projects, proj, sid, "subagents")

    def _subagent_files(self, proj, sid):
        d = self._subagent_dir(proj, sid)
        try:
            return sorted(os.path.join(d, n) for n in os.listdir(d)
                          if n.startswith("agent-") and n.endswith(".jsonl"))
        except OSError:
            return []

    def list_sessions(self, headless=True, limit=None):
        """Newest sessions. Headless (SDK / `claude -p`) ones are included only when asked for."""
        now = self.clock()
        rows = []
        cap = self.cfg["max_sessions"] if limit is None else min(limit, self.cfg["max_sessions"])
        for mtime, proj, sid, path in self._session_files()[: self.cfg["max_sessions"]]:
            if len(rows) >= cap:
                break
            s = T.summarize_file(path)
            if s is None:
                continue
            hl = bool(s["entrypoint"] and s["entrypoint"].startswith("sdk"))
            if hl and not headless:
                continue
            rows.append({
                "id": sid, "project": proj, "cwd": s["cwd"], "model": s["model"],
                "title": s["title"], "status": T.session_status(s, now, self.cfg["live_seconds"]),
                "lastActivity": s["last_ts"] or mtime, "tokens": T.total_tokens(s),
                "subagents": len(self._subagent_files(proj, sid)),
                "toolCalls": s["tool_calls"], "headless": hl, "lastAction": s["last_action"],
                "errorCount": s["error_count"],
                "active": (now - mtime) <= self.cfg["session_active_minutes"] * 60,
            })
        return rows

    def warm_files(self):
        """Every transcript the pages read, newest session first: the sessions that are listed, searched or
        summarised, each followed by its subagents. The background warm-up reads exactly these, once."""
        out = []
        for _m, proj, sid, path in self._session_files()[: max(self.cfg["max_sessions"], self.cfg["search_max_files"])]:
            out.append(path)
            out.extend(self._subagent_files(proj, sid))
        return out

    def find_session(self, sid):
        """Resolve a session id to (project, path) without ever joining untrusted text to a path."""
        if not T.safe_id(sid):
            return None
        for _m, proj, name, path in self._session_files():
            if name == sid:
                return proj, path
        return None

    # ---- agent tree ----
    def session_tree(self, sid):
        found = self.find_session(sid)
        if not found:
            return None
        proj, path = found
        now, live = self.clock(), self.cfg["live_seconds"]
        root_s = T.summarize_file(path)
        nodes = {}
        owner_of_tool = {}  # tool_use id -> owning node key
        for sp in root_s["spawns"]:
            owner_of_tool[sp["toolUseId"]] = "root"
        agent_by_tool = dict(root_s["spawn_results"])
        files = {}
        for fp in self._subagent_files(proj, sid):
            aid = os.path.basename(fp)[len("agent-"):-len(".jsonl")]
            s = T.summarize_file(fp)
            if s is None:
                continue
            meta = {}
            try:
                with open(fp[:-6] + ".meta.json", "r", encoding="utf-8") as fh:
                    m = json.load(fh)
                    meta = m if isinstance(m, dict) else {}
            except (OSError, ValueError):
                pass
            files[aid] = (s, meta)
            for sp in s["spawns"]:
                owner_of_tool[sp["toolUseId"]] = aid
            agent_by_tool.update(s["spawn_results"])
        root = {"id": "root", "kind": "session", "agentType": "session",
                "description": root_s["title"] or root_s["first_prompt"] or sid,
                "model": root_s["model"], "status": T.session_status(root_s, now, live),
                "lastAction": root_s["last_action"], "errors": root_s["errors"], "children": [],
                "toolCalls": root_s["tool_calls"], "log": _log(root_s)}
        nodes["root"] = root
        for aid, (s, meta) in files.items():
            nodes[aid] = {
                "id": aid, "kind": "agent",
                "agentType": meta.get("agentType") if isinstance(meta.get("agentType"), str) else "agent",
                "description": T._short(meta.get("description"), 160) if isinstance(meta.get("description"), str) else "",
                "model": s["model"] or (meta.get("model") if isinstance(meta.get("model"), str) else None),
                "status": T.classify(s, now, live), "lastAction": s["last_action"],
                "errors": s["errors"], "lastActivity": s["last_ts"], "tokens": T.total_tokens(s),
                "toolCalls": s["tool_calls"], "log": _log(s), "children": [],
            }
        for aid, (s, meta) in files.items():
            parent = owner_of_tool.get(meta.get("toolUseId"), "root")
            if parent == aid or parent not in nodes:
                parent = "root"
            nodes[parent]["children"].append(nodes[aid])
        # break any accidental cycles: every node must be reachable from root
        seen, stack = set(), [root]
        while stack:
            n = stack.pop()
            if n["id"] in seen:
                continue
            seen.add(n["id"])
            stack.extend(n["children"])
        for aid, n in nodes.items():
            if aid not in seen:
                root["children"].append(n)
                n["children"] = []
        return {"id": sid, "cwd": root_s["cwd"], "tree": root}

    # ---- concurrency gauge ----
    def live_subagents(self):
        now, live = self.clock(), self.cfg["live_seconds"]
        count = 0
        try:
            projs = os.listdir(self.projects)
        except OSError:
            return 0
        for p in projs:
            for sub in glob.glob(os.path.join(glob.escape(self.projects), glob.escape(p), "*", "subagents", "agent-*.jsonl")):
                try:
                    if now - os.stat(sub).st_mtime > live:
                        continue
                except OSError:
                    continue
                s = T.summarize_file(sub)
                if s and T.classify(s, now, live) == "running":
                    count += 1
        return count

    # ---- agent catalogue ----
    def catalogue(self, builtins=False):
        """Agents from: user dir, extra dirs, plugins (installed-plugins index, shown as
        plugin:agent; without an index, a glob of the plugin directories), project dirs of
        projects with recent sessions, and (only when asked) the built-in agents, which have no file."""
        out = []
        out += self._agents_in(os.path.join(self.home, "agents"), "user", "user")
        for d in self.cfg.get("extra_agent_dirs", []):
            out += self._agents_in(d, "extra")
        out += self._plugin_agents()
        for cwd in self.project_cwds():
            out += self._agents_in(os.path.join(cwd, ".claude", "agents"), "project", _scope_for(cwd))
        if builtins:
            have = set(a["name"] for a in out)
            for n in BUILTIN_AGENTS:
                if n not in have:
                    out.append({"name": n, "description": "Built-in agent (no file).", "model": "",
                                "tools": [], "path": None, "source": "builtin"})
        return out

    def _plugin_agents(self):
        res, index = [], os.path.join(self.home, "plugins", "installed_plugins.json")
        try:
            with open(index, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            plugins = data["plugins"]
            if not isinstance(plugins, dict):
                raise ValueError
        except (OSError, ValueError, KeyError, TypeError):
            return self._plugin_agents_by_glob()
        for key in sorted(plugins):
            entries = plugins[key] if isinstance(plugins[key], list) else []
            pname = key.split("@")[0]
            for e in entries:
                path = e.get("installPath") if isinstance(e, dict) else None
                if not isinstance(path, str) or not os.path.isabs(path):
                    continue
                for a in self._agents_in(os.path.join(path, "agents"), "plugin"):
                    a["name"] = pname + ":" + a["name"]
                    res.append(a)
        return res

    def _plugin_agents_by_glob(self):
        res, seen = [], set()
        for pat in (os.path.join(glob.escape(self.home), "plugins", "*", "agents", "*.md"),
                    os.path.join(glob.escape(self.home), "plugins", "*", "*", "agents", "*.md"),
                    os.path.join(glob.escape(self.home), "plugins", "marketplaces", "*", "plugins", "*", "agents", "*.md")):
            for f in sorted(glob.glob(pat)):
                if f not in seen:
                    seen.add(f)
                    a = parse_agent_file(f)
                    if a:
                        a["source"] = "plugin"
                        res.append(a)
        return res

    def project_cwds(self):
        """Working directories of recent sessions, newest first, without repeats."""
        cwds = []
        for _m, _p, _s, path in self._session_files()[: self.cfg["max_sessions"]]:
            s = T.summarize_file(path)
            if s and s["cwd"] and s["cwd"] not in cwds:
                cwds.append(s["cwd"])
        return cwds

    def _agents_in(self, d, source, scope=None):
        res = []
        try:
            names = sorted(os.listdir(d))
        except OSError:
            return res
        for n in names:
            if n.endswith(".md"):
                a = parse_agent_file(os.path.join(d, n))
                if a:
                    a["source"] = source
                    a["scope"] = scope
                    res.append(a)
        return res


def _scope_for(cwd):
    import hashlib
    return "project:" + hashlib.sha256(cwd.encode("utf-8", "replace")).hexdigest()[:16]


def _log(summary, n=6):
    """The last few tool calls of a run, newest last (already redacted at parse time)."""
    return [{"ts": f["ts"], "tool": f["tool"], "summary": f["summary"], "error": f["error"]}
            for f in summary["feed"][-n:]]


_FENCE = re.compile(r"^---[ \t]*$")


def parse_frontmatter(text):
    """Minimal YAML-ish frontmatter: `key: value` lines, folded `>`/`|` blocks, `- item` lists."""
    lines = [l.rstrip("\r") for l in text.split("\n")]
    if not lines or not _FENCE.match(lines[0]):
        return {}
    meta, key = {}, None
    for line in lines[1:]:
        if _FENCE.match(line):  # a fence is --- at the start of a line; an indented --- belongs to a value
            break
        if line.startswith((" ", "\t")) and key:
            piece = line.strip()
            if piece.startswith("- "):
                if not isinstance(meta[key], list):
                    meta[key] = []
                meta[key].append(piece[2:].strip())
            elif isinstance(meta[key], str):
                meta[key] = (meta[key] + " " + piece).strip()
            continue
        if ":" in line:
            k, _, v = line.partition(":")
            key = k.strip()
            v = v.strip()
            if v in (">", "|", ">-", "|-"):
                v = ""
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                q, v = v[0], v[1:-1]
                v = re.sub(r"\\([\"\\])", r"\1", v) if q == '"' else v.replace("''", "'")
            meta[key] = v
    return meta


def parse_agent_file(path):
    head = safeio.read_text(path, 20000)
    if head is None:
        return None
    m = parse_frontmatter(head)
    if not m.get("name"):
        return None
    tools = m.get("tools", "")
    if isinstance(tools, str):
        tools = [t.strip() for t in tools.split(",") if t.strip()]
    return {"name": m["name"], "description": redact(m.get("description", "")), "model": m.get("model", ""),
            "tools": tools, "path": path}
