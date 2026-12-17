import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:kaede_mobile/src/core/debug_log.dart';
import 'package:kaede_mobile/src/features/shared/action_feedback.dart';
import 'package:kaede_mobile/src/features/shared/settings_ui.dart';
import 'package:kaede_mobile/src/l10n/language_controller.dart';
import 'package:kaede_mobile/src/storage/local_database.dart';

class DebugSettings extends StatefulWidget {
  const DebugSettings(
      {super.key, required this.clearCache, this.database, this.account});
  final LocalDatabase? database;
  final String? account;
  final Future<void> Function() clearCache;

  @override
  State<DebugSettings> createState() => _DebugSettingsState();
}

class _DebugSettingsState extends State<DebugSettings> {
  bool _busy = false;
  bool _empty = false;
  ({int messages, int media})? _usage;

  @override
  void initState() {
    super.initState();
    unawaited(_refreshUsage());
  }

  Future<void> _refreshUsage() async {
    final account = widget.account;
    if (account == null) return;
    try {
      final usage = await widget.database?.cacheUsage(account);
      final empty = usage != null &&
          usage.messages == 0 &&
          usage.media == 0 &&
          await LocalDatabase.temporaryMedia().isEmpty;
      if (mounted && account == widget.account) {
        setState(() {
          _usage = usage;
          _empty = empty;
        });
      }
    } on Object {
      // The clear action is still available when storage cannot be queried.
    }
  }

  String _size(int bytes) => bytes > 0 && bytes < 52429
      ? '<0.1 MB'
      : '${(bytes / 1048576).toStringAsFixed(1)} MB';

  Future<int?> _customLimit(int current) async {
    final l10n = L10n.of(context);
    int? input = current > 0 ? current : null;
    return showDialog<int>(
      context: context,
      builder: (context) => StatefulBuilder(builder: (context, update) {
        final value = input;
        final valid = value != null &&
            value > 0 &&
            LocalDatabase.validMediaLimit(value) &&
            value != current;
        return AlertDialog(
          scrollable: true,
          title: Text(l10n.device_media_limit),
          content: TextFormField(
            autofocus: true,
            initialValue: input?.toString(),
            keyboardType: TextInputType.number,
            inputFormatters: [FilteringTextInputFormatter.digitsOnly],
            decoration: const InputDecoration(
                hintText: '1–${LocalDatabase.maximumMediaLimit}',
                suffixText: 'MB'),
            onChanged: (text) => update(() => input = int.tryParse(text)),
          ),
          actions: [
            TextButton(
                onPressed: () => Navigator.pop(context),
                child: Text(l10n.ui_cancel_35afca3b)),
            FilledButton(
                onPressed: valid ? () => Navigator.pop(context, value) : null,
                child: Text(l10n.ui_save_4d2d5d68)),
          ],
        );
      }),
    );
  }

  Widget _cacheChoice(LocalDatabase database, String account,
      {required bool age}) {
    final l10n = L10n.of(context);
    final title = age ? l10n.device_media_age : l10n.device_media_limit;
    final options = age ? LocalDatabase.mediaAges : LocalDatabase.mediaLimits;
    String label(int value) => age
        ? (value == 0
            ? l10n.ui_never_b2ff2b29
            : l10n.ui_value0_days_e87125e7('$value'))
        : switch (value) {
            LocalDatabase.automaticMediaLimit => l10n.ui_automatic_616a6784,
            0 => l10n.ui_off_2e1505ea,
            _ => '$value MB'
          };
    final current = age ? database.mediaDays : database.mediaLimit;
    return SettingsChoiceRow(
        title: title,
        value: '$current',
        display: label(current),
        onSelected: _busy
            ? null
            : (value) async {
                final chosen = await showSettingsChoiceSheet(context,
                    title: title,
                    choices: [
                      for (final option in options)
                        SettingsChoice('$option', label(option)),
                      if (!options.contains(current))
                        SettingsChoice('$current', label(current)),
                      if (!age)
                        SettingsChoice('custom', l10n.device_media_custom),
                    ],
                    selected: value);
                if (!mounted || chosen == null || chosen == value) return;
                final next = chosen == 'custom'
                    ? await _customLimit(current)
                    : int.parse(chosen);
                if (!mounted || next == null || next == current) return;
                await _run(() async {
                  await database.configureMedia(
                      account,
                      age ? database.mediaLimit : next,
                      age ? next : database.mediaDays);
                  await _refreshUsage();
                }, '');
              });
  }

