"""Synthetic rule and archive tests; these fixtures are never production data."""

import copy
import json
import tempfile
import unittest
from datetime import timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import numpy as np
from fastapi.testclient import TestClient

from backend.main import create_app
from backend.services.cache import Cache
from backend.services.ground_volume_engine import GroundVolumeEngine, arrays, backtest, candidate
from backend.services.oversold_volume import (
    HISTORY_KEY, RULE_VERSION, OversoldVolumeEngine, oversold_candidate,
    oversold_features, read_oversold_snapshot,
)
from test_ground_volume import exchange_days, fixture, moment


def oversold_fixture(days):
    """A complete repeated fall/rebound series with winning and losing exits."""
    stock = fixture(days)
    for i, bar in enumerate(stock["bars"]):
        phase, cycle = i % 80, i // 80
        if phase < 35:
            price = 20.0
        elif phase < 55:
            price = 20.0 - .4 * (phase - 34)
        elif phase < 58:
            price = 12.0 + .1 * (phase - 54)
        else:
            recovery = phase - 58
            if cycle % 2 and recovery < 5:
                price = 12.25 - .05 * recovery
            elif cycle % 2:
                price = 12.05 + (20.0 - 12.05) * (recovery - 4) / 17
            else:
                price = 12.3 + (20.0 - 12.3) * (recovery + 1) / 22
        previous = stock["bars"][i - 1]["close"] if i else 20.0
        volume = 100_000 if 53 <= phase < 58 else 1_000_000
        bar.update(
            open=price, high=price + .05, low=price - .05, close=price,
            volume=volume, amount=price * volume, pct=(price / previous - 1) * 100,
            limit_up=round(previous * 1.1, 2), limit_down=round(previous * .9, 2),
            listed_sessions=i + 180,
        )
    return stock


def publish_fixture(root, days, stock):
    day = days[-1]
    folder = Path(root) / day
    folder.mkdir()
    (folder / "1515.json").write_text(json.dumps({
        "schema_version": 1, "as_of": moment(day).isoformat(), "source": "合成规则验收数据",
        "sessions": days, "universe_size": 1,
    }), encoding="utf-8")
    (folder / "1515.ndjson").write_text(json.dumps(stock) + "\n", encoding="utf-8")


class OversoldRuleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Seven full 80-day cycles plus a current rebound: >=606 calendar rows.
        cls.days = exchange_days(618)
        cls.as_of = moment(cls.days[-1])

    def test_startup_strategy_does_not_masquerade_as_oversold(self):
        startup_days = exchange_days()
        stock = fixture(startup_days)
        as_of = moment(startup_days[-1])
        self.assertIsNotNone(candidate(stock, startup_days, as_of, "15:15")[0])
        self.assertEqual(oversold_candidate(stock, startup_days, as_of, "15:15")[1],
                         "oversold_rules_not_met")

    def test_complete_fall_rebound_produces_signal_and_reproducible_mature_metrics(self):
        stock = oversold_fixture(self.days)
        f = oversold_features(arrays(stock["bars"], self.days, self.as_of))
        self.assertTrue(f["signal"][-1])
        self.assertTrue(f["history_complete"][-1])
        self.assertLessEqual(f["return20"][-1], -15)
        self.assertGreaterEqual(f["drawdown60"][-1], 25)
        self.assertLessEqual(f["percentile"][-1], 10)
        self.assertLessEqual(f["volume_ratio"][-1], .45)
        self.assertTrue(15 <= f["rsi"][-1] <= 30)
        row, reason = oversold_candidate(stock, self.days, self.as_of, "15:15")
        self.assertIsNone(reason)
        self.assertEqual(row["history"]["horizons"]["5"]["samples"], 6)
        self.assertEqual(row["history"]["horizons"]["5"]["win_rate"], 50)
        self.assertGreater(row["payoff_ratio"], 0)
        self.assertIn("10", row["history"]["horizons"])
        self.assertEqual(row["history"]["horizons"]["10"]["samples"], 6)
        self.assertEqual(row["history"]["covered_days"], 485)
        self.assertEqual(row["score"], round(row["history"]["horizons"]["5"]["mean_return"], 8))
        self.assertEqual((row, reason), oversold_candidate(copy.deepcopy(stock), self.days, self.as_of, "15:15"))
        json.dumps(row, allow_nan=False)

    def test_missing_or_invalid_prior_120_session_never_qualifies(self):
        for field in ("missing_bar", "volume", "close", "adj_factor", "quote_at"):
            with self.subTest(field=field):
                stock = oversold_fixture(self.days)
                if field == "missing_bar":
                    stock["bars"].pop(-100)
                else:
                    stock["bars"][-100][field] = None
                self.assertEqual(oversold_candidate(stock, self.days, self.as_of, "15:15")[1],
                                 "insufficient_120d_history")

    def test_future_historical_quote_cannot_supply_120_day_coverage(self):
        stock = oversold_fixture(self.days)
        stock["bars"][-100]["quote_at"] = "2099-01-01T15:00:00+08:00"
        self.assertEqual(oversold_candidate(stock, self.days, self.as_of, "15:15")[1],
                         "insufficient_120d_history")

    def test_later_prices_do_not_change_an_earlier_signal(self):
        stock = oversold_fixture(self.days)
        baseline = oversold_features(arrays(stock["bars"], self.days, self.as_of))
        signal_day = 217
        self.assertTrue(baseline["signal"][signal_day])
        changed = copy.deepcopy(stock)
        for bar in changed["bars"][signal_day + 1:]:
            bar.update(open=8.0, high=8.05, low=7.95, close=8.0, volume=9_000_000)
        updated = oversold_features(arrays(changed["bars"], self.days, self.as_of))
        for key in ("signal", "return10", "return20", "drawdown60", "rsi", "percentile"):
            np.testing.assert_allclose(baseline[key][:signal_day + 1], updated[key][:signal_day + 1],
                                       equal_nan=True, err_msg=key)

    def test_current_signal_without_mature_t5_samples_stays_unranked(self):
        stock = oversold_fixture(self.days)
        for bar in stock["bars"][:-1]:
            bar["risk_warning"] = True
        self.assertEqual(oversold_candidate(stock, self.days, self.as_of, "15:15")[1], "no_mature_t5")

    def test_risk_flags_and_a_new_low_reject_a_well_formed_signal(self):
        for field, value in (("risk_warning", True), ("suspended", True),
                             ("deducted_profit", [-1, -2]), ("unlock_float_pct_30d", 5),
                             ("listed_sessions", 119), ("main_net", -10_000), ("low", 11.8)):
            with self.subTest(field=field):
                stock = oversold_fixture(self.days)
                stock["bars"][-1][field] = value
                self.assertEqual(oversold_candidate(stock, self.days, self.as_of, "15:15")[1],
                                 "oversold_rules_not_met")

    def test_entry_session_rechecks_known_risk_but_does_not_block_exits(self):
        stock = oversold_fixture(self.days)
        baseline = oversold_features(arrays(stock["bars"], self.days, self.as_of))
        self.assertTrue(baseline["signal"][137])
        original_count = backtest(baseline)["horizons"]["5"]["samples"]
        for risk in (True, None):
            with self.subTest(risk_warning=risk):
                changed = copy.deepcopy(stock)
                changed["bars"][138]["risk_warning"] = risk
                f = oversold_features(arrays(changed["bars"], self.days, self.as_of))
                self.assertTrue(f["signal"][137])
                self.assertFalse(f["can_buy"][138])
                self.assertTrue(f["can_sell"][138])
                self.assertEqual(backtest(f)["horizons"]["5"]["samples"], original_count - 1)
        for risk in (True, None):
            with self.subTest(exit_risk_warning=risk):
                changed = copy.deepcopy(stock)
                changed["bars"][142]["risk_warning"] = risk
                f = oversold_features(arrays(changed["bars"], self.days, self.as_of))
                self.assertTrue(f["can_sell"][142])
                self.assertEqual(backtest(f)["horizons"]["5"]["samples"], original_count)

    def test_support_and_returns_use_economically_equivalent_adjusted_prices(self):
        stock = oversold_fixture(self.days)
        original, _ = oversold_candidate(stock, self.days, self.as_of, "15:15")
        changed = copy.deepcopy(stock)
        # The previous low is in this prefix; raw prices now use a different
        # source basis while price * factor remains economically identical.
        for bar in changed["bars"][:-3]:
            for key in ("open", "high", "low", "close", "limit_up", "limit_down"):
                bar[key] /= 2
            bar["adj_factor"] *= 2
        updated, reason = oversold_candidate(changed, self.days, self.as_of, "15:15")
        self.assertIsNone(reason)
        for key in ("support", "return_10d", "return_20d", "drawdown_60d", "rsi6", "mean_return", "max_drawdown"):
            self.assertAlmostEqual(original[key], updated[key], msg=key)
        self.assertEqual(original["history"], updated["history"])

    def test_intraday_snapshot_cannot_be_a_close_confirmation(self):
        stock = oversold_fixture(self.days)
        self.assertEqual(oversold_candidate(stock, self.days, self.as_of, "14:45")[1],
                         "stale_or_missing_quote")
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaisesRegex(ValueError, "completed daily bar"):
                read_oversold_snapshot(root, self.days[-1], "14:45", self.as_of)

    def test_snapshot_preserves_rule_identity_and_reproduces_same_result(self):
        with tempfile.TemporaryDirectory() as root:
            publish_fixture(root, self.days, oversold_fixture(self.days))
            result = read_oversold_snapshot(root, self.days[-1], "15:15", self.as_of)
            self.assertEqual(result["profile"], "oversold")
            self.assertEqual(result["rule_version"], RULE_VERSION)
            self.assertEqual(result["return_basis"], "gross_before_costs")
            self.assertEqual(result["ranking"], "t5_mean_return_desc")
            self.assertEqual(len(result["items"]), 1)
            self.assertEqual(result["items"][0]["rank"], 1)
            self.assertEqual(result, read_oversold_snapshot(root, self.days[-1], "15:15", self.as_of))


