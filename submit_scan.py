#!/usr/bin/env python3
"""submit_scan.py - Import audio files from user home directories into the KNOB staging area.

Scans ~/radio/ and ~/music/ for each regular user account. Copies new audio files
to /media/radio/incoming/<username>/ and registers them in genre_index.db with
status='pending' for admin review before they enter the rotation.

Run as root (or a user with read access to all home dirs).

Usage:
    python3 submit_scan.py [--dry-run] [--user USERNAME]
"""

import argparse
import hashlib
import os
import pwd
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

MEDIA_ROOT = Path("/media/radio")
INCOMING_DIR = MEDIA_ROOT / "incoming"
DB_PATH = MEDIA_ROOT / "genre_index.db"

SCAN_SUBDIRS = ["radio", "music"]
AUDIO_EXTS = {".mp3", ".flac", ".ogg", ".wav", ".aac", ".m4a"}

# Formats Liquidsoap can't play natively, or lossless — transcode to OGG Vorbis q8
CONVERT_EXTS = {".flac", ".wav", ".aac", ".m4a"}

# Accounts that run services or belong to admins — don't scan these
SKIP_USERS = {"radio", "nbradio", "nthmost"}

# Files land owned by this user so the nowplaying service can move them
RADIO_UID = pwd.getpwnam("radio").pw_uid
RADIO_GID = pwd.getpwnam("radio").pw_gid


def regular_users():
    """Yield (username, home_dir) for UID 1000-59999 accounts not in SKIP_USERS."""
    for entry in pwd.getpwall():
        if 1000 <= entry.pw_uid < 60000 and entry.pw_name not in SKIP_USERS:
            home = Path(entry.pw_dir)
            if home.exists() and home.is_dir():
                yield entry.pw_name, home


def sha256_of(path, chunk=65536):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while data := f.read(chunk):
            h.update(data)
    return h.hexdigest()


def read_tags(path):
    """Extract ID3/Vorbis tags via mutagen. Returns dict; values may be None."""
    result = {"title": None, "artist": None, "album": None, "genre_raw": None, "duration": None}
    try:
        from mutagen import File as MuFile
        mf = MuFile(path, easy=True)
        if mf is None:
            return result
        def first(key):
            v = mf.get(key)
            return str(v[0]) if v else None
        result["title"]     = first("title")
        result["artist"]    = first("artist")
        result["album"]     = first("album")
        result["genre_raw"] = first("genre")
        if hasattr(mf, "info") and hasattr(mf.info, "length"):
            result["duration"] = mf.info.length
    except Exception:
        pass
    return result


