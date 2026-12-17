import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:kaede_mobile/src/app/mobile_controller.dart';
import 'package:kaede_mobile/src/core/refs.dart';
import 'package:kaede_mobile/src/domain/models.dart';
import 'package:kaede_mobile/src/features/shared/remote_media.dart';
import 'package:kaede_mobile/src/features/voice/channel_voice_roster.dart';
import 'package:kaede_mobile/src/features/voice/voice_session.dart';
import 'package:kaede_mobile/src/l10n/language_controller.dart';
import 'package:kaede_mobile/src/protocol/generated.dart';
import 'package:kaede_mobile/src/theme/kaede_theme.dart';

/// Theme-aware surface palette for the immersive mobile voice room, audio
/// output picker, pre-join drawer, and swipe-up settings sheet.
///
/// In dark mode this uses deep OLED-friendly surfaces with crisp high-contrast
/// controls; in light mode it maps cleanly onto Material color roles so light
/// theme stays balanced and readable.
@immutable
final class VoiceUiPalette {
  const VoiceUiPalette._({
    required this.canvas,
    required this.tile,
    required this.tileBorder,
    required this.dock,
    required this.dockBorder,
    required this.sheet,
    required this.card,
    required this.divider,
    required this.handle,
    required this.text,
    required this.textMuted,
    required this.accent,
    required this.onAccent,
    required this.speaking,
    required this.joinGreen,
    required this.hangUpRed,
    required this.activePillBg,
    required this.activePillFg,
    required this.subtlePillBg,
    required this.subtlePillFg,
    required this.namePillBg,
  });

  factory VoiceUiPalette.of(BuildContext context) {
    final theme = Theme.of(context);
    final scheme = theme.colorScheme;
    final dark = theme.brightness == Brightness.dark;
    if (dark) {
      return VoiceUiPalette._(
        canvas: const Color(0xFF08080A),
        tile: const Color(0xFF151519),
        tileBorder: const Color(0x14FFFFFF),
        dock: const Color(0xFF1C1C22),
        dockBorder: const Color(0x16FFFFFF),
        sheet: const Color(0xFF111115),
        card: const Color(0xFF1B1B21),
        divider: const Color(0x12FFFFFF),
        handle: const Color(0xFF6B6B76),
        text: const Color(0xFFF6F6F8),
        textMuted: const Color(0xFF9C9CA8),
        accent: scheme.primary,
        onAccent: Colors.white,
        speaking: const Color(0xFF23A55A),
        joinGreen: const Color(0xFF23A55A),
        hangUpRed: const Color(0xFFDA373C),
        activePillBg: Colors.white,
        activePillFg: const Color(0xFF111115),
        subtlePillBg: const Color(0xFF222229),
        subtlePillFg: const Color(0xFFF2F2F5),
        namePillBg: const Color(0xC209090C),
      );
    }
    return VoiceUiPalette._(
      canvas: scheme.surfaceDim,
      tile: scheme.surface,
      tileBorder: scheme.outlineVariant,
      dock: scheme.surfaceContainerHigh,
      dockBorder: scheme.outlineVariant,
      sheet: scheme.surfaceContainerLow,
      card: scheme.surface,
      divider: scheme.outlineVariant,
      handle: scheme.outline,
      text: scheme.onSurface,
      textMuted: scheme.onSurfaceVariant,
      accent: scheme.primary,
      onAccent: scheme.onPrimary,
      speaking: const Color(0xFF1E8E4E),
      joinGreen: const Color(0xFF1E8E4E),
      hangUpRed: const Color(0xFFD93036),
      activePillBg: scheme.onSurface,
      activePillFg: scheme.surface,
      subtlePillBg: scheme.surfaceContainerHighest,
      subtlePillFg: scheme.onSurface,
      namePillBg: const Color(0xBF121216),
    );
  }

