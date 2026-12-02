"""Prova offline di controlli pre-partenza, ripresa errori e verifica passate."""
import asyncio
import json
import pathlib
import sys
import tempfile
import time
from types import SimpleNamespace as NS

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from aiohttp.test_utils import TestClient, TestServer
from roborock.roborock_typing import RoborockCommand as C

import server.__main__ as m
import server.control as ctl
import server.stats as st
from server.archive import Archive
from server.robot import Cleaning, Robot

ctl.POLL_S = ctl.GOTO_POLL_S = ctl.ERROR_POLL_S = 0.01
ctl.START_TIMEOUT_S = 0.3
ctl.DOCK_SETTLE_S = 0.02

FREE = {"state": "idle", "state_code": 3, "battery": 90, "in_cleaning": 0, "in_returning": 0, "error": None,
        "fan": 102, "water": 201, "route": 300, "water_shortage": 0}
BUSY = {**FREE, "state": "segment_cleaning", "state_code": 18, "in_cleaning": 3}


class FakeRobot(Robot):
    def __init__(self):
        self._lock = asyncio.Lock()
        self._rc_seq = 0
        self.sent = []
        self.current = dict(FREE)
        self._device = NS(is_connected=True, is_local_connected=True)
        outer = self

        async def send(command, params=None):
            outer.sent.append(command)
            if command in (C.APP_SEGMENT_CLEAN, C.APP_ZONED_CLEAN, C.RESUME_SEGMENT_CLEAN):
                outer.current.update(BUSY)
            return ["ok"]

        self._device.v1_properties = NS(command=NS(send=send), status=NS(
            fan_speed_options=[NS(code=102, value="balanced")],
            water_mode_options=[NS(code=200, value="off"), NS(code=201, value="low")],
            mop_route_options=[NS(code=300, display_name="standard")]))

    async def status(self):
        return dict(self.current)

    async def rooms(self):
        return [{"id": 1, "name": "A"}]

    async def connect(self):
        pass

    async def close(self):
        pass


async def post(c, url, body=None):
    r = await c.post(url, data=json.dumps(body or {}), headers={"Content-Type": "application/json"})
    return r.status, await r.json()


async def until(pred):
    for _ in range(300):
        if pred():
            return True
        await asyncio.sleep(0.01)
    return False