  bool _clearing = false;

  Future<void> _run(Future<void> Function() action, String success) async {
    if (_busy) return;
    setState(() => _busy = true);
    try {
      await action();
      if (mounted && success.isNotEmpty) showActionFeedback(context, success);
    } on Object {
      if (mounted) {
        showActionFeedback(context, L10n.of(context).debug_action_failed,
            error: true);
      }
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    final database = widget.database;
    final account = widget.account;
    final usage = _usage;
    final log = DebugLog.instance;
    final l10n = L10n.of(context);
    return ListenableBuilder(
      listenable: log,
      builder: (context, _) => Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          SettingsSectionHeader(l10n.debug_section),
          if (database != null && account != null) ...[
            _cacheChoice(database, account, age: false),
            if (database.mediaLimit == LocalDatabase.automaticMediaLimit)
              SettingsInfo(
                  '${l10n.device_media_limit} · ${database.effectiveMediaBytes ~/ 1048576} MB\n${l10n.device_media_auto}'),
            if (database.mediaLimit != 0 && database.mediaReduced)
              SettingsInfo(database.mediaPaused
                  ? l10n.device_media_paused
                  : l10n.device_media_reduced),
            if (database.mediaLimit != 0)
              _cacheChoice(database, account, age: true),
          ],
          if (usage != null)
            SettingsInfo(
                '${l10n.device_cache_messages} ${_size(usage.messages)} · ${l10n.device_cache_files} ${_size(usage.media)}'),
          SettingsInfo(l10n.device_cache_help),
          ActionButton(
            kind: ActionButtonKind.outlined,
            icon: const Icon(Icons.delete_outline),
            label: Text(_clearing
                ? l10n.device_cache_clearing
                : l10n.device_cache_clear),
            onPressed: _busy || _empty
                ? null
                : () async {
                    if (_busy || _empty) return;
                    setState(() => _clearing = true);
                    try {
                      await _run(() async {
                        await widget.clearCache();
                        await _refreshUsage();
                      }, l10n.device_cache_done);
                    } finally {
                      if (mounted) setState(() => _clearing = false);
                    }
                  },
          ),
          SettingsSwitchRow(
            title: l10n.debug_logging,
            subtitle: l10n.debug_logging_description,
            value: log.enabled,
            onChanged:
                _busy ? null : (value) => _run(() => log.setEnabled(value), ''),
          ),
          if (log.enabled) ...[
            SettingsInfo(l10n.debug_logging_instructions),
            Wrap(
              spacing: 8,
              runSpacing: 8,
              children: [
                ActionButton(
                  kind: ActionButtonKind.outlined,
                  icon: const Icon(Icons.copy),
                  label: Text(l10n.debug_copy),
                  onPressed: _busy
                      ? null
                      : () => _run(() async {
                            final report = await log.export();
                            await Clipboard.setData(
                                ClipboardData(text: report));
                          }, l10n.push_diagnostics_copied),
                ),
                ActionButton(
                  kind: ActionButtonKind.outlined,
                  icon: const Icon(Icons.delete_outline),
                  label: Text(l10n.debug_clear),
                  onPressed:
                      _busy ? null : () => _run(log.clear, l10n.debug_cleared),
                ),
              ],
            ),
          ],
        ],
      ),
    );
  }
}
