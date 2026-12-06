"""Editing: the ONLY module that writes files, and it treats every request as hostile.

Rules this module enforces (each has a test and a plant):
  * Writable targets are a closed list, resolved on the server from a kind plus a validated name,
    scope id or index. A path from the client is never used. The list is: user agent dir, the
    agent dirs of projects with recent sessions, configured routing files, the agentdeck config.
  * The real (symlink-resolved) target must be exactly the file the list names, in a directory
    that is ours and closed to others.
  * Every change is a plan shown as a diff first; "apply" writes exactly the reviewed bytes, and
    refuses if the file changed on disk since (hash of the original).
  * The old file is copied to <data_dir>/backups first (0700 dirs, 0600 files); a delete moves
    the file to <data_dir>/trash and a restore refuses if the path is taken.
  * Writes are atomic: temp file in the same directory, fsync, rename; mode preserved.
  * Frontmatter edits rewrite only the keys that changed.
Git is never run; a notice is shown from the presence of a repository only.
"""
import difflib
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import threading
import time
from datetime import datetime, timezone

from . import config as C
from . import routing as R
from . import safeio
from . import store as S

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")       # an agent file name (no colon, no slash)
ROUTE_AGENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,78}$")
GRAPH_NAME_RE = ROUTE_AGENT_RE
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\[\]-]{0,79}$")
TOOL_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_:.*()\-]{0,99}$")
TRASH_ID_RE = re.compile(r"^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}$")
SCOPE_RE = re.compile(r"^(user|project:[0-9a-f]{16})$")
MAX_FILE = 256000
MAX_BODY = 200000
MAX_DESC = 1500
MAX_TOOLS = 60
MAX_PENDING = 16
REVIEW_TTL = 600
MAX_DIFF_LINES = 2000
CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
TEMPLATES = {
    "blank": ("Blank specialist", "Does one job well; describe it here.", ["Read", "Grep"], "inherit",
              "You are {name}. Say what you do, what you never do, and how you report back.\n"),
    "reviewer": ("Reviewer", "Reads a finished change and reports bugs, missing tests and unclear naming.", ["Read", "Grep"],
                 "inherit", "You review changes. List findings by severity, each with the file and line, and say plainly "
                            "when there is nothing to fix.\n"),
    "orchestrator": ("Orchestrator", "Splits a task into steps and hands each to a specialist, then merges the results.",
                     ["Agent", "Read"], "inherit", "You split work into small steps, pick one specialist per step, and "
                                                   "check each result before moving on.\n"),
}


class EditError(Exception):
    def __init__(self, status, message, **extra):
        Exception.__init__(self, message)
        self.status, self.message, self.extra = status, message, extra


def sha(data):
    return "absent" if data is None else hashlib.sha256(data).hexdigest()


def scope_id_for_cwd(cwd):
    return S._scope_for(cwd)


# ---- frontmatter: rewrite only the keys that changed -----------------------------------------
def yaml_scalar(v):
    """One-line YAML scalar, quoted whenever a real YAML reader could misread it."""
    if CTRL.search(v) or "\n" in v or "\r" in v:
        raise EditError(400, "control characters and line breaks are not allowed in this field")
    risky = (v == "" or v != v.strip() or v[0] in "-?:,[]{}#&*!|>'\"%@`" or ": " in v or " #" in v or v.endswith(":")
             or v.lower() in ("true", "false", "null", "yes", "no", "on", "off", "~")
             or re.match(r"^[+-]?[0-9][0-9._]*$", v) is not None)
    if not risky:
        return v
    return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'


_FENCE = re.compile(r"^---[ \t]*\r?\n?$")
_KEY_LINE = re.compile(r"^([A-Za-z0-9_-]+)[ \t]*:")


def _split(text):
    """(lines with endings, index of the closing '---') or (lines, None) when there is no frontmatter.
    A fence is '---' at the very start of a line (indented '---' belongs to a value)."""
    lines = re.findall(r"[^\n]*\n|[^\n]+", text)   # split on \n only: other separators are not line ends in YAML
    if not lines or not _FENCE.match(lines[0]):
        return lines, None
    for i in range(1, len(lines)):
        if _FENCE.match(lines[i]):
            return lines, i
    return lines, None


def frontmatter_problem(lines, close):
    """Why this frontmatter cannot be edited safely, or None. Duplicate top-level keys are ambiguous:
    a reader may take the first or the last, so an edit could change a different one than you meant."""
    seen = set()
    for i in range(1, close):
        m = _KEY_LINE.match(lines[i])
        if m:
            if m.group(1) in seen:
                return "the frontmatter has the key %r twice; fix it in an editor first" % m.group(1)
            seen.add(m.group(1))
    return None


