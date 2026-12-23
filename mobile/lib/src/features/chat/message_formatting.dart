import 'package:flutter/material.dart';
import 'package:flutter_markdown/flutter_markdown.dart';
import 'package:markdown/markdown.dart' as md;

// Register custom inline styles on the merged sheet used by flutter_markdown.
// Visiting the children normally preserves links, mentions and nested emphasis.
final class _StyledElement extends md.Element {
  _StyledElement(super.tag, super.children, this.style);

  final TextStyle style;

  @override
  void accept(md.NodeVisitor visitor) {
    if (visitor is MarkdownBuilder) {
      visitor.styleSheet.styles[tag] = style;
    }
    super.accept(visitor);
  }
}

final class MessageUnderlineSyntax extends md.DelimiterSyntax {
  MessageUnderlineSyntax()
      : super(
          '_+',
          requiresDelimiterRun: true,
          startCharacter: 0x5f,
          tags: [md.DelimiterTag('em', 1), md.DelimiterTag('u', 2)],
        );

  @override
  Iterable<md.Node> close(
    md.InlineParser parser,
    md.Delimiter opener,
    md.Delimiter closer, {
    required String tag,
    required List<md.Node> Function() getChildren,
  }) {
    return [
      if (tag == 'u')
        _StyledElement(
          tag,
          getChildren(),
          const TextStyle(decoration: TextDecoration.underline),
        )
      else
        md.Element(tag, getChildren()),
    ];
  }
}

final class MessageSubtextSyntax extends md.BlockSyntax {
  MessageSubtextSyntax(this.color);

  final Color color;
  @override
  final pattern = RegExp(r'^-#[ \t]+(.+)$');

  @override
  md.Node parse(md.BlockParser parser) {
    final text = pattern.firstMatch(parser.current.content)![1]!;
    parser.advance();
    return md.Element('p', [
      _StyledElement(
          'small',
          [
            md.UnparsedContent(text),
          ],
          TextStyle(color: color, fontSize: 13)),
    ]);
  }
}

final class MessageQuoteSyntax extends md.BlockquoteSyntax {
  @override
  final pattern = RegExp(r'^(>>>|>)[ \t]');

  @override
  List<md.Line> parseChildLines(md.BlockParser parser) {
    final rest = parser.current.content.startsWith('>>>');
    final lines = <md.Line>[];
    while (!parser.isDone) {
      final line = parser.current.content;
      if (rest && lines.isNotEmpty) {
        lines.add(parser.current);
      } else {
        final match = pattern.firstMatch(line);
        if (match == null || (!rest && match[1] == '>>>')) break;
        lines.add(md.Line(line.substring(match.end)));
      }
      parser.advance();
    }
    return lines;
  }
}

final _draftLink = RegExp(
  r'(?<!!)\[((?:\\.|[^\[\]\\\n])+)\]\((https?://(?:[^\s()<>]|\([^()\s]*\))+)\)',
  caseSensitive: false,
);

typedef MessageLinkSelection = ({int start, int end, String label, String url});

MessageLinkSelection? selectedMessageLink(TextEditingValue value) {
  final selection = value.selection;
  if (!selection.isValid || selection.isCollapsed) return null;
  final text = value.text;
  final selected = selection.textInside(text);
  if (selected.trim().isEmpty) return null;
  final start = selection.start + selected.length - selected.trimLeft().length;
  final end = selection.end - selected.length + selected.trimRight().length;
  for (final match in _draftLink.allMatches(text)) {
    if (match.start <= start && end <= match.end) {
      return (
        start: match.start,
        end: match.end,
        label:
            match[1]!.replaceAllMapped(RegExp(r'\\([\\\[\]])'), (m) => m[1]!),
        url: match[2]!
      );
    }
    if (start < match.end && end > match.start) return null;
  }
  if (selected.trim().contains('\n') || (start > 0 && text[start - 1] == '!')) {
    return null;
  }
  return (start: start, end: end, label: selected.trim(), url: '');
}

