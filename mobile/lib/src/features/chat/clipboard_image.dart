import 'dart:io';

import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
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
    // UIKit can omit custom actions in an empty field and show only Scan Text.
    // Keep the native menu for ordinary editing.
    if (paste == null && SystemContextMenu.isSupportedByField(field)) {
      return SystemContextMenu.editableText(editableTextState: field);
    }
    return AdaptiveTextSelectionToolbar.buttonItems(
      anchors: field.contextMenuAnchors,
      buttonItems: [
        if (paste != null)
          ContextMenuButtonItem(
              label: L10n.of(context).pasteImage, onPressed: paste),
        ...field.contextMenuButtonItems,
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
