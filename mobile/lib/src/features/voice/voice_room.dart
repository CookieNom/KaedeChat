import 'dart:async';
import 'dart:math' as math;
import 'dart:ui' show lerpDouble;

import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart' hide ConnectionState;
import 'package:flutter/services.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:kaede_mobile/src/api/guild_admin_repository.dart';
import 'package:kaede_mobile/src/api/kaede_repository.dart';
import 'package:kaede_mobile/src/api/stage_instances_repository.dart';
import 'package:kaede_mobile/src/app/mobile_controller.dart';
import 'package:kaede_mobile/src/app/providers.dart';
import 'package:kaede_mobile/src/core/debug_log.dart';
import 'package:kaede_mobile/src/core/errors.dart';
import 'package:kaede_mobile/src/core/refs.dart';
import 'package:kaede_mobile/src/domain/guild_admin.dart';
import 'package:kaede_mobile/src/domain/guild_hierarchy.dart';
import 'package:kaede_mobile/src/domain/models.dart';
import 'package:kaede_mobile/src/domain/stage_instances.dart';
import 'package:kaede_mobile/src/domain/stage_permissions.dart';
import 'package:kaede_mobile/src/features/chat/composer_pickers.dart';
import 'package:kaede_mobile/src/features/shared/action_feedback.dart';
import 'package:kaede_mobile/src/features/shared/remote_media.dart';
import 'package:kaede_mobile/src/features/voice/channel_voice_roster.dart';
import 'package:kaede_mobile/src/features/voice/media_quality.dart';
import 'package:kaede_mobile/src/features/voice/soundboard_access.dart';
import 'package:kaede_mobile/src/features/voice/voice_elapsed.dart';
import 'package:kaede_mobile/src/features/voice/voice_session.dart';
import 'package:kaede_mobile/src/features/voice/voice_sheets.dart';
import 'package:kaede_mobile/src/l10n/language_controller.dart';
import 'package:kaede_mobile/src/protocol/generated.dart';
import 'package:kaede_mobile/src/theme/kaede_theme.dart';
import 'package:livekit_client/livekit_client.dart';

String voiceParticipantLabel({
  required String liveName,
  required String identity,
  String? knownName,
}) {
  final resolvedLiveName = liveName.trim();
  if (resolvedLiveName.isNotEmpty) return resolvedLiveName;
  final resolvedKnownName = knownName?.trim() ?? '';
  if (resolvedKnownName.isNotEmpty) return resolvedKnownName;
  return identity.split('@').first;
}

bool voiceChannelAllows(KaedeChannel channel, int permission) =>
    channel.allows(Permission.administrator) || channel.allows(permission);

bool canSetVoiceChannelStatusNow(
  KaedeChannel channel, {
  required bool joined,
}) =>
    channel.type == ChannelType.voice &&
    voiceChannelAllows(channel, Permission.setVoiceChannelStatus) &&
    (joined || voiceChannelAllows(channel, Permission.manageChannels));

bool canStartStageNow(KaedeChannel channel, {required bool notify}) =>
    canManageStageChannel(channel) &&
    (!notify || voiceChannelAllows(channel, Permission.mentionEveryone));

List<KaedeChannel> voiceMoveDestinationChannels(
  KaedeGuild guild,
  KaedeChannel source,
) =>
    guild.channels
        .where((channel) =>
            channel.type.isVoiceLike &&
            channel.ref != source.ref &&
            voiceChannelAllows(channel, Permission.moveMembers))
        .toList(growable: false);

String? _knownVoiceParticipantName(MobileState state, String identity) {
  EntityRef reference;
  try {
    reference = EntityRef.parse(identity);
  } on Object {
    return null;
  }
  if (state.user?.ref == reference) return state.user!.name;
  final profile = state.userProfiles[reference];
  if (profile != null) return profile.name;
  for (final dm in state.dms) {
    for (final user in dm.recipients) {
      if (user.ref == reference) return user.name;
    }
  }
  for (final messages in state.messageStore.values) {
    for (final message in messages) {
      if (message.author case final author? when author.ref == reference) {
        return author.name;
      }
    }
  }
  return null;
}

typedef _SoundboardGroup = ({
  String key,
  String label,
  List<SoundboardSound> sounds
});

Future<List<_SoundboardGroup>> _loadSoundboardGroups(
  KaedeRepository repository,
  List<KaedeGuild> availableGuilds,
  EntityRef? currentGuildRef, {
  required bool canUseExternalSounds,
}) async {
  final guilds = availableGuilds
      .where(
        (guild) => soundboardSourceAllowed(
          targetGuildRef: currentGuildRef,
          sourceGuildRef: guild.ref,
          canUseExternalSounds: canUseExternalSounds,
        ),
      )
      .toList()
    ..sort((left, right) {
      final leftCurrent = left.ref == currentGuildRef;
      final rightCurrent = right.ref == currentGuildRef;
      if (leftCurrent != rightCurrent) return leftCurrent ? -1 : 1;
      return left.name.compareTo(right.name);
    });
  final defaultFuture = () async {
    try {
      return await repository.defaultSoundboardSounds();
    } on Object {
      return const <SoundboardSound>[];
    }
  }();
  final guildFutures = guilds.map((guild) async {
    try {
      return await repository.soundboardSounds(guild.ref);
    } on Object {
      return const <SoundboardSound>[];
    }
  }).toList(growable: false);
  final results = await Future.wait([defaultFuture, ...guildFutures]);
  final groups = <_SoundboardGroup>[];
  if (results.first.isNotEmpty) {
    groups.add((
      key: 'default',
      label: L10n.current.ui_discord_sounds_e639de1d,
      sounds: results.first
    ));
  }
  for (var index = 0; index < guilds.length; index += 1) {
    final sounds = results[index + 1];
    if (sounds.isEmpty) continue;
    final guild = guilds[index];
    groups.add((
      key: guild.ref.wire,
      label: guild.ref == currentGuildRef
          ? L10n.current
              .ui_value0_current_server_cbb9b711((guild.name).toString())
          : guild.name,
      sounds: sounds,
    ));
  }
  return groups;
}

/// A real LiveKit room rather than a UI-only connection placeholder.
///
/// LiveKit owns capture and playback on mobile so the operating system's AEC,
/// noise suppression, audio routing and call lifecycle remain coherent.
final class VoiceRoom extends ConsumerStatefulWidget {
  const VoiceRoom({
    required this.channel,
    this.callRef,
    this.onApps,
    this.onMinimize,
    this.onOpenChat,
    this.onInvite,
    this.onChannelSettings,
    this.onLeaveCall,
    super.key,
  });

  final KaedeChannel channel;
  final EntityRef? callRef;
  final Future<void> Function()? onApps;
  final VoidCallback? onMinimize;
  final VoidCallback? onOpenChat;
  final Future<void> Function()? onInvite;
  final Future<void> Function()? onChannelSettings;
  final Future<void> Function()? onLeaveCall;

  @override
  ConsumerState<VoiceRoom> createState() => _VoiceRoomState();
}

final class _VoiceRoomState extends ConsumerState<VoiceRoom> {
  static const double _dockHeaderHeight = 84;

  StageInstance? _stageInstance;
  var _stageLoading = false;
  var _respondingToInvitation = false;
  var _stageLoaded = false;
  String? _voiceStatus;
  int? _voiceStartedAt;
  var _voiceStatusBusy = false;
  var _onlyShowVideos = false;
  var _showMyOwnCamera = true;
  var _rtcPreparing = false;
  var _drawerExtent = 0.0;
  Timer? _voiceElapsedTimer;
  StreamSubscription<Map<String, Object?>>? _stageSubscription;
  StreamSubscription<Map<String, Object?>>? _voiceStatusSubscription;
  StreamSubscription<Map<String, Object?>>? _voiceChannelInfoSubscription;
  final DraggableScrollableController _drawerController =
      DraggableScrollableController();

  KaedeChannel get channel => widget.channel;
  EntityRef? get callRef => widget.callRef;

  bool get _canManageStage => canManageStageChannel(channel);

  @override
  void initState() {
    super.initState();
    _drawerController.addListener(_onDrawerScrolled);
    if (callRef != null) Future<void>.microtask(_join);
    if (channel.type == ChannelType.voice) {
      Future<void>.microtask(_loadVoiceStatus);
    }
    _stageSubscription = ref
        .read(mobileControllerProvider.notifier)
        .stageEvents
        .listen(_onStageEvent);
    _voiceStatusSubscription = ref
        .read(mobileControllerProvider.notifier)
        .voiceStatusEvents
        .listen((event) {
      if ('${event['id']}@${event['origin_domain'] ?? event['guild_domain']}' ==
              channel.ref.wire &&
          mounted) {
        setState(() => _voiceStatus = event['status'] as String?);
      }
    });
    _voiceChannelInfoSubscription = ref
        .read(mobileControllerProvider.notifier)
        .voiceChannelInfoEvents
        .listen(_onVoiceChannelInfo);
    final guildRef = channel.guildRef;
    if (guildRef != null) {
      final controller = ref.read(mobileControllerProvider.notifier);
      controller
        ..requestVoiceChannelInfo(guildRef)
        ..requestGuildMembers(guildRef);
    }
    if (channel.type == ChannelType.stage) {
      Future<void>.microtask(_loadStage);
    }
  }

  @override
  void dispose() {
    _drawerController.removeListener(_onDrawerScrolled);
    _drawerController.dispose();
    _voiceElapsedTimer?.cancel();
    unawaited(_stageSubscription?.cancel());
    unawaited(_voiceStatusSubscription?.cancel());
    unawaited(_voiceChannelInfoSubscription?.cancel());
    super.dispose();
  }

  void _onDrawerScrolled() {
    if (!mounted || !_drawerController.isAttached) return;
    final next = _drawerController.size;
    if ((next - _drawerExtent).abs() > 0.002) {
      setState(() => _drawerExtent = next);
    }
  }

  void _toggleDrawer(double minSize, double maxSize) {
    if (!_drawerController.isAttached) return;
    final midpoint = (minSize + maxSize) / 2;
    final target = _drawerController.size > midpoint ? minSize : maxSize;
    unawaited(
      _drawerController.animateTo(
        target,
        duration: const Duration(milliseconds: 260),
        curve: Curves.easeOutCubic,
      ),
    );
  }

  void _collapseDrawer(double minSize) {
    if (!_drawerController.isAttached) return;
    unawaited(
      _drawerController.animateTo(
        minSize,
        duration: const Duration(milliseconds: 220),
        curve: Curves.easeOutCubic,
      ),
    );
  }

  @override
  void didUpdateWidget(covariant VoiceRoom oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (oldWidget.channel.ref != channel.ref) {
      _voiceStatus = null;
      _voiceStartedAt = null;
      _voiceElapsedTimer?.cancel();
      _voiceElapsedTimer = null;
      _onlyShowVideos = false;
      _drawerExtent = 0.0;
      if (channel.type == ChannelType.voice) {
        Future<void>.microtask(_loadVoiceStatus);
      }
      _stageInstance = null;
      _stageLoaded = false;
      if (channel.type == ChannelType.stage) Future<void>.microtask(_loadStage);
      final guildRef = channel.guildRef;
      if (guildRef != null) {
        final controller = ref.read(mobileControllerProvider.notifier);
        controller
          ..requestVoiceChannelInfo(guildRef)
          ..requestGuildMembers(guildRef);
      }
    }
  }

  Future<void> _join() async {
    if (!mounted || _rtcPreparing) return;
    final session = ref.read(voiceSessionProvider);
    if ((session.connecting || session.connected) &&
        session.channel?.ref == channel.ref &&
        session.callRef == callRef) {
      return;
    }
    setState(() => _rtcPreparing = true);
    try {
      if (session.connecting) return;
      // Mobile follows the channel's region setting; join-time region
      // overrides are only offered on web and desktop.
      await session.connect(channel, callRef: callRef);
    } finally {
      if (mounted) setState(() => _rtcPreparing = false);
    }
  }

  String _roomTitle(BuildContext context) {
    if (channel.type == ChannelType.stage) {
      return _stageInstance?.topic ?? channel.name ?? 'Stage channel';
    }
    if (callRef != null) {
      if (channel.conversationType == 'group') {
        return channel.groupDmTitle(ref.read(mobileControllerProvider).user,
            emptyTitle: L10n.current.group_conversation_title);
      }
      if (channel.name?.trim().isNotEmpty == true) return channel.name!.trim();
      if (channel.recipients.isNotEmpty) {
        return channel.recipients.map((user) => user.name).take(2).join(', ');
      }
      return L10n.of(context).ui_call_341dd0c9;
    }
    return channel.name ?? L10n.of(context).ui_voice_channel_d243a4f2;
  }

  String? _roomSubtitle(
    BuildContext context, {
    required bool thisRoom,
    required bool connected,
    required bool reconnecting,
    required bool connecting,
    required String? voiceElapsed,
  }) {
    if (channel.type == ChannelType.stage && !_stageLoaded) {
      return 'Loading Stage…';
    }
    if (channel.type == ChannelType.stage && _stageInstance == null) {
      return 'The Stage has not started';
    }
    if (connecting) return L10n.of(context).ui_connecting_4d2cf951;
    if (reconnecting) return 'Reconnecting…';
    if (channel.type == ChannelType.voice && _voiceStatus?.isNotEmpty == true) {
      return voiceElapsed == null
          ? _voiceStatus!
          : '$_voiceStatus · $voiceElapsed';
    }
    if (connected && voiceElapsed != null) return voiceElapsed;
    if (!connected && voiceElapsed != null) return 'Active for $voiceElapsed';
    return null;
  }

  bool _supportsSoundboard() =>
      soundboardChannelSupported(
        channelType: channel.type == ChannelType.voice ? 2 : 13,
        directCall: callRef != null,
      ) &&
      channel.allows(Permission.speak) &&
      channel.allows(Permission.useSoundboard);

  Future<void> _leaveCall(VoiceSession session) async {
    if (widget.onLeaveCall case final leaveCall?) {
      await leaveCall();
      return;
    }
    await session.leave();
  }

