import 'dart:async';
import 'dart:convert';
import 'dart:math';
import 'package:cached_network_image/cached_network_image.dart';
import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';
import 'package:kaede_mobile/src/api/kaede_repository.dart';
import 'package:kaede_mobile/src/api/media_urls.dart';
import 'package:kaede_mobile/src/core/errors.dart';
import 'package:kaede_mobile/src/core/refs.dart';
import 'package:kaede_mobile/src/domain/models.dart';
import 'package:kaede_mobile/src/domain/reaction_emoji.dart';
import 'package:kaede_mobile/src/features/chat/clipboard_image.dart';
import 'package:kaede_mobile/src/features/shared/action_feedback.dart';
import 'package:kaede_mobile/src/features/shared/settings_ui.dart';
import 'package:kaede_mobile/src/l10n/language_controller.dart';
import 'package:kaede_mobile/src/protocol/generated.dart';
import 'package:kaede_mobile/src/theme/kaede_theme.dart';
import 'package:shared_preferences/shared_preferences.dart';

enum ComposerAction { photos, camera, attach, pasteImage, media, poll }

const defaultComposerEmojiCategories = <String, List<String>>{
  'Recent': <String>[],
  'Smileys': <String>[
    '😀',
    '😃',
    '😄',
    '😁',
    '😂',
    '🤣',
    '😊',
    '😍',
    '🥰',
    '😘',
    '😎',
    '🤩',
    '🥳',
    '😏',
    '😢',
    '😭',
    '😤',
    '😡',
    '🤯',
    '😱',
    '🤔',
    '🫡',
    '🫠',
    '👀'
  ],
  'People': <String>[
    '👍',
    '👎',
    '👏',
    '🙌',
    '🙏',
    '🤝',
    '💪',
    '👌',
    '✌️',
    '🤞',
    '🤟',
    '🤘',
    '👋',
    '🫶',
    '💅',
    '🧠'
  ],
  'Nature': <String>[
    '🐶',
    '🐱',
    '🐭',
    '🐹',
    '🐰',
    '🦊',
    '🐻',
    '🐼',
    '🐸',
    '🐵',
    '🦄',
    '🐝',
    '🌸',
    '🌻',
    '🌈',
    '⭐'
  ],
  'Food': <String>[
    '🍎',
    '🍓',
    '🍉',
    '🍕',
    '🍔',
    '🍟',
    '🌮',
    '🍿',
    '🍪',
    '🎂',
    '☕',
    '🍺'
  ],
  'Activities': <String>[
    '⚽',
    '🏀',
    '🏈',
    '🎮',
    '🎲',
    '🎨',
    '🎵',
    '🎉',
    '🏆',
    '🚀',
    '💡',
    '📌'
  ],
  'Symbols': <String>[
    '❤️',
    '🧡',
    '💛',
    '💚',
    '💙',
    '💜',
    '🖤',
    '🤍',
    '💯',
    '🔥',
    '✨',
    '✅',
    '❌',
    '⚠️',
    '❓',
    '‼️'
  ],
};

sealed class ComposerMediaSelection {
  ComposerMediaSelection();
}

final class ComposerEmojiSelection extends ComposerMediaSelection {
  ComposerEmojiSelection(this.value);

  final String value;
}

final class ComposerStickerSelection extends ComposerMediaSelection {
  ComposerStickerSelection(this.sticker);

  final ComposerSticker sticker;
}

final class ComposerUploadSelection extends ComposerMediaSelection {
  ComposerUploadSelection(this.file);
  final KaedeAttachment file;
}

final class ComposerGifSelection extends ComposerMediaSelection {
  ComposerGifSelection(this.gif);

  final ComposerGif gif;
}

typedef ComposerEmojiLoader = Future<List<Map<String, Object?>>> Function();
typedef ComposerStickerLoader = Future<List<Map<String, Object?>>> Function();
typedef ComposerGifLoader = Future<Map<String, Object?>> Function({
  String? query,
  int page,
});

/// Replaces the current selection while retaining the native text cursor.
///
/// A null result means the replacement would exceed the message limit.
TextEditingValue? insertComposerText(
  TextEditingValue current,
  String insertion, {
  int? maxLength = 3000,
}) {
  var start = current.selection.start;
  var end = current.selection.end;
  if (!current.selection.isValid ||
      start < 0 ||
      end < 0 ||
      start > current.text.length ||
      end > current.text.length) {
    start = current.text.length;
    end = start;
  }
  final nextText = current.text.replaceRange(start, end, insertion);
  if (maxLength != null && nextText.length > maxLength) return null;
  return TextEditingValue(
    text: nextText,
    selection: TextSelection.collapsed(offset: start + insertion.length),
  );
}

bool composerAllowsGifs(KaedeChannel channel) =>
    channel.encryptionMode != 'e2ee';

final class ComposerCustomEmoji {
  ComposerCustomEmoji({
    required this.ref,
    required this.name,
    required this.animated,
    required this.mediaHash,
    this.guildRef,
    this.guildName,
    this.guildIconHash,
  });

  static final _namePattern = RegExp(r'^[A-Za-z0-9_]{2,32}$');

  static ComposerCustomEmoji? tryParse(Map<String, Object?> json) {
    try {
      final name = '${json['name'] ?? ''}'.trim();
      final mediaHash = '${json['media_hash'] ?? ''}'.trim();
      if (!_namePattern.hasMatch(name) || mediaHash.isEmpty) return null;
      final ref = EntityRef(
        Snowflake('${json['id']}'),
        Domain('${json['origin_domain']}'),
      );
      final guildId = json['guild_id'];
      final guildDomain = json['guild_domain'];
      EntityRef? guildRef;
      if (guildId != null || guildDomain != null) {
        if (guildId == null || guildDomain == null) return null;
        guildRef = EntityRef(
          Snowflake('$guildId'),
          Domain('$guildDomain'),
        );
      }
      return ComposerCustomEmoji(
        ref: ref,
        guildRef: guildRef,
        guildName: '${json['guild_name'] ?? ''}'.trim(),
        guildIconHash: '${json['guild_icon_hash'] ?? ''}',
        name: name,
        animated: json['animated'] == true,
        mediaHash: mediaHash,
      );
    } on FormatException {
      return null;
    }
  }

  final EntityRef ref;
  final EntityRef? guildRef;
  final String? guildName;
  final String? guildIconHash;
  final String name;
  final bool animated;
  final String mediaHash;

  String get token => '<${animated ? 'a' : ''}:$name:${ref.wire}>';

  Uri get previewUri => Uri.https(
        ref.domain.value,
        '/media/emojis/${ref.id.value}/thumbnail_128',
      );
}

/// Shared renderer for the same canonical custom-emoji asset used by the
/// composer, forum tags, and forum default reactions.
final class CustomEmojiImage extends StatelessWidget {
  const CustomEmojiImage({
    required this.ref,
    required this.label,
    this.size = 20,
    super.key,
  });

  final EntityRef ref;
  final String label;
  final double size;

  @override
  Widget build(BuildContext context) => Semantics(
        image: true,
        label: label,
        child: ExcludeSemantics(
          child: CachedNetworkImage(
            imageUrl: Uri.https(
              ref.domain.value,
              '/media/emojis/${ref.id.value}/thumbnail_128',
            ).toString(),
            width: size,
            height: size,
            fit: BoxFit.contain,
            placeholder: (_, __) => SizedBox.square(dimension: size),
            errorWidget: (_, __, ___) => Text(
              label,
              maxLines: 1,
              overflow: TextOverflow.ellipsis,
              style: TextStyle(fontSize: size <= 20 ? 10 : 12),
            ),
          ),
        ),
      );
}

/// Renders either a canonical Unicode reaction or its qualified custom asset.
final class ReactionEmojiGlyph extends StatelessWidget {
  const ReactionEmojiGlyph({
    required this.emoji,
    this.size = 20,
    super.key,
  });

  final String emoji;
  final double size;

  @override
  Widget build(BuildContext context) {
    final parsed = tryParseReactionEmoji(emoji);
    if (parsed?.customRef case final ref?) {
      return CustomEmojiImage(
        key: ValueKey('reaction-emoji-${parsed!.value}'),
        ref: ref,
        label: parsed.label,
        size: size,
      );
    }
    return Text(
      parsed == null ? emoji : reactionEmojiPresentation(parsed.value),
      key: ValueKey('reaction-emoji-${parsed?.value ?? emoji}'),
      style: TextStyle(fontSize: size),
    );
  }
}

