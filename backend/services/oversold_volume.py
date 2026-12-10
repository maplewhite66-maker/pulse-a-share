"""Close-only oversold/low-volume research, separate from the startup strategy."""
import numpy as np

from backend.services.ground_volume_engine import (
    GroundVolumeEngine, RISK_NAME, MAINBOARD, WARMUP, BACKTEST_SESSIONS,
    arrays, backtest, features, lag, market_filters, nullable, ratio,
    read_snapshot, rolling, smooth,
)
from backend.services.clock import SH

HISTORY_KEY = "live:strategy:oversold-volume:v1"
RULE_VERSION = "oversold-close-1"


def oversold_features(data):
    filters = market_filters(data)
    covered, _, tradeable, valid_price, _ = filters
    f = features(data, filters)
    price = f["close"]
    lows = np.where(valid_price, data["low"] * data["adj_factor"], np.nan)
    highs = np.where(valid_price, data["high"] * data["adj_factor"], np.nan)
    return10 = (ratio(price, lag(price, 10)) - 1) * 100
    return20 = (ratio(price, lag(price, 20)) - 1) * 100
    drawdown60 = (1 - ratio(price, rolling(highs, 60, np.max))) * 100
    delta = price - lag(price)
    gains, losses = (smooth(np.maximum(x, 0), 6, 1 / 6) for x in (delta, -delta))
    rsi = 100 * ratio(gains, gains + losses)
    # Compare the last three lows with the preceding 20 sessions. Never use
    # an intraday projection of volume or a later disclosure to confirm a close.
    no_new_low = rolling(lows, 3, np.min) >= lag(rolling(lows, 20, np.min), 3)
    locked = (data["high"] - data["low"] < .005) & (
        (np.abs(data["close"] - data["limit_up"]) < .005)
        | (np.abs(data["close"] - data["limit_down"]) < .005)
    )
    flow = np.fmax(data["main_net"], data["dark_net"])
    safe = (
        covered & tradeable & ~data["risk_warning"] & ~data["consecutive_loss"] & ~locked
        & (data["unlock_float_pct_30d"] < 5) & (data["listed_sessions"] >= 120)
        & (data["close"] < 50) & (data["close"] >= data["low"] + .0099)
    )
    f["signal"] = (
        safe & f["history_complete"] & (return20 <= -15) & (drawdown60 >= 25)
        & (f["percentile"] <= 10) & (f["volume_ratio"] <= .45)
        & (rsi >= 15) & (rsi <= 30) & no_new_low & (flow >= 0)
    )
    f["history_ready"] = (
        covered & f["history_complete"] & np.isfinite(return20)
        & np.isfinite(drawdown60) & np.isfinite(rsi)
    )
    # Recheck risk on the planned entry session; an exit must remain possible.
    f["can_buy"] &= data["risk_warning_known"] & ~data["risk_warning"]
    f.update(return10=return10, return20=return20, drawdown60=drawdown60, rsi=rsi)
    return f


def oversold_candidate(record, sessions, as_of, slot):
    if not isinstance(record, dict):
        raise ValueError("invalid stock")
    code, name, sector = (record.get(k) for k in ("code", "name", "sector"))
    if not isinstance(code, str) or not MAINBOARD.fullmatch(code):
        return None, "non_mainboard"
    if not isinstance(name, str) or not name.strip() or not isinstance(sector, str) or not sector.strip():
        return None, "missing_identity"
    if RISK_NAME.match(name.strip()) or "退" in name:
        return None, "risk_name"
    bars = record.get("bars")
    if not isinstance(bars, list) or len(bars) > len(sessions):
        raise ValueError("invalid bars")
    data = arrays(bars, sessions, as_of)
    quote = data["quote_at"]
    if (slot != "15:15" or quote is None or data["known_at"] is None
            or quote.date() != as_of.date() or quote > data["known_at"] or quote.hour < 15):
        return None, "stale_or_missing_quote"
    f = oversold_features(data)
    if not f["history_complete"][-1]:
        return None, "insufficient_120d_history"
    if not f["covered"][-1]:
        return None, "missing_required_fields"
    if not f["signal"][-1]:
        return None, "oversold_rules_not_met"
    history = backtest(f)
    comparable = f["history_ready"][max(WARMUP, len(sessions) - 1 - BACKTEST_SESSIONS):-1]
    history.update(covered_days=int(comparable.sum()), window_days=len(comparable))
    five = history["horizons"]["5"]
    if not five["samples"]:
        return None, "no_mature_t5"
    price, low = (float(data[k][-1]) for k in ("close", "low"))
    # Research ordering uses observed outcomes, never a claimed future probability.
    # Insufficient samples and one-sided payoff samples stay out of TOP5 in the UI.
    score = five["mean_return"]
    stop = round(max(low, price * .97), 2)
    support = round(float(np.min(data["low"][-20:] * data["adj_factor"][-20:])
                          / data["adj_factor"][-1]), 2)
    return {
        "code": code, "name": name.strip()[:50], "sector": sector.strip()[:80],
        "price": price, "change_pct": float(data["pct"][-1]), "turnover": float(data["turnover"][-1]),
        "quote_at": quote.isoformat(), "volume_percentile": nullable(f["percentile"][-1]),
        "volume_vs_60d_peak": nullable(f["vs_peak"][-1]), "volume_5_60_ratio": nullable(f["volume_ratio"][-1]),
        "return_10d": nullable(f["return10"][-1]), "return_20d": nullable(f["return20"][-1]),
        "drawdown_60d": nullable(f["drawdown60"][-1]), "rsi6": nullable(f["rsi"][-1]),
        "history": history, "win_rate": five["win_rate"], "mean_return": five["mean_return"],
        "payoff_ratio": five["payoff_ratio"], "max_drawdown": history["max_drawdown"],
        "score": round(score, 8), "score_parts": {"t5_mean_return": score},
        "signals": ["20日超跌", "60日高点回撤", "120日地量", "3日未破前低"],
        "entry": [round(max(price * .99, stop + .01), 2), price],
        "s1": round(price * 1.03, 2), "s2": round(price * 1.06, 2),
        "stop": stop, "support": support, "max_position_pct": 20,
    }, None


def read_oversold_snapshot(root, day, slot, current):
    if slot != "15:15":
        raise ValueError("oversold confirmation requires a completed daily bar")
    result = read_snapshot(root, day, slot, current, evaluator=oversold_candidate)
    result.update(profile="oversold", rule_version=RULE_VERSION,
                  return_basis="gross_before_costs", ranking="t5_mean_return_desc")
    return result


class OversoldVolumeEngine(GroundVolumeEngine):
    def __init__(self, market, root=None):
        super().__init__(market, root, loader=read_oversold_snapshot, history_key=HISTORY_KEY)

    async def tick(self, current):
        current = current.astimezone(SH)
        if current.strftime("%H:%M") >= "15:15":
            await super().tick(current)

    def results(self, current, slot="latest"):
        result = super().results(current, "15:15")
        result["scheduled_slots"] = ["15:15"]
        return result
