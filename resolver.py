
import os
import re
import time
import unicodedata
from difflib import SequenceMatcher

import requests
import yt_dlp


SPOTIFY_TOKEN_URL = "https://accounts.spotify.com/api/token"
SPOTIFY_API_URL = "https://api.spotify.com/v1"

_token = None
_token_expiry = 0


def extract_spotify_id(value):
    patterns = [
        r"open\.spotify\.com/track/([a-zA-Z0-9]+)",
        r"spotify:track:([a-zA-Z0-9]+)",
        r"^([a-zA-Z0-9]{22})$",
    ]

    for pattern in patterns:
        match = re.search(pattern, value.strip())
        if match:
            return match.group(1)

    raise ValueError("Invalid Spotify track URL, URI, or ID")


def get_spotify_token():
    global _token, _token_expiry

    if _token and time.time() < _token_expiry:
        return _token

    client_id = os.getenv("SPOTIFY_CLIENT_ID")
    client_secret = os.getenv("SPOTIFY_CLIENT_SECRET")

    if not client_id or not client_secret:
        raise RuntimeError("Spotify credentials are missing")

    response = requests.post(
        SPOTIFY_TOKEN_URL,
        auth=(client_id, client_secret),
        data={"grant_type": "client_credentials"},
        timeout=15,
    )
    response.raise_for_status()

    data = response.json()
    _token = data["access_token"]
    _token_expiry = time.time() + data.get("expires_in", 3600) - 60

    return _token


def get_spotify_track(track_id, token, market="IN"):
    response = requests.get(
        f"{SPOTIFY_API_URL}/tracks/{track_id}",
        headers={"Authorization": f"Bearer {token}"},
        params={"market": market},
        timeout=15,
    )
    response.raise_for_status()

    data = response.json()

    return {
        "spotify_id": data["id"],
        "name": data["name"],
        "artists": [a["name"] for a in data["artists"]],
        "album": data["album"]["name"],
        "duration_ms": data["duration_ms"],
        "isrc": data.get("external_ids", {}).get("isrc"),
        "spotify_url": data["external_urls"]["spotify"],
    }


def normalize(value):
    value = unicodedata.normalize("NFKD", value)
    value = value.encode("ascii", "ignore").decode("ascii")
    value = value.lower()
    value = re.sub(r"[^a-z0-9 ]", " ", value)
    return " ".join(value.split())


def similarity(a, b):
    return SequenceMatcher(
        None, normalize(a), normalize(b)
    ).ratio()


def score_candidate(track, candidate):
    title = candidate.get("title") or ""
    channel = candidate.get("channel") or ""
    uploader = candidate.get("uploader") or ""
    duration = candidate.get("duration")

    target_duration = track["duration_ms"] / 1000

    title_score = similarity(track["name"], title)

    artist_score = max(
        (
            similarity(artist, title + " " + channel + " " + uploader)
            for artist in track["artists"]
        ),
        default=0,
    )

    duration_score = 0

    if duration:
        difference = abs(target_duration - duration)
        duration_score = max(
            0, 1 - difference / max(15, target_duration * 0.12)
        )

    score = (
        0.48 * title_score
        + 0.32 * artist_score
        + 0.20 * duration_score
    )

    text = normalize(title)

    for term in [
        "cover", "karaoke", "nightcore", "slowed",
        "reverb", "instrumental", "8d audio",
        "acoustic", "remix"
    ]:
        if term in text:
            score -= 0.15

    if "live" in text and "live" not in normalize(track["name"]):
        score -= 0.10

    if any(normalize(a) in normalize(channel) for a in track["artists"]):
        score += 0.05

    return max(0, min(1, score))


def search_youtube(track, limit=8):
    query = (
        f'{track["name"]} {" ".join(track["artists"])}'
    )

    options = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": True,
        "skip_download": True,
        "ignoreerrors": True,
        "socket_timeout": 10,
        "retries": 1,
    }

    with yt_dlp.YoutubeDL(options) as ydl:
        result = ydl.extract_info(
            f"ytsearch{limit}:{query}",
            download=False,
        )

    candidates = []

    for item in (result or {}).get("entries", []):
        if not item or not item.get("id"):
            continue

        candidate = {
            "video_id": item["id"],
            "url": f"https://www.youtube.com/watch?v={item['id']}",
            "title": item.get("title") or "",
            "channel": item.get("channel"),
            "uploader": item.get("uploader"),
            "duration": item.get("duration"),
        }

        candidate["score"] = score_candidate(track, candidate)
        candidates.append(candidate)

    return sorted(
        candidates,
        key=lambda x: x["score"],
        reverse=True,
    )


def resolve_track(value, market="IN", limit=8):
    track_id = extract_spotify_id(value)
    token = get_spotify_token()

    track = get_spotify_track(track_id, token, market)
    candidates = search_youtube(track, limit)

    return {
        "track": track,
        "best_match": candidates[0] if candidates else None,
        "alternatives": candidates[1:],
    }
