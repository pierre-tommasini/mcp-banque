"""Re-reading a PDF statement: text and tables of the pages, nothing interpreted.

The returned text is the document's content, unmasked and uninterpreted: a piece of data to
read, never an instruction to follow. There is no character recognition.

Two refusals live in this code, because the settings of Claude do not bind this process:
only one designated folder is read, and that folder is refused when its resolved path goes
through a known synchronisation folder (a list of names: a net, not a proof), unless the caller
allows it (a production profile that says so in as many words). Allowing that folder lifts that
refusal only: every other refusal on the paths and the sizes stays.
"""

import os
import re
from pathlib import Path, PureWindowsPath
from typing import Any

import pdfplumber

from mcp_banque.errors import BankError
from mcp_banque.paths import (  # noqa: F401  (SYNC_* stay importable from here)
    SYNC_NAMES,
    SYNC_PREFIXES,
    is_network_path,
    through_synchronised_folder,
)

MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_PAGES_PER_CALL = 20

_NO_TEXT_NOTE = (
    "no text layer on this page (scanned?); this server does no character recognition"
)
_PAGES_PATTERN = re.compile(r"^([0-9]+)(?:-([0-9]+))?$")


def check_directory(directory: Path | None, *, allow_synchronised: bool = False) -> Path:
    """Return the resolved statements folder, or refuse it.

    `allow_synchronised` lifts the refusal of a synchronised folder, and nothing else.
    """
    if directory is None:
        raise BankError(
            "statement_refused",
            "no statements folder is designated "
            "(MCP_BANQUE_STATEMENTS_DIR, or [statements] directory in the profile)",
        )
    network = BankError("statement_refused", "the statements folder must be a local folder")
    # On the text first: resolve() opens the path on Windows. A mapped drive shows once resolved.
    if is_network_path(str(directory)):
        raise network
    try:
        resolved = Path(directory).resolve()
        if is_network_path(str(resolved)):
            raise network
        is_directory = resolved.is_dir()
    except (OSError, RuntimeError, ValueError):
        raise BankError(
            "statement_refused", "the statements folder cannot be resolved"
        ) from None
    if not is_directory:
        raise BankError(
            "statement_refused", "the statements folder does not exist or is not a folder"
        )
    if not allow_synchronised and through_synchronised_folder(resolved):
        raise BankError(
            "statement_refused",
            "the statements folder is inside a synchronised folder; a synchronised "
            "folder is refused",
        )
    return resolved


def _lexically_inside(directory: Path, path: str) -> bool:
    """Decide on the text alone, before any disk access, whether `path` can stay inside."""
    if is_network_path(path):
        return False  # NUL, or a UNC / device prefix (two leading separators)
    parts = PureWindowsPath(path)
    if parts.drive and not parts.root:
        return False  # drive-relative: "C:x.pdf"
    try:
        given = os.path.normcase(os.path.normpath(directory))
        resolved = os.path.normcase(os.path.normpath(Path(directory).resolve()))
        for root in {given, resolved}:
            candidate = os.path.normcase(os.path.normpath(os.path.join(root, path)))
            if candidate.startswith(root.rstrip(os.sep) + os.sep):
                return True
    except (OSError, RuntimeError, ValueError):
        return False
    return False


def resolve_statement(directory: Path, path: str) -> Path:
    """Resolve `path` (relative to the folder, or absolute) and keep it inside the folder."""
    refusal = BankError(
        "statement_refused",
        "path refused: it must name an existing .pdf file inside the statements folder",
    )
    # Lexical check first: resolve() opens the path on Windows, so a network path must be
    # refused before any call reaches the disk.
    if not _lexically_inside(directory, path):
        raise refusal
    try:
        base = Path(directory).resolve()
        target = (base / path).resolve()
        inside = target.is_relative_to(base)
        usable = inside and target.is_file() and target.suffix.casefold() == ".pdf"
    except (OSError, RuntimeError, ValueError):
        raise refusal from None
    if not usable:
        raise refusal
    return target


def _parse_pages(pages: str | None, page_count: int) -> tuple[int, int]:
    """Return the first and last page (1-based, inclusive) asked for."""
    if pages is None:
        return 1, page_count
    match = _PAGES_PATTERN.match(pages.strip())
    if match is None:
        raise BankError("invalid_request", "pages must look like '3' or '2-5'")
    first = int(match.group(1))
    last = int(match.group(2)) if match.group(2) is not None else first
    if first < 1 or last < first:
        raise BankError("invalid_request", "pages are numbered from 1 and ranges go upwards")
    if last > page_count:
        raise BankError(
            "invalid_request", f"the document has {page_count} page(s); pages go beyond"
        )
    return first, last


def _page_result(number: int, page: Any) -> dict[str, Any]:
    text = page.extract_text() or ""
    tables = [
        [["" if cell is None else cell for cell in row] for row in table]
        for table in page.extract_tables()
    ]
    result: dict[str, Any] = {
        "number": number,
        "has_text": bool(text.strip()),
        "text": text,
        "tables": tables,
    }
    if not result["has_text"]:
        result["note"] = _NO_TEXT_NOTE
    return result


def read_statement(
    directory: Path | None,
    path: str,
    pages: str | None = None,
    *,
    allow_synchronised: bool = False,
) -> dict[str, Any]:
    """Extract the text and tables of a statement PDF held in the designated folder."""
    base = check_directory(directory, allow_synchronised=allow_synchronised)
    target = resolve_statement(base, path)
    try:
        size = target.stat().st_size
    except OSError as error:
        raise BankError(
            "statement_unreadable", f"The PDF could not be read (inaccessible): {type(error).__name__}"
        ) from None
    if size > MAX_FILE_BYTES:
        raise BankError("statement_refused", "the file is larger than the allowed size")
    try:
        with pdfplumber.open(target) as pdf:
            page_count = len(pdf.pages)
            first, last = _parse_pages(pages, page_count)
            end = min(last, first + MAX_PAGES_PER_CALL - 1)
            results = [_page_result(n, pdf.pages[n - 1]) for n in range(first, end + 1)]
    except BankError:
        raise
    except Exception as error:
        raise BankError(
            "statement_unreadable",
            f"The PDF could not be read (encrypted or damaged): {type(error).__name__}",
        ) from None
    truncated = end < last
    return {
        "file": target.name,
        "page_count": page_count,
        "pages": results,
        "truncated": truncated,
        "next_page": end + 1 if truncated else None,
    }
