"""Reading a profile folder: the application a program works on, when `--profile` names one.

With a profile, the folder alone is read: neither the .env nor any environment variable.
A refused profile never falls back on the .env. Every refusal names the check that failed
and, at most, the key in cause: never a value read from the file, nor a path (save the folder
holding the `.git` that refuses a production profile: a place on the local disk).

The only road to the production environment is the value below, read from a profile.toml.
"""

import re
import tomllib
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any, NoReturn

from mcp_banque.config import Config, load_config
from mcp_banque.errors import BankError
from mcp_banque.paths import git_marker_above, is_network_path, through_synchronised_folder

PROFILE_FILE = "profile.toml"
SESSION_FILE = "session.json"
PACKAGE_LOCATION = Path(__file__).resolve().parent

_SANDBOX = "sandbox"
_PRODUCTION = "production"
# The name the aggregator gives each environment in GET /application.
_API_NAME = {_SANDBOX: "SANDBOX", _PRODUCTION: "PRODUCTION"}

_ROOT_KEYS = frozenset({"environment", "application_id", "private_key", "redirect_url", "statements"})
_STATEMENTS_KEYS = frozenset({"directory", "synchronised"})
_NAMEABLE_KEY = re.compile(r"[a-z_.]{1,40}")


def is_production(config: Config) -> bool:
    return config.environment == _PRODUCTION


def check_application(environment: str, active: bool, *, expected: str, from_profile: bool) -> None:
    """The environment guard: the application must be exactly of the expected environment, and active.

    Without a profile only the sandbox passes, whatever `expected` says. With one, the
    application must be of the environment the profile declares. No message carries a value
    read from the API.
    """
    if not from_profile:
        if environment != _API_NAME[_SANDBOX]:
            raise BankError(
                "not_sandbox",
                "The aggregator application is not a sandbox application; "
                "without a profile this program works on the sandbox only.",
            )
    elif _API_NAME.get(expected) is None or environment != _API_NAME[expected]:
        raise BankError(
            "environment_mismatch",
            f"The profile declares {expected}, "
            f"but the aggregator application is not a {expected} application.",
        )
    if not active:
        raise BankError("application_inactive", "The aggregator application is not active.")


def resolve_config(
    profile: str | None,
    cwd: Path,
    environ: Mapping[str, str],
    *,
    code_location: Path = PACKAGE_LOCATION,
) -> Config:
    """Without a profile, the first mode (.env of `cwd`); with one, the profile alone."""
    if profile is None:
        return load_config(cwd, environ)
    return load_profile(profile, code_location=code_location)


def load_profile(directory: str, *, code_location: Path = PACKAGE_LOCATION) -> Config:
    """Read and check a profile folder; raise profile_refused on the first failing check.

    A production profile then meets the place checks: it may not live inside a git
    repository, and the code at `code_location` (the package; tests replace it, nothing else
    does) may not be a git working copy (production_refused_here).

    The server always starts: an OSError met while examining the folders (a permission
    refused, say) is a refusal too, raised outside the handler so that nothing of it is kept.
    """
    try:
        return _load_profile(directory, code_location)
    except OSError:
        pass
    return _refuse("the profile folder or the code location could not be examined")


def _load_profile(directory: str, code_location: Path) -> Config:
    folder = _checked_folder(directory)
    data = _read_profile(folder)
    _refuse_unknown_keys(data)

    environment = data.get("environment")
    if not isinstance(environment, str) or environment not in (_SANDBOX, _PRODUCTION):
        _refuse(f'{PROFILE_FILE}: environment must be "{_SANDBOX}" or "{_PRODUCTION}"')
    application_id = _application_id(data.get("application_id"))
    private_key = _private_key(folder, data.get("private_key"))
    redirect_url = data.get("redirect_url")
    if redirect_url is not None and not isinstance(redirect_url, str):
        _refuse(f"{PROFILE_FILE}: redirect_url must be a string")
    statements_dir, synchronised = _statements(data)
    if synchronised and environment != _PRODUCTION:
        _refuse(f"{PROFILE_FILE}: synchronised = true is accepted in a production profile only")
    if environment == _PRODUCTION:
        _check_place(folder, code_location)

    return Config(
        application_id=application_id,
        private_key_path=private_key,
        redirect_url=redirect_url,
        statements_dir=statements_dir,
        session_file=folder / SESSION_FILE,
        environment=environment,
        from_profile=True,
        statements_synchronised=synchronised,
    )


