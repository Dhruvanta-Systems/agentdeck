"""Cold start on a big history: 300 transcripts of 2 MB, generated here at run time (nothing is committed).
It checks the shape of the cost, not a machine's speed: the first read happens ONCE however many requests arrive,
the page gets an answer at once while it runs, a warm request is quick, and later polls read nothing.
Set AGENTDECK_SKIP_PERF=1 to skip it on a small machine."""
import http.client
import json
import os
import shutil
import tempfile
import threading
import time
import unittest

from agentdeck import server
from agentdeck import transcripts as T
from agentdeck.config import DEFAULTS
from agentdeck.procs import ProcSampler
from tests import fixtures as F

FILES = 300
FILE_BYTES = 2 * 1024 * 1024
CONCURRENT = 10
INDEXING_ANSWER_SECONDS = 0.2
WARM_ANSWER_SECONDS = 0.2


def make_lines(n):
    """Hand-written records in the documented shapes, unique ids so nothing is folded away."""
    pad = "x" * 900
    for i in range(n):
        yield json.dumps({"type": "assistant", "timestamp": F.iso(100000 - i), "cwd": "/work/perf",
                          "message": {"id": "m%d" % i, "role": "assistant", "model": "model-x", "stop_reason": None,
                                      "usage": {"input_tokens": 3, "output_tokens": 2},
                                      "content": [F.tool_use("t%d" % i, "Bash", {"command": "echo %d" % i}),
                                                  {"type": "text", "text": pad}]}}) + "\n"
        yield json.dumps(F.tool_result("t%d" % i, pad, ts=F.iso(99999 - i))) + "\n"


def write_big(path, nbytes):
    written = 0
    with open(path, "w", encoding="utf-8") as fh:
        for ln in make_lines(10 ** 6):
            fh.write(ln)
            written += len(ln)
            if written >= nbytes:
                break


@unittest.skipIf(os.environ.get("AGENTDECK_SKIP_PERF") == "1", "AGENTDECK_SKIP_PERF=1")
class ColdStartTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="agentdeck-perf-")
        cls.home = os.path.join(cls.tmp, "claude")
        proj = os.path.join(cls.home, "projects", "-work-perf")
        os.makedirs(proj)
        first = os.path.join(proj, "s000.jsonl")
        write_big(first, FILE_BYTES)
        for i in range(1, FILES):          # the rest are copies: the cost being tested is reading, not generating
            shutil.copyfile(first, os.path.join(proj, "s%03d.jsonl" % i))
        now = time.time()
        for i in range(FILES):
            p = os.path.join(proj, "s%03d.jsonl" % i)
            os.utime(p, (now - 1000 + i, now - 1000 + i))      # distinct ages: a stable newest-first order
        cls.proj = proj

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        T._CACHE.clear()
        cfg = dict(DEFAULTS)
        cfg.update(claude_home=self.home, port=0, concurrency_cap=4, boards=[])
        self.srv = server.make_server(cfg, sampler=ProcSampler(proc_root=os.path.join(self.tmp, "noproc")))
        self.app = self.srv.app
        self.port = self.app.port
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.covered = sum(os.path.getsize(p) for p in self.app.store.warm_files())
        self.assertGreater(self.covered, 100 * FILE_BYTES)       # the dataset really is big

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        T._CACHE.clear()

    def get(self, path):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=120)
        t0 = time.monotonic()
        c.request("GET", path, headers={"Host": "127.0.0.1:%d" % self.port})
        r = c.getresponse()
        body = r.read()
        dt = time.monotonic() - t0
        c.close()
        return r.status, json.loads(body), dt

    def test_the_first_read_happens_once_under_concurrent_requests(self):
        before = T.BYTES_READ
        results = []

        def one():
            results.append(self.get("/api/overview?window=24h"))
        threads = [threading.Thread(target=one) for _ in range(CONCURRENT)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(300)
        self.assertEqual(len(results), CONCURRENT)
        self.assertTrue(all(st == 200 and "indexing" not in d for st, d, _ in results))
        self.assertEqual(T.BYTES_READ - before, self.covered)    # every byte once, not ten times

    def test_the_page_gets_the_indexing_state_at_once_then_the_real_data_and_nothing_is_read_twice(self):
        before = T.BYTES_READ
        self.assertTrue(self.app.start_warmup())
        st, d, dt = self.get("/api/overview?window=24h")
        self.assertEqual(st, 200)
        self.assertLess(dt, INDEXING_ANSWER_SECONDS)
        self.assertTrue(d.get("indexing") is True and isinstance(d["done"], int) and isinstance(d["total"], int), d)
        self.assertLessEqual(d["done"], d["total"])
        deadline = time.monotonic() + 240
        while True:
            st, d, _ = self.get("/api/status")
            if not d.get("indexing"):
                break
            self.assertLess(time.monotonic(), deadline, "the first pass never finished")
            time.sleep(0.2)
        self.assertEqual(T.BYTES_READ - before, self.covered)    # one pass over exactly the files the pages use
        self.app.warm._thread.join(10)
        self.assertFalse(self.app.warm._thread.is_alive())

        times = []
        for _ in range(3):
            st, d, dt = self.get("/api/overview?window=24h")
            self.assertEqual(st, 200)
            self.assertNotIn("indexing", d)
            times.append(dt)
        self.assertLess(min(times), WARM_ANSWER_SECONDS, times)  # a warm request is quick (best of three)

        done = T.BYTES_READ
        for _ in range(5):                                      # five rounds of what the page polls
            for path in ("/api/overview?window=24h", "/api/feed?window=24h&limit=100", "/api/status",
                         "/api/sessions?headless=0"):
                self.assertEqual(self.get(path)[0], 200)
        self.assertEqual(T.BYTES_READ, done)                    # unchanged data: not one byte read

        newest = os.path.join(self.proj, "s%03d.jsonl" % (FILES - 1))
        extra = "".join(make_lines(3))
        with open(newest, "a", encoding="utf-8") as fh:
            fh.write(extra)
        self.assertEqual(self.get("/api/overview?window=24h")[0], 200)
        self.assertEqual(T.BYTES_READ - done, len(extra.encode("utf-8")))   # only what was added


if __name__ == "__main__":
    unittest.main()
