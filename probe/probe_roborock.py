"""Prova in sola lettura del robot Roborock.

Scopre quale protocollo usa il robot e se restituisce il tracciato di pulizia.
Non invia comandi di movimento o di pulizia e non cambia impostazioni.

Scrive in probe/output:
  report.json     risultato di ogni passo, senza email, token o identificativi
  mappa.png       mappa attuale, se il robot la restituisce
  storico.png     mappa dell'ultima pulizia, se il robot la restituisce

Dopo il primo accesso i token restano in data/session.json: e' un file
personale, non condividerlo. Con --login si rifa' l'accesso.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import pathlib
import sys
from collections.abc import Awaitable, Callable
from typing import Any

from roborock.data import UserData
from roborock.devices.device_manager import UserParams, create_device_manager
from roborock.exceptions import RoborockException
from roborock.roborock_typing import RoborockCommand
from roborock.web_api import RoborockApiClient

BASE_DIR = pathlib.Path(__file__).resolve().parent
OUTPUT_DIR = BASE_DIR / "output"
SESSION_FILE = BASE_DIR.parent / "data" / "session.json"

CONNECT_TIMEOUT_S = 45
STEP_TIMEOUT_S = 45
Q10_PUSH_WAIT_S = 20


def load_session() -> tuple[str, UserData] | None:
    if not SESSION_FILE.exists():
        return None
    data = json.loads(SESSION_FILE.read_text(encoding="utf-8"))
    return data["email"], UserData.from_dict(data["user_data"])


def save_session(email: str, user_data: UserData) -> None:
    SESSION_FILE.parent.mkdir(exist_ok=True)
    SESSION_FILE.write_text(
        json.dumps({"email": email, "user_data": user_data.as_dict()}, indent=2),
        encoding="utf-8",
    )


async def login() -> tuple[str, UserData]:
    email = input("Email dell'account Roborock: ").strip()
    client = RoborockApiClient(email)
    await client.request_code()
    code = input("Codice ricevuto via email: ").strip()
    user_data = await client.code_login(code)
    save_session(email, user_data)
    print("Accesso riuscito.")
    return email, user_data


async def run_step(
    steps: dict[str, Any],
    name: str,
    action: Callable[[], Awaitable[Any]],
    timeout: float = STEP_TIMEOUT_S,
) -> Any:
    """Esegue un passo e ne registra l'esito: un errore non ferma i passi dopo."""
    print(f"  {name}...", end=" ", flush=True)
    try:
        async with asyncio.timeout(timeout):
            result = await action()
    except TimeoutError:
        steps[name] = {"esito": "timeout"}
        print("timeout")
        return None
    except Exception as err:  # il report deve dire cosa non va, qualunque errore sia
        steps[name] = {"esito": "errore", "dettaglio": f"{type(err).__name__}: {err}"[:300]}
        print("errore")
        return None
    steps[name] = {"esito": "ok", "dati": result}
    print("ok")
    return result


def describe_path(path: Any) -> dict[str, Any]:
    """Conta segmenti e punti di un oggetto Path del parser."""
    segments = (path.path if path is not None else None) or []
    points = [point for segment in segments for point in segment]
    if not points:
        return {"segmenti": 0, "punti": 0}
    return {
        "segmenti": len(segments),
        "punti": len(points),
        "primo": [points[0].x, points[0].y],
        "ultimo": [points[-1].x, points[-1].y],
    }


def describe_map(map_data: Any) -> dict[str, Any]:
    if map_data is None:
        return {"presente": False}
    return {
        "presente": True,
        "percorso": describe_path(map_data.path),
        "percorso_lavaggio": describe_path(map_data.mop_path),
        "percorso_goto": describe_path(map_data.goto_path),
        "stanze": len(map_data.rooms or {}),
        "posizione_robot": bool(map_data.vacuum_position),
        "base": bool(map_data.charger),
    }


def save_png(name: str, content: bytes | None) -> str | None:
    if not content:
        return None
    OUTPUT_DIR.mkdir(exist_ok=True)
    target = OUTPUT_DIR / name
    target.write_bytes(content)
    return str(target)


async def probe_v1(props: Any, steps: dict[str, Any]) -> None:
    async def status() -> dict[str, Any]:
        await props.status.refresh()
        return {
            "stato": props.status.state_name,
            "batteria": props.status.battery,
            "mappa_corrente": props.status.current_map,
        }

    async def clean_summary() -> dict[str, Any]:
        await props.clean_summary.refresh()
        records = props.clean_summary.records or []
        return {"pulizie_in_memoria": len(records), "ultima_id": max(records) if records else None}

    async def maps() -> dict[str, Any]:
        await props.maps.refresh()
        return {"mappe_salvate": len(props.maps.map_info or [])}

    async def live_map() -> dict[str, Any]:
        await props.map_content.refresh()
        result = describe_map(props.map_content.map_data)
        result["png"] = save_png("mappa.png", props.map_content.image_content)
        return result

    await run_step(steps, "stato", status)
    summary = await run_step(steps, "riepilogo_pulizie", clean_summary)
    await run_step(steps, "elenco_mappe", maps)
    await run_step(steps, "mappa_attuale", live_map)

    record_id = summary.get("ultima_id") if summary else None
    if record_id is None:
        return

    await run_step(steps, "dati_ultima_pulizia", lambda: last_record(props, record_id))

    # get_clean_record_map non e' implementato dalla libreria: non si conosce
    # il formato dei parametri, percio' si provano i due piu' plausibili.
    for label, params in (("dict", {"start_time": record_id}), ("lista", [record_id])):
        step = f"storico_tracciato_{label}"
        result = await run_step(steps, step, lambda: history_map(props, params))
        if result and result.get("presente"):
            break


