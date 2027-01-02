import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';
import 'dart:ui';

import 'package:cryptography/cryptography.dart';
import 'package:firebase_core/firebase_core.dart';
import 'package:firebase_messaging/firebase_messaging.dart';
import 'package:flutter/services.dart';
import 'package:flutter/widgets.dart';
import 'package:flutter_local_notifications/flutter_local_notifications.dart';
import 'package:kaede_mobile/src/api/api_client.dart';
import 'package:kaede_mobile/src/api/media_urls.dart';
import 'package:kaede_mobile/src/auth/session_vault.dart';
import 'package:kaede_mobile/src/core/debug_log.dart';
import 'package:kaede_mobile/src/core/errors.dart';
import 'package:kaede_mobile/src/core/refs.dart';
import 'package:kaede_mobile/src/platform/system_call_service.dart';
import 'package:path_provider/path_provider.dart';

/// Copy only diagnostic metadata, never exception messages, payloads or stacks.
String pushFailureDiagnostics(String step, Object error) {
  String safeCode(Object? value) => value is String &&
          RegExp(r'^[A-Za-z][A-Za-z0-9_-]{0,63}$').hasMatch(value)
      ? value
      : 'unknown';
  final code = switch (error) {
    KaedeException() => error.code,
    FirebaseException() => error.code,
    PlatformException() => error.code,
    String() => error,
    _ => null,
  };
  return [
    'Kaede notification diagnostics',
    'Time: ${DateTime.now().toUtc().toIso8601String()}',
    'Platform: ${Platform.operatingSystem}',
    'Transport: $_configuredPushTransport',
    'Step: $step',
    'Error type: ${error.runtimeType}',
    'Error code: ${safeCode(code)}',
    if (error is KaedeException) ...[
      'Status: ${error.status}',
      if (error.details['provider_code'] != null)
        'Provider code: ${safeCode(error.details['provider_code'])}',
    ],
  ].join('\n');
}

enum NotificationKind {
  directMessage,
  mention,
  guildMessage,
  call,
  moderation,
  relationship,
  activity,
}

const _configuredPushTransport = String.fromEnvironment(
  'KAEDE_PUSH_TRANSPORT',
  defaultValue: 'relay',
);

final class OpaquePushWake {
  const OpaquePushWake({
    required this.version,
    required this.eventToken,
    this.routeId,
    this.deliveryId,
    this.expiresAt,
    this.wakeMac,
  });

  final int version;
  final String eventToken;
  final String? routeId;
  final String? deliveryId;
  final int? expiresAt;
  final String? wakeMac;

  static final _tokenPattern = RegExp(r'^[A-Za-z0-9_-]{43}$');

  static OpaquePushWake? parse(Map<String, dynamic> data) {
    final version = int.tryParse('${data['sync_version'] ?? ''}');
    final token = '${data['event_token'] ?? ''}';
    if (!_tokenPattern.hasMatch(token)) return null;
    if (version == 1 && data.length == 2) {
      return OpaquePushWake(version: 1, eventToken: token);
    }
    if (version != 2 || data.length != 6) return null;
    final routeId = '${data['route_id'] ?? ''}';
    final deliveryId = '${data['delivery_id'] ?? ''}';
    final expiresAt = int.tryParse('${data['expires_at'] ?? ''}');
    final wakeMac = '${data['wake_mac'] ?? ''}';
    if (!_tokenPattern.hasMatch(routeId) ||
        !_tokenPattern.hasMatch(deliveryId) ||
        !_tokenPattern.hasMatch(wakeMac) ||
        expiresAt == null) {
      return null;
    }
    return OpaquePushWake(
      version: 2,
      eventToken: token,
      routeId: routeId,
      deliveryId: deliveryId,
      expiresAt: expiresAt,
      wakeMac: wakeMac,
    );
  }
}

const _pushWakeTtlSeconds = 600;
const _pushWakeClockSkewSeconds = 60;

Future<bool> authenticatePushWake(
  OpaquePushWake wake,
  RelayPushState? state, {
  String configuredTransport = _configuredPushTransport,
  int? nowEpochSeconds,
}) async {
  // Direct/community builds have no relay state and may accept the legacy
  // home-to-FCM wake. A relay enrollment requires a device-authenticated v2
  // wake, so the relay cannot downgrade to an unsigned v1 payload.
  if (wake.version == 1) {
    return configuredTransport == 'direct_fcm' && state == null;
  }
  final expiresAt = wake.expiresAt;
  final now = nowEpochSeconds ?? DateTime.now().millisecondsSinceEpoch ~/ 1000;
  if (state == null ||
      wake.routeId != state.routeId ||
      expiresAt == null ||
      expiresAt < now ||
      expiresAt > now + _pushWakeTtlSeconds + _pushWakeClockSkewSeconds) {
    return false;
  }
  try {
    final key = base64Url.decode(
      base64Url.normalize(state.wakeSecret),
    );
    final canonical = utf8.encode(
      '2\n${wake.routeId}\n${wake.eventToken}\n${wake.deliveryId}\n$expiresAt',
    );
    final calculated = await Hmac.sha256().calculateMac(
      canonical,
      secretKey: SecretKey(key),
    );
    final supplied = base64Url.decode(base64Url.normalize(wake.wakeMac!));
    if (calculated.bytes.length != supplied.length) return false;
    var difference = 0;
    for (var index = 0; index < supplied.length; index += 1) {
      difference |= calculated.bytes[index] ^ supplied[index];
    }
    return difference == 0;
  } on Object {
    return false;
  }
}

Future<bool> _trustedRelayWake(OpaquePushWake wake, SessionVault vault) async {
  try {
    return await authenticatePushWake(wake, await vault.readRelayPushState());
  } on Object {
    return false;
  }
}

Future<String?> _notificationAccount() async {
  try {
    return (await const SessionVault().read())?.accountKey;
  } on SessionReadException {
    return null;
  }
}

final class PushNotificationEnvelope {
  const PushNotificationEnvelope({
    required this.kind,
    required this.title,
    required this.body,
    required this.destination,
    this.senderName,
    this.senderRef,
    this.senderAvatarHash,
    this.sentAt,
    this.eventRef,
  });

  final NotificationKind kind;
  final String title;
  final String body;
  final PushDestination? destination;
  final String? senderName;
  final EntityRef? senderRef;
  final String? senderAvatarHash;
  final DateTime? sentAt;
  final String? eventRef;

