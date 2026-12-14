"""Shared KNOB helpers: schedule, Icecast status, liquidsoap telnet parsing.

No third-party imports, so it works under the system python (radio-api) as well
as the venv (nowplaying). Telnet here is for radio-api's fallback/seed path and
the nowplaying CLI; the live now-playing state comes from radio.liq's push events.
"""

import json
import socket
import urllib.request


# Schedule definition (must match radio.liq)
SCHEDULE = [
    (22, 2, "Noisefloor", "random"),
    (10, 11, "Pandora's Box", "show"),
    (17, 18, "Pandora's Box", "show"),
    (0, 24, "AUTODJ", "show"),  # default/fallback
]

ICECAST_URL = "http://localhost:8000/status-json.xsl"
TELNET_HOST = "localhost"
TELNET_PORT = 1234


def get_scheduled_source(hour):
    """Return the scheduled source name for a given hour."""
    for start, end, name, fmt in SCHEDULE:
        if start < end:
            if start <= hour < end:
                return name, fmt
        else:  # wraps midnight (e.g. 22-2)
            if hour >= start or hour < end:
                return name, fmt
    return "AUTODJ", "show"


def get_next_change(hour):
    """Return (next_hour, next_source) for the next schedule transition."""
    current_source, _ = get_scheduled_source(hour)
    for h in range(1, 25):
        check = (hour + h) % 24
        source, fmt = get_scheduled_source(check)
        if source != current_source:
            return check, source
    return None, None


def fetch_icecast_status():
    """Fetch stream status from Icecast JSON endpoint."""
    try:
        req = urllib.request.Request(ICECAST_URL, headers={"User-Agent": "nowplaying"})
        with urllib.request.urlopen(req, timeout=3) as resp:
            data = json.loads(resp.read().decode())
        source = data.get("icestats", {}).get("source", {})
        if isinstance(source, list):
            source = source[0] if source else {}
        return {
            "artist": source.get("artist", ""),
            "title": source.get("title", ""),
            "listeners": source.get("listeners", 0),
            "listener_peak": source.get("listener_peak", 0),
            "stream_start": source.get("stream_start", ""),
            "bitrate": source.get("audio_bitrate", ""),
            "samplerate": source.get("audio_samplerate", ""),
        }
    except Exception:
        return None


def telnet_command(cmd, timeout=2):
    """Send a command to Liquidsoap telnet and return the response."""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect((TELNET_HOST, TELNET_PORT))
        sock.sendall((cmd + "\nquit\n").encode())
        response = b""
        while True:
            try:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                response += chunk
            except socket.timeout:
                break
        sock.close()
        text = response.decode(errors="replace").strip()
        # Strip Liquidsoap telnet trailers (Bye! from quit, END from response)
        lines = text.splitlines()
        while lines and lines[-1].strip() in ("END", "Bye!"):
            lines.pop()
        return "\n".join(lines).strip()
    except Exception:
        return None


def telnet_batch(cmds, timeout=2):
    """Send several commands over ONE telnet connection; return their responses.

    liquidsoap ends each command's reply with an "END" line. Returns a list the
    same length as cmds (None entries on failure).
    """
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect((TELNET_HOST, TELNET_PORT))
        sock.sendall(("\n".join(cmds) + "\nquit\n").encode())
        response = b""
        while True:
            try:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                response += chunk
            except socket.timeout:
                break
        sock.close()
    except Exception:
        return [None] * len(cmds)
    replies, cur = [], []
    for line in response.decode(errors="replace").splitlines():
        if line.strip() == "END":
            replies.append("\n".join(cur).strip())
            cur = []
        else:
            cur.append(line)
    replies = replies[:len(cmds)]
    return replies + [None] * (len(cmds) - len(replies))


def get_harbor_status(resp=None):
    """Check if a live DJ is connected to the harbor input.

    resp: an already-fetched "input.harbor.status" reply (from telnet_batch).
    """
    if resp is None:
        resp = telnet_command("input.harbor.status")
    if resp and "connected from" in resp.lower():
        # Response: "source client connected from 10.21.1.94"
        ip = resp.strip().split()[-1]
        return {"connected": True, "client_ip": ip}
    return {"connected": False, "client_ip": None}


# liquidsoap 2.4: the icecast output's telnet id is "output.icecast"
# (was "/stream_ogg" on the old box). Set OUTPUT_ID to match radio.liq.
OUTPUT_ID = "output.icecast"


def get_remaining(resp=None):
    """Get seconds remaining on current track from Liquidsoap.

    resp: an already-fetched "<output>.remaining" reply (from telnet_batch).
    """
    if resp is None:
        resp = telnet_command(f"{OUTPUT_ID}.remaining")
    if resp:
        for line in resp.splitlines():
            line = line.strip()
            try:
                return float(line)
            except ValueError:
                continue
    return None


def parse_meta_block(text):
    """Parse key=value lines from a metadata response block."""
    meta = {}
    for line in text.splitlines():
        if "=" in line:
            key, _, val = line.partition("=")
            meta[key.strip()] = val.strip().strip('"')
    return meta


def _on_air_filename(meta):
    """Find the on-air file by matching title/artist against live requests.

    liquidsoap 2.4 has no request.on_air and the output metadata carries no
    rid/filename, so match the newest request whose title+artist agree.
    """
    key = (meta.get("title", ""), meta.get("artist", ""))
    if _filename_cache.get("key") == key:      # same track as last time: no telnet
        return _filename_cache["filename"]
    found = None
    rids = (telnet_command("request.all") or "").split()
    for rid in sorted((r for r in rids if r.isdigit()), key=int, reverse=True):
        req = parse_meta_block(telnet_command(f"request.metadata {rid}") or "")
        if (req.get("title", "") == key[0]
                and req.get("artist", "") == key[1]
                and req.get("filename")):
            found = req["filename"]
            break
    if found:  # only cache hits, so a miss is retried next poll
        _filename_cache.update(key=key, filename=found)
    return found


# (title, artist) -> filename of the on-air request; looked up once per track.
_filename_cache = {"key": None, "filename": None}


def get_telnet_metadata(resp=None):
    """Get current track metadata from Liquidsoap telnet.

    resp: an already-fetched "<output>.metadata" reply (from telnet_batch).
    """
    if resp is None:
        resp = telnet_command(f"{OUTPUT_ID}.metadata")
    if not resp:
        return None

    # Blocks look like "--- N ---"; in liquidsoap 2.4 N=1 is the most recent.
    blocks = {}
    for chunk in resp.split("--- ")[1:]:
        num, _, body = chunk.partition(" ---")
        if num.strip().isdigit():
            blocks[int(num)] = parse_meta_block(body)
    meta = next((blocks[n] for n in sorted(blocks) if blocks[n]), None)
    if not meta:
        return None

    filename = _on_air_filename(meta)
    if filename:
        meta["filename"] = filename
    return meta


def format_duration(seconds):
    """Format seconds as M:SS."""
    if seconds is None or seconds < 0:
        return "--:--"
    m = int(seconds) // 60
    s = int(seconds) % 60
    return f"{m}:{s:02d}"


def format_hour(h):
    """Format hour as 12h time."""
    if h == 0 or h == 24:
        return "12am"
    elif h == 12:
        return "12pm"
    elif h < 12:
        return f"{h}am"
    else:
        return f"{h-12}pm"