async def main():
    robot = FakeRobot()
    archive = Archive(pathlib.Path(tempfile.mkdtemp()) / "a.db")
    service = m.Service(robot, archive, 3600)
    client = TestClient(TestServer(m.build_app(service, loopback_only=True), host="127.0.0.1", port=18772))
    await client.start_server()
    c = client
    runner = service.runner
    _, d = await post(c, "/api/routes", {"name": "R", "steps": [{"type": "rooms", "segments": [1], "repeat": 1}], "return_to_dock": False})
    rid = d["id"]
    _, d = await post(c, "/api/routes", {"name": "Secco", "steps": [{"type": "rooms", "segments": [1], "repeat": 1, "modes": {"water": 200}}], "return_to_dock": False})
    dry = d["id"]

    # Controlli prima di partire
    for state, text in (({"battery": 10}, "Batteria"), ({"error": "water_empty"}, "water_empty"), ({"water_shortage": 1}, "Acqua")):
        robot.sent.clear()
        robot.current = {**FREE, **state}
        status, data = await post(c, f"/api/routes/{rid}/run")
        assert status == 409 and text in data["error"] and robot.sent == [], (state, status, data)
    print("controlli ok")

    # Senza acqua il percorso a secco parte comunque
    robot.current = {**FREE, "water_shortage": 1}
    status, _ = await post(c, f"/api/routes/{dry}/run")
    assert status == 200
    assert await until(lambda: C.APP_SEGMENT_CLEAN in robot.sent)
    await post(c, "/api/routes/stop")
    print("percorso a secco ok")

    # Errore durante il passo: aspetta, non invia altro e riprende la stessa pulizia
    robot.sent.clear()
    robot.current = dict(FREE)
    await post(c, f"/api/routes/{rid}/run")
    assert await until(lambda: runner.progress["state"] == "in_corso" and robot.sent)
    await asyncio.sleep(0.04)
    robot.current = {**BUSY, "error": "water_empty"}
    assert await until(lambda: runner.progress["state"] == "in_attesa")
    assert runner.active and runner.progress["error"] == "water_empty"
    count = len(robot.sent)
    await asyncio.sleep(0.05)
    assert len(robot.sent) == count
    robot.current = {**FREE, "state_code": 3, "in_cleaning": 3}  # sospesa
    assert await until(lambda: C.RESUME_SEGMENT_CLEAN in robot.sent), robot.sent
    assert runner.progress["state"] == "in_corso" and runner.progress["error"] is None
    robot.current = dict(FREE)
    assert await until(lambda: not runner.active)
    assert runner.progress["state"] == "completato", runner.progress
    print("ripresa della pulizia ok")

    # Errore risolto con il robot libero: rimanda il passo
    robot.sent.clear()
    robot.current = dict(FREE)
    await post(c, f"/api/routes/{rid}/run")
    assert await until(lambda: robot.sent)
    await asyncio.sleep(0.04)
    robot.current = {**BUSY, "error": "x"}
    assert await until(lambda: runner.progress["state"] == "in_attesa")
    robot.current = dict(FREE)
    assert await until(lambda: robot.sent.count(C.APP_SEGMENT_CLEAN) == 2), robot.sent
    robot.current = dict(FREE)
    assert await until(lambda: not runner.active)
    print("rinvio del passo ok")

    # Stop mentre aspetta
    robot.sent.clear()
    robot.current = dict(FREE)
    await post(c, f"/api/routes/{rid}/run")
    assert await until(lambda: robot.sent)
    await asyncio.sleep(0.04)
    robot.current = {**BUSY, "error": "x"}
    assert await until(lambda: runner.progress["state"] == "in_attesa")
    await post(c, "/api/routes/stop")
    assert not runner.active and runner.progress["state"] == "annullato"
    print("stop in attesa ok")

    # Verifica passate
    runner.pending_checks.clear()
    now = int(time.time())
    def zigzag(times):
        pts = []
        for _ in range(times):
            for y in range(10000, 11000, 200):
                pts += [[x, y] for x in range(10000, 11000, 100)]
        return pts
    def save(cid, pts):
        archive.save(Cleaning(cid, cid, cid + 60, 60, 1.0, 1, None, len(pts), [pts], [], b"p", b"r"))
    save(now - 100, zigzag(3))
    runner.pending_checks.append({"type": "zones", "zones": [[10000, 10000, 11000, 11000]], "repeat": 3, "begin": now - 110, "end": now - 40})
    service.verify_passes()
    event = archive.events()[0]
    assert event["kind"] == "verify" and event["level"] == "info" and "richieste 3" in event["message"], event
    assert runner.pending_checks == []
    runner.pending_checks.append({"type": "zones", "zones": [[10000, 10000, 11000, 11000]], "repeat": 3, "begin": now - 110, "end": now - 40})
    archive._db.execute("UPDATE cleanings SET path_json = ?", (json.dumps([zigzag(1)]),))
    service.verify_passes()
    event = archive.events()[0]
    assert event["level"] == "warning", event
    # Tracciato non ancora arrivato: si riprova
    runner.pending_checks.append({"type": "zones", "zones": [[1, 1, 2, 2]], "repeat": 1, "begin": now + 5000, "end": now + 5001})
    service.verify_passes()
    assert len(runner.pending_checks) == 1
    runner.pending_checks.clear()
    assert st.measure_passes([], (0, 0, 1, 1)) is None
    print("verifica passate ok")

    await client.close()
    archive.close()
    print("TUTTO OK")


asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)
