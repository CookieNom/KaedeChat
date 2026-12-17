import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:kaede_mobile/l10n/generated/app_localizations.dart';
import 'package:kaede_mobile/src/app/mobile_controller.dart';
import 'package:kaede_mobile/src/l10n/language_controller.dart';
import 'package:kaede_mobile/src/l10n/report_categories.dart';

Map<String, String> _otherTypes(AppLocalizations l) => {
      'user': l.reports_user,
      'bot': l.reports_bot,
      'application': l.reports_application,
      'guild': l.reports_guild,
      'instance': l.reports_instance,
      'invite': l.reports_invite,
    };

String reportTypeLabel(AppLocalizations l, String type) => switch (type) {
      'task' => l.reports_task,
      'forum_post' => l.reports_forum_post,
      _ => _otherTypes(l)[type] ?? type,
    };

Future<bool> showContentReport(
  BuildContext context, {
  String? type,
  String? reference,
  String? name,
}) async {
  final l = L10n.of(context);
  var target = type ?? 'user';
  var address = reference ?? '';
  var category = 'spam';
  var details = '';
  var busy = false;
  var failed = false;
  final success = await showDialog<bool>(
    context: context,
    barrierDismissible: false,
    builder: (dialog) => Consumer(
        builder: (context, ref, _) =>
            StatefulBuilder(builder: (context, update) {
              Future<void> submit() async {
                if (busy || address.trim().isEmpty) return;
                update(() {
                  busy = true;
                  failed = false;
                });
                try {
                  await ref
                      .read(mobileControllerProvider.notifier)
                      .repository
                      .reportContent(
                        type: target,
                        reference: address.trim(),
                        category: category,
                        details: details,
                      );
                  if (context.mounted) Navigator.pop(context, true);
                } on Object {
                  if (context.mounted) {
                    update(() {
                      busy = false;
                      failed = true;
                    });
                  }
                }
              }

              return PopScope(
                canPop: !busy,
                child: AlertDialog(
                  scrollable: true,
                  title: Text(switch (type) {
                    'task' => l.report_task,
                    'forum_post' => l.report_forum_post,
                    _ => l.report_other,
                  }),
                  content: Column(
                    mainAxisSize: MainAxisSize.min,
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      if (type == null) ...[
                        DropdownButtonFormField<String>(
                          isExpanded: true,
                          initialValue: target,
                          decoration: InputDecoration(labelText: l.report_type),
                          items: [
                            for (final entry in _otherTypes(l).entries)
                              DropdownMenuItem(
                                  value: entry.key, child: Text(entry.value))
                          ],
                          onChanged:
                              busy ? null : (v) => update(() => target = v!),
                        ),
                        TextField(
                            enabled: !busy,
                            maxLength: 320,
                            decoration:
                                InputDecoration(labelText: l.report_reference),
                            onChanged: (v) => update(() => address = v)),
                      ] else ...[
                        if (name != null)
                          Text(name,
                              style: Theme.of(context).textTheme.titleSmall),
                        const SizedBox(height: 8),
                        Text(type == 'task'
                            ? l.report_notice_task
                            : l.report_notice_forum_post),
                      ],
                      DropdownButtonFormField<String>(
                        isExpanded: true,
                        initialValue: category,
                        decoration:
                            InputDecoration(labelText: l.ui_reason_41314139),
                        items: [
                          for (final entry in reportCategories(l).entries)
                            DropdownMenuItem(
                                value: entry.key,
                                child: Text(entry.value,
                                    overflow: TextOverflow.ellipsis))
                        ],
                        onChanged:
                            busy ? null : (v) => update(() => category = v!),
                      ),
                      TextField(
                          enabled: !busy,
                          minLines: 2,
                          maxLines: 5,
                          maxLength: 2000,
                          decoration: InputDecoration(
                              labelText:
                                  l.ui_additional_details_optional_3fd8fff1),
                          onChanged: (v) => details = v),
                      if (failed)
                        Text(l.ui_could_not_submit_the_report_b7c750dc,
                            style: TextStyle(
                                color: Theme.of(context).colorScheme.error)),
                    ],
                  ),
                  actions: [
                    TextButton(
                        onPressed: busy ? null : () => Navigator.pop(context),
                        child: Text(l.ui_cancel_35afca3b)),
                    FilledButton(
                        onPressed:
                            busy || address.trim().isEmpty ? null : submit,
                        child: busy
                            ? const SizedBox.square(
                                dimension: 20,
                                child:
                                    CircularProgressIndicator(strokeWidth: 2))
                            : Text(l.ui_submit_report_6912cf41)),
                  ],
                ),
              );
            })),
  );
  if (success == true && context.mounted) {
    ScaffoldMessenger.of(context)
        .showSnackBar(SnackBar(content: Text(l.ui_report_submitted_7c567658)));
  }
  return success == true;
}
