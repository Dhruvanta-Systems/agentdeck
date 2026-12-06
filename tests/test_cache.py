import os
import tempfile
import unittest
from unittest import mock

from agentdeck import transcripts as T


class SummaryCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        T._CACHE.clear()
        self.paths = []
        for i in range(5):
            p = os.path.join(self.tmp.name, "s%d.jsonl" % i)
            with open(p, "w") as fh:
                fh.write('{"type":"user","timestamp":"2030-01-01T00:00:0%d.000Z","message":{"role":"user","content":"hi %d"}}\n' % (i, i))
            self.paths.append(p)

    def tearDown(self):
        T._CACHE.clear()
        self.tmp.cleanup()

    def test_full_cache_evicts_only_the_oldest(self):
        with mock.patch.object(T, "_CACHE_MAX", 3):
            first = [T.summarize_file(p) for p in self.paths]
            self.assertEqual(len(T._CACHE), 3)                      # bounded, and not emptied
            self.assertEqual(sorted(T._CACHE), sorted(self.paths[2:]))  # the three newest survive
            self.assertIs(T.summarize_file(self.paths[4]), first[4])    # still a cache hit
            self.assertIsNot(T.summarize_file(self.paths[0]), first[0])  # evicted: parsed again

    def test_changed_file_is_reparsed_not_stale(self):
        a = T.summarize_file(self.paths[0])
        with open(self.paths[0], "a") as fh:
            fh.write('{"type":"user","timestamp":"2030-01-01T00:09:00.000Z","message":{"role":"user","content":"more"}}\n')
        b = T.summarize_file(self.paths[0])
        self.assertIsNot(a, b)
        self.assertEqual(len(T._CACHE), 1)  # same path replaced, not duplicated


if __name__ == "__main__":
    unittest.main()
