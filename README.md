# Roborock QV35A PC IA Control

Comanda il robot aspirapolvere **Roborock QV 35A** dal PC: da una pagina web sul tuo computer, o chiedendolo a un assistente di
intelligenza artificiale come Claude (MCP). E tiene in archivio i tracciati delle pulizie: il robot ricorda solo le ultime 20.

> **English:** local web dashboard and MCP server to control a Roborock QV 35A (`roborock.vacuum.a168`, V1 protocol) from a Windows
> PC. Rooms, zones, multi-step routes, no-go zones, manual drive, statistics and a permanent cleaning history; AI assistants can
> drive it through 16 MCP tools. Interface and docs are in Italian. Unofficial, use at your own risk.

![La pagina di controllo durante una pulizia](docs/controllo.png)

**Progetto non ufficiale**, non collegato a Roborock né approvato da Roborock, che è un marchio del suo proprietario. Muove un robot
vero in una casa: lo usi sotto la tua responsabilità.

- **Provato solo** su Roborock QV 35A (`roborock.vacuum.a168`, protocollo V1) e Windows. Altri modelli con protocollo V1 potrebbero
  funzionare in parte.
- Serve un account Roborock con il robot già configurato nell'app ufficiale.
- Tutto gira sul tuo PC: nessun server mio, nessuna raccolta di dati.

## Avvio rapido

