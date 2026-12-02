"""Prova del ponte MCP come processo vero: i comandi vanno a un server finto, le letture a quello reale."""
import json
import os
import subprocess
import pathlib
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

PY = sys.executable
CWD = str(pathlib.Path(__file__).resolve().parent.parent)
calls = []


class Stub(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, payload):
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        calls.append((self.path, body, self.headers["Content-Type"]))
        if self.path == "/api/goto":
            return self._send(409, {"error": "occupato"})
        self._send(200, {"ok": True})

    def do_GET(self):
        calls.append((self.path, None, None))
        self._send(200, {"ok": "get"})


server = HTTPServer(("127.0.0.1", 18771), Stub)
threading.Thread(target=server.serve_forever, daemon=True).start()


class Bridge:
    def __init__(self, url):
        env = dict(os.environ, ROBOROCK_SERVER_URL=url, PYTHONIOENCODING="utf-8")
        self.p = subprocess.Popen([PY, "-m", "server.mcp_bridge"], cwd=CWD, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", bufsize=1)
        self.n = 0

    def raw(self, text):
        self.p.stdin.write(text + "\n")
        self.p.stdin.flush()
        return json.loads(self.p.stdout.readline())

    def call(self, method, params=None):
        self.n += 1
        return self.raw(json.dumps({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params or {}}))

    def tool(self, name, args=None):
        return self.call("tools/call", {"name": name, "arguments": args or {}})["result"]

    def close(self):
        self.p.stdin.close()
        self.p.wait(10)


b = Bridge("http://127.0.0.1:18771")
init = b.call("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}})["result"]
assert init["protocolVersion"] == "2025-06-18" and init["serverInfo"]["name"] == "roborock" and "tools" in init["capabilities"]
assert b.call("initialize", {"protocolVersion": "1999-01-01"})["result"]["protocolVersion"] == "2025-06-18"
b.p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
b.p.stdin.flush()
assert b.call("ping")["result"] == {}
tools = b.call("tools/list")["result"]["tools"]
names = {t["name"] for t in tools}
assert len(tools) == 16 and {"get_status", "clean_rooms", "run_route", "stop_route"} <= names, names
assert not names & {"manual_move", "save_restrictions", "set_setting"}
for t in tools:
    assert t["inputSchema"]["type"] == "object" and t["description"] and "readOnlyHint" in t["annotations"]
reads = {t["name"] for t in tools if t["annotations"]["readOnlyHint"]}
assert reads == {"get_status", "get_options", "get_live_map", "list_cleanings", "get_statistics", "get_neglected_rooms", "list_routes", "get_events"}, reads
print("protocollo ok")

cases = [
    ("robot_action", {"action": "pause"}, "/api/action", {"action": "pause"}),
    ("clean_rooms", {"segments": [4], "repeat": 3}, "/api/clean/rooms", {"segments": [4], "repeat": 3}),
    ("clean_rooms", {"segments": [4]}, "/api/clean/rooms", {"segments": [4], "repeat": 1}),
    ("clean_zones", {"zones": [[1, 2, 3, 4]]}, "/api/clean/zones", {"zones": [[1, 2, 3, 4]], "repeat": 1}),
    ("set_mode", {"kind": "route", "code": 303}, "/api/mode", {"kind": "route", "code": 303}),
    ("run_route", {"id": 5}, "/api/routes/5/run", {}),
    ("stop_route", {}, "/api/routes/stop", {}),
    ("run_routine", {"id": 77}, "/api/routines/77/run", {}),
]
for name, args, path, body in cases:
    calls.clear()
    out = b.tool(name, args)
    assert "isError" not in out and calls == [(path, body, "application/json")], (name, calls, out)
print("comandi ok")

# L'errore del server diventa un risultato leggibile, non un guasto del protocollo
out = b.tool("go_to_point", {"x": 1, "y": 2})
assert out["isError"] is True and "409" in out["content"][0]["text"] and "occupato" in out["content"][0]["text"], out

# Argomenti che potrebbero alterare l'indirizzo della richiesta
calls.clear()
for bad in ({"id": "5/../../x"}, {"id": True}, {"id": -1}, {}):
    out = b.tool("run_route", bad)
    assert out["isError"] is True, bad
assert calls == [], calls
for bad in ({"days": 5}, {"days": "7&x=1"}, {"days": True}):
    assert b.tool("get_neglected_rooms", bad)["isError"] is True, bad
assert calls == [], calls
out = b.tool("get_statistics", {"days": 30})
assert calls == [("/api/stats?days=30", None, None)], calls
print("validazione ok")

assert b.call("tools/call", {"name": "reset_map"})["error"]["code"] == -32602
assert b.call("tools/nope")["error"]["code"] == -32601
assert b.raw("{non json")["error"]["code"] == -32700
assert b.raw("[1]")["error"]["code"] == -32600
print("errori di protocollo ok")
b.close()

# Server spento
b = Bridge("http://127.0.0.1:18799")
out = b.tool("get_status")
assert out["isError"] is True and "non raggiungibile" in out["content"][0]["text"], out
b.close()
print("server spento ok")

print("TUTTO OK")
