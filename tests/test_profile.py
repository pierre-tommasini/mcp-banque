"""Reading a profile folder: the Config it gives, and every refusal with its exact sentence."""

from pathlib import Path

import pytest
from support.profiles import APPLICATION_ID, make_profile

from mcp_banque.config import Config, load_config, require
from mcp_banque.errors import BankError
from mcp_banque.paths import git_marker_above
from mcp_banque.profile import (
    PACKAGE_LOCATION,
    PROFILE_FILE,
    SESSION_FILE,
    check_application,
    is_production,
    load_profile,
    resolve_config,
)

OTHER_ID = "11111111-1111-4111-8111-111111111111"

NOT_ABSOLUTE = "the profile folder must be given as an absolute local path"
NO_FOLDER = "the profile folder does not exist or is not a folder"
SYNCHRONISED = "the profile folder is inside a synchronised folder"
NOT_TOML = "profile.toml is missing, unreadable or not valid TOML"
UNKNOWN = "profile.toml: unknown key"
ENVIRONMENT = 'profile.toml: environment must be "sandbox" or "production"'
APPLICATION = "profile.toml: application_id must be a UUID"
PRIVATE_KEY = "profile.toml: private_key must be the bare name of a .pem file in the profile folder"
REDIRECT = "profile.toml: redirect_url must be a string"
DIRECTORY = "profile.toml: [statements] directory must be an absolute local path"
SYNCHRONISED_FLAG = "profile.toml: [statements] synchronised must be true or false"
SYNCHRONISED_SANDBOX = "profile.toml: synchronised = true is accepted in a production profile only"
UNEXAMINED = "the profile folder or the code location could not be examined"


def _outside_any_repository(tmp_path: Path) -> None:
    """Skip a test whose outcome needs no `.git` above the temporary folder."""
    if git_marker_above(tmp_path) is not None:
        pytest.skip("the temporary folder sits under a git repository on this machine")


def _load(tmp_path: Path, folder: Path) -> Config:
    return load_profile(str(folder), code_location=tmp_path / "code")


def _raw(folder: Path, content: bytes) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / PROFILE_FILE).write_bytes(content)
    return folder


def _valid_lines() -> bytes:
    return f'environment = "sandbox"\napplication_id = "{APPLICATION_ID}"\n'.encode()


# --- a usable profile ------------------------------------------------------------------


def test_the_constants():
    assert (PROFILE_FILE, SESSION_FILE) == ("profile.toml", "session.json")
    assert PACKAGE_LOCATION == (Path(__file__).resolve().parents[1] / "src" / "mcp_banque")


def test_a_valid_sandbox_profile_gives_a_config(tmp_path):
    folder = make_profile(tmp_path / "profil")
    config = load_profile(str(folder), code_location=tmp_path / "code")
    assert (config.environment, config.from_profile) == ("sandbox", True)
    assert config.application_id == APPLICATION_ID
    assert config.private_key_path == folder / "application.pem"
    assert config.session_file == folder / "session.json"
    assert (config.statements_dir, config.statements_synchronised) == (None, False)
    assert config.redirect_url is None
    assert not is_production(config)


def test_the_key_file_need_not_exist_yet(tmp_path):
    folder = make_profile(tmp_path / "profil", private_key="absente.pem")
    assert _load(tmp_path, folder).private_key_path == folder / "absente.pem"


def test_a_production_profile_is_read_as_production(tmp_path):
    _outside_any_repository(tmp_path)
    config = _load(tmp_path, make_profile(tmp_path / "profil", environment="production"))
    assert config.environment == "production"
    assert is_production(config)


def test_an_uppercase_application_id_is_lowered(tmp_path):
    upper = "ABCDEF01-2345-4678-89AB-CDEF01234567"
    config = _load(tmp_path, make_profile(tmp_path / "profil", application_id=upper))
    assert config.application_id == upper.lower()


