import 'dart:async';
import 'dart:convert';
import 'dart:developer';
import 'dart:io';
import 'dart:math';

import 'package:flutter/foundation.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:kaede_mobile/src/api/announcement_repository.dart';
import 'package:kaede_mobile/src/api/api_client.dart';
import 'package:kaede_mobile/src/api/kaede_repository.dart';
import 'package:kaede_mobile/src/api/media_urls.dart';
import 'package:kaede_mobile/src/api/public_forum_repository.dart';
import 'package:kaede_mobile/src/app/message_store.dart';
import 'package:kaede_mobile/src/app/providers.dart';
import 'package:kaede_mobile/src/auth/session_vault.dart';
import 'package:kaede_mobile/src/core/debug_log.dart';
import 'package:kaede_mobile/src/core/errors.dart';
import 'package:kaede_mobile/src/core/refs.dart';
import 'package:kaede_mobile/src/domain/client_preferences.dart';
import 'package:kaede_mobile/src/domain/content_safety.dart';
import 'package:kaede_mobile/src/domain/guild_admin.dart';
import 'package:kaede_mobile/src/domain/guild_navigation.dart';
import 'package:kaede_mobile/src/domain/message_permissions.dart';
import 'package:kaede_mobile/src/domain/models.dart';
import 'package:kaede_mobile/src/domain/presence_control.dart';
import 'package:kaede_mobile/src/domain/public_forums.dart';
import 'package:kaede_mobile/src/domain/reaction_emoji.dart';
import 'package:kaede_mobile/src/domain/reaction_management.dart';
import 'package:kaede_mobile/src/domain/rich_content.dart';
import 'package:kaede_mobile/src/domain/text_to_speech.dart';
import 'package:kaede_mobile/src/domain/thread_permissions.dart';
import 'package:kaede_mobile/src/e2ee/client.dart';
import 'package:kaede_mobile/src/e2ee/forwarding.dart';
import 'package:kaede_mobile/src/e2ee/store.dart';
import 'package:kaede_mobile/src/gateway/gateway_client.dart';
import 'package:kaede_mobile/src/l10n/language_controller.dart';
import 'package:kaede_mobile/src/platform/notification_policy.dart';
import 'package:kaede_mobile/src/platform/push_registration.dart';
import 'package:kaede_mobile/src/platform/push_service.dart';
import 'package:kaede_mobile/src/platform/system_call_service.dart';
import 'package:kaede_mobile/src/protocol/generated.dart';
import 'package:kaede_mobile/src/storage/local_database.dart';
import 'package:local_auth/local_auth.dart';
import 'package:path_provider/path_provider.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:uuid/uuid.dart';

enum SessionPhase { restoring, locked, signedOut, authenticating, ready }

enum DegradedFeature {
  accountSettings,
  guildNavigation,
  guildNotifications,
  guildPrivacy,
  readStates,
  acknowledgements,
}

String _lastConversationKey(String accountKey) =>
    'last_conversation:${Uri.encodeComponent(accountKey)}';

final _threadMentionPattern = RegExp(r'<@([1-9][0-9]{0,18})@([A-Za-z0-9.-]+)>');

List<EntityRef> _threadMentionReferences(String content) =>
    _threadMentionPattern
        .allMatches(content)
        .map((match) => EntityRef(
              Snowflake(match.group(1)!),
              Domain(match.group(2)!),
            ))
        .toSet()
        .toList(growable: false);

/// Applies a guild-wide channel update to a thread without discarding the
/// viewer-specific projection returned by the thread endpoints. Encryption
/// activation uses CHANNEL_UPDATE, while permissions, membership, and the
/// expanded starter are intentionally absent from that broadcast payload.
KaedeChannel mergeThreadChannelUpdate(
  KaedeChannel current,
  Map<String, Object?> update,
) =>
    KaedeChannel.fromJson(<String, Object?>{
      ...current.toJson(),
      ...update,
      'permissions': current.permissions.toString(),
      'member': current.member?.toJson(),
      'starter_message': current.starterMessage?.toJson(),
    });

KaedeChannel applyThreadPermissionUpdate(
  KaedeChannel current,
  Object? permissions,
) =>
    KaedeChannel.fromJson(<String, Object?>{
      ...current.toJson(),
      'permissions': '$permissions',
    });

bool canReadRetainedChannelHistory(KaedeChannel channel) {
  if (channel.guildRef == null) return true;
  final required =
      BigInt.from(Permission.viewChannel | Permission.readMessageHistory);
  return channel.allows(Permission.administrator) ||
      channel.permissions & required == required;
}

/// Required forum children fail closed before activation even though their
/// server projection is still plaintext. An active required room must also
/// carry the E2EE mode; any inconsistent projection stays paused.
bool channelEncryptionPaused(KaedeChannel channel) => channel.e2eeRequired
    ? channel.encryptionMode != 'e2ee' || channel.encryptionState != 'active'
    : channel.encryptionMode == 'e2ee' && channel.encryptionState != 'active';

const _pushTransport = String.fromEnvironment(
  'KAEDE_PUSH_TRANSPORT',
  defaultValue: 'relay',
);
const _pinnedPushRelayUrl = String.fromEnvironment(
  'KAEDE_PUSH_RELAY_URL',
  defaultValue: 'https://push.kaede.chat',
);
const _pinnedPushRelayOrigin = String.fromEnvironment(
  'KAEDE_PUSH_RELAY_ORIGIN',
  defaultValue: 'kaede.chat',
);
const _pushApplicationId = String.fromEnvironment(
  'KAEDE_PUSH_APP_ID',
  defaultValue: 'chat.kaede.mobile',
);

typedef E2eeTeardownQueue = Future<void> Function({
  Future<void> Function()? afterClose,
});

/// Keeps destructive reset work inside the E2EE lifecycle barrier so no new
/// client can initialize between closing the old client and clearing/reseeding
/// its remote and local vault state.
Future<void> runE2eeResetAfterQuiescence({
  required E2eeTeardownQueue queueTeardown,
  required Future<void> Function() resetAndReplace,
}) =>
    queueTeardown(afterClose: resetAndReplace);

String _randomPushToken() {
  final random = Random.secure();
  final bytes = List<int>.generate(32, (_) => random.nextInt(256));
  return base64UrlEncode(bytes).replaceAll('=', '');
}

bool notificationPreviewsEnabled(Map<String, bool> settings) =>
    settings['show_notification_previews'] ?? true;

bool hasRegisteredPushInstallation(
  Iterable<Map<String, Object?>> devices,
  String installationId,
) =>
    devices.any(
      (device) =>
          '${device['id'] ?? ''}' == installationId &&
          device['enabled'] == true,
    );

/// Resolves a persisted composite reference against the conversations the
/// account can currently access. DMs are the deterministic first fallback,
/// followed by guild text/announcement channels in server and channel order.
KaedeChannel? resolveInitialConversation({
  required Object? saved,
  required List<KaedeChannel> dms,
  required List<KaedeGuild> guilds,
}) {
  EntityRef? savedRef;
  try {
    if (saved != null) savedRef = EntityRef.fromJson(saved);
  } on FormatException {
    // A stale or legacy preference must not prevent session restoration.
  }
  final accessible = <KaedeChannel>[
    ...dms.where((channel) =>
        channel.type == ChannelType.dm || channel.type == ChannelType.groupDm),
    for (final guild in guilds)
      ...([...guild.channels]..sort((a, b) {
              final position = a.position.compareTo(b.position);
              return position != 0
                  ? position
                  : a.ref.wire.compareTo(b.ref.wire);
            }))
          .where((channel) =>
              channel.type == ChannelType.text ||
              channel.type == ChannelType.announcement ||
              channel.type == ChannelType.forum ||
              channel.type == ChannelType.tracker),
  ];
  for (final channel in accessible) {
    if (channel.ref == savedRef) return channel;
  }
  return accessible.firstOrNull;
}

EntityRef? readPositionFromPayload(Map<String, Object?> data,
    {bool dispatch = false}) {
  final id = data[dispatch ? 'last_message_id' : 'read_message_id'];
  final domain = data[dispatch ? 'last_message_domain' : 'read_message_domain'];
  if (id == null || domain == null) return null;
  try {
    return EntityRef(Snowflake('$id'), Domain('$domain'));
  } on FormatException {
    return null;
  }
}

Map<EntityRef, EntityRef> mergeReadPositions(
  Map<EntityRef, EntityRef> current,
  Map<EntityRef, EntityRef> updates,
) =>
    Map.unmodifiable({
      ...current,
      for (final entry in updates.entries)
        if (current[entry.key] == null ||
            compareReadPositions(entry.value, current[entry.key]!) > 0)
          entry.key: entry.value,
    });

final class ReadBadgeSnapshot {
  const ReadBadgeSnapshot(
      {required this.unread,
      required this.mentions,
      this.positions = const {}});

  final Map<EntityRef, EntityRef> positions;

  final Map<EntityRef, int> unread;
  final Map<EntityRef, int> mentions;
}

/// Decodes the authoritative REST read-state payload without discarding the
/// composite origin domain. The API currently exposes unread as a boolean,
/// while live events may expose an integer count.
ReadBadgeSnapshot decodeReadBadgeSnapshot(
  Iterable<Map<String, Object?>> readStates,
) {
  final unread = <EntityRef, int>{};
  final mentions = <EntityRef, int>{};
  final positions = <EntityRef, EntityRef>{};
  for (final item in readStates) {
    final id = item['channel_id'];
    final domain = item['channel_domain'];
    if (id == null || domain == null) continue;
    EntityRef channel;
    try {
      channel = EntityRef(Snowflake('$id'), Domain('$domain'));
    } on Object {
      continue;
    }
    if (readPositionFromPayload(item) case final position?) {
      positions[channel] = position;
    }
    final rawUnread = item['unread_count'] ?? item['unread'];
    final unreadCount = rawUnread == true
        ? 1
        : rawUnread is num
            ? rawUnread.toInt()
            : int.tryParse('$rawUnread') ?? 0;
    final mentionCount = item['mention_count'] is num
        ? (item['mention_count']! as num).toInt()
        : int.tryParse('${item['mention_count'] ?? 0}') ?? 0;
    if (unreadCount > 0) unread[channel] = unreadCount;
    if (mentionCount > 0) mentions[channel] = mentionCount;
  }
  return ReadBadgeSnapshot(
    unread: Map.unmodifiable(unread),
    mentions: Map.unmodifiable(mentions),
    positions: Map.unmodifiable(positions),
  );
}

ReadBadgeSnapshot reconcileAuthoritativeChannelBadge({
  required Map<EntityRef, int> currentUnread,
  required Map<EntityRef, int> currentMentions,
  required ReadBadgeSnapshot authoritative,
  required EntityRef channel,
}) {
  final unread = Map<EntityRef, int>.of(currentUnread);
  final mentions = Map<EntityRef, int>.of(currentMentions);
  if (authoritative.unread[channel] case final count?) {
    unread[channel] = count;
  } else {
    unread.remove(channel);
  }
  if (authoritative.mentions[channel] case final count?) {
    mentions[channel] = count;
  } else {
    mentions.remove(channel);
  }
  return ReadBadgeSnapshot(
    unread: Map.unmodifiable(unread),
    mentions: Map.unmodifiable(mentions),
  );
}

List<KaedeGuild> preserveGuildHistorySync(
  List<KaedeGuild> current,
  List<KaedeGuild> incoming,
) {
  final currentByRef = {for (final guild in current) guild.ref: guild};
  return incoming.map((guild) {
    final previous = currentByRef[guild.ref];
    if (guild.historySyncStatus != null ||
        previous?.historySyncStatus == null) {
      return guild;
    }
    return KaedeGuild.fromJson(<String, Object?>{
      ...guild.toJson(),
      'history_sync_status': previous?.historySyncStatus,
      'history_sync_error_code': previous?.historySyncErrorCode,
      'history_sync_retry_after_ms': previous?.historySyncRetryAfterMs,
      'history_sync_resource': previous?.historySyncResource,
    });
  }).toList(growable: false);
}

Map<String, String> decodeGuildNotificationLevels(
  Iterable<Map<String, Object?>> settings,
) {
  final levels = <String, String>{};
  for (final item in settings) {
    final id = item['guild_id'];
    final domain = item['guild_domain'];
    if (id == null || domain == null) continue;
    levels['$id@$domain'] = '${item['level'] ?? 'mentions'}';
  }
  return Map.unmodifiable(levels);
}

Map<String, GuildNotificationSettings> decodeGuildNotificationSettings(
  Iterable<Map<String, Object?>> settings,
) {
  final parsed = <String, GuildNotificationSettings>{};
  for (final item in settings) {
    try {
      final entry = GuildNotificationSettings.fromJson(item);
      parsed[entry.guildRef.wire] = entry;
    } on FormatException {
      continue;
    }
  }
  return Map.unmodifiable(parsed);
}

Map<String, GuildPrivacySettings> decodeGuildPrivacySettings(
  Iterable<Map<String, Object?>> settings,
) {
  final parsed = <String, GuildPrivacySettings>{};
  for (final item in settings) {
    try {
      final entry = GuildPrivacySettings.fromJson(item);
      parsed[entry.guildRef.wire] = entry;
    } on FormatException {
      continue;
    }
  }
  return Map.unmodifiable(parsed);
}

bool shouldAcknowledgeVisibleChannel({
  required bool appActive,
  required bool conversationPaneVisible,
  required EntityRef? selectedChannel,
  required EntityRef channel,
}) =>
    appActive && conversationPaneVisible && selectedChannel == channel;

@visibleForTesting
bool messageJumpSelectionIsCurrent({
  required int expectedGeneration,
  required int currentGeneration,
  required EntityRef expectedChannel,
  required EntityRef? activeChannel,
}) =>
    expectedGeneration == currentGeneration && expectedChannel == activeChannel;

List<EntityRef> expandedMobileEncryptedGuildMentionRecipients({
  required List<String> userRefs,
  required List<String> roleRefs,
  required bool everyone,
  required KaedeGuild guild,
  required List<GuildMember> members,
  required bool canMentionEveryone,
  EntityRef? repliedUser,
}) {
  final recipients = userRefs.map(EntityRef.parse).toSet();
  if (everyone && canMentionEveryone) {
    recipients.addAll(members.map((member) => member.user.ref));
  }
  final roles = <EntityRef, KaedeRole>{
    for (final role in guild.roles) role.ref: role
  };
  for (final roleRef in roleRefs.map(EntityRef.parse)) {
    final role = roles[roleRef];
    if (role == null || (!role.mentionable && !canMentionEveryone)) continue;
    final everyoneRole = role.ref == role.guildRef;
    for (final member in members) {
      if (everyoneRole ||
          member.roleIds.contains(role.ref.id.value) ||
          member.roleIds.contains(role.ref.wire)) {
        recipients.add(member.user.ref);
      }
    }
  }
  if (repliedUser != null) recipients.add(repliedUser);
  return recipients.toList()
    ..sort((left, right) => left.wire.compareTo(right.wire));
}

@visibleForTesting
bool threadMembersUpdateRemovesUser(
  Map<String, Object?> update,
  EntityRef? user,
) {
  if (user == null) return false;
  final rawRefs = update['removed_member_refs'];
  if (rawRefs is List && rawRefs.isNotEmpty) {
    for (final raw in rawRefs.whereType<Map<Object?, Object?>>()) {
      if ('${raw['id']}' == user.id.value &&
          '${raw['origin_domain']}' == user.domain.value) {
        return true;
      }
    }
    return false;
  }
  final rawIds = update['removed_member_ids'];
  return rawIds is List && rawIds.any((id) => '$id' == user.id.value);
}

final class TypingParticipant {
  const TypingParticipant({
    required this.user,
    required this.name,
    required this.expiresAt,
  });

  final EntityRef user;
  final String name;
  final DateTime expiresAt;
}

/// A one-shot request for the active channel view to reveal a message.
///
/// Keeping this in application state lets navigation sources request a jump
/// before the conversation pane has mounted (for example from guild search).
final class MessageJumpRequest {
  const MessageJumpRequest({
    required this.channel,
    required this.message,
    required this.generation,
    this.highlight = true,
  });

  final EntityRef channel;
  final EntityRef message;
  final int generation;
  final bool highlight;
}

final class IncomingCall {
  const IncomingCall({
    required this.call,
    required this.channel,
    required this.caller,
    required this.callerName,
  });

  final EntityRef call;
  final EntityRef channel;
  final EntityRef caller;
  final String callerName;
}

final class _PendingAcknowledgement {
  const _PendingAcknowledgement({
    required this.message,
    required this.unread,
    required this.mentions,
    this.attempt = 0,
    this.readVersion = 0,
    this.restored = false,
  });

  final EntityRef message;
  final int unread;
  final int mentions;
  final int attempt;
  final int readVersion;
  final bool restored;

  _PendingAcknowledgement copyWith({
    EntityRef? message,
    int? unread,
    int? mentions,
    int? attempt,
    bool? restored,
  }) =>
      _PendingAcknowledgement(
        message: message ?? this.message,
        unread: unread ?? this.unread,
        mentions: mentions ?? this.mentions,
        readVersion: readVersion,
        attempt: attempt ?? this.attempt,
        restored: restored ?? this.restored,
      );
}

typedef MobileInteractionRequest = ({
  EntityRef channel,
  EntityRef application,
  String? integrationType,
  String? interactionContext,
  KaedeChannel? encryptionChannel,
});

typedef _PendingInteractionResponse = ({
  String eventName,
  Map<String, Object?> event,
  MobileInteractionResponse response,
});

final class MobileState {
  const MobileState({
    this.phase = SessionPhase.restoring,
    this.user,
    this.guilds = const <KaedeGuild>[],
    this.guildNavigation = const GuildNavigation(),
    this.dms = const <KaedeChannel>[],
    this.threads = const <KaedeChannel>[],
    this.relationships = const <Map<String, Object?>>[],
    this.selectedGuild,
    this.selectedChannel,
    this.messageStore = const <EntityRef, List<KaedeMessage>>{},
    this.drafts = const <EntityRef, String>{},
    this.channelsWithHistoryErrors = const <EntityRef>{},
    this.loadingChannels = const <EntityRef>{},
    this.channelsWithOlderMessages = const <EntityRef>{},
    this.channelsWithNewerMessages = const <EntityRef>{},
    this.readPositions = const <EntityRef, EntityRef>{},
    this.visitReadPosition,
    this.visitReadInclusive = false,
    this.outbox = const <OutboxItem>[],
    this.presencePreference = PresenceStatus.online,
    this.presenceState,
    this.themePreference = KaedeThemePreference.system,
    this.localePreference = 'en-US',
    this.developerMode = false,
    this.alwaysPlayAnimatedGuildIcons = false,
    this.alwaysPlayAnimatedAvatars = false,
    this.notificationSettings = const <String, bool>{},
    this.guildNotificationLevels = const <String, String>{},
    this.guildNotificationSettings =
        const <String, GuildNotificationSettings>{},
    this.guildPrivacySettings = const <String, GuildPrivacySettings>{},
    this.dmPrivacy = 'shared_guild',
    this.defaultGuildDms = true,
    this.unreadCounts = const <EntityRef, int>{},
    this.mentionCounts = const <EntityRef, int>{},
    this.typingByChannel = const <EntityRef, List<TypingParticipant>>{},
    this.presenceByUser = const <EntityRef, PresenceStatus>{},
    this.userProfiles = const <EntityRef, KaedeUser>{},
    this.guildMembers = const <EntityRef, List<GuildMember>>{},
    this.selfModerationByGuild = const <EntityRef, GuildSelfModerationStatus>{},
    this.interactionResponses = const <String, MobileInteractionResponse>{},
    this.interactionRequests = const <String, MobileInteractionRequest>{},
    this.messageJump,
    this.incomingCall,
    this.pendingCallJoin,
    this.callUnavailable = false,
    this.friendsRequested = false,
    this.gatewayHealth = const GatewayHealth(
      GatewayConnectionPhase.offline,
      message: 'Realtime updates are not connected.',
    ),
    this.degradedWarnings = const <DegradedFeature, String>{},
    this.gatewayProtocolWarning,
    this.pushWarning,
    this.e2eeActivationEnabled = false,
    this.e2eeReady = false,
    this.offline = false,
    this.error,
    this.canRetryRestore = false,
  });

  final SessionPhase phase;
  final KaedeUser? user;
  final List<KaedeGuild> guilds;
  final GuildNavigation guildNavigation;
  final List<KaedeChannel> dms;
  final List<KaedeChannel> threads;
  final List<Map<String, Object?>> relationships;
  final EntityRef? selectedGuild;
  final EntityRef? selectedChannel;
  final Map<EntityRef, List<KaedeMessage>> messageStore;
  final Map<EntityRef, String> drafts;
  final Set<EntityRef> channelsWithHistoryErrors;
  final Set<EntityRef> loadingChannels;
  final Set<EntityRef> channelsWithOlderMessages;
  final Set<EntityRef> channelsWithNewerMessages;
  final Map<EntityRef, EntityRef> readPositions;
  final EntityRef? visitReadPosition;
  final bool visitReadInclusive;
  final List<OutboxItem> outbox;
  final PresenceStatus presencePreference;
  final PresenceControlState? presenceState;
  final KaedeThemePreference themePreference;
  final String localePreference;
  final bool developerMode;
  final bool alwaysPlayAnimatedGuildIcons;
  final bool alwaysPlayAnimatedAvatars;
  final Map<String, bool> notificationSettings;
  final Map<String, String> guildNotificationLevels;
  final Map<String, GuildNotificationSettings> guildNotificationSettings;
  final Map<String, GuildPrivacySettings> guildPrivacySettings;
  final String dmPrivacy;
  final bool defaultGuildDms;
  final Map<EntityRef, int> unreadCounts;
  final Map<EntityRef, int> mentionCounts;
  final Map<EntityRef, List<TypingParticipant>> typingByChannel;
  final Map<EntityRef, PresenceStatus> presenceByUser;
  final Map<EntityRef, KaedeUser> userProfiles;
  final Map<EntityRef, List<GuildMember>> guildMembers;
  final Map<EntityRef, GuildSelfModerationStatus> selfModerationByGuild;
  final Map<String, MobileInteractionResponse> interactionResponses;
  final Map<String, MobileInteractionRequest> interactionRequests;
  final MessageJumpRequest? messageJump;
  final IncomingCall? incomingCall;
  final IncomingCall? pendingCallJoin;
  final bool callUnavailable;
  final bool friendsRequested;
  final GatewayHealth gatewayHealth;
  final Map<DegradedFeature, String> degradedWarnings;
  final String? gatewayProtocolWarning;
  final String? pushWarning;
  final bool e2eeActivationEnabled;
  final bool e2eeReady;
  final bool offline;
  final String? error;
  final bool canRetryRestore;

  KaedeGuild? get activeGuild {
    for (final guild in guilds) {
      if (guild.ref == selectedGuild) return guild;
    }
    return null;
  }

  KaedeChannel? get activeChannel {
    for (final channel in <KaedeChannel>[
      ...dms,
      ...threads,
      ...?activeGuild?.channels,
    ]) {
      if (channel.ref == selectedChannel) return channel;
    }
    return null;
  }

  GuildSelfModerationStatus? get activeModerationStatus {
    final guild = selectedGuild;
    if (guild == null) return null;
    final status = selfModerationByGuild[guild];
    return status?.activeAt() == true ? status : null;
  }

  List<GuildMember> get activeGuildMembers => selectedGuild == null
      ? const <GuildMember>[]
      : guildMembers[selectedGuild] ?? const <GuildMember>[];

  String? relationshipType(EntityRef? user) {
    if (user == null) return null;
    for (final relationship in relationships) {
      final target = relationship['user'];
      if (target is Map &&
          '${target['id']}' == user.id.value &&
          target['origin_domain'] == user.domain.value) {
        final type = relationship['type'];
        return type is String ? type : null;
      }
    }
    return null;
  }

  bool isBlocked(KaedeUser? user) => relationshipType(user?.ref) == 'blocked';

  bool isMessageBlocked(KaedeMessage? message) =>
      relationshipType(message?.authorRef) == 'blocked';

  GuildNotificationSettings guildNotificationSettingsFor(EntityRef guild) {
    final stored = guildNotificationSettings[guild.wire];
    if (stored != null) return stored;
    final legacyLevel = guildNotificationLevels[guild.wire];
    if (legacyLevel != null) {
      return GuildNotificationSettings.defaults(guild).copyWith(
        level: legacyLevel,
      );
    }
    return GuildNotificationSettings.defaults(guild);
  }

  bool isGuildMuted(EntityRef guild, [DateTime? now]) =>
      guildNotificationSettingsFor(guild).isMuted(now);

  GuildPrivacySettings guildPrivacySettingsFor(EntityRef guild) =>
      guildPrivacySettings[guild.wire] ??
      GuildPrivacySettings.defaults(
        guild,
        allowDirectMessages: defaultGuildDms,
      );

  bool allowsGuildDirectMessages(EntityRef guild) =>
      guildPrivacySettingsFor(guild).allowDirectMessages;

  List<KaedeMessage> get messages => selectedChannel == null
      ? const <KaedeMessage>[]
      : messageStore[selectedChannel] ?? const <KaedeMessage>[];

  bool get loadingMessages =>
      selectedChannel != null && loadingChannels.contains(selectedChannel);

  List<OutboxItem> get pendingMessages => selectedChannel == null
      ? const <OutboxItem>[]
      : outbox
          .where((item) => item.channelRef == selectedChannel!.wire)
          .toList(growable: false);

  MobileState copyWith({
    SessionPhase? phase,
    KaedeUser? user,
    bool clearUser = false,
    List<KaedeGuild>? guilds,
    GuildNavigation? guildNavigation,
    List<KaedeChannel>? dms,
    List<KaedeChannel>? threads,
    List<Map<String, Object?>>? relationships,
    EntityRef? selectedGuild,
    bool clearGuild = false,
    EntityRef? selectedChannel,
    bool clearChannel = false,
    Map<EntityRef, List<KaedeMessage>>? messageStore,
    Map<EntityRef, String>? drafts,
    Set<EntityRef>? channelsWithHistoryErrors,
    Set<EntityRef>? loadingChannels,
    Set<EntityRef>? channelsWithOlderMessages,
    Set<EntityRef>? channelsWithNewerMessages,
    Map<EntityRef, EntityRef>? readPositions,
    EntityRef? visitReadPosition,
    bool? visitReadInclusive,
    bool clearVisitReadPosition = false,
    List<OutboxItem>? outbox,
    PresenceStatus? presencePreference,
    PresenceControlState? presenceState,
    KaedeThemePreference? themePreference,
    String? localePreference,
    bool? developerMode,
    bool? alwaysPlayAnimatedGuildIcons,
    bool? alwaysPlayAnimatedAvatars,
    Map<String, bool>? notificationSettings,
    Map<String, String>? guildNotificationLevels,
    Map<String, GuildNotificationSettings>? guildNotificationSettings,
    Map<String, GuildPrivacySettings>? guildPrivacySettings,
    String? dmPrivacy,
    bool? defaultGuildDms,
    Map<EntityRef, int>? unreadCounts,
    Map<EntityRef, int>? mentionCounts,
    Map<EntityRef, List<TypingParticipant>>? typingByChannel,
    Map<EntityRef, PresenceStatus>? presenceByUser,
    Map<EntityRef, KaedeUser>? userProfiles,
    Map<EntityRef, List<GuildMember>>? guildMembers,
    Map<EntityRef, GuildSelfModerationStatus>? selfModerationByGuild,
    Map<String, MobileInteractionResponse>? interactionResponses,
    Map<String, MobileInteractionRequest>? interactionRequests,
    MessageJumpRequest? messageJump,
    bool clearMessageJump = false,
    IncomingCall? incomingCall,
    bool clearIncomingCall = false,
    IncomingCall? pendingCallJoin,
    bool clearPendingCallJoin = false,
    bool? callUnavailable,
    bool? friendsRequested,
    GatewayHealth? gatewayHealth,
    Map<DegradedFeature, String>? degradedWarnings,
    String? gatewayProtocolWarning,
    bool clearGatewayProtocolWarning = false,
    String? pushWarning,
    bool clearPushWarning = false,
    bool? e2eeActivationEnabled,
    bool? e2eeReady,
    bool? offline,
    String? error,
    bool clearError = false,
  }) =>
      MobileState(
        phase: phase ?? this.phase,
        user: clearUser ? null : user ?? this.user,
        guilds: guilds ?? this.guilds,
        guildNavigation: guildNavigation ?? this.guildNavigation,
        dms: dms ?? this.dms,
        threads: threads ?? this.threads,
        relationships: relationships ?? this.relationships,
        selectedGuild: clearGuild ? null : selectedGuild ?? this.selectedGuild,
        selectedChannel:
            clearChannel ? null : selectedChannel ?? this.selectedChannel,
        messageStore: messageStore ?? this.messageStore,
        drafts: drafts ?? this.drafts,
        channelsWithHistoryErrors:
            channelsWithHistoryErrors ?? this.channelsWithHistoryErrors,
        loadingChannels: loadingChannels ?? this.loadingChannels,
        channelsWithOlderMessages:
            channelsWithOlderMessages ?? this.channelsWithOlderMessages,
        channelsWithNewerMessages:
            channelsWithNewerMessages ?? this.channelsWithNewerMessages,
        readPositions: readPositions ?? this.readPositions,
        visitReadInclusive: visitReadInclusive ?? this.visitReadInclusive,
        visitReadPosition: clearVisitReadPosition
            ? null
            : visitReadPosition ?? this.visitReadPosition,
        outbox: outbox ?? this.outbox,
        presencePreference: presencePreference ?? this.presencePreference,
        presenceState: presenceState ?? this.presenceState,
        themePreference: themePreference ?? this.themePreference,
        localePreference: localePreference ?? this.localePreference,
        developerMode: developerMode ?? this.developerMode,
        alwaysPlayAnimatedGuildIcons:
            alwaysPlayAnimatedGuildIcons ?? this.alwaysPlayAnimatedGuildIcons,
        alwaysPlayAnimatedAvatars:
            alwaysPlayAnimatedAvatars ?? this.alwaysPlayAnimatedAvatars,
        notificationSettings: notificationSettings ?? this.notificationSettings,
        guildNotificationLevels:
            guildNotificationLevels ?? this.guildNotificationLevels,
        guildNotificationSettings:
            guildNotificationSettings ?? this.guildNotificationSettings,
        guildPrivacySettings: guildPrivacySettings ?? this.guildPrivacySettings,
        dmPrivacy: dmPrivacy ?? this.dmPrivacy,
        defaultGuildDms: defaultGuildDms ?? this.defaultGuildDms,
        unreadCounts: unreadCounts ?? this.unreadCounts,
        mentionCounts: mentionCounts ?? this.mentionCounts,
        typingByChannel: typingByChannel ?? this.typingByChannel,
        presenceByUser: presenceByUser ?? this.presenceByUser,
        userProfiles: userProfiles ?? this.userProfiles,
        guildMembers: guildMembers ?? this.guildMembers,
        selfModerationByGuild:
            selfModerationByGuild ?? this.selfModerationByGuild,
        interactionResponses: interactionResponses ?? this.interactionResponses,
        interactionRequests: interactionRequests ?? this.interactionRequests,
        messageJump: clearMessageJump ? null : messageJump ?? this.messageJump,
        incomingCall:
            clearIncomingCall ? null : incomingCall ?? this.incomingCall,
        friendsRequested: friendsRequested ?? this.friendsRequested,
        callUnavailable: callUnavailable ?? this.callUnavailable,
        pendingCallJoin: clearPendingCallJoin
            ? null
            : pendingCallJoin ?? this.pendingCallJoin,
        gatewayHealth: gatewayHealth ?? this.gatewayHealth,
        degradedWarnings: degradedWarnings ?? this.degradedWarnings,
        gatewayProtocolWarning: clearGatewayProtocolWarning
            ? null
            : gatewayProtocolWarning ?? this.gatewayProtocolWarning,
        pushWarning: clearPushWarning ? null : pushWarning ?? this.pushWarning,
        e2eeActivationEnabled:
            e2eeActivationEnabled ?? this.e2eeActivationEnabled,
        e2eeReady: e2eeReady ?? this.e2eeReady,
        offline: offline ?? this.offline,
        error: clearError ? null : error ?? this.error,
        canRetryRestore: canRetryRestore && !clearError && error == null,
      );
}

final mobileControllerProvider =
    StateNotifierProvider<MobileController, MobileState>((ref) {
  final controller = MobileController(
    ref.watch(repositoryProvider),
    ref.watch(apiClientProvider),
    ref.watch(gatewayProvider),
    ref.watch(localDatabaseProvider),
    ref.watch(pushServiceProvider),
  );
  ref.onDispose(controller.dispose);
  return controller..restore();
});

@visibleForTesting
EntityRef? guildDeleteRef(Map<String, Object?> data) {
  final id = data['id'] ?? data['guild_id'];
  final domain = data['origin_domain'] ?? data['guild_domain'];
  if (id == null || domain == null) return null;
  try {
    return EntityRef(Snowflake('$id'), Domain('$domain'));
  } on Object {
    return null;
  }
}

@visibleForTesting
Set<EntityRef> deletedGuildChannelRefs(
  MobileState current,
  EntityRef guild,
) =>
    <EntityRef>{
      for (final model in current.guilds)
        if (model.ref == guild)
          for (final channel in model.channels) channel.ref,
      for (final thread in current.threads)
        if (thread.guildRef == guild) thread.ref,
    };

@visibleForTesting
MobileState purgeDeletedGuildProjection(
  MobileState current,
  EntityRef guild,
) {
  final channels = deletedGuildChannelRefs(current, guild);
  final channelWires = channels.map((channel) => channel.wire).toSet();
  final guilds = current.guilds
      .where((candidate) => candidate.ref != guild)
      .toList(growable: false);
  final removedSelection = current.selectedGuild == guild ||
      channels.contains(current.selectedChannel);
  return current.copyWith(
    guilds: List.unmodifiable(guilds),
    guildNavigation: reconcileGuildNavigation(current.guildNavigation, guilds),
    threads: List.unmodifiable(
      current.threads.where((thread) => thread.guildRef != guild),
    ),
    messageStore: Map.unmodifiable(
      Map<EntityRef, List<KaedeMessage>>.of(current.messageStore)
        ..removeWhere((channel, _) => channels.contains(channel)),
    ),
    drafts: Map.unmodifiable(
      Map<EntityRef, String>.of(current.drafts)
        ..removeWhere((channel, _) => channels.contains(channel)),
    ),
    channelsWithHistoryErrors: Set.unmodifiable(current
        .channelsWithHistoryErrors
        .where((channel) => !channels.contains(channel))),
    loadingChannels: Set.unmodifiable(
      current.loadingChannels.where((channel) => !channels.contains(channel)),
    ),
    channelsWithNewerMessages: Set.unmodifiable(current
        .channelsWithNewerMessages
        .where((channel) => !channels.contains(channel))),
    readPositions: Map.unmodifiable(
        Map<EntityRef, EntityRef>.of(current.readPositions)
          ..removeWhere((channel, _) => channels.contains(channel))),
    clearVisitReadPosition: removedSelection,
    channelsWithOlderMessages: Set.unmodifiable(
      current.channelsWithOlderMessages
          .where((channel) => !channels.contains(channel)),
    ),
    outbox: List.unmodifiable(
      current.outbox.where((item) => !channelWires.contains(item.channelRef)),
    ),
    guildNotificationLevels: Map.unmodifiable(
      Map<String, String>.of(current.guildNotificationLevels)
        ..remove(guild.wire),
    ),
    guildNotificationSettings: Map.unmodifiable(
      Map<String, GuildNotificationSettings>.of(
        current.guildNotificationSettings,
      )..remove(guild.wire),
    ),
    guildPrivacySettings: Map.unmodifiable(
      Map<String, GuildPrivacySettings>.of(current.guildPrivacySettings)
        ..remove(guild.wire),
    ),
    unreadCounts: Map.unmodifiable(
      Map<EntityRef, int>.of(current.unreadCounts)
        ..removeWhere((channel, _) => channels.contains(channel)),
    ),
    mentionCounts: Map.unmodifiable(
      Map<EntityRef, int>.of(current.mentionCounts)
        ..removeWhere((channel, _) => channels.contains(channel)),
    ),
    typingByChannel: Map.unmodifiable(
      Map<EntityRef, List<TypingParticipant>>.of(current.typingByChannel)
        ..removeWhere((channel, _) => channels.contains(channel)),
    ),
    guildMembers: Map.unmodifiable(
      Map<EntityRef, List<GuildMember>>.of(current.guildMembers)..remove(guild),
    ),
    selfModerationByGuild: Map.unmodifiable(
      Map<EntityRef, GuildSelfModerationStatus>.of(
        current.selfModerationByGuild,
      )..remove(guild),
    ),
    interactionResponses: Map.unmodifiable(
      Map<String, MobileInteractionResponse>.of(current.interactionResponses)
        ..removeWhere((_, response) => channels.contains(response.channelRef)),
    ),
    interactionRequests: Map.unmodifiable(
      Map<String, MobileInteractionRequest>.of(current.interactionRequests)
        ..removeWhere((_, request) => channels.contains(request.channel)),
    ),
    clearGuild: removedSelection,
    clearChannel: removedSelection,
    clearMessageJump: removedSelection ||
        current.messageJump != null &&
            channels.contains(current.messageJump!.channel),
    clearIncomingCall: current.incomingCall != null &&
        channels.contains(current.incomingCall!.channel),
    clearPendingCallJoin: current.pendingCallJoin != null &&
        channels.contains(current.pendingCallJoin!.channel),
    error:
        removedSelection ? 'Access to this guild was removed.' : current.error,
  );
}

final class MobileController extends StateNotifier<MobileState> {
  MobileController(
    this.repository,
    this.api,
    this.gateway,
    this.database,
    this.push,
  ) : super(const MobileState()) {
    repository.deviceCache = database;
    repository.attachmentOwner = (attachment) {
      if (!mounted) return null;
      for (final rows in state.messageStore.values) {
        for (final message in rows) {
          if (message.attachments.any((item) => item.ref == attachment)) {
            return message;
          }
        }
      }
      return null;
    };
  }

  final KaedeRepository repository;
  MobileState get currentState => state;
  final KaedeApiClient api;
  final GatewayClient gateway;
  final LocalDatabase database;
  final PushService push;
  final SystemCallService systemCalls = SystemCallService();
  final StreamController<Map<String, Object?>> _soundboardEvents =
      StreamController<Map<String, Object?>>.broadcast(sync: true);
  Stream<Map<String, Object?>> get soundboardEvents => _soundboardEvents.stream;
  final StreamController<Map<String, Object?>> _stageEvents =
      StreamController<Map<String, Object?>>.broadcast(sync: true);
  Stream<Map<String, Object?>> get stageEvents => _stageEvents.stream;
  final StreamController<Map<String, Object?>> _pinEvents =
      StreamController<Map<String, Object?>>.broadcast(sync: true);
  Stream<Map<String, Object?>> get pinEvents => _pinEvents.stream;
  final StreamController<Map<String, Object?>> _voiceStatusEvents =
      StreamController<Map<String, Object?>>.broadcast();
  Stream<Map<String, Object?>> get voiceStatusEvents =>
      _voiceStatusEvents.stream;
  final StreamController<Map<String, Object?>> _callEvents =
      StreamController<Map<String, Object?>>.broadcast();
  Stream<Map<String, Object?>> get callEvents => _callEvents.stream;
  final StreamController<Map<String, Object?>> _voiceChannelInfoEvents =
      StreamController<Map<String, Object?>>.broadcast();
  Stream<Map<String, Object?>> get voiceChannelInfoEvents =>
      _voiceChannelInfoEvents.stream;
  final Set<String> _seenStageNotificationIds = <String>{};
  bool get remotePushAvailable => push.remotePushAvailable;
  bool get usesPushRelay => _pushTransport == 'relay';
  String get pushRelayHost => Uri.parse(_pinnedPushRelayUrl).host;
  StreamSubscription<GatewayEvent>? _gatewaySubscription;
  StreamSubscription<GatewayHealth>? _gatewayHealthSubscription;
  StreamSubscription<String>? _pushTokenSubscription;
  StreamSubscription<void>? _voipTokenSubscription;
  StreamSubscription<PushDestination>? _pushDestinationSubscription;
  StreamSubscription<SystemCallEvent>? _pushCallSubscription;
  StreamSubscription<String?>? _pushHealthSubscription;
  StreamSubscription<void>? _relationshipPushSubscription;
  EntityRef? _acceptedLocalCall;
  Future<void> Function(EntityRef)? leaveNativeCall;
  bool isLocallyAccepted(EntityRef call) => _acceptedLocalCall == call;

  void localCallEnded(EntityRef call) {
    if (_acceptedLocalCall == call) _acceptedLocalCall = null;
    unawaited(systemCalls.end(call.wire));
    unawaited(push.dismissCall(call.wire, account: api.tokens?.accountKey));
  }

  StreamSubscription<void>? _sessionExpiredSubscription;
  Timer? _outboxTimer;
  Timer? _appLockTimer;
  Timer? _typingExpiryTimer;
  Timer? _navigationRefreshTimer;
  Timer? _metadataCacheTimer;
  Timer? _acknowledgementRetryTimer;
  Timer? _selfModerationExpiryTimer;
  Timer? _selfModerationRetryTimer;
  String? _pushDeviceId;
  RelayPushState? _enrolledRelay;
  Future<void>? _relayStateWrite;
  var _pushSessionClosing = false;
  var _pushPreferenceGeneration = 0;
  String? _pushRegistrationWarning;
  String? _pushRemoteDeliveryWarning;
  String? _pushLocalDisplayWarning;
  var _appActive = true;
  var _conversationPaneVisible = false;
  DateTime? _backgroundedAt;
  final _proxyRetries = <EntityRef, ({String text, String nonce})>{};
  final Map<EntityRef, int> _messageRequestGenerations = <EntityRef, int>{};
  final Set<EntityRef> _removedGuilds = <EntityRef>{};
  final Map<EntityRef, EntityRef> _removedGuildChannels =
      <EntityRef, EntityRef>{};
  final Set<String> _presentedInteractionResponses = <String>{};
  final Set<String> _dismissedInteractionResponses = <String>{};
  final Map<String, _PendingInteractionResponse> _pendingInteractionResponses =
      <String, _PendingInteractionResponse>{};
  final Map<String, BigInt> _interactionResponseRevisions = <String, BigInt>{};
  final Map<
      String,
      ({
        EntityRef interaction,
        EntityRef invoker,
        EntityRef channel,
        EntityRef application,
        String responseGrantId,
        int sequence,
        int callbackType,
        bool ephemeral,
        EntityRef? message,
        int? autocompleteGeneration,
        DateTime expiresAt,
      })> _interactionResponseIdentities = <String,
      ({
    EntityRef interaction,
    EntityRef invoker,
    EntityRef channel,
    EntityRef application,
    String responseGrantId,
    int sequence,
    int callbackType,
    bool ephemeral,
    EntityRef? message,
    int? autocompleteGeneration,
    DateTime expiresAt,
  })>{};
  final Set<String> _interactionResponseTombstones = <String>{};
  final Map<String, Object> _decryptingInteractionResponses =
      <String, Object>{};
  var _interactionResponseGeneration = 0;
  var _flushingOutbox = false;
  var _sessionLoadGeneration = 0;
  var _authenticationGeneration = 0;
  var _selfModerationRequestGeneration = 0;
  var _messageJumpGeneration = 0;
  var _conversationSelectionGeneration = 0;
  Future<void>? _navigationRefresh;
  var _navigationRefreshQueued = false;
  var _relationshipRevision = 0;
  ({int session, Future<void> result})? _relationshipRefresh;
  Future<void>? _notificationActivation;
  final _pushRegistration = PushRegistration();
  Future<void> _cacheWriteTail = Future<void>.value();

  /// Keeps an interaction's channel/application authority outside the
  /// conversation widget so delayed modals and private follow-ups survive
  /// navigation to another top-level Mobile section.
  void rememberInteractionRequest(
    String interactionRef, {
    required EntityRef channel,
    required EntityRef application,
    String? integrationType,
    String? interactionContext,
  }) {
    if (interactionRef.isEmpty) return;
    state = state.copyWith(
      interactionRequests: Map<String, MobileInteractionRequest>.unmodifiable(
        <String, MobileInteractionRequest>{
          ...state.interactionRequests,
          interactionRef: (
            channel: channel,
            application: application,
            integrationType: integrationType,
            interactionContext: interactionContext,
            encryptionChannel: switch (_channel(channel)) {
              final value? when value.encryptionMode == 'e2ee' => value,
              _ => null,
            },
          ),
        },
      ),
    );
    for (final entry in _pendingInteractionResponses.entries.toList()) {
      if (entry.value.response.interactionRef.wire == interactionRef) {
        unawaited(_consumePendingInteractionResponse(entry.key));
      }
    }
  }

  /// Claims a concrete response presentation exactly once for the active
  /// account, even when ChannelView is disposed and rebuilt around it.
  bool claimInteractionResponse(String responseKey) =>
      _presentedInteractionResponses.add(responseKey);

  /// Returns a claim that never reached a mounted presenter. A newly mounted
  /// ChannelView may then claim the delayed response instead of losing it
  /// during the navigation frame that disposed the previous view.
  void releaseInteractionResponse(String responseKey) {
    _presentedInteractionResponses.remove(responseKey);
  }

  bool interactionResponseDismissed(String responseId) =>
      _dismissedInteractionResponses.contains(responseId);

  void dismissInteractionResponses(Iterable<String> responseIds) {
    _dismissedInteractionResponses.addAll(responseIds);
  }

  void _clearInteractionPresentation() {
    _interactionResponseGeneration += 1;
    _presentedInteractionResponses.clear();
    _dismissedInteractionResponses.clear();
    _pendingInteractionResponses.clear();
    _interactionResponseRevisions.clear();
    _interactionResponseIdentities.clear();
    _interactionResponseTombstones.clear();
    _decryptingInteractionResponses.clear();
  }

  void _acceptInteractionResponseEvent(
    String eventName,
    Map<String, Object?> event,
  ) {
    MobileInteractionResponse response;
    try {
      response = MobileInteractionResponse.fromJson(event);
    } on FormatException {
      return;
    }
    if (_removedGuildChannels.containsKey(response.channelRef)) return;
    final expectedOperation =
        eventName.substring('INTERACTION_RESPONSE_'.length);
    if (response.operation != expectedOperation ||
        response.expiresAt.isBefore(
          DateTime.now().toUtc().subtract(const Duration(seconds: 30)),
        )) {
      return;
    }
    final key = response.storageKey;
    final identity = _interactionResponseIdentities[key];
    if (identity != null &&
        (identity.interaction != response.interactionRef ||
            identity.invoker != response.invokerRef ||
            identity.channel != response.channelRef ||
            identity.application != response.applicationRef ||
            identity.responseGrantId != response.responseGrantId ||
            identity.sequence != response.sequence ||
            identity.callbackType != response.callbackType ||
            identity.ephemeral != response.ephemeral ||
            identity.message != response.messageRef ||
            identity.autocompleteGeneration !=
                response.autocompleteGeneration ||
            identity.expiresAt != response.expiresAt)) {
      return;
    }
    final previousRevision = _interactionResponseRevisions[key];
    if (previousRevision != null && response.revision <= previousRevision) {
      return;
    }
    _interactionResponseIdentities[key] = (
      interaction: response.interactionRef,
      invoker: response.invokerRef,
      channel: response.channelRef,
      application: response.applicationRef,
      responseGrantId: response.responseGrantId,
      sequence: response.sequence,
      callbackType: response.callbackType,
      ephemeral: response.ephemeral,
      message: response.messageRef,
      autocompleteGeneration: response.autocompleteGeneration,
      expiresAt: response.expiresAt,
    );
    _interactionResponseRevisions[key] = response.revision;
    if (eventName == 'INTERACTION_RESPONSE_DELETE') {
      _interactionResponseTombstones.add(key);
      _pendingInteractionResponses.remove(key);
      state = state.copyWith(
        interactionResponses: applyMobileInteractionResponseEvent(
          state.interactionResponses,
          eventName,
          event,
        ),
      );
      return;
    }
    if (_interactionResponseTombstones.contains(key)) return;
    final isolated = response.ephemeral ||
        response.callbackType == 8 ||
        response.callbackType == 9;
    if (!isolated) {
      state = state.copyWith(
        interactionResponses: applyMobileInteractionResponseEvent(
          state.interactionResponses,
          eventName,
          event,
        ),
      );
      return;
    }
    _pendingInteractionResponses[key] = (
      eventName: eventName,
      event: Map<String, Object?>.unmodifiable(event),
      response: response,
    );
    while (_pendingInteractionResponses.length > 256) {
      _pendingInteractionResponses
          .remove(_pendingInteractionResponses.keys.first);
    }
    unawaited(_consumePendingInteractionResponse(key));
  }

  Map<String, Object?> _unavailableInteractionResponse(
    Map<String, Object?> event,
  ) =>
      <String, Object?>{
        ...event,
        'data': const <String, Object?>{
          'content':
              'This encrypted bot response is unavailable on this device.',
        },
        'decryption_unavailable': true,
      };

  Map<String, Object?>? _encryptedInteractionResponseViewProjection(
    MobileInteractionResponse response,
  ) {
    final data = response.data;
    final fields = data.keys.toSet();
    const base = <String>{'attachments', 'e2ee'};
    if (fields.length == base.length && fields.containsAll(base)) {
      return const <String, Object?>{};
    }
    const interactive = <String>{
      'attachments',
      'e2ee',
      'view_expires_at',
      'view_persistent',
      'view_version',
    };
    final rawExpiry = data['view_expires_at'];
    final expiry =
        rawExpiry is String ? DateTime.tryParse(rawExpiry)?.toUtc() : null;
    if (fields.length != interactive.length ||
        !fields.containsAll(interactive) ||
        !const <int>{4, 7}.contains(response.callbackType) ||
        data['view_version'] is! int ||
        (data['view_version']! as int) < 1 ||
        data['view_persistent'] != false ||
        expiry == null ||
        expiry.isAfter(response.expiresAt)) {
      return null;
    }
    return <String, Object?>{
      'view_expires_at': rawExpiry,
      'view_persistent': false,
      'view_version': data['view_version'],
    };
  }

  Future<void> _consumePendingInteractionResponse(String responseKey) async {
    if (_decryptingInteractionResponses.containsKey(responseKey)) return;
    final pending = _pendingInteractionResponses[responseKey];
    if (pending == null) return;
    final request =
        state.interactionRequests[pending.response.interactionRef.wire];
    if (request == null) return;
    final generation = _interactionResponseGeneration;
    final decryptToken = Object();
    _decryptingInteractionResponses[responseKey] = decryptToken;
    _pendingInteractionResponses.remove(responseKey);
    final revision = pending.response.revision;
    Map<String, Object?> ready;
    try {
      final response = pending.response;
      final rawData = response.data;
      if (response.channelRef != request.channel ||
          response.applicationRef != request.application) {
        ready = _unavailableInteractionResponse(pending.event);
      } else if (request.encryptionChannel case final channel?) {
        final envelope = rawData['e2ee'];
        final attachments = rawData['attachments'];
        final viewProjection =
            _encryptedInteractionResponseViewProjection(response);
        if (viewProjection == null ||
            envelope is! Map ||
            attachments is! List) {
          ready = _unavailableInteractionResponse(pending.event);
        } else {
          final decrypted =
              await (await e2eeClient()).decryptInteractionResponse(
            channel,
            authorityDomain: response.interactionRef.domain.value,
            interactionRef: response.interactionRef.wire,
            responseRef: response.responseRef.wire,
            invokerRef: response.invokerRef.wire,
            channelRef: response.channelRef.wire,
            applicationRef: response.applicationRef.wire,
            sequence: response.sequence,
            revision: response.revision.toString(),
            callbackType: response.callbackType,
            operation: response.operation,
            envelope: Map<String, Object?>.from(envelope),
            attachments: List<Object?>.from(attachments),
          );
          final interactive =
              const <int>{4, 7}.contains(decrypted.context['callback_type']) &&
                  decrypted.context['interaction_contract_digest'] != null;
          if (interactive != viewProjection.containsKey('view_version')) {
            ready = _unavailableInteractionResponse(pending.event);
          } else {
            ready = <String, Object?>{
              ...pending.event,
              'data': <String, Object?>{
                ...decrypted.data,
                ...viewProjection,
              },
            };
          }
        }
      } else if (rawData.containsKey('e2ee')) {
        ready = _unavailableInteractionResponse(pending.event);
      } else {
        ready = pending.event;
      }
    } on Object {
      ready = _unavailableInteractionResponse(pending.event);
    } finally {
      if (identical(
          _decryptingInteractionResponses[responseKey], decryptToken)) {
        _decryptingInteractionResponses.remove(responseKey);
      }
    }
    if (_interactionResponseGeneration != generation ||
        _interactionResponseRevisions[responseKey] != revision ||
        _interactionResponseTombstones.contains(responseKey) ||
        state.interactionRequests[pending.response.interactionRef.wire] !=
            request) {
      unawaited(_consumePendingInteractionResponse(responseKey));
      return;
    }
    state = state.copyWith(
      interactionResponses: applyMobileInteractionResponseEvent(
        state.interactionResponses,
        pending.eventName,
        ready,
        allowClientState: true,
      ),
    );
    unawaited(_consumePendingInteractionResponse(responseKey));
  }

  /// Snapshot groups that changed since the last flush. A flush rewrites only
  /// the dirty groups, so the frequent unread/mention/presence updates stop
  /// re-serializing (and re-encrypting) every guild, DM and relationship.
  final Set<String> _dirtyCacheGroups = <String>{};
  static const _allCacheGroups = <String>{
    'identity',
    'guilds',
    'dms',
    'relationships',
    'preferences',
  };

  /// Per-channel message wires whose on-disk row must be rewritten by the
  /// next [_cacheMessages] flush. Full loads mark every retained row; a
  /// single-row patch marks just that row, so steady-state traffic on a busy
  /// channel is one upsert plus an index-only trim instead of re-encrypting
  /// and reinserting the whole 250-row window.
  final Map<EntityRef, Set<String>> _dirtyMessageRows =
      <EntityRef, Set<String>>{};

  /// Memoized user display names (see [_displayName]). Cleared on sign-in so
  /// a new account never resolves names from the previous one.
  final Map<EntityRef, String> _displayNameIndex = <EntityRef, String>{};

  /// Gateway events waiting for the next batched reduction. Events are
  /// applied in arrival order; the batch exists so a burst of events costs
  /// one notification to the whole widget tree instead of one per event per
  /// state slice.
  final List<GatewayEvent> _gatewayEventQueue = <GatewayEvent>[];
  var _gatewayBatchScheduled = false;
  var _notificationsSuppressed = false;

  void _markMessageRowsDirty(EntityRef channel, Iterable<String> wires) {
    if (wires.isEmpty) return;
    final marked = _dirtyMessageRows.putIfAbsent(channel, () => <String>{});
    marked.addAll(wires);
  }

  String? _activeAccountKey;
  final Map<EntityRef, _PendingAcknowledgement> _pendingAcknowledgements =
      <EntityRef, _PendingAcknowledgement>{};
  final Set<EntityRef> _acknowledgementsInFlight = <EntityRef>{};
  final Map<EntityRef, EntityRef> _latestReceivedMessages = {};
  final Map<EntityRef, List<KaedeMessage>> _pendingIncomingMessages = {};
  var _hasReceivedReady = false;
  String? _lastReadySessionId;
  final Map<EntityRef, ({double offset, EntityRef? anchor})>
      _savedReadingPositions = {};

  double? savedScrollOffset(EntityRef channel) =>
      _savedReadingPositions[channel]?.offset;

  EntityRef? savedReadingAnchor(EntityRef channel) =>
      _savedReadingPositions[channel]?.anchor;

  void setSavedScrollOffset(
    EntityRef channel,
    double? offset, {
    EntityRef? anchor,
  }) {
    if (offset == null ||
        (offset <= 24 && !state.channelsWithNewerMessages.contains(channel))) {
      _savedReadingPositions.remove(channel);
    } else if (offset > 24 || anchor != null) {
      _savedReadingPositions[channel] = (
        offset: offset > 24
            ? offset
            : (_savedReadingPositions[channel]?.offset ?? 0),
        anchor: anchor ?? _savedReadingPositions[channel]?.anchor,
      );
    }
  }

  var _malformedGatewayEvents = 0;
  var _validGatewayEventsAfterWarning = 0;
  Future<MobileE2EEClient>? _e2eeFuture;
  String? _e2eeAccount;
  Future<void> _e2eeLifecycleTail = Future<void>.value();
  var _e2eeGeneration = 0;
  final Map<EntityRef, Future<KaedeChannel>> _requiredThreadActivations =
      <EntityRef, Future<KaedeChannel>>{};

  KaedeChannel? _channel(EntityRef ref) {
    for (final channel in state.dms) {
      if (channel.ref == ref) return channel;
    }
    for (final channel in state.threads) {
      if (channel.ref == ref) return channel;
    }
    for (final guild in state.guilds) {
      for (final channel in guild.channels) {
        if (channel.ref == ref) return channel;
      }
    }
    return null;
  }

  /// Public forum details by account and channel, for the composer notices and
  /// for every request that creates a topic or reply.
  final publicForumStatuses =
      ValueNotifier<Map<(String, EntityRef), PublicForumStatus>>(const {});
  final _publicForumRequests =
      <(String, EntityRef), Future<PublicForumStatus>>{};
  final _publicConfirmationNonces = <String>{};

  PublicForumStatus? publicForumStatus(EntityRef channel) =>
      publicForumStatuses.value[(api.tokens?.accountKey ?? '', channel)];

  /// Fetches the current status. Simultaneous callers share one request.
  Future<PublicForumStatus> loadPublicForumStatus(KaedeChannel channel) {
    final accountKey = api.tokens?.accountKey;
    final parent =
        channel.parentRef == null ? null : _channel(channel.parentRef!);
    if (accountKey == null || !mayBePublicForum(channel, parent)) {
      return Future.value(PublicForumStatus.notPublic);
    }
    final key = (accountKey, channel.ref);
    return _publicForumRequests[key] ??=
        _fetchPublicForumStatus(key).whenComplete(() {
      _publicForumRequests.remove(key);
    });
  }

  Future<PublicForumStatus> _fetchPublicForumStatus(
    (String, EntityRef) key,
  ) async {
    final status = await repository
        .publicForumStatus(key.$2)
        .timeout(const Duration(seconds: 10));
    _storePublicForumStatus(key, status);
    return status;
  }

  Future<PublicForumStatus> confirmPublicForum(
    EntityRef channel, {
    required PublicForumStatus shown,
    String? alias,
  }) async {
    final accountKey = api.tokens?.accountKey;
    if (accountKey == null) throw StateError('No active session');
    final status = await repository.confirmPublicForum(channel,
        shown: shown, alias: alias);
    _storePublicForumStatus((accountKey, channel), status);
    return status;
  }

  void _storePublicForumStatus(
    (String, EntityRef) key,
    PublicForumStatus status,
  ) {
    if (!mounted || api.tokens?.accountKey != key.$1) return;
    publicForumStatuses.value =
        Map.unmodifiable({...publicForumStatuses.value, key: status});
  }

  bool _publicAcknowledged(EntityRef channel) =>
      publicForumStatus(channel)?.acknowledged ?? false;

  /// Whether the server refused this queued message until its author confirms.
  bool needsPublicConfirmation(String nonce) =>
      _publicConfirmationNonces.contains(nonce);

  Future<MobileE2EEClient> e2eeClient() {
    final user = state.user;
    if (user == null) throw StateError('No active encryption account.');
    final account = user.ref.wire;
    final current = _e2eeFuture;
    if (current != null && _e2eeAccount == account) return current;
    if (current != null) {
      // Account transitions normally tear down before replacing state, but
      // retain this fail-closed guard for callers racing a session change.
      unawaited(_queueE2eeTeardown());
    }
    final generation = ++_e2eeGeneration;
    final lifecycleBarrier = _e2eeLifecycleTail;
    late final Future<MobileE2EEClient> candidate;
    candidate = (() async {
      await lifecycleBarrier;
      if (generation != _e2eeGeneration ||
          _e2eeAccount != account ||
          !identical(_e2eeFuture, candidate) ||
          state.user?.ref.wire != account) {
        throw StateError('The encryption session changed during startup.');
      }
      final client = await MobileE2EEClient.initialize(repository, user);
      if (mounted &&
          generation == _e2eeGeneration &&
          state.user?.ref.wire == account) {
        state = state.copyWith(e2eeReady: true);
      }
      return client;
    })()
        .catchError((Object error, StackTrace stackTrace) {
      if (generation == _e2eeGeneration && identical(_e2eeFuture, candidate)) {
        _e2eeFuture = null;
        _e2eeAccount = null;
      }
      Error.throwWithStackTrace(error, stackTrace);
    });
    _e2eeAccount = account;
    _e2eeFuture = candidate;
    return candidate;
  }

  Future<void> _queueE2eeTeardown({
    Future<void> Function()? afterClose,
  }) {
    if (mounted && state.e2eeReady) {
      state = state.copyWith(e2eeReady: false);
    }
    final previous = _e2eeFuture;
    _e2eeFuture = null;
    _e2eeAccount = null;
    _e2eeGeneration += 1;
    final lifecycleBarrier = _e2eeLifecycleTail;
    final teardown = () async {
      await lifecycleBarrier;
      if (previous != null) {
        try {
          await (await previous).close();
        } on Object {
          // Teardown and any requested secure-store deletion remain
          // authoritative if initialization itself failed.
        }
      }
      await afterClose?.call();
    }();
    _e2eeLifecycleTail = teardown.then<void>(
      (_) {},
      onError: (Object _, StackTrace __) {},
    );
    return teardown;
  }

  Future<String> exportE2eeRecovery(String passphrase) async =>
      (await e2eeClient()).exportRecovery(passphrase);

  Future<void> importE2eeRecovery(String bundle, String passphrase) async {
    final user = state.user;
    if (user == null) throw StateError('No active encryption account.');
    await _queueE2eeTeardown(
      afterClose: () async {
        const store = MobileE2EEStore();
        final recovered = await store.openRecovery(
          user.ref.wire,
          bundle,
          passphrase,
        );
        final reset = await repository.resetE2eeIdentity();
        final recoveryAuthorization = e2eeRecoveryAuthorizationFromReset(
          reset,
          user.ref.wire,
        );
        repository.stageE2eeRecoveryAuthorization(recoveryAuthorization);
        await store.clearCheckpoint(user.ref.wire);
        await store.save(recovered.rebasedAfterPasswordReset());
      },
    );
    await e2eeClient();
  }

  Future<void> resetE2eeIdentity() async {
    final accountRef = state.user?.ref.wire;
    if (accountRef == null) throw StateError('No active encryption account.');
    await runE2eeResetAfterQuiescence(
      queueTeardown: _queueE2eeTeardown,
      resetAndReplace: () async {
        repository.discardPendingE2eeRecoveryAuthorization();
        final reset = await repository.resetE2eeIdentity();
        e2eeRecoveryAuthorizationFromReset(reset, accountRef);
        // Starting fresh creates a distinct identity and therefore does not use
        // the same-identity recovery bearer. Its enrollment remains session-fenced.
        repository.discardPendingE2eeRecoveryAuthorization();
        const store = MobileE2EEStore();
        await store.clearCheckpoint(accountRef);
        await store.clear(accountRef);
      },
    );
  }

  Future<void> clearLocalE2eeState() async {
    final accountRef = state.user?.ref.wire ?? _e2eeAccount;
    await _queueE2eeTeardown(
      afterClose: accountRef == null
          ? null
          : () => const MobileE2EEStore().clear(accountRef),
    );
  }

  Future<void> _discardAccountEncryption(String? accountRef) async {
    repository.discardPendingPasswordKey();
    repository.discardPendingE2eeRecoveryAuthorization();
    await _queueE2eeTeardown(
      afterClose: accountRef == null
          ? null
          : () async {
              try {
                await repository.passwordVault.clear(accountRef);
              } on Object {
                // Continue deleting the separately wrapped MLS state.
              }
              try {
                await const MobileE2EEStore().clear(accountRef);
              } on Object {
                // Session teardown must continue even if platform storage is
                // unavailable.
              }
            },
    );
  }

  Future<String?> currentE2eeDeviceId() async {
    final user = state.user;
    if (user == null) return null;
    return (await const MobileE2EEStore().load(user.ref.wire))?.deviceId;
  }

  void setAppActive(bool active) {
    final becameActive = active && !_appActive;
    _appActive = active;
    push.setAppVisibility(
      active: active,
      visibleChannel:
          active && _conversationPaneVisible ? state.selectedChannel : null,
    );
    if (active) {
      _appLockTimer?.cancel();
      _appLockTimer = null;
      unawaited(_lockAfterBackgroundIfNeeded());
      if (becameActive) {
        _catchUpRelationships();
        unawaited(retryRealtime(foreground: true));
      }
      unawaited(_flushOutbox());
      unawaited(_refreshReadBadges());
      unawaited(_activateNotifications());
      if (_conversationPaneVisible) {
        if (state.selectedGuild case final guild?) {
          unawaited(refreshSelfModeration(guild));
        }
      }
    } else {
      _selfModerationRetryTimer?.cancel();
      _selfModerationRetryTimer = null;
      _backgroundedAt ??= DateTime.now();
      unawaited(_scheduleAppLock());
    }
  }

  void setConversationPaneVisible(bool visible) {
    _conversationPaneVisible = visible;
    push.setAppVisibility(
      active: _appActive,
      visibleChannel: _appActive && visible ? state.selectedChannel : null,
    );
    if (visible) {
      if (state.selectedGuild case final guild?) {
        unawaited(refreshSelfModeration(guild));
      }
    } else {
      _selfModerationRetryTimer?.cancel();
      _selfModerationRetryTimer = null;
    }
  }

  bool _isChannelVisible(EntityRef channel) => shouldAcknowledgeVisibleChannel(
        appActive: _appActive,
        conversationPaneVisible: _conversationPaneVisible,
        selectedChannel: state.selectedChannel,
        channel: channel,
      );

  void _setDegradedWarning(DegradedFeature feature, String? warning) {
    final warnings = Map<DegradedFeature, String>.of(state.degradedWarnings);
    if (warning == null) {
      warnings.remove(feature);
    } else {
      warnings[feature] = warning;
    }
    state = state.copyWith(degradedWarnings: Map.unmodifiable(warnings));
  }

  void _applyGatewayHealth(GatewayHealth health) {
    if (state.phase != SessionPhase.ready) return;
    state = state.copyWith(gatewayHealth: health);
    final guild = state.selectedGuild;
    if (health.isConnected && guild != null) {
      requestGuildMembers(guild);
    }
  }

  void _setPushRegistrationWarning(String? warning) {
    _pushRegistrationWarning = warning;
    _publishPushWarning();
  }

  void _setPushRemoteDeliveryWarning(String? warning) {
    _pushRemoteDeliveryWarning = warning;
    _publishPushWarning();
  }

  void _setPushLocalDisplayWarning(String? warning) {
    _pushLocalDisplayWarning = warning;
    _publishPushWarning();
  }

  void _publishPushWarning() {
    if (state.phase != SessionPhase.ready) return;
    final warnings = <String>[
      if (_pushRegistrationWarning != null) _pushRegistrationWarning!,
      if (_pushRemoteDeliveryWarning != null) _pushRemoteDeliveryWarning!,
      if (_pushLocalDisplayWarning != null) _pushLocalDisplayWarning!,
    ];
    final warning = warnings.isEmpty ? null : warnings.join(' ');
    state = warning == null
        ? state.copyWith(clearPushWarning: true)
        : state.copyWith(pushWarning: warning);
  }

  Future<void> retryRealtime({bool foreground = false}) async {
    final tokens = api.tokens;
    if (tokens == null || state.phase != SessionPhase.ready) return;
    try {
      if (foreground) {
        await gateway.reconnectAfterForeground(tokens);
      } else {
        await gateway.connect(tokens);
      }
    } on Object {
      // GatewayClient keeps retrying and publishes the actionable state.
    }
  }

  final _readVersions = <EntityRef, int>{};
  final _firstUnreadTimes = <EntityRef, DateTime>{};
  DateTime? firstUnreadTime(EntityRef channel) => _firstUnreadTimes[channel];

  final _firstUnreadPositions = <EntityRef, EntityRef>{};
  final _manualUnreadPaused = <EntityRef>{};
  bool isManuallyUnread(EntityRef channel) =>
      _manualUnreadPaused.contains(channel);

  void _dismissResolved({
    Map<EntityRef, EntityRef> positions = const {},
    Set<EntityRef> deleted = const {},
    bool Function(EntityRef, String)? relationshipResolved,
  }) {
    final account = api.tokens?.accountKey;
    if (account == null) return;
    push.dismissResolved(NotificationResolution(account,
        positions: positions,
        deleted: deleted,
        relationshipResolved: relationshipResolved));
  }

  ReadBadgeSnapshot _decodeReadSnapshot(Iterable<Map<String, Object?>> records,
      {bool dismiss = true}) {
    final entries = records.map((r) => Map<String, Object?>.of(r)).toList();
    for (final data in entries) {
      final channel = _channelRef(data);
      if (channel == null) continue;
      final version = _asInt(data['read_version']);
      if (version < (_readVersions[channel] ?? 0)) {
        data['read_message_id'] = state.readPositions[channel]?.id.value;
        data['read_message_domain'] =
            state.readPositions[channel]?.domain.value;
        data['unread_count'] = state.unreadCounts[channel] ?? 0;
        data['mention_count'] = state.mentionCounts[channel] ?? 0;
        continue;
      }
      if (data.containsKey('first_unread_at')) {
        _firstUnreadTimes.remove(channel);
        final time =
            DateTime.tryParse(data['first_unread_at']?.toString() ?? '');
        if (time != null) _firstUnreadTimes[channel] = time;
      }
      final first = readPositionFromPayload({
        'read_message_id': data['first_unread_message_id'],
        'read_message_domain': data['first_unread_message_domain']
      });
      if (data.containsKey('first_unread_message_id')) {
        _firstUnreadPositions.remove(channel);
        if (first != null) _firstUnreadPositions[channel] = first;
      }
      if (version > (_readVersions[channel] ?? 0)) {
        if (state.phase == SessionPhase.ready &&
            state.selectedChannel == channel) {
          _manualUnreadPaused.add(channel);
        }
        _pendingAcknowledgements.remove(channel);
        _readVersions[channel] = version;
        final positions = Map<EntityRef, EntityRef>.of(state.readPositions)
          ..remove(channel);
        final cursor = readPositionFromPayload(data);
        if (cursor != null) positions[channel] = cursor;
        state = state.copyWith(readPositions: Map.unmodifiable(positions));
      }
    }
    final badges = decodeReadBadgeSnapshot(entries);
    if (dismiss && badges.positions.isNotEmpty) {
      _dismissResolved(positions: badges.positions);
    }
    return badges;
  }

  Future<void> markMessageUnread(KaedeMessage message) =>
      markChannelUnread(message.channelRef, message: message.ref);

  Future<void> markChannelUnread(EntityRef channel,
      {EntityRef? message}) async {
    final account = api.tokens?.accountKey;
    final generation = _sessionLoadGeneration;
    if (account == null) return;
    final wasPaused = !_manualUnreadPaused.add(channel);
    _pendingAcknowledgements.remove(channel);
    try {
      var snapshot = await repository.readStates();
      if (!_sessionIsCurrent(account, generation)) return;
      var badges = _decodeReadSnapshot(snapshot);
      final current =
          snapshot.where((row) => _channelRef(row) == channel).firstOrNull;
      final target = message ??
          (current == null
              ? null
              : readPositionFromPayload(current, dispatch: true));
      if (target == null || current?['can_read_history'] == false) {
        if (!wasPaused) _manualUnreadPaused.remove(channel);
        return;
      }
      // Preserve the earlier unread position if messages arrived while the menu was open.
      if (message != null || !badges.unread.containsKey(channel)) {
        await repository.acknowledge(channel, target,
            readVersion: _readVersions[channel] ?? 0, markUnread: true);
        if (!_sessionIsCurrent(account, generation)) return;
        snapshot = await repository.readStates();
        if (!_sessionIsCurrent(account, generation)) return;
        badges = _decodeReadSnapshot(snapshot);
      }
      if (!badges.unread.containsKey(channel)) {
        _manualUnreadPaused.remove(channel);
      }
      state = state.copyWith(
        readPositions: badges.positions,
        unreadCounts: badges.unread,
        mentionCounts: badges.mentions,
        visitReadPosition: state.selectedChannel == channel
            ? (badges.positions[channel] ??
                _firstUnreadPositions[channel] ??
                target)
            : state.visitReadPosition,
        visitReadInclusive: state.selectedChannel == channel
            ? !badges.positions.containsKey(channel)
            : state.visitReadInclusive,
      );
      _scheduleMetadataCache(const {'preferences'});
    } on Object {
      if (!wasPaused && _sessionIsCurrent(account, generation)) {
        _manualUnreadPaused.remove(channel);
      }
      rethrow;
    }
  }

  Future<void> markChannelsRead({EntityRef? guild, EntityRef? channel}) async {
    final account = api.tokens?.accountKey;
    final generation = _sessionLoadGeneration;
    if (account == null) return;
    final records = await repository.readStates();
    if (!_sessionIsCurrent(account, generation)) return;
    _decodeReadSnapshot(records, dismiss: false);
    for (final data in records) {
      if (!_sessionIsCurrent(account, generation)) return;
      if (data['can_read_history'] == false) continue;
      final target = _channelRef(data);
      if (target == null || (channel != null && channel != target)) continue;
      if (guild != null &&
          (data['guild_id'].toString() != guild.id.value ||
              data['guild_domain'] != guild.domain.value)) {
        continue;
      }
      final latest = readPositionFromPayload(data, dispatch: true);
      if (latest == null) continue;
      await repository.acknowledge(target, latest,
          readVersion: _readVersions[target] ?? 0);
      _manualUnreadPaused.remove(target);
    }
    final snapshotAfter = await repository.readStates();
    if (!_sessionIsCurrent(account, generation)) return;
    final badges = _decodeReadSnapshot(snapshotAfter);
    state = state.copyWith(
        readPositions: badges.positions,
        unreadCounts: badges.unread,
        mentionCounts: badges.mentions);
    final selected = state.selectedChannel;
    if (selected != null) _dismissReadDividerIfCaughtUp(selected);
    _scheduleMetadataCache(const {'preferences'});
  }

  Future<void> markGuildRead(EntityRef guildRef) =>
      markChannelsRead(guild: guildRef);

  Future<void> acknowledgeVisibleMessage(
      EntityRef channel, EntityRef message) async {
    if (_manualUnreadPaused.contains(channel) ||
        !_isChannelVisible(channel) ||
        state.channelsWithHistoryErrors.contains(channel) ||
        state.loadingChannels.contains(channel)) {
      return;
    }
    if (!(state.messageStore[channel]?.any((item) => item.ref == message) ??
        false)) {
      return;
    }
    await _acknowledge(channel, message);
  }

  Future<void> _openConversationHistory() async {
    final channel = state.selectedChannel;
    final cursor = state.visitReadPosition;
    if (channel != null && savedScrollOffset(channel) != null) {
      final anchor = savedReadingAnchor(channel);
      final hasAnchor = anchor != null &&
          (state.messageStore[channel]?.any((m) => m.ref == anchor) ?? false);
      if (anchor != null && !hasAnchor) {
        await _jumpToMessage(
          anchor,
          expectedChannel: channel,
          nearest: true,
          highlight: false,
        );
      } else {
        await loadMessages();
      }
    } else if (cursor != null && (state.unreadCounts[channel] ?? 0) > 0) {
      await _jumpToMessage(cursor, expectedChannel: channel, nearest: true);
    } else {
      await loadMessages();
    }
  }

  Future<void> jumpToReadPosition() async {
    _manualUnreadPaused.remove(state.selectedChannel);
    final cursor = state.visitReadPosition;
    if (cursor != null) {
      await _jumpToMessage(cursor,
          expectedChannel: state.selectedChannel, nearest: true);
    }
  }

  Future<void> jumpToLatest() async {
    _manualUnreadPaused.remove(state.selectedChannel);
    final channel = state.selectedChannel;
    final selection = _conversationSelectionGeneration;
    if (channel != null) {
      // An explicit jump supersedes automatic background pagination.
      _messageRequestGenerations[channel] =
          (_messageRequestGenerations[channel] ?? 0) + 1;
      _setChannelLoading(channel, false);
    }
    await loadMessages();
    if (!mounted ||
        channel == null ||
        state.selectedChannel != channel ||
        selection != _conversationSelectionGeneration ||
        state.error != null ||
        state.messages.isEmpty) {
      return;
    }
    state = state.copyWith(
        messageJump: MessageJumpRequest(
      channel: channel,
      message: state.messages.last.ref,
      generation: ++_messageJumpGeneration,
    ));
  }

  Future<void> _scheduleAppLock() async {
    final preferences = await SharedPreferences.getInstance();
    if (!(preferences.getBool('biometric_lock') ?? false) ||
        state.phase != SessionPhase.ready) {
      return;
    }
    final seconds = preferences.getInt('biometric_lock_timeout_seconds') ?? 30;
    _appLockTimer?.cancel();
    _appLockTimer = Timer(Duration(seconds: seconds), () {
      if (!_appActive && state.phase == SessionPhase.ready) {
        state = state.copyWith(phase: SessionPhase.locked, clearError: true);
      }
    });
  }

  Future<void> _lockAfterBackgroundIfNeeded() async {
    final backgroundedAt = _backgroundedAt;
    _backgroundedAt = null;
    if (backgroundedAt == null || state.phase != SessionPhase.ready) return;
    final preferences = await SharedPreferences.getInstance();
    if (!(preferences.getBool('biometric_lock') ?? false)) return;
    final seconds = preferences.getInt('biometric_lock_timeout_seconds') ?? 30;
    if (DateTime.now().difference(backgroundedAt) >=
        Duration(seconds: seconds)) {
      state = state.copyWith(phase: SessionPhase.locked, clearError: true);
    }
  }

  static const _expiryMessage = 'Your session expired. Sign in again.';

  Future<void> retryRestore() async {
    if (!state.canRetryRestore || state.phase != SessionPhase.signedOut) return;
    state = const MobileState();
    await restore();
  }

  Future<void> restore() async {
    final authenticationGeneration = ++_authenticationGeneration;
    try {
      final tokens = await api.restore();
      if (authenticationGeneration != _authenticationGeneration) return;
      if (tokens == null) {
        try {
          await systemCalls.reset();
          await api.clearRelayPushState();
        } on Object {
          // Retry stale native state removal at the next signed-out launch.
        }
        if (authenticationGeneration != _authenticationGeneration) return;
        state = MobileState(
          phase: SessionPhase.signedOut,
          error: api.restoredExpired ? _expiryMessage : null,
        );
        return;
      }
      try {
        final relay = await api.relayPushState();
        if (authenticationGeneration != _authenticationGeneration) return;
        _enrolledRelay = relay;
      } on Object {
        // A push registration can be renewed after the login is restored.
      }
      final preferences = await SharedPreferences.getInstance();
      if (authenticationGeneration != _authenticationGeneration) return;
      if (preferences.getBool('biometric_lock') ?? false) {
        state = state.copyWith(phase: SessionPhase.locked);
        return;
      }
      await _loadSession(tokens);
    } on Object catch (error) {
      if (authenticationGeneration != _authenticationGeneration) return;
      final tokens = api.tokens;
      if (tokens != null &&
          _isOffline(error) &&
          await _loadCached(tokens, authenticationGeneration)) {
        await _startSessionServices(
          tokens.accountKey,
          _sessionLoadGeneration,
        );
        return;
      }
      // Only the API client's confirmed expiry event may tear down a login.
      // A protected request can still return 401 after a successful refresh.
      if (authenticationGeneration != _authenticationGeneration) return;
      state = MobileState(
        phase: SessionPhase.signedOut,
        canRetryRestore: true,
        error: error is SessionReadException
            ? 'Could not read your saved login. Try again or sign in again.'
            : userFacingError(error,
                summary: 'Could not restore your session.'),
      );
    }
  }

  Future<void> unlock() async {
    final authenticationGeneration = ++_authenticationGeneration;
    try {
      final authenticated = await LocalAuthentication().authenticate(
        localizedReason: 'Unlock Kaede Chat',
        options: const AuthenticationOptions(
          biometricOnly: false,
          stickyAuth: true,
        ),
      );
      if (!authenticated ||
          authenticationGeneration != _authenticationGeneration) {
        return;
      }
      _backgroundedAt = null;
      _appActive = true;
      push.setAppVisibility(
        active: true,
        visibleChannel: _conversationPaneVisible ? state.selectedChannel : null,
      );
      if (state.user != null) {
        state = state.copyWith(phase: SessionPhase.ready, clearError: true);
        final account = api.tokens?.accountKey;
        if (account != null) {
          await _startSystemCalls(account, _sessionLoadGeneration);
        }
        unawaited(_flushOutbox());
        return;
      }
      state = state.copyWith(phase: SessionPhase.restoring, clearError: true);
      final tokens = api.tokens ?? await api.restore();
      if (authenticationGeneration != _authenticationGeneration) return;
      if (tokens == null) {
        state = state.copyWith(phase: SessionPhase.signedOut);
        return;
      }
      await _loadSession(tokens);
    } on Object catch (error) {
      if (authenticationGeneration != _authenticationGeneration) return;
      state =
          state.copyWith(phase: SessionPhase.locked, error: _message(error));
    }
  }

  Future<void> login(
      {required Domain instance,
      required String identifier,
      required String password,
      String? turnstileToken}) async {
    final authenticationGeneration = ++_authenticationGeneration;
    state =
        state.copyWith(phase: SessionPhase.authenticating, clearError: true);
    try {
      final tokens = await repository.login(
        instance: instance,
        identifier: identifier,
        password: password,
        turnstileToken: turnstileToken,
      );
      if (authenticationGeneration != _authenticationGeneration) return;
      await _loadSession(tokens);
    } on MfaRequired {
      if (authenticationGeneration != _authenticationGeneration) return;
      rethrow;
    } on Object catch (error) {
      if (authenticationGeneration != _authenticationGeneration) return;
      state =
          state.copyWith(phase: SessionPhase.signedOut, error: _message(error));
      if (error is KaedeException && error.code == 'TURNSTILE_REQUIRED') {
        rethrow;
      }
    }
  }

  Future<void> finishMfa(Domain instance, String ticket, String code) async {
    final authenticationGeneration = ++_authenticationGeneration;
    state =
        state.copyWith(phase: SessionPhase.authenticating, clearError: true);
    try {
      final tokens = await repository.finishMfa(instance, ticket, code);
      if (authenticationGeneration != _authenticationGeneration) return;
      await _loadSession(tokens);
    } on Object catch (error) {
      if (authenticationGeneration != _authenticationGeneration) return;
      state =
          state.copyWith(phase: SessionPhase.signedOut, error: _message(error));
    }
  }

  Future<void> _loadSession(SessionTokens tokens) async {
    // The very first /users/@me request can trigger a refresh. Keep the
    // account reference for teardown because the client clears tokens first.
    final loadingAccountRef = tokens.userRef?.wire;
    unawaited(_sessionExpiredSubscription?.cancel());
    _sessionExpiredSubscription = api.sessionExpired.listen((_) {
      if (!api.signedIn) unawaited(_expireSession(loadingAccountRef));
    });
    _pushSessionClosing = false;
    final generation = ++_sessionLoadGeneration;
    _proxyRetries.clear();
    _messageRequestGenerations.clear();
    _cancelCheckpointRefresh();
    _latestReceivedMessages.clear();
    _pendingIncomingMessages.clear();
    _hasReceivedReady = false;
    _lastReadySessionId = null;
    _savedReadingPositions.clear();
    _readVersions.clear();
    _firstUnreadPositions.clear();
    _firstUnreadTimes.clear();
    _manualUnreadPaused.clear();
    _removedGuilds.clear();
    _removedGuildChannels.clear();
    _clearInteractionPresentation();
    _pushRegistrationWarning = null;
    _pushRemoteDeliveryWarning = null;
    _pushLocalDisplayWarning = null;
    final user = await repository.me();
    if (generation != _sessionLoadGeneration) return;
    final resolved = api.tokens ?? tokens.copyWith(userRef: user.ref);
    await api.useTokens(resolved.copyWith(userRef: user.ref));
    _activeAccountKey = resolved.accountKey;
    await contentSafety.load(database, resolved.accountKey);
    contentSafety.resetFreshAuthorizations();
    await reconcileContentSafety();
    final critical = await Future.wait<Object>([
      repository.guilds(),
      repository.dms(),
    ]);
    if (generation != _sessionLoadGeneration) return;
    // Native Answer waits for session readiness. Load independent preferences
    // together so a cold start doesn't spend the ring window on serial requests.
    final (
      liveRelationships,
      authConfiguration,
      settingsLoad,
      guildNavigationLoad,
      guildSettingsLoad,
      guildPrivacyLoad,
      readStatesLoad
    ) = await (
      _optional<List<Map<String, Object?>>?>(
        repository.relationships,
        null,
      ),
      _optional(
        () => repository.authConfig(resolved.instance),
        const <String, Object?>{},
      ),
      _optionalWithWarning(
        repository.settings,
        const <String, Object?>{},
        summary:
            'Account settings could not be loaded. Some preferences may show defaults.',
      ),
      _optionalWithWarning(
        repository.guildNavigation,
        const GuildNavigation(),
        summary:
            'Your guild order could not be loaded. Kaede is showing the default order until sync recovers.',
      ),
      _optionalWithWarning(
        repository.guildNotificationSettingsList,
        const <Map<String, Object?>>[],
        summary:
            'Guild notification preferences could not be loaded. Mention-only defaults may be shown.',
      ),
      _optionalWithWarning(
        repository.guildPrivacySettingsList,
        const <Map<String, Object?>>[],
        summary:
            'Guild privacy preferences could not be loaded. Account defaults may be shown.',
      ),
      _optionalWithWarning(
        repository.readStates,
        const <Map<String, Object?>>[],
        summary:
            'Unread markers could not be loaded. Counts may be incomplete until sync recovers.',
      ),
    ).wait;
    final relationships = liveRelationships ??
        await database.snapshots(resolved.accountKey, 'relationships');
    if (generation != _sessionLoadGeneration) return;
    final settings = settingsLoad.value;
    final parsedUserSettings = UserSettings.fromJson(settings);
    final guildSettings = guildSettingsLoad.value;
    final guildPrivacyRows = guildPrivacyLoad.value;
    final readStates = readStatesLoad.value;
    final rawNotifications = settings['notification_settings'];
    unawaited(mobileTextToSpeech.applySettings(
      rawNotifications is Map<Object?, Object?> ? rawNotifications : null,
    ));
    final notifications = rawNotifications is Map<Object?, Object?>
        ? rawNotifications.map((key, value) => MapEntry('$key', value == true))
        : const <String, bool>{};
    final guildNotificationLevels =
        decodeGuildNotificationLevels(guildSettings);
    final guildNotificationSettings =
        decodeGuildNotificationSettings(guildSettings);
    final guildPrivacySettings = decodeGuildPrivacySettings(guildPrivacyRows);
    final presenceState =
        PresenceControlState.tryParse(settings['presence_state']);
    final presence = presenceState?.effectiveStatus ??
        PresenceStatus.values.firstWhere(
          (value) =>
              value.name == '${settings['presence_preference'] ?? 'online'}',
          orElse: () => PresenceStatus.online,
        );
    if (liveRelationships != null) {
      _clearResolvedRelationships(liveRelationships);
    }
    final badges = _decodeReadSnapshot(readStates);
    final outbox = await database.outboxForAccount(resolved.accountKey);
    final drafts = _decodeDrafts(
      await database.snapshots(resolved.accountKey, 'drafts'),
    );
    if (generation != _sessionLoadGeneration) return;
    final guilds = critical[0] as List<KaedeGuild>;
    final dms = critical[1] as List<KaedeChannel>;
    final guildNavigation = reconcileGuildNavigation(
      guildNavigationLoad.value,
      guilds,
    );
    final preferences = await SharedPreferences.getInstance();
    final initial = resolveInitialConversation(
      saved: preferences.getString(_lastConversationKey(resolved.accountKey)),
      dms: dms,
      guilds: guilds,
    );
    final degradedWarnings = <DegradedFeature, String>{
      if (settingsLoad.warning case final warning?)
        DegradedFeature.accountSettings: warning,
      if (guildNavigationLoad.warning case final warning?)
        DegradedFeature.guildNavigation: warning,
      if (guildSettingsLoad.warning case final warning?)
        DegradedFeature.guildNotifications: warning,
      if (guildPrivacyLoad.warning case final warning?)
        DegradedFeature.guildPrivacy: warning,
      if (readStatesLoad.warning case final warning?)
        DegradedFeature.readStates: warning,
    };
    state = MobileState(
      phase: SessionPhase.ready,
      user: user,
      guilds: guilds,
      guildNavigation: guildNavigation,
      dms: dms,
      selectedGuild: initial?.guildRef,
      selectedChannel: initial?.ref,
      relationships: relationships,
      presencePreference: presence,
      presenceState: presenceState,
      themePreference: parseThemePreference(settings['theme']),
      localePreference: normalizeLanguage(settings['locale']),
      developerMode: parseDeveloperMode(rawNotifications),
      alwaysPlayAnimatedGuildIcons:
          parseAlwaysPlayAnimatedGuildIcons(rawNotifications),
      alwaysPlayAnimatedAvatars:
          parseAlwaysPlayAnimatedAvatars(rawNotifications),
      notificationSettings: notifications,
      guildNotificationLevels: guildNotificationLevels,
      guildNotificationSettings: guildNotificationSettings,
      guildPrivacySettings: guildPrivacySettings,
      dmPrivacy: parsedUserSettings.dmPrivacy,
      defaultGuildDms: parsedUserSettings.defaultGuildDms,
      readPositions: badges.positions,
      visitReadPosition:
          badges.positions[initial?.ref] ?? _firstUnreadPositions[initial?.ref],
      visitReadInclusive: !badges.positions.containsKey(initial?.ref),
      unreadCounts: badges.unread,
      mentionCounts: badges.mentions,
      outbox: outbox,
      drafts: Map.unmodifiable(drafts),
      gatewayHealth: gateway.currentHealth,
      degradedWarnings: Map.unmodifiable(degradedWarnings),
      e2eeActivationEnabled:
          authConfiguration['e2ee_activation_enabled'] == true,
      offline: false,
    );
    unawaited(_persistContentSafety().catchError((Object _) {
      _scheduleSafetyRetry(resolved.accountKey);
    }));
    unawaited(setAppLanguage(state.localePreference));
    _displayNameIndex.clear();
    push.setAppVisibility(
      active: _appActive,
      visibleChannel:
          _appActive && _conversationPaneVisible ? initial?.ref : null,
    );
    if (initial != null) {
      if (!initial.isForum) unawaited(_openConversationHistory());
      if (initial.guildRef case final guild?) {
        unawaited(refreshSelfModeration(guild));
        unawaited(loadActiveThreads(guild));
      }
    }
    _dirtyCacheGroups.addAll(_allCacheGroups);
    await _startSessionServices(resolved.accountKey, generation,
        cacheLists: true);
  }

  Future<void> _startSessionServices(String accountKey, int generation,
      {bool cacheLists = false}) async {
    if (!_sessionReadyIsCurrent(accountKey, generation)) return;
    await _startSystemCalls(accountKey, generation);
    if (cacheLists && _sessionReadyIsCurrent(accountKey, generation)) {
      await _cacheLists();
    }
    if (!_sessionReadyIsCurrent(accountKey, generation)) return;
    await _gatewaySubscription?.cancel();
    await _gatewayHealthSubscription?.cancel();
    if (!_sessionReadyIsCurrent(accountKey, generation)) return;
    _gatewayHealthSubscription = gateway.health.listen(_applyGatewayHealth);
    state = state.copyWith(gatewayHealth: gateway.currentHealth);
    _gatewaySubscription = gateway.events.listen(_onGatewayEvent);
    try {
      final tokens = api.tokens;
      if (tokens == null || tokens.accountKey != accountKey) return;
      await gateway.connect(tokens);
    } on Object {
      // REST and the offline cache remain usable while the realtime transport
      // reconnects independently.
    }
    if (!_sessionReadyIsCurrent(accountKey, generation)) return;
    await _pushTokenSubscription?.cancel();
    if (!_sessionReadyIsCurrent(accountKey, generation)) return;
    await _voipTokenSubscription?.cancel();
    if (!_sessionReadyIsCurrent(accountKey, generation)) return;
    _voipTokenSubscription =
        push.voipTokenChanges.listen((_) => unawaited(_registerPushDevice()));
    _pushTokenSubscription = push.tokenRefresh.listen(
      (token) => unawaited(_registerPushDevice(token: token)),
    );
    await _pushDestinationSubscription?.cancel();
    if (!_sessionReadyIsCurrent(accountKey, generation)) return;
    _pushDestinationSubscription = push.destinations.listen(
      (destination) => unawaited(openPushDestination(destination)),
    );
    await _pushCallSubscription?.cancel();
    if (!_sessionReadyIsCurrent(accountKey, generation)) return;
    _pushCallSubscription = push.callEvents.listen(
      (event) => unawaited(_onSystemCallAction(event)),
    );
    await _relationshipPushSubscription?.cancel();
    if (!_sessionReadyIsCurrent(accountKey, generation)) return;
    _relationshipPushSubscription =
        push.relationshipUpdates.listen((_) => _catchUpRelationships());
    await _pushHealthSubscription?.cancel();
    if (!_sessionReadyIsCurrent(accountKey, generation)) return;
    _pushHealthSubscription = push.health.listen(_setPushRemoteDeliveryWarning);
    if (!_sessionReadyIsCurrent(accountKey, generation)) return;
    if (push.consumeInitialDestination() case final destination?) {
      unawaited(openPushDestination(destination));
    }
    if (push.consumeInitialCallEvent() case final event?) {
      unawaited(_onSystemCallAction(event));
    }
    unawaited(_activateNotifications());
    unawaited(_flushOutbox());
    _outboxTimer?.cancel();
    _outboxTimer = Timer.periodic(
      const Duration(seconds: 10),
      (_) => unawaited(_flushOutbox()),
    );
  }

  Future<void> refreshNavigation() {
    // A mutation or gateway event can arrive while a navigation request is
    // already in flight. Returning only that older request can preserve the
    // pre-mutation guild snapshot until the user leaves and reopens a screen.
    // Coalesce callers, but drain one follow-up request whenever anything
    // invalidated navigation during the active fetch.
    _navigationRefreshQueued = true;
    return _navigationRefresh ??= _drainNavigationRefreshes();
  }

  Future<void> _drainNavigationRefreshes() async {
    try {
      while (_navigationRefreshQueued) {
        _navigationRefreshQueued = false;
        await _refreshNavigation();
      }
    } finally {
      _navigationRefresh = null;
    }
  }

  /// Creates a guild channel and immediately reconciles the navigation
  /// projection so the channel drawer does not depend on a later gateway event
  /// or a full navigation refresh before showing it.
  Future<KaedeChannel> createGuildChannel(
    EntityRef guild,
    Map<String, Object?> request,
  ) async {
    final created = await repository.createChannel(guild, request);
    final guilds = state.guilds.map((candidate) {
      if (candidate.ref != guild) return candidate;
      return candidate.withChannels(
        List.unmodifiable(
          <KaedeChannel>[
            for (final channel in candidate.channels)
              if (channel.ref != created.ref) channel,
            created,
          ],
        ),
      );
    }).toList(growable: false);
    state = state.copyWith(
      guilds: List.unmodifiable(guilds),
      clearError: true,
    );
    _scheduleMetadataCache(const <String>{'guilds'});
    _scheduleNavigationRefresh();
    return created;
  }

  KaedeChannel _withMyThreadMembership(
    KaedeChannel thread,
    Iterable<ThreadMember> members,
  ) {
    final me = state.user?.ref;
    if (me == null || thread.member != null) return thread;
    for (final member in members) {
      if (member.threadRef == thread.ref && member.userRef == me) {
        return thread.copyWith(member: member);
      }
    }
    return thread;
  }

  void _upsertThread(KaedeChannel thread) {
    if (!thread.isThread) return;
    if (thread.guildRef case final guild?
        when _removedGuilds.contains(guild) ||
            !state.guilds.any((candidate) => candidate.ref == guild)) {
      return;
    }
    final previous = _channel(thread.ref);
    final threads = <KaedeChannel>[
      for (final current in state.threads)
        if (current.ref != thread.ref) current,
      thread,
    ];
    Map<EntityRef, List<KaedeMessage>>? messageStore;
    if (thread.parentRef case final parent?) {
      final parentMessages = state.messageStore[parent];
      if (parentMessages != null &&
          parentMessages.any((message) => message.thread?.ref == thread.ref)) {
        messageStore = Map<EntityRef, List<KaedeMessage>>.of(state.messageStore)
          ..[parent] = List<KaedeMessage>.unmodifiable([
            for (final message in parentMessages)
              message.thread?.ref == thread.ref
                  ? message.copyWith(thread: thread)
                  : message,
          ]);
      }
    }
    state = state.copyWith(
      threads: List.unmodifiable(threads),
      messageStore:
          messageStore == null ? null : Map.unmodifiable(messageStore),
    );
    _reconcileChannelHistoryAccess(previous, thread);
  }

  KaedeChannel _upsertThreadBroadcast(KaedeChannel thread) {
    final current = _channel(thread.ref);
    final projected = current?.isThread == true
        ? mergeThreadChannelUpdate(current!, thread.toJson())
        : thread;
    _upsertThread(projected);
    return projected;
  }

  void _removeThread(EntityRef thread) {
    final removed = state.threads.where((candidate) => candidate.ref == thread);
    if (removed.isEmpty) return;
    final threads = state.threads
        .where((candidate) => candidate.ref != thread)
        .toList(growable: false);
    Map<EntityRef, List<KaedeMessage>>? messageStore;
    if (removed.first.parentRef case final parent?) {
      final parentMessages = state.messageStore[parent];
      if (parentMessages != null &&
          parentMessages.any((message) => message.thread?.ref == thread)) {
        messageStore = Map<EntityRef, List<KaedeMessage>>.of(state.messageStore)
          ..[parent] = List<KaedeMessage>.unmodifiable([
            for (final message in parentMessages)
              message.thread?.ref == thread
                  ? message.copyWith(clearThread: true)
                  : message,
          ]);
      }
    }
    state = state.copyWith(
      threads: List.unmodifiable(threads),
      clearChannel: state.selectedChannel == thread,
      messageStore:
          messageStore == null ? null : Map.unmodifiable(messageStore),
    );
  }

  Future<ThreadPage> loadThreads(
    EntityRef parent, {
    bool archived = false,
    bool includeArchived = false,
    DateTime? before,
    String? cursor,
    int limit = 50,
    String? tagId,
    List<String> tagIds = const <String>[],
    String? query,
    int? sortOrder,
  }) async {
    final parentChannel = _channel(parent);
    if (parentChannel == null ||
        !canReadRetainedChannelHistory(parentChannel)) {
      return const ThreadPage(
        threads: <KaedeChannel>[],
        members: <ThreadMember>[],
        hasMore: false,
      );
    }
    final previousPosts = {
      if (parentChannel.isForum)
        for (final thread in state.threads)
          if (thread.parentRef == parent) thread.ref: thread,
    };
    final page = await repository.threads(
      parent,
      archived: archived,
      includeArchived: includeArchived,
      before: before,
      cursor: cursor,
      limit: limit,
      tagId: tagId,
      tagIds: tagIds,
      query: query,
      sortOrder: sortOrder,
    );
    final currentParent = _channel(parent);
    if (currentParent == null ||
        !canReadRetainedChannelHistory(currentParent)) {
      return const ThreadPage(
        threads: <KaedeChannel>[],
        members: <ThreadMember>[],
        hasMore: false,
      );
    }
    final decorated = <KaedeChannel>[];
    for (final thread in page.threads) {
      // A live event may have edited, removed or hidden this post in flight.
      final current = parentChannel.isForum ? _channel(thread.ref) : null;
      if (!identical(current, previousPosts[thread.ref])) {
        if (current != null &&
            current.parentRef == parent &&
            canReadRetainedChannelHistory(current)) {
          decorated.add(current);
        }
        continue;
      }
      final updated = _withMyThreadMembership(thread, page.members);
      _upsertThread(updated);
      decorated.add(updated);
    }
    return ThreadPage(
      threads: decorated,
      members: page.members,
      hasMore: page.hasMore,
      nextCursor: page.nextCursor,
    );
  }

  Future<void> loadActiveThreads(EntityRef guild) async {
    final guildModel =
        state.guilds.where((item) => item.ref == guild).firstOrNull;
    if (guildModel == null ||
        !guildModel.channels.any(canReadRetainedChannelHistory)) {
      return;
    }
    try {
      final page = await repository.activeThreads(guild);
      final currentGuild =
          state.guilds.where((item) => item.ref == guild).firstOrNull;
      if (currentGuild == null) return;
      final readableParents = currentGuild.channels
          .where(canReadRetainedChannelHistory)
          .map((channel) => channel.ref)
          .toSet();
      final incoming = page.threads
          .map((thread) => _withMyThreadMembership(thread, page.members))
          .where((thread) =>
              thread.parentRef != null &&
              readableParents.contains(thread.parentRef) &&
              canReadRetainedChannelHistory(thread))
          .toList(growable: false);
      final incomingRefs = incoming.map((thread) => thread.ref).toSet();
      final threads = <KaedeChannel>[
        for (final thread in state.threads)
          if (thread.guildRef != guild ||
              thread.archived ||
              incomingRefs.contains(thread.ref))
            thread,
        for (final thread in incoming)
          if (!state.threads.any((current) =>
              current.ref == thread.ref && current.guildRef == guild))
            thread,
      ];
      // Prefer the fresh payload for refs already present.
      final fresh = {for (final thread in incoming) thread.ref: thread};
      state = state.copyWith(
        threads: List.unmodifiable(
          threads.map((thread) => fresh[thread.ref] ?? thread),
        ),
      );
    } on Object {
      // Active threads are supplemental navigation. The parent channels and
      // any already-open child remain usable while this projection retries.
    }
  }

  Future<KaedeChannel> fetchThread(EntityRef thread) async {
    final fetched = await repository.channel(thread);
    _upsertThread(fetched);
    return _ensureRequiredThreadEncryption(fetched);
  }

  Future<void> _refreshThreadProjection(EntityRef thread) async {
    final sessionGeneration = _sessionLoadGeneration;
    try {
      final fetched = await repository.channel(thread);
      if (mounted && sessionGeneration == _sessionLoadGeneration) {
        _upsertThread(fetched);
      }
    } on Object {
      // A bare gateway projection remains permissionless and therefore
      // fail-closed until an authoritative fetch succeeds.
    }
  }

  Future<KaedeChannel> _ensureRequiredThreadEncryption(
    KaedeChannel thread,
  ) async {
    if (!thread.isThread ||
        !thread.e2eeRequired ||
        !channelEncryptionPaused(thread)) {
      return thread;
    }
    final existing = _requiredThreadActivations[thread.ref];
    if (existing != null) return existing;
    final sessionGeneration = _sessionLoadGeneration;
    final activation = _activateRequiredThreadEncryption(
      thread,
      sessionGeneration,
    );
    _requiredThreadActivations[thread.ref] = activation;
    try {
      return await activation;
    } finally {
      if (identical(_requiredThreadActivations[thread.ref], activation)) {
        _requiredThreadActivations.remove(thread.ref);
      }
    }
  }

  Future<KaedeChannel> _activateRequiredThreadEncryption(
    KaedeChannel thread,
    int sessionGeneration,
  ) async {
    var current = _channel(thread.ref) ?? thread;
    if (!channelEncryptionPaused(current)) return current;
    Object? activationError;
    try {
      final activated = await (await e2eeClient()).enableRoom(current);
      if (mounted && sessionGeneration == _sessionLoadGeneration) {
        _upsertThread(activated);
      }
      return activated;
    } on Object catch (error) {
      activationError = error;
      // A different client may have won the one-at-a-time activation race.
      // Re-read once before presenting the thread as paused.
      try {
        current = await repository.channel(thread.ref);
      } on Object {
        // Keep the last complete, viewer-specific projection.
      }
    }
    if (mounted && sessionGeneration == _sessionLoadGeneration) {
      _upsertThread(current);
      if (channelEncryptionPaused(current)) {
        state = state.copyWith(
          error: userFacingError(
            activationError,
            summary:
                'Encryption setup is required before anyone can reply. Open this post again to retry',
          ),
        );
      }
    }
    return current;
  }

  Future<KaedeChannel> createThread({
    required KaedeChannel parent,
    required String name,
    String? content,
    int? type,
    List<String> appliedTagIds = const <String>[],
    List<EntityRef> attachments = const <EntityRef>[],
  }) async {
    final created = await repository.createThread(
      parent: parent.ref,
      name: name,
      content: content,
      type: type,
      autoArchiveDuration: parent.defaultAutoArchiveDuration,
      rateLimitPerUser: parent.defaultThreadRateLimitPerUser,
      appliedTagIds: appliedTagIds,
      attachments: attachments,
      mentionUsers: content == null
          ? const <EntityRef>[]
          : _threadMentionReferences(content),
      publicAcknowledged: _publicAcknowledged(parent.ref),
    );
    _upsertThread(created);
    return _ensureRequiredThreadEncryption(created);
  }

  Future<EncryptedForumThreadReservation> reserveEncryptedForumThread({
    required KaedeChannel parent,
    required String name,
    required String clientNonce,
    List<String> appliedTagIds = const <String>[],
  }) async {
    final reserved = await repository.reserveEncryptedForumThread(
      parent: parent.ref,
      name: name,
      clientNonce: clientNonce,
      autoArchiveDuration: parent.defaultAutoArchiveDuration,
      appliedTagIds: appliedTagIds,
    );
    if (reserved.claimed || reserved.channel.starterMessage != null) {
      throw StateError('The encrypted forum starter reservation is invalid.');
    }
    _upsertThread(reserved.channel);
    final active = await _ensureRequiredThreadEncryption(reserved.channel);
    return EncryptedForumThreadReservation(
      channel: active,
      clientNonce: reserved.clientNonce,
      claimed: false,
    );
  }

  Future<KaedeChannel> ensureRequiredThreadEncryption(KaedeChannel thread) =>
      _ensureRequiredThreadEncryption(thread);

  Future<KaedeChannel> claimEncryptedForumStarter({
    required KaedeChannel thread,
    required String clientNonce,
    required Map<String, Object?> e2ee,
    List<EntityRef> attachments = const <EntityRef>[],
    List<EntityRef> mentionUsers = const <EntityRef>[],
  }) async {
    var starter = await repository.claimEncryptedForumStarter(
      thread: thread.ref,
      clientNonce: clientNonce,
      e2ee: e2ee,
      attachments: attachments,
      mentionUsers: mentionUsers,
    );
    final decrypted =
        await (await e2eeClient()).decryptMessage(thread, starter);
    if (decrypted == null) {
      throw StateError(
          'The encrypted forum starter could not be verified locally.');
    }
    starter = decrypted.applyTo(starter);
    final updated = thread.copyWith(starterMessage: starter);
    _upsertThread(updated);
    return updated;
  }

  Future<KaedeChannel> createThreadFromMessage({
    required KaedeChannel parent,
    required KaedeMessage message,
    required String name,
  }) async {
    var created = await repository.createThreadFromMessage(
      parent: parent.ref,
      message: message.ref,
      name: name,
      autoArchiveDuration: parent.defaultAutoArchiveDuration,
      rateLimitPerUser: parent.defaultThreadRateLimitPerUser,
    );
    _upsertThread(created);
    created = await _ensureRequiredThreadEncryption(created);
    _upsertThread(created);
    return created;
  }

  Future<KaedeChannel> updateThread(
    KaedeChannel thread,
    Map<String, Object?> patch,
  ) async {
    final updated = await repository.updateThread(thread.ref, patch);
    _upsertThread(updated);
    return updated;
  }

  Future<void> deleteThread(KaedeChannel thread) async {
    await repository.deleteThread(thread.ref);
    _removeThread(thread.ref);
  }

  Future<void> setThreadFollowed(KaedeChannel thread, bool followed) async {
    final current = _channel(thread.ref) ?? thread;
    if (followed) {
      await repository.joinThread(current.ref);
      final user = state.user;
      if (user != null) {
        _upsertThread(current.copyWith(
          member: ThreadMember(
            threadRef: current.ref,
            userRef: user.ref,
            joinTimestamp: DateTime.now().toUtc(),
          ),
          memberCount: current.memberCount + (current.followed ? 0 : 1),
        ));
      }
    } else {
      await repository.leaveThread(current.ref);
      _upsertThread(current.copyWith(
        clearMember: true,
        memberCount: max(0, current.memberCount - (current.followed ? 1 : 0)),
      ));
    }
  }

  Future<void> setThreadNotificationLevel(
    KaedeChannel thread,
    String notificationLevel,
  ) async {
    const levels = <String>{'inherit', 'all', 'mentions', 'none'};
    if (!levels.contains(notificationLevel)) {
      throw ArgumentError.value(
        notificationLevel,
        'notificationLevel',
        'Unsupported thread notification level',
      );
    }
    final current = _channel(thread.ref) ?? thread;
    final member = current.member;
    if (current.archived || member == null) {
      throw StateError(
          'Join this active thread before changing notifications.');
    }
    await repository.joinThread(
      current.ref,
      notificationLevel: notificationLevel,
    );
    _upsertThread(current.copyWith(
      member: member.copyWith(notificationLevel: notificationLevel),
    ));
  }

  void _scheduleNavigationRefresh() {
    _navigationRefreshTimer?.cancel();
    _navigationRefreshTimer = Timer(
      const Duration(milliseconds: 180),
      () => unawaited(refreshNavigation()),
    );
  }

  Future<void> _refreshNavigation() async {
    final generation = _sessionLoadGeneration;
    final accountKey = api.tokens?.accountKey ?? _activeAccountKey;
    if (accountKey == null || state.phase != SessionPhase.ready) return;
    try {
      final results = await Future.wait<Object>([
        repository.me(),
        repository.guilds(),
        repository.dms(),
        repository.readStates(),
      ]);
      if (generation != _sessionLoadGeneration ||
          state.phase != SessionPhase.ready ||
          api.tokens?.accountKey != accountKey) {
        return;
      }
      final badges = _decodeReadSnapshot(
        results[3] as List<Map<String, Object?>>,
      );
      final refreshedGuilds = preserveGuildHistorySync(
        state.guilds,
        (results[1] as List<KaedeGuild>)
            .where((guild) => !_removedGuilds.contains(guild.ref))
            .toList(growable: false),
      );
      final unread = Map<EntityRef, int>.of(badges.unread)
        ..removeWhere(
          (channel, _) => _removedGuildChannels.containsKey(channel),
        );
      final mentions = Map<EntityRef, int>.of(badges.mentions)
        ..removeWhere(
          (channel, _) => _removedGuildChannels.containsKey(channel),
        );
      final previousChannels = <EntityRef, KaedeChannel>{
        for (final guild in state.guilds)
          for (final channel in guild.channels) channel.ref: channel,
      };
      state = state.copyWith(
        user: results[0] as KaedeUser,
        guilds: refreshedGuilds,
        guildNavigation: reconcileGuildNavigation(
          state.guildNavigation,
          refreshedGuilds,
        ),
        dms: results[2] as List<KaedeChannel>,
        readPositions:
            mergeReadPositions(state.readPositions, badges.positions),
        unreadCounts: Map.unmodifiable(unread),
        mentionCounts: Map.unmodifiable(mentions),
        offline: false,
        clearError: true,
      );
      final continuation = state.dms
          .where((dm) =>
              dm.previousDm != null && dm.previousDm == state.selectedChannel)
          .firstOrNull;
      if (continuation != null) unawaited(selectDm(continuation));
      for (final guild in refreshedGuilds) {
        for (final channel in guild.channels) {
          _reconcileChannelHistoryAccess(
            previousChannels[channel.ref],
            channel,
          );
        }
      }
      for (final dm in state.dms) {
        for (final recipient in dm.recipients) {
          _displayNameIndex[recipient.ref] = recipient.name;
        }
      }
      _setDegradedWarning(DegradedFeature.readStates, null);
      _dirtyCacheGroups.addAll(_allCacheGroups);
      await _cacheLists();
      refreshRelationships().ignore();
      unawaited(_retryGuildNavigation());
      unawaited(_retryGuildNotificationSettings());
      unawaited(_retryGuildPrivacySettings());
    } on Object catch (error) {
      if (_sessionIsCurrent(accountKey, generation)) {
        state = state.copyWith(error: _message(error));
      }
    }
  }

  Future<void> requestFriend(String handle) =>
      _changeRelationship(() => repository.requestFriend(handle));

  Future<void> acceptFriend(EntityRef target) =>
      _changeRelationship(() => repository.acceptFriend(target));

  Future<void> removeRelationship(EntityRef target) =>
      _changeRelationship(() async {
        await repository.removeRelationship(target);
        return {
          'type': 'none',
          'user': {'id': target.id.value, 'origin_domain': target.domain.value},
        };
      }, preserveBlock: true);

  Future<void> setUserBlocked(KaedeUser user, bool blocked) async {
    if (user.ref == state.user?.ref) return;
    await _changeRelationship(() async {
      if (blocked) {
        await repository.block(user.ref);
      } else {
        await repository.unblock(user.ref);
      }
      return {'type': blocked ? 'blocked' : 'none', 'user': user.toJson()};
    });
  }

  Future<void> _changeRelationship(
    Future<Map<String, Object?>> Function() change, {
    bool preserveBlock = false,
  }) async {
    final generation = _sessionLoadGeneration;
    final accountKey = api.tokens?.accountKey;
    if (accountKey == null || state.phase != SessionPhase.ready) return;
    final revision = _relationshipRevision;
    final detail = await change();
    if (!_sessionReadyIsCurrent(accountKey, generation)) return;
    final target = _relationshipTarget(detail);
    if (target == null) {
      await refreshRelationships();
      return;
    }
    final current = state.relationshipType(target);
    if (preserveBlock && current == 'blocked') return;
    if (revision != _relationshipRevision &&
        (current ?? 'none') != detail['type']) {
      // Another device may have advanced this relationship while the write was in flight.
      _relationshipRevision++;
      await refreshRelationships();
      return;
    }
    _applyRelationship(target, detail);
  }

  EntityRef? _relationshipTarget(Map<String, Object?> detail) {
    final user = detail['user'];
    return user is Map ? _entityRef(user['id'], user['origin_domain']) : null;
  }

  void _applyRelationship(EntityRef target, Map<String, Object?> detail) {
    _dismissResolved(
        relationshipResolved: (user, type) =>
            user == target && detail['type'] != type);
    _relationshipRevision++;
    state = state.copyWith(relationships: [
      for (final item in state.relationships)
        if (_relationshipTarget(item) != target) item,
      if (detail['type'] != 'none') detail,
    ]);
    _scheduleMetadataCache(const {'relationships'});
  }

  // Only a complete server response can establish that a request disappeared.
  void _clearResolvedRelationships(List<Map<String, Object?>> relationships) {
    final types = {
      for (final item in relationships)
        if (_relationshipTarget(item) case final user?) user: item['type'],
    };
    _dismissResolved(relationshipResolved: (user, type) => types[user] != type);
  }

  void friendsViewed() {
    _dismissResolved(relationshipResolved: (_, type) => type == 'friend');
  }

  void _catchUpRelationships() {
    // Any list already in flight may predate the push or reconnect.
    _relationshipRevision++;
    refreshRelationships().ignore();
  }

  Future<void> refreshRelationships() {
    final session = _sessionLoadGeneration;
    final account = api.tokens?.accountKey;
    if (account == null || state.phase != SessionPhase.ready) {
      return Future.value();
    }
    final active = _relationshipRefresh;
    if (active != null && active.session == session) return active.result;
    final result = _loadRelationships(account, session).whenComplete(() {
      if (_relationshipRefresh?.session == session) _relationshipRefresh = null;
    });
    _relationshipRefresh = (session: session, result: result);
    return result;
  }

  Future<void> _loadRelationships(String account, int session) async {
    while (_sessionReadyIsCurrent(account, session)) {
      final revision = _relationshipRevision;
      final relationships = await repository.relationships();
      if (!_sessionReadyIsCurrent(account, session)) return;
      // A list fetched before a live event or a local write can already be stale.
      if (revision != _relationshipRevision) continue;
      _relationshipRevision++;
      _clearResolvedRelationships(relationships);
      state = state.copyWith(relationships: relationships);
      _scheduleMetadataCache(const {'relationships'});
      return;
    }
  }

  void applySettings(Map<String, Object?> settings) {
    final rawNotifications = settings['notification_settings'];
    unawaited(mobileTextToSpeech.applySettings(
      rawNotifications is Map<Object?, Object?> ? rawNotifications : null,
    ));
    final notifications = rawNotifications is Map<Object?, Object?>
        ? rawNotifications.map((key, value) => MapEntry('$key', value == true))
        : state.notificationSettings;
    final presenceState =
        PresenceControlState.tryParse(settings['presence_state']) ??
            state.presenceState;
    final presence = presenceState?.effectiveStatus ??
        PresenceStatus.values.firstWhere(
          (value) =>
              value.name ==
              '${settings['presence_preference'] ?? state.presencePreference.name}',
          orElse: () => state.presencePreference,
        );
    state = state.copyWith(
      notificationSettings: notifications,
      dmPrivacy: settings.containsKey('dm_privacy')
          ? UserSettings.fromJson(settings).dmPrivacy
          : state.dmPrivacy,
      defaultGuildDms: settings.containsKey('default_guild_dms')
          ? settings['default_guild_dms'] != false
          : state.defaultGuildDms,
      presencePreference: presence,
      presenceState: presenceState,
      themePreference: parseThemePreference(
        settings['theme'] ?? state.themePreference.name,
      ),
      localePreference:
          normalizeLanguage(settings['locale'] ?? state.localePreference),
      developerMode: settings.containsKey('notification_settings')
          ? parseDeveloperMode(rawNotifications)
          : state.developerMode,
      alwaysPlayAnimatedGuildIcons:
          settings.containsKey('notification_settings')
              ? parseAlwaysPlayAnimatedGuildIcons(rawNotifications)
              : state.alwaysPlayAnimatedGuildIcons,
      alwaysPlayAnimatedAvatars: settings.containsKey('notification_settings')
          ? parseAlwaysPlayAnimatedAvatars(rawNotifications)
          : state.alwaysPlayAnimatedAvatars,
    );
    unawaited(setAppLanguage(state.localePreference));
    _setDegradedWarning(DegradedFeature.accountSettings, null);
  }

  Future<Map<String, Object?>> updateUserSettings(
    Map<String, Object?> patch,
  ) async {
    final updated = await repository.updateSettings(patch);
    applySettings(updated);
    if (patch['apply_default_guild_dms_to_existing'] == true) {
      state = state.copyWith(
        guildPrivacySettings: const <String, GuildPrivacySettings>{},
      );
    }
    _scheduleMetadataCache(const <String>{'preferences'});
    return updated;
  }

  void applyGuildNotificationSettings(GuildNotificationSettings updated) {
    final wire = updated.guildRef.wire;
    final nextSettings = Map<String, GuildNotificationSettings>.of(
      state.guildNotificationSettings,
    )..[wire] = updated;
    final nextLevels = Map<String, String>.of(state.guildNotificationLevels)
      ..[wire] = updated.level;
    state = state.copyWith(
      guildNotificationSettings: Map.unmodifiable(nextSettings),
      guildNotificationLevels: Map.unmodifiable(nextLevels),
    );
    _setDegradedWarning(DegradedFeature.guildNotifications, null);
    _scheduleMetadataCache(const <String>{'preferences'});
  }

  Future<GuildNotificationSettings> updateGuildNotificationSettings(
    EntityRef guild, {
    String? level,
    bool? muted,
    DateTime? muteExpiresAt,
    bool includeMuteExpiresAt = false,
    bool? suppressEveryone,
    bool? suppressRoles,
    bool? mobilePush,
  }) async {
    final previousSettings = state.guildNotificationSettings;
    final previousLevels = state.guildNotificationLevels;
    final current = state.guildNotificationSettingsFor(guild);
    final clearExpiry = muted == false ||
        (muted == true && !includeMuteExpiresAt && muteExpiresAt == null) ||
        (includeMuteExpiresAt && muteExpiresAt == null);
    final nextMuted = muteExpiresAt != null ? true : (muted ?? current.muted);
    final optimistic = current.copyWith(
      level: level,
      muted: nextMuted,
      muteExpiresAt: muteExpiresAt,
      clearMuteExpiresAt: clearExpiry,
      suppressEveryone: suppressEveryone,
      suppressRoles: suppressRoles,
      mobilePush: mobilePush,
    );
    applyGuildNotificationSettings(optimistic);
    try {
      final saved = await repository.updateGuildNotificationSettings(
        guild,
        level: level,
        muted: muted,
        muteExpiresAt: muteExpiresAt,
        includeMuteExpiresAt: includeMuteExpiresAt,
        suppressEveryone: suppressEveryone,
        suppressRoles: suppressRoles,
        mobilePush: mobilePush,
      );
      applyGuildNotificationSettings(saved);
      return saved;
    } on Object {
      state = state.copyWith(
        guildNotificationSettings: previousSettings,
        guildNotificationLevels: previousLevels,
      );
      _scheduleMetadataCache(const <String>{'preferences'});
      rethrow;
    }
  }

  void applyGuildPrivacySettings(GuildPrivacySettings updated) {
    final next = Map<String, GuildPrivacySettings>.of(
      state.guildPrivacySettings,
    )..[updated.guildRef.wire] = updated;
    state = state.copyWith(guildPrivacySettings: Map.unmodifiable(next));
    _setDegradedWarning(DegradedFeature.guildPrivacy, null);
    _scheduleMetadataCache(const <String>{'preferences'});
  }

  Future<GuildPrivacySettings> updateGuildPrivacySettings(
    EntityRef guild, {
    required bool allowDirectMessages,
  }) async {
    final previous = state.guildPrivacySettings;
    final optimistic = state
        .guildPrivacySettingsFor(guild)
        .copyWith(allowDirectMessages: allowDirectMessages);
    applyGuildPrivacySettings(optimistic);
    try {
      final saved = await repository.updateGuildPrivacySettings(
        guild,
        allowDirectMessages: allowDirectMessages,
      );
      applyGuildPrivacySettings(saved);
      return saved;
    } on Object {
      state = state.copyWith(guildPrivacySettings: previous);
      _scheduleMetadataCache(const <String>{'preferences'});
      rethrow;
    }
  }

  Future<void> retryDegradedData() async {
    if (state.phase != SessionPhase.ready) return;
    final pending = Set<DegradedFeature>.of(state.degradedWarnings.keys);
    await Future.wait<void>([
      if (pending.contains(DegradedFeature.accountSettings))
        _retryAccountSettings(),
      if (pending.contains(DegradedFeature.guildNavigation))
        _retryGuildNavigation(),
      if (pending.contains(DegradedFeature.guildNotifications))
        _retryGuildNotificationSettings(),
      if (pending.contains(DegradedFeature.guildPrivacy))
        _retryGuildPrivacySettings(),
      if (pending.contains(DegradedFeature.readStates)) _refreshReadBadges(),
      if (pending.contains(DegradedFeature.acknowledgements))
        _retryPendingAcknowledgements(),
    ]);
  }

  Future<void> _retryAccountSettings() async {
    try {
      applySettings(await repository.settings());
      _scheduleMetadataCache(const <String>{'preferences'});
    } on Object catch (error) {
      _setDegradedWarning(
        DegradedFeature.accountSettings,
        userFacingError(
          error,
          summary:
              'Account settings still could not be loaded. Some preferences may show defaults.',
        ),
      );
    }
  }

  Future<void> _retryGuildNavigation() async {
    try {
      final navigation = reconcileGuildNavigation(
        await repository.guildNavigation(),
        state.guilds,
      );
      state = state.copyWith(guildNavigation: navigation);
      _setDegradedWarning(DegradedFeature.guildNavigation, null);
    } on Object catch (error) {
      _setDegradedWarning(
        DegradedFeature.guildNavigation,
        userFacingError(
          error,
          summary:
              'Your guild order still could not be loaded. Kaede is showing the default order.',
        ),
      );
    }
  }

  Future<void> saveGuildNavigation(GuildNavigation navigation) async {
    if (state.phase != SessionPhase.ready) return;
    final previous = state.guildNavigation;
    final optimistic = reconcileGuildNavigation(navigation, state.guilds);
    state = state.copyWith(guildNavigation: optimistic, clearError: true);
    try {
      final saved = await repository.updateGuildNavigation(optimistic);
      state = state.copyWith(
        guildNavigation: reconcileGuildNavigation(saved, state.guilds),
      );
      _setDegradedWarning(DegradedFeature.guildNavigation, null);
    } on Object catch (error) {
      state = state.copyWith(
        guildNavigation: previous,
        error: userFacingError(
          error,
          summary:
              'Could not save your guild order. The previous layout was restored.',
        ),
      );
    }
  }

  Future<void> _retryGuildNotificationSettings() async {
    try {
      final raw = await repository.guildNotificationSettingsList();
      final levels = decodeGuildNotificationLevels(raw);
      final parsed = decodeGuildNotificationSettings(raw);
      state = state.copyWith(
        guildNotificationLevels: levels,
        guildNotificationSettings: parsed,
      );
      _setDegradedWarning(DegradedFeature.guildNotifications, null);
      _scheduleMetadataCache(const <String>{'preferences'});
    } on Object catch (error) {
      _setDegradedWarning(
        DegradedFeature.guildNotifications,
        userFacingError(
          error,
          summary: 'Guild notification preferences still could not be loaded.',
        ),
      );
    }
  }

  Future<void> _retryGuildPrivacySettings() async {
    try {
      final parsed = decodeGuildPrivacySettings(
        await repository.guildPrivacySettingsList(),
      );
      state = state.copyWith(guildPrivacySettings: parsed);
      _setDegradedWarning(DegradedFeature.guildPrivacy, null);
      _scheduleMetadataCache(const <String>{'preferences'});
    } on Object catch (error) {
      _setDegradedWarning(
        DegradedFeature.guildPrivacy,
        userFacingError(
          error,
          summary: 'Guild privacy preferences still could not be loaded.',
        ),
      );
    }
  }

  Future<void> setPresence(
    PresenceStatus presence, {
    int? durationMinutes,
    bool includeDuration = false,
  }) async {
    final previous = state.presencePreference;
    state = state.copyWith(presencePreference: presence, clearError: true);
    try {
      final body = <String, Object?>{
        'presence_preference': presence.name,
        if (includeDuration || durationMinutes != null)
          'presence_duration_minutes': durationMinutes,
      };
      final settings = await repository.updateSettings(body);
      applySettings(settings);
      _scheduleMetadataCache(const <String>{'preferences'});
    } on Object catch (error) {
      state = state.copyWith(
        presencePreference: previous,
        error: _message(error),
      );
    }
  }

  Future<void> skipActivePresenceSchedule() async {
    applySettings(await repository.updateSettings(
      const <String, Object?>{'presence_skip_active_schedule': true},
    ));
    _scheduleMetadataCache(const <String>{'preferences'});
  }

  Future<void> resetPresenceOverride() async {
    try {
      final settings = await repository.updateSettings(
        const <String, Object?>{'presence_reset_override': true},
      );
      applySettings(settings);
      _scheduleMetadataCache(const <String>{'preferences'});
    } on Object catch (error) {
      state = state.copyWith(error: _message(error));
    }
  }

  Future<void> updatePresenceSchedules(
    List<PresenceScheduleRule> previous,
    List<PresenceScheduleRule> schedules,
  ) =>
      _savePresenceSettings({
        'expected_presence_schedules':
            previous.map((rule) => rule.toJson()).toList(growable: false),
        'presence_schedules':
            schedules.map((rule) => rule.toJson()).toList(growable: false),
      });

  Future<void> updatePresenceTimezone(String timezone) =>
      _savePresenceSettings({'presence_timezone': timezone});

  Future<void> _savePresenceSettings(Map<String, Object?> patch) async {
    final account = api.tokens?.accountKey;
    final generation = _sessionLoadGeneration;
    if (account == null || !_sessionReadyIsCurrent(account, generation)) return;
    try {
      final settings = await repository.updateSettings(patch);
      if (!_sessionReadyIsCurrent(account, generation)) return;
      applySettings(settings);
      _scheduleMetadataCache(const <String>{'preferences'});
    } on KaedeException catch (error) {
      if (error.code != 'PRESENCE_SCHEDULES_CHANGED') rethrow;
      if (!_sessionReadyIsCurrent(account, generation)) return;
      final Map<String, Object?> latest;
      try {
        latest = await repository.settings();
      } on KaedeException {
        throw const UserInputException(
            'Your schedules changed on another device. The latest schedules could not be loaded. Check your connection and try again.');
      }
      if (!_sessionReadyIsCurrent(account, generation)) return;
      applySettings(latest);
      _scheduleMetadataCache(const <String>{'preferences'});
      throw const UserInputException(
          'Your schedules changed on another device. Review the latest schedules and try again.');
    }
  }

  Future<void> selectGuild(KaedeGuild guild) {
    _beginConversationSelection();
    state = state.copyWith(
      selectedGuild: guild.ref,
      clearChannel: true,
      clearMessageJump: true,
    );
    push.setAppVisibility(active: _appActive);
    unawaited(refreshSelfModeration(guild.ref));
    unawaited(loadActiveThreads(guild.ref));
    return Future<void>.value();
  }

  void selectHome() {
    _beginConversationSelection();
    state = state.copyWith(
      clearGuild: true,
      clearChannel: true,
      clearMessageJump: true,
    );
    push.setAppVisibility(active: _appActive);
  }

  Future<KaedeChannel> openDmForUser(KaedeUser peer) async {
    final account = api.tokens?.accountKey;
    final generation = _sessionLoadGeneration;
    if (account == null) throw StateError('No active session');
    final channel = await repository.openDm(peer.handle);
    if (!_sessionReadyIsCurrent(account, generation) ||
        channel.guildRef != null ||
        channel.type != ChannelType.dm ||
        channel.conversationType != 'direct' ||
        channel.recipients
                .where((user) => user.ref != state.user?.ref)
                .singleOrNull
                ?.ref !=
            peer.ref) {
      throw UserInputException(L10n.current.invitePersonUnavailable);
    }
    if (!state.dms.any((dm) => dm.ref == channel.ref)) {
      state = state.copyWith(dms: [channel, ...state.dms]);
      _scheduleMetadataCache({'dms'});
    }
    return channel;
  }

  Future<void> selectDm(KaedeChannel channel) {
    _beginConversationSelection();
    return _selectDm(channel);
  }

  Future<void> _selectDm(KaedeChannel channel) async {
    state = state.copyWith(
      clearGuild: true,
      selectedChannel: channel.ref,
      visitReadPosition: state.readPositions[channel.ref] ??
          _firstUnreadPositions[channel.ref],
      visitReadInclusive: !state.readPositions.containsKey(channel.ref),
      clearVisitReadPosition: !state.readPositions.containsKey(channel.ref) &&
          !_firstUnreadPositions.containsKey(channel.ref),
      clearMessageJump: true,
    );
    push.setAppVisibility(
      active: _appActive,
      visibleChannel:
          _appActive && _conversationPaneVisible ? channel.ref : null,
    );
    unawaited(_rememberConversation(channel.ref));
    await _openConversationHistory();
  }

  Future<void> selectChannel(KaedeChannel channel) {
    _beginConversationSelection();
    return _selectChannel(channel);
  }

  Future<void> _selectChannel(KaedeChannel channel) async {
    if (channel.isThread) _upsertThread(channel);
    state = state.copyWith(
      selectedGuild: channel.guildRef ?? state.selectedGuild,
      selectedChannel: channel.ref,
      visitReadPosition: state.readPositions[channel.ref] ??
          _firstUnreadPositions[channel.ref],
      visitReadInclusive: !state.readPositions.containsKey(channel.ref),
      clearVisitReadPosition: !state.readPositions.containsKey(channel.ref) &&
          !_firstUnreadPositions.containsKey(channel.ref),
      clearMessageJump: true,
    );
    push.setAppVisibility(
      active: _appActive,
      visibleChannel:
          _appActive && _conversationPaneVisible ? channel.ref : null,
    );
    unawaited(_rememberConversation(channel.ref));
    if (channel.guildRef case final guild?) {
      unawaited(refreshSelfModeration(guild));
      requestGuildMembers(guild);
    }
    var selected = channel;
    if (selected.isThread) {
      try {
        selected = await fetchThread(selected.ref);
      } on Object catch (error) {
        final cached = _channel(selected.ref);
        if (cached == null || cached.permissions == BigInt.zero) {
          if (state.selectedChannel == selected.ref) {
            state = state.copyWith(
              error: userFacingError(
                error,
                summary: 'Could not open this thread',
              ),
            );
          }
          return;
        }
        selected = cached;
      }
      if (state.selectedChannel != channel.ref) return;
    }
    if (selected.type == ChannelType.text ||
        selected.type == ChannelType.announcement ||
        selected.isThread ||
        selected.type == ChannelType.dm ||
        selected.type == ChannelType.groupDm) {
      await _openConversationHistory();
    }
  }

  int _beginConversationSelection() {
    _manualUnreadPaused.clear();
    final previous = state.selectedChannel;
    if (previous != null) {
      _messageRequestGenerations[previous] =
          (_messageRequestGenerations[previous] ?? 0) + 1;
      _pendingIncomingMessages.remove(previous);
      _setChannelLoading(previous, false);
    }
    _conversationSelectionGeneration += 1;
    _messageJumpGeneration += 1;
    return _conversationSelectionGeneration;
  }

  Future<void> refreshSelfModeration(EntityRef guild) async {
    final request = ++_selfModerationRequestGeneration;
    final accountKey = api.tokens?.accountKey;
    final sessionGeneration = _sessionLoadGeneration;
    if (accountKey == null ||
        !_sessionIsCurrent(accountKey, sessionGeneration)) {
      return;
    }
    try {
      final status = await repository.selfModerationStatus(guild);
      if (request != _selfModerationRequestGeneration ||
          !_sessionIsCurrent(accountKey, sessionGeneration) ||
          status.guildRef != guild) {
        return;
      }
      final statuses = Map<EntityRef, GuildSelfModerationStatus>.of(
          state.selfModerationByGuild);
      if (status.activeAt()) {
        statuses[guild] = status;
      } else {
        statuses.remove(guild);
      }
      state = state.copyWith(selfModerationByGuild: Map.unmodifiable(statuses));
      _scheduleSelfModerationExpiry(status);
      _scheduleSelfModerationRetry(status);
    } on Object {
      // This is an informational private projection. Authoritative permission
      // checks still happen at the guild home, so a transient refresh failure
      // must not obscure chat or invent a moderation state.
      final cached = state.selfModerationByGuild[guild];
      if (cached != null) _scheduleSelfModerationRetry(cached);
    }
  }

  void _scheduleSelfModerationRetry(GuildSelfModerationStatus status) {
    _selfModerationRetryTimer?.cancel();
    _selfModerationRetryTimer = null;
    if (!shouldRetrySelfModerationStatus(
      status,
      appActive: _appActive,
      conversationPaneVisible: _conversationPaneVisible,
      selectedGuild: state.selectedGuild,
    )) {
      return;
    }
    _selfModerationRetryTimer = Timer(const Duration(seconds: 15), () {
      _selfModerationRetryTimer = null;
      unawaited(refreshSelfModeration(status.guildRef));
    });
  }

  void _scheduleSelfModerationExpiry(GuildSelfModerationStatus status) {
    _selfModerationExpiryTimer?.cancel();
    _selfModerationExpiryTimer = null;
    _selfModerationRetryTimer?.cancel();
    _selfModerationRetryTimer = null;
    if (!status.activeAt() || status.timeoutIndefinite) return;
    final until = status.timeoutUntil;
    if (until == null) return;
    final delay = until.difference(DateTime.now().toUtc());
    if (delay <= Duration.zero) {
      _clearSelfModeration(status.guildRef);
      return;
    }
    _selfModerationExpiryTimer =
        Timer(delay + const Duration(milliseconds: 250), () {
      _selfModerationExpiryTimer = null;
      _selfModerationRetryTimer?.cancel();
      _selfModerationRetryTimer = null;
      _clearSelfModeration(status.guildRef);
      unawaited(refreshSelfModeration(status.guildRef));
    });
  }

  void _clearSelfModeration(EntityRef guild) {
    if (!state.selfModerationByGuild.containsKey(guild)) return;
    final statuses = Map<EntityRef, GuildSelfModerationStatus>.of(
        state.selfModerationByGuild)
      ..remove(guild);
    state = state.copyWith(selfModerationByGuild: Map.unmodifiable(statuses));
  }

  Future<void> _rememberConversation(EntityRef channel) async {
    final accountKey = api.tokens?.accountKey ?? _activeAccountKey;
    if (accountKey == null) return;
    final preferences = await SharedPreferences.getInstance();
    await preferences.setString(_lastConversationKey(accountKey), channel.wire);
  }

  void didOpenFriends() => state = state.copyWith(friendsRequested: false);

  Future<bool> openPushDestination(PushDestination destination) async {
    if (state.phase != SessionPhase.ready) return false;
    final channelRef = destination.channel;
    if (channelRef == null) {
      _catchUpRelationships();
      state = state.copyWith(friendsRequested: true);
      return true;
    }
    KaedeChannel? channel;
    KaedeGuild? guild;
    for (final candidate in state.dms) {
      if (candidate.ref == channelRef) channel = candidate;
    }
    for (final candidateGuild in state.guilds) {
      for (final candidate in candidateGuild.channels) {
        if (candidate.ref == channelRef) {
          guild = candidateGuild;
          channel = candidate;
        }
      }
    }
    if (channel == null) {
      await refreshNavigation();
      for (final candidate in state.dms) {
        if (candidate.ref == channelRef) channel = candidate;
      }
      for (final candidateGuild in state.guilds) {
        for (final candidate in candidateGuild.channels) {
          if (candidate.ref == channelRef) {
            guild = candidateGuild;
            channel = candidate;
          }
        }
      }
    }
    if (channel == null) {
      try {
        final direct = await repository.channel(channelRef);
        if (direct.isThread) {
          _upsertThread(direct);
          channel = direct;
          for (final candidateGuild in state.guilds) {
            if (candidateGuild.ref == direct.guildRef) {
              guild = candidateGuild;
              break;
            }
          }
        }
      } on Object {
        // Fall through to the ordinary unavailable notice.
      }
    }
    if (channel == null) {
      state =
          state.copyWith(error: 'This conversation is no longer available.');
      return false;
    }
    if (destination.message case final message?) {
      return selectAndJumpToMessage(channel, message);
    }
    if (guild != null) {
      state = state.copyWith(selectedGuild: guild.ref);
      await selectChannel(channel);
    } else {
      await selectDm(channel);
    }
    return true;
  }

  Future<List<KaedeMessage>> previousDmMessages(
      EntityRef visible, KaedeChannel source,
      {EntityRef? before}) async {
    final generation = _sessionLoadGeneration;
    final account = api.tokens?.accountKey;
    bool current() =>
        account != null &&
        _sessionIsCurrent(account, generation) &&
        state.selectedChannel == visible;
    if (!current()) return const [];
    final initial = {
      for (final m in state.messageStore[source.ref] ?? const <KaedeMessage>[])
        m.ref: m
    };
    final page = await repository.messages(source.ref, before: before);
    if (!current()) return const [];
    for (final message in page) {
      _acceptFreshSafetyMessage(message);
    }
    final rows =
        await (await e2eeClient()).decryptMessages(source, page.reversed);
    if (!current()) return const [];
    final existing = {
      for (final m in state.messageStore[source.ref] ?? const <KaedeMessage>[])
        m.ref: m
    };
    for (final m in rows) {
      if (identical(initial[m.ref], existing[m.ref]) &&
          existing[m.ref]?.deletedAt == null) {
        existing[m.ref] = m;
      }
    }
    _setChannelMessages(source.ref, mergeMessages(existing.values.toList()));
    return rows;
  }

  Future<void> loadMessages(
      {bool older = false, bool newer = false, EntityRef? around}) async {
    final channel = state.activeChannel;
    if (channel == null ||
        !canReadRetainedChannelHistory(channel) ||
        state.loadingChannels.contains(channel.ref)) {
      return;
    }
    final accountKey = api.tokens?.accountKey;
    final sessionGeneration = _sessionLoadGeneration;
    if (accountKey == null ||
        !_sessionIsCurrent(accountKey, sessionGeneration)) {
      return;
    }
    final channelRef = channel.ref;
    final generation = (_messageRequestGenerations[channelRef] ?? 0) + 1;
    _messageRequestGenerations[channelRef] = generation;
    final existing = state.messageStore[channelRef] ?? const <KaedeMessage>[];
    _setChannelLoading(channelRef, true);
    state = state.copyWith(clearError: true);
    String? encryptionStep;
    try {
      const guildUnavailable = 'FEDERATED_GUILD_HISTORY_UNAVAILABLE';
      Future<List<KaedeMessage>> fetchPage() => repository.messages(
            channelRef,
            before: older && existing.isNotEmpty ? existing.first.ref : null,
            after: newer && existing.isNotEmpty ? existing.last.ref : null,
            around: around,
          );

      late final List<KaedeMessage> page;
      try {
        page = await fetchPage();
      } on KaedeException catch (error) {
        final delay = error.retryAfter;
        if (error.status != 503 ||
            error.code != guildUnavailable ||
            error.details['reason'] != 'local_busy' ||
            delay == null ||
            delay <= Duration.zero ||
            delay > const Duration(seconds: 1)) {
          rethrow;
        }
        await Future<void>.delayed(delay);
        if (!mounted ||
            !_messageRequestIsCurrent(
                channelRef, generation, accountKey, sessionGeneration) ||
            state.selectedChannel != channelRef) {
          return;
        }
        page = await fetchPage();
      }
      var hasMoreAfterAnchor = false;
      var probeUnavailable = false;
      final boundary = page.isEmpty ? null : page.last;
      final guildGap = boundary?.historyPageErrorCode == guildUnavailable;
      final probeNewer = newer &&
          !guildGap &&
          boundary?.historyPageComplete == null &&
          page.length >= 50;
      if ((around != null || probeNewer) && page.isNotEmpty) {
        try {
          final later = await repository.messages(channelRef,
              after: page.first.ref, limit: 1);
          hasMoreAfterAnchor = later.isNotEmpty;
          probeUnavailable = later.isNotEmpty &&
              later.last.historyPageErrorCode == guildUnavailable;
        } on KaedeException catch (error) {
          // Keep the authorized window when only the follow-up probe fails.
          if (error.status != 503 || error.code != guildUnavailable) rethrow;
          probeUnavailable = true;
          hasMoreAfterAnchor = true;
        }
      }
      if (!_messageRequestIsCurrent(
        channelRef,
        generation,
        accountKey,
        sessionGeneration,
      )) {
        return;
      }
      // A partial cached page can jump over missing checkpoints. Keep the
      // original cursor so a retry still requests the missing interval.
      var ordered = guildGap && (older || newer) && existing.isNotEmpty
          ? <KaedeMessage>[]
          : page.reversed.toList();
      for (final message in ordered) {
        _acceptFreshSafetyMessage(message);
      }
      if (channel.encryptionMode == 'e2ee') {
        encryptionStep = 'open_encryption';
        final client = await e2eeClient();
        encryptionStep = 'decrypt_history';
        ordered = await client.decryptMessages(channel, ordered);
        encryptionStep = null;
      }
      if (!_messageRequestIsCurrent(
        channelRef,
        generation,
        accountKey,
        sessionGeneration,
      )) {
        return;
      }
      for (final message in ordered) {
        if (message.thread case final thread?) _upsertThreadBroadcast(thread);
      }
      final withOlder = Set<EntityRef>.of(state.channelsWithOlderMessages);
      final reachedRetainedStart = channel.historyTruncated &&
          !channel.historyRemoteAvailable &&
          channel.oldestAvailableMessageRef != null &&
          page.isNotEmpty &&
          page.last.ref == channel.oldestAvailableMessageRef;
      final authorityHistoryUnavailable = probeUnavailable ||
          guildGap ||
          boundary?.historyPageErrorCode == 'FEDERATED_DM_HISTORY_UNAVAILABLE';
      final hasMore = boundary?.historyPageComplete == false ||
          (boundary?.historyPageComplete == null && page.length >= 50);
      if (!newer &&
          boundary != null &&
          boundary.historyPageComplete != true &&
          (hasMore || around != null || authorityHistoryUnavailable) &&
          !reachedRetainedStart) {
        withOlder.add(channelRef);
      } else if (!newer) {
        withOlder.remove(channelRef);
      }
      final freshReleased = {
        for (final message in ordered)
          if (message.safetyState == null &&
              !message.safetyLocked &&
              !contentSafety.protect(message).safetyLocked)
            message.ref,
      };
      final current = (state.messageStore[channelRef] ?? existing)
          .where((message) =>
              !freshReleased.contains(message.ref) ||
              (message.safetyState != 'pending_review' &&
                  message.safetyState != 'unavailable'))
          .toList();
      final buffered =
          _pendingIncomingMessages.remove(channelRef) ?? const <KaedeMessage>[];
      final withNewer = Set<EntityRef>.of(state.channelsWithNewerMessages);
      if (!older) {
        if (hasMoreAfterAnchor ||
            (newer && (boundary?.historyPageComplete == false || guildGap))) {
          withNewer.add(channelRef);
        } else {
          withNewer.remove(channelRef);
        }
      }
      final liveBuffered =
          withNewer.contains(channelRef) ? const <KaedeMessage>[] : buffered;
      var nextMessages = older || newer
          ? mergeMessages(
              <KaedeMessage>[...ordered, ...current, ...liveBuffered],
            )
          : liveBuffered.isEmpty
              ? ordered
              : mergeMessages(<KaedeMessage>[...ordered, ...liveBuffered]);
      // An empty successful older page cannot carry the per-page terminal
      // marker. Preserve that state on the oldest retained row so ordinary
      // rebuilds show a real conversation start instead of a cache boundary.
      if (older && page.isEmpty && nextMessages.isNotEmpty) {
        final mutable = nextMessages.toList();
        mutable[0] = mutable[0].copyWith(
          historyPageComplete: true,
          clearHistoryPageErrorCode: true,
        );
        nextMessages = List<KaedeMessage>.unmodifiable(mutable);
      }
      _setChannelMessages(
        channelRef,
        nextMessages,
      );
      state = state.copyWith(
        offline: false,
        // Live events can append directly once the page is merged, even while
        // its cache write is still pending.
        loadingChannels:
            Set.unmodifiable({...state.loadingChannels}..remove(channelRef)),
        channelsWithOlderMessages: Set.unmodifiable(withOlder),
        channelsWithNewerMessages: Set.unmodifiable(withNewer),
        channelsWithHistoryErrors: Set.unmodifiable({
          ...state.channelsWithHistoryErrors.where((ref) => ref != channelRef),
          if (authorityHistoryUnavailable) channelRef,
        }),
        error: probeUnavailable || (guildGap && !older)
            ? guildHistoryUnavailableMessage
            : authorityHistoryUnavailable
                ? 'Older messages are temporarily unavailable from this conversation’s home instance. Recent cached messages remain visible. Try again in a moment.'
                : null,
        clearError: !authorityHistoryUnavailable,
      );
      _markMessageRowsDirty(
        channelRef,
        nextMessages.map((message) => message.ref.wire),
      );
      await _cacheMessages(channelRef);
    } on Object catch (error) {
      if (_messageRequestIsCurrent(
        channelRef,
        generation,
        accountKey,
        sessionGeneration,
      )) {
        final buffered = _pendingIncomingMessages.remove(channelRef) ??
            const <KaedeMessage>[];
        final offline = _isOffline(error);
        final accessDenied = error is KaedeException &&
            const {401, 403, 404, 410}.contains(error.status);
        var restored = false;
        if (encryptionStep != null) {
          DebugLog.instance.record(DebugEvent.encryptedHistoryFailed,
              step: encryptionStep,
              error: error,
              status: error is KaedeException ? error.status : null);
        }
        if (!accessDenied &&
            (state.messageStore[channelRef]?.isEmpty ?? true)) {
          try {
            restored = await _restoreCachedMessages(
                channelRef, accountKey, sessionGeneration);
          } on Object {
            // A failed cache read must not hide the reason the history request failed.
          }
        }
        if (!accessDenied &&
            buffered.isNotEmpty &&
            !state.channelsWithNewerMessages.contains(channelRef)) {
          final existingMessages = state.messageStore[channelRef];
          if ((existingMessages != null && existingMessages.isNotEmpty) ||
              channelRef == state.selectedChannel) {
            _setChannelMessages(
              channelRef,
              mergeMessages(<KaedeMessage>[
                ...?existingMessages,
                ...buffered,
              ]),
            );
            for (final item in buffered) {
              unawaited(_cacheMessage(item));
            }
          }
        }
        if (!_messageRequestIsCurrent(
          channelRef,
          generation,
          accountKey,
          sessionGeneration,
        )) {
          return;
        }
        final purge =
            accessDenied ? _purgeRetainedChannelHistory(channelRef) : null;
        state = state.copyWith(
          offline: offline,
          channelsWithHistoryErrors: Set.unmodifiable(
              {...state.channelsWithHistoryErrors, channelRef}),
          error: offline && restored
              ? 'Offline — showing saved messages.'
              : encryptionStep == null
                  ? _message(error)
                  : userFacingError(error,
                      summary:
                          'Could not open encrypted messages on this device.',
                      fallback:
                          'Tap Retry. If this continues, turn on Debug logging in Settings under Troubleshooting and try again.'),
        );
        if (purge != null) await purge;
      }
    } finally {
      if (mounted &&
          _messageRequestIsCurrent(
            channelRef,
            generation,
            accountKey,
            sessionGeneration,
          )) {
        _setChannelLoading(channelRef, false);
        if (_checkpointChannel == channelRef) {
          _scheduleCheckpointRefresh(channelRef);
        }
      }
    }
  }

  Future<({String nonce, String? deliveryStatus})?> send(
    EntityRef channel,
    String content, {
    List<EntityRef> attachments = const <EntityRef>[],
    EntityRef? replyTo,
    EntityRef? replyAuthor,
    List<EntityRef> mentionUsers = const <EntityRef>[],
    List<EntityRef> stickerIds = const <EntityRef>[],
    List<KaedeStickerItem> stickerItems = const <KaedeStickerItem>[],
    List<Map<String, Object?>> encryptedAttachments = const [],
    bool notify = true,
    bool tts = false,
    bool voiceMessage = false,
  }) async {
    if (content.trim().isEmpty &&
        attachments.isEmpty &&
        stickerIds.isEmpty &&
        stickerItems.isEmpty) {
      return null;
    }
    final tokens = api.tokens;
    if (tokens == null) throw StateError('No active session');
    final generation = _sessionLoadGeneration;
    final accountKey = tokens.accountKey;
    final channelState = _channel(channel);
    if (channelState == null) {
      throw StateError('This conversation is unavailable.');
    }
    if (channelEncryptionPaused(channelState)) {
      throw StateError(
        'End-to-end encryption must finish before replies can be sent.',
      );
    }
    if (channelState.proxyOnly) {
      if (channelState.encryptionMode != 'plaintext' ||
          attachments.isNotEmpty ||
          encryptedAttachments.isNotEmpty ||
          stickerIds.isNotEmpty ||
          stickerItems.isNotEmpty ||
          replyTo != null ||
          replyAuthor != null ||
          tts ||
          voiceMessage) {
        throw const UserInputException(
            'Only plain text messages can be sent here.');
      }
      // A lost response may follow a committed send. Retry the same draft
      // with its original nonce, without writing a durable outbox entry.
      final text = content.trim();
      final previous = _proxyRetries[channel];
      final nonce = previous != null && previous.text == text
          ? previous.nonce
          : const Uuid().v4();
      _proxyRetries[channel] = (text: text, nonce: nonce);
      final result = await repository.sendMessage(channel,
          content: text,
          nonce: nonce,
          mentionUsers: mentionUsers,
          publicAcknowledged: _publicAcknowledged(channel));
      if (!_sessionIsCurrent(accountKey, generation)) return null;
      if (result['history_transient'] != true || result['id'] == null) {
        throw const UserInputException(
            'Could not confirm delivery. Try again.');
      }
      if (_proxyRetries[channel]?.nonce == nonce) _proxyRetries.remove(channel);
      // The POST can overtake earlier checkpoints. Read the ordered page.
      _scheduleCheckpointRefresh(channel);
      return (nonce: nonce, deliveryStatus: 'sent');
    }
    final nonce = const Uuid().v4();
    Map<String, Object?>? e2ee;
    String? wireContent = content.trim().isEmpty ? null : content.trim();
    var resolvedMentionUsers = List<EntityRef>.of(mentionUsers);
    if (channelState.encryptionMode == 'e2ee') {
      if (stickerIds.length != stickerItems.length ||
          !stickerIds.every(
            (ref) => stickerItems.any((item) => item.ref == ref),
          )) {
        throw StateError(
          'Encrypted sticker metadata must match the selected stickers.',
        );
      }
      if (attachments.length != encryptedAttachments.length) {
        throw StateError(
            'Encrypted attachments must be uploaded with their encrypted manifest.');
      }
      final repliedUser = notify ? replyAuthor : null;
      final allowedMentions = <String, Object?>{
        'parse': channelState.guildRef == null
            ? const <String>['users']
            : const <String>['everyone', 'roles', 'users'],
        'users': const <String>[],
        'roles': const <String>[],
        'replied_user': repliedUser != null,
      };
      final mentionIntent = mobileRichMessageMentionIntent(
        <String, Object?>{
          'content': wireContent,
          'components': const <Object?>[],
          'allowed_mentions': allowedMentions,
        },
      );
      final directMentions = mentionUsers.map((item) => item.wire).toSet();
      if (directMentions.length != mentionIntent.userRefs.length ||
          !directMentions.containsAll(mentionIntent.userRefs)) {
        throw StateError(
          'Encrypted mentions must use exact fully qualified user tokens.',
        );
      }
      if (channelState.guildRef case final EntityRef guildRef) {
        final guild =
            state.guilds.where((item) => item.ref == guildRef).firstOrNull;
        if (guild == null) {
          throw StateError(
            'The current guild roster is unavailable for encrypted mentions.',
          );
        }
        resolvedMentionUsers = expandedMobileEncryptedGuildMentionRecipients(
          userRefs: mentionIntent.userRefs,
          roleRefs: mentionIntent.roleRefs,
          everyone: mentionIntent.everyone,
          guild: guild,
          members: state.guildMembers[guildRef] ?? const <GuildMember>[],
          canMentionEveryone: channelState.allows(Permission.administrator) ||
              channelState.allows(Permission.mentionEveryone),
          repliedUser: repliedUser,
        );
      } else {
        resolvedMentionUsers = <EntityRef>{
          ...mentionIntent.userRefs.map(EntityRef.parse),
          if (repliedUser != null) repliedUser,
        }.toList()
          ..sort((left, right) => left.wire.compareTo(right.wire));
      }
      e2ee = await (await e2eeClient()).encryptMessage(
        channelState,
        wireContent ?? '',
        attachments: encryptedAttachments,
        mentionUserRefs: resolvedMentionUsers,
        referencedMessage: replyTo,
        repliedUserRef: repliedUser,
        rich: MobileEncryptedRichMessageOptions(
          stickerItems: stickerItems,
          tts: tts,
          voiceMessage: voiceMessage,
          flags: voiceMessage ? 1 << 13 : 0,
          allowedMentions: allowedMentions,
        ),
      );
      wireContent = null;
    }
    final payload = <String, Object?>{
      'content': wireContent,
      if (e2ee != null) 'e2ee': e2ee,
      'attachments': attachments.map((item) => item.wire).toList(),
      if (replyTo != null) 'reply_to': replyTo.wire,
      if (notify && replyAuthor != null) 'reply_author': replyAuthor.wire,
      'mention_users': resolvedMentionUsers.map((item) => item.wire).toList(),
      if (stickerIds.isNotEmpty && e2ee == null)
        'sticker_ids': stickerIds.map((item) => item.wire).toList(),
      if (tts) 'tts': true,
      if (voiceMessage) 'voice_message': true,
      if (_publicAcknowledged(channel)) 'public_acknowledged': true,
    };
    await database.enqueue(
      nonce: nonce,
      accountKey: tokens.accountKey,
      channelRef: channel.wire,
      payload: payload,
    );
    if (!_sessionIsCurrent(accountKey, generation)) {
      await database.deleteOutbox(nonce);
      throw StateError('The active account changed before the message sent.');
    }
    await _syncOutbox();
    final deliveryStatus = await _deliverOutboxItem(OutboxItem(
      nonce: nonce,
      channelRef: channel.wire,
      payload: payload,
      attempts: 0,
      state: 'pending',
      createdAt: DateTime.now(),
    ));
    return (nonce: nonce, deliveryStatus: deliveryStatus);
  }

  Future<KaedeMessage> createPoll(
    EntityRef channel,
    RichPollDraft poll,
  ) async {
    final target = _channel(channel);
    if (target == null) {
      throw StateError('This conversation is unavailable.');
    }
    if (target.encryptionMode == 'e2ee') {
      final client = await e2eeClient();
      final envelope = await client.encryptMessage(
        target,
        '',
        rich: MobileEncryptedRichMessageOptions(poll: poll.toJson()),
      );
      final raw = await repository.sendMessage(channel, e2ee: envelope);
      var message = KaedeMessage.fromJson(raw);
      final decrypted = await client.decryptMessage(target, message);
      if (decrypted == null) {
        throw StateError('The encrypted poll could not be verified locally.');
      }
      message = decrypted.applyTo(message);
      await _acceptRichMessage(message);
      return message;
    }
    final message = await repository.createPollMessage(
      channel,
      poll,
      publicAcknowledged: _publicAcknowledged(channel),
    );
    await _acceptRichMessage(message);
    return message;
  }

  Future<MessageForwardResult> forwardMessage(
    KaedeMessage source,
    List<EntityRef> destinationChannels, {
    String? content,
    bool discloseEncryptedToPlaintext = false,
  }) async {
    if (destinationChannels.isEmpty || destinationChannels.length > 5) {
      throw StateError('Choose between one and five forwarding destinations.');
    }
    final targets = destinationChannels.map(_channel).toList(growable: false);
    if (targets.any((target) => target == null)) {
      throw StateError('A forwarding destination is unavailable.');
    }
    final sourceChannel = _channel(source.channelRef);
    final requester = state.user?.ref;
    final accountKey = api.tokens?.accountKey;
    final generation = _sessionLoadGeneration;
    if (sourceChannel == null || requester == null || accountKey == null) {
      throw StateError('The forward source is unavailable.');
    }
    if (sourceChannel.encryptionMode == 'e2ee' &&
        targets.any((target) => target!.encryptionMode == 'plaintext') &&
        !discloseEncryptedToPlaintext) {
      throw StateError(
        'Confirm before disclosing an encrypted snapshot to a plaintext conversation.',
      );
    }
    final needsEncryption =
        targets.any((target) => target!.encryptionMode == 'e2ee');
    final client = needsEncryption ? await e2eeClient() : null;
    final result = await executeMobilePreparedForward(
      repository: repository,
      sourceMessage: source,
      sourceChannel: sourceChannel,
      destinationChannels: targets.cast<KaedeChannel>(),
      requester: requester,
      e2eeClient: client,
      note: content,
    );
    if (!_sessionIsCurrent(accountKey, generation)) {
      throw StateError('The active account changed while forwarding.');
    }
    for (final forwarded in result.forwards) {
      var message = forwarded.message;
      final target = _channel(forwarded.destination);
      if (target?.encryptionMode == 'e2ee') {
        final decrypted = await client!.decryptMessage(target!, message);
        if (decrypted == null) {
          throw StateError(
            'A forwarded encrypted snapshot could not be verified locally.',
          );
        }
        message = decrypted.applyTo(message);
      }
      if (!_sessionIsCurrent(accountKey, generation)) {
        throw StateError('The active account changed while forwarding.');
      }
      await _acceptRichMessage(message);
    }
    return result;
  }

  Future<KaedeMessage> finalizePoll(KaedeMessage source) async {
    final channel = _channel(source.channelRef);
    if (channel == null ||
        !canReadRetainedChannelHistory(channel) ||
        source.authorRef != state.user?.ref ||
        source.poll == null ||
        source.poll!.isClosed() ||
        state.selfModerationByGuild[channel.guildRef]?.activeAt() == true) {
      throw StateError('You cannot end this poll.');
    }
    final message = await repository.finalizePoll(
      channel: source.channelRef,
      message: source.ref,
    );
    _replaceStoredMessage(message);
    await _cacheMessage(message);
    return message;
  }

  Future<KaedeMessage> publishAnnouncement(KaedeMessage source) async {
    final message = await repository.publishAnnouncement(
      source.channelRef,
      source.ref,
    );
    _replaceStoredMessage(message);
    _markMessageRowsDirty(message.channelRef, {message.ref.wire});
    await _cacheMessage(message);
    return message;
  }

  // A reply can arrive before the visible-message acknowledgement completes.
  void _dismissReadDividerIfCaughtUp(EntityRef channel) {
    final anchor = state.visitReadPosition;
    if (anchor == null ||
        channel != state.selectedChannel ||
        (state.unreadCounts[channel] ?? 0) > 0) {
      return;
    }
    for (final message in state.messages.reversed) {
      if (compareReadPositions(message.ref, anchor) <= 0) break;
      if (message.authorRef == state.user?.ref) {
        _dismissReadDividerAfterSend(message);
        if (state.visitReadPosition == null) return;
      }
    }
  }

  void _dismissReadDividerAfterSend(KaedeMessage message) {
    final channel = message.channelRef;
    final anchor = state.visitReadPosition;
    if (anchor == null ||
        message.authorRef != state.user?.ref ||
        !_isChannelVisible(channel) ||
        isManuallyUnread(channel) ||
        (state.unreadCounts[channel] ?? 0) > 0 ||
        compareReadPositions(message.ref, anchor) <= 0 ||
        message.deliveryStatus == 'failed' ||
        message.deliveryStatus == 'retrying' ||
        message.deliveryStatus == 'pending') {
      return;
    }
    state =
        state.copyWith(clearVisitReadPosition: true, visitReadInclusive: false);
  }

  Future<void> _acceptRichMessage(KaedeMessage message) async {
    _dismissReadDividerAfterSend(message);
    final latest = _latestReceivedMessages[message.channelRef];
    if (latest == null || compareReadPositions(message.ref, latest) > 0) {
      _latestReceivedMessages[message.channelRef] = message.ref;
    }
    if (state.loadingChannels.contains(message.channelRef)) {
      if (!state.channelsWithNewerMessages.contains(message.channelRef)) {
        _pendingIncomingMessages
            .putIfAbsent(message.channelRef, () => <KaedeMessage>[])
            .add(message);
      }
      await _cacheMessage(message);
      return;
    }
    if (state.channelsWithNewerMessages.contains(message.channelRef)) {
      await _cacheMessage(message);
      return;
    }
    final existing =
        state.messageStore[message.channelRef] ?? const <KaedeMessage>[];
    final fast = appendNewestMessage(existing, message);
    _setChannelMessages(
      message.channelRef,
      fast ?? mergeMessages(<KaedeMessage>[...existing, message]),
    );
    await _cacheMessage(message);
  }

  void _replaceStoredMessage(KaedeMessage message) {
    final existing = state.messageStore[message.channelRef];
    if (existing == null) return;
    _setChannelMessages(
      message.channelRef,
      existing
          .map((item) => item.ref == message.ref ? message : item)
          .toList(growable: false),
    );
  }

  void setDraft(EntityRef channel, String content) {
    final tokens = api.tokens;
    if (tokens == null || state.phase != SessionPhase.ready) return;
    final normalized = content;
    final drafts = Map<EntityRef, String>.of(state.drafts);
    if (normalized.isEmpty) {
      drafts.remove(channel);
    } else {
      drafts[channel] = normalized;
    }
    state = state.copyWith(drafts: Map.unmodifiable(drafts));
    if (_channel(channel)?.proxyOnly == true) {
      if (_proxyRetries[channel]?.text != content.trim()) {
        _proxyRetries.remove(channel);
      }
      return;
    }
    final accountKey = tokens.accountKey;
    final generation = _sessionLoadGeneration;
    unawaited(_queueCacheWrite(() async {
      if (!_cacheSessionIsCurrent(accountKey, generation)) return;
      if (normalized.isEmpty) {
        await database.removeSnapshot(accountKey, 'drafts', channel.wire);
      } else {
        await database.putSnapshot(
          accountKey,
          'drafts',
          channel.wire,
          <String, Object?>{
            'channel_ref': channel.wire,
            'text': normalized,
          },
        );
      }
    }));
  }

  Future<void> retrySend(String nonce) async {
    // The author may have confirmed the forum since this message was queued.
    final item = state.outbox.where((item) => item.nonce == nonce).firstOrNull;
    if (item != null) {
      final status = publicForumStatus(EntityRef.parse(item.channelRef));
      if (status != null &&
          status.acknowledged !=
              (item.payload['public_acknowledged'] == true)) {
        await database.updateOutboxPayload(nonce, <String, Object?>{
          ...item.payload,
          'public_acknowledged': status.acknowledged,
        });
      }
    }
    _publicConfirmationNonces.remove(nonce);
    await database.retryOutboxNow(nonce);
    await _syncOutbox();
    await _flushOutbox();
  }

  Future<void> discardSend(String nonce) async {
    _publicConfirmationNonces.remove(nonce);
    await database.deleteOutbox(nonce);
    await _syncOutbox();
  }

  Future<void> replaceMessage(KaedeMessage message, String content) async {
    final accountKey = api.tokens?.accountKey;
    final generation = _sessionLoadGeneration;
    if (accountKey == null || !_sessionIsCurrent(accountKey, generation)) {
      return;
    }
    final channel = _channel(message.channelRef);
    if (channel == null) throw StateError('This conversation is unavailable.');
    if (!canEditMessage(channel, message, state.user?.ref) ||
        state.selfModerationByGuild[channel.guildRef]?.activeAt() == true) {
      throw StateError('You cannot edit this message.');
    }
    if (channelEncryptionPaused(channel)) {
      throw StateError(
        'End-to-end encryption must finish before messages can be edited.',
      );
    }
    Map<String, Object?>? e2ee;
    String? wireContent = content;
    if (channel.encryptionMode == 'e2ee') {
      if (!message.clientContentAvailable) {
        throw StateError(
          'This encrypted message is unavailable on this device and cannot be edited.',
        );
      }
      final rich = mobileEncryptedRichEditOptions(message);
      e2ee = await (await e2eeClient()).encryptMessage(
        channel,
        content,
        operation: 'edit',
        targetMessage: message.ref,
        attachments: message.decryptedAttachments,
        mentionUserRefs: message.mentionUserRefs,
        referencedMessage: message.reference,
        repliedUserRef: message.e2ee?['message_replied_user_ref'] == null
            ? null
            : EntityRef.parse(
                message.e2ee!['message_replied_user_ref']! as String,
              ),
        rich: rich,
      );
      wireContent = null;
    }
    var updated = await repository.editMessage(
      message.channelRef,
      message.ref,
      wireContent,
      e2ee: e2ee,
    );
    if (channel.encryptionMode == 'e2ee') {
      updated = updated.copyWith(
        content: content,
        e2eeVerified: true,
        decryptedAttachments: message.decryptedAttachments,
        decryptedAllowedMentions: message.decryptedAllowedMentions,
        embeds: message.embeds,
        components: message.components,
        stickerItems: message.stickerItems,
        tts: message.tts,
        flags: message.flags,
      );
    }
    if (!_sessionIsCurrent(accountKey, generation)) return;
    final messages = state.messageStore[message.channelRef];
    if (messages != null) {
      _setChannelMessages(
        message.channelRef,
        messages
            .map((item) => item.ref == updated.ref ? updated : item)
            .toList(),
      );
      _markMessageRowsDirty(message.channelRef, {updated.ref.wire});
    }
    await _cacheMessages(message.channelRef);
  }

  Future<void> removeMessage(KaedeMessage message) async {
    final accountKey = api.tokens?.accountKey;
    final generation = _sessionLoadGeneration;
    if (accountKey == null || !_sessionIsCurrent(accountKey, generation)) {
      return;
    }
    final channel = _channel(message.channelRef);
    if (channel == null ||
        !canDeleteMessage(channel, message, state.user?.ref)) {
      throw StateError('You cannot delete this message.');
    }
    await repository.deleteMessage(message.channelRef, message.ref);
    if (!_sessionIsCurrent(accountKey, generation)) return;
    _dismissResolved(deleted: {message.ref});
    _evictMessages({message.ref});
    contentSafety.deletedMessages.add(message.ref.wire);
    _purgeDeletedPlaintext();
    final messages = state.messageStore[message.channelRef];
    if (messages != null) {
      _setChannelMessages(
        message.channelRef,
        messages.where((item) => item.ref != message.ref).toList(),
      );
    }
    await _cacheMessages(message.channelRef);
  }

  Future<void> setMessagePinned(KaedeMessage message, bool pinned) async {
    final channel = _channel(message.channelRef);
    if (channel == null ||
        !canReadRetainedChannelHistory(channel) ||
        !canPinMessages(channel)) {
      return;
    }
    if (pinned) {
      await repository.pin(message.channelRef, message.ref);
    } else {
      await repository.unpin(message.channelRef, message.ref);
    }
    final messages = state.messageStore[message.channelRef];
    if (messages == null) return;
    _setChannelMessages(
      message.channelRef,
      messages
          .map((item) =>
              item.ref == message.ref ? item.copyWith(pinned: pinned) : item)
          .toList(growable: false),
    );
    _markMessageRowsDirty(message.channelRef, {message.ref.wire});
    await _cacheMessages(message.channelRef);
  }

  Future<void> clearMessageReactions(
    KaedeMessage message, {
    String? emoji,
  }) async {
    final accountKey = api.tokens?.accountKey;
    final generation = _sessionLoadGeneration;
    if (accountKey == null || !_sessionIsCurrent(accountKey, generation)) {
      return;
    }
    final channel = _channel(message.channelRef);
    if (channel == null || !canClearMessageReactions(channel)) {
      throw StateError('You cannot clear reactions in this conversation.');
    }
    if (emoji == null) {
      await repository.clearReactions(message.channelRef, message.ref);
    } else {
      await repository.clearReactionGroup(
        message.channelRef,
        message.ref,
        emoji,
      );
    }
    if (!_sessionIsCurrent(accountKey, generation)) return;
    _applyReactionClear(message.ref, emoji: emoji);
  }

  Future<void> loadAround(EntityRef message) => loadMessages(around: message);

  /// Loads the page containing [message] and asks the mounted (or next mounted)
  /// channel view to scroll to and briefly highlight it.
  Future<void> jumpToMessage(
    EntityRef message, {
    EntityRef? expectedChannel,
  }) async {
    await _jumpToMessage(message, expectedChannel: expectedChannel);
  }

  /// Selects [channel] and reveals [message] only if no newer conversation
  /// selection or caller cancellation supersedes this request while loading.
  Future<bool> selectAndJumpToMessage(
    KaedeChannel channel,
    EntityRef message, {
    bool Function()? shouldContinue,
  }) async {
    if (shouldContinue?.call() == false) return false;
    final selectionGeneration = _beginConversationSelection();
    final selection =
        channel.guildRef == null ? _selectDm(channel) : _selectChannel(channel);
    await selection;
    if (shouldContinue?.call() == false) return false;
    return _jumpToMessage(
      message,
      expectedChannel: channel.ref,
      expectedSelectionGeneration: selectionGeneration,
      shouldContinue: shouldContinue,
    );
  }

  Future<bool> _jumpToMessage(
    EntityRef message, {
    EntityRef? expectedChannel,
    int? expectedSelectionGeneration,
    bool Function()? shouldContinue,
    bool nearest = false,
    bool highlight = true,
  }) async {
    if (shouldContinue?.call() == false) return false;
    final channel = state.activeChannel;
    if (channel == null || !canReadRetainedChannelHistory(channel)) {
      return false;
    }
    final channelRef = channel.ref;
    if (expectedChannel != null && channelRef != expectedChannel) return false;
    if (expectedSelectionGeneration != null &&
        !messageJumpSelectionIsCurrent(
          expectedGeneration: expectedSelectionGeneration,
          currentGeneration: _conversationSelectionGeneration,
          expectedChannel: channelRef,
          activeChannel: state.activeChannel?.ref,
        )) {
      return false;
    }
    if (state.loadingMessages) return false;
    final generation = ++_messageJumpGeneration;
    await loadAround(message);
    if (!mounted ||
        generation != _messageJumpGeneration ||
        state.activeChannel?.ref != channelRef ||
        shouldContinue?.call() == false ||
        (expectedSelectionGeneration != null &&
            !messageJumpSelectionIsCurrent(
              expectedGeneration: expectedSelectionGeneration,
              currentGeneration: _conversationSelectionGeneration,
              expectedChannel: channelRef,
              activeChannel: state.activeChannel?.ref,
            ))) {
      return false;
    }
    if (state.error != null || state.messages.isEmpty) return false;
    var target = message;
    if (!state.messages.any((item) => item.ref == target)) {
      if (!nearest) return false;
      target = state.messages
              .where((item) => compareReadPositions(item.ref, message) > 0)
              .firstOrNull
              ?.ref ??
          state.messages.last.ref;
    }
    state = state.copyWith(
      messageJump: MessageJumpRequest(
        channel: channelRef,
        message: target,
        generation: generation,
        highlight: highlight,
      ),
    );
    return true;
  }

  void consumeMessageJump(int generation) {
    if (state.messageJump?.generation != generation) return;
    state = state.copyWith(clearMessageJump: true);
  }

  Future<void> publishTyping(EntityRef channel) async {
    if (state.phase != SessionPhase.ready) return;
    try {
      await repository.typing(channel);
    } on Object {
      // Typing is ephemeral and should never interrupt composing a message.
    }
  }

  Future<void> logout() async {
    _pushSessionClosing = true;
    _authenticationGeneration += 1;
    _sessionLoadGeneration += 1;
    _proxyRetries.clear();
    _messageRequestGenerations.clear();
    _cancelCheckpointRefresh();
    _latestReceivedMessages.clear();
    _pendingIncomingMessages.clear();
    _hasReceivedReady = false;
    _lastReadySessionId = null;
    _savedReadingPositions.clear();
    _readVersions.clear();
    _firstUnreadPositions.clear();
    _firstUnreadTimes.clear();
    _manualUnreadPaused.clear();
    _removedGuilds.clear();
    _removedGuildChannels.clear();
    _clearInteractionPresentation();
    final accountKey = api.tokens?.accountKey;
    final accountRef = state.user?.ref.wire ?? api.tokens?.userRef?.wire;
    _pushRegistrationWarning = null;
    _pushRemoteDeliveryWarning = null;
    _pushLocalDisplayWarning = null;
    try {
      await _sessionExpiredSubscription?.cancel();
      _sessionExpiredSubscription = null;
      await _pushTokenSubscription?.cancel();
      _pushTokenSubscription = null;
      await _voipTokenSubscription?.cancel();
      _voipTokenSubscription = null;
      await _pushDestinationSubscription?.cancel();
      _pushDestinationSubscription = null;
      await _pushCallSubscription?.cancel();
      _pushCallSubscription = null;
      await _pushHealthSubscription?.cancel();
      _pushHealthSubscription = null;
      await _relationshipPushSubscription?.cancel();
      _relationshipPushSubscription = null;
      await _clearSystemCalls();
      await _clearPushRegistration();
      _outboxTimer?.cancel();
      _outboxTimer = null;
      _appLockTimer?.cancel();
      _appLockTimer = null;
      _typingExpiryTimer?.cancel();
      _typingExpiryTimer = null;
      _navigationRefreshTimer?.cancel();
      _navigationRefreshTimer = null;
      _metadataCacheTimer?.cancel();
      _metadataCacheTimer = null;
      _acknowledgementRetryTimer?.cancel();
      _acknowledgementRetryTimer = null;
      _selfModerationExpiryTimer?.cancel();
      _selfModerationRetryTimer?.cancel();
      _selfModerationExpiryTimer = null;
      _pendingAcknowledgements.clear();
      _acknowledgementsInFlight.clear();
      await _gatewaySubscription?.cancel();
      await _gatewayHealthSubscription?.cancel();
      _gatewayHealthSubscription = null;
      await gateway.disconnect();
    } finally {
      try {
        await repository.logout();
      } finally {
        await _finishSignOut(accountKey, accountRef);
      }
    }
  }

  Future<void> clearDeviceCache() async {
    final account = api.tokens?.accountKey;
    if (account == null) return;
    await _queueCacheWrite(() => database.clearDeviceCache(account));
    await _clearTemporaryMedia();
  }

  Future<void> _clearTemporaryMedia() async {
    await for (final entry in LocalDatabase.temporaryMedia()) {
      try {
        await entry.delete();
      } on FileSystemException {
        if (await entry.exists()) rethrow;
      }
    }
  }

  Future<void> _finishSignOut(String? accountKey, String? accountRef,
      {String? error}) async {
    try {
      await Future.wait([
        _discardAccountEncryption(accountRef),
        _clearTemporaryMedia().catchError((Object _) {
          // Leftover viewer files are removed on the next account load.
        }),
        if (accountKey != null)
          _queueCacheWrite(() => database.purgeAccount(accountKey)),
      ]);
    } finally {
      _activeAccountKey = null;
      contentSafety.deletedMessages.clear();
      _pushRegistrationWarning = null;
      _pushRemoteDeliveryWarning = null;
      _pushLocalDisplayWarning = null;
      state = MobileState(phase: SessionPhase.signedOut, error: error);
    }
  }

  Future<void> _cacheLists() async {
    final tokens = api.tokens;
    if (tokens == null) return;
    final generation = _sessionLoadGeneration;
    final accountKey = tokens.accountKey;
    final dirty = Set<String>.of(_dirtyCacheGroups);
    _dirtyCacheGroups.clear();
    if (dirty.isEmpty) return;
    final groups = <String, Map<String, Object?>>{};
    if (dirty.contains('identity')) {
      final user = state.user;
      groups['identity'] = <String, Object?>{
        if (user != null) user.ref.wire: user.toJson(),
      };
    }
    if (dirty.contains('guilds')) {
      final guilds = List<KaedeGuild>.of(state.guilds);
      groups['guilds'] = <String, Object?>{
        for (final guild in guilds) guild.ref.wire: guild.toJson(),
      };
    }
    if (dirty.contains('dms')) {
      final dms = List<KaedeChannel>.of(state.dms);
      groups['dms'] = <String, Object?>{
        for (final dm in dms) dm.ref.wire: dm.toJson(),
      };
    }
    if (dirty.contains('relationships')) {
      final relationships = List<Map<String, Object?>>.of(state.relationships);
      groups['relationships'] = <String, Object?>{
        for (var index = 0; index < relationships.length; index++)
          '$index': relationships[index],
      };
    }
    if (dirty.contains('preferences')) {
      groups['preferences'] = <String, Object?>{
        'current': <String, Object?>{
          'presence': state.presencePreference.name,
          'notifications': Map<String, bool>.of(state.notificationSettings),
          'guild_notifications':
              Map<String, String>.of(state.guildNotificationLevels),
          'guild_notification_settings': <String, Object?>{
            for (final entry in state.guildNotificationSettings.entries)
              entry.key: entry.value.toJson(),
          },
          'guild_privacy_settings': <String, Object?>{
            for (final entry in state.guildPrivacySettings.entries)
              entry.key: entry.value.toJson(),
          },
          'dm_privacy': state.dmPrivacy,
          'default_guild_dms': state.defaultGuildDms,
          'read_versions': {
            for (final e in _readVersions.entries) e.key.wire: e.value
          },
          'first_unread_positions': {
            for (final e in _firstUnreadPositions.entries)
              e.key.wire: e.value.wire
          },
          'read_positions': {
            for (final entry in state.readPositions.entries)
              entry.key.wire: entry.value.wire
          },
          'unread_counts': <String, int>{
            for (final entry in state.unreadCounts.entries)
              entry.key.wire: entry.value,
          },
          'mention_counts': <String, int>{
            for (final entry in state.mentionCounts.entries)
              entry.key.wire: entry.value,
          },
          'e2ee_activation_enabled': state.e2eeActivationEnabled,
        },
      };
    }
    await _queueCacheWrite(() async {
      if (!_cacheSessionIsCurrent(accountKey, generation)) return;
      final profiled = kProfileMode ? TimelineTask() : null;
      profiled?.start(
        'kaede.cache.metadata',
        arguments: {'groups': groups.keys.join(',')},
      );
      try {
        await database.replaceSnapshotGroups(accountKey, groups);
      } finally {
        profiled?.finish();
      }
    });
  }

  /// Debounces a metadata flush and records which snapshot groups changed.
  ///
  /// Pass the groups touched by the mutation so the flush only re-serializes
  /// and re-encrypts them. Omit the argument for mutations that replace
  /// several groups at once (sign-in, full navigation refresh); that marks
  /// everything and preserves the original whole-snapshot behavior.
  void _scheduleMetadataCache([Set<String>? groups]) {
    if (state.phase != SessionPhase.ready || api.tokens == null) return;
    if (groups == null) {
      _dirtyCacheGroups.addAll(_allCacheGroups);
    } else {
      _dirtyCacheGroups.addAll(groups);
    }
    _metadataCacheTimer?.cancel();
    _metadataCacheTimer = Timer(const Duration(milliseconds: 300), () {
      _metadataCacheTimer = null;
      unawaited(_cacheLists());
    });
  }

  Future<bool> _loadCached(
    SessionTokens tokens,
    int authenticationGeneration,
  ) async {
    _pushSessionClosing = false;
    final generation = ++_sessionLoadGeneration;
    _proxyRetries.clear();
    _messageRequestGenerations.clear();
    _cancelCheckpointRefresh();
    _latestReceivedMessages.clear();
    _pendingIncomingMessages.clear();
    _hasReceivedReady = false;
    _lastReadySessionId = null;
    _savedReadingPositions.clear();
    _readVersions.clear();
    _firstUnreadPositions.clear();
    _firstUnreadTimes.clear();
    _manualUnreadPaused.clear();
    _removedGuilds.clear();
    _removedGuildChannels.clear();
    final identities = await database.snapshots(tokens.accountKey, 'identity');
    if (identities.isEmpty ||
        authenticationGeneration != _authenticationGeneration ||
        generation != _sessionLoadGeneration ||
        api.tokens?.accountKey != tokens.accountKey) {
      return false;
    }
    _activeAccountKey = tokens.accountKey;
    await contentSafety.load(database, tokens.accountKey);
    contentSafety.resetFreshAuthorizations();
    final guilds = (await database.snapshots(tokens.accountKey, 'guilds'))
        .map(KaedeGuild.fromJson)
        .toList();
    final dms = (await database.snapshots(tokens.accountKey, 'dms'))
        .map(KaedeChannel.fromJson)
        .toList();
    final relationships =
        await database.snapshots(tokens.accountKey, 'relationships');
    final preferences =
        await database.snapshots(tokens.accountKey, 'preferences');
    final preference = preferences.firstOrNull ?? const <String, Object?>{};
    final outbox = await database.outboxForAccount(tokens.accountKey);
    final drafts = _decodeDrafts(
      await database.snapshots(tokens.accountKey, 'drafts'),
    );
    if (authenticationGeneration != _authenticationGeneration ||
        generation != _sessionLoadGeneration ||
        api.tokens?.accountKey != tokens.accountKey) {
      return false;
    }
    final rawNotifications = preference['notifications'];
    final rawLevels = preference['guild_notifications'];
    final rawGuildNotificationSettings =
        preference['guild_notification_settings'];
    final rawGuildPrivacySettings = preference['guild_privacy_settings'];
    final cachedGuildNotifications = <String, GuildNotificationSettings>{};
    if (rawGuildNotificationSettings is Map) {
      for (final entry in rawGuildNotificationSettings.entries) {
        if (entry.value is Map) {
          try {
            final parsed = GuildNotificationSettings.fromJson(
              Map<String, Object?>.from(entry.value as Map),
            );
            cachedGuildNotifications[parsed.guildRef.wire] = parsed;
          } on FormatException {
            continue;
          }
        }
      }
    }
    final cachedGuildPrivacy = <String, GuildPrivacySettings>{};
    if (rawGuildPrivacySettings is Map) {
      for (final entry in rawGuildPrivacySettings.entries) {
        if (entry.value is Map) {
          try {
            final parsed = GuildPrivacySettings.fromJson(
              Map<String, Object?>.from(entry.value as Map),
            );
            cachedGuildPrivacy[parsed.guildRef.wire] = parsed;
          } on FormatException {
            continue;
          }
        }
      }
    }
    final positions = <EntityRef, EntityRef>{};
    _readVersions.addAll(_decodeRefCounts(preference['read_versions']));
    final rawFirstUnread = preference['first_unread_positions'];
    if (rawFirstUnread is Map) {
      for (final e in rawFirstUnread.entries) {
        try {
          _firstUnreadPositions[EntityRef.parse('${e.key}')] =
              EntityRef.parse('${e.value}');
        } on FormatException {/* Ignore invalid cached references. */}
      }
    }
    final rawPositions = preference['read_positions'];
    if (rawPositions is Map) {
      for (final entry in rawPositions.entries) {
        try {
          positions[EntityRef.parse('${entry.key}')] =
              EntityRef.parse('${entry.value}');
        } on FormatException {/* Ignore an invalid cached cursor. */}
      }
    }
    final unreadCounts = _decodeRefCounts(preference['unread_counts']);
    final mentionCounts = _decodeRefCounts(preference['mention_counts']);
    final localPreferences = await SharedPreferences.getInstance();
    final initial = resolveInitialConversation(
      saved: localPreferences.getString(
        _lastConversationKey(tokens.accountKey),
      ),
      dms: dms,
      guilds: guilds,
    );
    state = MobileState(
      phase: SessionPhase.ready,
      user: KaedeUser.fromJson(identities.first),
      guilds: guilds,
      dms: dms,
      relationships: relationships,
      selectedGuild: initial?.guildRef,
      selectedChannel: initial?.ref,
      presencePreference: PresenceStatus.values.firstWhere(
        (item) => item.name == '${preference['presence']}',
        orElse: () => PresenceStatus.offline,
      ),
      notificationSettings: rawNotifications is Map
          ? rawNotifications
              .map((key, value) => MapEntry('$key', value == true))
          : const <String, bool>{},
      guildNotificationLevels: rawLevels is Map
          ? rawLevels.map((key, value) => MapEntry('$key', '$value'))
          : const <String, String>{},
      guildNotificationSettings: Map.unmodifiable(cachedGuildNotifications),
      guildPrivacySettings: Map.unmodifiable(cachedGuildPrivacy),
      dmPrivacy: switch (preference['dm_privacy']) {
        'everyone' => 'everyone',
        'friends' => 'friends',
        _ => 'shared_guild',
      },
      defaultGuildDms: preference['default_guild_dms'] != false,
      readPositions: Map.unmodifiable(positions),
      visitReadPosition:
          positions[initial?.ref] ?? _firstUnreadPositions[initial?.ref],
      visitReadInclusive: !positions.containsKey(initial?.ref),
      unreadCounts: Map.unmodifiable(unreadCounts),
      mentionCounts: Map.unmodifiable(mentionCounts),
      e2eeActivationEnabled: preference['e2ee_activation_enabled'] == true,
      outbox: outbox,
      drafts: Map.unmodifiable(drafts),
      offline: true,
      error: 'Offline — showing saved conversations.',
    );
    unawaited(_persistContentSafety().catchError((Object _) {
      _scheduleSafetyRetry(tokens.accountKey);
    }));
    if (initial != null) {
      unawaited(_restoreCachedMessages(
        initial.ref,
        tokens.accountKey,
        generation,
      ));
    }
    return true;
  }

  Map<EntityRef, String> _decodeDrafts(
    List<Map<String, Object?>> records,
  ) {
    final drafts = <EntityRef, String>{};
    for (final record in records) {
      final rawRef = record['channel_ref'];
      final rawText = record['text'];
      if (rawRef is! String || rawText is! String || rawText.isEmpty) continue;
      try {
        drafts[EntityRef.parse(rawRef)] = rawText;
      } on Object {
        // A corrupt draft must not prevent an otherwise valid cached session.
      }
    }
    return drafts;
  }

  Map<EntityRef, int> _decodeRefCounts(Object? raw) {
    if (raw is! Map) return <EntityRef, int>{};
    final counts = <EntityRef, int>{};
    for (final entry in raw.entries) {
      try {
        final count = _asInt(entry.value);
        if (count > 0) counts[EntityRef.parse('${entry.key}')] = count;
      } on Object {
        // Ignore corrupt offline metadata without discarding the session.
      }
    }
    return counts;
  }

  bool _cacheableMessage(KaedeMessage message) =>
      !message.historyTransient &&
      !contentSafety.deletedMessages.contains(message.ref.wire) &&
      !message.attachments.any((file) =>
          file.historyMediaUrl != null || file.privateMediaUrl != null);

  Future<void> _cacheMessages(EntityRef channel) async {
    final target = _channel(channel);
    if (target == null || !canReadRetainedChannelHistory(target)) return;
    final tokens = api.tokens;
    if (tokens == null) return;
    final generation = _sessionLoadGeneration;
    final accountKey = tokens.accountKey;
    final kind = 'messages:${channel.wire}';
    final messages = state.messageStore[channel] ?? const <KaedeMessage>[];
    final retained = (messages.length <= 250
            ? messages
            : messages.sublist(messages.length - 250))
        .where(_cacheableMessage);
    // Rows the caller marked dirty get rewritten; callers that marked
    // nothing (a plain refresh of unchanged rows) fall back to rewriting
    // the whole retained window, matching the previous behavior.
    final marked = _dirtyMessageRows.remove(channel);
    final values = <String, Object?>{
      for (final message in retained)
        if (marked == null || marked.contains(message.ref.wire))
          message.ref.wire: contentSafety.protect(message).toJson(),
    };
    final keepKeys =
        retained.map((message) => message.ref.wire).toList(growable: false);
    await _queueCacheWrite(() async {
      if (!_cacheSessionIsCurrent(accountKey, generation)) return;
      final profiled = kProfileMode ? TimelineTask() : null;
      profiled?.start(
        'kaede.cache.messages',
        arguments: {'channel': channel.wire, 'rows': values.length},
      );
      try {
        if (values.isNotEmpty) {
          await database.upsertSnapshots(accountKey, kind, values);
        }
        await database.trimSnapshotRows(accountKey, kind, keepKeys);
      } finally {
        profiled?.finish();
      }
    });
  }

  Future<void> _cacheMessage(KaedeMessage message) async {
    if (!_cacheableMessage(message)) return;
    final channel = _channel(message.channelRef);
    if (channel == null || !canReadRetainedChannelHistory(channel)) return;
    final tokens = api.tokens;
    if (tokens == null) return;
    final generation = _sessionLoadGeneration;
    final accountKey = tokens.accountKey;
    final kind = 'messages:${message.channelRef.wire}';
    final payload = contentSafety.protect(message).toJson();
    final messages = state.messageStore[message.channelRef];
    final retainWires = (messages != null && messages.length > 250)
        ? messages
            .skip(messages.length - 250)
            .map((item) => item.ref.wire)
            .toList(growable: false)
        : null;
    await _queueCacheWrite(() async {
      if (!_cacheSessionIsCurrent(accountKey, generation)) return;
      final profiled = kProfileMode ? TimelineTask() : null;
      profiled?.start('kaede.cache.message');
      try {
        await database.putSnapshot(
          accountKey,
          kind,
          message.ref.wire,
          payload,
        );
        if (retainWires != null) {
          await database.trimSnapshotRows(accountKey, kind, retainWires);
        }
      } finally {
        profiled?.finish();
      }
    });
  }

  Future<void> _decryptIncoming(
    KaedeMessage message, {
    bool notify = false,
    bool update = false,
  }) async {
    final accountKey = api.tokens?.accountKey;
    final generation = _sessionLoadGeneration;
    if (accountKey == null) return;
    final channel = _channel(message.channelRef);
    _acceptFreshSafetyMessage(message);
    var displayed = message;
    if (channel != null && channel.encryptionMode == 'e2ee') {
      try {
        final application =
            await (await e2eeClient()).decryptMessage(channel, message);
        displayed = application?.applyTo(message) ?? message;
      } on Object {
        // Show a locked row only after decryption actually fails.
      }
    }
    if (!_sessionIsCurrent(accountKey, generation) ||
        _removedGuildChannels.containsKey(message.channelRef)) {
      return;
    }
    displayed = contentSafety.protect(displayed);
    if (update) {
      _patchStoredMessage(message.ref, (_) => displayed);
      _patchThreadStarter(message.ref, (_) => displayed);
    } else {
      final existing = state.messageStore[message.channelRef];
      if (state.loadingChannels.contains(message.channelRef)) {
        if (!state.channelsWithNewerMessages.contains(message.channelRef)) {
          _pendingIncomingMessages
              .putIfAbsent(message.channelRef, () => <KaedeMessage>[])
              .add(displayed);
        }
      } else if (!state.channelsWithNewerMessages
              .contains(message.channelRef) &&
          (existing != null || message.channelRef == state.selectedChannel)) {
        final fast = appendNewestMessage(
          existing ?? const <KaedeMessage>[],
          displayed,
        );
        _setChannelMessages(
          message.channelRef,
          fast ?? mergeMessages(<KaedeMessage>[...?existing, displayed]),
        );
      }
    }
    await _cacheMessage(displayed);
    if (!_sessionIsCurrent(accountKey, generation)) return;
    if (notify) {
      if (displayed.e2eeVerified) {
        mobileTextToSpeech.speak(
          displayed,
          selectedChannel: state.selectedChannel,
        );
      }
      await _notifyFor(displayed);
    }
  }

  Future<bool> _restoreCachedMessages(
    EntityRef channel,
    String accountKey,
    int generation,
  ) async {
    if (!_sessionIsCurrent(accountKey, generation)) return false;
    final target = _channel(channel);
    if (target == null || !canReadRetainedChannelHistory(target)) return false;
    final requestGeneration = _messageRequestGenerations[channel];
    final cached = await database.snapshots(
      accountKey,
      'messages:${channel.wire}',
    );
    final current = _channel(channel);
    if (cached.isEmpty ||
        requestGeneration != _messageRequestGenerations[channel] ||
        !_sessionIsCurrent(accountKey, generation) ||
        current == null ||
        !canReadRetainedChannelHistory(current)) {
      return false;
    }
    _setChannelMessages(
      channel,
      cached.map(KaedeMessage.fromTrustedCacheJson).toList(),
    );
    return true;
  }

  // Checkpoints carry unread information only. Coalesce them into one
  // authorized page read for the open conversation, preserving older windows.
  Timer? _checkpointRefresh;
  EntityRef? _checkpointChannel;
  final _checkpointEdits = <EntityRef, Object>{};

  void _cancelCheckpointRefresh() {
    _checkpointEdits.clear();
    _checkpointRefresh?.cancel();
    _checkpointRefresh = null;
    _checkpointChannel = null;
  }

  void _scheduleCheckpointRefresh(EntityRef channel) {
    if (channel != state.selectedChannel) return;
    _checkpointChannel = channel;
    if (_checkpointRefresh != null) return;
    _checkpointRefresh = Timer(const Duration(milliseconds: 250), () {
      _checkpointRefresh = null;
      final target = _checkpointChannel;
      if (!mounted || target == null || state.selectedChannel != target) {
        _checkpointChannel = null;
        return;
      }
      if (state.loadingChannels.contains(target)) return;
      _checkpointChannel = null;
      if (!state.channelsWithNewerMessages.contains(target)) {
        unawaited(loadMessages(
            newer: state.messageStore[target]?.isNotEmpty == true));
      }
    });
  }

  Future<void> refreshCheckpointEdit(
      EntityRef channel, EntityRef target) async {
    final account = api.tokens?.accountKey;
    final generation = _sessionLoadGeneration;
    final active = state.activeChannel;
    if (account == null ||
        active == null ||
        active.ref != channel ||
        !canReadRetainedChannelHistory(active) ||
        state.messageStore[channel]?.any((row) => row.ref == target) != true) {
      return;
    }
    final ticket = Object();
    _checkpointEdits[target] = ticket;
    bool current() =>
        mounted &&
        _checkpointEdits[target] == ticket &&
        _sessionIsCurrent(account, generation) &&
        state.selectedChannel == channel &&
        _channel(channel) != null &&
        canReadRetainedChannelHistory(_channel(channel)!);
    try {
      final page = await repository.messages(channel, around: target, limit: 1);
      if (!current()) return;
      final replacement = page
          .where((row) => row.ref == target && row.channelRef == channel)
          .firstOrNull;
      if (replacement == null || replacement.historyPageErrorCode != null) {
        throw StateError('Message unavailable');
      }
      final rows = state.messageStore[channel];
      if (rows == null || !rows.any((row) => row.ref == target)) return;
      _acceptFreshSafetyMessage(replacement);
      _setChannelMessages(channel, [
        for (final row in rows) row.ref == target ? replacement : row,
      ]);
    } catch (_) {
      if (current()) {
        state = state.copyWith(
            error:
                'Could not refresh an edited message. Reopen the conversation to try again.');
      }
    } finally {
      if (_checkpointEdits[target] == ticket) _checkpointEdits.remove(target);
    }
  }

  void _onGatewayEvent(GatewayEvent event) {
    _gatewayEventQueue.add(event);
    if (_gatewayBatchScheduled) return;
    _gatewayBatchScheduled = true;
    scheduleMicrotask(_flushGatewayBatch);
  }

  /// Applies every queued gateway event, in order, with state notifications
  /// suppressed, then notifies once. Widgets that watch any slice of the
  /// monolithic state therefore rebuild at most once per microtask of
  /// traffic instead of once per copyWith.
  void _flushGatewayBatch() {
    _gatewayBatchScheduled = false;
    if (_gatewayEventQueue.isEmpty) return;
    if (!mounted) {
      // The microtask outlived the session; drop the queued events.
      _gatewayEventQueue.clear();
      return;
    }
    final before = state;
    final profiled = kProfileMode ? TimelineTask() : null;
    profiled?.start(
      'kaede.gateway.batch',
      arguments: {'events': _gatewayEventQueue.length},
    );
    _notificationsSuppressed = true;
    try {
      do {
        final batch = _gatewayEventQueue.toList(growable: false);
        _gatewayEventQueue.clear();
        for (final event in batch) {
          _reduceGateway(event);
        }
      } while (_gatewayEventQueue.isNotEmpty);
    } finally {
      _notificationsSuppressed = false;
      profiled?.finish();
    }
    if (!identical(before, state)) {
      // Force exactly one notification with the final batched state. The
      // no-op copyWith produces a non-identical instance so the
      // updateShouldNotify check above lets it through.
      state = state.copyWith();
    }
  }

  @override
  bool updateShouldNotify(MobileState old, MobileState current) =>
      !_notificationsSuppressed && !identical(old, current);

  void _reduceGateway(GatewayEvent event) {
    try {
      _applyGateway(event);
      _malformedGatewayEvents = 0;
      if (state.gatewayProtocolWarning != null) {
        _validGatewayEventsAfterWarning += 1;
        if (_validGatewayEventsAfterWarning >= 5) {
          _validGatewayEventsAfterWarning = 0;
          state = state.copyWith(clearGatewayProtocolWarning: true);
        }
      }
    } on Object {
      // A newer or malformed event must not terminate the gateway stream.
      _validGatewayEventsAfterWarning = 0;
      _malformedGatewayEvents += 1;
      if (_malformedGatewayEvents >= 3) {
        state = state.copyWith(
          gatewayProtocolWarning:
              'Kaede received repeated invalid realtime updates. Some live information may be incomplete while it refreshes safely.',
        );
      }
      _scheduleNavigationRefresh();
    }
  }

  @visibleForTesting
  void handleGatewayEventForTest(GatewayEvent event) => _applyGateway(event);

  void _applyGateway(GatewayEvent event) {
    if (event.name == 'READY' || event.name == 'RESUMED') {
      // Catch requests received before the personal gateway subscription was active.
      _catchUpRelationships();
      contentSafety.resetFreshAuthorizations();
      final account = api.tokens?.accountKey;
      _gatewaySafetyDelay?.cancel();
      _gatewaySafetyDelay =
          Timer(Duration(milliseconds: _syncRandom.nextInt(1501)), () {
        if (mounted &&
            account == api.tokens?.accountKey &&
            _safetyRetry == null) {
          unawaited(reconcileContentSafety());
        }
      });
      final parsedPresenceState =
          PresenceControlState.tryParse(event.data['presence_state']);
      final preference = event.data['presence_preference'];
      if (parsedPresenceState != null) {
        state = state.copyWith(
          presencePreference: parsedPresenceState.effectiveStatus,
          presenceState: parsedPresenceState,
        );
      } else if (const {'online', 'idle', 'dnd', 'invisible'}
          .contains(preference)) {
        state = state.copyWith(presencePreference: _presence(preference));
      }
    }
    switch (event.name) {
      case 'READY':
        state = state.copyWith(clearGatewayProtocolWarning: true);
        _malformedGatewayEvents = 0;
        _validGatewayEventsAfterWarning = 0;
        _applyPresenceSnapshot(event.data['presences']);
        final counts = Map<EntityRef, int>.of(state.mentionCounts);
        final unread = Map<EntityRef, int>.of(state.unreadCounts);
        final rawStates = event.data['read_states'];
        if (rawStates is List) {
          final confirmed = <EntityRef, EntityRef>{};
          for (final raw in rawStates.whereType<Map<Object?, Object?>>()) {
            final data = Map<String, Object?>.from(raw);
            final channel = _channelRef(data);
            if (channel != null &&
                _asInt(data['read_version']) < (_readVersions[channel] ?? 0)) {
              continue;
            }
            _decodeReadSnapshot([
              {
                ...data,
                'read_message_id': data['last_message_id'],
                'read_message_domain': data['last_message_domain']
              }
            ], dismiss: false);
            final cursor = readPositionFromPayload(data, dispatch: true);
            if (channel != null && cursor != null) {
              confirmed[channel] = cursor;
              state = state.copyWith(
                  readPositions: mergeReadPositions(
                      state.readPositions, {channel: cursor}));
            }
            if (channel != null &&
                !_removedGuildChannels.containsKey(channel)) {
              final mentionCount = _asInt(data['mention_count']);
              final hasUnread = data.containsKey('unread_count') ||
                  data.containsKey('unread');
              final unreadCount = hasUnread
                  ? _asInt(data['unread_count'] ?? data['unread'])
                  : 0;
              if (mentionCount > 0) {
                counts[channel] = mentionCount;
              } else {
                counts.remove(channel);
              }
              // Older gateways omit unread entirely from READY. Preserve the
              // authoritative REST snapshot instead of interpreting absence
              // as an explicit zero.
              if (hasUnread) {
                if (unreadCount > 0) {
                  unread[channel] = unreadCount;
                } else {
                  unread.remove(channel);
                }
              }
            }
          }

          if (confirmed.isNotEmpty) _dismissResolved(positions: confirmed);
          state = state.copyWith(
            mentionCounts: Map.unmodifiable(counts),
            unreadCounts: Map.unmodifiable(unread),
          );
          _scheduleMetadataCache(const <String>{'preferences'});
        }
        final rawSessionId = event.data['session_id'];
        final sessionId = rawSessionId is String ? rawSessionId : null;
        final isReplacementReady = _hasReceivedReady &&
            (_lastReadySessionId == null ||
                sessionId == null ||
                _lastReadySessionId != sessionId);
        _hasReceivedReady = true;
        if (sessionId != null) _lastReadySessionId = sessionId;
        if (isReplacementReady && state.phase == SessionPhase.ready) {
          _scheduleNavigationRefresh();
          final active = state.selectedChannel;
          if (active != null &&
              !state.channelsWithNewerMessages.contains(active)) {
            _messageRequestGenerations[active] =
                (_messageRequestGenerations[active] ?? 0) + 1;
            _setChannelLoading(active, false);
            unawaited(loadMessages());
          }
        }
        break;
      case 'RESUMED':
        _applyPresenceSnapshot(event.data['presences']);
        break;
      case 'MESSAGE_CREATE':
        final raw =
            event.data['message'] is Map ? event.data['message'] : event.data;
        final data = Map<String, Object?>.from(raw as Map);
        final message = KaedeMessage.fromJson(data);
        if (_removedGuildChannels.containsKey(message.channelRef)) break;
        if (data['history_checkpoint'] == true) {
          _removeTyping(message.channelRef, message.authorRef);
          if (message.authorRef != state.user?.ref) {
            _incrementUnread(
              message.channelRef,
              mentioned: _messageEffectivelyMentionsCurrentUser(message),
            );
          }
          unawaited(_notifyFor(message, checkpoint: true));
          _scheduleCheckpointRefresh(message.channelRef);
          break;
        }
        _acceptFreshSafetyMessage(message);
        _dismissReadDividerAfterSend(message);
        if (message.thread case final thread?) _upsertThreadBroadcast(thread);
        final latestReceived = _latestReceivedMessages[message.channelRef];
        if (latestReceived == null ||
            compareReadPositions(message.ref, latestReceived) > 0) {
          _latestReceivedMessages[message.channelRef] = message.ref;
        }
        final existing = state.messageStore[message.channelRef];
        if (message.e2ee == null) {
          if (state.loadingChannels.contains(message.channelRef)) {
            if (!state.channelsWithNewerMessages.contains(message.channelRef)) {
              _pendingIncomingMessages
                  .putIfAbsent(message.channelRef, () => <KaedeMessage>[])
                  .add(message);
              unawaited(_cacheMessage(message));
            }
          } else if (!state.channelsWithNewerMessages
                  .contains(message.channelRef) &&
              (existing != null ||
                  message.channelRef == state.selectedChannel)) {
            final fast = appendNewestMessage(
              existing ?? const <KaedeMessage>[],
              message,
            );
            _setChannelMessages(
              message.channelRef,
              fast ?? mergeMessages(<KaedeMessage>[...?existing, message]),
            );
            unawaited(_cacheMessage(message));
          }
        }
        final decryption = message.e2ee != null
            ? _decryptIncoming(message, notify: true)
            : Future<void>.value();
        unawaited(decryption);
        if (message.e2ee == null) {
          mobileTextToSpeech.speak(
            message,
            selectedChannel: state.selectedChannel,
          );
          unawaited(_notifyFor(message));
        }
        _removeTyping(message.channelRef, message.authorRef);
        if (message.clientNonce case final nonce?) {
          unawaited(
            decryption
                .then((_) => database.completeOutbox(nonce))
                .then((_) => _syncOutbox()),
          );
        }
        if (message.authorRef != state.user?.ref) {
          _incrementUnread(
            message.channelRef,
            mentioned: _messageEffectivelyMentionsCurrentUser(message),
          );
        }
        break;
      case 'MESSAGE_UPDATE':
        final raw =
            event.data['message'] is Map ? event.data['message'] : event.data;
        final update = Map<String, Object?>.from(raw as Map);
        final target = _messageRef(update);
        if (target != null && !update.containsKey('reaction')) {
          _evictMessages({target});
        }
        if (update['history_checkpoint'] == true) {
          final channel = _channelRef(update);
          if (channel != null && target != null) {
            unawaited(refreshCheckpointEdit(channel, target));
          }
          break;
        }
        _applyMessageUpdate(update);
        break;
      case 'MESSAGE_REACTION_ADD' || 'MESSAGE_REACTION_REMOVE':
        final raw =
            event.data['message'] is Map ? event.data['message'] : event.data;
        _applyMessageUpdate(
          Map<String, Object?>.from(raw as Map),
          reactionRemoved: event.name == 'MESSAGE_REACTION_REMOVE',
        );
        break;
      case 'CHANNEL_PINS_UPDATE':
        final channel = _channelRef(event.data);
        final rawMessageId = event.data['message_id'];
        final rawMessageDomain = event.data['message_domain'];
        final rawPinned = event.data['pinned'];
        if ((rawMessageId == null) != (rawMessageDomain == null) ||
            (rawPinned != null && rawPinned is! bool) ||
            (rawPinned != null && rawMessageId == null)) {
          throw const FormatException('Channel pins update is invalid.');
        }
        if (rawMessageId != null && rawPinned is bool) {
          final target = _entityRef(rawMessageId, rawMessageDomain);
          if (target == null || channel == null) {
            throw const FormatException('Channel pins update is invalid.');
          }
          KaedeMessage patch(KaedeMessage message) {
            if (message.channelRef != channel) {
              throw const FormatException(
                'Channel pins update linkage is invalid.',
              );
            }
            return message.copyWith(pinned: rawPinned);
          }

          _patchStoredMessage(target, patch);
          _patchThreadStarter(target, patch);
        }
        if (!_pinEvents.isClosed) {
          _pinEvents.add(Map<String, Object?>.unmodifiable(event.data));
        }
        break;
      case 'CONTENT_SAFETY_UPDATE':
        contentSafety.apply(event.data);
        _applyContentSafety();
        if (event.data['state'] == 'released') unawaited(loadMessages());
        unawaited(_persistContentSafety().catchError((Object _) {
          final account = api.tokens?.accountKey;
          if (account != null) _scheduleSafetyRetry(account);
        }));
        break;
      case 'MESSAGE_DELETE':
        final target = _messageRef(event.data);
        if (target != null) {
          _dismissResolved(deleted: {target});
          _evictMessages({target});
          _tombstoneMessage(target);
          _purgeDeletedPlaintext();
        }
        break;
      case 'MESSAGE_DELETE_BULK':
        final rawIds = event.data['ids'];
        if (rawIds is! List) {
          throw const FormatException('Bulk message deletion is invalid.');
        }
        final deleted = <EntityRef>{};
        for (final raw in rawIds) {
          if (raw is! Map) {
            throw const FormatException('Bulk message deletion is invalid.');
          }
          final item = Map<String, Object?>.from(raw);
          final target = _entityRef(item['id'], item['origin_domain']);
          if (target == null) {
            throw const FormatException('Bulk message deletion is invalid.');
          }
          deleted.add(target);
        }
        _dismissResolved(deleted: deleted);
        _evictMessages(deleted);
        deleted.forEach(_tombstoneMessage);
        _purgeDeletedPlaintext();
        break;
      case 'MESSAGE_REACTION_REMOVE_ALL' || 'MESSAGE_REACTION_REMOVE_EMOJI':
        final target = _messageRef(event.data);
        final emoji = event.name == 'MESSAGE_REACTION_REMOVE_EMOJI'
            ? gatewayReactionEmoji(event.data)
            : null;
        if (event.name == 'MESSAGE_REACTION_REMOVE_EMOJI' && emoji == null) {
          break;
        }
        if (target != null) {
          _applyReactionClear(
            target,
            emoji: emoji,
          );
        }
        break;
      case 'MESSAGE_POLL_VOTE_ADD' || 'MESSAGE_POLL_VOTE_REMOVE':
        _applyPollVote(
          event.data,
          added: event.name == 'MESSAGE_POLL_VOTE_ADD',
        );
        break;
      case 'INTERACTION_RESPONSE_CREATE' || 'INTERACTION_RESPONSE_UPDATE':
      case 'INTERACTION_RESPONSE_DELETE':
        _acceptInteractionResponseEvent(event.name, event.data);
        break;
      case 'ATTACHMENT_UPDATE':
        _applyAttachmentUpdate(event.data);
        break;
      case 'MESSAGE_SEND_REJECTED':
        final nonce = '${event.data['client_nonce'] ?? ''}';
        if (nonce.isNotEmpty) {
          final reason = userFacingGatewayError(
            event.data,
            fallback: 'The message could not be sent.',
          );
          unawaited(
            database.failOutbox(nonce, reason).then((_) => _syncOutbox()),
          );
        }
        break;
      case 'MESSAGE_DELIVERY_UPDATE':
        final target = _messageRef(event.data);
        if (target != null) {
          final status = '${event.data['status'] ?? 'pending'}';
          _patchStoredMessage(
            target,
            (message) => message.copyWith(
              deliveryStatus: status,
              failureReason: status == 'failed'
                  ? userFacingGatewayError(
                      event.data,
                      fallback: 'The message was not delivered.',
                    )
                  : status == 'retrying'
                      ? 'The receiving instance is at capacity. Kaede is retrying automatically.'
                      : null,
              clearFailureReason: status != 'failed' && status != 'retrying',
            ),
          );
        }
        break;
      case 'DM_OPEN_REJECTED':
        state = state.copyWith(
          error: userFacingGatewayError(
            event.data,
            fallback: 'This direct message could not be opened.',
          ),
        );
        _scheduleNavigationRefresh();
        break;
      case 'READ_STATE_UPDATE':
        final channel = _channelRef(event.data);
        if (channel != null && !_removedGuildChannels.containsKey(channel)) {
          final cursor = readPositionFromPayload(event.data, dispatch: true);
          final version = _asInt(event.data['read_version']);
          if (version < (_readVersions[channel] ?? 0)) break;
          final reset = version > (_readVersions[channel] ?? 0);
          _readVersions[channel] = version;
          if (reset) {
            _firstUnreadTimes.remove(channel);
            final time = DateTime.tryParse(
                event.data['first_unread_at']?.toString() ?? '');
            if (time != null) _firstUnreadTimes[channel] = time;
            final first = readPositionFromPayload({
              'read_message_id': event.data['unread_message_id'],
              'read_message_domain': event.data['unread_message_domain']
            });
            if (first != null) _firstUnreadPositions[channel] = first;
            _pendingAcknowledgements.remove(channel);
            _manualUnreadPaused.add(channel);
            final positions = Map<EntityRef, EntityRef>.of(state.readPositions)
              ..remove(channel);
            if (cursor != null) positions[channel] = cursor;
            state = state.copyWith(
                readPositions: Map.unmodifiable(positions),
                visitReadPosition: state.selectedChannel == channel
                    ? (cursor ??
                        readPositionFromPayload({
                          'read_message_id': event.data['unread_message_id'],
                          'read_message_domain':
                              event.data['unread_message_domain']
                        }))
                    : state.visitReadPosition,
                visitReadInclusive: state.selectedChannel == channel
                    ? cursor == null
                    : state.visitReadInclusive);
          }
          final currentCursor = state.readPositions[channel];
          if (currentCursor != null &&
              (cursor == null ||
                  compareReadPositions(cursor, currentCursor) < 0)) {
            break;
          }
          final mentions = Map<EntityRef, int>.of(state.mentionCounts);
          final mentionCount = _asInt(event.data['mention_count']);
          if (mentionCount > 0) {
            mentions[channel] = mentionCount;
          } else {
            mentions.remove(channel);
          }
          final unread = Map<EntityRef, int>.of(state.unreadCounts);
          final hasUnread = event.data.containsKey('unread_count') ||
              event.data.containsKey('unread');
          if (hasUnread) {
            final unreadCount =
                _asInt(event.data['unread_count'] ?? event.data['unread']);
            if (unreadCount > 0) {
              unread[channel] = unreadCount;
            } else {
              unread.remove(channel);
            }
          } else if (mentionCount > 0) {
            // Mention fanout on older servers carries only mention_count, but
            // a new mention is necessarily unread until acknowledged.
            unread[channel] = unread[channel] ?? 1;
          } else if (event.data['last_message_id'] != null) {
            // An acknowledgement event from another client carries the new
            // read cursor. With no explicit unread field it is safe to clear
            // the local indicator; newer servers send the exact boolean.
            unread.remove(channel);
          }

          if (cursor != null) _dismissResolved(positions: {channel: cursor});
          if (!unread.containsKey(channel)) _manualUnreadPaused.remove(channel);
          state = state.copyWith(
            readPositions: cursor == null
                ? state.readPositions
                : mergeReadPositions(state.readPositions, {channel: cursor}),
            mentionCounts: Map.unmodifiable(mentions),
            unreadCounts: Map.unmodifiable(unread),
          );
          _dismissReadDividerIfCaughtUp(channel);
          _scheduleMetadataCache(const <String>{'preferences'});
        }
        break;
      case 'TYPING_START':
        final channel = _channelRef(event.data);
        final user = _userRef(event.data);
        if (channel != null &&
            !_removedGuildChannels.containsKey(channel) &&
            user != null &&
            user != state.user?.ref) {
          _setTyping(channel, user);
        }
        break;
      case 'THREAD_CREATE' || 'THREAD_UPDATE':
        final raw = event.data['thread'] ?? event.data['channel'] ?? event.data;
        if (raw is Map) {
          final update = Map<String, Object?>.from(raw);
          final ref = _entityRef(update['id'], update['origin_domain']);
          final current = ref == null ? null : _channel(ref);
          final thread = current?.isThread == true
              ? mergeThreadChannelUpdate(current!, update)
              : KaedeChannel.fromJson(update);
          _upsertThread(thread);
          if (current == null) unawaited(_refreshThreadProjection(thread.ref));
        }
        break;
      case 'THREAD_DELETE':
        final raw = event.data['thread'] ?? event.data['channel'];
        final data = raw is Map ? Map<String, Object?>.from(raw) : event.data;
        final thread = _entityRef(
          data['id'] ?? data['channel_id'] ?? data['thread_id'],
          data['origin_domain'] ??
              data['channel_domain'] ??
              data['thread_domain'],
        );
        if (thread != null) {
          unawaited(_purgeRetainedChannelHistory(thread));
          _removeThread(thread);
        }
        break;
      case 'THREAD_LIST_SYNC':
        final rawThreads = event.data['threads'];
        final rawMembers = event.data['members'];
        final syncedMembers = <EntityRef, ThreadMember>{};
        if (rawMembers is List) {
          for (final raw in rawMembers.whereType<Map<Object?, Object?>>()) {
            final member = ThreadMember.fromJson(
              raw.map((key, value) => MapEntry('$key', value)),
            );
            syncedMembers[member.threadRef] = member;
          }
        }
        if (rawThreads is List) {
          for (final raw in rawThreads.whereType<Map<Object?, Object?>>()) {
            final update = raw.map((key, value) => MapEntry('$key', value));
            final thread = KaedeChannel.fromJson(update);
            final member = syncedMembers[thread.ref];
            _upsertThread(rawMembers is List
                ? thread.copyWith(
                    member: member,
                    clearMember: member == null,
                  )
                : thread);
          }
        }
        break;
      case 'THREAD_MEMBER_UPDATE':
        final threadRef = _entityRef(
          event.data['id'] ?? event.data['thread_id'],
          event.data['thread_domain'] ?? event.data['origin_domain'],
        );
        if (threadRef != null) {
          final current = _channel(threadRef);
          if (current?.isThread == true) {
            final removed = event.data['removed'] == true;
            if (removed) {
              _upsertThread(current!.copyWith(clearMember: true));
            } else {
              final member = ThreadMember.fromJson(
                event.data,
                thread: threadRef,
              );
              if (member.userRef == state.user?.ref) {
                _upsertThread(current!.copyWith(member: member));
              }
            }
          }
        }
        break;
      case 'THREAD_MEMBERS_UPDATE':
        final threadRef = _entityRef(
          event.data['id'] ?? event.data['thread_id'],
          event.data['thread_domain'] ?? event.data['origin_domain'],
        );
        final current = threadRef == null ? null : _channel(threadRef);
        if (current?.isThread == true) {
          final removesCurrentUser = threadMembersUpdateRemovesUser(
            event.data,
            state.user?.ref,
          );
          if (removesCurrentUser &&
              current!.type == ChannelType.privateThread) {
            unawaited(_revokeChannelAccess(<String, Object?>{
              ...event.data,
              'channel_id': current.ref.id.value,
              'channel_domain': current.ref.domain.value,
            }));
          } else {
            _upsertThread(current!.copyWith(
              memberCount: _asInt(event.data['member_count']),
              clearMember: removesCurrentUser,
            ));
          }
        }
        break;
      case 'GUILD_CREATE':
        if (guildDeleteRef(event.data) case final guild?) {
          _removedGuilds.remove(guild);
          _removedGuildChannels.removeWhere((_, owner) => owner == guild);
        }
        _scheduleNavigationRefresh();
        break;
      case 'GUILD_DELETE':
        _applyGuildDelete(event.data);
        break;
      case 'CHANNEL_DELETE':
        final deleted =
            _entityRef(event.data['id'], event.data['origin_domain']);
        if (deleted != null) unawaited(_purgeRetainedChannelHistory(deleted));
        _scheduleNavigationRefresh();
        break;
      case 'DM_CONSENT_UPDATE' || 'GUILD_UPDATE' || 'CHANNEL_CREATE':
        _scheduleNavigationRefresh();
        break;
      case 'CHANNEL_UPDATE':
        final raw = event.data['channel'] ?? event.data;
        if (raw is Map) {
          final update = Map<String, Object?>.from(raw);
          final ref = _entityRef(update['id'], update['origin_domain']);
          final current = ref == null ? null : _channel(ref);
          if (current?.isThread == true) {
            // E2EE activation publishes this immediately before its control
            // messages, so update the cached policy synchronously in the same
            // gateway batch. A navigation refresh excludes thread channels.
            _upsertThread(mergeThreadChannelUpdate(current!, update));
            break;
          }
        }
        _scheduleNavigationRefresh();
        break;
      case 'GUILD_NAVIGATION_UPDATE':
        state = state.copyWith(
          guildNavigation: reconcileGuildNavigation(
            GuildNavigation.fromJson(event.data),
            state.guilds,
          ),
        );
        _setDegradedWarning(DegradedFeature.guildNavigation, null);
        break;
      case 'GUILD_NOTIFICATION_SETTINGS_UPDATE':
        applyGuildNotificationSettings(
          GuildNotificationSettings.fromJson(event.data),
        );
        break;
      case 'GUILD_PRIVACY_SETTINGS_UPDATE':
        applyGuildPrivacySettings(
          GuildPrivacySettings.fromJson(
            event.data,
            defaultAllowDirectMessages: state.defaultGuildDms,
          ),
        );
        break;
      case 'GUILD_HISTORY_SYNC_UPDATE':
        try {
          final guildRef = EntityRef(
            Snowflake('${event.data['guild_id']}'),
            Domain('${event.data['guild_domain']}'),
          );
          final status = '${event.data['status'] ?? ''}';
          if (const {'syncing', 'retrying', 'ready', 'failed'}
              .contains(status)) {
            final guilds = state.guilds
                .map(
                  (guild) => guild.ref != guildRef
                      ? guild
                      : guild.withHistorySyncStatus(
                          status,
                          code: event.data['code'],
                          retryAfterMs: event.data['retry_after_ms'],
                          resource: event.data['resource'],
                        ),
                )
                .toList(growable: false);
            state = state.copyWith(guilds: List.unmodifiable(guilds));
            _scheduleMetadataCache(const <String>{'guilds'});
          }
        } on FormatException {
          // Ignore a malformed projection without disrupting other events.
        }
        break;
      case 'CHANNEL_ACCESS_REVOKED':
        unawaited(_revokeChannelAccess(event.data));
        break;
      case 'GUILD_MEMBER_UPDATE':
        _applyMemberRoster(
          <Object?>[event.data],
          guild: _guildRef(event.data),
        );
        _scheduleNavigationRefresh();
        final nestedUser = event.data['user'];
        final user = nestedUser is Map
            ? _entityRef(nestedUser['id'], nestedUser['origin_domain'])
            : _userRef(event.data);
        if (user == state.user?.ref) {
          final guild = state.selectedGuild;
          if (guild != null) unawaited(refreshSelfModeration(guild));
          if (!_appActive) unawaited(_notifyModerationEvent(event.data));
        }
        break;
      case 'GUILD_MEMBER_ADD':
        _applyMemberRoster(
          <Object?>[event.data],
          guild: _guildRef(event.data),
        );
        _scheduleNavigationRefresh();
        break;
      case 'GUILD_MEMBER_REMOVE':
        _removeGuildMember(event.data);
        _scheduleNavigationRefresh();
        break;
      case 'CHANNEL_ACCESS_GRANTED' ||
            'GUILD_ROLE_CREATE' ||
            'GUILD_ROLE_UPDATE' ||
            'GUILD_ROLE_DELETE' ||
            'GUILD_AVAILABILITY_UPDATE' ||
            'GUILD_EMOJI_CREATE' ||
            'GUILD_EMOJI_DELETE' ||
            'GUILD_STICKER_CREATE' ||
            'GUILD_STICKER_DELETE' ||
            'VOICE_STATE_UPDATE' ||
            'VOICE_CHANNEL_MOVE' ||
            'RESUMED' ||
            'INVALID_SESSION':
        _scheduleNavigationRefresh();
        break;
      case soundboardGatewayDispatch:
        if (!_soundboardEvents.isClosed) {
          _soundboardEvents.add(Map.unmodifiable(event.data));
        }
        break;
      case 'VOICE_CHANNEL_STATUS_UPDATE':
        if (!_voiceStatusEvents.isClosed) {
          _voiceStatusEvents.add(Map.unmodifiable(event.data));
        }
        break;
      case 'VOICE_CHANNEL_START_TIME_UPDATE':
        final channel = _entityRef(
          event.data['id'],
          event.data['origin_domain'] ?? event.data['guild_domain'],
        );
        final startedAt = event.data['voice_start_time'];
        if (channel == null ||
            (startedAt != null && (startedAt is! int || startedAt <= 0))) {
          throw const FormatException(
            'Voice channel start-time update is invalid.',
          );
        }
        if (!_voiceChannelInfoEvents.isClosed) {
          _voiceChannelInfoEvents.add(Map.unmodifiable(event.data));
        }
        break;
      case 'CHANNEL_INFO':
        if (!_voiceChannelInfoEvents.isClosed) {
          _voiceChannelInfoEvents.add(Map.unmodifiable(event.data));
        }
        final rawChannels = event.data['channels'];
        if (rawChannels is List && !_voiceStatusEvents.isClosed) {
          for (final raw in rawChannels) {
            if (raw is! Map || !raw.containsKey('status')) continue;
            _voiceStatusEvents.add(Map.unmodifiable(<String, Object?>{
              'id': raw['id'],
              'origin_domain': event.data['guild_domain'],
              'guild_id': event.data['guild_id'],
              'guild_domain': event.data['guild_domain'],
              'status': raw['status'],
            }));
          }
        }
        break;
      case 'STAGE_INSTANCE_CREATE' ||
            'STAGE_INSTANCE_UPDATE' ||
            'STAGE_INSTANCE_DELETE':
        if (!_stageEvents.isClosed) {
          final notificationId = '${event.data['notification_id'] ?? ''}';
          final notifyClient = event.name == 'STAGE_INSTANCE_CREATE' &&
              event.data['send_start_notification'] == true &&
              notificationId.isNotEmpty &&
              _seenStageNotificationIds.add(notificationId);
          if (_seenStageNotificationIds.length > 256) {
            _seenStageNotificationIds.remove(_seenStageNotificationIds.first);
          }
          _stageEvents.add(Map.unmodifiable(<String, Object?>{
            'event_type': event.name,
            'notify_client': notifyClient,
            ...event.data,
          }));
        }
        break;
      case 'CHANNEL_PERMISSION_UPDATE':
        final channelRef = _entityRef(
          event.data['channel_id'],
          event.data['channel_domain'],
        );
        final current = channelRef == null ? null : _channel(channelRef);
        if (current?.isThread == true) {
          _upsertThread(
            applyThreadPermissionUpdate(
              current!,
              event.data['permissions'],
            ),
          );
        } else if (current != null && event.data['permissions'] != null) {
          final updated = KaedeChannel.fromJson(<String, Object?>{
            ...current.toJson(),
            'permissions': '${event.data['permissions']}',
          });
          state = state.copyWith(
            guilds: List<KaedeGuild>.unmodifiable(
              state.guilds.map(
                (guild) => guild.ref != current.guildRef
                    ? guild
                    : guild.withChannels(List<KaedeChannel>.unmodifiable([
                        for (final channel in guild.channels)
                          channel.ref == updated.ref ? updated : channel,
                      ])),
              ),
            ),
          );
          _reconcileChannelHistoryAccess(current, updated);
        }
        _scheduleNavigationRefresh();
        break;
      case 'CALL_CREATE':
        _scheduleNavigationRefresh();
        if (!_callEvents.isClosed) {
          _callEvents.add(Map.unmodifiable(
              <String, Object?>{'type': event.name, ...event.data}));
        }
        break;
      case 'CALL_RING':
        _scheduleNavigationRefresh();
        _receiveIncomingCall(event.data);
        if (!_callEvents.isClosed) {
          _callEvents.add(Map.unmodifiable(
              <String, Object?>{'type': event.name, ...event.data}));
        }
        break;
      case 'CALL_ACCEPT':
        _scheduleNavigationRefresh();
        if (event.data['acted_by_me'] != false) {
          applyCallUpdate(event.data,
              active: _acceptedLocalCall?.wire ==
                  "${event.data['id']}@${event.data['authority_domain']}");
        }
        if (!_callEvents.isClosed) {
          _callEvents.add(Map.unmodifiable(
              <String, Object?>{'type': event.name, ...event.data}));
        }
        break;
      case 'CALL_DECLINE' || 'CALL_END':
        _scheduleNavigationRefresh();
        final ended =
            event.name == 'CALL_END' || event.data['state'] == 'ended';
        if (ended || event.data['acted_by_me'] != false) {
          applyCallUpdate(event.data, ended: ended);
        }
        if (!_callEvents.isClosed) {
          _callEvents.add(Map.unmodifiable(
              <String, Object?>{'type': event.name, ...event.data}));
        }
        break;
      case 'USER_UPDATE':
        final relationship = event.data['relationship'];
        if (relationship is Map) {
          final detail = Map<String, Object?>.from(relationship);
          final target = _relationshipTarget(detail);
          final previous = state.relationshipType(target);
          final changed = target != null && previous != detail['type'];
          if (target != null) _applyRelationship(target, detail);
          final errorCode = detail['error_code'];
          if (errorCode is String && errorCode.isNotEmpty) {
            state = state.copyWith(
              error: userFacingGatewayError(
                <String, Object?>{'code': errorCode},
                fallback: 'The friend request could not be delivered.',
              ),
            );
          }
          final acceptedIncomingRequest =
              previous == 'pending_in' && detail['type'] == 'friend';
          if (changed &&
              !acceptedIncomingRequest &&
              (!_appActive || detail['type'] == 'pending_in')) {
            unawaited(_notifyRelationshipEvent(target, detail));
          }
        } else if (event.data['id'] != null &&
            event.data['origin_domain'] != null &&
            event.data['username'] != null) {
          _applyUserProfileUpdate(KaedeUser.fromJson(event.data));
        }
        _scheduleNavigationRefresh();
        break;
      case 'VOICE_TOKEN':
        final correlation = event.data['move_session_id'];
        final grant = event.data['grant'];
        final grantCorrelation =
            grant is Map<String, Object?> ? grant['move_session_id'] : null;
        final localMove = grant is Map<String, Object?> &&
            correlation == null &&
            grantCorrelation == null;
        final correlatedMove = correlation is String &&
            RegExp(r'^[A-Za-z0-9_-]{32,64}$').hasMatch(correlation) &&
            grantCorrelation == correlation;
        if (localMove || correlatedMove) {
          _scheduleNavigationRefresh();
        }
        break;
      case 'GUILD_MEMBERS_CHUNK':
        _applyMemberRoster(
          event.data['members'],
          guild: _guildRef(event.data),
        );
        break;
      case 'GUILD_MEMBER_LIST_UPDATE':
        final operations = event.data['ops'];
        if (operations is List) {
          for (final operation in operations) {
            if (operation is Map) {
              _applyMemberRoster(
                Map<String, Object?>.from(operation)['items'],
                guild: _guildRef(event.data),
              );
            }
          }
        }
        break;
      case 'PRESENCE_UPDATE':
        final user = _userRef(event.data);
        if (user != null) {
          final visiblePresence = _presence(event.data['status']);
          final accountPreference = _presence(
            event.data['preference'] ?? event.data['status'],
          );
          final parsedPresenceState = user == state.user?.ref
              ? PresenceControlState.tryParse(event.data['presence_state'])
              : null;
          final presenceByUser = Map<EntityRef, PresenceStatus>.of(
            state.presenceByUser,
          )..[user] = visiblePresence;
          state = state.copyWith(
            presenceByUser: Map.unmodifiable(presenceByUser),
            presencePreference: user == state.user?.ref
                ? (parsedPresenceState?.effectiveStatus ?? accountPreference)
                : state.presencePreference,
            presenceState: parsedPresenceState ?? state.presenceState,
          );
          if (user == state.user?.ref) {
            _scheduleMetadataCache(const <String>{'preferences'});
          }
        }
        break;
      case 'FEDERATION_PEER_STATUS':
        // Peer health is operator-facing. User-visible remote availability is
        // delivered through guild/channel availability events instead.
        break;
      case 'TRACKER_BOARD_UPDATE' ||
            'TRACKER_LANE_CREATE' ||
            'TRACKER_LANE_UPDATE' ||
            'TRACKER_LANE_DELETE' ||
            'TRACKER_TASK_CREATE' ||
            'TRACKER_TASK_UPDATE' ||
            'TRACKER_TASK_DELETE':
        // The active tracker view observes these raw events and refreshes its
        // versioned board projection. They do not change guild navigation.
        break;
      default:
        // Preserve forward compatibility without refreshing for every frame:
        // the existing debounce coalesces an unknown mutation burst into one
        // bounded REST reconciliation.
        _scheduleNavigationRefresh();
    }
  }

  void _applyMessageUpdate(
    Map<String, Object?> data, {
    bool? reactionRemoved,
  }) {
    final target = _messageRef(data);
    if (target == null) return;
    if (data['author_id'] != null && data['created_at'] != null) {
      var message = KaedeMessage.fromJson(data);
      _acceptFreshSafetyMessage(message);
      if (message.thread case final thread?) {
        message = message.copyWith(thread: _upsertThreadBroadcast(thread));
      }
      if (message.e2ee != null) {
        unawaited(_decryptIncoming(message, update: true));
      } else {
        _patchStoredMessage(target, (_) => message);
        _patchThreadStarter(target, (_) => message);
      }
      return;
    }
    KaedeChannel? attachedThread;
    final rawThread = data['thread'];
    if (rawThread is Map) {
      final update = Map<String, Object?>.from(rawThread);
      final ref = _entityRef(update['id'], update['origin_domain']);
      final current = ref == null ? null : _channel(ref);
      attachedThread = current?.isThread == true
          ? mergeThreadChannelUpdate(current!, update)
          : KaedeChannel.fromJson(update);
      _upsertThread(attachedThread);
      if (current == null) {
        unawaited(_refreshThreadProjection(attachedThread.ref));
      }
    }
    KaedeMessage patch(KaedeMessage message) {
      var next = attachedThread == null
          ? message
          : message.copyWith(thread: attachedThread);
      if (data.containsKey('pinned')) {
        next = next.copyWith(pinned: data['pinned'] == true);
      }
      if (gatewayReactionEmoji(data) case final emoji?) {
        final currentUser = state.user;
        final reconciled = reconcileReactionUpdate(
          next.reactionCounts,
          next.reactedEmoji,
          emoji: emoji,
          removed: reactionRemoved ?? data['removed'] == true,
          currentUser: currentUser != null &&
              '${data['user_id']}' == currentUser.ref.id.value &&
              '${data['user_domain']}' == currentUser.ref.domain.value,
        );
        next = next.copyWith(
          reactionCounts: reconciled.counts,
          reactedEmoji: reconciled.reactedEmoji,
        );
      }
      if (data.containsKey('delivery_status')) {
        final status = '${data['delivery_status']}';
        next = next.copyWith(
          deliveryStatus: status,
          failureReason: status == 'failed'
              ? userFacingGatewayError(
                  data,
                  fallback: 'The message was not delivered.',
                )
              : null,
          clearFailureReason: status != 'failed',
        );
      }
      return next;
    }

    _patchStoredMessage(target, patch);
    _patchThreadStarter(target, patch);
  }

  void _applyAttachmentUpdate(Map<String, Object?> data) {
    final target = _messageRef(data);
    final raw = data['attachment'];
    if (target == null || raw is! Map) return;
    final attachment = KaedeAttachment.fromJson(Map<String, Object?>.from(raw));
    _patchStoredMessage(target, (message) {
      final items = <KaedeAttachment>[];
      var replaced = false;
      for (final item in message.attachments) {
        if (item.ref == attachment.ref) {
          items.add(attachment);
          replaced = true;
        } else {
          items.add(item);
        }
      }
      if (!replaced) items.add(attachment);
      return message.copyWith(attachments: List.unmodifiable(items));
    });
  }

  void _applyReactionClear(EntityRef target, {String? emoji}) {
    KaedeMessage patch(KaedeMessage message) {
      final reconciled = reconcileClearedReactions(
        message.reactionCounts,
        message.reactedEmoji,
        emoji: emoji,
      );
      return message.copyWith(
        reactionCounts: reconciled.counts,
        reactedEmoji: reconciled.reactedEmoji,
      );
    }

    _patchStoredMessage(target, patch);
    _patchThreadStarter(target, patch);
  }

  void _patchStoredMessage(
    EntityRef target,
    KaedeMessage Function(KaedeMessage message) patch,
  ) {
    for (final entry in state.messageStore.entries.toList()) {
      final index = entry.value.indexWhere((item) => item.ref == target);
      if (index < 0) continue;
      final messages = List<KaedeMessage>.of(entry.value);
      final previous = messages[index];
      messages[index] = patch(previous);
      if (previous.deliveryStatus != messages[index].deliveryStatus) {
        _dismissReadDividerAfterSend(messages[index]);
      }
      _setChannelMessages(entry.key, messages);
      unawaited(_cacheMessage(messages[index]));
      return;
    }
  }

  void _applyUserProfileUpdate(KaedeUser user) {
    final store = <EntityRef, List<KaedeMessage>>{};
    final changedChannels = <EntityRef>[];
    final changedRows = <EntityRef, Set<String>>{};
    for (final entry in state.messageStore.entries) {
      var changed = false;
      final messages = entry.value.map((message) {
        if (message.authorRef != user.ref) return message;
        changed = true;
        changedRows
            .putIfAbsent(entry.key, () => <String>{})
            .add(message.ref.wire);
        return message.copyWith(author: user);
      }).toList(growable: false);
      store[entry.key] =
          changed ? List<KaedeMessage>.unmodifiable(messages) : entry.value;
      if (changed) changedChannels.add(entry.key);
    }
    final dms = state.dms
        .map(
          (channel) => channel.withRecipientReplaced(user.ref, user),
        )
        .toList(growable: false);
    final relationships = state.relationships.map((relationship) {
      final raw = Map<String, Object?>.from(relationship);
      final related = raw['user'];
      if (related is Map) {
        try {
          if (KaedeUser.fromJson(Map<String, Object?>.from(related)).ref ==
              user.ref) {
            raw['user'] = user.toJson();
          }
        } on Object {
          // Ignore a malformed unrelated relationship projection.
        }
      }
      return Map<String, Object?>.unmodifiable(raw);
    }).toList(growable: false);
    state = state.copyWith(
      user: state.user?.ref == user.ref ? user : state.user,
      dms: List<KaedeChannel>.unmodifiable(dms),
      relationships: List<Map<String, Object?>>.unmodifiable(relationships),
      messageStore: Map<EntityRef, List<KaedeMessage>>.unmodifiable(store),
      userProfiles: Map<EntityRef, KaedeUser>.unmodifiable(
        <EntityRef, KaedeUser>{...state.userProfiles, user.ref: user},
      ),
    );
    _displayNameIndex[user.ref] = user.name;
    for (final channel in changedChannels) {
      _markMessageRowsDirty(channel, changedRows[channel]!);
      unawaited(_cacheMessages(channel));
    }
    _scheduleMetadataCache(const <String>{'dms', 'relationships'});
  }

  void applyUserProfile(KaedeUser user) => _applyUserProfileUpdate(user);

  Future<void>? _safetyReconciliation;
  String? _safetyReconciliationAccount;
  Timer? _safetyRetry;
  Timer? _gatewaySafetyDelay;
  final _syncRandom = Random();
  int _safetyFailures = 0;

  void _acceptFreshSafetyMessage(KaedeMessage message) {
    if (contentSafety.acceptFreshMessage(message)) {
      unawaited(contentSafety.save().catchError((Object _) {
        final account = api.tokens?.accountKey;
        if (account != null) _scheduleSafetyRetry(account);
      }));
    }
  }

  Future<void> hideReportedContent(KaedeMessage message) async {
    contentSafety.apply({
      'message_refs': [message.ref.wire],
      'attachment_refs': [
        for (final attachment in message.attachments) attachment.ref.wire
      ],
      'state': 'hidden',
    });
    _applyContentSafety();
    await contentSafety.save();
    unawaited(_persistContentSafety().catchError((Object _) {
      final account = api.tokens?.accountKey;
      if (account != null) _scheduleSafetyRetry(account);
    }));
  }

  void _applyContentSafety() {
    for (final entry in state.messageStore.entries.toList()) {
      _setChannelMessages(entry.key, entry.value);
    }
    state = state.copyWith(threads: [
      for (final thread in state.threads)
        if (thread.starterMessage case final starter?)
          thread.copyWith(starterMessage: contentSafety.protect(starter))
        else
          thread,
    ]);
  }

  Future<void> _persistContentSafety() async {
    final account = api.tokens?.accountKey;
    if (account == null || contentSafety.accountKey != account) return;
    // Persist the deny-list before any fallible purge. A crash must not reveal
    // bytes again; reconnect retries disk and vault cleanup before its cursor.
    await contentSafety.save();
    await contentSafety.purgeFiles();
    if (contentSafety.messages.isEmpty &&
        contentSafety.attachments.isEmpty &&
        contentSafety.deletedMessages.isEmpty) {
      return;
    }
    await _queueCacheWrite(() =>
        database.purgeSafetySnapshots(account, contentSafety.blocksValue));
    if (!contentSafety.hasDestructiveRestrictions) return;
    var client = _e2eeFuture;
    final userRef = state.user?.ref.wire;
    if (client == null &&
        userRef != null &&
        userRef == api.tokens?.userRef?.wire) {
      final saved = await const MobileE2EEStore().load(userRef);
      if (saved?.messageCache.values.any((entry) => contentSafety
                  .purgesPlaintext(entry.messageRef, entry.plaintext)) ==
              true &&
          api.tokens?.accountKey == account) {
        client = e2eeClient();
      }
    }
    if (client != null) await (await client).purgeSafetyCache();
  }

  Future<void> reconcileContentSafety() {
    final active = _safetyReconciliation;
    if (active != null) {
      return _safetyReconciliationAccount == api.tokens?.accountKey
          ? active
          : active.then((_) => reconcileContentSafety());
    }
    if (_safetyReconciliationAccount != api.tokens?.accountKey) {
      _safetyRetry?.cancel();
      _safetyRetry = null;
      _safetyFailures = 0;
    }
    _safetyReconciliationAccount = api.tokens?.accountKey;
    final task = _reconcileContentSafety();
    _safetyReconciliation = task;
    return task.whenComplete(() {
      if (identical(_safetyReconciliation, task)) _safetyReconciliation = null;
    });
  }

  Future<void> _reconcileContentSafety() async {
    final account = api.tokens?.accountKey;
    if (account == null) return;
    try {
      await contentSafety.load(database, account);
      var released = false;
      final messageRefs = <String>{...contentSafety.messages.keys};
      final attachmentRefs = <String>{...contentSafety.attachments.keys};
      void collect(Object? value) {
        if (value is List) {
          for (final item in value) {
            collect(item);
          }
          return;
        }
        if (value is! Map) return;
        final id = value['id'];
        final domain = value['origin_domain'];
        if (id is String && domain is String) {
          if (value.containsKey('channel_id') &&
              value.containsKey('author_id')) {
            messageRefs.add(EntityRef.parse('$id@$domain').wire);
          } else if (value.containsKey('filename') &&
              value.containsKey('content_type')) {
            attachmentRefs.add(EntityRef.parse('$id@$domain').wire);
          }
        }
        final attachmentId = value['attachment_id'];
        final attachmentDomain = value['attachment_domain'];
        if (attachmentId is String && attachmentDomain is String) {
          attachmentRefs
              .add(EntityRef.parse('$attachmentId@$attachmentDomain').wire);
        }
        for (final child in value.values) {
          collect(child);
        }
      }

      final edits = <String, DateTime?>{};
      for (final row in await database.safetySnapshots(account)) {
        collect(row);
        if (row.containsKey('channel_id') &&
            row.containsKey('author_id') &&
            row['deleted_at'] == null) {
          edits["${row['id']}@${row['origin_domain']}"] =
              DateTime.tryParse('${row['edited_at']}')?.toUtc();
        }
      }
      for (final rows in state.messageStore.values) {
        for (final message in rows) {
          collect(message.toJson());
        }
      }
      final userRef = api.tokens?.userRef?.wire;
      if (userRef != null) {
        final vault = await const MobileE2EEStore().load(userRef);
        for (final entry in vault?.messageCache.values ??
            const <MobileMessageCacheEntry>[]) {
          if (entry.messageRef case final ref?) messageRefs.add(ref);
          collect(jsonDecode(entry.plaintext));
        }
      }
      final directory = await getTemporaryDirectory();
      final mediaName = RegExp(r'^kaede-media-([0-9]+)-(.+)$');
      await for (final entry in directory.list()) {
        final match = mediaName.firstMatch(entry.uri.pathSegments.last);
        if (match != null) {
          final suffix = match[2]!;
          // Old names did not encode the domain boundary; test valid prefixes.
          for (var split = suffix.indexOf('-');
              split >= 0;
              split = suffix.indexOf('-', split + 1)) {
            try {
              attachmentRefs.add(
                  EntityRef.parse('${match[1]}@${suffix.substring(0, split)}')
                      .wire);
            } on FormatException {/* A filename prefix is not an instance. */}
          }
        }
      }
      if (api.tokens?.accountKey != account) return;
      final messages = messageRefs.toList();
      final attachments = attachmentRefs.toList();
      final stale = <String>{};
      var next = contentSafety.cursor;
      var legacy = false;
      final count = max(messages.length, attachments.length);
      for (var offset = 0; offset < max(1, count);) {
        if (api.tokens?.accountKey != account) return;
        final size = legacy ? 200 : 1024;
        final ids = messages.skip(offset).take(size).toList();
        final files = attachments.skip(offset).take(size).toList();
        // A missing change may release an old hold, never one that arrived
        // while this request was in flight.
        final priorMessages = {
          for (final id in ids)
            if (contentSafety.messages.containsKey(id))
              id: contentSafety.messages[id]
        };
        final priorFiles = {
          for (final id in files)
            if (contentSafety.attachments.containsKey(id))
              id: contentSafety.attachments[id]
        };
        Map<String, Object?>? delta;
        if (!legacy && count > 0) {
          try {
            delta =
                await api.sendJson('POST', '/api/v1/safety/cache-sync', data: {
              if (offset == 0) 'after': next,
              'message_refs': ids,
              'attachment_refs': files,
            });
          } on KaedeException catch (error) {
            if (error.status != 404 && error.status != 405) rethrow;
            legacy = true;
            continue;
          }
          if (api.tokens?.accountKey != account) return;
          if (delta['checked'] != ids.length + files.length ||
              delta['changes'] is! List ||
              delta['edits'] is! Map) {
            throw const FormatException('Invalid cache check.');
          }
        }
        if (offset == 0) {
          var first = delta;
          while (true) {
            final page = first ??
                await api.getJson('/api/v1/safety/client-state',
                    query: {'after': next, 'limit': 200});
            first = null;
            if (api.tokens?.accountKey != account) return;
            final cursor = page['next_cursor'];
            if (cursor is! String ||
                page['items'] is! List ||
                page['has_more'] is! bool ||
                BigInt.parse(cursor) < BigInt.parse(next) ||
                (page['has_more'] == true && cursor == next)) {
              throw const FormatException('Invalid content safety page.');
            }
            for (final item in page['items']! as List) {
              final update = Map<String, Object?>.from(item as Map);
              released = released || update['state'] == 'released';
              contentSafety.apply(update);
            }
            if ((page['items']! as List).isNotEmpty &&
                (page['has_more'] == true || count > 0)) {
              _applyContentSafety();
              await _persistContentSafety();
              if (api.tokens?.accountKey != account) return;
            }
            next = cursor;
            if (page['has_more'] != true) break;
          }
        }
        if (count == 0) break;
        final List<Object?> updates;
        if (delta == null) {
          final result = await api.sendJson(
              'POST', '/api/v1/safety/content-status',
              data: {'message_refs': ids, 'attachment_refs': files});
          updates = result['items']! as List;
        } else {
          updates = List<Object?>.of(delta['changes']! as List);
          final allowed = ids.toSet();
          final availableFiles = files.toSet();
          for (final item in updates) {
            final row = item as Map;
            allowed.removeAll(row['message_refs'] as List);
            availableFiles.removeAll(row['attachment_refs'] as List);
          }
          final timestamps = delta['edits']! as Map;
          for (final ref in allowed) {
            if (edits.containsKey(ref) &&
                edits[ref] !=
                    DateTime.tryParse('${timestamps[ref]}')?.toUtc()) {
              stale.add(ref);
            }
          }
          allowed.retainWhere((id) =>
              priorMessages.containsKey(id) &&
              priorMessages[id] == contentSafety.messages[id]);
          availableFiles.retainWhere((id) =>
              priorFiles.containsKey(id) &&
              priorFiles[id] == contentSafety.attachments[id]);
          if (allowed.isNotEmpty || availableFiles.isNotEmpty) {
            updates.add({
              'state': 'released',
              'message_refs': allowed.toList(),
              'attachment_refs': availableFiles.toList()
            });
          }
        }
        if (api.tokens?.accountKey != account) return;
        for (final item in updates) {
          final update = Map<String, Object?>.from(item as Map);
          if (update['state'] == 'released') {
            for (final ref in (update['message_refs'] as List).cast<String>()) {
              if (contentSafety.messages[ref] == 'pending_review') {
                released = true;
              }
              if (update.containsKey('edited_at') &&
                  edits.containsKey(ref) &&
                  edits[ref] !=
                      DateTime.tryParse('${update['edited_at']}')?.toUtc()) {
                stale.add(ref);
              }
            }
            if ((update['attachment_refs'] as List).any(
                (ref) => contentSafety.attachments[ref] == 'pending_review')) {
              released = true;
            }
          }
          contentSafety.apply(update);
        }
        offset += size;
        if (offset < count && updates.isNotEmpty) {
          _applyContentSafety();
          await _persistContentSafety();
        }
      }
      if (api.tokens?.accountKey != account) return;
      _applyContentSafety();
      await _persistContentSafety();
      if (stale.isNotEmpty) {
        await _queueCacheWrite(
            () => database.removeCachedMessages(account, stale));
        released = true;
      }
      if (api.tokens?.accountKey != account) return;
      if (next != contentSafety.cursor) {
        contentSafety.cursor = next;
        await contentSafety.save();
      }
      _safetyFailures = 0;
      _safetyRetry?.cancel();
      _safetyRetry = null;
      if (released &&
          state.phase == SessionPhase.ready &&
          state.selectedChannel != null) {
        unawaited(loadMessages());
      }
    } on KaedeException catch (error) {
      if (error.status == 404 || error.status == 405) return; // Older servers.
      DebugLog.instance.record(DebugEvent.gatewayReconnecting,
          step: 'safety_sync', error: error);
      _scheduleSafetyRetry(account, error.retryAfter);
    } on Object {
      // Durable local revocations remain enforced during transient sync/purge failures.
      DebugLog.instance
          .record(DebugEvent.gatewayReconnecting, step: 'safety_cleanup');
      _scheduleSafetyRetry(account);
    }
  }

  void _scheduleSafetyRetry(String account, [Duration? retryAfter]) {
    if (!mounted || api.tokens?.accountKey != account) return;
    if (_safetyRetry?.isActive == true && retryAfter == null) return;
    _safetyRetry?.cancel();
    final window = min(300000, 15000 << min(_safetyFailures++, 5));
    final delay = max(retryAfter?.inMilliseconds ?? 0, window ~/ 2) +
        _syncRandom.nextInt(window ~/ 2);
    _safetyRetry = Timer(Duration(milliseconds: delay), () {
      _safetyRetry = null;
      if (mounted && api.tokens?.accountKey == account) {
        unawaited(reconcileContentSafety());
      }
    });
  }

  void _evictMessages(Set<EntityRef> targets) {
    final account = api.tokens?.accountKey;
    if (account == null || targets.isEmpty) return;
    final attachments = <EntityRef>{
      for (final rows in state.messageStore.values)
        for (final row in rows)
          if (targets.contains(row.ref))
            for (final attachment in row.attachments) attachment.ref,
    };
    if (attachments.isNotEmpty) {
      unawaited(_purgeDownloadedAttachments(attachments));
    }
    unawaited(_queueCacheWrite(() => database.removeCachedMessages(
            account, targets.map((ref) => ref.wire).toSet()))
        .catchError((Object _) => _scheduleSafetyRetry(account)));
  }

  void _purgeDeletedPlaintext() {
    final client = _e2eeFuture;
    final account = api.tokens?.accountKey;
    if (client != null && account != null) {
      unawaited(client
          .then((value) => value.purgeDeletedMessages())
          .catchError((Object _) => _scheduleSafetyRetry(account)));
    }
  }

  void _tombstoneMessage(EntityRef target) {
    contentSafety.deletedMessages.add(target.wire);
    KaedeMessage tombstone(KaedeMessage message) => message.copyWith(
          clearContent: true,
          clearReferencedMessage: true,
          stickerItems: const <KaedeStickerItem>[],
          embeds: const <RichEmbed>[],
          components: const <RichMessageLayout>[],
          clearForwardedMessageRef: true,
          clearForwardedMessage: true,
          clearForwardSnapshot: true,
          clearDecryptedForwardSnapshot: true,
          clearPoll: true,
          clearPollResult: true,
          clearEncryptedPollProjection: true,
          clearE2ee: true,
          e2eeVerified: false,
          attachments: const <KaedeAttachment>[],
          decryptedAttachments: const <Json>[],
          clearDecryptedAllowedMentions: true,
          mentionUserRefs: const <EntityRef>[],
          mentionRoleRefs: const <EntityRef>[],
          mentionEveryone: false,
          reactionCounts: const <String, int>{},
          reactedEmoji: const <String>{},
          pinned: false,
          deletedAt: DateTime.now().toUtc(),
        );

    _patchStoredMessage(target, tombstone);
    _patchThreadStarter(target, tombstone);
  }

  void _patchThreadStarter(
    EntityRef target,
    KaedeMessage Function(KaedeMessage message) patch,
  ) {
    var changed = false;
    final threads = state.threads.map((thread) {
      final starter = thread.starterMessage;
      if (starter == null ||
          starter.ref != target ||
          starter.channelRef != thread.ref) {
        return thread;
      }
      changed = true;
      return thread.copyWith(starterMessage: patch(starter));
    }).toList(growable: false);
    if (changed) {
      state = state.copyWith(threads: List<KaedeChannel>.unmodifiable(threads));
    }
  }

  EntityRef? _messageRef(Map<String, Object?> data) {
    final id = data['message_id'] ?? data['id'];
    final domain = data['message_domain'] ?? data['origin_domain'];
    return _entityRef(id, domain);
  }

  void _applyPollVote(
    Map<String, Object?> data, {
    required bool added,
  }) {
    final target = _messageRef(data);
    final voter = _userRef(data);
    final answerId = _asInt(data['answer_id']);
    if (target == null || voter == null || answerId < 1) return;
    KaedeMessage patch(KaedeMessage message) {
      final poll = message.poll;
      if (poll == null) return message;
      return message.copyWith(
        poll: poll.withVote(
          answerId: answerId,
          added: added,
          isCurrentUser: voter == state.user?.ref,
        ),
      );
    }

    _patchStoredMessage(target, patch);
    _patchThreadStarter(target, patch);
  }

  EntityRef? _channelRef(Map<String, Object?> data) =>
      _entityRef(data['channel_id'], data['channel_domain']);

  void _applyPresenceSnapshot(Object? raw) {
    if (raw is! List) return;
    final presenceByUser = Map<EntityRef, PresenceStatus>.of(
      state.presenceByUser,
    );
    for (final entry in raw.whereType<Map<Object?, Object?>>()) {
      final presence = Map<String, Object?>.from(entry);
      final user = _userRef(presence);
      if (user != null) {
        presenceByUser[user] = _presence(presence['status']);
      }
    }
    state = state.copyWith(
      presenceByUser: Map.unmodifiable(presenceByUser),
    );
  }

  /// Applies a `GUILD_MEMBERS_CHUNK` or member-list range payload. Only the
  /// gateway knows presence: the REST roster deliberately omits it, so this is
  /// what keeps the member list's status dots honest.
  void _applyMemberRoster(Object? raw, {EntityRef? guild}) {
    if (raw is! List) return;
    final presenceByUser = Map<EntityRef, PresenceStatus>.of(
      state.presenceByUser,
    );
    final profiles = Map<EntityRef, KaedeUser>.of(state.userProfiles);
    final membersByGuild = <EntityRef, List<GuildMember>>{
      for (final entry in state.guildMembers.entries)
        entry.key: List<GuildMember>.of(entry.value),
    };
    final roster = guild == null
        ? null
        : <EntityRef, GuildMember>{
            for (final member in membersByGuild[guild] ?? const <GuildMember>[])
              member.user.ref: member,
          };
    var changed = false;
    for (final entry in raw.whereType<Map<Object?, Object?>>()) {
      final member = entry.map((key, value) => MapEntry('$key', value));
      final rawUser = member['user'];
      if (rawUser is! Map) continue;
      final KaedeUser user;
      try {
        user = KaedeUser.fromJson(
          rawUser.map((key, value) => MapEntry('$key', value)),
        );
      } on Object {
        continue;
      }
      if (profiles[user.ref] != user) {
        profiles[user.ref] = user;
        changed = true;
      }
      if (roster != null) {
        try {
          roster[user.ref] = GuildMember.fromJson(member);
          changed = true;
        } on Object {
          // Profile and presence can still be useful for an older partial row.
        }
      }
      if (member.containsKey('presence')) {
        final presence = _presence(member['presence']);
        if (presenceByUser[user.ref] != presence) {
          presenceByUser[user.ref] = presence;
          changed = true;
        }
      }
    }
    if (guild != null && roster != null) {
      membersByGuild[guild] = List.unmodifiable(roster.values);
    }
    if (!changed) return;
    state = state.copyWith(
      presenceByUser: Map.unmodifiable(presenceByUser),
      userProfiles: Map.unmodifiable(profiles),
      guildMembers: Map.unmodifiable(membersByGuild),
    );
  }

  void _removeGuildMember(Map<String, Object?> data) {
    final guild = _guildRef(data);
    final nestedUser = data['user'];
    final user = nestedUser is Map
        ? _entityRef(nestedUser['id'], nestedUser['origin_domain'])
        : _userRef(data);
    if (guild == null ||
        user == null ||
        !state.guildMembers.containsKey(guild)) {
      return;
    }
    final roster = state.guildMembers[guild]!
        .where((member) => member.user.ref != user)
        .toList(growable: false);
    state = state.copyWith(
      guildMembers: Map.unmodifiable(<EntityRef, List<GuildMember>>{
        ...state.guildMembers,
        guild: List.unmodifiable(roster),
      }),
    );
  }

  void _applyGuildDelete(Map<String, Object?> data) {
    final guild = guildDeleteRef(data);
    if (guild == null) return;
    final channels = deletedGuildChannelRefs(state, guild);
    final attachments = <EntityRef>{
      for (final channel in channels)
        for (final message
            in state.messageStore[channel] ?? const <KaedeMessage>[])
          for (final attachment in message.attachments) attachment.ref,
    };
    final outboxNonces = <String>[
      for (final item in state.outbox)
        if (channels.any((channel) => channel.wire == item.channelRef))
          item.nonce,
    ];
    final calls = <IncomingCall>{
      if (state.incomingCall case final call?
          when channels.contains(call.channel))
        call,
      if (state.pendingCallJoin case final call?
          when channels.contains(call.channel))
        call,
    };

    _removedGuilds.add(guild);
    _selfModerationRequestGeneration += 1;
    _conversationSelectionGeneration += 1;
    _messageJumpGeneration += 1;
    for (final channel in channels) {
      _removedGuildChannels[channel] = guild;
      _messageRequestGenerations[channel] =
          (_messageRequestGenerations[channel] ?? 0) + 1;
      _dirtyMessageRows.remove(channel);
      _pendingAcknowledgements.remove(channel);
      _acknowledgementsInFlight.remove(channel);
      _requiredThreadActivations.remove(channel);
    }

    final responseKeys = <String>{
      for (final entry in _interactionResponseIdentities.entries)
        if (channels.contains(entry.value.channel)) entry.key,
      for (final entry in _pendingInteractionResponses.entries)
        if (channels.contains(entry.value.response.channelRef)) entry.key,
      for (final entry in state.interactionResponses.entries)
        if (channels.contains(entry.value.channelRef)) entry.key,
    };
    for (final key in responseKeys) {
      _presentedInteractionResponses.remove(key);
      _pendingInteractionResponses.remove(key);
      _interactionResponseRevisions.remove(key);
      _interactionResponseIdentities.remove(key);
      _interactionResponseTombstones.remove(key);
      _decryptingInteractionResponses.remove(key);
    }

    final removedSelection = state.selectedGuild == guild ||
        channels.contains(state.selectedChannel);
    state = purgeDeletedGuildProjection(state, guild);
    if (removedSelection) {
      _selfModerationExpiryTimer?.cancel();
      _selfModerationRetryTimer?.cancel();
      _selfModerationExpiryTimer = null;
      _selfModerationRetryTimer = null;
      push.setAppVisibility(active: _appActive);
    }
    for (final call in calls) {
      unawaited(systemCalls.end(call.call.wire));
    }

    final tokens = api.tokens;
    if (tokens != null) {
      final accountKey = tokens.accountKey;
      final generation = _sessionLoadGeneration;
      unawaited(_queueCacheWrite(() async {
        if (!_cacheSessionIsCurrent(accountKey, generation)) return;
        for (final channel in channels) {
          await database.clearSnapshots(
            accountKey,
            'messages:${channel.wire}',
          );
          await database.removeSnapshot(
            accountKey,
            'drafts',
            channel.wire,
          );
        }
        for (final nonce in outboxNonces) {
          await database.deleteOutbox(nonce);
        }
      }));
      _dirtyCacheGroups.addAll(const <String>{'guilds', 'preferences'});
      unawaited(_cacheLists());
    }
    if (attachments.isNotEmpty) {
      unawaited(_purgeDownloadedAttachments(attachments));
    }
    _scheduleNavigationRefresh();
  }

  /// Asks the gateway for a guild's member list so presence arrives with it.
  void requestGuildMembers(EntityRef guild, {String query = ''}) {
    if (!state.gatewayHealth.isConnected) return;
    gateway.requestMembers(guild.wire, query: query);
  }

  void requestVoiceChannelInfo(EntityRef guild) {
    if (!state.gatewayHealth.isConnected) return;
    gateway.requestChannelInfo(guild.wire);
  }

  void requestGuildSoundboardSounds(List<EntityRef> guilds) {
    if (!state.gatewayHealth.isConnected || guilds.isEmpty) return;
    gateway.requestSoundboardSounds([
      for (final guild in guilds) guild.wire,
    ]);
  }

  /// The account's own presence is authoritative locally: the gateway does not
  /// echo a PRESENCE_UPDATE back to the client that set it.
  PresenceStatus presenceFor(KaedeUser user) => user.ref == state.user?.ref
      ? state.presencePreference
      : state.presenceByUser[user.ref] ?? user.presence;

  EntityRef? _userRef(Map<String, Object?> data) => _entityRef(
        data['user_id'] ?? data['id'],
        data['user_domain'] ?? data['origin_domain'],
      );

  EntityRef? _guildRef(Map<String, Object?> data) =>
      _entityRef(data['guild_id'], data['guild_domain']);

  EntityRef? _entityRef(Object? id, Object? domain) {
    if (id == null || domain == null || '$id'.isEmpty || '$domain'.isEmpty) {
      return null;
    }
    try {
      return EntityRef(Snowflake('$id'), Domain('$domain'));
    } on Object {
      return null;
    }
  }

  int _asInt(Object? value) {
    if (value is bool) return value ? 1 : 0;
    if (value is int) return value;
    return int.tryParse('$value') ?? 0;
  }

  PresenceStatus _presence(Object? value) {
    final raw = '$value'.toLowerCase();
    return PresenceStatus.values.firstWhere(
      (item) => item.name == raw,
      orElse: () => PresenceStatus.offline,
    );
  }

  void _incrementUnread(EntityRef channel, {required bool mentioned}) {
    final unread = Map<EntityRef, int>.of(state.unreadCounts)
      ..[channel] = (state.unreadCounts[channel] ?? 0) + 1;
    final mentions = Map<EntityRef, int>.of(state.mentionCounts);
    if (mentioned) {
      mentions[channel] = (mentions[channel] ?? 0) + 1;
    }
    state = state.copyWith(
      unreadCounts: Map.unmodifiable(unread),
      mentionCounts: Map.unmodifiable(mentions),
    );
    _scheduleMetadataCache(const <String>{'preferences'});
  }

  Future<void> _acknowledge(EntityRef channel, EntityRef message) async {
    final target = _channel(channel);
    if (target == null || !canReadRetainedChannelHistory(target)) return;
    final confirmed = state.readPositions[channel];
    final existing = _pendingAcknowledgements[channel];
    if ((confirmed != null && compareReadPositions(message, confirmed) <= 0) ||
        (existing != null &&
            compareReadPositions(message, existing.message) <= 0)) {
      return;
    }
    _pendingAcknowledgements[channel] = _PendingAcknowledgement(
      message: message,
      readVersion: _readVersions[channel] ?? 0,
      unread: state.unreadCounts[channel] ?? 0,
      mentions: state.mentionCounts[channel] ?? 0,
    );
    await _drainAcknowledgement(channel);
  }

  Future<void> _drainAcknowledgement(EntityRef channel) async {
    final account = api.tokens?.accountKey;
    final generation = _sessionLoadGeneration;
    if (account == null ||
        !_sessionIsCurrent(account, generation) ||
        !_acknowledgementsInFlight.add(channel)) {
      return;
    }
    try {
      while (true) {
        final pending = _pendingAcknowledgements[channel];
        if (pending == null) break;
        try {
          await repository.acknowledge(channel, pending.message,
              readVersion: pending.readVersion);
          if (!_sessionIsCurrent(account, generation)) return;
          if (identical(_pendingAcknowledgements[channel], pending)) {
            state = state.copyWith(
                readPositions: mergeReadPositions(
                    state.readPositions, {channel: pending.message}));
            _dismissResolved(positions: {channel: pending.message});
            await _reconcileAcknowledgedChannel(channel, pending);
            if (identical(_pendingAcknowledgements[channel], pending)) {
              _pendingAcknowledgements.remove(channel);
            }
          }
          if (_pendingAcknowledgements.isEmpty) {
            _setDegradedWarning(DegradedFeature.acknowledgements, null);
          }
        } on Object catch (error) {
          if (!_sessionIsCurrent(account, generation)) return;
          if (!identical(_pendingAcknowledgements[channel], pending)) break;
          if (error is KaedeException && error.status == 409) {
            _pendingAcknowledgements.remove(channel);
            _manualUnreadPaused.add(channel);
            await _refreshReadBadges();
            break;
          }
          final target = _channel(channel);
          if (target == null || !canReadRetainedChannelHistory(target)) {
            _pendingAcknowledgements.remove(channel);
            break;
          }
          final latest = _pendingAcknowledgements[channel] ?? pending;
          final retry = latest.copyWith(
            attempt: latest.attempt + 1,
            restored: true,
          );
          _pendingAcknowledgements[channel] = retry;
          _restoreUnreadAfterFailedAcknowledgement(channel, retry);
          _setDegradedWarning(
            DegradedFeature.acknowledgements,
            userFacingError(
              error,
              summary:
                  'Messages could not be marked as read. Unread markers remain and Kaede will retry.',
            ),
          );
          _scheduleAcknowledgementRetry();
          break;
        }
      }
    } finally {
      if (_sessionIsCurrent(account, generation)) {
        _acknowledgementsInFlight.remove(channel);
      }
    }
  }

  void _restoreUnreadAfterFailedAcknowledgement(
    EntityRef channel,
    _PendingAcknowledgement pending,
  ) {
    final unread = Map<EntityRef, int>.of(state.unreadCounts);
    final mentions = Map<EntityRef, int>.of(state.mentionCounts);
    if (pending.unread > 0) {
      unread[channel] = max(unread[channel] ?? 0, pending.unread);
    }
    if (pending.mentions > 0) {
      mentions[channel] = max(mentions[channel] ?? 0, pending.mentions);
    }
    state = state.copyWith(
      unreadCounts: Map.unmodifiable(unread),
      mentionCounts: Map.unmodifiable(mentions),
    );
    _scheduleMetadataCache(const <String>{'preferences'});
  }

  Future<void> _reconcileAcknowledgedChannel(
    EntityRef channel,
    _PendingAcknowledgement pending,
  ) async {
    final accountKey = api.tokens?.accountKey;
    final generation = _sessionLoadGeneration;
    if (accountKey == null || !_sessionIsCurrent(accountKey, generation)) {
      return;
    }
    try {
      final snapshot = await repository.readStates();
      if (!_sessionIsCurrent(accountKey, generation) ||
          !identical(_pendingAcknowledgements[channel], pending)) {
        return;
      }
      final badges = _decodeReadSnapshot(snapshot, dismiss: false);
      if (!identical(_pendingAcknowledgements[channel], pending)) return;
      final reconciled = reconcileAuthoritativeChannelBadge(
        currentUnread: state.unreadCounts,
        currentMentions: state.mentionCounts,
        authoritative: badges,
        channel: channel,
      );
      state = state.copyWith(
        readPositions:
            mergeReadPositions(state.readPositions, badges.positions),
        unreadCounts: reconciled.unread,
        mentionCounts: reconciled.mentions,
      );
      _dismissReadDividerIfCaughtUp(channel);
      _setDegradedWarning(DegradedFeature.readStates, null);
      _scheduleMetadataCache(const <String>{'preferences'});
    } on Object catch (error) {
      if (!_sessionIsCurrent(accountKey, generation) ||
          !identical(_pendingAcknowledgements[channel], pending)) {
        return;
      }
      _setDegradedWarning(
        DegradedFeature.readStates,
        userFacingError(
          error,
          summary:
              'The message was marked as read, but its unread marker could not be refreshed. Use Retry to sync the marker.',
        ),
      );
    }
  }

  void _scheduleAcknowledgementRetry() {
    if (_acknowledgementRetryTimer?.isActive == true ||
        _pendingAcknowledgements.isEmpty) {
      return;
    }
    final attempt = _pendingAcknowledgements.values.fold<int>(
      1,
      (current, pending) => max(current, pending.attempt),
    );
    final seconds = min(30, 1 << min(attempt, 4));
    _acknowledgementRetryTimer = Timer(
      Duration(seconds: seconds),
      () => unawaited(_retryPendingAcknowledgements()),
    );
  }

  Future<void> _retryPendingAcknowledgements() async {
    _acknowledgementRetryTimer?.cancel();
    _acknowledgementRetryTimer = null;
    if (state.phase != SessionPhase.ready) return;
    await Future.wait<void>(
      _pendingAcknowledgements.keys
          .toList(growable: false)
          .map(_drainAcknowledgement),
    );
  }

  void _setTyping(EntityRef channel, EntityRef user) {
    final expiresAt = DateTime.now().add(const Duration(seconds: 10));
    final typing = Map<EntityRef, List<TypingParticipant>>.of(
      state.typingByChannel,
    );
    final current = List<TypingParticipant>.of(
      typing[channel] ?? const <TypingParticipant>[],
    )..removeWhere((participant) => participant.user == user);
    current.add(TypingParticipant(
      user: user,
      name: _displayName(user),
      expiresAt: expiresAt,
    ));
    typing[channel] = List.unmodifiable(current);
    state = state.copyWith(typingByChannel: Map.unmodifiable(typing));
    _scheduleTypingExpiry();
  }

  void _removeTyping(EntityRef channel, EntityRef user) {
    final existing = state.typingByChannel[channel];
    if (existing == null ||
        !existing.any((participant) => participant.user == user)) {
      return;
    }
    final typing = Map<EntityRef, List<TypingParticipant>>.of(
      state.typingByChannel,
    );
    final remaining = existing
        .where((participant) => participant.user != user)
        .toList(growable: false);
    if (remaining.isEmpty) {
      typing.remove(channel);
    } else {
      typing[channel] = remaining;
    }
    state = state.copyWith(typingByChannel: Map.unmodifiable(typing));
    _scheduleTypingExpiry();
  }

  void _scheduleTypingExpiry() {
    _typingExpiryTimer?.cancel();
    DateTime? next;
    for (final participants in state.typingByChannel.values) {
      for (final participant in participants) {
        if (next == null || participant.expiresAt.isBefore(next)) {
          next = participant.expiresAt;
        }
      }
    }
    if (next == null) return;
    final delay = next.difference(DateTime.now());
    _typingExpiryTimer = Timer(
      delay.isNegative ? Duration.zero : delay,
      _expireTyping,
    );
  }

  void _expireTyping() {
    final now = DateTime.now();
    final typing = <EntityRef, List<TypingParticipant>>{};
    for (final entry in state.typingByChannel.entries) {
      final active = entry.value
          .where((participant) => participant.expiresAt.isAfter(now))
          .toList(growable: false);
      if (active.isNotEmpty) typing[entry.key] = active;
    }
    state = state.copyWith(typingByChannel: Map.unmodifiable(typing));
    _scheduleTypingExpiry();
  }

  String _displayName(EntityRef user) {
    if (state.user?.ref == user) return state.user!.name;
    // Typing events fire often, so resolved names are memoized. Authoritative
    // sources (profile updates and navigation refreshes) override stale
    // entries; the fallback scan fills the cache on first sight.
    final known = _displayNameIndex[user];
    if (known != null) return known;
    final profile = state.userProfiles[user];
    if (profile != null) {
      _displayNameIndex[user] = profile.name;
      return profile.name;
    }
    for (final dm in state.dms) {
      for (final recipient in dm.recipients) {
        if (recipient.ref == user) {
          _displayNameIndex[user] = recipient.name;
          return recipient.name;
        }
      }
    }
    for (final messages in state.messageStore.values) {
      for (final message in messages) {
        if (message.authorRef == user && message.author != null) {
          _displayNameIndex[user] = message.author!.name;
          return message.author!.name;
        }
      }
    }
    return user.wire;
  }

  IncomingCall? _incomingCallFrom(Map<String, Object?> data) {
    try {
      final call = EntityRef(
        Snowflake('${data['id']}'),
        Domain('${data['authority_domain']}'),
      );
      final channel = EntityRef(
        Snowflake('${data['channel_id']}'),
        Domain('${data['channel_domain']}'),
      );
      final caller = EntityRef.parse('${data['caller']}');
      if (caller == state.user?.ref || '${data['state']}' == 'ended') {
        return null;
      }
      return IncomingCall(
        call: call,
        channel: channel,
        caller: caller,
        callerName: _displayName(caller),
      );
    } on Object {
      return null;
    }
  }

  bool get _presenceSuppressesNotifications =>
      state.presenceState?.suppressNotifications ??
      (state.presencePreference == PresenceStatus.dnd);

  void _receiveIncomingCall(Map<String, Object?> data) {
    if (_presenceSuppressesNotifications) return;
    final incoming = _incomingCallFrom(data);
    if (incoming == null ||
        _removedGuildChannels.containsKey(incoming.channel)) {
      return;
    }
    final account = api.tokens?.accountKey;
    if (account == null) return;
    state = state.copyWith(incomingCall: incoming);
    unawaited(_showIncomingCall(incoming, account));
  }

  Future<void> _showIncomingCall(IncomingCall incoming, String account) async {
    if (await SystemCallService.showIncomingNative(
          callId: incoming.call.wire,
          callerName: incoming.callerName,
          channelRef: incoming.channel.wire,
          accountKey: account,
        ) ||
        api.tokens?.accountKey != account ||
        state.incomingCall?.call != incoming.call) {
      return;
    }
    await push.show(
      id: stableNotificationId(incoming.call.wire),
      kind: NotificationKind.call,
      title: incoming.callerName,
      body: 'Incoming Kaede call',
      payload: PushCallPayload(
        call: incoming.call,
        channel: incoming.channel,
        callerName: incoming.callerName,
      ).encode(),
    );
  }

  Future<void> _notifyRelationshipEvent(
      EntityRef target, Map<String, Object?> detail) async {
    if (_presenceSuppressesNotifications ||
        state.notificationSettings['relationships'] == false) {
      return;
    }
    final type = '${detail['type'] ?? ''}';
    if (!{'pending_in', 'friend'}.contains(type)) return;
    final user = detail['user'];
    final name = user is Map
        ? '${user['display_name'] ?? user['username'] ?? 'Someone'}'
        : 'Someone';
    try {
      await push.show(
        id: stableNotificationId('relationship:${target.wire}:$type'),
        kind: NotificationKind.relationship,
        payload: const PushDestination.friends().encode(
            account: api.tokens?.accountKey,
            event: 'relationship:${target.wire}:$type'),
        title: type == 'pending_in'
            ? 'New friend request'
            : 'Friend request accepted',
        body: !notificationPreviewsEnabled(state.notificationSettings)
            ? L10n.current.friends_push_open
            : type == 'pending_in'
                ? '$name sent you a friend request.'
                : 'You and $name are now friends.',
      );
      _setPushLocalDisplayWarning(null);
    } on Object catch (error) {
      _setPushLocalDisplayWarning(userFacingError(
        error,
        summary:
            'A friend notification could not be shown. Open Friends to view the update.',
      ));
    }
  }

  Future<void> _notifyModerationEvent(Map<String, Object?> data) async {
    if (_presenceSuppressesNotifications) return;
    final timedOut =
        data['timeout_indefinite'] == true || data['timeout_until'] != null;
    await push.show(
      id: stableNotificationId(
          'moderation:${state.selectedGuild?.wire}:${DateTime.now().millisecondsSinceEpoch ~/ 60000}'),
      kind: NotificationKind.moderation,
      title: timedOut ? 'Messaging restricted' : 'Guild membership updated',
      body: timedOut
          ? 'Your guild timeout or restrictions changed. Open Kaede for details.'
          : 'Your guild roles or membership changed.',
    );
  }

  @visibleForTesting
  void applyCallUpdate(
    Map<String, Object?> data, {
    bool active = false,
    bool ended = false,
  }) {
    final EntityRef call;
    try {
      call = EntityRef(
        Snowflake('${data['id']}'),
        Domain('${data['authority_domain']}'),
      );
    } on Object {
      return;
    }
    // Calls started or joined in the app can end without a system answer.
    // VoiceSession checks the full call reference before leaving its room.
    if (ended || (!active && _acceptedLocalCall == call)) {
      if (_acceptedLocalCall == call) _acceptedLocalCall = null;
      if (state.pendingCallJoin?.call == call) clearPendingCallJoin();
      unawaited(leaveNativeCall?.call(call));
    }
    final callId = call.wire;
    final incoming = state.incomingCall;
    if (incoming?.call.wire == callId) {
      state = state.copyWith(clearIncomingCall: true);
    }
    // Answering clears incomingCall; terminal events must still release the
    // native connection and any notification created by the background isolate.
    unawaited(push.dismissCall(callId, account: api.tokens?.accountKey));
    unawaited(active ? systemCalls.setActive(callId) : systemCalls.end(callId));
  }

  Future<void> answerIncomingCall() async {
    final incoming = state.incomingCall;
    if (incoming != null) await _answerCall(incoming);
  }

  Future<void> _answerCall(IncomingCall incoming) async {
    final account = api.tokens?.accountKey;
    final generation = _sessionLoadGeneration;
    if (account == null ||
        !_sessionReadyIsCurrent(account, generation) ||
        _acceptedLocalCall == incoming.call) {
      return;
    }
    _acceptedLocalCall = incoming.call;
    // Dismissing a local alert must not prevent the server from accepting the call.
    push
        .dismissCall(incoming.call.wire, account: api.tokens?.accountKey)
        .ignore();
    try {
      await repository.callAction(incoming.call, 'accept');
      if (!_sessionIsCurrent(account, generation) ||
          _acceptedLocalCall != incoming.call) {
        return;
      }
      state = state.copyWith(
        clearIncomingCall: state.incomingCall?.call == incoming.call,
        pendingCallJoin: incoming,
        callUnavailable: false,
        clearError: true,
      );
      await systemCalls.setActive(incoming.call.wire);
    } on Object catch (error) {
      if (!_sessionIsCurrent(account, generation) ||
          _acceptedLocalCall != incoming.call) {
        return;
      }
      _acceptedLocalCall = null;
      await systemCalls.end(incoming.call.wire);
      if (!_sessionIsCurrent(account, generation)) return;
      final unavailable = error is KaedeException &&
          (error.code == 'CALL_INVALID_TRANSITION' ||
              error.code == 'CALL_NOT_FOUND' ||
              (error.code == 'CALL_REJECTED' &&
                  (error.status == 404 || error.status == 409)));
      state = state.copyWith(
        clearIncomingCall: state.incomingCall?.call == incoming.call,
        callUnavailable: unavailable,
        error: unavailable
            ? null
            : userFacingError(error, summary: 'Could not answer the call.'),
      );
    }
  }

  Future<void> declineIncomingCall() async {
    final incoming = state.incomingCall;
    if (incoming == null) return;
    await push.dismissCall(incoming.call.wire, account: api.tokens?.accountKey);
    state = state.copyWith(clearIncomingCall: true);
    await systemCalls.end(incoming.call.wire);
    try {
      await repository.callAction(incoming.call, 'decline');
    } on Object catch (error) {
      state = state.copyWith(
        error: userFacingError(error, summary: 'Could not decline the call.'),
      );
    }
  }

  Future<void> _startSystemCalls(String account, int generation) =>
      systemCalls.start(account, (event) async {
        if (!_sessionIsCurrent(account, generation)) return false;
        if (event.action == SystemCallAction.answer &&
            state.phase != SessionPhase.ready) {
          return false;
        }
        await _onSystemCallAction(event);
        return true;
      });

  Future<void> _onSystemCallAction(SystemCallEvent event) async {
    final account = api.tokens?.accountKey;
    final generation = _sessionLoadGeneration;
    if (account == null || !_sessionIsCurrent(account, generation)) return;
    try {
      final call = EntityRef.parse(event.callId);
      var incoming = state.incomingCall;
      if (incoming?.call != call) {
        final channel = event.channelRef;
        incoming = channel == null
            ? null
            : IncomingCall(
                call: call,
                channel: EntityRef.parse(channel),
                caller: call,
                callerName: event.callerName ?? 'Kaede caller',
              );
      }
      switch (event.action) {
        case SystemCallAction.incoming:
          if (incoming != null && !_presenceSuppressesNotifications) {
            state = state.copyWith(incomingCall: incoming);
          }
        case SystemCallAction.answer:
          if (incoming != null) await _answerCall(incoming);
        case SystemCallAction.decline:
        case SystemCallAction.ended:
          final connected = event.action == SystemCallAction.ended;
          if (_acceptedLocalCall == call) _acceptedLocalCall = null;
          state = state.copyWith(
              clearIncomingCall: state.incomingCall?.call == call,
              clearPendingCallJoin: state.pendingCallJoin?.call == call);
          await push.dismissCall(event.callId, account: api.tokens?.accountKey);
          await systemCalls.end(event.callId);
          if (connected) await leaveNativeCall?.call(call);
          if (_sessionIsCurrent(account, generation)) {
            await repository.callAction(call, connected ? 'leave' : 'decline');
          }
      }
    } on Object catch (error) {
      if (!_sessionIsCurrent(account, generation)) return;
      state = state.copyWith(
          error: userFacingError(error, summary: 'Could not update the call.'));
    }
  }

  Future<void> _clearSystemCalls() async {
    final ringing = state.incomingCall?.call;
    final active = _acceptedLocalCall;
    _acceptedLocalCall = null;
    await systemCalls.reset();
    if (ringing != null) {
      await push.dismissCall(ringing.wire, account: api.tokens?.accountKey);
    }
    if (active != null) await leaveNativeCall?.call(active);
  }

  void dismissCallUnavailable() =>
      state = state.copyWith(callUnavailable: false);

  void clearPendingCallJoin() =>
      state = state.copyWith(clearPendingCallJoin: true);

  Future<void> _revokeChannelAccess(Map<String, Object?> data) async {
    final tokens = api.tokens;
    final id = '${data['channel_id'] ?? ''}';
    final domain = '${data['channel_domain'] ?? ''}';
    if (tokens == null || id.isEmpty || domain.isEmpty) return;
    final ref = EntityRef(Snowflake(id), Domain(domain));
    final generation = _sessionLoadGeneration;
    final accountKey = tokens.accountKey;
    final revokedAttachments = <EntityRef>{
      for (final message in state.messageStore[ref] ?? const <KaedeMessage>[])
        for (final attachment in message.attachments) attachment.ref,
    };
    await _queueCacheWrite(() async {
      if (!_cacheSessionIsCurrent(accountKey, generation)) return;
      await database.clearSnapshots(accountKey, 'messages:${ref.wire}');
      await database.removeSnapshot(accountKey, 'drafts', ref.wire);
    });
    await _purgeDownloadedAttachments(revokedAttachments);
    _messageRequestGenerations[ref] =
        (_messageRequestGenerations[ref] ?? 0) + 1;
    final store = Map<EntityRef, List<KaedeMessage>>.of(state.messageStore)
      ..remove(ref);
    final unread = Map<EntityRef, int>.of(state.unreadCounts)..remove(ref);
    final mentions = Map<EntityRef, int>.of(state.mentionCounts)..remove(ref);
    final typing = Map<EntityRef, List<TypingParticipant>>.of(
      state.typingByChannel,
    )..remove(ref);
    final drafts = Map<EntityRef, String>.of(state.drafts)..remove(ref);
    final threads = state.threads
        .where((thread) => thread.ref != ref)
        .toList(growable: false);
    if (state.selectedChannel == ref) {
      state = state.copyWith(
        clearChannel: true,
        threads: List.unmodifiable(threads),
        messageStore: store,
        unreadCounts: unread,
        mentionCounts: mentions,
        typingByChannel: typing,
        drafts: drafts,
        error: 'Access to this channel was revoked.',
      );
    } else {
      state = state.copyWith(
        threads: List.unmodifiable(threads),
        messageStore: store,
        unreadCounts: unread,
        mentionCounts: mentions,
        typingByChannel: typing,
        drafts: drafts,
      );
    }
    _scheduleNavigationRefresh();
    _scheduleMetadataCache(const <String>{'preferences'});
  }

  KaedeGuild? _guildForChannel(EntityRef channelRef) {
    for (final candidate in state.guilds) {
      if (candidate.channels.any((channel) => channel.ref == channelRef)) {
        return candidate;
      }
    }
    final thread = state.threads
        .where((candidate) => candidate.ref == channelRef)
        .firstOrNull;
    if (thread?.guildRef case final guildRef?) {
      return state.guilds
          .where((candidate) => candidate.ref == guildRef)
          .firstOrNull;
    }
    return null;
  }

  bool _messageEffectivelyMentionsCurrentUser(
    KaedeMessage message, {
    KaedeGuild? resolvedGuild,
  }) {
    final self = state.user;
    if (self == null) return false;
    final isDm = state.dms.any((channel) => channel.ref == message.channelRef);
    final guild =
        isDm ? null : (resolvedGuild ?? _guildForChannel(message.channelRef));
    final guildSettings =
        guild == null ? null : state.guildNotificationSettingsFor(guild.ref);
    final selfMember = guild == null
        ? null
        : state.guildMembers[guild.ref]
            ?.where((member) => member.user.ref == self.ref)
            .firstOrNull;
    return isEffectiveMention(
      message: message,
      currentUser: self.ref,
      guildSettings: guildSettings,
      memberRoleIds: selfMember?.roleIds,
    );
  }

  Future<void> _notifyFor(KaedeMessage message,
      {bool checkpoint = false}) async {
    if (state.isMessageBlocked(message)) return;
    final self = state.user;
    if (self == null) return;

    final isDm = state.dms.any((channel) => channel.ref == message.channelRef);
    final thread = isDm
        ? null
        : state.threads
            .where((candidate) => candidate.ref == message.channelRef)
            .firstOrNull;
    final guild = isDm ? null : _guildForChannel(message.channelRef);
    final guildSettings =
        guild == null ? null : state.guildNotificationSettingsFor(guild.ref);
    final threadLevel = thread?.member?.notificationLevel;
    final hasThreadOverride = threadLevel != null && threadLevel != 'inherit';
    final resolvedGuildLevel =
        hasThreadOverride ? threadLevel : guildSettings?.level;
    final effectiveLevel =
        guild == null ? 'none' : (resolvedGuildLevel ?? 'mentions');
    final mentioned = _messageEffectivelyMentionsCurrentUser(
      message,
      resolvedGuild: guild,
    );
    final decision = decideLocalMessageNotification(
      authoredByCurrentUser: message.authorRef == self.ref,
      doNotDisturb: _presenceSuppressesNotifications,
      conversationIsVisible: _isChannelVisible(message.channelRef),
      isDirectMessage: isDm,
      mentionsCurrentUser: mentioned,
      directMessagesEnabled:
          state.notificationSettings['direct_messages'] ?? true,
      mentionsEnabled: state.notificationSettings['mentions'] ?? true,
      guildNotificationLevel: effectiveLevel,
      guildMuted: guildSettings?.isMuted() ?? false,
      guildMobilePushEnabled: guildSettings?.mobilePush ?? true,
      messageFlags: message.flags,
    );
    final kind = switch (decision) {
      LocalMessageNotificationDecision.none => null,
      LocalMessageNotificationDecision.directMessage =>
        NotificationKind.directMessage,
      LocalMessageNotificationDecision.mention => NotificationKind.mention,
      LocalMessageNotificationDecision.guildMessage =>
        NotificationKind.guildMessage,
    };
    if (kind == null) return;
    final showPreview = notificationPreviewsEnabled(state.notificationSettings);
    final privateBody = switch (kind) {
      NotificationKind.directMessage => 'New direct message',
      NotificationKind.mention => 'You were mentioned',
      NotificationKind.guildMessage => 'New guild message',
      _ => 'Open Kaede to view this update.',
    };
    try {
      await push.show(
        id: stableNotificationId(message.ref.wire),
        kind: kind,
        title: showPreview
            ? message.author?.name ?? message.authorRef.wire
            : 'Kaede Chat',
        body: checkpoint
            ? 'New message'
            : showPreview
                ? (message.content?.trim().isNotEmpty == true
                    ? message.content!.trim()
                    : 'Sent an attachment')
                : privateBody,
        payload: PushDestination(
          channel: message.channelRef,
          message: message.ref,
        ).encode(account: api.tokens?.accountKey),
        senderName:
            showPreview ? message.author?.name ?? message.authorRef.wire : null,
        senderRef: showPreview ? message.authorRef : null,
        senderAvatarUri: showPreview
            ? publicAssetUri(
                message.authorRef.domain,
                message.author?.avatarHash,
                variant: 'thumbnail_128',
              )
            : null,
        sentAt: message.createdAt,
      );
      _setPushLocalDisplayWarning(null);
    } on Object catch (error) {
      _setPushLocalDisplayWarning(userFacingError(
        error,
        summary:
            'A notification could not be shown. Messages are still available in Kaede.',
      ));
    }
  }

  bool _pushRequestIsCurrent(
          String? accountKey, int generation, int preferenceGeneration) =>
      !_pushSessionClosing &&
      accountKey != null &&
      preferenceGeneration == _pushPreferenceGeneration &&
      _sessionIsCurrent(accountKey, generation);

  Future<bool> _registerPushDevice({
    String? token,
    bool surfaceErrors = false,
    bool requireStoredOptIn = true,
  }) async {
    final home = api.tokens?.instance;
    final accountKey = api.tokens?.accountKey;
    final generation = _sessionLoadGeneration;
    final preferenceGeneration = _pushPreferenceGeneration;
    bool current() =>
        _pushRequestIsCurrent(accountKey, generation, preferenceGeneration);
    if (accountKey == null || home == null || !current()) {
      return false;
    }
    if (requireStoredOptIn && !await api.pushOptedIn()) return false;
    var step = 'provider_token';
    try {
      final resolvedToken = token ?? await push.pushToken();
      if (!current()) return false;
      if (resolvedToken == null || resolvedToken.isEmpty) {
        _setPushRegistrationWarning(
          push.remoteDeliveryAvailable
              ? 'Background notifications are enabled, but this device did not provide a push token. Check notification permissions and the device push service, then retry.'
              : 'This build is not configured for closed-app notifications. Foreground alerts still work.',
        );
        return false;
      }
      final needsVoip = Platform.isIOS && _pushTransport != 'direct_fcm';
      final voipToken = needsVoip ? await push.voipToken() : null;
      var voipReady = !needsVoip;
      if (!current()) return false;
      return await _pushRegistration.run(
        session: (accountKey, generation),
        token: needsVoip ? '$resolvedToken:${voipToken ?? ""}' : resolvedToken,
        fullyRegistered: () => voipReady,
        force: surfaceErrors,
        register: () async {
          if (requireStoredOptIn && !await api.pushOptedIn()) return false;
          if (!current()) return false;
          step = 'installation_storage';
          final installationId = await api.installationId();
          if (!current()) return false;
          final platform = Platform.isIOS ? 'ios' : 'android';
          final deviceName = Platform.operatingSystemVersion.length <= 100
              ? Platform.operatingSystemVersion
              : Platform.operatingSystemVersion.substring(0, 100);
          late final Map<String, Object?> response;
          String? callSetupWarning;
          if (_pushTransport == 'direct_fcm') {
            step = 'direct_registration';
            response = await repository.registerPushDevice(
              installationId: installationId,
              token: resolvedToken,
              platform: platform,
              deviceName: deviceName,
            );
          } else {
            step = 'relay_storage';
            final previousRelayState = await api.relayPushState();
            if (!current()) return false;
            Future<void> persistRelay(RelayPushState relay) {
              Future<void> write() async {
                if (!current()) return;
                step = 'relay_storage';
                await api.saveRelayPushState(relay);
                if (!current()) return;
                step = 'native_relay_storage';
                await push.setNativeRelayState(
                    state: relay,
                    installationId: installationId,
                    accountKey: accountKey);
              }

              return _relayStateWrite = write();
            }

            _enrolledRelay = previousRelayState;
            final routeId = _randomPushToken();
            final wakeSecret = _randomPushToken();
            final managementSecret = _randomPushToken();
            step = 'home_enrollment';
            final enrollment = await repository.beginRelayPushEnrollment(
              installationId: installationId,
              platform: platform,
              routeId: routeId,
              appId: _pushApplicationId,
            );
            step = 'relay_validation';
            final relayUrl = Uri.parse('${enrollment['relay_url'] ?? ''}');
            final relayOrigin = '${enrollment['relay_origin'] ?? ''}';
            final pinnedUrl = Uri.parse(_pinnedPushRelayUrl);
            if (relayUrl.scheme != 'https' ||
                relayUrl.host != pinnedUrl.host ||
                relayUrl.port != pinnedUrl.port ||
                relayUrl.path != pinnedUrl.path ||
                relayOrigin != _pinnedPushRelayOrigin) {
              throw const KaedeException(
                code: 'PUSH_RELAY_INVALID',
                message:
                    'Your home offered a notification relay that this app does not trust.',
                status: 502,
              );
            }
            final grant = Map<String, Object?>.from(
              enrollment['grant']! as Map,
            );
            if (!current()) return false;
            step = 'relay_subscription';
            final subscription = await repository.createRelayPushSubscription(
              relayUrl: relayUrl,
              grant: grant,
              providerToken: resolvedToken,
              managementSecret: managementSecret,
            );
            var relayState = RelayPushState(
              home: home,
              relayUrl: relayUrl,
              relayOrigin: Domain(relayOrigin),
              subscriptionId: '${subscription['subscription_id']}',
              routeId: routeId,
              wakeSecret: wakeSecret,
              managementSecret: managementSecret,
            );
            if (!current()) {
              await _revokePushRoutes(relayState);
              return false;
            }
            step = 'home_registration';
            final receipt = Map<String, Object?>.from(
              subscription['receipt']! as Map,
            );
            try {
              response = await repository.completeRelayPushEnrollment(
                installationId: installationId,
                platform: platform,
                routeId: routeId,
                wakeSecret: wakeSecret,
                receipt: receipt,
                deviceName: deviceName,
              );
            } on Object {
              await _revokePushRoutes(relayState);
              rethrow;
            }
            if (!current()) {
              await _revokePushRoutes(relayState);
              return false;
            }
            if (previousRelayState != null &&
                previousRelayState.home == home &&
                previousRelayState.relayUrl == relayUrl) {
              relayState = RelayPushState.fromJson({
                ...relayState.toJson(),
                for (final entry in previousRelayState.toJson().entries)
                  if (entry.key.startsWith('voip_')) entry.key: entry.value,
              });
            }
            _enrolledRelay = relayState;
            if (Platform.isIOS) {
              // Keep the ordinary notification route usable during call setup.
              await persistRelay(relayState);
              if (!current()) return false;
              try {
                step = 'apple_call_token';
                if (!current()) return false;
                if (voipToken != null && voipToken.isNotEmpty) {
                  final voipRouteId = _randomPushToken();
                  final voipWakeSecret = _randomPushToken();
                  final voipManagementSecret = _randomPushToken();
                  step = 'call_home_enrollment';
                  final voipEnrollment =
                      await repository.beginRelayPushEnrollment(
                    installationId: installationId,
                    platform: platform,
                    routeId: voipRouteId,
                    appId: _pushApplicationId,
                    provider: 'apns_voip',
                  );
                  step = 'call_relay_validation';
                  final voipRelayUrl = Uri.parse(
                    '${voipEnrollment['relay_url'] ?? ''}',
                  );
                  if (voipRelayUrl != relayUrl ||
                      '${voipEnrollment['relay_origin'] ?? ''}' !=
                          relayOrigin) {
                    throw const KaedeException(
                      code: 'PUSH_RELAY_INVALID',
                      message: 'Your home offered an untrusted call relay.',
                      status: 502,
                    );
                  }
                  if (!current()) return false;
                  step = 'call_relay_subscription';
                  final voipSubscription =
                      await repository.createRelayPushSubscription(
                    relayUrl: relayUrl,
                    grant: Map<String, Object?>.from(
                      voipEnrollment['grant']! as Map,
                    ),
                    providerToken: voipToken,
                    managementSecret: voipManagementSecret,
                    provider: 'apns_voip',
                  );
                  final voipState = RelayPushState(
                    home: home,
                    relayUrl: relayUrl,
                    relayOrigin: Domain(relayOrigin),
                    subscriptionId: relayState.subscriptionId,
                    routeId: relayState.routeId,
                    wakeSecret: relayState.wakeSecret,
                    managementSecret: relayState.managementSecret,
                    voipSubscriptionId:
                        '${voipSubscription['subscription_id']}',
                    voipRouteId: voipRouteId,
                    voipWakeSecret: voipWakeSecret,
                    voipManagementSecret: voipManagementSecret,
                  );
                  if (!current()) {
                    await _revokePushRoutes(voipState);
                    return false;
                  }
                  step = 'call_home_registration';
                  try {
                    await repository.completeRelayPushEnrollment(
                      installationId: installationId,
                      platform: platform,
                      routeId: voipRouteId,
                      wakeSecret: voipWakeSecret,
                      receipt: Map<String, Object?>.from(
                        voipSubscription['receipt']! as Map,
                      ),
                      deviceName: deviceName,
                      provider: 'apns_voip',
                    );
                  } on Object {
                    // The primary route remains valid when call enrollment fails.
                    try {
                      await repository.revokeRelayPushSubscriptionById(
                        voipState,
                        voipState.voipSubscriptionId!,
                        voipManagementSecret,
                      );
                    } on Object {
                      // The remote subscription also expires.
                    }
                    rethrow;
                  }
                  if (!current()) {
                    await _revokePushRoutes(voipState);
                    return false;
                  }
                  relayState = voipState;
                  _enrolledRelay = voipState;
                  voipReady = true;
                }
              } on Object catch (error) {
                _pushRegistration.recordFailure(error);
                pushSetupDiagnostics = pushFailureDiagnostics(step, error);
                DebugLog.instance.record(
                  DebugEvent.pushRegistrationFailed,
                  step: step,
                  error: error,
                );
                callSetupWarning = userFacingError(
                  error,
                  summary:
                      'Call alerts could not be set up. Ordinary notifications are ready. Retry notification setup to enable incoming-call alerts.',
                );
              }
            }
            if (!current()) return false;
            await persistRelay(relayState);
            if (previousRelayState != null &&
                previousRelayState.subscriptionId !=
                    '${subscription['subscription_id']}') {
              await _revokePushRoutes(previousRelayState,
                  includeVoip: previousRelayState.voipSubscriptionId !=
                      relayState.voipSubscriptionId);
            }
          }
          if (current()) {
            _pushDeviceId = '${response['id']}';
            _setPushRegistrationWarning(
              callSetupWarning ??
                  (voipReady
                      ? null
                      : 'Message notifications are ready, but this iPhone did not provide a call token. Restart Kaede to retry incoming-call setup.'),
            );
            return true;
          }
          return false;
        },
      );
    } on KaedeException catch (error) {
      if (!current()) return false;
      if (surfaceErrors) {
        pushSetupDiagnostics = pushFailureDiagnostics(step, error);
        DebugLog.instance.record(
          DebugEvent.pushRegistrationFailed,
          step: step,
          error: error,
        );
        rethrow;
      }
      _setPushRegistrationWarning(
        userFacingError(
          error,
          summary:
              'Background notifications could not be registered. In-app messaging still works.',
        ),
      );
    } on Object catch (error) {
      if (!current()) return false;
      if (surfaceErrors) {
        pushSetupDiagnostics = pushFailureDiagnostics(step, error);
        DebugLog.instance.record(
          DebugEvent.pushRegistrationFailed,
          step: step,
          error: error,
        );
        rethrow;
      }
      _setPushRegistrationWarning(
        userFacingError(
          error,
          summary:
              'Background notifications could not be registered. In-app messaging still works.',
        ),
      );
    }
    return false;
  }

  Future<void> _activateNotifications() {
    if (_notificationActivation case final pending?) return pending;
    final pending = _requestNotificationDelivery();
    _notificationActivation = pending;
    pending.whenComplete(() {
      if (identical(_notificationActivation, pending)) {
        _notificationActivation = null;
      }
    });
    return pending;
  }

  Future<bool> shouldOfferPushNotifications() async {
    final accountKey = api.tokens?.accountKey;
    final generation = _sessionLoadGeneration;
    if (accountKey == null) return false;
    // Finish restoring an existing opt-in before offering onboarding.
    await _activateNotifications();
    final choice = await api.pushOptInChoice();
    return _sessionReadyIsCurrent(accountKey, generation) && choice == null;
  }

  Future<void> _requestNotificationDelivery() async {
    final accountKey = api.tokens?.accountKey;
    final generation = _sessionLoadGeneration;
    final preferenceGeneration = _pushPreferenceGeneration;
    bool current() =>
        _pushRequestIsCurrent(accountKey, generation, preferenceGeneration);
    if (!current()) return;
    try {
      final choice = await api.pushOptInChoice();
      if (!current() || choice == false) return;
      if (choice == null) {
        // Relay transport introduced an explicit local preference after older
        // builds had already registered devices. Migrate only an installation
        // that the authenticated home confirms was previously registered;
        // this preserves an existing choice without prompting or silently
        // enrolling a new installation.
        final installationId = await api.installationId();
        final devices = await repository.pushDevices();
        final previouslyRegistered =
            hasRegisteredPushInstallation(devices, installationId);
        if (!previouslyRegistered || !await push.permissionGranted()) return;
        if (!current()) return;
        final migrated = await _registerPushDevice(
          requireStoredOptIn: false,
        );
        if (migrated && current()) await api.savePushOptIn(true);
        return;
      }
      if (!await push.permissionGranted()) {
        _setPushRegistrationWarning(
          'System notifications are turned off. Enable them in your device settings to receive alerts.',
        );
        return;
      }
      if (current()) await _registerPushDevice();
    } on Object catch (error) {
      _setPushRegistrationWarning(userFacingError(
        error,
        summary:
            'Notification delivery could not be started. Login and messaging still work.',
      ));
    }
  }

  Future<void> _refreshReadBadges() async {
    final accountKey = api.tokens?.accountKey;
    final generation = _sessionLoadGeneration;
    if (accountKey == null || !_sessionIsCurrent(accountKey, generation)) {
      return;
    }
    try {
      final snapshot = await repository.readStates();
      if (!_sessionIsCurrent(accountKey, generation)) return;
      final badges = _decodeReadSnapshot(snapshot);
      final unread = Map<EntityRef, int>.of(badges.unread);
      final mentions = Map<EntityRef, int>.of(badges.mentions);
      unread.removeWhere(
        (channel, _) => _removedGuildChannels.containsKey(channel),
      );
      mentions.removeWhere(
        (channel, _) => _removedGuildChannels.containsKey(channel),
      );
      for (final entry in _pendingAcknowledgements.entries) {
        final pending = entry.value;
        if (pending.restored) {
          if (pending.unread > 0) {
            unread[entry.key] = max(
              max(unread[entry.key] ?? 0, state.unreadCounts[entry.key] ?? 0),
              pending.unread,
            );
          }
          if (pending.mentions > 0) {
            mentions[entry.key] = max(
              max(
                mentions[entry.key] ?? 0,
                state.mentionCounts[entry.key] ?? 0,
              ),
              pending.mentions,
            );
          }
        }
      }
      state = state.copyWith(
        readPositions:
            mergeReadPositions(state.readPositions, badges.positions),
        unreadCounts: Map.unmodifiable(unread),
        mentionCounts: Map.unmodifiable(mentions),
      );
      _setDegradedWarning(DegradedFeature.readStates, null);
      _scheduleMetadataCache(const <String>{'preferences'});
    } on Object catch (error) {
      _setDegradedWarning(
        DegradedFeature.readStates,
        userFacingError(
          error,
          summary:
              'Unread markers could not be refreshed. Existing counts may be incomplete.',
        ),
      );
    }
  }

  String? pushSetupDiagnostics;

  /// Requests notification permission as a direct result of a user action and
  /// registers this installation only after consent is granted.
  Future<bool> enablePushNotifications() async {
    final accountKey = api.tokens?.accountKey;
    final generation = _sessionLoadGeneration;
    final preferenceGeneration = _pushPreferenceGeneration;
    bool current() =>
        _pushRequestIsCurrent(accountKey, generation, preferenceGeneration);
    if (!current()) return false;
    pushSetupDiagnostics = null;
    DebugLog.instance.record(DebugEvent.pushRegistrationStarted);
    var step = 'permission';
    try {
      if (!await push.requestPermission()) {
        pushSetupDiagnostics =
            pushFailureDiagnostics(step, 'PERMISSION_DENIED');
        _setPushRegistrationWarning(
          'System notifications are turned off. Allow them in system settings, then retry.',
        );
        return false;
      }
      step = 'provider_initialization';
      if (!push.remoteDeliveryAvailable) {
        _setPushRegistrationWarning(
          'This build is not configured for closed-app notifications. Foreground alerts still work.',
        );
        throw const KaedeException(
          code: 'PUSH_PROVIDER_UNAVAILABLE',
          message:
              'This community build has no compatible background notification provider.',
          status: 503,
        );
      }
      step = 'provider_token';
      final token = await push.pushToken();
      if (token == null || token.isEmpty) {
        _setPushRegistrationWarning(
          'The device did not provide a notification token. Check notification permissions and its push service, then retry.',
        );
        throw const KaedeException(
          code: 'PUSH_TOKEN_UNAVAILABLE',
          message:
              'The device did not provide a notification token. Check notification permissions and its push service, then retry.',
          status: 503,
        );
      }
      if (!current()) return false;
      step = 'registration';
      final registered = await _registerPushDevice(
        token: token,
        surfaceErrors: true,
        requireStoredOptIn: false,
      );
      if (!current()) return false;
      if (registered) {
        step = 'save_preference';
        await api.savePushOptIn(true);
        DebugLog.instance.record(DebugEvent.pushRegistrationReady);
      } else {
        pushSetupDiagnostics ??=
            pushFailureDiagnostics(step, 'PUSH_REGISTRATION_INCOMPLETE');
      }
      return registered;
    } on Object catch (error) {
      pushSetupDiagnostics ??= pushFailureDiagnostics(step, error);
      DebugLog.instance
          .record(DebugEvent.pushRegistrationFailed, step: step, error: error);
      _setPushRegistrationWarning(userFacingError(
        error,
        summary: 'Background notifications could not be enabled.',
      ));
      rethrow;
    }
  }

  Future<void> disablePushNotifications() async {
    _pushPreferenceGeneration++;
    await api.savePushOptIn(false);
    await _clearPushRegistration();
    _setPushRegistrationWarning(null);
  }

  Future<void> _revokePushRoutes(RelayPushState relay,
      {bool includeVoip = true}) async {
    try {
      await Future.wait([
        repository.revokeRelayPushSubscription(relay),
        if (includeVoip &&
            relay.voipSubscriptionId != null &&
            relay.voipManagementSecret != null)
          repository.revokeRelayPushSubscriptionById(
              relay, relay.voipSubscriptionId!, relay.voipManagementSecret!),
      ]);
    } on Object {
      // Each subscription also has an expiry if the relay is unreachable.
    }
  }

  Future<void> _clearPushRegistration() async {
    final drained = _pushRegistration.invalidate();
    if (_pushSessionClosing) {
      // The generation guard cancels network enrollments. Let any local
      // secure-storage or App Group write finish before removing its result.
      unawaited(drained);
      try {
        await _relayStateWrite;
      } on Object {
        // Clear both stores even when only one write completed.
      }
    } else {
      await drained;
    }
    _relayStateWrite = null;
    final deviceId = _pushDeviceId;
    final expiredRelay = api.takeExpiredRelay();
    var relayState = _enrolledRelay ?? expiredRelay;
    _pushDeviceId = null;
    _enrolledRelay = null;
    try {
      relayState ??= await api.relayPushState();
    } on Object {
      // A damaged vault must not prevent removal of the native copy.
    }
    try {
      await api.clearRelayPushState();
    } on Object {
      if (!_pushSessionClosing) rethrow;
      // SessionVault.clear retries both stores when the login is removed.
    } finally {
      if (relayState != null) {
        final revoked = _revokePushRoutes(relayState);
        if (_pushSessionClosing) {
          unawaited(revoked);
        } else {
          await revoked;
        }
      }
      if (api.tokens != null) {
        try {
          if (!_pushSessionClosing ||
              deviceId != null ||
              relayState != null ||
              await api.pushOptedIn()) {
            await repository
                .unregisterPushDevice(deviceId ?? await api.installationId())
                .timeout(const Duration(seconds: 5));
          }
        } on Object {
          // The server also fences delivery when this session is revoked.
        }
      }
    }
  }

  String _message(Object error) => userFacingError(error);

  bool _isOffline(Object error) => error is KaedeException && error.status == 0;

  void _setChannelMessages(EntityRef channel, List<KaedeMessage> messages) {
    final store = Map<EntityRef, List<KaedeMessage>>.of(state.messageStore);
    store[channel] = List<KaedeMessage>.unmodifiable(messages
        .where((message) =>
            message.deletedAt != null ||
            !contentSafety.deletedMessages.contains(message.ref.wire))
        .map(contentSafety.protect));
    state = state.copyWith(messageStore: Map.unmodifiable(store));
  }

  void _reconcileChannelHistoryAccess(
    KaedeChannel? previous,
    KaedeChannel current,
  ) {
    if (previous == null) return;
    final couldRead = canReadRetainedChannelHistory(previous);
    final canRead = canReadRetainedChannelHistory(current);
    if (couldRead && !canRead) {
      unawaited(_purgeRetainedChannelHistory(current.ref));
    } else if (!couldRead && canRead && state.selectedChannel == current.ref) {
      unawaited(loadMessages());
    }
  }

  Future<void> _purgeRetainedChannelHistory(EntityRef channel) async {
    final attachments = <EntityRef>{
      for (final message
          in state.messageStore[channel] ?? const <KaedeMessage>[])
        for (final attachment in message.attachments) attachment.ref,
    };
    _messageRequestGenerations[channel] =
        (_messageRequestGenerations[channel] ?? 0) + 1;
    _proxyRetries.remove(channel);
    _dirtyMessageRows.remove(channel);
    _pendingAcknowledgements.remove(channel);
    _pendingIncomingMessages.remove(channel);
    final store = Map<EntityRef, List<KaedeMessage>>.of(state.messageStore)
      ..remove(channel);
    final older = Set<EntityRef>.of(state.channelsWithOlderMessages)
      ..remove(channel);
    final loading = Set<EntityRef>.of(state.loadingChannels)..remove(channel);
    state = state.copyWith(
      messageStore: Map.unmodifiable(store),
      channelsWithOlderMessages: Set.unmodifiable(older),
      channelsWithNewerMessages: Set.unmodifiable(
          state.channelsWithNewerMessages.where((ref) => ref != channel)),
      channelsWithHistoryErrors: Set.unmodifiable(
          state.channelsWithHistoryErrors.where((ref) => ref != channel)),
      loadingChannels: Set.unmodifiable(loading),
      clearMessageJump: state.selectedChannel == channel,
    );
    final tokens = api.tokens;
    if (tokens == null) return;
    final accountKey = tokens.accountKey;
    final generation = _sessionLoadGeneration;
    final cleared = _queueCacheWrite(() async {
      if (!_cacheSessionIsCurrent(accountKey, generation)) return;
      await database.clearSnapshots(
        accountKey,
        'messages:${channel.wire}',
      );
    });
    if (attachments.isNotEmpty) {
      unawaited(_purgeDownloadedAttachments(attachments));
    }
    await cleared;
  }

  void _setChannelLoading(EntityRef channel, bool loading) {
    final channels = Set<EntityRef>.of(state.loadingChannels);
    if (loading) {
      channels.add(channel);
    } else {
      channels.remove(channel);
    }
    state = state.copyWith(loadingChannels: Set.unmodifiable(channels));
  }

  Future<void> _flushOutbox() async {
    if (_flushingOutbox) return;
    final tokens = api.tokens;
    if (tokens == null) return;
    final generation = _sessionLoadGeneration;
    _flushingOutbox = true;
    try {
      for (final item in await database.dueOutbox(tokens.accountKey)) {
        if (!_sessionIsCurrent(tokens.accountKey, generation)) return;
        try {
          await _deliverOutboxItem(
            item,
            accountKey: tokens.accountKey,
            generation: generation,
          );
        } on Object {
          // Each item owns its retry state. Continue so one bad destination
          // cannot starve unrelated conversations.
        }
      }
    } finally {
      _flushingOutbox = false;
    }
  }

  Future<String?> _deliverOutboxItem(
    OutboxItem item, {
    String? accountKey,
    int? generation,
  }) async {
    final activeAccount = accountKey ?? api.tokens?.accountKey;
    final activeGeneration = generation ?? _sessionLoadGeneration;
    if (activeAccount == null ||
        !_sessionIsCurrent(activeAccount, activeGeneration)) {
      return null;
    }
    final channel = EntityRef.parse(item.channelRef);
    if (_removedGuildChannels.containsKey(channel)) {
      await database.deleteOutbox(item.nonce);
      await _syncOutbox();
      return null;
    }
    final payload = item.payload;
    try {
      final result = await repository.sendMessage(
        channel,
        content: payload['content'] as String?,
        e2ee: payload['e2ee'] is Map
            ? Map<String, Object?>.from(payload['e2ee']! as Map)
            : null,
        attachments:
            (payload['attachments'] as List<Object?>? ?? const <Object?>[])
                .map(EntityRef.fromJson)
                .toList(),
        replyTo: payload['reply_to'] == null
            ? null
            : EntityRef.fromJson(payload['reply_to']),
        replyAuthor: payload['reply_author'] == null
            ? null
            : EntityRef.fromJson(payload['reply_author']),
        mentionUsers:
            (payload['mention_users'] as List<Object?>? ?? const <Object?>[])
                .map(EntityRef.fromJson)
                .toList(),
        stickerIds:
            (payload['sticker_ids'] as List<Object?>? ?? const <Object?>[])
                .map(EntityRef.fromJson)
                .toList(),
        nonce: item.nonce,
        tts: payload['tts'] == true,
        voiceMessage: payload['voice_message'] == true,
        publicAcknowledged: payload['public_acknowledged'] == true,
      );
      if (!_sessionIsCurrent(activeAccount, activeGeneration)) return null;
      if (_removedGuildChannels.containsKey(channel)) {
        await database.deleteOutbox(item.nonce);
        await _syncOutbox();
        return null;
      }
      if (result['id'] != null) {
        final message = KaedeMessage.fromJson(result);
        if (message.e2ee != null) {
          _dismissReadDividerAfterSend(message);
          await _decryptIncoming(message);
        } else {
          await _acceptRichMessage(message);
        }
        if (!_sessionIsCurrent(activeAccount, activeGeneration)) return null;
        _markMessageRowsDirty(channel, {message.ref.wire});
      }
      // Keep the readable outbox draft until its server message is ready.
      await database.completeOutbox(item.nonce);
      if (!_sessionIsCurrent(activeAccount, activeGeneration)) return null;
      await _syncOutbox();
      if (_isChannelVisible(channel) &&
          state.channelsWithNewerMessages.contains(channel)) {
        unawaited(jumpToLatest());
      }
      return result['status'] == 'queued'
          ? 'pending'
          : result['delivery_status'] as String? ?? 'sent';
    } on KaedeException catch (error) {
      if (!_sessionIsCurrent(activeAccount, activeGeneration)) return null;
      final permanent = error.status >= 400 &&
          error.status < 500 &&
          error.status != 408 &&
          error.status != 429;
      final unconfirmed = needsPublicForumConfirmation(error);
      if (unconfirmed) _publicConfirmationNonces.add(item.nonce);
      final message = unconfirmed
          ? L10n.current.public_forum_retry_to_confirm
          : userFacingError(error);
      if (permanent) {
        await database.failOutbox(item.nonce, message);
      } else {
        await database.retryOutbox(
          item.nonce,
          item.attempts + 1,
          message,
        );
      }
      await _syncOutbox();
    } on Object catch (error) {
      if (!_sessionIsCurrent(activeAccount, activeGeneration)) return null;
      await database.retryOutbox(
        item.nonce,
        item.attempts + 1,
        userFacingError(error),
      );
      await _syncOutbox();
    }
    return null;
  }

  Future<void> _syncOutbox() async {
    final tokens = api.tokens;
    if (tokens == null) return;
    final items = await database.outboxForAccount(tokens.accountKey);
    if (api.tokens?.accountKey == tokens.accountKey) {
      state = state.copyWith(
        outbox: items.where((item) {
          try {
            return !_removedGuildChannels
                .containsKey(EntityRef.parse(item.channelRef));
          } on FormatException {
            return false;
          }
        }).toList(growable: false),
      );
    }
  }

  bool _cacheSessionIsCurrent(String accountKey, int generation) =>
      _sessionIsCurrent(accountKey, generation);

  bool _sessionIsCurrent(String accountKey, int generation) =>
      generation == _sessionLoadGeneration &&
      api.tokens?.accountKey == accountKey &&
      state.phase != SessionPhase.signedOut &&
      state.phase != SessionPhase.restoring;

  bool _sessionReadyIsCurrent(String accountKey, int generation) =>
      generation == _sessionLoadGeneration &&
      api.tokens?.accountKey == accountKey &&
      state.phase == SessionPhase.ready;

  bool _messageRequestIsCurrent(
    EntityRef channel,
    int requestGeneration,
    String accountKey,
    int sessionGeneration,
  ) =>
      _messageRequestGenerations[channel] == requestGeneration &&
      _sessionIsCurrent(accountKey, sessionGeneration) &&
      switch (_channel(channel)) {
        final current? => canReadRetainedChannelHistory(current),
        null => false,
      };

  @visibleForTesting
  Future<void> get pendingCacheWrites => _cacheWriteTail;

  Future<void> _queueCacheWrite(Future<void> Function() operation) {
    final run = _cacheWriteTail.then((_) => operation());
    _cacheWriteTail = run.then<void>(
      (_) {},
      onError: (Object _, StackTrace __) {},
    );
    return run;
  }

  @override
  void dispose() {
    _gatewaySafetyDelay?.cancel();
    _safetyRetry?.cancel();
    _authenticationGeneration += 1;
    _sessionLoadGeneration += 1;
    _removedGuilds.clear();
    _removedGuildChannels.clear();
    _clearInteractionPresentation();
    _gatewaySubscription?.cancel();
    _pushTokenSubscription?.cancel();
    _voipTokenSubscription?.cancel();
    _pushDestinationSubscription?.cancel();
    _pushCallSubscription?.cancel();
    _relationshipPushSubscription?.cancel();
    _pushHealthSubscription?.cancel();

    _sessionExpiredSubscription?.cancel();
    _outboxTimer?.cancel();
    _appLockTimer?.cancel();
    _typingExpiryTimer?.cancel();
    _navigationRefreshTimer?.cancel();
    _metadataCacheTimer?.cancel();
    _acknowledgementRetryTimer?.cancel();
    _selfModerationExpiryTimer?.cancel();
    _selfModerationRetryTimer?.cancel();
    _pendingAcknowledgements.clear();
    _acknowledgementsInFlight.clear();
    _seenStageNotificationIds.clear();
    _gatewayHealthSubscription?.cancel();
    // A synchronous provider disposal cannot await native MLS teardown. The
    // lifecycle queue detaches this controller immediately, then waits for any
    // in-flight E2EE operation before freeing native state and vault material.
    unawaited(_queueE2eeTeardown());
    unawaited(systemCalls.dispose());
    unawaited(_soundboardEvents.close());
    unawaited(_stageEvents.close());
    unawaited(_pinEvents.close());
    unawaited(_voiceStatusEvents.close());
    unawaited(_voiceChannelInfoEvents.close());
    unawaited(_callEvents.close());
    super.dispose();
  }

  Future<T> _optional<T>(Future<T> Function() operation, T fallback) async {
    try {
      return await operation();
    } on Object {
      return fallback;
    }
  }

  Future<({T value, String? warning})> _optionalWithWarning<T>(
    Future<T> Function() operation,
    T fallback, {
    required String summary,
  }) async {
    try {
      return (value: await operation(), warning: null);
    } on Object catch (error) {
      return (
        value: fallback,
        warning: userFacingError(error, summary: summary),
      );
    }
  }

  Future<void> _expireSession(String? loadingAccountRef) async {
    if (_pushSessionClosing) return;
    _pushSessionClosing = true;
    final accountKey = _activeAccountKey;
    final accountRef = state.user?.ref.wire ?? loadingAccountRef;
    _authenticationGeneration += 1;
    _sessionLoadGeneration += 1;
    _proxyRetries.clear();
    _messageRequestGenerations.clear();
    _cancelCheckpointRefresh();
    _latestReceivedMessages.clear();
    _pendingIncomingMessages.clear();
    _hasReceivedReady = false;
    _lastReadySessionId = null;
    _savedReadingPositions.clear();
    _readVersions.clear();
    _firstUnreadPositions.clear();
    _firstUnreadTimes.clear();
    _manualUnreadPaused.clear();
    _removedGuilds.clear();
    _removedGuildChannels.clear();
    _clearInteractionPresentation();
    _outboxTimer?.cancel();
    _outboxTimer = null;
    _appLockTimer?.cancel();
    _appLockTimer = null;
    _typingExpiryTimer?.cancel();
    _typingExpiryTimer = null;
    _navigationRefreshTimer?.cancel();
    _navigationRefreshTimer = null;
    _metadataCacheTimer?.cancel();
    _metadataCacheTimer = null;
    _acknowledgementRetryTimer?.cancel();
    _acknowledgementRetryTimer = null;
    _selfModerationExpiryTimer?.cancel();
    _selfModerationExpiryTimer = null;
    _selfModerationRetryTimer?.cancel();
    _selfModerationRetryTimer = null;
    _pendingAcknowledgements.clear();
    _acknowledgementsInFlight.clear();
    try {
      await _pushTokenSubscription?.cancel();
      _pushTokenSubscription = null;
      await _voipTokenSubscription?.cancel();
      _voipTokenSubscription = null;
      await _pushDestinationSubscription?.cancel();
      _pushDestinationSubscription = null;
      await _pushCallSubscription?.cancel();
      _pushCallSubscription = null;
      await _pushHealthSubscription?.cancel();
      _pushHealthSubscription = null;
      await _relationshipPushSubscription?.cancel();
      _relationshipPushSubscription = null;
      await _clearSystemCalls();
      await _clearPushRegistration();
      await _gatewaySubscription?.cancel();
      await _gatewayHealthSubscription?.cancel();
      _gatewayHealthSubscription = null;
      await gateway.disconnect();
    } finally {
      await _finishSignOut(accountKey, accountRef, error: _expiryMessage);
    }
  }
}

Future<void> _purgeDownloadedAttachments(Set<EntityRef> attachments) async {
  if (attachments.isEmpty) return;
  final directory = await getTemporaryDirectory();
  final prefixes = <String>{
    for (final attachment in attachments)
      'kaede-media-${attachment.id.value}-'
          '${attachment.domain.value.replaceAll(RegExp('[^a-z0-9.-]'), '_')}-',
  };
  try {
    await for (final entry in directory.list()) {
      if (entry is! File) continue;
      final name = entry.uri.pathSegments.last;
      if (!prefixes.any(name.startsWith)) continue;
      try {
        await entry.delete();
      } on FileSystemException {
        // A decoder may still hold the file briefly. The in-memory entity is
        // already gone and the next temporary-directory cleanup removes it.
      }
    }
  } on FileSystemException {
    // Revocation must still complete if the operating system has already
    // removed or made the process temporary directory unavailable.
  }
}

extension _FirstOrNull<T> on Iterable<T> {
  T? get firstOrNull => isEmpty ? null : first;
}
