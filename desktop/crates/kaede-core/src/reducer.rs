use std::collections::{HashMap, HashSet, VecDeque};

use kaede_protocol::{EntityRef, GatewayEnvelope};
use serde::{Deserialize, de::DeserializeOwned};
use serde_json::Value;
use thiserror::Error;

use crate::{
    Call, Channel, CustomEmoji, Guild, LinkPreview, Member, Message, PendingMessage,
    PendingMessageState, Presence, ReadState, Relationship, Role, User, UserSettings, VoiceState,
};

const MAX_MESSAGES_PER_CHANNEL: usize = 2_000;

#[derive(Clone, Copy)]
enum MessageWindowEdge {
    /// Ordinary loads and live events keep the newest bounded window.
    Newest,
    /// Explicit older-history paging keeps the newly reached oldest window so
    /// the next `before` cursor continues moving backward.
    Oldest,
}

#[derive(Default)]
pub struct AppState {
    pub sequence: Option<u64>,
    pub session_id: Option<String>,
    pub current_user: Option<User>,
    pub user_settings: Option<UserSettings>,
    pub users: HashMap<EntityRef, User>,
    pub guilds: HashMap<EntityRef, Guild>,
    pub channels: HashMap<EntityRef, Channel>,
    pub roles: HashMap<EntityRef, Role>,
    pub members: HashMap<(EntityRef, EntityRef), Member>,
    pub messages: HashMap<EntityRef, Message>,
    pub link_previews: HashMap<EntityRef, LinkPreview>,
    pub pending_messages: HashMap<String, PendingMessage>,
    pub message_order: HashMap<EntityRef, VecDeque<EntityRef>>,
    pub presences: HashMap<EntityRef, Presence>,
    pub typing: HashMap<(EntityRef, EntityRef), chrono::DateTime<chrono::Utc>>,
    pub voice_states: HashMap<EntityRef, VoiceState>,
    pub calls: HashMap<EntityRef, Call>,
    pub read_states: HashMap<EntityRef, ReadState>,
    pub relationships: HashMap<EntityRef, Relationship>,
    pub emojis: HashMap<EntityRef, CustomEmoji>,
    /// Credential-free public assets resolved into account-scoped local files.
    /// The key is `<origin>/<content-hash>/<variant>`; entities continue to
    /// carry authoritative hashes so this derived cache can be discarded.
    pub public_assets: HashMap<String, String>,
    pub guild_notification_levels: HashMap<EntityRef, String>,
    pub guild_muted: HashMap<EntityRef, Option<chrono::DateTime<chrono::Utc>>>,
    pub inaccessible_channels: HashSet<EntityRef>,
}

#[derive(Clone, Debug, Default, Eq, PartialEq)]
pub struct Reduction {
    pub changed: bool,
    pub reconcile_required: bool,
    pub purge_channels: Vec<EntityRef>,
    pub unknown_event: Option<String>,
    /// A user-facing asynchronous failure delivered by the home instance.
    /// These are not protocol/decode failures and must not trigger a full
    /// reconciliation loop.
    pub user_error: Option<String>,
}

impl AppState {
    pub fn hydrate_identity(&mut self, user: User) {
        self.users.insert(user.key(), user.clone());
        self.current_user = Some(user);
    }

    pub fn hydrate_settings(&mut self, settings: UserSettings) {
        self.user_settings = Some(settings);
    }

    pub fn hydrate_read_states(&mut self, states: impl IntoIterator<Item = ReadState>) {
        for state in states {
            self.read_states.insert(
                EntityRef::new(state.channel_id, state.channel_domain.clone()),
                state,
            );
        }
    }

    pub fn hydrate_guilds(&mut self, guilds: impl IntoIterator<Item = Guild>) {
        for mut guild in guilds {
            for channel in std::mem::take(&mut guild.channels) {
                self.channels.insert(channel.key(), channel);
            }
            for role in std::mem::take(&mut guild.roles) {
                self.roles.insert(role.key(), role);
            }
            let key = guild.key();
            if guild.history_sync_status.is_none()
                && let Some(current) = self.guilds.get(&key)
            {
                guild
                    .history_sync_status
                    .clone_from(&current.history_sync_status);
                guild
                    .history_sync_error_code
                    .clone_from(&current.history_sync_error_code);
                guild.history_sync_retry_after_ms = current.history_sync_retry_after_ms;
                guild
                    .history_sync_resource
                    .clone_from(&current.history_sync_resource);
            }
            self.guilds.insert(key, guild);
        }
    }

    pub fn hydrate_channels(&mut self, channels: impl IntoIterator<Item = Channel>) {
        for channel in channels {
            self.channels.insert(channel.key(), channel);
        }
    }

    pub fn hydrate_messages(&mut self, channel: &EntityRef, messages: Vec<Message>) {
        self.merge_message_window(channel, messages, MessageWindowEdge::Newest);
    }

    pub fn hydrate_older_messages(&mut self, channel: &EntityRef, messages: Vec<Message>) {
        self.merge_message_window(channel, messages, MessageWindowEdge::Oldest);
    }

    fn merge_message_window(
        &mut self,
        channel: &EntityRef,
        messages: Vec<Message>,
        retained_edge: MessageWindowEdge,
    ) {
        if self.inaccessible_channels.contains(channel) {
            return;
        }
        let mut keys = self
            .message_order
            .remove(channel)
            .unwrap_or_default()
            .into_iter()
            .collect::<HashSet<_>>();
        for message in messages {
            let key = message.key();
            self.messages.insert(key.clone(), message);
            keys.insert(key);
        }

        let mut order = keys
            .into_iter()
            .filter(|key| {
                self.messages
                    .get(key)
                    .is_some_and(|message| message.channel_key() == *channel)
            })
            .collect::<Vec<_>>();
        order.sort_by(|left, right| {
            let left_message = &self.messages[left];
            let right_message = &self.messages[right];
            left_message
                .created_at
                .cmp(&right_message.created_at)
                .then_with(|| left.cmp(right))
        });

        if order.len() > MAX_MESSAGES_PER_CHANNEL {
            let excess = order.len() - MAX_MESSAGES_PER_CHANNEL;
            let evicted = match retained_edge {
                MessageWindowEdge::Newest => order.drain(..excess).collect::<Vec<_>>(),
                MessageWindowEdge::Oldest => {
                    order.drain(order.len() - excess..).collect::<Vec<_>>()
                }
            };
            for key in evicted {
                self.messages.remove(&key);
            }
        }
        self.message_order
            .insert(channel.clone(), order.into_iter().collect());
    }

    pub fn enqueue_message(&mut self, pending: PendingMessage) {
        self.pending_messages
            .insert(pending.client_nonce.clone(), pending);
    }

    pub fn mark_message_queued(&mut self, nonce: &str) {
        if let Some(pending) = self.pending_messages.get_mut(nonce) {
            pending.state = PendingMessageState::Queued;
        }
    }

    pub fn fail_message(&mut self, nonce: &str, reason: String) {
        if let Some(pending) = self.pending_messages.get_mut(nonce) {
            pending.state = PendingMessageState::Failed;
            pending.failure_reason = Some(reason);
        }
    }

    /// Move a failed optimistic message back to the sending state without
    /// changing its nonce. The nonce is the idempotency key used by both the
    /// local API and federated delivery, so retries must never mint a new one.
    pub fn retry_message(&mut self, nonce: &str) -> Option<PendingMessage> {
        let pending = self.pending_messages.get_mut(nonce)?;
        pending.state = PendingMessageState::Sending;
        pending.failure_reason = None;
        Some(pending.clone())
    }

    #[must_use]
    pub fn channel_messages(&self, channel: &EntityRef) -> Vec<Message> {
        self.message_order
            .get(channel)
            .into_iter()
            .flatten()
            .filter_map(|key| self.messages.get(key).cloned())
            .collect()
    }

