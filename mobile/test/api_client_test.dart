import 'dart:async';
import 'dart:io';
import 'dart:typed_data';

import 'package:dio/dio.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:kaede_mobile/src/api/api_client.dart';
import 'package:kaede_mobile/src/api/kaede_repository.dart';
import 'package:kaede_mobile/src/app/mobile_controller.dart';
import 'package:kaede_mobile/src/auth/session_vault.dart';
import 'package:kaede_mobile/src/core/debug_log.dart';
import 'package:kaede_mobile/src/core/errors.dart';
import 'package:kaede_mobile/src/core/refs.dart';
import 'package:kaede_mobile/src/domain/models.dart';
import 'package:kaede_mobile/src/gateway/gateway_client.dart';
import 'package:kaede_mobile/src/platform/push_service.dart';
import 'package:mocktail/mocktail.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'local_database_test.dart' show seededDatabase;

final class _StorageClient extends Mock implements HttpClient {}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  test('friend requests qualify local usernames using the signed-in instance',
      () async {
    FlutterSecureStorage.setMockInitialValues({});
    final adapter = _JsonAdapter('{}');
    final api = KaedeApiClient(
      vault: const SessionVault(),
      httpClient: Dio()..httpClientAdapter = adapter,
    );
    await api.useTokens(SessionTokens(
      instance: Domain('chat.example'),
      userRef: EntityRef.parse('1@chat.example'),
      accessToken: 'access',
      refreshToken: 'refresh',
    ));
    final repository = KaedeRepository(api);

    for (final entry in {
      'cookie': 'cookie@chat.example',
      ' @Cookie ': 'Cookie@chat.example',
      'cookie.name': 'cookie.name@chat.example',
      'ab': 'ab@chat.example',
      ' cookie@remote.example ': 'cookie@remote.example',
      '@cookie@remote.example': '@cookie@remote.example',
      'cookie@': 'cookie@',
      'cookie name': 'cookie name',
    }.entries) {
      await repository.requestFriend(entry.key);
      expect(adapter.request?.method, 'POST');
      expect(adapter.request?.path, '/api/v1/users/@me/relationships');
      expect(adapter.request?.data, {'handle': entry.value});
      expect(adapter.request?.baseUrl, 'https://chat.example');
    }
  });

  group('attachment diagnostics', () {
    final log = DebugLog.instance;
    final channel = EntityRef.parse('1@private-chat.example');
    setUp(() async {
      SharedPreferences.setMockInitialValues({});
      await log.setEnabled(true);
      addTearDown(() => log.setEnabled(false));
    });

    test('a missing file fails before ticket creation and hides the path',
        () async {
      final folder = await Directory.systemTemp.createTemp();
      addTearDown(() => folder.delete());
      final repository =
          KaedeRepository(KaedeApiClient(vault: const SessionVault()));
      await expectLater(
          repository.uploadAttachmentFile(
            channel: channel,
            filename: 'private-name',
            contentType: 'application/octet-stream',
            file: File('${folder.path}/private-file'),
          ),
          throwsA(isA<FileSystemException>()));
      expect(log.text, contains('uploadFailed step=inspect'));
      expect(log.text, contains('failure=fileSystem'));
      expect(log.text, isNot(contains('private-')));
      expect(log.text, isNot(contains('attachmentTicket')));
    });

    test(
        'streaming preserves the underlying connection failure before mapping it',
        () async {
      final folder = await Directory.systemTemp.createTemp();
      addTearDown(() => folder.delete(recursive: true));
      final file =
          await File('${folder.path}/private-file').writeAsBytes([1, 2, 3]);
      const url =
          'https://private-storage.example/private-path?signature=private-secret';
      final storage = _StorageClient();
      when(() => storage.putUrl(Uri.parse(url))).thenThrow(
          const SocketException('Failed host lookup: private-storage.example'));
      final api = KaedeApiClient(vault: const SessionVault());
      await HttpOverrides.runZoned(() async {
        await expectLater(
            api.putPresignedFile(url, file,
                contentType: 'application/octet-stream'),
            throwsA(isA<KaedeException>()
                .having((error) => error.code, 'code', 'UPLOAD_FAILED')));
      }, createHttpClient: (_) => storage);
      expect(log.text, contains('uploadFailed step=connect'));
      expect(log.text, contains('failure=dns'));
      expect(log.text, isNot(contains('private-')));
      expect('uploadFailed'.allMatches(log.text), hasLength(1));
    });

    for (final status in [200, 403]) {
      test('ticket and storage share one upload with storage status $status',
          () async {
        final api = KaedeApiClient(
            vault: const SessionVault(),
            httpClient: Dio(
                BaseOptions(baseUrl: 'https://private-chat.example'))
              ..httpClientAdapter = _JsonAdapter(
                  '{"id":"2","origin_domain":"private-chat.example","upload_url":"https://private-storage.example/private-path?signature=private-secret"}'));
        api.uploadClient.httpClientAdapter = _JsonAdapter('{}', status: status);
        final upload = KaedeRepository(api).uploadAttachment(
            channel: channel,
            filename: 'private-name',
            contentType: 'application/octet-stream',
            bytes: [1, 2, 3]);
        if (status == 200) {
          expect((await upload).id.value, '2');
        } else {
          await expectLater(upload, throwsA(isA<KaedeException>()));
        }
        final lines = log.text.split('\n');
        expect(lines.where((line) => line.contains('uploadStarted')),
            hasLength(1));
        expect(log.text, contains('operation=attachmentTicket'));
        expect(log.text, contains('size=under1MiB'));
        final terminal = lines.singleWhere((line) =>
            line.contains('uploadCompleted') || line.contains('uploadFailed'));
        expect(
            terminal,
            contains(status == 200
                ? 'uploadCompleted'
                : 'uploadFailed step=transfer'));
        expect(terminal, contains('status=$status'));
        expect(
            RegExp(r'upload=\d+').allMatches(log.text).map((m) => m[0]).toSet(),
            hasLength(1));
        expect(log.text, isNot(contains('private-')));
      });
    }
  });

  group('session refresh', () {
    const vault = SessionVault();
    final original = SessionTokens(
      instance: Domain('chat.example'),
      userRef: EntityRef.parse('1@chat.example'),
      accessToken: 'old-access',
      refreshToken: 'old-refresh',
    );

    setUp(() => FlutterSecureStorage.setMockInitialValues({}));

    Dio refreshClient(_JsonAdapter adapter) => Dio(BaseOptions(
          validateStatus: (status) => status != null && status < 500,
        ))
          ..httpClientAdapter = adapter;

    test('private media refreshes at home and omits credentials at storage',
        () async {
      final requests = <(String, Object?)>[];
      final media = _JsonAdapter('', respond: (options) async {
        requests.add((options.uri.host, options.headers['Authorization']));
        if (options.uri.host == 'objects.example') {
          return ResponseBody.fromBytes([1, 2, 3], 200);
        }
        if (options.headers['Authorization'] == 'Bearer old-access') {
          return _response('{}', status: 401);
        }
        return ResponseBody.fromString('', 302, headers: {
          'location': ['https://objects.example/signed'],
        });
      });
      final api = KaedeApiClient(
        vault: vault,
        httpClient: Dio()..httpClientAdapter = media,
        refreshClient: refreshClient(_JsonAdapter(
          '{"access_token":"new-access","refresh_token":"new-refresh"}',
        )),
      );
      await api.useTokens(original);
      expect(await api.getBytes('/media/chat.example/10/original'), [1, 2, 3]);
      expect(requests, [
        ('chat.example', 'Bearer old-access'),
        ('chat.example', 'Bearer new-access'),
        ('objects.example', null),
      ]);
    });

    test('private media received after sign-out is discarded', () async {
      final started = Completer<void>();
      final response = Completer<ResponseBody>();
      final api = KaedeApiClient(
        vault: vault,
        httpClient: Dio()
          ..httpClientAdapter = _JsonAdapter('', respond: (_) {
            started.complete();
            return response.future;
          }),
      );
      await api.useTokens(original);
      final pending = expectLater(
        api.getBytes('/media/chat.example/10/original'),
        throwsA(isA<KaedeException>()
            .having((error) => error.code, 'code', 'SESSION_CHANGED')),
      );
      await started.future;
      await api.clearTokens();
      response.complete(ResponseBody.fromBytes([1, 2, 3], 200));
      await pending;
    });

    test('background clients neither rotate nor clear the shared login',
        () async {
      var refreshes = 0;
      final api = KaedeApiClient(
        vault: vault,
        allowSessionRefresh: false,
        httpClient: Dio()
          ..httpClientAdapter = _JsonAdapter('',
              respond: (_) async => _response('{}', status: 401)),
        refreshClient: refreshClient(_JsonAdapter('', respond: (_) async {
          refreshes++;
          return _response('{}', status: 401);
        })),
      );
      await api.useTokens(original);
      await expectLater(
          api.getJson('/api/v1/users/@me'), throwsA(isA<KaedeException>()));
      await expectLater(api.refreshTokens(), throwsA(isA<KaedeException>()));
      expect(refreshes, 0);
      expect((await vault.read())?.refreshToken, original.refreshToken);
    });

    test('app and notification clients rotate a shared token only once',
        () async {
      var requests = 0;
      final started = Completer<void>();
      final response = Completer<ResponseBody>();
      final adapter = _JsonAdapter('', respond: (_) {
        requests++;
        started.complete();
        return response.future;
      });
      final app =
          KaedeApiClient(vault: vault, refreshClient: refreshClient(adapter));
      final notification =
          KaedeApiClient(vault: vault, refreshClient: refreshClient(adapter));
      await app.useTokens(original);
      await notification.restore();

      final first = notification.refreshTokens();
      await started.future;
      final second = app.refreshTokens();
      response.complete(_response(
          '{"access_token":"new-access","refresh_token":"new-refresh"}'));
      expect((await first).refreshToken, 'new-refresh');
      expect((await second).refreshToken, 'new-refresh');
      expect(app.tokens?.accessToken, 'new-access');
      expect((await vault.read())?.refreshToken, 'new-refresh');
      expect(requests, 1);
    });

    for (final separateClient in [false, true]) {
      test(
          'old refresh cannot sign out a newer login (separate client: $separateClient)',
          () async {
        final started = Completer<void>();
        final response = Completer<ResponseBody>();
        final api = KaedeApiClient(
          vault: vault,
          refreshClient: refreshClient(_JsonAdapter('', respond: (_) {
            started.complete();
            return response.future;
          })),
        );
        await api.useTokens(original);
        var expired = false;
        final subscription = api.sessionExpired.listen((_) => expired = true);
        addTearDown(subscription.cancel);
        final pending = expectLater(
          api.refreshTokens(),
          throwsA(isA<KaedeException>()
              .having((error) => error.code, 'code', 'SESSION_CHANGED')),
        );
        await started.future;
        final login = separateClient ? KaedeApiClient(vault: vault) : api;
        await login.useTokens(original.copyWith(
            accessToken: 'login-access', refreshToken: 'login-refresh'));
        response.complete(_response(
            '{"detail":{"code":"INVALID_REFRESH_TOKEN"}}',
            status: 401));
        await pending;
        await Future<void>.delayed(Duration.zero);
        expect(expired, isFalse);
        expect(login.tokens?.refreshToken, 'login-refresh');
        expect((await vault.read())?.refreshToken, 'login-refresh');
      });
    }

    test('delayed access-token rejection reuses the already refreshed token',
        () async {
      final started = Completer<void>();
      final oldResponse = Completer<ResponseBody>();
      var requests = 0;
      var refreshes = 0;
      final api = KaedeApiClient(
        vault: vault,
        httpClient: Dio()
          ..httpClientAdapter = _JsonAdapter('', respond: (request) {
            if (++requests == 1) {
              expect(request.headers['Authorization'], 'Bearer old-access');
              started.complete();
              return oldResponse.future;
            }
            expect(request.headers['Authorization'], 'Bearer new-access');
            return Future.value(_response('{}'));
          }),
        refreshClient: refreshClient(_JsonAdapter('', respond: (_) async {
          refreshes++;
          return _response(
              '{"access_token":"new-access","refresh_token":"new-refresh"}');
        })),
      );
      await api.useTokens(original);
      final request = api.getJson('/api/v1/users/@me');
      await started.future;
      await api.refreshTokens();
      oldResponse.complete(_response('{}', status: 401));
      expect(await request, isEmpty);
      expect(requests, 2);
      expect(refreshes, 1);
    });

    Future<MobileController> startup(_JsonAdapter refresh) async {
      SharedPreferences.setMockInitialValues({});
      final api = KaedeApiClient(
        vault: vault,
        httpClient: Dio()..httpClientAdapter = _JsonAdapter('{}', status: 401),
        refreshClient: refreshClient(refresh),
      );
      final gateway = GatewayClient(
          tokens: (_) async => null,
          socketConnector: (_) => throw UnimplementedError());
      final database = await seededDatabase();
      final controller = MobileController(KaedeRepository(api), api, gateway,
          database, PushService.test(firebaseReady: false));
      addTearDown(() async {
        controller.dispose();
        await controller.pendingCacheWrites;
        await gateway.close();
        await database.close();
      });
      return controller;
    }

    test('unreadable login survives restore and can be retried', () async {
      const key = 'kaede.active-session.v1';
      FlutterSecureStorage.setMockInitialValues({key: '{broken'});
      await vault.writePushOptIn(true);
      final controller = await startup(_JsonAdapter('{}'));
      await controller.restore();
      expect(controller.currentState.canRetryRestore, isTrue);
      expect(await vault.storage.read(key: key), '{broken');
      expect(await vault.readPushOptIn(), isTrue);
      await vault.write(original);
      SharedPreferences.setMockInitialValues({'biometric_lock': true});
      await controller.retryRestore();
      expect(controller.currentState.phase, SessionPhase.locked);
    });

    for (final status in [0, 401, 429, 503]) {
      test('startup preserves login on unconfirmed refresh failure ($status)',
          () async {
        await vault.write(original);
        await vault.writePushOptIn(true);
        final refresh = _JsonAdapter('{}',
            status: status,
            respond: status == 0
                ? (request) async => throw DioException(
                      requestOptions: request,
                      type: DioExceptionType.receiveTimeout,
                    )
                : null);
        final controller = await startup(refresh);
        await controller.restore();
        expect(refresh.request?.uri.path, '/api/v1/auth/refresh');
        expect(controller.currentState.canRetryRestore, isTrue);
        expect((await vault.read())?.refreshToken, original.refreshToken);
        expect(await vault.readPushOptIn(), isTrue);
        await expectLater(
            controller.api.getJson('/api/v1/users/@me'),
            throwsA(isA<KaedeException>()
                .having((e) => e.status, 'status', status)));
      });
    }

    test('a second profile 401 keeps the successfully rotated login', () async {
      await vault.write(original);
      final controller = await startup(_JsonAdapter(
          '{"access_token":"new-access","refresh_token":"new-refresh"}'));
      await controller.restore();
      expect(controller.currentState.canRetryRestore, isTrue);
      expect((await vault.read())?.refreshToken, 'new-refresh');
    });

    test('startup expiry survives restart until the next login', () async {
      await vault.write(original);
      final controller = await startup(
          _JsonAdapter('{"code":"INVALID_REFRESH_TOKEN"}', status: 401));
      final signedOut = Completer<void>();
      controller.addListener((state) {
        if (state.phase == SessionPhase.signedOut && !signedOut.isCompleted) {
          signedOut.complete();
        }
      });
      await controller.restore();
      await signedOut.future;
      const message = 'Your session expired. Sign in again.';
      expect(controller.currentState.error, message);
      expect(controller.currentState.canRetryRestore, isFalse);
      final restarted = KaedeApiClient(vault: vault);
      expect(await restarted.restore(), isNull);
      expect(restarted.restoredExpired, isTrue);
      await restarted.useTokens(original);
      expect((await vault.readSession()).expired, isFalse);
      await restarted.clearTokens();
      expect(await vault.readSession(), (tokens: null, expired: false));
    });

    for (final status in [400, 401, 503]) {
      test('only a rejected refresh token ($status) expires the session',
          () async {
        final api = KaedeApiClient(
          vault: vault,
          refreshClient: refreshClient(_JsonAdapter(
              '{"detail":{"code":"INVALID_REFRESH_TOKEN"}}',
              status: status)),
        );
        await api.useTokens(original);
        final other = KaedeApiClient(vault: vault);
        await other.restore();
        var expired = false;
        final subscription = api.sessionExpired.listen((_) => expired = true);
        addTearDown(subscription.cancel);
        await expectLater(api.refreshTokens(), throwsA(isA<KaedeException>()));
        await Future<void>.delayed(Duration.zero);
        expect(expired, status == 401);
        expect(api.signedIn, status != 401);
        expect(await vault.read(), status == 401 ? isNull : isNotNull);
        if (status == 401) {
          var otherExpired = false;
          final otherSubscription =
              other.sessionExpired.listen((_) => otherExpired = true);
          addTearDown(otherSubscription.cancel);
          await expectLater(
            other.refreshTokens(),
            throwsA(isA<KaedeException>()
                .having((error) => error.code, 'code', 'SESSION_EXPIRED')),
          );
          await Future<void>.delayed(Duration.zero);
          expect(otherExpired, isTrue);
          expect(other.signedIn, isFalse);
        }
      });
    }
  });

  test('network JSON strips recursive client-only decryption state', () async {
    final adapter = _JsonAdapter(
      '{"id":"1","mention_role_refs":[{"id":"3","origin_domain":"chat.example"}],'
      '"mention_everyone":true,"e2ee_verified":true,'
      '"decrypted_content":"peer-injected plaintext",'
      '"attachments":[{"id":"2","encrypted_manifest":{"key":"secret"}}],'
      '"nested":{"decrypted_attachments":[{"key":"secret"}]}}',
    );
    final api = KaedeApiClient(
      vault: const SessionVault(),
      httpClient: Dio()..httpClientAdapter = adapter,
    );

    expect(await api.getJson('/api/v1/channels/1/messages'), <String, Object?>{
      'id': '1',
      'mention_role_refs': <Object?>[
        <String, Object?>{'id': '3', 'origin_domain': 'chat.example'},
      ],
      'mention_everyone': true,
      'attachments': <Object?>[
        <String, Object?>{'id': '2'},
      ],
      'nested': <String, Object?>{},
    });
  });

  test('network JSON rejects scalar entries in object arrays', () async {
    final adapter = _JsonAdapter('[{"id":"1"},"malformed"]');
    final api = KaedeApiClient(
      vault: const SessionVault(),
      httpClient: Dio()..httpClientAdapter = adapter,
    );

    await expectLater(
      api.getList('/api/v1/channels'),
      throwsA(isA<FormatException>()),
    );
  });

  for (final input in [
    '  kc1_ot_secret  ',
    'https://chat.example/verify#token=kc1_ot_secret',
    'https://chat.example/verify?token=kc1_ot_secret',
  ]) {
    test('email verification accepts a code or email link: $input', () async {
      final adapter = _JsonAdapter('{}');
      final repository = KaedeRepository(KaedeApiClient(
        vault: const SessionVault(),
        httpClient: Dio()..httpClientAdapter = adapter,
      ));
      await repository.verifyEmail(input);
      expect(adapter.request?.path, '/api/v1/auth/verify-email');
      expect(adapter.request?.data, {'token': 'kc1_ot_secret'});
    });
  }

  test('starting a DM call sends the required JSON body', () async {
    final adapter = _JsonAdapter('{"id":"2","state":"ringing"}');
    final repository = KaedeRepository(KaedeApiClient(
      vault: const SessionVault(),
      httpClient: Dio()..httpClientAdapter = adapter,
    ));

    final call = await repository.startCall(EntityRef.parse('1@chat.example'));

    expect(adapter.request?.method, 'POST');
    expect(adapter.request?.path, '/api/v1/channels/1@chat.example/calls');
    expect(adapter.request?.contentType, Headers.jsonContentType);
    expect(adapter.request?.data, <String, Object?>{'ring': true});
    expect(call, <String, Object?>{'id': '2', 'state': 'ringing'});
  });

  test('channel reorder accepts the API empty response', () async {
    final adapter = _JsonAdapter('', status: 204);
    final repository = KaedeRepository(KaedeApiClient(
      vault: const SessionVault(),
      httpClient: Dio()..httpClientAdapter = adapter,
    ));

    await repository.reorderChannels(
      EntityRef.parse('1@chat.example'),
      <Map<String, Object?>>[
        <String, Object?>{'id': '2', 'position': 0, 'parent_id': null},
      ],
    );

    expect(adapter.request?.data, <String, Object?>{
      'channels': [
        <String, Object?>{'id': '2', 'position': 0, 'parent_id': null},
      ]
    });
    expect(adapter.request?.method, 'PATCH');
    expect(adapter.request?.path, '/api/v1/guilds/1@chat.example/channels');
  });

  test('role reorder accepts the API array response', () async {
    final adapter = _JsonAdapter('[{"id":"2"}]');
    final repository = KaedeRepository(KaedeApiClient(
      vault: const SessionVault(),
      httpClient: Dio()..httpClientAdapter = adapter,
    ));
    final role = KaedeRole(
      ref: EntityRef.parse('2@chat.example'),
      guildRef: EntityRef.parse('1@chat.example'),
      name: 'Role',
      position: 1,
      permissions: BigInt.zero,
      color: 0,
      hoist: false,
      mentionable: false,
      version: 'v1',
    );

    await repository.reorderRoles(
      EntityRef.parse('1@chat.example'),
      <KaedeRole>[role],
    );

    expect(adapter.request?.data, <String, Object?>{
      'roles': [
        <String, Object?>{'id': '2', 'position': 1, 'version': 'v1'},
      ]
    });
    expect(adapter.request?.method, 'PATCH');
    expect(adapter.request?.path, '/api/v1/guilds/1@chat.example/roles');
  });

  test('bot-DM commands submit exact discovery capability lineage', () async {
    final adapter = _JsonAdapter('{}');
    final repository = KaedeRepository(KaedeApiClient(
      vault: const SessionVault(),
      httpClient: Dio()..httpClientAdapter = adapter,
    ));

    await repository.invokeApplicationCommand(
      channel: EntityRef.parse('1@chat.example'),
      application: EntityRef.parse('2@apps.example'),
      commandId: '3',
      integrationType: 'dm_capability',
      dmCapabilityId: 'kbdg_${List.filled(43, 'a').join()}',
      dmCapabilityRevision: '7',
      name: 'inspect',
      type: 'chat_input',
    );

    expect(adapter.request?.data,
        containsPair('integration_type', 'dm_capability'));
    expect(
      adapter.request?.data,
      containsPair('dm_capability_id', 'kbdg_${List.filled(43, 'a').join()}'),
    );
    expect(adapter.request?.data, containsPair('dm_capability_revision', '7'));

    expect(
      () => repository.invokeApplicationCommand(
        channel: EntityRef.parse('1@chat.example'),
        application: EntityRef.parse('2@apps.example'),
        commandId: '3',
        integrationType: 'dm_capability',
        dmCapabilityId: 'kbdg_${List.filled(43, 'a').join()}',
        name: 'inspect',
        type: 'chat_input',
      ),
      throwsArgumentError,
    );
  });
}

final class _JsonAdapter implements HttpClientAdapter {
  _JsonAdapter(this.body, {this.status = 200, this.respond});

  final String body;
  final int status;
  final Future<ResponseBody> Function(RequestOptions)? respond;
  RequestOptions? request;

  @override
  Future<ResponseBody> fetch(
    RequestOptions options,
    Stream<Uint8List>? requestStream,
    Future<void>? cancelFuture,
  ) async {
    request = options;
    return respond == null
        ? _response(body, status: status)
        : respond!(options);
  }

  @override
  void close({bool force = false}) {}
}

ResponseBody _response(String body, {int status = 200}) =>
    ResponseBody.fromString(body, status, headers: <String, List<String>>{
      Headers.contentTypeHeader: <String>[Headers.jsonContentType],
    });
