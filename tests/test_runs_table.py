"""Overview > Recent runs, as seen on real data: (1) every table's cells line up with its headers, (2) Claude Code's
slash-command markup reads as plain text, (3) a main session that was just written is not 'done'."""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from urllib.parse import parse_qs

from agentdeck import overview as O
from agentdeck import server
from agentdeck import transcripts as T
from agentdeck.config import DEFAULTS
from agentdeck.procs import ProcSampler
from agentdeck.store import Store
from tests import fixtures as F

HERE = os.path.dirname(os.path.abspath(__file__))
NODE = shutil.which("node")


# ---- 1. header / cell parity, for every table the page draws ---------------------------------------------------
@unittest.skipUnless(NODE, "node is needed to run the page's scripts")
class TableParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        h = F.make_a2_home(cls.tmp.name)
        proj = os.path.join(h["home"], "projects", "-work-a2")
        F._w(os.path.join(proj, "usage1.jsonl"), [
            F.user("cost me", ts=F.iso(300), cwd="/work/a2"),
            F.assistant([{"type": "text", "text": "ok"}], "u1", F.iso(290), stop="end_turn",
                        usage={"input_tokens": 1000, "output_tokens": 200, "cache_read_input_tokens": 5000}, model="model-x")])
        F.set_age([os.path.join(proj, "usage1.jsonl")], F.NOW, 20)
        board = os.path.join(cls.tmp.name, "board.md")
        with open(board, "w") as fh:
            fh.write("# Plan\n\n| Item | Owner |\n|---|---|\n| one | me |\n| two | you |\n")
        cfg = dict(DEFAULTS)
        cfg.update(claude_home=h["home"], port=0, extra_agent_dirs=[h["extra"]], routing_files=[h["routing"]],
                   boards=[{"title": "Plan", "path": board}], data_dir=os.path.join(cls.tmp.name, "data"))
        srv = server.make_server(cfg, store=Store(cfg, clock=lambda: F.NOW),
                                 sampler=ProcSampler(proc_root=os.path.join(cls.tmp.name, "noproc")))
        cls.addClassCleanup(srv.server_close)
        app = srv.app
        q = parse_qs("window=7d&headless=1")
        fx = {}
        for route in ("overview", "feed", "usage", "sessions", "messages", "insights", "graph", "routing", "agents", "boards",
                      "boards/0", "status", "edit/capabilities"):
            code, body = app.api(route, q)
            assert code == 200, (route, code)
            fx[route] = body
        fx["edit/targets"] = app.edit_api("targets", {})[1]
        # the trash and backups are empty on a fresh data dir: rows written by hand, in the documented shape
        fx["edit/targets"]["trash"] = [{"id": "20300101T000000Z-aaaaaaaa", "name": "old.md", "scope": "user",
                                        "deleted": F.NOW, "size": 120, "taken": False}]
        fx["edit/targets"]["backups"] = [{"time": "20300101T000000Z", "file": "alpha.md", "size": 90}]
        cls.path = os.path.join(cls.tmp.name, "fixtures.json")
        with open(cls.path, "w") as fh:
            json.dump(fx, fh)
        out = subprocess.run([NODE, os.path.join(HERE, "table_parity.js"), server.STATIC_DIR, cls.path],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=120)
        assert out.returncode == 0, out.stderr
        cls.views = json.loads(out.stdout)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def all_tables(self):
        for view, tables in self.views.items():
            for t in tables:
                yield view, t

    def test_every_row_has_as_many_cells_as_its_table_has_headers(self):
        seen = 0
        for view, t in self.all_tables():
            if t["headers"] is None:            # a table written in a board's own markdown has no header row
                continue
            seen += 1
            for i, n in enumerate(t["rows"]):
                self.assertEqual(n, len(t["headers"]), "%s table %s, row %d: %d cells under %d headers"
                                 % (view, t["headers"], i, n, len(t["headers"])))
        self.assertGreaterEqual(seen, 8)

    def test_the_tables_that_matter_were_really_built_with_rows(self):
        def find(view, first, last=None):
            for t in self.views[view]:
                h = t["headers"] or []
                if h[:1] == [first] and (last is None or h[-1:] == [last]):
                    return t
            self.fail("no %s table in %s: %s" % (first, view, self.views[view]))
        runs = find("overview", "Status", "Last write")
        self.assertEqual(runs["headers"], ["Status", "Agent", "Description", "Duration", "Tools", "Failed", "Tokens",
                                           "Est. cost", "Last write"])
        self.assertGreaterEqual(len(runs["rows"]), 3)
        self.assertGreaterEqual(len(find("sessions", "Status", "Tokens")["rows"]), 2)
        self.assertGreaterEqual(len(find("usage", "Model", "Est. cost")["rows"]), 1)
        self.assertGreaterEqual(len(find("insights", "Agent", "Top tools")["rows"]), 1)
        self.assertGreaterEqual(len(find("routing", "Work")["rows"]), 3)
        self.assertEqual(find("routing", "Work")["headers"][-1], "")        # the edit column the hook adds
        self.assertGreaterEqual(len(find("edit", "Agent", "")["rows"]), 3)
        self.assertEqual(len(find("trash", "Name", "")["rows"]), 1)
        self.assertEqual(len(find("trash", "Time (UTC)")["rows"]), 1)


