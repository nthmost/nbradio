# KNOB: Noisebridge Radio

Internet radio station built with Liquidsoap and Icecast.

## Architecture

```
[DJ Client] ──Shoutcast──▶ [Liquidsoap:8005] ──▶ [Icecast:8000] ──▶ [Listeners]
                                │
[Local Files] ──────────────────┘
     /media/radio/*
                                │
[SomaFM Synphaera] ─────────────┘ (emergency fallback)
```

## Services

| Service | Port | User | Description |
|---------|------|------|-------------|
| icecast2 | 8000 | icecast2 | Stream server, serves `/stream.ogg` |
| liquidsoap | 8005 (DJ), 1234 (telnet) | liquidsoap | Audio routing, mixing, and scheduling |
| radio-listener | - | radio | Outputs stream to local ALSA sound card |
| knob-panel | 8082 | nthmost | **Primary public-facing KNOB panel** — FastAPI + SSE systems monitor. Repo: `~/projects/git/knob-conductor-panel/` |
| nowplaying | 8080 | radio | Secondary dashboard and JSON API (legacy `/nbradio/` path) |

## Public URLs

**`knob-panel` (port 8082) is the canonical KNOB UI.** It serves the root of:
- `https://knob.nthmost.net/` — public
- `https://knob.nthmost.com/` — public alias
- `http://beyla.local:8082/` — LAN direct

Do NOT replace these with the nowplaying dashboard (port 8080). The nowplaying
dashboard lives at the deprecated `/nbradio/` path and is a separate, simpler service.

## Now-playing state (who owns what)

**radio-api (:8081) is the single owner of liquidsoap state.** radio.liq pushes
events to it over HTTP (localhost only): `POST /api/events/track` on every track
change (artist/title/filename/remaining) and `POST /api/events/dj` on harbor
connect/disconnect (+ one "disconnected" at startup). radio-api serves
`GET /api/now-playing`; the nowplaying page, the KNOB panel and the LED sign
(`knob-sign` on beyla) all read that. **Nothing polls telnet for state.**

Telnet `:1234` is for commands (queue push/flush, skip), and **radio-api is its
only client**; everything else (panel, nowplaying page + terminal HUD, LED sign,
ft-nowplaying) reads radio-api. radio-api reads state over telnet only to seed:
once at startup (`state_mode: "seeded"`, flips to `"push"` on the first event)
and once if a track is >30s overdue (missed event), each at most every 30s.
Shared helpers (schedule, Icecast, telnet parsing) live in `radio_common.py`
(no third-party deps; radio-api runs on system python).

## nowplaying Dashboard

`nowplaying_web.py` serves a dark-themed live dashboard with an in-browser audio player.
Intentionally preserved at the `/nbradio/` path — useful as a lightweight fallback view.

- **Public URL**: `https://nthmost.com/nbradio/`
- **LAN URL**: `http://beyla.local/nbradio/`
- **API endpoint**: `GET /api/now-playing` (JSON, 1.5s cache; proxies radio-api)
- **Deployed to**: `/home/radio/nbradio/` (copied from repo)
- **Service**: `nowplaying.service` on port 8080
- **Apache proxy**: both nthmost.com and beyla.local proxy `/nbradio/` → port 8080, `/nbradio/stream.ogg` → Icecast port 8000

After editing `nowplaying_web.py` or `nowplaying.py`:
```bash
sudo cp nowplaying.py nowplaying_web.py /home/radio/nbradio/
sudo chown radio:radio /home/radio/nbradio/nowplaying.py /home/radio/nbradio/nowplaying_web.py
sudo systemctl restart nowplaying.service
```

## Schedule (24-hour)

| Time | Source | Format |
|------|--------|--------|
| 2am-10am | AUTODJ | 2 songs / callsign (x5) / 2 songs / commercial |
| 10am-11am | Pandora's Box | 2 songs / callsign (x5) / 2 songs / commercial |
| 11am-5pm | AUTODJ | 2 songs / callsign (x5) / 2 songs / commercial |
| 5pm-6pm | Pandora's Box | 2 songs / callsign (x5) / 2 songs / commercial |
| 6pm-10pm | AUTODJ | 2 songs / callsign (x5) / 2 songs / commercial |
| 10pm-2am | Noisefloor | true random |

DJ input overrides the schedule at any time.

## Fallback Priority

