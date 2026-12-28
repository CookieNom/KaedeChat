import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:intl/intl.dart';
import 'package:kaede_mobile/src/api/kaede_repository.dart';
import 'package:kaede_mobile/src/api/media_urls.dart';
import 'package:kaede_mobile/src/app/mobile_controller.dart';
import 'package:kaede_mobile/src/core/errors.dart';
import 'package:kaede_mobile/src/core/refs.dart';
import 'package:kaede_mobile/src/domain/models.dart';
import 'package:kaede_mobile/src/domain/thread_permissions.dart';
import 'package:kaede_mobile/src/e2ee/client.dart';
import 'package:kaede_mobile/src/e2ee/media.dart';
import 'package:kaede_mobile/src/features/chat/attachment_spoiler.dart';
import 'package:kaede_mobile/src/features/chat/clipboard_image.dart';
import 'package:kaede_mobile/src/features/chat/composer_pickers.dart';
import 'package:kaede_mobile/src/features/chat/link_privacy.dart';
import 'package:kaede_mobile/src/features/chat/message_formatting.dart';
import 'package:kaede_mobile/src/features/chat/public_forum_posting.dart';
import 'package:kaede_mobile/src/features/shared/action_feedback.dart';
import 'package:kaede_mobile/src/features/shared/attachment_picker.dart';
import 'package:kaede_mobile/src/features/shared/content_report.dart';
import 'package:kaede_mobile/src/l10n/language_controller.dart';
import 'package:kaede_mobile/src/protocol/generated.dart';
import 'package:kaede_mobile/src/theme/kaede_theme.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:uuid/uuid.dart';

enum ForumViewMode { list, gallery }

@visibleForTesting
bool canSubmitForumPost({
  required String title,
  required String content,
  required int attachmentCount,
  required bool requiresTag,
  required int selectedTagCount,
}) {
  final trimmedTitle = title.trim();
  final trimmedContent = content.trim();
  return trimmedTitle.isNotEmpty &&
      trimmedTitle.length <= 100 &&
      trimmedContent.length <= 2000 &&
      (trimmedContent.isNotEmpty || attachmentCount > 0) &&
      (!requiresTag || selectedTagCount > 0);
}

@visibleForTesting
bool canCreateForumPostNow(
  KaedeChannel channel, {
  required bool hasAttachments,
}) =>
    canCreateForumPost(channel) &&
    (!hasAttachments || channel.allows(Permission.attachFiles));

@visibleForTesting
List<KaedeChannel> mergeForumPostPages(
  Iterable<KaedeChannel> current,
  Iterable<KaedeChannel> next,
) {
  final seen = <EntityRef>{};
  return List.unmodifiable(<KaedeChannel>[
    for (final post in <KaedeChannel>[...current, ...next])
      if (seen.add(post.ref)) post,
  ]);
}

// Keep the loaded order while reading, but never retain removed or hidden posts.
@visibleForTesting
List<KaedeChannel> updateLoadedForumPosts(
  Iterable<KaedeChannel> posts,
  Iterable<KaedeChannel> threads,
  EntityRef forum, {
  String query = '',
  Set<String> tags = const {},
}) {
  final needle = query.trim().toLowerCase();
  final readable = {
    for (final thread in threads)
      if (thread.parentRef == forum &&
          canReadRetainedChannelHistory(thread) &&
          (needle.isEmpty ||
              (thread.name ?? '').toLowerCase().contains(needle)) &&
          (tags.isEmpty || thread.appliedTagIds.any(tags.contains)))
        thread.ref: thread,
  };
  return [
    for (final post in posts)
      if (readable[post.ref] case final updated?) updated,
  ];
}

@visibleForTesting
String forumThreadFeedRevision(
  Iterable<KaedeChannel> threads,
  EntityRef forum,
) {
  final children = threads
      .where((thread) => thread.parentRef == forum)
      .toList(growable: false)
    ..sort((left, right) => left.ref.wire.compareTo(right.ref.wire));
  return children
      .map((thread) => [
            thread.ref.wire,
            canReadRetainedChannelHistory(thread),
            thread.version ?? '',
            thread.messageCount,
            thread.flags,
            thread.appliedTagIds.join(','),
            thread.archived,
            thread.locked,
            thread.name ?? '',
            thread.starterMessage?.content ?? '',
            thread.starterMessage?.attachments.length ?? 0,
            thread.starterMessage?.editedAt?.toIso8601String() ?? '',
            thread.starterMessage?.deletedAt?.toIso8601String() ?? '',
            thread.starterMessage?.pinned ?? false,
            thread.starterMessage?.reactionCounts.toString() ?? '',
          ].join(':'))
      .join('|');
}

final class ForumChannelView extends ConsumerStatefulWidget {
  const ForumChannelView({
    required this.channel,
    required this.onOpenThread,
    super.key,
  });

  final KaedeChannel channel;
  final ValueChanged<KaedeChannel> onOpenThread;

  @override
  ConsumerState<ForumChannelView> createState() => _ForumChannelViewState();
}

final class _ForumChannelViewState extends ConsumerState<ForumChannelView> {
  final _search = TextEditingController();
  final _scroll = ScrollController();
  final _selectedTags = <String>{};
  Timer? _searchDebounce;
  Timer? _liveReloadDebounce;
  List<KaedeChannel> _posts = const [];
  var _hasMore = false;
  String? _cursor;
  var _sortOrder = 0;
  var _viewMode = ForumViewMode.list;
  var _loading = true;
  var _loadingMore = false;
  var _liveReloadPending = false;
  var _refreshing = false;
  var _requestGeneration = 0;
  String? _error;

  String get _preferenceKey => 'forum-view:${widget.channel.ref.wire}';