# ---- 2. slash-command markup -------------------------------------------------------------------------------------
class CommandMarkupTests(unittest.TestCase):
    def test_a_slash_command_reads_as_the_command_and_its_args(self):
        raw = ("<command-message>loop</command-message>\n<command-name>/loop</command-name>\n"
               "<command-args>5m run the tests</command-args>")
        self.assertEqual(T._short(raw), "/loop 5m run the tests")

    def test_a_command_without_args(self):
        self.assertEqual(T._short("<command-message>clear</command-message> <command-name>/clear</command-name>"), "/clear")

    def test_the_message_is_kept_when_there_is_no_command_name(self):
        self.assertEqual(T._short("<command-message>loop</command-message>"), "loop")

    def test_local_command_output_and_the_caveat_become_plain_text(self):
        self.assertEqual(T._short("<local-command-stdout>Set model to model-x</local-command-stdout>"), "Set model to model-x")
        self.assertEqual(T._short("<local-command-stderr>nope</local-command-stderr>"), "nope")
        self.assertEqual(T._short("<local-command-caveat>Caveat: ignore this</local-command-caveat>"), "Caveat: ignore this")

    def test_text_that_only_looks_like_markup_is_left_alone(self):
        for s in ("if a < b and c > d", "use <b>bold</b> here", "<div class='x'>y</div>", "a<b"):
            self.assertEqual(T._short(s), s)

    def test_the_result_is_text_never_html(self):
        out = T._short("<command-name>/x</command-name> <command-args><script>alert(1)</script></command-args>")
        self.assertEqual(out, "/x <script>alert(1)</script>")          # still just characters; the page uses textContent

    def test_a_tag_cut_in_half_by_the_limit_does_not_show(self):
        out = T._short("x" * 30 + "<command-name>/loop</command-name>", 41)
        self.assertNotIn("<", out)

    def test_secrets_inside_the_markup_are_still_redacted(self):
        out = T._short("<command-name>/deploy</command-name> <command-args>password=hunter2hunter2hunter2</command-args>")
        self.assertEqual(out, "/deploy password=[redacted]")
        self.assertNotIn("hunter2", out)

    def test_a_secret_the_tags_were_hiding_is_redacted_after_they_come_off(self):
        out = T._short("<command-args>password</command-args>=hunter2hunter2hunter2")
        self.assertNotIn("hunter2", out)

    def test_the_overview_description_shows_the_command_not_the_markup(self):
        with tempfile.TemporaryDirectory() as d:
            proj = os.path.join(d, "claude", "projects", "-work-loop")
            path = os.path.join(proj, "loop1.jsonl")
            F._w(path, [F.user("<command-message>loop</command-message>\n<command-name>/loop</command-name>\n"
                               "<command-args>5m check</command-args>", ts=F.iso(100), cwd="/work/loop")])
            F.set_age([path], F.NOW, 5)
            store = Store(dict(DEFAULTS, claude_home=os.path.join(d, "claude")), clock=lambda: F.NOW)
            runs, _ = O.collect(store, F.NOW, 0)
            self.assertEqual([r["description"] for r in runs], ["/loop 5m check"])