  bool isVisibleConversation({required bool active, EntityRef? channel}) =>
      active &&
      channel != null &&
      kind != NotificationKind.call &&
      destination?.channel == channel;

  Uri? get senderAvatarUri => senderRef == null
      ? null
      : publicAssetUri(
          senderRef!.domain,
          senderAvatarHash,
          variant: 'thumbnail_128',
        );

  static PushNotificationEnvelope? parse(Map<String, Object?> json) {
    try {
      final kind = switch ('${json['kind'] ?? ''}') {
        'direct_message' => NotificationKind.directMessage,
        'mention' => NotificationKind.mention,
        'guild_message' => NotificationKind.guildMessage,
        'call' => NotificationKind.call,
        'moderation' => NotificationKind.moderation,
        'relationship' => NotificationKind.relationship,
        _ => null,
      };
      final title = json['title'];
      final body = json['body'];
      final destination = kind == NotificationKind.relationship
          ? const PushDestination.friends()
          : PushDestination.parse(json);
      final rawSenderName = json['sender_name'];
      final rawSenderRef = json['sender_ref'];
      final senderName =
          rawSenderName is String && rawSenderName.trim().isNotEmpty
              ? rawSenderName.trim()
              : null;
      final senderRef = senderName == null || rawSenderRef is! String
          ? null
          : EntityRef.parse(rawSenderRef);
      final avatarHash = json['sender_avatar_hash'];
      final senderAvatarHash =
          avatarHash is String && RegExp(r'^[0-9a-f]{64}$').hasMatch(avatarHash)
              ? avatarHash
              : null;
      final sentAt = DateTime.tryParse('${json['sent_at'] ?? ''}')?.toUtc();
      final rawEventRef = '${json['event_ref'] ?? ''}'.trim();
      final messageKind = kind == NotificationKind.directMessage ||
          kind == NotificationKind.mention ||
          kind == NotificationKind.guildMessage;
      if (kind == null ||
          title is! String ||
          title.isEmpty ||
          body is! String ||
          body.isEmpty ||
          (messageKind && destination?.message == null) ||
          (!messageKind && rawEventRef.isEmpty) ||
          (senderName != null && senderRef == null)) {
        return null;
      }
      return PushNotificationEnvelope(
        kind: kind,
        title: title,
        body: body,
        destination: destination,
        senderName: senderName,
        senderRef: senderRef,
        senderAvatarHash: senderAvatarHash,
        sentAt: sentAt,
        eventRef: rawEventRef.isEmpty ? null : rawEventRef,
      );
    } on Object {
      return null;
    }
  }
}

final class _PushRedemption {
  const _PushRedemption(
      {this.notification, this.showFallback = false, this.accountKey});

  final String? accountKey;

  final PushNotificationEnvelope? notification;
  final bool showFallback;
}

/// Produces the same positive notification identifier on every Dart process.
///
/// `String.hashCode` is deliberately not used here: its implementation is not
/// a wire-format contract, so an app restart could prevent a later delivery of
/// the same event from replacing the earlier system notification. FNV-1a keeps
/// the identifier stable while fitting Android's signed 31-bit ID space.
int stableNotificationId(String value) {
  var hash = 0x811c9dc5;
  for (final byte in utf8.encode(value)) {
    hash ^= byte;
    hash = (hash * 0x01000193) & 0xffffffff;
  }
  return hash & 0x7fffffff;
}

final class PushDestination {
  const PushDestination({required EntityRef this.channel, this.message});
  const PushDestination.friends()
      : channel = null,
        message = null;

  final EntityRef? channel;
  final EntityRef? message;

  Map<String, String> get _parameters => {
        if (channel case final ref?)
          'channel_ref': ref.wire
        else
          'screen': 'friends',
        if (message != null) 'message_ref': message!.wire,
      };

  String encode({String? account, String? event}) => jsonEncode({
        ..._parameters,
        if (account != null) 'account_key': account,
        if (event != null) 'event_ref': event,
      });

  Uri toUri() => Uri(
      scheme: 'kaede',
      host: 'app',
      path: '/open',
      queryParameters: _parameters);

  static PushDestination? fromUri(Uri uri) {
    if (uri.scheme != 'kaede' || uri.host != 'app' || uri.path != '/open') {
      return null;
    }
    return parse(uri.queryParameters);
  }

  static PushDestination? parse(Object? value) {
    if (value == null) return null;
    try {
      if (value case final Map<Object?, Object?> map) {
        if (map['screen'] == 'friends' &&
            map['channel_ref'] == null &&
            map['message_ref'] == null) {
          return const PushDestination.friends();
        }
        final channel = '${map['channel_ref'] ?? ''}';
        if (channel.isEmpty) return null;
        final message = '${map['message_ref'] ?? ''}';
        return PushDestination(
          channel: EntityRef.parse(channel),
          message: message.isEmpty ? null : EntityRef.parse(message),
        );
      }
      final text = '$value'.trim();
      if (text.isEmpty) return null;
      final uri = Uri.tryParse(text);
      if (uri != null && uri.hasScheme) return fromUri(uri);
      if (text.startsWith('{')) {
        return parse(jsonDecode(text));
      }
      return PushDestination(channel: EntityRef.parse(text));
    } on Object {
      return null;
    }
  }
}

/// Matches only notifications whose action has been confirmed for this account.
final class NotificationResolution {
  const NotificationResolution(
    this.account, {
    this.positions = const {},
    this.deleted = const {},
    this.relationshipResolved,
    this.endedCall,
  });

  final String account;
  final Map<EntityRef, EntityRef> positions;
  final Set<EntityRef> deleted;
  final bool Function(EntityRef, String)? relationshipResolved;
  final String? endedCall;

  bool matches(String? payload) {
    if (payload == null || !payload.startsWith('{')) return false;
    try {
      final data = jsonDecode(payload);
      if (data is! Map<String, Object?> || data['account_key'] != account) {
        return false;
      }
      if (endedCall != null && data['call_ref'] == endedCall) return true;
      final event = data['event_ref'];
      if (relationshipResolved != null &&
          event is String &&
          event.startsWith('relationship:')) {
        final parts = event.split(':');
        if (parts.length != 3 ||
            !const {'pending_in', 'friend'}.contains(parts.last)) {
          return false;
        }
        return relationshipResolved!(EntityRef.parse(parts[1]), parts.last);
      }
      final destination = PushDestination.parse(data);
      final message = destination?.message;
      if (message == null) return false;
      final cursor = positions[destination?.channel];
      return deleted.contains(message) ||
          (cursor != null && compareReadPositions(message, cursor) <= 0);
    } on FormatException {
      return false;
    }
  }
}

