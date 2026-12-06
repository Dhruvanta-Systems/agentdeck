import json
import os
import tempfile
import time
import unittest

from agentdeck import transcripts as T
from agentdeck.config import ConfigError, DEFAULTS, load, validate_port
from agentdeck.search import search
from agentdeck.store import Store, parse_frontmatter
from tests import fixtures as F

NOW = 1900000000.0


def cfg_for(home, **kw):
    c = dict(DEFAULTS)
    c.update(claude_home=home, port=0, **kw)
    return c


class TranscriptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.h = F.make_home(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_tokens_counted_once_per_message_id(self):
        s = T.summarize_file(self.h["session"])
        # m1 once (10+20+100+1000) + m2 (1+2); a naive per-line sum would double m1
        self.assertEqual(T.total_tokens(s), 1130 + 3)

    def test_malformed_line_is_skipped_not_fatal(self):
        s = T.summarize_file(self.h["session"])
        self.assertEqual(s["title"], "Synthetic session")
        self.assertEqual(s["cwd"], "/work/example")

    def test_spawn_relations_recorded(self):
        s = T.summarize_file(self.h["session"])
        self.assertEqual({x["toolUseId"] for x in s["spawns"]}, {"tu-A", "tu-B"})
        self.assertEqual(s["spawn_results"], {"tu-A": "aaa", "tu-B": "bbb"})

    def test_classify(self):
        done = T.summarize_file(os.path.join(self.h["sub"], "agent-ccc.jsonl"))
        err = T.summarize_file(os.path.join(self.h["sub"], "agent-bbb.jsonl"))
        self.assertEqual(T.classify(done, done["mtime"] + 9999, 120), "done")
        self.assertEqual(T.classify(err, err["mtime"] + 5, 120), "running")
        self.assertEqual(T.classify(err, err["mtime"] + 9999, 120), "error")
        self.assertEqual(err["errors"], ["boom: exit 1"])
        self.assertEqual(err["last_action"], "Bash: make test")

    def test_safe_id(self):
        for good in ("abc", "a-b_c.1", "0266f4cf-bb98-4d88"):
            self.assertTrue(T.safe_id(good), good)
        for bad in ("", "..", "../x", "a/b", "a\\b", ".hidden", "a..b", "x\x00", None, 5):
            self.assertFalse(T.safe_id(bad), repr(bad))


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.h = F.make_home(self.tmp.name)
        self.store = Store(cfg_for(self.h["home"], concurrency_cap=3), clock=lambda: NOW)

    def tearDown(self):
        self.tmp.cleanup()

    def _age_all(self, age):
        paths = [self.h["session"]]
        paths += [os.path.join(self.h["sub"], n) for n in os.listdir(self.h["sub"]) if n.endswith(".jsonl")]
        F.set_age(paths, NOW, age)

    def test_tree_shape_and_nesting(self):
        self._age_all(10)
        t = self.store.session_tree("sess-1")["tree"]
        kids = {c["agentType"]: c for c in t["children"]}
        self.assertEqual(set(kids), {"worker-a", "worker-b", "worker-d"})  # orphan d hangs off the root
        self.assertEqual([c["agentType"] for c in kids["worker-a"]["children"]], ["worker-c"])
        self.assertEqual(kids["worker-a"]["children"][0]["status"], "done")
        self.assertEqual(kids["worker-b"]["errors"], ["boom: exit 1"])

    def test_session_status_follows_clock(self):
        self._age_all(10)
        self.assertEqual(self.store.list_sessions()[0]["status"], "live")
        self._age_all(10000)
        row = self.store.list_sessions()[0]
        self.assertEqual(row["status"], "idle")
        self.assertEqual(row["subagents"], 4)
        self.assertEqual(row["title"], "Synthetic session")

    def test_live_subagent_count(self):
        self._age_all(10)
        # a: no end, recent -> running; b: recent -> running; c: finished; d: recent -> running
        self.assertEqual(self.store.live_subagents(), 3)
        self._age_all(10000)
        self.assertEqual(self.store.live_subagents(), 0)

    def test_unknown_or_unsafe_session_ids(self):
        self.assertIsNone(self.store.session_tree("nope"))
        self.assertIsNone(self.store.session_tree("../../etc/passwd"))
        self.assertIsNone(self.store.find_session(".."))

    def test_catalogue(self):
        names = {a["name"]: a for a in self.store.catalogue()}
        self.assertEqual(set(names), {"alpha", "beta"})  # the file with no frontmatter is skipped
        self.assertEqual(names["alpha"]["tools"], ["Read", "Grep"])
        self.assertEqual(names["beta"]["description"], "folded text continues")
        self.assertEqual(names["beta"]["tools"], ["Bash", "Edit"])
        self.assertEqual(names["alpha"]["model"], "sonnet")

    def test_frontmatter_requires_fence(self):
        self.assertEqual(parse_frontmatter("name: x\n"), {})


class SearchCapTests(unittest.TestCase):
    def _home(self, root):
        home = os.path.join(root, "claude")
        proj = os.path.join(home, "projects", "-p")
        os.makedirs(proj)
        filler = "x" * 5000
        with open(os.path.join(proj, "s.jsonl"), "w") as fh:
            fh.write(json.dumps(F.user("start")) + "\n")
            # a big tool result: no plain text, but 5 KB of raw bytes
            fh.write(json.dumps(F.tool_result("t1", filler)) + "\n")
            fh.write(json.dumps(F.user("needle-gamma here")) + "\n")
        return home

    def test_raw_bytes_of_tool_results_count_toward_cap(self):
        with tempfile.TemporaryDirectory() as d:
            home = self._home(d)
            small = Store(cfg_for(home, search_max_bytes_per_file=1000))
            big = Store(cfg_for(home, search_max_bytes_per_file=1000000))
            self.assertEqual(search(big, "needle-gamma")[0]["kind"], "session")  # control: it is findable
            self.assertEqual(search(small, "needle-gamma"), [])


class PortTests(unittest.TestCase):
    def test_port_range(self):
        for ok in (1, 8765, 65535):
            self.assertEqual(validate_port(ok), ok)
        for bad in (0, -1, 65536, 99999, "80", None, True):
            with self.assertRaises(ConfigError, msg=repr(bad)):
                validate_port(bad)


class ConfigTests(unittest.TestCase):
    def test_defaults_when_no_file(self):
        with tempfile.TemporaryDirectory() as d:
            os.environ["AGENTDECK_CONFIG"] = os.path.join(d, "none.json")
            try:
                self.assertIsNone(load()["concurrency_cap"])
            finally:
                del os.environ["AGENTDECK_CONFIG"]

    def test_rejects_bad_values(self):
        with tempfile.TemporaryDirectory() as d:
            for body in ('{"port": "80"}', '{"nope": 1}', '{"concurrency_cap": 0}', '{"boards": [{"title": "x"}]}', "[]", "{"):
                p = os.path.join(d, "c.json")
                with open(p, "w") as fh:
                    fh.write(body)
                with self.assertRaises(ConfigError, msg=body):
                    load(p)
            with self.assertRaises(ConfigError):
                load(os.path.join(d, "missing.json"))


if __name__ == "__main__":
    unittest.main()
