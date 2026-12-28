import 'package:kaede_mobile/src/core/errors.dart';
import 'package:kaede_mobile/src/domain/models.dart';

/// How a forum, or one topic inside it, is shown to people outside the guild.
final class PublicForumStatus {
  const PublicForumStatus({
    this.forumPublic = false,
    this.topicPublic,
    this.authorEligible = false,
    this.confirmed = false,
    this.forumId,
    this.indexable = false,
    this.shopping = false,
    this.alias,
    this.displayName = '',
    this.url,
  });

  factory PublicForumStatus.fromJson(Map<String, Object?> json) =>
      PublicForumStatus(
        forumPublic: json['forum_public'] == true,
        topicPublic: json['topic_public'] as bool?,
        authorEligible: json['author_eligible'] == true,
        confirmed: json['confirmed'] == true,
        forumId: json['forum_id'] as String?,
        indexable: json['indexable'] == true,
        shopping: json['shopping'] == true,
        alias: json['alias'] as String?,
        displayName: json['display_name'] as String? ?? '',
        url: json['url'] as String?,
      );

  static const notPublic = PublicForumStatus();

  final bool forumPublic;

  /// Null when the status describes the forum itself.
  final bool? topicPublic;
  final bool authorEligible;
  final bool confirmed;
  final String? forumId;
  final bool indexable;
  final bool shopping;
  final String? alias;
  final String displayName;
  final String? url;

  bool get membersOnlyTopic => forumPublic && topicPublic == false;
  bool get visibleToPublic => forumPublic && topicPublic != false;
  bool get postsPublicly => visibleToPublic && authorEligible;
  bool get needsConfirmation => postsPublicly && !confirmed;

  /// Whether a new post may say that its author knows it will be public.
  bool get acknowledged => postsPublicly && confirmed;
}

/// Older servers do not say which forums are public, and encrypted channels
/// never are. An unknown parent still counts, so the server can decide.
bool mayBePublicForum(KaedeChannel channel, KaedeChannel? parent) =>
    channel.guildRef != null &&
    channel.encryptionMode != 'e2ee' &&
    !channel.e2eeRequired &&
    (channel.isForum ||
        (channel.type == ChannelType.publicThread &&
            (parent == null || parent.isForum)));

/// The server saved nothing because the author has not confirmed, or because
/// this device did not yet know that the forum is public.
bool needsPublicForumConfirmation(Object error) =>
    error is KaedeException &&
    (error.code == 'PUBLIC_FORUM_CONFIRMATION_REQUIRED' ||
        error.code == 'PUBLIC_FORUM_APP_UPDATE_REQUIRED');

final class PublicPost {
  const PublicPost({
    required this.id,
    required this.isTopic,
    required this.title,
    required this.excerpt,
    required this.forumName,
    required this.guildName,
    required this.live,
    this.url,
    this.publishedAt,
  });

  factory PublicPost.fromJson(Map<String, Object?> json) => PublicPost(
        id: '${json['id']}',
        isTopic: json['kind'] == 'topic',
        title: json['title'] as String? ?? '',
        excerpt: json['excerpt'] as String? ?? '',
        forumName: json['forum_name'] as String? ?? '',
        guildName: json['guild_name'] as String? ?? '',
        live: json['state'] == 'live',
        url: json['url'] as String?,
        publishedAt: DateTime.tryParse('${json['published_at'] ?? ''}'),
      );

  final String id;
  final bool isTopic;
  final String title;
  final String excerpt;
  final String forumName;
  final String guildName;
  final bool live;
  final String? url;
  final DateTime? publishedAt;
}

typedef PublicPostPage = ({List<PublicPost> items, String? nextCursor});
