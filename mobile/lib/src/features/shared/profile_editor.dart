import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:kaede_mobile/src/app/mobile_controller.dart';
import 'package:kaede_mobile/src/core/errors.dart';
import 'package:kaede_mobile/src/domain/models.dart';
import 'package:kaede_mobile/src/features/chat/composer_pickers.dart';
import 'package:kaede_mobile/src/features/shared/action_feedback.dart';
import 'package:kaede_mobile/src/l10n/language_controller.dart';
import 'package:kaede_mobile/src/theme/kaede_theme.dart';

enum ProfileField { name, status, bio }

Future<void> editProfileField(
    BuildContext context, KaedeUser user, ProfileField field) async {
  await showDialog<void>(
    context: context,
    barrierDismissible: false,
    builder: (_) => _Editor(user: user, field: field),
  );
}

class _Editor extends ConsumerStatefulWidget {
  const _Editor({required this.user, required this.field});
  final KaedeUser user;
  final ProfileField field;
  @override
  ConsumerState<_Editor> createState() => _EditorState();
}

class _EditorState extends ConsumerState<_Editor> {
  late final TextEditingController text;
  late final String original;
  late final int initialDuration;
  late int duration;
  String emoji = '';
  String? error;
  bool saving = false;
  bool get status => widget.field == ProfileField.status;
  String get value =>
      [emoji, text.text.trim()].where((part) => part.isNotEmpty).join(' ');

  @override
  void initState() {
    super.initState();
    original = (switch (widget.field) {
          ProfileField.name => widget.user.displayName,
          ProfileField.bio => widget.user.bio,
          ProfileField.status => widget.user.activeStatus,
        }) ??
        '';
    final first = original.split(' ').first;
    if (status &&
        first.characters.length == 1 &&
        RegExp(r'[\p{Extended_Pictographic}\p{Regional_Indicator}\u20e3]',
                unicode: true)
            .hasMatch(first)) {
      emoji = first;
    }
    text = TextEditingController(
        text: original.substring(emoji.length).trimLeft());
    initialDuration =
        status && original.isNotEmpty && widget.user.statusExpiresAt != null
            ? -1
            : 0;
    duration = initialDuration;
  }

  @override
  void dispose() {
    text.dispose();
    super.dispose();
  }

  Future<void> pickEmoji() async {
    final choices = defaultComposerEmojiCategories.values
        .expand((items) => items)
        .toSet()
        .toList();
    final selected = await showModalBottomSheet<String>(
        context: context,
        showDragHandle: true,
        useSafeArea: true,
        builder: (context) => SafeArea(
                child: GridView.builder(
              padding: const EdgeInsets.all(12),
              gridDelegate: const SliverGridDelegateWithMaxCrossAxisExtent(
                  maxCrossAxisExtent: 58),
              itemCount: choices.length,
              itemBuilder: (context, index) => InkWell(
                  onTap: () => Navigator.pop(context, choices[index]),
                  child: Center(
                      child: Text(choices[index],
                          style: const TextStyle(fontSize: 26)))),
            )));
    if (mounted && selected != null) setState(() => emoji = selected);
  }

  Future<void> save() async {
    if (saving) return;
    final controller = ref.read(mobileControllerProvider.notifier);
    if (ref.read(mobileControllerProvider).user?.ref != widget.user.ref) return;
    setState(() {
      saving = true;
      error = null;
    });
    try {
      final key = switch (widget.field) {
        ProfileField.name => 'display_name',
        ProfileField.bio => 'bio',
        ProfileField.status => 'custom_status'
      };
      final updated =
          await controller.repository.updateProfile(<String, Object?>{
        key: value.isEmpty ? null : value,
        if (status && duration != -1)
          'custom_status_duration_minutes':
              duration == 0 || value.isEmpty ? null : duration,
      });
      if (!mounted) return;
      if (ref.read(mobileControllerProvider).user?.ref == updated.ref) {
        controller.applyUserProfile(updated);
      }
      Navigator.pop(context);
    } on Object catch (e) {
      if (mounted) {
        setState(() {
          error = userFacingError(e);
          saving = false;
        });
      }
    }
  }

