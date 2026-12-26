// Exercise the vendored LiveKit transport with native WebRTC offers.
// ignore_for_file: implementation_imports, invalid_use_of_internal_member

import 'package:flutter_test/flutter_test.dart';
import 'package:flutter_webrtc/flutter_webrtc.dart' as rtc;
import 'package:livekit_client/livekit_client.dart';
import 'package:livekit_client/src/core/signal_client.dart';
import 'package:livekit_client/src/core/transport.dart';
import 'package:livekit_client/src/internal/types.dart';
import 'package:mocktail/mocktail.dart';

class _PeerConnection extends Mock implements rtc.RTCPeerConnection {}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  test('a disconnected offer reports a send failure without exporting SDP',
      () async {
    final client = SignalClient((_, {options, headers, networkOptions}) async =>
        throw StateError('Unexpected connection'));
    addTearDown(client.dispose);
    final result = client.events
        .waitFor<NegotiationStepEvent>(duration: const Duration(seconds: 1));
    expect(client.sendOffer(rtc.RTCSessionDescription('private SDP', 'offer')),
        isFalse);
    final event = await result;
    expect(event.step, NegotiationStep.offerSendFailed);
    expect(event.toString(), isNot(contains('private SDP')));
  });

  testWidgets('a replacement camera waits for its own answer', (tester) async {
    final pc = _PeerConnection();
    final offer = rtc.RTCSessionDescription(
        'v=0\r\nm=video 9 UDP/TLS/RTP/SAVPF 102\r\na=rtpmap:102 H264/90000\r\n',
        'offer');
    final previous = rtc.RTCSessionDescription('previous', 'answer');
    final replacement = rtc.RTCSessionDescription('replacement', 'answer');
    var outstanding = true;
    when(pc.getSignalingState).thenAnswer((_) async => outstanding
        ? rtc.RTCSignalingState.RTCSignalingStateHaveLocalOffer
        : rtc.RTCSignalingState.RTCSignalingStateStable);
    when(pc.getRemoteDescription).thenAnswer((_) async => null);
    when(() => pc.setRemoteDescription(previous)).thenAnswer((_) async {
      outstanding = false;
    });
    when(() => pc.setRemoteDescription(replacement)).thenAnswer((_) async {
      outstanding = false;
    });
    when(() => pc.createOffer(<String, dynamic>{}))
        .thenAnswer((_) async => offer);
    registerFallbackValue(offer);
    when(() => pc.setLocalDescription(any())).thenAnswer((invocation) async {
      final description =
          invocation.positionalArguments.single as rtc.RTCSessionDescription;
      outstanding = description.type != 'rollback';
    });
    when(pc.getSenders).thenAnswer((_) async => []);
    when(pc.close).thenAnswer((_) async {});
    when(pc.dispose).thenAnswer((_) async {});
    const options = ConnectOptions();
    final transport = await Transport.create(
      (_, [constraints = const <String, dynamic>{}]) async => pc,
      connectOptions: options,
    );
    final offers = <int>[];
    transport.onOffer = (_, id) => offers.add(id);
    var ready = false;
    final handoff = transport.negotiateAndWaitForAnswer().then((_) {
      ready = true;
    });
    await tester.pump(options.timeouts.debounce);
    expect(offers, isEmpty);
    await transport.setRemoteDescription(previous);
    expect(offers, hasLength(1));
    expect(ready, isFalse);
    await transport.setRemoteDescription(replacement, offerId: offers.single);
    await handoff;
    expect(ready, isTrue);

    when(() => pc.setRemoteDescription(replacement))
        .thenThrow(StateError('rejected'));
    final rejected = expectLater(transport.negotiateAndWaitForAnswer(),
        throwsA(isA<NegotiationError>()));
    // A duplicate legacy answer during debounce belongs to the old offer.
    await transport.setRemoteDescription(previous);
    await tester.pump(options.timeouts.debounce);
    await transport.setRemoteDescription(previous, offerId: offers.first);
    expect(outstanding, isTrue);
    await transport.setRemoteDescription(replacement, offerId: offers.last);
    await rejected;
    verify(() => pc.setRemoteDescription(previous)).called(1);
    expect(outstanding, isFalse);

    final timedOut = expectLater(transport.negotiateAndWaitForAnswer(),
        throwsA(isA<NegotiationError>()));
    await tester.pump(options.timeouts.publish);
    await timedOut;
    expect(outstanding, isFalse);

    final interrupted = expectLater(transport.negotiateAndWaitForAnswer(),
        throwsA(isA<NegotiationError>()));
    await tester.pump(options.timeouts.debounce);
    expect(offers, hasLength(4));
    await transport.dispose();
    await interrupted;
  });

  test('a rejected ICE restart reports failure and stops buffering candidates',
      () async {
    final pc = _PeerConnection();
    final offer = rtc.RTCSessionDescription('v=0\r\n', 'offer');
    final answer = rtc.RTCSessionDescription('rejected', 'answer');
    final candidate = rtc.RTCIceCandidate('candidate', '0', 0);
    when(pc.getSignalingState)
        .thenAnswer((_) async => rtc.RTCSignalingState.RTCSignalingStateStable);
    when(pc.restartIce).thenAnswer((_) async {});
    when(() => pc.createOffer({'iceRestart': true}))
        .thenAnswer((_) async => offer);
    when(() => pc.setLocalDescription(offer)).thenAnswer((_) async {});
    when(() => pc.setRemoteDescription(answer))
        .thenThrow(StateError('rejected'));
    when(pc.getRemoteDescription).thenAnswer(
        (_) async => rtc.RTCSessionDescription('previous', 'answer'));
    when(() => pc.addCandidate(candidate)).thenAnswer((_) async {});
    when(pc.getSenders).thenAnswer((_) async => []);
    when(pc.close).thenAnswer((_) async {});
    when(pc.dispose).thenAnswer((_) async {});
    final transport = await Transport.create(
      (_, [constraints = const <String, dynamic>{}]) async => pc,
      connectOptions: const ConnectOptions(),
    );
    addTearDown(transport.dispose);
    final failures = <Object>[];
    transport.onNegotiationError = failures.add;
    late int offerId;
    transport.onOffer = (_, id) => offerId = id;
    await transport.createAndSendOffer(const RTCOfferOptions(iceRestart: true));
    await transport.setRemoteDescription(answer, offerId: offerId);
    expect(failures, [isA<NegotiationError>()]);
    await transport.addIceCandidate(candidate);
    verify(() => pc.addCandidate(candidate)).called(1);
  });

  test('adding a single-payload camera to a live microphone sends the offer',
      () async {
    const sdp = 'v=0\r\n'
        'o=- 123 2 IN IP4 127.0.0.1\r\n'
        's=-\r\nt=0 0\r\n'
        'm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n'
        'a=rtpmap:111 opus/48000/2\r\n'
        'm=video 9 UDP/TLS/RTP/SAVPF 96\r\n'
        'a=sendonly\r\n'
        'a=msid:stream camera\r\n'
        'a=rtpmap:96 VP8/90000\r\n';
    final pc = _PeerConnection();
    final offer = rtc.RTCSessionDescription(sdp, 'offer');
    when(pc.getSignalingState)
        .thenAnswer((_) async => rtc.RTCSignalingState.RTCSignalingStateStable);
    when(() => pc.createOffer(<String, dynamic>{}))
        .thenAnswer((_) async => offer);
    when(() => pc.setLocalDescription(offer)).thenAnswer((_) async {});
    when(pc.getSenders).thenAnswer((_) async => []);
    when(pc.close).thenAnswer((_) async {});
    when(pc.dispose).thenAnswer((_) async {});
    final transport = await Transport.create(
      (_, [constraints = const <String, dynamic>{}]) async => pc,
      connectOptions: const ConnectOptions(),
    );
    addTearDown(transport.dispose);
    transport.setTrackBitrateInfo(TrackBitrateInfo(
      cid: 'camera',
      transceiver: null,
      codec: 'vp8',
      maxbr: 500,
    ));
    final steps = <NegotiationStep>[];
    transport.onNegotiationStep = steps.add;
    final sent = <String?>[];
    transport.onOffer = (description, _) => sent.add(description.sdp);

    await transport.createAndSendOffer();
    expect(sent.single, contains('a=rtpmap:111 opus/48000/2'));
    expect(sent.single, contains('a=fmtp:96 x-google-start-bitrate=450'));

    // Once the initial hint has been applied, preserve native SDP verbatim.
    offer.sdp = sdp;
    await transport.createAndSendOffer();
    expect(sent.last, sdp);
    verify(() => pc.setLocalDescription(offer)).called(2);
    expect(steps, isEmpty);

    when(() => pc.setLocalDescription(offer))
        .thenThrow(StateError('private SDP'));
    await expectLater(
        transport.createAndSendOffer(), throwsA(isA<NegotiationError>()));
    expect(steps, [NegotiationStep.localOfferRejected]);
    expect(sent, hasLength(2));
  });
}
