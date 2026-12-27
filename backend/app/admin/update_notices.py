"""Operator-only delivery of local update notices; no HTTP or federation endpoint."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin.system_notices import deliver_system_notice
from app.core.settings import Settings
from app.core.snowflake import SnowflakeGenerator


class UpdateNotice(BaseModel):
    model_config = ConfigDict(extra="forbid")

    revision: str = Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
    current_revision: str = Field(pattern=r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,109}$")
    version: str | None = Field(
        default=None, pattern=r"^(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}$"
    )
    maintenance: Literal["required", "not_required", "unknown"]
    reasons: list[Literal["database", "infrastructure", "deployment", "unverified"]] = Field(
        default_factory=list, max_length=4
    )

    def message(self) -> str:
        status = {
            "required": "Maintenance required. Back up your instance and schedule downtime.",
            "not_required": "No maintenance requirement detected. A rolling update is available.",
            "unknown": "Maintenance requirements could not be verified. Review before updating.",
        }[self.maintenance]
        reasons = {
            "database": "Database migrations changed.",
            "infrastructure": "Infrastructure configuration changed.",
            "deployment": "Deployment code changed; review the update instructions.",
            "unverified": "The deployed revision or configuration could not be compared reliably.",
        }
        instructions = (
            "After backing up and updating the source checkout to this revision, "
            "run `make deploy MAINTENANCE=1`."
            if self.maintenance == "required"
            else "Review the changes and follow your instance's update instructions."
        )
        release = f"Installed: `{self.current_revision[:12]}` → Available: `{self.revision[:12]}`"
        if self.version:
            release = (
                f"Installed server `{self.current_revision}` → Available server `{self.version}` "
                f"(source `{self.revision[:12]}`)"
            )
            instructions = (
                "Run `kaedectl updates check` with your installation settings. "
                "Review the release notes and verify your recovery set before using "
                "`kaedectl upgrade`."
            )
            if self.current_revision.startswith("setup-signed-"):
                if self.maintenance == "required" and not self.reasons:
                    instructions = (
                        "Preview `kaedectl migrate update-signed` with the installed and new "
                        "signed releases before scheduling maintenance."
                    )
                elif self.maintenance == "required":
                    instructions = (
                        "Review the signed upgrade path with `kaedectl updates check`. "
                        "Plan a verified restore and cutover to a native installation."
                    )
                else:
                    instructions = "Check the adopted installation with `kaedectl updates check`."
        return "\n\n".join(
            [
                "**Kaede update available**",
                release,
                status,
                " ".join(reasons[reason] for reason in self.reasons),
                instructions,
                "This is an automated notice from your instance. Replies are disabled.",
            ]
        )


async def deliver_update_notice(
    session: AsyncSession, settings: Settings, snowflake: SnowflakeGenerator, notice: UpdateNotice
) -> int:
    return await deliver_system_notice(
        session,
        settings,
        snowflake,
        roles=["owner"],
        content=notice.message(),
        revision=notice.revision,
    )
