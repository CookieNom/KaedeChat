import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:kaede_mobile/src/api/public_forum_repository.dart';
import 'package:kaede_mobile/src/app/mobile_controller.dart';
import 'package:kaede_mobile/src/core/errors.dart';
import 'package:kaede_mobile/src/domain/public_forums.dart';
import 'package:kaede_mobile/src/features/shared/action_feedback.dart';
import 'package:kaede_mobile/src/l10n/language_controller.dart';
import 'package:kaede_mobile/src/theme/kaede_theme.dart';
import 'package:url_launcher/url_launcher.dart';

final class MyPublicPostsScreen extends ConsumerStatefulWidget {
  const MyPublicPostsScreen({super.key});

  @override
  ConsumerState<MyPublicPostsScreen> createState() =>
      _MyPublicPostsScreenState();
}

final class _MyPublicPostsScreenState
    extends ConsumerState<MyPublicPostsScreen> {
  List<PublicPost> _posts = const [];
  String? _nextCursor;
  Object? _error;
  var _loading = false;
  var _withdrawing = false;

  MobileController get _controller =>
      ref.read(mobileControllerProvider.notifier);

  @override
  void initState() {
    super.initState();
    unawaited(_load());
  }

  Future<void> _load({bool more = false}) async {
    if (_loading) return;
    setState(() {
      _loading = true;
      _error = null;
    });
    try {
      final page = await _controller.repository
          .publicPosts(cursor: more ? _nextCursor : null);
      if (!mounted) return;
      setState(() {
        _posts = more ? [..._posts, ...page.items] : page.items;
        _nextCursor = page.nextCursor;
      });
    } on Object catch (error) {
      if (mounted) setState(() => _error = error);
    } finally {
      if (mounted) setState(() => _loading = false);
    }
  }

  /// Withdraws [post], or everything when it is null.
  Future<void> _withdraw(PublicPost? post) async {
    if (_withdrawing) return;
    final strings = L10n.of(context);
    final confirmed = await showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        title: Text(post == null
            ? strings.public_posts_withdraw_all_title
            : strings.public_posts_withdraw_title),
        content: Text(post == null
            ? strings.public_posts_withdraw_all_body
            : post.isTopic
                ? strings.public_posts_withdraw_topic_body
                : strings.public_posts_withdraw_reply_body),
        actions: [
          ActionButton(
            kind: ActionButtonKind.text,
            onPressed: () => Navigator.pop(context, false),
            child: Text(strings.ui_cancel_35afca3b),
          ),
          ActionButton(
            onPressed: () => Navigator.pop(context, true),
            child: Text(post == null
                ? strings.public_posts_withdraw_all
                : strings.public_posts_withdraw),
          ),
        ],
      ),
    );
    if (confirmed != true || !mounted) return;
    setState(() => _withdrawing = true);
    try {
      final repository = _controller.repository;
      if (post == null) {
        await repository.withdrawAllPublicPosts();
      } else {
        await repository.withdrawPublicPost(post.id);
      }
      if (!mounted) return;
      setState(() {
        _posts = post == null
            ? const []
            : _posts.where((item) => item.id != post.id).toList();
        if (post == null) _nextCursor = null;
      });
      showActionFeedback(
          context,
          post == null
              ? strings.public_posts_withdrawn_all
              : strings.public_posts_withdrawn);
    } on Object catch (error) {
      if (mounted) {
        showActionFeedback(
            context,
            userFacingError(error,
                summary: strings.public_posts_withdraw_failed),
            error: true);
      }
    } finally {
      if (mounted) setState(() => _withdrawing = false);
    }
  }

  Uri? _publicPage(PublicPost post) {
    final home = _controller.api.tokens?.instance;
    final url = Uri.tryParse(post.url ?? '');
    if (post.url == null || url == null || home == null) return null;
    final page = Uri.https(home.value, '/').resolveUri(url);
    return page.scheme == 'https' ? page : null;
  }

  Future<void> _view(Uri page) async {
    if (!await launchUrl(page, mode: LaunchMode.externalApplication) &&
        mounted) {
      showActionFeedback(context, L10n.of(context).public_posts_view_failed,
          error: true);
    }
  }

  @override
  Widget build(BuildContext context) {
    final strings = L10n.of(context);
    return Scaffold(
      appBar: AppBar(title: Text(strings.public_posts_title)),
      body: RefreshIndicator(
        onRefresh: _load,
        child: ListView(
          physics: const AlwaysScrollableScrollPhysics(),
          padding: const EdgeInsets.fromLTRB(16, 12, 16, 32),
          children: [
            Text(
              strings.public_posts_description,
              style: TextStyle(color: context.kaede.muted, height: 1.4),
            ),
            const SizedBox(height: 16),
            if (_posts.isNotEmpty) ...[
              ActionButton(
                kind: ActionButtonKind.outlined,
                onPressed: _withdrawing ? null : () => _withdraw(null),
                icon: const Icon(Icons.public_off_rounded, size: 18),
                label: Text(strings.public_posts_withdraw_all),
              ),
              const SizedBox(height: 12),
            ],
            for (final post in _posts)
              _PublicPostCard(
                key: ValueKey(post.id),
                post: post,
                onView: switch (post.live ? _publicPage(post) : null) {
                  final Uri page => () => _view(page),
                  null => null,
                },
                onWithdraw: _withdrawing ? null : () => _withdraw(post),
              ),
            if (_loading)
              const Padding(
                padding: EdgeInsets.all(20),
                child: Center(child: CircularProgressIndicator()),
              )
            else if (_error case final error?) ...[
              Text(
                userFacingError(error, summary: strings.public_posts_failed),
                textAlign: TextAlign.center,
                style: TextStyle(color: context.kaede.danger),
              ),
              const SizedBox(height: 8),
              Center(
                child: ActionButton(
                  kind: ActionButtonKind.outlined,
                  onPressed: () =>
                      _load(more: _posts.isNotEmpty && _nextCursor != null),
                  child: Text(strings.ui_retry_8036af59),
                ),
              ),
            ] else if (_nextCursor != null)
              Center(
                child: ActionButton(
                  kind: ActionButtonKind.outlined,
                  onPressed: () => _load(more: true),
                  child: Text(strings.ui_load_more_2b7b053e),
                ),
              )
            else if (_posts.isEmpty)
              Padding(
                padding: const EdgeInsets.symmetric(vertical: 32),
                child: Text(
                  strings.public_posts_empty,
                  textAlign: TextAlign.center,
                  style: TextStyle(color: context.kaede.textSoft),
                ),
              ),
          ],
        ),
      ),
    );
  }
}

