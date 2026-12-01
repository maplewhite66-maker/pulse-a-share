#!/usr/bin/env python3
"""Fetch and verify 180 real exchange trading days of A-share stock & sector fund flows."""
from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import math
import re
import sys
from datetime import datetime
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.adapters.live import QUOTE, quote_rows, symbol
from backend.services.clock import SH
from backend.services.premarket import SAMPLE
from backend.services.screener import RISK_NAME

OUT_PATH = ROOT / "backend" / "data" / "fund_flow_180d.json.gz"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
SINA_STOCK_FLOW = "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/MoneyFlow.ssl_qsfx_zjlrqs"
SINA_BK_LIST = "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/MoneyFlow.ssl_bkzj_bk"
SINA_BK_FLOW = "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/MoneyFlow.ssl_bkzj_zjlrqs"
SZSE_CAL = "https://www.szse.cn/api/report/exchange/onepersistenthour/monthList"
EM_DATACENTER = "https://datacenter-web.eastmoney.com/api/data/v1/get"

CORE_STOCKS = (
    "sh601138", "sz300750", "sz002594", "sh688256", "sh600519", "sz000001",
    *SAMPLE.keys(),
    "sh600036", "sh601318", "sh600900", "sz000858", "sz000333", "sh600030",
    "sz300059", "sh688981", "sh688041", "sz002475", "sh603259", "sh601012",
    "sz002230", "sh601127", "sz000977", "sh603019", "sz300502", "sz300394",
    "sh601398", "sh601288", "sh601988", "sh601088", "sh600941", "sh601728",
    "sh601857", "sh600028", "sh601668", "sh601766", "sh601919", "sh600050",
    "sz000651", "sz000725", "sz002415", "sz002371", "sh688012", "sh688111",
    "sz300274", "sz300124", "sz300760", "sz300015", "sh600887", "sh603288",
    "sh600436", "sh600660", "sh600309", "sh600406", "sh600089", "sz002028",
    "sh601601", "sh601628", "sh601688", "sh601211", "sz000776", "sh600999",
    "sz002714", "sh600585", "sh601899", "sh603993", "sh600111", "sz002460",
    "sz002466", "sh600489", "sh600547", "sz000792", "sh600989", "sh601225",
    "sh600019", "sh600104", "sz000625", "sh601633", "sz002920", "sh603501",
    "sh688008", "sz002049", "sh600745", "sz002241", "sz300433", "sh601100",
    "sz002050", "sh600031", "sz000157", "sz000425", "sh601799", "sh688169",
    "sh688036", "sh688223", "sh688599", "sz300450", "sz002074", "sz002812",
    "sz300408", "sz002138", "sz002916", "sh600183", "sz000063", "sh600522",
    "sh600498", "sz300628", "sz300418", "sh600570", "sh600588", "sz002410",
    "sz300033", "sh603444", "sz002555", "sz300413", "sh601888", "sh600754",
)


def num(val, default=0.0):
    try:
        v = float(val)
        return v if math.isfinite(v) else default
    except (TypeError, ValueError):
        return default


def norm_board_name(name: str) -> str:
    return re.sub(r"(?:行业|概念|板块|Ⅱ|Ⅲ|Ⅰ|\s)+$", "", (name or "").strip())


async def get_json(client: httpx.AsyncClient, url: str, params: dict, referer: str, retries: int = 3):
    for attempt in range(retries):
        try:
            res = await client.get(url, params=params, headers={"Referer": referer})
            res.raise_for_status()
            return res.json()
        except Exception:
            if attempt == retries - 1:
                raise
            await asyncio.sleep(0.4 * (attempt + 1))


async def fetch_180_sessions(client: httpx.AsyncClient, cutoff_day: str) -> list[str]:
    cutoff = datetime.strptime(cutoff_day, "%Y-%m-%d").date()
    months = []
    year, month = cutoff.year, cutoff.month
    for _ in range(14):
        months.append((year, month))
        month -= 1
        if month == 0:
            month = 12
            year -= 1
    days = set()
    for y, m in months:
        payload = await get_json(client, SZSE_CAL, {"month": f"{y}-{m:02d}"}, "https://www.szse.cn/")
        for row in payload.get("data") or []:
            if str(row.get("jybz")) == "1" and row["jyrq"] <= cutoff_day:
                days.add(row["jyrq"])
    ordered = sorted(days)
    if len(ordered) < 180:
        raise RuntimeError(f"Expected >=180 trading days, got {len(ordered)}")
    return ordered[-180:]


