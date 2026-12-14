#!/usr/bin/env python3
"""KNOB - Now Playing HUD

Low-tech terminal display showing current track, schedule, and stream info.
Uses Rich for rendering; all data comes from radio-api /api/now-playing.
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



RADIO_API_NOW_PLAYING = "http://localhost:8081/api/now-playing"


def fetch_now_playing():
    """Everything this HUD shows comes from radio-api (it owns liquidsoap state)."""
    try:
        req = urllib.request.Request(RADIO_API_NOW_PLAYING, headers={"User-Agent": "nowplaying"})
        with urllib.request.urlopen(req, timeout=3) as resp:
            return json.loads(resp.read().decode())
    except Exception:
        return None


def format_genre_override(g):
    if not g:
        return None
    return f"{g['genre']} / {g['subgenre']}" if g.get("subgenre") else g.get("genre")


def build_display(np):
    """Build the Rich display from radio-api's /api/now-playing dict (or None)."""
    now = datetime.now()
    np = np or {}

    artist = np.get("artist", "")
    title = np.get("title", "")
    filename = np.get("filename", "")

    if not np:
        track_text = Text("radio-api unreachable", style="bold red")
    elif artist and title:
        track_text = Text()
        track_text.append(artist, style="bold cyan")
        track_text.append(" - ", style="dim")
        track_text.append(title, style="bold white")
    elif title:
        track_text = Text(title, style="bold white")
    elif filename:
        track_text = Text(filename, style="bold white")
    else:
        track_text = Text("No track info", style="dim")

    remaining_text = np.get("remaining_fmt", "--:--")
    source_display = np.get("source", "")
    current_source = np.get("scheduled_source", "")
    next_source = np.get("next_source", "")
    next_hour_fmt = np.get("next_hour_fmt", "")
    listeners = np.get("listeners", 0)
    peak = np.get("listener_peak", 0)
    genre_override = format_genre_override(np.get("genre_override"))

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
        Text(f"{current_source} until {next_hour_fmt}", style="white"),
    )
    if next_source:
        info_table.add_row(
            "UP NEXT",
            Text(f"{next_source} at {next_hour_fmt}", style="magenta"),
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
                live.update(build_display(fetch_now_playing()))
            except KeyboardInterrupt:
                break
            except Exception:
                pass
            time.sleep(args.interval)


if __name__ == "__main__":
    main()
