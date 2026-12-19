"""What Log Sentinel remembers between checks, in one small SQLite file."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS instances (
    name TEXT PRIMARY KEY,
    first_seen TEXT NOT NULL,
    gz_date TEXT NOT NULL DEFAULT '',
    gz_number INTEGER NOT NULL DEFAULT 0,
    latest_size INTEGER
);
CREATE TABLE IF NOT EXISTS reports (
    instance TEXT NOT NULL,
    name TEXT NOT NULL,
    seen_at TEXT NOT NULL,
    status TEXT NOT NULL,
    incident_id INTEGER,
    PRIMARY KEY (instance, name)
);
CREATE TABLE IF NOT EXISTS signals (
    instance TEXT NOT NULL,
    key TEXT NOT NULL,
    first_seen TEXT NOT NULL,
    handled INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (instance, key)
);
CREATE TABLE IF NOT EXISTS incidents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    instance TEXT NOT NULL,
    kind TEXT NOT NULL,
    signature TEXT NOT NULL,
    first_time TEXT NOT NULL,
    last_time TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 1,
    state TEXT NOT NULL DEFAULT 'new',
    status TEXT NOT NULL DEFAULT 'checking',
    message_id TEXT NOT NULL DEFAULT '',
    dirty INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    data TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS incidents_open ON incidents (state);
"""
INCIDENT_COLUMNS = ("instance", "kind", "signature", "first_time", "last_time", "count", "state",
                    "status", "message_id", "dirty", "created_at")