  @override
  Widget build(BuildContext context) {
    final palette = VoiceUiPalette.of(context);
    final session = ref.watch(voiceSessionProvider);
    final mobile = ref.watch(mobileControllerProvider);
    final guild = mobile.activeGuild;
    final canConnect = callRef != null || channel.allows(Permission.connect);
    final thisRoom =
        session.channel?.ref == channel.ref && session.callRef == callRef;
    final connected = thisRoom && session.connected;
    final joined = thisRoom && session.joined;
    final invitation = connected ? session.stageInvitationId : null;
    final connecting = _rtcPreparing || (thisRoom && session.connecting);
    final canSetVoiceStatus =
        canSetVoiceChannelStatusNow(channel, joined: joined);
    final reconnecting = thisRoom && session.reconnecting;
    final allParticipants =
        joined ? session.participants : const <Participant>[];
    final filteredParticipants = _onlyShowVideos
        ? allParticipants
            .where((participant) => participant.videoTrackPublications.any(
                  (publication) =>
                      !publication.muted && publication.track != null,
                ))
            .toList(growable: false)
        : allParticipants;
    final voiceElapsed = voiceElapsedLabel(_voiceStartedAt);
    final subtitle = _roomSubtitle(
      context,
      thisRoom: thisRoom,
      connected: connected,
      reconnecting: reconnecting,
      connecting: connecting,
      voiceElapsed: voiceElapsed,
    );
    if (thisRoom && callRef == null) {
      WidgetsBinding.instance.addPostFrameCallback((_) {
        unawaited(session.reconcilePermissions(channel));
      });
    }

    final bottomSafeArea = MediaQuery.paddingOf(context).bottom;
    final collapsedBottomGap = math.max(12.0, bottomSafeArea);
    final collapsedDockSpace = _dockHeaderHeight + collapsedBottomGap;

    return ColoredBox(
      color: palette.canvas,
      child: Column(
        children: [
          _buildTopBar(
            context,
            palette: palette,
            session: session,
            joined: joined,
            title: _roomTitle(context),
            subtitle: subtitle,
          ),
          Expanded(
            child: LayoutBuilder(
              builder: (context, constraints) {
                final availableHeight = math.max(240.0, constraints.maxHeight);
                final minSize =
                    (collapsedDockSpace / availableHeight).clamp(0.12, 0.44);
                final maxSize = math.min(0.95, math.max(minSize + 0.25, 0.90));
                final attachedExtent =
                    _drawerController.isAttached ? _drawerExtent : minSize;
                final currentSize = attachedExtent <= minSize
                    ? minSize
                    : attachedExtent.clamp(minSize, maxSize);
                final progress = maxSize > minSize
                    ? ((currentSize - minSize) / (maxSize - minSize))
                        .clamp(0.0, 1.0)
                    : 0.0;

                return Stack(
                  children: [
                    Positioned.fill(
                      child: Padding(
                        padding: EdgeInsets.only(
                          bottom: joined ? collapsedDockSpace + 6 : 0,
                        ),
                        child: Column(
                          children: [
                            if (channel.type == ChannelType.stage && !joined)
                              _stageControls(context, session, guild),
                            if (invitation != null && guild != null)
                              _speakerInvitation(
                                  session, guild.ref, invitation),
                            if (!canConnect)
                              const _VoiceNotice(
                                icon: Icons.lock_outline_rounded,
                                text:
                                    'You do not have permission to join this voice channel.',
                              ),
                            if (thisRoom)
                              if (session.activeElsewhereClient
                                  case final activeClient?)
                                _VoiceTakeoverNotice(
                                  activeClient: activeClient,
                                  moving: session.connecting,
                                  onMove: () => session.connect(
                                    channel,
                                    callRef: callRef,
                                    force: true,
                                    takeover: true,
                                  ),
                                  onCancel: () => session.leave(),
                                )
                              else if (session.error case final error?)
                                _VoiceNotice(
                                  icon: Icons.error_outline_rounded,
                                  text: error,
                                ),
                            if (thisRoom &&
                                (session.silentMicrophone ||
                                    session.possibleFeedback))
                              Padding(
                                padding:
                                    const EdgeInsets.symmetric(horizontal: 12),
                                child: Row(
                                  children: [
                                    Expanded(
                                      child: Semantics(
                                        liveRegion: true,
                                        child: Text(session.silentMicrophone
                                            ? L10n.of(context)
                                                .voiceSilentMicrophone
                                            : L10n.of(context)
                                                .voicePossibleFeedback),
                                      ),
                                    ),
                                    const SizedBox(width: 8),
                                    if (!session.silentMicrophone)
                                      ActionButton(
                                        onPressed: () =>
                                            _runVoiceAction(context, () async {
                                          if (session.possibleFeedback) {
                                            await session.toggleMute();
                                          }
                                        }),
                                        child: Text(
                                            L10n.of(context).ui_mute_3f609f74),
                                      ),
                                    IconButton(
                                      tooltip:
                                          L10n.of(context).ui_close_cd86acc3,
                                      onPressed: session.silentMicrophone
                                          ? session.dismissSilentMicrophone
                                          : session.dismissFeedback,
                                      icon: const Icon(Icons.close),
                                    ),
                                  ],
                                ),
                              ),
                            if (thisRoom && session.videoNotice != null)
                              _VoiceNotice(
                                icon: Icons.videocam_outlined,
                                text: session.videoNotice!,
                              ),
                            Expanded(
                              child: !joined
                                  ? connecting
                                      ? Center(
                                          child: Column(
                                            mainAxisSize: MainAxisSize.min,
                                            children: [
                                              const CircularProgressIndicator(),
                                              const SizedBox(height: 14),
                                              Text(
                                                L10n.of(context)
                                                    .ui_connecting_4d2cf951,
                                                style: TextStyle(
                                                  color: palette.textMuted,
                                                ),
                                              ),
                                            ],
                                          ),
                                        )
                                      : _UnjoinedStageBody(
                                          channel: channel,
                                          mobile: mobile,
                                          canConnect: canConnect,
                                          stageUnstarted: channel.type ==
                                                  ChannelType.stage &&
                                              _stageLoaded &&
                                              _stageInstance == null,
                                          canManageStage: _canManageStage,
                                          stageLoading: _stageLoading,
                                          onStartStage: _startStage,
                                        )
                                  : reconnecting
                                      ? Center(
                                          child: Column(
                                            mainAxisSize: MainAxisSize.min,
                                            children: [
                                              const CircularProgressIndicator(),
                                              const SizedBox(height: 14),
                                              Text(
                                                L10n.of(context)
                                                    .ui_restoring_voice_connection_7ca9f98c,
                                                style: TextStyle(
                                                  color: palette.textMuted,
                                                ),
                                              ),
                                            ],
                                          ),
                                        )
                                      : _onlyShowVideos &&
                                              filteredParticipants.isEmpty
                                          ? _NoActiveVideosState(
                                              onShowAll: () => setState(
                                                () => _onlyShowVideos = false,
                                              ),
                                            )
                                          : VoiceRoomMedia(
                                              key: PageStorageKey(channel.ref),
                                              participants:
                                                  filteredParticipants,
                                              onWatchedScreensChanged:
                                                  session.setWatchedScreens,
                                              singleHero: true,
                                              stageSession: channel.type ==
                                                      ChannelType.stage
                                                  ? session
                                                  : null,
                                              tileBuilder:
                                                  (participant, source) {
                                                final targetMember = guild ==
                                                        null
                                                    ? null
                                                    : guildMemberByIdentity(
                                                        mobile.guildMembers[
                                                                guild.ref] ??
                                                            const <GuildMember>[],
                                                        participant.identity,
                                                      );
                                                return _ParticipantTile(
                                                  participant: participant,
                                                  source: source,
                                                  knownName:
                                                      _knownVoiceParticipantName(
                                                    mobile,
                                                    participant.identity,
                                                  ),
                                                  knownUser:
                                                      knownVoiceParticipantUser(
                                                    mobile,
                                                    channel,
                                                    participant.identity,
                                                    targetMember: targetMember,
                                                  ),
                                                  showLocalCamera:
                                                      _showMyOwnCamera,
                                                  session: session,
                                                  guild: guild,
                                                  actorRef: mobile.user?.ref,
                                                  targetMember: targetMember,
                                                  channel: channel,
                                                );
                                              },
                                            ),
                            ),
                            if (joined &&
                                allParticipants.length == 1 &&
                                callRef == null &&
                                widget.onInvite != null)
                              _AddPeoplePromptRow(
                                onTap: () => unawaited(widget.onInvite!()),
                              ),
                            if (joined && session.canSpeak && session.canUseVad)
                              _VoiceInputModePill(
                                pushToTalk: session.pushToTalk,
                                onToggle: () => _runVoiceAction(
                                  context,
                                  session.toggleInputMode,
                                ),
                              ),
                            if (joined && session.pushToTalk)
                              _PushToTalkBar(
                                session: session,
                                onRunAction: (operation) =>
                                    _runVoiceAction(context, operation),
                              ),
                            if (!joined)
                              _buildUnjoinedDock(
                                context,
                                palette: palette,
                                session: session,
                                canConnect: canConnect,
                                connecting: connecting,
                                stageUnstarted:
                                    channel.type == ChannelType.stage &&
                                        _stageInstance == null,
                                bottomSafeArea: bottomSafeArea,
                              ),
                          ],
                        ),
                      ),
                    ),
                    if (joined) ...[
                      if (progress > 0.02)
                        Positioned.fill(
                          child: GestureDetector(
                            behavior: HitTestBehavior.opaque,
                            onTap: () => _collapseDrawer(minSize),
                            child: ColoredBox(
                              color: Colors.black.withValues(
                                alpha: 0.56 * progress,
                              ),
                            ),
                          ),
                        ),
                      DraggableScrollableSheet(
                        controller: _drawerController,
                        initialChildSize: minSize,
                        minChildSize: minSize,
                        maxChildSize: maxSize,
                        snap: true,
                        snapSizes: <double>[minSize, maxSize],
                        builder: (sheetContext, scrollController) {
                          final horizontalMargin =
                              lerpDouble(14, 0, progress) ?? 14;
                          final bottomMargin =
                              lerpDouble(collapsedBottomGap, 0, progress) ??
                                  collapsedBottomGap;
                          final bottomRadius =
                              lerpDouble(24, 0, progress) ?? 24;
                          final background = Color.lerp(
                              palette.dock, palette.sheet, progress)!;
                          final borderAlpha = (1.0 - progress).clamp(0.0, 1.0);
                          final settingsOpacity =
                              ((progress - 0.08) / 0.35).clamp(0.0, 1.0);

                          return Padding(
                            padding: EdgeInsets.fromLTRB(
                              horizontalMargin,
                              0,
                              horizontalMargin,
                              bottomMargin,
                            ),
                            child: DecoratedBox(
                              decoration: BoxDecoration(
                                color: background,
                                borderRadius: BorderRadius.vertical(
                                  top: const Radius.circular(24),
                                  bottom: Radius.circular(bottomRadius),
                                ),
                                border: Border.all(
                                  color: palette.dockBorder.withValues(
                                    alpha: palette.dockBorder.a * borderAlpha,
                                  ),
                                ),
                                boxShadow: [
                                  BoxShadow(
                                    color: Colors.black.withValues(alpha: 0.36),
                                    blurRadius: 20,
                                    offset: const Offset(0, 8),
                                  ),
                                ],
                              ),
                              child: ClipRRect(
                                borderRadius: BorderRadius.vertical(
                                  top: const Radius.circular(24),
                                  bottom: Radius.circular(bottomRadius),
                                ),
                                child: CustomScrollView(
                                  controller: scrollController,
                                  physics:
                                      const AlwaysScrollableScrollPhysics(),
                                  slivers: [
                                    SliverPersistentHeader(
                                      pinned: true,
                                      delegate: _VoiceDockHeaderDelegate(
                                        height: _dockHeaderHeight,
                                        background: background,
                                        child: _buildDockHeader(
                                          context,
                                          palette: palette,
                                          mobile: mobile,
                                          session: session,
                                          onToggleDrawer: () => _toggleDrawer(
                                            minSize,
                                            maxSize,
                                          ),
                                        ),
                                      ),
                                    ),
                                    SliverToBoxAdapter(
                                      child: ExcludeSemantics(
                                        excluding: settingsOpacity < 0.25,
                                        child: IgnorePointer(
                                          ignoring: settingsOpacity < 0.25,
                                          child: Opacity(
                                            opacity: settingsOpacity,
                                            child: _buildDrawerSettings(
                                              context,
                                              palette: palette,
                                              session: session,
                                              guild: guild,
                                              canSetVoiceStatus:
                                                  canSetVoiceStatus,
                                              bottomSafeArea: bottomSafeArea,
                                              onCollapse: () =>
                                                  _collapseDrawer(minSize),
                                            ),
                                          ),
                                        ),
                                      ),
                                    ),
                                  ],
                                ),
                              ),
                            ),
                          );
                        },
                      ),
                    ],
                  ],
                );
              },
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildTopBar(
    BuildContext context, {
    required VoiceUiPalette palette,
    required VoiceSession session,
    required bool joined,
    required String title,
    required String? subtitle,
  }) {
    final canTapTitle = widget.onChannelSettings != null;
    final showFlipCamera = joined && session.camera;
    return SafeArea(
      bottom: false,
      child: Padding(
        padding: const EdgeInsets.fromLTRB(8, 8, 12, 8),
        child: Row(
          children: [
            if (widget.onMinimize case final onMinimize?)
              IconButton(
                tooltip: 'Minimize',
                onPressed: onMinimize,
                icon: Icon(
                  Icons.keyboard_arrow_down_rounded,
                  color: palette.text,
                  size: 28,
                ),
              )
            else
              const SizedBox(width: 8),
            Expanded(
              child: InkWell(
                borderRadius: BorderRadius.circular(10),
                onTap: canTapTitle
                    ? () => unawaited(widget.onChannelSettings!())
                    : null,
                child: Padding(
                  padding:
                      const EdgeInsets.symmetric(horizontal: 6, vertical: 6),
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    mainAxisSize: MainAxisSize.min,
                    children: [
                      Row(
                        mainAxisSize: MainAxisSize.min,
                        children: [
                          Flexible(
                            child: Text(
                              title,
                              maxLines: 1,
                              overflow: TextOverflow.ellipsis,
                              style: TextStyle(
                                color: palette.text,
                                fontSize: 16.5,
                                fontWeight: FontWeight.w700,
                                letterSpacing: -0.2,
                              ),
                            ),
                          ),
                          if (channel.encryptionMode == 'e2ee') ...[
                            const SizedBox(width: 5),
                            Icon(
                              Icons.lock_rounded,
                              size: 13.5,
                              color: palette.textMuted,
                            ),
                          ],
                          if (canTapTitle) ...[
                            const SizedBox(width: 2),
                            Icon(
                              Icons.chevron_right_rounded,
                              size: 19,
                              color: palette.textMuted,
                            ),
                          ],
                        ],
                      ),
                      if (subtitle != null)
                        Text(
                          subtitle,
                          maxLines: 1,
                          overflow: TextOverflow.ellipsis,
                          style: TextStyle(
                            color: palette.textMuted,
                            fontSize: 12,
                            fontWeight: FontWeight.w500,
                          ),
                        ),
                    ],
                  ),
                ),
              ),
            ),
            const SizedBox(width: 6),
            if (showFlipCamera) ...[
              _TopBarIconButton(
                icon: Icons.flip_camera_ios_rounded,
                tooltip: session.cameraPosition == CameraPosition.front
                    ? 'Switch to back camera'
                    : 'Switch to front camera',
                busy: session.cameraSwitching,
                onPressed: session.cameraSwitching
                    ? null
                    : () => unawaited(
                          _runVoiceAction(context, session.flipCamera),
                        ),
              ),
              const SizedBox(width: 6),
            ],
            VoiceAudioRouteButton(
              route: session.audioRoute,
              size: 40,
              onPressed: () =>
                  unawaited(showVoiceAudioOutputSheet(context, session)),
            ),
            if (widget.onInvite case final onInvite?) ...[
              const SizedBox(width: 6),
              _TopBarIconButton(
                icon: Icons.person_add_alt_1_rounded,
                tooltip: L10n.of(context).ui_invite_people_a3ce4cb3,
                onPressed: () => unawaited(onInvite()),
              ),
            ],
            if (widget.onOpenChat case final onOpenChat?) ...[
              const SizedBox(width: 6),
              _TopBarIconButton(
                icon: Icons.chat_bubble_rounded,
                tooltip: 'Show chat',
                onPressed: onOpenChat,
              ),
            ],
          ],
        ),
      ),
    );
  }

  Widget _buildDockHeader(
    BuildContext context, {
    required VoiceUiPalette palette,
    required MobileState mobile,
    required VoiceSession session,
    required VoidCallback onToggleDrawer,
  }) {
    final showSoundboard = _supportsSoundboard();
    final soundboardUnavailable =
        showSoundboard ? _soundboardUnavailableReason(session) : null;
    final leaveTooltip = callRef != null
        ? 'Leave call'
        : channel.type == ChannelType.stage
            ? 'Exit quietly'
            : L10n.of(context).ui_leave_voice_dc19c17a;

    return Padding(
      padding: const EdgeInsets.fromLTRB(12, 8, 12, 10),
      child: Column(
        mainAxisAlignment: MainAxisAlignment.spaceBetween,
        children: [
          GestureDetector(
            behavior: HitTestBehavior.opaque,
            onTap: onToggleDrawer,
            child: Semantics(
              button: true,
              label: 'Voice settings drawer',
              child: Padding(
                padding:
                    const EdgeInsets.symmetric(horizontal: 28, vertical: 3),
                child: Container(
                  width: 38,
                  height: 4,
                  decoration: BoxDecoration(
                    color: palette.handle,
                    borderRadius: BorderRadius.circular(2),
                  ),
                ),
              ),
            ),
          ),
          Row(
            mainAxisAlignment: MainAxisAlignment.spaceBetween,
            children: [
              _DockControlButton(
                icon: session.camera
                    ? Icons.videocam_rounded
                    : Icons.videocam_off_rounded,
                tooltip: session.camera ? 'Turn off camera' : 'Turn on camera',
                highlighted: session.camera,
                onPressed: session.canStream
                    ? () => unawaited(
                        _runVoiceAction(context, session.toggleCamera))
                    : null,
              ),
              _DockControlButton(
                icon: session.muted ? Icons.mic_off_rounded : Icons.mic_rounded,
                tooltip: session.muted
                    ? L10n.of(context).ui_unmute_bb6972bb
                    : L10n.of(context).ui_mute_3f609f74,
                highlighted: session.muted,
                onPressed: session.canSpeak
                    ? () =>
                        unawaited(_runVoiceAction(context, session.toggleMute))
                    : null,
              ),
              _DockControlButton(
                icon: session.screen
                    ? Icons.stop_screen_share_rounded
                    : Icons.mobile_screen_share_rounded,
                tooltip: session.screen
                    ? 'Stop sharing screen'
                    : L10n.of(context).ui_share_your_screen_2fbd40bd,
                highlighted: session.screen,
                accentHighlight: session.screen,
                onPressed: session.canStream
                    ? () => unawaited(_runVoiceAction(
                          context,
                          session.screen
                              ? session.stopScreenShare
                              : () => _showScreenShare(context, session),
                        ))
                    : null,
              ),
              if (showSoundboard)
                _DockControlButton(
                  icon: Icons.campaign_rounded,
                  tooltip: soundboardUnavailable ??
                      L10n.of(context).ui_soundboard_5a91f77c,
                  onPressed: soundboardUnavailable == null
                      ? () => unawaited(_showSoundboard(
                            context,
                            ref,
                            mobile,
                            session,
                          ))
                      : null,
                )
              else
                _DockControlButton(
                  icon: session.deafened
                      ? Icons.headset_off_rounded
                      : Icons.headphones_rounded,
                  tooltip: session.deafened ? 'Undeafen' : 'Deafen',
                  highlighted: session.deafened,
                  onPressed: () => unawaited(
                    _runVoiceAction(context, session.toggleDeafen),
                  ),
                ),
              _DockControlButton(
                icon: Icons.call_end_rounded,
                tooltip: leaveTooltip,
                destructive: true,
                onPressed: () => unawaited(
                  _runVoiceAction(context, () => _leaveCall(session)),
                ),
              ),
            ],
          ),
        ],
      ),
    );
  }

  Widget _buildDrawerSettings(
    BuildContext context, {
    required VoiceUiPalette palette,
    required VoiceSession session,
    required KaedeGuild? guild,
    required bool canSetVoiceStatus,
    required double bottomSafeArea,
    required VoidCallback onCollapse,
  }) {
    final quickActions = <Widget>[
      if (session.channel?.ref == channel.ref &&
          session.callRef == callRef &&
          session.connected)
        _DrawerActionRow(
          icon: Icons.refresh_rounded,
          title: 'Reconnect voice',
          subtitle: 'Restart the connection if audio stops working.',
          enabled: !session.connecting,
          onTap: () {
            onCollapse();
            unawaited(_runVoiceAction(context, session.reconnect));
          },
        ),
      if (widget.onApps case final onApps?)
        _DrawerActionRow(
          icon: Icons.grid_view_rounded,
          title: 'Apps',
          onTap: () {
            onCollapse();
            unawaited(onApps());
          },
        ),
      if (widget.onOpenChat case final onOpenChat?)
        _DrawerActionRow(
          icon: Icons.chat_bubble_rounded,
          title: 'Show Chat',
          onTap: () {
            onCollapse();
            onOpenChat();
          },
        ),
      if (canSetVoiceStatus)
        _DrawerActionRow(
          icon: Icons.edit_note_rounded,
          title: L10n.of(context).ui_voice_channel_status_7c33c678,
          subtitle: _voiceStatus?.isNotEmpty == true ? _voiceStatus : null,
          enabled: !_voiceStatusBusy,
          onTap: () => unawaited(_editVoiceStatus()),
        ),
      if (widget.onChannelSettings case final onChannelSettings?)
        _DrawerActionRow(
          icon: Icons.tune_rounded,
          title: L10n.of(context).ui_channel_settings_635bf631,
          onTap: () {
            onCollapse();
            unawaited(onChannelSettings());
          },
        ),
    ];

    final currentRouteName = voiceAudioRouteLabel(context, session.audioRoute);
    final currentNoise = session.mediaQuality.noiseSuppression;
    final currentAudio = session.mediaQuality.audio;

    return Padding(
      padding:
          EdgeInsets.fromLTRB(16, 6, 16, math.max(24, bottomSafeArea + 16)),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          if (quickActions.isNotEmpty) ...[
            VoiceSettingsGroupCard(children: quickActions),
            const SizedBox(height: 20),
          ],
          if (channel.type == ChannelType.stage) ...[
            _stageControls(context, session, guild),
            const SizedBox(height: 12),
          ],
          _DrawerSectionLabel('Voice & Video Settings'),
          VoiceSettingsGroupCard(
            children: [
              _DrawerSwitchRow(
                icon: session.deafened
                    ? Icons.headset_off_rounded
                    : Icons.headphones_rounded,
                title: 'Deafen',
                subtitle: 'Disables all sound',
                value: session.deafened,
                onChanged: (_) => unawaited(
                  _runVoiceAction(context, session.toggleDeafen),
                ),
              ),
              _DrawerActionRow(
                icon: voiceAudioRouteIcon(session.audioRoute),
                title: 'Change Audio Output',
                subtitle: currentRouteName,
                trailing: Icon(
                  Icons.chevron_right_rounded,
                  color: palette.textMuted,
                  size: 22,
                ),
                onTap: () => unawaited(
                  showVoiceAudioOutputSheet(context, session),
                ),
              ),
              if (session.canSpeak && session.canUseVad)
                _DrawerSwitchRow(
                  icon: session.pushToTalk
                      ? Icons.touch_app_rounded
                      : Icons.graphic_eq_rounded,
                  title: L10n.of(context).ui_push_to_talk_40dec4c0,
                  subtitle: 'Hold button to transmit voice',
                  value: session.pushToTalk,
                  onChanged: (_) => unawaited(
                    _runVoiceAction(context, session.toggleInputMode),
                  ),
                ),
              _DrawerSwitchRow(
                icon: Icons.videocam_rounded,
                title: 'Only Show Videos',
                subtitle: "We won't show non-video participants",
                value: _onlyShowVideos,
                onChanged: (value) => setState(() => _onlyShowVideos = value),
              ),
              _DrawerSwitchRow(
                icon: Icons.portrait_rounded,
                title: 'Show My Own Camera',
                subtitle: 'Show your camera preview in the call',
                value: _showMyOwnCamera,
                onChanged: (value) => setState(() => _showMyOwnCamera = value),
              ),
              if (widget.onInvite case final onInvite?)
                _DrawerActionRow(
                  icon: Icons.person_add_alt_1_rounded,
                  title: 'Invite a friend',
                  trailing: Icon(
                    Icons.chevron_right_rounded,
                    color: palette.textMuted,
                    size: 22,
                  ),
                  onTap: () {
                    onCollapse();
                    unawaited(onInvite());
                  },
                ),
            ],
          ),
          const SizedBox(height: 20),
          _DrawerSectionLabel('Noise Suppression'),
          VoiceSettingsGroupCard(
            children: [
              for (final mode in VoiceNoiseSuppression.values)
                InkWell(
                  onTap: () => unawaited(
                    _runVoiceAction(
                      context,
                      () => session.setNoiseSuppression(mode),
                    ),
                  ),
                  child: Padding(
                    padding: const EdgeInsets.symmetric(
                      horizontal: 16,
                      vertical: 14,
                    ),
                    child: Row(
                      children: [
                        Expanded(
                          child: Column(
                            crossAxisAlignment: CrossAxisAlignment.start,
                            children: [
                              Text(
                                mode.label,
                                style: TextStyle(
                                  color: palette.text,
                                  fontSize: 15,
                                  fontWeight: FontWeight.w600,
                                ),
                              ),
                              const SizedBox(height: 2),
                              Text(
                                mode.subtitle,
                                style: TextStyle(
                                  color: palette.textMuted,
                                  fontSize: 12.5,
                                ),
                              ),
                            ],
                          ),
                        ),
                        const SizedBox(width: 12),
                        VoiceRadioIndicator(selected: currentNoise == mode),
                      ],
                    ),
                  ),
                ),
            ],
          ),
          const SizedBox(height: 20),
          _DrawerSectionLabel(L10n.of(context).ui_outgoing_audio_4b8c2905),
          VoiceSettingsGroupCard(
            children: [
              Padding(
                padding: const EdgeInsets.fromLTRB(16, 14, 16, 12),
                child: Wrap(
                  spacing: 8,
                  runSpacing: 8,
                  children: [
                    for (final quality in VoiceAudioQuality.values)
                      ChoiceChip(
                        selected: quality == currentAudio,
                        onSelected: (_) => unawaited(
                          _runVoiceAction(
                            context,
                            () => session.setAudioQuality(quality),
                          ),
                        ),
                        label: Text(
                          L10n.of(context).ui_value0_value1_kbps_278fa6b3(
                            quality.label,
                            '${quality.bitrate ~/ 1000}',
                          ),
                        ),
                      ),
                  ],
                ),
              ),
              _DrawerSwitchRow(
                icon: Icons.data_saver_on_rounded,
                title: 'Opus DTX',
                subtitle: 'Save bandwidth during silence',
                value: session.mediaQuality.dtx,
                onChanged: (value) => unawaited(
                  _runVoiceAction(
                    context,
                    () => session.setOpusDtx(value),
                  ),
                ),
              ),
            ],
          ),
        ],
      ),
    );
  }

  Widget _buildUnjoinedDock(
    BuildContext context, {
    required VoiceUiPalette palette,
    required VoiceSession session,
    required bool canConnect,
    required bool connecting,
    required bool stageUnstarted,
    required double bottomSafeArea,
  }) {
    final canPreMute =
        channel.type != ChannelType.stage && channel.allows(Permission.speak);
    final transferPending = session.channel?.ref == channel.ref &&
        session.callRef == callRef &&
        session.activeElsewhereClient != null;
    final canJoinNow =
        canConnect && !connecting && !stageUnstarted && !transferPending;
    final joinText = connecting
        ? L10n.of(context).ui_connecting_4d2cf951
        : callRef != null
            ? L10n.of(context).ui_join_call_a0c061ab
            : channel.type == ChannelType.stage
                ? L10n.of(context).ui_join_audience_49b9c9c9
                : L10n.of(context).ui_join_voice_f86abe8f;

    return Padding(
      padding: EdgeInsets.fromLTRB(14, 8, 14, math.max(12, bottomSafeArea)),
      child: Container(
        padding: const EdgeInsets.fromLTRB(12, 10, 12, 12),
        decoration: BoxDecoration(
          color: palette.dock,
          borderRadius: BorderRadius.circular(24),
          border: Border.all(color: palette.dockBorder),
        ),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            Container(
              width: 36,
              height: 4,
              decoration: BoxDecoration(
                color: palette.handle,
                borderRadius: BorderRadius.circular(2),
              ),
            ),
            const SizedBox(height: 12),
            Row(
              children: [
                _DockControlButton(
                  icon:
                      session.muted ? Icons.mic_off_rounded : Icons.mic_rounded,
                  tooltip: session.muted
                      ? L10n.of(context).ui_unmute_bb6972bb
                      : L10n.of(context).ui_mute_3f609f74,
                  highlighted: session.muted,
                  onPressed: canPreMute && !connecting && !session.joined
                      ? () => session.setPreJoinMuted(!session.muted)
                      : null,
                ),
                const SizedBox(width: 12),
                Expanded(
                  child: SizedBox(
                    height: 48,
                    child: FilledButton(
                      onPressed: canJoinNow ? () => unawaited(_join()) : null,
                      style: FilledButton.styleFrom(
                        backgroundColor: palette.joinGreen,
                        foregroundColor: Colors.white,
                        disabledBackgroundColor: palette.subtlePillBg,
                        disabledForegroundColor: palette.textMuted,
                        shape: RoundedRectangleBorder(
                          borderRadius: BorderRadius.circular(24),
                        ),
                        textStyle: const TextStyle(
                          fontSize: 15.5,
                          fontWeight: FontWeight.w700,
                        ),
                      ),
                      child: connecting
                          ? const SizedBox.square(
                              dimension: 20,
                              child: CircularProgressIndicator(
                                strokeWidth: 2.2,
                                color: Colors.white,
                              ),
                            )
                          : Text(
                              joinText,
                              maxLines: 1,
                              overflow: TextOverflow.ellipsis,
                            ),
                    ),
                  ),
                ),
                const SizedBox(width: 12),
                VoiceAudioRouteButton(
                  route: session.audioRoute,
                  size: 46,
                  onPressed: () =>
                      unawaited(showVoiceAudioOutputSheet(context, session)),
                ),
                if (callRef != null && widget.onLeaveCall != null) ...[
                  const SizedBox(width: 10),
                  _DockControlButton(
                    icon: Icons.call_end_rounded,
                    tooltip: 'Leave call',
                    destructive: true,
                    onPressed: () => unawaited(
                      _runVoiceAction(context, () => _leaveCall(session)),
                    ),
                  ),
                ],
              ],
            ),
          ],
        ),
      ),
    );
  }

  Future<void> _editVoiceStatus() async {
    final controller = TextEditingController(text: _voiceStatus ?? '');
    final value = await showDialog<String?>(
      context: context,
      builder: (dialogContext) => AlertDialog(
        title: Text(L10n.of(context).ui_voice_channel_status_7c33c678),
        content: StatefulBuilder(
          builder: (context, setDialogState) => Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              Wrap(
                spacing: 8,
                children: [
                  for (final emoji in const ['😊', '🎮', '🎵', '🎉'])
                    ActionChip(
                      label: Text(emoji),
                      onPressed: () => setDialogState(() {
                        final next = '$emoji ${controller.text}';
                        controller.text =
                            next.length > 500 ? next.substring(0, 500) : next;
                        controller.selection = TextSelection.collapsed(
                          offset: controller.text.length,
                        );
                      }),
                    ),
                  ActionChip(
                    label: Text(L10n.of(context).ui_more_06a440fc),
                    avatar: const Icon(Icons.emoji_emotions_outlined, size: 18),
                    onPressed: () async {
                      final emoji = await showComposerEmojiPicker(
                        dialogContext,
                        repository: ref.read(repositoryProvider),
                        channel: channel,
                        categories: defaultComposerEmojiCategories,
                      );
                      if (emoji == null) return;
                      setDialogState(() {
                        final inserted = insertComposerText(
                          controller.value,
                          '$emoji ',
                          maxLength: 500,
                        );
                        if (inserted != null) controller.value = inserted;
                      });
                    },
                  ),
                ],
              ),
              TextField(
                controller: controller,
                autofocus: true,
                maxLength: 500,
                decoration: InputDecoration(
                    hintText:
                        L10n.of(context).ui_what_is_happening_here_4bc6e776),
              ),
            ],
          ),
        ),
        actions: [
          ActionButton(
            kind: ActionButtonKind.text,
            onPressed: () => Navigator.pop(dialogContext),
            child: Text(L10n.of(context).ui_cancel_35afca3b),
          ),
          ActionButton(
            kind: ActionButtonKind.text,
            onPressed: () => Navigator.pop(dialogContext, ''),
            child: Text(L10n.of(context).ui_clear_04a57fc2),
          ),
          SaveButton(
            controllers: [controller],
            hasChanges: () => controller.text.trim() != (_voiceStatus ?? ''),
            onPressed: () => Navigator.pop(dialogContext, controller.text),
            child: Text(L10n.of(context).ui_save_4d2d5d68),
          ),
        ],
      ),
    );
    controller.dispose();
    if (value == null || !mounted) return;
    final session = ref.read(voiceSessionProvider);
    final joined = session.channel?.ref == channel.ref && session.joined;
    if (!canSetVoiceChannelStatusNow(channel, joined: joined)) {
      _showVoiceError(
        UserInputException('Voice channel permissions changed. Try again.'),
        'Could not update the voice channel status',
      );
      return;
    }
    setState(() => _voiceStatusBusy = true);
    try {
      final normalized = value.trim().isEmpty ? null : value.trim();
      await ref
          .read(repositoryProvider)
          .setVoiceChannelStatus(channel.ref, normalized);
      if (mounted) setState(() => _voiceStatus = normalized);
    } on Object catch (error) {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(content: Text(userFacingError(error))),
        );
      }
    } finally {
      if (mounted) setState(() => _voiceStatusBusy = false);
    }
  }

  void _onVoiceChannelInfo(Map<String, Object?> event) {
    final channels = event['channels'];
    if (channels is List) {
      for (final raw in channels) {
        if (raw is! Map) continue;
        _applyVoiceChannelInfo(
          Map<String, Object?>.from(raw),
          fallbackDomain: event['guild_domain'],
        );
      }
      return;
    }
    _applyVoiceChannelInfo(event, fallbackDomain: event['guild_domain']);
  }

  void _applyVoiceChannelInfo(
    Map<String, Object?> event, {
    Object? fallbackDomain,
  }) {
    if ('${event['id']}@${event['origin_domain'] ?? fallbackDomain}' !=
            channel.ref.wire ||
        !event.containsKey('voice_start_time')) {
      return;
    }
    final raw = event['voice_start_time'];
    final startedAt = voiceStartTimeSeconds(raw);
    if (raw != null && startedAt == null) return;
    _setVoiceStartedAt(startedAt);
  }

  void _setVoiceStartedAt(int? startedAt) {
    if (_voiceStartedAt == startedAt) return;
    _voiceElapsedTimer?.cancel();
    _voiceElapsedTimer = null;
    if (mounted) {
      setState(() => _voiceStartedAt = startedAt);
    } else {
      _voiceStartedAt = startedAt;
    }
    if (startedAt != null) {
      _voiceElapsedTimer = Timer.periodic(const Duration(seconds: 1), (_) {
        if (mounted) setState(() {});
      });
    }
  }

  Future<void> _loadVoiceStatus() async {
    final expected = channel.ref;
    try {
      final status =
          await ref.read(repositoryProvider).voiceChannelStatus(expected);
      if (mounted && channel.ref == expected) {
        setState(() => _voiceStatus = status);
      }
    } on Object {
      // A later gateway update or successful edit remains authoritative.
    }
  }

  Widget _stageControls(
    BuildContext context,
    VoiceSession session,
    KaedeGuild? guild,
  ) {
    if (!_stageLoaded) return const SizedBox.shrink();
    if (_stageInstance == null) {
      return Padding(
        padding: const EdgeInsets.fromLTRB(16, 0, 16, 8),
        child: Row(
          children: [
            Expanded(
              child: Text(
                L10n.of(context).ui_this_stage_hasn_t_started_yet_4fb4ee3f,
                style: TextStyle(color: context.kaede.muted),
              ),
            ),
            if (_canManageStage)
              ActionButton(
                onPressed: _stageLoading ? null : _startStage,
                icon: const Icon(Icons.mic_rounded),
                label: Text(L10n.of(context).ui_start_stage_1d128645),
              ),
          ],
        ),
      );
    }
    final localParticipant =
        session.participants.whereType<LocalParticipant>().firstOrNull;
    final localOccupancy = localParticipant == null
        ? null
        : session.occupant(localParticipant.identity);
    final suppressed = localOccupancy?['suppressed'] == true;
    final requested = localOccupancy?['request_to_speak_timestamp'] != null;
    if (!_canManageStage && (!session.joined || guild == null)) {
      return const SizedBox.shrink();
    }
    return VoiceSettingsGroupCard(
      children: [
        if (session.joined &&
            guild != null &&
            session.stageInvitationId == null)
          if (suppressed)
            _DrawerActionRow(
              icon: requested
                  ? Icons.pan_tool_alt_outlined
                  : Icons.front_hand_outlined,
              title: requested
                  ? L10n.of(context).ui_cancel_request_28568fb6
                  : L10n.of(context).ui_request_to_speak_1e2c1da5,
              enabled: requested || channel.allows(Permission.requestToSpeak),
              onTap: () => unawaited(
                _runVoiceAction(
                  context,
                  () => session.requestToSpeak(
                    guild.ref,
                    requested: !requested,
                  ),
                ),
              ),
            )
          else
            _DrawerActionRow(
              icon: Icons.hearing_outlined,
              title: L10n.of(context).ui_move_to_audience_de051085,
              onTap: () => unawaited(
                _runVoiceAction(
                  context,
                  () => session.moveSelfToStageAudience(guild.ref),
                ),
              ),
            ),
        if (_canManageStage) ...[
          _DrawerActionRow(
            icon: Icons.edit_rounded,
            title: L10n.of(context).ui_edit_topic_93089e9e,
            enabled: !_stageLoading,
            onTap: () => unawaited(_editStage()),
          ),
          _DrawerActionRow(
            icon: Icons.stop_circle_outlined,
            title: L10n.of(context).ui_end_stage_2bd54b88,
            destructive: true,
            enabled: !_stageLoading,
            onTap: () => unawaited(_endStage()),
          ),
        ],
      ],
    );
  }

  Future<void> _loadStage() async {
    if (_stageLoading || channel.type != ChannelType.stage) return;
    setState(() => _stageLoading = true);
    try {
      final instance = await ref
          .read(mobileControllerProvider.notifier)
          .repository
          .stageInstance(channel.ref);
      if (mounted) setState(() => _stageInstance = instance);
    } on KaedeException catch (error) {
      if (error.status != 404 && mounted) {
        _showVoiceError(error, 'Could not load this Stage');
      }
      if (error.status == 404 && mounted) {
        setState(() => _stageInstance = null);
      }
    } finally {
      if (mounted) {
        setState(() {
          _stageLoading = false;
          _stageLoaded = true;
        });
      }
    }
  }

  Future<String?> _stageTopicDialog({
    required String title,
    String initial = '',
  }) async {
    final controller = TextEditingController(text: initial);
    final topic = await showDialog<String>(
      context: context,
      builder: (dialogContext) => AlertDialog(
        title: Text(title),
        content: TextField(
          controller: controller,
          autofocus: true,
          maxLength: 120,
          decoration: InputDecoration(
            labelText: L10n.of(context).ui_topic_68501b64,
            hintText: L10n.of(context).ui_what_is_this_stage_about_d623a541,
          ),
        ),
        actions: [
          ActionButton(
            kind: ActionButtonKind.text,
            onPressed: () => Navigator.pop(dialogContext),
            child: Text(L10n.of(context).ui_cancel_35afca3b),
          ),
          SaveButton(
            controllers: [controller],
            hasChanges: () =>
                controller.text.trim().isNotEmpty &&
                controller.text.trim() != initial.trim(),
            onPressed: () {
              final value = controller.text.trim();
              if (value.isNotEmpty) Navigator.pop(dialogContext, value);
            },
            child: Text(L10n.of(context).ui_save_4d2d5d68),
          ),
        ],
      ),
    );
    controller.dispose();
    return topic;
  }

  Future<({String topic, bool notify})?> _stageStartDialog() async {
    final controller = TextEditingController();
    var notify = false;
    final canNotify = channel.allows(Permission.mentionEveryone);
    final options = await showDialog<({String topic, bool notify})>(
      context: context,
      builder: (dialogContext) => StatefulBuilder(
        builder: (context, setDialogState) => AlertDialog(
          title: Text(L10n.of(context).ui_start_the_stage_3d1e5c4a),
          content: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              TextField(
                controller: controller,
                autofocus: true,
                maxLength: 120,
                decoration: InputDecoration(
                  labelText: L10n.of(context).ui_topic_68501b64,
                  hintText:
                      L10n.of(context).ui_what_is_this_stage_about_d623a541,
                ),
              ),
              if (canNotify)
                CheckboxListTile(
                  contentPadding: EdgeInsets.zero,
                  value: notify,
                  onChanged: (value) =>
                      setDialogState(() => notify = value ?? false),
                  title: Text(L10n.of(context).ui_notify_everyone_bb085da5),
                  subtitle: Text(L10n.of(context)
                      .ui_send_a_server_wide_stage_start_notification_47396c88),
                ),
            ],
          ),
          actions: [
            ActionButton(
              kind: ActionButtonKind.text,
              onPressed: () => Navigator.pop(dialogContext),
              child: Text(L10n.of(context).ui_cancel_35afca3b),
            ),
            ActionButton(
              onPressed: () {
                final topic = controller.text.trim();
                if (topic.isNotEmpty) {
                  Navigator.pop(dialogContext, (topic: topic, notify: notify));
                }
              },
              child: Text(L10n.of(context).ui_start_stage_1d128645),
            ),
          ],
        ),
      ),
    );
    controller.dispose();
    return options;
  }

  Future<void> _startStage() async {
    final options = await _stageStartDialog();
    if (options == null || !mounted) return;
    if (!canStartStageNow(channel, notify: options.notify)) {
      _showVoiceError(
        UserInputException('Stage permissions changed. Try again.'),
        'Could not start this Stage',
      );
      return;
    }
    setState(() => _stageLoading = true);
    try {
      final instance = await ref
          .read(mobileControllerProvider.notifier)
          .repository
          .createStageInstance(
            channel.ref,
            options.topic,
            sendStartNotification: options.notify,
          );
      if (mounted) setState(() => _stageInstance = instance);
    } on Object catch (error) {
      if (mounted) {
        _showVoiceError(error, 'Could not start this Stage');
      }
    } finally {
      if (mounted) setState(() => _stageLoading = false);
    }
  }

  void _onStageEvent(Map<String, Object?> event) {
    if (!mounted || channel.type != ChannelType.stage) return;
    final channelId = '${event['channel_id']}';
    final channelDomain = '${event['channel_domain']}';
    if (channelId != channel.ref.id.value ||
        channelDomain != channel.ref.domain.value) {
      return;
    }
    final eventType = '${event['event_type']}';
    if (eventType == 'STAGE_INSTANCE_DELETE') {
      setState(() {
        _stageInstance = null;
        _stageLoaded = true;
      });
      return;
    }
    try {
      final instance = StageInstance.fromJson(event);
      setState(() {
        _stageInstance = instance;
        _stageLoaded = true;
      });
      if (eventType == 'STAGE_INSTANCE_CREATE' &&
          event['notify_client'] == true) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(
              content: Text(L10n.of(context).ui_stage_started_value0_9fecc0d3(
                  (instance.topic).toString()))),
        );
      }
    } on Object {
      // The next REST refresh repairs malformed or newer additive projections.
    }
  }

  Future<void> _editStage() async {
    final current = _stageInstance;
    if (current == null) return;
    final topic = await _stageTopicDialog(
      title: L10n.of(context).ui_edit_stage_topic_b450a62c,
      initial: current.topic,
    );
    if (topic == null || topic == current.topic || !mounted) return;
    if (!_canManageStage || _stageInstance?.ref != current.ref) {
      _showVoiceError(
        UserInputException('Stage permissions changed. Try again.'),
        'Could not update the Stage topic',
      );
      return;
    }
    setState(() => _stageLoading = true);
    try {
      final instance = await ref
          .read(mobileControllerProvider.notifier)
          .repository
          .updateStageInstance(channel.ref, topic);
      if (mounted) setState(() => _stageInstance = instance);
    } on Object catch (error) {
      if (mounted) {
        _showVoiceError(error, 'Could not update the Stage topic');
      }
    } finally {
      if (mounted) setState(() => _stageLoading = false);
    }
  }

  Future<void> _endStage() async {
    final confirmed = await showDialog<bool>(
          context: context,
          builder: (dialogContext) => AlertDialog(
            title: Text(L10n.of(context).ui_end_stage_b7c63115),
            content: Text(L10n.of(context)
                .ui_the_live_stage_will_end_for_everyone_7d77ab3b),
            actions: [
              ActionButton(
                kind: ActionButtonKind.text,
                onPressed: () => Navigator.pop(dialogContext, false),
                child: Text(L10n.of(context).ui_cancel_35afca3b),
              ),
              ActionButton(
                onPressed: () => Navigator.pop(dialogContext, true),
                child: Text(L10n.of(context).ui_end_stage_2bd54b88),
              ),
            ],
          ),
        ) ??
        false;
    if (!confirmed || !mounted) return;
    final current = _stageInstance;
    if (!_canManageStage || current == null) {
      _showVoiceError(
        UserInputException('Stage permissions changed. Try again.'),
        'Could not end this Stage',
      );
      return;
    }
    setState(() => _stageLoading = true);
    try {
      await ref
          .read(mobileControllerProvider.notifier)
          .repository
          .deleteStageInstance(channel.ref);
      if (mounted) setState(() => _stageInstance = null);
    } on Object catch (error) {
      if (mounted) _showVoiceError(error, 'Could not end this Stage');
    } finally {
      if (mounted) setState(() => _stageLoading = false);
    }
  }

  void _showVoiceError(Object error, String summary) {
    ScaffoldMessenger.of(context).showSnackBar(
      SnackBar(content: Text(userFacingError(error, summary: summary))),
    );
  }

  String? _soundboardUnavailableReason(VoiceSession session) {
    final localParticipant =
        session.participants.whereType<LocalParticipant>().firstOrNull;
    final occupancy = localParticipant == null
        ? null
        : session.occupant(localParticipant.identity);
    return soundboardPlaybackUnavailableReason(
      connected: session.connected,
      canSpeak: session.canSpeak && occupancy?['can_speak'] != false,
      selfMuted: session.muted || occupancy?['self_mute'] == true,
      selfDeafened: session.deafened,
      serverMuted: occupancy?['server_mute'] == true,
      serverDeafened: occupancy?['server_deaf'] == true,
      suppressed: occupancy?['suppressed'] == true,
    );
  }

  Future<void> _showSoundboard(
    BuildContext context,
    WidgetRef ref,
    MobileState mobile,
    VoiceSession session,
  ) async {
    if (_soundboardUnavailableReason(session) != null) return;
    final repository = ref.read(mobileControllerProvider.notifier).repository;
    final canUseExternalSounds = channel.allows(Permission.useExternalSounds);
    await showModalBottomSheet<void>(
      context: context,
      isScrollControlled: true,
      showDragHandle: true,
      builder: (sheetContext) => _SoundboardPicker(
        groups: _loadSoundboardGroups(
          repository,
          mobile.guilds,
          channel.guildRef,
          canUseExternalSounds: canUseExternalSounds,
        ),
        onPlay: (sound) async {
          if (!channel.allows(Permission.speak) ||
              !channel.allows(Permission.useSoundboard) ||
              _soundboardUnavailableReason(session) != null ||
              !soundboardSourceAllowed(
                targetGuildRef: channel.guildRef,
                sourceGuildRef: sound.guildRef,
                canUseExternalSounds:
                    channel.allows(Permission.useExternalSounds),
              )) {
            return;
          }
          Navigator.pop(sheetContext);
          try {
            await repository.playSoundboardSound(
              channel.ref,
              sound.ref,
              sound.guildRef,
              soundVersion: sound.version,
            );
          } on Object catch (error) {
            if (!context.mounted) return;
            ScaffoldMessenger.of(context).showSnackBar(
              SnackBar(
                content: Text(userFacingError(
                  error,
                  summary:
                      L10n.of(context).ui_could_not_play_that_sound_cb8dc1ff,
                )),
              ),
            );
          }
        },
      ),
    );
  }

  Future<void> _showScreenShare(
    BuildContext context,
    VoiceSession session,
  ) async {
    var screen = session.mediaQuality.screen;
    var audio = session.mediaQuality.audio;
    var starting = false;
    await showModalBottomSheet<void>(
      context: context,
      isScrollControlled: true,
      useSafeArea: true,
      showDragHandle: true,
      builder: (sheetContext) => StatefulBuilder(
        builder: (context, setSheetState) => SingleChildScrollView(
          padding: EdgeInsets.fromLTRB(
            20,
            0,
            20,
            20 + MediaQuery.viewInsetsOf(context).bottom,
          ),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            mainAxisSize: MainAxisSize.min,
            children: [
              Row(
                children: [
                  Container(
                    width: 44,
                    height: 44,
                    decoration: BoxDecoration(
                      color: context.kaede.coralSoft,
                      borderRadius: BorderRadius.circular(14),
                    ),
                    child: Icon(
                      Icons.screen_share_rounded,
                      color: context.kaede.coralText,
                    ),
                  ),
                  const SizedBox(width: 12),
                  Expanded(
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Text(L10n.of(context).ui_share_your_screen_2fbd40bd,
                            style: Theme.of(context).textTheme.titleLarge),
                        Text(
                          L10n.of(context)
                              .ui_choose_quality_before_the_system_asks_what_to_29e0d348,
                          style: TextStyle(color: context.kaede.muted),
                        ),
                      ],
                    ),
                  ),
                ],
              ),
              const SizedBox(height: 22),
              Text(L10n.of(context).ui_video_quality_7fef5a25,
                  style: Theme.of(context).textTheme.labelSmall?.copyWith(
                        color: context.kaede.muted,
                        fontWeight: FontWeight.w800,
                        letterSpacing: 0.8,
                      )),
              const SizedBox(height: 8),
              GridView.count(
                crossAxisCount: 2,
                shrinkWrap: true,
                physics: const NeverScrollableScrollPhysics(),
                mainAxisSpacing: 8,
                crossAxisSpacing: 8,
                childAspectRatio: 2.35,
                children: [
                  for (final quality in ScreenShareQuality.values)
                    _qualityChoice(
                      context,
                      selected: quality == screen,
                      title: quality.profile.label,
                      subtitle: quality.profile.description,
                      onTap: () => setSheetState(() => screen = quality),
                    ),
                ],
              ),
              const SizedBox(height: 20),
              Text(L10n.of(context).ui_outgoing_audio_4b8c2905,
                  style: Theme.of(context).textTheme.labelSmall?.copyWith(
                        color: context.kaede.muted,
                        fontWeight: FontWeight.w800,
                        letterSpacing: 0.8,
                      )),
              const SizedBox(height: 8),
              Wrap(
                spacing: 7,
                runSpacing: 7,
                children: [
                  for (final quality in VoiceAudioQuality.values)
                    ChoiceChip(
                      selected: quality == audio,
                      onSelected: (_) => setSheetState(() => audio = quality),
                      label: Text(L10n.of(context)
                          .ui_value0_value1_kbps_278fa6b3(
                              (quality.label).toString(),
                              (quality.bitrate ~/ 1000).toString())),
                    ),
                ],
              ),
              const SizedBox(height: 8),
              Text(
                L10n.of(context)
                    .ui_bitrate_is_an_upper_target_opus_automatically_3a7120a2,
                style: TextStyle(fontSize: 12, color: context.kaede.muted),
              ),
              const SizedBox(height: 16),
              Container(
                padding: const EdgeInsets.all(13),
                decoration: BoxDecoration(
                  color: context.kaede.panel,
                  borderRadius: BorderRadius.circular(12),
                ),
                child: Row(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Icon(Icons.shield_outlined,
                        size: 20, color: context.kaede.muted),
                    const SizedBox(width: 9),
                    Expanded(
                      child: Text(
                        L10n.of(context)
                            .ui_android_and_ios_always_use_a_protected_system_4a3f370f,
                        style: TextStyle(
                          fontSize: 12,
                          color: context.kaede.textSoft,
                        ),
                      ),
                    ),
                  ],
                ),
              ),
              const SizedBox(height: 18),
              ActionButton(
                onPressed: starting
                    ? null
                    : () async {
                        setSheetState(() => starting = true);
                        try {
                          await session.startScreenShare(
                            session.mediaQuality.copyWith(
                              screen: screen,
                              audio: audio,
                            ),
                          );
                          final chooserWasPresented = !kIsWeb &&
                              defaultTargetPlatform == TargetPlatform.iOS;
                          if (sheetContext.mounted &&
                              (session.screen || chooserWasPresented)) {
                            Navigator.pop(sheetContext);
                          }
                        } on Object catch (error) {
                          if (sheetContext.mounted) {
                            ScaffoldMessenger.of(sheetContext).showSnackBar(
                              SnackBar(
                                content: Text(userFacingError(
                                  error,
                                  summary: L10n.of(sheetContext)
                                      .ui_could_not_start_screen_sharing_a459a6a5,
                                )),
                              ),
                            );
                          }
                        } finally {
                          if (sheetContext.mounted) {
                            setSheetState(() => starting = false);
                          }
                        }
                      },
                icon: const Icon(Icons.screen_share_rounded),
                label: Text(starting
                    ? L10n.of(context).ui_starting_73727cef
                    : L10n.of(context).ui_choose_what_to_share_66a4c034),
              ),
            ],
          ),
        ),
      ),
    );
  }

  Widget _qualityChoice(
    BuildContext context, {
    required bool selected,
    required String title,
    required String subtitle,
    required VoidCallback onTap,
  }) =>
      Material(
        color: selected ? context.kaede.coralSoft : context.kaede.raised,
        shape: RoundedRectangleBorder(
          side: BorderSide(
            color: selected ? context.kaede.coral : context.kaede.border,
          ),
          borderRadius: BorderRadius.circular(12),
        ),
        clipBehavior: Clip.antiAlias,
        child: InkWell(
          onTap: onTap,
          child: Padding(
            padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 9),
            child: Row(
              children: [
                Expanded(
                  child: Column(
                    mainAxisAlignment: MainAxisAlignment.center,
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Text(title,
                          maxLines: 1,
                          overflow: TextOverflow.ellipsis,
                          style: const TextStyle(fontWeight: FontWeight.w700)),
                      Text(subtitle,
                          maxLines: 1,
                          overflow: TextOverflow.ellipsis,
                          style: TextStyle(
                              fontSize: 11, color: context.kaede.muted)),
                    ],
                  ),
                ),
                if (selected)
                  Icon(Icons.check_circle_rounded,
                      size: 18, color: context.kaede.coralText),
              ],
            ),
          ),
        ),
      );

  Widget _speakerInvitation(
    VoiceSession session,
    EntityRef guild,
    String invitation,
  ) {
    Future<void> respond(bool accept) async {
      if (_respondingToInvitation) return;
      setState(() => _respondingToInvitation = true);
      try {
        await _runVoiceAction(
          context,
          () => session.respondToStageInvitation(guild, invitation,
              accept: accept),
        );
      } finally {
        if (mounted) setState(() => _respondingToInvitation = false);
      }
    }

    final strings = L10n.of(context);
    return Card(
      child: Padding(
        padding: const EdgeInsets.all(12),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            Semantics(
                liveRegion: true,
                child: Text(strings.stage_speaker_invitation)),
            const SizedBox(height: 8),
            Wrap(
              alignment: WrapAlignment.center,
              spacing: 8,
              children: [
                FilledButton(
                  onPressed:
                      _respondingToInvitation ? null : () => respond(true),
                  child: Text(strings.ui_accept_50b26149),
                ),
                OutlinedButton(
                  onPressed:
                      _respondingToInvitation ? null : () => respond(false),
                  child: Text(strings.ui_decline_58eaef39),
                ),
              ],
            ),
          ],
        ),
      ),
    );
  }

  Future<void> _runVoiceAction(
    BuildContext context,
    Future<void> Function() operation,
  ) async {
    try {
      await operation();
    } on Object catch (error) {
      if (!context.mounted) return;
      ScaffoldMessenger.of(context).showSnackBar(SnackBar(
        content: Text(userFacingError(
          error,
          summary:
              L10n.of(context).ui_could_not_complete_the_voice_action_eafa3403,
        )),
      ));
    }
  }
}