  final Color canvas;
  final Color tile;
  final Color tileBorder;
  final Color dock;
  final Color dockBorder;
  final Color sheet;
  final Color card;
  final Color divider;
  final Color handle;
  final Color text;
  final Color textMuted;
  final Color accent;
  final Color onAccent;
  final Color speaking;
  final Color joinGreen;
  final Color hangUpRed;
  final Color activePillBg;
  final Color activePillFg;
  final Color subtlePillBg;
  final Color subtlePillFg;
  final Color namePillBg;
}

IconData voiceAudioRouteIcon(VoiceAudioRoute route) => switch (route) {
      VoiceAudioRoute.phone => Icons.phone_android_rounded,
      VoiceAudioRoute.speaker => Icons.volume_up_rounded,
      VoiceAudioRoute.bluetooth => Icons.bluetooth_audio_rounded,
    };

String voiceAudioRouteLabel(BuildContext context, VoiceAudioRoute route) =>
    switch (route) {
      VoiceAudioRoute.phone => L10n.of(context).ui_phone_4930944f,
      VoiceAudioRoute.speaker => L10n.of(context).ui_speaker_6c7955e2,
      VoiceAudioRoute.bluetooth =>
        L10n.of(context).ui_bluetooth_headset_a4c74b8b,
    };

String voiceAudioRouteSubtitle(VoiceAudioOutputOption option) =>
    switch (option.route) {
      VoiceAudioRoute.phone => L10n.current.voice_earpiece,
      VoiceAudioRoute.speaker => L10n.current.voice_loudspeaker,
      VoiceAudioRoute.bluetooth =>
        option.deviceLabel ?? L10n.current.voice_wireless,
    };

/// Compact rounded-square audio output switcher button shown at the top of the
/// voice room (and in the pre-join dock).
final class VoiceAudioRouteButton extends StatelessWidget {
  const VoiceAudioRouteButton({
    required this.route,
    required this.onPressed,
    this.size = 40,
    super.key,
  });

  final VoiceAudioRoute route;
  final VoidCallback? onPressed;
  final double size;

  @override
  Widget build(BuildContext context) {
    final palette = VoiceUiPalette.of(context);
    final highlighted = route != VoiceAudioRoute.phone;
    final routeName = voiceAudioRouteLabel(context, route);
    return Tooltip(
      message:
          '${L10n.of(context).ui_select_audio_output_a5576730}: $routeName',
      child: Material(
        color: highlighted ? palette.activePillBg : palette.subtlePillBg,
        borderRadius: BorderRadius.circular(12),
        clipBehavior: Clip.antiAlias,
        child: InkWell(
          onTap: onPressed,
          child: SizedBox.square(
            dimension: size,
            child: Icon(
              voiceAudioRouteIcon(route),
              size: 21,
              color: highlighted ? palette.activePillFg : palette.subtlePillFg,
            ),
          ),
        ),
      ),
    );
  }
}

/// Custom circular radio indicator matching the clean dark settings sheets.
final class VoiceRadioIndicator extends StatelessWidget {
  const VoiceRadioIndicator({
    required this.selected,
    super.key,
  });

  final bool selected;

  @override
  Widget build(BuildContext context) {
    final palette = VoiceUiPalette.of(context);
    return AnimatedContainer(
      duration: const Duration(milliseconds: 140),
      width: 24,
      height: 24,
      decoration: BoxDecoration(
        shape: BoxShape.circle,
        color: selected ? palette.accent : Colors.transparent,
        border: Border.all(
          color: selected ? palette.accent : palette.textMuted,
          width: selected ? 0 : 1.8,
        ),
      ),
      child: selected
          ? Center(
              child: Container(
                width: 8,
                height: 8,
                decoration: BoxDecoration(
                  shape: BoxShape.circle,
                  color: palette.onAccent,
                ),
              ),
            )
          : null,
    );
  }
}

/// Grouped rounded surface container used inside the audio output picker and
/// swipe-up voice settings sheet.
final class VoiceSettingsGroupCard extends StatelessWidget {
  const VoiceSettingsGroupCard({
    required this.children,
    super.key,
  });

  final List<Widget> children;