async def last_record(props: Any, record_id: int) -> dict[str, Any]:
    record = await props.clean_summary.get_clean_record(record_id)
    return {
        "inizio": record.begin,
        "fine": record.end,
        "durata_s": record.duration,
        "area": record.area,
    }


async def history_map(props: Any, params: dict[str, int] | list[int]) -> dict[str, Any]:
    response = await props.map_content.rpc_channel.send_command(
        RoborockCommand.GET_CLEAN_RECORD_MAP, params=params
    )
    if not isinstance(response, bytes):
        return {"presente": False, "risposta": repr(response)[:200]}
    parsed = props.map_content.converter.parse_map_content(response)
    result = describe_map(parsed.map_data)
    result["png"] = save_png("storico.png", parsed.image_content)
    return result


async def probe_q7(props: Any, steps: dict[str, Any]) -> None:
    async def live_map() -> dict[str, Any]:
        await props.map.refresh()
        await props.map_content.refresh()
        result = describe_map(props.map_content.map_data)
        result["png"] = save_png("mappa.png", props.map_content.image_content)
        return result

    await run_step(steps, "mappa_attuale", live_map)


async def probe_q10(props: Any, steps: dict[str, Any]) -> None:
    # Non si usa props.maps: la libreria avverte che su alcuni firmware la
    # lettura delle mappe salvate puo' essere interpretata come avvio pulizia.
    # props.map.refresh() e' la richiesta che la libreria indica come sicura.
    async def live_map() -> dict[str, Any]:
        await props.map.refresh()
        for _ in range(Q10_PUSH_WAIT_S):
            if props.map.image_content:
                break
            await asyncio.sleep(1)
        points = props.map.path
        return {
            "presente": bool(props.map.image_content),
            "percorso": {"punti": len(points)},
            "stanze": len(props.map.rooms),
            "png": save_png("mappa.png", props.map.image_content),
        }

    await run_step(steps, "mappa_attuale", live_map, timeout=STEP_TIMEOUT_S + Q10_PUSH_WAIT_S)


async def wait_connected(device: Any) -> bool:
    for _ in range(CONNECT_TIMEOUT_S):
        if device.is_connected:
            return True
        await asyncio.sleep(1)
    return device.is_connected


async def probe_device(device: Any) -> dict[str, Any]:
    info = device.device_info
    report: dict[str, Any] = {
        "nome": device.name,
        "modello": device.product.model,
        "prodotto": device.product.name,
        "categoria": str(device.product.category),
        "protocollo": info.pv,
        "firmware": info.fv,
        "online_nel_cloud": info.online,
        "passi": {},
    }
    print(f"\n{device.product.model} - protocollo {info.pv} - {device.name}")

    report["connesso"] = await wait_connected(device)
    if not report["connesso"]:
        print("  Connessione non riuscita.")
        return report
    report["connessione_locale"] = device.is_local_connected

    steps = report["passi"]
    if device.v1_properties is not None:
        await probe_v1(device.v1_properties, steps)
    elif device.b01_q7_properties is not None:
        await probe_q7(device.b01_q7_properties, steps)
    elif device.b01_q10_properties is not None:
        await probe_q10(device.b01_q10_properties, steps)
    else:
        print("  Non e' un robot aspirapolvere gestito da questa prova.")
    return report


def verdict(report: dict[str, Any]) -> str:
    live = report["passi"].get("mappa_attuale", {})
    if live.get("esito") != "ok":
        return "Mappa non ottenuta: guarda il dettaglio in report.json."
    points = live["dati"].get("percorso", {}).get("punti", 0)
    if points:
        return f"OK: il robot restituisce il tracciato ({points} punti)."
    return "Mappa ottenuta ma senza tracciato: riprova durante o subito dopo una pulizia."


async def main(args: argparse.Namespace) -> int:
    session = None if args.login else load_session()
    email, user_data = session or await login()

    try:
        manager = await create_device_manager(UserParams(username=email, user_data=user_data))
    except RoborockException as err:
        print(f"Collegamento all'account fallito ({type(err).__name__}: {err}).")
        print("Se la sessione e' scaduta, rilancia con --login.")
        return 1

    reports = []
    try:
        devices = await manager.get_devices()
        if not devices:
            print("Nessun dispositivo supportato su questo account.")
        for device in devices:
            reports.append(await probe_device(device))
    finally:
        await manager.close()

    OUTPUT_DIR.mkdir(exist_ok=True)
    report_path = OUTPUT_DIR / "report.json"
    report_path.write_text(
        json.dumps(reports, indent=2, ensure_ascii=False, default=str), encoding="utf-8"
    )

    print("\n=== Risultato ===")
    for report in reports:
        print(f"{report['modello']} (protocollo {report['protocollo']}): {verdict(report)}")
    print(f"Report: {report_path}")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Prova in sola lettura del robot Roborock")
    parser.add_argument("--login", action="store_true", help="rifa' l'accesso con email e codice")
    # Su Windows il client MQTT richiede il loop a selector, non quello predefinito.
    sys.exit(asyncio.run(main(parser.parse_args()), loop_factory=asyncio.SelectorEventLoop))
