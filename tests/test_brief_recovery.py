from datetime import datetime
from tempfile import TemporaryDirectory
from types import SimpleNamespace as S
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from backend.services.cache import Cache
from backend.services.release42 import ReleaseArchive


def at(value):
    return datetime.fromisoformat("2026-12-01T" + value + "+08:00")


class BriefRecoveryTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.cache = Cache(":memory:")
        self.addAsyncCleanup(self.cache.close)
        self.market = S(cache=self.cache, clock=AsyncMock(), quotes=AsyncMock(), get=AsyncMock())
        self.state = S(market=self.market, premarket=S(get=Mock(return_value=None)),
                       daily_lhb=S(get=Mock(return_value=None)))
        self.archive = ReleaseArchive(self.state, S(read=AsyncMock(return_value=(None, None))))

    async def tick(self, time, *, data=True, phase="afternoon", calendar_error=None, packet_stale=False):
        current = at(time)
        self.market.clock.return_value = {"phase": phase, "time": current.isoformat(),
                                          "calendar_error": calendar_error}
        self.market.quotes.return_value = {"is_stale": packet_stale, "data": [
            {"name": "上证指数", "price": 3500, "pct": 0, "market_time": current.isoformat()}
        ] if data else []}
        with patch("backend.services.release42.now", return_value=current):
            await self.archive.tick(current)

    def record(self, slot="14:40"):
        return next(row["record"] for row in self.archive.briefs("2026-12-01") if row["slot"] == slot)

    async def test_restart_within_window_captures_actual_time_once(self):
        with TemporaryDirectory() as folder:
            cache = Cache(folder + "/briefs.db")
            self.market.cache = cache
            try:
                await self.tick("14:42:10")
            finally:
                await cache.close()
            self.market.cache = Cache(folder + "/briefs.db")
            try:
                self.archive = ReleaseArchive(self.state, self.archive.inputs)
                await self.tick("14:43:00")
                record = self.record()
                self.assertEqual(record["scheduled_for"], at("14:40:00").isoformat())
                self.assertEqual(record["at"], at("14:42:10").isoformat())
                self.assertTrue(record["late"])
                self.assertEqual(record["status"], "available")
                self.market.quotes.assert_awaited_once()
            finally:
                await self.market.cache.close()
                self.market.cache = self.cache

    async def test_unavailable_retries_after_thirty_seconds_and_recovers(self):
        await self.tick("14:40:01", data=False)
        self.assertEqual(self.record()["status"], "unavailable")
        await self.tick("14:40:20")
        self.assertEqual(self.market.quotes.await_count, 1)
        await self.tick("14:40:31")
        record = self.record()
        self.assertEqual(record["status"], "available")
        self.assertEqual(record["attempts"], 2)
        self.assertIn("(+0.00%)", record["lines"][0])
        await self.tick("14:41:10")
        self.assertEqual(self.market.quotes.await_count, 2)

    async def test_no_reconstruction_outside_window_or_on_unconfirmed_day(self):
        for time in ("14:39:59", "14:45:00", "18:00:00"):
            await self.tick(time)
        self.assertIsNone(self.record())
        self.market.clock.assert_not_awaited()
        await self.tick("14:40:00", phase="holiday")
        await self.tick("14:41:00", calendar_error="日历不可用")
        self.market.quotes.assert_not_awaited()
        self.assertIsNone(self.record())

    async def test_stale_packet_cannot_become_available(self):
        await self.tick("14:40:00", packet_stale=True)
        self.assertEqual(self.record()["status"], "unavailable")
        self.assertNotIn("上证指数", " ".join(self.record()["lines"]))

    async def test_slow_response_cannot_extend_capture_deadline(self):
        start, finish = at("14:44:59"), at("14:45:01")
        self.market.clock.return_value = {"phase": "afternoon", "time": start.isoformat()}
        self.market.quotes.return_value = {"data": [{"name": "上证指数", "price": 3500,
            "pct": 1, "market_time": start.isoformat()}]}
        with patch("backend.services.release42.now", side_effect=[start, finish]):
            await self.archive.tick(start)
        self.assertIsNone(self.record())

    async def test_future_quotes_and_post_close_messages_do_not_freeze_retry(self):
        current = at("16:05:00")
        self.market.clock.return_value = {"phase": "closed", "time": current.isoformat()}
        self.market.quotes.return_value = {"data": [{"name": "上证指数", "price": 3500,
            "pct": 1, "market_time": at("16:06:00").isoformat()}]}
        with patch("backend.services.release42.now", return_value=current):
            await self.archive.tick(current)
        self.assertEqual(self.record("16:05")["status"], "unavailable")
        self.assertIn("龙虎榜等待当日披露", self.record("16:05")["lines"])
        await self.tick("16:05:30", phase="closed")
        self.assertEqual(self.record("16:05")["status"], "available")

    async def test_morning_report_can_arrive_during_recovery(self):
        await self.tick("08:30:00", phase="before")
        self.assertEqual(self.record("08:30")["status"], "unavailable")
        self.state.premarket.get.return_value = {"title": "盘前报告", "status": "partial",
            "generated_at": at("08:30:15").isoformat()}
        await self.tick("08:30:30", phase="before")
        self.assertEqual(self.record("08:30")["status"], "available")
        self.market.quotes.assert_not_awaited()

    async def test_auction_capture_has_no_grace_window(self):
        await self.tick("09:26:00", phase="pause")
        await self.tick("14:58:00", phase="close_auction")
        self.market.get.assert_not_awaited()
        self.assertEqual(self.archive.latest("09:25")["status"], "waiting")

    async def test_legacy_placeholder_can_recover_but_observations_are_immutable(self):
        self.cache.record("live:briefs", "2026-12-01T14:40", {
            "at": at("14:40:00").isoformat(), "lines": ["该时点暂无可核验数据"]})
        await self.tick("14:40:30")
        self.assertEqual(self.record()["status"], "available")
        old = {"at": at("12:31:00").isoformat(), "lines": ["已归档指数行情"]}
        self.cache.record("live:briefs", "2026-12-01T12:31", old)
        await self.tick("12:33:00", phase="lunch")
        self.assertEqual(self.record("12:31"), old)
