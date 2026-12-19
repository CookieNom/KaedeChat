import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:kaede_mobile/src/app/mobile_controller.dart';
import 'package:kaede_mobile/src/core/errors.dart';
import 'package:kaede_mobile/src/domain/models.dart';
import 'package:kaede_mobile/src/features/shared/action_feedback.dart';
import 'package:kaede_mobile/src/features/shared/remote_media.dart';
import 'package:kaede_mobile/src/features/shared/settings_ui.dart';
import 'package:kaede_mobile/src/l10n/language_controller.dart';
import 'package:kaede_mobile/src/theme/kaede_theme.dart';

bool guildHasUnreadOrMentions(MobileState state, KaedeGuild guild) {
  for (final channel in guild.channels) {
    if ((state.unreadCounts[channel.ref] ?? 0) > 0 ||
        (state.mentionCounts[channel.ref] ?? 0) > 0) {
      return true;
    }
  }
  for (final thread in state.threads) {
    if (thread.guildRef == guild.ref &&
        ((state.unreadCounts[thread.ref] ?? 0) > 0 ||
            (state.mentionCounts[thread.ref] ?? 0) > 0)) {
      return true;
    }
  }
  return false;
}

DateTime? muteExpiryForChoice(String choice, [DateTime? now]) {
  final base = (now ?? DateTime.now()).toUtc();
  return switch (choice) {
    '15m' => base.add(const Duration(minutes: 15)),
    '1h' => base.add(const Duration(hours: 1)),
    '3h' => base.add(const Duration(hours: 3)),
    '8h' => base.add(const Duration(hours: 8)),
    '24h' => base.add(const Duration(hours: 24)),
    _ => null,
  };
}

String? formatGuildMuteSubtitle(
  BuildContext context,
  GuildNotificationSettings settings, [
  DateTime? now,
]) {
  if (!settings.isMuted(now)) return null;
  final expires = settings.muteExpiresAt;
  final labels = L10n.of(context);
  if (expires == null) return labels.guild_muted_indefinitely;
  final local = expires.toLocal();
  final currentLocal = (now ?? DateTime.now()).toLocal();
  final localizations = MaterialLocalizations.of(context);
  final timeText = localizations.formatTimeOfDay(
    TimeOfDay.fromDateTime(local),
  );
  final sameDay = local.year == currentLocal.year &&
      local.month == currentLocal.month &&
      local.day == currentLocal.day;
  final formatted =
      sameDay ? timeText : '${localizations.formatShortDate(local)}, $timeText';
  return labels.guild_muted_until(formatted);
}

Future<String?> showGuildMuteDurationSheet(
  BuildContext context, {
  String? selected,
}) {
  final labels = L10n.of(context);
  return showSettingsChoiceSheet(
    context,
    title: labels.guild_mute_duration_title,
    selected: selected,
    choices: <SettingsChoice>[
      SettingsChoice('15m', labels.guild_mute_15m),
      SettingsChoice('1h', labels.guild_mute_1h),
      SettingsChoice('3h', labels.guild_mute_3h),
      SettingsChoice('8h', labels.guild_mute_8h),
      SettingsChoice('24h', labels.guild_mute_24h),
      SettingsChoice('indefinite', labels.guild_mute_indefinite),
    ],
  );
}

Future<void> confirmAndLeaveGuild(
  BuildContext context,
  MobileController controller,
  KaedeGuild guild,
) async {
  final labels = L10n.of(context);
  final confirmed = await showSettingsConfirmation(
    context,
    title: '${labels.ui_leave_guild_a37329a3}?',
    message: guild.name,
    actionLabel: labels.ui_leave_guild_a37329a3,
  );
  if (!confirmed || !context.mounted) return;
  try {
    await controller.repository.leaveGuild(guild.ref);
    unawaited(controller.refreshNavigation());
  } on Object catch (error) {
    if (!context.mounted) return;
    showActionFeedback(
      context,
      userFacingError(error, summary: labels.debug_action_failed),
      error: true,
    );
  }
}

Future<void> showGuildQuickActionsSheet(
  BuildContext context, {
  required KaedeGuild guild,
  VoidCallback? onOpenServerSettings,
  VoidCallback? onCreateEvent,
  VoidCallback? onInvitePeople,
}) =>
    showModalBottomSheet<void>(
      context: context,
      isScrollControlled: true,
      showDragHandle: true,
      builder: (_) => _GuildQuickActionsSheet(
        guild: guild,
        onOpenServerSettings: onOpenServerSettings,
        onCreateEvent: onCreateEvent,
        onInvitePeople: onInvitePeople,
      ),
    );

