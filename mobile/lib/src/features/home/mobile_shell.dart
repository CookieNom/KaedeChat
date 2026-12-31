import 'dart:async';
import 'dart:convert';
import 'dart:math' show max;

import 'package:cached_network_image/cached_network_image.dart';
import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:kaede_mobile/src/api/media_urls.dart';
import 'package:kaede_mobile/src/api/rtc_routing.dart';
import 'package:kaede_mobile/src/app/mobile_controller.dart';
import 'package:kaede_mobile/src/core/errors.dart';
import 'package:kaede_mobile/src/core/refs.dart';
import 'package:kaede_mobile/src/domain/announcements.dart';
import 'package:kaede_mobile/src/domain/guild_hierarchy.dart'
    show canViewGuildMemberRoster;
import 'package:kaede_mobile/src/domain/guild_navigation.dart';
import 'package:kaede_mobile/src/domain/models.dart';
import 'package:kaede_mobile/src/domain/presence_control.dart';
import 'package:kaede_mobile/src/domain/role_colors.dart';
import 'package:kaede_mobile/src/domain/stage_permissions.dart';
import 'package:kaede_mobile/src/domain/thread_permissions.dart';
import 'package:kaede_mobile/src/e2ee/client.dart';
import 'package:kaede_mobile/src/e2ee/disclosures.dart';
import 'package:kaede_mobile/src/features/chat/channel_view.dart';
import 'package:kaede_mobile/src/features/chat/composer_pickers.dart';
import 'package:kaede_mobile/src/features/chat/dm_bot_e2ee_participation_screen.dart';
import 'package:kaede_mobile/src/features/chat/dm_encryption_consent.dart';
import 'package:kaede_mobile/src/features/chat/forum_channel_view.dart';
import 'package:kaede_mobile/src/features/chat/message_search_screen.dart';
import 'package:kaede_mobile/src/features/chat/public_forum_posting.dart';
import 'package:kaede_mobile/src/features/chat/read_inbox_screen.dart';
import 'package:kaede_mobile/src/features/chat/shopping_links.dart';
import 'package:kaede_mobile/src/features/guild/announcement_management_tab.dart';
import 'package:kaede_mobile/src/features/guild/guild_invite_dialog.dart';
import 'package:kaede_mobile/src/features/guild/guild_management_screen.dart';
import 'package:kaede_mobile/src/features/guild/guild_member_settings_sheets.dart';
import 'package:kaede_mobile/src/features/guild/onboarding_screen.dart';
import 'package:kaede_mobile/src/features/guild/scheduled_events_tab.dart';
import 'package:kaede_mobile/src/features/home/conversation_pane.dart';
import 'package:kaede_mobile/src/features/presence/presence_schedules_sheet.dart';
import 'package:kaede_mobile/src/features/settings/settings_screen.dart';
import 'package:kaede_mobile/src/features/shared/action_feedback.dart';
import 'package:kaede_mobile/src/features/shared/developer_mode.dart';
import 'package:kaede_mobile/src/features/shared/profile_editor.dart';
import 'package:kaede_mobile/src/features/shared/remote_media.dart';
import 'package:kaede_mobile/src/features/shared/settings_ui.dart';
import 'package:kaede_mobile/src/features/voice/channel_voice_roster.dart';
import 'package:kaede_mobile/src/features/voice/voice_room.dart';
import 'package:kaede_mobile/src/features/voice/voice_session.dart';
import 'package:kaede_mobile/src/features/voice/voice_sheets.dart';
import 'package:kaede_mobile/src/gateway/gateway_client.dart';
import 'package:kaede_mobile/src/l10n/language_controller.dart';
import 'package:kaede_mobile/src/protocol/generated.dart';
import 'package:kaede_mobile/src/theme/kaede_theme.dart';
import 'package:uuid/uuid.dart';

export 'package:kaede_mobile/src/domain/guild_hierarchy.dart'
    show canViewGuildMemberRoster;

String conversationHeaderTitle(KaedeChannel channel, {KaedeUser? currentUser}) {
  if (channel.guildRef != null) {
    final name = channel.name?.trim();
    final display = name?.isNotEmpty == true ? name! : 'channel';
    return channel.isThread ||
            channel.isForum ||
            channel.type == ChannelType.tracker
        ? display
        : '#$display';
  }
  if (channel.conversationType == 'group') {
    return channel.groupDmTitle(currentUser,
        emptyTitle: L10n.current.group_conversation_title);
  }
  return channel.recipients.firstOrNull?.name ??
      L10n.current.conversation_title;
}

bool _isVoiceLikeChannel(KaedeChannel channel) => channel.type.isVoiceLike;

bool supportsPinnedMessages(KaedeChannel channel) =>
    canReadRetainedChannelHistory(channel) &&
    (channel.type == ChannelType.dm ||
        channel.type == ChannelType.groupDm ||
        channel.type == ChannelType.text ||
        channel.type == ChannelType.announcement ||
        channel.isThread);

bool conversationCallUsesOverflow(double width) => width <= 360;

bool canManageChannelSettings(
  KaedeGuild? guild,
  KaedeChannel channel,
  EntityRef? actor,
) =>
    guild != null &&
    canManageEffectiveChannel(
      channel,
      Permission.manageChannels,
      isOwner: actor == guild.ownerRef,
    );

bool canCreateChannelInCategory(
  KaedeGuild? guild,
  KaedeChannel category,
  EntityRef? actor,
) {
  if (guild == null || category.type != ChannelType.category) return false;
  final isOwner = actor != null && actor == guild.ownerRef;
  final canManageGuildChannels =
      isOwner || guild.allows(Permission.manageChannels);
  return canManageGuildChannels &&
      channelCategoryTargetEligible(category, isOwner: isOwner);
}

KaedeGuild? liveGuildByRef(MobileState state, EntityRef ref) =>
    state.guilds.where((guild) => guild.ref == ref).firstOrNull;

KaedeChannel? liveChannelByRef(MobileState state, EntityRef ref) {
  for (final channel in <KaedeChannel>[
    ...state.dms,
    for (final guild in state.guilds) ...guild.channels,
    ...state.threads,
  ]) {
    if (channel.ref == ref) return channel;
  }
  return null;
}

@visibleForTesting
bool messageSearchRouteCanDismiss(BuildContext context) =>
    context.mounted && ModalRoute.of(context)?.isCurrent == true;

String? conversationHeaderSubtitle(KaedeChannel channel) {
  final ordinary = channel.guildRef != null
      ? channel.topic?.trim()
      : channel.conversationType == 'group'
          ? '${channel.recipients.length + 1} members'
          : channel.topic?.trim();
  if (channel.encryptionMode != 'e2ee') return ordinary;
  final status = channel.encryptionState == 'active'
      ? 'Encrypted · identities unverified'
      : channel.encryptionState == 'rekeying'
          ? 'Encryption paused · key rotation required'
          : 'Encryption unavailable';
  return ordinary?.isNotEmpty == true ? '$status · $ordinary' : status;
}

Future<void> _showE2eeRoomSettings(
  BuildContext context,
  WidgetRef ref,
  KaedeChannel initialChannel, {
  required bool canManage,
}) async {
  var channel = initialChannel;
  var busy = false;
  String? error;
  String? safetyNumber;
  var consentPending = false;
  if (channel.guildRef == null &&
      channel.conversationType == 'direct' &&
      channel.encryptionMode == 'plaintext') {
    try {
      final result = await ref
          .read(mobileControllerProvider.notifier)
          .repository
          .dmEncryptionConsent(channel.ref, 'status');
      final request = result['request'] as Map?;
      consentPending =
          request?['status'] == 'pending' || request?['status'] == 'approved';
    } on Object catch (caught) {
      error = userFacingError(caught,
          summary: 'Could not check the encryption request.');
    }
    if (!context.mounted) return;
  }
  await showDialog<void>(
    context: context,
    builder: (dialogContext) => StatefulBuilder(
      builder: (context, setDialogState) {
        final encrypted = channel.encryptionMode == 'e2ee';
        final active = encrypted && channel.encryptionState == 'active';
        final needsRekey = encrypted && channel.encryptionState == 'rekeying';
        Future<void> run(Future<void> Function(MobileE2EEClient) action) async {
          if (busy) return;
          setDialogState(() {
            busy = true;
            error = null;
          });
          try {
            final controller = ref.read(mobileControllerProvider.notifier);
            final client = await controller.e2eeClient();
            await action(client);
            await controller.refreshNavigation();
          } on Object catch (caught) {
            error = userFacingError(
              caught,
              summary: L10n
                  .current.ui_could_not_update_end_to_end_encryption_8cd06684,
            );
          } finally {
            if (dialogContext.mounted) {
              setDialogState(() => busy = false);
            }
          }
        }

        return AlertDialog(
          title: Row(children: [
            Icon(Icons.lock_rounded),
            SizedBox(width: 10),
            Expanded(
                child:
                    Text(L10n.of(context).ui_end_to_end_encryption_21f71771)),
          ]),
          content: SizedBox(
            width: 520,
            child: SingleChildScrollView(
              child: Column(
                mainAxisSize: MainAxisSize.min,
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Text(
                    active
                        ? _isVoiceLikeChannel(channel)
                            ? L10n.of(context)
                                .ui_encryption_is_active_for_microphone_camera_sc_5cc5adf0
                            : L10n.of(context)
                                .ui_encryption_is_active_for_new_messages_files_a_c1a9f72a
                        : needsRekey
                            ? L10n.of(context)
                                .ui_encrypted_activity_is_paused_until_a_member_r_71e7684f
                            : encrypted
                                ? L10n.of(context)
                                    .ui_encryption_is_being_prepared_messaging_remain_1ff9f908
                                : _isVoiceLikeChannel(channel)
                                    ? L10n.of(context)
                                        .ui_encryption_is_optional_and_cannot_be_turned_o_0a0475ce
                                    : L10n.of(context)
                                        .ui_encryption_is_optional_and_cannot_be_turned_o_4aeafe26,
                  ),
                  SizedBox(height: 12),
                  Text(
                    L10n.of(context).ui_identity_verification_62bbdbca,
                    style: TextStyle(fontWeight: FontWeight.w800),
                  ),
                  SizedBox(height: 6),
                  Text(
                    L10n.of(context)
                        .ui_until_participants_compare_the_safety_number__4f3c114b,
                  ),
                  SizedBox(height: 12),
                  if (!encrypted) ...[
                    Text(
                      L10n.of(context).ui_before_enabling_75d41f20,
                      style: TextStyle(fontWeight: FontWeight.w800),
                    ),
                    SizedBox(height: 6),
                    Text(
                      _isVoiceLikeChannel(channel)
                          ? L10n.of(context)
                              .ui_server_recording_transcription_and_media_mode_ba4c3058
                          : L10n.of(context)
                              .ui_server_message_search_link_previews_server_si_725febb3,
                    ),
                  ],
                  if (active &&
                      channel.guildRef == null &&
                      channel.ref.domain ==
                          ref.read(mobileControllerProvider).user?.ref.domain &&
                      channel.recipients.every((u) =>
                          u.ref.domain == channel.ref.domain &&
                          !u.isApplication &&
                          !u.isSystem))
                    DmContinuationConsent(
                        channel: channel, callActive: false, settings: true),
                  if (safetyNumber != null) ...[
                    SizedBox(height: 14),
                    Text(
                        L10n.of(context).ui_conversation_safety_number_ac78c3e9,
                        style: TextStyle(fontWeight: FontWeight.w800)),
                    SizedBox(height: 6),
                    SelectableText(safetyNumber!),
                    SizedBox(height: 6),
                    Text(
                      L10n.of(context)
                          .ui_compare_this_number_with_the_other_participan_16d9c070,
                    ),
                  ],
                  if (error != null) ...[
                    SizedBox(height: 12),
                    Text(error!, style: TextStyle(color: context.kaede.coral)),
                  ],
                ],
              ),
            ),
          ),
          actions: [
            ActionButton(
              kind: ActionButtonKind.text,
              onPressed: busy ? null : () => Navigator.pop(dialogContext),
              child: Text(L10n.of(context).ui_done_8dd31791),
            ),
            if (active)
              ActionButton(
                kind: ActionButtonKind.tonal,
                onPressed: busy
                    ? null
                    : () => run((client) async {
                          await client.syncRoomState(channel);
                          final value = await client.safetyNumber(channel);
                          if (dialogContext.mounted) {
                            setDialogState(() => safetyNumber = value);
                          }
                        }),
                child: Text(L10n.of(context).ui_verify_safety_number_070dce0b),
              ),
            if (canManage && (!encrypted || needsRekey))
              ActionButton(
                onPressed: busy || consentPending
                    ? null
                    : () => run((client) async {
                          if (!encrypted &&
                              channel.guildRef == null &&
                              channel.conversationType == 'direct') {
                            await ref
                                .read(mobileControllerProvider.notifier)
                                .repository
                                .dmEncryptionConsent(channel.ref, 'request');
                            if (dialogContext.mounted) {
                              Navigator.pop(dialogContext);
                            }
                            return;
                          }
                          channel = needsRekey
                              ? await client.rekeyRoom(channel)
                              : await client.enableRoom(channel);
                          if (!needsRekey) {
                            final accountRef = ref
                                    .read(mobileControllerProvider)
                                    .user
                                    ?.ref
                                    .wire ??
                                ref
                                    .read(mobileControllerProvider.notifier)
                                    .api
                                    .tokens
                                    ?.userRef
                                    ?.wire;
                            if (accountRef != null) {
                              await acknowledgeEncryptedRoom(
                                accountRef,
                                channel.ref.wire,
                              );
                            }
                          }
                        }),
                icon: Icon(
                    needsRekey ? Icons.sync_lock_rounded : Icons.lock_rounded),
                label: Text(needsRekey
                    ? L10n.of(context).ui_rotate_keys_014b6162
                    : channel.guildRef == null &&
                            channel.conversationType == 'direct'
                        ? (consentPending
                            ? 'Encryption request sent'
                            : 'Request encryption')
                        : L10n.of(context).ui_enable_encryption_a0595627),
              ),
          ],
        );
      },
    ),
  );
}

Future<void> _showDmBotE2eeParticipation(
  BuildContext context,
  WidgetRef ref,
  KaedeChannel channel,
) =>
    Navigator.of(context).push(
      MaterialPageRoute<void>(
        builder: (_) => DmBotE2eeParticipationScreen(
          channel: channel,
          repository: ref.read(mobileControllerProvider.notifier).repository,
        ),
      ),
    );

KaedeChannel? forumPostBackDestination(
  KaedeChannel? channel,
  Iterable<KaedeChannel> channels,
) {
  if (channel?.isThread != true) return null;
  for (final parent in channels) {
    if (parent.ref == channel!.parentRef && parent.isForum) return parent;
  }
  return null;
}

final class MobileShell extends ConsumerStatefulWidget {
  const MobileShell({super.key});

  @override
  ConsumerState<MobileShell> createState() => _MobileShellState();
}

final class _MobileShellState extends ConsumerState<MobileShell>
    with SingleTickerProviderStateMixin {
  var _section = _ShellSection.messages;
  late final AnimationController _pane;
  late final AppLifecycleListener _shoppingLifecycle;
  void _openShopping() {
    if (!mounted) return;
    final account = ref.read(mobileControllerProvider).user?.ref;
    if (account != null) {
      unawaited(shoppingLinks.open(context,
          ref.read(mobileControllerProvider.notifier).repository.api, account));
    }
  }

  final _conversationVisible = ValueNotifier(false);

  @override
  void initState() {
    super.initState();
    _pane = AnimationController(vsync: this)..addListener(_updateVisibility);
    _shoppingLifecycle = AppLifecycleListener(onResume: _openShopping);
    ref.listenManual(
        mobileControllerProvider.select((state) => state.user?.ref),
        (_, account) {
      shoppingLinks.reset(account);
      WidgetsBinding.instance.addPostFrameCallback((_) => _openShopping());
    }, fireImmediately: true);
    ref.listenManual(
      mobileControllerProvider.select((state) => state.callUnavailable),
      (_, unavailable) {
        if (!unavailable) return;
        WidgetsBinding.instance.addPostFrameCallback((_) {
          if (!mounted || !ref.read(mobileControllerProvider).callUnavailable) {
            return;
          }
          ref.read(mobileControllerProvider.notifier).dismissCallUnavailable();
          ScaffoldMessenger.of(context).showSnackBar(
            SnackBar(content: Text(L10n.of(context).callUnavailable)),
          );
        });
        WidgetsBinding.instance.ensureVisualUpdate();
      },
      fireImmediately: true,
    );
    ref.listenManual<IncomingCall?>(
      mobileControllerProvider.select((state) => state.pendingCallJoin),
      (_, call) {
        if (call == null) return;
        WidgetsBinding.instance.addPostFrameCallback((_) {
          if (mounted &&
              ref.read(mobileControllerProvider).pendingCallJoin == call) {
            unawaited(_joinAnsweredCall(call));
          }
        });
        WidgetsBinding.instance.ensureVisualUpdate();
      },
      fireImmediately: true,
    );
    ref.listenManual(
      mobileControllerProvider.select((state) => state.friendsRequested),
      (_, requested) {
        if (!requested) return;
        WidgetsBinding.instance.addPostFrameCallback((_) {
          if (!mounted ||
              !ref.read(mobileControllerProvider).friendsRequested) {
            return;
          }
          ref.read(mobileControllerProvider.notifier).didOpenFriends();
          Navigator.of(context).popUntil(
              (route) => route == ModalRoute.of(context) || route.isFirst);
          _showSection(_ShellSection.friends);
        });
        WidgetsBinding.instance.ensureVisualUpdate();
      },
      fireImmediately: true,
    );
  }

  @override
  void dispose() {
    _shoppingLifecycle.dispose();
    shoppingLinks.reset(null);
    _pane.dispose();
    _conversationVisible.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    // Only the open conversation belongs to this build. Banners and the voice
    // strip watch their own slices, so an arriving message or presence update
    // cannot rebuild the conversation pane while a swipe is still in flight.
    final conversation = ref.watch(mobileControllerProvider.select((state) => (
          channel: state.activeChannel,
          guild: state.activeGuild,
          actor: state.user?.ref,
        )));
    final activeChannel = conversation.channel;
    final body = SafeArea(
      bottom: false,
      child: Column(
        children: [
          const _IncomingCallBanner(),
          _ShellBanners(
            onOpenSettings: () => _showSection(_ShellSection.settings),
          ),
          _VoiceStatusStrip(
            conversationVisible: _conversationVisible,
            onOpenChannel: _openVoiceChannel,
            onOpenCall: _openActiveCall,
          ),
          Expanded(
            child: switch (_section) {
              _ShellSection.messages => ConversationPane(
                  progress: _pane,
                  browser: _ChatBrowser(
                    onOpenChannel: _openConversation,
                    onOpenFriends: () => _showSection(_ShellSection.friends),
                    onOpenSettings: () => _showSection(_ShellSection.settings),
                  ),
                  conversation: activeChannel == null
                      ? const _NoConversationSelected()
                      : _ConversationScreen(
                          channel: activeChannel,
                          visible: _conversationVisible,
                          onBack: _backFromConversation,
                          onMembers: activeChannel.guildRef != null &&
                                  conversation.guild != null &&
                                  canViewGuildMemberRoster(
                                    conversation.guild!,
                                    conversation.actor,
                                  )
                              ? _openMembers
                              : null,
                        ),
                ),
              _ShellSection.friends => _SectionScreen(
                  title: L10n.of(context).ui_friends_63cc7b7a,
                  onBack: () => _showSection(_ShellSection.messages),
                  child: _FriendsPage(onOpenChat: () {
                    _showSection(_ShellSection.messages);
                    WidgetsBinding.instance.addPostFrameCallback((_) {
                      if (mounted) _openConversation();
                    });
                  }),
                ),
              _ShellSection.settings => _SectionScreen(
                  title: L10n.of(context).ui_settings_4b058728,
                  onBack: () => _showSection(_ShellSection.messages),
                  child: SettingsScreen(),
                ),
            },
          ),
        ],
      ),
    );
    return ValueListenableBuilder<bool>(
      valueListenable: _conversationVisible,
      child: Scaffold(body: body),
      builder: (context, visible, child) => PopScope(
        canPop: _section == _ShellSection.messages && !visible,
        onPopInvokedWithResult: (didPop, _) {
          if (didPop) return;
          if (_section == _ShellSection.messages && visible) {
            _backFromConversation();
          } else {
            _showSection(_ShellSection.messages);
          }
        },
        child: child!,
      ),
    );
  }

  Future<void> _joinAnsweredCall(IncomingCall call) async {
    final controller = ref.read(mobileControllerProvider.notifier);
    controller.clearPendingCallJoin();
    KaedeChannel? channel;
    for (final candidate in ref.read(mobileControllerProvider).dms) {
      if (candidate.ref == call.channel) channel = candidate;
    }
    if (channel == null) {
      await controller.refreshNavigation();
      if (!mounted || !controller.isLocallyAccepted(call.call)) return;
      for (final candidate in ref.read(mobileControllerProvider).dms) {
        if (candidate.ref == call.channel) channel = candidate;
      }
    }
    if (!mounted || !controller.isLocallyAccepted(call.call)) return;
    if (channel == null) {
      controller.localCallEnded(call.call);
      return;
    }
    // Do not block call join on fetching/decrypting DM message history.
    unawaited(controller.selectDm(channel));
    if (!mounted || !controller.isLocallyAccepted(call.call)) return;
    if (_section != _ShellSection.messages) {
      setState(() => _section = _ShellSection.messages);
    }
    _openConversation();
    final targetChannel = channel;
    unawaited(
      ref.read(voiceSessionProvider).connect(targetChannel, callRef: call.call),
    );
    await Navigator.of(context).push(MaterialPageRoute<void>(
      builder: (_) => _DmCallRoom(channel: targetChannel, callRef: call.call),
    ));
  }

  void _updateVisibility() {
    final visible = _pane.value >= .5;
    if (_conversationVisible.value == visible) return;
    _conversationVisible.value = visible;
    if (_section == _ShellSection.messages) {
      ref
          .read(mobileControllerProvider.notifier)
          .setConversationPaneVisible(visible);
    }
  }

  Future<void> _openVoiceChannel(KaedeChannel channel) async {
    await ref.read(mobileControllerProvider.notifier).selectChannel(channel);
    if (!mounted) return;
    if (_section != _ShellSection.messages) {
      setState(() => _section = _ShellSection.messages);
    }
    _openConversation();
  }

  Future<void> _openActiveCall(KaedeChannel channel, EntityRef callRef) async {
    if (!mounted) return;
    await Navigator.of(context).push(
      MaterialPageRoute<void>(
        builder: (_) => _DmCallRoom(channel: channel, callRef: callRef),
      ),
    );
  }

  void _openConversation() {
    ConversationPane.settle(_pane, true);
  }

  void _backFromConversation() {
    final state = ref.read(mobileControllerProvider);
    final forum = forumPostBackDestination(
      state.activeChannel,
      state.activeGuild?.channels ?? const <KaedeChannel>[],
    );
    if (forum != null) {
      unawaited(
          ref.read(mobileControllerProvider.notifier).selectChannel(forum));
      return;
    }
    _openNavigation();
  }

  void _openNavigation() {
    ConversationPane.settle(_pane, false);
  }

  void _openMembers() {
    final state = ref.read(mobileControllerProvider);
    final guild = state.activeGuild;
    if (guild == null || !canViewGuildMemberRoster(guild, state.user?.ref)) {
      return;
    }
    unawaited(Navigator.of(context).push(
      MaterialPageRoute(builder: (_) => _GuildMemberRoute(guild: guild)),
    ));
  }

  void _showSection(_ShellSection section) {
    setState(() => _section = section);
    ref.read(mobileControllerProvider.notifier).setConversationPaneVisible(
          section == _ShellSection.messages && _conversationVisible.value,
        );
  }
}

enum _ShellSection { messages, friends, settings }

final class _IncomingCallBanner extends ConsumerWidget {
  const _IncomingCallBanner();

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final call = ref.watch(
      mobileControllerProvider.select((state) => state.incomingCall),
    );
    if (call == null) return SizedBox.shrink();
    final controller = ref.read(mobileControllerProvider.notifier);
    return SafeArea(
      bottom: false,
      child: Material(
        color: Theme.of(context).colorScheme.surfaceContainerLow,
        child: Padding(
          padding: EdgeInsets.fromLTRB(14, 8, 10, 8),
          child: Row(
            children: [
              Icon(Icons.call_rounded, color: context.kaede.mint),
              SizedBox(width: 10),
              Expanded(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    Text(
                      call.callerName,
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis,
                      style: TextStyle(fontWeight: FontWeight.w800),
                    ),
                    Text(L10n.of(context).ui_incoming_call_6927a8fb),
                  ],
                ),
              ),
              IconButton.filledTonal(
                tooltip: L10n.of(context).ui_decline_58eaef39,
                onPressed: controller.declineIncomingCall,
                icon: Icon(Icons.call_end_rounded, color: context.kaede.coral),
              ),
              SizedBox(width: 6),
              IconButton.filled(
                tooltip: L10n.of(context).ui_answer_f94ea0ff,
                onPressed: controller.answerIncomingCall,
                icon: Icon(Icons.call_rounded),
              ),
            ],
          ),
        ),
      ),
    );
  }
}

final class _SectionScreen extends StatelessWidget {
  const _SectionScreen({
    required this.title,
    required this.onBack,
    required this.child,
  });

  final String title;
  final VoidCallback onBack;
  final Widget child;

  @override
  Widget build(BuildContext context) => ColoredBox(
        color: Theme.of(context).colorScheme.surfaceContainerLow,
        child: Column(
          children: [
            ConversationCompactHeader(
              leading: ActionButton(
                kind: ActionButtonKind.icon,
                onPressed: onBack,
                icon: Icon(Icons.arrow_back_rounded),
              ),
              title: title,
            ),
            Expanded(child: SafeArea(top: false, child: child)),
          ],
        ),
      );
}

final class _ConversationScreen extends ConsumerStatefulWidget {
  const _ConversationScreen({
    required this.channel,
    required this.visible,
    required this.onBack,
    this.onMembers,
  });

  final KaedeChannel channel;

  /// Whether the conversation is the page on screen. A listenable rather than a
  /// plain flag so settling a swipe does not rebuild the conversation, which
  /// only needs the value for its encryption disclosure.
  final ValueListenable<bool> visible;
  final VoidCallback onBack;
  final VoidCallback? onMembers;

  @override
  ConsumerState<_ConversationScreen> createState() =>
      _ConversationScreenState();
}