  @override
  void initState() {
    super.initState();
    _sortOrder = widget.channel.defaultSortOrder ?? 0;
    _viewMode = widget.channel.defaultForumLayout == 2
        ? ForumViewMode.gallery
        : ForumViewMode.list;
    _search.addListener(_searchChanged);
    _scroll.addListener(_scrollChanged);
    unawaited(_restorePreferencesAndLoad());
  }

  @override
  void didUpdateWidget(covariant ForumChannelView oldWidget) {
    super.didUpdateWidget(oldWidget);
    final couldRead = canReadRetainedChannelHistory(oldWidget.channel);
    final canRead = canReadRetainedChannelHistory(widget.channel);
    final changedForum = oldWidget.channel.ref != widget.channel.ref;
    if (changedForum || (couldRead && !canRead)) {
      _liveReloadDebounce?.cancel();
      _searchDebounce?.cancel();
      _requestGeneration += 1;
      _posts = const [];
      _hasMore = false;
      _cursor = null;
      _loading = canRead;
      _loadingMore = false;
      _liveReloadPending = false;
      _refreshing = false;
      _error = null;
    } else if (!couldRead && canRead) {
      unawaited(_load());
    }
    if (changedForum) {
      _selectedTags.clear();
      _search.clear();
      _searchDebounce?.cancel();
      _sortOrder = widget.channel.defaultSortOrder ?? 0;
      _viewMode = widget.channel.defaultForumLayout == 2
          ? ForumViewMode.gallery
          : ForumViewMode.list;
      unawaited(_restorePreferencesAndLoad());
    }
  }

  @override
  void dispose() {
    _searchDebounce?.cancel();
    _liveReloadDebounce?.cancel();
    _scroll
      ..removeListener(_scrollChanged)
      ..dispose();
    _search
      ..removeListener(_searchChanged)
      ..dispose();
    super.dispose();
  }

  Future<void> _restorePreferencesAndLoad() async {
    final forum = widget.channel.ref;
    final preferences = await SharedPreferences.getInstance();
    if (!mounted || widget.channel.ref != forum) return;
    final saved = preferences.getStringList(_preferenceKey);
    if (saved != null && saved.length == 2) {
      setState(() {
        _sortOrder = int.tryParse(saved[0]) ?? _sortOrder;
        _viewMode = saved[1] == ForumViewMode.gallery.name
            ? ForumViewMode.gallery
            : ForumViewMode.list;
      });
    }
    if (canReadRetainedChannelHistory(widget.channel)) await _load();
  }

  void _searchChanged() {
    _searchDebounce?.cancel();
    _searchDebounce = Timer(Duration(milliseconds: 300), _load);
  }

  void _scrollChanged() {
    if (!_scroll.hasClients || _loading || _loadingMore) return;
    if (_liveReloadPending && !_scrolledDown) {
      _scheduleLiveReload();
    } else if (_scroll.position.extentAfter <= 280 &&
        _hasMore &&
        _cursor != null) {
      unawaited(_load(append: true));
    }
  }

  Future<void> _savePreferences() async {
    final preferences = await SharedPreferences.getInstance();
    await preferences.setStringList(
      _preferenceKey,
      <String>['$_sortOrder', _viewMode.name],
    );
  }

  bool get _scrolledDown =>
      _scroll.hasClients && _scroll.position.extentBefore > 0;

  void _scheduleLiveReload() {
    _liveReloadPending = true;
    _liveReloadDebounce?.cancel();
    _liveReloadDebounce = Timer(Duration(milliseconds: 180), () {
      if (!_liveReloadPending) return;
      final threads = ref.read(mobileControllerProvider).threads;
      setState(() {
        _posts = updateLoadedForumPosts(
          _posts,
          threads,
          widget.channel.ref,
          query: _search.text,
          tags: _selectedTags,
        );
      });
      if ((_posts.isEmpty || !_scrolledDown) &&
          !_loadingMore &&
          !_loading &&
          !_refreshing) {
        unawaited(_load(silent: true));
      }
    });
  }

  Future<void> _load({bool silent = false, bool append = false}) async {
    if (!canReadRetainedChannelHistory(widget.channel)) return;
    final generation = ++_requestGeneration;
    final pending = append && (_liveReloadPending || _refreshing);
    _liveReloadPending = pending;
    _refreshing = silent;
    if (!silent) {
      setState(() {
        _loading = !append;
        _loadingMore = append;
        _error = null;
      });
    }
    try {
      final controller = ref.read(mobileControllerProvider.notifier);
      final before = ref.read(mobileControllerProvider).threads;
      final page = await controller.loadThreads(
        widget.channel.ref,
        includeArchived: true,
        cursor: append ? _cursor : null,
        sortOrder: _sortOrder,
        tagIds: _selectedTags.toList(growable: false),
        query: _search.text,
      );
      if (!mounted || generation != _requestGeneration) return;
      if (silent && _scrolledDown) {
        _liveReloadPending = true;
        return;
      }

      // loadThreads publishes its own results. Only unrelated changes during
      // the request need another refresh.
      if (_liveReloadPending && !pending) {
        final forum = widget.channel.ref;
        final expected = mergeForumPostPages(page.threads, before);
        final current = ref.read(mobileControllerProvider).threads;
        _liveReloadPending = forumThreadFeedRevision(expected, forum) !=
            forumThreadFeedRevision(current, forum);
      }
      _posts =
          append ? mergeForumPostPages(_posts, page.threads) : page.threads;
      _hasMore = page.hasMore && page.threads.isNotEmpty;
      _cursor = page.nextCursor;
    } on Object catch (error) {
      if (!mounted || generation != _requestGeneration || silent) return;
      _error = userFacingError(error,
          summary: append
              ? L10n.of(context).ui_could_not_load_more_posts_9c18b04d
              : L10n.of(context).ui_could_not_load_posts_6050ecea);
    } finally {
      if (mounted && generation == _requestGeneration) {
        setState(() {
          _loading = false;
          _loadingMore = false;
          _refreshing = false;
        });
        if (_liveReloadPending) _scheduleLiveReload();
      }
    }
  }

