# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Overview

Self-hosted web GUI for yt-dlp, shipped as a Docker container. Three source files hold all the logic:
- `app/main.py`: FastAPI backend (no package structure).
- `app/jav.py`: stdlib-only resolver for jav.guru links, imported by `main.py` as a plain module.
- `app/static/index.html`: the whole frontend (vanilla HTML/CSS/JS in one file, no build step, no framework).

The UI, log messages, API error messages and README are in **Italian**. Keep new user-facing text in Italian.

There are no tests, linters or build tooling configured.

## Commands

```bash
# Build and run (the app is meant to run inside the container)
docker compose up -d --build

# Force a fresh yt-dlp download at build time (bypasses layer cache)
docker compose build --build-arg CACHEBUST=$(date +%s) && docker compose up -d

docker compose logs -f yt-dlp-webgui
```

Running outside Docker is possible (`pip install -r requirements.txt && python app/main.py`), but you have to set `DOWNLOAD_DIR`, `CONFIG_DIR` and `YTDLP_VENV`, since the defaults are `/downloads`, `/config` and `/opt/ytdlp`. The code expects `$YTDLP_VENV/bin/yt-dlp`. Job cancellation uses `os.killpg` and `start_new_session`, so it is POSIX-only and does not work on native Windows.

## Architecture

**Two separate venvs.** `/opt/app` holds FastAPI/uvicorn and is owned by root. `/opt/ytdlp` holds yt-dlp and is owned by PUID:PGID. yt-dlp always runs as a **subprocess** (never imported), so the in-GUI update (`pip install -U` inside `/opt/ytdlp`) takes effect for the next download without a restart. `entrypoint.sh` remaps the `app` user to PUID/PGID, chowns `/config` and the yt-dlp venv, then drops privileges with `gosu`.

**Job pipeline (`main.py`).**
- `JOBS` (in-memory dict) plus an `asyncio.Queue` consumed by a single `dispatcher()`. It starts each job as its own task once a slot is free. Slots are tracked with the `SLOTS` condition and the `ACTIVE` counter. The limit comes from `effective_concurrency()` (the settings override, else the env var), is re-read for every slot, and changes take effect at runtime through `set_concurrency()`.
- `READY` (an `asyncio.Event`) is cleared during a yt-dlp update. Workers and previews wait on it. `/api/update` refuses to run while any job is running.
- `build_command` → `common_args` assembles the yt-dlp CLI. Argument order matters, because the last one wins: base options and cookies/conf from `/config` → global extra args (settings) → format/preset args → embed flags → per-download extra args.
- Progress parsing: yt-dlp runs with a custom `--progress-template` whose lines are prefixed with `[[P]]` and pipe-separated. `handle_line` parses those lines. Lines starting with the post-processor prefixes (`[Merger]`, `[ExtractAudio]`, …) switch the status to `postprocessing`. Final file paths come from `--print-to-file after_move:filepath` into `/config/tmp/<id>.files`.
- History is persisted to `/config/history.json` through a debounced `schedule_save()` (1 s) and `atomic_write`. Jobs that were running when the container restarted are loaded back as `error`.

**Presets and custom formats share one schema** (`format`, `sort`, `merge`, `audio_format`, `extra_args`). Built-in `PRESETS` are expressed as these same fields, and `resolve_preset` turns either kind into CLI args plus the expected final extension. A preset key `c:<id>` refers to a custom format. When a job is created, the custom format is copied into `opts["custom"]` so retries and history stay consistent even if the format is later edited or deleted. **`cfArgs()` in `index.html` mirrors `custom_format_args()` in `main.py`** to show the command preview. Keep the two in sync.

**Preview** (`/api/preview`) runs yt-dlp with `-J --flat-playlist` and the same `common_args`, with no download. It is capped at 10 URLs and 3 concurrent runs. For single videos it also returns `resolutions` (one entry per height, from `formats`) and `chosen_height`. Clicking a resolution in the dialog sets the optional job opt `height` and re-runs the preview. `common_args` turns `height` into an `-f` with an exact-height filter (falling back to `<=`), placed after the preset args, so the preset's sort and merge still apply. It is ignored for audio-only presets.