final class _VoiceDockHeaderDelegate extends SliverPersistentHeaderDelegate {
  const _VoiceDockHeaderDelegate({
    required this.height,
    required this.background,
    required this.child,
  });

  final double height;
  final Color background;
  final Widget child;

  @override
  double get minExtent => height;

  @override
  double get maxExtent => height;

  @override
  Widget build(
    BuildContext context,
    double shrinkOffset,
    bool overlapsContent,
  ) =>
      ColoredBox(
        color: background,
        child: SizedBox(height: height, child: child),
      );

  @override
  bool shouldRebuild(covariant _VoiceDockHeaderDelegate oldDelegate) => true;
}

final class _TopBarIconButton extends StatelessWidget {
  const _TopBarIconButton({
    required this.icon,
    required this.tooltip,
    required this.onPressed,
    this.busy = false,
  });

  final IconData icon;
  final String tooltip;
  final VoidCallback? onPressed;
  final bool busy;

  @override
  Widget build(BuildContext context) {
    final palette = VoiceUiPalette.of(context);
    final enabled = onPressed != null && !busy;
    return Tooltip(
      message: tooltip,
      child: Material(
        color: Colors.transparent,
        borderRadius: BorderRadius.circular(12),
        clipBehavior: Clip.antiAlias,
        child: InkWell(
          onTap: enabled ? onPressed : null,
          child: SizedBox.square(
            dimension: 40,
            child: Center(
              child: busy
                  ? SizedBox.square(
                      dimension: 18,
                      child: CircularProgressIndicator(
                        strokeWidth: 2,
                        color: palette.textMuted,
                      ),
                    )
                  : Icon(
                      icon,
                      size: 22,
                      color: enabled ? palette.text : palette.textMuted,
                    ),
            ),
          ),
        ),
      ),
    );
  }
}