final class _ConversationScreenState
    extends ConsumerState<_ConversationScreen> {
  Map<String, Object?>? _activeCall;
  var _activeCallJoined = false;
  var _callBusy = false;
  var _readBusy = false;
  var _threadBusy = false;
  String? _disclosureInFlight;
  StreamSubscription<Map<String, Object?>>? _callEventsSubscription;

  bool get _isGroup => widget.channel.conversationType == 'group';

  String? get _subtitle {
    return conversationHeaderSubtitle(widget.channel);
  }

  @override
  void initState() {
    super.initState();
    widget.visible.addListener(_visibilityChanged);
    _callEventsSubscription = ref
        .read(mobileControllerProvider.notifier)
        .callEvents
        .listen(_onCallEvent);
    unawaited(_loadCall());
    _scheduleEncryptedRoomDisclosure();
  }

  @override
  void didUpdateWidget(covariant _ConversationScreen oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (oldWidget.visible != widget.visible) {
      oldWidget.visible.removeListener(_visibilityChanged);
      widget.visible.addListener(_visibilityChanged);
    }
    if (oldWidget.channel.ref != widget.channel.ref ||
        !identical(oldWidget.channel, widget.channel)) {
      if (oldWidget.channel.ref != widget.channel.ref) {
        _activeCall = null;
        _activeCallJoined = false;
      }
      unawaited(_loadCall());
    }
    if (oldWidget.channel.ref != widget.channel.ref ||
        oldWidget.channel.encryptionMode != widget.channel.encryptionMode) {
      _scheduleEncryptedRoomDisclosure();
    }
  }

  @override
  void dispose() {
    widget.visible.removeListener(_visibilityChanged);
    unawaited(_callEventsSubscription?.cancel());
    super.dispose();
  }

  void _onCallEvent(Map<String, Object?> event) {
    if (!mounted) return;
    final channelId = '${event['channel_id'] ?? ''}';
    final channelDomain = '${event['channel_domain'] ?? ''}';
    if (channelId != widget.channel.ref.id.value ||
        channelDomain != widget.channel.ref.domain.value) {
      return;
    }
    final type = '${event['type'] ?? ''}';
    final call = Map<String, Object?>.from(event)..remove('type');
    final sameCall = _activeCall != null &&
        '${_activeCall!['id'] ?? ''}' == '${call['id'] ?? ''}' &&
        '${_activeCall!['authority_domain'] ?? ''}' ==
            '${call['authority_domain'] ?? ''}';
    final myRef = ref.read(mobileControllerProvider).user?.ref.wire;
    if (type == 'CALL_CREATE' || type == 'CALL_RING') {
      setState(() {
        _activeCall = call;
        _activeCallJoined = (myRef != null && call['caller'] == myRef) ||
            (sameCall && _activeCallJoined);
      });
    } else if (type == 'CALL_ACCEPT') {
      if (_activeCall == null || sameCall) {
        setState(() {
          _activeCall = call;
          if (call['acted_by_me'] == true) {
            _activeCallJoined = true;
          }
        });
      }
    } else if (type == 'CALL_DECLINE' || type == 'CALL_END') {
      if (sameCall &&
          (call['state'] == 'ended' || call['acted_by_me'] != false)) {
        setState(() {
          _activeCall = null;
          _activeCallJoined = false;
        });
      }
    }
  }

  void _visibilityChanged() {
    if (widget.visible.value) _scheduleEncryptedRoomDisclosure();
  }

  void _scheduleEncryptedRoomDisclosure() {
    if (!widget.visible.value || widget.channel.encryptionMode != 'e2ee') {
      return;
    }
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (mounted) unawaited(_showEncryptedRoomDisclosure());
    });
  }

  Future<void> _showEncryptedRoomDisclosure() async {
    if (!widget.visible.value ||
        widget.channel.encryptionMode != 'e2ee' ||
        _disclosureInFlight != null) {
      return;
    }
    final channel = widget.channel;
    final accountRef = ref.read(mobileControllerProvider).user?.ref.wire ??
        ref.read(mobileControllerProvider.notifier).api.tokens?.userRef?.wire;
    if (accountRef == null) return;
    final disclosureKey = '$accountRef|${channel.ref.wire}';
    _disclosureInFlight = disclosureKey;
    try {
      if (await hasAcknowledgedEncryptedRoom(accountRef, channel.ref.wire)) {
        return;
      }
      if (!mounted ||
          !widget.visible.value ||
          widget.channel.ref != channel.ref) {
        return;
      }
      final kind = channel.guildRef == null
          ? EncryptedRoomKind.conversation
          : _isVoiceLikeChannel(channel)
              ? EncryptedRoomKind.media
              : EncryptedRoomKind.messages;
      final accepted = await showDialog<bool>(
        context: context,
        barrierDismissible: false,
        builder: (dialogContext) => AlertDialog(
          icon: Icon(Icons.lock_rounded),
          title: Text(L10n.of(context).ui_encrypted_room_263e6916),
          content: SingleChildScrollView(
            child: Text(encryptedRoomJoinWarning(kind)),
          ),
          actions: [
            ActionButton(
              kind: ActionButtonKind.text,
              onPressed: () => Navigator.pop(dialogContext, false),
              child: Text(L10n.of(context).ui_go_back_628e5a9e),
            ),
            ActionButton(
              onPressed: () => Navigator.pop(dialogContext, true),
              child: Text(L10n.of(context).ui_continue_ab43d664),
            ),
          ],
        ),
      );
      if (accepted == true) {
        await acknowledgeEncryptedRoom(accountRef, channel.ref.wire);
      } else if (mounted && widget.channel.ref == channel.ref) {
        widget.onBack();
      }
    } finally {
      if (_disclosureInFlight == disclosureKey) {
        _disclosureInFlight = null;
      }
      if (mounted && widget.channel.ref != channel.ref) {
        _scheduleEncryptedRoomDisclosure();
      }
    }
  }

  Future<void> _loadCall() async {
    if (widget.channel.type != ChannelType.dm &&
        widget.channel.type != ChannelType.groupDm) {
      return;
    }
    try {
      final result = await ref
          .read(mobileControllerProvider.notifier)
          .repository
          .activeCall(widget.channel.ref);
      if (!mounted) return;
      final call = result['call'] is Map
          ? Map<String, Object?>.from(result['call']! as Map)
          : null;
      setState(() {
        _activeCall = call;
        _activeCallJoined = call != null && result['joined'] == true;
      });
    } on Object {
      // Chat remains usable if call presence cannot be loaded.
    }
  }

  EntityRef? get _callRef {
    final call = _activeCall;
    if (call == null) return null;
    final id = '${call['id'] ?? ''}';
    final domain = '${call['authority_domain'] ?? ''}';
    if (id.isEmpty || domain.isEmpty) return null;
    return EntityRef(Snowflake(id), Domain(domain));
  }

  Future<void> _startOrJoinCall() async {
    if (_callBusy) return;
    setState(() => _callBusy = true);
    try {
      var callRef = _callRef;
      final myRef = ref.read(mobileControllerProvider).user?.ref.wire;
      final alreadyJoined = _activeCallJoined ||
          (myRef != null && _activeCall?['caller'] == myRef);
      final repository = ref.read(mobileControllerProvider.notifier).repository;
      if (callRef == null) {
        unawaited(repository.warmRtcHints(region: 'automatic'));
        final created = await repository.startCall(widget.channel.ref);
        if (!mounted) return;
        setState(() {
          _activeCall = created;
          _activeCallJoined = true;
        });
        callRef = _callRef;
      } else if (!alreadyJoined) {
        unawaited(
          repository.warmRtcHints(call: callRef, region: 'automatic'),
        );
        final accepted = await repository.callAction(callRef, 'accept');
        if (!mounted) return;
        setState(() {
          _activeCall = accepted;
          _activeCallJoined = true;
        });
      }
      if (callRef == null || !mounted) return;
      final activeCallRef = callRef;
      unawaited(
        ref
            .read(voiceSessionProvider)
            .connect(widget.channel, callRef: activeCallRef),
      );
      await Navigator.of(context).push(MaterialPageRoute<void>(
        builder: (_) =>
            _DmCallRoom(channel: widget.channel, callRef: activeCallRef),
      ));
      await _loadCall();
    } on KaedeException catch (error) {
      if (error.code == 'CALL_NOT_FOUND' && mounted) {
        setState(() {
          _activeCall = null;
          _activeCallJoined = false;
        });
      }
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(content: Text(userFacingError(error))),
        );
      }
    } on Object catch (error) {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(content: Text(userFacingError(error))),
        );
      }
    } finally {
      if (mounted) setState(() => _callBusy = false);
    }
  }

  Future<void> _showGroupSettings({bool renameOnly = false}) async {
    await showModalBottomSheet<void>(
      context: context,
      isScrollControlled: true,
      useSafeArea: true,
      builder: (_) => _GroupDmSettings(
        renameOnly: renameOnly,
        channel: widget.channel,
        onPins: () {
          Navigator.of(context).pop();
          unawaited(_showPinnedMessages());
        },
      ),
    );
  }

  Future<void> _showPinnedMessages() async {
    final current = ref.read(mobileControllerProvider).activeChannel;
    if (current?.ref != widget.channel.ref ||
        !canReadRetainedChannelHistory(current!)) {
      return;
    }
    await showModalBottomSheet<void>(
      context: context,
      isScrollControlled: true,
      showDragHandle: true,
      builder: (_) => _PinnedMessagesSheet(channel: current),
    );
  }

  Future<void> _showAnnouncementFollow() async {
    final state = ref.read(mobileControllerProvider);
    final guild = state.activeGuild;
    if (guild == null ||
        !canReadAnnouncementChannel(guild, widget.channel, state.user)) {
      return;
    }
    await showModalBottomSheet<void>(
      context: context,
      isScrollControlled: true,
      useSafeArea: true,
      showDragHandle: true,
      builder: (_) => FractionallySizedBox(
        heightFactor: .72,
        child: AnnouncementManagementTab(
          guild: guild,
          guilds: state.guilds,
          currentUser: state.user,
          repository: ref.read(mobileControllerProvider.notifier).repository,
          liveController: ref.read(mobileControllerProvider.notifier),
          sourceChannel: widget.channel,
          createOnly: true,
        ),
      ),
    );
  }

  Future<void> _showThreadMembers() => showModalBottomSheet<void>(
        context: context,
        isScrollControlled: true,
        useSafeArea: true,
        showDragHandle: true,
        builder: (_) => _ThreadMembersSheet(thread: widget.channel),
      );

  Future<void> _showThreads() async {
    final current = ref.read(mobileControllerProvider).activeChannel;
    if (current?.ref != widget.channel.ref ||
        !canReadRetainedChannelHistory(current!)) {
      return;
    }
    await showModalBottomSheet<void>(
      context: context,
      isScrollControlled: true,
      useSafeArea: true,
      showDragHandle: true,
      builder: (_) => _ThreadsSheet(
        parent: current,
        onOpen: (thread) {
          Navigator.pop(context);
          unawaited(ref
              .read(mobileControllerProvider.notifier)
              .selectChannel(thread));
        },
      ),
    );
  }

  Future<void> _toggleThreadFollow() async {
    if (_threadBusy || widget.channel.archived) return;
    setState(() => _threadBusy = true);
    try {
      await ref
          .read(mobileControllerProvider.notifier)
          .setThreadFollowed(widget.channel, !widget.channel.followed);
    } on Object catch (error) {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(content: Text(userFacingError(error))),
        );
      }
    } finally {
      if (mounted) setState(() => _threadBusy = false);
    }
  }

  Future<void> _showMessageSearch() {
    final current = ref.read(mobileControllerProvider).activeChannel;
    if (current?.ref != widget.channel.ref ||
        !canReadRetainedChannelHistory(current!)) {
      return Future<void>.value();
    }
    return Navigator.of(context).push(
      MaterialPageRoute<void>(
        builder: (searchContext) => Consumer(
          builder: (context, routeRef, _) {
            final state = routeRef.watch(mobileControllerProvider);
            final active = state.activeChannel;
            final historyAvailable = active?.ref == widget.channel.ref &&
                canReadRetainedChannelHistory(active!);
            return MessageSearchScreen(
              isMessageBlocked: state.isMessageBlocked,
              repository:
                  routeRef.read(mobileControllerProvider.notifier).repository,
              scope: widget.channel.guildRef == null ? 'channel' : 'guild',
              scopeRef: widget.channel.guildRef ?? widget.channel.ref,
              channel: active,
              loadedMessages: historyAvailable ? state.messages : const [],
              previousMessages: historyAvailable
                  ? state.messageStore[active.previousDm] ?? const []
                  : const [],
              channels: state.guilds
                      .where((guild) => guild.ref == widget.channel.guildRef)
                      .firstOrNull
                      ?.channels
                      .where((channel) =>
                          channel.type != ChannelType.category &&
                          canReadRetainedChannelHistory(channel))
                      .toList() ??
                  const <KaedeChannel>[],
              historyAvailable: historyAvailable,
              accountRef: routeRef
                  .read(mobileControllerProvider.notifier)
                  .api
                  .tokens
                  ?.userRef,
              users: messageSearchUserCandidates(<KaedeUser?>[
                state.user,
                ...state.userProfiles.values,
                ...widget.channel.recipients,
              ]),
              onJump: (result) async {
                if (!historyAvailable) return;
                final controller =
                    routeRef.read(mobileControllerProvider.notifier);
                if (result.message.channelRef != result.channel.ref) {
                  final previous = await controller.repository
                      .previousDmSegment(result.channel.ref);
                  if (!searchContext.mounted ||
                      !messageSearchRouteCanDismiss(searchContext) ||
                      previous?.ref != result.message.channelRef ||
                      routeRef.read(mobileControllerProvider).selectedChannel !=
                          result.channel.ref) {
                    return;
                  }
                  await Navigator.of(searchContext).push(
                      MaterialPageRoute<void>(
                          builder: (_) => ArchivedMessageContext(
                              current: result.channel.ref,
                              source: result.message.channelRef,
                              target: result.message.ref)));
                  return;
                }
                final opened = await controller.selectAndJumpToMessage(
                  result.channel,
                  result.message.ref,
                  shouldContinue: () =>
                      historyAvailable &&
                      messageSearchRouteCanDismiss(searchContext),
                );
                if (!searchContext.mounted ||
                    !opened ||
                    !messageSearchRouteCanDismiss(searchContext)) {
                  return;
                }
                Navigator.of(searchContext).pop();
              },
            );
          },
        ),
      ),
    );
  }

  /// Encryption is a one-way decision for a room, so it lives inside the
  /// channel or conversation settings sheet rather than the header.
  Future<void> _showChannelSettings() async {
    if (widget.channel.guildRef != null) {
      final state = ref.read(mobileControllerProvider);
      final guild = state.activeGuild;
      if (widget.channel.isThread) {
        await showModalBottomSheet<void>(
          context: context,
          isScrollControlled: true,
          useSafeArea: true,
          showDragHandle: true,
          builder: (_) => _ThreadDetailsSheet(
            thread: widget.channel,
            onPins: () {
              Navigator.of(context).pop();
              unawaited(_showPinnedMessages());
            },
          ),
        );
        return;
      }
      await showModalBottomSheet<void>(
        context: context,
        isScrollControlled: true,
        useSafeArea: true,
        showDragHandle: true,
        builder: (_) => _ChannelDetailsSheet(
          channel: widget.channel,
          guild: guild,
          onPins: () {
            Navigator.of(context).pop();
            unawaited(_showPinnedMessages());
          },
        ),
      );
      return;
    }
    if (_isGroup) {
      await _showGroupSettings();
      return;
    }
    await showModalBottomSheet<void>(
      context: context,
      isScrollControlled: true,
      useSafeArea: true,
      showDragHandle: true,
      builder: (_) => _DirectMessageDetailsSheet(
        channel: widget.channel,
        onPins: () {
          Navigator.of(context).pop();
          unawaited(_showPinnedMessages());
        },
      ),
    );
  }

  @override
  Widget build(BuildContext context) {
    final mobile = ref.watch(mobileControllerProvider);
    final activeGuild = mobile.activeGuild;
    if (widget.channel.type.isVoiceLike) {
      final canInviteVoice = activeGuild != null &&
          guildInviteCreationTargets(
            activeGuild.channels,
            isOwner: mobile.user?.ref == activeGuild.ownerRef,
          ).any((candidate) => candidate.ref == widget.channel.ref);
      return ChannelView(
        key: ValueKey((widget.channel.ref, mobile.user?.ref)),
        callActive: _activeCall != null,
        onVoiceMinimize: widget.onBack,
        onVoiceInvite: canInviteVoice
            ? () => _createAndShowInvite(
                  context,
                  ref.read(mobileControllerProvider.notifier),
                  activeGuild,
                  widget.channel,
                )
            : null,
        onVoiceChannelSettings: _showChannelSettings,
      );
    }
    final recipient = widget.channel.recipients.isEmpty
        ? null
        : widget.channel.recipients.first;
    final width = MediaQuery.sizeOf(context).width;
    final compactHeader = width <= 400;
    final callUsesOverflow = conversationCallUsesOverflow(width);
    final systemConversation =
        widget.channel.recipients.any((user) => user.isSystem);
    final isDm = widget.channel.type == ChannelType.dm ||
        widget.channel.type == ChannelType.groupDm;
    final canReadHistory = canReadRetainedChannelHistory(widget.channel);
    final supportsThreads = canReadHistory &&
        (widget.channel.type == ChannelType.text ||
            widget.channel.type == ChannelType.announcement);
    final unread = (mobile.unreadCounts[widget.channel.ref] ?? 0) > 0;
    final hasMessages = widget.channel.lastMessageRef != null ||
        (mobile.messageStore[widget.channel.ref]?.isNotEmpty ?? false);
    final overflowItems = <PopupMenuEntry<String>>[
      if (canReadHistory && (unread || hasMessages))
        PopupMenuItem(
            enabled: !_readBusy,
            value: unread ? 'mark-read' : 'mark-unread',
            child: ListTile(
                dense: true,
                contentPadding: EdgeInsets.zero,
                leading: Icon(
                    unread ? Icons.done_all : Icons.mark_chat_unread_outlined),
                title: Text(
                    unread
                        ? L10n.of(context).chat_mark_read
                        : L10n.of(context).chat_mark_unread,
                    maxLines: 1,
                    overflow: TextOverflow.ellipsis))),
      if (activeGuild != null)
        PopupMenuItem(
            value: 'mark-server-read',
            child: ListTile(
                dense: true,
                contentPadding: EdgeInsets.zero,
                leading: const Icon(Icons.done_all),
                title: Text(L10n.of(context).chat_mark_server_read,
                    maxLines: 1, overflow: TextOverflow.ellipsis))),
      const PopupMenuDivider(),
      if (supportsPinnedMessages(widget.channel))
        PopupMenuItem(
          value: 'pins',
          child: ListTile(
            dense: true,
            contentPadding: EdgeInsets.zero,
            leading: Icon(Icons.push_pin_outlined),
            title: Text(L10n.of(context).ui_pinned_messages_c56c8a9d,
                maxLines: 1, overflow: TextOverflow.ellipsis),
          ),
        ),
      if (isDm && !systemConversation && callUsesOverflow)
        PopupMenuItem(
          value: 'call',
          enabled: !_callBusy,
          child: ListTile(
            dense: true,
            contentPadding: EdgeInsets.zero,
            leading: Icon(
                _activeCall == null ? Icons.call_outlined : Icons.call_rounded),
            title: Text(
                _activeCall == null
                    ? L10n.of(context).ui_start_call_29ddf6b1
                    : L10n.of(context).ui_join_call_a0c061ab,
                maxLines: 1,
                overflow: TextOverflow.ellipsis),
          ),
        ),
      if (supportsThreads && compactHeader)
        PopupMenuItem(
          value: 'threads',
          child: ListTile(
            dense: true,
            contentPadding: EdgeInsets.zero,
            leading: Icon(Icons.forum_outlined),
            title: Text(L10n.of(context).ui_threads_23244ec6,
                maxLines: 1, overflow: TextOverflow.ellipsis),
          ),
        ),
      if ((widget.onMembers != null || widget.channel.isThread) &&
          compactHeader)
        PopupMenuItem(
          value: 'members',
          child: ListTile(
            dense: true,
            contentPadding: EdgeInsets.zero,
            leading: Icon(Icons.people_alt_outlined),
            title: Text(L10n.of(context).ui_member_list_8190cf45,
                maxLines: 1, overflow: TextOverflow.ellipsis),
          ),
        ),
      PopupMenuItem(
        value: 'settings',
        child: ListTile(
          dense: true,
          contentPadding: EdgeInsets.zero,
          leading: Icon(Icons.settings_outlined),
          title: Text(
              widget.channel.isThread
                  ? L10n.of(context).ui_thread_settings_122d2eee
                  : widget.channel.guildRef != null
                      ? L10n.of(context).ui_channel_settings_635bf631
                      : _isGroup
                          ? L10n.of(context).ui_group_settings_f4ca53a9
                          : L10n.of(context).ui_conversation_settings_7d66c7d7,
              maxLines: 1,
              overflow: TextOverflow.ellipsis),
        ),
      ),
    ];
    return Column(
      children: [
        ConversationCompactHeader(
          leading: ActionButton(
            kind: ActionButtonKind.icon,
            onPressed: widget.onBack,
            icon: Icon(Icons.arrow_back_rounded),
          ),
          avatar: recipient == null || _isGroup
              ? null
              : GestureDetector(
                  onTap: () => showUserProfile(
                    context,
                    recipient,
                    ref
                        .read(mobileControllerProvider.notifier)
                        .presenceFor(recipient),
                  ),
                  child: UserAvatar(
                    user: recipient,
                    radius: 17,
                    presence: ref
                            .watch(mobileControllerProvider)
                            .presenceByUser[recipient.ref] ??
                        recipient.presence,
                    ringColor: context.kaede.canvas,
                  ),
                ),
          title:
              conversationHeaderTitle(widget.channel, currentUser: mobile.user),
          onRename:
              _isGroup ? () => _showGroupSettings(renameOnly: true) : null,
          subtitle: _subtitle,
          actions: [
            if (activeGuild != null &&
                widget.channel.type == ChannelType.announcement &&
                canReadAnnouncementChannel(
                  activeGuild,
                  widget.channel,
                  mobile.user,
                ))
              ActionButton(
                kind: ActionButtonKind.icon,
                tooltip: L10n.of(context).ui_follow_announcements_6b55eefc,
                onPressed: _showAnnouncementFollow,
                icon: Icon(Icons.notifications_none_rounded),
              ),
            if (isDm && !systemConversation && !callUsesOverflow)
              ActionButton(
                kind: ActionButtonKind.icon,
                tooltip: _activeCall == null
                    ? L10n.of(context).ui_start_call_29ddf6b1
                    : L10n.of(context).ui_join_call_a0c061ab,
                onPressed: _callBusy ? null : _startOrJoinCall,
                icon: Icon(_activeCall == null
                    ? Icons.call_outlined
                    : Icons.call_rounded),
              ),
            if (widget.channel.isThread && !compactHeader)
              ActionButton(
                kind: ActionButtonKind.icon,
                tooltip: widget.channel.archived
                    ? L10n.of(context)
                        .ui_archived_threads_cannot_be_followed_bf519f3e
                    : widget.channel.followed
                        ? L10n.of(context).ui_unfollow_thread_37f433b1
                        : L10n.of(context).ui_follow_thread_889dfc80,
                onPressed: _threadBusy || widget.channel.archived
                    ? null
                    : _toggleThreadFollow,
                icon: Icon(widget.channel.followed
                    ? Icons.notifications_rounded
                    : Icons.notifications_none_rounded),
              ),
            if (supportsThreads && !compactHeader)
              ActionButton(
                kind: ActionButtonKind.icon,
                tooltip: L10n.of(context).ui_threads_23244ec6,
                onPressed: _showThreads,
                icon: Icon(Icons.forum_outlined),
              ),
            if (canReadHistory &&
                !widget.channel.isForum &&
                widget.channel.type != ChannelType.tracker)
              ActionButton(
                kind: ActionButtonKind.icon,
                tooltip: L10n.of(context).ui_search_this_conversation_3abf7012,
                onPressed: _showMessageSearch,
                icon: Icon(Icons.search_rounded),
              ),
            if ((widget.onMembers != null || widget.channel.isThread) &&
                !compactHeader)
              ActionButton(
                kind: ActionButtonKind.icon,
                tooltip: widget.channel.isThread
                    ? L10n.of(context).ui_thread_members_b6d96a16
                    : L10n.of(context).ui_member_list_8190cf45,
                onPressed: widget.channel.isThread
                    ? _showThreadMembers
                    : widget.onMembers,
                icon: Icon(Icons.people_alt_outlined),
              ),
            PopupMenuButton<String>(
              tooltip: L10n.of(context).ui_more_options_bff24c7e,
              position: PopupMenuPosition.under,
              icon: Icon(Icons.more_vert_rounded),
              onSelected: (action) {
                switch (action) {
                  case 'mark-unread':
                  case 'mark-read':
                    if (_readBusy) return;
                    setState(() => _readBusy = true);
                    final controller =
                        ref.read(mobileControllerProvider.notifier);
                    final channel = widget.channel.ref;
                    final markUnread = action == 'mark-unread';
                    unawaited(_runVisibleAction(
                            context,
                            markUnread
                                ? L10n.current.conversation_unread_failed
                                : L10n.current.conversation_read_failed,
                            () => markUnread
                                ? controller.markChannelUnread(channel)
                                : controller.markChannelsRead(channel: channel))
                        .whenComplete(() {
                      if (mounted) setState(() => _readBusy = false);
                    }));
                    return;
                  case 'mark-server-read':
                    unawaited(_runVisibleAction(
                        context,
                        'Could not mark server read',
                        () => ref
                            .read(mobileControllerProvider.notifier)
                            .markChannelsRead(guild: activeGuild!.ref)));
                    return;
                  case 'pins':
                    unawaited(_showPinnedMessages());
                    return;
                  case 'settings':
                    unawaited(_showChannelSettings());
                    return;
                  case 'members':
                    if (widget.channel.isThread) {
                      unawaited(_showThreadMembers());
                    } else {
                      widget.onMembers?.call();
                    }
                    return;
                  case 'call':
                    unawaited(_startOrJoinCall());
                    return;
                  case 'threads':
                    unawaited(_showThreads());
                    return;
                }
              },
              itemBuilder: (_) => overflowItems,
            ),
          ],
        ),
        if (isDm && !systemConversation && _activeCall != null)
          _ActiveCallBanner(
            callRef: _callRef,
            busy: _callBusy,
            onJoin: _startOrJoinCall,
          ),
        if (widget.channel.isThread) _ForumPostActions(thread: widget.channel),
        Expanded(
          child: widget.channel.isForum
              ? ForumChannelView(
                  channel: widget.channel,
                  onOpenThread: (thread) => unawaited(
                    ref
                        .read(mobileControllerProvider.notifier)
                        .selectChannel(thread),
                  ),
                )
              : ChannelView(
                  key: ValueKey((widget.channel.ref, mobile.user?.ref)),
                  callActive: _activeCall != null),
        ),
      ],
    );
  }
}

final class _ThreadsSheet extends ConsumerStatefulWidget {
  const _ThreadsSheet({required this.parent, required this.onOpen});

  final KaedeChannel parent;
  final ValueChanged<KaedeChannel> onOpen;

  @override
  ConsumerState<_ThreadsSheet> createState() => _ThreadsSheetState();
}

final class _ThreadsSheetState extends ConsumerState<_ThreadsSheet> {
  List<KaedeChannel>? _active;
  List<KaedeChannel>? _archived;
  String? _error;
  var _busy = false;

  KaedeChannel? get _currentParent {
    final state = ref.read(mobileControllerProvider);
    return state.activeGuild?.channels
        .where((channel) => channel.ref == widget.parent.ref)
        .firstOrNull;
  }

  bool get _historyAvailable {
    final parent = _currentParent;
    return parent != null && canReadRetainedChannelHistory(parent);
  }

  @override
  void initState() {
    super.initState();
    unawaited(_load());
  }

  Future<void> _load() async {
    if (!_historyAvailable) return;
    try {
      final controller = ref.read(mobileControllerProvider.notifier);
      final pages = await Future.wait<ThreadPage>([
        controller.loadThreads(widget.parent.ref),
        controller.loadThreads(widget.parent.ref, archived: true),
      ]);
      if (!mounted || !_historyAvailable) return;
      setState(() {
        _active = pages[0].threads;
        _archived = pages[1].threads;
        _error = null;
      });
    } on Object catch (error) {
      if (mounted) setState(() => _error = userFacingError(error));
    }
  }

  Future<void> _create() async {
    final canPublic = canCreatePublicThread(widget.parent);
    final canPrivate = widget.parent.type == ChannelType.text &&
        canCreatePrivateThread(widget.parent);
    final name = TextEditingController();
    var private = !canPublic && canPrivate;
    final result = await showDialog<(String, bool)>(
      context: context,
      builder: (dialogContext) => StatefulBuilder(
        builder: (context, setDialogState) => AlertDialog(
          title: Text(L10n.of(context).ui_create_thread_e32ec947),
          content: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              TextField(
                controller: name,
                autofocus: true,
                maxLength: 100,
                decoration: InputDecoration(
                  labelText: L10n.of(context).ui_thread_name_f63426e8,
                  counterText: '',
                ),
              ),
              if (canPrivate && canPublic)
                SwitchListTile(
                  contentPadding: EdgeInsets.zero,
                  value: private,
                  onChanged: (value) => setDialogState(() => private = value),
                  title: Text(L10n.of(context).ui_private_thread_ac8a0e9c),
                  subtitle: Text(L10n.of(context)
                      .ui_only_invited_members_can_view_it_f640098f),
                ),
            ],
          ),
          actions: [
            ActionButton(
              kind: ActionButtonKind.text,
              onPressed: () => Navigator.pop(dialogContext),
              child: Text(L10n.of(context).ui_cancel_35afca3b),
            ),
            ValueListenableBuilder<TextEditingValue>(
              valueListenable: name,
              builder: (_, value, __) => ActionButton(
                onPressed: value.text.trim().isEmpty
                    ? null
                    : () => Navigator.pop(
                          dialogContext,
                          (value.text.trim(), private),
                        ),
                child: Text(L10n.of(context).ui_create_990de47d),
              ),
            ),
          ],
        ),
      ),
    );
    name.dispose();
    if (result == null || !mounted) return;
    setState(() => _busy = true);
    try {
      final created =
          await ref.read(mobileControllerProvider.notifier).createThread(
                parent: widget.parent,
                name: result.$1,
                type: result.$2
                    ? 12
                    : widget.parent.type == ChannelType.announcement
                        ? 10
                        : 11,
              );
      if (mounted) widget.onOpen(created);
    } on Object catch (error) {
      if (mounted) setState(() => _error = userFacingError(error));
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    final historyAvailable = ref.watch(mobileControllerProvider.select(
      (state) {
        final parent = state.activeGuild?.channels
            .where((channel) => channel.ref == widget.parent.ref)
            .firstOrNull;
        return parent != null && canReadRetainedChannelHistory(parent);
      },
    ));
    if (!historyAvailable && (_active != null || _archived != null)) {
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (mounted && !_historyAvailable) {
          setState(() {
            _active = null;
            _archived = null;
          });
        }
      });
    }
    final canCreate = canCreatePublicThread(widget.parent) ||
        (widget.parent.type == ChannelType.text &&
            canCreatePrivateThread(widget.parent));
    return SafeArea(
      child: Column(
        children: [
          Padding(
            padding: EdgeInsets.fromLTRB(20, 0, 12, 8),
            child: Row(
              children: [
                Expanded(
                  child: Text(L10n.of(context).ui_threads_23244ec6,
                      style: Theme.of(context).textTheme.headlineSmall),
                ),
                if (canCreate)
                  ActionButton(
                    onPressed: _busy ? null : _create,
                    icon: Icon(Icons.add_rounded, size: 18),
                    label: Text(L10n.of(context).ui_create_990de47d),
                  ),
              ],
            ),
          ),
          if (_error case final error?)
            Padding(
              padding: EdgeInsets.fromLTRB(20, 4, 20, 8),
              child: Text(error, style: TextStyle(color: context.kaede.danger)),
            ),
          Expanded(
            child: !historyAvailable
                ? Center(
                    child: Padding(
                      padding: EdgeInsets.all(28),
                      child: Text(
                        L10n.of(context)
                            .ui_message_history_is_unavailable_in_this_channe_088d854e,
                        textAlign: TextAlign.center,
                        style: TextStyle(color: context.kaede.muted),
                      ),
                    ),
                  )
                : _active == null || _archived == null
                    ? Center(child: CircularProgressIndicator())
                    : RefreshIndicator(
                        onRefresh: _load,
                        child: ListView(
                          padding: EdgeInsets.fromLTRB(12, 4, 12, 20),
                          children: [
                            const _ThreadSectionLabel('Active Threads'),
                            if (_active!.isEmpty)
                              ListTile(
                                title: Text(
                                    L10n.of(context)
                                        .ui_no_active_threads_76595eb1,
                                    style:
                                        TextStyle(color: context.kaede.muted)),
                              ),
                            for (final thread in _active!)
                              _ThreadBrowseRow(
                                thread: thread,
                                onOpen: () => widget.onOpen(thread),
                              ),
                            SizedBox(height: 12),
                            const _ThreadSectionLabel('Archived Threads'),
                            if (_archived!.isEmpty)
                              ListTile(
                                title: Text(
                                    L10n.of(context)
                                        .ui_no_archived_threads_383ff4c1,
                                    style:
                                        TextStyle(color: context.kaede.muted)),
                              ),
                            for (final thread in _archived!)
                              _ThreadBrowseRow(
                                thread: thread,
                                onOpen: () => widget.onOpen(thread),
                              ),
                          ],
                        ),
                      ),
          ),
        ],
      ),
    );
  }
}

final class _ThreadSectionLabel extends StatelessWidget {
  const _ThreadSectionLabel(this.label);

  final String label;

  @override
  Widget build(BuildContext context) => Padding(
        padding: EdgeInsets.fromLTRB(8, 10, 8, 4),
        child: Text(label.toUpperCase(),
            style: TextStyle(
              color: context.kaede.muted,
              fontSize: 11,
              fontWeight: FontWeight.w800,
              letterSpacing: .8,
            )),
      );
}

final class _ThreadBrowseRow extends StatelessWidget {
  const _ThreadBrowseRow({required this.thread, required this.onOpen});

  final KaedeChannel thread;
  final VoidCallback onOpen;

  @override
  Widget build(BuildContext context) => ListTile(
        leading: Icon(
            thread.locked ? Icons.lock_outline_rounded : Icons.forum_outlined),
        title: Text(thread.name ?? 'thread'),
        subtitle: Text([
          L10n.of(context)
              .ui_value0_messages_44ded9c0((thread.messageCount).toString()),
          L10n.of(context)
              .ui_value0_members_174769cf((thread.memberCount).toString()),
        ].join(' · ')),
        trailing: Icon(Icons.chevron_right_rounded),
        onTap: onOpen,
      );
}

final class _ThreadDetailsSheet extends ConsumerStatefulWidget {
  const _ThreadDetailsSheet({
    required this.thread,
    required this.onPins,
  });

  final KaedeChannel thread;
  final VoidCallback onPins;

  @override
  ConsumerState<_ThreadDetailsSheet> createState() =>
      _ThreadDetailsSheetState();
}

