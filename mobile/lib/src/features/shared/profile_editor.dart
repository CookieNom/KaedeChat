import 'dart:async';

import 'package:cached_network_image/cached_network_image.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:kaede_mobile/src/api/media_urls.dart';
import 'package:kaede_mobile/src/app/mobile_controller.dart';
import 'package:kaede_mobile/src/core/errors.dart';
import 'package:kaede_mobile/src/core/refs.dart';
import 'package:kaede_mobile/src/domain/models.dart';
import 'package:kaede_mobile/src/domain/reaction_emoji.dart';
import 'package:kaede_mobile/src/features/chat/composer_pickers.dart';
import 'package:kaede_mobile/src/features/shared/action_feedback.dart';
import 'package:kaede_mobile/src/l10n/language_controller.dart';
import 'package:kaede_mobile/src/theme/kaede_theme.dart';

enum ProfileField { name, status, bio }

enum _CustomClearMode { duration, time }

enum _DurationUnit { minutes, hours, days }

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
  static const int _choiceKeep = -1;
  static const int _choiceNone = 0;
  static const int _choiceToday = -2;
  static const int _choiceCustom = -3;
  static const int _maxStatusDurationMinutes = 10080;

  late final TextEditingController text;
  late final TextEditingController customAmount;
  late final String original;
  late final int initialDuration;
  late int duration;
  _CustomClearMode customMode = _CustomClearMode.duration;
  _DurationUnit customUnit = _DurationUnit.hours;
  late DateTime customDate;
  late TimeOfDay customTime;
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
        tryParseReactionEmoji(first) != null) {
      emoji = first;
    }
    text = TextEditingController(
        text: original.substring(emoji.length).trimLeft());
    customAmount = TextEditingController(text: '2');
    initialDuration =
        status && original.isNotEmpty && widget.user.statusExpiresAt != null
            ? _choiceKeep
            : _choiceNone;
    duration = initialDuration;
  }

  @override
  void dispose() {
    text.dispose();
    customAmount.dispose();
    super.dispose();
  }

  int _unitFactor(_DurationUnit unit) => switch (unit) {
        _DurationUnit.minutes => 1,
        _DurationUnit.hours => 60,
        _DurationUnit.days => 1440,
      };

  int _unitMax(_DurationUnit unit) =>
      _maxStatusDurationMinutes ~/ _unitFactor(unit);

  void _seedTimeFromDuration(int minutes) {
    final target = DateTime.now().add(Duration(minutes: minutes));
    customDate = DateUtils.dateOnly(target);
    customTime = TimeOfDay.fromDateTime(target);
  }

  int _minutesUntil(DateTime target, DateTime now) =>
      (target.difference(now).inMicroseconds / Duration.microsecondsPerMinute)
          .ceil();

  int? _customMinutes(DateTime now) {
    if (customMode == _CustomClearMode.duration) {
      final parsed = int.tryParse(customAmount.text.trim());
      if (parsed == null || parsed < 1 || parsed > _unitMax(customUnit)) {
        return null;
      }
      return parsed * _unitFactor(customUnit);
    }

    final day = customDate;
    final target = DateTime(
      day.year,
      day.month,
      day.day,
      customTime.hour,
      customTime.minute,
    );
    // Local times skipped by a daylight saving change normalize to a different hour.
    if (!DateUtils.isSameDay(day, target) ||
        TimeOfDay.fromDateTime(target) != customTime) {
      return null;
    }
    final minutes = _minutesUntil(target, now);
    return minutes >= 1 && minutes <= _maxStatusDurationMinutes
        ? minutes
        : null;
  }

  int? _resolvedDurationMinutes() {
    final now = DateTime.now();
    if (duration == _choiceNone || duration == _choiceKeep) return null;
    if (duration == _choiceToday) {
      return _minutesUntil(DateTime(now.year, now.month, now.day + 1), now);
    }
    if (duration == _choiceCustom) return _customMinutes(now);
    return duration;
  }

  void _stepCustomAmount(int delta) {
    final max = _unitMax(customUnit);
    final current = int.tryParse(customAmount.text.trim()) ?? 0;
    final next = (current + delta).clamp(1, max);
    setState(() {
      customAmount.text = '$next';
    });
  }

  void _selectCustomUnit(_DurationUnit nextUnit) {
    final max = _unitMax(nextUnit);
    final current = int.tryParse(customAmount.text.trim());
    setState(() {
      customUnit = nextUnit;
      if (current != null && current > max) {
        customAmount.text = '$max';
      } else if (current != null && current < 1) {
        customAmount.text = '1';
      }
    });
  }

  Widget _statusControls(
    BuildContext context, {
    required Widget control,
    required Widget dropdown,
    bool dropdownFirst = false,
  }) {
    if (MediaQuery.sizeOf(context).width < 420 ||
        MediaQuery.textScalerOf(context).scale(16) > 18) {
      return Column(
        mainAxisSize: MainAxisSize.min,
        children: [
          dropdownFirst ? dropdown : control,
          const SizedBox(height: 8),
          dropdownFirst ? control : dropdown,
        ],
      );
    }
    return Row(children: [
      dropdownFirst ? Expanded(child: dropdown) : control,
      const SizedBox(width: 8),
      dropdownFirst ? control : Expanded(child: dropdown),
    ]);
  }

  Future<void> _pickCustomTime() async {
    final picked = await showTimePicker(
      context: context,
      initialTime: customTime,
    );
    if (!mounted || picked == null) return;
    setState(() => customTime = picked);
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
    final resolvedMinutes = status ? _resolvedDurationMinutes() : null;
    if (status &&
        value.isNotEmpty &&
        duration == _choiceCustom &&
        resolvedMinutes == null) {
      setState(() {});
      return;
    }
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
        if (status && duration != _choiceKeep)
          'custom_status_duration_minutes':
              duration == _choiceNone || value.isEmpty ? null : resolvedMinutes,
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
      ProfileField.bio => BioField.maxLength,
      ProfileField.status => 128
    };
    final expiry = widget.user.statusExpiresAt?.toLocal();
    final format = MaterialLocalizations.of(context);
    final tooLong = value.runes.length > limit;
    final now = DateTime.now();
    final showCustom = status && value.isNotEmpty && duration == _choiceCustom;
    final minutes = showCustom ? _customMinutes(now) : null;
    final customInvalid = showCustom && minutes == null;
    final parsedAmount = int.tryParse(customAmount.text.trim()) ?? 0;
    final maxAmount = _unitMax(customUnit);
    String timeLabel(TimeOfDay time) => format.formatTimeOfDay(
          time,
          alwaysUse24HourFormat: MediaQuery.alwaysUse24HourFormatOf(context),
        );
    String dateLabel(DateTime date) {
      if (DateUtils.isSameDay(now, date)) return strings.status_today;
      if (DateUtils.isSameDay(
          DateTime(now.year, now.month, now.day + 1), date)) {
        return strings.status_tomorrow;
      }
      return format.formatMediumDate(date);
    }

    final target = minutes == null ? null : now.add(Duration(minutes: minutes));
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
                      if (widget.field == ProfileField.bio)
                        BioField(
                            controller: text,
                            enabled: !saving,
                            autofocus: true,
                            onChanged: () => setState(() {}))
                      else
                        TextField(
                            controller: text,
                            enabled: !saving,
                            autofocus: true,
                            autofillHints: null,
                            maxLines: status ? 3 : 1,
                            minLines: 1,
                            maxLength: limit,
                            onChanged: (_) => setState(() {}),
                            decoration: InputDecoration(
                              hintText: status
                                  ? strings.status_hint
                                  : widget.field == ProfileField.name
                                      ? widget.user.username
                                      : null,
                              errorText: tooLong
                                  ? strings.profile_too_long(
                                      value.runes.length - limit)
                                  : null,
                              prefixIcon: status
                                  ? IconButton(
                                      tooltip: strings.status_choose_emoji,
                                      onPressed: saving ? null : pickEmoji,
                                      icon: emoji.isEmpty
                                          ? const Icon(
                                              Icons.add_reaction_outlined)
                                          : Text(emoji,
                                              style: const TextStyle(
                                                  fontSize: 22)))
                                  : null,
                              suffixIcon: emoji.isEmpty
                                  ? null
                                  : IconButton(
                                      tooltip: strings.status_remove_emoji,
                                      onPressed: saving
                                          ? null
                                          : () => setState(() => emoji = ''),
                                      icon: const Icon(Icons.close)),
                            )),
                      if (status) ...[
                        DropdownButtonFormField<int>(
                            key: ValueKey<int>(duration),
                            isExpanded: true,
                            initialValue: duration,
                            decoration: InputDecoration(
                                labelText: strings.status_clear_after),
                            items: [
                              if (initialDuration == _choiceKeep &&
                                  expiry != null)
                                DropdownMenuItem<int>(
                                    value: _choiceKeep,
                                    child: Text(
                                        strings.status_keep_until(
                                            '${format.formatShortDate(expiry)} ${timeLabel(TimeOfDay.fromDateTime(expiry))}'),
                                        overflow: TextOverflow.ellipsis)),
                              for (final item in <int, String>{
                                _choiceNone: strings.status_never,
                                30: strings.ui_30_minutes_80e4b47f,
                                60: strings.ui_1_hour_0c43fb4a,
                                240: strings.status_4_hours,
                                _choiceToday: strings.status_today,
                                _choiceCustom: strings.status_custom,
                              }.entries)
                                DropdownMenuItem<int>(
                                    value: item.key, child: Text(item.value)),
                            ],
                            onChanged: saving || value.isEmpty
                                ? null
                                : (next) => setState(
                                    () => duration = next ?? _choiceNone)),
                        if (showCustom)
                          Container(
                            margin: const EdgeInsets.only(top: 10),
                            padding: const EdgeInsets.all(10),
                            decoration: BoxDecoration(
                              color: context.kaede.raised,
                              borderRadius: BorderRadius.circular(12),
                              border: Border.all(color: context.kaede.border),
                            ),
                            child: Column(
                              mainAxisSize: MainAxisSize.min,
                              crossAxisAlignment: CrossAxisAlignment.stretch,
                              children: [
                                SegmentedButton<_CustomClearMode>(
                                  showSelectedIcon: false,
                                  segments: <ButtonSegment<_CustomClearMode>>[
                                    ButtonSegment<_CustomClearMode>(
                                      value: _CustomClearMode.duration,
                                      label: Text(strings.ui_duration_d4c7492d),
                                    ),
                                    ButtonSegment<_CustomClearMode>(
                                      value: _CustomClearMode.time,
                                      label: Text(strings.status_time),
                                    ),
                                  ],
                                  selected: <_CustomClearMode>{customMode},
                                  onSelectionChanged: saving
                                      ? null
                                      : (selection) {
                                          final nextMode = selection.first;
                                          if (nextMode == customMode) return;
                                          setState(() {
                                            if (nextMode ==
                                                _CustomClearMode.time) {
                                              _seedTimeFromDuration(
                                                  minutes ?? 120);
                                            } else if (minutes != null) {
                                              customUnit = minutes % 1440 == 0
                                                  ? _DurationUnit.days
                                                  : minutes % 60 == 0
                                                      ? _DurationUnit.hours
                                                      : _DurationUnit.minutes;
                                              customAmount.text =
                                                  '${minutes ~/ _unitFactor(customUnit)}';
                                            }
                                            customMode = nextMode;
                                          });
                                        },
                                ),
                                const SizedBox(height: 10),
                                if (customMode == _CustomClearMode.duration)
                                  _statusControls(
                                    context,
                                    control: DecoratedBox(
                                      decoration: BoxDecoration(
                                        borderRadius: BorderRadius.circular(10),
                                        border: Border.all(
                                            color: context.kaede.borderStrong),
                                      ),
                                      child: Row(
                                        mainAxisSize: MainAxisSize.min,
                                        children: [
                                          IconButton(
                                            tooltip: strings.status_decrease,
                                            onPressed: saving ||
                                                    parsedAmount <= 1
                                                ? null
                                                : () => _stepCustomAmount(-1),
                                            icon: const Icon(Icons.remove,
                                                size: 18),
                                          ),
                                          Flexible(
                                            child: SizedBox(
                                              width: 72,
                                              child: TextField(
                                                controller: customAmount,
                                                enabled: !saving,
                                                textAlign: TextAlign.center,
                                                keyboardType:
                                                    TextInputType.number,
                                                inputFormatters: [
                                                  FilteringTextInputFormatter
                                                      .digitsOnly
                                                ],
                                                onChanged: (_) =>
                                                    setState(() {}),
                                                decoration:
                                                    const InputDecoration(
                                                  isDense: true,
                                                  border: InputBorder.none,
                                                  contentPadding:
                                                      EdgeInsets.symmetric(
                                                          vertical: 8),
                                                ),
                                              ),
                                            ),
                                          ),
                                          IconButton(
                                            tooltip: strings.status_increase,
                                            onPressed: saving ||
                                                    parsedAmount >= maxAmount
                                                ? null
                                                : () => _stepCustomAmount(1),
                                            icon:
                                                const Icon(Icons.add, size: 18),
                                          ),
                                        ],
                                      ),
                                    ),
                                    dropdown:
                                        DropdownButtonFormField<_DurationUnit>(
                                      isExpanded: true,
                                      initialValue: customUnit,
                                      items: [
                                        for (final entry in {
                                          _DurationUnit.minutes: strings
                                              .status_minutes(parsedAmount),
                                          _DurationUnit.hours: strings
                                              .status_hours(parsedAmount),
                                          _DurationUnit.days:
                                              strings.status_days(parsedAmount),
                                        }.entries)
                                          DropdownMenuItem(
                                              value: entry.key,
                                              child: Text(entry.value)),
                                      ],
                                      onChanged: saving
                                          ? null
                                          : (next) {
                                              if (next != null) {
                                                _selectCustomUnit(next);
                                              }
                                            },
                                    ),
                                  )
                                else
                                  _statusControls(
                                    context,
                                    dropdownFirst: true,
                                    dropdown: DropdownButtonFormField<DateTime>(
                                      isExpanded: true,
                                      initialValue: customDate,
                                      items: [
                                        for (final date in {
                                          for (var offset = 0;
                                              offset <= 7;
                                              offset++)
                                            DateTime(now.year, now.month,
                                                now.day + offset),
                                          customDate,
                                        })
                                          DropdownMenuItem(
                                            value: date,
                                            child: Text(dateLabel(date),
                                                overflow:
                                                    TextOverflow.ellipsis),
                                          ),
                                      ],
                                      onChanged: saving
                                          ? null
                                          : (next) {
                                              if (next != null) {
                                                setState(
                                                    () => customDate = next);
                                              }
                                            },
                                    ),
                                    control: OutlinedButton.icon(
                                      onPressed:
                                          saving ? null : _pickCustomTime,
                                      icon:
                                          const Icon(Icons.schedule, size: 16),
                                      label: Text(timeLabel(customTime)),
                                    ),
                                  ),
                                if (customInvalid) ...[
                                  const SizedBox(height: 8),
                                  Text(
                                    customMode == _CustomClearMode.duration
                                        ? strings.status_bad_duration(maxAmount)
                                        : strings.status_bad_time,
                                    style: TextStyle(
                                      fontSize: 12,
                                      color:
                                          Theme.of(context).colorScheme.error,
                                    ),
                                  ),
                                ] else if (target != null) ...[
                                  const SizedBox(height: 8),
                                  Row(
                                    children: [
                                      Icon(Icons.schedule,
                                          size: 14, color: context.kaede.muted),
                                      const SizedBox(width: 5),
                                      Flexible(
                                        child: Text(
                                          strings.status_clears_at(
                                              dateLabel(target),
                                              timeLabel(TimeOfDay.fromDateTime(
                                                  target))),
                                          style: TextStyle(
                                            fontSize: 12,
                                            color: context.kaede.muted,
                                          ),
                                        ),
                                      ),
                                    ],
                                  ),
                                ],
                              ],
                            ),
                          ),
                        if (original.isNotEmpty)
                          TextButton(
                              onPressed: saving
                                  ? null
                                  : () {
                                      text.clear();
                                      setState(() {
                                        emoji = '';
                                        duration = _choiceNone;
                                      });
                                      unawaited(save());
                                    },
                              child: Text(strings.status_clear)),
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
                          customInvalid ||
                          (original == value &&
                              (value.isEmpty || duration == initialDuration))
                      ? null
                      : save,
                  child: Text(strings.ui_save_4d2d5d68)),
            ]));
  }
}

