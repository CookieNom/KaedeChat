import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:kaede_mobile/src/app/providers.dart';
import 'package:kaede_mobile/src/core/refs.dart';
import 'package:kaede_mobile/src/domain/models.dart';
import 'package:kaede_mobile/src/features/auth/deep_link_screen.dart';
import 'package:kaede_mobile/src/features/chat/link_privacy.dart';
import 'package:kaede_mobile/src/features/shared/action_feedback.dart';
import 'package:kaede_mobile/src/l10n/language_controller.dart';
import 'package:markdown/markdown.dart' as md;

List<String> messageInviteReferences(String visible) {
  final references = <String>{};
  final urls = RegExp(
    r'(?:https?://[^\s<>()]+|(?:[a-z0-9-]+\.)+[a-z0-9-]+/invite/[^\s<>()]+)',
    caseSensitive: false,
  );
  for (final match in urls.allMatches(visible)) {
    final token = match[0]!.replaceFirst(RegExp(r'[.,!?;:]+$'), '');
    try {
      final uri = Uri.parse(token.contains('://') ? token : 'https://$token');
      if (uri.userInfo.isNotEmpty ||
          uri.hasPort ||
          uri.hasQuery ||
          uri.hasFragment) {
        continue;
      }
      final path = RegExp(r'^/invite/([^/]+)/?$').firstMatch(uri.path);
      if (path == null) continue;
      final domain = Domain(uri.host).value;
      if (!domain.contains('.')) continue;
      final parts = Uri.decodeComponent(path[1]!).split('@');
      if (!RegExp(r'^[A-Za-z0-9]{8}$').hasMatch(parts.first) ||
          parts.length > 2 ||
          (parts.length == 2 && Domain(parts.last).value != domain)) {
        continue;
      }
      references.add('${parts.first}@$domain');
      if (references.length == 3) break;
    } on FormatException {
      continue;
    }
  }
  return references.toList();
}

MobileDeepLink? applicationInviteLink(String value) {
  final uri = Uri.tryParse(value);
  if (uri == null ||
      uri.scheme != 'https' ||
      uri.userInfo.isNotEmpty ||
      uri.hasPort ||
      uri.hasQuery ||
      uri.hasFragment ||
      !uri.host.contains('.')) {
    return null;
  }
  final link = MobileDeepLink.parse(uri);
  if (link?.kind != MobileLinkKind.applicationInstall ||
      !link!.application!.domain.value.contains('.') ||
      !RegExp(r'^[a-z0-9][a-z0-9_-]{1,63}$').hasMatch(link.templateSlug!)) {
    return null;
  }
  return link;
}

List<MobileDeepLink> messageApplicationInvites(String visible) {
  final links = <String, MobileDeepLink>{};
  for (final match in RegExp(r'https?://[^\s<>()]+').allMatches(visible)) {
    final link = applicationInviteLink(
      match[0]!.replaceFirst(RegExp(r'[.,!?;:]+$'), ''),
    );
    if (link == null) continue;
    links['${link.application!.wire}/${link.templateSlug}'] = link;
    if (links.length == 3) break;
  }
  return links.values.toList();
}

// Keep bare URLs as text. GFM's autolinker escapes '%' again in qualified references.
final _inviteMarkdown = md.ExtensionSet(
  md.ExtensionSet.gitHubFlavored.blockSyntaxes,
  md.ExtensionSet.gitHubFlavored.inlineSyntaxes
      .where((syntax) => syntax is! md.AutolinkExtensionSyntax)
      .toList(),
);

Iterable<String> _inviteCandidates(Iterable<md.Node> nodes) sync* {
  for (final node in nodes) {
    if (node is md.Text) {
      yield node.text;
    } else if (node is md.Element) {
      if (node.tag == 'a') {
        final href = node.attributes['href'];
        if (href != null &&
            RegExp(r'^https?://', caseSensitive: false).hasMatch(href)) {
          yield href;
        }
      } else if (!const {'img', 'code', 'pre', 'kaede-spoiler'}
          .contains(node.tag)) {
        yield* _inviteCandidates(node.children ?? const []);
      }
    }
  }
}

Iterable<Widget> messageInviteCards(KaedeMessage message,
    {required EntityRef row}) sync* {
  final content = message.content;
  if (content == null ||
      (!content.contains('/invite/') && !content.contains('/install/')) ||
      message.deletedAt != null ||
      message.contentUnavailable ||
      message.safetyState != null ||
      message.safetyLocked ||
      !message.clientContentAvailable) {
    return;
  }
  final encrypted = message.e2ee != null;
  const suppressEmbeds = 1 << 2;
  if (encrypted && message.flags & suppressEmbeds != 0) return;
  final visible = encrypted
      ? _inviteCandidates(md.Document(
          extensionSet: _inviteMarkdown,
          inlineSyntaxes: [MessageSpoilerSyntax()],
          encodeHtml: false,
        ).parse(content.replaceAll(messageSpoilerRegExp, ' ')))
          .join('\n')
      : content.replaceAll(messageSpoilerRegExp, ' ');
  for (final reference in messageInviteReferences(visible)) {
    if (encrypted) {
      yield _EncryptedInviteCard(
        key: ValueKey((row, message.ref, message.editedAt, content, reference)),
        reference: reference,
      );
    } else {
      yield InviteCard(key: ValueKey(reference), reference: reference);
    }
  }
  for (final link in messageApplicationInvites(visible)) {
    yield ApplicationInviteCard(
      key: ValueKey((message.ref, link.application, link.templateSlug)),
      link: link,
      encrypted: encrypted,
    );
  }
}

