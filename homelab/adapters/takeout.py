"""Google Takeout archives on disk, for photos_import_takeout's plan: what an
import would read, from each zip's own directory. Nothing is extracted or
written.

`scan(folder)` lists the folder's `takeout-*.zip` files (name and size: the
plan binds them, so a changed archive changes the plan), what they hold once
extracted, how many photos and videos and albums, and any entry that would land
outside the work folder (an absolute path or `..`), which the plan refuses.
"""

from __future__ import annotations

import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

PATTERN = "takeout-*.zip"
PHOTOS = ("Takeout", "Google Photos")
MEDIA = {
    ".jpg",
    ".jpeg",
    ".png",
    ".heic",
    ".webp",
    ".tiff",
    ".bmp",
    ".mp4",
    ".mov",
    ".avi",
    ".mkv",
    ".m4v",
    ".3gp",
    ".webm",
}


@dataclass
class Scan:
    zips: list[list] = field(default_factory=list)  # [name, size], by name
    compressed: int = 0  # bytes, the zips themselves
    uncompressed: int = 0  # bytes, once extracted
    media: int = 0  # photos and videos under Takeout/Google Photos
    albums: int = 0  # folders under it (Google's own, like "Photos from 2024", too)
    unreadable: list[str] = field(default_factory=list)
    unsafe: list[str] = field(default_factory=list)  # "zip: entry"


def safe_member(name: str) -> bool:
    """Whether a zip entry stays inside the folder it's extracted into."""
    if not name or name.startswith(("/", "\\")) or "\\" in name:
        return False
    parts = PurePosixPath(name).parts
    return bool(parts) and ".." not in parts and ":" not in parts[0]


def scan(folder: Path) -> Scan:
    out = Scan()
    albums: set[str] = set()
    for path in sorted(folder.glob(PATTERN)):
        if not path.is_file():
            continue
        size = path.stat().st_size
        out.zips.append([path.name, size])
        out.compressed += size
        try:
            with zipfile.ZipFile(path) as z:
                for info in z.infolist():
                    if not safe_member(info.filename):
                        out.unsafe.append(f"{path.name}: {info.filename[:120]}")
                        continue
                    out.uncompressed += info.file_size
                    parts = PurePosixPath(info.filename).parts
                    if info.is_dir() or parts[:2] != PHOTOS or len(parts) < 4:
                        continue
                    albums.add(parts[2])
                    if PurePosixPath(parts[-1]).suffix.lower() in MEDIA:
                        out.media += 1
        except (OSError, zipfile.BadZipFile) as err:
            out.unreadable.append(f"{path.name}: {err}"[:200])
    out.albums = len(albums)
    return out