final class _ThreadDetailsSheetState
    extends ConsumerState<_ThreadDetailsSheet> {
  var _busy = false;
  String? _error;

  KaedeChannel? get _liveThread => liveChannelByRef(
        ref.read(mobileControllerProvider),
        widget.thread.ref,
      );

  KaedeChannel? get _parent {
    final parent = _liveThread?.parentRef;
    if (parent == null) return null;
    final state = ref.read(mobileControllerProvider);
    return liveChannelByRef(state, parent);
  }

  bool get _canManage {
    final thread = _liveThread;
    return thread != null && canManageThreads(thread);
  }

  bool get _canEdit {
    final state = ref.read(mobileControllerProvider);
    final thread = liveChannelByRef(state, widget.thread.ref);
    if (thread == null) return false;
    return canManageThreads(thread) ||
        (!thread.locked &&
            thread.ownerRef == state.user?.ref &&
            hasSendMessagesInThreads(thread));
  }

  Future<void> _run(
    Future<void> Function() action, {
    bool Function()? authorized,
    String? success,
  }) async {
    if (_busy || authorized?.call() == false) return;
    setState(() {
      _busy = true;
      _error = null;
    });
    try {
      if (authorized?.call() == false) return;
      await action();
      if (mounted && success != null) showActionFeedback(context, success);
    } on Object catch (error) {
      if (mounted) setState(() => _error = userFacingError(error));
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  Future<void> _edit() async {
    final thread = _liveThread;
    if (thread == null || !_canEdit) return;
    final canManage = _canManage;
    final forum = _parent?.isForum == true ? _parent : null;
    final name = TextEditingController(text: thread.name ?? '');
    var duration = thread.autoArchiveDuration;
    final appliedTags = thread.appliedTagIds.toSet();
    final result = await showDialog<(String, int, List<String>)>(
      context: context,
      builder: (dialogContext) => StatefulBuilder(
        builder: (context, setDialogState) => AlertDialog(
          title: Text(L10n.of(context).ui_edit_thread_d2cf424b),
          content: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              PublicEditReminder(
                controller: ref.read(mobileControllerProvider.notifier),
                channel: thread,
              ),
              TextField(
                controller: name,
                autofocus: true,
                maxLength: 100,
                decoration: InputDecoration(
                  labelText: L10n.of(context).ui_thread_name_f63426e8,
                  counterText: '',
                ),
              ),
              SizedBox(height: 12),
              DropdownButtonFormField<int>(
                initialValue: duration,
                decoration: InputDecoration(
                    labelText:
                        L10n.of(context).ui_hide_after_inactivity_04436fdb),
                items: [
                  DropdownMenuItem(
                      value: 60,
                      child: Text(L10n.of(context).ui_1_hour_0c43fb4a)),
                  DropdownMenuItem(
                      value: 1440,
                      child: Text(L10n.of(context).ui_24_hours_42929680)),
                  DropdownMenuItem(
                      value: 4320,
                      child: Text(L10n.of(context).ui_3_days_2d8e0d65)),
                  DropdownMenuItem(
                      value: 10080,
                      child: Text(L10n.of(context).ui_1_week_d0d53158)),
                ],
                onChanged: (value) =>
                    setDialogState(() => duration = value ?? duration),
              ),
              if (forum != null && forum.availableTags.isNotEmpty) ...[
                SizedBox(height: 14),
                Align(
                  alignment: Alignment.centerLeft,
                  child: Text(
                      L10n.of(context).ui_tags_value0_5_2157bb60(
                          (appliedTags.length).toString()),
                      style: TextStyle(fontWeight: FontWeight.w700)),
                ),
                SizedBox(height: 8),
                Wrap(
                  spacing: 7,
                  runSpacing: 7,
                  children: [
                    for (final tag in forum.availableTags)
                      FilterChip(
                        label: ForumTagLabel(
                          tag: tag,
                          originDomain: forum.ref.domain,
                        ),
                        selected: appliedTags.contains(tag.id),
                        onSelected: tag.moderated && !canManage
                            ? null
                            : (_) => setDialogState(() {
                                  if (!appliedTags.remove(tag.id) &&
                                      appliedTags.length < 5) {
                                    appliedTags.add(tag.id);
                                  }
                                }),
                      ),
                  ],
                ),
              ],
            ],
          ),
          actions: [
            ActionButton(
              kind: ActionButtonKind.text,
              onPressed: () => Navigator.pop(dialogContext),
              child: Text(L10n.of(context).ui_cancel_35afca3b),
            ),
            ValueListenableBuilder<TextEditingValue>(
              valueListenable: name,
              builder: (_, value, __) => SaveButton(
                hasChanges: () =>
                    value.text.trim() != (thread.name ?? '') ||
                    duration != thread.autoArchiveDuration ||
                    appliedTags.length != thread.appliedTagIds.length ||
                    !appliedTags.containsAll(thread.appliedTagIds),
                onPressed: value.text.trim().isEmpty ||
                        (forum != null &&
                            forum.flags & 16 != 0 &&
                            appliedTags.isEmpty)
                    ? null
                    : () => Navigator.pop(
                          dialogContext,
                          (
                            value.text.trim(),
                            duration,
                            appliedTags.toList(growable: false),
                          ),
                        ),
                child: Text(L10n.of(context).ui_save_4d2d5d68),
              ),
            ),
          ],
        ),
      ),
    );
    name.dispose();
    if (result == null || !_canEdit) return;
    await _run(
        () => ref
                .read(mobileControllerProvider.notifier)
                .updateThread(thread, <String, Object?>{
              'name': result.$1,
              'auto_archive_duration': result.$2,
              if (forum != null) 'applied_tag_ids': result.$3,
            }),
        authorized: () => _canEdit,
        success: 'Thread settings saved.');
  }

  Future<void> _notifications() async {
    final thread = _liveThread;
    if (thread == null) return;
    final current = thread.member?.notificationLevel ?? 'inherit';
    final selected = await showModalBottomSheet<String>(
      context: context,
      showDragHandle: true,
      builder: (sheetContext) => SafeArea(
        child: SingleChildScrollView(
          padding: EdgeInsets.fromLTRB(20, 0, 20, 20),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            mainAxisSize: MainAxisSize.min,
            children: [
              Text(L10n.of(context).ui_notifications_381d190f,
                  style: Theme.of(sheetContext).textTheme.titleLarge),
              SizedBox(height: 8),
              RadioGroup<String>(
                groupValue: current,
                onChanged: (value) {
                  if (value != null) Navigator.pop(sheetContext, value);
                },
                child: Column(
                  children: [
                    RadioListTile<String>(
                      contentPadding: EdgeInsets.zero,
                      title: Text(L10n.of(context).ui_use_default_4b479d31),
                      value: 'inherit',
                    ),
                    RadioListTile<String>(
                      contentPadding: EdgeInsets.zero,
                      title: Text(L10n.of(context).ui_all_messages_dd382488),
                      value: 'all',
                    ),
                    RadioListTile<String>(
                      contentPadding: EdgeInsets.zero,
                      title: Text(L10n.of(context).ui_only_mentions_7876db1c),
                      value: 'mentions',
                    ),
                    RadioListTile<String>(
                      contentPadding: EdgeInsets.zero,
                      title: Text(L10n.of(context).ui_nothing_2cea492a),
                      value: 'none',
                    ),
                  ],
                ),
              ),
            ],
          ),
        ),
      ),
    );
    if (selected == null || selected == current) return;
    await _run(() => ref
        .read(mobileControllerProvider.notifier)
        .setThreadNotificationLevel(thread, selected));
  }

  String _notificationLabel(String level) => switch (level) {
        'all' => 'All Messages',
        'mentions' => 'Only @mentions',
        'none' => 'Nothing',
        _ => 'Use Default',
      };

  Future<void> _delete() async {
    if (!_canManage) return;
    final confirmed = await showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        title: Text(L10n.of(context).ui_delete_thread_9f21116f),
        content: Text(L10n.of(context).ui_this_cannot_be_undone_f97155ee),
        actions: [
          ActionButton(
              kind: ActionButtonKind.text,
              onPressed: () => Navigator.pop(context, false),
              child: Text(L10n.of(context).ui_cancel_35afca3b)),
          ActionButton(
            style:
                FilledButton.styleFrom(backgroundColor: context.kaede.danger),
            onPressed: () => Navigator.pop(context, true),
            child: Text(L10n.of(context).ui_delete_5797ea6a),
          ),
        ],
      ),
    );
    if (confirmed != true || !_canManage) return;
    await _run(() async {
      final thread = _liveThread;
      if (thread == null) return;
      await ref.read(mobileControllerProvider.notifier).deleteThread(thread);
      if (mounted) Navigator.pop(context);
    }, authorized: () => _canManage);
  }

  @override
  Widget build(BuildContext context) {
    ref.watch(mobileControllerProvider.select((state) => (
          state.threads,
          state.user,
          state.e2eeActivationEnabled,
        )));
    final state = ref.read(mobileControllerProvider);
    final thread = _liveThread;
    if (thread == null) return SizedBox.shrink();
    final isPost = _parent?.isForum == true;
    final isOwner = state.user?.ref == thread.ownerRef;
    final canManage = canManageThreads(thread);
    final canEdit = canManage ||
        (!thread.locked && isOwner && hasSendMessagesInThreads(thread));
    final canReopen = !thread.locked || canManage;
    final showEncryption =
        thread.encryptionMode == 'e2ee' || state.e2eeActivationEnabled;
    return SafeArea(
      child: SingleChildScrollView(
        padding: EdgeInsets.fromLTRB(20, 0, 20, 24),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          mainAxisSize: MainAxisSize.min,
          children: [
            Text(
                isPost
                    ? L10n.of(context).ui_post_settings_09813008
                    : L10n.of(context).ui_thread_settings_122d2eee,
                style: Theme.of(context).textTheme.headlineSmall),
            SizedBox(height: 16),
            if (canReadRetainedChannelHistory(thread))
              _SettingsRow(
                icon: Icons.push_pin_outlined,
                title: L10n.of(context).ui_pins_73b7ddc5,
                subtitle: L10n.of(context)
                    .ui_messages_saved_in_this_conversation_b345454a,
                onTap: widget.onPins,
              ),
            if (canEdit)
              _SettingsRow(
                icon: Icons.edit_outlined,
                title: isPost
                    ? L10n.of(context).ui_edit_post_d6d25d05
                    : L10n.of(context).ui_edit_thread_d2cf424b,
                subtitle: thread.archived
                    ? L10n.of(context).ui_reopen_before_editing_67d5aa33
                    : L10n.of(context)
                        .ui_name_and_auto_archive_duration_98eff6a3,
                onTap: _busy || thread.archived ? null : _edit,
              ),
            _SettingsRow(
              icon: thread.followed
                  ? Icons.notifications_rounded
                  : Icons.notifications_none_rounded,
              title: thread.followed
                  ? L10n.of(context).ui_unfollow_f4a8c527
                  : L10n.of(context).ui_follow_8aad7d90,
              subtitle: thread.archived
                  ? L10n.of(context)
                      .ui_archived_threads_cannot_be_joined_or_followed_3ad2e048
                  : L10n.of(context).ui_get_updates_from_this_value0_bbdc4cde(
                      (isPost ? 'post' : 'thread').toString()),
              onTap: _busy || thread.archived
                  ? null
                  : () => _run(() => ref
                      .read(mobileControllerProvider.notifier)
                      .setThreadFollowed(thread, !thread.followed)),
            ),
            if (thread.followed)
              _SettingsRow(
                icon: Icons.notifications_outlined,
                title: L10n.of(context).ui_notifications_381d190f,
                subtitle: _notificationLabel(
                  thread.member?.notificationLevel ?? 'inherit',
                ),
                onTap: _busy || thread.archived ? null : _notifications,
              ),
            if (canEdit)
              _SettingsRow(
                icon: thread.archived
                    ? Icons.unarchive_outlined
                    : Icons.archive_outlined,
                title: thread.archived
                    ? (isPost
                        ? L10n.of(context).ui_reopen_post_bbc3bea2
                        : L10n.of(context).ui_unarchive_thread_03dc2e50)
                    : isPost && canManage
                        ? L10n.of(context).ui_close_post_976debdb
                        : L10n.of(context).ui_archive_thread_2c39724f,
                subtitle: thread.locked && thread.archived
                    ? L10n.of(context)
                        .ui_only_a_moderator_can_reopen_this_locked_threa_9d8814d8
                    : null,
                onTap: _busy || (thread.archived && !canReopen)
                    ? null
                    : () => _run(
                        () => ref
                                .read(mobileControllerProvider.notifier)
                                .updateThread(thread, <String, Object?>{
                              'archived': !thread.archived,
                              if (thread.archived && thread.locked)
                                'locked': false,
                              if (!thread.archived && isPost && canManage)
                                'locked': true,
                            }),
                        authorized: () => _canEdit),
              ),
            if (canManage)
              _SettingsRow(
                icon: thread.locked
                    ? Icons.lock_open_outlined
                    : Icons.lock_outline_rounded,
                title: thread.locked
                    ? L10n.of(context).ui_unlock_9c799975
                    : L10n.of(context).ui_lock_71b42d62,
                subtitle: thread.locked
                    ? L10n.of(context)
                        .ui_allow_members_to_send_after_reopening_3e1052a9
                    : L10n.of(context)
                        .ui_only_moderators_can_send_or_reopen_799bf41d,
                onTap: _busy
                    ? null
                    : () => _run(
                        () => ref
                                .read(mobileControllerProvider.notifier)
                                .updateThread(thread, <String, Object?>{
                              'locked': !thread.locked,
                              if (thread.locked && thread.archived)
                                'archived': false,
                            }),
                        authorized: () => _canManage),
              ),
            if (canManage && isPost)
              _SettingsRow(
                icon: thread.pinned
                    ? Icons.push_pin_rounded
                    : Icons.push_pin_outlined,
                title: thread.pinned
                    ? L10n.of(context).ui_unpin_post_c181bc75
                    : L10n.of(context).ui_pin_post_89204e56,
                subtitle: thread.archived
                    ? L10n.of(context)
                        .ui_reopen_the_post_before_pinning_it_50e13048
                    : L10n.of(context)
                        .ui_only_one_post_can_be_pinned_in_this_forum_a7b74c08,
                onTap: _busy || thread.archived
                    ? null
                    : () => _run(
                        () => ref
                                .read(mobileControllerProvider.notifier)
                                .updateThread(thread, <String, Object?>{
                              'pinned': !thread.pinned,
                            }),
                        authorized: () => _canManage),
              ),
            if (thread.type == ChannelType.privateThread && canEdit)
              SwitchListTile(
                contentPadding: EdgeInsets.zero,
                value: thread.invitable,
                onChanged: _busy || thread.archived
                    ? null
                    : (value) => _run(
                        () => ref
                                .read(mobileControllerProvider.notifier)
                                .updateThread(thread, <String, Object?>{
                              'invitable': value,
                            }),
                        authorized: () => _canEdit),
                title:
                    Text(L10n.of(context).ui_allow_members_to_invite_850ce963),
              ),
            if (showEncryption)
              _SettingsRow(
                icon: thread.encryptionMode == 'e2ee'
                    ? Icons.lock_rounded
                    : Icons.lock_open_rounded,
                iconColor: thread.encryptionMode == 'e2ee'
                    ? context.kaede.mint
                    : context.kaede.muted,
                title: L10n.of(context).ui_end_to_end_encryption_21f71771,
                subtitle: thread.encryptionMode == 'e2ee'
                    ? thread.encryptionState == 'active'
                        ? L10n.of(context)
                            .ui_active_verify_the_safety_number_4ec52ac7
                        : L10n.of(context)
                            .ui_paused_until_keys_are_activated_68f95d70
                    : L10n.of(context).ui_off_permanent_once_enabled_9ad29d71,
                onTap: _busy
                    ? null
                    : () => _showE2eeRoomSettings(
                          context,
                          ref,
                          thread,
                          canManage: canEdit,
                        ),
              ),
            if (canManage)
              _SettingsRow(
                icon: Icons.delete_outline_rounded,
                iconColor: context.kaede.danger,
                title: isPost
                    ? L10n.of(context).ui_delete_post_67a10810
                    : L10n.of(context).ui_delete_thread_76378fea,
                subtitle: L10n.of(context)
                    .ui_permanently_delete_all_messages_f3028cc2,
                onTap: _busy ? null : _delete,
              ),
            if (_error case final error?) ...[
              SizedBox(height: 12),
              Text(error, style: TextStyle(color: context.kaede.danger)),
            ],
          ],
        ),
      ),
    );
  }
}

final class _ThreadMembersSheet extends ConsumerStatefulWidget {
  const _ThreadMembersSheet({required this.thread});

  final KaedeChannel thread;

  @override
  ConsumerState<_ThreadMembersSheet> createState() =>
      _ThreadMembersSheetState();
}

final class _ThreadMembersSheetState
    extends ConsumerState<_ThreadMembersSheet> {
  final _invite = TextEditingController();
  List<ThreadMember>? _members;
  var _busy = false;
  String? _error;

  KaedeChannel? get _thread => liveChannelByRef(
        ref.read(mobileControllerProvider),
        widget.thread.ref,
      );

  @override
  void initState() {
    super.initState();
    unawaited(_load());
  }

  @override
  void dispose() {
    _invite.dispose();
    super.dispose();
  }

  Future<void> _load() async {
    try {
      final members = await ref
          .read(mobileControllerProvider.notifier)
          .repository
          .threadMembers(widget.thread.ref);
      if (mounted) setState(() => _members = members);
    } on Object catch (error) {
      if (mounted) setState(() => _error = userFacingError(error));
    }
  }

  Future<void> _add() async {
    final handle = _invite.text.trim();
    final thread = _thread;
    if (_busy ||
        handle.isEmpty ||
        thread == null ||
        !canAddThreadMember(thread)) {
      return;
    }
    setState(() {
      _busy = true;
      _error = null;
    });
    try {
      final repository = ref.read(mobileControllerProvider.notifier).repository;
      final user = await repository.lookupUser(handle);
      final current = _thread;
      if (current == null || !canAddThreadMember(current)) return;
      await repository.addThreadMember(current.ref, user.ref);
      _invite.clear();
      await _load();
    } on Object catch (error) {
      if (mounted) setState(() => _error = userFacingError(error));
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  Future<void> _remove(ThreadMember member) async {
    final state = ref.read(mobileControllerProvider);
    final thread = liveChannelByRef(state, widget.thread.ref);
    if (_busy ||
        thread == null ||
        member.userRef == state.user?.ref ||
        !canRemoveThreadMember(thread, state.user?.ref)) {
      return;
    }
    setState(() => _busy = true);
    try {
      final currentState = ref.read(mobileControllerProvider);
      final current = liveChannelByRef(currentState, widget.thread.ref);
      if (current == null ||
          !canRemoveThreadMember(current, currentState.user?.ref)) {
        return;
      }
      await ref
          .read(mobileControllerProvider.notifier)
          .repository
          .removeThreadMember(current.ref, member.userRef);
      await _load();
    } on Object catch (error) {
      if (mounted) setState(() => _error = userFacingError(error));
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    final state = ref.watch(mobileControllerProvider);
    final members = _members;
    final thread = liveChannelByRef(state, widget.thread.ref);
    if (thread == null) return SizedBox.shrink();
    final canInvite = canAddThreadMember(thread);
    final canRemove = canRemoveThreadMember(thread, state.user?.ref);
    return SafeArea(
      child: Padding(
        padding: EdgeInsets.fromLTRB(
          20,
          0,
          20,
          MediaQuery.viewInsetsOf(context).bottom + 20,
        ),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            Text(L10n.of(context).ui_thread_members_b6d96a16,
                style: Theme.of(context).textTheme.headlineSmall),
            if (canInvite) ...[
              SizedBox(height: 14),
              Row(
                children: [
                  Expanded(
                    child: TextField(
                      controller: _invite,
                      decoration: InputDecoration(
                        labelText: L10n.of(context).ui_add_member_fa100f0e,
                        hintText:
                            L10n.of(context).ui_friend_example_net_40f1e54c,
                      ),
                      onSubmitted: (_) => _add(),
                    ),
                  ),
                  SizedBox(width: 8),
                  IconButton.filled(
                    tooltip: L10n.of(context).ui_add_member_fa100f0e,
                    onPressed: _busy ? null : _add,
                    icon: Icon(Icons.person_add_alt_1_rounded),
                  ),
                ],
              ),
            ],
            if (_error case final error?) ...[
              SizedBox(height: 10),
              Text(error, style: TextStyle(color: context.kaede.danger)),
            ],
            SizedBox(height: 10),
            Expanded(
              child: members == null
                  ? Center(child: CircularProgressIndicator())
                  : members.isEmpty
                      ? Center(
                          child: Text(
                              L10n.of(context).ui_no_joined_members_35b9cdae))
                      : ListView.builder(
                          itemCount: members.length,
                          itemBuilder: (context, index) {
                            final member = members[index];
                            final profile =
                                state.userProfiles[member.userRef] ??
                                    (state.user?.ref == member.userRef
                                        ? state.user
                                        : null);
                            return ListTile(
                              leading: profile == null
                                  ? CircleAvatar(
                                      child: Icon(Icons.person_outline_rounded))
                                  : UserAvatar(user: profile, radius: 18),
                              title: Text(profile?.name ?? member.userRef.wire),
                              subtitle:
                                  profile == null ? null : Text(profile.handle),
                              trailing: canRemove &&
                                      member.userRef != state.user?.ref
                                  ? ActionButton(
                                      kind: ActionButtonKind.icon,
                                      tooltip: L10n.of(context)
                                          .ui_remove_member_89834045,
                                      onPressed:
                                          _busy ? null : () => _remove(member),
                                      icon: Icon(Icons.person_remove_outlined),
                                    )
                                  : null,
                            );
                          },
                        ),
            ),
          ],
        ),
      ),
    );
  }
}

final class _ForumPostActions extends ConsumerStatefulWidget {
  const _ForumPostActions({required this.thread});

  final KaedeChannel thread;

  @override
  ConsumerState<_ForumPostActions> createState() => _ForumPostActionsState();
}

final class _ForumPostActionsState extends ConsumerState<_ForumPostActions> {
  var _busy = false;
  String? _customEmojiKey;
  ComposerCustomEmoji? _customEmoji;

  void _resolveCustomEmoji(KaedeChannel forum, String id) {
    final key = '$id@${forum.ref.domain.value}';
    if (_customEmojiKey == key) return;
    _customEmojiKey = key;
    _customEmoji = null;
    unawaited(() async {
      try {
        final emojis = await ref
            .read(mobileControllerProvider.notifier)
            .repository
            .emojis();
        final match = composerCustomEmojis(emojis, forum)
            .where((emoji) =>
                emoji.ref.id.value == id &&
                emoji.ref.domain == forum.ref.domain)
            .firstOrNull;
        if (!mounted || _customEmojiKey != key || match == null) return;
        setState(() => _customEmoji = match);
      } on Object {
        // Keep the action disabled when the configured custom emoji is no
        // longer available instead of silently reacting with another emoji.
      }
    }());
  }

  @override
  Widget build(BuildContext context) {
    final state = ref.watch(mobileControllerProvider);
    final parentRef = widget.thread.parentRef;
    if (parentRef == null) return SizedBox.shrink();
    KaedeChannel? forum;
    for (final channel
        in state.activeGuild?.channels ?? const <KaedeChannel>[]) {
      if (channel.ref == parentRef) {
        forum = channel;
        break;
      }
    }
    if (forum?.isForum != true) return SizedBox.shrink();
    final rawEmoji = forum!.defaultReactionEmoji;
    final name = '${rawEmoji?['emoji_name'] ?? ''}'.trim();
    final id = '${rawEmoji?['emoji_id'] ?? ''}'.trim();
    if (id.isNotEmpty && name.isEmpty) _resolveCustomEmoji(forum, id);
    final configuredEmoji = id.isNotEmpty
        ? name.isNotEmpty
            ? '<:$name:$id@${forum.ref.domain.value}>'
            : _customEmoji?.token
        : name.isNotEmpty
            ? name
            : null;
    final emoji = configuredEmoji ?? '👍';
    final customRef = customEmojiRef(id, forum.ref.domain);
    final starter = widget.thread.starterMessage ?? state.messages.firstOrNull;
    return Container(
      decoration: BoxDecoration(
        border: Border(bottom: BorderSide(color: context.kaede.border)),
      ),
      padding: EdgeInsets.fromLTRB(12, 7, 12, 7),
      alignment: Alignment.centerLeft,
      child: ActionButton(
        kind: ActionButtonKind.outlined,
        onPressed: _busy ||
                widget.thread.archived ||
                starter == null ||
                (id.isNotEmpty && configuredEmoji == null)
            ? null
            : () async {
                setState(() => _busy = true);
                try {
                  await ref
                      .read(mobileControllerProvider.notifier)
                      .repository
                      .react(widget.thread.ref, starter.ref, emoji);
                } on Object catch (error) {
                  if (context.mounted) {
                    ScaffoldMessenger.of(context).showSnackBar(
                      SnackBar(content: Text(userFacingError(error))),
                    );
                  }
                } finally {
                  if (mounted) setState(() => _busy = false);
                }
              },
        icon: customRef == null
            ? Text(emoji)
            : CustomEmojiImage(
                ref: customRef,
                label: _customEmoji == null
                    ? L10n.of(context).ui_custom_emoji_317ed9c4
                    : L10n.of(context)
                        .ui_value0_2397634a((_customEmoji!.name).toString()),
                size: 18,
              ),
        label: Text(L10n.of(context).ui_react_to_post_339537a9),
      ),
    );
  }
}

/// Guild channel details: what the channel is, plus the decisions that belong
/// one level away from the transcript.
final class _ChannelDetailsSheet extends ConsumerStatefulWidget {
  const _ChannelDetailsSheet({
    required this.channel,
    required this.guild,
    required this.onPins,
  });

  final KaedeChannel channel;
  final KaedeGuild? guild;
  final VoidCallback onPins;

  @override
  ConsumerState<_ChannelDetailsSheet> createState() =>
      _ChannelDetailsSheetState();
}

final class _ChannelDetailsSheetState
    extends ConsumerState<_ChannelDetailsSheet> {
  var _busy = false;

  KaedeGuild? get _guild => widget.guild == null
      ? null
      : liveGuildByRef(
          ref.read(mobileControllerProvider),
          widget.guild!.ref,
        );

  KaedeChannel? get _channel => liveChannelByRef(
        ref.read(mobileControllerProvider),
        widget.channel.ref,
      );

  bool get _canManage {
    final state = ref.read(mobileControllerProvider);
    final guild =
        widget.guild == null ? null : liveGuildByRef(state, widget.guild!.ref);
    final channel = liveChannelByRef(state, widget.channel.ref);
    return channel != null &&
        canManageChannelSettings(guild, channel, state.user?.ref);
  }

  Future<void> _edit() async {
    final guild = _guild;
    final channel = _channel;
    if (guild == null || channel == null || !_canManage) return;
    final isOwner =
        ref.read(mobileControllerProvider).user?.ref == guild.ownerRef;
    final categories = <KaedeChannel>[
      for (final candidate in guild.channels)
        if (channelCategoryTargetEligible(candidate, isOwner: isOwner) ||
            candidate.ref == channel.parentRef)
          candidate,
    ];
    final draft = await showGuildChannelEditorSheet(
      context,
      channel: channel,
      channels: categories,
      e2eeActivationEnabled:
          ref.read(mobileControllerProvider).e2eeActivationEnabled,
      loadVoiceRegions: () => ref
          .read(mobileControllerProvider.notifier)
          .repository
          .voiceRegions(guild.ref),
    );
    if (draft == null || !mounted) return;
    final state = ref.read(mobileControllerProvider);
    final currentGuild = liveGuildByRef(state, guild.ref);
    final current = liveChannelByRef(state, channel.ref);
    final currentOwner = state.user?.ref == currentGuild?.ownerRef;
    final parentChanged = draft.parentRef != current?.parentRef;
    final parentAllowed = draft.parentRef == null ||
        currentGuild?.channels.any((candidate) =>
                candidate.ref == draft.parentRef &&
                channelCategoryTargetEligible(
                  candidate,
                  isOwner: currentOwner,
                )) ==
            true;
    if (currentGuild == null ||
        current == null ||
        !canManageChannelSettings(currentGuild, current, state.user?.ref) ||
        (parentChanged && !parentAllowed)) {
      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(
            content: Text(L10n.of(context)
                .ui_channel_permissions_changed_try_again_dfa2520f)),
      );
      return;
    }
    setState(() => _busy = true);
    try {
      final controller = ref.read(mobileControllerProvider.notifier);
      await controller.repository.updateChannel(
        currentGuild.ref,
        current.ref,
        current.version ?? '*',
        draft.json,
      );
      await controller.refreshNavigation();
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(content: Text(L10n.of(context).ui_channel_saved_abc0dbb7)),
        );
      }
    } on Object catch (error) {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(SnackBar(
          content: Text(userFacingError(
            error,
            summary: L10n.of(context).ui_could_not_save_the_channel_03e95f40,
          )),
        ));
      }
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    final state = ref.watch(mobileControllerProvider);
    final channel = liveChannelByRef(state, widget.channel.ref);
    final guild =
        widget.guild == null ? null : liveGuildByRef(state, widget.guild!.ref);
    if (channel == null) return SizedBox.shrink();
    final canManage = canManageChannelSettings(guild, channel, state.user?.ref);
    final showEncryption = !channel.isForum &&
        channel.type != ChannelType.tracker &&
        (channel.encryptionMode == 'e2ee' || state.e2eeActivationEnabled);
    final topic = channel.topic?.trim();
    return SafeArea(
      child: SingleChildScrollView(
        padding: EdgeInsets.fromLTRB(20, 0, 20, 24),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          mainAxisSize: MainAxisSize.min,
          children: [
            Row(
              children: [
                Icon(
                  _isVoiceLikeChannel(channel)
                      ? channel.type == ChannelType.stage
                          ? Icons.record_voice_over_outlined
                          : Icons.volume_up_rounded
                      : channel.type == ChannelType.announcement
                          ? Icons.campaign_rounded
                          : channel.isForum
                              ? Icons.forum_outlined
                              : channel.type == ChannelType.tracker
                                  ? Icons.view_kanban_outlined
                                  : Icons.tag_rounded,
                  color: context.kaede.muted,
                ),
                SizedBox(width: 8),
                Expanded(
                  child: Text(
                    channel.name ?? 'channel',
                    maxLines: 1,
                    overflow: TextOverflow.ellipsis,
                    style: Theme.of(context).textTheme.headlineSmall,
                  ),
                ),
              ],
            ),
            if (topic?.isNotEmpty == true) ...[
              SizedBox(height: 8),
              Text(
                topic!,
                style: TextStyle(color: context.kaede.muted, height: 1.4),
              ),
            ],
            SizedBox(height: 18),
            if (supportsPinnedMessages(channel))
              _SettingsRow(
                icon: Icons.push_pin_outlined,
                title: L10n.of(context).ui_pins_73b7ddc5,
                subtitle:
                    L10n.of(context).ui_messages_saved_in_this_channel_92ad60e8,
                onTap: widget.onPins,
              ),
            if (canManage)
              _SettingsRow(
                icon: Icons.edit_outlined,
                title: L10n.of(context).ui_edit_channel_dfb3900a,
                subtitle: L10n.of(context)
                    .ui_name_category_topic_and_slow_mode_906bd7bc,
                onTap: _busy ? null : _edit,
              ),
            if (showEncryption)
              _SettingsRow(
                icon: channel.encryptionMode == 'e2ee'
                    ? Icons.lock_rounded
                    : Icons.lock_open_rounded,
                iconColor: channel.encryptionMode == 'e2ee'
                    ? context.kaede.mint
                    : context.kaede.muted,
                title: L10n.of(context).ui_end_to_end_encryption_21f71771,
                subtitle: channel.encryptionMode == 'e2ee'
                    ? channel.encryptionState == 'active'
                        ? L10n.of(context)
                            .ui_active_verify_the_safety_number_4ec52ac7
                        : L10n.of(context)
                            .ui_paused_until_a_member_rotates_the_keys_47fd4b5f
                    : L10n.of(context).ui_off_permanent_once_enabled_9ad29d71,
                onTap: _busy
                    ? null
                    : () {
                        if (!_canManage) return;
                        _showE2eeRoomSettings(
                          context,
                          ref,
                          channel,
                          canManage: true,
                        );
                      },
              ),
            if (!canManage && !showEncryption)
              Text(
                L10n.of(context)
                    .ui_you_do_not_have_permission_to_change_this_cha_8a12d339,
                style: TextStyle(color: context.kaede.muted, fontSize: 13),
              ),
            if (guild != null && canManage)
              _SettingsRow(
                icon: Icons.tune_rounded,
                title: L10n.of(context).ui_guild_settings_33e2baed,
                subtitle: L10n.of(context)
                    .ui_roles_members_and_every_channel_d86dbc40,
                onTap: _busy
                    ? null
                    : () {
                        Navigator.pop(context);
                        Navigator.of(context).push(
                          MaterialPageRoute<void>(
                            builder: (_) => GuildManagementScreen(guild: guild),
                          ),
                        );
                      },
              ),
            if (state.developerMode) ...[
              _SettingsRow(
                icon: Icons.badge_outlined,
                title: L10n.of(context).ui_copy_channel_id_8e258228,
                subtitle: channel.ref.wire,
                onTap: () => copyDeveloperId(
                  context,
                  value: channel.ref.wire,
                  label: L10n.of(context).ui_channel_655d8a44,
                ),
              ),
              if (widget.guild case final guild?)
                _SettingsRow(
                  icon: Icons.badge_outlined,
                  title: L10n.of(context).ui_copy_server_id_d51c0888,
                  subtitle: guild.ref.wire,
                  onTap: () => copyDeveloperId(
                    context,
                    value: guild.ref.wire,
                    label: L10n.of(context).ui_server_6d7302f2,
                  ),
                ),
            ],
          ],
        ),
      ),
    );
  }
}

/// One-to-one conversation details, including the encryption decision.
final class _DirectMessageDetailsSheet extends ConsumerWidget {
  const _DirectMessageDetailsSheet({
    required this.channel,
    required this.onPins,
  });

  final KaedeChannel channel;
  final VoidCallback onPins;

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    ref.watch(mobileControllerProvider.select((state) => (
          state.dms,
          state.threads,
          state.user,
          state.e2eeActivationEnabled,
        )));
    final state = ref.read(mobileControllerProvider);
    var current = channel;
    for (final candidate in state.dms) {
      if (candidate.ref == channel.ref) {
        current = candidate;
        break;
      }
    }
    final recipient = current.recipients.isEmpty
        ? null
        : current.recipients.firstWhere(
            (user) => user.ref != state.user?.ref,
            orElse: () => current.recipients.first,
          );
    final showEncryption = !current.recipients.any((user) => user.isSystem) &&
        (current.encryptionMode == 'e2ee' || state.e2eeActivationEnabled);
    return SafeArea(
      child: SingleChildScrollView(
        padding: EdgeInsets.fromLTRB(20, 0, 20, 24),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          mainAxisSize: MainAxisSize.min,
          children: [
            Text(
              L10n.of(context).ui_conversation_settings_7d66c7d7,
              style: Theme.of(context).textTheme.headlineSmall,
            ),
            SizedBox(height: 16),
            _SettingsRow(
              icon: Icons.push_pin_outlined,
              title: L10n.of(context).ui_pins_73b7ddc5,
              subtitle: L10n.of(context)
                  .ui_messages_saved_in_this_conversation_b345454a,
              onTap: onPins,
            ),
            if (recipient != null)
              _SettingsRow(
                icon: Icons.person_outline_rounded,
                title: recipient.name,
                subtitle: recipient.handle,
                onTap: () => showUserProfile(
                  context,
                  recipient,
                  ref
                      .read(mobileControllerProvider.notifier)
                      .presenceFor(recipient),
                ),
              ),
            if (showEncryption)
              _SettingsRow(
                icon: current.encryptionMode == 'e2ee'
                    ? Icons.lock_rounded
                    : Icons.lock_open_rounded,
                iconColor: current.encryptionMode == 'e2ee'
                    ? context.kaede.mint
                    : context.kaede.muted,
                title: L10n.of(context).ui_end_to_end_encryption_21f71771,
                subtitle: current.encryptionMode == 'e2ee'
                    ? current.encryptionState == 'active'
                        ? L10n.of(context)
                            .ui_active_verify_the_safety_number_4ec52ac7
                        : L10n.of(context).ui_paused_until_keys_rotate_a126d4c8
                    : L10n.of(context).ui_off_permanent_once_enabled_9ad29d71,
                onTap: () => _showE2eeRoomSettings(
                  context,
                  ref,
                  current,
                  canManage: true,
                ),
              ),
            if (current.encryptionMode == 'e2ee')
              _SettingsRow(
                icon: Icons.apps_outlined,
                title: L10n.of(context).ui_apps_in_this_conversation_9f084fd7,
                subtitle: L10n.of(context)
                    .ui_review_consent_devices_and_history_access_4c180a43,
                onTap: () => _showDmBotE2eeParticipation(context, ref, current),
              ),
          ],
        ),
      ),
    );
  }
}

/// Row used by the settings sheets: icon, title, supporting line, chevron.
final class _SettingsRow extends StatelessWidget {
  const _SettingsRow({
    required this.icon,
    required this.title,
    required this.onTap,
    this.subtitle,
    this.iconColor,
    this.wrapText = false,
  });

  final IconData icon;
  final String title;
  final String? subtitle;
  final VoidCallback? onTap;
  final Color? iconColor;
  final bool wrapText;

  @override
  Widget build(BuildContext context) => Padding(
        padding: EdgeInsets.only(bottom: 8),
        child: Material(
          color: context.kaede.raised,
          borderRadius: BorderRadius.circular(KaedeRadius.medium),
          child: InkWell(
            onTap: onTap,
            borderRadius: BorderRadius.circular(KaedeRadius.medium),
            child: Container(
              padding: EdgeInsets.fromLTRB(14, 12, 10, 12),
              decoration: BoxDecoration(
                borderRadius: BorderRadius.circular(KaedeRadius.medium),
                border: Border.all(color: context.kaede.border),
              ),
              child: Row(
                children: [
                  Icon(icon, size: 19, color: iconColor ?? context.kaede.muted),
                  SizedBox(width: 12),
                  Expanded(
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Text(
                          title,
                          maxLines: wrapText ? null : 1,
                          overflow: wrapText
                              ? TextOverflow.visible
                              : TextOverflow.ellipsis,
                          style: TextStyle(
                            fontWeight: FontWeight.w600,
                            fontSize: 14.5,
                          ),
                        ),
                        if (subtitle case final detail?)
                          Text(
                            detail,
                            maxLines: wrapText ? null : 2,
                            style: TextStyle(
                              color: context.kaede.muted,
                              fontSize: 12,
                              height: 1.3,
                            ),
                          ),
                      ],
                    ),
                  ),
                  Icon(Icons.chevron_right_rounded, color: context.kaede.muted),
                ],
              ),
            ),
          ),
        ),
      );
}

final class _PinnedMessagesSheet extends ConsumerStatefulWidget {
  const _PinnedMessagesSheet({required this.channel});

  final KaedeChannel channel;

  @override
  ConsumerState<_PinnedMessagesSheet> createState() =>
      _PinnedMessagesSheetState();
}

