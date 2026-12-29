import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:math';

import 'package:audioplayers/audioplayers.dart';
import 'package:cryptography/cryptography.dart';
import 'package:flutter/foundation.dart';
import 'package:flutter/services.dart'
    show MethodChannel, PlatformException, MissingPluginException;
import 'package:flutter/widgets.dart' show StringCharacters;
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_webrtc/flutter_webrtc.dart' as rtc;
import 'package:kaede_mobile/src/api/kaede_repository.dart';
import 'package:kaede_mobile/src/api/media_urls.dart';
import 'package:kaede_mobile/src/api/rtc_routing.dart';
import 'package:kaede_mobile/src/api/stage_instances_repository.dart';
import 'package:kaede_mobile/src/app/mobile_controller.dart';
import 'package:kaede_mobile/src/app/providers.dart';
import 'package:kaede_mobile/src/auth/session_vault.dart';
import 'package:kaede_mobile/src/core/debug_log.dart';
import 'package:kaede_mobile/src/core/errors.dart';
import 'package:kaede_mobile/src/core/refs.dart';
import 'package:kaede_mobile/src/domain/guild_hierarchy.dart';
import 'package:kaede_mobile/src/domain/models.dart';
import 'package:kaede_mobile/src/e2ee/client.dart';
import 'package:kaede_mobile/src/features/voice/adaptive_video.dart';
import 'package:kaede_mobile/src/features/voice/e2ee_policy.dart';
import 'package:kaede_mobile/src/features/voice/media_quality.dart';
import 'package:kaede_mobile/src/l10n/language_controller.dart';
import 'package:kaede_mobile/src/platform/video_pip.dart';
import 'package:kaede_mobile/src/platform/voice_background_service.dart';
import 'package:kaede_mobile/src/protocol/generated.dart';
import 'package:livekit_client/livekit_client.dart';
import 'package:permission_handler/permission_handler.dart' as permissions;

@visibleForTesting
String? previousVoiceConnection(String value, String scope) {
  final parts = value.split('|');
  if (parts.length != 2 ||
      parts.first != scope ||
      !RegExp(r'^[a-zA-Z0-9_-]{43}$').hasMatch(parts.last)) {
    return null;
  }
  return parts.last;
}

final voiceSessionProvider = ChangeNotifierProvider<VoiceSession>((ref) {
  final controller = ref.watch(mobileControllerProvider.notifier);
  final session = VoiceSession(
    ref.watch(repositoryProvider),
    controller.e2eeClient,
    participantUser: (channel, participant) =>
        participant == null || participant is LocalParticipant
            ? controller.currentState.user
            : knownVoiceParticipantUser(
                controller.currentState, channel, participant.identity),
    voiceStatePublisher: ({required selfMute, required selfDeaf}) =>
        controller.gateway.setSelfVoiceState(
      selfMute: selfMute,
      selfDeaf: selfDeaf,
    ),
  );
  controller.leaveNativeCall = (call) async {
    if (session.callRef == call) await session.leave();
  };
  session.allowPip(controller.currentState.phase == SessionPhase.ready);
  EntityRef? previousCall;
  session.addListener(() {
    final endedCall = previousCall;
    previousCall = session.callRef;
    if (endedCall != null && endedCall != previousCall) {
      controller.localCallEnded(endedCall);
    }
  });
  final soundboardSubscription = controller.soundboardEvents.listen(
    (event) => unawaited(session.playSoundboardEvent(event)),
  );
  ref.onDispose(() {
    controller.leaveNativeCall = null;
    if (session.callRef case final call?) {
      unawaited(controller.systemCalls.end(call.wire));
      unawaited(controller.push.dismissCall(call.wire));
    }
    unawaited(soundboardSubscription.cancel());
  });
  return session;
});

KaedeUser? knownVoiceParticipantUser(
  MobileState state,
  KaedeChannel channel,
  String identity, {
  GuildMember? targetMember,
}) {
  EntityRef reference;
  try {
    reference = EntityRef.parse(identity);
  } on FormatException {
    return null;
  }
  if (state.user?.ref == reference) return state.user;
  final profile = state.userProfiles[reference];
  if (profile != null) return profile;
  final member = targetMember ??
      guildMemberByRef(
        state.guildMembers[channel.guildRef] ?? const <GuildMember>[],
        reference,
      );
  if (member != null) return member.user;
  for (final user in channel.recipients) {
    if (user.ref == reference) return user;
  }
  for (final dm in state.dms) {
    for (final user in dm.recipients) {
      if (user.ref == reference) return user;
    }
  }
  return null;
}

/// iOS shows a single remote video, or a participant's avatar while waiting
/// for video. A local share would show the phone recording its own PiP.
({Participant participant, VideoTrack? track})? selectPipTarget({
  required LocalParticipant? local,
  required Map<String, RemoteParticipant> remotes,
  required Iterable<String> watchedScreens,
  required bool localSpeaking,
}) {
  RemoteVideoTrack? video(RemoteParticipant person, TrackSource source) {
    for (final publication in person.videoTrackPublications) {
      if (publication.source != source ||
          publication.muted ||
          !publication.enabled ||
          !publication.subscribed) {
        continue;
      }
      final track = publication.track;
      if (track != null && !track.isDisposed) return track;
    }
    return null;
  }

  for (final identity in watchedScreens) {
    final person = remotes[identity];
    if (person == null) continue;
    final share = video(person, TrackSource.screenShareVideo);
    if (share != null) return (participant: person, track: share);
  }

  RemoteParticipant? speaker;
  ({Participant participant, VideoTrack track})? camera;
  for (final person in remotes.values) {
    final track = video(person, TrackSource.camera);
    if (person.isSpeaking) {
      if (track != null) return (participant: person, track: track);
      speaker ??= person;
    } else if (track != null) {
      camera ??= (participant: person, track: track);
    }
  }
  if (speaker != null) return (participant: speaker, track: null);
  if (localSpeaking && local != null) return (participant: local, track: null);
  if (camera != null) return camera;
  if (remotes.isNotEmpty) {
    return (participant: remotes.values.first, track: null);
  }
  return local == null ? null : (participant: local, track: null);
}

class _FrameKeyOptions extends rtc.KeyProviderOptions {
  _FrameKeyOptions()
      : super(
          sharedKey: true,
          ratchetSalt: Uint8List.fromList(utf8.encode('kaede-livekit-v1')),
          ratchetWindowSize: 16,
          keyDerivationAlgorithm: rtc.KeyDerivationAlgorithm.kHKDF,
          discardFrameWhenCryptorNotReady: true,
        );

  @override
  Map<String, dynamic> toJson() => {...super.toJson(), 'keySize': 256};
}

typedef VoiceAudioRoute = CallAudioRoute;

typedef VoiceAudioOutputOption = ({
  VoiceAudioRoute route,
  String? deviceLabel,
});

List<VoiceAudioOutputOption> voiceAudioOptions(
  Map<String, String> devices, {
  required bool bluetoothAllowed,
}) =>
    [
      if (devices.isEmpty || devices.containsKey('phone'))
        (route: VoiceAudioRoute.phone, deviceLabel: null),
      (route: VoiceAudioRoute.speaker, deviceLabel: null),
      if (bluetoothAllowed && devices.containsKey('bluetooth'))
        (route: VoiceAudioRoute.bluetooth, deviceLabel: devices['bluetooth']),
    ];

enum VoiceConnectionPhase { idle, connecting, reconnecting, connected }

enum VoiceResumeAction {
  none,
  retryProtectedJoin,
  activateBackgroundService,
  restoreConnectedMedia,
  recoverDisconnectedRoom,
}

@visibleForTesting
bool voiceChannelCanUseVad(
  KaedeChannel channel, {
  bool stageCanSpeak = false,
}) =>
    channel.type == ChannelType.stage
        ? stageCanSpeak
        : channel.allows(Permission.speak) && channel.allows(Permission.useVad);

@visibleForTesting
({bool canSpeak, bool canStream, bool canUseVad}) voiceChannelCapabilities(
  KaedeChannel channel, {
  required bool authoritativeCanSpeak,
  required bool authoritativeCanStream,
}) {
  final stage = channel.type == ChannelType.stage;
  final canSpeak =
      authoritativeCanSpeak && (stage || channel.allows(Permission.speak));
  final canStream =
      authoritativeCanStream && (stage || channel.allows(Permission.stream));
  return (
    canSpeak: canSpeak,
    canStream: canStream,
    canUseVad: voiceChannelCanUseVad(
      channel,
      stageCanSpeak: canSpeak,
    ),
  );
}

@visibleForTesting
bool validSoundboardMediaCapability({
  required Uri? download,
  required String authorityDomain,
  required String mediaOrigin,
}) {
  try {
    Domain(authorityDomain);
  } on FormatException {
    return false;
  }
  final origin = Uri.tryParse(mediaOrigin);
  if (download == null ||
      origin == null ||
      download.scheme != 'https' ||
      origin.scheme != 'https' ||
      origin.host.isEmpty ||
      (origin.path.isNotEmpty && origin.path != '/') ||
      origin.hasQuery ||
      origin.hasFragment ||
      origin.userInfo.isNotEmpty ||
      download.userInfo.isNotEmpty ||
      download.hasFragment) {
    return false;
  }
  return download.scheme == origin.scheme &&
      download.host == origin.host &&
      download.port == origin.port;
}

typedef MobileVoiceStatePublisher = Future<void> Function({
  required bool selfMute,
  required bool selfDeaf,
});

@visibleForTesting
bool voiceMicrophoneRequested({
  required bool pushToTalk,
  required bool pushHeld,
  required bool appActive,
}) =>
    !pushToTalk || (appActive && pushHeld);

@visibleForTesting
enum VoiceServiceAction { none, start, reuse, waitForResume }

@visibleForTesting
VoiceServiceAction resolveVoiceServiceAction({
  required bool isAndroid,
  required bool appActive,
  required bool recovering,
  required bool serviceActive,
}) {
  if (!isAndroid) return VoiceServiceAction.none;
  if (recovering && serviceActive) return VoiceServiceAction.reuse;
  return appActive
      ? VoiceServiceAction.start
      : VoiceServiceAction.waitForResume;
}

const _voiceBluetoothDeniedMessage =
    'Allow Nearby devices access to find and use Bluetooth headsets.';
const _voiceBluetoothSettingsMessage =
    'Bluetooth access is disabled. Enable Nearby devices for Kaede in system settings to use a headset.';

@visibleForTesting
VoiceResumeAction resolveVoiceResumeAction({
  required bool connecting,
  required bool hasRoom,
  required ConnectionState? connectionState,
  required bool recoverableDisconnect,
  bool pendingJoin = false,
}) {
  if (!connecting && !hasRoom && pendingJoin) {
    return VoiceResumeAction.retryProtectedJoin;
  }
  if (connecting || !hasRoom || connectionState == null) {
    return VoiceResumeAction.none;
  }
  return switch (connectionState) {
    ConnectionState.connected => VoiceResumeAction.restoreConnectedMedia,
    ConnectionState.reconnecting => VoiceResumeAction.activateBackgroundService,
    ConnectionState.disconnected when recoverableDisconnect =>
      VoiceResumeAction.recoverDisconnectedRoom,
    ConnectionState.connecting ||
    ConnectionState.disconnected =>
      VoiceResumeAction.none,
  };
}

@visibleForTesting
final class VoiceMediaRestoreResult {
  const VoiceMediaRestoreResult({
    required this.camera,
    required this.screen,
    required this.cameraFailed,
    required this.screenFailed,
  });

  final bool camera;
  final bool screen;
  final bool cameraFailed;
  final bool screenFailed;

  bool get failed => cameraFailed || screenFailed;
}

@visibleForTesting
Future<VoiceMediaRestoreResult> restoreVoiceMediaIntent({
  required bool canStream,
  required bool cameraRequested,
  required bool screenRequested,
  required Future<void> Function() publishCamera,
  required Future<void> Function() publishScreen,
}) async {
  if (!canStream) {
    return const VoiceMediaRestoreResult(
      camera: false,
      screen: false,
      cameraFailed: false,
      screenFailed: false,
    );
  }
  var camera = false;
  var screen = false;
  var cameraFailed = false;
  var screenFailed = false;
  if (cameraRequested) {
    try {
      await publishCamera();
      camera = true;
    } on Object {
      cameraFailed = true;
    }
  }
  if (screenRequested) {
    try {
      await publishScreen();
      screen = true;
    } on Object {
      screenFailed = true;
    }
  }
  return VoiceMediaRestoreResult(
    camera: camera,
    screen: screen,
    cameraFailed: cameraFailed,
    screenFailed: screenFailed,
  );
}

