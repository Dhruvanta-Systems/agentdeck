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


class EditConfigTests(unittest.TestCase):
    def test_defaults_are_safe(self):
        self.assertIs(DEFAULTS["read_only"], False)                    # editing on by default, with a kill switch
        self.assertEqual(DEFAULTS["data_dir"], "~/.agentdeck")
        self.assertEqual(DEFAULTS["graph_layout"], {"pins": {}, "hidden": []})
        config._check(cfg())

    def test_read_only_must_be_a_real_boolean(self):
        config._check(cfg(read_only=True))
        for bad in (1, 0, "true", None, [], {}):
            with self.assertRaises(config.ConfigError, msg=repr(bad)):
                config._check(cfg(read_only=bad))

    def test_data_dir(self):
        for bad in ("", None, 5, []):
            with self.assertRaises(config.ConfigError, msg=repr(bad)):
                config._check(cfg(data_dir=bad))

    def test_graph_layout_shapes(self):
        config._check(cfg(graph_layout={"pins": {"a": {"x": 1, "y": 2.5}}, "hidden": ["b"]}))
        nan, inf = float("nan"), float("inf")
        for bad in ([], "x", {"pins": []}, {"hidden": "a"}, {"extra": 1}, {"pins": {"a": {"x": 1}}},
                    {"pins": {"a": {"x": True, "y": 1}}}, {"pins": {"a": {"x": nan, "y": 1}}}, {"pins": {"a": {"x": inf, "y": 1}}},
                    {"pins": {"a": {"x": 10 ** 400, "y": 1}}}, {"pins": {5: {"x": 1, "y": 1}}}, {"hidden": [5]}, {"pins": {"a": 5}}):
            with self.assertRaises(config.ConfigError, msg=repr(bad)[:50]):
                config._check(cfg(graph_layout=bad))

    def test_data_dir_is_expanded(self):
        with tempfile.TemporaryDirectory() as d:
            os.environ["ADTEST_DATA"] = "/srv/ad"
            self.addCleanup(lambda: os.environ.pop("ADTEST_DATA", None))
            p = os.path.join(d, "c.json")
            with open(p, "w") as fh:
                json.dump({"data_dir": "$ADTEST_DATA/state"}, fh)
            self.assertEqual(config.load(p)["data_dir"], "/srv/ad/state")

    def test_a_saved_layout_loads_back(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "c.json")
            with open(p, "w") as fh:
                json.dump({"graph_layout": {"pins": {"a": {"x": 1.0, "y": 2.0}}, "hidden": ["b"]}, "agent_groups": {"a": "review"}}, fh)
            c = config.load(p)
            self.assertEqual(c["graph_layout"]["hidden"], ["b"])
            self.assertEqual(c["agent_groups"], {"a": "review"})


if __name__ == "__main__":
    unittest.main()