    /// Applies one ordered gateway envelope to the account state.
    ///
    /// # Errors
    ///
    /// Returns [`ReduceError`] when a recognized event carries a malformed
    /// payload. Unknown event names are preserved for forward compatibility.
    pub fn reduce(&mut self, envelope: GatewayEnvelope) -> Result<Reduction, ReduceError> {
        if let Some(sequence) = envelope.s {
            if self.sequence.is_some_and(|current| sequence != current + 1) {
                self.sequence = Some(sequence);
                return Ok(Reduction {
                    reconcile_required: true,
                    ..Reduction::default()
                });
            }
            self.sequence = Some(sequence);
        }
        let Some(event) = envelope.t.as_deref() else {
            return Ok(Reduction::default());
        };
        match event {
            "READY" => self.ready(envelope.d),
            "RESUMED" => self.resumed(envelope.d),
            "VOICE_TOKEN"
            | "FEDERATION_PEER_STATUS"
            | "THREAD_MEMBER_UPDATE"
            | "THREAD_MEMBERS_UPDATE" => Ok(Reduction {
                changed: true,
                ..Reduction::default()
            }),
            "ATTACHMENT_UPDATE" => self.update_attachment(envelope.d),
            "DM_OPEN_REJECTED" => Self::reject_dm_open(envelope.d),
            "GUILD_MEMBERS_CHUNK" => self.upsert_member_chunk(envelope.d),
            "GUILD_MEMBER_LIST_UPDATE" => self.apply_member_list_update(envelope.d),
            "MESSAGE_CREATE" => self.upsert_message(envelope.d),
            "MESSAGE_UPDATE" => self.update_message(&envelope.d),
            "MESSAGE_DELETE" => self.delete_message(&envelope.d),
            "MESSAGE_DELETE_BULK" => self.delete_messages_bulk(&envelope.d),
            "MESSAGE_REACTION_ADD" => self.update_reaction(&envelope.d, true),
            "MESSAGE_REACTION_REMOVE" => self.update_reaction(&envelope.d, false),
            "MESSAGE_REACTION_REMOVE_ALL" => self.clear_reactions(&envelope.d, false),
            "MESSAGE_REACTION_REMOVE_EMOJI" => self.clear_reactions(&envelope.d, true),
            "MESSAGE_PIN_UPDATE" | "CHANNEL_PINS_UPDATE" => self.update_pin(&envelope.d),
            "MESSAGE_POLL_VOTE_ADD" => self.update_poll_vote(&envelope.d, true),
            "MESSAGE_POLL_VOTE_REMOVE" => self.update_poll_vote(&envelope.d, false),
            "CHANNEL_CREATE" | "CHANNEL_UPDATE" | "CHANNEL_ACCESS_GRANTED" => {
                self.upsert_channel(envelope.d)
            }
            "CHANNEL_PERMISSION_UPDATE" => self.update_channel_permissions(envelope.d),
            "CHANNEL_DELETE" | "CHANNEL_ACCESS_REVOKED" => self.remove_channel(&envelope.d),
            "THREAD_CREATE" | "THREAD_UPDATE" => self.upsert_thread(envelope.d),
            "THREAD_DELETE" => self.remove_thread(&envelope.d),
            "THREAD_LIST_SYNC" => self.sync_threads(envelope.d),
            "GUILD_CREATE" | "GUILD_UPDATE" | "GUILD_AVAILABILITY_UPDATE" => {
                self.upsert_guild(envelope.d)
            }
            "GUILD_DELETE" => self.remove_guild(&envelope.d),
            // The shared web UI owns guild-folder and per-guild privacy presentation.
            // Recognize account-scoped dispatches so native protocol health does not
            // treat valid cross-device preference updates as unknown events.
            "GUILD_NAVIGATION_UPDATE" | "GUILD_PRIVACY_SETTINGS_UPDATE" => Ok(Reduction::default()),
            "GUILD_NOTIFICATION_SETTINGS_UPDATE" => {
                self.update_guild_notification_settings(envelope.d)
            }
            "GUILD_HISTORY_SYNC_UPDATE" => self.update_guild_history_sync(envelope.d),
            "GUILD_ROLE_CREATE" | "GUILD_ROLE_UPDATE" => self.upsert_role(envelope.d),
            "GUILD_ROLE_DELETE" => self.remove_role(&envelope.d),
            "GUILD_MEMBER_ADD" | "GUILD_MEMBER_UPDATE" => self.upsert_member(envelope.d),
            "GUILD_MEMBER_REMOVE" => self.remove_member(&envelope.d),
            "PRESENCE_UPDATE" => self.upsert_presence(envelope.d),
            "TYPING_START" => self.upsert_typing(envelope.d),
            "VOICE_STATE_UPDATE" | "VOICE_CHANNEL_MOVE" => self.upsert_voice(&envelope.d),
            "READ_STATE_UPDATE" => self.upsert_read_state(envelope.d),
            "USER_UPDATE" => self.upsert_user_or_relationship(envelope.d),
            "MESSAGE_SEND_REJECTED" => self.reject_message(envelope.d),
            "MESSAGE_DELIVERY_UPDATE" => self.update_delivery(envelope.d),
            "GUILD_EMOJI_CREATE" => self.upsert_emoji(envelope.d),
            "GUILD_EMOJI_DELETE" => self.remove_emoji(&envelope.d),
            "CALL_CREATE" | "CALL_RING" | "CALL_ACCEPT" | "CALL_DECLINE" => {
                self.upsert_call(envelope.d)
            }
            "CALL_END" => self.end_call(envelope.d),
            unknown => Ok(Reduction {
                unknown_event: Some(unknown.to_owned()),
                ..Reduction::default()
            }),
        }
    }

    fn update_guild_notification_settings(
        &mut self,
        value: Value,
    ) -> Result<Reduction, ReduceError> {
        #[derive(Deserialize)]
        struct GuildNotificationSettingsDispatch {
            guild_id: kaede_protocol::Snowflake,
            guild_domain: kaede_protocol::Domain,
            level: String,
            #[serde(default)]
            muted: bool,
            #[serde(default)]
            mute_expires_at: Option<chrono::DateTime<chrono::Utc>>,
        }
        let update: GuildNotificationSettingsDispatch = decode(value)?;
        let guild_ref = EntityRef::new(update.guild_id, update.guild_domain);
        self.guild_notification_levels
            .insert(guild_ref.clone(), update.level);
        if update.muted
            && update
                .mute_expires_at
                .is_none_or(|expires| expires > chrono::Utc::now())
        {
            self.guild_muted.insert(guild_ref, update.mute_expires_at);
        } else {
            self.guild_muted.remove(&guild_ref);
        }
        Ok(Reduction {
            changed: true,
            ..Reduction::default()
        })
    }

    fn upsert_typing(&mut self, value: Value) -> Result<Reduction, ReduceError> {
        #[derive(Deserialize)]
        struct TypingStart {
            channel_id: kaede_protocol::Snowflake,
            channel_domain: kaede_protocol::Domain,
            user_id: kaede_protocol::Snowflake,
            user_domain: kaede_protocol::Domain,
        }
        let typing: TypingStart = decode(value)?;
        self.typing.insert(
            (
                EntityRef::new(typing.channel_id, typing.channel_domain),
                EntityRef::new(typing.user_id, typing.user_domain),
            ),
            chrono::Utc::now(),
        );
        Ok(Reduction {
            changed: true,
            ..Reduction::default()
        })
    }

    fn ready(&mut self, value: Value) -> Result<Reduction, ReduceError> {
        #[derive(serde::Deserialize)]
        struct Ready {
            session_id: String,
            user: User,
            #[serde(default)]
            guilds: Vec<Guild>,
            #[serde(default)]
            dm_channels: Vec<Channel>,
            #[serde(default)]
            presences: Vec<Presence>,
            #[serde(default)]
            read_states: Vec<ReadState>,
        }
        let ready: Ready = decode(value)?;
        self.session_id = Some(ready.session_id);
        self.current_user = Some(ready.user.clone());
        self.users.insert(ready.user.key(), ready.user);
        self.hydrate_guilds(ready.guilds);
        for channel in ready.dm_channels {
            self.channels.insert(channel.key(), channel);
        }
        self.presences.clear();
        for presence in ready.presences {
            self.presences.insert(
                EntityRef::new(presence.user_id, presence.user_domain.clone()),
                presence,
            );
        }
        for read_state in ready.read_states {
            self.read_states.insert(
                EntityRef::new(read_state.channel_id, read_state.channel_domain.clone()),
                read_state,
            );
        }
        Ok(Reduction {
            changed: true,
            ..Reduction::default()
        })
    }

    fn resumed(&mut self, value: Value) -> Result<Reduction, ReduceError> {
        #[derive(serde::Deserialize)]
        struct Resumed {
            #[serde(default)]
            presences: Option<Vec<Presence>>,
        }
        let resumed: Resumed = decode(value)?;
        if let Some(presences) = resumed.presences {
            for presence in presences {
                self.presences.insert(
                    EntityRef::new(presence.user_id, presence.user_domain.clone()),
                    presence,
                );
            }
        }
        Ok(Reduction {
            changed: true,
            ..Reduction::default()
        })
    }

    fn upsert_message(&mut self, value: Value) -> Result<Reduction, ReduceError> {
        let message: Message = decode(value)?;
        let key = message.key();
        let channel = message.channel_key();
        if self.inaccessible_channels.contains(&channel) {
            return Ok(Reduction::default());
        }
        if let Some(nonce) = message.client_nonce.as_ref() {
            self.pending_messages.remove(nonce);
        }
        self.messages.insert(key.clone(), message);
        let order = self.message_order.entry(channel).or_default();
        if !order.contains(&key) {
            order.push_back(key);
        }
        while order.len() > MAX_MESSAGES_PER_CHANNEL {
            if let Some(oldest) = order.pop_front() {
                self.messages.remove(&oldest);
            }
        }
        Ok(Reduction {
            changed: true,
            ..Reduction::default()
        })
    }

    fn update_message(&mut self, value: &Value) -> Result<Reduction, ReduceError> {
        // Content edits carry a complete message payload. Pin and reaction
        // updates deliberately carry only a composite message identity plus
        // the changed relationship, so they must not invalidate the gateway
        // stream merely because they are not full Message objects.
        if let Ok(message) = serde_json::from_value::<Message>(value.clone()) {
            return self
                .upsert_message(serde_json::to_value(message).map_err(ReduceError::Payload)?);
        }

        let key = entity_ref(value)?;
        if let Some(message) = self.messages.get_mut(&key)
            && let Some(pinned) = value.get("pinned")
        {
            message.pinned =
                serde_json::from_value(pinned.clone()).map_err(ReduceError::Payload)?;
            if !message.pinned {
                message.pinned_at = None;
            }
        }
        Ok(Reduction {
            changed: self.messages.contains_key(&key),
            reconcile_required: !self.messages.contains_key(&key),
            ..Reduction::default()
        })
    }

    fn delete_messages_bulk(&mut self, value: &Value) -> Result<Reduction, ReduceError> {
        #[derive(Deserialize)]
        struct DeletedRef {
            id: kaede_protocol::Snowflake,
            origin_domain: kaede_protocol::Domain,
        }
        #[derive(Deserialize)]
        struct BulkDelete {
            ids: Vec<DeletedRef>,
            channel_id: kaede_protocol::Snowflake,
            channel_domain: kaede_protocol::Domain,
        }
        let update: BulkDelete = decode(value.clone())?;
        let channel = EntityRef::new(update.channel_id, update.channel_domain);
        let mut changed = false;
        for item in update.ids {
            let key = EntityRef::new(item.id, item.origin_domain);
            if self
                .messages
                .get(&key)
                .is_some_and(|message| message.channel_key() != channel)
            {
                return Err(ReduceError::MissingField(
                    "bulk delete message/channel linkage".to_owned(),
                ));
            }
            changed |= self.messages.remove(&key).is_some();
            self.link_previews.remove(&key);
            if let Some(order) = self.message_order.get_mut(&channel) {
                order.retain(|candidate| candidate != &key);
            }
        }
        Ok(Reduction {
            changed,
            ..Reduction::default()
        })
    }