  Future<void> _showSortAndView() async {
    var sort = _sortOrder;
    var view = _viewMode;
    final result = await showModalBottomSheet<(int, ForumViewMode)>(
      context: context,
      showDragHandle: true,
      builder: (sheetContext) => StatefulBuilder(
        builder: (context, setSheetState) => SafeArea(
          child: SingleChildScrollView(
            padding: EdgeInsets.fromLTRB(20, 0, 20, 20),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.stretch,
              mainAxisSize: MainAxisSize.min,
              children: [
                Text(L10n.of(context).ui_sort_by_e5fab21e,
                    style: TextStyle(
                      color: context.kaede.muted,
                      fontSize: 16,
                      fontWeight: FontWeight.w700,
                    )),
                RadioGroup<int>(
                  groupValue: sort,
                  onChanged: (value) =>
                      setSheetState(() => sort = value ?? sort),
                  child: Column(
                    children: [
                      RadioListTile<int>(
                        contentPadding: EdgeInsets.zero,
                        title:
                            Text(L10n.of(context).ui_recently_active_58db5e19),
                        value: 0,
                      ),
                      RadioListTile<int>(
                        contentPadding: EdgeInsets.zero,
                        title: Text(L10n.of(context).ui_date_posted_1e479eb4),
                        value: 1,
                      ),
                    ],
                  ),
                ),
                Divider(),
                SizedBox(height: 8),
                Text(L10n.of(context).ui_view_as_9a20fd28,
                    style: TextStyle(
                      color: context.kaede.muted,
                      fontSize: 16,
                      fontWeight: FontWeight.w700,
                    )),
                RadioGroup<ForumViewMode>(
                  groupValue: view,
                  onChanged: (value) =>
                      setSheetState(() => view = value ?? view),
                  child: Column(
                    children: [
                      RadioListTile<ForumViewMode>(
                        contentPadding: EdgeInsets.zero,
                        title: Text(L10n.of(context).ui_list_8d2937a1),
                        value: ForumViewMode.list,
                      ),
                      RadioListTile<ForumViewMode>(
                        contentPadding: EdgeInsets.zero,
                        title: Text(L10n.of(context).ui_gallery_d7b54cdd),
                        value: ForumViewMode.gallery,
                      ),
                    ],
                  ),
                ),
                Divider(),
                ActionButton(
                  kind: ActionButtonKind.text,
                  style: TextButton.styleFrom(
                    alignment: Alignment.centerLeft,
                    foregroundColor: context.kaede.text,
                  ),
                  onPressed: () => Navigator.pop(
                    sheetContext,
                    (
                      widget.channel.defaultSortOrder ?? 0,
                      widget.channel.defaultForumLayout == 2
                          ? ForumViewMode.gallery
                          : ForumViewMode.list,
                    ),
                  ),
                  child: Text(L10n.of(context).ui_reset_to_default_0db9f7dc),
                ),
                SizedBox(height: 4),
                ActionButton(
                  onPressed: () => Navigator.pop(sheetContext, (sort, view)),
                  child: Text(L10n.of(context).ui_done_8dd31791),
                ),
              ],
            ),
          ),
        ),
      ),
    );
    if (result == null || !mounted) return;
    setState(() {
      _sortOrder = result.$1;
      _viewMode = result.$2;
    });
    unawaited(_savePreferences());
    await _load();
  }

  Future<void> _newPost() async {
    final created = await showModalBottomSheet<KaedeChannel>(
      context: context,
      isScrollControlled: true,
      useSafeArea: true,
      backgroundColor: context.kaede.canvas,
      builder: (_) => _NewForumPostSheet(channel: widget.channel),
    );
    if (created == null || !mounted) return;
    await _load();
    widget.onOpenThread(created);
  }

  void _toggleTag(String tag) {
    setState(() {
      if (!_selectedTags.remove(tag)) {
        if (_selectedTags.length == 5) {
          ScaffoldMessenger.of(context).showSnackBar(
            SnackBar(
                content:
                    Text(L10n.of(context).ui_select_up_to_5_tags_526e5769)),
          );
          return;
        }
        _selectedTags.add(tag);
      }
    });
    unawaited(_load());
  }

  @override
  Widget build(BuildContext context) {
    ref.listen<String>(
      mobileControllerProvider.select(
        (state) => forumThreadFeedRevision(state.threads, widget.channel.ref),
      ),
      (previous, next) {
        if (previous != next && canReadRetainedChannelHistory(widget.channel)) {
          _scheduleLiveReload();
        }
      },
    );
    final canReadHistory = canReadRetainedChannelHistory(widget.channel);
    final canPost = canCreateForumPost(widget.channel);
    return Column(
      children: [
        Padding(
          padding: EdgeInsets.fromLTRB(12, 10, 12, 4),
          child: Row(
            children: [
              if (canReadHistory)
                Expanded(
                  child: TextField(
                    key: ValueKey('forum-search'),
                    controller: _search,
                    textInputAction: TextInputAction.search,
                    decoration: InputDecoration(
                      hintText: L10n.of(context).ui_search_c646a2c9,
                      prefixIcon: Icon(Icons.search_rounded),
                    ),
                  ),
                )
              else
                Spacer(),
              if (canPost) ...[
                SizedBox(width: 8),
                ActionButton(
                  key: ValueKey('forum-new-post'),
                  onPressed: _newPost,
                  icon: Icon(Icons.chat_bubble_rounded, size: 17),
                  label: Text(L10n.of(context).ui_new_post_962e3f25),
                ),
              ],
            ],
          ),
        ),
        PublicForumNotice(channel: widget.channel),
        if (canReadHistory && widget.channel.availableTags.isNotEmpty)
          SizedBox(
            height: 48,
            child: ListView.separated(
              scrollDirection: Axis.horizontal,
              padding: EdgeInsets.symmetric(horizontal: 12),
              itemCount: widget.channel.availableTags.length,
              separatorBuilder: (_, __) => SizedBox(width: 7),
              itemBuilder: (context, index) {
                final tag = widget.channel.availableTags[index];
                return FilterChip(
                  label: ForumTagLabel(
                    tag: tag,
                    originDomain: widget.channel.ref.domain,
                  ),
                  selected: _selectedTags.contains(tag.id),
                  onSelected: (_) => _toggleTag(tag.id),
                );
              },
            ),
          ),
        if (canReadHistory)
          Align(
            alignment: Alignment.centerLeft,
            child: Padding(
              padding: EdgeInsets.fromLTRB(12, 4, 12, 8),
              child: ActionButton(
                kind: ActionButtonKind.outlined,
                key: ValueKey('forum-sort-view'),
                onPressed: _showSortAndView,
                icon: Icon(Icons.swap_vert_rounded, size: 18),
                label: Text(L10n.of(context).ui_sort_view_a4a696b0),
              ),
            ),
          ),
        Divider(height: 1),
        if (canReadHistory && ((_loading && _posts.isNotEmpty) || _loadingMore))
          LinearProgressIndicator(minHeight: 2),
        Expanded(
          child: canReadHistory
              ? _buildPosts()
              : Center(
                  child: Padding(
                    padding: EdgeInsets.all(28),
                    child: Text(
                      L10n.of(context)
                          .ui_message_history_is_unavailable_new_posts_will_33622782,
                      textAlign: TextAlign.center,
                      style: TextStyle(color: context.kaede.muted),
                    ),
                  ),
                ),
        ),
      ],
    );
  }

  Widget _buildPosts() {
    if (_loading && _posts.isEmpty) {
      return Center(child: CircularProgressIndicator());
    }
    if (_error case final error? when _posts.isEmpty) {
      return Center(
        child: Padding(
          padding: EdgeInsets.all(24),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              Text(error, textAlign: TextAlign.center),
              SizedBox(height: 12),
              ActionButton(
                  kind: ActionButtonKind.outlined,
                  onPressed: _load,
                  child: Text(L10n.of(context).ui_retry_8036af59)),
            ],
          ),
        ),
      );
    }
    if (_posts.isEmpty) {
      return Center(
        child: Text(
          _search.text.trim().isNotEmpty || _selectedTags.isNotEmpty
              ? L10n.of(context).ui_no_posts_match_your_search_6560539d
              : L10n.of(context).ui_no_posts_yet_bd6ea88b,
          style: TextStyle(color: context.kaede.muted),
        ),
      );
    }
    if (_viewMode == ForumViewMode.gallery) {
      return LayoutBuilder(
        builder: (context, constraints) {
          final columns = constraints.maxWidth >= 700
              ? 3
              : constraints.maxWidth >= 430
                  ? 2
                  : 1;
          return GridView.builder(
            controller: _scroll,
            padding: EdgeInsets.all(12),
            gridDelegate: SliverGridDelegateWithFixedCrossAxisCount(
              crossAxisCount: columns,
              crossAxisSpacing: 10,
              mainAxisSpacing: 10,
              childAspectRatio: .9,
            ),
            itemCount: _posts.length,
            itemBuilder: (_, index) => _ForumPostCard(
              post: _posts[index],
              forum: widget.channel,
              gallery: true,
              onTap: () => widget.onOpenThread(_posts[index]),
            ),
          );
        },
      );
    }
    return RefreshIndicator(
      onRefresh: _load,
      child: ListView.separated(
        controller: _scroll,
        padding: EdgeInsets.all(12),
        itemCount: _posts.length,
        separatorBuilder: (_, __) => SizedBox(height: 10),
        itemBuilder: (_, index) => _ForumPostCard(
          post: _posts[index],
          forum: widget.channel,
          onTap: () => widget.onOpenThread(_posts[index]),
        ),
      ),
    );
  }
}

