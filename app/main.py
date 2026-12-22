"""yt-dlp Web GUI - backend FastAPI.

yt-dlp viene eseguito come processo separato dal suo venv (YTDLP_VENV), così
l'aggiornamento dalla GUI ha effetto subito senza riavviare il container.
"""
from __future__ import annotations

import asyncio
import base64
import glob
import itertools
import json
import os
import re
import secrets
import shlex
import signal
import time
import urllib.request
import uuid
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field

import jav  # risolutore dei link jav.guru (app/jav.py)


# --------------------------------------------------------------------------- #
# Configurazione (variabili d'ambiente)
# --------------------------------------------------------------------------- #
def env_bool(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None or v == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on", "si", "sì")


DOWNLOAD_DIR = Path(os.environ.get("DOWNLOAD_DIR", "/downloads")).resolve()
CONFIG_DIR = Path(os.environ.get("CONFIG_DIR", "/config")).resolve()
YTDLP_VENV = Path(os.environ.get("YTDLP_VENV", "/opt/ytdlp"))
YTDLP_BIN = YTDLP_VENV / "bin" / "yt-dlp"
YTDLP_PY = YTDLP_VENV / "bin" / "python"
PORT = int(os.environ.get("PORT", "8080"))
MAX_CONCURRENT_LIMIT = 20
MAX_CONCURRENT = min(MAX_CONCURRENT_LIMIT, max(1, int(os.environ.get("MAX_CONCURRENT", "2"))))
OUTPUT_TEMPLATE = os.environ.get("OUTPUT_TEMPLATE", "%(title)s [%(id)s].%(ext)s")
SUB_LANGS = os.environ.get("SUB_LANGS", "it.*,en.*")
AUTO_UPDATE = env_bool("AUTO_UPDATE", True)
ALLOW_EXTRA_ARGS = env_bool("ALLOW_EXTRA_ARGS", True)
NO_MTIME = env_bool("NO_MTIME", True)
AUTH_USERNAME = os.environ.get("AUTH_USERNAME", "")
AUTH_PASSWORD = os.environ.get("AUTH_PASSWORD", "")
HISTORY_LIMIT = int(os.environ.get("HISTORY_LIMIT", "300"))

STATIC_DIR = Path(__file__).parent / "static"
HISTORY_FILE = CONFIG_DIR / "history.json"
SETTINGS_FILE = CONFIG_DIR / "settings.json"
COOKIES_FILE = CONFIG_DIR / "cookies.txt"
USER_CONF = CONFIG_DIR / "yt-dlp.conf"
TMP_DIR = CONFIG_DIR / "tmp"

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
PROGRESS_TAG = "[[P]]"
PROGRESS_TEMPLATE = (
    "download:" + PROGRESS_TAG +
    "%(progress.status)s|%(progress.downloaded_bytes)s|%(progress.total_bytes)s|"
    "%(progress.total_bytes_estimate)s|%(progress.speed)s|%(progress.eta)s|"
    "%(info.playlist_index)s|%(info.n_entries)s|%(progress.fragment_index)s|"
    "%(progress.fragment_count)s|%(info.format_id)s|%(info.thumbnail)s|%(info.title)s"
)  # il titolo resta ultimo perché può contenere "|"
POSTPROC_PREFIXES = (
    "[Merger]", "[ExtractAudio]", "[EmbedThumbnail]", "[EmbedSubtitle]",
    "[Metadata]", "[VideoRemuxer]", "[VideoConvertor]", "[FixupM3u8]",
    "[FixupM4a]", "[ThumbnailsConvertor]", "[MoveFiles]",
)

# I preset sono definiti con gli stessi campi dei formati personalizzati,
# così la pagina Formati può usarli come punto di partenza.
PRESETS: dict[str, dict] = {
    "best": {"label": "Migliore qualità (video + audio)",
             "fields": {"merge": "mp4/mkv"}},
    "mp4": {"label": "MP4 compatibile (H.264/AAC)",
            "fields": {"sort": "vcodec:h264,lang,quality,res,fps,hdr:12,acodec:aac", "merge": "mp4"}},
    "mp4_1080": {"label": "MP4 max 1080p",
                 "fields": {"sort": "res:1080,vcodec:h264,lang,quality,fps,hdr:12,acodec:aac", "merge": "mp4"}},
    "mp4_720": {"label": "MP4 max 720p",
                "fields": {"sort": "res:720,vcodec:h264,lang,quality,fps,hdr:12,acodec:aac", "merge": "mp4"}},
    "mp3": {"label": "Solo audio MP3", "fields": {"audio_format": "mp3"}},
    "m4a": {"label": "Solo audio M4A/AAC", "fields": {"audio_format": "m4a"}},
    "opus": {"label": "Solo audio Opus", "fields": {"audio_format": "opus"}},
    "custom": {"label": "Stringa -f manuale", "fields": None},
}


# --------------------------------------------------------------------------- #
# Registro eventi (pagina Log)
# --------------------------------------------------------------------------- #
LOG_LIMIT = 3000
APP_LOG: deque[dict] = deque(maxlen=LOG_LIMIT)
LOG_BOOT = uuid.uuid4().hex[:8]  # cambia a ogni avvio: il frontend capisce che deve ricaricare
_log_seq = 0


# righe di dettaglio (avanzamento per file, [debug] di yt-dlp): buffer separato,
# così non spingono fuori dal registro le righe normali; la pagina Log le mostra a richiesta
DETAIL_LOG: deque[dict] = deque(maxlen=LOG_LIMIT)


def log(msg: str, level: str = "info", src: str = "app", echo: bool = True,
        detail: bool = False, job: Optional["Job"] = None, kv: Optional[dict] = None) -> None:
    """Aggiunge una riga al registro. level: info|success|warn|error.

    Con `job` la riga porta anche id, url e percentuale del download (vista Dettagliato);
    `kv` aggiunge altri campi chiave=valore.
    """
    global _log_seq
    _log_seq += 1
    e = {"seq": _log_seq, "ts": time.time(), "level": level, "src": src, "msg": msg}
    if job is not None:
        e["kv"] = {"id": job.id, "url": job.url,
                   "percentage": f"{job.percent:.1f}%" if job.percent is not None else None,
                   **(kv or {})}
    elif kv:
        e["kv"] = dict(kv)
    if detail:
        e["detail"] = True
        DETAIL_LOG.append(e)
        return
    APP_LOG.append(e)
    if echo:
        print(f"[{level}] {src}: {msg}", flush=True)


def ytdlp_level(line: str) -> str:
    if line.startswith("ERROR:"):
        return "error"
    if line.startswith("WARNING:"):
        return "warn"
    return "info"


# --------------------------------------------------------------------------- #
# Impostazioni persistenti
# --------------------------------------------------------------------------- #
# spunte dei form ricordate sul server (valgono per ogni browser) e loro valore
# su un container nuovo: tutte disattivate finché non le attivi a mano
FORM_PREFS = {"playlist": False, "embed_metadata": False, "embed_thumbnail": False,
              "embed_subs": False, "jav_meta": False}


def load_settings() -> dict:
    s = {
        "channel": os.environ.get("YTDLP_CHANNEL", "stable").lower(),
        "output_template": "",      # vuoto = OUTPUT_TEMPLATE dell'ambiente
        "global_extra_args": "",
        "custom_formats": [],
        "max_concurrent": None,     # None = MAX_CONCURRENT dell'ambiente
        "default_subdir": "",       # sottocartella predefinita (vuoto = radice)
        "form_prefs": {},           # spunte ricordate dei form (vedi FORM_PREFS)
    }
    try:
        s.update(json.loads(SETTINGS_FILE.read_text("utf-8")))
    except Exception:
        pass
    fp = s.get("form_prefs") if isinstance(s.get("form_prefs"), dict) else {}
    s["form_prefs"] = {k: fp[k] if isinstance(fp.get(k), bool) else v for k, v in FORM_PREFS.items()}
    if not isinstance(s.get("default_subdir"), str):
        s["default_subdir"] = ""
    if s.get("channel") not in ("stable", "nightly"):
        s["channel"] = "stable"
    if not isinstance(s.get("custom_formats"), list):
        s["custom_formats"] = []
    mc = s.get("max_concurrent")
    if not (isinstance(mc, int) and not isinstance(mc, bool) and 1 <= mc <= MAX_CONCURRENT_LIMIT):
        s["max_concurrent"] = None
    return s


def effective_template() -> str:
    return SETTINGS.get("output_template") or OUTPUT_TEMPLATE


def effective_concurrency() -> int:
    return SETTINGS.get("max_concurrent") or MAX_CONCURRENT


AUDIO_FORMATS = ("mp3", "m4a", "aac", "opus", "vorbis", "flac", "wav", "alac", "best")
MERGE_FORMATS = ("mp4", "mkv", "webm", "mov", "mp4/mkv")


def custom_format_args(c: dict) -> list[str]:
    args: list[str] = []
    if c.get("format"):
        args += ["-f", c["format"]]
    if c.get("sort"):
        args += ["-S", c["sort"]]
    if c.get("merge"):
        args += ["--merge-output-format", c["merge"]]
        if "/" not in c["merge"]:
            args += ["--remux-video", c["merge"]]
    if c.get("audio_format"):
        args += ["-x", "--audio-format", c["audio_format"], "--audio-quality", "0"]
    if c.get("extra_args") and ALLOW_EXTRA_ARGS:
        args += shlex.split(c["extra_args"])
    return args


def resolve_preset(o: dict) -> dict:
    """Restituisce args, se è solo audio e l'estensione finale prevista."""
    key = o.get("preset", "best")
    if key.startswith("c:") and o.get("custom"):
        c = o["custom"]
        af = c.get("audio_format") or ""
        ext = af if af and af not in ("best", "vorbis", "alac", "aac") else None
        ext = {"vorbis": "ogg", "alac": "m4a", "aac": "m4a"}.get(af, ext)
        if not af and c.get("merge") and "/" not in c["merge"]:
            ext = c["merge"]
        return {"args": custom_format_args(c), "audio": bool(af), "ext": ext,
                "label": c.get("name", "Personalizzato")}
    if key == "custom":
        return {"args": ["-f", o["format"]] if o.get("format") else [], "audio": False,
                "ext": None, "label": PRESETS["custom"]["label"]}
    p = PRESETS.get(key, PRESETS["best"])
    return resolve_preset({"preset": "c:builtin", "custom": dict(p["fields"], name=p["label"])})


def save_settings() -> None:
    atomic_write(SETTINGS_FILE, json.dumps(SETTINGS, indent=2))


def atomic_write(path: Path, data: str) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(data, "utf-8")
        os.replace(tmp, path)
    except Exception as e:  # non bloccare l'app per un errore di scrittura
        log(f"Impossibile scrivere {path}: {e}", "error")


SETTINGS = load_settings()


# --------------------------------------------------------------------------- #
# Job
# --------------------------------------------------------------------------- #
class Job:
    def __init__(self, url: str, opts: dict):
        self.id = uuid.uuid4().hex[:12]
        self.url = url
        self.opts = opts
        self.status = "queued"  # queued|running|postprocessing|done|error|cancelled
        self.title: Optional[str] = None
        self.thumbnail: Optional[str] = None  # URL remoto della miniatura (vista con anteprima)
        self.percent: Optional[float] = None
        self.downloaded: Optional[float] = None
        self.total: Optional[float] = None
        self.speed: Optional[float] = None
        self.eta: Optional[float] = None
        self.item: Optional[int] = None
        self.items: Optional[int] = None
        self.error: Optional[str] = None
        self.files: list[str] = []
        # file intermedi annunciati da yt-dlp (destinazioni, copertine, sottotitoli):
        # se il job viene rimosso dopo un annullamento/errore, i resti vengono eliminati
        self.temp_files: list[str] = []
        self.log: deque[str] = deque(maxlen=400)
        # dettaglio nella pagina Log: file corrente e ultima riga di avanzamento scritta (per diradarle)
        self.cur_file: Optional[str] = None
        self._plog: tuple[Optional[str], float, float] = (None, -100.0, 0.0)
        self.created = time.time()
        self.started: Optional[float] = None
        self.finished: Optional[float] = None
        self.proc: Optional[asyncio.subprocess.Process] = None
        self.cancel_requested = False

    @property
    def src(self) -> str:
        """Etichetta del job nel registro eventi."""
        return self.title or self.url

    def to_dict(self, with_log: bool = False) -> dict:
        d = {k: getattr(self, k) for k in (
            "id", "url", "opts", "status", "title", "thumbnail", "percent", "downloaded",
            "total", "speed", "eta", "item", "items", "error", "files",
            "created", "started", "finished")}
        if with_log:
            d["log"] = list(self.log)
        return d

    def to_storage(self) -> dict:
        d = self.to_dict()
        d["log"] = list(self.log)[-60:]
        d["temp_files"] = self.temp_files
        return d

    @classmethod
    def from_storage(cls, d: dict) -> "Job":
        j = cls(d.get("url", ""), d.get("opts", {}))
        for k in ("id", "status", "title", "thumbnail", "percent", "downloaded", "total",
                  "item", "items", "error", "files", "created", "started",
                  "finished", "temp_files"):
            if k in d:
                setattr(j, k, d[k])
        j.log.extend(d.get("log", []))
        if j.status in ("queued", "running", "postprocessing"):
            j.status = "error"
            j.error = "Interrotto dal riavvio del container"
        j.speed = j.eta = None
        return j


JOBS: dict[str, Job] = {}
QUEUE: asyncio.Queue[str]
READY = asyncio.Event()  # chiuso durante l'aggiornamento di yt-dlp
UPDATE_LOCK = asyncio.Lock()
SLOTS = asyncio.Condition()  # limita i download simultanei (vedi dispatcher)
ACTIVE = 0
RUNNING_TASKS: set[asyncio.Task] = set()
_save_handle: Optional[asyncio.TimerHandle] = None


def load_history() -> None:
    try:
        data = json.loads(HISTORY_FILE.read_text("utf-8"))
        for d in data:
            j = Job.from_storage(d)
            JOBS[j.id] = j
    except FileNotFoundError:
        pass
    except Exception as e:
        log(f"Storico non leggibile: {e}", "warn")


def save_history_now() -> None:
    jobs = sorted(JOBS.values(), key=lambda j: j.created)[-HISTORY_LIMIT:]
    atomic_write(HISTORY_FILE, json.dumps([j.to_storage() for j in jobs]))


def schedule_save() -> None:
    global _save_handle
    loop = asyncio.get_running_loop()
    if _save_handle is None or _save_handle.cancelled():
        def _run():
            global _save_handle
            _save_handle = None
            save_history_now()
        _save_handle = loop.call_later(1.0, _run)


# --------------------------------------------------------------------------- #
# Esecuzione yt-dlp
# --------------------------------------------------------------------------- #
def _num(v: str) -> Optional[float]:
    try:
        f = float(v)
        return f if f == f else None  # NaN
    except (TypeError, ValueError):
        return None


def build_command(job: Job, files_txt: Path, media: Optional[dict] = None) -> list[str]:
    """`media`: flusso risolto da jav.resolve (link jav.guru): si scarica quello."""
    cmd = [str(YTDLP_BIN), "--newline", "--progress", "--no-colors",
           "--progress-template", PROGRESS_TEMPLATE,
           "--print-to-file", "after_move:filepath", str(files_txt), "--verbose"]
    return cmd + common_args(job.opts, media) + ["--", media["url"] if media else job.url]


def _size(n: Optional[float]) -> str:
    if n is None:
        return "?"
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024 or unit == "GiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return "?"


def _eta(s: Optional[float]) -> str:
    if s is None:
        return "?"
    s = int(s)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def log_progress(job: Job, status: str, frag: Optional[float], nfrag: Optional[float],
                 fmt: str) -> None:
    """Dettaglio: una riga `progress` per download, al massimo una al secondo
    (sempre all'inizio di un nuovo file e alla fine)."""
    now = time.time()
    last_file, last_pct, last_t = job._plog
    pct = job.percent or 0.0
    new_file = job.cur_file != last_file
    finished = status == "finished"
    if not (new_file or finished or now - last_t >= 1):
        return
    if not new_file and finished and last_pct >= 100:
        return
    job._plog = (job.cur_file, 100.0 if finished else pct, now)
    kv = {"status": status,
          "file": Path(job.cur_file).name if job.cur_file else None,
          "downloaded": _size(job.downloaded), "total": _size(job.total),
          "speed": f"{_size(job.speed)}/s" if job.speed else None,
          "eta": _eta(job.eta) if job.eta is not None else None}
    if nfrag:
        kv["fragment"] = f"{int(frag or 0)}/{int(nfrag)}"
    if fmt and fmt != "NA":
        kv["format"] = fmt
    if job.items:
        kv["item"] = f"{job.item or '?'}/{job.items}"
    log("progress", "info", job.src, job=job, detail=True, kv=kv)


def common_args(o: dict, media: Optional[dict] = None) -> list[str]:
    """Opzioni condivise da download e anteprima."""
    preset = resolve_preset(o)
    out_dir = DOWNLOAD_DIR / o.get("subdir", "") if o.get("subdir") else DOWNLOAD_DIR
    cmd = ["-P", str(out_dir), "-o", o.get("template") or effective_template()]

    if USER_CONF.exists():
        cmd += ["--config-locations", str(USER_CONF)]
    if COOKIES_FILE.exists():
        cmd += ["--cookies", str(COOKIES_FILE)]
    if NO_MTIME:
        cmd.append("--no-mtime")

    cmd.append("--yes-playlist" if o.get("playlist") else "--no-playlist")
    # ordine: globali -> formato -> per-download (l'ultimo vince)
    if SETTINGS.get("global_extra_args") and ALLOW_EXTRA_ARGS:
        cmd += shlex.split(SETTINGS["global_extra_args"])
    cmd += preset["args"]
    # risoluzione scelta nell'anteprima: esattamente quell'altezza, altrimenti la
    # migliore sotto; ordinamento e contenitore del preset restano validi
    h = o.get("height")
    if isinstance(h, int) and not isinstance(h, bool) and h > 0 and not preset["audio"]:
        cmd += ["-f", f"bv*[height={h}]+ba/b[height={h}]/bv*[height<={h}]+ba/b[height<={h}]/b"]

    if o.get("embed_metadata"):
        cmd.append("--embed-metadata")
    if o.get("embed_thumbnail"):
        cmd.append("--embed-thumbnail")
    if o.get("embed_subs") and not preset["audio"]:
        cmd += ["--embed-subs", "--sub-langs", SUB_LANGS]
    if media:  # header dell'host di streaming e titolo da jav.guru
        cmd += jav.ytdlp_args(media, bool(o.get("embed_metadata")))

    if o.get("extra_args") and ALLOW_EXTRA_ARGS:
        cmd += shlex.split(o["extra_args"])
    return cmd


def handle_line(job: Job, line: str) -> None:
    line = ANSI_RE.sub("", line).rstrip()
    if not line:
        return
    if line.startswith(PROGRESS_TAG):
        parts = line[len(PROGRESS_TAG):].split("|", 12)
        if len(parts) < 13:
            return
        status, dl, tot, est, spd, eta, pidx, nent, frag, nfrag, fmt, thumb, title = parts
        if thumb.startswith(("http://", "https://")):
            job.thumbnail = thumb
        job.downloaded = _num(dl)
        job.total = _num(tot) or _num(est)
        job.speed = _num(spd)
        job.eta = _num(eta)
        if job.downloaded is not None and job.total:
            job.percent = min(100.0, job.downloaded * 100.0 / job.total)
        if status == "finished":
            job.percent = 100.0
        if title and title != "NA":
            job.title = title
        pi, ne = _num(pidx), _num(nent)
        job.item = int(pi) if pi else None
        job.items = int(ne) if ne else None
        if job.status == "postprocessing":
            job.status = "running"
        log_progress(job, status, _num(frag), _num(nfrag), fmt)
        return

    if line.startswith("[debug] "):  # output di --verbose: solo nel dettaglio
        log(line, "info", job.src, job=job, detail=True)
        return
    job.log.append(line)
    if line.startswith("[download] Destination: "):
        job.cur_file = line[len("[download] Destination: "):].strip()
    track_temp_file(job, line)
    level = ytdlp_level(line)
    log(line, level, job.src, job=job, echo=level != "info")
    if line.startswith("ERROR:"):
        job.error = line[6:].strip()
    elif line.startswith(POSTPROC_PREFIXES):
        job.status = "postprocessing"
        job.speed = job.eta = None


_DEST_RE = re.compile(r"Destination: (.+)$")                      # [download], [ExtractAudio], [VideoRemuxer]…
_WRITE_RE = re.compile(r"^\[info\] Writing .*? to: (.+)$")         # copertina, sottotitoli, json
_MERGE_RE = re.compile(r'^\[Merger\] Merging formats into "(.+)"$')
_THUMB_CONV_RE = re.compile(r'^\[ThumbnailsConvertor\] Converting thumbnail "(.+)" to (\w+)')


def _add_temp(job: Job, path: str) -> None:
    try:
        p = (DOWNLOAD_DIR / path.strip().strip('"')).resolve()
        rel = str(p.relative_to(DOWNLOAD_DIR))
    except (ValueError, OSError):
        return  # fuori da DOWNLOAD_DIR: non lo tocchiamo mai
    if rel not in job.temp_files:
        job.temp_files.append(rel)


def track_temp_file(job: Job, line: str) -> None:
    if m := _THUMB_CONV_RE.match(line):
        _add_temp(job, m.group(1))
        _add_temp(job, str(Path(m.group(1)).with_suffix("." + m.group(2))))
    elif m := (_MERGE_RE.match(line) or _WRITE_RE.match(line) or _DEST_RE.search(line)):
        _add_temp(job, m.group(1))


def cleanup_leftovers(job: Job, keep: set[str]) -> list[str]:
    """Elimina i file parziali di un job annullato, fallito o rimesso in coda.

    Per ogni file annunciato da yt-dlp prova anche .part, .ytdl, .temp.<ext> e i
    frammenti .part-Frag*. Non tocca mai i file in `keep` (i file finali di tutti
    i job, anche di altri download dello stesso video) né nulla fuori da DOWNLOAD_DIR.
    """
    if job.status not in ("queued", "cancelled", "error"):
        return []
    removed: list[str] = []
    for rel in job.temp_files:
        p = DOWNLOAD_DIR / rel
        cands = [p, p.with_name(p.name + ".part"), p.with_name(p.name + ".ytdl"),
                 p.with_name(p.stem + ".temp" + p.suffix)]
        try:
            cands += list(p.parent.glob(glob.escape(p.name) + ".part-Frag*"))
        except OSError:
            pass
        for c in cands:
            try:
                c = c.resolve()
                r = str(c.relative_to(DOWNLOAD_DIR))
                if r in keep or r in removed or not c.is_file():
                    continue
                c.unlink()
                removed.append(r)
            except (ValueError, OSError):
                continue
    for r in removed:
        log(f"Eliminato file parziale: {r}", "info", job.src, job=job)
    return removed


def _fs_title(t: str) -> str:
    """Il titolo come lo scrive yt-dlp nel nome del file (sanitize_filename, non restricted)."""
    return "".join({"/": "\u29f8", "\\": "\u29f9"}.get(c, chr(ord(c) + 0xfee0)) if c in '"*:<>?|/\\'
                   else c for c in t if ord(c) >= 32)


def jav_unique_title(job: Job, title: str) -> str:
    """Se nella cartella di destinazione c'è già un file con questo titolo (anche
    parziale, di un altro download) o un altro download in corso lo sta usando,
    aggiunge " (1)", " (2)"… così i due download non si mescolano."""
    o = job.opts
    out_dir = DOWNLOAD_DIR / o["subdir"] if o.get("subdir") else DOWNLOAD_DIR
    tpl_dirs = Path(o.get("template") or effective_template()).parent.parts
    static = list(itertools.takewhile(lambda p: "%(" not in p, tpl_dirs))
    base = out_dir.joinpath(*static)
    own = set(job.temp_files)  # i .part di questo stesso download (Riprova) non contano
    names: list[str] = []
    try:
        for p in (base.rglob("*") if len(static) < len(tpl_dirs) else base.iterdir()):
            try:
                if p.is_file() and str(p.resolve().relative_to(DOWNLOAD_DIR)) not in own:
                    names.append(p.name)
            except (ValueError, OSError):
                continue
    except OSError:  # cartella non ancora creata
        pass
    busy = {j.opts.get("jav_title") for j in JOBS.values()
            if j is not job and j.status in ("running", "postprocessing")
            and j.opts.get("subdir") == o.get("subdir")}

    def taken(t: str) -> bool:
        # "Titolo.mp4", "Titolo [ID].mkv", "Titolo.f890.mp4.part"…
        rx = re.compile(re.escape(_fs_title(t)) + r"(?: \[[^\]]*\])?\.[^ ]+")
        return t in busy or any(rx.fullmatch(n) for n in names)

    if not taken(title):
        return title
    n = 1
    while taken(f"{title} ({n})"):
        n += 1
    return f"{title} ({n})"


async def resolve_jav(job: Job, exclude: list[str]) -> dict:
    """Trova il flusso di un link jav.guru (server scelto, poi gli altri se consentito)."""
    o = job.opts
    log("Ricerca del server di streaming su jav.guru…", "info", job.src, job=job)
    try:
        m = await asyncio.to_thread(jav.resolve, job.url, o.get("jav_server", ""),
                                    o.get("jav_fallback", True), tuple(exclude))
    except jav.JavError as e:
        raise RuntimeError(f"jav.guru: {e}") from None
    for a in m["attempts"]:
        log(f"Server {a}", "warn", job.src, job=job)
    if m.get("title"):
        # il titolo scelto resta nelle opzioni: il cambio di server e Riprova
        # riusano lo stesso nome (e riprendono dai .part)
        if not o.get("jav_title"):
            o["jav_title"] = jav_unique_title(job, m["title"])
            if o["jav_title"] != m["title"]:
                log(f"Esiste già un file con questo nome: salvo come \"{o['jav_title']}\"",
                    "info", job.src, job=job)
        m["title"] = job.title = o["jav_title"]
    if m.get("thumbnail"):
        job.thumbnail = m["thumbnail"]
    msg = f"Server di streaming: {m['server']} ({m['host']})"
    job.log.append(msg)
    log(msg, "info", job.src, job=job)
    return m


async def exec_ytdlp(job: Job, cmd: list[str]) -> int:
    cmdline = "$ " + " ".join(shlex.quote(c) for c in cmd)
    job.log.append(cmdline)
    log(cmdline, "info", job.src, job=job, echo=False)
    job.error = None
    env = dict(os.environ, NO_COLOR="1", PYTHONUNBUFFERED="1")
    try:
        job.proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            stdin=asyncio.subprocess.DEVNULL, cwd=str(DOWNLOAD_DIR), env=env,
            start_new_session=True, limit=1024 * 1024)
        assert job.proc.stdout
        async for raw in job.proc.stdout:
            handle_line(job, raw.decode("utf-8", "replace"))
        return await job.proc.wait()
    except Exception as e:
        job.error = f"Impossibile avviare yt-dlp: {e}"
        return -1
    finally:
        job.proc = None


