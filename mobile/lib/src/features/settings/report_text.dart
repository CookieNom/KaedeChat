import 'package:cached_network_image/cached_network_image.dart';
import 'package:flutter/material.dart';
import 'package:kaede_mobile/src/api/media_urls.dart';
import 'package:kaede_mobile/src/core/refs.dart';
import 'package:kaede_mobile/src/domain/reaction_emoji.dart';
import 'package:kaede_mobile/src/l10n/language_controller.dart';

final _custom = RegExp(
  r'<a?:[A-Za-z0-9_]{2,32}:[1-9][0-9]{0,18}@[A-Za-z0-9.-]{1,253}>',
);
final _emoji = RegExp(
    r'[\p{Extended_Pictographic}\p{Regional_Indicator}\u20e3]',
    unicode: true);

class ReportText extends StatelessWidget {
  const ReportText(
      {required this.content,
      required this.emojis,
      required this.localDomain,
      super.key});

  final Domain localDomain;
  final String content;
  final Object? emojis;

  @override
  Widget build(BuildContext context) {
    final catalog = emojis;
    final spans = <InlineSpan>[];
    void addText(String text) {
      var start = 0;
      var offset = 0;
      if (_emoji.hasMatch(text)) {
        for (final glyph in text.characters) {
          if (_emoji.hasMatch(glyph)) {
            if (offset > start) {
              spans.add(TextSpan(text: text.substring(start, offset)));
            }
            spans.add(_button(context, glyph, glyph, null, null));
            start = offset + glyph.length;
          }
          offset += glyph.length;
        }
      }
      if (start < text.length) spans.add(TextSpan(text: text.substring(start)));
    }

    var start = 0;
    for (final match in _custom.allMatches(content)) {
      final token = match.group(0)!;
      final emoji = tryParseReactionEmoji(token);
      if (emoji == null) continue;
      addText(content.substring(start, match.start));
      final Object? snapshot =
          catalog is Map ? catalog[emoji.customRef!.wire] : null;
      spans.add(_button(context, token, emoji.label, emoji,
          snapshot is Map ? Map<String, Object?>.from(snapshot) : null));
      start = match.end;
    }
    addText(content.substring(start));
    return SelectionArea(child: Text.rich(TextSpan(children: spans)));
  }

  WidgetSpan _button(BuildContext context, String token, String label,
      ReactionEmoji? emoji, Map<String, Object?>? snapshot) {
    final ref = emoji?.customRef;
    // A report must never disclose the moderator's address to another server.
    final url = ref != null && snapshot?['available'] == true
        ? profileEmojiUrl(localDomain, ref)
        : null;
    final strings = L10n.of(context);
    return WidgetSpan(
      alignment: PlaceholderAlignment.middle,
      child: ActionChip(
        avatar: url == null
            ? null
            : CachedNetworkImage(
                imageUrl: url.toString(),
                fit: BoxFit.contain,
                errorWidget: (_, __, ___) =>
                    const Icon(Icons.broken_image_outlined, size: 18)),
        label: Text(label, overflow: TextOverflow.ellipsis),
        onPressed: () async {
          await showModalBottomSheet<void>(
            context: context,
            showDragHandle: true,
            builder: (context) => SafeArea(
                child: SingleChildScrollView(
              padding: const EdgeInsets.fromLTRB(24, 0, 24, 24),
              child: Column(
                  crossAxisAlignment: CrossAxisAlignment.stretch,
                  children: [
                    if (ref == null) ...[
                      Text(token,
                          style: Theme.of(context).textTheme.displayMedium),
                      const Text('Unicode'),
                      SelectableText(token.runes
                          .map((rune) =>
                              'U+${rune.toRadixString(16).toUpperCase().padLeft(4, "0")}')
                          .join(' ')),
                    ] else ...[
                      if (url != null)
                        CachedNetworkImage(
                            imageUrl: url.toString(),
                            height: 80,
                            fit: BoxFit.contain,
                            errorWidget: (_, __, ___) =>
                                Text(strings.reports_emoji_preview))
                      else
                        Text(strings.reports_emoji_preview),
                      const SizedBox(height: 12),
                      Text((snapshot?['animated'] as bool? ?? emoji!.animated)
                          ? strings.reports_emoji_animated
                          : strings.reports_emoji_still),
                      Text(snapshot == null ? label : ':${snapshot['name']}:',
                          style: Theme.of(context).textTheme.titleMedium),
                      SelectableText(ref.wire),
                      const Divider(height: 24),
                      if (snapshot == null)
                        Text(strings.reports_emoji_unknown)
                      else ...[
                        Text(snapshot['source_type'] == 'guild'
                            ? strings.reports_emoji_server
                            : strings.reports_emoji_app),
                        Text('${snapshot['source_name']}',
                            style: Theme.of(context).textTheme.titleMedium),
                        SelectableText('${snapshot['source_ref']}'),
                      ],
                      const Divider(height: 24),
                      Text(strings.reports_emoji_original),
                      SelectableText(token),
                    ]
                  ]),
            )),
          );
        },
      ),
    );
  }
}
