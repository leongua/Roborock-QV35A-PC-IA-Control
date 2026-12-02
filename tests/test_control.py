"""Prova offline dei comandi: nessuna rete, il robot e' simulato."""
import asyncio
import json
import pathlib
import sys
import tempfile
from types import SimpleNamespace as NS

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from aiohttp.test_utils import TestClient, TestServer
from roborock.roborock_typing import RoborockCommand as C

import server.__main__ as m
import server.control as ctl
from server.archive import Archive
from server.robot import Robot

ctl.POLL_S = 0.01
ctl.ERROR_POLL_S = 0.01
ctl.GOTO_POLL_S = 0.01
ctl.START_TIMEOUT_S = 0.15
ctl.GOTO_START_TIMEOUT_S = 0.1
ctl.DOCK_SETTLE_S = 0.05

ROOMS = [{"id": 1, "name": "Soggiorno"}, {"id": 5, "name": "Cucina"}]
FREE = {"state": "idle", "state_code": 3, "battery": 90, "in_cleaning": 0, "in_returning": 0, "error": None,
        "fan": 102, "water": 201, "route": 300}
BUSY = {**FREE, "state": "segment_cleaning", "state_code": 18, "in_cleaning": 3}


class FakeRobot(Robot):
    """Usa la vera logica di Robot; simula solo il canale verso il dispositivo."""

    def __init__(self):
        self._lock = asyncio.Lock()
        self.sent = []
        self.routine_runs = []
        self.script = []
        self.current = dict(FREE)
        self.on_command = None
        self._device = NS(is_connected=True, is_local_connected=True)
        outer = self

        async def send(command, params=None):
            outer.sent.append((command, params))
            if outer.on_command:
                outer.on_command(command)

        async def run_routine(i):
            outer.routine_runs.append(i)

        self._device.v1_properties = NS(
            command=NS(send=send),
            routines=NS(execute_routine=run_routine),
            status=NS(
                fan_speed_options=[NS(code=102, value="balanced"), NS(code=106, value="custom")],
                water_mode_options=[NS(code=201, value="low")],
                mop_route_options=[NS(code=300, display_name="standard")],
            ),
        )

    async def status(self):
        if self.script:
            self.current = dict(self.script.pop(0))
        return dict(self.current)

    async def rooms(self):
        return ROOMS

    async def routines(self):
        return [{"id": 77, "name": "Casa"}]

    async def consumables(self):
        return {"filter": 10.0}

    async def connect(self):
        pass

    async def close(self):
        pass


