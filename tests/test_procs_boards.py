import os
import tempfile
import unittest

from agentdeck import boards as B
from agentdeck.config import DEFAULTS
from agentdeck.procs import CLK_TCK, PAGE, ProcSampler, parse_stat


def fake_proc(root, pid, comm, ticks, rss_pages, cwd):
    d = os.path.join(root, str(pid))
    os.makedirs(d)
    with open(os.path.join(d, "comm"), "w") as fh:
        fh.write(comm + "\n")
    # fields after ")" : state ppid ... utime is the 12th, stime the 13th (index 11, 12)
    rest = ["S"] + ["0"] * 10 + [str(ticks), "0"] + ["0"] * 20
    with open(os.path.join(d, "stat"), "w") as fh:
        fh.write("%d (%s) %s\n" % (pid, comm, " ".join(rest)))
    with open(os.path.join(d, "statm"), "w") as fh:
        fh.write("1 %d 0 0 0 0 0\n" % rss_pages)
    os.symlink(cwd, os.path.join(d, "cwd"))


class ProcTests(unittest.TestCase):
    def test_parse_stat_handles_parens_in_comm(self):
        line = "5 (we ird) x) S " + " ".join(["0"] * 10 + ["7", "3"] + ["0"] * 20)
        self.assertEqual(parse_stat(line), 10)

    def test_only_claude_processes_with_cpu_and_rss(self):
        with tempfile.TemporaryDirectory() as root:
            fake_proc(root, 101, "claude", 100, 50, "/work/example")
            fake_proc(root, 102, "bash", 5, 5, "/tmp")
            t = [0.0]
            s = ProcSampler(proc_root=root, clock=lambda: t[0])
            first = s.sample()
            self.assertEqual([p["pid"] for p in first], [101])
            self.assertIsNone(first[0]["cpuPercent"])
            self.assertEqual(first[0]["rssBytes"], 50 * PAGE)
            self.assertEqual(first[0]["cwd"], "/work/example")
            # 2 s later the process has used CLK_TCK ticks = 1 s of CPU -> 50 %
            with open(os.path.join(root, "101", "stat"), "w") as fh:
                rest = ["S"] + ["0"] * 10 + [str(100 + CLK_TCK), "0"] + ["0"] * 20
                fh.write("101 (claude) %s\n" % " ".join(rest))
            t[0] = 2.0
            self.assertEqual(s.sample()[0]["cpuPercent"], 50.0)

    def test_missing_proc_root(self):
        s = ProcSampler(proc_root="/definitely/not/here")
        self.assertFalse(s.supported())
        self.assertEqual(s.sample(), [])


class BoardTests(unittest.TestCase):
    def test_glob_extension_filter_and_index_bounds(self):
        with tempfile.TemporaryDirectory() as d:
            for n in ("a.md", "b.md", "c.bin"):
                with open(os.path.join(d, n), "w") as fh:
                    fh.write("# " + n)
            cfg = dict(DEFAULTS, boards=[{"title": "T", "path": os.path.join(d, "*")}])
            titles = [b["title"] for b in B.board_summaries(cfg)]
            self.assertEqual(titles, ["T / a.md", "T / b.md"])
            self.assertEqual(B.read_board(cfg, 1)["text"], "# b.md")
            self.assertIsNone(B.read_board(cfg, 2))
            self.assertIsNone(B.read_board(cfg, -1))
            self.assertIsNone(B.read_board(cfg, "0"))

    def test_missing_file_gives_no_board(self):
        cfg = dict(DEFAULTS, boards=[{"path": "/no/such/file.md"}])
        self.assertEqual(B.board_summaries(cfg), [])


if __name__ == "__main__":
    unittest.main()
