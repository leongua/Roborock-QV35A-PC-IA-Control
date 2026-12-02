"""Statistiche e mappa dei passaggi calcolate dall'archivio."""

from __future__ import annotations

import base64
import datetime as dt
import json
import math
from collections import Counter
from typing import Any

from roborock.map.map_parser import MapParser, MapParserConfig

CELL_MM = 100
BRUSH_CELLS = 1  # il robot copre circa 300 mm: una cella per lato oltre quella centrale
SAMPLE_MM = 50.0
MAX_JUMP_MM = 1500.0  # un salto maggiore e' un riposizionamento, non un tragitto
ROOM_MARGIN_MM = 100
ROOM_MIN_COVERAGE = 0.4


def _week_start(ts: int) -> dt.date:
    day = dt.datetime.fromtimestamp(ts).date()
    return day - dt.timedelta(days=day.weekday())


def build_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    weeks: list[dict[str, Any]] = []
    if rows:
        totals: dict[dt.date, dict[str, float]] = {}
        for row in rows:
            week = totals.setdefault(_week_start(row["begin_ts"]), {"count": 0, "area": 0.0, "minutes": 0.0})
            week["count"] += 1
            week["area"] += row["area_m2"] or 0
            week["minutes"] += (row["duration_s"] or 0) / 60
        day, last = min(totals), max(totals)
        while day <= last:
            data = totals.get(day, {"count": 0, "area": 0.0, "minutes": 0.0})
            weeks.append(
                {
                    "week": day.isoformat(),
                    "count": int(data["count"]),
                    "area": round(data["area"], 1),
                    "minutes": round(data["minutes"]),
                }
            )
            day += dt.timedelta(days=7)
    area = sum(row["area_m2"] or 0 for row in rows)
    return {
        "count": len(rows),
        "area": round(area, 1),
        "hours": round(sum(row["duration_s"] or 0 for row in rows) / 3600, 1),
        "average_area": round(area / len(rows), 1) if rows else 0,
        "weeks": weeks,
    }


def _cells_of_path(segments: list[list[list[int]]]) -> set[tuple[int, int]]:
    cells: set[tuple[int, int]] = set()

    def mark(x: float, y: float) -> None:
        cx, cy = int(x // CELL_MM), int(y // CELL_MM)
        for i in range(-BRUSH_CELLS, BRUSH_CELLS + 1):
            for j in range(-BRUSH_CELLS, BRUSH_CELLS + 1):
                cells.add((cx + i, cy + j))

    for segment in segments:
        if segment:
            mark(*segment[0])
        for (x0, y0), (x1, y1) in zip(segment, segment[1:]):
            length = math.hypot(x1 - x0, y1 - y0)
            if length > MAX_JUMP_MM:
                continue
            steps = max(1, int(length / SAMPLE_MM))
            for step in range(1, steps + 1):
                mark(x0 + (x1 - x0) * step / steps, y0 + (y1 - y0) * step / steps)
    return cells


def build_heatmap(paths: list[str], map_raw: bytes | None) -> dict[str, Any]:
    """Conta in quante pulizie il robot e' passato su ogni cella."""
    counts: Counter[tuple[int, int]] = Counter()
    for path_json in paths:
        counts.update(_cells_of_path(json.loads(path_json)))
    result: dict[str, Any] = {
        "cell_mm": CELL_MM,
        "cleanings": len(paths),
        "cells": [[x, y, count] for (x, y), count in counts.items()],
        "max": max(counts.values(), default=0),
        "covered_m2": round(len(counts) * (CELL_MM / 1000) ** 2, 1),
        "image": None,
        "calibration": None,
    }
    if map_raw:
        parsed = MapParser(MapParserConfig(drawables=[])).parse(map_raw)
        if parsed is not None and parsed.image_content and parsed.map_data is not None:
            result["image"] = "data:image/png;base64," + base64.b64encode(parsed.image_content).decode("ascii")
            result["calibration"] = parsed.map_data.calibration()
    return result


def room_boxes(map_raw: bytes | None) -> dict[int, tuple[float, float, float, float]]:
    """Rettangolo di ogni stanza nell'ultima mappa."""
    if not map_raw:
        return {}
    parsed = MapParser(MapParserConfig(drawables=[])).parse(map_raw)
    if parsed is None or parsed.map_data is None:
        return {}
    return {
        number: (min(r.x0, r.x1), min(r.y0, r.y1), max(r.x0, r.x1), max(r.y0, r.y1))
        for number, r in (parsed.map_data.rooms or {}).items()
    }


def _box_cells(box: tuple[float, float, float, float]) -> set[tuple[int, int]]:
    left, bottom, right, top = box
    margin = ROOM_MARGIN_MM
    return {
        (x, y)
        for x in range(int((left + margin) // CELL_MM), int((right - margin) // CELL_MM) + 1)
        for y in range(int((bottom + margin) // CELL_MM), int((top - margin) // CELL_MM) + 1)
    }


def build_neglected(
    paths: list[tuple[int, str]],
    boxes: dict[int, tuple[float, float, float, float]],
    names: dict[int, str],
    days: int,
    now: int,
) -> dict[str, Any]:
    """Per ogni stanza trova l'ultima pulizia che ne ha coperto una parte significativa.

    Una stanza solo attraversata non conta: il robot deve averne percorso almeno il 40%.
    """
    covered = [(ts, _cells_of_path(json.loads(path_json))) for ts, path_json in paths]
    rooms = []
    for number, box in boxes.items():
        cells = _box_cells(box)
        last_ts = None
        if cells:
            for ts, path_cells in covered:
                if len(cells & path_cells) / len(cells) >= ROOM_MIN_COVERAGE and (last_ts is None or ts > last_ts):
                    last_ts = ts
        days_since = round((now - last_ts) / 86400, 1) if last_ts is not None else None
        rooms.append(
            {
                "id": number,
                "name": names.get(number, f"Stanza {number}"),
                "last_ts": last_ts,
                "days_since": days_since,
                "neglected": days_since is None or days_since >= days,
            }
        )
    rooms.sort(key=lambda room: -(room["days_since"] if room["days_since"] is not None else float("inf")))
    return {"days": days, "rooms": rooms, "ids": [room["id"] for room in rooms if room["neglected"]]}


def measure_passes(paths: list[str], box: tuple[float, float, float, float]) -> float | None:
    """Quante volte, in media, il robot e' passato su ogni cella visitata dentro il rettangolo."""
    left, bottom, right, top = box
    entries: Counter[tuple[int, int]] = Counter()
    for path_json in paths:
        last = None
        for segment in json.loads(path_json):
            for x, y in segment:
                if left <= x <= right and bottom <= y <= top:
                    cell = (int(x // CELL_MM), int(y // CELL_MM))
                    if cell != last:
                        entries[cell] += 1
                        last = cell
    return round(sum(entries.values()) / len(entries), 2) if entries else None