class ActiveStatus extends StatefulWidget {
  const ActiveStatus(
      {super.key,
      required this.user,
      required this.presence,
      required this.builder});
  final PresenceStatus? presence;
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
  Widget build(BuildContext context) {
    final presence = widget.presence ?? widget.user?.presence;
    final hidden = presence == PresenceStatus.offline ||
        presence == PresenceStatus.invisible;
    return widget.builder(hidden ? null : widget.user?.activeStatus);
  }
}

class ProfileStatusBubble extends StatelessWidget {
  const ProfileStatusBubble(
      {super.key,
      required this.user,
      required this.presence,
      required this.editable});
  final PresenceStatus? presence;
  final KaedeUser user;
  final bool editable;
  @override
  Widget build(BuildContext context) => ActiveStatus(
      user: user,
      presence: presence,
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
                            child: Text(status ?? L10n.of(context).status_set,
                                style: const TextStyle(height: 1.35))),
                        if (editable) ...[
                          const SizedBox(width: 6),
                          const Icon(Icons.edit_outlined, size: 16)
                        ],
                      ]))))
        ]);
      });
}

class BioText extends StatelessWidget {
  const BioText(this.value, {required this.viewerHome, super.key});
  final Domain? viewerHome;
  final String value;
  static final _token =
      RegExp(r'<a?:\w{2,32}:[1-9]\d{0,18}@[A-Za-z0-9.-]{1,253}>');