const _answerCallAction = 'kaede_answer_call';
const _declineCallAction = 'kaede_decline_call';

final class PushCallPayload {
  const PushCallPayload({
    required this.call,
    required this.channel,
    required this.callerName,
  });

  final EntityRef call;
  final EntityRef channel;
  final String callerName;

  String encode() => jsonEncode(<String, String>{
        'call_ref': call.wire,
        'channel_ref': channel.wire,
        'caller_name': callerName,
      });

  SystemCallEvent eventFor(String? actionId) => SystemCallEvent(
        call.wire,
        switch (actionId) {
          _answerCallAction => SystemCallAction.answer,
          _declineCallAction => SystemCallAction.decline,
          _ => SystemCallAction.incoming,
        },
        channelRef: channel.wire,
        callerName: callerName,
      );

  static PushCallPayload? parse(Object? value) {
    try {
      final Object? decoded = switch (value) {
        final String text when text.trim().startsWith('{') => jsonDecode(text),
        _ => value,
      };
      if (decoded is! Map) return null;
      var callRef = '${decoded['call_ref'] ?? ''}'.trim();
      final channelRef = '${decoded['channel_ref'] ?? ''}'.trim();
      final callerName = '${decoded['caller_name'] ?? ''}'.trim();
      // Accept notifications queued by builds that used the old prefix.
      if (callRef.startsWith('call:')) callRef = callRef.substring(5);
      if (callRef.isEmpty || channelRef.isEmpty || callerName.isEmpty) {
        return null;
      }
      return PushCallPayload(
        call: EntityRef.parse(callRef),
        channel: EntityRef.parse(channelRef),
        callerName: callerName,
      );
    } on Object {
      return null;
    }
  }
}

SystemCallEvent? systemCallEventForNotificationResponse(
  NotificationResponse response,
) =>
    PushCallPayload.parse(response.payload)?.eventFor(response.actionId);

@pragma('vm:entry-point')
Future<void> notificationActionBackgroundHandler(
  NotificationResponse response,
) async {
  final event = systemCallEventForNotificationResponse(response);
  if (event?.action != SystemCallAction.decline) return;
  WidgetsFlutterBinding.ensureInitialized();
  DartPluginRegistrant.ensureInitialized();
  final account = await _notificationAccount();
  if (account != null && Platform.isAndroid) {
    // Notifications posted before the native call UI upgrade can still invoke
    // this isolate. The signed-in controller owns token refresh and the action.
    await SystemCallService.deferLegacyDecline(event!, account);
  }
}

@pragma('vm:entry-point')
Future<void> firebaseMessagingBackgroundHandler(RemoteMessage message) async {
  WidgetsFlutterBinding.ensureInitialized();
  DartPluginRegistrant.ensureInitialized();
  try {
    await Firebase.initializeApp();
  } on Object {
    // A release without platform Firebase configuration intentionally keeps
    // foreground notifications available and ignores remote delivery.
    return;
  }
  final wake = OpaquePushWake.parse(message.data);
  if (wake == null) return;
  const vault = SessionVault();
  if (!await _trustedRelayWake(wake, vault)) return;
  final local = await _initializeBackgroundNotifications();
  final redemption = await _redeemOpaqueWake(wake);
  final notification = redemption.notification;
  if (notification != null) {
    await _displayRedeemedNotification(
        local, notification, redemption.accountKey);
  } else if (redemption.showFallback) {
    await _showLocalNotification(
      local,
      id: stableNotificationId(wake.eventToken),
      kind: NotificationKind.activity,
      title: 'Kaede Chat',
      body: 'New activity is waiting in Kaede.',
    );
  }
}

Future<_PushRedemption> _redeemOpaqueWake(OpaquePushWake wake) async {
  final api =
      KaedeApiClient(vault: const SessionVault(), allowSessionRefresh: false);
  try {
    final tokens = await api.restore();
    if (tokens == null) return const _PushRedemption();
    final installationId = await const SessionVault().readInstallationId();
    if (installationId == null) return const _PushRedemption();
    final Map<String, Object?> response;
    if (wake.version == 2) {
      final relayState = await api.relayPushState();
      if (relayState?.home != tokens.instance ||
          !await authenticatePushWake(wake, relayState)) {
        return const _PushRedemption();
      }
      // Match the native iOS extension: redeem this event with its wake proof,
      // without rotating the login session from a notification callback.
      response = await api.postPublicJson(
        Uri.parse('https://${tokens.instance.value}'
            '/api/v1/users/@me/push-devices/notifications/redeem-wake'),
        expectedOrigin: tokens.instance.value,
        data: <String, Object?>{
          'installation_id': installationId,
          'version': wake.version,
          'route_id': wake.routeId,
          'event_token': wake.eventToken,
          'delivery_id': wake.deliveryId,
          'expires_at': wake.expiresAt,
          'wake_mac': wake.wakeMac,
        },
      ).timeout(const Duration(seconds: 8));
    } else {
      response = await api.sendJson(
        'POST',
        '/api/v1/users/@me/push-devices/notifications/redeem',
        data: <String, Object?>{
          'installation_id': installationId,
          'event_token': wake.eventToken,
        },
      ).timeout(const Duration(seconds: 8));
    }
    if (response.isEmpty) return const _PushRedemption();
    final notification = PushNotificationEnvelope.parse(response);
    return notification == null
        ? const _PushRedemption(showFallback: true)
        : _PushRedemption(
            notification: notification, accountKey: tokens.accountKey);
  } on KaedeException catch (error) {
    if (error.status == 404 || error.status == 204) {
      return const _PushRedemption();
    }
    return _PushRedemption(
      showFallback: error.status == 0 || error.status >= 500,
    );
  } on TimeoutException {
    return const _PushRedemption(showFallback: true);
  } on Object {
    return const _PushRedemption();
  }
}