def test_redirect_url_and_statements_are_read(tmp_path):
    releves = tmp_path / "releves"
    folder = make_profile(
        tmp_path / "profil",
        extra='redirect_url = "https://localhost/callback"',
        statements={"directory": str(releves), "synchronised": False},
    )
    config = _load(tmp_path, folder)
    assert config.redirect_url == "https://localhost/callback"
    assert (config.statements_dir, config.statements_synchronised) == (releves, False)


def test_a_production_profile_may_accept_a_synchronised_statements_folder(tmp_path):
    _outside_any_repository(tmp_path)
    folder = make_profile(
        tmp_path / "profil",
        environment="production",
        statements={"directory": str(tmp_path / "releves"), "synchronised": True},
    )
    assert _load(tmp_path, folder).statements_synchronised is True


def test_load_config_leaves_the_profile_fields_at_their_defaults(tmp_path):
    config = load_config(tmp_path, {})
    assert (config.environment, config.from_profile, config.statements_synchronised) == (
        "sandbox", False, False,
    )  # fmt: skip
    assert not is_production(config)


# --- resolve_config: two modes, nothing in between --------------------------------------


def test_resolve_config_never_falls_back_on_the_env_file(tmp_path):
    (tmp_path / ".env").write_text("ENABLEBANKING_APPLICATION_ID=" + OTHER_ID, encoding="utf-8")
    with pytest.raises(BankError) as refusal:
        resolve_config(str(tmp_path / "absent"), tmp_path, {"ENABLEBANKING_APPLICATION_ID": OTHER_ID})
    assert refusal.value.code == "profile_refused"


def test_with_a_profile_the_environment_variables_are_ignored(tmp_path):
    folder = make_profile(tmp_path / "profil")
    (tmp_path / ".env").write_text("MCP_BANQUE_STATEMENTS_DIR=releves\n", encoding="utf-8")
    environ = {
        "ENABLEBANKING_APPLICATION_ID": OTHER_ID,
        "ENABLEBANKING_PRIVATE_KEY_PATH": "secrets/k.pem",
        "ENABLEBANKING_REDIRECT_URL": "https://example.invalid/back",
    }
    config = resolve_config(str(folder), tmp_path, environ, code_location=tmp_path / "code")
    assert config.application_id == APPLICATION_ID
    assert config.private_key_path == folder / "application.pem"
    assert (config.redirect_url, config.statements_dir) == (None, None)


def test_without_a_profile_resolve_config_is_load_config(tmp_path):
    (tmp_path / ".env").write_text("ENABLEBANKING_REDIRECT_URL=https://example.invalid/b\n", encoding="utf-8")
    environ = {"ENABLEBANKING_APPLICATION_ID": OTHER_ID}
    assert resolve_config(None, tmp_path, environ) == load_config(tmp_path, environ)


def test_an_empty_profile_argument_is_refused_not_ignored(tmp_path):
    with pytest.raises(BankError) as refusal:
        resolve_config("", tmp_path, {"ENABLEBANKING_APPLICATION_ID": OTHER_ID})
    assert (refusal.value.code, refusal.value.message) == ("profile_refused", NOT_ABSOLUTE)


# --- require names the profile key -------------------------------------------------------


def test_require_names_the_profile_key_not_the_variable(tmp_path):
    config = _load(tmp_path, make_profile(tmp_path / "profil"))
    with pytest.raises(BankError) as error:
        require(config, "redirect_url")
    assert error.value.code == "config_incomplete"
    assert error.value.message == "redirect_url in profile.toml is not set"
    assert require(config, "application_id") == APPLICATION_ID


@pytest.mark.parametrize(
    ("field", "key"),
    [
        ("application_id", "application_id in profile.toml"),
        ("private_key_path", "private_key in profile.toml"),
        ("redirect_url", "redirect_url in profile.toml"),
        ("statements_dir", "[statements] directory in profile.toml"),
    ],
)
def test_require_on_a_profile_config_names_the_key(tmp_path, field, key):
    config = Config(None, None, None, None, tmp_path / SESSION_FILE, from_profile=True)
    with pytest.raises(BankError) as error:
        require(config, field)
    assert error.value.message == f"{key} is not set"
    assert "ENABLEBANKING" not in error.value.message and "MCP_BANQUE" not in error.value.message


