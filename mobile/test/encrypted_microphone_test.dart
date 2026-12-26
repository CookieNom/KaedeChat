// Exercise the vendored SDK's publication entry point and signaling boundary.
// ignore_for_file: implementation_imports, invalid_use_of_internal_member

import 'dart:async';

import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:flutter_webrtc/flutter_webrtc.dart' as rtc;
import 'package:livekit_client/livekit_client.dart';
import 'package:livekit_client/src/core/engine.dart';
import 'package:livekit_client/src/core/signal_client.dart';
import 'package:livekit_client/src/core/transport.dart';
import 'package:livekit_client/src/internal/events.dart';
import 'package:livekit_client/src/proto/livekit_models.pb.dart' as models;
import 'package:livekit_client/src/proto/livekit_rtc.pb.dart' as signal;
import 'package:mocktail/mocktail.dart';

class _Room extends Mock implements Room {}

class _Engine extends Mock implements Engine {}

class _SignalClient extends Mock implements SignalClient {}

class _Transport extends Mock implements Transport {}

class _PeerConnection extends Mock implements rtc.RTCPeerConnection {}

class _MediaStream extends Mock implements rtc.MediaStream {}

class _MediaStreamTrack extends Mock implements rtc.MediaStreamTrack {}

class _Encryption extends Mock implements E2EEManager {}

class _Keys extends Fake implements BaseKeyProvider {}

class _Microphone extends Mock implements LocalAudioTrack {}

class _MicPublication extends Mock
    implements LocalTrackPublication<LocalAudioTrack> {}

class _Transceiver extends Fake implements rtc.RTCRtpTransceiver {}

class _Sender extends Fake implements rtc.RTCRtpSender {}

