import os
import subprocess
import sys
import tempfile
import unittest

from agentdeck import routing as R, safeio
from agentdeck.config import DEFAULTS
from agentdeck.store import Store, parse_agent_file

HAS_FIFO = hasattr(os, "mkfifo")
AGENT = "---\nname: from-fifo\ndescription: should never be read\n---\n"


class ReadTextTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, name, text):
        p = os.path.join(self.dir, name)
        with open(p, "w") as fh:
            fh.write(text)
        return p

    def test_regular_file_is_read_up_to_the_limit(self):
        p = self.write("a.md", "x" * 100)
        self.assertEqual(safeio.read_text(p, 10), "x" * 10)
        self.assertEqual(safeio.read_text(p, 1000), "x" * 100)

    def test_invalid_utf8_is_replaced_not_fatal(self):
        p = os.path.join(self.dir, "b.md")
        with open(p, "wb") as fh:
            fh.write(b"ok \xff\xfe end")
        self.assertIn("ok", safeio.read_text(p, 100))

    def test_missing_and_directory_are_none(self):
        self.assertIsNone(safeio.read_text(os.path.join(self.dir, "nope"), 10))
        self.assertIsNone(safeio.read_text(self.dir, 10))

    def test_symlink_to_a_regular_file_still_works(self):
        real = self.write("real.md", "hello")
        link = os.path.join(self.dir, "link.md")
        os.symlink(real, link)
        self.assertEqual(safeio.read_text(link, 10), "hello")

    @unittest.skipUnless(HAS_FIFO, "needs os.mkfifo")
    def test_a_fifo_is_not_read_even_when_it_has_data(self):
        fifo = os.path.join(self.dir, "f.md")
        os.mkfifo(fifo)
        writer = os.open(fifo, os.O_RDWR)  # keeps the FIFO open and lets us put content in it
        self.addCleanup(os.close, writer)
        os.write(writer, AGENT.encode())
        self.assertIsNone(safeio.read_text(fifo, 1000))   # an unchecked read would return the text
        self.assertIsNone(parse_agent_file(fifo))

    @unittest.skipUnless(os.path.exists("/dev/zero"), "needs /dev/zero")
    def test_a_device_is_refused_not_read(self):
        # /dev/zero never blocks and never ends: an unchecked read returns 100 NUL bytes, so this
        # tells a refused read (None) from one that went through (the FIFO cases above cannot:
        # a non-blocking read on a FIFO ends in EAGAIN or EOF, which also looks like None).
        self.assertIsNone(safeio.read_text("/dev/zero", 100))
        link = os.path.join(self.dir, "zero.md")
        os.symlink("/dev/zero", link)
        self.assertIsNone(safeio.read_text(link, 100))
        self.assertIsNone(parse_agent_file(link))

    @unittest.skipUnless(HAS_FIFO, "needs os.mkfifo")
    def test_a_fifo_with_no_writer_does_not_hang(self):
        fifo = os.path.join(self.dir, "g.md")
        os.mkfifo(fifo)
        link = os.path.join(self.dir, "agent.md")
        os.symlink(fifo, link)  # an agent file that is a symlink to a FIFO
        code = ("from agentdeck.store import parse_agent_file;import sys;"
                "sys.exit(0 if parse_agent_file(sys.argv[1]) is None else 3)")
        try:
            p = subprocess.run([sys.executable, "-c", code, link], env=dict(os.environ, PYTHONPATH=os.getcwd()),
                               timeout=15, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except subprocess.TimeoutExpired:
            self.fail("reading an agent file that is a FIFO blocked")
        self.assertEqual(p.returncode, 0, p.stderr)

    @unittest.skipUnless(HAS_FIFO, "needs os.mkfifo")
    def test_catalogue_skips_special_files_and_keeps_real_ones(self):
        home = os.path.join(self.dir, "home")
        agents = os.path.join(home, "agents")
        os.makedirs(agents)
        with open(os.path.join(agents, "real.md"), "w") as fh:
            fh.write("---\nname: real\ndescription: ok\n---\n")
        fifo = os.path.join(self.dir, "pipe")
        os.mkfifo(fifo)
        writer = os.open(fifo, os.O_RDWR)
        self.addCleanup(os.close, writer)
        os.write(writer, AGENT.encode())
        os.symlink(fifo, os.path.join(agents, "pipe.md"))
        names = [a["name"] for a in Store(dict(DEFAULTS, claude_home=home)).catalogue()]
        self.assertEqual(names, ["real"])

    @unittest.skipUnless(HAS_FIFO, "needs os.mkfifo")
    def test_routing_file_that_is_a_fifo_is_reported_unreadable(self):
        fifo = os.path.join(self.dir, "CLAUDE.md")
        os.mkfifo(fifo)
        writer = os.open(fifo, os.O_RDWR)
        self.addCleanup(os.close, writer)
        os.write(writer, b"- work -> `a`\n")
        routes, files = R.load({"routing_files": [fifo]})
        self.assertEqual((routes, files), ([], [{"file": "CLAUDE.md", "ok": False}]))


if __name__ == "__main__":
    unittest.main()
