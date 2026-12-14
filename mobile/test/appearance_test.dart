import 'dart:async';

import 'package:dio/dio.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:kaede_mobile/src/api/media_urls.dart';
import 'package:kaede_mobile/src/app/mobile_controller.dart';
import 'package:kaede_mobile/src/auth/session_vault.dart';
import 'package:kaede_mobile/src/core/refs.dart';
import 'package:kaede_mobile/src/domain/models.dart';
import 'package:kaede_mobile/src/domain/role_colors.dart';
import 'package:kaede_mobile/src/features/chat/channel_view.dart';
import 'package:kaede_mobile/src/features/guild/guild_management_screen.dart';
import 'package:kaede_mobile/src/features/home/mobile_shell.dart';
import 'package:kaede_mobile/src/features/shared/profile_editor.dart';
import 'package:kaede_mobile/src/features/shared/remote_media.dart';
import 'package:kaede_mobile/src/protocol/generated.dart';
import 'package:kaede_mobile/src/theme/kaede_theme.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'discord_settings_visual_test.dart'
    show fixtureController, fixtureGuild, fixtureUser;

KaedeUser _user(
        {String name = 'Maple',
        String handle = '@maple@home.example',
        AccountType accountType = AccountType.human}) =>
    KaedeUser(
      ref: EntityRef.parse('7@home.example'),
      username: 'maple',
      handle: handle,
      displayName: name,
      profileResolved: true,
      accountType: accountType,
    );

KaedeChannel _channel({
  EntityRef? guild,
  String? name,
  String conversationType = 'dm',
  List<KaedeUser> recipients = const <KaedeUser>[],
}) =>
    KaedeChannel(
      ref: EntityRef.parse('10@home.example'),
      guildRef: guild,
      type: guild == null ? ChannelType.dm : ChannelType.text,
      name: name,
      conversationType: conversationType,
      recipients: recipients,
      position: 0,
      permissions: BigInt.zero,
    );