class _Cryptor extends Fake implements rtc.FrameCryptor {}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  setUpAll(() {
    registerFallbackValue(signal.AddTrackRequest());
    registerFallbackValue(rtc.RTCRtpTransceiverInit());
  });

  for (final rejectPublication in [false, true]) {
    test(
        rejectPublication
            ? 'a rejected microphone publication discards its encrypted sender'
            : 'an unavailable microphone cryptor prevents negotiation',
        () async {
      final room = _Room();
      final engine = _Engine();
      final encryption = _Encryption();
      final events = EventsEmitter<RoomEvent>();
      addTearDown(events.dispose);
      when(() => room.events).thenReturn(events);
      when(() => room.engine).thenReturn(engine);
      when(() => room.e2eeManager).thenReturn(encryption);
      when(() => room.isDisposed).thenReturn(false);
      when(() => engine.isClosed).thenReturn(false);
      when(() => room.roomOptions).thenReturn(
          RoomOptions(encryption: E2EEOptions(keyProvider: _Keys())));
      final local = await LocalParticipant.createFromInfo(
          room: room, info: models.ParticipantInfo(identity: 'alice'));
      addTearDown(local.dispose);

      final mic = _Microphone();
      final sender = _Sender();
      const options = AudioPublishOptions();
      when(() => mic.isActive).thenReturn(false);
      when(() => mic.start()).thenAnswer((_) async => true);
      when(() => mic.stop()).thenAnswer((_) async => true);
      when(() => mic.getCid()).thenReturn('mic');
      when(() => mic.kind).thenReturn(TrackType.AUDIO);
      when(() => mic.source).thenReturn(TrackSource.microphone);
      when(() => mic.muted).thenReturn(false);
      when(() => mic.sender).thenReturn(sender);
      final publisher = _Transport();
      final peerConnection = _PeerConnection();
      final mediaTrack = _MediaStreamTrack();
      when(() => engine.publisher).thenReturn(publisher);
      when(() => publisher.pc).thenReturn(peerConnection);
      when(() => mic.mediaStreamTrack).thenReturn(mediaTrack);
      when(() => mediaTrack.kind).thenReturn('audio');
      when(() => peerConnection.addTransceiver(
            track: mediaTrack,
            kind: rtc.RTCRtpMediaType.RTCRtpMediaTypeAudio,
            init: any(named: 'init'),
          )).thenAnswer((_) async => _Transceiver());

      // Exercise legacy sequential signaling and concurrent modern signaling.
      final addTrack = Completer<models.TrackInfo>();
      when(() => engine.enabledPublishCodecs).thenReturn(
          rejectPublication ? [models.Codec(mime: 'audio/opus')] : []);
      when(() => engine.addTrack(any())).thenAnswer((_) => addTrack.future);
      if (!rejectPublication) addTrack.complete(models.TrackInfo());
      final cryptor = Completer<rtc.FrameCryptor>();
      when(() => encryption.addRtpSender(
          sender: sender,
          identity: 'alice',
          sid: 'mic')).thenAnswer((_) => cryptor.future);
      when(() => engine.negotiate()).thenAnswer((_) async {});
      when(() => encryption.discardUnpublishedSender(
          sender: sender,
          identity: 'alice',
          sid: 'mic')).thenAnswer((_) async {});

      final failure = StateError(
          rejectPublication ? 'addTrack rejected' : 'cryptor unavailable');
      final checked = expectLater(
          local.publishAudioTrack(mic, publishOptions: options),
          throwsA(same(failure)));
      await Future<void>.delayed(Duration.zero);
      verify(() => encryption.addRtpSender(
          sender: sender, identity: 'alice', sid: 'mic')).called(1);
      verifyNever(() => engine.negotiate());
      if (rejectPublication) {
        cryptor.complete(_Cryptor());
        await Future<void>.delayed(Duration.zero);
        verify(() => engine.negotiate()).called(1);
        addTrack.completeError(failure);
      } else {
        cryptor.completeError(failure);
      }
      await checked;
      if (rejectPublication) {
        verify(() => encryption.discardUnpublishedSender(
            sender: sender, identity: 'alice', sid: 'mic')).called(1);
      } else {
        verifyNever(() => engine.negotiate());
      }
      verify(() => mic.stop()).called(1);
      expect(local.audioTrackPublications, isEmpty);
    });
  }

  test('a pending camera publish cannot delay muting a live microphone',
      () async {
    final room = _Room();
    final engine = _Engine();
    final events = EventsEmitter<RoomEvent>();
    addTearDown(events.dispose);
    when(() => room.events).thenReturn(events);
    when(() => room.engine).thenReturn(engine);
    when(() => room.roomOptions).thenReturn(const RoomOptions());
    when(() => engine.isClosed).thenReturn(false);
    final local = await LocalParticipant.createFromInfo(
        room: room, info: models.ParticipantInfo(identity: 'alice'));
    addTearDown(local.dispose);
    final mic = _MicPublication();
    var muted = false;
    when(() => mic.source).thenReturn(TrackSource.microphone);
    when(() => mic.mute()).thenAnswer((_) async {
      muted = true;
    });
    when(mic.dispose).thenAnswer((_) async => true);
    local.trackPublications['mic'] = mic;

    final stream = _MediaStream();
    final capture = _MediaStreamTrack();
    when(capture.stop).thenAnswer((_) async {});
    when(stream.dispose).thenAnswer((_) async {});
    final camera = LocalVideoTrack(
        TrackSource.camera, stream, capture, const CameraCaptureOptions());
    addTearDown(camera.dispose);
    final preparation = Completer<void>();
    final options = VideoPublishOptions(
        configureEncodings: (_, __, ___) => preparation.future);
    final publishing = expectLater(
        local.publishVideoTrack(camera, publishOptions: options),
        throwsStateError);
    final mute = local.setMicrophoneEnabled(false);
    await Future<void>.delayed(Duration.zero);
    final mutedDuringPublish = muted;
    preparation.completeError(StateError('video unavailable'));
    await publishing;
    await mute;
    expect(mutedDuringPublish, isTrue);
    verify(capture.stop).called(1);
  });

  test('closed engine rejects audio publication before starting capture',
      () async {
    final room = _Room();
    final engine = _Engine();
    final events = EventsEmitter<RoomEvent>();
    addTearDown(events.dispose);
    when(() => room.events).thenReturn(events);
    when(() => room.engine).thenReturn(engine);
    when(() => room.e2eeManager).thenReturn(null);
    when(() => room.isDisposed).thenReturn(false);
    when(() => engine.isClosed).thenReturn(true);
    when(() => room.roomOptions).thenReturn(const RoomOptions());
    final local = await LocalParticipant.createFromInfo(
      room: room,
      info: models.ParticipantInfo(identity: 'alice'),
    );
    addTearDown(local.dispose);

    final mic = _Microphone();
    await expectLater(
      local.publishAudioTrack(mic),
      throwsA(isA<UnexpectedConnectionState>()),
    );
    verifyNever(() => mic.start());
  });

  test(
      'local audio track pairs explicit native recording starts with stop and cancels concurrent starts',
      () async {
    const channel = MethodChannel('livekit_client');
    final messenger =
        TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger;
    final nativeMethods = <String>[];
    Completer<void>? startEntered;
    Completer<void>? startGate;
    messenger.setMockMethodCallHandler(channel, (call) async {
      nativeMethods.add(call.method);
      if (call.method == 'startLocalRecording' && startGate != null) {
        final entered = startEntered;
        final gate = startGate!;
        startEntered = null;
        startGate = null;
        entered?.complete();
        await gate.future;
      }
      return null;
    });
    LocalAudioTrack.resetNativeRecordingStateForTest();
    LocalAudioTrack.debugSupportsExplicitAudioRecordingStart = true;
    addTearDown(() {
      LocalAudioTrack.resetNativeRecordingStateForTest();
      messenger.setMockMethodCallHandler(channel, null);
    });

    LocalAudioTrack createTrack() {
      final stream = _MediaStream();
      final mediaTrack = _MediaStreamTrack();
      when(() => mediaTrack.stop()).thenAnswer((_) async {});
      when(() => stream.dispose()).thenAnswer((_) async {});
      return LocalAudioTrack(
        TrackSource.microphone,
        stream,
        mediaTrack,
        const AudioCaptureOptions(),
      );
    }

    final first = createTrack();
    final second = createTrack();
    addTearDown(() async {
      await first.dispose();
      await second.dispose();
    });

    expect(await first.start(), isTrue);
    expect(await second.start(), isTrue);
    expect(nativeMethods, ['startLocalRecording', 'startLocalRecording']);

    await first.stop();
    expect(nativeMethods, ['startLocalRecording', 'startLocalRecording']);

    await second.stop();
    expect(nativeMethods, [
      'startLocalRecording',
      'startLocalRecording',
      'stopLocalRecording',
    ]);

    // Idempotent second stop does not invoke native again.
    await second.stop();
    expect(nativeMethods, [
      'startLocalRecording',
      'startLocalRecording',
      'stopLocalRecording',
    ]);

    // Stopping while startLocalRecording is still in flight cancels recording
    // once the native start returns and leaves the track inactive.
    nativeMethods.clear();
    final racing = createTrack();
    addTearDown(racing.dispose);
    final entered = Completer<void>();
    final gate = Completer<void>();
    startEntered = entered;
    startGate = gate;
    final startFuture = racing.start();
    await entered.future;
    await racing.stop();
    gate.complete();
    expect(await startFuture, isFalse);
    expect(racing.isActive, isFalse);
    expect(nativeMethods, ['startLocalRecording', 'stopLocalRecording']);
  });

  test(
      'room disconnect cleans up even when engine disconnect throws or emits immediately',
      () async {
    Future<void> verifyCleanup({required bool throwOnDisconnect}) async {
      final engine = _Engine();
      final signalClient = _SignalClient();
      final engineEvents = EventsEmitter<EngineEvent>();
      final signalEvents = EventsEmitter<SignalEvent>();
      addTearDown(() async {
        await engineEvents.dispose();
        await signalEvents.dispose();
      });

      when(() => engine.createListener())
          .thenAnswer((_) => EventsListener<EngineEvent>(engineEvents));
      when(() => engine.signalClient).thenReturn(signalClient);
      when(() => signalClient.createListener())
          .thenAnswer((_) => EventsListener<SignalEvent>(signalEvents));
      when(() => engine.connectOptions).thenReturn(const ConnectOptions());
      when(() => engine.roomOptions).thenReturn(const RoomOptions());
      when(() => engine.isPendingReconnect).thenReturn(false);
      when(() => engine.isClosed).thenReturn(false);
      when(() => engine.fullReconnectOnNext).thenReturn(false);
      when(() => engine.isFullReconnectInProgress).thenReturn(false);
      when(() => engine.connectionState).thenReturn(ConnectionState.connected);
      when(() => engine.cleanUp()).thenAnswer((_) async {});
      when(() => engine.dispose()).thenAnswer((_) async => true);

      final failure = StateError('signal leave failed');
      when(() => engine.disconnect()).thenAnswer((_) async {
        if (throwOnDisconnect) {
          throw failure;
        }
        engineEvents.emit(
          EngineDisconnectedEvent(reason: DisconnectReason.clientInitiated),
        );
      });

      final room = Room(engine: engine);
      addTearDown(room.dispose);

      if (throwOnDisconnect) {
        await expectLater(room.disconnect(), throwsA(same(failure)));
      } else {
        await room.disconnect();
      }
      verify(() => engine.cleanUp()).called(greaterThanOrEqualTo(1));
    }

    await verifyCleanup(throwOnDisconnect: false);
    await verifyCleanup(throwOnDisconnect: true);
  });

  test(
      'engine finishes client-initiated disconnect when signal socket closes without leave ack',
      () async {
    final signalClient = _SignalClient();
    final signalEvents = EventsEmitter<SignalEvent>();
    addTearDown(signalEvents.dispose);

    when(
      () => signalClient.createListener(
        synchronized: any(named: 'synchronized'),
      ),
    ).thenAnswer(
      (_) => EventsListener<SignalEvent>(signalEvents, synchronized: true),
    );
    when(() => signalClient.connectionState)
        .thenReturn(ConnectionState.connected);
    when(() => signalClient.sendLeave()).thenAnswer((_) async {});
    when(() => signalClient.cleanUp()).thenAnswer((_) async {});

    final engine = Engine(
      connectOptions: const ConnectOptions(),
      roomOptions: const RoomOptions(),
      signalClient: signalClient,
    );
    addTearDown(engine.dispose);

    final disconnected = Completer<DisconnectReason?>();
    final listener = engine.createListener();
    addTearDown(listener.dispose);
    listener.on<EngineDisconnectedEvent>((event) {
      if (!disconnected.isCompleted) {
        disconnected.complete(event.reason);
      }
    });

    await engine.disconnect();
    verify(() => signalClient.sendLeave()).called(1);
    expect(disconnected.isCompleted, isFalse);

    signalEvents.emit(
      SignalDisconnectedEvent(reason: DisconnectReason.disconnected),
    );
    expect(await disconnected.future, DisconnectReason.clientInitiated);
    verify(() => signalClient.cleanUp()).called(1);
  });
}
