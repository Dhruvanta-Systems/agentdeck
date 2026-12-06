"""HTTP server: loopback only, GET/HEAD only, Host-header checked, fixed static whitelist."""
import hmac
import json
import os
import re
import secrets
import socket
import socketserver
import stat
import struct
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from . import __version__
from . import boards as B
from . import overview as O
from . import search as S
from . import transcripts as T
from . import writes as W
from .config import default_config_path
from .procs import ProcSampler
from .store import Store
from .warm import Warmup

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
STATIC = {  # URL path -> (file, content type). Nothing else is ever served from disk.
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/graph.js": ("graph.js", "application/javascript; charset=utf-8"),
    "/edit.js": ("edit.js", "application/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/brand.js": ("brand.js", "application/javascript; charset=utf-8"),
    # The only images: Dhruvanta Systems' own symbol and icon, shipped inside the package (never fetched).
    "/dhruvanta-symbol.svg": ("dhruvanta-symbol.svg", "image/svg+xml"),
    "/dhruvanta-favicon.svg": ("dhruvanta-favicon.svg", "image/svg+xml"),
}
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
       "img-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
LOOPBACK_NAMES = ("127.0.0.1", "localhost", "[::1]")
TOKEN_HEADER = "X-AgentDeck-Token"
MAX_POST = 300000  # bytes of JSON accepted by any write request
# Routes that read transcripts: while the first read (the warm-up) is running they answer with its progress.
INDEXED_ROUTES = ("status", "sessions", "usage", "overview", "feed", "messages", "graph", "insights", "routing", "agents",
                  "search")
MAX_CODE_FAILS = 10  # wrong one-time codes before the code is locked for good
RUN_ID_LEN = 8  # the first characters of a code name the run that issued it


def host_allowed(header, port, extra=()):
    """DNS-rebinding defence: the Host header must name a loopback address on our port."""
    if not isinstance(header, str) or not header:
        return False
    h = header.strip().lower()
    if h in [e.lower() for e in extra]:
        return True
    name, sep, p = h.rpartition(":")
    if not sep or not re.fullmatch(r"\d{1,5}", p) or (port is not None and int(p) != port):
        return False
    return name in LOOPBACK_NAMES


MSG_KINDS = O.MESSAGE_KINDS
AGENT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._:@/-]{0,79}$")  # agent types as they appear in transcripts


def parse_query(qs, window=False, session=False, headless=False, limit=False, kind=False, agent=False):
    """Validate the browser-supplied query. Returns a dict, or an error string (-> HTTP 400).

    Nothing from the query is ever used as a path: `session` must be a plain id (it is only
    compared with ids found by listing the directory), `window` is a closed whitelist, and
    `limit` is a bounded integer.
    """
    out = {"window": "24h", "session": None, "headless": False, "limit": None, "kind": None, "agent": None}

    for key, vals in qs.items():  # a repeated parameter is ambiguous: refuse it for every key
        if len(vals) != 1:
            return "repeated parameter: " + key

    def one(name):
        v = qs.get(name)
        return None if v is None else v[0]

    if window:
        v = one("window")
        if v is not None:
            if v not in O.WINDOWS:
                return "window must be one of " + ", ".join(O.WINDOWS)
            out["window"] = v
    if session:
        v = one("session")
        if v:
            if not T.safe_id(v):
                return "bad session id"
            out["session"] = v
    if headless:
        v = one("headless")
        if v is not None:
            if v not in ("0", "1"):
                return "headless must be 0 or 1"
            out["headless"] = v == "1"
    if kind:
        v = one("kind")
        if v:
            if v not in MSG_KINDS:
                return "kind must be one of " + ", ".join(MSG_KINDS)
            out["kind"] = v
    if agent:
        v = one("agent")
        if v:
            if not AGENT_NAME.match(v):
                return "bad agent name"
            out["agent"] = v
    if limit:
        v = one("limit")
        if v is not None:
            if not re.fullmatch(r"\d{1,4}", v) or not 1 <= int(v) <= O.MAX_FEED:
                return "limit must be between 1 and %d" % O.MAX_FEED
            out["limit"] = int(v)
    return out


