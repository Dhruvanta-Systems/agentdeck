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
from collections import OrderedDict
from datetime import datetime, timezone

from .redact import redact

SPAWN_TOOLS = ("Agent", "Task")
SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_CACHE = {}
_CACHE_MAX = 1500  # bounded: keeps the server's memory flat; raised (never past _CACHE_HARD) by reserve()
_CACHE_HARD = 6000
FEED_KEEP = 40
MAX_TOOL_NAME = 80  # tool names come from transcripts: cap what is kept, tallied and shown
_REDACT_SLACK = 512
_CACHE_LOCK = threading.Lock()
_FLIGHT = [threading.Lock() for _ in range(64)]  # one lock per file (striped): same-file callers share one parse
_STATS_LOCK = threading.Lock()
BYTES_READ = 0  # transcript bytes the parser has read in this process (tests assert nothing is read twice)
USAGE_WINDOW = 16  # message ids remembered per file to fold the repeated writes of one streamed message
HEAD_BYTES = 64  # first bytes kept to tell a rewritten file from a longer one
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


def reserve(n):
    """Make room for the working set so a poll never evicts what it is about to read (that would reparse
    every poll). Bounded: never past _CACHE_HARD."""
    global _CACHE_MAX
    _CACHE_MAX = min(_CACHE_HARD, max(_CACHE_MAX, int(n) + 64))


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


_WRAPPER_NAMES = ("command-name", "command-message", "command-args", "local-command-stdout", "local-command-stderr",
                  "local-command-caveat", "bash-input", "bash-stdout", "bash-stderr")
_COMMAND_MESSAGE = re.compile(r"<command-message>.*?</command-message>", re.S)
_WRAPPER_TAG = re.compile(r"</?(?:%s)>" % "|".join(_WRAPPER_NAMES))
_CUT_TAG = re.compile(r"</?(?:command|local-command|bash)[a-z-]*$")  # a tag cut in half by the length limit


def _unwrap(s):
    """Claude Code wraps slash commands and local command output in markup tags. Show what the person typed or
    saw as plain text: `<command-name>/loop</command-name>` becomes `/loop` with its args after it. Text only."""
    if "<" not in s:
        return s
    if "<command-name>" in s:
        s = _COMMAND_MESSAGE.sub("", s)  # the message is the command name again, without the slash
    s = _CUT_TAG.sub("", _WRAPPER_TAG.sub(" ", s))
    return " ".join(s.split())


def _short(s, n=200):
    # Collapse whitespace FIRST (a long run of blanks must not eat the budget), keep only the
    # head that can survive truncation plus slack so a secret straddling the cut is seen whole,
    # then redact. Work is bounded by n, not by the input length.
    s = " ".join(str(s).split())
    long = len(s) > n + _REDACT_SLACK
    s = redact(s[: n + _REDACT_SLACK])
    s = redact(_unwrap(s))  # wrapper markup out as text, then redacted again: a tag can have split a secret
    return s if len(s) <= n and not long else s[: n - 1] + "…"


def _tool_summary(block):
    inp = block.get("input") if isinstance(block.get("input"), dict) else {}
    for key in ("description", "command", "file_path", "path", "pattern", "url", "query"):
        if isinstance(inp.get(key), str):
            return "%s: %s" % (_short(block.get("name", "tool"), MAX_TOOL_NAME), _short(inp[key], 120))
    return _short(block.get("name", "tool"), MAX_TOOL_NAME)


def _new_summary(path, st):
    return {
        "path": path, "mtime": st.st_mtime, "cwd": None, "model": None, "title": None,
        "first_ts": None, "last_ts": None, "first_prompt": None,
        "tokens": {"input": 0, "output": 0, "cache_read": 0, "cache_creation": 0},
        "last_action": None, "errors": [], "last_event": None, "spawns": [], "spawn_results": {},
        "entrypoint": None, "tool_calls": 0, "tools": {}, "error_count": 0,
        "feed": [], "open_tools": {}, "waiting": None,
        "usage": {}, "last_prompt": None, "messages": [],
    }