class OversoldArchiveTests(unittest.IsolatedAsyncioTestCase):
    async def test_utc_and_shanghai_capture_the_same_close(self):
        days = exchange_days(618)
        at = moment(days[-1])
        utc = at.astimezone(timezone.utc)
        self.assertEqual(utc.strftime("%H:%M"), "07:15")
        results = []
        with tempfile.TemporaryDirectory() as root:
            publish_fixture(root, days, oversold_fixture(days))
            for current in (at, utc):
                cache = Cache(":memory:")
                market = SimpleNamespace(cache=cache, clock=AsyncMock(return_value={"latest_day": days[-1], "phase": "closed"}))
                try:
                    engine = OversoldVolumeEngine(market, root)
                    await engine.tick(current)
                    market.clock.assert_awaited_once()
                    packet = engine.results(current)
                    self.assertEqual(packet["status"], "ready")
                    results.append(packet["result"])
                finally:
                    await cache.close()
        self.assertEqual(results[0], results[1])

    async def test_close_only_capture_does_not_replace_startup_archive(self):
        days = exchange_days(618)
        day, at = days[-1], moment(days[-1])
        cache = Cache(":memory:")
        market = SimpleNamespace(cache=cache, clock=AsyncMock(return_value={"latest_day": day, "phase": "closed"}))
        original = GroundVolumeEngine(market, "test-only", loader=lambda *_: {
            "day": day, "slot": "15:15", "as_of": at.isoformat(), "items": [], "profile": "startup",
        })
        try:
            with tempfile.TemporaryDirectory() as root:
                publish_fixture(root, days, oversold_fixture(days))
                engine = OversoldVolumeEngine(market, root)
                await engine.tick(moment(day, "14:45:30"))
                market.clock.assert_not_awaited()
                self.assertEqual(cache.history(HISTORY_KEY + ":15:15"), [])
                await original.tick(at)
                await engine.tick(at)
                self.assertEqual(original.results(at, "latest")["result"]["profile"], "startup")
                self.assertEqual(engine.results(at)["result"]["profile"], "oversold")
                self.assertEqual(engine.results(at)["scheduled_slots"], ["15:15"])
                restarted = OversoldVolumeEngine(market, "/unread-test-only-path")
                await restarted.tick(at)
                self.assertEqual(restarted.results(at)["result"], engine.results(at)["result"])
        finally:
            await cache.close()


class OversoldEndpointTests(unittest.TestCase):
    def test_missing_input_and_demo_have_explicit_empty_states(self):
        app = create_app(database=":memory:", access="local", ground_volume_root="",
                         transport=httpx.MockTransport(lambda _req: httpx.Response(503)))
        with patch.object(GroundVolumeEngine, "loop", new_callable=AsyncMock), \
             TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
            url = "/api/strategy/oversold-volume"
            packet = client.get(url).json()
            self.assertEqual(packet["data"]["status"], "not_configured")
            self.assertIsNone(packet["data"]["result"])
            self.assertIsNone(packet["market_time"])
            self.assertFalse(packet["cached"])
            self.assertEqual(packet["data"]["scheduled_slots"], ["15:15"])
            demo = client.get(url + "?mode=demo").json()
            self.assertEqual(demo["data"]["status"], "live_only")
            self.assertIsNone(demo["data"]["result"])
            self.assertEqual(client.get(url + "?slot=14:45").status_code, 422)
            self.assertEqual(client.get(url + "?slot=09:30").status_code, 422)

    def test_live_archive_cannot_leak_into_demo_or_startup_endpoint(self):
        days = exchange_days(618)
        at = moment(days[-1])
        with tempfile.TemporaryDirectory() as root:
            publish_fixture(root, days, oversold_fixture(days))
            app = create_app(database=":memory:", access="local", ground_volume_root=root,
                             transport=httpx.MockTransport(lambda _req: httpx.Response(503)))
            with patch.object(GroundVolumeEngine, "loop", new_callable=AsyncMock), \
                 TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
                with patch.object(app.state.market, "clock", AsyncMock(return_value={"phase": "closed", "latest_day": days[-1]})):
                    client.portal.call(app.state.oversold_volume.tick, at)
                url = "/api/strategy/oversold-volume"
                with patch("backend.main.now", return_value=at):
                    response = client.get(url + "?slot=15:15")
                    self.assertEqual(response.status_code, 200)
                    packet = response.json()
                    self.assertEqual(packet["data"]["status"], "ready")
                    self.assertTrue(packet["cached"])
                    self.assertEqual(packet["market_time"], at.isoformat())
                    self.assertEqual(packet["data"]["result"]["profile"], "oversold")
                    self.assertEqual(len(packet["data"]["result"]["items"]), 1)
                    self.assertIn("10", packet["data"]["result"]["items"][0]["history"]["horizons"])
                    self.assertIsNone(client.get(url + "?mode=demo").json()["data"]["result"])
                    self.assertIsNone(client.get("/api/strategy/ground-volume-top20?slot=15:15").json()["data"]["result"])
                self.assertNotIn(client.post(url).status_code, (200, 201, 204))


if __name__ == "__main__":
    unittest.main()
