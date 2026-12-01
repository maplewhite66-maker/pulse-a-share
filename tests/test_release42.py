import sqlite3
from datetime import datetime
from types import SimpleNamespace as S
from unittest import TestCase
from unittest.mock import patch

from fastapi import HTTPException
from backend.services.release42 import rank_rows, signals, book_summary, matrix, backup
from backend.services.hot_money_simulator import walk_forward, intraday_replay


class ResearchReleaseTests(TestCase):
    def test_rank_only_within_slot_and_known_history(self):
        cutoff = datetime.fromisoformat("2026-11-25T09:25:40+08:00")
        row = dict(code="sh600100",name="测试样本",price=11,pct=1,amount=1e8,vol_ratio=2,market_time=cutoff.isoformat())
        history = {row["code"]:dict(trades=20,wins=13,mean_net_return_pct=1.4,
                    known_at="2026-11-25T09:00:00+08:00",sample_end="2026-11-24T15:00:00+08:00")}
        wrong={**row,"code":"sh600101","market_time":"2026-11-25T09:25:45+08:00"}
        ranks=rank_rows([row,wrong],cutoff,"09:25",history,"win_rate")
        self.assertEqual([(r["code"],r["win_rate"]) for r in ranks],[("sh600100",65)])
        history[row["code"]]["known_at"]="2026-11-25T10:00:00+08:00"
        self.assertEqual(rank_rows([row],cutoff,"09:25",history,"win_rate"),[])

    def test_partial_book_and_missing_indicators(self):
        self.assertIsNone(book_summary([{"bid_lots":1,"ask_lots":None}]*5))
        self.assertEqual(book_summary([{"bid_lots":3,"ask_lots":1}]*5)["imbalance_pct"],50)
        self.assertTrue(all(r["value"] is None for r in matrix({},[],{})))

    def test_signal_is_independent_of_future_prices(self):
        bars=[{"t":f"2026-11-25T10:{i:02d}:00+08:00","close":n,"volume":100}
              for i,n in enumerate([12,11,10,9,8,7,6,10,11,8,5,13,9])]
        first=signals(bars[:9])
        self.assertTrue(first)
        self.assertEqual(first,[s for s in signals(bars) if s["t"]<=bars[8]["t"]])

    def test_walk_forward_rejects_overlapping_trades(self):
        path=[(n,n+1,.02) for n in range(0,60,2)]
        a=walk_forward(path,60)
        self.assertEqual(a["status"],"available")
        self.assertEqual(a["test_trades"],15)
        self.assertEqual(walk_forward([(0,59,5)],60)["status"],"insufficient")

    def test_intraday_archives_need_next_day_liquidity(self):
        day="2026-11-24"
        r=dict(code="sh600100",price=11,ask=11.02,ask_lots=20,limit_up=12,pct=1,risk_warning=False,suspended=False,
            high_position=False,vwap_reclaimed=True,observed_at=day+"T10:00:00+08:00",ask_at=day+"T10:00:10+08:00")
        sessions=[day,"2026-11-25"]
        prices={"sh600100":{0:(11,11,True,True,True,True,None),1:(12,12,True,True,True,True,None)}}
        payload={"stocks":[{"code":r["code"],"bars":[{"day":day,"adj_factor":1}]}],"intraday_samples":[r]}
        self.assertEqual(intraday_replay(payload,sessions,prices)["normal"]["trades"],1)
        r["ask_at"]=day+"T10:01:00+08:00"
        self.assertEqual(intraday_replay(payload,sessions,prices)["normal"]["trades"],0)

    def test_backup_revision_conflict_and_authentication(self):
        db=sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        token="a"*40
        req=S(headers={},app=S(state=S(market=S(cache=S(db=db)))))
        data={"version":1,"watch":[],"rules":[],"plans":{}}
        with patch.dict("os.environ",{"PULSE_SYNC_TOKEN":token}):
            with self.assertRaises(HTTPException) as exc:
                backup(req)
            self.assertEqual(exc.exception.status_code,401)
            req.headers={"authorization":"Bearer "+token}
            self.assertEqual(backup(req,{"revision":0,"data":data}),{"revision":1})
            with self.assertRaises(HTTPException) as exc:
                backup(req,{"revision":0,"data":data})
            self.assertEqual(exc.exception.status_code,409)
            self.assertEqual(backup(req)["data"],data)
