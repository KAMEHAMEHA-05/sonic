
import os
import subprocess
from pathlib import Path


def play(url):
    script = os.getenv("APOLLO_STREAM")

    if not script:
        raise RuntimeError("APOLLO_STREAM is not configured")

    script = Path(script).expanduser()

    if not script.is_file():
        raise FileNotFoundError(f"Apollo script not found: {script}")

    print(f"\nStarting playback: {url}\n")

    subprocess.run(
        ["bash", str(script), url],
        check=True,
    )
