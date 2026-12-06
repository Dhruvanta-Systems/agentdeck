"""A growing transcript is read once, then only the bytes added since. Every case here compares what was read
(T.BYTES_READ) and what the summary says against numbers worked out by hand, never against the parser."""
import json
import os
import tempfile
import unittest

from agentdeck import transcripts as T
from tests import fixtures as F


def line(rec):
    return (json.dumps(rec) + "\n").encode("utf-8")


def u(i):
    return F.user("hello %d" % i, ts="2030-01-01T00:00:%02d.000Z" % i)


def asst(mid, i, blocks=None, **usage):
    return F.assistant(blocks or [{"type": "text", "text": "t%d" % i}], mid, "2030-01-01T00:01:%02d.000Z" % i,
                       usage=usage or {"input_tokens": 100})


class IncrementalCase(unittest.TestCase):
    def setUp(self):
        T._CACHE.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "s.jsonl")

    def tearDown(self):
        T._CACHE.clear()
        self.tmp.cleanup()

    def write(self, recs, mode="wb"):
        data = b"".join(r if isinstance(r, bytes) else line(r) for r in recs)
        with open(self.path, mode) as fh:
            fh.write(data)
        return len(data)

    def read_delta(self):
        before = T.BYTES_READ
        s = T.summarize_file(self.path)
        return s, T.BYTES_READ - before