def convert_to_ogg(src_path, dest_path):
    """Transcode src_path to OGG Vorbis q8 at dest_path, preserving all tags.

    Returns True on success, False on ffmpeg error.
    """
    result = subprocess.run(
        [
            "ffmpeg", "-y", "-loglevel", "error",
            "-i", str(src_path),
            "-c:a", "libvorbis", "-q:a", "8",
            "-map_metadata", "0",
            str(dest_path),
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        print(f"  [warn] ffmpeg failed: {result.stderr.strip()}")
        return False
    return True


def ensure_schema(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS submissions (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            track_id     INTEGER REFERENCES tracks(id),
            submitted_by TEXT NOT NULL,
            source_path  TEXT NOT NULL,
            sha256       TEXT NOT NULL UNIQUE,
            status       TEXT NOT NULL DEFAULT 'pending',
            submitted_at TEXT NOT NULL DEFAULT (datetime('now')),
            reviewed_at  TEXT,
            reviewed_by  TEXT,
            notes        TEXT
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS idx_submissions_status ON submissions(status)")
    db.commit()


def already_imported(db, sha256):
    return db.execute("SELECT 1 FROM submissions WHERE sha256=?", (sha256,)).fetchone() is not None


def dest_path_for(username, src_path, sha256):
    """Return destination path under incoming/<username>/, resolving name collisions."""
    dest_dir = INCOMING_DIR / username
    candidate = dest_dir / src_path.name
    if candidate.exists():
        candidate = dest_dir / f"{src_path.stem}_{sha256[:8]}{src_path.suffix}"
    return candidate


def import_file(db, username, src_path, sha256, dry_run):
    needs_conv = src_path.suffix.lower() in CONVERT_EXTS
    # Converted files land with .ogg extension regardless of source format
    effective_name = src_path.with_suffix(".ogg") if needs_conv else src_path
    dest = dest_path_for(username, effective_name, sha256)

    # Read tags from the original before any conversion
    tags = read_tags(src_path)

    action = ("convert→ogg" if needs_conv else "copy") + (" [dry-run]" if dry_run else "")
    print(f"  [{action}] {src_path.name}  →  incoming/{username}/{dest.name}")
    if tags["artist"] or tags["title"]:
        print(f"            {tags.get('artist','?')} — {tags.get('title','?')}"
              + (f"  [{tags['genre_raw']}]" if tags["genre_raw"] else ""))

    if dry_run:
        return

    dest.parent.mkdir(parents=True, exist_ok=True)
    os.chown(dest.parent, RADIO_UID, RADIO_GID)

    if needs_conv:
        with tempfile.NamedTemporaryFile(suffix=".ogg", delete=False) as tmp:
            tmp_path = Path(tmp.name)
        try:
            if not convert_to_ogg(src_path, tmp_path):
                return
            shutil.move(str(tmp_path), dest)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
    else:
        shutil.copy2(src_path, dest)

    os.chown(dest, RADIO_UID, RADIO_GID)
    os.chmod(dest, 0o644)

    stat = dest.stat()
    rel_dest = str(dest.relative_to(MEDIA_ROOT))
    cur = db.execute("""
        INSERT OR IGNORE INTO tracks
            (path, filename, directory, filesize, mtime, duration,
             content_type, genre_raw, artist, title, album)
        VALUES (?, ?, ?, ?, ?, ?, 'song', ?, ?, ?, ?)
    """, (
        rel_dest,
        dest.name,
        str(dest.parent.relative_to(MEDIA_ROOT)),
        stat.st_size,
        stat.st_mtime,
        tags["duration"],
        tags["genre_raw"],
        tags["artist"],
        tags["title"],
        tags["album"],
    ))
    track_id = cur.lastrowid or db.execute(
        "SELECT id FROM tracks WHERE path=?", (rel_dest,)
    ).fetchone()[0]

    db.execute("""
        INSERT OR IGNORE INTO submissions (track_id, submitted_by, source_path, sha256)
        VALUES (?, ?, ?, ?)
    """, (track_id, username, str(src_path), sha256))
    db.commit()


def scan_user(username, home_dir, db, dry_run):
    imported = 0
    skipped  = 0
    for subdir in SCAN_SUBDIRS:
        scan_root = home_dir / subdir
        if not scan_root.is_dir():
            continue
        for root, dirs, files in os.walk(scan_root):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for fname in sorted(files):
                fpath = Path(root) / fname
                if fpath.suffix.lower() not in AUDIO_EXTS:
                    continue
                try:
                    sha = sha256_of(fpath)
                except PermissionError:
                    print(f"  [skip] {fpath.name}  (permission denied)")
                    skipped += 1
                    continue
                if already_imported(db, sha):
                    skipped += 1
                    continue
                import_file(db, username, fpath, sha, dry_run)
                imported += 1
    return imported, skipped


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true",
                    help="Show what would be imported without copying or writing to DB")
    ap.add_argument("--user", metavar="USERNAME",
                    help="Scan only this user (default: all regular accounts)")
    args = ap.parse_args()

    db = sqlite3.connect(DB_PATH)
    ensure_schema(db)

    if args.user:
        try:
            pw = pwd.getpwnam(args.user)
            users = [(pw.pw_name, Path(pw.pw_dir))]
        except KeyError:
            print(f"Unknown user: {args.user}", file=sys.stderr)
            sys.exit(1)
    else:
        users = list(regular_users())

    total_imported = 0
    total_skipped  = 0

    for username, home_dir in users:
        print(f"\n── {username} ({home_dir}) ──")
        try:
            n_in, n_sk = scan_user(username, home_dir, db, args.dry_run)
        except PermissionError:
            print(f"  [warn] cannot read {home_dir}, skipping")
            continue
        total_imported += n_in
        total_skipped  += n_sk
        if n_in == 0 and n_sk == 0:
            print("  (nothing found)")

    verb = "Would import" if args.dry_run else "Imported"
    print(f"\n{verb} {total_imported} file(s), skipped {total_skipped} (already known or no permission).")
    db.close()


if __name__ == "__main__":
    main()
