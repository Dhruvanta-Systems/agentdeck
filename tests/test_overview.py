import json
import os
import tempfile
import threading
import unittest
import http.client

from agentdeck import config, overview as O, server, transcripts as T
from agentdeck.config import DEFAULTS
from agentdeck.procs import ProcSampler
from agentdeck.store import Store
from tests import fixtures as F

SECRET_BITS = ("hunter2xyz", "abcdefghijklmnop1234", "A1b2C3d4E5A1b2C3d4E5")


def make_cfg(home, **kw):
    cfg = dict(DEFAULTS)
    cfg.update(claude_home=home, port=0, **kw)
    return cfg


class OverviewCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.h = F.make_status_home(cls.tmp.name)
        cls.cfg = make_cfg(cls.h["home"])
        cls.store = Store(cls.cfg, clock=lambda: F.NOW)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def att(self, d):
        return {a["id"]: a for a in d["attention"]}


class KpiTests(OverviewCase):
    def test_kpis_24h(self):
        k = O.overview(self.store, "24h")["kpi"]
        self.assertEqual(k["runsInWindow"], 12)       # main + 8 subagents + old + sess-end + kid
        self.assertEqual(k["runningNow"], 8)          # main, perm, toolopen, errs2, longrun, secretr, sess-end (child running), kid
        self.assertEqual(k["activeSessions"], 2)      # sess-main, sess-end; sdk hidden, old is 83 min old
        self.assertEqual((k["toolCalls"], k["failedToolCalls"]), (17, 13))
        self.assertEqual(k["errorRate"], 76.5)

    def test_windows_split_current_and_previous(self):
        d1 = O.overview(self.store, "1h")["kpi"]
        self.assertEqual((d1["runsInWindow"], d1["prevRunsInWindow"]), (11, 1))
        d6 = O.overview(self.store, "6h")["kpi"]
        self.assertEqual((d6["runsInWindow"], d6["prevRunsInWindow"]), (12, 0))

    def test_headless_is_opt_in(self):
        self.assertEqual(O.overview(self.store, "24h", headless=True)["kpi"]["runsInWindow"], 13)
        self.assertEqual(O.overview(self.store, "24h", headless=True)["kpi"]["activeSessions"], 3)
        self.assertEqual(len(self.store.list_sessions(headless=False)), 3)
        self.assertEqual(len(self.store.list_sessions(headless=True)), 4)

    def test_session_filter_limits_every_number(self):
        k = O.overview(self.store, "24h", session="sess-old")["kpi"]
        self.assertEqual((k["runsInWindow"], k["runningNow"], k["toolCalls"]), (1, 0, 0))

    def test_active_agents_lists_running_only(self):
        names = sorted(a["agentType"] for a in O.overview(self.store, "24h")["activeAgents"])
        self.assertEqual(names, ["err-agent", "kid-agent", "long-agent", "perm-agent", "secret-agent", "session", "tool-agent"])


class StatusRuleTests(OverviewCase):
    def states(self):
        d = O.overview(self.store, "24h")
        return {r["id"]: r["state"] for r in d["recentRuns"]}

    def test_done_running_stale(self):
        # recentRuns holds 15, enough for all 12
        st = self.states()
        self.assertEqual(st["sess-end"], "running")  # its own turn ended but the child `kid` is running
        self.assertEqual(st["sess-main/stalerun"], "stale")
        self.assertEqual(st["sess-main/errs"], "done")
        self.assertEqual(st["sess-main/donerun"], "done")
        self.assertEqual(st["sess-main/perm"], "running")
        self.assertEqual(st["sess-main"], "running")  # a main session with a running child

    def test_stale_threshold_is_configurable(self):
        cfg = make_cfg(self.h["home"], stale_minutes=30)  # stalerun is 20 min quiet
        store = Store(cfg, clock=lambda: F.NOW)
        st = {r["id"]: r["state"] for r in O.overview(store, "24h")["recentRuns"]}
        self.assertEqual(st["sess-main/stalerun"], "running")

    def test_session_active_threshold_is_configurable(self):
        cfg = make_cfg(self.h["home"], session_active_minutes=1)  # main is 30 s old, sess-end 90 s
        self.assertEqual(O.overview(Store(cfg, clock=lambda: F.NOW), "24h")["kpi"]["activeSessions"], 1)
        cfg = make_cfg(self.h["home"], session_active_minutes=1)
        store = Store(cfg, clock=lambda: F.NOW + 120)  # two minutes later nothing is active
        self.assertEqual(O.overview(store, "24h")["kpi"]["activeSessions"], 0)

    def test_finished_meta_marks_done(self):
        meta = os.path.join(self.h["sub"], "agent-perm.meta.json")
        with open(meta) as fh:
            orig = fh.read()
        try:
            with open(meta, "w") as fh:
                fh.write(json.dumps({"agentType": "perm-agent", "toolUseId": "tu-perm", "finished": True}))
            st = {r["id"]: r["state"] for r in O.overview(self.store, "24h")["recentRuns"]}
            self.assertEqual(st["sess-main/perm"], "done")
        finally:
            with open(meta, "w") as fh:
                fh.write(orig)