  @override
  Widget build(BuildContext context) {
    if (children.isEmpty) return const SizedBox.shrink();
    final palette = VoiceUiPalette.of(context);
    return Material(
      color: palette.card,
      shape: RoundedRectangleBorder(
        borderRadius: BorderRadius.circular(16),
        side: BorderSide(color: palette.divider),
      ),
      clipBehavior: Clip.antiAlias,
      child: Column(
        mainAxisSize: MainAxisSize.min,
        children: [
          for (var index = 0; index < children.length; index += 1) ...[
            if (index > 0)
              Divider(
                height: 1,
                thickness: 1,
                indent: 16,
                endIndent: 16,
                color: palette.divider,
              ),
            children[index],
          ],
        ],
      ),
    );
  }
}

/// Presents the "Select Audio Output" bottom sheet and applies the chosen
/// audio route to [session].
Future<void> showVoiceAudioOutputSheet(
  BuildContext context,
  VoiceSession session,
) async {
  final options = await session.availableAudioOutputOptions();
  if (!context.mounted) return;
  final palette = VoiceUiPalette.of(context);
  final selected = await showModalBottomSheet<VoiceAudioRoute>(
    context: context,
    backgroundColor: palette.sheet,
    shape: const RoundedRectangleBorder(
      borderRadius: BorderRadius.vertical(top: Radius.circular(24)),
    ),
    builder: (sheetContext) {
      final sheetPalette = VoiceUiPalette.of(sheetContext);
      return SafeArea(
        top: false,
        child: Padding(
          padding: const EdgeInsets.fromLTRB(16, 10, 16, 20),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              Center(
                child: Container(
                  width: 38,
                  height: 4,
                  decoration: BoxDecoration(
                    color: sheetPalette.handle,
                    borderRadius: BorderRadius.circular(2),
                  ),
                ),
              ),
              const SizedBox(height: 14),
              Text(
                L10n.of(sheetContext).ui_select_audio_output_a5576730,
                textAlign: TextAlign.center,
                style: Theme.of(sheetContext).textTheme.titleLarge?.copyWith(
                      color: sheetPalette.text,
                      fontWeight: FontWeight.w700,
                    ),
              ),
              const SizedBox(height: 18),
              Padding(
                padding: const EdgeInsets.only(left: 4, bottom: 8),
                child: Text(
                  L10n.of(sheetContext).ui_this_device_8fc5c8b9,
                  style: TextStyle(
                    color: sheetPalette.textMuted,
                    fontSize: 13,
                    fontWeight: FontWeight.w600,
                  ),
                ),
              ),
              VoiceSettingsGroupCard(
                children: [
                  for (final option in options)
                    InkWell(
                      onTap: () => Navigator.pop(sheetContext, option.route),
                      child: Padding(
                        padding: const EdgeInsets.symmetric(
                          horizontal: 16,
                          vertical: 14,
                        ),
                        child: Row(
                          children: [
                            Icon(
                              voiceAudioRouteIcon(option.route),
                              size: 23,
                              color: sheetPalette.text,
                            ),
                            const SizedBox(width: 16),
                            Expanded(
                              child: Column(
                                crossAxisAlignment: CrossAxisAlignment.start,
                                children: [
                                  Text(
                                    voiceAudioRouteLabel(
                                        sheetContext, option.route),
                                    style: TextStyle(
                                      color: sheetPalette.text,
                                      fontSize: 15.5,
                                      fontWeight: FontWeight.w600,
                                    ),
                                  ),
                                  const SizedBox(height: 2),
                                  Text(
                                    voiceAudioRouteSubtitle(option),
                                    maxLines: 1,
                                    overflow: TextOverflow.ellipsis,
                                    style: TextStyle(
                                      color: sheetPalette.textMuted,
                                      fontSize: 12.5,
                                    ),
                                  ),
                                ],
                              ),
                            ),
                            const SizedBox(width: 12),
                            VoiceRadioIndicator(
                              selected: session.audioRoute == option.route,
                            ),
                          ],
                        ),
                      ),
                    ),
                ],
              ),
            ],
          ),
        ),
      );
    },
  );
  if (selected != null) {
    await session.selectAudioRoute(selected);
  }
}