1. **DJ Input** - Live DJ via Shoutcast/Icecast source client on port 8005
2. **Scheduled Programming** - Time-based rotation (AUTODJ / Pandora's Box / Noisefloor)
3. **SomaFM Synphaera** - Internet radio fallback (ambient/electronic)
4. **Silence** - Last resort

## Credentials

Credentials are stored in a `.env` file and read via environment variables:
- `DJ_USER` / `DJ_PASSWORD` - DJ harbor input credentials
- `ICECAST_PASSWORD` - Icecast source password

See `.env.example` for the template.

## Configuration Files

| File | Location (deployed) | Description |
|------|---------------------|-------------|
| radio.liq | /etc/liquidsoap/radio.liq | Main Liquidsoap config |
| radio-listener.service | /etc/systemd/system/radio-listener.service | Local audio output service |
| radio.service | /etc/systemd/system/radio.service | Liquidsoap systemd service |
| nowplaying.service | /etc/systemd/system/nowplaying.service | Web dashboard service |
| nowplaying.py, nowplaying_web.py | /home/radio/nbradio/ | Dashboard Python files |
| apache-nowplaying.conf | (reference) | Apache proxy config snippet |
| generate_autodj_playlist.sh | /media/radio/scripts/ | Scans all audio, generates AUTODJ playlist |

## AUTODJ Playlist Generation

AUTODJ pulls short songs (30s-10min) from the entire `/media/radio/` drive. The playlist
is pre-generated by `generate_autodj_playlist.sh` which runs as `ExecStartPre` on each
service restart. It excludes callsigns, commercials, promos, sound effects, and long-form
content (mixes, podcasts, live recordings).

Current pool: ~1882 tracks from AUTODJ/songs, MOBCOIN_DEEP_DUBSTEAP, pandoras_box/songs,
and other directories.

## Audio Directories

```
/media/radio/
├── AUTODJ/
│   ├── songs/           # Downtempo, lofi (~716 tracks)
│   ├── callsigns/       # (empty - uses pandoras_box)
│   └── commercials/     # (empty - uses pandoras_box)
├── MOBCOIN_DEEP_DUBSTEAP/  # Dubstep/bass (~1016 tracks) — "Noisefloor" show
├── pandoras_box/
│   ├── songs/           # Mixed genre (~194 tracks)
│   ├── callsigns/       # Station IDs (~26 files)
│   ├── commercials/     # Fake commercials (~7 files)
│   └── SHOWS/           # Themed shows
├── MOBRADIO LIVE STREAMS/  # Live recordings (long-form)
├── kstk/                # KSTK art project assets
└── gdrive/              # Google Drive sync
```

Supported formats: `.mp3`, `.flac`, `.ogg`, `.wav`

## Local Audio Output

The `radio-listener` service uses MPV to output the stream to the local sound card via ALSA.

- Device: `plughw:CARD=PCH,DEV=0` (Intel HDA PCH analog output)
- Runs as user `radio` (in `audio` group)
- Must start before PipeWire to claim ALSA device

PipeWire is disabled globally to prevent conflicts:
```bash
sudo systemctl --global disable pipewire.socket pipewire-pulse.socket pipewire.service pipewire-pulse.service wireplumber.service
```

### Power Management
Sleep/suspend is disabled to keep the stream running 24/7:
```bash
sudo systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target
```

Lid switch is set to ignore in `/etc/systemd/logind.conf`:
```
HandleLidSwitch=ignore
HandleLidSwitchExternalPower=ignore
```

## Service Configuration Requirements

### radio.service (Liquidsoap)
- **Must run as**: `User=liquidsoap`, `Group=liquidsoap`
- **Reason**: Log file `/var/log/liquidsoap/radio.log` is owned by `liquidsoap:liquidsoap` with `600` permissions
- **Symptom if wrong**: Service crash-loops with "Permission denied" errors for the log file
- **Note**: `ExecStartPre` runs playlist generation as root (via `+` prefix), takes ~2 min

### radio-listener.service (MPV/ALSA output)
- **Must run as**: `User=radio`, `Group=audio`
- **Reason**: Needs `audio` group membership for ALSA device access
- **Note**: Does not auto-restart when liquidsoap restarts; needs manual restart or `Restart=always`

### nowplaying.service (Web dashboard)
- **Must run as**: `User=radio`
- **WorkingDirectory**: `/home/radio/nbradio` (so `from nowplaying import` works)
- **Note**: Python files are copied from the repo, not symlinked. Redeploy after changes.

## Service Management

```bash
# Restart all services
sudo systemctl restart icecast2
sudo systemctl restart radio.service
sudo systemctl restart radio-listener
sudo systemctl restart nowplaying.service

# Check status
systemctl status icecast2 radio.service radio-listener nowplaying.service

# View logs
sudo tail -f /var/log/liquidsoap/radio.log
sudo journalctl -u radio-listener -f
sudo journalctl -u nowplaying -f
```

## Stream URLs

- Local: `http://localhost:8000/stream.ogg`
- LAN: `http://beyla.local:8000/stream.ogg`
- Public (via proxy): `https://nthmost.com/nbradio/stream.ogg`

## Key Implementation Details

### Silence Detection on DJ Input
The DJ harbor input is wrapped with `blank.strip()` to detect when no DJ is connected:
```liquidsoap
dj_input = blank.strip(
  max_blank=3.0,      # 3 seconds of silence triggers fallback
  threshold=-40.0,    # dB threshold for "silence"
  dj_harbor
)
```
Without this, the fallback chain would never advance past the DJ input.

### Show Format via rotate()
The AUTODJ and Pandora shows use `rotate(weights=[2,1,2,1,...], ...)` to cycle:
2 songs → callsign, repeated 5 times, then 2 songs → commercial.
Commercial plays every 12 songs; callsign every 2 songs in between.

Separate playlist instances are used for each rotate slot to avoid shared-source issues.

### AUTODJ Playlist from File
AUTODJ reads a pre-generated M3U file via `process.read()` and `playlist.list()`,
because `playlist()` (file-based) returns a different type than `playlist.list()` and
they can't be mixed in `rotate()`.

### Source Detection in Dashboard
The dashboard detects the active source by checking the current track's file path:
- `MOBCOIN` in path → Noisefloor
- `pandoras_box` in path → Pandora's Box
- Everything else → AUTODJ

## Deploying Changes

```bash
# Copy updated config
sudo cp radio.liq /etc/liquidsoap/radio.liq

# Restart Liquidsoap (will regenerate AUTODJ playlist)
sudo systemctl restart radio.service

# Don't forget the listener
sudo systemctl restart radio-listener

# If dashboard files changed:
sudo cp nowplaying.py nowplaying_web.py /home/radio/nbradio/
sudo chown radio:radio /home/radio/nbradio/nowplaying.py /home/radio/nbradio/nowplaying_web.py
sudo systemctl restart nowplaying.service
```