@visibleForTesting
KaedeAttachment? forumPostThumbnail(KaedeChannel post) =>
    post.starterMessage?.attachments
        .where((attachment) =>
            attachment.scanStatus == 'clean' &&
            attachment.contentType.startsWith('image/') &&
            !isAttachmentSpoiler(attachment.filename))
        .firstOrNull;

final class _ForumPostCard extends StatelessWidget {
  const _ForumPostCard({
    required this.post,
    required this.forum,
    required this.onTap,
    this.gallery = false,
  });

  final KaedeChannel post;
  final KaedeChannel forum;
  final VoidCallback onTap;
  final bool gallery;

  @override
  Widget build(BuildContext context) {
    final starter = post.starterMessage;
    final image = forumPostThumbnail(post);
    final tags = <ForumTag>[
      for (final tag in forum.availableTags)
        if (post.appliedTagIds.contains(tag.id)) tag,
    ];
    final content =
        starter?.content?.replaceAll(messageSpoilerRegExp, '•••').trim() ?? '';
    final date = post.createdAt;
    return Material(
      color: context.kaede.panel,
      borderRadius: BorderRadius.circular(KaedeRadius.medium),
      child: InkWell(
        onTap: onTap,
        borderRadius: BorderRadius.circular(KaedeRadius.medium),
        child: Container(
          padding: EdgeInsets.all(14),
          decoration: BoxDecoration(
            borderRadius: BorderRadius.circular(KaedeRadius.medium),
            border: Border.all(color: context.kaede.border),
          ),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            mainAxisSize: gallery ? MainAxisSize.max : MainAxisSize.min,
            children: [
              Row(
                children: [
                  if (post.pinned) ...[
                    Icon(Icons.push_pin_rounded,
                        size: 16, color: context.kaede.coralText),
                    SizedBox(width: 6),
                  ],
                  Expanded(
                    child: Text(
                      post.name ?? L10n.of(context).forum_untitled,
                      maxLines: 2,
                      overflow: TextOverflow.ellipsis,
                      style: TextStyle(
                        fontSize: 16,
                        fontWeight: FontWeight.w800,
                      ),
                    ),
                  ),
                  IconButton(
                    tooltip: L10n.of(context).report_forum_post,
                    icon: const Icon(Icons.flag_outlined, size: 20),
                    onPressed: () async {
                      await showContentReport(context,
                          type: 'forum_post',
                          reference: post.ref.wire,
                          name: post.name);
                    },
                  ),
                  if (!gallery && image != null) ...[
                    SizedBox(width: 12),
                    SizedBox.square(
                      dimension: 72,
                      child: _ForumPostImage(attachment: image),
                    ),
                  ],
                  if (post.encryptionMode == 'e2ee')
                    Icon(Icons.lock_rounded,
                        size: 14, color: context.kaede.muted),
                ],
              ),
              if (tags.isNotEmpty) ...[
                SizedBox(height: 8),
                Wrap(
                  spacing: 5,
                  runSpacing: 5,
                  children: [
                    for (final tag in tags)
                      Container(
                        padding:
                            EdgeInsets.symmetric(horizontal: 7, vertical: 3),
                        decoration: BoxDecoration(
                          color: context.kaede.raised,
                          borderRadius: BorderRadius.circular(20),
                        ),
                        child: ForumTagLabel(
                          tag: tag,
                          originDomain: forum.ref.domain,
                          fontSize: 11.5,
                          emojiSize: 14,
                        ),
                      ),
                  ],
                ),
              ],
              if (content.isNotEmpty) ...[
                SizedBox(height: 9),
                Text(
                  content,
                  maxLines: gallery && image == null ? 6 : 2,
                  overflow: TextOverflow.ellipsis,
                  style: TextStyle(color: context.kaede.textSoft),
                ),
              ],
              if (gallery && image != null) ...[
                SizedBox(height: 10),
                Expanded(
                    child: _ForumPostImage(attachment: image, gallery: true)),
              ] else if (gallery)
                Spacer(),
              SizedBox(height: 10),
              Row(
                children: [
                  Expanded(
                    child: Text(
                      starter?.author?.name ??
                          L10n.of(context).forum_unknown_author,
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis,
                      style: TextStyle(
                        color: context.kaede.muted,
                        fontSize: 12,
                        fontWeight: FontWeight.w600,
                      ),
                    ),
                  ),
                  Icon(Icons.chat_bubble_rounded,
                      size: 13, color: context.kaede.muted),
                  SizedBox(width: 4),
                  Text(
                      L10n.of(context)
                          .ui_value0_26e9163c((post.messageCount).toString()),
                      style:
                          TextStyle(color: context.kaede.muted, fontSize: 12)),
                  if (date != null) ...[
                    SizedBox(width: 8),
                    Text(
                      DateFormat.MMMd().format(date.toLocal()),
                      style:
                          TextStyle(color: context.kaede.muted, fontSize: 12),
                    ),
                  ],
                ],
              ),
            ],
          ),
        ),
      ),
    );
  }
}

