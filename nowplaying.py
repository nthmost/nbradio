#!/usr/bin/env python3
"""KNOB - Now Playing HUD

Low-tech terminal display showing current track, schedule, and stream info.
Uses Rich for rendering, polls Icecast JSON + Liquidsoap telnet for data.
"""

import argparse
import json
import time
import urllib.request
from datetime import datetime

from rich.console import Console
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text
from rich.console import Group

from radio_common import (
    get_scheduled_source,
    get_next_change,
    fetch_icecast_status,
    get_harbor_status,
    get_remaining,
    get_telnet_metadata,
    format_duration,
    format_hour,
)


RADIO_API_URL = "http://localhost:8081/api/genre"


def fetch_genre_override():
    """Fetch current genre override from the radio API."""
    try:
        req = urllib.request.Request(RADIO_API_URL, headers={"User-Agent": "nowplaying"})
        with urllib.request.urlopen(req, timeout=2) as resp:
            data = json.loads(resp.read().decode())
        if data.get("active"):
            genre = data.get("genre", "")
            subgenre = data.get("subgenre")
            if subgenre:
                return f"{genre} / {subgenre}"
            return genre
    except Exception:
        pass
    return None


def build_display(icecast, telnet_meta, remaining, genre_override=None,
                   harbor_status=None):
    """Build the Rich display."""
    now = datetime.now()
    hour = now.hour
    current_source, current_fmt = get_scheduled_source(hour)
    next_hour, next_source = get_next_change(hour)

    dj_connected = harbor_status and harbor_status.get("connected", False)

    # Track info
    artist = ""
    title = ""
    filename = ""

    if telnet_meta:
        artist = telnet_meta.get("artist", "")
        title = telnet_meta.get("title", "")
        filename = telnet_meta.get("filename", "")

    # Fall back to Icecast data if telnet didn't have it
    if icecast and not (artist and title):
        artist = artist or icecast.get("artist", "")
        title = title or icecast.get("title", "")

    # Build the track display
    if artist and title:
        track_text = Text()
        track_text.append(artist, style="bold cyan")
        track_text.append(" - ", style="dim")
        track_text.append(title, style="bold white")
    elif title:
        track_text = Text(title, style="bold white")
    elif filename:
        # Show just the filename basename if no metadata
        import os
        track_text = Text(os.path.basename(filename), style="bold white")
    else:
        track_text = Text("No track info", style="dim")

    # Remaining time
    remaining_text = format_duration(remaining)

    # Source from filename path or DJ status
    if dj_connected:
        detected_source = "LIVE DJ"
    elif filename:
        if "MOBCOIN" in filename:
            detected_source = "Noisefloor"
        elif "pandoras_box" in filename:
            detected_source = "Pandora's Box"
        else:
            detected_source = "AUTODJ"
    else:
        detected_source = ""

    source_display = detected_source or current_source

    # Listeners
    listeners = 0
    peak = 0
    if icecast:
        listeners = icecast.get("listeners", 0)
        peak = icecast.get("listener_peak", 0)

    # Main track panel
    track_table = Table(show_header=False, box=None, padding=(0, 1))
    track_table.add_column("label", style="dim", width=12)
    track_table.add_column("value")

    track_table.add_row("NOW PLAYING", track_text)
    track_table.add_row("REMAINING", Text(remaining_text, style="yellow"))
    track_table.add_row("SOURCE", Text(source_display, style="green bold"))
    if genre_override:
        track_table.add_row("GENRE", Text(genre_override, style="bold magenta"))

    track_panel = Panel(
        track_table,
        title="[bold]KNOB[/bold]",
        border_style="blue",
        padding=(1, 2),
    )

    # Schedule + stats panel
    info_table = Table(show_header=False, box=None, padding=(0, 1))
    info_table.add_column("label", style="dim", width=12)
    info_table.add_column("value")

    info_table.add_row(
        "SCHEDULE",
        Text(f"{current_source} until {format_hour(next_hour)}", style="white"),
    )
    if next_source:
        info_table.add_row(
            "UP NEXT",
            Text(f"{next_source} at {format_hour(next_hour)}", style="magenta"),
        )
    info_table.add_row(
        "LISTENERS",
        Text(f"{listeners} (peak: {peak})", style="cyan"),
    )
    info_table.add_row(
        "TIME",
        Text(now.strftime("%I:%M:%S %p"), style="dim"),
    )

    info_panel = Panel(
        info_table,
        border_style="dim",
        padding=(0, 2),
    )

    # DJ connection instructions
    dj_table = Table(show_header=False, box=None, padding=(0, 1))
    dj_table.add_column("label", style="dim", width=12)
    dj_table.add_column("value")

    dj_table.add_row(
        "PROTOCOL",
        Text("Shoutcast / Icecast source client", style="white"),
    )
    dj_table.add_row(
        "HOST:PORT",
        Text("beyla:8005", style="bold green"),
    )
    dj_table.add_row(
        "USER",
        Text("nbradio", style="yellow"),
    )
    dj_table.add_row(
        "PASSWORD",
        Text("nbradio", style="yellow"),
    )
    dj_table.add_row(
        "APPS",
        Text("OBS (recommended), Mixxx, Audio Hijack, or any Shoutcast-compatible source", style="dim"),
    )

    dj_panel = Panel(
        dj_table,
        title="[bold]Connect as Live DJ[/bold]",
        border_style="dim magenta",
        padding=(0, 2),
    )

    return Group(track_panel, info_panel, dj_panel)


def main():
    parser = argparse.ArgumentParser(description="KNOB - Now Playing HUD")
    parser.add_argument(
        "--interval", type=float, default=2.0, help="Refresh interval in seconds"
    )
    args = parser.parse_args()

    console = Console()

    with Live(console=console, refresh_per_second=2, screen=True) as live:
        while True:
            try:
                icecast = fetch_icecast_status()
                telnet_meta = get_telnet_metadata()
                remaining = get_remaining()
                genre_override = fetch_genre_override()
                harbor_status = get_harbor_status()
                display = build_display(icecast, telnet_meta, remaining,
                                        genre_override, harbor_status)
                live.update(display)
            except KeyboardInterrupt:
                break
            except Exception:
                pass
            time.sleep(args.interval)


if __name__ == "__main__":
    main()
