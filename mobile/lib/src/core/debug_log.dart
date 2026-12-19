import 'dart:async';
import 'dart:collection';
import 'dart:convert';
import 'dart:io';

import 'package:connectivity_plus/connectivity_plus.dart';
import 'package:dio/dio.dart';
import 'package:firebase_core/firebase_core.dart';
import 'package:flutter/foundation.dart';
import 'package:flutter/services.dart';
import 'package:kaede_mobile/src/core/errors.dart';
import 'package:kaede_mobile/src/core/network_diagnostics.dart';
import 'package:package_info_plus/package_info_plus.dart';
import 'package:shared_preferences/shared_preferences.dart';

enum DebugEvent {
  appStarted,
  appReady,
  lifecycle,
  connectivity,
  appFailed,
  firebaseStarting,
  firebaseReady,
  firebaseFailed,
  permissionRequested,
  permissionGranted,
  permissionDenied,
  tokenRequested,
  tokenReady,
  tokenPending,
  tokenFailed,
  pushRegistrationStarted,
  pushRegistrationReady,
  pushRegistrationFailed,
  apiResponse,
  apiFailed,
  attachmentPickerFailed,
  uploadStarted,
  uploadStage,
  uploadCompleted,
  uploadFailed,
  gatewayTransport,
  gatewayFailed,
  gatewayClosed,
  gatewayRetry,
  gatewayConnecting,
  gatewayConnected,
  gatewayReconnecting,
  gatewayOffline,
  encryptionCipher,
  encryptionSetupRetry,
  encryptionSetupFailed,
  encryptedHistoryFailed,
  voiceJoinFailed,
  voiceRoom,
  voiceReconnectAttempt,
  voiceCamera,
  voiceNegotiation,
  voiceSubscriptionFailed,
  voiceVideoCheckFailed,
  voiceEncryptionError,
}

/// Device-local, opt-in diagnostics. Retain only sanitized event metadata.
final class DebugLog extends ChangeNotifier {
  static final instance = DebugLog();
  static const preferenceKey = 'kaede.debug-logging';
  static const capacity = 1200;
  static const maxEventBytes = 144 * 1024;
  static const _native = MethodChannel('chat.kaede.mobile/push_state');
  final _entries = Queue<({String text, int bytes})>();
  int _eventBytes = 0;
  int _generation = 0;
  int _uploadSequence = 0;
  bool _enabled = false;
  int _linkRevision = 0;
  String? _links;
  bool get enabled => _enabled;

  Future<void> initialize() async {
    try {
      _enabled =
          (await SharedPreferences.getInstance()).getBool(preferenceKey) ??
              false;
    } on Object {
      _enabled = false;
    }
    record(DebugEvent.appStarted);
    if (_enabled) unawaited(_sampleLinks());
  }

  Future<void> setEnabled(bool value) async {
    final preferences = await SharedPreferences.getInstance();
    if (!await preferences.setBool(preferenceKey, value)) {
      throw const UserInputException(
          'Could not save the debug logging setting. Try again.');
    }
    _enabled = value;
    if (value) {
      unawaited(_sampleLinks());
    } else {
      await clear();
    }
    notifyListeners();
  }

  Future<void> clear() async {
    _linkRevision++;
    _links = null;
    _entries.clear();
    _eventBytes = 0;
    _generation++;
    if (Platform.isIOS) {
      try {
        await _native
            .invokeMethod<void>('clearDebugLog')
            .timeout(const Duration(seconds: 2));
      } on Object {
        /* Clearing Dart logs must work without the native bridge. */
      }
    }
  }

  Future<void> _sampleLinks() async {
    final revision = _linkRevision;
    try {
      final links = await Connectivity()
          .checkConnectivity()
          .timeout(const Duration(seconds: 2));
      // A clear or a newer stream event invalidates this snapshot.
      if (revision == _linkRevision) connectivity(links);
    } on Object {
      // Connectivity metadata is optional.
    }
  }

  void connectivity(List<ConnectivityResult> links) {
    if (!_enabled) return;
    _linkRevision++;
    final current =
        links.isEmpty ? 'unknown' : links.map((link) => link.name).join('_');
    if (_links == current) return;
    _links = current;
    record(DebugEvent.connectivity, step: current);
  }