final class _PinnedMessagesSheetState
    extends ConsumerState<_PinnedMessagesSheet> {
  List<KaedeMessage> _messages = const [];
  final _unpinning = <EntityRef>{};
  StreamSubscription<Map<String, Object?>>? _pinSubscription;
  var _loading = true;
  String? _error;

  KaedeChannel? get _currentChannel => liveChannelByRef(
        ref.read(mobileControllerProvider),
        widget.channel.ref,
      );

  bool get _canManage {
    final channel = _currentChannel;
    return channel != null && canPinMessages(channel);
  }

  bool get _historyAvailable {
    final channel = _currentChannel;
    return channel?.ref == widget.channel.ref &&
        canReadRetainedChannelHistory(channel!);
  }

  @override
  void initState() {
    super.initState();
    _pinSubscription =
        ref.read(mobileControllerProvider.notifier).pinEvents.listen((event) {
      if (event['channel_id'] == widget.channel.ref.id.value &&
          event['channel_domain'] == widget.channel.ref.domain.value) {
        unawaited(_load());
      }
    });
    unawaited(_load());
  }

  @override
  void dispose() {
    unawaited(_pinSubscription?.cancel());
    super.dispose();
  }

  Future<void> _load() async {
    if (!_historyAvailable) {
      if (mounted) {
        setState(() {
          _messages = const [];
          _loading = false;
          _error = null;
        });
      }
      return;
    }
    setState(() {
      _loading = true;
      _error = null;
    });
    try {
      final controller = ref.read(mobileControllerProvider.notifier);
      var messages = await controller.repository.pins(widget.channel.ref);
      if (widget.channel.encryptionMode == 'e2ee') {
        messages = await (await controller.e2eeClient())
            .decryptMessages(widget.channel, messages);
      }
      if (!_historyAvailable) return;
      messages.sort((a, b) =>
          (b.pinnedAt ?? b.createdAt).compareTo(a.pinnedAt ?? a.createdAt));
      if (mounted) setState(() => _messages = List.unmodifiable(messages));
    } on Object catch (error) {
      if (mounted) {
        setState(() => _error = userFacingError(
              error,
              summary:
                  L10n.of(context).ui_could_not_load_pinned_messages_a7b04fe7,
            ));
      }
    } finally {
      if (mounted) setState(() => _loading = false);
    }
  }

  Future<void> _jump(KaedeMessage message) async {
    if (!_historyAvailable) return;
    Navigator.of(context).pop();
    await ref
        .read(mobileControllerProvider.notifier)
        .jumpToMessage(message.ref, expectedChannel: widget.channel.ref);
  }

  Future<void> _unpin(KaedeMessage message) async {
    if (!_historyAvailable || !_canManage || _unpinning.contains(message.ref)) {
      return;
    }
    final confirmed = await showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        title: Text(L10n.of(context).ui_remove_this_pin_09a4d331),
        content: Text(L10n.of(context)
            .ui_the_message_will_remain_in_the_conversation_59e103da),
        actions: [
          ActionButton(
            kind: ActionButtonKind.text,
            onPressed: () => Navigator.pop(context, false),
            child: Text(L10n.of(context).ui_cancel_35afca3b),
          ),
          ActionButton(
            onPressed: () => Navigator.pop(context, true),
            child: Text(L10n.of(context).ui_remove_pin_49a985ee),
          ),
        ],
      ),
    );
    if (confirmed != true || !mounted || !_historyAvailable || !_canManage) {
      return;
    }
    setState(() {
      _unpinning.add(message.ref);
      _error = null;
    });
    try {
      if (!_historyAvailable || !_canManage) return;
      await ref
          .read(mobileControllerProvider.notifier)
          .setMessagePinned(message, false);
      if (mounted) {
        setState(() => _messages = List.unmodifiable(
              _messages.where((item) => item.ref != message.ref),
            ));
      }
    } on Object catch (error) {
      if (mounted) {
        setState(() => _error = userFacingError(
              error,
              summary:
                  L10n.of(context).ui_could_not_unpin_that_message_6b3dae65,
            ));
      }
    } finally {
      if (mounted) setState(() => _unpinning.remove(message.ref));
    }
  }

  @override
  Widget build(BuildContext context) {
    final authority = ref.watch(mobileControllerProvider.select((state) {
      final channel = liveChannelByRef(state, widget.channel.ref);
      return (
        history: channel != null &&
            state.activeChannel?.ref == channel.ref &&
            canReadRetainedChannelHistory(channel),
        canManage: channel != null && canPinMessages(channel),
      );
    }));
    final historyAvailable = authority.history;
    final canManage = authority.canManage;
    if (!historyAvailable && _messages.isNotEmpty) {
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (mounted && !_historyAvailable) setState(() => _messages = const []);
      });
    }
    return SafeArea(
      child: SizedBox(
        height: MediaQuery.sizeOf(context).height * .72,
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            Padding(
              padding: EdgeInsets.fromLTRB(20, 2, 8, 12),
              child: Row(
                children: [
                  Icon(Icons.push_pin_rounded),
                  SizedBox(width: 10),
                  Expanded(
                    child: Text(
                      L10n.of(context).ui_pinned_messages_c56c8a9d,
                      style: TextStyle(
                        fontSize: 20,
                        fontWeight: FontWeight.w800,
                      ),
                    ),
                  ),
                  ActionButton(
                    kind: ActionButtonKind.icon,
                    tooltip: L10n.of(context).ui_close_cd86acc3,
                    onPressed: () => Navigator.pop(context),
                    icon: Icon(Icons.close_rounded),
                  ),
                ],
              ),
            ),
            if (_error case final error?)
              Material(
                color: Theme.of(context).colorScheme.errorContainer,
                child: Padding(
                  padding: EdgeInsets.fromLTRB(16, 8, 8, 8),
                  child: Row(
                    children: [
                      Expanded(child: Text(error)),
                      ActionButton(
                          kind: ActionButtonKind.text,
                          onPressed: _load,
                          child: Text(L10n.of(context).ui_retry_8036af59)),
                    ],
                  ),
                ),
              ),
            Expanded(
              child: !historyAvailable
                  ? Center(
                      child: Padding(
                        padding: EdgeInsets.all(28),
                        child: Text(
                          L10n.of(context)
                              .ui_message_history_is_unavailable_in_this_channe_088d854e,
                          textAlign: TextAlign.center,
                          style: TextStyle(color: context.kaede.muted),
                        ),
                      ),
                    )
                  : _loading
                      ? Center(child: CircularProgressIndicator())
                      : _error != null && _messages.isEmpty
                          ? Center(
                              child: Padding(
                                padding: EdgeInsets.all(28),
                                child: Text(
                                  L10n.of(context)
                                      .ui_pinned_messages_are_unavailable_right_now_f7c1934b,
                                  textAlign: TextAlign.center,
                                  style: TextStyle(color: context.kaede.muted),
                                ),
                              ),
                            )
                          : _messages.isEmpty
                              ? const _EmptyPinnedMessages()
                              : ListView.separated(
                                  padding: EdgeInsets.fromLTRB(12, 8, 12, 20),
                                  itemCount: _messages.length,
                                  separatorBuilder: (_, __) =>
                                      SizedBox(height: 8),
                                  itemBuilder: (context, index) {
                                    final message = _messages[index];
                                    final author = message.author?.name ??
                                        message.authorRef.wire;
                                    final content = message.content?.trim();
                                    final preview = content?.isNotEmpty == true
                                        ? content!
                                        : message.attachments.isNotEmpty
                                            ? '${message.attachments.length} attachment${message.attachments.length == 1 ? '' : 's'}'
                                            : 'Message';
                                    return Card(
                                      margin: EdgeInsets.zero,
                                      child: ListTile(
                                        key: ValueKey(
                                            'pinned-${message.ref.wire}'),
                                        onTap: () => _jump(message),
                                        onLongPress: canManage &&
                                                !_unpinning
                                                    .contains(message.ref)
                                            ? () => _unpin(message)
                                            : null,
                                        title: Text(
                                          author,
                                          maxLines: 1,
                                          overflow: TextOverflow.ellipsis,
                                          style: TextStyle(
                                            fontWeight: FontWeight.w700,
                                          ),
                                        ),
                                        subtitle: Text(
                                          preview,
                                          maxLines: 3,
                                          overflow: TextOverflow.ellipsis,
                                        ),
                                        trailing: canManage
                                            ? ActionButton(
                                                kind: ActionButtonKind.icon,
                                                tooltip: L10n.of(context)
                                                    .ui_unpin_message_122b93fa,
                                                onPressed: _unpinning
                                                        .contains(message.ref)
                                                    ? null
                                                    : () => _unpin(message),
                                                icon: _unpinning
                                                        .contains(message.ref)
                                                    ? SizedBox.square(
                                                        dimension: 18,
                                                        child:
                                                            CircularProgressIndicator(
                                                          strokeWidth: 2,
                                                        ),
                                                      )
                                                    : Icon(Icons.close_rounded),
                                              )
                                            : Icon(Icons.chevron_right_rounded),
                                      ),
                                    );
                                  },
                                ),
            ),
          ],
        ),
      ),
    );
  }
}

final class _EmptyPinnedMessages extends StatelessWidget {
  const _EmptyPinnedMessages();

  @override
  Widget build(BuildContext context) => Center(
        child: Padding(
          padding: EdgeInsets.all(28),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              Icon(Icons.push_pin_outlined,
                  size: 38, color: context.kaede.muted),
              SizedBox(height: 12),
              Text(
                L10n.of(context).ui_no_pinned_messages_yet_e7f59500,
                style: TextStyle(fontWeight: FontWeight.w700),
              ),
              SizedBox(height: 5),
              Text(
                L10n.of(context)
                    .ui_pinned_messages_stay_easy_to_find_here_714814f4,
                textAlign: TextAlign.center,
                style: TextStyle(color: context.kaede.muted),
              ),
            ],
          ),
        ),
      );
}

final class _ActiveCallBanner extends ConsumerWidget {
  const _ActiveCallBanner({
    required this.callRef,
    required this.busy,
    required this.onJoin,
  });

  final EntityRef? callRef;
  final bool busy;
  final Future<void> Function() onJoin;

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final activeCallRef = callRef;
    if (activeCallRef == null) return const SizedBox.shrink();
    final incomingCall = ref.watch(
      mobileControllerProvider.select((state) => state.incomingCall),
    );
    if (incomingCall?.call == activeCallRef) return const SizedBox.shrink();
    final voice = ref.watch(voiceSessionProvider);
    if (voice.joined && voice.callRef == activeCallRef) {
      return const SizedBox.shrink();
    }
    return Material(
      color: Theme.of(context).colorScheme.surfaceContainerLow,
      child: Padding(
        padding: const EdgeInsets.fromLTRB(14, 8, 12, 8),
        child: Row(
          children: [
            Icon(Icons.call_rounded, color: context.kaede.mint, size: 20),
            const SizedBox(width: 10),
            const Expanded(
              child: Text(
                'Call in progress',
                maxLines: 1,
                overflow: TextOverflow.ellipsis,
                style: TextStyle(fontWeight: FontWeight.w700),
              ),
            ),
            const SizedBox(width: 8),
            FilledButton.tonalIcon(
              onPressed: busy ? null : () => unawaited(onJoin()),
              icon: busy
                  ? const SizedBox.square(
                      dimension: 15,
                      child: CircularProgressIndicator(strokeWidth: 2),
                    )
                  : const Icon(Icons.call_rounded, size: 17),
              label: Text(L10n.of(context).ui_join_call_a0c061ab),
            ),
          ],
        ),
      ),
    );
  }
}

final class _DmCallRoom extends ConsumerStatefulWidget {
  const _DmCallRoom({required this.channel, required this.callRef});

  final KaedeChannel channel;
  final EntityRef callRef;

  @override
  ConsumerState<_DmCallRoom> createState() => _DmCallRoomState();
}

final class _DmCallRoomState extends ConsumerState<_DmCallRoom> {
  StreamSubscription<Map<String, Object?>>? _callEventsSubscription;
  var _closing = false;

  @override
  void initState() {
    super.initState();
    _callEventsSubscription = ref
        .read(mobileControllerProvider.notifier)
        .callEvents
        .listen(_onCallEvent);
  }

  @override
  void dispose() {
    unawaited(_callEventsSubscription?.cancel());
    super.dispose();
  }

  void _onCallEvent(Map<String, Object?> event) {
    if (!mounted || _closing) return;
    final id = '${event['id'] ?? ''}';
    final domain = '${event['authority_domain'] ?? ''}';
    if (id != widget.callRef.id.value ||
        domain != widget.callRef.domain.value) {
      return;
    }
    if (event['type'] == 'CALL_END' || event['state'] == 'ended') {
      _closeRoom();
    }
  }

  void _closeRoom({String? notice}) {
    if (!mounted || _closing) return;
    _closing = true;
    final messenger = ScaffoldMessenger.maybeOf(context);
    if (Navigator.of(context).canPop()) {
      Navigator.of(context).pop();
    }
    if (notice != null && messenger != null) {
      messenger.showSnackBar(SnackBar(content: Text(notice)));
    }
  }

  Future<void> _leaveCall() async {
    if (_closing) return;
    _closing = true;
    await ref.read(voiceSessionProvider).leave();
    try {
      await ref
          .read(mobileControllerProvider.notifier)
          .repository
          .callAction(widget.callRef, 'leave');
    } on KaedeException catch (error) {
      if (error.code != 'CALL_NOT_FOUND' && mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(content: Text(userFacingError(error))),
        );
      }
    } on Object catch (error) {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(content: Text(userFacingError(error))),
        );
      }
    } finally {
      if (mounted && Navigator.of(context).canPop()) {
        Navigator.of(context).pop();
      }
    }
  }

  @override
  Widget build(BuildContext context) {
    final endedCallRef = ref.watch(
      voiceSessionProvider.select((session) => session.endedCallRef),
    );
    if (!_closing && endedCallRef == widget.callRef) {
      WidgetsBinding.instance.addPostFrameCallback((_) {
        _closeRoom(notice: 'This call has ended.');
      });
    }
    return Scaffold(
      backgroundColor: VoiceUiPalette.of(context).canvas,
      body: VoiceRoom(
        channel: widget.channel,
        callRef: widget.callRef,
        onMinimize: () => Navigator.of(context).pop(),
        onOpenChat: () => Navigator.of(context).pop(),
        onLeaveCall: _leaveCall,
      ),
    );
  }
}

final class _GroupDmSettings extends ConsumerStatefulWidget {
  const _GroupDmSettings({
    required this.channel,
    required this.onPins,
    required this.renameOnly,
  });

  final KaedeChannel channel;
  final VoidCallback onPins;
  final bool renameOnly;

  @override
  ConsumerState<_GroupDmSettings> createState() => _GroupDmSettingsState();
}

final class _GroupDmSettingsState extends ConsumerState<_GroupDmSettings> {
  late final TextEditingController _name;
  final _invite = TextEditingController();
  var _busy = false;
  String? _error;

  @override
  void initState() {
    super.initState();
    _name = TextEditingController(text: widget.channel.name ?? '');
    if (widget.renameOnly) {
      _name.selection =
          TextSelection(baseOffset: 0, extentOffset: _name.text.length);
    }
  }

  @override
  void dispose() {
    _name.dispose();
    _invite.dispose();
    super.dispose();
  }

  Future<void> _run(Future<void> Function() action) async {
    if (_busy) return;
    setState(() {
      _busy = true;
      _error = null;
    });
    try {
      final controller = ref.read(mobileControllerProvider.notifier);
      await action();
      await controller.refreshNavigation();
    } on Object catch (error) {
      if (mounted) setState(() => _error = userFacingError(error));
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  Future<void> _saveName(KaedeChannel channel) async {
    final name = _name.text.trim();
    if (_busy || name == (channel.name ?? '')) return;
    await _run(() async {
      await ref
          .read(mobileControllerProvider.notifier)
          .repository
          .renameGroupDm(channel.ref, name.isEmpty ? null : name);
    });
    if (!mounted || _error != null) return;
    showActionFeedback(context, L10n.current.conversation_name_saved);
    if (widget.renameOnly && ModalRoute.of(context)?.isCurrent == true) {
      Navigator.of(context).pop();
    }
  }

  Future<void> _addMember(KaedeChannel channel) async {
    final handle = _invite.text.trim();
    if (_busy || handle.isEmpty) return;
    await _run(() async {
      await ref
          .read(mobileControllerProvider.notifier)
          .repository
          .addGroupDmMember(channel.ref, handle);
      if (mounted) _invite.clear();
    });
  }

  Widget _editor({
    required TextEditingController controller,
    required InputDecoration decoration,
    required String action,
    required bool Function() canSubmit,
    required Future<void> Function() submit,
    int? maxLength,
  }) {
    final field = TextField(
      controller: controller,
      autofocus: widget.renameOnly,
      enabled: !_busy,
      maxLength: maxLength,
      textInputAction: TextInputAction.done,
      onSubmitted: (_) => submit(),
      decoration: decoration,
    );
    final button = ListenableBuilder(
      listenable: controller,
      builder: (context, _) => AsyncAction(
        onAction: _busy || !canSubmit() ? null : submit,
        builder: (context, run, busy) => FilledButton(
          onPressed: run,
          style: FilledButton.styleFrom(
            minimumSize: const Size(88, 50),
            padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 10),
            disabledBackgroundColor: context.kaede.raised,
            disabledForegroundColor: context.kaede.muted,
            side: run == null ? BorderSide(color: context.kaede.border) : null,
          ),
          child: busy ? const ActionProgress() : Text(action),
        ),
      ),
    );
    return LayoutBuilder(builder: (context, constraints) {
      if (constraints.maxWidth < 270 ||
          MediaQuery.textScalerOf(context).scale(14) > 18) {
        return Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [field, const SizedBox(height: 8), button],
        );
      }
      return Row(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [Expanded(child: field), const SizedBox(width: 10), button],
      );
    });
  }

  Widget _nameEditor(KaedeChannel channel) => _editor(
        controller: _name,
        maxLength: 100,
        decoration: InputDecoration(
          labelText: L10n.of(context).ui_group_name_1f8de81f,
          counterText: '',
          errorText: widget.renameOnly ? _error : null,
          errorMaxLines: 3,
        ),
        action: L10n.of(context).ui_save_4d2d5d68,
        canSubmit: () => _name.text.trim() != (channel.name ?? ''),
        submit: () => _saveName(channel),
      );

  Future<void> _leaveGroup(KaedeChannel channel) async {
    if (_busy) return;
    final strings = L10n.of(context);
    final confirmed = await showSettingsConfirmation(
      context,
      title: strings.ui_leave_group_f299bc23,
      message: strings.confirmLeaveGroup(channel.groupDmTitle(
          ref.read(mobileControllerProvider).user,
          emptyTitle: L10n.current.group_conversation_title)),
      actionLabel: strings.ui_leave_group_f299bc23,
    );
    if (!mounted || !confirmed) return;
    await _run(() async {
      await ref
          .read(mobileControllerProvider.notifier)
          .repository
          .leaveGroupDm(channel.ref);
      if (mounted && ModalRoute.of(context)?.isCurrent == true) {
        Navigator.of(context).pop();
      }
    });
  }

  Future<void> _removeMember(KaedeChannel channel, KaedeUser member) async {
    if (_busy) return;
    final strings = L10n.of(context);
    final confirmed = await showSettingsConfirmation(
      context,
      title: strings.ui_remove_member_89834045,
      message: strings.confirmRemoveGroupMember(member.name),
      actionLabel: strings.ui_remove_member_89834045,
    );
    if (!mounted || !confirmed) return;
    await _run(() => ref
        .read(mobileControllerProvider.notifier)
        .repository
        .removeGroupDmMember(channel.ref, member.ref));
  }

  @override
  Widget build(BuildContext context) {
    ref.watch(mobileControllerProvider.select((state) => (
          state.dms,
          state.user,
          state.e2eeActivationEnabled,
        )));
    final mobile = ref.read(mobileControllerProvider);
    var channel = widget.channel;
    for (final candidate in mobile.dms) {
      if (candidate.ref == widget.channel.ref) {
        channel = candidate;
        break;
      }
    }
    if (widget.renameOnly) {
      return SafeArea(
        child: SingleChildScrollView(
          padding: EdgeInsets.fromLTRB(
            20,
            24,
            20,
            MediaQuery.viewInsetsOf(context).bottom + 20,
          ),
          child: _nameEditor(channel),
        ),
      );
    }
    final current = mobile.user;
    final isOwner = current?.ref == channel.ownerRef;
    return SafeArea(
      child: Padding(
        padding: EdgeInsets.fromLTRB(
          20,
          6,
          20,
          MediaQuery.viewInsetsOf(context).bottom + 20,
        ),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            Row(
              children: [
                Expanded(
                  child: Text(
                    L10n.of(context).ui_group_settings_f4ca53a9,
                    style: Theme.of(context).textTheme.headlineSmall,
                  ),
                ),
                const CloseButton(),
              ],
            ),
            Flexible(
              child: ListView(
                shrinkWrap: true,
                padding: EdgeInsets.zero,
                children: [
                  SizedBox(height: 4),
                  Text(
                    L10n.of(context)
                        .ui_value0_members_anyone_can_add_a_friend_6278ff7a(
                            (channel.recipients.length + 1).toString()),
                    style: TextStyle(
                      color: context.kaede.muted,
                      fontSize: 12.5,
                    ),
                  ),
                  SizedBox(height: 20),
                  _nameEditor(channel),
                  const SizedBox(height: 20),
                  _SettingsRow(
                    wrapText: true,
                    icon: Icons.push_pin_outlined,
                    title: L10n.of(context).ui_pins_73b7ddc5,
                    subtitle: L10n.of(context)
                        .ui_messages_saved_in_this_conversation_b345454a,
                    onTap: _busy ? null : widget.onPins,
                  ),
                  if (channel.encryptionMode == 'e2ee' ||
                      mobile.e2eeActivationEnabled) ...[
                    _SettingsRow(
                      wrapText: true,
                      icon: channel.encryptionMode == 'e2ee'
                          ? Icons.lock_rounded
                          : Icons.lock_open_rounded,
                      iconColor: channel.encryptionMode == 'e2ee'
                          ? context.kaede.mint
                          : null,
                      title: L10n.of(context).ui_end_to_end_encryption_21f71771,
                      subtitle: channel.encryptionMode == 'e2ee'
                          ? channel.encryptionState == 'active'
                              ? L10n.of(context).ui_active_1f89134f
                              : L10n.of(context)
                                  .ui_paused_until_keys_rotate_a126d4c8
                          : L10n.of(context)
                              .ui_optional_review_the_tradeoffs_before_enabling_d453c0a6,
                      onTap: _busy
                          ? null
                          : () => _showE2eeRoomSettings(
                                context,
                                ref,
                                channel,
                                canManage: isOwner,
                              ),
                    ),
                    if (channel.encryptionMode == 'e2ee')
                      _SettingsRow(
                        wrapText: true,
                        icon: Icons.apps_outlined,
                        title: L10n.of(context)
                            .ui_apps_in_this_conversation_9f084fd7,
                        subtitle: L10n.of(context)
                            .ui_review_each_member_s_consent_and_app_devices_db108ab1,
                        onTap: _busy
                            ? null
                            : () => _showDmBotE2eeParticipation(
                                  context,
                                  ref,
                                  channel,
                                ),
                      ),
                  ],
                  SizedBox(height: 20),
                  Text(
                    L10n.of(context).ui_members_4ffd31b0,
                    style: TextStyle(
                      color: context.kaede.muted,
                      fontSize: 11,
                      fontWeight: FontWeight.w800,
                      letterSpacing: .9,
                    ),
                  ),
                  const SizedBox(height: 12),
                  _editor(
                    controller: _invite,
                    decoration: InputDecoration(
                      labelText: L10n.of(context).ui_add_a_friend_829f4dad,
                      hintText: L10n.of(context).ui_friend_example_net_40f1e54c,
                    ),
                    action: L10n.of(context).ui_add_9dc3aa14,
                    canSubmit: () => _invite.text.trim().isNotEmpty,
                    submit: () => _addMember(channel),
                  ),
                  SizedBox(height: 4),
                  if (current != null)
                    ListTile(
                      contentPadding: EdgeInsets.zero,
                      leading: UserAvatar(
                        user: current,
                        radius: 18,
                        ringColor: context.kaede.panel,
                      ),
                      title: Text(current.name),
                      subtitle: Text(L10n.of(context).ui_you_b5bdd13c),
                      trailing: current.ref == channel.ownerRef
                          ? Chip(
                              label: Text(L10n.of(context).ui_owner_9b22be74))
                          : null,
                    ),
                  for (final member in channel.recipients)
                    ListTile(
                      contentPadding: EdgeInsets.zero,
                      leading: UserAvatar(
                        user: member,
                        radius: 18,
                        presence: mobile.presenceByUser[member.ref] ??
                            member.presence,
                        ringColor: context.kaede.panel,
                      ),
                      title: Text(member.name),
                      subtitle: Text(member.handle),
                      onTap: () => showUserProfile(
                        context,
                        member,
                        mobile.presenceByUser[member.ref] ?? member.presence,
                        onOpenChat: () => Navigator.of(context).pop(),
                      ),
                      trailing: member.ref == channel.ownerRef
                          ? Chip(
                              label: Text(L10n.of(context).ui_owner_9b22be74))
                          : isOwner
                              ? ActionButton(
                                  kind: ActionButtonKind.icon,
                                  tooltip: L10n.of(context)
                                      .ui_remove_member_89834045,
                                  onPressed: _busy
                                      ? null
                                      : () => _removeMember(channel, member),
                                  icon: Icon(Icons.person_remove_outlined),
                                )
                              : null,
                    ),
                  if (_error case final error?)
                    Padding(
                      padding: EdgeInsets.only(top: 10),
                      child: Container(
                        padding: EdgeInsets.all(12),
                        decoration: BoxDecoration(
                          color: context.kaede.dangerSoft,
                          borderRadius:
                              BorderRadius.circular(KaedeRadius.medium),
                        ),
                        child: Text(
                          error,
                          style: TextStyle(
                            color: context.kaede.danger,
                            fontSize: 13,
                          ),
                        ),
                      ),
                    ),
                  SizedBox(height: 16),
                  ActionButton(
                    kind: ActionButtonKind.outlined,
                    style: OutlinedButton.styleFrom(
                      foregroundColor: context.kaede.danger,
                      side: BorderSide(color: context.kaede.dangerSoft),
                    ),
                    onPressed: _busy ? null : () => _leaveGroup(channel),
                    icon: Icon(Icons.logout_rounded),
                    label: Text(L10n.of(context).ui_leave_group_f299bc23),
                  ),
                ],
              ),
            ),
          ],
        ),
      ),
    );
  }
}

/// The member list as its own route.
///
/// It used to be a third page of the shell's page view, which meant leftward
/// drags were shared between it and swipe-to-reply. Pushing it instead leaves
/// the conversation pane with one gesture per direction.
final class _GuildMemberRoute extends ConsumerWidget {
  const _GuildMemberRoute({required this.guild});

  final KaedeGuild guild;

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final state = ref.watch(mobileControllerProvider);
    final live = liveGuildByRef(state, guild.ref);
    if (live == null || !canViewGuildMemberRoster(live, state.user?.ref)) {
      return Scaffold(
        appBar: AppBar(title: Text(L10n.of(context).ui_members_ed3c96b0)),
        body: MemberListNavigation(
          child: Center(
            child: Text(L10n.of(context)
                .ui_the_member_list_is_no_longer_available_5902875d),
          ),
        ),
      );
    }
    return Scaffold(
      body: MemberListNavigation(
        child: _GuildMemberPane(
          guild: live,
          onBack: () => Navigator.of(context).pop(),
        ),
      ),
    );
  }
}

/// Keeps member controls clear of system UI and lets a right swipe go back.
final class MemberListNavigation extends StatefulWidget {
  const MemberListNavigation({required this.child, super.key});

  final Widget child;

  @override
  State<MemberListNavigation> createState() => _MemberListNavigationState();
}

final class _MemberListNavigationState extends State<MemberListNavigation> {
  double _dragDistance = 0;

  @override
  Widget build(BuildContext context) => SafeArea(
        bottom: false,
        child: GestureDetector(
          behavior: HitTestBehavior.opaque,
          onHorizontalDragStart: (_) => _dragDistance = 0,
          onHorizontalDragUpdate: (details) =>
              _dragDistance += details.primaryDelta ?? 0,
          onHorizontalDragEnd: (details) {
            if ((_dragDistance >= 72 ||
                    (_dragDistance > 0 &&
                        (details.primaryVelocity ?? 0) >= 500)) &&
                ModalRoute.of(context)?.isCurrent == true) {
              Navigator.of(context).maybePop();
            }
          },
          child: widget.child,
        ),
      );
}

final class _GuildMemberPane extends ConsumerStatefulWidget {
  const _GuildMemberPane({required this.guild, required this.onBack});

  final KaedeGuild guild;
  final VoidCallback onBack;

  @override
  ConsumerState<_GuildMemberPane> createState() => _GuildMemberPaneState();
}

final class _GuildMemberPaneState extends ConsumerState<_GuildMemberPane> {
  List<GuildMember>? _members;
  String? _error;
  var _partial = false;
  bool _openingDm = false;
  EntityRef? _rosterRequestedFor;

  Future<void> _messageMember(KaedeUser user) async {
    if (_openingDm) return;
    setState(() => _openingDm = true);
    try {
      await _openDm(context, ref, user, widget.onBack);
    } finally {
      if (mounted) setState(() => _openingDm = false);
    }
  }

  @override
  void initState() {
    super.initState();
    _load();
  }

  @override
  void didUpdateWidget(covariant _GuildMemberPane oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (oldWidget.guild.ref != widget.guild.ref) {
      _members = null;
      _error = null;
      _partial = false;
      _rosterRequestedFor = null;
      _load();
    }
  }

  Future<void> _load() async {
    final requestedGuild = widget.guild;
    final controller = ref.read(mobileControllerProvider.notifier);
    _requestRoster(controller, requestedGuild.ref);
    try {
      final members = await controller.repository.members(requestedGuild.ref);
      final state = ref.read(mobileControllerProvider);
      final live = liveGuildByRef(state, requestedGuild.ref);
      if (mounted &&
          widget.guild.ref == requestedGuild.ref &&
          live != null &&
          canViewGuildMemberRoster(live, state.user?.ref)) {
        setState(() {
          _members = members;
          _error = null;
          _partial = false;
        });
      }
    } on Object catch (error) {
      if (mounted && widget.guild.ref == requestedGuild.ref) {
        final state = ref.read(mobileControllerProvider);
        final live = liveGuildByRef(state, requestedGuild.ref);
        if (live == null || !canViewGuildMemberRoster(live, state.user?.ref)) {
          return;
        }
        final channelRefs =
            requestedGuild.channels.map((channel) => channel.ref).toSet();
        final known = <EntityRef, KaedeUser>{};
        if (state.user case final user?) known[user.ref] = user;
        for (final entry in state.messageStore.entries) {
          if (!channelRefs.contains(entry.key)) continue;
          for (final message in entry.value) {
            if (message.author case final user?) {
              known[user.ref] = user;
            }
          }
        }
        setState(() {
          _members = known.values
              .map((user) => GuildMember(user: user, roleIds: const <String>[]))
              .toList(growable: false);
          _error = _members!.isEmpty
              ? userFacingError(
                  error,
                  summary: L10n.of(context)
                      .ui_could_not_load_the_member_list_a01b2ed4,
                )
              : null;
          _partial = _members!.isNotEmpty;
        });
      }
    }
  }

  /// The REST roster carries no presence; the gateway's member chunk does, so
  /// the pane asks for one as soon as realtime is available.
  void _requestRoster(MobileController controller, EntityRef guild) {
    if (!ref.read(mobileControllerProvider).gatewayHealth.isConnected) return;
    if (_rosterRequestedFor == guild) return;
    _rosterRequestedFor = guild;
    controller.requestGuildMembers(guild);
  }

  @override
  Widget build(BuildContext context) {
    ref.watch(mobileControllerProvider.select((state) => (
          state.gatewayHealth.isConnected,
          state.userProfiles,
          state.user,
          state.presenceByUser,
          state.presencePreference,
          state.relationships,
        )));
    final mobile = ref.read(mobileControllerProvider);
    if (mobile.gatewayHealth.isConnected &&
        _rosterRequestedFor != widget.guild.ref) {
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (mounted) {
          _requestRoster(
            ref.read(mobileControllerProvider.notifier),
            widget.guild.ref,
          );
        }
      });
    }
    final members = _members;
    final controller = ref.read(mobileControllerProvider.notifier);
    final groups = members == null
        ? const <MemberListSection>[]
        : groupGuildMembers(
            members: <GuildMember>[
              for (final member in members)
                GuildMember(
                  user: mobile.userProfiles[member.user.ref] ?? member.user,
                  roleIds: member.roleIds,
                  nickname: member.nickname,
                  joinedAt: member.joinedAt,
                  timeoutUntil: member.timeoutUntil,
                ),
            ],
            roles: widget.guild.roles,
            presenceFor: controller.presenceFor,
          );
    final total = members?.length ?? 0;
    return ColoredBox(
      color: Theme.of(context).colorScheme.surfaceContainerLow,
      child: Column(
        children: [
          ConversationCompactHeader(
            leading: ActionButton(
              kind: ActionButtonKind.icon,
              onPressed: widget.onBack,
              icon: Icon(Icons.arrow_back_rounded),
            ),
            title: L10n.of(context).ui_members_ed3c96b0,
            subtitle: members == null
                ? widget.guild.name
                : L10n.of(context).ui_value0_in_value1_f7d9cad5(
                    (total).toString(), (widget.guild.name).toString()),
          ),
          Expanded(
            child: SafeArea(
              top: false,
              child: _error != null && members == null
                  ? _MemberListError(message: _error!, onRetry: _load)
                  : members == null
                      ? Center(child: CircularProgressIndicator())
                      : RefreshIndicator(
                          onRefresh: _load,
                          child: CustomScrollView(
                            slivers: [
                              if (_partial)
                                SliverToBoxAdapter(
                                  child: _StatusBanner(
                                    icon: Icons.info_outline_rounded,
                                    background: context.kaede.warningSoft,
                                    foreground: context.kaede.warning,
                                    title: L10n.of(context)
                                        .ui_partial_member_list_bc6e6a10,
                                    subtitle: L10n.of(context)
                                        .ui_only_members_seen_in_cached_messages_are_show_cce21c8d,
                                  ),
                                ),
                              for (final section in groups) ...[
                                SliverToBoxAdapter(
                                  child: _SidebarSectionHeader(
                                    title: L10n.of(context)
                                        .ui_value0_value1_c34e3562(
                                            (section.title).toString(),
                                            (section.members.length)
                                                .toString()),
                                  ),
                                ),
                                SliverList.builder(
                                  itemCount: section.members.length,
                                  itemBuilder: (context, index) {
                                    final member = section.members[index];
                                    final user = member.user;
                                    return _MemberRow(
                                      user: user,
                                      presence: controller.presenceFor(user),
                                      nickname: member.nickname,
                                      nameColor: memberRoleColor(
                                        widget.guild,
                                        member,
                                      ),
                                      dimmed: section.offline,
                                      onMessage: mobile.user != null &&
                                              mobile.user?.ref != user.ref &&
                                              !user.isSystem &&
                                              user.profileResolved &&
                                              user.handle.isNotEmpty &&
                                              !mobile.isBlocked(user) &&
                                              !_openingDm
                                          ? () => _messageMember(user)
                                          : null,
                                      onTap: () => showUserProfile(
                                        context,
                                        user,
                                        controller.presenceFor(user),
                                        memberOf: widget.guild.name,
                                        guildRef: widget.guild.ref,
                                        guildMemberSection:
                                            GuildMemberProfileSection(
                                          guildRef: widget.guild.ref,
                                          user: user,
                                          member: member,
                                        ),
                                        joinedAt: member.joinedAt,
                                        onOpenChat: widget.onBack,
                                      ),
                                    );
                                  },
                                ),
                              ],
                              SliverToBoxAdapter(
                                child: SizedBox(height: 16),
                              ),
                            ],
                          ),
                        ),
            ),
          ),
        ],
      ),
    );
  }
}

