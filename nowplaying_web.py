#!/usr/bin/env python3
"""KNOB - Now Playing Web Dashboard

Zero-dependency HTTP server serving a live dashboard and JSON API.
Reuses data-fetching functions from nowplaying.py.
"""

import argparse
import json
import os
import threading
import time
from datetime import datetime
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

from nowplaying import (
    fetch_icecast_status,
    fetch_genre_override,
    get_harbor_status,
    get_telnet_metadata,
    get_remaining,
    get_scheduled_source,
    get_next_change,
    format_duration,
    format_hour,
    SCHEDULE,
)

try:
    from shazamio import Shazam
    SHAZAM_AVAILABLE = True
except ImportError:
    SHAZAM_AVAILABLE = False

import asyncio
import shutil
import sqlite3
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import parse_qs

MEDIA_ROOT = Path("/media/radio")
SUBMISSIONS_DB = MEDIA_ROOT / "genre_index.db"

# --- Incoming submission helpers ----------------------------------------------

GENRE_TREE = {
    "Bass":       ["Dubstep", "Deep Dubstep", "Leftfield Bass", "Grime", "Garage",
                   "Drum & Bass", "Breakbeat", "Glitch Hop", "Big Beat", "Freeform Bass", "Riddim"],
    "Chill":      ["Lofi", "Chillout", "Downtempo", "Chillstep", "Ambient", "Trip Hop"],
    "Electronic": ["House", "Progressive House", "Trance", "IDM", "Glitch Hop"],
    "Hip-Hop":    ["Hip-Hop", "Trap", "Beats"],
    "Pop/Rock":   ["Pop", "Rock", "Indie"],
    "Blues/Soul": ["Blues"],
    "Punk":       ["Punk"],
    "Dub/Reggae": ["Dub"],
    "Metal":      ["Heavy Metal", "Death Metal"],
    "Classical":  ["Orchestral"],
    "Jazz":       ["Jazz"],
}


def _genre_dest(genre_parent, genre_sub):
    parent = (genre_parent or "_unclassified").replace("/", "-")
    sub = (genre_sub or "").replace("/", "-").strip()
    base = MEDIA_ROOT / "AUTODJ" / "songs" / parent
    return base / sub if sub else base


def _db():
    conn = sqlite3.connect(str(SUBMISSIONS_DB))
    conn.row_factory = sqlite3.Row
    return conn


def _get_pending():
    with _db() as db:
        return [dict(r) for r in db.execute("""
            SELECT s.id, s.submitted_by, s.submitted_at,
                   t.path, t.filename, t.artist, t.title,
                   t.album, t.genre_raw, t.duration
            FROM submissions s JOIN tracks t ON s.track_id = t.id
            WHERE s.status = 'pending'
            ORDER BY s.submitted_by, s.submitted_at
        """)]


AUDIO_MIME = {
    ".mp3": "audio/mpeg",
    ".ogg": "audio/ogg",
    ".flac": "audio/flac",
    ".wav": "audio/wav",
}


def _audio_path(sub_id):
    """Return (Path, mime_type) for a submission's audio file, or (None, None)."""
    with _db() as db:
        row = db.execute("""
            SELECT t.path FROM submissions s JOIN tracks t ON s.track_id=t.id
            WHERE s.id=?
        """, (sub_id,)).fetchone()
    if not row:
        return None, None
    p = MEDIA_ROOT / row["path"]
    if not p.exists():
        return None, None
    return p, AUDIO_MIME.get(p.suffix.lower(), "audio/octet-stream")


def _approve_one(db, sub_id, genre_parent, genre_sub):
    """Move one file and update DB within an already-open connection. Returns (ok, msg)."""
    row = db.execute("""
        SELECT s.id, s.track_id, t.path
        FROM submissions s JOIN tracks t ON s.track_id = t.id
        WHERE s.id = ? AND s.status = 'pending'
    """, (sub_id,)).fetchone()
    if not row:
        return False, f"{sub_id}: not found or already reviewed"

    src = MEDIA_ROOT / row["path"]
    if not src.exists():
        return False, f"{sub_id}: file missing"

    dest_dir = _genre_dest(genre_parent, genre_sub)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / src.name
    if dest.exists():
        dest = dest_dir / f"{src.stem}_{sub_id}{src.suffix}"

    shutil.move(str(src), dest)

    rel = str(dest.relative_to(MEDIA_ROOT))
    db.execute("""
        UPDATE tracks
        SET path=?, filename=?, directory=?, filesize=?,
            genre_parent=?, genre_sub=?, pass1_done=1, updated_at=datetime('now')
        WHERE id=?
    """, (rel, dest.name, str(dest_dir.relative_to(MEDIA_ROOT)),
          dest.stat().st_size, genre_parent, genre_sub, row["track_id"]))
    db.execute("""
        UPDATE submissions SET status='approved', reviewed_at=datetime('now') WHERE id=?
    """, (sub_id,))
    return True, str(dest)


def _approve(sub_ids, genre_parent, genre_sub):
    """Approve one or more submissions. Returns (n_ok, errors)."""
    db = _db()
    n_ok, errors = 0, []
    for sid in sub_ids:
        ok, msg = _approve_one(db, sid, genre_parent, genre_sub)
        if ok:
            n_ok += 1
        else:
            errors.append(msg)
    db.commit()
    db.close()
    return n_ok, errors