  void record(DebugEvent event,
      {Object? error,
      int? status,
      int? attempt,
      String? step,
      RequestOptions? request,
      Response<Object?>? response,
      Duration? elapsed,
      Duration? delay,
      int? upload,
      int? sizeBytes,
      int? queuedPercent,
      int? closeCode}) {
    if (!_enabled) return;
    final code = switch (error) {
      KaedeException() => error.code,
      FirebaseException() => error.code,
      PlatformException() => error.code,
      DioException() => error.type.name,
      _ => null,
    };
    if (error is DioException) response ??= error.response;
    status ??= response?.statusCode;
    final network = error == null ? null : networkDiagnostics(error);
    final entry = [
      DateTime.now().toUtc().toIso8601String(),
      event.name,
      if (step != null) 'step=${_code(step)}',
      if (upload != null) 'upload=$upload',
      if (sizeBytes != null) 'size=${_sizeBucket(sizeBytes)}',
      if (queuedPercent != null) 'queuedPercent=$queuedPercent',
      if (request != null) requestDiagnostics(request),
      if (elapsed != null) 'elapsedMs=${elapsed.inMilliseconds}',
      if (delay != null) 'delayMs=${delay.inMilliseconds}',
      if (closeCode != null) 'closeCode=$closeCode',
      if (network != null && network.isNotEmpty) network,
      if (status != null) 'status=$status',
      if (response != null) responseDiagnostics(response),
      if (error is DioException && error.response == null) 'response=none',
      if (attempt != null) 'attempt=$attempt',
      if (error != null) 'error=${error.runtimeType}',
      if (code != null) 'code=${_code(code)}',
      if (error is KaedeException && error.details['provider_code'] != null)
        'provider=${_code(error.details['provider_code'])}',
    ].join(' ');
    // Count the newline too. Evict complete events to keep exports readable.
    final bytes = utf8.encode(entry).length + 1;
    if (bytes > maxEventBytes) return;
    _entries.add((text: entry, bytes: bytes));
    _eventBytes += bytes;
    while (_entries.length > capacity || _eventBytes > maxEventBytes) {
      _eventBytes -= _entries.removeFirst().bytes;
    }
  }

  static const _mib = 1024 * 1024;
  static String _sizeBucket(int bytes) => switch (bytes) {
        0 => 'empty',
        < _mib => 'under1MiB',
        < (10 * _mib) => '1to10MiB',
        < (50 * _mib) => '10to50MiB',
        _ => '50MiBplus',
      };

  static String _code(Object? value) => value is String &&
          RegExp(r'^[A-Za-z][A-Za-z0-9_-]{0,63}$').hasMatch(value)
      ? value
      : 'unknown';

  String get text =>
      _enabled ? _entries.map((entry) => entry.text).join('\n') : '';

  Future<String> export() async {
    if (!_enabled) return 'Debug logging is off.';
    var version = 'unavailable';
    try {
      final info =
          await PackageInfo.fromPlatform().timeout(const Duration(seconds: 2));
      version = '${info.version} (${info.buildNumber})';
    } on Object {/* Version metadata is optional. */}
    var native = 'Not applicable';
    if (Platform.isIOS && _enabled) {
      try {
        // Native code returns only event names, timestamps, booleans and codes.
        native = await _native
                .invokeMethod<String>('debugLog')
                .timeout(const Duration(seconds: 2)) ??
            'Unavailable';
      } on Object {
        native = 'Unavailable';
      }
    }
    if (!_enabled) return 'Debug logging is off.';
    return 'Kaede debug log\nVersion: $version\nPlatform: ${Platform.operatingSystem}\n'
        'Last reported network interfaces: ${_links ?? "unknown"}\n'
        'Recent app events (up to $capacity or ${maxEventBytes ~/ 1024} KiB; current session):\n$text\n'
        'Native notification registration:\n$native';
  }
}

enum UploadSource { file, bytes, encrypted }

enum UploadStage {
  inspect,
  encrypt,
  ticket,
  prepare,
  validateUrl,
  connect,
  transfer,
  response,
  finalize,
  cleanup
}

/// One local sequence number per transfer. Never retain the file or ticket.
final class UploadTrace {
  UploadTrace._(this._log, UploadSource source)
      : _generation = _log.enabled ? _log._generation : -1,
        _id = _log.enabled ? ++_log._uploadSequence : 0 {
    _log.record(DebugEvent.uploadStarted, upload: _id, step: source.name);
  }

  final DebugLog _log;
  final int _generation;
  final int _id;
  final _timer = Stopwatch()..start();
  UploadStage _stage = UploadStage.inspect;
  bool _failed = false;
  int? status;
  int? queuedPercent;

  static Future<T> track<T>(
      UploadSource source, Future<T> Function(UploadTrace trace) task,
      {UploadTrace? parent}) async {
    if (parent != null) return task(parent);
    final trace = UploadTrace._(DebugLog.instance, source);
    try {
      final result = await task(trace);
      trace._record(DebugEvent.uploadCompleted);
      return result;
    } on Object catch (error) {
      trace.fail(error);
      rethrow;
    }
  }

  void stage(UploadStage value, {int? sizeBytes}) {
    _stage = value;
    if (value == UploadStage.ticket ||
        value == UploadStage.connect ||
        value == UploadStage.transfer ||
        value == UploadStage.response) {
      _record(DebugEvent.uploadStage, sizeBytes: sizeBytes);
    }
  }

  // Record the original transport failure before the API maps it to a user
  // message. The outer tracker also catches validation and preparation errors.
  void fail(Object error) {
    if (_failed) return;
    _failed = true;
    _record(DebugEvent.uploadFailed, error: error);
  }

  void _record(DebugEvent event, {Object? error, int? sizeBytes}) {
    if (_generation != _log._generation) return;
    _log.record(event,
        upload: _id,
        step: event == DebugEvent.uploadCompleted ? null : _stage.name,
        sizeBytes: sizeBytes,
        elapsed: _timer.elapsed,
        queuedPercent: error == null ? null : queuedPercent,
        status: status ??
            (_stage == UploadStage.ticket &&
                    error is KaedeException &&
                    error.status > 0
                ? error.status
                : null),
        error: error);
  }
}
