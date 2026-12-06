import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:kaede_mobile/src/app/mobile_controller.dart';
import 'package:kaede_mobile/src/core/errors.dart';
import 'package:kaede_mobile/src/core/refs.dart';
import 'package:kaede_mobile/src/domain/message_permissions.dart';
import 'package:kaede_mobile/src/domain/models.dart';
import 'package:kaede_mobile/src/features/shared/action_feedback.dart';
import 'package:kaede_mobile/src/features/shared/remote_media.dart';
import 'package:kaede_mobile/src/l10n/language_controller.dart';

Map<EntityRef, ({KaedeUser user, KaedeChannel? dm})> guildInviteRecipients(
    MobileState state) {
  final people = <EntityRef, ({KaedeUser user, KaedeChannel? dm})>{};
  final knownPeers = <EntityRef>{};
  for (final dm in state.dms) {
    if (dm.guildRef != null ||
        dm.type != ChannelType.dm ||
        dm.conversationType != 'direct') {
      continue;
    }
    final peer =
        dm.recipients.where((u) => u.ref != state.user?.ref).singleOrNull;
    if (peer == null) continue;
    knownPeers.add(peer.ref);
    if (!canReplyInChannel(dm) ||
        dm.archived ||
        (dm.encryptionMode != 'plaintext' && dm.encryptionMode != 'e2ee') ||
        channelEncryptionPaused(dm)) {
      continue;
    }
    people.putIfAbsent(
        peer.ref, () => (user: state.userProfiles[peer.ref] ?? peer, dm: dm));
  }
  final blocked = <String>{};
  for (final relationship in state.relationships) {
    final raw = relationship['user'];
    if (relationship['type'] == 'blocked' && raw is Map) {
      blocked.add('${raw['id']}@${raw['origin_domain']}');
    } else if (relationship['type'] == 'friend') {
      final snapshot = relationshipUser(relationship);
      if (snapshot == null || knownPeers.contains(snapshot.ref)) continue;
      final user = state.userProfiles[snapshot.ref] ?? snapshot;
      if (user.profileResolved) people[user.ref] = (user: user, dm: null);
    }
  }
  people.removeWhere((ref, entry) =>
      ref == state.user?.ref ||
      blocked.contains(ref.wire) ||
      entry.user.accountType != AccountType.human ||
      !entry.user.profileResolved);
  return people;
}

final class GuildInviteDialog extends ConsumerStatefulWidget {
  const GuildInviteDialog(
      {required this.account,
      required this.channelName,
      required this.link,
      super.key});

  final EntityRef account;
  final String channelName;
  final String link;

  @override
  ConsumerState<GuildInviteDialog> createState() => _GuildInviteDialogState();
}

final class _GuildInviteDialogState extends ConsumerState<GuildInviteDialog> {
  final _selected = <EntityRef>{};
  final _attempts = <EntityRef, ({String nonce, String? deliveryStatus})>{};
  final _errors = <EntityRef, String>{};
  String _query = '';
  bool _sending = false;

  ({String status, String? error})? _delivery(
    MobileState state,
    EntityRef target,
    EntityRef? channel,
  ) {
    final attempt = _attempts[target];
    if (attempt == null) return null;
    final nonce = attempt.nonce;
    final local = state.outbox.where((item) => item.nonce == nonce).firstOrNull;
    if (local != null) return (status: local.state, error: local.lastError);
    final remote = state.messageStore[channel]
        ?.where((item) => item.clientNonce == nonce)
        .firstOrNull;
    return (
      status: remote == null
          ? attempt.deliveryStatus ?? 'pending'
          : remote.deliveryStatus ?? 'sent',
      error: remote?.failureReason
    );
  }

