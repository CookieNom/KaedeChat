import 'dart:async';

import 'package:flutter/material.dart';
import 'package:kaede_mobile/src/features/shared/action_feedback.dart';
import 'package:kaede_mobile/src/l10n/language_controller.dart';
import 'package:kaede_mobile/src/theme/kaede_theme.dart';

/// Theme-aware layers shared by every settings surface. These deliberately use
/// Material color roles so a stored light preference changes custom panes as
/// well as stock controls.
Color settingsSurface(BuildContext context) =>
    Theme.of(context).colorScheme.surfaceContainerLow;

Color settingsRowHover(BuildContext context) =>
    Theme.of(context).colorScheme.surfaceContainerHighest;

Color settingsDividerColor(BuildContext context) =>
    Theme.of(context).colorScheme.outlineVariant;

/// Uppercase section header, the way Discord labels each settings group.
class SettingsSectionHeader extends StatelessWidget {
  const SettingsSectionHeader(this.title,
      {super.key, this.subheading, this.top = KaedeSpacing.lg});

  final String title;
  final String? subheading;
  final double top;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final colors = theme.colorScheme;
    return Padding(
      padding: EdgeInsets.fromLTRB(4, top, 4, KaedeSpacing.xs),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Text(
            title.toUpperCase(),
            style: theme.textTheme.labelSmall?.copyWith(
              color: colors.onSurfaceVariant,
              letterSpacing: 0.9,
            ),
          ),
          if (subheading case final note?) ...[
            const SizedBox(height: KaedeSpacing.xxs),
            Text(
              note,
              style: theme.textTheme.bodySmall?.copyWith(
                color: colors.onSurfaceVariant,
                height: 1.4,
              ),
            ),
          ],
        ],
      ),
    );
  }
}

/// Standard field or subsection heading with optional muted helper text.
/// Keeps heading typography and vertical rhythm consistent across forms.
class SettingsFieldHeader extends StatelessWidget {
  const SettingsFieldHeader(
    this.title, {
    super.key,
    this.description,
    this.bottom = KaedeSpacing.sm,
  });

  final String title;
  final String? description;
  final double bottom;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final colors = theme.colorScheme;
    return Padding(
      padding: EdgeInsets.only(bottom: bottom),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Text(title, style: theme.textTheme.titleMedium),
          if (description case final note?) ...[
            const SizedBox(height: KaedeSpacing.xxs),
            Text(
              note,
              style: theme.textTheme.bodySmall?.copyWith(
                color: colors.onSurfaceVariant,
                height: 1.4,
              ),
            ),
          ],
        ],
      ),
    );
  }
}

/// Muted guidance paragraph inside a settings section.
class SettingsInfo extends StatelessWidget {
  const SettingsInfo(this.text, {super.key, this.padding});

  final String text;
  final EdgeInsets? padding;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    return Padding(
      padding: padding ?? const EdgeInsets.fromLTRB(4, 2, 4, KaedeSpacing.sm),
      child: Text(
        text,
        style: theme.textTheme.bodySmall?.copyWith(
          color: theme.colorScheme.onSurfaceVariant,
          height: 1.45,
        ),
      ),
    );
  }
}

/// Reusable inline result state for settings and administration pages.
/// Keeping retry/error styling here avoids each resource screen inventing a
/// subtly different card for the same request lifecycle.
class SettingsStatusPanel extends StatelessWidget {
  const SettingsStatusPanel.error({
    required this.message,
    required this.onRetry,
    super.key,
  }) : isError = true;

  const SettingsStatusPanel.notice({
    required this.message,
    super.key,
  })  : isError = false,
        onRetry = null;

  final String message;
  final VoidCallback? onRetry;
  final bool isError;

  @override
  Widget build(BuildContext context) {
    final colors = Theme.of(context).colorScheme;
    return Card(
      color: isError ? colors.errorContainer : colors.secondaryContainer,
      child: ListTile(
        leading: Icon(
          isError ? Icons.error_outline : Icons.check_circle_outline,
          color: isError ? colors.onErrorContainer : null,
        ),
        title: Text(message),
        trailing: onRetry == null
            ? null
            : ActionButton(
                kind: ActionButtonKind.text,
                onPressed: onRetry,
                child: Text(L10n.of(context).ui_retry_8036af59)),
      ),
    );
  }
}

