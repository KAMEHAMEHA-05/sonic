
import os
import sys
import subprocess
import threading

from pathlib import Path
from contextlib import nullcontext
from typing import Literal

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse, FileResponse

from resolver import resolve_track
from spotify_integration import router as spotify_router

from queue_integration import (
    router as queue_router,
    start_queue_worker,
    stop_queue_worker,
)


load_dotenv()

app = FastAPI(title="Sonic API", version="0.1.0")
app.include_router(spotify_router)
app.include_router(queue_router)

BASE_DIR = Path(__file__).resolve().parent
WEB_DIR = BASE_DIR / "web"

APOLLO_DIR = Path(
    os.getenv(
        "APOLLO_DIR",
        BASE_DIR.parent / "Apollo"
    )
).expanduser()

APOLLO_PYTHON = APOLLO_DIR / ".venv" / "bin" / "python"
APOLLO_SCRIPT = APOLLO_DIR / "stream_apollo.py"

# The GTX 1650 has limited VRAM.
# Only allow one Apollo inference stream at a time.
APOLLO_LOCK = threading.Lock()


QUALITY = {
    "low": "worstaudio[acodec=opus]",
    "medium": (
        "bestaudio[acodec=opus][abr<=96]"
        "/worstaudio[acodec=opus]"
    ),
    "high": "bestaudio[acodec=opus]",
}


def youtube_command(url, format_selector):
    return [
        sys.executable,
        "-m",
        "yt_dlp",
        "--no-playlist",
        "--no-progress",
        "--quiet",
        "--no-warnings",
        "-f",
        format_selector,
        "-o",
        "-",
        url,
    ]


def ffmpeg_opus_command(bitrate):
    return [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        "pipe:0",
        "-vn",
        "-c:a",
        "libopus",
        "-b:a",
        bitrate,
        "-vbr",
        "on",
        "-f",
        "ogg",
        "pipe:1",
    ]


def ffmpeg_decode_command():
    return [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        "pipe:0",
        "-vn",
        "-ar",
        "44100",
        "-ac",
        "2",
        "-f",
        "f32le",
        "-acodec",
        "pcm_f32le",
        "pipe:1",
    ]


def ffmpeg_flac_command():
    return [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "f32le",
        "-ar",
        "44100",
        "-ac",
        "2",
        "-i",
        "pipe:0",
        "-c:a",
        "flac",
        "-compression_level",
        "5",
        "-f",
        "flac",
        "pipe:1",
    ]


def run_pipeline(commands):
    """
    Connect subprocesses using OS pipes and yield
    the final process's stdout in chunks.
    
    Each entry: (command, working_directory)
    """

    processes = []
    previous_pipe = None

    try:
        for command, cwd in commands:
            process = subprocess.Popen(
                command,
                stdin=previous_pipe,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                cwd=cwd,
                bufsize=0,
            )

            if previous_pipe is not None:
                previous_pipe.close()

            previous_pipe = process.stdout
            processes.append(process)

        output = processes[-1].stdout

        while True:
            chunk = output.read(64 * 1024)

            if not chunk:
                break

            yield chunk

        for process in processes:
            code = process.wait()

            if code != 0:
                raise RuntimeError(
                    f"Audio pipeline process exited with code {code}"
                )

    finally:
        for process in processes:
            if process.stdout:
                process.stdout.close()

        for process in processes:
            if process.poll() is None:
                process.terminate()

        for process in processes:
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def stream_audio(youtube_url, quality):

    # Apollo restoration path
    if quality == "lossless":

        if not APOLLO_PYTHON.is_file():
            raise RuntimeError("Apollo Python environment not found")

        if not APOLLO_SCRIPT.is_file():
            raise RuntimeError("Apollo streaming script not found")

        commands = [
            (youtube_command(youtube_url, "bestaudio/best"), None),
            (ffmpeg_decode_command(), None),
            (
                [str(APOLLO_PYTHON), str(APOLLO_SCRIPT)],
                str(APOLLO_DIR),
            ),
            (ffmpeg_flac_command(), None),
        ]

        with APOLLO_LOCK:
            yield from run_pipeline(commands)

        return

    # Direct original YouTube audio
    if quality not in QUALITY:
        raise ValueError(f"Unsupported quality: {quality}")

    commands = [
        (
            youtube_command(
                youtube_url,
                QUALITY[quality]
            ),
            None,
        )
    ]

    yield from run_pipeline(commands)

@app.on_event("startup")
async def start_sonic_queue_worker():
    start_queue_worker(app)


@app.on_event("shutdown")
async def stop_sonic_queue_worker():
    await stop_queue_worker(app)
    

@app.get("/")
def index():
    return FileResponse(WEB_DIR / "index.html")


@app.get("/api/health")
def health():
    return {
        "status": "ok",
        "apollo_available": (
            APOLLO_PYTHON.is_file()
            and APOLLO_SCRIPT.is_file()
        ),
    }


@app.get("/api/stream")
def stream(
    spotify_url: str,
    quality: Literal["low", "medium", "high", "lossless"] = "high",
):
    try:
        result = resolve_track(spotify_url)

    except ValueError as exc:
        raise HTTPException(400, str(exc))

    except Exception as exc:
        raise HTTPException(502, f"Track resolution failed: {exc}")

    match = result["best_match"]

    if not match:
        raise HTTPException(404, "No YouTube match found")

    if match["score"] < 0.40:
        raise HTTPException(422, "YouTube match confidence too low")

    media_type = (
        "audio/flac"
        if quality == "lossless"
        else "audio/webm"
    )

    return StreamingResponse(
        stream_audio(match["url"], quality),
        media_type=media_type,
        headers={
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
            "X-Sonic-Match-Score": str(match["score"]),
        },
    )
