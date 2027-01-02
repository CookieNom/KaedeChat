// Layout smoke test for the Discord-style settings surfaces. The screens
// are rendered with a real mobile controller wired to a canned Dio client,
// so the redesigned layout is verified without a live device.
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
import 'package:kaede_mobile/src/core/errors.dart';
import 'package:kaede_mobile/src/core/refs.dart';
import 'package:kaede_mobile/src/domain/application_installations.dart';
import 'package:kaede_mobile/src/domain/models.dart';
import 'package:kaede_mobile/src/domain/presence_control.dart';
import 'package:kaede_mobile/src/features/auth/auth_screen.dart';
import 'package:kaede_mobile/src/features/auth/push_onboarding.dart';
import 'package:kaede_mobile/src/features/guild/guild_management_screen.dart';
import 'package:kaede_mobile/src/features/guild/onboarding_screen.dart';
import 'package:kaede_mobile/src/features/settings/settings_screen.dart';
import 'package:kaede_mobile/src/features/shared/settings_ui.dart';
import 'package:kaede_mobile/src/gateway/gateway_client.dart';
import 'package:kaede_mobile/src/platform/push_service.dart';
import 'package:kaede_mobile/src/protocol/generated.dart';
import 'package:kaede_mobile/src/storage/local_database.dart';
import 'package:kaede_mobile/src/theme/kaede_theme.dart';
import 'package:package_info_plus/package_info_plus.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:sqflite/sqflite.dart'
    show ConflictAlgorithm, Database, Transaction;

/// UI fixtures exercise snapshot writes but do not restore persisted state.
final class _TestDatabase implements Database, Transaction {
  @override
  Future<T> transaction<T>(Future<T> Function(Transaction) action,
          {bool? exclusive}) =>
      action(this);

  @override
  Future<int> delete(String table,
      {String? where, List<Object?>? whereArgs}) async {
    expect(table, 'snapshots');
    return 0;
  }

  @override
  Future<int> insert(String table, Map<String, Object?> values,
      {String? nullColumnHack, ConflictAlgorithm? conflictAlgorithm}) async {
    expect(table, 'snapshots');
    return 1;
  }

  @override
  dynamic noSuchMethod(Invocation invocation) =>
      throw UnimplementedError('$invocation');
}

KaedeUser fixtureUser() => KaedeUser(
      ref: EntityRef(Snowflake('100'), Domain('chat.example')),
      username: 'kaede',
      handle: '@kaede@chat.example',
      displayName: 'Kaede',
      bio: 'Designing better fediverse chats.',
      customStatus: 'building guild settings',
      email: 'kaede@example.com',
      emailVerified: true,
      mfaEnabled: false,
      ageAssuranceState: 'adult',
    );

KaedeUser fixtureRemoteAuditActor() => KaedeUser(
      ref: EntityRef(Snowflake('101'), Domain('remote.example')),
      username: 'remote_mod',
      handle: '@remote_mod@remote.example',
      displayName: 'Remote Moderator',
    );

KaedeUser fixturePagedAuditActor(int id) => KaedeUser(
      ref: EntityRef(Snowflake('$id'), Domain('chat.example')),
      username: 'paged_$id',
      handle: '@paged_$id@chat.example',
      displayName: 'Paged member $id',
    );

KaedeGuild fixtureGuild(KaedeUser user) {
  final guildRef = EntityRef(Snowflake('1'), Domain('chat.example'));
  final category = KaedeChannel(
    ref: EntityRef(Snowflake('11'), Domain('chat.example')),
    guildRef: guildRef,
    type: ChannelType.category,
    position: 0,
    name: 'Community',
    permissions: BigInt.zero,
  );
  final general = KaedeChannel(
    ref: EntityRef(Snowflake('12'), Domain('chat.example')),
    guildRef: guildRef,
    type: ChannelType.text,
    position: 1,
    name: 'general',
    topic: 'Guild-wide discussion',
    parentRef: category.ref,
    permissions: BigInt.zero,
  );
  final announcements = KaedeChannel(
    ref: EntityRef(Snowflake('13'), Domain('chat.example')),
    guildRef: guildRef,
    type: ChannelType.announcement,
    position: 2,
    name: 'announcements',
    parentRef: category.ref,
    permissions: BigInt.zero,
    encryptionMode: 'e2ee',
  );
  final lounge = KaedeChannel(
    ref: EntityRef(Snowflake('14'), Domain('chat.example')),
    guildRef: guildRef,
    type: ChannelType.voice,
    position: 3,
    name: 'Lounge',
    permissions: BigInt.zero,
  );
  final moderator = KaedeRole(
    ref: EntityRef(Snowflake('21'), Domain('chat.example')),
    guildRef: guildRef,
    name: 'Moderator',
    color: 0x5865F2,
    permissions: BigInt.from(Permission.manageNicknames),
    position: 2,
    hoist: true,
    mentionable: true,
  );
  final member = KaedeRole(
    ref: EntityRef(Snowflake('22'), Domain('chat.example')),
    guildRef: guildRef,
    name: 'Member',
    color: 0,
    permissions: BigInt.zero,
    position: 1,
    hoist: false,
    mentionable: false,
  );
  return KaedeGuild(
    ref: guildRef,
    name: 'Kaede Guild',
    description: 'Testing the new Discord-style settings.',
    ownerRef: user.ref,
    permissions: BigInt.zero,
    unavailable: false,
    channels: [category, general, announcements, lounge],
    roles: [moderator, member],
  );
}

const _settingsPayload = <String, Object?>{
  'presence_preference': 'online',
  'dm_privacy': 'friends',
  'age_restricted_dm_commands_enabled': false,
  'notification_settings': <String, Object?>{
    'direct_messages': true,
    'mentions': true,
    'relationships': true,
    'show_notification_previews': true,
  },
};

const _sessionsPayload = <Map<String, Object?>>[
  {
    'id': 's1',
    'device_name': 'Pixel 9 (Android)',
    'created_at': '2026-08-01 10:00',
    'last_seen_at': '2026-08-21 03:00',
  },
  {
    'id': 's2',
    'device_name': 'Kaede Desktop',
    'created_at': '2026-07-12 09:00',
    'last_seen_at': '2026-08-20 22:10',
  },
];

const _suspendedApplicationInstallationsPayload = <Map<String, Object?>>[
  {
    'id': '10',
    'application_ref': '20@apps.example',
    'application_name': 'Tasks',
    'application_description': 'Keeps work organized.',
    'application_icon_hash': null,
    'bot_user_ref': '30@apps.example',
    'user_ref': '100@chat.example',
    'scopes': <String>[
      'applications.commands',
      'interactions.respond',
    ],
    'intents': <String>['interactions'],
    'contexts': <String>['guild', 'private_channel'],
    'e2ee_participant_capable': true,
    'grant_revision': '3',
    'status': 'suspended',
    'revoked_at': null,
    'created_at': '2026-08-27T12:00:00Z',
    'updated_at': '2026-08-28T12:00:00Z',
  },
];

const _auditPayload = <Map<String, Object?>>[
  {
    'id': '900',
    'actor_id': '100',
    'actor_domain': 'chat.example',
    'action_type': 11,
    'target_type': 'channel',
    'target_ref': <String, Object?>{'id': '12'},
    'reason': 'Keep the welcome channel calm',
    'changes': <Object?>[
      <String, Object?>{
        'key': 'rate_limit_per_user',
        'old_value': 0,
        'new_value': 15,
      },
    ],
    'created_at': '2026-08-21T12:30:00Z',
  },
  {
    'id': '899',
    'actor_id': '100',
    'actor_domain': 'chat.example',
    'action_type': 30,
    'target_type': 'role',
    'target_ref': <String, Object?>{'id': '21'},
    'changes': <Object?>[],
    'created_at': '2026-08-21T12:00:00Z',
  },
];