    fn update_reaction(&mut self, value: &Value, added: bool) -> Result<Reduction, ReduceError> {
        #[derive(Deserialize)]
        struct ReactionUpdate {
            user_id: kaede_protocol::Snowflake,
            user_domain: kaede_protocol::Domain,
            reaction: String,
        }
        let update: ReactionUpdate = decode(value.clone())?;
        if update.reaction.is_empty() {
            return Err(ReduceError::MissingField("reaction".to_owned()));
        }
        // Reaction payloads intentionally include both the canonical
        // `message_*` fields and the legacy `id`/`origin_domain` aliases.
        // Resolve the composite reference explicitly so serde does not reject
        // the two aliases as a duplicate field.
        let key = message_event_ref(value)?;
        let Some(message) = self.messages.get_mut(&key) else {
            return Ok(Reduction::default());
        };
        let count = message
            .reaction_counts
            .get(&update.reaction)
            .copied()
            .unwrap_or_default();
        if added {
            message
                .reaction_counts
                .insert(update.reaction.clone(), count.saturating_add(1));
        } else if count <= 1 {
            message.reaction_counts.remove(&update.reaction);
        } else {
            message
                .reaction_counts
                .insert(update.reaction.clone(), count - 1);
        }
        let actor = EntityRef::new(update.user_id, update.user_domain);
        if self
            .current_user
            .as_ref()
            .is_some_and(|current| current.key() == actor)
        {
            message
                .reacted_emoji
                .retain(|emoji| emoji != &update.reaction);
            if added {
                message.reacted_emoji.push(update.reaction);
            }
        }
        Ok(Reduction {
            changed: true,
            ..Reduction::default()
        })
    }

    fn clear_reactions(
        &mut self,
        value: &Value,
        one_emoji: bool,
    ) -> Result<Reduction, ReduceError> {
        let key = message_event_ref(value)?;
        let Some(message) = self.messages.get_mut(&key) else {
            return Ok(Reduction::default());
        };
        if one_emoji {
            let reaction = value
                .get("reaction")
                .and_then(Value::as_str)
                .filter(|reaction| !reaction.is_empty())
                .ok_or_else(|| ReduceError::MissingField("reaction".to_owned()))?;
            message.reaction_counts.remove(reaction);
            message.reacted_emoji.retain(|emoji| emoji != reaction);
        } else {
            message.reaction_counts.clear();
            message.reacted_emoji.clear();
        }
        Ok(Reduction {
            changed: true,
            ..Reduction::default()
        })
    }

    fn update_pin(&mut self, value: &Value) -> Result<Reduction, ReduceError> {
        if value.get("message_id").is_none() && value.get("id").is_none() {
            return Ok(Reduction::default());
        }
        let key = message_event_ref(value)?;
        let Some(message) = self.messages.get_mut(&key) else {
            return Ok(Reduction::default());
        };
        if let (Some(channel_id), Some(channel_domain)) =
            (value.get("channel_id"), value.get("channel_domain"))
        {
            let channel = EntityRef::new(
                serde_json::from_value(channel_id.clone()).map_err(ReduceError::Payload)?,
                serde_json::from_value(channel_domain.clone()).map_err(ReduceError::Payload)?,
            );
            if message.channel_key() != channel {
                return Err(ReduceError::MissingField(
                    "pin message/channel linkage".to_owned(),
                ));
            }
        }
        let pinned = value
            .get("pinned")
            .map(|raw| serde_json::from_value(raw.clone()).map_err(ReduceError::Payload))
            .transpose()?
            .unwrap_or(message.pinned);
        message.pinned = pinned;
        if !pinned {
            message.pinned_at = None;
        }
        Ok(Reduction {
            changed: true,
            ..Reduction::default()
        })
    }

    fn update_poll_vote(&mut self, value: &Value, added: bool) -> Result<Reduction, ReduceError> {
        #[derive(Deserialize)]
        struct PollVoteUpdate {
            message_id: kaede_protocol::Snowflake,
            message_domain: kaede_protocol::Domain,
            user_id: kaede_protocol::Snowflake,
            user_domain: kaede_protocol::Domain,
            answer_id: u64,
        }
        let update: PollVoteUpdate = decode(value.clone())?;
        if update.answer_id == 0 {
            return Err(ReduceError::MissingField("positive answer_id".to_owned()));
        }
        let key = EntityRef::new(update.message_id, update.message_domain);
        let Some(message) = self.messages.get_mut(&key) else {
            return Ok(Reduction::default());
        };
        let Some(poll) = message.poll.as_mut() else {
            return Ok(Reduction::default());
        };
        let counts = poll
            .get_mut("results")
            .and_then(Value::as_object_mut)
            .and_then(|results| results.get_mut("answer_counts"))
            .and_then(Value::as_array_mut)
            .ok_or_else(|| ReduceError::MissingField("poll results.answer_counts".to_owned()))?;
        let current_user = self.current_user.as_ref().map(User::key);
        let actor = EntityRef::new(update.user_id, update.user_domain);
        let Some(count) = counts
            .iter_mut()
            .find(|count| count.get("id").and_then(Value::as_u64) == Some(update.answer_id))
        else {
            return Err(ReduceError::MissingField("poll answer count".to_owned()));
        };
        let object = count
            .as_object_mut()
            .ok_or_else(|| ReduceError::MissingField("poll answer count".to_owned()))?;
        let previous = object
            .get("count")
            .and_then(Value::as_u64)
            .unwrap_or_default();
        object.insert(
            "count".to_owned(),
            Value::from(if added {
                previous.saturating_add(1)
            } else {
                previous.saturating_sub(1)
            }),
        );
        if current_user.as_ref() == Some(&actor) {
            object.insert("me_voted".to_owned(), Value::Bool(added));
        }
        Ok(Reduction {
            changed: true,
            ..Reduction::default()
        })
    }

    fn reject_message(&mut self, value: Value) -> Result<Reduction, ReduceError> {
        #[derive(serde::Deserialize)]
        struct Rejection {
            client_nonce: String,
            #[serde(default)]
            code: String,
            reason: Option<String>,
        }
        let rejection: Rejection = decode(value)?;
        let reason = rejection
            .reason
            .unwrap_or_else(|| match rejection.code.as_str() {
                "MEMBER_TIMED_OUT" => "You are timed out in this guild.".to_owned(),
                "MISSING_PERMISSIONS" | "FORBIDDEN" => {
                    "You no longer have permission to send messages here.".to_owned()
                }
                "KAED_FED_IDENTITY_STORAGE_QUOTA_EXCEEDED"
                | "FEDERATION_IDENTITY_STORAGE_QUOTA_EXCEEDED" => (
                    "The receiving instance cannot retain another remote account record, so this message was not delivered. Try again later or contact that instance’s administrator."
                )
                    .to_owned(),
                "KAED_FED_INSTANCE_STORAGE_QUOTA_EXCEEDED"
                | "FEDERATION_INSTANCE_STORAGE_QUOTA_EXCEEDED" => (
                    "The receiving instance cannot retain another remote server namespace, so this message was not delivered. Try again later or contact that instance’s administrator."
                )
                    .to_owned(),
                _ => "The remote instance rejected this message.".to_owned(),
            });
        self.fail_message(&rejection.client_nonce, reason);
        Ok(Reduction {
            changed: true,
            ..Reduction::default()
        })
    }

    fn update_delivery(&mut self, value: Value) -> Result<Reduction, ReduceError> {
        #[derive(serde::Deserialize)]
        struct Delivery {
            message_id: kaede_protocol::Snowflake,
            message_domain: kaede_protocol::Domain,
            status: String,
            code: Option<String>,
        }
        let delivery: Delivery = decode(value)?;
        let user_error = (delivery.status == "failed")
            .then(|| delivery.code.as_deref().and_then(delivery_failure_message))
            .flatten()
            .map(str::to_owned);
        let key = EntityRef::new(delivery.message_id, delivery.message_domain);
        if let Some(message) = self.messages.get_mut(&key) {
            message.delivery_status = Some(delivery.status);
            message.delivery_error_code = if matches!(
                message.delivery_status.as_deref(),
                Some("failed" | "retrying")
            ) {
                delivery.code.clone()
            } else {
                None
            };
            if delivery.code.is_some() && message.delivery_status.as_deref() == Some("failed") {
                message.flags |= 1_u64 << 63;
            }
        }
        Ok(Reduction {
            changed: true,
            user_error,
            ..Reduction::default()
        })
    }

    fn update_attachment(&mut self, value: Value) -> Result<Reduction, ReduceError> {
        #[derive(Deserialize)]
        struct Update {
            message_id: kaede_protocol::Snowflake,
            message_domain: kaede_protocol::Domain,
            attachment: crate::Attachment,
        }
        let update: Update = decode(value)?;
        let message = EntityRef::new(update.message_id, update.message_domain);
        let Some(message) = self.messages.get_mut(&message) else {
            // The message may be outside the bounded local window. Its final
            // attachment state will be present when that page is fetched.
            return Ok(Reduction::default());
        };
        let attachment = update.attachment;
        if let Some(existing) = message.attachments.iter_mut().find(|candidate| {
            candidate.id == attachment.id && candidate.origin_domain == attachment.origin_domain
        }) {
            *existing = attachment;
        } else {
            message.attachments.push(attachment);
        }
        Ok(Reduction {
            changed: true,
            ..Reduction::default()
        })
    }

    fn reject_dm_open(value: Value) -> Result<Reduction, ReduceError> {
        #[derive(Deserialize)]
        struct Rejection {
            #[allow(dead_code)]
            pair_key: String,
            code: String,
        }
        let rejection: Rejection = decode(value)?;
        let message = match rejection.code.as_str() {
            "DM_BLOCKED" => "This person is not accepting direct messages from you.",
            "DM_PRIVACY_DENIED" | "CANNOT_DM_USER" => {
                "This person’s privacy settings do not allow this direct message."
            }
            "KAED_FED_IDENTITY_STORAGE_QUOTA_EXCEEDED"
            | "FEDERATION_IDENTITY_STORAGE_QUOTA_EXCEEDED" => {
                "This direct message could not be opened because the receiving instance has reached its remote-account storage limit. Try again later or contact its administrator."
            }
            "KAED_FED_INSTANCE_STORAGE_QUOTA_EXCEEDED"
            | "FEDERATION_INSTANCE_STORAGE_QUOTA_EXCEEDED" => {
                "This direct message could not be opened because the receiving instance has reached its remote-server storage limit. Try again later or contact its administrator."
            }
            "KAED_FED_DELIVERY_EXPIRED" => {
                "The remote instance did not accept this direct-message request before the delivery window ended. Try opening it again later."
            }
            "KAED_FED_EVENT_TOO_LARGE" => {
                "This direct-message request was too large to send between instances."
            }
            _ => "The direct-message request was rejected by the recipient’s home instance.",
        };
        Ok(Reduction {
            user_error: Some(message.to_owned()),
            ..Reduction::default()
        })
    }