async def run_job(job: Job) -> None:
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    files_txt = TMP_DIR / f"{job.id}.files"
    files_txt.unlink(missing_ok=True)
    job.status = "running"
    job.started = time.time()
    job.error = None
    log("Download avviato", "info", job.src, job=job)
    schedule_save()

    is_jav = jav.is_jav_url(job.url)
    tried: list[str] = []  # server jav.guru su cui yt-dlp è fallito
    last_err = ""
    rc = -1
    while True:
        try:
            if job.opts.get("subdir"):
                (DOWNLOAD_DIR / job.opts["subdir"]).mkdir(parents=True, exist_ok=True)
            media = await resolve_jav(job, tried) if is_jav else None
            cmd = build_command(job, files_txt, media)
        except Exception as e:
            if job.cancel_requested:
                break
            err = str(e)
            if tried:  # tutti i server provati: conta l'errore di yt-dlp, non "nessun altro server"
                err = f"{last_err} (server provati: {', '.join(tried)})"
            job.status, job.error, job.finished = "error", err, time.time()
            log(f"Impossibile avviare il download: {e}", "error", job.src, job=job)
            schedule_save()
            return
        if job.cancel_requested:  # annullato mentre si cercava il server
            break
        n_temp = len(job.temp_files)
        rc = await exec_ytdlp(job, cmd)
        # jav.guru: se yt-dlp fallisce prima di scrivere qualsiasi file (es. 403
        # sul flusso) si prova il server successivo; a download iniziato no,
        # per non mescolare file parziali di sorgenti diverse
        if (media and rc != 0 and not job.cancel_requested and job.opts.get("jav_fallback", True)
                and len(job.temp_files) == n_temp):
            tried.append(media["server"])
            last_err = job.error or f"yt-dlp terminato con codice {rc}"
            log(f"Server {media['server']} non scaricabile ({last_err}): provo il successivo",
                "warn", job.src, job=job)
            continue
        break

    try:
        for p in files_txt.read_text("utf-8").splitlines():
            p = p.strip()
            if not p:
                continue
            try:
                rel = str(Path(p).resolve().relative_to(DOWNLOAD_DIR))
            except ValueError:
                rel = p
            if rel not in job.files:
                job.files.append(rel)
        files_txt.unlink(missing_ok=True)
    except FileNotFoundError:
        pass

    job.finished = time.time()
    job.speed = job.eta = None
    elapsed = f"{job.finished - job.started:.0f} s"
    if job.cancel_requested:
        job.status, job.error = "cancelled", None
        log(f"Download annullato dopo {elapsed}", "warn", job.src, job=job)
    elif rc == 0:
        job.status, job.percent, job.error = "done", 100.0, None
        n = len(job.files)
        log(f"Completato in {elapsed}" + (f" ({n} file)" if n else ""), "success", job.src, job=job)
    else:
        job.status = "error"
        job.error = job.error or f"yt-dlp terminato con codice {rc}"
        log(f"Download fallito: {job.error}", "error", job.src, job=job)
    schedule_save()