const _emojiPayload = <Map<String, Object?>>[
  {
    'id': '50',
    'origin_domain': 'chat.example',
    'guild_id': '1',
    'guild_domain': 'chat.example',
    'name': 'owned_wave',
    'animated': false,
    'available': true,
    'roles': <Object?>[],
    'media_hash':
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
    'creator_id': '100',
    'creator_domain': 'chat.example',
  },
  {
    'id': '51',
    'origin_domain': 'chat.example',
    'guild_id': '1',
    'guild_domain': 'chat.example',
    'name': 'other_wave',
    'animated': false,
    'available': true,
    'roles': <Object?>[],
    'media_hash':
        'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb',
    'creator_id': '101',
    'creator_domain': 'chat.example',
  },
];

const _stickerPayload = <Map<String, Object?>>[
  {
    'id': '60',
    'origin_domain': 'chat.example',
    'guild_id': '1',
    'guild_domain': 'chat.example',
    'guild_name': 'Kaede Guild',
    'name': 'owned_sticker',
    'description': 'Mine',
    'animated': false,
    'available': true,
    'media_hash':
        'cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc',
    'creator_id': '100',
    'creator_domain': 'chat.example',
  },
  {
    'id': '61',
    'origin_domain': 'chat.example',
    'guild_id': '1',
    'guild_domain': 'chat.example',
    'guild_name': 'Kaede Guild',
    'name': 'other_sticker',
    'description': 'Someone else’s',
    'animated': false,
    'available': true,
    'media_hash':
        'dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd',
    'creator_id': '101',
    'creator_domain': 'chat.example',
  },
];

const _soundboardPayload = <Map<String, Object?>>[
  {
    'id': '70',
    'origin_domain': 'chat.example',
    'guild_id': '1',
    'guild_domain': 'chat.example',
    'name': 'Owned chime',
    'media_hash':
        'eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee',
    'content_type': 'audio/mpeg',
    'volume': .8,
    'emoji_id': null,
    'emoji_domain': null,
    'emoji_name': '🎉',
    'available': true,
    'duration_ms': 1800,
    'created_by_id': '100',
    'created_by_domain': 'chat.example',
    'version': '1',
  },
  {
    'id': '71',
    'origin_domain': 'chat.example',
    'guild_id': '1',
    'guild_domain': 'chat.example',
    'name': 'Other chime',
    'media_hash':
        'ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff',
    'content_type': 'audio/ogg',
    'volume': .7,
    'emoji_id': null,
    'emoji_domain': null,
    'emoji_name': '🔔',
    'available': true,
    'duration_ms': 1600,
    'created_by_id': '101',
    'created_by_domain': 'chat.example',
    'version': '1',
  },
];

/// Dio client that answers every Kaede API call from canned payloads and
/// records each request so tests can assert on what the UI sent.
Dio _cannedClient(
  KaedeGuild guild,
  KaedeUser user,
  List<Map<String, Object?>> log, {
  List<Map<String, Object?>> applicationInstallations = const [],
  Map<String, Object?>? onboarding,
}) {
  final dio = Dio(BaseOptions(baseUrl: 'https://chat.example'));
  dio.interceptors.add(InterceptorsWrapper(
    onRequest: (options, handler) {
      final path = options.path;
      final method = options.method;
      log.add({
        'method': method,
        'path': path,
        'data': options.data,
        'query': Map<String, Object?>.from(options.queryParameters),
      });
      Object? data;
      if (onboarding != null && path.endsWith('/onboarding')) {
        data = onboarding;
      } else if (path == '/api/v1/users/@me/push-devices') {
        data = <Object?>[];
      } else if (path == '/api/v1/users/@me/settings') {
        data = _settingsPayload;
      } else if (method == 'PATCH' && path == '/api/v1/users/@me') {
        data = user.toJson();
      } else if (path == '/api/v1/auth/sessions') {
        data = _sessionsPayload;
      } else if (path == '/api/v1/users/@me/application-installations') {
        data = applicationInstallations;
      } else if (path == '/api/v1/guilds/1@chat.example') {
        data = guild.toJson();
      } else if (path == '/api/v1/guilds/1@chat.example/audit-logs') {
        data = _auditPayload;
      } else if (path == '/api/v1/guilds/1@chat.example/emojis') {
        data = _emojiPayload;
      } else if (path == '/api/v1/guilds/1@chat.example/stickers') {
        data = _stickerPayload;
      } else if (path == '/api/v1/guilds/1@chat.example/soundboard-sounds') {
        data = <String, Object?>{'items': _soundboardPayload};
      } else if (method == 'PUT' &&
          path ==
              '/api/v1/guilds/1@chat.example/members/101@remote.example/roles') {
        data = {
          'user': fixtureRemoteAuditActor().toJson(),
          'role_ids': (options.data as Map)['role_ids'],
        };
      } else if (path == '/api/v1/guilds/1@chat.example/members') {
        final query =
            '${options.queryParameters['query'] ?? ''}'.trim().toLowerCase();
        final after = '${options.queryParameters['after'] ?? ''}';
        data = query.contains('paged')
            ? (after.isEmpty
                ? List<Object?>.generate(
                    100,
                    (index) => <String, Object?>{
                      'user': fixturePagedAuditActor(200 + index).toJson(),
                      'role_ids': <Object?>['21'],
                    },
                  )
                : <Object?>[
                    <String, Object?>{
                      'user': fixturePagedAuditActor(300).toJson(),
                      'role_ids': <Object?>['21'],
                    },
                  ])
            : query.contains('remote')
                ? <Object?>[
                    <String, Object?>{
                      'user': fixtureRemoteAuditActor().toJson(),
                      'role_ids': <Object?>['21'],
                    },
                  ]
                : <Object?>[
                    <String, Object?>{
                      'user': user.toJson(),
                      'role_ids': <Object?>['21'],
                    },
                  ];
      } else if (path ==
          '/api/v1/guilds/1@chat.example/notification-settings') {
        data = <String, Object?>{'level': 'mentions'};
      } else if (path == '/api/v1/guilds/1@chat.example/privacy-settings') {
        data = <String, Object?>{
          'guild_id': '1',
          'guild_domain': 'chat.example',
          'allow_direct_messages': true,
        };
      } else if (method == 'PATCH' &&
          path == '/api/v1/guilds/1@chat.example/channels') {
        // Batch reorder: an empty success body is a valid response.
      } else {
        data = <String, Object?>{};
      }
      handler.resolve(
          Response(requestOptions: options, data: data, statusCode: 200));
    },
  ));
  return dio;
}

