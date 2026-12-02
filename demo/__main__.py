"""Modalita' dimostrativa: la pagina vera con un robot finto in una casa inventata.

    .\\.venv\\Scripts\\python.exe -m demo

Poi apri http://127.0.0.1:8770. Non serve un robot, ne' un account Roborock, ne' la rete: i
comandi muovono solo il robot simulato e alla chiusura non resta niente. Le immagini del
README vengono da qui.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import io
import math
import pathlib
import random
import time
from typing import Any

from aiohttp import web
from PIL import Image, ImageDraw, ImageFont

import server.__main__ as m
from server import stats
from server.archive import Archive
from server.robot import MODE_DEFAULTS, Cleaning, Robot, merge_modes

PORT = 8770
SPEED = 1400.0      # mm al secondo: molto piu' veloce del vero, per non annoiare
LANE_MM = 300       # distanza tra due strisce del tracciato
X0, Y0 = 20000, 20000
SCALE = 0.11        # pixel per millimetro
MARGIN = 45
SMOOTH = 2          # disegna piu' grande e riduce, per bordi morbidi
WIDTH, HEIGHT = 9600, 7200

# Casa inventata: rettangoli [sinistra, basso, destra, alto] in millimetri.
ROOMS = {
    1: ("Soggiorno", (0, 0, 4500, 4100), "#8fb8e8"),
    2: ("Cucina", (0, 4220, 2700, 7200), "#f2c879"),
    3: ("Bagno", (2820, 4220, 4500, 7200), "#9fd8c4"),
    4: ("Corridoio", (4620, 0, 5820, 7200), "#d9c6ea"),
    5: ("Camera", (5940, 0, 9600, 3500), "#f3aea3"),
    6: ("Studio", (5940, 3620, 9600, 7200), "#b9d694"),
}
DOORS = [(1000, 4100, 1900, 4220), (4500, 1700, 4620, 2700), (4500, 5200, 4620, 6000), (5820, 1200, 5940, 2000), (5820, 4800, 5940, 5600)]
FURNITURE = [
    (200, 200, 1000, 2400), (1900, 1000, 2900, 1700),                 # divano, tavolino
    (200, 6500, 2500, 7050), (1000, 5200, 1750, 5900),                # cucina, tavolo
    (3000, 6400, 4350, 7050), (7300, 750, 8900, 2750), (6200, 6400, 8300, 7050),  # doccia, letto, scrivania
]
DOCK = (5220, 6950)
NO_GO = (6150, 3800, 6900, 4500)
WALL = (7300, 2870, 8900, 2870)

STATES = {"charging": 8, "segment_cleaning": 18, "zoned_cleaning": 17, "cleaning": 5, "going_to_target": 16, "returning_home": 6, "paused": 10, "idle": 3}
CLEANING_FLAG = {"segment_cleaning": 3, "zoned_cleaning": 2, "cleaning": 1}
MODES = {
    "fan": {105: "off", 101: "quiet", 102: "balanced", 103: "turbo", 104: "max", 108: "max_plus", 110: "smart_mode"},
    "water": {200: "off", 201: "low", 202: "medium", 203: "high", 209: "smart_mode"},
    "route": {304: "fast", 300: "standard", 301: "deep", 303: "deep_plus", 306: "smart_mode"},
}


def world(x: float, y: float) -> tuple[int, int]:
    return round(X0 + x), round(Y0 + y)


def box_of(room: int) -> tuple[int, int, int, int]:
    left, bottom, right, top = ROOMS[room][1]
    return (*world(left, bottom), *world(right, top))


def inside(box: tuple[float, float, float, float], x: float, y: float, margin: float = 0) -> bool:
    return box[0] - margin <= x <= box[2] + margin and box[1] - margin <= y <= box[3] + margin


# --- Tracciati ---------------------------------------------------------------


def lanes(box: tuple[float, float, float, float], rng: random.Random) -> list[tuple[float, float]]:
    """Strisce avanti e indietro in un rettangolo, spezzate dove c'e' un mobile."""
    left, bottom, right, top = box
    points: list[tuple[float, float]] = []
    y, forward = bottom + 170, True
    while y <= top - 160:
        xs = [left + 170 + i * 150 for i in range(int((right - left - 340) / 150) + 1)]
        for x in xs if forward else reversed(xs):
            if not any(inside(f, x, y, 130) for f in (*FURNITURE, NO_GO)):
                points.append((x + rng.uniform(-18, 18), y + rng.uniform(-18, 18)))
        y, forward = y + LANE_MM, not forward
    return points


def center_of_door(room: int) -> tuple[float, float]:
    left, bottom, right, top = ROOMS[room][1]
    near = [((d[0] + d[2]) / 2, (d[1] + d[3]) / 2) for d in DOORS if inside((left, bottom, right, top), (d[0] + d[2]) / 2, (d[1] + d[3]) / 2, 130)]
    return near[-1] if near else ((left + right) / 2, (bottom + top) / 2)


def room_tour(rooms: list[int], repeat: int = 1, seed: int = 1) -> list[tuple[float, float]]:
    rng = random.Random(seed)
    points: list[tuple[float, float]] = [DOCK]
    for room in rooms:
        points.append(center_of_door(room))
        for _ in range(repeat):
            points += lanes(ROOMS[room][1], rng)
    return points


def split(points: list[tuple[float, float]]) -> list[list[list[int]]]:
    """Un salto lungo, per esempio dietro un mobile, apre un tratto nuovo."""
    segments: list[list[list[int]]] = [[]]
    last = None
    for x, y in points:
        if last and math.dist(last, (x, y)) > 700:
            segments.append([])
        segments[-1].append(list(world(x, y)))
        last = (x, y)
    return [s for s in segments if len(s) > 1]


# --- Disegno -----------------------------------------------------------------


def pixel(x: float, y: float) -> tuple[float, float]:
    return MARGIN + x * SCALE, MARGIN + (HEIGHT - y) * SCALE


CALIBRATION = [
    {"vacuum": dict(zip("xy", world(x, y))), "map": dict(zip("xy", pixel(x, y)))} for x, y in ((0, 0), (WIDTH, 0), (0, HEIGHT))
]


def draw_map(path: list[tuple[float, float]] | None = None, robot: tuple[float, float] | None = DOCK) -> bytes:
    size = (round(WIDTH * SCALE + 2 * MARGIN), round(HEIGHT * SCALE + 2 * MARGIN))
    image = Image.new("RGB", (size[0] * SMOOTH, size[1] * SMOOTH), "#2a3440")
    draw = ImageDraw.Draw(image)

    def at(x: float, y: float) -> tuple[float, float]:
        px, py = pixel(x, y)
        return px * SMOOTH, py * SMOOTH

    def rect(box: tuple[float, float, float, float], fill: str, grow: float = 0) -> None:
        x0, y0 = at(box[0] - grow, box[3] + grow)
        x1, y1 = at(box[2] + grow, box[1] - grow)
        draw.rectangle([x0, y0, x1, y1], fill=fill)

    for _, box, _ in ROOMS.values():
        rect(box, "#5a6876", 120)
    for _, box, color in ROOMS.values():
        rect(box, color)
    for door in DOORS:
        rect(door, "#e6e9ed")
    for item in FURNITURE:
        rect(item, "#5a6876")
    segments = split(path or [])
    for segment in segments:
        line = [at(x - X0, y - Y0) for x, y in segment]
        draw.line(line, fill="#ffffff", width=3 * SMOOTH // 2, joint="curve")
    x0, y0 = at(DOCK[0] - 170, DOCK[1] + 130)
    x1, y1 = at(DOCK[0] + 170, DOCK[1] - 130)
    draw.rounded_rectangle([x0, y0, x1, y1], radius=8 * SMOOTH, fill="#1c7c4a", outline="#ffffff", width=2 * SMOOTH)
    font = ImageFont.load_default(17 * SMOOTH)
    for name, box, _ in ROOMS.values():
        cx, cy = at((box[0] + box[2]) / 2, box[1] + 330)
        draw.text((cx, cy), name, font=font, fill="#1c2733", anchor="mm", stroke_width=3 * SMOOTH, stroke_fill="#ffffff")
    if robot:
        cx, cy = at(*robot)
        r = 170 * SCALE * SMOOTH
        draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill="#ffffff", outline="#1763b0", width=4 * SMOOTH)
        draw.ellipse([cx - r / 3, cy - r / 3, cx + r / 3, cy + r / 3], fill="#1763b0")
    out = io.BytesIO()
    image.resize(size, Image.Resampling.LANCZOS).save(out, "PNG")
    return out.getvalue()


# --- Robot finto -------------------------------------------------------------


class DemoRobot(Robot):
    """Risponde come il robot vero, ma si muove solo in memoria."""

    def __init__(self, archive: Archive) -> None:
        self._archive = archive
        self._lock = asyncio.Lock()
        self._modes = {"fan": 102, "water": 202, "route": 300}
        self._restrictions: dict[str, list[list[int]]] = {
            "walls": [[*world(*WALL[:2]), *world(*WALL[2:])]],
            "no_go": [self._quad(NO_GO)],
            "no_mop": [],
            "no_carpet": [],
        }
        self._settings: dict[str, Any] = {
            "child_lock": False, "led": True, "flow_led": True, "volume": 45, "mop_dry": True, "dust_mode": 0, "wash_mode": 1,
            "smart_wash": {"enabled": True, "interval": 1200}, "collision_avoid": True, "carpet_deep": False, "ground_follow": True,
            "pet_deep": False, "leak_guard": True, "carpet_boost": True, "carpet_clean_mode": 0, "wash_temperature": 1,
            "clean_sequence": [2, 1, 4, 3, 5, 6], "map_backup_ts": int(time.time()) - 9 * 86400, "corner": True,
        }
        self._state = "charging"
        self._battery = 100.0
        self._position: tuple[float, float] = DOCK
        self._job: list[tuple[float, float]] = []
        self._walked = 0.0
        self._total = 0.0
        self._tick = time.monotonic()
        self._began = 0
        self._resume = ""

    @staticmethod
    def _quad(b: tuple[float, float, float, float]) -> list[int]:
        return [*world(b[0], b[3]), *world(b[2], b[3]), *world(b[2], b[1]), *world(b[0], b[1])]

    @property
    def connected(self) -> bool:
        return True

    @property
    def local(self) -> bool:
        return True

    async def connect(self) -> None:
        pass

    async def close(self) -> None:
        pass

    # movimento

    def _go(self, state: str, points: list[tuple[float, float]]) -> None:
        self._advance()
        self._state, self._job, self._walked = state, points, 0.0
        self._total = sum(math.dist(a, b) for a, b in zip(points, points[1:]))
        self._began = int(time.time())

    def _done_part(self) -> list[tuple[float, float]]:
        left, done = self._walked, self._job[:1]
        for a, b in zip(self._job, self._job[1:]):
            step = math.dist(a, b)
            if left < step:
                return [*done, (a[0] + (b[0] - a[0]) * left / step, a[1] + (b[1] - a[1]) * left / step)]
            left -= step
            done.append(b)
        return done

    def _advance(self) -> None:
        now = time.monotonic()
        elapsed, self._tick = now - self._tick, now
        if self._state in ("paused", "idle"):
            return
        if self._state == "charging":
            self._battery = min(100.0, self._battery + elapsed / 3)
            return
        self._walked += elapsed * SPEED
        self._battery = max(15.0, self._battery - elapsed / 25)
        if self._job:
            self._position = self._done_part()[-1]
        if self._walked < self._total:
            return
        if self._state in CLEANING_FLAG:
            self._archive.save(make_cleaning(self._began, self._job))
            self._go_home()
        elif self._state == "returning_home":
            self._state, self._position, self._job = "charging", DOCK, []
        else:
            self._state, self._job = "idle", []

    def _go_home(self) -> None:
        self._state, self._job, self._walked = "returning_home", [self._position, DOCK], 0.0
        self._total = math.dist(self._position, DOCK)

    async def status(self) -> dict[str, Any]:
        self._advance()
        active = self._resume if self._state == "paused" else self._state
        return {
            "state": self._state, "state_code": STATES[self._state], "battery": round(self._battery),
            "in_cleaning": CLEANING_FLAG.get(active, 0), "in_returning": int(active == "returning_home"),
            "error": None, **self._modes, "water_shortage": 0, "current_map": 0,
        }

    async def estimate(self) -> dict[str, Any] | None:
        if not self._total:
            return None
        missing = max(0.0, 1 - self._walked / self._total)
        area = self._total * LANE_MM / 1_000_000
        return {"percent": round(100 * (1 - missing)), "remaining_min": max(1, round(area * missing * 1.2)), "remaining_m2": round(area * missing, 1)}

    async def live_map(self) -> dict[str, Any] | None:
        self._advance()
        path = self._done_part() if self._job and self._state not in ("charging", "returning_home") else []
        png = await asyncio.to_thread(draw_map, path, self._position)
        return {"png": png, "calibration": CALIBRATION, "restrictions": {k: list(v) for k, v in self._restrictions.items()}}

    async def diagnostic_sample(self, with_position: bool) -> dict[str, Any]:
        x, y = world(*self._position) if with_position else (None, None)
        return {"rssi": signal(*self._position), "x": x, "y": y}

    # dati

    async def record_ids(self) -> list[int]:
        return []

    async def rooms(self) -> list[dict[str, Any]]:
        return [{"id": i, "name": name} for i, (name, _, _) in ROOMS.items()]

    def modes(self) -> dict[str, list[dict[str, Any]]]:
        return {kind: [{"code": code, "name": name} for code, name in values.items()] for kind, values in MODES.items()}

    async def consumables(self) -> dict[str, float | None]:
        return {"main_brush": 214.5, "side_brush": 112.0, "filter": 61.5, "sensor": 8.0}

    async def routines(self) -> list[dict[str, Any]]:
        return [{"id": 1, "name": "Tutta la casa"}, {"id": 2, "name": "Solo aspirazione"}]

    def features(self) -> list[str]:
        return ["is_demo"]

    async def settings(self) -> dict[str, Any]:
        return {
            "values": dict(self._settings),
            "options": {
                "dust_mode": [{"code": 0, "name": "smart"}, {"code": 1, "name": "light"}, {"code": 2, "name": "balanced"}, {"code": 4, "name": "max"}],
                "wash_mode": [{"code": 0, "name": "light"}, {"code": 1, "name": "balanced"}, {"code": 2, "name": "deep"}],
            },
        }

    async def set_setting(self, name: str, value: Any) -> None:
        self._settings[name] = value

    # comandi

    async def start(self) -> None:
        if self._state == "paused":
            self._advance()
            self._state = self._resume
        else:
            self._go("cleaning", room_tour(list(ROOMS)))

    async def pause(self) -> None:
        self._advance()
        if self._job:
            self._resume, self._state = self._state, "paused"

    async def stop(self) -> None:
        self._advance()
        if self._state != "charging":
            self._state, self._job = "idle", []

    async def dock(self) -> None:
        self._advance()
        if self._state != "charging":
            self._go_home()

    async def clean_rooms(self, segments: list[int], repeat: int, ordered: bool = False) -> None:
        self._go("segment_cleaning", room_tour(segments, repeat))

    async def clean_zones(self, zones: list[list[int]], repeat: int) -> None:
        points: list[tuple[float, float]] = [self._position]
        for zone in zones:
            box = (zone[0] - X0, zone[1] - Y0, zone[2] - X0, zone[3] - Y0)
            for _ in range(repeat):
                points += lanes(box, random.Random(1)) or [((box[0] + box[2]) / 2, (box[1] + box[3]) / 2)]
        self._go("zoned_cleaning", points)

    async def goto(self, x: int, y: int) -> None:
        self._go("going_to_target", [self._position, (x - X0, y - Y0)])

    async def run_routine(self, routine_id: int) -> None:
        await self.clean_rooms(list(ROOMS), 1)

    async def set_modes(self, changes: dict[str, int]) -> None:
        self._modes = merge_modes({kind: self._modes[kind] for kind in MODE_DEFAULTS}, changes)

    async def save_restrictions(self, walls: list[list[int]], no_go: list[list[int]], no_mop: list[list[int]]) -> None:
        self._restrictions = {"walls": walls, "no_go": no_go, "no_mop": no_mop, "no_carpet": []}

    async def rc_start(self) -> None:
        self._state = "idle"

    async def rc_end(self) -> None:
        pass

    async def rc_move(self, velocity: float, rotation: float) -> bool:
        x, y = self._position
        self._position = (x, min(HEIGHT - 200, max(200, y + velocity * 400)))
        return True

    async def _nothing(self) -> None:
        """Lavaggio, polvere, asciugatura, suono: nella dimostrazione non succede niente."""

    locate = resolve_error = start_wash = stop_wash = start_dust = stop_dust = _nothing
    start_dry = stop_dry = backup_map = skip_area = wash_then_charge = _nothing


# --- Archivio inventato --------------------------------------------------------


def signal(x: float, y: float) -> int:
    return round(-42 - math.dist((x, y), (1500, 3000)) / 260)


def make_cleaning(begin: int, points: list[tuple[float, float]]) -> Cleaning:
    path = split(points)
    area = round(len(points) * 0.15 * LANE_MM / 1000, 1)
    duration = round(area * 72)
    return Cleaning(
        id=begin, begin_ts=begin, end_ts=begin + duration, duration_s=duration, area_m2=area, complete=1,
        finish_reason="finished_cleaning", points=sum(map(len, path)), path=path, mop_path=[],
        map_png=draw_map(points), map_raw=b"demo",
    )


def fill(archive: Archive, now: int) -> None:
    """Dodici settimane di pulizie verosimili; lo studio resta indietro."""
    rng = random.Random(35)
    day = 84
    while day > 0:
        rooms = [r for r in ([1, 2, 4], [2, 1], [1, 2, 4, 3, 5], [2, 3, 4], [5, 4, 1], list(ROOMS))[rng.choice((0, 0, 1, 2, 3, 4, 5))] if r != 6 or day > 16]
        archive.save(make_cleaning(now - day * 86400 + rng.randint(-7000, 7000), room_tour(rooms, seed=day)))
        day -= rng.choice((1, 2, 2, 3, 4) if day > 30 else (1, 2, 2, 3))
    vacuum = {"fan": 103, "water": 200, "route": 300}
    wet = {"fan": 102, "water": 203, "route": 300}
    archive.save_route("Dopo cena", [{"type": "rooms", "segments": [2], "repeat": 2, "modes": vacuum}, {"type": "rooms", "segments": [2, 1], "repeat": 1, "modes": wet}], True)
    archive.save_route("Ingresso e corridoio", [{"type": "rooms", "segments": [4], "repeat": 2, "modes": wet}], True)
    for title, steps in (("Veloce", [{"type": "rooms", "segments": list(ROOMS), "repeat": 1, "modes": vacuum}]), ("Ospiti", [{"type": "rooms", "segments": [1, 2, 3], "repeat": 1, "modes": wet}])):
        archive.save_route(m.PROFILE_PREFIX + title, steps, True)
    archive.save_zone("Sotto il tavolo", [*world(800, 5000), *world(1950, 6100)])
    for level, kind, text in (("info", "finished", "Pulizia terminata"), ("warning", "consumable:sensor", "Sensori: da pulire o sostituire"), ("info", "verify", "Verifica passate: richieste 2, misurate circa 1.9")):
        archive.add_event(level, kind, text)
    for x, y in room_tour(list(ROOMS))[::14]:
        archive.add_diagnostic("cleaning", 80, signal(x, y), *world(x, y))


def patch_stats() -> None:
    """Le statistiche leggono la mappa originale del robot: qui la si sostituisce con quella inventata."""
    original = stats.build_heatmap
    background = "data:image/png;base64," + base64.b64encode(draw_map(robot=None)).decode("ascii")

    def build_heatmap(paths: list[str], map_raw: bytes | None) -> dict[str, Any]:
        return {**original(paths, None), "image": background, "calibration": CALIBRATION}

    stats.build_heatmap = build_heatmap
    stats.room_boxes = lambda map_raw: {room: box_of(room) for room in ROOMS}


async def create() -> web.Application:
    archive = Archive(pathlib.Path(":memory:"))
    fill(archive, int(time.time()))
    patch_stats()
    app = m.build_app(m.Service(DemoRobot(archive), archive, 3600), loopback_only=True)
    app.cleanup_ctx.append(m.background)
    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="Pagina di controllo con un robot finto, per provarla o per le immagini")
    parser.add_argument("--port", type=int, default=PORT)
    port = parser.parse_args().port
    print("Preparo la casa inventata...", flush=True)

    def ready(*_: Any) -> None:
        print(f"Dimostrazione con un robot finto: http://127.0.0.1:{port}  (Ctrl+C per chiudere)", flush=True)

    web.run_app(create(), host="127.0.0.1", port=port, print=ready, access_log=None)


if __name__ == "__main__":
    main()
