import contextlib
import http.client
import io
import json
import os
import socket
import stat
import threading
import unittest
from unittest import mock

from agentdeck import server, writes as W
from agentdeck.procs import ProcSampler
from tests.test_edit_core import AGENT, EditorCase

TOKEN = "T" * 43
CODE = "C" * 32


class ApiCase(EditorCase):
    read_only = False

    def setUp(self):
        EditorCase.setUp(self)
        self.cfg["port"] = 0
        self.srv = server.make_server(self.cfg, store=self.store, sampler=ProcSampler(proc_root=os.path.join(self.root, "noproc")),
                                      token=TOKEN, code=CODE, read_only=self.read_only, config_path=self.cfg_path)
        self.port = self.srv.app.port
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self._stop)

    def _stop(self):
        self.srv.shutdown()
        self.srv.server_close()

    def headers(self, **over):
        h = {"Host": "127.0.0.1:%d" % self.port, "Origin": "http://127.0.0.1:%d" % self.port,
             "Content-Type": "application/json", server.TOKEN_HEADER: TOKEN}
        for k, v in over.items():
            k = k.replace("_", "-")
            if v is None:
                h.pop(k, None)
            else:
                h[k] = v
        return h

    def post(self, action, obj, **over):
        body = obj if isinstance(obj, bytes) else (obj if isinstance(obj, str) else json.dumps(obj))
        body = body.encode("utf-8") if isinstance(body, str) else body
        h = dict(self.headers())
        for k, v in over.items():
            k = k.replace("_", "-")
            if v is None:
                h.pop(k, None)
            else:
                h[k] = v
        path = action if action.startswith("/") else "/api/edit/" + action
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.putrequest("POST", path, skip_host=True, skip_accept_encoding=True)   # full control: Host can be left out
        for k, v in h.items():
            c.putheader(k, v)
        c.putheader("Content-Length", str(len(body)))
        c.endheaders(body)
        r = c.getresponse()
        raw = r.read()
        c.close()
        try:
            return r.status, json.loads(raw) if raw else None
        except ValueError:
            return r.status, raw

    def get(self, path):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", path, headers={"Host": "127.0.0.1:%d" % self.port})
        r = c.getresponse()
        raw = r.read()
        c.close()
        return r.status, json.loads(raw)

    def raw(self, lines, body=b""):
        """Send hand-written request lines (for Content-Length / Transfer-Encoding cases)."""
        s = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        try:
            s.sendall(("\r\n".join(lines) + "\r\n\r\n").encode() + body)
            data = b""
            while b"\r\n" not in data:
                chunk = s.recv(4096)
                if not chunk:
                    break
                data += chunk
            return int(data.split(b" ")[1])
        finally:
            s.close()

    def base_lines(self, **extra):
        h = [("Host", "127.0.0.1:%d" % self.port), ("Origin", "http://127.0.0.1:%d" % self.port),
             ("Content-Type", "application/json"), (server.TOKEN_HEADER, TOKEN)]
        return ["POST /api/edit/targets HTTP/1.1"] + ["%s: %s" % kv for kv in h] + ["%s: %s" % kv for kv in extra.items()]

    def unchanged(self):
        self.assertEqual(self.read(self.path()), AGENT.encode())
        self.assertFalse(os.path.exists(os.path.join(self.data, "backups")))


class TokenTests(ApiCase):
    def test_edit_calls_need_the_token(self):
        for tok in (None, "", "x", TOKEN[:-1], TOKEN + "x", TOKEN.lower(), "Bearer " + TOKEN):
            st, _ = self.post("targets", {}, **{"X_AgentDeck_Token": tok})
            self.assertEqual(st, 401, repr(tok))
        self.unchanged()

    def test_no_write_gets_through_without_the_token(self):
        op = self.edit_op({"model": "opus"})
        st, _ = self.post("preview", {"op": op}, **{"X_AgentDeck_Token": None})
        self.assertEqual(st, 401)
        self.unchanged()

    def test_token_is_compared_in_constant_time(self):
        calls = []
        real = server.hmac.compare_digest
        with mock.patch("agentdeck.server.hmac.compare_digest", lambda a, b: (calls.append(1), real(a, b))[1]):
            self.assertEqual(self.post("targets", {})[0], 200)
        self.assertTrue(calls)

    def test_token_never_travels_in_a_query_string(self):
        for q in ("?token=" + TOKEN, "?x=1", "?"):
            st, _ = self.post("/api/edit/targets" + q, {})
            self.assertIn(st, (200, 400))
        self.assertEqual(self.post("/api/edit/targets?token=" + TOKEN, {})[0], 400)
        self.assertEqual(self.post("/api/edit/targets?x=1", {})[0], 400)

    def test_nothing_is_logged(self):
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf), contextlib.redirect_stdout(buf):
            self.post("targets", {})
            self.post("targets", {}, **{"X_AgentDeck_Token": "wrong"})
            self.get("/api/status")
        self.assertEqual(buf.getvalue(), "")

    def test_capabilities_need_no_token_and_reveal_nothing_secret(self):
        st, d = self.get("/api/edit/capabilities")
        self.assertEqual((st, d["enabled"]), (200, True))
        self.assertNotIn(TOKEN, json.dumps(d))


