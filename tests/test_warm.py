"""The background warm-up: while it runs the data routes answer at once with its progress, it makes exactly one
pass, and the page shows the progress instead of 'Loading...'. The blocking is done with an Event, so none of
this depends on timing."""
import contextlib
import http.client
import io
import json
import os
import tempfile
import threading
import types
import unittest
from unittest import mock

from agentdeck import server
from agentdeck import transcripts as T
from agentdeck.config import DEFAULTS
from agentdeck.procs import ProcSampler
from agentdeck.warm import Warmup
from tests import fixtures as F

STATIC_DIR = server.STATIC_DIR


class WarmServerCase(unittest.TestCase):
    def setUp(self):
        T._CACHE.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.h = F.make_home(self.tmp.name)
        cfg = dict(DEFAULTS)
        cfg.update(claude_home=self.h["home"], port=0, concurrency_cap=4, boards=[])
        self.srv = server.make_server(cfg, sampler=ProcSampler(proc_root=os.path.join(self.tmp.name, "noproc")))
        self.app = self.srv.app
        self.port = self.app.port
        self.t = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.t.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()
        T._CACHE.clear()

    def get(self, path):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", path, headers={"Host": "127.0.0.1:%d" % self.port})
        r = c.getresponse()
        body = r.read()
        c.close()
        return r.status, json.loads(body)

    def hold_warmup(self):
        """Start the warm-up with its first file blocked until the returned event is set."""
        gate, entered = threading.Event(), threading.Event()
        real = T.summarize_file

        def slow(path):
            entered.set()
            gate.wait(20)
            return real(path)
        patcher = mock.patch.object(T, "summarize_file", slow)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(gate.set)
        self.assertTrue(self.app.start_warmup())
        self.assertTrue(entered.wait(10))
        return gate

    def wait_finished(self):
        self.app.warm._thread.join(20)
        self.assertTrue(self.app.warm.finished)


class IndexingStateTests(WarmServerCase):
    def test_data_routes_report_progress_while_the_first_pass_runs(self):
        gate = self.hold_warmup()
        total = len(self.app.store.warm_files())
        self.assertGreater(total, 1)
        for path in ("/api/overview?window=24h", "/api/status", "/api/sessions", "/api/feed?window=24h", "/api/usage",
                     "/api/messages", "/api/graph", "/api/insights", "/api/agents", "/api/routing", "/api/search?q=a",
                     "/api/sessions/sess-1"):
            st, d = self.get(path)
            self.assertEqual(st, 200, path)
            self.assertEqual(d, {"indexing": True, "done": 0, "total": total}, path)
        gate.set()
        self.wait_finished()
        st, d = self.get("/api/overview?window=24h")
        self.assertNotIn("indexing", d)
        self.assertGreater(len(d), 1)                        # the real overview, not a progress note

    def test_routes_that_never_read_transcripts_answer_normally_meanwhile(self):
        self.hold_warmup()
        st, d = self.get("/api/edit/capabilities")
        self.assertEqual(st, 200)
        self.assertNotIn("indexing", d)
        st, d = self.get("/api/boards")
        self.assertNotIn("indexing", d)

    def test_progress_counts_files_read(self):
        seen = []
        real = T.summarize_file

        def counting(path):
            seen.append(self.app.warm.done)
            return real(path)
        with mock.patch.object(T, "summarize_file", counting):
            self.app.start_warmup()
            self.wait_finished()
        self.assertEqual(seen, list(range(len(seen))))       # done goes 0, 1, 2, ... one file at a time
        self.assertEqual(self.app.warm.done, self.app.warm.total)
        self.assertEqual(self.app.warm.state(), {"indexing": False, "done": self.app.warm.total, "total": self.app.warm.total})

    def test_a_server_without_warm_up_answers_straight_away(self):
        st, d = self.get("/api/sessions")
        self.assertNotIn("indexing", d)
        self.assertEqual(len(d["sessions"]), 1)