def iso(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


class Store:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    # ---- meta ------------------------------------------------------------

    def get(self, key: str, default: str = "") -> str:
        row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def set(self, key: str, value) -> None:
        self.db.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )
        self.db.commit()

    def delete(self, key: str) -> None:
        self.db.execute("DELETE FROM meta WHERE key = ?", (key,))
        self.db.commit()

    # ---- instances -------------------------------------------------------

    def instance(self, name: str) -> dict | None:
        row = self.db.execute("SELECT * FROM instances WHERE name = ?", (name,)).fetchone()
        return dict(row) if row else None

    def save_instance(self, name: str, now: datetime, gz_key: tuple[str, int], latest_size: int | None) -> None:
        self.db.execute(
            "INSERT INTO instances (name, first_seen, gz_date, gz_number, latest_size) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(name) DO UPDATE SET gz_date = excluded.gz_date, gz_number = excluded.gz_number, "
            "latest_size = excluded.latest_size",
            (name, iso(now), gz_key[0], gz_key[1], latest_size),
        )
        self.db.commit()

    def instance_names(self) -> list[str]:
        return [r["name"] for r in self.db.execute("SELECT name FROM instances ORDER BY name")]

    # ---- crash reports ---------------------------------------------------

    def known_reports(self, instance: str) -> set[str]:
        rows = self.db.execute("SELECT name FROM reports WHERE instance = ?", (instance,))
        return {r["name"] for r in rows}

    def add_report(self, instance: str, name: str, now: datetime, status: str,
                   incident_id: int | None = None) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO reports (instance, name, seen_at, status, incident_id) VALUES (?, ?, ?, ?, ?)",
            (instance, name, iso(now), status, incident_id),
        )
        self.db.commit()

    def report_count(self, instance: str | None = None) -> int:
        if instance:
            row = self.db.execute("SELECT COUNT(*) AS n FROM reports WHERE instance = ?", (instance,)).fetchone()
        else:
            row = self.db.execute("SELECT COUNT(*) AS n FROM reports").fetchone()
        return row["n"]

    # ---- log signals that came without a crash report ----------------------

    def signal_first_seen(self, instance: str, key: str, now: datetime) -> datetime:
        """When this signal was first noticed (now, if it is new)."""
        row = self.db.execute(
            "SELECT first_seen FROM signals WHERE instance = ? AND key = ?", (instance, key)
        ).fetchone()
        if row:
            return datetime.fromisoformat(row["first_seen"])
        self.db.execute(
            "INSERT INTO signals (instance, key, first_seen) VALUES (?, ?, ?)", (instance, key, iso(now))
        )
        self.db.commit()
        return now

    def signal_handled(self, instance: str, key: str) -> bool:
        row = self.db.execute(
            "SELECT handled FROM signals WHERE instance = ? AND key = ?", (instance, key)
        ).fetchone()
        return bool(row and row["handled"])

    def mark_signal_handled(self, instance: str, key: str, now: datetime) -> None:
        self.db.execute(
            "INSERT INTO signals (instance, key, first_seen, handled) VALUES (?, ?, ?, 1) "
            "ON CONFLICT(instance, key) DO UPDATE SET handled = 1",
            (instance, key, iso(now)),
        )
        self.db.commit()

    def forget_old_signals(self, now: datetime, days: int = 3) -> None:
        """Log lines repeat from day to day (they carry no date), so old keys are dropped."""
        self.db.execute("DELETE FROM signals WHERE first_seen < ?", (iso(now - timedelta(days=days)),))
        self.db.commit()

    # ---- incidents ---------------------------------------------------------

    @staticmethod
    def _incident(row: sqlite3.Row) -> dict:
        item = dict(row)
        extra = json.loads(item.pop("data") or "{}")
        extra.update(item)
        return extra

    def create_incident(self, **fields) -> int:
        columns = {k: fields.pop(k) for k in list(fields) if k in INCIDENT_COLUMNS}
        columns["data"] = json.dumps(fields, ensure_ascii=False)
        names = ", ".join(columns)
        marks = ", ".join("?" for _ in columns)
        cur = self.db.execute(f"INSERT INTO incidents ({names}) VALUES ({marks})", tuple(columns.values()))
        self.db.commit()
        return int(cur.lastrowid or 0)

    def update_incident(self, incident_id: int, **fields) -> None:
        row = self.db.execute("SELECT data FROM incidents WHERE id = ?", (incident_id,)).fetchone()
        if row is None:
            raise KeyError(incident_id)
        columns = {k: fields.pop(k) for k in list(fields) if k in INCIDENT_COLUMNS}
        if fields:
            data = json.loads(row["data"] or "{}")
            data.update(fields)
            columns["data"] = json.dumps(data, ensure_ascii=False)
        if not columns:
            return
        sets = ", ".join(f"{k} = ?" for k in columns)
        self.db.execute(f"UPDATE incidents SET {sets} WHERE id = ?", (*columns.values(), incident_id))
        self.db.commit()

    def incident(self, incident_id: int) -> dict | None:
        row = self.db.execute("SELECT * FROM incidents WHERE id = ?", (incident_id,)).fetchone()
        return self._incident(row) if row else None

    def open_incidents(self) -> list[dict]:
        rows = self.db.execute("SELECT * FROM incidents WHERE state != 'done' ORDER BY id")
        return [self._incident(r) for r in rows]

    def incidents_since(self, instance: str, since: datetime) -> list[dict]:
        rows = self.db.execute(
            "SELECT * FROM incidents WHERE instance = ? AND last_time >= ? ORDER BY id DESC",
            (instance, iso(since)),
        )
        return [self._incident(r) for r in rows]

    def last_incidents(self, limit: int = 10) -> list[dict]:
        rows = self.db.execute("SELECT * FROM incidents ORDER BY id DESC LIMIT ?", (limit,))
        return [self._incident(r) for r in rows]


class StoreCounter:
    """Per-day call counts kept in the store (the interface ``Explainer`` expects)."""

    def __init__(self, store: Store):
        self.store = store

    def get(self, key: str) -> int:
        value = self.store.get(key, "0")
        return int(value) if value.isdigit() else 0

    def add(self, key: str) -> None:
        self.store.set(key, self.get(key) + 1)


class Budget:
    """What the API-key runner has cost this calendar month, and the limit for it."""

    def __init__(self, store: Store, limit_usd: float = 0.0, clock=datetime.now):
        self.store = store
        self.limit = float(limit_usd)
        self.clock = clock

    def _month(self) -> str:
        return f"{self.clock():%Y-%m}"

    def spent(self) -> float:
        try:
            return float(self.store.get(f"api_usd:{self._month()}", "0") or 0)
        except ValueError:
            return 0.0

    def calls(self) -> int:
        value = self.store.get(f"api_calls:{self._month()}", "0")
        return int(value) if value.isdigit() else 0

    def add(self, usd: float) -> None:
        month = self._month()
        self.store.set(f"api_usd:{month}", f"{self.spent() + max(0.0, float(usd)):.6f}")
        self.store.set(f"api_calls:{month}", self.calls() + 1)

    def exhausted(self) -> bool:
        return self.limit > 0 and self.spent() >= self.limit