class AttentionTests(OverviewCase):
    def test_exact_attention_set(self):
        a = self.att(O.overview(self.store, "24h"))
        self.assertEqual(sorted(a), sorted([
            "waiting:sess-main", "long:sess-main", "permission:sess-main/perm",
            "tool_open:sess-main/toolopen", "stale:sess-main/stalerun",
            "errors:sess-main/errs2", "long:sess-main/longrun"]))

    def test_severity_and_order(self):
        d = O.overview(self.store, "24h")
        sev = [x["severity"] for x in d["attention"]]
        self.assertEqual(sev, sorted(sev, key=["high", "medium", "low"].index))
        self.assertEqual(self.att(d)["waiting:sess-main"]["severity"], "high")

    def test_finished_runs_never_need_attention(self):
        for a in O.overview(self.store, "24h")["attention"]:
            self.assertNotIn(a["runId"], ("sess-main/errs", "sess-main/donerun"))

    def test_spawn_tool_open_is_not_a_permission_prompt(self):
        # the main session has an open Agent tool_use for the whole run
        a = self.att(O.overview(self.store, "24h"))
        self.assertNotIn("permission:sess-main", a)
        self.assertNotIn("tool_open:sess-main", a)

    def test_thresholds_are_configurable(self):
        cfg = make_cfg(self.h["home"], many_errors=7, tool_open_minutes=10, long_run_minutes=60, permission_seconds=90)
        a = self.att(O.overview(Store(cfg, clock=lambda: F.NOW), "24h"))
        self.assertNotIn("errors:sess-main/errs2", a)     # 6 < 7
        self.assertNotIn("long:sess-main/longrun", a)     # 39 min < 60
        self.assertNotIn("permission:sess-main/perm", a)  # open 60 s < 90 s
        self.assertNotIn("tool_open:sess-main/toolopen", a)  # open 400 s < 10 min
        self.assertIn("waiting:sess-main", a)

    def test_waiting_clears_when_answered(self):
        d = tempfile.TemporaryDirectory()
        try:
            h = F.make_status_home(d.name)
            main = os.path.join(h["home"], "projects", "-work-status", "sess-main.jsonl")
            with open(main, "a") as fh:
                fh.write(json.dumps(F.tool_result("ask-1", "answered", ts=F.iso(20))) + "\n")
            os.utime(main, (F.NOW - 20, F.NOW - 20))
            store = Store(make_cfg(h["home"]), clock=lambda: F.NOW)
            self.assertNotIn("waiting:sess-main", self.att(O.overview(store, "24h")))
        finally:
            d.cleanup()


