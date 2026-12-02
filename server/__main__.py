"""Server di controllo e dei tracciati Roborock. Si lancia con: python -m server"""

from __future__ import annotations

import argparse
import asyncio
import base64
import logging
import pathlib
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from logging.handlers import RotatingFileHandler
from typing import Any

from aiohttp import web
from roborock.exceptions import RoborockException

from . import control, stats
from .archive import Archive
from .control import ManualDrive, RouteBusy, RouteRunner, ValidationError
from .login import DATA_DIR, load_session
from .robot import Robot, RobotUnavailable

_LOGGER = logging.getLogger("server")

STATIC_DIR = pathlib.Path(__file__).resolve().parent / "static"
CONNECT_WAIT_S = 45
PAUSE_BETWEEN_RECORDS_S = 1
STATUS_MAX_AGE_S = 3
ROBOT_ERRORS = (RoborockException, RobotUnavailable, TimeoutError, OSError)
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "[::1]"}
MONITOR_S = 20
OFFLINE_AFTER = 9  # letture fallite di fila, circa tre minuti
SYNC_AFTER_FINISH_S = 90
CONSUMABLES_EVERY_S = 12 * 3600
CONSUMABLE_REPEAT_S = 30 * 86400
VERIFY_TRIES = 5
VERIFY_WAIT_S = 3
PERIODS_DAYS = {0, 30, 90, 365}
NEGLECTED_DAYS = {3, 7, 14, 30}
DIAGNOSTICS_EVERY_S = 60
PROFILE_PREFIX = "Profilo: "
DEFAULT_SECONDS_PER_M2 = 70.0
ROOM_FLOOR_RATIO = 0.7
VERIFY_MARGIN_S = 60
VERIFY_GIVE_UP_S = 3600
VERIFY_MIN_RATIO = 0.7
LOG_MAX_BYTES = 1_000_000
CONSUMABLE_NAMES = {
    "main_brush": "Spazzola principale",
    "side_brush": "Spazzola laterale",
    "filter": "Filtro",
    "sensor": "Sensori",
}


def _describe(err: Exception) -> str:
    return f"{type(err).__name__}: {err}"[:300]


