import 'dart:async';
import 'dart:convert';

import 'package:cryptography/cryptography.dart';
import 'package:dio/dio.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:kaede_mobile/src/api/api_client.dart';
import 'package:kaede_mobile/src/api/kaede_repository.dart';
import 'package:kaede_mobile/src/api/media_urls.dart';
import 'package:kaede_mobile/src/app/mobile_controller.dart';
import 'package:kaede_mobile/src/app/providers.dart';
import 'package:kaede_mobile/src/auth/session_vault.dart';
import 'package:kaede_mobile/src/core/errors.dart';
import 'package:kaede_mobile/src/core/refs.dart';
import 'package:kaede_mobile/src/domain/guild_navigation.dart';
import 'package:kaede_mobile/src/domain/models.dart';
import 'package:kaede_mobile/src/features/chat/channel_view.dart';
import 'package:kaede_mobile/src/features/chat/message_formatting.dart';
import 'package:kaede_mobile/src/features/chat/message_references.dart';
import 'package:kaede_mobile/src/features/chat/message_search_screen.dart';
import 'package:kaede_mobile/src/features/home/mobile_shell.dart';
import 'package:kaede_mobile/src/features/voice/channel_voice_roster.dart';
import 'package:kaede_mobile/src/features/voice/voice_room.dart';
import 'package:kaede_mobile/src/features/voice/voice_session.dart';
import 'package:kaede_mobile/src/gateway/gateway_client.dart';
import 'package:kaede_mobile/src/platform/notification_policy.dart';
import 'package:kaede_mobile/src/platform/push_service.dart';
import 'package:kaede_mobile/src/platform/system_call_service.dart';
import 'package:kaede_mobile/src/protocol/generated.dart';
import 'package:livekit_client/livekit_client.dart';
import 'package:markdown/markdown.dart' as md;
import 'package:mocktail/mocktail.dart';

class _CallParticipant extends Mock implements RemoteParticipant {}

class _ScreenPublication extends Mock
    implements RemoteTrackPublication<RemoteVideoTrack> {}

