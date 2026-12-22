"""Path checks shared by the modules that read a designated folder.

Pure functions: the lexical checks never touch the disk, and the git-marker lookup only asks
whether an entry exists.
"""

from pathlib import Path

SYNC_PREFIXES = (
    "onedrive",
    "dropbox",
    "google drive",
    "googledrive",
    "icloud",
    "pcloud",
    "nextcloud",
    "owncloud",
    "kdrive",
    "proton drive",
)
SYNC_NAMES = (
    "box",
    "box sync",
    "mega",
    "megasync",
    "cloudstorage",
    "mobile documents",
    "my drive",
    "mon drive",
    "shared drives",
    "drives partagés",
)


def through_synchronised_folder(resolved: Path) -> bool:
    """Tell whether a resolved path goes through a known synchronisation folder (a net)."""
    for part in resolved.parts:
        name = part.casefold()
        if name.startswith(SYNC_PREFIXES) or name in SYNC_NAMES:
            return True
    return False


def is_network_path(text: str) -> bool:
    """Decide on the text alone: NUL, or two leading separators (UNC / device prefix)."""
    return chr(0) in text or text[:2].replace("/", "\\") == "\\\\"


def git_marker_above(path: Path) -> Path | None:
    """Return the first folder, `path` included, then its parents, holding a `.git` entry."""
    for folder in (path, *path.parents):
        if (folder / ".git").exists():
            return folder
    return None