  @override
  Widget build(BuildContext context) {
    final spans = <InlineSpan>[];
    var start = 0;
    for (final match in _token.allMatches(value)) {
      final emoji = tryParseReactionEmoji(match[0]!);
      if (emoji?.customRef case final ref?) {
        spans.add(TextSpan(text: value.substring(start, match.start)));
        final url = profileEmojiUrl(viewerHome, ref);
        final label = emoji!.label;
        if (url == null) {
          spans.add(TextSpan(text: label));
        } else {
          spans.add(WidgetSpan(
              alignment: PlaceholderAlignment.middle,
              child: CachedNetworkImage(
                imageUrl: url.toString(),
                imageBuilder: (_, image) => Image(
                    image: image, width: 20, height: 20, semanticLabel: label),
                placeholder: (_, __) => Text(label),
                errorWidget: (_, __, ___) => Text(label),
              )));
        }
        start = match.end;
      }
    }
    spans.add(TextSpan(text: value.substring(start)));
    return Text.rich(TextSpan(children: spans),
        style: const TextStyle(height: 1.4));
  }
}

class BioField extends ConsumerStatefulWidget {
  const BioField(
      {required this.controller,
      required this.enabled,
      this.autofocus = false,
      this.onChanged,
      super.key});
  static const maxLength = 500;
  static int length(String text) => text.trim().runes.length;

