"""Browser acceptance; synthetic rows are allowed only on a loopback test server."""
import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="http://127.0.0.1:8766")
    parser.add_argument("--screenshots", required=True)
    parser.add_argument("--synthetic", action="store_true")
    args = parser.parse_args()
    if args.synthetic and urlsplit(args.base).hostname not in {"127.0.0.1", "localhost"}:
        parser.error("synthetic fixtures may only be rendered on a loopback server")
    folder = Path(args.screenshots)
    folder.mkdir(parents=True, exist_ok=True)
    results = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        for width in (390, 1366):
            page = browser.new_page(viewport={"width": width, "height": 844})
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(args.base + "/#ground-volume", wait_until="domcontentloaded")
            panel = page.locator("#ground-volume")
            panel.get_by_role("heading", name="超跌地量 · TOP 20", exact=True).wait_for()
            panel.get_by_text("需要接入真实历史量价", exact=False).wait_for()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
            page.screenshot(path=str(folder / f"strategy-missing-{width}.png"), full_page=True)
            panel.get_by_label("筛选策略").select_option("startup")
            panel.get_by_role("heading", name="地量准备启动 · TOP 20", exact=True).wait_for()
            assert panel.get_by_label("榜单时点").locator("option[value='14:45']").count() == 1
            panel.get_by_label("筛选策略").select_option("oversold")
            assert panel.get_by_label("榜单时点").locator("option[value='14:45']").count() == 0
            if args.synthetic:
                stamp = (datetime.now(timezone.utc) - timedelta(seconds=2)).isoformat()
                day = stamp[:10]
                metrics = {"samples": 12, "win_rate": 60, "mean_return": 2, "payoff_ratio": 1.5}
                row = {
                    "rank": 1, "code": "sh600001", "name": "合成界面验收，非真实行情", "sector": "测试专用",
                    "price": 12.3, "change_pct": .8, "turnover": 1.5, "quote_at": stamp,
                    "volume_percentile": 7.5, "volume_vs_60d_peak": .1, "volume_5_60_ratio": .11,
                    "win_rate": 60, "mean_return": 2, "max_drawdown": 4, "payoff_ratio": 1.5, "score": 2,
                    "signals": ["测试卡片"], "entry": [12.2, 12.3], "s1": 12.67, "s2": 13.04,
                    "stop": 12.19, "support": 12, "max_position_pct": 20,
                    "return_10d": -12, "return_20d": -30, "drawdown_60d": 38,
                    "history": {"trigger_count": 12, "covered_days": 485, "window_days": 485,
                                "horizons": {str(h): metrics for h in (1, 3, 5, 10)}},
                }
                packet = {"data": {"status": "ready", "stale": False, "error": None,
                    "expected_slot": "15:15", "result": {"day": day, "slot": "15:15", "as_of": stamp,
                    "source": "合成界面验收，非真实行情", "items": [row], "scanned": 1, "qualified": 1,
                    "backtest_sessions": 485, "diagnostics": {"matched": 1}}},
                    "mode": "live", "source": "本地测试", "fetched_at": stamp, "is_stale": False, "error": None}
                page.route("**/api/strategy/oversold-volume?*", lambda route: route.fulfill(json=packet))
                page.reload(wait_until="domcontentloaded")
                panel.get_by_role("button", name="历史回测 TOP 5 · 1 只", exact=True).wait_for()
                panel.get_by_role("button", name="历史回测 TOP 5 · 1 只", exact=True).click()
                assert panel.locator(".ground-volume-card").count() == 1
                assert panel.locator(".ground-volume-cards").is_visible() == (width <= 700)
                assert panel.locator(".ground-volume-table").is_visible() == (width > 700)
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
                page.screenshot(path=str(folder / f"strategy-SYNTHETIC-{width}.png"), full_page=True)
            assert not errors, errors
            results.append({"width": width, "overflow": False, "page_errors": len(errors),
                            "synthetic_render_only": args.synthetic})
            page.close()
        browser.close()
    print(json.dumps(results))


if __name__ == "__main__":
    main()
