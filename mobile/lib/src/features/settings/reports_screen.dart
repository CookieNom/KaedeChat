import 'dart:async';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:intl/intl.dart';
import 'package:kaede_mobile/src/app/mobile_controller.dart';
import 'package:kaede_mobile/src/core/errors.dart';
import 'package:kaede_mobile/src/features/shared/action_feedback.dart';
import 'package:kaede_mobile/src/features/shared/content_report.dart';
import 'package:kaede_mobile/src/features/shared/profile_editor.dart'
    show BioText;
import 'package:kaede_mobile/src/l10n/language_controller.dart';
import 'package:kaede_mobile/src/l10n/report_categories.dart';
import 'package:kaede_mobile/src/theme/kaede_theme.dart';

final class MyReportsScreen extends ConsumerStatefulWidget {
  const MyReportsScreen({super.key});

  @override
  ConsumerState<MyReportsScreen> createState() => _MyReportsScreenState();
}

final class _MyReportsScreenState extends ConsumerState<MyReportsScreen> {
  List<Map<String, Object?>> _reports = const [];
  Object? _error;
  var _loading = false;

  @override
  void initState() {
    super.initState();
    unawaited(_load());
  }

  Future<void> _load() async {
    if (_loading) return;
    setState(() => _loading = true);
    try {
      final reports = await ref
          .read(mobileControllerProvider.notifier)
          .repository
          .myReports();
      if (mounted) {
        setState(() {
          _reports = reports;
          _error = null;
          _loading = false;
        });
      }
    } on Object catch (error) {
      if (mounted) {
        setState(() {
          _error = error;
          _loading = false;
        });
      }
    }
  }

  @override
  Widget build(BuildContext context) => Scaffold(
        appBar: AppBar(title: Text(L10n.of(context).ui_my_reports_78d941fc)),
        body: RefreshIndicator(
          onRefresh: _load,
          child: ListView(
            padding: EdgeInsets.fromLTRB(16, 12, 16, 32),
            children: [
              Text(
                L10n.of(context)
                    .ui_reports_go_to_your_home_instance_s_trust_safe_c190412f,
                style: TextStyle(color: context.kaede.muted, height: 1.4),
              ),
              SizedBox(height: 16),
              OutlinedButton.icon(
                icon: const Icon(Icons.flag_outlined),
                label: Text(L10n.of(context).report_other),
                onPressed: _loading
                    ? null
                    : () async {
                        if (await showContentReport(context) && mounted) {
                          await _load();
                        }
                      },
              ),
              const SizedBox(height: 12),
              if (_loading)
                Center(child: CircularProgressIndicator())
              else if (_error case final error?)
                _ReportsNotice(
                  text: userFacingError(error,
                      summary: L10n.of(context)
                          .ui_could_not_load_your_reports_ca3024c3),
                  onRetry: _load,
                )
              else if (_reports.isEmpty)
                const _ReportsEmpty()
              else
                for (final report in _reports)
                  _ReportCard(report, key: ValueKey(report['id'])),
            ],
          ),
        ),
      );
}

final class _ReportCard extends StatelessWidget {
  const _ReportCard(this.report, {super.key});
  final Map<String, Object?> report;

  @override
  Widget build(BuildContext context) {
    final created =
        DateTime.tryParse('${report['created_at'] ?? ''}')?.toLocal();
    final strings = L10n.of(context);
    final note = (report['description'] as String?)?.trim();
    final colors = context.kaede;
    return Card(
      margin: EdgeInsets.only(bottom: 14),
      clipBehavior: Clip.antiAlias,
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          Padding(
            padding: EdgeInsets.all(16),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Wrap(
                  alignment: WrapAlignment.spaceBetween,
                  crossAxisAlignment: WrapCrossAlignment.center,
                  spacing: 10,
                  runSpacing: 6,
                  children: [
                    Text(
                      reportCategoryLabel(
                          strings, report['category'].toString()),
                      style:
                          TextStyle(fontWeight: FontWeight.w700, fontSize: 17),
                    ),
                    _StatusPill('${report['status'] ?? 'submitted'}'),
                  ],
                ),
                if (report['subject_handle'] case final String handle) ...[
                  const SizedBox(height: 8),
                  Text.rich(TextSpan(
                    text: '${strings.reports_reported_user} ',
                    style: TextStyle(color: colors.textSoft),
                    children: [
                      TextSpan(
                        text: handle,
                        style: TextStyle(
                            color: colors.text, fontWeight: FontWeight.w600),
                      ),
                    ],
                  )),
                ],
                if (created != null) ...[
                  SizedBox(height: 6),
                  Text(
                      strings.ui_submitted_value0_0046881b(
                          DateFormat.yMMMd().add_jm().format(created)),
                      style: TextStyle(color: colors.muted, fontSize: 13)),
                ],
                if (report['delivery'] == 'local_only') ...[
                  const SizedBox(height: 6),
                  Text(strings.reports_local_only,
                      style: TextStyle(color: colors.muted, fontSize: 13)),
                ],
                if (report['target_type'] != 'message' &&
                    !(report['target_type'] == 'user' &&
                        report['subject_handle'] != null))
                  Text(
                      "${reportTypeLabel(strings, report['target_type'].toString())} · ${report['target_ref']}",
                      style: TextStyle(color: colors.muted, fontSize: 13)),
                if (note != null && note.isNotEmpty) ...[
                  SizedBox(height: 14),
                  Text(strings.reports_your_note,
                      style:
                          TextStyle(fontSize: 13, fontWeight: FontWeight.w600)),
                  SizedBox(height: 4),
                  Text(note,
                      style: TextStyle(color: colors.textSoft, height: 1.4)),
                ],
              ],
            ),
          ),
          if (report['has_message'] == true)
            _MessagePreview(report['id'].toString()),
        ],
      ),
    );
  }
}