class ExchangeTests(ApiCase):
    """The user is shown a ONE-TIME code; it is traded once for a session token."""

    def ex(self, code, **over):
        over.setdefault("X_AgentDeck_Token", None)          # the exchange is how a token is obtained: none is sent
        return self.post("exchange", {"code": code}, **over)

    def test_the_code_is_traded_once_for_a_working_session_token(self):
        st, d = self.ex(CODE)
        self.assertEqual(st, 200)
        tok = d["token"]
        self.assertTrue(isinstance(tok, str) and len(tok) >= 40)
        self.assertNotIn(tok, (CODE, TOKEN))
        self.assertEqual(self.post("targets", {}, **{"X_AgentDeck_Token": tok})[0], 200)

    def test_the_secret_part_of_the_code_is_compared_in_constant_time(self):
        import hmac
        real = hmac.compare_digest
        seen = []

        def spy(a, b):
            seen.append((a, b))
            return real(a, b)
        with mock.patch.object(hmac, "compare_digest", spy):
            self.assertEqual(self.ex(CODE)[0], 200)
        secret = CODE[server.RUN_ID_LEN:].encode()
        self.assertIn((secret, secret), seen)                    # the secret part, not just the public prefix

    def test_the_code_dies_on_use(self):
        self.assertEqual(self.ex(CODE)[0], 200)
        st, d = self.ex(CODE)
        self.assertEqual(st, 401)
        self.assertNotIn("token", d)
        self.assertEqual(len(self.srv.app.sessions), 2)          # the preset one and the one exchange made: no third

    def test_the_code_is_not_itself_a_token(self):
        self.assertEqual(self.post("targets", {}, **{"X_AgentDeck_Token": CODE})[0], 401)
        self.ex(CODE)
        self.assertEqual(self.post("targets", {}, **{"X_AgentDeck_Token": CODE})[0], 401)

    def test_a_wrong_code_is_refused_and_too_many_lock_the_code_for_good(self):
        for i in range(server.MAX_CODE_FAILS):
            self.assertEqual(self.ex(CODE[:8] + "x" * 24)[0], 401, i)       # this run's prefix, wrong secret: counts
        st, d = self.ex(CODE)                                    # even the right code now
        self.assertEqual(st, 401)
        self.assertEqual(len(self.srv.app.sessions), 1)

    def test_failures_below_the_limit_do_not_block_the_real_code(self):
        for i in range(server.MAX_CODE_FAILS - 1):
            self.ex(CODE[:8] + "x" * 24)
        self.assertEqual(self.ex(CODE)[0], 200)

    def test_a_code_from_an_older_run_is_refused_without_counting_toward_the_lockout(self):
        stale = "deadbeef" + "x" * 24          # another run's prefix
        self.assertNotEqual(stale[:8], CODE[:8])
        for i in range(server.MAX_CODE_FAILS * 3):
            st, d = self.ex(stale)
            self.assertEqual(st, 401)
            self.assertIn("earlier run", d["error"])
        self.assertEqual(self.srv.app.code_fails, 0)
        self.assertEqual(self.ex(CODE)[0], 200)                  # the real code still works

    def test_short_or_prefix_only_codes_are_refused_without_counting(self):
        for bad in ("", "C", CODE[:7], "xyz"):
            self.assertEqual(self.ex(bad)[0], 401, bad)
        self.assertEqual(self.srv.app.code_fails, 0)

    def test_the_run_prefix_is_part_of_every_generated_code(self):
        a = server.App(dict(self.cfg), store=self.store)
        b = server.App(dict(self.cfg), store=self.store)
        self.assertEqual(a.code[:8], a.run_id)
        self.assertNotEqual(a.run_id, b.run_id)
        self.assertRegex(a.code, r"^[A-Za-z0-9_-]{30,}$")

    def test_bad_exchange_bodies(self):
        for body in ({}, {"code": 5}, {"code": None}, {"code": ["a"]}, {"cod": CODE}):
            self.assertEqual(self.post("exchange", body, **{"X_AgentDeck_Token": None})[0], 400, body)
        self.assertEqual(self.ex(CODE)[0], 200)                  # none of that used the code up

    def test_the_exchange_has_every_other_guard(self):
        self.assertEqual(self.ex(CODE, Origin=None)[0], 403)
        self.assertEqual(self.ex(CODE, Origin="http://evil.test")[0], 403)
        self.assertEqual(self.ex(CODE, Content_Type="text/plain")[0], 415)
        self.assertEqual(self.ex(CODE, Host="evil.example.com", Origin="http://evil.example.com")[0], 403)
        self.assertEqual(self.post("/api/edit/exchange?code=" + CODE, {"code": CODE}, **{"X_AgentDeck_Token": None})[0], 400)
        self.assertEqual(self.srv.app.code_used, False)          # all refused before the code was looked at
        self.assertEqual(self.ex(CODE)[0], 200)

    def test_the_code_is_compared_in_constant_time(self):
        calls = []
        real = server.hmac.compare_digest
        with mock.patch("agentdeck.server.hmac.compare_digest", lambda a, b: (calls.append(1), real(a, b))[1]):
            self.ex(CODE)
        self.assertTrue(calls)

    def test_nothing_is_logged_and_the_code_is_never_echoed(self):
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf), contextlib.redirect_stdout(buf):
            st, d = self.ex(CODE)
            _, e = self.ex(CODE)
        self.assertEqual(buf.getvalue(), "")
        self.assertNotIn(CODE, json.dumps([d, e]))


