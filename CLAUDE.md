# Olive MCP: note per lo sviluppo

Server MCP in Python che monta video modificando i file `.ove` di Olive 0.2. Uso e installazione sono
nel [README](README.md). Rispondi in italiano; codice, commenti e testi degli strumenti in inglese.

## Comandi

- `uv sync` installa, `uv run pytest` esegue i test (servono `ffmpeg` e `ffprobe` nel PATH, non Olive).
- I client caricano il server all'avvio: dopo una modifica al codice serve una sessione nuova.

## Moduli (`src/olive_mcp`)

- `server.py`: gli strumenti MCP. Gli argomenti sconosciuti devono dare errore, non essere ignorati.
- `model.py`: lettura e scrittura del progetto. `catalog.py`: nodi ed effetti di Olive con i default.
- `timeline.py`: operazioni di montaggio. `text.py`: titoli. `media.py`: analisi dei file con FFmpeg.
- `render.py`: compositore ed export propri, più `OliveExport` per un Olive con la patch.
- `app.py`: trova e avvia Olive. `__main__.py`: riga di comando, stdio e HTTP.

## Cose scoperte su Olive (non ovvie)

- Un `.ove` compresso è `OVEC` + lunghezza in 4 byte big endian + XML zlib. Olive non ha API esterne
  e non rilegge un file cambiato su disco. Dopo un salvataggio da Olive gli id cambiano.
- Lo spazio colore predefinito di filmati, colori ed export è "Rec.709 OETF", non sRGB.
- I tipi di traccia sono `V`, `A`, `S`.
- Non esiste una versione audio di "Dip To Color": per l'audio si usa una dissolvenza incrociata.
- Velocità e inversione dell'audio vengono ignorate dentro le transizioni (difetto di Olive).
- Olive salva `vertical_in` dell'effetto wave come `true`/`false`, benché sia un combo.
- Su Windows il client MCP Python chiude i processi figli insieme al server (job object). Per questo
  Olive viene avviato tramite WMI: con un avvio diretto si perderebbe il lavoro non salvato.

## Patch di Olive

`olive-patch/headless-export.patch` si applica al commit `7e0e94a` di Olive. Deve restare con fine riga
LF (vedi `.gitattributes`). Compilata e provata solo su Ubuntu 24.04.

## Stato

Verificato: i test su Windows, i progetti aperti e risalvati dall'Olive ufficiale per Windows, il
confronto dei fotogrammi con l'export di Olive, un montaggio reale fatto via MCP.

Da verificare o fare:

- uso da Claude Desktop, Antigravity e ChatGPT;
- riproduzione e modifica a mano dei progetti nella finestra di Olive;
- compilazione della patch su Windows.
