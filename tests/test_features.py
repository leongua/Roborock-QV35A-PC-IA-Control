"""Prova offline delle nuove funzioni: nessuna rete, robot simulato."""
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

m.VERIFY_WAIT_S = 0
ctl.MANUAL_IDLE_S = 0.1
ctl.MANUAL_WATCHDOG_S = 0.02
ctl.MANUAL_READY_S = 0.02
ctl.MANUAL_READY_POLL_S = 0.005

FREE = {"state": "charging", "state_code": 8, "battery": 90, "in_cleaning": 0, "in_returning": 0, "error": None}
BUSY = {**FREE, "state": "segment_cleaning", "state_code": 18, "in_cleaning": 3}
WALL = [24573, 26922, 24573, 30031]
NOGO = [28606, 29138, 29275, 29138, 29275, 27994, 28606, 27994]
CARPET = [29125, 26325, 30425, 26325, 30425, 24525, 29125, 24525]


class FakeRobot(Robot):
    def __init__(self):
        self._lock = asyncio.Lock()
        self._rc_seq = 0
        self.sent = []
        self.current = dict(FREE)
        self.stored = {"walls": [WALL], "no_go": [NOGO], "no_mop": [], "no_carpet": [CARPET]}
        self.apply_save = True
        self.lose_carpet = False
        self.reply = ["ok"]
        self._device = NS(is_connected=True, is_local_connected=True)
        outer = self

        async def send(command, params=None):
            outer.sent.append((command, params))
            if command == C.SAVE_MAP and outer.apply_save:
                new = {"walls": [], "no_go": [], "no_mop": [], "no_carpet": [] if outer.lose_carpet else [CARPET]}
                keys = {1: "walls", 0: "no_go", 2: "no_mop"}
                for item in params:
                    new[keys[item[0]]].append(item[1:])
                outer.stored = new
            return outer.reply

        self._device.v1_properties = NS(command=NS(send=send))

    async def status(self):
        return dict(self.current)

    async def live_map(self):
        return {"png": b"x", "calibration": [], "restrictions": json.loads(json.dumps(self.stored))}

    async def rooms(self):
        return []

    async def connect(self):
        pass

    async def close(self):
        pass


async def post(c, url, body=None):
    r = await c.post(url, data=json.dumps(body or {}), headers={"Content-Type": "application/json"})
    return r.status, await r.json()