class Service:
    """Tiene aggiornato l'archivio: il robot ricorda solo le ultime pulizie."""

    def __init__(self, robot: Robot, archive: Archive, interval_s: int) -> None:
        self.robot = robot
        self.archive = archive
        self.interval_s = interval_s
        self.runner = RouteRunner(robot)
        self.manual = ManualDrive(robot, self.runner)
        self.robot_status: dict[str, Any] = {}
        self.status_at = 0.0
        self.last_sync: int | None = None
        self.last_error: str | None = None
        self.syncing = False
        self._wake = asyncio.Event()

    def request_sync(self) -> None:
        self._wake.set()

    async def run(self) -> None:
        while True:
            await self.sync()
            try:
                async with asyncio.timeout(self.interval_s):
                    await self._wake.wait()
            except TimeoutError:
                pass
            self._wake.clear()

    async def refresh_status(self) -> None:
        status_now = await self.robot.status()
        if status_now.get("in_cleaning"):
            status_now["estimate"] = await self.robot.estimate()
        self.robot_status = status_now
        self.status_at = time.monotonic()

    async def named_rooms(self) -> list[dict[str, Any]]:
        custom = self.archive.room_names()
        return [{**room, "name": custom.get(room["id"], room["name"])} for room in await self.robot.rooms()]

    async def sample_diagnostics(self) -> None:
        status_now = self.robot_status
        busy = bool(status_now.get("in_cleaning")) and status_now.get("state_code") not in control.DOCKED_STATES
        sample = await self.robot.diagnostic_sample(with_position=busy)
        self.archive.add_diagnostic(status_now.get("state"), status_now.get("battery"), sample["rssi"], sample["x"], sample["y"])

    async def known_rooms(self) -> set[int]:
        return {room["id"] for room in await self.robot.rooms()}

    def known_modes(self) -> dict[str, set[int]]:
        return {kind: {option["code"] for option in options} for kind, options in self.robot.modes().items()}

    async def monitor(self) -> None:
        """Controlla il robot anche a pagina chiusa e registra gli avvisi."""
        previous: dict[str, Any] | None = None
        failures = 0
        sync_at: float | None = None
        consumables_at = 0.0
        diagnostics_at = 0.0
        while True:
            await asyncio.sleep(MONITOR_S)
            if self.manual.active:
                continue  # durante la guida il canale serve ai movimenti
            try:
                if previous is None and not self.robot.connected:
                    continue
                await self.refresh_status()
            except Exception:  # un'interruzione non deve fermare il controllo
                failures += 1
                if failures == OFFLINE_AFTER:
                    self.archive.add_event("warning", "offline", "Robot non raggiungibile")
                continue
            if failures >= OFFLINE_AFTER:
                self.archive.add_event("info", "online", "Robot di nuovo raggiungibile")
            failures = 0
            if self.detect_events(previous, self.robot_status):
                sync_at = time.monotonic() + SYNC_AFTER_FINISH_S
            previous = dict(self.robot_status)
            now = time.monotonic()
            if sync_at is not None and now >= sync_at:
                sync_at = None
                self.request_sync()
            if now >= consumables_at:
                consumables_at = now + CONSUMABLES_EVERY_S
                await self.check_consumables()
            if now >= diagnostics_at:
                diagnostics_at = now + DIAGNOSTICS_EVERY_S
                try:
                    await self.sample_diagnostics()
                except Exception:  # la diagnostica non deve disturbare il controllo
                    _LOGGER.exception("Campione diagnostico non riuscito")

    def detect_events(self, previous: dict[str, Any] | None, current: dict[str, Any]) -> bool:
        """Registra gli avvisi di un cambio di stato. Vero se una pulizia e' appena finita."""
        if current.get("error") and (previous is None or previous.get("error") != current["error"]):
            self.archive.add_event("error", "error", f"Errore del robot: {current['error']}")
        finished = previous is not None and previous.get("in_cleaning") != 0 and current.get("in_cleaning") == 0
        if finished and not current.get("error"):
            self.archive.add_event("info", "finished", "Pulizia terminata")
        return finished

    async def check_consumables(self) -> None:
        try:
            hours_left = await self.robot.consumables()
        except Exception:  # si riprova al controllo successivo
            _LOGGER.exception("Lettura dei materiali di consumo non riuscita")
            return
        since = int(time.time()) - CONSUMABLE_REPEAT_S
        for name, hours in hours_left.items():
            kind = f"consumable:{name}"
            if hours is not None and hours <= 0 and not self.archive.event_seen_since(kind, since):
                label = CONSUMABLE_NAMES.get(name, name)
                self.archive.add_event("warning", kind, f"{label}: da pulire o sostituire")

    async def save_restrictions(self, data: dict[str, list[list[int]]]) -> dict[str, Any]:
        self.runner.ensure_idle()
        if not control.is_free(await self.robot.status()):
            raise RouteBusy("Il robot e' occupato o ha una pulizia in sospeso: fermala prima")
        live = await self.robot.live_map()
        if live is None:
            raise RobotUnavailable("Mappa non disponibile")
        before = live["restrictions"]
        self.archive.add_restriction_backup(before)
        await self.robot.save_restrictions(data["walls"], data["no_go"], data["no_mop"])
        after = before
        verified = False
        for _ in range(VERIFY_TRIES):
            await asyncio.sleep(VERIFY_WAIT_S)
            live = await self.robot.live_map()
            if live is not None:
                after = live["restrictions"]
                verified = control.same_restrictions(data, after)
                if verified:
                    break
        return {"verified": verified, "carpet_kept": after["no_carpet"] == before["no_carpet"], "restrictions": after}

    async def sync(self) -> None:
        if self.manual.active:
            return
        self.syncing = True
        try:
            await self._ensure_connected()
            await self.refresh_status()
            missing = set(await self.robot.record_ids()) - self.archive.ids_complete()
            errors = [err for record_id in sorted(missing) if (err := await self._archive(record_id))]
            self.verify_passes()
            self.last_sync = int(time.time())
            self.last_error = f"{len(errors)} pulizie non salvate: {errors[0]}" if errors else None
            _LOGGER.info("Sincronizzazione completata: %d pulizie richieste", len(missing))
        except Exception as err:  # il ciclo deve restare vivo: l'errore si vede nella pagina
            self.last_error = _describe(err)
            _LOGGER.exception("Sincronizzazione non riuscita")
        finally:
            self.syncing = False

    def verify_passes(self) -> None:
        """Confronta le passate richieste dai percorsi con quelle misurate sul tracciato."""
        waiting = []
        boxes: dict[int, Any] | None = None
        for check in self.runner.pending_checks:
            paths = self.archive.paths_between(check["begin"] - VERIFY_MARGIN_S, check["end"] + VERIFY_MARGIN_S)
            if not paths:
                if time.time() - check["end"] < VERIFY_GIVE_UP_S:
                    waiting.append(check)
                continue
            if check["type"] == "rooms":
                if boxes is None:
                    boxes = stats.room_boxes(self.archive.latest_map_raw())
                areas = [boxes[room] for room in check["segments"] if room in boxes]
            else:
                areas = [tuple(zone) for zone in check["zones"]]
            measured = [value for area in areas if (value := stats.measure_passes(paths, area)) is not None]
            if not measured:
                self.archive.add_event("warning", "verify", "Verifica passate: il tracciato non entra nell'area richiesta")
                continue
            average = round(sum(measured) / len(measured), 1)
            enough = average >= check["repeat"] * VERIFY_MIN_RATIO
            self.archive.add_event(
                "info" if enough else "warning",
                "verify",
                f"Verifica passate: richieste {check['repeat']}, misurate circa {average}",
            )
        self.runner.pending_checks[:] = waiting

    async def _archive(self, record_id: int) -> str | None:
        """Salva una pulizia: se fallisce, le altre si salvano comunque."""
        try:
            self.archive.save(await self.robot.fetch_cleaning(record_id))
        except Exception as err:
            _LOGGER.exception("Pulizia %s non salvata", record_id)
            return _describe(err)
        await asyncio.sleep(PAUSE_BETWEEN_RECORDS_S)
        return None

    async def _ensure_connected(self) -> None:
        await self.robot.connect()
        for _ in range(CONNECT_WAIT_S):
            if self.robot.connected:
                return
            await asyncio.sleep(1)
        raise RobotUnavailable("Connessione al robot non riuscita")


