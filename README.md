# KNOB: Noisebridge Radio

Internet radio station for the [Noisebridge](https://noisebridge.net) hackerspace, built with Liquidsoap and Icecast. Streams 24/7 with scheduled programming, live DJ override, and a web dashboard.

**Listen now:** [nthmost.com/nbradio](https://nthmost.com/nbradio/)

## Architecture

```
[DJ Software] ──Shoutcast──▶ [Liquidsoap:8005] ──▶ [Icecast:8000] ──▶ [Listeners]
                                    │    ▲
[Local Music] ──────────────────────┘    │ commands (queue/skip) over telnet :1234
     /media/radio/*                      │
                            track/DJ     │
                            events ──▶ [radio-api:8081] ◀── nowplaying page, terminal HUD,
                            (HTTP POST)                      KNOB panel, LED sign, FT display
```

**radio-api is the single owner of liquidsoap state and the only telnet client.**
Liquidsoap pushes an event to it on every track change and on DJ connect/disconnect;
everything that wants to know what's playing reads `GET :8081/api/now-playing`.
Don't add anything that polls liquidsoap's telnet port: read radio-api instead.

## Schedule

| Time | Show | Format |
|------|------|--------|
| 2am–10am | AUTODJ | Songs + callsigns + commercials |
| 10am–11am | Pandora's Box | Songs + callsigns + commercials |
| 11am–5pm | AUTODJ | Songs + callsigns + commercials |
| 5pm–6pm | Pandora's Box | Songs + callsigns + commercials |
| 6pm–10pm | AUTODJ | Songs + callsigns + commercials |
| 10pm–2am | Noisefloor | True random (dubstep/bass) |

A live DJ overrides the schedule at any time.

## Fallback Priority

1. **Live DJ** — Shoutcast/Icecast source client on port 8005
2. **Request queue** — tracks queued through radio-api (`POST /api/queue`, genre override)
3. **Scheduled Programming** — AUTODJ / Pandora's Box / Noisefloor
4. **Sample library** — small set on the internal disk (`/srv/radio/sample-library`), for when the music drive is missing
5. **Silence** — Last resort

## Live DJ Connection

Any Shoutcast/Icecast-compatible source client works (BUTT, Mixxx, OBS, Audio Hijack, etc.):

| Setting | Value |
|---------|-------|
| Host | `beyla:8005` |
| Mount | `/live` |
| Username | `nbradio` |
| Password | `nbradio` |

You must be on the Noisebridge network.

## Web Dashboard

A live "now playing" dashboard with an in-browser audio player:

- **Public:** https://nthmost.com/nbradio/
- **LAN:** http://beyla.local/nbradio/
- **API:** `GET /api/now-playing` (JSON)

Served by `nowplaying_web.py` (port 8080), a zero-dependency Python stdlib HTTP server. Its data comes from radio-api.

## Control API (radio-api)

`radio_api.py` on port 8081 (`radio-api.service`). `GET /` lists the endpoints; `GET /api/spec` is the OpenAPI spec.

| Endpoint | What |
|----------|------|
| `GET /api/now-playing` | Artist, title, file, remaining time, schedule slot, listeners, live-DJ state, genre override, queue depth |
| `POST /api/skip` | Skip the current track |
| `GET/POST/DELETE /api/queue` | Show / add to / clear the request queue |
| `GET/POST/DELETE /api/genre` | Genre override (keeps the queue fed from one genre) |
| `GET /api/genres`, `GET /api/search?q=` | Browse the genre index |
| `POST /api/events/track`, `POST /api/events/dj` | Sent by `radio.liq` only (localhost-only) |

How now-playing is kept current:
- **Track changes and DJ connect/disconnect** are pushed by `radio.liq` (`on_track`, harbor `on_connect`/`on_disconnect`), so radio-api never polls for them.
- **Remaining time** is the file's real duration (`ffprobe`) counted down from the track start. Liquidsoap's own estimate at the start of a track can be far off (about half the real length on some oggs). It's still used for live DJ sets.
- **`state_mode`** in the response is `push` normally. Right after radio-api starts it's `seeded`: radio-api did one telnet read so it has something to serve, and it switches to `push` at the next track. It also re-reads once if a track runs more than 30s past its expected end, in case an event was missed.

## Files

| File | Purpose |
|------|---------|
| `radio.liq` | Main Liquidsoap configuration (schedule, sources, output) |
| `radio.service` | Systemd service for Liquidsoap |
| `radio-listener.service` | Local ALSA audio output via MPV (drop-ins in `systemd/radio-listener.service.d/`: no ytdl, liquidsoap-level priority) |
| `systemd/radio-listener-watchdog.{sh,service}` | Restarts radio-listener if the jack's playback stalls (PCM hw_ptr stuck / not RUNNING for 20s) while icecast has a source. mpv can wedge holding the card without exiting, so `Restart=always` alone never fires. Logs: `journalctl -u radio-listener-watchdog` |
| `radio_api.py` | Control API and owner of now-playing state (port 8081) |
| `radio-api.service` | Systemd service for radio-api |
| `radio_common.py` | Shared helpers: schedule, Icecast status, telnet parsing (no third-party deps) |
| `nowplaying.py` | Terminal now-playing HUD (Rich), reads radio-api |
| `nowplaying_web.py` | Web dashboard (port 8080), reads radio-api |
| `nowplaying.service` | Systemd service for the web dashboard |
| `apache-nowplaying.conf` | Apache reverse proxy config snippet |
| `setup.sh` | Installation script |
| `generate_autodj_playlist.sh` | Scans audio files, generates AUTODJ playlist |

## Stream URLs

| URL | Access |
|-----|--------|
| `http://localhost:8000/stream.ogg` | On the server |
| `http://beyla.local:8000/stream.ogg` | LAN (direct) |
| `https://nthmost.com/nbradio/stream.ogg` | Public (proxied) |

## Contributing Music

Ask nthmost on the Noisebridge Discord for an account on beyla. Music goes in `/media/radio/` under the appropriate directory.

## Setup

```bash
./setup.sh
sudo systemctl enable --now radio.service radio-api radio-listener nowplaying.service
```

See `CLAUDE.md` for detailed service configuration, deployment steps, and implementation notes.