# --- refusals: one case per line of the table, and the review cases ----------------------


def _mkdir(folder: Path) -> Path:
    folder.mkdir(parents=True)
    return folder


def _file(tmp_path):
    (tmp_path / "fichier.txt").write_text("x", encoding="utf-8")
    return str(tmp_path / "fichier.txt")


def _profile(**fields):
    """A case: a profile folder written by make_profile with these fields."""
    return lambda t: str(make_profile(t / "p", **fields))


def _content(content: bytes):
    """A case: a profile folder whose profile.toml holds exactly these bytes."""
    return lambda t: str(_raw(t / "p", content))


def _in_table(**fields):
    """A case: a [statements] table naming a valid directory, plus these fields."""
    return lambda t: str(make_profile(t / "p", statements={"directory": str(t), **fields}))


CASES = {
    # 1: not a string, empty, network path, not absolute
    "none": (lambda t: None, NOT_ABSOLUTE),
    "bytes": (lambda t: str(make_profile(t / "p")).encode(), NOT_ABSOLUTE),
    "empty": (lambda t: "", NOT_ABSOLUTE),
    "dot": (lambda t: ".", NOT_ABSOLUTE),
    "relative": (lambda t: "profil", NOT_ABSOLUTE),
    "drive relative": (lambda t: "C:profil", NOT_ABSOLUTE),
    "unc": (lambda t: "\\\\hote\\partage\\profil", NOT_ABSOLUTE),
    "unc slashes": (lambda t: "//hote/partage/profil", NOT_ABSOLUTE),
    "device": (lambda t: "\\\\?\\" + str(make_profile(t / "p")), NOT_ABSOLUTE),
    "nul": (lambda t: str(t) + "\x00x", NOT_ABSOLUTE),
    # 2: missing or not a folder
    "absent": (lambda t: str(t / "absent"), NO_FOLDER),
    "file": (_file, NO_FOLDER),
    # 3: synchronised
    "synchronised": (lambda t: str(make_profile(t / "OneDrive - Exemple" / "profil")), SYNCHRONISED),
    # 4: profile.toml missing, unreadable, not UTF-8, not TOML
    "no profile.toml": (lambda t: str(_mkdir(t / "p")), NOT_TOML),
    "profile.toml is a folder": (lambda t: str(_mkdir(t / "p" / PROFILE_FILE).parent), NOT_TOML),
    "bom": (_content(b"\xef\xbb\xbf" + _valid_lines() + b'private_key = "a.pem"\n'), NOT_TOML),
    "not utf-8": (_content(b'environment = "sandb\xe9x"\n'), NOT_TOML),
    "not toml": (_content(b"not = [toml"), NOT_TOML),
    # 5: unknown key, at the root or in [statements]
    "unknown root key": (_profile(extra="colour = 1"), f"{UNKNOWN} colour"),
    "unknown statements key": (_in_table(colour=1), f"{UNKNOWN} statements.colour"),
    "unknown key off the pattern": (_profile(extra='"Couleur" = 1'), UNKNOWN),
    "unknown key too long": (_profile(extra="a" * 41 + " = 1"), UNKNOWN),
    "unknown key at the limit": (_profile(extra="a" * 40 + " = 1"), f"{UNKNOWN} {'a' * 40}"),
    # 6: environment
    "environment absent": (_content(f'application_id = "{APPLICATION_ID}"\n'.encode()), ENVIRONMENT),
    "environment other": (_profile(environment="staging"), ENVIRONMENT),
    "environment upper case": (_profile(environment="SANDBOX"), ENVIRONMENT),
    "environment not a string": (_content(b"environment = 1\n"), ENVIRONMENT),
    # 7: application_id
    "application_id absent": (_content(b'environment = "sandbox"\n'), APPLICATION),
    "application_id integer": (_content(b'environment = "sandbox"\napplication_id = 12\n'), APPLICATION),
    "application_id table": (_content(b'environment = "sandbox"\napplication_id = {a = 1}\n'), APPLICATION),
    "application_id not a uuid": (_profile(application_id="abc"), APPLICATION),
    "application_id without dashes": (_profile(application_id=APPLICATION_ID.replace("-", "")), APPLICATION),
    "application_id in braces": (_profile(application_id="{" + APPLICATION_ID + "}"), APPLICATION),
    # 8: private_key
    "private_key absent": (_profile(private_key=None), PRIVATE_KEY),
    "private_key not a string": (_content(_valid_lines() + b"private_key = 3\n"), PRIVATE_KEY),
    "private_key not .pem": (_profile(private_key="cle.txt"), PRIVATE_KEY),
    "private_key slash": (_profile(private_key="sous/cle.pem"), PRIVATE_KEY),
    "private_key backslash": (_profile(private_key="..\\cle.pem"), PRIVATE_KEY),
    "private_key colon": (_profile(private_key="C:cle.pem"), PRIVATE_KEY),
    "private_key absolute": (lambda t: str(make_profile(t / "p", private_key=str(t / "k.pem"))), PRIVATE_KEY),
    "private_key dot": (_profile(private_key="."), PRIVATE_KEY),
    "private_key dot dot": (_profile(private_key=".."), PRIVATE_KEY),
    "private_key nul": (_profile(private_key="cle\x00.pem"), PRIVATE_KEY),
    # 9: redirect_url
    "redirect_url not a string": (_profile(extra="redirect_url = 3"), REDIRECT),
    # 10: [statements] directory
    "statements not a table": (_profile(extra="statements = 3"), DIRECTORY),
    "directory absent": (_profile(statements={"synchronised": False}), DIRECTORY),
    "directory not a string": (_profile(statements={"directory": 3}), DIRECTORY),
    "directory relative": (_profile(statements={"directory": "releves"}), DIRECTORY),
    "directory network": (_profile(statements={"directory": "\\\\hote\\partage"}), DIRECTORY),
    # 11: [statements] synchronised
    "synchronised not a boolean": (_in_table(synchronised="yes"), SYNCHRONISED_FLAG),
    # 12: synchronised = true in a sandbox profile
    "synchronised in sandbox": (_in_table(synchronised=True), SYNCHRONISED_SANDBOX),
}


