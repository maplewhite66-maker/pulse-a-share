import unittest
from unittest.mock import AsyncMock
import httpx
from backend.adapters.live import Live, Unavailable

class StockFlowFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_daily_only_fallback_on_unusable_success(self):
        for node in (
            None,
            {"code": "600519", "market": 1, "klines": []},
            {"code": "600519", "market": 1, "klines": ["bad,1,2,3,4,5"]},
            {"code": "600519", "market": 1, "klines": ["2026-12-01,1,2,3,4,5"] * 2},
            {"code": "600000", "market": 1, "klines": ["2026-12-01,1,2,3,4,5"]},
        ):
            with self.subTest(node=node):
                async with httpx.AsyncClient(trust_env=False) as client:
                    provider = Live(client, 0)
                    provider.em_get = AsyncMock(return_value={"data": node})
                    provider._sina_stock_flow_day = AsyncMock(return_value={"source": "新浪财经"})
                    self.assertEqual(await provider.stock_flow("sh600519", "day"), {"source": "新浪财经"})
                    provider._sina_stock_flow_day.assert_awaited_once_with("sh600519")
                    with self.assertRaises(Unavailable):
                        await provider.stock_flow("sh600519", "minute")
                    provider._sina_stock_flow_day.assert_awaited_once_with("sh600519")

    async def test_valid_primary_does_not_mix_providers(self):
        async with httpx.AsyncClient(trust_env=False) as client:
            provider = Live(client, 0)
            provider.em_get = AsyncMock(return_value={
                "data": {"code": "600519", "market": 1, "klines": ["2026-12-01,0,2,3,4,5"]},
                "_source_url": "https://push2his.eastmoney.com",
            })
            provider._sina_stock_flow_day = AsyncMock()
            pkt = await provider.stock_flow("sh600519", "day")
            self.assertEqual(pkt["data"][0]["main_net"], 0)
            provider._sina_stock_flow_day.assert_not_called()
