"""Stable task routing, independent of deployment and pool names."""

from __future__ import annotations

from dataclasses import dataclass

# No implicit fallback. Every newly registered task needs an intentional assignment.
TASK_ROLES = {
    "accounts.delete_content": "maintenance",
    "accounts.purge_unverified": "maintenance",
    "announcements.crosspost_deliver": "chat",
    "announcements.crosspost_delivery_sweep": "chat",
    "announcements.follow_reconcile": "chat",
    "bots.interaction_create_dispatch_outbox_drain": "bots",
    "bots.interaction_dispatch_outbox_drain": "bots",
    "bots.interaction_expiry_sweep": "bots",
    "bots.runtime_target_recovery_sweep": "bots",
    "bots.user_installation_lease_sweep": "bots",
    "cache.warmup": "maintenance",
    "email.outbox_drain": "email",
    "email.outbox_sweep": "email",
    "federation.deliver": "federation",
    "federation.dm_cache_sweep": "federation",
    "federation.guild_cache_sweep": "federation",
    "federation.guild_sync": "federation",
    "federation.guild_sync_sweep": "federation",
    "federation.history_revocation_sweep": "federation",
    "federation.history_sweep": "federation",
    "federation.history_sync": "federation",
    "federation.history_sync_guild": "federation",
    "federation.outbox_sweep": "federation",
    "federation.presence_fanout": "federation",
    "federation.profile_capability_refresh": "federation",
    "federation.retention": "federation",
    "federation.self_moderation_capability_refresh": "federation",
    "federation.user_ref_refresh": "federation",
    "federation.user_ref_refresh_sweep": "federation",
    "federation.user_refresh": "federation",
    "federation.video_ready": "federation",
    "media.blob_backfill": "media",
    "media.blob_gc": "media",
    "media.cache_gc": "media",
    "media.local_purge": "media",
    "media.orphan_gc": "media",
    "media.process": "media",
    "media.process_animation": "animation",
    "media.processing_sweep": "media",
    "media.remote_purge": "media",
    "media.remove_background": "background-removal",
    "media.render_image": "image",
    "media.retention": "media",
    "media.terminal_asset_digest_repair": "media",
    "media.terminal_asset_duplicate_purge": "media",
    "media.terminal_tombstone_sweep": "media",
    "mentions.fanout": "chat",
    "messages.projection_sweep": "chat",
    "mobile.push_activity": "push",
    "mobile.push_message": "push",
    "mobile.push_relay_outbox": "push",
    "mobile.push_relay_provider": "push",
    "moderation.expiry_sweep": "maintenance",
    "partitions.ensure": "maintenance",
    "polls.expiry_sweep": "chat",
    "presence.schedule_sweep": "chat",
    "profile.expire_statuses": "chat",
    "public_pages.sync": "maintenance",
    "public_pages.reconcile": "maintenance",
    "retention.prune": "maintenance",
    "safety.evidence_retry": "safety",
    "safety.media_removal": "safety",
    "safety.retention": "safety",
    "scheduled_events.lifecycle_sweep": "chat",
    "search.index_sweep": "search",
    "threads.auto_archive_sweep": "chat",
    "tracker.dispatch_outbox_drain": "bots",
    "voice.call_room_gc": "voice",
    "voice.replicate_room": "voice",
    "voice.stage_lifecycle_sweep": "voice",
}
# Video workers lease PostgreSQL jobs instead of reading a Taskiq queue.
ROLES = frozenset(TASK_ROLES.values()) | {"video"}
OPTIONAL_ROLES = frozenset({"voice", "push", "search", "background-removal"})
STORAGE_ROLES = frozenset(
    {
        "media",
        "image",
        "animation",
        "background-removal",
        "video",
        "safety",
        "federation",
        "bots",
        "maintenance",
    }
)


def parse_roles(raw: str | None) -> frozenset[str]:
    if raw is None:
        return ROLES
    assigned = [role.strip() for role in raw.split(",")]
    roles = frozenset(assigned)
    if not roles <= ROLES or len(roles) != len(assigned):
        raise ValueError("worker roles must be distinct, known, non-empty names")
    return roles


@dataclass(frozen=True, slots=True)
class WorkerRouting:
    enabled: frozenset[str]
    roles: frozenset[str]
    publish_roles: bool
    consume_roles: bool
    consume_legacy: bool

    @classmethod
    def resolve(
        cls,
        routes: str = "legacy",
        enabled: str | None = None,
        assigned: str | None = None,
        drain_legacy: bool = False,
    ) -> WorkerRouting:
        if routes not in {"legacy", "roles"}:
            raise ValueError("task_routes must be legacy or roles")
        available = parse_roles(enabled)
        if (ROLES - available) - OPTIONAL_ROLES:
            raise ValueError("required task role is disabled")
        roles = parse_roles(assigned) if assigned is not None else available
        if not roles <= available:
            raise ValueError("worker pool includes a disabled role")
        if drain_legacy and roles != ROLES:
            raise ValueError("only a combined pool can drain the shared legacy stream")
        split = routes == "roles" or assigned is not None
        return cls(available, roles, routes == "roles", split, drain_legacy or not split)

    def streams(self, prefix: str) -> list[str]:
        streams = [prefix] if self.consume_legacy else []
        if self.consume_roles:
            streams.extend(f"{prefix}:role:{role}" for role in sorted(self.roles - {"video"}))
        return streams