class ReadOnlyServerTests(ApiCase):
    read_only = True

    def test_the_exchange_is_refused_too(self):
        self.assertEqual(self.post("exchange", {"code": CODE}, **{"X_AgentDeck_Token": None})[0], 403)
        self.assertFalse(self.srv.app.code_used)

    def test_every_write_is_refused_even_with_the_token(self):
        for action, obj in (("targets", {}), ("load", {"target": self.target()}), ("preview", {"op": self.edit_op({"model": "x"})}),
                            ("apply", {"review": "x"})):
            self.assertEqual(self.post(action, obj)[0], 403, action)
        self.unchanged()
        st, d = self.get("/api/edit/capabilities")
        self.assertFalse(d["enabled"])

    def test_the_read_only_flag_reaches_the_server_from_the_command_line(self):
        from agentdeck import __main__ as cli
        seen = {}

        def fake(cfg, **kw):
            seen.update(cfg=cfg, kw=kw)
            raise OSError("stop here")

        with mock.patch.object(cli, "make_server", fake), contextlib.redirect_stderr(io.StringIO()):
            cli.main(["--demo", "--read-only"])
        self.assertTrue(seen["cfg"]["read_only"])


class OriginAndFormatTests(ApiCase):
    def test_origin_must_be_exactly_this_server(self):
        for origin in (None, "", "null", "http://evil.test", "http://127.0.0.1:1", "https://127.0.0.1:%d" % self.port,
                       "http://127.0.0.1:%d.evil.test" % self.port, "http://localhost:%d" % self.port):
            st, _ = self.post("targets", {}, Origin=origin)
            self.assertEqual(st, 403, repr(origin))
        self.assertEqual(self.post("targets", {}, Origin="HTTP://127.0.0.1:%d" % self.port)[0], 200)

    def test_host_check_still_applies_to_writes(self):
        # the Origin is made to match each Host, so only the Host check can refuse these
        self.assertEqual(self.post("targets", {}, Host="evil.example.com", Origin="http://evil.example.com")[0], 403)
        self.assertEqual(self.post("targets", {}, Host="127.0.0.1", Origin="http://127.0.0.1")[0], 403)      # no port
        self.assertEqual(self.post("targets", {}, Host="localhost:1", Origin="http://localhost:1")[0], 403)  # not our port
        self.assertEqual(self.post("targets", {}, Host=None)[0], 403)

    def test_only_json_is_accepted(self):
        for ct in ("text/plain", "application/x-www-form-urlencoded", "multipart/form-data; boundary=x", "application/jsonx",
                   "text/json", "", None):
            self.assertEqual(self.post("targets", {}, Content_Type=ct)[0], 415, repr(ct))
        for ct in ("application/json", "application/json; charset=utf-8", "APPLICATION/JSON"):
            self.assertEqual(self.post("targets", {}, Content_Type=ct)[0], 200, ct)

    def test_body_must_be_a_json_object(self):
        for body in ("not json", "[]", "5", "null", '"s"', "", "{", b"\xff\xfe"):
            self.assertEqual(self.post("targets", body)[0], 400, repr(body))

    def test_content_length_rules(self):
        base = self.base_lines()
        self.assertEqual(self.raw(base), 411)                                            # none
        for bad in ("abc", "-5", "1e3", "", " ", "12 34", "9999999999"):
            self.assertEqual(self.raw(base + ["Content-Length: " + bad]), 411, bad)
        self.assertEqual(self.raw(base + ["Transfer-Encoding: chunked"], b"0\r\n\r\n"), 400)

    def test_body_size_cap_is_exact(self):
        pad = server.MAX_POST - len('{"x": ""}')
        ok = json.dumps({"x": "a" * pad})
        self.assertEqual(len(ok), server.MAX_POST)
        self.assertEqual(self.post("targets", ok)[0], 200)
        self.assertEqual(self.raw(self.base_lines(**{"Content-Length": str(server.MAX_POST + 1)}), b"{}"), 413)

    def test_other_methods_and_paths(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        for m in ("PUT", "DELETE", "PATCH"):
            c.request(m, "/api/edit/targets", headers=self.headers())
            r = c.getresponse()
            r.read()
            self.assertEqual(r.status, 405, m)
            self.assertIn("POST", r.getheader("Allow"))
            c.close()
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.close()
        self.assertEqual(self.post("/api/sessions", {})[0], 404)
        self.assertEqual(self.post("/api/edit", {})[0], 404)
        self.assertEqual(self.post("/api/editor/targets", {})[0], 404)
        self.assertEqual(self.post("nonsense", {})[1], {"error": "not found"})


class ErrorTests(ApiCase):
    def test_server_errors_do_not_leak_internals_or_paths(self):
        with mock.patch.object(W.Editor, "load", side_effect=RuntimeError(self.root + "/secret")):
            st, d = self.post("load", {"target": self.target()})
        self.assertEqual((st, d), (500, {"error": "internal error"}))

    def test_edit_errors_carry_a_message_but_no_path(self):
        st, d = self.post("load", {"target": {"kind": "agent", "scope": "user", "name": "../x"}})
        self.assertEqual(st, 400)
        self.assertNotIn(self.root, json.dumps(d))
        st, d = self.post("load", {"target": {"kind": "routing", "index": 9}})
        self.assertEqual(st, 404)

    def test_missing_fields_are_client_errors_not_crashes(self):
        for action, obj in (("load", {}), ("load", {"target": 5}), ("preview", {}), ("preview", {"op": 5}), ("apply", {}),
                            ("apply", {"review": {"x": 1}})):
            st, _ = self.post(action, obj)
            self.assertIn(st, (400, 404, 410), (action, obj))


class FlowTests(ApiCase):
    def test_load_preview_apply(self):
        st, d = self.post("load", {"target": self.target()})
        self.assertEqual(st, 200)
        self.assertEqual(d["fields"]["model"], "sonnet")
        st, pv = self.post("preview", {"op": {"op": "edit", "target": self.target(), "baseHash": d["hash"], "changes": {"model": "opus"}}})
        self.assertEqual(st, 200)
        self.assertEqual(self.read(self.path()), AGENT.encode())               # still untouched
        st, res = self.post("apply", {"review": pv["review"]})
        self.assertEqual(st, 200)
        self.assertIn(b"model: opus", self.read(self.path()))
        self.assertEqual(self.post("apply", {"review": pv["review"]})[0], 410)

    def test_conflict_over_http(self):
        _, d = self.post("load", {"target": self.target()})
        with open(self.path(), "a") as fh:
            fh.write("more\n")
        st, e = self.post("preview", {"op": {"op": "edit", "target": self.target(), "baseHash": d["hash"], "changes": {"model": "x"}}})
        self.assertEqual(st, 409)
        self.assertTrue(e["reload"])
        self.assertIn("more", e["content"])

    def test_delete_and_restore_over_http(self):
        _, d = self.post("load", {"target": self.target()})
        _, pv = self.post("preview", {"op": {"op": "delete", "target": self.target(), "baseHash": d["hash"]}})
        self.assertEqual(self.post("apply", {"review": pv["review"]})[0], 200)
        self.assertFalse(os.path.exists(self.path()))
        _, t = self.post("targets", {})
        tid = t["trash"][0]["id"]
        _, pv = self.post("preview", {"op": {"op": "restore", "trashId": tid}})
        self.assertEqual(self.post("apply", {"review": pv["review"]})[0], 200)
        self.assertEqual(self.read(self.path()), AGENT.encode())

    def test_layout_shows_up_in_the_graph_after_saving(self):
        _, c = self.post("load", {"target": {"kind": "config"}})
        _, pv = self.post("preview", {"op": {"op": "layout", "baseHash": c["hash"], "pins": {"alpha": {"x": 1, "y": 2}}, "hidden": ["beta"], "groups": {"alpha": "review"}}})
        self.assertEqual(self.post("apply", {"review": pv["review"]})[0], 200)
        st, g = self.get("/api/graph")
        self.assertEqual(g["layout"], {"pins": {"alpha": {"x": 1.0, "y": 2.0}}, "hidden": ["beta"]})
        self.assertEqual(g["agentGroups"], {"alpha": "review"})

    def test_reading_never_exposes_file_bodies_without_the_token(self):
        for path in ("/api/agents", "/api/search?q=Body", "/api/overview", "/api/routing", "/api/graph"):
            st, d = self.get(path)
            self.assertNotIn("Body text.", json.dumps(d), path)

    def test_routing_view_carries_keyed_hashes_but_never_raw_lines(self):
        st, d = self.get("/api/routing")
        row = d["routes"][0]
        self.assertEqual((row["index"], row["line"]), (0, 5))
        self.assertRegex(row["hash"], r"^[0-9a-f]{32}$")
        self.assertNotIn("_raw", json.dumps(d))
        self.assertNotIn("| Plan |", json.dumps(d))


if __name__ == "__main__":
    unittest.main()


class TokenPrintTests(unittest.TestCase):
    CODE = "CODE" * 8

    def run_cli(self, read_only, tty=False, link=False):
        import tempfile
        import types
        from agentdeck import __main__ as cli

        class Fake(object):
            def __init__(self):
                self.app = types.SimpleNamespace(port=4321, code="CODE" * 8, read_only=read_only)

            def serve_forever(self):
                raise KeyboardInterrupt

            def server_close(self):
                pass

        class Out(io.StringIO):
            def isatty(self):
                return tty

        out, err = Out(), io.StringIO()
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        data = os.path.join(d.name, "data")
        p = os.path.join(d.name, "c.json")
        with open(p, "w") as fh:
            json.dump({"data_dir": data}, fh)
        if link:
            os.makedirs(data, 0o700)
            open(os.path.join(d.name, "elsewhere"), "w").close()
            os.symlink(os.path.join(d.name, "elsewhere"), os.path.join(data, "edit-address.txt"))
        with mock.patch.object(cli, "make_server", lambda cfg, **kw: Fake()), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(["--config", p] + (["--read-only"] if read_only else []))
        return rc, out.getvalue(), err.getvalue(), data, d.name

    def test_on_a_terminal_the_one_time_address_is_printed_once(self):
        rc, out, err, data, _ = self.run_cli(False, tty=True)
        self.assertEqual(rc, 0)
        self.assertEqual(out.count(self.CODE), 1)
        self.assertIn("http://127.0.0.1:4321/#code=" + self.CODE, out)
        self.assertNotIn("token=", out)
        self.assertFalse(os.path.exists(os.path.join(data, "edit-address.txt")))
        self.assertEqual(err, "")

    def test_off_a_terminal_it_goes_to_a_private_file_and_only_the_path_is_printed(self):
        rc, out, err, data, _ = self.run_cli(False, tty=False)
        self.assertEqual(rc, 0)
        self.assertNotIn(self.CODE, out + err)
        path = os.path.join(data, "edit-address.txt")
        self.assertIn(path, out)
        with open(path) as fh:
            self.assertEqual(fh.read(), "http://127.0.0.1:4321/#code=" + self.CODE + "\n")
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(data).st_mode), 0o700)

    def test_a_link_in_the_way_is_never_followed_and_the_code_is_not_printed_instead(self):
        rc, out, err, data, base = self.run_cli(False, tty=False, link=True)
        self.assertNotIn(self.CODE, out + err)
        self.assertIn("editing is unavailable", err)
        self.assertEqual(os.path.getsize(os.path.join(base, "elsewhere")), 0)

    def test_read_only_prints_no_code_and_writes_no_file(self):
        for tty in (True, False):
            rc, out, err, data, _ = self.run_cli(True, tty=tty)
            self.assertIn("editing is OFF", out)
            self.assertNotIn(self.CODE, out + err)
            self.assertFalse(os.path.exists(os.path.join(data, "edit-address.txt")))