final class _GuildQuickActionsSheet extends ConsumerStatefulWidget {
  const _GuildQuickActionsSheet({
    required this.guild,
    this.onOpenServerSettings,
    this.onCreateEvent,
    this.onInvitePeople,
  });

  final KaedeGuild guild;
  final VoidCallback? onOpenServerSettings;
  final VoidCallback? onCreateEvent;
  final VoidCallback? onInvitePeople;

  @override
  ConsumerState<_GuildQuickActionsSheet> createState() =>
      _GuildQuickActionsSheetState();
}

final class _GuildQuickActionsSheetState
    extends ConsumerState<_GuildQuickActionsSheet> {
  var _busy = false;

  Future<void> _markRead(MobileController controller) async {
    if (_busy) return;
    setState(() => _busy = true);
    try {
      await controller.markGuildRead(widget.guild.ref);
      if (mounted) Navigator.of(context).pop();
    } on Object catch (error) {
      if (!mounted) return;
      showActionFeedback(
        context,
        userFacingError(
          error,
          summary: L10n.of(context).chat_mark_read_failed,
        ),
        error: true,
      );
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  Future<void> _toggleMute(
    MobileController controller,
    GuildNotificationSettings settings,
  ) async {
    if (_busy) return;
    final labels = L10n.of(context);
    if (settings.isMuted()) {
      setState(() => _busy = true);
      try {
        await controller.updateGuildNotificationSettings(
          widget.guild.ref,
          muted: false,
          muteExpiresAt: null,
          includeMuteExpiresAt: true,
        );
        if (mounted) Navigator.of(context).pop();
      } on Object catch (error) {
        if (!mounted) return;
        showActionFeedback(
          context,
          userFacingError(
            error,
            summary: labels.guild_notifications_save_failed,
          ),
          error: true,
        );
      } finally {
        if (mounted) setState(() => _busy = false);
      }
      return;
    }
    final choice = await showGuildMuteDurationSheet(context);
    if (choice == null || !mounted) return;
    final expiry = muteExpiryForChoice(choice);
    setState(() => _busy = true);
    try {
      await controller.updateGuildNotificationSettings(
        widget.guild.ref,
        muted: true,
        muteExpiresAt: expiry,
        includeMuteExpiresAt: true,
      );
      if (mounted) Navigator.of(context).pop();
    } on Object catch (error) {
      if (!mounted) return;
      showActionFeedback(
        context,
        userFacingError(
          error,
          summary: labels.guild_notifications_save_failed,
        ),
        error: true,
      );
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    final state = ref.watch(mobileControllerProvider);
    final controller = ref.read(mobileControllerProvider.notifier);
    final labels = L10n.of(context);
    final liveGuild = state.guilds
            .where((candidate) => candidate.ref == widget.guild.ref)
            .firstOrNull ??
        widget.guild;
    final settings = state.guildNotificationSettingsFor(liveGuild.ref);
    final isMuted = settings.isMuted();
    final muteSubtitle = formatGuildMuteSubtitle(context, settings);
    final hasUnread = guildHasUnreadOrMentions(state, liveGuild);
    final isOwner = state.user?.ref == liveGuild.ownerRef;

    return SafeArea(
      child: Padding(
        padding: EdgeInsets.fromLTRB(
          16,
          4,
          16,
          MediaQuery.of(context).viewInsets.bottom + 16,
        ),
        child: ConstrainedBox(
          constraints: const BoxConstraints(maxWidth: 560),
          child: SingleChildScrollView(
            child: Column(
              mainAxisSize: MainAxisSize.min,
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: [
                Padding(
                  padding: const EdgeInsets.fromLTRB(4, 0, 4, 14),
                  child: Row(
                    children: [
                      GuildIcon(guild: liveGuild, size: 42, borderRadius: 13),
                      const SizedBox(width: 12),
                      Expanded(
                        child: Column(
                          crossAxisAlignment: CrossAxisAlignment.start,
                          children: [
                            Text(
                              liveGuild.name,
                              maxLines: 1,
                              overflow: TextOverflow.ellipsis,
                              style: Theme.of(context).textTheme.titleMedium,
                            ),
                            Text(
                              liveGuild.ref.domain.value,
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
                    ],
                  ),
                ),
                SettingsRow(
                  key: const ValueKey('guild-quick-mark-read'),
                  title: labels.guild_mark_server_read,
                  subtitle:
                      hasUnread ? null : labels.guild_mark_server_read_empty,
                  leading: const Icon(Icons.done_all_rounded, size: 20),
                  enabled: hasUnread && !_busy,
                  divider: true,
                  onTap:
                      hasUnread && !_busy ? () => _markRead(controller) : null,
                ),
                SettingsRow(
                  key: const ValueKey('guild-quick-mute-toggle'),
                  title: isMuted
                      ? labels.guild_unmute_server
                      : labels.guild_mute_server,
                  subtitle: muteSubtitle,
                  leading: Icon(
                    isMuted
                        ? Icons.notifications_active_outlined
                        : Icons.notifications_off_outlined,
                    size: 20,
                  ),
                  enabled: !_busy,
                  divider: true,
                  onTap: _busy ? null : () => _toggleMute(controller, settings),
                ),
                SettingsRow.chevron(
                  key: const ValueKey('guild-quick-notifications'),
                  title: labels.guild_notification_settings,
                  leading: const Icon(Icons.notifications_outlined, size: 20),
                  enabled: !_busy,
                  divider: true,
                  onTap: _busy
                      ? null
                      : () {
                          final navigator = Navigator.of(context);
                          final rootContext = navigator.context;
                          navigator.pop();
                          unawaited(
                            showGuildNotificationSettingsSheet(
                              rootContext,
                              guild: liveGuild,
                            ),
                          );
                        },
                ),
                SettingsRow.chevron(
                  key: const ValueKey('guild-quick-privacy'),
                  title: labels.guild_privacy_settings,
                  leading: const Icon(Icons.shield_outlined, size: 20),
                  enabled: !_busy,
                  divider: widget.onInvitePeople != null ||
                      widget.onCreateEvent != null ||
                      widget.onOpenServerSettings != null ||
                      !isOwner,
                  onTap: _busy
                      ? null
                      : () {
                          final navigator = Navigator.of(context);
                          final rootContext = navigator.context;
                          navigator.pop();
                          unawaited(
                            showGuildPrivacySettingsSheet(
                              rootContext,
                              guild: liveGuild,
                            ),
                          );
                        },
                ),
                if (widget.onInvitePeople != null)
                  SettingsRow(
                    title: labels.ui_invite_people_a3ce4cb3,
                    leading: const Icon(
                      Icons.person_add_alt_1_outlined,
                      size: 20,
                    ),
                    enabled: !_busy,
                    divider: widget.onCreateEvent != null ||
                        widget.onOpenServerSettings != null ||
                        !isOwner,
                    onTap: _busy
                        ? null
                        : () {
                            Navigator.of(context).pop();
                            widget.onInvitePeople!();
                          },
                  ),
                if (widget.onCreateEvent != null)
                  SettingsRow(
                    title: labels.ui_create_event_2890a125,
                    leading: const Icon(
                      Icons.event_available_outlined,
                      size: 20,
                    ),
                    enabled: !_busy,
                    divider: widget.onOpenServerSettings != null || !isOwner,
                    onTap: _busy
                        ? null
                        : () {
                            Navigator.of(context).pop();
                            widget.onCreateEvent!();
                          },
                  ),
                if (widget.onOpenServerSettings != null)
                  SettingsRow.chevron(
                    title: labels.ui_server_settings_29034fa3,
                    leading: const Icon(Icons.settings_outlined, size: 20),
                    enabled: !_busy,
                    divider: !isOwner,
                    onTap: _busy
                        ? null
                        : () {
                            Navigator.of(context).pop();
                            widget.onOpenServerSettings!();
                          },
                  ),
                if (!isOwner)
                  SettingsRow(
                    title: labels.ui_leave_guild_a37329a3,
                    leading: Icon(
                      Icons.logout_rounded,
                      size: 20,
                      color: context.kaede.danger,
                    ),
                    danger: true,
                    enabled: !_busy,
                    onTap: _busy
                        ? null
                        : () {
                            final navigator = Navigator.of(context);
                            final rootContext = navigator.context;
                            navigator.pop();
                            unawaited(
                              confirmAndLeaveGuild(
                                rootContext,
                                controller,
                                liveGuild,
                              ),
                            );
                          },
                  ),
              ],
            ),
          ),
        ),
      ),
    );
  }
}

Future<void> showGuildNotificationSettingsSheet(
  BuildContext context, {
  required KaedeGuild guild,
}) =>
    showModalBottomSheet<void>(
      context: context,
      isScrollControlled: true,
      showDragHandle: true,
      builder: (sheetContext) => SafeArea(
        child: Padding(
          padding: EdgeInsets.fromLTRB(
            20,
            4,
            20,
            MediaQuery.of(sheetContext).viewInsets.bottom + 24,
          ),
          child: ConstrainedBox(
            constraints: const BoxConstraints(maxWidth: 560),
            child: SingleChildScrollView(
              child: Column(
                mainAxisSize: MainAxisSize.min,
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  Text(
                    L10n.of(sheetContext)
                        .guild_notification_settings_title(guild.name),
                    style: Theme.of(sheetContext).textTheme.headlineSmall,
                  ),
                  const SizedBox(height: 14),
                  GuildNotificationSettingsPanel(guild: guild),
                ],
              ),
            ),
          ),
        ),
      ),
    );

final class GuildNotificationSettingsPanel extends ConsumerStatefulWidget {
  const GuildNotificationSettingsPanel({
    required this.guild,
    super.key,
  });

  final KaedeGuild guild;

  @override
  ConsumerState<GuildNotificationSettingsPanel> createState() =>
      _GuildNotificationSettingsPanelState();
}

final class _GuildNotificationSettingsPanelState
    extends ConsumerState<GuildNotificationSettingsPanel> {
  String? _loadError;
  var _saving = false;

  @override
  void initState() {
    super.initState();
    unawaited(_refreshFromServer());
  }

  @override
  void didUpdateWidget(covariant GuildNotificationSettingsPanel oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (oldWidget.guild.ref != widget.guild.ref) {
      _loadError = null;
      unawaited(_refreshFromServer());
    }
  }

  Future<void> _refreshFromServer() async {
    final controller = ref.read(mobileControllerProvider.notifier);
    try {
      final loaded = await controller.repository.guildNotificationSettings(
        widget.guild.ref,
      );
      if (!mounted) return;
      controller.applyGuildNotificationSettings(loaded);
      setState(() => _loadError = null);
    } on Object catch (error) {
      if (!mounted) return;
      setState(() {
        _loadError = userFacingError(
          error,
          summary: L10n.of(context)
              .ui_this_guild_s_notification_preference_could_no_a756f155,
        );
      });
    }
  }

  Future<void> _applyUpdate({
    String? level,
    bool? muted,
    DateTime? muteExpiresAt,
    bool includeMuteExpiresAt = false,
    bool? suppressEveryone,
    bool? suppressRoles,
    bool? mobilePush,
  }) async {
    if (_saving) return;
    setState(() => _saving = true);
    final controller = ref.read(mobileControllerProvider.notifier);
    try {
      await controller.updateGuildNotificationSettings(
        widget.guild.ref,
        level: level,
        muted: muted,
        muteExpiresAt: muteExpiresAt,
        includeMuteExpiresAt: includeMuteExpiresAt,
        suppressEveryone: suppressEveryone,
        suppressRoles: suppressRoles,
        mobilePush: mobilePush,
      );
      if (mounted) setState(() => _loadError = null);
    } on Object catch (error) {
      if (!mounted) return;
      showActionFeedback(
        context,
        userFacingError(
          error,
          summary: L10n.of(context).guild_notifications_save_failed,
        ),
        error: true,
      );
    } finally {
      if (mounted) setState(() => _saving = false);
    }
  }

  Future<void> _handleMuteToggle(bool nextMuted) async {
    if (_saving) return;
    if (!nextMuted) {
      await _applyUpdate(
        muted: false,
        muteExpiresAt: null,
        includeMuteExpiresAt: true,
      );
      return;
    }
    final choice = await showGuildMuteDurationSheet(context);
    if (choice == null || !mounted) return;
    await _applyUpdate(
      muted: true,
      muteExpiresAt: muteExpiryForChoice(choice),
      includeMuteExpiresAt: true,
    );
  }

  Future<void> _pickMuteDuration() async {
    if (_saving) return;
    final choice = await showGuildMuteDurationSheet(context);
    if (choice == null || !mounted) return;
    await _applyUpdate(
      muted: true,
      muteExpiresAt: muteExpiryForChoice(choice),
      includeMuteExpiresAt: true,
    );
  }

  @override
  Widget build(BuildContext context) {
    final state = ref.watch(mobileControllerProvider);
    final settings = state.guildNotificationSettingsFor(widget.guild.ref);
    final labels = L10n.of(context);
    final isMuted = settings.isMuted();
    final muteStatus = formatGuildMuteSubtitle(context, settings);
    final pushDisabled = isMuted || settings.level == 'none';

    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        if (_loadError case final warning?) ...[
          SettingsStatusPanel.error(
            message: warning,
            onRetry: _refreshFromServer,
          ),
          const SizedBox(height: 10),
        ],
        SettingsSwitchRow(
          key: const ValueKey('guild-mute-switch'),
          title: labels.guild_mute_named(widget.guild.name),
          subtitle: isMuted ? muteStatus : labels.guild_mute_helper,
          value: isMuted,
          divider: isMuted,
          onChanged: _saving ? null : _handleMuteToggle,
        ),
        if (isMuted)
          SettingsChoiceRow(
            key: const ValueKey('guild-mute-duration-row'),
            title: labels.guild_mute_duration_title,
            value: settings.muteExpiresAt == null ? 'indefinite' : 'timed',
            display: settings.muteExpiresAt == null
                ? labels.guild_mute_indefinite
                : (muteStatus ?? labels.guild_mute_indefinite),
            onSelected: _saving ? null : (_) => _pickMuteDuration(),
          ),
        if (isMuted) ...[
          const SizedBox(height: 10),
          DecoratedBox(
            decoration: BoxDecoration(
              color: context.kaede.warning.withValues(alpha: 0.12),
              borderRadius: BorderRadius.circular(10),
              border: Border.all(
                color: context.kaede.warning.withValues(alpha: 0.4),
              ),
            ),
            child: Padding(
              padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 10),
              child: Row(
                children: [
                  Icon(
                    Icons.notifications_paused_outlined,
                    size: 18,
                    color: context.kaede.warning,
                  ),
                  const SizedBox(width: 10),
                  Expanded(
                    child: Text(
                      labels.guild_notifications_paused_notice,
                      style: TextStyle(
                        color: context.kaede.textSoft,
                        fontSize: 12.5,
                        height: 1.35,
                      ),
                    ),
                  ),
                ],
              ),
            ),
          ),
        ],
        const SizedBox(height: 12),
        _NotificationLevelOption(
          key: const ValueKey('guild-level-all'),
          title: labels.ui_all_messages_a6bb8868,
          subtitle: labels.guild_notify_all_helper,
          selected: settings.level == 'all',
          enabled: !_saving,
          onTap: () => _applyUpdate(level: 'all'),
        ),
        _NotificationLevelOption(
          key: const ValueKey('guild-level-mentions'),
          title: labels.ui_only_mentions_7876db1c,
          subtitle: labels.guild_notify_mentions_helper,
          selected: settings.level == 'mentions',
          enabled: !_saving,
          onTap: () => _applyUpdate(level: 'mentions'),
        ),
        _NotificationLevelOption(
          key: const ValueKey('guild-level-none'),
          title: labels.ui_nothing_2cea492a,
          subtitle: labels.guild_notify_nothing_helper,
          selected: settings.level == 'none',
          enabled: !_saving,
          onTap: () => _applyUpdate(level: 'none'),
        ),
        const SizedBox(height: 8),
        SettingsSwitchRow(
          key: const ValueKey('guild-suppress-everyone-switch'),
          title: labels.guild_suppress_everyone,
          subtitle: labels.guild_suppress_everyone_helper,
          value: settings.suppressEveryone,
          divider: true,
          onChanged:
              _saving ? null : (next) => _applyUpdate(suppressEveryone: next),
        ),
        SettingsSwitchRow(
          key: const ValueKey('guild-suppress-roles-switch'),
          title: labels.guild_suppress_roles,
          subtitle: labels.guild_suppress_roles_helper,
          value: settings.suppressRoles,
          divider: true,
          onChanged:
              _saving ? null : (next) => _applyUpdate(suppressRoles: next),
        ),
        SettingsSwitchRow(
          key: const ValueKey('guild-mobile-push-switch'),
          title: labels.guild_mobile_push,
          subtitle: pushDisabled
              ? labels.guild_mobile_push_disabled_reason
              : labels.guild_mobile_push_helper,
          value: settings.mobilePush,
          onChanged: _saving || pushDisabled
              ? null
              : (next) => _applyUpdate(mobilePush: next),
        ),
      ],
    );
  }
}

final class _NotificationLevelOption extends StatelessWidget {
  const _NotificationLevelOption({
    required this.title,
    required this.subtitle,
    required this.selected,
    required this.enabled,
    required this.onTap,
    super.key,
  });

  final String title;
  final String subtitle;
  final bool selected;
  final bool enabled;
  final VoidCallback onTap;

  @override
  Widget build(BuildContext context) {
    final colors = Theme.of(context).colorScheme;
    return Padding(
      padding: const EdgeInsets.only(bottom: 6),
      child: Semantics(
        selected: selected,
        button: true,
        enabled: enabled,
        child: Material(
          color: selected
              ? colors.primaryContainer.withValues(alpha: 0.35)
              : Colors.transparent,
          shape: RoundedRectangleBorder(
            borderRadius: BorderRadius.circular(10),
            side: BorderSide(
              color: selected ? colors.primary : context.kaede.border,
            ),
          ),
          child: InkWell(
            onTap: enabled && !selected ? onTap : null,
            borderRadius: BorderRadius.circular(10),
            child: Padding(
              padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 11),
              child: Row(
                children: [
                  Expanded(
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Text(
                          title,
                          style: const TextStyle(
                            fontSize: 14.5,
                            fontWeight: FontWeight.w600,
                          ),
                        ),
                        const SizedBox(height: 2),
                        Text(
                          subtitle,
                          style: TextStyle(
                            color: colors.onSurfaceVariant,
                            fontSize: 12.5,
                            height: 1.35,
                          ),
                        ),
                      ],
                    ),
                  ),
                  const SizedBox(width: 10),
                  Icon(
                    selected
                        ? Icons.radio_button_checked_rounded
                        : Icons.radio_button_unchecked_rounded,
                    color: selected ? colors.primary : colors.onSurfaceVariant,
                  ),
                ],
              ),
            ),
          ),
        ),
      ),
    );
  }
}

