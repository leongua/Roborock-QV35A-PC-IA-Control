"""Comunicazione con il robot."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import math
from dataclasses import dataclass
from typing import Any

from roborock.data import UserData
from roborock.devices.device_manager import DeviceManager, UserParams, create_device_manager
from roborock.exceptions import RoborockException
from roborock.roborock_typing import RoborockCommand

_LOGGER = logging.getLogger(__name__)

CALL_TIMEOUT_S = 45
RC_CALL_TIMEOUT_S = 3
# Ogni movimento dura poco: se la pagina o la rete cadono, il robot si ferma da solo.
RC_MOVE_MS = 800

RESTRICTION_ZONE = 0
RESTRICTION_WALL = 1
RESTRICTION_NO_MOP = 2

# Valori di in_cleaning: la pulizia e' iniziata e non e' ancora finita.
IN_CLEANING_ZONE = 2
IN_CLEANING_SEGMENT = 3
IN_CLEANING_BUILD_MAP = 4

CONSUMABLES = {
    "main_brush": "main_brush_time_left",
    "side_brush": "side_brush_time_left",
    "filter": "filter_time_left",
    "sensor": "sensor_time_left",
}


MODE_SMART = {"fan": 110, "water": 209, "route": 306}
MODE_CUSTOM = {"fan": 106, "water": 204, "route": 302}
MODE_DEFAULTS = {"fan": 102, "water": 202, "route": 300}  # bilanciato, media, standard
ROUTES_DEEP = {301, 303}
FAN_OFF = 105
FAN_MAX = 104
FAN_MAX_PLUS = 108
WATER_OFF = 200
DEEP_PLUS_DEFAULTS = {"fan": 105, "water": 203}  # aspirazione spenta, acqua alta

# Interruttori che il QV 35A ha confermato in lettura: comando di lettura e di scrittura.
STATUS_SWITCHES = {
    "collision_avoid": ("get_collision_avoid_status", "set_collision_avoid_status"),
    "carpet_deep": ("app_get_carpet_deep_clean_status", "app_set_carpet_deep_clean_status"),
    "ground_follow": ("get_clean_follow_ground_material_status", "set_clean_follow_ground_material_status"),
    "pet_deep": ("get_pet_supplies_deep_clean_status", "set_pet_supplies_deep_clean_status"),
    "leak_guard": ("get_handle_leak_water_status", "set_handle_leak_water_status"),
}

DUST_OPTIONS = [
    {"code": 0, "name": "smart"},
    {"code": 1, "name": "light"},
    {"code": 2, "name": "balanced"},
    {"code": 4, "name": "max"},
]


class RobotUnavailable(Exception):
    """Il robot non e' raggiungibile in questo momento."""


@dataclass
class Cleaning:
    id: int
    begin_ts: int | None
    end_ts: int | None
    duration_s: int | None
    area_m2: float | None
    complete: int | None
    finish_reason: str | None
    points: int = 0
    path: list[list[list[int]]] | None = None
    mop_path: list[list[list[int]]] | None = None
    map_png: bytes | None = None
    map_raw: bytes | None = None


def path_segments(path: Any) -> list[list[list[int]]]:
    segments = (path.path if path is not None else None) or []
    return [[[int(p.x), int(p.y)] for p in segment] for segment in segments]


def _options(items: list[Any], label: str = "value") -> list[dict[str, Any]]:
    """Le modalita' 'custom' dipendono dalla singola stanza: non si scelgono qui."""
    return [
        {"code": item.code, "name": getattr(item, label)}
        for item in items
        if "custom" not in str(getattr(item, label))
    ]


def _first_value(response: Any, key: str) -> Any:
    item = response[0] if isinstance(response, list) and response else response
    return item.get(key) if isinstance(item, dict) else None