Future<FlutterLocalNotificationsPlugin>
    _initializeBackgroundNotifications() async {
  final local = FlutterLocalNotificationsPlugin();
  await local.initialize(
    const InitializationSettings(
      android: AndroidInitializationSettings('@drawable/ic_stat_kaede'),
      iOS: DarwinInitializationSettings(
        notificationCategories: PushService._darwinCategories,
      ),
      macOS: DarwinInitializationSettings(
        notificationCategories: PushService._darwinCategories,
      ),
    ),
    onDidReceiveBackgroundNotificationResponse:
        notificationActionBackgroundHandler,
  );
  final android = local.resolvePlatformSpecificImplementation<
      AndroidFlutterLocalNotificationsPlugin>();
  for (final channel in PushService._androidChannels) {
    await android?.createNotificationChannel(channel);
  }
  return local;
}

final class PushService {
  PushService._(
    this._local,
    this._destinations,
    this._healthEvents,
    this._callEvents,
  );

  /// Test-only constructor: builds the service around inert platform
  /// objects so widget tests can exercise the controller without
  /// notification or Firebase channels.
  @visibleForTesting
  PushService.test({
    bool firebaseReady = true,
    Future<void>? firebaseSetup,
    FirebaseMessaging? messaging,
  })  : _local = FlutterLocalNotificationsPlugin(),
        _destinations = StreamController<PushDestination>.broadcast(),
        _healthEvents = StreamController<String?>.broadcast(sync: true),
        _callEvents = StreamController<SystemCallEvent>.broadcast() {
    _messaging = messaging;
    _firebaseReady = firebaseReady;
    _firebaseResolved = firebaseSetup == null;
    _firebaseResolvedFuture = firebaseSetup;
  }

  final FlutterLocalNotificationsPlugin _local;
  FirebaseMessaging? _messaging;
  FirebaseMessaging get _firebaseMessaging =>
      _messaging ??= FirebaseMessaging.instance;
  var _firebaseReady = false;
  var _firebaseResolved = false;
  Future<void>? _firebaseResolvedFuture;
  StreamController<String>? _tokenRefreshBridge;
  final StreamController<PushDestination> _destinations;
  final StreamController<String?> _healthEvents;
  final StreamController<SystemCallEvent> _callEvents;
  final List<StreamSubscription<dynamic>> _subscriptions =
      <StreamSubscription<dynamic>>[];
  static const _nativePushState = MethodChannel('chat.kaede.mobile/push_state');
  PushDestination? _initialDestination;
  SystemCallEvent? _initialCallEvent;
  var _appActive = true;
  EntityRef? _visibleChannel;

  Stream<PushDestination> get destinations => _destinations.stream;
  final _relationshipUpdates = StreamController<void>.broadcast();
  Stream<void> get relationshipUpdates => _relationshipUpdates.stream;
  Stream<String?> get health => _healthEvents.stream;
  final _voipTokenChanges = StreamController<void>.broadcast();
  Stream<void> get voipTokenChanges => _voipTokenChanges.stream;
  Stream<SystemCallEvent> get callEvents => _callEvents.stream;
  bool get remotePushAvailable => _firebaseReady;

  Future<void> setNativeRelayState({
    required RelayPushState state,
    required String installationId,
    required String accountKey,
  }) async {
    try {
      await _nativePushState
          .invokeMethod<void>('setRelayState', <String, String>{
        'home': state.home.value,
        'accountKey': accountKey,
        'installationId': installationId,
        'routeId': state.routeId,
        'wakeSecret': state.wakeSecret,
        if (state.voipRouteId != null) 'voipRouteId': state.voipRouteId!,
        if (state.voipWakeSecret != null)
          'voipWakeSecret': state.voipWakeSecret!,
      });
    } on MissingPluginException {
      // Only iOS extensions consume this native copy.
    }
  }

  Future<String?> voipToken() async {
    if (!Platform.isIOS) return null;
    try {
      return await _nativePushState
          .invokeMethod<String>('voipToken')
          .timeout(const Duration(seconds: 8));
    } on Object {
      return null;
    }
  }

  /// Completes once the optional Firebase setup (see [create]) has finished,
  /// whatever its outcome. Push-token callers await this so a session that
  /// starts before Firebase finishes behaves exactly as if Firebase had
  /// been initialized synchronously at launch.
  Future<void> _ensureFirebaseResolved() {
    if (_firebaseResolved) return Future<void>.value();
    return (_firebaseResolvedFuture ?? Future<void>.value()).timeout(
      const Duration(seconds: 30),
      onTimeout: () => throw const KaedeException(
        code: 'PUSH_PROVIDER_TIMEOUT',
        message:
            'The notification service did not finish starting. Restart Kaede and try again.',
        status: 503,
      ),
    );
  }

  PushDestination? consumeInitialDestination() {
    final destination = _initialDestination;
    _initialDestination = null;
    return destination;
  }

  SystemCallEvent? consumeInitialCallEvent() {
    final event = _initialCallEvent;
    _initialCallEvent = null;
    return event;
  }

  void setAppVisibility({required bool active, EntityRef? visibleChannel}) {
    _appActive = active;
    _visibleChannel = active ? visibleChannel : null;
  }

  void _emitDestination(PushDestination destination) {
    if (_destinations.hasListener) {
      _destinations.add(destination);
    } else {
      _initialDestination = destination;
    }
  }

  void _emitCallEvent(SystemCallEvent event) {
    if (_callEvents.hasListener) {
      _callEvents.add(event);
    } else {
      _initialCallEvent = event;
    }
  }

  static const _androidChannels = <AndroidNotificationChannel>[
    AndroidNotificationChannel('kaede_dms', 'Direct messages',
        description: 'New direct messages', importance: Importance.high),
    AndroidNotificationChannel('kaede_mentions', 'Mentions',
        description: 'Messages that mention you', importance: Importance.high),
    AndroidNotificationChannel('kaede_guilds', 'Guild messages',
        description: 'Guilds configured for all messages',
        importance: Importance.defaultImportance),
    AndroidNotificationChannel('kaede_calls', 'Calls',
        description: 'Incoming calls and voice alerts',
        importance: Importance.max,
        sound:
            UriAndroidNotificationSound('content://settings/system/ringtone'),
        audioAttributesUsage: AudioAttributesUsage.notificationRingtone),
    AndroidNotificationChannel('kaede_moderation', 'Account and moderation',
        description: 'Security and moderation notices',
        importance: Importance.high),
    AndroidNotificationChannel('kaede_activity', 'Background activity',
        description: 'Generic fallback alerts when secure sync is unavailable',
        importance: Importance.high),
    AndroidNotificationChannel('kaede_relationships', 'Friend requests',
        description: 'Incoming and accepted friend requests',
        importance: Importance.high),
  ];