    fn upsert_member_chunk(&mut self, value: Value) -> Result<Reduction, ReduceError> {
        #[derive(Deserialize)]
        struct Chunk {
            members: Vec<Member>,
        }
        let chunk: Chunk = decode(value)?;
        for member in chunk.members {
            self.insert_member(member);
        }
        Ok(Reduction {
            changed: true,
            ..Reduction::default()
        })
    }

    fn apply_member_list_update(&mut self, value: Value) -> Result<Reduction, ReduceError> {
        #[derive(Deserialize)]
        struct MemberList {
            ops: Vec<MemberListOperation>,
        }
        #[derive(Deserialize)]
        struct MemberListOperation {
            op: String,
            #[serde(default)]
            items: Vec<Member>,
        }
        let update: MemberList = decode(value)?;
        let mut changed = false;
        for operation in update.ops {
            if operation.op != "SYNC" {
                continue;
            }
            for member in operation.items {
                self.insert_member(member);
                changed = true;
            }
        }
        Ok(Reduction {
            changed,
            ..Reduction::default()
        })
    }

    fn insert_member(&mut self, member: Member) {
        let guild = EntityRef::new(member.guild_id, member.guild_domain.clone());
        let user = member.user.key();
        self.users.insert(user.clone(), member.user.clone());
        self.members.insert((guild, user), member);
    }

    fn delete_message(&mut self, value: &Value) -> Result<Reduction, ReduceError> {
        let key = entity_ref(value)?;
        self.messages.remove(&key);
        self.link_previews.remove(&key);
        for order in self.message_order.values_mut() {
            order.retain(|candidate| candidate != &key);
        }
        Ok(Reduction {
            changed: true,
            ..Reduction::default()
        })
    }

    fn upsert_channel(&mut self, value: Value) -> Result<Reduction, ReduceError> {
        let channel: Channel = decode(value)?;
        let key = channel.key();
        self.inaccessible_channels.remove(&key);
        self.channels.insert(key, channel);
        Ok(Reduction {
            changed: true,
            ..Reduction::default()
        })
    }

    fn update_channel_permissions(&mut self, value: Value) -> Result<Reduction, ReduceError> {
        #[derive(Deserialize)]
        struct PermissionUpdate {
            channel_id: kaede_protocol::Snowflake,
            channel_domain: kaede_protocol::Domain,
            permissions: kaede_protocol::PermissionBits,
        }
        let update: PermissionUpdate = decode(value)?;
        let key = EntityRef::new(update.channel_id, update.channel_domain);
        let Some(channel) = self.channels.get_mut(&key) else {
            return Ok(Reduction::default());
        };
        channel.permissions = update.permissions;
        Ok(Reduction {
            changed: true,
            ..Reduction::default()
        })
    }

    fn upsert_thread(&mut self, value: Value) -> Result<Reduction, ReduceError> {
        let channel = value
            .get("channel")
            .or_else(|| value.get("thread"))
            .cloned()
            .unwrap_or(value);
        self.upsert_channel(channel)
    }

    fn remove_thread(&mut self, value: &Value) -> Result<Reduction, ReduceError> {
        let channel = value
            .get("channel")
            .or_else(|| value.get("thread"))
            .unwrap_or(value);
        self.remove_channel(channel)
    }

    fn sync_threads(&mut self, value: Value) -> Result<Reduction, ReduceError> {
        #[derive(Deserialize)]
        struct ThreadSync {
            #[serde(default)]
            threads: Vec<Channel>,
        }
        let update: ThreadSync = decode(value)?;
        let changed = !update.threads.is_empty();
        self.hydrate_channels(update.threads);
        Ok(Reduction {
            changed,
            ..Reduction::default()
        })
    }

    fn remove_channel(&mut self, value: &Value) -> Result<Reduction, ReduceError> {
        let key = entity_ref(value)?;
        self.channels.remove(&key);
        self.inaccessible_channels.insert(key.clone());
        self.pending_messages
            .retain(|_, message| message.channel != key);
        if let Some(messages) = self.message_order.remove(&key) {
            for message in messages {
                self.messages.remove(&message);
                self.link_previews.remove(&message);
            }
        }
        Ok(Reduction {
            changed: true,
            purge_channels: vec![key],
            ..Reduction::default()
        })
    }

    fn upsert_guild(&mut self, value: Value) -> Result<Reduction, ReduceError> {
        let guild: Guild = decode(value)?;
        self.hydrate_guilds([guild]);
        Ok(Reduction {
            changed: true,
            ..Reduction::default()
        })
    }

    fn update_guild_history_sync(&mut self, value: Value) -> Result<Reduction, ReduceError> {
        #[derive(Deserialize)]
        struct Update {
            guild_id: kaede_protocol::Snowflake,
            guild_domain: kaede_protocol::Domain,
            status: String,
            #[serde(default)]
            code: Option<String>,
            #[serde(default)]
            retry_after_ms: Option<u64>,
            #[serde(default)]
            resource: Option<String>,
        }
        let update: Update = decode(value)?;
        if !matches!(
            update.status.as_str(),
            "syncing" | "retrying" | "ready" | "failed"
        ) {
            return Err(ReduceError::MissingField(
                "valid guild history sync status".to_owned(),
            ));
        }
        let key = EntityRef::new(update.guild_id, update.guild_domain);
        let Some(guild) = self.guilds.get_mut(&key) else {
            return Ok(Reduction::default());
        };
        guild.history_sync_status = Some(update.status.clone());
        guild.history_sync_error_code = if update.status == "ready" {
            None
        } else {
            update.code
        };
        guild.history_sync_retry_after_ms = if update.status == "retrying" {
            update.retry_after_ms
        } else {
            None
        };
        guild.history_sync_resource = if update.status == "failed" {
            update.resource
        } else {
            None
        };
        Ok(Reduction {
            changed: true,
            ..Reduction::default()
        })
    }

    fn remove_guild(&mut self, value: &Value) -> Result<Reduction, ReduceError> {
        let key = entity_ref(value)?;
        self.guilds.remove(&key);
        let channels: Vec<_> = self
            .channels
            .values()
            .filter(|channel| channel.guild_key().as_ref() == Some(&key))
            .map(Channel::key)
            .collect();
        let mut purged = Vec::new();
        for channel in channels {
            let reduction = self.remove_channel(&serde_json::json!({
                "id": channel.id,
                "origin_domain": channel.domain,
            }))?;
            purged.extend(reduction.purge_channels);
        }
        Ok(Reduction {
            changed: true,
            purge_channels: purged,
            ..Reduction::default()
        })
    }

    fn upsert_role(&mut self, value: Value) -> Result<Reduction, ReduceError> {
        let role: Role = decode(value)?;
        self.roles.insert(role.key(), role);
        Ok(Reduction {
            changed: true,
            ..Reduction::default()
        })
    }

    fn remove_role(&mut self, value: &Value) -> Result<Reduction, ReduceError> {
        self.roles.remove(&entity_ref(value)?);
        Ok(Reduction {
            changed: true,
            ..Reduction::default()
        })
    }

    fn upsert_member(&mut self, value: Value) -> Result<Reduction, ReduceError> {
        let member: Member = decode(value)?;
        self.insert_member(member);
        Ok(Reduction {
            changed: true,
            ..Reduction::default()
        })
    }

    fn remove_member(&mut self, value: &Value) -> Result<Reduction, ReduceError> {
        let guild = nested_entity_ref(value, "guild")?;
        let user = nested_entity_ref(value, "user")?;
        self.members.remove(&(guild, user));
        Ok(Reduction {
            changed: true,
            ..Reduction::default()
        })
    }

    fn upsert_presence(&mut self, value: Value) -> Result<Reduction, ReduceError> {
        let presence: Presence = decode(value)?;
        self.presences.insert(
            EntityRef::new(presence.user_id, presence.user_domain.clone()),
            presence,
        );
        Ok(Reduction {
            changed: true,
            ..Reduction::default()
        })
    }

    fn replace_voice_snapshot(
        &mut self,
        value: &Value,
        participants: &[Value],
    ) -> Result<Reduction, ReduceError> {
        let channel = EntityRef::new(
            serde_json::from_value(
                value
                    .get("channel_id")
                    .cloned()
                    .ok_or_else(|| ReduceError::MissingField("channel_id".to_owned()))?,
            )
            .map_err(ReduceError::Payload)?,
            serde_json::from_value(
                value
                    .get("channel_domain")
                    .cloned()
                    .ok_or_else(|| ReduceError::MissingField("channel_domain".to_owned()))?,
            )
            .map_err(ReduceError::Payload)?,
        );
        self.voice_states.retain(|_, current| {
            current.channel_id != Some(channel.id)
                || current.channel_domain.as_ref() != Some(&channel.domain)
        });
        for participant in participants {
            let mut normalized = participant
                .as_object()
                .cloned()
                .ok_or_else(|| ReduceError::MissingField("voice participant".to_owned()))?;
            normalized
                .entry("channel_domain".to_owned())
                .or_insert_with(|| Value::String(channel.domain.to_string()));
            if normalized
                .get("guild_id")
                .is_some_and(|guild| !guild.is_null())
            {
                let guild_domain = value
                    .get("guild_domain")
                    .or_else(|| value.get("channel_domain"))
                    .cloned()
                    .ok_or_else(|| ReduceError::MissingField("guild_domain".to_owned()))?;
                normalized
                    .entry("guild_domain".to_owned())
                    .or_insert(guild_domain);
            }
            let voice: VoiceState = decode(Value::Object(normalized))?;
            self.voice_states.insert(
                EntityRef::new(voice.user_id, voice.user_domain.clone()),
                voice,
            );
        }
        Ok(Reduction {
            changed: true,
            ..Reduction::default()
        })
    }