String? formatMessageLink(String label, String address) {
  final url = address.trim();
  final text = label.trim();
  final uri = Uri.tryParse(url);
  if (text.isEmpty ||
      text.contains('\n') ||
      uri == null ||
      !{'https', 'http'}.contains(uri.scheme) ||
      uri.host.isEmpty ||
      uri.userInfo.isNotEmpty ||
      RegExp(r'[\s<>\\]').hasMatch(url)) {
    return null;
  }
  final destination = url.replaceAll('(', '%28').replaceAll(')', '%29');
  final escaped =
      text.replaceAllMapped(RegExp(r'[\\\[\]]'), (m) => '\\${m[0]}');
  return '[$escaped]($destination)';
}

TextEditingValue formatMessageSelection(TextEditingValue value, String marker) {
  final selection = value.selection;
  if (!selection.isValid || selection.isCollapsed) return value;
  final text = value.text;
  final selected = selection.textInside(text);
  if (selected.trim().isEmpty) return value;
  final start = selection.start + selected.length - selected.trimLeft().length;
  final end = selection.end - selected.length + selected.trimRight().length;
  if (marker == '>') {
    final from = text.substring(0, start).lastIndexOf('\n') + 1;
    final lines = text.substring(from, end).split('\n');
    final remove = lines.every((line) => line.startsWith('> '));
    final result =
        lines.map((line) => remove ? line.substring(2) : '> $line').join('\n');
    return TextEditingValue(
      text: text.replaceRange(from, end, result),
      selection: TextSelection(
        baseOffset: remove ? (start - from < 2 ? from : start - 2) : start + 2,
        extentOffset: from + result.length,
      ),
    );
  }
  final content = selected.trim();
  var open = marker;
  var close = marker;
  if (marker == '`') {
    for (final run in RegExp(r'`+').allMatches(content)) {
      if (run[0]!.length >= open.length) open = '${run[0]}`';
    }
    close = open;
    if (content.contains('\n')) {
      final fence = open.padRight(3, '`');
      open = '$fence\n';
      close = '\n$fence';
    }
  }
  var left = start;
  var right = end;
  while (left > 0 && right < text.length) {
    final wrapper = [
      if (marker == '`') (open, close),
      ('**', '**'),
      ('*', '*'),
      ('__', '__'),
      ('_', '_'),
      ('~~', '~~'),
      ('||', '||'),
      ('`', '`'),
    ]
        .where(
          (pair) =>
              left >= pair.$1.length &&
              text.startsWith(pair.$1, left - pair.$1.length) &&
              text.startsWith(pair.$2, right),
        )
        .firstOrNull;
    if (wrapper == null) break;
    final (before, after) = wrapper;
    if (before == open || (marker == '*' && before == '_')) {
      return TextEditingValue(
        text: text.replaceRange(
          left - before.length,
          right + after.length,
          text.substring(left, right),
        ),
        selection: TextSelection(
          baseOffset: start - before.length,
          extentOffset: end - before.length,
        ),
      );
    }
    left -= before.length;
    right += after.length;
  }
  return TextEditingValue(
    text: text.replaceRange(start, end, '$open$content$close'),
    selection: TextSelection(
      baseOffset: start + open.length,
      extentOffset: end + open.length,
    ),
  );
}

// Keep block prefixes inside the cover when markdown splits paragraphs.
final _protectedText =
    RegExp(r'\\[^\n]|(`+)[\s\S]*?\1(?!`)|\|\|([^|][\s\S]*?)\|\|');

String coverSpoilerLines(String content) =>
    content.replaceAllMapped(_protectedText, (match) {
      final body = match[2];
      return body == null
          ? match[0]!
          : body
              .split(RegExp(r'\r?\n'))
              .map((line) => line.isEmpty ? '' : '||$line||')
              .join('\n');
    });

String expandSpoilerCommand(String content) => content.replaceFirstMapped(
        RegExp(r'^\s*/spoiler\s+([\s\S]+)$', caseSensitive: false), (m) {
      final body = m[1]!
          .replaceAll(RegExp(r'\|(?=\|)'), '|\u200b')
          .replaceAll(RegExp(r'^\|', multiLine: true), '\u200b|')
          .replaceAll(RegExp(r'\|$', multiLine: true), '|\u200b');
      return '||$body||';
    });

