import 'dart:async';
import 'dart:math' as math;
import 'package:cached_network_image/cached_network_image.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:go_router/go_router.dart';
import 'package:kaede_mobile/src/api/media_urls.dart';
import 'package:kaede_mobile/src/app/mobile_controller.dart';
import 'package:kaede_mobile/src/core/errors.dart';
import 'package:kaede_mobile/src/core/refs.dart';
import 'package:kaede_mobile/src/domain/application_directory.dart';
import 'package:kaede_mobile/src/domain/models.dart';
import 'package:kaede_mobile/src/features/settings/settings_screen.dart';
import 'package:kaede_mobile/src/features/shared/action_feedback.dart';
import 'package:kaede_mobile/src/features/shared/developer_mode.dart';
import 'package:kaede_mobile/src/features/shared/profile_editor.dart';
import 'package:kaede_mobile/src/features/shared/settings_ui.dart';
import 'package:kaede_mobile/src/l10n/language_controller.dart';
import 'package:kaede_mobile/src/theme/kaede_theme.dart';
import 'package:url_launcher/url_launcher.dart';

/// Wording shared by the member list, profile sheets and the account bar.
String presenceLabel(PresenceStatus status) => switch (status) {
      PresenceStatus.online => 'Online',
      PresenceStatus.idle => 'Idle',
      PresenceStatus.dnd => 'Do not disturb',
      PresenceStatus.invisible => 'Invisible',
      PresenceStatus.offline => 'Offline',
    };

Color presenceColor(BuildContext context, PresenceStatus status) =>
    switch (status) {
      PresenceStatus.online => context.kaede.mint,
      PresenceStatus.idle => context.kaede.warning,
      PresenceStatus.dnd => context.kaede.danger,
      PresenceStatus.invisible || PresenceStatus.offline => context.kaede.muted,
    };

bool userProfileSupportsFriendshipActions(KaedeUser user) =>
    !user.isApplication && !user.isSystem;

IconData presenceIcon(PresenceStatus status) => switch (status) {
      PresenceStatus.online => Icons.circle,
      PresenceStatus.idle => Icons.nightlight_round,
      PresenceStatus.dnd => Icons.do_not_disturb_on_rounded,
      PresenceStatus.invisible => Icons.radio_button_unchecked_rounded,
      PresenceStatus.offline => Icons.circle_outlined,
    };

/// Trusted application-account marker. It is rendered only from the server's
/// account discriminator; display names, nicknames, and webhook labels cannot
/// opt into it.
final class ApplicationTag extends StatelessWidget {
  const ApplicationTag({super.key, this.compact = false, this.system = false});

  final bool compact;
  final bool system;

  @override
  Widget build(BuildContext context) => Semantics(
        label: system
            ? 'Official account of this instance'
            : L10n.of(context).ui_application_account_c4c86f4a,
        child: ExcludeSemantics(
          child: Container(
            padding: EdgeInsets.symmetric(
              horizontal: compact ? 4 : 5,
              vertical: compact ? 1 : 2,
            ),
            decoration: BoxDecoration(
              color: context.kaede.purple,
              borderRadius: BorderRadius.circular(4),
            ),
            child: Text(
              system ? 'SYSTEM' : L10n.of(context).ui_app_61a6c98c,
              style: TextStyle(
                color: context.kaede.onPurple,
                fontSize: compact ? 8 : 9,
                height: 1,
                fontWeight: FontWeight.w800,
                letterSpacing: .3,
              ),
            ),
          ),
        ),
      );
}

/// Round avatar with an optional presence dot punched out of its edge, the way
/// the web client renders it.
final class UserAvatar extends StatelessWidget {
  const UserAvatar({
    super.key,
    required this.user,
    this.radius = 22,
    this.presence,
    this.ringColor,
    this.alwaysAnimate = false,
  });

  final KaedeUser user;
  final double radius;

  /// When set, a status dot is drawn over the bottom-right of the avatar.
  final PresenceStatus? presence;

  /// Colour behind the presence dot, normally the surface the avatar sits on.
  final Color? ringColor;

  /// Plays animated avatars even when the user keeps list avatars static.
  final bool alwaysAnimate;

  @override
  Widget build(BuildContext context) {
    final url = publicAssetUri(
      user.ref.domain,
      user.avatarHash,
      variant: 'thumbnail_128',
    );
    final initials = Center(
      child: Text(
        user.name.characters.firstOrNull?.toUpperCase() ?? '?',
        style: TextStyle(
          fontSize: radius * .8,
          fontWeight: FontWeight.w700,
          color: context.kaede.textSoft,
          height: 1,
        ),
      ),
    );
    Widget buildAvatar(bool animate) => ClipOval(
          child: ColoredBox(
            color: context.kaede.raised,
            child: SizedBox.square(
              dimension: radius * 2,
              child: url == null
                  ? initials
                  : animate
                      ? CachedNetworkImage(
                          imageUrl: '$url',
                          fit: BoxFit.cover,
                          placeholder: (_, __) => initials,
                          errorWidget: (_, __, ___) => initials,
                        )
                      : _StaticFirstFrameImage(
                          imageUrl: '$url',
                          fit: BoxFit.cover,
                          fallback: initials,
                        ),
            ),
          ),
        );
    final avatar = url == null || alwaysAnimate
        ? buildAvatar(alwaysAnimate)
        : _withMobilePreference(
            context,
            (state) => state.alwaysPlayAnimatedAvatars,
            (_, alwaysPlay) => buildAvatar(alwaysPlay),
          );
    final status = presence;
    if (status == null) return avatar;
    final dot = (radius * .62).clamp(9.0, 15.0);
    return SizedBox.square(
      dimension: radius * 2,
      child: Stack(
        children: [
          Positioned.fill(child: avatar),
          Positioned(
            right: -1,
            bottom: -1,
            child: PresenceDot(
              status: status,
              size: dot,
              ringColor: ringColor ?? context.kaede.sidebar,
            ),
          ),
        ],
      ),
    );
  }
}

/// Standalone presence dot, also used next to names outside avatars.
final class PresenceDot extends StatelessWidget {
  const PresenceDot({
    super.key,
    required this.status,
    this.size = 12,
    this.ringColor,
  });

  final PresenceStatus status;
  final double size;
  final Color? ringColor;

