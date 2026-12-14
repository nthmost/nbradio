#!/bin/sh
# radio-listener-watchdog: restart radio-listener (mpv -> ALSA jack) if playback
# stalls while the stream is up.
#
# Why: under CPU contention mpv can wedge with the PCM device held but stuck
# (state PREPARED, hw_ptr not advancing). mpv never exits, so Restart=always
# never fires and the jack goes silent until someone notices (2026-12-13).
#
# Every INTERVAL s: if radio-listener is active and icecast has a source on the
# mount, the card's playback hw_ptr must be advancing in state RUNNING. After
# STALL_CHECKS bad checks in a row, restart radio-listener (then wait COOLDOWN).
# Installed to /usr/local/bin/; run by radio-listener-watchdog.service (root).
CARD="${CARD:-PCH}"
INTERVAL="${INTERVAL:-5}"
STALL_CHECKS="${STALL_CHECKS:-4}"
COOLDOWN="${COOLDOWN:-60}"
STATUS="/proc/asound/$CARD/pcm0p/sub0/status"
ICECAST="${ICECAST_STATUS:-http://localhost:8000/status-json.xsl}"

bad=0; last=""
while :; do
    sleep "$INTERVAL"
    if ! systemctl -q is-active radio-listener; then bad=0; last=""; continue; fi
    # No source on the mount (liquidsoap down/restarting): silence is expected.
    if ! curl -fs -m 3 "$ICECAST" | grep -q '"listenurl"'; then bad=0; last=""; continue; fi

    state=$(sed -n 's/^state: *//p' "$STATUS" 2>/dev/null)
    ptr=$(sed -n 's/^hw_ptr *: *//p' "$STATUS" 2>/dev/null)
    if [ "$state" = "RUNNING" ] && [ -n "$ptr" ] && [ "$ptr" != "$last" ]; then
        bad=0
    else
        bad=$((bad + 1))
    fi
    last="$ptr"

    if [ "$bad" -ge "$STALL_CHECKS" ]; then
        echo "playback stalled (state=${state:-closed} hw_ptr=${ptr:-none}) for $((bad * INTERVAL))s; restarting radio-listener"
        systemctl restart radio-listener
        bad=0; last=""
        sleep "$COOLDOWN"
    fi
done
