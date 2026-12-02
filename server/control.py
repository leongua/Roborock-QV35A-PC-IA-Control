"""Controllo dei dati in arrivo dal browser ed esecuzione dei percorsi a passi."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from .robot import Robot, modes_conflict

_LOGGER = logging.getLogger(__name__)

MAX_STEPS = 150
MAX_ZONES = 5
MAX_REPEAT = 3
MAX_NAME = 60
MIN_ZONE_SIDE_MM = 200
COORD_MAX = 65535

POLL_S = 3.0
START_TIMEOUT_S = 60.0
GOTO_START_TIMEOUT_S = 8.0
GOTO_POLL_S = 1.0  # tra punti vicini lo spostamento dura pochi secondi
STEP_TIMEOUT_S = 4 * 3600.0
MAX_POLL_FAILURES = 20
MAX_RESTRICTION_VERTICES = 68  # limite del firmware Roborock
RESTRICTION_TOLERANCE_MM = 60
MANUAL_MAX_VELOCITY = 0.3
MANUAL_MAX_ROTATION = 180
MANUAL_IDLE_S = 30.0
MANUAL_WATCHDOG_S = 2.0
MANUAL_READY_S = 8.0  # il robot entra in modalita' manuale con qualche secondo di ritardo
MANUAL_READY_POLL_S = 0.5
MANUAL_STATE = 7
STRIP_MAX_WIDTH = 1500
STRIP_MIN_STEP = 100
GOTO_ESTIMATE_S = 15.0
STEP_OVERHEAD_S = 60.0
MIN_BATTERY = 20
WATER_OFF = 200
ERROR_POLL_S = 5.0
ERROR_WAIT_S = 6 * 3600.0
MODE_CHECKS_DONE = 2
MIN_WASH_INTERVAL_S = 300
MAX_WASH_INTERVAL_S = 3600
# Appena tornato in base il robot risulta in carica, poi la base inizia a svuotare o lavare.
DOCK_SETTLE_S = 60.0

# Stati in cui il robot e' fermo. Vale solo se non ha una pulizia in sospeso:
# durante la ricarica a meta' pulizia lo stato e' "charging" ma in_cleaning non e' zero.
FREE_STATES = {2, 3, 8, 100}  # charger_disconnected, idle, charging, charging_complete
# Durante uno spostamento: avvio, comando a distanza, manuale, in pausa, verso il punto.
GOTO_ACTIVE_STATES = {1, 4, 7, 10, 16}
DOCKED_STATES = {8, 100}  # charging, charging_complete
ERROR_STATES = {9, 12}  # charging_problem, error
PAUSED_STATE = 10
AWAY_IDLE_STATES = {2, 3}  # fermo lontano dalla base
RESUME_STATES = {2, 3, 10}  # fermo o in pausa con una pulizia ancora aperta


class ValidationError(Exception):
    """I dati ricevuti non sono accettabili."""


class RouteBusy(Exception):
    """Un percorso e' gia' in esecuzione oppure il robot e' occupato."""


class RouteFailed(Exception):
    """Il percorso non puo' proseguire."""