async def _run_and_release(job: Job) -> None:
    global ACTIVE
    try:
        await run_job(job)
    except Exception as e:
        log(f"Errore interno: {e}", "error", job.src, job=job)
    finally:
        async with SLOTS:
            ACTIVE -= 1
            SLOTS.notify_all()


async def dispatcher() -> None:
    """Avvia i job in ordine di coda, al massimo effective_concurrency() alla volta.

    Il limite viene riletto a ogni slot, quindi si può cambiare dalle impostazioni
    senza riavviare: se si abbassa, i download in corso finiscono normalmente.
    """
    global ACTIVE
    while True:
        job_id = await QUEUE.get()
        try:
            job = JOBS.get(job_id)
            if not job or job.status != "queued":
                continue
            async with SLOTS:
                await SLOTS.wait_for(lambda: ACTIVE < effective_concurrency())
                ACTIVE += 1
            await READY.wait()
            if job.status != "queued":
                async with SLOTS:
                    ACTIVE -= 1
                    SLOTS.notify_all()
                continue
            t = asyncio.create_task(_run_and_release(job))
            RUNNING_TASKS.add(t)
            t.add_done_callback(RUNNING_TASKS.discard)
        except Exception as e:
            log(f"Errore nel dispatcher: {e}", "error")
        finally:
            QUEUE.task_done()