EntityRef? customEmojiRef(String? rawId, Domain originDomain) {
  final id = rawId?.trim();
  if (id == null || id.isEmpty) return null;
  try {
    return EntityRef(Snowflake(id), originDomain);
  } on FormatException {
    return null;
  }
}

@visibleForTesting
EntityRef? forumTagCustomEmojiRef(ForumTag tag, Domain originDomain) =>
    customEmojiRef(tag.emojiId, originDomain);

final class ForumTagLabel extends StatelessWidget {
  const ForumTagLabel({
    required this.tag,
    required this.originDomain,
    this.fontSize,
    this.emojiSize = 16,
    super.key,
  });

  final ForumTag tag;
  final Domain originDomain;
  final double? fontSize;
  final double emojiSize;

  @override
  Widget build(BuildContext context) {
    final customRef = forumTagCustomEmojiRef(tag, originDomain);
    final unicode = tag.emojiName?.trim();
    return Row(
      mainAxisSize: MainAxisSize.min,
      children: [
        if (customRef != null) ...[
          CustomEmojiImage(
            ref: customRef,
            label: L10n.of(context).ui_value0_2397634a((tag.name).toString()),
            size: emojiSize,
          ),
          SizedBox(width: 4),
        ] else if (unicode?.isNotEmpty == true) ...[
          Text(unicode!, style: TextStyle(fontSize: fontSize)),
          SizedBox(width: 4),
        ],
        Text(tag.name, style: TextStyle(fontSize: fontSize)),
      ],
    );
  }
}

bool customEmojiAvailableInChannel(
  ComposerCustomEmoji emoji,
  KaedeChannel channel,
) {
  final guild = channel.guildRef;
  if (guild == null) return true;
  if (emoji.guildRef == guild) return true;
  return channel.allows(Permission.useExternalEmojis);
}

List<ComposerCustomEmoji> composerCustomEmojis(
  Iterable<Map<String, Object?>> response,
  KaedeChannel? channel,
) {
  final items = response
      .where((item) => channel != null || item['available'] != false)
      .map(ComposerCustomEmoji.tryParse)
      .whereType<ComposerCustomEmoji>()
      .where((emoji) =>
          channel == null || customEmojiAvailableInChannel(emoji, channel))
      .toList();
  items.sort((left, right) {
    final leftLocal = left.guildRef == channel?.guildRef;
    final rightLocal = right.guildRef == channel?.guildRef;
    if (leftLocal != rightLocal) return leftLocal ? -1 : 1;
    return left.name.toLowerCase().compareTo(right.name.toLowerCase());
  });
  return List.unmodifiable(items);
}

final class ComposerSticker {
  ComposerSticker({
    required this.ref,
    required this.guildRef,
    required this.guildName,
    required this.name,
    required this.animated,
    required this.mediaHash,
    this.description,
  });

  static ComposerSticker? tryParse(Map<String, Object?> json) {
    try {
      final name = '${json['name'] ?? ''}'.trim();
      final mediaHash = '${json['media_hash'] ?? ''}'.trim();
      final guildName = '${json['guild_name'] ?? ''}'.trim();
      if (!validStickerName(name) || mediaHash.isEmpty) return null;
      return ComposerSticker(
        ref: EntityRef(
          Snowflake('${json['id']}'),
          Domain('${json['origin_domain']}'),
        ),
        guildRef: EntityRef(
          Snowflake('${json['guild_id']}'),
          Domain('${json['guild_domain']}'),
        ),
        guildName: guildName.isEmpty ? '${json['guild_domain']}' : guildName,
        name: name,
        description: L10n.current
                .ui_value0_26e9163c((json['description'] ?? '').toString())
                .trim()
                .isEmpty
            ? null
            : L10n.current
                .ui_value0_26e9163c((json['description']).toString())
                .trim(),
        animated: json['animated'] == true,
        mediaHash: mediaHash,
      );
    } on FormatException {
      return null;
    }
  }

  final EntityRef ref;
  final EntityRef guildRef;
  final String guildName;
  final String name;
  final String? description;
  final bool animated;
  final String mediaHash;

  String get token => '<sticker:$name:${ref.wire}>';

  Uri uri({String variant = 'thumbnail_512'}) => Uri.https(
        ref.domain.value,
        '/media/stickers/${ref.id.value}/$variant',
      );
}

bool customStickerAvailableInChannel(
  ComposerSticker sticker,
  KaedeChannel channel,
) {
  final guild = channel.guildRef;
  if (guild == null || sticker.guildRef == guild) return true;
  return channel.allows(Permission.useExternalStickers);
}

List<ComposerSticker> composerStickers(
  Iterable<Map<String, Object?>> response,
  KaedeChannel channel,
) {
  final items = response
      .map(ComposerSticker.tryParse)
      .whereType<ComposerSticker>()
      .where((sticker) => customStickerAvailableInChannel(sticker, channel))
      .toList();
  items.sort((left, right) {
    final leftLocal = left.guildRef == channel.guildRef;
    final rightLocal = right.guildRef == channel.guildRef;
    if (leftLocal != rightLocal) return leftLocal ? -1 : 1;
    final guildOrder =
        left.guildName.toLowerCase().compareTo(right.guildName.toLowerCase());
    if (guildOrder != 0) return guildOrder;
    return left.name.toLowerCase().compareTo(right.name.toLowerCase());
  });
  return List.unmodifiable(items);
}

final class StickerImage extends StatelessWidget {
  const StickerImage({
    required this.sticker,
    this.size = 96,
    super.key,
  });

  final ComposerSticker sticker;
  final double size;

  @override
  Widget build(BuildContext context) => Semantics(
        image: true,
        label: L10n.of(context)
            .ui_sticker_value0_af3f912b((sticker.name).toString()),
        child: CachedNetworkImage(
          imageUrl: sticker.uri().toString(),
          width: size,
          height: size,
          fit: BoxFit.contain,
          placeholder: (_, __) => SizedBox.square(
            dimension: size,
            child: Center(child: CircularProgressIndicator(strokeWidth: 2)),
          ),
          errorWidget: (_, __, ___) => SizedBox.square(
            dimension: size,
            child: Center(
              child: Text(
                L10n.of(context).ui_value0_2397634a((sticker.name).toString()),
                maxLines: 2,
                overflow: TextOverflow.ellipsis,
                textAlign: TextAlign.center,
              ),
            ),
          ),
        ),
      );
}

final class ComposerGif {
  ComposerGif({
    required this.id,
    required this.title,
    required this.url,
    required this.previewUrl,
    this.width,
    this.height,
  });

  static const _allowedHosts = <String>{
    'media.klipy.com',
    'static.klipy.com',
  };

  static ComposerGif? tryParse(Map<String, Object?> json) {
    final id = '${json['id'] ?? ''}'.trim();
    final url = _safeUri(json['url']);
    if (id.isEmpty || url == null) return null;
    final previewUrl = _safeUri(json['preview_url']) ?? url;
    final rawTitle = '${json['title'] ?? ''}'.trim();
    return ComposerGif(
      id: id,
      title: rawTitle.isEmpty ? L10n.current.ui_gif_e90554a1 : rawTitle,
      url: url,
      previewUrl: previewUrl,
      width: _positiveInt(json['width']),
      height: _positiveInt(json['height']),
    );
  }

  static Uri? _safeUri(Object? value) {
    final uri = Uri.tryParse('${value ?? ''}'.trim());
    if (uri == null ||
        uri.scheme != 'https' ||
        !_allowedHosts.contains(uri.host.toLowerCase()) ||
        uri.userInfo.isNotEmpty ||
        (uri.hasPort && uri.port != 443)) {
      return null;
    }
    return uri;
  }

  static int? _positiveInt(Object? value) {
    final parsed = switch (value) {
      final int number => number,
      final num number => number.toInt(),
      _ => int.tryParse('$value'),
    };
    return parsed != null && parsed > 0 ? parsed : null;
  }

  final String id;
  final String title;
  final Uri url;
  final Uri previewUrl;
  final int? width;
  final int? height;

  Map<String, Object?> toJson() => <String, Object?>{
        'id': id,
        'title': title,
        'url': url.toString(),
        'preview_url': previewUrl.toString(),
        if (width != null) 'width': width,
        if (height != null) 'height': height,
      };
}

