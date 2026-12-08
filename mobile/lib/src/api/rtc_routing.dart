import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:flutter/foundation.dart';
import 'package:kaede_mobile/src/api/kaede_repository.dart';
import 'package:kaede_mobile/src/core/refs.dart';

typedef RtcProbeFetcher = Future<({int statusCode, String? marker})> Function(
  Uri url,
  Duration timeout,
);

const _defaultProbeRequestTimeout = Duration(milliseconds: 1500);
const _defaultProbeTotalDeadline = Duration(milliseconds: 8000);
const _joinProbeRequestTimeout = Duration(milliseconds: 900);
const _joinProbeTotalDeadline = Duration(milliseconds: 1800);
const _recentLatencyTtl = Duration(seconds: 45);
const _emptyLatencyTtl = Duration(seconds: 15);
const _rtcDiscoveryTtl = Duration(seconds: 25);

({
  String key,
  DateTime expiresAt,
  Future<Map<String, int>> future,
})? _recentLatencyCache;

final Map<String, ({DateTime expiresAt, Future<Map<String, Object?>> future})>
    _rtcDiscoveryCache =
    <String, ({DateTime expiresAt, Future<Map<String, Object?>> future})>{};

void clearRtcRoutingCache() {
  _rtcDiscoveryCache.clear();
  _recentLatencyCache = null;
}

String _probeTargetsCacheKey(List<Object?> targets) {
  final canonical = <List<String>>[];
  for (final target in targets.take(64)) {
    if (target is! Map) continue;
    final region = target['region'];
    final probeUrl = target['probe_url'];
    if (region is String && probeUrl is String) {
      canonical.add(<String>[region, probeUrl]);
    }
  }
  return jsonEncode(canonical);
}

/// Credential-free HTTPS RTT probes. Failed measurements are omitted.
Future<Map<String, int>> measureRtcLatency(
  List<Object?> targets, {
  Duration requestTimeout = _defaultProbeRequestTimeout,
  Duration totalDeadline = _defaultProbeTotalDeadline,
  @visibleForTesting RtcProbeFetcher? probeFetcher,
}) async {
  final result = <String, int>{};
  final deadline = Stopwatch()..start();
  final deadlineMs = totalDeadline.inMilliseconds;
  final timeoutMs = requestTimeout.inMilliseconds;
  if (targets.isEmpty || deadlineMs <= 0 || timeoutMs <= 0) return result;
  var index = 0;
  Future<void> worker() async {
    final client = probeFetcher == null
        ? (HttpClient()..connectionTimeout = requestTimeout)
        : null;
    try {
      while (index < targets.length &&
          index < 64 &&
          deadline.elapsedMilliseconds < deadlineMs) {
        final target = targets[index++];
        if (target is! Map) continue;
        final region = target['region'];
        final url = Uri.tryParse('${target['probe_url']}');
        if (region is! String ||
            !RegExp(r'^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$')
                .hasMatch(region) ||
            url == null ||
            url.scheme != 'https' ||
            url.userInfo.isNotEmpty ||
            url.port != 443 ||
            url.path != '/rtc-probe' ||
            url.hasQuery ||
            url.hasFragment) {
          continue;
        }
        final samples = <int>[];
        for (var sample = 0;
            sample < 4 && deadline.elapsedMilliseconds < deadlineMs;
            sample++) {
          final remaining = deadlineMs - deadline.elapsedMilliseconds;
          if (remaining <= 0) break;
          final effectiveTimeout = Duration(
            milliseconds: remaining < timeoutMs ? remaining : timeoutMs,
          );
          final measuredSample = sample;
          if (probeFetcher != null) {
            final watch = Stopwatch()..start();
            try {
              final probe = await probeFetcher(url, effectiveTimeout)
                  .timeout(effectiveTimeout);
              if (probe.statusCode != 204 || probe.marker != '1') break;
              if (measuredSample > 0) {
                samples.add(watch.elapsedMicroseconds);
              }
            } on Object {
              break;
            }
            continue;
          }
          HttpClientRequest? request;
          var expired = false;
          var valid = false;
          final watch = Stopwatch()..start();
          try {
            await (() async {
              request = await client!.getUrl(url);
              if (expired) {
                request!.abort();
                return;
              }
              request!.followRedirects = false;
              request!.headers.set(HttpHeaders.cacheControlHeader, 'no-store');
              final response = await request!.close();
              if (expired) {
                request!.abort();
                return;
              }
              if (response.statusCode == 204 &&
                  response.headers.value('x-cinnamon-rtc-probe') == '1') {
                valid = true;
                if (measuredSample > 0) {
                  samples.add(watch.elapsedMicroseconds);
                }
              }
              await response.drain<void>();
            })()
                .timeout(effectiveTimeout);
          } on Object {
            // Stop retrying an unreachable target on the join path.
            expired = true;
            request?.abort();
            break;
          }
          if (!valid) break;
        }
        if (samples.length >= 2) {
          samples.sort();
          final middle = samples.length ~/ 2;
          final median = samples.length.isOdd
              ? samples[middle].toDouble()
              : (samples[middle - 1] + samples[middle]) / 2;
          result[region] = (median / 1000).ceil().clamp(1, 60000);
        }
      }
    } finally {
      client?.close(force: true);
    }
  }

  await Future.wait(
      List.generate(targets.length < 6 ? targets.length : 6, (_) => worker()));
  return result;
}

