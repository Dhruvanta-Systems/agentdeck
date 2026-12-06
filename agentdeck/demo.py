"""--demo: a complete, fully synthetic Claude home, so the dashboard can be shown (screenshots,
the docs/ mock page, a first look) without reading any real session.

Everything here is invented: names, paths, prompts, token counts and prices. The home is written
to a fresh temporary directory at start-up, with file times set relative to "now" so every status
(running, stale, done, waiting) is on screen, and removed when the server stops.
"""
import json
import os
import shutil
import tempfile
import time

from . import config
from .store import Store

PRICES = {  # invented, per million tokens: not any vendor's real price list
    "demo-large": {"input": 4, "output": 20, "cache_read": 0.4, "cache_write_5m": 5, "cache_write_1h": 8},
    "demo-small": {"input": 0.5, "output": 2.5, "cache_read": 0.05, "cache_write_5m": 0.6, "cache_write_1h": 1},
}
AGENTS = {  # name: (description, tools)
    "orchestrator": ("Splits a feature into steps and hands them to the planner, the implementer and the reviewer, then merges the results.", "Agent, Read, Grep"),
    "planner": ("Turns a feature request into an ordered plan of small steps with acceptance checks.", "Read, Grep"),
    "implementer": ("Writes and edits application code for one planned step and runs the unit tests for it.", "Read, Edit, Bash"),
    "reviewer": ("Reads a finished change and reports bugs, missing tests and unclear naming.", "Read, Grep"),
    "test-runner": ("Runs the project test suites and reports failures with the failing assertion.", "Bash, Read"),
    "security-checker": ("Checks a change for unsafe input handling, secrets and risky dependencies.", "Read, Grep"),
    "docs-writer": ("Writes user documentation and release notes for a finished change.", "Read, Edit"),
    "release-bridge": ("Bridges a merged change to the deploy checklist and tags the release.", "Read, Bash"),
    "db-migrator": ("Writes and checks database schema changes before they are applied.", "Read, Edit, Bash"),
    "code-reviewer": ("Reads a finished change and reports bugs, missing tests and unclear naming.", "Read, Grep"),
}
PLUGIN_AGENTS = {"acme-kit": {"linter": ("Runs the formatter and linter and fixes trivial style findings.", "Bash, Edit")}}


def _iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + ".000Z"


class _Writer:
    def __init__(self, path, cwd, entry="cli"):
        self.path, self.cwd, self.entry, self.recs, self.n = path, cwd, entry, [], 0

    def _base(self, kind, t):
        return {"type": kind, "timestamp": _iso(t), "cwd": self.cwd, "entrypoint": self.entry}

    def user(self, t, text):
        r = self._base("user", t)
        r["message"] = {"role": "user", "content": text}
        self.recs.append(r)

    def say(self, t, text, model="demo-large", usage=None, end=True):
        self.n += 1
        r = self._base("assistant", t)
        r["message"] = {"id": "m%d-%s" % (self.n, os.path.basename(self.path)[:8]), "role": "assistant", "model": model,
                        "stop_reason": "end_turn" if end else None, "usage": usage or {},
                        "content": [{"type": "text", "text": text}]}
        self.recs.append(r)

    def tool(self, t, tid, name, inp, model="demo-large", usage=None):
        self.n += 1
        r = self._base("assistant", t)
        r["message"] = {"id": "m%d-%s" % (self.n, os.path.basename(self.path)[:8]), "role": "assistant", "model": model,
                        "stop_reason": "tool_use", "usage": usage or {},
                        "content": [{"type": "tool_use", "id": tid, "name": name, "input": inp}]}
        self.recs.append(r)

    def result(self, t, tid, text, error=False, agent_id=None):
        r = self._base("user", t)
        r["message"] = {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tid, "content": text,
                                                     "is_error": error}]}
        if agent_id:
            r["toolUseResult"] = {"isAsync": True, "status": "async_launched", "agentId": agent_id}
        self.recs.append(r)

    def note(self, t, tid, summary, result, status="completed"):
        self.user(t, "<task-notification>\n<task-id>x</task-id>\n<tool-use-id>%s</tool-use-id>\n<status>%s</status>\n"
                     "<summary>%s</summary>\n<result>%s</result>\n</task-notification>" % (tid, status, summary, result))

    def flush(self, mtime):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as fh:
            for r in self.recs:
                fh.write(json.dumps(r) + "\n")
        os.utime(self.path, (mtime, mtime))


def _u(i, o, cr=0, cw=0):
    return {"input_tokens": i, "output_tokens": o, "cache_read_input_tokens": cr, "cache_creation_input_tokens": cw,
            "cache_creation": {"ephemeral_1h_input_tokens": cw, "ephemeral_5m_input_tokens": 0}}