async def set_concurrency(n: Optional[int]) -> None:
    SETTINGS["max_concurrent"] = None if n == MAX_CONCURRENT else n
    async with SLOTS:
        SLOTS.notify_all()


def enqueue(job: Job) -> None:
    JOBS[job.id] = job
    QUEUE.put_nowait(job.id)
    label = resolve_preset(job.opts)["label"]
    if jav.is_jav_url(job.url):
        label += f", server {job.opts.get('jav_server') or 'automatico'}"
    log(f"Aggiunto alla coda ({label})", "info", job.src, job=job)
    schedule_save()


async def kill_job(job: Job) -> None:
    proc = job.proc
    if not proc or proc.returncode is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        await asyncio.wait_for(proc.wait(), 8)
    except asyncio.TimeoutError:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


# --------------------------------------------------------------------------- #
# Versione e aggiornamento yt-dlp
# --------------------------------------------------------------------------- #
_version_cache: dict = {"installed": None, "latest": {}, "ts": 0.0}
VERSION_FILE = CONFIG_DIR / "version_check.json"
VERSION_CHECK_HOUR = 4  # controllo giornaliero su PyPI alle 04:00 (ora locale, TZ)
VERSION_CHECK_INTERVAL = 24 * 3600


def load_version_cache() -> None:
    try:
        d = json.loads(VERSION_FILE.read_text("utf-8"))
        if isinstance(d.get("latest"), dict):
            _version_cache["latest"] = {k: v for k, v in d["latest"].items() if isinstance(v, str)}
        _version_cache["ts"] = float(d.get("ts") or 0)
    except Exception:
        pass


async def run_capture(*cmd: str, timeout: float = 600) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        stdin=asyncio.subprocess.DEVNULL)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return -1, "Timeout"
    return proc.returncode or 0, out.decode("utf-8", "replace")


async def installed_version(refresh: bool = False) -> Optional[str]:
    if refresh or not _version_cache["installed"]:
        try:
            rc, out = await run_capture(str(YTDLP_BIN), "--version", timeout=30)
            _version_cache["installed"] = out.strip().splitlines()[-1] if rc == 0 and out.strip() else None
        except Exception:
            _version_cache["installed"] = None
    return _version_cache["installed"]


