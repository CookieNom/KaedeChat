import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:kaede_mobile/src/app/mobile_controller.dart';
import 'package:kaede_mobile/src/core/errors.dart';
import 'package:kaede_mobile/src/domain/models.dart';
import 'package:kaede_mobile/src/domain/public_forums.dart';
import 'package:kaede_mobile/src/features/shared/action_feedback.dart';
import 'package:kaede_mobile/src/l10n/language_controller.dart';
import 'package:kaede_mobile/src/theme/kaede_theme.dart';

/// Asks the author to confirm a public forum before their first post there.
/// Returns false when they cancel, so callers can keep the draft.
///
/// A status that cannot be loaded does not block posting: the server refuses
/// anything unconfirmed. With [refresh], after such a refusal, it throws.
Future<bool> confirmPublicPosting(
  BuildContext context,
  MobileController controller,
  KaedeChannel channel, {
  bool refresh = false,
}) async {
  var status = controller.publicForumStatus(channel.ref);
  if (refresh || status == null || status.needsConfirmation) {
    if (!refresh && controller.currentState.offline) return true;
    try {
      status = await controller.loadPublicForumStatus(channel);
    } on Object {
      if (refresh) rethrow;
      if (status == null) return true;
    }
  }
  if (!status.needsConfirmation) return true;
  if (!context.mounted) return false;
  final shown = status;
  return await showModalBottomSheet<bool>(
        context: context,
        isScrollControlled: true,
        useSafeArea: true,
        showDragHandle: true,
        builder: (_) => _PublicForumConfirmation(
          controller: controller,
          channel: channel,
          status: shown,
        ),
      ) ??
      false;
}

/// Runs [post] once the author has confirmed, and once more if the server says
/// the confirmation is missing or out of date. Returns null when they cancel.
Future<T?> postWithPublicConfirmation<T extends Object>(
  BuildContext context,
  MobileController controller,
  KaedeChannel channel,
  Future<T> Function() post,
) async {
  if (!await confirmPublicPosting(context, controller, channel)) return null;
  try {
    return await post();
  } on KaedeException catch (error) {
    if (!needsPublicForumConfirmation(error) || !context.mounted) rethrow;
    if (!await confirmPublicPosting(context, controller, channel,
        refresh: true)) {
      return null;
    }
    return post();
  }
}

/// Says who can read what is written in the composer below it.
final class PublicForumNotice extends ConsumerStatefulWidget {
  const PublicForumNotice({
    required this.channel,
    this.padding = const EdgeInsets.fromLTRB(16, 6, 16, 6),
    super.key,
  });

  final KaedeChannel channel;
  final EdgeInsetsGeometry padding;

  @override
  ConsumerState<PublicForumNotice> createState() => _PublicForumNoticeState();
}

final class _PublicForumNoticeState extends ConsumerState<PublicForumNotice>
    with WidgetsBindingObserver {
  late final MobileController _controller;

  @override
  void initState() {
    super.initState();
    _controller = ref.read(mobileControllerProvider.notifier);
    WidgetsBinding.instance.addObserver(this);
    unawaited(_load());
  }

  @override
  void didUpdateWidget(covariant PublicForumNotice oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (oldWidget.channel.ref != widget.channel.ref) unawaited(_load());
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (state == AppLifecycleState.resumed) unawaited(_load());
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    super.dispose();
  }

  Future<void> _load() async {
    try {
      await _controller.loadPublicForumStatus(widget.channel);
    } on Object {
      // The last known notice stays, and posting checks the status again.
    }
  }

  @override
  Widget build(BuildContext context) => ValueListenableBuilder(
        valueListenable: _controller.publicForumStatuses,
        builder: (context, _, __) {
          final status = _controller.publicForumStatus(widget.channel.ref);
          if (status == null || !status.forumPublic) {
            return const SizedBox.shrink();
          }
          final strings = L10n.of(context);
          return status.membersOnlyTopic
              ? PublicForumNoticeRow(
                  icon: Icons.lock_outline_rounded,
                  title: strings.public_forum_members_only,
                  detail: strings.public_forum_members_only_detail,
                  padding: widget.padding,
                )
              : PublicForumNoticeRow(
                  icon: Icons.public_rounded,
                  title: strings.public_forum_notice,
                  detail: status.authorEligible
                      ? null
                      : strings.public_forum_ineligible,
                  padding: widget.padding,
                );
        },
      );
}

final class PublicForumNoticeRow extends StatelessWidget {
  const PublicForumNoticeRow({
    required this.icon,
    required this.title,
    required this.padding,
    this.detail,
    super.key,
  });

  final IconData icon;
  final String title;
  final String? detail;
  final EdgeInsetsGeometry padding;

  @override
  Widget build(BuildContext context) => Padding(
        padding: padding,
        child: Row(
          children: [
            Icon(icon, size: 18, color: context.kaede.muted),
            const SizedBox(width: 10),
            Expanded(
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                mainAxisSize: MainAxisSize.min,
                children: [
                  Text(
                    title,
                    style: TextStyle(
                      color: context.kaede.textSoft,
                      fontSize: 13,
                      fontWeight: FontWeight.w600,
                      height: 1.35,
                    ),
                  ),
                  if (detail case final detail?)
                    Text(
                      detail,
                      style: TextStyle(
                        color: context.kaede.muted,
                        fontSize: 12,
                        height: 1.35,
                      ),
                    ),
                ],
              ),
            ),
          ],
        ),
      );
}

