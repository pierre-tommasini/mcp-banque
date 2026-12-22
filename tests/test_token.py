"""Signing of the aggregator access token."""

from datetime import UTC, datetime, timedelta

import jwt
import pytest

from mcp_banque.enablebanking.token import TokenSource
from mcp_banque.errors import BankError

APP_ID = "00000000-0000-4000-8000-000000000000"
NOW = datetime(2026, 12, 2, 10, 0, 0, tzinfo=UTC)
DECODE = {"verify_exp": False, "verify_iat": False}


def test_token_header_and_claims(rsa_key_file, public_key):
    token = TokenSource(APP_ID, rsa_key_file, lambda: NOW)()
    assert jwt.get_unverified_header(token) == {"typ": "JWT", "alg": "RS256", "kid": APP_ID}
    claims = jwt.decode(
        token, public_key, algorithms=["RS256"], audience="api.enablebanking.com", options=DECODE
    )
    assert claims["iss"] == "enablebanking.com"
    assert claims["iat"] == int(NOW.timestamp())
    assert claims["exp"] - claims["iat"] == 3600


def test_token_is_reused_until_one_minute_before_expiry(rsa_key_file):
    current = [NOW]
    source = TokenSource(APP_ID, rsa_key_file, lambda: current[0])
    first = source()
    current[0] = NOW + timedelta(minutes=58)
    assert source() == first
    current[0] = NOW + timedelta(minutes=59, seconds=30)
    second = source()
    assert second != first
    claims = jwt.decode(second, options={"verify_signature": False}, audience="api.enablebanking.com")
    assert claims["iat"] == int(current[0].timestamp())


def test_missing_key_file_gives_config_incomplete_with_path(tmp_path):
    path = tmp_path / "absent.pem"
    with pytest.raises(BankError) as error:
        TokenSource(APP_ID, path, lambda: NOW)()
    assert error.value.code == "config_incomplete"
    assert str(path) in error.value.message


def test_invalid_key_gives_config_incomplete_without_its_content(tmp_path):
    path = tmp_path / "k.pem"
    path.write_text("KEY-MARKER not a key", encoding="utf-8")
    with pytest.raises(BankError) as error:
        TokenSource(APP_ID, path, lambda: NOW)()
    assert error.value.code == "config_incomplete"
    assert str(path) in error.value.message
    assert "KEY-MARKER" not in str(error.value)
    assert error.value.__cause__ is None
    assert error.value.__suppress_context__ is True
    assert error.value.__context__ is None


LABEL = "private_key in profile.toml"


def test_a_labelled_missing_key_is_named_by_its_label_without_path(tmp_path):
    path = tmp_path / "absente-temoin.pem"
    with pytest.raises(BankError) as error:
        TokenSource(APP_ID, path, lambda: NOW, label=LABEL)()
    assert (error.value.code, error.value.message) == ("config_incomplete", f"key file not found: {LABEL}")
    assert str(tmp_path) not in str(error.value) and path.name not in str(error.value)


def test_a_labelled_unreadable_key_is_named_by_its_label_without_path(tmp_path):
    path = tmp_path / "illisible-temoin.pem"
    path.write_text("KEY-MARKER not a key", encoding="utf-8")
    with pytest.raises(BankError) as error:
        TokenSource(APP_ID, path, lambda: NOW, label=LABEL)()
    assert (error.value.code, error.value.message) == (
        "config_incomplete",
        f"key file unreadable or not an RSA key: {LABEL}",
    )
    assert str(tmp_path) not in str(error.value) and path.name not in str(error.value)
    assert error.value.__context__ is None


def test_non_rsa_key_is_refused_without_its_content(tmp_path):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    pem = ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    path = tmp_path / "ec.pem"
    path.write_bytes(pem)
    with pytest.raises(BankError) as error:
        TokenSource(APP_ID, path, lambda: NOW)()
    assert error.value.code == "config_incomplete"
    assert pem.decode().splitlines()[1] not in str(error.value)
    assert error.value.__cause__ is None
    assert error.value.__context__ is None


def test_repr_does_not_reveal_the_cached_token(rsa_key_file):
    source = TokenSource(APP_ID, rsa_key_file, lambda: NOW)
    token = source()
    assert token not in repr(source)