Future<String?> showSettingsTextDialog(
  BuildContext context, {
  required String title,
  required String label,
  String initialValue = '',
  String actionLabel = 'Save',
  bool useHint = false,
  int? maxLength,
}) async {
  final input = TextEditingController(text: initialValue);
  final navigator = Navigator.of(context, rootNavigator: true);
  final route = DialogRoute<String>(
    context: context,
    themes: InheritedTheme.capture(from: context, to: navigator.context),
    builder: (dialogContext) => AlertDialog(
      title: Text(title),
      content: TextField(
        controller: input,
        autofocus: true,
        maxLength: maxLength,
        decoration: InputDecoration(
          labelText: useHint ? null : label,
          hintText: useHint ? label : null,
        ),
      ),
      actions: [
        ActionButton(
          kind: ActionButtonKind.text,
          onPressed: () => Navigator.pop(dialogContext),
          child: Text(L10n.of(context).ui_cancel_35afca3b),
        ),
        ValueListenableBuilder<TextEditingValue>(
          valueListenable: input,
          builder: (context, value, child) => ActionButton(
            onPressed: value.text.trim().isEmpty
                ? null
                : () {
                    FocusScope.of(dialogContext).unfocus();
                    Navigator.pop(dialogContext, value.text.trim());
                  },
            child: Text(actionLabel),
          ),
        ),
      ],
    ),
  );
  try {
    final result = await navigator.push(route);
    // The popped future completes before the closing animation removes the field.
    await route.completed;
    return result;
  } finally {
    input.dispose();
  }
}

Future<bool> showSettingsConfirmation(
  BuildContext context, {
  required String message,
  String title = 'Confirm',
  String actionLabel = 'Continue',
}) async =>
    await showDialog<bool>(
      context: context,
      builder: (dialogContext) => AlertDialog(
        title: Text(title),
        content: Text(message),
        actions: [
          ActionButton(
            kind: ActionButtonKind.text,
            onPressed: () => Navigator.pop(dialogContext, false),
            child: Text(L10n.of(context).ui_cancel_35afca3b),
          ),
          ActionButton(
            onPressed: () => Navigator.pop(dialogContext, true),
            child: Text(actionLabel),
          ),
        ],
      ),
    ) ??
    false;

/// Bordered settings action with a trailing control or navigation cue.
class SettingsRow extends StatelessWidget {
  const SettingsRow({
    super.key,
    required this.title,
    this.subtitle,
    this.leading,
    this.trailing,
    this.onTap,
    this.minHeight = 50,
    this.divider = false,
    this.danger = false,
    this.enabled = true,
  });

  /// Chevron row used for settings that open a sheet or page.
  const SettingsRow.chevron({
    super.key,
    required this.title,
    this.subtitle,
    this.leading,
    this.onTap,
    this.minHeight = 50,
    this.divider = false,
    this.danger = false,
    this.enabled = true,
  }) : trailing = const Icon(Icons.chevron_right_rounded);

  final String title;
  final String? subtitle;
  final Widget? leading;
  final Widget? trailing;
  final FutureOr<void> Function()? onTap;
  final double minHeight;
  final bool divider;
  final bool danger;
  final bool enabled;

  @override
  Widget build(BuildContext context) => AsyncAction(
        onAction: enabled ? onTap : null,
        builder: (context, run, busy) => _buildRow(context, run, busy),
      );