final class _ForumPostImage extends ConsumerStatefulWidget {
  const _ForumPostImage({required this.attachment, this.gallery = false});

  final KaedeAttachment attachment;
  final bool gallery;

  @override
  ConsumerState<_ForumPostImage> createState() => _ForumPostImageState();
}

final class _ForumPostImageState extends ConsumerState<_ForumPostImage> {
  late Future<List<int>> _bytes;

  void _load() {
    final attachment = widget.attachment;
    final path = attachment.historyMediaUrl != null ||
            attachment.privateMediaUrl != null
        ? attachmentMediaPath(attachment.ref,
            historyMediaUrl: attachment.historyMediaUrl,
            privateMediaUrl: attachment.privateMediaUrl)
        : '/media/${Uri.encodeComponent(attachment.ref.domain.value)}/'
            '${attachment.ref.id.value}/${widget.gallery ? 'thumbnail_512' : 'thumbnail_128'}';
    _bytes = ref.read(mobileControllerProvider.notifier).api.getBytes(path);
  }

  @override
  void initState() {
    super.initState();
    _load();
  }

  @override
  void didUpdateWidget(covariant _ForumPostImage oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (oldWidget.attachment != widget.attachment ||
        oldWidget.gallery != widget.gallery) {
      _load();
    }
  }

  @override
  Widget build(BuildContext context) => ClipRRect(
        borderRadius: BorderRadius.circular(8),
        child: SizedBox.expand(
          child: ColoredBox(
            color: context.kaede.raised,
            child: FutureBuilder<List<int>>(
              future: _bytes,
              builder: (context, snapshot) {
                final fallback = Center(
                    child:
                        Icon(Icons.image_outlined, color: context.kaede.muted));
                if (!snapshot.hasData) return fallback;
                return Image.memory(
                  Uint8List.fromList(snapshot.data!),
                  fit: BoxFit.cover,
                  semanticLabel: widget.attachment.filename,
                  errorBuilder: (_, __, ___) => fallback,
                );
              },
            ),
          ),
        ),
      );
}

final class _NewForumPostSheet extends ConsumerStatefulWidget {
  const _NewForumPostSheet({required this.channel});

  final KaedeChannel channel;

  @override
  ConsumerState<_NewForumPostSheet> createState() => _NewForumPostSheetState();
}

final class _NewForumPostSheetState extends ConsumerState<_NewForumPostSheet> {
  final _title = TextEditingController();
  final _message = MessageEditingController();
  final _selectedTags = <String>{};
  final _attachments = <_ForumAttachment>[];
  _ForumAttachment? _uploading;
  var _pasting = false;
  var _busy = false;
  String? _error;
  String? _encryptedDraftKey;
  EncryptedForumThreadReservation? _encryptedReservation;
  Map<String, Object?>? _encryptedClaimEnvelope;
  List<EntityRef> _encryptedClaimAttachments = const <EntityRef>[];
  List<EntityRef> _encryptedClaimMentions = const <EntityRef>[];

