"""Prova offline di modifica percorsi, anteprima, profili, zone, strisce, nomi, diagnostica e backup."""
import asyncio
import json
import pathlib
import sqlite3
import sys
import tempfile
from types import SimpleNamespace as NS

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from aiohttp.test_utils import TestClient, TestServer
from roborock.roborock_typing import RoborockCommand as C

import server.__main__ as m
import server.backup as bk
import server.control as ctl
import server.stats as st
from server.archive import Archive
from server.robot import Cleaning, Robot

FREE = {"state": "idle", "state_code": 3, "battery": 90, "in_cleaning": 0, "in_returning": 0, "error": None,
        "fan": 102, "water": 201, "route": 300, "water_shortage": 0}


class FakeRobot(Robot):
    def __init__(self):
        self._lock = asyncio.Lock()
        self._rc_seq = 0
        self.current = dict(FREE)
        self.sent = []
        self._device = NS(is_connected=True, is_local_connected=True)
        outer = self

        async def send(command, params=None):
            outer.sent.append(command)
            return {"rssi": -67} if command == C.GET_NETWORK_INFO else ["ok"]

        async def refresh():
            pass

        self._device.v1_properties = NS(
            command=NS(send=send),
            map_content=NS(refresh=refresh, map_data=NS(vacuum_position=NS(x=25000.4, y=26000.6))),
            status=NS(
                fan_speed_options=[NS(code=c, value=v) for c, v in ((102, "balanced"), (103, "turbo"), (104, "max"), (105, "off"))],
                water_mode_options=[NS(code=c, value=v) for c, v in ((200, "off"), (201, "low"), (203, "high"))],
                mop_route_options=[NS(code=c, display_name=v) for c, v in ((300, "standard"), (303, "deep_plus"))],
            ),
        )

    async def status(self):
        return dict(self.current)

    async def rooms(self):
        return [{"id": 1, "name": "Soggiorno"}, {"id": 4, "name": "Stanza 4"}]

    async def consumables(self):
        return {}

    async def routines(self):
        return []

    async def connect(self):
        pass

    async def close(self):
        pass


async def req(c, method, url, body=None):
    r = await c.request(method, url, data=json.dumps(body or {}), headers={"Content-Type": "application/json"})
    try:
        return r.status, await r.json()
    except Exception:
        return r.status, None