final class _DockControlButton extends StatelessWidget {
  const _DockControlButton({
    required this.icon,
    required this.tooltip,
    required this.onPressed,
    this.highlighted = false,
    this.accentHighlight = false,
    this.destructive = false,
  });

  final IconData icon;
  final String tooltip;
  final VoidCallback? onPressed;
  final bool highlighted;
  final bool accentHighlight;
  final bool destructive;

  @override
  Widget build(BuildContext context) {
    final palette = VoiceUiPalette.of(context);
    final enabled = onPressed != null;
    final Color background;
    final Color foreground;
    if (destructive) {
      background = palette.hangUpRed;
      foreground = Colors.white;
    } else if (!enabled) {
      background = Colors.transparent;
      foreground = palette.textMuted.withValues(alpha: 0.42);
    } else if (accentHighlight) {
      background = palette.joinGreen;
      foreground = Colors.white;
    } else if (highlighted) {
      background = palette.activePillBg;
      foreground = palette.activePillFg;
    } else {
      background = Colors.transparent;
      foreground = palette.text;
    }

    return Tooltip(
      message: tooltip,
      child: Material(
        color: background,
        borderRadius: BorderRadius.circular(16),
        clipBehavior: Clip.antiAlias,
        child: InkWell(
          onTap: onPressed,
          child: SizedBox.square(
            dimension: 48,
            child: Icon(icon, size: 24, color: foreground),
          ),
        ),
      ),
    );
  }
}