Servono Windows, [Python 3.12 o successivo](https://www.python.org/downloads/) e [Git](https://git-scm.com/downloads/win). Da PowerShell:

```powershell
git clone https://github.com/leongua/Roborock-QV35A-PC-IA-Control.git
```

```powershell
cd Roborock-QV35A-PC-IA-Control
```

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

```powershell
.\.venv\Scripts\python.exe -m server.login
```

```powershell
.\.venv\Scripts\python.exe -m server
```

Il quarto comando chiede l'email dell'account Roborock e il codice che arriva via email. Dopo l'ultimo apri
http://127.0.0.1:8765

Per l'assistente AI: con il server acceso apri questa cartella in Claude Code e accetta il collegamento `roborock`. Poi scrivi per
esempio "quanta batteria ha il robot?", "quali stanze non pulisce da più tempo?" o "pulisci la cucina due volte". Dettagli in
[MCP](#mcp).

## Provarlo senza robot

Dopo `install.ps1` puoi aprire la pagina vera con un robot finto in una casa inventata. Non servono robot, account né internet, e
alla chiusura non resta niente:

```powershell
.\.venv\Scripts\python.exe -m demo
```

Poi apri http://127.0.0.1:8770. Le immagini di questa pagina vengono da lì: la casa non esiste.

![Statistiche e mappa dei passaggi](docs/statistiche.png)

## Cosa puoi fare

- avviare, riprendere, mettere in pausa e fermare il robot, mandarlo alla base, farlo suonare
- scegliere aspirazione, acqua e tipo di passaggio
- pulire stanze scelte, zone disegnate sulla mappa, mandarlo in un punto
- lanciare le routine configurate nell'app Roborock
- lavare il mop e svuotare la polvere dalla base
- vedere le ore residue dei materiali di consumo e lo storico dei tracciati
- salvare **percorsi**: sequenze di stanze, zone e punti eseguite una dopo l'altra
- disegnare **zone vietate, zone senza lavaggio e muri virtuali**
- guidare il robot a mano, da pulsanti o frecce della tastiera
- vedere **statistiche** per settimana e la **mappa dei passaggi** da tutti i tracciati
- ricevere **avvisi** su errori, fine pulizia, materiali da cambiare e robot irraggiungibile
- impostare **blocco bambini, luce, volume, asciugatura, svuotamento e lavaggio** della base
- scegliere **aspirazione, acqua e passaggio per ogni passo** di un percorso: a fine percorso
  le modalità tornano come prima
- **modificare, duplicare, riordinare e vedere in anteprima** i percorsi, con la durata stimata
- avviare **profili** con un tocco e usare **zone con nome** e **strisce sovrapposte**
- **rinominare le stanze** e vedere le **stanze trascurate**
- controllare **segnale Wi-Fi e storico degli stati**, anche dall'**icona vicino all'orologio**
- far **verificare a fine percorso** le passate davvero eseguite

Prima di partire un percorso controlla errori, batteria e acqua. Se durante la pulizia compare
un errore, aspetta che venga risolto (pulsante "Sblocca errore") e riprende da quel passo.

Il robot non accetta un tracciato disegnato a mano. Un percorso è quindi una sequenza
di passi: il server invia il passo, aspetta che il robot abbia finito e invia il successivo.
Un percorso parte solo se il robot è fermo e non ha una pulizia in sospeso.

### Come comporre un percorso

- **Punti:** il robot si sposta **senza pulire**. Servono per farlo passare da un luogo preciso.
- **Stanze:** pulite nell'ordine scelto, con passate e modalità del passo.
- **Zone:** rettangoli disegnati sulla mappa, fino a 5 per passo.

Stanze o zone consecutive con le stesse impostazioni vengono unite: il robot le fa di seguito
senza tornare alla base. Tra passi diversi, invece, il robot può tornare alla base
e il server aspetta che finiscano svuotamento e lavaggio.

Le **stanze trascurate** si calcolano dai tracciati archiviati: una stanza conta come pulita
se il robot ne ha percorso almeno il 40%. Il log dei comandi è in `data/server.log`.

## Installazione

Serve Python 3.12 o successivo. Da PowerShell, nella cartella del progetto:

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

Con `-Autostart` server e icona partono a ogni accesso a Windows e si riavviano se si
fermano; `-RemoveAutostart` annulla. Le prove offline si lanciano con
`.\.venv\Scripts\python.exe tests\run_all.py`.

## Copia dell'archivio

```powershell
.\.venv\Scripts\python.exe -m server.backup
.\.venv\Scripts\python.exe -m server.backup --restore backups\FILE.db
```

La copia contiene tracciati, percorsi, zone e nomi delle stanze, ma non i token di accesso.
La cartella `data/` non va su git: prima di cambiare PC copia l'archivio con questo comando.

## Accesso

Serve una volta sola, e di nuovo quando la sessione Roborock scade (la pagina mostra
l'errore). Chiede l'email dell'account e il codice che arriva via email.

```powershell
.\.venv\Scripts\python.exe -m server.login
```

## Avvio

```powershell
.\.venv\Scripts\python.exe -m server
```

Poi apri http://127.0.0.1:8765

| Opzione | Default | Significato |
|---|---|---|
| `--interval` | `15` | minuti tra le sincronizzazioni |
| `--port` | `8765` | porta della pagina web |
| `--host` | `127.0.0.1` | indirizzo di ascolto |

## API

| Richiesta | Risultato |
|---|---|
| `GET /api/status` | stato del robot e dell'ultima sincronizzazione |
| `POST /api/sync` | avvia subito una sincronizzazione |
| `GET /api/cleanings` | elenco delle pulizie in archivio |
| `GET /api/cleanings/{id}` | dati di una pulizia con i punti del tracciato |
| `GET /api/cleanings/{id}/map.png` | immagine del tracciato |
| `GET /api/live/map.png` | mappa attuale letta dal robot |
| `GET /api/live` | mappa attuale con la calibrazione delle coordinate |
| `GET /api/control` | stanze, modalità, routine e materiali di consumo |
| `POST /api/action` | `{"action": "start"}`; anche `pause`, `stop`, `dock`, `locate`, `wash`, `stop_wash`, `empty_dust`, `stop_dust` |
| `POST /api/mode` | `{"kind": "fan", "code": 102}`; `kind` anche `water` o `route` |
| `POST /api/clean/rooms` | `{"segments": [1, 5], "repeat": 1}` |
| `POST /api/clean/zones` | `{"zones": [[x1, y1, x2, y2]], "repeat": 1}` |
| `POST /api/goto` | `{"x": 25000, "y": 26000}` |
| `POST /api/routines/{id}/run` | avvia una routine dell'app |
| `GET` e `POST /api/routes` | elenca o salva i percorsi |
| `DELETE /api/routes/{id}` | elimina un percorso |
| `POST /api/routes/{id}/run` | avvia un percorso |
| `POST /api/routes/stop` | ferma il percorso e il robot |
| `POST /api/manual/start` e `/stop` | attiva o disattiva la guida manuale |
| `POST /api/manual/move` | `{"velocity": 0.2, "rotation": 0}`; velocità fino a 0,3 m/s, rotazione fino a 180 |
| `POST /api/restrictions` | `{"walls": [[x1, y1, x2, y2]], "no_go": [[8 valori]], "no_mop": []}`: elenco completo |
| `GET /api/restrictions/backup` | ultima copia salvata |
| `POST /api/restrictions/restore` | riporta sul robot l'ultima copia |
| `GET /api/stats?days=90` | statistiche; `days` può essere 30, 90, 365 o 0 per tutto |
| `GET /api/heatmap?days=90` | conteggio dei passaggi per cella |
| `GET /api/events` | ultimi avvisi |
| `GET /api/settings` | impostazioni attuali e opzioni disponibili |
| `POST /api/settings` | `{"name": "volume", "value": 50}`; anche `child_lock`, `led`, `flow_led`, `mop_dry`, `dust_mode`, `wash_mode`, `smart_wash` |
| `GET /api/features` | funzioni dichiarate dal robot |

Le richieste `POST` e `DELETE` devono avere `Content-Type: application/json`.

## MCP

`server/mcp_bridge.py` espone il robot agli assistenti compatibili con MCP, via stdio.
Il server deve essere già avviato. Il file `.mcp.json` lo registra per questo progetto:
Claude Code chiede di approvarlo alla prima sessione aperta in questa cartella.

Gli assistenti possono far muovere il robot: lascia attiva la loro richiesta di conferma prima dei comandi. Quello che leggono
(nomi delle stanze, mappa, orari delle pulizie) va al fornitore dell'assistente.

Strumenti di lettura: `get_status`, `get_options`, `get_live_map`, `list_cleanings`,
`get_statistics`, `get_neglected_rooms`, `list_routes`, `get_events`.
Strumenti di comando: `robot_action`, `clean_rooms`, `clean_zones`, `go_to_point`, `set_mode`,
`run_route`, `stop_route`, `run_routine`.

Guida manuale, zone vietate, muri e impostazioni del robot non sono esposti. Un altro indirizzo
del server si imposta con la variabile `ROBOROCK_SERVER_URL`.

## Da sapere

- **Internet:** stato e comandi usano la rete locale quando possibile, ma mappe e
  routine passano dal cloud Roborock.
- **Nessuna password:** con `--host 0.0.0.0` chiunque sulla tua rete vede la piantina
  di casa e può comandare il robot. Non esporre il server su internet.
- **Cartella `data/`:** contiene l'archivio (`roborock.db`) e i token di accesso
  (`session.json`). Fai il backup dell'archivio e non condividere i token.
- **Storico dei tracciati:** usa un comando che la libreria non implementa ufficialmente.
  Un aggiornamento del firmware potrebbe cambiarlo.
- **Zone vietate e muri:** il robot riceve sempre l'elenco completo, quindi il server
  rilegge quelli esistenti e fa una copia prima di ogni salvataggio. Il comando non è
  documentato da Roborock e non gestisce le zone tappeto: dopo il primo salvataggio
  controlla che siano ancora presenti.
- **Guida manuale:** ogni movimento dura 0,8 secondi, quindi se la pagina o la rete
  cadono il robot si ferma. Dopo 30 secondi senza comandi la guida si chiude da sola.
- **Avvisi:** il server li registra anche a pagina chiusa, ma le notifiche compaiono
  solo con la pagina aperta. Per riceverle sul telefono serve un servizio esterno.

## Licenza

[MIT](LICENSE). Usa [python-roborock](https://github.com/Python-roborock/python-roborock) e
[vacuum-map-parser-roborock](https://github.com/PiotrMachowski/Python-package-vacuum-map-parser-roborock) (Apache 2.0),
[aiohttp](https://github.com/aio-libs/aiohttp) (Apache 2.0) e [pystray](https://github.com/moses-palmer/pystray) (LGPL 3), che si
scaricano con l'installazione e non sono incluse qui.