  KaedeChannel? get _channel {
    final state = ref.read(mobileControllerProvider);
    for (final guild in state.guilds) {
      for (final channel in guild.channels) {
        if (channel.ref == widget.channel.ref) return channel;
      }
    }
    return null;
  }

  bool get _requiresTag => (_channel?.flags ?? 0) & 16 != 0;

  bool get _authorized {
    final channel = _channel;
    return channel != null &&
        canCreateForumPostNow(
          channel,
          hasAttachments: _attachments.isNotEmpty,
        );
  }

  @override
  void dispose() {
    _title.dispose();
    _message.dispose();
    for (final attachment in _attachments) {
      unawaited(attachment.deleteIfTemporary());
    }
    super.dispose();
  }

  bool get _canAddAttachment {
    final channel = _channel;
    return !_busy &&
        _encryptedReservation == null &&
        _attachments.length < 10 &&
        channel != null &&
        canCreateForumPostNow(channel, hasAttachments: true);
  }

  Future<void> _pasteImage() async {
    if (_pasting || !_canAddAttachment) return;
    setState(() {
      _pasting = true;
      _error = null;
    });
    try {
      final file = await pasteClipboardImage();
      final name = "image.${file.path.split('.').last}";
      final attachment = _ForumAttachment(
        name: name,
        file: file,
        contentType: _contentType(name),
        temporary: true,
      );
      if (!mounted || !_canAddAttachment) {
        await attachment.deleteIfTemporary();
        return;
      }
      setState(() => _attachments.add(attachment));
    } on Exception {
      if (mounted) {
        setState(() =>
            _error = L10n.of(context).ui_could_not_add_that_file_0b187501);
      }
    } finally {
      if (mounted) setState(() => _pasting = false);
    }
  }

  Future<void> _pickFiles() async {
    if (_pasting || !_canAddAttachment) return;
    final result = await pickAttachments(
      context,
      allowMultiple: true,
      withData: false,
      withReadStream: false,
    );
    if (result == null || !mounted || !_canAddAttachment) return;
    final additions = <_ForumAttachment>[];
    for (final selected in result.files.take(10 - _attachments.length)) {
      if (selected.path case final path?) {
        additions.add(_ForumAttachment(
          name: selected.name,
          file: File(path),
          contentType: _contentType(selected.name),
        ));
      }
    }
    setState(() => _attachments.addAll(additions));
  }

