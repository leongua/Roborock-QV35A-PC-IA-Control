"""Prova offline della modalita' dimostrativa: pagina e API rispondono con il robot finto."""
import asyncio
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from aiohttp.test_utils import TestClient, TestServer

import demo.__main__ as d

READS = ("/", "/api/status", "/api/control", "/api/live", "/api/cleanings", "/api/stats?days=90", "/api/heatmap?days=90",
         "/api/neglected?days=14", "/api/events", "/api/settings", "/api/routes", "/api/zones", "/api/diagnostics")


async def main():
    d.SPEED = 1_000_000.0
    c = TestClient(TestServer(await d.create(), host="127.0.0.1", port=18772))
    await c.start_server()

    async def get(url):
        r = await c.get(url)
        assert r.status == 200, (url, r.status, await r.text())
        return await r.json() if url != "/" else None

    async def post(url, body):
        r = await c.post(url, data=json.dumps(body), headers={"Content-Type": "application/json"})
        assert r.status in (200, 201), (url, r.status, await r.text())

    for url in READS:
        await get(url)
    assert [r["name"] for r in (await get("/api/neglected?days=14"))["rooms"] if r["neglected"]] == ["Studio"]
    route = (await get("/api/routes"))[0]
    assert (await get(f"/api/routes/{route['id']}/preview"))["problems"] == []
    print("letture ok")

    before = len(await get("/api/cleanings"))
    await post("/api/clean/rooms", {"segments": [2], "repeat": 1})
    for _ in range(40):
        await asyncio.sleep(0.1)
        status = await c.app[d.m.SERVICE].robot.status()
        if status["state"] == "charging":
            break
    assert status["state"] == "charging" and status["in_cleaning"] == 0, status
    assert len(await get("/api/cleanings")) == before + 1
    print("pulizia simulata ok")
    await c.close()
    print("TUTTO OK")


asyncio.run(main())
