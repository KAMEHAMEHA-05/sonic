
import argparse

from dotenv import load_dotenv

from resolver import resolve_track
from player import play


def main():
    load_dotenv()

    parser = argparse.ArgumentParser(
        description="Sonic - music player"
    )

    parser.add_argument(
        "spotify",
        help="Spotify track URL, URI, or ID",
    )

    parser.add_argument(
        "--no-play",
        action="store_true",
        help="Resolve the track without starting playback",
    )

    args = parser.parse_args()

    result = resolve_track(args.spotify)

    track = result["track"]
    best = result["best_match"]

    print("\nSONIC")
    print("-" * 40)
    print(f"Track:   {track['name']}")
    print(f"Artist:  {', '.join(track['artists'])}")
    print(f"Album:   {track['album']}")

    if not best:
        print("\nNo YouTube matches found.")
        return

    print("\nYOUTUBE MATCH")
    print("-" * 40)
    print(f"Title:   {best['title']}")
    print(f"Channel: {best['channel'] or best['uploader']}")
    print(f"Score:   {best['score']:.3f}")
    print(f"URL:     {best['url']}")

    if best["score"] < 0.65:
        print("\nWarning: Low-confidence match. Verify before playing.")

    if args.no_play:
        return

    play(best["url"])


if __name__ == "__main__":
    main()