  @override
  Widget build(BuildContext context) {
    final idle = status == PresenceStatus.idle;
    final hollow =
        status == PresenceStatus.offline || status == PresenceStatus.invisible;
    return Container(
      width: size,
      height: size,
      decoration: BoxDecoration(
        color: ringColor ?? context.kaede.sidebar,
        shape: BoxShape.circle,
      ),
      child: Center(
        child: Container(
          width: size - 4,
          height: size - 4,
          decoration: BoxDecoration(
            color: hollow ? Colors.transparent : presenceColor(context, status),
            shape: BoxShape.circle,
            border: hollow
                ? Border.all(color: context.kaede.muted, width: 1.6)
                : null,
          ),
          child: idle
              ? Center(
                  child: Container(
                    width: (size - 4) * .55,
                    height: (size - 4) * .55,
                    decoration: BoxDecoration(
                      color: ringColor ?? context.kaede.sidebar,
                      shape: BoxShape.circle,
                    ),
                  ),
                )
              : null,
        ),
      ),
    );
  }
}

final class GuildIcon extends StatelessWidget {
  const GuildIcon({
    super.key,
    required this.guild,
    this.size = 54,
    this.borderRadius,
    this.alwaysAnimate = false,
  });

  final KaedeGuild guild;
  final double size;
  final double? borderRadius;
  final bool alwaysAnimate;

  @override
  Widget build(BuildContext context) {
    final url = publicAssetUri(
      guild.ref.domain,
      guild.iconHash,
      variant: 'thumbnail_128',
    );
    final initials = guildInitials(guild.name);
    final label = Center(
      child: Text(
        initials,
        style: TextStyle(
          fontWeight: FontWeight.w700,
          fontSize: size * .34,
          color: context.kaede.textSoft,
          letterSpacing: -.3,
        ),
      ),
    );
    Widget buildIcon(bool animate) => ClipRRect(
          borderRadius: BorderRadius.circular(borderRadius ?? size * .3),
          child: ColoredBox(
            color: context.kaede.raised,
            child: SizedBox.square(
              dimension: size,
              child: url == null
                  ? label
                  : animate
                      ? CachedNetworkImage(
                          imageUrl: '$url',
                          fit: BoxFit.cover,
                          placeholder: (_, __) => label,
                          errorWidget: (_, __, ___) => label,
                        )
                      : _StaticFirstFrameImage(
                          imageUrl: '$url',
                          fit: BoxFit.cover,
                          fallback: label,
                        ),
            ),
          ),
        );
    if (url == null || alwaysAnimate) {
      return buildIcon(alwaysAnimate);
    }
    return _withMobilePreference(
      context,
      (state) => state.alwaysPlayAnimatedGuildIcons,
      (_, alwaysPlay) => buildIcon(alwaysPlay),
    );
  }
}

/// Conversation artwork shared by forwarding and command destination pickers.
final class ConversationAvatar extends StatelessWidget {
  const ConversationAvatar({
    super.key,
    required this.channel,
    this.guild,
    this.size = 40,
  });

  final KaedeChannel channel;
  final KaedeGuild? guild;
  final double size;

  @override
  Widget build(BuildContext context) {
    final isDm = channel.guildRef == null;
    final group = channel.type == ChannelType.groupDm ||
        channel.conversationType == 'group';
    final recipients = channel.recipients;
    final badge = isDm
        ? (group ? Icons.group_rounded : Icons.chat_bubble_outline_rounded)
        : channel.isThread
            ? Icons.forum_outlined
            : channel.type == ChannelType.voice ||
                    channel.type == ChannelType.stage
                ? Icons.volume_up_rounded
                : Icons.tag_rounded;
    final fallback = CircleAvatar(
      radius: size / 2,
      backgroundColor: context.kaede.raised,
      child: Icon(
          isDm
              ? (group ? Icons.group_rounded : Icons.person_rounded)
              : Icons.dns_rounded,
          size: size * .55),
    );
    return ExcludeSemantics(
      child: SizedBox.square(
        dimension: size + 4,
        child: Stack(
          children: [
            if (!isDm && guild != null)
              GuildIcon(guild: guild!, size: size, borderRadius: size / 2)
            else if (isDm && group && recipients.length >= 2) ...[
              Positioned(
                  left: 0,
                  top: 0,
                  child: UserAvatar(user: recipients[0], radius: size * .35)),
              Positioned(
                  right: 2,
                  bottom: 2,
                  child: UserAvatar(user: recipients[1], radius: size * .35)),
            ] else if (isDm && recipients.isNotEmpty)
              UserAvatar(user: recipients.first, radius: size / 2)
            else
              fallback,
            Positioned(
              right: 0,
              bottom: 0,
              child: Container(
                padding: const EdgeInsets.all(2),
                decoration: BoxDecoration(
                  color: context.kaede.panel,
                  shape: BoxShape.circle,
                ),
                child:
                    Icon(badge, size: size * .4, color: context.kaede.textSoft),
              ),
            ),
          ],
        ),
      ),
    );
  }
}

/// Up to two letters: initials for multi-word names, otherwise the first two
/// characters, so rail icons stay legible at 48px.
String guildInitials(String name) {
  final words = name
      .trim()
      .split(RegExp(r'[\s_-]+'))
      .where((word) => word.isNotEmpty)
      .toList();
  if (words.isEmpty) return '?';
  if (words.length == 1) {
    return words.first.characters.take(2).toString().toUpperCase();
  }
  return (words.first.characters.first + words[1].characters.first)
      .toUpperCase();
}

extension _FirstCharacter on Characters {
  String? get firstOrNull => isEmpty ? null : first;
}

