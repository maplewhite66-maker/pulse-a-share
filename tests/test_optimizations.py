import asyncio
import os
import unittest
from datetime import datetime
from unittest.mock import AsyncMock, patch

import httpx
from fastapi.testclient import TestClient

from backend.adapters.live import Live, Unavailable, response
from backend.main import Market, create_app
from backend.services.cache import Cache
from backend.services.clock import SH
from backend.services.global_market import GlobalMarket
from backend.services.monitor import IntradayMonitor
from backend.services.premarket import Premarket, SAMPLE
from backend.services.quotes import QuoteBatcher


class SecurityAndCloudOptimizationTests(unittest.TestCase):
    def test_cloud_rate_limit_rejected_peer_does_not_drain_global_budget(self):
        with patch.dict(os.environ, {
            "PULSE_ALLOWED_HOSTS": "pulse.example.com",
            "PULSE_SCHEDULER": "0",
            "PULSE_MONITOR": "0",
            "PULSE_PAPER_CLOUD": "0",
        }):
            app = create_app(database=":memory:", transport=httpx.MockTransport(lambda _: httpx.Response(503)), access="cloud")
            with TestClient(app, base_url="https://pulse.example.com", client=("198.51.100.1", 50000)) as attacker:
                for _ in range(240):
                    self.assertEqual(attacker.get("/api/config").status_code, 200)
                # Send >700 extra requests while rate-limited; total attempts exceed the 900 global cap.
                for _ in range(700):
                    self.assertEqual(attacker.get("/api/config").status_code, 429)
                victim = TestClient(app, base_url="https://pulse.example.com", client=("198.51.100.2", 50001))
                try:
                    self.assertEqual(victim.get("/api/config").status_code, 200)
                finally:
                    victim.close()

    def test_cloud_immutable_asset_caching_and_host_normalization(self):
        with patch.dict(os.environ, {
            "PULSE_ALLOWED_HOSTS": "",
            "RAILWAY_PUBLIC_DOMAIN": " Pulse.Example.COM ",
            "PULSE_SCHEDULER": "0",
            "PULSE_MONITOR": "0",
            "PULSE_PAPER_CLOUD": "0",
        }):
            app = create_app(database=":memory:", transport=httpx.MockTransport(lambda _: httpx.Response(503)), access="cloud")
            with TestClient(app, base_url="https://pulse.example.com", client=("192.0.2.15", 50000)) as client:
                cfg = client.get("/api/config")
                self.assertEqual(cfg.status_code, 200)
                self.assertEqual(cfg.headers["cache-control"], "no-store")
                self.assertEqual(cfg.headers["cross-origin-resource-policy"], "same-origin")
                self.assertEqual(client.get("/docs/").status_code, 403)
                self.assertEqual(client.get("/openapi.json/").status_code, 403)
                self.assertEqual(client.get("/api/config?mode=DEMO").status_code, 403)
                page = client.get("/")
                self.assertEqual(page.status_code, 200)
                self.assertEqual(page.headers["cache-control"], "no-cache")
                # Find any built fingerprinted asset referenced in index.html
                import re
                match = re.search(r"/assets/[^\"]+\.(?:js|css)", page.text)
                if match:
                    asset = client.get(match.group(0))
                    self.assertEqual(asset.status_code, 200)
                    self.assertEqual(asset.headers["cache-control"], "public, max-age=31536000, immutable")


