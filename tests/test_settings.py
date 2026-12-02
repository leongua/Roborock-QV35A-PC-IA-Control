"""Prova offline di impostazioni e modalita' per passo: robot simulato."""
import asyncio
import json
import pathlib
import sys
import tempfile
from types import SimpleNamespace as NS

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from aiohttp.test_utils import TestClient, TestServer
from roborock.data import WashTowelModes
from roborock.devices.traits.v1.child_lock import ChildLockTrait
from roborock.devices.traits.v1.dust_collection_mode import DustCollectionModeTrait
from roborock.devices.traits.v1.led_status import LedStatusTrait
from roborock.devices.traits.v1.mop_dryer import MopDryerTrait
from roborock.devices.traits.v1.smart_wash_params import SmartWashParamsTrait
from roborock.devices.traits.v1.volume import SoundVolumeTrait
from roborock.roborock_typing import RoborockCommand as C

import server.__main__ as m
import server.control as ctl
from server.archive import Archive
from server.robot import Robot

ctl.POLL_S = 0.01
ctl.GOTO_POLL_S = 0.01
ctl.START_TIMEOUT_S = 0.3
ctl.DOCK_SETTLE_S = 0.02

FREE = {"state": "idle", "state_code": 3, "battery": 90, "in_cleaning": 0, "in_returning": 0, "error": None,
        "fan": 105, "water": 203, "route": 303}
ZONE = {**FREE, "state": "zoned_cleaning", "state_code": 17, "in_cleaning": 2}


class Channel:
    def __init__(self, robot):
        self.robot = robot

    async def send_command(self, command, params=None):
        self.robot.trait_sent.append((command, params))
        return ["ok"]


def wire(trait, robot):
    trait._rpc_channel = Channel(robot)
    return trait


class FakeRobot(Robot):
    def __init__(self):
        self._lock = asyncio.Lock()
        self._rc_seq = 0
        self.sent = []
        self.trait_sent = []
        self.current = dict(FREE)
        self.script = []
        self.ignore_modes = set()
        self.apply_setting = True
        self._device = NS(is_connected=True, is_local_connected=True)
        outer = self

        async def send(command, params=None):
            outer.sent.append((command, params))
            if command == C.SET_CLEAN_MOTOR_MODE:
                for key, kind in (("fan_power", "fan"), ("water_box_mode", "water"), ("mop_mode", "route")):
                    if kind not in outer.ignore_modes:
                        outer.current[kind] = params[0][key]
            if command == C.APP_ZONED_CLEAN:
                outer.current.update(state="zoned_cleaning", state_code=17, in_cleaning=2)
            if command == C.SET_DUST_COLLECTION_MODE and outer.apply_setting:
                outer.stored["dust_mode"] = params["mode"]
            if command == C.SET_WASH_TOWEL_MODE and outer.apply_setting:
                outer.stored["wash_mode"] = params["wash_mode"]
            if command == C.SET_SMART_WASH_PARAMS and outer.apply_setting:
                outer.stored["smart_wash"] = {"enabled": bool(params["smart_wash"]), "interval": params["wash_interval"]}
            return ["ok"]

        self.stored = {"dust_mode": 0, "wash_mode": 1, "smart_wash": {"enabled": False, "interval": 1200}}
        self._device.v1_properties = NS(
            command=NS(send=send),
            child_lock=wire(ChildLockTrait(), self),
            led_status=wire(LedStatusTrait(), self),
            flow_led_status=None,
            sound_volume=wire(SoundVolumeTrait(), self),
            mop_dryer=wire(MopDryerTrait(), self),
            dust_collection_mode=wire(DustCollectionModeTrait(), self),
            wash_towel_mode=NS(wash_towel_mode_options=[WashTowelModes.LIGHT, WashTowelModes.BALANCED]),
            smart_wash_params=wire(SmartWashParamsTrait(), self),
            status=NS(
                fan_speed_options=[NS(code=103, value="turbo"), NS(code=105, value="off"), NS(code=108, value="max_plus")],
                water_mode_options=[NS(code=203, value="high"), NS(code=201, value="low")],
                mop_route_options=[NS(code=303, display_name="deep_plus"), NS(code=300, display_name="standard")],
            ),
        )

    async def status(self):
        if self.script:
            self.current = dict(self.script.pop(0))
        return dict(self.current)

    async def settings(self):
        p = self._device.v1_properties
        return {
            "values": {
                "child_lock": p.child_lock.is_on, "led": p.led_status.is_on, "flow_led": None,
                "volume": p.sound_volume.volume, "mop_dry": p.mop_dryer.is_on, **self.stored,
            },
            "options": {"dust_mode": [{"code": 0, "name": "smart"}, {"code": 4, "name": "max"}],
                        "wash_mode": [{"code": 0, "name": "light"}, {"code": 1, "name": "balanced"}]},
        }

    async def rooms(self):
        return [{"id": 1, "name": "Soggiorno"}]

    async def connect(self):
        pass

    async def close(self):
        pass


