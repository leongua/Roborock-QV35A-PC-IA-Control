"""Icona vicino all'orologio di Windows: stato del robot e comandi rapidi.

Si lancia con: pythonw -m server.tray (il server deve essere acceso).
"""

from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.request
import webbrowser
from typing import Any

BASE_URL = os.environ.get("ROBOROCK_SERVER_URL", "http://127.0.0.1:8765").rstrip("/")
POLL_S = 10
BUSY_STATES = {"cleaning", "segment_cleaning", "zoned_cleaning", "going_to_target", "returning_home", "docking"}
COLORS = {"off": (140, 140, 140), "ok": (28, 124, 74), "busy": (42, 120, 214), "error": (208, 59, 59)}


def fetch_status() -> dict[str, Any] | None:
    try:
        with urllib.request.urlopen(BASE_URL + "/api/status", timeout=8) as response:
            return json.load(response)
    except (OSError, ValueError):
        return None


def send_action(action: str) -> str | None:
    """Restituisce il messaggio d'errore, oppure None se il comando e' partito."""
    data = json.dumps({"action": action}).encode("utf-8")
    request = urllib.request.Request(BASE_URL + "/api/action", data=data, headers={"Content-Type": "application/json"}, method="POST")
    try:
        urllib.request.urlopen(request, timeout=30).close()
    except urllib.error.HTTPError as err:
        try:
            return str(json.load(err).get("error"))
        except ValueError:
            return f"Errore {err.code}"
    except OSError as err:
        return str(err)
    return None


def describe(status: dict[str, Any] | None) -> tuple[str, str]:
    """Colore dell'icona e testo del suggerimento (massimo 127 caratteri su Windows)."""
    if status is None:
        return "off", "Roborock: server spento"
    if status.get("error"):
        return "error", f"Roborock: errore {status['error']}"[:127]
    if not status.get("connected"):
        return "off", "Roborock: robot non connesso"
    color = "busy" if status.get("state") in BUSY_STATES else "ok"
    return color, f"Roborock: {status.get('state')} - batteria {status.get('battery')}%"[:127]


def _image(color: str) -> Any:
    from PIL import Image, ImageDraw

    image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.ellipse((4, 4, 60, 60), fill=COLORS[color])
    draw.ellipse((22, 22, 42, 42), fill=(255, 255, 255))
    return image


def main() -> None:
    import pystray

    stop = threading.Event()

    def action(name: str) -> Any:
        def run(icon: Any, _: Any) -> None:
            if error := send_action(name):
                icon.notify(error[:250], "Roborock")

        return run

    def leave(icon: Any, _: Any) -> None:
        stop.set()
        icon.stop()

    menu = pystray.Menu(
        pystray.MenuItem("Apri", lambda *_: webbrowser.open(BASE_URL), default=True),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Avvia o riprendi", action("start")),
        pystray.MenuItem("Pausa", action("pause")),
        pystray.MenuItem("Stop", action("stop")),
        pystray.MenuItem("Torna alla base", action("dock")),
        pystray.MenuItem("Trova robot", action("locate")),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Esci dall'icona", leave),
    )
    icon = pystray.Icon("roborock", _image("off"), "Roborock", menu)

    def refresh(tray: Any) -> None:
        tray.visible = True
        current = None
        while not stop.is_set():
            color, title = describe(fetch_status())
            if color != current:
                tray.icon = _image(color)
                current = color
            tray.title = title
            stop.wait(POLL_S)

    icon.run(setup=refresh)


if __name__ == "__main__":
    main()