/// The one profile sheet in the app. Callers add whatever actions make sense
/// for where the profile was opened from.
Future<void> showUserProfile(
  BuildContext context,
  KaedeUser user,
  PresenceStatus presence, {
  List<Widget> actions = const <Widget>[],
  bool offerMessage = false,
  VoidCallback? onOpenChat,
  String? memberOf,
  Widget? guildMemberSection,
  EntityRef? guildRef,
  DateTime? joinedAt,
}) {
  final container = ProviderScope.containerOf(context);
  final controller = container.read(mobileControllerProvider.notifier);
  final profile = user.profileResolved &&
          container.read(mobileControllerProvider).user?.ref != user.ref
      ? controller.repository.lookupUser(user.handle).then((resolved) {
          if (resolved.ref != user.ref) return user;
          return resolved;
        })
      : null;
  return showModalBottomSheet<void>(
    context: context,
    isScrollControlled: true,
    useSafeArea: true,
    builder: (sheetContext) => Consumer(
      builder: (context, ref, child) {
        final state = ref.watch(mobileControllerProvider);
        DateTime? guildJoinedAt = joinedAt;
        for (final member
            in state.guildMembers[guildRef] ?? const <GuildMember>[]) {
          if (member.user.ref == user.ref) {
            guildJoinedAt = member.joinedAt ?? guildJoinedAt;
          }
        }
        return UserProfileSheet(
          user: state.user?.ref == user.ref
              ? state.user!
              : state.userProfiles[user.ref] ?? user,
          profile: state.user?.ref == user.ref ? null : profile,
          presence: state.presenceByUser[user.ref] ?? presence,
          actions: actions,
          viewer: state.user?.ref,
          offerMessage: offerMessage || onOpenChat != null,
          onOpenChat: onOpenChat,
          memberOf: memberOf,
          guildMemberSection: guildMemberSection,
          joinedAt: guildJoinedAt,
          friendsSince: guildRef == null &&
                  memberOf == null &&
                  user.ref != state.user?.ref
              ? friendshipStartedAt(user, state.relationships)
              : null,
        );
      },
    ),
  );
}

Future<void> copyProfileUsername(BuildContext context, KaedeUser user) async {
  final handle = user.handle;
  await Clipboard.setData(ClipboardData(
    text: handle.startsWith('@') ? handle : '@$handle',
  ));
  if (context.mounted) {
    showActionFeedback(context, L10n.of(context).profile_username_copied);
  }
}

final class UserProfileSheet extends StatefulWidget {
  const UserProfileSheet({
    super.key,
    required this.user,
    required this.presence,
    this.profile,
    this.actions = const <Widget>[],
    this.viewer,
    this.offerMessage = false,
    this.onOpenChat,
    this.memberOf,
    this.guildMemberSection,
    this.joinedAt,
    this.friendsSince,
    this.applicationLookup,
    this.onAddApplication,
  });

  final KaedeUser user;
  final Future<KaedeUser>? profile;
  final PresenceStatus presence;
  final List<Widget> actions;
  final EntityRef? viewer;
  final bool offerMessage;
  final VoidCallback? onOpenChat;
  final String? memberOf;
  final Widget? guildMemberSection;
  final DateTime? joinedAt;
  final DateTime? friendsSince;
  final Future<MobileBotProfileApplication?> Function(EntityRef bot)?
      applicationLookup;
  final ValueChanged<MobileBotProfileApplication>? onAddApplication;

  @override
  State<UserProfileSheet> createState() => _UserProfileSheetState();
}

final class _UserProfileSheetState extends State<UserProfileSheet> {
  MobileBotProfileApplication? _application;

  @override
  void initState() {
    super.initState();
    if (widget.user.isApplication) {
      WidgetsBinding.instance.addPostFrameCallback(
        (_) => unawaited(_loadApplication()),
      );
    }
  }

  Future<void> _loadApplication() async {
    try {
      final application =
          await (widget.applicationLookup?.call(widget.user.ref) ??
              ProviderScope.containerOf(context)
                  .read(mobileControllerProvider.notifier)
                  .repository
                  .botProfileApplication(widget.user.ref));
      if (mounted && widget.user.isApplication) {
        setState(() => _application = application);
      }
    } on Object {
      // Bot profiles remain fully usable when Add App discovery is unavailable.
    }
  }

  Future<void> _viewApplication(MobileBotProfileApplication application) async {
    final home = ProviderScope.containerOf(context)
        .read(mobileControllerProvider.notifier)
        .api
        .tokens
        ?.instance;
    if (home == null || !application.directoryListed) return;
    final uri = Uri.https(
        home.value, '/application-directory/${application.application.wire}');
    if (!await launchUrl(uri, mode: LaunchMode.externalApplication) &&
        mounted) {
      showActionFeedback(
          context, L10n.of(context).ui_app_details_are_unavailable_b97be5ac,
          error: true);
    }
  }

  void _addApplication(MobileBotProfileApplication application) {
    if (widget.onAddApplication case final callback?) {
      callback(application);
      return;
    }
    try {
      final controller = ProviderScope.containerOf(context)
          .read(mobileControllerProvider.notifier);
      final home = controller.api.tokens?.instance;
      if (home == null) return;
      final router = GoRouter.of(context);
      Navigator.pop(context);
      unawaited(
        router.push<void>(mobileBotApplicationInstallPath(application, home)),
      );
    } on StateError {
      // Standalone profile previews may not have an authenticated app router.
    }
  }

  @override
  Widget build(BuildContext context) => FutureBuilder<KaedeUser>(
        future: widget.profile,
        builder: (context, snapshot) => _buildProfile(
          context,
          snapshot.data ?? widget.user,
          loading: snapshot.connectionState == ConnectionState.waiting,
          failed: snapshot.hasError,
        ),
      );

  Widget _buildProfile(BuildContext context, KaedeUser user,
      {required bool loading, required bool failed}) {
    final hasContactRelationship = widget.viewer != null &&
        widget.viewer != user.ref &&
        user.profileResolved &&
        !user.isSystem;
    if (hasContactRelationship) {
      return _ProfileRelationshipScope(
        key: ValueKey('${widget.viewer}:${user.ref.wire}'),
        viewer: widget.viewer!,
        user: user,
        onOpenChat: widget.onOpenChat,
        builder: (context, relationship) => _buildProfileLayout(
          context,
          user,
          loading: loading,
          failed: failed,
          relationship: relationship,
        ),
      );
    }
    return _buildProfileLayout(
      context,
      user,
      loading: loading,
      failed: failed,
    );
  }

  void _openEditProfile(BuildContext context) {
    final navigator = Navigator.of(context);
    navigator.pop();
    navigator.push(MaterialPageRoute<void>(
      builder: (context) => Scaffold(
        appBar: AppBar(title: Text(L10n.of(context).profile_edit)),
        body: const SafeArea(child: SettingsScreen()),
      ),
    ));
  }

