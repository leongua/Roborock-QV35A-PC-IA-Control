"""Copia e ripristino dell'archivio.

    python -m server.backup            crea una copia in backups/
    python -m server.backup FILE       crea la copia in FILE
    python -m server.backup --restore FILE

La copia contiene tracciati, percorsi, zone e nomi delle stanze, ma non i token di
accesso: sul nuovo sistema si rifa' l'accesso con python -m server.login.
Durante il ripristino il server deve essere spento.
"""

from __future__ import annotations

import argparse
import datetime
import pathlib
import shutil
import sqlite3
import sys

from .login import DATA_DIR

DATABASE = DATA_DIR / "roborock.db"
BACKUP_DIR = DATA_DIR.parent / "backups"


def create_backup(source: pathlib.Path, target: pathlib.Path) -> pathlib.Path:
    """Usa l'API di backup di SQLite: la copia e' coerente anche a server acceso."""
    target.parent.mkdir(parents=True, exist_ok=True)
    origin = sqlite3.connect(f"file:{source.as_posix()}?mode=ro", uri=True)
    destination = sqlite3.connect(target)
    with destination:
        origin.backup(destination)
    origin.close()
    destination.close()
    return target


def restore_backup(source: pathlib.Path, target: pathlib.Path) -> None:
    check = sqlite3.connect(f"file:{source.as_posix()}?mode=ro", uri=True)
    try:
        tables = {row[0] for row in check.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    finally:
        check.close()
    if "cleanings" not in tables:
        raise ValueError(f"{source} non e' una copia dell'archivio")
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        shutil.copy2(target, target.with_suffix(".prima-del-ripristino.db"))
    shutil.copy2(source, target)


def main() -> int:
    parser = argparse.ArgumentParser(description="Copia e ripristino dell'archivio Roborock")
    parser.add_argument("file", nargs="?", type=pathlib.Path, help="file della copia")
    parser.add_argument("--restore", action="store_true", help="ripristina dalla copia indicata")
    args = parser.parse_args()
    if args.restore:
        if args.file is None:
            parser.error("indica il file da ripristinare")
        restore_backup(args.file, DATABASE)
        print(f"Archivio ripristinato da {args.file}")
        return 0
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    target = create_backup(DATABASE, args.file or BACKUP_DIR / f"roborock-{stamp}.db")
    print(f"Copia creata: {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