@visibleForTesting
Future<List<Object>> disposeVoiceRoomResources({
  Future<void> Function()? stopSoundboard,
  Future<void> Function()? finishCues,
  Future<void> Function()? stopBroadcastExtension,
  Future<void> Function()? stopBackgroundService,
  Future<void> Function()? stopMicrophone,
  Future<void> Function()? disconnectRoom,
  Future<void> Function()? disposeEvents,
  Future<void> Function()? disposeRoom,
}) async {
  final errors = <Object>[];
  for (final operation in <Future<void> Function()?>[
    stopSoundboard,
    finishCues,
    stopBroadcastExtension,
    stopBackgroundService,
    stopMicrophone,
    disconnectRoom,
    disposeEvents,
    disposeRoom,
  ]) {
    if (operation == null) continue;
    try {
      await operation();
    } on Object catch (error) {
      errors.add(error);
    }
  }
  return List.unmodifiable(errors);
}

@visibleForTesting
Future<List<Object>> disposeTerminalVoiceResources({
  required Future<void> Function() stopBackgroundService,
  required Future<void> Function() disposeEvents,
  required Future<void> Function() disposeRoom,
}) =>
    disposeVoiceRoomResources(
      stopBackgroundService: stopBackgroundService,
      disposeEvents: disposeEvents,
      disposeRoom: disposeRoom,
    );

@visibleForTesting
bool voiceBluetoothPermissionsGranted(
  Iterable<permissions.PermissionStatus> statuses,
) =>
    statuses.every((status) => status.isGranted);

@visibleForTesting
String voiceBluetoothPermissionMessage(
  Iterable<permissions.PermissionStatus> statuses,
) {
  final blockedInSettings = statuses.any(
    (status) => status.isPermanentlyDenied || status.isRestricted,
  );
  return blockedInSettings
      ? _voiceBluetoothSettingsMessage
      : _voiceBluetoothDeniedMessage;
}

@visibleForTesting
bool voiceDisconnectIsRecoverable(DisconnectReason? reason) => switch (reason) {
      null ||
      DisconnectReason.unknown ||
      DisconnectReason.serverShutdown ||
      DisconnectReason.disconnected ||
      DisconnectReason.signalingConnectionFailure ||
      DisconnectReason.reconnectAttemptsExceeded ||
      DisconnectReason.migration ||
      DisconnectReason.signalClose ||
      DisconnectReason.connectionTimeout ||
      DisconnectReason.mediaFailure =>
        true,
      DisconnectReason.clientInitiated ||
      DisconnectReason.duplicateIdentity ||
      DisconnectReason.participantRemoved ||
      DisconnectReason.roomDeleted ||
      DisconnectReason.stateMismatch ||
      DisconnectReason.joinFailure ||
      DisconnectReason.roomClosed ||
      DisconnectReason.userUnavailable ||
      DisconnectReason.userRejected ||
      DisconnectReason.sipTrunkFailure ||
      DisconnectReason.agentError =>
        false,
    };

@visibleForTesting
VoiceConnectionPhase resolveVoiceConnectionPhase({
  required bool connecting,
  required bool hasRoom,
  required ConnectionState? connectionState,
  required bool recoverableDisconnect,
}) {
  if (connecting || connectionState == ConnectionState.connecting) {
    return VoiceConnectionPhase.connecting;
  }
  if (!hasRoom || connectionState == null) return VoiceConnectionPhase.idle;
  return switch (connectionState) {
    ConnectionState.connected => VoiceConnectionPhase.connected,
    ConnectionState.reconnecting => VoiceConnectionPhase.reconnecting,
    ConnectionState.disconnected => recoverableDisconnect
        ? VoiceConnectionPhase.reconnecting
        : VoiceConnectionPhase.idle,
    ConnectionState.connecting => VoiceConnectionPhase.connecting,
  };
}

KaedeChannel? findVoiceSessionChannel({
  required EntityRef target,
  required Iterable<KaedeChannel> directMessages,
  required Iterable<KaedeGuild> guilds,
}) {
  for (final channel in directMessages) {
    if (channel.ref == target) return channel;
  }
  for (final guild in guilds) {
    for (final channel in guild.channels) {
      if (channel.ref == target) return channel;
    }
  }
  return null;
}

String voiceDisconnectMessage(DisconnectReason? reason) => switch (reason) {
      DisconnectReason.duplicateIdentity =>
        'Voice moved to another device. This device will stay disconnected unless you explicitly move voice back here.',
      DisconnectReason.serverShutdown =>
        'The voice server restarted. Rejoin in a moment.',
      DisconnectReason.participantRemoved =>
        'This voice connection was ended from another device or by a moderator. It will not reconnect automatically.',
      DisconnectReason.roomDeleted => 'This voice room no longer exists.',
      DisconnectReason.stateMismatch =>
        'The voice session was out of date. Rejoin the channel.',
      DisconnectReason.joinFailure =>
        'Kaede could not join voice. Check your connection and permissions, then try again.',
      DisconnectReason.signalingConnectionFailure ||
      DisconnectReason.reconnectAttemptsExceeded =>
        'The connection to voice was lost. Check your connection and rejoin.',
      DisconnectReason.clientInitiated => 'You left voice.',
      _ => 'Voice disconnected. Check your connection and rejoin.',
    };

/// Only count advancing microphone samples with unchanged cumulative energy.
final class SilentMicrophoneWarning {
  num? _energy;
  num _start = 0;
  num _last = 0;
  int _nextWarningAt = 0;
  bool _visible = false;

  bool get visible => _visible;

  void dismiss() {
    _energy = null;
    _visible = false;
  }

  void observe(num? energy, num? seconds, int nowMs) {
    if (energy == null ||
        seconds == null ||
        !energy.isFinite ||
        !seconds.isFinite) {
      dismiss();
      return;
    }
    if (_energy != energy || seconds <= _last || seconds - _last > 8) {
      _visible = false;
      _energy = energy;
      _start = seconds;
    }
    _last = seconds;
    if (!_visible && seconds - _start >= 20 && nowMs >= _nextWarningAt) {
      _visible = true;
      _nextWarningAt = nowMs + const Duration(minutes: 10).inMilliseconds;
    }
  }
}

/// Uses existing speaker reports only. Never count gaps as loud audio.
final class VoiceFeedbackWarning {
  String? _peer;
  int _start = 0;
  int _last = 0;
  int _nextWarningAt = 0;
  bool _visible = false;

  bool get visible => _visible;

  void observe(String? peer, int nowMs) {
    if (peer == null) {
      dismiss();
      return;
    }
    if (peer != _peer || nowMs - _last > 1000) {
      _visible = false;
      _peer = peer;
      _start = nowMs;
    }
    _last = nowMs;
    if (!_visible && nowMs >= _nextWarningAt && nowMs - _start >= 3000) {
      _visible = true;
      _nextWarningAt = nowMs + const Duration(minutes: 10).inMilliseconds;
    }
  }

  void dismiss() {
    _visible = false;
    _peer = null;
  }
}

/// Owns mobile voice independently of the currently visible route.
///
/// The room must not belong to a channel widget: otherwise navigating to chat,
/// settings, or the app switcher tears down a healthy call. A monotonically
/// increasing generation fences late token and LiveKit completions when a user
/// switches rooms quickly.
final class VoiceSession extends ChangeNotifier {
  VoiceSession(
    this._repository,
    this._e2eeClient, {
    required KaedeUser? Function(KaedeChannel, Participant?) participantUser,
    required MobileVoiceStatePublisher voiceStatePublisher,
    VoiceBackgroundService backgroundService = const VoiceBackgroundService(),
  })  : _participantUser = participantUser,
        _voiceStatePublisher = voiceStatePublisher,
        _backgroundService = backgroundService {
    videoPip = VideoPip(onChanged: () {
      _adaptiveVideo?.setVideoVisible(_appActive || videoPip.active);
      _notify();
    });
    addListener(_syncPip);
    unawaited(_loadMediaQuality());
  }

  late final VideoPip videoPip;
  final KaedeUser? Function(KaedeChannel, Participant?) _participantUser;
  final KaedeRepository _repository;
  final Future<MobileE2EEClient> Function() _e2eeClient;
  final MobileVoiceStatePublisher _voiceStatePublisher;
  final VoiceBackgroundService _backgroundService;
  static const _cueChannel = MethodChannel('chat.kaede.mobile/voice_cues');
  Room? _audibleRoom;

  Future<void> _playCue(String cue) async {
    try {
      await _cueChannel.invokeMethod<void>(cue);
    } on PlatformException {
      // A system audio interruption must not interrupt the voice session.
    } on MissingPluginException {
      // Voice cues are available on Android and iOS.
    }
  }

  Future<void> _stopMicrophoneCapture(Room room) async {
    final participant = room.localParticipant;
    if (participant == null) return;
    try {
      await participant.setMicrophoneEnabled(
        false,
        audioCaptureOptions: const AudioCaptureOptions(
          stopAudioCaptureOnMute: true,
        ),
      );
    } on Object {
      // Fall through to stop any local audio tracks directly.
    }
    for (final publication in participant.audioTrackPublications.toList()) {
      try {
        await publication.track?.stop();
      } on Object {
        // Continue stopping remaining local audio tracks.
      }
    }
  }

  AudioPlayer? _soundboardPlayer;
  String? _connectionId;
  int? _grantGeneration;
  String? _pendingRecoveryId;
  bool _restoring = false;
  Timer? _recoveryTimer;
  int _recoveryAttempts = 0;
  DateTime? _lastRecovery;

  static const _resumeKey = 'kaede.voice.resume.v1';
  final _storage = const SessionVault().storage;

  Future<String?> _readPrevious(String scope) async {
    try {
      final value = await _storage.read(key: _resumeKey);
      if (value == null) return null;
      return previousVoiceConnection(value, scope);
    } on Object {
      return null;
    }
  }

  Future<void> _savePrevious(String? value) async {
    try {
      await _storage.write(key: _resumeKey, value: value);
    } on Object {
      // Storage may be locked. A live session can still recover in memory.
    }
  }

  Future<void> reconnect() async {
    final target = _channel;
    if (target == null ||
        _connecting ||
        _restoring ||
        !connected ||
        _disposed) {
      return;
    }
    _recoveryAttempts = 0;
    await connect(target, callRef: _callRef, force: true);
  }

  void _cancelRecovery() {
    _recoveryTimer?.cancel();
    _recoveryTimer = null;
  }

  String? _activeElsewhereClient;
  EntityRef? _endedCallRef;
  static const _backgroundServiceError =
      'Voice is connected, but Android could not keep the call active in the background.';
  Room? _room;
  EventsListener<RoomEvent>? _events;
  KaedeChannel? _channel;
  EntityRef? _callRef;
  var _generation = 0;
  var _connecting = false;
  var _muted = false;
  var _microphoneGeneration = 0;
  var _microphoneBusy = false;
  var _initialMicrophoneStarting = false;
  var _backgroundServiceActive = false;
  var _backgroundServiceHasMicrophone = false;
  var _deafened = false;
  final _speakerClock = Stopwatch()..start();
  final _feedback = VoiceFeedbackWarning();
  final _micSignal = SilentMicrophoneWarning();

  bool get _monitorMic =>
      connected &&
      _appActive &&
      _microphoneShouldPublish &&
      !_deafened &&
      !_pushToTalk;
  bool get silentMicrophone => _monitorMic && _micSignal.visible;

  void dismissSilentMicrophone() {
    _micSignal.dismiss();
    notifyListeners();
  }

  void _watchMicrophone(Room room, LocalAudioTrack track) {
    _micSignal.dismiss();
    // The track owns this listener and disposes it with its stats emitter.
    track.events.on<AudioSenderStatsEvent>((event) {
      if (_room != room || _disposed) return;
      final mic = room.localParticipant
          ?.getTrackPublicationBySource(TrackSource.microphone);
      if (mic?.track != track) return;
      final visible = _micSignal.visible;
      final source = event.stats.audioSourceStats;
      if (!_monitorMic || track.muted) {
        _micSignal.dismiss();
      } else {
        _micSignal.observe(source?.totalAudioEnergy,
            source?.totalSamplesDuration, _speakerClock.elapsedMilliseconds);
      }
      if (_micSignal.visible != visible) notifyListeners();
    });
  }

  bool get possibleFeedback =>
      connected && _microphoneShouldPublish && !_deafened && _feedback.visible;

  void dismissFeedback() {
    _feedback.dismiss();
    notifyListeners();
  }

