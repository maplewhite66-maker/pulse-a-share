from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Literal

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.staticfiles import StaticFiles
from fastapi.responses import RedirectResponse, Response

from backend.local_access import ControlRate, LocalAccess, WS_MESSAGE_LIMIT
from backend.cloud_access import CloudAccess
from backend.services.premarket import Premarket
from backend.services.monitor import IntradayMonitor

from backend.adapters import live
from backend.adapters.auction import FuyaoAuction
from backend.adapters.demo import Demo
from backend.services.analytics import clip, indicators, market_mood, quote_signals, role_scores, sector_heat, weighted
from backend.services import release42
from backend.services.cache import Cache
from backend.services.clock import ACTIVE, now, phase
from backend.services.screener import ScreenRequest, market_breadth, screen
from backend.services.quotes import QUOTE_LIST_LIMIT, QUOTE_SYMBOL_LIMIT, QuoteBatcher, quote_interval
from backend.services.ideas import SessionJournal, WINDOWS, fresh, prior_tail, rank_candidate, shortlist, window_open
from backend.services.hourly import HourlyScanner
from backend.services.paper import PaperAccount
from backend.services.global_market import GlobalMarket
from backend.services.fund_flow import describe_flow
from backend.services.fund_flow_archive import FundFlowArchive
from backend.services.ground_volume_engine import GroundVolumeEngine
from backend.services.oversold_volume import OversoldVolumeEngine
from backend.services.strategy_inputs import StrategyInputs
from backend.services.sector_live_flow import SectorLiveFlow
from backend.services.capital_profiler import CapitalProfiler
from backend.services.hot_money_simulator import HotMoneySimulator
from backend.services.pulse_v4_strategy import PulseV4Strategy
from backend.services.daily_lhb import DailyLhb, render_svg

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")
PULSE_VERSION = "4.3.0"
Mode = Literal["live", "demo"]
Kind = Literal["industry", "concept", "region"]
Span = Literal["today", "5d", "10d"]
Direction = Literal["inflow", "outflow"]
Period = Literal["m1", "m5", "m15", "m30", "m60", "day", "week", "month"]
Pool = Literal["up", "down", "broken", "yesterday"]
Session = Literal["open", "tail"]
DEFAULT_CODES = ("sh601138", "sz300750", "sz002594", "sh688256", "sh600519", "sz000001")
WATCH_SYMBOL_LIMIT = 120
WATCH_LIST_LIMIT = WATCH_SYMBOL_LIMIT * 10