async def post(c, url, body=None):
    r = await c.post(url, data=json.dumps(body or {}), headers={"Content-Type": "application/json"})
    return r.status, await r.json()


async def wait_until(pred, timeout=2.0):
    for _ in range(int(timeout / 0.01)):
        if pred():
            return True
        await asyncio.sleep(0.01)
    return False


async def main():
    tmp = pathlib.Path(tempfile.mkdtemp())
    robot = FakeRobot()
    service = m.Service(robot, Archive(tmp / "a.db"), 3600)
    client = TestClient(TestServer(m.build_app(service, loopback_only=True), host="127.0.0.1", port=18767))
    await client.start_server()
    c = client

    # Interruttori: usano le classi vere della libreria
    for name, value, expected in (
        ("child_lock", True, (C.SET_CHILD_LOCK_STATUS, {"lock_status": 1})),
        ("child_lock", False, (C.SET_CHILD_LOCK_STATUS, {"lock_status": 0})),
        ("led", False, (C.SET_LED_STATUS, [0])),
        ("mop_dry", True, (C.APP_SET_DRYER_SETTING, {"status": 1})),
        ("volume", 40, (C.CHANGE_SOUND_VOLUME, [40])),
    ):
        robot.trait_sent.clear()
        status, data = await post(c, "/api/settings", {"name": name, "value": value})
        assert status == 200 and data["applied"] is True, (name, status, data)
        assert robot.trait_sent == [expected], robot.trait_sent
    print("interruttori ok")

    # Comandi senza supporto nella libreria: formato atteso
    for name, value, expected in (
        ("dust_mode", 4, (C.SET_DUST_COLLECTION_MODE, {"mode": 4})),
        ("wash_mode", 0, (C.SET_WASH_TOWEL_MODE, {"wash_mode": 0})),
        ("smart_wash", {"enabled": True, "interval": 900}, (C.SET_SMART_WASH_PARAMS, {"smart_wash": 1, "wash_interval": 900})),
    ):
        robot.sent.clear()
        status, data = await post(c, "/api/settings", {"name": name, "value": value})
        assert status == 200 and data["applied"] is True, (name, data)
        assert robot.sent == [expected], robot.sent
    print("svuotamento e lavaggio ok")

    # Se il robot non applica, non si dichiara riuscito
    robot.apply_setting = False
    _, data = await post(c, "/api/settings", {"name": "dust_mode", "value": 0})
    assert data["applied"] is False, data
    robot.apply_setting = True
    print("conferma mancata ok")

    # Valori non validi: nessun comando
    robot.sent.clear()
    robot.trait_sent.clear()
    for name, value in (
        ("child_lock", 1), ("led", "si"), ("volume", 101), ("volume", True), ("dust_mode", 3), ("wash_mode", True),
        ("smart_wash", {"enabled": 1, "interval": 900}), ("smart_wash", {"enabled": True, "interval": 5}),
        ("reset_map", 1), (["led"], True),
    ):
        status, _ = await post(c, "/api/settings", {"name": name, "value": value})
        assert status == 400, (name, value, status)
    assert robot.sent == [] and robot.trait_sent == []
    print("validazione impostazioni ok")

    # Asciugatura
    robot.trait_sent.clear()
    await post(c, "/api/action", {"action": "dry"})
    await post(c, "/api/action", {"action": "stop_dry"})
    assert robot.trait_sent == [(C.APP_SET_DRYER_STATUS, {"status": 1}), (C.APP_SET_DRYER_STATUS, {"status": 0})], robot.trait_sent
    print("asciugatura ok")

    # Percorso con modalita' per passo: impostate prima del passo e ripristinate alla fine
    status, data = await post(c, "/api/routes", {"name": "Sporco", "return_to_dock": False, "steps": [
        {"type": "zones", "zones": [[25000, 26000, 26000, 27000]], "modes": {"fan": 103, "route": 300}},
        {"type": "zones", "zones": [[28000, 26000, 29000, 27000]]},
    ]})
    assert status == 201, data
    route_id = data["id"]
    saved = service.archive.route(route_id)
    assert saved["steps"][0]["modes"] == {"fan": 103, "route": 300} and saved["steps"][1]["modes"] == {}
    robot.sent.clear()
    robot.current = dict(FREE)
    done = dict(FREE)

    async def finish_soon():
        await wait_until(lambda: [s for s in robot.sent if s[0] == C.APP_ZONED_CLEAN])
        await asyncio.sleep(0.05)
        robot.current.update(done, fan=robot.current["fan"], water=robot.current["water"], route=robot.current["route"])
        await wait_until(lambda: len([s for s in robot.sent if s[0] == C.APP_ZONED_CLEAN]) == 2)
        await asyncio.sleep(0.05)
        robot.current.update(done, fan=robot.current["fan"], water=robot.current["water"], route=robot.current["route"])

    helper = asyncio.create_task(finish_soon())
    status, data = await post(c, f"/api/routes/{route_id}/run")
    assert status == 200, data
    assert await wait_until(lambda: not service.runner.active)
    await helper
    assert service.runner.progress["state"] == "completato", service.runner.progress
    assert service.runner.progress["note"] is None
    commands = robot.sent
    assert commands[0] == (C.SET_CLEAN_MOTOR_MODE, [{"fan_power": 103, "water_box_mode": 203, "mop_mode": 300}]), commands
    assert commands[1][0] == C.APP_ZONED_CLEAN
    assert commands[-1] == (C.SET_CLEAN_MOTOR_MODE, [{"fan_power": 105, "water_box_mode": 203, "mop_mode": 303}]), commands[-1]
    assert robot.current["fan"] == 105 and robot.current["route"] == 303
    print("modalita' per passo ok")

    # Il robot cambia la modalita' all'avvio: si riapplica una volta e, se non basta, lo dice
    robot.sent.clear()
    robot.current = dict(FREE)
    robot.ignore_modes = {"fan"}
    robot.script = []
    helper = asyncio.create_task(finish_soon())
    await post(c, f"/api/routes/{route_id}/run")
    assert await wait_until(lambda: not service.runner.active)
    await helper
    fan_cmds = [s[1][0]["fan_power"] for s in robot.sent if s[0] == C.SET_CLEAN_MOTOR_MODE]
    assert fan_cmds == [103, 103, 105], fan_cmds
    assert "fan" in service.runner.progress["note"], service.runner.progress
    robot.ignore_modes = set()
    print("riapplicazione ok")

    # Annullamento: le modalita' tornano comunque come prima
    robot.sent.clear()
    robot.current = dict(FREE)
    await post(c, f"/api/routes/{route_id}/run")
    assert await wait_until(lambda: [s for s in robot.sent if s[0] == C.APP_ZONED_CLEAN])
    await post(c, "/api/routes/stop")
    names = [s[0] for s in robot.sent]
    assert names.index(C.SET_CLEAN_MOTOR_MODE) < names.index(C.APP_ZONED_CLEAN)
    assert robot.current["fan"] == 105 and robot.current["route"] == 303, robot.current
    assert names[-1] == C.APP_STOP, names
    print("ripristino dopo annullamento ok")

    # Uscita dall'Automatico: Profonda+ con i tre valori insieme, come sul robot reale
    from server.robot import merge_modes
    SMART = {"fan": 110, "water": 209, "route": 306}
    assert merge_modes(SMART, {"route": 303}) == {"fan": 105, "water": 203, "route": 303}
    assert merge_modes(SMART, {"route": 301}) == {"fan": 105, "water": 203, "route": 301}
    assert merge_modes(SMART, {"route": 303, "fan": 103}) == {"fan": 103, "water": 203, "route": 303}
    assert merge_modes({"fan": 103, "water": 203, "route": 300}, {"route": 306}) == SMART
    assert merge_modes({"fan": 103, "water": 203, "route": 300}, {"route": 303}) == {"fan": 105, "water": 203, "route": 303}
    assert merge_modes({"fan": None, "water": 203, "route": 300}, {"route": 303})["fan"] == 105
    assert merge_modes({"fan": None, "water": 203, "route": 300}, {"route": 301})["fan"] == 105
    assert merge_modes(SMART, {"fan": 106}) == {"fan": 106, "water": 204, "route": 302}
    robot.sent.clear()
    robot.current = {**FREE, **SMART}
    status, data = await post(c, "/api/mode", {"kind": "route", "code": 303})
    assert status == 200 and data["applied"] is True and data["status"]["route"] == 303, data
    assert robot.sent == [(C.SET_CLEAN_MOTOR_MODE, [{"fan_power": 105, "water_box_mode": 203, "mop_mode": 303}])], robot.sent
    robot.ignore_modes = {"route"}
    robot.current = {**FREE, **SMART}
    _, data = await post(c, "/api/mode", {"kind": "route", "code": 303})
    assert data["applied"] is False, data
    robot.ignore_modes = set()
    print("uscita dall'automatico ok")

    # Percorso a piu' punti: arrivato al punto il robot puo' restare in stati diversi
    status, data = await post(c, "/api/routes", {"name": "Punti", "return_to_dock": True, "steps": [
        {"type": "goto", "x": 25000, "y": 26000}, {"type": "goto", "x": 26000, "y": 26000}, {"type": "goto", "x": 27000, "y": 26000}]})
    assert status == 201
    points_id = data["id"]
    GOING = {**FREE, "state": "going_to_target", "state_code": 16}
    for arrived in (2, 3):
        robot.sent.clear()
        robot.script = []
        robot.current = dict(FREE, state_code=8)
        await post(c, f"/api/routes/{points_id}/run")
        for count in (1, 2, 3):
            assert await wait_until(lambda: len([s for s in robot.sent if s[0] == C.APP_GOTO_TARGET]) == count), (arrived, count, robot.sent)
            robot.current = dict(GOING)
            await asyncio.sleep(0.04)
            robot.current = {**FREE, "state": "x", "state_code": arrived}
        assert await wait_until(lambda: not service.runner.active), arrived
        assert service.runner.progress["state"] == "completato", (arrived, service.runner.progress)
        assert [s[0] for s in robot.sent] == [C.APP_GOTO_TARGET] * 3 + [C.APP_CHARGE], robot.sent
    print("percorso a piu' punti ok")

    # Gia' in aggancio alla base: nessun comando di rientro
    robot.sent.clear()
    robot.script = []
    robot.current = dict(FREE, state_code=8)
    await post(c, f"/api/routes/{points_id}/run")
    for count in (1, 2, 3):
        assert await wait_until(lambda: len([s for s in robot.sent if s[0] == C.APP_GOTO_TARGET]) == count)
        robot.current = dict(GOING)
        await asyncio.sleep(0.04)
        robot.current = {**FREE, "state": "docking", "state_code": 15}
    assert await wait_until(lambda: not service.runner.active)
    assert C.APP_CHARGE not in [s[0] for s in robot.sent], robot.sent
    print("nessun rientro in aggancio ok")

    # Pausa durante uno spostamento: non si passa al punto dopo
    robot.sent.clear()
    robot.current = dict(FREE)
    await post(c, f"/api/routes/{points_id}/run")
    assert await wait_until(lambda: robot.sent)
    robot.current = dict(GOING)
    await asyncio.sleep(0.04)
    robot.current = {**FREE, "state": "paused", "state_code": 10}
    await asyncio.sleep(0.08)
    assert len([s for s in robot.sent if s[0] == C.APP_GOTO_TARGET]) == 1 and service.runner.active
    await post(c, "/api/routes/stop")
    print("pausa nel percorso ok")

    # Zone e stanze consecutive si uniscono; un punto in mezzo le separa
    merged = ctl.merge_steps([
        {"type": "zones", "zones": [[1, 1, 2, 2]], "repeat": 1, "modes": {}},
        {"type": "zones", "zones": [[3, 3, 4, 4]], "repeat": 1, "modes": {}},
        {"type": "zones", "zones": [[5, 5, 6, 6]], "repeat": 2, "modes": {}},
        {"type": "goto", "x": 1, "y": 1},
        {"type": "rooms", "segments": [1], "repeat": 1},
        {"type": "rooms", "segments": [5, 1], "repeat": 1},
    ])
    assert [s["type"] for s in merged] == ["zones", "zones", "goto", "rooms"], merged
    assert merged[0]["zones"] == [[1, 1, 2, 2], [3, 3, 4, 4]] and merged[3]["segments"] == [1, 5] and merged[3]["ordered"] is True
    many = [{"type": "zones", "zones": [[i, i, i + 1, i + 1]], "repeat": 1} for i in range(7)]
    assert [len(s["zones"]) for s in ctl.merge_steps(many)] == [5, 2]
    with_modes = ctl.merge_steps([{"type": "zones", "zones": [[1, 1, 2, 2]], "repeat": 1, "modes": {"fan": 103}}, {"type": "zones", "zones": [[3, 3, 4, 4]], "repeat": 1}])
    assert len(with_modes) == 2
    print("unione passi ok")

    # Modalita' non valide
    for modes in ({"fan": 999}, {"boom": 1}, {"fan": True}, "fan"):
        status, _ = await post(c, "/api/routes", {"name": "x", "steps": [{"type": "zones", "zones": [[25000, 26000, 26000, 27000]], "modes": modes}]})
        assert status == 400, modes
    print("validazione modalita' ok")

    await client.close()
    service.archive.close()
    print("TUTTO OK")


asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)
