"""Risolutore per jav.guru.

yt-dlp non conosce jav.guru né la maggior parte degli host di streaming che usa,
quindi qui si fa a mano la catena:

    pagina jav.guru -> pulsanti "STREAM XX" (iframe_url in base64)
    -> /searcho/?<k>r=<token> (redirect 302) -> pagina embed dell'host
    -> URL del flusso (m3u8 o mp4)

L'URL trovato viene poi scaricato da yt-dlp (estrattore generico) con Referer,
Origin e User-Agent dell'host. Si usano solo i pulsanti di streaming: i link di
download (K2S, Rapidgator…) non vengono mai considerati.

Solo libreria standard: le funzioni sono bloccanti, il backend le chiama con
asyncio.to_thread.
"""
from __future__ import annotations

import base64
import codecs
import html
import json
import random
import re
import string
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
# Alcuni host (LuluStream, MaxStream: player XFileSharing) legano il token del
# flusso agli header della richiesta della pagina embed: Accept-Language deve
# essere identico anche nelle richieste di yt-dlp e ffprobe, altrimenti 403.
ACCEPT_LANGUAGE = "en-US,en;q=0.9"
SITE = "https://jav.guru/"
TIMEOUT = 20
MAX_PAGE = 4 * 1024 * 1024
TITLE_MAX = 180
# host di solo download (a pagamento): mai usati, anche se comparissero tra i server
BLOCKED_HOSTS = ("k2s.cc", "keep2share", "rapidgator", "tezfiles", "fboom", "filejoker",
                 "nitroflare", "katfile", "ddownload", "uploaded", "turbobit", "mexa.sh")


# pulsanti di jav.guru da ignorare: non compaiono nella pagina JAV e non vengono
# provati nemmeno in automatico. Vuoto: LU e JK funzionano da quando yt-dlp
# manda lo stesso Accept-Language del resolver (vedi ACCEPT_LANGUAGE).
HIDDEN_SERVERS: tuple[str, ...] = ()

# classifica dei server, dal migliore: decide l'ordine in cui compaiono nella
# pagina JAV e l'ordine in cui li prova "Automatico" (e il fallback).
# DD = file originale (qualità più alta) e veloce; VI = 1080p più compresso,
# veloce; SB = 1080p meglio di VI ma lento; LU (LuluStream) e JK (MaxStream) =
# solo 720p ma veloci; VO = spesso solo 480p.
# I server non in classifica vanno in fondo, nell'ordine della pagina.
# La legenda con le stesse posizioni è in JAV_RANK di index.html.
SERVER_RANK = ("DD", "VI", "SB", "JK", "LU", "VO")


def server_rank(sid: str) -> int | None:
    """Posizione in classifica (1 = migliore), None se non classificato.
    SB2, SB3… prendono la posizione di SB."""
    base = re.sub(r"\d+$", "", sid)
    return SERVER_RANK.index(base) + 1 if base in SERVER_RANK else None


class JavError(Exception):
    pass