/// One heading plus its members in the roster.
final class MemberListSection {
  MemberListSection({
    required this.title,
    required this.members,
    required this.offline,
  });

  final String title;
  final List<GuildMember> members;
  final bool offline;
}

/// Groups a roster the way the web and desktop clients do: hoisted roles
/// highest-first, then everyone else who is around, then offline members.
List<MemberListSection> groupGuildMembers({
  required List<GuildMember> members,
  required List<KaedeRole> roles,
  required PresenceStatus Function(KaedeUser user) presenceFor,
}) {
  int rank(PresenceStatus status) => switch (status) {
        PresenceStatus.online => 0,
        PresenceStatus.idle => 1,
        PresenceStatus.dnd => 2,
        PresenceStatus.invisible || PresenceStatus.offline => 3,
      };
  bool isOffline(GuildMember member) {
    final presence = presenceFor(member.user);
    return presence == PresenceStatus.offline ||
        presence == PresenceStatus.invisible;
  }

  String label(GuildMember member) =>
      (member.nickname ?? member.user.name).toLowerCase();

  final sorted = [...members]..sort((left, right) {
      final difference =
          rank(presenceFor(left.user)) - rank(presenceFor(right.user));
      if (difference != 0) return difference;
      return label(left).compareTo(label(right));
    });
  final around = sorted.where((member) => !isOffline(member)).toList();
  final offline = sorted.where(isOffline).toList();
  final hoisted = [
    for (final role in roles)
      if (role.hoist && role.position > 0) role,
  ]..sort((left, right) => right.position.compareTo(left.position));

  final sections = <MemberListSection>[];
  final claimed = <EntityRef>{};
  for (final role in hoisted) {
    final group = <GuildMember>[];
    for (final member in around) {
      if (claimed.contains(member.user.ref)) continue;
      if (!member.roleIds.contains(role.ref.id.value)) continue;
      // A member only appears under their highest hoisted role.
      final highest = hoisted.firstWhere(
        (candidate) => member.roleIds.contains(candidate.ref.id.value),
        orElse: () => role,
      );
      if (highest.ref != role.ref) continue;
      group.add(member);
      claimed.add(member.user.ref);
    }
    if (group.isNotEmpty) {
      sections.add(MemberListSection(
        title: role.name,
        members: group,
        offline: false,
      ));
    }
  }
  final remaining =
      around.where((member) => !claimed.contains(member.user.ref)).toList();
  if (remaining.isNotEmpty) {
    sections.add(MemberListSection(
      title: L10n.current.ui_online_bc3b88aa,
      members: remaining,
      offline: false,
    ));
  }
  if (offline.isNotEmpty) {
    sections.add(MemberListSection(
      title: L10n.current.ui_offline_c47c37c8,
      members: offline,
      offline: true,
    ));
  }
  return sections;
}

final class _MemberRow extends StatelessWidget {
  const _MemberRow({
    required this.user,
    required this.presence,
    required this.nickname,
    required this.dimmed,
    required this.onTap,
    required this.onMessage,
    this.nameColor,
  });

  final KaedeUser user;
  final PresenceStatus presence;
  final String? nickname;
  final bool dimmed;
  final VoidCallback onTap;
  final VoidCallback? onMessage;
  final Color? nameColor;

  @override
  Widget build(BuildContext context) {
    final l10n = L10n.of(context);
    return MenuAnchor(
      key: ValueKey(user.ref),
      menuChildren: [
        MenuItemButton(
          leadingIcon: const Icon(Icons.person_outline),
          onPressed: onTap,
          child: Text(l10n.ui_profile_cd17328e),
        ),
        if (onMessage != null)
          MenuItemButton(
            leadingIcon: const Icon(Icons.chat_bubble_outline_rounded),
            onPressed: onMessage,
            child: Text(l10n.ui_message_ae0ed984),
          ),
        if (user.profileResolved && user.handle.isNotEmpty)
          MenuItemButton(
            leadingIcon: const Icon(Icons.copy_outlined),
            onPressed: () => copyProfileUsername(context, user),
            child: Text(l10n.profile_copy_username),
          ),
        MenuItemButton(
          leadingIcon: const Icon(Icons.tag_rounded),
          onPressed: () => copyDeveloperId(
            context,
            value: user.ref.wire,
            label: l10n.ui_user_e0a63e12,
          ),
          child: Text(l10n.ui_copy_user_id_b36e9128),
        ),
      ],
      builder: (context, controller, child) => _row(context, controller),
    );
  }

  Widget _row(BuildContext context, MenuController controller) => Padding(
        padding: EdgeInsets.symmetric(horizontal: 8, vertical: 1),
        child: Material(
          color: Colors.transparent,
          borderRadius: BorderRadius.circular(KaedeRadius.medium),
          child: InkWell(
            onTap: onTap,
            onLongPress: controller.open,
            onSecondaryTap: controller.open,
            borderRadius: BorderRadius.circular(KaedeRadius.medium),
            child: Opacity(
              opacity: dimmed ? .55 : 1,
              child: Padding(
                padding: EdgeInsets.only(left: 8),
                child: Row(
                  children: [
                    UserAvatar(user: user, radius: 17, presence: presence),
                    SizedBox(width: 11),
                    Expanded(
                      child: Column(
                        crossAxisAlignment: CrossAxisAlignment.start,
                        children: [
                          Row(
                            children: [
                              Flexible(
                                child: Text(
                                  nickname ?? user.name,
                                  maxLines: 1,
                                  overflow: TextOverflow.ellipsis,
                                  style: TextStyle(
                                    fontWeight: FontWeight.w600,
                                    fontSize: 14.5,
                                    color: nameColor,
                                  ),
                                ),
                              ),
                              if (user.isApplication || user.isSystem) ...[
                                const SizedBox(width: 5),
                                ApplicationTag(
                                    compact: true, system: user.isSystem),
                              ],
                            ],
                          ),
                          ActiveStatus(
                              user: user,
                              presence: presence,
                              builder: (status) => status == null
                                  ? const SizedBox.shrink()
                                  : Text(
                                      status,
                                      maxLines: 1,
                                      overflow: TextOverflow.ellipsis,
                                      style: TextStyle(
                                        color: context.kaede.muted,
                                        fontSize: 12,
                                      ),
                                    )),
                        ],
                      ),
                    ),
                    IconButton(
                      tooltip: L10n.of(context).ui_member_actions_8d33b0d8,
                      icon: const Icon(Icons.more_horiz_rounded),
                      onPressed: () => controller.isOpen
                          ? controller.close()
                          : controller.open(),
                    ),
                  ],
                ),
              ),
            ),
          ),
        ),
      );
}

final class _MemberListError extends StatelessWidget {
  const _MemberListError({required this.message, required this.onRetry});

  final String message;
  final Future<void> Function() onRetry;

  @override
  Widget build(BuildContext context) => Center(
        child: Padding(
          padding: EdgeInsets.all(28),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              Icon(Icons.people_outline_rounded,
                  size: 34, color: context.kaede.muted),
              SizedBox(height: 12),
              Text(
                message,
                textAlign: TextAlign.center,
                style: TextStyle(color: context.kaede.muted),
              ),
              SizedBox(height: 14),
              ActionButton(
                kind: ActionButtonKind.outlined,
                onPressed: onRetry,
                icon: Icon(Icons.refresh_rounded),
                label: Text(L10n.of(context).ui_try_again_213e90fa),
              ),
            ],
          ),
        ),
      );
}

final class _ChatBrowser extends ConsumerWidget {
  const _ChatBrowser({
    required this.onOpenChannel,
    required this.onOpenFriends,
    required this.onOpenSettings,
  });

  final VoidCallback onOpenChannel;
  final VoidCallback onOpenFriends;
  final VoidCallback onOpenSettings;

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    // Rebuild only when a slice the rail or conversation list actually
    // renders changes (guilds, DMs, selection, badges, presence, profiles).
    // High-frequency updates that don't affect this browser — composer
    // drafts, typing indicators, gateway health, per-channel message lists —
    // no longer tear down and rebuild the server rail and conversation rows.
    ref.watch(mobileControllerProvider.select((state) => (
          state.activeGuild,
          state.guilds,
          state.guildNavigation,
          state.selectedGuild,
          state.selectedChannel,
          state.dms,
          state.user,
          state.userProfiles,
          state.guildMembers,
          state.presenceByUser,
          state.presencePreference,
          state.relationships,
          state.unreadCounts,
          state.mentionCounts,
        )));
    final state = ref.read(mobileControllerProvider);
    return Row(
      children: [
        _ServerRail(
          state: state,
          onOpenHome: () =>
              ref.read(mobileControllerProvider.notifier).selectHome(),
          onOpenGuild: (guild) =>
              ref.read(mobileControllerProvider.notifier).selectGuild(guild),
          onAddGuild: () => _showGuildActions(context, ref),
        ),
        Expanded(
          child: state.activeGuild == null
              ? _DirectMessageBrowser(
                  state: state,
                  onOpenChannel: onOpenChannel,
                  onOpenFriends: onOpenFriends,
                  onOpenSettings: onOpenSettings,
                )
              : _GuildBrowser(
                  state: state,
                  guild: state.activeGuild!,
                  onOpenChannel: onOpenChannel,
                  onOpenSettings: onOpenSettings,
                ),
        ),
      ],
    );
  }
}

final class _ServerRail extends ConsumerWidget {
  const _ServerRail({
    required this.state,
    required this.onOpenHome,
    required this.onOpenGuild,
    required this.onAddGuild,
  });

  final MobileState state;
  final VoidCallback onOpenHome;
  final ValueChanged<KaedeGuild> onOpenGuild;
  final VoidCallback onAddGuild;

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final navigation =
        reconcileGuildNavigation(state.guildNavigation, state.guilds);
    final guildByRef = <EntityRef, KaedeGuild>{
      for (final guild in state.guilds) guild.ref: guild,
    };
    return SizedBox(
      width: 72,
      child: ColoredBox(
        color: Theme.of(context).colorScheme.surfaceContainerLowest,
        child: SafeArea(
          right: false,
          bottom: false,
          child: Column(
            children: [
              SizedBox(height: 8),
              _RailButton(
                label: L10n.of(context).ui_direct_messages_0db1f240,
                active: state.selectedGuild == null,
                onTap: onOpenHome,
                badge: state.dms.fold(
                  state.relationships
                      .where((item) => item['type'] == 'pending_in')
                      .length,
                  (total, dm) =>
                      total +
                      max(
                        state.unreadCounts[dm.ref] ?? 0,
                        state.mentionCounts[dm.ref] ?? 0,
                      ),
                ),
                unread: state.dms.any(
                  (dm) =>
                      (state.unreadCounts[dm.ref] ?? 0) > 0 ||
                      (state.mentionCounts[dm.ref] ?? 0) > 0,
                ),
                activeColor: context.kaede.coral,
                child: Icon(
                  Icons.chat_bubble_rounded,
                  size: 23,
                  color: state.selectedGuild == null
                      ? context.kaede.onCoral
                      : context.kaede.textSoft,
                ),
              ),
              Padding(
                padding: const EdgeInsets.fromLTRB(18, 6, 18, 6),
                child: SizedBox(
                  key: const ValueKey('server-rail-divider'),
                  width: double.infinity,
                  height: 1,
                  child: ColoredBox(color: context.kaede.border),
                ),
              ),
              Expanded(
                child: ReorderableListView.builder(
                  padding: EdgeInsets.zero,
                  buildDefaultDragHandles: false,
                  itemCount: navigation.items.length,
                  proxyDecorator: (child, index, animation) => Material(
                    color: Colors.transparent,
                    child: Opacity(opacity: .85, child: child),
                  ),
                  onReorder: (oldIndex, newIndex) => ref
                      .read(mobileControllerProvider.notifier)
                      .saveGuildNavigation(
                        reorderGuildNavigation(navigation, oldIndex, newIndex),
                      ),
                  itemBuilder: (context, index) {
                    final item = navigation.items[index];
                    return switch (item) {
                      GuildNavigationGuildItem() =>
                        ReorderableDelayedDragStartListener(
                          key: ValueKey('guild:${item.guild.wire}'),
                          index: index,
                          child: Builder(
                            builder: (context) {
                              final guild = guildByRef[item.guild];
                              if (guild == null) return SizedBox.shrink();
                              final selected = guild.ref == state.selectedGuild;
                              void openQuickActions() => _openGuildQuickActions(
                                    context,
                                    guild,
                                    state.user?.ref,
                                  );
                              return _RailButton(
                                label: guild.name,
                                active: selected,
                                onTap: () => onOpenGuild(guild),
                                onLongPress: openQuickActions,
                                onSecondaryTap: openQuickActions,
                                badge: _guildMentions(state, guild),
                                unread: _guildUnread(state, guild),
                                child: GuildIcon(
                                  guild: guild,
                                  size: 48,
                                  borderRadius: selected ? 15 : 24,
                                ),
                              );
                            },
                          ),
                        ),
                      GuildNavigationGroupItem() =>
                        ReorderableDelayedDragStartListener(
                          key: ValueKey('group:${item.id}'),
                          index: index,
                          child: _GuildRailFolder(
                            state: state,
                            group: item,
                            guildByRef: guildByRef,
                            onOpenGuild: onOpenGuild,
                            onToggle: () => ref
                                .read(mobileControllerProvider.notifier)
                                .saveGuildNavigation(
                                  updateGuildNavigationGroup(
                                    navigation,
                                    item.id,
                                    collapsed: !item.collapsed,
                                  ),
                                ),
                          ),
                        ),
                    };
                  },
                ),
              ),
              _RailButton(
                label: L10n.of(context).ui_add_a_guild_d81da1e0,
                active: false,
                onTap: onAddGuild,
                idleColor: context.kaede.rail,
                border: true,
                child: Icon(Icons.add_rounded,
                    color: context.kaede.mint, size: 26),
              ),
              _RailButton(
                label: L10n.of(context).ui_organize_guilds_ce4e5c64,
                active: false,
                onTap: () => showModalBottomSheet<void>(
                  context: context,
                  isScrollControlled: true,
                  showDragHandle: true,
                  builder: (_) => _GuildOrganizerSheet(
                    initial: navigation,
                    guilds: state.guilds,
                  ),
                ),
                idleColor: context.kaede.rail,
                border: true,
                child: Icon(Icons.create_new_folder_outlined,
                    size: 21, color: context.kaede.muted),
              ),
              SizedBox(height: 4),
            ],
          ),
        ),
      ),
    );
  }
}

final class _GuildRailFolder extends StatelessWidget {
  const _GuildRailFolder({
    required this.state,
    required this.group,
    required this.guildByRef,
    required this.onOpenGuild,
    required this.onToggle,
  });

  final MobileState state;
  final GuildNavigationGroupItem group;
  final Map<EntityRef, KaedeGuild> guildByRef;
  final ValueChanged<KaedeGuild> onOpenGuild;
  final VoidCallback onToggle;

  @override
  Widget build(BuildContext context) {
    final guilds = group.guilds
        .map((ref) => guildByRef[ref])
        .whereType<KaedeGuild>()
        .toList();
    final mentions =
        guilds.fold(0, (total, guild) => total + _guildMentions(state, guild));
    final holdsSelection =
        guilds.any((guild) => guild.ref == state.selectedGuild);
    final folderSurface = group.collapsed
        ? context.kaede.rail
        : Color.alphaBlend(
            context.kaede.panel.withValues(alpha: .72),
            context.kaede.rail,
          );
    return Container(
      margin: EdgeInsets.symmetric(horizontal: 8, vertical: 2),
      padding: EdgeInsets.symmetric(vertical: 3),
      decoration: BoxDecoration(
        color: group.collapsed
            ? Colors.transparent
            : context.kaede.panel.withValues(alpha: .72),
        borderRadius: BorderRadius.circular(20),
      ),
      child: Column(
        mainAxisSize: MainAxisSize.min,
        children: [
          _RailButton(
            label: group.name,
            active: holdsSelection && group.collapsed,
            onTap: onToggle,
            badge: group.collapsed ? mentions : 0,
            unread: group.collapsed &&
                guilds.any((guild) => _guildUnread(state, guild)),
            badgeCutoutColor: folderSurface,
            child: Icon(
              group.collapsed
                  ? Icons.folder_rounded
                  : Icons.folder_open_rounded,
              color: group.color == null
                  ? context.kaede.coralText
                  : _groupColor(group.color!),
              size: 25,
            ),
          ),
          if (!group.collapsed)
            for (final guild in guilds)
              _RailButton(
                label: guild.name,
                active: guild.ref == state.selectedGuild,
                onTap: () => onOpenGuild(guild),
                onLongPress: () =>
                    _openGuildQuickActions(context, guild, state.user?.ref),
                onSecondaryTap: () =>
                    _openGuildQuickActions(context, guild, state.user?.ref),
                badge: _guildMentions(state, guild),
                unread: _guildUnread(state, guild),
                size: 42,
                badgeCutoutColor: folderSurface,
                child: GuildIcon(
                  guild: guild,
                  size: 42,
                  borderRadius: guild.ref == state.selectedGuild ? 13 : 21,
                ),
              ),
        ],
      ),
    );
  }
}

Color _groupColor(String value) =>
    Color(0xff000000 | int.parse(value.substring(1), radix: 16));

final class _GuildGroupDraft {
  const _GuildGroupDraft(this.name, this.guilds, this.color);

  final String? color;

  final String name;
  final List<EntityRef> guilds;
}

final class _GuildOrganizerSheet extends ConsumerStatefulWidget {
  const _GuildOrganizerSheet({required this.initial, required this.guilds});

  final GuildNavigation initial;
  final List<KaedeGuild> guilds;

  @override
  ConsumerState<_GuildOrganizerSheet> createState() =>
      _GuildOrganizerSheetState();
}

final class _GuildOrganizerSheetState
    extends ConsumerState<_GuildOrganizerSheet> {
  late GuildNavigation _navigation;

  @override
  void initState() {
    super.initState();
    _navigation = widget.initial;
  }

  Map<EntityRef, KaedeGuild> get _guildByRef => <EntityRef, KaedeGuild>{
        for (final guild in widget.guilds) guild.ref: guild,
      };

  Future<void> _editGroup([GuildNavigationGroupItem? existing]) async {
    final name = TextEditingController(text: existing?.name ?? '');
    final l10n = L10n.of(context);
    final palette = {
      '#3977de': l10n.group_blue,
      '#8956d8': l10n.group_purple,
      '#d34483': l10n.group_pink,
      '#dc721e': l10n.group_orange,
      '#38934b': l10n.group_green,
      '#078b93': l10n.group_teal,
    };
    String? color = existing == null ? palette.keys.first : existing.color;
    final selected = <EntityRef>{...?existing?.guilds};
    final draft = await showDialog<_GuildGroupDraft>(
      context: context,
      builder: (context) => StatefulBuilder(
        builder: (context, setDialogState) => AlertDialog(
          scrollable: true,
          insetPadding: const EdgeInsets.all(16),
          title: Text(existing == null
              ? L10n.of(context).ui_create_guild_group_04069761
              : L10n.of(context).ui_edit_guild_group_7f3f192d),
          content: SizedBox(
            width: 420,
            child: Column(
              mainAxisSize: MainAxisSize.min,
              children: [
                TextField(
                  controller: name,
                  autofocus: true,
                  maxLength: 32,
                  onChanged: (_) => setDialogState(() {}),
                  decoration: InputDecoration(
                      errorText: name.text.trim().runes.length > 32
                          ? l10n.group_name_limit
                          : null,
                      labelText: L10n.of(context).ui_group_name_1f8de81f),
                ),
                SizedBox(height: 8),
                Text(l10n.group_color),
                Wrap(
                  alignment: WrapAlignment.center,
                  children: [
                    for (final entry in palette.entries)
                      IconButton(
                        tooltip: entry.value,
                        isSelected: color == entry.key,
                        icon: CircleAvatar(
                          radius: 16,
                          backgroundColor: _groupColor(entry.key),
                          child: color == entry.key
                              ? const Icon(Icons.check,
                                  color: Colors.white, size: 20)
                              : null,
                        ),
                        onPressed: () =>
                            setDialogState(() => color = entry.key),
                      ),
                  ],
                ),
                Text('${l10n.group_select} (${selected.length})'),
                for (final guild in widget.guilds)
                  CheckboxListTile(
                    contentPadding: EdgeInsets.zero,
                    value: selected.contains(guild.ref),
                    secondary: GuildIcon(guild: guild, size: 34),
                    title: Text(guild.name,
                        maxLines: 2, overflow: TextOverflow.ellipsis),
                    subtitle: Text(guild.ref.domain.value,
                        maxLines: 1, overflow: TextOverflow.ellipsis),
                    onChanged:
                        selected.length >= 100 && !selected.contains(guild.ref)
                            ? null
                            : (checked) => setDialogState(() {
                                  if (checked == true) {
                                    selected.add(guild.ref);
                                  } else {
                                    selected.remove(guild.ref);
                                  }
                                }),
                  ),
              ],
            ),
          ),
          actions: [
            ActionButton(
              kind: ActionButtonKind.text,
              onPressed: () => Navigator.pop(context),
              child: Text(L10n.of(context).ui_cancel_35afca3b),
            ),
            SaveButton(
              controllers: [name],
              hasChanges: () =>
                  existing == null ||
                  color != existing.color ||
                  name.text.trim() != existing.name ||
                  selected.length != existing.guilds.length ||
                  !selected.containsAll(existing.guilds),
              isValid: () =>
                  name.text.trim().isNotEmpty &&
                  name.text.trim().runes.length <= 32 &&
                  selected.length >= 2 &&
                  selected.length <= 100,
              onPressed: () => Navigator.pop(
                context,
                _GuildGroupDraft(name.text.trim(), selected.toList(), color),
              ),
              child: Text(L10n.of(context).ui_save_group_71c0db3b),
            ),
          ],
        ),
      ),
    );
    name.dispose();
    if (draft == null || !mounted) return;
    setState(() {
      _navigation = existing == null
          ? createGuildNavigationGroup(
              _navigation,
              Uuid().v4(),
              draft.name,
              draft.guilds,
              color: draft.color,
            )
          : replaceGuildNavigationGroup(
              _navigation,
              existing.id,
              draft.name,
              draft.guilds,
              color: draft.color,
            );
    });
  }

  @override
  Widget build(BuildContext context) {
    final guildByRef = _guildByRef;
    return SafeArea(
      child: SizedBox(
        height: MediaQuery.sizeOf(context).height * .84,
        child: Padding(
          padding: EdgeInsets.fromLTRB(18, 0, 18, 18),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Text(
                L10n.of(context).ui_organize_guilds_ce4e5c64,
                style: TextStyle(fontSize: 24, fontWeight: FontWeight.w900),
              ),
              SizedBox(height: 4),
              Text(
                L10n.of(context)
                    .ui_press_and_hold_a_row_then_drag_it_groups_and__6148d229,
                style: TextStyle(color: context.kaede.muted),
              ),
              SizedBox(height: 12),
              Expanded(
                child: ReorderableListView.builder(
                  itemCount: _navigation.items.length,
                  onReorder: (oldIndex, newIndex) => setState(() {
                    _navigation = reorderGuildNavigation(
                      _navigation,
                      oldIndex,
                      newIndex,
                    );
                  }),
                  itemBuilder: (context, index) {
                    final item = _navigation.items[index];
                    if (item is GuildNavigationGuildItem) {
                      final guild = guildByRef[item.guild];
                      return ListTile(
                        key: ValueKey('organize-guild:${item.guild.wire}'),
                        leading: guild == null
                            ? Icon(Icons.public_off_rounded)
                            : GuildIcon(guild: guild, size: 42),
                        title: Text(guild?.name ?? 'Unavailable guild'),
                        subtitle: Text(item.guild.domain.value),
                        trailing: Icon(Icons.drag_handle_rounded),
                      );
                    }
                    final group = item as GuildNavigationGroupItem;
                    final names = group.guilds
                        .map((ref) => guildByRef[ref]?.name)
                        .whereType<String>()
                        .join(', ');
                    return ListTile(
                      key: ValueKey('organize-group:${group.id}'),
                      leading: CircleAvatar(
                        backgroundColor: context.kaede.raised,
                        child: Icon(Icons.folder_rounded,
                            color: group.color == null
                                ? context.kaede.coral
                                : _groupColor(group.color!)),
                      ),
                      title: Text(group.name),
                      subtitle: Text(names,
                          maxLines: 2, overflow: TextOverflow.ellipsis),
                      trailing: PopupMenuButton<String>(
                        onSelected: (value) {
                          if (value == 'edit') {
                            _editGroup(group);
                          } else if (value == 'ungroup') {
                            setState(() {
                              _navigation =
                                  ungroupGuildNavigation(_navigation, group.id);
                            });
                          }
                        },
                        itemBuilder: (context) => [
                          PopupMenuItem(
                              value: 'edit',
                              child: Text(
                                  L10n.of(context).ui_edit_group_42453e5a)),
                          PopupMenuItem(
                              value: 'ungroup',
                              child: Text(
                                  L10n.of(context).ui_ungroup_guilds_499385bb)),
                        ],
                      ),
                    );
                  },
                ),
              ),
              SizedBox(height: 12),
              if (widget.guilds.length < 2) Text(L10n.of(context).group_select),
              Wrap(
                spacing: 8,
                runSpacing: 8,
                alignment: WrapAlignment.spaceBetween,
                children: [
                  ActionButton(
                    kind: ActionButtonKind.outlined,
                    onPressed: widget.guilds.length >= 2 ? _editGroup : null,
                    icon: Icon(Icons.create_new_folder_outlined),
                    label: Text(L10n.of(context).ui_create_group_12e0eaee),
                  ),
                  SaveButton(
                    hasChanges: () =>
                        jsonEncode(_navigation.toJson()) !=
                        jsonEncode(widget.initial.toJson()),
                    onPressed: () async {
                      await ref
                          .read(mobileControllerProvider.notifier)
                          .saveGuildNavigation(_navigation);
                      if (context.mounted) {
                        final result = ref.read(mobileControllerProvider);
                        if (result.phase != SessionPhase.ready ||
                            result.error != null) {
                          showActionFeedback(
                              context,
                              result.error ??
                                  'Could not save server groups. Try again.',
                              error: true);
                          return;
                        }
                        showActionFeedback(context, 'Server groups saved.');
                        Navigator.pop(context);
                      }
                    },
                    icon: Icon(Icons.sync_rounded),
                    label: Text(L10n.of(context).ui_save_4d2d5d68),
                  ),
                ],
              ),
            ],
          ),
        ),
      ),
    );
  }
}

final class _DirectMessageBrowser extends ConsumerWidget {
  const _DirectMessageBrowser({
    required this.state,
    required this.onOpenChannel,
    required this.onOpenFriends,
    required this.onOpenSettings,
  });

  final MobileState state;
  final VoidCallback onOpenChannel;
  final VoidCallback onOpenFriends;
  final VoidCallback onOpenSettings;

  void _openSearch(BuildContext context, WidgetRef ref) {
    Navigator.of(context).push(
      MaterialPageRoute<void>(
        builder: (searchContext) => Consumer(builder: (context, routeRef, _) {
          final state = routeRef.watch(mobileControllerProvider);
          return MessageSearchScreen(
            isMessageBlocked: state.isMessageBlocked,
            repository: ref.read(mobileControllerProvider.notifier).repository,
            scope: 'dms',
            scopeRef: null,
            channel: null,
            accountRef:
                ref.read(mobileControllerProvider.notifier).api.tokens?.userRef,
            users: messageSearchUserCandidates(<KaedeUser?>[
              state.user,
              ...state.userProfiles.values,
              for (final channel in state.dms) ...channel.recipients,
            ]),
            onJump: (result) async {
              final controller = ref.read(mobileControllerProvider.notifier);
              final opened = await controller.selectAndJumpToMessage(
                result.channel,
                result.message.ref,
                shouldContinue: () =>
                    messageSearchRouteCanDismiss(searchContext),
              );
              if (!searchContext.mounted ||
                  !opened ||
                  !messageSearchRouteCanDismiss(searchContext)) {
                return;
              }
              Navigator.of(searchContext).pop();
              onOpenChannel();
            },
          );
        }),
      ),
    );
  }

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final pendingRequests = state.relationships
        .where((item) => '${item['type']}' == 'pending_in')
        .length;
    return ColoredBox(
      color: Theme.of(context).colorScheme.surfaceContainerLow,
      child: Column(
        children: [
          Padding(
            padding: EdgeInsets.fromLTRB(16, 12, 10, 4),
            child: Row(
              children: [
                Expanded(
                  child: Text(
                    L10n.of(context).ui_messages_f8611fd5,
                    style: Theme.of(context).textTheme.headlineMedium,
                  ),
                ),
                _SquareAction(
                  tooltip: L10n.of(context).ui_new_conversation_90d5317c,
                  icon: Icons.edit_square,
                  filled: true,
                  onTap: () => _newConversationAction(
                    context,
                    ref,
                    state,
                    onOpenChannel,
                  ),
                ),
              ],
            ),
          ),
          Padding(
            padding: EdgeInsets.fromLTRB(12, 8, 12, 4),
            child: _SearchField(
              hint: 'Search messages',
              onTap: () => _openSearch(context, ref),
            ),
          ),
          Padding(
            padding: EdgeInsets.fromLTRB(12, 4, 12, 2),
            child: _NavRow(
              icon: Icons.people_alt_rounded,
              title: L10n.of(context).ui_friends_63cc7b7a,
              subtitle: pendingRequests > 0
                  ? L10n.of(context).ui_value0_waiting_on_you_b2263797(
                      (pendingRequests).toString())
                  : null,
              badge: pendingRequests,
              onTap: onOpenFriends,
            ),
          ),
          _SidebarSectionHeader(
            title: L10n.of(context).ui_direct_messages_0db1f240,
            trailing: ActionButton(
              kind: ActionButtonKind.icon,
              tooltip: L10n.of(context).ui_new_conversation_90d5317c,
              visualDensity: VisualDensity.compact,
              onPressed: () => _newConversationAction(
                context,
                ref,
                state,
                onOpenChannel,
              ),
              icon: Icon(Icons.add_rounded, size: 18),
            ),
          ),
          Expanded(
            child: state.dms.isEmpty
                ? _EmptyNavigation(
                    icon: Icons.chat_bubble_outline_rounded,
                    title: L10n.of(context).ui_no_conversations_yet_fc94ca24,
                    body: 'Start a message with a friend to see it here.',
                  )
                : ListView.builder(
                    padding: EdgeInsets.fromLTRB(8, 0, 8, 12),
                    itemCount: state.dms.length,
                    itemBuilder: (context, index) {
                      final dm = state.dms[index];
                      final users = dm.recipients
                          .where((user) => user.ref != state.user?.ref)
                          .toList();
                      final group = dm.conversationType == 'group';
                      final title = group
                          ? dm.groupDmTitle(state.user,
                              emptyTitle: L10n.current.group_conversation_title)
                          : users.firstOrNull?.name ??
                              L10n.current.conversation_title;
                      final person = users.isEmpty ? null : users.first;
                      final presence = person == null
                          ? null
                          : state.presenceByUser[person.ref] ?? person.presence;
                      return ActiveStatus(
                          user: person,
                          presence: presence,
                          builder: (status) => _ConversationRow(
                                avatar: _DmAvatar(
                                  channel: dm,
                                  self: state.user,
                                  presence: presence,
                                ),
                                title: title,
                                subtitle: dm.continuationRequester != null
                                    ? L10n.of(context).dm_privacy_asked(
                                        dm.continuationRequester!)
                                    : group
                                        ? L10n.of(context)
                                            .ui_value0_members_174769cf(
                                                (dm.recipients.length + 1)
                                                    .toString())
                                        : status ??
                                            (presence == null
                                                ? L10n.of(context)
                                                    .ui_direct_message_6e16acb3
                                                : presenceLabel(presence)),
                                active: dm.ref == state.selectedChannel,
                                unread: state.unreadCounts[dm.ref] ?? 0,
                                mentions: state.mentionCounts[dm.ref] ?? 0,
                                onTap: () {
                                  onOpenChannel();
                                  unawaited(ref
                                      .read(mobileControllerProvider.notifier)
                                      .selectDm(dm));
                                },
                              ));
                    },
                  ),
          ),
          _AccountBar(
            user: state.user,
            presence: state.presencePreference,
            onTap: onOpenSettings,
            onOpenChannel: onOpenChannel,
          ),
        ],
      ),
    );
  }
}

/// Tappable search affordance that looks like a field but opens the full
/// search screen, avoiding a second focusable input in the sidebar.
final class _SearchField extends StatelessWidget {
  const _SearchField({required this.hint, required this.onTap});

  final String hint;
  final VoidCallback onTap;

