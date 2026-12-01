"""Point-in-time research observations, dated archives and private workspace backups."""
import asyncio
import hmac
import json
import logging
import os
from datetime import timedelta
import re
import time
from collections import OrderedDict, deque
from statistics import mean

from fastapi import HTTPException

from backend.services.clock import now
from backend.services.ground_volume_engine import timestamp
from backend.services.hot_money_simulator import STOCK, RISK_NAME
from backend.services.strategy_inputs import finite, safe_text, present_time

SLOTS = {"09:25":"open", "14:57":"tail"}
BRIEFS = {"08:30":"盘前简报", "12:31":"午间简报", "14:40":"尾盘简报", "16:05":"收盘简报"}
BRIEF_GRACE = timedelta(minutes=5)
BRIEF_RETRY = timedelta(seconds=30)
SYNC_SYMBOL = re.compile(r"(?:sh|sz|bj)\d{6}\Z")
AUTH_FAILURES: OrderedDict[str, deque[float]] = OrderedDict()


def rank_rows(rows, cutoff, slot, history, sort):
    output = []
    for row in rows:
        code, name = str(row.get("code","")), safe_text(row.get("name"))
        at = timestamp(row.get("market_time"))
        if not STOCK.fullmatch(code) or not name or RISK_NAME.search(name) or "退" in name:
            continue
        if not at or at > cutoff or at.date()!=cutoff.date() or at.strftime("%H:%M")!=slot:
            continue
        price,pct,amount,ratio,net = (finite(row.get(k)) for k in ("price","pct","amount","vol_ratio","main_net"))
        if not price or not 0<price<50 or pct is None or not 0<=pct<=4 or not amount or amount<=0 or not ratio or ratio<=0:
            continue
        if slot=="14:57" and (net is None or net<=0):
            continue
        sweet_gap = 1.0 - max(0.0, abs(pct - 1.8) - 1.0) * 0.25
        book = book_summary(row.get("book"))
        book_edge = max(-5.0, min(8.0, book["imbalance_pct"] * 0.16)) if book else 0.0
        score = 36*min(ratio/3,1)+32*min(amount/5e8,1)+24*max(0.2,sweet_gap)+book_edge
        win_rate = expectancy = None
        rec = history.get(code)
        if isinstance(rec,dict):
            end,known = timestamp(rec.get("sample_end")),timestamp(rec.get("known_at"))
            n,wins = rec.get("trades"),rec.get("wins")
            if end and known and end<=known<=at and end.date()<at.date() and type(n) is int and n>=20 and type(wins) is int and 0<=wins<=n:
                win_rate=round(100*wins/n,2)
                expectancy=finite(rec.get("mean_net_return_pct"))
                if win_rate >= 55 and (expectancy or 0) > 0:
                    score += min(8.0, (win_rate - 50) * 0.25 + min(3.0, expectancy))
        output.append(dict(code=code,name=name,price=price,pct=pct,score=round(min(100.0,max(0.0,score)),2),amount=amount,market_time=at.isoformat(),
                           win_rate=win_rate,mean_return=expectancy))
    return sorted((r for r in output if r[sort] is not None),key=lambda r:(-r[sort],-r["score"],-r["amount"],r["code"]))[:10]


def book_summary(book):
    if not isinstance(book,list) or len(book)!=5 or not all(isinstance(r,dict) for r in book):
        return None
    bids=[finite(r.get("bid_lots")) for r in book]
    asks=[finite(r.get("ask_lots")) for r in book]
    if any(v is None or v<0 for v in bids+asks):
        return None
    buy,sell=sum(bids),sum(asks)
    return {"bid_lots":buy,"ask_lots":sell,"imbalance_pct":round(100*(buy-sell)/(buy+sell),2)} if buy+sell else None


METRICS = (
    ("retail_delta_pct","股东户数变化","%",lambda x:x < -3),
    ("main_net","主力净额","元",lambda x:x>0),
    ("dark_net","拆单资金净额","元",lambda x:x>5e7),
    ("sentiment","市场情绪","分",lambda x:x<=38),
    ("vwap_bias","分时 VWAP 乖离","%",lambda x:0<=x<=.5),
    ("tail_ratio","尾盘量比","倍",lambda x:x>=1.25),
    ("obi","五档委比","%",lambda x:x>25),
    ("rsi6","分钟 RSI(6)","",lambda x:x<32),
    ("chip_profit_pct","筹码获利盘","%",lambda x:x>=60),
    ("auction_match_ratio","竞价匹配比","倍",lambda x:x>=1.2),
)


