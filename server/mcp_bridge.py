"""Ponte MCP (stdio) verso il server locale. Si lancia con: python -m server.mcp_bridge

Il server deve essere gia' in esecuzione. Guida manuale e scrittura di zone e muri
non sono esposte: sono le operazioni meno adatte a un agente automatico.
"""

from __future__ import annotations

import base64
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

BASE_URL = os.environ.get("ROBOROCK_SERVER_URL", "http://127.0.0.1:8765").rstrip("/")
HTTP_TIMEOUT_S = 90
PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")

ACTIONS = ["start", "pause", "stop", "dock", "locate", "wash", "stop_wash", "empty_dust", "stop_dust", "dry", "stop_dry"]
ROOM_DAYS = [3, 7, 14, 30]
PERIODS = [0, 30, 90, 365]

READ = {"readOnlyHint": True, "openWorldHint": False}
WRITE = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False}


class ToolError(Exception):
    """Errore da riportare all'agente come risultato dello strumento."""


def _request(method: str, path: str, body: dict[str, Any] | None = None) -> bytes:
    data = None if method == "GET" else json.dumps(body or {}).encode("utf-8")
    headers = {} if method == "GET" else {"Content-Type": "application/json"}
    request = urllib.request.Request(BASE_URL + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_S) as response:
            return response.read()
    except urllib.error.HTTPError as err:
        detail = err.read().decode("utf-8", "replace")
        try:
            detail = json.loads(detail).get("error", detail)
        except ValueError:
            pass
        raise ToolError(f"Il server ha risposto {err.code}: {detail}") from err
    except urllib.error.URLError as err:
        raise ToolError(f"Server non raggiungibile su {BASE_URL}: {err.reason}. Avvia python -m server.") from err