async def fetch_em_board_map(client: httpx.AsyncClient) -> dict[str, str]:
    mapping: dict[str, str] = {}
    # 1. Eastmoney Datacenter RPT_INDUSTRY_INDEX
    try:
        for page in (1, 2):
            payload = await get_json(
                client,
                EM_DATACENTER,
                {"reportName": "RPT_INDUSTRY_INDEX", "columns": "BOARD_CODE,BOARD_NAME,CONCEPT_CODE,CONCEPT_NAME",
                 "pageSize": 500, "pageNumber": page},
                "https://data.eastmoney.com/",
            )
            for row in (payload.get("result") or {}).get("data") or []:
                for ck, nk in (("BOARD_CODE", "BOARD_NAME"), ("CONCEPT_CODE", "CONCEPT_NAME")):
                    c, n = row.get(ck), row.get(nk)
                    if isinstance(c, str) and re.fullmatch(r"BK\d{4}", c) and isinstance(n, str) and n.strip():
                        mapping.setdefault(n.strip(), c)
                        mapping.setdefault(norm_board_name(n), c)
    except Exception:
        pass

    # 2. Live production Pulse sector rankings (if reachable) for active BKxxxx codes
    try:
        for kind in ("industry", "concept"):
            for period in ("today", "5d", "10d"):
                for order in ("inflow", "outflow"):
                    r = await client.get(
                        "https://pulse-a-share-production.up.railway.app/api/sectors/ranking",
                        params={"kind": kind, "period": period, "order": order},
                        timeout=6.0,
                    )
                    if r.status_code == 200:
                        for item in ((r.json().get("data") or {}).get("items") or []):
                            c, n = item.get("code"), item.get("name")
                            if isinstance(c, str) and re.fullmatch(r"BK\d{4}", c) and isinstance(n, str) and n.strip():
                                mapping.setdefault(n.strip(), c)
                                mapping.setdefault(norm_board_name(n), c)
    except Exception:
        pass
    return mapping