  Future<void> _post() async {
    if (_busy || _pasting) return;
    final forum = _channel;
    if (forum == null ||
        !canCreateForumPostNow(
          forum,
          hasAttachments: _attachments.isNotEmpty,
        )) {
      setState(() => _error =
          L10n.of(context).ui_forum_permissions_changed_try_again_c7e38449);
      return;
    }
    final title = _title.text.trim();
    var message = expandSpoilerCommand(_message.text.trim());
    if (!canSubmitForumPost(
      title: title,
      content: message,
      attachmentCount: _attachments.length,
      requiresTag: _requiresTag,
      selectedTagCount: _selectedTags.length,
    )) {
      if (_requiresTag && _selectedTags.isEmpty) {
        setState(() =>
            _error = L10n.of(context).ui_choose_at_least_one_tag_0176252e);
      }
      return;
    }
    final encryptedStarter = deferThreadStarterUntilE2eeActive(forum);
    final sortedTags = _selectedTags.toList()..sort();
    final encryptedDraftKey = jsonEncode(<String, Object?>{
      'forum': forum.ref.wire,
      'title': title,
      'message': message,
      'tags': sortedTags,
      'files': _attachments
          .map((item) => <String, Object?>{
                'path': item.file.path,
                'name': item.name,
                'content_type': item.contentType,
              })
          .toList(growable: false),
    });
    if (encryptedStarter &&
        _encryptedDraftKey != null &&
        _encryptedDraftKey != encryptedDraftKey) {
      setState(() {
        _error = L10n.of(context)
            .ui_finish_retrying_the_pending_encrypted_post_be_dd042599;
      });
      return;
    }
    setState(() {
      _busy = true;
      _error = null;
    });
    try {
      final privateContent = await preparePrivateLinks(
        context,
        message,
        ref.read(mobileControllerProvider.notifier).api.tokens!.accountKey,
      );
      if (privateContent == null || !mounted || !_authorized) return;
      message = privateContent;

      final controller = ref.read(mobileControllerProvider.notifier);
      if (!_authorized) return;
      if (encryptedStarter) {
        _encryptedDraftKey ??= encryptedDraftKey;
        _encryptedReservation ??= await controller.reserveEncryptedForumThread(
          parent: forum,
          name: title,
          clientNonce: const Uuid().v4(),
          appliedTagIds: sortedTags,
        );
        if (!_authorized) return;
        var thread = await controller.ensureRequiredThreadEncryption(
          _encryptedReservation!.channel,
        );
        _encryptedReservation = EncryptedForumThreadReservation(
          channel: thread,
          clientNonce: _encryptedReservation!.clientNonce,
          claimed: false,
        );
        if (channelEncryptionPaused(thread)) {
          throw StateError(
            L10n.current
                .ui_encryption_setup_is_required_before_the_start_25894d76,
          );
        }
        if (_encryptedClaimEnvelope == null) {
          final encryptedUploads = <EncryptedMobileUpload>[];
          for (final attachment in _attachments) {
            if (!_authorized) return;
            setState(() => _uploading = attachment);
            encryptedUploads.add(await uploadEncryptedFile(
              repository: controller.repository,
              channel: thread.ref,
              source: attachment.file,
              filename: attachment.name,
              contentType: attachment.contentType,
            ));
            if (!mounted) return;
            setState(() => _uploading = null);
          }
          if (!_authorized) return;
          final allowedMentions = <String, Object?>{
            'parse': const <String>['everyone', 'roles', 'users'],
            'users': const <String>[],
            'roles': const <String>[],
            'replied_user': false,
          };
          final intent = mobileRichMessageMentionIntent(<String, Object?>{
            'content': message.isEmpty ? null : message,
            'components': const <Object?>[],
            'allowed_mentions': allowedMentions,
          });
          final state = ref.read(mobileControllerProvider);
          final guildRef = thread.guildRef;
          final guild = guildRef == null
              ? null
              : state.guilds.where((item) => item.ref == guildRef).firstOrNull;
          if (guild == null || guildRef == null) {
            throw StateError(
              L10n.current
                  .ui_the_current_guild_roster_is_unavailable_for_e_a8abf549,
            );
          }
          _encryptedClaimMentions =
              expandedMobileEncryptedGuildMentionRecipients(
            userRefs: intent.userRefs,
            roleRefs: intent.roleRefs,
            everyone: intent.everyone,
            guild: guild,
            members: state.guildMembers[guildRef] ?? const <GuildMember>[],
            canMentionEveryone: thread.allows(Permission.administrator) ||
                thread.allows(Permission.mentionEveryone),
          );
          _encryptedClaimAttachments = encryptedUploads
              .map((item) => item.attachment)
              .toList(growable: false);
          _encryptedClaimEnvelope =
              await (await controller.e2eeClient()).encryptMessage(
            thread,
            message,
            attachments: encryptedUploads
                .map((item) => item.manifest)
                .toList(growable: false),
            mentionUserRefs: _encryptedClaimMentions,
            rich: MobileEncryptedRichMessageOptions(
              allowedMentions: allowedMentions,
            ),
          );
        }
        if (!_authorized) return;
        thread = await controller.claimEncryptedForumStarter(
          thread: thread,
          clientNonce: _encryptedReservation!.clientNonce,
          e2ee: _encryptedClaimEnvelope!,
          attachments: _encryptedClaimAttachments,
          mentionUsers: _encryptedClaimMentions,
        );
        if (mounted) Navigator.pop(context, thread);
        return;
      }
      if (!await confirmPublicPosting(context, controller, forum) ||
          !mounted ||
          !_authorized) {
        return;
      }
      final uploaded = <EntityRef>[];
      for (final attachment in _attachments) {
        if (!_authorized) return;
        setState(() => _uploading = attachment);
        uploaded.add(await controller.repository.uploadAttachmentFile(
          channel: forum.ref,
          filename: attachment.name,
          contentType: attachment.contentType,
          file: attachment.file,
        ));
        if (!mounted) return;
        setState(() => _uploading = null);
      }
      final current = _channel;
      if (current == null ||
          !canCreateForumPostNow(
            current,
            hasAttachments: _attachments.isNotEmpty,
          )) {
        return;
      }
      final created = await postWithPublicConfirmation(
        context,
        controller,
        current,
        () => controller.createThread(
          parent: current,
          name: title,
          content: message,
          appliedTagIds: sortedTags,
          attachments: uploaded,
        ),
      );
      if (created != null && mounted) Navigator.pop(context, created);
    } on Object catch (error) {
      if (mounted) {
        setState(() => _error = userFacingError(error,
            summary: L10n.of(context).ui_could_not_create_the_post_6cc87148));
      }
    } finally {
      if (mounted) {
        setState(() {
          _busy = false;
          _uploading = null;
        });
      }
    }
  }

