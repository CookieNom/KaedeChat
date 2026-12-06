import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:kaede_mobile/src/app/mobile_controller.dart';
import 'package:kaede_mobile/src/app/providers.dart';
import 'package:kaede_mobile/src/core/refs.dart';
import 'package:kaede_mobile/src/domain/models.dart';
import 'package:kaede_mobile/src/features/shared/remote_media.dart';
import 'package:kaede_mobile/src/gateway/gateway_client.dart';
import 'package:kaede_mobile/src/l10n/language_controller.dart';
import 'package:kaede_mobile/src/theme/kaede_theme.dart';

final class ChannelVoiceMember {
  const ChannelVoiceMember({
    required this.ref,
    this.user,
    this.nickname,
    this.muted = false,
    this.deafened = false,
  });

  final EntityRef ref;
  final KaedeUser? user;
  final String? nickname;
  final bool muted;
  final bool deafened;
}

bool _muted(Map<String, Object?> item) =>
    item['self_mute'] == true || item['server_mute'] == true;
bool _deafened(Map<String, Object?> item) =>
    item['self_deaf'] == true || item['server_deaf'] == true;

List<ChannelVoiceMember> _members(Object? raw, EntityRef channel) {
  if (raw is! List) throw const FormatException('Missing voice participants');
  return [
    for (final item in raw.whereType<Map<String, Object?>>())
      if (item['channel_id'] == channel.id.value)
        ChannelVoiceMember(
          ref: EntityRef(Snowflake(item['user_id']! as String),
              Domain(item['user_domain']! as String)),
          user: switch (item['user']) {
            final Map<String, Object?> user => KaedeUser.fromJson(user),
            _ => null,
          },
          nickname: item['nickname'] as String?,
          muted: _muted(item),
          deafened: _deafened(item),
        ),
  ];
}

bool voiceRosterNeedsRefresh(GatewayEvent event,
    {required EntityRef guild, required EntityRef channel}) {
  if (event.name == 'READY' || event.name == 'RESUMED') return true;
  if (event.name != 'VOICE_STATE_UPDATE') return false;
  final data = event.data;
  final domain = data['channel_domain'] ?? data['guild_domain'];
  if (domain != null && domain != channel.domain.value) return false;
  // Self-mute events from the gateway are scoped only by their room name.
  if (data['room'] != null) {
    return data['room'] == 'g.${guild.id}.${channel.id}';
  }
  return domain != null &&
      data['guild_id'] == guild.id.value &&
      data['channel_id'] == channel.id.value;
}

bool _matchesHeartbeat(List<ChannelVoiceMember> current, List<Object?> incoming,
    EntityRef channel) {
  if (current.length != incoming.length) return false;
  final expected = {
    for (final member in current)
      (
        member.ref.id.value,
        member.ref.domain.value,
        member.muted,
        member.deafened
      ),
  };
  return incoming.every((item) =>
      item is Map<String, Object?> &&
      item['channel_id'] == channel.id.value &&
      expected.remove((
        item['user_id'],
        item['user_domain'],
        _muted(item),
        _deafened(item)
      )));
}

final channelVoiceRosterProvider = FutureProvider.autoDispose
    .family<List<ChannelVoiceMember>, ({EntityRef guild, EntityRef channel})>(
        (ref, room) async {
  final repository = ref.watch(repositoryProvider);
  final subscription = ref.watch(gatewayProvider).events.listen((event) {
    if (!voiceRosterNeedsRefresh(event,
        guild: room.guild, channel: room.channel)) {
      return;
    }
    final current = ref.state.asData?.value;
    final participants = event.data['participants'];
    if (current != null &&
        participants is List &&
        event.data['heartbeat'] == true &&
        _matchesHeartbeat(current, participants, room.channel)) {
      return;
    }
    ref.invalidateSelf();
  });
  ref.onDispose(() => unawaited(subscription.cancel()));
  final snapshot =
      await repository.voiceOccupancy(room.channel, includeMembers: true);
  return _members(snapshot['participants'], room.channel);
});

final class ChannelVoiceRoster extends ConsumerWidget {
  const ChannelVoiceRoster(
      {required this.channel, required this.state, super.key});

  final KaedeChannel channel;
  final MobileState state;

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final guild = channel.guildRef!;
    final provider =
        channelVoiceRosterProvider((guild: guild, channel: channel.ref));
    final roster = ref.watch(provider);
    return roster.when(
      loading: () => const SizedBox.shrink(),
      error: (_, __) => TextButton.icon(
        onPressed: roster.isLoading ? null : () => ref.invalidate(provider),
        icon: const Icon(Icons.refresh_rounded, size: 16),
        label: Text(L10n.of(context).voiceRosterRetry),
      ),
      data: (occupants) {
        if (occupants.isEmpty) return const SizedBox.shrink();
        final members = {
          for (final member
              in state.guildMembers[guild] ?? const <GuildMember>[])
            member.user.ref: member,
        };
        return Column(
          children: [
            for (final occupant in occupants)
              _participant(context, occupant, members[occupant.ref]),
          ],
        );
      },
    );
  }

  Widget _participant(
      BuildContext context, ChannelVoiceMember occupant, GuildMember? member) {
    final isSelf = state.user?.ref == occupant.ref;
    final user = isSelf
        ? state.user
        : state.userProfiles[occupant.ref] ?? member?.user ?? occupant.user;
    final name = member?.nickname ??
        occupant.nickname ??
        user?.name ??
        occupant.ref.wire;
    final presence =
        isSelf ? state.presencePreference : state.presenceByUser[occupant.ref];
    return Padding(
      padding: const EdgeInsets.only(left: 30, right: 8),
      child: InkWell(
        borderRadius: BorderRadius.circular(KaedeRadius.small),
        onTap: user == null
            ? null
            : () => showUserProfile(context, user, presence ?? user.presence,
                guildRef: channel.guildRef),
        child: ConstrainedBox(
          constraints: const BoxConstraints(minHeight: 44),
          child: Row(
            children: [
              if (user != null)
                UserAvatar(user: user, radius: 13, presence: presence)
              else
                const Icon(Icons.account_circle_outlined, size: 26),
              const SizedBox(width: 8),
              Expanded(
                  child: Text(name,
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis,
                      style: TextStyle(
                          color: context.kaede.textSoft, fontSize: 13))),
              if (occupant.muted)
                Icon(Icons.mic_off_rounded,
                    size: 15,
                    color: context.kaede.muted,
                    semanticLabel: L10n.of(context).voiceRosterMuted),
              if (occupant.deafened)
                Icon(Icons.headset_off_rounded,
                    size: 15,
                    color: context.kaede.muted,
                    semanticLabel: L10n.of(context).voiceRosterDeafened),
            ],
          ),
        ),
      ),
    );
  }
}
