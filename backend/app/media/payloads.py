from __future__ import annotations

import math

from app.db.models import Attachment
from app.federation.numbers import read_wire_number, write_wire_number

INTERNAL_REJECTED_SCAN_STATUSES = frozenset({"infected", "quarantined", "rejected"})


def public_scan_status(status: str) -> str:
    """Collapse private safety decisions into one client-visible terminal state."""

    return "rejected" if status in INTERNAL_REJECTED_SCAN_STATUSES else status


def attachment_payload(
    attachment: Attachment, *, include_lifecycle: bool = True
) -> dict[str, object]:
    """Render an attachment without exposing its internal moderation decision."""

    variants = {
        name: {k: v for k, v in meta.items() if k != "object_key"}
        for name, meta in (attachment.variants or {}).items()
        if isinstance(meta, dict)
    }
    payload: dict[str, object] = {
        "id": str(attachment.id),
        "origin_domain": attachment.origin_domain,
        "filename": attachment.filename,
        "content_type": attachment.detected_content_type or attachment.content_type,
        "size": attachment.size,
        "width": attachment.width,
        "height": attachment.height,
        # These projections also enter signed federation messages, whose JSON
        # permits integers only. Round up so a short recording never becomes 0.
        "duration_secs": (
            math.ceil(attachment.duration_secs) if attachment.duration_secs is not None else None
        ),
        "waveform": attachment.waveform,
        "blurhash": attachment.blurhash,
        "scan_status": public_scan_status(attachment.scan_status),
        "encryption_mode": attachment.encryption_mode,
        "encryption_protocol": attachment.encryption_protocol,
        "variants": variants,
    }
    # Clients and peers use authenticated routes. Keep the private object key local.
    copy = (attachment.variants or {}).get("h264")
    if isinstance(copy, dict):
        variants["h264"] = {
            k: copy[k] for k in ("size", "content_type", "width", "height") if k in copy
        }
    if include_lifecycle:
        payload.update(
            {
                "purpose": attachment.purpose,
                "finalized_at": (
                    attachment.finalized_at.isoformat()
                    if attachment.finalized_at is not None
                    else None
                ),
            }
        )
    return payload


def federation_attachment_duration(raw: dict[str, object]) -> float | None:
    """Read the precise recording length while accepting older rounded attachments."""
    seconds = raw.get("duration_secs")
    if "duration_secs_exact" in raw:
        exact = read_wire_number(raw["duration_secs_exact"])
        if type(seconds) is not int or seconds != math.ceil(exact):
            raise ValueError("attachment duration projections disagree")
        seconds = exact
    if seconds is None:
        return None
    if (
        isinstance(seconds, bool)
        or not isinstance(seconds, (float, int))
        or not 0 < seconds <= 1200
    ):
        raise ValueError("attachment duration is invalid")
    return float(seconds)


def federation_attachment_payload(
    attachment: Attachment, *, include_lifecycle: bool = True
) -> dict[str, object]:
    """Add authority-only integrity metadata to an attachment projection.

    The digest is never returned by client message APIs.  A plaintext room
    authority needs it to attest an immutable forward without downloading a
    remote object or trusting a caller-supplied hash.
    """

    payload = attachment_payload(attachment, include_lifecycle=include_lifecycle)
    if (
        attachment.duration_secs is not None
        and attachment.duration_secs != payload["duration_secs"]
    ):
        payload["duration_secs_exact"] = write_wire_number(attachment.duration_secs)
    if attachment.encryption_mode == "plaintext" and attachment.content_sha256 is not None:
        payload["content_sha256"] = attachment.content_sha256
    return payload


def attachment_update_payload(
    attachment: Attachment,
    *,
    message_id: int,
    message_domain: str,
    channel_id: int,
    channel_domain: str,
) -> dict[str, object]:
    """Render a channel-scoped attachment update for Gateway filtering."""

    return {
        "message_id": str(message_id),
        "message_domain": message_domain,
        "channel_id": str(channel_id),
        "channel_domain": channel_domain,
        "attachment": attachment_payload(attachment),
    }


def terminal_attachment_update_payload(
    attachment: Attachment,
    *,
    message_id: int,
    message_domain: str,
    channel_id: int,
    channel_domain: str,
) -> dict[str, object]:
    """Render an origin tombstone without mutating or disclosing its cause."""

    payload = attachment_update_payload(
        attachment,
        message_id=message_id,
        message_domain=message_domain,
        channel_id=channel_id,
        channel_domain=channel_domain,
    )
    projection = payload["attachment"]
    if not isinstance(projection, dict):
        raise RuntimeError("attachment projection is malformed")
    projection["scan_status"] = "rejected"
    return payload
