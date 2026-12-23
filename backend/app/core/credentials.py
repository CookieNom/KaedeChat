"""Read mounted credentials without putting their contents in the process environment."""

import os
from pathlib import Path
from typing import Any, get_args

from pydantic import SecretStr
from pydantic.fields import FieldInfo
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource

ROOT = Path("/run/secrets")


def credential_files(model: type[BaseSettings]) -> dict[str, str]:
    return {
        (
            "TURNSTILE_SECRET_FILE" if name == "turnstile_secret" else f"KAEDE_{name.upper()}_FILE"
        ): name
        for name, field in model.model_fields.items()
        if field.annotation is SecretStr or SecretStr in get_args(field.annotation)
    }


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


class MountedCredentials(PydanticBaseSettingsSource):
    """Resolve files last so earlier sources cannot silently override them."""

    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        return None, field_name, False

    def __call__(self) -> dict[str, Any]:
        files = credential_files(self.settings_cls)
        result: dict[str, Any] = {}
        for key, path in os.environ.items():
            name = files.get(key.upper())
            if name is None:
                continue
            if (
                name in self.current_state
                or key.upper().removesuffix("_FILE") in self.current_state
                or name in result
            ):
                raise ValueError(f"conflicting sources for {key.upper()}")
            result[name] = SecretStr(read_credential(key.upper(), path))
        return result


EXTERNAL_CREDENTIALS = {
    "KAEDE_GATEWAY_SECRET_KEY",
    "KAEDE_EDGE_SECRET",
    "KAEDE_AFFILIATE_CREDENTIALS",
    "GARAGE_RPC_SECRET",
    "GARAGE_ADMIN_TOKEN",
    "DRAGONFLY_PASSWORD",
    "POSTGRES_PASSWORD",
    "GRAFANA_ADMIN_PASSWORD",
    "LIVEKIT_API_KEY",
    "LIVEKIT_API_SECRET",
}


def preflight_values(settings: BaseSettings) -> dict[str, str]:
    """Supply the legacy preflight validator with this process's mounted values."""
    values = dict(os.environ)
    for file_key, field in credential_files(type(settings)).items():
        if file_key in values:
            secret = getattr(settings, field)
            values[file_key.removesuffix("_FILE")] = secret.get_secret_value() if secret else ""
    for name in EXTERNAL_CREDENTIALS:
        file_key = name + "_FILE"
        if file_key in values:
            if name in values:
                raise ValueError(f"conflicting sources for {file_key}")
            values[name] = read_credential(file_key, values[file_key])
    return values
