# Deno: runtime JavaScript richiesto da yt-dlp per YouTube
FROM denoland/deno:bin AS deno

FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PUID=1000 \
    PGID=1000 \
    UMASK=022 \
    TZ=Europe/Rome \
    HOME=/config \
    PORT=8080 \
    DOWNLOAD_DIR=/downloads \
    CONFIG_DIR=/config \
    YTDLP_VENV=/opt/ytdlp

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg gosu tini ca-certificates tzdata \
 && rm -rf /var/lib/apt/lists/*

COPY --from=deno /deno /usr/local/bin/deno

RUN groupadd -g 1000 app \
 && useradd -u 1000 -g app -d /config -M -s /bin/sh app

# Venv dell'applicazione web (di proprietà di root, non cambia)
COPY requirements.txt /tmp/requirements.txt
RUN python -m venv /opt/app \
 && /opt/app/bin/pip install -r /tmp/requirements.txt \
 && rm /tmp/requirements.txt

# Venv separato per yt-dlp: viene reso scrivibile dall'utente PUID/PGID
# così il pulsante "Aggiorna" della GUI può aggiornarlo.
# Cambia CACHEBUST per forzare il download dell'ultima versione in fase di build.
ARG CACHEBUST=0
RUN echo "cachebust: ${CACHEBUST}" \
 && python -m venv /opt/ytdlp \
 && /opt/ytdlp/bin/pip install -U pip \
 && /opt/ytdlp/bin/pip install -U "yt-dlp[default,curl-cffi]" \
 && /opt/ytdlp/bin/yt-dlp --version \
 && chown -R 1000:1000 /opt/ytdlp

COPY app /app
COPY entrypoint.sh /entrypoint.sh
RUN sed -i 's/\r$//' /entrypoint.sh && chmod +x /entrypoint.sh \
 && mkdir -p /config /downloads

VOLUME ["/config", "/downloads"]
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
  CMD /opt/app/bin/python -c "import os,urllib.request;urllib.request.urlopen('http://127.0.0.1:%s/api/health' % os.environ.get('PORT','8080'), timeout=4)" || exit 1

ENTRYPOINT ["/usr/bin/tini", "--", "/entrypoint.sh"]
CMD ["/opt/app/bin/python", "/app/main.py"]