@pytest.mark.parametrize(("build", "sentence"), CASES.values(), ids=CASES.keys())
def test_refusals(tmp_path, build, sentence):
    argument = build(tmp_path)
    with pytest.raises(BankError) as refusal:
        load_profile(argument, code_location=tmp_path / "code")
    assert refusal.value.code == "profile_refused"
    assert refusal.value.message == sentence
    assert str(tmp_path) not in refusal.value.message


def test_the_first_failing_check_wins(tmp_path):
    folder = make_profile(
        tmp_path / "p", environment="staging", application_id="abc", private_key="x", extra="colour = 1"
    )
    with pytest.raises(BankError) as refusal:
        _load(tmp_path, folder)
    assert refusal.value.message == f"{UNKNOWN} colour"
    make_profile(folder, environment="staging", application_id="abc", private_key="x")
    with pytest.raises(BankError) as refusal:
        _load(tmp_path, folder)
    assert refusal.value.message == ENVIRONMENT


def test_no_refusal_carries_a_value_of_the_file(tmp_path):
    folder = make_profile(tmp_path / "p", private_key="VALEUR-TEMOIN/x.pem")
    with pytest.raises(BankError) as refusal:
        _load(tmp_path, folder)
    assert refusal.value.message == PRIVATE_KEY
    assert "VALEUR-TEMOIN" not in str(refusal.value)