# ---- 3. main sessions are never 'done' while they are still being written -----------------------------------
def _fire(ts):
    return {"type": "system", "subtype": "scheduled_task_fire", "timestamp": ts}


def _hook(ts):
    return {"type": "system", "subtype": "stop_hook_summary", "timestamp": ts}


class MainSessionStatusTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.proj = os.path.join(self.tmp.name, "claude", "projects", "-work-st")

    def tearDown(self):
        self.tmp.cleanup()

    def store(self, **kw):
        return Store(dict(DEFAULTS, claude_home=os.path.join(self.tmp.name, "claude"), **kw), clock=lambda: F.NOW)

    def main_session(self, sid, age, extra=()):
        path = os.path.join(self.proj, sid + ".jsonl")
        F._w(path, [
            F.user("go", ts=F.iso(500), cwd="/work/st"),
            F.assistant([F.tool_use("t1", "Bash", {"command": "make"})], "m1", F.iso(480)),
            F.tool_result("t1", "boom", is_error=True, ts=F.iso(470)),
            F.assistant([{"type": "text", "text": "finished"}], "m2", F.iso(460), stop="end_turn"),
            # what the real transcript holds after the turn ends: bookkeeping that keeps the file fresh
            _hook(F.iso(459)), _fire(F.iso(10)), {"type": "last-prompt"}, {"type": "queue-operation"}] + list(extra))
        F.set_age([path], F.NOW, age)
        return path

    def states(self, store):
        runs, _ = O.collect(store, F.NOW, 0)
        return {r["id"]: r["state"] for r in runs}

    def test_the_real_record_types_after_a_finished_turn_are_why_it_looked_done(self):
        path = self.main_session("m", 5)
        s = T.summarize_file(path)
        self.assertEqual(s["last_event"], "assistant_end")        # the last turn did end ...
        self.assertAlmostEqual(F.NOW - s["mtime"], 5, delta=1)     # ... yet the file was written 5 s ago

    def test_a_main_session_written_seconds_ago_is_idle_not_done(self):
        self.main_session("m", 5)
        self.assertEqual(self.states(self.store()), {"m": "idle"})

    def test_it_becomes_done_once_quiet_for_stale_minutes(self):
        self.main_session("m", 5)
        self.main_session("q", 10 * 60 + 5)
        self.assertEqual(self.states(self.store()), {"m": "idle", "q": "done"})

    def test_the_threshold_follows_the_config(self):
        self.main_session("m", 5 * 60)
        self.assertEqual(self.states(self.store(stale_minutes=10))["m"], "idle")
        self.assertEqual(self.states(self.store(stale_minutes=4))["m"], "done")

    def test_a_subagent_is_done_as_soon_as_its_turn_ends(self):
        self.main_session("m", 5)
        sub = os.path.join(self.proj, "m", "subagents")
        F._sub(sub, "a1", "worker", [F.user("task", ts=F.iso(100)),
                                     F.assistant([{"type": "text", "text": "done"}], "s1", F.iso(90), stop="end_turn")], 5)
        st = self.states(self.store())
        self.assertEqual(st["m/a1"], "done")
        self.assertEqual(st["m"], "idle")

    def test_a_main_session_with_a_running_child_still_runs(self):
        self.main_session("m", 5)
        sub = os.path.join(self.proj, "m", "subagents")
        F._sub(sub, "a1", "worker", [F.user("task", ts=F.iso(100)),
                                     F.assistant([F.tool_use("t9", "Bash", {"command": "sleep 9"})], "s1", F.iso(90))], 5)
        self.assertEqual(self.states(self.store())["m"], "running")

    def test_an_idle_main_session_raises_no_attention_and_does_not_count_as_running(self):
        self.main_session("m", 5)
        d = O.overview(self.store(many_errors=1), "24h", None, True)
        self.assertEqual(d["attention"], [])                       # it has a failed call, but it is between turns
        row = [r for r in d["recentRuns"] if r["id"] == "m"][0]
        self.assertEqual(row["state"], "idle")
        self.assertEqual(d["kpi"]["runningNow"], 0)


if __name__ == "__main__":
    unittest.main()