class Demo:
    def __init__(self, now=None):
        self.now = now or time.time()
        self.root = tempfile.mkdtemp(prefix="agentdeck-demo-")
        self.home = os.path.join(self.root, "claude")
        # The invented working directories live INSIDE the temp dir: project agents are read from
        # <cwd>/.claude/agents, and a real /home/demo (if the machine has one) must never be read.
        self.fake = os.path.join(self.root, "home", "demo")
        self.config_path = os.path.join(self.root, "config", "agentdeck.json")  # editing writes only inside the temp dir
        try:
            self._build()
        except BaseException:
            self.close()
            raise

    # ---- what the server is given ----
    def config(self):
        if getattr(self, "_cfg", None) is not None:
            return self._cfg  # one dict, shared by the store and the server, so saved layout is seen at once
        cfg = dict(config.DEFAULTS)
        cfg.update(claude_home=self.home, data_dir=os.path.join(self.root, 'agentdeck-data'), concurrency_cap=6, prices=PRICES, context_windows={"demo-large": 200000, "demo-small": 100000},
                   routing_files=[os.path.join(self.root, "CLAUDE.md")],
                   boards=[{"title": "Release checklist", "path": os.path.join(self.root, "release-checklist.md")}],
                   budget={"period": "day", "usd": 1.0},
                   agent_group_patterns=[{"pattern": "review", "group": "review"}, {"pattern": "bridge", "group": "bridge"}])
        self._cfg = config._check(cfg)
        return self._cfg

    def store(self):
        return Store(self.config())

    def sampler(self):
        return _DemoSampler(self.fake)

    def close(self):
        shutil.rmtree(self.root, ignore_errors=True)

    # ---- the synthetic data ----
    def _build(self):
        n, h, root = self.now, self.home, self.root
        ad = os.path.join(h, "agents")
        os.makedirs(ad)
        os.chmod(ad, 0o755)  # editing refuses folders that others can write; do not depend on the umask
        for name, (desc, tools) in AGENTS.items():
            with open(os.path.join(ad, name + ".md"), "w", encoding="utf-8") as fh:
                fh.write("---\nname: %s\ndescription: %s\ntools: %s\nmodel: demo-large\n---\nSynthetic agent.\n" % (name, desc, tools))
        plug = {}
        for pname, agents in PLUGIN_AGENTS.items():
            pdir = os.path.join(h, "plugins", "cache", pname)
            os.makedirs(os.path.join(pdir, "agents"))
            for an, (desc, tools) in agents.items():
                with open(os.path.join(pdir, "agents", an + ".md"), "w", encoding="utf-8") as fh:
                    fh.write("---\nname: %s\ndescription: %s\ntools: %s\n---\n" % (an, desc, tools))
            plug["%s@demo-marketplace" % pname] = [{"scope": "user", "installPath": pdir, "version": "1.0.0"}]
        with open(os.path.join(h, "plugins", "installed_plugins.json"), "w", encoding="utf-8") as fh:
            json.dump({"version": 2, "plugins": plug}, fh)
        with open(os.path.join(root, "CLAUDE.md"), "w", encoding="utf-8") as fh:
            fh.write("# Routing (synthetic)\n\n| Work | Agent |\n|---|---|\n"
                     "| Plan a feature | `planner` |\n| Write or change code | `implementer` |\n"
                     "| Review a finished change | `reviewer` |\n| Run the tests | `test-runner` |\n"
                     "| Tune slow queries | `perf-tuner` |\n| Write release notes | `docs-writer` |\n\n"
                     "- Check a change for unsafe input -> `security-checker`\n- Fix style findings -> `acme-kit:linter`\n")
        with open(os.path.join(root, "release-checklist.md"), "w", encoding="utf-8") as fh:
            fh.write("# Release checklist (synthetic)\n\n- Tests green on the main branch\n- Release notes written\n"
                     "- Migration reviewed\n\n| Step | Owner |\n|---|---|\n| Tag | release-bridge |\n| Announce | docs-writer |\n")
        self._web(n)
        self._api(n)
        self._headless(n)

    def _spawn(self, w, t, tid, agent, desc, prompt, aid):
        w.tool(t, tid, "Agent", {"description": desc, "subagent_type": agent, "prompt": prompt}, usage=_u(900, 220, 12000, 0))
        w.result(t + 1, tid, "launched", agent_id=aid)

    def _sub(self, sdir, aid, agent, desc, tuid, depth, records, age, finished=False):
        w = _Writer(os.path.join(sdir, "agent-%s.jsonl" % aid), os.path.join(self.fake, "acme-web"), "cli")
        records(w)
        w.flush(self.now - age)
        meta = {"agentType": agent, "description": desc, "toolUseId": tuid, "spawnDepth": depth}
        if finished:
            meta["finished"] = True
        with open(os.path.join(sdir, "agent-%s.meta.json" % aid), "w", encoding="utf-8") as fh:
            json.dump(meta, fh)

    def _web(self, n):
        proj = os.path.join(self.home, "projects", "-home-demo-acme-web")
        w = _Writer(os.path.join(proj, "demo-web-1.jsonl"), os.path.join(self.fake, "acme-web"))
        t0 = n - 3300
        w.user(t0, "Add a CSV export button to the reports page, with tests and release notes.")
        w.say(t0 + 5, "I will plan the work and hand the steps to specialists.", usage=_u(1500, 300, 0, 40000), end=False)
        sdir = os.path.join(proj, "demo-web-1", "subagents")
        steps = [("planner", "Plan the CSV export", "Write a short ordered plan for a CSV export button on the reports page.", "a1", 3200),
                 ("implementer", "Implement the export", "Implement step 2 of the plan: the export endpoint and the button.", "a2", 2600),
                 ("reviewer", "Review the export change", "Review the export change for bugs and missing tests.", "a3", 1500),
                 ("test-runner", "Run the unit tests", "Run the unit tests and report any failing assertion.", "a4", 1200),
                 ("security-checker", "Check the export for unsafe input", "Check the new endpoint for unsafe input and quoting.", "a5", 3000),
                 ("docs-writer", "Write release notes", "Write release notes for the CSV export.", "a6", 400)]
        for i, (ag, desc, prompt, aid, ago) in enumerate(steps):
            self._spawn(w, n - ago, "tu-" + aid, ag, desc, prompt, aid)
        w.note(n - 3100, "tu-a1", "Agent \"Plan the CSV export\" completed", "Plan ready: 4 steps, acceptance checks listed.")
        w.note(n - 1450, "tu-a3", "Agent \"Review the export change\" completed", "Found 2 issues: missing escape for commas, no test for empty report.")
        w.tool(n - 40, "tu-ask", "AskUserQuestion", {"questions": [{"question": "Export all rows or only the filtered rows?"}]},
               usage=_u(700, 90, 30000, 0))
        w.flush(n - 40)
        # planner: done
        self._sub(sdir, "a1", "planner", steps[0][2], "tu-a1", 1, lambda s: (
            s.user(n - 3195, steps[0][3]),
            s.tool(n - 3150, "p1", "Read", {"file_path": "/home/demo/acme-web/src/reports.py"}, usage=_u(800, 120, 0, 9000)),
            s.result(n - 3149, "p1", "ok"),
            s.say(n - 3110, "Plan ready: 4 steps.", usage=_u(300, 600, 9000, 0))), age=3100, finished=True)
        # implementer: running, a tool open for a while, some failures
        def impl(s):
            s.user(n - 2595, steps[1][3])
            for i in range(5):
                s.tool(n - 2500 + i * 300, "i%d" % i, "Edit", {"file_path": "/home/demo/acme-web/src/export.py"}, usage=_u(400, 700, 20000, 0))
                s.result(n - 2490 + i * 300, "i%d" % i, "applied")
            self._spawn(s, n - 2000, "ia", "acme-kit:linter", "Fix style findings", "Run the linter on src/export.py and fix trivial findings.", "a7")
            s.tool(n - 900, "ib1", "Bash", {"command": "python -m pytest tests/test_export.py"}, usage=_u(300, 90, 30000, 0))
            s.result(n - 880, "ib1", "FAILED test_export_escapes_commas: assertion failed", error=True)
            s.tool(n - 120, "ib2", "Bash", {"command": "python -m pytest tests/test_export.py -x"}, usage=_u(300, 90, 31000, 0))
        self._sub(sdir, "a2", "implementer", steps[1][2], "tu-a2", 1, impl, age=119)
        self._sub(sdir, "a7", "acme-kit:linter", "Fix style findings", "ia", 2, lambda s: (
            s.user(n - 1995, "Run the linter on src/export.py and fix trivial findings."),
            s.tool(n - 1990, "l1", "Bash", {"command": "ruff check src/export.py"}, model="demo-small", usage=_u(300, 60, 0, 5000)),
            s.result(n - 1989, "l1", "2 findings fixed"),
            s.say(n - 1980, "Style findings fixed.", model="demo-small", usage=_u(150, 120, 5000, 0))), age=1980, finished=True)
        # reviewer: done, with an error
        self._sub(sdir, "a3", "reviewer", steps[2][2], "tu-a3", 1, lambda s: (
            s.user(n - 1495, steps[2][3]),
            s.tool(n - 1480, "r1", "Grep", {"pattern": "csv"}, model="demo-small", usage=_u(500, 80, 0, 12000)),
            s.result(n - 1479, "r1", "no such directory", error=True),
            s.say(n - 1455, "Found 2 issues.", model="demo-small", usage=_u(200, 400, 12000, 0))), age=1450, finished=True)
        # test-runner: many failures, still running
        def tr(s):
            s.user(n - 1195, steps[3][3])
            for i in range(7):
                s.tool(n - 1100 + i * 100, "t%d" % i, "Bash", {"command": "make test-%d" % i}, usage=_u(200, 60, 20000, 0))
                s.result(n - 1090 + i * 100, "t%d" % i, "exit 2: assertion failed in test_case_%d" % i, error=True)
        self._sub(sdir, "a4", "test-runner", steps[3][2], "tu-a4", 1, tr, age=420)
        # security-checker: stale
        self._sub(sdir, "a5", "security-checker", steps[4][2], "tu-a5", 1, lambda s: (
            s.user(n - 2995, steps[4][3]),
            s.tool(n - 2900, "s1", "Read", {"file_path": "/home/demo/acme-web/src/export.py"}, model="demo-small", usage=_u(600, 100, 0, 8000)),
            s.result(n - 2899, "s1", "ok"),
            s.say(n - 2890, "Reading the dependency list next.", model="demo-small", usage=_u(200, 90, 8000, 0), end=False)), age=2890)
        # docs-writer: running, waiting for a permission-like open tool; also asks the linter via SendMessage
        def dw(s):
            s.user(n - 395, steps[5][3])
            s.tool(n - 380, "d1", "SendMessage", {"to": "acme-kit:linter", "message": "Please lint docs/release-notes.md", "summary": "lint notes"},
                   usage=_u(300, 120, 15000, 0))
            s.result(n - 379, "d1", "queued")
            s.tool(n - 75, "d2", "Bash", {"command": "git commit -am 'release notes' --no-verify"}, model="demo-preview", usage=_u(200, 80, 16000, 0))
        self._sub(sdir, "a6", "docs-writer", steps[5][2], "tu-a6", 1, dw, age=75)

    def _api(self, n):
        proj = os.path.join(self.home, "projects", "-home-demo-acme-api")
        w = _Writer(os.path.join(proj, "demo-api-1.jsonl"), os.path.join(self.fake, "acme-api"))
        t0 = n - 9000
        w.user(t0, "Add an index for the orders table and check the migration.")
        self._spawn(w, t0 + 60, "tu-b1", "db-migrator", "Write the orders index", "Write a migration adding an index on orders(customer_id).", "b1")
        self._spawn(w, t0 + 120, "tu-b2", "code-reviewer", "Review the migration", "Review the new migration for locking risks.", "b2")
        w.note(t0 + 900, "tu-b1", "Agent \"Write the orders index\" completed", "Migration written and checked on a copy of the schema.")
        w.note(t0 + 1500, "tu-b2", "Agent \"Review the migration\" completed", "No locking risk with the concurrent index option.")
        w.say(t0 + 1600, "Both steps are done.", model="demo-small", usage=_u(400, 300, 18000, 0))
        w.flush(n - 7000)
        sdir = os.path.join(proj, "demo-api-1", "subagents")
        for aid, ag, desc, tid, a in (("b1", "db-migrator", "Write the orders index", "tu-b1", 8100), ("b2", "code-reviewer", "Review the migration", "tu-b2", 7600)):
            def rec(s, aid=aid, a=a):
                s.user(n - a - 50, desc)
                s.tool(n - a, "x" + aid, "Read", {"file_path": "/home/demo/acme-api/migrations/0042.sql"}, model="demo-small", usage=_u(500, 100, 0, 9000))
                s.result(n - a + 1, "x" + aid, "ok")
                s.say(n - a + 60, "Done.", model="demo-small", usage=_u(200, 300, 9000, 0))
            self._sub(sdir, aid, ag, desc, tid, 1, rec, age=a - 60, finished=True)

    def _headless(self, n):
        w = _Writer(os.path.join(self.home, "projects", "-home-demo-batch", "demo-batch-1.jsonl"), os.path.join(self.fake, "batch"), entry="sdk-cli")
        w.user(n - 600, "Summarise yesterday's failing builds into a short list.")
        w.say(n - 560, "Three builds failed; each is listed below.", model="demo-small", usage=_u(900, 500, 0, 4000))
        w.flush(n - 560)


class _DemoSampler:
    """Two invented claude processes, so the CPU/RAM panel is populated without reading /proc."""

    def __init__(self, base):
        self.base = base

    def supported(self):
        return True

    def sample(self):
        return [{"pid": 41001, "cwd": os.path.join(self.base, "acme-web"), "rssBytes": 412 * 1048576, "cpuPercent": 6.4},
                {"pid": 41002, "cwd": os.path.join(self.base, "acme-api"), "rssBytes": 268 * 1048576, "cpuPercent": 0.3}]