  Future<void> _send(List<EntityRef> targets) async {
    if (_sending || targets.isEmpty || targets.length > 5) return;
    final controller = ref.read(mobileControllerProvider.notifier);
    final unavailable = L10n.of(context).invitePersonUnavailable;
    setState(() => _sending = true);
    try {
      for (final target in targets) {
        if (!mounted || controller.currentState.user?.ref != widget.account) {
          break;
        }
        try {
          final recipient =
              guildInviteRecipients(controller.currentState)[target];
          if (recipient == null) throw UserInputException(unavailable);
          final delivery =
              _delivery(controller.currentState, target, recipient.dm?.ref);
          if (delivery != null && delivery.status != 'failed') continue;
          final previous = _attempts[target]?.nonce;
          final failedLocally = previous != null &&
              controller.currentState.outbox.any(
                  (item) => item.nonce == previous && item.state == 'failed');
          if (failedLocally) {
            await controller.retrySend(previous);
          } else {
            var dm = recipient.dm;
            if (dm == null) {
              final opened = await controller.openDmForUser(recipient.user);
              if (!mounted ||
                  controller.currentState.user?.ref != widget.account) {
                break;
              }
              dm = guildInviteRecipients(controller.currentState)[target]?.dm;
              if (dm == null || dm.ref != opened.ref) {
                throw UserInputException(unavailable);
              }
            }
            final receipt = await controller.send(dm.ref, widget.link);
            if (receipt != null) _attempts[target] = receipt;
          }
          _errors.remove(target);
          final dm = guildInviteRecipients(controller.currentState)[target]?.dm;
          if (_delivery(controller.currentState, target, dm?.ref)?.status !=
              'failed') {
            _selected.remove(target);
          }
        } on Object catch (error) {
          _errors[target] = userFacingError(error);
        }
      }
    } finally {
      if (mounted) setState(() => _sending = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    final strings = L10n.of(context);
    final state = ref.watch(mobileControllerProvider);
    final people = guildInviteRecipients(state);
    final deliveries = {
      for (final target in _attempts.keys)
        target: _delivery(state, target, people[target]?.dm?.ref),
    };
    bool available(EntityRef target) =>
        deliveries[target] == null || deliveries[target]?.status == 'failed';
    final selected = _selected
        .where((target) => people.containsKey(target) && available(target))
        .toList();
    final visible = people.values.where((entry) {
      final user = entry.user;
      return '${user.name} ${user.handle}'.toLowerCase().contains(_query);
    }).toList();
    return PopScope(
      canPop: !_sending,
      child: AlertDialog(
        scrollable: true,
        insetPadding: const EdgeInsets.symmetric(horizontal: 16, vertical: 20),
        title: Text(strings.ui_invite_people_a3ce4cb3),
        content: SizedBox(
          width: 420,
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            mainAxisSize: MainAxisSize.min,
            children: [
              Text(strings.ui_anyone_with_this_link_can_join_value0_2f28645d(
                  widget.channelName)),
              const SizedBox(height: 8),
              SelectableText(widget.link,
                  style: Theme.of(context).textTheme.bodySmall),
              const SizedBox(height: 8),
              ActionButton(
                kind: ActionButtonKind.outlined,
                icon: const Icon(Icons.copy_rounded, size: 18),
                label: Text(strings.ui_copy_link_23f990dc),
                onPressed: _sending
                    ? null
                    : () async {
                        await Clipboard.setData(
                            ClipboardData(text: widget.link));
                        if (context.mounted && !_sending) {
                          Navigator.pop(context);
                          showActionFeedback(
                              context, strings.ui_invite_link_copied_b511318e);
                        }
                      },
              ),
              const Divider(height: 24),
              if (people.isEmpty || state.user?.ref != widget.account)
                Text(strings.inviteNoPeople)
              else ...[
                Text(strings.inviteChoosePeople,
                    style: Theme.of(context).textTheme.titleSmall),
                const SizedBox(height: 8),
                TextField(
                  enabled: !_sending,
                  decoration: InputDecoration(
                      labelText: strings.inviteSearchPeople,
                      prefixIcon: const Icon(Icons.search)),
                  onChanged: (value) =>
                      setState(() => _query = value.trim().toLowerCase()),
                ),
                const SizedBox(height: 4),
                if (visible.isEmpty)
                  Padding(
                      padding: const EdgeInsets.symmetric(vertical: 12),
                      child: Text(strings.inviteNoMatches))
                else
                  ConstrainedBox(
                    constraints: const BoxConstraints(maxHeight: 240),
                    child: SingleChildScrollView(
                      primary: false,
                      child: Column(
                        mainAxisSize: MainAxisSize.min,
                        children: visible.map((entry) {
                          final user = entry.user;
                          final target = user.ref;
                          final delivery = deliveries[target];
                          final status = _errors[target] ??
                              switch (delivery?.status) {
                                null => user.handle,
                                'failed' => delivery?.error ??
                                    strings
                                        .ui_could_not_send_the_message_8cf961bb,
                                'sent' || 'delivered' => strings.inviteSent,
                                _ => strings.inviteQueued,
                              };
                          final checked = selected.contains(target);
                          return CheckboxListTile(
                            key: ValueKey(target),
                            contentPadding: EdgeInsets.zero,
                            secondary: UserAvatar(user: user, radius: 18),
                            title: Text(user.name,
                                maxLines: 1, overflow: TextOverflow.ellipsis),
                            subtitle: Text(status),
                            value: checked || !available(target),
                            onChanged: _sending ||
                                    !available(target) ||
                                    (!checked && selected.length >= 5)
                                ? null
                                : (value) => setState(() {
                                      if (value == true) {
                                        _selected.add(target);
                                      } else {
                                        _selected.remove(target);
                                      }
                                    }),
                          );
                        }).toList(growable: false),
                      ),
                    ),
                  ),
              ],
            ],
          ),
        ),
        actions: [
          ActionButton(
            kind: ActionButtonKind.text,
            onPressed: _sending ? null : () => Navigator.pop(context),
            child: Text(strings.ui_done_8dd31791),
          ),
          if (people.isNotEmpty && state.user?.ref == widget.account)
            ActionButton(
              onPressed:
                  _sending || selected.isEmpty ? null : () => _send(selected),
              child: Text(selected.length > 1
                  ? strings.ui_send_value0_6ed7a9dd('${selected.length}')
                  : strings.inviteSend),
            ),
        ],
      ),
    );
  }
}