class OnePassTests(WarmServerCase):
    def test_exactly_one_pass_and_the_thread_ends(self):
        before = T.BYTES_READ
        self.assertTrue(self.app.start_warmup())
        self.wait_finished()
        self.assertFalse(self.app.warm._thread.is_alive())
        covered = sum(os.path.getsize(p) for p in self.app.store.warm_files())
        self.assertEqual(T.BYTES_READ - before, covered)
        self.assertFalse(self.app.start_warmup())             # asking again starts nothing
        self.assertFalse(self.app.warm.start())
        for path in ("/api/overview?window=24h", "/api/sessions", "/api/status", "/api/feed?window=24h"):
            for _ in range(5):
                self.get(path)
        self.assertEqual(T.BYTES_READ - before, covered)      # five polls of each: not one more byte read

    def test_the_whole_working_set_stays_cached_so_polls_read_nothing(self):
        with mock.patch.object(T, "_CACHE_MAX", 2):             # a small cache must be grown to fit the files
            self.app.start_warmup()
            self.wait_finished()
            files = self.app.store.warm_files()
            self.assertEqual(sorted(T._CACHE), sorted(files))
            before = T.BYTES_READ
            self.get("/api/overview?window=24h")
            self.assertEqual(T.BYTES_READ, before)

    def test_a_broken_file_does_not_leave_the_page_waiting_for_ever(self):
        with mock.patch.object(T, "summarize_file", side_effect=RuntimeError("boom")):
            self.app.start_warmup()
            self.wait_finished()
        self.assertFalse(self.app.warm.state()["indexing"])

    def test_the_warm_set_is_every_listed_session_and_its_subagents(self):
        files = self.app.store.warm_files()
        want = [self.h["session"]] + sorted(os.path.join(self.h["sub"], n) for n in os.listdir(self.h["sub"])
                                            if n.startswith("agent-") and n.endswith(".jsonl"))
        self.assertEqual(files, want)

    def test_the_cache_is_made_big_enough_for_the_working_set(self):
        with mock.patch.object(T, "_CACHE_MAX", 2):
            T.reserve(300)
            self.assertEqual(T._CACHE_MAX, 364)
            T.reserve(10 ** 6)
            self.assertEqual(T._CACHE_MAX, T._CACHE_HARD)       # and never without a limit


class StartTests(unittest.TestCase):
    def test_the_command_line_starts_the_warm_up(self):
        from agentdeck import __main__ as cli
        started = []

        class Fake(object):
            allow_unknown_peer = False

            def __init__(self):
                self.app = types.SimpleNamespace(port=4321, read_only=True, code="CODE" * 8,
                                                 start_warmup=lambda: started.append(1))

            def serve_forever(self):
                raise KeyboardInterrupt

            def server_close(self):
                pass

        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "c.json")
            with open(p, "w") as fh:
                fh.write("{}")
            with mock.patch.object(cli, "make_server", lambda cfg, **kw: Fake()), contextlib.redirect_stdout(io.StringIO()):
                cli.main(["--config", p])
        self.assertEqual(started, [1])


class PageTests(unittest.TestCase):
    def read(self, n):
        with open(os.path.join(STATIC_DIR, n), encoding="utf-8") as fh:
            return fh.read()

    def test_the_page_shows_indexing_progress_instead_of_loading(self):
        app = self.read("app.js")
        self.assertIn('j.indexing === true', app)
        self.assertIn('"Indexing your sessions\\u2026 " + p.done + " of " + p.total + " files"', app)
        self.assertIn('el("progress")', app)
        self.assertIn("e.indexing", app)
        self.assertIn("setTimeout(function () { indexTimer = null; route(); }, 1500)", app)     # and asks again

    def test_the_progress_bar_has_no_inline_style(self):
        app = self.read("app.js")
        self.assertNotIn('setAttribute("style"', app)         # the CSP forbids style attributes
        self.assertIn("progress", self.read("style.css"))


if __name__ == "__main__":
    unittest.main()
