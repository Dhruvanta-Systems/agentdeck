import tempfile
import unittest

from agentdeck import config, overview as O, pricing as P
from agentdeck.config import DEFAULTS
from agentdeck.store import Store
from tests import fixtures as F


def cfg_for(home, **kw):
    c = dict(DEFAULTS)
    c.update(claude_home=home, port=0, prices=F.USAGE_PRICES, context_windows={"test-model": 2000})
    c.update(kw)
    return c


class UsageCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.home = F.make_usage_home(cls.tmp.name)["home"]

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def store(self, **kw):
        return Store(cfg_for(self.home, **kw), clock=lambda: F.NOW)

    def usage(self, window="24h", **kw):
        return O.usage_view(self.store(**kw), window)


class TokenAndCostTests(UsageCase):
    def test_tokens_count_each_message_id_once(self):
        t = self.usage()["totals"]["tokens"]
        # a1 appears twice in the transcript but is one message: 1000/2000/10000/4000 once.
        self.assertEqual(t["input"], 151800)      # 1000 + 500 + 100 + 200 + 150000 (a5 is outside the window)
        self.assertEqual(t["output"], 3900)       # 2000 + 500 + 100 + 300 + 1000
        self.assertEqual(t["cacheRead"], 10000)
        self.assertEqual(t["cacheWrite"], 4000)
        self.assertEqual(t["total"], 169700)

    def test_cost_counts_each_message_id_once_and_uses_the_right_tier(self):
        u = self.usage()
        # test-model: a1 19250 + a2 3000 + b1 1700 micro-dollars = 0.02395 ; tier-model long prices: 1.52
        self.assertAlmostEqual(u["totals"]["costUsd"], 1.54395, places=6)
        by = {m["name"]: m for m in u["byModel"]}
        self.assertAlmostEqual(by["test-model"]["costUsd"], 0.02395, places=6)
        self.assertAlmostEqual(by["tier-model"]["costUsd"], 1.52, places=6)

    def test_cache_write_tiers_are_priced_separately(self):
        # a1 alone: 1000*1 + 2000*5 + 10000*0.1 + 1000*1.25 (5m) + 3000*2 (1h) = 19250 micro-dollars
        self.assertAlmostEqual(P.cost(P.table(F.USAGE_PRICES), "test-model", [1000, 2000, 10000, 1000, 3000, 1]),
                               0.01925, places=9)

    def test_unknown_model_is_unpriced_never_guessed(self):
        u = self.usage()
        by = {m["name"]: m for m in u["byModel"]}
        self.assertIsNone(by["mystery-model"]["costUsd"])
        self.assertEqual(by["mystery-model"]["tokens"]["total"], 200)  # tokens still counted
        self.assertEqual(u["unknownModels"], ["mystery-model"])
        self.assertTrue(u["totals"]["partial"])
        self.assertNotIn("<synthetic>", [m["name"] for m in u["byModel"]])
        self.assertIsNone(P.cost(P.table({}), "mystery-model", [1, 1, 1, 1, 1, 1]))

    def test_ranked_by_cost_unpriced_last(self):
        names = [m["name"] for m in self.usage()["byModel"]]
        self.assertEqual(names, ["tier-model", "test-model", "mystery-model"])

    def test_estimate_label_and_price_provenance(self):
        u = self.usage()
        self.assertIs(u["estimate"], True)
        self.assertEqual(u["pricesAsOf"], "2026-12-06")
        self.assertIn("pricing", u["priceSource"])

    def test_previous_window_and_cache_hit_rate(self):
        u = self.usage()
        self.assertEqual(u["previous"]["tokens"]["total"], 1000)       # a5, 27.8 h ago
        self.assertAlmostEqual(u["previous"]["costUsd"], 0.001, places=6)
        self.assertEqual(u["cacheHitRate"], 6.0)                       # 10000 / (151800 + 10000 + 4000)

    def test_breakdowns(self):
        u = self.usage()
        agents = {a["name"]: a for a in u["byAgent"]}
        self.assertAlmostEqual(agents["worker-u"]["costUsd"], 1.5217, places=6)   # b1 + c1
        self.assertAlmostEqual(agents["session"]["costUsd"], 0.02225, places=6)   # a1 + a2 (a3 unpriced)
        self.assertEqual(len(u["bySession"]), 1)
        self.assertEqual(u["bySession"][0]["id"], "u1")
        self.assertAlmostEqual(u["bySession"][0]["costUsd"], 1.54395, places=6)
        self.assertEqual([p["id"] for p in u["byProject"]], ["-work-usage"])

    def test_burn_chart_sums_to_the_window_total(self):
        u = self.usage()
        self.assertEqual(len(u["burn"]), 24)
        self.assertEqual(sum(b["tokens"] for b in u["burn"]), 169700)

    def test_context_fill_uses_latest_message(self):
        f = self.usage()["contextFill"]
        self.assertEqual(len(f), 1)
        self.assertEqual((f[0]["sessionId"], f[0]["model"], f[0]["promptTokens"], f[0]["window"], f[0]["pct"]),
                         ("u1", "test-model", 500, 2000, 25.0))

    def test_context_window_unknown_is_not_guessed(self):
        f = self.usage(context_windows={})["contextFill"]
        self.assertIsNone(f[0]["window"])
        self.assertIsNone(f[0]["pct"])

    def test_run_totals_in_overview_table(self):
        runs = {r["id"]: r for r in O.overview(self.store(), "24h")["recentRuns"]}
        self.assertEqual(runs["u1/w1"]["tokens"], 200 + 300 + 150000 + 1000)
        self.assertAlmostEqual(runs["u1/w1"]["costUsd"], 1.5217, places=6)
        self.assertTrue(runs["u1"]["costPartial"])

    def test_overview_kpis_carry_usage_with_trend_inputs(self):
        k = O.overview(self.store(), "24h")["usage"]
        self.assertEqual((k["tokens"], k["prevTokens"]), (169700, 1000))
        self.assertTrue(k["estimate"])


