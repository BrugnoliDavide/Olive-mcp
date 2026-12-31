# Olive MCP

Server MCP che permette a Claude, Google Antigravity e ChatGPT di montare video in
[Olive](https://github.com/olive-editor/olive) 0.2: importare, tagliare, aggiungere titoli,
transizioni, effetti e musica, guardare il risultato ed esportarlo.

Olive non ha un'interfaccia per i programmi esterni, quindi il server lavora sul file di progetto
`.ove`. Clip, titoli ed effetti sono quelli nativi di Olive e restano modificabili a mano.

## Requisiti

- [uv](https://docs.astral.sh/uv/) e FFmpeg (`ffmpeg` e `ffprobe` nel PATH)
- Olive 0.2 nightly per aprire i progetti: [download](https://github.com/olive-editor/olive/releases/tag/0.2.0-nightly).
  Il server lo trova da solo in `C:\Program Files\Olive` o `%LOCALAPPDATA%\Programs\Olive`; per altre
  cartelle usa `OLIVE_PATH`. Senza Olive il montaggio, le anteprime e l'export funzionano lo stesso.

Installazione:

```powershell
git clone https://github.com/BrugnoliDavide/Olive-mcp.git
cd Olive-mcp
uv sync
```

Il programma da indicare nei client è `.venv\Scripts\olive-mcp.exe` dentro questa cartella, con il
percorso completo. Negli esempi sotto sostituisci `C:\percorso\Olive-mcp` e `C:\Users\NOME`.

## Collegare i client

`--root` limita il server alle cartelle indicate (si può ripetere). Senza `--root` può leggere e
scrivere ovunque possa farlo il tuo utente.

### Claude Code

```powershell
claude mcp add olive --scope user -- C:\percorso\Olive-mcp\.venv\Scripts\olive-mcp.exe --root C:\Users\NOME\Videos
```

### Claude Desktop

Impostazioni → Sviluppatore → Modifica configurazione, poi riavvia Claude:

```json
{
  "mcpServers": {
    "olive": {
      "command": "C:\\percorso\\Olive-mcp\\.venv\\Scripts\\olive-mcp.exe",
      "args": ["--root", "C:\\Users\\NOME\\Videos"]
    }
  }
}
```

Se il file contiene già altri server, aggiungi solo la voce `"olive"`.

### Antigravity

Pannello agente → `…` → MCP Servers → Manage MCP Servers → View raw config. Il contenuto è lo stesso
di Claude Desktop.

### ChatGPT

ChatGPT raggiunge solo server HTTPS pubblici, quindi serve un tunnel (per esempio Cloudflare Tunnel
o Tailscale Funnel) verso il PC, che deve restare acceso.

1. Avvia il server, con il nome host del tuo tunnel:

   ```powershell
   .\.venv\Scripts\olive-mcp.exe --http --root C:\Users\NOME\Videos --public-host NOME-DEL-TUNNEL
   ```

2. Punta il tunnel a `http://127.0.0.1:8765`.
3. In ChatGPT attiva la modalità sviluppatore, crea un connettore con l'indirizzo stampato dal server
   (`https://NOME-DEL-TUNNEL/<chiave>/mcp`) e scegli "nessuna autenticazione".

**Attenzione:** chi conosce quell'indirizzo può leggere e scrivere nelle cartelle `--root`. Non
condividerlo, indica solo le cartelle dei video e chiudi il server quando non serve. Per cambiare
chiave cancella `C:\Users\NOME\.olive-mcp\http-token`. Gli strumenti di modifica in ChatGPT
dipendono dal tipo di abbonamento.

## Cosa chiedere

> Guarda i video in C:\Users\NOME\Videos\vacanza, scegli i momenti migliori e monta un video di un
> minuto con dissolvenze, un titolo iniziale e musica.mp3 in sottofondo. Poi aprilo in Olive.

> Togli le pause da intervista.mp4 e aggiungi i sottotitoli da intervista.srt.

| Area | Strumenti |
|---|---|
| Materiale | `list_media` `probe_media` `view_media` `detect_scenes` `detect_silence` |
| Progetto | `create_project` `get_project` `get_timeline` `import_media` `add_sequence` `set_track` |
| Montaggio | `assemble` `add_clip` `split_clip` `trim_clip` `move_clip` `delete_clips` `delete_range` `set_clip` |
| Transizioni e titoli | `add_transition` `remove_transition` `add_text` `edit_text` `add_shape` `add_subtitles` |
| Effetti | `list_effects` `add_effect` `set_effect` `remove_effect` `animate` |
| Risultato | `view_timeline` `export_video` `export_status` `open_in_olive` |
| Altro | `get_status` `add_marker` `set_work_area` `undo` `redo` |

## Esportare da riga di comando

### Con il motore del server

Funziona subito, anche senza Olive:

```powershell
.\.venv\Scripts\olive-mcp.exe export progetto.ove video.mp4 --quality high
```

Formati: mp4, mov (ProRes), webm, wav, mp3. Tutte le opzioni con `olive-mcp export --help`.

### Con Olive stesso

`olive-editor -x` esiste ma nella versione ufficiale non esporta nulla.
[olive-patch/headless-export.patch](olive-patch/headless-export.patch) completa quella funzione nel
codice di Olive (commit `7e0e94a`):

```
olive-editor -x progetto.ove -o video.mp4 --crf 18 --range-in 0 --range-out 30
```

Altre opzioni: `--sequence`, `--preset` (preset salvati dalla finestra di export), `--vcodec`,
`--size 1280x720`, `--workarea`, `--overwrite`. Il codice di uscita è 0 se l'export riesce e
l'avanzamento esce come `progress 42%`.

> **Stato:** compilata e provata su Ubuntu 24.04 (Qt 5.15, FFmpeg 6.1) con export mp4, mov, webm e
> mp3. Su Windows non è stata compilata: la versione ufficiale scaricabile non contiene la patch.

Per compilarla su Ubuntu 24.04:

```
sudo apt install --no-install-recommends git g++ cmake ninja-build qtbase5-dev qtbase5-private-dev \
  qttools5-dev qttools5-dev-tools libqt5opengl5-dev libqt5x11extras5-dev libopencolorio-dev \
  libopenimageio-dev openimageio-tools libopenexr-dev libavcodec-dev libavformat-dev \
  libavfilter-dev libswscale-dev libswresample-dev portaudio19-dev libgl-dev
git clone https://github.com/olive-editor/olive.git
cd olive
git checkout 7e0e94a
git submodule update --init
git apply percorso/headless-export.patch
cmake -S . -B build -G Ninja -DCMAKE_BUILD_TYPE=Release
ninja -C build
```

Il programma è `build/app/olive-editor`. Su una macchina senza schermo va avviato con `xvfb-run -a`.
I sottotitoli della traccia escono in un file `.srt` accanto al video.

Il server riconosce da solo una versione di Olive con questa funzione (variabile `OLIVE_PATH` se non
è installata nella cartella standard) e la usa per `export_video`; altrimenti usa il proprio motore.

## Limiti

- Olive non si accorge delle modifiche al file: dopo un intervento dell'assistente il progetto va
  riaperto (`open_in_olive` con `reload`). Salva in Olive **prima** di chiedere altre modifiche.
- Anteprime ed export del server imitano Olive e gli assomigliano molto (confronto fatto fotogramma
  per fotogramma con l'export di Olive), ma alcuni effetti, segnalati da `list_effects`, si vedono
  solo in Olive. I colori valgono per i progetti con lo spazio colore predefinito (Rec.709).
- Olive ignora velocità e inversione dell'audio dentro le transizioni: con clip accelerate o al
  contrario l'audio lì è sbagliato. Il server lo segnala.
- L'export del server è più lento del tempo reale nei tratti con molti livelli o dissolvenze.
  Si interrompe se il client viene chiuso.
- Ogni modifica salva una copia in `.olive-mcp`, accanto al progetto (ultime 50), usata da `undo`.

## Variabili d'ambiente

| Nome | Uso |
|---|---|
| `OLIVE_PATH` | percorso di `olive-editor.exe` |
| `OLIVE_MCP_FFMPEG`, `OLIVE_MCP_FFPROBE` | percorsi di FFmpeg |
| `OLIVE_MCP_ROOTS` | cartelle consentite, come `--root` |

## Test

```powershell
uv run pytest
```

## Licenza

[GPL-3.0](LICENSE). La patch in `olive-patch` deriva dal codice di Olive, distribuito anch'esso con la GPL-3.0.
