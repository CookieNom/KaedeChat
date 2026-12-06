import 'package:dio/dio.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:kaede_mobile/src/app/mobile_controller.dart';
import 'package:kaede_mobile/src/auth/session_vault.dart';
import 'package:kaede_mobile/src/core/errors.dart';
import 'package:kaede_mobile/src/core/refs.dart';
import 'package:kaede_mobile/src/domain/models.dart';
import 'package:kaede_mobile/src/features/guild/guild_invite_dialog.dart';
import 'package:kaede_mobile/src/theme/kaede_theme.dart';

import 'discord_settings_visual_test.dart'
    show fixtureController, fixtureGuild, fixtureRemoteAuditActor, fixtureUser;

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  test('a queued DM can be opened again without switching away from the guild',
      () async {
    FlutterSecureStorage.setMockInitialValues({});
    final self = fixtureUser();
    final peer = fixtureRemoteAuditActor();
    final guild = fixtureGuild(self);
    var queued = true;
    final dio = Dio()
      ..interceptors.add(InterceptorsWrapper(
        onRequest: (request, handler) {
          expect(request.method, 'POST');
          expect(request.path, '/api/v1/users/@me/channels');
          handler.resolve(Response<Object?>(
            requestOptions: request,
            statusCode: queued ? 202 : 200,
            data: queued
                ? {'status': 'queued'}
                : {
                    'id': '201',
                    'origin_domain': 'chat.example',
                    'type': 1,
                    'recipients': [peer.toJson()],
                  },
          ));
        },
      ));
    final controller =
        await fixtureController(guild, self, [], httpClient: dio);
    addTearDown(controller.dispose);
    await controller.api.useTokens(SessionTokens(
      instance: self.ref.domain,
      userRef: self.ref,
      accessToken: 'access',
      refreshToken: 'refresh',
    ));
    controller.state = MobileState(
        phase: SessionPhase.ready,
        user: self,
        guilds: [guild],
        selectedGuild: guild.ref);
    await expectLater(
        controller.openDmForUser(peer), throwsA(isA<UserInputException>()));
    expect(controller.currentState.dms, isEmpty);
    queued = false;
    final opened = await controller.openDmForUser(peer);
    expect(guildInviteRecipients(controller.currentState)[peer.ref]?.dm?.ref,
        opened.ref);
    expect(controller.currentState.selectedGuild, guild.ref);
  });

  for (final size in [const Size(320, 568), const Size(1200, 900)]) {
    testWidgets(
        'guild invite selects only eligible people across searches at $size',
        (tester) async {
      await tester.binding.setSurfaceSize(size);
      addTearDown(() => tester.binding.setSurfaceSize(null));
      FlutterSecureStorage.setMockInitialValues({});
      final self = fixtureUser();
      final peers = List.generate(
          9,
          (i) => KaedeUser(
                ref: EntityRef.parse('${i + 1}@chat.example'),
                username: 'peer$i',
                handle: '@peer$i@chat.example',
              ));
      KaedeChannel dm(int i, {bool group = false, bool paused = false}) =>
          KaedeChannel(
            ref: EntityRef.parse('${i + 200}@chat.example'),
            type: group ? ChannelType.groupDm : ChannelType.dm,
            conversationType: group ? 'group' : 'direct',
            recipients: [self, peers[i]],
            position: 0,
            permissions: BigInt.zero,
            e2eeRequired: paused,
          );
      final controller = await fixtureController(fixtureGuild(self), self, []);
      controller.state = MobileState(
        user: self,
        dms: [dm(0), dm(1), dm(6), dm(7, group: true), dm(8, paused: true)],
        relationships: [
          for (final i in [1, 2, 3, 4, 5, 8])
            {'type': 'friend', 'user': peers[i].toJson()},
          {
            'type': 'blocked',
            'user': {
              'id': peers[6].ref.id.value,
              'origin_domain': peers[6].ref.domain.value
            }
          },
        ],
      );
      final eligible = guildInviteRecipients(controller.currentState);
      expect(eligible.keys, peers.take(6).map((u) => u.ref));
      expect(eligible[peers[1].ref]?.dm?.ref, dm(1).ref);
      expect(eligible[peers[2].ref]?.dm, isNull);

      await tester.pumpWidget(ProviderScope(
        overrides: [mobileControllerProvider.overrideWith((_) => controller)],
        child: MaterialApp(
            theme: kaedeTheme(),
            home: Scaffold(
                body: GuildInviteDialog(
              account: self.ref,
              channelName: 'general',
              link: 'https://chat.example/invite/Ab12Cd34',
            ))),
      ));
      expect(find.text('Copy link'), findsOneWidget);
      expect(
          tester
              .widget<FilledButton>(
                  find.widgetWithText(FilledButton, 'Send invite'))
              .onPressed,
          isNull);
      final search = find.byType(TextField);
      for (final user in peers.take(5)) {
        await tester.enterText(search, user.handle.toUpperCase());
        await tester.pumpAndSettle();
        final row = find.byKey(ValueKey(user.ref));
        await tester.ensureVisible(row);
        await tester.tap(row);
        await tester.pumpAndSettle();
        expect(tester.widget<CheckboxListTile>(row).value, isTrue);
      }
      await tester.enterText(search, peers[5].handle);
      await tester.pumpAndSettle();
      expect(
          tester
              .widget<CheckboxListTile>(find.byKey(ValueKey(peers[5].ref)))
              .onChanged,
          isNull);
      expect(tester.takeException(), isNull);
    });
  }
}