class _Cont(object):
    """What is needed to carry on parsing a transcript from the byte where it stopped."""
    __slots__ = ("offset", "ino", "head", "open_tools", "feed_by_id", "spawns", "window", "seen")

    def __init__(self, ino, head):
        self.offset, self.ino, self.head = 0, ino, head
        self.open_tools, self.feed_by_id, self.spawns = {}, {}, {}
        self.window = OrderedDict()  # the last few message ids with what each added (see _record_usage)
        self.seen = set()  # hashes of older ids: a message replayed far from its first write is not added again


def _clone(s):
    """A copy of a summary that can be extended without changing the one other threads may be reading."""
    n = dict(s)
    for k in ("tokens", "spawn_results", "tools", "open_tools"):
        n[k] = dict(s[k])
    for k in ("errors", "feed", "messages", "spawns"):
        n[k] = list(s[k])
    n["usage"] = {b: {k: list(v) for k, v in rows.items()} for b, rows in s["usage"].items()}
    return n


def _head_of(path):
    try:
        with open(path, "rb") as fh:
            return fh.read(HEAD_BYTES)
    except OSError:
        return None


def _records(path, cont):
    """Yield the records after cont.offset, moving cont.offset past each line consumed. A last line with no
    newline is taken only once it is valid JSON; until then it is left for the next pass."""
    global BYTES_READ
    try:
        fh = open(path, "rb")
    except OSError:
        return
    read = 0
    try:
        with fh:
            fh.seek(cont.offset)
            for raw in fh:
                n = len(raw)
                read += n
                text = raw.decode("utf-8", "replace").strip()
                if text:
                    try:
                        d = json.loads(text)
                    except ValueError:
                        if not raw.endswith(b"\n"):
                            break  # half-written: wait for the rest
                        cont.offset += n  # a complete but broken line is skipped, as it always was
                        continue
                else:
                    d = None
                cont.offset += n
                if isinstance(d, dict):
                    yield d
    finally:
        with _STATS_LOCK:
            BYTES_READ += read


def _consume(s, cont, records):
    """Fold records into summary `s`. Everything that has to survive to the next call lives in `cont`."""
    open_tools, feed_by_id, spawns, window = cont.open_tools, cont.feed_by_id, cont.spawns, cont.window
    seen = cont.seen
    for d in records:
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
                _record_usage(s, window, seen, msg.get("id") or d.get("uuid"), (u, msg.get("model"), ts or s["last_ts"]))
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
                    fb = feed_by_id.pop(tid, None)  # answered: no longer needed, so this stays bounded by open calls
                    if b.get("is_error"):
                        last_err = True
                        s["error_count"] += 1
                        if fb is not None:
                            fb["error"] = True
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
    s["spawns"] = list(spawns.values())
    del s["messages"][:-MESSAGE_KEEP]
    for m in s["messages"]:  # name who reported: the spawn's agent type, else a background task
        if m["kind"] == "result":
            sp = spawns.get(m["toolUseId"])
            m["from"] = _short(sp["subagentType"] or sp["description"] or "agent", 80) if sp else "background task"
    del s["feed"][:-FEED_KEEP]
    s["open_tools"] = open_tools
    s["waiting"] = None
    for tid, ot in open_tools.items():
        if ot["name"] in USER_WAIT_TOOLS:
            s["waiting"] = {"id": tid, "tool": ot["name"], "ts": ot["ts"]}