  static const _darwinCategories = <DarwinNotificationCategory>[
    DarwinNotificationCategory('kaede_dms'),
    DarwinNotificationCategory('kaede_mentions'),
    DarwinNotificationCategory('kaede_guilds'),
    DarwinNotificationCategory('kaede_calls'),
    DarwinNotificationCategory('kaede_moderation'),
    DarwinNotificationCategory('kaede_activity'),
    DarwinNotificationCategory('kaede_relationships'),
  ];

  static Future<PushService> create() async {
    final local = FlutterLocalNotificationsPlugin();
    final destinations = StreamController<PushDestination>.broadcast();
    final healthEvents = StreamController<String?>.broadcast(sync: true);
    final callEvents = StreamController<SystemCallEvent>.broadcast();
    final service = PushService._(
      local,
      destinations,
      healthEvents,
      callEvents,
    );
    if (Platform.isIOS) {
      _nativePushState.setMethodCallHandler((call) async {
        if (call.method == 'voipTokenChanged') {
          service._voipTokenChanges.add(null);
        }
      });
    }
    await local.initialize(
      const InitializationSettings(
        android: AndroidInitializationSettings('@drawable/ic_stat_kaede'),
        iOS: DarwinInitializationSettings(
          notificationCategories: _darwinCategories,
        ),
        macOS: DarwinInitializationSettings(
          notificationCategories: _darwinCategories,
        ),
      ),
      onDidReceiveNotificationResponse: (response) {
        final callEvent = systemCallEventForNotificationResponse(response);
        if (callEvent != null) {
          service._emitCallEvent(callEvent);
          return;
        }
        final destination = PushDestination.parse(response.payload);
        if (destination != null) service._emitDestination(destination);
      },
      onDidReceiveBackgroundNotificationResponse:
          notificationActionBackgroundHandler,
    );
    final android = local.resolvePlatformSpecificImplementation<
        AndroidFlutterLocalNotificationsPlugin>();
    for (final channel in _androidChannels) {
      await android?.createNotificationChannel(channel);
    }
    // The cold-launch deep link must be resolved before the service is
    // returned so the session restore finds the tapped conversation.
    final launch = await local.getNotificationAppLaunchDetails();
    final launchResponse = launch?.notificationResponse;
    if (launchResponse != null) {
      service._initialCallEvent =
          systemCallEventForNotificationResponse(launchResponse);
      if (service._initialCallEvent == null) {
        service._initialDestination = PushDestination.parse(
          launchResponse.payload,
        );
      }
    }
    // Firebase setup is optional (self-hosters may ship without
    // credentials) and is slower than the launch-critical path above, so it
    // runs in the background. Token callers await its outcome via
    // [_ensureFirebaseResolved].
    service._firebaseResolvedFuture = service._initializeFirebase();
    return service;
  }

  Future<void> _initializeFirebase() async {
    DebugLog.instance.record(DebugEvent.firebaseStarting);
    var ready = false;
    try {
      await Firebase.initializeApp();
      FirebaseMessaging.onBackgroundMessage(
        firebaseMessagingBackgroundHandler,
      );
      ready = true;
      DebugLog.instance.record(DebugEvent.firebaseReady);
    } on Object catch (error) {
      DebugLog.instance.record(DebugEvent.firebaseFailed, error: error);
      // Self-hosters can ship without Firebase credentials. Foreground local
      // notifications continue to work; closed-app push remains unavailable.
    } finally {
      _firebaseReady = ready;
      _firebaseResolved = true;
    }
    if (ready) {
      await _startFirebaseListeners();
    }
    _finishTokenRefreshBridge();
  }

  Future<void> _startFirebaseListeners() async {
    _subscriptions.add(FirebaseMessaging.onMessage.listen(
      _showRemoteMessage,
      onError: (_) => _reportHealth(
        'Background notification delivery was interrupted. Open Kaede to refresh messages while it reconnects.',
      ),
    ));
    _subscriptions.add(FirebaseMessaging.onMessageOpenedApp.listen((message) {
      final destination = PushDestination.parse(message.data);
      if (destination != null) _emitDestination(destination);
    }));
    final initialMessage = await _firebaseMessaging.getInitialMessage();
    final initialDestination = PushDestination.parse(initialMessage?.data);
    if (initialDestination != null) _emitDestination(initialDestination);
  }

  Future<void> _showRemoteMessage(RemoteMessage message) async {
    try {
      final data = Map<String, dynamic>.of(message.data);
      final enriched = Platform.isIOS && data.containsKey('kaede_nse_payload');
      final raw = enriched ? data.remove('kaede_nse_payload') : null;
      final signature = enriched ? data.remove('kaede_nse_signature') : null;
      if (enriched) {
        for (final key in const [
          'screen',
          'channel_ref',
          'message_ref',
          'kaede_cleanup'
        ]) {
          data.remove(key);
        }
      }
      final wake = OpaquePushWake.parse(data);
      if (wake == null) return;
      final relay = await const SessionVault().readRelayPushState();
      if (!await authenticatePushWake(wake, relay)) return;
      final _PushRedemption redemption;
      if (enriched) {
        if (wake.version != 2 ||
            relay == null ||
            raw is! String ||
            signature is! String) {
          return;
        }
        final expected = await Hmac.sha256().calculateMac(
          utf8.encode('kaede-nse-v1\n${wake.wakeMac}\n$raw'),
          secretKey: SecretKey(
              base64Url.decode(base64Url.normalize(relay.wakeSecret))),
        );
        if (expected != Mac(base64.decode(signature)) || raw.isEmpty) return;
        final json = jsonDecode(utf8.decode(base64.decode(raw)));
        if (json is! Map<String, Object?>) return;
        final session = await const SessionVault().read();
        if (session?.instance != relay.home ||
            (await const SessionVault().readRelayPushState())?.routeId !=
                wake.routeId) {
          return;
        }
        redemption = _PushRedemption(
            notification: PushNotificationEnvelope.parse(json),
            accountKey: session?.accountKey);
      } else {
        redemption = await _redeemOpaqueWake(wake);
      }
      final notification = redemption.notification;
      if (notification != null) {
        _reportHealth(null);
        if (notification.isVisibleConversation(
            active: _appActive, channel: _visibleChannel)) {
          return;
        }
        try {
          await _displayRedeemedNotification(
              _local, notification, redemption.accountKey);
        } finally {
          // A delayed request may already have been accepted on another device.
          if (notification.kind == NotificationKind.relationship &&
              !_relationshipUpdates.isClosed) {
            _relationshipUpdates.add(null);
          }
        }
      } else if (redemption.showFallback) {
        _reportHealth(
          'Notification details could not be fetched securely. A private fallback alert was shown; open Kaede to refresh.',
        );
        await show(
          id: stableNotificationId(wake.eventToken),
          kind: NotificationKind.activity,
          title: 'Kaede Chat',
          body: 'New activity is waiting in Kaede.',
        );
      }
    } on Object {
      _reportHealth(
        'A background notification could not be displayed. Open Kaede to view the message and retry notification delivery.',
      );
    }
  }

