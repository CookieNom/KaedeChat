import 'package:flutter/material.dart';
import 'package:flutter_markdown/flutter_markdown.dart';
import 'package:markdown/markdown.dart' as md;
import 'package:re_highlight/languages/all.dart';
import 'package:re_highlight/re_highlight.dart';
import 'package:re_highlight/styles/github-dark.dart';
import 'package:re_highlight/styles/github.dart';

final _highlighter = Highlight()..registerLanguages(builtinAllLanguages);

final class MessageCodeBuilder extends MarkdownElementBuilder {
  // flutter_markdown only clears its inline stack for nonempty blocks.
  // The complete pre element replaces this child after traversal.
  @override
  Widget visitText(md.Text text, TextStyle? preferredStyle) =>
      const SizedBox.shrink();

  @override
  Widget? visitElementAfterWithContext(BuildContext context, md.Element element,
      TextStyle? preferredStyle, TextStyle? parentStyle) {
    Widget plain() => SingleChildScrollView(
        scrollDirection: Axis.horizontal,
        padding: const EdgeInsets.all(10),
        child: Text(element.textContent,
            style: const TextStyle(fontFamily: 'monospace', fontSize: 14)));
    final child = element.children?.firstOrNull;
    if (child is! md.Element) return plain();
    final language =
        child.attributes['class']?.replaceFirst('language-', '').toLowerCase();
    if (language == null ||
        language.isEmpty ||
        language.length > 32 ||
        _highlighter.getLanguage(language) == null) {
      return plain();
    }
    final theme = Theme.of(context).brightness == Brightness.dark
        ? githubDarkTheme
        : githubTheme;
    final renderer = TextSpanRenderer(
        const TextStyle(fontFamily: 'monospace', fontSize: 14)
            .merge(theme['root']),
        theme);
    try {
      _highlighter
          .highlight(code: child.textContent, language: language)
          .render(renderer);
    } on Object {
      return plain();
    }
    final span = renderer.span;
    if (span == null) return plain();
    return SingleChildScrollView(
        scrollDirection: Axis.horizontal,
        padding: const EdgeInsets.all(10),
        child: Text.rich(span));
  }
}