def _reject(sub_ids):
    """Reject one or more submissions, deleting staged files. Returns n_ok."""
    db = _db()
    n_ok = 0
    for sub_id in sub_ids:
        row = db.execute("""
            SELECT t.path FROM submissions s JOIN tracks t ON s.track_id=t.id
            WHERE s.id=? AND s.status='pending'
        """, (sub_id,)).fetchone()
        if not row:
            continue
        (MEDIA_ROOT / row["path"]).unlink(missing_ok=True)
        db.execute("""
            UPDATE submissions SET status='rejected', reviewed_at=datetime('now') WHERE id=?
        """, (sub_id,))
        n_ok += 1
    db.commit()
    db.close()
    return n_ok


# --- Response cache -----------------------------------------------------------

_cache_lock = threading.Lock()
_cache = {"data": None, "ts": 0}
CACHE_TTL = 1.5


# --- Shazam recognition state -------------------------------------------------

_shazam_lock = threading.Lock()
_shazam_state = {
    "dj_connected": False,
    "dj_client_ip": None,
    "title": None,
    "artist": None,
    "url": None,
}

SHAZAM_INTERVAL = 30  # seconds between recognition attempts
SAMPLE_DURATION = 15  # seconds of audio to capture


def _capture_stream_sample(path, duration=SAMPLE_DURATION):
    """Capture audio from the Icecast stream to a WAV file."""
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-i", "http://localhost:8000/stream.ogg",
             "-t", str(duration), "-ar", "44100", "-ac", "1", path],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=duration + 10,
        )
        return True
    except Exception:
        return False


def _recognize_sample(path):
    """Run Shazam recognition on an audio file. Returns (artist, title, url) or Nones."""
    try:
        shazam = Shazam()
        result = asyncio.run(shazam.recognize(path))
        track = result.get("track")
        if track:
            return (
                track.get("subtitle"),
                track.get("title"),
                track.get("url"),
            )
    except Exception:
        pass
    return None, None, None


def _shazam_loop():
    """Background thread: periodically check for DJ and run Shazam recognition."""
    # Short initial delay so the service can finish starting
    time.sleep(5)
    while True:
        try:
            harbor = get_harbor_status()
            if harbor["connected"]:
                artist, title, url = None, None, None
                if SHAZAM_AVAILABLE:
                    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
                        sample_path = f.name
                    try:
                        if _capture_stream_sample(sample_path):
                            artist, title, url = _recognize_sample(sample_path)
                    finally:
                        try:
                            os.unlink(sample_path)
                        except OSError:
                            pass
                with _shazam_lock:
                    _shazam_state["dj_connected"] = True
                    _shazam_state["dj_client_ip"] = harbor["client_ip"]
                    _shazam_state["title"] = title
                    _shazam_state["artist"] = artist
                    _shazam_state["url"] = url
            else:
                with _shazam_lock:
                    _shazam_state["dj_connected"] = False
                    _shazam_state["dj_client_ip"] = None
                    _shazam_state["title"] = None
                    _shazam_state["artist"] = None
                    _shazam_state["url"] = None
        except Exception:
            pass
        time.sleep(SHAZAM_INTERVAL)


def get_now_playing():
    """Return now-playing dict, cached for CACHE_TTL seconds."""
    now_ts = time.monotonic()
    with _cache_lock:
        if _cache["data"] is not None and (now_ts - _cache["ts"]) < CACHE_TTL:
            return _cache["data"]

    icecast = fetch_icecast_status()
    telnet_meta = get_telnet_metadata()
    remaining = get_remaining()

    now = datetime.now()
    hour = now.hour
    current_source, _ = get_scheduled_source(hour)
    next_hour, next_source = get_next_change(hour)

    artist = ""
    title = ""
    filename = ""

    if telnet_meta:
        artist = telnet_meta.get("artist", "")
        title = telnet_meta.get("title", "")
        filename = telnet_meta.get("filename", "")

    if icecast and not (artist and title):
        artist = artist or icecast.get("artist", "")
        title = title or icecast.get("title", "")

    # Detect source from filename
    source = current_source
    if filename:
        if "MOBCOIN" in filename:
            source = "Noisefloor"
        elif "pandoras_box" in filename:
            source = "Pandora's Box"
        else:
            source = "AUTODJ"

    listeners = 0
    listener_peak = 0
    if icecast:
        listeners = icecast.get("listeners", 0)
        listener_peak = icecast.get("listener_peak", 0)

    # Check DJ/Shazam state
    with _shazam_lock:
        dj_connected = _shazam_state["dj_connected"]
        dj_client_ip = _shazam_state["dj_client_ip"]
        shazam_artist = _shazam_state["artist"]
        shazam_title = _shazam_state["title"]
        shazam_url = _shazam_state["url"]

    if dj_connected:
        source = "LIVE DJ"

    data = {
        "artist": artist,
        "title": title,
        "filename": os.path.basename(filename) if filename else "",
        "remaining": round(remaining, 1) if remaining is not None else None,
        "remaining_fmt": format_duration(remaining),
        "source": source,
        "scheduled_source": current_source,
        "next_source": next_source or "",
        "next_hour_fmt": format_hour(next_hour) if next_hour is not None else "",
        "listeners": listeners,
        "listener_peak": listener_peak,
        "time": now.strftime("%I:%M:%S %p"),
        "icecast_connected": icecast is not None,
        "genre_override": fetch_genre_override(),
        "dj_connected": dj_connected,
        "dj_client_ip": dj_client_ip,
        "shazam_artist": shazam_artist,
        "shazam_title": shazam_title,
        "shazam_url": shazam_url,
    }

    with _cache_lock:
        _cache["data"] = data
        _cache["ts"] = time.monotonic()

    return data