Future<void> showGuildPrivacySettingsSheet(
  BuildContext context, {
  required KaedeGuild guild,
}) =>
    showModalBottomSheet<void>(
      context: context,
      isScrollControlled: true,
      showDragHandle: true,
      builder: (sheetContext) => SafeArea(
        child: Padding(
          padding: EdgeInsets.fromLTRB(
            20,
            4,
            20,
            MediaQuery.of(sheetContext).viewInsets.bottom + 24,
          ),
          child: ConstrainedBox(
            constraints: const BoxConstraints(maxWidth: 560),
            child: SingleChildScrollView(
              child: Column(
                mainAxisSize: MainAxisSize.min,
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  Text(
                    L10n.of(sheetContext)
                        .guild_privacy_settings_title(guild.name),
                    style: Theme.of(sheetContext).textTheme.headlineSmall,
                  ),
                  const SizedBox(height: 14),
                  GuildPrivacySettingsPanel(guild: guild),
                ],
              ),
            ),
          ),
        ),
      ),
    );

final class GuildPrivacySettingsPanel extends ConsumerStatefulWidget {
  const GuildPrivacySettingsPanel({
    required this.guild,
    super.key,
  });

  final KaedeGuild guild;

  @override
  ConsumerState<GuildPrivacySettingsPanel> createState() =>
      _GuildPrivacySettingsPanelState();
}

