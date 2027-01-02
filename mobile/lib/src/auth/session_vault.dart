import 'dart:convert';
import 'dart:io';

import 'package:flutter/services.dart';

import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:kaede_mobile/src/core/refs.dart';
import 'package:uuid/uuid.dart';

final class SessionTokens {
  const SessionTokens({
    required this.instance,
    required this.accessToken,
    required this.refreshToken,
    this.userRef,
  });

  factory SessionTokens.fromJson(Map<String, Object?> json) => SessionTokens(
        instance: Domain(json['instance']! as String),
        accessToken: json['access_token']! as String,
        refreshToken: json['refresh_token']! as String,
        userRef: json['user_ref'] == null
            ? null
            : EntityRef.parse(json['user_ref']! as String),
      );

  final Domain instance;
  final String accessToken;
  final String refreshToken;
  final EntityRef? userRef;

  String get accountKey => '${instance.value}:${userRef?.wire ?? 'pending'}';

  Map<String, Object?> toJson() => <String, Object?>{
        'instance': instance.value,
        'access_token': accessToken,
        'refresh_token': refreshToken,
        'user_ref': userRef?.wire,
      };

  SessionTokens copyWith(
          {String? accessToken, String? refreshToken, EntityRef? userRef}) =>
      SessionTokens(
        instance: instance,
        accessToken: accessToken ?? this.accessToken,
        refreshToken: refreshToken ?? this.refreshToken,
        userRef: userRef ?? this.userRef,
      );
}

final class RelayPushState {
  const RelayPushState({
    required this.home,
    required this.relayUrl,
    required this.relayOrigin,
    required this.subscriptionId,
    required this.routeId,
    required this.wakeSecret,
    required this.managementSecret,
    this.voipSubscriptionId,
    this.voipRouteId,
    this.voipWakeSecret,
    this.voipManagementSecret,
  });

  factory RelayPushState.fromJson(Map<String, Object?> json) => RelayPushState(
        home: Domain(json['home']! as String),
        relayUrl: Uri.parse(json['relay_url']! as String),
        relayOrigin: Domain(json['relay_origin']! as String),
        subscriptionId: json['subscription_id']! as String,
        routeId: json['route_id']! as String,
        wakeSecret: json['wake_secret']! as String,
        managementSecret: json['management_secret']! as String,
        voipSubscriptionId: json['voip_subscription_id'] as String?,
        voipRouteId: json['voip_route_id'] as String?,
        voipWakeSecret: json['voip_wake_secret'] as String?,
        voipManagementSecret: json['voip_management_secret'] as String?,
      );

  final Domain home;
  final Uri relayUrl;
  final Domain relayOrigin;
  final String subscriptionId;
  final String routeId;
  final String wakeSecret;
  final String managementSecret;
  final String? voipSubscriptionId;
  final String? voipRouteId;
  final String? voipWakeSecret;
  final String? voipManagementSecret;

  Map<String, Object?> toJson() => <String, Object?>{
        'home': home.value,
        'relay_url': relayUrl.toString(),
        'relay_origin': relayOrigin.value,
        'subscription_id': subscriptionId,
        'route_id': routeId,
        'wake_secret': wakeSecret,
        'management_secret': managementSecret,
        if (voipSubscriptionId != null)
          'voip_subscription_id': voipSubscriptionId,
        if (voipRouteId != null) 'voip_route_id': voipRouteId,
        if (voipWakeSecret != null) 'voip_wake_secret': voipWakeSecret,
        if (voipManagementSecret != null)
          'voip_management_secret': voipManagementSecret,
      };
}

final class SessionReadException implements Exception {
  const SessionReadException();
}

final class SessionVault {
  const SessionVault([
    this.storage = const FlutterSecureStorage(
      aOptions: AndroidOptions(encryptedSharedPreferences: true),
      iOptions: IOSOptions(
        accessibility: KeychainAccessibility.first_unlock_this_device,
        synchronizable: false,
      ),
    ),
  ]);

  static const _activeSession = 'kaede.active-session.v1';
  static const _installationId = 'kaede.installation-id.v1';
  static const _relayPushState = 'kaede.push-relay-state.v1';
  static const _pushOptIn = 'kaede.push-opt-in.v1';
  final FlutterSecureStorage storage;

  // Replace the credentials atomically on expiry. A subsequent login or
  // explicit logout also replaces or removes the notice in the same slot.
  static const _expired = 'kaede.session-expired.v1';

  Future<({SessionTokens? tokens, bool expired})> readSession() async {
    try {
      final encoded = await storage.read(key: _activeSession);
      if (encoded == null || encoded == _expired) {
        return (tokens: null, expired: encoded == _expired);
      }
      final tokens = SessionTokens.fromJson(
          Map<String, Object?>.from(jsonDecode(encoded) as Map));
      return (tokens: tokens, expired: false);
    } on Object {
      // A locked store or unrecognized payload is not a sign-out.
      throw const SessionReadException();
    }
  }

  Future<SessionTokens?> read() async => (await readSession()).tokens;

  Future<void> write(SessionTokens tokens) =>
      storage.write(key: _activeSession, value: jsonEncode(tokens.toJson()));

  Future<void> clear({bool expired = false}) async {
    try {
      if (expired) {
        try {
          await storage.write(key: _activeSession, value: _expired);
        } on Object {
          // A failed notice write must not retain a rejected token.
          await storage.delete(key: _activeSession);
        }
      } else {
        await storage.delete(key: _activeSession);
      }
    } finally {
      // A push-plugin failure must not prevent the API from publishing expiry
      // after it has removed the login credentials.
      try {
        await Future.wait(
            [clearRelayPushState(), storage.delete(key: _pushOptIn)]);
      } on Object {
        // The foreground controller retries both relay stores on teardown.
      }
    }
  }

  Future<bool?> readPushOptInChoice() async {
    final value = await storage.read(key: _pushOptIn);
    return switch (value) {
      'true' => true,
      'false' => false,
      _ => null,
    };
  }

  Future<bool> readPushOptIn() async => await readPushOptInChoice() ?? false;

  Future<void> writePushOptIn(bool enabled) =>
      storage.write(key: _pushOptIn, value: enabled ? 'true' : 'false');

  Future<RelayPushState?> readRelayPushState() async {
    final encoded = await storage.read(key: _relayPushState);
    if (encoded == null) return null;
    try {
      return RelayPushState.fromJson(
        Map<String, Object?>.from(jsonDecode(encoded) as Map),
      );
    } on Object {
      return null;
    }
  }

  Future<void> writeRelayPushState(RelayPushState state) => storage.write(
        key: _relayPushState,
        value: jsonEncode(state.toJson()),
      );

  Future<void> clearRelayPushState() async {
    await Future.wait([
      storage.delete(key: _relayPushState),
      if (Platform.isIOS) clearNativeRelayState(),
    ]);
  }

  static Future<void> clearNativeRelayState() async {
    try {
      await const MethodChannel('chat.kaede.mobile/push_state')
          .invokeMethod<void>('clearRelayState');
    } on MissingPluginException {
      // The Flutter background isolate has no AppDelegate method handler.
    }
  }

  Future<String?> readInstallationId() async {
    final existing = await storage.read(key: _installationId);
    if (existing != null && Uuid.isValidUUID(fromString: existing)) {
      return existing;
    }
    return null;
  }

  Future<String> installationId() async {
    final existing = await readInstallationId();
    if (existing != null) return existing;
    final created = const Uuid().v4();
    await storage.write(key: _installationId, value: created);
    return created;
  }
}