  @override
  Widget build(BuildContext context) => Material(
        color: Theme.of(context).colorScheme.surfaceDim,
        borderRadius: BorderRadius.circular(KaedeRadius.small),
        child: InkWell(
          onTap: onTap,
          borderRadius: BorderRadius.circular(KaedeRadius.small),
          child: Container(
            height: 38,
            padding: EdgeInsets.symmetric(horizontal: 10),
            decoration: BoxDecoration(
              borderRadius: BorderRadius.circular(KaedeRadius.small),
              border: Border.all(color: context.kaede.border),
            ),
            child: Row(
              children: [
                Icon(Icons.search_rounded,
                    size: 17, color: context.kaede.muted),
                SizedBox(width: 8),
                Text(
                  hint,
                  style: TextStyle(
                    color: context.kaede.muted,
                    fontSize: 13.5,
                  ),
                ),
              ],
            ),
          ),
        ),
      );
}

/// Uppercase group label used above sidebar lists.
final class _SidebarSectionHeader extends StatelessWidget {
  const _SidebarSectionHeader({required this.title, this.trailing});

  final String title;
  final Widget? trailing;

  @override
  Widget build(BuildContext context) => Padding(
        padding: EdgeInsets.fromLTRB(18, 14, trailing == null ? 18 : 8, 2),
        child: Row(
          children: [
            Expanded(
              child: Text(
                title.toUpperCase(),
                style: TextStyle(
                  color: context.kaede.muted,
                  fontSize: 11,
                  fontWeight: FontWeight.w800,
                  letterSpacing: .9,
                ),
              ),
            ),
            if (trailing case final action?) action,
          ],
        ),
      );
}

final class _GuildBrowser extends ConsumerWidget {
  const _GuildBrowser({
    required this.state,
    required this.guild,
    required this.onOpenChannel,
    required this.onOpenSettings,
  });

  final MobileState state;
  final KaedeGuild guild;
  final VoidCallback onOpenChannel;
  final VoidCallback onOpenSettings;

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final controller = ref.read(mobileControllerProvider.notifier);
    final chosenChannels =
        ref.watch(onboardingChannelsProvider(guild.ref.wire));
    final showAll =
        ref.watch(showAllOnboardingChannelsProvider(guild.ref.wire));
    final channels = guild.channels
        .where((channel) =>
            showAll ||
            chosenChannels == null ||
            chosenChannels.isEmpty ||
            channel.type == ChannelType.category ||
            chosenChannels.contains(channel.ref.wire) ||
            channel.ref == state.activeChannel?.ref)
        .toList()
      ..sort((left, right) => left.position.compareTo(right.position));
    final isOwner = state.user?.ref == guild.ownerRef;
    final canManageChannels =
        isOwner || guild.allows(Permission.manageChannels);
    final inviteTargets = guildInviteCreationTargets(
      channels,
      isOwner: isOwner,
    );
    final canCreateInvite = inviteTargets.isNotEmpty;
    final canSearchHistory = channels.any(canReadRetainedChannelHistory);
    final canCreateExternalEvents =
        isOwner || guild.allows(Permission.createEvents);
    final canManageExternalEvents =
        isOwner || guild.allows(Permission.manageEvents);
    final canOpenSettings = _canOpenGuildManagement(guild, state.user?.ref);
    final banner = publicAssetUri(guild.ref.domain, guild.bannerHash,
        variant: 'thumbnail_1024');
    final canCreateScheduledEvents = canCreateExternalEvents ||
        channels.any(canCreateScheduledEventInChannel);
    void openEvents({bool startCreating = false}) {
      Navigator.of(context).push(
        MaterialPageRoute<void>(
          builder: (_) => Scaffold(
            appBar: AppBar(
                title: Text(L10n.of(context)
                    .ui_value0_events_617caa6d((guild.name).toString()))),
            body: GuildScheduledEventsTab(
              guild: guild,
              repository: controller.repository,
              currentUser: state.user,
              canCreateExternal: canCreateExternalEvents,
              canManageExternal: canManageExternalEvents,
              startCreating: startCreating,
              liveController: controller,
            ),
          ),
        ),
      );
    }

    final children = <EntityRef, List<KaedeChannel>>{};
    for (final channel in channels) {
      if (channel.parentRef case final parent?) {
        (children[parent] ??= <KaedeChannel>[]).add(channel);
      }
    }
    final activeThreads = <EntityRef, List<KaedeChannel>>{};
    final forumRefs = channels
        .where((channel) => channel.isForum)
        .map((channel) => channel.ref)
        .toSet();
    for (final thread in state.threads) {
      final parent = thread.parentRef;
      if (thread.guildRef != guild.ref ||
          thread.archived ||
          !canReadRetainedChannelHistory(thread) ||
          parent == null ||
          forumRefs.contains(parent)) {
        continue;
      }
      (activeThreads[parent] ??= <KaedeChannel>[]).add(thread);
    }
    return ColoredBox(
      color: Theme.of(context).colorScheme.surfaceContainerLow,
      child: Column(
        children: [
          _GuildHeader(
            state: state,
            controller: controller,
            guild: guild,
            banner: banner,
            onCreateEvent: canCreateScheduledEvents
                ? () => openEvents(startCreating: true)
                : null,
            onSettings: canOpenSettings
                ? () => Navigator.of(context).push(
                      MaterialPageRoute<void>(
                        builder: (_) => GuildManagementScreen(guild: guild),
                      ),
                    )
                : null,
          ),
          if (chosenChannels?.isNotEmpty == true)
            SwitchListTile(
                dense: true,
                title: const Text('Show all channels'),
                value: showAll,
                onChanged: (value) => ref
                    .read(showAllOnboardingChannelsProvider(guild.ref.wire)
                        .notifier)
                    .state = value),
          Padding(
            padding: EdgeInsets.fromLTRB(12, 10, 12, 2),
            child: Row(
              children: [
                if (canSearchHistory)
                  Expanded(
                    child: _SearchField(
                      hint: 'Search ${guild.name}',
                      onTap: () => Navigator.of(context).push(
                        MaterialPageRoute<void>(
                          builder: (searchContext) => Consumer(
                            builder: (context, routeRef, _) {
                              final routeState =
                                  routeRef.watch(mobileControllerProvider);
                              final currentGuild = routeState.guilds
                                  .where((item) => item.ref == guild.ref)
                                  .firstOrNull;
                              final historyAvailable = currentGuild?.channels
                                      .any(canReadRetainedChannelHistory) ==
                                  true;
                              return MessageSearchScreen(
                                isMessageBlocked: routeState.isMessageBlocked,
                                repository: routeRef
                                    .read(mobileControllerProvider.notifier)
                                    .repository,
                                scope: 'guild',
                                scopeRef: guild.ref,
                                channel: null,
                                channels: currentGuild?.channels
                                        .where((channel) =>
                                            channel.type !=
                                                ChannelType.category &&
                                            canReadRetainedChannelHistory(
                                                channel))
                                        .toList() ??
                                    const <KaedeChannel>[],
                                historyAvailable: historyAvailable,
                                accountRef: routeRef
                                    .read(mobileControllerProvider.notifier)
                                    .api
                                    .tokens
                                    ?.userRef,
                                users: messageSearchUserCandidates(<KaedeUser?>[
                                  routeState.user,
                                  ...routeState.userProfiles.values,
                                ]),
                                onJump: (result) async {
                                  if (!historyAvailable) return;
                                  final routeController = routeRef
                                      .read(mobileControllerProvider.notifier);
                                  final opened = await routeController
                                      .selectAndJumpToMessage(
                                    result.channel,
                                    result.message.ref,
                                    shouldContinue: () =>
                                        historyAvailable &&
                                        messageSearchRouteCanDismiss(
                                            searchContext),
                                  );
                                  if (!searchContext.mounted ||
                                      !opened ||
                                      !messageSearchRouteCanDismiss(
                                          searchContext)) {
                                    return;
                                  }
                                  Navigator.of(searchContext).pop();
                                  onOpenChannel();
                                },
                              );
                            },
                          ),
                        ),
                      ),
                    ),
                  )
                else
                  Spacer(),
                if (canCreateInvite) ...[
                  SizedBox(width: 8),
                  ActionButton(
                    kind: ActionButtonKind.icon,
                    tooltip: L10n.of(context).ui_invite_people_a3ce4cb3,
                    icon: const Icon(Icons.person_add_alt_1_rounded, size: 19),
                    style: IconButton.styleFrom(
                      backgroundColor: context.kaede.panel,
                      foregroundColor: context.kaede.textSoft,
                      shape: RoundedRectangleBorder(
                        borderRadius: BorderRadius.circular(KaedeRadius.medium),
                        side: BorderSide(color: context.kaede.border),
                      ),
                    ),
                    onPressed: () async {
                      final channel = await showGuildChannelPicker(
                        context,
                        channels: inviteTargets,
                        title: L10n.of(context).ui_invite_people_to_ad3fae84,
                      );
                      if (channel == null || !context.mounted) return;
                      await _createAndShowInvite(
                          context, controller, guild, channel);
                    },
                  ),
                ],
              ],
            ),
          ),
          Padding(
            padding: EdgeInsets.fromLTRB(8, 6, 8, 0),
            child: Material(
              color: Colors.transparent,
              child: ListTile(
                dense: true,
                shape: RoundedRectangleBorder(
                  borderRadius: BorderRadius.circular(9),
                ),
                leading: Icon(Icons.event_available_outlined, size: 21),
                title: Text(
                  L10n.of(context).ui_events_003420a4,
                  style: TextStyle(fontWeight: FontWeight.w700),
                ),
                trailing: Icon(Icons.chevron_right_rounded, size: 20),
                onTap: openEvents,
              ),
            ),
          ),
          GuildChannelsHeader(
            onAddChannel: canManageChannels
                ? () => _createGuildChannel(
                      context,
                      ref,
                      controller,
                      guild,
                      channels,
                      state.e2eeActivationEnabled,
                    )
                : null,
          ),
          Expanded(
            child: ListView(
              padding: EdgeInsets.fromLTRB(8, 0, 8, 14),
              children: [
                for (final channel in channels)
                  if (channel.parentRef == null)
                    if (channel.type == ChannelType.category)
                      _CategoryGroup(
                        category: channel,
                        children:
                            children[channel.ref] ?? const <KaedeChannel>[],
                        state: state,
                        activeThreads: activeThreads,
                        onOpen: (child) => unawaited(_handleGuildChannelTap(
                          context,
                          ref,
                          controller,
                          guild,
                          child,
                          inviteTargets: inviteTargets,
                          onOpenChannel: onOpenChannel,
                        )),
                        onCreateChannel: canCreateChannelInCategory(
                          guild,
                          channel,
                          state.user?.ref,
                        )
                            ? () => unawaited(_createGuildChannel(
                                  context,
                                  ref,
                                  controller,
                                  guild,
                                  guild.channels
                                      .where((candidate) =>
                                          candidate.type ==
                                              ChannelType.category &&
                                          channelCategoryTargetEligible(
                                            candidate,
                                            isOwner: isOwner,
                                          ))
                                      .toList(growable: false),
                                  state.e2eeActivationEnabled,
                                  initialParent: channel.ref,
                                ))
                            : null,
                        onEditCategory: canManageChannelSettings(
                          guild,
                          channel,
                          state.user?.ref,
                        )
                            ? () => unawaited(_editGuildCategory(
                                  context,
                                  ref,
                                  controller,
                                  guild,
                                  channel,
                                  state.e2eeActivationEnabled,
                                ))
                            : null,
                        onDeleteCategory: canManageChannelSettings(
                          guild,
                          channel,
                          state.user?.ref,
                        )
                            ? () => unawaited(_deleteGuildCategory(
                                  context,
                                  ref,
                                  controller,
                                  guild,
                                  channel,
                                ))
                            : null,
                        onCopyCategoryId: state.developerMode
                            ? () => unawaited(copyDeveloperId(
                                  context,
                                  value: channel.ref.wire,
                                  label: L10n.of(context).ui_category_afb3e591,
                                ))
                            : null,
                      )
                    else
                      _ChannelWithThreads(
                        channel: channel,
                        threads: activeThreads[channel.ref] ?? const [],
                        state: state,
                        onOpen: (selected) => unawaited(_handleGuildChannelTap(
                          context,
                          ref,
                          controller,
                          guild,
                          selected,
                          inviteTargets: inviteTargets,
                          onOpenChannel: onOpenChannel,
                        )),
                      ),
              ],
            ),
          ),
          _AccountBar(
            user: state.user,
            presence: state.presencePreference,
            onTap: onOpenSettings,
            onOpenChannel: onOpenChannel,
          ),
        ],
      ),
    );
  }
}

void _openGuildQuickActions(
  BuildContext context,
  KaedeGuild guild,
  EntityRef? userRef,
) {
  final canManage = _canOpenGuildManagement(guild, userRef);
  unawaited(
    showGuildQuickActionsSheet(
      context,
      guild: guild,
      onOpenServerSettings: canManage
          ? () => Navigator.of(context).push(
                MaterialPageRoute<void>(
                  builder: (_) => GuildManagementScreen(guild: guild),
                ),
              )
          : null,
    ),
  );
}

bool _canOpenGuildManagement(KaedeGuild guild, EntityRef? userRef) {
  final isOwner = userRef != null && userRef == guild.ownerRef;
  return isOwner ||
      guild.allows(Permission.manageGuild) ||
      guild.allows(Permission.manageChannels) ||
      guild.allows(Permission.manageRoles) ||
      guild.allows(Permission.kickMembers) ||
      guild.allows(Permission.banMembers) ||
      guild.allows(Permission.moderateMembers) ||
      guild.allows(Permission.banInstances) ||
      guild.allows(Permission.manageAutoModeration) ||
      guild.allows(Permission.createGuildExpressions) ||
      guild.allows(Permission.manageGuildExpressions) ||
      guild.allows(Permission.manageWebhooks) ||
      guild.allows(Permission.viewAuditLog) ||
      guildHasEffectiveChannelPermission(
        guild,
        Permission.manageChannels,
        isOwner: false,
      ) ||
      guildHasEffectiveChannelPermission(
        guild,
        Permission.manageRoles,
        isOwner: false,
      ) ||
      guildHasEffectiveChannelPermission(
        guild,
        Permission.manageWebhooks,
        isOwner: false,
      );
}

/// Guild banner with the name overlaid, collapsing to a flat header when the
/// guild has no banner set.
final class _GuildHeader extends StatelessWidget {
  const _GuildHeader({
    required this.state,
    required this.controller,
    required this.guild,
    required this.banner,
    required this.onCreateEvent,
    required this.onSettings,
  });

  final MobileState state;
  final MobileController controller;
  final KaedeGuild guild;
  final Uri? banner;
  final VoidCallback? onCreateEvent;
  final VoidCallback? onSettings;

  Future<void> _handleMenuSelection(
    BuildContext context,
    String value, {
    required bool hasUnread,
  }) async {
    final labels = L10n.of(context);
    switch (value) {
      case 'mark-read':
        if (!hasUnread) return;
        try {
          await controller.markGuildRead(guild.ref);
        } on Object catch (error) {
          if (!context.mounted) return;
          showActionFeedback(
            context,
            userFacingError(error, summary: labels.chat_mark_read_failed),
            error: true,
          );
        }
      case 'mute':
        final choice = await showGuildMuteDurationSheet(context);
        if (choice == null || !context.mounted) return;
        try {
          await controller.updateGuildNotificationSettings(
            guild.ref,
            muted: true,
            muteExpiresAt: muteExpiryForChoice(choice),
            includeMuteExpiresAt: true,
          );
        } on Object catch (error) {
          if (!context.mounted) return;
          showActionFeedback(
            context,
            userFacingError(
              error,
              summary: labels.guild_notifications_save_failed,
            ),
            error: true,
          );
        }
      case 'unmute':
        try {
          await controller.updateGuildNotificationSettings(
            guild.ref,
            muted: false,
            muteExpiresAt: null,
            includeMuteExpiresAt: true,
          );
        } on Object catch (error) {
          if (!context.mounted) return;
          showActionFeedback(
            context,
            userFacingError(
              error,
              summary: labels.guild_notifications_save_failed,
            ),
            error: true,
          );
        }
      case 'notifications':
        await showGuildNotificationSettingsSheet(context, guild: guild);
      case 'privacy':
        await showGuildPrivacySettingsSheet(context, guild: guild);
      case 'create-event':
        onCreateEvent?.call();
      case 'settings':
        onSettings?.call();
      case 'leave':
        await confirmAndLeaveGuild(context, controller, guild);
    }
  }

  @override
  Widget build(BuildContext context) {
    final labels = L10n.of(context);
    final hasUnread = guildHasUnreadOrMentions(state, guild);
    final settings = state.guildNotificationSettingsFor(guild.ref);
    final isMuted = settings.isMuted();
    final muteSubtitle = formatGuildMuteSubtitle(context, settings);
    final isOwner = state.user?.ref == guild.ownerRef;
    final hasExtraActions =
        onCreateEvent != null || onSettings != null || !isOwner;
    return SizedBox(
      height: banner == null ? 66 : 128,
      child: Stack(
        fit: StackFit.expand,
        children: [
          if (banner != null)
            CachedNetworkImage(
              imageUrl: '$banner',
              fit: BoxFit.cover,
              errorWidget: (_, __, ___) => SizedBox.shrink(),
            ),
          if (banner != null)
            DecoratedBox(
              decoration: BoxDecoration(
                gradient: LinearGradient(
                  begin: Alignment.topCenter,
                  end: Alignment.bottomCenter,
                  colors: [Color(0x33000000), Color(0xF01D1B19)],
                ),
              ),
            ),
          Positioned(
            left: 16,
            right: 8,
            bottom: 0,
            top: banner == null ? 0 : null,
            child: Row(
              children: [
                if (banner == null) ...[
                  GuildIcon(guild: guild, size: 34, borderRadius: 11),
                  SizedBox(width: 10),
                ],
                Expanded(
                  child: Column(
                    mainAxisAlignment: MainAxisAlignment.center,
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Text(
                        guild.name,
                        maxLines: 1,
                        overflow: TextOverflow.ellipsis,
                        style: TextStyle(
                          fontSize: banner == null ? 17 : 21,
                          fontWeight: FontWeight.w800,
                          letterSpacing: -.3,
                        ),
                      ),
                      Text(
                        guild.description?.trim().isNotEmpty == true
                            ? guild.description!.trim()
                            : guild.ref.domain.value,
                        maxLines: 1,
                        overflow: TextOverflow.ellipsis,
                        style: TextStyle(
                          color: context.kaede.muted,
                          fontSize: 11.5,
                        ),
                      ),
                    ],
                  ),
                ),
                PopupMenuButton<String>(
                  tooltip: labels.ui_server_menu_7435ca49,
                  onSelected: (value) => unawaited(
                    _handleMenuSelection(
                      context,
                      value,
                      hasUnread: hasUnread,
                    ),
                  ),
                  itemBuilder: (_) => [
                    PopupMenuItem(
                      value: 'mark-read',
                      enabled: hasUnread,
                      child: ListTile(
                        enabled: hasUnread,
                        contentPadding: EdgeInsets.zero,
                        leading: const Icon(Icons.done_all_rounded),
                        title: Text(labels.guild_mark_server_read),
                        subtitle: hasUnread
                            ? null
                            : Text(labels.guild_mark_server_read_empty),
                      ),
                    ),
                    PopupMenuItem(
                      value: isMuted ? 'unmute' : 'mute',
                      child: ListTile(
                        contentPadding: EdgeInsets.zero,
                        leading: Icon(
                          isMuted
                              ? Icons.notifications_active_outlined
                              : Icons.notifications_off_outlined,
                        ),
                        title: Text(
                          isMuted
                              ? labels.guild_unmute_server
                              : labels.guild_mute_server,
                        ),
                        subtitle:
                            muteSubtitle == null ? null : Text(muteSubtitle),
                      ),
                    ),
                    PopupMenuItem(
                      value: 'notifications',
                      child: ListTile(
                        contentPadding: EdgeInsets.zero,
                        leading: const Icon(Icons.notifications_outlined),
                        title: Text(labels.guild_notification_settings),
                      ),
                    ),
                    PopupMenuItem(
                      value: 'privacy',
                      child: ListTile(
                        contentPadding: EdgeInsets.zero,
                        leading: const Icon(Icons.shield_outlined),
                        title: Text(labels.guild_privacy_settings),
                      ),
                    ),
                    if (hasExtraActions) const PopupMenuDivider(),
                    if (onCreateEvent != null)
                      PopupMenuItem(
                        value: 'create-event',
                        child: ListTile(
                          contentPadding: EdgeInsets.zero,
                          leading: const Icon(Icons.event_available_outlined),
                          title: Text(labels.ui_create_event_2890a125),
                        ),
                      ),
                    if (onSettings != null)
                      PopupMenuItem(
                        value: 'settings',
                        child: ListTile(
                          contentPadding: EdgeInsets.zero,
                          leading: const Icon(Icons.settings_outlined),
                          title: Text(labels.ui_server_settings_29034fa3),
                        ),
                      ),
                    if (!isOwner)
                      PopupMenuItem(
                        value: 'leave',
                        child: ListTile(
                          contentPadding: EdgeInsets.zero,
                          leading: Icon(
                            Icons.logout_rounded,
                            color: context.kaede.danger,
                          ),
                          title: Text(
                            labels.ui_leave_guild_a37329a3,
                            style: TextStyle(color: context.kaede.danger),
                          ),
                        ),
                      ),
                  ],
                  style: IconButton.styleFrom(
                    backgroundColor:
                        banner == null ? Colors.transparent : Colors.black26,
                  ),
                  icon: Icon(Icons.keyboard_arrow_down_rounded, size: 21),
                ),
              ],
            ),
          ),
          if (banner != null)
            Positioned(
              left: 0,
              right: 0,
              bottom: 0,
              child: Divider(height: 1, color: context.kaede.border),
            ),
        ],
      ),
    );
  }
}

final class GuildChannelsHeader extends StatelessWidget {
  const GuildChannelsHeader({
    this.onAddChannel,
    super.key,
  });

  final VoidCallback? onAddChannel;

  @override
  Widget build(BuildContext context) => Padding(
        padding: EdgeInsets.fromLTRB(18, 12, onAddChannel == null ? 18 : 8, 0),
        child: Row(
          children: [
            Expanded(
              child: Text(
                L10n.of(context).ui_channels_c9409495,
                style: TextStyle(
                  color: context.kaede.muted,
                  fontSize: 11,
                  fontWeight: FontWeight.w800,
                  letterSpacing: .9,
                ),
              ),
            ),
            if (onAddChannel != null)
              ActionButton(
                kind: ActionButtonKind.text,
                key: ValueKey('guild-add-channel-button'),
                style: TextButton.styleFrom(
                  minimumSize: Size(0, 36),
                  padding: EdgeInsets.symmetric(horizontal: 8),
                  visualDensity: VisualDensity.compact,
                  foregroundColor: context.kaede.muted,
                  textStyle: TextStyle(
                    fontSize: 11.5,
                    fontWeight: FontWeight.w700,
                  ),
                ),
                onPressed: onAddChannel,
                icon: Icon(Icons.add_rounded, size: 16),
                label: Text(L10n.of(context).ui_add_channel_786ad81f),
              ),
          ],
        ),
      );
}

Future<void> _createGuildChannel(
  BuildContext context,
  WidgetRef ref,
  MobileController controller,
  KaedeGuild guild,
  List<KaedeChannel> channels,
  bool e2eeActivationEnabled, {
  EntityRef? initialParent,
}) async {
  final draft = await showGuildChannelEditorSheet(
    context,
    channels: channels,
    initialParent: initialParent,
    e2eeActivationEnabled: e2eeActivationEnabled,
    loadVoiceRegions: () => controller.repository.voiceRegions(guild.ref),
  );
  if (draft == null || !context.mounted) return;
  final state = ref.read(mobileControllerProvider);
  final currentGuild = liveGuildByRef(state, guild.ref);
  final currentOwner =
      currentGuild != null && state.user?.ref == currentGuild.ownerRef;
  final canManage = currentGuild != null &&
      (currentOwner || currentGuild.allows(Permission.manageChannels));
  final parentAllowed = draft.parentRef == null ||
      currentGuild?.channels.any((candidate) =>
              candidate.ref == draft.parentRef &&
              candidate.type == ChannelType.category &&
              channelCategoryTargetEligible(
                candidate,
                isOwner: currentOwner,
              )) ==
          true;
  if (!canManage || !parentAllowed) {
    ScaffoldMessenger.of(context).showSnackBar(
      SnackBar(
        content: Text(
            L10n.of(context).ui_channel_permissions_changed_try_again_dfa2520f),
      ),
    );
    return;
  }
  try {
    final created =
        await controller.createGuildChannel(currentGuild.ref, draft.json);
    if (!context.mounted) return;
    ScaffoldMessenger.of(context).showSnackBar(
      SnackBar(
          content: Text(L10n.of(context).ui_value0_created_fd624aa3(
              (created.name ?? draft.name).toString()))),
    );
  } on Object catch (error) {
    if (context.mounted) {
      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(
          content: Text(userFacingError(
            error,
            summary: L10n.of(context).ui_could_not_create_the_channel_4ce6aac1,
          )),
          backgroundColor: context.kaede.danger,
        ),
      );
    }
  }
}

Future<void> _editGuildCategory(
  BuildContext context,
  WidgetRef ref,
  MobileController controller,
  KaedeGuild guild,
  KaedeChannel category,
  bool e2eeActivationEnabled,
) async {
  final draft = await showGuildChannelEditorSheet(
    context,
    channel: category,
    channels: guild.channels,
    e2eeActivationEnabled: e2eeActivationEnabled,
    loadVoiceRegions: () => controller.repository.voiceRegions(guild.ref),
  );
  if (draft == null || !context.mounted) return;
  final state = ref.read(mobileControllerProvider);
  final currentGuild = liveGuildByRef(state, guild.ref);
  final current = liveChannelByRef(state, category.ref);
  if (currentGuild == null ||
      current == null ||
      !canManageChannelSettings(currentGuild, current, state.user?.ref)) {
    ScaffoldMessenger.of(context).showSnackBar(
      SnackBar(
        content: Text(
            L10n.of(context).ui_channel_permissions_changed_try_again_dfa2520f),
      ),
    );
    return;
  }
  try {
    await controller.repository.updateChannel(
      currentGuild.ref,
      current.ref,
      current.version ?? '*',
      draft.json,
    );
    await controller.refreshNavigation();
    if (!context.mounted) return;
    ScaffoldMessenger.of(context).showSnackBar(
      SnackBar(content: Text(L10n.of(context).ui_channel_saved_abc0dbb7)),
    );
  } on Object catch (error) {
    if (!context.mounted) return;
    ScaffoldMessenger.of(context).showSnackBar(
      SnackBar(
        content: Text(userFacingError(
          error,
          summary: L10n.of(context).ui_could_not_save_the_channel_03e95f40,
        )),
        backgroundColor: context.kaede.danger,
      ),
    );
  }
}

Future<void> _deleteGuildCategory(
  BuildContext context,
  WidgetRef ref,
  MobileController controller,
  KaedeGuild guild,
  KaedeChannel category,
) async {
  final name = category.name?.trim().isNotEmpty == true
      ? category.name!.trim()
      : L10n.of(context).ui_category_afb3e591;
  final confirmed = await showDialog<bool>(
    context: context,
    builder: (dialogContext) => AlertDialog(
      title: Text('Delete "$name"?'),
      content: Text(
        '"$name" will be permanently removed. The category must be empty before it can be deleted.',
      ),
      actions: [
        ActionButton(
          kind: ActionButtonKind.text,
          onPressed: () => Navigator.pop(dialogContext, false),
          child: Text(L10n.of(context).ui_cancel_35afca3b),
        ),
        ActionButton(
          style: FilledButton.styleFrom(
            backgroundColor: context.kaede.danger,
            foregroundColor: Colors.white,
          ),
          onPressed: () => Navigator.pop(dialogContext, true),
          child: Text(L10n.of(context).ui_delete_5797ea6a),
        ),
      ],
    ),
  );
  if (confirmed != true || !context.mounted) return;
  final state = ref.read(mobileControllerProvider);
  final currentGuild = liveGuildByRef(state, guild.ref);
  final current = liveChannelByRef(state, category.ref);
  if (currentGuild == null ||
      current == null ||
      !canManageChannelSettings(currentGuild, current, state.user?.ref)) {
    ScaffoldMessenger.of(context).showSnackBar(
      SnackBar(
        content: Text(
            L10n.of(context).ui_channel_permissions_changed_try_again_dfa2520f),
      ),
    );
    return;
  }
  try {
    await controller.repository.deleteChannel(
      currentGuild.ref,
      current.ref,
      current.version ?? '*',
    );
    await controller.refreshNavigation();
    if (!context.mounted) return;
    ScaffoldMessenger.of(context).showSnackBar(
      SnackBar(content: Text('Category "$name" deleted')),
    );
  } on Object catch (error) {
    if (!context.mounted) return;
    ScaffoldMessenger.of(context).showSnackBar(
      SnackBar(
        content: Text(userFacingError(
          error,
          summary: 'Could not delete the category.',
        )),
        backgroundColor: context.kaede.danger,
      ),
    );
  }
}

Future<void> showGuildCategoryActionsSheet(
  BuildContext context, {
  required KaedeChannel category,
  required bool expanded,
  required VoidCallback onToggleExpanded,
  VoidCallback? onCreateChannel,
  VoidCallback? onEditCategory,
  VoidCallback? onDeleteCategory,
  VoidCallback? onCopyCategoryId,
}) {
  final labels = L10n.of(context);
  final name = category.name?.trim().isNotEmpty == true
      ? category.name!.trim()
      : labels.ui_category_afb3e591;
  return showModalBottomSheet<void>(
    context: context,
    useSafeArea: true,
    showDragHandle: true,
    isScrollControlled: true,
    builder: (sheetContext) => ListView(
      shrinkWrap: true,
      padding: EdgeInsets.zero,
      children: [
        Padding(
          padding: const EdgeInsets.fromLTRB(20, 4, 20, 8),
          child: Row(
            children: [
              Icon(
                Icons.folder_outlined,
                size: 20,
                color: sheetContext.kaede.muted,
              ),
              const SizedBox(width: 10),
              Expanded(
                child: Text(
                  name,
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                  style: Theme.of(sheetContext).textTheme.titleMedium?.copyWith(
                        fontWeight: FontWeight.w700,
                      ),
                ),
              ),
            ],
          ),
        ),
        const Divider(height: 1),
        if (onCreateChannel != null)
          ListTile(
            key: const ValueKey('category-menu-create-channel'),
            leading: const Icon(Icons.add_rounded),
            title: Text(labels.ui_create_channel_fd2226d6),
            subtitle: Text(labels.ui_add_a_channel_to_this_category_d12cb039),
            onTap: () {
              Navigator.of(sheetContext).pop();
              onCreateChannel();
            },
          ),
        if (onEditCategory != null)
          ListTile(
            key: const ValueKey('category-menu-edit'),
            leading: const Icon(Icons.edit_outlined),
            title: const Text('Edit category'),
            subtitle: const Text('Rename this category'),
            onTap: () {
              Navigator.of(sheetContext).pop();
              onEditCategory();
            },
          ),
        ListTile(
          key: const ValueKey('category-menu-toggle'),
          leading: Icon(
            expanded ? Icons.unfold_less_rounded : Icons.unfold_more_rounded,
          ),
          title: Text(expanded ? 'Collapse category' : 'Expand category'),
          onTap: () {
            Navigator.of(sheetContext).pop();
            onToggleExpanded();
          },
        ),
        if (onCopyCategoryId != null)
          ListTile(
            key: const ValueKey('category-menu-copy-id'),
            leading: const Icon(Icons.badge_outlined),
            title: const Text('Copy category ID'),
            subtitle: Text(category.ref.wire),
            onTap: () {
              Navigator.of(sheetContext).pop();
              onCopyCategoryId();
            },
          ),
        if (onDeleteCategory != null) ...[
          const Divider(height: 1),
          ListTile(
            key: const ValueKey('category-menu-delete'),
            leading: Icon(
              Icons.delete_outline_rounded,
              color: sheetContext.kaede.danger,
            ),
            title: Text(
              'Delete category',
              style: TextStyle(color: sheetContext.kaede.danger),
            ),
            onTap: () {
              Navigator.of(sheetContext).pop();
              onDeleteCategory();
            },
          ),
        ],
        const SizedBox(height: 8),
      ],
    ),
  );
}

void _openChannel(MobileController controller, KaedeChannel channel,
    VoidCallback onOpenChannel) {
  onOpenChannel();
  unawaited(controller.selectChannel(channel));
}

Future<void> _handleGuildChannelTap(
  BuildContext context,
  WidgetRef ref,
  MobileController controller,
  KaedeGuild guild,
  KaedeChannel channel, {
  required List<KaedeChannel> inviteTargets,
  required VoidCallback onOpenChannel,
}) async {
  if (!channel.type.isVoiceLike) {
    _openChannel(controller, channel, onOpenChannel);
    return;
  }
  final voice = ref.read(voiceSessionProvider);
  if (voice.joined && voice.channel?.ref == channel.ref) {
    _openChannel(controller, channel, onOpenChannel);
    return;
  }
  if (channel.allows(Permission.connect)) {
    unawaited(controller.repository.warmRtcHints(channel: channel.ref));
  }
  final canInvite =
      inviteTargets.any((candidate) => candidate.ref == channel.ref);
  final action = await showVoiceChannelPreJoinSheet(
    context,
    channel: channel,
    onInvite: canInvite
        ? () => _createAndShowInvite(context, controller, guild, channel)
        : null,
  );
  if (action == null || !context.mounted) return;
  _openChannel(controller, channel, onOpenChannel);
  if (action == VoicePreJoinAction.join) {
    unawaited(ref.read(voiceSessionProvider).connect(channel));
  }
}

final class GuildCategoryHeader extends StatelessWidget {
  const GuildCategoryHeader({
    required this.category,
    required this.expanded,
    required this.onToggle,
    this.onCreateChannel,
    this.onLongPress,
    super.key,
  });

  final KaedeChannel category;
  final bool expanded;
  final VoidCallback onToggle;
  final VoidCallback? onCreateChannel;
  final VoidCallback? onLongPress;

