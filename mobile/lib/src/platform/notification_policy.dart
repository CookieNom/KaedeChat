import 'package:kaede_mobile/src/core/refs.dart';
import 'package:kaede_mobile/src/domain/models.dart';

const int messageFlagSuppressNotifications = 1 << 12;

enum LocalMessageNotificationDecision {
  none,
  directMessage,
  mention,
  guildMessage,
}

bool isDirectUserMention(KaedeMessage message, EntityRef currentUser) {
  final directRefs = message.directMentionUserRefs;
  if (directRefs != null) {
    return directRefs.contains(currentUser);
  }
  final allowed = message.decryptedAllowedMentions;
  if (allowed != null && allowed['users'] is List) {
    final users = allowed['users']! as List;
    if (users.any(
      (item) => '$item' == currentUser.wire || '$item' == currentUser.id.value,
    )) {
      return true;
    }
  }
  final content = message.content;
  if (content != null &&
      (content.contains('<@${currentUser.wire}>') ||
          content.contains('<@!${currentUser.wire}>') ||
          (message.channelRef.domain == currentUser.domain &&
              (content.contains('<@${currentUser.id.value}>') ||
                  content.contains('<@!${currentUser.id.value}>'))))) {
    return true;
  }
  if (message.messageType != 21 &&
      message.referencedMessage?.authorRef == currentUser &&
      (allowed == null || allowed['replied_user'] != false)) {
    return true;
  }
  return !message.mentionEveryone && message.mentionRoleRefs.isEmpty;
}

bool isEffectiveMention({
  required KaedeMessage message,
  required EntityRef currentUser,
  GuildNotificationSettings? guildSettings,
  Iterable<String>? memberRoleIds,
}) {
  if (message.authorRef == currentUser ||
      !message.mentionUserRefs.contains(currentUser)) {
    return false;
  }
  final suppressEveryone = guildSettings?.suppressEveryone ?? false;
  final suppressRoles = guildSettings?.suppressRoles ?? false;
  if (!suppressEveryone && !suppressRoles) {
    return true;
  }
  final isDirect = isDirectUserMention(message, currentUser);
  if (isDirect) return true;
  final isEveryone = message.mentionEveryone;
  final roleIds = memberRoleIds?.toSet();
  final matchesMemberRole = roleIds != null &&
      message.mentionRoleRefs.any(
        (role) =>
            roleIds.contains(role.id.value) || roleIds.contains(role.wire),
      );
  final hasDirectField = message.directMentionUserRefs != null;
  final isRole = matchesMemberRole ||
      ((hasDirectField || message.mentionRoleRefs.isNotEmpty) &&
          !isDirect &&
          !isEveryone);
  return (isRole && !suppressRoles) || (isEveryone && !suppressEveryone);
}

LocalMessageNotificationDecision decideLocalMessageNotification({
  required bool authoredByCurrentUser,
  required bool doNotDisturb,
  required bool conversationIsVisible,
  required bool isDirectMessage,
  required bool mentionsCurrentUser,
  required bool directMessagesEnabled,
  required bool mentionsEnabled,
  required String guildNotificationLevel,
  bool guildMuted = false,
  bool guildMobilePushEnabled = true,
  int messageFlags = 0,
}) {
  final suppressNotifications =
      (messageFlags & messageFlagSuppressNotifications) != 0;
  if (authoredByCurrentUser ||
      doNotDisturb ||
      conversationIsVisible ||
      suppressNotifications) {
    return LocalMessageNotificationDecision.none;
  }
  if (isDirectMessage) {
    return directMessagesEnabled
        ? LocalMessageNotificationDecision.directMessage
        : LocalMessageNotificationDecision.none;
  }
  if (guildMuted ||
      !guildMobilePushEnabled ||
      guildNotificationLevel == 'none') {
    return LocalMessageNotificationDecision.none;
  }
  if (mentionsCurrentUser && mentionsEnabled) {
    return LocalMessageNotificationDecision.mention;
  }
  if (guildNotificationLevel == 'all') {
    return LocalMessageNotificationDecision.guildMessage;
  }
  return LocalMessageNotificationDecision.none;
}
