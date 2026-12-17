import 'dart:async';

import 'package:cached_network_image/cached_network_image.dart';
import 'package:flutter/foundation.dart';
import 'package:flutter/services.dart';
import 'package:livekit_client/livekit_client.dart';
import 'package:shared_preferences/shared_preferences.dart';

typedef PipAvatar = ({String initial, Uri? image, bool speaking});

Future<Uint8List?> _loadThumbnail(Uri uri) async {
  final file = await CachedNetworkImageProvider.defaultCacheManager
      .getSingleFile('$uri');
  if (await file.length() > 512 * 1024) return null;
  return file.readAsBytes();
}

/// Native PiP owns its visibility; a backgrounded app alone is not a viewer.
final class VideoPip {
  VideoPip({
    required this.onChanged,
    Future<Uint8List?> Function(Uri) loadAvatar = _loadThumbnail,
  }) : _loadAvatar = loadAvatar {
    _channel.setMethodCallHandler((call) async {
      if (call.method == 'state') {
        final visible = call.arguments == true && (!_ios || _configured);
        if (active == visible) return;
        active = visible;
        onChanged();
      }
    });
    unawaited(_load());
  }

  static const _channel = MethodChannel('chat.kaede.mobile/video_pip');
  static const preferenceKey = 'voice.autoPictureInPicture';
  static bool get _ios => defaultTargetPlatform == TargetPlatform.iOS;
  final VoidCallback onChanged;
  final Future<Uint8List?> Function(Uri) _loadAvatar;
  bool enabled = true;
  bool active = false;
  bool _disposed = false;
  bool _ready = false;
  bool _configured = false;
  VideoTrack? _track;
  PipAvatar? _avatar;
  Uri? _imageUri;
  Uint8List? _image;
  ({
    VideoTrack? track,
    String? id,
    PipAvatar? avatar,
    Uint8List? image
  })? _configuration;

  Future<void> _load() async {
    final storage = await SharedPreferences.getInstance();
    if (_disposed) return;
    enabled = storage.getBool(preferenceKey) ?? true;
    _ready = true;
    _sync();
    onChanged();
  }

  Future<void> setEnabled(bool value) async {
    final storage = await SharedPreferences.getInstance();
    if (!await storage.setBool(preferenceKey, value)) {
      throw StateError('Could not save picture-in-picture preference');
    }
    if (_disposed) return;
    enabled = value;
    _sync();
    onChanged();
  }

  void configure(VideoTrack? track, {PipAvatar? avatar}) {
    if (_disposed) return;
    _track = track;
    _avatar = avatar;
    _sync();
  }

  void _sync() {
    if (!_ready || kIsWeb) return;
    final track = enabled ? _track : null;
    final avatar = enabled && _ios ? _avatar : null;
    final uri = avatar?.image;
    if (_imageUri != uri) {
      _imageUri = uri;
      _image = null;
      // Show the initial immediately. Loading a photo must never delay hangup.
      if (uri != null) unawaited(_fetchAvatar(uri));
    }
    final id = track?.mediaStreamTrack.id;
    final configuration = (track: track, id: id, avatar: avatar, image: _image);
    if (configuration == _configuration) return;
    final imageChanged =
        _configuration == null || _configuration!.image != _image;
    _configuration = configuration;
    _configured = id != null || avatar != null;
    // Android can still be showing the activity after auto-entry is disabled.
    if (_ios && !_configured) active = false;
    // MethodChannel preserves send order. Send teardown immediately, even
    // when a previous configuration is still awaiting its native reply.
    unawaited(_send({
      'enabled': _configured,
      'trackId': id,
      if (avatar != null) ...{
        'initial': avatar.initial,
        'speaking': avatar.speaking,
        if (imageChanged) 'avatar': _image,
      },
    }));
  }

  Future<void> _fetchAvatar(Uri uri) async {
    try {
      final bytes = await _loadAvatar(uri);
      if (_disposed || _imageUri != uri || bytes == null) return;
      _image = bytes;
      _sync();
    } on Object {
      // The initial remains visible if the public thumbnail is unavailable.
    }
  }

  Future<void> _send(Map<String, Object?> arguments) async {
    try {
      await _channel.invokeMethod<bool>('configure', arguments);
    } on PlatformException {
      _configuration = null;
    } on MissingPluginException {
      // Unsupported platforms simply pause incoming video in the background.
    }
  }

  void dispose() {
    _disposed = true;
    _channel.setMethodCallHandler(null);
    unawaited(_send({'enabled': false}));
  }
}