class FeedAndSecretTests(OverviewCase):
    def test_feed_is_newest_first_and_limited(self):
        lines = O.feed(self.store, "24h", limit=5)["lines"]
        self.assertEqual(len(lines), 5)
        self.assertEqual([x["ts"] for x in lines], sorted((x["ts"] for x in lines), reverse=True))
        self.assertTrue(any(x["error"] for x in O.feed(self.store, "24h")["lines"]))

    def test_feed_window_excludes_old_calls(self):
        # everything in the fixture is under 1h old except the finished old session, which has no tool calls
        self.assertEqual(len(O.feed(self.store, "1h")["lines"]), len(O.feed(self.store, "24h")["lines"]))

    def test_no_secret_survives_anywhere_served(self):
        blob = json.dumps(O.overview(self.store, "24h")) + json.dumps(O.feed(self.store, "24h"))
        blob += json.dumps(self.store.session_tree("sess-main")) + json.dumps(self.store.list_sessions())
        for bit in SECRET_BITS:
            self.assertNotIn(bit, blob)
        self.assertIn("[redacted]", blob)  # control: the secret rows are present, just masked

    def test_summary_cache_holds_no_secret(self):
        s = T.summarize_file(os.path.join(self.h["sub"], "agent-secretr.jsonl"))
        for bit in SECRET_BITS:
            self.assertNotIn(bit, json.dumps({k: v for k, v in s.items() if k != "path"}))

    def test_search_snippet_redacts(self):
        from agentdeck import search as S
        res = S.search(self.store, "needle-q")
        self.assertTrue(res)  # control: the transcript text is searchable
        for r in res:
            for bit in SECRET_BITS:
                self.assertNotIn(bit, json.dumps(r))


class ConfigTests(unittest.TestCase):
    def cfg(self, **kw):
        c = dict(DEFAULTS)
        c.update(kw)
        return c

    def test_new_thresholds_validated(self):
        for key in ("stale_minutes", "session_active_minutes", "long_run_minutes", "tool_open_minutes",
                    "permission_seconds", "many_errors"):
            config._check(self.cfg(**{key: 3}))
            for bad in (0, -1, "3", None, True):
                with self.assertRaises(config.ConfigError, msg="%s=%r" % (key, bad)):
                    config._check(self.cfg(**{key: bad}))


class QueryValidationTests(OverviewCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.srv = server.make_server(cls.cfg, store=cls.store,
                                     sampler=ProcSampler(proc_root=os.path.join(cls.tmp.name, "noproc")))
        cls.port = cls.srv.app.port
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        super().tearDownClass()

    def get(self, path):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", path, headers={"Host": "127.0.0.1:%d" % self.port})
        r = c.getresponse()
        body = r.read()
        c.close()
        return r.status, json.loads(body)

    def test_good_queries(self):
        for path in ("/api/overview", "/api/overview?window=7d&headless=1&session=sess-main",
                     "/api/feed?window=1h&limit=5", "/api/sessions?limit=1&headless=0", "/api/usage?window=7d"):
            st, body = self.get(path)
            self.assertEqual(st, 200, path)
        self.assertEqual(len(self.get("/api/sessions?limit=1")[1]["sessions"]), 1)
        # headless sessions are hidden unless asked for (control: asking shows one more run)
        self.assertEqual(self.get("/api/overview")[1]["kpi"]["runsInWindow"], 12)
        self.assertEqual(self.get("/api/overview?headless=1")[1]["kpi"]["runsInWindow"], 13)

    def test_bad_window_refused(self):
        for w in ("2h", "24h%20", "1H", "../x", "24h&window=1h"):
            self.assertEqual(self.get("/api/overview?window=" + w)[0], 400, w)

    def test_usage_endpoint_validates_like_the_rest(self):
        self.assertEqual(self.get("/api/usage?window=2h")[0], 400)
        self.assertEqual(self.get("/api/usage?session=../x")[0], 400)
        self.assertTrue(self.get("/api/usage")[1]["estimate"])

    def test_bad_session_id_refused(self):
        for sid in ("../../etc/passwd", "a/b", "..", ".hidden", "x" * 200, "%00"):
            self.assertEqual(self.get("/api/overview?session=" + sid)[0], 400, sid)
        # a well-formed id that does not exist is a normal empty answer, not an error and not a path read
        st, body = self.get("/api/overview?session=nope")
        self.assertEqual((st, body["kpi"]["runsInWindow"]), (200, 0))

    def test_bad_limit_and_headless_refused(self):
        for q in ("limit=0", "limit=501", "limit=-1", "limit=abc", "limit=1e3", "limit=99999"):
            self.assertEqual(self.get("/api/feed?" + q)[0], 400, q)
        self.assertEqual(self.get("/api/feed?limit=500")[0], 200)
        for q in ("headless=2", "headless=true", "headless=01"):
            self.assertEqual(self.get("/api/overview?" + q)[0], 400, q)

    def test_repeated_params_refused(self):
        self.assertEqual(self.get("/api/overview?window=1h&window=7d")[0], 400)


if __name__ == "__main__":
    unittest.main()
