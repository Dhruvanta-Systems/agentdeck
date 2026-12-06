"""Parse Claude Code session transcripts (JSONL) and subagent transcripts.

Layout (observed on real installs):
  <home>/projects/<encoded-cwd>/<sessionId>.jsonl
  <home>/projects/<encoded-cwd>/<sessionId>/subagents/agent-<id>.jsonl
  <home>/projects/<encoded-cwd>/<sessionId>/subagents/agent-<id>.meta.json
Records carry type (user/assistant/system/ai-title/...), timestamp, cwd, message{role,model,
usage,stop_reason,content}. A spawn is an assistant tool_use named Agent (or Task); its
tool_result record carries toolUseResult.agentId. The meta file holds agentType, description,
toolUseId (the spawning tool_use id), spawnDepth and model.
"""
import json
import os
import re
import threading
from datetime import datetime, timezone

from .redact import redact

SPAWN_TOOLS = ("Agent", "Task")
SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_CACHE = {}
_CACHE_MAX = 1500  # bounded: keeps the server far under 200 MB
FEED_KEEP = 40
MAX_TOOL_NAME = 80  # tool names come from transcripts: cap what is kept, tallied and shown
_REDACT_SLACK = 512
_CACHE_LOCK = threading.Lock()
BUCKET_SECONDS = 300  # token usage is kept in 5-minute buckets so any window can be summed
LONG_PROMPT = 100000  # prompts over this size are priced separately by tiered models (Haiku 5.5)
USER_WAIT_TOOLS = ("AskUserQuestion", "ExitPlanMode")  # tools that block on the person
MESSAGE_KEEP = 60  # messages kept per transcript (newest)
MESSAGE_TEXT = 400
NOTE_TAG = "<task-notification>"  # agent/background results arrive as a user record starting with this
_NOTE_FIELDS = {}
for _f in ("task-id", "tool-use-id", "status", "summary", "result"):
    _NOTE_FIELDS[_f] = re.compile(r"<%s>(.*?)</%s>" % (_f, _f), re.S)


def parse_notification(text):
    """Fields of a <task-notification> block, or None if the text is not one."""
    if not isinstance(text, str) or not text.lstrip().startswith(NOTE_TAG):
        return None
    out = {}
    for k, rx in _NOTE_FIELDS.items():
        m = rx.search(text[:20000])
        out[k] = m.group(1).strip() if m else None
    return out


def safe_id(value):
    """True only for a plain file-name-like id: no separators, no leading dot, no '..'."""
    return bool(isinstance(value, str) and SAFE_ID.match(value) and ".." not in value)


def parse_ts(s):
    if not isinstance(s, str):
        return None
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.timestamp()


def read_jsonl_sized(path):
    """Like read_jsonl but yields (record, raw_line_bytes) so callers can bound work by file bytes."""
    try:
        fh = open(path, "rb")
    except OSError:
        return
    with fh:
        for raw in fh:
            n = len(raw)
            try:
                d = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                yield None, n
                continue
            yield (d if isinstance(d, dict) else None), n


def read_jsonl(path):
    try:
        fh = open(path, "r", encoding="utf-8", errors="replace")
    except OSError:
        return
    with fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if isinstance(d, dict):
                yield d


def text_of(content):
    """Plain text of a message content (string or block list)."""
    if isinstance(content, str):
        return content
    out = []
    if isinstance(content, list):
        for b in content:
            if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str):
                out.append(b["text"])
    return "\n".join(out)


def _short(s, n=200):
    # Collapse whitespace FIRST (a long run of blanks must not eat the budget), keep only the
    # head that can survive truncation plus slack so a secret straddling the cut is seen whole,
    # then redact. Work is bounded by n, not by the input length.
    s = " ".join(str(s).split())
    long = len(s) > n + _REDACT_SLACK
    s = redact(s[: n + _REDACT_SLACK])
    return s if len(s) <= n and not long else s[: n - 1] + "…"


def _tool_summary(block):
    inp = block.get("input") if isinstance(block.get("input"), dict) else {}
    for key in ("description", "command", "file_path", "path", "pattern", "url", "query"):
        if isinstance(inp.get(key), str):
            return "%s: %s" % (_short(block.get("name", "tool"), MAX_TOOL_NAME), _short(inp[key], 120))
    return _short(block.get("name", "tool"), MAX_TOOL_NAME)