def test_a_toml_error_is_not_copied_into_the_refusal(tmp_path):
    folder = _raw(tmp_path / "p", b'environment = "VALEUR-TEMOIN\n')
    with pytest.raises(BankError) as refusal:
        _load(tmp_path, folder)
    assert str(refusal.value) == f"profile_refused: {NOT_TOML}"
    assert refusal.value.__cause__ is None and refusal.value.__context__ is None  # no parser text kept


def test_a_key_link_leaving_the_folder_is_refused(tmp_path):
    folder = make_profile(tmp_path / "p", private_key="lien.pem")
    outside = tmp_path / "ailleurs.pem"
    outside.write_text("pas une cle", encoding="utf-8")
    try:
        (folder / "lien.pem").symlink_to(outside)
    except OSError:
        pytest.skip("symbolic links cannot be created on this machine")
    with pytest.raises(BankError) as refusal:
        _load(tmp_path, folder)
    assert refusal.value.message == PRIVATE_KEY


def test_a_key_resolving_outside_the_folder_is_refused(tmp_path, monkeypatch):
    # The same refusal without a real link, for machines where links cannot be created.
    folder = make_profile(tmp_path / "p", private_key="lien.pem")
    real_resolve = Path.resolve

    def resolve(self, strict=False):
        return tmp_path / "ailleurs.pem" if self.name == "lien.pem" else real_resolve(self, strict)

    monkeypatch.setattr(Path, "resolve", resolve)
    with pytest.raises(BankError) as refusal:
        _load(tmp_path, folder)
    assert refusal.value.message == PRIVATE_KEY


def test_a_folder_resolving_to_a_network_path_is_refused(tmp_path, monkeypatch):
    # A mapped network drive is written as an absolute local path; resolve() gives it as UNC.
    folder = make_profile(tmp_path / "p")
    network = Path("\\\\hote\\partage\\profil")
    real_resolve, real_is_dir = Path.resolve, Path.is_dir

    def resolve(self, strict=False):
        return network if self == folder else real_resolve(self, strict)

    def is_dir(self, *args, **kwargs):
        if self == network:
            raise AssertionError("the network path was opened")
        return real_is_dir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve)
    monkeypatch.setattr(Path, "is_dir", is_dir)
    with pytest.raises(BankError) as refusal:
        _load(tmp_path, folder)
    assert (refusal.value.code, refusal.value.message) == ("profile_refused", NOT_ABSOLUTE)


def test_a_deeply_nested_profile_toml_is_refused_without_a_trace(tmp_path):
    # tomllib recurses on nested arrays: a deep enough file raises RecursionError.
    folder = _raw(tmp_path / "p", b"a = " + b"[" * 100_000 + b"]" * 100_000 + b"\n")
    with pytest.raises(BankError) as refusal:
        _load(tmp_path, folder)
    assert str(refusal.value) == f"profile_refused: {NOT_TOML}"
    assert refusal.value.__cause__ is None and refusal.value.__context__ is None


# --- the environment guard: the application must be of the expected environment ----------

NOT_SANDBOX = (
    "The aggregator application is not a sandbox application; "
    "without a profile this program works on the sandbox only."
)
INACTIVE = "The aggregator application is not active."


@pytest.mark.parametrize(
    ("declared", "observed", "code"),
    [
        ("sandbox", "SANDBOX", None),
        ("production", "PRODUCTION", None),
        ("sandbox", "PRODUCTION", "environment_mismatch"),
        ("production", "SANDBOX", "environment_mismatch"),
    ],
)
def test_with_a_profile_the_application_must_be_of_the_declared_environment(declared, observed, code):
    if code is None:
        assert check_application(observed, True, expected=declared, from_profile=True) is None
        return
    with pytest.raises(BankError) as refusal:
        check_application(observed, True, expected=declared, from_profile=True)
    assert refusal.value.code == code
    assert refusal.value.message == (
        f"The profile declares {declared}, but the aggregator application is not a {declared} application."
    )