def summarize_file(path):
    """One pass over a transcript, then only the bytes appended since. Cached on (mtime, size). A truncated or
    replaced file starts again from byte 0. Callers asking for the same file at once wait for ONE parse."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (path, st.st_mtime_ns, st.st_size)
    with _CACHE_LOCK:
        hit = _CACHE.get(path)
    if hit and hit[0] == key:
        return hit[1]
    with _FLIGHT[hash(path) % len(_FLIGHT)]:
        try:
            st = os.stat(path)
        except OSError:
            return None
        key = (path, st.st_mtime_ns, st.st_size)
        with _CACHE_LOCK:
            hit = _CACHE.get(path)
        if hit and hit[0] == key:
            return hit[1]  # another caller parsed it while this one waited
        prev = hit[1] if hit else None
        cont = hit[2] if hit else None
        if cont is not None and prev is not None and _can_resume(path, st, cont):
            if st.st_size == cont.offset:  # touched, nothing new: only the age moves
                s = dict(prev)
                s["mtime"] = st.st_mtime
            else:
                s = _clone(prev)
                s["mtime"] = st.st_mtime
                cont.open_tools = s["open_tools"]
                _consume(s, cont, _records(path, cont))
        else:
            s = _new_summary(path, st)
            cont = _Cont(st.st_ino, _head_of(path))
            _consume(s, cont, _records(path, cont))
        with _CACHE_LOCK:  # still inside the per-file lock: a waiting caller must find the result, not parse again
            _CACHE.pop(path, None)  # re-insert at the newest end
            while len(_CACHE) >= _CACHE_MAX:  # evict the oldest, never the whole cache
                _CACHE.pop(next(iter(_CACHE)))
            _CACHE[path] = (key, s, cont)
    return s


def _can_resume(path, st, cont):
    """True only if the file is the same one, only longer: same inode, not shorter than what was read, and
    the same first bytes (a rewritten or rotated file fails one of these)."""
    if st.st_ino != cont.ino or st.st_size < cont.offset:
        return False
    head = _head_of(path)
    return head is not None and len(head) >= len(cont.head) and head[:len(cont.head)] == cont.head


def _record_usage(s, window, seen, key, val):
    """Add one message's usage. A message is written several times as it streams, all with the same id: the
    newest write replaces the older one, so the older one's contribution is taken back out first. Only the last
    USAGE_WINDOW ids are kept in full (the repeats are adjacent), which keeps memory flat for huge files; older
    ids are remembered as hashes only, so a history replayed far from its first write is not added twice."""
    old = window.pop(key, None)
    if old is not None:
        _unfold(s, old)
    elif hash(key) in seen:
        return
    window[key] = _fold(s, *val)
    while len(window) > USAGE_WINDOW:
        seen.add(hash(window.popitem(last=False)[0]))


def _fold(s, u, model, ts):
    toks = []
    for k, f in (("input", "input_tokens"), ("output", "output_tokens"),
                 ("cache_read", "cache_read_input_tokens"),
                 ("cache_creation", "cache_creation_input_tokens")):
        v = u.get(f)
        v = v if isinstance(v, int) and not isinstance(v, bool) else 0
        s["tokens"][k] += v
        toks.append((k, v))
    return toks, _add_usage(s, u, model, ts)


def _unfold(s, rec):
    toks, applied = rec
    for k, v in toks:
        s["tokens"][k] -= v
    if applied:
        bucket, key, vals = applied
        rows = s["usage"].get(bucket)
        row = rows.get(key) if rows else None
        if row is not None:
            for i, v in enumerate(vals):
                row[i] -= v
            if not any(row):
                del rows[key]
                if not rows:
                    del s["usage"][bucket]


def _int(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else 0


def _add_usage(s, u, model, ts):
    """Fold one message's usage into the 5-minute buckets. Returns what was added (None if nothing was)."""
    if not isinstance(model, str) or model.startswith("<"):  # "<synthetic>" carries no real usage
        return None
    inp, out, cr = _int(u.get("input_tokens")), _int(u.get("output_tokens")), _int(u.get("cache_read_input_tokens"))
    cw = _int(u.get("cache_creation_input_tokens"))
    cc = u.get("cache_creation") if isinstance(u.get("cache_creation"), dict) else {}
    w1, w5 = _int(cc.get("ephemeral_1h_input_tokens")), _int(cc.get("ephemeral_5m_input_tokens"))
    if cw > w1 + w5:  # no breakdown (or a partial one): the rest is a 5-minute write
        w5 += cw - w1 - w5
    prompt = inp + cr + cw
    key = model[:80] + ("|long" if prompt > LONG_PROMPT else "")
    t = ts if ts is not None else s["mtime"]
    bucket = int(t // BUCKET_SECONDS * BUCKET_SECONDS)
    vals = (inp, out, cr, w5, w1, 1)
    row = s["usage"].setdefault(bucket, {}).setdefault(key, [0, 0, 0, 0, 0, 0])
    for i, v in enumerate(vals):
        row[i] += v
    if s["last_prompt"] is None or t >= s["last_prompt"][2]:
        s["last_prompt"] = (model[:80], prompt, t)
    return bucket, key, vals  # what was added, so a later write of the same message can take it back out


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
