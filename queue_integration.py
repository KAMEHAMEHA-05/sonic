import asyncio
import glob
import json
import os
import sqlite3
import time
from pathlib import Path

import yt_dlp
from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from resolver import resolve_track
from spotify_integration import spotify_get

router = APIRouter()
BASE_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.getenv("SONIC_QUEUE_DB", BASE_DIR / "sonic_queue.sqlite3"))
CACHE_DIR = Path(os.getenv("SONIC_CACHE_DIR", BASE_DIR / "cache")).expanduser()
CACHE_DIR.mkdir(parents=True, exist_ok=True)

# The worker prepares the currently requested item plus at most two upcoming items.
PREPARE_AHEAD = 3
POLL_SECONDS = 1.0


def db():
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    return con


def init_queue_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with db() as con:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("""
            CREATE TABLE IF NOT EXISTS sonic_queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                playlist_id TEXT NOT NULL,
                spotify_track_id TEXT NOT NULL,
                track_json TEXT NOT NULL,
                position INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued',
                youtube_url TEXT,
                cache_path TEXT,
                error TEXT,
                created_at INTEGER NOT NULL DEFAULT (unixepoch()),
                updated_at INTEGER NOT NULL DEFAULT (unixepoch())
            )
        """)
        con.execute("CREATE INDEX IF NOT EXISTS idx_sonic_queue_status ON sonic_queue(status, position)")
        con.execute("""
            UPDATE sonic_queue
            SET status='queued', error=NULL, updated_at=unixepoch()
            WHERE status IN ('resolving', 'downloading')
        """)


def playlist_tracks(playlist_id):
    tracks = []
    offset = 0
    limit = 100

    while True:
        page = spotify_get(
            f"playlists/{playlist_id}/items",
            {"limit": limit, "offset": offset},
        )
        for entry in page.get("items", []):
            track = entry.get("item") or entry.get("track")
            if not track or track.get("type") != "track" or not track.get("id"):
                continue
            album = track.get("album") or {}
            images = album.get("images") or []
            tracks.append({
                "id": track["id"],
                "name": track.get("name") or "Unknown track",
                "artists": [a.get("name", "") for a in track.get("artists", [])],
                "album": album.get("name") or "",
                "duration_ms": track.get("duration_ms") or 0,
                "uri": track.get("uri"),
                "external_urls": track.get("external_urls") or {},
                "image": images[0].get("url") if images else None,
            })

        offset += page.get("limit", limit)
        if offset >= page.get("total", len(tracks)) or not page.get("items"):
            break

    return tracks


def add_playlist_to_queue(playlist_id, selected_track_id):
    tracks = playlist_tracks(playlist_id)
    selected_index = next(
        (i for i, track in enumerate(tracks) if track["id"] == selected_track_id),
        None,
    )
    if selected_index is None:
        raise HTTPException(404, "Selected track was not found in this playlist")

    # Start with the clicked track, then continue through the playlist and wrap
    # around so every playlist track is included exactly once.
    ordered = tracks[selected_index:] + tracks[:selected_index]
    with db() as con:
        con.execute("DELETE FROM sonic_queue")
        for position, track in enumerate(ordered):
            con.execute(
                """INSERT INTO sonic_queue
                   (playlist_id, spotify_track_id, track_json, position, status)
                   VALUES (?, ?, ?, ?, 'queued')""",
                (playlist_id, track["id"], json.dumps(track), position),
            )
        first = con.execute(
            "SELECT id FROM sonic_queue ORDER BY position LIMIT 1"
        ).fetchone()
        return {"queue_id": first["id"], "added": len(ordered)}


