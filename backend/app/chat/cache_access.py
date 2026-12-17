"""Request-local, set-based history access for device cache validation."""

from collections import defaultdict
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import and_, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, load_only

from app.chat.permissions import PermissionOverwrite, resolve_permissions
from app.core.permissions import Permission
from app.db.models import (
    Channel,
    ChannelOverwrite,
    DMConversation,
    DMParticipant,
    Guild,
    GuildMember,
    MemberRole,
    Role,
    TerminalRoomDeletion,
    ThreadMember,
    User,
)

Key = tuple[int, str]


async def history_floors(
    session: AsyncSession, actor: User, channels: set[Key], domain: str
) -> dict[Key, int]:
    if not channels or actor.account_type == "bot":
        return {}
    parent = aliased(Channel)
    category = aliased(Channel)
    c, g, m, t, d, p = Channel, Guild, GuildMember, ThreadMember, DMConversation, DMParticipant

    def member(model: Any) -> Any:
        return and_(model.user_id == actor.id, model.user_domain == actor.origin_domain)

    rows = await session.execute(
        select(c, parent, category, g, m, t.user_id, p.user_id, d.type)
        .options(
            *(
                load_only(
                    channel.id,
                    channel.origin_domain,
                    channel.type,
                    channel.guild_id,
                    channel.guild_domain,
                    channel.parent_id,
                    channel.parent_domain,
                    channel.permissions_synced,
                    channel.unavailable,
                    channel.created_floor_id,
                )
                for channel in (c, parent, category)
            ),
            load_only(g.id, g.origin_domain, g.owner_id, g.owner_domain, g.unavailable),
            load_only(m.timeout_indefinite, m.timeout_until),
        )
        .outerjoin(parent, and_(parent.id == c.parent_id, parent.origin_domain == c.parent_domain))
        .outerjoin(
            category,
            and_(category.id == parent.parent_id, category.origin_domain == parent.parent_domain),
        )
        .outerjoin(g, and_(c.guild_id == g.id, c.guild_domain == g.origin_domain))
        .outerjoin(m, and_(m.guild_id == g.id, m.guild_domain == g.origin_domain, member(m)))
        .outerjoin(t, and_(t.thread_id == c.id, t.thread_domain == c.origin_domain, member(t)))
        .outerjoin(d, and_(d.id == c.id, d.origin_domain == c.origin_domain))
        .outerjoin(
            p, and_(p.conversation_id == d.id, p.conversation_domain == d.origin_domain, member(p))
        )
        .where(tuple_(c.id, c.origin_domain).in_(channels), c.unavailable.is_(False))
    )
    floors: dict[Key, int] = {}
    pending = []
    guilds: set[Key] = set()
    rooms: dict[Key, tuple[str, int, str]] = {}
    for channel, first, second, guild, membership, thread, participant, dm_type in rows:
        key = (channel.id, channel.origin_domain)
        if channel.guild_id is None:
            if channel.type == 1 and participant is not None:
                floors[key] = channel.created_floor_id
                if dm_type == "group":
                    rooms[key] = ("group_dm", *key)
            continue
        if guild is None or guild.unavailable or membership is None:
            continue
        gid = (guild.id, guild.origin_domain)
        target = channel
        if channel.type in {10, 11, 12}:
            if (
                not first
                or first.unavailable
                or first.type not in {0, 5, 15}
                or (first.guild_id, first.guild_domain) != gid
            ):
                continue
            target, first = first, second
        if target.parent_id is not None and target.permissions_synced:
            if (
                not first
                or first.unavailable
                or first.type != 4
                or (first.guild_id, first.guild_domain) != gid
            ):
                continue
            target = first
        guilds.add(gid)
        rooms[key] = ("guild", *gid)
        pending.append((key, channel, guild, membership, thread, (target.id, target.origin_domain)))
    if rooms:
        terminal = TerminalRoomDeletion
        deleted = set(
            (
                await session.execute(
                    select(terminal.room_kind, terminal.room_id, terminal.room_domain).where(
                        terminal.destination_domain == domain,
                        tuple_(terminal.room_kind, terminal.room_id, terminal.room_domain).in_(
                            set(rooms.values())
                        ),
                    )
                )
            ).tuples()
        )
        for key, room in rooms.items():
            if room in deleted:
                floors.pop(key, None)
    if not pending:
        return floors
    r, mr = Role, MemberRole
    roles: dict[Key, set[Key]] = defaultdict(set)
    base: dict[Key, int] = defaultdict(int)
    for role in await session.scalars(
        select(r)
        .options(load_only(r.id, r.origin_domain, r.guild_id, r.guild_domain, r.permissions))
        .outerjoin(
            mr,
            and_(
                mr.guild_id == r.guild_id,
                mr.guild_domain == r.guild_domain,
                mr.role_id == r.id,
                mr.role_domain == r.origin_domain,
                member(mr),
            ),
        )
        .where(
            tuple_(r.guild_id, r.guild_domain).in_(guilds),
            or_(r.id == r.guild_id, mr.role_id.is_not(None)),
        )
    ):
        gid = (role.guild_id, role.guild_domain)
        roles[gid].add((role.id, role.origin_domain))
        base[gid] |= role.permissions
    overwrites: dict[Key, list[PermissionOverwrite]] = defaultdict(list)
    o = ChannelOverwrite
    for row in await session.scalars(
        select(o).where(tuple_(o.channel_id, o.channel_domain).in_({item[-1] for item in pending}))
    ):
        overwrites[row.channel_id, row.channel_domain].append(
            PermissionOverwrite(
                row.target_id, row.target_domain, row.target_type, row.allow, row.deny
            )
        )
    now = datetime.now(UTC)
    required = Permission.VIEW_CHANNEL | Permission.READ_MESSAGE_HISTORY
    for key, channel, guild, membership, thread, source in pending:
        if rooms[key] in deleted:
            continue
        gid = (guild.id, guild.origin_domain)
        permissions = resolve_permissions(
            owner=(guild.owner_id, guild.owner_domain) == (actor.id, actor.origin_domain),
            user_id=actor.id,
            user_domain=actor.origin_domain,
            everyone_role_id=guild.id,
            everyone_role_domain=guild.origin_domain,
            role_ids=roles[gid],
            base_permissions=base[gid],
            overwrites=overwrites[source],
            channel_type=channel.type,
            timed_out=membership.timeout_indefinite
            or (membership.timeout_until is not None and membership.timeout_until > now),
        )
        if channel.type == 12 and thread is None and not permissions & Permission.MANAGE_THREADS:
            continue
        if permissions & required == required:
            floors[key] = channel.created_floor_id
    return floors