  void _observeSpeakers(Room room, List<Participant> speakers) {
    if (_room != room) return;
    final local = room.localParticipant;
    String? peer;
    if (_microphoneShouldPublish &&
        !_deafened &&
        local != null &&
        local.audioLevel >= 0.45 &&
        speakers.contains(local)) {
      for (final speaker in speakers) {
        if (speaker != local && speaker.audioLevel >= 0.45) {
          peer = speaker.identity;
          break;
        }
      }
    }
    _feedback.observe(peer, _speakerClock.elapsedMilliseconds);
    _notify();
  }

  var _camera = false;
  var _cameraPosition = CameraPosition.front;
  var _cameraSwitching = false;
  var _screen = false;
  var _mediaQuality = const MobileMediaQuality();
  var _voiceMediaPolicy = VoiceMediaPolicy.defaults;
  VoiceAudioRoute? _preferredRoute;
  var _audioRoute = VoiceAudioRoute.speaker;
  var _pushToTalk = false;
  var _pushHeld = false;
  Future<void> _pendingPushChange = Future<void>.value();
  var _canSpeak = false;
  var _canStream = false;
  var _canUseVad = false;
  var _grantAllowsVad = true;
  var _appActive = true;
  var _recoverableDisconnect = false;
  var _retryJoinOnResume = false;
  var _disposed = false;
  Timer? _occupancyTimer;
  AdaptiveVideo? _adaptiveVideo;
  String? _videoNotice;
  String? get videoNotice => _videoNotice;
  final Map<String, Map<String, Object?>> _occupants =
      <String, Map<String, Object?>>{};
  final Map<String, double> _streamVolumes = <String, double>{};
  final Map<String, double> _participantVolumes = <String, double>{};
  String? _error;

  KaedeChannel? get channel => _channel;
  EntityRef? get callRef => _callRef;
  Room? get room => _room;
  bool get connecting => _connecting;
  bool get connected => _room?.connectionState == ConnectionState.connected;
  VoiceConnectionPhase get phase => resolveVoiceConnectionPhase(
        connecting: _connecting,
        hasRoom: _room != null,
        connectionState: _room?.connectionState,
        recoverableDisconnect: _recoverableDisconnect,
      );
  bool get joined => phase == VoiceConnectionPhase.connected || reconnecting;
  bool get reconnecting =>
      _restoring || phase == VoiceConnectionPhase.reconnecting;
  bool get muted => _muted;
  bool get deafened => _deafened;
  bool get camera => _camera;
  CameraPosition get cameraPosition => _cameraPosition;
  bool get cameraSwitching => _cameraSwitching;
  bool get screen => _screen;
  MobileMediaQuality get mediaQuality => _mediaQuality;
  VoiceMediaPolicy get voiceMediaPolicy => _voiceMediaPolicy;
  bool get speaker => _audioRoute == VoiceAudioRoute.speaker;
  VoiceAudioRoute get audioRoute => _audioRoute;
  bool get pushToTalk => _pushToTalk;
  bool get pushHeld => _pushHeld;
  bool get canSpeak => _canSpeak;
  bool get canStream => _canStream;
  bool get canUseVad => _canUseVad;
  bool get _microphoneRequested => voiceMicrophoneRequested(
        pushToTalk: _pushToTalk,
        pushHeld: _pushHeld,
        appActive: _appActive,
      );
  bool get _microphoneShouldPublish =>
      _canSpeak && !_muted && _microphoneRequested;
  String? get error => _error;
  String? get activeElsewhereClient => _activeElsewhereClient;
  EntityRef? get endedCallRef => _endedCallRef;
  Map<String, Object?>? occupant(String identity) => _occupants[identity];
  double streamVolume(String identity) => _streamVolumes[identity] ?? 1;

  double participantVolume(String identity) =>
      _participantVolumes[identity] ?? 1;

  List<Participant> get participants {
    final current = _room;
    if (current == null) return const <Participant>[];
    return <Participant>[
      if (current.localParticipant case final participant?) participant,
      ...current.remoteParticipants.values,
    ];
  }

  /// Plays an authorized server-dispatched sound only in the matching active
  /// voice room. Every connected client receives the same short, integrity-
  /// checked clip, so soundboard playback does not need to capture or mix the
  /// device microphone.
  Future<void> playSoundboardEvent(Map<String, Object?> data) async {
    final target = _channel;
    final generation = _generation;
    if (!joined || target == null || !target.type.isVoiceLike) return;
    final channelId = '${data['channel_id'] ?? ''}';
    final channelDomain = '${data['channel_domain'] ?? ''}';
    if (channelId != target.ref.id.value ||
        channelDomain != target.ref.domain.value) {
      return;
    }
    final rawSound = data['sound'];
    if (rawSound is! Map) return;
    final sound = Map<String, Object?>.from(rawSound);
    final expectedHash = '${sound['media_hash'] ?? ''}';
    if (!RegExp(r'^[0-9a-f]{64}$').hasMatch(expectedHash)) return;
    final uri = Uri.tryParse('${data['download_url'] ?? ''}');
    final mediaAuthority = '${data['media_authority'] ?? ''}'
        .trim()
        .toLowerCase()
        .replaceFirst(RegExp(r'\.$'), '');
    if (!validSoundboardMediaCapability(
      download: uri,
      authorityDomain: mediaAuthority,
      mediaOrigin: '${data['media_origin'] ?? ''}',
    )) {
      return;
    }
    final rawVolume = data['effective_volume'];
    final volume = rawVolume is num && rawVolume.isFinite
        ? rawVolume.toDouble().clamp(0, 1).toDouble()
        : 1.0;
    try {
      final bytes = await _downloadSoundboardBytes(uri!);
      final digest = await Sha256().hash(bytes);
      final actual = digest.bytes
          .map((value) => value.toRadixString(16).padLeft(2, '0'))
          .join();
      if (actual != expectedHash ||
          generation != _generation ||
          !joined ||
          _channel?.ref != target.ref) {
        return;
      }
      final soundboardPlayer = _soundboardPlayer ??= AudioPlayer();
      await soundboardPlayer.stop();
      if (!kIsWeb && defaultTargetPlatform == TargetPlatform.android) {
        await soundboardPlayer.setAudioContext(AudioContext(
          android: const AudioContextAndroid(
            usageType: AndroidUsageType.voiceCommunication,
            audioFocus: AndroidAudioFocus.none,
          ),
        ));
      } else if (!kIsWeb && defaultTargetPlatform == TargetPlatform.iOS) {
        await soundboardPlayer.setAudioContext(AudioContext(
          iOS: AudioContextIOS(
            category: AVAudioSessionCategory.playAndRecord,
            options: const {
              AVAudioSessionOptions.mixWithOthers,
              AVAudioSessionOptions.allowBluetooth,
              AVAudioSessionOptions.allowBluetoothA2DP,
              AVAudioSessionOptions.allowAirPlay,
            },
          ),
        ));
      }
      if (generation != _generation ||
          !joined ||
          _channel?.ref != target.ref ||
          !identical(_soundboardPlayer, soundboardPlayer)) {
        return;
      }
      await soundboardPlayer.play(
        BytesSource(Uint8List.fromList(bytes)),
        volume: volume,
      );
    } on Object {
      // A single expired or unavailable clip must never destabilize voice.
    }
  }

  Future<List<int>> _downloadSoundboardBytes(Uri uri) async {
    const maximum = 512 * 1024;
    final client = HttpClient()
      ..connectionTimeout = const Duration(seconds: 8)
      ..autoUncompress = false;
    try {
      final request =
          await client.getUrl(uri).timeout(const Duration(seconds: 8));
      request.followRedirects = false;
      final response =
          await request.close().timeout(const Duration(seconds: 8));
      if (response.isRedirect || response.statusCode != HttpStatus.ok) {
        throw const HttpException('Soundboard download was rejected.');
      }
      if (response.contentLength > maximum) {
        throw const HttpException('Soundboard response was too large.');
      }
      final bytes = <int>[];
      await for (final chunk in response.timeout(const Duration(seconds: 8))) {
        if (bytes.length + chunk.length > maximum) {
          throw const HttpException('Soundboard response was too large.');
        }
        bytes.addAll(chunk);
      }
      if (bytes.isEmpty) {
        throw const HttpException('Soundboard response was empty.');
      }
      return bytes;
    } finally {
      client.close(force: true);
    }
  }

  Future<bool> _setBackgroundServiceActive(
    bool active, {
    bool microphone = false,
    bool camera = false,
    bool screenShare = false,
  }) async {
    final result = await _backgroundService.setActive(
      active,
      microphone: microphone,
      camera: camera,
      screenShare: screenShare,
    );
    final isAndroid =
        !kIsWeb && defaultTargetPlatform == TargetPlatform.android;
    if (!active) {
      _backgroundServiceActive = false;
      _backgroundServiceHasMicrophone = false;
    } else if (isAndroid && result) {
      _backgroundServiceActive = true;
      _backgroundServiceHasMicrophone = microphone;
    }
    return result;
  }

