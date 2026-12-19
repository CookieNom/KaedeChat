import 'dart:convert';
import 'dart:io';

import 'package:connectivity_plus/connectivity_plus.dart';
import 'package:dio/dio.dart';
import 'package:firebase_core/firebase_core.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:kaede_mobile/src/api/api_client.dart';
import 'package:kaede_mobile/src/auth/session_vault.dart';
import 'package:kaede_mobile/src/core/debug_log.dart';
import 'package:kaede_mobile/src/core/errors.dart';
import 'package:kaede_mobile/src/features/settings/debug_settings.dart';
import 'package:kaede_mobile/src/theme/kaede_theme.dart';
import 'package:package_info_plus/package_info_plus.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:web_socket_channel/web_socket_channel.dart';

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  setUp(() => SharedPreferences.setMockInitialValues({}));

  test(
      'logging is opt-in, bounded, cleared on disable, and preference persists',
      () async {
    final log = DebugLog();
    await log.initialize();
    log.record(DebugEvent.apiResponse, status: 200);
    expect(log.text, isEmpty);
    await log.setEnabled(true);
    for (var i = 0; i <= DebugLog.capacity; i++) {
      log.record(DebugEvent.tokenPending, attempt: i);
    }
    expect(log.text.split('\n'), hasLength(DebugLog.capacity));
    expect(log.text, isNot(contains('attempt=0\n')));
    expect(log.text, contains('attempt=${DebugLog.capacity}'));
    final restarted = DebugLog();
    await restarted.initialize();
    expect(restarted.enabled, isTrue);
    expect(restarted.text, contains('appStarted'));
    expect(restarted.text, isNot(contains('tokenPending')));
    await log.clear();
    expect(log.text, isEmpty);
    log.record(DebugEvent.apiResponse, status: 200);
    await log.setEnabled(false);
    await log.setEnabled(true);
    expect(log.text, isEmpty);
    await log.setEnabled(false);
    final disabled = DebugLog();
    await disabled.initialize();
    expect(disabled.enabled, isFalse);
  });

  test(
      'large events rotate before the event count limit and clear resets the budget',
      () async {
    final log = DebugLog();
    await log.setEnabled(true);
    for (var i = 0; i < DebugLog.capacity; i++) {
      log.record(DebugEvent.uploadFailed,
          upload: i,
          step: 'transfer',
          elapsed: const Duration(minutes: 2),
          error: const SocketException('Connection reset by peer',
              osError: OSError('private-network', 54)));
    }
    expect(utf8.encode(log.text).length,
        lessThanOrEqualTo(DebugLog.maxEventBytes));
    expect(log.text.split('\n').length, lessThan(DebugLog.capacity));
    expect(log.text, isNot(contains('upload=0 ')));
    expect(log.text, contains('upload=${DebugLog.capacity - 1} '));
    await log.clear();
    for (var i = 0; i < DebugLog.capacity; i++) {
      log.record(DebugEvent.appReady);
    }
    expect(log.text.split('\n'), hasLength(DebugLog.capacity));
  });

  test('only diagnostic metadata is retained from provider and network errors',
      () async {
    final log = DebugLog();
    await log.setEnabled(true);
    log.record(DebugEvent.tokenFailed,
        error: FirebaseException(
          plugin: 'firebase_messaging',
          code: 'apns-token-not-set',
          message: 'private-token-secret',
        ));
    log.record(DebugEvent.apiFailed,
        status: 403,
        error: DioException(
          requestOptions: RequestOptions(
            path:
                'https://private-server-secret/path?secret=private-query-secret',
            headers: {'Authorization': 'private-auth-secret'},
            data: {'message': 'private-message-secret'},
          ),
          message: 'private-exception-secret',
          error: 'private-error-secret',
          type: DioExceptionType.badResponse,
        ));
    log.record(DebugEvent.apiResponse,
        response: Response<Object?>(
          requestOptions: RequestOptions(path: '/private-path'),
          statusCode: 200,
          headers: Headers.fromMap({
            'content-type': ['text/html; private-parameter'],
            'set-cookie': ['private-cookie'],
          }),
          data: 'private-page',
        ));
    expect(log.text, contains('status=200 content=html'));
    expect(log.text, contains('code=apns-token-not-set'));
    expect(log.text, contains('code=badResponse'));
    expect(log.text, contains('status=403'));
    expect(log.text, isNot(contains('private-')));
    log.record(DebugEvent.tokenFailed,
        error: FirebaseException(
          plugin: 'firebase_messaging',
          code: 'unknown\nprivate-injected-secret',
        ));
    expect(log.text, isNot(contains('private-')));
  });

  test('API diagnostics identify nested TLS failures without request data',
      () async {
    final log = DebugLog.instance;
    await log.setEnabled(true);
    addTearDown(() => log.setEnabled(false));
    final dio = Dio(BaseOptions(baseUrl: 'https://private-host.example'));
    final api = KaedeApiClient(vault: const SessionVault(), httpClient: dio);
    dio.interceptors.add(InterceptorsWrapper(onRequest: (request, handler) {
      handler.reject(
          DioException(
              requestOptions: request,
              error: const HandshakeException(
                  'private-handshake',
                  OSError(
                      'CERTIFICATE_VERIFY_FAILED: unable to get local issuer certificate private-issuer',
                      1))),
          true);
    }));
    await expectLater(
        api.getJson('/api/v1/guilds/private-id/onboarding',
            query: {'token': 'private-token'}),
        throwsA(isA<KaedeException>()));
    expect(log.text, contains('apiFailed method=GET operation=onboarding'));
    expect(log.text, contains('elapsedMs='));
    expect(
        log.text,
        contains(
            'cause=HandshakeException failure=certificateIssuer osCode=1'));
    expect(log.text, contains('response=none'));
    expect(log.text, isNot(contains('private-')));
  });

  test('gateway errors preserve socket categories across network changes',
      () async {
    final log = DebugLog();
    await log.setEnabled(true);
    log.connectivity([ConnectivityResult.wifi]);
    log.record(DebugEvent.gatewayFailed,
        step: 'open',
        error: WebSocketChannelException.from(const SocketException(
            'Failed host lookup: private-host',
            osError: OSError('private-detail', 8))));
    log.connectivity([ConnectivityResult.mobile]);
    log.record(DebugEvent.gatewayFailed,
        step: 'stream',
        error: const SocketException('private-host',
            osError: OSError('Connection reset by peer', 54)));
    expect(log.text, contains('connectivity step=wifi'));
    expect(log.text, contains('failure=dns osCode=8'));
    expect(log.text, contains('connectivity step=mobile'));
    expect(log.text, contains('failure=connectionReset osCode=54'));
    expect(log.text, isNot(contains('private-')));
  });

  for (final platform in [TargetPlatform.android, TargetPlatform.iOS]) {
    testWidgets('debug settings opt in, copy, clear and disable on $platform',
        (tester) async {
      addTearDown(tester.view.resetPhysicalSize);
      addTearDown(tester.view.resetDevicePixelRatio);
      tester.view.devicePixelRatio = 1;
      final log = DebugLog.instance;
      await log.setEnabled(false);
      addTearDown(() => log.setEnabled(false));
      PackageInfo.setMockInitialValues(
          appName: 'Kaede',
          packageName: 'chat.kaede.mobile',
          version: '0.1.59',
          buildNumber: '1',
          buildSignature: 'test');
      String? copied;
      var failCopy = true;
      tester.binding.defaultBinaryMessenger
          .setMockMethodCallHandler(SystemChannels.platform, (call) async {
        if (call.method == 'Clipboard.setData') {
          if (failCopy) throw PlatformException(code: 'clipboard-unavailable');
          copied = (call.arguments as Map)['text'] as String;
        }
        return null;
      });
      addTearDown(() => tester.binding.defaultBinaryMessenger
          .setMockMethodCallHandler(SystemChannels.platform, null));
      var cleared = 0;
      await tester.pumpWidget(MaterialApp(
          theme: kaedeTheme().copyWith(platform: platform),
          home: Scaffold(
              body: SingleChildScrollView(
                  padding: const EdgeInsets.all(16),
                  child: DebugSettings(clearCache: () async {
                    cleared++;
                  })))));
      await tester.tap(find.text('Clear device cache'));
      await tester.pumpAndSettle();
      expect(cleared, 1);
      expect(find.text('Device cache cleared.'), findsOneWidget);
      expect(find.text('Copy debug log'), findsNothing);
      await tester.tap(find.text('Debug logging'));
      await tester.pumpAndSettle();
      expect(log.enabled, isTrue);
      expect(
          (await SharedPreferences.getInstance())
              .getBool(DebugLog.preferenceKey),
          isTrue);
      for (final size in [const Size(390, 844), const Size(1280, 900)]) {
        tester.view.physicalSize = size;
        await tester.pumpAndSettle();
        final copy = find.text('Copy debug log');
        final clear = find.text('Clear log');
        expect(tester.getRect(copy).right, lessThanOrEqualTo(size.width));
        expect(tester.getRect(clear).bottom, lessThanOrEqualTo(size.height));
        expect(tester.takeException(), isNull);
      }
      log.record(DebugEvent.tokenPending, attempt: 1);
      await tester.tap(find.text('Copy debug log'));
      await tester.pumpAndSettle();
      expect(find.text('Could not complete this action. Try again.'),
          findsOneWidget);
      failCopy = false;
      await tester.tap(find.text('Copy debug log'));
      await tester.pumpAndSettle();
      expect(copied, contains('Version: 0.1.59 (1)'));
      expect(copied, contains('tokenPending'));
      expect(find.text('Diagnostics copied'), findsOneWidget);
      await tester.tap(find.text('Clear log'));
      await tester.pumpAndSettle();
      expect(log.text, isEmpty);
      expect(find.text('Debug log cleared.'), findsOneWidget);
      await tester.tap(find.text('Debug logging'));
      await tester.pumpAndSettle();
      expect(log.enabled, isFalse);
      expect(find.text('Copy debug log'), findsNothing);
    });
  }
}
