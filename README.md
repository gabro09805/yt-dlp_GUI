# yt-dlp Web GUI (Docker)

Interfaccia web per [yt-dlp](https://github.com/yt-dlp/yt-dlp), da usare da qualsiasi PC, anche dietro un reverse proxy.

- Alla build installa l'**ultima versione** di yt-dlp. Se `AUTO_UPDATE=true`, la aggiorna anche **a ogni avvio** del container.
- Il pulsante **"Aggiorna yt-dlp"** nella GUI la aggiorna subito, senza riavviare (canale stabile o nightly).
- Con **PUID / PGID** scegli l'utente che scrive i file, così hanno i permessi giusti (es. 1000:1000).
- Include ffmpeg (per unire video e audio e convertire in mp3) e deno (il runtime JS che yt-dlp richiede per YouTube).
- Coda dei download con avanzamento in tempo reale, log, annulla/riprova, preset (MP4, 1080p, 720p, MP3, M4A, Opus, formato personalizzato), playlist, metadati, copertina e sottotitoli. Le spunte **Scarica intera playlist**, **Metadati**, **Copertina** e **Sottotitoli** (e **Metadati** della pagina JAV) sono disattivate su un'installazione nuova; la scelta viene salvata sul server appena la cambi (`/config/settings.json`), quindi resta uguale dopo un refresh, su qualsiasi browser e dopo il riavvio del container.
- **Annulla** interrompe il download ma lascia i file parziali (`.part`, copertina…), così **Riprova** riparte da dove si era fermato (il pulsante compare solo sui download annullati o falliti, non su quelli completati). **Rimuovi** su un download annullato o fallito elimina anche quei file parziali. I file completati non vengono mai toccati.
- Il pulsante **Anteprima** mostra cosa verrà scaricato prima di scaricare: titolo, durata, formato scelto, dimensione stimata e nome del file finale, oppure l'elenco dei video di una playlist o di un canale. È una simulazione e non scarica niente. Funziona con al massimo 10 URL alla volta.
- I file finiti si scaricano anche dal browser.
- Nella barra laterale ci sono cinque pagine:
  - **Download**: nuovo download, anteprima, coda e cronologia (vengono tenuti gli ultimi `HISTORY_LIMIT` download, 300 di default). Nelle **Opzioni avanzate** puoi impostare, solo per quel download, una sottocartella, un template del nome file (`-o`) e argomenti extra di yt-dlp. Se la sottocartella è vuota si usa quella predefinita delle Impostazioni, mentre `/` salva direttamente nella cartella download principale.
  - **JAV**: download dalle pagine video di jav.guru. Incolli uno o più link, premi **Cerca server** e per ogni video scegli da quale server di streaming scaricare (SB, VO, DD…, con il nome dell'host), oppure **Automatico** per usare il primo che funziona. I server sono ordinati secondo una classifica, mostrata in una legenda sopra i risultati: 🥇 **DD** (file originale, qualità migliore e veloce), 🥈 **VI** (1080p più compresso, veloce), 🥉 **SB** (1080p migliore di VI ma lento), 4️⃣ **JK** (MaxStream, solo 720p, veloce), 5️⃣ **LU** (LuluStream, solo 720p più compresso, veloce), 6️⃣ **VO** (spesso solo 480p, video e audio separati riuniti in automatico). **Automatico** e il passaggio al server successivo seguono lo stesso ordine. Il server scelto viene ricordato come preferito. Si usano solo i pulsanti di streaming della pagina: i link di download come K2S o Rapidgator sono sempre ignorati. Se nella cartella di destinazione c'è già un file con lo stesso titolo (anche parziale), oppure un altro download in corso usa lo stesso nome, il nuovo file viene salvato come "Titolo (1)", "Titolo (2)"… **Riprova** mantiene il nome scelto la prima volta e riprende dal file parziale. Se è attiva l'opzione "prova automaticamente gli altri", quando un server non risponde, o yt-dlp fallisce prima di aver scritto qualsiasi file (es. errore 403), il download passa da solo al server successivo. I download finiscono nella stessa coda della pagina Download, con il titolo e la copertina presi da jav.guru. Un link jav.guru incollato nella pagina Download usa il server automatico. Il risolutore è in `app/jav.py`: se un host cambia la pagina, va aggiornato lì.
  - **Formati**: crei e salvi formati personalizzati (`-f`, `-S`, contenitore, estrazione audio, argomenti extra), che poi compaiono nella tendina "Formato". Ogni download si salva una copia del formato usato, quindi **Riprova** e la cronologia restano coerenti anche se poi modifichi o elimini il formato.
  - **Log**: registro in tempo reale di tutto quello che fa l'app (download, output di yt-dlp, anteprime, aggiornamenti, modifiche alle impostazioni), con gli errori in rosso e gli avvisi in giallo. Puoi filtrare per livello, cercare ed esportare in `.txt`. Con **Dettagliato** vedi anche l'avanzamento di ogni file (percentuale, velocità, frammenti) e le righe `[debug]` di yt-dlp. Il contatore rosso accanto alla voce del menu indica gli errori non ancora letti. Tiene le ultime 3000 righe in memoria e si azzera al riavvio del container.
  - **Impostazioni**: template globale dei nomi dei file, sottocartella predefinita, numero di download simultanei (ha effetto subito) e argomenti extra globali di yt-dlp. Gli argomenti si applicano in quest'ordine: globali → formato scelto → opzioni del singolo download. In caso di conflitto vince l'ultimo.

  Formati e impostazioni sono salvati in `/config/settings.json`, quindi restano dopo i riavvii e sono gli stessi da ogni PC.

## Avvio

```bash
# sull'host: cartelle con i permessi corretti
mkdir -p config downloads
sudo chown -R 1000:1000 config downloads

docker compose up -d --build
```

Apri `http://IP-DEL-SERVER:8080`.

### Forzare l'ultima versione di yt-dlp in fase di build

Docker riusa i layer in cache. Il comando che installa yt-dlp non cambia mai, quindi anche con `--build` resta la versione della prima build.

Per evitarlo, quel comando include l'argomento di build `CACHEBUST`. Se il suo valore cambia, Docker riesegue l'installazione e scarica l'ultima versione. Il valore in sé non conta, basta che sia diverso dalla build precedente. Il `CACHEBUST: "1"` nel `docker-compose.yml` non fa niente finché non lo modifichi.

Per scaricare di nuovo l'ultima versione:

```bash
docker compose build --build-arg CACHEBUST=$(date +%s) && docker compose up -d
```

`$(date +%s)` dà un numero diverso a ogni esecuzione, quindi la cache non viene mai riusata.

(Con `AUTO_UPDATE=true` non serve: si aggiorna comunque a ogni avvio.)

## Variabili d'ambiente

| Variabile | Default | Descrizione |
|---|---|---|
| `PUID` / `PGID` | `1000` / `1000` | UID/GID dell'utente che scrive i file |
| `UMASK` | `022` | umask dei file creati (`002` per file scrivibili dal gruppo) |
| `TZ` | `Europe/Rome` | Fuso orario |
| `YTDLP_CHANNEL` | `stable` | `stable` o `nightly`. Si cambia anche dalla GUI, e la scelta resta salvata in `/config/settings.json` |
| `AUTO_UPDATE` | `true` | Aggiorna yt-dlp a ogni avvio |
| `MAX_CONCURRENT` | `2` | Download simultanei (1-20). Si cambia anche dalla GUI, e la scelta resta salvata in `/config/settings.json` |
| `OUTPUT_TEMPLATE` | `%(title)s [%(id)s].%(ext)s` | Template predefinito dei nomi dei file |
| `SUB_LANGS` | `it.*,en.*` | Lingue dei sottotitoli da incorporare |
| `NO_MTIME` | `true` | La data del file è quella del download, non quella di pubblicazione |
| `AUTH_USERNAME` / `AUTH_PASSWORD` | vuote | Se valorizzate, attivano un login HTTP Basic |
| `ALLOW_EXTRA_ARGS` | `true` | Permette di passare argomenti extra a yt-dlp dalla GUI |
| `HISTORY_LIMIT` | `300` | Numero massimo di download tenuti nella cronologia |
| `ACCESS_LOG` | `false` | Mostra nei log del container ogni richiesta HTTP |
| `PORT` | `8080` | Porta interna |

`DOWNLOAD_DIR` (`/downloads`), `CONFIG_DIR` (`/config`) e `YTDLP_VENV` (`/opt/ytdlp`) sono già impostate nell'immagine. Servono solo se avvii l'app fuori da Docker.

## Cartella `/config`

- `cookies.txt`: se c'è, viene passato a yt-dlp (`--cookies`). Serve per contenuti con login o per evitare i blocchi "conferma di non essere un bot".
- `yt-dlp.conf`: se c'è, viene caricato come file di configurazione di yt-dlp (es. `--windows-filenames`, `--sponsorblock-remove all`).
- `history.json` / `settings.json`: lo storico dei download e le impostazioni. I download che erano in corso quando il container si è fermato ricompaiono come "errore", e puoi farli ripartire con **Riprova**.
- `version_check.json`: l'ultima versione di yt-dlp trovata su PyPI e l'ora dell'ultimo controllo.
- `tmp/`: file temporanei interni (elenco dei file prodotti da ogni download, anteprime).

## Reverse proxy

L'interfaccia usa solo percorsi relativi. Funziona quindi sia su un sottodominio sia su un sottopercorso, a patto che il proxy tolga il prefisso.

**Nginx (sottodominio)**
```nginx
server {
    server_name ytdl.example.com;
    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 900s;     # l'aggiornamento di yt-dlp può richiedere un po'
        proxy_buffering off;         # per scaricare dal browser file grandi
    }
}
```

**Nginx (sottopercorso `/ytdl/`)**
```nginx
location /ytdl/ {
    proxy_pass http://127.0.0.1:8080/;   # la "/" finale toglie il prefisso
    proxy_read_timeout 900s;
}
```

**Caddy**
```
ytdl.example.com {
    reverse_proxy 127.0.0.1:8080
}
```

**Traefik (label docker-compose)**
```yaml
labels:
  - traefik.enable=true
  - traefik.http.routers.ytdl.rule=Host(`ytdl.example.com`)
  - traefik.http.services.ytdl.loadbalancer.server.port=8080
```

Nginx Proxy Manager: crea un Proxy Host verso `IP:8080`.

> ⚠️ Se l'interfaccia è raggiungibile da Internet, proteggila: imposta `AUTH_USERNAME`/`AUTH_PASSWORD` oppure l'autenticazione del proxy (Authelia, Authentik, basic auth…). Il campo "argomenti extra" permette di passare a yt-dlp qualsiasi opzione, compresa `--exec`. Se non ti serve, metti `ALLOW_EXTRA_ARGS=false`.

## Come funziona l'aggiornamento

yt-dlp sta in un venv separato (`/opt/ytdlp`) di proprietà dell'utente PUID/PGID. La GUI lo esegue come processo esterno. Il pulsante "Aggiorna" lancia `pip install -U "yt-dlp[default,curl-cffi]"` (con `--pre` per il canale nightly), e i download successivi usano subito la nuova versione.

Mentre ci sono download in corso l'aggiornamento è bloccato, per non sostituire i file di yt-dlp mentre sono in uso.

Se ricrei il container, la versione torna a quella della build; con `AUTO_UPDATE=true` si riaggiorna subito all'avvio.

### Controllo delle nuove versioni

Il container controlla su PyPI se c'è una nuova versione **una volta al giorno, alle 04:00** (ora locale, secondo `TZ`). Se trova una versione più recente di quella installata, la GUI mostra "Aggiornamento disponibile". Il controllo **non** installa niente: per aggiornare usi il pulsante, oppure riavvii il container con `AUTO_UPDATE=true`.

- L'ora dell'ultimo controllo è salvata in `/config/version_check.json`. Né i riavvii né l'apertura della pagina azzerano il conteggio. Se il container era spento alle 04:00, al successivo avvio controlla solo se l'ultimo controllo ha più di 24 ore.
- La pagina legge solo il valore salvato e non contatta mai PyPI da sola. L'unica eccezione è la finestra **"Aggiorna yt-dlp"**, che quando la apri fa un controllo immediato.
- Se il controllo fallisce (per esempio senza rete), riprova dopo un'ora.
- L'ora del controllo si cambia con `VERSION_CHECK_HOUR` in `app/main.py`.

## Comandi utili

```bash
docker compose logs -f yt-dlp-webgui   # log del container
docker compose restart                 # riavvio (con AUTO_UPDATE=true aggiorna anche yt-dlp)
docker compose up -d --build           # ricostruisce l'immagine dopo aver modificato i file
```

Il container ha un `HEALTHCHECK` su `/api/health`. Questo endpoint resta raggiungibile anche con il login attivo, così Docker può verificare che l'app risponda.

## Avvio senza Docker

```bash
pip install -r requirements.txt
python -m venv /percorso/ytdlp && /percorso/ytdlp/bin/pip install "yt-dlp[default,curl-cffi]"
DOWNLOAD_DIR=./downloads CONFIG_DIR=./config YTDLP_VENV=/percorso/ytdlp python app/main.py
```

Servono anche `ffmpeg` e `deno` nel `PATH`. L'annullamento dei download funziona solo su Linux/macOS, non su Windows nativo.