/// Reuses recent regional probe measurements while callers still obtain fresh
/// probe tickets, matching the web client's `recentRegionalLatency`.
Future<Map<String, int>> recentRtcLatency(
  List<Object?> targets, {
  Duration maxAge = _recentLatencyTtl,
  Duration requestTimeout = _joinProbeRequestTimeout,
  Duration totalDeadline = _joinProbeTotalDeadline,
  @visibleForTesting RtcProbeFetcher? probeFetcher,
}) {
  if (targets.isEmpty) {
    return Future<Map<String, int>>.value(const <String, int>{});
  }
  final key = _probeTargetsCacheKey(targets);
  final now = DateTime.now();
  final cached = _recentLatencyCache;
  if (cached != null && cached.key == key && now.isBefore(cached.expiresAt)) {
    return cached.future;
  }
  late final Future<Map<String, int>> future;
  future = measureRtcLatency(
    targets,
    requestTimeout: requestTimeout,
    totalDeadline: totalDeadline,
    probeFetcher: probeFetcher,
  ).then((measured) {
    final frozen = Map<String, int>.unmodifiable(measured);
    if (identical(_recentLatencyCache?.future, future) && frozen.isEmpty) {
      final cappedExpiry = DateTime.now().add(_emptyLatencyTtl);
      if (cappedExpiry.isBefore(_recentLatencyCache!.expiresAt)) {
        _recentLatencyCache = (
          key: key,
          expiresAt: cappedExpiry,
          future: Future<Map<String, int>>.value(frozen),
        );
      }
    }
    return frozen;
  }).catchError((Object error, StackTrace stackTrace) {
    if (identical(_recentLatencyCache?.future, future)) {
      _recentLatencyCache = null;
    }
    Error.throwWithStackTrace(error, stackTrace);
  });
  _recentLatencyCache = (
    key: key,
    expiresAt: now.add(maxAge),
    future: future,
  );
  return future;
}

extension RtcRoutingRepository on KaedeRepository {
  Future<Map<String, Object?>> rtcRouting(
          {EntityRef? channel, EntityRef? call}) =>
      api.getJson(
        '/api/v1/voice/rtc',
        query: {
          if (call != null) 'call_ref': call.wire,
          if (call == null && channel != null) 'channel_ref': channel.wire,
        },
      );

  Future<Map<String, Object?>> _cachedRtcRouting(
      {EntityRef? channel, EntityRef? call}) {
    final targetKey = call != null
        ? 'call:${call.wire}'
        : channel != null
            ? 'channel:${channel.wire}'
            : 'default';
    final cacheKey =
        '${identityHashCode(this)}|${api.tokens?.accountKey ?? ''}|$targetKey';
    final now = DateTime.now();
    final existing = _rtcDiscoveryCache[cacheKey];
    if (existing != null && now.isBefore(existing.expiresAt)) {
      return existing.future;
    }
    if (_rtcDiscoveryCache.length >= 32) {
      _rtcDiscoveryCache
          .removeWhere((_, entry) => !now.isBefore(entry.expiresAt));
      if (_rtcDiscoveryCache.length >= 32) {
        _rtcDiscoveryCache.remove(_rtcDiscoveryCache.keys.first);
      }
    }
    late final Future<Map<String, Object?>> future;
    future = rtcRouting(channel: channel, call: call).catchError(
      (Object error, StackTrace stackTrace) {
        if (identical(_rtcDiscoveryCache[cacheKey]?.future, future)) {
          _rtcDiscoveryCache.remove(cacheKey);
        }
        Error.throwWithStackTrace(error, stackTrace);
      },
    );
    _rtcDiscoveryCache[cacheKey] = (
      expiresAt: now.add(_rtcDiscoveryTtl),
      future: future,
    );
    return future;
  }

  Future<void> warmRtcHints(
      {EntityRef? channel, EntityRef? call, String? region}) async {
    await rtcHints(channel: channel, call: call, region: region);
  }

  Future<Map<String, Object?>?> rtcHints(
      {EntityRef? channel, EntityRef? call, String? region}) async {
    try {
      final config = await _cachedRtcRouting(channel: channel, call: call);
      if (config['provider'] != 'cinnamon') return null;
      final choice = config['allow_region_selection'] == true ? region : null;
      final automatic = choice == 'automatic' ||
          (choice == null && config['default_region'] == null);
      return {
        'region': choice,
        'probe_ticket': config['probe_ticket'],
        'latency': automatic
            ? await recentRtcLatency((config['probes'] as List?) ?? [])
            : <String, int>{},
      };
    } on Object {
      return null;
    }
  }
}
