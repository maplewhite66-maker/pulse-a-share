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


class SpeedPoolAndStrategyTests(unittest.IsolatedAsyncioTestCase):
    def test_batched_cache_queries_and_120_stock_tail_alerts_capacity(self):
        cache = Cache(":memory:")
        self.addCleanup(cache.db.close)
        for idx, key in enumerate(("k1", "k2")):
            for step in range(4):
                stamp = f"2026-11-20T14:4{step + idx}:00+08:00"
                cache.record(key, stamp, {"v": step + idx * 10})
        many = cache.history_many(["k1", "k2", "missing"], limit=2)
        self.assertEqual([r["v"] for _, r in many["k1"]], [3, 2])
        self.assertEqual([r["v"] for _, r in many["k2"]], [13, 12])
        self.assertNotIn("missing", many)

        window = cache.history_window(["k1", "k2"], "2026-11-20T14:41:00+08:00", "2026-11-20T14:43:00+08:00", limit=2)
        self.assertEqual([r["v"] for _, r in window["k1"]], [3, 2])
        self.assertEqual([r["v"] for _, r in window["k2"]], [12, 11])

        bounds = cache.history_bounds(["k1", "k2"], "2026-11-20T14:41:00+08:00", "2026-11-20T14:44:00+08:00")
        self.assertEqual(bounds["k1"][0][1]["v"], 1)
        self.assertEqual(bounds["k1"][1][1]["v"], 3)
        self.assertEqual(bounds["k2"][0][1]["v"], 10)
        self.assertEqual(bounds["k2"][1][1]["v"], 13)

        codes_120 = ",".join(f"sh{600100 + i}" for i in range(120))
        self.assertGreater(len(codes_120), 700)
        codes_121 = codes_120 + ",sh600519"
        app = create_app(database=":memory:", access="local",
                         transport=httpx.MockTransport(lambda _: httpx.Response(503)))
        with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
            tail_ok = client.get("/api/tail", params={"mode": "demo", "codes": codes_120})
            alerts_ok = client.get("/api/alerts", params={"mode": "demo", "codes": codes_120})
            self.assertEqual(tail_ok.status_code, 200)
            self.assertEqual(alerts_ok.status_code, 200)
            self.assertEqual(client.get("/api/tail", params={"mode": "demo", "codes": codes_121}).status_code, 422)
            self.assertEqual(client.get("/api/alerts", params={"mode": "demo", "codes": codes_121}).status_code, 422)

    async def test_paper_account_trailing_profit_lock_and_strict_trial_filter(self):
        from types import SimpleNamespace
        from backend.services.paper import PaperAccount

        cache = Cache(":memory:")
        market = SimpleNamespace(cache=cache, quotes=AsyncMock(), clock=AsyncMock(), get=AsyncMock(),
                                 hourly=SimpleNamespace(history=lambda: []))
        paper = PaperAccount(market)
        try:
            account = paper.load()
            row = {"code": "sh600519", "name": "测试龙头", "wins": 26, "samples": 32, "win_rate": 0.8125,
                   "entry_floor": 9.90, "entry_cap": 10.05}
            opened = paper.buy(account, row, "validated", (10.0, 2000, "2026-11-19T14:30:10+08:00"),
                               10.0, 60_000, "14:00")
            self.assertTrue(opened)
            paper.save(account)

            # Next trading morning 09:40: price rallies +2.1% (>= +1.5% trail arm), updating best_move.
            t1_peak = datetime(2026, 11, 20, 9, 40, 10, tzinfo=SH)
            clock = {"latest_day": "2026-11-20", "phase": "morning", "time": t1_peak.isoformat()}
            market.quotes.return_value = {"data": [{
                "code": "sh600519", "price": 10.22, "market_time": "2026-11-20T09:40:05+08:00",
                "is_stale": False, "inactive": False,
                "book": [{"bid": 10.21, "ask": 10.22, "bid_lots": 50, "ask_lots": 50}],
            }]}
            account = paper.load()
            changed, pending = await paper.reprice(account, t1_peak, clock)
            self.assertTrue(changed)
            self.assertFalse(pending)
            self.assertIsNone(account["trades"][0]["exit_at"])
            self.assertGreaterEqual(account["trades"][0]["best_move"], 0.015)

            # 09:44 pullback to 10.12 (+1.1%, >0.6% giveback from peak) locks net profit before 10:00.
            t1_pullback = datetime(2026, 11, 20, 9, 44, 10, tzinfo=SH)
            market.quotes.return_value = {"data": [{
                "code": "sh600519", "price": 10.12, "market_time": "2026-11-20T09:44:05+08:00",
                "is_stale": False, "inactive": False,
                "book": [{"bid": 10.12, "ask": 10.13, "bid_lots": 50, "ask_lots": 50}],
            }]}
            changed, _ = await paper.reprice(account, t1_pullback, clock)
            self.assertTrue(changed)
            closed_trade = account["trades"][0]
            self.assertIn("移动止盈保护触发", closed_trade["exit_reason"])
            self.assertGreater(closed_trade["net"], 0)

            # Low-conviction trial check (samples=12 or win_rate=0.58) is rejected instead of burning fees.
            weak_batch = {"slot": "10:30", "entry_at": "2026-11-20T11:00:00+08:00", "items": [], "checks": [
                {"code": "sz000001", "name": "弱样本", "samples": 12, "wins": 9, "win_rate": 0.75,
                 "wilson_lower": 0.46, "mean_net": 0.005, "coverage": 0.95, "unresolved": 0,
                 "entry_floor": 9.9, "entry_cap": 10.1},
                {"code": "sz000002", "name": "低胜率", "samples": 20, "wins": 11, "win_rate": 0.55,
                 "wilson_lower": 0.35, "mean_net": 0.005, "coverage": 0.95, "unresolved": 0,
                 "entry_floor": 9.9, "entry_cap": 10.1},
            ]}
            market.hourly = SimpleNamespace(history=lambda: [weak_batch])
            msg = await paper.open_one(account, "2026-11-20", "11:00", "2026-11-20T11:00:00+08:00",
                                       35, False, datetime(2026, 11, 20, 11, 0, 35, tzinfo=SH), clock)
            self.assertEqual(msg, "无符合证据门槛的标的，保留现金。")
        finally:
            await cache.close()

    def test_buy_candidates_and_hourly_reject_bull_traps_and_negative_expectancy(self):
        from backend.services.hourly import BAR_TIMES, evaluate, signal
        from backend.services.ideas import rank_candidate

        stamp = "2026-11-20T09:42:10+08:00"
        base_quote = {
            "code": "sh600519", "name": "稳健突破", "market_time": stamp, "is_stale": False,
            "open": 10.0, "low": 9.98, "high": 10.32, "price": 10.28, "pct": 2.8,
            "amount": 1.2e8, "volume": 11_750_000, "vol_ratio": 2.1, "turnover": 4.2, "main_net": 2.5e7,
            "book": [{"bid": 10.27, "ask": 10.28, "bid_lots": 80, "ask_lots": 40}] * 5,
        }
        good, _ = rank_candidate("open", base_quote, base_quote, "2026-11-20T09:42:20+08:00")
        self.assertIsNotNone(good)

        # Long upper shadow bull trap: spiked +5.5% to 10.55 then dumped back to 10.12.
        bull_trap = {**base_quote, "high": 10.55, "price": 10.12, "pct": 1.2, "amount": 1.2e8, "volume": 11_880_000}
        self.assertEqual(rank_candidate("open", bull_trap, bull_trap, "2026-11-20T09:42:20+08:00"), (None, False))

        # Trading below session VWAP (vwap = 10.35 > price = 10.15).
        below_vwap = {**base_quote, "high": 10.40, "price": 10.15, "pct": 1.5, "amount": 1.035e8, "volume": 10_000_000}
        self.assertEqual(rank_candidate("open", below_vwap, below_vwap, "2026-11-20T09:42:20+08:00"), (None, False))

        # Hourly signal rejects upper-wick exhaustion (>60% of bar range above close).
        prev_day = {"15:00": {"close": 10.0, "volume": 1000, "amount": 10000, "open": 9.9, "high": 10.05, "low": 9.85}}
        exhausted_day = {
            "10:00": {"open": 10.0, "high": 10.10, "low": 9.98, "close": 10.05, "volume": 1000, "amount": 10030},
            "10:30": {"open": 10.05, "high": 10.45, "low": 10.05, "close": 10.15, "volume": 1200, "amount": 12200},
        }
        self.assertIsNone(signal(exhausted_day, prev_day, "10:30"))

        # Hourly evaluate rejects >80% win-rate traps whose mean net return is negative.
        sessions = [f"2026-01-{i:02d}" for i in range(1, 32)] + [f"2026-02-{i:02d}" for i in range(1, 29)] + [
            f"2026-03-{i:02d}" for i in range(1, 32)
        ] + [f"2026-04-{i:02d}" for i in range(1, 15)]
        days = {}
        for idx, d in enumerate(sessions):
            # Build clean setups where 85% win +0.25% gross (~ +0.05% net) and 15% lose -3.5% net -> mean_net < 0.
            exit_close = 10.22 if idx % 7 != 0 else 9.75
            days[d] = {
                t: {"open": 10.02, "high": 10.25, "low": 10.00, "close": 10.18, "volume": 1500, "amount": 15200}
                for t in BAR_TIMES
            }
            days[d]["10:00"] = {"open": 10.02, "high": max(10.25, exit_close), "low": min(10.0, exit_close),
                                "close": exit_close, "volume": 1500, "amount": 15200}
            days[d]["10:30"] = {"open": 10.05, "high": 10.20, "low": 10.04, "close": 10.18, "volume": 1800, "amount": 18250}
            days[d]["11:00"] = {"open": 10.17, "high": 10.22, "low": 10.15, "close": 10.18, "volume": 1600, "amount": 16288}
            days[d]["15:00"] = {"open": 10.00, "high": 10.05, "low": 9.95, "close": 10.00, "volume": 1500, "amount": 15000}
        ev = evaluate(days, sessions, "10:30")
        self.assertGreater(ev["win_rate"], 0.80)
        self.assertLess(ev["mean_net"], 0)
        self.assertFalse(ev["eligible"])

    def test_ground_volume_kelly_sizing_and_intraday_whipsaw_suppression(self):
        from backend.adapters.live import market_stamp
        from backend.services.analytics import indicators
        from backend.services.ground_volume_engine import kelly_position_cap, ranking_score
        from backend.services.release42 import signals

        lucky_one = {
            "max_drawdown": 8.0,
            "horizons": {"3": {"mean_return": 0.8}, "5": {"samples": 1, "win_rate": 100.0, "mean_return": 1.2, "payoff_ratio": None}},
        }
        proven_multi = {
            "max_drawdown": 2.5,
            "horizons": {"3": {"mean_return": 2.4}, "5": {"samples": 12, "win_rate": 83.3, "mean_return": 4.2, "payoff_ratio": 2.8}},
        }
        self.assertGreater(kelly_position_cap(proven_multi), kelly_position_cap(lucky_one))
        self.assertLess(kelly_position_cap(lucky_one), 20)
        self.assertGreater(ranking_score(proven_multi, 0.08, 8.0)["win"], ranking_score(lucky_one, 0.08, 8.0)["win"] * 0.95)

        # Sideways oscillation on low volume should not emit rapid-fire whipsaw signals on adjacent bars.
        chop = []
        for idx in range(20):
            p = 10.0 + (0.02 if idx % 2 == 0 else -0.02)
            chop.append({"t": f"2026-11-20 10:{idx:02d}", "close": p, "volume": 100})
        emitted = signals(chop)
        buy_indices = [i for i, r in enumerate(chop) if any(s["t"] == r["t"] and s["kind"].startswith("B") for s in emitted)]
        for a_idx, b_idx in zip(buy_indices, buy_indices[1:]):
            self.assertGreaterEqual(b_idx - a_idx, 3)

        self.assertEqual(market_stamp("20261120145632"), "2026-11-20T14:56:32+08:00")
        self.assertIsNone(market_stamp("20260230093000"))
        bars = [{"close": float(10 + i * 0.2)} for i in range(25)]
        enriched = indicators(bars)
        self.assertAlmostEqual(enriched[-1]["ma5"], sum(b["close"] for b in bars[-5:]) / 5, places=2)
        self.assertAlmostEqual(enriched[-1]["ma20"], sum(b["close"] for b in bars[-20:]) / 20, places=2)