/// Pre-join action returned by [showVoiceChannelPreJoinSheet].
enum VoicePreJoinAction { join, openRoom }

/// Presents a sleek pre-join bottom sheet over the channel list when a user
/// taps a voice or stage channel they are not yet connected to.
Future<VoicePreJoinAction?> showVoiceChannelPreJoinSheet(
  BuildContext context, {
  required KaedeChannel channel,
  Future<void> Function()? onInvite,
  Future<void> Function()? onChannelDetails,
}) {
  final palette = VoiceUiPalette.of(context);
  return showModalBottomSheet<VoicePreJoinAction>(
    context: context,
    backgroundColor: palette.sheet,
    isScrollControlled: true,
    shape: const RoundedRectangleBorder(
      borderRadius: BorderRadius.vertical(top: Radius.circular(24)),
    ),
    builder: (sheetContext) => _VoicePreJoinSheet(
      channel: channel,
      onInvite: onInvite,
      onChannelDetails: onChannelDetails,
    ),
  );
}

final class _VoicePreJoinSheet extends ConsumerWidget {
  const _VoicePreJoinSheet({
    required this.channel,
    this.onInvite,
    this.onChannelDetails,
  });

  final KaedeChannel channel;
  final Future<void> Function()? onInvite;
  final Future<void> Function()? onChannelDetails;

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final palette = VoiceUiPalette.of(context);
    final session = ref.watch(voiceSessionProvider);
    final mobile = ref.watch(mobileControllerProvider);
    final canConnect = channel.allows(Permission.connect);
    final canPreMute =
        channel.type != ChannelType.stage && channel.allows(Permission.speak);
    final guildRef = channel.guildRef;
    final roster = guildRef == null
        ? const AsyncData<List<ChannelVoiceMember>>(<ChannelVoiceMember>[])
        : ref.watch(
            channelVoiceRosterProvider((guild: guildRef, channel: channel.ref)),
          );
    final occupants = roster.asData?.value ?? const <ChannelVoiceMember>[];
    final members = <EntityRef, GuildMember>{
      if (guildRef != null)
        for (final member
            in mobile.guildMembers[guildRef] ?? const <GuildMember>[])
          member.user.ref: member,
    };
    final title = channel.name ??
        (channel.type == ChannelType.stage
            ? 'Stage channel'
            : L10n.of(context).ui_voice_channel_d243a4f2);
    final joinLabel = channel.type == ChannelType.stage
        ? L10n.of(context).ui_join_audience_49b9c9c9
        : L10n.of(context).ui_join_voice_f86abe8f;