class Market:
    def __init__(self, cache, provider):
        self.cache = cache
        self.providers = {"live": provider, "demo": Demo()}
        self.quote_batches = {mode: QuoteBatcher(source) for mode, source in self.providers.items()}
        self.aux_task = None
        self.aux_next = 0.0
        self.aux_cursor = 0
        self.hourly = HourlyScanner(self)
        self.paper = PaperAccount(self)
        self.sessions = SessionJournal(self)

    def schedule_observation(self, mode, codes, clock):
        """Warm one monitored stock per interval, shared across live browser tabs."""
        if mode != "live" or not clock["active"] or not codes:
            return
        timestamp = asyncio.get_running_loop().time()
        if timestamp < self.aux_next or (self.aux_task and not self.aux_task.done()):
            return
        self.aux_next = timestamp + (60 if clock["tail"] else 90)
        code = codes[self.aux_cursor % len(codes)]
        self.aux_cursor += 1

        async def scan():
            try:
                jobs = [self.get(mode, "kline", 300, code, "day", "qfq", 120),
                        self.get(mode, "stock_flow", 90, code, "minute")]
                if clock["tail"]:
                    jobs.append(self.sectors(mode, "industry", "today", "inflow"))
                await asyncio.gather(*jobs)
            except Exception:
                logging.getLogger("pulse").exception("后台观察预热失败: %s", code)

        self.aux_task = asyncio.create_task(scan())

    async def close(self):
        if self.aux_task:
            self.aux_task.cancel()
            await asyncio.gather(self.aux_task, return_exceptions=True)
        await self.cache.close()
        await asyncio.gather(*(batch.close() for batch in self.quote_batches.values()))

    async def get(self, mode, name, ttl, *args, defer=False):
        method = getattr(self.providers[mode], name)
        key = f"{mode}:{name}:" + ":".join(",".join(a) if isinstance(a, tuple) else str(a) for a in args)
        return await self.cache.get(key, ttl, lambda: method(*args), defer=defer)

    async def clock(self, mode, *, wait=True):
        current = now()
        today = current.date().isoformat()
        if mode == "demo":
            return {"phase":"demo", "label":"离线演示", "time":current.isoformat(), "latest_day":today,
                    "active":True, "tail":True, "calendar_source":None, "calendar_error":None}
        cal = await self.get(mode, "calendar", 21600, current.year, current.month, defer=not wait)
        days = cal["data"]
        state, label = phase(current, days)
        pool_ready = state in ACTIVE - {"open_auction"} or state in {"lunch", "closed"}
        previous = [d for d in days or [] if d < today]
        if days is not None and not previous:
            p = current.replace(day=1) - timedelta(days=1)
            prior = await self.get(mode, "calendar", 21600, p.year, p.month, defer=not wait)
            previous = prior["data"] or []
        previous_day = max(previous, default=None)
        latest_day = today if pool_ready and today in (days or ()) else previous_day
        return {"phase":state, "label":label, "time":current.isoformat(), "latest_day":latest_day,
                "active":state in ACTIVE, "tail":state in {"afternoon","close_auction"} and current.hour==14 and current.minute>=45,
                "previous_trading_day":previous_day,
                "calendar_source":cal["source"], "calendar_error":cal["error"]}

    async def quotes(self, mode, codes, clock=None, *, refresh=False, show_saved=False):
        if not codes:
            return self.local(mode, [], "自选为空")
        clock = clock or await self.clock(mode, wait=False)
        ttl = 3 if refresh else quote_interval(mode, clock)
        ordered = tuple(sorted(set(codes)))
        key = f"{mode}:quotes:" + ",".join(ordered)
        previous = self.cache.lookup(key) if show_saved and not refresh else None
        defer = previous is not None and previous[0] == 0
        payload = await self.cache.get(key, 0, lambda: self.quote_batches[mode].read(ordered, ttl), defer=defer, retry_delay=8)
        if payload["data"] is None:
            return payload
        rows = []
        history_entries = []
        t = datetime.fromisoformat(clock["time"])
        age_by_stamp: dict[str, float] = {}
        latest_day = clock["latest_day"]
        active = clock["active"]
        is_live = mode == "live"
        for raw in payload["data"]:
            row = raw.copy()
            stamp = row["market_time"]
            stale = payload["is_stale"] or row.get("is_stale", False) or row["inactive"] or stamp is None or (
                latest_day is not None and stamp[:10] < latest_day)
            if stamp and is_live:
                age = age_by_stamp.get(stamp)
                if age is None:
                    age = (t - datetime.fromisoformat(stamp)).total_seconds()
                    age_by_stamp[stamp] = age
                if active or latest_day is None:
                    stale = stale or not -120 <= age <= 120
                elif age < -120:
                    stale = True
            row["is_stale"] = stale
            if stamp and ("09:15" <= stamp[11:16] <= "09:25" or "14:57" <= stamp[11:16] <= "15:00"):
                row["auction_book"] = release42.book_summary(row.get("book"))
            if stamp and not stale and not payload["cached"] and active and row["code"] not in live.INDICES:
                compact = {k: v for k, v in row.items() if k != "book"}
                history_entries.append((f'{mode}:quote:{row["code"]}', stamp, compact, 300))
            rows.append(row)
        if history_entries:
            self.cache.record_many(history_entries)
            prefix = f"{mode}:quote:"
            for hkey, _, _, _ in history_entries:
                self.cache.track_prefix(prefix, hkey, 1200)
        return {**payload, "data":rows, "is_stale":payload["is_stale"] or all(r["is_stale"] for r in rows)}

    async def bars(self, mode, code, period, adjust, count):
        clock = await self.clock(mode)
        if period in live.PERIODS[:5] or code in live.INDICES:
            adjust = ""
        ttl = (25 if period in live.PERIODS[:5] else 45) if clock["active"] else 240
        payload = await self.get(mode, "kline", ttl, code, period, adjust, count)
        if payload["data"] is not None:
            market_time = payload["market_time"]
            day = clock["latest_day"]
            stale = mode == "live" and day is not None and market_time is not None and period not in ("week", "month") and market_time[:10] < day
            items = indicators([r.copy() for r in payload["data"]["items"]])
            marks = []
            if period == "m1" and code not in live.INDICES:
                marks = release42.signals([r for r in items if r["t"][:16] < clock["time"][:16]])
            return {**payload, "is_stale": payload["is_stale"] or stale, "data":{**payload["data"], "items":items, "signals":marks}}
        return payload

    async def sectors(self, mode, kind, period, order):
        clock = await self.clock(mode)
        ttl = 60 if clock["tail"] else 90 if clock["active"] else 300
        payload = await self.get(mode, "sectors", ttl, kind, period, order)
        if payload["data"] is None:
            return payload
        key = f"{mode}:ranks:{kind}:{period}:{order}"
        ranked = [r for r in payload["data"]["items"] if r["main_net"] > 0] if order=="inflow" else [
            r for r in payload["data"]["items"] if r["main_net"] < 0]
        ranked = ranked[:20]
        hist = self.cache.history(key, 5)
        previous = next((r for t, r in hist if t < payload["fetched_at"] and t[:10] == payload["fetched_at"][:10]), [])
        by_code = {r["code"]:r for r in previous}
        rows = []
        for idx, raw in enumerate(ranked, 1):
            old = by_code.get(raw["code"])
            change = old["rank"]-idx if old else None
            rows.append({**raw, "rank":idx, "rank_delta":change, "heat":sector_heat(raw, change), "source_url":payload["source_url"]})
        if not payload["is_stale"] and not payload["cached"]:
            self.cache.record(key, payload["fetched_at"], rows)
        return {**payload, "data":{**payload["data"], "items":rows}}

    async def pool(self, mode, kind, day=None):
        day = day or (await self.clock(mode))["latest_day"]
        if not day:
            return self.cache.fallback(f"{mode}:pool", "缺少已确认的交易日")
        return await self.get(mode, "pool", 120, day, kind)

    async def market_universe(self, clock):
        packet = await self.get("live", "universe", 120 if clock["active"] else 900, defer=True)
        return self.check_snapshot_date(packet, clock)

    def check_snapshot_date(self, packet, clock):
        if packet["data"] is None:
            return packet
        stamp = packet["market_time"]
        expected_day = clock["time"][:10] if clock["phase"] in {"open_auction", "pause"} else clock["latest_day"]
        if expected_day and stamp and stamp[:10] == expected_day:
            try:
                age = (datetime.fromisoformat(clock["time"]) - datetime.fromisoformat(stamp)).total_seconds()
            except (ValueError, TypeError):
                age = None
            if age is not None and age >= -10 and (not clock["active"] or age <= 120):
                return packet
        note = " · ".join(filter(None, (packet.get("note"), "行情时间未确认或已超出有效窗口")))
        return {**packet, "is_stale": True, "note": note}

    async def breadth(self, mode, clock):
        if mode == "demo":
            return await self.get(mode, "breadth", 300)
        packet = await self.market_universe(clock)
        if packet["data"] is None:
            return self.cache.fallback("live:breadth:", packet["error"])
        current = clock["time"] if clock["active"] and not packet["is_stale"] else None
        data = market_breadth(packet["data"], packet["market_time"], current)
        return {**packet, "data": data, "error": packet["error"] if data else "东方财富 · 涨跌幅字段为空"}

    async def screen(self, mode, query):
        if query.scope == "watch" and not query.codes:
            return self.local(mode, screen([], query, None), "自选池为空")
        clock = None
        if (mode == "live" and query.scope == "watch" and query.sort_by != "main_net"
                and all(item.field != "main_net" for item in query.ranges)):
            codes = tuple(c for c in query.codes if c not in live.INDICES)
            packet = await self.quotes(mode, codes)
            if packet["data"] is not None and not packet["is_stale"]:
                packet = {**packet,"data":[row for row in packet["data"] if not row["is_stale"]]}
            packet = {**packet,"note":" · ".join(filter(None,(packet.get("note"),"自选快速筛选 · 主力净额未随报价返回")))}
        elif query.scope == "board":
            packet = await self.get(mode, "members", 300, query.board, defer=mode == "live")
            if mode == "live" and packet["data"] is not None:
                clock = await self.clock(mode)
                packet = self.check_snapshot_date(packet, clock)
        elif mode == "demo":
            packet = await self.get(mode, "universe", 15, tuple(sorted(query.codes)))
        else:
            clock = await self.clock(mode)
            packet = await self.market_universe(clock)
        if packet["data"] is None:
            return packet
        current = clock["time"] if clock and clock["active"] and not packet["is_stale"] else None
        return {**packet, "data": screen(packet["data"], query, packet["market_time"], current)}

    async def ideas(self, mode, session):
        clock = await self.clock(mode, wait=False)
        today = clock["time"][:10]
        key = f"{mode}:ideas:{session}:{today}"
        start, end = WINDOWS[session]
        base = {"session":session,"window":f"{start}–{end}","items":[],"pool_size":0,"checked":0,"waiting":0,
                "pool_source":None,"pool_url":None,"pool_time":None,"pool_note":None}
        if mode == "live" and not window_open(session, clock):
            record = self.cache.lookup(key)
            history = record[1] if record else None
            archived = self.cache.history(f"live:session:{session}", 1)
            if archived and archived[0][0] == today and archived[0][1]["ranking"]:
                ranking = archived[0][1]["ranking"]
                history = {**self.local(mode, ranking, ranking["source"]),
                           "source_url":ranking["source_url"], "market_time":ranking["at"]}
            if history and history.get("data") and history["data"].get("items"):
                return {**history,"is_stale":True,"data":{**history["data"],"status":"history"}}
            status = "calendar" if clock["phase"] == "unknown" else "closed"
            return self.local(mode,{**base,"status":status},"Pulse 买入候选")
        pool = await self.get(mode, "idea_pool", 25, session, defer=mode=="live")
        base.update({"pool_source":pool["source"],"pool_url":pool["source_url"],"pool_time":pool["market_time"],
                     "pool_note":pool.get("note"),"pool_size":len(pool["data"] or [])})
        if not pool["data"]:
            status = "loading" if pool["error"] == "后台采集中" else "unavailable"
            result = {**pool,"data":{**base,"status":status}}
            if mode == "live":
                self.sessions.capture(today, session, result)
            return result
        if mode == "live" and (pool["is_stale"] and pool["error"] != "后台采集中"
                               or not fresh(pool["market_time"],clock["time"],1800)):
            result = {**pool,"is_stale":True,"data":{**base,"status":"stale"}}
            self.sessions.capture(today, session, result)
            return result

        async def evaluate():
            candidates = shortlist(session, pool["data"], clock["time"], mode=="demo")
            result = {**base,"checked":len(candidates)}
            packet = await self.quotes(mode, tuple(r["code"] for r in candidates), clock)
            quotes = {q["code"]:q for q in packet["data"] or []}
            tail_histories = (
                self.cache.history_window(
                    [f'live:quote:{r["code"]}' for r in candidates if r["code"] in quotes],
                    f"{today}T14:45",
                    f"{today}T14:57",
                    40,
                )
                if session == "tail" and mode != "demo"
                else {}
            )
            items, waiting = [], 0
            for row in candidates:
                q = quotes.get(row["code"])
                if not q:
                    continue
                previous = None
                if session == "tail" and q["market_time"]:
                    if mode == "demo":
                        previous = {"price":q["price"]/1.003,"amount":q["amount"]-4e6,
                                    "market_time":(datetime.fromisoformat(q["market_time"])-timedelta(seconds=60)).isoformat()}
                    else:
                        history = tail_histories.get(f'live:quote:{q["code"]}', ())
                        previous = prior_tail(history,q["market_time"])
                pick, wait_for_sample = rank_candidate(session,q,row,clock["time"],previous,mode=="demo")
                if pick:
                    items.append(pick)
                waiting += wait_for_sample
            items.sort(key=lambda item:(-item["score"],item["code"]))
            status = "ready" if items else "sampling" if waiting else "unavailable" if packet["error"] else "empty"
            return {**live.response({**result,"status":status,"items":items[:8],"waiting":waiting},
                                    packet["source"] or "Pulse 买入候选",packet["source_url"],packet["market_time"],packet["error"]),
                    "fetched_at":packet["fetched_at"]}

        result = await self.cache.get(key, 12, evaluate)
        if mode == "live" and not window_open(session, await self.clock(mode, wait=False)):
            if not (result["data"] and result["data"]["items"]):
                return self.local(mode,{**base,"status":"closed"},"Pulse 买入候选")
            result = {**result,"is_stale":True}
        if result["is_stale"] and result["data"]:
            return {**result,"data":{**result["data"],"status":"history"}}
        if mode == "live":
            self.sessions.capture(today, session, result)
        return result

    async def sentiment(self, mode):
        clock = await self.clock(mode)
        market, *pools = await asyncio.gather(
            self.breadth(mode, clock),
            *(self.pool(mode, kind, clock["latest_day"]) for kind in ("up","down","broken","yesterday")))
        data = market_mood(market["data"] or {}, *(p["data"] for p in pools))
        if mode=="live" and (clock["active"] or data.get("amount") is None):
            index_packet=await self.quotes(mode,("sh000001","sz399001"),clock)
            indices={r["code"]:r for r in index_packet.get("data") or [] if not r.get("is_stale")
                     and (r.get("market_time") or "")[:10]==clock["latest_day"]}
            sh,sz=indices.get("sh000001"),indices.get("sz399001")
            if sh and sz and data.get("amount") is None and all(release42.finite(r.get("amount")) is not None for r in (sh,sz)):
                data.update(amount=sh["amount"]+sz["amount"],amount_source="上证指数与深证成指报价成交额合计")
            covered=data.get("covered") or 0
            if (clock["active"] and sh and not market["is_stale"] and covered and covered==data.get("total")
                    and (sh.get("pct") or 0)>0 and (data.get("down") or 0)/covered>.7):
                data["divergence"]="上证指数上涨，全市场超过七成个股下跌"
        return {**self.local(mode, data, "全市场涨跌与涨跌停池"),
                "market_time":market["market_time"], "is_stale":all(p["is_stale"] for p in (market, *pools)),
                "data":{**data, "sources":dict(zip(("breadth","up","down","broken","yesterday"),
                        [{k:p.get(k) for k in ("source","source_url","fetched_at","market_time","is_stale","error","note")} for p in (market,*pools)]))}}

    def local(self, mode, data, source, error=None):
        return {**live.response(data, "离线演示样本" if mode=="demo" else source, None), "mode":mode,
                "fetched_at":now().isoformat(timespec="seconds"), "schema_version":"1.0", "cached":False,
                "is_stale":bool(error), "error":error}

    async def roles(self, mode, board, kind, period, order):
        members, ranking, clock = await asyncio.gather(
            self.get(mode, "members", 300, board), self.sectors(mode,kind,period,order), self.clock(mode))
        if not members["data"]:
            return members
        rows = [r for r in members["data"] if r["pct"] is not None and r["amount"] is not None and r["amount"]>0]
        candidates = sorted(rows, key=lambda r: r["amount"], reverse=True)[:8]
        candidates += [r for r in sorted(rows, key=lambda r:r["pct"], reverse=True)[:4] if r not in candidates]
        ordered = [r["code"] for r in candidates]
        # Limit the daily-bar requests and individual fund history to a clearly disclosed sample.
        bars = {}
        for offset in range(0, len(ordered), 6):
            batch = ordered[offset:offset+6]
            out = await asyncio.gather(*(self.get(mode, "kline", 900, c, "day", "qfq", 32) for c in batch))
            for c, p in zip(batch,out):
                if p["data"] and not p["is_stale"]:
                    # Compare completed daily sessions consistently, including after the close.
                    bars[c] = [r for r in p["data"]["items"] if r["t"][:10] < clock["time"][:10]]
        flow_rows = sorted(candidates, key=lambda r: r["pct"])[:4]
        flows = await asyncio.gather(*(self.get(mode, "stock_flow", 900, r["code"], "day") for r in flow_rows))
        funds = {r["code"]:p["data"] for r,p in zip(flow_rows,flows) if p["data"] is not None and not p["is_stale"]}
        row = next((r for r in (ranking["data"] or {}).get("items",[]) if r["code"]==board), None)
        scores = role_scores(rows, bars, funds, row.get("pct_today") if row else None)
        return {**members, "note":"成交额前8与涨幅前4去重后计算日线，补涨资金只核对其中涨幅后4。相关性使用其余有效样本等权涨幅。",
                "data":{"roles":scores, "sample":len(ordered), "total":len(members["data"]), "price_coverage":sum(len(b)>=21 for b in bars.values()),
                        "flow_coverage":len(funds), "members":sorted(rows,key=lambda r:r["amount"],reverse=True)[:20],
                        "board_pct":row.get("pct_today") if row else None}}

    def sector_history(self, mode, board, kind, period, order):
        key = f"{mode}:ranks:{kind}:{period}:{order}"
        return [{"t":at, **row} for at, rows in reversed(self.cache.history(key, 240))
                for row in rows if row["code"]==board]

    async def tail(self, mode, codes):
        clock = await self.clock(mode)
        day = clock["latest_day"]
        samples = []
        sectors = []
        if day:
            start_at = day if mode == "demo" else f"{day}T14:45"
            end_at = f"{day}\uffff" if mode == "demo" else f"{day}T15:00\uffff"
            quote_bounds = self.cache.history_bounds([f"{mode}:quote:{code}" for code in codes], start_at, end_at)
            for code in codes:
                pair = quote_bounds.get(f"{mode}:quote:{code}")
                if not pair:
                    continue
                (from_at, start), (to_at, latest) = pair
                if not start.get("price") or start["price"] <= 0:
                    continue
                move = round((latest["price"]/start["price"]-1)*100, 2)
                amount = latest["amount"]-start["amount"] if None not in (start["amount"],latest["amount"]) else None
                samples.append({"code":code, "name":latest["name"], "move":move, "amount":amount, "pct":latest["pct"],
                                "from":from_at, "to":to_at,
                                "heat":weighted({"尾段价格变化":clip(50+move*20),
                                    "尾段成交额占比":clip(100*amount/latest["amount"]*3) if amount is not None and latest["amount"] else None},
                                    (65,35),minimum=.65)})
            rank_keys = [f"{mode}:ranks:{kind}:today:inflow" for kind in ("industry","concept","region")]
            rank_bounds = self.cache.history_bounds(rank_keys, start_at, end_at)
            for kind in ("industry","concept","region"):
                pair = rank_bounds.get(f"{mode}:ranks:{kind}:today:inflow")
                if not pair:
                    continue
                start = {r["code"]:r for r in pair[0][1]}
                for latest in pair[1][1][:3]:
                    old = start.get(latest["code"])
                    if old:
                        sectors.append({"name":latest["name"],"kind":kind,"change":latest["main_net"]-old["main_net"],
                                        "rank_delta":old["rank"]-latest["rank"],"leader":latest["leader"],"leader_code":latest.get("leader_code")})
        return self.local(mode, {"window":clock["tail"],"phase":clock["phase"],"day":day,"items":samples,
                                 "sectors":sectors,"auction":{"match_price":None,"matched_volume":None,"unmatched_volume":None}},
                          "尾盘报价与板块快照")

    def tail_samples(self, mode, key, day):
        return list(reversed([(stamp, row) for stamp,row in self.cache.history(f"{mode}:{key}", 220)
                              if stamp[:10]==day and (mode=="demo" or "14:45"<=stamp[11:16]<="15:00")]))

    async def alerts(self, mode, codes, client, pct, turnover, rapid, volume, kind):
        clock = await self.clock(mode)
        current = await self.quotes(mode, codes, clock)
        alerts_key = f"{mode}:alerts:{client}"
        recent = self.cache.history(alerts_key, 300)
        last_by_event: dict[tuple[str, str], datetime] = {}
        for _, item in recent:
            pair = (item["code"], item["event"])
            if pair not in last_by_event:
                try:
                    last_by_event[pair] = datetime.fromisoformat(item["market_time"])
                except (KeyError, TypeError, ValueError):
                    pass
        pending_records = []
        seq = 0

        def emit(code, name, event, value, threshold, unit, stamp, source, source_url, prior):
            nonlocal seq
            try:
                stamp_dt = datetime.fromisoformat(stamp)
            except (TypeError, ValueError):
                return
            pair = (code, event)
            previous_dt = last_by_event.get(pair)
            if previous_dt is not None and (stamp_dt - previous_dt).total_seconds() < 300:
                return
            last_by_event[pair] = stamp_dt
            seq += 1
            at = f"{now().isoformat()}#{seq:04d}"
            pending_records.append((alerts_key, at, {
                "id": at, "code": code, "name": name, "event": event, "value": value,
                "threshold": threshold, "unit": unit, "market_time": stamp, "source": source,
                "source_url": source_url, "previous": prior, "mode": mode,
            }, 300))

        if clock["phase"] in {"demo", "morning", "afternoon"} and not current["is_stale"]:
            self.schedule_observation(mode,codes,clock)
            loop_time = asyncio.get_running_loop().time()
            quote_rows_data = current["data"] or []
            quotes_by_code = {q["code"]: q for q in quote_rows_data}
            active_keys = [f'{mode}:quote:{r["code"]}' for r in quote_rows_data if not r["is_stale"] and r["market_time"]]
            quote_histories = self.cache.history_many(active_keys, 3) if active_keys else {}
            for row in quote_rows_data:
                t = row["market_time"]
                if row["is_stale"] or not t:
                    continue
                code = row["code"]
                k = f"{mode}:quote:{code}"
                old = next((r for stamp,r in quote_histories.get(k, ()) if stamp < t and stamp[:10]==t[:10]), None)
                signals = quote_signals(old,row,pct,turnover,rapid,volume,clock["tail"])
                daily = self.cache.lookup(f"{mode}:kline:{code}:day:qfq:120")
                if daily and daily[0]>loop_time and daily[1].get("data") and old:
                    prior_bars = [r for r in daily[1]["data"]["items"] if r["t"][:10] < t[:10]][-20:]
                    high = max((r["high"] for r in prior_bars),default=None)
                    if len(prior_bars)==20 and old["price"] <= high < row["price"]:
                        signals.append(("突破近20日高点",row["price"],high,"元"))
                for event,value,threshold,unit in signals:
                    emit(code,row["name"],event,value,threshold,unit,t,current["source"],current["source_url"],
                         old["price"] if old and event in {"短时拉升","短时下挫","尾盘价格异动","突破近20日高点"} else None)
                flow = self.cache.lookup(f"{mode}:stock_flow:{code}:minute")
                if flow and flow[0]>loop_time and flow[1].get("data"):
                    series = flow[1]["data"][-4:]
                    numbers = [r.get("main_net") for r in series]
                    last = series[-1]["t"]
                    if None not in numbers and len(numbers)==4 and last[:10]==t[:10] and abs((datetime.fromisoformat(t)-datetime.fromisoformat(last)).total_seconds())<=300:
                        change = numbers[-1]-numbers[-2]
                        if abs(change)>=2e7:
                            emit(code,row["name"],"尾盘主力资金异动" if clock["tail"] else "主力资金突变",change,2e7,"元",last,flow[1]["source"],flow[1]["source_url"],numbers[-2])
                        if all(b>a for a,b in zip(numbers,numbers[1:])):
                            emit(code,row["name"],"连续3段主力净流入",numbers[-1]-numbers[0],0,"元",last,flow[1]["source"],flow[1]["source_url"],numbers[0])
            ranks = self.cache.history(f"{mode}:ranks:{kind}:today:inflow",2)
            if len(ranks)==2 and ranks[0][0][:10]==ranks[1][0][:10]==clock["time"][:10]:
                old_ranks = {r["code"]:r for r in ranks[1][1]}
                for row in ranks[0][1]:
                    old = old_ranks.get(row["code"])
                    if not old:
                        continue
                    if row["rank_delta"] is not None and row["rank_delta"]>=5:
                        emit(row["code"],row["name"],"板块资金排名跃升",row["rank_delta"],5,"位",ranks[0][0],"东方财富采集快照",row.get("source_url"),old["rank"])
                    if None not in (row["pct"],old["pct"]) and abs(row["pct"]-old["pct"])>=1.2:
                        emit(row["code"],row["name"],"板块涨幅突变",round(row["pct"]-old["pct"],2),1.2,"%",ranks[0][0],"东方财富采集快照",row.get("source_url"),old["pct"])
                    leader = quotes_by_code.get(row["leader_code"])
                    if leader and None not in (leader["pct"],row["pct"]) and not leader["is_stale"] and leader["pct"]-row["pct"]<=-2:
                        emit(leader["code"],leader["name"],"板块领涨标的掉队",round(leader["pct"]-row["pct"],2),2,"%",leader["market_time"],"腾讯报价与东方财富板块",live.BOARD,row["pct"])
                    cached_members = self.cache.lookup(f'{mode}:members:{row["code"]}')
                    if cached_members and cached_members[0]>loop_time and cached_members[1].get("data") and row["pct"] is not None:
                        membership = {r["code"] for r in cached_members[1]["data"]}
                        for q in quote_rows_data:
                            if q["code"] in membership and not q["is_stale"] and q["pct"] is not None and abs(q["pct"]-row["pct"])>=3:
                                emit(q["code"],q["name"],"偏离所属板块",round(q["pct"]-row["pct"],2),3,"%",
                                     q["market_time"],"腾讯报价与东方财富板块",live.BOARD,row["pct"])
            if pending_records:
                self.cache.record_many(pending_records)
                self.cache.track_prefix(f"{mode}:alerts:", alerts_key, 128, exclude=("live:alerts:cloud-monitor",))
                recent = self.cache.history(alerts_key, 100)
        return self.local(mode,[r for _,r in recent[:100]],"Pulse 预警规则")


