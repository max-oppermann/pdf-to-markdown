"""Copy the images that a file of Anki cards uses into Anki's media folder.

The text file that Anki imports only names its images, as in <img src="name.png">. The
files themselves have to be in the folder collection.media of the Anki profile.
"""

from __future__ import annotations

import argparse
import filecmp
import re
import shutil
import sys
from pathlib import Path

IMAGE = re.compile(r"""<img\b[^>]*?\bsrc\s*=\s*["']?([^"'>]+)""", re.IGNORECASE)
ANKI_FOLDERS = (
    "Library/Application Support/Anki2",  # macOS
    ".local/share/Anki2",  # Linux
    ".var/app/net.ankiweb.Anki/data/Anki2",  # Linux, Flatpak
)


class CardImagesError(Exception):
    """An expected failure that should be shown without a traceback."""


def find_media_folder() -> Path:
    found = [
        media
        for folder in ANKI_FOLDERS
        for media in sorted((Path.home() / folder).glob("*/collection.media"))
    ]
    if not found:
        raise CardImagesError(
            "Found no Anki profile. Name its collection.media folder with --media."
        )
    if len(found) > 1:
        names = "\n".join(f"  {media}" for media in found)
        raise CardImagesError(
            f"There are several Anki profiles. Choose one with --media:\n{names}"
        )
    return found[0]


def copy_images(cards: list[Path], media: Path, overwrite: bool) -> str:
    """Copy all images or none. Returns a summary."""
    copies: dict[str, Path] = {}
    present: set[str] = set()
    missing: set[str] = set()
    changed: set[str] = set()
    for file in cards:
        images = {path.name: path for path in file.parent.rglob("*") if path.is_file()}
        for name in IMAGE.findall(file.read_text(encoding="utf-8")):
            target = media / name
            if name not in images:
                (present if target.is_file() else missing).add(name)
            elif not target.exists():
                copies[name] = images[name]
            elif filecmp.cmp(images[name], target, shallow=False):
                present.add(name)
            else:
                changed.add(name)
                copies[name] = images[name]

    if missing:
        raise CardImagesError(
            "Copied nothing, because these images are neither next to the cards nor in "
            "Anki:\n" + "\n".join(f"  {name}" for name in sorted(missing))
        )
    if changed and not overwrite:
        raise CardImagesError(
            "Copied nothing, because Anki already has different images with these names. "
            "Use --overwrite to replace them:\n"
            + "\n".join(f"  {name}" for name in sorted(changed))
        )
    for name, source in copies.items():
        shutil.copyfile(source, media / name)
    if not copies and not present:
        return "The cards use no images."
    return f"Images copied: {len(copies)}, already there: {len(present)}\n{media}"


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Copy the images that Anki cards use into Anki's media folder. They are "
            "looked for in the folder of the card file and the folders inside it."
        )
    )
    parser.add_argument(
        "cards", type=Path, nargs="+", help="The text file with the cards for Anki."
    )
    parser.add_argument(
        "--media",
        type=Path,
        help="Anki's collection.media folder. Found automatically by default.",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Replace images in Anki that have the same name but look different.",
    )
    args = parser.parse_args()
    try:
        for file in args.cards:
            if not file.is_file():
                raise CardImagesError(f"No such file: {file}")
        media = args.media.expanduser() if args.media else find_media_folder()
        if not media.is_dir():
            raise CardImagesError(f"No such folder: {media}")
        print(copy_images(args.cards, media, args.overwrite))
    except CardImagesError as error:
        print(f"Error: {error}", file=sys.stderr)
        raise SystemExit(1) from error


if __name__ == "__main__":
    main()