class FundFlowArchiveAnd180DayTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_180d_archive_bundle_sqlite_meta_and_point_in_time_causality(self):
        import sqlite3
        from backend.services.capital_profiler import CapitalProfiler
        from backend.services.fund_flow_archive import FundFlowArchive
        from backend.services.strategy_inputs import StrategyInputs

        conn = sqlite3.connect(":memory:")
        try:
            archive = FundFlowArchive(conn)
            meta = archive.status()
            self.assertTrue(meta["available"])
            self.assertEqual(meta["window_days"], 180)
            self.assertEqual(meta["from_day"], "2026-03-10")
            self.assertEqual(meta["to_day"], "2026-12-01")
            self.assertGreaterEqual(meta["sector_count"], 150)
            self.assertGreaterEqual(meta["stock_count"], 200)
            self.assertGreaterEqual(meta["point_count"], 70000)

            db_row = conn.execute(
                "SELECT window_days, sector_count, stock_count, point_count, sha256 FROM fund_flow_archive_meta WHERE id=1"
            ).fetchone()
            self.assertEqual(db_row, (180, meta["sector_count"], meta["stock_count"], meta["point_count"], meta["sha256"]))

            # Strict point-in-time causality: cutoff_day must block all sessions after 2026-06-30.
            cutoff = "2026-06-30"
            series_cut = archive.stock_series("sh600519", cutoff_day=cutoff)
            self.assertTrue(series_cut)
            self.assertTrue(all(r["t"] <= cutoff for r in series_cut))

            rank_cut = archive.rankings(kind="stock", window=20, order="inflow", cutoff_day=cutoff)
            self.assertEqual(rank_cut["status"], "available")
            self.assertLessEqual(rank_cut["as_of"], cutoff)
            self.assertTrue(all(item["as_of"] <= cutoff for item in rank_cut["items"]))

            summary = archive.stock_summary("sh600519")
            self.assertIsNotNone(summary)
            self.assertEqual(summary["covered_days"], 180)
            self.assertEqual(set(summary["windows"].keys()), {"5", "20", "60", "180"})
            self.assertIsNotNone(summary["resonance_days_20"])

            # CapitalProfiler exposes history_180d and falls back to 180d archive flows when live feed fails.
            market = Market(Cache(":memory:"), object())
            market.clock = AsyncMock(return_value={"latest_day": "2026-12-01", "time": "2026-12-01T15:30:00+08:00"})
            market.quotes = AsyncMock(return_value={"data": [{"code": "sh600519", "name": "贵州茅台", "price": 1450.0, "is_stale": False}]})
            market.bars = AsyncMock(return_value={"data": {"items": []}, "is_stale": True})
            market.get = AsyncMock(return_value={"data": None, "is_stale": True, "error": "upstream down"})
            try:
                profiler = CapitalProfiler(market, StrategyInputs(None), archive=archive)
                rep = await profiler.report("sh600519", datetime(2026, 12, 1, 15, 30, tzinfo=SH))
                self.assertEqual(rep["history_180d"]["covered_days"], 180)
                self.assertEqual(len(rep["flows"]), 5)
            finally:
                await market.close()
        finally:
            conn.close()

    def test_archive_window_uses_exchange_sessions_for_sparse_series(self):
        from backend.services.fund_flow_archive import FundFlowArchive

        archive = FundFlowArchive(path=None)
        archive._loaded = True
        archive.sessions = [f"2026-11-{day:02d}" for day in (16, 17, 18, 19, 20, 23)]
        archive.stocks["sh600001"] = {
            "code": "sh600001", "name": "样本", "series": [[0, 1000, 1500, 1, 2, 10, 150],
                                    [5, 20, 25, 1, 2, 10, 5]],
        }
        current = archive.rankings("stock", 5)["items"][0]
        self.assertEqual((current["days"], current["main_net"], current["streak"]), (1, 20, 1))
        self.assertEqual(archive.stock_summary("sh600001")["windows"]["5"]["main_net"], 20)
        old = archive.rankings("stock", 5, cutoff_day="2026-11-20")["items"][0]
        self.assertEqual(old["main_net"], 1000)
        self.assertEqual(old["streak"], 0)
        archived = archive.stock_series("sh600001")[-1]
        self.assertIsNone(archived["super_net"])
        self.assertIsNone(archived["small_net"])

    async def test_live_180d_stock_flow_fallback_and_sector_flow_day(self):
        seen_params = {}
        fail_sina = False

        def upstream(req):
            if "push2his.eastmoney.com" in str(req.url):
                secid = req.url.params.get("secid", "")
                seen_params[secid] = dict(req.url.params)
                if secid == "90.BK0477":
                    return httpx.Response(200, json={
                        "data": {
                            "code": "BK0477",
                            "klines": [
                                "2026-11-28,-120000000,50000000,70000000,-40000000,-80000000",
                                "2026-12-01,260000000,-110000000,-150000000,90000000,170000000",
                            ],
                        }
                    })
                return httpx.Response(503)
            if "MoneyFlow.ssl_qsfx_zjlrqs" in str(req.url):
                seen_params["sina"] = dict(req.url.params)
                if fail_sina:
                    return httpx.Response(503)
                return httpx.Response(200, json=[
                    {"opendate": "2026-12-01", "r0_net": "185000000.5", "netamount": "210000000.0", "cate_na": "520000000"},
                    {"opendate": "2026-11-28", "r0_net": "-45000000.0", "netamount": "-30000000.0", "cate_na": "-120000000"},
                ])
            return httpx.Response(503)

        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as http:
            provider = Live(http, 0)
            res = await provider.stock_flow("sh600519", "day")
            self.assertEqual(seen_params["1.600519"]["lmt"], "180")
            self.assertEqual(seen_params["sina"]["num"], "180")
            self.assertEqual(seen_params["sina"]["daima"], "sh600519")
            self.assertEqual([r["t"] for r in res["data"]], ["2026-11-28", "2026-12-01"])
            self.assertEqual(res["data"][-1]["sector_net"], 520000000.0)
            self.assertIsNone(res["data"][-1]["super_net"])
            self.assertIsNone(res["data"][-1]["small_net"])

            provider.em_cooldowns.clear()
            sec_res = await provider.sector_flow_day("BK0477")
            self.assertEqual(seen_params["90.BK0477"]["lmt"], "180")
            self.assertEqual([r["t"] for r in sec_res["data"]], ["2026-11-28", "2026-12-01"])
            self.assertEqual(sec_res["data"][-1]["main_net"], 260000000.0)

            provider.em_cooldowns.clear()
            fail_sina = True
            with self.assertRaises(Unavailable) as ctx:
                await provider.stock_flow("sh600519", "day")
            self.assertIn("eastmoney.com", str(ctx.exception))

    def test_fund_flow_archive_and_sector_day_api_routes(self):
        def upstream(req):
            if "szse.cn" in str(req.url):
                return httpx.Response(200, json={"data": [{"jyrq": "2026-12-01", "jybz": "1"}]})
            return httpx.Response(503)

        with patch.dict(os.environ, {
            "PULSE_ALLOWED_HOSTS": "pulse.example.com",
            "PULSE_SCHEDULER": "0",
            "PULSE_MONITOR": "0",
            "PULSE_PAPER_CLOUD": "0",
        }):
            app = create_app(database=":memory:", transport=httpx.MockTransport(upstream), access="cloud")
            with TestClient(app, base_url="https://pulse.example.com", client=("198.51.100.9", 50000)) as client:
                self.assertEqual(client.get("/api/fund-flow/archive?window=42").status_code, 422)
                ind = client.get("/api/fund-flow/archive?kind=industry&window=180&order=inflow")
                self.assertEqual(ind.status_code, 200)
                body = ind.json()["data"]
                self.assertEqual(body["status"], "available")
                self.assertEqual(body["window"], 180)
                self.assertEqual(body["meta"]["window_days"], 180)
                self.assertTrue(body["items"])

                stk = client.get("/api/fund-flow/archive?target=sh600519")
                self.assertEqual(stk.status_code, 200)
                sdata = stk.json()["data"]
                self.assertEqual(sdata["status"], "available")
                self.assertEqual(len(sdata["series"]), 180)
                self.assertEqual(sdata["summary"]["covered_days"], 180)

                sample_name = body["items"][0]["name"]
                sec = client.get(f"/api/sectors/fund-flow?board=BK0477&span=day&name={sample_name}")
                self.assertEqual(sec.status_code, 200)
                self.assertEqual(len(sec.json()["data"]), 180)


if __name__ == "__main__":
    unittest.main()