class BackendReliabilityAndPerformanceTests(unittest.IsolatedAsyncioTestCase):
    async def test_kline_empty_symbol_does_not_cooldown_tencent_hosts(self):
        hosts_called = []

        def upstream(req):
            hosts_called.append(req.url.host)
            code = req.url.params["param"].split(",")[0]
            if code == "sh699999":
                return httpx.Response(200, json={"code": 0, "data": {code: {}}})
            return httpx.Response(200, json={"code": 0, "data": {
                code: {"qfqday": [["2026-11-10", "10", "11", "11.5", "9.8", "500"]]}
            }})

        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as http:
            provider = Live(http)
            with self.assertRaises(Unavailable):
                await provider.kline("sh699999", "day", "qfq", 10)
            self.assertEqual(provider.k_cooldowns, {})
            valid = await provider.kline("sh600519", "day", "qfq", 10)
            self.assertEqual(len(valid["data"]["items"]), 1)
            self.assertEqual(hosts_called[-1], "web.ifzq.gtimg.cn")

    async def test_sectors_leader_code_handles_bse_and_missing_exchange(self):
        payload = {
            "rc": 0,
            "data": {
                "total": 2,
                "diff": [
                    {"f12": "BK1001", "f14": "北交所概念", "f62": 2e8, "f184": 5.0, "f3": 2.0, "f6": 1e9, "f207": "920001", "f208": "0", "f204": "北交龙头"},
                    {"f12": "BK1002", "f14": "白酒", "f62": 1e8, "f184": 3.0, "f3": 1.0, "f6": 1e9, "f207": "600519", "f208": "", "f204": "贵州茅台"},
                ],
            },
        }
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload))) as http:
            result = await Live(http).sectors("industry", "today", "inflow")
        by_code = {item["code"]: item for item in result["data"]["items"]}
        self.assertEqual(by_code["BK1001"]["leader_code"], "bj920001")
        self.assertEqual(by_code["BK1002"]["leader_code"], "sh600519")

    async def test_quote_batcher_unexpected_error_never_strands_pending_futures(self):
        class FlakyProvider:
            calls = 0

            async def quotes(self, codes):
                self.calls += 1
                if self.calls == 1:
                    raise RuntimeError("unexpected transport crash")
                return response([{
                    "code": c, "name": "测试", "price": 10.0, "market_time": "2026-11-10T14:30:00+08:00", "inactive": False,
                } for c in codes], "测试", None)

        batcher = QuoteBatcher(FlakyProvider())
        try:
            with self.assertRaises(Unavailable):
                await asyncio.wait_for(batcher.read(("sh600519",), 8), timeout=2)
            self.assertEqual(batcher.pending, {})
            batcher.failures.clear()
            recovered = await asyncio.wait_for(batcher.read(("sh600519",), 8), timeout=2)
            self.assertEqual(recovered["data"][0]["code"], "sh600519")
        finally:
            await batcher.close()

    async def test_alerts_same_timestamp_never_drop_events_and_prune_prefix_bounds_clients(self):
        market = Market(Cache(":memory:"), object())
        frozen = datetime(2026, 11, 10, 14, 30, 0, tzinfo=SH)
        stamp = frozen.isoformat()
        market.clock = AsyncMock(return_value={"phase": "afternoon", "active": True, "tail": False, "time": stamp, "latest_day": "2026-11-10"})
        market.quotes = AsyncMock(return_value={
            "data": [{
                "code": "sh600519", "name": "贵州茅台", "price": 1500.0, "pct": 5.2,
                "turnover": 8.5, "vol_ratio": 3.4, "market_time": stamp, "is_stale": False,
            }],
            "is_stale": False, "source": "测试", "source_url": None,
        })
        try:
            with patch("backend.main.now", return_value=frozen):
                res = await market.alerts("live", ("sh600519",), "c1", 3.0, 5.0, 1.0, 2.5, "industry")
            events = {item["event"] for item in res["data"]}
            self.assertEqual(events, {"日内涨幅", "换手率", "量比放大"})
            self.assertEqual(len({item["id"] for item in res["data"]}), 3)

            # Verify prefix pruning keeps cloud-monitor intact while bounding dynamic client keys.
            market.cache.record("live:alerts:cloud-monitor", "2026-11-10T10:00:00+08:00", {"id": "cm"})
            for idx in range(5):
                market.cache.record(f"live:alerts:client-{idx}", f"2026-11-10T10:0{idx}:00+08:00", {"id": idx})
            removed = market.cache.prune_prefix("live:alerts:", 2, exclude=("live:alerts:cloud-monitor",))
            self.assertEqual(removed, 4)
            self.assertTrue(market.cache.history("live:alerts:cloud-monitor", 5))
            self.assertTrue(market.cache.history("live:alerts:client-4", 5))
            self.assertEqual(market.cache.history("live:alerts:client-0", 5), [])
        finally:
            await market.close()

    async def test_premarket_none_market_time_and_headline_uri_sanitization(self):
        def upstream(req):
            return httpx.Response(200, json={
                "code": 20000,
                "data": {
                    "items": [
                        {"id": 101, "display_time": int(datetime(2026, 11, 11, 7, 30, tzinfo=SH).timestamp()),
                         "title": "<b>美联储</b> &amp; 美股消息", "uri": "javascript:alert(1)"},
                        {"id": 102, "display_time": int(datetime(2026, 11, 11, 7, 40, tzinfo=SH).timestamp()),
                         "title": "全球原油波动", "uri": "https://wallstreetcn.com/livenews/102"},
                    ],
                },
            })

        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as http:
            market = Market(Cache(":memory:"), Live(http))
            world = type("World", (), {"snapshot": AsyncMock(return_value={"coverage": 0, "total": 15, "rows": [], "stance": "待确认"})})()
            engine = Premarket(market, world)
            try:
                news = await engine.headlines(datetime(2026, 11, 11, 8, 0, tzinfo=SH))
                items = {item["id"]: item for item in news["data"]["items"]}
                self.assertEqual(items["101"]["title"], "美联储 & 美股消息")
                self.assertEqual(items["101"]["url"], "https://wallstreetcn.com/livenews/101")
                self.assertEqual(items["102"]["url"], "https://wallstreetcn.com/livenews/102")

                # Quotes containing market_time=None should not crash report generation.
                async def fake_get(mode, name, ttl, *args, **kwargs):
                    if name == "calendar":
                        return {"data": ["2026-11-10", "2026-11-11"], "is_stale": False, "source_url": "https://www.szse.cn/"}
                    return {"data": None, "is_stale": True, "error": "missing"}

                market.get = AsyncMock(side_effect=fake_get)
                market.quotes = AsyncMock(return_value={
                    "data": [{"code": c, "name": "样本", "price": 10.0, "market_time": None, "is_stale": True} for c in SAMPLE],
                    "is_stale": True,
                })
                market.sectors = AsyncMock(return_value={"data": {"items": []}, "is_stale": True, "error": "missing"})
                report = await engine.generate(datetime(2026, 11, 11, 8, 0, tzinfo=SH))
                self.assertEqual(report["coverage"]["quote_count"], 0)
                self.assertEqual(len(engine.list(1)), 1)
            finally:
                await market.close()

    async def test_global_market_retains_sina_cfd_during_defer_and_stale(self):
        raw_sina = (
            'var hq_str_hf_HG="626.835,,626.700,626.800,627.600,625.700,08:49:14,623.450,626.850,0,5,2,2026-11-11,纽约铜,0";'
        ).encode("gbk")
        fail_sina = False

        def upstream(req):
            if req.url.host == "hq.sinajs.cn":
                if fail_sina:
                    return httpx.Response(503)
                return httpx.Response(200, content=raw_sina)
            return httpx.Response(503)

        cache = Cache(":memory:")
        try:
            async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as http:
                feed = GlobalMarket(cache, http)
                stamp = datetime(2026, 11, 11, 8, 50, tzinfo=SH)
                first = await feed.snapshot(stamp, wait=True)
                self.assertTrue(any(r["symbol"] == "hf_HG" and r["status"] == "available" for r in first["rows"]))
                # Force sina cache entry to expire and fail upstream -> CFD must remain visible as stale.
                fail_sina = True
                cache.entries["live:global:sina-batch"] = (0, cache.entries["live:global:sina-batch"][1])
                second = await feed.snapshot(stamp, wait=True)
                cfd = next(r for r in second["rows"] if r["symbol"] == "hf_HG")
                self.assertEqual(cfd["status"], "stale")
                self.assertIsNotNone(cfd["error"])
        finally:
            await cache.close()

    async def test_monitor_ignores_invalid_codes_and_strips_order_book(self):
        current = datetime(2026, 11, 11, 9, 35, tzinfo=SH)
        clock = {"time": current.isoformat(), "phase": "morning", "active": True, "calendar_error": None}
        market = Market(Cache(":memory:"), object())
        market.clock = AsyncMock(return_value=clock)
        market.quotes = AsyncMock(return_value={
            "data": [{"code": "sh600519", "name": "贵州茅台", "price": 1500.0, "open": 1490.0, "pct": 1.0,
                      "market_time": current.isoformat(), "is_stale": False, "book": [{"bid": 1499, "ask": 1500}]}],
            "source": "测试", "market_time": current.isoformat(), "error": None,
        })
        market.alerts = AsyncMock(return_value={"data": []})
        market.sectors = AsyncMock(return_value={"data": {"items": []}, "is_stale": False})
        try:
            with patch.dict(os.environ, {"PULSE_MONITOR_CODES": "not-valid,600519"}):
                monitor = IntradayMonitor(market, enabled=True)
            self.assertEqual(monitor.codes, ("sh600519",))
            await monitor.tick(current)
            saved_quotes = monitor.prior("2026-11-11")["quotes"]
            self.assertEqual(len(saved_quotes), 1)
            self.assertNotIn("book", saved_quotes[0])
        finally:
            await market.close()


