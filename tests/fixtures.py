"""Synthetic Claude-home builder. Written by hand from the documented record shapes; it never
calls agentdeck code, so a parser bug cannot make its own fixture agree with it."""
import json
import os

HOME_MARK = "SYNTH"


def _w(path, records):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for r in records:
            fh.write((r if isinstance(r, str) else json.dumps(r)) + "\n")


def user(text, ts="2030-01-01T00:00:00.000Z", cwd="/work/example"):
    return {"type": "user", "timestamp": ts, "cwd": cwd, "message": {"role": "user", "content": text}}


def assistant(blocks, msg_id, ts, stop=None, usage=None, model="model-x", cwd="/work/example"):
    return {"type": "assistant", "timestamp": ts, "cwd": cwd,
            "message": {"id": msg_id, "role": "assistant", "model": model, "stop_reason": stop,
                        "usage": usage or {}, "content": blocks}}


def tool_use(tid, name, inp):
    return {"type": "tool_use", "id": tid, "name": name, "input": inp}


def tool_result(tid, text, is_error=False, agent_id=None, ts="2030-01-01T00:00:05.000Z"):
    rec = {"type": "user", "timestamp": ts,
           "message": {"role": "user", "content": [
               {"type": "tool_result", "tool_use_id": tid, "content": text, "is_error": is_error}]}}
    if agent_id:
        rec["toolUseResult"] = {"isAsync": True, "status": "async_launched", "agentId": agent_id}
    return rec


def make_home(root, now_age=None):
    """Returns paths. Layout: projects/-work-example/{S1}.jsonl + S1/subagents/agent-*.jsonl"""
    home = os.path.join(root, "claude")
    proj = os.path.join(home, "projects", "-work-example")
    u1 = {"input_tokens": 10, "output_tokens": 20, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 1000}
    s1 = os.path.join(proj, "sess-1.jsonl")
    _w(s1, [
        {"type": "ai-title", "aiTitle": "Synthetic session"},
        user("hello needle-alpha please"),
        assistant([{"type": "text", "text": "ok"}], "m1", "2030-01-01T00:00:01.000Z", usage=u1),
        # same message id repeated (streamed blocks): usage must be counted once
        assistant([tool_use("tu-A", "Agent", {"description": "do A", "subagent_type": "worker-a", "prompt": "x"})],
                  "m1", "2030-01-01T00:00:02.000Z", usage=u1),
        assistant([tool_use("tu-B", "Agent", {"description": "do B", "subagent_type": "worker-b", "prompt": "y"})],
                  "m2", "2030-01-01T00:00:03.000Z", usage={"input_tokens": 1, "output_tokens": 2}),
        tool_result("tu-A", "launched", agent_id="aaa"),
        tool_result("tu-B", "launched", agent_id="bbb"),
        "this line is not json",
    ])
    sub = os.path.join(proj, "sess-1", "subagents")
    _w(os.path.join(sub, "agent-aaa.jsonl"), [
        user("task A", cwd="/work/example"),
        assistant([tool_use("tu-C", "Agent", {"description": "nested C", "subagent_type": "worker-c"})],
                  "a1", "2030-01-01T00:01:00.000Z", usage={"input_tokens": 5, "output_tokens": 5}),
        tool_result("tu-C", "launched", agent_id="ccc"),
    ])
    _w(os.path.join(sub, "agent-aaa.meta.json"), [{"agentType": "worker-a", "description": "do A", "toolUseId": "tu-A", "spawnDepth": 1}])
    _w(os.path.join(sub, "agent-bbb.jsonl"), [
        user("task B"),
        assistant([tool_use("tu-Z", "Bash", {"command": "make test"})], "b1", "2030-01-01T00:02:00.000Z"),
        tool_result("tu-Z", "boom: exit 1", is_error=True),
    ])
    _w(os.path.join(sub, "agent-bbb.meta.json"), [{"agentType": "worker-b", "description": "do B", "toolUseId": "tu-B", "spawnDepth": 1}])
    _w(os.path.join(sub, "agent-ccc.jsonl"), [
        user("task C"),
        assistant([{"type": "text", "text": "all finished"}], "c1", "2030-01-01T00:03:00.000Z", stop="end_turn"),
    ])
    _w(os.path.join(sub, "agent-ccc.meta.json"), [{"agentType": "worker-c", "description": "nested C", "toolUseId": "tu-C", "spawnDepth": 2}])
    # orphan: meta names a tool_use nobody spawned
    _w(os.path.join(sub, "agent-ddd.jsonl"), [user("orphan task")])
    _w(os.path.join(sub, "agent-ddd.meta.json"), [{"agentType": "worker-d", "toolUseId": "tu-missing"}])
    # agents
    ad = os.path.join(home, "agents")
    os.makedirs(ad, exist_ok=True)
    with open(os.path.join(ad, "alpha.md"), "w", encoding="utf-8") as fh:
        fh.write("---\nname: alpha\ndescription: Does alpha things\nmodel: sonnet\ntools: Read, Grep\n---\nBody text\n")
    with open(os.path.join(ad, "beta.md"), "w", encoding="utf-8") as fh:
        fh.write("---\nname: beta\ndescription: >\n  folded text\n  continues\ntools:\n  - Bash\n  - Edit\n---\n")
    with open(os.path.join(ad, "broken.md"), "w", encoding="utf-8") as fh:
        fh.write("no frontmatter here\n")
    return {"home": home, "session": s1, "sub": sub, "agents": ad}