  Future<void> connect(
    KaedeChannel target, {
    EntityRef? callRef,
    bool force = false,
    bool takeover = false,
  }) async {
    if (!force &&
        (_connecting || connected || _restoring) &&
        _channel?.ref == target.ref &&
        _callRef == callRef) {
      return;
    }
    ++_microphoneGeneration;
    _initialMicrophoneStarting = false;
    final requestedCamera = _camera;
    final generation = ++_generation;
    _cancelRecovery();
    final sameRoom = _channel?.ref == target.ref && _callRef == callRef;
    final previous = sameRoom && !takeover ? _connectionId : null;
    if (!sameRoom || takeover) {
      _connectionId = null;
      _grantGeneration = null;
    }
    final automatic = sameRoom && force && !takeover && _recoveryAttempts > 0;
    if (!automatic) {
      _recoveryAttempts = 0;
      _pendingRecoveryId = null;
    }
    _restoring = automatic || (force && !takeover && sameRoom && connected);
    final user = _participantUser(target, null)?.ref.wire;
    final scope =
        user == null ? null : '$user/${target.ref.wire}/${callRef?.wire ?? ''}';
    final random = Random.secure();
    final connectionId = _pendingRecoveryId ??
        base64UrlEncode(
          List<int>.generate(32, (_) => random.nextInt(256)),
        ).replaceAll('=', '');
    if (automatic) _pendingRecoveryId = connectionId;
    // Keep Android's existing foreground service across a replacement room.
    // Once backgrounded we cannot stop and restart it or add capture types.
    final recovering = force &&
        !takeover &&
        _recoverableDisconnect &&
        (_room?.connectionState == ConnectionState.disconnected ||
            _room?.connectionState == ConnectionState.reconnecting) &&
        _channel?.ref == target.ref &&
        _callRef == callRef;
    final isAndroid =
        !kIsWeb && defaultTargetPlatform == TargetPlatform.android;
    final retainService = recovering && _backgroundServiceActive;
    // During teardown an end event must cancel only the intended call.
    _callRef = callRef;
    await _disposeRoom(
      notify: false,
      silent: force,
      retainService: retainService,
    );
    if (generation != _generation) return;
    _screen = false;
    _channel = target;
    _connecting = true;
    _error = null;
    _activeElsewhereClient = null;
    _endedCallRef = null;
    _recoverableDisconnect = false;
    _retryJoinOnResume = false;
    _canUseVad = callRef != null || voiceChannelCanUseVad(target);
    if (!_canUseVad && target.type != ChannelType.stage) _pushToTalk = true;
    notifyListeners();

    Room? candidate;
    EventsListener<RoomEvent>? candidateEvents;
    var backgroundServiceStarted = retainService;
    var connectedSuccessfully = false;
    Duration? retryDelay;
    var step = 'start_voice';
    try {
      final serviceAction = resolveVoiceServiceAction(
        isAndroid: isAndroid,
        appActive: _appActive,
        recovering: recovering,
        serviceActive: _backgroundServiceActive,
      );
      if (serviceAction == VoiceServiceAction.waitForResume) {
        _retryJoinOnResume = true;
        throw KaedeException(
          code: 'VOICE_FOREGROUND_REQUIRED',
          message: L10n.current
              .ui_return_to_kaede_to_finish_joining_voice_andro_72a759fb,
          status: 409,
        );
      }

      // Overlap independent local/WebRTC warmup and RTC probe hints so none of
      // them serialize onto the "Connecting…" critical path.
      final mediaQualityFuture = MobileMediaQuality.load()..ignore();
      final videoCodecsFuture = (() async {
        try {
          final capabilities = await rtc.getRtpSenderCapabilities('video');
          return capabilities.codecs?.map((codec) => codec.mimeType) ??
              const <String>[];
        } catch (_) {
          // Older WebRTC builds may not expose capabilities; keep VP8 usable.
          return const <String>[];
        }
      })();
      final audioRouteFuture =
          selectAudioRoute(_audioRoute, explicit: false, notify: false)
            ..ignore();
      final mayPublishMicrophone = !_muted &&
          (callRef != null ||
              (target.type != ChannelType.stage &&
                  target.allows(Permission.speak)));
      final micStatusFuture = (() async {
        try {
          return await permissions.Permission.microphone.status;
        } on Object {
          return null;
        }
      })();
      final rtcHintsFuture = _repository.rtcHints(
          channel: target.ref,
          call: callRef,
          region: callRef != null ? 'automatic' : null);
      final e2eeFuture = target.encryptionMode == 'e2ee' ? _e2eeClient() : null;
      e2eeFuture?.ignore();

      if (serviceAction == VoiceServiceAction.start) {
        final initialMicStatus = await micStatusFuture;
        if (generation != _generation) return;
        final startWithMicrophone =
            mayPublishMicrophone && (initialMicStatus?.isGranted ?? false);
        backgroundServiceStarted = await _setBackgroundServiceActive(
          true,
          microphone: startWithMicrophone,
        );
        if (generation != _generation) return;
        if (!backgroundServiceStarted) {
          _retryJoinOnResume = true;
          throw const KaedeException(
            code: 'VOICE_FOREGROUND_SERVICE_UNAVAILABLE',
            message: _backgroundServiceError,
            status: 503,
          );
        }
      }
      MobileE2EEClient? e2ee;
      if (e2eeFuture != null) {
        step = 'open_encryption';
        e2ee = await e2eeFuture;
        if (generation != _generation) return;
      }
      step = 'request_voice_grant';
      final routing = await rtcHintsFuture;
      if (generation != _generation) return;
      final previousId = previous ??
          (takeover || scope == null ? null : await _readPrevious(scope));
      if (generation != _generation) return;
      final grant = callRef == null
          ? await _repository.voiceToken(
              target.ref,
              senderDeviceId: e2ee?.deviceId,
              connectionId: connectionId,
              previousConnectionId: previousId,
              recoveryGeneration: automatic ? _grantGeneration : null,
              takeover: takeover,
              routing: routing,
            )
          : await _repository.callVoiceToken(
              callRef,
              senderDeviceId: e2ee?.deviceId,
              connectionId: connectionId,
              previousConnectionId: previousId,
              recoveryGeneration: automatic ? _grantGeneration : null,
              takeover: takeover,
              routing: routing,
            );
      if (generation != _generation) return;
      _pendingRecoveryId = null;
      _connectionId = connectionId;
      _grantGeneration = grant['generation'] as int?;
      if (scope != null) {
        await _savePrevious('$scope|$connectionId');
        if (generation != _generation) return;
      }
      final url = '${grant['url'] ?? ''}';
      final token = '${grant['token'] ?? ''}';
      if (url.isEmpty || token.isEmpty) {
        throw KaedeException(
          code: 'VOICE_HOME_INVALID_RESPONSE',
          message: L10n.current
              .ui_the_voice_server_returned_an_invalid_connecti_9d903908,
          status: 502,
        );
      }

      final grantEncryptionMode = grant['e2ee'];
      if (grantEncryptionMode is! bool) {
        throw KaedeException(
          code: 'VOICE_E2EE_POLICY_MISMATCH',
          message: L10n.current
              .ui_the_voice_server_omitted_its_encryption_polic_6bdfe8c1,
          status: 409,
        );
      }
      final encryptedGrant = grantEncryptionMode;
      final encryptedChannel = target.encryptionMode == 'e2ee';
      final mediaPolicy = voiceMediaPolicyFromGrant(grant);
      if (encryptedGrant != encryptedChannel ||
          mediaPolicy == null ||
          !voiceGrantMatchesChannelPolicy(grant, target)) {
        throw KaedeException(
          code: 'VOICE_E2EE_POLICY_MISMATCH',
          message: L10n.current
              .ui_the_voice_grant_did_not_match_this_channel_po_62de3a23,
          status: 409,
        );
      }
      E2EEOptions? e2eeOptions;
      if (encryptedGrant) {
        step = 'prepare_encrypted_media';
        e2ee ??= await _e2eeClient();
        // mediaKey synchronizes the durable MLS control log directly; fetching
        // and decrypting 100 chat messages is unnecessary for voice keys.
        final mediaKey = await e2ee.mediaKey(
          target,
          <String>[
            'kaede-livekit-key-v1',
            '${grant['media_protocol']}',
            '${grant['media_suite']}',
            '${grant['media_session_id']}',
            '${grant['media_epoch']}',
            '${grant['room']}',
          ].join('\u0000'),
        );
        try {
          final keyOptions = _FrameKeyOptions();
          final provider = BaseKeyProvider(
            await rtc.frameCryptorFactory.createDefaultKeyProvider(keyOptions),
            keyOptions,
          );
          await provider.setRawKey(mediaKey);
          e2eeOptions = E2EEOptions(keyProvider: provider);
        } finally {
          mediaKey.fillRange(0, mediaKey.length, 0);
        }
      }
      if (generation != _generation) return;

      step = 'configure_audio';
      await audioRouteFuture;
      _mediaQuality = await mediaQualityFuture;
      // Query the actual WebRTC build, not the device's file playback support.
      final videoCodecs = await videoCodecsFuture;
      if (generation != _generation) return;

      step = 'connect_room';
      DebugLog.instance.record(DebugEvent.voiceRoom,
          step: switch (grant['rtc_provider']) {
            'builtin' => 'provider_builtin',
            'cinnamon' => 'provider_cinnamon',
            _ => 'provider_unknown',
          });
      final room = candidate = Room(
        roomOptions: RoomOptions(
          encryption: e2eeOptions,
          defaultScreenShareCaptureOptions: _mediaQuality.screenCaptureOptions(
            useIosBroadcastExtension:
                !kIsWeb && defaultTargetPlatform == TargetPlatform.iOS,
          ),
          defaultCameraCaptureOptions: cameraCaptureOptionsForMode(
            mediaPolicy.videoQualityMode,
            cameraPosition: _cameraPosition,
          ),
          defaultAudioPublishOptions:
              _mediaQuality.audioPublishOptionsForChannel(mediaPolicy.bitrate),
          defaultVideoPublishOptions:
              _mediaQuality.videoPublishOptionsForCameraMode(
            mediaPolicy.videoQualityMode,
            encrypted: encryptedGrant,
            supportedCodecs: videoCodecs,
          ),
          defaultAudioCaptureOptions:
              _mediaQuality.noiseSuppression.toAudioCaptureOptions(),
          adaptiveStream: false,
          dynacast: true,
        ),
      );
      final events = candidateEvents = room.createListener();
      events
        ..on<NegotiationStepEvent>((event) {
          if (_room != room && candidate != room) return;
          DebugLog.instance
              .record(DebugEvent.voiceNegotiation, step: event.step.name);
        })
        ..on<RoomAttemptReconnectEvent>((event) {
          if (_room != room) return;
          DebugLog.instance.record(DebugEvent.voiceReconnectAttempt,
              step: event.reason, attempt: event.attempt);
        })
        ..on<RoomReconnectingEvent>((_) {
          if (_room != room) return;
          DebugLog.instance.record(DebugEvent.voiceRoom, step: 'reconnecting');
          _recoverableDisconnect = true;
          _recoveryTimer ??= Timer(const Duration(seconds: 30), () {
            _recoveryTimer = null;
            if (_room == room &&
                room.connectionState == ConnectionState.reconnecting) {
              unawaited(_recoverDisconnectedRoom(room));
            }
          });
          _micSignal.dismiss();
          _feedback.dismiss();
          _error = L10n
              .current.ui_voice_connection_interrupted_reconnecting_6458068c;
          notifyListeners();
        })
        ..on<RoomReconnectedEvent>((_) {
          if (_room != room) return;
          DebugLog.instance.record(DebugEvent.voiceRoom, step: 'reconnected');
          _cancelRecovery();
          _recoverableDisconnect = false;
          _error = null;
          notifyListeners();
          if (_appActive) unawaited(_restoreForegroundMedia(room));
          unawaited(refreshOccupancy());
        })
        ..on<RoomDisconnectedEvent>((event) {
          if (_room != room) return;
          DebugLog.instance.record(DebugEvent.voiceRoom,
              step: 'disconnected_${event.reason?.name ?? 'unknown'}');
          final recoverable = voiceDisconnectIsRecoverable(event.reason);
          if (!recoverable) {
            unawaited(_finishTerminalDisconnect(room, event.reason));
            return;
          }
          _recoverableDisconnect = true;
          _error = L10n
              .current.ui_voice_connection_interrupted_reconnecting_6458068c;
          notifyListeners();
          unawaited(_recoverDisconnectedRoom(room));
        })
        ..on<ParticipantConnectedEvent>((_) {
          if (_room == room) {
            DebugLog.instance.record(DebugEvent.voiceRoom, step: 'peerJoined');
          }
          if (_audibleRoom == room && !_deafened && !_recoverableDisconnect) {
            unawaited(_playCue('join'));
          }
          _roomChanged(room);
          unawaited(refreshOccupancy());
        })
        ..on<ParticipantDisconnectedEvent>((_) {
          if (_room == room) {
            DebugLog.instance.record(DebugEvent.voiceRoom, step: 'peerLeft');
          }
          if (_audibleRoom == room && !_deafened && !_recoverableDisconnect) {
            unawaited(_playCue('leave'));
          }
          _roomChanged(room);
          unawaited(refreshOccupancy());
        })
        ..on<ActiveSpeakersChangedEvent>(
            (event) => _observeSpeakers(room, event.speakers))
        ..on<TrackSubscriptionExceptionEvent>((event) {
          if (_room != room) return;
          DebugLog.instance.record(DebugEvent.voiceSubscriptionFailed,
              step: event.reason.name);
        })
        ..on<TrackSubscribedEvent>((event) {
          if (_room != room) return;
          if (event.publication.source == TrackSource.camera) {
            DebugLog.instance
                .record(DebugEvent.voiceCamera, step: 'subscribed');
          }
          if (event.track is RemoteAudioTrack) {
            if (_deafened) unawaited(event.publication.disable());
            unawaited(_applyVolume(
              event.participant.identity,
              event.track as RemoteAudioTrack,
              event.publication.source,
            ));
          }
          notifyListeners();
        })
        ..on<TrackUnsubscribedEvent>((event) {
          if (_room == room && event.publication.source == TrackSource.camera) {
            DebugLog.instance
                .record(DebugEvent.voiceCamera, step: 'unsubscribed');
          }
          _roomChanged(room);
        })
        ..on<LocalTrackPublishedEvent>((event) {
          if (_room == room && event.publication.source == TrackSource.camera) {
            DebugLog.instance.record(DebugEvent.voiceCamera, step: 'published');
          }
          if (_room == room &&
              event.publication.source == TrackSource.microphone) {
            if (event.publication.track case final LocalAudioTrack track) {
              _watchMicrophone(room, track);
            }
            return;
          }
          if (_room != room ||
              event.publication.source != TrackSource.screenShareVideo) {
            return;
          }
          _screen = true;
          notifyListeners();
        })
        ..on<LocalTrackUnpublishedEvent>((event) {
          if (_room == room &&
              event.publication.source == TrackSource.microphone) {
            dismissSilentMicrophone();
            return;
          }
          if (_room != room ||
              event.publication.source != TrackSource.screenShareVideo) {
            return;
          }
          _screen = room.localParticipant?.videoTrackPublications.any((p) =>
                  p.source == TrackSource.screenShareVideo && !p.muted) ??
              false;
          if (!_screen) unawaited(_backgroundService.screenCaptureStopped());
          notifyListeners();
        })
        ..on<TrackE2EEStateEvent>((event) {
          if (_room != room ||
              event.state == E2EEState.kOk ||
              event.state == E2EEState.kNew ||
              event.state == E2EEState.kKeyRatcheted) {
            return;
          }
          DebugLog.instance.record(
            DebugEvent.voiceEncryptionError,
            step: event.state.name,
          );
        });

      await room.connect(url, token,
          connectOptions: const ConnectOptions(autoSubscribe: false));
      if (generation != _generation) return;
      final capabilities = callRef != null
          ? (
              canSpeak: grant['can_speak'] == true,
              canStream: grant['can_stream'] == true,
              canUseVad: true,
            )
          : voiceChannelCapabilities(
              target,
              authoritativeCanSpeak: grant['can_speak'] == true,
              authoritativeCanStream: grant['can_stream'] == true,
            );
      _canSpeak = capabilities.canSpeak;
      _canStream = capabilities.canStream;
      _grantAllowsVad = grant['can_use_vad'] != false;
      _canUseVad = capabilities.canUseVad && _grantAllowsVad;
      if (!_grantAllowsVad ||
          (!_canUseVad && target.type != ChannelType.stage)) {
        _pushToTalk = true;
      }
      if (!_canStream) {
        _camera = false;
        _screen = false;
      }
      final initialMicPermission = await micStatusFuture;
      if (generation != _generation) return;

      // Transition out of "Connecting…" immediately once the LiveKit room is
      // connected; local microphone capture and occupancy sync proceed on the
      // live room without holding up the UI or incoming audio.
      final micGeneration = _microphoneGeneration;
      _feedback.dismiss();
      _micSignal.dismiss();
      _room = room;
      _events = events;
      _voiceMediaPolicy = mediaPolicy;
      candidate = null;
      candidateEvents = null;
      connectedSuccessfully = true;
      _restoring = false;
      _retryJoinOnResume = false;
      _audibleRoom = room;
      _connecting = false;
      final adaptiveVideo = _adaptiveVideo = AdaptiveVideo(room,
          quality: () => _mediaQuality,
          onNotice: (notice) {
            if (_room != room) return;
            _videoNotice = notice;
            _notify();
          });
      adaptiveVideo.setVideoVisible(_appActive || videoPip.active);
      room.addListener(_notifyRoomChanged);
      if (!force && !_deafened) unawaited(_playCue('join'));
      _notify();

      if (callRef == null) {
        _occupancyTimer?.cancel();
        _occupancyTimer = Timer.periodic(
          const Duration(seconds: 10),
          (_) => unawaited(refreshOccupancy()),
        );
        unawaited(refreshOccupancy());
      }
      final initialMedia = _startInitialConnectedMedia(
        room: room,
        generation: generation,
        micGeneration: micGeneration,
        isAndroid: isAndroid,
        initialMicPermission: initialMicPermission,
        requestedCamera: requestedCamera,
      );
      unawaited(adaptiveVideo.start(initialPublish: initialMedia));
    } on Object catch (exception) {
      if (generation == _generation) {
        if (callRef != null &&
            exception is KaedeException &&
            exception.code == 'CALL_NOT_FOUND') {
          _endedCallRef = callRef;
        } else if (exception is KaedeException &&
            exception.code == 'VOICE_ACTIVE_ELSEWHERE') {
          final kind = '${exception.details['active_client'] ?? ''}';
          _activeElsewhereClient = switch (kind) {
            'mobile' => 'your other phone or tablet',
            'desktop' => 'the desktop app',
            'web' => 'another browser',
            _ => 'another device',
          };
        }
        DebugLog.instance
            .record(DebugEvent.voiceJoinFailed, step: step, error: exception);
        // A network outage may outlast the background recovery attempt.
        if (automatic &&
            !_appActive &&
            (exception is! KaedeException ||
                exception.status == 0 ||
                exception.status >= 500)) {
          _retryJoinOnResume = true;
        }
        final error = _friendly(exception, step: step);
        if (_room != null) await _disposeRoom(notify: false);
        if (generation != _generation) return;
        ++_microphoneGeneration;
        _canSpeak = false;
        _canStream = false;
        _recoverableDisconnect = false;
        _error = error;
        _restoring = false;
        if (automatic &&
            _appActive &&
            _recoveryAttempts < 3 &&
            step == 'request_voice_grant' &&
            exception is KaedeException &&
            (exception.status == 0 || exception.status >= 500)) {
          final backoff = Duration(seconds: 1 << _recoveryAttempts);
          final requested = exception.retryAfter ?? Duration.zero;
          if (requested <= const Duration(seconds: 15)) {
            _error = L10n
                .current.ui_voice_connection_interrupted_reconnecting_6458068c;
            _restoring = true;
            retryDelay = requested > backoff ? requested : backoff;
          }
        }
      }
    } finally {
      if (candidate != null) {
        final staleRoom = candidate;
        await disposeVoiceRoomResources(
          stopMicrophone: () => _stopMicrophoneCapture(staleRoom),
          disconnectRoom: staleRoom.disconnect,
          disposeEvents: candidateEvents?.dispose,
          disposeRoom: staleRoom.dispose,
        );
      }
      if (generation == _generation) {
        if (!connectedSuccessfully && backgroundServiceStarted) {
          await _setBackgroundServiceActive(false);
        }
        if (generation == _generation && !connectedSuccessfully) {
          _connecting = false;
          if (retryDelay != null) {
            _recoveryTimer = Timer(retryDelay, () {
              _recoveryTimer = null;
              if (_disposed || generation != _generation || _connecting) return;
              _recoveryAttempts++;
              unawaited(connect(target, callRef: callRef, force: true));
            });
          }
          notifyListeners();
        }
      }
    }
  }

