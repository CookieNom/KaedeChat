import 'dart:async';

import 'package:dio/dio.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:kaede_mobile/src/api/api_client.dart';
import 'package:kaede_mobile/src/api/kaede_repository.dart';
import 'package:kaede_mobile/src/app/mobile_controller.dart';
import 'package:kaede_mobile/src/auth/session_vault.dart';
import 'package:kaede_mobile/src/core/debug_log.dart';
import 'package:kaede_mobile/src/core/errors.dart';
import 'package:kaede_mobile/src/core/refs.dart';
import 'package:kaede_mobile/src/domain/models.dart';
import 'package:kaede_mobile/src/features/chat/channel_view.dart';
import 'package:kaede_mobile/src/features/chat/read_inbox_screen.dart';
import 'package:kaede_mobile/src/features/home/mobile_shell.dart';
import 'package:kaede_mobile/src/gateway/gateway_client.dart';
import 'package:kaede_mobile/src/platform/push_service.dart';
import 'package:kaede_mobile/src/protocol/generated.dart' show Permission;
import 'package:kaede_mobile/src/theme/kaede_theme.dart';
import 'package:mocktail/mocktail.dart';
import 'package:record/record.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'local_database_test.dart' show seededDatabase;

class _Recorder extends Mock implements RecordPlatform {}

EntityRef messageRef(int id) => EntityRef.parse('$id@chat.example');
final channelRef = messageRef(500);

Future<(MobileController, List<RequestOptions>, void Function(bool))> fixture(
    {bool deleteAnchor = false,
    bool transient = false,
    bool Function()? loseSendResponse,
    List<Json> Function(List<Json>)? historyPage,
    int? probeFailure,
    bool Function()? historyBusy,
    int Function()? historyStatus}) async {
  FlutterSecureStorage.setMockInitialValues({});
  SharedPreferences.setMockInitialValues({});
  final log = <RequestOptions>[];
  var cursor = 20;
  var version = 0;
  var failAck = false;
  final messages = List.generate(
          200,
          (index) => KaedeMessage(
                ref: messageRef(index + 1),
                channelRef: channelRef,
                authorRef: messageRef(900),
                historyTransient: transient,
                content: 'Message ${index + 1}',
                createdAt: DateTime.utc(2026).add(Duration(seconds: index)),
              ))
      .where((message) => !deleteAnchor || message.ref != messageRef(20))
      .toList();
  final dio = Dio()
    ..interceptors.add(InterceptorsWrapper(onRequest: (request, handler) {
      log.add(request);
      Object? data = <Object?>[];
      if (request.path.endsWith('/messages') && request.method == 'POST') {
        if (loseSendResponse?.call() == true) {
          handler.reject(DioException(
              requestOptions: request, type: DioExceptionType.connectionError));
          return;
        }
        final payload = request.data as Map;
        data = KaedeMessage(
          ref: messageRef(201),
          historyTransient: transient,
          channelRef: channelRef,
          authorRef: messageRef(901),
          content: payload['content'] as String,
          createdAt: DateTime.utc(2026).add(const Duration(seconds: 200)),
        ).toJson();
      } else if (request.path.endsWith('/messages')) {
        final probe = request.queryParameters['after'] != null &&
            request.queryParameters['limit'] == 1;
        final busy = historyBusy?.call() ?? false;
        final status = busy
            ? 503
            : (probe ? probeFailure : null) ?? historyStatus?.call() ?? 200;
        if (status != 200) {
          handler.reject(DioException(
            requestOptions: request,
            type: status == 0
                ? DioExceptionType.connectionError
                : DioExceptionType.badResponse,
            response: status == 0
                ? null
                : Response(
                    requestOptions: request,
                    statusCode: status,
                    data: busy
                        ? {
                            'code': 'FEDERATED_GUILD_HISTORY_UNAVAILABLE',
                            'reason': 'local_busy',
                            'retry_after_ms': 1,
                          }
                        : probe && probeFailure != null
                            ? {'code': 'FEDERATED_GUILD_HISTORY_UNAVAILABLE'}
                            : null),
          ));
          return;
        }
        var selected = messages.toList();
        final query = request.queryParameters;
        int id(Object? ref) => int.parse('$ref'.split('@').first);
        if (query['around'] != null) {
          final target = id(query['around']);
          selected = [
            ...messages
                .where((m) => id(m.ref.wire) < target)
                .toList()
                .reversed
                .take(25),
            ...messages.where((m) => id(m.ref.wire) >= target).take(25)
          ];
        } else if (query['after'] != null) {
          selected = messages
              .where((m) => id(m.ref.wire) > id(query['after']))
              .take(query['limit'] as int)
              .toList();
        } else if (query['before'] != null) {
          selected = messages
              .where((m) => id(m.ref.wire) < id(query['before']))
              .toList()
              .reversed
              .take(50)
              .toList();
        } else {
          selected = messages.reversed.take(50).toList();
        }
        selected.sort((a, b) => compareReadPositions(b.ref, a.ref));
        if (query['around'] != null && query['limit'] == 1) {
          selected = messages
              .where((m) => m.ref.wire == query['around'])
              .map((m) => m.copyWith(content: 'Edited'))
              .toList();
        }
        final page = selected.map((m) => m.toJson()).toList();
        data = historyPage?.call(page) ?? page;
      } else if (request.path.endsWith('/ack')) {
        if (failAck) {
          handler.reject(DioException(
              requestOptions: request, type: DioExceptionType.connectionError));
          return;
        }
        final target = int.parse(
            '${(request.data as Map)['message_id']}'.split('@').first);
        final payload = request.data as Map;
        if (payload['read_version'] != version) {
          handler.reject(DioException(
              requestOptions: request,
              response: Response(requestOptions: request, statusCode: 409),
              type: DioExceptionType.badResponse));
          return;
        }
        if (payload['mark_unread'] == true) {
          cursor = target - 1;
          version++;
        } else if (target > cursor) {
          cursor = target;
        }
        data = null;
      } else if (request.path.endsWith('/read-states')) {
        data = [
          {
            'channel_id': '500',
            'channel_domain': 'chat.example',
            'read_version': version,
            'last_message_id': '200',
            'last_message_domain': 'chat.example',
            'first_unread_message_id': '${cursor + 1}',
            'first_unread_message_domain': 'chat.example',
            'first_unread_at': cursor < 200
                ? messages[cursor].createdAt.toIso8601String()
                : null,
            'read_message_id': cursor == 0 ? null : '$cursor',
            'read_message_domain': cursor == 0 ? null : 'chat.example',
            'unread_count': 200 - cursor,
            'mention_count': cursor < 200 ? 1 : 0
          }
        ];
      }
      handler.resolve(Response(
          requestOptions: request,
          statusCode: data == null ? 204 : 200,
          data: data));
    }));
  final api = KaedeApiClient(vault: const SessionVault(), httpClient: dio);
  await api.useTokens(SessionTokens(
      instance: Domain('chat.example'),
      accessToken: 'test',
      refreshToken: 'test',
      userRef: messageRef(901)));
  final database = await seededDatabase();
  final gateway = GatewayClient(
      tokens: (_) async => null,
      socketConnector: (_) => throw UnimplementedError());
  final controller = MobileController(KaedeRepository(api), api, gateway,
      database, PushService.test(firebaseReady: true));
  final channel = KaedeChannel(
      ref: channelRef,
      type: ChannelType.dm,
      position: 0,
      permissions: BigInt.zero);
  controller.state = MobileState(
      phase: SessionPhase.ready,
      dms: [channel],
      user: KaedeUser(
          ref: messageRef(901),
          username: 'reader',
          handle: '@reader@chat.example'),
      readPositions: {channelRef: messageRef(20)},
      unreadCounts: {channelRef: 180},
      mentionCounts: {channelRef: 1});
  addTearDown(() async {
    if (controller.mounted) {
      controller.dispose();
      await controller.pendingCacheWrites;
    }
    await gateway.close();
    await database.close();
  });
  return (controller, log, (bool value) => failAck = value);
}