bool canFavoriteGifUpload(KaedeAttachment file) =>
    file.contentType == 'image/gif' &&
    file.scanStatus == 'clean' &&
    file.encryptedManifest == null &&
    file.historyMediaUrl == null &&
    file.privateMediaUrl == null;

String _uploadKey(EntityRef user) => 'kaede.uploaded-gifs.v1.${user.wire}';

Future<List<KaedeAttachment>> loadGifUploads(EntityRef user) async {
  final prefs = await SharedPreferences.getInstance();
  final files = <KaedeAttachment>[];
  for (final row in prefs.getStringList(_uploadKey(user)) ?? const <String>[]) {
    try {
      final file =
          KaedeAttachment.fromJson(jsonDecode(row) as Map<String, Object?>);
      if (canFavoriteGifUpload(file)) files.add(file);
    } on Object {
      // Skip malformed entries independently.
    }
  }
  return files;
}

Future<List<KaedeAttachment>> toggleGifUpload(
    EntityRef user, KaedeAttachment file) async {
  final files = await loadGifUploads(user);
  final index = files.indexWhere((item) => item.ref == file.ref);
  if (index >= 0) {
    files.removeAt(index);
  } else if (canFavoriteGifUpload(file)) {
    files.insert(0, file);
    if (files.length > 100) files.removeLast();
  }
  final prefs = await SharedPreferences.getInstance();
  await prefs.setStringList(_uploadKey(user), [
    for (final item in files)
      jsonEncode({
        'id': item.ref.id.value,
        'origin_domain': item.ref.domain.value,
        'filename': item.filename,
        'size': item.size,
        'content_type': item.contentType,
        'scan_status': item.scanStatus,
      })
  ]);
  return files;
}

const composerGifFavoritesKey = 'kaede.gif-favorites.v1';

Future<List<ComposerGif>> loadComposerGifFavorites() async {
  final preferences = await SharedPreferences.getInstance();
  final raw = preferences.getStringList(composerGifFavoritesKey) ?? const [];
  final favorites = <ComposerGif>[];
  for (final encoded in raw) {
    try {
      final decoded = jsonDecode(encoded);
      if (decoded is Map) {
        final gif = ComposerGif.tryParse(
          decoded.map((key, value) => MapEntry('$key', value)),
        );
        if (gif != null) favorites.add(gif);
      }
    } on Object {
      // Ignore one corrupt local favorite without discarding the others.
    }
  }
  return List.unmodifiable(favorites.take(100));
}

Future<List<ComposerGif>> toggleComposerGifFavorite(ComposerGif gif) async {
  final current = [...await loadComposerGifFavorites()];
  final index = current.indexWhere(
      (item) => item.id == gif.id || item.url.toString() == gif.url.toString());
  if (index >= 0) {
    current.removeAt(index);
  } else {
    current.insert(0, gif);
  }
  final bounded = current.take(100).toList(growable: false);
  final preferences = await SharedPreferences.getInstance();
  await preferences.setStringList(
    composerGifFavoritesKey,
    bounded.map((item) => jsonEncode(item.toJson())).toList(growable: false),
  );
  return List.unmodifiable(bounded);
}

ComposerGif? composerGifFromMessage(String? content) {
  final uri = Uri.tryParse(content?.trim() ?? '');
  if (uri == null) return null;
  final parsed = ComposerGif.tryParse(<String, Object?>{
    'id': uri.toString(),
    'title': 'Saved GIF',
    'url': uri.toString(),
    'preview_url': uri.toString(),
  });
  return parsed;
}

final class ComposerGifPage {
  ComposerGifPage({
    required this.items,
    required this.page,
    required this.nextPage,
  });

  factory ComposerGifPage.fromJson(Map<String, Object?> json) {
    final page = _integer(json['page']) ?? 1;
    final items = <ComposerGif>[];
    if (json['items'] case final List<Object?> rawItems) {
      for (final raw in rawItems) {
        if (raw is! Map) continue;
        final parsed = ComposerGif.tryParse(
          raw.map((key, value) => MapEntry('$key', value)),
        );
        if (parsed != null) items.add(parsed);
      }
    }
    final candidate = _integer(json['next_page']);
    return ComposerGifPage(
      items: List.unmodifiable(items),
      page: page,
      nextPage: candidate != null && candidate > page ? candidate : null,
    );
  }

  static int? _integer(Object? value) => switch (value) {
        final int number => number,
        final num number => number.toInt(),
        _ => int.tryParse('$value'),
      };

  final List<ComposerGif> items;
  final int page;
  final int? nextPage;
}

class _AttachmentActionDock extends StatelessWidget {
  const _AttachmentActionDock({
    required this.canAttach,
    required this.atAttachmentLimit,
    required this.canCreatePoll,
  });

  final bool canAttach;
  final bool atAttachmentLimit;
  final bool canCreatePoll;

  @override
  Widget build(BuildContext context) {
    final strings = L10n.of(context);
    final colors = Theme.of(context).colorScheme;
    final attachEnabled = canAttach && !atAttachmentLimit;
    Widget tile(
      ComposerAction action,
      IconData icon,
      String label, {
      required bool enabled,
      bool primary = false,
    }) {
      return Expanded(
        child: Semantics(
          button: true,
          enabled: enabled,
          label: label,
          child: Material(
            color: !enabled
                ? colors.surfaceContainerHighest.withValues(alpha: 0.45)
                : primary
                    ? colors.primaryContainer
                    : colors.surfaceContainerHighest,
            borderRadius: BorderRadius.circular(18),
            child: InkWell(
              key: ValueKey('composer-action-${action.name}'),
              borderRadius: BorderRadius.circular(18),
              onTap: enabled ? () => Navigator.pop(context, action) : null,
              child: Padding(
                padding:
                    const EdgeInsets.symmetric(horizontal: 4, vertical: 14),
                child: Column(
                  mainAxisSize: MainAxisSize.min,
                  mainAxisAlignment: MainAxisAlignment.center,
                  children: [
                    Icon(
                      icon,
                      size: 26,
                      color: !enabled
                          ? colors.onSurface.withValues(alpha: 0.38)
                          : primary
                              ? colors.onPrimaryContainer
                              : colors.onSurface,
                    ),
                    const SizedBox(height: 8),
                    Text(
                      label,
                      maxLines: 2,
                      overflow: TextOverflow.ellipsis,
                      textAlign: TextAlign.center,
                      style: TextStyle(
                        fontSize: 12.5,
                        fontWeight: FontWeight.w600,
                        height: 1.15,
                        color: !enabled
                            ? colors.onSurface.withValues(alpha: 0.38)
                            : primary
                                ? colors.onPrimaryContainer
                                : colors.onSurface,
                      ),
                    ),
                  ],
                ),
              ),
            ),
          ),
        ),
      );
    }

    return Padding(
      padding: const EdgeInsets.fromLTRB(16, 0, 16, 12),
      child: Column(
        mainAxisSize: MainAxisSize.min,
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          IntrinsicHeight(
            child: Row(
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: [
                tile(
                  ComposerAction.photos,
                  Icons.photo_library_outlined,
                  strings.attachmentPhotosAndVideos,
                  enabled: attachEnabled,
                  primary: true,
                ),
                const SizedBox(width: 8),
                tile(
                  ComposerAction.camera,
                  Icons.photo_camera_outlined,
                  strings.attachmentCamera,
                  enabled: attachEnabled,
                ),
                const SizedBox(width: 8),
                tile(
                  ComposerAction.attach,
                  Icons.attach_file_rounded,
                  strings.attachmentFiles,
                  enabled: attachEnabled,
                ),
                const SizedBox(width: 8),
                tile(
                  ComposerAction.poll,
                  Icons.poll_outlined,
                  strings.ui_create_a_poll_b010ece7,
                  enabled: canCreatePoll,
                ),
              ],
            ),
          ),
          if (!canCreatePoll)
            Padding(
              padding: const EdgeInsets.fromLTRB(4, 10, 4, 0),
              child: Text(
                strings
                    .ui_polls_are_unavailable_here_or_you_lack_permis_4a9b6859,
                textAlign: TextAlign.center,
                style: TextStyle(
                  fontSize: 12,
                  color: colors.onSurfaceVariant,
                ),
              ),
            ),
        ],
      ),
    );
  }
}

