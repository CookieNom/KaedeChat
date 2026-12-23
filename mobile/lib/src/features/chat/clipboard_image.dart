import 'dart:io';

import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:kaede_mobile/src/features/chat/message_formatting.dart';
import 'package:kaede_mobile/src/l10n/language_controller.dart';

const _clipboard = MethodChannel('chat.kaede.mobile/clipboard');

Future<File> pasteClipboardImage() async {
  final path = await _clipboard.invokeMethod<String>('pasteImage');
  if (path == null || path.isEmpty) throw const FormatException();
  return File(path);
}

Widget composerContextMenu(
  BuildContext context,
  EditableTextState field, {
  required VoidCallback? onPasteImage,
}) {
  Widget menu({VoidCallback? paste}) {
    final value = field.textEditingValue;
    final selected = value.selection.isValid &&
        value.selection.textInside(value.text).trim().isNotEmpty;
    final link = selectedMessageLink(value);
    final labels = L10n.of(context);
    // UIKit can omit custom actions in an empty field and show only Scan Text.
    // Keep the native menu for ordinary editing.
    if (!selected &&
        paste == null &&
        SystemContextMenu.isSupportedByField(field)) {
      return SystemContextMenu.editableText(editableTextState: field);
    }
    return AdaptiveTextSelectionToolbar.buttonItems(
      anchors: field.contextMenuAnchors,
      buttonItems: [
        if (paste != null)
          ContextMenuButtonItem(
            label: L10n.of(context).pasteImage,
            onPressed: paste,
          ),
        ...field.contextMenuButtonItems,
        if (link != null)
          ContextMenuButtonItem(
            label:
                link.url.isEmpty ? labels.formatLink : labels.editMessageLink,
            onPressed: () async {
              field.hideToolbar();
              await _editLink(field, value, link);
            },
          ),
        if (selected)
          for (final (marker, label) in [
            ('**', labels.formatBold),
            ('*', labels.formatItalic),
            ('__', labels.formatUnderline),
            ('~~', labels.formatStrike),
            ('>', labels.formatQuote),
            ('`', labels.formatCode),
            ('||', labels.formatSpoiler),
          ])
            ContextMenuButtonItem(
              label: label,
              onPressed: () {
                field.hideToolbar();
                field.userUpdateTextEditingValue(
                  formatMessageSelection(field.textEditingValue, marker),
                  SelectionChangedCause.toolbar,
                );
              },
            ),
      ],
    );
  }

  if (onPasteImage == null ||
      (defaultTargetPlatform != TargetPlatform.iOS &&
          defaultTargetPlatform != TargetPlatform.android)) {
    return menu();
  }
  return ClipboardImageAvailability(
    key: ObjectKey(field),
    builder: (available) => available
        ? menu(paste: () {
            field.hideToolbar();
            onPasteImage();
          })
        : menu(),
  );
}

Future<void> _editLink(EditableTextState field, TextEditingValue value,
    MessageLinkSelection link) async {
  final labels = L10n.of(field.context);
  final editing = link.url.isNotEmpty;
  var label = link.label;
  var address = link.url;
  final limit = field.widget.inputFormatters
      ?.whereType<LengthLimitingTextInputFormatter>()
      .firstOrNull
      ?.maxLength;
  final replacement = await showDialog<String>(
    context: field.context,
    builder: (context) => StatefulBuilder(builder: (context, setState) {
      final result = formatMessageLink(label, address);
      final tooLong = limit != null &&
          limit > 0 &&
          result != null &&
          value.text
                  .replaceRange(link.start, link.end, result)
                  .characters
                  .length >
              limit;
      final valid = result != null &&
          !tooLong &&
          (label != link.label || address != link.url);
      void close(String? text) => Navigator.pop(context, text);
      return AlertDialog(
        scrollable: true,
        title: Text(editing ? labels.editMessageLink : labels.formatLink),
        content: Column(mainAxisSize: MainAxisSize.min, children: [
          TextFormField(
              initialValue: link.label,
              decoration: InputDecoration(labelText: labels.messageLinkText),
              textInputAction: TextInputAction.next,
              onChanged: (text) => setState(() => label = text)),
          const SizedBox(height: 12),
          TextFormField(
              initialValue: link.url,
              autofocus: true,
              keyboardType: TextInputType.url,
              autocorrect: false,
              enableSuggestions: false,
              decoration: InputDecoration(
                  labelText: labels.messageLinkUrl,
                  hintText: 'https://example.com',
                  errorMaxLines: 3,
                  errorText: tooLong
                      ? labels.longMessageLink
                      : address.isNotEmpty &&
                              label.trim().isNotEmpty &&
                              result == null
                          ? labels.invalidMessageLink
                          : null),
              onChanged: (text) => setState(() => address = text),
              onFieldSubmitted: (_) {
                if (valid) close(result);
              }),
        ]),
        actions: [
          if (editing)
            TextButton(
                onPressed: () => close(link.label),
                child: Text(labels.removeMessageLink)),
          TextButton(
              onPressed: () => close(null),
              child: Text(labels.ui_cancel_35afca3b)),
          FilledButton(
              onPressed: valid ? () => close(result) : null,
              child:
                  Text(editing ? labels.saveMessageLink : labels.formatLink)),
        ],
      );
    }),
  );
  if (!field.mounted ||
      field.textEditingValue.text != value.text ||
      field.widget.readOnly) {
    return;
  }
  field.widget.focusNode.requestFocus();
  if (replacement == null) return;
  field.userUpdateTextEditingValue(
      TextEditingValue(
        text: value.text.replaceRange(link.start, link.end, replacement),
        selection:
            TextSelection.collapsed(offset: link.start + replacement.length),
      ),
      SelectionChangedCause.toolbar);
}

// A single availability check belongs to the open menu, even when selection
// handles move or the composer rebuilds. A new menu reads fresh clipboard state.
final class ClipboardImageAvailability extends StatefulWidget {
  const ClipboardImageAvailability({required this.builder, super.key});
  final Widget Function(bool available) builder;

  @override
  State<ClipboardImageAvailability> createState() =>
      _ClipboardImageAvailabilityState();
}

final class _ClipboardImageAvailabilityState
    extends State<ClipboardImageAvailability> {
  final _available = _clipboard.invokeMethod<bool>('hasImage');

  @override
  Widget build(BuildContext context) => FutureBuilder<bool?>(
        future: _available,
        builder: (_, snapshot) =>
            snapshot.connectionState != ConnectionState.done
                ? const SizedBox.shrink()
                : widget.builder(snapshot.data == true),
      );
}
