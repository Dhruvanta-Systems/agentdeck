import http.client
import json
import os
import re
import tempfile
import threading
import time
import unittest

from agentdeck import server
from agentdeck.config import DEFAULTS
from agentdeck.procs import ProcSampler
from tests import fixtures as F

STATIC_DIR = server.STATIC_DIR
# A real file one level above the static dir: a path-join bug would serve it.
OUTSIDE = os.path.join(os.path.dirname(STATIC_DIR), "_agentdeck_test_secret.txt")


class ServerCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.h = F.make_home(cls.tmp.name)
        cls.board = os.path.join(cls.tmp.name, "board.md")
        with open(cls.board, "w") as fh:
            fh.write("# Board\n- item needle-beta\n")
        with open(os.path.join(cls.tmp.name, "secret.txt"), "w") as fh:
            fh.write("TOP-SECRET-CONTENT")
        with open(OUTSIDE, "w") as fh:
            fh.write("TOP-SECRET-STATIC")
        cfg = dict(DEFAULTS)
        cfg.update(claude_home=cls.h["home"], port=0, concurrency_cap=4,
                   boards=[{"title": "Mine", "path": cls.board}])
        cls.srv = server.make_server(cfg, sampler=ProcSampler(proc_root=os.path.join(cls.tmp.name, "noproc")))
        cls.port = cls.srv.app.port
        cls.t = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.t.start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.tmp.cleanup()
        if os.path.exists(OUTSIDE):
            os.remove(OUTSIDE)

    NO_HOST = object()

    def req(self, method, path, host=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.putrequest(method, path, skip_host=True)
        if host is not self.NO_HOST:
            c.putheader("Host", host if host is not None else "127.0.0.1:%d" % self.port)
        c.endheaders()
        r = c.getresponse()
        body = r.read()
        c.close()
        return r, body

    def get_json(self, path):
        r, b = self.req("GET", path)
        return r.status, json.loads(b)


class HostHeaderTests(ServerCase):
    def test_loopback_hosts_accepted(self):
        for host in ("127.0.0.1:%d" % self.port, "localhost:%d" % self.port):
            r, _ = self.req("GET", "/api/status", host=host)
            self.assertEqual(r.status, 200, host)

    def test_rebinding_hosts_refused(self):
        for host in ("evil.example.com", "evil.example.com:%d" % self.port, "127.0.0.1",
                     "127.0.0.1:1", "localhost.evil.com:%d" % self.port, "127.0.0.1.evil.com:%d" % self.port):
            r, _ = self.req("GET", "/api/status", host=host)
            self.assertEqual(r.status, 403, host)
            r, _ = self.req("GET", "/", host=host)
            self.assertEqual(r.status, 403, host)

    def test_missing_host_refused(self):
        r, _ = self.req("GET", "/api/status", host=self.NO_HOST)
        self.assertEqual(r.status, 403)

    def test_trailing_dot_refused(self):
        for host in ("localhost.:%d" % self.port, "127.0.0.1.:%d" % self.port):
            r, _ = self.req("GET", "/api/status", host=host)
            self.assertEqual(r.status, 403, host)

    def test_uppercase_loopback_name_accepted(self):
        r, _ = self.req("GET", "/api/status", host="LOCALHOST:%d" % self.port)
        self.assertEqual(r.status, 200)

    def test_ipv6_literal(self):
        r, _ = self.req("GET", "/api/status", host="[::1]:%d" % self.port)
        self.assertEqual(r.status, 200)
        r, _ = self.req("GET", "/api/status", host="::1:%d" % self.port)  # unbracketed is not a valid Host
        self.assertEqual(r.status, 403)

    def test_host_allowed_unit(self):
        self.assertTrue(server.host_allowed("[::1]:80", 80))
        self.assertFalse(server.host_allowed("", 80))
        self.assertFalse(server.host_allowed(None, 80))
        self.assertTrue(server.host_allowed("tunnel.local:9", 80, ["tunnel.local:9"]))


class BindTests(ServerCase):
    def test_binds_loopback_only(self):
        self.assertEqual(self.srv.server_address[0], "127.0.0.1")

    def test_reuse_address_is_on_for_posix_and_off_for_windows(self):
        self.assertEqual(type(self.srv).allow_reuse_address, os.name != "nt")

    def test_an_active_listener_is_never_shared(self):
        cfg = dict(self.srv.app.cfg, port=self.port)
        with self.assertRaises(OSError):
            server.make_server(cfg)

    def test_a_restart_can_rebind_over_time_wait(self):
        import socket
        cfg = dict(self.srv.app.cfg, port=0, claude_home=self.srv.app.cfg["claude_home"])
        first = server.make_server(cfg)
        port = first.server_address[1]
        t = threading.Thread(target=first.serve_forever, daemon=True)
        t.start()
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        c.request("GET", "/api/status", headers={"Host": "127.0.0.1:%d" % port})
        c.getresponse().read()
        c.close()                      # the server closes its side first, so its port enters TIME_WAIT
        first.shutdown()
        first.server_close()
        again = server.make_server(dict(cfg, port=port))   # a plain bind here fails with EADDRINUSE for about a minute
        again.server_close()
        self.assertEqual(again.server_address[1], port)

    def test_windows_gets_the_exclusive_flag_and_posix_does_not(self):
        import socket
        from unittest import mock

        class Sock(object):
            def __init__(self):
                self.calls = []

            def setsockopt(self, *a):
                self.calls.append(a)

        with mock.patch.object(server, "IS_WINDOWS", True), mock.patch.object(socket, "SO_EXCLUSIVEADDRUSE", 77, create=True):
            s = Sock()
            server._prepare_listener(s)
            self.assertEqual(s.calls, [(socket.SOL_SOCKET, 77, 1)])
        with mock.patch.object(server, "IS_WINDOWS", False), mock.patch.object(socket, "SO_EXCLUSIVEADDRUSE", 77, create=True):
            s = Sock()
            server._prepare_listener(s)
            self.assertEqual(s.calls, [])


class ReadOnlyTests(ServerCase):
    def test_write_methods_refused(self):
        for m in ("PUT", "DELETE", "PATCH", "OPTIONS"):
            r, _ = self.req(m, "/api/sessions")
            self.assertEqual(r.status, 405, m)
            self.assertEqual(r.getheader("Allow"), "GET, HEAD, POST")

    def test_post_is_only_for_the_edit_api(self):
        for path in ("/api/sessions", "/api/overview", "/", "/app.js", "/api/agents"):
            r, _ = self.req("POST", path)
            self.assertEqual(r.status, 404, path)

    def test_security_headers(self):
        r, _ = self.req("GET", "/")
        csp = r.getheader("Content-Security-Policy")
        self.assertIn("default-src 'none'", csp)
        self.assertNotIn("unsafe-inline", csp)
        self.assertNotIn("unsafe-eval", csp)
        self.assertEqual(r.getheader("X-Content-Type-Options"), "nosniff")


class TraversalTests(ServerCase):
    def test_session_id_traversal(self):
        for p in ("/api/sessions/..%2F..%2Fsecret", "/api/sessions/..", "/api/sessions/%2e%2e%2f%2e%2e%2fsecret.txt",
                  "/api/sessions/sess-1%00", "/api/sessions/..%5C..%5Csecret"):
            r, b = self.req("GET", p)
            self.assertEqual(r.status, 404, p)
            self.assertNotIn(b"TOP-SECRET", b)

    def test_static_paths_are_a_whitelist(self):
        self.assertTrue(os.path.isfile(OUTSIDE))
        name = os.path.basename(OUTSIDE)
        self.assertEqual(self.req("GET", "/app.js")[0].status, 200)  # control: the legit path works
        for p in ("/../" + name, "/%2e%2e/" + name, "/..%2f" + name, "/%2E%2E%2F" + name, "/static/../" + name,
                  "/app.js/../../" + name, "/./../" + name, "/" + name, "/server.py", "/__init__.py"):
            r, b = self.req("GET", p)
            self.assertEqual(r.status, 404, p)
            self.assertNotIn(b"TOP-SECRET", b)

    def test_boards_addressed_by_index_only(self):
        for p in ("/api/boards/../secret.txt", "/api/boards/abc", "/api/boards/-1", "/api/boards/99"):
            r, _ = self.req("GET", p)
            self.assertEqual(r.status, 404, p)


class ApiTests(ServerCase):
    def test_sessions_and_tree(self):
        code, d = self.get_json("/api/sessions")
        self.assertEqual(code, 200)
        self.assertEqual(d["sessions"][0]["id"], "sess-1")
        code, t = self.get_json("/api/sessions/sess-1")
        self.assertEqual(code, 200)
        self.assertEqual(len(t["tree"]["children"]), 3)

    def test_status_gauge_and_unsupported_procs(self):
        _, s = self.get_json("/api/status")
        self.assertEqual(s["gauge"]["cap"], 4)
        self.assertTrue(s["gauge"]["enabled"])
        self.assertFalse(s["procsSupported"])

    def test_boards_and_search(self):
        _, b = self.get_json("/api/boards")
        self.assertEqual(b["boards"], [{"id": 0, "title": "Mine"}])
        _, one = self.get_json("/api/boards/0")
        self.assertIn("needle-beta", one["text"])
        _, r = self.get_json("/api/search?q=needle-beta")
        self.assertEqual([x["kind"] for x in r["results"]], ["board"])
        _, r = self.get_json("/api/search?q=needle-alpha")
        self.assertEqual([x["kind"] for x in r["results"]], ["session"])
        _, r = self.get_json("/api/search?q=alpha")
        self.assertIn("agent", [x["kind"] for x in r["results"]])
        _, r = self.get_json("/api/search?q=a")
        self.assertEqual(r["results"], [])

    def test_unknown_route(self):
        self.assertEqual(self.req("GET", "/api/nothing")[0].status, 404)
        self.assertEqual(self.req("GET", "/api/sessions/nope")[0].status, 404)

    def test_agents(self):
        _, a = self.get_json("/api/agents")
        self.assertEqual(sorted(x["name"] for x in a["agents"]), ["alpha", "beta"])


class StaticSourceTests(unittest.TestCase):
    """The page must not build DOM from data, nor reach out to the network."""

    def _sources(self):
        for n in os.listdir(STATIC_DIR):
            with open(os.path.join(STATIC_DIR, n), encoding="utf-8") as fh:
                yield n, fh.read()

    def test_no_html_injection_sinks(self):
        for n, src in self._sources():
            for bad in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"):
                self.assertNotIn(bad, src, "%s uses %s" % (n, bad))

    # The SVG namespace is an identifier the graph needs to create elements, never fetched. It is
    # the one URL-looking string allowed, in graph.js only, and only exactly this.
    SVG_NS = '"http://www.w3.org/2000/svg"'

    # brand.js is the one file that names Dhruvanta Systems' own sites (tests/test_branding.py pins them down).
    BRAND_URL = re.compile(r'"https://(?:www|parcho|retail)\.dhruvantasystems\.com/"')

    def test_no_external_urls_or_cdn(self):
        for n, src in self._sources():
            if n.endswith(".svg"):
                continue                      # the logos are checked by SvgHygieneTests
            if n == "brand.js":
                self.assertEqual(len(self.BRAND_URL.findall(src)), 3)
                src = self.BRAND_URL.sub("", src)
            if n == "graph.js":
                self.assertEqual(src.count(self.SVG_NS), 1, "graph.js must name the SVG namespace exactly once")
                src = src.replace(self.SVG_NS, "")
            for bad in ("http://", "https://", "//cdn", "@import"):
                self.assertNotIn(bad, src, "%s contains %s" % (n, bad))

    def test_svg_namespace_is_not_allowed_elsewhere(self):
        for n, src in self._sources():
            if n != "graph.js" and not n.endswith(".svg"):
                self.assertNotIn("w3.org", src, n)

    def test_static_whitelist_files_exist(self):
        for fname, _ in server.STATIC.values():
            self.assertTrue(os.path.isfile(os.path.join(STATIC_DIR, fname)), fname)


if __name__ == "__main__":
    unittest.main()