def _int(value: Any, low: int, high: int, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValidationError(f"{label} non valido")
    return value


def validate_repeat(value: Any) -> int:
    return _int(value, 1, MAX_REPEAT, "Numero di passate")


def validate_segments(value: Any, known: set[int]) -> list[int]:
    if not isinstance(value, list) or not value:
        raise ValidationError("Seleziona almeno una stanza")
    segments = [_int(item, 0, COORD_MAX, "Stanza") for item in value]
    if unknown := set(segments) - known:
        raise ValidationError(f"Stanza sconosciuta: {sorted(unknown)}")
    return list(dict.fromkeys(segments))


def validate_point(x: Any, y: Any) -> tuple[int, int]:
    return _int(x, 0, COORD_MAX, "Coordinata x"), _int(y, 0, COORD_MAX, "Coordinata y")


def validate_zones(value: Any) -> list[list[int]]:
    if not isinstance(value, list) or not value:
        raise ValidationError("Disegna almeno una zona")
    if len(value) > MAX_ZONES:
        raise ValidationError(f"Al massimo {MAX_ZONES} zone")
    zones = []
    for zone in value:
        if not isinstance(zone, list) or len(zone) != 4:
            raise ValidationError("Zona non valida")
        x1, y1 = validate_point(zone[0], zone[1])
        x2, y2 = validate_point(zone[2], zone[3])
        left, right = sorted((x1, x2))
        bottom, top = sorted((y1, y2))
        if right - left < MIN_ZONE_SIDE_MM or top - bottom < MIN_ZONE_SIDE_MM:
            raise ValidationError("Zona troppo piccola")
        zones.append([left, bottom, right, top])
    return zones


def validate_modes(value: Any, known_modes: dict[str, set[int]]) -> dict[str, int]:
    """Modalita' scelte per un passo: quelle non indicate restano come sono."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValidationError("Modalita' non valide")
    modes: dict[str, int] = {}
    for kind, code in value.items():
        if kind not in known_modes:
            raise ValidationError("Tipo di modalita' sconosciuto")
        if isinstance(code, bool) or code not in known_modes[kind]:
            raise ValidationError("Modalita' non valida")
        modes[kind] = code
    if conflict := modes_conflict(modes):
        raise ValidationError(conflict)
    return modes


def validate_setting(name: Any, value: Any, options: dict[str, list[dict[str, Any]]]) -> Any:
    if name in ("child_lock", "led", "flow_led", "mop_dry", "collision_avoid", "carpet_deep", "ground_follow", "pet_deep", "leak_guard", "carpet_boost", "corner"):
        if not isinstance(value, bool):
            raise ValidationError("Valore non valido")
        return value
    if name == "clean_sequence":
        known = set(options.get("rooms") or [])
        if not isinstance(value, list) or not value or len(set(map(str, value))) != len(value):
            raise ValidationError("Ordine non valido")
        return validate_segments(value, known)
    if name == "volume":
        return _int(value, 0, 100, "Volume")
    if name in ("dust_mode", "wash_mode"):
        if isinstance(value, bool) or value not in {option["code"] for option in options[name]}:
            raise ValidationError("Valore non valido")
        return value
    if name == "smart_wash":
        if not isinstance(value, dict) or not isinstance(value.get("enabled"), bool):
            raise ValidationError("Valore non valido")
        return {
            "enabled": value["enabled"],
            "interval": _int(value.get("interval"), MIN_WASH_INTERVAL_S, MAX_WASH_INTERVAL_S, "Intervallo"),
        }
    raise ValidationError("Impostazione sconosciuta")


def validate_steps(
    value: Any, known_rooms: set[int], known_modes: dict[str, set[int]] | None = None
) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not value:
        raise ValidationError("Il percorso non ha passi")
    if len(value) > MAX_STEPS:
        raise ValidationError(f"Al massimo {MAX_STEPS} passi")
    known_modes = known_modes or {}
    steps: list[dict[str, Any]] = []
    for step in value:
        kind = step.get("type") if isinstance(step, dict) else None
        if kind == "rooms":
            steps.append(
                {
                    "type": "rooms",
                    "segments": validate_segments(step.get("segments"), known_rooms),
                    "repeat": validate_repeat(step.get("repeat", 1)),
                    "modes": validate_modes(step.get("modes"), known_modes),
                }
            )
        elif kind == "zones":
            steps.append(
                {
                    "type": "zones",
                    "zones": validate_zones(step.get("zones")),
                    "repeat": validate_repeat(step.get("repeat", 1)),
                    "modes": validate_modes(step.get("modes"), known_modes),
                }
            )
        elif kind == "goto":
            x, y = validate_point(step.get("x"), step.get("y"))
            steps.append({"type": "goto", "x": x, "y": y})
        else:
            raise ValidationError("Tipo di passo sconosciuto")
    return steps


def validate_route(
    body: Any, known_rooms: set[int], known_modes: dict[str, set[int]] | None = None
) -> tuple[str, list[dict[str, Any]], bool]:
    if not isinstance(body, dict):
        raise ValidationError("Richiesta non valida")
    name = body.get("name")
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > MAX_NAME:
        raise ValidationError("Dai un nome al percorso")
    steps = validate_steps(body.get("steps"), known_rooms, known_modes)
    return name.strip(), steps, bool(body.get("return_to_dock", True))


def _coords(value: Any, count: int, label: str) -> list[int]:
    if not isinstance(value, list) or len(value) != count:
        raise ValidationError(f"{label} non valido")
    return [_int(item, 0, COORD_MAX, label) for item in value]


def validate_restrictions(body: Any) -> dict[str, list[list[int]]]:
    if not isinstance(body, dict):
        raise ValidationError("Richiesta non valida")
    data: dict[str, list[list[int]]] = {}
    for key, count, label in (("walls", 4, "Muro"), ("no_go", 8, "Zona vietata"), ("no_mop", 8, "Zona no-lavaggio")):
        items = body.get(key)
        if not isinstance(items, list):
            raise ValidationError(f"{label}: elenco mancante")
        data[key] = [_coords(item, count, label) for item in items]
    vertices = len(data["walls"]) * 2 + (len(data["no_go"]) + len(data["no_mop"])) * 4
    if vertices > MAX_RESTRICTION_VERTICES:
        raise ValidationError("Troppe zone e muri: il robot ne accetta di meno")
    return data


def same_restrictions(wanted: dict[str, list[list[int]]], actual: dict[str, list[list[int]]]) -> bool:
    """Il robot puo' arrotondare leggermente le coordinate salvate."""
    for key in ("walls", "no_go", "no_mop"):
        left, right = sorted(wanted[key]), sorted(actual[key])
        if len(left) != len(right):
            return False
        for a, b in zip(left, right):
            if any(abs(x - y) > RESTRICTION_TOLERANCE_MM for x, y in zip(a, b)):
                return False
    return True


def is_free(status: dict[str, Any]) -> bool:
    return (
        status.get("state_code") in FREE_STATES
        and status.get("in_cleaning") == 0
        and status.get("in_returning") == 0
    )


def uses_water(steps: list[dict[str, Any]]) -> bool:
    """Un passo che non spegne esplicitamente l'acqua potrebbe usarla."""
    return any(
        step["type"] != "goto" and (step.get("modes") or {}).get("water") != WATER_OFF for step in steps
    )


def preflight_problems(status: dict[str, Any], steps: list[dict[str, Any]]) -> list[str]:
    """Motivi per cui un percorso si bloccherebbe subito."""
    problems = []
    if status.get("error"):
        problems.append(f"Il robot segnala un errore: {status['error']}")
    if (status.get("battery") or 0) < MIN_BATTERY:
        problems.append(f"Batteria sotto il {MIN_BATTERY}%")
    if uses_water(steps) and status.get("water_shortage"):
        problems.append("Acqua insufficiente: riempi il serbatoio")
    return problems


def goto_finished(status: dict[str, Any]) -> bool:
    """Arrivato al punto il robot resta dov'e', in uno stato che dipende dal firmware."""
    return (
        status.get("state_code") not in GOTO_ACTIVE_STATES
        and status.get("in_cleaning") == 0
        and status.get("in_returning") == 0
    )


def merge_steps(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Unisce stanze e zone consecutive: il robot le fa di seguito senza tornare alla base."""
    merged: list[dict[str, Any]] = []
    for step in steps:
        previous = merged[-1] if merged else None
        same = (
            previous is not None
            and previous["type"] == step["type"]
            and step["type"] in ("rooms", "zones")
            and previous.get("repeat") == step.get("repeat")
            and (previous.get("modes") or {}) == (step.get("modes") or {})
        )
        if same and step["type"] == "rooms":
            assert previous is not None
            previous["segments"] = list(dict.fromkeys(previous["segments"] + step["segments"]))
            previous["ordered"] = True
        elif same and len(previous["zones"]) + len(step["zones"]) <= MAX_ZONES:  # type: ignore[index]
            previous["zones"] = previous["zones"] + step["zones"]  # type: ignore[index]
        else:
            merged.append(dict(step))
    return merged


def status_error(status: dict[str, Any]) -> str | None:
    if status.get("error"):
        return str(status["error"])
    if status.get("state_code") in ERROR_STATES:
        return str(status.get("state"))
    return None


class RouteRunner:
    """Esegue un passo per volta e aspetta che il robot abbia finito prima del successivo."""

    def __init__(self, robot: Robot) -> None:
        self._robot = robot
        self._task: asyncio.Task[None] | None = None
        self.progress: dict[str, Any] | None = None
        self.manual_active = False
        self.pending_checks: list[dict[str, Any]] = []

    @property
    def active(self) -> bool:
        return self._task is not None and not self._task.done()

    def ensure_idle(self) -> None:
        if self.active:
            raise RouteBusy("Un percorso e' in esecuzione: fermalo prima")
        if self.manual_active:
            raise RouteBusy("La guida manuale e' attiva: disattivala prima")

    async def start(self, route: dict[str, Any]) -> None:
        self.ensure_idle()
        status = await self._robot.status()
        if not is_free(status):
            raise RouteBusy("Il robot e' occupato o ha una pulizia in sospeso: fermala prima")
        if problems := preflight_problems(status, route["steps"]):
            raise RouteBusy("; ".join(problems))
        route = {**route, "steps": merge_steps(route["steps"])}
        self.progress = {
            "name": route["name"],
            "total": len(route["steps"]),
            "step": 0,
            "state": "in_corso",
            "error": None,
            "note": None,
        }
        used = {kind for step in route["steps"] for kind in step.get("modes") or {}}
        originals = {kind: status.get(kind) for kind in used}
        self._task = asyncio.create_task(self._run(route, originals))

    async def cancel(self) -> bool:
        if not self.active:
            return False
        assert self._task is not None
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)
        return True

    async def _restore_modes(self, originals: dict[str, Any]) -> None:
        """Le modalita' restano salvate nel robot: a fine percorso tornano com'erano."""
        changes = {kind: code for kind, code in originals.items() if code is not None}
        if not changes:
            return
        try:
            await self._robot.set_modes(changes)
        except Exception:  # il percorso e' gia' finito: si segnala soltanto
            _LOGGER.exception("Modalita' non ripristinate")

    async def _run(self, route: dict[str, Any], originals: dict[str, Any]) -> None:
        assert self.progress is not None
        try:
            await self._steps(route)
        finally:
            await self._restore_modes(originals)

    async def _steps(self, route: dict[str, Any]) -> None:
        assert self.progress is not None
        try:
            for index, step in enumerate(route["steps"], start=1):
                self.progress["step"] = index
                began = int(time.time())
                await self._execute(step)
                await self._wait_finished(step)
                if step["type"] != "goto":
                    self.pending_checks.append({**step, "begin": began, "end": int(time.time())})
            if route["return_to_dock"]:
                # Un comando di rientro mentre si sta agganciando alla base causa un errore ruote.
                if (await self._robot.status()).get("state_code") in AWAY_IDLE_STATES:
                    await self._robot.dock()
            self.progress["state"] = "completato"
        except asyncio.CancelledError:
            self.progress["state"] = "annullato"
            raise
        except Exception as err:  # il percorso si ferma e la pagina deve dire perche'
            self.progress["state"] = "fallito"
            self.progress["error"] = f"{type(err).__name__}: {err}"[:300]
            _LOGGER.exception("Percorso interrotto al passo %s", self.progress["step"])

    async def _wait_error_cleared(self, error: str) -> bool:
        """Aspetta che l'errore sia risolto. Vero se il passo va inviato di nuovo."""
        assert self.progress is not None
        self.progress.update(state="in_attesa", error=error)
        _LOGGER.warning("Percorso in attesa: %s", error)
        deadline = time.monotonic() + ERROR_WAIT_S
        while True:
            await asyncio.sleep(ERROR_POLL_S)
            if time.monotonic() > deadline:
                raise RouteFailed(f"Errore non risolto: {error}")
            try:
                status = await self._robot.status()
            except asyncio.CancelledError:
                raise
            except Exception:  # durante un guasto la rete puo' essere instabile
                continue
            if not status_error(status):
                break
        self.progress.update(state="in_corso", error=None)
        _LOGGER.info("Errore risolto, il percorso riprende")
        if is_free(status):
            return True
        if status.get("state_code") in RESUME_STATES and status.get("in_cleaning"):
            await self._robot.start()  # sospesa dall'errore: riprende la stessa pulizia
        return False

    async def _enforce_modes(self, wanted: dict[str, int], status: dict[str, Any], attempt: int) -> int:
        """Il robot puo' cambiare le modalita' all'avvio: si riapplicano una sola volta."""
        missing = {kind: code for kind, code in wanted.items() if status.get(kind) != code}
        if not missing:
            return MODE_CHECKS_DONE
        if attempt == 0:
            await self._robot.set_modes(missing)
            return 1
        assert self.progress is not None
        self.progress["note"] = "Il robot non ha applicato: " + ", ".join(sorted(missing))
        _LOGGER.warning("Modalita' non applicate dal robot: %s", missing)
        return MODE_CHECKS_DONE

    async def _execute(self, step: dict[str, Any]) -> None:
        if step.get("modes"):
            await self._robot.set_modes(step["modes"])
        if step["type"] == "rooms":
            await self._robot.clean_rooms(step["segments"], step["repeat"], step.get("ordered", False))
        elif step["type"] == "zones":
            await self._robot.clean_zones(step["zones"], step["repeat"])
        else:
            await self._robot.goto(step["x"], step["y"])

    async def _wait_finished(self, step: dict[str, Any]) -> None:
        start_timeout = GOTO_START_TIMEOUT_S if step["type"] == "goto" else START_TIMEOUT_S
        began = time.monotonic()
        started = False
        failures = 0
        docked_since: float | None = None
        last_seen: tuple[Any, ...] | None = None
        wanted = step.get("modes") or {}
        mode_check = 0
        poll_s = GOTO_POLL_S if step["type"] == "goto" else POLL_S
        while True:
            await asyncio.sleep(poll_s)
            elapsed = time.monotonic() - began
            if elapsed > STEP_TIMEOUT_S:
                raise RouteFailed("Il passo sta durando troppo")
            try:
                status = await self._robot.status()
            except asyncio.CancelledError:
                raise
            except Exception:  # un'interruzione breve della rete non deve fermare il percorso
                failures += 1
                if failures >= MAX_POLL_FAILURES:
                    raise
                continue
            failures = 0
            seen = tuple(status.get(key) for key in ("state", "in_cleaning", "in_returning", "fan", "water", "route"))
            if seen != last_seen:
                _LOGGER.info("Percorso, stato: %s in_cleaning=%s in_returning=%s fan=%s water=%s route=%s", *seen)
                last_seen = seen
            cleaning = status.get("in_cleaning") != 0 and status.get("state_code") not in DOCKED_STATES
            if wanted and mode_check < MODE_CHECKS_DONE and cleaning:
                mode_check = await self._enforce_modes(wanted, status, mode_check)
            if error := status_error(status):
                if await self._wait_error_cleared(error):
                    await self._execute(step)
                    began = time.monotonic()
                    started = False
                    docked_since = None
                continue
            free = goto_finished(status) if step["type"] == "goto" else is_free(status)
            if not started:
                if not free:
                    started = True
                elif elapsed > start_timeout:
                    if step["type"] == "goto":
                        return  # uno spostamento breve puo' finire tra due letture dello stato
                    raise RouteFailed("Il robot non e' partito")
                continue
            if not free:
                docked_since = None
            elif status.get("state_code") not in DOCKED_STATES:
                return
            else:
                docked_since = docked_since if docked_since is not None else time.monotonic()
                if time.monotonic() - docked_since >= DOCK_SETTLE_S:
                    return


class ManualDrive:
    """Guida manuale. Se dalla pagina non arriva piu' nulla, la modalita' si chiude da sola."""

    def __init__(self, robot: Robot, runner: RouteRunner) -> None:
        self._robot = robot
        self._runner = runner
        self._watchdog: asyncio.Task[None] | None = None
        self._last_move = 0.0
        self.active = False

    async def start(self) -> None:
        self._runner.ensure_idle()
        if not is_free(await self._robot.status()):
            raise RouteBusy("Il robot e' occupato o ha una pulizia in sospeso: fermala prima")
        await self._robot.rc_start()
        self.active = True
        self._runner.manual_active = True
        self._last_move = time.monotonic()
        self._watchdog = asyncio.create_task(self._watch())
        deadline = time.monotonic() + MANUAL_READY_S
        while time.monotonic() < deadline:
            if (await self._robot.status()).get("state_code") == MANUAL_STATE:
                return
            await asyncio.sleep(MANUAL_READY_POLL_S)
        _LOGGER.warning("Il robot non ha confermato la modalita' manuale")

    async def move(self, velocity: Any, rotation: Any) -> bool:
        if not self.active:
            raise RouteBusy("La guida manuale non e' attiva")
        speed = _number(velocity, MANUAL_MAX_VELOCITY, "Velocita'")
        turn = _number(rotation, MANUAL_MAX_ROTATION, "Rotazione")
        self._last_move = time.monotonic()
        return await self._robot.rc_move(speed, turn)

    async def stop(self) -> None:
        if not self.active:
            return
        self._release()
        if self._watchdog is not None:
            self._watchdog.cancel()
            self._watchdog = None
        await self._robot.rc_end()

    def _release(self) -> None:
        self.active = False
        self._runner.manual_active = False

    async def _watch(self) -> None:
        while self.active:
            await asyncio.sleep(MANUAL_WATCHDOG_S)
            if time.monotonic() - self._last_move >= MANUAL_IDLE_S:
                _LOGGER.warning("Guida manuale chiusa: nessun comando dalla pagina")
                self._release()
                self._watchdog = None
                try:
                    await self._robot.rc_end()
                except Exception:  # il robot si ferma comunque alla fine dell'ultimo movimento
                    _LOGGER.exception("Chiusura della guida manuale non riuscita")
                return


def _number(value: Any, limit: float, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not -limit <= value <= limit:
        raise ValidationError(f"{label} non valida")
    return float(value)


def strip_zones(zone: list[int], width: int, step: int, repeat: int) -> list[dict[str, Any]]:
    """Divide un rettangolo in strisce sovrapposte lungo il lato piu' lungo."""
    left, bottom, right, top = validate_zones([zone])[0]
    if not MIN_ZONE_SIDE_MM <= width <= STRIP_MAX_WIDTH or not STRIP_MIN_STEP <= step <= width:
        raise ValidationError("Larghezza o passo delle strisce non validi")
    horizontal = right - left >= top - bottom
    start, end = (bottom, top) if horizontal else (left, right)
    offsets = list(range(start, max(start + 1, end - width + 1), step))
    if offsets[-1] + width < end:
        offsets.append(end - width)
    if len(offsets) > MAX_STEPS // 2:
        raise ValidationError("Troppe strisce: disegna una zona piu' piccola o aumenta il passo")
    strips = []
    for offset in offsets:
        high = min(offset + width, end)
        area = [left, offset, right, high] if horizontal else [offset, bottom, high, top]
        strips.append({"type": "zones", "zones": [area], "repeat": validate_repeat(repeat)})
    return strips


def validate_name(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > MAX_NAME:
        raise ValidationError(f"{label} non valido")
    return value.strip()


def estimate_minutes(steps: list[dict[str, Any]], room_areas: dict[int, float], seconds_per_m2: float) -> int:
    """Stima grossolana: area per passate al ritmo storico, piu' il viaggio di ogni passo."""
    seconds = 0.0
    for step in steps:
        if step["type"] == "goto":
            seconds += GOTO_ESTIMATE_S
            continue
        if step["type"] == "rooms":
            area = sum(room_areas.get(room, 0.0) for room in step["segments"])
        else:
            area = sum((z[2] - z[0]) * (z[3] - z[1]) / 1_000_000 for z in step["zones"])
        seconds += area * step.get("repeat", 1) * seconds_per_m2 + STEP_OVERHEAD_S
    return max(1, round(seconds / 60))