class AppendTests(IncrementalCase):
    def test_only_the_appended_bytes_are_read(self):
        first = self.write([u(1), asst("m1", 1), asst("m2", 2)])
        s, d = self.read_delta()
        self.assertEqual(d, first)
        added = self.write([u(3), asst("m3", 3)], "ab")
        s2, d2 = self.read_delta()
        self.assertEqual(d2, added)                      # not first + added
        self.assertEqual(s2["tokens"]["input"], 300)

    def test_an_unchanged_file_reads_nothing(self):
        self.write([u(1), asst("m1", 1)])
        self.read_delta()
        for _ in range(5):
            s, d = self.read_delta()
            self.assertEqual(d, 0)

    def test_a_touched_file_reads_nothing_but_its_age_moves(self):
        self.write([u(1), asst("m1", 1)])
        s, _ = self.read_delta()
        os.utime(self.path, (s["mtime"] + 500, s["mtime"] + 500))
        s2, d = self.read_delta()
        self.assertEqual(d, 0)
        self.assertAlmostEqual(s2["mtime"], s["mtime"] + 500, places=3)
        self.assertEqual(s2["tokens"], s["tokens"])

    def test_a_streamed_message_split_across_the_boundary_is_counted_once(self):
        self.write([u(1), asst("m1", 1, input_tokens=100), asst("m2", 2, input_tokens=7)])
        self.read_delta()
        # the same message m1 is written AGAIN after the boundary (a late block of the same streamed message)
        self.write([asst("m1", 3, input_tokens=100), asst("m3", 4, input_tokens=50)], "ab")
        s, _ = self.read_delta()
        self.assertEqual(s["tokens"]["input"], 100 + 7 + 50)
        buckets = sum(row[0] for rows in s["usage"].values() for row in rows.values())
        self.assertEqual(buckets, 157)                   # the 5-minute buckets agree with the totals

    def test_a_replaced_write_that_changes_the_total_takes_the_old_one_out(self):
        self.write([asst("m1", 1, input_tokens=10, output_tokens=1)])
        self.read_delta()
        self.write([asst("m1", 2, input_tokens=40, output_tokens=5)], "ab")      # cumulative usage grew
        s, _ = self.read_delta()
        self.assertEqual((s["tokens"]["input"], s["tokens"]["output"]), (40, 5))
        self.assertEqual(sum(r[5] for rows in s["usage"].values() for r in rows.values()), 1)   # one message

    def test_a_history_replayed_far_from_its_first_write_is_not_added_twice(self):
        many = [asst("m%d" % i, i % 50, input_tokens=10) for i in range(T.USAGE_WINDOW + 8)]
        self.write([u(1)] + many)
        s, _ = self.read_delta()
        total = 10 * len(many)
        self.assertEqual(s["tokens"]["input"], total)
        # a resumed session replays its early messages (same ids) after much newer ones, in a later append
        self.write([asst("m%d" % i, 9, input_tokens=10) for i in range(5)], "ab")
        s2, _ = self.read_delta()
        self.assertEqual(s2["tokens"]["input"], total)
        self.assertEqual(sum(r[5] for rows in s2["usage"].values() for r in rows.values()), len(many))

    def test_a_replay_inside_one_read_is_not_added_twice_either(self):
        many = [asst("m%d" % i, i % 50, input_tokens=10) for i in range(T.USAGE_WINDOW + 8)]
        self.write([u(1)] + many + [asst("m%d" % i, 9, input_tokens=10) for i in range(5)])
        s, _ = self.read_delta()
        self.assertEqual(s["tokens"]["input"], 10 * len(many))

    def test_a_tool_call_answered_after_the_boundary_is_closed(self):
        ask = F.tool_use("q1", "AskUserQuestion", {"question": "which?"})
        bash = F.tool_use("b1", "Bash", {"command": "make"})
        self.write([u(1), asst("m1", 1, [ask, bash])])
        s, _ = self.read_delta()
        self.assertEqual(s["waiting"]["tool"], "AskUserQuestion")
        self.assertEqual(sorted(s["open_tools"]), ["b1", "q1"])
        self.write([F.tool_result("q1", "blue"), F.tool_result("b1", "boom", is_error=True)], "ab")
        s2, _ = self.read_delta()
        self.assertIsNone(s2["waiting"])
        self.assertEqual(s2["open_tools"], {})
        self.assertEqual(s2["error_count"], 1)
        self.assertTrue([f for f in s2["feed"] if f["tool"] == "Bash"][0]["error"])

    def test_spawns_and_results_span_the_boundary(self):
        spawn = F.tool_use("tu-A", "Agent", {"description": "do A", "subagent_type": "worker-a", "prompt": "x"})
        self.write([u(1), asst("m1", 1, [spawn])])
        self.read_delta()
        self.write([F.tool_result("tu-A", "launched", agent_id="aaa")], "ab")
        s, _ = self.read_delta()
        self.assertEqual([x["toolUseId"] for x in s["spawns"]], ["tu-A"])
        self.assertEqual(s["spawn_results"], {"tu-A": "aaa"})

    def test_the_incremental_summary_equals_a_fresh_one(self):
        recs = [u(1), asst("m1", 1, [F.tool_use("t1", "Bash", {"command": "ls"})], input_tokens=5),
                F.tool_result("t1", "ok"), asst("m1", 2, input_tokens=5), asst("m2", 3, input_tokens=9),
                {"type": "ai-title", "aiTitle": "A title"}, u(4)]
        self.write(recs[:3])
        self.read_delta()
        self.write(recs[3:], "ab")
        inc, _ = self.read_delta()
        T._CACHE.clear()
        fresh = T.summarize_file(self.path)
        for k in ("tokens", "usage", "tool_calls", "tools", "feed", "messages", "errors", "spawns", "spawn_results",
                  "open_tools", "waiting", "last_event", "last_action", "first_ts", "last_ts", "title", "error_count",
                  "first_prompt", "cwd", "model", "last_prompt"):
            self.assertEqual(inc[k], fresh[k], k)

    def test_the_summary_a_reader_holds_does_not_change_under_it(self):
        self.write([u(1), asst("m1", 1, [F.tool_use("t1", "Bash", {"command": "ls"})])])
        before, _ = self.read_delta()
        calls, tokens = before["tool_calls"], dict(before["tokens"])
        self.write([asst("m2", 2, [F.tool_use("t2", "Bash", {"command": "pwd"})])], "ab")
        after, _ = self.read_delta()
        self.assertIsNot(before, after)
        self.assertEqual((before["tool_calls"], before["tokens"]), (calls, tokens))
        self.assertEqual(after["tool_calls"], calls + 1)

    def test_state_kept_between_reads_stays_small(self):
        recs = []
        for i in range(400):
            recs.append(asst("m%d" % i, i % 50, [F.tool_use("t%d" % i, "Bash", {"command": "x"})]))
            recs.append(F.tool_result("t%d" % i, "ok"))
        self.write(recs)
        T.summarize_file(self.path)
        cont = T._CACHE[self.path][2]
        self.assertEqual(cont.feed_by_id, {})            # every call was answered
        self.assertEqual(cont.open_tools, {})
        self.assertLessEqual(len(cont.window), T.USAGE_WINDOW)