  Widget _buildProfileLayout(
    BuildContext context,
    KaedeUser user, {
    required bool loading,
    required bool failed,
    _ProfileRelationshipData? relationship,
  }) {
    final self = widget.viewer != null && widget.viewer == user.ref;
    final allowBioImages = !loading &&
        !failed &&
        user.profileResolved &&
        (relationship == null ||
            (relationship.ready &&
                !const {'pending_in', 'pending_out', 'blocked'}
                    .contains(relationship.type)));
    final presence = widget.presence;
    final memberOf = widget.memberOf;
    final createdAt = user.createdAt;
    final membershipDate = widget.joinedAt ?? widget.friendsSince;
    final friendsSince = widget.friendsSince;
    final friendshipDays = friendsSince == null
        ? 0
        : math.max(0, DateTime.now().difference(friendsSince).inDays);
    final l10n = L10n.of(context);
    Widget dateEntry(String label, DateTime date, {String? duration}) => Column(
          mainAxisSize: MainAxisSize.min,
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Text(label,
                style: TextStyle(color: context.kaede.muted, fontSize: 12)),
            const SizedBox(height: 4),
            Text(MaterialLocalizations.of(context)
                .formatShortDate(date.toLocal())),
            if (duration != null) ...[
              const SizedBox(height: 4),
              Text(duration,
                  style: TextStyle(color: context.kaede.muted, fontSize: 12)),
            ],
          ],
        );
    final actions = <Widget>[
      if (_application case final application?) ...[
        ActionButton(
          key: const ValueKey('bot-profile-add-app'),
          onPressed: () => _addApplication(application),
          icon: const Icon(Icons.add_rounded),
          label: Text(
              application.installTemplate.installTypes.contains('guild_install')
                  ? l10n.ui_add_bot_to_a_guild_f3f28629
                  : l10n.ui_add_app_57813d5f),
        ),
        if (application.directoryListed)
          ActionButton(
            kind: ActionButtonKind.outlined,
            onPressed: () => _viewApplication(application),
            icon: const Icon(Icons.open_in_new_rounded),
            label: Text(l10n.ui_view_app_profile_d6423864),
          ),
      ],
      ...widget.actions,
      if (self)
        ActionButton(
          icon: const Icon(Icons.edit_outlined),
          label: Text(l10n.profile_edit),
          onPressed: () => _openEditProfile(context),
        )
      else if (relationship != null &&
          relationship.ready &&
          relationship.type == 'blocked')
        ActionButton(
          kind: ActionButtonKind.outlined,
          icon: const Icon(Icons.lock_open_rounded),
          label: Text(l10n.ui_unblock_987c7d5f),
          onPressed: relationship.busy ? null : relationship.toggleBlock,
        )
      else if (relationship != null &&
          relationship.ready &&
          widget.offerMessage)
        ActionButton(
          kind: ActionButtonKind.filled,
          icon: const Icon(Icons.chat_bubble_outline_rounded),
          label: Text(l10n.ui_message_ae0ed984),
          onPressed: relationship.busy ? null : relationship.openMessage,
        ),
    ];
    final banner = publicAssetUri(
      user.ref.domain,
      user.bannerHash,
      variant: 'thumbnail_1024',
    );
    Widget sheetContent(ScrollController scrollController, double height) {
      return Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          Expanded(
            child: ListView(
              controller: scrollController,
              padding: EdgeInsets.zero,
              children: [
                if (loading) const LinearProgressIndicator(),
                if (failed)
                  Padding(
                    padding: const EdgeInsets.all(16),
                    child: Text(L10n.of(context).profile_load_failed),
                  ),
                SizedBox(
                  height: 124,
                  child: Stack(
                    fit: StackFit.expand,
                    children: [
                      if (banner == null)
                        DecoratedBox(
                          decoration: BoxDecoration(
                            gradient: LinearGradient(
                              begin: Alignment.topLeft,
                              end: Alignment.bottomRight,
                              colors: [
                                context.kaede.coralSoft,
                                context.kaede.purpleSoft,
                              ],
                            ),
                          ),
                        )
                      else
                        CachedNetworkImage(
                          imageUrl: '$banner',
                          fit: BoxFit.cover,
                          errorWidget: (_, __, ___) => ColoredBox(
                            color: context.kaede.coralSoft,
                          ),
                        ),
                      Positioned(
                        top: 4,
                        left: 4,
                        child: IconButton(
                          tooltip: l10n.ui_close_cd86acc3,
                          padding: EdgeInsets.zero,
                          onPressed: () => Navigator.pop(context),
                          icon: const _ProfileBannerCircle(
                            icon: Icons.close_rounded,
                          ),
                        ),
                      ),
                      Positioned(
                        top: 4,
                        right: 4,
                        child: Row(
                          mainAxisSize: MainAxisSize.min,
                          children: [
                            if (relationship != null &&
                                relationship.type != 'blocked' &&
                                userProfileSupportsFriendshipActions(user))
                              _ProfileBannerFriendButton(
                                relationship: relationship,
                              ),
                            _ProfileBannerMoreButton(
                              user: user,
                              isSelf: self,
                              relationship: relationship,
                              onEditProfile: () => _openEditProfile(context),
                              onCopyUsername: () =>
                                  unawaited(copyProfileUsername(context, user)),
                              onCopyUserId: () => unawaited(copyDeveloperId(
                                context,
                                value: user.ref.wire,
                                label: l10n.ui_user_e0a63e12,
                              )),
                            ),
                          ],
                        ),
                      ),
                    ],
                  ),
                ),
                Padding(
                  padding: EdgeInsets.fromLTRB(20, 0, 20, 0),
                  child: Transform.translate(
                    offset: Offset(0, -34),
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Row(
                            crossAxisAlignment: CrossAxisAlignment.start,
                            children: [
                              Container(
                                padding: EdgeInsets.all(4),
                                decoration: BoxDecoration(
                                  color: context.kaede.panel,
                                  shape: BoxShape.circle,
                                ),
                                child: UserAvatar(
                                  user: user,
                                  radius: 36,
                                  presence: presence,
                                  ringColor: context.kaede.panel,
                                  alwaysAnimate: true,
                                ),
                              ),
                              const SizedBox(width: 14),
                              Flexible(
                                  child: Padding(
                                      padding: const EdgeInsets.only(top: 28),
                                      child: ProfileStatusBubble(
                                          user: user,
                                          presence: presence,
                                          editable: self))),
                            ]),
                        SizedBox(height: 10),
                        Row(
                          children: [
                            Flexible(
                              child: Text(
                                user.name,
                                maxLines: 1,
                                overflow: TextOverflow.ellipsis,
                                style:
                                    Theme.of(context).textTheme.headlineSmall,
                              ),
                            ),
                            if (self)
                              IconButton(
                                  tooltip: l10n.ui_display_name_698fa38c,
                                  icon:
                                      const Icon(Icons.edit_outlined, size: 19),
                                  onPressed: () => editProfileField(
                                      context, user, ProfileField.name)),
                            if (user.isApplication || user.isSystem) ...[
                              const SizedBox(width: 7),
                              ApplicationTag(system: user.isSystem),
                            ],
                          ],
                        ),
                        SizedBox(height: 2),
                        Text(
                          user.profileResolved
                              ? user.handle
                              : L10n.of(context)
                                  .ui_profile_unavailable_refreshes_automatically_9ef31289,
                          style: TextStyle(
                            color: context.kaede.muted,
                            fontSize: 13,
                          ),
                        ),
                        SizedBox(height: 8),
                        Row(
                          children: [
                            PresenceDot(
                              status: presence,
                              size: 11,
                              ringColor: context.kaede.panel,
                            ),
                            SizedBox(width: 6),
                            Text(
                              presenceLabel(presence),
                              style: TextStyle(
                                color: context.kaede.textSoft,
                                fontSize: 12.5,
                                fontWeight: FontWeight.w600,
                              ),
                            ),
                            if (memberOf != null) ...[
                              SizedBox(width: 8),
                              Text('·',
                                  style: TextStyle(color: context.kaede.muted)),
                              SizedBox(width: 8),
                              Expanded(
                                child: Text(
                                  memberOf,
                                  maxLines: 1,
                                  overflow: TextOverflow.ellipsis,
                                  style: TextStyle(
                                    color: context.kaede.muted,
                                    fontSize: 12.5,
                                  ),
                                ),
                              ),
                            ],
                          ],
                        ),
                        if (self || user.bio?.trim().isNotEmpty == true) ...[
                          const SizedBox(height: 12),
                          Row(
                              crossAxisAlignment: CrossAxisAlignment.start,
                              children: [
                                Expanded(
                                    child: Padding(
                                        padding: const EdgeInsets.symmetric(
                                            vertical: 10),
                                        child: BioText(
                                            user.bio?.trim().isNotEmpty == true
                                                ? user.bio!.trim()
                                                : 'Add bio',
                                            viewerHome: allowBioImages
                                                ? widget.viewer?.domain
                                                : null))),
                                if (self)
                                  IconButton(
                                      tooltip: l10n.ui_about_me_974d6f90,
                                      icon: const Icon(Icons.edit_outlined,
                                          size: 18),
                                      onPressed: () => editProfileField(
                                          context, user, ProfileField.bio)),
                              ]),
                        ],
                        if (relationship != null) ...[
                          if (!relationship.ready &&
                              relationship.error == null) ...[
                            const SizedBox(height: 10),
                            Text(l10n.profile_loading_relationship),
                          ] else if (relationship.error
                              case final loadError?) ...[
                            const SizedBox(height: 10),
                            _ProfileCard(
                              child: Column(
                                mainAxisSize: MainAxisSize.min,
                                crossAxisAlignment: CrossAxisAlignment.stretch,
                                children: [
                                  Text(
                                    userFacingError(
                                      loadError,
                                      summary: l10n
                                          .ui_could_not_load_value0_786258fa(
                                        l10n.ui_friends_63cc7b7a,
                                      ),
                                    ),
                                  ),
                                  const SizedBox(height: 8),
                                  ActionButton(
                                    onPressed: relationship.retry,
                                    label: Text(l10n.ui_retry_8036af59),
                                  ),
                                ],
                              ),
                            ),
                          ] else if (relationship.type == 'pending_in' &&
                              userProfileSupportsFriendshipActions(user)) ...[
                            const SizedBox(height: 10),
                            _ProfileCard(
                              child: Column(
                                mainAxisSize: MainAxisSize.min,
                                crossAxisAlignment: CrossAxisAlignment.start,
                                children: [
                                  Text(l10n.profile_incoming_friend_request,
                                      style: Theme.of(context)
                                          .textTheme
                                          .labelLarge),
                                  const SizedBox(height: 8),
                                  Row(children: [
                                    Expanded(
                                      child: ActionButton(
                                        kind: ActionButtonKind.filled,
                                        style: FilledButton.styleFrom(
                                          padding: const EdgeInsets.symmetric(
                                              horizontal: 8),
                                        ),
                                        label: Text(l10n.ui_accept_50b26149),
                                        onPressed: relationship.busy
                                            ? null
                                            : relationship.acceptFriend,
                                      ),
                                    ),
                                    const SizedBox(width: 8),
                                    Expanded(
                                      child: ActionButton(
                                        kind: ActionButtonKind.outlined,
                                        style: OutlinedButton.styleFrom(
                                          padding: const EdgeInsets.symmetric(
                                              horizontal: 8),
                                        ),
                                        label: Text(l10n.ui_decline_58eaef39),
                                        onPressed: relationship.busy
                                            ? null
                                            : relationship.removeRelationship,
                                      ),
                                    ),
                                  ]),
                                ],
                              ),
                            ),
                          ],
                        ],
                        if (createdAt != null || membershipDate != null) ...[
                          const SizedBox(height: 10),
                          _ProfileCard(
                            label: l10n.profile_member_since,
                            child: Wrap(
                              spacing: 24,
                              runSpacing: 12,
                              children: [
                                if (createdAt != null)
                                  dateEntry(
                                      l10n.profile_account_created, createdAt),
                                if (membershipDate != null)
                                  dateEntry(
                                    widget.joinedAt != null
                                        ? l10n.profile_joined_guild
                                        : l10n.profile_friends_since,
                                    membershipDate,
                                    duration: widget.joinedAt == null &&
                                            friendsSince != null
                                        ? l10n.profile_friends_days(
                                            friendshipDays)
                                        : null,
                                  ),
                              ],
                            ),
                          ),
                        ],
                        if (widget.guildMemberSection case final section?)
                          section,
                        SizedBox(height: 16),
                      ],
                    ),
                  ),
                ),
              ],
            ),
          ),
          if (actions.isNotEmpty)
            ConstrainedBox(
              constraints: BoxConstraints(maxHeight: height * .55),
              child: SingleChildScrollView(
                child: SafeArea(
                  top: false,
                  child: DecoratedBox(
                    decoration: BoxDecoration(
                      border:
                          Border(top: BorderSide(color: context.kaede.border)),
                    ),
                    child: Padding(
                      padding: EdgeInsets.fromLTRB(16, 12, 16, 12),
                      child: Column(
                        crossAxisAlignment: CrossAxisAlignment.stretch,
                        children: [
                          for (var index = 0;
                              index < actions.length;
                              index++) ...[
                            if (index > 0) SizedBox(height: 8),
                            actions[index],
                          ],
                        ],
                      ),
                    ),
                  ),
                ),
              ),
            ),
        ],
      );
    }

    return DraggableScrollableSheet(
      initialChildSize: .68,
      minChildSize: .42,
      maxChildSize: .94,
      expand: false,
      builder: (context, scrollController) => LayoutBuilder(
        builder: (context, constraints) =>
            sheetContent(scrollController, constraints.maxHeight),
      ),
    );
  }
}