void main() {
  group('transcript day dividers', () {
    final now = DateTime(2026, 8, 20, 12);

    test('recent days read as words', () {
      expect(transcriptDayLabel(now, now: now), 'Today');
      expect(
        transcriptDayLabel(DateTime(2026, 8, 19, 23, 59), now: now),
        'Yesterday',
      );
      expect(
        transcriptDayLabel(DateTime(2026, 8, 17), now: now),
        'Monday',
      );
    });

    test('older days fall back to dates and include the year when needed', () {
      expect(
        transcriptDayLabel(DateTime(2026, 3, 4), now: now),
        'March 4',
      );
      expect(
        transcriptDayLabel(DateTime(2025, 12, 31), now: now),
        'December 31, 2025',
      );
    });

    test('day boundaries are compared in local time, not UTC', () {
      final first = DateTime(2026, 8, 20, 23, 58).toUtc();
      final second = DateTime(2026, 8, 21, 0, 2).toUtc();
      expect(first.day,
          second.day); // Both UTC instants share a day in the CI timezone.
      expect(first.toLocal().day, isNot(second.toLocal().day));
      expect(sameCalendarDay(first, first.add(const Duration(minutes: 1))),
          isTrue);
      expect(sameCalendarDay(first, second), isFalse);
    },
        skip: DateTime(2026, 8, 20).timeZoneOffset == Duration.zero
            ? 'Run with TZ=America/Los_Angeles (as in CI) to exercise local/UTC day divergence.'
            : false);
  });

  group('deep links match the web routes', () {
    final message = EntityRef.parse('99@home.example');

    test('guild channels link through /g/<guild>/<channel>', () {
      final link = messageLink(
        instance: 'kaede.chat',
        channel: _channel(
          guild: EntityRef.parse('20@home.example'),
          name: 'general',
        ),
        message: message,
      );
      expect(
        link,
        'https://kaede.chat/g/20%40home.example/10%40home.example'
        '?around=99%40home.example',
      );
    });

    test('conversations link through /home/<channel>', () {
      expect(
        messageLink(
          instance: 'kaede.chat',
          channel: _channel(),
          message: message,
        ),
        'https://kaede.chat/home/10%40home.example?around=99%40home.example',
      );
    });
  });

  group('composer placeholder names the destination', () {
    test('guild channels use the hash form', () {
      expect(
        composerHint(
          _channel(guild: EntityRef.parse('20@home.example'), name: 'general'),
        ),
        'Message #general',
      );
    });

    test('conversations use the recipient or group name', () {
      expect(
        composerHint(_channel(recipients: <KaedeUser>[_user()])),
        'Message Maple',
      );
      expect(
        composerHint(_channel(conversationType: 'group', name: 'Study group')),
        'Message Study group',
      );
      expect(composerHint(_channel(conversationType: 'group')),
          'Message the group');
    });
  });

  group('attachment sizes stay readable', () {
    test('scales the unit to the value', () {
      expect(formatAttachmentSize(512), '512 B');
      expect(formatAttachmentSize(2048), '2 KB');
      expect(formatAttachmentSize(5 * 1024 * 1024), '5.0 MB');
      expect(formatAttachmentSize(64 * 1024 * 1024), '64 MB');
      expect(formatAttachmentSize(3 * 1024 * 1024 * 1024), '3.0 GB');
    });
  });

  group('guild initials', () {
    test('prefers one letter per word', () {
      expect(guildInitials('Maple Syrup'), 'MS');
      expect(guildInitials('kaede-dev'), 'KD');
      expect(guildInitials('Kaede'), 'KA');
      expect(guildInitials('   '), '?');
    });
  });

  group('presence wording is shared across surfaces', () {
    test('every status has a label', () {
      expect(presenceLabel(PresenceStatus.online), 'Online');
      expect(presenceLabel(PresenceStatus.idle), 'Idle');
      expect(presenceLabel(PresenceStatus.dnd), 'Do not disturb');
      expect(presenceLabel(PresenceStatus.invisible), 'Invisible');
      expect(presenceLabel(PresenceStatus.offline), 'Offline');
    });
  });

  group('profile dates', () {
    test('creation time comes from the original account ID', () {
      final user = KaedeUser.fromJson(<String, Object?>{
        ..._user().toJson(),
        'id': '4892236185600000',
      });
      expect(user.createdAt, DateTime.utc(2026, 1, 14, 12));
      expect(
          KaedeUser.fromJson(<String, Object?>{
            ...user.toJson(),
            'profile_resolved': false,
          }).createdAt,
          isNull);
    });

    test('friendship uses acceptance time and the full identity', () {
      final user = _user();
      final relationship = <String, Object?>{
        'type': 'friend',
        'user': user.toJson(),
        'created_at': '2026-01-20T12:00:00Z',
        'updated_at': '2026-02-02T12:00:00Z',
      };
      expect(
          friendshipStartedAt(user, [
            <String, Object?>{
              ...relationship,
              'user': <String, Object?>{
                ...user.toJson(),
                'origin_domain': 'other.example',
              },
              'updated_at': '2026-01-01T12:00:00Z'
            },
            relationship,
          ]),
          DateTime.utc(2026, 2, 2, 12));
      for (final type in ['pending_in', 'pending_out', 'blocked']) {
        expect(
            friendshipStartedAt(user, [
              <String, Object?>{
                ...relationship,
                'type': type,
              }
            ]),
            isNull);
      }
      expect(
          friendshipStartedAt(user, [
            <String, Object?>{
              ...relationship,
              'updated_at': 'invalid',
            }
          ]),
          isNull);
    });
  });

  test('profile emoji requests stay on the viewer’s home instance', () {
    final viewer = Domain('home.example');
    final local = EntityRef.parse('7@home.example');
    final remote = EntityRef.parse('8@remote.example');
    expect(profileEmojiUrl(viewer, local).toString(),
        'https://home.example/media/emojis/7/thumbnail_128');
    expect(profileEmojiUrl(viewer, remote).toString(),
        'https://home.example/media/profile-emojis/8@remote.example');
    expect(profileEmojiUrl(null, remote), isNull);
  });

  for (final size in [const Size(320, 640), const Size(1024, 768)]) {
    Future<void> openProfileEditor(
        WidgetTester tester, ProfileField field) async {
      tester.view.physicalSize = size;
      tester.view.devicePixelRatio = 1;
      addTearDown(tester.view.resetPhysicalSize);
      addTearDown(tester.view.resetDevicePixelRatio);
      await tester.pumpWidget(ProviderScope(
        child: MaterialApp(
          theme: kaedeTheme(),
          home: Scaffold(
            body: Builder(
              builder: (context) => TextButton(
                onPressed: () => editProfileField(context, _user(), field),
                child: const Text('Edit profile'),
              ),
            ),
          ),
        ),
      ));
      await tester.tap(find.text('Edit profile'));
      await tester.pumpAndSettle();
    }

    testWidgets(
        'bio save follows the Unicode code point limit at ${size.width}px',
        (tester) async {
      await openProfileEditor(tester, ProfileField.bio);
      final save = find.widgetWithText(FilledButton, 'Save');
      await tester.enterText(find.byType(TextField), "${'a' * 499}❤️");
      await tester.pumpAndSettle();
      expect(find.text('501/500'), findsOneWidget);
      expect(find.text('Remove 1 character'), findsOneWidget);
      expect(tester.widget<FilledButton>(save).onPressed, isNull);
      await tester.enterText(find.byType(TextField), "${'a' * 498}❤️");
      await tester.pumpAndSettle();
      expect(find.text('500/500'), findsOneWidget);
      expect(tester.widget<FilledButton>(save).onPressed, isNotNull);
      expect(tester.takeException(), isNull);
    });

    testWidgets('custom status enforces the seven-day limit at ${size.width}px',
        (tester) async {
      await openProfileEditor(tester, ProfileField.status);
      await tester.enterText(find.byType(TextField), 'Reading');
      await tester.pump();
      await tester.tap(find.text('Don’t clear'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('Custom').last);
      await tester.pumpAndSettle();
      final save = find.widgetWithText(FilledButton, 'Save');
      final amount = find.byType(TextField).last;
      await tester.enterText(amount, '169');
      await tester.pump();
      expect(tester.widget<FilledButton>(save).onPressed, isNull);
      await tester.enterText(amount, '168');
      await tester.pump();
      expect(tester.widget<FilledButton>(save).onPressed, isNotNull);
      expect(tester.takeException(), isNull);
    });

    testWidgets(
        'profile accepts a request and confirms removal and blocking at ${size.width}px',
        (tester) async {
      tester.view.physicalSize = size;
      tester.view.devicePixelRatio = 1;
      addTearDown(tester.view.resetPhysicalSize);
      addTearDown(tester.view.resetDevicePixelRatio);
      FlutterSecureStorage.setMockInitialValues({});
      SharedPreferences.setMockInitialValues({});

      final viewer = fixtureUser();
      final target = _user();
      final list = Completer<void>();
      final accept = Completer<void>();
      final relationshipPath =
          '/api/v1/users/@me/relationships/${target.ref.wire}';
      final changes = <String>[];
      var accepts = 0;
      var loads = 0;
      final dio = Dio()
        ..interceptors
            .add(InterceptorsWrapper(onRequest: (request, handler) async {
          Object data;
          if (request.path == '/api/v1/users/lookup') {
            data = target.toJson();
          } else if (request.method == 'GET') {
            expect(request.path, '/api/v1/users/@me/relationships');
            await list.future;
            if (++loads == 1) {
              handler.reject(DioException(
                  requestOptions: request,
                  type: DioExceptionType.connectionError));
              return;
            }
            data = [
              {'type': 'pending_in', 'user': target.toJson()}
            ];
          } else if (request.method == 'DELETE' ||
              request.path.endsWith('/block')) {
            changes.add('${request.method} ${request.path}');
            data = <String, Object?>{};
          } else {
            expect(request.method, 'PUT');
            expect(request.path, relationshipPath);
            accepts++;
            await accept.future;
            data = {'type': 'friend', 'user': target.toJson()};
          }
          handler.resolve(
              Response(requestOptions: request, data: data, statusCode: 200));
        }));
      final controller = await fixtureController(
          fixtureGuild(viewer), viewer, [],
          httpClient: dio);
      await controller.api.useTokens(SessionTokens(
          instance: viewer.ref.domain,
          userRef: viewer.ref,
          accessToken: 'access',
          refreshToken: 'refresh'));
      controller.state = MobileState(phase: SessionPhase.ready, user: viewer);
      await tester.pumpWidget(ProviderScope(
        overrides: [mobileControllerProvider.overrideWith((ref) => controller)],
        child: MaterialApp(
            theme: kaedeTheme(),
            home: Scaffold(
                body: Builder(
                    builder: (context) => TextButton(
                        onPressed: () => showUserProfile(
                            context, target, PresenceStatus.offline),
                        child: const Text('View profile'))))),
      ));
      await tester.tap(find.text('View profile'));
      await tester.pump();
      await tester.pump(const Duration(milliseconds: 400));
      expect(find.text('Send friend request'), findsNothing);
      expect(find.text('Accept'), findsNothing);
      list.complete();
      await tester.pumpAndSettle();
      expect(find.text('Send friend request'), findsNothing);
      expect(find.text('Accept'), findsNothing);
      await tester.ensureVisible(find.text('Retry'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('Retry'));
      await tester.pumpAndSettle();
      expect(loads, 2);
      expect(find.text('Sent you a friend request'), findsOneWidget);
      expect(find.text('Decline'), findsOneWidget);
      await tester.ensureVisible(find.text('Accept'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('Accept'));
      await tester.tap(find.text('Accept'));
      // Dio dispatches through multiple asynchronous interceptors while the UI stays busy.
      for (var frame = 0; frame < 10 && accepts == 0; frame++) {
        await tester.pump(const Duration(milliseconds: 100));
      }
      expect(accepts, 1);
      expect(
          tester
              .widget<OutlinedButton>(
                  find.widgetWithText(OutlinedButton, 'Decline'))
              .onPressed,
          isNull);
      accept.complete();
      await tester.pumpAndSettle();
      expect(accepts, 1);
      expect(find.text('Accept'), findsNothing);
      expect(find.byIcon(Icons.how_to_reg_rounded), findsOneWidget);

      Future<void> tap(Finder finder) async {
        await tester.tap(finder);
        await tester.pumpAndSettle();
      }

      final friends = find.byKey(const ValueKey('profile-friend-button'));
      final more = find.byKey(const ValueKey('profile-more-button'));
      await tap(friends);
      await tap(find.text('Remove friend'));
      expect(find.textContaining('remove Maple from your friends'),
          findsOneWidget);
      await tap(find.text('Cancel'));
      expect(changes, isEmpty);

      await tap(friends);
      await tap(find.text('Remove friend'));
      await tap(find.widgetWithText(FilledButton, 'Remove friend'));
      expect(changes, ['DELETE $relationshipPath']);

      await tap(more);
      expect(find.text('Copy user ID'), findsOneWidget);
      await tap(find.text('Block user'));
      expect(find.textContaining('block Maple'), findsOneWidget);
      expect(changes, hasLength(1));
      await tap(find.widgetWithText(FilledButton, 'Block user'));
      expect(
          changes, ['DELETE $relationshipPath', 'PUT $relationshipPath/block']);
      expect(find.text('Unblock'), findsOneWidget);
      expect(tester.takeException(), isNull);
      await tester.pumpWidget(const SizedBox());
      await tester.pump();
    });
  }

  group('layout holds on small phones', () {
    Future<void> pump(WidgetTester tester, Widget child) async {
      tester.view.physicalSize = const Size(320, 640);
      tester.view.devicePixelRatio = 1;
      addTearDown(tester.view.resetPhysicalSize);
      addTearDown(tester.view.resetDevicePixelRatio);
      await tester.pumpWidget(MaterialApp(
        theme: kaedeTheme(),
        home: Scaffold(body: child),
      ));
      await tester.pump();
    }

    testWidgets('conversation headers keep the title legible beside actions',
        (tester) async {
      await pump(
        tester,
        ConversationCompactHeader(
          leading: const BackButton(),
          avatar: UserAvatar(
            user: _user(),
            radius: 17,
            presence: PresenceStatus.online,
          ),
          title: '#a-rather-long-channel-name',
          subtitle: 'Encrypted · identities unverified',
          actions: const [
            Icon(Icons.lock_rounded),
            Icon(Icons.push_pin_outlined),
            Icon(Icons.search_rounded),
          ],
        ),
      );

      expect(tester.takeException(), isNull);
      expect(
        tester.getSize(find.text('#a-rather-long-channel-name')).width,
        greaterThan(0),
      );
    });

    testWidgets('avatars with presence stay square', (tester) async {
      await pump(
        tester,
        Center(
          child: UserAvatar(
            user: _user(),
            radius: 20,
            presence: PresenceStatus.idle,
          ),
        ),
      );

      expect(tester.takeException(), isNull);
      final size = tester.getSize(find.byType(UserAvatar));
      expect(size.width, greaterThan(0));
      expect(size.height, size.width);
    });

    testWidgets('the profile sheet renders without overflow', (tester) async {
      await pump(
        tester,
        UserProfileSheet(
          user: _user(),
          presence: PresenceStatus.dnd,
          memberOf: 'Maple Syrup',
          joinedAt: DateTime(2026, 2, 2),
          actions: [
            FilledButton(onPressed: () {}, child: const Text('Message')),
          ],
        ),
      );

      expect(tester.takeException(), isNull);
      expect(find.text('Maple'), findsOneWidget);
      expect(find.text('Do not disturb'), findsOneWidget);
      expect(find.text('Message'), findsOneWidget);
      expect(find.text('MEMBER SINCE'), findsOneWidget);
      expect(find.text('Account created'), findsOneWidget);
      expect(find.text('Joined guild'), findsOneWidget);
      expect(find.text('Feb 2, 2026'), findsOneWidget);
      expect(find.text('Friends since'), findsNothing);
    });

    testWidgets(
        'profile loads full details while preserving its initial identity',
        (tester) async {
      final profile = Completer<KaedeUser>();
      await pump(
          tester,
          UserProfileSheet(
            user: _user(),
            presence: PresenceStatus.online,
            profile: profile.future,
          ));
      expect(find.text('Maple'), findsOneWidget);
      expect(find.byType(LinearProgressIndicator), findsOneWidget);
      profile.complete(KaedeUser.fromJson({
        ..._user().toJson(),
        'bio': 'Hello from my full profile',
        'custom_status': 'Making tea',
      }));
      await tester.pumpAndSettle();
      expect(find.text('Hello from my full profile'), findsOneWidget);
      expect(find.text('Making tea'), findsOneWidget);
      expect(find.byType(LinearProgressIndicator), findsNothing);
      expect(tester.takeException(), isNull);
      tester.view.physicalSize = const Size(1280, 900);
      await tester.pump();
      expect(find.text('Hello from my full profile'), findsOneWidget);
      expect(tester.takeException(), isNull);
    });

    testWidgets('profile refresh failure retains the available profile',
        (tester) async {
      final profile = Completer<KaedeUser>();
      await pump(
          tester,
          UserProfileSheet(
            user: _user(),
            presence: PresenceStatus.online,
            profile: profile.future,
          ));
      profile.completeError(StateError('offline'));
      await tester.pumpAndSettle();
      expect(find.text('Maple'), findsOneWidget);
      expect(
          find.text('Could not refresh this profile. Close it and try again.'),
          findsOneWidget);
      expect(find.byType(LinearProgressIndicator), findsNothing);
      expect(tester.takeException(), isNull);
    });

    testWidgets('DM profiles show friendship duration on a small phone',
        (tester) async {
      await pump(
          tester,
          UserProfileSheet(
            user: _user(),
            presence: PresenceStatus.online,
            friendsSince:
                DateTime.now().subtract(const Duration(days: 10, hours: 12)),
          ));
      expect(tester.takeException(), isNull);
      expect(find.text('Account created'), findsOneWidget);
      expect(find.text('Friends since'), findsOneWidget);
      expect(find.text('Friends for 10 days'), findsOneWidget);
      expect(find.text('Joined guild'), findsNothing);
    });

    testWidgets('application profiles expose a trusted APP tag',
        (tester) async {
      final semantics = tester.ensureSemantics();
      await pump(
        tester,
        UserProfileSheet(
          user: _user(accountType: AccountType.bot),
          presence: PresenceStatus.online,
        ),
      );

      expect(find.text('APP'), findsOneWidget);
      expect(
        find.bySemanticsLabel(RegExp('Application account')),
        findsOneWidget,
      );
      semantics.dispose();
    });

    test('bot identity comes from the typed API discriminator', () {
      final bot = KaedeUser.fromJson(<String, Object?>{
        'id': '8',
        'origin_domain': 'apps.example',
        'username': 'helper',
        'handle': 'helper@apps.example',
        'account_type': 'bot',
      });
      final namedLikeAnApp = KaedeUser.fromJson(<String, Object?>{
        'id': '9',
        'origin_domain': 'home.example',
        'username': 'app',
        'handle': 'app@home.example',
        'display_name': 'APP',
      });

      expect(bot.accountType, AccountType.bot);
      expect(bot.isApplication, isTrue);
      expect(bot.toJson(), containsPair('bot', true));
      expect(namedLikeAnApp.isApplication, isFalse);
    });
  });

  group('member roster grouping matches the web client', () {
    KaedeUser person(String id, String name) => KaedeUser(
          ref: EntityRef.parse('$id@home.example'),
          username: name.toLowerCase(),
          handle: '@${name.toLowerCase()}@home.example',
          displayName: name,
          profileResolved: true,
        );

    KaedeRole role(String id, String name, int position,
            {bool hoist = true, String? iconHash, int color = 0}) =>
        KaedeRole(
          ref: EntityRef.parse('$id@home.example'),
          guildRef: EntityRef.parse('900@home.example'),
          name: name,
          iconHash: iconHash,
          color: color,
          permissions: BigInt.zero,
          position: position,
          hoist: hoist,
          mentionable: false,
        );

    test('the highest assigned role icon wins independently of role color', () {
      final lower =
          role('10', 'Lower', 2, iconHash: List<String>.filled(64, 'a').join());
      final higherWithoutIcon = role('11', 'Higher', 5, color: 0x8B5CF6);
      final highestIcon =
          role('12', 'Guard', 4, iconHash: List<String>.filled(64, 'b').join());
      final guild = KaedeGuild(
        ref: EntityRef.parse('900@home.example'),
        name: 'Home',
        ownerRef: EntityRef.parse('1@home.example'),
        permissions: BigInt.zero,
        unavailable: false,
        roles: [lower, higherWithoutIcon, highestIcon],
      );
      final member = GuildMember(
        user: person('1', 'Ada'),
        roleIds: const ['10', '11', '12'],
      );

      expect(highestIconRole(guild, member)?.ref, highestIcon.ref);
      expect(memberRoleColor(guild, member), const Color(0xFF8B5CF6));
    });

    test('hoisted roles come first, then online, then offline', () {
      final admin = role('10', 'Admins', 3);
      final mods = role('11', 'Mods', 2);
      final plain = role('12', 'Members', 1, hoist: false);
      final presence = <String, PresenceStatus>{
        '1@home.example': PresenceStatus.online,
        '2@home.example': PresenceStatus.idle,
        '3@home.example': PresenceStatus.online,
        '4@home.example': PresenceStatus.offline,
      };

      final sections = groupGuildMembers(
        members: [
          GuildMember(user: person('1', 'Ada'), roleIds: const ['10', '11']),
          GuildMember(user: person('2', 'Ben'), roleIds: const ['11']),
          GuildMember(user: person('3', 'Cleo'), roleIds: const ['12']),
          GuildMember(user: person('4', 'Dana'), roleIds: const ['10']),
        ],
        roles: [admin, mods, plain],
        presenceFor: (user) =>
            presence[user.ref.wire] ?? PresenceStatus.offline,
      );

      expect(
        sections.map((section) => section.title).toList(),
        ['Admins', 'Mods', 'Online', 'Offline'],
      );
      // A member only appears under their highest hoisted role.
      expect(sections.first.members.single.user.name, 'Ada');
      expect(sections[1].members.single.user.name, 'Ben');
      expect(sections[2].members.single.user.name, 'Cleo');
      expect(sections.last.members.single.user.name, 'Dana');
      expect(sections.last.offline, isTrue);
      final onlyOffline = groupGuildMembers(
        members: [sections.last.members.single],
        roles: [admin],
        presenceFor: (_) => PresenceStatus.offline,
      );
      expect(onlyOffline, hasLength(1));
      expect(onlyOffline.single.offline, isTrue);
    });

    test('a member takes the colour of their highest coloured role', () {
      final guild = KaedeGuild(
        ref: EntityRef.parse('900@home.example'),
        name: 'Guild',
        ownerRef: EntityRef.parse('1@home.example'),
        permissions: BigInt.zero,
        unavailable: false,
        roles: [
          KaedeRole(
            ref: EntityRef.parse('10@home.example'),
            guildRef: EntityRef.parse('900@home.example'),
            name: 'Low',
            color: 0x111111,
            permissions: BigInt.zero,
            position: 1,
            hoist: false,
            mentionable: false,
          ),
          KaedeRole(
            ref: EntityRef.parse('11@home.example'),
            guildRef: EntityRef.parse('900@home.example'),
            name: 'High',
            color: 0x55B998,
            permissions: BigInt.zero,
            position: 5,
            hoist: false,
            mentionable: false,
          ),
        ],
      );

      expect(
        memberRoleColor(
          guild,
          GuildMember(user: person('1', 'Ada'), roleIds: const ['10', '11']),
        ),
        const Color(0xFF55B998),
      );
      expect(
        memberRoleColor(
          guild,
          GuildMember(user: person('1', 'Ada'), roleIds: const []),
        ),
        isNull,
      );
    });

    test('a colourless higher role lets the next coloured role show through',
        () {
      final guild = KaedeGuild(
        ref: EntityRef.parse('900@home.example'),
        name: 'Guild',
        ownerRef: EntityRef.parse('1@home.example'),
        permissions: BigInt.zero,
        unavailable: false,
        roles: [
          KaedeRole(
            ref: EntityRef.parse('10@home.example'),
            guildRef: EntityRef.parse('900@home.example'),
            name: 'Colour',
            color: 0x55B998,
            permissions: BigInt.zero,
            position: 3,
            hoist: false,
            mentionable: false,
          ),
          KaedeRole(
            ref: EntityRef.parse('11@home.example'),
            guildRef: EntityRef.parse('900@home.example'),
            name: 'Colourless moderator',
            color: 0,
            permissions: BigInt.zero,
            position: 8,
            hoist: false,
            mentionable: false,
          ),
        ],
      );

      expect(
        memberRoleColor(
          guild,
          GuildMember(user: person('1', 'Ada'), roleIds: const ['10', '11']),
        ),
        const Color(0xFF55B998),
      );
    });
  });

  group('management rows explain themselves', () {
    test('roles summarise permissions rather than raw positions', () {
      KaedeRole role(BigInt permissions, {bool hoist = false}) => KaedeRole(
            ref: EntityRef.parse('10@home.example'),
            guildRef: EntityRef.parse('900@home.example'),
            name: 'Role',
            color: 0,
            permissions: permissions,
            position: 4,
            hoist: hoist,
            mentionable: false,
          );

      expect(
        roleSummaryLine(role(BigInt.from(Permission.administrator))),
        matches(RegExp(r'administrator', caseSensitive: false)),
      );
      expect(roleSummaryLine(role(BigInt.zero)),
          matches(RegExp(r'no.*permissions', caseSensitive: false)));
      expect(
        roleSummaryLine(
          role(BigInt.from(Permission.kickMembers), hoist: true),
        ),
        matches(RegExp(r'1.*permission.*separat', caseSensitive: false)),
      );
    });

    test('channels state their type and placement', () {
      final category = KaedeChannel(
        ref: EntityRef.parse('5@home.example'),
        guildRef: EntityRef.parse('900@home.example'),
        type: ChannelType.category,
        name: 'Lounge',
        position: 0,
        permissions: BigInt.zero,
      );
      final voice = KaedeChannel(
        ref: EntityRef.parse('6@home.example'),
        guildRef: EntityRef.parse('900@home.example'),
        parentRef: category.ref,
        type: ChannelType.voice,
        name: 'Chat',
        position: 1,
        permissions: BigInt.zero,
      );

      expect(channelSummaryLine(category, null),
          matches(RegExp(r'category', caseSensitive: false)));
      expect(channelSummaryLine(voice, category),
          matches(RegExp(r'voice.*Lounge', caseSensitive: false)));
      expect(
        channelSummaryLine(
          KaedeChannel(
            ref: EntityRef.parse('7@home.example'),
            guildRef: EntityRef.parse('900@home.example'),
            type: ChannelType.text,
            name: 'general',
            topic: 'Anything goes',
            position: 2,
            permissions: BigInt.zero,
          ),
          null,
        ),
        matches(
            RegExp(r'text.*no category.*Anything goes', caseSensitive: false)),
      );
    });
  });
}