def rsi6(prices):
    if len(prices)<7:
        return None
    tail=prices[-7:]
    changes=[b-a for a,b in zip(tail,tail[1:])]
    total=sum(map(abs,changes))
    return 100*sum(max(0,d) for d in changes)/total if total else 50


def matrix(quote,bars,extras):
    values={k:finite(extras.get(k)) for k,*_ in METRICS}
    stamp=quote.get("market_time") or ""
    price,amount,volume=(finite(quote.get(k)) for k in ("price","amount","volume"))
    if price and amount and volume and amount>0 and volume>0:
        values["vwap_bias"]=(price*volume/amount-1)*100
    if "14:45"<=stamp[11:16]<="15:00":
        values["tail_ratio"]=finite(quote.get("vol_ratio"))
    book=book_summary(quote.get("book"))
    if book:
        values["obi"]=book["imbalance_pct"]
    values["rsi6"]=rsi6([r["close"] for r in bars if r["t"][:10]==stamp[:10] and r["t"][:16]<=stamp[:16]])
    return [{"name":name,"value":round(values[k],3) if values[k] is not None else None,"unit":unit,
             "bullish":rule(values[k]) if values[k] is not None else None} for k,name,unit,rule in METRICS]


def signals(rows):
    closes,volumes,result=[],[],[]
    day=last_rsi=None
    cum_pv=cum_vol=0.0
    last_buy=last_sell=-10
    for i,row in enumerate(rows):
        stamp,price,vol=row["t"],row["close"],row["volume"]
        if stamp[:10]!=day:
            day,closes,volumes,last_rsi=stamp[:10],[],[],None
            cum_pv=cum_vol=0.0
            last_buy=last_sell=-10
        if vol and vol>0:
            cum_pv+=price*vol
            cum_vol+=vol
        vwap=cum_pv/cum_vol if cum_vol>0 else price
        indicator=rsi6(closes[-6:]+[price])
        if indicator is not None:
            avg=sum(closes[-5:])/5
            prev=sum(closes[-6:-1])/5
            avg_vol=sum(volumes[-5:])/5
            recovers=closes[-1]<=prev and price>avg
            kind=None
            if last_rsi is not None and last_rsi<=32<indicator and i-last_buy>=3:
                kind="B1"
            elif recovers and "14:45"<=stamp[11:16]<="14:57" and vol>1.25*avg_vol and price>=vwap*.998 and i-last_buy>=4:
                kind="B3"
            elif recovers and indicator<68 and price>=vwap*.998 and vol>=.9*avg_vol and i-last_buy>=5:
                kind="B2"
            elif last_rsi is not None and last_rsi>=76>indicator and i-last_sell>=3:
                kind="S1"
            elif closes[-1]>=prev and price<avg and (price<vwap or indicator>55) and i-last_sell>=5:
                kind="S2"
            if kind:
                if kind.startswith("B"):
                    last_buy=i
                else:
                    last_sell=i
                result.append({"kind":kind,"price":price,"t":stamp})
        closes.append(price)
        volumes.append(vol)
        last_rsi=indicator
    return result


