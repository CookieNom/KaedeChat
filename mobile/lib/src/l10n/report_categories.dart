import 'package:kaede_mobile/l10n/generated/app_localizations.dart';

Map<String, String> reportCategories(AppLocalizations strings) => {
      'csam': strings.reports_csam,
      'spam': strings.reports_spam,
      'harassment': strings.reports_harassment,
      'hate': strings.reports_hate,
      'revenge_porn': strings.reports_revenge_porn,
      'unsolicited_sexual_content': strings.reports_unsolicited_sexual_content,
      'violence': strings.reports_violence,
      'self_harm': strings.reports_self_harm,
      'impersonation': strings.reports_impersonation,
      'privacy': strings.reports_privacy,
      'malware': strings.reports_malware,
      'illegal_content': strings.reports_illegal_content,
      'other': strings.reports_other,
    };

String reportCategoryLabel(AppLocalizations strings, String category) =>
    category == 'sexual_content'
        ? strings.reports_sexual_content
        : reportCategories(strings)[category] ?? category.replaceAll('_', ' ');

String reportStatusLabel(AppLocalizations l, String value) => switch (value) {
      'open' => l.reports_open,
      'submitted' => l.reports_submitted,
      'triaged' => l.reports_triaged,
      'in_review' => l.reports_in_review,
      'awaiting_remote' => l.reports_awaiting_remote,
      'needs_information' => l.reports_needs_information,
      'action_taken' => l.reports_action_taken,
      'closed_no_action' => l.reports_closed_no_action,
      'false_report' => l.reports_false_report,
      'duplicate' => l.reports_duplicate,
      'reopened' => l.reports_reopened,
      _ => value.replaceAll('_', ' '),
    };
