"""Reusable leak check: scan a tree for personal identifiers and secrets.

Standard library only, no project import: the file can be copied as is into another
project. Two families of patterns are applied:

* generic ones, built in (32-character hex key, e-mail address, home-folder path,
  Telegram bot token, private key block, signed token, IBAN with valid check digits);
* personal ones, read from a local file that git ignores (``config/fuite.toml``, modelled
  on the tracked ``config/fuite.example.toml``).

File names are searched like contents. Matches are reported by file and label, never by value
(a file whose name matches is not named). Without the personal patterns
file the check stops (exit code 2) unless ``--generiques-seulement`` is given.

Usage (from the repository root):
    python scripts/controle_fuite.py DOSSIER [--motifs FICHIER] [--allow VALEUR]...
    python scripts/controle_fuite.py --suivis            # files listed by git ls-files
    python scripts/controle_fuite.py DOSSIER --generiques-seulement

Exit codes: 0 clean, 1 leak found, 2 configuration or usage error.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tomllib
from collections.abc import Collection, Iterable, Sequence
from pathlib import Path

Pattern = tuple[str, re.Pattern[str]]

DEFAULT_PATTERNS_FILE = Path("config/fuite.toml")

HEX_LABEL = "chaîne hexadécimale de 32 caractères (clé API ?)"
EMAIL_LABEL = "adresse e-mail"
HOME_LABEL = "chemin de dossier personnel"
TELEGRAM_LABEL = "jeton de bot Telegram"
KEY_LABEL = "bloc de clé privée"
TOKEN_LABEL = "jeton signé (JWT)"
IBAN_LABEL = "IBAN valide"
NAME_HIDDEN = "(fichier au nom masqué)"

_HEX32 = re.compile(r"(?<![0-9A-Fa-f])[0-9a-f]{32}(?![0-9A-Fa-f])")

# The one place where the holder's name is meant to be public: that line of that file, no other.
_COPYRIGHT_LINE = re.compile(r"(?m)^Copyright \(c\) [0-9]{4} [^@\n]*$")

# In a lookahead, so that candidates may overlap: a word such as "n12" before it hides nothing.
_IBAN = re.compile(
    r"(?:(?<![A-Za-z0-9])|(?<=IBAN)|(?<=iban))"
    r"(?=([A-Za-z]{2}[0-9]{2}(?:[\s\u00a0\u202f._-]{0,2}[A-Za-z0-9]){11,30}))"
)
_SEPARATORS = re.compile(r"[\s\u00a0\u202f._-]+")
_IMAGE_SCALE = re.compile(r"@[1-9]x(?=\.[A-Za-z]+$)")

# Length of an IBAN by country (SEPA area and neighbours).
_IBAN_LENGTHS = {
    "AD": 24, "AT": 20, "BE": 16, "BG": 22, "CH": 21, "CY": 28, "CZ": 24, "DE": 22, "DK": 18,
    "EE": 20, "ES": 24, "FI": 18, "FO": 18, "FR": 27, "GB": 22, "GI": 23, "GL": 18, "GR": 27,
    "HR": 21, "HU": 28, "IE": 22, "IS": 26, "IT": 27, "LI": 21, "LT": 20, "LU": 20, "LV": 21,
    "MC": 27, "MT": 31, "NL": 18, "NO": 15, "PL": 28, "PT": 25, "RO": 24, "SE": 24, "SI": 19,
    "SK": 24, "SM": 27, "VA": 22,
}  # fmt: skip

# (label, pattern). Labels are printed; values never are.
GENERIC: tuple[Pattern, ...] = (
    # The lookbehind makes a match start at the beginning of a run of address characters:
    # without it, a long unbroken token (minified or base64 line) costs quadratic time.
    (
        EMAIL_LABEL,
        re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}"),
    ),
    (
        HOME_LABEL,
        re.compile(r"(?i:[A-Z]:[\\/]+Users[\\/]+)[\w.-]+|/(?:home|Users)/[\w.-]+"),
    ),
    # A header alone is not a leak (tests quote it): the encoded body must follow.
    (
        KEY_LABEL,
        re.compile(
            r"-----BEGIN (?:[A-Z]+ )*PRIVATE KEY(?: BLOCK)?-----"
            r"(?:\\[nr]|[\s#>*]|[A-Za-z][A-Za-z-]{0,19}: (?:(?!\\[nr])[^\n]){0,80}(?:\\[nr]|\n))*"
            r"[A-Za-z0-9+/=]{40}"
        ),
    ),
    (
        TOKEN_LABEL,
        re.compile(r"(?<![A-Za-z0-9])eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{16,}"),
    ),
    (TELEGRAM_LABEL, re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}(?![A-Za-z0-9_-])")),
)


class ConfigError(Exception):
    """The personal patterns file is missing, unreadable or invalid."""


def load_patterns(path: Path) -> tuple[Pattern, ...]:
    """Read the personal patterns; error messages name the file and label, never the regex."""
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        raise ConfigError(f"fichier de motifs absent : {path}") from None
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        raise ConfigError(f"fichier de motifs illisible : {path}") from None
    entries = data.get("pattern")
    if not isinstance(entries, list) or not entries:
        raise ConfigError(f"aucun motif dans {path}")
    patterns: list[Pattern] = []
    for number, entry in enumerate(entries, start=1):
        label = entry.get("label") if isinstance(entry, dict) else None
        if not isinstance(label, str) or not label.strip():
            raise ConfigError(f"motif n° {number} sans libellé dans {path}")
        regex = entry.get("regex")
        if not isinstance(regex, str) or not regex:
            raise ConfigError(f"motif « {label} » sans expression dans {path}")
        flags = re.IGNORECASE if entry.get("ignore_case", False) else 0
        try:
            patterns.append((label, re.compile(regex, flags)))
        except re.error:
            raise ConfigError(f"expression invalide pour le motif « {label} » dans {path}") from None
    return tuple(patterns)


def _matches(pattern: re.Pattern[str], text: str, allowed: Collection[str]) -> bool:
    return any(match.group(0) not in allowed for match in pattern.finditer(text))


def _hex_leaks(text: str, allowed: Collection[str]) -> bool:
    for match in _HEX32.finditer(text):
        value = match.group(0)
        if value in allowed:
            continue
        # Public identifiers of a recorded feed fixture ("id" / "event_id" JSON fields).
        if re.search(r'"(?:event_)?id"\s*:\s*"' + value + '"', text):
            continue
        return True
    return False


def _iban_leaks(text: str, allowed: Collection[str]) -> bool:
    """Only valid check digits count: a fictitious number (country XX, digits 00) is no leak."""
    for match in _IBAN.finditer(text):
        # Words may follow the number: only the length of its country is read.
        compact = _SEPARATORS.sub("", match.group(1)).upper()
        length = _IBAN_LENGTHS.get(compact[:2])
        if length is None or len(compact) < length:
            continue
        value = compact[:length]
        digits = "".join(str(int(c, 36)) for c in value[4:] + value[:4])
        if int(digits) % 97 == 1 and value not in allowed:
            return True
    return False


def _decodings(raw: bytes) -> list[str]:
    """Every plausible reading of a file: a leak in any of them counts.

    UTF-8 first; a file that is not valid UTF-8 is also read as single-byte text
    (cp1252-like), and one with a byte-order mark or NUL bytes as UTF-16 (PowerShell 5.1
    redirects write UTF-16). Without this, such files would pass unread.
    """
    texts = [raw.decode("utf-8", errors="ignore")]
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        texts.append(raw.decode("latin-1"))
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        texts.append(raw.decode("utf-16", errors="ignore"))
    elif b"\x00" in raw:
        texts.append(raw.decode("utf-16-le", errors="ignore"))
        texts.append(raw.decode("utf-16-be", errors="ignore"))
    return texts


def list_files(root: Path) -> list[Path]:
    """Every file under ``root``, sorted, the top-level ``.git`` folder excepted."""
    files = sorted(p for p in root.rglob("*") if p.is_file())
    return [p for p in files if p.relative_to(root).parts[0] != ".git"]


def find_leaks(
    root: Path,
    patterns: Sequence[Pattern] = (),
    *,
    allowed: Collection[str] = frozenset(),
    files: Iterable[Path] | None = None,
) -> list[tuple[str, str]]:
    """Return (relative path, label) for every match, sorted by path; never the value.

    ``patterns`` are applied on top of the generic ones. A match whose exact text is in
    ``allowed`` is ignored. ``files`` restricts the scan (paths under ``root``); by default
    every file under ``root`` is read, ``.git`` excepted.
    """
    candidates = sorted(files) if files is not None else list_files(root)
    leaks: list[tuple[str, str]] = []
    for path in candidates:
        rel = path.relative_to(root).as_posix()
        if rel.split("/", 1)[0] == ".git":
            continue
        shown = rel
        # A relative path is no home folder, and an image named for its scale ("@2x") is no address.
        name = _IMAGE_SCALE.sub("", rel)
        generic = [(label, pattern) for label, pattern in GENERIC if label != HOME_LABEL]
        in_name = [label for label, pattern in (*patterns, *generic) if _matches(pattern, name, allowed)]
        in_name += [HEX_LABEL] if _hex_leaks(name, allowed) else []
        in_name += [IBAN_LABEL] if _iban_leaks(name.replace("/", " ; "), allowed) else []
        if in_name:
            shown = NAME_HIDDEN
            leaks += [(shown, label) for label in in_name]
        texts = _decodings(path.read_bytes())
        if rel == "LICENSE":
            texts = [_COPYRIGHT_LINE.sub("", text, count=1) for text in texts]
        for label, pattern in (*patterns, *GENERIC):
            if any(_matches(pattern, text, allowed) for text in texts):
                leaks.append((shown, label))
        if any(_hex_leaks(text, allowed) for text in texts):
            leaks.append((shown, HEX_LABEL))
        if any(_iban_leaks(text, allowed) for text in texts):
            leaks.append((shown, IBAN_LABEL))
    return leaks


def tracked_files(root: Path) -> list[Path]:
    """Files listed by ``git ls-files`` in ``root`` that exist on disk."""
    out = subprocess.run(["git", "ls-files", "-z"], cwd=root, check=True, capture_output=True).stdout
    names = [name for name in out.decode("utf-8").split("\0") if name]
    return [root / name for name in names if (root / name).is_file()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Contrôle de fuite : identifiants personnels et secrets.")
    parser.add_argument("dossier", type=Path, nargs="?", help="dossier à contrôler")
    parser.add_argument("--suivis", action="store_true", help="contrôler les fichiers suivis par git, ici")
    parser.add_argument("--motifs", type=Path, default=DEFAULT_PATTERNS_FILE, help="motifs personnels (TOML)")
    parser.add_argument(
        "--generiques-seulement", action="store_true", help="ne pas exiger les motifs personnels"
    )
    parser.add_argument("--allow", action="append", default=[], metavar="VALEUR", help="valeur admise")
    args = parser.parse_args(argv)
    if (args.dossier is None) == (not args.suivis):
        parser.error("donner un dossier ou --suivis (l'un ou l'autre)")

    patterns: tuple[Pattern, ...] = ()
    if not args.generiques_seulement:
        try:
            patterns = load_patterns(args.motifs)
        except ConfigError as err:
            print(f"Contrôle de fuite impossible : {err}", file=sys.stderr)
            return 2

    root = Path.cwd() if args.suivis else args.dossier
    if not root.is_dir():
        print(f"Contrôle de fuite impossible : {root} n'est pas un dossier.", file=sys.stderr)
        return 2
    try:
        files = tracked_files(root) if args.suivis else list_files(root)
    except (OSError, subprocess.CalledProcessError):
        print("Contrôle de fuite impossible : `git ls-files` a échoué ici (dépôt git ?).", file=sys.stderr)
        return 2
    if not files:
        # A clean verdict on zero file would be a false assurance (typo in the folder name...).
        print(f"Contrôle de fuite impossible : aucun fichier à lire dans {root}.", file=sys.stderr)
        return 2
    leaks = find_leaks(root, patterns, allowed=frozenset(args.allow), files=files)
    if leaks:
        print(f"Contrôle de fuite : {len(leaks)} problème(s).", file=sys.stderr)
        for rel, label in leaks:
            print(f"  {rel} : {label}", file=sys.stderr)
        return 1
    print(f"Contrôle de fuite : aucun motif trouvé ({len(files)} fichier(s) lus).")
    if args.generiques_seulement:
        print("Motifs génériques seulement : les motifs personnels n'ont PAS été contrôlés.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
