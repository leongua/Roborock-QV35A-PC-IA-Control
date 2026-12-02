# Istruzioni del progetto

Server locale per comandare un Roborock QV 35A (`roborock.vacuum.a168`, protocollo V1) da una
pagina web e archiviare i tracciati delle pulizie. Il robot ricorda solo le ultime 20 pulizie:
le precedenti restano in `data/roborock.db` finche' il server gira. Le funzioni per l'utente
sono descritte in `README.md`; per il lavoro con il robot c'e' la skill `roborock`
(`.claude/skills/roborock/SKILL.md`).

## Comandi

| Cosa | Comando |
|---|---|
| Installazione (venv + dipendenze + `.mcp.json`) | `powershell -ExecutionPolicy Bypass -File .\install.ps1` |
| Avvio automatico a ogni accesso | `install.ps1 -Autostart` / annulla con `-RemoveAutostart` |
| Accesso Roborock (una volta, o quando la sessione scade) | `.\.venv\Scripts\python.exe -m server.login` |
| Server | `.\.venv\Scripts\python.exe -m server` → http://127.0.0.1:8765 |
| Dimostrazione con robot finto (casa inventata, niente rete) | `.\.venv\Scripts\python.exe -m demo` → http://127.0.0.1:8770 |
| Prove offline | `.\.venv\Scripts\python.exe tests\run_all.py` |
| Copia dell'archivio | `.\.venv\Scripts\python.exe -m server.backup` |
| Ripristino | `.\.venv\Scripts\python.exe -m server.backup --restore backups\FILE.db` |
| Icona nella tray | `.\.venv\Scripts\pythonw.exe -m server.tray` |
| Ponte MCP (stdio, server gia' avviato) | `.\.venv\Scripts\python.exe -m server.mcp_bridge` |

## Struttura

| File | Contenuto |
|---|---|
| `server/__main__.py` | server aiohttp: rotte API, middleware, `Service` (sincronizzazione e avvisi) |
| `server/robot.py` | comunicazione con il robot: stato, comandi, modalita', mappa, impostazioni |
| `server/control.py` | validazione delle richieste, `RouteRunner` (percorsi a passi), `ManualDrive` |
| `server/archive.py` | SQLite `data/roborock.db`: pulizie, percorsi, zone, nomi stanze, eventi |
| `server/stats.py` | statistiche, mappa dei passaggi, stanze trascurate |
| `server/login.py` | sessione Roborock in `data/session.json` |
| `server/backup.py` | copia e ripristino dell'archivio |
| `server/tray.py` | icona di notifica di Windows |
| `server/mcp_bridge.py` | ponte MCP stdio verso le API del server |
| `server/static/index.html` | pagina unica, JavaScript senza librerie |
| `demo/` | robot simulato e archivio inventato per provare la pagina; da qui vengono le immagini in `docs/` (mai la casa vera) |
| `tests/` | prove offline: robot simulato, nessuna rete |

## Convenzioni

- Messaggi, docstring e commenti in italiano; identificatori in inglese.
- Costanti di configurazione in MAIUSCOLO in cima al modulo (`POLL_S`, `MAX_STEPS`, ...). I test
  le abbassano per andare veloci: non scrivere valori fissi dentro le funzioni.
- Nessuna nuova dipendenza: solo `python-roborock`, `vacuum-map-parser-roborock`, `aiohttp`,
  `pystray` (`requirements.txt`). La pagina web non usa framework.
- API in JSON. Errori come `{"error": ...}`: `ValidationError` 400, `RouteBusy` 409,
  `RoborockException`/`RobotUnavailable`/timeout/OSError 503. `POST` e `DELETE` richiedono
  `Content-Type: application/json` e un `Origin` uguale all'host.
- Un comando che muove il robot si invia solo quando lo stato e' libero: `state_code` in
  `{2, 3, 8, 100}`, `in_cleaning` e `in_returning` a zero, nessun percorso e nessuna guida
  manuale attivi.
- Le coordinate sono millimetri del robot (0-65535). Zone: 4 valori `[x1, y1, x2, y2]`, lato
  minimo 200 mm, massimo 5 per passo. Passate 1-3. Percorsi fino a 150 passi. Zone vietate,
  no-lavaggio e muri: al massimo 68 vertici in totale.
- I codici delle modalita' si leggono da `GET /api/control` (o dallo strumento `get_options`):
  non inventarli, cambiano per modello.
- `data/` non va su git: contiene l'archivio e i token di accesso.

## Prima di dire che una modifica e' finita

1. `.\.venv\Scripts\python.exe tests\run_all.py` deve stampare `ok` per ogni prova.
2. Se hai toccato `server/control.py` o `server/__main__.py`, aggiungi o aggiorna una prova
   offline in `tests/` (il robot si simula estendendo `Robot`, vedi `tests/test_control.py`).
3. Non esporre il server su internet e non usare `--host 0.0.0.0` senza motivo: non c'e'
   autenticazione.
