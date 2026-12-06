import http.client
import json
import os
import socket
import tempfile
import threading
import unittest
from unittest import mock

from agentdeck import server
from agentdeck.config import DEFAULTS
from agentdeck.procs import ProcSampler
from tests import fixtures as F

HAS_PROC_TCP = os.path.exists("/proc/net/tcp")
HEADER = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"


def tcp_line(n, local_ip_hex, local_port, rem_port, uid):
    # Written by hand from the documented /proc/net/tcp columns (ports are hex).
    return "   %d: %s:%04X 0100007F:%04X 01 00000000:00000000 00:00000000 00000000  %d        0 12345 1 0000000000000000 100 0 0 10 0\n" % (
        n, local_ip_hex, local_port, rem_port, uid)


class IsWslTests(unittest.TestCase):
    def proc(self, osrelease=None, interop=False):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        if osrelease is not None:
            os.makedirs(os.path.join(d.name, "sys", "kernel"))
            with open(os.path.join(d.name, "sys", "kernel", "osrelease"), "w") as fh:
                fh.write(osrelease + "\n")
        if interop:
            os.makedirs(os.path.join(d.name, "sys", "fs", "binfmt_misc"))
            open(os.path.join(d.name, "sys", "fs", "binfmt_misc", "WSLInterop"), "w").close()
        return d.name

    def test_detected(self):
        self.assertTrue(server.is_wsl(self.proc("5.15.167.4-microsoft-standard-WSL2")))
        self.assertTrue(server.is_wsl(self.proc("4.4.0-19041-Microsoft")))          # WSL1, capital M
        self.assertTrue(server.is_wsl(self.proc("6.1.0-generic", interop=True)))    # the interop entry alone
        self.assertTrue(server.is_wsl(self.proc(interop=True)))

    def test_not_detected_elsewhere(self):
        self.assertFalse(server.is_wsl(self.proc("6.8.0-45-generic")))
        self.assertFalse(server.is_wsl(self.proc("5.10.0-azure")))
        self.assertFalse(server.is_wsl(self.proc()))                                 # no files at all
        self.assertFalse(server.is_wsl("/no/such/proc"))


