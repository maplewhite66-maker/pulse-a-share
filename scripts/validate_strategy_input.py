"""Validate a supplied strategy snapshot without writing to the application DB."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.services.clock import now
from backend.services.ground_volume_engine import read_snapshot, timestamp
from backend.services.oversold_volume import read_oversold_snapshot


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, help="Authorized snapshot directory (read only)")
    parser.add_argument("--day", required=True, help="Exchange session YYYY-MM-DD")
    parser.add_argument("--slot", choices=("14:45", "15:15"), default="15:15")
    parser.add_argument("--profile", choices=("startup", "oversold"), default="oversold")
    parser.add_argument("--at", help="Validation time with explicit timezone; defaults to now")
    args = parser.parse_args()
    current = timestamp(args.at) if args.at else now()
    if current is None:
        parser.error("--at must be an ISO timestamp with timezone")
    reader = read_oversold_snapshot if args.profile == "oversold" else read_snapshot
    try:
        result = reader(args.root, args.day, args.slot, current)
    except FileNotFoundError:
        print(json.dumps({"status": "input_missing", "ready": False}, ensure_ascii=False))
        return 2
    except (OSError, ValueError, TypeError, OverflowError) as exc:
        # Do not expose filesystem paths, source rows, or credentials in diagnostics.
        print(json.dumps({"status": "input_invalid", "ready": False,
                          "error_type": type(exc).__name__}, ensure_ascii=False))
        return 2
    summary = {key: result[key] for key in (
        "day", "slot", "as_of", "source", "scanned", "qualified", "diagnostics", "backtest_sessions",
    )}
    summary.update(status="validated", ready=True, profile=args.profile,
                   supplied_universe_only=True, displayed=len(result["items"]))
    print(json.dumps(summary, ensure_ascii=False, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