final class _GuildPrivacySettingsPanelState
    extends ConsumerState<GuildPrivacySettingsPanel> {
  String? _loadError;
  var _saving = false;

  @override
  void initState() {
    super.initState();
    unawaited(_refreshFromServer());
  }

  @override
  void didUpdateWidget(covariant GuildPrivacySettingsPanel oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (oldWidget.guild.ref != widget.guild.ref) {
      _loadError = null;
      unawaited(_refreshFromServer());
    }
  }

  Future<void> _refreshFromServer() async {
    final controller = ref.read(mobileControllerProvider.notifier);
    final defaultAllow = ref.read(mobileControllerProvider).defaultGuildDms;
    try {
      final loaded = await controller.repository.guildPrivacySettings(
        widget.guild.ref,
        defaultAllowDirectMessages: defaultAllow,
      );
      if (!mounted) return;
      controller.applyGuildPrivacySettings(loaded);
      setState(() => _loadError = null);
    } on Object catch (error) {
      if (!mounted) return;
      setState(() {
        _loadError = userFacingError(
          error,
          summary: L10n.of(context).guild_privacy_save_failed,
        );
      });
    }
  }

  Future<void> _setAllowDirectMessages(bool allow) async {
    if (_saving) return;
    setState(() => _saving = true);
    final controller = ref.read(mobileControllerProvider.notifier);
    try {
      await controller.updateGuildPrivacySettings(
        widget.guild.ref,
        allowDirectMessages: allow,
      );
      if (mounted) setState(() => _loadError = null);
    } on Object catch (error) {
      if (!mounted) return;
      showActionFeedback(
        context,
        userFacingError(
          error,
          summary: L10n.of(context).guild_privacy_save_failed,
        ),
        error: true,
      );
    } finally {
      if (mounted) setState(() => _saving = false);
    }
  }

  Future<void> _switchGlobalDmPrivacyToSharedGuild() async {
    if (_saving) return;
    setState(() => _saving = true);
    final controller = ref.read(mobileControllerProvider.notifier);
    try {
      await controller.updateUserSettings(
        UserSettings.buildPatch(dmPrivacy: 'shared_guild'),
      );
    } on Object catch (error) {
      if (!mounted) return;
      showActionFeedback(
        context,
        userFacingError(
          error,
          summary: L10n.of(context).ui_could_not_save_that_setting_0e78d469,
        ),
        error: true,
      );
    } finally {
      if (mounted) setState(() => _saving = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    final state = ref.watch(mobileControllerProvider);
    final privacy = state.guildPrivacySettingsFor(widget.guild.ref);
    final labels = L10n.of(context);
    final globalNotice = switch (state.dmPrivacy) {
      'friends' => labels.guild_privacy_global_friends_notice,
      'everyone' => labels.guild_privacy_global_everyone_notice,
      _ => null,
    };

    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        if (_loadError case final warning?) ...[
          SettingsStatusPanel.error(
            message: warning,
            onRetry: _refreshFromServer,
          ),
          const SizedBox(height: 10),
        ],
        if (globalNotice != null) ...[
          DecoratedBox(
            key: const ValueKey('guild-privacy-global-banner'),
            decoration: BoxDecoration(
              color: context.kaede.warning.withValues(alpha: 0.12),
              borderRadius: BorderRadius.circular(10),
              border: Border.all(
                color: context.kaede.warning.withValues(alpha: 0.4),
              ),
            ),
            child: Padding(
              padding: const EdgeInsets.all(12),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Row(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Icon(
                        Icons.info_outline_rounded,
                        size: 18,
                        color: context.kaede.warning,
                      ),
                      const SizedBox(width: 10),
                      Expanded(
                        child: Text(
                          globalNotice,
                          style: TextStyle(
                            color: context.kaede.textSoft,
                            fontSize: 12.5,
                            height: 1.4,
                          ),
                        ),
                      ),
                    ],
                  ),
                  const SizedBox(height: 10),
                  Align(
                    alignment: AlignmentDirectional.centerEnd,
                    child: ActionButton(
                      key: const ValueKey('guild-privacy-use-shared-guilds'),
                      kind: ActionButtonKind.outlined,
                      onPressed:
                          _saving ? null : _switchGlobalDmPrivacyToSharedGuild,
                      child: Text(labels.guild_privacy_use_shared_servers),
                    ),
                  ),
                ],
              ),
            ),
          ),
          const SizedBox(height: 12),
        ],
        SettingsSwitchRow(
          key: const ValueKey('guild-allow-dms-switch'),
          title: labels.guild_direct_messages,
          subtitle: labels.guild_direct_messages_helper,
          value: privacy.allowDirectMessages,
          onChanged: _saving ? null : _setAllowDirectMessages,
        ),
      ],
    );
  }
}