  final TextEditingController controller;
  final bool enabled;
  final bool autofocus;
  final VoidCallback? onChanged;

  @override
  ConsumerState<BioField> createState() => _BioFieldState();
}

class _BioFieldState extends ConsumerState<BioField> {
  final _focus = FocusNode();
  static final _shortcode = RegExp(r'(?:^|\s):([\w.+-]*):?$');
  Future<List<ComposerCustomEmoji>>? _custom;
  bool _picking = false;

  @override
  void dispose() {
    _focus.dispose();
    super.dispose();
  }

  RegExpMatch? get _completion {
    final value = widget.controller.value;
    if (!value.selection.isValid || !value.selection.isCollapsed) return null;
    return _shortcode
        .firstMatch(value.text.substring(0, value.selection.start));
  }

  void _insert(String emoji, TextSelection selection) {
    final controller = widget.controller;
    final start = selection.isValid ? selection.start : controller.text.length;
    final end = selection.isValid ? selection.end : start;
    final next = controller.text.replaceRange(start, end, emoji);
    controller.value = TextEditingValue(
        text: next,
        selection: TextSelection.collapsed(offset: start + emoji.length));
    widget.onChanged?.call();
    _focus.requestFocus();
  }

  Future<void> _pick() async {
    if (_picking || !widget.enabled) return;
    final selection = widget.controller.selection;
    setState(() => _picking = true);
    final emoji = await showModalBottomSheet<String>(
      context: context,
      isScrollControlled: true,
      useSafeArea: true,
      showDragHandle: true,
      builder: (_) => ComposerEmojiPicker(
        loader: ref.read(mobileControllerProvider.notifier).repository.emojis,
        channel: null,
        categories: defaultComposerEmojiCategories,
      ),
    );
    if (!mounted) return;
    setState(() => _picking = false);
    if (emoji != null && widget.enabled) _insert(emoji, selection);
  }