def get_queue():
    with db() as con:
        rows = con.execute(
            "SELECT * FROM sonic_queue ORDER BY position, id"
        ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item.pop("cache_path", None)
        item.pop("youtube_url", None)
        item["track"] = json.loads(item.pop("track_json"))
        result.append(item)
    return result


def update_item(item_id, **fields):
    allowed = {"status", "youtube_url", "cache_path", "error"}
    fields = {key: value for key, value in fields.items() if key in allowed}
    if not fields:
        return
    assignments = ", ".join(f"{key}=?" for key in fields)
    with db() as con:
        con.execute(
            f"UPDATE sonic_queue SET {assignments}, updated_at=unixepoch() WHERE id=?",
            (*fields.values(), item_id),
        )


def get_item(item_id):
    with db() as con:
        row = con.execute("SELECT * FROM sonic_queue WHERE id=?", (item_id,)).fetchone()
    if not row:
        return None
    item = dict(row)
    item["track"] = json.loads(item.pop("track_json"))
    return item


def next_pending_item():
    with db() as con:
        active = con.execute(
            """SELECT COUNT(*) AS n FROM sonic_queue
               WHERE status IN ('resolving','downloading','ready','playing')"""
        ).fetchone()["n"]
        if active >= PREPARE_AHEAD:
            return None

        row = con.execute(
            "SELECT * FROM sonic_queue WHERE status='queued' ORDER BY position, id LIMIT 1"
        ).fetchone()
        if not row:
            return None
        con.execute(
            "UPDATE sonic_queue SET status='resolving', updated_at=unixepoch() WHERE id=?",
            (row["id"],),
        )
    item = dict(row)
    item["track"] = json.loads(item.pop("track_json"))
    return item


def prepare_track(item):
    item_id = item["id"]
    try:
        resolved = resolve_track(item["spotify_track_id"])
        match = resolved.get("best_match")
        if not match or match.get("score", 0) < 0.40:
            raise RuntimeError("No sufficiently confident YouTube match found")

        update_item(item_id, status="downloading", youtube_url=match["url"], error=None)

        output_template = str(CACHE_DIR / f"sonic_queue_{item_id}.%(ext)s")
        options = {
            "format": "bestaudio[acodec=opus]/bestaudio/best",
            "outtmpl": output_template,
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "overwrites": True,
            "retries": 2,
            "socket_timeout": 20,
        }
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(match["url"], download=True)
            filepath = None
            downloads = info.get("requested_downloads") or []
            if downloads:
                filepath = downloads[0].get("filepath")
            if not filepath:
                filepath = ydl.prepare_filename(info)

        if not filepath or not Path(filepath).is_file():
            found = sorted(glob.glob(str(CACHE_DIR / f"sonic_queue_{item_id}.*")))
            filepath = found[0] if found else None
        if not filepath:
            raise RuntimeError("Audio download completed but cache file was not found")

        update_item(item_id, status="ready", cache_path=str(filepath), error=None)
    except Exception as exc:
        update_item(item_id, status="error", error=str(exc)[:500])


async def worker_loop():
    while True:
        item = next_pending_item()
        if item:
            await asyncio.to_thread(prepare_track, item)
        else:
            await asyncio.sleep(POLL_SECONDS)


@router.post("/api/queue/play-playlist")
def queue_playlist(payload: dict):
    playlist_id = str(payload.get("playlist_id") or "")
    track_id = str(payload.get("track_id") or "")
    if not playlist_id or not track_id:
        raise HTTPException(422, "playlist_id and track_id are required")
    return add_playlist_to_queue(playlist_id, track_id)


@router.get("/api/queue")
def queue_status():
    return {"items": get_queue()}


@router.post("/api/queue/{item_id}/started")
def queue_started(item_id: int):
    item = get_item(item_id)
    if not item:
        raise HTTPException(404, "Queue item not found")
    if item["status"] != "ready":
        raise HTTPException(409, f"Track is not ready yet ({item['status']})")
    update_item(item_id, status="playing")
    return {"ok": True}


@router.post("/api/queue/{item_id}/finished")
def queue_finished(item_id: int):
    item = get_item(item_id)
    if not item:
        raise HTTPException(404, "Queue item not found")
    update_item(item_id, status="played")
    with db() as con:
        row = con.execute(
            """SELECT id FROM sonic_queue
               WHERE status='ready' AND position > ?
               ORDER BY position, id LIMIT 1""",
            (item["position"],),
        ).fetchone()
    return {"next_id": row["id"] if row else None}


@router.get("/api/queue/{item_id}/stream")
def queue_stream(item_id: int):
    item = get_item(item_id)
    if not item:
        raise HTTPException(404, "Queue item not found")
    if item["status"] not in ("ready", "playing") or not item["cache_path"]:
        raise HTTPException(409, "Track is not prepared yet")
    path = Path(item["cache_path"])
    if not path.is_file():
        raise HTTPException(410, "Prepared audio file is missing")

    content_types = {
        ".webm": "audio/webm",
        ".m4a": "audio/mp4",
        ".mp4": "audio/mp4",
        ".opus": "audio/ogg",
        ".ogg": "audio/ogg",
        ".mp3": "audio/mpeg",
        ".wav": "audio/wav",
    }
    return FileResponse(
        path,
        media_type=content_types.get(path.suffix.lower(), "application/octet-stream"),
        headers={"Cache-Control": "no-store"},
    )


@router.post("/api/queue/reset")
def reset_queue():
    with db() as con:
        rows = con.execute("SELECT cache_path FROM sonic_queue").fetchall()
        con.execute("DELETE FROM sonic_queue")
    for row in rows:
        if row["cache_path"]:
            try:
                Path(row["cache_path"]).unlink(missing_ok=True)
            except OSError:
                pass
    return {"ok": True}


def start_queue_worker(app):
    init_queue_db()
    app.state.sonic_queue_worker = asyncio.create_task(worker_loop())


async def stop_queue_worker(app):
    task = getattr(app.state, "sonic_queue_worker", None)
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