void selectGuildHistory(MobileController controller, {bool proxyOnly = false}) {
  final guild = messageRef(600);
  final permissions =
      BigInt.from(Permission.viewChannel | Permission.readMessageHistory);
  controller.state = controller.state.copyWith(
    selectedGuild: guild,
    selectedChannel: channelRef,
    dms: const [],
    guilds: [
      KaedeGuild(
        ref: guild,
        name: 'History',
        ownerRef: messageRef(900),
        unavailable: false,
        permissions: permissions,
        channels: [
          KaedeChannel(
            ref: channelRef,
            guildRef: guild,
            proxyOnly: proxyOnly,
            type: ChannelType.text,
            position: 0,
            permissions: permissions,
          )
        ],
      )
    ],
  );
}

void main() {
  test('proxy drafts and retries stay in memory until delivery is confirmed',
      () async {
    var lose = true;
    final (controller, log, _) =
        await fixture(transient: true, loseSendResponse: () => lose);
    selectGuildHistory(controller, proxyOnly: true);
    final channel = controller.state.activeChannel!;
    expect(
        KaedeChannel.fromJson(channel.copyWith().toJson()).proxyOnly, isTrue);
    final account = controller.api.tokens!.accountKey;
    controller.setDraft(channelRef, 'first');
    await controller.pendingCacheWrites;
    expect(controller.state.drafts[channelRef], 'first');
    expect(await controller.database.snapshots(account, 'drafts'), isEmpty);
    await expectLater(
        controller.send(channelRef, 'first', replyTo: messageRef(2)),
        throwsA(isA<UserInputException>()));
    await expectLater(
        controller.send(channelRef, 'first'), throwsA(isA<KaedeException>()));
    expect(await controller.database.outboxForAccount(account), isEmpty);
    await expectLater(
        controller.send(channelRef, 'first'), throwsA(isA<KaedeException>()));
    controller.setDraft(channelRef, 'changed');
    lose = false;
    final sent = await controller.send(channelRef, 'changed');
    final nonces = log
        .where((r) => r.method == 'POST' && r.path.endsWith('/messages'))
        .map((r) => (r.data as Map)['client_nonce'])
        .toList();
    expect(nonces, hasLength(3));
    expect(nonces.first, isNotNull);
    expect(nonces[1], nonces.first);
    expect(nonces.last, isNot(nonces.first));
    expect(sent?.nonce, nonces.last);
    expect(controller.state.messages, isEmpty);
    expect(await controller.database.outboxForAccount(account), isEmpty);
  });

  test('transient authority history stays visible but out of offline snapshots',
      () async {
    final (controller, _, _) = await fixture(transient: true);
    controller.state = controller.state.copyWith(selectedChannel: channelRef);
    await controller.loadMessages();
    final rows = controller.state.messageStore[channelRef]!;
    expect(rows, isNotEmpty);
    expect(rows.first.copyWith().historyTransient, isTrue);
    await controller.pendingCacheWrites;
    expect(
        await controller.database.snapshots(
            controller.api.tokens!.accountKey, 'messages:${channelRef.wire}'),
        isEmpty);
  });

  test(
      'cached encrypted history distinguishes local key failures from offline retries',
      () async {
    var historyStatus = 200;
    final (controller, _, _) =
        await fixture(historyStatus: () => historyStatus);
    final channel =
        controller.state.dms.single.copyWith(encryptionMode: 'e2ee');
    final saved = KaedeMessage(
        ref: messageRef(1),
        channelRef: channelRef,
        authorRef: messageRef(900),
        content: 'Saved message',
        createdAt: DateTime.utc(2026));
    await controller.database.putSnapshot(controller.api.tokens!.accountKey,
        'messages:${channelRef.wire}', saved.ref.wire, saved.toJson());
    controller.state =
        controller.state.copyWith(dms: [channel], selectedChannel: channelRef);
    final debugLog = DebugLog.instance;
    await debugLog.setEnabled(true);
    addTearDown(() => debugLog.setEnabled(false));

    // The fixture has a valid session and a successful history response, but no vault key.
    await controller.loadMessages();
    expect(controller.state.offline, isFalse);
    expect(
        controller.state.error, contains('Could not open encrypted messages'));
    expect(controller.state.messages.single.content, saved.content);
    expect(
        debugLog.text, contains('encryptedHistoryFailed step=open_encryption'));
    expect(debugLog.text, isNot(contains(saved.content)));

    historyStatus = 0;
    await controller.loadMessages();
    expect(controller.state.offline, isTrue);
    historyStatus = 200;
    await controller.loadMessages();
    expect(controller.state.offline, isFalse);
    expect(
        controller.state.error, contains('Could not open encrypted messages'));
    expect(controller.state.messages.single.content, saved.content);

    historyStatus = 403;
    await controller.loadMessages();
    expect(controller.state.messages, isEmpty);
    expect(controller.state.offline, isFalse);
  });

  testWidgets('Inbox opens from the account bar immediately left of Settings',
      (tester) async {
    final fonts = FontLoader('Inter');
    for (final weight in [
      'Regular',
      'Medium',
      'SemiBold',
      'Bold',
      'ExtraBold'
    ]) {
      fonts.addFont(rootBundle.load('assets/fonts/Inter-$weight.ttf'));
    }
    await fonts.load();
    final messenger =
        TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger;
    final audioChannels = <String>{
      'xyz.luan/audioplayers.global',
      'xyz.luan/audioplayers.global/events',
      'xyz.luan/audioplayers'
    };
    for (final channel in audioChannels.toList()) {
      messenger.setMockMethodCallHandler(MethodChannel(channel), (call) async {
        if (call.method == 'create') {
          final events =
              'xyz.luan/audioplayers/events/${(call.arguments as Map)['playerId']}';
          audioChannels.add(events);
          messenger.setMockMethodCallHandler(
              MethodChannel(events), (_) async => null);
        }
        return null;
      });
    }
    addTearDown(() {
      for (final channel in audioChannels) {
        messenger.setMockMethodCallHandler(MethodChannel(channel), null);
      }
    });
    final result = await tester.runAsync(() => fixture());
    final controller = result!.$1;
    addTearDown(() => tester.binding.setSurfaceSize(null));
    await tester.binding.setSurfaceSize(const Size(390, 844));
    await tester.pumpWidget(ProviderScope(
      overrides: [mobileControllerProvider.overrideWith((ref) => controller)],
      child: MaterialApp(theme: kaedeTheme(), home: const MobileShell()),
    ));
    await tester.pumpAndSettle();
    for (final width in [390.0, 320.0]) {
      if (width == 320) {
        final guildRef = messageRef(700);
        controller.state = controller.state.copyWith(
          selectedGuild: guildRef,
          guilds: [
            KaedeGuild(
                ref: guildRef,
                name: 'Kaede Chat Official',
                ownerRef: controller.state.user!.ref,
                permissions: BigInt.zero,
                unavailable: false)
          ],
        );
      }
      await tester.binding.setSurfaceSize(Size(width, 844));
      await tester.pumpAndSettle();
      final inbox = tester.getRect(find.byTooltip('Inbox'));
      final settings = tester.getRect(find.byTooltip('Settings'));
      final dmButton = find.byTooltip('Direct messages');
      final dmIcon = tester.getRect(dmButton);
      final dmBadge = tester.getRect(find.descendant(
        of: dmButton,
        matching: find.byKey(const ValueKey('rail-badge')),
      ));
      final divider = tester.getRect(
        find.byKey(const ValueKey('server-rail-divider')),
      );
      expect(dmBadge.top, lessThan(dmIcon.bottom));
      expect(dmBadge.bottom, lessThan(divider.top));
      expect(dmBadge.right, lessThanOrEqualTo(dmIcon.right + 4));
      expect(inbox.center.dy, closeTo(settings.center.dy, 1));
      expect(inbox.right, lessThanOrEqualTo(settings.left));
      expect(inbox.width, greaterThanOrEqualTo(44));
      expect(inbox.bottom, greaterThan(750));
      expect(find.byType(FloatingActionButton), findsNothing);
      expect(tester.takeException(), isNull);
    }
    await tester.tap(find.byTooltip('Inbox'));
    await tester
        .runAsync(() => Future<void>.delayed(const Duration(milliseconds: 50)));
    await tester.pumpAndSettle();
    expect(find.byType(ReadInboxScreen), findsOneWidget);
    expect(result.$2.where((request) => request.path.endsWith('/read-states')),
        isNotEmpty);
    await tester.pageBack();
    await tester.pumpAndSettle();
    expect(find.byTooltip('Inbox'), findsOneWidget);
    await tester.pumpWidget(const SizedBox.shrink());
    // SQLite runs on another isolate. Drain callbacks on the widget clock
    // before the fixture closes the database.
    var drained = false;
    unawaited(controller.pendingCacheWrites.then<void>((_) => drained = true));
    for (var i = 0; !drained && i < 200; i++) {
      await tester.runAsync(
          () => Future<void>.delayed(const Duration(milliseconds: 5)));
      await tester.pump();
    }
  });

  test(
      'manual unread survives visible reads, including the first message, and bulk read clears it',
      () async {
    final (controller, log, _) = await fixture();
    controller.setConversationPaneVisible(true);
    await controller.selectDm(controller.state.dms.single);
    final first = controller.state.messages.first;
    await controller.markMessageUnread(first);
    expect(controller.state.readPositions[channelRef], isNull);
    expect(controller.state.visitReadPosition, first.ref);
    expect(controller.state.visitReadInclusive, isTrue);
    await controller.markChannelUnread(channelRef);
    expect(controller.state.readPositions[channelRef], isNull);
    final requests = log.where((r) => r.path.endsWith('/ack')).length;
    await controller.acknowledgeVisibleMessage(
        channelRef, controller.state.messages.last.ref);
    expect(log.where((r) => r.path.endsWith('/ack')).length, requests);
    await controller.selectDm(controller.state.dms.single);
    expect(
        log
            .where((r) => r.queryParameters.containsKey('around'))
            .last
            .queryParameters['around'],
        first.ref.wire);
    await controller.markChannelsRead(channel: channelRef);
    expect(controller.state.readPositions[channelRef], messageRef(200));
    expect(controller.state.unreadCounts[channelRef] ?? 0, 0);

    await controller.markChannelUnread(channelRef);
    expect(controller.state.readPositions[channelRef], messageRef(199));
    expect(controller.state.unreadCounts[channelRef], 1);
  });

  TestWidgetsFlutterBinding.ensureInitialized();

  test(
      'read cursors preserve composite identity and never rewind on a stale snapshot',
      () {
    final snapshot = decodeReadBadgeSnapshot([
      {
        'channel_id': '500',
        'channel_domain': 'chat.example',
        'read_message_id': '9007199254740993',
        'read_message_domain': 'remote.example',
        'unread': true,
      }
    ]);
    final cursor = EntityRef.parse('9007199254740993@remote.example');
    expect(snapshot.positions[channelRef], cursor);
    expect(
        mergeReadPositions(snapshot.positions, {
          channelRef: EntityRef.parse('9007199254740992@remote.example')
        })[channelRef],
        cursor);
    expect(compareReadPositions(messageRef(9), messageRef(10)), lessThan(0));
  });

  test('checkpoint edits preserve the loaded window and tolerate an outage',
      () async {
    var status = 200;
    final (controller, log, _) =
        await fixture(transient: true, historyStatus: () => status);
    controller.state = controller.state.copyWith(selectedChannel: channelRef);
    await controller.loadMessages(around: messageRef(100));
    final previous = controller.state.messages.map((m) => m.ref).toList();
    await controller.refreshCheckpointEdit(channelRef, messageRef(100));
    expect(
        log
            .lastWhere((r) => r.queryParameters.containsKey('around'))
            .queryParameters['limit'],
        1);
    expect(
        log
            .lastWhere((r) => r.queryParameters.containsKey('around'))
            .queryParameters['around'],
        messageRef(100).wire);
    expect(controller.state.messages.map((m) => m.ref), previous);
    expect(
        controller.state.messages
            .firstWhere((m) => m.ref == messageRef(100))
            .content,
        'Edited');
    expect(controller.state.channelsWithNewerMessages, contains(channelRef));
    status = 503;
    await controller.refreshCheckpointEdit(channelRef, messageRef(100));
    expect(controller.state.messages.map((m) => m.ref), previous);
    expect(controller.state.error, contains('Could not refresh'));
  });

  test('short pages distinguish explicit continuation from an absent marker',
      () async {
    bool? complete;
    final (controller, _, _) = await fixture(
        historyPage: (page) => [
              {
                ...page.first,
                if (complete != null) 'history_page_complete': complete
              }
            ]);
    selectGuildHistory(controller);
    await controller.loadMessages();
    expect(controller.state.channelsWithOlderMessages, isEmpty);
    expect(controller.state.messages.single.historyPageComplete, isNull);
    complete = false;
    await controller.loadMessages();
    expect(controller.state.channelsWithOlderMessages, contains(channelRef));
    expect(controller.state.messages.single.historyPageComplete, isFalse);
    complete = true;
    await controller.loadMessages();
    expect(controller.state.channelsWithOlderMessages, isEmpty);
  });

  test(
      'a partial guild page keeps the retry cursor and blocks read acknowledgements',
      () async {
    var gap = false;
    final (controller, log, _) = await fixture(
        historyPage: (page) => gap
            ? [
                {
                  ...page.first,
                  'history_page_error_code':
                      'FEDERATED_GUILD_HISTORY_UNAVAILABLE'
                }
              ]
            : page);
    selectGuildHistory(controller);
    await controller.loadMessages(around: messageRef(100));
    controller.setConversationPaneVisible(true);
    final cursor = controller.state.messages.last.ref;
    gap = true;
    await controller.loadMessages(newer: true);
    expect(controller.state.messages.last.ref, cursor);
    expect(controller.state.channelsWithHistoryErrors, contains(channelRef));
    expect(controller.state.channelsWithNewerMessages, contains(channelRef));
    await controller.acknowledgeVisibleMessage(channelRef, cursor);
    expect(log.where((r) => r.path.endsWith('/ack')), isEmpty);
    gap = false;
    final beforeRetry = log.length;
    await controller.loadMessages(newer: true);
    expect(
        log
            .skip(beforeRetry)
            .firstWhere((r) => r.path.endsWith('/messages'))
            .queryParameters['after'],
        cursor.wire);
    expect(controller.state.messages.last.ref, isNot(cursor));
    expect(controller.state.channelsWithHistoryErrors, isEmpty);
  });

  for (final busyReads in [1, 2]) {
    test('proxy history retries once after $busyReads busy responses',
        () async {
      var attempts = 0;
      final (controller, log, _) = await fixture(
          transient: true, historyBusy: () => attempts++ < busyReads);
      selectGuildHistory(controller, proxyOnly: true);
      await controller.loadMessages();
      final reads = log.where((r) => r.path.endsWith('/messages')).toList();
      expect(reads, hasLength(2));
      expect(reads.last.queryParameters, reads.first.queryParameters);
      expect(controller.state.messages.isNotEmpty, busyReads == 1);
      expect(controller.state.channelsWithHistoryErrors.contains(channelRef),
          busyReads == 2);
      expect(controller.state.loadingChannels, isEmpty);
    });
  }

  test('leaving a busy channel cancels its pending history retry', () async {
    final requested = Completer<void>();
    final (controller, log, _) = await fixture(historyBusy: () {
      if (!requested.isCompleted) requested.complete();
      return true;
    });
    selectGuildHistory(controller, proxyOnly: true);
    final pending = controller.loadMessages();
    await requested.future;
    controller.state = controller.state.copyWith(clearChannel: true);
    await pending;
    expect(log.where((r) => r.path.endsWith('/messages')), hasLength(1));
    expect(controller.state.channelsWithHistoryErrors, isEmpty);
    expect(controller.state.loadingChannels, isEmpty);
  });

  for (final status in [503, 403]) {
    test('a newer probe returning $status keeps history only for an outage',
        () async {
      final (controller, _, _) = await fixture(probeFailure: status);
      selectGuildHistory(controller);
      await controller.loadMessages();
      expect(controller.state.messages, isNotEmpty);
      await controller.loadMessages(around: messageRef(100));
      expect(controller.state.channelsWithHistoryErrors, contains(channelRef));
      if (status == 503) {
        expect(controller.state.messages.map((m) => m.ref),
            contains(messageRef(100)));
        expect(
            controller.state.channelsWithNewerMessages, contains(channelRef));
      } else {
        expect(controller.state.messages, isEmpty);
        expect(controller.state.channelsWithOlderMessages, isEmpty);
        expect(controller.state.loadingChannels, isEmpty);
        expect(
            await controller.database.snapshots(
                controller.api.tokens!.accountKey,
                'messages:${channelRef.wire}'),
            isEmpty);
      }
    });
  }

  test('a saved position at the latest message has no newer page', () async {
    final (controller, _, _) = await fixture();
    controller.state = controller.state.copyWith(selectedChannel: channelRef);
    await controller.loadMessages(around: messageRef(200));
    expect(controller.state.messages.last.ref, messageRef(200));
    expect(controller.state.channelsWithNewerMessages, isEmpty);
  });

  test(
      'opening, paging forward, latest and saved-position jumps preserve the visit and draft',
      () async {
    final (controller, log, _) = await fixture();
    controller.setConversationPaneVisible(true);
    await controller.selectDm(controller.state.dms.single);
    expect(
        log
            .where((r) => r.queryParameters.containsKey('around'))
            .single
            .queryParameters['around'],
        messageRef(20).wire);
    expect(log.where((r) => r.path.endsWith('/ack')), isEmpty);
    expect(controller.state.messageJump?.message, messageRef(20));
    expect(controller.state.channelsWithNewerMessages, contains(channelRef));
    controller.setDraft(channelRef, 'Unsent draft');
    final newestLoaded = controller.state.messages.last.ref;
    final beforePaging = log.length;
    await controller.loadMessages(newer: true);
    final requests =
        log.skip(beforePaging).where((r) => r.path.endsWith('/messages'));
    expect(requests.first.queryParameters['after'], newestLoaded.wire);
    expect(requests.last.queryParameters['after'], messageRef(94).wire);
    expect(requests.last.queryParameters['limit'], 1);
    expect(controller.state.messages, hasLength(94));
    await controller.jumpToLatest();
    expect(controller.state.messages.last.ref, messageRef(200));
    expect(controller.state.channelsWithNewerMessages, isEmpty);
    expect(
        log
            .where((r) => r.path.endsWith('/messages'))
            .last
            .queryParameters
            .keys,
        ['limit']);
    await controller.acknowledgeVisibleMessage(channelRef, messageRef(200));
    expect(controller.state.unreadCounts[channelRef], isNull);
    await controller.jumpToReadPosition();
    expect(controller.state.messageJump?.message, messageRef(20));
    expect(controller.state.visitReadPosition, messageRef(20));
    expect(controller.state.drafts[channelRef], 'Unsent draft');
  });

  test('a late read acknowledgement clears the divider after sending',
      () async {
    final (controller, _, _) = await fixture();
    controller.setConversationPaneVisible(true);
    await controller.selectDm(controller.state.dms.single);
    await controller.jumpToLatest();
    await controller.send(channelRef, 'Hi');
    expect(controller.state.visitReadPosition, messageRef(20));
    expect(controller.state.unreadCounts[channelRef], 180);

    await controller.acknowledgeVisibleMessage(channelRef, messageRef(200));
    expect(controller.state.visitReadPosition, isNull);
    expect(controller.state.readPositions[channelRef], messageRef(200));
  });

  test('sending after catching up clears only the visit divider', () async {
    final (controller, _, _) = await fixture();
    controller.setConversationPaneVisible(true);
    await controller.selectDm(controller.state.dms.single);
    await controller.jumpToLatest();
    await controller.acknowledgeVisibleMessage(channelRef, messageRef(200));
    expect(controller.state.visitReadPosition, messageRef(20));

    final reply = await controller.send(channelRef, 'Hi');
    expect(reply?.deliveryStatus, 'sent');
    expect(controller.state.visitReadPosition, isNull);
    expect(controller.state.readPositions[channelRef], messageRef(200));
  });

  test(
      'hidden panes and failed acknowledgements retain unreads; successful partial reads retain newer mentions',
      () async {
    final (controller, log, failAck) = await fixture();
    await controller.selectDm(controller.state.dms.single);
    await controller.acknowledgeVisibleMessage(channelRef, messageRef(30));
    expect(log.where((r) => r.path.endsWith('/ack')), isEmpty);
    controller.setConversationPaneVisible(true);
    failAck(true);
    await controller.acknowledgeVisibleMessage(channelRef, messageRef(30));
    expect(controller.state.readPositions[channelRef], messageRef(20));
    expect(controller.state.unreadCounts[channelRef], 180);
    expect(controller.state.degradedWarnings,
        contains(DegradedFeature.acknowledgements));
    failAck(false);
    await controller.acknowledgeVisibleMessage(channelRef, messageRef(35));
    expect(controller.state.readPositions[channelRef], messageRef(35));
    expect(controller.state.unreadCounts[channelRef], 165);
    expect(controller.state.mentionCounts[channelRef], 1);
    final count = log.where((r) => r.path.endsWith('/ack')).length;
    await controller.acknowledgeVisibleMessage(channelRef, messageRef(25));
    expect(log.where((r) => r.path.endsWith('/ack')).length, count);
  });

  test('a deleted saved message reveals the nearest retained newer message',
      () async {
    final (controller, _, _) = await fixture(deleteAnchor: true);
    await controller.selectDm(controller.state.dms.single);
    expect(controller.state.messageJump?.message, messageRef(21));
    expect(controller.state.visitReadPosition, messageRef(20));
  });

  test('failed history blocks visible reads until a successful reload',
      () async {
    var status = 200;
    final (controller, log, _) = await fixture(historyStatus: () => status);
    await controller.selectDm(controller.state.dms.single);
    controller.setConversationPaneVisible(true);
    status = 500;
    await controller.loadMessages();
    final latest = controller.state.messages.last.ref;
    controller.state =
        controller.state.copyWith(error: 'Could not update the call.');
    await controller.acknowledgeVisibleMessage(channelRef, latest);
    expect(log.where((r) => r.path.endsWith('/ack')), isEmpty);

    status = 200;
    await controller.loadMessages();
    await controller.acknowledgeVisibleMessage(channelRef, messageRef(200));
    expect(controller.state.readPositions[channelRef], messageRef(200));
  });

  testWidgets('mobile history renders its saved divider and both jump controls',
      (tester) async {
    final previousRecorder = RecordPlatform.instance;
    final recorder = _Recorder();
    RecordPlatform.instance = recorder;
    when(() => recorder.create(any())).thenAnswer((_) async {});
    when(() => recorder.dispose(any())).thenAnswer((_) async {});
    when(() => recorder.onStateChanged(any()))
        .thenAnswer((_) => const Stream<RecordState>.empty());
    addTearDown(() => RecordPlatform.instance = previousRecorder);
    final result = await tester.runAsync(() async {
      final result = await fixture();
      await result.$1.selectDm(result.$1.state.dms.single);
      return result;
    });
    final controller = result!.$1;
    // Keep automatic reads disabled until the manual controls have been exercised.
    await tester.pumpWidget(ProviderScope(
      overrides: [mobileControllerProvider.overrideWith((ref) => controller)],
      child: MaterialApp(
          theme: kaedeTheme(), home: const Scaffold(body: ChannelView())),
    ));
    await tester.pumpAndSettle();
    expect(
        find.descendant(
            of: find.byKey(const ValueKey('unread-history-bar')),
            matching: find.text('180 new messages')),
        findsOneWidget);
    expect(
        tester
            .getSize(find.ancestor(
                of: find.text('180 new messages').first,
                matching: find.byType(TextButton)))
            .height,
        lessThanOrEqualTo(44));
    expect(find.text('Mark as read'), findsOneWidget);
    expect(find.textContaining('since '), findsOneWidget);
    expect(find.text('New messages'), findsOneWidget);
    expect(find.byIcon(Icons.arrow_downward_rounded), findsOneWidget);
    expect(tester.takeException(), isNull);
    // A historical page's latest row is not the conversation's latest message.
    expect(controller.state.messages.last.ref, isNot(messageRef(200)));
    await tester.tap(find.byIcon(Icons.arrow_downward_rounded));
    for (var attempt = 0;
        attempt < 50 &&
            (controller.state.messages.last.ref != messageRef(200) ||
                controller.state.loadingMessages);
        attempt++) {
      await tester.runAsync(
          () => Future<void>.delayed(const Duration(milliseconds: 30)));
      // The SQLite isolate and the widget clock must both advance during a jump.
      await tester.pump(const Duration(milliseconds: 100));
    }
    expect(controller.state.loadingMessages, isFalse);
    expect(controller.state.messages.last.ref, messageRef(200));
    await tester.pumpAndSettle();
    expect(controller.state.error, isNull);
    expect(
        result.$2
            .where((r) => r.path.endsWith('/messages'))
            .last
            .queryParameters
            .keys,
        ['limit']);
    expect(controller.state.messages.last.ref, messageRef(200));
    expect(controller.state.visitReadPosition, messageRef(20));
    result.$3(true);
    await tester.tap(find.text('Mark as read'));
    await tester
        .runAsync(() => Future<void>.delayed(const Duration(milliseconds: 50)));
    await tester.pumpAndSettle();
    expect(find.byKey(const ValueKey('unread-history-bar')), findsOneWidget);
    expect(controller.state.readPositions[channelRef], messageRef(20));
    result.$3(false);
    await tester.tap(find.text('Mark as read'));
    await tester
        .runAsync(() => Future<void>.delayed(const Duration(milliseconds: 50)));
    await tester.pumpAndSettle();
    expect(controller.state.readPositions[channelRef], messageRef(200));
    expect(controller.state.unreadCounts[channelRef] ?? 0, 0);
    expect(find.byKey(const ValueKey('unread-history-bar')), findsNothing);
    expect(controller.state.visitReadPosition, messageRef(20));
    // A server snapshot from another device must also remove an open banner.
    controller.state =
        controller.state.copyWith(unreadCounts: {channelRef: 180});
    await tester.pumpAndSettle();
    expect(find.byKey(const ValueKey('unread-history-bar')), findsOneWidget);
    controller.state = controller.state.copyWith(unreadCounts: {});
    await tester.pumpAndSettle();
    expect(find.byKey(const ValueKey('unread-history-bar')), findsNothing);
    // A call failure can persist while the latest messages are on screen.
    tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
    controller.setConversationPaneVisible(true);
    controller.state = controller.state.copyWith(
      error: 'Could not update the call.',
      readPositions: {channelRef: messageRef(20)},
      unreadCounts: {channelRef: 180},
    );
    final acknowledgements = result.$2.where((r) => r.path.endsWith('/ack'));
    final beforeCallError = acknowledgements.length;
    await tester.pumpAndSettle();
    await tester.pump(const Duration(milliseconds: 300));
    await tester.pumpAndSettle();
    expect(acknowledgements.length, beforeCallError + 1);
    expect(controller.state.readPositions[channelRef], messageRef(200));
    expect(controller.state.unreadCounts[channelRef] ?? 0, 0);
    await tester.pumpWidget(const SizedBox.shrink());
    // SQLite runs on another isolate. Drain callbacks on the widget clock
    // before the fixture closes the database.
    var drained = false;
    unawaited(controller.pendingCacheWrites.then<void>((_) => drained = true));
    for (var i = 0; !drained && i < 200; i++) {
      await tester.runAsync(
          () => Future<void>.delayed(const Duration(milliseconds: 5)));
      await tester.pump();
    }
    expect(drained, isTrue);
  });

  test('saved reading anchor takes precedence over unread cursor jump',
      () async {
    final (controller, log, _) = await fixture();
    final anchor = messageRef(42);
    controller.state = controller.state.copyWith(
      selectedChannel: channelRef,
      readPositions: {channelRef: messageRef(180)},
      unreadCounts: {channelRef: 20},
    );
    controller.setSavedScrollOffset(channelRef, 360, anchor: anchor);
    expect(controller.savedScrollOffset(channelRef), 360);
    expect(controller.savedReadingAnchor(channelRef), anchor);

    await controller.selectDm(controller.state.dms.single);
    final aroundRequests =
        log.where((r) => r.queryParameters.containsKey('around')).toList();
    expect(aroundRequests, isNotEmpty);
    expect(aroundRequests.last.queryParameters['around'], anchor.wire);

    controller.setSavedScrollOffset(channelRef, null);
    expect(controller.savedScrollOffset(channelRef), isNull);
    expect(controller.savedReadingAnchor(channelRef), isNull);
  });

  test(
      'replacement READY reloads active channel and mid-flight MESSAGE_CREATE is merged without latching',
      () async {
    final (controller, log, _) = await fixture();
    controller.state = controller.state.copyWith(selectedChannel: channelRef);
    await controller.loadMessages();
    final requestsBeforeReady =
        log.where((r) => r.path.endsWith('/messages')).length;

    controller.handleGatewayEventForTest(const GatewayEvent(
      'READY',
      <String, Object?>{'session_id': 'sess-1'},
      1,
    ));
    await Future<void>.delayed(Duration.zero);
    expect(
      log.where((r) => r.path.endsWith('/messages')).length,
      requestsBeforeReady,
    );

    controller.handleGatewayEventForTest(const GatewayEvent(
      'READY',
      <String, Object?>{'session_id': 'sess-2'},
      2,
    ));
    expect(controller.state.loadingChannels, contains(channelRef));
    final reloaded = Completer<void>();
    final stopListening = controller.addListener((state) {
      if (!state.loadingChannels.contains(channelRef) &&
          !reloaded.isCompleted) {
        reloaded.complete();
      }
    });
    final liveRef = messageRef(999);
    controller.handleGatewayEventForTest(GatewayEvent(
      'MESSAGE_CREATE',
      <String, Object?>{
        'message': KaedeMessage(
          ref: liveRef,
          channelRef: channelRef,
          authorRef: messageRef(900),
          content: 'live message while loading',
          createdAt: DateTime.utc(2026, 12, 31, 4),
        ).toJson(),
      },
      3,
    ));
    await reloaded.future;
    stopListening();
    expect(
      log.where((r) => r.path.endsWith('/messages')).length,
      greaterThan(requestsBeforeReady),
    );
    expect(
      controller.state.messages.any((m) => m.ref == liveRef),
      isTrue,
    );
    expect(
      controller.state.channelsWithNewerMessages.contains(channelRef),
      isFalse,
    );
  });
}
