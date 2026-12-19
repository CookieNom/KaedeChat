use std::collections::HashMap;

use chrono::{DateTime, Utc};
use kaede_protocol::{Domain, EntityRef, PermissionBits, ResourceVersion, Snowflake};
use serde::{Deserialize, Serialize};
use serde_json::Value;

const fn profile_resolved_by_default() -> bool {
    true
}

#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct User {
    pub id: Snowflake,
    pub origin_domain: Domain,
    pub username: String,
    pub display_name: Option<String>,
    pub avatar_hash: Option<String>,
    pub banner_hash: Option<String>,
    pub bio: Option<String>,
    pub custom_status: Option<String>,
    #[serde(default)]
    pub profile_version: ResourceVersion,
    #[serde(default = "profile_resolved_by_default")]
    pub profile_resolved: bool,
    #[serde(default)]
    pub handle: String,
    #[serde(default)]
    pub email: Option<String>,
    #[serde(default)]
    pub email_verified: bool,
    #[serde(default)]
    pub mfa_enabled: bool,
}

impl User {
    #[must_use]
    pub fn key(&self) -> EntityRef {
        EntityRef::new(self.id, self.origin_domain.clone())
    }

    #[must_use]
    pub fn label(&self) -> &str {
        if self.profile_resolved {
            self.display_name.as_deref().unwrap_or(&self.username)
        } else {
            "Remote user"
        }
    }
}

#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct Guild {
    pub id: Snowflake,
    pub origin_domain: Domain,
    pub name: String,
    pub description: Option<String>,
    pub icon_hash: Option<String>,
    pub banner_hash: Option<String>,
    pub owner_id: Snowflake,
    pub owner_domain: Domain,
    #[serde(default)]
    pub permissions: PermissionBits,
    #[serde(default)]
    pub permission_generation: String,
    #[serde(default, alias = "history_generation")]
    pub history_policy_generation: String,
    #[serde(default)]
    pub federated_history_policy: String,
    #[serde(default)]
    pub unavailable: bool,
    /// Health of a remote guild replica. Older servers omit these fields, so
    /// clients must treat a missing value as an ordinary healthy snapshot.
    #[serde(default)]
    pub sync_status: Option<String>,
    #[serde(default)]
    pub sync_error_code: Option<String>,
    #[serde(default)]
    pub history_sync_status: Option<String>,
    #[serde(default)]
    pub history_sync_error_code: Option<String>,
    #[serde(default)]
    pub history_sync_retry_after_ms: Option<u64>,
    #[serde(default)]
    pub history_sync_resource: Option<String>,
    #[serde(default)]
    pub version: Option<ResourceVersion>,
    #[serde(default)]
    pub channels: Vec<Channel>,
    #[serde(default)]
    pub roles: Vec<Role>,
}

impl Guild {
    #[must_use]
    pub fn key(&self) -> EntityRef {
        EntityRef::new(self.id, self.origin_domain.clone())
    }
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(from = "u8", into = "u8")]
pub enum ChannelKind {
    Text,
    DirectMessage,
    Voice,
    GroupDirectMessage,
    Category,
    Announcement,
    AnnouncementThread,
    PublicThread,
    PrivateThread,
    Stage,
    GuildDirectory,
    Forum,
    Media,
    Tracker,
    Unknown(u8),
}

impl From<u8> for ChannelKind {
    fn from(value: u8) -> Self {
        match value {
            0 => Self::Text,
            1 => Self::DirectMessage,
            2 => Self::Voice,
            3 => Self::GroupDirectMessage,
            4 => Self::Category,
            5 => Self::Announcement,
            10 => Self::AnnouncementThread,
            11 => Self::PublicThread,
            12 => Self::PrivateThread,
            13 => Self::Stage,
            14 => Self::GuildDirectory,
            15 => Self::Forum,
            16 => Self::Media,
            17 => Self::Tracker,
            unknown => Self::Unknown(unknown),
        }
    }
}

impl ChannelKind {
    #[must_use]
    pub const fn is_voice_like(self) -> bool {
        matches!(self, Self::Voice | Self::Stage)
    }
}

