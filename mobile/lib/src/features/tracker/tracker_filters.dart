import 'package:flutter/material.dart';
import 'package:kaede_mobile/src/domain/models.dart';
import 'package:kaede_mobile/src/l10n/language_controller.dart';

enum TrackerSort {
  manual,
  urgent,
  low,
  soonest,
  latest,
  newest,
  oldest,
  title,
  creator,
  assignee
}

enum TrackerDue { any, overdue, today, week, dated, undated }

enum TrackerStatus { all, open, completed }

final class TrackerFilters {
  const TrackerFilters(
      {this.sort = TrackerSort.manual,
      this.query = '',
      this.priority = '',
      this.creator = '',
      this.assignee = '',
      this.status = TrackerStatus.all,
      this.due = TrackerDue.any});
  final TrackerSort sort;
  final String query, priority, creator, assignee;
  final TrackerStatus status;
  final TrackerDue due;

  bool get filtered =>
      query.isNotEmpty ||
      priority.isNotEmpty ||
      creator.isNotEmpty ||
      assignee.isNotEmpty ||
      status != TrackerStatus.all ||
      due != TrackerDue.any;
  bool get active => filtered || sort != TrackerSort.manual;

  List<TrackerTask> apply(List<TrackerTask> tasks, DateTime now) {
    final text = query.trim().toLowerCase();
    final local = now.toLocal();
    final start = DateTime(local.year, local.month, local.day);
    final end = DateTime(
        local.year, local.month, local.day + (due == TrackerDue.week ? 7 : 1));
    final matches = tasks.where((task) {
      if (priority.isNotEmpty && task.priority.name != priority) return false;
      if (creator.isNotEmpty && task.creator.ref.wire != creator) return false;
      if (assignee.isNotEmpty &&
          (task.assignee?.ref.wire ?? 'unassigned') != assignee) {
        return false;
      }
      if (status != TrackerStatus.all &&
          task.completed != (status == TrackerStatus.completed)) {
        return false;
      }
      final date = task.dueAt;
      final dateMatches = switch (due) {
        TrackerDue.any => true,
        TrackerDue.undated => date == null,
        TrackerDue.dated => date != null,
        TrackerDue.overdue =>
          date != null && !task.completed && date.isBefore(now),
        TrackerDue.today ||
        TrackerDue.week =>
          date != null && !date.isBefore(start) && date.isBefore(end),
      };
      if (!dateMatches) return false;
      return text.isEmpty ||
          [
            task.key,
            task.title,
            task.description,
            task.creator.name,
            task.creator.username,
            task.assignee?.name,
            task.assignee?.username
          ].whereType<String>().join(' ').toLowerCase().contains(text);
    }).toList();
    return matches..sort(_compare);
  }

  int _compare(TrackerTask a, TrackerTask b) {
    int compareNames(String? x, String? y) {
      if (x == null) return y == null ? 0 : 1;
      if (y == null) return -1;
      return x.toLowerCase().compareTo(y.toLowerCase());
    }

    int compareDates(DateTime? x, DateTime? y) {
      if (x == null) return y == null ? 0 : 1;
      if (y == null) return -1;
      return sort == TrackerSort.soonest ? x.compareTo(y) : y.compareTo(x);
    }

    final order = switch (sort) {
      TrackerSort.manual => 0,
      TrackerSort.urgent => b.priority.index.compareTo(a.priority.index),
      TrackerSort.low => a.priority.index.compareTo(b.priority.index),
      TrackerSort.soonest ||
      TrackerSort.latest =>
        compareDates(a.dueAt, b.dueAt),
      TrackerSort.newest => b.number.compareTo(a.number),
      TrackerSort.oldest => a.number.compareTo(b.number),
      TrackerSort.title => compareNames(a.title, b.title),
      TrackerSort.creator => compareNames(a.creator.name, b.creator.name),
      TrackerSort.assignee => compareNames(a.assignee?.name, b.assignee?.name),
    };
    return order == 0 ? a.position.compareTo(b.position) : order;
  }
}

final class TrackerFilterSheet extends StatefulWidget {
  const TrackerFilterSheet(
      {super.key, required this.initial, required this.tasks});
  final TrackerFilters initial;
  final List<TrackerTask> tasks;
  @override
  State<TrackerFilterSheet> createState() => _TrackerFilterSheetState();
}

final class _TrackerFilterSheetState extends State<TrackerFilterSheet> {
  late TrackerSort sort = widget.initial.sort;
  late TrackerStatus status = widget.initial.status;
  late TrackerDue due = widget.initial.due;
  late String query = widget.initial.query;
  late String priority = widget.initial.priority;
  late String creator = widget.initial.creator;
  late String assignee = widget.initial.assignee;