    return SafeArea(
      top: false,
      child: Padding(
        padding: const EdgeInsets.fromLTRB(14, 12, 14, 14),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            Row(
              children: [
                IconButton(
                  tooltip: 'Dismiss',
                  onPressed: () => Navigator.pop(context),
                  icon: Icon(
                    Icons.keyboard_arrow_down_rounded,
                    color: palette.text,
                    size: 26,
                  ),
                ),
                const SizedBox(width: 2),
                Expanded(
                  child: InkWell(
                    borderRadius: BorderRadius.circular(10),
                    onTap: () {
                      if (onChannelDetails != null) {
                        Navigator.pop(context);
                        unawaited(onChannelDetails!());
                      } else {
                        Navigator.pop(context, VoicePreJoinAction.openRoom);
                      }
                    },
                    child: Padding(
                      padding: const EdgeInsets.symmetric(
                        horizontal: 4,
                        vertical: 6,
                      ),
                      child: Row(
                        mainAxisSize: MainAxisSize.min,
                        children: [
                          Flexible(
                            child: Text(
                              title,
                              maxLines: 1,
                              overflow: TextOverflow.ellipsis,
                              style: TextStyle(
                                color: palette.text,
                                fontSize: 17,
                                fontWeight: FontWeight.w700,
                              ),
                            ),
                          ),
                          if (channel.encryptionMode == 'e2ee') ...[
                            const SizedBox(width: 6),
                            Icon(
                              Icons.lock_rounded,
                              size: 14,
                              color: palette.textMuted,
                            ),
                          ],
                          const SizedBox(width: 2),
                          Icon(
                            Icons.chevron_right_rounded,
                            size: 20,
                            color: palette.textMuted,
                          ),
                        ],
                      ),
                    ),
                  ),
                ),
                if (onInvite != null)
                  IconButton(
                    tooltip: L10n.of(context).ui_invite_people_a3ce4cb3,
                    onPressed: () {
                      Navigator.pop(context);
                      unawaited(onInvite!());
                    },
                    icon: Icon(
                      Icons.person_add_alt_1_rounded,
                      color: palette.text,
                      size: 22,
                    ),
                  ),
              ],
            ),
            const SizedBox(height: 18),
            if (!canConnect)
              Padding(
                padding:
                    const EdgeInsets.symmetric(horizontal: 16, vertical: 18),
                child: Column(
                  children: [
                    Icon(
                      Icons.lock_outline_rounded,
                      color: palette.textMuted,
                      size: 32,
                    ),
                    const SizedBox(height: 10),
                    Text(
                      L10n.of(context).ui_voice_unavailable_d810746f,
                      textAlign: TextAlign.center,
                      style: TextStyle(
                        color: palette.text,
                        fontSize: 16,
                        fontWeight: FontWeight.w700,
                      ),
                    ),
                    const SizedBox(height: 4),
                    Text(
                      'You do not have permission to join this voice channel.',
                      textAlign: TextAlign.center,
                      style: TextStyle(
                        color: palette.textMuted,
                        fontSize: 13.5,
                      ),
                    ),
                  ],
                ),
              )
            else if (occupants.isNotEmpty)
              Padding(
                padding: const EdgeInsets.fromLTRB(8, 4, 8, 18),
                child: Column(
                  children: [
                    Wrap(
                      alignment: WrapAlignment.center,
                      spacing: 14,
                      runSpacing: 12,
                      children: [
                        for (final occupant in occupants.take(8))
                          _PreJoinOccupantAvatar(
                            occupant: occupant,
                            member: members[occupant.ref],
                            mobile: mobile,
                          ),
                      ],
                    ),
                    if (occupants.length > 8) ...[
                      const SizedBox(height: 8),
                      Text(
                        '+${occupants.length - 8} more in voice',
                        style: TextStyle(
                          color: palette.textMuted,
                          fontSize: 12.5,
                          fontWeight: FontWeight.w600,
                        ),
                      ),
                    ],
                  ],
                ),
              )
            else
              Padding(
                padding:
                    const EdgeInsets.symmetric(horizontal: 20, vertical: 20),
                child: Column(
                  children: [
                    Text(
                      "No one's here yet!",
                      textAlign: TextAlign.center,
                      style: TextStyle(
                        color: palette.text,
                        fontSize: 16,
                        fontWeight: FontWeight.w600,
                      ),
                    ),
                    const SizedBox(height: 6),
                    Text(
                      channel.type == ChannelType.stage
                          ? 'Open the Stage to listen or manage speakers.'
                          : 'When you are ready to talk, just hop in.',
                      textAlign: TextAlign.center,
                      style: TextStyle(
                        color: palette.textMuted,
                        fontSize: 14,
                      ),
                    ),
                  ],
                ),
              ),
            const SizedBox(height: 10),
            Container(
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
                      _PreJoinDockIconButton(
                        icon: session.muted
                            ? Icons.mic_off_rounded
                            : Icons.mic_rounded,
                        tooltip: session.muted
                            ? L10n.of(context).ui_unmute_bb6972bb
                            : L10n.of(context).ui_mute_3f609f74,
                        highlighted: session.muted,
                        onPressed: canPreMute && !session.joined
                            ? () => session.setPreJoinMuted(!session.muted)
                            : null,
                      ),
                      const SizedBox(width: 12),
                      Expanded(
                        child: SizedBox(
                          height: 48,
                          child: FilledButton(
                            onPressed: canConnect && !session.connecting
                                ? () => Navigator.pop(
                                      context,
                                      channel.type == ChannelType.stage
                                          ? VoicePreJoinAction.openRoom
                                          : VoicePreJoinAction.join,
                                    )
                                : null,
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
                            child: Text(
                              channel.type == ChannelType.stage
                                  ? 'Open Stage'
                                  : joinLabel,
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
                        onPressed: () => unawaited(
                          showVoiceAudioOutputSheet(context, session),
                        ),
                      ),
                    ],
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

final class _PreJoinDockIconButton extends StatelessWidget {
  const _PreJoinDockIconButton({
    required this.icon,
    required this.tooltip,
    required this.onPressed,
    this.highlighted = false,
  });

  final IconData icon;
  final String tooltip;
  final VoidCallback? onPressed;
  final bool highlighted;

  @override
  Widget build(BuildContext context) {
    final palette = VoiceUiPalette.of(context);
    final enabled = onPressed != null;
    return Tooltip(
      message: tooltip,
      child: Material(
        color:
            highlighted && enabled ? palette.activePillBg : Colors.transparent,
        borderRadius: BorderRadius.circular(14),
        clipBehavior: Clip.antiAlias,
        child: InkWell(
          onTap: onPressed,
          child: SizedBox.square(
            dimension: 46,
            child: Icon(
              icon,
              size: 24,
              color: !enabled
                  ? palette.textMuted.withValues(alpha: 0.45)
                  : highlighted
                      ? palette.activePillFg
                      : palette.text,
            ),
          ),
        ),
      ),
    );
  }
}

final class _PreJoinOccupantAvatar extends StatelessWidget {
  const _PreJoinOccupantAvatar({
    required this.occupant,
    required this.member,
    required this.mobile,
  });

  final ChannelVoiceMember occupant;
  final GuildMember? member;
  final MobileState mobile;

  @override
  Widget build(BuildContext context) {
    final palette = VoiceUiPalette.of(context);
    final isSelf = mobile.user?.ref == occupant.ref;
    final user = isSelf
        ? mobile.user
        : mobile.userProfiles[occupant.ref] ?? member?.user ?? occupant.user;
    final name = member?.nickname ??
        occupant.nickname ??
        user?.name ??
        occupant.ref.wire.split('@').first;
    return SizedBox(
      width: 68,
      child: Column(
        mainAxisSize: MainAxisSize.min,
        children: [
          Stack(
            clipBehavior: Clip.none,
            children: [
              if (user != null)
                UserAvatar(user: user, radius: 24)
              else
                CircleAvatar(
                  radius: 24,
                  backgroundColor: context.kaede.coralSoft,
                  child: Text(
                    name.isEmpty ? '?' : name.characters.first.toUpperCase(),
                    style: const TextStyle(
                      fontSize: 18,
                      fontWeight: FontWeight.w700,
                    ),
                  ),
                ),
              if (occupant.deafened || occupant.muted)
                Positioned(
                  right: -2,
                  bottom: -2,
                  child: Container(
                    padding: const EdgeInsets.all(3),
                    decoration: BoxDecoration(
                      color: palette.sheet,
                      shape: BoxShape.circle,
                    ),
                    child: Icon(
                      occupant.deafened
                          ? Icons.headset_off_rounded
                          : Icons.mic_off_rounded,
                      size: 13,
                      color: palette.textMuted,
                    ),
                  ),
                ),
            ],
          ),
          const SizedBox(height: 6),
          Text(
            name,
            maxLines: 1,
            overflow: TextOverflow.ellipsis,
            textAlign: TextAlign.center,
            style: TextStyle(
              color: palette.text,
              fontSize: 12,
              fontWeight: FontWeight.w500,
            ),
          ),
        ],
      ),
    );
  }
}