  @override
  Widget build(BuildContext context) {
    final labels = L10n.of(context);
    return Padding(
      padding: EdgeInsets.fromLTRB(0, 10, 0, 2),
      child: Row(
        children: [
          Expanded(
            child: InkWell(
              borderRadius: BorderRadius.circular(KaedeRadius.small),
              onTap: onToggle,
              onLongPress: onLongPress,
              child: Padding(
                padding: EdgeInsets.fromLTRB(
                  8,
                  onCreateChannel == null ? 6 : 8,
                  8,
                  onCreateChannel == null ? 6 : 8,
                ),
                child: Row(
                  children: [
                    AnimatedRotation(
                      turns: expanded ? 0 : -.25,
                      duration: Duration(milliseconds: 150),
                      child: Icon(Icons.keyboard_arrow_down_rounded,
                          size: 16, color: context.kaede.muted),
                    ),
                    SizedBox(width: 4),
                    Expanded(
                      child: Text(
                        (category.name ?? 'Category').toUpperCase(),
                        maxLines: 1,
                        overflow: TextOverflow.ellipsis,
                        style: TextStyle(
                          color: context.kaede.muted,
                          fontSize: 11,
                          fontWeight: FontWeight.w800,
                          letterSpacing: .9,
                        ),
                      ),
                    ),
                  ],
                ),
              ),
            ),
          ),
          if (onCreateChannel != null)
            IconButton(
              key: ValueKey('category-add-channel-${category.ref.wire}'),
              tooltip: labels.ui_add_a_channel_to_this_category_d12cb039,
              onPressed: onCreateChannel,
              padding: EdgeInsets.zero,
              constraints: const BoxConstraints.tightFor(width: 36, height: 36),
              visualDensity: VisualDensity.compact,
              splashRadius: 18,
              color: context.kaede.muted,
              icon: const Icon(Icons.add_rounded, size: 18),
            ),
        ],
      ),
    );
  }
}

final class _CategoryGroup extends StatefulWidget {
  const _CategoryGroup({
    required this.category,
    required this.children,
    required this.state,
    required this.activeThreads,
    required this.onOpen,
    this.onCreateChannel,
    this.onEditCategory,
    this.onDeleteCategory,
    this.onCopyCategoryId,
  });

  final KaedeChannel category;
  final List<KaedeChannel> children;
  final MobileState state;
  final Map<EntityRef, List<KaedeChannel>> activeThreads;
  final ValueChanged<KaedeChannel> onOpen;
  final VoidCallback? onCreateChannel;
  final VoidCallback? onEditCategory;
  final VoidCallback? onDeleteCategory;
  final VoidCallback? onCopyCategoryId;

  @override
  State<_CategoryGroup> createState() => _CategoryGroupState();
}

final class _CategoryGroupState extends State<_CategoryGroup> {
  var expanded = true;

  /// Channels with activity stay visible even while the category is closed,
  /// so collapsing never hides something unread.
  bool _keepVisible(KaedeChannel channel) =>
      channel.ref == widget.state.selectedChannel ||
      (widget.state.unreadCounts[channel.ref] ?? 0) > 0 ||
      (widget.state.mentionCounts[channel.ref] ?? 0) > 0;

  void _openCategoryMenu(BuildContext context) {
    unawaited(showGuildCategoryActionsSheet(
      context,
      category: widget.category,
      expanded: expanded,
      onToggleExpanded: () => setState(() => expanded = !expanded),
      onCreateChannel: widget.onCreateChannel,
      onEditCategory: widget.onEditCategory,
      onDeleteCategory: widget.onDeleteCategory,
      onCopyCategoryId: widget.onCopyCategoryId,
    ));
  }

  @override
  Widget build(BuildContext context) {
    final visible = expanded
        ? widget.children
        : widget.children.where(_keepVisible).toList(growable: false);
    return Column(
      children: [
        GuildCategoryHeader(
          category: widget.category,
          expanded: expanded,
          onToggle: () => setState(() => expanded = !expanded),
          onCreateChannel: widget.onCreateChannel,
          onLongPress: () => _openCategoryMenu(context),
        ),
        for (final channel in visible)
          _ChannelWithThreads(
            channel: channel,
            threads: widget.activeThreads[channel.ref] ?? const [],
            state: widget.state,
            onOpen: widget.onOpen,
          ),
      ],
    );
  }
}

final class _ChannelWithThreads extends StatelessWidget {
  const _ChannelWithThreads({
    required this.channel,
    required this.threads,
    required this.state,
    required this.onOpen,
  });

  final KaedeChannel channel;
  final List<KaedeChannel> threads;
  final MobileState state;
  final ValueChanged<KaedeChannel> onOpen;

  @override
  Widget build(BuildContext context) => Column(
        children: [
          _ChannelRow(
            channel: channel,
            state: state,
            onTap: () => onOpen(channel),
          ),
          if (channel.type.isVoiceLike && channel.guildRef != null)
            ChannelVoiceRoster(channel: channel, state: state),
          for (final thread in threads)
            _ChannelRow(
              channel: thread,
              state: state,
              indent: true,
              onTap: () => onOpen(thread),
            ),
        ],
      );
}

final class _ChannelRow extends StatelessWidget {
  const _ChannelRow(
      {required this.channel,
      required this.state,
      required this.onTap,
      this.indent = false});

  final KaedeChannel channel;
  final MobileState state;
  final VoidCallback onTap;
  final bool indent;

  @override
  Widget build(BuildContext context) {
    final unread = state.unreadCounts[channel.ref] ?? 0;
    final mentions = state.mentionCounts[channel.ref] ?? 0;
    final active = channel.ref == state.selectedChannel;
    final highlighted = unread > 0 || mentions > 0;
    return Padding(
      padding: EdgeInsets.symmetric(vertical: 1),
      child: Material(
        color: active ? context.kaede.selected : Colors.transparent,
        borderRadius: BorderRadius.circular(KaedeRadius.small),
        child: InkWell(
          onTap: onTap,
          borderRadius: BorderRadius.circular(KaedeRadius.small),
          child: Padding(
            padding: EdgeInsets.fromLTRB(indent ? 22 : 6, 9, 10, 9),
            child: Row(
              children: [
                _UnreadMarker(visible: highlighted && !active),
                SizedBox(width: 6),
                Icon(
                  channel.isThread
                      ? Icons.subdirectory_arrow_right_rounded
                      : channel.isForum
                          ? Icons.forum_outlined
                          : channel.type == ChannelType.tracker
                              ? Icons.view_kanban_outlined
                              : _isVoiceLikeChannel(channel)
                                  ? channel.type == ChannelType.stage
                                      ? Icons.record_voice_over_outlined
                                      : Icons.volume_up_rounded
                                  : channel.type == ChannelType.announcement
                                      ? Icons.campaign_rounded
                                      : Icons.tag_rounded,
                  size: 19,
                  color: highlighted || active
                      ? context.kaede.text
                      : context.kaede.muted,
                ),
                SizedBox(width: 8),
                Expanded(
                  child: Text(
                    channel.name ?? 'channel',
                    maxLines: 1,
                    overflow: TextOverflow.ellipsis,
                    style: TextStyle(
                      fontSize: 14.5,
                      color: active
                          ? context.kaede.text
                          : highlighted
                              ? context.kaede.text
                              : context.kaede.muted,
                      fontWeight: highlighted || active
                          ? FontWeight.w600
                          : FontWeight.w500,
                    ),
                  ),
                ),
                if (channel.encryptionMode == 'e2ee') ...[
                  Icon(Icons.lock_rounded,
                      size: 13, color: context.kaede.muted),
                  SizedBox(width: 4),
                ],
                _ChannelUnread(unread: unread, mentions: mentions),
              ],
            ),
          ),
        ),
      ),
    );
  }
}

final class _ConversationRow extends StatelessWidget {
  const _ConversationRow({
    required this.avatar,
    required this.title,
    required this.subtitle,
    required this.active,
    required this.unread,
    required this.mentions,
    required this.onTap,
  });

  final Widget avatar;
  final String title;
  final String subtitle;
  final bool active;
  final int unread;
  final int mentions;
  final VoidCallback onTap;

  @override
  Widget build(BuildContext context) {
    final highlighted = unread > 0 || mentions > 0;
    return Padding(
      padding: EdgeInsets.symmetric(vertical: 1),
      child: Material(
        color: active ? context.kaede.selected : Colors.transparent,
        borderRadius: BorderRadius.circular(KaedeRadius.medium),
        child: InkWell(
          onTap: onTap,
          borderRadius: BorderRadius.circular(KaedeRadius.medium),
          child: Padding(
            padding: EdgeInsets.fromLTRB(8, 8, 10, 8),
            child: Row(
              children: [
                SizedBox.square(dimension: 40, child: avatar),
                SizedBox(width: 11),
                Expanded(
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Text(
                        title,
                        maxLines: 1,
                        overflow: TextOverflow.ellipsis,
                        style: TextStyle(
                          fontWeight:
                              highlighted ? FontWeight.w700 : FontWeight.w600,
                          fontSize: 15,
                          color: highlighted || active
                              ? context.kaede.text
                              : context.kaede.textSoft,
                        ),
                      ),
                      SizedBox(height: 1),
                      Text(
                        subtitle,
                        maxLines: 1,
                        overflow: TextOverflow.ellipsis,
                        style: TextStyle(
                          color: context.kaede.muted,
                          fontSize: 12.5,
                        ),
                      ),
                    ],
                  ),
                ),
                _DmUnread(unread: unread, mentions: mentions),
              ],
            ),
          ),
        ),
      ),
    );
  }
}

final class _NavRow extends StatelessWidget {
  const _NavRow({
    required this.icon,
    required this.title,
    required this.onTap,
    this.subtitle,
    this.badge = 0,
  });

  final IconData icon;
  final String title;
  final String? subtitle;
  final VoidCallback onTap;
  final int badge;

  @override
  Widget build(BuildContext context) => Material(
        color: context.kaede.panel,
        borderRadius: BorderRadius.circular(KaedeRadius.medium),
        child: InkWell(
          onTap: onTap,
          borderRadius: BorderRadius.circular(KaedeRadius.medium),
          child: Container(
            padding: EdgeInsets.fromLTRB(12, 10, 12, 10),
            decoration: BoxDecoration(
              borderRadius: BorderRadius.circular(KaedeRadius.medium),
              border: Border.all(color: context.kaede.border),
            ),
            child: Row(
              children: [
                Icon(icon, color: context.kaede.muted, size: 20),
                SizedBox(width: 10),
                Expanded(
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Text(
                        title,
                        style: TextStyle(
                          fontWeight: FontWeight.w600,
                          fontSize: 14.5,
                        ),
                      ),
                      if (subtitle case final detail?)
                        Text(
                          detail,
                          style: TextStyle(
                            color: context.kaede.coralText,
                            fontSize: 11.5,
                          ),
                        ),
                    ],
                  ),
                ),
                if (badge > 0)
                  Badge(
                      label: Text(badge > 99
                          ? '99+'
                          : L10n.of(context)
                              .ui_value0_26e9163c((badge).toString()))),
              ],
            ),
          ),
        ),
      );
}

final class _SquareAction extends StatelessWidget {
  const _SquareAction({
    required this.tooltip,
    required this.icon,
    required this.onTap,
    this.filled = false,
  });

  final String tooltip;
  final IconData icon;
  final VoidCallback onTap;
  final bool filled;

  @override
  Widget build(BuildContext context) => Tooltip(
        message: tooltip,
        child: Material(
          color: filled ? context.kaede.coral : context.kaede.panel,
          borderRadius: BorderRadius.circular(KaedeRadius.medium),
          child: InkWell(
            onTap: onTap,
            borderRadius: BorderRadius.circular(KaedeRadius.medium),
            child: Container(
              width: 40,
              height: 40,
              decoration: BoxDecoration(
                borderRadius: BorderRadius.circular(KaedeRadius.medium),
                border: filled ? null : Border.all(color: context.kaede.border),
              ),
              child: Icon(
                icon,
                size: 19,
                color: filled ? context.kaede.onCoral : context.kaede.textSoft,
              ),
            ),
          ),
        ),
      );
}

final class _AccountBar extends ConsumerWidget {
  const _AccountBar(
      {required this.user,
      required this.presence,
      required this.onTap,
      required this.onOpenChannel});

  final KaedeUser? user;
  final PresenceStatus presence;
  final VoidCallback onTap;
  final VoidCallback onOpenChannel;

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final voice = ref.watch(voiceSessionProvider);
    final presenceState = ref.watch(
      mobileControllerProvider.select((state) => state.presenceState),
    );
    final statusSubtext = summarizePresenceSubtext(presenceState);
    final statusLine = statusSubtext.isEmpty
        ? presenceLabel(presence)
        : '${presenceLabel(presence)} · $statusSubtext';
    // The row already has 9 points of padding below the avatar on iOS.
    final compactInset = Theme.of(context).platform == TargetPlatform.iOS &&
        MediaQuery.paddingOf(context).bottom > 0;
    return DecoratedBox(
      decoration: BoxDecoration(
        color: Theme.of(context).colorScheme.surfaceDim,
        border: Border(
          top: BorderSide(
            color: Theme.of(context).colorScheme.outlineVariant,
          ),
        ),
      ),
      child: SafeArea(
        top: false,
        bottom: !compactInset,
        minimum: EdgeInsets.only(bottom: compactInset ? 8 : 0),
        child: Row(
          children: [
            Expanded(
              child: InkWell(
                onTap: () => _showPresenceMenu(context, ref),
                child: Padding(
                  padding: EdgeInsets.fromLTRB(10, 9, 6, 9),
                  child: Row(
                    children: [
                      if (user != null)
                        UserAvatar(
                          user: user!,
                          radius: 21,
                          presence: presence,
                          ringColor: context.kaede.canvas,
                        )
                      else
                        CircleAvatar(
                          radius: 21,
                          backgroundColor: context.kaede.raised,
                          child: Icon(Icons.person_rounded, size: 22),
                        ),
                      SizedBox(width: 9),
                      Expanded(
                        child: Column(
                          crossAxisAlignment: CrossAxisAlignment.start,
                          children: [
                            Text(
                              user?.name ?? 'Account',
                              maxLines: 1,
                              overflow: TextOverflow.ellipsis,
                              style: TextStyle(
                                fontWeight: FontWeight.w700,
                                fontSize: 16,
                              ),
                            ),
                            Text(
                              statusLine,
                              maxLines: 1,
                              overflow: TextOverflow.ellipsis,
                              style: TextStyle(
                                color: context.kaede.muted,
                                fontSize: 14,
                              ),
                            ),
                          ],
                        ),
                      ),
                    ],
                  ),
                ),
              ),
            ),
            if (voice.joined)
              ActionButton(
                kind: ActionButtonKind.icon,
                tooltip: voice.muted
                    ? L10n.of(context).ui_unmute_bb6972bb
                    : L10n.of(context).ui_mute_3f609f74,
                visualDensity: VisualDensity.compact,
                onPressed: voice.canSpeak
                    ? () => _runVisibleAction(
                          context,
                          'Could not change the microphone state',
                          voice.toggleMute,
                        )
                    : null,
                style: IconButton.styleFrom(
                  foregroundColor: voice.muted
                      ? context.kaede.danger
                      : context.kaede.textSoft,
                ),
                icon: Icon(
                  voice.muted ? Icons.mic_off_rounded : Icons.mic_rounded,
                  size: 23,
                ),
              ),
            ActionButton(
              kind: ActionButtonKind.icon,
              tooltip: L10n.of(context).chat_inbox,
              visualDensity: VisualDensity.standard,
              constraints: const BoxConstraints(minWidth: 44, minHeight: 44),
              onPressed: () async {
                final opened = await Navigator.of(context).push<bool>(
                    MaterialPageRoute(builder: (_) => const ReadInboxScreen()));
                if (context.mounted && opened == true) onOpenChannel();
              },
              icon: const Icon(Icons.inbox_outlined, size: 23),
            ),
            ActionButton(
              kind: ActionButtonKind.icon,
              tooltip: L10n.of(context).ui_settings_4b058728,
              visualDensity: VisualDensity.standard,
              constraints: const BoxConstraints(minWidth: 44, minHeight: 44),
              onPressed: onTap,
              icon: Icon(Icons.settings_rounded, size: 23),
            ),
            SizedBox(width: 2),
          ],
        ),
      ),
    );
  }

  Future<void> _showPresenceMenu(BuildContext context, WidgetRef ref) async {
    final presenceState = ref.read(mobileControllerProvider).presenceState;
    final subtext = summarizePresenceSubtext(presenceState);
    final schedulesHint = summarizeSchedulesHint(presenceState);
    await showModalBottomSheet<void>(
      context: context,
      showDragHandle: true,
      builder: (sheetContext) => SafeArea(
        child: SingleChildScrollView(
          child: Column(
            mainAxisSize: MainAxisSize.min,
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              if (user case final account?)
                Padding(
                  padding: const EdgeInsets.fromLTRB(20, 0, 20, 12),
                  child: Row(
                    children: [
                      UserAvatar(
                        user: account,
                        radius: 21,
                        presence: presence,
                        ringColor: context.kaede.panel,
                      ),
                      const SizedBox(width: 12),
                      Expanded(
                        child: Column(
                          crossAxisAlignment: CrossAxisAlignment.start,
                          children: [
                            Text(
                              account.name,
                              maxLines: 1,
                              overflow: TextOverflow.ellipsis,
                              style: const TextStyle(
                                fontWeight: FontWeight.w700,
                                fontSize: 15,
                              ),
                            ),
                            Text(
                              subtext.isNotEmpty
                                  ? '${presenceLabel(presence)} · $subtext'
                                  : account.handle,
                              maxLines: 1,
                              overflow: TextOverflow.ellipsis,
                              style: TextStyle(
                                color: context.kaede.muted,
                                fontSize: 12,
                              ),
                            ),
                          ],
                        ),
                      ),
                    ],
                  ),
                ),
              if (presenceState != null &&
                  (presenceState.source == 'timed' ||
                      presenceState.source == 'schedule' ||
                      presenceState.source == 'override'))
                Padding(
                  padding: const EdgeInsets.fromLTRB(16, 0, 16, 8),
                  child: Container(
                    padding: const EdgeInsets.fromLTRB(12, 6, 8, 6),
                    decoration: BoxDecoration(
                      color: context.kaede.panel,
                      borderRadius: BorderRadius.circular(10),
                      border: Border.all(color: context.kaede.border),
                    ),
                    child: Row(
                      children: [
                        Expanded(
                          child: Text(
                            subtext,
                            style: TextStyle(
                              fontSize: 12,
                              color: context.kaede.muted,
                            ),
                          ),
                        ),
                        if (presenceState.source == 'schedule')
                          TextButton(
                            onPressed: () {
                              Navigator.pop(sheetContext);
                              unawaited(
                                ref
                                    .read(mobileControllerProvider.notifier)
                                    .setPresence(PresenceStatus.online),
                              );
                            },
                            child: const Text('Skip now'),
                          )
                        else
                          TextButton(
                            onPressed: () {
                              Navigator.pop(sheetContext);
                              unawaited(
                                ref
                                    .read(mobileControllerProvider.notifier)
                                    .resetPresenceOverride(),
                              );
                            },
                            child: const Text('Reset'),
                          ),
                      ],
                    ),
                  ),
                ),
              const Divider(height: 1),
              for (final status in const <PresenceStatus>[
                PresenceStatus.online,
                PresenceStatus.idle,
                PresenceStatus.dnd,
                PresenceStatus.invisible,
              ])
                ListTile(
                  leading: Icon(
                    presenceIcon(status),
                    size: 18,
                    color: presenceColor(context, status),
                  ),
                  title: Text(presenceLabel(status)),
                  subtitle: status == PresenceStatus.dnd
                      ? Text(
                          L10n.of(context)
                              .ui_notifications_stay_silent_19e683d1,
                        )
                      : status == PresenceStatus.invisible
                          ? Text(
                              L10n.of(context)
                                  .ui_appear_offline_to_everyone_68d50fb1,
                            )
                          : null,
                  trailing: Row(
                    mainAxisSize: MainAxisSize.min,
                    children: [
                      if (status == presence) const Icon(Icons.check_rounded),
                      if (status != PresenceStatus.online)
                        const Padding(
                          padding: EdgeInsets.only(left: 4),
                          child: Icon(Icons.chevron_right_rounded, size: 18),
                        ),
                    ],
                  ),
                  onTap: () async {
                    Navigator.pop(sheetContext);
                    if (status == PresenceStatus.online) {
                      await ref
                          .read(mobileControllerProvider.notifier)
                          .setPresence(status);
                      return;
                    }
                    if (!context.mounted) return;
                    final picked = await showPresenceDurationSheet(
                      context,
                      status: status,
                    );
                    if (picked == null || !context.mounted) return;
                    await ref
                        .read(mobileControllerProvider.notifier)
                        .setPresence(
                          status,
                          durationMinutes: picked.minutes,
                          includeDuration: true,
                        );
                  },
                ),
              const Divider(height: 1),
              ListTile(
                leading: const Icon(Icons.schedule_rounded),
                title: const Text('Schedules'),
                subtitle: Text(schedulesHint),
                trailing: const Icon(Icons.chevron_right_rounded, size: 18),
                onTap: () {
                  Navigator.pop(sheetContext);
                  unawaited(showPresenceSchedulesSheet(context, ref));
                },
              ),
              const Divider(height: 1),
              ListTile(
                leading: const Icon(Icons.settings_outlined),
                title: Text(L10n.of(context).ui_account_settings_358e8719),
                onTap: () {
                  Navigator.pop(sheetContext);
                  onTap();
                },
              ),
            ],
          ),
        ),
      ),
    );
  }
}

/// A one line notice pinned above the shell: offline, realtime, push and
/// federation states all share this treatment.
/// Connection and account warnings shown above the shell's pages.
///
/// Kept in its own consumer because these fields change often; rebuilding a
/// banner must not rebuild the conversation pane underneath an in-flight swipe.
final class _ShellBanners extends ConsumerWidget {
  const _ShellBanners({required this.onOpenSettings});

  final VoidCallback onOpenSettings;

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    // Rebuild only when a banner-relevant field changes. copyWith preserves
    // the previous instance of every field it does not replace, so the tuple
    // below is stable across message, cache, and composer updates.
    ref.watch(mobileControllerProvider.select((state) => (
          state.activeGuild,
          state.offline,
          state.phase,
          state.gatewayHealth,
          state.gatewayProtocolWarning,
          state.degradedWarnings,
          state.pushWarning,
        )));
    final state = ref.read(mobileControllerProvider);
    return Column(
      mainAxisSize: MainAxisSize.min,
      children: [
        if (state.activeGuild case final guild?)
          OnboardingEntry(key: ValueKey(guild.ref), guild: guild),
        if (state.offline)
          _StatusBanner(
            icon: Icons.cloud_off_rounded,
            background: context.kaede.coralSoft,
            foreground: context.kaede.coralText,
            title: L10n.of(context)
                .ui_offline_showing_saved_conversations_78e86edb,
            actionLabel: 'Retry',
            onAction: () =>
                ref.read(mobileControllerProvider.notifier).refreshNavigation(),
          ),
        if (state.phase == SessionPhase.ready &&
            !state.gatewayHealth.isConnected)
          _GatewayBanner(health: state.gatewayHealth),
        if (state.gatewayProtocolWarning case final warning?)
          _StatusBanner(
            icon: Icons.warning_amber_rounded,
            background: context.kaede.warningSoft,
            foreground: context.kaede.warning,
            title: warning,
          ),
        if (state.degradedWarnings.isNotEmpty)
          _StatusBanner(
            icon: Icons.cloud_sync_outlined,
            background: context.kaede.warningSoft,
            foreground: context.kaede.warning,
            title: state.degradedWarnings.values.first,
            subtitle: state.degradedWarnings.length > 1
                ? L10n.of(context)
                    .ui_value0_account_areas_need_to_resync_297d62f4(
                        (state.degradedWarnings.length).toString())
                : null,
            actionLabel: 'Retry',
            onAction: () =>
                ref.read(mobileControllerProvider.notifier).retryDegradedData(),
          ),
        if (state.pushWarning case final warning?)
          _StatusBanner(
            icon: Icons.notifications_off_outlined,
            background: context.kaede.warningSoft,
            foreground: context.kaede.warning,
            title: warning,
            actionLabel: 'Settings',
            onAction: () => onOpenSettings(),
          ),
      ],
    );
  }
}

/// Voice call strip, shown while the call is happening somewhere the reader is
/// not currently looking.
final class _VoiceStatusStrip extends ConsumerWidget {
  const _VoiceStatusStrip({
    required this.conversationVisible,
    required this.onOpenChannel,
    required this.onOpenCall,
  });

  final ValueListenable<bool> conversationVisible;
  final void Function(KaedeChannel channel) onOpenChannel;
  final Future<void> Function(KaedeChannel channel, EntityRef callRef)
      onOpenCall;

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final voice = ref.watch(voiceSessionProvider);
    final openChannel = ref.watch(
      mobileControllerProvider.select((state) => state.activeChannel?.ref),
    );
    return ValueListenableBuilder<bool>(
      valueListenable: conversationVisible,
      builder: (context, visible, _) {
        final viewingThisVoiceRoom = voice.callRef == null &&
            visible &&
            voice.channel?.ref == openChannel;
        if (!voice.joined || viewingThisVoiceRoom) {
          return const SizedBox.shrink();
        }
        return _VoiceStatusBar(
          voice: voice,
          onOpen: () {
            final channel = voice.channel;
            if (channel == null) return;
            if (voice.callRef case final callRef?) {
              unawaited(onOpenCall(channel, callRef));
            } else {
              onOpenChannel(channel);
            }
          },
          onToggleMute: voice.canSpeak
              ? () => _runVisibleAction(
                    context,
                    'Could not change the microphone state',
                    voice.toggleMute,
                  )
              : null,
          onLeave: () => _runVisibleAction(
            context,
            'Could not leave voice',
            () async {
              final dmCallRef = voice.callRef;
              await voice.leave();
              if (dmCallRef != null) {
                try {
                  await ref
                      .read(mobileControllerProvider.notifier)
                      .repository
                      .callAction(dmCallRef, 'leave');
                } on KaedeException catch (error) {
                  if (error.code != 'CALL_NOT_FOUND') rethrow;
                }
              }
            },
          ),
        );
      },
    );
  }
}

/// Keep short reconnects from shifting the conversation while the client
/// retries. Changing status text during the same outage keeps the timer.
final class _GatewayBanner extends ConsumerStatefulWidget {
  const _GatewayBanner({required this.health});

  final GatewayHealth health;

  @override
  ConsumerState<_GatewayBanner> createState() => _GatewayBannerState();
}

final class _GatewayBannerState extends ConsumerState<_GatewayBanner> {
  late final Timer _grace;

  @override
  void initState() {
    super.initState();
    _grace = Timer(const Duration(seconds: 2), () => setState(() {}));
  }

  @override
  void dispose() {
    _grace.cancel();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    if (_grace.isActive) return const SizedBox.shrink();
    final offline = widget.health.phase == GatewayConnectionPhase.offline;
    return _StatusBanner(
      icon: offline ? Icons.sync_problem_rounded : Icons.sync_rounded,
      background: context.kaede.warningSoft,
      foreground: context.kaede.warning,
      busy: !offline,
      title: widget.health.message ??
          'Realtime updates are temporarily unavailable.',
      actionLabel: 'Retry',
      actionKey: const ValueKey('retry-realtime-button'),
      onAction: offline
          ? () => ref.read(mobileControllerProvider.notifier).retryRealtime()
          : null,
    );
  }
}

final class _StatusBanner extends StatelessWidget {
  const _StatusBanner({
    required this.icon,
    required this.title,
    required this.background,
    required this.foreground,
    this.subtitle,
    this.actionLabel,
    this.onAction,
    this.actionKey,
    this.busy = false,
  });

  final IconData icon;
  final String title;
  final String? subtitle;
  final Color background;
  final Color foreground;
  final String? actionLabel;
  final VoidCallback? onAction;
  final Key? actionKey;
  final bool busy;

  @override
  Widget build(BuildContext context) => Material(
        color: background,
        child: Padding(
          padding: EdgeInsets.fromLTRB(14, 8, onAction == null ? 14 : 4, 8),
          child: Row(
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
                Icon(icon, size: 17, color: foreground),
              SizedBox(width: 10),
              Expanded(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Text(
                      title,
                      maxLines: 2,
                      overflow: TextOverflow.ellipsis,
                      style: TextStyle(
                        color: foreground,
                        fontSize: 12.5,
                        fontWeight: FontWeight.w600,
                        height: 1.3,
                      ),
                    ),
                    if (subtitle case final detail?)
                      Text(
                        detail,
                        maxLines: 2,
                        overflow: TextOverflow.ellipsis,
                        style: TextStyle(
                          color: context.kaede.textSoft,
                          fontSize: 11.5,
                          height: 1.3,
                        ),
                      ),
                  ],
                ),
              ),
              if (actionLabel != null && onAction != null)
                ActionButton(
                  kind: ActionButtonKind.text,
                  key: actionKey,
                  onPressed: onAction,
                  style: TextButton.styleFrom(
                    minimumSize: Size(0, 34),
                    padding: EdgeInsets.symmetric(horizontal: 12),
                    foregroundColor: foreground,
                  ),
                  child: Text(actionLabel!),
                ),
            ],
          ),
        ),
      );
}

/// Persistent call bar shown while a voice room is connected in the
/// background, with the controls people reach for most.
final class _VoiceStatusBar extends StatelessWidget {
  const _VoiceStatusBar({
    required this.voice,
    required this.onOpen,
    required this.onToggleMute,
    required this.onLeave,
  });

  final VoiceSession voice;
  final VoidCallback onOpen;
  final VoidCallback? onToggleMute;
  final VoidCallback onLeave;

  @override
  Widget build(BuildContext context) => Material(
        color: context.kaede.mintSoft,
        child: InkWell(
          onTap: onOpen,
          child: Padding(
            padding: EdgeInsets.fromLTRB(14, 7, 6, 7),
            child: Row(
              children: [
                if (voice.reconnecting)
                  SizedBox.square(
                    dimension: 16,
                    child: CircularProgressIndicator(
                      strokeWidth: 2,
                      color: context.kaede.mint,
                    ),
                  )
                else
                  Icon(Icons.graphic_eq_rounded,
                      size: 18, color: context.kaede.mint),
                SizedBox(width: 10),
                Expanded(
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Text(
                        voice.channel?.name ?? 'Voice room',
                        maxLines: 1,
                        overflow: TextOverflow.ellipsis,
                        style: TextStyle(
                          color: context.kaede.mint,
                          fontWeight: FontWeight.w700,
                          fontSize: 13,
                        ),
                      ),
                      Text(
                        voice.reconnecting
                            ? L10n.of(context)
                                .ui_reconnecting_keeping_your_place_08ff5426
                            : L10n.of(context).ui_value0_connected_ac41549b(
                                (voice.participants.length).toString()),
                        maxLines: 1,
                        overflow: TextOverflow.ellipsis,
                        style: TextStyle(
                          color: context.kaede.textSoft,
                          fontSize: 11.5,
                        ),
                      ),
                    ],
                  ),
                ),
                ActionButton(
                  kind: ActionButtonKind.icon,
                  tooltip: voice.muted
                      ? L10n.of(context).ui_unmute_bb6972bb
                      : L10n.of(context).ui_mute_3f609f74,
                  onPressed: onToggleMute,
                  visualDensity: VisualDensity.compact,
                  style: IconButton.styleFrom(
                    foregroundColor:
                        voice.muted ? context.kaede.danger : context.kaede.text,
                  ),
                  icon: Icon(
                    voice.muted ? Icons.mic_off_rounded : Icons.mic_rounded,
                    size: 20,
                  ),
                ),
                ActionButton(
                  kind: ActionButtonKind.icon,
                  tooltip: L10n.of(context).ui_leave_voice_dc19c17a,
                  onPressed: onLeave,
                  visualDensity: VisualDensity.compact,
                  style: IconButton.styleFrom(
                    foregroundColor: context.kaede.danger,
                  ),
                  icon: Icon(Icons.call_end_rounded, size: 20),
                ),
              ],
            ),
          ),
        ),
      );
}

final class _NoConversationSelected extends StatelessWidget {
  const _NoConversationSelected();

  @override
  Widget build(BuildContext context) => Center(
        child: Padding(
          padding: EdgeInsets.all(32),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              Icon(Icons.forum_outlined, size: 38, color: context.kaede.muted),
              SizedBox(height: 14),
              Text(
                L10n.of(context).ui_no_conversation_open_446fd523,
                style: TextStyle(fontWeight: FontWeight.w700, fontSize: 15),
              ),
              SizedBox(height: 4),
              Text(
                L10n.of(context)
                    .ui_pick_a_channel_or_direct_message_to_start_rea_68a66fec,
                textAlign: TextAlign.center,
                style: TextStyle(color: context.kaede.muted),
              ),
            ],
          ),
        ),
      );
}

final class _EmptyNavigation extends StatelessWidget {
  const _EmptyNavigation(
      {required this.icon, required this.title, required this.body});
  final IconData icon;
  final String title;
  final String body;

  @override
  Widget build(BuildContext context) => Center(
        child: Padding(
          padding: EdgeInsets.all(28),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              Container(
                width: 54,
                height: 54,
                decoration: BoxDecoration(
                  color: context.kaede.panel,
                  shape: BoxShape.circle,
                  border: Border.all(color: context.kaede.border),
                ),
                child: Icon(icon, size: 24, color: context.kaede.muted),
              ),
              SizedBox(height: 14),
              Text(
                title,
                textAlign: TextAlign.center,
                style: TextStyle(
                  fontWeight: FontWeight.w700,
                  fontSize: 14.5,
                ),
              ),
              SizedBox(height: 4),
              Text(
                body,
                textAlign: TextAlign.center,
                style: TextStyle(
                  color: context.kaede.muted,
                  fontSize: 13,
                  height: 1.35,
                ),
              ),
            ],
          ),
        ),
      );
}