class ApplicationInviteCard extends StatelessWidget {
  const ApplicationInviteCard(
      {super.key, required this.link, this.encrypted = false});

  final MobileDeepLink link;
  final bool encrypted;

  @override
  Widget build(BuildContext context) {
    final strings = L10n.of(context);
    final domain = link.application!.domain.value;
    return _InvitePrompt(
      title: strings.application_invitation,
      detail:
          encrypted ? strings.application_invite_disclosure(domain) : domain,
      action: strings.ui_view_invitation_1c1c650f,
      onPressed: () => Navigator.of(context).push(
        MaterialPageRoute<void>(
          builder: (_) => ApplicationInstallDeepLinkScreen(link: link),
        ),
      ),
    );
  }
}

class _EncryptedInviteCard extends StatefulWidget {
  const _EncryptedInviteCard({required super.key, required this.reference});

  final String reference;

  @override
  State<_EncryptedInviteCard> createState() => _EncryptedInviteCardState();
}

class _EncryptedInviteCardState extends State<_EncryptedInviteCard> {
  bool _requested = false;

  @override
  Widget build(BuildContext context) {
    if (_requested) return InviteCard(reference: widget.reference);
    final strings = L10n.of(context);
    return _InvitePrompt(
      title: strings.ui_guild_invitation_2a233707,
      detail: strings.guild_invite_disclosure(widget.reference.split('@').last),
      action: strings.invite_load_preview,
      onPressed: () => setState(() => _requested = true),
    );
  }
}

class _InvitePrompt extends StatelessWidget {
  const _InvitePrompt(
      {required this.title,
      required this.detail,
      required this.action,
      required this.onPressed});
  final String title;
  final String detail;
  final String action;
  final FutureOr<void> Function() onPressed;

  @override
  Widget build(BuildContext context) => Card(
        margin: const EdgeInsets.only(top: 8),
        child: Padding(
          padding: const EdgeInsets.all(12),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Text(title, style: Theme.of(context).textTheme.titleMedium),
              Text(detail),
              const SizedBox(height: 8),
              ActionButton(
                onPressed: onPressed,
                child: Text(action),
              ),
            ],
          ),
        ),
      );
}

final inviteCardPreviewProvider = FutureProvider.autoDispose
    .family<Map<String, Object?>, String>((ref, reference) async {
  final preview = await ref.watch(repositoryProvider).previewInvite(reference);
  final guild = preview['guild'];
  if (guild is! Map ||
      guild['name'] is! String ||
      guild['origin_domain'] is! String) {
    throw const FormatException('Invalid invite preview');
  }
  return preview;
});

class InviteCard extends ConsumerWidget {
  const InviteCard({super.key, required this.reference});

  final String reference;

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final provider = inviteCardPreviewProvider(reference);
    return Card(
      margin: const EdgeInsets.only(top: 8),
      child: Padding(
        padding: const EdgeInsets.all(12),
        child: ref.watch(provider).when(
              loading: () => const LinearProgressIndicator(minHeight: 2),
              error: (error, stack) => Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Text(L10n.of(context).ui_invitation_unavailable_9fc21e34),
                  ActionButton(
                    kind: ActionButtonKind.text,
                    onPressed: () => ref.invalidate(provider),
                    child: Text(L10n.of(context).ui_retry_8036af59),
                  ),
                ],
              ),
              data: (preview) {
                final guild = preview['guild']! as Map;
                return Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    Text(L10n.of(context).ui_guild_invitation_2a233707),
                    const SizedBox(height: 8),
                    Text(guild['name'] as String,
                        style: Theme.of(context).textTheme.titleMedium),
                    Text(guild['origin_domain'] as String),
                    if (guild['description'] case final String description
                        when description.isNotEmpty)
                      Text(description,
                          maxLines: 2, overflow: TextOverflow.ellipsis),
                    ActionButton(
                      kind: ActionButtonKind.text,
                      onPressed: () =>
                          Navigator.of(context).push(MaterialPageRoute<void>(
                        builder: (_) => DeepLinkActionScreen(
                          link: MobileDeepLink(
                            kind: MobileLinkKind.invite,
                            instance: Domain(reference.split('@').last),
                            code: reference,
                          ),
                        ),
                      )),
                      child: Text(L10n.of(context).ui_view_invitation_1c1c650f),
                    ),
                  ],
                );
              },
            ),
      ),
    );
  }
}