class PartialLineTests(IncrementalCase):
    def test_a_half_written_last_line_waits_for_the_rest(self):
        self.write([u(1)])
        self.read_delta()
        full = line(asst("m1", 2, input_tokens=100))
        with open(self.path, "ab") as fh:
            fh.write(full[:40])
        s, _ = self.read_delta()
        self.assertEqual(s["tokens"]["input"], 0)         # not counted, and nothing broke
        with open(self.path, "ab") as fh:
            fh.write(full[40:])
        s2, _ = self.read_delta()
        self.assertEqual(s2["tokens"]["input"], 100)
        s3, d3 = self.read_delta()
        self.assertEqual(d3, 0)

    def test_a_complete_last_line_without_a_newline_is_taken(self):
        self.write([u(1), json.dumps(asst("m1", 2, input_tokens=100)).encode()])      # no trailing newline
        s, _ = self.read_delta()
        self.assertEqual(s["tokens"]["input"], 100)
        with open(self.path, "ab") as fh:
            fh.write(b"\n")
        s2, d = self.read_delta()
        self.assertEqual(s2["tokens"]["input"], 100)       # not counted twice

    def test_a_complete_broken_line_is_skipped_once(self):
        self.write([u(1), b"this is not json\n", asst("m1", 2, input_tokens=100)])
        s, d = self.read_delta()
        self.assertEqual(s["tokens"]["input"], 100)
        self.assertEqual(self.read_delta()[1], 0)


class ResetTests(IncrementalCase):
    def test_a_truncated_file_starts_again_from_byte_zero(self):
        self.write([u(1), asst("m1", 1, input_tokens=100), asst("m2", 2, input_tokens=100)])
        self.read_delta()
        new = self.write([u(1), asst("m9", 2, input_tokens=7)])      # same inode, shorter
        s, d = self.read_delta()
        self.assertEqual(d, new)
        self.assertEqual(s["tokens"]["input"], 7)

    def test_a_rotated_file_with_the_same_start_is_read_in_full(self):
        head = [u(1), asst("m1", 1, input_tokens=100)]
        self.write(head)
        self.read_delta()
        tmp = self.path + ".new"
        data = b"".join(line(r) for r in head + [asst("m2", 2, input_tokens=1)] * 3)      # same first bytes, longer
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.replace(tmp, self.path)                         # a different inode now
        s, d = self.read_delta()
        self.assertEqual(d, len(data))
        self.assertEqual(s["tokens"]["input"], 101)

    def test_a_file_rewritten_in_place_with_another_start_is_read_in_full(self):
        self.write([u(1), asst("m1", 1, input_tokens=100)])
        self.read_delta()
        new = self.write([F.user("a completely different first record", ts="2030-02-02T00:00:00.000Z"),
                          asst("m7", 5, input_tokens=3), asst("m8", 6, input_tokens=4), asst("m9", 7, input_tokens=5)])
        s, d = self.read_delta()
        self.assertEqual(d, new)                           # same inode, longer, different head
        self.assertEqual(s["tokens"]["input"], 12)

    def test_a_vanished_file_gives_none(self):
        self.write([u(1)])
        self.read_delta()
        os.unlink(self.path)
        self.assertIsNone(T.summarize_file(self.path))


class SingleFlightTests(IncrementalCase):
    def test_callers_asking_for_one_new_file_at_once_share_one_parse(self):
        import threading
        import time
        from unittest import mock
        self.write([u(1), asst("m1", 1)])
        calls, gate = [], threading.Barrier(8)
        real = T._records

        def slow(path, cont):
            calls.append(path)
            time.sleep(0.15)                                # long enough for every other caller to arrive
            return real(path, cont)
        got = []

        def one():
            gate.wait(10)
            got.append(T.summarize_file(self.path))
        with mock.patch.object(T, "_records", slow):
            threads = [threading.Thread(target=one) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(30)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(got), 8)
        self.assertTrue(all(g is got[0] for g in got))      # and all of them hold the same summary


if __name__ == "__main__":
    unittest.main()