def _refuse(sentence: str) -> NoReturn:
    raise BankError("profile_refused", sentence)


def _check_place(folder: Path, code_location: Path) -> None:
    """Checks 13 and 14, for a production profile only. No bound on the walk up the parents."""
    repository = git_marker_above(folder)
    if repository is not None:
        _refuse(f"a production profile cannot live inside a git repository ({repository})")
    if git_marker_above(Path(code_location).resolve()) is not None:
        raise BankError(
            "production_refused_here",
            "this copy of the code is a git working copy; "
            "a production profile is served only by an exported, tagged copy",
        )


def _checked_folder(directory: object) -> Path:
    """Checks 1 to 3. The lexical one comes first: resolve() opens the path on Windows."""
    not_local = "the profile folder must be given as an absolute local path"
    if (
        not isinstance(directory, str)
        or not directory
        or is_network_path(directory)
        or not Path(directory).is_absolute()
    ):
        _refuse(not_local)
    try:
        folder: Path | None = Path(directory).resolve()
    except (OSError, RuntimeError, ValueError):
        folder = None
    # A mapped network drive resolves to a UNC path: refused before the folder is opened.
    if folder is not None and is_network_path(str(folder)):
        _refuse(not_local)
    try:
        is_folder = folder is not None and folder.is_dir()
    except (OSError, RuntimeError, ValueError):
        is_folder = False
    if folder is None or not is_folder:
        _refuse("the profile folder does not exist or is not a folder")
    if through_synchronised_folder(folder):
        _refuse("the profile folder is inside a synchronised folder")
    return folder


def _read_profile(folder: Path) -> dict[str, Any]:
    """Check 4. Strict UTF-8: a byte order mark is not TOML. No parser message is kept.

    tomllib recurses on nested values: a deep enough file raises RecursionError, refused alike.
    """
    try:
        return tomllib.loads((folder / PROFILE_FILE).read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, RecursionError):
        pass
    return _refuse(f"{PROFILE_FILE} is missing, unreadable or not valid TOML")


def _refuse_unknown_keys(data: dict[str, Any]) -> None:
    """Check 5: a typing error must not pass for a default value."""
    unknown = [key for key in data if key not in _ROOT_KEYS]
    statements = data.get("statements")
    if isinstance(statements, dict):
        unknown += [f"statements.{key}" for key in statements if key not in _STATEMENTS_KEYS]
    if unknown:
        name = unknown[0]
        named = f" {name}" if _NAMEABLE_KEY.fullmatch(name) else ""
        _refuse(f"{PROFILE_FILE}: unknown key{named}")


def _application_id(value: object) -> str:
    """Check 7: a canonical UUID, in either case; given back in lower case like the .env."""
    try:
        if isinstance(value, str) and str(uuid.UUID(value)) == value.lower():
            return value.lower()
    except ValueError:
        pass
    return _refuse(f"{PROFILE_FILE}: application_id must be a UUID")


def _private_key(folder: Path, value: object) -> Path:
    """Check 8: a bare .pem name, resolved inside the folder (a link leaving it is refused).

    The key file itself may not exist yet: TokenSource reports it, as in the first mode.
    """
    refusal = f"{PROFILE_FILE}: private_key must be the bare name of a .pem file in the profile folder"
    if (
        not isinstance(value, str)
        or value in (".", "..")
        or any(sign in value for sign in ("/", "\\", ":", chr(0)))
        or not value.endswith(".pem")
    ):
        _refuse(refusal)
    try:
        inside = (folder / value).resolve().is_relative_to(folder)
    except (OSError, RuntimeError, ValueError):
        inside = False
    if not inside:
        _refuse(refusal)
    return folder / value


def _statements(data: dict[str, Any]) -> tuple[Path | None, bool]:
    """Checks 10 and 11. The table is optional; present, it must name a directory."""
    if "statements" not in data:
        return None, False
    statements = data["statements"]
    directory = statements.get("directory") if isinstance(statements, dict) else None
    if not isinstance(directory, str) or is_network_path(directory) or not Path(directory).is_absolute():
        _refuse(f"{PROFILE_FILE}: [statements] directory must be an absolute local path")
    synchronised = statements.get("synchronised", False)
    if not isinstance(synchronised, bool):
        _refuse(f"{PROFILE_FILE}: [statements] synchronised must be true or false")
    return Path(directory), synchronised