final class _DrawerSectionLabel extends StatelessWidget {
  const _DrawerSectionLabel(this.title);

  final String title;

  @override
  Widget build(BuildContext context) {
    final palette = VoiceUiPalette.of(context);
    return Padding(
      padding: const EdgeInsets.only(left: 4, bottom: 8),
      child: Text(
        title,
        style: TextStyle(
          color: palette.textMuted,
          fontSize: 13.5,
          fontWeight: FontWeight.w600,
        ),
      ),
    );
  }
}

final class _DrawerActionRow extends StatelessWidget {
  const _DrawerActionRow({
    required this.icon,
    required this.title,
    required this.onTap,
    this.subtitle,
    this.trailing,
    this.destructive = false,
    this.enabled = true,
  });

  final IconData icon;
  final String title;
  final String? subtitle;
  final Widget? trailing;
  final VoidCallback onTap;
  final bool destructive;
  final bool enabled;

  @override
  Widget build(BuildContext context) {
    final palette = VoiceUiPalette.of(context);
    final color = !enabled
        ? palette.textMuted.withValues(alpha: 0.48)
        : destructive
            ? palette.hangUpRed
            : palette.text;
    return InkWell(
      onTap: enabled ? onTap : null,
      child: Padding(
        padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 14),
        child: Row(
          children: [
            Icon(icon, size: 22, color: color),
            const SizedBox(width: 16),
            Expanded(
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Text(
                    title,
                    maxLines: 1,
                    overflow: TextOverflow.ellipsis,
                    style: TextStyle(
                      color: color,
                      fontSize: 15,
                      fontWeight: FontWeight.w600,
                    ),
                  ),
                  if (subtitle case final note? when note.isNotEmpty) ...[
                    const SizedBox(height: 2),
                    Text(
                      note,
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis,
                      style: TextStyle(
                        color: palette.textMuted,
                        fontSize: 12.5,
                      ),
                    ),
                  ],
                ],
              ),
            ),
            if (trailing case final widget?) ...[
              const SizedBox(width: 8),
              widget,
            ],
          ],
        ),
      ),
    );
  }
}

final class _DrawerSwitchRow extends StatelessWidget {
  const _DrawerSwitchRow({
    required this.icon,
    required this.title,
    required this.value,
    required this.onChanged,
    this.subtitle,
  });

  final IconData icon;
  final String title;
  final String? subtitle;
  final bool value;
  final ValueChanged<bool> onChanged;

  @override
  Widget build(BuildContext context) {
    final palette = VoiceUiPalette.of(context);
    return InkWell(
      onTap: () => onChanged(!value),
      child: Padding(
        padding: const EdgeInsets.fromLTRB(16, 10, 10, 10),
        child: Row(
          children: [
            Icon(icon, size: 22, color: palette.text),
            const SizedBox(width: 16),
            Expanded(
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Text(
                    title,
                    style: TextStyle(
                      color: palette.text,
                      fontSize: 15,
                      fontWeight: FontWeight.w600,
                    ),
                  ),
                  if (subtitle case final note?) ...[
                    const SizedBox(height: 2),
                    Text(
                      note,
                      style: TextStyle(
                        color: palette.textMuted,
                        fontSize: 12.5,
                      ),
                    ),
                  ],
                ],
              ),
            ),
            const SizedBox(width: 8),
            Switch(
              value: value,
              onChanged: onChanged,
            ),
          ],
        ),
      ),
    );
  }
}

final class _AddPeoplePromptRow extends StatelessWidget {
  const _AddPeoplePromptRow({required this.onTap});

  final VoidCallback onTap;

  @override
  Widget build(BuildContext context) {
    final palette = VoiceUiPalette.of(context);
    return Padding(
      padding: const EdgeInsets.fromLTRB(16, 4, 16, 10),
      child: Material(
        color: Colors.transparent,
        borderRadius: BorderRadius.circular(14),
        clipBehavior: Clip.antiAlias,
        child: InkWell(
          onTap: onTap,
          child: Padding(
            padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 10),
            child: Row(
              children: [
                Icon(
                  Icons.person_add_alt_1_rounded,
                  size: 24,
                  color: palette.text,
                ),
                const SizedBox(width: 14),
                Expanded(
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Text(
                        'Add people to Voice Chat',
                        style: TextStyle(
                          color: palette.text,
                          fontSize: 15,
                          fontWeight: FontWeight.w600,
                        ),
                      ),
                      const SizedBox(height: 2),
                      Text(
                        'Let others know you are here!',
                        style: TextStyle(
                          color: palette.textMuted,
                          fontSize: 12.5,
                        ),
                      ),
                    ],
                  ),
                ),
                Icon(
                  Icons.chevron_right_rounded,
                  color: palette.textMuted,
                  size: 22,
                ),
              ],
            ),
          ),
        ),
      ),
    );
  }
}

final class _VoiceInputModePill extends StatelessWidget {
  const _VoiceInputModePill({
    required this.pushToTalk,
    required this.onToggle,
  });

  final bool pushToTalk;
  final Future<void> Function() onToggle;

  @override
  Widget build(BuildContext context) {
    final palette = VoiceUiPalette.of(context);
    final foreground = pushToTalk ? context.kaede.coralText : palette.text;
    final iconColor = pushToTalk ? context.kaede.coralText : palette.textMuted;
    final label = pushToTalk
        ? L10n.of(context).ui_push_to_talk_40dec4c0
        : L10n.of(context).ui_voice_activity_88bfed22;
    final tooltip = pushToTalk
        ? 'Switch to ${L10n.of(context).ui_voice_activity_88bfed22}'
        : 'Switch to ${L10n.of(context).ui_push_to_talk_40dec4c0}';

    return Padding(
      padding: EdgeInsets.fromLTRB(14, 2, 14, pushToTalk ? 8 : 10),
      child: Center(
        child: AsyncAction(
          onAction: onToggle,
          builder: (context, run, busy) => Tooltip(
            message: tooltip,
            child: Material(
              color: pushToTalk ? context.kaede.coralSoft : palette.dock,
              shape: RoundedRectangleBorder(
                borderRadius: BorderRadius.circular(999),
                side: BorderSide(
                  color: pushToTalk
                      ? palette.accent.withValues(alpha: 0.48)
                      : palette.dockBorder,
                ),
              ),
              clipBehavior: Clip.antiAlias,
              child: InkWell(
                onTap: run,
                child: Padding(
                  padding: const EdgeInsets.symmetric(
                    horizontal: 14,
                    vertical: 8,
                  ),
                  child: Row(
                    mainAxisSize: MainAxisSize.min,
                    children: [
                      if (busy)
                        SizedBox.square(
                          dimension: 15,
                          child: CircularProgressIndicator(
                            strokeWidth: 2,
                            color: foreground,
                          ),
                        )
                      else
                        Icon(
                          pushToTalk
                              ? Icons.touch_app_rounded
                              : Icons.graphic_eq_rounded,
                          size: 16,
                          color: iconColor,
                        ),
                      const SizedBox(width: 7),
                      Text(
                        label,
                        style: TextStyle(
                          color: foreground,
                          fontSize: 13,
                          fontWeight:
                              pushToTalk ? FontWeight.w700 : FontWeight.w600,
                        ),
                      ),
                      const SizedBox(width: 6),
                      Icon(
                        Icons.swap_horiz_rounded,
                        size: 15,
                        color: iconColor,
                      ),
                    ],
                  ),
                ),
              ),
            ),
          ),
        ),
      ),
    );
  }
}

final class _PushToTalkBar extends StatelessWidget {
  const _PushToTalkBar({
    required this.session,
    required this.onRunAction,
  });

  final VoiceSession session;
  final Future<void> Function(Future<void> Function() operation) onRunAction;

  @override
  Widget build(BuildContext context) {
    final palette = VoiceUiPalette.of(context);
    final canTransmit = session.canSpeak && !session.muted;
    final transmitting = canTransmit && session.pushHeld;
    final background = !canTransmit
        ? palette.dock
        : transmitting
            ? palette.joinGreen
            : context.kaede.coralSoft;
    final borderColor = !canTransmit
        ? palette.dockBorder
        : transmitting
            ? palette.joinGreen
            : palette.accent.withValues(alpha: 0.52);
    final foreground = !canTransmit
        ? palette.textMuted
        : transmitting
            ? Colors.white
            : context.kaede.coralText;
    final label = !session.canSpeak
        ? 'Speaking unavailable'
        : session.muted
            ? 'Unmute to use Push to Talk'
            : transmitting
                ? L10n.of(context).ui_transmitting_release_to_stop_a7501aad
                : L10n.of(context).ui_hold_to_talk_957f6511;

    final button = AnimatedContainer(
      duration: const Duration(milliseconds: 110),
      height: 50,
      decoration: BoxDecoration(
        color: background,
        borderRadius: BorderRadius.circular(18),
        border: Border.all(color: borderColor),
        boxShadow: transmitting
            ? [
                BoxShadow(
                  color: palette.joinGreen.withValues(alpha: 0.32),
                  blurRadius: 14,
                ),
              ]
            : null,
      ),
      child: Center(
        child: Padding(
          padding: const EdgeInsets.symmetric(horizontal: 16),
          child: Row(
            mainAxisSize: MainAxisSize.min,
            children: [
              Icon(
                !canTransmit
                    ? Icons.mic_off_rounded
                    : transmitting
                        ? Icons.mic_rounded
                        : Icons.touch_app_rounded,
                size: 20,
                color: foreground,
              ),
              const SizedBox(width: 9),
              Flexible(
                child: Text(
                  label,
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                  style: TextStyle(
                    color: foreground,
                    fontWeight: FontWeight.w700,
                    fontSize: 14.5,
                  ),
                ),
              ),
            ],
          ),
        ),
      ),
    );

    return Padding(
      padding: const EdgeInsets.fromLTRB(14, 0, 14, 10),
      child: SizedBox(
        width: double.infinity,
        child: Semantics(
          button: true,
          enabled: canTransmit,
          label: label,
          child: canTransmit
              ? Listener(
                  onPointerDown: (_) {
                    unawaited(HapticFeedback.selectionClick());
                    unawaited(onRunAction(() => session.setPushHeld(true)));
                  },
                  onPointerUp: (_) =>
                      unawaited(onRunAction(() => session.setPushHeld(false))),
                  onPointerCancel: (_) =>
                      unawaited(onRunAction(() => session.setPushHeld(false))),
                  child: button,
                )
              : button,
        ),
      ),
    );
  }
}

final class _NoActiveVideosState extends StatelessWidget {
  const _NoActiveVideosState({required this.onShowAll});

  final VoidCallback onShowAll;

  @override
  Widget build(BuildContext context) {
    final palette = VoiceUiPalette.of(context);
    return Center(
      child: Padding(
        padding: const EdgeInsets.all(28),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            Icon(
              Icons.videocam_off_outlined,
              size: 44,
              color: palette.textMuted,
            ),
            const SizedBox(height: 12),
            Text(
              'No one is sharing video right now',
              textAlign: TextAlign.center,
              style: TextStyle(
                color: palette.text,
                fontSize: 16,
                fontWeight: FontWeight.w600,
              ),
            ),
            const SizedBox(height: 14),
            OutlinedButton(
              onPressed: onShowAll,
              child: const Text('Show all participants'),
            ),
          ],
        ),
      ),
    );
  }
}

final class _UnjoinedStageBody extends ConsumerWidget {
  const _UnjoinedStageBody({
    required this.channel,
    required this.mobile,
    required this.canConnect,
    required this.stageUnstarted,
    required this.canManageStage,
    required this.stageLoading,
    required this.onStartStage,
  });