def merge_modes(current: dict[str, Any], changes: dict[str, int]) -> dict[str, int]:
    """Calcola i tre valori da inviare.

    Automatico e Personalizzato valgono solo sui tre valori insieme: se se ne sceglie
    uno si impostano tutti, e uscendone i valori rimasti prendono quelli predefiniti.
    """
    for family in (MODE_SMART, MODE_CUSTOM):
        if any(changes.get(kind) == code for kind, code in family.items()):
            return dict(family)
    locked = {kind: {MODE_SMART[kind], MODE_CUSTOM[kind]} for kind in MODE_DEFAULTS}
    target: dict[str, int] = {}
    defaulted: set[str] = set()
    for kind, default in MODE_DEFAULTS.items():
        value = changes.get(kind, current.get(kind))
        if value is None or value in locked[kind]:
            target[kind] = default
            defaulted.add(kind)
        else:
            target[kind] = value
    if target["route"] in ROUTES_DEEP:
        target.update({kind: DEEP_PLUS_DEFAULTS[kind] for kind in defaulted & set(DEEP_PLUS_DEFAULTS)})
    return fit_modes(target, changes)


def modes_conflict(modes: dict[str, int]) -> str | None:
    """Regole misurate sul QV 35A provando tutte le combinazioni sul robot."""
    fan, water, route = modes.get("fan"), modes.get("water"), modes.get("route")
    if route in ROUTES_DEEP and fan is not None and fan != FAN_OFF:
        return "Il passaggio Profondo e Profondo+ richiedono l'aspirazione spenta"
    if route in ROUTES_DEEP and water == WATER_OFF:
        return "Il passaggio Profondo e Profondo+ richiedono l'acqua"
    if fan == FAN_OFF and water == WATER_OFF:
        return "Aspirazione e acqua non possono essere entrambe spente"
    if fan == FAN_MAX_PLUS and water is not None and water != WATER_OFF:
        return "Massimo+ funziona solo con l'acqua spenta"
    return None


def fit_modes(target: dict[str, int], changes: dict[str, int]) -> dict[str, int]:
    """Adatta i valori non scelti, cosi' la combinazione e' sempre accettata dal robot."""
    fitted = dict(target)
    if fitted["route"] in ROUTES_DEEP:
        if "route" in changes:
            if "fan" not in changes:
                fitted["fan"] = FAN_OFF
            if "water" not in changes and fitted["water"] == WATER_OFF:
                fitted["water"] = DEEP_PLUS_DEFAULTS["water"]
        elif fitted["fan"] != FAN_OFF or fitted["water"] == WATER_OFF:
            fitted["route"] = MODE_DEFAULTS["route"]
    if fitted["fan"] == FAN_MAX_PLUS and fitted["water"] != WATER_OFF:
        if "fan" in changes:
            fitted["water"] = WATER_OFF
        else:
            fitted["fan"] = FAN_MAX
    if fitted["fan"] == FAN_OFF and fitted["water"] == WATER_OFF:
        if "water" in changes:
            fitted["fan"] = MODE_DEFAULTS["fan"]
        else:
            fitted["water"] = DEEP_PLUS_DEFAULTS["water"]
    return fitted


def _quads(areas: Any) -> list[list[int]]:
    return [
        [int(a.x0), int(a.y0), int(a.x1), int(a.y1), int(a.x2), int(a.y2), int(a.x3), int(a.y3)]
        for a in areas or []
    ]


def restrictions_of(map_data: Any) -> dict[str, list[list[int]]]:
    return {
        "walls": [[int(w.x0), int(w.y0), int(w.x1), int(w.y1)] for w in map_data.walls or []],
        "no_go": _quads(map_data.no_go_areas),
        "no_mop": _quads(map_data.no_mopping_areas),
        "no_carpet": _quads(map_data.no_carpet_areas),
    }