async def main():
    today = datetime.now(SH).date().isoformat()
    async with httpx.AsyncClient(headers={"User-Agent": UA}, timeout=httpx.Timeout(12, connect=5)) as client:
        print("1. Fetching 180 verified SZSE trading days up to", today)
        sessions = await fetch_180_sessions(client, today)
        day_to_idx = {d: i for i, d in enumerate(sessions)}
        print(f"   Sessions: {sessions[0]} .. {sessions[-1]} ({len(sessions)} trading days)")

        print("2. Fetching board metadata & BKxxxx cross-mapping...")
        em_map = await fetch_em_board_map(client)
        ind_boards = await get_json(client, SINA_BK_LIST, {"page": 1, "num": 100, "sort": "netamount", "asc": 0, "fenlei": 0}, "https://finance.sina.com.cn/")
        con_boards = await get_json(client, SINA_BK_LIST, {"page": 1, "num": 200, "sort": "netamount", "asc": 0, "fenlei": 1}, "https://finance.sina.com.cn/")
        csrc_boards = await get_json(client, SINA_BK_LIST, {"page": 1, "num": 200, "sort": "netamount", "asc": 0, "fenlei": 2}, "https://finance.sina.com.cn/")

        selected_boards = [(0, "industry", b) for b in ind_boards] + [(1, "concept", b) for b in con_boards[:112]]
        sem = asyncio.Semaphore(8)

        async def load_sector(cate_type: int, kind: str, meta: dict):
            cat = str(meta["category"]).strip()
            name = str(meta["name"]).strip()
            async with sem:
                rows = await get_json(
                    client, SINA_BK_FLOW,
                    {"page": 1, "num": 195, "sort": "opendate", "asc": 0, "bankuai": f"{cate_type}/{cat}"},
                    "https://finance.sina.com.cn/",
                )
            by_idx = {}
            for r in rows if isinstance(rows, list) else []:
                d = r.get("opendate")
                if d in day_to_idx:
                    idx = day_to_idx[d]
                    by_idx[idx] = [
                        idx,
                        round(num(r.get("r0_net")), 2),
                        round(num(r.get("netamount")), 2),
                        round(num(r.get("r0_ratio")) * 100, 4),
                        round(num(r.get("avg_changeratio")) * 100, 3),
                    ]
            series = [by_idx[i] for i in sorted(by_idx)]
            if not series:
                return None
            leader = None
            try:
                leader = symbol(str(meta.get("ts_symbol") or ""))
            except ValueError:
                leader = None
            em_code = em_map.get(name) or em_map.get(norm_board_name(name))
            return {
                "id": cat,
                "kind": kind,
                "name": name,
                "em_code": em_code,
                "leader_code": leader,
                "leader_name": str(meta.get("ts_name") or "").strip() or None,
                "series": series,
            }

        print(f"3. Fetching 180-day real fund flows for {len(selected_boards)} sectors...")
        sector_results = [r for r in await asyncio.gather(*(load_sector(*item) for item in selected_boards)) if r]
        print(f"   Imported {len(sector_results)} sectors (mapped {sum(bool(s['em_code']) for s in sector_results)} BKxxxx codes)")

        # Build candidate stock universe: CORE_STOCKS + all board leaders
        stock_sector_hint: dict[str, str] = dict(SAMPLE)
        candidate_codes: list[str] = []
        seen = set()

        def push_code(raw_code: str, board_name: str | None = None):
            try:
                norm = symbol(raw_code)
            except ValueError:
                return
            if not norm.startswith(("sh60", "sh68", "sz00", "sz30")):
                return
            if board_name and norm not in stock_sector_hint:
                stock_sector_hint[norm] = board_name
            if norm not in seen:
                seen.add(norm)
                candidate_codes.append(norm)

        for c in CORE_STOCKS:
            push_code(c)
        for b_list in (ind_boards, csrc_boards, con_boards):
            for b in b_list:
                if b.get("ts_symbol"):
                    push_code(str(b["ts_symbol"]), str(b.get("name") or "").strip())
                if len(candidate_codes) >= 270:
                    break

        # Verify stock names via Tencent quotes and exclude ST/delisting
        verified_names: dict[str, str] = {}
        for offset in range(0, len(candidate_codes), 80):
            chunk = candidate_codes[offset:offset + 80]
            res = await client.get(QUOTE + ",".join(chunk), headers={"Referer": "https://gu.qq.com/"})
            for row in quote_rows(res.content.decode("gbk", "replace"), chunk):
                nm = (row.get("name") or "").strip()
                if nm and not RISK_NAME.search(nm):
                    verified_names[row["code"]] = nm

        target_stocks = [c for c in candidate_codes if c in verified_names][:240]
        print(f"4. Fetching 180-day real fund flows for {len(target_stocks)} verified A-share stocks...")

        async def load_stock(code: str):
            async with sem:
                rows = await get_json(
                    client, SINA_STOCK_FLOW,
                    {"page": 1, "num": 195, "sort": "opendate", "asc": 0, "daima": code},
                    "https://finance.sina.com.cn/",
                )
            by_idx = {}
            for r in rows if isinstance(rows, list) else []:
                d = r.get("opendate")
                if d in day_to_idx:
                    close = num(r.get("trade"), -1.0)
                    if close <= 0:
                        continue
                    idx = day_to_idx[d]
                    by_idx[idx] = [
                        idx,
                        round(num(r.get("r0_net")), 2),
                        round(num(r.get("netamount")), 2),
                        round(num(r.get("r0_ratio")) * 100, 4),
                        round(num(r.get("changeratio")) * 100, 3),
                        round(close, 3),
                        round(num(r.get("cate_na")), 2),
                    ]
            series = [by_idx[i] for i in sorted(by_idx)]
            if len(series) < 30:
                return None
            return {
                "code": code,
                "name": verified_names[code],
                "sector": stock_sector_hint.get(code),
                "series": series,
            }

        stock_results = [r for r in await asyncio.gather(*(load_stock(c) for c in target_stocks)) if r]
        total_sector_pts = sum(len(s["series"]) for s in sector_results)
        total_stock_pts = sum(len(s["series"]) for s in stock_results)
        print(f"   Imported {len(stock_results)} stocks ({total_stock_pts} daily points) + {len(sector_results)} sectors ({total_sector_pts} daily points)")

        archive = {
            "schema_version": 1,
            "generated_at": datetime.now(SH).isoformat(timespec="seconds"),
            "source": "新浪财经资金流向历史档案 / 深交所交易日历核验",
            "source_url": "https://vip.stock.finance.sina.com.cn/moneyflow/",
            "window_days": len(sessions),
            "from_day": sessions[0],
            "to_day": sessions[-1],
            "sessions": sessions,
            "sector_fields": ["day_idx", "main_net", "net_amount", "main_pct", "pct"],
            "stock_fields": ["day_idx", "main_net", "net_amount", "main_pct", "pct", "close", "sector_net"],
            "sectors": sector_results,
            "stocks": stock_results,
        }
        OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
        raw_bytes = json.dumps(archive, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        compressed = gzip.compress(raw_bytes, compresslevel=9, mtime=0)
        OUT_PATH.write_bytes(compressed)
        digest = hashlib.sha256(compressed).hexdigest()
        print(f"5. Saved {OUT_PATH} ({len(compressed)/1024:.1f} KB gzipped, {len(raw_bytes)/1024:.1f} KB raw, sha256={digest[:16]}...)")


if __name__ == "__main__":
    asyncio.run(main())
