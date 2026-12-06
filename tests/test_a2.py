import json
import os
import tempfile
import unittest

from agentdeck import overview as O, routing as R, transcripts as T
from agentdeck.config import DEFAULTS
from agentdeck.store import Store
from tests import fixtures as F


def cfg_for(h, **kw):
    c = dict(DEFAULTS)
    c.update(claude_home=h["home"], port=0, extra_agent_dirs=[h["extra"]], routing_files=[h["routing"]])
    c.update(kw)
    return c


class A2Case(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.h = F.make_a2_home(cls.tmp.name)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def store(self, **kw):
        return Store(cfg_for(self.h, **kw), clock=lambda: F.NOW)


class AgentSourceTests(A2Case):
    def test_sources(self):
        cat = {a["name"]: a for a in self.store().catalogue()}
        self.assertEqual(sorted(cat), ["alpha", "beta", "extra1", "gamma", "kit:lint"])
        self.assertEqual(cat["kit:lint"]["source"], "plugin")   # from the installed-plugins index, shown plugin:agent
        self.assertEqual(cat["extra1"]["source"], "extra")
        self.assertEqual(cat["alpha"]["source"], "user")

    def test_builtins_only_when_asked_and_have_no_file(self):
        names = [a["name"] for a in self.store().catalogue()]
        self.assertNotIn("Explore", names)
        b = {a["name"]: a for a in self.store().catalogue(builtins=True)}
        self.assertEqual(b["Explore"]["source"], "builtin")
        self.assertIsNone(b["Explore"]["path"])

    def test_plugin_glob_fallback_without_an_index(self):
        d = tempfile.TemporaryDirectory()
        try:
            F._agent_md(os.path.join(d.name, "plugins", "pl", "agents", "zed.md"), "zed", "Does zed things")
            names = [a["name"] for a in Store(dict(DEFAULTS, claude_home=d.name)).catalogue()]
            self.assertEqual(names, ["zed"])  # unprefixed: no index to take the plugin name from
        finally:
            d.cleanup()

    def test_index_entry_with_relative_path_is_ignored(self):
        d = tempfile.TemporaryDirectory()
        try:
            F._agent_md(os.path.join(d.name, "rel", "agents", "x.md"), "x", "Would be found if the path were trusted")
            os.makedirs(os.path.join(d.name, "plugins"))
            rel = os.path.relpath(os.path.join(d.name, "rel"))  # relative to the current directory, and it exists
            self.assertFalse(os.path.isabs(rel))
            with open(os.path.join(d.name, "plugins", "installed_plugins.json"), "w") as fh:
                json.dump({"plugins": {"p@m": [{"installPath": rel}]}}, fh)
            self.assertEqual(Store(dict(DEFAULTS, claude_home=d.name)).catalogue(), [])
        finally:
            d.cleanup()

    def test_description_is_redacted(self):
        d = tempfile.TemporaryDirectory()
        try:
            F._agent_md(os.path.join(d.name, "agents", "s.md"), "s", "uses pass" + "word=hunter2xyz here")
            a = Store(dict(DEFAULTS, claude_home=d.name)).catalogue()[0]
            self.assertNotIn("hunter2xyz", a["description"])
        finally:
            d.cleanup()


class MessageTests(A2Case):
    def test_kinds_order_and_endpoints(self):
        d = O.messages(self.store(), "24h")
        self.assertEqual([m["kind"] for m in d["messages"]], ["result", "dispatch", "message", "dispatch", "dispatch"])
        self.assertEqual([(m["from"], m["to"]) for m in d["messages"]],
                         [("alpha", "session"), ("alpha", "beta"), ("session", "beta"), ("session", "alpha"), ("session", "alpha")])
        self.assertEqual(d["agents"], ["alpha", "beta", "session"])
        self.assertEqual(d["messages"][0]["status"], "completed")

    def test_filters(self):
        self.assertEqual(len(O.messages(self.store(), "24h", kind="dispatch")["messages"]), 3)
        self.assertEqual(len(O.messages(self.store(), "24h", agent="beta")["messages"]), 2)
        self.assertEqual(len(O.messages(self.store(), "24h", kind="message", agent="beta")["messages"]), 1)
        self.assertEqual(O.messages(self.store(), "24h", agent="nobody")["messages"], [])

    def test_window_excludes_old_messages(self):
        # everything is within 1000 s, so the 1 h window sees all of it; shifting the clock hides it
        late = Store(cfg_for(self.h), clock=lambda: F.NOW + 3 * 86400)
        self.assertEqual(O.messages(late, "24h")["messages"], [])

    def test_secrets_in_prompts_are_masked(self):
        blob = json.dumps(O.messages(self.store(), "24h"))
        self.assertNotIn("abcdefghij1234567890", blob)
        self.assertIn("[redacted]", blob)  # control: the prompt that held it is present

    def test_a_result_notice_is_not_a_person_talking(self):
        s = T.summarize_file(os.path.join(self.h["home"], "projects", "-work-a2", "m1.jsonl"))
        self.assertEqual(s["last_event"], "assistant_tool")
        self.assertEqual(s["first_prompt"], "kick off")

    def test_parse_notification(self):
        n = T.parse_notification("<task-notification>\n<tool-use-id>t9</tool-use-id>\n<status>failed</status>\n</task-notification>")
        self.assertEqual((n["tool-use-id"], n["status"], n["summary"]), ("t9", "failed", None))
        self.assertIsNone(T.parse_notification("hello <task-notification>"))
        self.assertIsNone(T.parse_notification(None))


class GraphTests(A2Case):
    def test_nodes_groups_and_edges(self):
        g = O.graph(self.store(), "24h")
        nodes = {n["id"]: n for n in g["nodes"]}
        self.assertEqual(sorted(nodes), ["alpha", "beta", "ghost", "kit:lint", "session"])
        self.assertEqual({k: v["group"] for k, v in nodes.items()},
                         {"session": "main", "alpha": "sub-orchestrator", "beta": "specialist",
                          "kit:lint": "plugin", "ghost": "specialist"})
        self.assertFalse(nodes["ghost"]["known"])
        self.assertEqual((nodes["alpha"]["runs"], nodes["alpha"]["errors"], nodes["alpha"]["toolCalls"]), (2, 1, 4))
        edges = {(e["kind"], e["from"], e["to"]): e["count"] for e in g["edges"]}
        self.assertEqual(sorted(edges), sorted([
            ("observed", "session", "alpha"), ("observed", "alpha", "beta"), ("declared", "alpha", "beta"),
            ("declared", "session", "alpha"), ("declared", "session", "kit:lint"),
            ("declared", "session", "ghost"), ("declared", "session", "beta")]))
        self.assertEqual(edges[("observed", "session", "alpha")], 2)
        self.assertEqual(edges[("observed", "alpha", "beta")], 1)  # beta was spawned from inside alpha

    def test_group_precedence(self):
        cfg = dict(DEFAULTS, agent_groups={"zeta": "bridge"}, agent_group_patterns=[{"pattern": "zet", "group": "review"}])
        self.assertEqual(O.agent_group("zeta", None, cfg), "bridge")      # exact map beats a pattern
        self.assertEqual(O.agent_group("zeta2", None, cfg), "review")     # pattern beats structure
        plain = dict(DEFAULTS)
        self.assertEqual(O.agent_group("x", {"source": "user", "tools": ["Task"]}, plain), "sub-orchestrator")
        self.assertEqual(O.agent_group("x", {"source": "user", "tools": []}, plain), "specialist")
        self.assertEqual(O.agent_group("x", {"source": "plugin", "tools": []}, plain), "plugin")
        self.assertEqual(O.agent_group("p:x", None, plain), "plugin")
        self.assertEqual(O.agent_group("x", {"source": "builtin", "tools": []}, plain), "builtin")
        self.assertEqual(O.agent_group("session", None, plain), "main")

    def test_declared_links_are_whole_word_and_skip_short_names(self):
        cat = [{"name": "alpha", "description": "works with beta and bet and the deltaforce team"},
               {"name": "beta", "description": ""}, {"name": "delta", "description": ""}, {"name": "bet", "description": ""}]
        # "deltaforce" only contains delta; "bet" is shorter than the minimum name length
        self.assertEqual(O.declared_links(cat), [("alpha", "beta")])

    def test_toggle_data_has_both_kinds(self):
        kinds = set(e["kind"] for e in O.graph(self.store(), "24h")["edges"])
        self.assertEqual(kinds, {"observed", "declared"})


class InsightTests(A2Case):
    def test_per_agent_numbers(self):
        d = O.insights(self.store(), "24h")
        rows = {r["agent"]: r for r in d["agents"]}
        a = rows["alpha"]
        self.assertEqual((a["runs"], a["medianDuration"], a["maxDuration"]), (2, 400.0, 500.0))
        self.assertEqual((a["toolCalls"], a["errors"], a["errorRate"]), (4, 1, 25.0))
        self.assertEqual(a["topTools"], [{"tool": "Bash", "count": 2}, {"tool": "Agent", "count": 1}, {"tool": "Read", "count": 1}])
        self.assertEqual((rows["beta"]["runs"], rows["beta"]["toolCalls"], rows["beta"]["errorRate"]), (1, 1, 0.0))
        self.assertEqual((rows["session"]["toolCalls"], rows["session"]["errors"], rows["session"]["errorRate"]), (3, 0, 0.0))

    def test_unused_agents(self):
        self.assertEqual(O.insights(self.store(), "24h")["unused"], ["extra1", "gamma", "kit:lint"])

    def test_checks_24h(self):
        checks = [(c["kind"], c["agent"]) for c in O.insights(self.store(), "24h")["checks"]]
        self.assertEqual(sorted(checks), sorted([("missing_agent", "ghost"), ("routed_idle", "kit:lint"), ("overlap", "beta")]))

    def test_routed_idle_only_for_long_windows(self):
        kinds = [c["kind"] for c in O.insights(self.store(), "1h")["checks"]]
        self.assertNotIn("routed_idle", kinds)
        self.assertIn("missing_agent", kinds)

    def test_no_route_check(self):
        # drop alpha's route: alpha ran but nothing routes to it
        d = tempfile.TemporaryDirectory()
        try:
            p = os.path.join(d.name, "CLAUDE.md")
            with open(p, "w") as fh:
                fh.write("| Work | Agent |\n|---|---|\n| Review | `beta` |\n")
            ins = O.insights(self.store(routing_files=[p]), "24h")
            self.assertIn(("no_route", "alpha"), [(c["kind"], c["agent"]) for c in ins["checks"]])
            self.assertNotIn(("no_route", "beta"), [(c["kind"], c["agent"]) for c in ins["checks"]])
        finally:
            d.cleanup()

    def test_route_checks_skipped_without_a_routing_file(self):
        ins = O.insights(self.store(routing_files=[]), "24h")
        self.assertFalse(ins["routingConfigured"])
        self.assertEqual([c["kind"] for c in ins["checks"]], ["overlap"])

    def test_overlap_threshold(self):
        cat = [{"name": "a", "source": "user", "description": "alpha bravo charlie delta echo foxtrot golf"},
               {"name": "b", "source": "user", "description": "alpha bravo charlie delta echo foxtrot hotel"},   # 6/8 = 0.75
               {"name": "c", "source": "user", "description": "alpha bravo charlie delta india juliet kilo"}]    # 4/10 = 0.4
        self.assertEqual([(x, y) for x, y, _ in O._overlaps(cat)], [("a", "b")])

    def test_short_descriptions_never_overlap(self):
        cat = [{"name": "a", "source": "user", "description": "short one"}, {"name": "b", "source": "user", "description": "short one"}]
        self.assertEqual(O._overlaps(cat), [])

    def test_median(self):
        self.assertEqual(O._median([5]), 5)
        self.assertEqual(O._median([1, 9, 3]), 3)
        self.assertEqual(O._median([1, 2, 3, 10]), 2.5)
        self.assertEqual(O._median([]), 0.0)


class RoutingTests(A2Case):
    def test_view(self):
        v = O.routing_view(self.store())
        self.assertTrue(v["configured"])
        rows = [(r["work"], [a["name"] for a in r["agents"]], r["ok"]) for r in v["routes"]]
        self.assertEqual(rows, [("Plan work", ["alpha"], True), ("Fix style", ["kit:lint"], True),
                                ("Tune queries", ["ghost"], False), ("Check security", ["beta"], True)])
        self.assertEqual(v["files"], [{"file": "CLAUDE.md", "ok": True, "routes": 4}])

    def test_unreadable_file(self):
        routes, files = R.load({"routing_files": ["/no/such/file.md"]})
        self.assertEqual((routes, files), ([], [{"file": "file.md", "ok": False}]))

    def test_parse_shapes(self):
        text = ("| Work | Agent |\n|---|---|\n| Plan | `a` |\n| Two | `b`, `c` |\n| No agent | nothing |\n"
                "- Do x -> `d`\n- Do y: `e` and `f`\n- no tick here\n1. Do z → `g`\nplain `h` line\n| lonely |\n")
        got = [(r["work"], r["agents"]) for r in R.parse(text, "f")]
        self.assertEqual(got, [("Plan", ["a"]), ("Two", ["b", "c"]), ("Do x", ["d"]), ("Do y", ["e", "f"]), ("Do z", ["g"])])

    def test_duplicates_collapse_and_caps(self):
        self.assertEqual(R.parse("- w -> `a` `a` `a`", "f")[0]["agents"], ["a"])
        many = "".join("- w%d -> `a`\n" % i for i in range(R.MAX_ROUTES + 50))
        self.assertEqual(len(R.parse(many, "f")), R.MAX_ROUTES)
        self.assertEqual(len(R.parse("- w -> `a`" + " x" * 5000, "f")), 1)  # an overlong line does not break it

    def test_only_extracted_text_is_redacted_not_the_whole_file(self):
        from unittest import mock
        d = tempfile.TemporaryDirectory()
        try:
            p = os.path.join(d.name, "CLAUDE.md")
            with open(p, "w") as fh:
                fh.write("filler line with no route at all\n" * 12000)        # about 400 KB
                fh.write("- real work -> `a`\n")
            seen = []
            with mock.patch.object(R, "redact", side_effect=lambda x: (seen.append(len(x)), x)[1]):
                routes, _ = R.load({"routing_files": [p]})
            self.assertEqual([r["work"] for r in routes], ["real work"])
            self.assertTrue(seen)                       # control: redaction did run
            self.assertLess(max(seen), 2100)            # on a route's text, never on the 400 KB file
        finally:
            d.cleanup()

    def test_routing_text_is_redacted(self):
        d = tempfile.TemporaryDirectory()
        try:
            p = os.path.join(d.name, "CLAUDE.md")
            with open(p, "w") as fh:
                fh.write("- deploy with pass" + "word=hunter2xyz -> `a`\n")
            routes, _ = R.load({"routing_files": [p]})
            self.assertNotIn("hunter2xyz", json.dumps(routes))
            self.assertEqual(routes[0]["agents"], ["a"])  # control: the route itself survives
        finally:
            d.cleanup()


class ToolNameCapTests(unittest.TestCase):
    LONG = "T" * 500

    def make(self, with_input):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        proj = os.path.join(d.name, "claude", "projects", "-w")
        inp = {"command": "ls"} if with_input else {}
        F._w(os.path.join(proj, "s1.jsonl"), [
            F.user("hi", ts=F.iso(100), cwd="/w"),
            F.assistant([F.tool_use("t1", self.LONG, inp)], "m1", F.iso(90)),
            F.tool_result("t1", "ok", ts=F.iso(80))])
        F.set_age([os.path.join(proj, "s1.jsonl")], F.NOW, 70)
        return Store(dict(DEFAULTS, claude_home=os.path.join(d.name, "claude")), clock=lambda: F.NOW), os.path.join(proj, "s1.jsonl")

    def test_tally_and_feed_cap_the_name(self):
        for with_input in (True, False):
            _, path = self.make(with_input)
            s = T.summarize_file(path)
            self.assertEqual(list(s["tools"]), ["T" * T.MAX_TOOL_NAME])
            self.assertEqual(s["tools"]["T" * T.MAX_TOOL_NAME], 1)
            self.assertLessEqual(len(s["feed"][0]["summary"]), T.MAX_TOOL_NAME + 2 + 120)
            self.assertTrue(s["feed"][0]["summary"].startswith("T" * (T.MAX_TOOL_NAME - 1)))
            self.assertLess(len(s["feed"][0]["tool"]), T.MAX_TOOL_NAME + 1)

    def test_insights_cap_even_a_name_that_got_past_the_parser(self):
        store, path = self.make(True)
        T.summarize_file(path)["tools"]["Z" * 500] = 5      # as if an older or odd summary held a long key
        top = O.insights(store, "24h")["agents"][0]["topTools"]
        self.assertTrue(all(len(t["tool"]) <= T.MAX_TOOL_NAME for t in top), top)
        self.assertEqual(top[0], {"tool": "Z" * T.MAX_TOOL_NAME, "count": 5})


class ApiTests(A2Case):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        import threading
        from agentdeck import server
        from agentdeck.procs import ProcSampler
        cls.srv = server.make_server(cfg_for(cls.h, port=0), store=Store(cfg_for(cls.h), clock=lambda: F.NOW),
                                     sampler=ProcSampler(proc_root=os.path.join(cls.tmp.name, "noproc")))
        cls.port = cls.srv.app.port
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        super().tearDownClass()

    def get(self, path):
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", path, headers={"Host": "127.0.0.1:%d" % self.port})
        r = c.getresponse()
        body = r.read()
        c.close()
        return r, body

    def getj(self, path):
        r, b = self.get(path)
        return r.status, json.loads(b) if b else None

    def test_endpoints(self):
        self.assertEqual(len(self.getj("/api/messages?kind=dispatch")[1]["messages"]), 3)
        self.assertEqual(len(self.getj("/api/messages?agent=beta&limit=5")[1]["messages"]), 2)
        self.assertEqual(self.getj("/api/messages?agent=kit:lint")[0], 200)
        self.assertEqual(len(self.getj("/api/graph?window=7d")[1]["nodes"]), 5)
        self.assertEqual(self.getj("/api/insights?window=1h")[0], 200)
        self.assertEqual(len(self.getj("/api/routing")[1]["routes"]), 4)

    def test_kind_and_agent_are_validated(self):
        for q in ("kind=bogus", "kind=Dispatch", "agent=../x", "agent=" + "a" * 81, "agent=.hidden", "agent=a%00b",
                  "kind=result&kind=message", "agent=a&agent=b"):
            self.assertEqual(self.get("/api/messages?" + q)[0].status, 400, q)

    def test_window_and_session_validated_on_new_endpoints(self):
        for ep in ("graph", "insights", "messages"):
            self.assertEqual(self.get("/api/%s?window=2h" % ep)[0].status, 400, ep)
            self.assertEqual(self.get("/api/%s?session=../x" % ep)[0].status, 400, ep)

    def test_static_and_favicon(self):
        r, body = self.get("/graph.js")
        self.assertEqual(r.status, 200)
        self.assertIn("javascript", r.getheader("Content-Type"))
        self.assertIn(b"AgentGraph", body)
        r, body = self.get("/favicon.ico")
        self.assertEqual((r.status, body), (204, b""))
        self.assertIn("default-src 'none'", r.getheader("Content-Security-Policy"))


if __name__ == "__main__":
    unittest.main()