final class _ProfileRelationshipData {
  const _ProfileRelationshipData({
    required this.ready,
    required this.busy,
    required this.type,
    required this.error,
    required this.retry,
    required this.openMessage,
    required this.requestFriend,
    required this.acceptFriend,
    required this.removeRelationship,
    required this.toggleBlock,
  });

  final bool ready;
  final bool busy;
  final String? type;
  final Object? error;
  final VoidCallback retry;
  final VoidCallback openMessage;
  final VoidCallback requestFriend;
  final VoidCallback acceptFriend;
  final VoidCallback removeRelationship;
  final VoidCallback toggleBlock;
}

final class _ProfileRelationshipScope extends ConsumerStatefulWidget {
  const _ProfileRelationshipScope({
    super.key,
    required this.viewer,
    required this.user,
    required this.builder,
    this.onOpenChat,
  });

  final EntityRef viewer;
  final KaedeUser user;
  final VoidCallback? onOpenChat;
  final Widget Function(
    BuildContext context,
    _ProfileRelationshipData relationship,
  ) builder;

  @override
  ConsumerState<_ProfileRelationshipScope> createState() =>
      _ProfileRelationshipScopeState();
}

final class _ProfileRelationshipScopeState
    extends ConsumerState<_ProfileRelationshipScope> {
  bool _busy = false;
  late Future<void> _load;

  @override
  void initState() {
    super.initState();
    _load = ref.read(mobileControllerProvider.notifier).refreshRelationships();
  }

  void _retry() {
    setState(() {
      _load =
          ref.read(mobileControllerProvider.notifier).refreshRelationships();
    });
  }

  Future<void> _run(
    String? expectedType,
    Future<void> Function() action, {
    ({String message, String label})? confirmation,
  }) async {
    if (!mounted || _busy) return;
    setState(() => _busy = true);
    try {
      if (confirmation != null) {
        final confirmed = await showSettingsConfirmation(
          context,
          title: L10n.of(context).ui_confirm_a183c9ef,
          message: confirmation.message,
          actionLabel: confirmation.label,
        );
        if (!mounted || !confirmed) return;
      }
      // The account or relationship may have changed while the dialog was open.
      final state = ref.read(mobileControllerProvider);
      if (state.user?.ref != widget.viewer ||
          state.relationshipType(widget.user.ref) != expectedType) {
        return;
      }
      await action();
    } on Object catch (error) {
      if (mounted &&
          ref.read(mobileControllerProvider).user?.ref == widget.viewer) {
        showActionFeedback(context, userFacingError(error), error: true);
      }
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  Future<void> _message() async {
    final controller = ref.read(mobileControllerProvider.notifier);
    final account = ref.read(mobileControllerProvider).user?.ref;
    final dm = await controller.repository.openDm(widget.user.handle);
    if (!mounted || account != ref.read(mobileControllerProvider).user?.ref) {
      return;
    }
    await controller.refreshNavigation();
    if (!mounted || account != ref.read(mobileControllerProvider).user?.ref) {
      return;
    }
    await controller.selectDm(dm);
    if (mounted && ModalRoute.of(context)?.isCurrent == true) {
      Navigator.pop(context);
      widget.onOpenChat?.call();
    }
  }

  @override
  Widget build(BuildContext context) {
    final user = widget.user;
    final l10n = L10n.of(context);
    final type = ref.watch(
        mobileControllerProvider.select((s) => s.relationshipType(user.ref)));
    final controller = ref.read(mobileControllerProvider.notifier);
    return FutureBuilder<void>(
      future: _load,
      builder: (context, snapshot) {
        final ready = snapshot.connectionState == ConnectionState.done &&
            !snapshot.hasError;
        return widget.builder(
          context,
          _ProfileRelationshipData(
            ready: ready,
            busy: _busy,
            type: type,
            error: snapshot.connectionState == ConnectionState.done
                ? snapshot.error
                : null,
            retry: _retry,
            openMessage: () => unawaited(_run(type, _message)),
            requestFriend: () => unawaited(
              _run(null, () => controller.requestFriend(user.handle)),
            ),
            acceptFriend: () => unawaited(
              _run('pending_in', () => controller.acceptFriend(user.ref)),
            ),
            removeRelationship: () => unawaited(
              _run(
                type,
                () => controller.removeRelationship(user.ref),
                confirmation: type == 'friend'
                    ? (
                        message: l10n.profile_confirm_remove_friend(user.name),
                        label: l10n.ui_remove_friend_1b6055cb,
                      )
                    : null,
              ),
            ),
            toggleBlock: () => unawaited(
              _run(
                type,
                () => controller.setUserBlocked(user, type != 'blocked'),
                confirmation: type == 'blocked'
                    ? null
                    : (
                        message: l10n.profile_confirm_block(user.name),
                        label: l10n.profile_block,
                      ),
              ),
            ),
          ),
        );
      },
    );
  }
}

enum _ProfileFriendMenuAction { accept, decline, cancel, remove }

enum _ProfileMoreMenuAction {
  editProfile,
  block,
  unblock,
  copyUsername,
  copyUserId,
}

final class _ProfileBannerCircle extends StatelessWidget {
  const _ProfileBannerCircle({
    required this.icon,
    this.highlighted = false,
    this.enabled = true,
  });

  final IconData icon;
  final bool highlighted;
  final bool enabled;

  @override
  Widget build(BuildContext context) => Padding(
      padding: const EdgeInsets.all(6),
      child: Container(
        width: 34,
        height: 34,
        decoration: BoxDecoration(
          color: highlighted
              ? context.kaede.purple.withValues(alpha: 0.88)
              : Colors.black54,
          shape: BoxShape.circle,
          border: Border.all(
            color: Colors.white.withValues(alpha: highlighted ? 0.35 : 0.16),
          ),
        ),
        alignment: Alignment.center,
        child: Icon(
          icon,
          size: 18,
          color: Colors.white.withValues(alpha: enabled ? 1 : 0.5),
        ),
      ));
}

final class _ProfileBannerFriendButton extends StatelessWidget {
  const _ProfileBannerFriendButton({required this.relationship});

  final _ProfileRelationshipData relationship;

  @override
  Widget build(BuildContext context) {
    final l10n = L10n.of(context);
    final type = relationship.type;
    final interactive =
        relationship.ready && !relationship.busy && type != 'blocked';
    final icon = switch (type) {
      'friend' => Icons.how_to_reg_rounded,
      'pending_out' => Icons.schedule_rounded,
      _ => Icons.person_add_alt_1_rounded,
    };
    final tooltip = !relationship.ready
        ? (relationship.error == null
            ? l10n.profile_loading_relationship
            : l10n.profile_retry_relationship)
        : switch (type) {
            'friend' => l10n.ui_friends_63cc7b7a,
            'pending_out' => l10n.profile_request_sent,
            'pending_in' => l10n.profile_incoming_friend_request,
            _ => l10n.ui_add_friend_6a7bbb34,
          };

    if (!interactive) {
      return Tooltip(
        message: tooltip,
        child: _ProfileBannerCircle(icon: icon, enabled: false),
      );
    }

    if (type == null) {
      return Tooltip(
        message: tooltip,
        child: Material(
          color: Colors.transparent,
          shape: const CircleBorder(),
          child: InkWell(
            key: const ValueKey('profile-friend-button'),
            customBorder: const CircleBorder(),
            onTap: relationship.requestFriend,
            child: _ProfileBannerCircle(icon: icon),
          ),
        ),
      );
    }

    return PopupMenuButton<_ProfileFriendMenuAction>(
      key: const ValueKey('profile-friend-button'),
      tooltip: tooltip,
      position: PopupMenuPosition.under,
      onSelected: (action) {
        // A gateway event may have changed the relationship while the menu was open.
        final expected = switch (action) {
          _ProfileFriendMenuAction.accept ||
          _ProfileFriendMenuAction.decline =>
            'pending_in',
          _ProfileFriendMenuAction.cancel => 'pending_out',
          _ProfileFriendMenuAction.remove => 'friend',
        };
        if (expected != type) return;
        switch (action) {
          case _ProfileFriendMenuAction.accept:
            relationship.acceptFriend();
          case _ProfileFriendMenuAction.decline ||
                _ProfileFriendMenuAction.cancel ||
                _ProfileFriendMenuAction.remove:
            relationship.removeRelationship();
        }
      },
      itemBuilder: (context) => [
        if (type == 'friend')
          PopupMenuItem(
            value: _ProfileFriendMenuAction.remove,
            child: ListTile(
              contentPadding: EdgeInsets.zero,
              dense: true,
              leading: Icon(Icons.person_remove_alt_1_rounded,
                  color: context.kaede.danger),
              title: Text(l10n.ui_remove_friend_1b6055cb,
                  style: TextStyle(color: context.kaede.danger)),
            ),
          )
        else if (type == 'pending_out')
          PopupMenuItem(
            value: _ProfileFriendMenuAction.cancel,
            child: ListTile(
              contentPadding: EdgeInsets.zero,
              dense: true,
              leading: Icon(Icons.person_remove_outlined,
                  color: context.kaede.danger),
              title: Text(l10n.ui_cancel_request_28568fb6,
                  style: TextStyle(color: context.kaede.danger)),
            ),
          )
        else if (type == 'pending_in') ...[
          PopupMenuItem(
            value: _ProfileFriendMenuAction.accept,
            child: ListTile(
              contentPadding: EdgeInsets.zero,
              dense: true,
              leading: const Icon(Icons.check_rounded),
              title: Text(l10n.ui_accept_50b26149),
            ),
          ),
          PopupMenuItem(
            value: _ProfileFriendMenuAction.decline,
            child: ListTile(
              contentPadding: EdgeInsets.zero,
              dense: true,
              leading: Icon(Icons.close_rounded, color: context.kaede.danger),
              title: Text(l10n.ui_decline_58eaef39,
                  style: TextStyle(color: context.kaede.danger)),
            ),
          ),
        ],
      ],
      child: _ProfileBannerCircle(
        icon: icon,
        highlighted: type == 'pending_in',
      ),
    );
  }
}

final class _ProfileBannerMoreButton extends StatelessWidget {
  const _ProfileBannerMoreButton({
    required this.user,
    required this.isSelf,
    required this.relationship,
    required this.onEditProfile,
    required this.onCopyUsername,
    required this.onCopyUserId,
  });

  final KaedeUser user;
  final bool isSelf;
  final _ProfileRelationshipData? relationship;
  final VoidCallback onEditProfile;
  final VoidCallback onCopyUsername;
  final VoidCallback onCopyUserId;

  @override
  Widget build(BuildContext context) {
    final l10n = L10n.of(context);
    final rel = relationship;
    final canBlock = rel != null && rel.ready;
    final isBlocked = rel?.type == 'blocked';
    return PopupMenuButton<_ProfileMoreMenuAction>(
      key: const ValueKey('profile-more-button'),
      tooltip: l10n.ui_more_options_bff24c7e,
      position: PopupMenuPosition.under,
      onSelected: (action) {
        switch (action) {
          case _ProfileMoreMenuAction.editProfile:
            onEditProfile();
          case _ProfileMoreMenuAction.block:
            if (!isBlocked) rel?.toggleBlock();
          case _ProfileMoreMenuAction.unblock:
            if (isBlocked) rel?.toggleBlock();
          case _ProfileMoreMenuAction.copyUsername:
            onCopyUsername();
          case _ProfileMoreMenuAction.copyUserId:
            onCopyUserId();
        }
      },
      itemBuilder: (context) => [
        if (isSelf)
          PopupMenuItem(
            value: _ProfileMoreMenuAction.editProfile,
            child: ListTile(
              contentPadding: EdgeInsets.zero,
              dense: true,
              leading: const Icon(Icons.edit_outlined),
              title: Text(l10n.profile_edit),
            ),
          ),
        if (canBlock) ...[
          PopupMenuItem(
            value: isBlocked
                ? _ProfileMoreMenuAction.unblock
                : _ProfileMoreMenuAction.block,
            enabled: !rel.busy,
            child: ListTile(
              contentPadding: EdgeInsets.zero,
              dense: true,
              leading: Icon(
                isBlocked ? Icons.lock_open_rounded : Icons.block_rounded,
                color: isBlocked ? null : context.kaede.danger,
              ),
              title: Text(
                isBlocked ? l10n.ui_unblock_987c7d5f : l10n.profile_block,
                style:
                    isBlocked ? null : TextStyle(color: context.kaede.danger),
              ),
              subtitle: isBlocked ? null : Text(l10n.profile_block_help),
            ),
          ),
          const PopupMenuDivider(),
        ],
        if (user.profileResolved && user.handle.isNotEmpty)
          PopupMenuItem(
            value: _ProfileMoreMenuAction.copyUsername,
            child: ListTile(
              contentPadding: EdgeInsets.zero,
              dense: true,
              leading: const Icon(Icons.copy_outlined),
              title: Text(l10n.profile_copy_username),
            ),
          ),
        PopupMenuItem(
          value: _ProfileMoreMenuAction.copyUserId,
          child: ListTile(
            contentPadding: EdgeInsets.zero,
            dense: true,
            leading: const Icon(Icons.tag_rounded),
            title: Text(l10n.ui_copy_user_id_b36e9128),
          ),
        ),
      ],
      child: const _ProfileBannerCircle(icon: Icons.more_horiz_rounded),
    );
  }
}

Widget _withMobilePreference(
  BuildContext context,
  bool Function(MobileState state) selector,
  Widget Function(BuildContext context, bool value) builder,
) {
  try {
    ProviderScope.containerOf(context, listen: false);
  } on StateError {
    return builder(context, false);
  }
  return Consumer(
    builder: (context, ref, _) =>
        builder(context, ref.watch(mobileControllerProvider.select(selector))),
  );
}

/// Decodes and displays only the first frame of a remote image so animated
/// GIF/WebP avatars and guild icons stay static unless playback is enabled.
final class _StaticFirstFrameImage extends StatefulWidget {
  const _StaticFirstFrameImage({
    required this.imageUrl,
    required this.fallback,
    this.fit = BoxFit.cover,
  });

  final String imageUrl;
  final Widget fallback;
  final BoxFit fit;

  @override
  State<_StaticFirstFrameImage> createState() => _StaticFirstFrameImageState();
}

final class _StaticFirstFrameImageState extends State<_StaticFirstFrameImage> {
  ImageStream? _stream;
  ImageStreamListener? _listener;
  ImageInfo? _firstFrame;
  String? _resolvedUrl;

  @override
  void didChangeDependencies() {
    super.didChangeDependencies();
    if (_resolvedUrl != widget.imageUrl) {
      _resolveFirstFrame();
    }
  }

  @override
  void didUpdateWidget(covariant _StaticFirstFrameImage oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (oldWidget.imageUrl != widget.imageUrl) {
      _resolveFirstFrame();
    }
  }

  void _detachStream() {
    final stream = _stream;
    final listener = _listener;
    if (stream != null && listener != null) {
      stream.removeListener(listener);
    }
    _stream = null;
    _listener = null;
  }

  void _resolveFirstFrame() {
    _detachStream();
    _firstFrame?.dispose();
    _firstFrame = null;
    _resolvedUrl = widget.imageUrl;

    var inResolve = true;
    final provider = CachedNetworkImageProvider(widget.imageUrl);
    final stream = provider.resolve(createLocalImageConfiguration(context));
    late final ImageStreamListener listener;
    listener = ImageStreamListener(
      (ImageInfo info, bool synchronousCall) {
        if (_stream == stream) {
          _detachStream();
        }
        if (!mounted) {
          info.dispose();
          return;
        }
        _firstFrame?.dispose();
        _firstFrame = info;
        if (!inResolve) {
          setState(() {});
        }
      },
      onError: (_, __) {
        if (_stream == stream) {
          _detachStream();
        }
      },
    );
    _stream = stream;
    _listener = listener;
    stream.addListener(listener);
    inResolve = false;
  }

  @override
  void dispose() {
    _detachStream();
    _firstFrame?.dispose();
    _firstFrame = null;
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final frame = _firstFrame;
    if (frame == null) return widget.fallback;
    return RawImage(
      image: frame.image,
      fit: widget.fit,
    );
  }
}

final class _ProfileCard extends StatelessWidget {
  const _ProfileCard({required this.child, this.label});

  final Widget child;
  final String? label;

  @override
  Widget build(BuildContext context) => Container(
        width: double.infinity,
        padding: EdgeInsets.fromLTRB(14, 12, 14, 13),
        decoration: BoxDecoration(
          color: context.kaede.raised,
          borderRadius: BorderRadius.circular(KaedeRadius.medium),
          border: Border.all(color: context.kaede.border),
        ),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            if (label != null) ...[
              Text(
                label!.toUpperCase(),
                style: TextStyle(
                  color: context.kaede.muted,
                  fontSize: 10.5,
                  fontWeight: FontWeight.w800,
                  letterSpacing: .9,
                ),
              ),
              SizedBox(height: 6),
            ],
            child,
          ],
        ),
      );
}
