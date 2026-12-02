"""180-trading-day verified A-share individual stock & sector fund-flow archive."""
from __future__ import annotations

from bisect import bisect_right
import gzip
import hashlib
import json
import re
from pathlib import Path

DEFAULT_ARCHIVE = Path(__file__).resolve().parents[1] / "data" / "fund_flow_180d.json.gz"
WINDOWS = (5, 20, 60, 180)


def norm_board_name(name: str | None) -> str:
    return re.sub(r"(?:行业|概念|板块|Ⅱ|Ⅲ|Ⅰ|\s)+$", "", (name or "").strip())


def _streak(values: list[float]) -> int:
    if not values or values[-1] == 0:
        return 0
    positive = values[-1] > 0
    count = 0
    for v in reversed(values):
        if (v > 0) == positive and v != 0:
            count += 1
        else:
            break
    return count if positive else -count


def _session_streak(points, end):
    # A missing exchange session ends a consecutive-day run.
    nets = []
    for point in reversed(points):
        if point[0] >= end:
            continue
        if point[0] != end - len(nets) - 1:
            break
        nets.append(point[1])
    return _streak(nets[::-1])


class FundFlowArchive:
    def __init__(self, db=None, path: Path | str | None = DEFAULT_ARCHIVE):
        self.db = db
        self.path = Path(path) if path else None
        self._loaded = False
        self.meta: dict = {}
        self.sessions: list[str] = []
        self.stocks: dict[str, dict] = {}
        self.sectors_by_id: dict[str, dict] = {}
        self.sectors_by_em: dict[str, dict] = {}
        self.sectors_by_name: dict[str, dict] = {}
        if self.db is not None:
            with self.db:
                self.db.execute(
                    "CREATE TABLE IF NOT EXISTS fund_flow_archive_meta ("
                    "id INTEGER PRIMARY KEY CHECK(id=1), from_day TEXT, to_day TEXT, "
                    "window_days INTEGER, sector_count INTEGER, stock_count INTEGER, "
                    "point_count INTEGER, sha256 TEXT, generated_at TEXT)"
                )

    def ensure_loaded(self) -> bool:
        if self._loaded:
            return bool(self.sessions)
        self._loaded = True
        if not self.path or not self.path.is_file():
            return False
        compressed = self.path.read_bytes()
        digest = hashlib.sha256(compressed).hexdigest()
        payload = json.loads(gzip.decompress(compressed))
        if not isinstance(payload, dict) or payload.get("schema_version") != 1:
            return False
        self.sessions = list(payload.get("sessions") or [])
        sector_pts = 0
        for sec in payload.get("sectors") or []:
            sid = sec["id"]
            self.sectors_by_id[sid] = sec
            if sec.get("em_code"):
                self.sectors_by_em.setdefault(sec["em_code"], sec)
            self.sectors_by_name.setdefault(sec["name"], sec)
            norm = norm_board_name(sec["name"])
            if norm:
                self.sectors_by_name.setdefault(norm, sec)
            sector_pts += len(sec.get("series") or ())
        stock_pts = 0
        for stk in payload.get("stocks") or []:
            self.stocks[stk["code"]] = stk
            stock_pts += len(stk.get("series") or ())
        total_pts = sector_pts + stock_pts
        self.meta = {
            "available": True,
            "source": payload.get("source") or "新浪财经资金流向历史档案",
            "source_url": payload.get("source_url") or "https://vip.stock.finance.sina.com.cn/moneyflow/",
            "generated_at": payload.get("generated_at"),
            "from_day": payload.get("from_day"),
            "to_day": payload.get("to_day"),
            "window_days": len(self.sessions),
            "sector_count": len(self.sectors_by_id),
            "stock_count": len(self.stocks),
            "point_count": total_pts,
            "sha256": digest,
        }
        if self.db is not None:
            with self.db:
                self.db.execute(
                    "INSERT OR REPLACE INTO fund_flow_archive_meta VALUES (1,?,?,?,?,?,?,?,?)",
                    (self.meta["from_day"], self.meta["to_day"], self.meta["window_days"],
                     self.meta["sector_count"], self.meta["stock_count"], total_pts,
                     digest, self.meta["generated_at"]),
                )
        return True

    def status(self) -> dict:
        if not self.ensure_loaded():
            return {"available": False, "window_days": 0, "sector_count": 0, "stock_count": 0, "point_count": 0}
        return dict(self.meta)

    def stock_series(self, code: str, cutoff_day: str | None = None) -> list[dict]:
        if not self.ensure_loaded() or code not in self.stocks:
            return []
        stk = self.stocks[code]
        sessions = self.sessions
        out = []
        for idx, main_net, net_amount, main_pct, pct, close, sector_net in stk["series"]:
            day = sessions[idx]
            if cutoff_day and day > cutoff_day:
                continue
            out.append({
                "t": day,
                "main_net": main_net,
                "net_amount": net_amount,
                "main_pct": main_pct,
                "pct": pct,
                "close": close,
                "sector_net": sector_net,
                "super_net": None,
                "large_net": None,
                "mid_net": None,
                "small_net": None,
            })
        return out

    def merge_stock_daily(self, code: str, live_rows: list[dict] | None, cutoff_day: str | None = None) -> list[dict]:
        by_day = {row["t"]: row for row in self.stock_series(code, cutoff_day)}
        for raw in live_rows or []:
            day = raw.get("t")
            if not isinstance(day, str) or len(day) != 10 or (cutoff_day and day > cutoff_day):
                continue
            prior = by_day.get(day, {})
            by_day[day] = {**prior, **raw}
        return [by_day[d] for d in sorted(by_day)][-180:]

    def stock_summary(self, code: str, cutoff_day: str | None = None, live_rows: list[dict] | None = None) -> dict | None:
        rows = self.merge_stock_daily(code, live_rows, cutoff_day)
        if not rows:
            return None
        stk = self.stocks.get(code)
        sessions = sorted(set(self.sessions).union(row["t"] for row in rows))
        end = bisect_right(sessions, cutoff_day or sessions[-1])
        horizons = {}
        for w in WINDOWS:
            first_day = sessions[max(0, end - w)]
            sub = [r for r in rows if r["t"] >= first_day]
            nets = [r["main_net"] for r in sub if r.get("main_net") is not None]
            inflow_days = sum(v > 0 for v in nets)
            horizons[str(w)] = {
                "days": len(nets),
                "main_net": round(sum(nets), 2) if nets else None,
                "inflow_days": inflow_days,
                "inflow_ratio": round(inflow_days / len(nets) * 100, 1) if nets else None,
            }
        recent20 = [r for r in rows if r["t"] >= sessions[max(0, end - 20)]]
        resonance_20 = sum((r.get("main_net") or 0) > 0 and (r.get("sector_net") or 0) > 0 for r in recent20)
        has_sector = any(r.get("sector_net") is not None for r in recent20)
        by_day = {r["t"]: r.get("main_net") for r in rows}
        return {
            "code": code,
            "name": stk["name"] if stk else None,
            "sector": stk.get("sector") if stk else None,
            "from_day": rows[0]["t"],
            "to_day": rows[-1]["t"],
            "covered_days": len(rows),
            "streak": _streak([by_day.get(d) or 0 for d in sessions[:end]]),
            "resonance_days_20": resonance_20 if has_sector else None,
            "windows": horizons,
        }

    def find_sector(self, *, board: str | None = None, name: str | None = None) -> dict | None:
        if not self.ensure_loaded():
            return None
        if board:
            if board in self.sectors_by_em:
                return self.sectors_by_em[board]
            if board in self.sectors_by_id:
                return self.sectors_by_id[board]
        if name:
            return self.sectors_by_name.get(name.strip()) or self.sectors_by_name.get(norm_board_name(name))
        return None

    def sector_series(self, *, board: str | None = None, name: str | None = None, cutoff_day: str | None = None) -> tuple[dict | None, list[dict]]:
        sec = self.find_sector(board=board, name=name)
        if not sec:
            return None, []
        sessions = self.sessions
        rows = []
        for idx, main_net, net_amount, main_pct, pct in sec["series"]:
            day = sessions[idx]
            if cutoff_day and day > cutoff_day:
                continue
            rows.append({
                "t": day,
                "code": sec.get("em_code") or sec["id"],
                "name": sec["name"],
                "main_net": main_net,
                "net_amount": net_amount,
                "main_pct": main_pct,
                "pct": pct,
            })
        return sec, rows[-180:]

    def rankings(self, kind: str = "industry", window: int = 20, order: str = "inflow",
                 cutoff_day: str | None = None, limit: int = 30) -> dict:
        if not self.ensure_loaded():
            return {"status": "unavailable", "items": [], "meta": self.status()}
        window = window if window in WINDOWS else 20
        sessions = self.sessions
        end = bisect_right(sessions, cutoff_day) if cutoff_day else len(sessions)
        start = max(0, end - window)
        items = []
        if kind == "stock":
            for stk in self.stocks.values():
                pts = [p for p in stk["series"] if start <= p[0] < end]
                if not pts:
                    continue
                nets = [p[1] for p in pts]
                inflow_days = sum(v > 0 for v in nets)
                res_days = sum(p[1] > 0 and p[6] > 0 for p in pts)
                compound = 1.0
                for p in pts:
                    compound *= (1.0 + p[4] / 100.0)
                items.append({
                    "code": stk["code"],
                    "name": stk["name"],
                    "sector": stk.get("sector"),
                    "days": len(pts),
                    "main_net": round(sum(nets), 2),
                    "net_amount": round(sum(p[2] for p in pts), 2),
                    "inflow_days": inflow_days,
                    "inflow_ratio": round(inflow_days / len(pts) * 100, 1),
                    "resonance_days": res_days,
                    "period_pct": round((compound - 1.0) * 100, 2),
                    "latest_close": pts[-1][5],
                    "streak": _session_streak(stk["series"], end),
                    "as_of": sessions[pts[-1][0]],
                })
        else:
            for sec in self.sectors_by_id.values():
                if sec["kind"] != kind:
                    continue
                pts = [p for p in sec["series"] if start <= p[0] < end]
                if not pts:
                    continue
                nets = [p[1] for p in pts]
                inflow_days = sum(v > 0 for v in nets)
                compound = 1.0
                for p in pts:
                    compound *= (1.0 + p[4] / 100.0)
                items.append({
                    "id": sec["id"],
                    "code": sec.get("em_code") or sec["id"],
                    "em_code": sec.get("em_code"),
                    "name": sec["name"],
                    "kind": sec["kind"],
                    "leader_code": sec.get("leader_code"),
                    "leader_name": sec.get("leader_name"),
                    "days": len(pts),
                    "main_net": round(sum(nets), 2),
                    "net_amount": round(sum(p[2] for p in pts), 2),
                    "inflow_days": inflow_days,
                    "inflow_ratio": round(inflow_days / len(pts) * 100, 1),
                    "period_pct": round((compound - 1.0) * 100, 2),
                    "streak": _session_streak(sec["series"], end),
                    "as_of": sessions[pts[-1][0]],
                })
        reverse = order == "inflow"
        items.sort(key=lambda r: (r["main_net"] if reverse else -r["main_net"]), reverse=True)
        as_of = max((r["as_of"] for r in items), default=None)
        return {
            "status": "available" if items else "empty",
            "kind": kind,
            "window": window,
            "order": order,
            "as_of": as_of,
            "total": len(items),
            "items": [{**r, "rank": i} for i, r in enumerate(items[:limit], 1)],
            "meta": self.status(),
        }