impl From<ChannelKind> for u8 {
    fn from(value: ChannelKind) -> Self {
        match value {
            ChannelKind::Text => 0,
            ChannelKind::DirectMessage => 1,
            ChannelKind::Voice => 2,
            ChannelKind::GroupDirectMessage => 3,
            ChannelKind::Category => 4,
            ChannelKind::Announcement => 5,
            ChannelKind::AnnouncementThread => 10,
            ChannelKind::PublicThread => 11,
            ChannelKind::PrivateThread => 12,
            ChannelKind::Stage => 13,
            ChannelKind::GuildDirectory => 14,
            ChannelKind::Forum => 15,
            ChannelKind::Media => 16,
            ChannelKind::Tracker => 17,
            ChannelKind::Unknown(value) => value,
        }
    }
}

#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct Channel {
    pub id: Snowflake,
    pub origin_domain: Domain,
    pub guild_id: Option<Snowflake>,
    pub guild_domain: Option<Domain>,
    #[serde(rename = "type")]
    pub kind: ChannelKind,
    pub name: Option<String>,
    pub topic: Option<String>,
    #[serde(default)]
    pub position: i32,
    pub parent_id: Option<Snowflake>,
    pub parent_domain: Option<Domain>,
    #[serde(default)]
    pub permissions: PermissionBits,
    #[serde(default)]
    pub permissions_synced: bool,
    #[serde(default, alias = "slowmode_seconds")]
    pub rate_limit_per_user: u32,
    #[serde(default)]
    pub federated_history_policy: Option<String>,
    #[serde(default = "default_encryption_mode")]
    pub encryption_mode: String,
    #[serde(default = "default_encryption_state")]
    pub encryption_state: String,
    #[serde(default)]
    pub encryption_policy_generation: u64,
    #[serde(default)]
    pub encryption_protocol: Option<String>,
    #[serde(default)]
    pub encryption_suite: Option<String>,
    #[serde(default)]
    pub encryption_group_id: Option<String>,
    #[serde(default)]
    pub encryption_epoch: Option<u64>,
    #[serde(default)]
    pub encryption_activated_at: Option<DateTime<Utc>>,
    /// Remote DM replicas retain a bounded recent window. These optional
    /// fields let clients stop pagination at that window without mistaking it
    /// for the authoritative beginning of the conversation.
    #[serde(default)]
    pub history_truncated: bool,
    #[serde(default)]
    pub history_retention: Option<String>,
    #[serde(default)]
    pub history_source: Option<Domain>,
    #[serde(default)]
    pub history_remote_available: bool,
    #[serde(default)]
    pub oldest_available_message_ref: Option<EntityRef>,
    #[serde(default)]
    pub history_degraded_code: Option<String>,
    pub last_message_id: Option<Snowflake>,
    pub last_message_domain: Option<Domain>,
    #[serde(default)]
    pub version: Option<ResourceVersion>,
    #[serde(default)]
    pub recipients: Vec<User>,
    #[serde(default = "default_conversation_type")]
    pub conversation_type: String,
    #[serde(default)]
    pub owner_id: Option<Snowflake>,
    #[serde(default)]
    pub owner_domain: Option<Domain>,
}

fn default_conversation_type() -> String {
    "direct".to_owned()
}

fn default_encryption_mode() -> String {
    "plaintext".to_owned()
}

fn default_encryption_state() -> String {
    "plaintext".to_owned()
}

impl Channel {
    #[must_use]
    pub fn key(&self) -> EntityRef {
        EntityRef::new(self.id, self.origin_domain.clone())
    }

    #[must_use]
    pub fn guild_key(&self) -> Option<EntityRef> {
        Some(EntityRef::new(self.guild_id?, self.guild_domain.clone()?))
    }

    #[must_use]
    pub const fn is_voice_like(&self) -> bool {
        self.kind.is_voice_like()
    }
}

#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct Role {
    pub id: Snowflake,
    pub origin_domain: Domain,
    pub guild_id: Snowflake,
    pub guild_domain: Domain,
    pub name: String,
    #[serde(default)]
    pub icon_hash: Option<String>,
    #[serde(default)]
    pub color: u32,
    pub permissions: PermissionBits,
    pub position: i32,
    #[serde(default)]
    pub hoist: bool,
    #[serde(default)]
    pub mentionable: bool,
    #[serde(default)]
    pub version: Option<ResourceVersion>,
}