class ReleaseArchive:
    def __init__(self,state,inputs):
        self.state,self.inputs=state,inputs
        self.market=state.market

    def latest(self,slot,sort="score"):
        rows=self.market.cache.history("live:auction-rank:"+slot,1)
        if not rows:
            return {"slot":slot,"status":"waiting","items":[]}
        record=dict(rows[0][1])
        record["items"]=record.pop("rankings",{}).get(sort,[])
        return record

    def briefs(self,day):
        stamps=[day+"T"+t for t in BRIEFS]
        lookup=getattr(self.market.cache,"history_at",None)
        records=lookup("live:briefs",stamps) if lookup else dict(self.market.cache.history("live:briefs",100))
        return [{"slot":t,"title":title,"record":records.get(day+"T"+t)} for t,title in BRIEFS.items()]

    async def tick(self,current):
        slot,day=current.strftime("%H:%M"),current.date().isoformat()
        due = [(t, current.replace(hour=int(t[:2]), minute=int(t[3:]), second=0, microsecond=0)) for t in BRIEFS]
        due = [(t, scheduled) for t, scheduled in due if scheduled <= current < scheduled + BRIEF_GRACE]
        if current.weekday()>4 or (slot not in SLOTS and not due):
            return
        if slot in SLOTS:
            captured = self.latest(slot)
            if captured.get("day") == day and captured["status"] == "ready":
                return
        if slot not in SLOTS:
            slot, scheduled = due[-1]
            previous = next(item["record"] for item in self.briefs(day) if item["slot"] == slot)
            if previous:
                # Older releases archived a placeholder without a status. Only keep
                # legacy records that actually contained observations.
                status = previous.get("status")
                if status == "available" or status is None and previous.get("lines") != ["该时点暂无可核验数据"]:
                    return
                attempted = timestamp(previous.get("at"))
                if attempted and current < attempted + BRIEF_RETRY:
                    return
        clock=await self.market.clock("live")
        if (clock.get("calendar_error") or clock["phase"] in {"holiday","weekend","unknown"}
                or (clock.get("time") or "")[:10] != day):
            return
        if slot in SLOTS:
            if clock["phase"] not in {"pause","close_auction"} or clock["time"][:10]!=day:
                return
            packet=await self.market.get("live","idea_pool",5,SLOTS[slot])
            observed=now()
            cutoff=min(observed,current.replace(second=59,microsecond=999999))
            real=[r for r in packet.get("data") or [] if (t:=timestamp(r.get("market_time"))) and
                  t.date()==current.date() and t.strftime("%H:%M")==slot and t<=cutoff] if not packet.get("is_stale") else []
            archive,_=await self.inputs.read("auction-history.json",4_000_000)
            history=(archive or {}).get(slot,{})
            if not isinstance(history,dict) or not safe_text((archive or {}).get("source")):
                history={}
            ranks={key:rank_rows(real,cutoff,slot,history,key) for key in ("score","win_rate","mean_return")}
            self.market.cache.record("live:auction-rank:"+slot,day,{"day":day,"slot":slot,"status":"ready" if real else "unavailable",
                "source":packet.get("source"),"pool_size":len(packet.get("data") or []),"coverage":len(real),"rankings":ranks,
                "captured_at":observed.isoformat(timespec="seconds")},keep=90,replace=True)
            return
        lines=[]
        available = False
        observed = now()
        if not scheduled <= observed < scheduled + BRIEF_GRACE:
            return
        if slot=="08:30":
            report=self.state.premarket.get(day)
            generated = timestamp((report or {}).get("generated_at"))
            if report and generated and generated.date() == current.date() and generated <= observed:
                lines.append(report["title"]+" · "+report["generated_at"])
                available = report.get("status") in {"complete", "partial"}
                for q in (report.get("global") or {}).get("rows",[])[:3]:
                    if isinstance(q, dict) and q.get("status")=="available" and finite(q.get("pct")) is not None:
                        lines.append(f'{q["name"]} {q["pct"]:+.2f}%')
        else:
            packet=await self.market.quotes("live",("sh000001","sz399001"),clock)
            observed = now()
            if not scheduled <= observed < scheduled + BRIEF_GRACE:
                return
            for q in packet.get("data") or []:
                at = timestamp(q.get("market_time"))
                price, change = finite(q.get("price")), finite(q.get("pct"))
                if (not packet.get("is_stale") and not q.get("is_stale") and at
                        and at.date() == current.date() and at <= observed and price and price > 0 and change is not None):
                    lines.append(f'{q["name"]} {price:.2f} ({change:+.2f}%) · {at.strftime("%H:%M")}')
            available = bool(lines)
            rank=self.latest("14:57" if slot=="16:05" else "09:25")
            if rank.get("day")==day and rank["status"]=="ready":
                lines.append(f'{rank["slot"]} 时点候选 {len(rank["items"])} 只')
            if slot=="16:05":
                lines.append("龙虎榜已有当日披露" if self.state.daily_lhb.get(day) else "龙虎榜等待当日披露")
        if not available:
            lines.insert(0, "该时点暂无可核验行情，恢复窗口内继续重试")
        self.market.cache.record("live:briefs",day+"T"+slot,{
            "at":observed.isoformat(timespec="seconds"), "scheduled_for":scheduled.isoformat(timespec="seconds"),
            "late":observed >= scheduled + timedelta(minutes=1), "status":"available" if available else "unavailable",
            "attempts":(previous or {}).get("attempts", 0) + 1, "lines":lines,
        },keep=360,replace=True)

    async def loop(self):
        if os.getenv("PULSE_SCHEDULER")!="1":
            return
        while True:
            try:
                await self.tick(now())
            except Exception:
                logging.getLogger("pulse").exception("分时研究快照采集失败")
            await asyncio.sleep(5)


