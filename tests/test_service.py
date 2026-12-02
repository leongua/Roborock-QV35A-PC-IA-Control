"""Prova offline della robustezza della sincronizzazione: nessuna rete."""
import asyncio
import pathlib
import sqlite3
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import server.__main__ as m
from server.archive import Archive
from server.robot import Cleaning

m.PAUSE_BETWEEN_RECORDS_S = 0


class FakeRobot:
    connected = True
    local = True
    ids_error = None
    bad_id = None

    async def connect(self): pass
    async def status(self): return {"state": "charging", "battery": 50}
    async def record_ids(self):
        if self.ids_error:
            raise self.ids_error
        return [1, 2, 3]
    async def fetch_cleaning(self, i):
        if i == self.bad_id:
            raise KeyError("record rotto")
        return Cleaning(i, i, i + 1, 1, 1.0, 1, None, 1, [[[1, 2]]], [], b"p", b"r")


async def main():
    tmp = pathlib.Path(tempfile.mkdtemp())
    robot, archive = FakeRobot(), Archive(tmp / "a.db")
    service = m.Service(robot, archive, interval_s=3600)

    # Un record difettoso non blocca quelli dopo; poi viene ripreso
    robot.bad_id = 2
    await service.sync()
    assert archive.ids_complete() == {1, 3}, archive.ids_complete()
    assert service.last_error.startswith("1 pulizie non salvate"), service.last_error
    robot.bad_id = None
    await service.sync()
    assert archive.ids_complete() == {1, 2, 3}
    assert service.last_error is None
    print("record difettoso ok")

    # Un errore non previsto non ferma il ciclo e si vede nello stato
    for err in (ValueError("x"), sqlite3.OperationalError("db"), RuntimeError("y")):
        robot.ids_error = err
        await service.sync()
        assert type(err).__name__ in service.last_error, service.last_error
        assert service.syncing is False
    print("errori imprevisti ok")

    # Il ciclo vero resta vivo e, dopo l'errore, riparte da solo
    calls = 0
    original = robot.record_ids
    async def flaky():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("primo giro")
        return await original()
    robot.ids_error = None
    robot.record_ids = flaky
    task = asyncio.create_task(service.run())
    await asyncio.sleep(0.05)
    assert not task.done() and service.last_error and "RuntimeError" in service.last_error
    service.request_sync()
    await asyncio.sleep(0.05)
    assert not task.done() and calls == 2 and service.last_error is None, (calls, service.last_error)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    print("ciclo ok")
    archive.close()
    print("TUTTO OK")


asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)