  Widget _buildRow(BuildContext context, VoidCallback? run, bool busy) {
    final colors = Theme.of(context).colorScheme;
    final hasSubtitle = subtitle?.isNotEmpty == true;
    final active = enabled && run != null;
    final disabled = busy ||
        !enabled ||
        (onTap == null && (trailing is Icon || trailing is DiscordSwitch));
    final actionable = onTap != null || trailing != null;
    final row = InkWell(
      onTap: active ? run : null,
      borderRadius: BorderRadius.circular(10),
      child: ConstrainedBox(
        constraints: BoxConstraints(minHeight: minHeight),
        child: Padding(
          padding: const EdgeInsets.symmetric(horizontal: 12),
          child: Row(
            children: [
              if (leading case final Widget icon) ...[
                icon,
                const SizedBox(width: 12),
              ],
              Expanded(
                child: Padding(
                  padding: EdgeInsets.symmetric(vertical: hasSubtitle ? 9 : 11),
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Text(
                        title,
                        style: TextStyle(
                          color: danger ? colors.error : colors.onSurface,
                          fontSize: 15,
                          fontWeight: FontWeight.w600,
                        ),
                      ),
                      if (hasSubtitle) ...[
                        const SizedBox(height: 1),
                        Text(
                          subtitle!,
                          style: TextStyle(
                            color: colors.onSurfaceVariant,
                            fontSize: 12.5,
                            height: 1.35,
                          ),
                        ),
                      ],
                    ],
                  ),
                ),
              ),
              if ((busy ? const ActionProgress() : trailing) ??
                      (active ? const Icon(Icons.chevron_right_rounded) : null)
                  case final Widget control) ...[
                const SizedBox(width: 8),
                control,
              ],
            ],
          ),
        ),
      ),
    );
    return Column(
      mainAxisSize: MainAxisSize.min,
      children: [
        Padding(
          padding: const EdgeInsets.symmetric(vertical: 3),
          child: Semantics(
            button: onTap != null ? true : null,
            enabled: onTap != null || disabled ? !disabled : null,
            child: Opacity(
              opacity: disabled ? .5 : 1,
              child: Material(
                color: actionable
                    ? colors.surfaceContainerLow
                    : Colors.transparent,
                shape: RoundedRectangleBorder(
                  borderRadius: BorderRadius.circular(10),
                  side: actionable
                      ? BorderSide(color: colors.outlineVariant)
                      : BorderSide.none,
                ),
                clipBehavior: Clip.antiAlias,
                child: row,
              ),
            ),
          ),
        ),
        if (divider)
          Padding(
            padding: EdgeInsets.symmetric(horizontal: 4),
            child: SizedBox(
              height: 1,
              child: DecoratedBox(
                decoration: BoxDecoration(color: colors.outlineVariant),
              ),
            ),
          ),
      ],
    );
  }
}

/// Discord-style toggle: white track with a dark knob when on, a dark
/// outlined track with a muted knob when off.
class DiscordSwitch extends StatefulWidget {
  const DiscordSwitch({super.key, required this.value, this.onChanged});

  final bool value;
  final ValueChanged<bool>? onChanged;

  @override
  State<DiscordSwitch> createState() => _DiscordSwitchState();
}

class _DiscordSwitchState extends State<DiscordSwitch> {
  @override
  Widget build(BuildContext context) {
    final on = widget.value;
    final colors = Theme.of(context).colorScheme;
    return InkWell(
      onTap: widget.onChanged == null ? null : () => widget.onChanged!(!on),
      borderRadius: BorderRadius.circular(14),
      child: AnimatedContainer(
        duration: const Duration(milliseconds: 150),
        curve: Curves.easeOut,
        width: 42,
        height: 24,
        padding: const EdgeInsets.all(3),
        decoration: BoxDecoration(
          color: on ? colors.primary : colors.surfaceContainerHigh,
          borderRadius: BorderRadius.circular(14),
          border: on ? null : Border.all(color: colors.outline),
        ),
        child: Align(
          alignment: on ? Alignment.centerRight : Alignment.centerLeft,
          child: AnimatedContainer(
            duration: const Duration(milliseconds: 150),
            curve: Curves.easeOut,
            width: 16,
            height: 16,
            decoration: BoxDecoration(
              color: on ? colors.onPrimary : colors.onSurfaceVariant,
              shape: BoxShape.circle,
            ),
          ),
        ),
      ),
    );
  }
}

/// Toggle row: tapping the row or the switch flips the value.
class SettingsSwitchRow extends StatelessWidget {
  const SettingsSwitchRow({
    super.key,
    required this.title,
    required this.value,
    required this.onChanged,
    this.subtitle,
    this.leading,
    this.divider = false,
  });

  final String title;
  final String? subtitle;
  final bool value;
  final FutureOr<void> Function(bool)? onChanged;
  final Widget? leading;
  final bool divider;

  @override
  Widget build(BuildContext context) => Semantics(
        toggled: value,
        enabled: onChanged != null,
        child: SettingsRow(
          enabled: onChanged != null,
          title: title,
          subtitle: subtitle,
          leading: leading,
          divider: divider,
          minHeight: subtitle?.isNotEmpty == true ? 56 : 50,
          trailing: IgnorePointer(
            child: DiscordSwitch(
                value: value, onChanged: onChanged == null ? null : (_) {}),
          ),
          onTap: onChanged == null ? null : () => onChanged!(!value),
        ),
      );
}