  void _reportHealth(String? warning) {
    if (!_healthEvents.isClosed) _healthEvents.add(warning);
  }

  Future<bool> requestPermission() async {
    DebugLog.instance.record(DebugEvent.permissionRequested);
    await _ensureFirebaseResolved();
    var localAllowed = true;
    if (Platform.isAndroid) {
      final android = _local.resolvePlatformSpecificImplementation<
          AndroidFlutterLocalNotificationsPlugin>();
      localAllowed = await android?.requestNotificationsPermission() ?? true;
      if (localAllowed) await android?.requestFullScreenIntentPermission();
    } else {
      localAllowed = await _local
              .resolvePlatformSpecificImplementation<
                  IOSFlutterLocalNotificationsPlugin>()
              ?.requestPermissions(alert: true, badge: true, sound: true) ??
          true;
    }
    if (!_firebaseReady) return localAllowed;
    final settings = await _firebaseMessaging.requestPermission(
      alert: true,
      badge: true,
      sound: true,
    );
    final allowed = localAllowed && _isAuthorized(settings.authorizationStatus);
    DebugLog.instance.record(
        allowed ? DebugEvent.permissionGranted : DebugEvent.permissionDenied);
    return allowed;
  }

  Future<bool> permissionGranted() async {
    await _ensureFirebaseResolved();
    final localAllowed = Platform.isAndroid
        ? await _local
                .resolvePlatformSpecificImplementation<
                    AndroidFlutterLocalNotificationsPlugin>()
                ?.areNotificationsEnabled() ??
            true
        : true;
    if (!localAllowed || !_firebaseReady) return localAllowed;
    final settings = await _firebaseMessaging.getNotificationSettings();
    return localAllowed && _isAuthorized(settings.authorizationStatus);
  }

  bool _isAuthorized(AuthorizationStatus status) =>
      status == AuthorizationStatus.authorized ||
      status == AuthorizationStatus.provisional;

  /// Returns a provider token without unexpectedly opening an OS permission
  /// sheet during session restoration. Permission is requested only from an
  /// explicit settings action.
  Future<String?> pushToken({bool requestPermission = false}) async {
    DebugLog.instance.record(DebugEvent.tokenRequested);
    final allowed = requestPermission
        ? await this.requestPermission()
        : await permissionGranted();
    if (!allowed) return null;
    await _ensureFirebaseResolved();
    if (!_firebaseReady) return null;
    // FlutterFire checks for the APNs token before requesting an FCM token.
    // Permission can be granted before Apple's registration callback arrives.
    for (var attempt = 0;; attempt += 1) {
      try {
        final token = await _firebaseMessaging.getToken().timeout(
              const Duration(seconds: 30),
              onTimeout: () => throw const KaedeException(
                code: 'PUSH_TOKEN_TIMEOUT',
                message:
                    'The phone did not return a notification token. Check your connection and Google Play services on Android, then retry.',
                status: 503,
              ),
            );
        DebugLog.instance.record(token == null || token.isEmpty
            ? DebugEvent.tokenFailed
            : DebugEvent.tokenReady);
        return token;
      } on FirebaseException catch (error) {
        DebugLog.instance.record(
            error.code == 'apns-token-not-set'
                ? DebugEvent.tokenPending
                : DebugEvent.tokenFailed,
            error: error,
            attempt: attempt + 1);
        if (error.code == 'apns-token-not-set') {
          if (attempt < 20) {
            await Future<void>.delayed(const Duration(milliseconds: 500));
            continue;
          }
          throw KaedeException(
            details: {'provider_code': error.code},
            code: 'PUSH_TOKEN_UNAVAILABLE',
            message:
                'Apple notification registration is not ready. Check your connection and try enabling notifications again in a moment.',
            status: 503,
          );
        }
        throw KaedeException(
          details: {'provider_code': error.code},
          code: 'PUSH_TOKEN_UNAVAILABLE',
          message:
              'The phone could not connect to its notification service. Check your connection and try again. If this continues, contact support.',
          status: 503,
        );
      }
    }
  }

  /// Forwards token refreshes to listeners that subscribed before the
  /// background Firebase setup finished.
  Stream<String> get tokenRefresh {
    if (_firebaseReady) return _firebaseMessaging.onTokenRefresh;
    if (_firebaseResolved) return const Stream<String>.empty();
    final existing = _tokenRefreshBridge;
    if (existing != null) return existing.stream;
    final bridge = StreamController<String>.broadcast();
    _tokenRefreshBridge = bridge;
    _firebaseResolvedFuture?.whenComplete(_finishTokenRefreshBridge);
    return bridge.stream;
  }

  void _finishTokenRefreshBridge() {
    final bridge = _tokenRefreshBridge;
    if (bridge == null) return;
    _tokenRefreshBridge = null;
    if (!_firebaseReady) {
      unawaited(bridge.close());
      return;
    }
    _subscriptions.add(_firebaseMessaging.onTokenRefresh.listen(
      bridge.add,
      onError: bridge.addError,
    ));
  }

  bool get remoteDeliveryAvailable => _firebaseReady;

  Future<void> show({
    required int id,
    required NotificationKind kind,
    required String title,
    required String body,
    String? payload,
    String? senderName,
    EntityRef? senderRef,
    Uri? senderAvatarUri,
    DateTime? sentAt,
  }) async {
    await _showLocalNotification(
      _local,
      id: id,
      kind: kind,
      title: title,
      body: body,
      payload: payload,
      senderName: senderName,
      senderKey: senderRef?.wire,
      sentAt: sentAt,
    );
    if (!Platform.isAndroid) return;
    final avatarPath = await _notificationAvatar(senderAvatarUri);
    if (avatarPath == null || !await _stillDelivered(_local, id, payload)) {
      return;
    }
    await _showLocalNotification(
      _local,
      id: id,
      kind: kind,
      title: title,
      body: body,
      payload: payload,
      senderName: senderName,
      senderKey: senderRef?.wire,
      senderAvatarPath: avatarPath,
      sentAt: sentAt,
    );
  }

