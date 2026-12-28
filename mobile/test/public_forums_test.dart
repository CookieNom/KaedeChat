import 'dart:typed_data';

import 'package:dio/dio.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:kaede_mobile/src/api/api_client.dart';
import 'package:kaede_mobile/src/api/kaede_repository.dart';
import 'package:kaede_mobile/src/api/public_forum_repository.dart';
import 'package:kaede_mobile/src/auth/session_vault.dart';
import 'package:kaede_mobile/src/core/errors.dart';
import 'package:kaede_mobile/src/core/refs.dart';
import 'package:kaede_mobile/src/domain/public_forums.dart';

final _channel = EntityRef.parse('11@chat.example');

void main() {
  test('only a confirmed public post is acknowledged', () {
    PublicForumStatus status(Map<String, Object?> changes) =>
        PublicForumStatus.fromJson(<String, Object?>{
          'forum_public': true,
          'topic_public': true,
          'author_eligible': true,
          'confirmed': true,
          'forum_id': '15',
          'display_name': 'Cookie',
          ...changes,
        });

    expect(status({}).acknowledged, isTrue);
    expect(status({'topic_public': null}).acknowledged, isTrue);

    final unconfirmed = status({'confirmed': false});
    expect(unconfirmed.acknowledged, isFalse);
    expect(unconfirmed.needsConfirmation, isTrue);

    final membersOnly = status({'topic_public': false, 'confirmed': false});
    expect(membersOnly.membersOnlyTopic, isTrue);
    expect(membersOnly.needsConfirmation, isFalse);
    expect(status({'topic_public': false}).acknowledged, isFalse);

    final remoteAuthor = status({'author_eligible': false, 'confirmed': false});
    expect(remoteAuthor.visibleToPublic, isTrue);
    expect(remoteAuthor.needsConfirmation, isFalse);
    expect(remoteAuthor.acknowledged, isFalse);
  });

  test('a server without public forums means nothing is public', () async {
    final status = await _repository(_Adapter(404)).publicForumStatus(_channel);
    expect(status.forumPublic, isFalse);
    expect(status.needsConfirmation, isFalse);

    // A failing server must not look like a members-only forum.
    await expectLater(_repository(_Adapter(503)).publicForumStatus(_channel),
        throwsA(isA<KaedeException>()));
  });

  test('replies carry the acknowledgement only when asked to', () async {
    final adapter = _Adapter(200);
    final repository = _repository(adapter);

    await repository.sendMessage(_channel,
        content: 'Hello', publicAcknowledged: true);
    expect((adapter.request!.data as Map)['public_acknowledged'], isTrue);

    await repository.sendMessage(_channel, content: 'Hello');
    expect((adapter.request!.data as Map).containsKey('public_acknowledged'),
        isFalse);
  });
}

KaedeRepository _repository(_Adapter adapter) => KaedeRepository(
      KaedeApiClient(
        vault: const SessionVault(),
        httpClient: Dio(BaseOptions(baseUrl: 'https://chat.example'))
          ..httpClientAdapter = adapter,
      ),
    );

final class _Adapter implements HttpClientAdapter {
  _Adapter(this.status);

  final int status;
  RequestOptions? request;

  @override
  Future<ResponseBody> fetch(
    RequestOptions options,
    Stream<Uint8List>? requestStream,
    Future<void>? cancelFuture,
  ) async {
    request = options;
    return ResponseBody.fromString('{}', status, headers: {
      Headers.contentTypeHeader: [Headers.jsonContentType],
    });
  }

  @override
  void close({bool force = false}) {}
}