@pytest.mark.parametrize("observed", ["PRODUCTION", "sandbox", "Sandbox", "", "OTHER"])
def test_with_a_profile_only_the_exact_api_name_passes(observed):
    with pytest.raises(BankError) as refusal:
        check_application(observed, True, expected="sandbox", from_profile=True)
    assert refusal.value.code == "environment_mismatch"


@pytest.mark.parametrize("expected", ["sandbox", "production"])
def test_without_a_profile_only_the_sandbox_passes(expected):
    # Without a profile, nothing (not even the expected value) opens another environment.
    assert check_application("SANDBOX", True, expected=expected, from_profile=False) is None
    for observed in ("PRODUCTION", "sandbox", ""):
        with pytest.raises(BankError) as refusal:
            check_application(observed, True, expected=expected, from_profile=False)
        assert (refusal.value.code, refusal.value.message) == ("not_sandbox", NOT_SANDBOX)


@pytest.mark.parametrize(
    ("observed", "expected", "from_profile"),
    [("SANDBOX", "sandbox", False), ("SANDBOX", "sandbox", True), ("PRODUCTION", "production", True)],
)
def test_an_inactive_application_is_refused_in_both_modes(observed, expected, from_profile):
    with pytest.raises(BankError) as refusal:
        check_application(observed, False, expected=expected, from_profile=from_profile)
    assert (refusal.value.code, refusal.value.message) == ("application_inactive", INACTIVE)


def test_the_environment_is_checked_before_the_activity():
    with pytest.raises(BankError) as refusal:
        check_application("SANDBOX", False, expected="production", from_profile=True)
    assert refusal.value.code == "environment_mismatch"


# --- the place guard: production is served only by an exported copy ----------------------

HERE = (
    "this copy of the code is a git working copy; "
    "a production profile is served only by an exported, tagged copy"
)


def test_a_production_profile_inside_a_repository_is_refused(tmp_path):
    depot = tmp_path / "depot"
    (depot / ".git").mkdir(parents=True)
    folder = make_profile(depot / "sous" / "profil", environment="production")
    with pytest.raises(BankError) as refusal:
        _load(tmp_path, folder)
    assert refusal.value.code == "profile_refused"
    assert refusal.value.message == (
        f"a production profile cannot live inside a git repository ({depot.resolve()})"
    )


def test_a_production_profile_folder_that_is_itself_a_repository_is_refused(tmp_path):
    # An owner who would version the profile folder itself.
    folder = tmp_path / "profil"
    (folder / ".git").mkdir(parents=True)
    make_profile(folder, environment="production")
    with pytest.raises(BankError) as refusal:
        _load(tmp_path, folder)
    assert refusal.value.code == "profile_refused"
    assert refusal.value.message == (
        f"a production profile cannot live inside a git repository ({folder.resolve()})"
    )


def test_a_git_file_marks_a_repository_too(tmp_path):
    depot = tmp_path / "depot"
    depot.mkdir()
    (depot / ".git").write_text("gitdir: ailleurs", encoding="utf-8")
    folder = make_profile(depot / "profil", environment="production")
    with pytest.raises(BankError) as refusal:
        _load(tmp_path, folder)
    assert refusal.value.code == "profile_refused"


def test_a_sandbox_profile_inside_a_repository_is_accepted(tmp_path):
    depot = tmp_path / "depot"
    (depot / ".git").mkdir(parents=True)
    folder = make_profile(depot / "profil")
    assert _load(tmp_path, folder).environment == "sandbox"
    # ...and this repository serves it: the place guard does not concern the sandbox.
    assert load_profile(str(folder)).environment == "sandbox"


def test_production_is_refused_when_the_code_is_a_git_working_copy(tmp_path):
    _outside_any_repository(tmp_path)
    code = tmp_path / "code" / "src" / "mcp_banque"
    code.mkdir(parents=True)
    (tmp_path / "code" / ".git").mkdir()
    folder = make_profile(tmp_path / "profil", environment="production")
    with pytest.raises(BankError) as refusal:
        load_profile(str(folder), code_location=code)
    assert (refusal.value.code, refusal.value.message) == ("production_refused_here", HERE)