def _eol(text):
    return "\r\n" if "\r\n" in text else "\n"


def validate_changes(changes):
    if not isinstance(changes, dict) or not changes or set(changes) - {"description", "tools", "model", "body"}:
        raise EditError(400, "changes must name some of description, tools, model, body")
    out = {}
    if "description" in changes:
        d = changes["description"]
        if not isinstance(d, str) or len(d) > MAX_DESC:
            raise EditError(400, "description must be text of at most %d characters" % MAX_DESC)
        out["description"] = " ".join(d.split())
    if "model" in changes:
        m = changes["model"]
        if not isinstance(m, str) or (m and not MODEL_RE.match(m)):
            raise EditError(400, "model has characters that are not allowed")
        out["model"] = m
    if "tools" in changes:
        t = changes["tools"]
        if not isinstance(t, list) or len(t) > MAX_TOOLS or not all(isinstance(x, str) and TOOL_RE.match(x) for x in t):
            raise EditError(400, "tools must be a short list of tool names")
        out["tools"] = list(dict.fromkeys(t))
    if "body" in changes:
        b = changes["body"]
        if not isinstance(b, str) or len(b) > MAX_BODY or "\x00" in b:
            raise EditError(400, "body must be text of at most %d characters" % MAX_BODY)
        out["body"] = b.replace("\r\n", "\n").replace("\r", "\n")
    return out


def apply_changes(text, changes):
    """New file text with only the changed keys rewritten. Everything else is byte-identical."""
    changes = validate_changes(changes)
    lines, close = _split(text)
    if close is None:
        raise EditError(400, "the file has no frontmatter to edit")
    problem = frontmatter_problem(lines, close)
    if problem:
        raise EditError(400, problem)
    eol = _eol(text)
    current = S.parse_frontmatter("".join(lines[: close + 1]))
    for key in ("description", "model", "tools"):
        if key not in changes:
            continue
        want = changes[key]
        have = current.get(key)
        if key == "tools":
            have = [x.strip() for x in have.split(",") if x.strip()] if isinstance(have, str) else (have or [])
            if have == want:
                continue
            value = ", ".join(want)
        else:
            if (have or "") == want:
                continue
            value = want
        new = ["%s: %s%s" % (key, yaml_scalar(value) if value != "" else '""', eol)]
        start = next((i for i in range(1, close) if re.match(r"^%s\s*:" % key, lines[i])), None)
        if start is None:
            lines[close:close] = new
            close += 1
        else:
            end = start + 1
            while end < close and lines[end][:1] in (" ", "\t"):
                end += 1
            lines[start:end] = new
            close -= (end - start) - 1
    out = "".join(lines[: close + 1])
    rest = "".join(lines[close + 1:])
    if "body" in changes:
        body = changes["body"]
        if body and not body.endswith("\n"):
            body += "\n"
        if body.replace("\n", eol) != rest:
            rest = body.replace("\n", eol)
    return out + rest


def build_agent(name, description, tools, model, body):
    return "---\nname: %s\ndescription: %s\ntools: %s\nmodel: %s\n---\n\n%s" % (
        name, yaml_scalar(" ".join(description.split())), ", ".join(tools), yaml_scalar(model), body)


def rename_in_frontmatter(text, name):
    lines, close = _split(text)
    if close is None:
        raise EditError(400, "the source file has no frontmatter")
    problem = frontmatter_problem(lines, close)
    if problem:
        raise EditError(400, problem)
    eol = _eol(text)
    new = "name: %s%s" % (yaml_scalar(name), eol)
    for i in range(1, close):
        if re.match(r"^name\s*:", lines[i]):
            lines[i] = new
            return "".join(lines)
    lines.insert(1, new)
    return "".join(lines)


# ---- routing rows -------------------------------------------------------------------------
def _check_route_text(work, agent):
    if (not isinstance(work, str) or not 1 <= len(work) <= 200 or CTRL.search(work) or any(c in work for c in "|`\n\r\\")):
        raise EditError(400, "the work description must be 1-200 characters without |, backticks or backslashes")
    if not isinstance(agent, str) or not ROUTE_AGENT_RE.match(agent):
        raise EditError(400, "bad agent name")


