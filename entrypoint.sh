#!/bin/sh
set -e

PUID="${PUID:-1000}"
PGID="${PGID:-1000}"
UMASK="${UMASK:-022}"

if [ "$(id -u)" = "0" ]; then
    echo "[init] Utente app -> PUID=${PUID} PGID=${PGID} UMASK=${UMASK}"
    groupmod -o -g "$PGID" app
    usermod -o -u "$PUID" -g "$PGID" app >/dev/null

    mkdir -p "${CONFIG_DIR:-/config}" "${DOWNLOAD_DIR:-/downloads}"
    chown -R app:app "${CONFIG_DIR:-/config}"

    # Il venv di yt-dlp deve essere scrivibile per l'aggiornamento dalla GUI
    if [ "$(stat -c %u:%g "${YTDLP_VENV:-/opt/ytdlp}")" != "${PUID}:${PGID}" ]; then
        echo "[init] Imposto i permessi su ${YTDLP_VENV:-/opt/ytdlp}"
        chown -R app:app "${YTDLP_VENV:-/opt/ytdlp}"
    fi

    # Cartella download vuota e non scrivibile (es. volume Docker nuovo): la assegno all'utente
    if ! gosu app:app test -w "${DOWNLOAD_DIR:-/downloads}" && [ -z "$(ls -A "${DOWNLOAD_DIR:-/downloads}")" ]; then
        chown app:app "${DOWNLOAD_DIR:-/downloads}"
    fi
    if ! gosu app:app test -w "${DOWNLOAD_DIR:-/downloads}"; then
        echo "[init] ATTENZIONE: ${DOWNLOAD_DIR:-/downloads} non è scrivibile da ${PUID}:${PGID}."
        echo "[init] Esegui sull'host: chown -R ${PUID}:${PGID} <cartella-download>"
    fi

    umask "$UMASK"
    exec gosu app:app "$@"
fi

# Container avviato già come utente non-root (opzione "user:")
umask "$UMASK"
exec "$@"