Future<ComposerAction?> showComposerActionPicker(
  BuildContext context, {
  required bool canAttach,
  bool atAttachmentLimit = false,
  required bool gifsAllowed,
  required bool canCreatePoll,
  bool showMediaAction = false,
}) =>
    showModalBottomSheet<ComposerAction>(
      context: context,
      showDragHandle: true,
      builder: (context) => SafeArea(
        top: false,
        child: SingleChildScrollView(
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              if (canAttach && !atAttachmentLimit)
                _AttachmentActionDock(
                  canAttach: canAttach,
                  atAttachmentLimit: atAttachmentLimit,
                  canCreatePoll: canCreatePoll,
                )
              else ...[
                SettingsRow.chevron(
                  key: ValueKey('composer-action-attach'),
                  leading: Icon(Icons.attach_file_rounded),
                  title: L10n.of(context).ui_attach_files_01ac02eb,
                  subtitle: canAttach && atAttachmentLimit
                      ? L10n.of(context).attachmentLimitReached
                      : L10n.of(context)
                          .ui_you_do_not_have_permission_to_attach_files_765a3568,
                  enabled: false,
                  onTap: null,
                ),
                SettingsRow.chevron(
                  key: ValueKey('composer-action-poll'),
                  leading: Icon(Icons.poll_outlined),
                  title: L10n.of(context).ui_create_a_poll_b010ece7,
                  subtitle: canCreatePoll
                      ? L10n.of(context)
                          .ui_ask_up_to_10_choices_with_an_optional_emoji_6397a884
                      : L10n.of(context)
                          .ui_polls_are_unavailable_here_or_you_lack_permis_4a9b6859,
                  enabled: canCreatePoll,
                  onTap: canCreatePoll
                      ? () => Navigator.pop(context, ComposerAction.poll)
                      : null,
                ),
              ],
              if (canAttach &&
                  !atAttachmentLimit &&
                  !kIsWeb &&
                  defaultTargetPlatform == TargetPlatform.iOS)
                ClipboardImageAvailability(
                  builder: (available) => available
                      ? SettingsRow.chevron(
                          key: ValueKey('composer-action-paste'),
                          leading: const Icon(Icons.content_paste_rounded),
                          title: L10n.of(context).pasteImage,
                          onTap: () =>
                              Navigator.pop(context, ComposerAction.pasteImage),
                        )
                      : const SizedBox.shrink(),
                ),
              if (showMediaAction)
                SettingsRow.chevron(
                  key: ValueKey('composer-action-media'),
                  leading: Icon(Icons.emoji_emotions_outlined),
                  title: L10n.of(context).ui_gifs_stickers_and_emoji_eba59fbd,
                  subtitle: gifsAllowed
                      ? L10n.of(context).ui_open_the_media_picker_07e97f64
                      : L10n.of(context)
                          .ui_gifs_are_unavailable_here_stickers_and_emoji__c0d9c245,
                  onTap: () => Navigator.pop(context, ComposerAction.media),
                ),
              SizedBox(height: 8),
            ],
          ),
        ),
      ),
    );

Future<String?> _showEmojiPicker(
  BuildContext context, {
  required KaedeRepository repository,
  required KaedeChannel channel,
  required Map<String, List<String>> categories,
  required String semanticAction,
  List<String> recent = const <String>[],
  bool canonicalizeReactions = false,
}) =>
    showModalBottomSheet<String>(
      context: context,
      isScrollControlled: true,
      useSafeArea: true,
      showDragHandle: true,
      builder: (context) => ComposerEmojiPicker(
        loader: repository.emojis,
        channel: channel,
        categories: categories,
        recent: recent,
        semanticAction: semanticAction,
        canonicalizeReactions: canonicalizeReactions,
      ),
    );

Future<String?> showComposerEmojiPicker(
  BuildContext context, {
  required KaedeRepository repository,
  required KaedeChannel channel,
  required Map<String, List<String>> categories,
  List<String> recent = const <String>[],
}) =>
    _showEmojiPicker(
      context,
      repository: repository,
      channel: channel,
      categories: categories,
      recent: recent,
      semanticAction: 'Insert',
    );

Future<String?> showReactionEmojiPicker(
  BuildContext context, {
  required KaedeRepository repository,
  required KaedeChannel channel,
  required Map<String, List<String>> categories,
  List<String> recent = const <String>[],
}) =>
    _showEmojiPicker(
      context,
      repository: repository,
      channel: channel,
      categories: categories,
      recent: recent,
      semanticAction: 'React with',
      canonicalizeReactions: true,
    );

Future<ComposerGif?> showComposerGifPicker(
  BuildContext context, {
  required KaedeRepository repository,
}) =>
    showModalBottomSheet<ComposerGif>(
      context: context,
      isScrollControlled: true,
      useSafeArea: true,
      showDragHandle: true,
      builder: (context) => ComposerGifPicker(loader: repository.gifs),
    );

Future<ComposerSticker?> showComposerStickerPicker(
  BuildContext context, {
  required KaedeRepository repository,
  required KaedeChannel channel,
}) =>
    showModalBottomSheet<ComposerSticker>(
      context: context,
      isScrollControlled: true,
      useSafeArea: true,
      showDragHandle: true,
      builder: (context) => ComposerStickerPicker(
        loader: repository.stickers,
        channel: channel,
      ),
    );

Future<ComposerMediaSelection?> showComposerMediaPicker(
  BuildContext context, {
  required KaedeRepository repository,
  EntityRef? uploadUser,
  required KaedeChannel channel,
  required Map<String, List<String>> categories,
  required bool gifsAllowed,
  List<String> recent = const <String>[],
}) =>
    showModalBottomSheet<ComposerMediaSelection>(
      context: context,
      isScrollControlled: true,
      useSafeArea: true,
      showDragHandle: true,
      builder: (context) => ComposerMediaPicker(
        gifLoader: repository.gifs,
        uploadUser: uploadUser,
        repository: repository,
        emojiLoader: repository.emojis,
        stickerLoader: repository.stickers,
        channel: channel,
        categories: categories,
        recent: recent,
        gifsAllowed: gifsAllowed,
      ),
    );

enum _ComposerMediaMode { gifs, stickers, emoji }

final class ComposerMediaPicker extends StatefulWidget {
  const ComposerMediaPicker({
    super.key,
    required this.gifLoader,
    this.uploadUser,
    this.repository,
    required this.emojiLoader,
    required this.stickerLoader,
    required this.channel,
    required this.categories,
    required this.gifsAllowed,
    this.recent = const <String>[],
  });

  final EntityRef? uploadUser;
  final KaedeRepository? repository;
  final ComposerGifLoader gifLoader;
  final ComposerEmojiLoader emojiLoader;
  final ComposerStickerLoader stickerLoader;
  final KaedeChannel channel;
  final Map<String, List<String>> categories;
  final bool gifsAllowed;
  final List<String> recent;

  @override
  State<ComposerMediaPicker> createState() => _ComposerMediaPickerState();
}

final class _ComposerMediaPickerState extends State<ComposerMediaPicker> {
  var _mode = _ComposerMediaMode.emoji;

  @override
  Widget build(BuildContext context) => _KeyboardSafePickerSheet(
        maxHeight: 620,
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            Padding(
              padding: EdgeInsets.fromLTRB(12, 0, 12, 10),
              child: SegmentedButton<_ComposerMediaMode>(
                key: ValueKey('composer-media-tabs'),
                showSelectedIcon: false,
                segments: [
                  ButtonSegment(
                    value: _ComposerMediaMode.gifs,
                    icon: Icon(Icons.gif_box_outlined),
                    label: Text(L10n.of(context).ui_gifs_a5648696),
                  ),
                  ButtonSegment(
                    value: _ComposerMediaMode.stickers,
                    icon: Icon(Icons.sticky_note_2_outlined),
                    label: Text(L10n.of(context).ui_stickers_1609e2dd),
                  ),
                  ButtonSegment(
                    value: _ComposerMediaMode.emoji,
                    icon: Icon(Icons.emoji_emotions_outlined),
                    label: Text(L10n.of(context).ui_emoji_033ebcdd),
                  ),
                ],
                selected: {_mode},
                onSelectionChanged: (selection) =>
                    setState(() => _mode = selection.single),
              ),
            ),
            Divider(height: 1),
            Expanded(
              child: IndexedStack(
                index: _mode.index,
                children: [
                  if (widget.gifsAllowed)
                    ComposerGifPicker(
                      loader: widget.gifLoader,
                      uploadUser: widget.uploadUser,
                      repository: widget.repository,
                      embedded: true,
                      onSelected: (gif) => Navigator.pop(
                        context,
                        ComposerGifSelection(gif),
                      ),
                    )
                  else
                    _PickerStatus(
                      icon: Icon(Icons.gif_box_outlined),
                      message: L10n.of(context)
                          .ui_gif_search_is_unavailable_in_end_to_end_encry_c8976737,
                    ),
                  ComposerStickerPicker(
                    loader: widget.stickerLoader,
                    channel: widget.channel,
                    embedded: true,
                    onSelected: (sticker) => Navigator.pop(
                      context,
                      ComposerStickerSelection(sticker),
                    ),
                  ),
                  ComposerEmojiPicker(
                    loader: widget.emojiLoader,
                    channel: widget.channel,
                    categories: widget.categories,
                    recent: widget.recent,
                    embedded: true,
                    onSelected: (value) => Navigator.pop(
                      context,
                      ComposerEmojiSelection(value),
                    ),
                  ),
                ],
              ),
            ),
          ],
        ),
      );
}