class SeededPriceTests(unittest.TestCase):
    """Defaults pinned to the public price page as read on 2026-12-06 (written by hand from it)."""

    def test_seeded_prices(self):
        d = P.DEFAULT_PRICES
        self.assertEqual(d["claude-opus-5-5"], {"input": 4, "output": 20, "cache_read": 0.20, "cache_write_5m": 5, "cache_write_1h": 8})
        self.assertEqual(d["claude-opus-5"]["output"], 25)
        self.assertEqual(d["claude-sonnet-5-5"]["cache_read"], 0.10)
        self.assertEqual(d["claude-haiku-5-5"]["long"]["input"], 0.50)
        self.assertEqual(d["claude-haiku-5-5"]["input"], 0.10)

    def test_matching_is_exact_never_by_prefix(self):
        p = P.table({})
        self.assertIsNotNone(P.price_for(p, "claude-opus-5-5"))
        for bad in ("claude-opus-5-5-20260101", "claude-opus-5-5x", "claude-opus", "claude-opus-4-8", ""):
            self.assertIsNone(P.price_for(p, bad), bad)

    def test_config_overrides_defaults(self):
        mine = {"claude-opus-5-5": {"input": 1, "output": 1, "cache_read": 1, "cache_write_5m": 1, "cache_write_1h": 1}}
        self.assertEqual(P.price_for(P.table(mine), "claude-opus-5-5")["input"], 1)


class BudgetTests(UsageCase):
    def test_budget_crossed_in_usd_raises_attention(self):
        d = O.overview(self.store(budget={"period": "day", "usd": 1.0}), "24h")
        b = d["budget"]
        self.assertTrue(b["crossed"] and b["partial"] and b["estimate"])
        self.assertEqual(b["gauges"][0]["pct"], 154.4)
        self.assertEqual(d["attention"][0]["id"], "budget:day")

    def test_budget_not_crossed(self):
        d = O.overview(self.store(budget={"period": "day", "usd": 10.0}), "24h")
        self.assertFalse(d["budget"]["crossed"])
        self.assertEqual(d["budget"]["gauges"][0]["pct"], 15.4)
        self.assertNotIn("budget:day", [a["id"] for a in d["attention"]])

    def test_token_budget(self):
        d = O.overview(self.store(budget={"period": "day", "tokens": 100000}), "24h")
        self.assertTrue(d["budget"]["crossed"])
        self.assertEqual(d["budget"]["gauges"][0]["used"], 169700)

    def test_week_budget_includes_older_usage(self):
        d = O.overview(self.store(budget={"period": "week", "tokens": 1000000}), "24h")
        self.assertEqual(d["budget"]["gauges"][0]["used"], 170700)  # adds a5 from 27.8 h ago

    def test_no_budget_means_no_gauge(self):
        self.assertIsNone(O.overview(self.store(), "24h")["budget"])


class UsageConfigTests(unittest.TestCase):
    def cfg(self, **kw):
        c = dict(DEFAULTS)
        c.update(kw)
        return c

    def test_bad_prices_refused(self):
        good = {"m": {"input": 1, "output": 1, "cache_read": 1, "cache_write_5m": 1, "cache_write_1h": 1}}
        config._check(self.cfg(prices=good))
        bad = [{"m": {"input": 1}}, {"m": {"input": -1, "output": 1, "cache_read": 1, "cache_write_5m": 1, "cache_write_1h": 1}},
               {"m": {"input": "1", "output": 1, "cache_read": 1, "cache_write_5m": 1, "cache_write_1h": 1}},
               {"m": {"bogus": 1, "input": 1, "output": 1, "cache_read": 1, "cache_write_5m": 1, "cache_write_1h": 1}},
               {"m": 5}, []]
        for b in bad:
            with self.assertRaises(config.ConfigError, msg=repr(b)):
                config._check(self.cfg(prices=b))

    def test_nan_and_infinity_refused(self):
        full = {"input": 1, "output": 1, "cache_read": 1, "cache_write_5m": 1, "cache_write_1h": 1}
        for bad in (float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(config.ConfigError, msg="price %r" % bad):
                config._check(self.cfg(prices={"m": dict(full, input=bad)}))
            with self.assertRaises(config.ConfigError, msg="long price %r" % bad):
                config._check(self.cfg(prices={"m": dict(full, long=dict(full, output=bad))}))
            for k in ("usd", "tokens"):
                with self.assertRaises(config.ConfigError, msg="budget %s %r" % (k, bad)):
                    config._check(self.cfg(budget={"period": "day", k: bad}))
        config._check(self.cfg(budget={"period": "day", "usd": 5.5}))  # control: finite floats still pass

    def test_bad_budget_refused(self):
        config._check(self.cfg(budget={"period": "week", "usd": 5}))
        for b in ({"period": "month", "usd": 5}, {"period": "day"}, {"period": "day", "usd": 0},
                  {"period": "day", "usd": True}, {"period": "day", "usd": 1, "extra": 1}, "x"):
            with self.assertRaises(config.ConfigError, msg=repr(b)):
                config._check(self.cfg(budget=b))

    def test_bad_context_windows_refused(self):
        config._check(self.cfg(context_windows={"m": 1000}))
        for w in ({"m": 0}, {"m": "1000"}, {"m": True}):
            with self.assertRaises(config.ConfigError):
                config._check(self.cfg(context_windows=w))


if __name__ == "__main__":
    unittest.main()