Future<void> _showGuildActions(BuildContext context, WidgetRef ref) async {
  await showModalBottomSheet<void>(
    context: context,
    showDragHandle: true,
    builder: (sheetContext) => SafeArea(
      child: Padding(
        padding: EdgeInsets.fromLTRB(20, 0, 20, 24),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            Text(
              L10n.of(context).ui_add_a_guild_d81da1e0,
              style: Theme.of(context).textTheme.headlineSmall,
            ),
            SizedBox(height: 4),
            Text(
              L10n.of(context)
                  .ui_guilds_are_communities_create_your_own_or_joi_3654bae9,
              style: TextStyle(color: context.kaede.muted, fontSize: 13),
            ),
            SizedBox(height: 18),
            ActionButton(
              onPressed: () {
                Navigator.pop(sheetContext);
                _textAction(context, 'Create a guild', 'Guild name',
                    (value) async {
                  await ref
                      .read(mobileControllerProvider.notifier)
                      .repository
                      .createGuild(value);
                  await ref
                      .read(mobileControllerProvider.notifier)
                      .refreshNavigation();
                });
              },
              icon: Icon(Icons.add_rounded),
              label: Text(L10n.of(context).ui_create_a_guild_cbd46599),
            ),
            SizedBox(height: 10),
            ActionButton(
              kind: ActionButtonKind.outlined,
              onPressed: () {
                Navigator.pop(sheetContext);
                _textAction(
                    context, 'Join with an invite', 'Invite code or URL',
                    (value) async {
                  final code =
                      Uri.tryParse(value)?.pathSegments.lastOrNull ?? value;
                  await ref
                      .read(mobileControllerProvider.notifier)
                      .repository
                      .acceptInvite(code);
                  await ref
                      .read(mobileControllerProvider.notifier)
                      .refreshNavigation();
                });
              },
              icon: Icon(Icons.public_rounded),
              label: Text(L10n.of(context).ui_join_with_an_invite_f089d967),
            ),
          ],
        ),
      ),
    ),
  );
}

Future<void> _createAndShowInvite(BuildContext context,
    MobileController controller, KaedeGuild guild, KaedeChannel channel) async {
  final account = controller.currentState.user?.ref;
  if (account == null) return;
  final restrictions = await showInviteRestrictions(context);
  if (restrictions == null ||
      !context.mounted ||
      controller.currentState.user?.ref != account) {
    return;
  }
  final liveGuild = liveGuildByRef(controller.currentState, guild.ref);
  final liveChannel = liveGuild?.channels
      .where((candidate) => candidate.ref == channel.ref)
      .firstOrNull;
  final stillAllowed = liveGuild != null &&
      liveChannel != null &&
      guildInviteCreationTargets(
        liveGuild.channels,
        isOwner: controller.currentState.user?.ref == liveGuild.ownerRef,
      ).any((candidate) => candidate.ref == liveChannel.ref);
  if (!stillAllowed) {
    ScaffoldMessenger.of(context).showSnackBar(
      SnackBar(
        content: Text(
          L10n.of(context)
              .ui_invite_permissions_changed_before_the_invite__47558fce,
        ),
      ),
    );
    return;
  }
  try {
    final result = await controller.repository.createInvite(liveGuild.ref, {
      'channel_id': liveChannel.ref.wire,
      'max_age_seconds': restrictions.$1,
      'max_uses': restrictions.$2,
    });
    if (!context.mounted || controller.currentState.user?.ref != account) {
      return;
    }
    final code = '${result['code'] ?? ''}';
    if (code.isEmpty) {
      showActionFeedback(context, L10n.of(context).ui_invite_created_17733c5a);
      return;
    }
    await showDialog<void>(
      context: context,
      barrierDismissible: false,
      builder: (_) => GuildInviteDialog(
        account: account,
        channelName: liveChannel.name ?? 'channel',
        link:
            'https://${liveGuild.ref.domain.value}/invite/${Uri.encodeComponent(code)}',
      ),
    );
  } on Object catch (error) {
    if (context.mounted) {
      ScaffoldMessenger.of(context).showSnackBar(SnackBar(
        content: Text(userFacingError(
          error,
          summary: L10n.of(context).ui_could_not_create_the_invite_3b4edd17,
        )),
      ));
    }
  }
}

final class ConversationCompactHeader extends StatelessWidget {
  const ConversationCompactHeader({
    super.key,
    this.leading,
    this.avatar,
    required this.title,
    this.subtitle,
    this.onRename,
    this.actions = const [],
  });

  final Widget? leading;
  final Widget? avatar;
  final String title;
  final String? subtitle;
  final VoidCallback? onRename;
  final List<Widget> actions;

  Widget _title(BuildContext context) {
    final label = Column(
      mainAxisAlignment: MainAxisAlignment.center,
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Text(
          title,
          maxLines: 1,
          overflow: TextOverflow.ellipsis,
          style: TextStyle(
            fontSize: 17,
            fontWeight: FontWeight.w700,
            letterSpacing: -.2,
          ),
        ),
        if (subtitle?.isNotEmpty == true)
          Text(
            subtitle!,
            maxLines: 1,
            overflow: TextOverflow.ellipsis,
            style: TextStyle(
              color: context.kaede.muted,
              fontSize: 11.5,
              height: 1.25,
            ),
          ),
      ],
    );
    if (onRename == null) return label;
    return Material(
      color: Colors.transparent,
      child: InkWell(
        onTap: onRename,
        onLongPress: onRename,
        borderRadius: BorderRadius.circular(KaedeRadius.medium),
        child: Row(
          children: [
            Flexible(child: label),
            SizedBox(width: 6),
            Icon(Icons.edit_outlined, size: 16, color: context.kaede.muted),
          ],
        ),
      ),
    );
  }

  @override
  Widget build(BuildContext context) => DecoratedBox(
        decoration: BoxDecoration(
          color: Theme.of(context).colorScheme.surfaceDim,
          border: Border(
            bottom: BorderSide(
              color: Theme.of(context).colorScheme.outlineVariant,
            ),
          ),
        ),
        child: SizedBox(
          height: 58,
          child: Row(
            children: [
              if (leading != null) leading!,
              if (avatar != null) ...[
                if (leading == null) SizedBox(width: 14),
                SizedBox.square(dimension: 34, child: avatar),
                SizedBox(width: 10),
              ] else if (leading == null)
                SizedBox(width: 16),
              Expanded(
                child: _title(context),
              ),
              ...actions,
              SizedBox(width: 4),
            ],
          ),
        ),
      );
}

/// Rail entry with the selection pill and unread dot conventions people know
/// from every other guild list. The pill is painted at the rail's left edge
/// while the icon stays centred, so nothing shifts when selection changes.
final class _RailButton extends StatelessWidget {
  const _RailButton({
    required this.label,
    required this.active,
    required this.onTap,
    this.onLongPress,
    this.onSecondaryTap,
    this.badge = 0,
    this.unread = false,
    this.child,
    this.size = 48,
    this.activeColor,
    this.idleColor,
    this.badgeCutoutColor,
    this.border = false,
  });

  final String label;
  final bool active;
  final VoidCallback onTap;
  final VoidCallback? onLongPress;
  final VoidCallback? onSecondaryTap;
  final int badge;
  final bool unread;
  final Widget? child;
  final double size;

  /// Fill used while selected. Guild icons paint themselves, so they leave it
  /// unset and rely on the pill plus the squared corners instead.
  final Color? activeColor;
  final Color? idleColor;
  final Color? badgeCutoutColor;
  final bool border;

  @override
  Widget build(BuildContext context) {
    final radius = BorderRadius.circular(active ? size * .31 : size * .5);
    return SizedBox(
      height: size + 8,
      child: Stack(
        alignment: Alignment.center,
        children: [
          Align(
            alignment: Alignment.centerLeft,
            child: AnimatedContainer(
              duration: Duration(milliseconds: 180),
              curve: Curves.easeOutCubic,
              width: 4,
              height: active ? size * .6 : (unread ? 8.0 : 0.0),
              decoration: BoxDecoration(
                color: context.kaede.text,
                borderRadius: BorderRadius.horizontal(
                  right: Radius.circular(4),
                ),
              ),
            ),
          ),
          Tooltip(
            message: label,
            child: Stack(
              clipBehavior: Clip.none,
              children: [
                Material(
                  color: active
                      ? activeColor ?? context.kaede.selected
                      : idleColor ?? context.kaede.panel,
                  clipBehavior: Clip.antiAlias,
                  shape: RoundedRectangleBorder(
                    borderRadius: radius,
                    side: border
                        ? BorderSide(color: context.kaede.border)
                        : BorderSide.none,
                  ),
                  child: InkWell(
                    onTap: onTap,
                    onLongPress: onLongPress,
                    onSecondaryTap: onSecondaryTap,
                    child: SizedBox.square(
                      dimension: size,
                      child: child ??
                          Center(
                            child: Text(
                              label,
                              style: TextStyle(
                                fontWeight: FontWeight.w700,
                              ),
                            ),
                          ),
                    ),
                  ),
                ),
                if (badge > 0)
                  PositionedDirectional(
                    end: -3,
                    bottom: -3,
                    child: IgnorePointer(
                      child: _RailBadge(
                        key: const ValueKey('rail-badge'),
                        count: badge,
                        cutoutColor: badgeCutoutColor ?? context.kaede.rail,
                      ),
                    ),
                  ),
              ],
            ),
          ),
        ],
      ),
    );
  }
}

final class _RailBadge extends StatelessWidget {
  const _RailBadge({
    super.key,
    required this.count,
    required this.cutoutColor,
  });

  final int count;
  final Color cutoutColor;

  @override
  Widget build(BuildContext context) {
    final text = count > 99
        ? '99+'
        : L10n.of(context).ui_value0_26e9163c(count.toString());
    final scheme = Theme.of(context).colorScheme;
    return MediaQuery.withClampedTextScaling(
      maxScaleFactor: 1.2,
      child: DecoratedBox(
        decoration: BoxDecoration(
          color: cutoutColor,
          borderRadius: BorderRadius.circular(KaedeRadius.pill),
        ),
        child: Padding(
          padding: const EdgeInsets.all(2.5),
          child: DecoratedBox(
            decoration: BoxDecoration(
              color: context.kaede.danger,
              borderRadius: BorderRadius.circular(KaedeRadius.pill),
            ),
            child: ConstrainedBox(
              constraints: const BoxConstraints(minWidth: 17, minHeight: 17),
              child: Padding(
                padding:
                    const EdgeInsets.symmetric(horizontal: 4.5, vertical: 1),
                child: Center(
                  widthFactor: 1,
                  heightFactor: 1,
                  child: Text(
                    text,
                    maxLines: 1,
                    softWrap: false,
                    style: Theme.of(context).textTheme.labelSmall?.copyWith(
                          color: scheme.onError,
                          fontWeight: FontWeight.w800,
                          letterSpacing: 0,
                        ),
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

final class _ChannelUnread extends StatelessWidget {
  const _ChannelUnread({required this.unread, required this.mentions});

  final int unread;
  final int mentions;

  @override
  Widget build(BuildContext context) {
    if (mentions > 0) {
      return Badge(
        backgroundColor: context.kaede.danger,
        textColor: Theme.of(context).colorScheme.onError,
        label: Text(mentions > 99
            ? '99+'
            : L10n.of(context).ui_value0_26e9163c((mentions).toString())),
      );
    }
    return SizedBox.shrink();
  }
}

final class _DmUnread extends StatelessWidget {
  const _DmUnread({required this.unread, required this.mentions});

  final int unread;
  final int mentions;

  @override
  Widget build(BuildContext context) {
    final count = unread > 0 ? unread : mentions;
    if (count <= 0) return SizedBox.shrink();
    return Badge(
      backgroundColor: context.kaede.danger,
      textColor: Theme.of(context).colorScheme.onError,
      label: Text(count > 99
          ? '99+'
          : L10n.of(context).ui_value0_26e9163c((count).toString())),
    );
  }
}

final class _UnreadMarker extends StatelessWidget {
  const _UnreadMarker({required this.visible});

  final bool visible;

  @override
  Widget build(BuildContext context) => SizedBox(
        width: 4,
        child: Center(
          child: AnimatedContainer(
            duration: Duration(milliseconds: 140),
            curve: Curves.easeOut,
            width: 4,
            height: visible ? 20 : 0,
            decoration: BoxDecoration(
              color: context.kaede.coral,
              borderRadius: BorderRadius.circular(4),
            ),
          ),
        ),
      );
}

int _guildMentions(MobileState state, KaedeGuild guild) {
  var total = guild.channels.fold(
    0,
    (count, channel) => count + (state.mentionCounts[channel.ref] ?? 0),
  );
  for (final thread in state.threads) {
    if (thread.guildRef == guild.ref) {
      total += state.mentionCounts[thread.ref] ?? 0;
    }
  }
  return total;
}

bool _guildUnread(MobileState state, KaedeGuild guild) {
  if (state.isGuildMuted(guild.ref)) return false;
  return guildHasUnreadOrMentions(state, guild);
}

final class _FriendsPage extends ConsumerStatefulWidget {
  const _FriendsPage({required this.onOpenChat});

  final VoidCallback onOpenChat;

  @override
  ConsumerState<_FriendsPage> createState() => _FriendsPageState();
}

final class _FriendsPageState extends ConsumerState<_FriendsPage> {
  late Future<void> _load;
  bool _showBlocked = false;

  @override
  void initState() {
    super.initState();
    final controller = ref.read(mobileControllerProvider.notifier);
    controller.friendsViewed();
    _load = controller.refreshRelationships();
  }

  Future<void> _retry() async {
    final load =
        ref.read(mobileControllerProvider.notifier).refreshRelationships();
    setState(() => _load = load);
    try {
      await load;
    } on Object {
      // The FutureBuilder displays the load error alongside any saved entries.
    }
  }

  @override
  Widget build(BuildContext context) {
    ref.watch(mobileControllerProvider.select((state) => state.relationships));
    final state = ref.read(mobileControllerProvider);
    final sections = <String, List<Map<String, Object?>>>{
      'friend': <Map<String, Object?>>[],
      'pending_in': <Map<String, Object?>>[],
      'pending_out': <Map<String, Object?>>[],
      'blocked': <Map<String, Object?>>[],
    };
    for (final relationship in state.relationships) {
      sections['${relationship['type']}']?.add(relationship);
    }
    final blocked = sections['blocked']!;
    final empty = _showBlocked
        ? blocked.isEmpty
        : sections['friend']!.isEmpty &&
            sections['pending_in']!.isEmpty &&
            sections['pending_out']!.isEmpty;
    final strings = L10n.of(context);
    return FutureBuilder<void>(
      future: _load,
      builder: (context, snapshot) => RefreshIndicator(
        onRefresh: _retry,
        child: ListView(
          physics: const AlwaysScrollableScrollPhysics(),
          padding: EdgeInsets.fromLTRB(14, 12, 14, 32),
          children: [
            SegmentedButton<bool>(
              showSelectedIcon: false,
              segments: [
                ButtonSegment(
                  value: false,
                  icon: Icon(Icons.people_outline_rounded),
                  label: Text(strings.ui_friends_63cc7b7a),
                ),
                ButtonSegment(
                  value: true,
                  icon: Icon(Icons.shield_outlined),
                  label: Text(strings.ui_blocked_e378ac53),
                ),
              ],
              selected: {_showBlocked},
              onSelectionChanged: (selection) =>
                  setState(() => _showBlocked = selection.single),
            ),
            if (!_showBlocked) ...[
              SizedBox(height: 12),
              ActionButton(
                onPressed: () => _textAction(
                    context,
                    'Add a friend',
                    'Username or username@server',
                    ref.read(mobileControllerProvider.notifier).requestFriend),
                icon: Icon(Icons.person_add_alt_1_rounded),
                label: Text(L10n.of(context).ui_add_friend_6a7bbb34),
              ),
              SizedBox(height: 6),
              Padding(
                padding: EdgeInsets.symmetric(horizontal: 4),
                child: Text(
                  L10n.of(context)
                      .ui_friends_live_on_their_own_home_server_use_the_ac7f516d,
                  style: TextStyle(color: context.kaede.muted, fontSize: 12.5),
                ),
              ),
            ],
            if (snapshot.hasError &&
                snapshot.connectionState == ConnectionState.done)
              _MemberListError(
                message: userFacingError(snapshot.error!,
                    summary: L10n.of(context).ui_could_not_load_value0_786258fa(
                        L10n.of(context).ui_friends_63cc7b7a)),
                onRetry: _retry,
              )
            else if (empty &&
                snapshot.connectionState == ConnectionState.waiting)
              const Center(child: ActionProgress())
            else if (empty)
              Padding(
                padding: EdgeInsets.only(top: 40),
                child: _showBlocked
                    ? _EmptyNavigation(
                        icon: Icons.shield_outlined,
                        title: strings.friendsNoBlocked,
                        body: strings.friendsBlockedHint,
                      )
                    : _EmptyNavigation(
                        icon: Icons.people_outline_rounded,
                        title: L10n.of(context).ui_no_friends_yet_07ad5fe9,
                        body: 'Send a request to start a conversation.',
                      ),
              ),
            if (_showBlocked && blocked.isNotEmpty)
              _RelationshipSection(
                title: '${strings.ui_blocked_e378ac53} (${blocked.length})',
                relationships: blocked,
                onOpenChat: widget.onOpenChat,
              ),
            if (!_showBlocked) ...[
              if (sections['pending_in']!.isNotEmpty)
                _RelationshipSection(
                  title: L10n.of(context).ui_incoming_requests_8955d605,
                  relationships: sections['pending_in']!,
                  onOpenChat: widget.onOpenChat,
                ),
              if (sections['pending_out']!.isNotEmpty)
                _RelationshipSection(
                  title: L10n.of(context).ui_sent_requests_cfdb71db,
                  relationships: sections['pending_out']!,
                  onOpenChat: widget.onOpenChat,
                ),
              if (sections['friend']!.isNotEmpty)
                _RelationshipSection(
                  title: L10n.of(context).ui_friends_value0_af4de1cd(
                      (sections['friend']!.length).toString()),
                  relationships: sections['friend']!,
                  onOpenChat: widget.onOpenChat,
                ),
            ],
          ],
        ),
      ),
    );
  }
}

final class _RelationshipSection extends ConsumerWidget {
  const _RelationshipSection({
    required this.title,
    required this.relationships,
    required this.onOpenChat,
  });

  final String title;
  final List<Map<String, Object?>> relationships;
  final VoidCallback onOpenChat;

  @override
  Widget build(BuildContext context, WidgetRef ref) => Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          Padding(
            padding: EdgeInsets.fromLTRB(4, 20, 4, 6),
            child: Text(
              title.toUpperCase(),
              style: TextStyle(
                color: context.kaede.muted,
                fontSize: 11,
                fontWeight: FontWeight.w800,
                letterSpacing: .9,
              ),
            ),
          ),
          for (final relationship in relationships)
            _RelationshipTile(
                relationship: relationship, onOpenChat: onOpenChat),
        ],
      );
}

final class _RelationshipTile extends ConsumerWidget {
  const _RelationshipTile(
      {required this.relationship, required this.onOpenChat});

  final Map<String, Object?> relationship;
  final VoidCallback onOpenChat;

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final snapshot = relationshipUser(relationship);
    if (snapshot == null) return SizedBox.shrink();
    // Rebuild only when this relationship's profile or presence changes;
    // unrelated profile and presence updates leave this row untouched.
    final projection = ref.watch(mobileControllerProvider.select((state) {
      final user = state.userProfiles[snapshot.ref] ?? snapshot;
      final presence = user.ref == state.user?.ref
          ? state.presencePreference
          : state.presenceByUser[user.ref] ?? user.presence;
      return (user: user, presence: presence);
    }));
    final user = projection.user;
    final presence = projection.presence;
    final type = '${relationship['type']}';
    return Padding(
      padding: EdgeInsets.only(bottom: 6),
      child: Material(
        color: context.kaede.panel,
        borderRadius: BorderRadius.circular(KaedeRadius.medium),
        child: InkWell(
          onTap: () =>
              showUserProfile(context, user, presence, onOpenChat: onOpenChat),
          borderRadius: BorderRadius.circular(KaedeRadius.medium),
          child: Container(
            padding: EdgeInsets.fromLTRB(12, 9, 6, 9),
            decoration: BoxDecoration(
              borderRadius: BorderRadius.circular(KaedeRadius.medium),
              border: Border.all(color: context.kaede.border),
            ),
            child: Row(
              children: [
                UserAvatar(
                  user: user,
                  radius: 19,
                  presence: presence,
                  ringColor: context.kaede.panel,
                ),
                SizedBox(width: 12),
                Expanded(
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Text(
                        user.name,
                        maxLines: 1,
                        overflow: TextOverflow.ellipsis,
                        style: TextStyle(
                          fontWeight: FontWeight.w600,
                          fontSize: 14.5,
                        ),
                      ),
                      Text(
                        user.profileResolved
                            ? user.handle
                            : L10n.of(context)
                                .ui_profile_unavailable_refreshes_automatically_9ef31289,
                        maxLines: 1,
                        overflow: TextOverflow.ellipsis,
                        style: TextStyle(
                          color: context.kaede.muted,
                          fontSize: 12,
                        ),
                      ),
                    ],
                  ),
                ),
                if (!userProfileSupportsFriendshipActions(user))
                  ActionButton(
                    kind: ActionButtonKind.icon,
                    tooltip: L10n.of(context).ui_message_ae0ed984,
                    onPressed: user.profileResolved
                        ? () => _openDm(context, ref, user, onOpenChat)
                        : null,
                    icon: Icon(Icons.chat_bubble_outline_rounded),
                  )
                else
                  switch (type) {
                    'pending_in' => Row(
                        mainAxisSize: MainAxisSize.min,
                        children: [
                          ActionButton(
                            kind: ActionButtonKind.icon,
                            tooltip: L10n.of(context).ui_accept_50b26149,
                            style: IconButton.styleFrom(
                              foregroundColor: context.kaede.mint,
                            ),
                            onPressed: () => _relationshipAction(
                                context,
                                () => ref
                                    .read(mobileControllerProvider.notifier)
                                    .acceptFriend(user.ref)),
                            icon: Icon(Icons.check_circle_rounded),
                          ),
                          ActionButton(
                            kind: ActionButtonKind.icon,
                            tooltip: L10n.of(context).ui_decline_58eaef39,
                            onPressed: () => _relationshipAction(
                                context,
                                () => ref
                                    .read(mobileControllerProvider.notifier)
                                    .removeRelationship(user.ref)),
                            icon: Icon(Icons.cancel_outlined),
                          ),
                        ],
                      ),
                    'friend' => ActionButton(
                        kind: ActionButtonKind.icon,
                        tooltip: L10n.of(context).ui_message_ae0ed984,
                        onPressed: user.profileResolved
                            ? () => _openDm(context, ref, user, onOpenChat)
                            : null,
                        icon: Icon(Icons.chat_bubble_outline_rounded),
                      ),
                    'blocked' => ActionButton(
                        kind: ActionButtonKind.text,
                        onPressed: () => _relationshipAction(
                            context,
                            () => ref
                                .read(mobileControllerProvider.notifier)
                                .setUserBlocked(user, false)),
                        child: Text(L10n.of(context).ui_unblock_987c7d5f),
                      ),
                    _ => ActionButton(
                        kind: ActionButtonKind.icon,
                        tooltip: L10n.of(context).ui_cancel_request_28568fb6,
                        onPressed: () => _relationshipAction(
                            context,
                            () => ref
                                .read(mobileControllerProvider.notifier)
                                .removeRelationship(user.ref)),
                        icon: Icon(Icons.close_rounded),
                      ),
                  },
              ],
            ),
          ),
        ),
      ),
    );
  }
}

Future<void> _relationshipAction(
    BuildContext context, Future<void> Function() action) async {
  try {
    await action();
  } on Object catch (error) {
    if (context.mounted) {
      ScaffoldMessenger.of(context).showSnackBar(SnackBar(
        content: Text(userFacingError(
          error,
          summary:
              L10n.of(context).ui_could_not_update_the_relationship_61b322b3,
        )),
      ));
    }
  }
}

Future<void> _openDm(BuildContext context, WidgetRef ref, KaedeUser user,
    VoidCallback onOpenChat) async {
  if (!user.profileResolved) return;
  try {
    final dm = await ref
        .read(mobileControllerProvider.notifier)
        .repository
        .openDm(user.handle);
    await ref.read(mobileControllerProvider.notifier).refreshNavigation();
    await ref.read(mobileControllerProvider.notifier).selectDm(dm);
    onOpenChat();
  } on Object catch (error) {
    if (context.mounted) {
      ScaffoldMessenger.of(context).showSnackBar(SnackBar(
        content: Text(userFacingError(
          error,
          summary:
              L10n.of(context).ui_could_not_open_the_direct_message_0370d958,
        )),
      ));
    }
  }
}

final class _DmAvatar extends StatelessWidget {
  const _DmAvatar({required this.channel, required this.self, this.presence});

  final KaedeChannel channel;
  final KaedeUser? self;
  final PresenceStatus? presence;

  @override
  Widget build(BuildContext context) {
    final recipients = channel.recipients
        .where((user) => self == null || user.ref != self!.ref)
        .toList();
    if (channel.conversationType == 'group') {
      if (recipients.length < 2) {
        return CircleAvatar(
          radius: 20,
          backgroundColor: context.kaede.raised,
          foregroundColor: context.kaede.textSoft,
          child: Icon(Icons.group_rounded, size: 20),
        );
      }
      // Two overlapping avatars read as a group at a glance.
      return SizedBox.square(
        dimension: 40,
        child: Stack(
          children: [
            Positioned(
              right: 0,
              bottom: 0,
              child: UserAvatar(user: recipients[1], radius: 13),
            ),
            Positioned(
              left: 0,
              top: 0,
              child: Container(
                padding: EdgeInsets.all(1.5),
                decoration: BoxDecoration(
                  color: context.kaede.sidebar,
                  shape: BoxShape.circle,
                ),
                child: UserAvatar(user: recipients.first, radius: 13),
              ),
            ),
          ],
        ),
      );
    }
    if (recipients.isNotEmpty) {
      return UserAvatar(
        user: recipients.first,
        radius: 20,
        presence: presence,
      );
    }
    return CircleAvatar(
      radius: 20,
      backgroundColor: context.kaede.raised,
      foregroundColor: context.kaede.textSoft,
      child: Icon(Icons.group_rounded, size: 20),
    );
  }
}

Future<String?> showNewMessageDialog(
  BuildContext context,
  List<KaedeUser> friends,
) {
  var input = '';
  var submitted = false;
  return showDialog<String>(
    context: context,
    builder: (context) => StatefulBuilder(
      builder: (context, setDialogState) {
        final query = input.trim().toLowerCase();
        final matches = friends
            .where((friend) =>
                friend.name.toLowerCase().contains(query) ||
                friend.username.toLowerCase().contains(query) ||
                friend.handle.toLowerCase().contains(query))
            .toList();
        void submit(String handle) {
          if (submitted || handle.trim().isEmpty) return;
          submitted = true;
          Navigator.pop(context, handle.trim());
        }

        return AlertDialog(
          title: const Text('New message'),
          content: SizedBox(
            width: 440,
            height: 360,
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: [
                TextField(
                  decoration: const InputDecoration(
                    labelText: 'Search friends or enter a handle',
                    hintText: '@friend@example.net',
                  ),
                  autocorrect: false,
                  textInputAction: TextInputAction.go,
                  onChanged: (value) => setDialogState(() => input = value),
                  onSubmitted: submit,
                ),
                const SizedBox(height: 12),
                Expanded(
                  child: matches.isEmpty
                      ? Center(
                          child: Text(friends.isEmpty
                              ? 'No friends yet. Enter a handle to start a conversation.'
                              : 'No matching friends. You can still enter a full handle.'),
                        )
                      : ListView.builder(
                          itemCount: matches.length,
                          itemBuilder: (context, index) {
                            final friend = matches[index];
                            return ListTile(
                              contentPadding: EdgeInsets.zero,
                              leading: UserAvatar(user: friend),
                              title: Text(friend.name,
                                  maxLines: 1, overflow: TextOverflow.ellipsis),
                              subtitle: Text(friend.handle,
                                  maxLines: 1, overflow: TextOverflow.ellipsis),
                              trailing: const Icon(Icons.chat_bubble_outline),
                              onTap: () => submit(friend.handle),
                            );
                          },
                        ),
                ),
              ],
            ),
          ),
          actions: [
            ActionButton(
              kind: ActionButtonKind.text,
              onPressed: () => Navigator.pop(context),
              child: Text(L10n.of(context).ui_cancel_35afca3b),
            ),
            ActionButton(
              onPressed: query.isEmpty ? null : () => submit(input),
              child: const Text('Start conversation'),
            ),
          ],
        );
      },
    ),
  );
}

Future<void> _newConversationAction(
  BuildContext context,
  WidgetRef ref,
  MobileState state,
  VoidCallback onOpenChannel,
) async {
  final mode = await showModalBottomSheet<String>(
    context: context,
    builder: (context) => SafeArea(
      child: Column(
        mainAxisSize: MainAxisSize.min,
        children: [
          ListTile(
            leading: Icon(Icons.person_outline_rounded),
            title: Text(L10n.of(context).ui_direct_message_6e16acb3),
            subtitle: Text(L10n.of(context)
                .ui_start_a_private_conversation_with_one_person_c51df8ab),
            onTap: () => Navigator.pop(context, 'direct'),
          ),
          ListTile(
            leading: Icon(Icons.group_outlined),
            title: Text(L10n.of(context).ui_create_group_dm_f99283c5),
            subtitle:
                Text(L10n.of(context).ui_choose_two_or_more_friends_b5c6938d),
            onTap: () => Navigator.pop(context, 'group'),
          ),
        ],
      ),
    ),
  );
  if (!context.mounted || mode == null) return;
  final friends = state.relationships
      .where((item) => '${item['type']}' == 'friend' && item['user'] is Map)
      .map((item) => KaedeUser.fromJson(
            Map<String, Object?>.from(item['user']! as Map),
          ))
      .toList();
  if (mode == 'direct') {
    final handle = await showNewMessageDialog(context, friends);
    if (handle == null || !context.mounted) return;
    await _runVisibleAction(context, 'Could not start conversation', () async {
      final dm = await ref
          .read(mobileControllerProvider.notifier)
          .repository
          .openDm(handle);
      await ref.read(mobileControllerProvider.notifier).refreshNavigation();
      onOpenChannel();
      unawaited(ref.read(mobileControllerProvider.notifier).selectDm(dm));
    });
    return;
  }
  final name = TextEditingController();
  final selected = <EntityRef>{};
  final submitted = await showDialog<bool>(
    context: context,
    builder: (context) => StatefulBuilder(
      builder: (context, setDialogState) => AlertDialog(
        title: Text(L10n.of(context).ui_create_group_dm_f99283c5),
        content: SizedBox(
          width: 440,
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              TextField(
                controller: name,
                maxLength: 100,
                decoration: InputDecoration(
                  labelText: L10n.of(context).ui_group_name_1f8de81f,
                  hintText: L10n.of(context).ui_optional_fdd15019,
                ),
              ),
              Align(
                alignment: Alignment.centerLeft,
                child: Text(L10n.of(context)
                    .ui_value0_of_9_friends_selected_3c57a378(
                        (selected.length).toString())),
              ),
              SizedBox(height: 8),
              SizedBox(
                height: 320,
                child: ListView(
                  children: [
                    for (final friend in friends)
                      CheckboxListTile(
                        value: selected.contains(friend.ref),
                        secondary: UserAvatar(user: friend),
                        title: Text(friend.name),
                        subtitle: Text(friend.handle),
                        onChanged: selected.length >= 9 &&
                                !selected.contains(friend.ref)
                            ? null
                            : (_) => setDialogState(() {
                                  if (!selected.add(friend.ref)) {
                                    selected.remove(friend.ref);
                                  }
                                }),
                      ),
                  ],
                ),
              ),
            ],
          ),
        ),
        actions: [
          ActionButton(
              kind: ActionButtonKind.text,
              onPressed: () => Navigator.pop(context, false),
              child: Text(L10n.of(context).ui_cancel_35afca3b)),
          ActionButton(
            onPressed:
                selected.length < 2 ? null : () => Navigator.pop(context, true),
            child: Text(L10n.of(context).ui_create_990de47d),
          ),
        ],
      ),
    ),
  );
  if (submitted != true || !context.mounted) return;
  try {
    final handles = friends
        .where((friend) => selected.contains(friend.ref))
        .map((friend) => friend.handle)
        .toList();
    final dm = await ref
        .read(mobileControllerProvider.notifier)
        .repository
        .createGroupDm(
          handles,
          name: name.text.trim().isEmpty ? null : name.text.trim(),
        );
    await ref.read(mobileControllerProvider.notifier).refreshNavigation();
    onOpenChannel();
    unawaited(ref.read(mobileControllerProvider.notifier).selectDm(dm));
  } on Object catch (error) {
    if (context.mounted) {
      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(content: Text(userFacingError(error))),
      );
    }
  } finally {
    name.dispose();
  }
}

Future<void> _textAction(
  BuildContext context,
  String title,
  String hint,
  Future<void> Function(String value) action,
) async {
  final value = await showSettingsTextDialog(
    context,
    title: title,
    label: hint,
    actionLabel: 'Continue',
    useHint: true,
  );
  if (value?.isNotEmpty == true) {
    try {
      await action(value!);
    } on Object catch (error) {
      if (!context.mounted) return;
      ScaffoldMessenger.of(context).showSnackBar(SnackBar(
        content: Text(userFacingError(
          error,
          summary: L10n.of(context)
              .ui_could_not_complete_value0_5e6e6ede((title).toString()),
        )),
      ));
    }
  }
}

Future<void> _runVisibleAction(
  BuildContext context,
  String summary,
  Future<void> Function() action,
) async {
  try {
    await action();
  } on Object catch (error) {
    if (!context.mounted) return;
    ScaffoldMessenger.of(context).showSnackBar(SnackBar(
      content: Text(userFacingError(error, summary: summary)),
    ));
  }
}

extension _LastOrNull<T> on List<T> {
  T? get lastOrNull => isEmpty ? null : last;
}