final class ComposerStickerPicker extends StatefulWidget {
  const ComposerStickerPicker({
    super.key,
    required this.loader,
    required this.channel,
    this.embedded = false,
    this.onSelected,
  });

  final ComposerStickerLoader loader;
  final KaedeChannel channel;
  final bool embedded;
  final ValueChanged<ComposerSticker>? onSelected;

  @override
  State<ComposerStickerPicker> createState() => _ComposerStickerPickerState();
}

final class _ComposerStickerPickerState extends State<ComposerStickerPicker> {
  final _search = TextEditingController();
  List<ComposerSticker> _items = const [];
  Object? _error;
  var _loading = true;

  @override
  void initState() {
    super.initState();
    unawaited(_load());
  }

  Future<void> _load() async {
    setState(() {
      _loading = true;
      _error = null;
    });
    try {
      final response = await widget.loader();
      if (!mounted) return;
      setState(() {
        _items = composerStickers(response, widget.channel);
        _loading = false;
      });
    } on Object catch (error) {
      if (!mounted) return;
      setState(() {
        _error = error;
        _loading = false;
      });
    }
  }

  @override
  void dispose() {
    _search.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final query = _search.text.trim().toLowerCase();
    final filtered = _items
        .where((item) =>
            query.isEmpty ||
            item.name.toLowerCase().contains(query) ||
            item.guildName.toLowerCase().contains(query) ||
            (item.description?.toLowerCase().contains(query) ?? false))
        .toList(growable: false);
    final groups = <EntityRef, List<ComposerSticker>>{};
    for (final item in filtered) {
      groups.putIfAbsent(item.guildRef, () => <ComposerSticker>[]).add(item);
    }
    final content = Padding(
      padding: EdgeInsets.fromLTRB(12, 0, 12, 10),
      child: Column(
        children: [
          TextField(
            key: ValueKey('composer-sticker-search'),
            controller: _search,
            textInputAction: TextInputAction.search,
            decoration: InputDecoration(
              hintText: L10n.of(context).ui_search_stickers_31f53fff,
              prefixIcon: Icon(Icons.search_rounded),
              isDense: true,
            ),
            onChanged: (_) => setState(() {}),
          ),
          SizedBox(height: 8),
          Expanded(
            child: _loading
                ? _PickerStatus(
                    icon: CircularProgressIndicator(strokeWidth: 2),
                    message: L10n.of(context).ui_loading_stickers_40fd7933,
                  )
                : _error != null
                    ? _PickerError(
                        message: userFacingError(_error!,
                            summary: L10n.of(context)
                                .ui_could_not_load_stickers_e1d4703f),
                        onRetry: _load,
                      )
                    : groups.isEmpty
                        ? _PickerStatus(
                            icon: Icon(Icons.sticky_note_2_outlined),
                            message:
                                L10n.of(context).ui_no_stickers_found_a06b0400,
                          )
                        : ListView.builder(
                            key: ValueKey('composer-sticker-groups'),
                            keyboardDismissBehavior:
                                ScrollViewKeyboardDismissBehavior.onDrag,
                            itemCount: groups.length,
                            itemBuilder: (context, index) {
                              final stickers = groups.values.elementAt(index);
                              final guildName = stickers.first.guildName;
                              return Padding(
                                padding: EdgeInsets.only(bottom: 14),
                                child: Column(
                                  crossAxisAlignment: CrossAxisAlignment.start,
                                  children: [
                                    Padding(
                                      padding: EdgeInsets.symmetric(
                                          horizontal: 4, vertical: 6),
                                      child: Text(
                                        guildName,
                                        style: TextStyle(
                                          color: context.kaede.muted,
                                          fontWeight: FontWeight.w700,
                                        ),
                                      ),
                                    ),
                                    GridView.builder(
                                      shrinkWrap: true,
                                      physics: NeverScrollableScrollPhysics(),
                                      gridDelegate:
                                          SliverGridDelegateWithMaxCrossAxisExtent(
                                        maxCrossAxisExtent: 96,
                                        mainAxisExtent: 96,
                                        mainAxisSpacing: 6,
                                        crossAxisSpacing: 6,
                                      ),
                                      itemCount: stickers.length,
                                      itemBuilder: (context, stickerIndex) {
                                        final sticker = stickers[stickerIndex];
                                        return Tooltip(
                                          message: sticker.description ??
                                              sticker.name,
                                          child: InkWell(
                                            onTap: () {
                                              if (widget.onSelected
                                                  case final onSelected?) {
                                                onSelected(sticker);
                                              } else {
                                                Navigator.pop(context, sticker);
                                              }
                                            },
                                            borderRadius:
                                                BorderRadius.circular(10),
                                            child: Column(
                                              mainAxisAlignment:
                                                  MainAxisAlignment.center,
                                              children: [
                                                StickerImage(
                                                    sticker: sticker, size: 64),
                                                Text(
                                                  sticker.name,
                                                  maxLines: 1,
                                                  overflow:
                                                      TextOverflow.ellipsis,
                                                  style:
                                                      TextStyle(fontSize: 11),
                                                ),
                                              ],
                                            ),
                                          ),
                                        );
                                      },
                                    ),
                                  ],
                                ),
                              );
                            },
                          ),
          ),
        ],
      ),
    );
    if (widget.embedded) return content;
    return _KeyboardSafePickerSheet(maxHeight: 620, child: content);
  }
}

final class ComposerEmojiPicker extends StatefulWidget {
  const ComposerEmojiPicker({
    super.key,
    required this.loader,
    required this.channel,
    required this.categories,
    this.recent = const <String>[],
    this.semanticAction = 'Insert',
    this.canonicalizeReactions = false,
    this.embedded = false,
    this.onSelected,
  });

  final ComposerEmojiLoader loader;
  final KaedeChannel? channel;
  final Map<String, List<String>> categories;
  final List<String> recent;
  final String semanticAction;
  final bool canonicalizeReactions;
  final bool embedded;
  final ValueChanged<String>? onSelected;

  @override
  State<ComposerEmojiPicker> createState() => _ComposerEmojiPickerState();
}

final class _ComposerEmojiPickerState extends State<ComposerEmojiPicker> {
  final _search = TextEditingController();
  final _scroll = ScrollController();
  final _sectionOffsets = <String, double>{};
  List<ComposerCustomEmoji> _custom = const [];
  Object? _error;
  var _loading = true;
  String? _activeSection;

  @override
  void initState() {
    super.initState();
    _scroll.addListener(_trackSection);
    unawaited(_loadCustom());
  }

  void _trackSection() {
    if (!_scroll.hasClients || _search.text.isNotEmpty) return;
    String? active;
    for (final entry in _sectionOffsets.entries) {
      if (entry.value <= _scroll.offset + 40) active = entry.key;
    }
    if (active != _activeSection) setState(() => _activeSection = active);
  }