async def main():
    tmp = pathlib.Path(tempfile.mkdtemp())
    robot = FakeRobot()
    archive = Archive(tmp / "a.db")
    service = m.Service(robot, archive, 3600)
    client = TestClient(TestServer(m.build_app(service, loopback_only=True), host="127.0.0.1", port=18773))
    await client.start_server()
    c = client

    # Modifica, duplica
    step = {"type": "rooms", "segments": [1], "repeat": 1, "modes": {"fan": 103}}
    _, d = await req(c, "POST", "/api/routes", {"name": "A", "steps": [step], "return_to_dock": True})
    rid = d["id"]
    goto = {"type": "goto", "x": 1, "y": 2}
    status, _ = await req(c, "PUT", f"/api/routes/{rid}", {"name": "B", "steps": [goto, step], "return_to_dock": False})
    assert status == 200
    route = archive.route(rid)
    assert route["name"] == "B" and route["steps"][0]["type"] == "goto" and route["return_to_dock"] is False
    assert (await req(c, "PUT", "/api/routes/999", {"name": "B", "steps": [goto]}))[0] == 404
    assert (await req(c, "PUT", f"/api/routes/{rid}", {"name": "", "steps": [goto]}))[0] == 400
    status, d = await req(c, "POST", f"/api/routes/{rid}/duplicate")
    assert status == 201 and archive.route(d["id"])["name"] == "B (copia)"
    assert (await req(c, "POST", "/api/routes/999/duplicate"))[0] == 404
    print("modifica e duplica ok")

    # Limite di passi alzato per le griglie
    many = [{"type": "goto", "x": i, "y": i} for i in range(150)]
    assert (await req(c, "POST", "/api/routes", {"name": "G", "steps": many}))[0] == 201
    assert (await req(c, "POST", "/api/routes", {"name": "G", "steps": many + [goto]}))[0] == 400
    print("limite passi ok")

    # Profili: non si duplicano e sono normali percorsi
    status, d = await req(c, "POST", "/api/profiles/seed")
    assert status == 201 and d["created"] == 3
    status, d = await req(c, "POST", "/api/profiles/seed")
    assert d["created"] == 0
    names = {r["name"] for r in archive.routes()}
    assert {"Profilo: Veloce", "Profilo: Ospiti", "Profilo: A fondo"} <= names
    fondo = next(r for r in archive.routes() if r["name"] == "Profilo: A fondo")
    assert len(fondo["steps"]) == 2 and fondo["steps"][1]["modes"]["route"] == 303 and fondo["steps"][1]["modes"]["fan"] == 105
    print("profili ok")

    # Nomi personalizzati
    assert (await req(c, "POST", "/api/rooms/4/name", {"name": " Bagno "}))[0] == 200
    assert {r["id"]: r["name"] for r in await service.named_rooms()}[4] == "Bagno"
    assert (await req(c, "POST", "/api/rooms/9/name", {"name": "x"}))[0] == 404
    assert (await req(c, "POST", "/api/rooms/4/name", {"name": "y" * 99}))[0] == 400
    assert (await req(c, "POST", "/api/rooms/4/name", {"name": ""}))[0] == 200
    assert {r["id"]: r["name"] for r in await service.named_rooms()}[4] == "Stanza 4"
    print("nomi ok")

    # Zone con nome
    zone = [25000, 26000, 26000, 27000]
    status, d = await req(c, "POST", "/api/zones", {"name": "Tavolo", "zone": zone})
    assert status == 201
    _, items = await req(c, "GET", "/api/zones")
    assert items == [{"id": d["id"], "name": "Tavolo", "zone": zone}]
    assert (await req(c, "POST", "/api/zones", {"name": "x", "zone": [1, 2, 3]}))[0] == 400
    assert (await req(c, "POST", "/api/zones", {"name": "", "zone": zone}))[0] == 400
    assert (await req(c, "DELETE", f"/api/zones/{d['id']}"))[0] == 200
    assert (await req(c, "DELETE", f"/api/zones/{d['id']}"))[0] == 404
    print("zone ok")

    # Strisce sovrapposte: coprono tutta la zona, lungo il lato maggiore
    steps = ctl.strip_zones([25000, 26000, 26000, 27000], 300, 150, 2)
    spans = [(s["zones"][0][1], s["zones"][0][3]) for s in steps]
    assert spans[0][0] == 26000 and spans[-1][1] == 27000, spans
    assert all(b[0] < a[1] for a, b in zip(spans, spans[1:])), "devono sovrapporsi"
    assert all(s["zones"][0][0] == 25000 and s["zones"][0][2] == 26000 and s["repeat"] == 2 for s in steps)
    tall = ctl.strip_zones([25000, 26000, 25800, 28000], 300, 150, 1)
    assert tall[0]["zones"][0][1] == 26000 and tall[0]["zones"][0][3] == 28000 and tall[-1]["zones"][0][2] == 25800, tall
    status, d = await req(c, "POST", "/api/strips", {"zone": zone, "step": 150})
    assert status == 200 and len(d["steps"]) == len(ctl.strip_zones(zone, 300, 150, 1))
    for body in ({"zone": zone, "width": 50}, {"zone": zone, "step": 10}, {"zone": zone, "step": 400}, {"zone": [1, 2]}):
        assert (await req(c, "POST", "/api/strips", body))[0] == 400, body
    assert (await req(c, "POST", "/api/strips", {"zone": [0, 0, 60000, 60000], "step": 100}))[0] == 400
    print("strisce ok")

    # Stima della durata
    minutes = ctl.estimate_minutes([{"type": "rooms", "segments": [1], "repeat": 3}, goto], {1: 10.0}, 60.0)
    assert minutes == round((10 * 3 * 60 + 60 + 15) / 60), minutes
    zones = ctl.estimate_minutes([{"type": "zones", "zones": [[0, 0, 2000, 1000]], "repeat": 1}], {}, 60.0)
    assert zones == round((2 * 60 + 60) / 60), zones
    print("stima ok")

    # Anteprima (senza mappa in archivio)
    robot.current = {**FREE, "battery": 5}
    service.robot_status = dict(robot.current)
    status, d = await req(c, "GET", f"/api/routes/{rid}/preview")
    assert status == 200 and d["minutes"] >= 1 and any("Batteria" in p for p in d["problems"]), d
    assert (await req(c, "GET", "/api/routes/999/preview"))[0] == 404
    robot.current = dict(FREE)
    service.robot_status = dict(FREE)
    print("anteprima ok")

    # Diagnostica: segnale sempre, posizione solo durante la pulizia
    robot.sent.clear()
    service.robot_status = {**FREE, "state": "charging", "state_code": 8}
    await service.sample_diagnostics()
    service.robot_status = {**FREE, "state": "segment_cleaning", "state_code": 18, "in_cleaning": 3}
    await service.sample_diagnostics()
    rows = archive.diagnostics()
    assert rows[0]["x"] == 25000 and rows[0]["rssi"] == -67 and rows[1]["x"] is None, rows
    assert robot.sent.count(C.GET_NETWORK_INFO) == 2
    _, d = await req(c, "GET", "/api/diagnostics")
    assert len(d) == 2
    print("diagnostica ok")

    # Backup senza segreti e ripristino
    archive.save(Cleaning(100, 100, 160, 60, 1.0, 1, None, 1, [[[1, 2]]], [], b"p", b"r"))
    copy = bk.create_backup(tmp / "a.db", tmp / "copie" / "x.db")
    assert sqlite3.connect(copy).execute("SELECT COUNT(*) FROM cleanings").fetchone()[0] == 1
    target = tmp / "nuovo" / "roborock.db"
    bk.restore_backup(copy, target)
    assert sqlite3.connect(target).execute("SELECT COUNT(*) FROM routes").fetchone()[0] >= 1
    bad = tmp / "no.db"
    sqlite3.connect(bad).execute("CREATE TABLE x (a)")
    try:
        bk.restore_backup(bad, target)
        raise SystemExit("doveva rifiutare")
    except ValueError:
        pass
    print("backup ok")

    await client.close()
    archive.close()
    print("TUTTO OK")


asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)