impl Role {
    #[must_use]
    pub fn key(&self) -> EntityRef {
        EntityRef::new(self.id, self.origin_domain.clone())
    }
}

#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct Member {
    pub user: User,
    pub guild_id: Snowflake,
    pub guild_domain: Domain,
    pub nickname: Option<String>,
    #[serde(default)]
    pub role_ids: Vec<Snowflake>,
    #[serde(alias = "timed_out_until")]
    pub timeout_until: Option<DateTime<Utc>>,
    #[serde(default)]
    pub timeout_indefinite: bool,
    #[serde(default)]
    pub voice_flags: u32,
    #[serde(default, alias = "version")]
    pub member_version: ResourceVersion,
    pub joined_at: Option<DateTime<Utc>>,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct Attachment {
    pub id: Snowflake,
    pub origin_domain: Domain,
    pub filename: String,
    pub content_type: Option<String>,
    pub size: u64,
    pub scan_status: Option<String>,
    pub width: Option<u32>,
    pub height: Option<u32>,
    pub blurhash: Option<String>,
    #[serde(default)]
    pub variants: Value,
    /// Short-lived same-origin capability for media attached to an on-demand
    /// DM history page. It is intentionally a relative path, never a remote
    /// URL, so Kaede credentials remain scoped to the signed-in home instance.
    #[serde(default)]
    pub history_media_url: Option<String>,
    /// Private native cache path. It is never accepted from or serialized to
    /// the server and is purged when channel access is revoked.
    #[serde(skip)]
    pub local_path: Option<String>,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(untagged)]
pub enum MessageBody {
    Plaintext { content: String },
    Encrypted { e2ee: Value },
    Empty {},
}

#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct Message {
    pub id: Snowflake,
    pub origin_domain: Domain,
    pub channel_id: Snowflake,
    pub channel_domain: Domain,
    pub author_id: Option<Snowflake>,
    pub author_domain: Option<Domain>,
    pub author: Option<User>,
    #[serde(default)]
    pub content: Option<String>,
    pub e2ee: Option<Value>,
    #[serde(default)]
    pub encryption_policy_generation: u64,
    #[serde(default)]
    pub encryption_epoch: Option<u64>,
    #[serde(alias = "nonce")]
    pub client_nonce: Option<String>,
    #[serde(default, alias = "mentions")]
    pub mention_user_refs: Vec<EntityRef>,
    #[serde(default)]
    pub attachments: Vec<Attachment>,
    #[serde(default)]
    pub reaction_counts: HashMap<String, u64>,
    #[serde(default)]
    pub reacted_emoji: Vec<String>,
    #[serde(default)]
    pub pinned: bool,
    #[serde(default)]
    pub pinned_at: Option<DateTime<Utc>>,
    #[serde(default)]
    pub poll: Option<Value>,
    #[serde(default)]
    pub flags: u64,
    pub created_at: DateTime<Utc>,
    pub edited_at: Option<DateTime<Utc>>,
    pub message_type: Option<i32>,
    pub referenced_message_id: Option<Snowflake>,
    pub referenced_message_domain: Option<Domain>,
    pub deleted_at: Option<DateTime<Utc>>,
    pub delivery_status: Option<String>,
    /// Stable, safe machine-readable reason for a failed or automatically
    /// retrying federated delivery. Cleared when delivery succeeds.
    #[serde(default)]
    pub delivery_error_code: Option<String>,
    /// Set only on the oldest item of an on-demand authority page when there
    /// are no earlier messages. Missing on ordinary/local message payloads.
    #[serde(default)]
    pub history_page_complete: bool,
    /// Non-terminal authority paging failure projected onto the oldest cached
    /// item. Keep the page and let the user retry without losing recent rows.
    #[serde(default)]
    pub history_page_error_code: Option<String>,
    #[serde(default)]
    pub history_page_retry_after_ms: Option<u64>,
}

