
import os
import subprocess
from pathlib import Path


QUALITY_FORMATS = {
    "low": "worstaudio/bestaudio",
    "medium": "bestaudio[abr<=96]/bestaudio[abr<=128]/bestaudio",
    "high": "bestaudio/best",
}


def play(url, quality="high"):
    if quality == "lossless":
        play_enhanced(url)
    elif quality in QUALITY_FORMATS:
        play_direct(url, QUALITY_FORMATS[quality])
    else:
        raise ValueError(f"Unknown quality preset: {quality}")


def play_direct(url, format_selector):
    """Play directly through MPV without Apollo."""

    subprocess.run(
        [
            "mpv",
            "--no-video",
            f"--ytdl-format={format_selector}",
            url,
        ],
        check=True,
    )


def play_enhanced(url):
    """Play through the Apollo restoration pipeline."""

    script = os.getenv("APOLLO_STREAM")

    if not script:
        raise RuntimeError("APOLLO_STREAM is not configured")

    script = Path(script).expanduser()

    if not script.is_file():
        raise FileNotFoundError(
            f"Apollo script not found: {script}"
        )

    subprocess.run(
        ["bash", str(script), url],
        check=True,
    )