def _valid_backup_data(data):
    if (not isinstance(data,dict) or set(data)!={"version","watch","rules","plans"} or data["version"]!=1
            or not isinstance(data["watch"],list) or len(data["watch"])>120
            or not all(isinstance(c,str) and SYNC_SYMBOL.fullmatch(c) for c in data["watch"])
            or not isinstance(data["rules"],list) or len(data["rules"])>200
            or not isinstance(data["plans"],dict) or len(data["plans"])>500):
        return False
    seen_rules=set()
    for r in data["rules"]:
        if (not isinstance(r,dict) or not isinstance(r.get("code"),str) or not SYNC_SYMBOL.fullmatch(r["code"])
                or r["code"] in seen_rules or not isinstance(r.get("name"),str) or len(r["name"])>60
                or not isinstance(r.get("note"),str) or len(r["note"])>240
                or not isinstance(r.get("samples"),list) or len(r["samples"])>60
                or not isinstance(r.get("events"),list) or len(r["events"])>30):
            return False
        seen_rules.add(r["code"])
    for key,plan in data["plans"].items():
        budget=finite(plan.get("budget")) if isinstance(plan,dict) else None
        if (not isinstance(key,str) or not key.startswith("live:") or not SYNC_SYMBOL.fullmatch(key[5:])
                or budget is None or budget<0
                or not isinstance(plan.get("fills"),list) or len(plan["fills"])>500
                or not isinstance(plan.get("stages"),list) or len(plan["stages"])>200):
            return False
    return True


def _check_sync_auth(req,token):
    current=time.monotonic()
    peer=getattr(getattr(req,"client",None),"host",None) or "local"
    for key,limit in (("all",30),(f"ip:{peer}",8)):
        q=AUTH_FAILURES.get(key)
        if q:
            while q and q[0]<=current-60:
                q.popleft()
            if len(q)>=limit:
                AUTH_FAILURES.move_to_end(key)
                raise HTTPException(429,"同步密钥校验失败次数过多，请稍后再试")
    if hmac.compare_digest(req.headers.get("authorization","").encode(),("Bearer "+token).encode()):
        return
    for key in ("all",f"ip:{peer}"):
        q=AUTH_FAILURES.setdefault(key,deque())
        while q and q[0]<=current-60:
            q.popleft()
        q.append(current)
        AUTH_FAILURES.move_to_end(key)
    while len(AUTH_FAILURES)>1024:
        AUTH_FAILURES.popitem(last=False)
    raise HTTPException(401,"同步密钥无效")


def backup(req,payload=None):
    token=os.getenv("PULSE_SYNC_TOKEN","")
    if len(token)<32:
        raise HTTPException(503,"站点尚未配置私人同步密钥")
    _check_sync_auth(req,token)
    cache=req.app.state.market.cache
    db=cache.db
    if not getattr(cache,"_backup_ready",False):
        db.execute("CREATE TABLE IF NOT EXISTS owner_backup (id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER, payload TEXT)")
        cache._backup_ready=True
    if payload is None:
        row=db.execute("SELECT revision,payload FROM owner_backup WHERE id=1").fetchone()
        return {"revision":row[0],"data":json.loads(row[1])} if row else {"revision":0,"data":None}
    if not isinstance(payload,dict):
        raise HTTPException(422,"备份格式无效")
    revision,data=payload.get("revision"),payload.get("data")
    if type(revision) is not int or revision<0 or not _valid_backup_data(data):
        raise HTTPException(422,"备份格式无效")
    try:
        raw=json.dumps(data,ensure_ascii=False,allow_nan=False)
    except (ValueError,RecursionError):
        raise HTTPException(422,"备份包含无效数据") from None
    with db:
        if revision==0:
            changed=db.execute("INSERT OR IGNORE INTO owner_backup VALUES (1,1,?)",(raw,)).rowcount
        else:
            changed=db.execute("UPDATE owner_backup SET revision=revision+1,payload=? WHERE id=1 AND revision=?",(raw,revision)).rowcount
        if not changed:
            raise HTTPException(409,"云端已有新版本，请先读取")
    return {"revision":revision+1}