  // Coalesce snapshot and gateway updates into one tray lookup per batch.
  final _resolutions = <NotificationResolution>[];

  void dismissResolved(NotificationResolution resolution) {
    if (!Platform.isIOS && !Platform.isAndroid) return;
    _resolutions.add(resolution);
    if (_resolutions.length == 1) {
      scheduleMicrotask(() {
        final batch = _resolutions.toList();
        _resolutions.clear();
        // OS failures must never turn a successful read or action into a retry.
        _removeDelivered(batch).ignore();
      });
    }
  }

  Future<void> _removeDelivered(List<NotificationResolution> batch) async {
    bool resolved(String? payload) =>
        batch.any((item) => item.matches(payload));
    if (Platform.isIOS) {
      // APNs identifiers are strings and cannot be cancelled by plugin ID.
      final delivered = await _nativePushState
          .invokeMapMethod<String, String>('deliveredNotifications');
      if (delivered == null) return;
      final ids = [
        for (final entry in delivered.entries)
          if (resolved(entry.value)) entry.key
      ];
      if (ids.isNotEmpty) {
        await _nativePushState.invokeMethod<void>('removeNotifications', ids);
      }
      return;
    }
    for (final item in await _local.getActiveNotifications()) {
      final id = item.id;
      if (id != null && resolved(item.tag)) {
        await _local.cancel(id, tag: item.tag);
      }
    }
  }

  Future<void> dismissCall(String callId, {String? account}) {
    if (Platform.isIOS && account != null) {
      dismissResolved(NotificationResolution(account, endedCall: callId));
    }
    return _local.cancel(stableNotificationId(callId));
  }

  Future<void> dispose() async {
    for (final subscription in _subscriptions) {
      await subscription.cancel();
    }
    if (Platform.isIOS) _nativePushState.setMethodCallHandler(null);
    await _voipTokenChanges.close();
    await _tokenRefreshBridge?.close();
    await _destinations.close();
    await _healthEvents.close();
    await _relationshipUpdates.close();
    await _callEvents.close();
  }
}

Future<void> _displayRedeemedNotification(
  FlutterLocalNotificationsPlugin local,
  PushNotificationEnvelope notification,
  String? accountKey,
) async {
  if (accountKey == null || await _notificationAccount() != accountKey) {
    return;
  }
  final id = stableNotificationId(
    notification.eventRef ??
        notification.destination?.message?.wire ??
        notification.destination?.channel?.wire ??
        '${notification.kind}:${notification.title}:${notification.sentAt}',
  );
  final callPayload = notification.kind == NotificationKind.call &&
          notification.eventRef != null &&
          notification.destination?.channel != null
      ? PushCallPayload.parse(<String, String>{
          'call_ref': notification.eventRef!,
          'channel_ref': notification.destination!.channel!.wire,
          'caller_name': notification.title,
        })
      : null;
  if (callPayload != null && (Platform.isAndroid || Platform.isIOS)) {
    if (await SystemCallService.showIncomingNative(
          callId: callPayload.call.wire,
          channelRef: callPayload.channel.wire,
          callerName: callPayload.callerName,
          accountKey: accountKey,
        ) ||
        await _notificationAccount() != accountKey) {
      return;
    }
  }
  final payload = callPayload?.encode() ??
      notification.destination?.encode(
          account: accountKey,
          event: notification.kind == NotificationKind.relationship
              ? notification.eventRef
              : null);
  await _showLocalNotification(
    local,
    id: id,
    kind: notification.kind,
    title: notification.title,
    body: notification.body,
    payload: payload,
    senderName: notification.senderName,
    senderKey: notification.senderRef?.wire,
    sentAt: notification.sentAt,
  );
  if (!Platform.isAndroid) return;
  final avatarPath = await _notificationAvatar(notification.senderAvatarUri);
  if (avatarPath == null ||
      await _notificationAccount() != accountKey ||
      !await _stillDelivered(local, id, payload)) {
    return;
  }
  await _showLocalNotification(
    local,
    id: id,
    kind: notification.kind,
    title: notification.title,
    body: notification.body,
    payload: payload,
    senderName: notification.senderName,
    senderKey: notification.senderRef?.wire,
    senderAvatarPath: avatarPath,
    sentAt: notification.sentAt,
  );
}

// A slow avatar download must not repost a dismissed message.
Future<bool> _stillDelivered(
    FlutterLocalNotificationsPlugin local, int id, String? tag) async {
  try {
    return (await local.getActiveNotifications())
        .any((item) => item.id == id && item.tag == tag);
  } on Object {
    return false;
  }
}

const _maximumNotificationAvatarBytes = 512 * 1024;
const _maximumNotificationAvatarFiles = 64;

Future<String?> _notificationAvatar(Uri? initialUri) async {
  if (initialUri == null || !_safePublicAvatarUri(initialUri)) return null;
  File? partial;
  final client = HttpClient()..connectionTimeout = const Duration(seconds: 3);
  try {
    final directory = Directory(
      '${(await getTemporaryDirectory()).path}/kaede-notification-avatars',
    );
    await directory.create(recursive: true);
    final hash = initialUri.pathSegments[2];
    final host = initialUri.host.replaceAll(RegExp(r'[^a-z0-9.-]'), '_');
    final cached = File('${directory.path}/$host-$hash.img');
    if (await cached.exists()) {
      final length = await cached.length();
      if (length > 0 && length <= _maximumNotificationAvatarBytes) {
        await cached.setLastModified(DateTime.now());
        return cached.path;
      }
      await cached.delete();
    }

    var uri = initialUri;
    for (var redirects = 0; redirects <= 3; redirects += 1) {
      final request = await client.getUrl(uri);
      request.followRedirects = false;
      request.headers.set(HttpHeaders.acceptHeader, 'image/*');
      final response =
          await request.close().timeout(const Duration(seconds: 3));
      if (const <int>{301, 302, 303, 307, 308}.contains(response.statusCode)) {
        final location = response.headers.value(HttpHeaders.locationHeader);
        await response.drain<void>();
        if (location == null || redirects == 3) return null;
        final redirected = uri.resolve(location);
        if (!_safeHttpsUri(redirected)) return null;
        uri = redirected;
        continue;
      }
      if (response.statusCode != HttpStatus.ok ||
          response.headers.contentType?.primaryType != 'image' ||
          response.contentLength > _maximumNotificationAvatarBytes) {
        await response.drain<void>();
        return null;
      }

      partial = File(
        '${cached.path}.${DateTime.now().microsecondsSinceEpoch}.part',
      );
      final sink = partial.openWrite();
      var received = 0;
      try {
        await response.timeout(const Duration(seconds: 3)).forEach((chunk) {
          received += chunk.length;
          if (received > _maximumNotificationAvatarBytes) {
            throw const FormatException('notification avatar is too large');
          }
          sink.add(chunk);
        });
        await sink.flush();
      } finally {
        await sink.close();
      }
      if (received == 0) return null;
      try {
        await partial.rename(cached.path);
      } on FileSystemException {
        if (!await cached.exists()) rethrow;
      }
      partial = null;
      unawaited(_pruneNotificationAvatars(directory));
      return cached.path;
    }
  } on Object {
    return null;
  } finally {
    client.close(force: true);
    if (partial != null && await partial.exists()) {
      await partial.delete();
    }
  }
  return null;
}