async def main():
    tmp = pathlib.Path(tempfile.mkdtemp())
    robot = FakeRobot()
    archive = Archive(tmp / "a.db")
    service = m.Service(robot, archive, 3600)
    client = TestClient(TestServer(m.build_app(service, loopback_only=True), host="127.0.0.1", port=18766))
    await client.start_server()
    c = client

    # Salvataggio: quanto gia' esiste resta nel comando inviato, nel formato di Valetudo
    new_nogo = [26000, 30000, 27000, 30000, 27000, 29000, 26000, 29000]
    status, data = await post(c, "/api/restrictions", {"walls": [WALL], "no_go": [NOGO, new_nogo], "no_mop": []})
    assert status == 200, data
    assert data["verified"] is True and data["carpet_kept"] is True, data
    assert robot.sent == [(C.SAVE_MAP, [[1, *WALL], [0, *NOGO], [0, *new_nogo]])], robot.sent
    backup = archive.last_restriction_backup()
    assert backup["no_go"] == [NOGO] and backup["no_carpet"] == [CARPET], backup
    print("salvataggio ok")

    # Ripristino: torna alla copia, e la copia della copia consente di tornare indietro
    robot.sent.clear()
    status, data = await post(c, "/api/restrictions/restore")
    assert status == 200 and data["verified"], data
    assert robot.sent == [(C.SAVE_MAP, [[1, *WALL], [0, *NOGO]])], robot.sent
    print("ripristino ok")

    # Il robot perde la zona tappeto: va segnalato
    robot.lose_carpet = True
    _, data = await post(c, "/api/restrictions", {"walls": [WALL], "no_go": [NOGO], "no_mop": []})
    assert data["carpet_kept"] is False and data["verified"] is True, data
    robot.lose_carpet = False
    robot.stored["no_carpet"] = [CARPET]
    print("tappeto segnalato ok")

    # Il robot non applica: non si dichiara riuscito
    robot.apply_save = False
    _, data = await post(c, "/api/restrictions", {"walls": [], "no_go": [], "no_mop": []})
    assert data["verified"] is False, data
    robot.apply_save = True
    # Il robot rifiuta
    robot.reply = ["error"]
    status, data = await post(c, "/api/restrictions", {"walls": [], "no_go": [], "no_mop": []})
    assert status == 503 and "rifiutato" in data["error"], (status, data)
    robot.reply = ["ok"]
    print("esiti negativi ok")

    # Robot occupato e dati non validi: nessun comando
    robot.sent.clear()
    robot.current = dict(BUSY)
    status, _ = await post(c, "/api/restrictions", {"walls": [], "no_go": [], "no_mop": []})
    assert status == 409 and robot.sent == []
    robot.current = dict(FREE)
    for body in (
        {"walls": [[1, 2, 3]], "no_go": [], "no_mop": []},
        {"walls": [], "no_go": [[1] * 7], "no_mop": []},
        {"walls": [], "no_mop": []},
        {"walls": [["a", 2, 3, 4]], "no_go": [], "no_mop": []},
        {"walls": [[70000, 2, 3, 4]], "no_go": [], "no_mop": []},
        {"walls": [[1, 2, 3, 4]] * 35, "no_go": [], "no_mop": []},
    ):
        status, _ = await post(c, "/api/restrictions", body)
        assert status == 400, body
    assert robot.sent == []
    print("validazione zone ok")

    # Guida: formato, limiti e sequenza
    robot.sent.clear()
    status, _ = await post(c, "/api/manual/move", {"velocity": 0.1, "rotation": 0})
    assert status == 409 and robot.sent == []
    status, _ = await post(c, "/api/manual/start")
    assert status == 200 and service.manual.active
    status, data = await post(c, "/api/manual/move", {"velocity": 0.2, "rotation": 90})
    assert status == 200 and data["sent"] is True
    status, _ = await post(c, "/api/manual/move", {"velocity": 0, "rotation": 0})
    assert status == 200
    expected_first = {"omega": 1.6, "velocity": 0.2, "duration": 800, "seqnum": 1}
    assert robot.sent[0] == (C.APP_RC_START, None) and robot.sent[1] == (C.APP_RC_MOVE, [expected_first]), robot.sent
    assert robot.sent[2][1][0]["seqnum"] == 2
    for body in ({"velocity": 0.5, "rotation": 0}, {"velocity": 0, "rotation": 200}, {"velocity": "x", "rotation": 0}, {"velocity": True, "rotation": 0}, {}):
        status, _ = await post(c, "/api/manual/move", body)
        assert status == 400, body
    print("guida ok")

    # Un movimento che arriverebbe in ritardo viene scartato
    count = len(robot.sent)
    async with robot._lock:
        status, data = await post(c, "/api/manual/move", {"velocity": 0.2, "rotation": 0})
    assert status == 200 and data["sent"] is False and len(robot.sent) == count
    print("movimento scartato ok")

    # Con la guida attiva gli altri comandi sono bloccati
    status, _ = await post(c, "/api/clean/zones", {"zones": [[25000, 26000, 26000, 27000]]})
    assert status == 409
    status, _ = await post(c, "/api/action", {"action": "start"})
    assert status == 409
    status, _ = await post(c, "/api/restrictions", {"walls": [], "no_go": [], "no_mop": []})
    assert status == 409
    robot.sent.clear()
    status, _ = await post(c, "/api/action", {"action": "stop"})
    assert status == 200 and not service.manual.active
    assert [s[0] for s in robot.sent] == [C.APP_RC_END, C.APP_STOP], robot.sent
    print("blocco e stop ok")

    # Pagina sparita: la guida si chiude da sola
    robot.sent.clear()
    await post(c, "/api/manual/start")
    await asyncio.sleep(0.35)
    assert not service.manual.active and service.runner.manual_active is False
    assert [s[0] for s in robot.sent] == [C.APP_RC_START, C.APP_RC_END], robot.sent
    print("arresto automatico ok")

    # Guida rifiutata se il robot sta pulendo
    robot.sent.clear()
    robot.current = dict(BUSY)
    status, _ = await post(c, "/api/manual/start")
    assert status == 409 and robot.sent == []
    robot.current = dict(FREE)
    print("guida rifiutata ok")

    # Avvisi: un evento per ogni cambio, non uno per ogni lettura
    A = dict(FREE)
    assert service.detect_events(None, A) is False
    assert service.detect_events(BUSY, A) is True
    assert service.detect_events(A, A) is False
    err = {**BUSY, "error": "main_brush_jammed"}
    service.detect_events(BUSY, err)
    service.detect_events(err, err)
    items = archive.events()
    assert [e["kind"] for e in items] == ["error", "finished"], items
    assert "main_brush_jammed" in items[0]["message"] and items[0]["level"] == "error"
    print("avvisi ok")

    async def cons():
        return {"sensor": -27.7, "filter": 10.0, "side_brush": None}
    robot.consumables = cons
    await service.check_consumables()
    await service.check_consumables()
    kinds = [e["kind"] for e in archive.events()]
    assert kinds.count("consumable:sensor") == 1 and "consumable:filter" not in kinds, kinds
    print("materiali di consumo ok")

    # Ciclo di controllo: dopo una fine pulizia chiede la sincronizzazione
    m.MONITOR_S = 0.01
    m.SYNC_AFTER_FINISH_S = 0.02
    robot.current = dict(BUSY)
    task = asyncio.create_task(service.monitor())
    await asyncio.sleep(0.05)
    robot.current = dict(FREE)
    await asyncio.sleep(0.1)
    assert service._wake.is_set(), "sincronizzazione non richiesta"
    assert not task.done()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    print("controllo continuo ok")

    # Statistiche
    base = int(time.mktime((2026, 10, 5, 12, 0, 0, 0, 0, -1)))  # lunedi'
    rows = [
        {"begin_ts": base, "duration_s": 600, "area_m2": 10.0},
        {"begin_ts": base + 86400, "duration_s": 1200, "area_m2": 5.5},
        {"begin_ts": base + 14 * 86400, "duration_s": 600, "area_m2": 2.0},
    ]
    s = st.build_stats(rows)
    assert [w["week"] for w in s["weeks"]] == ["2026-10-05", "2026-10-12", "2026-10-19"], s
    assert [w["count"] for w in s["weeks"]] == [2, 0, 1] and s["weeks"][0]["area"] == 15.5
    assert s["count"] == 3 and s["area"] == 17.5 and s["hours"] == 0.7 and s["average_area"] == 5.8, s
    assert st.build_stats([])["weeks"] == []
    print("statistiche ok")

    # Mappa dei passaggi: conta le pulizie, non i punti, e ignora i salti
    one = json.dumps([[[10000, 10000], [10300, 10000], [10000, 10000]]])
    two = json.dumps([[[10000, 10000], [10100, 10000]]])
    heat = st.build_heatmap([one, two], None)
    cells = {(x, y): n for x, y, n in heat["cells"]}
    assert cells[(100, 100)] == 2 and heat["max"] == 2 and heat["cleanings"] == 2, heat["max"]
    assert cells[(103, 100)] == 1
    jump = st.build_heatmap([json.dumps([[[10000, 10000], [20000, 10000]]])], None)
    assert all(x < 110 for x, _, _ in jump["cells"]), "il salto non va riempito"
    assert jump["image"] is None
    assert st.build_heatmap([], None)["cells"] == []
    print("mappa dei passaggi ok")

    # Periodo non valido
    r = await c.get("/api/stats?days=7")
    assert r.status == 400
    r = await c.get("/api/heatmap?days=abc")
    assert r.status == 400
    await client.close()
    archive.close()
    print("TUTTO OK")


asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)
