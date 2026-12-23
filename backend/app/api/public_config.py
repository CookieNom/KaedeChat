"""Instance public settings for the static web client."""

from fastapi import APIRouter, Depends, Response

from app.core.settings import Settings, get_settings

router = APIRouter(prefix="/api/v1")


@router.get("/public-config")
async def public_configuration(
    response: Response,
    settings: Settings = Depends(get_settings),
) -> dict[str, str | None]:
    """Explicit browser allowlist. Never expose credentials or the storage service endpoint."""
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Vary"] = "Host"
    return {
        "KAEDE_LANDING_PAGE": settings.landing_page,
        "KAEDE_LEGAL_INSTANCE_NAME": settings.legal_instance_name,
        "KAEDE_LEGAL_OPERATOR_NAME": settings.legal_operator_name,
        "KAEDE_LEGAL_CONTACT_EMAIL": settings.legal_contact_email
        if settings.legal_instance_name
        else None,
        "KAEDE_LEGAL_EFFECTIVE_DATE": settings.legal_effective_date,
        "KAEDE_LEGAL_MINIMUM_AGE": settings.legal_minimum_age,
        "KAEDE_LEGAL_JURISDICTION": settings.legal_jurisdiction,
        "KAEDE_MEDIA_PUBLIC_BASE_URL": settings.media_public_base_url,
        "KAEDE_MEDIA_UPLOAD_ORIGINS": settings.media_upload_origins,
        "KAEDE_MEDIA_S3_ADDRESSING_STYLE": settings.media_s3_addressing_style,
        "KAEDE_MEDIA_ATTACHMENTS_BUCKET": settings.media_attachments_bucket,
    }
