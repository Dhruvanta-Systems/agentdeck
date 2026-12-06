import json
import os
import tempfile
import unittest

from agentdeck import config
from agentdeck.config import DEFAULTS


def cfg(**kw):
    c = dict(DEFAULTS)
    c.update(kw)
    return c


class ExpansionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["ADTEST_HOME"] = "/srv/data"
        self.addCleanup(lambda: os.environ.pop("ADTEST_HOME", None))

    def tearDown(self):
        self.tmp.cleanup()

    def load(self, data):
        p = os.path.join(self.tmp.name, "c.json")
        with open(p, "w") as fh:
            json.dump(data, fh)
        return config.load(p)

    def test_vars_and_tilde_are_expanded_in_every_path_key(self):
        c = self.load({"claude_home": "$ADTEST_HOME/claude", "routing_files": ["${ADTEST_HOME}/CLAUDE.md"],
                       "extra_agent_dirs": ["~/more-agents"], "socket": "$ADTEST_HOME/ad.sock",
                       "boards": [{"title": "T", "path": "$ADTEST_HOME/notes/*.md"}]})
        self.assertEqual(c["claude_home"], "/srv/data/claude")
        self.assertEqual(c["routing_files"], ["/srv/data/CLAUDE.md"])
        self.assertEqual(c["extra_agent_dirs"], [os.path.expanduser("~/more-agents")])
        self.assertEqual(c["socket"], "/srv/data/ad.sock")
        self.assertEqual(c["boards"][0]["path"], "/srv/data/notes/*.md")
        self.assertEqual(c["boards"][0]["title"], "T")

    def test_unset_variable_is_left_as_written(self):
        c = self.load({"claude_home": "$ADTEST_NOT_SET_ANYWHERE/x"})
        self.assertEqual(c["claude_home"], "$ADTEST_NOT_SET_ANYWHERE/x")

    def test_unknown_field_is_an_error(self):
        with self.assertRaises(config.ConfigError):
            self.load({"claude_hom": "/x"})


class NewKeyValidationTests(unittest.TestCase):
    def test_groups(self):
        config._check(cfg(agent_groups={"x": "review"}, agent_group_patterns=[{"pattern": "^a", "group": "bridge"}]))
        for bad in ({"agent_groups": {"x": "nonsense"}}, {"agent_groups": []},
                    {"agent_group_patterns": [{"pattern": "[", "group": "review"}]},
                    {"agent_group_patterns": [{"pattern": "a", "group": "nonsense"}]},
                    {"agent_group_patterns": [{"pattern": "a" * 201, "group": "review"}]},
                    {"agent_group_patterns": [{"pattern": "a"}]},
                    {"agent_group_patterns": [{"pattern": "a", "group": "review", "extra": 1}]}, {"agent_group_patterns": "x"}):
            with self.assertRaises(config.ConfigError, msg=repr(bad)):
                config._check(cfg(**bad))

    def test_file_lists_and_socket(self):
        config._check(cfg(routing_files=["/a/CLAUDE.md"], extra_agent_dirs=["/b"], socket="/tmp/x.sock"))
        for bad in ({"routing_files": [5]}, {"routing_files": [""]}, {"routing_files": "x"}, {"extra_agent_dirs": [None]},
                    {"socket": ""}, {"socket": 5}):
            with self.assertRaises(config.ConfigError, msg=repr(bad)):
                config._check(cfg(**bad))


class OverflowTests(unittest.TestCase):
    """math.isfinite(10**400) raises OverflowError; that must surface as a config error."""
    BIG = 10 ** 400

    def test_budget(self):
        for k in ("usd", "tokens"):
            with self.assertRaises(config.ConfigError):
                config._check(cfg(budget={"period": "day", k: self.BIG}))

    def test_prices(self):
        full = {"input": 1, "output": 1, "cache_read": 1, "cache_write_5m": 1, "cache_write_1h": 1}
        with self.assertRaises(config.ConfigError):
            config._check(cfg(prices={"m": dict(full, output=self.BIG)}))
        with self.assertRaises(config.ConfigError):
            config._check(cfg(prices={"m": dict(full, long=dict(full, input=self.BIG))}))

    def test_huge_but_representable_floats_still_pass_as_numbers(self):
        config._check(cfg(budget={"period": "day", "usd": 1e300}))


if __name__ == "__main__":
    unittest.main()