def _text(method: str, path: str, body: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    return [{"type": "text", "text": _request(method, path, body).decode("utf-8")}]


def _whole(args: dict[str, Any], name: str) -> int:
    value = args.get(name)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ToolError(f"{name} deve essere un intero non negativo")
    return value


def _days(args: dict[str, Any], allowed: list[int], default: int) -> str:
    days = args.get("days", default)
    if days not in allowed or isinstance(days, bool):
        raise ToolError(f"days deve essere uno tra {allowed}")
    return urllib.parse.urlencode({"days": days})


def _live_map(_: dict[str, Any]) -> list[dict[str, Any]]:
    png = _request("GET", "/api/live/map.png")
    return [{"type": "image", "data": base64.b64encode(png).decode("ascii"), "mimeType": "image/png"}]


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    schema: dict[str, Any]
    annotations: dict[str, Any]
    run: Callable[[dict[str, Any]], list[dict[str, Any]]]


def _object(properties: dict[str, Any] | None = None, required: list[str] | None = None) -> dict[str, Any]:
    return {"type": "object", "properties": properties or {}, "required": required or [], "additionalProperties": False}


INT = {"type": "integer", "minimum": 0}
REPEAT = {"type": "integer", "minimum": 1, "maximum": 3, "default": 1, "description": "Numero di passate"}

TOOLS = [
    Tool("get_status", "Stato del robot: attivita', batteria, modalita', errori, percorso in corso.", _object(), READ,
         lambda a: _text("GET", "/api/status")),
    Tool("get_options", "Stanze con id e nome, modalita' disponibili con i codici, routine e ore residue dei materiali.", _object(), READ,
         lambda a: _text("GET", "/api/control")),
    Tool("get_live_map", "Immagine della mappa attuale con la posizione del robot.", _object(), READ, _live_map),
    Tool("list_cleanings", "Pulizie archiviate: data, durata, area e numero di punti del tracciato.", _object(), READ,
         lambda a: _text("GET", "/api/cleanings")),
    Tool("get_statistics", "Totali e dati per settimana. days: 30, 90, 365 oppure 0 per tutto.",
         _object({"days": {"type": "integer", "enum": PERIODS, "default": 90}}), READ,
         lambda a: _text("GET", "/api/stats?" + _days(a, PERIODS, 90))),
    Tool("get_neglected_rooms", "Stanze non pulite da almeno days giorni, calcolate dai tracciati archiviati.",
         _object({"days": {"type": "integer", "enum": ROOM_DAYS, "default": 7}}), READ,
         lambda a: _text("GET", "/api/neglected?" + _days(a, ROOM_DAYS, 7))),
    Tool("list_routes", "Percorsi salvati con i relativi passi.", _object(), READ,
         lambda a: _text("GET", "/api/routes")),
    Tool("get_events", "Ultimi avvisi: errori, fine pulizia, materiali da sostituire.", _object(), READ,
         lambda a: _text("GET", "/api/events")),
    Tool("robot_action", "Comando diretto al robot o alla base. Il robot si muove davvero con start e dock.",
         _object({"action": {"type": "string", "enum": ACTIONS}}, ["action"]), WRITE,
         lambda a: _text("POST", "/api/action", {"action": a.get("action")})),
    Tool("clean_rooms", "Avvia la pulizia di stanze indicate per id (vedi get_options).",
         _object({"segments": {"type": "array", "items": INT, "minItems": 1}, "repeat": REPEAT}, ["segments"]), WRITE,
         lambda a: _text("POST", "/api/clean/rooms", {"segments": a.get("segments"), "repeat": a.get("repeat", 1)})),
    Tool("clean_zones", "Avvia la pulizia di fino a 5 rettangoli [x1, y1, x2, y2] in millimetri, coordinate del robot.",
         _object({"zones": {"type": "array", "minItems": 1, "maxItems": 5, "items": {"type": "array", "items": INT, "minItems": 4, "maxItems": 4}}, "repeat": REPEAT}, ["zones"]), WRITE,
         lambda a: _text("POST", "/api/clean/zones", {"zones": a.get("zones"), "repeat": a.get("repeat", 1)})),
    Tool("go_to_point", "Sposta il robot in un punto, in millimetri. Si muove senza pulire.",
         _object({"x": INT, "y": INT}, ["x", "y"]), WRITE,
         lambda a: _text("POST", "/api/goto", {"x": a.get("x"), "y": a.get("y")})),
    Tool("set_mode", "Cambia aspirazione (fan), acqua (water) o passaggio (route) con un codice preso da get_options. La modifica resta salvata nel robot.",
         _object({"kind": {"type": "string", "enum": ["fan", "water", "route"]}, "code": INT}, ["kind", "code"]), WRITE,
         lambda a: _text("POST", "/api/mode", {"kind": a.get("kind"), "code": a.get("code")})),
    Tool("run_route", "Avvia un percorso salvato per id (vedi list_routes).",
         _object({"id": INT}, ["id"]), WRITE,
         lambda a: _text("POST", f"/api/routes/{_whole(a, 'id')}/run")),
    Tool("stop_route", "Ferma il percorso in corso e il robot.", _object(), WRITE,
         lambda a: _text("POST", "/api/routes/stop")),
    Tool("run_routine", "Avvia una routine dell'app per id (vedi get_options).",
         _object({"id": INT}, ["id"]), WRITE,
         lambda a: _text("POST", f"/api/routines/{_whole(a, 'id')}/run")),
]
TOOLS_BY_NAME = {tool.name: tool for tool in TOOLS}


def handle(message: dict[str, Any]) -> dict[str, Any] | None:
    """Risponde a un messaggio JSON-RPC. Le notifiche non hanno risposta."""
    method = message.get("method")
    if "id" not in message:
        return None
    request_id = message["id"]

    def result(value: dict[str, Any]) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": request_id, "result": value}

    def error(code: int, text: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": text}}

    params = message.get("params") or {}
    if method == "initialize":
        requested = params.get("protocolVersion")
        version = requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
        return result(
            {
                "protocolVersion": version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "roborock", "version": "1.0.0"},
                "instructions": "Controlla un robot aspirapolvere reale in una casa. Prima di muoverlo leggi get_status.",
            }
        )
    if method == "ping":
        return result({})
    if method == "tools/list":
        return result(
            {
                "tools": [
                    {"name": t.name, "description": t.description, "inputSchema": t.schema, "annotations": t.annotations}
                    for t in TOOLS
                ]
            }
        )
    if method == "tools/call":
        tool = TOOLS_BY_NAME.get(params.get("name"))
        if tool is None:
            return error(-32602, f"Strumento sconosciuto: {params.get('name')}")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            return error(-32602, "arguments deve essere un oggetto")
        try:
            return result({"content": tool.run(arguments)})
        except ToolError as err:
            return result({"content": [{"type": "text", "text": str(err)}], "isError": True})
    return error(-32601, f"Metodo non supportato: {method}")


def main() -> None:
    sys.stdin.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    sys.stdout.reconfigure(encoding="utf-8", newline="\n")  # type: ignore[union-attr]
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            message = json.loads(line)
        except ValueError:
            response: dict[str, Any] | None = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "JSON non valido"}}
        else:
            response = handle(message) if isinstance(message, dict) else {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Richiesta non valida"}}
        if response is not None:
            print(json.dumps(response, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
