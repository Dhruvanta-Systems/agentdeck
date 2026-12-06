import http.client
import json
import os
import threading
import unittest

from agentdeck import demo as demo_mod, overview as O, server


class DemoTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.demo = demo_mod.Demo()
        cfg = cls.demo.config()
        cfg["port"] = 0
        cls.srv = server.make_server(cfg, store=cls.demo.store(), sampler=cls.demo.sampler())
        cls.port = cls.srv.app.port
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.demo.close()

    def get(self, path):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", path, headers={"Host": "127.0.0.1:%d" % self.port})
        r = c.getresponse()
        body = r.read()
        c.close()
        return r.status, json.loads(body)

    def test_demo_never_reads_the_real_claude_home(self):
        cfg = self.demo.config()
        self.assertTrue(cfg["claude_home"].startswith(self.demo.root))
        self.assertNotEqual(os.path.realpath(cfg["claude_home"]), os.path.realpath(os.path.expanduser("~/.claude")))
        for f in cfg["routing_files"] + [b["path"] for b in cfg["boards"]]:
            self.assertTrue(f.startswith(self.demo.root), f)

    def test_every_view_has_data(self):
        for path in ("/api/overview", "/api/usage", "/api/feed", "/api/messages", "/api/graph", "/api/insights",
                     "/api/routing", "/api/agents", "/api/sessions", "/api/boards", "/api/status"):
            st, body = self.get(path)
            self.assertEqual(st, 200, path)
        st, ov = self.get("/api/overview")
        kinds = set(a["kind"] for a in ov["attention"])
        self.assertTrue({"waiting", "permission", "errors", "stale"} <= kinds, kinds)
        self.assertGreaterEqual(ov["kpi"]["runningNow"], 1)
        self.assertIsNotNone(ov["budget"])
        self.assertTrue(ov["usage"]["unknownModels"])  # one run uses a model with no price, shown honestly
        _, m = self.get("/api/messages")
        self.assertEqual(set(x["kind"] for x in m["messages"]), set(O.MESSAGE_KINDS))
        _, g = self.get("/api/graph")
        self.assertEqual(set(e["kind"] for e in g["edges"]), {"observed", "declared"})
        _, i = self.get("/api/insights")
        self.assertTrue({"missing_agent", "overlap"} <= set(c["kind"] for c in i["checks"]))
        _, r = self.get("/api/routing")
        self.assertTrue(any(not x["ok"] for x in r["routes"]) and any(x["ok"] for x in r["routes"]))
        _, s = self.get("/api/status")
        self.assertEqual(len(s["processes"]), 2)

    def test_headless_session_exists_but_is_hidden_by_default(self):
        self.assertEqual(len(self.get("/api/sessions")[1]["sessions"]), 2)
        self.assertEqual(len(self.get("/api/sessions?headless=1")[1]["sessions"]), 3)

    def test_nothing_personal_in_any_response(self):
        blob = ""
        for path in ("/api/overview", "/api/messages", "/api/graph", "/api/insights", "/api/routing", "/api/agents",
                     "/api/sessions?headless=1", "/api/feed", "/api/usage"):
            blob += json.dumps(self.get(path)[1])
        home = os.path.expanduser("~")
        if len(home) > 3:  # the real home directory must not appear (the demo's own temp dir is masked first)
            self.assertNotIn(home, blob.replace(self.demo.root, "ROOT"))
        self.assertIn("/home/demo/", blob)  # control: the synthetic paths are what is shown


class DemoLocationTests(unittest.TestCase):
    def test_every_working_directory_and_every_directory_read_is_inside_the_temp_dir(self):
        from unittest import mock
        from agentdeck.store import Store
        d = demo_mod.Demo()
        try:
            st = d.store()
            for s in st.list_sessions(headless=True):
                self.assertTrue(s["cwd"].startswith(d.root), s["cwd"])   # not a real /home/demo
            asked = []
            real = Store._agents_in

            def spy(self, directory, *args, **kwargs):   # forwards whatever the real method takes
                asked.append(directory)
                return real(self, directory, *args, **kwargs)

            with mock.patch.object(Store, "_agents_in", spy):
                st.catalogue()
            self.assertTrue(asked)
            for directory in asked:
                self.assertTrue(directory.startswith(d.root), directory)
            for p in d.sampler().sample():
                self.assertTrue(p["cwd"].startswith(d.root), p["cwd"])
        finally:
            d.close()


