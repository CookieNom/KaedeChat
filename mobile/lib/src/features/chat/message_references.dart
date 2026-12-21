import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter_markdown/flutter_markdown.dart';
import 'package:intl/intl.dart';
import 'package:markdown/markdown.dart' as md;

final class MessageReferenceSyntax extends md.InlineSyntax {
  MessageReferenceSyntax()
      : super(
            r'<(t:-?[0-9]{1,12}(?::[tTdDfFsSR])?|#[0-9]{1,19}(?:@[A-Za-z0-9.-]+)?|/[^<>:\s]+(?: [^<>:\s]+){0,2}:[0-9]{1,19}|id:(?:guide|customize|browse|linked-roles(?::[0-9]+)?))>',
            startCharacter: 60);

  @override
  bool onMatch(md.InlineParser parser, Match match) {
    parser.addNode(md.Element.text('kaede-reference', match[1]!));
    return true;
  }
}

typedef MessageAction = ({String label, VoidCallback run});

final class MessageReferenceBuilder extends MarkdownElementBuilder {
  MessageReferenceBuilder(this.resolve);
  final MessageAction? Function(BuildContext, String) resolve;

  @override
  Widget visitElementAfterWithContext(BuildContext context, md.Element element,
      TextStyle? preferredStyle, TextStyle? parentStyle) {
    final raw = element.textContent;
    if (raw.startsWith('t:')) {
      final parts = raw.split(':');
      return _MessageTime(
          DateTime.fromMillisecondsSinceEpoch(int.parse(parts[1]) * 1000),
          parts.length == 3 ? parts.last : 'f',
          parentStyle);
    }
    final action = resolve(context, raw);
    if (action == null) return Text('<$raw>', style: parentStyle);
    return TextButton(
        onPressed: action.run,
        style: TextButton.styleFrom(
            minimumSize: Size.zero,
            padding: const EdgeInsets.symmetric(horizontal: 4),
            tapTargetSize: MaterialTapTargetSize.shrinkWrap),
        child: Text(action.label));
  }
}

final class _MessageTime extends StatefulWidget {
  const _MessageTime(this.date, this.format, this.style);
  final DateTime date;
  final String format;
  final TextStyle? style;
  @override
  State<_MessageTime> createState() => _MessageTimeState();
}

final class _MessageTimeState extends State<_MessageTime> {
  Timer? _timer;
  @override
  void initState() {
    super.initState();
    if (widget.format == 'R') {
      _timer =
          Timer.periodic(const Duration(seconds: 10), (_) => setState(() {}));
    }
  }

  @override
  void dispose() {
    _timer?.cancel();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final locale = Localizations.localeOf(context).toString();
    final date = widget.date;
    final full = DateFormat.yMMMMEEEEd(locale).add_jm().format(date);
    final label = switch (widget.format) {
      'R' =>
        relativeMessageTime(date.difference(DateTime.now()).inSeconds, locale),
      'd' => DateFormat.yMd(locale).format(date),
      'D' => DateFormat.yMMMMd(locale).format(date),
      't' => DateFormat.jm(locale).format(date),
      'T' => DateFormat.jms(locale).format(date),
      's' => DateFormat.yMd(locale).add_jm().format(date),
      'S' => DateFormat.yMd(locale).add_jms().format(date),
      'F' => full,
      _ => DateFormat.yMMMMd(locale).add_jm().format(date),
    };
    return Tooltip(
        message: full,
        child: Text(label,
            style: widget.style?.copyWith(
                backgroundColor:
                    Theme.of(context).colorScheme.surfaceContainerHighest)));
  }
}

String relativeMessageTime(int seconds, String locale) {
  const units = [
    (31536000, 'year', '年'),
    (2592000, 'month', 'か月'),
    (86400, 'day', '日'),
    (3600, 'hour', '時間'),
    (60, 'minute', '分'),
    (1, 'second', '秒')
  ];
  final japanese = locale.startsWith('ja');
  if (seconds == 0) return japanese ? '今' : 'now';
  final (size, name, ja) = units.firstWhere((u) => seconds.abs() >= u.$1);
  final count = (seconds.abs() / size).round();
  if (japanese) return '$count$ja${seconds < 0 ? "前" : "後"}';
  final phrase = '$count $name${count == 1 ? "" : "s"}';
  return seconds < 0 ? '$phrase ago' : 'in $phrase';
}