class Robot:
    def __init__(self, email: str, user_data: UserData) -> None:
        self._params = UserParams(username=email, user_data=user_data)
        self._manager: DeviceManager | None = None
        self._device: Any = None
        self._rc_seq = 0
        # Le risposte delle mappe viaggiano su un canale unico: una richiesta per volta.
        self._lock = asyncio.Lock()

    async def connect(self) -> None:
        if self._device is not None:
            return
        manager = await create_device_manager(self._params)
        devices = [d for d in await manager.get_devices() if d.v1_properties is not None]
        if not devices:
            await manager.close()
            raise RobotUnavailable("Nessun robot con protocollo V1 su questo account")
        self._manager, self._device = manager, devices[0]
        _LOGGER.info("Robot trovato: %s", self._device.product.model)

    async def close(self) -> None:
        if self._manager is not None:
            await self._manager.close()
        self._manager = self._device = None

    @property
    def connected(self) -> bool:
        return self._device is not None and self._device.is_connected

    @property
    def local(self) -> bool:
        return self._device is not None and self._device.is_local_connected

    @property
    def _props(self) -> Any:
        if not self.connected:
            raise RobotUnavailable("Robot non connesso")
        return self._device.v1_properties

    # --- Lettura ---------------------------------------------------------

    async def status(self) -> dict[str, Any]:
        props = self._props
        async with self._lock, asyncio.timeout(CALL_TIMEOUT_S):
            await props.status.refresh()
        s = props.status
        error = s.error_code.name if s.error_code else None
        dock_error = s.dock_error_status.name if s.dock_error_status else None
        return {
            "state": s.state_name,
            "state_code": int(s.state) if s.state is not None else None,
            "battery": s.battery,
            "in_cleaning": int(s.in_cleaning or 0),
            "in_returning": int(s.in_returning or 0),
            "error": error or dock_error,
            "fan": s.fan_power,
            "water": s.water_box_mode,
            "route": s.mop_mode,
            "water_shortage": s.water_shortage_status,
            "current_map": s.current_map,
        }

    async def record_ids(self) -> list[int]:
        props = self._props
        async with self._lock, asyncio.timeout(CALL_TIMEOUT_S):
            await props.clean_summary.refresh()
        return list(props.clean_summary.records or [])

    async def fetch_cleaning(self, record_id: int) -> Cleaning:
        props = self._props
        async with self._lock:
            async with asyncio.timeout(CALL_TIMEOUT_S):
                record = await props.clean_summary.get_clean_record(record_id)
            cleaning = Cleaning(
                id=record_id,
                begin_ts=record.begin,
                end_ts=record.end,
                duration_s=record.duration,
                area_m2=record.square_meter_area,
                complete=record.complete,
                finish_reason=getattr(record.finish_reason, "name", None),
            )
            try:
                async with asyncio.timeout(CALL_TIMEOUT_S):
                    await self._attach_map(props, cleaning)
            except (RoborockException, TimeoutError, TypeError, ValueError) as err:
                # I dati restano validi: il tracciato si riprova alla prossima sincronizzazione.
                _LOGGER.warning("Tracciato %s non ottenuto: %s", record_id, err)
        return cleaning

    async def _attach_map(self, props: Any, cleaning: Cleaning) -> None:
        # Comando non implementato dalla libreria; il formato dei parametri
        # e' stato verificato sul QV 35A (roborock.vacuum.a168).
        response = await props.map_content.rpc_channel.send_command(
            RoborockCommand.GET_CLEAN_RECORD_MAP, params={"start_time": cleaning.id}
        )
        if not isinstance(response, bytes):
            raise ValueError(f"Risposta inattesa: {type(response).__name__}")
        parsed = await props.map_content.converter.async_parse_map_content(response)
        if parsed.map_data is None:
            raise ValueError("Mappa senza dati")
        cleaning.path = path_segments(parsed.map_data.path)
        cleaning.mop_path = path_segments(parsed.map_data.mop_path)
        cleaning.points = sum(len(segment) for segment in cleaning.path)
        cleaning.map_png = parsed.image_content
        cleaning.map_raw = response

    async def diagnostic_sample(self, with_position: bool) -> dict[str, Any]:
        """Segnale Wi-Fi e, se richiesta, posizione. Il segnale non passa dalla cache della libreria."""
        props = self._props
        async with self._lock, asyncio.timeout(CALL_TIMEOUT_S):
            network = await props.command.send(RoborockCommand.GET_NETWORK_INFO)
        rssi = network.get("rssi") if isinstance(network, dict) else None
        x = y = None
        if with_position:
            async with self._lock, asyncio.timeout(CALL_TIMEOUT_S):
                await props.map_content.refresh()
            position = props.map_content.map_data.vacuum_position if props.map_content.map_data else None
            if position is not None:
                x, y = int(position.x), int(position.y)
        return {"rssi": rssi, "x": x, "y": y}

    async def live_map(self) -> dict[str, Any] | None:
        """Mappa attuale con i punti che legano i pixel alle coordinate del robot."""
        props = self._props
        async with self._lock, asyncio.timeout(CALL_TIMEOUT_S):
            await props.map_content.refresh()
        content = props.map_content
        if not content.image_content or content.map_data is None:
            return None
        return {
            "png": content.image_content,
            "calibration": content.map_data.calibration(),
            "restrictions": restrictions_of(content.map_data),
        }

    async def rooms(self) -> list[dict[str, Any]]:
        props = self._props
        async with self._lock, asyncio.timeout(CALL_TIMEOUT_S):
            await props.rooms.refresh()
            if props.map_content.map_data is None:
                await props.map_content.refresh()
        named = {room.segment_id: room.raw_name for room in props.rooms.rooms or []}
        map_data = props.map_content.map_data
        ids = set(named) | set((map_data.rooms or {}) if map_data else {})
        return [{"id": i, "name": named.get(i) or f"Stanza {i}"} for i in sorted(ids)]

    def modes(self) -> dict[str, list[dict[str, Any]]]:
        status = self._props.status
        return {
            "fan": _options(status.fan_speed_options),
            "water": _options(status.water_mode_options),
            "route": _options(status.mop_route_options, "display_name"),
        }

    async def consumables(self) -> dict[str, float | None]:
        props = self._props
        async with self._lock, asyncio.timeout(CALL_TIMEOUT_S):
            await props.consumables.refresh()
        result = {}
        for name, attribute in CONSUMABLES.items():
            seconds = getattr(props.consumables, attribute)
            result[name] = round(seconds / 3600, 1) if seconds is not None else None
        return result

    def features(self) -> list[str]:
        """Funzioni dichiarate dal robot, utili per capire cosa si puo' aggiungere."""
        traits = self._props.device_features
        return sorted(
            item.name
            for item in dataclasses.fields(traits)
            if item.name.startswith("is_") and getattr(traits, item.name) is True
        )

    async def _read_trait(self, trait: Any, build: Any) -> Any:
        """Una impostazione illeggibile non deve nascondere le altre."""
        if trait is None:
            return None
        try:
            async with self._lock, asyncio.timeout(CALL_TIMEOUT_S):
                await trait.refresh()
            return build(trait)
        except (RoborockException, TimeoutError, TypeError, ValueError) as err:
            _LOGGER.warning("Impostazione non letta (%s): %s", type(trait).__name__, err)
            return None

    async def _read_raw(self, command: str) -> Any:
        """Lettura di un comando che il modello potrebbe non avere: se manca restituisce None."""
        props = self._props
        try:
            async with self._lock, asyncio.timeout(CALL_TIMEOUT_S):
                return await props.command.send(command)
        except (RoborockException, TimeoutError) as err:
            _LOGGER.debug("Lettura %s non disponibile: %s", command, err)
            return None

    async def estimate(self) -> dict[str, Any] | None:
        """Avanzamento della pulizia secondo il robot."""
        response = await self._read_raw("app_get_clean_estimate_info")
        data = response.get("clean_estimate") if isinstance(response, dict) else None
        if not isinstance(data, dict):
            return None
        return {
            "percent": data.get("percent"),
            "remaining_min": round((data.get("remaining_time") or 0) / 60),
            "remaining_m2": round((data.get("remaining_area") or 0) / 1_000_000, 1),
        }

    async def map_backup_time(self) -> int | None:
        """Data della copia della mappa attuale conservata nel robot."""
        response = await self._read_raw("get_multi_maps_list")
        first = response[0] if isinstance(response, list) and response else None
        maps = first.get("map_info") if isinstance(first, dict) else None
        backups = [b for item in maps or [] for b in item.get("bak_maps") or []]
        return max((b.get("add_time") or 0 for b in backups), default=None)

    async def skip_area(self) -> None:
        await self._send("app_skip_current_cleaning_area")

    async def wash_then_charge(self) -> None:
        await self._send("start_wash_then_charge")

    async def backup_map(self) -> None:
        """Salva nel robot una copia della mappa attuale, sostituendo la copia precedente."""
        status = await self.status()
        await self._send("manual_bak_map", {"map_flag": status.get("current_map") or 0})

    async def settings(self) -> dict[str, Any]:
        props = self._props

        def known_mode(trait: Any) -> int | None:
            code = int(trait.mode) if trait.mode is not None else None
            return code if code is not None and code >= 0 else None

        def wash_mode(trait: Any) -> int | None:
            return trait.wash_mode.code if trait.wash_mode is not None else None

        values = {
            "child_lock": await self._read_trait(props.child_lock, lambda t: t.is_on),
            "led": await self._read_trait(props.led_status, lambda t: t.is_on),
            "flow_led": await self._read_trait(props.flow_led_status, lambda t: t.is_on),
            "volume": await self._read_trait(props.sound_volume, lambda t: t.volume),
            "mop_dry": await self._read_trait(props.mop_dryer, lambda t: t.is_on),
            "dust_mode": await self._read_trait(props.dust_collection_mode, known_mode),
            "wash_mode": await self._read_trait(props.wash_towel_mode, wash_mode),
        }
        smart = await self._read_trait(
            props.smart_wash_params, lambda t: {"enabled": bool(t.smart_wash), "interval": t.wash_interval}
        )
        values["smart_wash"] = smart
        for name, (getter, _) in STATUS_SWITCHES.items():
            response = await self._read_raw(getter)
            values[name] = bool(response.get("status")) if isinstance(response, dict) else None
        carpet = await self._read_raw("get_carpet_mode")
        values["carpet_boost"] = bool(carpet[0].get("enable")) if isinstance(carpet, list) and carpet else None
        values["carpet_clean_mode"] = _first_value(await self._read_raw("get_carpet_clean_mode"), "carpet_clean_mode")
        values["wash_temperature"] = _first_value(await self._read_raw("get_wash_water_temperature"), "wash_water_temperature")
        values["clean_sequence"] = await self._read_raw("get_clean_sequence")
        values["map_backup_ts"] = await self.map_backup_time()
        async with self._lock, asyncio.timeout(CALL_TIMEOUT_S):
            await props.status.refresh()
        values["corner"] = bool(props.status.corner_clean_mode) if props.status.corner_clean_mode is not None else None
        wash_options = props.wash_towel_mode.wash_towel_mode_options if props.wash_towel_mode else []
        return {
            "values": values,
            "options": {
                "dust_mode": DUST_OPTIONS,
                "wash_mode": [{"code": mode.code, "name": mode.value} for mode in wash_options],
            },
        }

    async def set_setting(self, name: str, value: Any) -> None:
        props = self._props
        switches = {
            "child_lock": props.child_lock,
            "led": props.led_status,
            "flow_led": props.flow_led_status,
            "mop_dry": props.mop_dryer,
        }
        if name in switches:
            if switches[name] is None:
                raise RobotUnavailable("Impostazione non disponibile su questo robot")
            async with self._lock, asyncio.timeout(CALL_TIMEOUT_S):
                await (switches[name].enable() if value else switches[name].disable())
            _LOGGER.info("Impostazione cambiata: %s = %s", name, value)
        elif name == "volume":
            async with self._lock, asyncio.timeout(CALL_TIMEOUT_S):
                await props.sound_volume.set_volume(value)
            _LOGGER.info("Impostazione cambiata: volume = %s", value)
        elif name in STATUS_SWITCHES:
            await self._send(STATUS_SWITCHES[name][1], {"status": int(value)})
        elif name == "corner":
            await self._send("set_corner_clean_mode", {"status": int(value)})
        elif name == "clean_sequence":
            await self._send("set_clean_sequence", value)
        elif name == "carpet_boost":
            current = await self._read_raw("get_carpet_mode")
            if not isinstance(current, list) or not current:
                raise RobotUnavailable("Impostazione non disponibile su questo robot")
            await self._send(RoborockCommand.SET_CARPET_MODE, [{**current[0], "enable": int(value)}])
        elif name == "dust_mode":
            await self._send(RoborockCommand.SET_DUST_COLLECTION_MODE, {"mode": value})
        elif name == "wash_mode":
            await self._send(RoborockCommand.SET_WASH_TOWEL_MODE, {"wash_mode": value})
        elif name == "smart_wash":
            await self._send(
                RoborockCommand.SET_SMART_WASH_PARAMS,
                {"smart_wash": int(value["enabled"]), "wash_interval": value["interval"]},
            )
        else:
            raise ValueError(f"Impostazione sconosciuta: {name}")

    async def _dryer(self, start: bool) -> None:
        trait = self._props.mop_dryer
        if trait is None:
            raise RobotUnavailable("Asciugatura non disponibile su questo robot")
        async with self._lock, asyncio.timeout(CALL_TIMEOUT_S):
            await (trait.start_dry() if start else trait.stop_dry())
        _LOGGER.info("Asciugatura mop: %s", "avvio" if start else "stop")

    async def start_dry(self) -> None:
        await self._dryer(True)

    async def stop_dry(self) -> None:
        await self._dryer(False)

    async def routines(self) -> list[dict[str, Any]]:
        props = self._props
        async with self._lock, asyncio.timeout(CALL_TIMEOUT_S):
            routines = await props.routines.get_routines()
        return [{"id": routine.id, "name": routine.name} for routine in routines]

    # --- Comandi ---------------------------------------------------------

    async def _send(self, command: RoborockCommand | str, params: Any = None) -> Any:
        props = self._props
        async with self._lock, asyncio.timeout(CALL_TIMEOUT_S):
            response = await props.command.send(command, params=params)
        _LOGGER.info("Comando inviato: %s %s", getattr(command, "value", command), params if params is not None else "")
        return response

    async def start(self) -> None:
        """Avvia, oppure riprende la pulizia interrotta, come fa l'app."""
        status = await self.status()
        command = RoborockCommand.APP_START
        if status["in_returning"] == 1:
            command = RoborockCommand.APP_CHARGE
        elif status["in_cleaning"] == IN_CLEANING_ZONE:
            command = RoborockCommand.RESUME_ZONED_CLEAN
        elif status["in_cleaning"] == IN_CLEANING_SEGMENT:
            command = RoborockCommand.RESUME_SEGMENT_CLEAN
        elif status["in_cleaning"] == IN_CLEANING_BUILD_MAP:
            command = RoborockCommand.APP_RESUME_BUILD_MAP
        await self._send(command)

    async def pause(self) -> None:
        await self._send(RoborockCommand.APP_PAUSE)

    async def stop(self) -> None:
        await self._send(RoborockCommand.APP_STOP)

    async def dock(self) -> None:
        await self._send(RoborockCommand.APP_CHARGE)

    async def resolve_error(self) -> None:
        """Come "Risolto" nell'app: un errore della base resta attivo anche a problema sistemato."""
        props = self._props
        async with self._lock, asyncio.timeout(CALL_TIMEOUT_S):
            await props.status.resolve_error()
        _LOGGER.info("Errore sbloccato")

    async def locate(self) -> None:
        await self._send(RoborockCommand.FIND_ME)

    async def start_wash(self) -> None:
        await self._send(RoborockCommand.APP_START_WASH)

    async def stop_wash(self) -> None:
        await self._send(RoborockCommand.APP_STOP_WASH)

    async def start_dust(self) -> None:
        await self._send(RoborockCommand.APP_START_COLLECT_DUST)

    async def stop_dust(self) -> None:
        await self._send(RoborockCommand.APP_STOP_COLLECT_DUST)

    async def clean_rooms(self, segments: list[int], repeat: int, ordered: bool = False) -> None:
        # Senza clean_mop e clean_order_mode alcuni modelli ignorano repeat: e' il formato dell'app.
        params = {
            "segments": segments,
            "repeat": repeat,
            "clean_mop": 0,
            "clean_order_mode": 1 if ordered else 0,
        }
        await self._send(RoborockCommand.APP_SEGMENT_CLEAN, [params])

    async def clean_zones(self, zones: list[list[int]], repeat: int) -> None:
        await self._send(RoborockCommand.APP_ZONED_CLEAN, [[*zone, repeat] for zone in zones])

    async def goto(self, x: int, y: int) -> None:
        await self._send(RoborockCommand.APP_GOTO_TARGET, [x, y])

    async def set_modes(self, changes: dict[str, int]) -> None:
        """Invia sempre i tre valori insieme: il comando singolo non esce dall'Automatico."""
        status = await self.status()
        target = merge_modes({kind: status.get(kind) for kind in MODE_DEFAULTS}, changes)
        params = {"fan_power": target["fan"], "water_box_mode": target["water"], "mop_mode": target["route"]}
        try:
            await self._send(RoborockCommand.SET_CLEAN_MOTOR_MODE, [params])
        except RoborockException as err:
            if "-10005" in str(err):
                raise RobotUnavailable("Il robot non accetta questa combinazione di modalita'") from err
            raise

    async def save_restrictions(
        self, walls: list[list[int]], no_go: list[list[int]], no_mop: list[list[int]]
    ) -> None:
        """Il robot riceve sempre l'elenco completo: va incluso anche cio' che resta invariato."""
        payload = [
            *([RESTRICTION_WALL, *wall] for wall in walls),
            *([RESTRICTION_ZONE, *zone] for zone in no_go),
            *([RESTRICTION_NO_MOP, *zone] for zone in no_mop),
        ]
        response = await self._send(RoborockCommand.SAVE_MAP, payload)
        if response not in (["ok"], "ok"):
            raise RobotUnavailable(f"Salvataggio rifiutato dal robot: {response!r}"[:200])

    async def rc_start(self) -> None:
        self._rc_seq = 0
        await self._send(RoborockCommand.APP_RC_START)

    async def rc_end(self) -> None:
        self._rc_seq = 0
        await self._send(RoborockCommand.APP_RC_END)

    async def rc_move(self, velocity: float, rotation: float) -> bool:
        """Un movimento in ritardo sarebbe pericoloso: se il canale e' occupato si scarta."""
        props = self._props
        if self._lock.locked():
            return False
        self._rc_seq += 1
        params = {
            "omega": round(math.radians(rotation), 1),
            "velocity": velocity,
            "duration": RC_MOVE_MS,
            "seqnum": self._rc_seq,
        }
        async with self._lock, asyncio.timeout(RC_CALL_TIMEOUT_S):
            await props.command.send(RoborockCommand.APP_RC_MOVE, params=[params])
        return True

    async def run_routine(self, routine_id: int) -> None:
        props = self._props
        async with self._lock, asyncio.timeout(CALL_TIMEOUT_S):
            await props.routines.execute_routine(routine_id)
        _LOGGER.info("Routine avviata: %s", routine_id)
