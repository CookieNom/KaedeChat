import 'dart:async';
import 'dart:io';

import 'package:flutter/material.dart';
import 'package:kaede_mobile/src/api/privacy_metadata.dart';
import 'package:media_kit/media_kit.dart';
import 'package:media_kit_video/media_kit_video.dart';

typedef PlaybackSnapshot = ({Duration position, bool playing});

/// Only opens a verified attachment on disk, including for encrypted messages.
class SoftwareVideo extends StatefulWidget {
  const SoftwareVideo({
    super.key,
    required this.file,
    required this.error,
    this.resume,
    this.onReady,
    this.onError,
  });
  final PlaybackSnapshot? resume;
  final VoidCallback? onError;
  final void Function(PlaybackSnapshot Function())? onReady;
  final File file;
  final Widget error;

  @override
  State<SoftwareVideo> createState() => _SoftwareVideoState();
}

class _SoftwareVideoState extends State<SoftwareVideo> {
  Player? _player;
  VideoController? _controller;
  Timer? _timeout;
  StreamSubscription<String>? _errors;
  StreamSubscription<int?>? _dimensions;
  bool _failed = false;
  double? _aspectRatio;

  @override
  void initState() {
    super.initState();
    _timeout = Timer(const Duration(seconds: 20), _fail);
    unawaited(_open());
  }

  Future<void> _open() async {
    try {
      final type = await detectImageFileContentType(widget.file, '');
      // Force one known local demuxer. Never interpret a chat attachment as a
      // playlist, even when the filename or encrypted manifest says "video".
      final demuxer = switch (type) {
        'video/quicktime' || 'video/mp4' || 'video/3gpp' => 'mov',
        'video/webm' || 'video/x-matroska' => 'matroska',
        'video/mp2t' => 'mpegts',
        'video/mpeg' => 'mpeg',
        'video/x-msvideo' => 'avi',
        'video/x-flv' => 'flv',
        'video/x-ms-wmv' => 'asf',
        _ => throw const FormatException(),
      };
      if (!mounted || _failed) return;
      MediaKit.ensureInitialized();
      final player = _player = Player(
          configuration: const PlayerConfiguration(
              bufferSize: 4 * 1024 * 1024, protocolWhitelist: ['file']));
      final native = player.platform! as NativePlayer;
      for (final option in {
        'demuxer': 'lavf',
        'demuxer-lavf-format': demuxer,
        'sub-auto': 'no',
        'audio-file-auto': 'no',
        'cover-art-auto': 'no',
        'ordered-chapters': 'no',
        'framedrop': 'no',
      }.entries) {
        if (!mounted || _failed) return;
        await native.setProperty(option.key, option.value);
      }
      if (!mounted || _failed) return;
      _errors = player.stream.error.listen((_) => _fail());
      _dimensions = player.stream.height.listen((height) {
        final width = player.state.width;
        if (!mounted ||
            _failed ||
            height == null ||
            width == null ||
            height <= 0 ||
            width <= 0) {
          return;
        }
        _timeout?.cancel();
        setState(() => _aspectRatio = width / height);
      });
      // Keep media_kit's platform defaults (including its Android emulator guard)
      // and let mpv fall back to CPU decoding on unsupported streams.
      final controller = VideoController(player);
      setState(() => _controller = controller);
      await player.open(Media(widget.file.uri.toString()), play: false);
      if (!mounted || _failed) return;
      widget.onReady?.call(() =>
          (position: player.state.position, playing: player.state.playing));
      final resume = widget.resume;
      if (resume != null) {
        await player.seek(resume.position);
        if (mounted && !_failed && resume.playing) await player.play();
      }
    } on Object {
      _fail();
    }
  }

  void _fail() {
    if (!mounted || _failed) return;
    _release();
    setState(() => _failed = true);
    widget.onError?.call();
  }

  void _release() {
    _timeout?.cancel();
    unawaited(_errors?.cancel());
    unawaited(_dimensions?.cancel());
    unawaited(_player?.dispose());
    _player = null;
  }

  @override
  void dispose() {
    _release();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    if (_failed) return widget.error;
    final controller = _controller;
    final player = _player;
    if (controller == null || player == null) {
      return const LinearProgressIndicator();
    }
    return AspectRatio(
      aspectRatio: _aspectRatio ?? 16 / 9,
      child: Stack(alignment: Alignment.center, children: [
        Video(controller: controller, controls: null),
        if (_aspectRatio == null)
          const CircularProgressIndicator()
        else
          StreamBuilder<bool>(
            stream: player.stream.playing,
            initialData: player.state.playing,
            builder: (context, snapshot) => IconButton.filled(
              icon: Icon(snapshot.data == true
                  ? Icons.pause_rounded
                  : Icons.play_arrow_rounded),
              onPressed: player.playOrPause,
            ),
          ),
      ]),
    );
  }
}
