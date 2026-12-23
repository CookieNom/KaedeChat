import 'package:flutter/material.dart';
import 'package:kaede_mobile/src/l10n/language_controller.dart';

class VideoOptions extends StatelessWidget {
  const VideoOptions({
    required this.busy,
    required this.standard,
    this.onQuality,
    this.onDownload,
    this.onPhotos,
    this.onSwitchPlayer,
    super.key,
  });

  final bool busy;
  final bool standard;
  final ValueChanged<bool>? onQuality;
  final VoidCallback? onDownload;
  final VoidCallback? onPhotos;
  final VoidCallback? onSwitchPlayer;

  @override
  Widget build(BuildContext context) {
    final labels = L10n.of(context);
    if (busy) {
      return const SizedBox.square(
        dimension: 48,
        child: Center(
          child: SizedBox.square(
            dimension: 22,
            child: CircularProgressIndicator(strokeWidth: 2),
          ),
        ),
      );
    }
    return MenuAnchor(
      builder: (context, controller, child) => IconButton.filledTonal(
        tooltip: labels.media_video_options,
        icon: const Icon(Icons.more_horiz_rounded),
        onPressed: () =>
            controller.isOpen ? controller.close() : controller.open(),
      ),
      menuChildren: [
        if (onQuality != null) ...[
          for (final useStandard in [true, false])
            Semantics(
              selected: standard == useStandard,
              child: MenuItemButton(
                leadingIcon: Icon(standard == useStandard
                    ? Icons.radio_button_checked
                    : Icons.radio_button_unchecked),
                onPressed: () => onQuality!(useStandard),
                child: Text(useStandard
                    ? labels.media_video_standard
                    : labels.media_video_source),
              ),
            ),
          const Divider(height: 1),
        ],
        if (onPhotos != null)
          MenuItemButton(
            leadingIcon: const Icon(Icons.photo_library_outlined),
            onPressed: onPhotos,
            child: Text(labels.media_video_photos),
          ),
        if (onDownload != null)
          MenuItemButton(
            leadingIcon: const Icon(Icons.download_rounded),
            onPressed: onDownload,
            child: Text(onPhotos == null
                ? labels.media_video_download
                : labels.media_video_files),
          ),
        if (onSwitchPlayer != null)
          MenuItemButton(
            leadingIcon: const Icon(Icons.switch_video_outlined),
            onPressed: onSwitchPlayer,
            child: Text(labels.media_try_player),
          ),
      ],
    );
  }
}