class WslPeerTests(unittest.TestCase):
    """A Windows browser arrives through the WSL relay and is missing from /proc/net/tcp."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.makedirs(os.path.join(self.tmp.name, "net"))
        with open(os.path.join(self.tmp.name, "net", "tcp"), "w") as fh:
            fh.write(HEADER)
        self.cfg = dict(DEFAULTS, claude_home=self.tmp.name, port=0)

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, wsl, cfg_value="unset", uid=1000):
        cfg = dict(self.cfg)
        if cfg_value != "unset":
            cfg["allow_wsl_windows_clients"] = cfg_value
        with mock.patch("agentdeck.server.is_wsl", return_value=wsl):
            srv = server.make_server(cfg, allowed_uid=uid, proc_root=self.tmp.name)
        self.addCleanup(srv.server_close)
        return srv

    def with_peer(self, srv, uid):
        with open(os.path.join(self.tmp.name, "net", "tcp"), "w") as fh:
            fh.write(HEADER + tcp_line(1, "0100007F", 50000, srv.server_address[1], uid))

    def test_unknown_peer_allowed_on_wsl_by_default_and_when_true(self):
        for v in ("unset", None, True):
            self.assertTrue(self.make(True, v).verify_request(None, ("127.0.0.1", 50000)), v)

    def test_unknown_peer_refused_when_the_key_is_false(self):
        self.assertFalse(self.make(True, False).verify_request(None, ("127.0.0.1", 50000)))

    def test_unknown_peer_refused_everywhere_that_is_not_wsl(self):
        for v in ("unset", None, True, False):
            self.assertFalse(self.make(False, v).verify_request(None, ("127.0.0.1", 50000)), v)   # the key cannot switch it on

    def test_a_peer_of_another_user_is_refused_even_on_wsl(self):
        srv = self.make(True)
        self.with_peer(srv, 1001)
        self.assertFalse(srv.verify_request(None, ("127.0.0.1", 50000)))

    def test_a_root_owned_peer_is_the_wsl_relay_and_is_allowed_on_wsl(self):
        for v in ("unset", None, True):
            srv = self.make(True, v)
            self.with_peer(srv, 0)
            self.assertTrue(srv.verify_request(None, ("127.0.0.1", 50000)), v)

    def test_a_root_owned_peer_is_refused_off_wsl_whatever_the_key_says(self):
        for v in ("unset", None, True, False):
            srv = self.make(False, v)
            self.with_peer(srv, 0)
            self.assertFalse(srv.verify_request(None, ("127.0.0.1", 50000)), v)

    def test_a_root_owned_peer_is_refused_on_wsl_when_the_key_is_false(self):
        srv = self.make(True, False)
        self.with_peer(srv, 0)
        self.assertFalse(srv.verify_request(None, ("127.0.0.1", 50000)))

    def test_only_root_gets_that_treatment(self):
        srv = self.make(True)
        for uid in (1, 999, 1001, 65534):
            self.with_peer(srv, uid)
            self.assertFalse(srv.verify_request(None, ("127.0.0.1", 50000)), uid)

    def test_a_peer_of_the_same_user_is_still_allowed(self):
        srv = self.make(True)
        self.with_peer(srv, 1000)
        self.assertTrue(srv.verify_request(None, ("127.0.0.1", 50000)))

    def test_a_missing_table_still_refuses_on_wsl(self):
        os.unlink(os.path.join(self.tmp.name, "net", "tcp"))
        srv = self.make(True)
        srv.platform = "linux"
        self.assertFalse(srv.verify_request(None, ("127.0.0.1", 50000)))

    def test_the_startup_notice_is_printed_only_when_it_applies(self):
        import contextlib
        import io
        import types
        from agentdeck import __main__ as cli

        def run(allow):
            class Fake(object):
                allow_unknown_peer = allow

                def __init__(self):
                    # every attribute __main__ reads from the server: read-only keeps this test from writing an
                    # edit-address file into the real data dir
                    self.app = types.SimpleNamespace(port=4321, read_only=True, code="CODE" * 8)

                def serve_forever(self):
                    raise KeyboardInterrupt

                def server_close(self):
                    pass

            out = io.StringIO()
            with tempfile.TemporaryDirectory() as d:
                p = os.path.join(d, "c.json")
                with open(p, "w") as fh:
                    fh.write("{}")
                with mock.patch.object(cli, "make_server", lambda cfg, **kw: Fake()), contextlib.redirect_stdout(out):
                    cli.main(["--config", p])
            return out.getvalue()

        on, off = run(True), run(False)
        self.assertIn("WSL detected", on)
        self.assertIn("allow_wsl_windows_clients", on)
        self.assertEqual(on.count("\n"), off.count("\n") + 1)       # exactly one extra line
        self.assertNotIn("WSL", off)

    def test_the_config_key_is_validated(self):
        from agentdeck import config
        for ok in (None, True, False):
            config._check(dict(DEFAULTS, allow_wsl_windows_clients=ok))
        for bad in (1, 0, "yes", [], {}):
            with self.assertRaises(config.ConfigError, msg=repr(bad)):
                config._check(dict(DEFAULTS, allow_wsl_windows_clients=bad))


class PeerUidTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.makedirs(os.path.join(self.tmp.name, "net"))

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, *lines):
        with open(os.path.join(self.tmp.name, "net", "tcp"), "w") as fh:
            fh.write(HEADER + "".join(lines))

    def test_finds_the_owner_of_the_client_end(self):
        self.write(tcp_line(0, "0100007F", 8805, 50000, 0),        # the server's own accepted socket (uid 0 here)
                   tcp_line(1, "0100007F", 50000, 8805, 1234))      # the client end: local 127.0.0.1:50000 -> 8805
        self.assertEqual(server.peer_uid(("127.0.0.1", 50000), 8805, self.tmp.name), 1234)

    def test_unknown_when_not_listed_or_wrong_server_port(self):
        self.write(tcp_line(0, "0100007F", 50000, 8805, 1234))
        self.assertIsNone(server.peer_uid(("127.0.0.1", 50001), 8805, self.tmp.name))   # other client port
        self.assertIsNone(server.peer_uid(("127.0.0.1", 50000), 9999, self.tmp.name))   # connected to a different server
        self.assertIsNone(server.peer_uid(("127.0.0.2", 50000), 8805, self.tmp.name))   # other local address

    def test_unreadable_or_garbage(self):
        self.assertIsNone(server.peer_uid(("127.0.0.1", 1), 2, os.path.join(self.tmp.name, "missing")))
        self.write("garbage line\n", "\n", "1: x y\n")
        self.assertIsNone(server.peer_uid(("127.0.0.1", 1), 2, self.tmp.name))
        self.assertIsNone(server.peer_uid(("not an ip", 1), 2, self.tmp.name))

    def test_uses_the_uid_column(self):
        self.write(tcp_line(1, "0100007F", 50000, 8805, 4321))
        self.assertEqual(server.peer_uid(("127.0.0.1", 50000), 8805, self.tmp.name), 4321)


class VerifyRequestTests(unittest.TestCase):
    """The decision itself, against a hand-written proc file."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.makedirs(os.path.join(self.tmp.name, "net"))
        self.cfg = dict(DEFAULTS, claude_home=self.tmp.name, port=0)
        patch = mock.patch("agentdeck.server.is_wsl", return_value=False)   # these tests are about plain Linux
        patch.start()
        self.addCleanup(patch.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, uid, proc=None):
        srv = server.make_server(self.cfg, allowed_uid=uid, proc_root=proc or self.tmp.name)
        self.addCleanup(srv.server_close)
        return srv

    def proc_with(self, srv, uid):
        with open(os.path.join(self.tmp.name, "net", "tcp"), "w") as fh:
            fh.write(HEADER + tcp_line(1, "0100007F", 50000, srv.server_address[1], uid))

    def test_same_user_allowed_other_user_refused(self):
        srv = self.make(1000)
        self.proc_with(srv, 1000)
        self.assertTrue(srv.verify_request(None, ("127.0.0.1", 50000)))
        self.proc_with(srv, 1001)
        self.assertFalse(srv.verify_request(None, ("127.0.0.1", 50000)))

    def test_unknown_owner_is_refused(self):
        srv = self.make(1000)
        self.proc_with(srv, 1000)
        self.assertFalse(srv.verify_request(None, ("127.0.0.1", 50999)))  # not in the table: fail closed

    def test_no_proc_table_is_refused_on_linux_and_skipped_elsewhere(self):
        srv = self.make(1000, proc=os.path.join(self.tmp.name, "elsewhere"))
        srv.platform = "linux"
        self.assertFalse(srv.verify_request(None, ("127.0.0.1", 50000)))  # cannot check: refuse
        srv.platform = "linux2"
        self.assertFalse(srv.verify_request(None, ("127.0.0.1", 50000)))
        srv.platform = "darwin"  # not Linux: the documented limitation
        self.assertTrue(srv.verify_request(None, ("127.0.0.1", 50000)))