  Map<String, String> people(bool authors) {
    final t = L10n.of(context);
    final users = <String, String>{};
    for (final task in widget.tasks) {
      final user = authors ? task.creator : task.assignee;
      if (user != null) users[user.ref.wire] = '${user.name} · ${user.handle}';
    }
    final selected = authors ? creator : assignee;
    final sorted = users.entries.toList()
      ..sort((a, b) => a.value.toLowerCase().compareTo(b.value.toLowerCase()));
    return {
      '': authors ? t.tracker_authors : t.tracker_assignees,
      if (!authors) 'unassigned': t.ui_unassigned_36c5f782,
      if (selected.isNotEmpty &&
          selected != 'unassigned' &&
          !users.containsKey(selected))
        selected: t.tracker_missing,
      for (final entry in sorted) entry.key: entry.value,
    };
  }

  Widget field<T extends Object>(String label, T initial,
          Map<T, String> choices, ValueChanged<T> changed) =>
      Padding(
          padding: const EdgeInsets.only(top: 16),
          child: DropdownButtonFormField<T>(
            isExpanded: true,
            initialValue: initial,
            decoration: InputDecoration(labelText: label),
            items: [
              for (final entry in choices.entries)
                DropdownMenuItem<T>(
                    value: entry.key,
                    child: Text(entry.value, overflow: TextOverflow.ellipsis))
            ],
            onChanged: (value) {
              if (value != null) changed(value);
            },
          ));

  @override
  Widget build(BuildContext context) {
    final t = L10n.of(context);
    return SafeArea(
        child: SingleChildScrollView(
            padding: EdgeInsets.fromLTRB(
                20, 0, 20, 16 + MediaQuery.viewInsetsOf(context).bottom),
            child: Column(
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  Text(t.tracker_options,
                      style: Theme.of(context).textTheme.titleLarge),
                  const SizedBox(height: 16),
                  TextFormField(
                      initialValue: query,
                      decoration: InputDecoration(
                          labelText: t.tracker_search,
                          prefixIcon: const Icon(Icons.search)),
                      onChanged: (value) => query = value),
                  field(
                      t.tracker_sort,
                      sort,
                      {
                        TrackerSort.manual: t.tracker_manual,
                        TrackerSort.urgent: t.tracker_urgent,
                        TrackerSort.low: t.tracker_low,
                        TrackerSort.soonest: t.tracker_soonest,
                        TrackerSort.latest: t.tracker_latest,
                        TrackerSort.newest: t.tracker_newest,
                        TrackerSort.oldest: t.tracker_oldest,
                        TrackerSort.title: t.tracker_title,
                        TrackerSort.creator: t.tracker_creator,
                        TrackerSort.assignee: t.tracker_assignee,
                      },
                      (value) => sort = value),
                  field(
                      t.ui_priority_e68d9f29,
                      priority,
                      {
                        '': t.tracker_priorities,
                        'urgent': t.tracker_priority_urgent,
                        'high': t.tracker_priority_high,
                        'medium': t.tracker_priority_medium,
                        'low': t.tracker_priority_low,
                        'none': t.tracker_priority_none,
                      },
                      (value) => priority = value),
                  field(t.tracker_author, creator, people(true),
                      (value) => creator = value),
                  field(t.ui_assignee_2a64a64a, assignee, people(false),
                      (value) => assignee = value),
                  field(
                      t.tracker_date,
                      due,
                      {
                        TrackerDue.any: t.tracker_any,
                        TrackerDue.overdue: t.tracker_overdue,
                        TrackerDue.today: t.tracker_today,
                        TrackerDue.week: t.tracker_week,
                        TrackerDue.dated: t.tracker_dated,
                        TrackerDue.undated: t.tracker_undated,
                      },
                      (value) => due = value),
                  field(
                      t.tracker_status,
                      status,
                      {
                        TrackerStatus.all: t.tracker_all,
                        TrackerStatus.open: t.tracker_open,
                        TrackerStatus.completed: t.tracker_completed
                      },
                      (value) => status = value),
                  const SizedBox(height: 16),
                  FilledButton(
                      onPressed: () => Navigator.pop(
                          context,
                          TrackerFilters(
                              sort: sort,
                              query: query.trim(),
                              priority: priority,
                              creator: creator,
                              assignee: assignee,
                              status: status,
                              due: due)),
                      child: Text(t.ui_apply_ca77bbdb)),
                  if (widget.initial.active)
                    TextButton(
                        onPressed: () =>
                            Navigator.pop(context, const TrackerFilters()),
                        child: Text(t.tracker_reset)),
                ])));
  }
}