def routing_add(text, work, agent):
    _check_route_text(work, agent)
    work = " ".join(work.split())
    lines = text.splitlines(True)
    eol = _eol(text)
    plain = [l.rstrip("\r\n") for l in lines]
    i = 0
    while i < len(plain) - 1:
        head = plain[i]
        if head.count("|") >= 2 and re.match(r"^\s*\|?[\s:|-]+\|?\s*$", plain[i + 1]) and "-" in plain[i + 1]:
            cells = [c.strip().lower() for c in head.strip().strip("|").split("|")]
            col = next((n for n, c in enumerate(cells) if "agent" in c), None)
            if col is not None and len(cells) >= 2:
                j = i + 2
                while j < len(plain) and plain[j].count("|") >= 2:
                    j += 1
                row = [""] * len(cells)
                row[0 if col != 0 else 1] = work
                row[col] = "`%s`" % agent
                new = "| " + " | ".join(row) + " |" + eol
                if j > 0 and not lines[j - 1].endswith(("\n", "\r")):
                    lines[j - 1] += eol
                lines.insert(j, new)
                return "".join(lines)
        i += 1
    tail = text if text.endswith(("\n", "\r")) or not text else text + eol
    return tail + eol + "| Work | Agent |" + eol + "|---|---|" + eol + "| %s | `%s` |%s" % (work, agent, eol)


def routing_remove(text, line_no, line_hash, key):
    if isinstance(line_no, bool) or not isinstance(line_no, int) or not isinstance(line_hash, str):
        raise EditError(400, "line and hash are required")
    lines = text.splitlines(True)
    if not 1 <= line_no <= len(lines):
        raise EditError(409, "that line no longer exists", reload=True)
    current = lines[line_no - 1].rstrip("\r\n")
    if not hmac.compare_digest(R.line_hash(key, current), line_hash):
        raise EditError(409, "that line changed since you loaded the file", reload=True)
    if not R.parse(current, "x"):
        raise EditError(400, "that line is not a routing row")
    del lines[line_no - 1]
    return "".join(lines)


# ---- the editor -----------------------------------------------------------------------------
class Target(object):
    def __init__(self, kind, scope, name, dir_, path, label):
        self.kind, self.scope, self.name, self.dir, self.path, self.label = kind, scope, name, dir_, path, label


class Plan(object):
    def __init__(self, action, target, old, new, summary, extra=None):
        self.action, self.target, self.old, self.new, self.summary, self.extra = action, target, old, new, summary, extra or {}
        self.base = sha(old)


