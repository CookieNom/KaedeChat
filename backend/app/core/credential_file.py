"""Read a single mounted credential without requiring application settings."""

from pathlib import Path

ROOT = Path("/run/secrets")


def read_credential(key: str, raw: str) -> str:
    try:
        path = Path(raw)
        if path.parent != ROOT or not path.resolve(strict=True).is_relative_to(ROOT):
            raise ValueError
        if not path.is_file():
            raise ValueError
        data = path.read_bytes()
        if not data or b"\0" in data:
            raise ValueError
        return data.decode("utf-8")
    except (OSError, RuntimeError, ValueError):
        raise ValueError(f"{key} requires a readable nonempty file under /run/secrets") from None