def host_of(url: str) -> str:
    try:
        return (urllib.parse.urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def is_jav_url(url: str) -> bool:
    h = host_of(url)
    return h == "jav.guru" or h.endswith(".jav.guru")


def is_blocked(url: str) -> bool:
    h = host_of(url)
    return any(b in h for b in BLOCKED_HOSTS)


def _origin(url: str) -> str:
    p = urllib.parse.urlsplit(url)
    return f"{p.scheme}://{p.netloc}"


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener()
_NOREDIR = urllib.request.build_opener(_NoRedirect)


def _request(url: str, referer: Optional[str] = None, data: Optional[bytes] = None,
             headers: Optional[dict] = None) -> urllib.request.Request:
    h = {"User-Agent": UA, "Accept-Language": ACCEPT_LANGUAGE}
    if referer:
        h["Referer"] = referer
    h.update(headers or {})
    return urllib.request.Request(url, data=data, headers=h)


def _get(url: str, referer: Optional[str] = None, data: Optional[bytes] = None,
         headers: Optional[dict] = None) -> tuple[str, str]:
    """Restituisce (URL finale dopo i redirect, testo della pagina)."""
    try:
        with _OPENER.open(_request(url, referer, data, headers), timeout=TIMEOUT) as r:
            return r.geturl(), r.read(MAX_PAGE).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        raise JavError(f"{host_of(url)} ha risposto HTTP {e.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise JavError(f"{host_of(url)} non raggiungibile ({getattr(e, 'reason', e)})") from None


def _redirect_target(url: str, referer: str) -> str:
    """Segue un solo redirect senza scaricare la pagina di destinazione."""
    try:
        with _NOREDIR.open(_request(url, referer), timeout=TIMEOUT) as r:
            body = r.read(MAX_PAGE).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        if e.code in (301, 302, 303, 307, 308) and e.headers.get("Location"):
            return urllib.parse.urljoin(url, e.headers["Location"])
        raise JavError(f"jav.guru ha risposto HTTP {e.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise JavError(f"jav.guru non raggiungibile ({getattr(e, 'reason', e)})") from None
    m = re.search(r"""<iframe[^>]+src=["'](https?://[^"']+)""", body)
    if m:
        return html.unescape(m.group(1))
    raise JavError("il server non indica nessun host di streaming")


# --------------------------------------------------------------------------- #
# Pagina jav.guru
# --------------------------------------------------------------------------- #
def _meta(page: str, prop: str) -> Optional[str]:
    m = (re.search(r'<meta[^>]+property="%s"[^>]+content="([^"]*)"' % re.escape(prop), page)
         or re.search(r'<meta[^>]+content="([^"]*)"[^>]+property="%s"' % re.escape(prop), page))
    return html.unescape(m.group(1)).strip() if m else None


def _clean_title(t: str) -> str:
    t = re.sub(r"\s+", " ", html.unescape(t)).strip()
    t = re.sub(r"\s*[-–⋆|]\s*Jav Guru.*$", "", t, flags=re.I)
    if len(t) > TITLE_MAX:
        t = t[:TITLE_MAX].rsplit(" ", 1)[0].rstrip(" ,.-") + "…"
    return t


def parse_page(url: str) -> dict:
    """Titolo, codice, copertina e pulsanti di streaming di una pagina video."""
    if not is_jav_url(url):
        raise JavError("non è un link di jav.guru")
    final, page = _get(url, referer=SITE)
    title = None
    m = re.search(r'<h1[^>]*class="[^"]*titl[^"]*"[^>]*>(.*?)</h1>', page, re.S)
    if m:
        title = re.sub(r"<[^>]+>", "", m.group(1))
    title = _clean_title(title or _meta(page, "og:title") or "") or None
    code = None
    if title and (m := re.match(r"\[([A-Za-z0-9]+(?:-[A-Za-z0-9]+)+)\]", title)):
        code = m.group(1).upper()
    pid = re.search(r"jav\.guru/(\d+)/", final)
    thumb = _meta(page, "og:image")
    if not thumb and (m := re.search(r'class="large-screenimg"[^>]*>\s*<img\b[^>]*?\bsrc="(https?://[^"]+)"', page)):
        thumb = html.unescape(m.group(1))

    servers: list[dict] = []
    seen: dict[str, int] = {}
    for m in re.finditer(r'<a\b[^>]*\bdata-localize="(\w+)"[^>]*>([^<]+)</a>', page):
        var, label = m.group(1), html.unescape(m.group(2)).strip()
        cfg = re.search(r"var\s+" + re.escape(var) + r"\s*=\s*(\{.*?\});", page)
        if not cfg:
            continue
        try:
            iframe = base64.b64decode(json.loads(cfg.group(1))["iframe_url"]).decode("utf-8", "replace")
        except (ValueError, KeyError, TypeError):
            continue
        if is_blocked(iframe):
            continue
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(iframe).query)
        key = next((k for k in q if re.fullmatch(r"[a-z]d", k) and re.fullmatch(r"[0-9a-f]+", q[k][0])), None)
        if not key:
            continue
        sid = re.sub(r"^STREAM\s*", "", label, flags=re.I).strip().upper() or var.upper()
        sid = re.sub(r"[^A-Z0-9]+", "", sid)[:12] or var.upper()[:12]
        if sid in HIDDEN_SERVERS:
            continue
        if sid in seen:  # stessa sigla due volte: SB, SB2…
            seen[sid] += 1
            sid = f"{sid}{seen[sid]}"
        else:
            seen[sid] = 1
        # la pagina /searcho/ ricompone l'iframe vero con il token invertito
        gate = f"{SITE}searcho/?{key[0]}r={q[key][0][::-1]}"
        servers.append({"id": sid, "label": label, "gate": gate})

    if not servers:
        raise JavError("nessun server di streaming trovato nella pagina")
    servers.sort(key=lambda x: server_rank(x["id"]) or len(SERVER_RANK) + 1)  # stabile
    return {"url": final, "title": title, "code": code, "post_id": pid.group(1) if pid else None,
            "thumbnail": thumb, "servers": servers}


def list_servers(url: str) -> dict:
    """Come parse_page, più l'host di ogni server (senza aprire le pagine embed)."""
    info = parse_page(url)

    def host(s: dict) -> dict:
        try:
            target = _redirect_target(s["gate"], info["url"])
            return {"id": s["id"], "label": s["label"], "rank": server_rank(s["id"]),
                    "host": host_of(target), "blocked": is_blocked(target)}
        except JavError as e:
            return {"id": s["id"], "label": s["label"], "rank": server_rank(s["id"]),
                    "host": None, "error": str(e)}

    with ThreadPoolExecutor(6) as ex:
        servers = [s for s in ex.map(host, info["servers"]) if not s.get("blocked")]
    return {k: info[k] for k in ("url", "title", "code", "thumbnail")} | {"servers": servers}


# --------------------------------------------------------------------------- #
# Host di streaming
# --------------------------------------------------------------------------- #
def _unpack(src: str) -> Optional[str]:
    """Decodifica il classico eval(function(p,a,c,k,e,d){…}) di Dean Edwards."""
    m = re.search(r"\}\s*\(\s*'(.*)'\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*'(.*?)'\.split\('\|'\)", src, re.S)
    if not m:
        return None
    p, a, c, k = m.group(1), int(m.group(2)), int(m.group(3)), m.group(4).split("|")
    digits = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
    if not 2 <= a <= len(digits):
        return None

    def enc(n: int) -> str:
        s = ""
        while True:
            s = digits[n % a] + s
            n //= a
            if not n:
                return s

    table = {enc(i): (k[i] if i < len(k) and k[i] else enc(i)) for i in range(c)}
    return re.sub(r"\b\w+\b", lambda x: table.get(x.group(0), x.group(0)), p.replace("\\'", "'"))


def _unpack_all(page: str) -> str:
    parts = page.split("eval(function(p,a,c,k,e,d)")
    return "\n".join(u for chunk in parts[1:] if (u := _unpack(chunk)))


_MEDIA_RE = re.compile(r"""(?:https?:)?(?://|\\/\\/)[^\s"'<>()]+?\.(?:m3u8|mp4|txt)(?:\?[^\s"'<>()]*)?(?=["'\s])"""
                       r"""|(?<=["'])/[^\s"'<>()]+?\.m3u8(?:\?[^\s"'<>()]*)?(?=["'])""")


def _find_media(text: str, base: str) -> Optional[str]:
    found: list[tuple[str, bool]] = []
    for m in _MEDIA_RE.finditer(text):
        u = m.group(0).replace("\\/", "/")
        if (u.endswith(".txt") or ".txt?" in u) and "/master" not in u:
            continue
        if re.search(r"\.(?:jpe?g|png|webp|vtt|srt)\b", u, re.I):
            continue
        found.append((urllib.parse.urljoin(base, u), u.startswith("/") and not u.startswith("//")))
    if not found:
        return None
    # prima gli m3u8 "master", poi gli URL assoluti (CDN) rispetto a quelli relativi all'host
    found.sort(key=lambda x: (".m3u8" not in x[0], "master" not in x[0], x[1]))
    return found[0][0]


def _voe(url: str, page: str) -> Optional[dict]:
    m = re.search(r'<script type="application/json">\s*(\[.*?\])\s*</script>', page, re.S)
    if not m:
        return None
    try:
        t = codecs.decode(json.loads(m.group(1))[0], "rot13")
        for junk in ("@$", "^^", "~@", "%?", "*~", "!!", "#&"):
            t = t.replace(junk, "")
        t = base64.b64decode(t).decode("latin-1")
        t = "".join(chr(ord(ch) - 3) for ch in t)[::-1]
        d = json.loads(base64.b64decode(t))
    except Exception:
        raise JavError("VOE: formato della pagina cambiato") from None
    src = d.get("source") or d.get("direct_access_url")
    if not src:
        raise JavError("VOE: nessun flusso nella pagina")
    return {"url": src}


def _dood(url: str, page: str) -> Optional[dict]:
    m = re.search(r"""['"](/pass_md5/[^'"]+)['"]""", page)
    if not m:
        return None
    tok = re.search(r"token=(\w+)&expiry", page)
    _, base = _get(_origin(url) + m.group(1), referer=url)
    base = base.strip()
    if not base.startswith("http"):
        raise JavError("DoodStream: link non valido (riprova)")
    rnd = "".join(random.choices(string.ascii_letters + string.digits, k=10))
    return {"url": f"{base}{rnd}?token={tok.group(1) if tok else ''}&expiry={int(time.time() * 1000)}"}


def _vidara(url: str, page: str) -> Optional[dict]:
    if "/api/stream" not in page or "filecode" not in page:
        return None
    code = urllib.parse.urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]
    body = json.dumps({"filecode": code, "device": "desktop", "codecs": {}}).encode()
    _, txt = _get(_origin(url) + "/api/stream", referer=url, data=body,
                  headers={"Content-Type": "application/json", "Origin": _origin(url)})
    try:
        src = json.loads(txt).get("streaming_url")
    except (ValueError, AttributeError):
        src = None
    if not src:
        raise JavError("Vidara: nessun flusso disponibile")
    return {"url": src}


def _streamtape(url: str, page: str) -> Optional[dict]:
    m = re.search(r"""getElementById\(['"](?:robot|norobot|ideoo)link['"]\)\.innerHTML\s*=\s*"""
                  r"""['"]([^'"]+)['"]\s*\+\s*\(?['"]([^'"]+)['"]\)?((?:\.substring\(\d+\))*)""", page)
    if not m:
        return None
    tail = m.group(2)
    for n in re.findall(r"\d+", m.group(3)):
        tail = tail[int(n):]
    src = m.group(1) + tail
    src = ("https:" + src) if src.startswith("//") else src
    return {"url": src + ("&" if "?" in src else "?") + "stream=1"}


def _generic(url: str, page: str) -> Optional[dict]:
    src = _find_media(_unpack_all(page) + "\n" + page, url)
    return {"url": src} if src else None


_RESOLVERS = (_voe, _dood, _vidara, _streamtape, _generic)
_GONE_RE = re.compile(r"file (?:was|has been) (?:deleted|removed)|file not found|video not found|"
                      r"no such file|file is no longer available|has been removed", re.I)


def resolve_embed(embed_url: str) -> dict:
    final, page = _get(embed_url, referer=SITE)
    # alcuni host (VOE) rimandano a un altro dominio via JavaScript
    m = re.search(r"""window\.location\.href\s*=\s*['"](https?://[^'"]+)['"]""", page)
    if m and len(page) < 20000 and "application/json" not in page:
        final, page = _get(m.group(1), referer=SITE)
    for fn in _RESOLVERS:
        r = fn(final, page)
        if r:
            r.setdefault("referer", final)
            return r
    if _GONE_RE.search(page[:200000]):
        raise JavError("video rimosso dall'host")
    raise JavError("flusso non trovato nella pagina (host non supportato o cambiato)")


# --------------------------------------------------------------------------- #
# API usate dal backend
# --------------------------------------------------------------------------- #
def resolve(url: str, server: str = "", fallback: bool = True, exclude: tuple = ()) -> dict:
    """Trova l'URL del flusso. `server` vuoto = il primo che funziona.
    `exclude`: server già provati (falliti in yt-dlp) da saltare.

    Restituisce url, referer, title, code, thumbnail, server, host e
    `attempts` (gli errori dei server provati prima di quello riuscito).
    """
    info = parse_page(url)
    order = [s for s in info["servers"] if s["id"] not in exclude]
    server = (server or "").upper()
    if server:
        chosen = [s for s in order if s["id"] == server]
        if not chosen and not fallback:
            ids = ", ".join(s["id"] for s in order)
            raise JavError(f"il server {server} non è disponibile per questo video (disponibili: {ids})")
        order = chosen + ([s for s in order if s["id"] != server] if fallback else [])
    attempts: list[str] = []
    for s in order:
        try:
            target = _redirect_target(s["gate"], info["url"])
            if is_blocked(target):
                continue
            r = resolve_embed(target)
        except JavError as e:
            attempts.append(f"{s['id']}: {e}")
            continue
        return {**r, "page": info["url"], "title": info["title"], "code": info["code"],
                "post_id": info["post_id"],
                "thumbnail": info["thumbnail"], "server": s["id"], "host": host_of(target),
                "attempts": attempts}
    if not attempts:
        raise JavError("nessun altro server di streaming da provare")
    raise JavError("nessun server di streaming funzionante (" + "; ".join(attempts) + ")")


def http_headers(media: dict) -> dict:
    """Header da usare per leggere il flusso fuori da yt-dlp (es. ffprobe)."""
    return {"Referer": media["referer"], "Origin": _origin(media["referer"]), "User-Agent": UA,
            "Accept-Language": ACCEPT_LANGUAGE}


def ytdlp_args(media: dict, embed_metadata: bool = False) -> list[str]:
    """Header dell'host e titolo/id presi da jav.guru (l'estrattore generico
    altrimenti chiamerebbe il file "master").

    Con `embed_metadata` (--embed-metadata già nel comando) il Fixup viene saltato:
    il passaggio [Metadata] di ffmpeg converte comunque il flusso HLS (MPEG-TS) in
    MP4, così il file viene riscritto una volta sola invece di due. Senza metadati
    il Fixup resta attivo, altrimenti il file resterebbe un TS con estensione .mp4.
    """
    args = ["--referer", media["referer"],
            "--add-header", "Origin:" + _origin(media["referer"]),
            "--add-header", "User-Agent:" + UA,
            # deve coincidere con quello del resolver (token legato agli header)
            "--add-header", "Accept-Language:" + ACCEPT_LANGUAGE,
            # un eventuale --throttled-rate globale farebbe riestrarre all'infinito
            # (l'URL è già risolto e questi host sono spesso lenti): disattivato
            "--throttled-rate", "0"]
    if media.get("title"):
        args += ["--replace-in-metadata", "title", "(?s).+", media["title"].replace("\\", "\\\\")]
    vid = media.get("code") or media.get("post_id")
    if vid:
        args += ["--replace-in-metadata", "id", "(?s).+", vid]
    if embed_metadata:
        args += ["--fixup", "never"]
        if media.get("page"):
            # il commento sarebbe l'URL del flusso, col token (e l'IP) del download
            args += ["--parse-metadata", "id:(?P<meta_comment>.+)",
                     "--replace-in-metadata", "meta_comment", "(?s).+",
                     media["page"].replace("\\", "\\\\")]
    return args