def _vtuple(v: Optional[str]) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", v or ""))


def _fetch_latest() -> dict:
    """Una sola richiesta a PyPI restituisce l'ultima versione di entrambi i canali."""
    req = urllib.request.Request("https://pypi.org/pypi/yt-dlp/json",
                                 headers={"User-Agent": "yt-dlp-webgui"})
    with urllib.request.urlopen(req, timeout=8) as r:
        data = json.load(r)
    versions = [v for v, files in data.get("releases", {}).items() if files]
    return {"stable": data["info"]["version"],
            "nightly": max(versions, key=_vtuple) if versions else None}


async def latest_version(channel: str, refresh: bool = False) -> Optional[str]:
    """Senza refresh restituisce solo il valore salvato: nessuna richiesta a PyPI."""
    if refresh:
        try:
            latest = await asyncio.to_thread(_fetch_latest)
            _version_cache["latest"] = {k: v for k, v in latest.items() if v}
            _version_cache["ts"] = time.time()
            atomic_write(VERSION_FILE, json.dumps(
                {"latest": _version_cache["latest"], "ts": _version_cache["ts"]}))
        except Exception as e:
            log(f"Controllo versione yt-dlp fallito: {e}", "error", "aggiornamento")
    return _version_cache["latest"].get(channel)


def _next_check_delay() -> float:
    """Secondi fino al prossimo controllo: alle VERSION_CHECK_HOUR di ogni giorno,
    oppure subito se l'ultimo controllo salvato è più vecchio di 24 ore."""
    now = time.time()
    if now - _version_cache["ts"] >= VERSION_CHECK_INTERVAL:
        return 0
    t = time.localtime(now)
    target = time.mktime((t.tm_year, t.tm_mon, t.tm_mday, VERSION_CHECK_HOUR, 0, 0, 0, 0, -1))
    if target <= now:
        target = time.mktime((t.tm_year, t.tm_mon, t.tm_mday + 1, VERSION_CHECK_HOUR, 0, 0, 0, 0, -1))
    return target - now


async def version_checker() -> None:
    while True:
        await asyncio.sleep(_next_check_delay())
        if UPDATE_LOCK.locked():
            # un aggiornamento in corso controlla già la versione al termine
            async with UPDATE_LOCK:
                pass
            continue
        before = _version_cache["ts"]
        await latest_version(SETTINGS["channel"], refresh=True)
        # se il controllo è fallito (ts invariato) riprova tra un'ora, non subito
        await asyncio.sleep(3600 if _version_cache["ts"] == before else 60)


async def do_update(channel: str) -> dict:
    async with UPDATE_LOCK:
        READY.clear()
        log(f"Aggiornamento yt-dlp in corso (canale {channel})…", "info", "aggiornamento")
        try:
            before = await installed_version(refresh=True)
            cmd = [str(YTDLP_PY), "-m", "pip", "install", "-U", "--no-cache-dir"]
            if channel == "nightly":
                cmd.append("--pre")
            cmd.append("yt-dlp[default,curl-cffi]")
            rc, out = await run_capture(*cmd, timeout=900)
            after = await installed_version(refresh=True)
            await latest_version(channel, refresh=True)
            if rc != 0:
                tail = "\n".join(out.strip().splitlines()[-15:])
                log(f"Aggiornamento fallito (codice {rc}):\n{tail}", "error", "aggiornamento")
            elif before == after:
                log(f"yt-dlp già aggiornato ({after})", "success", "aggiornamento")
            else:
                log(f"yt-dlp aggiornato: {before} → {after}", "success", "aggiornamento")
            return {"ok": rc == 0, "before": before, "after": after,
                    "channel": channel, "log": out[-20000:]}
        finally:
            READY.set()


# --------------------------------------------------------------------------- #
# App
# --------------------------------------------------------------------------- #
@asynccontextmanager
async def lifespan(app: FastAPI):
    global QUEUE
    QUEUE = asyncio.Queue()
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    load_history()
    load_version_cache()
    READY.set()
    workers = [asyncio.create_task(dispatcher()), asyncio.create_task(version_checker())]
    log(f"Avvio: {len(JOBS)} download nello storico, max {effective_concurrency()} simultanei")
    if AUTO_UPDATE:
        asyncio.create_task(do_update(SETTINGS["channel"]))
    else:
        v = await installed_version()
        log(f"yt-dlp {v}" if v else f"yt-dlp non trovato in {YTDLP_BIN}", "info" if v else "error")
    yield
    for j in JOBS.values():
        if j.proc:
            await kill_job(j)
    for w in workers + list(RUNNING_TASKS):
        w.cancel()
    save_history_now()


app = FastAPI(title="yt-dlp Web GUI", lifespan=lifespan, docs_url=None, redoc_url=None)


@app.middleware("http")
async def basic_auth(request: Request, call_next):
    if AUTH_USERNAME and AUTH_PASSWORD and request.url.path != "/api/health":
        ok = False
        header = request.headers.get("authorization", "")
        if header.lower().startswith("basic "):
            try:
                user, _, pwd = base64.b64decode(header[6:]).decode("utf-8").partition(":")
                ok = (secrets.compare_digest(user, AUTH_USERNAME)
                      and secrets.compare_digest(pwd, AUTH_PASSWORD))
            except Exception:
                ok = False
        if not ok:
            return Response("Autenticazione richiesta", status_code=401,
                            headers={"WWW-Authenticate": 'Basic realm="yt-dlp", charset="UTF-8"'})
    return await call_next(request)


@app.get("/")
async def index():
    return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/api/health")
async def health():
    return {"ok": True}


@app.get("/api/config")
async def get_config():
    return {
        "presets": {k: v["label"] for k, v in PRESETS.items()},
        "preset_fields": {k: dict(v["fields"], name=v["label"])
                          for k, v in PRESETS.items() if v["fields"]},
        "custom_formats": SETTINGS["custom_formats"],
        "output_template": effective_template(),
        "default_output_template": OUTPUT_TEMPLATE,
        "global_extra_args": SETTINGS.get("global_extra_args", ""),
        "audio_formats": AUDIO_FORMATS,
        "merge_formats": MERGE_FORMATS,
        "allow_extra_args": ALLOW_EXTRA_ARGS,
        "max_concurrent": effective_concurrency(),
        "default_max_concurrent": MAX_CONCURRENT,
        "max_concurrent_limit": MAX_CONCURRENT_LIMIT,
        "default_subdir": SETTINGS.get("default_subdir", ""),
        "form_prefs": SETTINGS["form_prefs"],
        "channel": SETTINGS["channel"],
        "cookies": COOKIES_FILE.exists(),
        "user_conf": USER_CONF.exists(),
        "auto_update": AUTO_UPDATE,
    }


# --------------------------------------------------------------------------- #
# Impostazioni globali e formati personalizzati
# --------------------------------------------------------------------------- #
def check_args(s: str, what: str) -> str:
    s = (s or "").strip()
    if s:
        if not ALLOW_EXTRA_ARGS:
            raise HTTPException(400, "Gli argomenti extra sono disabilitati (ALLOW_EXTRA_ARGS=false)")
        try:
            shlex.split(s)
        except ValueError as e:
            raise HTTPException(400, f"{what} non validi: {e}")
    return s


class SettingsBody(BaseModel):
    output_template: str = ""
    global_extra_args: str = ""
    max_concurrent: Optional[int] = None  # None = lascia invariato
    default_subdir: Optional[str] = None  # None = lascia invariato


@app.put("/api/settings")
async def put_settings(body: SettingsBody):
    tpl = body.output_template.strip()
    if tpl and ("/.." in "/" + tpl.replace("\\", "/") or tpl.startswith(("/", "\\"))):
        raise HTTPException(400, "Il template deve essere un percorso relativo alla cartella download")
    mc = body.max_concurrent
    if mc is not None and not 1 <= mc <= MAX_CONCURRENT_LIMIT:
        raise HTTPException(400, f"I download simultanei devono essere tra 1 e {MAX_CONCURRENT_LIMIT}")
    extra = check_args(body.global_extra_args, "Argomenti extra globali")
    if body.default_subdir is not None:
        SETTINGS["default_subdir"] = safe_subdir(body.default_subdir)
    SETTINGS["output_template"] = "" if tpl == OUTPUT_TEMPLATE else tpl
    SETTINGS["global_extra_args"] = extra
    if mc is not None:
        await set_concurrency(mc)
    save_settings()
    log(f"Impostazioni salvate (template: {effective_template()}, simultanei: {effective_concurrency()}, "
        f"sottocartella: {SETTINGS['default_subdir'] or '-'})",
        "info", "impostazioni")
    return {"ok": True, "output_template": effective_template(),
            "global_extra_args": SETTINGS["global_extra_args"],
            "max_concurrent": effective_concurrency(),
            "default_subdir": SETTINGS["default_subdir"]}