/// One option in a [showSettingsChoiceSheet] list.
class SettingsChoice {
  const SettingsChoice(this.value, this.label, {this.hint});

  final String value;
  final String label;
  final String? hint;
}

/// Bottom sheet of radio-style options, Discord mobile's way of presenting
/// a choice instead of a dropdown.
Future<String?> showSettingsChoiceSheet(
  BuildContext context, {
  required String title,
  String? description,
  required List<SettingsChoice> choices,
  String? selected,
}) {
  return showModalBottomSheet<String>(
    context: context,
    isScrollControlled: true,
    builder: (sheetContext) => Padding(
      padding: EdgeInsets.fromLTRB(
          20, 8, 20, MediaQuery.of(sheetContext).viewInsets.bottom + 24),
      child: ConstrainedBox(
        constraints: const BoxConstraints(maxWidth: 560),
        child: SingleChildScrollView(
            child: Column(
          mainAxisSize: MainAxisSize.min,
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Text(title, style: Theme.of(sheetContext).textTheme.headlineSmall),
            if (description case final note?) ...[
              const SizedBox(height: 6),
              Text(
                note,
                style: TextStyle(
                  color: Theme.of(sheetContext).colorScheme.onSurfaceVariant,
                  fontSize: 13,
                  height: 1.4,
                ),
              ),
            ],
            const SizedBox(height: 18),
            for (final choice in choices)
              _ChoiceTile(
                choice: choice,
                selected: choice.value == selected,
                onSelected: () => Navigator.pop(sheetContext, choice.value),
              ),
          ],
        )),
      ),
    ),
  );
}

class _ChoiceTile extends StatelessWidget {
  const _ChoiceTile({
    required this.choice,
    required this.selected,
    required this.onSelected,
  });

  final SettingsChoice choice;
  final bool selected;
  final VoidCallback onSelected;

  @override
  Widget build(BuildContext context) {
    final hint = choice.hint;
    return Column(
      mainAxisSize: MainAxisSize.min,
      children: [
        InkWell(
          onTap: onSelected,
          borderRadius: BorderRadius.circular(10),
          child: Padding(
            padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 12),
            child: Row(
              children: [
                Expanded(
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Text(
                        choice.label,
                        style: const TextStyle(
                          fontSize: 15,
                          fontWeight: FontWeight.w600,
                        ),
                      ),
                      if (hint case final note?) ...[
                        const SizedBox(height: 2),
                        Text(
                          note,
                          style: TextStyle(
                            color:
                                Theme.of(context).colorScheme.onSurfaceVariant,
                            fontSize: 12.5,
                            height: 1.35,
                          ),
                        ),
                      ],
                    ],
                  ),
                ),
                Icon(
                  selected
                      ? Icons.check_circle_rounded
                      : Icons.radio_button_unchecked_rounded,
                  color: selected
                      ? Theme.of(context).colorScheme.primary
                      : Theme.of(context).colorScheme.onSurfaceVariant,
                ),
              ],
            ),
          ),
        ),
        const SizedBox(height: 4),
      ],
    );
  }
}

/// Row that shows the current value and opens a choice sheet.
class SettingsChoiceRow extends StatelessWidget {
  const SettingsChoiceRow({
    super.key,
    required this.title,
    required this.value,
    required this.display,
    required this.onSelected,
    this.subtitle,
    this.leading,
    this.divider = false,
  });

  final String title;
  final String value;
  final String display;
  final FutureOr<void> Function(String)? onSelected;
  final String? subtitle;
  final Widget? leading;
  final bool divider;

  @override
  Widget build(BuildContext context) => SettingsRow(
        title: title,
        subtitle: subtitle,
        leading: leading,
        divider: divider,
        trailing: ConstrainedBox(
          constraints: const BoxConstraints(maxWidth: 148),
          child: Row(
            mainAxisSize: MainAxisSize.min,
            children: [
              Expanded(
                child: Text(
                  display,
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                  textAlign: TextAlign.end,
                  style: TextStyle(
                    color: Theme.of(context).colorScheme.onSurfaceVariant,
                    fontSize: 13.5,
                  ),
                ),
              ),
              const SizedBox(width: 2),
              Icon(
                Icons.chevron_right_rounded,
                size: 18,
                color: Theme.of(context).colorScheme.onSurfaceVariant,
              ),
            ],
          ),
        ),
        enabled: onSelected != null,
        onTap: onSelected == null ? null : () => onSelected!(value),
      );
}

