---
name: roborock
description: Comanda e interroga un Roborock QV 35A reale tramite il server locale (strumenti MCP roborock oppure HTTP su http://127.0.0.1:8765). Usala per stato, batteria ed errori, mappa, pulizie archiviate, statistiche, stanze trascurate, percorsi, routine e comandi come avvio, pausa, stop, ritorno alla base, lavaggio del mop e svuotamento della polvere. Contiene unita' di misura, limiti del robot, ordine sicuro dei comandi e diagnostica quando il robot non risponde.
metadata:
  project: controllo-roborock
  robot: roborock.vacuum.a168
---

# Lavorare con il robot

Il robot e' vero e si muove in una casa. Il server (`python -m server`) parla con lui e tiene
l'archivio dei tracciati; il ponte MCP (`server/mcp_bridge.py`) inoltra le stesse chiamate via
stdio. Senza server avviato ogni strumento risponde "Server non raggiungibile".

## Ordine sicuro

1. `get_status` — `connected`, `local`, `battery`, `state`, `state_code`, `error`,
   `in_cleaning`, `in_returning`, `route_active`, `manual_active`.
2. `get_options` — stanze con `id` e nome, codici di aspirazione/acqua/passaggio, routine,
   ore residue dei materiali.
3. Il comando. Un comando alla volta, e solo se lo stato e' libero.

Lo stato e' libero quando `state_code` vale 2, 3, 8 o 100 (base scollegata, fermo, in carica,
carica completa) **e** `in_cleaning` = `in_returning` = 0 **e** `route_active` e
`manual_active` sono falsi. Se `error` non e' nullo il robot aspetta: si risolve la causa
(spazzole, contenitore, sensori) e poi si sblocca con `POST /api/action`
`{"action": "resolve_error"}`, che l'MCP non espone.

## Strumenti MCP

Lettura: `get_status`, `get_options`, `get_live_map` (PNG), `list_cleanings`,
`get_statistics` (`days`: 30, 90, 365, 0 = tutto), `get_neglected_rooms` (`days`: 3, 7, 14, 30),
`list_routes`, `get_events`.

Comando: `robot_action` (`start`, `pause`, `stop`, `dock`, `locate`, `wash`, `stop_wash`,
`empty_dust`, `stop_dust`, `dry`, `stop_dry`), `clean_rooms` (`segments` = id delle stanze,
`repeat` 1-3), `clean_zones` (`zones` = fino a 5 rettangoli), `go_to_point`, `set_mode`,
`run_route`, `stop_route`, `run_routine`.

`stop`, `dock` e `stop_route` interrompono anche un percorso in corso: non sono una pausa.

## Unita' e limiti

- Coordinate in millimetri del robot, 0-65535. Origine e orientamento si vedono su
  `get_live_map`; per il centro di una stanza conviene partire da una zona disegnata a mano.
- Zone: `[x1, y1, x2, y2]`, lato minimo 200 mm, massimo 5 per comando, passate 1-3.
- Percorsi: nome fino a 60 caratteri, massimo 150 passi, `return_to_dock` (default vero).
- Zone vietate, no-lavaggio e muri: al massimo 68 vertici in totale.
- Batteria minima 20% (`MIN_BATTERY`): un percorso non parte sotto questa soglia.
- I codici delle modalita' vanno presi da `get_options`: `fan` 105 = spento,
  `water` 200 = spento. Se il codice scelto appartiene al gruppo Automatico o
  Personalizzato il server imposta insieme tutti e tre i valori.
- La mappa e le routine passano dal cloud Roborock: senza internet lo stato funziona in rete
  locale ma mappa e routine no.

## API HTTP (quello che l'MCP non espone)

| Richiesta | Uso |
|---|---|
| `GET /api/live` | mappa + calibrazione coordinate |
| `POST /api/sync` | sincronizzazione immediata dell'archivio |
| `GET /api/cleanings/{id}` e `/map.png` | tracciato e immagine di una pulizia |
| `GET /api/stats`, `/api/heatmap` | statistiche e mappa dei passaggi |
| `GET`/`POST /api/settings` | `volume`, `child_lock`, `led`, `flow_led`, `mop_dry`, `dust_mode`, `wash_mode`, `smart_wash` |
| `GET /api/features` | funzioni dichiarate dal robot |
| `POST /api/manual/start`, `/move`, `/stop` | guida manuale: velocita' fino a 0,3 m/s, rotazione fino a 180, si chiude dopo 30 s senza comandi |
| `GET`/`POST /api/restrictions` | elenco completo di muri, zone vietate e no-lavaggio |
| `/api/restrictions/backup` e `/restore` | copia e ripristino delle restrizioni |
| `GET`/`POST /api/routes`, `/{id}/preview`, `/{id}/duplicate` | percorsi salvati, anteprima con durata |
| `POST /api/profiles/seed`, `/api/zones`, `/api/strips`, `/api/rooms/{id}/name` | profili, zone con nome, strisce sovrapposte, nomi delle stanze |

`POST` e `DELETE` richiedono `Content-Type: application/json`. Errori: 400 dati non validi,
409 robot occupato, 503 robot non raggiungibile.

## Quando il robot non risponde

- `connected: false` + `last_error: "RoborockException: Command timed out"`: robot spento o
  fuori dalla rete Wi-Fi. Non e' un guasto del server, che riprova da solo.
- `last_sync` fermo da giorni con `connected: false`: controlla alimentazione della base.
- Sessione Roborock scaduta (errore di accesso nella pagina): `.\.venv\Scripts\python.exe -m server.login`.
- Server fermo: `.\.venv\Scripts\python.exe -m server`, poi http://127.0.0.1:8765.
- Log: `data/server.log`. Archivio: `data/roborock.db` (copia con `python -m server.backup`).

## Da non fare

- Inventare codici di modalita', id di stanze o routine: si leggono da `get_options`.
- Avviare pulizie o spostamenti mentre un percorso o la guida manuale sono attivi.
- Toccare `data/` a mano, committare token, esporre il server su internet o con `--host 0.0.0.0`.
- Modificare il codice senza rilanciare `.\.venv\Scripts\python.exe tests\run_all.py`.