  Future<void> _startInitialConnectedMedia({
    required Room room,
    required int generation,
    required int micGeneration,
    required bool isAndroid,
    required permissions.PermissionStatus? initialMicPermission,
    required bool requestedCamera,
  }) async {
    bool roomIsCurrent() => generation == _generation && _room == room;
    bool micIsCurrent() =>
        roomIsCurrent() && micGeneration == _microphoneGeneration && _canSpeak;
    if (_canSpeak && roomIsCurrent()) {
      if (!_appActive && !(initialMicPermission?.isGranted ?? false)) {
        _muted = true;
        _notify();
        return;
      }
      final microphone = (initialMicPermission?.isGranted ?? false)
          ? initialMicPermission!
          : await permissions.Permission.microphone.request();
      if (!roomIsCurrent()) return;
      if (microphone.isGranted) {
        if (micIsCurrent() && _microphoneShouldPublish) {
          final protected = !isAndroid ||
              _backgroundServiceHasMicrophone ||
              (_appActive &&
                  await _activateBackgroundService(room, microphone: true));
          if (!roomIsCurrent()) return;
          if (protected && micIsCurrent() && _microphoneShouldPublish) {
            _initialMicrophoneStarting = true;
            try {
              await room.localParticipant?.setMicrophoneEnabled(
                true,
                audioCaptureOptions:
                    _mediaQuality.noiseSuppression.toAudioCaptureOptions(),
              );
            } on Object catch (exception) {
              if (roomIsCurrent()) {
                DebugLog.instance.record(
                  DebugEvent.voiceJoinFailed,
                  step: 'start_microphone',
                  error: exception,
                );
                _muted = true;
                _error = _friendly(exception, step: 'start_microphone');
                _notify();
              }
              return;
            } finally {
              if (generation == _generation) {
                _initialMicrophoneStarting = false;
              }
            }
            if (!roomIsCurrent()) {
              await _stopMicrophoneCapture(room);
              return;
            }
            if (!_microphoneShouldPublish) {
              await room.localParticipant?.setMicrophoneEnabled(false);
            }
          } else if (!protected && !_appActive && roomIsCurrent()) {
            _error = L10n.current
                .ui_voice_connected_in_listen_only_mode_while_kae_11831bce;
            _notify();
          }
        }
      } else if (micIsCurrent()) {
        _muted = true;
        _error = L10n
            .current.ui_microphone_access_was_denied_you_re_connected_ff4a5275;
        _notify();
      }
    }
    if (!roomIsCurrent()) return;
    if (_canStream && _appActive && requestedCamera) {
      await _restorePublishedMedia(
        room,
        cameraRequested: requestedCamera,
        // A replacement room needs a fresh screen-capture authorization.
        screenRequested: false,
      );
    }
  }

  /// Applies a fresh effective-permission payload to an existing connection.
  Future<void> reconcilePermissions(KaedeChannel fresh) async {
    final joined = _channel;
    if (joined == null || joined.ref != fresh.ref) return;
    if (joined.encryptionMode != fresh.encryptionMode ||
        joined.encryptionState != fresh.encryptionState ||
        joined.encryptionGroupId != fresh.encryptionGroupId ||
        joined.encryptionEpoch != fresh.encryptionEpoch ||
        joined.encryptionPolicyGeneration != fresh.encryptionPolicyGeneration) {
      await leave(reason: L10n.current.voice_encryption_changed);
      return;
    }
    if (_callRef != null) return;
    if (joined.permissions == fresh.permissions) return;
    _channel = fresh;
    if (!fresh.allows(Permission.connect)) {
      await leave(
        reason: L10n
            .current.ui_you_no_longer_have_permission_to_join_this_vo_423fdc47,
      );
      return;
    }
    if (fresh.type == ChannelType.stage) {
      _canUseVad = _grantAllowsVad && _canSpeak;
      notifyListeners();
      return;
    }
    final speak = fresh.allows(Permission.speak);
    final stream = fresh.allows(Permission.stream);
    final gainedServerGrant = (speak && !_canSpeak) || (stream && !_canStream);
    _canUseVad = _grantAllowsVad && voiceChannelCanUseVad(fresh);
    if (!speak && _canSpeak) {
      ++_microphoneGeneration;
      _canSpeak = false;
      _muted = true;
      await _room?.localParticipant?.setMicrophoneEnabled(false);
    }
    if (!stream && _canStream) {
      _canStream = false;
      _camera = false;
      _screen = false;
      await _room?.localParticipant?.setCameraEnabled(false);
      await _room?.localParticipant?.setScreenShareEnabled(false);
    }
    if (!_canUseVad && !_pushToTalk) {
      ++_microphoneGeneration;
      _pushToTalk = true;
      _pushHeld = false;
      await _room?.localParticipant?.setMicrophoneEnabled(false);
    }
    // LiveKit publication grants are embedded in the short-lived room token.
    // Merely changing the local booleans after a permission grant leaves the
    // participant connected with the old, more restrictive token. Reconnect
    // through the home instance so the authoritative grant is refreshed.
    if (gainedServerGrant && connected) {
      await connect(fresh, force: true);
      return;
    }
    notifyListeners();
  }

  void setPreJoinMuted(bool muted) {
    if (joined || _connecting || _muted == muted) return;
    _muted = muted;
    notifyListeners();
  }

  Future<void> toggleMute() async {
    if (!_canSpeak || !connected || _microphoneBusy) return;
    if (_initialMicrophoneStarting) {
      // Initial hardware capture is only started when unmuted; flipping to
      // muted here lets _startInitialConnectedMedia immediately silence the
      // track as soon as capture finishes opening.
      final wasDeafened = _deafened;
      ++_microphoneGeneration;
      _muted = true;
      notifyListeners();
      await _voiceStatePublisher(
        selfMute: true,
        selfDeaf: wasDeafened,
      ).catchError((_) {});
      return;
    }
    _microphoneBusy = true;
    final generation = ++_microphoneGeneration;
    bool current() =>
        generation == _microphoneGeneration && _canSpeak && connected;
    try {
      final next = !_muted;
      final wasDeafened = _deafened;
      final room = _room;
      final publish = !next && _microphoneRequested;
      if (!next) {
        // Do not open capture until the authoritative session can publish the
        // unmute. Offline UI must fail closed for microphone privacy.
        await _voiceStatePublisher(selfMute: false, selfDeaf: false);
        if (!current()) return;
      }
      if (publish && room != null) {
        final protected = await _activateBackgroundService(
          room,
          microphone: true,
        );
        if (defaultTargetPlatform == TargetPlatform.android && !protected) {
          await _voiceStatePublisher(
            selfMute: true,
            selfDeaf: wasDeafened,
          ).catchError((_) {});
          return;
        }
      }
      if (!current()) return;
      try {
        await room?.localParticipant?.setMicrophoneEnabled(
          publish,
          audioCaptureOptions:
              _mediaQuality.noiseSuppression.toAudioCaptureOptions(),
        );
        if (!current()) {
          if (room != null) {
            if (identical(room, _room)) {
              await room.localParticipant?.setMicrophoneEnabled(false);
              await _voiceStatePublisher(selfMute: true, selfDeaf: _deafened);
            } else {
              await _stopMicrophoneCapture(room);
            }
          }
          return;
        }
        if (!next && wasDeafened) await _setRemoteDeafened(false);
      } on Object {
        if (!next) {
          await _voiceStatePublisher(
            selfMute: true,
            selfDeaf: wasDeafened,
          ).catchError((_) {});
        }
        rethrow;
      }
      if (!current()) {
        if (room != null) {
          if (identical(room, _room)) {
            await room.localParticipant?.setMicrophoneEnabled(false);
            await _setRemoteDeafened(_deafened);
          } else {
            await _stopMicrophoneCapture(room);
          }
        }
        return;
      }
      _muted = next;
      if (next) {
        _feedback.dismiss();
        _micSignal.dismiss();
        _pushHeld = false;
      }
      if (!next) _deafened = false;
      if (!publish && room != null && _appActive) {
        await _activateBackgroundService(room, microphone: false);
      }
      notifyListeners();
      if (next) {
        await _voiceStatePublisher(
          selfMute: true,
          selfDeaf: wasDeafened,
        );
      }
    } finally {
      _microphoneBusy = false;
    }
  }