  void _jumpTo(String key) {
    setState(() => _search.clear());
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (!mounted || !_scroll.hasClients) return;
      _scroll.jumpTo((_sectionOffsets[key] ?? 0)
          .clamp(0.0, _scroll.position.maxScrollExtent));
      setState(() => _activeSection = key);
    });
  }

  Future<void> _loadCustom() async {
    setState(() {
      _loading = true;
      _error = null;
    });
    try {
      final response = await widget.loader();
      if (!mounted) return;
      setState(() {
        _custom = composerCustomEmojis(response, widget.channel);
        _loading = false;
      });
    } on Object catch (error) {
      if (!mounted) return;
      setState(() {
        _error = error;
        _loading = false;
      });
    }
  }

  @override
  void dispose() {
    _search.dispose();
    _scroll.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final content = Padding(
      padding: EdgeInsets.fromLTRB(12, 0, 12, 10),
      child: _KeyboardResponsivePickerBody(
        expandedBreakpoint: 170,
        compactBodyHeight: 200,
        header: [
          TextField(
            key: ValueKey('composer-emoji-search'),
            controller: _search,
            textInputAction: TextInputAction.search,
            decoration: InputDecoration(
              hintText: L10n.of(context).ui_search_emoji_e0cd28ef,
              prefixIcon: Icon(Icons.search_rounded),
              isDense: true,
            ),
            onChanged: (_) {
              setState(() {});
              if (_scroll.hasClients) _scroll.jumpTo(0);
            },
          ),
          SizedBox(height: 8),
        ],
        body: _buildChoices(context),
      ),
    );
    if (widget.embedded) return content;
    return _KeyboardSafePickerSheet(maxHeight: 560, child: content);
  }

  Widget _buildChoices(BuildContext context) {
    final query = _search.text.trim().toLowerCase();
    final customByToken = <String, ComposerCustomEmoji>{
      for (final emoji in _custom) emoji.token: emoji,
    };
    _ComposerEmojiChoice? choiceForValue(String value) {
      if (!widget.canonicalizeReactions) {
        final custom = customByToken[value];
        return custom == null
            ? _ComposerEmojiChoice.unicode(value)
            : _ComposerEmojiChoice.custom(custom);
      }
      final parsed = tryParseReactionEmoji(value);
      if (parsed == null) return null;
      final custom = customByToken[parsed.value];
      if (custom != null) return _ComposerEmojiChoice.custom(custom);
      return _ComposerEmojiChoice.reaction(parsed);
    }

    final sections = <({
      String key,
      String name,
      IconData icon,
      ComposerCustomEmoji? server,
      List<_ComposerEmojiChoice> choices
    })>[];
    void addSection(String key, String name, IconData icon,
        Iterable<_ComposerEmojiChoice> choices,
        [ComposerCustomEmoji? server]) {
      final seen = <String>{};
      final items = choices.where((choice) => seen.add(choice.value)).toList();
      if (items.isNotEmpty) {
        sections.add(
            (key: key, name: name, icon: icon, server: server, choices: items));
      }
    }

    addSection('recent', 'Recent', Icons.history_rounded,
        widget.recent.map(choiceForValue).whereType<_ComposerEmojiChoice>());
    final guilds = <String, List<ComposerCustomEmoji>>{};
    for (final emoji in _custom) {
      (guilds[emoji.guildRef?.wire ?? 'custom'] ??= []).add(emoji);
    }
    for (final entry in guilds.entries) {
      final server = entry.value.first;
      addSection(
          entry.key,
          server.guildName?.isNotEmpty == true
              ? server.guildName!
              : server.guildRef?.domain.value ?? 'Custom',
          Icons.emoji_emotions_outlined,
          entry.value.map(_ComposerEmojiChoice.custom),
          server);
    }
    const icons = <String, IconData>{
      'Smileys': Icons.emoji_emotions_outlined,
      'People': Icons.waving_hand_outlined,
      'Nature': Icons.pets_outlined,
      'Food': Icons.restaurant_outlined,
      'Activities': Icons.sports_esports_outlined,
      'Symbols': Icons.favorite_border_rounded,
    };
    for (final entry in widget.categories.entries) {
      if (entry.key == 'Recent') continue;
      addSection(
          'category:${entry.key}',
          entry.key,
          icons[entry.key] ?? Icons.tag_rounded,
          entry.value.map(choiceForValue).whereType<_ComposerEmojiChoice>());
    }
    final visible = sections
        .map((section) => (
              key: section.key,
              name: section.name,
              choices: section.choices
                  .where((choice) =>
                      query.isEmpty ||
                      choice.label.toLowerCase().contains(query) ||
                      section.name.toLowerCase().contains(query))
                  .toList(),
            ))
        .where((section) => section.choices.isNotEmpty)
        .toList();

    return LayoutBuilder(builder: (context, constraints) {
      final columns = max(1, (constraints.maxWidth / 52).floor());
      final cellSize = (constraints.maxWidth - (columns - 1) * 4) / columns;
      _sectionOffsets.clear();
      var offset = 0.0;
      for (final section in visible) {
        _sectionOffsets[section.key] = offset;
        final rows = (section.choices.length / columns).ceil();
        offset += 40 + rows * (cellSize + 4) - 4 + 12;
      }
      return Column(children: [
        Expanded(
            child: CustomScrollView(
          key: ValueKey('composer-emoji-grid'),
          controller: _scroll,
          keyboardDismissBehavior: ScrollViewKeyboardDismissBehavior.onDrag,
          slivers: [
            for (final section in visible) ...[
              SliverToBoxAdapter(
                  child: SizedBox(
                height: 40,
                child: Align(
                    alignment: Alignment.centerLeft,
                    child: Text(section.name,
                        maxLines: 1,
                        overflow: TextOverflow.ellipsis,
                        style: Theme.of(context).textTheme.labelLarge)),
              )),
              SliverPadding(
                  padding: EdgeInsets.only(bottom: 12),
                  sliver: SliverGrid(
                    gridDelegate: SliverGridDelegateWithFixedCrossAxisCount(
                        crossAxisCount: columns,
                        mainAxisSpacing: 4,
                        crossAxisSpacing: 4),
                    delegate: SliverChildBuilderDelegate((context, index) {
                      final choice = section.choices[index];
                      return Semantics(
                        button: true,
                        label: L10n.of(context).ui_value0_value1_c1a3651c(
                            widget.semanticAction, choice.label),
                        child: ExcludeSemantics(
                            child: Tooltip(
                          message: choice.label,
                          child: InkWell(
                            onTap: () {
                              if (widget.onSelected case final onSelected?) {
                                onSelected(choice.value);
                              } else {
                                Navigator.pop(context, choice.value);
                              }
                            },
                            borderRadius: BorderRadius.circular(10),
                            child: Center(
                              child: FittedBox(
                                fit: BoxFit.scaleDown,
                                child: choice.build(),
                              ),
                            ),
                          ),
                        )),
                      );
                    }, childCount: section.choices.length),
                  )),
            ],
            if (_loading)
              SliverToBoxAdapter(
                  child: Padding(
                      padding: EdgeInsets.all(16),
                      child: Center(
                          child: CircularProgressIndicator(strokeWidth: 2))))
            else if (_error case final error?)
              SliverToBoxAdapter(
                  child: _PickerError(
                message: userFacingError(error,
                    summary: L10n.of(context).ui_could_not_load_emoji_a6afbb2f),
                onRetry: _loadCustom,
              ))
            else if (visible.isEmpty)
              SliverToBoxAdapter(
                  child: Padding(
                      padding: EdgeInsets.all(16),
                      child: Text(L10n.of(context).ui_no_emoji_found_eb9b8066,
                          textAlign: TextAlign.center))),
            if (visible.isNotEmpty && !_loading && _error == null)
              SliverToBoxAdapter(
                  child: SizedBox(
                      height: max(
                          0.0,
                          constraints.maxHeight -
                              57 -
                              (offset - _sectionOffsets[visible.last.key]!)))),
          ],
        )),
        Divider(height: 1),
        SizedBox(
            height: 56,
            child: ListView.separated(
              key: ValueKey('composer-emoji-sections'),
              scrollDirection: Axis.horizontal,
              padding: EdgeInsets.symmetric(vertical: 6),
              itemCount: sections.length,
              separatorBuilder: (_, __) => SizedBox(width: 6),
              itemBuilder: (context, index) {
                final section = sections[index];
                final selected = query.isEmpty &&
                    (_activeSection ?? sections.first.key) == section.key;
                final server = section.server;
                final iconUri = server?.guildRef == null
                    ? null
                    : publicAssetUri(
                        server!.guildRef!.domain, server.guildIconHash,
                        variant: 'thumbnail_128');
                final fallback = server == null
                    ? Icon(section.icon)
                    : Text(
                        section.name.characters
                            .take(2)
                            .toString()
                            .toUpperCase(),
                        style: Theme.of(context).textTheme.labelMedium);
                return Semantics(
                    selected: selected,
                    child: Tooltip(
                      message: section.name,
                      child: SizedBox(
                          width: 44,
                          child: IconButton(
                            key: ValueKey('emoji-section-${section.key}'),
                            onPressed: () => _jumpTo(section.key),
                            style: IconButton.styleFrom(
                              padding: EdgeInsets.all(5),
                              backgroundColor: selected
                                  ? Theme.of(context)
                                      .colorScheme
                                      .secondaryContainer
                                  : null,
                              shape: RoundedRectangleBorder(
                                  borderRadius: BorderRadius.circular(12)),
                            ),
                            icon: iconUri == null
                                ? fallback
                                : ClipRRect(
                                    borderRadius: BorderRadius.circular(8),
                                    child: CachedNetworkImage(
                                        imageUrl: iconUri.toString(),
                                        width: 34,
                                        height: 34,
                                        fit: BoxFit.cover,
                                        errorWidget: (_, __, ___) => fallback),
                                  ),
                          )),
                    ));
              },
            )),
      ]);
    });
  }
}