class DemoCleanupTests(unittest.TestCase):
    """The temp dir goes away on every way out."""

    def run_main(self, argv):
        import contextlib
        import io
        import tempfile
        from unittest import mock
        from agentdeck import __main__ as cli
        made = []
        real = tempfile.mkdtemp

        def spy(*a, **k):
            p = real(*a, **k)
            made.append(p)
            return p

        with mock.patch.object(demo_mod.tempfile, "mkdtemp", spy), contextlib.redirect_stderr(io.StringIO()):
            rc = cli.main(argv)
        return rc, made

    def test_bad_port(self):
        rc, made = self.run_main(["--demo", "--port", "0"])
        self.assertEqual(rc, 2)
        self.assertEqual(len(made), 1)
        self.assertFalse(os.path.exists(made[0]))

    def test_cannot_listen(self):
        import socket
        busy = socket.socket()
        busy.bind(("127.0.0.1", 0))
        busy.listen(1)
        try:
            rc, made = self.run_main(["--demo", "--port", str(busy.getsockname()[1])])
        finally:
            busy.close()
        self.assertEqual(rc, 1)
        self.assertFalse(os.path.exists(made[0]))

    def test_build_failure(self):
        from unittest import mock
        import tempfile
        made = []
        real = tempfile.mkdtemp

        def spy(*a, **k):
            made.append(real(*a, **k))
            return made[-1]

        with mock.patch.object(demo_mod.tempfile, "mkdtemp", spy), \
                mock.patch.object(demo_mod.Demo, "_build", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                demo_mod.Demo()
        self.assertFalse(os.path.exists(made[0]))

    @unittest.skipUnless(hasattr(os, "fork"), "POSIX only")
    def test_sigterm_while_serving(self):
        import select
        import signal
        import socket
        import subprocess
        import sys
        import tempfile
        with tempfile.TemporaryDirectory() as tmpdir:
            s = socket.socket()
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
            s.close()
            env = dict(os.environ, PYTHONPATH=os.getcwd(), TMPDIR=tmpdir)
            p = subprocess.Popen([sys.executable, "-m", "agentdeck", "--demo", "--port", str(port)], env=env,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
            try:
                ready, _, _ = select.select([p.stdout], [], [], 20)
                self.assertTrue(ready, "the demo server did not start")
                self.assertIn("listening", p.stdout.readline())
                self.assertTrue([n for n in os.listdir(tmpdir) if n.startswith("agentdeck-demo-")])  # control
                p.send_signal(signal.SIGTERM)
                p.wait(timeout=20)
            finally:
                if p.poll() is None:
                    p.kill()
                    p.wait()
                p.stdout.close()
                p.stderr.close()
            self.assertEqual(os.listdir(tmpdir), [])


class DemoEditTests(unittest.TestCase):
    TOKEN = "D" * 43

    def test_editing_the_demo_writes_only_inside_its_temp_dir(self):
        import http.client
        home = os.path.expanduser("~")
        watched = [os.path.join(home, ".agentdeck"), os.path.join(home, ".config", "agentdeck")]

        def snap():
            return {p: (sorted(os.listdir(p)) if os.path.isdir(p) else None) for p in watched}

        before = snap()
        d = demo_mod.Demo()
        cfg = d.config()
        cfg["port"] = 0
        srv = server.make_server(cfg, store=d.store(), sampler=d.sampler(), token=self.TOKEN, config_path=d.config_path)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        port = srv.app.port

        def post(action, obj):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            c.request("POST", "/api/edit/" + action, body=json.dumps(obj), headers={
                "Host": "127.0.0.1:%d" % port, "Origin": "http://127.0.0.1:%d" % port,
                "Content-Type": "application/json", server.TOKEN_HEADER: self.TOKEN})
            r = c.getresponse()
            out = json.loads(r.read())
            c.close()
            return r.status, out

        try:
            t = {"kind": "agent", "scope": "user", "name": "planner"}
            _, ld = post("load", {"target": t})
            _, pv = post("preview", {"op": {"op": "edit", "target": t, "baseHash": ld["hash"], "changes": {"model": "demo-small"}}})
            self.assertEqual(post("apply", {"review": pv["review"]})[0], 200)
            _, ld = post("load", {"target": t})
            _, pv = post("preview", {"op": {"op": "delete", "target": t, "baseHash": ld["hash"]}})
            self.assertEqual(post("apply", {"review": pv["review"]})[0], 200)
            _, c = post("load", {"target": {"kind": "config"}})
            _, pv = post("preview", {"op": {"op": "layout", "baseHash": c["hash"], "groups": {"planner": "review"}}})
            self.assertEqual(post("apply", {"review": pv["review"]})[0], 200)
            for p in (cfg["data_dir"], d.config_path, os.path.join(cfg["data_dir"], "backups"), os.path.join(cfg["data_dir"], "trash")):
                self.assertTrue(os.path.exists(p), p)
                self.assertTrue(os.path.realpath(p).startswith(os.path.realpath(d.root)), p)
            self.assertEqual(snap(), before)       # nothing appeared in the real home
        finally:
            srv.shutdown()
            srv.server_close()
            d.close()

    def test_the_demo_config_points_everything_it_writes_inside_the_temp_dir(self):
        d = demo_mod.Demo()
        try:
            for p in (d.config()["data_dir"], d.config_path):
                self.assertTrue(p.startswith(d.root), p)
        finally:
            d.close()


class DemoLifecycleTests(unittest.TestCase):
    def test_close_removes_everything(self):
        d = demo_mod.Demo()
        root = d.root
        self.assertTrue(os.path.isdir(root))
        d.close()
        self.assertFalse(os.path.exists(root))

    def test_two_demos_do_not_share_a_directory(self):
        a, b = demo_mod.Demo(), demo_mod.Demo()
        try:
            self.assertNotEqual(a.root, b.root)
        finally:
            a.close()
            b.close()


if __name__ == "__main__":
    unittest.main()