  final KaedeChannel channel;
  final MobileState mobile;
  final bool canConnect;
  final bool stageUnstarted;
  final bool canManageStage;
  final bool stageLoading;
  final Future<void> Function() onStartStage;

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final palette = VoiceUiPalette.of(context);
    final guildRef = channel.guildRef;
    final roster = guildRef == null
        ? const AsyncData<List<ChannelVoiceMember>>(<ChannelVoiceMember>[])
        : ref.watch(
            channelVoiceRosterProvider((guild: guildRef, channel: channel.ref)),
          );
    final occupants = roster.asData?.value ?? const <ChannelVoiceMember>[];
    if (!canConnect) {
      return Center(
        child: Padding(
          padding: const EdgeInsets.all(32),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              Icon(Icons.lock_outline_rounded,
                  color: palette.textMuted, size: 52),
              const SizedBox(height: 14),
              Text(
                L10n.of(context).ui_voice_unavailable_d810746f,
                style: Theme.of(context)
                    .textTheme
                    .headlineSmall
                    ?.copyWith(color: palette.text),
              ),
              const SizedBox(height: 8),
              Text(
                L10n.of(context)
                    .ui_a_guild_role_or_channel_permission_is_prevent_3514b22a,
                textAlign: TextAlign.center,
                style: TextStyle(color: palette.textMuted),
              ),
            ],
          ),
        ),
      );
    }
    if (stageUnstarted) {
      return Center(
        child: Padding(
          padding: const EdgeInsets.all(32),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              Icon(Icons.record_voice_over_outlined,
                  color: palette.textMuted, size: 52),
              const SizedBox(height: 14),
              Text(
                L10n.of(context).ui_this_stage_hasn_t_started_yet_4fb4ee3f,
                textAlign: TextAlign.center,
                style: TextStyle(
                  color: palette.text,
                  fontSize: 16.5,
                  fontWeight: FontWeight.w600,
                ),
              ),
              if (canManageStage) ...[
                const SizedBox(height: 16),
                ActionButton(
                  onPressed: stageLoading ? null : onStartStage,
                  icon: const Icon(Icons.mic_rounded),
                  label: Text(L10n.of(context).ui_start_stage_1d128645),
                ),
              ],
            ],
          ),
        ),
      );
    }
    if (occupants.isNotEmpty && guildRef != null) {
      final members = <EntityRef, GuildMember>{
        for (final member
            in mobile.guildMembers[guildRef] ?? const <GuildMember>[])
          member.user.ref: member,
      };
      return Center(
        child: SingleChildScrollView(
          padding: const EdgeInsets.all(24),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              Wrap(
                alignment: WrapAlignment.center,
                spacing: 16,
                runSpacing: 16,
                children: [
                  for (final occupant in occupants)
                    _buildOccupantCard(
                      context,
                      palette,
                      occupant,
                      members[occupant.ref],
                    ),
                ],
              ),
              const SizedBox(height: 18),
              Text(
                '${occupants.length} ${occupants.length == 1 ? 'person' : 'people'} in voice',
                style: TextStyle(
                  color: palette.textMuted,
                  fontSize: 13.5,
                  fontWeight: FontWeight.w500,
                ),
              ),
            ],
          ),
        ),
      );
    }
    return Center(
      child: Padding(
        padding: const EdgeInsets.all(32),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            Text(
              "No one's here yet!",
              textAlign: TextAlign.center,
              style: TextStyle(
                color: palette.text,
                fontSize: 17,
                fontWeight: FontWeight.w600,
              ),
            ),
            const SizedBox(height: 8),
            Text(
              'When you are ready to talk, just hop in.',
              textAlign: TextAlign.center,
              style: TextStyle(
                color: palette.textMuted,
                fontSize: 14,
              ),
            ),
          ],
        ),
      ),
    );
  }

  Widget _buildOccupantCard(
    BuildContext context,
    VoiceUiPalette palette,
    ChannelVoiceMember occupant,
    GuildMember? member,
  ) {
    final isSelf = mobile.user?.ref == occupant.ref;
    final user = isSelf
        ? mobile.user
        : mobile.userProfiles[occupant.ref] ?? member?.user ?? occupant.user;
    final name = member?.nickname ??
        occupant.nickname ??
        user?.name ??
        occupant.ref.wire.split('@').first;
    return SizedBox(
      width: 82,
      child: Column(
        mainAxisSize: MainAxisSize.min,
        children: [
          if (user != null)
            UserAvatar(user: user, radius: 28)
          else
            CircleAvatar(
              radius: 28,
              backgroundColor: context.kaede.coralSoft,
              child: Text(
                name.isEmpty ? '?' : name.characters.first.toUpperCase(),
                style:
                    const TextStyle(fontSize: 22, fontWeight: FontWeight.w700),
              ),
            ),
          const SizedBox(height: 8),
          Text(
            name,
            maxLines: 1,
            overflow: TextOverflow.ellipsis,
            textAlign: TextAlign.center,
            style: TextStyle(
              color: palette.text,
              fontSize: 13,
              fontWeight: FontWeight.w600,
            ),
          ),
        ],
      ),
    );
  }
}

final class VoiceRoomMedia extends StatelessWidget {
  const VoiceRoomMedia({
    required this.participants,
    required this.tileBuilder,
    this.onWatchedScreensChanged,
    this.stageSession,
    this.singleHero = false,
    super.key,
  });

  final List<Participant> participants;
  final Widget Function(Participant, TrackSource) tileBuilder;
  final ValueChanged<List<Participant>>? onWatchedScreensChanged;
  final VoiceSession? stageSession;
  final bool singleHero;

  @override
  Widget build(BuildContext context) {
    // Codec variants of the same screen count as a single share, even while
    // the receiver is still waiting for its first subscribed video track.
    final sharing = participants
        .where((participant) => participant.videoTrackPublications.any(
            (publication) =>
                publication.source == TrackSource.screenShareVideo &&
                !publication.muted))
        .toList();
    final stage = stageSession;
    final people = stage == null
        ? _peopleView(participants)
        : _StageParticipantRoster(
            participants: participants,
            session: stage,
            tileBuilder: (participant) =>
                tileBuilder(participant, TrackSource.camera),
          );
    if (sharing.isEmpty) return people;
    final l10n = L10n.of(context);
    return DefaultTabController(
      length: 2,
      child: Column(children: [
        TabBar(
          isScrollable: true,
          tabAlignment: TabAlignment.center,
          tabs: [
            Tab(text: l10n.voice_shared_screens_count(sharing.length)),
            Tab(text: l10n.ui_people_8390060e),
          ],
        ),
        Expanded(
          child: TabBarView(
            physics: const NeverScrollableScrollPhysics(),
            children: [
              _SharedScreenGrid(
                participants: sharing,
                tileBuilder: (participant) =>
                    tileBuilder(participant, TrackSource.screenShareVideo),
                onWatchedScreensChanged: onWatchedScreensChanged,
              ),
              people,
            ],
          ),
        ),
      ]),
    );
  }

  Widget _peopleView(List<Participant> items) {
    if (singleHero && items.length == 1) {
      return LayoutBuilder(
        builder: (context, constraints) {
          final maxCardHeight = math.max(
            80.0,
            math.min(
              constraints.maxHeight - 24,
              math.min(constraints.maxHeight * 0.74, 460.0),
            ),
          );
          final maxCardWidth = math.max(
            80.0,
            math.min(constraints.maxWidth - 28, 460.0),
          );
          return Center(
            child: Padding(
              padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 12),
              child: ConstrainedBox(
                constraints: BoxConstraints(
                  maxWidth: maxCardWidth,
                  maxHeight: maxCardHeight,
                ),
                child: AspectRatio(
                  aspectRatio: 0.92,
                  child: tileBuilder(items.first, TrackSource.camera),
                ),
              ),
            ),
          );
        },
      );
    }
    if (items.length == 2) {
      return LayoutBuilder(
        builder: (context, constraints) {
          const padding = 14.0;
          const spacing = 12.0;
          final availableWidth = math.max(
            0.0,
            constraints.maxWidth - padding * 2,
          );
          final availableHeight =
              math.max(0.0, constraints.maxHeight - padding * 2);
          final sideBySide = constraints.maxWidth > constraints.maxHeight;
          if (!sideBySide && (availableHeight - spacing) / 2 >= 110) {
            return Padding(
              padding: const EdgeInsets.all(padding),
              child: Column(
                children: [
                  Expanded(child: tileBuilder(items[0], TrackSource.camera)),
                  const SizedBox(height: spacing),
                  Expanded(child: tileBuilder(items[1], TrackSource.camera)),
                ],
              ),
            );
          }
          if (sideBySide &&
              (availableWidth - spacing) / 2 >= 140 &&
              availableHeight >= 110) {
            return Padding(
              padding: const EdgeInsets.all(padding),
              child: Row(
                children: [
                  Expanded(child: tileBuilder(items[0], TrackSource.camera)),
                  const SizedBox(width: spacing),
                  Expanded(child: tileBuilder(items[1], TrackSource.camera)),
                ],
              ),
            );
          }
          return _PeopleParticipantGrid(
            items: items,
            tileBuilder: tileBuilder,
          );
        },
      );
    }
    return _PeopleParticipantGrid(
      items: items,
      tileBuilder: tileBuilder,
    );
  }
}

int _hiddenGridItemsBelow({
  required int itemCount,
  required BoxConstraints constraints,
  required SliverGridDelegateWithMaxCrossAxisExtent delegate,
  required EdgeInsets padding,
  required double scrollOffset,
  required double viewportExtent,
}) {
  if (itemCount <= 0 || viewportExtent <= 0) return 0;
  final crossAxisExtent = math.max(
    0.0,
    constraints.maxWidth - padding.horizontal,
  );
  if (crossAxisExtent <= 0) return 0;
  final crossAxisCount = math.max(
    1,
    (crossAxisExtent /
            (delegate.maxCrossAxisExtent + delegate.crossAxisSpacing))
        .ceil(),
  );
  final usableCross = math.max(
    0.0,
    crossAxisExtent - delegate.crossAxisSpacing * (crossAxisCount - 1),
  );
  final tileWidth = usableCross / crossAxisCount;
  final tileHeight = tileWidth / delegate.childAspectRatio;
  final rowStride = tileHeight + delegate.mainAxisSpacing;
  if (tileHeight <= 0 || rowStride <= 0) return 0;
  final threshold = math.min(24.0, tileHeight * 0.5);
  final visibleEnd = scrollOffset + viewportExtent;
  final lastVisibleRow =
      ((visibleEnd - padding.top - threshold) / rowStride).floor();
  final visibleCount = math.min(
    itemCount,
    math.max(0, (lastVisibleRow + 1) * crossAxisCount),
  );
  return math.max(0, itemCount - visibleCount);
}

final class _ScrollableGridIndicator extends StatefulWidget {
  const _ScrollableGridIndicator({
    required this.builder,
    this.belowLabelBuilder,
  });

  final Widget Function(BuildContext context, ScrollController controller)
      builder;
  final String Function(
    double offset,
    double viewportExtent,
    BoxConstraints constraints,
  )? belowLabelBuilder;

  @override
  State<_ScrollableGridIndicator> createState() =>
      _ScrollableGridIndicatorState();
}

final class _ScrollableGridIndicatorState
    extends State<_ScrollableGridIndicator> {
  final ScrollController _controller = ScrollController();
  var _syncScheduled = false;
  var _hasMoreAbove = false;
  var _hasMoreBelow = false;
  var _offset = 0.0;
  var _viewport = 0.0;
  var _maxExtent = 0.0;

  @override
  void initState() {
    super.initState();
    _controller.addListener(_scheduleSync);
    _scheduleSync();
  }

  @override
  void didUpdateWidget(covariant _ScrollableGridIndicator oldWidget) {
    super.didUpdateWidget(oldWidget);
    _scheduleSync();
  }

  @override
  void dispose() {
    _controller
      ..removeListener(_scheduleSync)
      ..dispose();
    super.dispose();
  }

  void _scheduleSync() {
    if (_syncScheduled || !mounted) return;
    _syncScheduled = true;
    WidgetsBinding.instance.addPostFrameCallback((_) {
      _syncScheduled = false;
      if (!mounted || !_controller.hasClients) return;
      final position = _controller.position;
      if (!position.hasContentDimensions || !position.hasViewportDimension) {
        return;
      }
      final offset = position.pixels;
      final viewport = position.viewportDimension;
      final maxExtent = position.maxScrollExtent;
      final hasMoreAbove = offset > 16;
      final hasMoreBelow = maxExtent - offset > 16;
      if (hasMoreAbove == _hasMoreAbove &&
          hasMoreBelow == _hasMoreBelow &&
          (offset - _offset).abs() < 4 &&
          (viewport - _viewport).abs() < 1 &&
          (maxExtent - _maxExtent).abs() < 1) {
        return;
      }
      setState(() {
        _hasMoreAbove = hasMoreAbove;
        _hasMoreBelow = hasMoreBelow;
        _offset = offset;
        _viewport = viewport;
        _maxExtent = maxExtent;
      });
    });
  }

  void _scrollDown() {
    if (!_controller.hasClients) return;
    final position = _controller.position;
    final target = math.min(
      position.maxScrollExtent,
      position.pixels + math.max(120.0, position.viewportDimension * 0.75),
    );
    unawaited(
      _controller.animateTo(
        target,
        duration: const Duration(milliseconds: 260),
        curve: Curves.easeOutCubic,
      ),
    );
  }

  @override
  Widget build(BuildContext context) {
    final palette = VoiceUiPalette.of(context);
    return LayoutBuilder(
      builder: (context, constraints) {
        final belowLabel = widget.belowLabelBuilder?.call(
              _offset,
              _viewport > 0 ? _viewport : constraints.maxHeight,
              constraints,
            ) ??
            'More below';
        return NotificationListener<ScrollMetricsNotification>(
          onNotification: (_) {
            _scheduleSync();
            return false;
          },
          child: Stack(
            children: [
              widget.builder(context, _controller),
              if (_hasMoreAbove)
                Positioned(
                  top: 0,
                  left: 0,
                  right: 0,
                  height: 24,
                  child: IgnorePointer(
                    child: DecoratedBox(
                      decoration: BoxDecoration(
                        gradient: LinearGradient(
                          begin: Alignment.topCenter,
                          end: Alignment.bottomCenter,
                          colors: [
                            palette.canvas.withValues(alpha: 0.78),
                            palette.canvas.withValues(alpha: 0),
                          ],
                        ),
                      ),
                    ),
                  ),
                ),
              Positioned(
                bottom: 0,
                left: 0,
                right: 0,
                height: 52,
                child: IgnorePointer(
                  child: AnimatedOpacity(
                    duration: const Duration(milliseconds: 160),
                    opacity: _hasMoreBelow ? 1 : 0,
                    child: DecoratedBox(
                      decoration: BoxDecoration(
                        gradient: LinearGradient(
                          begin: Alignment.bottomCenter,
                          end: Alignment.topCenter,
                          colors: [
                            palette.canvas.withValues(alpha: 0.92),
                            palette.canvas.withValues(alpha: 0),
                          ],
                        ),
                      ),
                    ),
                  ),
                ),
              ),
              Positioned(
                bottom: 10,
                left: 0,
                right: 0,
                child: Center(
                  child: IgnorePointer(
                    ignoring: !_hasMoreBelow,
                    child: AnimatedOpacity(
                      duration: const Duration(milliseconds: 160),
                      opacity: _hasMoreBelow ? 1 : 0,
                      child: Material(
                        key: const ValueKey('voice-scroll-more-indicator'),
                        color: palette.dock.withValues(alpha: 0.95),
                        shape: StadiumBorder(
                          side: BorderSide(color: palette.dockBorder),
                        ),
                        elevation: 2,
                        shadowColor: Colors.black.withValues(alpha: 0.3),
                        clipBehavior: Clip.antiAlias,
                        child: InkWell(
                          onTap: _scrollDown,
                          child: Padding(
                            padding: const EdgeInsets.symmetric(
                              horizontal: 14,
                              vertical: 8,
                            ),
                            child: Row(
                              mainAxisSize: MainAxisSize.min,
                              children: [
                                Text(
                                  belowLabel,
                                  style: TextStyle(
                                    color: palette.text,
                                    fontSize: 12.5,
                                    fontWeight: FontWeight.w600,
                                  ),
                                ),
                                const SizedBox(width: 4),
                                Icon(
                                  Icons.keyboard_arrow_down_rounded,
                                  size: 18,
                                  color: palette.text,
                                ),
                              ],
                            ),
                          ),
                        ),
                      ),
                    ),
                  ),
                ),
              ),
            ],
          ),
        );
      },
    );
  }
}

final class _PeopleParticipantGrid extends StatelessWidget {
  const _PeopleParticipantGrid({
    required this.items,
    required this.tileBuilder,
  });

  static const _padding = EdgeInsets.all(14);
  static const _twoDelegate = SliverGridDelegateWithMaxCrossAxisExtent(
    maxCrossAxisExtent: 440,
    childAspectRatio: 1.18,
    crossAxisSpacing: 12,
    mainAxisSpacing: 12,
  );
  static const _multiDelegate = SliverGridDelegateWithMaxCrossAxisExtent(
    maxCrossAxisExtent: 260,
    childAspectRatio: 0.88,
    crossAxisSpacing: 12,
    mainAxisSpacing: 12,
  );

  final List<Participant> items;
  final Widget Function(Participant, TrackSource) tileBuilder;

  @override
  Widget build(BuildContext context) {
    final delegate = items.length <= 2 ? _twoDelegate : _multiDelegate;
    return _ScrollableGridIndicator(
      belowLabelBuilder: (offset, viewport, constraints) {
        final hidden = _hiddenGridItemsBelow(
          itemCount: items.length,
          constraints: constraints,
          delegate: delegate,
          padding: _padding,
          scrollOffset: offset,
          viewportExtent: viewport,
        );
        if (hidden <= 0) return 'More below';
        return hidden == 1 ? '1 more below' : '$hidden more below';
      },
      builder: (context, controller) => GridView.builder(
        key: const PageStorageKey(TrackSource.camera),
        controller: controller,
        padding: _padding,
        gridDelegate: delegate,
        itemCount: items.length,
        itemBuilder: (context, index) =>
            tileBuilder(items[index], TrackSource.camera),
      ),
    );
  }
}