  @override
  Widget build(BuildContext context) {
    final strings = L10n.of(context);
    return Column(
        mainAxisSize: MainAxisSize.min,
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          ValueListenableBuilder(
            valueListenable: widget.controller,
            builder: (context, value, _) {
              final length = BioField.length(value.text);
              final excess = length - BioField.maxLength;
              return TextField(
                controller: widget.controller,
                enabled: widget.enabled,
                focusNode: _focus,
                autofocus: widget.autofocus,
                maxLines: widget.autofocus ? 5 : 3,
                minLines: widget.autofocus ? 1 : 3,
                onChanged: (_) => widget.onChanged?.call(),
                decoration: InputDecoration(
                  labelText:
                      widget.autofocus ? null : strings.ui_about_me_974d6f90,
                  counterText: '$length/${BioField.maxLength}',
                  errorMaxLines: 3,
                  errorText:
                      excess > 0 ? strings.profile_too_long(excess) : null,
                  suffixIcon: IconButton(
                      tooltip: strings.ui_add_emoji_a3203c4a,
                      onPressed: widget.enabled && !_picking ? _pick : null,
                      icon: const Icon(Icons.emoji_emotions_outlined)),
                ),
              );
            },
          ),
          ListenableBuilder(
              listenable: Listenable.merge([widget.controller, _focus]),
              builder: (context, _) {
                final match = _completion;
                if (!widget.enabled || !_focus.hasFocus || match == null) {
                  return const SizedBox.shrink();
                }
                final query = match[1]!.toLowerCase();
                final selection = TextSelection(
                    baseOffset: match.start + match[0]!.indexOf(':'),
                    extentOffset: match.end);
                _custom ??= ref
                    .read(mobileControllerProvider.notifier)
                    .repository
                    .emojis()
                    .then((items) => composerCustomEmojis(items, null));
                return FutureBuilder<List<ComposerCustomEmoji>>(
                    future: _custom,
                    builder: (context, snapshot) {
                      final choices = <String>[
                        for (final item
                            in snapshot.data ?? const <ComposerCustomEmoji>[])
                          if (item.name.toLowerCase().contains(query))
                            item.token,
                        for (final entry
                            in defaultComposerEmojiCategories.entries)
                          if (entry.key.toLowerCase().contains(query))
                            ...entry.value,
                      ];
                      if (choices.isEmpty) {
                        if (snapshot.hasError) {
                          return Text(strings.ui_could_not_load_emoji_a6afbb2f);
                        }
                        if (snapshot.connectionState ==
                            ConnectionState.waiting) {
                          return const LinearProgressIndicator();
                        }
                        return const SizedBox.shrink();
                      }
                      return SizedBox(
                          height: 48,
                          child: ListView.builder(
                              scrollDirection: Axis.horizontal,
                              itemCount: choices.length,
                              itemBuilder: (context, index) {
                                final item = choices[index];
                                return IconButton(
                                    tooltip:
                                        tryParseReactionEmoji(item)?.label ??
                                            item,
                                    onPressed: () => _insert(item, selection),
                                    icon: ReactionEmojiGlyph(
                                        emoji: item, size: 26));
                              }));
                    });
              })
        ]);
  }
}