@app.put("/api/prefs")
async def put_prefs(body: dict[str, bool]):
    """Salva le spunte dei form appena cambiano (solo le chiavi di FORM_PREFS)."""
    bad = set(body) - set(FORM_PREFS)
    if bad:
        raise HTTPException(400, "Opzioni sconosciute: " + ", ".join(sorted(bad)))
    SETTINGS["form_prefs"].update(body)
    save_settings()
    return {"form_prefs": SETTINGS["form_prefs"]}


class CustomFormat(BaseModel):
    name: str
    format: str = ""
    sort: str = ""
    merge: str = ""
    audio_format: str = ""
    extra_args: str = ""


def find_custom(fid: str) -> Optional[dict]:
    return next((c for c in SETTINGS["custom_formats"] if c.get("id") == fid), None)


def clean_custom(body: CustomFormat) -> dict:
    d = {k: (getattr(body, k) or "").strip() for k in CustomFormat.model_fields}
    if not d["name"]:
        raise HTTPException(400, "Il nome è obbligatorio")
    if d["merge"] and d["merge"] not in MERGE_FORMATS:
        raise HTTPException(400, "Contenitore non valido")
    if d["audio_format"] and d["audio_format"] not in AUDIO_FORMATS:
        raise HTTPException(400, "Formato audio non valido")
    d["extra_args"] = check_args(d["extra_args"], "Argomenti extra")
    if not any(d[k] for k in ("format", "sort", "merge", "audio_format", "extra_args")):
        raise HTTPException(400, "Compila almeno un campo oltre al nome")
    return d


@app.get("/api/formats")
async def list_formats():
    return {"formats": SETTINGS["custom_formats"]}


@app.post("/api/formats")
async def create_format(body: CustomFormat):
    d = clean_custom(body)
    d["id"] = uuid.uuid4().hex[:8]
    SETTINGS["custom_formats"].append(d)
    save_settings()
    log(f"Formato creato: {d['name']}", "info", "formati")
    return d


@app.put("/api/formats/{fid}")
async def update_format(fid: str, body: CustomFormat):
    c = find_custom(fid)
    if not c:
        raise HTTPException(404, "Formato non trovato")
    c.update(clean_custom(body))
    save_settings()
    log(f"Formato modificato: {c['name']}", "info", "formati")
    return c


@app.delete("/api/formats/{fid}")
async def delete_format(fid: str):
    c = find_custom(fid)
    if not c:
        raise HTTPException(404, "Formato non trovato")
    SETTINGS["custom_formats"] = [x for x in SETTINGS["custom_formats"] if x.get("id") != fid]
    save_settings()
    log(f"Formato eliminato: {c.get('name')}", "info", "formati")
    return {"ok": True}


@app.post("/api/formats/{fid}/move")
async def move_format(fid: str, direction: int = 1):
    lst = SETTINGS["custom_formats"]
    i = next((n for n, c in enumerate(lst) if c.get("id") == fid), None)
    if i is None:
        raise HTTPException(404, "Formato non trovato")
    j = i + (1 if direction > 0 else -1)
    if 0 <= j < len(lst):
        lst[i], lst[j] = lst[j], lst[i]
        save_settings()
    return {"ok": True}


class NewJobs(BaseModel):
    urls: str
    preset: str = "best"
    format: str = ""
    subdir: str = ""
    template: str = ""
    playlist: bool = False
    embed_metadata: bool = False
    embed_thumbnail: bool = False
    embed_subs: bool = False
    extra_args: str = ""
    # solo per i link jav.guru: sigla del server ("SB", "VO"…; vuoto = il primo
    # che funziona) e se passare agli altri server quando quello scelto fallisce
    jav_server: str = ""
    jav_fallback: bool = True
    # risoluzione scelta dall'anteprima (altezza in pixel; None = decide il preset)
    height: Optional[int] = Field(None, ge=100, le=10000)


def safe_subdir(s: str) -> str:
    s = (s or "").strip().strip("/\\")
    if not s:
        return ""
    p = (DOWNLOAD_DIR / s).resolve()
    if p != DOWNLOAD_DIR and DOWNLOAD_DIR not in p.parents:
        raise HTTPException(400, "Sottocartella non valida")
    return str(p.relative_to(DOWNLOAD_DIR))


def validate_request(body: NewJobs) -> tuple[list[str], dict]:
    urls = [u.strip() for u in re.split(r"[\s,]+", body.urls) if u.strip()]
    if not urls:
        raise HTTPException(400, "Nessun URL inserito")
    custom = None
    if body.preset.startswith("c:"):
        custom = find_custom(body.preset[2:])
        if not custom:
            raise HTTPException(400, "Formato personalizzato non trovato (eliminato?)")
    elif body.preset not in PRESETS:
        raise HTTPException(400, "Preset sconosciuto")
    if body.preset == "custom" and not body.format.strip():
        raise HTTPException(400, "Specifica una stringa di formato")
    if body.extra_args.strip():
        if not ALLOW_EXTRA_ARGS:
            raise HTTPException(400, "Gli argomenti extra sono disabilitati")
        try:
            shlex.split(body.extra_args)
        except ValueError as e:
            raise HTTPException(400, f"Argomenti extra non validi: {e}")
    opts = body.model_dump(exclude={"urls"})
    # vuoto = sottocartella predefinita delle impostazioni; "/" = radice dei download
    raw = body.subdir.strip()
    if raw in ("/", "\\"):
        opts["subdir"] = ""
    else:
        opts["subdir"] = safe_subdir(raw) if raw else SETTINGS.get("default_subdir", "")
    opts["format"] = body.format.strip()
    opts["template"] = body.template.strip()
    opts["jav_server"] = body.jav_server.strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{0,12}", opts["jav_server"]):
        raise HTTPException(400, "Server di streaming non valido")
    if custom:
        opts["custom"] = dict(custom)  # copia: riprova/storico restano coerenti
    return urls, opts


@app.post("/api/jobs")
async def create_jobs(body: NewJobs):
    urls, opts = validate_request(body)
    created = []
    for u in urls:
        j = Job(u, dict(opts))
        enqueue(j)
        created.append(j.id)
    return {"created": created}


# --------------------------------------------------------------------------- #
# Anteprima (simulazione, nessun file scaricato)
# --------------------------------------------------------------------------- #
PREVIEW_MAX_URLS = 10
PREVIEW_MAX_ENTRIES = 300
PREVIEW_SEM = asyncio.Semaphore(3)


def _fmt_info(f: dict) -> dict:
    return {
        "id": f.get("format_id"),
        "ext": f.get("ext"),
        "resolution": f.get("resolution") or (f"{f['width']}x{f['height']}" if f.get("width") and f.get("height") else None),
        "vcodec": f.get("vcodec"),
        "acodec": f.get("acodec"),
        "fps": f.get("fps"),
        "tbr": f.get("tbr"),
        "abr": f.get("abr"),
        "note": f.get("format_note"),
        "size": f.get("filesize") or f.get("filesize_approx"),
    }


VCODEC_NAMES = (("avc", "H.264"), ("h264", "H.264"), ("hev", "H.265"), ("hvc", "H.265"),
                ("h265", "H.265"), ("vp09", "VP9"), ("vp9", "VP9"), ("vp8", "VP8"),
                ("av01", "AV1"), ("av1", "AV1"))


def _vcodec_name(v: Optional[str]) -> Optional[str]:
    v = (v or "").lower()
    for prefix, name in VCODEC_NAMES:
        if v.startswith(prefix):
            return name
    return v.split(".")[0] or None


def _resolutions(formats: list[dict]) -> list[dict]:
    """Risoluzioni video disponibili (una voce per altezza, dalla più alta)."""
    by_h: dict[int, dict] = {}
    for f in formats:
        h = f.get("height")
        if not isinstance(h, int) or h <= 0 or f.get("vcodec") == "none":
            continue  # solo audio, storyboard o altezza ignota
        r = by_h.setdefault(h, {"height": h, "width": None, "fps": None, "codecs": [],
                                "exts": [], "hdr": False, "size": None})
        if f.get("width"):
            r["width"] = max(r["width"] or 0, f["width"])
        if f.get("fps"):
            r["fps"] = max(r["fps"] or 0, f["fps"])
        c = _vcodec_name(f.get("vcodec"))
        if c and c not in r["codecs"]:
            r["codecs"].append(c)
        if f.get("ext") and f["ext"] not in r["exts"]:
            r["exts"].append(f["ext"])
        if (f.get("dynamic_range") or "SDR") != "SDR":
            r["hdr"] = True
        s = f.get("filesize") or f.get("filesize_approx")
        if s:
            r["size"] = max(r["size"] or 0, s)
    return sorted(by_h.values(), key=lambda r: -r["height"])