Future<MobileController> fixtureController(
  KaedeGuild guild,
  KaedeUser user,
  List<Map<String, Object?>> requestLog, {
  List<Map<String, Object?>> applicationInstallations = const [],
  Map<String, Object?>? onboarding,
  PushService? pushService,
  Dio? httpClient,
}) async {
  final api = KaedeApiClient(
    vault: const SessionVault(),
    httpClient: httpClient ??
        _cannedClient(
          guild,
          user,
          requestLog,
          applicationInstallations: applicationInstallations,
          onboarding: onboarding,
        ),
  );
  final repository = KaedeRepository(api);
  final gateway = GatewayClient(
    tokens: (_) async => null,
    socketConnector: (uri) => throw UnimplementedError(),
  );
  final database = await LocalDatabase.openWithDatabase(_TestDatabase());
  final push = pushService ?? PushService.test(firebaseReady: true);
  final controller = MobileController(repository, api, gateway, database, push);
  controller.state = MobileState(user: user);
  return controller;
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  setUp(() {
    FlutterSecureStorage.setMockInitialValues(<String, String>{});
    SharedPreferences.setMockInitialValues(<String, Object>{});
    PackageInfo.setMockInitialValues(
      appName: 'Kaede Chat',
      packageName: 'com.example.kaede',
      version: '0.1.0',
      buildNumber: '1',
      buildSignature: 'test',
    );
  });

  test(
      'a delayed Friends refresh preserves an accepted request and picks up other requests',
      () async {
    final user = fixtureUser();
    final sender = fixtureRemoteAuditActor();
    final other = fixturePagedAuditActor(101);
    final pending = {'type': 'pending_in', 'user': sender.toJson()};
    final accepted = {'type': 'friend', 'user': sender.toJson()};
    final firstReadStarted = Completer<void>();
    final finishFirstRead = Completer<void>();
    var reads = 0;
    final dio = Dio()
      ..interceptors.add(InterceptorsWrapper(
        onRequest: (request, handler) async {
          Object data;
          if (request.method == 'PUT') {
            expect(request.path,
                '/api/v1/users/@me/relationships/${sender.ref.wire}');
            data = accepted;
          } else {
            expect(request.path, '/api/v1/users/@me/relationships');
            if (++reads == 1) {
              firstReadStarted.complete();
              await finishFirstRead.future;
              data = [pending];
            } else {
              data = [
                accepted,
                {'type': 'pending_in', 'user': other.toJson()},
              ];
            }
          }
          handler.resolve(
              Response(requestOptions: request, data: data, statusCode: 200));
        },
      ));
    final controller =
        await fixtureController(fixtureGuild(user), user, [], httpClient: dio);
    addTearDown(controller.dispose);
    await controller.api.useTokens(SessionTokens(
      instance: user.ref.domain,
      userRef: user.ref,
      accessToken: 'access',
      refreshToken: 'refresh',
    ));
    controller.state = MobileState(
        phase: SessionPhase.ready, user: user, relationships: [pending]);

    final refresh = controller.refreshRelationships();
    await firstReadStarted.future;
    await controller.acceptFriend(sender.ref);
    expect(controller.currentState.relationshipType(sender.ref), 'friend');
    finishFirstRead.complete();
    await refresh;
    expect(controller.currentState.relationshipType(sender.ref), 'friend');
    expect(controller.currentState.relationshipType(other.ref), 'pending_in');
    expect(reads, 2);
  });

  test('a stale schedule edit reloads the rules for the next attempt',
      () async {
    final user = fixtureUser();
    const original = PresenceScheduleRule(
      id: 'sleep',
      name: 'Sleep',
      status: PresenceStatus.dnd,
      days: [1],
      startMinute: 0,
      endMinute: 420,
    );
    final current = original.copyWith(endMinute: 480);
    final requests = <RequestOptions>[];
    final http = Dio()
      ..interceptors.add(InterceptorsWrapper(onRequest: (request, handler) {
        requests.add(request);
        if (request.method == 'PATCH') {
          handler.reject(DioException(
            requestOptions: request,
            type: DioExceptionType.badResponse,
            response: Response(requestOptions: request, statusCode: 409, data: {
              'detail': {'code': 'PRESENCE_SCHEDULES_CHANGED'}
            }),
          ));
        } else {
          handler.resolve(
              Response(requestOptions: request, statusCode: 200, data: {
            'presence_state': {
              'schedules': [current.toJson()]
            }
          }));
        }
      }));
    final controller =
        await fixtureController(fixtureGuild(user), user, [], httpClient: http);
    addTearDown(controller.dispose);
    await controller.api.useTokens(SessionTokens(
        instance: user.ref.domain,
        userRef: user.ref,
        accessToken: 'access',
        refreshToken: 'refresh'));
    controller.state = MobileState(phase: SessionPhase.ready, user: user);
    await expectLater(
      controller.updatePresenceSchedules([original], []),
      throwsA(isA<UserInputException>().having((error) => error.message,
          'message', contains('Review the latest schedules'))),
    );
    expect(requests.map((request) => request.method), ['PATCH', 'GET']);
    expect(requests.first.data, {
      'expected_presence_schedules': [original.toJson()],
      'presence_schedules': <Object?>[],
    });
    expect(
        controller.currentState.presenceState?.schedules.single.endMinute, 480);
  });

  testWidgets(
      'encryption setup retries errors and follows controller readiness',
      (tester) async {
    final user = fixtureUser();
    final controller = await fixtureController(fixtureGuild(user), user, []);
    await tester.pumpWidget(ProviderScope(
      overrides: [mobileControllerProvider.overrideWith((ref) => controller)],
      child: MaterialApp(
          theme: kaedeTheme(), home: const Scaffold(body: SettingsScreen())),
    ));
    await tester.pumpAndSettle();
    await tester.scrollUntilVisible(find.text('Set up this device'), 400,
        scrollable: find.byType(Scrollable).first);
    SettingsRow setup(String title) => tester.widget<SettingsRow>(find.ancestor(
        of: find.text(title), matching: find.byType(SettingsRow)));
    expect(setup('Set up this device').enabled, isTrue);
    // A missing account fails deterministically without native encryption I/O.
    controller.state = const MobileState();
    for (var attempt = 0; attempt < 2; attempt++) {
      await tester.tap(find.text('Set up this device'));
      await tester.pumpAndSettle();
      expect(setup('Set up this device').enabled, isTrue);
      expect(find.textContaining('Could not initialize encryption'),
          findsOneWidget);
    }
    controller.state = MobileState(user: user, e2eeReady: true);
    await tester.pumpAndSettle();
    expect(setup('Encryption enabled').enabled, isFalse);
    final ink = find.descendant(
        of: find.ancestor(
            of: find.text('Encryption enabled'),
            matching: find.byType(SettingsRow)),
        matching: find.byType(InkWell));
    expect(tester.widget<InkWell>(ink).onTap, isNull);
    // Unrelated controller updates must preserve readiness.
    controller.state = controller.state.copyWith(offline: true);
    await tester.pumpAndSettle();
    expect(setup('Encryption enabled').enabled, isFalse);
    controller.state = controller.state.copyWith(e2eeReady: false);
    await tester.pumpAndSettle();
    expect(setup('Set up this device').enabled, isTrue);
  });

  for (final brightness in Brightness.values) {
    testWidgets('settings actions have visible boundaries in $brightness',
        (tester) async {
      var taps = 0;
      await tester.pumpWidget(MaterialApp(
        theme: kaedeTheme(brightness: brightness),
        home: Scaffold(
            body: Column(children: [
          SettingsRow.chevron(title: 'Open settings', onTap: () => taps++),
          TextButton(onPressed: () {}, child: const Text('Retry')),
        ])),
      ));
      expect(find.byIcon(Icons.chevron_right_rounded), findsOneWidget);
      final material = tester.widget<Material>(find
          .descendant(
              of: find.byType(SettingsRow), matching: find.byType(Material))
          .first);
      expect((material.shape! as RoundedRectangleBorder).side.style,
          BorderStyle.solid);
      final theme = Theme.of(tester.element(find.byType(TextButton)));
      expect(theme.textButtonTheme.style!.side!.resolve({})!.style,
          BorderStyle.solid);
      await tester.tap(find.text('Open settings'));
      expect(taps, 1);
    });
  }

  testWidgets('saved login problems are visible before the sign-in fields',
      (tester) async {
    // Both expired and cleared sessions reset the native call state.
    const calls = MethodChannel('chat.kaede.mobile/system_calls');
    final messenger = tester.binding.defaultBinaryMessenger;
    messenger.setMockMethodCallHandler(calls, (_) async => null);
    addTearDown(() => messenger.setMockMethodCallHandler(calls, null));
    final user = fixtureUser();
    final controller = await fixtureController(fixtureGuild(user), user, []);
    const vault = SessionVault();
    await vault.clear(expired: true);
    await controller.restore();
    addTearDown(() => tester.binding.setSurfaceSize(null));
    await tester.pumpWidget(ProviderScope(
      overrides: [mobileControllerProvider.overrideWith((ref) => controller)],
      child: MaterialApp(theme: kaedeTheme(), home: const AuthScreen()),
    ));
    for (final size in [const Size(360, 360), const Size(1280, 800)]) {
      await tester.binding.setSurfaceSize(size);
      await tester.pumpAndSettle();
      expect(find.text('Your session expired. Sign in again.').hitTestable(),
          findsOneWidget);
      expect(find.text('Retry'), findsNothing);
      expect(tester.takeException(), isNull);
    }
    await vault.storage.write(key: 'kaede.active-session.v1', value: '{');
    await controller.restore();
    await tester.pumpAndSettle();
    expect(find.text('Retry').hitTestable(), findsOneWidget);
    await vault.clear();
    await tester.tap(find.text('Retry'));
    await tester.pumpAndSettle();
    expect(find.text('Retry'), findsNothing);
    expect(controller.currentState.error, isNull);
  });

  testWidgets('new account can defer push onboarding without being asked again',
      (tester) async {
    final user = fixtureUser();
    final controller = await fixtureController(fixtureGuild(user), user, []);
    final tokens = SessionTokens(
      instance: Domain('chat.example'),
      userRef: user.ref,
      accessToken: 'access',
      refreshToken: 'refresh',
    );
    await controller.api.useTokens(tokens);
    controller.state = controller.state.copyWith(phase: SessionPhase.ready);
    Widget app(Key key) => ProviderScope(
          overrides: [
            mobileControllerProvider.overrideWith((ref) => controller)
          ],
          child: MaterialApp(
              home: PushOnboarding(
            key: key,
            child: const Scaffold(body: Text('Chat')),
          )),
        );
    await tester.pumpWidget(app(const ValueKey(1)));
    await tester.pumpAndSettle();
    expect(find.text('Enable notifications?'), findsOneWidget);
    expect(await controller.api.pushOptInChoice(), isNull);
    await tester.tap(find.text('Not now'));
    await tester.pumpAndSettle();
    expect(find.text('Enable notifications?'), findsNothing);
    expect(await controller.api.pushOptInChoice(), isFalse);
    // Even an explicit sign-out (which clears the active push preference)
    // must not cause onboarding to nag the same account on the next sign-in.
    await controller.api.clearTokens();
    await controller.api.useTokens(tokens);
    await tester.pumpWidget(app(const ValueKey(2)));
    await tester.pumpAndSettle();
    expect(find.text('Enable notifications?'), findsNothing);
    expect(find.text('Chat'), findsOneWidget);
  });

  testWidgets(
      'push onboarding waits for consent and keeps setup errors visible',
      (tester) async {
    addTearDown(tester.view.resetPhysicalSize);
    addTearDown(tester.view.resetDevicePixelRatio);
    tester.view.devicePixelRatio = 1;
    String? clipboard;
    tester.binding.defaultBinaryMessenger.setMockMethodCallHandler(
      SystemChannels.platform,
      (call) async {
        if (call.method == 'Clipboard.setData') {
          clipboard = (call.arguments as Map)['text'] as String;
        }
        return null;
      },
    );
    addTearDown(() => tester.binding.defaultBinaryMessenger
        .setMockMethodCallHandler(SystemChannels.platform, null));
    final user = fixtureUser();
    final controller = await fixtureController(
      fixtureGuild(user),
      user,
      [],
      pushService: PushService.test(firebaseSetup: Completer<void>().future),
    );
    await controller.api.useTokens(SessionTokens(
      instance: Domain('chat.example'),
      userRef: user.ref,
      accessToken: 'access',
      refreshToken: 'refresh',
    ));
    controller.state = controller.state.copyWith(phase: SessionPhase.ready);
    await tester.pumpWidget(ProviderScope(
      overrides: [mobileControllerProvider.overrideWith((ref) => controller)],
      child: const MaterialApp(home: PushOnboarding(child: Scaffold())),
    ));
    await tester.pumpAndSettle();
    await tester.pump(const Duration(seconds: 31));
    expect(find.textContaining('notification service did not finish starting'),
        findsNothing);
    await tester.tap(find.text('Enable notifications'));
    await tester.pump();
    expect(find.text('Please wait…'), findsOneWidget);
    await tester.pump(const Duration(seconds: 31));
    await tester.pumpAndSettle();
    expect(find.textContaining('notification service did not finish starting'),
        findsOneWidget);
    expect(await controller.api.pushOptInChoice(), isNull);
    for (final size in [const Size(390, 844), const Size(1280, 900)]) {
      tester.view.physicalSize = size;
      await tester.pumpAndSettle();
      final copy = find.text('Copy diagnostics');
      await tester.ensureVisible(copy);
      await tester.pumpAndSettle();
      expect(copy, findsOneWidget);
      final bounds = tester.getRect(copy);
      expect(bounds.left, greaterThanOrEqualTo(0));
      expect(bounds.right, lessThanOrEqualTo(size.width));
      expect(bounds.bottom, lessThanOrEqualTo(size.height));
      expect(tester.takeException(), isNull);
    }
    await tester.tap(find.text('Copy diagnostics'));
    await tester.pumpAndSettle();
    expect(find.text('Diagnostics copied'), findsOneWidget);
    expect(clipboard, controller.pushSetupDiagnostics);
    expect(clipboard, contains('Step: permission'));
    expect(clipboard, contains('Error code: PUSH_PROVIDER_TIMEOUT'));
    expect(clipboard, isNot(contains('access')));
    expect(clipboard, isNot(contains('refresh')));
    await tester.tap(find.text('Not now'));
    await tester.pumpAndSettle();
    expect(find.byType(AlertDialog), findsNothing);
  });

  for (final enabled in [false, true]) {
    testWidgets('push onboarding respects existing opt-in choice $enabled',
        (tester) async {
      final user = fixtureUser();
      final controller = await fixtureController(
        fixtureGuild(user),
        user,
        [],
        pushService: PushService.test(firebaseReady: false),
      );
      await controller.api.useTokens(SessionTokens(
        instance: Domain('chat.example'),
        userRef: user.ref,
        accessToken: 'access',
        refreshToken: 'refresh',
      ));
      controller.state = controller.state.copyWith(phase: SessionPhase.ready);
      await controller.api.savePushOptIn(enabled);
      await tester.pumpWidget(ProviderScope(
        overrides: [mobileControllerProvider.overrideWith((ref) => controller)],
        child: const MaterialApp(home: PushOnboarding(child: Scaffold())),
      ));
      await tester.pumpAndSettle();
      expect(find.byType(AlertDialog), findsNothing);
      expect(await controller.api.pushOptInChoice(), enabled);
    });
  }

  testWidgets(
      'push setup shows progress, rejects duplicate taps, and reports a stalled provider',
      (tester) async {
    tester.view.physicalSize = const Size(840, 10000);
    tester.view.devicePixelRatio = 2;
    addTearDown(tester.view.resetPhysicalSize);
    addTearDown(tester.view.resetDevicePixelRatio);
    final user = fixtureUser();
    final controller = await fixtureController(
      fixtureGuild(user),
      user,
      [],
      pushService: PushService.test(firebaseSetup: Completer<void>().future),
    );
    await controller.api.useTokens(SessionTokens(
        instance: user.ref.domain,
        userRef: user.ref,
        accessToken: 'access',
        refreshToken: 'refresh'));
    controller.state = MobileState(phase: SessionPhase.ready, user: user);
    await tester.pumpWidget(ProviderScope(
      overrides: [mobileControllerProvider.overrideWith((ref) => controller)],
      child: MaterialApp(
        theme: kaedeTheme(),
        home: const Scaffold(body: SettingsScreen()),
      ),
    ));
    await tester.pumpAndSettle();
    await tester.tap(find.text('Enable background notifications'));
    await tester.pump();
    expect(find.text('Enabling notifications…'), findsOneWidget);
    final button = find.widgetWithText(FilledButton, 'Enabling notifications…');
    expect(tester.widget<FilledButton>(button).onPressed, isNull);
    await tester.pump(const Duration(seconds: 31));
    await tester.pumpAndSettle();
    expect(
        find.descendant(
            of: find.byType(SnackBar),
            matching: find.textContaining(
                'notification service did not finish starting')),
        findsOneWidget);
    expect(find.text('Enable background notifications'), findsOneWidget);
    expect(find.text('Copy diagnostics'), findsOneWidget);
    expect(tester.takeException(), isNull);
  });

  for (final enabled in [false, true]) {
    testWidgets('notification controls reflect saved opt-in $enabled',
        (tester) async {
      tester.view.physicalSize = const Size(840, 10000);
      tester.view.devicePixelRatio = 2;
      addTearDown(tester.view.resetPhysicalSize);
      addTearDown(tester.view.resetDevicePixelRatio);
      const channel = MethodChannel('chat.kaede.mobile/push_state');
      tester.binding.defaultBinaryMessenger
          .setMockMethodCallHandler(channel, (_) async => null);
      addTearDown(() => tester.binding.defaultBinaryMessenger
          .setMockMethodCallHandler(channel, null));
      final user = fixtureUser();
      final controller = await fixtureController(fixtureGuild(user), user, []);
      await controller.api.savePushOptIn(enabled);
      await tester.pumpWidget(ProviderScope(
        overrides: [mobileControllerProvider.overrideWith((ref) => controller)],
        child: MaterialApp(
            theme: kaedeTheme(), home: const Scaffold(body: SettingsScreen())),
      ));
      await tester.pumpAndSettle();
      final label = enabled
          ? 'Background notifications are enabled.'
          : 'Enable background notifications';
      final enable = find.widgetWithText(FilledButton, label);
      expect(tester.widget<FilledButton>(enable).onPressed == null, enabled);
      final disable = find.ancestor(
          of: find.text('Disable background notifications'),
          matching: find.byType(SettingsRow));
      expect(tester.widget<SettingsRow>(disable).onTap == null, !enabled);
      if (enabled) {
        await tester.tap(find.text('Disable background notifications'));
        await tester.pumpAndSettle();
        expect(await controller.api.pushOptedIn(), isFalse);
        expect(tester.widget<SettingsRow>(disable).onTap, isNull);
        expect(find.byType(SnackBar), findsOneWidget);
      }
    });
  }

  testWidgets('account settings renders Discord-style sections',
      (tester) async {
    // Tall canvas so every section builds without lazy culling; this is a
    // structural check, not a pixel check.
    tester.view.physicalSize = const Size(840, 10000);
    tester.view.devicePixelRatio = 2.0;
    addTearDown(tester.view.resetPhysicalSize);
    addTearDown(tester.view.resetDevicePixelRatio);

    final user = fixtureUser();
    final requestLog = <Map<String, Object?>>[];
    final controller =
        await fixtureController(fixtureGuild(user), user, requestLog);

    await controller.api.savePushOptIn(false);

    await tester.pumpWidget(ProviderScope(
      overrides: [
        mobileControllerProvider.overrideWith((ref) => controller),
      ],
      child: MaterialApp(
        theme: kaedeTheme(),
        home: const Scaffold(body: SettingsScreen()),
      ),
    ));
    await tester.pumpAndSettle();
    expect(tester.takeException(), isNull);

    expect(
        tester
            .widget<FilledButton>(
                find.widgetWithText(FilledButton, 'Save profile'))
            .onPressed,
        isNull);
    expect(find.text('Delete all content'), findsOneWidget);
    expect(find.text('Delete account'), findsOneWidget);
    await tester.tap(find.text('Delete account'));
    await tester.pumpAndSettle();
    expect(find.text('Permanently delete account?'), findsOneWidget);
    await tester.tap(find.text('Continue'));
    await tester.pumpAndSettle();
    expect(find.text('Type DELETE to confirm'), findsOneWidget);
    expect(tester.takeException(), isNull);
    await tester.tap(find.text('Cancel'));
    await tester.pumpAndSettle();
    expect(
        requestLog.where((request) =>
            request['method'] == 'DELETE' &&
            request['path'] == '/api/v1/users/@me'),
        isEmpty);

    // Sessions load through the repository and expose their sign-out actions.
    await tester.scrollUntilVisible(find.text('Kaede Desktop'), 400,
        scrollable: find.byType(Scrollable).first);
    expect(find.text('Kaede Desktop'), findsOneWidget);
    expect(find.text('Pixel 9 (Android)'), findsOneWidget);

    // Tapping the direct-message toggle saves the notification preference.
    await tester.scrollUntilVisible(find.text('Direct messages'), -400,
        scrollable: find.byType(Scrollable).first);
    await tester.tap(find.text('Direct messages'));
    await tester.pumpAndSettle();
    expect(tester.takeException(), isNull);

    expect(requestLog.where((request) {
      final data = request['data'];
      return request['method'] == 'PATCH' &&
          request['path'] == '/api/v1/users/@me/settings' &&
          data is Map &&
          data['notification_settings'] is Map &&
          (data['notification_settings'] as Map)['direct_messages'] == false;
    }), hasLength(1));

    expect(await controller.api.pushOptedIn(), isFalse);
    expect(
        requestLog.where((request) =>
            request['method'] == 'POST' &&
            '${request['path']}'.contains('push')),
        isEmpty);

    await tester.tap(find.text('Age-restricted commands in direct messages'));
    await tester.pumpAndSettle();
    expect(
      requestLog.where((request) {
        final data = request['data'];
        return request['method'] == 'PATCH' &&
            request['path'] == '/api/v1/users/@me/settings' &&
            data is Map &&
            data['age_restricted_dm_commands_enabled'] == true;
      }),
      hasLength(1),
    );
    await tester.tap(find.text('Share my language with bots and apps'));
    await tester.pumpAndSettle();
    expect(tester.takeException(), isNull);
    expect(requestLog.where((request) {
      final data = request['data'];
      return request['method'] == 'PATCH' &&
          request['path'] == '/api/v1/users/@me/settings' &&
          data is Map &&
          data['share_locale_with_bots'] == false;
    }), hasLength(1));
  });

  testWidgets('suspended authorized app is unavailable and remains revocable',
      (tester) async {
    tester.view.physicalSize = const Size(840, 10000);
    tester.view.devicePixelRatio = 2.0;
    addTearDown(tester.view.resetPhysicalSize);
    addTearDown(tester.view.resetDevicePixelRatio);

    final user = fixtureUser();
    final requestLog = <Map<String, Object?>>[];
    final controller = await fixtureController(
      fixtureGuild(user),
      user,
      requestLog,
      applicationInstallations: _suspendedApplicationInstallationsPayload,
    );

    await tester.pumpWidget(ProviderScope(
      overrides: [
        mobileControllerProvider.overrideWith((ref) => controller),
      ],
      child: MaterialApp(
        theme: kaedeTheme(),
        home: const Scaffold(body: SettingsScreen()),
      ),
    ));
    await tester.pumpAndSettle();

    expect(
        find.text('Suspended · Unavailable · Guilds · Private conversations'),
        findsOneWidget);
    await tester.ensureVisible(find.text('Tasks'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('Tasks'));
    await tester.pumpAndSettle();

    expect(find.text('SUSPENDED · UNAVAILABLE'), findsOneWidget);
    expect(find.text('Commands unavailable'), findsOneWidget);
    expect(
      find.text(suspendedUserApplicationExplanation),
      findsOneWidget,
    );

    final contextToggles = tester
        .widgetList<CheckboxListTile>(find.byType(CheckboxListTile))
        .toList(growable: false);
    expect(contextToggles, hasLength(3));
    expect(contextToggles.every((tile) => tile.onChanged == null), isTrue);
    expect(
      tester
          .widget<FilledButton>(
            find.widgetWithText(FilledButton, 'Save command access'),
          )
          .onPressed,
      isNull,
    );
    expect(
      tester
          .widget<TextButton>(find.widgetWithText(TextButton, 'Revoke app'))
          .onPressed,
      isNotNull,
    );

    await tester.tap(find.widgetWithText(TextButton, 'Revoke app'));
    await tester.pumpAndSettle();
    expect(find.text('Revoke Tasks?'), findsOneWidget);
    await tester.tap(find.widgetWithText(FilledButton, 'Revoke'));
    await tester.pumpAndSettle();

    expect(
      requestLog.where((request) =>
          request['method'] == 'DELETE' &&
          request['path'] == '/api/v1/users/@me/application-installations/10'),
      hasLength(1),
    );
    expect(
      requestLog.where((request) =>
          request['method'] == 'PATCH' &&
          request['path'] == '/api/v1/users/@me/application-installations/10'),
      isEmpty,
    );
  });

  testWidgets('onboarding requires rules and answers at phone and tablet sizes',
      (tester) async {
    final fontLoader = FontLoader('Inter')
      ..addFont(rootBundle.load('assets/fonts/Inter-Regular.ttf'));
    await fontLoader.load();
    final iconLoader = FontLoader('MaterialIcons')
      ..addFont(rootBundle.load('fonts/MaterialIcons-Regular.otf'));
    await iconLoader.load();
    final user = fixtureUser();
    final guild = fixtureGuild(user);
    final log = <Map<String, Object?>>[];
    final controller = await fixtureController(guild, user, log, onboarding: {
      'can_manage': true,
      'needs_rules': true,
      'needs_onboarding': true,
      'state': <String, Object?>{},
      'config': {
        'enabled': true,
        'revision': 1,
        'rules_revision': 1,
        'welcome': 'Find your people and make yourself at home.',
        'rules': ['Be kind and respect everyone.'],
        'default_channel_ids': <String>[],
        'questions': [
          {
            'id': 'interests',
            'title': 'What brings you here?',
            'description': 'Choose a place to start.',
            'required': true,
            'multiple': false,
            'before_join': true,
            'options': [
              {
                'id': 'games',
                'title': 'Gaming',
                'description': 'Find your next party.',
                'emoji': '',
                'role_ids': <String>[],
                'channel_ids': <String>[]
              }
            ]
          }
        ],
        'guide': <Object?>[]
      }
    });
    tester.view.physicalSize = const Size(390, 844);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.resetPhysicalSize);
    addTearDown(tester.view.resetDevicePixelRatio);
    await tester.pumpWidget(ProviderScope(
        overrides: [mobileControllerProvider.overrideWith((ref) => controller)],
        child: MaterialApp(
            theme: kaedeTheme(), home: OnboardingScreen(guild: guild))));
    await tester.pumpAndSettle();
    expect(tester.takeException(), isNull);
    await tester.tap(find.text('Continue'));
    await tester.pumpAndSettle();
    expect(
        tester
            .widget<FilledButton>(find.widgetWithText(FilledButton, 'Continue'))
            .onPressed,
        isNull);
    await tester.tap(find.byType(CheckboxListTile));
    await tester.pumpAndSettle();
    await tester.tap(find.text('Continue'));
    await tester.pumpAndSettle();
    expect(
        tester
            .widget<FilledButton>(find.widgetWithText(FilledButton, 'Continue'))
            .onPressed,
        isNull);
    await tester.tap(find.text('Gaming'));
    await tester.pumpAndSettle();
    expect(
        tester
            .widget<FilledButton>(find.widgetWithText(FilledButton, 'Continue'))
            .onPressed,
        isNotNull);
    for (final size in [const Size(320, 640), const Size(1000, 900)]) {
      tester.view.physicalSize = size;
      await tester.pumpAndSettle();
      expect(tester.takeException(), isNull);
    }
    expect(log.where((request) => request['method'] == 'PUT'), isEmpty);
    tester.view.physicalSize = const Size(390, 844);
    await tester.pumpWidget(ProviderScope(
        overrides: [mobileControllerProvider.overrideWith((ref) => controller)],
        child: MaterialApp(
            theme: kaedeTheme(),
            home: OnboardingScreen(
                key: const ValueKey('admin'), guild: guild, admin: true))));
    await tester.pumpAndSettle();
    await tester.tap(find.widgetWithText(ChoiceChip, '3. Questions'));
    await tester.pumpAndSettle();
    expect(find.text('Customization questions'), findsOneWidget);
    expect(find.text('Server rules'), findsNothing);
    expect(tester.takeException(), isNull);
    await tester.tap(find.text('Preview'));
    await tester.pumpAndSettle();
    expect(find.text('Welcome to Kaede Guild'), findsOneWidget);
    expect(tester.takeException(), isNull);
  });

  for (final owner in [false, true]) {
    testWidgets(
        'guild profile role visibility and editing as ${owner ? 'owner' : 'member'}',
        (tester) async {
      final user = fixtureUser();
      final target = fixtureRemoteAuditActor();
      final guild = KaedeGuild.fromJson(
          fixtureGuild(owner ? user : fixturePagedAuditActor(200)).toJson()
            ..['permissions'] = '${Permission.viewChannel}');
      final requests = <Map<String, Object?>>[];
      final controller = await fixtureController(guild, user, requests);
      controller.state = controller.currentState.copyWith(guilds: [guild]);
      await tester.pumpWidget(ProviderScope(
        overrides: [mobileControllerProvider.overrideWith((ref) => controller)],
        child: MaterialApp(
            theme: kaedeTheme(),
            home: Scaffold(
              body:
                  GuildMemberProfileSection(guildRef: guild.ref, user: target),
            )),
      ));
      addTearDown(() => tester.binding.setSurfaceSize(null));
      for (final width in [320.0, 1024.0]) {
        await tester.binding.setSurfaceSize(Size(width, 740));
        await tester.pumpAndSettle();
        expect(find.widgetWithText(Chip, 'Moderator'), findsOneWidget);
        for (final action in ['Manage roles', 'Timeout', 'Kick', 'Ban']) {
          expect(find.text(action), owner ? findsOneWidget : findsNothing);
        }
        expect(tester.takeException(), isNull);
      }
      if (owner) {
        await tester.tap(find.text('Manage roles'));
        await tester.pumpAndSettle();
        await tester.tap(find.widgetWithText(CheckboxListTile, 'Member'));
        await tester.pump();
        await tester.tap(find.text('Save'));
        await tester.pumpAndSettle();
        expect(find.widgetWithText(Chip, 'Member'), findsOneWidget);
        final write =
            requests.singleWhere((request) => request['method'] == 'PUT');
        expect(write['path'],
            '/api/v1/guilds/${guild.ref.wire}/members/${target.ref.wire}/roles');
        expect(
            (write['data'] as Map)['role_ids'], unorderedEquals(['21', '22']));
      }
    });
  }

  testWidgets('guild settings renders Discord-style list and tabs',
      (tester) async {
    // Tall canvas so the tab panels build without lazy culling.
    tester.view.physicalSize = const Size(840, 10000);
    tester.view.devicePixelRatio = 2.0;
    addTearDown(tester.view.resetPhysicalSize);
    addTearDown(tester.view.resetDevicePixelRatio);

    final user = fixtureUser();
    final guild = fixtureGuild(user);
    final requestLog = <Map<String, Object?>>[];
    final controller = await fixtureController(guild, user, requestLog);

    await tester.pumpWidget(ProviderScope(
      overrides: [
        mobileControllerProvider.overrideWith((ref) => controller),
      ],
      child: MaterialApp(
        theme: kaedeTheme(),
        home: GuildManagementScreen(guild: guild),
      ),
    ));
    await tester.pumpAndSettle();
    expect(tester.takeException(), isNull);

    // The flat section list with the guild identity header.
    expect(find.text('Kaede Guild'), findsWidgets);

    // Overview tab: flat panels, uppercase headers, save button.
    await tester.tap(find.text('Overview').last);
    await tester.pumpAndSettle();
    expect(tester.takeException(), isNull);
    expect(find.text('Federated message history'), findsOneWidget);
    expect(find.text('Delete guild'), findsOneWidget);

    await tester.pageBack();
    await tester.pumpAndSettle();

    // Channels tab: flat reorderable rows on the settings surface.
    await tester.tap(find.text('Channels').last);
    await tester.pumpAndSettle();
    expect(tester.takeException(), isNull);
    expect(find.text('Community'), findsOneWidget);
    expect(find.text('general'), findsOneWidget);
    expect(find.text('announcements'), findsOneWidget);
    expect(find.text('Lounge'), findsOneWidget);
    expect(find.text('Create channel'), findsOneWidget);

    // Lounge has no category yet, so its row shows the no-category summary.

    // Row menu offers "Move to category" and the category row offers a + to
    // create a channel inside it.
    expect(
      find.byTooltip('Add a channel to this category'),
      findsOneWidget,
    );
    await tester.tap(find.byIcon(Icons.more_vert).last);
    await tester.pumpAndSettle();
    expect(find.text('Move to category'), findsWidgets);

    // Scope category choices to the opened modal sheet.
    await tester.tap(find.text('Move to category').last);
    await tester.pumpAndSettle();
    expect(tester.takeException(), isNull);
    final choiceSheet = find.byType(BottomSheet);
    expect(choiceSheet, findsOneWidget);
    expect(find.text('No category'), findsOneWidget);
    expect(
      find.descendant(of: choiceSheet, matching: find.text('Community')),
      findsOneWidget,
    );

    // Move Lounge into Community; the row re-parents and the batch reorder
    // carries the new parent to the API.
    await tester.tap(
      find.descendant(of: choiceSheet, matching: find.text('Community')),
    );
    await tester.pumpAndSettle();
    expect(tester.takeException(), isNull);

    final reorder = requestLog
        .where((request) =>
            request['method'] == 'PATCH' &&
            request['path'] == '/api/v1/guilds/1@chat.example/channels')
        .toList();
    expect(reorder, isNotEmpty);
    final positions =
        (reorder.last['data'] as Map<Object?, Object?>)['channels']! as List;
    final lounge = positions
        .whereType<Map<Object?, Object?>>()
        .firstWhere((item) => item['id'] == '14');
    expect(lounge['parent_id'], '11');

    // The per-category + opens the editor pinned to that category.
    await tester.tap(
      find.byTooltip('Add a channel to this category'),
    );
    await tester.pumpAndSettle();
    expect(tester.takeException(), isNull);
    expect(find.text('Create a channel'), findsOneWidget);
    // The editor's Category dropdown is preselected to the category whose
    // + button opened it.
    expect(
      find.descendant(
        of: find.byKey(const ValueKey('channel-category-field')),
        matching: find.text('Community'),
      ),
      findsOneWidget,
    );
    await tester.tap(find.byTooltip('Close'));
    await tester.pumpAndSettle();
  });

  testWidgets('guild audit renders readable, expandable event details',
      (tester) async {
    final semantics = tester.ensureSemantics();
    tester.view.physicalSize = const Size(840, 2400);
    tester.view.devicePixelRatio = 2.0;
    addTearDown(tester.view.resetPhysicalSize);
    addTearDown(tester.view.resetDevicePixelRatio);

    final user = fixtureUser();
    final guild = fixtureGuild(user);
    final requestLog = <Map<String, Object?>>[];
    final controller = await fixtureController(guild, user, requestLog);

    await tester.pumpWidget(ProviderScope(
      overrides: [
        mobileControllerProvider.overrideWith((ref) => controller),
      ],
      child: MaterialApp(
        theme: kaedeTheme(),
        home: GuildManagementScreen(guild: guild),
      ),
    ));
    await tester.pumpAndSettle();
    await tester.scrollUntilVisible(find.text('Audit'), 400,
        scrollable: find.byType(Scrollable).first);
    await tester.tap(find.text('Audit'));
    await tester.pumpAndSettle();

    expect(tester.takeException(), isNull);
    expect(find.text('All members'), findsOneWidget);
    expect(find.text('All actions'), findsOneWidget);
    expect(
      find.bySemanticsLabel(RegExp('Filter audit log by actor')),
      findsOneWidget,
    );
    expect(find.textContaining(RegExp(r'Kaede.*updated.*#general')),
        findsOneWidget);
    expect(find.textContaining(RegExp(r'Kaede.*created.*@Moderator')),
        findsOneWidget);
    expect(find.text('11'), findsNothing);

    await tester.tap(
      find.descendant(
        of: find.byType(ExpansionTile).first,
        matching: find.byType(ListTile),
      ),
    );
    await tester.pumpAndSettle();
    expect(
        find.textContaining('Keep the welcome channel calm'), findsOneWidget);
    expect(
        find.textContaining(
            RegExp(r'rate limit per user', caseSensitive: false)),
        findsOneWidget);

    // Action filtering is authoritative: both the Discord-style action code
    // and Kaede's disambiguating target type are sent to the server. The
    // selection remains active when the user refreshes the current page.
    await tester.tap(find.text('All actions'));
    await tester.pumpAndSettle();
    final channelUpdatedOption = find.descendant(
      of: find.byType(PopupMenuItem<String>),
      matching: find.text('Channel updated'),
    );
    expect(channelUpdatedOption, findsOneWidget);
    await tester.tap(channelUpdatedOption);
    await tester.pumpAndSettle();

    List<Map<String, Object?>> auditRequests() => requestLog
        .where((request) =>
            request['path'] == '/api/v1/guilds/1@chat.example/audit-logs')
        .toList();
    expect(
      auditRequests().last['query'],
      <String, Object?>{
        'limit': 50,
        'action_type': 11,
        'target_type': 'channel',
      },
    );

    await tester.tap(find.text('All members'));
    await tester.pumpAndSettle();
    expect(
      find.byKey(const ValueKey('audit-actor-picker')),
      findsOneWidget,
    );
    await tester.enterText(
      find.byKey(const ValueKey('audit-actor-query')),
      'Remote',
    );
    await tester.pump(const Duration(milliseconds: 350));
    await tester.pumpAndSettle();
    final remoteActor = find.byKey(
      const ValueKey('audit-actor-101@remote.example'),
    );
    expect(remoteActor, findsOneWidget);
    expect(find.text('Remote Moderator'), findsOneWidget);
    await tester.tap(remoteActor);
    await tester.pumpAndSettle();

    final memberSearches = requestLog
        .where((request) =>
            request['path'] == '/api/v1/guilds/1@chat.example/members' &&
            (request['query'] as Map<Object?, Object?>)['query'] == 'Remote')
        .toList();
    expect(memberSearches, hasLength(1));
    expect(memberSearches.single['query'], <String, Object?>{
      'limit': 100,
      'query': 'Remote',
    });
    expect(
      auditRequests().last['query'],
      <String, Object?>{
        'limit': 50,
        'user_id': '101@remote.example',
        'action_type': 11,
        'target_type': 'channel',
      },
    );

    // A departed actor need not still appear in member search. An exact,
    // canonical federated reference remains selectable and is sent unchanged.
    await tester.tap(find.byKey(const ValueKey('audit-actor-filter')));
    await tester.pumpAndSettle();
    await tester.enterText(
      find.byKey(const ValueKey('audit-actor-query')),
      '777@departed.example',
    );
    await tester.pump();
    final departedActor = find.byKey(
      const ValueKey('audit-actor-777@departed.example'),
    );
    expect(departedActor, findsOneWidget);
    expect(find.text('Use 777@departed.example'), findsOneWidget);
    await tester.tap(departedActor);
    await tester.pumpAndSettle();
    expect(
      auditRequests().last['query'],
      <String, Object?>{
        'limit': 50,
        'user_id': '777@departed.example',
        'action_type': 11,
        'target_type': 'channel',
      },
    );

    final requestsBeforeRefresh = auditRequests().length;
    final refreshButton = find.byTooltip('Refresh audit log');
    await tester.ensureVisible(refreshButton);
    await tester.tap(refreshButton);
    await tester.pumpAndSettle();
    expect(auditRequests(), hasLength(requestsBeforeRefresh + 1));
    expect(
      auditRequests().last['query'],
      <String, Object?>{
        'limit': 50,
        'user_id': '777@departed.example',
        'action_type': 11,
        'target_type': 'channel',
      },
    );
    expect(find.text('Channel updated'), findsWidgets);
    semantics.dispose();
  });

  testWidgets('guild audit actor search debounces and paginates',
      (tester) async {
    tester.view.physicalSize = const Size(840, 2400);
    tester.view.devicePixelRatio = 2.0;
    addTearDown(tester.view.resetPhysicalSize);
    addTearDown(tester.view.resetDevicePixelRatio);

    final user = fixtureUser();
    final guild = fixtureGuild(user);
    final requestLog = <Map<String, Object?>>[];
    final controller = await fixtureController(guild, user, requestLog);

    await tester.pumpWidget(ProviderScope(
      overrides: [
        mobileControllerProvider.overrideWith((ref) => controller),
      ],
      child: MaterialApp(
        theme: kaedeTheme(),
        home: GuildManagementScreen(guild: guild),
      ),
    ));
    await tester.pumpAndSettle();
    await tester.scrollUntilVisible(find.text('Audit'), 400,
        scrollable: find.byType(Scrollable).first);
    await tester.tap(find.text('Audit'));
    await tester.pumpAndSettle();
    await tester.tap(find.byKey(const ValueKey('audit-actor-filter')));
    await tester.pumpAndSettle();

    List<Map<String, Object?>> pagedRequests() => requestLog
        .where((request) =>
            request['path'] == '/api/v1/guilds/1@chat.example/members' &&
            (request['query'] as Map<Object?, Object?>)['query'] == 'Paged')
        .toList();

    await tester.enterText(
      find.byKey(const ValueKey('audit-actor-query')),
      'Paged',
    );
    await tester.pump(const Duration(milliseconds: 250));
    expect(pagedRequests(), isEmpty);
    await tester.pump(const Duration(milliseconds: 100));
    await tester.pumpAndSettle();
    expect(pagedRequests(), hasLength(1));
    expect(pagedRequests().single['query'], <String, Object?>{
      'limit': 100,
      'query': 'Paged',
    });

    final picker = find.byKey(const ValueKey('audit-actor-picker'));
    for (var attempt = 0;
        attempt < 20 && pagedRequests().length == 1;
        attempt += 1) {
      await tester.drag(picker, const Offset(0, -600));
      await tester.pumpAndSettle();
    }
    expect(pagedRequests(), hasLength(2));
    expect(pagedRequests().last['query'], <String, Object?>{
      'limit': 100,
      'query': 'Paged',
      'after': '299@chat.example',
    });
    final member = find.text('Paged member 300');
    await tester.scrollUntilVisible(member, 400,
        scrollable: find
            .descendant(of: picker, matching: find.byType(Scrollable))
            .first);
    await tester.tap(member);
    await tester.pumpAndSettle();
    expect(
        requestLog
            .where((request) =>
                request['path'] == '/api/v1/guilds/1@chat.example/audit-logs')
            .last['query'],
        containsPair('user_id', '300@chat.example'));
  });

  testWidgets('expression creators can upload and maintain only their own',
      (tester) async {
    tester.view.physicalSize = const Size(840, 2600);
    tester.view.devicePixelRatio = 2.0;
    addTearDown(tester.view.resetPhysicalSize);
    addTearDown(tester.view.resetDevicePixelRatio);

    final user = fixtureUser();
    final guildJson = fixtureGuild(user).toJson()
      ..['owner_id'] = '999'
      ..['permissions'] = '${Permission.createGuildExpressions}';
    final guild = KaedeGuild.fromJson(guildJson);
    final controller =
        await fixtureController(guild, user, <Map<String, Object?>>[]);

    await tester.pumpWidget(ProviderScope(
      overrides: [
        mobileControllerProvider.overrideWith((ref) => controller),
      ],
      child: MaterialApp(
        theme: kaedeTheme(),
        home: GuildManagementScreen(guild: guild),
      ),
    ));
    await tester.pumpAndSettle();

    await tester.tap(find.text('Emoji'));
    await tester.pumpAndSettle();
    expect(find.byKey(const ValueKey('emoji-actions-50@chat.example')),
        findsOneWidget);
    expect(find.byKey(const ValueKey('emoji-actions-51@chat.example')),
        findsNothing);
    expect(find.text('Upload emoji'), findsOneWidget);
    await tester.pageBack();
    await tester.pumpAndSettle();

    await tester.tap(find.text('Stickers'));
    // Sticker placeholders may keep an image-frame callback scheduled under
    // the test binding's blocked network client, so advance the route and
    // repository futures explicitly instead of waiting for a global settle.
    await tester.pump();
    await tester.pump(const Duration(milliseconds: 500));
    await tester.pump();
    expect(find.byKey(const ValueKey('sticker-actions-60@chat.example')),
        findsOneWidget);
    expect(find.byKey(const ValueKey('sticker-actions-61@chat.example')),
        findsNothing);
    expect(find.text('Create sticker'), findsOneWidget);
    await tester.pageBack();
    await tester.pump();
    await tester.pump(const Duration(milliseconds: 500));

    await tester.tap(find.text('Soundboard'));
    await tester.pumpAndSettle();
    expect(find.byKey(const ValueKey('soundboard-actions-70@chat.example')),
        findsOneWidget);
    expect(find.byKey(const ValueKey('soundboard-actions-71@chat.example')),
        findsNothing);
    expect(find.text('Upload sound'), findsOneWidget);
    expect(tester.takeException(), isNull);
  });

  testWidgets('emoji manager controls', (tester) async {
    tester.view.physicalSize = const Size(840, 1800);
    tester.view.devicePixelRatio = 2.0;
    addTearDown(tester.view.resetPhysicalSize);
    addTearDown(tester.view.resetDevicePixelRatio);

    final user = fixtureUser();
    final guildJson = fixtureGuild(user).toJson()
      ..['owner_id'] = '999'
      ..['permissions'] = '${Permission.manageGuildExpressions}';
    final guild = KaedeGuild.fromJson(guildJson);
    final controller =
        await fixtureController(guild, user, <Map<String, Object?>>[]);

    await tester.pumpWidget(ProviderScope(
      overrides: [
        mobileControllerProvider.overrideWith((ref) => controller),
      ],
      child: MaterialApp(
        theme: kaedeTheme(),
        home: GuildManagementScreen(guild: guild),
      ),
    ));
    await tester.pumpAndSettle();
    await tester.tap(find.text('Emoji'));
    await tester.pumpAndSettle();

    expect(find.byKey(const ValueKey('emoji-actions-50@chat.example')),
        findsOneWidget);
    expect(find.byKey(const ValueKey('emoji-actions-51@chat.example')),
        findsOneWidget);
    expect(find.text('Upload emoji'), findsNothing);
    expect(tester.takeException(), isNull);
  });

  testWidgets('Soundboard playback alone does not expose management settings',
      (tester) async {
    tester.view.physicalSize = const Size(840, 1800);
    tester.view.devicePixelRatio = 2.0;
    addTearDown(tester.view.resetPhysicalSize);
    addTearDown(tester.view.resetDevicePixelRatio);

    final user = fixtureUser();
    final guildJson = fixtureGuild(user).toJson()
      ..['owner_id'] = '999'
      ..['permissions'] = '${Permission.useSoundboard}';
    final guild = KaedeGuild.fromJson(guildJson);
    final controller =
        await fixtureController(guild, user, <Map<String, Object?>>[]);

    await tester.pumpWidget(ProviderScope(
      overrides: [
        mobileControllerProvider.overrideWith((ref) => controller),
      ],
      child: MaterialApp(
        theme: kaedeTheme(),
        home: GuildManagementScreen(guild: guild),
      ),
    ));
    await tester.pumpAndSettle();

    expect(find.text('Soundboard'), findsNothing);
    expect(find.text('Emoji'), findsNothing);
    expect(find.text('Stickers'), findsNothing);
    expect(tester.takeException(), isNull);
  });
}
