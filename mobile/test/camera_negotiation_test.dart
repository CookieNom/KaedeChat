// Exercise the vendored LiveKit transport with native WebRTC offers.
// ignore_for_file: implementation_imports, invalid_use_of_internal_member

import 'package:flutter_test/flutter_test.dart';
import 'package:flutter_webrtc/flutter_webrtc.dart' as rtc;
import 'package:livekit_client/livekit_client.dart';
import 'package:livekit_client/src/core/signal_client.dart';
import 'package:livekit_client/src/core/transport.dart';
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
    client.sendOffer(rtc.RTCSessionDescription('private SDP', 'offer'));
    final event = await result;
    expect(event.step, NegotiationStep.offerSendFailed);
    expect(event.toString(), isNot(contains('private SDP')));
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
    transport.onOffer = (description) => sent.add(description.sdp);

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
