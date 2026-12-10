"""Read-only public acceptance. Missing strategy input is reported separately."""
import argparse
import asyncio
from datetime import datetime, timezone
import hashlib
import json
import os
import re
import urllib.error
import urllib.request


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="https://pulse-a-share-production.up.railway.app")
    parser.add_argument("--expected-commit", default=os.getenv("PULSE_EXPECTED_COMMIT", ""))
    parser.add_argument("--require-strategy-ready", action="store_true")
    args = parser.parse_args()
    base = args.base.rstrip("/")
    if not re.fullmatch(r"https://[a-zA-Z0-9.-]+(?::[0-9]+)?", base):
        parser.error("--base must be an HTTPS origin without credentials, path or query")
    checks, strategies, observations = {}, {}, {}

    def get(path, headers=None):
        request = urllib.request.Request(base + path, headers=headers or {})
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.status, response.read(), response.headers
        except urllib.error.HTTPError as error:
            return error.code, error.read(), error.headers

    def data(path):
        status, raw, headers = get(path)
        assert status == 200, (path, status)
        return json.loads(raw), headers

    health, _ = data("/healthz")
    assert health["status"] == "ok" and re.fullmatch(r"[0-9a-f]{40}", health.get("commit", "")), health
    if args.expected_commit:
        assert health["commit"] == args.expected_commit, health
    observations["release"] = health
    checks["release"] = True
    clock, _ = data("/api/system/health")
    latest_day = clock["data"]["latest_day"]
    observations["session"] = {key: clock["data"].get(key) for key in ("phase", "latest_day", "calendar_error")}
    assert not clock["data"].get("calendar_error"), observations["session"]
    checks["calendar"] = True

    for path in ("/api/system/health", "/api/stocks/quotes?codes=sh600519"):
        assert get(path, {"Origin": "https://untrusted.example"})[0] == 403
    for path in ("/api/paper/account", "/docs", "/openapi.json", "/api/market/indices?mode=demo"):
        assert get(path)[0] == 403, path
    assert get("/api/user/sync")[0] in (401, 503)
    checks["http_and_private_isolation"] = True

    quotes, headers = data("/api/market/indices")
    assert "no-store" in headers.get("Cache-Control", "")
    assert len(quotes.get("data") or []) == 5
    current = datetime.now(timezone.utc)
    for row in quotes["data"]:
        stamp = row.get("market_time")
        if not row.get("is_stale"):
            assert stamp and stamp[:10] == latest_day, row
            observed = datetime.fromisoformat(stamp)
            assert observed.tzinfo is not None and (observed - current).total_seconds() <= 120
            if clock["data"].get("active"):
                assert (current - observed).total_seconds() <= 120
    observations["quotes"] = {"market_time": quotes.get("market_time"), "is_stale": quotes["is_stale"],
                              "verified_rows": sum(not r.get("is_stale") for r in quotes["data"])}
    checks["quote_time_contract"] = True

    for profile, endpoint in (("startup", "ground-volume-top20"), ("oversold", "oversold-volume")):
        doc, _ = data("/api/strategy/" + endpoint)
        snapshot = doc["data"]
        assert snapshot["status"] in {"ready", "waiting", "running", "not_configured", "input_unavailable"}
        result = snapshot.get("result")
        if snapshot["status"] == "ready":
            assert result and result["day"] == latest_day and not snapshot["stale"]
        if snapshot["status"] == "not_configured":
            assert result is None
        if result:
            stamp = datetime.fromisoformat(result["as_of"])
            assert stamp.tzinfo is not None and stamp <= datetime.now(timezone.utc)
            assert len(result["items"]) <= 20 and result["day"] <= latest_day
            assert sum(result["diagnostics"].values()) == result["scanned"]
            for row in result["items"]:
                assert row["volume_percentile"] is not None
                assert row["history"]["horizons"]["5"]["samples"] > 0
                assert "10" in row["history"]["horizons"]
            assert doc["is_stale"] == snapshot["stale"]
        strategies[profile] = {"status": snapshot["status"], "stale": snapshot["stale"],
                               "scanned": result["scanned"] if result else 0,
                               "displayed": len(result["items"]) if result else 0}
    checks["strategy_missing_data_contract"] = True

    report, _ = data("/api/reports/latest")
    if report["data"]:
        assert report["data"]["day"] <= latest_day
        status, markdown, headers = get("/api/reports/latest.md")
        assert status == 200 and hashlib.sha256(markdown).hexdigest() == headers["ETag"].removeprefix("W/").strip('"')
        observations["report"] = {k: report["data"].get(k) for k in ("day", "status", "late", "revision")}
        checks["report_hash"] = True
    else:
        checks["report_hash"] = "missing"

    async def websocket_checks():
        from websockets.asyncio.client import connect
        from websockets.exceptions import InvalidStatus
        url = base.replace("https://", "wss://", 1) + "/ws/market?codes=sh600519"
        async with connect(url, origin=base, open_timeout=15, close_timeout=5):
            pass
        try:
            async with connect(url, origin="https://untrusted.example", open_timeout=15):
                raise AssertionError("foreign WebSocket origin was accepted")
        except InvalidStatus as error:
            assert error.response.status_code == 403
    asyncio.run(websocket_checks())
    checks["websocket_isolation"] = True
    ready = strategies["oversold"]["status"] == "ready" and not strategies["oversold"]["stale"]
    print(json.dumps({"checks": checks, "observations": observations, "strategies": strategies,
                      "code_acceptance": "passed", "real_strategy_input_ready": ready}, ensure_ascii=False))
    return 0 if ready or not args.require_strategy_ready else 2


if __name__ == "__main__":
    raise SystemExit(main())