final class _PublicPostCard extends StatelessWidget {
  const _PublicPostCard({
    required this.post,
    required this.onView,
    required this.onWithdraw,
    super.key,
  });

  final PublicPost post;
  final FutureOr<void> Function()? onView;
  final FutureOr<void> Function()? onWithdraw;

  @override
  Widget build(BuildContext context) {
    final strings = L10n.of(context);
    final muted = TextStyle(color: context.kaede.muted, fontSize: 13);
    final published = post.publishedAt?.toLocal();
    return Card(
      margin: const EdgeInsets.only(bottom: 12),
      child: Padding(
        padding: const EdgeInsets.fromLTRB(16, 14, 16, 10),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Text(
              post.isTopic
                  ? post.title
                  : strings.public_posts_reply_to(post.title),
              maxLines: 2,
              overflow: TextOverflow.ellipsis,
              style: const TextStyle(fontSize: 16, fontWeight: FontWeight.w700),
            ),
            const SizedBox(height: 4),
            Text(
              <String>[
                strings.public_posts_location(post.forumName, post.guildName),
                if (published != null)
                  MaterialLocalizations.of(context).formatMediumDate(published),
              ].join(' · '),
              style: muted,
            ),
            if (post.excerpt.isNotEmpty) ...[
              const SizedBox(height: 8),
              Text(
                post.excerpt,
                maxLines: 3,
                overflow: TextOverflow.ellipsis,
                style: TextStyle(color: context.kaede.textSoft, height: 1.4),
              ),
            ],
            if (!post.live) ...[
              const SizedBox(height: 8),
              Row(
                children: [
                  Icon(Icons.visibility_off_outlined,
                      size: 16, color: context.kaede.muted),
                  const SizedBox(width: 6),
                  Expanded(
                      child: Text(strings.public_posts_hidden, style: muted)),
                ],
              ),
            ],
            const SizedBox(height: 8),
            Wrap(
              spacing: 8,
              runSpacing: 4,
              children: [
                if (onView != null)
                  ActionButton(
                    kind: ActionButtonKind.outlined,
                    onPressed: onView,
                    child: Text(strings.public_posts_view),
                  ),
                ActionButton(
                  kind: ActionButtonKind.text,
                  onPressed: onWithdraw,
                  child: Text(strings.public_posts_withdraw),
                ),
              ],
            ),
          ],
        ),
      ),
    );
  }
}