/// Sanitized metadata returned by the home instance's SSRF-protected preview
/// service. Native clients must never scrape message URLs directly.
#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct LinkPreview {
    pub url: String,
    pub title: Option<String>,
    pub description: Option<String>,
    pub site_name: Option<String>,
    pub media_url: Option<String>,
    pub media_type: Option<String>,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum PendingMessageState {
    Sending,
    Queued,
    Failed,
}

#[derive(Clone, Debug)]
pub struct PendingMessage {
    pub channel: EntityRef,
    pub author: EntityRef,
    pub client_nonce: String,
    pub content: String,
    pub attachment_ids: Vec<Snowflake>,
    pub mention_user_ids: Vec<EntityRef>,
    pub referenced_message_id: Option<EntityRef>,
    pub created_at: DateTime<Utc>,
    pub state: PendingMessageState,
    pub failure_reason: Option<String>,
}

impl Message {
    #[must_use]
    pub fn key(&self) -> EntityRef {
        EntityRef::new(self.id, self.origin_domain.clone())
    }

    #[must_use]
    pub fn channel_key(&self) -> EntityRef {
        EntityRef::new(self.channel_id, self.channel_domain.clone())
    }
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum PresenceStatus {
    Online,
    Idle,
    Dnd,
    Invisible,
    Offline,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct Presence {
    pub user_id: Snowflake,
    pub user_domain: Domain,
    pub status: PresenceStatus,
    pub custom_status: Option<String>,
}

#[allow(clippy::struct_excessive_bools)]
#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct VoiceState {
    pub user_id: Snowflake,
    pub user_domain: Domain,
    pub guild_id: Option<Snowflake>,
    pub guild_domain: Option<Domain>,
    pub channel_id: Option<Snowflake>,
    pub channel_domain: Option<Domain>,
    #[serde(default)]
    pub self_mute: bool,
    #[serde(default)]
    pub self_deaf: bool,
    #[serde(default)]
    pub server_mute: bool,
    #[serde(default)]
    pub server_deaf: bool,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct Call {
    pub id: Snowflake,
    pub channel_id: Snowflake,
    pub channel_domain: Domain,
    pub authority_domain: Domain,
    pub room: String,
    pub state: String,
    pub created_at: i64,
    pub ended_at: Option<i64>,
    pub caller: EntityRef,
    #[serde(default)]
    pub participants: Vec<EntityRef>,
}

impl Call {
    #[must_use]
    pub fn key(&self) -> EntityRef {
        EntityRef::new(self.id, self.authority_domain.clone())
    }

    #[must_use]
    pub fn channel_key(&self) -> EntityRef {
        EntityRef::new(self.channel_id, self.channel_domain.clone())
    }
}

#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct ReadState {
    pub channel_id: Snowflake,
    pub channel_domain: Domain,
    #[serde(default)]
    pub guild_id: Option<Snowflake>,
    #[serde(default)]
    pub guild_domain: Option<Domain>,
    #[serde(default, alias = "read_message_id")]
    pub last_read_message_id: Option<Snowflake>,
    #[serde(default, alias = "read_message_domain")]
    pub last_read_message_domain: Option<Domain>,
    #[serde(default)]
    pub unread: bool,
    #[serde(default)]
    pub mention_count: u32,
}

const fn default_guild_dms_by_default() -> bool {
    true
}

#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct UserSettings {
    pub locale: String,
    pub theme: String,
    pub dm_privacy: String,
    #[serde(default = "default_guild_dms_by_default")]
    pub default_guild_dms: bool,
    #[serde(default)]
    pub notification_settings: Value,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct Relationship {
    #[serde(rename = "type")]
    pub kind: String,
    pub user: User,
    pub created_at: Option<DateTime<Utc>>,
    pub updated_at: Option<DateTime<Utc>>,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct CustomEmoji {
    pub id: Snowflake,
    pub origin_domain: Domain,
    pub guild_id: Snowflake,
    pub guild_domain: Domain,
    pub name: String,
    #[serde(default)]
    pub animated: bool,
    pub media_hash: String,
    pub version: Option<ResourceVersion>,
}

impl CustomEmoji {
    #[must_use]
    pub fn key(&self) -> EntityRef {
        EntityRef::new(self.id, self.origin_domain.clone())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn supported_channel_kind_wire_values() {
        assert_eq!(ChannelKind::from(17), ChannelKind::Tracker);
        assert_eq!(u8::from(ChannelKind::Tracker), 17);
        assert_eq!(ChannelKind::from(10), ChannelKind::AnnouncementThread);
        assert_eq!(ChannelKind::from(12), ChannelKind::PrivateThread);
        assert_eq!(ChannelKind::from(13), ChannelKind::Stage);
        assert_eq!(ChannelKind::from(15), ChannelKind::Forum);
        assert_eq!(ChannelKind::from(16), ChannelKind::Media);
    }

    #[test]
    fn server_guild_snapshot_deserializes_without_browser_urls() {
        let payload = serde_json::json!({
            "id": "42",
            "origin_domain": "chat.example",
            "name": "Lanterns",
            "description": null,
            "icon_hash": "abc",
            "banner_hash": null,
            "owner_id": "7",
            "owner_domain": "chat.example",
            "permissions": "3072",
            "permission_generation": "3",
            "federated_history_policy": "disabled",
            "history_policy_generation": "2",
            "unavailable": false,
            "sync_status": "quota_paused",
            "sync_error_code": "KAED_FED_REPLICA_QUOTA_EXCEEDED",
            "history_sync_status": "retrying",
            "history_sync_error_code": "KAED_FED_HISTORY_CAPACITY",
            "history_sync_retry_after_ms": 60000,
            "history_sync_resource": "messages",
            "version": "2026-08-07T12:00:00+00:00",
            "channels": [{
                "id": "43", "origin_domain": "chat.example",
                "guild_id": "42", "guild_domain": "chat.example",
                "type": 0, "name": "general", "topic": null, "position": 0,
                "parent_id": null, "parent_domain": null, "permissions": "3072",
                "permissions_synced": false, "rate_limit_per_user": 0,
                "federated_history_policy": "inherit", "last_message_id": null,
                "last_message_domain": null,
                "version": "2026-08-07T12:00:00+00:00"
            }]
        });
        let Ok(guild) = serde_json::from_value::<Guild>(payload) else {
            panic!("backend guild payload should deserialize");
        };
        assert_eq!(guild.icon_hash.as_deref(), Some("abc"));
        assert_eq!(guild.channels.len(), 1);
        assert_eq!(guild.sync_status.as_deref(), Some("quota_paused"));
        assert_eq!(
            guild.sync_error_code.as_deref(),
            Some("KAED_FED_REPLICA_QUOTA_EXCEEDED")
        );
        assert_eq!(guild.history_sync_status.as_deref(), Some("retrying"));
        assert_eq!(guild.history_sync_retry_after_ms, Some(60_000));
        assert_eq!(
            guild.history_sync_error_code.as_deref(),
            Some("KAED_FED_HISTORY_CAPACITY")
        );
        assert_eq!(guild.history_sync_resource.as_deref(), Some("messages"));
        let Ok(legacy): Result<User, _> = serde_json::from_value(serde_json::json!({
            "id":"9", "origin_domain":"remote.example", "username":"maple",
            "display_name":null, "avatar_hash":null, "banner_hash":null,
            "bio":null, "custom_status":null
        })) else {
            panic!("legacy user payload should deserialize");
        };
        assert!(legacy.profile_resolved);
        assert_eq!(legacy.label(), "maple");
    }

    #[test]
    fn dm_history_boundary_accepts_composite_object_reference() {
        let payload = serde_json::json!({
            "id": "43", "origin_domain": "home.example",
            "guild_id": null, "guild_domain": null,
            "type": 1, "name": null, "topic": null, "position": 0,
            "parent_id": null, "parent_domain": null, "permissions": "0",
            "permissions_synced": false, "rate_limit_per_user": 0,
            "history_truncated": true,
            "history_retention": "rolling_replica_cache",
            "history_source": "authority.example",
            "history_remote_available": true,
            "oldest_available_message_ref": {
                "id": "99", "origin_domain": "remote.example"
            },
            "history_degraded_code": "FEDERATED_DM_HISTORY_TRUNCATED",
            "last_message_id": "101", "last_message_domain": "remote.example",
            "version": null,
            "recipients": []
        });
        let Ok(channel) = serde_json::from_value::<Channel>(payload) else {
            panic!("backend DM history metadata should deserialize");
        };
        assert!(channel.history_truncated);
        assert_eq!(
            channel.history_retention.as_deref(),
            Some("rolling_replica_cache")
        );
        assert!(channel.history_remote_available);
        assert_eq!(
            channel
                .oldest_available_message_ref
                .as_ref()
                .map(ToString::to_string)
                .as_deref(),
            Some("99@remote.example")
        );
    }

    #[test]
    fn message_uses_server_nonce_and_mention_field_names() {
        let payload = serde_json::json!({
            "id": "50", "origin_domain": "remote.example",
            "channel_id": "43", "channel_domain": "chat.example",
            "author_id": "8", "author_domain": "remote.example", "author": null,
            "content": "hello", "e2ee": null, "message_type": 0, "flags": 0,
            "client_nonce": "n-1", "referenced_message_id": null,
            "referenced_message_domain": null,
            "mention_user_refs": ["8@remote.example"], "attachments": [],
            "edited_at": null, "deleted_at": null,
            "history_page_complete": true,
            "history_page_error_code": "FEDERATED_DM_HISTORY_UNAVAILABLE",
            "history_page_retry_after_ms": 2000,
            "created_at": "2026-08-07T12:00:00+00:00"
        });
        let Ok(message) = serde_json::from_value::<Message>(payload) else {
            panic!("backend message payload should deserialize");
        };
        assert_eq!(message.client_nonce.as_deref(), Some("n-1"));
        assert_eq!(message.mention_user_refs[0].to_string(), "8@remote.example");
        assert!(message.history_page_complete);
        assert_eq!(
            message.history_page_error_code.as_deref(),
            Some("FEDERATED_DM_HISTORY_UNAVAILABLE")
        );
        assert_eq!(message.history_page_retry_after_ms, Some(2_000));
    }

    #[test]
    fn history_attachment_keeps_its_same_origin_media_capability() {
        let payload = serde_json::json!({
            "id": "60", "origin_domain": "remote.example",
            "filename": "photo.png", "content_type": "image/png",
            "size": 1024, "scan_status": "clean", "width": 64, "height": 64,
            "blurhash": null, "variants": {},
            "history_media_url": "/api/v1/dms/43@home.example/history-media/50@remote.example/60@remote.example/original?expires=2000000000&token=abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNO"
        });
        let Ok(attachment) = serde_json::from_value::<Attachment>(payload) else {
            panic!("history attachment should deserialize");
        };
        assert_eq!(
            attachment.history_media_url.as_deref(),
            Some(
                "/api/v1/dms/43@home.example/history-media/50@remote.example/60@remote.example/original?expires=2000000000&token=abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNO"
            )
        );
    }

    #[test]
    fn read_state_accepts_the_backend_field_names() {
        let payload = serde_json::json!({
            "channel_id": "43",
            "channel_domain": "chat.example",
            "guild_id": "42",
            "guild_domain": "chat.example",
            "read_message_id": "99",
            "read_message_domain": "remote.example",
            "unread": true,
            "mention_count": 3
        });
        let Ok(state) = serde_json::from_value::<ReadState>(payload) else {
            panic!("backend read-state payload should deserialize");
        };
        assert_eq!(
            state
                .last_read_message_id
                .map(|id| id.to_string())
                .as_deref(),
            Some("99")
        );
        assert_eq!(state.mention_count, 3);
        assert!(state.unread);
        assert_eq!(
            state
                .last_read_message_domain
                .as_ref()
                .map(ToString::to_string)
                .as_deref(),
            Some("remote.example")
        );
    }

    #[test]
    fn account_payload_accepts_security_fields() {
        let payload = serde_json::json!({
            "id": "7", "origin_domain": "chat.example", "username": "lantern",
            "display_name": null, "avatar_hash": null, "banner_hash": null,
            "bio": null, "custom_status": null, "email": "lantern@example.com",
            "email_verified": true, "mfa_enabled": true
        });
        let Ok(user) = serde_json::from_value::<User>(payload) else {
            panic!("account payload should deserialize");
        };
        assert!(user.email_verified);
        assert!(user.mfa_enabled);
    }
}
