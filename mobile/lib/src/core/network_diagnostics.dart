import 'dart:async';
import 'dart:io';

import 'package:dio/dio.dart';
import 'package:web_socket_channel/web_socket_channel.dart';

// Only emit constants. IDs, invite codes and signed URLs can occur in paths.
String requestDiagnostics(RequestOptions request) {
  const methods = {'GET', 'POST', 'PUT', 'DELETE', 'PATCH', 'HEAD', 'OPTIONS'};
  final method = methods.contains(request.method) ? request.method : 'other';
  final path = Uri.tryParse(request.path)?.path.split('/') ?? const <String>[];
  final operation = switch (path) {
    ['', 'api', 'v1', 'users', '@me', 'read-states', ...] => 'readStates',
    ['', 'api', 'v1', 'users', '@me', 'push-devices', ...] => 'pushDevices',
    ['', 'api', 'v1', 'users', '@me', 'guilds', ...] => 'myGuilds',
    ['', 'api', 'v1', 'users', '@me', 'channels', ...] => 'myChannels',
    ['', 'api', 'v1', 'guilds', _, 'onboarding', ...] => 'onboarding',
    ['', 'api', 'v1', 'guilds', _, 'channels', ...] => 'guildChannels',
    ['', 'api', 'v1', 'guilds', _, 'members', ...] => 'guildMembers',
    ['', 'api', 'v1', 'channels', _, 'voice', 'occupancy'] => 'voiceOccupancy',
    ['', 'api', 'v1', 'channels', _, 'attachments'] => 'attachmentTicket',
    ['', 'api', 'v1', 'channels', _, 'messages', ...] => 'messages',
    ['', 'api', 'v1', 'auth', 'refresh'] => 'refresh',
    ['', 'api', 'v1', 'auth', 'config'] => 'authConfig',
    ['', 'api', 'v1', 'auth', ...] => 'auth',
    ['', 'api', 'v1', 'guilds', ...] => 'guilds',
    ['', 'api', 'v1', 'channels', ...] => 'channels',
    ['', 'api', 'v1', 'users', ...] => 'users',
    ['', 'api', 'v1', 'e2ee', ...] => 'encryption',
    ['', 'api', 'v1', 'calls', ...] => 'calls',
    ['', 'media', ...] => 'media',
    ['', 'push', 'v1', ...] => 'pushRelay',
    _ => 'other',
  };
  return 'method=$method operation=$operation'
      '${request.extra['kaedeRetried'] == true ? ' retried=true' : ''}';
}

// A workplace block page or captive portal may return HTTP 200 with HTML.
// Never include arbitrary header values or redirect destinations.
String responseDiagnostics(Response<Object?> response) {
  final values = response.headers[Headers.contentTypeHeader];
  final mime = values == null || values.isEmpty
      ? ''
      : values.first.split(';').first.trim().toLowerCase();
  final bodyType = switch (mime) {
    'text/html' || 'application/xhtml+xml' => 'html',
    'application/json' => 'json',
    'text/plain' => 'text',
    '' => 'unspecified',
    _ => 'other',
  };
  return 'content=$bodyType'
      '${response.redirects.isEmpty ? '' : ' redirects=${response.redirects.length}'}';
}

String? networkDiagnostics(Object error) {
  Object? cause = error;
  for (var i = 0; i < 4; i++) {
    if (cause is DioException) {
      cause = cause.error;
    } else if (cause is WebSocketChannelException) {
      cause = cause.inner;
    } else {
      break;
    }
  }
  final os = switch (cause) {
    SocketException() => cause.osError,
    FileSystemException() => cause.osError,
    TlsException() => cause.osError,
    OSError() => cause,
    _ => null,
  };
  // The OS may put certificate verification details in the nested error.
  // Never include the text itself, even when the error is unrecognized.
  final failure = switch (cause) {
    TlsException() => _tlsFailure(cause),
    SocketException() => _socketFailure(cause),
    FileSystemException() => 'fileSystem',
    TimeoutException() => 'timeout',
    HttpException() => 'http',
    FormatException() => 'format',
    OSError() => 'os',
    _ => switch (error) {
        DioException(type: DioExceptionType.badCertificate) => 'certificate',
        DioException(
          type: DioExceptionType.connectionTimeout ||
              DioExceptionType.receiveTimeout ||
              DioExceptionType.sendTimeout
        ) =>
          'timeout',
        WebSocketChannelException() || WebSocketException() => 'websocket',
        _ => null,
      },
  };
  if (failure == null && identical(cause, error)) return null;
  return [
    if (cause != null && !identical(cause, error)) 'cause=${cause.runtimeType}',
    if (failure != null) 'failure=$failure',
    if (os != null) 'osCode=${os.errorCode}',
  ].join(' ');
}

String _tlsFailure(TlsException error) {
  final detail = '${error.message} ${error.osError?.message}'.toLowerCase();
  if (error is CertificateException ||
      detail.contains('certificate_verify_failed') ||
      detail.contains('certificate verify failed')) {
    if (detail.contains('expired')) return 'certificateExpired';
    if (detail.contains('hostname mismatch')) return 'certificateHostname';
    if (detail.contains('self signed') || detail.contains('self-signed')) {
      return 'certificateSelfSigned';
    }
    if (detail.contains('unable to get local issuer')) {
      return 'certificateIssuer';
    }
    return 'certificate';
  }
  return error is HandshakeException ? 'tlsHandshake' : 'tls';
}

String _socketFailure(SocketException error) {
  final detail = '${error.message} ${error.osError?.message}'.toLowerCase();
  if (detail.contains('failed host lookup') ||
      detail.contains('name or service not known') ||
      detail.contains('nodename nor servname')) {
    return 'dns';
  }
  if (detail.contains('connection reset')) return 'connectionReset';
  if (detail.contains('connection refused')) return 'connectionRefused';
  if (detail.contains('timed out')) return 'timeout';
  if (detail.contains('network is unreachable') ||
      detail.contains('no route to host') ||
      detail.contains('network is down')) {
    return 'unreachable';
  }
  if (detail.contains('permission denied') ||
      detail.contains('operation not permitted')) {
    return 'permissionDenied';
  }
  return 'socket';
}
