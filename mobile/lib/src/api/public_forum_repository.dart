import 'package:kaede_mobile/src/api/kaede_repository.dart';
import 'package:kaede_mobile/src/core/errors.dart';
import 'package:kaede_mobile/src/core/refs.dart';
import 'package:kaede_mobile/src/domain/public_forums.dart';

extension PublicForumRepository on KaedeRepository {
  /// Servers without public forums answer 404, which means nothing is public.
  Future<PublicForumStatus> publicForumStatus(EntityRef channel) async {
    try {
      return PublicForumStatus.fromJson(
        await api.getJson('/api/v1/channels/${channel.wire}/public-status'),
      );
    } on KaedeException catch (error) {
      if (error.status == 404) return PublicForumStatus.notPublic;
      rethrow;
    }
  }

  /// Sends back exactly what the author was shown, so the server can refuse if
  /// the forum's settings changed in the meantime.
  Future<PublicForumStatus> confirmPublicForum(
    EntityRef channel, {
    required PublicForumStatus shown,
    String? alias,
  }) async =>
      PublicForumStatus.fromJson(await api.sendJson(
        'PUT',
        '/api/v1/channels/${channel.wire}/public-confirmation',
        data: <String, Object?>{
          'forum_id': shown.forumId,
          'indexable': shown.indexable,
          'shopping': shown.shopping,
          'alias': alias,
        },
      ));

  Future<PublicPostPage> publicPosts({String? cursor}) async {
    final Map<String, Object?> json;
    try {
      json = await api.getJson(
        '/api/v1/users/@me/public-posts',
        query: <String, Object?>{if (cursor != null) 'cursor': cursor},
      );
    } on KaedeException catch (error) {
      if (error.status == 404) {
        return (items: const <PublicPost>[], nextCursor: null);
      }
      rethrow;
    }
    return (
      items: <PublicPost>[
        for (final item in json['items'] as List<Object?>? ?? const [])
          PublicPost.fromJson(Map<String, Object?>.from(item! as Map)),
      ],
      nextCursor: json['next_cursor'] as String?,
    );
  }

  Future<void> withdrawPublicPost(String id) => api.sendJson(
      'DELETE', '/api/v1/users/@me/public-posts/${Uri.encodeComponent(id)}');

  Future<void> withdrawAllPublicPosts() =>
      api.sendJson('DELETE', '/api/v1/users/@me/public-posts');
}