void main() {
  test('friend lookup errors explain how to correct the username', () {
    final request = RequestOptions(path: '/users/@me/relationships');
    final error = KaedeException.fromDio(DioException(
      requestOptions: request,
      type: DioExceptionType.badResponse,
      response:
          Response<Object?>(requestOptions: request, statusCode: 404, data: {
        'code': 'USER_NOT_FOUND',
        'message': 'That user could not be found or is no longer available.',
        'trace_id': 'trace-1234'
      }),
    ));
    expect(userFacingError(error), contains('Check the spelling'));
    expect(userFacingError(error), contains('username@server'));
    expect(userFacingError(error), isNot(contains('Reference:')));
  });

  for (final size in [const Size(320, 568), const Size(1200, 900)]) {
    testWidgets('new DM friend search and manual entry at $size',
        (tester) async {
      await tester.binding.setSurfaceSize(size);
      addTearDown(() => tester.binding.setSurfaceSize(null));
      var friends = List.generate(
        20,
        (index) => KaedeUser(
          ref: EntityRef.parse('${index + 1}@chat.example'),
          username: 'friend$index',
          displayName: 'Maple $index',
          handle: '@friend$index@chat.example',
        ),
      );
      String? result;
      await tester.pumpWidget(MaterialApp(
        home: Builder(
          builder: (context) => Scaffold(
            body: TextButton(
              onPressed: () async {
                result = await showNewMessageDialog(context, friends);
              },
              child: const Text('Open picker'),
            ),
          ),
        ),
      ));
      Future<void> openPicker() async {
        await tester.tap(find.text('Open picker'));
        await tester.pumpAndSettle();
      }

      await openPicker();
      expect(find.text('Maple 0'), findsOneWidget);
      await tester.tap(find.text('Start conversation'));
      await tester.pumpAndSettle();
      expect(find.byType(AlertDialog), findsOneWidget);
      await tester.scrollUntilVisible(
        find.text('Maple 19'),
        200,
        scrollable: find.byType(Scrollable).last,
      );
      // ensureVisible updates the scroll offset; lay out the new position before tapping.
      await tester.pumpAndSettle();
      expect(find.text('Maple 19').hitTestable(), findsOneWidget);
      await tester.tap(find.text('Maple 19').hitTestable());
      await tester.pumpAndSettle();
      expect(result, '@friend19@chat.example');

      await openPicker();
      await tester.enterText(find.byType(TextField), '  MAPLE 12  ');
      await tester.pumpAndSettle();
      expect(find.text('Maple 12'), findsOneWidget);
      expect(find.text('Maple 0'), findsNothing);
      await tester.enterText(find.byType(TextField), 'FRIEND13@CHAT.EXAMPLE');
      await tester.pumpAndSettle();
      expect(find.text('Maple 13'), findsOneWidget);
      expect(find.text('Maple 12'), findsNothing);
      await tester.enterText(find.byType(TextField), '');
      await tester.pumpAndSettle();
      expect(find.text('Maple 0'), findsOneWidget);
      await tester.enterText(
          find.byType(TextField), ' @stranger@elsewhere.net ');
      await tester.pumpAndSettle();
      expect(
          find.text('No matching friends. You can still enter a full handle.'),
          findsOneWidget);
      await tester.tap(find.text('Start conversation'));
      await tester.pumpAndSettle();
      expect(result, '@stranger@elsewhere.net');

      friends = [];
      await openPicker();
      expect(
          find.text('No friends yet. Enter a handle to start a conversation.'),
          findsOneWidget);
      tester.view.viewInsets = const FakeViewPadding(bottom: 220);
      addTearDown(tester.view.resetViewInsets);
      await tester.enterText(find.byType(TextField), '@manual@chat.example');
      await tester.pumpAndSettle();
      expect(tester.takeException(), isNull);
      await tester.testTextInput.receiveAction(TextInputAction.go);
      await tester.pumpAndSettle();
      expect(result, '@manual@chat.example');
      expect(tester.takeException(), isNull);
    });
  }

  test('forum post Back returns to its forum before channel navigation', () {
    KaedeChannel channel(String id, ChannelType type, {EntityRef? parent}) =>
        KaedeChannel(
          ref: EntityRef.parse(id),
          type: type,
          parentRef: parent,
          position: 0,
          permissions: BigInt.zero,
        );
    final forum = channel('15@chat.example', ChannelType.forum);
    final text = channel('16@chat.example', ChannelType.text);
    final post = channel(
      '17@chat.example',
      ChannelType.publicThread,
      parent: forum.ref,
    );
    final thread = channel(
      '18@chat.example',
      ChannelType.publicThread,
      parent: text.ref,
    );
    final otherForum = channel('15@other.example', ChannelType.forum);
    final channels = [otherForum, text, forum];

    expect(forumPostBackDestination(post, channels), same(forum));
    expect(forumPostBackDestination(forum, channels), isNull);
    expect(forumPostBackDestination(thread, channels), isNull);
    expect(forumPostBackDestination(null, channels), isNull);
    expect(forumPostBackDestination(post, [otherForum, text]), isNull);
  });

  group('member list navigation', () {
    for (final size in [const Size(390, 844), const Size(1200, 900)]) {
      testWidgets('safe header and swipe back at $size', (tester) async {
        await tester.binding.setSurfaceSize(size);
        addTearDown(() => tester.binding.setSurfaceSize(null));
        await tester.pumpWidget(MaterialApp(
          home: Builder(
            builder: (context) => Scaffold(
              body: TextButton(
                onPressed: () => Navigator.of(context).push(
                  MaterialPageRoute<void>(
                    builder: (context) => MediaQuery(
                      data: MediaQuery.of(context).copyWith(
                        padding: const EdgeInsets.only(top: 59, bottom: 34),
                      ),
                      child: Scaffold(
                        body: MemberListNavigation(
                          child: Column(
                            children: [
                              IconButton(
                                tooltip: 'Back to channel',
                                onPressed: () => Navigator.of(context).pop(),
                                icon: const Icon(Icons.arrow_back),
                              ),
                              Expanded(
                                child: ListView.builder(
                                  itemCount: 100,
                                  itemBuilder: (_, index) => SizedBox(
                                    height: 56,
                                    child: Text('Member $index'),
                                  ),
                                ),
                              ),
                            ],
                          ),
                        ),
                      ),
                    ),
                  ),
                ),
                child: const Text('Open members'),
              ),
            ),
          ),
        ));
        await tester.tap(find.text('Open members'));
        await tester.pumpAndSettle();
        expect(tester.getTopLeft(find.byTooltip('Back to channel')).dy,
            greaterThanOrEqualTo(59));
        await tester.tap(find.byTooltip('Back to channel'));
        await tester.pumpAndSettle();
        expect(find.text('Open members'), findsOneWidget);

        await tester.tap(find.text('Open members'));
        await tester.pumpAndSettle();
        final list = find.byType(ListView);
        await tester.drag(list, const Offset(0, -150));
        await tester.pumpAndSettle();
        expect(find.byType(MemberListNavigation), findsOneWidget);
        expect(
          tester
              .state<ScrollableState>(find.byType(Scrollable))
              .position
              .pixels,
          greaterThan(0),
        );
        await tester.drag(list, const Offset(-150, 0));
        await tester.pumpAndSettle();
        expect(find.byType(MemberListNavigation), findsOneWidget);
        await tester.drag(list, const Offset(30, 0));
        await tester.pumpAndSettle();
        expect(find.byType(MemberListNavigation), findsOneWidget);
        final cancelled = await tester.startGesture(tester.getCenter(list));
        await cancelled.moveBy(const Offset(150, 0));
        await cancelled.cancel();
        await tester.pumpAndSettle();
        expect(find.byType(MemberListNavigation), findsOneWidget);
        await tester.drag(list, const Offset(150, 0));
        await tester.pumpAndSettle();
        expect(find.byType(MemberListNavigation), findsNothing);
        expect(find.text('Open members'), findsOneWidget);
        expect(tester.takeException(), isNull);
      });
    }
  });

  group('conversation parity navigation', () {
    final guild = EntityRef.parse('20@home.example');

    test('unnamed groups show the current user first and only once', () {
      KaedeUser member(String id, String name) => KaedeUser(
            ref: EntityRef.parse('$id@home.example'),
            username: name,
            handle: '$name@home.example',
          );
      final me = member('1', 'Taylor');
      final channel = KaedeChannel(
        ref: EntityRef.parse('10@home.example'),
        type: ChannelType.groupDm,
        conversationType: 'group',
        recipients: [member('2', 'Alex'), me, member('3', 'Sam')],
        position: 0,
        permissions: BigInt.zero,
      );

      expect(conversationHeaderTitle(channel, currentUser: me),
          'Taylor, Alex, Sam');
    });

    test('guild headers use the channel name and topic', () {
      final channel = KaedeChannel(
        ref: EntityRef.parse('10@home.example'),
        guildRef: guild,
        type: ChannelType.text,
        name: 'general',
        topic: 'News and useful updates',
        position: 0,
        permissions: BigInt.from(
          Permission.viewChannel | Permission.readMessageHistory,
        ),
      );

      expect(conversationHeaderTitle(channel), '#general');
      expect(
        conversationHeaderSubtitle(channel),
        'News and useful updates',
      );
      expect(supportsPinnedMessages(channel), isTrue);
    });

    test('pin support excludes voice rooms', () {
      final voice = KaedeChannel(
        ref: EntityRef.parse('11@home.example'),
        guildRef: guild,
        type: ChannelType.voice,
        name: 'Lounge',
        position: 0,
        permissions: BigInt.zero,
      );

      expect(conversationHeaderTitle(voice), '#Lounge');
      expect(supportsPinnedMessages(voice), isFalse);
    });

    test('channel settings use the current channel effective grant', () {
      final actor = EntityRef.parse('30@home.example');
      final server = KaedeGuild(
        ref: guild,
        name: 'Guild',
        ownerRef: EntityRef.parse('40@home.example'),
        permissions: BigInt.zero,
        unavailable: false,
      );
      final managed = KaedeChannel(
        ref: EntityRef.parse('12@home.example'),
        guildRef: guild,
        type: ChannelType.text,
        position: 0,
        permissions: BigInt.from(Permission.manageChannels),
      );
      final denied = KaedeChannel(
        ref: EntityRef.parse('13@home.example'),
        guildRef: guild,
        type: ChannelType.text,
        position: 1,
        permissions: BigInt.zero,
      );

      expect(server.allows(Permission.manageChannels), isFalse);
      expect(canManageChannelSettings(server, managed, actor), isTrue);
      expect(canManageChannelSettings(server, denied, actor), isFalse);
      expect(canManageChannelSettings(server, denied, server.ownerRef), isTrue);
    });

    testWidgets('guild create action visibly says what it adds',
        (tester) async {
      tester.view.physicalSize = const Size(320, 640);
      tester.view.devicePixelRatio = 1;
      addTearDown(tester.view.resetPhysicalSize);
      addTearDown(tester.view.resetDevicePixelRatio);
      var pressed = false;

      await tester.pumpWidget(MaterialApp(
        home: Scaffold(
          body: Align(
            alignment: Alignment.topCenter,
            child: GuildChannelsHeader(
              onAddChannel: () => pressed = true,
            ),
          ),
        ),
      ));

      expect(find.text('Channels'), findsOneWidget);
      expect(find.text('Add channel'), findsOneWidget);
      expect(tester.takeException(), isNull);
      await tester.tap(find.byKey(
        const ValueKey('guild-add-channel-button'),
      ));
      expect(pressed, isTrue);
    });

    test('canCreateChannelInCategory checks guild and category permissions',
        () {
      final owner = EntityRef.parse('40@home.example');
      final actor = EntityRef.parse('30@home.example');
      final guildWithManage = KaedeGuild(
        ref: guild,
        name: 'Guild',
        ownerRef: owner,
        permissions: BigInt.from(Permission.manageChannels),
        unavailable: false,
      );
      final guildWithoutManage = KaedeGuild(
        ref: guild,
        name: 'Guild',
        ownerRef: owner,
        permissions: BigInt.zero,
        unavailable: false,
      );
      final allowedCategory = KaedeChannel(
        ref: EntityRef.parse('20@home.example'),
        guildRef: guild,
        type: ChannelType.category,
        name: 'Voice',
        position: 0,
        permissions: BigInt.from(
          Permission.viewChannel | Permission.manageChannels,
        ),
      );
      final noViewCategory = KaedeChannel(
        ref: EntityRef.parse('21@home.example'),
        guildRef: guild,
        type: ChannelType.category,
        name: 'Hidden',
        position: 1,
        permissions: BigInt.from(Permission.manageChannels),
      );
      final textChannel = KaedeChannel(
        ref: EntityRef.parse('22@home.example'),
        guildRef: guild,
        type: ChannelType.text,
        name: 'general',
        position: 2,
        permissions: BigInt.from(
          Permission.viewChannel | Permission.manageChannels,
        ),
      );

      expect(
        canCreateChannelInCategory(guildWithManage, allowedCategory, actor),
        isTrue,
      );
      expect(
        canCreateChannelInCategory(guildWithManage, noViewCategory, actor),
        isFalse,
      );
      expect(
        canCreateChannelInCategory(guildWithoutManage, allowedCategory, actor),
        isFalse,
      );
      expect(
        canCreateChannelInCategory(guildWithoutManage, noViewCategory, owner),
        isTrue,
      );
      expect(
        canCreateChannelInCategory(guildWithManage, textChannel, owner),
        isFalse,
      );
    });

    testWidgets(
        'GuildCategoryHeader supports toggle, long press, and permitted add button',
        (tester) async {
      final category = KaedeChannel(
        ref: EntityRef.parse('20@home.example'),
        guildRef: guild,
        type: ChannelType.category,
        name: 'VCS',
        position: 0,
        permissions: BigInt.zero,
      );
      var toggled = 0;
      var added = 0;
      var held = 0;

      await tester.pumpWidget(MaterialApp(
        home: Scaffold(
          body: GuildCategoryHeader(
            category: category,
            expanded: true,
            onToggle: () => toggled++,
            onCreateChannel: () => added++,
            onLongPress: () => held++,
          ),
        ),
      ));

      expect(find.text('VCS'), findsOneWidget);
      final addButton = find.byKey(
        ValueKey('category-add-channel-${category.ref.wire}'),
      );
      expect(addButton, findsOneWidget);

      await tester.tap(addButton);
      expect(added, 1);
      expect(toggled, 0);

      await tester.tap(find.text('VCS'));
      expect(toggled, 1);

      await tester.longPress(find.text('VCS'));
      expect(held, 1);

      await tester.pumpWidget(MaterialApp(
        home: Scaffold(
          body: GuildCategoryHeader(
            category: category,
            expanded: false,
            onToggle: () => toggled++,
          ),
        ),
      ));

      expect(addButton, findsNothing);
      expect(tester.takeException(), isNull);
    });

    testWidgets('showGuildCategoryActionsSheet only displays permitted actions',
        (tester) async {
      final category = KaedeChannel(
        ref: EntityRef.parse('20@home.example'),
        guildRef: guild,
        type: ChannelType.category,
        name: 'VCS',
        position: 0,
        permissions: BigInt.zero,
      );
      var created = false;
      var edited = false;
      var toggled = false;
      var copied = false;

      await tester.pumpWidget(MaterialApp(
        home: Scaffold(
          body: Builder(
            builder: (context) => TextButton(
              onPressed: () => showGuildCategoryActionsSheet(
                context,
                category: category,
                expanded: true,
                onToggleExpanded: () => toggled = true,
                onCreateChannel: () => created = true,
                onEditCategory: () => edited = true,
                onCopyCategoryId: () => copied = true,
              ),
              child: const Text('Open'),
            ),
          ),
        ),
      ));

      await tester.tap(find.text('Open'));
      await tester.pumpAndSettle();

      expect(
        find.byKey(const ValueKey('category-menu-create-channel')),
        findsOneWidget,
      );
      expect(
        find.byKey(const ValueKey('category-menu-edit')),
        findsOneWidget,
      );
      expect(
        find.byKey(const ValueKey('category-menu-toggle')),
        findsOneWidget,
      );
      expect(
        find.byKey(const ValueKey('category-menu-copy-id')),
        findsOneWidget,
      );
      expect(
        find.byKey(const ValueKey('category-menu-delete')),
        findsNothing,
      );

      await tester.tap(
        find.byKey(const ValueKey('category-menu-create-channel')),
      );
      await tester.pumpAndSettle();
      expect(created, isTrue);
      expect(edited, isFalse);
      expect(toggled, isFalse);
      expect(copied, isFalse);

      await tester.pumpWidget(MaterialApp(
        home: Scaffold(
          body: Builder(
            builder: (context) => TextButton(
              onPressed: () => showGuildCategoryActionsSheet(
                context,
                category: category,
                expanded: true,
                onToggleExpanded: () => toggled = true,
              ),
              child: const Text('Open'),
            ),
          ),
        ),
      ));

      await tester.tap(find.text('Open'));
      await tester.pumpAndSettle();
      expect(
        find.byKey(const ValueKey('category-menu-copy-id')),
        findsNothing,
      );
      expect(tester.takeException(), isNull);
    });

    test('around-page indices account for reversed messages and outbox rows',
        () {
      expect(
        messageListItemIndex(
          messageCount: 50,
          messageIndex: 25,
          pendingCount: 2,
        ),
        26,
      );
      expect(
        messageListItemIndex(messageCount: 50, messageIndex: 49),
        0,
      );
    });

    test('consumed-jump copyWith state', () {
      final request = MessageJumpRequest(
        channel: EntityRef.parse('10@home.example'),
        message: EntityRef.parse('99@home.example'),
        generation: 3,
      );

      expect(MobileState(messageJump: request).messageJump, same(request));
      expect(
        MobileState(messageJump: request)
            .copyWith(clearMessageJump: true)
            .messageJump,
        isNull,
      );
    });

    test('only the latest jump generation may reveal in its channel', () {
      final channel = EntityRef.parse('10@home.example');
      final request = MessageJumpRequest(
        channel: channel,
        message: EntityRef.parse('99@home.example'),
        generation: 3,
      );

      expect(
        messageJumpRevealIsCurrent(
          request: request,
          renderedChannel: channel,
          handledGeneration: 3,
        ),
        isTrue,
      );
      expect(
        messageJumpRevealIsCurrent(
          request: request,
          renderedChannel: channel,
          handledGeneration: 4,
        ),
        isFalse,
      );
      expect(
        messageJumpRevealIsCurrent(
          request: request,
          renderedChannel: EntityRef.parse('11@home.example'),
          handledGeneration: 3,
        ),
        isFalse,
      );
    });

    test('selection epochs reject an old A to B to A callback', () {
      final channelA = EntityRef.parse('10@home.example');

      expect(
        messageJumpSelectionIsCurrent(
          expectedGeneration: 1,
          currentGeneration: 3,
          expectedChannel: channelA,
          activeChannel: channelA,
        ),
        isFalse,
      );
      expect(
        messageJumpSelectionIsCurrent(
          expectedGeneration: 3,
          currentGeneration: 3,
          expectedChannel: channelA,
          activeChannel: channelA,
        ),
        isTrue,
      );
    });

    testWidgets('a dismissed search route cannot pop its successor',
        (tester) async {
      late BuildContext searchContext;
      await tester.pumpWidget(MaterialApp(
        home: Builder(
          builder: (context) => TextButton(
            onPressed: () => Navigator.of(context).push<void>(
              MaterialPageRoute<void>(
                builder: (context) {
                  searchContext = context;
                  return const Scaffold(body: Text('Search route'));
                },
              ),
            ),
            child: const Text('Open search'),
          ),
        ),
      ));

      await tester.tap(find.text('Open search'));
      await tester.pumpAndSettle();
      expect(messageSearchRouteCanDismiss(searchContext), isTrue);

      final navigator = Navigator.of(searchContext);
      navigator.pop();
      await tester.pumpAndSettle();
      expect(messageSearchRouteCanDismiss(searchContext), isFalse);
      navigator.push<void>(MaterialPageRoute<void>(
          builder: (_) => const Scaffold(body: Text('Successor route'))));
      await tester.pumpAndSettle();
      // Model the delayed search completion using its original route context.
      if (messageSearchRouteCanDismiss(searchContext)) navigator.pop();
      await tester.pumpAndSettle();
      expect(find.text('Successor route'), findsOneWidget);
    });

    testWidgets('a long press or tap on the group title starts one rename',
        (tester) async {
      var requests = 0;
      await tester.pumpWidget(
        MaterialApp(
          home: Scaffold(
            body: ConversationCompactHeader(
              title: 'Book club',
              onRename: () => requests++,
            ),
          ),
        ),
      );

      await tester.longPress(find.text('Book club'));
      expect(requests, 1);
      await tester.tap(find.byIcon(Icons.edit_outlined));
      expect(requests, 2);
    });

    testWidgets('320dp direct-message header keeps usable title space',
        (tester) async {
      tester.view.physicalSize = const Size(320, 640);
      tester.view.devicePixelRatio = 1;
      addTearDown(tester.view.resetPhysicalSize);
      addTearDown(tester.view.resetDevicePixelRatio);

      expect(conversationCallUsesOverflow(320), isTrue);
      expect(conversationCallUsesOverflow(361), isFalse);

      const title = 'A very long direct message title';
      await tester.pumpWidget(
        MaterialApp(
          home: Scaffold(
            body: ConversationCompactHeader(
              leading: IconButton(
                onPressed: () {},
                icon: const Icon(Icons.arrow_back_rounded),
              ),
              avatar: const CircleAvatar(child: Text('M')),
              title: title,
              subtitle: 'Encrypted · identities unverified',
              actions: [
                IconButton(
                  onPressed: () {},
                  icon: const Icon(Icons.push_pin_outlined),
                ),
                IconButton(
                  onPressed: () {},
                  icon: const Icon(Icons.search_rounded),
                ),
                PopupMenuButton<void>(
                  itemBuilder: (_) => const <PopupMenuEntry<void>>[],
                ),
              ],
            ),
          ),
        ),
      );

      expect(tester.takeException(), isNull);
      expect(tester.getSize(find.text(title)).width, greaterThanOrEqualTo(60));
    });
  });

  group('E2EE reset recovery authorization', () {
    const accountRef = '17@alpha.example';
    final authorization = 'ker_${List<String>.filled(43, 'a').join()}';

    test('accepts only the exact session-recovery response contract', () {
      final response = <String, Object?>{
        'status': 'encryption_reset',
        'account_ref': accountRef,
        'recovery_authorization': authorization,
        'recovery_authorization_expires_in': 300,
      };

      expect(
        e2eeRecoveryAuthorizationFromReset(response, accountRef),
        authorization,
      );
      expect(
        () => e2eeRecoveryAuthorizationFromReset(
          <String, Object?>{...response, 'unexpected': true},
          accountRef,
        ),
        throwsFormatException,
      );
      expect(
        () => e2eeRecoveryAuthorizationFromReset(
          <String, Object?>{
            ...response,
            'recovery_authorization': 'ker_short',
          },
          accountRef,
        ),
        throwsFormatException,
      );
      expect(
        () => e2eeRecoveryAuthorizationFromReset(
          <String, Object?>{
            ...response,
            'recovery_authorization_expires_in': 301,
          },
          accountRef,
        ),
        throwsFormatException,
      );
      expect(
        () => e2eeRecoveryAuthorizationFromReset(response, '18@alpha.example'),
        throwsFormatException,
      );
    });

    test('runs destructive reset work only after the active client closes',
        () async {
      final events = <String>[];
      final allowClose = Completer<void>();
      final reset = runE2eeResetAfterQuiescence(
        queueTeardown: ({afterClose}) async {
          events.add('closing');
          await allowClose.future;
          events.add('closed');
          await afterClose?.call();
        },
        resetAndReplace: () async {
          events.add('reset');
        },
      );

      await Future<void>.delayed(Duration.zero);
      expect(events, <String>['closing']);
      allowClose.complete();
      await reset;
      expect(events, <String>['closing', 'closed', 'reset']);
    });
  });

  group('message report evidence', () {
    test('context is omitted by default and preserves explicit disclosure', () {
      final message = EntityRef.parse('3@alpha.example');
      expect(messageReportRequestData(message, category: 'spam'),
          isNot(contains('context_messages')));
      final context = <Map<String, Object?>>[
        {
          'message_ref': '2@alpha.example',
          'disclosed_content': '',
          'disclosure_acknowledged': true,
        }
      ];
      expect(
          messageReportRequestData(message,
              category: 'spam', contextMessages: context),
          containsPair('context_messages', context));
    });

    KaedeMessage encryptedMessage(String? content) => KaedeMessage.fromJson(
          <String, Object?>{
            'id': '11',
            'origin_domain': 'alpha.example',
            'channel_id': '10',
            'channel_domain': 'alpha.example',
            'author_id': '2',
            'author_domain': 'alpha.example',
            'content': content,
            'e2ee': <String, Object?>{'version': 2, 'ciphertext': 'opaque'},
            'message_type': 0,
            'created_at': '2026-08-18T12:00:00Z',
          },
        );

    test('distinguishes decrypt-unavailable from decrypted empty text', () {
      final unavailable = encryptedMessage(null);
      final attachmentOnly = encryptedMessage('');

      expect(encryptedReportEvidenceAvailable(unavailable), isFalse);
      expect(encryptedReportEvidenceAvailable(attachmentOnly), isTrue);
      expect(
        canSubmitMessageReport(
          attachmentOnly,
          disclosureAcknowledged: false,
        ),
        isFalse,
      );
      expect(
        canSubmitMessageReport(
          attachmentOnly,
          disclosureAcknowledged: true,
        ),
        isTrue,
      );

      final payload = messageReportRequestData(
        attachmentOnly.ref,
        category: 'illegal_content',
        focusedAttachment: EntityRef.parse('99@alpha.example'),
        disclosedContent: attachmentOnly.content,
        disclosureAcknowledged: true,
      );
      expect(
          payload, containsPair('focused_attachment_ref', '99@alpha.example'));
      expect(payload, containsPair('disclosed_content', ''));
      expect(payload, containsPair('disclosure_acknowledged', true));

      final unavailablePayload = messageReportRequestData(
        unavailable.ref,
        category: 'illegal_content',
        disclosedContent: unavailable.content,
        disclosureAcknowledged: true,
      );
      expect(unavailablePayload, isNot(contains('disclosed_content')));
      expect(unavailablePayload, isNot(contains('disclosure_acknowledged')));
    });

    test('requires consent and availability for selected E2EE attachment', () {
      final attachmentOnly = encryptedMessage('');

      expect(
        canSubmitMessageReport(
          attachmentOnly,
          disclosureAcknowledged: true,
          requiresAttachmentDisclosure: true,
          attachmentDisclosureAvailable: false,
        ),
        isFalse,
      );
      expect(
        canSubmitMessageReport(
          attachmentOnly,
          disclosureAcknowledged: true,
          requiresAttachmentDisclosure: true,
          attachmentDisclosureAvailable: true,
        ),
        isTrue,
      );
    });
  });

  group('message reaction recents', () {
    test('ranks frequently used emoji and breaks ties by recency', () {
      expect(
        rankRecentReactions(<String>['👍', '🔥', '👍', '😂', '🔥', '🔥']),
        <String>['🔥', '👍', '😂', '❤'],
      );
      expect(
        rankRecentReactions(<String>['👍', '😂', '🔥']),
        <String>['🔥', '😂', '👍', '❤'],
      );
      expect(
        rankRecentReactions(<String>['❤️', '❤', '🔥']),
        <String>['❤', '🔥', '😂', '👍'],
      );
    });

    test('uses a compact useful default for a new user', () {
      final defaults = rankRecentReactions(const <String>[]);
      expect(defaults, isNotEmpty);
      expect(rankRecentReactions(defaults), unorderedEquals(defaults));
      expect(defaults.toSet().length, defaults.length);
    });
  });

  group('message search models', () {
    test('parses encryption policy and bounded search coverage', () {
      final channel = KaedeChannel.fromJson(<String, Object?>{
        'id': '10',
        'origin_domain': 'remote.example',
        'guild_id': '20',
        'guild_domain': 'remote.example',
        'type': 0,
        'position': 0,
        'encryption_mode': 'e2ee',
        'search_available': false,
      });
      final page = MessageSearchPage.fromJson(<String, Object?>{
        'results': <Object?>[],
        'coverage': <String, Object?>{
          'local': 'cached',
          'authority': 'unavailable',
        },
        'encrypted_channel_refs': <Object?>['10@remote.example'],
        'indexing': true,
      });

      expect(channel.encryptionMode, 'e2ee');
      expect(channel.searchAvailable, isFalse);
      expect(page.localCoverage, 'cached');
      expect(page.encryptedChannelRefs, <EntityRef>[channel.ref]);
      expect(page.indexing, isTrue);
    });
  });

  group('mobile message search', () {
    final maple = KaedeUser(
      ref: EntityRef.parse('42@remote.example'),
      username: 'maple',
      handle: 'maple@remote.example',
      displayName: 'Maple',
    );

    test('recognizes and replaces desktop-compatible query operators', () {
      final match = messageSearchOperator('release notes from:map');

      expect(match?.operator, MessageSearchOperator.from);
      expect(match?.needle, 'map');
      expect(match?.start, 13);
      expect(
        beginMessageSearchOperator(
            'release notes', MessageSearchOperator.mentions),
        'release notes mentions:',
      );
      expect(
        replaceMessageSearchOperator('release notes from:map'),
        'release notes',
      );
      expect(messageSearchOperator('from:map older words'), isNull);
    });

    test('keeps federated member identities and searches name or handle', () {
      final sameName = KaedeUser(
        ref: EntityRef.parse('42@another.example'),
        username: 'maple',
        handle: 'maple@another.example',
        displayName: 'Maple',
      );
      final candidates = messageSearchUserCandidates(
        <KaedeUser?>[maple, maple, sameName, null],
      );

      expect(candidates, hasLength(2));
      expect(
          filterMessageSearchUsers(candidates, 'remote'), <KaedeUser>[maple]);
      expect(filterMessageSearchUsers(candidates, 'MAPLE'), hasLength(2));
    });

    test('binds pages and responses to the exact request criteria', () {
      final first = MessageSearchCriteria(
        query: '  release notes  ',
        scope: 'guild',
        scopeRef: EntityRef.parse('7@home.example'),
        sort: 'newest',
        has: const <String>['link', 'image'],
        pinned: true,
        authorType: 'user',
        author: maple.ref,
        mention: null,
        after: null,
        before: null,
      );
      final equivalent = MessageSearchCriteria(
        query: 'release notes',
        scope: 'guild',
        scopeRef: EntityRef.parse('7@home.example'),
        sort: 'newest',
        has: const <String>['image', 'link'],
        pinned: true,
        authorType: 'user',
        author: maple.ref,
        mention: null,
        after: null,
        before: null,
      );
      final alternatives = [
        MessageSearchCriteria(
          query: 'different query',
          scope: 'guild',
          scopeRef: EntityRef.parse('7@home.example'),
          sort: 'newest',
          has: const <String>['image', 'link'],
          pinned: true,
          authorType: 'user',
          author: maple.ref,
          mention: null,
          after: null,
          before: null,
        ),
        MessageSearchCriteria(
          query: 'release notes',
          scope: 'channel',
          scopeRef: EntityRef.parse('7@home.example'),
          sort: 'newest',
          has: const <String>['image', 'link'],
          pinned: true,
          authorType: 'user',
          author: maple.ref,
          mention: null,
          after: null,
          before: null,
        ),
        MessageSearchCriteria(
          query: 'release notes',
          scope: 'guild',
          scopeRef: EntityRef.parse('7@remote.example'),
          sort: 'newest',
          has: const <String>['image', 'link'],
          pinned: true,
          authorType: 'user',
          author: maple.ref,
          mention: null,
          after: null,
          before: null,
        ),
        MessageSearchCriteria(
          query: 'release notes',
          scope: 'guild',
          scopeRef: EntityRef.parse('7@home.example'),
          sort: 'oldest',
          has: const <String>['image', 'link'],
          pinned: true,
          authorType: 'user',
          author: maple.ref,
          mention: null,
          after: null,
          before: null,
        ),
        MessageSearchCriteria(
          query: 'release notes',
          scope: 'guild',
          scopeRef: EntityRef.parse('7@home.example'),
          sort: 'newest',
          has: const <String>['image'],
          pinned: true,
          authorType: 'user',
          author: maple.ref,
          mention: null,
          after: null,
          before: null,
        ),
        MessageSearchCriteria(
          query: 'release notes',
          scope: 'guild',
          scopeRef: EntityRef.parse('7@home.example'),
          sort: 'newest',
          has: const <String>['image', 'link'],
          pinned: false,
          authorType: 'user',
          author: maple.ref,
          mention: null,
          after: null,
          before: null,
        ),
        MessageSearchCriteria(
          query: 'release notes',
          scope: 'guild',
          scopeRef: EntityRef.parse('7@home.example'),
          sort: 'newest',
          has: const <String>['image', 'link'],
          pinned: true,
          authorType: 'bot',
          author: maple.ref,
          mention: null,
          after: null,
          before: null,
        ),
        MessageSearchCriteria(
          query: 'release notes',
          scope: 'guild',
          scopeRef: EntityRef.parse('7@home.example'),
          sort: 'newest',
          has: const <String>['image', 'link'],
          pinned: true,
          authorType: 'user',
          author: EntityRef.parse('99@remote.example'),
          mention: null,
          after: null,
          before: null,
        ),
        MessageSearchCriteria(
          query: 'release notes',
          scope: 'guild',
          scopeRef: EntityRef.parse('7@home.example'),
          sort: 'newest',
          has: const <String>['image', 'link'],
          pinned: true,
          authorType: 'user',
          author: maple.ref,
          mention: maple.ref,
          after: null,
          before: null,
        ),
        MessageSearchCriteria(
          query: 'release notes',
          scope: 'guild',
          scopeRef: EntityRef.parse('7@home.example'),
          sort: 'newest',
          has: const <String>['image', 'link'],
          pinned: true,
          authorType: 'user',
          author: maple.ref,
          mention: null,
          after: DateTime.utc(2026, 1, 1),
          before: null,
        ),
        MessageSearchCriteria(
          query: 'release notes',
          scope: 'guild',
          scopeRef: EntityRef.parse('7@home.example'),
          sort: 'newest',
          has: const <String>['image', 'link'],
          pinned: true,
          authorType: 'user',
          author: maple.ref,
          mention: null,
          after: null,
          before: DateTime.utc(2026, 2, 1),
        ),
      ];
      for (final alternative in alternatives) {
        expect(first.signature, isNot(alternative.signature));
        expect(
            messageSearchCanLoadMore(
                pageSignature: first.signature,
                currentSignature: alternative.signature,
                nextCursor: "cursor"),
            isFalse);
        expect(
            messageSearchResponseIsCurrent(
                requestGeneration: 4,
                currentGeneration: 4,
                requestSignature: first.signature,
                currentSignature: alternative.signature),
            isFalse);
      }
      final changed = alternatives.first;

      expect(first.signature, equivalent.signature);
      expect(first.signature, isNot(changed.signature));
      expect(
        messageSearchResponseIsCurrent(
          requestGeneration: 4,
          currentGeneration: 4,
          requestSignature: first.signature,
          currentSignature: equivalent.signature,
        ),
        isTrue,
      );
      expect(
        messageSearchResponseIsCurrent(
          requestGeneration: 3,
          currentGeneration: 4,
          requestSignature: first.signature,
          currentSignature: first.signature,
        ),
        isFalse,
      );
      expect(
        messageSearchResponseIsCurrent(
          requestGeneration: 4,
          currentGeneration: 4,
          requestSignature: first.signature,
          currentSignature: changed.signature,
        ),
        isFalse,
      );
      expect(
        messageSearchCanLoadMore(
          pageSignature: first.signature,
          currentSignature: equivalent.signature,
          nextCursor: 'next-page',
        ),
        isTrue,
      );
      expect(
        messageSearchCanLoadMore(
          pageSignature: first.signature,
          currentSignature: changed.signature,
          nextCursor: 'next-page',
        ),
        isFalse,
      );
    });

    test('selected Before date includes the entire local calendar day', () {
      final cutoff = messageSearchBeforeCutoff(DateTime(2026, 8, 19, 14, 30));

      expect(cutoff, DateTime(2026, 8, 20));
      expect(cutoff.isUtc, isFalse);
    });

    test('search snippets never expose complete or truncated spoilers', () {
      expect(
        messageSearchSafeSnippet('Before ||classified|| after'),
        'Before Spoiler after',
      );
      expect(
        messageSearchSafeSnippet('Before ||a truncated secret…'),
        'Before Spoiler',
      );
    });

    testWidgets(
        'search defaults to the channel and can select another channel or all channels',
        (tester) async {
      final guild = EntityRef.parse('1@home.example');
      final channel = KaedeChannel(
        ref: EntityRef.parse('7@home.example'),
        guildRef: guild,
        name: 'general',
        type: ChannelType.text,
        position: 0,
        permissions: BigInt.zero,
        encryptionMode: 'e2ee',
      );
      await tester.pumpWidget(MaterialApp(
        home: MessageSearchScreen(
          repository: KaedeRepository(
            KaedeApiClient(vault: const SessionVault()),
          ),
          scope: 'guild',
          scopeRef: guild,
          channel: channel,
          channels: [
            for (var i = 0; i < 600; i++)
              KaedeChannel(
                  ref: EntityRef.parse('${i + 100}@home.example'),
                  guildRef: guild,
                  name: 'channel-$i',
                  type: ChannelType.text,
                  position: i,
                  permissions: BigInt.zero),
            KaedeChannel(
                ref: EntityRef.parse('8@home.example'),
                guildRef: guild,
                name: 'other',
                type: ChannelType.text,
                position: 1,
                permissions: BigInt.zero)
          ],
          accountRef: null,
          onJump: (_) async {},
        ),
      ));
      final unavailable =
          find.text('Search is unavailable for this encrypted conversation.');
      expect(find.text('general'), findsOneWidget);
      expect(unavailable, findsOneWidget);
      Future<void> chooseChannel(String label) async {
        await tester.tap(find.byKey(const ValueKey('search-channel-picker')));
        await tester.pumpAndSettle();
        if (label.startsWith('#')) {
          await tester.enterText(
              find.byKey(const ValueKey('search-channel-query')),
              label.substring(1));
          await tester.pumpAndSettle();
        }
        await tester.tap(find.text(label).last);
        await tester.pumpAndSettle();
      }

      await chooseChannel('#other');
      expect(unavailable, findsNothing);
      expect(find.text('other'), findsOneWidget);
      expect(
          find.byKey(const ValueKey('message-search-query')), findsOneWidget);
      await chooseChannel('All channels');
      expect(find.text('All channels'), findsOneWidget);
      expect(unavailable, findsNothing);
      await chooseChannel('#general');
      expect(unavailable, findsOneWidget);
    });

    testWidgets('conversation recipients populate From and Mentions pickers',
        (tester) async {
      final repository = KaedeRepository(
        KaedeApiClient(vault: const SessionVault()),
      );
      final channel = KaedeChannel(
        ref: EntityRef.parse('7@home.example'),
        type: ChannelType.dm,
        position: 0,
        permissions: BigInt.zero,
        recipients: <KaedeUser>[maple],
      );
      await tester.pumpWidget(MaterialApp(
        home: MessageSearchScreen(
          repository: repository,
          scope: 'channel',
          scopeRef: channel.ref,
          channel: channel,
          accountRef: null,
          onJump: (_) async {},
        ),
      ));

      await tester.tap(find.byKey(const ValueKey('search-author')));
      await tester.pumpAndSettle();

      expect(find.text('Maple'), findsOneWidget);
      expect(find.text('maple@remote.example'), findsOneWidget);
      await tester.tap(find.text('Maple'));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const ValueKey('search-mention')));
      await tester.pumpAndSettle();
      expect(find.text('maple@remote.example'), findsOneWidget);
      await tester.tap(find.text('Maple').last);
      await tester.pumpAndSettle();
      expect(find.byKey(const ValueKey('message-search-member-picker')),
          findsNothing);
    });

    testWidgets('author type filter includes bots separately from webhooks',
        (tester) async {
      final repository = KaedeRepository(
        KaedeApiClient(vault: const SessionVault()),
      );
      final channel = KaedeChannel(
        ref: EntityRef.parse('7@home.example'),
        type: ChannelType.dm,
        position: 0,
        permissions: BigInt.zero,
      );
      await tester.pumpWidget(MaterialApp(
        home: MessageSearchScreen(
          repository: repository,
          scope: 'channel',
          scopeRef: channel.ref,
          channel: channel,
          accountRef: null,
          onJump: (_) async {},
        ),
      ));

      await tester.tap(find.byKey(const ValueKey('search-author-type-null')));
      await tester.pumpAndSettle();

      expect(find.text('Bots'), findsOneWidget);
      expect(find.text('Webhooks'), findsOneWidget);
    });

    testWidgets('member picker scrolls in compact keyboard space',
        (tester) async {
      tester.view.physicalSize = const Size(640, 360);
      tester.view.devicePixelRatio = 1;
      addTearDown(tester.view.resetPhysicalSize);
      addTearDown(tester.view.resetDevicePixelRatio);
      addTearDown(tester.view.resetViewInsets);
      final repository = KaedeRepository(
        KaedeApiClient(vault: const SessionVault()),
      );
      final channel = KaedeChannel(
        ref: EntityRef.parse('7@home.example'),
        type: ChannelType.dm,
        position: 0,
        permissions: BigInt.zero,
        recipients: <KaedeUser>[
          for (var i = 1; i <= 30; i++)
            KaedeUser(
                ref: EntityRef.parse('$i@remote.example'),
                username: 'Member $i',
                handle: 'member$i@remote.example')
        ],
      );
      await tester.pumpWidget(MaterialApp(
        home: MessageSearchScreen(
          repository: repository,
          scope: 'channel',
          scopeRef: channel.ref,
          channel: channel,
          accountRef: null,
          onJump: (_) async {},
        ),
      ));

      final author = find.byKey(const ValueKey('search-author'));
      await tester.ensureVisible(author);
      await tester.tap(author);
      await tester.pumpAndSettle();
      tester.view.viewInsets = const FakeViewPadding(bottom: 180);
      await tester.pump();

      expect(tester.takeException(), isNull);
      expect(
        find.byKey(const ValueKey('message-search-member-picker')),
        findsOneWidget,
      );
      expect(
        find.byKey(const ValueKey('message-search-member-query')),
        findsOneWidget,
      );
      final member = find.text('Member 30');
      expect(member.hitTestable(), findsNothing);
      await tester.scrollUntilVisible(member, 100,
          scrollable: find
              .descendant(
                  of: find
                      .byKey(const ValueKey('message-search-member-picker')),
                  matching: find.byType(Scrollable))
              .first);
      await tester.pumpAndSettle();
      await tester.tap(member);
      await tester.pumpAndSettle();
      expect(find.byKey(const ValueKey('message-search-member-picker')),
          findsNothing);
      expect(find.textContaining('Member 30'), findsOneWidget);
    });

    testWidgets('search filters remain scrollable above the keyboard',
        (tester) async {
      tester.view.physicalSize = const Size(430, 760);
      tester.view.devicePixelRatio = 1;
      tester.view.viewInsets = const FakeViewPadding(bottom: 300);
      addTearDown(tester.view.resetPhysicalSize);
      addTearDown(tester.view.resetDevicePixelRatio);
      addTearDown(tester.view.resetViewInsets);
      final repository = KaedeRepository(
        KaedeApiClient(vault: const SessionVault()),
      );
      final channel = KaedeChannel(
        ref: EntityRef.parse('7@home.example'),
        type: ChannelType.dm,
        position: 0,
        permissions: BigInt.zero,
        recipients: <KaedeUser>[maple],
      );
      await tester.pumpWidget(MaterialApp(
        home: MessageSearchScreen(
          repository: repository,
          scope: 'channel',
          scopeRef: channel.ref,
          channel: channel,
          accountRef: null,
          onJump: (_) async {},
        ),
      ));
      await tester.tap(find.byKey(const ValueKey('message-search-query')));
      await tester.pump();

      expect(tester.takeException(), isNull);
      expect(find.byType(ListView), findsWidgets);
      final mention = find.byKey(const ValueKey('search-mention'));
      await tester.scrollUntilVisible(mention, 100,
          scrollable: find.byType(Scrollable).last);
      await tester.pumpAndSettle();
      await tester.tap(mention);
      await tester.pumpAndSettle();
      expect(find.byKey(const ValueKey('message-search-member-picker')),
          findsOneWidget);
      expect(find.text('maple@remote.example'), findsOneWidget);
    });

    testWidgets('from operator offers matching conversation members',
        (tester) async {
      final repository = KaedeRepository(
        KaedeApiClient(vault: const SessionVault()),
      );
      final channel = KaedeChannel(
        ref: EntityRef.parse('7@home.example'),
        type: ChannelType.dm,
        position: 0,
        permissions: BigInt.zero,
        recipients: <KaedeUser>[maple],
      );
      await tester.pumpWidget(MaterialApp(
        home: MessageSearchScreen(
          repository: repository,
          scope: 'channel',
          scopeRef: channel.ref,
          channel: channel,
          accountRef: null,
          onJump: (_) async {},
        ),
      ));

      await tester.enterText(
          find.byKey(const ValueKey('message-search-query')), 'from:map');
      await tester.pump();

      expect(find.text('Maple'), findsOneWidget);
      expect(find.text('maple@remote.example'), findsOneWidget);
    });
  });

  group('mobile message markdown', () {
    final self = KaedeUser(
      ref: EntityRef.parse('1@home.example'),
      username: 'self',
      handle: 'self@home.example',
    );
    final remoteGuildRef = EntityRef.parse('7@remote.example');

    KaedeGuild remoteGuild({List<KaedeRole> roles = const <KaedeRole>[]}) =>
        KaedeGuild(
          ref: remoteGuildRef,
          name: 'Remote guild',
          ownerRef: EntityRef.parse('2@remote.example'),
          permissions: BigInt.zero,
          unavailable: false,
          roles: roles,
        );

    test('distinguishes chat emphasis, subtext and quote boundaries', () {
      final document = md.Document(
        inlineSyntaxes: [MessageUnderlineSyntax()],
        blockSyntaxes: [
          MessageSubtextSyntax(Colors.grey),
          MessageQuoteSyntax(),
        ],
      );
      final blocks = document.parseLines([
        '*one* _two_ **three** __four__ `__five__`',
        '-# note',
        '> quoted',
        'plain',
        '>>> rest',
        'last',
      ]).cast<md.Element>();
      expect(blocks.map((block) => block.tag), [
        'p',
        'p',
        'blockquote',
        'p',
        'blockquote',
      ]);
      expect(blocks.first.children!.whereType<md.Element>().map((e) => e.tag), [
        'em',
        'em',
        'strong',
        'u',
        'code',
      ]);
      expect((blocks[1].children!.single as md.Element).tag, 'small');
      expect(blocks.last.textContent, contains('last'));
    });

    test('message links preserve labels and reject unsafe destinations', () {
      final markup =
          formatMessageLink('Guide [v2]', 'https://example.org/a(1)');
      expect(markup, r'[Guide \[v2\]](https://example.org/a%281%29)');
      final link = selectedMessageLink(TextEditingValue(
        text: 'See $markup today',
        selection: const TextSelection(baseOffset: 5, extentOffset: 10),
      ));
      expect(link?.label, 'Guide [v2]');
      expect(link?.start, 4);
      expect(link?.end, 4 + markup!.length);
      expect(formatMessageLink('Guide', 'javascript:alert(1)'), isNull);
      expect(formatMessageLink('Guide', 'https://foo@host.com'), isNull);
    });

    test('selection formatting preserves bold when toggling italics', () {
      const value = TextEditingValue(
        text: '**word**',
        selection: TextSelection(baseOffset: 2, extentOffset: 6),
      );
      final combined = formatMessageSelection(value, '*');
      expect(combined.text, '***word***');
      expect(formatMessageSelection(combined, '*'), value);
    });

    test('formats a relative timestamp without altering an inline code example',
        () {
      final doc = md.Document(
          inlineSyntaxes: [MessageReferenceSyntax()],
          extensionSet: chatExtensions);
      final nodes = doc.parseInline('<t:1618953630:R> `<t:1618953630:R>`');
      expect(nodes.whereType<md.Element>().map((e) => e.tag),
          ['kaede-reference', 'code']);
      expect(relativeMessageTime(-3600, 'en'), '1 hour ago');
      expect(relativeMessageTime(3600, 'ja'), '1時間後');
    });

    test('spoiler commands protect every block, leaving fenced examples intact',
        () {
      expect(
          coverSpoilerLines(expandSpoilerCommand('/spoiler first\n\n# second')),
          '||first||\n\n||# second||');
      const example = '```\n||one\ntwo||\n```';
      expect(coverSpoilerLines(example), example);
    });

    testWidgets('live formatting retains source offsets and IME composition',
        (tester) async {
      final controller = MessageEditingController(text: '**bold** __word__');
      addTearDown(controller.dispose);
      await tester.pumpWidget(
          MaterialApp(home: Scaffold(body: TextField(controller: controller))));
      final context = tester.element(find.byType(TextField));
      final span = controller.buildTextSpan(
          context: context, style: const TextStyle(), withComposing: true);
      expect(span.toPlainText(), controller.text);
      expect(
          span.children!
              .whereType<TextSpan>()
              .firstWhere((s) => s.text == 'word')
              .style
              ?.decoration,
          TextDecoration.underline);
      controller.value = controller.value
          .copyWith(composing: const TextRange(start: 2, end: 6));
      expect(
          controller
              .buildTextSpan(
                  context: context,
                  style: const TextStyle(),
                  withComposing: true)
              .toPlainText(),
          controller.text);
    });

    test('parses practical web tokens as dedicated inline elements', () {
      final document = md.Document(
        inlineSyntaxes: <md.InlineSyntax>[MessageTokenSyntax()],
        extensionSet: md.ExtensionSet.gitHubFlavored,
      );
      final tags = document
          .parseInline(
            '<@42@remote.example> <@&8@home.example> #general <:wave:9@home.example>',
          )
          .whereType<md.Element>()
          .map((element) => element.tag);

      expect(
        tags,
        <String>[
          'kaede-user-mention',
          'kaede-role-mention',
          'kaede-channel-token',
          'kaede-custom-emoji',
        ],
      );
    });

    test('media previews preserve labeled links and skip spoilers', () {
      expect(previewMediaUrl('[Photo](https://cdn.example/pic.png)'), isNull);
      expect(
        previewMediaUrl(
          'Keep ||[this](https://cdn.example/private.png) concealed|| please',
        ),
        isNull,
      );
      expect(
        previewMediaUrl(
          '||https://cdn.example/private.png hidden|| '
          'https://cdn.example/public.webp',
        ),
        Uri.parse('https://cdn.example/public.webp'),
      );
    });

    testWidgets('encrypted Markdown keeps image links on this device',
        (tester) async {
      const url = 'https://guild.example/invite/Ab12Cd34';
      Widget message({required bool allowExternalMedia}) => MaterialApp(
            home: Scaffold(
              body: KaedeMessageMarkdown(
                content: '![Guild invitation]($url)',
                state: const MobileState(),
                allowExternalMedia: allowExternalMedia,
              ),
            ),
          );

      await tester.pumpWidget(message(allowExternalMedia: false));
      expect(find.text('Guild invitation'), findsOneWidget);
      expect(find.byType(Image), findsNothing);

      await tester.pumpWidget(message(allowExternalMedia: true));
      expect(tester.widget<Image>(find.byType(Image)).image,
          const NetworkImage(url));

      await tester.pumpWidget(message(allowExternalMedia: false));
      expect(find.text('Guild invitation'), findsOneWidget);
      expect(find.byType(Image), findsNothing);
    });

    test('reply previews redact all spoiler contents', () {
      final preview = spoilerSafeReplyPreview(
        'Before ||classified|| and ||second\nsecret|| after',
      );

      expect(preview, 'Before Spoiler and Spoiler after');
      expect(preview, isNot(contains('classified')));
      expect(preview, isNot(contains('secret')));

      final injected = KaedeMessage.fromJson(<String, Object?>{
        'id': '11',
        'origin_domain': 'home.example',
        'channel_id': '10',
        'channel_domain': 'home.example',
        'author_id': '2',
        'author_domain': 'home.example',
        'content': 'peer-injected plaintext',
        'e2ee': <String, Object?>{'ciphertext': 'opaque'},
        'message_type': 0,
        'created_at': '2026-08-28T00:00:00Z',
      });
      expect(replyReferencePreview(injected), 'Encrypted message unavailable');
    });

    testWidgets('refreshes user and role tokens when identity data resolves',
        (tester) async {
      const content =
          '<@42@remote.example> <@&8@remote.example> deployment complete';
      final initial = MobileState(
        user: self,
        guilds: <KaedeGuild>[remoteGuild()],
        selectedGuild: remoteGuildRef,
      );
      await tester.pumpWidget(MaterialApp(
        home: Scaffold(
          body: KaedeMessageMarkdown(content: content, state: initial),
        ),
      ));

      expect(find.text('@unknown-user'), findsOneWidget);
      expect(find.text('@unknown-role'), findsOneWidget);

      final maple = KaedeUser(
        ref: EntityRef.parse('42@remote.example'),
        username: 'maple',
        handle: 'maple@remote.example',
        displayName: 'Maple',
      );
      final moderators = KaedeRole(
        ref: EntityRef.parse('8@remote.example'),
        guildRef: remoteGuildRef,
        name: 'Moderators',
        color: 0x45aaff,
        permissions: BigInt.zero,
        position: 1,
        hoist: true,
        mentionable: true,
      );
      final resolved = MobileState(
        user: self,
        guilds: <KaedeGuild>[
          remoteGuild(roles: <KaedeRole>[moderators]),
        ],
        selectedGuild: remoteGuildRef,
        userProfiles: <EntityRef, KaedeUser>{maple.ref: maple},
      );
      await tester.pumpWidget(MaterialApp(
        home: Scaffold(
          body: KaedeMessageMarkdown(content: content, state: resolved),
        ),
      ));
      await tester.pump();

      expect(find.text('@unknown-user'), findsNothing);
      expect(find.text('@unknown-role'), findsNothing);
      expect(find.text('@Maple'), findsOneWidget);
      expect(find.text('@Moderators'), findsOneWidget);
    });

    testWidgets('resolves legacy bare mentions against the account domain',
        (tester) async {
      final local = KaedeUser(
        ref: EntityRef.parse('42@home.example'),
        username: 'local-maple',
        handle: 'local-maple@home.example',
        displayName: 'Local Maple',
      );
      final remoteCollision = KaedeUser(
        ref: EntityRef.parse('42@remote.example'),
        username: 'remote-maple',
        handle: 'remote-maple@remote.example',
        displayName: 'Remote Maple',
      );
      final state = MobileState(
        user: self,
        guilds: <KaedeGuild>[remoteGuild()],
        selectedGuild: remoteGuildRef,
        userProfiles: <EntityRef, KaedeUser>{
          local.ref: local,
          remoteCollision.ref: remoteCollision,
        },
      );
      await tester.pumpWidget(MaterialApp(
        home: Scaffold(
          body: KaedeMessageMarkdown(content: '<@42>', state: state),
        ),
      ));

      expect(find.text('@Local Maple'), findsOneWidget);
      expect(find.text('@Remote Maple'), findsNothing);
    });

    testWidgets('a trailing fenced block displays highlighted code',
        (tester) async {
      await tester.pumpWidget(const MaterialApp(
        home: Scaffold(
          body: KaedeMessageMarkdown(
            content: 'Example\n```dart\nfinal answer = 42;\n```',
            state: MobileState(),
          ),
        ),
      ));

      expect(find.textContaining('final answer = 42;', findRichText: true),
          findsOneWidget);
    });

    testWidgets('spoilers stay concealed until explicitly revealed',
        (tester) async {
      final semantics = tester.ensureSemantics();
      await tester.pumpWidget(const MaterialApp(
        home: Scaffold(
          body: KaedeMessageMarkdown(
            content: 'Before ||secret plans|| after',
            state: MobileState(),
          ),
        ),
      ));

      expect(find.bySemanticsLabel(RegExp('secret plans')), findsNothing);
      expect(find.bySemanticsLabel('Reveal spoiler'), findsOneWidget);
      await tester.tap(find.bySemanticsLabel('Reveal spoiler'));
      await tester.pumpAndSettle();

      expect(
        find.bySemanticsLabel(RegExp(r'^Spoiler: secret plans\.')),
        findsOneWidget,
      );
      semantics.dispose();
    });
  });

  group('group direct-message models', () {
    test('round-trips group ownership and recipients', () {
      final channel = KaedeChannel.fromJson(<String, Object?>{
        'id': '10',
        'origin_domain': 'alpha.example',
        'guild_id': null,
        'guild_domain': null,
        'type': 1,
        'name': 'Weekend plans',
        'position': 0,
        'conversation_type': 'group',
        'owner_id': '1',
        'owner_domain': 'alpha.example',
        'recipients': <Object?>[
          <String, Object?>{
            'id': '2',
            'origin_domain': 'beta.example',
            'username': 'turtle',
            'handle': 'turtle@beta.example',
            'display_name': 'Turtle',
            'avatar_hash': null,
          },
        ],
      });

      expect(channel.conversationType, 'group');
      expect(
          channel.ownerRef, EntityRef(Snowflake('1'), Domain('alpha.example')));
      expect(channel.recipients.single.handle, 'turtle@beta.example');
      final wire = channel.toJson();
      expect(wire['conversation_type'], 'group');
      expect(wire['owner_id'], '1');
      expect(wire['owner_domain'], 'alpha.example');
      final restored = KaedeChannel.fromJson(wire);
      expect(restored.ownerRef?.wire, '1@alpha.example');
      expect(
          restored.recipients.map((user) => user.ref.wire), ['2@beta.example']);
    });

    test('retains membership notice types across local reconciliation', () {
      final message = KaedeMessage.fromJson(<String, Object?>{
        'id': '11',
        'origin_domain': 'alpha.example',
        'channel_id': '10',
        'channel_domain': 'alpha.example',
        'author_id': '1',
        'author_domain': 'alpha.example',
        'content': 'Alice added Bob to the group.',
        'message_type': 3,
        'created_at': '2026-08-16T12:00:00Z',
      });

      expect(message.messageType, 3);
      expect(message.copyWith().messageType, 3);
      expect(message.toJson()['message_type'], 3);
    });
  });

  group('federated profile refresh', () {
    test(
        'resolved profile cache immediately labels an otherwise unknown mention',
        () {
      final reference = EntityRef(Snowflake('42'), Domain('remote.example'));
      final resolved = KaedeUser(
        ref: reference,
        username: 'maple',
        handle: 'maple@remote.example',
        displayName: 'Maple',
      );
      final state = MobileState(
          userProfiles: <EntityRef, KaedeUser>{reference: resolved});

      final rendered = renderMentionLabels('Hello <@${reference.wire}>', state);

      expect(rendered, contains('[@Maple]'));
      expect(rendered, isNot(contains('42@remote.example]')));
    });

    test('unresolved profiles never expose the history placeholder as a name',
        () {
      final user = KaedeUser.fromJson(<String, Object?>{
        'id': '42',
        'origin_domain': 'remote.example',
        'username': 'history_deadbeef',
        'handle': 'history_deadbeef@remote.example',
        'profile_resolved': false,
      });

      expect(user.name, 'Remote user · remote.example');
      expect(user.name, isNot(contains('history_')));
    });

    test('guild settings roster overlays a live composite profile update', () {
      final reference = EntityRef(Snowflake('42'), Domain('remote.example'));
      final placeholder = KaedeUser(
        ref: reference,
        username: 'history_deadbeef',
        handle: 'history_deadbeef@remote.example',
        profileResolved: false,
      );
      final resolved = KaedeUser(
        ref: reference,
        username: 'maple',
        handle: 'maple@remote.example',
        displayName: 'Maple',
      );
      final snapshot = GuildMember(
        user: placeholder,
        roleIds: const <String>['7'],
        nickname: 'Captain',
        joinedAt: DateTime.utc(2026, 2, 2),
        timeoutUntil: DateTime.utc(2026, 8, 13),
      );

      final overlaid = overlayGuildMemberProfile(
        snapshot,
        <EntityRef, KaedeUser>{reference: resolved},
      );

      expect(overlaid.user, same(resolved));
      expect(overlaid.nickname, 'Captain');
      expect(overlaid.joinedAt, DateTime.utc(2026, 2, 2));
      expect(
          GuildMember.fromJson(overlaid.toJson()).joinedAt, overlaid.joinedAt);
      expect(overlaid.roleIds, const <String>['7']);
      expect(overlaid.timeoutUntil, DateTime.utc(2026, 8, 13));
    });

    test('guild roster profile overlay never matches a snowflake alone', () {
      final placeholder = KaedeUser(
        ref: EntityRef(Snowflake('42'), Domain('remote.example')),
        username: 'history_deadbeef',
        handle: 'history_deadbeef@remote.example',
        profileResolved: false,
      );
      final otherHome = KaedeUser(
        ref: EntityRef(Snowflake('42'), Domain('other.example')),
        username: 'maple',
        handle: 'maple@other.example',
      );
      final snapshot = GuildMember(user: placeholder, roleIds: const []);

      final overlaid = overlayGuildMemberProfile(
        snapshot,
        <EntityRef, KaedeUser>{otherHome.ref: otherHome},
      );

      expect(overlaid, same(snapshot));
      expect(overlaid.user, same(placeholder));
    });
  });

  group('automatic older-history paging', () {
    test('loads only near the oldest edge of a reversed conversation', () {
      expect(
        shouldAutomaticallyLoadEarlier(
          pixels: 1685,
          maxScrollExtent: 2000,
          hasEarlier: true,
          loading: false,
          hasError: false,
        ),
        isTrue,
      );
      expect(
        shouldAutomaticallyLoadEarlier(
          pixels: 1200,
          maxScrollExtent: 2000,
          hasEarlier: true,
          loading: false,
          hasError: false,
        ),
        isFalse,
      );
    });

    test('fills a short viewport but stops for loading, errors, or completion',
        () {
      expect(
        shouldAutomaticallyLoadEarlier(
          pixels: 0,
          maxScrollExtent: 0,
          hasEarlier: true,
          loading: false,
          hasError: false,
        ),
        isTrue,
      );
      for (final state in <({bool hasEarlier, bool loading, bool hasError})>[
        (hasEarlier: false, loading: false, hasError: false),
        (hasEarlier: true, loading: true, hasError: false),
        (hasEarlier: true, loading: false, hasError: true),
      ]) {
        expect(
          shouldAutomaticallyLoadEarlier(
            pixels: 2000,
            maxScrollExtent: 2000,
            hasEarlier: state.hasEarlier,
            loading: state.loading,
            hasError: state.hasError,
          ),
          isFalse,
        );
      }
    });
  });

  group('user-facing errors', () {
    test('classifies network failures with recovery guidance', () {
      final request = RequestOptions(path: '/api/v1/guilds');
      final error = KaedeException.fromDio(DioException(
        requestOptions: request,
        type: DioExceptionType.connectionTimeout,
      ));

      expect(error.code, 'NETWORK_ERROR');
      expect(
          error.message,
          matches(
              RegExp(r'(too long|timeout).*connect', caseSensitive: false)));
      expect(error.message,
          matches(RegExp(r'check.*connection', caseSensitive: false)));
      expect(error.message, isNot(contains('DioException')));
    });

    test('hides server internals and includes a safe support reference', () {
      final request = RequestOptions(path: '/api/v1/guilds/1');
      final error = KaedeException.fromDio(DioException(
        requestOptions: request,
        type: DioExceptionType.badResponse,
        response: Response<Object?>(
          requestOptions: request,
          statusCode: 500,
          data: <String, Object?>{
            'code': 'INTERNAL_SERVER_ERROR',
            'message': 'SQLAlchemy MissingGreenlet at /srv/app/secrets.py',
            'trace_id': 'trace-a1b2c3',
          },
        ),
      ));
      final message = userFacingError(
        error,
        summary: 'Could not save the guild',
      );

      expect(message,
          matches(RegExp(r'server.*(problem|error)', caseSensitive: false)));
      expect(message, contains('trace-a1b2c3'));
      expect(message, isNot(contains('SQLAlchemy')));
      expect(message, isNot(contains('/srv/app')));
      expect(message, isNot(contains('INTERNAL_SERVER_ERROR')));
    });

    test('explains validation fields instead of showing raw payloads', () {
      final request = RequestOptions(path: '/api/v1/users/@me');
      final error = KaedeException.fromDio(DioException(
        requestOptions: request,
        type: DioExceptionType.badResponse,
        response: Response<Object?>(
          requestOptions: request,
          statusCode: 422,
          data: <String, Object?>{
            'detail': <Object?>[
              <String, Object?>{
                'loc': <Object?>['body', 'display_name'],
                'msg': 'Field required',
                'type': 'missing',
              },
            ],
          },
        ),
      ));

      expect(error.message,
          matches(RegExp(r'display name.*required', caseSensitive: false)));
      expect(error.message, isNot(contains('VALIDATION')));
    });

    test('prefers the safe validation summary and accepts current issue keys',
        () {
      final request = RequestOptions(path: '/api/v1/users/@me');
      KaedeException parse(Map<String, Object?> data) =>
          KaedeException.fromDio(DioException(
            requestOptions: request,
            type: DioExceptionType.badResponse,
            response: Response<Object?>(
              requestOptions: request,
              statusCode: 422,
              data: data,
            ),
          ));
      final issues = <Object?>[
        <String, Object?>{
          'location': <Object?>['body', 'display_name'],
          'message': 'Field required',
          'type': 'missing',
        },
      ];

      expect(
        parse(<String, Object?>{
          'code': 'VALIDATION_ERROR',
          'message': 'The display name field is required.',
          'errors': issues,
        }).message,
        'The display name field is required.',
      );
      expect(
        parse(<String, Object?>{'errors': issues}).message,
        matches(RegExp(r'display name.*required', caseSensitive: false)),
      );
      expect(
        parse(<String, Object?>{
          'detail': <String, Object?>{
            'code': 'VALIDATION_ERROR',
            'errors': <Object?>[
              <String, Object?>{
                'loc': <Object?>['body', 'display_name'],
                'msg': 'Field required',
                'type': 'missing',
              },
            ],
          },
        }).message,
        matches(RegExp(r'display name.*required', caseSensitive: false)),
      );
    });

    test('formats retry timing and upload limits from server extensions', () {
      final request = RequestOptions(path: '/api/v1/attachments');
      final rateLimit = KaedeException.fromDio(DioException(
        requestOptions: request,
        type: DioExceptionType.badResponse,
        response: Response<Object?>(
          requestOptions: request,
          statusCode: 429,
          data: <String, Object?>{
            'code': 'SLOWMODE_RATE_LIMITED',
            'retry_after_ms': 2500,
          },
        ),
      ));
      final tooLarge = KaedeException.fromDio(DioException(
        requestOptions: request,
        type: DioExceptionType.badResponse,
        response: Response<Object?>(
          requestOptions: request,
          statusCode: 413,
          data: <String, Object?>{
            'code': 'ATTACHMENT_TOO_LARGE',
            'max_bytes': 8 * 1024 * 1024,
          },
        ),
      ));

      expect(rateLimit.message, 'Slow mode is active. Try again in 3 seconds.');
      expect(tooLarge.message, contains('8 MiB limit'));

      final voiceRetry = KaedeException.fromDio(DioException(
        requestOptions: request,
        type: DioExceptionType.badResponse,
        response: Response<Object?>(
          requestOptions: request,
          statusCode: 503,
          data: <String, Object?>{
            'code': 'VOICE_HOME_UNREACHABLE',
            'retry_after_ms': 2500,
          },
        ),
      ));
      expect(voiceRetry.message, contains('3 seconds'));
      expect(voiceRetry.message, isNot(contains('a moment')));
    });

    test('describes federation storage limits as an instance problem', () {
      final request = RequestOptions(path: '/api/v1/channels/1/messages');
      KaedeException parse(String code) => KaedeException.fromDio(DioException(
            requestOptions: request,
            type: DioExceptionType.badResponse,
            response: Response<Object?>(
              requestOptions: request,
              statusCode: 507,
              data: <String, Object?>{'code': code},
            ),
          ));

      expect(
        parse('FEDERATED_DM_STORAGE_QUOTA_EXCEEDED').message,
        matches(RegExp(r'instance.*direct.message', caseSensitive: false)),
      );
      expect(
        parse('KAED_FED_REPLICA_QUOTA_EXCEEDED').message,
        matches(RegExp(r'guild.*replica.*cache limit', caseSensitive: false)),
      );
      expect(
        parse('FEDERATED_DM_HISTORY_UNAVAILABLE').message,
        matches(RegExp(r'recent messages.*available', caseSensitive: false)),
      );
      expect(
        parse('FEDERATION_IDENTITY_STORAGE_QUOTA_EXCEEDED').message,
        matches(RegExp(r'cannot.*cache.*remote account', caseSensitive: false)),
      );
      expect(
        parse('FEDERATION_INSTANCE_STORAGE_QUOTA_EXCEEDED').message,
        matches(RegExp(r'cannot.*cache.*remote server', caseSensitive: false)),
      );
      expect(
        parse('FEDERATION_OUTBOX_CAPACITY_EXCEEDED').message,
        matches(RegExp(r'nothing.*saved', caseSensitive: false)),
      );
      expect(
        parse('KAED_FED_RELATIONSHIP_REQUEST_QUOTA_EXCEEDED').message,
        contains('friend request'),
      );
      expect(
        parse('FEDERATED_GUILD_HISTORY_TEMPORARILY_UNAVAILABLE').message,
        matches(RegExp(r'retry.*automatic', caseSensitive: false)),
      );
      expect(
        parse('FEDERATED_GUILD_HISTORY_LIMIT_REACHED').message,
        matches(RegExp(r'recent messages.*new activity.*available',
            caseSensitive: false)),
      );
      expect(
        parse('FEDERATED_GUILD_HISTORY_REJECTED').message,
        matches(RegExp(r'not.*safe.*import', caseSensitive: false)),
      );
    });

    test('does not expose raw exception prefixes or local secrets', () {
      final message = userFacingError(
        StateError('token=top-secret at /data/user/0/kaede'),
      );

      expect(message, contains('Something unexpected went wrong'));
      expect(message, isNot(contains('Bad state')));
      expect(message, isNot(contains('top-secret')));
      expect(message, isNot(contains('/data/user')));
      expect(
        userFacingError(const UserInputException('Choose an image.')),
        'Choose an image.',
      );
      expect(
        userFacingError('MISSING_PERMISSIONS'),
        'You do not have permission to do that.',
      );
      expect(
        userFacingError('UNRECOGNIZED_INTERNAL_CODE'),
        isNot(contains('UNRECOGNIZED_INTERNAL_CODE')),
      );
      expect(
        userFacingError('Failed at /home/user: token=top-secret'),
        isNot(contains('/home/user')),
      );
      expect(
        userFacingError('Failed at /home/user: token=top-secret'),
        isNot(contains('top-secret')),
      );
    });

    test('formats realtime errors and voice disconnect reasons', () {
      final gateway = userFacingGatewayError(
        <String, Object?>{
          'code': 'DM_PRIVACY_REJECTED',
          'reason': 'DM_PRIVACY_REJECTED',
          'trace_id': 'gateway-1234',
        },
        fallback: 'The direct message could not be opened.',
      );

      expect(gateway, contains('privacy settings'));
      expect(gateway, contains('gateway-1234'));
      expect(gateway, isNot(contains('DM_PRIVACY_REJECTED')));
      expect(
        voiceDisconnectMessage(DisconnectReason.participantRemoved),
        matches(RegExp(r'device.*moderator', caseSensitive: false)),
      );
      expect(
        voiceDisconnectMessage(DisconnectReason.duplicateIdentity),
        matches(RegExp(r'stay.*disconnected', caseSensitive: false)),
      );
      expect(
        voiceDisconnectMessage(DisconnectReason.reconnectAttemptsExceeded),
        matches(RegExp(r'connection.*voice.*lost', caseSensitive: false)),
      );
    });
  });

  group('scanned profile media', () {
    test('accepts supported picker types without mislabeling unknown images',
        () {
      expect(imageUploadContentType('avatar.PNG'), 'image/png');
      expect(imageUploadContentType('avatar.jpeg'), 'image/jpeg');
      expect(imageUploadContentType('avatar', reportedType: 'image/webp'),
          'image/webp');
      expect(imageUploadContentType('avatar.heic'), isNull);
      expect(
        imageUploadContentType('avatar.heic', reportedType: 'image/heic'),
        isNull,
      );
    });
  });

  group('notification preview preference', () {
    test('defaults on but preserves an explicit opt-out', () {
      expect(notificationPreviewsEnabled(const <String, bool>{}), isTrue);
      expect(
        notificationPreviewsEnabled(
          const <String, bool>{'show_notification_previews': true},
        ),
        isTrue,
      );
      expect(
        notificationPreviewsEnabled(
          const <String, bool>{'show_notification_previews': false},
        ),
        isFalse,
      );
    });
  });

  group('wire identifiers', () {
    test('federated references retain their home instance', () {
      final reference = EntityRef.parse('76423789306458112@Chat.Example.');
      expect(reference.id.value, '76423789306458112');
      expect(reference.domain.value, 'chat.example');
      expect(reference.toString(), '76423789306458112@chat.example');
    });

    test('local shorthand requires an explicit local domain', () {
      expect(
        EntityRef.parse('76423789306458112', localDomain: Domain('kaede.chat')),
        EntityRef.parse('76423789306458112@kaede.chat'),
      );
      expect(() => EntityRef.parse('76423789306458112'), throwsFormatException);
    });

    test('decodes structured references used by typed API payloads', () {
      expect(
        EntityRef.fromJson(<String, Object?>{
          'id': '79044282979201024',
          'origin_domain': 'Kaede.Chat',
        }),
        EntityRef.parse('79044282979201024@kaede.chat'),
      );
      expect(
        EntityRef.fromJson('79044282979201024@kaede.chat'),
        EntityRef.parse('79044282979201024@kaede.chat'),
      );
    });

    test('decodes rolling DM history and replica synchronization status', () {
      final dm = KaedeChannel.fromJson(<String, Object?>{
        'id': '79044282979201024',
        'origin_domain': 'kaede.chat',
        'type': 1,
        'position': 0,
        'permissions': '0',
        'history_truncated': true,
        'history_retention': 'rolling_replica_cache',
        'oldest_available_message_ref': <String, Object?>{
          'id': '79044282979201025',
          'origin_domain': 'remote.example',
        },
        'history_degraded_code': 'FEDERATED_DM_HISTORY_TRUNCATED',
      });
      expect(dm.historyTruncated, isTrue);
      expect(dm.historyRetention, 'rolling_replica_cache');
      expect(
        dm.oldestAvailableMessageRef,
        EntityRef.parse('79044282979201025@remote.example'),
      );

      final historyMessage = KaedeMessage.fromJson(<String, Object?>{
        'id': '79044282979201025',
        'origin_domain': 'remote.example',
        'channel_id': '79044282979201024',
        'channel_domain': 'kaede.chat',
        'author_id': '79044282979201027',
        'author_domain': 'remote.example',
        'created_at': '2026-08-12T12:00:00Z',
        'history_page_error_code': 'FEDERATED_DM_HISTORY_UNAVAILABLE',
        'history_page_retry_after_ms': 5000,
      });
      expect(historyMessage.historyPageErrorCode,
          'FEDERATED_DM_HISTORY_UNAVAILABLE');
      expect(historyMessage.historyPageRetryAfterMs, 5000);

      final guild = KaedeGuild.fromJson(<String, Object?>{
        'id': '79044282979201026',
        'origin_domain': 'remote.example',
        'name': 'Remote guild',
        'owner_id': '79044282979201027',
        'permissions': '0',
        'unavailable': false,
        'sync_status': 'quota_paused',
        'sync_error_code': 'KAED_FED_REPLICA_QUOTA_EXCEEDED',
        'history_sync_status': 'retrying',
        'history_sync_error_code': 'KAED_FED_HISTORY_CAPACITY',
        'history_sync_retry_after_ms': 60000,
      });
      expect(guild.syncStatus, 'quota_paused');
      expect(guild.syncErrorCode, 'KAED_FED_REPLICA_QUOTA_EXCEEDED');
      expect(guild.historySyncStatus, 'retrying');
      expect(guild.historySyncErrorCode, 'KAED_FED_HISTORY_CAPACITY');
      expect(guild.historySyncRetryAfterMs, 60000);
    });

    test('rejects non-canonical snowflakes and unsafe host input', () {
      for (final value in <String>[
        '0',
        '01',
        '-1',
        '9223372036854775808',
      ]) {
        expect(() => Snowflake(value), throwsFormatException, reason: value);
      }
      for (final value in <String>[
        'https://kaede.chat',
        'kaede.chat:443',
        'user@kaede.chat',
        '-bad.example',
        'bad_.example',
      ]) {
        expect(() => Domain(value), throwsFormatException, reason: value);
      }
    });
  });

  group('conversation restoration', () {
    final dm = KaedeChannel(
      ref: EntityRef.parse('10@home.example'),
      type: ChannelType.dm,
      position: 0,
      permissions: BigInt.zero,
    );
    final localText = KaedeChannel(
      ref: EntityRef.parse('10@remote.example'),
      type: ChannelType.text,
      position: 2,
      permissions: BigInt.zero,
    );
    final guild = KaedeGuild(
      ref: EntityRef.parse('20@home.example'),
      name: 'Guild',
      ownerRef: EntityRef.parse('30@home.example'),
      permissions: BigInt.zero,
      unavailable: false,
      channels: <KaedeChannel>[localText],
    );

    test('uses the exact saved composite reference', () {
      expect(
        resolveInitialConversation(
          saved: <String, Object?>{
            'id': '10',
            'origin_domain': 'remote.example',
          },
          dms: <KaedeChannel>[dm],
          guilds: <KaedeGuild>[guild],
        )?.ref,
        localText.ref,
      );
    });

    test('falls back deterministically when saved channel is inaccessible', () {
      expect(
        resolveInitialConversation(
          saved: '999@home.example',
          dms: <KaedeChannel>[dm],
          guilds: <KaedeGuild>[guild],
        )?.ref,
        dm.ref,
      );
    });
  });

  test('REST navigation refresh preserves live guild history warning', () {
    KaedeGuild guild({String? historyStatus, String? historyCode}) =>
        KaedeGuild(
          ref: EntityRef.parse('20@remote.example'),
          name: 'Remote guild',
          ownerRef: EntityRef.parse('30@remote.example'),
          permissions: BigInt.zero,
          unavailable: false,
          historySyncStatus: historyStatus,
          historySyncErrorCode: historyCode,
          historySyncRetryAfterMs: historyStatus == null ? null : 60000,
        );

    final refreshed = preserveGuildHistorySync(
      <KaedeGuild>[
        guild(
          historyStatus: 'retrying',
          historyCode: 'KAED_FED_HISTORY_CAPACITY',
        ),
      ],
      <KaedeGuild>[guild()],
    );

    expect(refreshed.single.historySyncStatus, 'retrying');
    expect(
      refreshed.single.historySyncErrorCode,
      'KAED_FED_HISTORY_CAPACITY',
    );
    expect(refreshed.single.historySyncRetryAfterMs, 60000);
  });

  group('guild navigation', () {
    KaedeGuild guild(String ref, String name) => KaedeGuild(
          ref: EntityRef.parse(ref),
          name: name,
          ownerRef: EntityRef.parse('30@home.example'),
          permissions: BigInt.zero,
          unavailable: false,
        );

    final guilds = <KaedeGuild>[
      guild('10@home.example', 'Local'),
      guild('10@remote.example', 'Remote'),
      guild('20@home.example', 'New'),
    ];

    test('dissolves a stale group and preserves composite references', () {
      final navigation = GuildNavigation.fromJson(<String, Object?>{
        'items': <Object?>[
          <String, Object?>{
            'kind': 'group',
            'id': 'friends',
            'name': 'Friends',
            'guilds': <String>['10@remote.example', '99@gone.example'],
            'collapsed': true,
          },
          <String, Object?>{'kind': 'guild', 'guild': '10@home.example'},
        ],
      });

      final reconciled = reconcileGuildNavigation(navigation, guilds);
      expect(
        reconciled.toJson(),
        <String, Object?>{
          'items': <Object?>[
            <String, Object?>{'kind': 'guild', 'guild': '10@remote.example'},
            <String, Object?>{'kind': 'guild', 'guild': '10@home.example'},
            <String, Object?>{'kind': 'guild', 'guild': '20@home.example'},
          ],
        },
      );
    });

    test('creates groups and reorders top-level items without losing guilds',
        () {
      var navigation =
          reconcileGuildNavigation(const GuildNavigation(), guilds);
      navigation = createGuildNavigationGroup(
        navigation,
        'group_1',
        'Favorites',
        <EntityRef>[guilds[0].ref, guilds[1].ref],
        color: '#3977de',
      );
      navigation = GuildNavigation.fromJson(navigation.toJson());
      navigation = reorderGuildNavigation(navigation, 1, 0);

      expect(navigation.items.first, isA<GuildNavigationGuildItem>());
      final group = navigation.items.last as GuildNavigationGroupItem;
      expect(group.color, '#3977de');
      expect(group.guilds, <EntityRef>[guilds[0].ref, guilds[1].ref]);
      navigation = replaceGuildNavigationGroup(
        updateGuildNavigationGroup(navigation, group.id, collapsed: true),
        group.id,
        group.name,
        [guilds[1].ref, guilds[2].ref],
      );
      final edited = navigation.items.first as GuildNavigationGroupItem;
      expect(edited.color, group.color);
      expect(edited.collapsed, isTrue);
      expect((navigation.items.last as GuildNavigationGuildItem).guild,
          guilds[0].ref);
      expect(
        ungroupGuildNavigation(navigation, group.id)
            .items
            .whereType<GuildNavigationGuildItem>()
            .map((item) => item.guild)
            .toSet(),
        guilds.map((guild) => guild.ref).toSet(),
      );
    });
  });

  test(
      'only clean, ordinary video attachments can use the cached H.264 variant',
      () {
    final original = <String, Object?>{
      'id': '79044282979201024',
      'origin_domain': 'kaede.chat',
      'content_type': 'video/quicktime',
      'filename': 'test.mov',
      'scan_status': 'clean',
      'size': 5000,
      'variants': {
        'h264': {'size': 1600, 'content_type': 'video/mp4'}
      },
    };
    final clip =
        KaedeAttachment.fromJson(KaedeAttachment.fromJson(original).toJson());
    expect(clip.hasOptimizedVideo, isTrue);
    expect(clip.optimizedFilename, 'test.mp4');
    expect(clip.filename, 'test.mov');
    final path = attachmentMediaPath(clip.ref, optimizedVideo: true);
    expect(path, '/media/kaede.chat/79044282979201024/h264');
    expect(
        shouldAttachKaedeAuthorization(
            Uri.https('kaede.chat', path), Domain('kaede.chat')),
        isTrue);
    for (final changed in [
      {'scan_status': 'encrypted'},
      {'history_media_url': 'private'},
      {'private_media_url': 'private'},
      {'variants': null}
    ]) {
      expect(
          KaedeAttachment.fromJson({...original, ...changed}).hasOptimizedVideo,
          isFalse);
    }
  });

  test('attachment media URL includes the composite home reference', () {
    expect(
      attachmentMediaPath(EntityRef.parse('79044282979201024@kaede.chat')),
      '/media/kaede.chat/79044282979201024/original',
    );
    expect(
      attachmentMediaPath(
        EntityRef.parse('79044282979201024@kaede.chat'),
        historyMediaUrl: '/api/v1/dms/history/media/token',
      ),
      '/media/kaede.chat/79044282979201024/original',
    );
    const expired =
        '/api/v1/dms/43@home.example/history-media/50@kaede.chat/79044282979201024@kaede.chat/original?expires=1&token=abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNO';
    final playback = expired.replaceFirst('/original?', '/h264?');
    expect(
      attachmentMediaPath(
        EntityRef.parse('79044282979201024@kaede.chat'),
        optimizedVideo: true,
        historyMediaUrl: playback,
      ),
      playback,
    );
    expect(
      dmHistoryAttachmentMediaPath(
        EntityRef.parse('79044282979201024@kaede.chat'),
        'h264',
        expired,
      ),
      isNull,
    );
    expect(
      attachmentMediaPath(
        EntityRef.parse('79044282979201024@kaede.chat'),
        historyMediaUrl: expired,
      ),
      expired,
    );
    expect(
      dmHistoryAttachmentMediaPath(
        EntityRef.parse('79044282979201024@kaede.chat'),
        'original',
        expired,
      ),
      expired,
    );
    expect(
      dmHistoryAttachmentMediaPath(
        EntityRef.parse('79044282979201025@kaede.chat'),
        'original',
        expired,
      ),
      isNull,
    );
    expect(
      dmHistoryAttachmentMediaPath(
        EntityRef.parse('79044282979201024@kaede.chat'),
        'thumbnail_512',
        expired,
      ),
      isNull,
    );
    expect(
      dmHistoryAttachmentMediaPath(
        EntityRef.parse('79044282979201024@kaede.chat'),
        'original',
        '$expired&next=/api/v1/users/@me',
      ),
      isNull,
    );
    expect(
      attachmentMediaPath(
        EntityRef.parse('79044282979201024@kaede.chat'),
        historyMediaUrl: '//evil.example/media',
      ),
      '/media/kaede.chat/79044282979201024/original',
    );
  });

  test('attachment status URL uses only the upload snowflake', () {
    expect(
      attachmentStatusPath(
        EntityRef.parse('79044282979201024@remote.example'),
      ),
      '/api/v1/attachments/79044282979201024',
    );
    expect(
      canPollAttachmentStatus(
        attachment: EntityRef.parse('79044282979201024@remote.example'),
        messageAuthor: EntityRef.parse('5@home.example'),
        currentUser: EntityRef.parse('5@home.example'),
      ),
      isFalse,
    );
    expect(
      canPollAttachmentStatus(
        attachment: EntityRef.parse('79044282979201024@home.example'),
        messageAuthor: EntityRef.parse('5@home.example'),
        currentUser: EntityRef.parse('5@home.example'),
      ),
      isTrue,
    );
  });

  group('message composition', () {
    test('sends attachment ticket snowflakes without composite domains', () {
      expect(
        messageAttachmentIds(<EntityRef>[
          EntityRef.parse('42@home.example'),
          EntityRef.parse('73@remote.example'),
        ]),
        <String>['42', '73'],
      );
    });

    test('extracts unique composite mentions', () {
      expect(
        mentionReferences(
          'hello <@42@home.example> and <@73@remote.example> '
          '<@42@home.example>',
        ),
        <EntityRef>[
          EntityRef.parse('42@home.example'),
          EntityRef.parse('73@remote.example'),
        ],
      );
    });

    test('recognizes cacheable direct media previews', () {
      expect(
        previewMediaUrl('look https://static.example/cat.webp'),
        Uri.parse('https://static.example/cat.webp'),
      );
      expect(previewMediaUrl('https://example.test/page'), isNull);
    });

    test('application invitations bypass website previews', () {
      const invite =
          'https://kaede.chat/applications/91287871893315584@kaede.chat/install/install';
      expect(automaticMessageLinkPreview(invite, encrypted: false), isNull);
      expect(
        automaticMessageLinkPreview('$invite https://example.test/page',
            encrypted: false),
        'https://example.test/page',
      );
    });

    test('never derives network previews from decrypted message content', () {
      const media = 'look https://static.example/cat.webp';
      const link = 'read https://example.test/page';

      expect(
        automaticMessageMediaPreview(media, encrypted: false),
        Uri.parse('https://static.example/cat.webp'),
      );
      expect(
        automaticMessageLinkPreview(link, encrypted: false),
        'https://example.test/page',
      );
      expect(automaticMessageMediaPreview(media, encrypted: true), isNull);
      expect(automaticMessageLinkPreview(link, encrypted: true), isNull);
      expect(
        automaticMessageLinkPreview(
          'https://open.spotify.com/track/11dFghVXANMlKmJXsNCbNl',
          encrypted: true,
        ),
        isNull,
      );
    });
  });

  for (final size in [const Size(320, 568), const Size(1200, 900)]) {
    testWidgets('active shared screens are reachable above the roster at $size',
        (tester) async {
      await tester.binding.setSurfaceSize(size);
      addTearDown(() => tester.binding.setSurfaceSize(null));
      final participants = List.generate(24, (i) {
        final participant = _CallParticipant();
        when(() => participant.name).thenReturn('Person $i');
        when(() => participant.videoTrackPublications).thenReturn([]);
        return participant;
      });
      final publications = [_ScreenPublication(), _ScreenPublication()];
      for (final publication in publications) {
        when(() => publication.source).thenReturn(TrackSource.screenShareVideo);
        when(() => publication.muted).thenReturn(false);
      }
      var watched = <Participant>[];
      Future<void> showRoom() async {
        await tester.pumpWidget(MaterialApp(
          home: Scaffold(
            body: VoiceRoomMedia(
              participants: participants,
              onWatchedScreensChanged: (visible) => watched = visible,
              tileBuilder: (participant, source) => Center(
                child: Text(source == TrackSource.camera
                    ? participant.name
                    : '${participant.name} is sharing'),
              ),
            ),
          ),
        ));
        await tester.pumpAndSettle();
      }

      await showRoom();
      expect(find.byType(TabBar), findsNothing);
      await tester.drag(find.byType(GridView), const Offset(0, -480));
      await tester.pumpAndSettle();

      // Both codec variants are announced before a video track arrives.
      when(() => participants.last.videoTrackPublications)
          .thenReturn(publications);
      await showRoom();
      expect(find.text('1 shared screen').hitTestable(), findsOneWidget);
      expect(find.text('Person 23 is sharing').hitTestable(), findsOneWidget);
      expect(watched, [participants.last]);
      await tester.tap(find.text('People'));
      await tester.pumpAndSettle();
      expect(watched, isEmpty);
      await tester.drag(
          find.byType(GridView).hitTestable(), const Offset(0, -480));
      await tester.pumpAndSettle();

      when(() => participants.first.videoTrackPublications)
          .thenReturn([publications.first]);
      await showRoom();
      expect(watched, isEmpty);
      await tester.tap(find.text('2 shared screens'));
      await tester.pumpAndSettle();
      expect(find.text('Person 0 is sharing').hitTestable(), findsOneWidget);
      expect(find.text('Person 23 is sharing').hitTestable(), findsOneWidget);
      expect(watched, [participants.first, participants.last]);

      for (final participant in participants) {
        when(() => participant.videoTrackPublications).thenReturn(publications);
      }
      await showRoom();
      expect(watched.first, participants.first);
      expect(watched, isNot(contains(participants.last)));
      await tester.drag(
          find.byKey(const PageStorageKey(TrackSource.screenShareVideo)),
          const Offset(0, -480));
      await tester.pumpAndSettle();
      expect(watched, isNotEmpty);
      expect(watched, isNot(contains(participants.first)));

      for (final publication in publications) {
        when(() => publication.muted).thenReturn(true);
      }
      await showRoom();
      expect(watched, isEmpty);
      expect(find.byType(TabBar), findsNothing);
      expect(find.byType(GridView), findsOneWidget);
      expect(tester.takeException(), isNull);
    });
  }

  testWidgets('voice media fits two cards without scrolling and hints on 3+',
      (tester) async {
    await tester.binding.setSurfaceSize(const Size(360, 640));
    addTearDown(() => tester.binding.setSurfaceSize(null));

    List<_CallParticipant> makeParticipants(int count) => List.generate(
          count,
          (i) {
            final participant = _CallParticipant();
            when(() => participant.name).thenReturn('Person $i');
            when(() => participant.videoTrackPublications).thenReturn([]);
            return participant;
          },
        );

    Future<void> showParticipants(List<Participant> participants) async {
      await tester.pumpWidget(MaterialApp(
        home: Scaffold(
          body: VoiceRoomMedia(
            participants: participants,
            singleHero: true,
            tileBuilder: (participant, _) => Center(
              child: Text(participant.name),
            ),
          ),
        ),
      ));
      await tester.pumpAndSettle();
    }

    await showParticipants(makeParticipants(2));
    expect(find.byType(GridView), findsNothing);
    expect(find.text('Person 0').hitTestable(), findsOneWidget);
    expect(find.text('Person 1').hitTestable(), findsOneWidget);
    expect(find.byKey(const ValueKey('voice-scroll-more-indicator')),
        findsNothing);
    expect(
      tester.getRect(find.text('Person 1')).bottom,
      lessThanOrEqualTo(640),
    );

    await showParticipants(makeParticipants(8));
    expect(find.byType(GridView), findsOneWidget);
    final indicator = find.byKey(const ValueKey('voice-scroll-more-indicator'));
    expect(indicator, findsOneWidget);
    final opacityBefore = tester.widget<AnimatedOpacity>(
      find.ancestor(of: indicator, matching: find.byType(AnimatedOpacity)),
    );
    expect(opacityBefore.opacity, 1);

    await tester.drag(find.byType(GridView), const Offset(0, -1000));
    await tester.pumpAndSettle();
    final opacityAfter = tester.widget<AnimatedOpacity>(
      find.ancestor(of: indicator, matching: find.byType(AnimatedOpacity)),
    );
    expect(opacityAfter.opacity, 0);
    expect(tester.takeException(), isNull);
  });

  test('voice roster refreshes follow the room and its home server', () {
    final guild = EntityRef.parse('10@chat.example');
    final channel = EntityRef.parse('14@chat.example');
    bool refreshes(Map<String, Object?> change) => voiceRosterNeedsRefresh(
          GatewayEvent('VOICE_STATE_UPDATE', change, 1),
          guild: guild,
          channel: channel,
        );
    expect(refreshes({'room': 'g.10.14', 'channel_domain': 'chat.example'}),
        isTrue);
    expect(refreshes({'room': 'g.10.14', 'channel_domain': 'other.example'}),
        isFalse);
    expect(refreshes({'room': 'g.10.15'}), isFalse);
    expect(refreshes({'room': 'g.10.14', 'self_mute': true}), isTrue);
    expect(refreshes({'room': 'd.10.14'}), isFalse);
  });

  testWidgets('a voice channel shows its occupants before joining',
      (tester) async {
    final guild = EntityRef.parse('10@chat.example');
    final channel = KaedeChannel(
      ref: EntityRef.parse('14@chat.example'),
      guildRef: guild,
      type: ChannelType.voice,
      position: 0,
      permissions: BigInt.from(Permission.viewChannel),
    );
    final remote = KaedeUser(
      ref: EntityRef.parse('42@remote.example'),
      username: 'remote',
      handle: 'remote@remote.example',
    );
    final occupants = [
      {
        'channel_id': '14',
        'user_id': '42',
        'user_domain': 'remote.example',
        'user': remote.toJson(),
        'nickname': 'Cookie',
        'self_mute': true,
      },
    ];
    final dio = Dio()
      ..interceptors.add(InterceptorsWrapper(onRequest: (request, handler) {
        expectSync(
            request.path, '/api/v1/channels/14@chat.example/voice/occupancy');
        expectSync(request.queryParameters['include_members'], true);
        handler.resolve(Response(
          requestOptions: request,
          statusCode: 200,
          data: {'participants': occupants},
        ));
      }));
    final container = ProviderContainer(overrides: [
      apiClientProvider.overrideWithValue(
          KaedeApiClient(vault: const SessionVault(), httpClient: dio)),
    ]);
    addTearDown(container.dispose);
    addTearDown(() => tester.binding.setSurfaceSize(null));
    for (final size in [const Size(320, 568), const Size(1200, 900)]) {
      await tester.binding.setSurfaceSize(size);
      await tester.pumpWidget(UncontrolledProviderScope(
        container: container,
        child: MaterialApp(
          home: Scaffold(
            body: ChannelVoiceRoster(
                channel: channel, state: const MobileState()),
          ),
        ),
      ));
      await tester.pumpAndSettle();
      expect(find.text('Cookie').hitTestable(), findsOneWidget);
      expect(find.byIcon(Icons.mic_off_rounded), findsOneWidget);
      expect(tester.takeException(), isNull);
    }
    occupants.clear();
    final refreshed = container.refresh(
      channelVoiceRosterProvider((guild: guild, channel: channel.ref)).future,
    );
    await tester.pumpAndSettle();
    expect(await refreshed, isEmpty);
    expect(find.text('Cookie'), findsNothing);
    expect(find.byIcon(Icons.mic_off_rounded), findsNothing);
  });

  group('voice participant labels', () {
    test('prefers the LiveKit display name over an opaque identity', () {
      expect(
        voiceParticipantLabel(
          liveName: 'Turtle',
          identity: '79044282979201024@kaede.chat',
          knownName: 'Cached Turtle',
        ),
        'Turtle',
      );
    });

    test('uses a cached profile before falling back to the snowflake', () {
      expect(
        voiceParticipantLabel(
          liveName: '',
          identity: '79044282979201024@kaede.chat',
          knownName: 'Turtle',
        ),
        'Turtle',
      );
    });
  });

  group('soundboard media capabilities', () {
    test('accepts an exact signed external S3 origin', () {
      expect(
        validSoundboardMediaCapability(
          download: Uri.parse(
            'https://kaede-sounds.s3.example.com/object?signature=opaque',
          ),
          authorityDomain: 'Guild.Example',
          mediaOrigin: 'https://kaede-sounds.s3.example.com',
        ),
        isTrue,
      );
    });

    test('rejects origin substitution, credentials, and fragments', () {
      for (final value in <String>[
        'https://attacker.example/object',
        'https://user@kaede-sounds.s3.example.com/object',
        'https://kaede-sounds.s3.example.com/object#replacement',
      ]) {
        expect(
          validSoundboardMediaCapability(
            download: Uri.parse(value),
            authorityDomain: 'guild.example',
            mediaOrigin: 'https://kaede-sounds.s3.example.com',
          ),
          isFalse,
          reason: value,
        );
      }
    });
  });

  test('generated protocol includes security-sensitive events and high bits',
      () {
    expect(protocolVersion, 1);
    expect(eventNames, contains('CHANNEL_ACCESS_REVOKED'));
    expect(eventNames, contains('VOICE_STATE_UPDATE'));
    expect(Permission.moderateMembers, 1 << 40);
    expect(Permission.banInstances, 1 << 41);
  });

  group('notification destinations', () {
    test('accepts only the current content-free FCM wake payload', () {
      final wake = OpaquePushWake.parse(<String, dynamic>{
        'sync_version': '1',
        'event_token': 'a' * 43,
      });

      expect(wake?.eventToken, 'a' * 43);
      for (final payload in <Map<String, dynamic>>[
        <String, dynamic>{},
        <String, dynamic>{
          'sync_version': '1',
          'event_token': 'short',
        },
        <String, dynamic>{
          'sync_version': '2',
          'event_token': 'a' * 43,
        },
        <String, dynamic>{
          'sync_version': '1',
          'event_token': 'a' * 43,
          'channel_ref': '42@chat.example',
        },
        <String, dynamic>{
          'kind': 'direct_message',
          'channel_ref': '42@chat.example',
          'message_ref': '73@remote.example',
        },
      ]) {
        expect(OpaquePushWake.parse(payload), isNull, reason: '$payload');
      }
    });

    test('accepts only an exact content-free relay wake payload', () {
      final wake = OpaquePushWake.parse(<String, dynamic>{
        'sync_version': '2',
        'route_id': 'r' * 43,
        'event_token': 'e' * 43,
        'delivery_id': 'd' * 43,
        'expires_at': '2000000000',
        'wake_mac': 'm' * 43,
      });

      expect(wake?.version, 2);
      expect(wake?.routeId, 'r' * 43);
      expect(wake?.deliveryId, 'd' * 43);
      expect(wake?.wakeMac, 'm' * 43);
      for (final extra in ['message_ref', 'sender_ref', 'sender_avatar_hash']) {
        expect(
          OpaquePushWake.parse(<String, dynamic>{
            'sync_version': '2',
            'route_id': 'r' * 43,
            'event_token': 'e' * 43,
            'delivery_id': 'd' * 43,
            'expires_at': '2000000000',
            'wake_mac': 'm' * 43,
            extra:
                extra == 'sender_avatar_hash' ? 'a' * 64 : '42@private.example',
          }),
          isNull,
        );
      }
    });

    test('requires the configured transport and device MAC before redemption',
        () async {
      final legacy = OpaquePushWake.parse(<String, dynamic>{
        'sync_version': '1',
        'event_token': 'e' * 43,
      })!;
      expect(
        await authenticatePushWake(
          legacy,
          null,
          configuredTransport: 'relay',
        ),
        isFalse,
      );
      expect(
        await authenticatePushWake(
          legacy,
          null,
          configuredTransport: 'direct_fcm',
        ),
        isTrue,
      );

      final secretBytes = List<int>.generate(32, (index) => index);
      final secret = base64UrlEncode(secretBytes).replaceAll('=', '');
      const expiresAt = 2000000000;
      final canonical = utf8.encode(
        '2\n${'r' * 43}\n${'e' * 43}\n${'d' * 43}\n$expiresAt',
      );
      final calculated = await Hmac.sha256().calculateMac(
        canonical,
        secretKey: SecretKey(secretBytes),
      );
      final mac = base64UrlEncode(calculated.bytes).replaceAll('=', '');
      final relayWake = OpaquePushWake.parse(<String, dynamic>{
        'sync_version': '2',
        'route_id': 'r' * 43,
        'event_token': 'e' * 43,
        'delivery_id': 'd' * 43,
        'expires_at': '$expiresAt',
        'wake_mac': mac,
      })!;
      final state = RelayPushState(
        home: Domain('home.example'),
        relayUrl: Uri.parse('https://push.example'),
        relayOrigin: Domain('example'),
        subscriptionId: 'kps_${'s' * 40}',
        routeId: 'r' * 43,
        wakeSecret: secret,
        managementSecret: 'm' * 43,
      );
      expect(
          await authenticatePushWake(legacy, state,
              configuredTransport: 'direct_fcm',
              nowEpochSeconds: expiresAt - 60),
          isFalse);
      final wrongMac = OpaquePushWake(
        version: relayWake.version,
        eventToken: relayWake.eventToken,
        routeId: relayWake.routeId,
        deliveryId: relayWake.deliveryId,
        expiresAt: relayWake.expiresAt,
        wakeMac: 'x' * 43,
      );
      final wrongSecret = RelayPushState.fromJson(<String, Object?>{
        ...state.toJson(),
        'wake_secret':
            base64UrlEncode(List<int>.filled(32, 255)).replaceAll('=', ''),
      });
      final wrongRoute = RelayPushState.fromJson(<String, Object?>{
        ...state.toJson(),
        'route_id': 'z' * 43,
      });
      for (final candidate in [
        (wrongMac, state, 'relay'),
        (relayWake, wrongSecret, 'relay'),
        (relayWake, wrongRoute, 'relay'),
      ]) {
        expect(
            await authenticatePushWake(candidate.$1, candidate.$2,
                configuredTransport: candidate.$3,
                nowEpochSeconds: expiresAt - 60),
            isFalse);
      }
      expect(
        await authenticatePushWake(
          relayWake,
          state,
          configuredTransport: 'relay',
          nowEpochSeconds: expiresAt - 60,
        ),
        isTrue,
      );
      expect(
        await authenticatePushWake(
          relayWake,
          state,
          configuredTransport: 'relay',
          nowEpochSeconds: expiresAt + 1,
        ),
        isFalse,
      );
    });

    test('notification content parsing', () {
      final envelope = PushNotificationEnvelope.parse(<String, Object?>{
        'kind': 'mention',
        'title': 'Turtle in General',
        'body': 'Hello',
        'channel_ref': '42@chat.example',
        'message_ref': '73@remote.example',
        'sender_name': 'Turtle',
        'sender_ref': '9@remote.example',
        'sender_avatar_hash': 'a' * 64,
        'sent_at': '2026-08-11T11:42:00Z',
      });

      expect(envelope?.kind, NotificationKind.mention);
      expect(
          envelope?.isVisibleConversation(
              active: true, channel: EntityRef.parse('42@chat.example')),
          isTrue);
      expect(envelope?.destination?.channel?.wire, '42@chat.example');
      expect(envelope?.destination?.message?.wire, '73@remote.example');
      expect(envelope?.senderName, 'Turtle');
      expect(envelope?.senderRef?.wire, '9@remote.example');
      expect(
        envelope?.senderAvatarUri.toString(),
        'https://remote.example/media/assets/${'a' * 64}/thumbnail_128?v=2',
      );
      expect(envelope?.sentAt, DateTime.utc(2026, 8, 11, 11, 42));
      expect(
        PushNotificationEnvelope.parse(<String, Object?>{
          'kind': 'mention',
          'title': 'Turtle in General',
          'body': 'Hello',
          'channel_ref': '42@chat.example',
        }),
        isNull,
      );
      expect(
        PushNotificationEnvelope.parse(<String, Object?>{
          'kind': 'mention',
          'title': 'Turtle in General',
          'body': 'Hello',
          'channel_ref': '42@chat.example',
          'message_ref': '73@remote.example',
          'sender_name': 'Turtle',
          'sender_ref': 'invalid',
          'sender_avatar_hash': '../avatar.png',
        }),
        isNull,
      );
    });

    test('incoming friend requests alert on Home and open Friends when tapped',
        () {
      final notification = PushNotificationEnvelope.parse({
        'kind': 'relationship',
        'title': 'New friend request',
        'body': 'Someone sent you a friend request.',
        'event_ref': 'relationship:9@remote.example:pending_in',
      })!;
      expect(notification.kind, NotificationKind.relationship);
      expect(notification.isVisibleConversation(active: true), isFalse);
      final destination =
          PushDestination.parse(notification.destination!.encode());
      expect(destination, isNotNull);
      expect(destination!.channel, isNull);
      expect(destination.encode(), const PushDestination.friends().encode());
    });

    test('notification IDs are deterministic and platform-safe', () {
      expect(stableNotificationId('73@remote.example'), 1372435255);
      expect(stableNotificationId('73@remote.example'),
          stableNotificationId('73@remote.example'));
      expect(stableNotificationId('74@remote.example'),
          isNot(stableNotificationId('73@remote.example')));
      expect(
        stableNotificationId('73@remote.example'),
        inInclusiveRange(0, 0x7fffffff),
      );
    });

    test('round trips a composite channel and message identity', () {
      final destination = PushDestination(
        channel: EntityRef.parse('42@chat.example'),
        message: EntityRef.parse('73@remote.example'),
      );

      expect(PushDestination.parse(destination.encode())?.channel,
          destination.channel);
      expect(PushDestination.parse(destination.encode())?.message,
          destination.message);
      expect(
        PushDestination.parse(<String, String>{
          'channel_ref': destination.channel!.wire,
          'message_ref': destination.message!.wire,
        })?.message,
        destination.message,
      );
      expect(
        PushDestination.fromUri(destination.toUri())?.channel,
        destination.channel,
      );
      expect(
        PushDestination.parse(destination.toUri().toString())?.message,
        destination.message,
      );
    });

    test('call notification payload maps lock-screen actions', () {
      final payload = PushCallPayload(
        call: EntityRef.parse('88@home.example'),
        channel: EntityRef.parse('42@home.example'),
        callerName: 'Turtle',
      );
      final decoded = PushCallPayload.parse(payload.encode());

      expect(decoded?.call, payload.call);
      expect(decoded?.channel, payload.channel);
      expect(decoded?.callerName, 'Turtle');
      expect(decoded?.eventFor(null).action, SystemCallAction.incoming);
      expect(
        decoded?.eventFor('kaede_answer_call').action,
        SystemCallAction.answer,
      );
      expect(
        decoded?.eventFor('kaede_decline_call').action,
        SystemCallAction.decline,
      );
    });

    test('call payload accepts queued legacy refs and rejects partial data',
        () {
      expect(
        PushCallPayload.parse(<String, String>{
          'call_ref': 'call:88@home.example',
          'channel_ref': '42@home.example',
          'caller_name': 'Turtle',
        })?.call.wire,
        '88@home.example',
      );
      expect(
        PushCallPayload.parse(<String, String>{
          'call_ref': '88@home.example',
          'channel_ref': '42@home.example',
        }),
        isNull,
      );
    });

    test('rejects malformed, local-only, and partial destinations', () {
      for (final value in <Object?>[
        null,
        '',
        '{}',
        '{not-json}',
        '42',
        <String, String>{'message_ref': '73@remote.example'},
        <String, String>{
          'channel_ref': '42@chat.example',
          'message_ref': 'bad',
        },
        Uri.parse('https://example.test/open?channel_ref=42@chat.example'),
        Uri.parse('kaede://other/open?channel_ref=42@chat.example'),
      ]) {
        expect(PushDestination.parse(value), isNull, reason: '$value');
      }
    });
  });

  group('read badges', () {
    test('acknowledges only when the selected conversation pane is visible',
        () {
      final selected = EntityRef.parse('42@chat.example');
      expect(
          shouldAcknowledgeVisibleChannel(
              appActive: false,
              conversationPaneVisible: true,
              selectedChannel: selected,
              channel: selected),
          isFalse);

      expect(
        shouldAcknowledgeVisibleChannel(
          appActive: true,
          conversationPaneVisible: false,
          selectedChannel: selected,
          channel: selected,
        ),
        isFalse,
      );
      expect(
        shouldAcknowledgeVisibleChannel(
          appActive: true,
          conversationPaneVisible: true,
          selectedChannel: selected,
          channel: selected,
        ),
        isTrue,
      );
      expect(
        shouldAcknowledgeVisibleChannel(
          appActive: true,
          conversationPaneVisible: true,
          selectedChannel: selected,
          channel: EntityRef.parse('43@chat.example'),
        ),
        isFalse,
      );
    });

    test('decodes unread booleans and mention counters', () {
      final channel = EntityRef.parse('42@chat.example');
      final badges = decodeReadBadgeSnapshot(<Map<String, Object?>>[
        <String, Object?>{
          'channel_id': channel.id.value,
          'channel_domain': channel.domain.value,
          'unread': true,
          'mention_count': 3,
        },
      ]);

      expect(badges.unread[channel], 1);
      expect(badges.mentions[channel], 3);
    });

    test('keeps equal snowflakes from different instances separate', () {
      final first = EntityRef.parse('42@one.example');
      final second = EntityRef.parse('42@two.example');
      final badges = decodeReadBadgeSnapshot(<Map<String, Object?>>[
        <String, Object?>{
          'channel_id': first.id.value,
          'channel_domain': first.domain.value,
          'unread_count': 2,
          'mention_count': 0,
        },
        <String, Object?>{
          'channel_id': second.id.value,
          'channel_domain': second.domain.value,
          'unread': false,
          'mention_count': 4,
        },
      ]);

      expect(badges.unread[first], 2);
      expect(badges.unread.containsKey(second), isFalse);
      expect(badges.mentions[second], 4);
    });

    test(
        'successful acknowledgement recovery replaces only its channel with the authoritative badge',
        () {
      final acknowledged = EntityRef.parse('42@chat.example');
      final newer = EntityRef.parse('43@chat.example');
      final cleared = reconcileAuthoritativeChannelBadge(
        currentUnread: <EntityRef, int>{acknowledged: 1, newer: 2},
        currentMentions: <EntityRef, int>{acknowledged: 1, newer: 1},
        authoritative: const ReadBadgeSnapshot(
          unread: <EntityRef, int>{},
          mentions: <EntityRef, int>{},
        ),
        channel: acknowledged,
      );

      expect(cleared.unread.containsKey(acknowledged), isFalse);
      expect(cleared.mentions.containsKey(acknowledged), isFalse);
      expect(cleared.unread[newer], 2);
      expect(cleared.mentions[newer], 1);

      final newerServerMessage = reconcileAuthoritativeChannelBadge(
        currentUnread: cleared.unread,
        currentMentions: cleared.mentions,
        authoritative: ReadBadgeSnapshot(
          unread: <EntityRef, int>{acknowledged: 1},
          mentions: const <EntityRef, int>{},
        ),
        channel: acknowledged,
      );
      expect(newerServerMessage.unread[acknowledged], 1);
      expect(newerServerMessage.unread[newer], 2);
    });

    test('keeps composite guild notification preferences distinct', () {
      final levels = decodeGuildNotificationLevels(<Map<String, Object?>>[
        <String, Object?>{
          'guild_id': '42',
          'guild_domain': 'one.example',
          'level': 'all',
        },
        <String, Object?>{
          'guild_id': '42',
          'guild_domain': 'two.example',
          'level': 'none',
        },
      ]);

      expect(levels['42@one.example'], 'all');
      expect(levels['42@two.example'], 'none');
    });

    test('health and degraded warnings clear independently on recovery', () {
      const initial = MobileState(
        phase: SessionPhase.ready,
        gatewayHealth: GatewayHealth(
          GatewayConnectionPhase.reconnecting,
          message: 'Retrying realtime updates…',
        ),
        degradedWarnings: <DegradedFeature, String>{
          DegradedFeature.readStates: 'Unread markers are incomplete.',
        },
        gatewayProtocolWarning: 'Invalid realtime data.',
        pushWarning: 'Notifications need attention.',
      );
      final protocolCleared =
          initial.copyWith(clearGatewayProtocolWarning: true);
      expect(protocolCleared.gatewayProtocolWarning, isNull);
      expect(protocolCleared.pushWarning, initial.pushWarning);
      expect(protocolCleared.degradedWarnings, initial.degradedWarnings);
      final pushCleared = initial.copyWith(clearPushWarning: true);
      expect(pushCleared.pushWarning, isNull);
      expect(
          pushCleared.gatewayProtocolWarning, initial.gatewayProtocolWarning);
      final healthRecovered = initial.copyWith(
          gatewayHealth: const GatewayHealth(GatewayConnectionPhase.connected));
      expect(healthRecovered.gatewayHealth.isConnected, isTrue);
      expect(healthRecovered.degradedWarnings, initial.degradedWarnings);
      final degradedCleared = initial.copyWith(degradedWarnings: const {});
      expect(degradedCleared.degradedWarnings, isEmpty);
      expect(degradedCleared.gatewayHealth.phase, initial.gatewayHealth.phase);
      final recovered = initial.copyWith(
        gatewayHealth: const GatewayHealth(GatewayConnectionPhase.connected),
        degradedWarnings: const <DegradedFeature, String>{},
        clearGatewayProtocolWarning: true,
        clearPushWarning: true,
      );

      expect(recovered.gatewayHealth.isConnected, isTrue);
      expect(recovered.degradedWarnings, isEmpty);
      expect(recovered.gatewayProtocolWarning, isNull);
      expect(recovered.pushWarning, isNull);
    });

    test('push relay migration requires the same enabled installation', () {
      final devices = <Map<String, Object?>>[
        <String, Object?>{'id': 'old-device', 'enabled': true},
        <String, Object?>{'id': 'this-device', 'enabled': false},
      ];

      expect(hasRegisteredPushInstallation(devices, 'this-device'), isFalse);
      expect(hasRegisteredPushInstallation(devices, 'old-device'), isTrue);
      expect(hasRegisteredPushInstallation(devices, 'unknown-device'), isFalse);
    });
  });

  group('local message notification policy', () {
    LocalMessageNotificationDecision decide({
      bool own = false,
      bool dnd = false,
      bool visible = false,
      bool dm = false,
      bool mentioned = false,
      bool dmEnabled = true,
      bool mentionsEnabled = true,
      String guildLevel = 'mentions',
      bool guildMuted = false,
      bool guildMobilePushEnabled = true,
      int messageFlags = 0,
    }) =>
        decideLocalMessageNotification(
          authoredByCurrentUser: own,
          doNotDisturb: dnd,
          conversationIsVisible: visible,
          isDirectMessage: dm,
          mentionsCurrentUser: mentioned,
          directMessagesEnabled: dmEnabled,
          mentionsEnabled: mentionsEnabled,
          guildNotificationLevel: guildLevel,
          guildMuted: guildMuted,
          guildMobilePushEnabled: guildMobilePushEnabled,
          messageFlags: messageFlags,
        );

    test('suppresses own, visible, and do-not-disturb messages', () {
      expect(
          decide(own: true, dm: true), LocalMessageNotificationDecision.none);
      expect(decide(visible: true, dm: true),
          LocalMessageNotificationDecision.none);
      expect(
          decide(dnd: true, dm: true), LocalMessageNotificationDecision.none);
    });

    test('honors direct-message and mention category switches', () {
      expect(decide(dm: true), LocalMessageNotificationDecision.directMessage);
      expect(decide(dm: true, dmEnabled: false),
          LocalMessageNotificationDecision.none);
      expect(decide(dm: true, dmEnabled: false, mentioned: true),
          LocalMessageNotificationDecision.none);
      expect(decide(mentioned: true), LocalMessageNotificationDecision.mention);
      expect(decide(mentioned: true, mentionsEnabled: false),
          LocalMessageNotificationDecision.none);
    });

    test('notifies ordinary guild messages only for all messages', () {
      expect(decide(guildLevel: 'all'),
          LocalMessageNotificationDecision.guildMessage);
      expect(decide(guildLevel: 'mentions'),
          LocalMessageNotificationDecision.none);
      expect(decide(guildLevel: 'none'), LocalMessageNotificationDecision.none);
    });

    test('enforces guild mute, mobile push, level none, and silent flag', () {
      expect(
        decide(mentioned: true, guildLevel: 'none'),
        LocalMessageNotificationDecision.none,
      );
      expect(
        decide(mentioned: true, guildMuted: true),
        LocalMessageNotificationDecision.none,
      );
      expect(
        decide(guildLevel: 'all', guildMuted: true),
        LocalMessageNotificationDecision.none,
      );
      expect(
        decide(mentioned: true, guildMobilePushEnabled: false),
        LocalMessageNotificationDecision.none,
      );
      expect(
        decide(guildLevel: 'all', guildMobilePushEnabled: false),
        LocalMessageNotificationDecision.none,
      );
      expect(
        decide(dm: true, guildMuted: true, guildMobilePushEnabled: false),
        LocalMessageNotificationDecision.directMessage,
      );
      expect(
        decide(dm: true, messageFlags: messageFlagSuppressNotifications),
        LocalMessageNotificationDecision.none,
      );
      expect(
        decide(mentioned: true, messageFlags: messageFlagSuppressNotifications),
        LocalMessageNotificationDecision.none,
      );
    });

    test('classifies direct, role, and mass mentions with guild suppressions',
        () {
      final self = EntityRef.parse('10@chat.example');
      final other = EntityRef.parse('20@chat.example');
      final channel = EntityRef.parse('100@chat.example');
      final roleRef = EntityRef.parse('5@chat.example');
      final guildRef = EntityRef.parse('1@chat.example');

      KaedeMessage buildMessage({
        EntityRef? author,
        String? content,
        List<EntityRef>? mentionUsers,
        List<EntityRef>? directMentionUsers,
        List<EntityRef> mentionRoles = const <EntityRef>[],
        bool mentionEveryone = false,
      }) =>
          KaedeMessage(
            ref: EntityRef.parse('900@chat.example'),
            channelRef: channel,
            authorRef: author ?? other,
            content: content,
            createdAt: DateTime.utc(2026),
            mentionUserRefs: mentionUsers ?? <EntityRef>[self],
            directMentionUserRefs: directMentionUsers,
            mentionRoleRefs: mentionRoles,
            mentionEveryone: mentionEveryone,
          );

      final suppressBoth = GuildNotificationSettings(
        guildId: guildRef.id.value,
        guildDomain: guildRef.domain.value,
        suppressEveryone: true,
        suppressRoles: true,
      );
      final suppressEveryoneOnly = suppressBoth.copyWith(suppressRoles: false);
      final suppressRolesOnly = suppressBoth.copyWith(suppressEveryone: false);

      expect(
        isEffectiveMention(
          message: buildMessage(author: self, directMentionUsers: [self]),
          currentUser: self,
        ),
        isFalse,
      );
      expect(
        isEffectiveMention(
          message: buildMessage(
            mentionUsers: const <EntityRef>[],
            directMentionUsers: const <EntityRef>[],
          ),
          currentUser: self,
        ),
        isFalse,
      );
      expect(
        isEffectiveMention(
          message: buildMessage(
            directMentionUsers: <EntityRef>[self],
            mentionEveryone: true,
            mentionRoles: <EntityRef>[roleRef],
          ),
          currentUser: self,
          guildSettings: suppressBoth,
        ),
        isTrue,
      );
      expect(
        isEffectiveMention(
          message: buildMessage(
            directMentionUsers: const <EntityRef>[],
            mentionEveryone: true,
          ),
          currentUser: self,
          guildSettings: suppressEveryoneOnly,
        ),
        isFalse,
      );
      expect(
        isEffectiveMention(
          message: buildMessage(
            directMentionUsers: const <EntityRef>[],
            mentionEveryone: true,
          ),
          currentUser: self,
          guildSettings: suppressRolesOnly,
        ),
        isTrue,
      );
      expect(
        isEffectiveMention(
          message: buildMessage(
            directMentionUsers: const <EntityRef>[],
            mentionRoles: <EntityRef>[roleRef],
          ),
          currentUser: self,
          guildSettings: suppressRolesOnly,
        ),
        isFalse,
      );
      expect(
        isEffectiveMention(
          message: buildMessage(
            directMentionUsers: const <EntityRef>[],
            mentionEveryone: true,
            mentionRoles: <EntityRef>[roleRef],
          ),
          currentUser: self,
          guildSettings: suppressEveryoneOnly,
          memberRoleIds: const <String>['5'],
        ),
        isTrue,
      );
      expect(
        isEffectiveMention(
          message: buildMessage(
            content: 'ping <@10@chat.example> @everyone',
            mentionEveryone: true,
          ),
          currentUser: self,
          guildSettings: suppressBoth,
        ),
        isTrue,
      );
    });
  });
}