  Future<void> toggleDeafen() async {
    ++_microphoneGeneration;
    final next = !_deafened;
    if (!next) {
      await _voiceStatePublisher(selfMute: true, selfDeaf: false);
    }
    try {
      await _setRemoteDeafened(next);
      if (next && !_muted) {
        await _room?.localParticipant?.setMicrophoneEnabled(false);
      }
    } on Object {
      if (!next) {
        await _voiceStatePublisher(selfMute: true, selfDeaf: true)
            .catchError((_) {});
      }
      rethrow;
    }
    if (next) {
      _muted = true;
      _feedback.dismiss();
      _micSignal.dismiss();
    }
    _deafened = next;
    notifyListeners();
    if (next) {
      await _voiceStatePublisher(selfMute: true, selfDeaf: true);
    }
  }

  Future<void> _setRemoteDeafened(bool deafened) async {
    for (final participant
        in _room?.remoteParticipants.values ?? const <RemoteParticipant>[]) {
      for (final publication in participant.audioTrackPublications) {
        if (deafened) {
          await publication.disable();
        } else {
          await publication.enable();
        }
      }
    }
  }

  Future<void> toggleCamera() async {
    if (!_canStream) return;
    final next = !_camera;
    DebugLog.instance.record(DebugEvent.voiceCamera,
        step: next ? 'startRequested' : 'stopRequested');
    if (next && !(await permissions.Permission.camera.request()).isGranted) {
      DebugLog.instance
          .record(DebugEvent.voiceCamera, step: 'permissionDenied');
      _error = L10n.current.ui_camera_access_was_not_granted_d30811e7;
      notifyListeners();
      return;
    }
    final room = _room;
    if (room == null || !_canStream) return;
    if (next && !await _activateBackgroundService(room, camera: true)) return;
    try {
      await room.localParticipant?.setCameraEnabled(
        next,
        videoPublishOptions: AdaptiveVideo.publishOptions(
            room, TrackSource.camera, _mediaQuality,
            controller: _adaptiveVideo),
        cameraCaptureOptions: cameraCaptureOptionsForMode(
          _voiceMediaPolicy.videoQualityMode,
          cameraPosition: _cameraPosition,
        ),
      );
      if (_room == room) _camera = next;
    } on Object catch (error) {
      DebugLog.instance.record(DebugEvent.voiceCamera,
          step: next ? 'startFailed' : 'stopFailed', error: error);
      rethrow;
    } finally {
      if (_room == room && !_camera) {
        await _activateBackgroundService(room, camera: false);
      }
    }
    notifyListeners();
  }

  Future<void> flipCamera() async {
    if (!_camera || _cameraSwitching) return;
    final room = _room;
    final participant = room?.localParticipant;
    if (room == null || participant == null) return;
    final publication = participant.getTrackPublicationBySource(
      TrackSource.camera,
    );
    final track = publication?.track;
    if (track is! LocalVideoTrack) return;
    final next = _cameraPosition.switched();
    _cameraSwitching = true;
    notifyListeners();
    try {
      await track.setCameraPosition(next);
      if (_room == room && _camera) {
        _cameraPosition = next;
      }
    } finally {
      _cameraSwitching = false;
      notifyListeners();
    }
  }

  Future<void> startScreenShare(MobileMediaQuality quality) async {
    if (!_canStream) return;
    if (_screen) return;
    final room = _room;
    final participant = room?.localParticipant;
    if (room == null || participant == null) return;
    final previousQuality = _mediaQuality;
    final audioChanged = _mediaQuality.audio != quality.audio;
    _mediaQuality = quality;
    try {
      if (audioChanged) await _applyAudioQuality(participant);
      await quality.save();
      await quality.prepareIosBroadcastExtension();
    } on Object {
      _mediaQuality = previousQuality;
      if (audioChanged) {
        try {
          await _applyAudioQuality(participant);
        } on Object {
          // Preserve the original setup error. A transport reconnect will use
          // the restored last-publish options.
        }
      }
      try {
        await previousQuality.save();
      } on Object {
        // The active session rollback matters more than a best-effort local
        // preference write on a device with unavailable storage.
      }
      rethrow;
    }

    final isAndroid =
        !kIsWeb && defaultTargetPlatform == TargetPlatform.android;
    final isIos = !kIsWeb && defaultTargetPlatform == TargetPlatform.iOS;
    if (isAndroid) {
      final approved = await rtc.Helper.requestCapturePermission();
      if (!approved) {
        _error = L10n.current.ui_screen_sharing_was_cancelled_fbb2b697;
        notifyListeners();
        return;
      }
      final protected = await _activateBackgroundService(
        room,
        screenShare: true,
      );
      if (!protected) return;
    }
    try {
      await participant.setScreenShareEnabled(
        true,
        videoPublishOptions: AdaptiveVideo.publishOptions(
            room, TrackSource.screenShareVideo, quality,
            controller: _adaptiveVideo),
        captureScreenAudio: false,
        screenShareCaptureOptions: quality.screenCaptureOptions(
          useIosBroadcastExtension:
              !kIsWeb && defaultTargetPlatform == TargetPlatform.iOS,
        ),
      );
      // On iOS this call only presents ReplayKit's picker. The authoritative
      // state arrives asynchronously if the user actually starts broadcasting.
      _screen = isIos ? false : true;
    } on Object {
      if (isAndroid) {
        await _activateBackgroundService(room, screenShare: false);
      }
      rethrow;
    }
    notifyListeners();
  }

  Future<void> stopScreenShare() async {
    if (!_screen) return;
    final room = _room;
    if (!kIsWeb && defaultTargetPlatform == TargetPlatform.iOS) {
      await _mediaQuality.stopIosBroadcastExtension();
    }
    await room?.localParticipant?.setScreenShareEnabled(false);
    _screen = false;
    if (room != null) {
      await _activateBackgroundService(room, screenShare: false);
    }
    notifyListeners();
  }

  Future<void> toggleScreen() async {
    if (_screen) return stopScreenShare();
    return startScreenShare(_mediaQuality);
  }

  Future<void> _loadMediaQuality() async {
    final loaded = await MobileMediaQuality.load();
    if (_disposed) return;
    _mediaQuality = loaded;
    notifyListeners();
  }

  Future<void> setOpusDtx(bool enabled) async {
    final previous = _mediaQuality;
    final stored = await MobileMediaQuality.load();
    final next = stored.copyWith(dtx: enabled);
    _mediaQuality = next;
    try {
      await next.save();
      final publication = _room?.localParticipant?.getTrackPublicationBySource(
        TrackSource.microphone,
      );
      if (publication?.track case final LocalAudioTrack track) {
        track.lastPublishOptions =
            next.audioPublishOptionsForChannel(_voiceMediaPolicy.bitrate);
      }
      notifyListeners();
    } on Object {
      _mediaQuality = previous;
      rethrow;
    }
  }

  Future<void> setAudioQuality(VoiceAudioQuality quality) async {
    if (_mediaQuality.audio == quality) return;
    final previous = _mediaQuality;
    final stored = await MobileMediaQuality.load();
    final next = stored.copyWith(audio: quality);
    _mediaQuality = next;
    try {
      await next.save();
      final participant = _room?.localParticipant;
      if (participant != null) {
        await _applyAudioQuality(participant);
      }
      notifyListeners();
    } on Object {
      _mediaQuality = previous;
      rethrow;
    }
  }

  Future<void> setNoiseSuppression(VoiceNoiseSuppression mode) async {
    if (_mediaQuality.noiseSuppression == mode) return;
    final previous = _mediaQuality;
    final stored = await MobileMediaQuality.load();
    final next = stored.copyWith(noiseSuppression: mode);
    final options = mode.toAudioCaptureOptions();
    _mediaQuality = next;
    try {
      await next.save();
      final publication = _room?.localParticipant?.getTrackPublicationBySource(
        TrackSource.microphone,
      );
      if (publication?.track case final LocalAudioTrack track) {
        track.currentOptions = options;
        if (!track.muted) {
          await track.restartTrack(options);
        }
      }
      notifyListeners();
    } on Object {
      _mediaQuality = previous;
      rethrow;
    }
  }

  Future<void> _applyAudioQuality(LocalParticipant participant) async {
    final publication = participant.getTrackPublicationBySource(
      TrackSource.microphone,
    );
    final track = publication?.track;
    if (track is! LocalAudioTrack) return;
    final sender = track.transceiver?.sender;
    if (sender == null) return;
    final parameters = sender.parameters;
    final encodings = parameters.encodings;
    if (encodings == null || encodings.isEmpty) {
      throw StateError(
          L10n.current.ui_the_microphone_encoder_is_not_available_d4ab7f18);
    }
    final previousBitrates =
        encodings.map((encoding) => encoding.maxBitrate).toList();
    for (final encoding in encodings) {
      encoding.maxBitrate = _mediaQuality
          .audioPublishOptionsForChannel(_voiceMediaPolicy.bitrate)
          .encoding!
          .maxBitrate;
    }
    final applied = await sender.setParameters(parameters);
    if (!applied) {
      for (var index = 0; index < encodings.length; index += 1) {
        encodings[index].maxBitrate = previousBitrates[index];
      }
      await sender.setParameters(parameters);
      throw StateError(L10n
          .current.ui_the_microphone_encoder_rejected_that_bitrate_662ada30);
    }
    // LiveKit uses this on a future transport negotiation/reconnect, at which
    // point the DTX preference is applied as well as the bitrate ceiling.
    track.lastPublishOptions =
        _mediaQuality.audioPublishOptionsForChannel(_voiceMediaPolicy.bitrate);
  }

  Future<void> toggleSpeaker() async {
    final next = !speaker;
    await selectAudioRoute(
        next ? VoiceAudioRoute.speaker : VoiceAudioRoute.phone);
  }

  Future<List<VoiceAudioRoute>> availableAudioRoutes() async {
    final options = await availableAudioOutputOptions();
    return options.map((option) => option.route).toList(growable: false);
  }

  Future<List<VoiceAudioOutputOption>> availableAudioOutputOptions() async {
    final bluetoothAllowed = await _ensureBluetoothPermission();
    var devices = const <String, String>{};
    try {
      devices = await AudioManager.instance.callAudioDevices();
      if (!kIsWeb &&
          defaultTargetPlatform == TargetPlatform.iOS &&
          _preferredRoute == VoiceAudioRoute.bluetooth &&
          !devices.containsKey('bluetooth')) {
        await _resetCallRoute();
      }
      final active = VoiceAudioRoute.values
          .where((route) => route.name == devices['selected'])
          .firstOrNull;
      if (active != null && active != _audioRoute) {
        _audioRoute = active;
        notifyListeners();
      }
    } on PlatformException {
      _error = L10n.current.voice_audio_route_failed;
      notifyListeners();
    } on MissingPluginException {
      // The basic controls are also available without device discovery.
    }
    return voiceAudioOptions(devices, bluetoothAllowed: bluetoothAllowed);
  }

  Future<void> selectAudioRoute(VoiceAudioRoute route,
      {bool explicit = true, bool notify = true}) async {
    final preferred = explicit ? route : _preferredRoute;
    if (preferred == VoiceAudioRoute.bluetooth &&
        !(await _ensureBluetoothPermission())) {
      return;
    }
    try {
      await AudioManager.instance.setCallAudioRoute(preferred);
      _preferredRoute = preferred;
      _audioRoute = preferred ?? route;
      if (_error == L10n.current.voice_audio_route_failed) _error = null;
    } on Object {
      if (!explicit) rethrow;
      _error = L10n.current.voice_audio_route_failed;
    }
    if (notify) notifyListeners();
  }

  Future<bool> _ensureBluetoothPermission() async {
    if (kIsWeb || defaultTargetPlatform != TargetPlatform.android) return true;
    if (!_appActive) return permissions.Permission.bluetoothConnect.isGranted;
    final results = await <permissions.Permission>[
      permissions.Permission.bluetoothConnect,
    ].request();
    final statuses = results.values;
    if (voiceBluetoothPermissionsGranted(statuses)) {
      if (_error == _voiceBluetoothDeniedMessage ||
          _error == _voiceBluetoothSettingsMessage) {
        _error = null;
      }
      return true;
    }
    _error = voiceBluetoothPermissionMessage(statuses);
    notifyListeners();
    return false;
  }