    fn upsert_voice(&mut self, value: &Value) -> Result<Reduction, ReduceError> {
        if let Some(raw_participants) = value.get("participants") {
            let participants = raw_participants
                .as_array()
                .ok_or_else(|| ReduceError::MissingField("voice participants".to_owned()))?;
            return self.replace_voice_snapshot(value, participants);
        }

        let user = EntityRef::new(
            serde_json::from_value(
                value
                    .get("user_id")
                    .cloned()
                    .ok_or_else(|| ReduceError::MissingField("user_id".to_owned()))?,
            )
            .map_err(ReduceError::Payload)?,
            serde_json::from_value(
                value
                    .get("user_domain")
                    .cloned()
                    .ok_or_else(|| ReduceError::MissingField("user_domain".to_owned()))?,
            )
            .map_err(ReduceError::Payload)?,
        );
        if value.get("connected").and_then(Value::as_bool) == Some(false)
            || value.get("channel_id").is_some_and(Value::is_null)
        {
            let changed = self.voice_states.remove(&user).is_some();
            return Ok(Reduction {
                changed,
                ..Reduction::default()
            });
        }

        let existing = self.voice_states.get(&user);
        if existing.is_none() && value.get("channel_id").is_none() {
            // A moderation-only delta for an occupant outside the local
            // snapshot is harmless; the next heartbeat will include it.
            return Ok(Reduction::default());
        }
        let mut normalized = existing
            .map(serde_json::to_value)
            .transpose()
            .map_err(ReduceError::Payload)?
            .and_then(|current| current.as_object().cloned())
            .unwrap_or_default();
        if let Some(state) = value.get("state").and_then(Value::as_object) {
            normalized.extend(state.clone());
        }
        if let Some(update) = value.as_object() {
            for (name, item) in update {
                if !matches!(
                    name.as_str(),
                    "state" | "participants" | "heartbeat" | "generated_at"
                ) {
                    normalized.insert(name.clone(), item.clone());
                }
            }
        }
        if normalized
            .get("channel_id")
            .is_some_and(|channel| !channel.is_null())
        {
            let fallback_domain = value
                .get("channel_domain")
                .or_else(|| value.get("guild_domain"))
                .cloned();
            if let Some(domain) = fallback_domain {
                normalized
                    .entry("channel_domain".to_owned())
                    .or_insert(domain);
            }
        }
        if normalized
            .get("guild_id")
            .is_some_and(|guild| !guild.is_null())
        {
            let fallback_domain = value
                .get("guild_domain")
                .or_else(|| value.get("channel_domain"))
                .cloned();
            if let Some(domain) = fallback_domain {
                normalized
                    .entry("guild_domain".to_owned())
                    .or_insert(domain);
            }
        }
        let voice: VoiceState = decode(Value::Object(normalized))?;
        self.voice_states.insert(user, voice);
        Ok(Reduction {
            changed: true,
            ..Reduction::default()
        })
    }

    fn upsert_call(&mut self, value: Value) -> Result<Reduction, ReduceError> {
        let call: Call = decode(value)?;
        if call.state == "ended" {
            self.calls.remove(&call.channel_key());
        } else {
            self.calls.insert(call.channel_key(), call);
        }
        Ok(Reduction {
            changed: true,
            ..Reduction::default()
        })
    }

    fn end_call(&mut self, value: Value) -> Result<Reduction, ReduceError> {
        let call: Call = decode(value)?;
        self.calls.remove(&call.channel_key());
        Ok(Reduction {
            changed: true,
            ..Reduction::default()
        })
    }

    fn upsert_read_state(&mut self, value: Value) -> Result<Reduction, ReduceError> {
        let read: ReadState = decode(value)?;
        self.read_states.insert(
            EntityRef::new(read.channel_id, read.channel_domain.clone()),
            read,
        );
        Ok(Reduction {
            changed: true,
            ..Reduction::default()
        })
    }

    fn upsert_user_or_relationship(&mut self, value: Value) -> Result<Reduction, ReduceError> {
        if let Some(relationship) = value.get("relationship") {
            #[derive(serde::Deserialize)]
            struct RelationshipUpdate {
                #[serde(rename = "type")]
                kind: String,
                user: User,
                #[serde(default)]
                error_code: Option<String>,
            }
            let update: RelationshipUpdate = decode(relationship.clone())?;
            let key = update.user.key();
            self.users.insert(key.clone(), update.user.clone());
            if update.kind == "none" {
                self.relationships.remove(&key);
            } else {
                self.relationships.insert(
                    key,
                    Relationship {
                        kind: update.kind,
                        user: update.user,
                        created_at: None,
                        updated_at: None,
                    },
                );
            }
            return Ok(Reduction {
                changed: true,
                user_error: update.error_code.as_deref().and_then(|code| {
                    match code {
                        "KAED_FED_RELATIONSHIP_REQUEST_QUOTA_EXCEEDED" => Some(
                            "The receiving instance cannot accept another pending friend request right now. Your request was not delivered."
                                .to_owned(),
                        ),
                        "KAED_FED_IDENTITY_STORAGE_QUOTA_EXCEEDED" => Some(
                            "The receiving instance cannot retain another remote account record, so your friend request was not delivered. Try again later or contact that instance's administrator."
                                .to_owned(),
                        ),
                        "KAED_FED_INSTANCE_STORAGE_QUOTA_EXCEEDED" => Some(
                            "The receiving instance cannot retain another remote server record, so your friend request was not delivered. Try again later or contact that instance's administrator."
                                .to_owned(),
                        ),
                        "KAED_FED_DELIVERY_EXPIRED" => Some(
                            "The remote instance did not accept this friend request before the delivery window ended. Try sending it again later."
                                .to_owned(),
                        ),
                        "KAED_FED_EVENT_TOO_LARGE" => Some(
                            "This friend request could not be sent because its federation event was too large."
                                .to_owned(),
                        ),
                        _ => None,
                    }
                }),
                ..Reduction::default()
            });
        }
        let user: User = decode(value)?;
        let key = user.key();
        if self
            .current_user
            .as_ref()
            .is_some_and(|current| current.key() == key)
        {
            self.current_user = Some(user.clone());
        }
        for message in self.messages.values_mut() {
            if message
                .author
                .as_ref()
                .is_some_and(|author| author.key() == key)
            {
                message.author = Some(user.clone());
            }
        }
        for member in self.members.values_mut() {
            if member.user.key() == key {
                member.user = user.clone();
            }
        }
        for channel in self.channels.values_mut() {
            for recipient in &mut channel.recipients {
                if recipient.key() == key {
                    *recipient = user.clone();
                }
            }
        }
        for relationship in self.relationships.values_mut() {
            if relationship.user.key() == key {
                relationship.user = user.clone();
            }
        }
        self.users.insert(key, user);
        Ok(Reduction {
            changed: true,
            ..Reduction::default()
        })
    }

    fn upsert_emoji(&mut self, value: Value) -> Result<Reduction, ReduceError> {
        let emoji: CustomEmoji = decode(value)?;
        self.emojis.insert(emoji.key(), emoji);
        Ok(Reduction {
            changed: true,
            ..Reduction::default()
        })
    }

    fn remove_emoji(&mut self, value: &Value) -> Result<Reduction, ReduceError> {
        self.emojis.remove(&entity_ref(value)?);
        Ok(Reduction {
            changed: true,
            ..Reduction::default()
        })
    }
}

fn delivery_failure_message(code: &str) -> Option<&'static str> {
    match code {
        "KAED_FED_DM_STORAGE_QUOTA_EXCEEDED" | "FEDERATED_DM_STORAGE_QUOTA_EXCEEDED" => Some(
            "The receiving instance reached its direct-message storage limit, so this message was not delivered. Retry later; if it continues, contact that instance's administrator.",
        ),
        "KAED_FED_INBOX_QUOTA_EXCEEDED" => Some(
            "The receiving instance reached its temporary federation-event limit, so this message was not delivered. Retry later.",
        ),
        "KAED_FED_OUTBOX_CAPACITY_EXCEEDED" => Some(
            "The receiving instance's outbound federation queue is full. Kaede will retry after queued work clears.",
        ),
        "KAED_FED_REPLICA_QUOTA_EXCEEDED" => Some(
            "The receiving instance paused this remote conversation because its replica cache is full. Retry later or contact that instance's administrator.",
        ),
        "KAED_FED_IDENTITY_STORAGE_QUOTA_EXCEEDED"
        | "FEDERATION_IDENTITY_STORAGE_QUOTA_EXCEEDED" => Some(
            "The receiving instance reached its remote-account storage limit, so this message was not delivered. Retry later or contact that instance's administrator.",
        ),
        "KAED_FED_INSTANCE_STORAGE_QUOTA_EXCEEDED"
        | "FEDERATION_INSTANCE_STORAGE_QUOTA_EXCEEDED" => Some(
            "The receiving instance reached its remote-server storage limit, so this message was not delivered. Retry later or contact that instance's administrator.",
        ),
        "KAED_FED_DELIVERY_EXPIRED" => Some(
            "The remote instance did not accept this message before the delivery window ended. Try sending it again later.",
        ),
        "KAED_FED_EVENT_TOO_LARGE" => Some(
            "This message is too large to send between instances. Reduce its size before trying again.",
        ),
        _ => None,
    }
}

fn decode<T: DeserializeOwned>(value: Value) -> Result<T, ReduceError> {
    serde_json::from_value(value).map_err(ReduceError::Payload)
}