final class _ComposerEmojiChoice {
  const _ComposerEmojiChoice._({
    required this.value,
    required this.label,
    this.emoji,
    this.customEmoji,
    this.reactionEmoji,
  });

  factory _ComposerEmojiChoice.unicode(String emoji) =>
      _ComposerEmojiChoice._(value: emoji, label: emoji, emoji: emoji);

  factory _ComposerEmojiChoice.custom(ComposerCustomEmoji emoji) =>
      _ComposerEmojiChoice._(
        value: emoji.token,
        label: L10n.current.ui_value0_2397634a((emoji.name).toString()),
        customEmoji: emoji,
      );

  factory _ComposerEmojiChoice.reaction(ReactionEmoji emoji) =>
      _ComposerEmojiChoice._(
        value: emoji.value,
        label: emoji.label,
        reactionEmoji: emoji,
      );

  final String value;
  final String label;
  final String? emoji;
  final ComposerCustomEmoji? customEmoji;
  final ReactionEmoji? reactionEmoji;

  Widget build() {
    if (customEmoji case final custom?) {
      return CustomEmojiImage(
        ref: custom.ref,
        label: label,
        size: 40,
      );
    }
    if (reactionEmoji != null) {
      return ReactionEmojiGlyph(emoji: value, size: 40);
    }
    return Text(emoji!, style: TextStyle(fontSize: 32));
  }
}

final class ComposerGifPicker extends StatefulWidget {
  const ComposerGifPicker({
    super.key,
    required this.loader,
    this.uploadUser,
    this.repository,
    this.embedded = false,
    this.onSelected,
  });

  final EntityRef? uploadUser;
  final KaedeRepository? repository;
  final ComposerGifLoader loader;
  final bool embedded;
  final ValueChanged<ComposerGif>? onSelected;

  @override
  State<ComposerGifPicker> createState() => _ComposerGifPickerState();
}

final class _ComposerGifPickerState extends State<ComposerGifPicker> {
  final _search = TextEditingController();
  final _scroll = ScrollController();
  final _items = <ComposerGif>[];
  List<KaedeAttachment> _uploads = const [];
  final _previews = <EntityRef, Future<List<int>>>{};
  bool _removing = false;
  List<ComposerGif> _favorites = const [];
  Timer? _debounce;
  Object? _error;
  int? _nextPage;
  var _generation = 0;
  var _loading = true;
  var _loadingMore = false;
  var _searchPending = false;

  @override
  void initState() {
    super.initState();
    _scroll.addListener(_loadNearEnd);
    unawaited(_loadFavorites());
    unawaited(_load(page: 1, append: false));
  }

  void _loadNearEnd() {
    if (!mounted || !_scroll.hasClients || _error != null) return;
    if (_scroll.position.extentAfter <= 200 && _nextPage != null) {
      unawaited(_load(page: _nextPage!, append: true));
    }
  }

  Future<void> _loadFavorites() async {
    final favorites = await loadComposerGifFavorites();
    final user = widget.repository == null ? null : widget.uploadUser;
    final uploads =
        user == null ? const <KaedeAttachment>[] : await loadGifUploads(user);
    if (mounted) {
      setState(() {
        _favorites = favorites;
        _uploads = uploads;
      });
    }
  }

  Future<void> _toggleFavorite(ComposerGif gif) async {
    final favorites = await toggleComposerGifFavorite(gif);
    if (mounted) setState(() => _favorites = favorites);
  }

  bool _favorite(ComposerGif gif) => _favorites.any(
      (item) => item.id == gif.id || item.url.toString() == gif.url.toString());

  List<ComposerGif> get _visibleItems {
    final query = _search.text.trim().toLowerCase();
    final preferred = query.isEmpty
        ? _favorites
        : _favorites.where((item) => item.title.toLowerCase().contains(query));
    final seen = <String>{};
    return <ComposerGif>[
      for (final gif in [...preferred, ..._items])
        if (seen.add(gif.url.toString())) gif,
    ];
  }

  void _queryChanged(String _) {
    _debounce?.cancel();
    _generation += 1;
    setState(() {
      _searchPending = true;
      _loadingMore = false;
      _error = null;
    });
    _debounce = Timer(Duration(milliseconds: 300), () {
      if (mounted) unawaited(_load(page: 1, append: false));
    });
  }

  Future<void> _load({required int page, required bool append}) async {
    if (append && (_loading || _loadingMore || _searchPending)) return;
    final request = ++_generation;
    setState(() {
      _searchPending = false;
      if (append) {
        _loadingMore = true;
      } else {
        _loading = true;
        _items.clear();
        _nextPage = null;
      }
      _error = null;
    });
    try {
      final query = _search.text.trim();
      final response = await widget.loader(
        query: query.isEmpty ? null : query,
        page: page,
      );
      final result = ComposerGifPage.fromJson(response);
      if (!mounted || request != _generation) return;
      setState(() {
        if (!append) _items.clear();
        final known = _items.map((item) => item.id).toSet();
        _items.addAll(result.items.where((item) => known.add(item.id)));
        _nextPage = result.nextPage;
        _loading = false;
        _loadingMore = false;
      });
    } on Object catch (error) {
      if (!mounted || request != _generation) return;
      setState(() {
        _error = error;
        _loading = false;
        _loadingMore = false;
      });
    }
  }

  @override
  void dispose() {
    _debounce?.cancel();
    _search.dispose();
    _scroll.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    WidgetsBinding.instance.addPostFrameCallback((_) => _loadNearEnd());
    final content = Padding(
      padding: EdgeInsets.fromLTRB(12, 0, 12, 8),
      child: _KeyboardResponsivePickerBody(
        expandedBreakpoint: 160,
        compactBodyHeight: 180,
        header: [
          TextField(
            key: ValueKey('composer-gif-search'),
            controller: _search,
            textInputAction: TextInputAction.search,
            decoration: InputDecoration(
              hintText: L10n.of(context).ui_search_klipy_76a0ca14,
              prefixIcon: Icon(Icons.search_rounded),
              isDense: true,
            ),
            onChanged: _queryChanged,
            onSubmitted: (_) {
              _debounce?.cancel();
              unawaited(_load(page: 1, append: false));
            },
          ),
          if (_searchPending || (_loading && _items.isNotEmpty))
            LinearProgressIndicator(minHeight: 2),
          SizedBox(height: 8),
        ],
        body: _buildResults(),
        footer: [
          SizedBox(height: 5),
          Text(
            L10n.of(context).ui_powered_by_klipy_90677a11,
            textAlign: TextAlign.center,
            style: TextStyle(color: context.kaede.muted, fontSize: 11),
          ),
        ],
      ),
    );
    if (widget.embedded) return content;
    return _KeyboardSafePickerSheet(maxHeight: 620, child: content);
  }

  Widget _uploadedGif(KaedeAttachment file) {
    final ref = file.ref;
    final preview = _previews.putIfAbsent(
        ref,
        () => widget.repository!.mediaBytes(
            ref, '/media/${ref.domain.value}/${ref.id.value}/thumbnail_512'));
    return ClipRRect(
      key: ValueKey(ref),
      borderRadius: BorderRadius.circular(12),
      child: Stack(fit: StackFit.expand, children: [
        Tooltip(
            message: file.filename,
            child: InkWell(
              onTap: () =>
                  Navigator.pop(context, ComposerUploadSelection(file)),
              child: FutureBuilder<List<int>>(
                  future: preview,
                  builder: (context, snapshot) {
                    if (snapshot.hasError) {
                      return Icon(Icons.broken_image_outlined);
                    }
                    final bytes = snapshot.data;
                    if (bytes == null) {
                      return Center(
                          child: CircularProgressIndicator(strokeWidth: 2));
                    }
                    return Image.memory(Uint8List.fromList(bytes),
                        fit: BoxFit.cover);
                  }),
            )),
        Positioned(
            right: 5,
            top: 5,
            child: IconButton.filledTonal(
              tooltip: L10n.of(context).ui_remove_from_favorites_c23fbb86,
              icon: Icon(Icons.star_rounded),
              onPressed: _removing
                  ? null
                  : () async {
                      setState(() => _removing = true);
                      try {
                        final uploads =
                            await toggleGifUpload(widget.uploadUser!, file);
                        if (mounted) setState(() => _uploads = uploads);
                      } finally {
                        if (mounted) setState(() => _removing = false);
                      }
                    },
            )),
      ]),
    );
  }