  @override
  Widget build(BuildContext context) {
    final strings = L10n.of(context);
    final limit = switch (widget.field) {
      ProfileField.name => 100,
      ProfileField.bio => 500,
      ProfileField.status => 128
    };
    final expiry = widget.user.statusExpiresAt?.toLocal();
    final format = MaterialLocalizations.of(context);
    final tooLong = value.runes.length > limit;
    return PopScope(
        canPop: !saving,
        child: AlertDialog(
            insetPadding: const EdgeInsets.all(16),
            scrollable: true,
            title: Text(switch (widget.field) {
              ProfileField.name => strings.ui_display_name_698fa38c,
              ProfileField.status => strings.ui_custom_status_91dc0394,
              ProfileField.bio => strings.ui_about_me_974d6f90,
            }),
            content: SizedBox(
                width: 360,
                child: Column(
                    mainAxisSize: MainAxisSize.min,
                    crossAxisAlignment: CrossAxisAlignment.stretch,
                    children: [
                      TextField(
                          controller: text,
                          enabled: !saving,
                          autofocus: true,
                          autofillHints: null,
                          maxLines: status
                              ? 3
                              : widget.field == ProfileField.bio
                                  ? 5
                                  : 1,
                          minLines: 1,
                          maxLength: limit,
                          onChanged: (_) => setState(() {}),
                          decoration: InputDecoration(
                            hintText: status
                                ? "What's on your mind?"
                                : widget.field == ProfileField.name
                                    ? widget.user.username
                                    : null,
                            errorText: tooLong
                                ? 'Shorten by ${value.runes.length - limit} characters'
                                : null,
                            prefixIcon: status
                                ? IconButton(
                                    tooltip: 'Choose status emoji',
                                    onPressed: saving ? null : pickEmoji,
                                    icon: emoji.isEmpty
                                        ? const Icon(
                                            Icons.add_reaction_outlined)
                                        : Text(emoji,
                                            style:
                                                const TextStyle(fontSize: 22)))
                                : null,
                            suffixIcon: emoji.isEmpty
                                ? null
                                : IconButton(
                                    tooltip: 'Remove emoji',
                                    onPressed: saving
                                        ? null
                                        : () => setState(() => emoji = ''),
                                    icon: const Icon(Icons.close)),
                          )),
                      if (status) ...[
                        DropdownButtonFormField<int>(
                            isExpanded: true,
                            initialValue: duration,
                            decoration:
                                const InputDecoration(labelText: 'Clear after'),
                            items: [
                              if (initialDuration == -1 && expiry != null)
                                DropdownMenuItem(
                                    value: -1,
                                    child: Text(
                                        'Keep until ${format.formatShortDate(expiry)} ${format.formatTimeOfDay(TimeOfDay.fromDateTime(expiry))}',
                                        overflow: TextOverflow.ellipsis)),
                              for (final item in const {
                                0: "Don't clear",
                                15: '15 minutes',
                                30: '30 minutes',
                                60: '1 hour',
                                240: '4 hours',
                                480: '8 hours',
                                1440: '24 hours',
                                10080: '7 days'
                              }.entries)
                                DropdownMenuItem(
                                    value: item.key, child: Text(item.value)),
                            ],
                            onChanged: saving || value.isEmpty
                                ? null
                                : (next) =>
                                    setState(() => duration = next ?? 0)),
                        if (original.isNotEmpty)
                          TextButton(
                              onPressed: saving
                                  ? null
                                  : () {
                                      text.clear();
                                      setState(() {
                                        emoji = '';
                                        duration = 0;
                                      });
                                      unawaited(save());
                                    },
                              child: const Text('Clear status')),
                      ],
                      if (error != null)
                        Text(error!,
                            style: TextStyle(
                                color: Theme.of(context).colorScheme.error)),
                    ])),
            actions: [
              TextButton(
                  onPressed: saving ? null : () => Navigator.pop(context),
                  child: Text(strings.ui_cancel_35afca3b)),
              ActionButton(
                  onPressed: saving ||
                          tooLong ||
                          (original == value &&
                              (value.isEmpty || duration == initialDuration))
                      ? null
                      : save,
                  child: Text(strings.ui_save_4d2d5d68)),
            ]));
  }
}

class ActiveStatus extends StatefulWidget {
  const ActiveStatus({super.key, required this.user, required this.builder});
  final KaedeUser? user;
  final Widget Function(String? status) builder;
  @override
  State<ActiveStatus> createState() => _ActiveStatusState();
}

class _ActiveStatusState extends State<ActiveStatus> {
  Timer? timer;
  void schedule() {
    timer?.cancel();
    final left = widget.user?.statusExpiresAt?.difference(DateTime.now());
    if (left != null && left > Duration.zero) {
      timer = Timer(left, () => setState(() {}));
    }
  }

  @override
  void initState() {
    super.initState();
    schedule();
  }

  @override
  void didUpdateWidget(ActiveStatus oldWidget) {
    super.didUpdateWidget(oldWidget);
    schedule();
  }

  @override
  void dispose() {
    timer?.cancel();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) =>
      widget.builder(widget.user?.activeStatus);
}

class ProfileStatusBubble extends StatelessWidget {
  const ProfileStatusBubble(
      {super.key, required this.user, required this.editable});
  final KaedeUser user;
  final bool editable;
  @override
  Widget build(BuildContext context) => ActiveStatus(
      user: user,
      builder: (status) {
        if (status == null && !editable) return const SizedBox.shrink();
        final color = context.kaede.raised;
        return Stack(clipBehavior: Clip.none, children: [
          Positioned(
              top: -12,
              left: 0,
              child: CircleAvatar(radius: 3, backgroundColor: color)),
          Positioned(
              top: -6,
              left: 8,
              child: CircleAvatar(radius: 6, backgroundColor: color)),
          Material(
              color: color,
              shape: RoundedRectangleBorder(
                  side: BorderSide(
                      color: context.kaede.muted.withValues(alpha: .24)),
                  borderRadius: BorderRadius.circular(18)),
              child: InkWell(
                  borderRadius: BorderRadius.circular(18),
                  onTap: editable
                      ? () =>
                          editProfileField(context, user, ProfileField.status)
                      : null,
                  child: Padding(
                      padding: const EdgeInsets.symmetric(
                          horizontal: 12, vertical: 11),
                      child: Row(mainAxisSize: MainAxisSize.min, children: [
                        Flexible(
                            child: Text(status ?? 'Set a custom status',
                                style: const TextStyle(height: 1.35))),
                        if (editable) ...[
                          const SizedBox(width: 6),
                          const Icon(Icons.edit_outlined, size: 16)
                        ],
                      ]))))
        ]);
      });
}