async def post(c, url, body=None, **kw):
    r = await c.post(url, data=json.dumps(body or {}), headers={"Content-Type": "application/json", **kw})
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
    app = m.build_app(service, loopback_only=True)
    server = TestServer(app, host="127.0.0.1", port=18765)
    client = TestClient(server)
    await client.start_server()
    c = client

    # Formato esatto dei comandi inviati
    cases = [
        ("/api/action", {"action": "pause"}, (C.APP_PAUSE, None)),
        ("/api/action", {"action": "stop"}, (C.APP_STOP, None)),
        ("/api/action", {"action": "dock"}, (C.APP_CHARGE, None)),
        ("/api/action", {"action": "locate"}, (C.FIND_ME, None)),
        ("/api/action", {"action": "wash"}, (C.APP_START_WASH, None)),
        ("/api/action", {"action": "empty_dust"}, (C.APP_START_COLLECT_DUST, None)),
        ("/api/action", {"action": "start"}, (C.APP_START, None)),
        ("/api/clean/rooms", {"segments": [1, 5]}, (C.APP_SEGMENT_CLEAN, [{"segments": [1, 5], "repeat": 1, "clean_mop": 0, "clean_order_mode": 0}])),
        ("/api/clean/rooms", {"segments": [1], "repeat": 2}, (C.APP_SEGMENT_CLEAN, [{"segments": [1], "repeat": 2, "clean_mop": 0, "clean_order_mode": 0}])),
        ("/api/clean/zones", {"zones": [[26000, 27000, 25000, 26000]], "repeat": 2}, (C.APP_ZONED_CLEAN, [[25000, 26000, 26000, 27000, 2]])),
        ("/api/goto", {"x": 25000, "y": 26000}, (C.APP_GOTO_TARGET, [25000, 26000])),
        ("/api/mode", {"kind": "fan", "code": 102}, (C.SET_CLEAN_MOTOR_MODE, [{"fan_power": 102, "water_box_mode": 201, "mop_mode": 300}])),
        ("/api/mode", {"kind": "water", "code": 201}, (C.SET_CLEAN_MOTOR_MODE, [{"fan_power": 102, "water_box_mode": 201, "mop_mode": 300}])),
        ("/api/mode", {"kind": "route", "code": 300}, (C.SET_CLEAN_MOTOR_MODE, [{"fan_power": 102, "water_box_mode": 201, "mop_mode": 300}])),
    ]
    for url, body, expected in cases:
        robot.sent.clear()
        status, data = await post(c, url, body)
        assert status == 200, (url, status, data)
        assert robot.sent == [expected], (url, robot.sent)
    print("formato comandi ok")

    # Ripresa di una pulizia interrotta, come fa l'app
    for script, expected in ((dict(FREE, in_cleaning=3), C.RESUME_SEGMENT_CLEAN), (dict(FREE, in_cleaning=2), C.RESUME_ZONED_CLEAN), (dict(FREE, in_returning=1), C.APP_CHARGE)):
        robot.sent.clear()
        robot.current = script
        await post(c, "/api/action", {"action": "start"})
        assert robot.sent == [(expected, None)], robot.sent
    robot.current = dict(FREE)
    print("ripresa ok")

    # Dati non validi: nessun comando deve partire
    bad = [
        ("/api/action", {"action": "reset_map"}),
        ("/api/action", {"action": ["start"]}),
        ("/api/clean/rooms", {"segments": []}),
        ("/api/clean/rooms", {"segments": [99]}),
        ("/api/clean/rooms", {"segments": ["1"]}),
        ("/api/clean/rooms", {"segments": [True]}),
        ("/api/clean/rooms", {"segments": [1], "repeat": 9}),
        ("/api/clean/zones", {"zones": [[1, 2, 3]]}),
        ("/api/clean/zones", {"zones": [[25000, 25000, 25050, 25050]]}),
        ("/api/clean/zones", {"zones": [[25000, 25000, 26000, 26000]] * 6}),
        ("/api/goto", {"x": -1, "y": 2}),
        ("/api/goto", {"x": 70000, "y": 2}),
        ("/api/goto", {"x": 1.5, "y": 2}),
        ("/api/mode", {"kind": "fan", "code": 106}),
        ("/api/mode", {"kind": "__class__", "code": 1}),
        ("/api/routes", {"name": "", "steps": [{"type": "goto", "x": 1, "y": 1}]}),
        ("/api/routes", {"name": "x", "steps": []}),
        ("/api/routes", {"name": "x", "steps": [{"type": "boom"}]}),
        ("/api/routes", {"name": "x", "steps": ["a"]}),
    ]
    robot.sent.clear()
    for url, body in bad:
        status, data = await post(c, url, body)
        assert status == 400, (url, body, status, data)
    assert robot.sent == [], robot.sent
    r = await c.post("/api/routines/5/run", data="{}", headers={"Content-Type": "application/json"})
    assert r.status == 404 and robot.routine_runs == []
    print("validazione ok")

    # Altri siti e host non possono comandare il robot
    robot.sent.clear()
    r = await c.post("/api/action", data=json.dumps({"action": "start"}), headers={"Content-Type": "text/plain"})
    assert r.status == 415, r.status
    status, _ = await post(c, "/api/action", {"action": "start"}, Origin="https://evil.example")
    assert status == 403
    status, _ = await post(c, "/api/action", {"action": "start"}, Host="evil.example:18765")
    assert status == 403
    r = await c.get("/api/live", headers={"Host": "evil.example"})
    assert r.status == 403
    assert robot.sent == []
    status, _ = await post(c, "/api/action", {"action": "start"}, Origin="http://127.0.0.1:18765")
    assert status == 200
    print("protezione ok")

    # Percorso: esegue i passi in ordine e aspetta la fine di ognuno
    status, data = await post(c, "/api/routes", {"name": "  Giro  ", "return_to_dock": True, "steps": [
        {"type": "rooms", "segments": [1, 5]},
        {"type": "goto", "x": 25000, "y": 26000},
        {"type": "zones", "zones": [[25000, 26000, 26000, 27000]], "repeat": 2},
    ]})
    assert status == 201, data
    route_id = data["id"]
    robot.sent.clear()
    robot.current = dict(FREE)
    GOTO = {**FREE, "state": "going_to_target", "state_code": 16}
    ZONE = {**BUSY, "state": "zoned_cleaning", "state_code": 17, "in_cleaning": 2}
    # Ricarica a meta' pulizia: stato charging ma in_cleaning != 0 => non e' finita
    MIDCHARGE = {**BUSY, "state": "charging", "state_code": 8}
    robot.script = [FREE, BUSY, MIDCHARGE, BUSY, FREE, GOTO, FREE, ZONE, FREE]
    # prima lettura: controllo iniziale del robot libero
    status, data = await post(c, f"/api/routes/{route_id}/run")
    assert status == 200, data
    assert await wait_until(lambda: not service.runner.active)
    assert service.runner.progress["state"] == "completato", service.runner.progress
    commands = [s[0] for s in robot.sent]
    assert commands == [C.APP_SEGMENT_CLEAN, C.APP_GOTO_TARGET, C.APP_ZONED_CLEAN, C.APP_CHARGE], commands
    r = await (await c.get("/api/routes")).json()
    assert r[0]["name"] == "Giro" and r[0]["return_to_dock"] is True
    print("percorso ok")

    # Sequenza vista sul robot vero: in carica per un attimo, poi svuotamento della base.
    # Il passo successivo deve partire solo quando la base ha finito.
    CHARGED = {**FREE, "state": "charging", "state_code": 8}
    DUST = {**FREE, "state": "emptying_the_bin", "state_code": 22}
    RETURN = {**FREE, "state": "returning_home", "state_code": 6, "in_returning": 1}
    robot.sent.clear()
    robot.script = [CHARGED, BUSY, RETURN, CHARGED, DUST, DUST, CHARGED]
    left_at_goto = []
    robot.on_command = lambda cmd: left_at_goto.append(len(robot.script)) if cmd == C.APP_GOTO_TARGET else None
    await post(c, f"/api/routes/{route_id}/run")
    assert await wait_until(lambda: left_at_goto)
    assert left_at_goto == [0], left_at_goto
    await post(c, "/api/routes/stop")
    robot.on_command = None
    robot.current = dict(FREE)
    print("attesa della base ok")

    # Percorso rifiutato se il robot ha una pulizia in sospeso
    robot.sent.clear()
    robot.script = []
    robot.current = dict(MIDCHARGE)
    status, data = await post(c, f"/api/routes/{route_id}/run")
    assert status == 409 and robot.sent == [], (status, data, robot.sent)
    print("robot occupato ok")

    # Il robot non parte: il percorso si ferma senza inviare altri passi
    robot.sent.clear()
    robot.current = dict(FREE)
    await post(c, f"/api/routes/{route_id}/run")
    assert await wait_until(lambda: not service.runner.active)
    assert service.runner.progress["state"] == "fallito" and "non e' partito" in service.runner.progress["error"]
    assert [s[0] for s in robot.sent] == [C.APP_SEGMENT_CLEAN]
    print("mancata partenza ok")

    # Errore del robot durante un passo
    robot.sent.clear()
    robot.script = [FREE, BUSY, {**BUSY, "error": "main_brush_jammed"}]
    await post(c, f"/api/routes/{route_id}/run")
    assert await wait_until(lambda: service.runner.progress["state"] == "in_attesa")
    assert "main_brush_jammed" in service.runner.progress["error"]
    assert [s[0] for s in robot.sent] == [C.APP_SEGMENT_CLEAN]
    await post(c, "/api/routes/stop")
    print("errore robot ok")

    # Durante un percorso gli altri avvii sono bloccati; Stop lo annulla
    robot.sent.clear()
    robot.script = [FREE]
    robot.on_command = lambda cmd: setattr(robot, "current", dict(BUSY)) if cmd == C.APP_SEGMENT_CLEAN else None
    await post(c, f"/api/routes/{route_id}/run")
    assert await wait_until(lambda: robot.sent)
    assert service.runner.active
    status, _ = await post(c, "/api/clean/rooms", {"segments": [1]})
    assert status == 409
    status, _ = await post(c, "/api/goto", {"x": 1, "y": 2})
    assert status == 409
    status, _ = await post(c, "/api/routines/77/run")
    assert status == 409 and robot.routine_runs == []
    status, _ = await post(c, f"/api/routes/{route_id}/run")
    assert status == 409
    count = len(robot.sent)
    status, _ = await post(c, "/api/action", {"action": "start"})
    assert status == 409 and len(robot.sent) == count, "Avvia durante un percorso deve essere rifiutato"
    robot.current = {**BUSY, "state": "paused", "state_code": 10}
    status, _ = await post(c, "/api/action", {"action": "start"})
    assert status == 200 and len(robot.sent) == count + 1, "Avvia deve riprendere una pausa"
    robot.current = dict(BUSY)
    robot.sent.pop()
    status, _ = await post(c, "/api/routes/stop")
    assert status == 200 and not service.runner.active
    assert service.runner.progress["state"] == "annullato"
    assert [s[0] for s in robot.sent] == [C.APP_SEGMENT_CLEAN, C.APP_STOP], robot.sent
    robot.on_command = None
    print("annullamento ok")

    # Stop generico annulla il percorso: nessun passo successivo dopo
    robot.sent.clear()
    robot.current = dict(FREE)
    robot.script = [FREE]
    robot.on_command = lambda cmd: setattr(robot, "current", dict(BUSY)) if cmd == C.APP_SEGMENT_CLEAN else None
    await post(c, f"/api/routes/{route_id}/run")
    assert await wait_until(lambda: robot.sent)
    await post(c, "/api/action", {"action": "stop"})
    robot.on_command = None
    robot.current = dict(FREE)
    await asyncio.sleep(0.1)
    assert not service.runner.active and [s[0] for s in robot.sent] == [C.APP_SEGMENT_CLEAN, C.APP_STOP], robot.sent
    print("stop generico ok")

    # Routine e cancellazione percorso
    status, _ = await post(c, "/api/routines/77/run")
    assert status == 200 and robot.routine_runs == [77]
    r = await c.delete(f"/api/routes/{route_id}", data="{}", headers={"Content-Type": "application/json"})
    assert r.status == 200 and service.archive.routes() == []
    print("routine e cancellazione ok")

    # Filtro delle modalita' custom
    assert [o["code"] for o in robot.modes()["fan"]] == [102]
    await client.close()
    service.archive.close()
    print("TUTTO OK")


asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)