def _final_name(filename: Optional[str], opts: dict) -> Optional[str]:
    if not filename:
        return None
    p = Path(filename)
    ext = resolve_preset(opts)["ext"]
    if ext:
        p = p.with_suffix("." + ext)
    try:
        return str(p.resolve().relative_to(DOWNLOAD_DIR))
    except ValueError:
        return str(p)


def _read_first(p: Path) -> Optional[str]:
    try:
        for line in p.read_text("utf-8").splitlines():
            if line.strip():
                return line.strip()
    except FileNotFoundError:
        pass
    return None


async def preview_one(url: str, opts: dict) -> dict:
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    res: dict = {"url": url, "ok": False}
    media = None
    if jav.is_jav_url(url):
        try:
            media = await asyncio.to_thread(jav.resolve, url, opts.get("jav_server", ""),
                                            opts.get("jav_fallback", True))
        except jav.JavError as e:
            res["error"] = f"jav.guru: {e}"
            log(res["error"], "error", f"anteprima · {url}")
            return res
    fn_txt = TMP_DIR / f"preview-{uuid.uuid4().hex[:10]}.txt"
    cmd = ([str(YTDLP_BIN), "--no-colors", "-J", "--flat-playlist",
            "--print-to-file", "filename", str(fn_txt)]
           + common_args(opts, media) + ["--", media["url"] if media else url])
    try:
        res = await _preview_run(cmd, res, opts, fn_txt)
    finally:
        fn_txt.unlink(missing_ok=True)
    if media:
        res.update(server=media["server"], host=media["host"])
    if media and res.get("ok") and res.get("type") == "video" and not res.get("chosen_height"):
        # file diretto (es. DoodStream): l'estrattore generico non ne conosce
        # la risoluzione, la legge ffprobe dall'intestazione del file
        await _probe_into(res, media)
    if media and res.get("ok"):
        res["webpage_url"] = url
        res["thumbnail"] = res.get("thumbnail") or media.get("thumbnail")
        res["extractor"] = f"jav.guru · server {media['server']} ({media['host']})"
    return res


def _rate(r: Optional[str]) -> Optional[float]:
    try:
        n, d = (r or "").split("/")
        return round(int(n) / int(d), 2) if int(d) else None
    except ValueError:
        return None


async def _probe_into(res: dict, media: dict) -> None:
    """Completa l'anteprima (risoluzione, codec, dimensione) con ffprobe."""
    hdr = jav.http_headers(media)
    cmd = ["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", "-show_format",
           "-rw_timeout", "20000000", "-user_agent", hdr.pop("User-Agent"),
           "-headers", "".join(f"{k}: {v}\r\n" for k, v in hdr.items()), media["url"]]
    try:
        async with PREVIEW_SEM:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                stdin=asyncio.subprocess.DEVNULL, start_new_session=True)
            try:
                out, err = await asyncio.wait_for(proc.communicate(), 45)
            except asyncio.TimeoutError:
                os.killpg(proc.pid, signal.SIGKILL)
                raise RuntimeError("timeout")
        data = json.loads(out.decode("utf-8", "replace") or "{}")
    except Exception as e:  # anteprima comunque valida, solo senza risoluzione
        log(f"ffprobe non riuscito: {e}", "warn", f"anteprima · {res['url']}", echo=False)
        return
    streams = data.get("streams") or []
    v = next((s for s in streams if s.get("codec_type") == "video"
              and not (s.get("disposition") or {}).get("attached_pic")), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    size = _num((data.get("format") or {}).get("size"))
    if not v or not v.get("height"):
        if proc.returncode:
            log(f"ffprobe: {err.decode('utf-8', 'replace').strip()[:300]}", "warn",
                f"anteprima · {res['url']}", echo=False)
        return
    w, h = v.get("width"), v["height"]
    fps = _rate(v.get("avg_frame_rate")) or _rate(v.get("r_frame_rate"))
    hdr_on = v.get("color_transfer") in ("smpte2084", "arib-std-b67")
    ext = (res.get("selected") or [{}])[0].get("ext") or "mp4"
    res.update(chosen_height=h, size=res.get("size") or (int(size) if size else None),
               resolutions=[{"height": h, "width": w, "fps": fps, "exts": [ext], "hdr": hdr_on,
                             "codecs": [c for c in [_vcodec_name(v.get("codec_name"))] if c],
                             "size": int(size) if size else None}])
    sel = res.get("selected") or [{"id": "0", "ext": ext}]
    sel[0].update(resolution=f"{w}x{h}" if w else f"{h}p", fps=fps,
                  vcodec=v.get("codec_name") or sel[0].get("vcodec"),
                  acodec=(a or {}).get("codec_name") or sel[0].get("acodec") or "none",
                  abr=round(int(a["bit_rate"]) / 1000) if a and str(a.get("bit_rate", "")).isdigit() else sel[0].get("abr"),
                  size=sel[0].get("size") or (int(size) if size else None))
    res["selected"] = sel
    res["resolution"] = sel[0]["resolution"]


async def _preview_run(cmd: list[str], res: dict, opts: dict, fn_txt: Path) -> dict:
    url = res["url"]
    async with PREVIEW_SEM:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            stdin=asyncio.subprocess.DEVNULL, cwd=str(DOWNLOAD_DIR),
            env=dict(os.environ, NO_COLOR="1"), start_new_session=True)
        try:
            out, err = await asyncio.wait_for(proc.communicate(), 180)
        except asyncio.TimeoutError:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            res["error"] = "Timeout: l'analisi ha richiesto troppo tempo"
            log(res["error"], "error", f"anteprima · {url}")
            return res

    lines = [ANSI_RE.sub("", l).strip() for l in err.decode("utf-8", "replace").splitlines()]
    res["warnings"] = [l[8:].strip() for l in lines if l.startswith("WARNING:")][:20]
    errors = [l[6:].strip() for l in lines if l.startswith("ERROR:")]
    src = f"anteprima · {url}"
    for w in res["warnings"]:
        log(w, "warn", src, echo=False)
    try:
        info = json.loads(out.decode("utf-8", "replace") or "null")
    except json.JSONDecodeError:
        info = None
    if proc.returncode != 0 or not isinstance(info, dict):
        res["error"] = errors[-1] if errors else f"yt-dlp terminato con codice {proc.returncode}"
        log(res["error"], "error", src)
        return res

    log(f"Analisi completata: {info.get('title') or url} [{info.get('extractor_key')}]", "success", src, echo=False)
    res.update(ok=True, title=info.get("title"), uploader=info.get("uploader") or info.get("channel"),
               webpage_url=info.get("webpage_url") or url, extractor=info.get("extractor_key"))

    if info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if e]
        res.update(type="playlist", count=info.get("playlist_count") or len(entries),
                   entries=[{"title": e.get("title") or e.get("id"), "duration": e.get("duration"),
                             "url": e.get("url") or e.get("webpage_url"),
                             "uploader": e.get("uploader") or e.get("channel")}
                            for e in entries[:PREVIEW_MAX_ENTRIES]])
        return res

    req = info.get("requested_formats") or [info]
    sizes = [f.get("filesize") or f.get("filesize_approx") for f in req]
    total = sum(sizes) if all(sizes) else (info.get("filesize") or info.get("filesize_approx"))
    res.update(
        type="video",
        duration=info.get("duration"),
        thumbnail=info.get("thumbnail"),
        upload_date=info.get("upload_date"),
        is_live=bool(info.get("is_live")),
        filename=_final_name(info.get("filename") or info.get("_filename") or _read_first(fn_txt), opts),
        format=info.get("format"),
        resolution=info.get("resolution"),
        size=total,
        selected=[_fmt_info(f) for f in req],
        formats_count=len(info.get("formats") or []),
        resolutions=_resolutions(info.get("formats") or []),
        audio_only=resolve_preset(opts)["audio"],
        chosen_height=max((f.get("height") or 0 for f in req
                           if f.get("vcodec") != "none" and isinstance(f.get("height"), int)),
                          default=None) or None,
    )
    return res