class Editor(object):
    def __init__(self, store, cfg, data_dir, config_path, clock=time.time):
        self.store, self.cfg, self.clock = store, cfg, clock
        self.data_dir = os.path.abspath(data_dir)
        self.config_path = os.path.abspath(config_path)
        self.reviews = {}
        self.line_key = secrets.token_bytes(16)  # per launch: routing line hashes cannot be guessed or replayed later
        self._lock = threading.RLock()

    # -- the closed list of places that may be written --
    def _project_dirs(self):
        out = {}
        for cwd in self.store.project_cwds():
            if isinstance(cwd, str) and os.path.isabs(cwd) and os.path.isdir(cwd):
                out[scope_id_for_cwd(cwd)] = os.path.join(cwd, ".claude", "agents")
        return out

    def agent_dir(self, scope):
        if not isinstance(scope, str) or not SCOPE_RE.match(scope):
            raise EditError(400, "unknown scope")
        if scope == "user":
            return os.path.join(self.store.home, "agents")
        d = self._project_dirs().get(scope)
        if d is None:
            raise EditError(404, "that project is not one of your recent projects")
        return d

    def resolve(self, spec):
        """Target from a client spec. Only kind + validated name/scope/index are used."""
        if not isinstance(spec, dict):
            raise EditError(400, "target must be an object")
        kind = spec.get("kind")
        if kind == "agent":
            name = spec.get("name")
            if not isinstance(name, str) or not NAME_RE.match(name):
                raise EditError(400, "agent file names use letters, digits, dot, dash and underscore only")
            scope = spec.get("scope")
            d = self.agent_dir(scope)
            return Target("agent", scope, name, d, os.path.join(d, name + ".md"), "%s/%s.md" % (scope.replace(":", "-"), name))
        if kind == "routing":
            idx = spec.get("index")
            files = self.cfg.get("routing_files", [])
            if isinstance(idx, bool) or not isinstance(idx, int) or not 0 <= idx < len(files):
                raise EditError(404, "no such routing file")
            p = os.path.abspath(files[idx])
            self._check_routing_path(p)
            return Target("routing", "routing:%d" % idx, os.path.basename(p), os.path.dirname(p), p, os.path.basename(p))
        if kind == "config":
            return Target("config", "config", "config", os.path.dirname(self.config_path), self.config_path, "agentdeck config")
        raise EditError(400, "unknown target kind")

    def _check_routing_path(self, p):
        """Only a plain .md file may be edited as a routing file, never settings, hooks or anything of a
        plugin. Both the configured path and what it really resolves to must pass."""
        for path in (p, os.path.realpath(p)):
            base = os.path.basename(path)
            if not base.lower().endswith(".md") or len(base) <= 3:
                raise EditError(403, "a routing file must be a .md file")
            parts = [c.lower() for c in path.split(os.sep) if c]
            if "plugins" in parts[:-1] or "hooks" in parts[:-1]:
                raise EditError(403, "files of plugins or hooks are never edited")
            for root in self._protected_roots():
                if path == root or path.startswith(root + os.sep):
                    raise EditError(403, "files of plugins or hooks are never edited")

    def _protected_roots(self):
        roots = [os.path.join(self.store.home, "plugins"), os.path.join(self.store.home, "hooks")]
        try:
            with open(os.path.join(self.store.home, "plugins", "installed_plugins.json"), "r", encoding="utf-8") as fh:
                data = json.load(fh)
            for entries in data["plugins"].values():
                for e in entries:
                    if isinstance(e, dict) and isinstance(e.get("installPath"), str) and os.path.isabs(e["installPath"]):
                        roots.append(os.path.normpath(e["installPath"]))
                        roots.append(os.path.realpath(e["installPath"]))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
        return roots

    def _dirfd(self, t, missing_ok=False):
        """Descriptor of the target's folder, opened component by component with O_NOFOLLOW, then
        checked on the descriptor itself (ours, closed to others). Every later read, write, rename and
        unlink is relative to this descriptor, so swapping a parent folder for a link cannot redirect it."""
        try:
            fd = open_dir_nofollow(os.path.realpath(t.dir))
        except FileNotFoundError:
            if missing_ok:
                return None
            raise EditError(404, "the folder does not exist")
        except OSError:
            raise EditError(403, "that folder is (or is reached through) a link, or cannot be opened safely")
        st = os.fstat(fd)
        if st.st_uid != os.getuid():
            os.close(fd)
            raise EditError(403, "that folder is not owned by you")
        if st.st_mode & 0o022:
            os.close(fd)
            raise EditError(403, "that folder is writable by other users; refusing to write there")
        return fd

    def _ensure_dir(self, t):
        """Create the target's folder when it is allowed to be created (config dir, a project's agents dir)."""
        d = os.path.realpath(t.dir)
        if os.path.isdir(d):
            return
        if t.kind == "config":
            os.makedirs(d, 0o700)
        elif t.kind == "agent" and os.path.isdir(os.path.dirname(d)):
            pfd = open_dir_nofollow(os.path.dirname(d))
            try:
                os.mkdir(os.path.basename(d), 0o755, dir_fd=pfd)
            finally:
                os.close(pfd)
        else:
            raise EditError(404, "the folder does not exist")

    def _read_in(self, dfd, t):
        """Current bytes of the target inside the folder descriptor, or None if absent."""
        try:
            fd = os.open(os.path.basename(t.path), os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
                         | getattr(os, "O_CLOEXEC", 0), dir_fd=dfd)
        except FileNotFoundError:
            return None
        except OSError:
            raise EditError(403, "that file is a link or not a plain file; refusing to write through it")
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise EditError(403, "that file is a link or not a plain file; refusing to write through it")
            raw = read_fd(fd)
        finally:
            os.close(fd)
        if len(raw) > MAX_FILE:
            raise EditError(413, "the file is too large to edit here")
        try:
            raw.decode("utf-8")
        except UnicodeDecodeError:
            raise EditError(415, "the file is not valid UTF-8; edit it in an editor")
        return raw

    def read(self, t):
        """Current bytes, or None if absent. Plain files only, size-capped, valid UTF-8 only."""
        dfd = self._dirfd(t, missing_ok=True)
        if dfd is None:
            return None
        try:
            return self._read_in(dfd, t)
        finally:
            os.close(dfd)

    # -- loading and listing --
    def load(self, spec):
        t = self.resolve(spec)
        raw = self.read(t)
        out = {"exists": raw is not None, "content": raw.decode("utf-8") if raw is not None else "",
               "hash": sha(raw), "label": t.label, "git": git_notice(t.path)}
        if raw is not None and t.kind == "agent":
            text = out["content"]
            lines, close = _split(text)
            fm = S.parse_frontmatter(text)
            tools = fm.get("tools", "")
            tools = [x.strip() for x in tools.split(",") if x.strip()] if isinstance(tools, str) else list(tools)
            out["fields"] = {"name": fm.get("name", ""), "description": fm.get("description", ""), "model": fm.get("model", ""),
                             "tools": tools, "body": "".join(lines[close + 1:]) if close is not None else text,
                             "hasFrontmatter": close is not None,
                             "problem": frontmatter_problem(lines, close) if close is not None else None}
        return out

    def listing(self):
        cat = self.store.catalogue()
        agents = []
        for a in cat:
            ed = a["source"] in ("user", "project") and bool(a.get("scope"))
            agents.append({"name": a["name"], "source": a["source"], "scope": a.get("scope"), "editable": ed,
                           "file": os.path.basename(a["path"])[:-3] if ed and a.get("path") else None,
                           "description": a["description"]})
        return {"agents": agents, "routingFiles": [{"index": i, "name": os.path.basename(p)}
                                                    for i, p in enumerate(self.cfg.get("routing_files", []))],
                "templates": [{"id": k, "title": v[0]} for k, v in TEMPLATES.items()],
                "projects": [{"scope": k} for k in sorted(self._project_dirs())], "trash": self.trash_list(),
                "backups": self.backup_list()}

    # -- plans (nothing is written here) --
    def plan(self, op):
        if not isinstance(op, dict) or not isinstance(op.get("op"), str):
            raise EditError(400, "op is required")
        kind = op["op"]
        fn = getattr(self, "_plan_" + kind, None) if kind in ("edit", "create", "duplicate", "delete", "restore",
                                                              "routing_add", "routing_remove", "layout") else None
        if fn is None:
            raise EditError(400, "unknown operation")
        plan = fn(op)
        if len(plan.new or b"") > MAX_FILE:
            raise EditError(413, "the result would be too large")
        return plan

    def _current(self, t, op, must_exist=True):
        raw = self.read(t)
        if must_exist and raw is None:
            raise EditError(404, "that file does not exist")
        base = op.get("baseHash")
        if not isinstance(base, str):
            raise EditError(400, "baseHash is required")
        if base != sha(raw):
            raise EditError(409, "the file changed on disk since you opened it", reload=True, currentHash=sha(raw),
                            content=raw.decode("utf-8") if raw is not None else "")
        return raw

    def _plan_edit(self, op):
        t = self.resolve(op.get("target"))
        if t.kind != "agent":
            raise EditError(400, "only agent files are edited this way")
        raw = self._current(t, op)
        new = apply_changes(raw.decode("utf-8"), op.get("changes")).encode("utf-8")
        return Plan("write", t, raw, new, "Edit %s" % t.label)

    def _plan_create(self, op):
        t = self.resolve(op.get("target"))
        if t.kind != "agent":
            raise EditError(400, "agents only")
        tname = op.get("template", "blank")
        tpl = TEMPLATES.get(tname) if isinstance(tname, str) else None
        if tpl is None:
            raise EditError(400, "unknown template")
        raw = self.read(t)
        if raw is not None:
            raise EditError(409, "an agent with that name already exists there")
        desc = op.get("description") if isinstance(op.get("description"), str) else tpl[1]
        if len(desc) > MAX_DESC:
            raise EditError(400, "description too long")
        text = build_agent(t.name, desc, tpl[2], tpl[3], tpl[4].format(name=t.name))
        return Plan("write", t, None, text.encode("utf-8"), "Create %s from the %s template" % (t.label, tpl[0]))

    def _plan_duplicate(self, op):
        src = op.get("source")
        if not isinstance(src, dict) or not isinstance(src.get("name"), str) or not isinstance(src.get("source"), str):
            raise EditError(400, "source must name an agent and where it comes from")
        match = [a for a in self.store.catalogue(builtins=True)
                 if a["name"] == src["name"] and a["source"] == src["source"] and a.get("scope") == src.get("scope")]
        if not match:
            raise EditError(404, "no such agent")
        a = match[0]
        t = self.resolve({"kind": "agent", "scope": "user", "name": op.get("newName")})
        if self.read(t) is not None:
            raise EditError(409, "an agent with that name already exists in your user agents")
        if a.get("path"):
            text = safeio.read_text(a["path"], MAX_FILE + 1)
            if text is None or len(text) > MAX_FILE:
                raise EditError(403, "the source file cannot be read")
            text = rename_in_frontmatter(text, t.name)
        else:  # a built-in has no file: start from the blank template with its description
            tpl = TEMPLATES["blank"]
            text = build_agent(t.name, a["description"], tpl[2], tpl[3], tpl[4].format(name=t.name))
        return Plan("write", t, None, text.encode("utf-8"), "Copy %s (%s) to your user agent %s" % (a["name"], a["source"], t.label))

    def _plan_delete(self, op):
        t = self.resolve(op.get("target"))
        if t.kind != "agent":
            raise EditError(400, "only agent files can be deleted")
        raw = self._current(t, op)
        return Plan("delete", t, raw, None, "Move %s to the trash" % t.label)

    def _plan_restore(self, op):
        tid = op.get("trashId")
        meta, raw = self._trash_item(tid)
        t = self.resolve({"kind": "agent", "scope": meta["scope"], "name": meta["name"]})
        if self.read(t) is not None or os.path.lexists(t.path):
            raise EditError(409, "the path is now taken; restore is refused", taken=True)
        return Plan("restore", t, None, raw, "Restore %s from the trash" % t.label, {"trashId": tid})

    def _plan_routing_add(self, op):
        t = self.resolve(op.get("target"))
        if t.kind != "routing":
            raise EditError(400, "routing files only")
        raw = self._current(t, op, must_exist=False)
        new = routing_add((raw or b"").decode("utf-8"), op.get("work"), op.get("agent"))
        return Plan("write", t, raw, new.encode("utf-8"), "Add a routing row to %s" % t.label)

    def _plan_routing_remove(self, op):
        t = self.resolve(op.get("target"))
        if t.kind != "routing":
            raise EditError(400, "routing files only")
        raw = self._current(t, op)
        new = routing_remove(raw.decode("utf-8"), op.get("line"), op.get("hash"), self.line_key)
        return Plan("write", t, raw, new.encode("utf-8"), "Remove a routing row from %s" % t.label)

    def _plan_layout(self, op):
        t = self.resolve({"kind": "config"})
        raw = self._current(t, op, must_exist=False)
        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError:
            raise EditError(400, "your config file is not valid JSON; fix it first")
        if not isinstance(data, dict):
            raise EditError(400, "your config file is not a JSON object")
        layout = validate_layout(op)
        if layout["layout"] is not None:
            data["graph_layout"] = layout["layout"]
        if layout["groups"] is not None:
            data["agent_groups"] = layout["groups"]
        try:
            C._check(dict(C.DEFAULTS, **data))
        except (C.ConfigError, KeyError, TypeError) as exc:
            raise EditError(400, "the result would not be a valid config: %s" % exc)
        return Plan("write", t, raw, (json.dumps(data, indent=2) + "\n").encode("utf-8"), "Save the graph layout")

    # -- reviews: preview now, apply exactly this later --
    def preview(self, op):
        with self._lock:
            plan = self.plan(op)
            old = (plan.old or b"").decode("utf-8")
            new = (plan.new or b"").decode("utf-8") if plan.new is not None else ""
            diff = list(difflib.unified_diff(old.splitlines(), new.splitlines(), "a/" + plan.target.label,
                                             "b/" + plan.target.label, lineterm="", n=3))
            added = sum(1 for l in diff if l.startswith("+") and not l.startswith("+++"))
            removed = sum(1 for l in diff if l.startswith("-") and not l.startswith("---"))
            now = self.clock()
            for k in [k for k, v in self.reviews.items() if now - v["at"] > REVIEW_TTL]:
                del self.reviews[k]
            if len(self.reviews) >= MAX_PENDING:
                del self.reviews[min(self.reviews, key=lambda k: self.reviews[k]["at"])]
            rid = secrets.token_urlsafe(16)
            self.reviews[rid] = {"plan": plan, "at": now}
            return {"review": rid, "summary": plan.summary, "diff": diff[:MAX_DIFF_LINES], "truncated": len(diff) > MAX_DIFF_LINES,
                    "added": added, "removed": removed, "noChange": plan.action == "write" and plan.old == plan.new,
                    "git": git_notice(plan.target.path), "label": plan.target.label, "action": plan.action,
                    "baseHash": plan.base}

    def apply(self, review_id):
        with self._lock:
            rv = self.reviews.pop(review_id, None) if isinstance(review_id, str) else None
            if rv is None or self.clock() - rv["at"] > REVIEW_TTL:
                raise EditError(410, "that review is gone (used, expired or unknown); review again")
            plan = rv["plan"]
            t = plan.target
            self.resolve({"kind": t.kind, "scope": t.scope, "name": t.name, "index": int(t.scope.split(":")[1])
                          if t.kind == "routing" else None})  # re-validate: the list may have changed
            dfd = self._dirfd(t, missing_ok=True)
            if dfd is None:
                if plan.base != "absent":
                    raise EditError(409, "the file changed on disk since the review", reload=True, currentHash="absent")
                if plan.action != "write" and plan.action != "restore":
                    raise EditError(404, "the folder does not exist")
                self._ensure_dir(t)
                dfd = self._dirfd(t)
            try:
                cur = self._read_in(dfd, t)
                if sha(cur) != plan.base:
                    raise EditError(409, "the file changed on disk since the review", reload=True, currentHash=sha(cur))
                if plan.action == "write":
                    if plan.old == plan.new:
                        return {"ok": True, "unchanged": True, "hash": sha(plan.new)}
                    backup = self._backup(t, cur) if cur is not None else None
                    self._write_in(dfd, t, plan.new, exclusive=cur is None)
                    if t.kind == "config":  # the running server follows what was just saved
                        saved = json.loads(plan.new.decode("utf-8"))
                        for key in ("graph_layout", "agent_groups"):
                            if key in saved:
                                self.cfg[key] = saved[key]
                    return {"ok": True, "hash": sha(plan.new), "backup": backup}
                if plan.action == "delete":
                    backup = self._backup(t, cur)
                    self._trash_put(t, cur)
                    os.unlink(os.path.basename(t.path), dir_fd=dfd)
                    return {"ok": True, "backup": backup, "trashed": True}
                if plan.action == "restore":
                    self._write_in(dfd, t, plan.new, exclusive=True)
                    self._trash_drop(plan.extra["trashId"])
                    return {"ok": True, "hash": sha(plan.new)}
            finally:
                os.close(dfd)
            raise EditError(500, "unknown action")

    # -- writing --
    def _write_in(self, dfd, t, data, exclusive):
        """Atomic write relative to the folder descriptor: temp file there, fsync, rename (or link for
        a new file) there, fsync the folder."""
        name = os.path.basename(t.path)
        mode = 0o644
        if not exclusive:
            try:
                st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
            except FileNotFoundError:
                raise EditError(409, "the file disappeared since the review", reload=True)
            if not stat.S_ISREG(st.st_mode):
                raise EditError(403, "that file is a link or not a plain file; refusing to write through it")
            mode = stat.S_IMODE(st.st_mode)
        elif t.kind == "config":
            mode = 0o600
        tmp = ".agentdeck-tmp-%s" % secrets.token_hex(6)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
                     0o600, dir_fd=dfd)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
                os.fchmod(fh.fileno(), mode)
            if exclusive:
                try:
                    os.link(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)  # fails if the path appeared meanwhile: never replaces
                except FileExistsError:
                    raise EditError(409, "the path is now taken")
                os.unlink(tmp, dir_fd=dfd)
            else:
                os.replace(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
        except BaseException:
            try:
                os.unlink(tmp, dir_fd=dfd)
            except OSError:
                pass
            raise
        os.fsync(dfd)

    def _private_dir(self, *parts):
        p = self.data_dir
        for part in parts:
            if not os.path.isdir(p):
                os.makedirs(p, 0o700)
            os.chmod(p, 0o700)
            p = os.path.join(p, part)
        if not os.path.isdir(p):
            os.makedirs(p, 0o700)
        os.chmod(p, 0o700)
        return p

    def _stamp(self):
        return datetime.fromtimestamp(self.clock(), tz=timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    def _private_file(self, directory, name, data):
        fd = os.open(os.path.join(directory, name), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0), 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())

    def _backup(self, t, data):
        try:
            root = self._private_dir("backups")
            for n in range(1000):
                d = os.path.join(root, "%s-%03d" % (self._stamp(), n))
                try:
                    os.mkdir(d, 0o700)
                    break
                except FileExistsError:
                    continue
            else:
                raise OSError("no free backup slot")
            os.chmod(d, 0o700)
            name = t.label.replace("/", "__")
            self._private_file(d, name, data)
            return os.path.basename(d) + "/" + name
        except OSError as exc:
            raise EditError(500, "could not make a backup, so nothing was changed (%s)" % exc.__class__.__name__)

    def backup_list(self, limit=40):
        root = os.path.join(self.data_dir, "backups")
        out = []
        try:
            for d in sorted(os.listdir(root), reverse=True)[:limit]:
                for f in os.listdir(os.path.join(root, d)):
                    out.append({"time": d, "file": f, "size": os.path.getsize(os.path.join(root, d, f))})
        except OSError:
            pass
        return out[:limit]

    def _trash_put(self, t, data):
        try:
            root = self._private_dir("trash")
            tid = "%s-%s" % (self._stamp(), secrets.token_hex(4))
            d = os.path.join(root, tid)
            os.mkdir(d, 0o700)
            self._private_file(d, "file", data)
            meta = {"scope": t.scope, "name": t.name, "kind": t.kind, "deleted": self.clock(), "size": len(data)}
            self._private_file(d, "meta.json", json.dumps(meta).encode("utf-8"))
            return tid
        except OSError as exc:
            raise EditError(500, "could not move the file to the trash, so nothing was changed (%s)" % exc.__class__.__name__)

    def _trash_item(self, tid):
        if not isinstance(tid, str) or not TRASH_ID_RE.match(tid):
            raise EditError(400, "bad trash id")
        d = os.path.join(self.data_dir, "trash", tid)
        try:
            with open(os.path.join(d, "meta.json"), "rb") as fh:
                meta = json.loads(fh.read(10000).decode("utf-8"))
            raw = open_bytes(os.path.join(d, "file"))
        except (OSError, ValueError):
            raise EditError(404, "no such item in the trash")
        if (not isinstance(meta, dict) or meta.get("kind") != "agent" or not isinstance(meta.get("scope"), str)
                or not isinstance(meta.get("name"), str) or raw is None):
            raise EditError(400, "that trash item is damaged")
        return meta, raw

    def _trash_drop(self, tid):
        d = os.path.join(self.data_dir, "trash", tid)
        for f in ("file", "meta.json"):
            try:
                os.unlink(os.path.join(d, f))
            except OSError:
                pass
        try:
            os.rmdir(d)
        except OSError:
            pass

    def trash_list(self):
        root = os.path.join(self.data_dir, "trash")
        out = []
        try:
            names = sorted(os.listdir(root), reverse=True)[:100]
        except OSError:
            return out
        for tid in names:
            if not TRASH_ID_RE.match(tid):
                continue
            try:
                meta, _ = self._trash_item(tid)
                t = self.resolve({"kind": "agent", "scope": meta["scope"], "name": meta["name"]})
                taken = os.path.lexists(t.path)
            except EditError:
                continue
            out.append({"id": tid, "name": meta["name"], "scope": meta["scope"], "deleted": meta.get("deleted"),
                        "size": meta.get("size"), "taken": taken})
        return out


def open_dir_nofollow(path):
    """Descriptor of the absolute directory `path`, each component opened relative to its parent with
    O_DIRECTORY|O_NOFOLLOW, so a link anywhere in the path is refused instead of followed."""
    if not os.path.isabs(path):
        raise OSError("not an absolute path")
    flags = (os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
    fd = os.open(os.sep, flags)
    try:
        for comp in [c for c in path.split(os.sep) if c]:
            nfd = os.open(comp, flags, dir_fd=fd)
            os.close(fd)
            fd = nfd
        return fd
    except BaseException:
        os.close(fd)
        raise


def read_fd(fd):
    chunks, got = [], 0
    while got <= MAX_FILE:
        b = os.read(fd, 65536)
        if not b:
            break
        chunks.append(b)
        got += len(b)
    return b"".join(chunks)


def open_bytes(path):
    fd = None
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0))
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        chunks, got = [], 0
        while got <= MAX_FILE:
            b = os.read(fd, 65536)
            if not b:
                break
            chunks.append(b)
            got += len(b)
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        if fd is not None:
            os.close(fd)