**jav.guru (`jav.py`, page JAV).** yt-dlp supports neither jav.guru nor its streaming hosts, so `jav.resolve` walks the chain by hand: post page → `STREAM XX` buttons (`iframe_url` in base64) → `/searcho/?<k>r=<reversed token>` (302) → host embed page → m3u8/mp4 URL. Host handlers detect the page by content, not by domain: VOE JSON, DoodStream `pass_md5`, Vidara `/api/stream`, Streamtape `robotlink` (untested), else P.A.C.K.E.R. unpack plus an m3u8 search. Only streaming buttons are used; `BLOCKED_HOSTS` (K2S, Rapidgator…) are never used, and servers listed in `HIDDEN_SERVERS` (currently empty) are dropped in `parse_page`, so they are neither listed nor tried. The XFileSharing hosts (LU = LuluStream, JK = MaxStream) bind the stream token to the request headers of the embed page. So `Accept-Language` must be identical in the resolver (`_request`), in yt-dlp (`ytdlp_args`) and in ffprobe (`http_headers`), all of which use `ACCEPT_LANGUAGE`; otherwise the stream returns 403. `SERVER_RANK` (DD, VI, SB, JK, LU, VO) sorts the servers in `parse_page`, so both the UI list and the auto/fallback order follow it; `/api/jav/servers` also returns each server's `rank`. The legend text lives in `JAV_RANK` in `index.html`: keep the two in sync. On first resolution `jav_unique_title` adds " (n)" to the title when a file with that name (including partials, excluding the job's own `temp_files`) exists in the target dir or a running job uses it; the result is stored in `opts["jav_title"]` so server fallback and retries reuse the same name. Resolution happens in `run_job` at run time (stream tokens expire, so retries re-resolve), through `asyncio.to_thread`. The media URL is then passed to yt-dlp with `jav.ytdlp_args` (Referer/Origin/UA, `--throttled-rate 0`, title and id from jav.guru through `--replace-in-metadata`). These are placed after the embed flags and before the per-download extra args. When `embed_metadata` is on, `ytdlp_args` also adds `--fixup never` (the `[Metadata]` ffmpeg pass already remuxes the HLS MPEG-TS into MP4, so the file is rewritten once instead of twice) and sets the `comment` tag to the jav.guru page (`media["page"]`) instead of the tokenized stream URL. Without `embed_metadata` the fixup must stay on, or the file would remain a TS named `.mp4`. Job opts `jav_server` (empty = auto) and `jav_fallback`: if yt-dlp fails *before writing any file* (`temp_files` unchanged), `run_job` retries with the next server. `/api/jav/servers` lists the servers and their hosts for the UI. `/api/jav/preview` runs `preview_one` once per requested server (`jav_fallback` off), so the JAV page can compare resolution and size per server. Clicking a row in that table selects the server. Direct-file hosts (DoodStream) give the generic extractor no height, so `preview_one` falls back to `_probe_into`. That runs `ffprobe` on the media URL with `jav.http_headers(media)` to fill in resolution, codecs and size.

**Settings** live in `/config/settings.json`: channel (stable/nightly), output template override (an empty value means the `OUTPUT_TEMPLATE` env var applies), `max_concurrent` override (`null` means the env var applies), `default_subdir` (used when a job's subdir is empty; a job subdir of `/` forces the download root), global extra args and custom formats. They also hold `form_prefs`, the remembered checkboxes (`playlist`, `embed_metadata`, `embed_thumbnail`, `embed_subs`, `jav_meta`). The allowed keys and their defaults (all `false`) are in `FORM_PREFS`. The frontend saves each click through `PUT /api/prefs` and applies the values from `/api/config` (`PREFS` in `index.html`), not from localStorage. They are loaded once at import into the module-level `SETTINGS`.

**Frontend.** It polls `api/jobs` every 1.5 s and has no websockets. It uses **relative URLs only** (`fetch("api/" + path)`) so the app works behind a reverse proxy on a sub-path. Never introduce absolute `/api/...` paths.

## Constraints to preserve

- Path safety: `safe_subdir`, the template check in `put_settings`, and `download_file` all verify that resolved paths stay inside `DOWNLOAD_DIR`.
- Extra args (which can include `--exec`) must stay gated by `ALLOW_EXTRA_ARGS` everywhere they are accepted. Validate them with `shlex.split` before storing.
- Optional HTTP Basic auth is a middleware (`AUTH_USERNAME`/`AUTH_PASSWORD`). `/api/health` is exempt because the Docker HEALTHCHECK uses it.
- `.gitattributes` forces LF for `*.sh` and `Dockerfile`, and the Dockerfile also strips CR from `entrypoint.sh`. This matters because development happens on Windows.
