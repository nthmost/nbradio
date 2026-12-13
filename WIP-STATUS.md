# ⚠️ UNCOMMITTED WORK IN THIS CLONE — read before starting new work

As of 2026-10-19 this working tree has unaudited in-progress changes that were
**deliberately left uncommitted**. Run `git status` to see them. Highlights:

- `nowplaying_web.py`  — large rewrite (+481 lines), state unknown
- `genre/` package     — deleted (−2003 lines) + `requirements-genre.txt` removed
- `radio.service`      — `ExecStartPre` playlist-regen line removed (ALREADY live; just uncommitted)
- `nowplaying.service`, `radio-listener.service`, `CLAUDE.md` — minor edits
- `admin.service` → `knob-admin.service` — staged rename
- `submit_scan.py`     — new, untracked

**Bring this up with Naomi and decide what to commit/discard BEFORE doing new work.**
Do NOT `git clean` / `reset --hard` — nothing here is backed up elsewhere.

(The live KNOB config `/etc/liquidsoap/radio.liq` is byte-identical to the committed
repo as of 2026-10-19; this WIP does not affect it. This file is intentionally
untracked. Pending task: ReplayGain loudness normalization in radio.liq.)
