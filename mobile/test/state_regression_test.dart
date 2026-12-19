import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:kaede_mobile/src/api/api_client.dart';
import 'package:kaede_mobile/src/app/message_store.dart';
import 'package:kaede_mobile/src/app/mobile_controller.dart';
import 'package:kaede_mobile/src/auth/session_vault.dart';
import 'package:kaede_mobile/src/core/refs.dart';
import 'package:kaede_mobile/src/domain/guild_navigation.dart';
import 'package:kaede_mobile/src/domain/models.dart';
import 'package:kaede_mobile/src/domain/rich_content.dart';
import 'package:kaede_mobile/src/features/auth/turnstile_challenge.dart';
import 'package:kaede_mobile/src/gateway/gateway_client.dart';
import 'package:kaede_mobile/src/protocol/generated.dart';
import 'package:kaede_mobile/src/storage/local_database.dart';
import 'package:web_socket_channel/io.dart';

void main() {
  test(
      'blocks use the full account identity and unblock does not restore friendship',
      () {
    final user = KaedeUser(
        ref: EntityRef.parse('30@remote.example'),
        username: 'member',
        handle: 'member@remote.example');
    final other = KaedeUser(
        ref: EntityRef.parse('30@other.example'),
        username: 'other',
        handle: 'other@other.example');
    final blocked = MobileState(relationships: [
      {'type': 'blocked', 'user': user.toJson()}
    ]);
    expect(blocked.isBlocked(user), isTrue);
    expect(blocked.isBlocked(other), isFalse);
    expect(blocked.isBlocked(null), isFalse);
    final message = KaedeMessage.fromJson({
      'id': '40',
      'origin_domain': 'remote.example',
      'channel_id': '50',
      'channel_domain': 'home.example',
      'author_id': '30',
      'author_domain': 'remote.example',
      'created_at': '2026-09-28T00:00:00Z',
    });
    expect(message.author, isNull);
    expect(blocked.isMessageBlocked(message), isTrue);
    final unblocked = blocked.copyWith(relationships: []);
    expect(unblocked.isMessageBlocked(message), isFalse);
    expect(unblocked.isBlocked(user), isFalse);
    expect(unblocked.relationships, isEmpty);
  });

  group('guild access revocation', () {
    test('canonical delete payload purges every retained guild projection', () {
      final guildRef = EntityRef.parse('10@guild.example');
      final channelRef = EntityRef.parse('11@guild.example');
      final threadRef = EntityRef.parse('12@guild.example');
      final otherGuildRef = EntityRef.parse('20@guild.example');
      final otherChannelRef = EntityRef.parse('21@guild.example');
      final user = KaedeUser(
        ref: EntityRef.parse('30@guild.example'),
        username: 'member',
        handle: '@member@guild.example',
      );
      final channel = KaedeChannel(
        ref: channelRef,
        guildRef: guildRef,
        type: ChannelType.text,
        position: 0,
        permissions: BigInt.zero,
      );
      final thread = KaedeChannel(
        ref: threadRef,
        guildRef: guildRef,
        parentRef: channelRef,
        type: ChannelType.publicThread,
        position: 1,
        permissions: BigInt.zero,
      );
      final otherChannel = KaedeChannel(
        ref: otherChannelRef,
        guildRef: otherGuildRef,
        type: ChannelType.text,
        position: 0,
        permissions: BigInt.zero,
      );
      KaedeMessage message(EntityRef ref) => KaedeMessage(
            ref: EntityRef(Snowflake('40'), ref.domain),
            channelRef: ref,
            authorRef: user.ref,
            createdAt: DateTime.utc(2026),
          );
      final response = MobileInteractionResponse(
        interactionRef: EntityRef.parse('50@guild.example'),
        responseRef: EntityRef.parse('51@guild.example'),
        invokerRef: user.ref,
        channelRef: channelRef,
        applicationRef: EntityRef.parse('52@guild.example'),
        responseGrantId: 'grant',
        revision: BigInt.one,
        operation: 'CREATE',
        expiresAt: DateTime.utc(2027),
        callbackType: 4,
      );
      final keptResponse = MobileInteractionResponse(
        interactionRef: EntityRef.parse('150@guild.example'),
        responseRef: EntityRef.parse('151@guild.example'),
        invokerRef: user.ref,
        channelRef: otherChannelRef,
        applicationRef: EntityRef.parse('52@guild.example'),
        responseGrantId: 'grant',
        revision: BigInt.one,
        operation: 'CREATE',
        expiresAt: DateTime.utc(2027),
        callbackType: 4,
      );
      final state = MobileState(
        phase: SessionPhase.ready,
        guilds: <KaedeGuild>[
          KaedeGuild(
            ref: guildRef,
            name: 'Removed',
            ownerRef: user.ref,
            permissions: BigInt.zero,
            unavailable: false,
            channels: <KaedeChannel>[channel],
          ),
          KaedeGuild(
            ref: otherGuildRef,
            name: 'Kept',
            ownerRef: user.ref,
            permissions: BigInt.zero,
            unavailable: false,
            channels: <KaedeChannel>[otherChannel],
          ),
        ],
        guildNavigation: GuildNavigation(items: <GuildNavigationItem>[
          GuildNavigationGuildItem(guildRef),
          GuildNavigationGuildItem(otherGuildRef),
        ]),
        threads: <KaedeChannel>[thread],
        selectedGuild: guildRef,
        selectedChannel: threadRef,
        messageStore: <EntityRef, List<KaedeMessage>>{
          channelRef: <KaedeMessage>[message(channelRef)],
          threadRef: <KaedeMessage>[message(threadRef)],
          otherChannelRef: <KaedeMessage>[message(otherChannelRef)],
        },
        drafts: <EntityRef, String>{
          channelRef: 'secret',
          otherChannelRef: 'keep draft'
        },
        loadingChannels: <EntityRef>{threadRef},
        channelsWithOlderMessages: <EntityRef>{channelRef},
        outbox: <OutboxItem>[
          OutboxItem(
            nonce: 'kept',
            channelRef: otherChannelRef.wire,
            payload: const <String, Object?>{},
            attempts: 0,
            state: 'pending',
            createdAt: DateTime.utc(2026),
          ),
          OutboxItem(
            nonce: 'removed',
            channelRef: channelRef.wire,
            payload: const <String, Object?>{},
            attempts: 0,
            state: 'pending',
            createdAt: DateTime.utc(2026),
          ),
        ],
        guildNotificationLevels: <String, String>{guildRef.wire: 'all'},
        guildNotificationSettings: <String, GuildNotificationSettings>{
          guildRef.wire: GuildNotificationSettings(
            guildId: guildRef.id.value,
            guildDomain: guildRef.domain.value,
            level: 'all',
            muted: true,
          ),
          otherGuildRef.wire: GuildNotificationSettings(
            guildId: otherGuildRef.id.value,
            guildDomain: otherGuildRef.domain.value,
            level: 'mentions',
          ),
        },
        guildPrivacySettings: <String, GuildPrivacySettings>{
          guildRef.wire: GuildPrivacySettings(
            guildId: guildRef.id.value,
            guildDomain: guildRef.domain.value,
            allowDirectMessages: false,
          ),
          otherGuildRef.wire: GuildPrivacySettings(
            guildId: otherGuildRef.id.value,
            guildDomain: otherGuildRef.domain.value,
            allowDirectMessages: true,
          ),
        },
        unreadCounts: <EntityRef, int>{channelRef: 1},
        mentionCounts: <EntityRef, int>{threadRef: 1},
        typingByChannel: <EntityRef, List<TypingParticipant>>{
          channelRef: <TypingParticipant>[
            TypingParticipant(
              user: user.ref,
              name: user.name,
              expiresAt: DateTime.utc(2027),
            ),
          ],
        },
        guildMembers: <EntityRef, List<GuildMember>>{
          guildRef: <GuildMember>[
            GuildMember(user: user, roleIds: const <String>[]),
          ],
        },
        selfModerationByGuild: <EntityRef, GuildSelfModerationStatus>{
          guildRef: GuildSelfModerationStatus(
            guildRef: guildRef,
            timedOut: true,
            timeoutIndefinite: true,
          ),
        },
        interactionResponses: <String, MobileInteractionResponse>{
          'response': response,
          'kept': keptResponse,
        },
        interactionRequests: <String, MobileInteractionRequest>{
          'request': (
            channel: channelRef,
            application: response.applicationRef,
            integrationType: null,
            interactionContext: null,
            encryptionChannel: null,
          ),
        },
        messageJump: MessageJumpRequest(
          channel: threadRef,
          message: EntityRef.parse('60@guild.example'),
          generation: 1,
        ),
        incomingCall: IncomingCall(
          call: EntityRef.parse('70@guild.example'),
          channel: channelRef,
          caller: user.ref,
          callerName: user.name,
        ),
      );

      expect(
        guildDeleteRef(const <String, Object?>{
          'id': '10',
          'origin_domain': 'guild.example',
        }),
        guildRef,
      );
      final purged = purgeDeletedGuildProjection(state, guildRef);
      expect(
          purged.guilds.map((guild) => guild.ref), <EntityRef>[otherGuildRef]);
      expect(purged.guildNavigation.items, hasLength(1));
      expect(purged.threads, isEmpty);
      expect(purged.messageStore.keys, <EntityRef>[otherChannelRef]);
      expect(purged.drafts, {otherChannelRef: 'keep draft'});
      expect(purged.loadingChannels, isEmpty);
      expect(purged.channelsWithOlderMessages, isEmpty);
      expect(purged.outbox.map((item) => item.nonce), ['kept']);
      expect(purged.guildNotificationLevels, isEmpty);
      expect(
        purged.guildNotificationSettings.keys,
        <String>[otherGuildRef.wire],
      );
      expect(purged.guildPrivacySettings.keys, <String>[otherGuildRef.wire]);
      expect(purged.unreadCounts, isEmpty);
      expect(purged.mentionCounts, isEmpty);
      expect(purged.typingByChannel, isEmpty);
      expect(purged.guildMembers, isEmpty);
      expect(purged.selfModerationByGuild, isEmpty);
      expect(purged.interactionResponses, {'kept': keptResponse});
      expect(purged.interactionRequests, isEmpty);
      expect(purged.selectedGuild, isNull);
      expect(purged.selectedChannel, isNull);
      expect(purged.messageJump, isNull);
      expect(purged.incomingCall, isNull);
    });
  });

  group('private self moderation status', () {
    test('parses per-guild notification mute expiry and privacy fallbacks', () {
      final guildRef = EntityRef.parse('10@guild.example');
      final otherRef = EntityRef.parse('11@guild.example');
      final timedMute = GuildNotificationSettings.fromJson(<String, Object?>{
        'guild_id': '10',
        'guild_domain': 'guild.example',
        'level': 'mentions',
        'muted': true,
        'mute_expires_at': '2030-01-02T03:04:00Z',
        'suppress_everyone': true,
        'suppress_roles': false,
        'mobile_push': false,
      });
      expect(timedMute.guildRef, guildRef);
      expect(timedMute.isMuted(DateTime.utc(2029)), isTrue);
      expect(timedMute.isMuted(DateTime.utc(2031)), isFalse);
      expect(timedMute.suppressEveryone, isTrue);
      expect(timedMute.mobilePush, isFalse);

      final indefinite = timedMute.copyWith(clearMuteExpiresAt: true);
      expect(indefinite.isMuted(DateTime.utc(2099)), isTrue);

      final privacy = GuildPrivacySettings.fromJson(<String, Object?>{
        'guild_id': '10',
        'guild_domain': 'guild.example',
        'allow_direct_messages': false,
      });
      final state = MobileState(
        defaultGuildDms: false,
        guildNotificationSettings: <String, GuildNotificationSettings>{
          guildRef.wire: timedMute,
        },
        guildPrivacySettings: <String, GuildPrivacySettings>{
          guildRef.wire: privacy.copyWith(allowDirectMessages: true),
        },
      );
      expect(state.allowsGuildDirectMessages(guildRef), isTrue);
      expect(state.allowsGuildDirectMessages(otherRef), isFalse);
      expect(state.isGuildMuted(guildRef, DateTime.utc(2029)), isTrue);
      expect(state.isGuildMuted(guildRef, DateTime.utc(2031)), isFalse);

      final patch = UserSettings.buildPatch(
        defaultGuildDms: false,
        applyDefaultGuildDmsToExisting: true,
      );
      expect(patch, <String, Object?>{
        'default_guild_dms': false,
        'apply_default_guild_dms_to_existing': true,
      });
    });

    test('parses composite guild identity and expires finite timeouts', () {
      final status = GuildSelfModerationStatus.fromJson(<String, Object?>{
        'guild_id': '10',
        'guild_domain': 'guild.example',
        'timed_out': true,
        'timeout_until': '2030-01-02T03:04:00Z',
        'timeout_indefinite': false,
        'reason': 'Repeated spam',
      });
      expect(status.guildRef.wire, '10@guild.example');
      expect(status.reason, 'Repeated spam');
      expect(status.detailsAvailable, isTrue);
      expect(status.activeAt(DateTime.utc(2029)), isTrue);
      expect(status.activeAt(DateTime.utc(2031)), isFalse);
    });

    test('marks rolling-upgrade timing fallback as non-authoritative', () {
      final status = GuildSelfModerationStatus.fromJson(<String, Object?>{
        'guild_id': '10',
        'guild_domain': 'guild.example',
        'timed_out': true,
        'timeout_until': '2030-01-02T03:04:00Z',
        'timeout_indefinite': false,
        'reason': null,
        'details_available': false,
      });
      expect(status.detailsAvailable, isFalse);
      expect(
        shouldRetrySelfModerationStatus(
          status,
          appActive: true,
          conversationPaneVisible: true,
          selectedGuild: status.guildRef,
        ),
        isTrue,
      );
      expect(
        shouldRetrySelfModerationStatus(
          status,
          appActive: false,
          conversationPaneVisible: true,
          selectedGuild: status.guildRef,
        ),
        isFalse,
      );
      expect(
        shouldRetrySelfModerationStatus(
          status,
          appActive: true,
          conversationPaneVisible: false,
          selectedGuild: status.guildRef,
        ),
        isFalse,
      );
    });

    test('requires the indefinite projection to omit a finite expiry', () {
      final status = GuildSelfModerationStatus.fromJson(<String, Object?>{
        'guild_id': '10',
        'guild_domain': 'guild.example',
        'timed_out': true,
        'timeout_until': null,
        'timeout_indefinite': true,
        'reason': null,
      });
      expect(status.activeAt(DateTime.utc(2031)), isTrue);
      final invalid = GuildSelfModerationStatus.fromJson(<String, Object?>{
        ...status.toJson(),
        'timeout_until': '2032-01-01T00:00:00Z',
      });
      expect(invalid.activeAt(DateTime.utc(2031)), isFalse);
    });
  });

  group('native security boundaries', () {
    test('bearer credentials are restricted to the home Kaede API', () {
      final instance = Domain('chat.example');
      for (final host in ['chat.example', 'objects.example']) {
        expect(
            shouldAttachKaedeAuthorization(
                Uri.parse('https://$host/media/remote.example/42/original'),
                instance),
            host == instance.value);
      }
      expect(
        shouldAttachKaedeAuthorization(
          Uri.parse('https://chat.example/api/v1/channels'),
          instance,
        ),
        isTrue,
      );
      expect(
        shouldAttachKaedeAuthorization(
          Uri.parse('https://chat.example/profile'),
          instance,
        ),
        isFalse,
      );
      expect(
        shouldAttachKaedeAuthorization(
          Uri.parse('https://objects.example/api/v1/channels'),
          instance,
        ),
        isFalse,
      );
    });

    test('native challenge cannot navigate its top-level provider page', () {
      final expected = Uri.parse(
        'https://chat.example/api/v1/auth/native-challenge'
        '?action=login&request_id=0123456789abcdef',
      );
      expect(isExpectedNativeChallenge(expected, expected), isTrue);
      final registration = expected.replace(queryParameters: {
        'action': 'kaede-register',
        'request_id': '0123456789abcdef',
        'native_registration': '2',
      });
      expect(isExpectedNativeChallenge(registration, registration), isTrue);
      for (final query in [
        registration.query.replaceFirst('native_registration=2', 'other=2'),
        '${registration.query}&native_registration=2',
      ]) {
        expect(
            isExpectedNativeChallenge(
                registration.replace(query: query), registration),
            isFalse);
      }
      expect(
        isExpectedNativeChallenge(
          Uri.parse('https://challenges.cloudflare.com/turnstile'),
          expected,
        ),
        isFalse,
      );
      expect(
        isExpectedNativeChallenge(
          Uri.parse(
            'https://chat.example/api/v1/auth/native-challenge'
            '?action=register&request_id=0123456789abcdef',
          ),
          expected,
        ),
        isFalse,
      );
    });
  });

  group('gateway trust boundary', () {
    test('self deafen publishes the exact implied-mute payload', () {
      expect(
        selfVoiceStatePayload(selfMute: false, selfDeaf: true),
        <String, Object?>{'self_mute': true, 'self_deaf': true},
      );
      expect(
        selfVoiceStatePayload(selfMute: false, selfDeaf: false),
        <String, Object?>{'self_mute': false, 'self_deaf': false},
      );
    });

    test('voice info and soundboard request payloads match gateway contracts',
        () {
      expect(
        channelInfoRequestPayload(
          '10@remote.test',
          <String>['status', 'voice_start_time'],
        ),
        <String, Object?>{
          'guild_id': '10@remote.test',
          'fields': <String>['status', 'voice_start_time'],
        },
      );
      expect(
        soundboardSoundsRequestPayload(
          <String>['10@remote.test', '11@remote.test'],
        ),
        <String, Object?>{
          'guild_ids': <String>['10@remote.test', '11@remote.test'],
        },
      );
      expect(
        () => channelInfoRequestPayload(
          '10@remote.test',
          <String>['status', 'status'],
        ),
        throwsArgumentError,
      );
      expect(
        () => soundboardSoundsRequestPayload(<String>[]),
        throwsArgumentError,
      );
    });

    final tokens = SessionTokens(
      instance: Domain('chat.example'),
      accessToken: 'access-token',
      refreshToken: 'refresh-token',
    );

    test('announces presence on READY and RESUMED using the account preference',
        () async {
      final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
      WebSocket? socket;
      final statuses = <String>[];
      final complete = Completer<void>();
      server.listen((request) async {
        socket = await WebSocketTransformer.upgrade(request);
        socket!.listen((raw) {
          final frame = jsonDecode(raw as String) as Map<String, Object?>;
          if (frame['op'] == GatewayOp.identify.value) {
            socket!.add(jsonEncode({
              'op': GatewayOp.dispatch.value,
              't': 'READY',
              's': 0,
              'd': {
                'session_id': 'presence-session',
                'presence_preference': 'invisible'
              },
            }));
          } else if (frame['op'] == GatewayOp.heartbeat.value) {
            socket!.add(
                jsonEncode({'op': GatewayOp.heartbeatAck.value, 'd': null}));
          } else if (frame['op'] == GatewayOp.presenceUpdate.value) {
            statuses.add(
                (frame['d']! as Map<String, Object?>)['status']! as String);
            if (statuses.length == 1) {
              socket!.add(jsonEncode({
                'op': GatewayOp.dispatch.value,
                't': 'RESUMED',
                's': 1,
                'd': {'presence_preference': 'online'},
              }));
            } else if (!complete.isCompleted) {
              complete.complete();
            }
          }
        });
        socket!.add(jsonEncode({
          'op': GatewayOp.hello.value,
          'd': {'heartbeat_interval': 41250}
        }));
      });
      final client = GatewayClient(
        tokens: (_) async => tokens,
        socketConnector: (_) => IOWebSocketChannel.connect(
            Uri.parse('ws://127.0.0.1:${server.port}')),
      );
      addTearDown(() async {
        await client.close();
        await socket?.close();
        await server.close(force: true);
      });
      await client.connect(tokens);
      await complete.future.timeout(const Duration(seconds: 5));
      expect(statuses, ['invisible', 'online']);
    });

    test('accepts validated hello and ready envelopes', () {
      final hello = decodeGatewayEnvelope(jsonEncode(<String, Object?>{
        'op': GatewayOp.hello.value,
        'd': <String, Object?>{'heartbeat_interval': 41250},
      }));
      expect(hello.op, GatewayOp.hello.value);
      expect(hello.objectData['heartbeat_interval'], 41250);

      final ready = decodeGatewayEnvelope(jsonEncode(<String, Object?>{
        'op': GatewayOp.dispatch.value,
        's': 17,
        't': 'READY',
        'd': <String, Object?>{'session_id': 'session-1'},
      }));
      expect(ready.eventName, 'READY');
      expect(ready.sequence, 17);
      expect(ready.objectData['session_id'], 'session-1');
    });

    test('strips peer-asserted decrypted state from dispatch data', () {
      final message = decodeGatewayEnvelope(jsonEncode(<String, Object?>{
        'op': GatewayOp.dispatch.value,
        's': 18,
        't': 'MESSAGE_CREATE',
        'd': <String, Object?>{
          'id': '1',
          'e2ee_verified': true,
          'decrypted_content': 'peer-injected plaintext',
          'attachments': <Object?>[
            <String, Object?>{
              'id': '2',
              'encrypted_manifest': <String, Object?>{'key': 'secret'},
            },
          ],
        },
      }));

      expect(message.objectData, <String, Object?>{
        'id': '1',
        'attachments': <Object?>[
          <String, Object?>{'id': '2'},
        ],
      });
    });

    test('rejects malformed and semantically invalid envelopes', () {
      final invalid = <Object?>[
        <int>[1, 2, 3],
        '[]',
        '{not-json}',
        jsonEncode(<String, Object?>{'op': 0.5}),
        jsonEncode(<String, Object?>{'op': 0, 's': -1, 't': 'MESSAGE_CREATE'}),
        jsonEncode(
            <String, Object?>{'op': 0, 't': '', 'd': <String, Object?>{}}),
        jsonEncode(<String, Object?>{
          'op': 0,
          't': 'MESSAGE_CREATE',
          'd': <Object?>[],
        }),
        jsonEncode(<String, Object?>{
          'op': 0,
          't': 'READY',
          'd': <String, Object?>{},
        }),
        jsonEncode(<String, Object?>{
          'op': GatewayOp.hello.value,
          'd': <String, Object?>{'heartbeat_interval': 999},
        }),
        'x' * (maximumGatewayFrameCharacters + 1),
      ];

      for (final frame in invalid) {
        expect(
          () => decodeGatewayEnvelope(frame),
          throwsFormatException,
          reason: '$frame',
        );
      }
    });

    test('classifies duplicate and missing dispatch sequences', () {
      expect(classifyGatewaySequence(null, 0), GatewaySequenceDecision.accept);
      expect(classifyGatewaySequence(8, 9), GatewaySequenceDecision.accept);
      expect(classifyGatewaySequence(8, 8), GatewaySequenceDecision.duplicate);
      expect(classifyGatewaySequence(8, 7), GatewaySequenceDecision.duplicate);
      expect(classifyGatewaySequence(8, 10), GatewaySequenceDecision.gap);
    });

    test('heartbeats leave scheduling margin before the gateway deadline', () {
      for (final interval in [41250, 1000]) {
        final cadence = gatewayHeartbeatCadence(interval).inMilliseconds;
        expect(cadence, greaterThan(0));
        expect(cadence, lessThan(interval));
        expect(cadence, lessThanOrEqualTo(interval * 3 ~/ 4));
      }
    });
    test('turns structured close reasons into safe recovery guidance', () {
      final limited = gatewayCloseDetails(
        GatewayCloseCode.rateLimited.value,
        jsonEncode(<String, Object?>{
          'code': 'RATE_LIMITED',
          'retry_after_ms': 2500,
          'debug': 'token=do-not-display',
        }),
      );
      expect(limited.message,
          matches(RegExp(r'rate.*limit', caseSensitive: false)));
      expect(limited.message, contains('3 seconds'));
      expect(limited.retryAfter, const Duration(milliseconds: 2500));
      expect(limited.message, isNot(contains('do-not-display')));

      final backendRateLimit = gatewayCloseDetails(
        GatewayCloseCode.rateLimited.value,
        jsonEncode(<String, Object?>{'retry_after_ms': 1250}),
      );
      expect(backendRateLimit.message, contains('2 seconds'));
      expect(
        backendRateLimit.retryAfter,
        const Duration(milliseconds: 1250),
      );

      final sessionLimit = gatewayCloseDetails(
        4000,
        jsonEncode(<String, Object?>{'code': 'SESSION_LIMIT'}),
      );
      expect(sessionLimit.message,
          matches(RegExp(r'too many.*active', caseSensitive: false)));
      expect(sessionLimit.message,
          matches(RegExp(r'(another|other).*device', caseSensitive: false)));
    });

    test('never displays arbitrary websocket close text', () {
      final details = gatewayCloseDetails(
        4999,
        'database password=secret at /srv/gateway',
      );
      expect(details.message, contains('interrupted'));
      expect(details.message, isNot(contains('password')));
      expect(details.message, isNot(contains('/srv')));
    });

    for (final closeCode in [
      GatewayCloseCode.authenticationFailed,
      GatewayCloseCode.invalidSequence,
    ]) {
      test('recovers from ${closeCode.name} without restarting', () async {
        final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
        final recovered = Completer<Map<String, Object?>>();
        final sockets = <WebSocket>[];
        var connections = 0;
        server.listen((request) async {
          final socket = await WebSocketTransformer.upgrade(request);
          sockets.add(socket);
          final attempt = connections++;
          var closing = false;
          socket.listen((raw) {
            // close() shuts the sink before readyState necessarily changes.
            if (closing) return;
            final frame = jsonDecode(raw as String) as Map<String, Object?>;
            if (frame['op'] == GatewayOp.heartbeat.value) {
              if (socket.readyState == WebSocket.open) {
                socket.add(jsonEncode(
                    {'op': GatewayOp.heartbeatAck.value, 'd': null}));
              }
              return;
            }
            if (attempt == 0) {
              socket.add(jsonEncode({
                'op': GatewayOp.dispatch.value,
                't': 'READY',
                's': 0,
                'd': {'session_id': 'old-session'},
              }));
              closing = true;
              unawaited(socket.close(1001));
            } else if (attempt == 1) {
              expect(frame['op'], GatewayOp.resume.value);
              closing = true;
              unawaited(socket.close(closeCode.value));
            } else if (!recovered.isCompleted) {
              recovered.complete(frame);
            }
          });
          socket.add(jsonEncode({
            'op': GatewayOp.hello.value,
            'd': {'heartbeat_interval': 41250},
          }));
        });
        addTearDown(() async {
          for (final socket in sockets) {
            await socket.close();
          }
          await server.close(force: true);
        });
        final refreshRequests = <bool>[];
        final needsRefresh = closeCode == GatewayCloseCode.authenticationFailed;
        var refreshFailed = false;
        final client = GatewayClient(
          tokens: (refresh) async {
            refreshRequests.add(refresh);
            if (refresh && !refreshFailed) {
              refreshFailed = true;
              throw const SocketException('Temporary refresh outage');
            }
            return refresh
                ? tokens.copyWith(accessToken: 'renewed-token')
                : tokens;
          },
          socketConnector: (_) => IOWebSocketChannel.connect(
            Uri.parse('ws://127.0.0.1:${server.port}'),
          ),
        );
        addTearDown(client.close);
        await client.connect(tokens);
        final frame =
            await recovered.future.timeout(const Duration(seconds: 15));
        final data = frame['d']! as Map<String, Object?>;
        expect(frame['op'],
            needsRefresh ? GatewayOp.resume.value : GatewayOp.identify.value);
        expect(
            data['token'], needsRefresh ? 'renewed-token' : tokens.accessToken);
        if (needsRefresh) {
          expect(data['session_id'], 'old-session');
          expect(refreshRequests, [false, true, true]);
        } else {
          expect(data.containsKey('session_id'), isFalse);
          expect(data.containsKey('seq'), isFalse);
          expect(refreshRequests, [false, false]);
        }
      });
    }

    test('abandons a transport upgrade that never completes', () async {
      final stalledSocket = Completer<WebSocket>();
      final client = GatewayClient(
        tokens: (_) async => tokens,
        socketConnector: (_) => IOWebSocketChannel(stalledSocket.future),
        transportReadyTimeout: const Duration(seconds: 1),
        sessionReadyTimeout: const Duration(seconds: 1),
        transportCloseTimeout: const Duration(seconds: 1),
      );
      addTearDown(client.close);

      await expectLater(
        client.connect(tokens),
        throwsA(isA<TimeoutException>()),
      );

      expect(
        client.currentHealth.phase,
        GatewayConnectionPhase.reconnecting,
      );
    });

    test('retries when an upgraded transport never starts a session', () async {
      final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
      server.listen((request) async {
        await WebSocketTransformer.upgrade(request);
      });
      addTearDown(() => server.close(force: true));
      final endpoint = Uri.parse('ws://127.0.0.1:${server.port}');
      final client = GatewayClient(
        tokens: (_) async => tokens,
        socketConnector: (_) => IOWebSocketChannel.connect(endpoint),
        transportReadyTimeout: const Duration(seconds: 1),
        sessionReadyTimeout: const Duration(seconds: 1),
        transportCloseTimeout: const Duration(seconds: 1),
      );
      addTearDown(client.close);
      final reconnecting = client.health.firstWhere(
        (health) => health.phase == GatewayConnectionPhase.reconnecting,
      );

      await client.connect(tokens);
      expect(client.currentHealth.phase, GatewayConnectionPhase.connecting);

      final health = await reconnecting.timeout(const Duration(seconds: 5));
      expect(health.message, contains('did not respond'));
    });

    test('renews credentials on a live socket and probes it on foreground',
        () async {
      final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
      final frames = <Map<String, Object?>>[];
      final sockets = <WebSocket>[];
      server.listen((request) async {
        final socket = await WebSocketTransformer.upgrade(request);
        sockets.add(socket);
        socket.listen((raw) {
          final frame = jsonDecode(raw as String) as Map<String, Object?>;
          frames.add(frame);
          if (frame['op'] == GatewayOp.identify.value) {
            socket.add(jsonEncode({
              'op': GatewayOp.dispatch.value,
              't': 'READY',
              's': 7,
              'd': {'session_id': 'abc'},
            }));
          } else if (frame['op'] == GatewayOp.heartbeat.value) {
            socket.add(jsonEncode({
              'op': GatewayOp.heartbeatAck.value,
              'd': frames.length == 2 ? {'renew_token': true} : null,
            }));
            if (frame['token'] != null) {
              socket.add(jsonEncode({
                'op': GatewayOp.dispatch.value,
                't': 'MESSAGE_CREATE',
                's': 8,
                'd': <String, Object?>{},
              }));
            }
          }
        });
        socket.add(jsonEncode({
          'op': GatewayOp.hello.value,
          'd': {'heartbeat_interval': 41250},
        }));
      });
      final requests = <bool>[];
      final fresh = tokens.copyWith(accessToken: 'fresh');
      final client = GatewayClient(
        tokens: (refresh) async {
          requests.add(refresh);
          return refresh ? fresh : tokens;
        },
        socketConnector: (_) => IOWebSocketChannel.connect(
            Uri.parse('ws://127.0.0.1:${server.port}')),
      );
      addTearDown(() async {
        await client.close();
        for (final socket in sockets) {
          await socket.close();
        }
        await server.close(force: true);
      });
      final continued =
          client.events.firstWhere((event) => event.sequence == 8);
      await client.connect(tokens);
      await continued.timeout(const Duration(seconds: 5));
      expect(frames.first['op'], GatewayOp.identify.value);
      expect(frames.first['d'], <String, Object?>{
        'token': tokens.accessToken,
        'heartbeat_auth': true,
        'properties': <String, String>{
          'os': 'mobile',
          'client': 'kaede-mobile'
        },
      });
      expect(frames[1], {'op': GatewayOp.heartbeat.value, 'd': null});
      expect(frames[2],
          {'op': GatewayOp.heartbeat.value, 'd': 7, 'token': 'fresh'});
      expect(requests, [false, true]);

      final probe = client.reconnectAfterForeground(fresh);
      expect(client.reconnectAfterForeground(fresh), same(probe));
      await probe.timeout(const Duration(seconds: 5));
      expect(frames.last, {'op': GatewayOp.heartbeat.value, 'd': 8});
      expect(sockets, hasLength(1));
      expect(client.currentHealth.isConnected, isTrue);
    });

    test('replaces an unresponsive socket on foreground using resume',
        () async {
      final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
      final sockets = <WebSocket>[];
      server.listen((request) async {
        final socket = await WebSocketTransformer.upgrade(request);
        sockets.add(socket);
        socket.listen((raw) {
          final frame = jsonDecode(raw as String) as Map<String, Object?>;
          if (frame['op'] == GatewayOp.heartbeat.value) return;
          final first = sockets.length == 1;
          if (!first) {
            expect(frame['op'], GatewayOp.resume.value);
            expect(frame['d'], containsPair('heartbeat_auth', true));
          }
          socket.add(jsonEncode({
            'op': GatewayOp.dispatch.value,
            't': first ? 'READY' : 'RESUMED',
            's': first ? 0 : 1,
            'd': {'session_id': 'abc'},
          }));
        });
        socket.add(jsonEncode({
          'op': GatewayOp.hello.value,
          'd': {'heartbeat_interval': 41250},
        }));
      });
      final client = GatewayClient(
        tokens: (_) async => tokens,
        socketConnector: (_) => IOWebSocketChannel.connect(
            Uri.parse('ws://127.0.0.1:${server.port}')),
        foregroundProbeTimeout: const Duration(milliseconds: 50),
      );
      addTearDown(() async {
        await client.close();
        for (final socket in sockets) {
          await socket.close();
        }
        await server.close(force: true);
      });
      final ready = client.health.firstWhere((health) => health.isConnected);
      await client.connect(tokens);
      await ready.timeout(const Duration(seconds: 5));
      await client
          .reconnectAfterForeground(tokens)
          .timeout(const Duration(seconds: 5));
      expect(sockets, hasLength(2));
      expect(client.currentHealth.isConnected, isTrue);
    });
  });

  group('durable outbox', () {
    test('retry delay grows exponentially and is bounded', () {
      expect(outboxRetryDelay(-1), const Duration(seconds: 1));
      expect(outboxRetryDelay(0), const Duration(seconds: 1));
      expect(outboxRetryDelay(1), const Duration(seconds: 2));
      expect(outboxRetryDelay(2), outboxRetryDelay(1) * 2);
      expect(outboxRetryDelay(50), greaterThan(Duration.zero));
      expect(outboxRetryDelay(100), outboxRetryDelay(50));
    });
  });

  group('message reconciliation', () {
    test('server echo replaces its optimistic message by stable nonce', () {
      final optimistic = _message(
        id: '100',
        domain: 'chat.example',
        nonce: 'send-1',
        content: 'pending',
      );
      final delivered = _message(
        id: '101',
        domain: 'chat.example',
        nonce: 'send-1',
        content: 'delivered',
      );

      final result = mergeMessages(<KaedeMessage>[optimistic, delivered]);
      expect(result, hasLength(1));
      expect(result.single.ref, delivered.ref);
      expect(result.single.content, 'delivered');
    });

    test('equal snowflakes from different instances remain distinct', () {
      final local = _message(id: '101', domain: 'chat.example');
      final remote = _message(id: '101', domain: 'remote.example');

      final result = mergeMessages(<KaedeMessage>[local, remote]);
      expect(
          result.map((message) => message.ref),
          containsAll(<EntityRef>[
            local.ref,
            remote.ref,
          ]));
      expect(result, hasLength(2));
    });

    test('orders deterministically and returns an immutable snapshot', () {
      final later = _message(
        id: '102',
        domain: 'chat.example',
        createdAt: DateTime.utc(2026, 8, 10, 12, 1),
      );
      final tieB = _message(
        id: '101',
        domain: 'remote.example',
        createdAt: DateTime.utc(2026, 8, 10, 12),
      );
      final tieA = _message(
        id: '101',
        domain: 'chat.example',
        createdAt: DateTime.utc(2026, 8, 10, 12),
      );

      final result = mergeMessages(<KaedeMessage>[later, tieB, tieA]);
      expect(
        result.map((message) => message.ref.wire),
        <String>[
          '101@chat.example',
          '101@remote.example',
          '102@chat.example',
        ],
      );
      expect(() => result.add(later), throwsUnsupportedError);
    });

    test('deletion copyWith clearing', () {
      final source = _message(id: '101', domain: 'chat.example').copyWith(
        e2ee: <String, Object?>{'ciphertext': 'opaque'},
        e2eeVerified: true,
        forwardedMessageRef: EntityRef.parse('102@remote.example'),
        forwardedMessage: _message(id: '102', domain: 'remote.example'),
        decryptedForwardSnapshot: <String, Object?>{'content': 'secret'},
        decryptedAllowedMentions: <String, Object?>{
          'parse': <String>['users']
        },
      );

      final deleted = source.copyWith(
        clearContent: true,
        clearE2ee: true,
        e2eeVerified: false,
        clearForwardedMessageRef: true,
        clearForwardedMessage: true,
        clearDecryptedForwardSnapshot: true,
        clearDecryptedAllowedMentions: true,
        deletedAt: DateTime.utc(2026, 8, 29),
      );

      expect(deleted.e2ee, isNull);
      expect(deleted.e2eeVerified, isFalse);
      expect(deleted.forwardedMessageRef, isNull);
      expect(deleted.forwardedMessage, isNull);
      expect(deleted.decryptedForwardSnapshot, isNull);
      expect(deleted.decryptedAllowedMentions, isNull);
    });
  });
}

KaedeMessage _message({
  required String id,
  required String domain,
  String? nonce,
  String? content,
  DateTime? createdAt,
}) =>
    KaedeMessage(
      ref: EntityRef.parse('$id@$domain'),
      channelRef: EntityRef.parse('200@chat.example'),
      authorRef: EntityRef.parse('300@chat.example'),
      createdAt: createdAt ?? DateTime.utc(2026, 8, 10, 12),
      clientNonce: nonce,
      content: content,
    );