@unittest.skipUnless(HAS_PROC_TCP, "needs /proc/net/tcp (Linux)")
class RealConnectionTests(unittest.TestCase):
    def serve(self, uid):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        h = F.make_home(tmp.name)
        cfg = dict(DEFAULTS, claude_home=h["home"], port=0)
        srv = server.make_server(cfg, sampler=ProcSampler(proc_root=os.path.join(tmp.name, "noproc")), allowed_uid=uid)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close()))
        return srv

    def get(self, srv):
        c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
        c.request("GET", "/api/status", headers={"Host": "127.0.0.1:%d" % srv.server_address[1]})
        try:
            return c.getresponse().status
        finally:
            c.close()

    def test_own_connection_is_served(self):
        self.assertEqual(self.get(self.serve(os.getuid())), 200)

    def test_connection_from_another_user_is_dropped_before_any_http(self):
        srv = self.serve(os.getuid() + 1)
        with self.assertRaises((http.client.RemoteDisconnected, ConnectionError, http.client.BadStatusLine)):
            self.get(srv)


class UnixConnection(http.client.HTTPConnection):
    def __init__(self, path):
        http.client.HTTPConnection.__init__(self, "localhost", timeout=5)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(5)
        self.sock.connect(self.path)


class SocketModeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        h = F.make_home(self.tmp.name)
        self.path = os.path.join(self.tmp.name, "ad.sock")
        self.cfg = dict(DEFAULTS, claude_home=h["home"], socket=self.path)
        self.sampler = ProcSampler(proc_root=os.path.join(self.tmp.name, "noproc"))

    def tearDown(self):
        self.tmp.cleanup()

    def start(self):
        srv = server.make_server(self.cfg, sampler=self.sampler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close()))
        return srv

    def request(self, host="localhost:8765"):
        c = UnixConnection(self.path)
        c.request("GET", "/api/status", headers={"Host": host})
        r = c.getresponse()
        body = r.read()
        c.close()
        return r.status, body

    def test_mode_is_owner_only_whatever_the_umask(self):
        old = os.umask(0)
        try:
            self.start()
        finally:
            os.umask(old)
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)

    def test_serves_with_any_tunnel_port_in_host_but_not_other_names(self):
        self.start()
        st, body = self.request("localhost:51234")  # the port of an ssh -L tunnel is not ours to know
        self.assertEqual(st, 200)
        self.assertIn("version", json.loads(body))
        self.assertEqual(self.request("evil.example.com:51234")[0], 403)
        self.assertEqual(self.request("localhost")[0], 403)  # no port at all

    def test_socket_file_removed_on_close(self):
        srv = server.make_server(self.cfg, sampler=self.sampler)
        self.assertTrue(os.path.exists(self.path))
        srv.server_close()
        self.assertFalse(os.path.exists(self.path))

    def test_never_replaces_a_regular_file(self):
        with open(self.path, "w") as fh:
            fh.write("precious")
        with self.assertRaises(OSError):
            server.make_server(self.cfg, sampler=self.sampler)
        with open(self.path) as fh:
            self.assertEqual(fh.read(), "precious")

    def test_refuses_a_socket_another_process_is_using(self):
        live = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        live.bind(self.path)
        live.listen(5)
        try:
            with self.assertRaises(OSError) as ctx:
                server.make_server(self.cfg, sampler=self.sampler)
            self.assertIn("another process", str(ctx.exception))   # the explicit check, not just a failed bind
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)  # the original listener is untouched
            client.settimeout(5)
            try:
                client.connect(self.path)
                conn, _ = live.accept()
                conn.close()
            finally:
                client.close()
        finally:
            live.close()

    def test_replaces_a_stale_socket(self):
        stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stale.bind(self.path)
        stale.close()  # the file stays, nobody listens
        srv = server.make_server(self.cfg, sampler=self.sampler)
        srv.server_close()


class SocketDirTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        h = F.make_home(self.tmp.name)
        self.dir = os.path.join(self.tmp.name, "sockdir")
        os.mkdir(self.dir, 0o700)
        self.path = os.path.join(self.dir, "ad.sock")
        self.cfg = dict(DEFAULTS, claude_home=h["home"], socket=self.path)
        self.sampler = ProcSampler(proc_root=os.path.join(self.tmp.name, "noproc"))

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_private_directory_is_accepted(self):
        server.make_server(self.cfg, sampler=self.sampler).server_close()

    def test_directory_writable_by_group_or_others_is_refused(self):
        for mode in (0o770, 0o720, 0o707, 0o702, 0o777):
            os.chmod(self.dir, mode)
            with self.assertRaises(OSError, msg=oct(mode)) as ctx:
                server.make_server(self.cfg, sampler=self.sampler)
            self.assertIn("writable", str(ctx.exception))
            self.assertFalse(os.path.exists(self.path), oct(mode))

    def test_directory_owned_by_someone_else_is_refused(self):
        from unittest import mock
        with mock.patch("agentdeck.server.os.getuid", return_value=os.getuid() + 1):
            with self.assertRaises(OSError) as ctx:
                server.make_server(self.cfg, sampler=self.sampler)
        self.assertIn("not owned", str(ctx.exception))
        self.assertFalse(os.path.exists(self.path))

    def test_missing_directory_is_an_error_not_a_crash(self):
        cfg = dict(self.cfg, socket=os.path.join(self.dir, "nodir", "ad.sock"))
        with self.assertRaises(OSError):
            server.make_server(cfg, sampler=self.sampler)


class HostPortNoneTests(unittest.TestCase):
    def test_port_none_accepts_any_port_on_loopback_names_only(self):
        for h in ("localhost:1", "127.0.0.1:65535", "[::1]:22"):
            self.assertTrue(server.host_allowed(h, None), h)
        for h in ("evil.com:1", "localhost", "localhost:x", "", None, "127.0.0.1.evil.com:80"):
            self.assertFalse(server.host_allowed(h, None), repr(h))
        self.assertFalse(server.host_allowed("localhost:1", 2))  # a TCP server still pins the port


if __name__ == "__main__":
    unittest.main()