final class _MessagePreview extends ConsumerStatefulWidget {
  const _MessagePreview(this.reportId);
  final String reportId;

  @override
  ConsumerState<_MessagePreview> createState() => _MessagePreviewState();
}

final class _MessagePreviewState extends ConsumerState<_MessagePreview> {
  Future<({String content, List<String> images})>? _message;

  void _load() {
    final repository = ref.read(mobileControllerProvider.notifier).repository;
    setState(() => _message = repository.reportedMessage(widget.reportId));
  }

  @override
  Widget build(BuildContext context) {
    final strings = L10n.of(context);
    final colors = context.kaede;
    final expanded = _message != null;
    return Material(
      color: colors.raised,
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          Semantics(
            expanded: expanded,
            child: ListTile(
              leading: Icon(Icons.chat_bubble_outline_rounded, size: 19),
              iconColor: colors.coral,
              textColor: colors.coral,
              title: Text(
                  expanded
                      ? strings.reports_hide_message
                      : strings.reports_show_message,
                  style: TextStyle(fontWeight: FontWeight.w600, fontSize: 14)),
              trailing:
                  Icon(expanded ? Icons.expand_more : Icons.chevron_right),
              onTap: expanded ? () => setState(() => _message = null) : _load,
            ),
          ),
          if (expanded)
            Padding(
              padding: EdgeInsets.fromLTRB(16, 0, 16, 16),
              child: FutureBuilder<({String content, List<String> images})>(
                future: _message,
                builder: (context, snapshot) {
                  if (snapshot.connectionState != ConnectionState.done) {
                    return LinearProgressIndicator();
                  }
                  if (snapshot.hasError) {
                    return Column(children: [
                      Text(strings.reports_message_error),
                      ActionButton(
                          kind: ActionButtonKind.text,
                          onPressed: _load,
                          child: Text(strings.ui_retry_8036af59)),
                    ]);
                  }
                  final preview = snapshot.requireData;
                  return Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    spacing: 10,
                    children: [
                      if (preview.content.isNotEmpty)
                        BioText(
                          preview.content,
                          viewerHome: ref
                              .read(mobileControllerProvider)
                              .user
                              ?.ref
                              .domain,
                        ),
                      for (final url in preview.images)
                        ClipRRect(
                          borderRadius: BorderRadius.circular(8),
                          child: ConstrainedBox(
                            constraints: const BoxConstraints(maxHeight: 360),
                            child: Image.network(
                              url,
                              fit: BoxFit.contain,
                              semanticLabel: strings.reports_image,
                              errorBuilder: (_, __, ___) => Text(
                                strings
                                    .ui_could_not_load_this_report_attachment_29c41078,
                              ),
                            ),
                          ),
                        ),
                    ],
                  );
                },
              ),
            ),
        ],
      ),
    );
  }
}

final class _StatusPill extends StatelessWidget {
  const _StatusPill(this.status);
  final String status;
  @override
  Widget build(BuildContext context) => Container(
        padding: EdgeInsets.symmetric(horizontal: 8, vertical: 4),
        decoration: BoxDecoration(
          color: switch (status) {
            'action_taken' => context.kaede.mintSoft,
            'triaged' ||
            'in_review' ||
            'awaiting_remote' =>
              context.kaede.purpleSoft,
            _ => context.kaede.raised,
          },
          borderRadius: BorderRadius.circular(99),
        ),
        child: Text(reportStatusLabel(L10n.of(context), status),
            style: TextStyle(
                color: context.kaede.text,
                fontSize: 12,
                fontWeight: FontWeight.w600)),
      );
}

final class _ReportsNotice extends StatelessWidget {
  const _ReportsNotice({required this.text, required this.onRetry});
  final String text;
  final Future<void> Function() onRetry;
  @override
  Widget build(BuildContext context) => Card(
        child: ActionTile(
          leading: Icon(Icons.error_outline_rounded),
          title: Text(text),
          trailing: ActionButton(
              kind: ActionButtonKind.text,
              onPressed: onRetry,
              child: Text(L10n.of(context).ui_retry_8036af59)),
        ),
      );
}

final class _ReportsEmpty extends StatelessWidget {
  const _ReportsEmpty();
  @override
  Widget build(BuildContext context) => Card(
        child: Padding(
          padding: EdgeInsets.all(24),
          child: Column(children: [
            Icon(Icons.flag_outlined, size: 34, color: context.kaede.muted),
            SizedBox(height: 8),
            Text(L10n.of(context).ui_no_reports_c2c3799d,
                style: TextStyle(fontWeight: FontWeight.w700)),
            SizedBox(height: 4),
            Text(
                L10n.of(context)
                    .ui_reports_submitted_from_a_message_menu_will_ap_57101117,
                textAlign: TextAlign.center,
                style: TextStyle(color: context.kaede.muted)),
          ]),
        ),
      );
}