def summarize_file(path):
    """One pass over a transcript. Cached on (mtime, size)."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (path, st.st_mtime_ns, st.st_size)
    with _CACHE_LOCK:
        hit = _CACHE.get(path)
    if hit and hit[0] == key:
        return hit[1]
    s = {
        "path": path, "mtime": st.st_mtime, "cwd": None, "model": None, "title": None,
        "first_ts": None, "last_ts": None, "first_prompt": None,
        "tokens": {"input": 0, "output": 0, "cache_read": 0, "cache_creation": 0},
        "last_action": None, "errors": [], "last_event": None, "spawns": [], "spawn_results": {},
        "entrypoint": None, "tool_calls": 0, "tools": {}, "error_count": 0,
        "feed": [], "open_tools": {}, "waiting": None,
        "usage": {}, "last_prompt": None, "messages": [],
    }
    open_tools, feed_by_id = {}, {}
    usage_by_msg = {}
    spawns = {}
    for d in read_jsonl(path):
        t = d.get("type")
        if t == "ai-title" and isinstance(d.get("aiTitle"), str):
            s["title"] = _short(d["aiTitle"], 200)
            continue
        ts = parse_ts(d.get("timestamp"))
        if ts is not None:
            s["first_ts"] = s["first_ts"] or ts
            s["last_ts"] = ts
        if isinstance(d.get("cwd"), str) and not s["cwd"]:
            s["cwd"] = d["cwd"]
        if isinstance(d.get("entrypoint"), str) and not s["entrypoint"]:
            s["entrypoint"] = d["entrypoint"][:40]
        msg = d.get("message") if isinstance(d.get("message"), dict) else None
        if t == "system" and d.get("subtype") == "api_error":
            s["last_event"] = "api_error"
            if len(s["errors"]) < 5:
                s["errors"].append("api_error")
        elif t == "assistant" and msg:
            if isinstance(msg.get("model"), str):
                s["model"] = msg["model"]
            u = msg.get("usage")
            if isinstance(u, dict):
                usage_by_msg[msg.get("id") or d.get("uuid")] = (u, msg.get("model"), ts or s["last_ts"])
            content = msg.get("content")
            tool_blocks = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_use"] \
                if isinstance(content, list) else []
            if tool_blocks:
                s["last_action"] = _tool_summary(tool_blocks[-1])
                for b in tool_blocks:
                    name = (b.get("name") if isinstance(b.get("name"), str) else "tool")[:MAX_TOOL_NAME]
                    s["tool_calls"] += 1
                    s["tools"][name] = s["tools"].get(name, 0) + 1
                    entry = {"ts": ts or s["last_ts"], "tool": name, "summary": _tool_summary(b), "error": False}
                    s["feed"].append(entry)
                    if len(s["feed"]) > 2 * FEED_KEEP:
                        del s["feed"][:-FEED_KEEP]
                    binp = b.get("input") if isinstance(b.get("input"), dict) else {}
                    if name in SPAWN_TOOLS and isinstance(binp.get("prompt"), str):
                        s["messages"].append({
                            "ts": ts or s["last_ts"], "kind": "dispatch",
                            "to": _short(binp.get("subagent_type") or "agent", 80),
                            "text": _short(binp["prompt"], MESSAGE_TEXT), "toolUseId": b.get("id"), "status": None})
                    elif name == "SendMessage" and isinstance(binp.get("message"), str):
                        s["messages"].append({
                            "ts": ts or s["last_ts"], "kind": "message", "to": _short(binp.get("to") or "", 80),
                            "text": _short(binp["message"], MESSAGE_TEXT), "toolUseId": b.get("id"), "status": None})
                    if len(s["messages"]) > 2 * MESSAGE_KEEP:
                        del s["messages"][:-MESSAGE_KEEP]
                    if isinstance(b.get("id"), str):
                        open_tools[b["id"]] = {"name": name, "ts": ts or s["last_ts"], "summary": entry["summary"]}
                        feed_by_id[b["id"]] = entry
                for b in tool_blocks:
                    if b.get("name") in SPAWN_TOOLS and isinstance(b.get("id"), str):
                        inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                        spawns[b["id"]] = {
                            "toolUseId": b["id"],
                            "description": _short(inp.get("description", ""), 120),
                            "subagentType": inp.get("subagent_type") if isinstance(inp.get("subagent_type"), str) else None,
                        }
            else:
                txt = text_of(content)
                if txt:
                    s["last_action"] = "said: " + _short(txt, 160)
            s["last_event"] = "assistant_end" if msg.get("stop_reason") in ("end_turn", "stop_sequence") \
                else "assistant_tool" if tool_blocks else "assistant"
        elif t == "user" and msg:
            content = msg.get("content")
            blocks = content if isinstance(content, list) else []
            results = [b for b in blocks if isinstance(b, dict) and b.get("type") == "tool_result"]
            if results:
                last_err = False
                for b in results:
                    tid = b.get("tool_use_id")
                    open_tools.pop(tid, None)
                    if b.get("is_error"):
                        last_err = True
                        s["error_count"] += 1
                        if tid in feed_by_id:
                            feed_by_id[tid]["error"] = True
                        if len(s["errors"]) < 5:
                            s["errors"].append(_short(text_of(b.get("content")) or "tool error", 200))
                    else:
                        last_err = False
                s["last_event"] = "tool_error" if last_err else "tool_ok"
                tur = d.get("toolUseResult")
                if isinstance(tur, dict) and isinstance(tur.get("agentId"), str):
                    for b in results:
                        if isinstance(b.get("tool_use_id"), str):
                            s["spawn_results"][b["tool_use_id"]] = tur["agentId"]
            else:
                txt = text_of(content)
                note = parse_notification(txt)
                if note:
                    # an agent or background task reported back: not a person talking
                    body = " ".join(x for x in (note["summary"], note["result"]) if x)
                    s["messages"].append({
                        "ts": ts or s["last_ts"], "kind": "result", "to": None, "text": _short(body, MESSAGE_TEXT),
                        "toolUseId": note["tool-use-id"], "status": _short(note["status"] or "", 20) or None})
                    continue
                s["last_event"] = "user"
                if txt and s["first_prompt"] is None:
                    s["first_prompt"] = _short(txt, 200)
    for u, model, uts in usage_by_msg.values():
        _add_usage(s, u, model, uts)
        for k, f in (("input", "input_tokens"), ("output", "output_tokens"),
                     ("cache_read", "cache_read_input_tokens"),
                     ("cache_creation", "cache_creation_input_tokens")):
            v = u.get(f)
            if isinstance(v, int) and not isinstance(v, bool):
                s["tokens"][k] += v
    s["spawns"] = list(spawns.values())
    del s["messages"][:-MESSAGE_KEEP]
    for m in s["messages"]:  # name who reported: the spawn's agent type, else a background task
        if m["kind"] == "result":
            sp = spawns.get(m["toolUseId"])
            m["from"] = _short(sp["subagentType"] or sp["description"] or "agent", 80) if sp else "background task"
    del s["feed"][:-FEED_KEEP]
    s["open_tools"] = open_tools
    for tid, ot in open_tools.items():
        if ot["name"] in USER_WAIT_TOOLS:
            s["waiting"] = {"id": tid, "tool": ot["name"], "ts": ot["ts"]}
    with _CACHE_LOCK:
        _CACHE.pop(path, None)  # re-insert at the newest end
        while len(_CACHE) >= _CACHE_MAX:  # evict the oldest, never the whole cache
            _CACHE.pop(next(iter(_CACHE)))
        _CACHE[path] = (key, s)
    return s


def _int(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else 0


def _add_usage(s, u, model, ts):
    """Fold one message's usage into the 5-minute buckets (called once per distinct message id)."""
    if not isinstance(model, str) or model.startswith("<"):  # "<synthetic>" carries no real usage
        return
    inp, out, cr = _int(u.get("input_tokens")), _int(u.get("output_tokens")), _int(u.get("cache_read_input_tokens"))
    cw = _int(u.get("cache_creation_input_tokens"))
    cc = u.get("cache_creation") if isinstance(u.get("cache_creation"), dict) else {}
    w1, w5 = _int(cc.get("ephemeral_1h_input_tokens")), _int(cc.get("ephemeral_5m_input_tokens"))
    if cw > w1 + w5:  # no breakdown (or a partial one): the rest is a 5-minute write
        w5 += cw - w1 - w5
    prompt = inp + cr + cw
    key = model[:80] + ("|long" if prompt > LONG_PROMPT else "")
    t = ts if ts is not None else s["mtime"]
    row = s["usage"].setdefault(int(t // BUCKET_SECONDS * BUCKET_SECONDS), {}).setdefault(key, [0, 0, 0, 0, 0, 0])
    for i, v in enumerate((inp, out, cr, w5, w1, 1)):
        row[i] += v
    if s["last_prompt"] is None or t >= s["last_prompt"][2]:
        s["last_prompt"] = (model[:80], prompt, t)


def classify(summary, now, live_seconds):
    """Status of one run: running | done | error | idle."""
    age = now - summary["mtime"]
    ev = summary["last_event"]
    if ev == "assistant_end":
        return "done"
    if age <= live_seconds:
        return "running"
    if ev in ("tool_error", "api_error"):
        return "error"
    return "idle"


def session_status(summary, now, live_seconds):
    return "live" if now - summary["mtime"] <= live_seconds else "idle"


def total_tokens(summary):
    t = summary["tokens"]
    return t["input"] + t["output"] + t["cache_read"] + t["cache_creation"]