# --- HTML Dashboard -----------------------------------------------------------

DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>KNOB</title>
<style>
  :root {
    --bg: #0e0e12;
    --card: #16161d;
    --border: #2a2a35;
    --text: #e0e0e0;
    --dim: #7a7a8a;
    --accent: #6ec6ff;
    --green: #66d9a0;
    --yellow: #f0c674;
    --magenta: #c792ea;
    --red: #f07178;
    --cyan: #89ddff;
  }
  * { margin: 0; padding: 0; box-sizing: border-box; }
  body {
    background: var(--bg);
    color: var(--text);
    font-family: 'SF Mono', 'Fira Code', 'Cascadia Code', 'JetBrains Mono', monospace;
    min-height: 100vh;
    display: flex;
    flex-direction: column;
    align-items: center;
    padding: 2rem 1rem;
  }
  h1 {
    font-size: 1.1rem;
    letter-spacing: 0.25em;
    text-transform: uppercase;
    color: var(--accent);
    margin-bottom: 1.5rem;
    text-align: center;
  }
  .status-dot {
    display: inline-block;
    width: 8px; height: 8px;
    border-radius: 50%;
    margin-right: 0.5rem;
    vertical-align: middle;
    background: var(--green);
    box-shadow: 0 0 6px var(--green);
    transition: all 0.3s;
  }
  .status-dot.disconnected {
    background: var(--red);
    box-shadow: 0 0 6px var(--red);
  }
  .card {
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 1.25rem 1.5rem;
    width: 100%;
    max-width: 540px;
    margin-bottom: 1rem;
  }
  .card-title {
    font-size: 0.7rem;
    letter-spacing: 0.2em;
    text-transform: uppercase;
    color: var(--dim);
    margin-bottom: 0.75rem;
  }
  .now-playing .track {
    font-size: 1.15rem;
    line-height: 1.5;
    min-height: 1.8em;
  }
  .now-playing .artist {
    color: var(--cyan);
    font-weight: 600;
  }
  .now-playing .separator {
    color: var(--dim);
    margin: 0 0.3em;
  }
  .now-playing .title-text {
    color: var(--text);
    font-weight: 600;
  }
  .now-playing .filename {
    color: var(--dim);
    font-size: 0.8rem;
    margin-top: 0.25rem;
    word-break: break-all;
  }
  .remaining {
    font-size: 2rem;
    font-weight: 700;
    color: var(--yellow);
    margin-top: 0.5rem;
    font-variant-numeric: tabular-nums;
  }
  .source-badge {
    display: inline-block;
    padding: 0.25rem 0.75rem;
    border-radius: 4px;
    font-size: 0.8rem;
    font-weight: 600;
    letter-spacing: 0.05em;
    margin-top: 0.5rem;
  }
  .source-badge.autodj { background: #1a3a2a; color: var(--green); border: 1px solid #2a5a3a; }
  .source-badge.pandora { background: #2a1a3a; color: var(--magenta); border: 1px solid #3a2a5a; }
  .source-badge.mobcoin { background: #3a2a1a; color: var(--yellow); border: 1px solid #5a3a2a; }
  .source-badge.dj { background: #1a2a3a; color: var(--accent); border: 1px solid #2a3a5a; }
  .genre-badge {
    display: inline-block;
    padding: 0.25rem 0.75rem;
    border-radius: 4px;
    font-size: 0.8rem;
    font-weight: 600;
    letter-spacing: 0.05em;
    margin-top: 0.5rem;
    background: #2a1a3a;
    color: var(--magenta);
    border: 1px solid #3a2a5a;
  }
  .genre-badge.hidden { display: none; }
  .shazam-info {
    margin-top: 0.75rem;
    padding: 0.5rem 0.75rem;
    background: #1a1a2a;
    border: 1px solid #2a2a4a;
    border-radius: 4px;
    font-size: 0.85rem;
  }
  .shazam-info.hidden { display: none; }
  .shazam-label { color: var(--dim); font-size: 0.7rem; letter-spacing: 0.1em; text-transform: uppercase; }
  .shazam-track { color: var(--text); }
  .shazam-track a { color: var(--cyan); text-decoration: none; }
  .shazam-track a:hover { text-decoration: underline; }
  .player-wrap { display: flex; align-items: center; gap: 0.75rem; }
  .play-btn {
    width: 44px; height: 44px;
    border-radius: 50%;
    border: 2px solid var(--accent);
    background: transparent;
    color: var(--accent);
    font-size: 1.2rem;
    cursor: pointer;
    display: flex;
    align-items: center;
    justify-content: center;
    flex-shrink: 0;
    transition: background 0.2s, color 0.2s;
  }
  .play-btn:hover { background: var(--accent); color: var(--bg); }
  .play-btn.playing { background: var(--accent); color: var(--bg); }
  .player-status {
    font-size: 0.8rem;
    color: var(--dim);
  }
  .player-status.active { color: var(--green); }
  .info-row {
    display: flex;
    justify-content: space-between;
    align-items: baseline;
    padding: 0.35rem 0;
    border-bottom: 1px solid var(--border);
  }
  .info-row:last-child { border-bottom: none; }
  .info-label {
    font-size: 0.7rem;
    letter-spacing: 0.15em;
    text-transform: uppercase;
    color: var(--dim);
    flex-shrink: 0;
  }
  .info-value {
    text-align: right;
    font-size: 0.9rem;
  }
  .schedule-current { color: var(--text); }
  .schedule-next { color: var(--magenta); }
  .listeners-count { color: var(--cyan); }
  .clock { color: var(--dim); font-variant-numeric: tabular-nums; }
  .dj-card .info-value { color: var(--green); }
  .dj-card .info-label { min-width: 7em; }
  .faq-item { margin-bottom: 0.75rem; }
  .faq-item:last-child { margin-bottom: 0; }
  .faq-q {
    font-size: 0.85rem;
    font-weight: 600;
    color: var(--accent);
    margin-bottom: 0.2rem;
  }
  .faq-a {
    font-size: 0.8rem;
    color: var(--dim);
    line-height: 1.5;
  }
  .faq-a a { color: var(--cyan); text-decoration: none; }
  .faq-a a:hover { text-decoration: underline; }
  .footer {
    margin-top: 1rem;
    font-size: 0.7rem;
    color: var(--dim);
    text-align: center;
  }
  @media (max-width: 600px) {
    body { padding: 1rem 0.5rem; }
    .card { padding: 1rem; }
    .now-playing .track { font-size: 1rem; }
    .remaining { font-size: 1.5rem; }
  }
</style>
</head>
<body>

<h1><span class="status-dot" id="statusDot"></span> KNOB: Noisebridge Radio</h1>

<div class="card now-playing">
  <div class="card-title">Now Playing</div>
  <div class="track" id="track">--</div>
  <div class="filename" id="filename"></div>
  <div class="remaining" id="remaining">--:--</div>
  <div id="sourceBadge"></div>
  <div class="genre-badge hidden" id="genreBadge"></div>
  <div class="shazam-info hidden" id="shazamInfo">
    <span class="shazam-track" id="shazamTrack"></span>
  </div>
</div>

<div class="card">
  <div class="card-title">Listen</div>
  <div class="player-wrap">
    <button class="play-btn" id="playBtn" onclick="togglePlay()" title="Play/Stop">&#9654;</button>
    <span class="player-status" id="playerStatus">Click to listen</span>
  </div>
  <audio id="audioEl" preload="none" src="stream.ogg" type="audio/ogg"></audio>
</div>

<div class="card">
  <div class="card-title">Schedule</div>
  <div class="info-row">
    <span class="info-label">Current</span>
    <span class="info-value schedule-current" id="scheduleCurrent">--</span>
  </div>
  <div class="info-row">
    <span class="info-label">Up Next</span>
    <span class="info-value schedule-next" id="scheduleNext">--</span>
  </div>
  <div class="info-row">
    <span class="info-label">Listeners</span>
    <span class="info-value listeners-count" id="listeners">--</span>
  </div>
  <div class="info-row">
    <span class="info-label">Time</span>
    <span class="info-value clock" id="clock">--</span>
  </div>
</div>

<div class="card dj-card">
  <div class="card-title">Connect as Live DJ</div>
  <div class="info-row">
    <span class="info-label">Protocol</span>
    <span class="info-value">Shoutcast / Icecast</span>
  </div>
  <div class="info-row">
    <span class="info-label">Host</span>
    <span class="info-value">beyla:8005</span>
  </div>
  <div class="info-row">
    <span class="info-label">User</span>
    <span class="info-value">nbradio</span>
  </div>
  <div class="info-row">
    <span class="info-label">Password</span>
    <span class="info-value">nbradio</span>
  </div>
</div>

<div class="card">
  <div class="card-title">FAQ</div>
  <div class="faq-item">
    <div class="faq-q">How do I skip the track?</div>
    <div class="faq-a">You can't. You would change the track for everyone listening as well. If you want to control what's playing, try DJing.</div>
  </div>
  <div class="faq-item">
    <div class="faq-q">Any other ways to control the music?</div>
    <div class="faq-a">Yes! You can override the stream by connecting with OBS (recommended), Audio Hijack, or another Icecast-compatible source client from your own machine on the Noisebridge network. Use the DJ connection info above to play whatever you want. Try it!</div>
  </div>
  <div class="faq-item">
    <div class="faq-q">How can I contribute music?</div>
    <div class="faq-a">Ask nthmost on Discord for an account on beyla. Hard drive limits may apply, or maybe you can get creative with network file storage.</div>
  </div>
  <div class="faq-item">
    <div class="faq-q">How does this work?</div>
    <div class="faq-a">Icecast + Liquidsoap. For details, see the <a href="https://github.com/nthmost/nbradio" target="_blank">GitHub repo</a>.</div>
  </div>
</div>

<div class="footer">KNOB &middot; Broadcasting from the Noisefloor</div>

<script>
(function() {
  var POLL_MS = 2500;
  var remaining_s = null;
  var last_poll = 0;
  var countdown_id = null;

  function $(id) { return document.getElementById(id); }

  function sourceBadgeClass(src) {
    if (!src) return 'autodj';
    var s = src.toLowerCase();
    if (s.indexOf('noisefloor') !== -1) return 'mobcoin';
    if (s.indexOf('pandora') !== -1) return 'pandora';
    if (s.indexOf('dj') !== -1 && s.indexOf('auto') === -1) return 'dj';
    return 'autodj';
  }

  function fmtDuration(sec) {
    if (sec == null || sec < 0) return '--:--';
    var m = Math.floor(sec / 60);
    var s = Math.floor(sec % 60);
    return m + ':' + (s < 10 ? '0' : '') + s;
  }

  function update(d) {
    // Status dot
    $('statusDot').className = 'status-dot' + (d.icecast_connected ? '' : ' disconnected');

    // Track
    var trackEl = $('track');
    if (d.artist && d.title) {
      trackEl.innerHTML = '<span class="artist">' + esc(d.artist) + '</span>'
        + '<span class="separator"> &mdash; </span>'
        + '<span class="title-text">' + esc(d.title) + '</span>';
    } else if (d.title) {
      trackEl.innerHTML = '<span class="title-text">' + esc(d.title) + '</span>';
    } else if (d.filename) {
      trackEl.innerHTML = '<span class="title-text">' + esc(d.filename) + '</span>';
    } else {
      trackEl.textContent = 'No track info';
    }

    // Filename
    $('filename').textContent = d.filename || '';

    // Remaining
    remaining_s = d.remaining;
    last_poll = Date.now();
    $('remaining').textContent = d.remaining_fmt;

    // Source badge
    var badge = $('sourceBadge');
    badge.innerHTML = '<span class="source-badge ' + sourceBadgeClass(d.source) + '">'
      + esc(d.source) + '</span>';

    // Genre override
    var genreBadge = $('genreBadge');
    if (d.genre_override) {
      genreBadge.textContent = 'Genre: ' + d.genre_override;
      genreBadge.classList.remove('hidden');
    } else {
      genreBadge.classList.add('hidden');
    }

    // Shazam info (when DJ is live)
    var shazamEl = $('shazamInfo');
    if (d.dj_connected && d.shazam_title) {
      var shazamHtml = '<span class="shazam-label">Shazam: </span>';
      var trackText = '';
      if (d.shazam_artist) trackText += esc(d.shazam_artist) + ' \u2014 ';
      trackText += esc(d.shazam_title);
      if (d.shazam_url) {
        shazamHtml += '<a href="' + esc(d.shazam_url) + '" target="_blank">' + trackText + '</a>';
      } else {
        shazamHtml += trackText;
      }
      $('shazamTrack').innerHTML = shazamHtml;
      shazamEl.classList.remove('hidden');
    } else {
      shazamEl.classList.add('hidden');
    }

    // When DJ is live, hide remaining time (meaningless for live input)
    $('remaining').style.display = d.dj_connected ? 'none' : '';

    // Schedule
    if (d.next_source && d.next_hour_fmt) {
      $('scheduleCurrent').textContent = d.scheduled_source + ' until ' + d.next_hour_fmt;
      $('scheduleNext').textContent = d.next_source + ' at ' + d.next_hour_fmt;
    } else {
      $('scheduleCurrent').textContent = d.scheduled_source;
      $('scheduleNext').textContent = '--';
    }

    // Listeners
    $('listeners').textContent = d.listeners + ' (peak: ' + d.listener_peak + ')';

    // Clock
    $('clock').textContent = d.time;
  }

  function esc(s) {
    var d = document.createElement('div');
    d.textContent = s;
    return d.innerHTML;
  }

  function tick() {
    if (remaining_s != null) {
      var elapsed = (Date.now() - last_poll) / 1000;
      var left = remaining_s - elapsed;
      if (left < 0) left = 0;
      $('remaining').textContent = fmtDuration(left);
    }
  }

  function poll() {
    var x = new XMLHttpRequest();
    x.open('GET', 'api/now-playing');
    x.timeout = 5000;
    x.onload = function() {
      if (x.status === 200) {
        try { update(JSON.parse(x.responseText)); } catch(e) {}
      }
    };
    x.send();
  }

  poll();
  setInterval(poll, POLL_MS);
  setInterval(tick, 500);
})();

function togglePlay() {
  var audio = document.getElementById('audioEl');
  var btn = document.getElementById('playBtn');
  var status = document.getElementById('playerStatus');
  if (audio.paused) {
    audio.load();
    audio.play().then(function() {
      btn.innerHTML = '&#9632;';
      btn.classList.add('playing');
      status.textContent = 'Streaming...';
      status.classList.add('active');
    }).catch(function(e) {
      status.textContent = 'Could not play: ' + e.message;
    });
  } else {
    audio.pause();
    btn.innerHTML = '&#9654;';
    btn.classList.remove('playing');
    status.textContent = 'Click to listen';
    status.classList.remove('active');
  }
}
</script>
</body>
</html>"""


INCOMING_HTML = (r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>KNOB &#8212; Incoming</title>
<style>
  :root { --bg:#0e0e12; --border:#2a2a35; --text:#e0e0e0; --dim:#7a7a8a;
          --accent:#6ec6ff; --green:#66d9a0; --magenta:#c792ea; --red:#f07178; --cyan:#89ddff; }
  * { margin:0; padding:0; box-sizing:border-box; }
  body { background:var(--bg); color:var(--text);
         font-family:'SF Mono','Fira Code','Cascadia Code',monospace;
         min-height:100vh; padding:2rem 1rem 6rem; }
  h1 { font-size:1rem; letter-spacing:.25em; text-transform:uppercase;
       color:var(--accent); margin-bottom:.5rem; }
  h1 a { color:var(--dim); text-decoration:none; font-size:.8rem; margin-right:.75rem; }
  h1 a:hover { color:var(--accent); }
  .summary { color:var(--dim); font-size:.8rem; margin-bottom:.75rem; }
  .shortcuts { margin-bottom:1rem; display:flex; flex-wrap:wrap; gap:.4rem; align-items:center; }
  .shortcuts-label { color:var(--dim); font-size:.7rem; letter-spacing:.1em;
                     text-transform:uppercase; margin-right:.25rem; }
  .shortcut-btn { padding:.2rem .65rem; border-radius:3px; font-size:.75rem;
    font-family:inherit; cursor:pointer; background:#1a1a24; color:var(--cyan);
    border:1px solid var(--border); }
  .shortcut-btn:hover { background:#2a2a3a; }
  table { width:100%; max-width:960px; border-collapse:collapse; }
  th { font-size:.65rem; letter-spacing:.15em; text-transform:uppercase; color:var(--dim);
       text-align:left; padding:.4rem .6rem; border-bottom:1px solid var(--border); }
  th.th-check { width:2rem; } th.th-play { width:2.2rem; }
  td { padding:.5rem .6rem; border-bottom:1px solid #1e1e28; vertical-align:top; }
  tr.playing td { background:#12121a; } tr:hover td { background:#1a1a22; }
  .who { color:var(--cyan); font-size:.8rem; white-space:nowrap; }
  .track-name { color:var(--text); font-size:.85rem; }
  .track-sub { color:var(--dim); font-size:.75rem; margin-top:.1rem; }
  .genre-tag { color:var(--magenta); font-size:.75rem; white-space:nowrap; }
  .dur { color:var(--dim); font-size:.8rem; white-space:nowrap; }
  .play-btn { width:28px; height:28px; border-radius:50%; border:1px solid var(--border);
    background:transparent; color:var(--dim); font-size:.8rem; cursor:pointer;
    display:flex; align-items:center; justify-content:center; transition:all .15s; }
  .play-btn:hover { border-color:var(--accent); color:var(--accent); }
  .play-btn.active { border-color:var(--green); color:var(--green); background:#0a1a10; }
  .audio-wrap { margin-top:.4rem; display:none; }
  .audio-wrap.open { display:block; }
  .audio-wrap audio { width:100%; max-width:380px; height:28px; accent-color:var(--green); }
  input[type=checkbox] { accent-color:var(--accent); width:14px; height:14px; cursor:pointer; }
  .empty { color:var(--dim); padding:2rem 0; font-size:.9rem; display:none; }
  .action-bar { position:fixed; bottom:0; left:0; right:0; background:#12121e;
    border-top:1px solid var(--border); padding:.75rem 1.5rem;
    display:flex; align-items:center; gap:.75rem; flex-wrap:wrap;
    transform:translateY(100%); transition:transform .2s; z-index:100; }
  .action-bar.visible { transform:translateY(0); }
  .bar-count { color:var(--dim); font-size:.8rem; white-space:nowrap; min-width:7rem; }
  .bar-count span { color:var(--accent); }
  .bar-select { background:#0e0e12; color:var(--text); border:1px solid var(--border);
    border-radius:3px; padding:.3rem .5rem; font-family:inherit; font-size:.8rem; }
  .bar-btn { padding:.35rem .9rem; border-radius:4px; font-size:.8rem; font-family:inherit;
    cursor:pointer; border:1px solid; letter-spacing:.05em; white-space:nowrap; }
  .bar-approve { background:#1a3a2a; color:var(--green); border-color:#2a5a3a; }
  .bar-approve:hover { background:#2a5a3a; }
  .bar-reject  { background:#2a1a1a; color:var(--red); border-color:#5a2a2a; }
  .bar-reject:hover  { background:#5a2a2a; }
  .bar-clear { background:transparent; color:var(--dim); border-color:var(--border); }
  .bar-clear:hover { color:var(--text); }
  .toast { position:fixed; bottom:4.5rem; right:1.5rem; padding:.75rem 1.25rem;
    border-radius:6px; font-size:.85rem; display:none; z-index:200; }
  .toast.ok  { background:#1a3a2a; color:var(--green); border:1px solid #2a5a3a; }
  .toast.err { background:#2a1a1a; color:var(--red); border:1px solid #5a2a2a; }
</style>
</head>
<body>
<h1><a href="/">&#8592; KNOB</a> Incoming Submissions</h1>
<div class="summary" id="summary">Loading&#8230;</div>
<div class="shortcuts" id="shortcuts" style="display:none">
  <span class="shortcuts-label">Select by submitter:</span>
</div>
<table>
<thead><tr>
  <th class="th-check"><input type="checkbox" id="selAll" onchange="toggleAll(this)"></th>
  <th class="th-play"></th>
  <th>From</th><th>Track</th><th>Source Genre</th><th>Dur</th>
</tr></thead>
<tbody id="tbody"></tbody>
</table>
<div class="empty" id="empty">No pending submissions.</div>
<div class="action-bar" id="actionBar">
  <div class="bar-count"><span id="barCount">0</span> selected</div>
  <select class="bar-select" id="barGP" onchange="updateBarSub()">
    <option value="">&#8212; genre &#8212;</option>
  </select>
  <select class="bar-select" id="barGS">
    <option value="">&#8212; subgenre &#8212;</option>
  </select>
  <button class="bar-btn bar-approve" onclick="bulkApprove()">&#10003; Approve</button>
  <button class="bar-btn bar-reject"  onclick="bulkReject()">&#10007; Reject</button>
  <button class="bar-btn bar-clear"   onclick="clearSel()">Clear</button>
</div>
<div class="toast" id="toast"></div>
<script>
const GENRES = """ + json.dumps(GENRE_TREE) + r""";
var _cur = null;
function fmt(s){if(!s)return"?";return Math.floor(s/60)+":"+(Math.floor(s%60)<10?"0":"")+Math.floor(s%60);}
function esc(s){var d=document.createElement("div");d.textContent=s||"";return d.innerHTML;}
function toast(msg,ok){
  var el=document.getElementById("toast");
  el.textContent=msg;el.className="toast "+(ok?"ok":"err");el.style.display="block";
  setTimeout(function(){el.style.display="none";},3500);
}
function populateBarGP(){
  document.getElementById("barGP").innerHTML='<option value="">&#8212; genre &#8212;</option>'
    +Object.keys(GENRES).map(function(g){return'<option value="'+esc(g)+'">'+esc(g)+"</option>";}).join("");
}
function updateBarSub(){
  var subs=GENRES[document.getElementById("barGP").value]||[];
  document.getElementById("barGS").innerHTML='<option value="">&#8212; subgenre &#8212;</option>'
    +subs.map(function(s){return'<option value="'+esc(s)+'">'+esc(s)+"</option>";}).join("");
}
function selected(){return Array.from(document.querySelectorAll(".sel:checked")).map(function(c){return parseInt(c.value);});}
function updateBar(){
  var sel=selected(),all=document.querySelectorAll(".sel");
  document.getElementById("barCount").textContent=sel.length;
  document.getElementById("actionBar").classList.toggle("visible",sel.length>0);
  var sa=document.getElementById("selAll");
  sa.indeterminate=sel.length>0&&sel.length<all.length;
  sa.checked=sel.length===all.length&&all.length>0;
}
function toggleAll(cb){document.querySelectorAll(".sel").forEach(function(c){c.checked=cb.checked;});updateBar();}
function selectByUser(who){
  document.querySelectorAll(".sel").forEach(function(c){
    var r=document.getElementById("row-"+c.value);c.checked=!!(r&&r.dataset.user===who);
  });updateBar();
}
function clearSel(){document.querySelectorAll(".sel").forEach(function(c){c.checked=false;});updateBar();}
function stopCurrent(){
  if(!_cur)return;
  _cur.el.pause();
  document.getElementById("audio-"+_cur.id).classList.remove("open");
  var pb=document.getElementById("pbtn-"+_cur.id);
  pb.classList.remove("active");pb.innerHTML="&#9654;";
  document.getElementById("row-"+_cur.id).classList.remove("playing");
  _cur=null;
}
function togglePlay(id){
  if(_cur&&_cur.id===id){stopCurrent();return;}
  stopCurrent();
  var wrap=document.getElementById("audio-"+id),audio=wrap.querySelector("audio");
  if(!audio.getAttribute("src"))audio.src="/api/incoming/audio/"+id;
  wrap.classList.add("open");
  var pb=document.getElementById("pbtn-"+id);
  pb.classList.add("active");pb.innerHTML="&#9632;";
  document.getElementById("row-"+id).classList.add("playing");
  audio.play().catch(function(){});
  _cur={id:id,el:audio};
}
function removeRows(ids){ids.forEach(function(id){var r=document.getElementById("row-"+id);if(r)r.remove();});}
function checkEmpty(){
  var n=document.getElementById("tbody").querySelectorAll("tr").length;
  document.getElementById("empty").style.display=n?"none":"";
  document.getElementById("summary").textContent=n+" pending";
}
function bulkApprove(){
  var ids=selected();
  if(!ids.length){toast("Nothing selected",false);return;}
  var gp=document.getElementById("barGP").value;
  if(!gp){toast("Pick a genre first",false);return;}
  var gs=document.getElementById("barGS").value;
  fetch("/api/incoming/approve",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({ids:ids,genre_parent:gp,genre_sub:gs})
  }).then(function(r){return r.json();}).then(function(d){
    if(d.ok){toast("Approved "+d.n+" track(s) → "+gp+(gs?" / "+gs:""),true);removeRows(ids);updateBar();checkEmpty();}
    else{toast("Errors: "+(d.errors||[]).join("; "),false);}
  }).catch(function(){toast("Request failed",false);});
}
function bulkReject(){
  var ids=selected();
  if(!ids.length){toast("Nothing selected",false);return;}
  if(!confirm("Reject and delete "+ids.length+" track(s)?"))return;
  fetch("/api/incoming/reject",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({ids:ids})
  }).then(function(r){return r.json();}).then(function(d){
    if(d.ok){toast("Rejected "+d.n+" track(s)",true);removeRows(ids);updateBar();checkEmpty();}
    else{toast("Error: "+d.error,false);}
  }).catch(function(){toast("Request failed",false);});
}
function load(){
  fetch("/api/incoming").then(function(r){return r.json();}).then(function(data){
    var tbody=document.getElementById("tbody"),users={};
    tbody.innerHTML="";
    data.forEach(function(t){users[t.submitted_by]=(users[t.submitted_by]||0)+1;});
    var sc=document.getElementById("shortcuts");
    if(Object.keys(users).length>1){
      sc.style.display="flex";
      sc.querySelectorAll(".shortcut-btn").forEach(function(b){b.remove();});
      Object.keys(users).sort().forEach(function(u){
        var b=document.createElement("button");b.className="shortcut-btn";
        b.textContent=u+" ("+users[u]+")";b.onclick=function(){selectByUser(u);};
        sc.appendChild(b);
      });
    }
    document.getElementById("summary").textContent=data.length+" pending";
    data.forEach(function(t){
      var line=(t.artist&&t.title)?esc(t.artist)+" &#8212; "+esc(t.title):esc(t.filename);
      var tr=document.createElement("tr");tr.id="row-"+t.id;tr.dataset.user=t.submitted_by;
      tr.innerHTML=
        '<td><input type="checkbox" class="sel" value="'+t.id+'" onchange="updateBar()"></td>'
        +'<td><button class="play-btn" id="pbtn-'+t.id+'" onclick="togglePlay('+t.id+')" title="Preview">&#9654;</button></td>'
        +'<td class="who">'+esc(t.submitted_by)+'</td>'
        +'<td><div class="track-name">'+line+'</div>'
          +(t.album?'<div class="track-sub">'+esc(t.album)+'</div>':"")
          +'<div class="audio-wrap" id="audio-'+t.id+'"><audio preload="none"></audio></div></td>'
        +'<td class="genre-tag">'+esc(t.genre_raw||"")+'</td>'
        +'<td class="dur">'+fmt(t.duration)+'</td>';
      tbody.appendChild(tr);
    });
    if(!data.length)document.getElementById("empty").style.display="";
  });
}
populateBarGP();load();
</script>
</body>
</html>""")

# --- HTTP Handler -------------------------------------------------------------

class NowPlayingHandler(BaseHTTPRequestHandler):
    """Handle GET / and GET /api/now-playing."""

    def _send_json(self, data, status=200):
        payload = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(payload)

    def _send_html(self, html):
        payload = html.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        path = self.path.split("?")[0].split("#")[0]

        if path == "/api/now-playing":
            self._send_json(get_now_playing())

        elif path == "/api/incoming":
            self._send_json(_get_pending())

        elif path.startswith("/api/incoming/audio/"):
            try:
                sub_id = int(path.split("/")[-1])
            except ValueError:
                self.send_error(400)
                return
            fpath, mime = _audio_path(sub_id)
            if not fpath:
                self.send_error(404)
                return
            filesize = fpath.stat().st_size
            range_hdr = self.headers.get("Range")
            if range_hdr:
                try:
                    rng = range_hdr.replace("bytes=", "").split("-")
                    r_start = int(rng[0]) if rng[0] else 0
                    r_end   = int(rng[1]) if len(rng) > 1 and rng[1] else filesize - 1
                except (ValueError, IndexError):
                    r_start, r_end = 0, filesize - 1
                length = r_end - r_start + 1
                self.send_response(206)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Range", f"bytes {r_start}-{r_end}/{filesize}")
                self.send_header("Content-Length", str(length))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()
                with open(fpath, "rb") as f:
                    f.seek(r_start)
                    remaining = length
                    while remaining > 0:
                        chunk = f.read(min(65536, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
            else:
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(filesize))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()
                with open(fpath, "rb") as f:
                    while True:
                        chunk = f.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)

        elif path == "/incoming":
            self._send_html(INCOMING_HTML)

        elif path in ("/", ""):
            self._send_html(DASHBOARD_HTML)

        else:
            self.send_error(404)

    def do_POST(self):
        path = self.path.split("?")[0]
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length)) if length else {}

        if path == "/api/incoming/approve":
            ids = body.get("ids") or ([body["id"]] if body.get("id") else None)
            gp  = (body.get("genre_parent") or "").strip()
            gs  = (body.get("genre_sub") or "").strip()
            if not ids or not gp:
                self._send_json({"ok": False, "error": "ids and genre_parent required"}, 400)
                return
            n_ok, errors = _approve(ids, gp, gs)
            self._send_json({"ok": True, "n": n_ok, "errors": errors})

        elif path == "/api/incoming/reject":
            ids = body.get("ids") or ([body["id"]] if body.get("id") else None)
            if not ids:
                self._send_json({"ok": False, "error": "ids required"}, 400)
                return
            n = _reject(ids)
            self._send_json({"ok": True, "n": n})

        else:
            self.send_error(404)

    def log_message(self, format, *args):
        pass


# --- Main ---------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="KNOB - Now Playing Web Dashboard")
    parser.add_argument("--port", type=int, default=8080, help="HTTP port (default: 8080)")
    parser.add_argument("--bind", default="0.0.0.0", help="Bind address (default: 0.0.0.0)")
    args = parser.parse_args()

    # Start background DJ detection / Shazam recognition thread
    shazam_thread = threading.Thread(target=_shazam_loop, daemon=True)
    shazam_thread.start()
    if SHAZAM_AVAILABLE:
        print("Shazam recognition: enabled")
    else:
        print("Shazam recognition: disabled (shazamio not installed)")

    server = ThreadingHTTPServer((args.bind, args.port), NowPlayingHandler)
    print(f"Now Playing dashboard: http://{args.bind}:{args.port}/")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    server.server_close()


if __name__ == "__main__":
    main()
