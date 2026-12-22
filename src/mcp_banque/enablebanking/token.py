"""Short-lived RS256 access token, signed with the application's private key file."""

from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from mcp_banque.errors import BankError

ISSUER = "enablebanking.com"
AUDIENCE = "api.enablebanking.com"
LIFETIME = timedelta(seconds=3600)
RENEW_MARGIN = timedelta(minutes=1)


class TokenSource:
    """Callable giving a valid token. Only the signed token is kept, never the key.

    A plain class on purpose: its repr shows no attribute.
    """

    def __init__(
        self,
        application_id: str,
        key_path: Path,
        clock: Callable[[], datetime],
        *,
        label: str | None = None,
    ) -> None:
        """`label` names the key file in the messages instead of its path (under a profile)."""
        self._application_id = application_id
        self._key_path = key_path
        self._key_name = str(key_path) if label is None else label
        self._clock = clock
        self._token: str | None = None
        self._renew_at: datetime | None = None

    def __call__(self) -> str:
        now = self._clock()
        if self._token is None or self._renew_at is None or now >= self._renew_at:
            self._token = self._sign(now)
            self._renew_at = now + LIFETIME - RENEW_MARGIN
        return self._token

    def _sign(self, now: datetime) -> str:
        # Errors are raised outside any `except` block: no exception context is left behind.
        pem: bytes | None = None
        found = True
        try:
            pem = self._key_path.read_bytes()
        except FileNotFoundError:
            found = False
        except OSError:
            pass
        if not found:
            raise BankError("config_incomplete", f"key file not found: {self._key_name}") from None
        token = None if pem is None else self._sign_pem(pem, now)
        if token is None:
            raise BankError(
                "config_incomplete", f"key file unreadable or not an RSA key: {self._key_name}"
            ) from None
        return token

    def _sign_pem(self, pem: bytes, now: datetime) -> str | None:
        # Any failure is reduced to None: the exception text may quote key material.
        try:
            key = serialization.load_pem_private_key(pem, password=None)
            if not isinstance(key, rsa.RSAPrivateKey):
                return None
            claims = {
                "iss": ISSUER,
                "aud": AUDIENCE,
                "iat": int(now.timestamp()),
                "exp": int((now + LIFETIME).timestamp()),
            }
            return jwt.encode(claims, key, algorithm="RS256", headers={"kid": self._application_id})
        except Exception:
            return None