class Pulse42OptimizationTests(unittest.IsolatedAsyncioTestCase):
    async def test_sector_live_flow_skips_outflow_when_inflow_covers_all_boards(self):
        from types import SimpleNamespace
        from backend.services.sector_live_flow import SectorLiveFlow

        stamp = datetime(2026, 11, 20, 14, 51, 0, tzinfo=SH)
        rows = [
            {"code": "BK1000", "name": "行业甲", "main_net": 5e7, "amount": 2e9, "pct": 1.5, "market_time": stamp.isoformat()},
            {"code": "BK1001", "name": "行业乙", "main_net": -3e7, "amount": 1e9, "pct": -0.8, "market_time": stamp.isoformat()},
        ]
        cache = Cache(":memory:")
        market = SimpleNamespace(
            cache=cache,
            get=AsyncMock(return_value={
                "data": {"items": rows, "total": 2},
                "is_stale": False,
                "source_url": "https://push2.eastmoney.com",
            }),
        )
        engine = SectorLiveFlow(market)
        try:
            with patch("backend.services.sector_live_flow.now", return_value=stamp):
                result = await engine.collect("industry", stamp)
            market.get.assert_awaited_once()
            self.assertEqual(len(result["items"]), 2)
            self.assertTrue(result["top_verified"])
        finally:
            await engine.close()
            await cache.close()

    async def test_hot_money_simulator_retains_replay_across_small_file_cache_churn(self):
        import json
        import tempfile
        from pathlib import Path
        from backend.services.hot_money_simulator import HotMoneySimulator
        from backend.services.strategy_inputs import StrategyInputs

        current = datetime(2026, 11, 20, 14, 51, 0, tzinfo=SH)
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root)
            (folder / "capital").mkdir()
            bt_path = folder / "backtest.json"
            bt_path.write_text(json.dumps({"schema_version": 1, "source": "合成回测"}), encoding="utf-8")
            inputs = StrategyInputs(root)
            sim = HotMoneySimulator(inputs)
            fake_replay = {"sessions": 485, "from_day": "2024-01-02", "to_day": "2026-11-19",
                           "universe": 1, "source": "合成回测", "results": []}
            with patch("backend.services.hot_money_simulator.backtest_archive", return_value=fake_replay) as replay_mock:
                first = await sim.report(current, False)
                self.assertEqual(first["status"], "available")
                self.assertEqual(replay_mock.call_count, 1)
                # Read 30 distinct small files to churn StrategyInputs cache; replay must NOT re-run.
                for idx in range(30):
                    p = folder / "capital" / f"sh60{idx:04d}.json"
                    p.write_text(json.dumps({"schema_version": 1}), encoding="utf-8")
                    await inputs.read(f"capital/sh60{idx:04d}.json", 1024)
                second = await sim.report(current, False)
                self.assertEqual(second["backtest"], fake_replay)
                self.assertEqual(replay_mock.call_count, 1)
                # Touching/updating backtest.json size invalidates stamp and recomputes once.
                bt_path.write_text(json.dumps({"schema_version": 1, "source": "合成回测v2"}), encoding="utf-8")
                await sim.report(current, False)
                self.assertEqual(replay_mock.call_count, 2)

    async def test_cache_history_at_batched_trim_and_release_brief_short_circuit(self):
        from types import SimpleNamespace
        from backend.services.release42 import ReleaseArchive

        cache = Cache(":memory:")
        try:
            for idx in range(65):
                cache.record("live:quote:sh600519", f"2026-11-20T10:{idx // 60:02d}:{idx % 60:02d}+08:00", {"p": idx}, keep=30)
            # Duplicate timestamp does not corrupt history; stride trim keeps bounded window.
            cache.record("live:quote:sh600519", "2026-11-20T10:01:04+08:00", {"p": 999}, keep=30)
            top = cache.history("live:quote:sh600519", 30)
            self.assertEqual(len(top), 30)
            total_rows = cache.db.execute("SELECT COUNT(*) FROM history WHERE key = ?", ("live:quote:sh600519",)).fetchone()[0]
            self.assertLessEqual(total_rows, 35)

            cache.record("live:briefs", "2026-11-20T08:30", {"at": "2026-11-20T08:30:02+08:00", "lines": ["早盘"]})
            matched = cache.history_at("live:briefs", ["2026-11-20T08:30", "2026-11-20T12:31"])
            self.assertEqual(list(matched), ["2026-11-20T08:30"])

            clock_mock = AsyncMock()
            state = SimpleNamespace(market=SimpleNamespace(cache=cache, clock=clock_mock))
            archive = ReleaseArchive(state, None)
            await archive.tick(datetime(2026, 11, 20, 8, 30, 15, tzinfo=SH))
            clock_mock.assert_not_awaited()
            briefs = archive.briefs("2026-11-20")
            self.assertEqual(briefs[0]["record"]["lines"], ["早盘"])
        finally:
            await cache.close()

    def test_sync_backup_inner_validation_and_failed_auth_rate_limit(self):
        from types import SimpleNamespace
        from fastapi import HTTPException
        from backend.services import release42

        self.addCleanup(release42.AUTH_FAILURES.clear)
        release42.AUTH_FAILURES.clear()
        cache = Cache(":memory:")
        self.addCleanup(cache.db.close)
        token = "s" * 40
        req = SimpleNamespace(
            headers={"authorization": "Bearer " + token},
            client=SimpleNamespace(host="198.51.100.77"),
            app=SimpleNamespace(state=SimpleNamespace(market=SimpleNamespace(cache=cache))),
        )
        with patch.dict(os.environ, {"PULSE_SYNC_TOKEN": token}):
            for invalid in (
                {"version": 1, "watch": ["BADCODE"], "rules": [], "plans": {}},
                {"version": 1, "watch": [], "rules": [{"code": "sh600519"}], "plans": {}},
                {"version": 1, "watch": [], "rules": [], "plans": {"demo:sh600519": {"budget": 0, "fills": [], "stages": []}}},
            ):
                with self.assertRaises(HTTPException) as ctx:
                    release42.backup(req, {"revision": 0, "data": invalid})
                self.assertEqual(ctx.exception.status_code, 422)

            bad_req = SimpleNamespace(**{**req.__dict__, "headers": {"authorization": "Bearer wrong"}})
            for _ in range(8):
                with self.assertRaises(HTTPException) as ctx:
                    release42.backup(bad_req)
                self.assertEqual(ctx.exception.status_code, 401)
            with self.assertRaises(HTTPException) as throttled:
                release42.backup(bad_req)
            self.assertEqual(throttled.exception.status_code, 429)


if __name__ == "__main__":
    unittest.main()