  Future<void> refreshOccupancy() async {
    final target = _channel;
    if (target == null || !connected || _callRef != null) return;
    try {
      final snapshot = await _repository.voiceOccupancy(target.ref);
      if (_channel?.ref != target.ref || !connected) return;
      final next = <String, Map<String, Object?>>{};
      for (final raw
          in snapshot['participants'] as List? ?? const <Object?>[]) {
        if (raw is! Map) continue;
        final item = raw.cast<String, Object?>();
        final identity = '${item['identity'] ?? ''}';
        if (identity.isNotEmpty) next[identity] = item;
      }
      _occupants
        ..clear()
        ..addAll(next);
      if (target.type == ChannelType.stage) {
        final room = _room;
        final identity = room?.localParticipant?.identity;
        final local = identity == null ? null : next[identity];
        final capabilities = voiceChannelCapabilities(
          target,
          authoritativeCanSpeak: local?['can_speak'] == true,
          authoritativeCanStream: local?['can_stream'] == true,
        );
        final gainedSpeak = capabilities.canSpeak && !_canSpeak;
        _canSpeak = capabilities.canSpeak;
        _canStream = capabilities.canStream;
        _canUseVad = _grantAllowsVad && capabilities.canUseVad;
        if (!_canSpeak) {
          ++_microphoneGeneration;
          _muted = true;
          _pushHeld = false;
          await room?.localParticipant?.setMicrophoneEnabled(false);
        } else if (gainedSpeak && !_appActive) {
          // A stage promotion must not open a new microphone in the background.
          _muted = true;
        } else if (gainedSpeak) {
          final microphone = await permissions.Permission.microphone.request();
          if (_channel?.ref != target.ref || _room != room) return;
          if (microphone.isGranted && room != null) {
            await room.localParticipant?.setMicrophoneEnabled(
              _microphoneShouldPublish,
            );
            if (_channel?.ref != target.ref || _room != room) {
              await _stopMicrophoneCapture(room);
              return;
            }
          } else if (!microphone.isGranted) {
            _muted = true;
            _error = L10n.current
                .ui_microphone_access_was_denied_you_re_connected_ff4a5275;
          }
        }
        if (!_canStream) {
          _camera = false;
          _screen = false;
          await room?.localParticipant?.setCameraEnabled(false);
          await room?.localParticipant?.setScreenShareEnabled(false);
        }
      }
      notifyListeners();
    } on Object {
      // Occupancy is best-effort and must never tear down healthy audio.
    }
  }

  Future<void> setParticipantVolume(String identity, double volume,
      {bool stream = false}) async {
    if (!volume.isFinite) return;
    final bounded = volume.clamp(0, 1).toDouble();
    (stream ? _streamVolumes : _participantVolumes)[identity] = bounded;
    final participant = _room?.remoteParticipants[identity];
    if (participant != null) {
      for (final publication in participant.audioTrackPublications) {
        if (publication.track case final RemoteAudioTrack track) {
          await _applyVolume(identity, track, publication.source);
        }
      }
    }
    notifyListeners();
  }

  Future<void> _applyVolume(
    String identity,
    RemoteAudioTrack track,
    TrackSource source,
  ) =>
      rtc.Helper.setVolume(
          source == TrackSource.screenShareAudio
              ? streamVolume(identity)
              : participantVolume(identity),
          track.mediaStreamTrack);

  Future<void> setServerMute(
    EntityRef guild,
    EntityRef user,
    bool muted,
  ) async {
    await _repository.updateMemberVoice(guild, user, serverMute: muted);
    await refreshOccupancy();
  }

  Future<void> setServerDeaf(
    EntityRef guild,
    EntityRef user,
    bool deafened,
  ) async {
    await _repository.updateMemberVoice(guild, user, serverDeaf: deafened);
    await refreshOccupancy();
  }

  Future<void> disconnectParticipant(EntityRef guild, EntityRef user) async {
    await _repository.disconnectMemberVoice(guild, user);
    await refreshOccupancy();
  }

  Future<void> moveParticipant(
    EntityRef guild,
    EntityRef user,
    EntityRef target,
  ) async {
    await _repository.moveMemberVoice(guild, user, target);
    await refreshOccupancy();
  }

  String? get stageInvitationId {
    final identity = _room?.localParticipant?.identity;
    if (!connected || _channel?.type != ChannelType.stage || identity == null) {
      return null;
    }
    final state = occupant(identity);
    final id = state?['stage_invitation_id'];
    return state?['suppressed'] == true && id is String ? id : null;
  }

  Future<void> respondToStageInvitation(
    EntityRef guild,
    String invitation, {
    required bool accept,
  }) async {
    final target = _channel;
    if (target == null || invitation != stageInvitationId) return;
    await _repository.updateMyStageVoiceState(
      guild,
      <String, Object?>{
        'channel_id': target.ref.wire,
        'stage_invitation_id': invitation,
        'invitation_response': accept ? 'accept' : 'decline',
      },
    );
    await refreshOccupancy();
  }

  Future<void> requestToSpeak(EntityRef guild,
      {required bool requested}) async {
    await _repository.updateMyStageVoiceState(
      guild,
      <String, Object?>{
        'request_to_speak_timestamp':
            requested ? DateTime.now().toUtc().toIso8601String() : null,
      },
    );
    await refreshOccupancy();
  }

  Future<void> moveSelfToStageAudience(EntityRef guild) async {
    await _repository.updateMyStageVoiceState(
      guild,
      const <String, Object?>{'suppress': true},
    );
    await refreshOccupancy();
  }

  Future<void> setStageParticipantSuppressed(
    EntityRef guild,
    EntityRef user,
    bool suppressed,
  ) async {
    await _repository.updateStageVoiceState(
      guild,
      user,
      suppress: suppressed,
    );
    await refreshOccupancy();
  }

  Future<void> toggleInputMode() async {
    if (!_canSpeak || (_pushToTalk && !_canUseVad)) return;
    final next = !_pushToTalk;
    if (next) {
      await _room?.localParticipant?.setMicrophoneEnabled(false);
    } else if (!_muted) {
      final room = _room;
      if (room != null) {
        final protected = await _activateBackgroundService(
          room,
          microphone: true,
        );
        if (_room != room) return;
        if (defaultTargetPlatform == TargetPlatform.android && !protected) {
          return;
        }
        await room.localParticipant?.setMicrophoneEnabled(true);
        if (_room != room) {
          await _stopMicrophoneCapture(room);
          return;
        }
      }
    }
    _pushToTalk = next;
    _pushHeld = false;
    final activeRoom = _room;
    if (next && _appActive && activeRoom != null) {
      await _activateBackgroundService(activeRoom, microphone: false);
    }
    notifyListeners();
  }

  Future<void> setPushHeld(bool held) {
    final room = _room;
    final canPress =
        room != null && _pushToTalk && !_muted && _canSpeak && _appActive;
    if (held == _pushHeld || (held && !canPress)) return _pendingPushChange;
    _pushHeld = held;
    if (!held) _feedback.dismiss();
    notifyListeners();
    if (room == null) return _pendingPushChange;
    Future<void> update() async {
      if (room != _room || !_pushToTalk || _pushHeld != held) return;
      if (held) {
        final protected =
            await _activateBackgroundService(room, microphone: true);
        if (room != _room || !_pushToTalk || !_microphoneShouldPublish) return;
        if (defaultTargetPlatform == TargetPlatform.android && !protected) {
          _pushHeld = false;
          notifyListeners();
          return;
        }
      }
      await room.localParticipant?.setMicrophoneEnabled(held);
      if (held && room != _room) {
        await _stopMicrophoneCapture(room);
        return;
      }
      if (!held && room == _room && !_pushHeld && _appActive) {
        await _activateBackgroundService(room, microphone: false);
      }
    }

    final change = _pendingPushChange.then((_) => update());
    _pendingPushChange = change.catchError((Object _) {});
    return change;
  }

  /// Records that the UI moved into the background without changing the
  /// desired room membership. LiveKit and the Android foreground service keep
  /// audio alive; transient reconnecting states continue to render as joined.
  void didEnterBackground() {
    _appActive = false;
    _micSignal.dismiss();
    // A touch release may never reach the app after switching to a video.
    if (_pushHeld) unawaited(setPushHeld(false));
    _adaptiveVideo?.setVideoVisible(videoPip.active);
  }

  /// Reconciles native audio and, if the operating system exhausted LiveKit's
  /// reconnect attempts while suspended, obtains a fresh short-lived grant.
  Future<void> didResume() async {
    _appActive = true;
    _adaptiveVideo?.setVideoVisible(true);
    final room = _room;
    final action = resolveVoiceResumeAction(
      connecting: _connecting,
      hasRoom: room != null && _channel != null,
      connectionState: room?.connectionState,
      recoverableDisconnect: _recoverableDisconnect,
      pendingJoin: _retryJoinOnResume,
    );
    switch (action) {
      case VoiceResumeAction.none:
        break;
      case VoiceResumeAction.retryProtectedJoin:
        final target = _channel;
        final call = _callRef;
        _retryJoinOnResume = false;
        if (target != null) {
          await connect(target, callRef: call, force: true);
          return;
        }
        break;
      case VoiceResumeAction.activateBackgroundService:
        await _activateBackgroundService(room!);
        break;
      case VoiceResumeAction.restoreConnectedMedia:
        await _restoreForegroundMedia(room!);
        unawaited(refreshOccupancy());
        break;
      case VoiceResumeAction.recoverDisconnectedRoom:
        await _recoverDisconnectedRoom(room!);
        return;
    }
    notifyListeners();
  }

  Future<void> _recoverDisconnectedRoom(Room room) async {
    final target = _channel;
    final call = _callRef;
    if (target == null ||
        _room != room ||
        (room.connectionState != ConnectionState.disconnected &&
            room.connectionState != ConnectionState.reconnecting) ||
        !_recoverableDisconnect ||
        _connecting) {
      return;
    }
    final now = DateTime.now();
    if (_lastRecovery == null ||
        now.difference(_lastRecovery!) > const Duration(minutes: 1)) {
      _recoveryAttempts = 0;
    }
    if (_recoveryAttempts >= 3) {
      await leave(reason: 'Voice could not reconnect. Join again to retry.');
      return;
    }
    _lastRecovery = now;
    _recoveryAttempts++;
    await connect(target, callRef: call, force: true);
  }

  Future<void> _restoreForegroundMedia(Room room) async {
    if (_room != room || room.connectionState != ConnectionState.connected) {
      return;
    }
    final generation = _generation;
    bool isCurrent() => generation == _generation && _room == room;
    final protected = await _activateBackgroundService(room);
    if (!isCurrent() ||
        (defaultTargetPlatform == TargetPlatform.android && !protected)) {
      return;
    }
    var deviceRestoreFailed = false;
    try {
      await selectAudioRoute(_audioRoute, explicit: false);
    } on Object {
      deviceRestoreFailed = true;
    }
    if (!isCurrent() || room.connectionState != ConnectionState.connected) {
      return;
    }
    if (_canSpeak && !_initialMicrophoneStarting) {
      try {
        await room.localParticipant?.setMicrophoneEnabled(
          _microphoneShouldPublish,
        );
        if (!isCurrent()) {
          await _stopMicrophoneCapture(room);
          return;
        }
      } on Object {
        deviceRestoreFailed = true;
      }
    }
    if (!isCurrent()) return;
    final media = await _restorePublishedMedia(
      room,
      cameraRequested: _camera,
      screenRequested: _screen &&
          (room.localParticipant?.videoTrackPublications.any((publication) =>
                  publication.source == TrackSource.screenShareVideo &&
                  !publication.muted) ??
              false),
    );
    if (!isCurrent()) return;
    if (deviceRestoreFailed && !media.failed) {
      _error = L10n
          .current.ui_voice_reconnected_but_a_media_device_could_no_40cfbe37;
      notifyListeners();
    }
  }