def _fsync_dir(d):
    try:
        fd = os.open(d, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def validate_layout(op):
    pins, hidden, groups = op.get("pins"), op.get("hidden"), op.get("groups")
    if pins is None and hidden is None and groups is None:
        raise EditError(400, "nothing to save")
    layout = None
    if pins is not None or hidden is not None:
        if not isinstance(pins, dict) or not isinstance(hidden, list) or len(pins) > 500 or len(hidden) > 500:
            raise EditError(400, "pins must be an object and hidden a list (at most 500 each)")
        clean = {}
        for name, xy in pins.items():
            if (not isinstance(name, str) or not GRAPH_NAME_RE.match(name) or not isinstance(xy, dict)
                    or set(xy) != {"x", "y"}):
                raise EditError(400, "bad pin")
            for v in xy.values():
                if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or abs(v) > 100000:
                    raise EditError(400, "pin coordinates must be numbers within +-100000")
            clean[name] = {"x": round(float(xy["x"]), 1), "y": round(float(xy["y"]), 1)}
        if not all(isinstance(h, str) and GRAPH_NAME_RE.match(h) for h in hidden):
            raise EditError(400, "bad hidden name")
        layout = {"pins": clean, "hidden": sorted(set(hidden))}
    if groups is not None:
        if not isinstance(groups, dict) or len(groups) > 500 or not all(
                isinstance(k, str) and GRAPH_NAME_RE.match(k) and g in C.GROUP_NAMES for k, g in groups.items()):
            raise EditError(400, "bad groups")
        groups = dict(groups)
    return {"layout": layout, "groups": groups}


def git_notice(path):
    """A notice from the presence of a repository (git is never run). 'May have uncommitted
    changes' is a guess: the file is newer than the repository index."""
    d = os.path.dirname(os.path.abspath(path))
    for _ in range(30):
        g = os.path.join(d, ".git")
        if os.path.exists(g):
            try:
                idx = os.stat(os.path.join(g, "index")).st_mtime if os.path.isdir(g) else None
                mt = os.stat(path).st_mtime if os.path.exists(path) else None
                maybe = bool(mt is not None and (idx is None or mt > idx))
            except OSError:
                maybe = False
            return {"inRepo": True, "repo": os.path.basename(d), "mayHaveUncommitted": maybe}
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    return {"inRepo": False}