  @override
  Widget build(BuildContext context) {
    ref.watch(mobileControllerProvider.select((state) => state.guilds));
    final channel = _channel;
    if (channel == null || !canCreateForumPost(channel)) {
      return Center(
        child: Padding(
          padding: EdgeInsets.all(24),
          child: Text(L10n.of(context)
              .ui_forum_permissions_changed_close_and_try_again_9d41f8e2),
        ),
      );
    }
    final canManage = canManageThreads(channel);
    final guidelines = channel.topic?.trim();
    final canAttach = channel.allows(Permission.attachFiles);
    return PopScope(
      canPop: !_busy && _encryptedReservation == null,
      child: Padding(
        padding: EdgeInsets.fromLTRB(
          16,
          10,
          16,
          MediaQuery.viewInsetsOf(context).bottom + 16,
        ),
        child: SingleChildScrollView(
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            mainAxisSize: MainAxisSize.min,
            children: [
              Row(
                children: [
                  ActionButton(
                    kind: ActionButtonKind.icon,
                    tooltip: L10n.of(context).ui_close_cd86acc3,
                    onPressed: _busy || _encryptedReservation != null
                        ? null
                        : () => Navigator.pop(context),
                    icon: Icon(Icons.close_rounded),
                  ),
                  Expanded(
                    child: Text(L10n.of(context).ui_new_post_962e3f25,
                        style: TextStyle(
                            fontSize: 19, fontWeight: FontWeight.w800)),
                  ),
                  ValueListenableBuilder<TextEditingValue>(
                    valueListenable: _title,
                    builder: (context, _, __) =>
                        ValueListenableBuilder<TextEditingValue>(
                      valueListenable: _message,
                      builder: (context, _, __) => ActionButton(
                        onPressed: _busy ||
                                _pasting ||
                                !canSubmitForumPost(
                                  title: _title.text,
                                  content: _message.text,
                                  attachmentCount: _attachments.length,
                                  requiresTag: _requiresTag,
                                  selectedTagCount: _selectedTags.length,
                                )
                            ? null
                            : _post,
                        child: _busy
                            ? SizedBox.square(
                                dimension: 16,
                                child:
                                    CircularProgressIndicator(strokeWidth: 2),
                              )
                            : Text(L10n.of(context).ui_post_f0c79167),
                      ),
                    ),
                  ),
                ],
              ),
              if (guidelines?.isNotEmpty == true) ...[
                SizedBox(height: 12),
                Container(
                  padding: EdgeInsets.all(14),
                  decoration: BoxDecoration(
                    color: context.kaede.panel,
                    borderRadius: BorderRadius.circular(KaedeRadius.medium),
                    border: Border.all(color: context.kaede.border),
                  ),
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Row(
                        children: [
                          Icon(Icons.fact_check_outlined, size: 18),
                          SizedBox(width: 8),
                          Text(L10n.of(context).ui_post_guidelines_8554f4d6,
                              style: TextStyle(fontWeight: FontWeight.w800)),
                        ],
                      ),
                      SizedBox(height: 8),
                      Text(guidelines!,
                          style: TextStyle(color: context.kaede.textSoft)),
                    ],
                  ),
                ),
              ],
              SizedBox(height: 14),
              PublicForumNotice(
                channel: channel,
                padding: const EdgeInsets.only(bottom: 12),
              ),
              TextField(
                key: ValueKey('forum-post-title'),
                controller: _title,
                autofocus: true,
                maxLength: 100,
                decoration: InputDecoration(
                  hintText: L10n.of(context).ui_title_24d471a9,
                  counterText: '',
                ),
              ),
              SizedBox(height: 10),
              TextField(
                key: ValueKey('forum-post-message'),
                controller: _message,
                contextMenuBuilder: (context, field) => composerContextMenu(
                  context,
                  field,
                  onPasteImage:
                      !_pasting && _canAddAttachment ? _pasteImage : null,
                ),
                minLines: 5,
                maxLines: 12,
                maxLength: 2000,
                decoration: InputDecoration(
                  hintText: L10n.of(context).ui_enter_a_message_eb2817db,
                  counterText: '',
                ),
              ),
              if (channel.availableTags.isNotEmpty) ...[
                SizedBox(height: 14),
                Text(
                    _requiresTag
                        ? L10n.of(context).ui_tags_required_31ed3784
                        : L10n.of(context).ui_tags_76bda0c0,
                    style: TextStyle(fontWeight: FontWeight.w700)),
                SizedBox(height: 8),
                Wrap(
                  spacing: 7,
                  runSpacing: 7,
                  children: [
                    for (final tag in channel.availableTags)
                      FilterChip(
                        label: ForumTagLabel(
                          tag: tag,
                          originDomain: channel.ref.domain,
                        ),
                        selected: _selectedTags.contains(tag.id),
                        onSelected: tag.moderated && !canManage
                            ? null
                            : (_) {
                                setState(() {
                                  if (!_selectedTags.remove(tag.id) &&
                                      _selectedTags.length < 5) {
                                    _selectedTags.add(tag.id);
                                  }
                                });
                              },
                      ),
                  ],
                ),
              ],
              if (_attachments.isNotEmpty) ...[
                SizedBox(height: 14),
                for (final attachment in _attachments)
                  ListTile(
                    dense: true,
                    contentPadding: EdgeInsets.zero,
                    leading: _uploading == attachment
                        ? SizedBox.square(
                            dimension: 22,
                            child: CircularProgressIndicator(
                              strokeWidth: 2,
                              semanticsLabel: attachment.name,
                            ),
                          )
                        : Icon(Icons.insert_drive_file_outlined),
                    title: Text(attachment.name),
                    subtitle: _busy
                        ? null
                        : Text(isAttachmentSpoiler(attachment.name)
                            ? L10n.of(context).ui_spoiler_tap_to_edit_ca812f16
                            : L10n.of(context)
                                .ui_tap_to_edit_attachment_240315ca),
                    onTap: _busy
                        ? null
                        : () async {
                            final spoiler = await showAttachmentSpoilerEditor(
                                context,
                                file: attachment.file,
                                filename: attachment.name,
                                contentType: attachment.contentType);
                            if (mounted &&
                                !_busy &&
                                spoiler != null &&
                                _attachments.contains(attachment)) {
                              setState(() => attachment.name =
                                  spoilerFilename(attachment.name, spoiler));
                            }
                          },
                    trailing: ActionButton(
                      kind: ActionButtonKind.icon,
                      tooltip: L10n.of(context).ui_remove_attachment_2d603512,
                      onPressed: _busy
                          ? null
                          : () {
                              setState(() => _attachments.remove(attachment));
                              unawaited(attachment.deleteIfTemporary());
                            },
                      icon: Icon(Icons.close_rounded),
                    ),
                  ),
              ],
              if (canAttach) ...[
                SizedBox(height: 10),
                ActionButton(
                  kind: ActionButtonKind.outlined,
                  onPressed: _pasting || !_canAddAttachment ? null : _pickFiles,
                  icon: Icon(Icons.add_photo_alternate_outlined),
                  label: Text(L10n.of(context).ui_add_files_dd45c7bb),
                ),
              ],
              if (_error case final error?) ...[
                SizedBox(height: 12),
                Text(error, style: TextStyle(color: context.kaede.danger)),
              ],
            ],
          ),
        ),
      ),
    );
  }
}

final class _ForumAttachment {
  _ForumAttachment({
    required this.name,
    required this.file,
    required this.contentType,
    this.temporary = false,
  });

  String name;
  final File file;
  final String contentType;
  final bool temporary;

  Future<void> deleteIfTemporary() async {
    if (temporary && await file.exists()) await file.delete();
  }
}

String _contentType(String filename) {
  final extension = filename.toLowerCase().split('.').lastOrNull;
  return attachmentMediaType(filename) ??
      switch (extension) {
        'pdf' => 'application/pdf',
        'txt' || 'md' => 'text/plain',
        _ => 'application/octet-stream',
      };
}