def origin_allowed(origin, host):
    """Same-origin check for writes: the browser's Origin must be exactly http://<the Host we were asked for>."""
    return (isinstance(origin, str) and isinstance(host, str) and bool(host.strip())
            and origin.strip().lower() == "http://" + host.strip().lower())


class Handler(BaseHTTPRequestHandler):
    server_version = "agentdeck/" + __version__
    sys_version = ""

    def log_message(self, fmt, *args):  # no request logging: URLs may contain search terms
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8", head=False):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def _json(self, code, obj, head=False):
        self._send(code, json.dumps(obj).encode("utf-8"), head=head)

    def _handle(self, head):
        app = self.server.app
        if not host_allowed(self.headers.get("Host"), app.port, app.cfg["allowed_hosts"]):
            return self._json(403, {"error": "bad host"}, head)
        url = urlsplit(self.path)
        path = url.path
        if path in STATIC:
            fname, ctype = STATIC[path]
            with open(os.path.join(STATIC_DIR, fname), "rb") as fh:
                return self._send(200, fh.read(), ctype, head)
        if path == "/favicon.ico":  # no icon: answer quietly instead of a 404 in every console
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.send_header("Content-Security-Policy", CSP)
            self.end_headers()
            return
        if not path.startswith("/api/"):
            return self._json(404, {"error": "not found"}, head)
        try:
            code, obj = app.api(path[len("/api/"):], parse_qs(url.query))
        except Exception:  # never leak internals or paths
            code, obj = 500, {"error": "internal error"}
        self._json(code, obj, head)

    def do_POST(self):
        app = self.server.app
        if not host_allowed(self.headers.get("Host"), app.port, app.cfg["allowed_hosts"]):
            return self._json(403, {"error": "bad host"})
        url = urlsplit(self.path)
        if url.query:  # no query string at all: the token never travels in a URL
            return self._json(400, {"error": "no query string allowed"})
        if not url.path.startswith("/api/edit/"):
            return self._json(404, {"error": "not found"})
        if app.read_only:
            return self._json(403, {"error": "editing is switched off (read-only)"})
        action = url.path[len("/api/edit/"):]
        if action != "exchange" and not app.session_ok(self.headers.get(TOKEN_HEADER)):   # the exchange is how a token is obtained
            return self._json(401, {"error": "a valid token is required to edit"})
        if not origin_allowed(self.headers.get("Origin"), self.headers.get("Host")):
            return self._json(403, {"error": "cross-origin request refused"})
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            return self._json(415, {"error": "content type must be application/json"})
        if self.headers.get("Transfer-Encoding"):
            return self._json(400, {"error": "chunked bodies are not accepted"})
        length = self.headers.get("Content-Length")
        if length is None or not re.fullmatch(r"\d{1,9}", length.strip()):
            return self._json(411, {"error": "a Content-Length is required"})
        if int(length) > MAX_POST:
            return self._json(413, {"error": "request body too large"})
        try:
            self.connection.settimeout(15)
            raw = self.rfile.read(int(length))
            obj = json.loads(raw.decode("utf-8"))
        except (OSError, ValueError):
            return self._json(400, {"error": "the body must be valid JSON"})
        if not isinstance(obj, dict):
            return self._json(400, {"error": "the body must be a JSON object"})
        try:
            code, out = app.edit_api(url.path[len("/api/edit/"):], obj)
        except W.EditError as exc:
            code, out = exc.status, dict(exc.extra, error=exc.message)
        except Exception:  # never leak internals or paths
            code, out = 500, {"error": "internal error"}
        self._json(code, out)

    def do_GET(self):
        self._handle(False)

    def do_HEAD(self):
        self._handle(True)

    def _refuse(self):
        self.send_response(405)
        self.send_header("Allow", "GET, HEAD, POST")
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _refuse


