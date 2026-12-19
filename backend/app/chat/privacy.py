from __future__ import annotations

import hashlib
from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.chat.notification_policy import normalize_utc
from app.db.models import (
    Guild,
    GuildMember,
    GuildPrivacySetting,
    Relationship,
    User,
    UserSettings,
)


def relationship_pair_lock_id(first: User, second: User) -> int:
    identities = sorted(
        (f"{first.id}@{first.origin_domain}", f"{second.id}@{second.origin_domain}")
    )
    return int.from_bytes(
        hashlib.blake2b("\n".join(identities).encode(), digest_size=8).digest(),
        byteorder="big",
        signed=True,
    )


def dm_privacy_lock_id(user: User) -> int:
    return int.from_bytes(
        hashlib.blake2b(
            f"kaede-dm-privacy:{user.id}@{user.origin_domain}".encode(),
            digest_size=8,
        ).digest(),
        byteorder="big",
        signed=True,
    )


async def acquire_policy_locks(session: AsyncSession, lock_ids: set[int]) -> None:
    # A global numeric order prevents two opposite-direction DM requests from
    # acquiring the relationship and recipient-privacy locks in opposite order.
    for lock_id in sorted(lock_ids):
        await session.execute(select(func.pg_advisory_xact_lock(lock_id)))


async def lock_relationship_pair(session: AsyncSession, first: User, second: User) -> None:
    await acquire_policy_locks(session, {relationship_pair_lock_id(first, second)})


async def lock_dm_policy(session: AsyncSession, sender: User, recipient: User) -> None:
    await acquire_policy_locks(
        session,
        {
            relationship_pair_lock_id(sender, recipient),
            dm_privacy_lock_id(recipient),
        },
    )


async def lock_dm_privacy(session: AsyncSession, user: User) -> None:
    await acquire_policy_locks(session, {dm_privacy_lock_id(user)})


async def relationship(session: AsyncSession, owner: User, target: User) -> Relationship | None:
    result: Relationship | None = await session.scalar(
        select(Relationship).where(
            Relationship.user_id == owner.id,
            Relationship.user_domain == owner.origin_domain,
            Relationship.target_id == target.id,
            Relationship.target_domain == target.origin_domain,
        )
    )
    return result


async def blocked_between(session: AsyncSession, first: User, second: User) -> bool:
    return bool(
        await session.scalar(
            select(
                exists().where(
                    or_(
                        (Relationship.user_id == first.id)
                        & (Relationship.user_domain == first.origin_domain)
                        & (Relationship.target_id == second.id)
                        & (Relationship.target_domain == second.origin_domain)
                        & (Relationship.type == "blocked"),
                        (Relationship.user_id == second.id)
                        & (Relationship.user_domain == second.origin_domain)
                        & (Relationship.target_id == first.id)
                        & (Relationship.target_domain == first.origin_domain)
                        & (Relationship.type == "blocked"),
                    )
                )
            )
        )
    )


async def share_guild(session: AsyncSession, first: User, second: User) -> bool:
    first_membership = aliased(GuildMember)
    second_membership = aliased(GuildMember)
    return bool(
        await session.scalar(
            select(first_membership.guild_id)
            .join(
                second_membership,
                (second_membership.guild_id == first_membership.guild_id)
                & (second_membership.guild_domain == first_membership.guild_domain),
            )
            .where(
                first_membership.user_id == first.id,
                first_membership.user_domain == first.origin_domain,
                second_membership.user_id == second.id,
                second_membership.user_domain == second.origin_domain,
            )
            # A shared membership is part of the authorization decision. Keep
            # both rows alive through the caller's commit so kick/ban/snapshot
            # removal cannot land between this check and the DM write.
            .with_for_update(
                read=True,
                of=(first_membership, second_membership),
            )
            .limit(1)
        )
    )


async def can_direct_message(session: AsyncSession, sender: User, recipient: User) -> bool:
    if sender.account_type == "system" or recipient.account_type == "system":
        return False
    if await blocked_between(session, sender, recipient):
        return False
    settings = await session.scalar(
        select(UserSettings).where(
            UserSettings.user_id == recipient.id,
            UserSettings.user_domain == recipient.origin_domain,
        )
    )
    if settings is None:
        return False
    relation = await relationship(session, recipient, sender)
    if relation is not None and relation.type == "friend":
        return True
    if settings.dm_privacy == "friends":
        return False

    from app.chat.onboarding import needs_rules

    sender_member, recipient_member = aliased(GuildMember), aliased(GuildMember)
    shared = (
        await session.execute(
            select(Guild, sender_member, GuildPrivacySetting)
            .join(
                sender_member,
                (sender_member.guild_id == Guild.id)
                & (sender_member.guild_domain == Guild.origin_domain),
            )
            .join(
                recipient_member,
                (recipient_member.guild_id == Guild.id)
                & (recipient_member.guild_domain == Guild.origin_domain),
            )
            .outerjoin(
                GuildPrivacySetting,
                (GuildPrivacySetting.user_id == recipient.id)
                & (GuildPrivacySetting.user_domain == recipient.origin_domain)
                & (GuildPrivacySetting.guild_id == Guild.id)
                & (GuildPrivacySetting.guild_domain == Guild.origin_domain),
            )
            .where(
                sender_member.user_id == sender.id,
                sender_member.user_domain == sender.origin_domain,
                recipient_member.user_id == recipient.id,
                recipient_member.user_domain == recipient.origin_domain,
            )
            .with_for_update(
                read=True,
                of=(sender_member, recipient_member),
            )
        )
    ).all()

    if settings.dm_privacy == "everyone":
        if shared and all(
            needs_rules(row[0].onboarding, row[1].onboarding_state) for row in shared
        ):
            from app.chat.permissions import calculate_permissions
            from app.core.permissions import Permission

            for row in shared:
                permissions, _ = await calculate_permissions(session, row[0], sender)
                if permissions & Permission.ADMINISTRATOR:
                    break
            else:
                return False
        return True

    if not await share_guild(session, sender, recipient):
        return False

    default_allow_dms = bool(getattr(settings, "default_guild_dms", True))
    if not shared:
        return default_allow_dms

    now = datetime.now(UTC)
    for row in shared:
        guild = row[0]
        member = row[1]
        privacy_setting = row[2] if len(row) > 2 else None
        dms_disabled_until = getattr(guild, "dms_disabled_until", None)
        if dms_disabled_until is not None and normalize_utc(dms_disabled_until) > now:
            continue
        effective_allow = (
            bool(privacy_setting.allow_direct_messages)
            if privacy_setting is not None
            else default_allow_dms
        )
        if not effective_allow:
            continue
        if needs_rules(
            getattr(guild, "onboarding", None),
            getattr(member, "onboarding_state", None),
        ):
            from app.chat.permissions import calculate_permissions
            from app.core.permissions import Permission

            permissions, _ = await calculate_permissions(session, guild, sender)
            if not (permissions & Permission.ADMINISTRATOR):
                continue
        return True
    return False


async def require_can_direct_message(session: AsyncSession, sender: User, recipient: User) -> None:
    # Hold both policy locks through the caller's commit. A block/friendship or
    # recipient privacy change therefore occurs wholly before or after the DM
    # open/send/ingest transaction, never between authorization and its write.
    await lock_dm_policy(session, sender, recipient)
    if not await can_direct_message(session, sender, recipient):
        raise HTTPException(status_code=403, detail={"code": "DM_PRIVACY_REJECTED"})
