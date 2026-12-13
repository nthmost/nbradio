# WIP status — beyla-rescue-2026-12-12 branch

The uncommitted work that used to sit in beyla's clone (big `nowplaying_web.py` rewrite,
`genre/` deletion, `knob-admin.service` rename, `submit_scan.py`) was **rescued into commit
`4d511b9`** on this branch before beyla was wiped (2026-12-12). Nothing is uncommitted anymore.

It is still **unaudited**. Later commits on this branch removed Shazam (`1e7b3bc`) and adapted
radio.liq to the ffmpeg-less liquidsoap 2.4.7 + sample-library fallback. Merging to `main` is
Naomi's call.

Rebuild status and next steps: `nthmost-systems/beyla-from-scratch/HANDOFF.md`.

**2026-12-13:** `nowplaying_web.py` trimmed to the dashboard + `/api/now-playing` only.
The `/incoming` submission-review queue and the genre-override badge (both genre_index.db /
radio_api `:8081` features) were removed. The page's play button now pulls the stream from
icecast `:8000` on the same host, since there is no Apache front anymore.
