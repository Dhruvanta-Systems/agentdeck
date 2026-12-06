"""Entry point: python -m agentdeck [--config FILE] [--port N]."""
import argparse
import os
import signal
import sys
import threading

from agentdeck import __version__, config
from agentdeck.server import make_server

BRAND_LINE = "agentdeck by Dhruvanta Systems \u2014 https://www.dhruvantasystems.com"


def _printable(line):
    """The dash may not exist in a legacy console code page; fall back to a plain hyphen rather than crash."""
    try:
        line.encode(getattr(sys.stdout, "encoding", None) or "ascii")
        return line
    except (UnicodeEncodeError, LookupError):
        return line.replace("\u2014", "-")


def _announce_edit_address(url, data_dir):
    """The one-time edit address goes to a terminal only. If stdout is a pipe or a log file it is written
    to a 0600 file under the data dir instead, and only the file's path is printed."""
    if sys.stdout.isatty():
        print("to edit, open  %s  (a one-time code: it works once; the plain address is a read-only page)" % url, flush=True)
        return
    path = os.path.join(data_dir, "edit-address.txt")
    try:
        os.makedirs(data_dir, 0o700, exist_ok=True)
        os.chmod(data_dir, 0o700)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, (url + "\n").encode("utf-8"))
        finally:
            os.close(fd)
    except OSError as exc:  # never fall back to printing the code where a log could keep it
        print("agentdeck: could not write the edit address (%s); editing is unavailable this run" % exc.__class__.__name__,
              file=sys.stderr, flush=True)
        return
    print("to edit, the one-time address is in %s (mode 0600; it works once)" % path, flush=True)


def _terminate(signum, frame):
    raise SystemExit(128 + signum)  # unwinds through the finally blocks, so cleanup always runs


def main(argv=None):
    ap = argparse.ArgumentParser(prog="agentdeck", description="Local read-only dashboard for Claude Code.")
    ap.add_argument("--config", help="path to a JSON config file")
    ap.add_argument("--port", type=int, help="override the port (default 8765)")
    ap.add_argument("--socket", metavar="PATH", help="listen on a Unix socket (mode 0600) instead of TCP")
    ap.add_argument("--read-only", action="store_true", help="refuse every edit (agent files, routing, layout)")
    ap.add_argument("--demo", action="store_true",
                    help="serve fully synthetic data (nothing is read from your Claude home or config)")
    ap.add_argument("--version", action="version", version=__version__)
    args = ap.parse_args(argv)
    holder = []  # the demo, once created, so the one finally below can always remove it
    old_term = None
    if args.demo and threading.current_thread() is threading.main_thread():
        old_term = signal.signal(signal.SIGTERM, _terminate)
    try:
        return _run(args, holder)
    finally:
        for d in holder:
            d.close()
        if old_term is not None:
            signal.signal(signal.SIGTERM, old_term)


def _run(args, holder):
    demo = None
    try:
        if args.demo:
            from agentdeck import demo as demo_mod  # imported only when asked for
            demo = demo_mod.Demo()
            holder.append(demo)
            cfg = demo.config()
        else:
            cfg = config.load(args.config)
    except config.ConfigError as exc:
        print("agentdeck: %s" % exc, file=sys.stderr)
        return 2
    if args.socket is not None:
        cfg["socket"] = config.expand(args.socket)
    if args.port is not None:
        try:
            cfg["port"] = config.validate_port(args.port)
        except config.ConfigError as exc:
            print("agentdeck: %s" % exc, file=sys.stderr)
            return 2
    if args.read_only:
        cfg["read_only"] = True
    if demo:
        config_path = demo.config_path
    else:
        config_path = os.path.expanduser(args.config) if args.config else config.default_config_path()
    try:
        srv = make_server(cfg, store=demo.store() if demo else None, sampler=demo.sampler() if demo else None,
                          config_path=config_path)
    except OSError as exc:
        print("agentdeck: cannot listen: %s" % exc, file=sys.stderr)
        return 1
    if cfg.get("socket"):
        print("agentdeck %s listening on unix socket %s (mode 0600; Ctrl+C to stop)" % (__version__, cfg["socket"]), flush=True)
    else:
        print("agentdeck %s listening on http://127.0.0.1:%d (Ctrl+C to stop)%s"
              % (__version__, srv.app.port, "  [DEMO: synthetic data]" if demo else ""), flush=True)
    print(_printable(BRAND_LINE), flush=True)
    if srv.app.read_only:
        print("editing is OFF (read-only)", flush=True)
    else:
        if cfg.get("socket"):
            url = "open the dashboard through your tunnel with #code=%s after the address" % srv.app.code
        else:
            url = "http://127.0.0.1:%d/#code=%s" % (srv.app.port, srv.app.code)
        _announce_edit_address(url, cfg["data_dir"])
    if getattr(srv, "allow_unknown_peer", False):
        print("WSL detected: the WSL localhost relay (root-owned, or not in this Linux's socket table) is accepted, so any "
              "Windows process (any Windows user) and any root-owned forwarder on this Linux (for example tailscale serve, "
              "cloudflared, socket proxies, host-network containers) can reach the dashboard; other Linux users are still "
              "refused. Set allow_wsl_windows_clients to false to refuse them.", flush=True)
    warm = getattr(srv.app, "start_warmup", None)
    if warm:
        warm()  # one background pass over the transcripts; the pages show its progress meanwhile
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
