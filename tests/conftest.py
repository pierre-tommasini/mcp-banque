"""Shared test setup."""

import os
import tempfile

import pytest


@pytest.fixture(autouse=True)
def _no_inherited_git_repository(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the tests' git calls inside their temporary folders.

    Inside a git hook (the commit hook runs this suite), git exports GIT_DIR,
    GIT_INDEX_FILE and friends: a `git init` or `git add` run by a test would then act on
    the real repository instead of its temporary one. Configuration variables
    (GIT_CONFIG_GLOBAL...) are left alone.
    """
    for name in list(os.environ):
        if name.startswith("GIT_") and not name.startswith("GIT_CONFIG_"):
            monkeypatch.delenv(name)
    monkeypatch.delenv("GIT_CONFIG_PARAMETERS", raising=False)
    # A temporary folder must never be seen as part of a repository that happens to contain
    # the machine's temp directory (a home folder under git, for instance).
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", os.path.realpath(tempfile.gettempdir()))


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="session")
def _rsa_private_key():
    """One 2048-bit RSA key per test session, kept in memory only."""
    from cryptography.hazmat.primitives.asymmetric import rsa

    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def rsa_key_file(tmp_path, _rsa_private_key):
    """Path of a PEM private key written under the test's temporary folder."""
    from cryptography.hazmat.primitives import serialization

    path = tmp_path / "application-key.pem"
    path.write_bytes(
        _rsa_private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    return path


@pytest.fixture
def public_key(_rsa_private_key):
    """The public key matching `rsa_key_file`, usable by `jwt.decode`."""
    return _rsa_private_key.public_key()