/// Full-width primary action inside a settings section.
class SettingsPrimaryButton extends StatelessWidget {
  const SettingsPrimaryButton(
    this.label, {
    super.key,
    required this.onPressed,
    this.icon,
  });

  final String label;
  final FutureOr<void> Function()? onPressed;
  final IconData? icon;

  @override
  Widget build(BuildContext context) => SizedBox(
        width: double.infinity,
        child: icon == null
            ? ActionButton(onPressed: onPressed, child: Text(label))
            : ActionButton(
                onPressed: onPressed,
                icon: Icon(icon),
                label: Text(label),
              ),
      );
}

/// Full-width destructive text action, Discord's red "Log out" style.
class SettingsDangerButton extends StatelessWidget {
  const SettingsDangerButton(this.label, {super.key, required this.onPressed});

  final String label;
  final FutureOr<void> Function()? onPressed;

  @override
  Widget build(BuildContext context) => SizedBox(
        width: double.infinity,
        child: ActionButton(
          kind: ActionButtonKind.text,
          onPressed: onPressed,
          style: TextButton.styleFrom(
            foregroundColor: Theme.of(context).colorScheme.error,
            minimumSize: const Size(0, 44),
          ),
          child: Text(label,
              style:
                  const TextStyle(fontWeight: FontWeight.w700, fontSize: 14.5)),
        ),
      );
}

/// Static-label text input, Discord's profile fields: a small label above a
/// filled field rather than a floating label.
class SettingsField extends StatelessWidget {
  const SettingsField({
    super.key,
    required this.label,
    required this.controller,
    this.hint,
    this.maxLines = 1,
    this.maxLength,
    this.keyboardType,
    this.obscureText = false,
    this.enabled = true,
    this.onSubmitted,
    this.autofocus = false,
    this.autofillHints = const <String>[],
  });

  final String label;
  final TextEditingController controller;
  final String? hint;
  final int maxLines;
  final int? maxLength;
  final TextInputType? keyboardType;
  final bool obscureText;
  final bool enabled;
  final ValueChanged<String>? onSubmitted;
  final bool autofocus;
  final Iterable<String> autofillHints;

  @override
  Widget build(BuildContext context) => Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Text(
            label,
            style: TextStyle(
              color: Theme.of(context).colorScheme.onSurfaceVariant,
              fontSize: 12.5,
              fontWeight: FontWeight.w600,
            ),
          ),
          const SizedBox(height: 6),
          TextField(
            controller: controller,
            decoration: InputDecoration(
              hintText: hint,
              hintStyle: TextStyle(
                color: Theme.of(context).colorScheme.onSurfaceVariant,
              ),
            ),
            maxLines: maxLines == 1 ? null : maxLines,
            maxLength: maxLength,
            keyboardType: keyboardType,
            obscureText: obscureText,
            enabled: enabled,
            onSubmitted: onSubmitted,
            autofocus: autofocus,
            autofillHints: autofillHints.toList(),
          ),
        ],
      );
}

/// Small circular icon button overlaid on an avatar or guild icon, the way
/// Discord offers "change" directly on the image.
class SettingsImageOverlayButton extends StatelessWidget {
  const SettingsImageOverlayButton({
    super.key,
    required this.icon,
    required this.tooltip,
    required this.onPressed,
    this.size = 28,
  });

  final IconData icon;
  final String tooltip;
  final FutureOr<void> Function()? onPressed;
  final double size;

  @override
  Widget build(BuildContext context) => AsyncAction(
        onAction: onPressed,
        builder: (context, run, busy) => Material(
          color:
              Theme.of(context).colorScheme.surfaceDim.withValues(alpha: .86),
          borderRadius: BorderRadius.circular(size / 2),
          child: InkWell(
            onTap: run,
            customBorder: const CircleBorder(),
            child: Center(
              child: Padding(
                padding: EdgeInsets.all(size * .24),
                child: Tooltip(
                  message: tooltip,
                  child: busy
                      ? const ActionProgress()
                      : Icon(
                          icon,
                          size: size * .5,
                          color: Theme.of(context).colorScheme.onSurface,
                        ),
                ),
              ),
            ),
          ),
        ),
      );
}