def set_age(paths, now, age):
    for p in paths:
        os.utime(p, (now - age, now - age))


# ---- status / attention scenario (A1). Hand-written from the documented record shapes. ----
from datetime import datetime, timezone

NOW = 1900000000.0  # fixed "current time" injected as the store clock


def iso(offset_seconds):
    """ISO timestamp `offset_seconds` before NOW."""
    return datetime.fromtimestamp(NOW - offset_seconds, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _sub(sub, aid, agent_type, records, age, finished=False):
    _w(os.path.join(sub, "agent-%s.jsonl" % aid), records)
    meta = {"agentType": agent_type, "description": "run " + aid, "toolUseId": "tu-" + aid}
    if finished:
        meta["finished"] = True
    _w(os.path.join(sub, "agent-%s.meta.json" % aid), [meta])
    set_age([os.path.join(sub, "agent-%s.jsonl" % aid)], NOW, age)


def make_status_home(root):
    """Layout with one run per status/attention case. Ages are seconds before NOW.

    sess-main  main session (age 30): spawns every sub below; has an open AskUserQuestion.
      perm     running, Bash open for 60 s, last record 60 s ago  -> permission prompt
      toolopen running (age 200), Bash open for 400 s             -> tool_open (>= 300 s)
      stalerun quiet 1200 s, no open tool, not finished            -> stale
      errs     6 failed tool calls, finished by assistant_end      -> done (no attention)
      errs2    6 failed tool calls, still running                   -> errors
      longrun  first record 40 min before, last 10 s ago, running   -> long
      donerun  ended turn                                           -> done
      secretr  tool call with a token + a password in it
    sess-end   main turn ended (age 90) but its child run `kid` is running (age 15)
    sess-old   finished session, age 5000 (outside 1h, inside 6h)
    sess-sdk   headless session (entrypoint sdk-cli), age 20
    """
    home = os.path.join(root, "claude2")
    proj = os.path.join(home, "projects", "-work-status")
    main = os.path.join(proj, "sess-main.jsonl")
    ask = tool_use("ask-1", "AskUserQuestion", {"questions": [{"question": "which one"}]})
    _w(main, [
        user("start", ts=iso(3000), cwd="/work/status"),
        assistant([tool_use("tu-perm", "Agent", {"description": "p", "subagent_type": "perm"})], "m1", iso(2900)),
        assistant([ask], "m2", iso(30)),
    ])
    set_age([main], NOW, 30)
    sub = os.path.join(proj, "sess-main", "subagents")
    _sub(sub, "perm", "perm-agent", [
        user("go", ts=iso(100)),
        assistant([tool_use("b1", "Bash", {"command": "make build"})], "p1", iso(60)),
    ], age=60)
    _sub(sub, "toolopen", "tool-agent", [
        user("go", ts=iso(500)),
        assistant([tool_use("b2", "Bash", {"command": "sleep 999"})], "t1", iso(400)),
    ], age=200)
    _sub(sub, "stalerun", "stale-agent", [
        user("go", ts=iso(1300)),
        assistant([{"type": "text", "text": "thinking"}], "s1", iso(1200)),
    ], age=1200)
    errs = [user("go", ts=iso(400))]
    for i in range(6):
        errs.append(assistant([tool_use("e%d" % i, "Bash", {"command": "false"})], "x%d" % i, iso(300 - i)))
        errs.append(tool_result("e%d" % i, "failed %d" % i, is_error=True, ts=iso(299 - i)))
    _sub(sub, "errs2", "err-agent", errs, age=20)
    _sub(sub, "errs", "err-done-agent",
         errs + [assistant([{"type": "text", "text": "gave up"}], "xe", iso(250), stop="end_turn")], age=100)
    _sub(sub, "longrun", "long-agent", [
        user("go", ts=iso(2400)),
        assistant([{"type": "text", "text": "working"}], "l1", iso(10)),
    ], age=10)
    _sub(sub, "donerun", "done-agent", [
        user("go", ts=iso(500)),
        assistant([{"type": "text", "text": "all done"}], "d1", iso(450), stop="end_turn"),
    ], age=450)
    _sub(sub, "secretr", "secret-agent", [
        user("go", ts=iso(200)),
        assistant([tool_use("sx", "Bash", {"command": "curl -H 'Authorization: Bearer abcdefghijklmnop1234' https://x.test --password=hunter2xyz"})],  # gitleaks:allow (fake test value)
                  "sc1", iso(100)),
        tool_result("sx", "token ghp_" + "A1b2C3d4E5" * 4 + " leaked", is_error=True, ts=iso(90)),
    ], age=90)
    old = os.path.join(proj, "sess-old.jsonl")
    _w(old, [user("older needle-q token=hunter2xyz", ts=iso(5100), cwd="/work/status"),
             assistant([{"type": "text", "text": "fin"}], "o1", iso(5000), stop="end_turn")])
    set_age([old], NOW, 5000)
    # a main session whose own turn ended while a child is still running
    ended = os.path.join(proj, "sess-end.jsonl")
    _w(ended, [user("kick off", ts=iso(300), cwd="/work/status"),
               assistant([{"type": "text", "text": "delegated"}], "q1", iso(100), stop="end_turn")])
    set_age([ended], NOW, 90)
    _sub(os.path.join(proj, "sess-end", "subagents"), "kid", "kid-agent", [user("go", ts=iso(30))], age=15)
    sdk = os.path.join(proj, "sess-sdk.jsonl")
    rec = user("headless go", ts=iso(25), cwd="/work/status")
    rec["entrypoint"] = "sdk-cli"
    _w(sdk, [rec, assistant([{"type": "text", "text": "ok"}], "h1", iso(20), stop="end_turn")])
    set_age([sdk], NOW, 20)
    return {"home": home, "sub": sub}


# ---- tokens and cost scenario (A1). Prices live in the test config, so the expected numbers
# below are plain arithmetic done by hand from those prices, not read back from the code. ----
USAGE_PRICES = {
    "test-model": {"input": 1, "output": 5, "cache_read": 0.1, "cache_write_5m": 1.25, "cache_write_1h": 2},
    "tier-model": {"input": 1, "output": 2, "cache_read": 0.5, "cache_write_5m": 0.5, "cache_write_1h": 0.5,
                   "long": {"input": 10, "output": 20, "cache_read": 5, "cache_write_5m": 5, "cache_write_1h": 5}},
}


def make_usage_home(root):
    """One session `u1` (age 60) plus a subagent `w1`.

    main:  a5 (27.8 h ago, previous 24h window) test-model in=1000
           a1 twice (streamed copies, same id) test-model in=1000 out=2000 cr=10000 cc=4000 (1h 3000, 5m 1000)
           a3 mystery-model in=100 out=100          (no price: must stay unpriced)
           a4 <synthetic> zeros                      (ignored)
           a2 test-model in=500 out=500 (latest real message: prompt 500)
    w1:    b1 test-model in=200 out=300; c1 tier-model in=150000 out=1000 (over 100k: long prices)
    """
    home = os.path.join(root, "claude3")
    proj = os.path.join(home, "projects", "-work-usage")
    a1 = {"input_tokens": 1000, "output_tokens": 2000, "cache_read_input_tokens": 10000,
          "cache_creation_input_tokens": 4000,
          "cache_creation": {"ephemeral_1h_input_tokens": 3000, "ephemeral_5m_input_tokens": 1000}}
    txt = [{"type": "text", "text": "x"}]
    main = os.path.join(proj, "u1.jsonl")
    _w(main, [
        user("hi", ts=iso(101000), cwd="/work/usage"),
        assistant(txt, "a5", iso(100000), usage={"input_tokens": 1000, "output_tokens": 0}, model="test-model"),
        assistant(txt, "a1", iso(500), usage=a1, model="test-model"),
        assistant(txt, "a1", iso(499), usage=a1, model="test-model"),
        assistant(txt, "a3", iso(450), usage={"input_tokens": 100, "output_tokens": 100}, model="mystery-model"),
        assistant(txt, "a4", iso(350), usage={"input_tokens": 0, "output_tokens": 0}, model="<synthetic>"),
        assistant(txt, "a2", iso(300), usage={"input_tokens": 500, "output_tokens": 500}, model="test-model"),
    ])
    set_age([main], NOW, 60)
    sub = os.path.join(proj, "u1", "subagents")
    _sub(sub, "w1", "worker-u", [
        user("go", ts=iso(250)),
        assistant(txt, "b1", iso(240), usage={"input_tokens": 200, "output_tokens": 300}, model="test-model"),
        assistant(txt, "c1", iso(230), usage={"input_tokens": 150000, "output_tokens": 1000}, model="tier-model"),
    ], age=50)
    return {"home": home}


# ---- A2: graph, messages, insights, routing, agent sources (hand-written) ----
A2_DESC = {
    "alpha": "Orchestrates multi step feature work across specialists such as beta",
    "beta": "Reviews finished changes and reports missing tests plus unclear naming",
    "gamma": "Reviews finished changes and reports missing tests plus unclear naming",
    "lint": "Formats code and fixes trivial style findings",
    "extra1": "Writes quarterly planning documents",
}
A2_SECRET = "Bearer " + "abcdefghij1234567890"


def _agent_md(path, name, desc, tools=""):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("---\nname: %s\ndescription: %s\n%s---\nbody\n" % (name, desc, ("tools: %s\n" % tools) if tools else ""))


def make_a2_home(root):
    """Sessions: m1 (main, age 30) spawns s1 (alpha), s3 (alpha); s1 spawns s2 (beta).

    Runs (seconds before NOW): s1 first 600 last 300 (dur 300), tools Agent,Bash,Bash(error),Read;
    s3 first 900 last 400 (dur 500), no tools; s2 first 200 last 100 (dur 100), tool Read.
    Agents on disk: alpha (tools Agent), beta, gamma (same description as beta), kit:lint (plugin
    via the installed-plugins index), extra1 (an extra dir). Routing file: alpha, kit:lint, ghost
    (does not exist), beta.
    """
    home = os.path.join(root, "claude4")
    proj = os.path.join(home, "projects", "-work-a2")
    _agent_md(os.path.join(home, "agents", "alpha.md"), "alpha", A2_DESC["alpha"], "Agent, Read")
    _agent_md(os.path.join(home, "agents", "beta.md"), "beta", A2_DESC["beta"], "Read")
    _agent_md(os.path.join(home, "agents", "gamma.md"), "gamma", A2_DESC["gamma"], "Read")
    pdir = os.path.join(root, "plugin-kit")
    _agent_md(os.path.join(pdir, "agents", "lint.md"), "lint", A2_DESC["lint"], "Bash")
    os.makedirs(os.path.join(home, "plugins"), exist_ok=True)
    with open(os.path.join(home, "plugins", "installed_plugins.json"), "w") as fh:
        json.dump({"version": 2, "plugins": {"kit@market": [{"scope": "user", "installPath": pdir}]}}, fh)
    extra = os.path.join(root, "extra-agents")
    _agent_md(os.path.join(extra, "extra1.md"), "extra1", A2_DESC["extra1"])
    routing = os.path.join(root, "CLAUDE.md")
    with open(routing, "w") as fh:
        fh.write("# Routing\n\n| Work | Agent |\n|---|---|\n| Plan work | `alpha` |\n| Fix style | `kit:lint` |\n"
                 "| Tune queries | `ghost` |\n\n- Check security -> `beta`\n- Just prose, no agent here\n")
    main = os.path.join(proj, "m1.jsonl")
    txt = [{"type": "text", "text": "x"}]
    note = ("<task-notification>\n<task-id>q</task-id>\n<tool-use-id>tu-1</tool-use-id>\n<status>completed</status>\n"
            "<summary>Agent alpha completed</summary>\n<result>All done</result>\n</task-notification>")
    _w(main, [
        user("kick off", ts=iso(1000), cwd="/work/a2"),
        assistant([tool_use("tu-3", "Agent", {"description": "second", "subagent_type": "alpha", "prompt": "do the other part"})], "m0", iso(950)),
        assistant([tool_use("tu-1", "Agent", {"description": "first", "subagent_type": "alpha",
                                               "prompt": "Please implement the thing. Authorization: " + A2_SECRET})], "m1", iso(800)),
        assistant([tool_use("tu-m", "SendMessage", {"to": "beta", "message": "status?", "summary": "ping"})], "m2", iso(700)),
        user(note, ts=iso(50)),
    ])
    set_age([main], NOW, 30)
    sub = os.path.join(proj, "m1", "subagents")
    _sub(sub, "s1", "alpha", [
        user("go", ts=iso(600)),
        assistant([tool_use("tu-2", "Agent", {"description": "nested", "subagent_type": "beta", "prompt": "check it"})], "a1", iso(550)),
        assistant([tool_use("b1", "Bash", {"command": "make"})], "a2", iso(500)),
        tool_result("b1", "ok", ts=iso(499)),
        assistant([tool_use("b2", "Bash", {"command": "make test"})], "a3", iso(400)),
        tool_result("b2", "boom", is_error=True, ts=iso(399)),
        assistant([tool_use("r1", "Read", {"file_path": "/work/a2/x.py"})], "a4", iso(320)),
        tool_result("r1", "text", ts=iso(300)),
    ], age=300, finished=True)
    # meta of s1 must name the spawning tool in the main session
    with open(os.path.join(sub, "agent-s1.meta.json"), "w") as fh:
        json.dump({"agentType": "alpha", "description": "first", "toolUseId": "tu-1", "finished": True}, fh)
    _sub(sub, "s3", "alpha", [user("go", ts=iso(900)), assistant(txt, "c1", iso(400), stop="end_turn")], age=400, finished=True)
    with open(os.path.join(sub, "agent-s3.meta.json"), "w") as fh:
        json.dump({"agentType": "alpha", "description": "second", "toolUseId": "tu-3", "finished": True}, fh)
    _sub(sub, "s2", "beta", [
        user("go", ts=iso(200)),
        assistant([tool_use("r2", "Read", {"file_path": "/work/a2/y.py"})], "d1", iso(150)),
        tool_result("r2", "text", ts=iso(100)),
    ], age=100, finished=True)
    with open(os.path.join(sub, "agent-s2.meta.json"), "w") as fh:
        json.dump({"agentType": "beta", "description": "nested", "toolUseId": "tu-2", "finished": True}, fh)
    return {"home": home, "extra": extra, "routing": routing, "plugin": pdir}