class App:
    def __init__(self, cfg, store=None, sampler=None, token=None, read_only=None, config_path=None, code=None):
        self.cfg = cfg
        self.store = store or Store(cfg)
        self.sampler = sampler or ProcSampler()
        self.port = cfg["port"]
        self._lock = threading.Lock()
        # A one-time CODE is what the user is shown (in the URL fragment). It is exchanged once for a
        # session token that lives in the page's memory; the code then dies, so the address kept in
        # history or a file is useless. Nothing here is ever logged or put in a query string.
        # The code starts with a per-run id, so one left in browser history by an OLDER run is recognised and
        # refused without counting as a wrong try (it cannot lock out the real code of this run).
        self.code = code or (secrets.token_hex(RUN_ID_LEN // 2) + secrets.token_urlsafe(24))
        self.run_id = self.code[:RUN_ID_LEN]
        self.code_used = False
        self.code_fails = 0
        self.sessions = set([token]) if token else set()
        self._code_lock = threading.Lock()
        self.read_only = bool(cfg.get("read_only")) if read_only is None else bool(read_only)
        self.editor = W.Editor(self.store, cfg, cfg["data_dir"], config_path or default_config_path())
        self.warm = None  # set by start_warmup()

    def start_warmup(self):
        """Read the transcripts once in the background. Until it ends, the data routes report its progress."""
        if self.warm is None:
            self.warm = Warmup(self.store)
        return self.warm.start()

    def session_ok(self, supplied):
        """Constant-time check of a session token against every token handed out (all are compared)."""
        if not isinstance(supplied, str):
            return False
        sup, ok = supplied.encode("utf-8", "replace"), False
        for t in list(self.sessions):
            if hmac.compare_digest(sup, t.encode("utf-8")):
                ok = True
        return ok

    def exchange(self, supplied):
        """Trade the one-time code for a session token. Single use; too many wrong tries lock it."""
        if not isinstance(supplied, str):
            raise W.EditError(400, "a code is required")
        with self._code_lock:
            if self.code_used or self.code_fails >= MAX_CODE_FAILS:
                raise W.EditError(401, "that code is no longer valid")
            if len(supplied) < RUN_ID_LEN or not hmac.compare_digest(
                    supplied[:RUN_ID_LEN].encode("utf-8", "replace"), self.run_id.encode("utf-8")):
                raise W.EditError(401, "that code is from an earlier run; use the newest address")
            if not hmac.compare_digest(supplied[RUN_ID_LEN:].encode("utf-8", "replace"),
                                       self.code[RUN_ID_LEN:].encode("utf-8")):
                self.code_fails += 1
                raise W.EditError(401, "that code is not valid")
            self.code_used = True
            tok = secrets.token_urlsafe(32)
            self.sessions.add(tok)
            return {"token": tok}

    def edit_api(self, action, obj):
        ed = self.editor
        if action == "exchange":
            return 200, self.exchange(obj.get("code"))
        if action == "load":
            return 200, ed.load(obj.get("target"))
        if action == "targets":
            return 200, ed.listing()
        if action == "preview":
            return 200, ed.preview(obj.get("op"))
        if action == "apply":
            return 200, ed.apply(obj.get("review"))
        return 404, {"error": "not found"}

    def api(self, route, qs):
        parts = [p for p in route.split("/") if p]
        if parts == ["edit", "capabilities"]:
            return 200, {"enabled": not self.read_only, "templates": list(W.TEMPLATES)}
        if self.warm is not None and not self.warm.finished and parts and parts[0] in INDEXED_ROUTES:
            return 200, self.warm.state()
        if parts == ["status"]:
            cap = self.cfg["concurrency_cap"]
            with self._lock:
                procs = self.sampler.sample()
            return 200, {"version": __version__,
                         "gauge": {"enabled": cap is not None, "cap": cap, "live": self.store.live_subagents()},
                         "processes": procs, "procsSupported": self.sampler.supported()}
        if parts == ["sessions"]:
            q = parse_query(qs, headless=True, limit=True)
            if isinstance(q, str):
                return 400, {"error": q}
            return 200, {"sessions": self.store.list_sessions(headless=q["headless"], limit=q["limit"])}
        if parts == ["usage"]:
            q = parse_query(qs, window=True, session=True, headless=True)
            if isinstance(q, str):
                return 400, {"error": q}
            return 200, O.usage_view(self.store, q["window"], q["session"], q["headless"])
        if parts == ["overview"] or parts == ["feed"]:
            q = parse_query(qs, window=True, session=True, headless=True, limit=parts == ["feed"])
            if isinstance(q, str):
                return 400, {"error": q}
            if parts == ["overview"]:
                return 200, O.overview(self.store, q["window"], q["session"], q["headless"])
            return 200, O.feed(self.store, q["window"], q["session"], q["headless"], q["limit"] or 100)
        if parts == ["messages"]:
            q = parse_query(qs, window=True, session=True, headless=True, limit=True, kind=True, agent=True)
            if isinstance(q, str):
                return 400, {"error": q}
            return 200, O.messages(self.store, q["window"], q["session"], q["headless"], q["kind"], q["agent"],
                                   q["limit"] or 100)
        if parts == ["graph"] or parts == ["insights"]:
            q = parse_query(qs, window=True, session=True, headless=True)
            if isinstance(q, str):
                return 400, {"error": q}
            fn = O.graph if parts == ["graph"] else O.insights
            return 200, fn(self.store, q["window"], q["session"], q["headless"])
        if parts == ["routing"]:
            return 200, O.routing_view(self.store, self.editor.line_key)
        if len(parts) == 2 and parts[0] == "sessions":
            t = self.store.session_tree(parts[1])
            return (200, t) if t else (404, {"error": "no such session"})
        if parts == ["agents"]:
            return 200, {"agents": self.store.catalogue()}
        if parts == ["boards"]:
            return 200, {"boards": B.board_summaries(self.cfg)}
        if len(parts) == 2 and parts[0] == "boards" and parts[1].isdigit():
            b = B.read_board(self.cfg, int(parts[1]))
            return (200, b) if b else (404, {"error": "no such board"})
        if parts == ["search"]:
            q = qs.get("q", [""])[0]
            return 200, {"query": q, "results": S.search(self.store, q)}
        return 404, {"error": "not found"}


def peer_uid(client_address, server_port, proc_root="/proc"):
    """Linux: the OS user id that owns the client end of a loopback TCP connection to us, found
    by matching the client's (address, port) in /proc/net/tcp. None if it cannot be found."""
    try:
        ip, port = client_address[0], int(client_address[1])
        local = "%08X:%04X" % (struct.unpack("<I", socket.inet_aton(ip))[0], port)
        remote = "%08X:%04X" % (struct.unpack("<I", socket.inet_aton("127.0.0.1"))[0], server_port)
        with open(os.path.join(proc_root, "net", "tcp"), "r", encoding="ascii", errors="replace") as fh:
            next(fh, None)
            for line in fh:
                f = line.split()
                if len(f) > 7 and f[1].upper() == local and f[2].upper() == remote:
                    return int(f[7])
    except (OSError, ValueError, IndexError, struct.error):
        return None
    return None


IS_WINDOWS = os.name == "nt"


def is_wsl(proc_root="/proc"):
    """True on Windows Subsystem for Linux: the kernel release says "microsoft", or the WSLInterop
    binfmt entry exists."""
    try:
        with open(os.path.join(proc_root, "sys", "kernel", "osrelease"), "r", encoding="ascii", errors="replace") as fh:
            if "microsoft" in fh.read(200).lower():
                return True
    except OSError:
        pass
    return os.path.exists(os.path.join(proc_root, "sys", "fs", "binfmt_misc", "WSLInterop"))


def _prepare_listener(sock):
    """Windows: SO_EXCLUSIVEADDRUSE, because there SO_REUSEADDR would let another process share the port."""
    if IS_WINDOWS and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)


class LoopbackServer(ThreadingHTTPServer):
    """TCP on 127.0.0.1. On Linux a connection from another OS user is dropped before any HTTP is read."""
    # POSIX: SO_REUSEADDR lets a restart bind over TIME_WAIT (it never lets two processes listen on the
    # same port there). Windows: off, and the exclusive flag is set in server_bind instead.
    allow_reuse_address = not IS_WINDOWS
    daemon_threads = True
    # WSL only (see make_server): the localhost relay that carries a Windows browser's connection shows up
    # as a root-owned socket with no process (or as no socket at all), so those two cases are accepted.
    allow_unknown_peer = False
    allowed_uid = None
    proc_root = "/proc"
    platform = sys.platform

    def server_bind(self):
        _prepare_listener(self.socket)
        ThreadingHTTPServer.server_bind(self)

    def verify_request(self, request, client_address):
        if self.allowed_uid is None:
            return True
        if not os.path.exists(os.path.join(self.proc_root, "net", "tcp")):
            # Linux always has this table: if it is missing (hidepid-style sandbox, odd mount) the
            # check cannot be made, so refuse. Only non-Linux platforms skip it (documented).
            return not self.platform.startswith("linux")
        uid = peer_uid(client_address, self.server_address[1], self.proc_root)
        if uid is None:  # not in the table: refused, except a WSL relay client when that is allowed
            return self.allow_unknown_peer
        if uid == 0 and self.allow_unknown_peer:
            # WSL: the localhost relay for Windows is a root-owned forwarder, so uid 0 is accepted. That is a
            # real widening: ANY Windows process (any Windows user) and ANY root-owned forwarder on this
            # Linux (tailscale serve, cloudflared, socket proxies, host-network containers) can now reach
            # the dashboard. Off WSL, uid 0 stays refused (a root proxy there could be forwarding for
            # other users). allow_wsl_windows_clients: false turns this off.
            return True
        return uid == self.allowed_uid  # a peer owned by any other user is refused, always


class UnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """The same handler on a Unix socket created with mode 0600 (owner only)."""
    daemon_threads = True

    def server_bind(self):
        old = os.umask(0o177)  # the socket is created 0600: no window where it is wider
        try:
            socketserver.UnixStreamServer.server_bind(self)
        finally:
            os.umask(old)
        if os.lstat(self.server_address).st_mode & 0o077:  # never serve on a socket others can open
            os.unlink(self.server_address)
            raise OSError("socket %s was not created owner-only" % self.server_address)
        self.server_name, self.server_port = "localhost", 0

    def server_close(self):
        socketserver.UnixStreamServer.server_close(self)
        try:
            os.unlink(self.server_address)
        except OSError:
            pass


def _check_socket_dir(path):
    """The directory that will hold the socket must be ours and closed to others: otherwise
    another user could replace or pre-create the path (and a sticky /tmp is not enough)."""
    parent = os.path.dirname(os.path.abspath(path))
    st = os.stat(parent)
    if st.st_uid != os.getuid():
        raise OSError("%s is not owned by you: choose a socket path in a directory of your own" % parent)
    if st.st_mode & 0o022:
        raise OSError("%s is writable by other users: chmod go-w it or choose another directory" % parent)


def _prepare_socket_path(path):
    """Refuse anything but a stale socket at `path`; never unlink a regular file or a live server."""
    _check_socket_dir(path)
    try:
        st = os.lstat(path)
    except OSError:
        return
    if not stat.S_ISSOCK(st.st_mode):
        raise OSError("%s exists and is not a socket" % path)
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        probe.connect(path)
    except OSError:
        os.unlink(path)  # nobody is listening: a stale socket
        return
    finally:
        probe.close()
    raise OSError("%s is already in use by another process" % path)


def make_server(cfg, store=None, sampler=None, allowed_uid=None, proc_root="/proc", token=None, read_only=None,
                config_path=None, code=None):
    """TCP always binds 127.0.0.1 (there is deliberately no option to bind elsewhere), or, when
    cfg["socket"] is set, a Unix socket with mode 0600."""
    app = App(cfg, store, sampler, token=token, read_only=read_only, config_path=config_path, code=code)
    if cfg.get("socket"):
        _prepare_socket_path(cfg["socket"])
        srv = UnixHTTPServer(cfg["socket"], Handler)
        app.port = None  # the Host header carries the tunnel's port, which we cannot know
    else:
        srv = LoopbackServer(("127.0.0.1", cfg["port"]), Handler)
        srv.allowed_uid = os.getuid() if allowed_uid is None and hasattr(os, "getuid") else allowed_uid
        srv.proc_root = proc_root
        srv.allow_unknown_peer = cfg.get("allow_wsl_windows_clients") is not False and is_wsl()
        app.port = srv.server_address[1]
    srv.app = app
    return srv