/// Reminds the author that the message or title being edited is public.
final class PublicEditReminder extends StatelessWidget {
  const PublicEditReminder({
    required this.controller,
    required this.channel,
    super.key,
  });

  final MobileController controller;
  final KaedeChannel channel;

  @override
  Widget build(BuildContext context) {
    final status = controller.publicForumStatus(channel.ref);
    if (status == null || !status.postsPublicly) {
      return const SizedBox.shrink();
    }
    return PublicForumNoticeRow(
      icon: Icons.public_rounded,
      title: L10n.of(context).public_forum_edit_reminder,
      padding: const EdgeInsets.only(bottom: 12),
    );
  }
}

final class _PublicForumConfirmation extends StatefulWidget {
  const _PublicForumConfirmation({
    required this.controller,
    required this.channel,
    required this.status,
  });

  final MobileController controller;
  final KaedeChannel channel;
  final PublicForumStatus status;

  @override
  State<_PublicForumConfirmation> createState() =>
      _PublicForumConfirmationState();
}

final class _PublicForumConfirmationState
    extends State<_PublicForumConfirmation> {
  late PublicForumStatus _status = widget.status;
  late final _alias = TextEditingController(text: widget.status.alias ?? '');
  var _busy = false;
  String? _error;

  @override
  void dispose() {
    _alias.dispose();
    super.dispose();
  }

  Future<void> _confirm() async {
    if (_busy) return;
    final strings = L10n.of(context);
    setState(() {
      _busy = true;
      _error = null;
    });
    try {
      final alias = _alias.text.trim();
      final confirmed = await widget.controller.confirmPublicForum(
        widget.channel.ref,
        shown: _status,
        alias: alias.isEmpty ? null : alias,
      );
      if (!mounted) return;
      if (!confirmed.needsConfirmation) {
        Navigator.pop(context, true);
        return;
      }
      setState(() {
        _status = confirmed;
        _error = strings.public_forum_changed;
      });
    } on Object catch (error) {
      if (error is KaedeException && error.code == 'PUBLIC_FORUM_CHANGED') {
        await _reload();
      } else if (mounted) {
        setState(() => _error = userFacingError(error,
            summary: strings.public_forum_confirm_failed));
      }
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  Future<void> _reload() async {
    try {
      final status =
          await widget.controller.loadPublicForumStatus(widget.channel);
      if (!mounted) return;
      if (!status.needsConfirmation) {
        Navigator.pop(context, true);
        return;
      }
      setState(() {
        _status = status;
        _error = L10n.of(context).public_forum_changed;
      });
    } on Object catch (error) {
      if (mounted) setState(() => _error = userFacingError(error));
    }
  }

  @override
  Widget build(BuildContext context) {
    final strings = L10n.of(context);
    return PopScope(
      canPop: !_busy,
      child: SingleChildScrollView(
        padding: EdgeInsets.fromLTRB(
          20,
          0,
          20,
          MediaQuery.viewInsetsOf(context).bottom + 20,
        ),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          mainAxisSize: MainAxisSize.min,
          children: [
            Text(
              strings.public_forum_confirm_title,
              style: Theme.of(context).textTheme.titleLarge,
            ),
            const SizedBox(height: 8),
            Text(
              strings.public_forum_confirm_body,
              style: TextStyle(color: context.kaede.textSoft, height: 1.4),
            ),
            const SizedBox(height: 18),
            TextField(
              key: const ValueKey('public-forum-name'),
              controller: _alias,
              enabled: !_busy,
              maxLength: 50,
              decoration: InputDecoration(
                labelText: strings.public_forum_name,
                hintText: _status.displayName,
                helperText:
                    strings.public_forum_name_helper(_status.displayName),
                helperMaxLines: 3,
                counterText: '',
                floatingLabelBehavior: FloatingLabelBehavior.always,
              ),
            ),
            const SizedBox(height: 14),
            PublicForumNoticeRow(
              icon: _status.indexable
                  ? Icons.search_rounded
                  : Icons.search_off_rounded,
              title: _status.indexable
                  ? strings.public_forum_indexed
                  : strings.public_forum_not_indexed,
              padding: const EdgeInsets.symmetric(vertical: 6),
            ),
            PublicForumNoticeRow(
              icon: _status.shopping
                  ? Icons.shopping_bag_outlined
                  : Icons.link_off_rounded,
              title: _status.shopping
                  ? strings.public_forum_shopping
                  : strings.public_forum_no_shopping,
              padding: const EdgeInsets.symmetric(vertical: 6),
            ),
            const SizedBox(height: 10),
            Text(
              strings.public_forum_confirm_withdraw,
              style: TextStyle(
                color: context.kaede.muted,
                fontSize: 13,
                height: 1.4,
              ),
            ),
            if (_error case final error?) ...[
              const SizedBox(height: 12),
              Text(error, style: TextStyle(color: context.kaede.danger)),
            ],
            const SizedBox(height: 18),
            ActionButton(
              key: const ValueKey('public-forum-confirm'),
              onPressed: _busy ? null : _confirm,
              child: Text(strings.public_forum_confirm_action),
            ),
            const SizedBox(height: 4),
            ActionButton(
              kind: ActionButtonKind.text,
              onPressed: _busy ? null : () => Navigator.pop(context, false),
              child: Text(strings.ui_cancel_35afca3b),
            ),
          ],
        ),
      ),
    );
  }
}
