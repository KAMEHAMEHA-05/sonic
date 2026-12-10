import os
import secrets
import sqlite3
import time
from pathlib import Path
from urllib.parse import urlencode

import requests
from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import RedirectResponse
from dotenv import load_dotenv

load_dotenv()

router = APIRouter()

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.getenv("SONIC_SPOTIFY_DB", BASE_DIR / "sonic_spotify.sqlite3"))
SPOTIFY_AUTHORIZE = "https://accounts.spotify.com/authorize"
SPOTIFY_TOKEN = "https://accounts.spotify.com/api/token"
SPOTIFY_API = "https://api.spotify.com/v1"

SCOPES = "playlist-read-private playlist-read-collaborative"


def db():
    con = sqlite3.connect(DB_PATH, timeout=20)
    con.row_factory = sqlite3.Row
    return con


def init_spotify_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with db() as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS spotify_tokens (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                access_token TEXT NOT NULL,
                refresh_token TEXT NOT NULL,
                expires_at INTEGER NOT NULL
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS spotify_oauth_states (
                state TEXT PRIMARY KEY,
                expires_at INTEGER NOT NULL
            )
        """)


def encryption():
    key = os.getenv("SPOTIFY_TOKEN_ENCRYPTION_KEY", "")
    if not key:
        raise HTTPException(
            500,
            "Missing SPOTIFY_TOKEN_ENCRYPTION_KEY in .env. Generate one with Fernet.",
        )
    try:
        return Fernet(key.encode())
    except Exception:
        raise HTTPException(500, "SPOTIFY_TOKEN_ENCRYPTION_KEY is invalid.")


def encrypt(value):
    return encryption().encrypt(value.encode()).decode()


def decrypt(value):
    try:
        return encryption().decrypt(value.encode()).decode()
    except InvalidToken:
        raise HTTPException(
            500,
            "Could not decrypt saved Spotify tokens. Check SPOTIFY_TOKEN_ENCRYPTION_KEY.",
        )


def spotify_config():
    client_id = os.getenv("SPOTIFY_CLIENT_ID")
    client_secret = os.getenv("SPOTIFY_CLIENT_SECRET")
    redirect_uri = os.getenv(
        "SPOTIFY_REDIRECT_URI",
        "http://127.0.0.1:8002/api/spotify/callback",
    )
    if not client_id or not client_secret:
        raise HTTPException(500, "Set SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET in .env.")
    return client_id, client_secret, redirect_uri


def save_state(state):
    with db() as con:
        con.execute("DELETE FROM spotify_oauth_states WHERE expires_at <= ?", (int(time.time()),))
        con.execute(
            "INSERT INTO spotify_oauth_states(state, expires_at) VALUES (?, ?)",
            (state, int(time.time()) + 600),
        )


def consume_state(state):
    with db() as con:
        row = con.execute(
            "SELECT state FROM spotify_oauth_states WHERE state=? AND expires_at>?",
            (state, int(time.time())),
        ).fetchone()
        con.execute("DELETE FROM spotify_oauth_states WHERE state=?", (state,))
        return row is not None


def save_tokens(payload, previous_refresh_token=None):
    refresh_token = payload.get("refresh_token") or previous_refresh_token
    if not refresh_token:
        raise HTTPException(502, "Spotify did not return a refresh token. Reconnect Spotify.")
    expires_at = int(time.time()) + int(payload["expires_in"]) - 60
    with db() as con:
        con.execute(
            """
            INSERT INTO spotify_tokens(id, access_token, refresh_token, expires_at)
            VALUES (1, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                access_token=excluded.access_token,
                refresh_token=excluded.refresh_token,
                expires_at=excluded.expires_at
            """,
            (encrypt(payload["access_token"]), encrypt(refresh_token), expires_at),
        )


def token_request(data):
    client_id, client_secret, _ = spotify_config()
    response = requests.post(
        SPOTIFY_TOKEN,
        data=data,
        auth=(client_id, client_secret),
        timeout=20,
    )
    if not response.ok:
        raise HTTPException(
            502,
            f"Spotify token exchange failed ({response.status_code}): {response.text[:300]}",
        )
    return response.json()


def refresh_access_token(force=False):
    with db() as con:
        row = con.execute("SELECT * FROM spotify_tokens WHERE id=1").fetchone()

    if not row:
        raise HTTPException(409, "Spotify is not connected. Click Connect Spotify first.")

    if not force and row["expires_at"] > int(time.time()) + 30:
        return decrypt(row["access_token"])

    refresh_token = decrypt(row["refresh_token"])
    payload = token_request({
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
    })
    save_tokens(payload, previous_refresh_token=refresh_token)
    return payload["access_token"]


def spotify_get(path, params=None):
    token = refresh_access_token()
    response = requests.get(
        f"{SPOTIFY_API}/{path.lstrip('/')}",
        headers={"Authorization": f"Bearer {token}"},
        params=params,
        timeout=25,
    )

    if response.status_code == 401:
        token = refresh_access_token(force=True)
        response = requests.get(
            f"{SPOTIFY_API}/{path.lstrip('/')}",
            headers={"Authorization": f"Bearer {token}"},
            params=params,
            timeout=25,
        )

    if response.status_code == 429:
        retry_after = response.headers.get("Retry-After", "a short while")
        raise HTTPException(429, f"Spotify rate limit. Retry after {retry_after} seconds.")
    if response.status_code in (401, 403):
        raise HTTPException(response.status_code, "Spotify authorization failed. Reconnect Spotify.")
    if not response.ok:
        raise HTTPException(502, f"Spotify API error ({response.status_code}): {response.text[:300]}")
    return response.json()


@router.on_event("startup")
def _startup():
    init_spotify_db()


@router.get("/api/spotify/connect")
def spotify_connect():
    """Start Spotify's server-side Authorization Code flow."""
    client_id, _, redirect_uri = spotify_config()
    state = secrets.token_urlsafe(32)
    save_state(state)

    params = {
        "client_id": client_id,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "scope": SCOPES,
        "state": state,
    }
    return RedirectResponse(f"{SPOTIFY_AUTHORIZE}?{urlencode(params)}")


@router.get("/api/spotify/callback")
def spotify_callback(code: str = "", state: str = "", error: str = ""):
    """Spotify redirects here after the user approves or denies access."""
    if error:
        return RedirectResponse("/?spotify=denied")
    if not code or not state or not consume_state(state):
        raise HTTPException(400, "Invalid or expired Spotify OAuth state.")

    _, _, redirect_uri = spotify_config()
    payload = token_request({
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
    })
    save_tokens(payload)
    return RedirectResponse("/?spotify=connected")


@router.get("/api/spotify/status")
def spotify_status():
    with db() as con:
        row = con.execute("SELECT expires_at FROM spotify_tokens WHERE id=1").fetchone()
    return {"connected": row is not None}


@router.post("/api/spotify/disconnect")
def spotify_disconnect():
    with db() as con:
        con.execute("DELETE FROM spotify_tokens WHERE id=1")
    return {"connected": False}


@router.get("/api/playlists")
def get_playlists(
    limit: int = Query(default=50, ge=1, le=50),
    offset: int = Query(default=0, ge=0),
):
    """Return playlists in the shape consumed by the current index.html."""
    data = spotify_get("me/playlists", {"limit": limit, "offset": offset})
    items = []

    for playlist in data.get("items", []):
        images = playlist.get("images") or []
        tracks_info = playlist.get("tracks") or playlist.get("items") or {}
        items.append({
            "id": playlist["id"],
            "name": playlist.get("name") or "Untitled playlist",
            "description": playlist.get("description") or "",
            "total": tracks_info.get("total", 0),
            "image": images[0].get("url") if images else None,
            "owner": (playlist.get("owner") or {}).get("display_name") or "",
            "spotify_url": (playlist.get("external_urls") or {}).get("spotify"),
        })

    return {
        "items": items,
        "total": data.get("total", len(items)),
        "limit": data.get("limit", limit),
        "offset": data.get("offset", offset),
        "next": data.get("next"),
    }


@router.get("/api/playlists/{playlist_id}/tracks")
def get_playlist_tracks(playlist_id: str):
    """Return normalized track metadata for the playlist view."""
    tracks = []
    offset = 0
    limit = 100

    while True:
        page = spotify_get(
            f"playlists/{playlist_id}/items",
            {"limit": limit, "offset": offset},
        )

        for entry in page.get("items", []):
            # Spotify's current response uses `item`; tolerate `track` too.
            track = entry.get("item") or entry.get("track")
            if not track or track.get("type") != "track":
                continue

            album = track.get("album") or {}
            artists = track.get("artists") or []
            images = album.get("images") or []
            external_urls = track.get("external_urls") or {}

            tracks.append({
                "id": track.get("id"),
                "name": track.get("name") or "Unknown track",
                "artists": [artist.get("name", "") for artist in artists],
                "album": album.get("name") or "",
                "duration_ms": track.get("duration_ms") or 0,
                "uri": track.get("uri"),
                "external_urls": external_urls,
                "image": images[0].get("url") if images else None,
                "is_local": bool(entry.get("is_local")),
            })

        total = page.get("total", len(tracks))
        offset += page.get("limit", limit)
        if offset >= total or not page.get("items"):
            break

    return {"items": tracks, "total": len(tracks)}