fn entity_ref(value: &Value) -> Result<EntityRef, ReduceError> {
    let (id_name, domain_name) = if value.get("id").is_some() {
        ("id", "origin_domain")
    } else if value.get("channel_id").is_some() {
        ("channel_id", "channel_domain")
    } else if value.get("role_id").is_some() {
        ("role_id", "role_domain")
    } else {
        ("guild_id", "guild_domain")
    };
    let id = value
        .get(id_name)
        .ok_or_else(|| ReduceError::MissingField(id_name.to_owned()))?;
    let domain = value
        .get(domain_name)
        .ok_or_else(|| ReduceError::MissingField(domain_name.to_owned()))?;
    let id = serde_json::from_value(id.clone()).map_err(ReduceError::Payload)?;
    let domain = serde_json::from_value(domain.clone()).map_err(ReduceError::Payload)?;
    Ok(EntityRef::new(id, domain))
}

fn message_event_ref(value: &Value) -> Result<EntityRef, ReduceError> {
    let (id_name, domain_name) = if value.get("message_id").is_some() {
        ("message_id", "message_domain")
    } else {
        ("id", "origin_domain")
    };
    let id = value
        .get(id_name)
        .cloned()
        .ok_or_else(|| ReduceError::MissingField(id_name.to_owned()))?;
    let domain = value
        .get(domain_name)
        .cloned()
        .ok_or_else(|| ReduceError::MissingField(domain_name.to_owned()))?;
    Ok(EntityRef::new(
        serde_json::from_value(id).map_err(ReduceError::Payload)?,
        serde_json::from_value(domain).map_err(ReduceError::Payload)?,
    ))
}

fn nested_entity_ref(value: &Value, name: &str) -> Result<EntityRef, ReduceError> {
    value
        .get(name)
        .ok_or_else(|| ReduceError::MissingField(name.to_owned()))
        .and_then(entity_ref)
}

#[derive(Debug, Error)]
pub enum ReduceError {
    #[error("gateway payload is invalid: {0}")]
    Payload(serde_json::Error),
    #[error("gateway payload is missing {0}")]
    MissingField(String),
}

#[cfg(test)]
#[allow(clippy::expect_used, clippy::unwrap_used)]
mod tests {
    use super::*;
    use serde_json::json;

    fn dispatch(event: &str, sequence: u64, data: Value) -> GatewayEnvelope {
        GatewayEnvelope {
            op: 0,
            d: data,
            s: Some(sequence),
            t: Some(event.to_owned()),
        }
    }

    fn user(id: &str, domain: &str, username: &str) -> Value {
        json!({
            "id": id,
            "origin_domain": domain,
            "username": username,
            "display_name": null,
            "avatar_hash": null,
            "banner_hash": null,
            "bio": null,
            "custom_status": null
        })
    }

    fn member(id: &str, user_domain: &str) -> Value {
        json!({
            "user": user(id, user_domain, "member"),
            "guild_id": "3",
            "guild_domain": "guild.example",
            "nickname": null,
            "role_ids": [],
            "timed_out_until": null,
            "timeout_indefinite": false,
            "voice_flags": 0,
            "joined_at": null
        })
    }

    fn message() -> Value {
        json!({
            "id": "7",
            "origin_domain": "guild.example",
            "channel_id": "5",
            "channel_domain": "guild.example",
            "author_id": "9",
            "author_domain": "remote.example",
            "author": user("9", "remote.example", "author"),
            "content": "hello",
            "e2ee": null,
            "nonce": "client-nonce",
            "mentions": [],
            "attachments": [{
                "id": "11",
                "origin_domain": "guild.example",
                "filename": "photo.png",
                "content_type": "image/png",
                "size": 120,
                "scan_status": "pending",
                "width": null,
                "height": null,
                "blurhash": null,
                "variants": {}
            }],
            "flags": 0,
            "created_at": "2026-08-07T00:00:00Z",
            "edited_at": null,
            "message_type": 0,
            "referenced_message_id": null,
            "referenced_message_domain": null,
            "deleted_at": null,
            "delivery_status": null
        })
    }

    fn history_message(id: u64, origin_domain: &str) -> Message {
        let mut parsed: Message = serde_json::from_value(message()).expect("message fixture");
        parsed.id = id.to_string().parse().expect("message id");
        parsed.origin_domain = origin_domain.parse().expect("message domain");
        parsed
    }

    fn dm_channel(history_truncated: bool) -> Value {
        json!({
            "id": "5", "origin_domain": "home.example",
            "guild_id": null, "guild_domain": null,
            "type": 1, "name": null, "topic": null, "position": 0,
            "parent_id": null, "parent_domain": null, "permissions": "0",
            "permissions_synced": false, "rate_limit_per_user": 0,
            "federated_history_policy": null,
            "history_truncated": history_truncated,
            "history_retention": "rolling_replica_cache",
            "history_source": "remote.example",
            "history_remote_available": history_truncated,
            "oldest_available_message_ref": history_truncated.then(|| json!({
                "id": "7", "origin_domain": "remote.example"
            })),
            "history_degraded_code": history_truncated.then_some("FEDERATED_DM_HISTORY_TRUNCATED"),
            "last_message_id": "9", "last_message_domain": "remote.example",
            "version": null, "recipients": []
        })
    }

    fn guild() -> Guild {
        serde_json::from_value(json!({
            "id": "3", "origin_domain": "guild.example", "name": "Guild",
            "description": null, "icon_hash": null, "banner_hash": null,
            "owner_id": "9", "owner_domain": "guild.example",
            "permissions": "0", "permission_generation": "1",
            "history_policy_generation": "1", "federated_history_policy": "full_retained",
            "unavailable": false, "channels": [], "roles": []
        }))
        .expect("guild fixture")
    }

    #[test]
    fn ready_hydrates_the_dm_presence_snapshot() {
        let mut state = AppState::default();
        state
            .reduce(dispatch(
                "READY",
                0,
                json!({
                    "session_id": "session-1",
                    "user": user("7", "home.example", "cookie"),
                    "guilds": [],
                    "dm_channels": [],
                    "presences": [{
                        "user_id": "9",
                        "user_domain": "remote.example",
                        "status": "idle",
                        "custom_status": null
                    }],
                    "read_states": []
                }),
            ))
            .expect("ready payload");

        let peer: EntityRef = "9@remote.example".parse().expect("peer reference");
        assert_eq!(state.presences[&peer].status, crate::PresenceStatus::Idle);

        state
            .reduce(dispatch(
                "RESUMED",
                1,
                json!({
                    "session_id": "session-1",
                    "presences": [{
                        "user_id": "9",
                        "user_domain": "remote.example",
                        "status": "offline",
                        "custom_status": null
                    }]
                }),
            ))
            .expect("resumed payload");
        assert_eq!(
            state.presences[&peer].status,
            crate::PresenceStatus::Offline
        );
    }

    #[test]
    fn resolved_profile_update_replaces_every_visible_placeholder_projection() {
        let mut state = AppState::default();
        let mut placeholder = user("9", "remote.example", "history_deadbeef");
        placeholder["handle"] = json!("history_deadbeef@remote.example");
        placeholder["profile_resolved"] = json!(false);

        let mut message_value = message();
        message_value["author"] = placeholder.clone();
        state
            .reduce(dispatch("MESSAGE_CREATE", 1, message_value))
            .expect("placeholder message");

        let mut member_value = member("9", "remote.example");
        member_value["user"] = placeholder.clone();
        state
            .reduce(dispatch("GUILD_MEMBER_UPDATE", 2, member_value))
            .expect("placeholder member");

        let mut channel_value = dm_channel(false);
        channel_value["recipients"] = json!([placeholder.clone()]);
        state
            .reduce(dispatch("CHANNEL_CREATE", 3, channel_value))
            .expect("placeholder dm");
        state
            .reduce(dispatch(
                "USER_UPDATE",
                4,
                json!({
                    "relationship": {
                        "type": "friend",
                        "user": placeholder,
                    }
                }),
            ))
            .expect("placeholder relationship");

        let mut resolved = user("9", "remote.example", "maple");
        resolved["handle"] = json!("maple@remote.example");
        resolved["display_name"] = json!("Maple");
        resolved["profile_resolved"] = json!(true);
        state
            .reduce(dispatch("USER_UPDATE", 5, resolved))
            .expect("resolved profile");

        let user_ref: EntityRef = "9@remote.example".parse().expect("user reference");
        assert_eq!(state.users[&user_ref].label(), "Maple");
        assert_eq!(
            state
                .messages
                .values()
                .next()
                .and_then(|item| item.author.as_ref())
                .map(|user| user.username.as_str()),
            Some("maple")
        );
        assert_eq!(
            state
                .members
                .values()
                .next()
                .map(|item| item.user.username.as_str()),
            Some("maple")
        );
        assert_eq!(
            state.channels.values().next().expect("dm").recipients[0].username,
            "maple"
        );
        assert_eq!(state.relationships[&user_ref].user.username, "maple");
    }

    #[test]
    fn sequence_gap_requires_authoritative_reconciliation() {
        let mut state = AppState {
            sequence: Some(10),
            ..AppState::default()
        };
        let reduction = state
            .reduce(dispatch(
                "TYPING_START",
                12,
                json!({
                    "channel_id": "5",
                    "channel_domain": "home.example",
                    "user_id": "9",
                    "user_domain": "remote.example"
                }),
            ))
            .expect("valid envelope");
        assert!(reduction.reconcile_required);
        assert_eq!(state.sequence, Some(12));
        assert!(state.typing.is_empty());
    }

    #[test]
    fn older_history_is_prepend_sorted_and_composite_deduplicated() {
        let mut state = AppState::default();
        let channel: EntityRef = "5@guild.example".parse().expect("channel");
        // REST history pages are newest-first.
        state.hydrate_messages(
            &channel,
            vec![
                history_message(40, "guild.example"),
                history_message(30, "guild.example"),
            ],
        );
        let older_page = vec![
            history_message(20, "remote.example"),
            history_message(20, "guild.example"),
            history_message(10, "guild.example"),
        ];
        state.hydrate_older_messages(&channel, older_page.clone());
        state.hydrate_older_messages(&channel, older_page);

        let order = state.message_order[&channel]
            .iter()
            .map(ToString::to_string)
            .collect::<Vec<_>>();
        assert_eq!(
            order,
            [
                "10@guild.example",
                "20@guild.example",
                "20@remote.example",
                "30@guild.example",
                "40@guild.example",
            ]
        );
        assert_eq!(state.channel_messages(&channel).len(), 5);
    }