final class _SharedScreenGrid extends StatefulWidget {
  const _SharedScreenGrid({
    required this.participants,
    required this.tileBuilder,
    required this.onWatchedScreensChanged,
  });

  final List<Participant> participants;
  final Widget Function(Participant) tileBuilder;
  final ValueChanged<List<Participant>>? onWatchedScreensChanged;

  @override
  State<_SharedScreenGrid> createState() => _SharedScreenGridState();
}

final class _SharedScreenGridState extends State<_SharedScreenGrid> {
  static const _padding = EdgeInsets.all(14);
  static const _delegate = SliverGridDelegateWithMaxCrossAxisExtent(
    maxCrossAxisExtent: 440,
    childAspectRatio: 16 / 10,
    crossAxisSpacing: 12,
    mainAxisSpacing: 12,
  );
  List<Participant> _visible = const [];

  @override
  void dispose() {
    // The tab view removes this page when the user switches to People.
    widget.onWatchedScreensChanged?.call(const []);
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final grid = SliverGrid.builder(
      gridDelegate: _delegate,
      itemCount: widget.participants.length,
      itemBuilder: (context, index) =>
          widget.tileBuilder(widget.participants[index]),
    );
    return _ScrollableGridIndicator(
      belowLabelBuilder: (offset, viewport, constraints) {
        final hidden = _hiddenGridItemsBelow(
          itemCount: widget.participants.length,
          constraints: constraints,
          delegate: _delegate,
          padding: _padding,
          scrollOffset: offset,
          viewportExtent: viewport,
        );
        if (hidden <= 0) return 'More screens below';
        return hidden == 1 ? '1 more screen' : '$hidden more screens';
      },
      builder: (context, controller) => CustomScrollView(
        key: const PageStorageKey(TrackSource.screenShareVideo),
        controller: controller,
        slivers: [
          SliverPadding(
            padding: _padding,
            sliver: SliverLayoutBuilder(builder: (context, constraints) {
              // Only painted rows count. Flutter also builds offscreen tiles.
              final layout = _delegate.getLayout(constraints);
              final start = constraints.scrollOffset;
              final end = start + constraints.remainingPaintExtent;
              // Exclude the previous row if only its trailing gap is visible.
              final first = layout.getMinChildIndexForScrollOffset(
                  start + _delegate.mainAxisSpacing);
              final last = end > start
                  ? layout.getMaxChildIndexForScrollOffset(end)
                  : -1;
              final visible = widget.participants
                  .skip(first)
                  .take(math.max(0, last - first + 1))
                  .toList();
              if (!listEquals(_visible, visible)) {
                _visible = visible;
                WidgetsBinding.instance.addPostFrameCallback((_) {
                  if (mounted && identical(_visible, visible)) {
                    widget.onWatchedScreensChanged?.call(visible);
                  }
                });
              }
              return grid;
            }),
          ),
        ],
      ),
    );
  }
}

final class _StageParticipantRoster extends StatelessWidget {
  const _StageParticipantRoster({
    required this.participants,
    required this.session,
    required this.tileBuilder,
  });

  final List<Participant> participants;
  final VoiceSession session;
  final Widget Function(Participant) tileBuilder;

  @override
  Widget build(BuildContext context) {
    final speakers = <Participant>[];
    final requesting = <Participant>[];
    final audience = <Participant>[];
    for (final participant in participants) {
      final state = session.occupant(participant.identity);
      final suppressed = state?['suppressed'] != false;
      if (!suppressed) {
        speakers.add(participant);
      } else if (state?['request_to_speak_timestamp'] != null) {
        requesting.add(participant);
      } else {
        audience.add(participant);
      }
    }
    return ListView(
      padding: const EdgeInsets.all(14),
      children: [
        _group(context, 'Speakers', speakers),
        _group(context, 'Requested to speak', requesting),
        _group(context, 'Audience', audience),
        if (participants.isEmpty)
          Padding(
            padding: const EdgeInsets.symmetric(vertical: 48),
            child: Center(
              child: Text(
                L10n.of(context)
                    .ui_stage_participants_will_appear_here_as_they_j_aad90d2e,
                style: TextStyle(color: context.kaede.muted),
              ),
            ),
          ),
      ],
    );
  }

  Widget _group(
    BuildContext context,
    String title,
    List<Participant> items,
  ) {
    if (items.isEmpty) return const SizedBox.shrink();
    return Padding(
      padding: const EdgeInsets.only(bottom: 16),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Text(
            L10n.of(context).ui_value0_value1_c34e3562(
                (title).toString(), (items.length).toString()),
            style: Theme.of(context).textTheme.labelLarge?.copyWith(
                  color: context.kaede.muted,
                ),
          ),
          const SizedBox(height: 8),
          GridView.builder(
            shrinkWrap: true,
            physics: const NeverScrollableScrollPhysics(),
            gridDelegate: const SliverGridDelegateWithMaxCrossAxisExtent(
              maxCrossAxisExtent: 260,
              childAspectRatio: 0.92,
              crossAxisSpacing: 12,
              mainAxisSpacing: 12,
            ),
            itemCount: items.length,
            itemBuilder: (context, index) => tileBuilder(items[index]),
          ),
        ],
      ),
    );
  }
}

final class _ParticipantTile extends StatefulWidget {
  const _ParticipantTile({
    required this.participant,
    required this.source,
    required this.knownName,
    required this.knownUser,
    required this.showLocalCamera,
    required this.session,
    required this.channel,
    required this.actorRef,
    required this.targetMember,
    this.guild,
  });

  final Participant participant;
  final TrackSource source;
  final String? knownName;
  final KaedeUser? knownUser;
  final bool showLocalCamera;
  final VoiceSession session;
  final KaedeGuild? guild;
  final EntityRef? actorRef;
  final GuildMember? targetMember;
  final KaedeChannel channel;

  @override
  State<_ParticipantTile> createState() => _ParticipantTileState();
}

final class _ParticipantTileState extends State<_ParticipantTile> {
  @override
  void initState() {
    super.initState();
    widget.participant.addListener(_changed);
  }

  @override
  void didUpdateWidget(covariant _ParticipantTile oldWidget) {
    oldWidget.participant.removeListener(_changed);
    widget.participant.addListener(_changed);
    super.didUpdateWidget(oldWidget);
  }

  @override
  void dispose() {
    widget.participant.removeListener(_changed);
    super.dispose();
  }

  void _changed() {
    if (mounted) setState(() {});
  }

  @override
  Widget build(BuildContext context) {
    final palette = VoiceUiPalette.of(context);
    final publication = widget.participant.videoTrackPublications
        .where((publication) =>
            publication.source == widget.source &&
            !publication.muted &&
            publication.track != null)
        .firstOrNull;
    final isLocal = widget.participant is LocalParticipant;
    final hideSelfPreview = isLocal &&
        widget.source == TrackSource.camera &&
        !widget.showLocalCamera;
    final track = hideSelfPreview ? null : publication?.track;
    final identity = widget.participant.identity;
    final name = voiceParticipantLabel(
      liveName: widget.participant.name,
      identity: identity,
      knownName: widget.knownName,
    );
    final screenShare = widget.source == TrackSource.screenShareVideo;
    final occupancy = widget.session.occupant(identity);
    final isMuted = isLocal
        ? widget.session.muted
        : occupancy?['self_mute'] == true || occupancy?['server_mute'] == true;
    final isDeafened = isLocal
        ? widget.session.deafened
        : occupancy?['self_deaf'] == true || occupancy?['server_deaf'] == true;
    final speaking = widget.participant.isSpeaking;
    final hasVideo = track is VideoTrack;

    Widget waitingForScreen(BuildContext context) => Center(
          child: Padding(
            padding: const EdgeInsets.symmetric(horizontal: 16),
            child: Text(
              L10n.of(context).voice_screen_waiting,
              textAlign: TextAlign.center,
              style: TextStyle(color: palette.textMuted),
            ),
          ),
        );

    return GestureDetector(
      onTap: widget.participant is RemoteParticipant
          ? () => unawaited(_showParticipantControls(context, identity, name))
          : null,
      onDoubleTap: hasVideo ? () => unawaited(_openFullScreen(context)) : null,
      child: AnimatedContainer(
        duration: const Duration(milliseconds: 120),
        clipBehavior: Clip.antiAlias,
        decoration: BoxDecoration(
          color: palette.tile,
          borderRadius: BorderRadius.circular(20),
          border: Border.all(
            color: speaking ? palette.speaking : palette.tileBorder,
            width: speaking ? 2.5 : 1,
          ),
          boxShadow: speaking
              ? [
                  BoxShadow(
                    color: palette.speaking.withValues(alpha: 0.22),
                    blurRadius: 12,
                  ),
                ]
              : null,
        ),
        child: LayoutBuilder(
          builder: (context, constraints) {
            final avatarRadius =
                (math.min(constraints.maxWidth, constraints.maxHeight) * 0.16)
                    .clamp(24.0, 46.0);
            final pillMargin = constraints.maxHeight < 170 ? 8.0 : 12.0;
            return Stack(
              fit: StackFit.expand,
              children: [
                if (hasVideo)
                  VideoTrackRenderer(
                    track,
                    onFirstFrameRendered: screenShare
                        ? null
                        : () => DebugLog.instance.record(DebugEvent.voiceCamera,
                            step:
                                isLocal ? 'previewRendered' : 'remoteRendered'),
                    placeholderBuilder: screenShare ? waitingForScreen : null,
                  )
                else if (screenShare)
                  waitingForScreen(context)
                else
                  Center(
                    child: widget.knownUser != null
                        ? UserAvatar(
                            user: widget.knownUser!,
                            radius: avatarRadius,
                          )
                        : CircleAvatar(
                            radius: avatarRadius,
                            backgroundColor: context.kaede.coralDark,
                            child: Text(
                              name.isEmpty
                                  ? '?'
                                  : name.characters.first.toUpperCase(),
                              style: TextStyle(
                                fontSize: avatarRadius * 0.78,
                                fontWeight: FontWeight.w800,
                                color: context.kaede.coralText,
                              ),
                            ),
                          ),
                  ),
                if (hasVideo)
                  Positioned(
                    top: 8,
                    right: 8,
                    child: Tooltip(
                      message: 'Full screen',
                      child: Material(
                        color: palette.namePillBg,
                        shape: const CircleBorder(),
                        clipBehavior: Clip.antiAlias,
                        child: InkWell(
                          key: ValueKey(
                            'voice-fullscreen-${widget.source.name}-$identity',
                          ),
                          onTap: () => unawaited(_openFullScreen(context)),
                          child: const SizedBox.square(
                            dimension: 40,
                            child: Icon(
                              Icons.fullscreen_rounded,
                              color: Colors.white,
                              size: 22,
                            ),
                          ),
                        ),
                      ),
                    ),
                  ),
                Align(
                  alignment: hasVideo || screenShare
                      ? Alignment.bottomLeft
                      : Alignment.bottomCenter,
                  child: Container(
                    margin: EdgeInsets.all(pillMargin),
                    padding:
                        const EdgeInsets.symmetric(horizontal: 12, vertical: 6),
                    decoration: BoxDecoration(
                      color: palette.namePillBg,
                      borderRadius: BorderRadius.circular(12),
                    ),
                    child: Row(
                      mainAxisSize: MainAxisSize.min,
                      children: [
                        if (screenShare) ...[
                          const Icon(Icons.screen_share_outlined,
                              color: Colors.white, size: 15),
                          const SizedBox(width: 6),
                        ],
                        if (isDeafened) ...[
                          const Icon(Icons.headset_off_rounded,
                              color: Colors.white70, size: 15),
                          const SizedBox(width: 5),
                        ] else if (isMuted) ...[
                          const Icon(Icons.mic_off_rounded,
                              color: Colors.white70, size: 15),
                          const SizedBox(width: 5),
                        ],
                        Flexible(
                          child: Text(
                            screenShare
                                ? L10n.of(context).voice_shared_screen(name)
                                : name,
                            maxLines: 1,
                            overflow: TextOverflow.ellipsis,
                            style: const TextStyle(
                              color: Colors.white,
                              fontSize: 13.5,
                              fontWeight: FontWeight.w600,
                            ),
                          ),
                        ),
                        if (widget.participant is RemoteParticipant) ...[
                          const SizedBox(width: 6),
                          const Icon(Icons.more_horiz_rounded,
                              color: Colors.white70, size: 17),
                        ],
                      ],
                    ),
                  ),
                ),
              ],
            );
          },
        ),
      ),
    );
  }

  Future<void> _openFullScreen(BuildContext context) async {
    await Navigator.of(context).push<void>(
      PageRouteBuilder<void>(
        opaque: true,
        transitionDuration: const Duration(milliseconds: 180),
        reverseTransitionDuration: const Duration(milliseconds: 150),
        pageBuilder: (routeContext, _, __) => _FullScreenVoiceVideo(
          participant: widget.participant,
          source: widget.source,
          knownName: widget.knownName,
          showLocalCamera: widget.showLocalCamera,
          session: widget.session,
        ),
        transitionsBuilder: (_, animation, __, child) => FadeTransition(
          opacity: animation,
          child: child,
        ),
      ),
    );
  }

  Future<void> _runVolumeChange(String identity, double value,
      {bool stream = false}) async {
    try {
      await widget.session
          .setParticipantVolume(identity, value, stream: stream);
    } on Object {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(const SnackBar(
            content: Text('Could not change volume. Try again.')));
      }
    }
  }

  Future<void> _showParticipantControls(
    BuildContext context,
    String identity,
    String name,
  ) async {
    final guild = widget.guild;
    EntityRef? user;
    try {
      user = EntityRef.parse(identity);
    } on FormatException {
      // LiveKit identities should always be canonical entity references. Keep
      // volume usable if an older peer supplied a legacy identity, but do not
      // expose moderation actions for an ambiguous target.
    }
    final occupancy = widget.session.occupant(identity);
    final canModerate = user != null && _canModerateTarget(user);
    var volume = widget.session.participantVolume(identity);
    var streamVolume = widget.session.streamVolume(identity);
    final hasStream = widget.participant.audioTrackPublications
            .any((p) => p.source == TrackSource.screenShareAudio) ||
        widget.source == TrackSource.screenShareVideo;
    if (!context.mounted) return;
    await showModalBottomSheet<void>(
      context: context,
      showDragHandle: true,
      isScrollControlled: true,
      constraints:
          BoxConstraints(maxHeight: MediaQuery.sizeOf(context).height * .85),
      builder: (sheetContext) => SingleChildScrollView(
          child: StatefulBuilder(
        builder: (context, setModalState) => SafeArea(
          child: Padding(
            padding: const EdgeInsets.fromLTRB(20, 4, 20, 20),
            child: Column(
              mainAxisSize: MainAxisSize.min,
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Row(children: [
                  if (widget.knownUser != null)
                    UserAvatar(user: widget.knownUser!, radius: 24)
                  else
                    CircleAvatar(
                        radius: 24,
                        child: Text(name.isEmpty
                            ? '?'
                            : name.characters.first.toUpperCase())),
                  const SizedBox(width: 12),
                  Expanded(
                      child: Column(
                          crossAxisAlignment: CrossAxisAlignment.start,
                          children: [
                        Text(name,
                            style: Theme.of(context)
                                .textTheme
                                .titleMedium
                                ?.copyWith(fontWeight: FontWeight.bold)),
                        const SizedBox(height: 4),
                        Text('Only changes what you hear',
                            style: Theme.of(context).textTheme.bodySmall)
                      ]))
                ]),
                const SizedBox(height: 24),
                Row(children: [
                  const Icon(Icons.mic_none_outlined, size: 20),
                  const SizedBox(width: 8),
                  const Expanded(child: Text('User volume')),
                  Text('${(volume * 100).round()}%',
                      style: Theme.of(context).textTheme.labelLarge)
                ]),
                Slider(
                  value: volume,
                  onChanged: (value) {
                    setModalState(() => volume = value);
                    unawaited(_runVolumeChange(identity, value));
                  },
                ),
                if (hasStream) ...[
                  const SizedBox(height: 12),
                  Row(children: [
                    const Icon(Icons.screen_share_outlined, size: 20),
                    const SizedBox(width: 8),
                    const Expanded(child: Text('Stream volume')),
                    Text('${(streamVolume * 100).round()}%',
                        style: Theme.of(context).textTheme.labelLarge)
                  ]),
                  Slider(
                    value: streamVolume,
                    semanticFormatterCallback: (value) =>
                        'Stream volume ${(value * 100).round()}%',
                    onChanged: (value) {
                      setModalState(() => streamVolume = value);
                      unawaited(
                        _runVolumeChange(identity, value, stream: true),
                      );
                    },
                  ),
                ],
                if (guild != null && user != null && canModerate) ...[
                  const Divider(),
                  if (canManageStageChannel(widget.channel))
                    ListTile(
                      leading: Icon(occupancy?['suppressed'] != false
                          ? Icons.record_voice_over_outlined
                          : Icons.hearing_outlined),
                      enabled: occupancy?['stage_invitation_id'] == null,
                      title: Text(switch (occupancy) {
                        {'suppressed': false} =>
                          L10n.of(context).ui_move_to_audience_de051085,
                        {'stage_invitation_id': String _} =>
                          L10n.of(context).stage_invited,
                        {'request_to_speak_timestamp': String _} =>
                          L10n.of(context).stage_approve_request,
                        _ => L10n.of(context).ui_invite_to_speak_1cee4bdb,
                      }),
                      onTap: () => unawaited(_moderate(
                        sheetContext,
                        () => widget.session.setStageParticipantSuppressed(
                          guild.ref,
                          user!,
                          occupancy?['suppressed'] == false,
                        ),
                        authorized: () =>
                            _canModerateTarget(user!) &&
                            canManageStageChannel(widget.channel),
                      )),
                    ),
                  if (voiceChannelAllows(
                      widget.channel, Permission.muteMembers))
                    ListTile(
                      leading: const Icon(Icons.mic_off_rounded),
                      title: Text(occupancy?['server_mute'] == true
                          ? L10n.of(context).ui_remove_server_mute_a9a2d0ad
                          : L10n.of(context).ui_server_mute_5de99007),
                      onTap: () => unawaited(_moderate(
                        sheetContext,
                        () => widget.session.setServerMute(
                          guild.ref,
                          user!,
                          occupancy?['server_mute'] != true,
                        ),
                        authorized: () =>
                            _canModerateTarget(user!) &&
                            voiceChannelAllows(
                                widget.channel, Permission.muteMembers),
                      )),
                    ),
                  if (canServerDeafenInChannel(widget.channel))
                    ListTile(
                      leading: const Icon(Icons.headset_off_rounded),
                      title: Text(occupancy?['server_deaf'] == true
                          ? L10n.of(context).ui_remove_server_deafen_37df1a67
                          : L10n.of(context).ui_server_deafen_5b9a5cf9),
                      onTap: () => unawaited(_moderate(
                        sheetContext,
                        () => widget.session.setServerDeaf(
                          guild.ref,
                          user!,
                          occupancy?['server_deaf'] != true,
                        ),
                        authorized: () =>
                            _canModerateTarget(user!) &&
                            canServerDeafenInChannel(widget.channel),
                      )),
                    ),
                  if (voiceChannelAllows(
                      widget.channel, Permission.moveMembers)) ...[
                    for (final target
                        in voiceMoveDestinationChannels(guild, widget.channel))
                      ListTile(
                        leading: const Icon(Icons.drive_file_move_rounded),
                        title: Text(L10n.of(context).ui_move_to_value0_5addb086(
                            (target.name ?? 'voice').toString())),
                        onTap: () => unawaited(_moderate(
                          sheetContext,
                          () => widget.session.moveParticipant(
                            guild.ref,
                            user!,
                            target.ref,
                          ),
                          authorized: () =>
                              _canModerateTarget(user!) &&
                              voiceChannelAllows(
                                  widget.channel, Permission.moveMembers) &&
                              voiceChannelAllows(
                                  target, Permission.moveMembers),
                        )),
                      ),
                    ListTile(
                      leading: Icon(Icons.call_end_rounded,
                          color: Theme.of(context).colorScheme.error),
                      title: Text(
                          L10n.of(context).ui_disconnect_from_voice_a6e0e11f,
                          style: TextStyle(
                              color: Theme.of(context).colorScheme.error)),
                      onTap: () => unawaited(_moderate(
                        sheetContext,
                        () => widget.session
                            .disconnectParticipant(guild.ref, user!),
                        authorized: () =>
                            _canModerateTarget(user!) &&
                            voiceChannelAllows(
                                widget.channel, Permission.moveMembers),
                      )),
                    ),
                  ],
                ],
              ],
            ),
          ),
        ),
      )),
    );
  }

  Future<void> _moderate(
    BuildContext context,
    Future<void> Function() operation, {
    required bool Function() authorized,
  }) async {
    if (!authorized()) return;
    Navigator.of(context).pop();
    try {
      await operation();
    } on Object catch (error) {
      if (!mounted) return;
      ScaffoldMessenger.of(this.context).showSnackBar(
        SnackBar(
          content: Text(userFacingError(
            error,
            summary: L10n.current.ui_could_not_update_the_voice_state_3f129c64,
          )),
        ),
      );
    }
  }

  bool _canModerateTarget(EntityRef user) {
    final guild = widget.guild;
    final target = widget.targetMember;
    return guild != null &&
        target?.user.ref == user &&
        guildActorCanManageMember(
          guild: guild,
          actorRef: widget.actorRef,
          actorHighestRole: guildActorHighestRole(guild),
          target: target!,
        );
  }
}

