import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:kaede_mobile/src/core/refs.dart';
import 'package:kaede_mobile/src/domain/models.dart';
import 'package:kaede_mobile/src/features/chat/invite_card.dart';

KaedeMessage _message(String content,
        {String id = '1', bool encrypted = false}) =>
    KaedeMessage(
      ref: EntityRef.parse('$id@chat.example'),
      channelRef: EntityRef.parse('2@chat.example'),
      authorRef: EntityRef.parse('3@chat.example'),
      createdAt: DateTime.utc(2026),
      content: content,
      e2ee: encrypted ? const {'version': 2} : null,
      e2eeVerified: encrypted,
    );

Iterable<Widget> _cards(KaedeMessage message) =>
    messageInviteCards(message, row: message.ref);

void main() {
  test('invite previews qualify, deduplicate, and limit references', () {
    expect(
      messageInviteReferences(
        'https://kaede.chat/invite/6eaJyk5M '
        'kaede.chat/invite/6eaJyk5M. '
        'https://remote.example/invite/Ab12Cd34%40remote.example',
      ),
      ['6eaJyk5M@kaede.chat', 'Ab12Cd34@remote.example'],
    );
    final references = List.generate(
      100,
      (index) => '${index.toString().padLeft(8, '0')}@kaede.chat',
    );
    final previews = messageInviteReferences(
      references
          .map((ref) => 'https://kaede.chat/invite/${ref.split('@').first}')
          .join(' '),
    );
    expect(previews, isNotEmpty);
    expect(previews.length, lessThan(references.length));
    expect(previews, references.take(previews.length).toList());
  });
  test('spoilers and invalid links never trigger invite previews', () {
    const url = 'https://kaede.chat/invite/6eaJyk5M';
    for (final content in [
      '||$url||',
      '$url?query=1',
      '$url#fragment',
      'https://user@kaede.chat/invite/6eaJyk5M',
      'https://kaede.chat:8443/invite/6eaJyk5M',
      'https://kaede.chat/invite/6eaJyk5M%40other.example',
      'https://kaede.chat/invite/invalid',
    ]) {
      expect(_cards(_message(content)), isEmpty);
    }
  });

  test('application invites use the install flow and respect preview privacy',
      () {
    const url =
        'https://kaede.chat/applications/91287871893315584@kaede.chat/install/install';
    final links = messageApplicationInvites('$url $url.');
    expect(links, hasLength(1));
    expect(links.single.application!.wire, '91287871893315584@kaede.chat');
    expect(links.single.templateSlug, 'install');
    expect(
        applicationInviteLink(
                'https://apps.example/applications/99/install/weather')
            ?.application
            ?.wire,
        '99@apps.example');
    expect(_cards(_message('||$url||')), isEmpty);
    for (final invalid in [
      '$url?query=1',
      '$url#fragment',
      url.replaceFirst('https:', 'http:'),
      url.replaceFirst('kaede.chat/', 'user@kaede.chat/'),
      url.replaceFirst('kaede.chat/', 'kaede.chat:8443/'),
      url.replaceFirst('/install/install', '/install/invalid!slug'),
      url.replaceFirst('@kaede.chat', '@invalid'),
    ]) {
      expect(applicationInviteLink(invalid), isNull);
    }
  });

  test('only visible invitations in verified decrypted text produce cards', () {
    const guild = 'https://guild.example/invite/Ab12Cd34';
    const app =
        'https://chat.example/applications/99%40apps.example/install/weather';
    final message = _message('$guild $app', encrypted: true);
    expect(_cards(message), hasLength(2));
    for (final hidden in [
      message.copyWith(e2eeVerified: false),
      message.copyWith(contentUnavailable: true),
      message.copyWith(deletedAt: DateTime.utc(2026)),
      message.copyWith(safetyState: 'blocked'),
      message.copyWith(safetyLocked: true),
      message.copyWith(flags: 4),
      message.copyWith(content: '||$guild $app||'),
      message.copyWith(content: '`$guild`\n\n```\n$app\n```'),
      message.copyWith(
          content: '![$guild]($app)\n[$app](https://elsewhere.example)'),
    ]) {
      expect(_cards(hidden), isEmpty);
    }
    final namedLink = message.copyWith(content: '[$guild]($app)');
    expect(_cards(namedLink).single, isA<ApplicationInviteCard>());
  });

  testWidgets(
      'loading a guild preview applies only to the selected encrypted card',
      (tester) async {
    const reference = 'Ab12Cd34@guild.example';
    const other = 'Ot12Hd34@guild.example';
    const content = 'https://guild.example/invite/Ab12Cd34\n'
        'https://guild.example/invite/Ot12Hd34\n'
        'https://chat.example/applications/99%40apps.example/install/weather';
    final message = ValueNotifier(_message(content, encrypted: true));
    addTearDown(message.dispose);
    final requests = <String>[];
    await tester.pumpWidget(ProviderScope(
      overrides: [
        for (final ref in [reference, other])
          inviteCardPreviewProvider(ref).overrideWith((_) async {
            requests.add(ref);
            return {
              'guild': {'name': 'Garden', 'origin_domain': 'guild.example'}
            };
          }),
      ],
      child: MaterialApp(
          home: Scaffold(
        body: SingleChildScrollView(
            child: SizedBox(
                width: 300,
                child: ValueListenableBuilder<KaedeMessage>(
                  valueListenable: message,
                  builder: (_, current, __) =>
                      Column(children: _cards(current).toList()),
                ))),
      )),
    ));
    final load = find.text('Load preview');
    expect(load, findsNWidgets(2));
    expect(
        find.textContaining('Your server and guild.example'), findsNWidgets(2));
    expect(find.textContaining('details from apps.example'), findsOneWidget);
    expect(requests, isEmpty);
    await tester.tap(load.first);
    await tester.pumpAndSettle();
    expect(requests, [reference]);
    expect(find.text('Garden'), findsOneWidget);
    expect(load, findsOneWidget);

    message.value = _message(content, id: '4', encrypted: true);
    await tester.pumpAndSettle();
    expect(load, findsNWidgets(2));
    expect(requests, [reference]);
    await tester.tap(load.last);
    await tester.pumpAndSettle();
    expect(requests, [reference, other]);
    message.value = message.value.copyWith(content: 'Edited\n$content');
    await tester.pumpAndSettle();
    expect(load, findsNWidgets(2));
    expect(requests, [reference, other]);
    expect(tester.takeException(), isNull);
  });

  testWidgets('application invite card fits phone and desktop widths',
      (tester) async {
    final link = applicationInviteLink(
        'https://kaede.chat/applications/91287871893315584@kaede.chat/install/install')!;
    for (final width in [260.0, 700.0]) {
      await tester.pumpWidget(MaterialApp(
        home: Scaffold(
          body:
              SizedBox(width: width, child: ApplicationInviteCard(link: link)),
        ),
      ));
      expect(find.text('Application invitation'), findsOneWidget);
      expect(find.text('kaede.chat'), findsOneWidget);
      expect(find.text('Retry'), findsNothing);
      expect(find.text('View invitation'), findsOneWidget);
      expect(tester.takeException(), isNull);
    }
  });

  testWidgets('invite card renders preview and unavailable state on a phone',
      (tester) async {
    const reference = '6eaJyk5M@kaede.chat';
    final provider = inviteCardPreviewProvider(reference);
    Widget app({required bool fail}) => ProviderScope(
          overrides: [
            provider.overrideWith((ref) async {
              if (fail) throw const FormatException('Expired');
              return {
                'guild': {'name': 'Test guild', 'origin_domain': 'kaede.chat'}
              };
            }),
          ],
          child: MaterialApp(
            home: Scaffold(
                body: SizedBox(
                    width: 260,
                    child:
                        _cards(_message('https://kaede.chat/invite/6eaJyk5M'))
                            .single)),
          ),
        );
    await tester.pumpWidget(app(fail: false));
    await tester.pumpAndSettle();
    expect(find.text('Test guild'), findsOneWidget);
    expect(find.text('kaede.chat'), findsOneWidget);
    expect(
        find.textContaining(RegExp(r'view.*invitation', caseSensitive: false)),
        findsOneWidget);
    expect(tester.takeException(), isNull);
    await tester.pumpWidget(const SizedBox());
    await tester.pumpWidget(app(fail: true));
    await tester.pumpAndSettle();
    expect(
        find.textContaining(
            RegExp(r'invitation.*unavailable', caseSensitive: false)),
        findsOneWidget);
    expect(find.text('Retry'), findsOneWidget);
  });
}
