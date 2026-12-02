"""Accesso all'account Roborock. Si lancia una volta con: python -m server.login"""

from __future__ import annotations

import asyncio
import json
import pathlib

from roborock.data import UserData
from roborock.web_api import RoborockApiClient

DATA_DIR = pathlib.Path(__file__).resolve().parent.parent / "data"
SESSION_FILE = DATA_DIR / "session.json"


def load_session() -> tuple[str, UserData] | None:
    if not SESSION_FILE.exists():
        return None
    data = json.loads(SESSION_FILE.read_text(encoding="utf-8"))
    return data["email"], UserData.from_dict(data["user_data"])


def save_session(email: str, user_data: UserData) -> None:
    DATA_DIR.mkdir(exist_ok=True)
    SESSION_FILE.write_text(
        json.dumps({"email": email, "user_data": user_data.as_dict()}, indent=2),
        encoding="utf-8",
    )


async def login() -> None:
    email = input("Email dell'account Roborock: ").strip()
    client = RoborockApiClient(email)
    await client.request_code()
    code = input("Codice ricevuto via email: ").strip()
    save_session(email, await client.code_login(code))
    print(f"Accesso riuscito. Sessione salvata in {SESSION_FILE}")


if __name__ == "__main__":
    asyncio.run(login())