@app.post("/api/preview")
async def preview(body: NewJobs):
    urls, opts = validate_request(body)
    if len(urls) > PREVIEW_MAX_URLS:
        raise HTTPException(400, f"Anteprima possibile per al massimo {PREVIEW_MAX_URLS} URL alla volta")
    await READY.wait()
    results = await asyncio.gather(*(preview_one(u, opts) for u in urls), return_exceptions=True)
    return {"results": [r if isinstance(r, dict) else {"url": u, "ok": False, "error": str(r)}
                        for u, r in zip(urls, results)]}


# --------------------------------------------------------------------------- #
# jav.guru: elenco dei server di streaming di ogni video (pagina JAV)
# --------------------------------------------------------------------------- #
class JavLookup(BaseModel):
    urls: str


@app.post("/api/jav/servers")
async def jav_servers(body: JavLookup):
    urls = list(dict.fromkeys(u.strip() for u in re.split(r"[\s,]+", body.urls) if u.strip()))
    if not urls:
        raise HTTPException(400, "Nessun URL inserito")
    if len(urls) > PREVIEW_MAX_URLS:
        raise HTTPException(400, f"Al massimo {PREVIEW_MAX_URLS} link alla volta")

    async def one(u: str) -> dict:
        if not jav.is_jav_url(u):
            return {"url": u, "ok": False, "error": "Non è un link di jav.guru"}
        try:
            r = await asyncio.to_thread(jav.list_servers, u)
        except jav.JavError as e:
            log(f"Ricerca server fallita: {e}", "error", f"jav · {u}")
            return {"url": u, "ok": False, "error": str(e)}
        log("Server trovati: " + ", ".join(f"{s['id']} ({s.get('host') or '?'})" for s in r["servers"]),
            "info", f"jav · {r.get('title') or u}", echo=False)
        return {**r, "ok": True, "url": u}

    return {"results": await asyncio.gather(*(one(u) for u in urls))}


class JavPreview(BaseModel):
    url: str
    servers: list[str]
    preset: str = "best"
    subdir: str = ""
    embed_metadata: bool = False


@app.post("/api/jav/preview")
async def jav_preview(body: JavPreview):
    """Anteprima di un video jav.guru su ciascuno dei server indicati (senza
    ripiego), per confrontarne risoluzione e dimensione prima di scegliere."""
    if not jav.is_jav_url(body.url.strip()):
        raise HTTPException(400, "Non è un link di jav.guru")
    servers = list(dict.fromkeys(s.strip().upper() for s in body.servers if s.strip()))
    if not servers or len(servers) > 8 or not all(re.fullmatch(r"[A-Z0-9]{1,12}", s) for s in servers):
        raise HTTPException(400, "Server di streaming non validi")
    _, opts = validate_request(NewJobs(urls=body.url, preset=body.preset, subdir=body.subdir,
                                       embed_metadata=body.embed_metadata, embed_thumbnail=False))
    await READY.wait()

    async def one(sid: str) -> dict:
        r = await preview_one(body.url.strip(), dict(opts, jav_server=sid, jav_fallback=False))
        return {**r, "server": sid}

    results = await asyncio.gather(*(one(s) for s in servers), return_exceptions=True)
    return {"results": [r if isinstance(r, dict) else {"server": s, "ok": False, "error": str(r)}
                        for s, r in zip(servers, results)]}


@app.get("/api/jobs")
async def list_jobs():
    jobs = sorted(JOBS.values(), key=lambda j: j.created, reverse=True)
    return {"jobs": [j.to_dict() for j in jobs], "updating": not READY.is_set()}


def get_job(job_id: str) -> Job:
    j = JOBS.get(job_id)
    if not j:
        raise HTTPException(404, "Download non trovato")
    return j


@app.get("/api/jobs/{job_id}")
async def job_detail(job_id: str):
    return get_job(job_id).to_dict(with_log=True)


@app.post("/api/jobs/{job_id}/cancel")
async def cancel_job(job_id: str):
    j = get_job(job_id)
    if j.status == "queued":
        j.status, j.finished = "cancelled", time.time()
        schedule_save()
        log("Rimosso dalla coda", "warn", j.src, job=j)
    elif j.status in ("running", "postprocessing"):
        j.cancel_requested = True
        log("Annullamento richiesto", "warn", j.src, job=j)
        await kill_job(j)
    return {"ok": True}


@app.post("/api/jobs/{job_id}/retry")
async def retry_job(job_id: str):
    old = get_job(job_id)
    if old.status in ("queued", "running", "postprocessing"):
        raise HTTPException(409, "Download ancora in corso")
    if old.status == "done":
        raise HTTPException(409, "Download già completato")
    j = Job(old.url, dict(old.opts))
    j.temp_files = list(old.temp_files)  # yt-dlp riprende dai .part: restano associati
    JOBS.pop(old.id, None)
    enqueue(j)
    return {"id": j.id}


def final_files() -> set[str]:
    return {f for j in JOBS.values() for f in j.files}


@app.delete("/api/jobs/{job_id}")
async def delete_job(job_id: str):
    j = get_job(job_id)
    if j.status in ("running", "postprocessing"):
        raise HTTPException(409, "Annulla prima il download")
    removed = cleanup_leftovers(j, final_files())
    j.status = "cancelled"
    JOBS.pop(job_id, None)
    schedule_save()
    return {"ok": True, "removed_files": removed}


@app.post("/api/jobs/clear")
async def clear_jobs(only_done: bool = False, kind: str = "all"):
    # kind: "done" = solo completati, "error" = errori e annullati, "all" = tutti i terminati
    if only_done:
        kind = "done"
    final = {"done": ("done",), "error": ("error", "cancelled")}.get(kind, ("done", "error", "cancelled"))
    keep = final_files()
    removed: list[str] = []
    for k in [k for k, j in JOBS.items() if j.status in final]:
        removed += cleanup_leftovers(JOBS[k], keep)
        JOBS.pop(k, None)
    schedule_save()
    return {"ok": True, "removed_files": removed}


@app.get("/api/jobs/{job_id}/files/{index}")
async def download_file(job_id: str, index: int):
    j = get_job(job_id)
    if index < 0 or index >= len(j.files):
        raise HTTPException(404, "File non trovato")
    p = (DOWNLOAD_DIR / j.files[index]).resolve()
    if DOWNLOAD_DIR not in p.parents or not p.is_file():
        raise HTTPException(404, "File non trovato (spostato o eliminato?)")
    return FileResponse(p, filename=p.name)


@app.get("/api/logs")
async def get_logs(after: int = 0, boot: str = "", detail: bool = False):
    """Righe del registro con seq > after. Se boot non coincide (riavvio) restituisce tutto.
    Con detail=1 include anche le righe di dettaglio (avanzamento per file, [debug])."""
    if boot != LOG_BOOT:
        after = 0
    entries = [e for e in APP_LOG if e["seq"] > after]
    if detail:
        entries += [e for e in DETAIL_LOG if e["seq"] > after]
        entries.sort(key=lambda e: e["seq"])
    return {"boot": LOG_BOOT, "limit": LOG_LIMIT, "entries": entries}


@app.delete("/api/logs")
async def clear_logs():
    APP_LOG.clear()
    DETAIL_LOG.clear()
    return {"ok": True}


@app.get("/api/version")
async def version(refresh: bool = False):
    channel = SETTINGS["channel"]
    inst = await installed_version(refresh=refresh)
    latest = await latest_version(channel, refresh=refresh)
    return {
        "installed": inst,
        "latest": latest,
        "channel": channel,
        "update_available": bool(inst and latest and _vtuple(latest) > _vtuple(inst)),
        "checked_at": _version_cache["ts"] or None,
        "updating": UPDATE_LOCK.locked(),
    }


class UpdateBody(BaseModel):
    channel: Optional[str] = None


@app.post("/api/update")
async def update(body: UpdateBody):
    if UPDATE_LOCK.locked():
        raise HTTPException(409, "Aggiornamento già in corso")
    if any(j.status in ("running", "postprocessing") for j in JOBS.values()):
        raise HTTPException(409, "Ci sono download in corso: attendi che finiscano o annullali")
    if body.channel in ("stable", "nightly") and body.channel != SETTINGS["channel"]:
        SETTINGS["channel"] = body.channel
        save_settings()
    return await do_update(SETTINGS["channel"])


@app.exception_handler(HTTPException)
async def http_exc(_: Request, exc: HTTPException):
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code,
                        headers=getattr(exc, "headers", None))


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=PORT, proxy_headers=True,
                forwarded_allow_ips="*", access_log=env_bool("ACCESS_LOG", False))