  Widget _buildResults() {
    final query = _search.text.trim().toLowerCase();
    final uploads = _uploads
        .where((file) => file.filename.toLowerCase().contains(query))
        .toList();
    if (_loading && _items.isEmpty && _favorites.isEmpty && uploads.isEmpty) {
      return _PickerStatus(
        icon: CircularProgressIndicator(strokeWidth: 2),
        message: L10n.of(context).ui_loading_gifs_4743aa06,
      );
    }
    if (_error case final error?
        when _items.isEmpty && _favorites.isEmpty && uploads.isEmpty) {
      return _PickerError(
        message: userFacingError(error,
            summary: L10n.of(context).ui_could_not_load_gifs_455c0ad0),
        onRetry: () => _load(page: 1, append: false),
      );
    }
    final visible = _visibleItems;
    if (visible.isEmpty && uploads.isEmpty) {
      return _PickerStatus(
        icon: Icon(Icons.gif_box_outlined),
        message: L10n.of(context).ui_no_gifs_found_try_another_search_ad99352d,
      );
    }
    return Column(
      children: [
        Expanded(
          child: LayoutBuilder(builder: (context, constraints) {
            final columns = constraints.maxWidth >= 520 ? 3 : 2;
            return GridView.builder(
              key: ValueKey('composer-gif-grid'),
              controller: _scroll,
              keyboardDismissBehavior: ScrollViewKeyboardDismissBehavior.onDrag,
              gridDelegate: SliverGridDelegateWithFixedCrossAxisCount(
                crossAxisCount: columns,
                mainAxisSpacing: 8,
                crossAxisSpacing: 8,
                childAspectRatio: 1.18,
              ),
              itemCount: uploads.length + visible.length,
              itemBuilder: (context, index) {
                if (index < uploads.length) return _uploadedGif(uploads[index]);
                final gif = visible[index - uploads.length];
                return Semantics(
                  button: true,
                  label: L10n.of(context)
                      .ui_send_gif_value0_34380e6a((gif.title).toString()),
                  child: ExcludeSemantics(
                    child: Tooltip(
                      message: gif.title,
                      child: InkWell(
                        onTap: () {
                          if (widget.onSelected case final onSelected?) {
                            onSelected(gif);
                          } else {
                            Navigator.pop(context, gif);
                          }
                        },
                        borderRadius: BorderRadius.circular(12),
                        child: ClipRRect(
                          borderRadius: BorderRadius.circular(12),
                          child: ColoredBox(
                            color: context.kaede.raised,
                            child: Stack(
                              fit: StackFit.expand,
                              children: [
                                CachedNetworkImage(
                                  imageUrl: gif.previewUrl.toString(),
                                  fit: BoxFit.cover,
                                  placeholder: (_, __) => Center(
                                    child: CircularProgressIndicator(
                                        strokeWidth: 2),
                                  ),
                                  errorWidget: (_, __, ___) => Center(
                                    child: Icon(Icons.broken_image_outlined),
                                  ),
                                ),
                                Positioned(
                                  right: 5,
                                  top: 5,
                                  child: IconButton.filledTonal(
                                    tooltip: _favorite(gif)
                                        ? L10n.of(context)
                                            .ui_remove_from_favorites_c23fbb86
                                        : L10n.of(context)
                                            .ui_add_to_favorites_09c13814,
                                    onPressed: () => _toggleFavorite(gif),
                                    icon: Icon(_favorite(gif)
                                        ? Icons.star_rounded
                                        : Icons.star_border_rounded),
                                  ),
                                ),
                              ],
                            ),
                          ),
                        ),
                      ),
                    ),
                  ),
                );
              },
            );
          }),
        ),
        if (_error case final error?) ...[
          SizedBox(height: 6),
          Text(
            userFacingError(error,
                summary: L10n.of(context).ui_could_not_load_more_gifs_af329f75),
            textAlign: TextAlign.center,
            maxLines: 2,
            overflow: TextOverflow.ellipsis,
            style: TextStyle(color: context.kaede.danger, fontSize: 12),
          ),
        ],
        if (_loadingMore)
          Padding(
            padding: EdgeInsets.all(10),
            child: SizedBox.square(
              dimension: 22,
              child: CircularProgressIndicator(strokeWidth: 2),
            ),
          )
        else if (_error != null)
          ActionButton(
            kind: ActionButtonKind.text,
            key: ValueKey('composer-gif-load-more'),
            onPressed: () =>
                _load(page: _nextPage ?? 1, append: _nextPage != null),
            icon: Icon(Icons.expand_more_rounded),
            label: Text(L10n.of(context).ui_try_again_213e90fa),
          ),
      ],
    );
  }
}

final class _KeyboardResponsivePickerBody extends StatelessWidget {
  const _KeyboardResponsivePickerBody({
    required this.expandedBreakpoint,
    required this.compactBodyHeight,
    required this.header,
    required this.body,
    this.footer = const <Widget>[],
  });

  final double expandedBreakpoint;
  final double compactBodyHeight;
  final List<Widget> header;
  final Widget body;
  final List<Widget> footer;

  @override
  Widget build(BuildContext context) => LayoutBuilder(
        builder: (context, constraints) {
          if (constraints.maxHeight >= expandedBreakpoint) {
            return Column(
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: [
                ...header,
                Expanded(child: body),
                ...footer,
              ],
            );
          }
          return ListView(
            key: ValueKey('composer-picker-compact-scroll'),
            keyboardDismissBehavior: ScrollViewKeyboardDismissBehavior.onDrag,
            children: [
              ...header,
              SizedBox(height: compactBodyHeight, child: body),
              ...footer,
            ],
          );
        },
      );
}

final class _KeyboardSafePickerSheet extends StatelessWidget {
  const _KeyboardSafePickerSheet({
    required this.maxHeight,
    required this.child,
  });

  final double maxHeight;
  final Widget child;

  @override
  Widget build(BuildContext context) {
    final media = MediaQuery.of(context);
    final usableHeight = max(
      0.0,
      media.size.height -
          media.padding.top -
          media.padding.bottom -
          media.viewInsets.bottom -
          12,
    );
    return AnimatedPadding(
      duration: Duration(milliseconds: 180),
      curve: Curves.easeOutCubic,
      padding: EdgeInsets.only(bottom: media.viewInsets.bottom),
      child: SizedBox(
        height: min(maxHeight, usableHeight),
        child: SafeArea(top: false, child: child),
      ),
    );
  }
}

final class _PickerStatus extends StatelessWidget {
  const _PickerStatus({required this.icon, required this.message});

  final Widget icon;
  final String message;

  @override
  Widget build(BuildContext context) => Center(
        child: Padding(
          padding: EdgeInsets.all(20),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              SizedBox.square(dimension: 28, child: Center(child: icon)),
              SizedBox(height: 10),
              Text(
                message,
                textAlign: TextAlign.center,
                style: TextStyle(color: context.kaede.muted),
              ),
            ],
          ),
        ),
      );
}

final class _PickerError extends StatelessWidget {
  const _PickerError({required this.message, required this.onRetry});

  final String message;
  final Future<void> Function() onRetry;

  @override
  Widget build(BuildContext context) => Center(
        child: Padding(
          padding: EdgeInsets.all(20),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              Icon(Icons.cloud_off_outlined, color: context.kaede.danger),
              SizedBox(height: 10),
              Text(message, textAlign: TextAlign.center),
              SizedBox(height: 8),
              ActionButton(
                kind: ActionButtonKind.outlined,
                onPressed: () => unawaited(onRetry()),
                icon: Icon(Icons.refresh_rounded),
                label: Text(L10n.of(context).ui_retry_8036af59),
              ),
            ],
          ),
        ),
      );
}