def codes_from(value, limit=WATCH_SYMBOL_LIMIT, max_length=WATCH_LIST_LIMIT):
    if len(value) > max_length:
        raise ValueError("股票代码列表过长")
    values = [x for x in value.split(",") if x.strip()]
    if len(values)>limit:
        raise ValueError(f"最多订阅 {limit} 只")
    return tuple(dict.fromkeys(map(live.symbol,values)))


def checked(code):
    try:
        return live.symbol(code)
    except ValueError as exc:
        raise HTTPException(422,str(exc)) from exc


def parse_codes(value, limit=WATCH_SYMBOL_LIMIT, max_length=WATCH_LIST_LIMIT):
    try:
        return codes_from(value, limit, max_length)
    except ValueError as exc:
        raise HTTPException(422,str(exc)) from exc


def create_app(*, database=None, transport=None, access=None, ground_volume_root=None, strategy_root=None):
    cloud = (access or os.getenv("PULSE_ACCESS", "local")) == "cloud"
    paper_enabled = not cloud or os.getenv("PULSE_PAPER_CLOUD") == "1"
    @asynccontextmanager
    async def lifespan(app):
        path = database or os.getenv("PULSE_DB") or ROOT / ".pulse" / "market.db"
        if str(path)!=":memory:":
            Path(path).resolve().parent.mkdir(parents=True, exist_ok=True)
        store = Cache(path)
        async with httpx.AsyncClient(timeout=httpx.Timeout(7, connect=4), transport=transport,
                                    headers={"User-Agent":"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"}) as client:
            app.state.market = Market(store,live.Live(client,float(os.getenv("PULSE_EM_INTERVAL","1.4"))))
            app.state.global_market = GlobalMarket(store, client)
            app.state.premarket = Premarket(app.state.market, app.state.global_market)
            app.state.premarket.import_archive(os.getenv("PULSE_BOOTSTRAP_REPORT"))
            app.state.monitor = IntradayMonitor(app.state.market, enabled=cloud,
                                               auction_feed=FuyaoAuction(client, cloud=cloud))
            app.state.ground_volume = GroundVolumeEngine(
                app.state.market, ground_volume_root if ground_volume_root is not None else os.getenv("PULSE_GROUND_VOLUME_DIR")
            )
            app.state.oversold_volume = OversoldVolumeEngine(
                app.state.market, ground_volume_root if ground_volume_root is not None else os.getenv("PULSE_GROUND_VOLUME_DIR")
            )
            inputs = StrategyInputs(strategy_root if strategy_root is not None else os.getenv("PULSE_ADVANCED_DATA_DIR"))
            app.state.flow_archive = FundFlowArchive(store.db)
            if transport is None:
                app.state.flow_archive.ensure_loaded()
            app.state.sector_live = SectorLiveFlow(app.state.market, enabled=os.getenv("PULSE_SECTOR_FLOW",os.getenv("PULSE_SCHEDULER","0")) == "1", inputs=inputs)
            app.state.capital_profiler = CapitalProfiler(app.state.market, inputs, archive=app.state.flow_archive if transport is None else None)
            app.state.hot_money = HotMoneySimulator(inputs)
            app.state.pulse_v4 = PulseV4Strategy(app.state.sector_live, app.state.hot_money, app.state.ground_volume)
            app.state.daily_lhb = DailyLhb(app.state.market, enabled=os.getenv("PULSE_LHB_SCHEDULER", os.getenv("PULSE_SCHEDULER", "0")) == "1")
            app.state.release = release42.ReleaseArchive(app.state, inputs)
            background = [asyncio.create_task(worker.loop()) for worker in (
                app.state.market.hourly, app.state.market.sessions, app.state.premarket, app.state.monitor,
                app.state.ground_volume, app.state.oversold_volume, app.state.sector_live, app.state.daily_lhb, app.state.release,
                *((app.state.market.paper,) if paper_enabled else ()))]
            try:
                yield
            finally:
                for task in background:
                    task.cancel()
                await asyncio.gather(*background, return_exceptions=True)
                await app.state.sector_live.close()
                await app.state.market.close()

    api = FastAPI(title="Pulse A 股盯盘终端", version=PULSE_VERSION, lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None if cloud else "/openapi.json")
    api.add_middleware(CloudAccess if cloud else LocalAccess)

    if not cloud:
        @api.get("/docs", include_in_schema=False)
        async def docs():
            return RedirectResponse("/openapi.json")
    def svc(req):
        return req.app.state.market

    async def advanced_clock(req):
        clock = await svc(req).clock("live", wait=False)
        current = now()
        confirmed = clock["latest_day"] == current.date().isoformat() and not clock["calendar_error"]
        return current, clock["phase"] if confirmed else "unknown"

    @api.get("/healthz", include_in_schema=False)
    async def liveness():
        release = {"status": "ok", "version": PULSE_VERSION}
        commit = os.getenv("RAILWAY_GIT_COMMIT_SHA", "")
        if re.fullmatch(r"[0-9a-f]{40}", commit):
            release["commit"] = commit
        return release

    @api.get("/api/health")
    async def release_health(req: Request):
        cache = svc(req).cache
        return {"status":"ok", "version":PULSE_VERSION, "cache_hits":cache.hits,
                "cache_misses":cache.misses, "last_fetch_ms":cache.last_fetch_ms}

    @api.get("/api/user/sync")
    async def read_backup(req: Request):
        return release42.backup(req)

    @api.post("/api/user/sync")
    async def save_backup(req: Request, payload: dict):
        return release42.backup(req, payload)

    @api.get("/api/config")
    async def config(req: Request):
        paper = svc(req).paper
        return svc(req).local("live", {"allow_demo": not cloud, "cloud": cloud,
                                      "paper_runner": {"enabled": paper_enabled, "last_tick_at": paper.last_tick_at},
                                      "scheduler": req.app.state.premarket.enabled}, "Pulse")

    @api.get("/api/monitor/status")
    async def monitor_status(req: Request):
        return svc(req).local("live", req.app.state.monitor.status(), "Pulse 云端盯盘")

    @api.get("/api/monitor/events")
    async def monitor_events(req: Request):
        rows = [r for _,r in svc(req).cache.history("live:alerts:cloud-monitor",100)]
        return svc(req).local("live", rows, "Pulse 云端异动记录")

    @api.get("/api/reports/status")
    async def reports_status(req: Request):
        return svc(req).local("live", req.app.state.premarket.status(), "Pulse 盘前报告")

    @api.get("/api/reports")
    async def reports(req: Request, limit: int = Query(60, ge=1, le=120)):
        return svc(req).local("live", req.app.state.premarket.list(limit), "Pulse 盘前档案")

    def report_markdown(req: Request, report):
        if report is None:
            raise HTTPException(404, "盘前报告尚未生成")
        etag = '"' + report["sha256"] + '"'
        rev_suffix = f"-v{report['revision']}" if report.get("revision", 1) > 1 else ""
        headers = {
            "Content-Disposition": f'attachment; filename="Pulse-Premarket-{report["day"]}{rev_suffix}.md"',
            "ETag": etag,
        }
        inm = req.headers.get("if-none-match", "")
        if etag in [part.strip() for part in inm.split(",")]:
            return Response(status_code=304, headers=headers)
        return Response(report["markdown"], media_type="text/markdown; charset=utf-8", headers=headers)

    @api.get("/api/reports/latest.md")
    async def latest_markdown(req: Request):
        return report_markdown(req, req.app.state.premarket.get())

    @api.get("/api/reports/latest")
    async def latest_report(req: Request):
        report = req.app.state.premarket.get()
        return svc(req).local("live", report, "Pulse 盘前报告", None if report else "盘前报告尚未生成，请查看调度状态")

    @api.get("/api/reports/daily-lhb")
    async def daily_lhb(req: Request, day: date | None = None, mode: Mode = "live"):
        reporter = req.app.state.daily_lhb
        today = now().date().isoformat()
        selected = day.isoformat() if day else None
        report = reporter.get(selected) if mode == "live" else None
        note = reporter.note if reporter.note_day == today and selected in (None, today) else None
        data = {"report": report, "days": reporter.list_days() if mode == "live" else [],
                "day": today, "enabled": reporter.enabled,
                "running": mode == "live" and reporter.running and selected in (None, today),
                "message": note if mode == "live" else "请在真实模式查看交易公开信息"}
        return svc(req).local(mode, data, "Pulse 收盘龙虎榜")

    @api.get("/api/reports/daily-lhb/{day}.svg")
    async def daily_lhb_svg(req: Request, day: date):
        report = req.app.state.daily_lhb.get(day.isoformat())
        if not report:
            raise HTTPException(404, "该交易日还没有可核对的龙虎榜海报")
        return Response(render_svg(report), media_type="image/svg+xml",
                        headers={"ETag": '"' + report["revision"] + '"',
                                 "Content-Security-Policy": "default-src 'none'; sandbox",
                                 "X-Content-Type-Options": "nosniff"})

    @api.get("/api/reports/briefs")
    async def briefs(req: Request, day: date | None = None):
        rows = req.app.state.release.briefs((day or now().date()).isoformat())
        return svc(req).local("live", rows, "Pulse 定时简报")

    @api.get("/api/reports/{day}.md")
    async def dated_markdown(req: Request, day: date, revision: int | None = Query(None, ge=1, le=100)):
        return report_markdown(req, req.app.state.premarket.get(day.isoformat(), revision))

    @api.get("/api/reports/{day}")
    async def dated_report(req: Request, day: date, revision: int | None = Query(None, ge=1, le=100)):
        report = req.app.state.premarket.get(day.isoformat(), revision)
        if report is None:
            raise HTTPException(404, "该交易日没有归档报告")
        return svc(req).local("live", report, "Pulse 盘前档案")

    @api.get("/api/market/indices")
    async def indices(req:Request, mode:Mode="live", refresh:bool=False):
        return await svc(req).quotes(mode,tuple(live.INDICES),refresh=refresh)

    @api.get("/api/stocks/quotes")
    async def quotes(req:Request, mode:Mode="live", codes:str=Query(default=",".join(DEFAULT_CODES),max_length=QUOTE_LIST_LIMIT),
                     refresh:bool=False):
        return await svc(req).quotes(mode,parse_codes(codes, QUOTE_SYMBOL_LIMIT, QUOTE_LIST_LIMIT),refresh=refresh)

    @api.post("/api/stocks/screen")
    async def stock_screen(req: Request, query: ScreenRequest, mode: Mode = "live"):
        return await svc(req).screen(mode, query)

    @api.get("/api/stocks/buy-candidates")
    async def buy_candidates(req: Request, session: Session = "open", mode: Mode = "live"):
        return await svc(req).ideas(mode, session)

    @api.get("/api/stocks/hourly-opportunities")
    async def hourly_opportunities(req: Request, mode: Mode = "live"):
        market = svc(req)
        rows = market.hourly.history() if mode == "live" else []
        return market.local(mode, {"rounds": rows, "running": market.hourly.running if mode == "live" else None},
                            "Pulse 小时筛选")

    @api.get("/api/strategy/top10")
    async def ranked_candidates(req: Request, slot: Literal["09:25", "14:57"] = "09:25",
                                sort: Literal["score", "win_rate", "mean_return"] = "score", mode: Mode = "live"):
        result = req.app.state.release.latest(slot,sort) if mode == "live" else {"status":"live_only","items":[],"slot":slot}
        return svc(req).local(mode,result,"Pulse 竞价时点档案")

    @api.get("/api/strategy/ground-volume-top20")
    async def ground_volume_top20(
        req: Request, slot: Literal["latest", "14:45", "15:15"] = "latest", mode: Mode = "live",
    ):
        if mode == "demo":
            data = {"status": "live_only", "stale": False, "result": None, "expected_slot": None,
                    "scheduled_slots": ["14:45", "15:15"], "error": None}
        else:
            data = req.app.state.ground_volume.results(now(), slot)
        packet = svc(req).local(mode, data, "Pulse 地量严选")
        packet["is_stale"] = data["stale"]
        packet["cached"] = data["result"] is not None
        packet["market_time"] = data["result"]["as_of"] if data["result"] else None
        return packet

    @api.get("/api/strategy/oversold-volume")
    async def oversold_volume_top20(req: Request, slot: Literal["latest", "15:15"] = "latest", mode: Mode = "live"):
        if mode == "demo":
            data = {"status": "live_only", "stale": False, "result": None, "expected_slot": None,
                    "scheduled_slots": ["15:15"], "error": None}
        else:
            data = req.app.state.oversold_volume.results(now(), slot)
        packet = svc(req).local(mode, data, "Pulse 超跌地量收盘核验")
        packet["is_stale"] = data["stale"]
        packet["cached"] = data["result"] is not None
        packet["market_time"] = data["result"]["as_of"] if data["result"] else None
        return packet

    @api.get("/api/market/global")
    async def global_quotes(req: Request, mode: Mode = "live"):
        market = svc(req)
        if mode == "demo":
            return market.local(mode, None, "Yahoo Finance", "切换真实模式以读取外盘行情")
        data = await req.app.state.global_market.snapshot(now())
        return market.local(mode, data, "Yahoo Finance / 新浪财经")

    @api.get("/api/sectors/live-flow")
    async def sector_live_flow(
        req: Request, kind: Literal["industry", "concept"] = "industry",
        board: str | None = Query(None, pattern=r"^BK[0-9]{4}$"), mode: Mode = "live",
    ):
        if mode == "demo":
            return svc(req).local(mode, {"status": "live_only", "items": [], "series": [], "covered": 0}, "Pulse")
        current, phase = await advanced_clock(req)
        collecting = phase in {"morning", "afternoon", "close_auction"}
        engine = req.app.state.sector_live
        if collecting or phase == "closed" and "15:00" <= current.strftime("%H:%M") <= "15:02":
            engine.request(kind, current)
        data = engine.payload(kind, current, collecting)
        data["phase"] = phase
        # Bound by known board membership in the displayed snapshot.
        if board:
            data["drilldown"] = await engine.members(board, current, collecting) if any(
                row["code"] == board for row in data["items"]) else {"status": "waiting", "items": []}
        packet = svc(req).local(mode, data, data.get("source", "Pulse 板块资金"))
        packet["market_time"] = data.get("market_time")
        packet["is_stale"] = data["status"] in {"stale", "archive", "unverified"}
        packet["cached"] = bool(data["items"])
        return packet

    @api.get("/api/stocks/{code}/capital-profile")
    async def capital_profile(req: Request, code: str, mode: Mode = "live"):
        code = checked(code)
        if mode == "demo":
            return svc(req).local(mode, None, "Pulse 资金画像", "切换到真实模式读取资金证据")
        data = await req.app.state.capital_profiler.report(code, now())
        return svc(req).local(mode, data, "交易公开信息与市场形态")

    @api.get("/api/strategy/hot-money-sim")
    async def hot_money_sim(req: Request, mode: Mode = "live", codes: str = Query("", max_length=600)):
        if mode == "demo":
            return svc(req).local(mode, None, "Pulse 风格模拟", "切换到真实数据模式")
        current, phase = await advanced_clock(req)
        data = await req.app.state.hot_money.report(current, phase in {"morning", "afternoon"}, parse_codes(codes, 50, 600))
        return svc(req).local(mode, data, "Pulse 规则回放")

    @api.get("/api/strategy/pulse-v4")
    async def pulse_v4(req: Request, mode: Mode = "live"):
        if mode == "demo":
            return svc(req).local(mode, {"status": "live_only", "items": []}, "Pulse")
        current, phase = await advanced_clock(req)
        data = await req.app.state.pulse_v4.report(current, phase in {"morning", "afternoon"})
        return svc(req).local(mode, data, "Pulse 四维融合")

    @api.get("/api/stocks/session-journal")
    async def session_journal(req: Request, mode: Mode = "live"):
        market = svc(req)
        return market.local(mode, market.sessions.history() if mode == "live" else [], "本地候选档案")

    @api.get("/api/paper/account")
    async def paper_account(req: Request):
        market = svc(req)
        return market.local("live", market.paper.status(now()), "本地模拟账户")

    @api.get("/api/stocks/{code}/kline")
    async def kline(req:Request,code:str,mode:Mode="live",period:Period="day",
                    adjust:Literal["qfq","hfq","none"]="qfq",count:int=Query(120,ge=1,le=320)):
        return await svc(req).bars(mode,checked(code),period,adjust if adjust!="none" else "",count)

    @api.get("/api/stocks/{code}/indicators")
    async def stock_indicators(req: Request, code: str, mode: Mode = "live"):
        code, market = checked(code), svc(req)
        clock = await market.clock(mode)
        quotes, bars, flow = await asyncio.gather(market.quotes(mode,(code,),clock),
            market.bars(mode,code,"m1","",120), market.get(mode,"stock_flow",90,code,"minute"))
        quote = next((r for r in quotes.get("data") or [] if r["code"]==code), {})
        stamp = release42.timestamp(quote.get("market_time"))
        extras = {}
        if stamp and not flow.get("is_stale"):
            for row in reversed(flow.get("data") or []):
                if release42.present_time(row.get("t"),stamp,age=120):
                    extras["main_net"] = row.get("main_net")
                    break
        current_time = now()
        if stamp and mode == "live" and stamp.date() == current_time.date():
            archive, _ = await req.app.state.hot_money.snapshot(current_time)
            if isinstance(archive,dict) and release42.present_time(archive.get("as_of"),stamp,age=120):
                for row in archive.get("items") or []:
                    if isinstance(row,dict) and row.get("code")==code and release42.present_time(row.get("observed_at"),stamp,age=120):
                        micro = row.get("micro_indicators")
                        if isinstance(micro,dict):
                            extras.update({k:micro.get(k) for k in ("retail_delta_pct","dark_net","sentiment","chip_profit_pct","auction_match_ratio")})
                        break
        items = release42.matrix(quote, (bars.get("data") or {}).get("items",[]) if not bars.get("is_stale") else [], extras)
        packet = market.local(mode, {"items":items, "coverage":sum(r["value"] is not None for r in items),
            "bullish":sum(r["bullish"] is True for r in items)}, "报价、分钟线与时点资金")
        return {**packet,"market_time":quote.get("market_time"),"is_stale":quotes["is_stale"] or quote.get("is_stale",True)}

    @api.get("/api/stocks/{code}/fund-flow")
    async def stock_flow(req:Request,code:str,mode:Mode="live",span:Literal["minute","day"]="minute"):
        market = svc(req)
        code = checked(code)
        job = market.get(mode, "stock_flow", 90 if span == "minute" else 600, code, span)
        if mode == "demo":
            return await job
        packet, clock = await asyncio.gather(job, market.clock(mode))
        if span == "day":
            archive = req.app.state.flow_archive
            cutoff = clock["latest_day"] or clock["time"][:10]
            merged = archive.merge_stock_daily(code, packet.get("data"), cutoff)
            if merged:
                meta = archive.status()
                up_to_date = bool(clock["latest_day"] and merged[-1]["t"] == clock["latest_day"])
                packet = {
                    **packet,
                    "data": merged,
                    "source": packet.get("source") or meta.get("source") or "新浪财经个股资金（180日）",
                    "source_url": packet.get("source_url") or meta.get("source_url"),
                    "market_time": merged[-1]["t"],
                    "is_stale": False if (not packet.get("error") or up_to_date) else packet.get("is_stale", True),
                    "error": None if (not packet.get("error") or up_to_date) else packet.get("error"),
                }
        return describe_flow(packet, clock, span)

    @api.get("/api/sectors/ranking")
    async def rankings(req:Request,mode:Mode="live",kind:Kind="industry",period:Span="today",order:Direction="inflow"):
        return await svc(req).sectors(mode,kind,period,order)

    @api.get("/api/sectors/fund-flow")
    async def sector_flow(req:Request,mode:Mode="live",kind:Kind="industry",period:Span="today",order:Direction="inflow",
                          board:str|None=Query(None,pattern=r"^BK[0-9]{4}$"),
                          span:Literal["minute","day"]="minute",
                          name:str|None=Query(None,max_length=50)):
        market = svc(req)
        if board is None:
            return await market.sectors(mode,kind,period,order)
        if span == "minute":
            data = market.sector_history(mode,board,kind,period,order)
            return market.local(mode,data,"Pulse 采集快照")
        if mode == "demo":
            return await market.get("demo", "sector_flow_day", 300, board)
        packet, clock = await asyncio.gather(market.get("live", "sector_flow_day", 900, board), market.clock("live"))
        if packet.get("data"):
            return describe_flow(packet, clock, "day")
        board_name = name
        if not board_name:
            cached = market.cache.lookup(f"live:sectors:{kind}:{period}:{order}")
            if cached and cached[1].get("data"):
                hit = next((r for r in cached[1]["data"].get("items") or [] if r.get("code") == board), None)
                board_name = hit.get("name") if hit else None
        cutoff = clock["latest_day"] or clock["time"][:10]
        sec, rows = req.app.state.flow_archive.sector_series(board=board, name=board_name, cutoff_day=cutoff)
        if rows:
            meta = req.app.state.flow_archive.status()
            archived = {
                **market.local("live", rows, meta.get("source") or "新浪财经板块资金（180日）"),
                "source_url": meta.get("source_url"),
                "market_time": rows[-1]["t"],
            }
            return describe_flow(archived, clock, "day")
        return packet

    @api.get("/api/fund-flow/archive")
    async def fund_flow_archive(
        req: Request,
        mode: Mode = "live",
        kind: Literal["industry", "concept", "stock"] = "industry",
        window: int = Query(20, ge=5, le=180),
        order: Direction = "inflow",
        limit: int = Query(30, ge=1, le=100),
        target: str | None = Query(None, pattern=r"^[a-zA-Z0-9_-]{1,32}$"),
    ):
        if window not in (5, 20, 60, 180):
            raise HTTPException(422, "仅支持 5 / 20 / 60 / 180 交易日窗口")
        market = svc(req)
        if mode == "demo":
            return market.local(mode, {"status": "live_only", "items": [], "meta": {"available": False}}, "Pulse 180日资金档案")
        clock = await market.clock("live", wait=False)
        cutoff = clock["latest_day"] or clock["time"][:10]
        archive = req.app.state.flow_archive
        if target:
            norm_stock = None
            try:
                norm_stock = live.symbol(target)
            except ValueError:
                norm_stock = None
            if norm_stock and archive.ensure_loaded() and norm_stock in archive.stocks:
                series = archive.stock_series(norm_stock, cutoff)
                summary = archive.stock_summary(norm_stock, cutoff)
                meta = archive.status()
                pkt = market.local(mode, {"status": "available", "kind": "stock", "summary": summary, "series": series, "meta": meta},
                                   meta.get("source", "Pulse 180日资金档案"))
                pkt["source_url"] = meta.get("source_url")
                pkt["market_time"] = series[-1]["t"] if series else None
                return pkt
            sec, rows = archive.sector_series(board=target, cutoff_day=cutoff)
            meta = archive.status()
            pkt = market.local(mode, {
                "status": "available" if rows else "empty",
                "kind": sec["kind"] if sec else kind,
                "sector": {k: sec.get(k) for k in ("id", "name", "em_code", "leader_code", "leader_name")} if sec else None,
                "series": rows,
                "meta": meta,
            }, meta.get("source", "Pulse 180日资金档案"))
            pkt["source_url"] = meta.get("source_url")
            pkt["market_time"] = rows[-1]["t"] if rows else None
            return pkt
        data = archive.rankings(kind=kind, window=window, order=order, cutoff_day=cutoff, limit=limit)
        meta = data.get("meta") or {}
        pkt = market.local(mode, data, meta.get("source") or "Pulse 180日资金档案")
        pkt["source_url"] = meta.get("source_url")
        pkt["market_time"] = data.get("as_of")
        return pkt

    @api.get("/api/sectors/{board}/roles")
    async def roles(req:Request,board:str,mode:Mode="live",kind:Kind="industry",period:Span="today",order:Direction="inflow"):
        if len(board)!=6 or not board.startswith("BK") or not board[2:].isascii() or not board[2:].isdigit():
            raise HTTPException(422,"无效板块代码")
        return await svc(req).roles(mode,board,kind,period,order)

    @api.get("/api/market/sentiment")
    async def sentiment(req:Request,mode:Mode="live"):
        return await svc(req).sentiment(mode)

    @api.get("/api/stocks/limit-up")
    async def limit_up(req:Request,mode:Mode="live",kind:Pool="up",day:date|None=None):
        return await svc(req).pool(mode,kind,day.isoformat() if day else None)

    @api.get("/api/news")
    async def news(req:Request,mode:Mode="live"):
        return await svc(req).get(mode,"news",180)

    @api.get("/api/stocks/{code}/announcements")
    async def announcements(req:Request,code:str,mode:Mode="live"):
        return await svc(req).get(mode,"announcements",600,checked(code))

    @api.get("/api/tail")
    async def tail(req:Request,mode:Mode="live",codes:str=Query(default=",".join(DEFAULT_CODES),max_length=WATCH_LIST_LIMIT)):
        return await svc(req).tail(mode,parse_codes(codes))

    @api.get("/api/alerts")
    async def alerts(req:Request,mode:Mode="live",codes:str=Query(default=",".join(DEFAULT_CODES),max_length=WATCH_LIST_LIMIT),
                     client:str=Query("default",pattern=r"^[a-zA-Z0-9_-]{1,64}$"),pct:float=Query(3,ge=.1,le=50),
                     turnover:float=Query(5,ge=.1,le=100),rapid:float=Query(1,ge=.1,le=25),
                     volume:float=Query(2.5,ge=1,le=100),kind:Kind="industry"):
        return await svc(req).alerts(mode,parse_codes(codes),client,pct,turnover,rapid,volume,kind)

    @api.get("/api/system/health")
    async def health(req:Request,mode:Mode="live"):
        market=svc(req)
        clock=await market.clock(mode)
        return market.local(mode,{**clock,"skill_version":"3.10.4","push":"/ws/market","status":"running","quote_interval_s":quote_interval(mode,clock)},
                            "Pulse 行情服务",clock["calendar_error"])

    @api.websocket("/ws/market")
    async def stream(ws:WebSocket):
        mode=ws.query_params.get("mode","live")
        try:
            codes = codes_from(ws.query_params.get("codes", ",".join(DEFAULT_CODES)), QUOTE_SYMBOL_LIMIT, QUOTE_LIST_LIMIT)
            if mode not in ("demo", "live"):
                raise ValueError
        except ValueError:
            await ws.close(code=1008)
            return
        await ws.accept()
        market = ws.app.state.market
        refresh = False
        last_refresh = -10.0
        loop = asyncio.get_running_loop()
        controls = ControlRate()
        try:
            while True:
                clock = await market.clock(mode, wait=False)
                interval = quote_interval(mode, clock)
                market.schedule_observation(mode,tuple(c for c in codes if c not in live.INDICES),clock)
                indices_data,quotes_data = await asyncio.gather(
                    market.quotes(mode, tuple(live.INDICES), clock, refresh=refresh, show_saved=True),
                    market.quotes(mode, codes, clock, refresh=refresh, show_saved=True))
                await ws.send_json({"mode":mode,"clock":{**clock, "quote_interval_s":interval},"codes":codes,
                                    "indices":indices_data,"quotes":quotes_data})
                refresh = False
                pending = "后台采集中" in (clock["calendar_error"], indices_data["error"], quotes_data["error"])
                deadline = loop.time() + (1 if pending else interval)
                while (remaining := deadline - loop.time()) > 0:
                    try:
                        event = await asyncio.wait_for(ws.receive(), timeout=remaining)
                        if event["type"] == "websocket.disconnect":
                            return
                        raw = event.get("text")
                        if not controls.allow(loop.time()):
                            await ws.close(code=1008)
                            return
                        if raw is None:
                            await ws.close(code=1003)
                            return
                        if len(raw.encode("utf-8")) > WS_MESSAGE_LIMIT:
                            await ws.close(code=1009)
                            return
                        message = json.loads(raw)
                        if not isinstance(message, dict):
                            continue
                        if message.get("type") == "ping":
                            await ws.send_json({"type":"pong"})
                            continue
                        if message.get("type") == "subscribe" and isinstance(message.get("codes"), str):
                            updated = codes_from(message["codes"], QUOTE_SYMBOL_LIMIT, QUOTE_LIST_LIMIT)
                            if updated != codes:
                                codes = updated
                                break
                        elif message.get("type") == "refresh":
                            now_ts = loop.time()
                            if now_ts - last_refresh >= 3.0:
                                last_refresh = now_ts
                                refresh = True
                                break
                    except TimeoutError:
                        break
                    except (ValueError, RecursionError):
                        continue
        except (WebSocketDisconnect,RuntimeError):
            return

    dist = ROOT / "frontend" / "dist"
    if dist.is_dir():
        api.mount("/",StaticFiles(directory=dist,html=True),name="frontend")
    return api


app = create_app()