    #[test]
    fn bounded_older_history_keeps_the_new_cursor_edge() {
        let mut state = AppState::default();
        let channel: EntityRef = "5@guild.example".parse().expect("channel");
        state.hydrate_messages(
            &channel,
            (3..=MAX_MESSAGES_PER_CHANNEL as u64 + 2)
                .rev()
                .map(|id| history_message(id, "guild.example"))
                .collect(),
        );
        state.hydrate_older_messages(
            &channel,
            vec![
                history_message(2, "guild.example"),
                history_message(1, "guild.example"),
            ],
        );

        let order = &state.message_order[&channel];
        assert_eq!(order.len(), MAX_MESSAGES_PER_CHANNEL);
        assert_eq!(
            order.front().map(ToString::to_string).as_deref(),
            Some("1@guild.example")
        );
        assert_eq!(
            order.back().map(ToString::to_string).as_deref(),
            Some(format!("{MAX_MESSAGES_PER_CHANNEL}@guild.example").as_str())
        );
        assert!(
            !state.messages.contains_key(
                &format!("{}@guild.example", MAX_MESSAGES_PER_CHANNEL + 2)
                    .parse()
                    .expect("evicted newest message")
            )
        );
    }

    #[test]
    fn guild_history_retry_state_is_nonterminal_and_success_clears_it() {
        let mut state = AppState::default();
        state.hydrate_guilds([guild()]);

        let retrying = state
            .reduce(dispatch(
                "GUILD_HISTORY_SYNC_UPDATE",
                1,
                json!({
                    "guild_id": "3", "guild_domain": "guild.example",
                    "status": "retrying", "code": "KAED_FED_HISTORY_CAPACITY",
                    "retryable": true, "retry_after_ms": 60000
                }),
            ))
            .expect("history retry update");
        let guild_ref: EntityRef = "3@guild.example".parse().expect("guild reference");
        assert!(retrying.changed);
        assert_eq!(
            state.guilds[&guild_ref].history_sync_retry_after_ms,
            Some(60000)
        );
        assert_eq!(
            state.guilds[&guild_ref].history_sync_status.as_deref(),
            Some("retrying")
        );
        assert_eq!(
            state.guilds[&guild_ref].history_sync_error_code.as_deref(),
            Some("KAED_FED_HISTORY_CAPACITY")
        );

        state
            .reduce(dispatch(
                "GUILD_HISTORY_SYNC_UPDATE",
                2,
                json!({
                    "guild_id": "3", "guild_domain": "guild.example",
                    "status": "ready"
                }),
            ))
            .expect("history ready update");
        assert_eq!(
            state.guilds[&guild_ref].history_sync_status.as_deref(),
            Some("ready")
        );
        assert!(state.guilds[&guild_ref].history_sync_error_code.is_none());
        assert!(
            state.guilds[&guild_ref]
                .history_sync_retry_after_ms
                .is_none()
        );
    }

    #[test]
    fn typing_is_scoped_by_composite_channel_and_user() {
        let mut state = AppState::default();
        state
            .reduce(dispatch(
                "TYPING_START",
                1,
                json!({
                    "channel_id": "5",
                    "channel_domain": "home.example",
                    "user_id": "9",
                    "user_domain": "remote.example"
                }),
            ))
            .expect("typing payload");
        let channel: EntityRef = "5@home.example".parse().expect("channel reference");
        let user: EntityRef = "9@remote.example".parse().expect("user reference");
        assert!(state.typing.contains_key(&(channel, user)));
    }

    #[test]
    fn channel_update_merges_a_new_rolling_history_boundary_mid_session() {
        let mut state = AppState::default();
        state
            .reduce(dispatch("CHANNEL_CREATE", 1, dm_channel(false)))
            .expect("initial channel payload");
        state
            .reduce(dispatch("CHANNEL_UPDATE", 2, dm_channel(true)))
            .expect("history metadata update");
        let channel = "5@home.example"
            .parse::<EntityRef>()
            .expect("channel reference");
        let updated = &state.channels[&channel];
        assert!(updated.history_truncated);
        assert!(updated.history_remote_available);
        assert_eq!(
            updated
                .oldest_available_message_ref
                .as_ref()
                .map(ToString::to_string)
                .as_deref(),
            Some("7@remote.example")
        );
    }

    #[test]
    fn calls_are_scoped_to_their_composite_dm_channel() {
        let mut state = AppState::default();
        let call = json!({
            "id": "99",
            "channel_id": "7",
            "channel_domain": "home.example",
            "authority_domain": "remote.example",
            "room": "d.7.99",
            "state": "ringing",
            "created_at": 10,
            "ended_at": null,
            "caller": "1@home.example",
            "participants": ["1@home.example", "2@remote.example"]
        });
        state
            .reduce(dispatch("CALL_RING", 1, call.clone()))
            .expect("call payload");
        let channel = "7@home.example"
            .parse::<EntityRef>()
            .expect("channel reference");
        assert_eq!(
            state.calls.get(&channel).map(|call| call.id.get()),
            Some(99)
        );

        let mut ended = call;
        ended["state"] = json!("ended");
        ended["ended_at"] = json!(11);
        state
            .reduce(dispatch("CALL_END", 2, ended))
            .expect("terminal call payload");
        assert!(!state.calls.contains_key(&channel));
    }

    #[test]
    fn voice_leave_removes_ephemeral_occupancy() {
        let mut state = AppState::default();
        let joined = json!({
            "user_id": "5", "user_domain": "home.example",
            "guild_id": "3", "guild_domain": "home.example",
            "channel_id": "4", "channel_domain": "home.example",
            "self_mute": false, "self_deaf": false,
            "server_mute": false, "server_deaf": false
        });
        state
            .reduce(dispatch("VOICE_STATE_UPDATE", 1, joined.clone()))
            .expect("joined voice payload");
        let user = "5@home.example"
            .parse::<EntityRef>()
            .expect("user reference");
        assert!(state.voice_states.contains_key(&user));
        let mut left = joined;
        left["channel_id"] = Value::Null;
        left["channel_domain"] = Value::Null;
        state
            .reduce(dispatch("VOICE_STATE_UPDATE", 2, left))
            .expect("leave voice payload");
        assert!(!state.voice_states.contains_key(&user));
    }

    #[test]
    fn attachment_processing_updates_the_existing_message() {
        let mut state = AppState::default();
        state
            .reduce(dispatch("MESSAGE_CREATE", 1, message()))
            .expect("message payload");
        state
            .reduce(dispatch(
                "ATTACHMENT_UPDATE",
                2,
                json!({
                    "message_id": "7",
                    "message_domain": "guild.example",
                    "attachment": {
                        "id": "11",
                        "origin_domain": "guild.example",
                        "filename": "photo.png",
                        "content_type": "image/png",
                        "size": 120,
                        "scan_status": "clean",
                        "width": 640,
                        "height": 480,
                        "blurhash": "hash",
                        "variants": {"thumbnail_512": true}
                    }
                }),
            ))
            .expect("attachment update");
        let key: EntityRef = "7@guild.example".parse().expect("message reference");
        assert_eq!(state.messages.len(), 1);
        assert_eq!(state.messages[&key].attachments.len(), 1);
        let attachment = &state.messages[&key].attachments[0];
        assert_eq!(attachment.scan_status.as_deref(), Some("clean"));
        assert_eq!(attachment.width, Some(640));
    }

    #[test]
    fn dm_quota_delivery_failure_explains_that_the_receiving_instance_is_full() {
        let mut state = AppState::default();
        state
            .reduce(dispatch("MESSAGE_CREATE", 1, message()))
            .expect("message payload");

        let reduction = state
            .reduce(dispatch(
                "MESSAGE_DELIVERY_UPDATE",
                2,
                json!({
                    "message_id": "7",
                    "message_domain": "guild.example",
                    "status": "failed",
                    "code": "KAED_FED_DM_STORAGE_QUOTA_EXCEEDED"
                }),
            ))
            .expect("delivery update");

        let message = reduction
            .user_error
            .as_deref()
            .expect("actionable user error");
        assert!(message.contains("receiving instance"));
        assert!(message.contains("storage limit"));
        assert!(message.contains("not delivered"));
        let key: EntityRef = "7@guild.example".parse().expect("message reference");
        assert_eq!(
            state.messages[&key].delivery_status.as_deref(),
            Some("failed")
        );
    }

    #[test]
    fn retrying_quota_delivery_is_visible_and_clears_when_delivered() {
        let mut state = AppState::default();
        state
            .reduce(dispatch("MESSAGE_CREATE", 1, message()))
            .expect("message payload");
        let key: EntityRef = "7@guild.example".parse().expect("message reference");

        let retrying = state
            .reduce(dispatch(
                "MESSAGE_DELIVERY_UPDATE",
                2,
                json!({
                    "message_id": "7",
                    "message_domain": "guild.example",
                    "status": "retrying",
                    "code": "KAED_FED_DM_STORAGE_QUOTA_EXCEEDED"
                }),
            ))
            .expect("retrying delivery update");
        assert!(retrying.user_error.is_none());
        assert_eq!(
            state.messages[&key].delivery_status.as_deref(),
            Some("retrying")
        );
        assert_eq!(
            state.messages[&key].delivery_error_code.as_deref(),
            Some("KAED_FED_DM_STORAGE_QUOTA_EXCEEDED")
        );

        state
            .reduce(dispatch(
                "MESSAGE_DELIVERY_UPDATE",
                3,
                json!({
                    "message_id": "7",
                    "message_domain": "guild.example",
                    "status": "delivered"
                }),
            ))
            .expect("delivered update");
        assert_eq!(
            state.messages[&key].delivery_status.as_deref(),
            Some("delivered")
        );
        assert!(state.messages[&key].delivery_error_code.is_none());
    }