bool _safePublicAvatarUri(Uri uri) =>
    _safeHttpsUri(uri) &&
    uri.pathSegments.length == 4 &&
    uri.pathSegments[0] == 'media' &&
    uri.pathSegments[1] == 'assets' &&
    RegExp(r'^[0-9a-f]{64}$').hasMatch(uri.pathSegments[2]) &&
    uri.pathSegments[3] == 'thumbnail_128';

bool _safeHttpsUri(Uri uri) =>
    uri.scheme == 'https' &&
    uri.host.isNotEmpty &&
    uri.userInfo.isEmpty &&
    !uri.hasFragment;

Future<void> _pruneNotificationAvatars(Directory directory) async {
  try {
    final files = await directory
        .list()
        .where((entry) => entry is File && !entry.path.endsWith('.part'))
        .cast<File>()
        .toList();
    if (files.length <= _maximumNotificationAvatarFiles) return;
    final dated = <(File, DateTime)>[];
    for (final file in files) {
      dated.add((file, (await file.stat()).modified));
    }
    dated.sort((left, right) => right.$2.compareTo(left.$2));
    for (final item in dated.skip(_maximumNotificationAvatarFiles)) {
      await item.$1.delete();
    }
  } on Object {
    // Avatar cache cleanup is best effort.
  }
}

Future<void> _showLocalNotification(
  FlutterLocalNotificationsPlugin local, {
  required int id,
  required NotificationKind kind,
  required String title,
  required String body,
  String? payload,
  String? senderName,
  String? senderKey,
  String? senderAvatarPath,
  DateTime? sentAt,
}) async {
  final callPayload =
      kind == NotificationKind.call ? PushCallPayload.parse(payload) : null;
  final channel = switch (kind) {
    NotificationKind.directMessage => PushService._androidChannels[0],
    NotificationKind.mention => PushService._androidChannels[1],
    NotificationKind.guildMessage => PushService._androidChannels[2],
    NotificationKind.call => PushService._androidChannels[3],
    NotificationKind.moderation => PushService._androidChannels[4],
    NotificationKind.activity => PushService._androidChannels[5],
    NotificationKind.relationship => PushService._androidChannels[6],
  };
  final interruptionLevel = switch (kind) {
    NotificationKind.call => InterruptionLevel.timeSensitive,
    NotificationKind.directMessage ||
    NotificationKind.mention ||
    NotificationKind.moderation ||
    NotificationKind.relationship ||
    NotificationKind.activity =>
      InterruptionLevel.active,
    NotificationKind.guildMessage => InterruptionLevel.passive,
  };
  final sender = senderName == null
      ? null
      : Person(
          name: senderName,
          key: senderKey,
          icon: senderAvatarPath == null
              ? null
              : BitmapFilePathAndroidIcon(senderAvatarPath),
        );
  final style = sender == null
      ? null
      : MessagingStyleInformation(
          const Person(name: 'You', key: 'kaede-current-user'),
          conversationTitle:
              kind == NotificationKind.directMessage ? null : title,
          groupConversation: kind != NotificationKind.directMessage,
          messages: <Message>[
            Message(body, sentAt ?? DateTime.now().toUtc(), sender),
          ],
        );
  await local.show(
    id,
    title,
    body,
    NotificationDetails(
      android: AndroidNotificationDetails(
        channel.id,
        channel.name,
        // Android exposes the tag but not the tap payload on active alerts.
        tag: callPayload == null ? payload : null,
        channelDescription: channel.description,
        icon: '@drawable/ic_stat_kaede',
        largeIcon: senderAvatarPath == null
            ? null
            : FilePathAndroidBitmap(senderAvatarPath),
        styleInformation: style,
        visibility: NotificationVisibility.private,
        category: callPayload != null
            ? AndroidNotificationCategory.call
            : sender == null
                ? null
                : AndroidNotificationCategory.message,
        importance: channel.importance,
        priority: callPayload == null ? Priority.defaultPriority : Priority.max,
        fullScreenIntent: callPayload != null,
        autoCancel: callPayload == null,
        ongoing: callPayload != null,
        timeoutAfter: callPayload == null ? null : 60000,
        // Android's FLAG_INSISTENT repeats the alert until dismissal or timeout.
        additionalFlags: callPayload == null ? null : Int32List.fromList([4]),
        sound: channel.sound,
        audioAttributesUsage: channel.audioAttributesUsage,
        actions: callPayload == null
            ? null
            : const <AndroidNotificationAction>[
                AndroidNotificationAction(
                  _declineCallAction,
                  'Decline',
                  showsUserInterface: true,
                  cancelNotification: true,
                ),
                AndroidNotificationAction(
                  _answerCallAction,
                  'Answer',
                  showsUserInterface: true,
                  cancelNotification: true,
                  semanticAction: SemanticAction.call,
                ),
              ],
        onlyAlertOnce: true,
      ),
      iOS: DarwinNotificationDetails(
        presentAlert: true,
        presentBadge: true,
        presentSound: true,
        presentBanner: true,
        presentList: true,
        categoryIdentifier: channel.id,
        threadIdentifier: channel.id,
        interruptionLevel: interruptionLevel,
      ),
    ),
    payload: payload,
  );
}
