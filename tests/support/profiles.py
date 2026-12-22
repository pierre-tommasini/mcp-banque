"""Profile folders built under a test's temporary folder, with fictitious values."""

import json
from pathlib import Path

APPLICATION_ID = "44444444-4444-4444-8444-444444444444"


def _value(value: object) -> str:
    # JSON strings, booleans and integers are valid TOML values.
    return json.dumps(value)


def make_profile(
    folder: Path,
    *,
    environment: str = "sandbox",
    application_id: str = APPLICATION_ID,
    private_key: str | None = "application.pem",
    statements: dict | None = None,
    extra: str = "",
) -> Path:
    """Write `profile.toml` into `folder` (created if needed) and return `folder`.

    `extra` is written as is at the root of the file; `statements` becomes the
    `[statements]` table.
    """
    folder.mkdir(parents=True, exist_ok=True)
    lines = [f"environment = {_value(environment)}", f"application_id = {_value(application_id)}"]
    if private_key is not None:
        lines.append(f"private_key = {_value(private_key)}")
    if extra:
        lines.append(extra)
    if statements is not None:
        lines.append("[statements]")
        lines.extend(f"{key} = {_value(value)}" for key, value in statements.items())
    (folder / "profile.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return folder