final class _FullScreenVoiceVideo extends StatefulWidget {
  const _FullScreenVoiceVideo({
    required this.participant,
    required this.source,
    required this.knownName,
    required this.showLocalCamera,
    required this.session,
  });

  final Participant participant;
  final TrackSource source;
  final String? knownName;
  final bool showLocalCamera;
  final VoiceSession session;

  @override
  State<_FullScreenVoiceVideo> createState() => _FullScreenVoiceVideoState();
}

final class _FullScreenVoiceVideoState extends State<_FullScreenVoiceVideo> {
  var _showControls = true;
  var _closing = false;

  @override
  void initState() {
    super.initState();
    widget.participant.addListener(_onChanged);
    widget.session.addListener(_onSessionChanged);
  }

  @override
  void didUpdateWidget(covariant _FullScreenVoiceVideo oldWidget) {
    if (oldWidget.participant != widget.participant) {
      oldWidget.participant.removeListener(_onChanged);
      widget.participant.addListener(_onChanged);
    }
    if (oldWidget.session != widget.session) {
      oldWidget.session.removeListener(_onSessionChanged);
      widget.session.addListener(_onSessionChanged);
    }
    super.didUpdateWidget(oldWidget);
  }

  @override
  void dispose() {
    widget.participant.removeListener(_onChanged);
    widget.session.removeListener(_onSessionChanged);
    super.dispose();
  }

  void _onChanged() {
    if (mounted) setState(() {});
  }

  void _onSessionChanged() {
    if (!mounted) return;
    if (!widget.session.joined && !_closing) {
      _closing = true;
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (mounted) Navigator.of(context).maybePop();
      });
      return;
    }
    setState(() {});
  }

  void _close() {
    if (_closing) return;
    _closing = true;
    Navigator.of(context).pop();
  }

  Future<void> _flipCamera() async {
    try {
      await widget.session.flipCamera();
    } on Object catch (error) {
      if (!mounted) return;
      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(
          content: Text(
            userFacingError(
              error,
              summary: 'Could not switch cameras. Try again.',
            ),
          ),
        ),
      );
    }
  }

  @override
  Widget build(BuildContext context) {
    final publication = widget.participant.videoTrackPublications
        .where((publication) =>
            publication.source == widget.source &&
            !publication.muted &&
            publication.track != null)
        .firstOrNull;
    final isLocal = widget.participant is LocalParticipant;
    final screenShare = widget.source == TrackSource.screenShareVideo;
    final hideSelfPreview = isLocal &&
        widget.source == TrackSource.camera &&
        !widget.showLocalCamera;
    final track = hideSelfPreview ? null : publication?.track;
    final hasVideo = track is VideoTrack;
    final identity = widget.participant.identity;
    final name = voiceParticipantLabel(
      liveName: widget.participant.name,
      identity: identity,
      knownName: widget.knownName,
    );
    final occupancy = widget.session.occupant(identity);
    final isMuted = isLocal
        ? widget.session.muted
        : occupancy?['self_mute'] == true || occupancy?['server_mute'] == true;
    final isDeafened = isLocal
        ? widget.session.deafened
        : occupancy?['self_deaf'] == true || occupancy?['server_deaf'] == true;
    final label =
        screenShare ? L10n.of(context).voice_shared_screen(name) : name;

    return Scaffold(
      backgroundColor: Colors.black,
      body: GestureDetector(
        behavior: HitTestBehavior.opaque,
        onTap: () => setState(() => _showControls = !_showControls),
        child: Stack(
          fit: StackFit.expand,
          children: [
            if (hasVideo)
              InteractiveViewer(
                minScale: 1,
                maxScale: 4,
                child: Center(
                  child: VideoTrackRenderer(
                    track,
                    fit: VideoViewFit.contain,
                  ),
                ),
              )
            else
              Center(
                child: Padding(
                  padding: const EdgeInsets.symmetric(horizontal: 24),
                  child: Column(
                    mainAxisSize: MainAxisSize.min,
                    children: [
                      Icon(
                        screenShare
                            ? Icons.stop_screen_share_outlined
                            : Icons.videocam_off_outlined,
                        color: Colors.white70,
                        size: 40,
                      ),
                      const SizedBox(height: 12),
                      Text(
                        screenShare
                            ? 'Screen share ended'
                            : 'Camera turned off',
                        textAlign: TextAlign.center,
                        style: const TextStyle(
                          color: Colors.white,
                          fontSize: 16,
                          fontWeight: FontWeight.w600,
                        ),
                      ),
                      const SizedBox(height: 16),
                      FilledButton.tonalIcon(
                        onPressed: _close,
                        icon: const Icon(Icons.fullscreen_exit_rounded),
                        label: const Text('Exit full screen'),
                      ),
                    ],
                  ),
                ),
              ),
            Positioned(
              top: 0,
              left: 0,
              right: 0,
              child: IgnorePointer(
                ignoring: !_showControls && hasVideo,
                child: AnimatedOpacity(
                  duration: const Duration(milliseconds: 160),
                  opacity: _showControls || !hasVideo ? 1 : 0,
                  child: DecoratedBox(
                    decoration: const BoxDecoration(
                      gradient: LinearGradient(
                        begin: Alignment.topCenter,
                        end: Alignment.bottomCenter,
                        colors: [
                          Color(0xB8000000),
                          Color(0x00000000),
                        ],
                      ),
                    ),
                    child: SafeArea(
                      bottom: false,
                      child: Padding(
                        padding: const EdgeInsets.fromLTRB(12, 8, 12, 16),
                        child: Row(
                          children: [
                            Expanded(
                              child: Container(
                                padding: const EdgeInsets.symmetric(
                                  horizontal: 12,
                                  vertical: 8,
                                ),
                                decoration: BoxDecoration(
                                  color: const Color(0x99121216),
                                  borderRadius: BorderRadius.circular(14),
                                ),
                                child: Row(
                                  mainAxisSize: MainAxisSize.min,
                                  children: [
                                    if (screenShare) ...[
                                      const Icon(
                                        Icons.screen_share_outlined,
                                        color: Colors.white,
                                        size: 16,
                                      ),
                                      const SizedBox(width: 6),
                                    ],
                                    if (isDeafened) ...[
                                      const Icon(
                                        Icons.headset_off_rounded,
                                        color: Colors.white70,
                                        size: 16,
                                      ),
                                      const SizedBox(width: 6),
                                    ] else if (isMuted) ...[
                                      const Icon(
                                        Icons.mic_off_rounded,
                                        color: Colors.white70,
                                        size: 16,
                                      ),
                                      const SizedBox(width: 6),
                                    ],
                                    Flexible(
                                      child: Text(
                                        label,
                                        maxLines: 1,
                                        overflow: TextOverflow.ellipsis,
                                        style: const TextStyle(
                                          color: Colors.white,
                                          fontSize: 14.5,
                                          fontWeight: FontWeight.w600,
                                        ),
                                      ),
                                    ),
                                  ],
                                ),
                              ),
                            ),
                            if (isLocal &&
                                widget.source == TrackSource.camera &&
                                hasVideo) ...[
                              const SizedBox(width: 8),
                              Tooltip(
                                message: widget.session.cameraPosition ==
                                        CameraPosition.front
                                    ? 'Switch to back camera'
                                    : 'Switch to front camera',
                                child: Material(
                                  color: const Color(0x99121216),
                                  shape: const CircleBorder(),
                                  clipBehavior: Clip.antiAlias,
                                  child: InkWell(
                                    onTap: widget.session.cameraSwitching
                                        ? null
                                        : () => unawaited(_flipCamera()),
                                    child: SizedBox.square(
                                      dimension: 44,
                                      child: widget.session.cameraSwitching
                                          ? const Padding(
                                              padding: EdgeInsets.all(12),
                                              child: CircularProgressIndicator(
                                                strokeWidth: 2,
                                                color: Colors.white,
                                              ),
                                            )
                                          : const Icon(
                                              Icons.flip_camera_ios_rounded,
                                              color: Colors.white,
                                              size: 22,
                                            ),
                                    ),
                                  ),
                                ),
                              ),
                            ],
                            const SizedBox(width: 8),
                            Tooltip(
                              message: 'Exit full screen',
                              child: Material(
                                color: const Color(0x99121216),
                                shape: const CircleBorder(),
                                clipBehavior: Clip.antiAlias,
                                child: InkWell(
                                  key: const ValueKey(
                                    'voice-fullscreen-exit',
                                  ),
                                  onTap: _close,
                                  child: const SizedBox.square(
                                    dimension: 44,
                                    child: Icon(
                                      Icons.fullscreen_exit_rounded,
                                      color: Colors.white,
                                      size: 24,
                                    ),
                                  ),
                                ),
                              ),
                            ),
                          ],
                        ),
                      ),
                    ),
                  ),
                ),
              ),
            ),
          ],
        ),
      ),
    );
  }
}

final class _SoundboardPicker extends StatelessWidget {
  const _SoundboardPicker({required this.groups, required this.onPlay});

  final Future<List<_SoundboardGroup>> groups;
  final Future<void> Function(SoundboardSound sound) onPlay;

  @override
  Widget build(BuildContext context) => SafeArea(
        child: SizedBox(
          height: MediaQuery.sizeOf(context).height * .68,
          child: FutureBuilder<List<_SoundboardGroup>>(
            future: groups,
            builder: (context, snapshot) {
              if (!snapshot.hasData && !snapshot.hasError) {
                return const Center(child: CircularProgressIndicator());
              }
              if (snapshot.hasError) {
                return const _VoiceNotice(
                  icon: Icons.error_outline_rounded,
                  text: 'Available sounds could not be loaded.',
                );
              }
              final available = snapshot.data ?? const <_SoundboardGroup>[];
              if (available.isEmpty) {
                return Center(
                  child: Text(L10n.of(context)
                      .ui_no_soundboard_sounds_are_available_45e14a9e),
                );
              }
              return ListView(
                padding: const EdgeInsets.fromLTRB(12, 0, 12, 20),
                children: [
                  Padding(
                    padding: const EdgeInsets.fromLTRB(8, 0, 8, 10),
                    child: Text(
                      L10n.of(context).ui_soundboard_5a91f77c,
                      style: Theme.of(context).textTheme.headlineSmall,
                    ),
                  ),
                  for (final group in available) ...[
                    Padding(
                      padding: const EdgeInsets.fromLTRB(8, 14, 8, 4),
                      child: Text(
                        group.label,
                        style: TextStyle(
                          color: context.kaede.muted,
                          fontSize: 12,
                          fontWeight: FontWeight.w800,
                        ),
                      ),
                    ),
                    for (final sound in group.sounds)
                      ListTile(
                        key: ValueKey(
                            'voice-sound-${group.key}-${sound.ref.wire}'),
                        leading: CircleAvatar(
                          child: Text(sound.emojiName?.trim().isNotEmpty == true
                              ? sound.emojiName!
                              : '♫'),
                        ),
                        title: Text(sound.name),
                        onTap: sound.available
                            ? () => unawaited(onPlay(sound))
                            : null,
                      ),
                  ],
                ],
              );
            },
          ),
        ),
      );
}

final class _VoiceTakeoverNotice extends StatelessWidget {
  const _VoiceTakeoverNotice({
    required this.activeClient,
    required this.moving,
    required this.onMove,
    required this.onCancel,
  });

  final String activeClient;
  final bool moving;
  final Future<void> Function() onMove;
  final Future<void> Function() onCancel;

  @override
  Widget build(BuildContext context) => Container(
        width: double.infinity,
        margin: const EdgeInsets.fromLTRB(16, 4, 16, 8),
        padding: const EdgeInsets.all(14),
        decoration: BoxDecoration(
          color: context.kaede.raised,
          border: Border.all(color: context.kaede.coralText),
          borderRadius: BorderRadius.circular(16),
        ),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Text(
                L10n.of(context).ui_voice_is_active_on_value0_0e7eda95(
                    (activeClient).toString()),
                style: const TextStyle(fontWeight: FontWeight.w800)),
            const SizedBox(height: 4),
            Text(
              L10n.of(context)
                  .ui_moving_voice_here_will_disconnect_that_device_f30aa710,
              style: TextStyle(color: context.kaede.textSoft),
            ),
            const SizedBox(height: 10),
            Wrap(
              spacing: 8,
              runSpacing: 4,
              children: [
                ActionButton(
                  onPressed: moving ? null : onMove,
                  child: Text(moving
                      ? L10n.of(context).ui_moving_voice_c3ab6c0f
                      : L10n.of(context).ui_move_voice_here_0c2d2f54),
                ),
                ActionButton(
                  kind: ActionButtonKind.text,
                  onPressed: moving ? null : onCancel,
                  child: Text(L10n.of(context).ui_keep_it_there_3cd7dd37),
                ),
              ],
            ),
          ],
        ),
      );
}

final class _VoiceNotice extends StatelessWidget {
  const _VoiceNotice({required this.icon, required this.text});

  final IconData icon;
  final String text;

  @override
  Widget build(BuildContext context) => Container(
        width: double.infinity,
        margin: const EdgeInsets.symmetric(horizontal: 16, vertical: 6),
        padding: const EdgeInsets.all(12),
        decoration: BoxDecoration(
          color: Theme.of(context).colorScheme.errorContainer,
          borderRadius: BorderRadius.circular(14),
        ),
        child: Row(
          children: [
            Icon(icon),
            const SizedBox(width: 10),
            Expanded(child: Text(text)),
          ],
        ),
      );
}

extension _FirstOrNull<T> on Iterable<T> {
  T? get firstOrNull => isEmpty ? null : first;
}