routes = web.RouteTableDef()
SERVICE = web.AppKey("service", Service)
LOOPBACK_ONLY = web.AppKey("loopback_only", bool)


def _error(status: int, message: str) -> web.Response:
    return web.json_response({"error": message}, status=status)


@web.middleware
async def guard(
    request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]
) -> web.StreamResponse:
    """Un sito aperto nel browser non deve poter leggere la mappa o muovere il robot."""
    if request.app[LOOPBACK_ONLY] and request.host.rsplit(":", 1)[0] not in LOOPBACK_HOSTS:
        return _error(403, "Host non consentito")
    if request.method != "GET":
        origin = request.headers.get("Origin")
        if origin is not None and origin.split("://", 1)[-1] != request.host:
            return _error(403, "Origine non consentita")
        if request.content_type != "application/json":
            return _error(415, "Serve application/json")
    try:
        return await handler(request)
    except ValidationError as err:
        return _error(400, str(err))
    except RouteBusy as err:
        return _error(409, str(err))
    except ROBOT_ERRORS as err:
        return _error(503, _describe(err))


async def _body(request: web.Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except ValueError as err:
        raise ValidationError("JSON non valido") from err
    if not isinstance(body, dict):
        raise ValidationError("Richiesta non valida")
    return body


def _done() -> web.Response:
    return web.json_response({"ok": True})


@routes.get("/")
async def index(_: web.Request) -> web.FileResponse:
    return web.FileResponse(STATIC_DIR / "index.html")


@routes.get("/api/status")
async def status(request: web.Request) -> web.Response:
    service = request.app[SERVICE]
    status_error = None
    if service.robot.connected and time.monotonic() - service.status_at >= STATUS_MAX_AGE_S:
        try:
            await service.refresh_status()
        except ROBOT_ERRORS as err:
            status_error = _describe(err)
    return web.json_response(
        {
            "connected": service.robot.connected,
            "local": service.robot.local,
            **service.robot_status,
            "route_run": service.runner.progress,
            "route_active": service.runner.active,
            "manual_active": service.manual.active,
            "last_event_id": service.archive.last_event_id(),
            "syncing": service.syncing,
            "last_sync": service.last_sync,
            "last_error": service.last_error or status_error,
            "interval_s": service.interval_s,
        }
    )


@routes.post("/api/sync")
async def sync_now(request: web.Request) -> web.Response:
    request.app[SERVICE].request_sync()
    return web.json_response({"requested": True}, status=202)


@routes.get("/api/cleanings")
async def cleanings(request: web.Request) -> web.Response:
    return web.json_response(request.app[SERVICE].archive.list())


@routes.get(r"/api/cleanings/{id:\d+}")
async def cleaning(request: web.Request) -> web.Response:
    item = request.app[SERVICE].archive.get(int(request.match_info["id"]))
    if item is None:
        raise web.HTTPNotFound()
    return web.json_response(item)


@routes.get(r"/api/cleanings/{id:\d+}/map.png")
async def cleaning_map(request: web.Request) -> web.Response:
    png = request.app[SERVICE].archive.png(int(request.match_info["id"]))
    if png is None:
        raise web.HTTPNotFound()
    return web.Response(body=png, content_type="image/png")


@routes.get("/api/live/map.png")
async def live_map_png(request: web.Request) -> web.Response:
    live = await request.app[SERVICE].robot.live_map()
    if live is None:
        raise RobotUnavailable("Mappa non disponibile")
    return web.Response(body=live["png"], content_type="image/png")


@routes.get("/api/live")
async def live_map(request: web.Request) -> web.Response:
    live = await request.app[SERVICE].robot.live_map()
    if live is None:
        raise RobotUnavailable("Mappa non disponibile")
    image = "data:image/png;base64," + base64.b64encode(live["png"]).decode("ascii")
    return web.json_response(
        {"image": image, "calibration": live["calibration"], "restrictions": live["restrictions"]}
    )


@routes.get("/api/control")
async def control_info(request: web.Request) -> web.Response:
    robot = request.app[SERVICE].robot
    rooms = await request.app[SERVICE].named_rooms()
    consumables = await robot.consumables()
    routines = await robot.routines()
    return web.json_response(
        {"rooms": rooms, "modes": robot.modes(), "consumables": consumables, "routines": routines}
    )


@routes.post("/api/action")
async def action(request: web.Request) -> web.Response:
    service = request.app[SERVICE]
    robot = service.robot
    name = (await _body(request)).get("action")
    actions = {
        "start": robot.start,
        "pause": robot.pause,
        "stop": robot.stop,
        "dock": robot.dock,
        "locate": robot.locate,
        "wash": robot.start_wash,
        "stop_wash": robot.stop_wash,
        "empty_dust": robot.start_dust,
        "stop_dust": robot.stop_dust,
        "resolve_error": robot.resolve_error,
        "backup_map": robot.backup_map,
        "skip_area": robot.skip_area,
        "wash_then_charge": robot.wash_then_charge,
        "dry": robot.start_dry,
        "stop_dry": robot.stop_dry,
    }
    if not isinstance(name, str) or name not in actions:
        raise ValidationError("Azione sconosciuta")
    if name in ("stop", "dock"):
        await service.runner.cancel()  # altrimenti il percorso invierebbe il passo successivo
        await service.manual.stop()
    elif service.manual.active and name != "locate":
        raise RouteBusy("La guida manuale e' attiva: disattivala prima")
    elif name == "start" and service.runner.active:
        # Durante un percorso "Avvia" riprende solo una pausa: altrimenti partirebbe tutta la casa.
        if (await robot.status()).get("state_code") != control.PAUSED_STATE:
            raise RouteBusy("Un percorso e' in esecuzione: usa Pausa o Ferma percorso")
    await actions[name]()
    return _done()


@routes.get("/api/settings")
async def read_settings(request: web.Request) -> web.Response:
    return web.json_response(await request.app[SERVICE].robot.settings())


@routes.post("/api/settings")
async def write_setting(request: web.Request) -> web.Response:
    robot = request.app[SERVICE].robot
    body = await _body(request)
    name = body.get("name")
    current = await robot.settings()
    options = {**current["options"], "rooms": await request.app[SERVICE].known_rooms()}
    value = control.validate_setting(name, body.get("value"), options)
    await robot.set_setting(name, value)
    updated = await robot.settings()
    return web.json_response({"settings": updated, "applied": updated["values"].get(name) == value})


@routes.get("/api/features")
async def features(request: web.Request) -> web.Response:
    return web.json_response(request.app[SERVICE].robot.features())


@routes.post("/api/manual/start")
async def manual_start(request: web.Request) -> web.Response:
    await request.app[SERVICE].manual.start()
    return _done()


@routes.post("/api/manual/move")
async def manual_move(request: web.Request) -> web.Response:
    body = await _body(request)
    sent = await request.app[SERVICE].manual.move(body.get("velocity"), body.get("rotation"))
    return web.json_response({"sent": sent})


@routes.post("/api/manual/stop")
async def manual_stop(request: web.Request) -> web.Response:
    await request.app[SERVICE].manual.stop()
    return _done()


@routes.post("/api/restrictions")
async def save_restrictions(request: web.Request) -> web.Response:
    service = request.app[SERVICE]
    return web.json_response(await service.save_restrictions(control.validate_restrictions(await _body(request))))


@routes.get("/api/restrictions/backup")
async def restrictions_backup(request: web.Request) -> web.Response:
    return web.json_response({"backup": request.app[SERVICE].archive.last_restriction_backup()})


@routes.post("/api/restrictions/restore")
async def restore_restrictions(request: web.Request) -> web.Response:
    service = request.app[SERVICE]
    backup = service.archive.last_restriction_backup()
    if backup is None:
        raise ValidationError("Nessuna copia disponibile")
    return web.json_response(await service.save_restrictions(control.validate_restrictions(backup)))


def _period_start(request: web.Request) -> int:
    try:
        days = int(request.query.get("days", "0"))
    except ValueError as err:
        raise ValidationError("Periodo non valido") from err
    if days not in PERIODS_DAYS:
        raise ValidationError("Periodo non valido")
    return int(time.time()) - days * 86400 if days else 0


@routes.get("/api/stats")
async def statistics(request: web.Request) -> web.Response:
    rows = request.app[SERVICE].archive.stats_rows(_period_start(request))
    return web.json_response(stats.build_stats(rows))


@routes.get("/api/heatmap")
async def heatmap(request: web.Request) -> web.Response:
    paths, map_raw = request.app[SERVICE].archive.heatmap_rows(_period_start(request))
    return web.json_response(await asyncio.to_thread(stats.build_heatmap, paths, map_raw))


@routes.get("/api/events")
async def events(request: web.Request) -> web.Response:
    return web.json_response(request.app[SERVICE].archive.events())


@routes.post("/api/mode")
async def mode(request: web.Request) -> web.Response:
    robot = request.app[SERVICE].robot
    body = await _body(request)
    kind = body.get("kind")
    options = robot.modes().get(kind) if isinstance(kind, str) else None
    if options is None or body.get("code") not in {option["code"] for option in options}:
        raise ValidationError("Modalita' non valida")
    await robot.set_modes({kind: body["code"]})
    status_now = await robot.status()
    return web.json_response({"applied": status_now.get(kind) == body["code"], "status": status_now})


@routes.get("/api/neglected")
async def neglected(request: web.Request) -> web.Response:
    service = request.app[SERVICE]
    try:
        days = int(request.query.get("days", "7"))
    except ValueError as err:
        raise ValidationError("Periodo non valido") from err
    if days not in NEGLECTED_DAYS:
        raise ValidationError("Periodo non valido")
    names = {room["id"]: room["name"] for room in await service.named_rooms()}
    paths, map_raw = service.archive.neglected_rows()

    def build() -> dict[str, Any]:
        return stats.build_neglected(paths, stats.room_boxes(map_raw), names, days, int(time.time()))

    return web.json_response(await asyncio.to_thread(build))


@routes.post("/api/clean/rooms")
async def clean_rooms(request: web.Request) -> web.Response:
    service = request.app[SERVICE]
    service.runner.ensure_idle()
    body = await _body(request)
    segments = control.validate_segments(body.get("segments"), await service.known_rooms())
    await service.robot.clean_rooms(segments, control.validate_repeat(body.get("repeat", 1)))
    return _done()


@routes.post("/api/clean/zones")
async def clean_zones(request: web.Request) -> web.Response:
    service = request.app[SERVICE]
    service.runner.ensure_idle()
    body = await _body(request)
    zones = control.validate_zones(body.get("zones"))
    await service.robot.clean_zones(zones, control.validate_repeat(body.get("repeat", 1)))
    return _done()


@routes.post("/api/goto")
async def goto(request: web.Request) -> web.Response:
    service = request.app[SERVICE]
    service.runner.ensure_idle()
    body = await _body(request)
    x, y = control.validate_point(body.get("x"), body.get("y"))
    await service.robot.goto(x, y)
    return _done()


@routes.post(r"/api/routines/{id:\d+}/run")
async def run_routine(request: web.Request) -> web.Response:
    service = request.app[SERVICE]
    service.runner.ensure_idle()
    routine_id = int(request.match_info["id"])
    if routine_id not in {routine["id"] for routine in await service.robot.routines()}:
        raise web.HTTPNotFound()
    await service.robot.run_routine(routine_id)
    return _done()


@routes.get("/api/routes")
async def list_routes(request: web.Request) -> web.Response:
    return web.json_response(request.app[SERVICE].archive.routes())


@routes.post("/api/routes")
async def create_route(request: web.Request) -> web.Response:
    service = request.app[SERVICE]
    route = control.validate_route(await _body(request), await service.known_rooms(), service.known_modes())
    return web.json_response({"id": service.archive.save_route(*route)}, status=201)


@routes.put(r"/api/routes/{id:\d+}")
async def update_route(request: web.Request) -> web.Response:
    service = request.app[SERVICE]
    route = control.validate_route(await _body(request), await service.known_rooms(), service.known_modes())
    if not service.archive.update_route(int(request.match_info["id"]), *route):
        raise web.HTTPNotFound()
    return _done()


@routes.post(r"/api/routes/{id:\d+}/duplicate")
async def duplicate_route(request: web.Request) -> web.Response:
    archive = request.app[SERVICE].archive
    route = archive.route(int(request.match_info["id"]))
    if route is None:
        raise web.HTTPNotFound()
    name = f"{route['name']} (copia)"[:control.MAX_NAME]
    return web.json_response({"id": archive.save_route(name, route["steps"], route["return_to_dock"])}, status=201)


@routes.get(r"/api/routes/{id:\d+}/preview")
async def preview_route(request: web.Request) -> web.Response:
    service = request.app[SERVICE]
    route = service.archive.route(int(request.match_info["id"]))
    if route is None:
        raise web.HTTPNotFound()
    steps = control.merge_steps(route["steps"])
    boxes = await asyncio.to_thread(stats.room_boxes, service.archive.latest_map_raw())
    areas = {room: (b[2] - b[0]) * (b[3] - b[1]) / 1_000_000 * ROOM_FLOOR_RATIO for room, b in boxes.items()}
    rates = sorted(r["duration_s"] / r["area_m2"] for r in service.archive.stats_rows(0) if r["area_m2"] and r["duration_s"])
    rate = rates[len(rates) // 2] if rates else DEFAULT_SECONDS_PER_M2
    status_now = service.robot_status if service.robot_status else await service.robot.status()
    used = {room: list(boxes[room]) for step in steps if step["type"] == "rooms" for room in step["segments"] if room in boxes}
    return web.json_response(
        {
            "steps": steps,
            "rooms": used,
            "minutes": control.estimate_minutes(steps, areas, rate),
            "problems": control.preflight_problems(status_now, steps),
        }
    )


@routes.post("/api/profiles/seed")
async def seed_profiles(request: web.Request) -> web.Response:
    """Crea i profili base, poi modificabili: non sovrascrive quelli gia' presenti."""
    service = request.app[SERVICE]
    rooms = [room["id"] for room in await service.named_rooms()]
    existing = {route["name"] for route in service.archive.routes()}
    vacuum = {"fan": 102, "water": 200, "route": 300}
    profiles = {
        "Veloce": [{"type": "rooms", "segments": rooms, "repeat": 1, "modes": vacuum}],
        "Ospiti": [{"type": "rooms", "segments": rooms, "repeat": 1, "modes": {"fan": 103, "water": 201, "route": 300}}],
        "A fondo": [
            {"type": "rooms", "segments": rooms, "repeat": 2, "modes": {"fan": 104, "water": 200, "route": 300}},
            {"type": "rooms", "segments": rooms, "repeat": 1, "modes": {"fan": 105, "water": 203, "route": 303}},
        ],
    }
    created = 0
    for name, steps in profiles.items():
        title = PROFILE_PREFIX + name
        if title not in existing:
            service.archive.save_route(title, steps, True)
            created += 1
    return web.json_response({"created": created}, status=201)


@routes.post(r"/api/rooms/{id:\d+}/name")
async def rename_room(request: web.Request) -> web.Response:
    service = request.app[SERVICE]
    room_id = int(request.match_info["id"])
    if room_id not in await service.known_rooms():
        raise web.HTTPNotFound()
    value = (await _body(request)).get("name")
    service.archive.set_room_name(room_id, control.validate_name(value, "Nome") if value else None)
    return _done()


@routes.get("/api/zones")
async def list_zones(request: web.Request) -> web.Response:
    return web.json_response(request.app[SERVICE].archive.zones())


@routes.post("/api/zones")
async def create_zone(request: web.Request) -> web.Response:
    body = await _body(request)
    name = control.validate_name(body.get("name"), "Nome")
    zone = control.validate_zones([body.get("zone")])[0]
    return web.json_response({"id": request.app[SERVICE].archive.save_zone(name, zone)}, status=201)


@routes.delete(r"/api/zones/{id:\d+}")
async def delete_zone(request: web.Request) -> web.Response:
    if not request.app[SERVICE].archive.delete_zone(int(request.match_info["id"])):
        raise web.HTTPNotFound()
    return _done()


@routes.post("/api/strips")
async def strips(request: web.Request) -> web.Response:
    body = await _body(request)
    return web.json_response(
        {"steps": control.strip_zones(body.get("zone"), body.get("width", 300), body.get("step", 150), body.get("repeat", 1))}
    )


@routes.get("/api/diagnostics")
async def diagnostics(request: web.Request) -> web.Response:
    return web.json_response(request.app[SERVICE].archive.diagnostics())


@routes.delete(r"/api/routes/{id:\d+}")
async def delete_route(request: web.Request) -> web.Response:
    if not request.app[SERVICE].archive.delete_route(int(request.match_info["id"])):
        raise web.HTTPNotFound()
    return _done()


@routes.post(r"/api/routes/{id:\d+}/run")
async def run_route(request: web.Request) -> web.Response:
    service = request.app[SERVICE]
    route = service.archive.route(int(request.match_info["id"]))
    if route is None:
        raise web.HTTPNotFound()
    await service.runner.start(route)
    return _done()


@routes.post("/api/routes/stop")
async def stop_route(request: web.Request) -> web.Response:
    service = request.app[SERVICE]
    if await service.runner.cancel():
        await service.robot.stop()
    return _done()


async def background(app: web.Application) -> AsyncIterator[None]:
    service = app[SERVICE]
    tasks = [asyncio.create_task(service.run()), asyncio.create_task(service.monitor())]
    yield
    await service.runner.cancel()
    try:
        await service.manual.stop()
    except ROBOT_ERRORS:
        _LOGGER.warning("Chiusura della guida manuale non riuscita")
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await service.robot.close()
    service.archive.close()


def build_app(service: Service, loopback_only: bool) -> web.Application:
    app = web.Application(middlewares=[guard], client_max_size=256 * 1024)
    app[SERVICE] = service
    app[LOOPBACK_ONLY] = loopback_only
    app.add_routes(routes)
    return app


def main() -> int:
    parser = argparse.ArgumentParser(description="Server di controllo e dei tracciati Roborock")
    parser.add_argument("--host", default="127.0.0.1", help="indirizzo di ascolto")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--interval", type=int, default=15, help="minuti tra le sincronizzazioni")
    args = parser.parse_args()

    DATA_DIR.mkdir(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            *([logging.StreamHandler()] if sys.stderr else []),  # con pythonw non c'e' console
            RotatingFileHandler(DATA_DIR / "server.log", maxBytes=LOG_MAX_BYTES, backupCount=3, encoding="utf-8"),
        ],
    )
    session = load_session()
    if session is None:
        print("Nessuna sessione: esegui prima  python -m server.login")
        return 1

    # Su Windows il client MQTT richiede il loop a selector, non quello predefinito.
    loop = asyncio.SelectorEventLoop()
    asyncio.set_event_loop(loop)

    service = Service(Robot(*session), Archive(DATA_DIR / "roborock.db"), args.interval * 60)
    app = build_app(service, loopback_only=args.host in ("127.0.0.1", "localhost", "::1"))
    app.cleanup_ctx.append(background)
    web.run_app(app, host=args.host, port=args.port, loop=loop, print=None, access_log=None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
