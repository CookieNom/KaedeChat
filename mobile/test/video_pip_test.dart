import 'dart:async';

import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:flutter_webrtc/flutter_webrtc.dart' as rtc;
import 'package:kaede_mobile/src/features/voice/voice_session.dart';
import 'package:kaede_mobile/src/platform/video_pip.dart';
import 'package:livekit_client/livekit_client.dart';
import 'package:mocktail/mocktail.dart' show Mock, when;
import 'package:shared_preferences/shared_preferences.dart';

class _Local extends Mock implements LocalParticipant {}

class _Remote extends Mock implements RemoteParticipant {}

class _Publication extends Mock
    implements RemoteTrackPublication<RemoteVideoTrack> {}

class _RemoteVideo extends Mock implements RemoteVideoTrack {}

_Publication _video(TrackSource source) {
  final track = _RemoteVideo();
  when(() => track.isDisposed).thenReturn(false);
  final publication = _Publication();
  when(() => publication.source).thenReturn(source);
  when(() => publication.track).thenReturn(track);
  when(() => publication.muted).thenReturn(false);
  when(() => publication.enabled).thenReturn(true);
  when(() => publication.subscribed).thenReturn(true);
  return publication;
}

class _MediaTrack extends Fake implements rtc.MediaStreamTrack {
  @override
  String get id => 'remote-camera';
}

class _VideoTrack extends Fake implements VideoTrack {
  @override
  rtc.MediaStreamTrack get mediaStreamTrack => _MediaTrack();
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  const channel = MethodChannel('chat.kaede.mobile/video_pip');
  final messenger =
      TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger;

  Future<void> visibility(bool active) => messenger.handlePlatformMessage(
        channel.name,
        const StandardMethodCodec()
            .encodeMethodCall(MethodCall('state', active)),
        (_) {},
      );

  test('PiP follows watched shares, speaking cameras and voice avatars', () {
    final me = _Local();
    final remotes = <String, RemoteParticipant>{};
    ({Participant participant, VideoTrack? track}) target(
            [List<String> watched = const []]) =>
        selectPipTarget(
          local: me,
          remotes: remotes,
          watchedScreens: watched,
          localSpeaking: false,
        )!;

    expect(target(), (participant: me, track: null));
    final viewer = _Remote();
    final speaker = _Remote();
    final idleCamera = _video(TrackSource.camera);
    final talkingCamera = _video(TrackSource.camera);
    final screen = _video(TrackSource.screenShareVideo);
    when(() => viewer.isSpeaking).thenReturn(false);
    when(() => viewer.videoTrackPublications).thenReturn([idleCamera, screen]);
    when(() => speaker.isSpeaking).thenReturn(true);
    when(() => speaker.videoTrackPublications).thenReturn([talkingCamera]);
    remotes['viewer'] = viewer;
    remotes['speaker'] = speaker;

    expect(target().track, same(talkingCamera.track));
    expect(target(['viewer']).track, same(screen.track));
    when(() => screen.subscribed).thenReturn(false);
    expect(target(['viewer']).track, same(talkingCamera.track));
    when(() => talkingCamera.muted).thenReturn(true);
    expect(target(), (participant: speaker, track: null));
    when(() => speaker.isSpeaking).thenReturn(false);
    expect(target().track, same(idleCamera.track));
  });

  testWidgets('voice PiP updates the ring and rejects late data after hangup',
      (tester) async {
    SharedPreferences.setMockInitialValues({});
    final configurations = <MethodCall>[];
    messenger.setMockMethodCallHandler(channel, (call) async {
      configurations.add(call);
      return true;
    });
    final photo = Completer<Uint8List?>();
    final nextPhoto = Completer<Uint8List?>();
    final uri = Uri.https('chat.example', '/first');
    final pip = VideoPip(
      onChanged: () {},
      loadAvatar: (requested) =>
          requested == uri ? photo.future : nextPhoto.future,
    );
    addTearDown(() {
      pip.dispose();
      messenger.setMockMethodCallHandler(channel, null);
    });
    pip.configure(null, avatar: (initial: 'K', image: uri, speaking: false));
    await tester.pump();
    expect(configurations.last.arguments['enabled'], isTrue);
    expect(configurations.last.arguments['initial'], 'K');
    expect(configurations.last.arguments['trackId'], isNull);
    await visibility(true);
    expect(pip.active, isTrue);
    pip.configure(null, avatar: (initial: 'K', image: uri, speaking: true));
    await tester.pump();
    expect(configurations.last.arguments['speaking'], isTrue);
    photo.complete(Uint8List.fromList([1, 2]));
    await tester.pump();
    expect(configurations.last.arguments['avatar'], [1, 2]);
    expect(configurations.last.arguments['speaking'], isTrue);

    pip.configure(null, avatar: (
      initial: 'A',
      image: Uri.https('chat.example', '/next'),
      speaking: false,
    ));
    await tester.pump();
    expect(configurations.last.arguments, containsPair('avatar', null));
    pip.configure(null);
    expect(pip.active, isFalse);
    nextPhoto.complete(Uint8List.fromList([3]));
    await visibility(true);
    await tester.pump();
    expect(configurations.last.arguments['enabled'], isFalse);
    expect(pip.active, isFalse);
  }, variant: TargetPlatformVariant.only(TargetPlatform.iOS));

  testWidgets('PiP honors its saved preference and native visibility',
      (tester) async {
    SharedPreferences.setMockInitialValues({VideoPip.preferenceKey: false});
    final configurations = <MethodCall>[];
    messenger.setMockMethodCallHandler(channel, (call) async {
      configurations.add(call);
      return true;
    });
    var changes = 0;
    final pip = VideoPip(onChanged: () => changes++);
    pip.configure(_VideoTrack());
    await tester.pump();
    expect(pip.enabled, isFalse);
    expect(configurations.last.arguments['enabled'], isFalse);
    await pip.setEnabled(true);
    await tester.pump();
    expect(configurations.last.arguments['enabled'], isTrue);
    expect(configurations.last.arguments['trackId'], 'remote-camera');
    expect(pip.active,
        isFalse); // Preference alone never counts as a visible viewer.
    await visibility(true);
    expect(pip.active, isTrue);
    await visibility(false);
    expect(pip.active, isFalse);
    await pip.setEnabled(false);
    await tester.pump();
    expect(configurations.last.arguments['enabled'], isFalse);
    expect(
        (await SharedPreferences.getInstance()).getBool(VideoPip.preferenceKey),
        isFalse);
    expect(changes, greaterThan(0));
    pip.dispose();
    await tester.pump();
    messenger.setMockMethodCallHandler(channel, null);
  });
}