    #[test]
    fn partial_pin_update_preserves_the_cached_message() {
        let mut state = AppState::default();
        state
            .reduce(dispatch("MESSAGE_CREATE", 1, message()))
            .expect("message payload");

        let reduction = state
            .reduce(dispatch(
                "MESSAGE_UPDATE",
                2,
                json!({
                    "id": "7",
                    "origin_domain": "guild.example",
                    "pinned": true
                }),
            ))
            .expect("partial pin update");

        let key: EntityRef = "7@guild.example".parse().expect("message reference");
        assert!(reduction.changed);
        assert!(!reduction.reconcile_required);
        assert_eq!(state.messages[&key].content.as_deref(), Some("hello"));
        assert!(state.messages[&key].pinned);
    }

    #[test]
    fn aggregate_message_events_reconcile_composite_cached_state() {
        let mut state = AppState::default();
        state
            .reduce(dispatch("MESSAGE_CREATE", 1, message()))
            .expect("first message");
        let mut other = message();
        other["origin_domain"] = json!("other.example");
        state
            .reduce(dispatch("MESSAGE_CREATE", 2, other))
            .expect("same snowflake on another authority");

        state
            .reduce(dispatch(
                "MESSAGE_DELETE_BULK",
                3,
                json!({
                    "ids": [{"id": "7", "origin_domain": "guild.example"}],
                    "channel_id": "5",
                    "channel_domain": "guild.example",
                    "guild_id": "3",
                    "guild_domain": "guild.example"
                }),
            ))
            .expect("bulk delete");

        assert!(
            !state
                .messages
                .contains_key(&"7@guild.example".parse().expect("local message"))
        );
        assert!(
            state
                .messages
                .contains_key(&"7@other.example".parse().expect("remote message"))
        );
    }

    #[test]
    fn reaction_and_poll_events_update_only_the_matching_federated_actor() {
        for actor_domain in ["home.example", "other.example"] {
            let mut state = AppState::default();
            state.hydrate_identity(
                serde_json::from_value(user("9", "home.example", "viewer")).expect("current user"),
            );
            let mut initial = message();
            initial["poll"] = json!({
                "question": {"text": "Pick", "emoji": null},
                "answers": [
                    {"answer_id": 1, "poll_media": {"text": "A", "emoji": null}},
                    {"answer_id": 2, "poll_media": {"text": "B", "emoji": null}}
                ],
                "expiry": "2026-08-30T00:00:00Z",
                "allow_multiselect": false,
                "layout_type": 1,
                "results": {
                    "is_finalized": false,
                    "answer_counts": [
                        {"id": 1, "count": 0, "me_voted": false},
                        {"id": 2, "count": 1, "me_voted": false}
                    ]
                }
            });
            state
                .reduce(dispatch("MESSAGE_CREATE", 1, initial))
                .expect("poll message");
            let base = json!({
                "id": "7", "origin_domain": "guild.example",
                "message_id": "7", "message_domain": "guild.example",
                "channel_id": "5", "channel_domain": "guild.example",
                "user_id": "9", "user_domain": actor_domain
            });
            let mut reaction = base.clone();
            reaction["reaction"] = json!("👋");
            state
                .reduce(dispatch("MESSAGE_REACTION_ADD", 2, reaction))
                .expect("reaction add");
            let mut vote = base;
            vote["answer_id"] = json!(2);
            state
                .reduce(dispatch("MESSAGE_POLL_VOTE_ADD", 3, vote))
                .expect("poll vote");

            let key: EntityRef = "7@guild.example".parse().expect("message reference");
            let current = &state.messages[&key];
            assert_eq!(current.reaction_counts.get("👋"), Some(&1));
            assert_eq!(
                current.reacted_emoji,
                if actor_domain == "home.example" {
                    vec!["👋".to_owned()]
                } else {
                    vec![]
                }
            );
            let count = &current.poll.as_ref().expect("poll")["results"]["answer_counts"][1];
            assert_eq!(count["count"], 2);
            assert_eq!(count["me_voted"], actor_domain == "home.example");
        }
    }

    #[test]
    fn voice_snapshots_and_terminal_deltas_converge_without_full_user_payloads() {
        let mut state = AppState::default();
        state
            .reduce(dispatch(
                "VOICE_STATE_UPDATE",
                1,
                json!({
                    "guild_id": "3",
                    "channel_id": "4",
                    "channel_domain": "guild.example",
                    "heartbeat": true,
                    "participants": [{
                        "identity": "5@remote.example",
                        "user_id": "5",
                        "user_domain": "remote.example",
                        "room": "g.3.4",
                        "guild_id": "3",
                        "channel_id": "4",
                        "joined_at": 1,
                        "self_mute": false,
                        "self_deaf": false,
                        "server_mute": false,
                        "server_deaf": false
                    }]
                }),
            ))
            .expect("voice snapshot");
        let user: EntityRef = "5@remote.example".parse().expect("voice user");
        assert!(state.voice_states.contains_key(&user));

        state
            .reduce(dispatch(
                "VOICE_STATE_UPDATE",
                2,
                json!({
                    "guild_id": "3",
                    "channel_id": "4",
                    "channel_domain": "guild.example",
                    "user_id": "5",
                    "user_domain": "remote.example",
                    "connected": false
                }),
            ))
            .expect("voice leave");
        assert!(!state.voice_states.contains_key(&user));
    }

    #[test]
    fn member_chunks_preserve_federated_composite_identity() {
        let mut state = AppState::default();
        state
            .reduce(dispatch(
                "GUILD_MEMBERS_CHUNK",
                1,
                json!({
                    "guild_id": "3",
                    "guild_domain": "guild.example",
                    "members": [member("9", "alpha.example"), member("9", "beta.example")],
                    "chunk_index": 0
                }),
            ))
            .expect("member chunk");
        assert_eq!(state.members.len(), 2);
        assert!(state.members.contains_key(&(
            "3@guild.example".parse().expect("guild"),
            "9@alpha.example".parse().expect("alpha user")
        )));
        for domain in ["alpha.example", "beta.example"] {
            let key = (
                "3@guild.example".parse().expect("guild"),
                format!("9@{domain}").parse().expect("user"),
            );
            let member = state.members.get(&key).expect("qualified member");
            assert_eq!(member.user.id.to_string(), "9");
            assert_eq!(member.user.origin_domain.to_string(), domain);
        }
    }

    #[test]
    fn access_revocation_purges_loaded_and_optimistic_messages() {
        let mut state = AppState::default();
        state
            .reduce(dispatch("MESSAGE_CREATE", 1, message()))
            .expect("message payload");
        let channel: EntityRef = "5@guild.example".parse().expect("channel");
        let author: EntityRef = "9@remote.example".parse().expect("author");
        state.enqueue_message(PendingMessage {
            channel: channel.clone(),
            author,
            client_nonce: "pending".to_owned(),
            content: "pending".to_owned(),
            attachment_ids: Vec::new(),
            mention_user_ids: Vec::new(),
            referenced_message_id: None,
            created_at: chrono::Utc::now(),
            state: PendingMessageState::Sending,
            failure_reason: None,
        });
        let reduction = state
            .reduce(dispatch(
                "CHANNEL_ACCESS_REVOKED",
                2,
                json!({
                    "guild_id": "3",
                    "guild_domain": "guild.example",
                    "channel_id": "5",
                    "channel_domain": "guild.example"
                }),
            ))
            .expect("revocation");
        assert_eq!(reduction.purge_channels, vec![channel.clone()]);
        assert!(state.channel_messages(&channel).is_empty());
        assert!(state.pending_messages.is_empty());
        assert!(state.inaccessible_channels.contains(&channel));
    }

    #[test]
    fn asynchronous_dm_rejection_is_a_user_error_not_a_protocol_failure() {
        let mut state = AppState::default();
        let reduction = state
            .reduce(dispatch(
                "DM_OPEN_REJECTED",
                1,
                json!({"pair_key": "pair", "code": "DM_PRIVACY_DENIED"}),
            ))
            .expect("rejection payload");
        let message = reduction
            .user_error
            .as_deref()
            .expect("actionable user error");
        assert!(message.contains("privacy"));
        assert!(message.contains("direct message"));
        assert!(!reduction.reconcile_required);
    }

    #[test]
    fn dm_open_identity_capacity_rejection_explains_remote_storage_limit() {
        let mut state = AppState::default();
        let reduction = state
            .reduce(dispatch(
                "DM_OPEN_REJECTED",
                1,
                json!({
                    "pair_key": "pair",
                    "code": "KAED_FED_IDENTITY_STORAGE_QUOTA_EXCEEDED"
                }),
            ))
            .expect("capacity rejection payload");
        let message = reduction
            .user_error
            .as_deref()
            .expect("actionable user error");
        assert!(message.contains("receiving instance"));
        assert!(message.contains("remote-account"));
        assert!(message.contains("storage limit"));
    }

    #[test]
    fn relationship_capacity_rejection_removes_pending_state_and_explains_failure() {
        let mut state = AppState::default();
        let user = json!({
            "id": "8",
            "origin_domain": "remote.example",
            "username": "maple",
            "display_name": "Maple",
            "avatar_hash": null,
            "banner_hash": null,
            "bio": null,
            "custom_status": null,
            "profile_version": "1",
            "profile_resolved": true,
            "handle": "maple@remote.example"
        });
        state
            .reduce(dispatch(
                "USER_UPDATE",
                1,
                json!({"relationship": {"type": "pending_out", "user": user.clone()}}),
            ))
            .expect("pending relationship");
        let reduction = state
            .reduce(dispatch(
                "USER_UPDATE",
                2,
                json!({
                    "relationship": {
                        "type": "none",
                        "user": user,
                        "error_code": "KAED_FED_RELATIONSHIP_REQUEST_QUOTA_EXCEEDED"
                    }
                }),
            ))
            .expect("quota rejection");

        let key: EntityRef = "8@remote.example".parse().expect("remote user reference");
        assert!(!state.relationships.contains_key(&key));
        let message = reduction
            .user_error
            .as_deref()
            .expect("actionable user error");
        assert!(message.contains("receiving instance"));
        assert!(message.contains("friend request"));
        assert!(message.contains("not delivered"));
    }
}