  Future<VoiceMediaRestoreResult> _restorePublishedMedia(
    Room room, {
    required bool cameraRequested,
    required bool screenRequested,
  }) async {
    final generation = _generation;
    final participant = room.localParticipant;
    final result = await restoreVoiceMediaIntent(
      canStream: _canStream,
      cameraRequested: cameraRequested,
      screenRequested: screenRequested,
      publishCamera: () async {
        if (participant == null) {
          throw StateError(L10n
              .current.ui_the_local_voice_participant_is_unavailable_79825800);
        }
        if (!await _activateBackgroundService(room, camera: true)) {
          throw StateError(_backgroundServiceError);
        }
        await participant.setCameraEnabled(
          true,
          videoPublishOptions: AdaptiveVideo.publishOptions(
              room, TrackSource.camera, _mediaQuality,
              controller: _adaptiveVideo),
          cameraCaptureOptions: cameraCaptureOptionsForMode(
            _voiceMediaPolicy.videoQualityMode,
            cameraPosition: _cameraPosition,
          ),
        );
      },
      // Native screen capture requires an explicit picker. An existing
      // publication remains active across foreground transitions.
      publishScreen: () async {
        if (participant?.videoTrackPublications.any((publication) =>
                publication.source == TrackSource.screenShareVideo &&
                !publication.muted) !=
            true) {
          throw StateError('Screen sharing ended.');
        }
      },
    );
    if (generation != _generation || _room != room) return result;
    _camera = result.camera;
    _screen = result.screen;
    if (result.failed) {
      final failed = <String>[
        if (result.cameraFailed) 'camera',
        if (result.screenFailed) 'screen sharing',
      ].join(' and ');
      _error = L10n.current
          .ui_voice_reconnected_but_value0_could_not_be_res_93448138(
              (failed).toString());
      notifyListeners();
    }
    return result;
  }

  Future<bool> _activateBackgroundService(
    Room room, {
    bool? microphone,
    bool? screenShare,
    bool? camera,
  }) async {
    if ((!_appActive && screenShare != true) || _room != room) return false;
    final generation = _generation;
    final ready = await _setBackgroundServiceActive(
      true,
      microphone: microphone ?? _microphoneShouldPublish,
      screenShare: screenShare ?? _screen,
      camera: camera ?? _camera,
    );
    if (generation != _generation || _room != room) return false;
    if (!ready && defaultTargetPlatform == TargetPlatform.android) {
      _error = _backgroundServiceError;
      notifyListeners();
      return false;
    }
    if (ready && _error == _backgroundServiceError) {
      _error = null;
      notifyListeners();
    }
    return ready;
  }

  Future<void> _finishTerminalDisconnect(
    Room room,
    DisconnectReason? reason,
  ) async {
    if (_room != room || _pendingDisposal != null) return;
    ++_microphoneGeneration;
    _initialMicrophoneStarting = false;
    final generation = ++_generation;
    final events = _events;
    final soundboardPlayer = _soundboardPlayer;
    final stopScreen =
        !kIsWeb && defaultTargetPlatform == TargetPlatform.iOS && _screen;
    final audible = _audibleRoom != null;
    final deafened = _deafened;
    _audibleRoom = null;
    _soundboardPlayer = null;
    _adaptiveVideo?.close();
    _adaptiveVideo = null;
    _watchedScreens = const [];
    videoPip.configure(null);
    _videoNotice = null;
    _room = null;
    _events = null;
    room.removeListener(_notifyRoomChanged);
    _occupancyTimer?.cancel();
    _occupancyTimer = null;
    _occupants.clear();
    _participantVolumes.clear();
    _streamVolumes.clear();
    _channel = null;
    _callRef = null;
    _connecting = false;
    _muted = false;
    _deafened = false;
    _camera = false;
    _cameraPosition = CameraPosition.front;
    _cameraSwitching = false;
    _screen = false;
    _pushHeld = false;
    _canSpeak = false;
    _canStream = false;
    _canUseVad = false;
    _voiceMediaPolicy = VoiceMediaPolicy.defaults;
    _recoverableDisconnect = false;
    _retryJoinOnResume = false;
    _activeElsewhereClient = null;
    _endedCallRef = null;
    _cancelRecovery();
    _recoveryAttempts = 0;
    _connectionId = null;
    _grantGeneration = null;
    _pendingRecoveryId = null;
    _restoring = false;
    unawaited(_savePrevious(null));
    _error = voiceDisconnectMessage(reason);
    _notify();
    await disposeVoiceRoomResources(
      stopSoundboard: soundboardPlayer == null
          ? null
          : () async {
              try {
                await soundboardPlayer.stop();
              } finally {
                await soundboardPlayer.dispose();
              }
            },
      finishCues: () async {
        if (audible && !_disposed && !deafened) {
          await _playCue('leave');
        } else {
          await _playCue('stop');
        }
      },
      stopBroadcastExtension:
          stopScreen ? _mediaQuality.stopIosBroadcastExtension : null,
      stopBackgroundService: () => _setBackgroundServiceActive(false),
      stopMicrophone: () => _stopMicrophoneCapture(room),
      disposeEvents: events?.dispose,
      // The room has already emitted its terminal disconnect. Calling
      // disconnect() here can recursively emit the same event; dispose the
      // detached owner directly instead.
      disposeRoom: room.dispose,
    );
    if (_generation == generation) await _resetCallRoute();
  }

  Future<void> _resetCallRoute() async {
    if (kIsWeb || defaultTargetPlatform != TargetPlatform.iOS) return;
    _audioRoute = VoiceAudioRoute.speaker;
    if (_preferredRoute == null) return;
    _preferredRoute = null;
    try {
      await AudioManager.instance.setCallAudioRoute(null);
    } on Object {
      // The next join also reapplies automatic routing before connecting.
    }
  }

  Future<void> leave({String? reason}) async {
    _cancelRecovery();
    _retryJoinOnResume = false;
    ++_microphoneGeneration;
    _initialMicrophoneStarting = false;
    final generation = ++_generation;
    await _disposeRoom(notify: false);
    if (_generation != generation) return;
    await _resetCallRoute();
    if (_generation != generation) return;
    _channel = null;
    _callRef = null;
    _connecting = false;
    _muted = false;
    _deafened = false;
    _camera = false;
    _cameraPosition = CameraPosition.front;
    _cameraSwitching = false;
    _screen = false;
    _pushHeld = false;
    _canSpeak = false;
    _canStream = false;
    _voiceMediaPolicy = VoiceMediaPolicy.defaults;
    _recoverableDisconnect = false;
    _retryJoinOnResume = false;
    _activeElsewhereClient = null;
    _endedCallRef = null;
    _cancelRecovery();
    _recoveryAttempts = 0;
    _connectionId = null;
    _grantGeneration = null;
    _pendingRecoveryId = null;
    _restoring = false;
    unawaited(_savePrevious(null));
    _error = reason;
    notifyListeners();
  }

  void _roomChanged(Room room) {
    if (_room == room) _notify();
  }

  void _notifyRoomChanged() => _notify();

  VideoTrack? get pipTrack {
    final tracks = participants
        .expand((p) => p.videoTrackPublications)
        .where((p) => !p.muted && p.track != null)
        .map((p) => p.track!)
        .whereType<VideoTrack>();
    return tracks.whereType<RemoteVideoTrack>().firstOrNull ??
        tracks.firstOrNull;
  }

  bool _pipAllowed = false;
  List<String> _watchedScreens = const [];

  void setWatchedScreens(Iterable<Participant> participants) {
    if (_disposed || defaultTargetPlatform != TargetPlatform.iOS) return;
    _watchedScreens = participants
        .whereType<RemoteParticipant>()
        .map((participant) => participant.identity)
        .toList(growable: false);
    _syncPip();
  }

  void allowPip(bool allowed) {
    _pipAllowed = allowed;
    _syncPip();
    _adaptiveVideo?.setVideoVisible(_appActive || videoPip.active);
  }

  void _syncPip() {
    final room = _room;
    final channel = _channel;
    if (!_pipAllowed || !joined || room == null || channel == null) {
      videoPip.configure(null);
      return;
    }
    if (defaultTargetPlatform != TargetPlatform.iOS) {
      videoPip.configure(pipTrack);
      return;
    }
    final local = room.localParticipant;
    final localSpeaking = _microphoneShouldPublish && local?.isSpeaking == true;
    final target = selectPipTarget(
      local: local,
      remotes: room.remoteParticipants,
      watchedScreens: _watchedScreens,
      localSpeaking: localSpeaking,
    );
    final person = target?.participant;
    final user = _participantUser(channel, person);
    final name = user?.name ?? person?.name ?? '';
    videoPip.configure(target?.track, avatar: (
      initial: name.trim().characters.firstOrNull?.toUpperCase() ?? '?',
      image: user == null
          ? null
          : publicAssetUri(user.ref.domain, user.avatarHash,
              variant: 'thumbnail_128'),
      speaking: person == local ? localSpeaking : person?.isSpeaking == true,
    ));
  }

  void _notify() {
    if (!_disposed) notifyListeners();
  }

  Future<void>? _pendingDisposal;
  Future<void> _disposeRoom({
    required bool notify,
    bool silent = false,
    bool retainService = false,
  }) {
    final stopScreen =
        !kIsWeb && defaultTargetPlatform == TargetPlatform.iOS && _screen;
    if (_pendingDisposal == null &&
        _room == null &&
        _events == null &&
        _soundboardPlayer == null &&
        _audibleRoom == null &&
        !_backgroundServiceActive &&
        !stopScreen) {
      _occupancyTimer?.cancel();
      _occupancyTimer = null;
      _occupants.clear();
      if (notify) notifyListeners();
      return Future<void>.value();
    }
    final pending = _pendingDisposal;
    if (pending != null) {
      // A hangup or channel switch can supersede a recovery during teardown.
      return pending.then((_) async {
        if (!retainService && _backgroundServiceActive) {
          await _setBackgroundServiceActive(false);
        }
      });
    }
    return _pendingDisposal = _releaseRoom(
      notify: notify,
      silent: silent,
      retainService: retainService,
    ).whenComplete(() => _pendingDisposal = null);
  }

  Future<void> _releaseRoom({
    required bool notify,
    required bool silent,
    required bool retainService,
  }) async {
    _occupancyTimer?.cancel();
    _occupancyTimer = null;
    _occupants.clear();
    final room = _room;
    final events = _events;
    final soundboardPlayer = _soundboardPlayer;
    final stopScreen =
        !kIsWeb && defaultTargetPlatform == TargetPlatform.iOS && _screen;
    final audible = _audibleRoom != null;
    final deafened = _deafened;
    _audibleRoom = null;
    _soundboardPlayer = null;
    _adaptiveVideo?.close();
    _adaptiveVideo = null;
    _watchedScreens = const [];
    videoPip.configure(null);
    _videoNotice = null;
    // A touch belongs to this room. Its release may arrive during recovery.
    _pushHeld = false;
    _room = null;
    _events = null;
    _voiceMediaPolicy = VoiceMediaPolicy.defaults;
    room?.removeListener(_notifyRoomChanged);
    // Silence outgoing voice immediately while any leave cue finishes playing.
    if (room?.localParticipant case final participant?) {
      for (final publication in participant.audioTrackPublications) {
        final track = publication.track;
        if (track != null && !track.muted) {
          track.mediaStreamTrack.enabled = false;
        }
      }
    }
    await disposeVoiceRoomResources(
      stopSoundboard: soundboardPlayer == null
          ? null
          : () async {
              try {
                await soundboardPlayer.stop();
              } finally {
                await soundboardPlayer.dispose();
              }
            },
      finishCues: () async {
        if (audible && !_disposed && !deafened && !silent) {
          await _playCue('leave');
        } else {
          await _playCue('stop');
        }
      },
      stopBroadcastExtension:
          stopScreen ? _mediaQuality.stopIosBroadcastExtension : null,
      stopBackgroundService: retainService
          ? (_screen ? _backgroundService.screenCaptureStopped : null)
          : () => _setBackgroundServiceActive(false),
      stopMicrophone: room == null ? null : () => _stopMicrophoneCapture(room),
      disconnectRoom: room?.disconnect,
      disposeEvents: events?.dispose,
      disposeRoom: room?.dispose,
    );
    if (notify) notifyListeners();
  }

  String _friendly(Object exception, {required String step}) {
    if (exception is KaedeException &&
        exception.code == 'VOICE_SESSION_ENDED') {
      return 'This voice session ended. Join again to start a new connection.';
    }
    if (exception is KaedeException || exception is UserInputException) {
      return userFacingError(exception);
    }
    if (step == 'open_encryption' || step == 'prepare_encrypted_media') {
      return userFacingError(exception,
          fallback: L10n.current.encrypted_voice_setup_failed);
    }
    final text = '$exception';
    if (text.contains('403') || text.toLowerCase().contains('forbidden')) {
      return 'You do not have permission to join this voice channel.';
    }
    return 'Kaede could not connect to voice. Check your connection and microphone permissions, then try again.';
  }

  @override
  void dispose() {
    _cancelRecovery();
    _disposed = true;
    videoPip.dispose();
    _occupancyTimer?.cancel();
    _generation += 1;
    unawaited(_disposeRoom(notify: false));
    final soundboardPlayer = _soundboardPlayer;
    _soundboardPlayer = null;
    if (soundboardPlayer != null) unawaited(soundboardPlayer.dispose());
    super.dispose();
  }
}