final class ChatLiteralLine extends md.BlockSyntax {
  @override
  final pattern = RegExp(
      r'^(?:#{4,}\s| {1,3}#|>(?!>> | )|(?:-{3,}|\*{3,}|_{3,}|={2,})\s*$)');
  @override
  md.Node parse(md.BlockParser parser) {
    final line = parser.current.content;
    parser.advance();
    return md.Element('p', [md.UnparsedContent(line)]);
  }
}

final chatExtensions = md.ExtensionSet([
  const md.FencedCodeBlockSyntax()
], [
  md.DelimiterSyntax('~~',
      requiresDelimiterRun: true,
      allowIntraWord: true,
      tags: [md.DelimiterTag('del', 2)]),
  md.AutolinkExtensionSyntax(),
]);

// Preserve every source offset so keyboard composition, drafts, paste and
// selection continue to use the same plain-text editing value.
final class MessageEditingController extends TextEditingController {
  MessageEditingController({super.text});
  static final _markup = RegExp(
      r'\\.|(`{1,3}|\|\||\*{1,3}|__?|~~)(?=\S)(.+?)(?<!\s)\1|^(#{1,3} |-# |>>> |> )(.+)$|'
      '${_draftLink.pattern}',
      caseSensitive: false,
      multiLine: true);

  @override
  TextSpan buildTextSpan(
      {required BuildContext context,
      TextStyle? style,
      required bool withComposing}) {
    if (withComposing &&
        value.composing.isValid &&
        !value.composing.isCollapsed) {
      return super.buildTextSpan(
          context: context, style: style, withComposing: withComposing);
    }
    final theme = Theme.of(context).colorScheme;
    final children = <TextSpan>[];
    void append(String source, TextStyle current, int offset, int depth) {
      var cursor = 0;
      if (depth < 6) {
        for (final match in _markup.allMatches(source)) {
          final marker = match[1] ?? match[3];
          if (match[5] != null) {
            children
                .add(TextSpan(text: source.substring(cursor, match.start + 1)));
            children.add(TextSpan(
                text: match[5],
                style: TextStyle(
                    color: theme.primary,
                    decoration: TextDecoration.underline)));
            children.add(TextSpan(text: '](${match[6]})'));
            cursor = match.end;
            continue;
          }
          if (marker == null) continue;
          final body = (match[2] ?? match[4])!;
          final active = selection.start <= offset + match.end &&
              selection.end >= offset + match.start;
          final delimiter = TextSpan(
              text: marker,
              style: TextStyle(
                  color: active ? theme.onSurfaceVariant : Colors.transparent,
                  fontSize: active ? null : 0.01));
          children.add(TextSpan(
              text: source.substring(cursor, match.start), style: current));
          children.add(delimiter);
          final code = marker.startsWith('`');
          final decorated = current.merge(TextStyle(
              fontWeight:
                  marker == '**' || marker == '***' || marker.startsWith('#')
                      ? FontWeight.bold
                      : null,
              fontStyle: marker == '*' || marker == '_' || marker == '***'
                  ? FontStyle.italic
                  : null,
              decoration: marker == '__'
                  ? TextDecoration.underline
                  : marker == '~~'
                      ? TextDecoration.lineThrough
                      : null,
              fontFamily: code ? 'monospace' : null,
              backgroundColor:
                  code || marker == '||' ? theme.surfaceContainerHighest : null,
              color: marker == '-# ' || marker.startsWith('>')
                  ? theme.onSurfaceVariant
                  : null,
              fontSize: marker == '-# ' ? 13 : null));
          append(body, decorated, offset + match.start + marker.length,
              code ? 6 : depth + 1);
          if (match[1] != null) children.add(delimiter);
          cursor = match.end;
        }
      }
      children.add(TextSpan(text: source.substring(cursor), style: current));
    }

    append(text, style ?? const TextStyle(), 0, 0);
    return TextSpan(style: style, children: children);
  }
}
