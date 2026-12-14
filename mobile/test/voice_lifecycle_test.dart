import 'package:flutter/foundation.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:kaede_mobile/src/api/rtc_routing.dart';
import 'package:kaede_mobile/src/core/refs.dart';
import 'package:kaede_mobile/src/domain/models.dart';
import 'package:kaede_mobile/src/features/voice/voice_session.dart';
import 'package:kaede_mobile/src/platform/voice_background_service.dart';
import 'package:kaede_mobile/src/protocol/generated.dart' as protocol;
import 'package:livekit_client/livekit_client.dart';
import 'package:permission_handler/permission_handler.dart';

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  test('keeps transient background voice states joined', () {
    expect(
      resolveVoiceConnectionPhase(
        connecting: false,
        hasRoom: true,
        connectionState: ConnectionState.reconnecting,
        recoverableDisconnect: false,
      ),
      VoiceConnectionPhase.reconnecting,
    );
    expect(
      resolveVoiceConnectionPhase(
        connecting: false,
        hasRoom: true,
        connectionState: ConnectionState.disconnected,
        recoverableDisconnect: true,
      ),
      VoiceConnectionPhase.reconnecting,
    );
    for (final reason in [
      DisconnectReason.reconnectAttemptsExceeded,
      DisconnectReason.migration,
      DisconnectReason.signalClose,
      DisconnectReason.connectionTimeout,
      DisconnectReason.mediaFailure,
    ]) {
      expect(voiceDisconnectIsRecoverable(reason), isTrue);
    }
  });

  test('does not auto-restore authoritative voice removals', () {
    for (final reason in [
      DisconnectReason.participantRemoved,
      DisconnectReason.roomClosed,
      DisconnectReason.userRejected,
    ]) {
      expect(voiceDisconnectIsRecoverable(reason), isFalse);
    }
    expect(
      resolveVoiceConnectionPhase(
        connecting: false,
        hasRoom: true,
        connectionState: ConnectionState.disconnected,
        recoverableDisconnect: false,
      ),
      VoiceConnectionPhase.idle,
    );
  });

  test('retains direct-message calls during session reconciliation', () {
    final directMessage = KaedeChannel.fromJson(<String, Object?>{
      'id': '91',
      'origin_domain': 'alpha.example',
      'type': 1,
      'position': 0,
      'recipients': <Object?>[],
    });

    expect(
      findVoiceSessionChannel(
        target: directMessage.ref,
        directMessages: <KaedeChannel>[directMessage],
        guilds: const <KaedeGuild>[],
      ),
      same(directMessage),
    );
  });

  test('voice activity requires both Speak and Use Voice Activity', () {
    KaedeChannel channel(int permissions) => KaedeChannel(
          ref: EntityRef.parse('92@alpha.example'),
          type: ChannelType.voice,
          position: 0,
          permissions: BigInt.from(permissions),
        );

    expect(voiceChannelCanUseVad(channel(protocol.Permission.useVad)), isFalse);
    expect(voiceChannelCanUseVad(channel(protocol.Permission.speak)), isFalse);
    expect(
      voiceChannelCanUseVad(
        channel(protocol.Permission.speak | protocol.Permission.useVad),
      ),
      isTrue,
    );
  });

  test('Stage speaking and streaming follow authoritative occupant grants', () {
    final stage = KaedeChannel(
      ref: EntityRef.parse('93@alpha.example'),
      type: ChannelType.stage,
      position: 0,
      permissions: BigInt.from(protocol.Permission.connect),
    );

    for (final speak in [false, true]) {
      for (final stream in [false, true]) {
        final capabilities = voiceChannelCapabilities(stage,
            authoritativeCanSpeak: speak, authoritativeCanStream: stream);
        expect(capabilities.canSpeak, speak);
        expect(capabilities.canStream, stream);
        expect(capabilities.canUseVad, speak);
      }
    }
    final audience = voiceChannelCapabilities(
      stage,
      authoritativeCanSpeak: false,
      authoritativeCanStream: false,
    );
    expect(audience.canSpeak, isFalse);
    expect(audience.canStream, isFalse);
    expect(audience.canUseVad, isFalse);

    final speaker = voiceChannelCapabilities(
      stage,
      authoritativeCanSpeak: true,
      authoritativeCanStream: true,
    );
    expect(speaker.canSpeak, isTrue);
    expect(speaker.canStream, isTrue);
    expect(speaker.canUseVad, isTrue);
    expect(
      voiceChannelCanUseVad(stage, stageCanSpeak: true),
      isTrue,
    );
  });

  test('restores camera and screen intent independently', () async {
    final published = <String>[];

    final restored = await restoreVoiceMediaIntent(
      canStream: true,
      cameraRequested: true,
      screenRequested: true,
      publishCamera: () async => published.add('camera'),
      publishScreen: () async => published.add('screen'),
    );

    expect(published, unorderedEquals(<String>['camera', 'screen']));
    expect(restored.camera, isTrue);
    expect(restored.screen, isTrue);
    expect(restored.failed, isFalse);
  });

  test('resets only media whose reconnect publication fails', () async {
    final restored = await restoreVoiceMediaIntent(
      canStream: true,
      cameraRequested: true,
      screenRequested: true,
      publishCamera: () => Future<void>.error(StateError('camera lost')),
      publishScreen: () async {},
    );

    expect(restored.camera, isFalse);
    expect(restored.cameraFailed, isTrue);
    expect(restored.screen, isTrue);
    expect(restored.screenFailed, isFalse);

    var published = false;
    final revoked = await restoreVoiceMediaIntent(
      canStream: false,
      cameraRequested: true,
      screenRequested: true,
      publishCamera: () async {
        published = true;
      },
      publishScreen: () async {
        published = true;
      },
    );
    expect(published, isFalse);
    expect(revoked.camera, isFalse);
    expect(revoked.screen, isFalse);
  });

  test('a stale push-to-talk press cannot publish during background recovery',
      () {
    expect(
        voiceMicrophoneRequested(
            pushToTalk: true, pushHeld: true, appActive: true),
        isTrue);
    expect(
        voiceMicrophoneRequested(
            pushToTalk: true, pushHeld: true, appActive: false),
        isFalse);
    expect(
        voiceMicrophoneRequested(
            pushToTalk: false, pushHeld: false, appActive: false),
        isTrue);
  });

  test('background recovery can only reuse an existing Android service', () {
    for (final recovering in [false, true]) {
      for (final serviceActive in [false, true]) {
        final action = resolveVoiceServiceAction(
          isAndroid: true,
          appActive: false,
          recovering: recovering,
          serviceActive: serviceActive,
        );
        expect(
          action,
          recovering && serviceActive
              ? VoiceServiceAction.reuse
              : VoiceServiceAction.waitForResume,
        );
      }
    }
    expect(
      resolveVoiceServiceAction(
        isAndroid: true,
        appActive: true,
        recovering: false,
        serviceActive: false,
      ),
      VoiceServiceAction.start,
    );
    expect(
      resolveVoiceServiceAction(
        isAndroid: false,
        appActive: false,
        recovering: true,
        serviceActive: false,
      ),
      VoiceServiceAction.none,
    );
  });

  test('resume policy decision', () {
    expect(
      resolveVoiceResumeAction(
        connecting: false,
        hasRoom: false,
        connectionState: null,
        recoverableDisconnect: false,
        pendingJoin: true,
      ),
      VoiceResumeAction.retryProtectedJoin,
    );
    expect(
      resolveVoiceResumeAction(
        connecting: false,
        hasRoom: true,
        connectionState: ConnectionState.connected,
        recoverableDisconnect: false,
      ),
      VoiceResumeAction.restoreConnectedMedia,
    );
    expect(
      resolveVoiceResumeAction(
        connecting: false,
        hasRoom: true,
        connectionState: ConnectionState.reconnecting,
        recoverableDisconnect: true,
      ),
      VoiceResumeAction.activateBackgroundService,
    );
    expect(
      resolveVoiceResumeAction(
        connecting: false,
        hasRoom: true,
        connectionState: ConnectionState.disconnected,
        recoverableDisconnect: true,
      ),
      VoiceResumeAction.recoverDisconnectedRoom,
    );
    expect(
      resolveVoiceResumeAction(
        connecting: true,
        hasRoom: true,
        connectionState: ConnectionState.connected,
        recoverableDisconnect: false,
      ),
      VoiceResumeAction.none,
    );
  });

  test('terminal cleanup reports failure and disposes every supplied owner',
      () async {
    final failure = StateError('native service already stopped');
    final operations = <String>[];

    final errors = await disposeTerminalVoiceResources(
      stopBackgroundService: () async {
        operations.add('service');
        throw failure;
      },
      disposeEvents: () async => operations.add('events'),
      disposeRoom: () async => operations.add('room'),
    );

    expect(operations, <String>['service', 'events', 'room']);
    expect(errors, [failure]);
  });

  test(
      'room disposal isolates microphone and disconnect failures so room always disposes',
      () async {
    final micError = StateError('microphone already closed');
    final disconnectError = TimeoutException('leave timed out');
    final operations = <String>[];

    final errors = await disposeVoiceRoomResources(
      stopSoundboard: () async => operations.add('soundboard'),
      finishCues: () async => operations.add('cues'),
      stopBroadcastExtension: () async => operations.add('broadcast'),
      stopBackgroundService: () async => operations.add('service'),
      stopMicrophone: () async {
        operations.add('microphone');
        throw micError;
      },
      disconnectRoom: () async {
        operations.add('disconnect');
        throw disconnectError;
      },
      disposeEvents: () async => operations.add('events'),
      disposeRoom: () async => operations.add('room'),
    );

    expect(operations, <String>[
      'soundboard',
      'cues',
      'broadcast',
      'service',
      'microphone',
      'disconnect',
      'events',
      'room',
    ]);
    expect(errors, [micError, disconnectError]);
  });

  test('Bluetooth routing requires the Android Nearby Devices grant', () {
    expect(
      voiceBluetoothPermissionsGranted(const <PermissionStatus>[
        PermissionStatus.granted,
        PermissionStatus.granted,
      ]),
      isTrue,
    );
    expect(
      voiceBluetoothPermissionsGranted(const <PermissionStatus>[
        PermissionStatus.granted,
        PermissionStatus.denied,
      ]),
      isFalse,
    );
    expect(
      voiceBluetoothPermissionMessage(const <PermissionStatus>[
        PermissionStatus.permanentlyDenied,
      ]),
      matches(RegExp(r'system.*settings', caseSensitive: false)),
    );
    expect(
      voiceBluetoothPermissionMessage(const <PermissionStatus>[
        PermissionStatus.denied,
      ]),
      matches(RegExp(r'nearby.*devices', caseSensitive: false)),
    );
  });

  test('Android voice service receives its current microphone intent',
      () async {
    const channel = MethodChannel('chat.kaede.mobile/voice_lifecycle');
    final messenger =
        TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger;
    final calls = <MethodCall>[];
    debugDefaultTargetPlatformOverride = TargetPlatform.android;
    messenger.setMockMethodCallHandler(channel, (call) async {
      calls.add(call);
      return true;
    });
    addTearDown(() {
      messenger.setMockMethodCallHandler(channel, null);
      debugDefaultTargetPlatformOverride = null;
    });

    const service = VoiceBackgroundService();
    expect(await service.setActive(true, microphone: true), isTrue);
    expect(await service.setActive(false), isTrue);

    expect(calls, hasLength(2));
    expect(calls.first.method, 'setCallActive');
    expect(calls.first.arguments, <String, Object?>{
      'active': true,
      'microphone': true,
      'screenShare': false,
    });
    expect(calls.last.arguments, <String, Object?>{
      'active': false,
      'microphone': false,
      'screenShare': false,
    });
  });

  test(
      'RTC latency probes stop after the first failed or unmarked sample and reuse recent measurements',
      () async {
    clearRtcRoutingCache();
    addTearDown(clearRtcRoutingCache);

    var probeCalls = 0;
    Future<({int statusCode, String? marker})> fetcher(
      Uri url,
      Duration timeout,
    ) async {
      probeCalls += 1;
      if (url.host.contains('failed')) {
        throw StateError('unreachable');
      }
      return (
        statusCode: 204,
        marker: url.host.contains('unmarked') ? null : '1',
      );
    }

    final measured = await measureRtcLatency(
      const <Object?>[
        <String, Object?>{
          'region': 'west',
          'probe_url': 'https://west.example.com/rtc-probe',
        },
        <String, Object?>{
          'region': 'failed',
          'probe_url': 'https://failed.example.com/rtc-probe',
        },
        <String, Object?>{
          'region': 'unmarked',
          'probe_url': 'https://unmarked.example.com/rtc-probe',
        },
        <String, Object?>{
          'region': 'unsafe',
          'probe_url': 'http://unsafe.example.com/rtc-probe',
        },
      ],
      probeFetcher: fetcher,
    );

    expect(measured.keys, <String>['west']);
    expect(measured['west'], greaterThan(0));
    expect(probeCalls, 6);

    probeCalls = 0;
    const targets = <Object?>[
      <String, Object?>{
        'region': 'east',
        'probe_url': 'https://east.example.com/rtc-probe',
      },
    ];
    final first = recentRtcLatency(targets, probeFetcher: fetcher);
    expect(recentRtcLatency(targets, probeFetcher: fetcher), same(first));
    expect((await first).keys, <String>['east']);
    await recentRtcLatency(targets, probeFetcher: fetcher);
    expect(probeCalls, 4);

    await recentRtcLatency(
      const <Object?>[
        <String, Object?>{
          'region': 'east',
          'probe_url': 'https://replacement.example.com/rtc-probe',
        },
      ],
      probeFetcher: fetcher,
    );
    expect(probeCalls, 8);
  });
}
