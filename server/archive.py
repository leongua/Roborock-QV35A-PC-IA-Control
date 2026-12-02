"""Archivio SQLite delle pulizie e dei loro tracciati."""

from __future__ import annotations

import json
import pathlib
import sqlite3
import time
from typing import Any

from .robot import Cleaning

SCHEMA = """
CREATE TABLE IF NOT EXISTS cleanings (
    id            INTEGER PRIMARY KEY,  -- id del robot: orario di inizio
    begin_ts      INTEGER,
    end_ts        INTEGER,
    duration_s    INTEGER,
    area_m2       REAL,
    complete      INTEGER,
    finish_reason TEXT,
    points        INTEGER NOT NULL DEFAULT 0,
    path_json     TEXT,                 -- [[[x, y], ...], ...] in millimetri
    mop_path_json TEXT,
    map_png       BLOB,
    map_raw       BLOB,                 -- risposta originale, per rielaborarla in futuro
    fetched_at    INTEGER NOT NULL
)
"""

ROUTES_SCHEMA = """
CREATE TABLE IF NOT EXISTS routes (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    name           TEXT NOT NULL,
    steps_json     TEXT NOT NULL,
    return_to_dock INTEGER NOT NULL,
    created_at     INTEGER NOT NULL
)
"""

EVENTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      INTEGER NOT NULL,
    level   TEXT NOT NULL,   -- info, warning, error
    kind    TEXT NOT NULL,
    message TEXT NOT NULL
)
"""

BACKUPS_SCHEMA = """
CREATE TABLE IF NOT EXISTS restriction_backups (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        INTEGER NOT NULL,
    data_json TEXT NOT NULL
)
"""

EXTRA_SCHEMAS = (
    "CREATE TABLE IF NOT EXISTS room_names (id INTEGER PRIMARY KEY, name TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS saved_zones ("
    " id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, zone_json TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS diagnostics ("
    " id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL, state TEXT, battery INTEGER,"
    " rssi INTEGER, x INTEGER, y INTEGER)",
)

SUMMARY_COLUMNS = (
    "id, begin_ts, end_ts, duration_s, area_m2, complete, finish_reason, points, "
    "map_raw IS NOT NULL AS has_map"
)


class Archive:
    """Tutte le chiamate avvengono nel thread del server e sono brevi."""

    def __init__(self, path: pathlib.Path) -> None:
        path.parent.mkdir(exist_ok=True)
        self._db = sqlite3.connect(path)
        self._db.row_factory = sqlite3.Row
        self._db.execute(SCHEMA)
        self._db.execute(ROUTES_SCHEMA)
        self._db.execute(EVENTS_SCHEMA)
        self._db.execute(BACKUPS_SCHEMA)
        for schema in EXTRA_SCHEMAS:
            self._db.execute(schema)
        self._db.commit()

    def close(self) -> None:
        self._db.close()

    def ids_complete(self) -> set[int]:
        """Pulizie gia' salvate con il tracciato: non serve richiederle."""
        rows = self._db.execute("SELECT id FROM cleanings WHERE map_raw IS NOT NULL")
        return {row["id"] for row in rows}

    def save(self, cleaning: Cleaning) -> None:
        self._db.execute(
            "INSERT OR REPLACE INTO cleanings (id, begin_ts, end_ts, duration_s, area_m2, complete,"
            " finish_reason, points, path_json, mop_path_json, map_png, map_raw, fetched_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                cleaning.id,
                cleaning.begin_ts,
                cleaning.end_ts,
                cleaning.duration_s,
                cleaning.area_m2,
                cleaning.complete,
                cleaning.finish_reason,
                cleaning.points,
                json.dumps(cleaning.path),
                json.dumps(cleaning.mop_path),
                cleaning.map_png,
                cleaning.map_raw,
                int(time.time()),
            ),
        )
        self._db.commit()

    def list(self) -> list[dict[str, Any]]:
        rows = self._db.execute(f"SELECT {SUMMARY_COLUMNS} FROM cleanings ORDER BY id DESC")
        return [dict(row) for row in rows]

    def get(self, cleaning_id: int) -> dict[str, Any] | None:
        row = self._db.execute(
            f"SELECT {SUMMARY_COLUMNS}, path_json, mop_path_json FROM cleanings WHERE id = ?",
            (cleaning_id,),
        ).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["path"] = json.loads(result.pop("path_json") or "[]")
        result["mop_path"] = json.loads(result.pop("mop_path_json") or "[]")
        return result

    def routes(self) -> list[dict[str, Any]]:
        rows = self._db.execute("SELECT * FROM routes ORDER BY name COLLATE NOCASE")
        return [self._route(row) for row in rows]

    def route(self, route_id: int) -> dict[str, Any] | None:
        row = self._db.execute("SELECT * FROM routes WHERE id = ?", (route_id,)).fetchone()
        return self._route(row) if row else None

    @staticmethod
    def _route(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "name": row["name"],
            "steps": json.loads(row["steps_json"]),
            "return_to_dock": bool(row["return_to_dock"]),
        }

    def save_route(self, name: str, steps: list[dict[str, Any]], return_to_dock: bool) -> int:
        cursor = self._db.execute(
            "INSERT INTO routes (name, steps_json, return_to_dock, created_at) VALUES (?, ?, ?, ?)",
            (name, json.dumps(steps), int(return_to_dock), int(time.time())),
        )
        self._db.commit()
        return int(cursor.lastrowid or 0)

    def update_route(self, route_id: int, name: str, steps: list[dict[str, Any]], return_to_dock: bool) -> bool:
        cursor = self._db.execute(
            "UPDATE routes SET name = ?, steps_json = ?, return_to_dock = ? WHERE id = ?",
            (name, json.dumps(steps), int(return_to_dock), route_id),
        )
        self._db.commit()
        return cursor.rowcount > 0

    def room_names(self) -> dict[int, str]:
        return {row["id"]: row["name"] for row in self._db.execute("SELECT id, name FROM room_names")}

    def set_room_name(self, room_id: int, name: str | None) -> None:
        if name:
            self._db.execute("INSERT OR REPLACE INTO room_names (id, name) VALUES (?, ?)", (room_id, name))
        else:
            self._db.execute("DELETE FROM room_names WHERE id = ?", (room_id,))
        self._db.commit()

    def zones(self) -> list[dict[str, Any]]:
        rows = self._db.execute("SELECT id, name, zone_json FROM saved_zones ORDER BY name COLLATE NOCASE")
        return [{"id": row["id"], "name": row["name"], "zone": json.loads(row["zone_json"])} for row in rows]

    def save_zone(self, name: str, zone: list[int]) -> int:
        cursor = self._db.execute("INSERT INTO saved_zones (name, zone_json) VALUES (?, ?)", (name, json.dumps(zone)))
        self._db.commit()
        return int(cursor.lastrowid or 0)

    def delete_zone(self, zone_id: int) -> bool:
        cursor = self._db.execute("DELETE FROM saved_zones WHERE id = ?", (zone_id,))
        self._db.commit()
        return cursor.rowcount > 0

    def add_diagnostic(self, state: str | None, battery: int | None, rssi: int | None, x: int | None, y: int | None) -> None:
        self._db.execute(
            "INSERT INTO diagnostics (ts, state, battery, rssi, x, y) VALUES (?, ?, ?, ?, ?, ?)",
            (int(time.time()), state, battery, rssi, x, y),
        )
        self._db.execute("DELETE FROM diagnostics WHERE id NOT IN (SELECT id FROM diagnostics ORDER BY id DESC LIMIT 5000)")
        self._db.commit()

    def diagnostics(self, limit: int = 2000) -> list[dict[str, Any]]:
        rows = self._db.execute("SELECT * FROM diagnostics ORDER BY id DESC LIMIT ?", (limit,))
        return [dict(row) for row in rows]

    def delete_route(self, route_id: int) -> bool:
        cursor = self._db.execute("DELETE FROM routes WHERE id = ?", (route_id,))
        self._db.commit()
        return cursor.rowcount > 0

    def add_event(self, level: str, kind: str, message: str) -> int:
        cursor = self._db.execute(
            "INSERT INTO events (ts, level, kind, message) VALUES (?, ?, ?, ?)",
            (int(time.time()), level, kind, message),
        )
        self._db.commit()
        return int(cursor.lastrowid or 0)

    def event_seen_since(self, kind: str, since_ts: int) -> bool:
        row = self._db.execute(
            "SELECT 1 FROM events WHERE kind = ? AND ts >= ? LIMIT 1", (kind, since_ts)
        ).fetchone()
        return row is not None

    def events(self, limit: int = 100) -> list[dict[str, Any]]:
        rows = self._db.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))
        return [dict(row) for row in rows]

    def last_event_id(self) -> int:
        row = self._db.execute("SELECT COALESCE(MAX(id), 0) AS id FROM events").fetchone()
        return int(row["id"])

    def add_restriction_backup(self, data: dict[str, Any]) -> None:
        self._db.execute(
            "INSERT INTO restriction_backups (ts, data_json) VALUES (?, ?)",
            (int(time.time()), json.dumps(data)),
        )
        self._db.commit()

    def last_restriction_backup(self) -> dict[str, Any] | None:
        row = self._db.execute(
            "SELECT ts, data_json FROM restriction_backups ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return {"ts": row["ts"], **json.loads(row["data_json"])} if row else None

    def stats_rows(self, since_ts: int) -> list[dict[str, Any]]:
        rows = self._db.execute(
            "SELECT begin_ts, duration_s, area_m2 FROM cleanings"
            " WHERE begin_ts >= ? AND area_m2 > 0 ORDER BY begin_ts",
            (since_ts,),
        )
        return [dict(row) for row in rows]

    def heatmap_rows(self, since_ts: int) -> tuple[list[str], bytes | None]:
        """Tracciati del periodo e la mappa piu' recente su cui disegnarli."""
        rows = self._db.execute(
            "SELECT path_json FROM cleanings"
            " WHERE begin_ts >= ? AND map_raw IS NOT NULL AND points > 0",
            (since_ts,),
        )
        paths = [row["path_json"] for row in rows]
        row = self._db.execute(
            "SELECT map_raw FROM cleanings WHERE map_raw IS NOT NULL ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return paths, row["map_raw"] if row else None

    def paths_between(self, begin_ts: int, end_ts: int) -> list[str]:
        rows = self._db.execute(
            "SELECT path_json FROM cleanings WHERE begin_ts >= ? AND begin_ts <= ? AND points > 0",
            (begin_ts, end_ts),
        )
        return [row["path_json"] for row in rows]

    def latest_map_raw(self) -> bytes | None:
        row = self._db.execute(
            "SELECT map_raw FROM cleanings WHERE map_raw IS NOT NULL ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return row["map_raw"] if row else None

    def neglected_rows(self) -> tuple[list[tuple[int, str]], bytes | None]:
        rows = self._db.execute(
            "SELECT begin_ts, path_json FROM cleanings"
            " WHERE map_raw IS NOT NULL AND points > 0 ORDER BY begin_ts"
        )
        paths = [(row["begin_ts"], row["path_json"]) for row in rows]
        row = self._db.execute(
            "SELECT map_raw FROM cleanings WHERE map_raw IS NOT NULL ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return paths, row["map_raw"] if row else None

    def png(self, cleaning_id: int) -> bytes | None:
        row = self._db.execute(
            "SELECT map_png FROM cleanings WHERE id = ?", (cleaning_id,)
        ).fetchone()
        return row["map_png"] if row else None
