import asyncio
import json
import logging
import sqlite3

from backend.adapters.live import Unavailable
from backend.services.clock import now


class Cache:
    def __init__(self, path):
        self.db = sqlite3.connect(path, timeout=15)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute("PRAGMA busy_timeout=15000")
        self.db.execute("CREATE TABLE IF NOT EXISTS snapshots (key TEXT PRIMARY KEY, payload TEXT, saved TEXT)")
        self.db.execute("CREATE INDEX IF NOT EXISTS idx_snapshots_saved ON snapshots(saved DESC)")
        self.db.execute("CREATE TABLE IF NOT EXISTS history (key TEXT, at TEXT, payload TEXT, PRIMARY KEY (key, at))")
        self.db.execute("CREATE TABLE IF NOT EXISTS owner_backup (id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER, payload TEXT)")
        self.db.commit()
        self._backup_ready = True
        self.hits = self.misses = 0
        self.last_fetch_ms = None
        self.entries = {}
        self.errors = {}
        self.tasks = {}
        self._prefix_keys: dict[str, set[str]] = {}
        self._trim_counts: dict[str, int] = {}
        self._snapshot_writes = 0

    def lookup(self, key):
        if key not in self.entries:
            row = self.db.execute("SELECT payload FROM snapshots WHERE key = ?", (key,)).fetchone()
            if row:
                self.entries[key] = (0, json.loads(row[0]))
        return self.entries.get(key)

    async def get(self, key, ttl, factory, *, defer=False, retry_delay=None):
        clock = asyncio.get_running_loop().time
        existing = self.lookup(key)
        failure = self.errors.get(key)
        if existing and clock() < existing[0] and not failure:
            self.hits += 1
            return {**existing[1], "cached": True}
        self.misses += 1
        if failure and clock() < failure[0]:
            return self.fallback(key, failure[1])
        if key not in self.tasks:
            self.tasks[key] = asyncio.create_task(self.refresh(key, ttl, factory, retry_delay))
        if defer:
            return self.fallback(key, "后台采集中")
        return await asyncio.shield(self.tasks[key])

    async def refresh(self, key, ttl, factory, retry_delay=None):
        try:
            start = asyncio.get_running_loop().time()
            raw = await factory()
            self.last_fetch_ms = round((asyncio.get_running_loop().time() - start)*1000, 2)
            payload = {**raw, "fetched_at": raw.get("fetched_at") or now().isoformat(timespec="seconds"), "error": None,
                       "schema_version": "1.0", "is_stale": False, "cached": raw.get("cached", False),
                       "mode": key.split(":", 1)[0]}
            expires = asyncio.get_running_loop().time() + ttl
            previous = self.entries.get(key)
            if payload["mode"] == "live" and (previous is None or previous[1]["fetched_at"] != payload["fetched_at"]
                                              or previous[1]["data"] != payload["data"]):
                self._snapshot_writes += 1
                with self.db:
                    self.db.execute("INSERT OR REPLACE INTO snapshots VALUES (?, ?, ?)",
                                    (key, json.dumps(payload, ensure_ascii=False, allow_nan=False), payload["fetched_at"]))
                    if self._snapshot_writes % 32 == 1:
                        self.db.execute("DELETE FROM snapshots WHERE key IN (SELECT key FROM snapshots ORDER BY saved DESC LIMIT -1 OFFSET 1200)")
            self.entries[key] = (expires, payload)
            if len(self.entries) > 1400:
                oldest = min(self.entries, key=lambda k: self.entries[k][0])
                self.entries.pop(oldest, None)
            self.errors.pop(key, None)
            return payload
        except (Unavailable, ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError, OSError) as exc:
            message = str(exc) if isinstance(exc, Unavailable) else "上游响应字段或格式异常"
            logging.getLogger("pulse").warning("%s · %s", key, message)
            self.errors[key] = (asyncio.get_running_loop().time() + (retry_delay if retry_delay is not None else min(90, max(25, ttl))), message)
            if len(self.errors) > 1400:
                self.errors.pop(min(self.errors, key=lambda k: self.errors[k][0]), None)
            return self.fallback(key, message)
        finally:
            self.tasks.pop(key, None)

    def fallback(self, key, error):
        existing = self.lookup(key)
        if existing:
            return {**existing[1], "error": error, "is_stale": True, "cached": True}
        return {"data": None, "source": None, "source_url": None, "fetched_at": None, "market_time": None,
                "error": error, "is_stale": True, "cached": False, "schema_version": "1.0", "mode": key.split(":", 1)[0]}

    def record(self, key, stamp, payload, keep=360, *, replace=False):
        self.record_many(((key, stamp, payload, keep),), replace=replace)

    def record_many(self, entries, *, replace=False):
        if not entries:
            return
        verb = "INSERT OR REPLACE" if replace else "INSERT OR IGNORE"
        trimmed: dict[str, int] = {}
        with self.db:
            for key, stamp, payload, keep in entries:
                cur = self.db.execute(verb + " INTO history VALUES (?, ?, ?)",
                                      (key, stamp, json.dumps(payload, ensure_ascii=False, allow_nan=False)))
                if not replace and cur.rowcount == 0:
                    continue
                stride = max(1, min(32, keep // 10))
                if key not in self._trim_counts:
                    self._trim_counts[key] = 0
                    trimmed[key] = min(trimmed.get(key, keep), keep)
                else:
                    count = self._trim_counts[key] + 1
                    if count >= stride:
                        self._trim_counts[key] = 0
                        trimmed[key] = min(trimmed.get(key, keep), keep)
                    else:
                        self._trim_counts[key] = count
            for key, keep in trimmed.items():
                self.db.execute("DELETE FROM history WHERE key = ? AND at IN "
                                "(SELECT at FROM history WHERE key = ? ORDER BY at DESC LIMIT -1 OFFSET ?)", (key, key, keep))
        if len(self._trim_counts) > 2000:
            self._trim_counts.clear()

    def prune_prefix(self, prefix, max_keys, *, exclude=()):
        """Keep at most max_keys distinct keys under a dynamic prefix to bound volume usage."""
        pattern = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        excluded = set(exclude)
        rows = self.db.execute(
            "SELECT key FROM history WHERE key LIKE ? ESCAPE '\\' GROUP BY key ORDER BY MAX(at) DESC",
            (pattern,),
        ).fetchall()
        dynamic_keys = [key for (key,) in rows if key not in excluded]
        stale_keys = dynamic_keys[max_keys:]
        if stale_keys:
            with self.db:
                self.db.executemany("DELETE FROM history WHERE key = ?", ((k,) for k in stale_keys))
            for k in stale_keys:
                self._trim_counts.pop(k, None)
        self._prefix_keys[prefix] = set(dynamic_keys[:max_keys])
        return len(stale_keys)

    def track_prefix(self, prefix, key, max_keys, *, exclude=()):
        """Lazily prune a dynamic key namespace only when a new key pushes it over capacity."""
        if key in exclude:
            return
        known = self._prefix_keys.get(prefix)
        if known is None:
            self.prune_prefix(prefix, max_keys, exclude=exclude)
            return
        if key not in known:
            known.add(key)
            if len(known) > max_keys:
                self.prune_prefix(prefix, max_keys, exclude=exclude)

    def history(self, key, limit=120):
        return [(at, json.loads(data)) for at, data in self.db.execute(
            "SELECT at, payload FROM history WHERE key = ? ORDER BY at DESC LIMIT ?", (key, limit)).fetchall()]

    def history_at(self, key, stamps):
        stamps = tuple(dict.fromkeys(stamps))
        if not stamps:
            return {}
        marks = ",".join("?" for _ in stamps)
        rows = self.db.execute(
            f"SELECT at, payload FROM history WHERE key = ? AND at IN ({marks})",
            (key, *stamps),
        ).fetchall()
        return {at: json.loads(data) for at, data in rows}

    def history_many(self, keys, limit=3):
        keys = tuple(dict.fromkeys(keys))
        if not keys:
            return {}
        marks = ",".join("?" for _ in keys)
        rows = self.db.execute(
            f"SELECT key, at, payload FROM ("
            f"SELECT key, at, payload, ROW_NUMBER() OVER (PARTITION BY key ORDER BY at DESC) AS rn "
            f"FROM history WHERE key IN ({marks})"
            f") WHERE rn <= ? ORDER BY key, at DESC",
            (*keys, limit),
        ).fetchall()
        out: dict[str, list[tuple[str, object]]] = {}
        for key, at, data in rows:
            out.setdefault(key, []).append((at, json.loads(data)))
        return out

    def history_window(self, keys, start_at, end_at, limit=60):
        keys = tuple(dict.fromkeys(keys))
        if not keys:
            return {}
        marks = ",".join("?" for _ in keys)
        rows = self.db.execute(
            f"SELECT key, at, payload FROM ("
            f"SELECT key, at, payload, ROW_NUMBER() OVER (PARTITION BY key ORDER BY at DESC) AS rn "
            f"FROM history WHERE key IN ({marks}) AND at >= ? AND at <= ?"
            f") WHERE rn <= ? ORDER BY key, at DESC",
            (*keys, start_at, end_at, limit),
        ).fetchall()
        out: dict[str, list[tuple[str, object]]] = {}
        for key, at, data in rows:
            out.setdefault(key, []).append((at, json.loads(data)))
        return out

    def history_bounds(self, keys, start_at, end_at):
        """Return earliest and latest history entry per key within [start_at, end_at] in one query."""
        keys = tuple(dict.fromkeys(keys))
        if not keys:
            return {}
        marks = ",".join("?" for _ in keys)
        rows = self.db.execute(
            f"SELECT key, at, payload, rn_asc, rn_desc FROM ("
            f"SELECT key, at, payload, "
            f"ROW_NUMBER() OVER (PARTITION BY key ORDER BY at ASC) AS rn_asc, "
            f"ROW_NUMBER() OVER (PARTITION BY key ORDER BY at DESC) AS rn_desc "
            f"FROM history WHERE key IN ({marks}) AND at >= ? AND at <= ?"
            f") WHERE rn_asc = 1 OR rn_desc = 1 ORDER BY key, at ASC",
            (*keys, start_at, end_at),
        ).fetchall()
        grouped: dict[str, list[tuple[str, object]]] = {}
        for key, at, data, rn_asc, rn_desc in rows:
            if rn_asc == 1 and rn_desc == 1:
                continue
            grouped.setdefault(key, []).append((at, json.loads(data)))
        return {k: (v[0], v[-1]) for k, v in grouped.items() if len(v) >= 2}

    async def close(self):
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.db.close()