def test_production_is_refused_when_the_code_location_itself_holds_the_git(tmp_path):
    _outside_any_repository(tmp_path)
    code = tmp_path / "code"
    (code / ".git").mkdir(parents=True)
    folder = make_profile(tmp_path / "profil", environment="production")
    with pytest.raises(BankError) as refusal:
        load_profile(str(folder), code_location=code)
    assert (refusal.value.code, refusal.value.message) == ("production_refused_here", HERE)


def test_from_this_repository_a_production_profile_is_always_refused(tmp_path):
    # A fictitious production profile in a temporary folder: this repository refuses it.
    _outside_any_repository(tmp_path)
    # Skipped only where the tests themselves are outside a repository (an exported copy):
    # here, a default place that does not see this repository must fail, never skip.
    if git_marker_above(Path(__file__).resolve()) is None:
        pytest.skip("these tests do not run from a git working copy (an exported copy)")
    folder = make_profile(tmp_path / "profil", environment="production")
    with pytest.raises(BankError) as refusal:
        load_profile(str(folder))  # default place: the package, hence this repository
    assert refusal.value.code == "production_refused_here"
    with pytest.raises(BankError) as refusal:
        resolve_config(str(folder), tmp_path, {})
    assert refusal.value.code == "production_refused_here"


def test_an_exported_copy_serves_a_production_profile(tmp_path):
    _outside_any_repository(tmp_path)
    config = load_profile(
        str(make_profile(tmp_path / "profil", environment="production")), code_location=tmp_path / "copie"
    )
    assert config.environment == "production"


def test_the_place_refusals_come_after_the_other_checks(tmp_path):
    depot = tmp_path / "depot"
    (depot / ".git").mkdir(parents=True)
    folder = make_profile(depot / "profil", environment="production", extra="colour = 1")
    with pytest.raises(BankError) as refusal:
        load_profile(str(folder), code_location=depot / "code")
    assert refusal.value.message == f"{UNKNOWN} colour"


def test_a_place_that_cannot_be_examined_is_refused_without_a_trace(tmp_path, monkeypatch):
    # The server always starts: an OSError met while looking for a `.git` is a refusal.
    folder = make_profile(tmp_path / "profil", environment="production")

    def exists(self, *args, **kwargs):
        raise PermissionError("VALEUR-TEMOIN")

    monkeypatch.setattr(Path, "exists", exists)
    with pytest.raises(BankError) as refusal:
        _load(tmp_path, folder)
    assert str(refusal.value) == f"profile_refused: {UNEXAMINED}"
    assert refusal.value.__cause__ is None and refusal.value.__context__ is None


def test_a_code_location_that_cannot_be_resolved_is_refused_without_a_trace(tmp_path, monkeypatch):
    _outside_any_repository(tmp_path)
    folder = make_profile(tmp_path / "profil", environment="production")
    code = tmp_path / "code"
    real_resolve = Path.resolve

    def resolve(self, strict=False):
        if self == code:
            raise PermissionError("VALEUR-TEMOIN")
        return real_resolve(self, strict)

    monkeypatch.setattr(Path, "resolve", resolve)
    with pytest.raises(BankError) as refusal:
        load_profile(str(folder), code_location=code)
    assert str(refusal.value) == f"profile_refused: {UNEXAMINED}"
    assert refusal.value.__cause__ is None and refusal.value.__context__ is None


def test_the_profile_place_is_checked_before_the_code_place(tmp_path):
    depot = tmp_path / "depot"
    (depot / ".git").mkdir(parents=True)
    folder = make_profile(depot / "profil", environment="production")
    with pytest.raises(BankError) as refusal:
        load_profile(str(folder), code_location=depot / "code")
    assert refusal.value.code == "profile_refused"
