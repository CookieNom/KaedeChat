import 'dart:async';
import 'dart:convert';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:intl/intl.dart';
import 'package:kaede_mobile/src/api/kaede_repository.dart';
import 'package:kaede_mobile/src/app/mobile_controller.dart';
import 'package:kaede_mobile/src/core/errors.dart';
import 'package:kaede_mobile/src/core/refs.dart';
import 'package:kaede_mobile/src/domain/models.dart';
import 'package:kaede_mobile/src/features/shared/action_feedback.dart';
import 'package:kaede_mobile/src/features/shared/content_report.dart';
import 'package:kaede_mobile/src/features/shared/remote_media.dart';
import 'package:kaede_mobile/src/gateway/gateway_client.dart';
import 'package:kaede_mobile/src/l10n/language_controller.dart';
import 'package:kaede_mobile/src/theme/kaede_theme.dart';
import 'package:uuid/uuid.dart';

import 'tracker_custom_fields.dart';
import 'tracker_field_settings.dart';
import 'tracker_filters.dart';

const _trackerEvents = <String>{
  'CHANNEL_ACCESS_REVOKED',
  'CHANNEL_PERMISSION_UPDATE',
  'TRACKER_BOARD_UPDATE',
  'TRACKER_LANE_CREATE',
  'TRACKER_LANE_UPDATE',
  'TRACKER_LANE_DELETE',
  'TRACKER_TASK_CREATE',
  'TRACKER_TASK_UPDATE',
  'TRACKER_TASK_DELETE',
};

// Reconnecting refreshes the board without discarding an open task or draft.
bool trackerGatewayEventInvalidatesOpenEditors(GatewayEvent event) => const {
      'CHANNEL_ACCESS_REVOKED',
      'CHANNEL_PERMISSION_UPDATE',
    }.contains(event.name);

bool trackerRefreshMustDiscardBoard(Object error) =>
    error is KaedeException &&
    (error.status == 401 || error.status == 403 || error.status == 404);

bool trackerTaskCanEdit(
  TrackerBoard board,
  TrackerTask task,
  EntityRef? actor,
) {
  if (board.allows(TrackerPermission.manageTasks)) return true;
  if (!board.allows(TrackerPermission.editOwnTasks) || actor == null) {
    return false;
  }
  return task.creator.ref == actor || task.assignee?.ref == actor;
}

bool trackerTaskCanAssign(
  TrackerBoard board,
  TrackerTask task,
  EntityRef? actor,
) =>
    board.allows(TrackerPermission.assignTasks) ||
    (actor != null && (task.assignee == null || task.assignee?.ref == actor));

bool trackerTaskCanOpenEditor(
  TrackerBoard board,
  TrackerTask task,
  EntityRef? actor,
) =>
    trackerTaskCanEdit(board, task, actor) ||
    trackerTaskCanAssign(board, task, actor);

bool trackerLaneCanDelete(TrackerBoard board, TrackerLane lane) =>
    board.lanes.length > 1 && board.tasksFor(lane).isEmpty;

bool trackerGatewayEventMatchesChannel(
  GatewayEvent event,
  EntityRef channel,
) {
  if (!_trackerEvents.contains(event.name)) return false;
  final id = '${event.data['channel_id'] ?? ''}';
  final domain = '${event.data['channel_domain'] ?? ''}';
  return id == channel.id.value && domain == channel.domain.value;
}

String trackerPriorityLabel(TrackerPriority priority) => switch (priority) {
      TrackerPriority.none => 'No priority',
      TrackerPriority.low => 'Low',
      TrackerPriority.medium => 'Medium',
      TrackerPriority.high => 'High',
      TrackerPriority.urgent => 'Urgent',
    };

final class TrackerChannelView extends ConsumerStatefulWidget {
  const TrackerChannelView({super.key, required this.channel});

  final KaedeChannel channel;

  @override
  ConsumerState<TrackerChannelView> createState() => _TrackerChannelViewState();
}

final class _TrackerChannelViewState extends ConsumerState<TrackerChannelView> {
  TrackerBoard? _board;
  TrackerFilters _filters = const TrackerFilters();
  Timer? _dateRefresh;

  StreamSubscription<GatewayEvent>? _gatewaySubscription;
  Timer? _gatewayRefresh;
  String? _error;
  var _loading = true;
  var _mutating = false;
  var _requestGeneration = 0;
  var _trackerOverlayGeneration = 0;
  var _trackerOverlayOpen = false;
  Route<dynamic>? _trackerOverlayRoute;
  NavigatorState? _trackerOverlayNavigator;
  final Set<EntityRef> _collapsed = <EntityRef>{};

  KaedeRepository get _repository =>
      ref.read(mobileControllerProvider.notifier).repository;

  void _setFilters(TrackerFilters value) {
    _dateRefresh?.cancel();
    if (const {TrackerDue.today, TrackerDue.week, TrackerDue.overdue}
        .contains(value.due)) {
      _dateRefresh =
          Timer.periodic(const Duration(seconds: 30), (_) => setState(() {}));
    }
    setState(() => _filters = value);
  }

  Future<void> _chooseFilters() async {
    final board = _board;
    if (board == null || _trackerOverlayOpen) return;
    final channel = widget.channel.ref;
    final selected = await _showTrackerOverlay<TrackerFilters>(
      show: (builder) => showModalBottomSheet<TrackerFilters>(
          context: context,
          isScrollControlled: true,
          useSafeArea: true,
          showDragHandle: true,
          builder: builder),
      builder: (_) => TrackerFilterSheet(initial: _filters, tasks: board.tasks),
    );
    if (mounted && channel == widget.channel.ref && selected != null) {
      _setFilters(selected);
    }
  }

  @override
  void initState() {
    super.initState();
    final controller = ref.read(mobileControllerProvider.notifier);
    _gatewaySubscription = controller.gateway.events.listen(_onGatewayEvent);
    unawaited(_load());
  }

  @override
  void didUpdateWidget(covariant TrackerChannelView oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (oldWidget.channel.ref != widget.channel.ref) {
      _dismissTrackerOverlay();
      _board = null;
      _error = null;
      _collapsed.clear();
      _dateRefresh?.cancel();
      _filters = const TrackerFilters();
      _loading = true;
      unawaited(_load());
    }
  }

  @override
  void dispose() {
    _dateRefresh?.cancel();
    _dismissTrackerOverlay(defer: true);
    _requestGeneration += 1;
    _gatewayRefresh?.cancel();
    unawaited(_gatewaySubscription?.cancel());
    super.dispose();
  }

  void _onGatewayEvent(GatewayEvent event) {
    final resync = const {
      'READY',
      'RESUMED',
      'INVALID_SESSION',
      'GATEWAY_SEQUENCE_GAP',
    }.contains(event.name);
    if (!resync &&
        !trackerGatewayEventMatchesChannel(event, widget.channel.ref)) {
      return;
    }
    if (trackerGatewayEventInvalidatesOpenEditors(event)) {
      _dismissTrackerOverlay();
    }
    _gatewayRefresh?.cancel();
    _gatewayRefresh = Timer(Duration(milliseconds: 180), () {
      if (mounted) unawaited(_load(background: true));
    });
  }

  Future<T?> _showTrackerOverlay<T>({
    required Future<T?> Function(WidgetBuilder builder) show,
    required WidgetBuilder builder,
  }) async {
    final generation = ++_trackerOverlayGeneration;
    _trackerOverlayOpen = true;
    _trackerOverlayNavigator = Navigator.of(context);
    try {
      return await show((overlayContext) {
        if (_trackerOverlayOpen && generation == _trackerOverlayGeneration) {
          _trackerOverlayRoute = ModalRoute.of(overlayContext);
          _trackerOverlayNavigator = Navigator.of(overlayContext);
        }
        return builder(overlayContext);
      });
    } finally {
      if (generation == _trackerOverlayGeneration) {
        _trackerOverlayOpen = false;
        _trackerOverlayRoute = null;
        _trackerOverlayNavigator = null;
      }
    }
  }

  void _dismissTrackerOverlay({bool defer = false}) {
    if (!_trackerOverlayOpen) return;
    final route = _trackerOverlayRoute;
    final navigator = _trackerOverlayNavigator;
    _trackerOverlayOpen = false;
    _trackerOverlayRoute = null;
    _trackerOverlayNavigator = null;
    _trackerOverlayGeneration += 1;

    void closeOwnedRoute() {
      if (navigator == null || !navigator.mounted) return;
      if (route != null && route.isActive) {
        // Close transient routes opened from the editor (for example, its date
        // picker) before removing the owned route itself.
        navigator.popUntil((candidate) => identical(candidate, route));
        if (route.isActive) navigator.removeRoute(route);
        return;
      }

      // Modal helpers push synchronously but may not have built their child
      // yet. In that narrow window the owned route is still topmost.
      unawaited(navigator.maybePop());
    }

    if (defer) {
      WidgetsBinding.instance.addPostFrameCallback((_) => closeOwnedRoute());
    } else {
      closeOwnedRoute();
    }
  }

  Future<void> _load({bool background = false}) async {
    final generation = ++_requestGeneration;
    if (!background && _board == null && mounted) {
      setState(() {
        _loading = true;
        _error = null;
      });
    }
    try {
      final board = await _repository.trackerBoard(widget.channel.ref);
      if (!mounted || generation != _requestGeneration) return;
      setState(() {
        _board = board;
        _loading = false;
        _error = null;
        _collapsed.removeWhere(
          (lane) => !board.lanes.any((candidate) => candidate.ref == lane),
        );
      });
    } on Object catch (error) {
      if (!mounted || generation != _requestGeneration) return;
      setState(() {
        _loading = false;
        _error = userFacingError(error,
            summary: L10n.of(context).ui_could_not_load_this_tracker_14b8eb07);
        // Never leave tracker contents visible after access is revoked. For a
        // transient background failure, retain the last board but show the
        // persistent retry banner so stale data is not presented as current.
        if (trackerRefreshMustDiscardBoard(error)) {
          _board = null;
          _dismissTrackerOverlay();
        }
      });
    }
  }

  Future<void> _mutate(
    String failureSummary,
    Future<void> Function() mutation, {
    String? success,
    Future<void> Function()? retry,
  }) async {
    if (_mutating) return;
    setState(() => _mutating = true);
    try {
      await mutation();
      await _load(background: true);
      if (mounted && success != null) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(content: Text(success)),
        );
      }
    } on Object catch (error) {
      final conflict = error is KaedeException &&
          (error.status == 412 || error.status == 428);
      if (conflict) await _load(background: true);
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(SnackBar(
          content: Text(conflict
              ? L10n.of(context)
                  .ui_this_tracker_changed_on_another_client_it_has_0672e03b
              : userFacingError(error, summary: failureSummary)),
          backgroundColor: context.kaede.dangerSoft,
          action: retry == null
              ? null
              : SnackBarAction(
                  label: L10n.of(context).ui_retry_8036af59,
                  onPressed: () => unawaited(retry()),
                ),
        ));
      }
    } finally {
      if (mounted) setState(() => _mutating = false);
    }
  }

  Future<void> _createTask([TrackerLane? initialLane]) async {
    final board = _board;
    if (board == null || board.lanes.isEmpty) return;
    final state = ref.read(mobileControllerProvider);
    final draft = await _showTrackerOverlay<TrackerTaskDraft>(
      show: (builder) => showModalBottomSheet<TrackerTaskDraft>(
        context: context,
        isScrollControlled: true,
        useSafeArea: true,
        showDragHandle: true,
        builder: builder,
      ),
      builder: (_) => TrackerTaskEditorSheet(
        lanes: board.lanes,
        initialLane: initialLane ?? board.lanes.first,
        actor: state.user,
        members: state.activeGuildMembers,
        canAssignOthers: board.allows(TrackerPermission.assignTasks),
        fields: board.customFields,
        channel: widget.channel.ref,
        guild: widget.channel.guildRef,
        channels: state.activeGuild?.channels ?? const [],
        repository: _repository,
        onSave: (draft) async {
          await _repository.createTrackerTask(widget.channel.ref,
              lane: draft.lane,
              title: draft.title,
              description: draft.description,
              priority: draft.priority,
              dueAt: draft.dueAt,
              assignee: draft.assignee,
              clientNonce: draft.clientNonce,
              customValues: draft.customValues);
        },
      ),
    );
    if (draft != null) {
      if (mounted) showActionFeedback(context, 'Task saved.');
      await _load(background: true);
    }
  }

  Future<void> _editTask(TrackerTask task) async {
    final board = _board;
    if (board == null) return;
    final state = ref.read(mobileControllerProvider);
    final canEditDetails = trackerTaskCanEdit(board, task, state.user?.ref);
    if (!canEditDetails &&
        !trackerTaskCanAssign(board, task, state.user?.ref)) {
      return;
    }
    final lane = board.lanes
        .where((candidate) => candidate.ref == task.laneRef)
        .firstOrNull;
    if (lane == null) return;
    var savedTask = task;
    final draft = await _showTrackerOverlay<TrackerTaskDraft>(
      show: (builder) => showModalBottomSheet<TrackerTaskDraft>(
        context: context,
        isScrollControlled: true,
        useSafeArea: true,
        showDragHandle: true,
        builder: builder,
      ),
      builder: (_) => TrackerTaskEditorSheet(
        lanes: board.lanes,
        initialLane: lane,
        task: task,
        actor: state.user,
        members: state.activeGuildMembers,
        canAssignOthers: board.allows(TrackerPermission.assignTasks),
        canEditDetails: canEditDetails,
        fields: board.customFields,
        channel: widget.channel.ref,
        guild: widget.channel.guildRef,
        channels: state.activeGuild?.channels ?? const [],
        repository: _repository,
        onReload: () async {
          final latest = await _repository.trackerBoard(widget.channel.ref);
          savedTask = latest.tasks.firstWhere((t) => t.ref == task.ref,
              orElse: () => throw const UserInputException(
                  'This task no longer exists.'));
          return latest;
        },
        onSave: (draft) async {
          savedTask = await _repository.updateTrackerTask(
              widget.channel.ref, savedTask.ref, savedTask.version,
              title: canEditDetails ? draft.title : null,
              description: canEditDetails ? draft.description : null,
              clearDescription: canEditDetails && draft.description == null,
              priority: canEditDetails ? draft.priority : null,
              dueAt: canEditDetails ? draft.dueAt : null,
              clearDueAt: canEditDetails && draft.dueAt == null,
              assignee: draft.assignee,
              clearAssignee: draft.assignee == null,
              customValues: canEditDetails ? draft.customValues : null);
          if (canEditDetails && draft.lane != savedTask.laneRef) {
            try {
              savedTask = await _repository.moveTrackerTask(
                  widget.channel.ref, savedTask.ref, savedTask.version,
                  lane: draft.lane,
                  position:
                      board.tasks.where((t) => t.laneRef == draft.lane).length);
            } on Object catch (e) {
              throw UserInputException(userFacingError(e,
                  summary:
                      'Details saved, but the lane could not be changed. Retry saving or reload the latest task'));
            }
          }
        },
      ),
    );
    if (draft != null) {
      if (mounted) showActionFeedback(context, 'Task saved.');
      await _load(background: true);
    }
  }

  Future<void> _moveTask(TrackerTask task) async {
    final board = _board;
    if (board == null) return;
    final state = ref.read(mobileControllerProvider);
    final canEdit = trackerTaskCanEdit(board, task, state.user?.ref);
    if (!canEdit && !board.allows(TrackerPermission.createTasks)) return;
    final target = await _showTrackerOverlay<TrackerTaskMoveDraft>(
      show: (builder) => showModalBottomSheet<TrackerTaskMoveDraft>(
        context: context,
        useSafeArea: true,
        showDragHandle: true,
        isScrollControlled: true,
        builder: builder,
      ),
      builder: (sheetContext) => TrackerTaskMoveSheet(
        task: task,
        lanes: canEdit
            ? board.lanes
            : board.lanes.where((lane) => lane.ref == task.laneRef).toList(),
        tasks: board.tasks,
      ),
    );
    if (target != null) await _applyTaskMove(task, target);
  }

  Future<void> _applyTaskMove(
      TrackerTask task, TrackerTaskMoveDraft target) async {
    if (task.channelRef != widget.channel.ref ||
        (target.lane == task.laneRef && target.position == task.position)) {
      return;
    }
    await _mutate('Could not move the task', () async {
      await _repository.moveTrackerTask(
        widget.channel.ref,
        task.ref,
        task.version,
        lane: target.lane,
        position: target.position,
      );
    }, success: 'Task moved');
  }

  Future<void> _viewTask(TrackerTask task) async {
    final board = _board;
    if (board == null) return;
    final lane = board.lanes
        .where((candidate) => candidate.ref == task.laneRef)
        .firstOrNull;
    if (lane == null) return;
    final actor = ref.read(mobileControllerProvider).user?.ref;
    final canEdit = trackerTaskCanEdit(board, task, actor);
    final shouldEdit = await _showTrackerOverlay<bool>(
      show: (builder) => showModalBottomSheet<bool>(
        context: context,
        useSafeArea: true,
        isScrollControlled: true,
        showDragHandle: true,
        builder: builder,
      ),
      builder: (_) => TrackerTaskDetailsSheet(
        task: task,
        lane: lane,
        canEdit: canEdit || trackerTaskCanAssign(board, task, actor),
        assignmentOnly: !canEdit,
        customFields: TrackerCustomFields(
            fields: board.customFields,
            values: task.customValues,
            channel: widget.channel.ref,
            guild: widget.channel.guildRef,
            repository: _repository,
            channels:
                ref.read(mobileControllerProvider).activeGuild?.channels ??
                    const [],
            members: ref.read(mobileControllerProvider).activeGuildMembers,
            actor: ref.read(mobileControllerProvider).user),
      ),
    );
    if (shouldEdit == true && mounted) {
      final latest = _board?.tasks
          .where((candidate) => candidate.ref == task.ref)
          .firstOrNull;
      if (latest != null) await _editTask(latest);
    }
  }

  Future<void> _toggleCompleted(TrackerTask task) async {
    final board = _board;
    if (board == null) return;
    final target = board.lanes
        .where((lane) => lane.completed != task.completed)
        .firstOrNull;
    if (target == null) {
      ScaffoldMessenger.of(context).showSnackBar(SnackBar(
        content: Text(L10n.of(context)
            .ui_add_both_an_active_lane_and_a_completed_lane__3b09a703),
      ));
      return;
    }
    await _mutate(
      task.completed
          ? 'Could not reopen the task'
          : 'Could not complete the task',
      () async {
        await _repository.moveTrackerTask(
          widget.channel.ref,
          task.ref,
          task.version,
          lane: target.ref,
          position: board.tasksFor(target).length,
        );
      },
      success: task.completed ? 'Task reopened' : 'Task completed',
    );
  }

  Future<void> _deleteTask(TrackerTask task) async {
    final confirmed = await _confirm(
      'Delete ${task.key}?',
      'This permanently removes “${task.title}”.',
      destructive: true,
    );
    if (!confirmed) return;
    await _mutate('Could not delete the task', () async {
      await _repository.deleteTrackerTask(
        widget.channel.ref,
        task.ref,
        task.version,
      );
    }, success: 'Task deleted');
  }

  Future<void> _editLane([TrackerLane? lane]) async {
    final board = _board;
    if (board == null) return;
    final draft = await _showTrackerOverlay<TrackerLaneDraft>(
      show: (builder) => showModalBottomSheet<TrackerLaneDraft>(
        context: context,
        isScrollControlled: true,
        useSafeArea: true,
        showDragHandle: true,
        builder: builder,
      ),
      builder: (_) => TrackerLaneEditorSheet(lane: lane),
    );
    if (draft == null) return;
    await _mutate(
      lane == null ? 'Could not create the lane' : 'Could not save the lane',
      () async {
        if (lane == null) {
          await _repository.createTrackerLane(
            widget.channel.ref,
            name: draft.name,
            color: draft.color,
            kind: draft.kind,
            completed: draft.completed,
          );
        } else {
          await _repository.updateTrackerLane(
            widget.channel.ref,
            lane.ref,
            lane.version,
            name: draft.name,
            color: draft.color,
            kind: draft.kind,
            completed: draft.completed,
          );
        }
      },
      success: lane == null ? 'Lane created' : 'Lane saved',
    );
  }

  Future<void> _moveLane(TrackerLane lane, int position) async {
    await _mutate('Could not reorder the lane', () async {
      await _repository.moveTrackerLane(
        widget.channel.ref,
        lane.ref,
        lane.version,
        position,
      );
    });
  }

  Future<void> _deleteLane(TrackerLane lane) async {
    final board = _board;
    if (board == null) return;
    if (!trackerLaneCanDelete(board, lane)) {
      ScaffoldMessenger.of(context).showSnackBar(SnackBar(
        content: Text(board.lanes.length <= 1
            ? L10n.of(context).ui_a_tracker_must_keep_at_least_one_lane_94cc0f7a
            : L10n.of(context)
                .ui_move_or_delete_all_tasks_in_this_lane_first_71b3d442),
      ));
      return;
    }
    final confirmed = await _confirm(
      'Delete ${lane.name}?',
      'This permanently removes the lane.',
      destructive: true,
    );
    if (!confirmed) return;
    await _mutate('Could not delete the lane', () async {
      await _repository.deleteTrackerLane(
        widget.channel.ref,
        lane.ref,
        lane.version,
      );
    }, success: 'Lane deleted');
  }

  Future<void> _editBoard() async {
    final board = _board;
    if (board == null) return;
    await _showTrackerOverlay<bool>(
      show: (builder) => showModalBottomSheet<bool>(
          context: context,
          isScrollControlled: true,
          useSafeArea: true,
          showDragHandle: true,
          builder: builder),
      builder: (_) => TrackerFieldSettingsSheet(
          board: board, channel: widget.channel.ref, repository: _repository),
    );
    await _load(background: true);
  }

  Future<bool> _confirm(
    String title,
    String message, {
    bool destructive = false,
  }) async =>
      await _showTrackerOverlay<bool>(
        show: (builder) => showDialog<bool>(
          context: context,
          builder: builder,
        ),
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
              style: destructive
                  ? FilledButton.styleFrom(
                      backgroundColor: context.kaede.danger)
                  : null,
              onPressed: () => Navigator.pop(dialogContext, true),
              child: Text(destructive
                  ? L10n.of(context).ui_delete_5797ea6a
                  : L10n.of(context).ui_continue_ab43d664),
            ),
          ],
        ),
      ) ??
      false;

  @override
  Widget build(BuildContext context) {
    final board = _board;
    if (_loading && board == null) {
      return Center(
        child: Semantics(
          liveRegion: true,
          label: L10n.of(context).ui_loading_task_tracker_36db6b48,
          child: CircularProgressIndicator(),
        ),
      );
    }
    if (board == null) {
      return _TrackerFailure(
        message: _error ?? 'This tracker is unavailable.',
        retry: _load,
      );
    }
    final actor =
        ref.watch(mobileControllerProvider.select((state) => state.user?.ref));
    final canCreate = board.allows(TrackerPermission.createTasks);
    final canManage = board.allows(TrackerPermission.manageTracker);
    final matches = _filters.apply(board.tasks, DateTime.now());
    final groups = <EntityRef, List<TrackerTask>>{};
    for (final task in matches) {
      (groups[task.laneRef] ??= <TrackerTask>[]).add(task);
    }
    final lanes = board.lanes
        .where((lane) => !_filters.filtered || groups.containsKey(lane.ref))
        .toList();
    final t = L10n.of(context);
    return ColoredBox(
      color: context.kaede.canvas,
      child: Column(
        children: [
          _TrackerToolbar(
            title: widget.channel.name?.trim().isNotEmpty == true
                ? widget.channel.name!.trim()
                : L10n.of(context).ui_task_tracker_869b2138,
            taskCount: board.tasks.length,
            busy: _mutating,
            canCreate: canCreate,
            canManage: canManage,
            createTask: _createTask,
            createLane: () => _editLane(),
            settings: _editBoard,
            refresh: () => _load(),
          ),
          Padding(
              padding: const EdgeInsets.symmetric(horizontal: 12),
              child: Row(children: [
                Expanded(
                    child: OutlinedButton.icon(
                        onPressed: _mutating ? null : _chooseFilters,
                        icon: Icon(
                            _filters.active ? Icons.filter_alt : Icons.tune),
                        label: Text(_filters.active
                            ? '${t.tracker_options} · ${matches.length}/${board.tasks.length}'
                            : t.tracker_options))),
                if (_filters.active)
                  IconButton(
                      tooltip: t.tracker_reset,
                      onPressed: () => _setFilters(const TrackerFilters()),
                      icon: const Icon(Icons.clear)),
              ])),
          if (_error != null)
            MaterialBanner(
              content: Text(_error!),
              actions: [
                ActionButton(
                    kind: ActionButtonKind.text,
                    onPressed: _load,
                    child: Text(L10n.of(context).ui_retry_8036af59)),
              ],
            ),
          Expanded(
            child: RefreshIndicator(
              onRefresh: _load,
              child: board.lanes.isEmpty
                  ? ListView(
                      physics: AlwaysScrollableScrollPhysics(),
                      children: [
                        _TrackerEmpty(
                          icon: Icons.view_kanban_outlined,
                          title: L10n.of(context).ui_no_lanes_yet_b8f2b1bb,
                          message: canManage
                              ? L10n.of(context)
                                  .ui_create_a_lane_to_start_organizing_tasks_7e0c31ab
                              : L10n.of(context)
                                  .ui_a_tracker_manager_needs_to_create_the_first_l_4aee01c4,
                          action: canManage ? () => _editLane() : null,
                          actionLabel: 'Create lane',
                        ),
                      ],
                    )
                  : lanes.isEmpty
                      ? ListView(
                          physics: const AlwaysScrollableScrollPhysics(),
                          children: [
                              ListTile(
                                  title: Text(t.tracker_empty),
                                  subtitle: TextButton(
                                      onPressed: () => _setFilters(
                                          TrackerFilters(sort: _filters.sort)),
                                      child: Text(t.tracker_clear)))
                            ])
                      : ListView.builder(
                          key: PageStorageKey<String>(
                            'tracker-${widget.channel.ref.wire}',
                          ),
                          physics: AlwaysScrollableScrollPhysics(),
                          padding: EdgeInsets.fromLTRB(12, 10, 12, 100),
                          itemCount: lanes.length,
                          itemBuilder: (context, index) {
                            final lane = lanes[index];
                            final tasks =
                                groups[lane.ref] ?? const <TrackerTask>[];
                            final collapsed = _collapsed.contains(lane.ref);
                            return _TrackerLaneSection(
                              lane: lane,
                              tasks: tasks,
                              collapsed: collapsed,
                              canManage: canManage,
                              canDeleteLane: trackerLaneCanDelete(board, lane),
                              canCreate: canCreate,
                              busy: _mutating,
                              actor: actor,
                              board: board,
                              toggle: () => setState(() {
                                if (!_collapsed.add(lane.ref)) {
                                  _collapsed.remove(lane.ref);
                                }
                              }),
                              createTask: () => _createTask(lane),
                              editLane: () => _editLane(lane),
                              moveLaneUp: lanes.length == board.lanes.length &&
                                      index > 0
                                  ? () => _moveLane(lane, index - 1)
                                  : null,
                              moveLaneDown:
                                  lanes.length == board.lanes.length &&
                                          index + 1 < board.lanes.length
                                      ? () => _moveLane(lane, index + 1)
                                      : null,
                              deleteLane: () => _deleteLane(lane),
                              viewTask: _viewTask,
                              editTask: _editTask,
                              moveTask: _moveTask,
                              dropTask: (task) => _applyTaskMove(
                                  task,
                                  TrackerTaskMoveDraft(
                                      lane: lane.ref,
                                      position: board.tasksFor(lane).length)),
                              toggleTask: _toggleCompleted,
                              deleteTask: _deleteTask,
                            );
                          },
                        ),
            ),
          ),
        ],
      ),
    );
  }
}

final class _TrackerToolbar extends StatelessWidget {
  const _TrackerToolbar({
    required this.title,
    required this.taskCount,
    required this.busy,
    required this.canCreate,
    required this.canManage,
    required this.createTask,
    required this.createLane,
    required this.settings,
    required this.refresh,
  });

  final String title;
  final int taskCount;
  final bool busy;
  final bool canCreate;
  final bool canManage;
  final VoidCallback createTask;
  final VoidCallback createLane;
  final VoidCallback settings;
  final VoidCallback refresh;

  @override
  Widget build(BuildContext context) => Material(
        color: context.kaede.panel,
        child: SafeArea(
          bottom: false,
          child: Padding(
            padding: EdgeInsets.fromLTRB(16, 10, 8, 10),
            child: Row(
              children: [
                Icon(Icons.view_kanban_rounded, color: context.kaede.coral),
                SizedBox(width: 10),
                Expanded(
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Text(
                        title,
                        maxLines: 1,
                        overflow: TextOverflow.ellipsis,
                        style: Theme.of(context)
                            .textTheme
                            .titleLarge
                            ?.copyWith(fontWeight: FontWeight.w900),
                      ),
                      Text(
                        L10n.of(context).ui_value0_task_value1_20ef6df5(
                            (taskCount).toString(),
                            (taskCount == 1 ? '' : 's').toString()),
                        style: Theme.of(context).textTheme.bodySmall,
                      ),
                    ],
                  ),
                ),
                if (canCreate)
                  ActionButton(
                    key: ValueKey('tracker-create-task'),
                    onPressed: busy ? null : createTask,
                    icon: Icon(Icons.add_task_rounded, size: 19),
                    label: Text(L10n.of(context).ui_task_76ef3d8c),
                  ),
                PopupMenuButton<String>(
                  tooltip: L10n.of(context).ui_tracker_actions_4821a7b0,
                  enabled: !busy,
                  onSelected: (action) => switch (action) {
                    'lane' => createLane(),
                    'settings' => settings(),
                    _ => refresh(),
                  },
                  itemBuilder: (_) => [
                    PopupMenuItem(
                      value: 'refresh',
                      child: ListTile(
                        dense: true,
                        contentPadding: EdgeInsets.zero,
                        leading: Icon(Icons.refresh_rounded),
                        title: Text(L10n.of(context).ui_refresh_0815aad4),
                      ),
                    ),
                    if (canManage)
                      PopupMenuItem(
                        value: 'lane',
                        child: ListTile(
                          dense: true,
                          contentPadding: EdgeInsets.zero,
                          leading: Icon(Icons.view_week_outlined),
                          title: Text(L10n.of(context).ui_create_lane_250265ad),
                        ),
                      ),
                    if (canManage)
                      PopupMenuItem(
                        value: 'settings',
                        child: ListTile(
                          dense: true,
                          contentPadding: EdgeInsets.zero,
                          leading: Icon(Icons.settings_outlined),
                          title: Text(
                              L10n.of(context).ui_tracker_settings_1b415d9c),
                        ),
                      ),
                  ],
                ),
              ],
            ),
          ),
        ),
      );
}

final class _TrackerLaneSection extends StatelessWidget {
  const _TrackerLaneSection({
    required this.lane,
    required this.tasks,
    required this.collapsed,
    required this.canManage,
    required this.canDeleteLane,
    required this.canCreate,
    required this.busy,
    required this.actor,
    required this.board,
    required this.toggle,
    required this.createTask,
    required this.editLane,
    required this.moveLaneUp,
    required this.moveLaneDown,
    required this.deleteLane,
    required this.viewTask,
    required this.editTask,
    required this.moveTask,
    required this.dropTask,
    required this.toggleTask,
    required this.deleteTask,
  });

  final TrackerLane lane;
  final List<TrackerTask> tasks;
  final bool collapsed;
  final bool canManage;
  final bool canDeleteLane;
  final bool canCreate;
  final bool busy;
  final EntityRef? actor;
  final TrackerBoard board;
  final VoidCallback toggle;
  final VoidCallback createTask;
  final VoidCallback editLane;
  final VoidCallback? moveLaneUp;
  final VoidCallback? moveLaneDown;
  final VoidCallback deleteLane;
  final ValueChanged<TrackerTask> viewTask;
  final ValueChanged<TrackerTask> editTask;
  final ValueChanged<TrackerTask> moveTask;
  final ValueChanged<TrackerTask> dropTask;
  final ValueChanged<TrackerTask> toggleTask;
  final ValueChanged<TrackerTask> deleteTask;

  @override
  Widget build(BuildContext context) {
    final color = Color(0xFF000000 | lane.color);
    final content = Semantics(
      container: true,
      label: L10n.of(context).ui_value0_value1_tasks_value2_d427bbcd(
          (lane.name).toString(),
          (tasks.length).toString(),
          (collapsed ? 'collapsed' : 'expanded').toString()),
      child: Padding(
        padding: EdgeInsets.only(bottom: 14),
        child: Column(
          children: [
            Material(
              color: context.kaede.panel,
              shape: RoundedRectangleBorder(
                borderRadius: BorderRadius.circular(KaedeRadius.medium),
                side: BorderSide(color: context.kaede.border),
              ),
              clipBehavior: Clip.antiAlias,
              child: InkWell(
                onTap: toggle,
                child: IntrinsicHeight(
                  child: Row(
                    children: [
                      SizedBox(width: 4, child: ColoredBox(color: color)),
                      SizedBox(width: 8),
                      SizedBox.square(
                        dimension: 44,
                        child: Icon(
                          collapsed
                              ? Icons.chevron_right_rounded
                              : Icons.expand_more_rounded,
                        ),
                      ),
                      Icon(_laneIcon(lane), color: color, size: 21),
                      SizedBox(width: 9),
                      Expanded(
                        child: Text(
                          lane.name,
                          maxLines: 1,
                          overflow: TextOverflow.ellipsis,
                          style: Theme.of(context)
                              .textTheme
                              .titleLarge
                              ?.copyWith(fontWeight: FontWeight.w800),
                        ),
                      ),
                      Container(
                        padding:
                            EdgeInsets.symmetric(horizontal: 9, vertical: 4),
                        decoration: BoxDecoration(
                          color: context.kaede.raised,
                          borderRadius:
                              BorderRadius.circular(KaedeRadius.small),
                        ),
                        child: Text(L10n.of(context)
                            .ui_value0_26e9163c((tasks.length).toString())),
                      ),
                      if (canManage)
                        PopupMenuButton<String>(
                          tooltip: L10n.of(context).ui_manage_value0_8f73091f(
                              (lane.name).toString()),
                          enabled: !busy,
                          onSelected: (action) => switch (action) {
                            'edit' => editLane(),
                            'up' => moveLaneUp?.call(),
                            'down' => moveLaneDown?.call(),
                            'delete' => deleteLane(),
                            _ => null,
                          },
                          itemBuilder: (_) => [
                            PopupMenuItem(
                                value: 'edit',
                                child: Text(
                                    L10n.of(context).ui_edit_lane_8eb964f1)),
                            PopupMenuItem(
                              value: 'up',
                              enabled: moveLaneUp != null,
                              child: Text(L10n.of(context).ui_move_up_e6379e41),
                            ),
                            PopupMenuItem(
                              value: 'down',
                              enabled: moveLaneDown != null,
                              child:
                                  Text(L10n.of(context).ui_move_down_2b87faa8),
                            ),
                            PopupMenuDivider(),
                            PopupMenuItem(
                              value: 'delete',
                              enabled: canDeleteLane,
                              child: Text(
                                  L10n.of(context).ui_delete_lane_c45aa80c,
                                  style:
                                      TextStyle(color: context.kaede.danger)),
                            ),
                          ],
                        )
                      else
                        SizedBox(width: 10),
                    ],
                  ),
                ),
              ),
            ),
            if (!collapsed) ...[
              if (tasks.isEmpty)
                Padding(
                  padding: EdgeInsets.fromLTRB(12, 14, 12, 6),
                  child: Row(
                    children: [
                      Icon(Icons.inbox_outlined,
                          size: 18, color: context.kaede.muted),
                      SizedBox(width: 8),
                      Expanded(
                        child: Text(
                            L10n.of(context).ui_no_tasks_in_this_lane_089aecf5,
                            style: TextStyle(color: context.kaede.muted)),
                      ),
                      if (canCreate)
                        ActionButton(
                          kind: ActionButtonKind.text,
                          onPressed: busy ? null : createTask,
                          icon: Icon(Icons.add_rounded),
                          label: Text(L10n.of(context).ui_add_task_1812b769),
                        ),
                    ],
                  ),
                )
              else
                for (final task in tasks)
                  _TrackerTaskRow(
                    task: task,
                    lane: lane,
                    canEdit: trackerTaskCanEdit(board, task, actor),
                    canReorder: canCreate && tasks.length > 1,
                    canAssign: trackerTaskCanAssign(board, task, actor),
                    busy: busy,
                    multipleLanes: board.lanes.length > 1,
                    open: () => viewTask(task),
                    edit: () => editTask(task),
                    move: () => moveTask(task),
                    toggle: () => toggleTask(task),
                    delete: () => deleteTask(task),
                  ),
              if (tasks.isNotEmpty && canCreate)
                Align(
                  alignment: Alignment.centerLeft,
                  child: ActionButton(
                    kind: ActionButtonKind.text,
                    onPressed: busy ? null : createTask,
                    icon: Icon(Icons.add_rounded),
                    label: Text(L10n.of(context).ui_add_task_to_value0_dc3610cf(
                        (lane.name).toString())),
                  ),
                ),
            ],
          ],
        ),
      ),
    );
    bool accepts(TrackerTask task) =>
        !busy &&
        task.channelRef == board.channelRef &&
        task.laneRef != lane.ref &&
        trackerTaskCanEdit(board, task, actor);
    return DragTarget<TrackerTask>(
      onWillAcceptWithDetails: (details) => accepts(details.data),
      onAcceptWithDetails: (details) {
        if (accepts(details.data)) dropTask(details.data);
      },
      builder: (context, candidates, rejected) => AnimatedContainer(
        duration: MediaQuery.disableAnimationsOf(context)
            ? Duration.zero
            : const Duration(milliseconds: 140),
        decoration: BoxDecoration(
          color: candidates.isEmpty
              ? Colors.transparent
              : color.withValues(alpha: .12),
          borderRadius: BorderRadius.circular(KaedeRadius.medium),
          border: Border.all(
              color: candidates.isEmpty ? Colors.transparent : color),
        ),
        child: content,
      ),
    );
  }
}

final class _TrackerTaskRow extends StatelessWidget {
  const _TrackerTaskRow({
    required this.task,
    required this.lane,
    required this.canEdit,
    required this.canAssign,
    required this.canReorder,
    required this.busy,
    required this.multipleLanes,
    required this.open,
    required this.edit,
    required this.move,
    required this.toggle,
    required this.delete,
  });

  final TrackerTask task;
  final TrackerLane lane;
  final bool canEdit;
  final bool canAssign;
  final bool canReorder;
  final bool busy;
  final bool multipleLanes;
  final VoidCallback open;
  final VoidCallback edit;
  final VoidCallback move;
  final VoidCallback toggle;
  final VoidCallback delete;

  @override
  Widget build(BuildContext context) {
    final due = task.dueAt;
    final overdue =
        !task.completed && due != null && due.isBefore(DateTime.now());
    final priorityColor = _priorityColor(context, task.priority);
    final dueLabel = due == null
        ? 'no due date'
        : 'due ${DateFormat.yMMMd().add_jm().format(due.toLocal())}'
            '${overdue ? ', overdue' : ''}';
    final row = Semantics(
      button: true,
      label: L10n.of(context)
          .ui_value0_value1_value2_status_value3_value4_val_08a02dfb(
              (task.key).toString(),
              (task.title).toString(),
              (trackerPriorityLabel(task.priority)).toString(),
              (lane.name).toString(),
              (dueLabel).toString(),
              (task.assignee == null
                      ? ', unassigned'
                      : ', assigned to ${task.assignee!.name}')
                  .toString()),
      child: Material(
        color: Colors.transparent,
        child: InkWell(
          onTap: !busy ? open : null,
          borderRadius: BorderRadius.circular(KaedeRadius.small),
          child: Padding(
            padding: EdgeInsets.fromLTRB(10, 8, 2, 8),
            child: Row(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                ActionButton(
                  kind: ActionButtonKind.icon,
                  tooltip: task.completed
                      ? L10n.of(context).ui_reopen_task_a4749ecd
                      : L10n.of(context).ui_complete_task_12ce39bb,
                  onPressed: canEdit && !busy ? toggle : null,
                  icon: Icon(
                    task.completed
                        ? Icons.check_circle_rounded
                        : _laneIcon(lane),
                    color: task.completed
                        ? context.kaede.mint
                        : Color(0xFF000000 | lane.color),
                    size: 20,
                  ),
                ),
                SizedBox(
                  width: 62,
                  child: Padding(
                    padding: EdgeInsets.only(top: 14),
                    child: Text(
                      task.key,
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis,
                      style: Theme.of(context).textTheme.labelSmall,
                    ),
                  ),
                ),
                Expanded(
                  child: Padding(
                    padding: EdgeInsets.only(top: 10),
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Text(
                          task.title,
                          maxLines: 2,
                          overflow: TextOverflow.ellipsis,
                          style: TextStyle(
                            decoration: task.completed
                                ? TextDecoration.lineThrough
                                : null,
                            color: task.completed
                                ? context.kaede.muted
                                : context.kaede.text,
                          ),
                        ),
                        if (task.priority != TrackerPriority.none ||
                            due != null) ...[
                          SizedBox(height: 5),
                          Wrap(
                            spacing: 7,
                            runSpacing: 5,
                            children: [
                              if (task.priority != TrackerPriority.none)
                                _MetaChip(
                                  label: trackerPriorityLabel(task.priority),
                                  color: priorityColor,
                                ),
                              if (due != null)
                                _MetaChip(
                                  icon: Icons.event_outlined,
                                  label:
                                      DateFormat.MMMd().format(due.toLocal()),
                                  color: overdue
                                      ? context.kaede.danger
                                      : context.kaede.muted,
                                ),
                            ],
                          ),
                        ],
                      ],
                    ),
                  ),
                ),
                SizedBox(width: 6),
                _AssigneeAvatar(user: task.assignee),
                PopupMenuButton<String>(
                  tooltip: L10n.of(context)
                      .ui_actions_for_value0_8ee73038((task.key).toString()),
                  enabled: !busy,
                  onSelected: (action) async {
                    switch (action) {
                      case 'report':
                        await showContentReport(context,
                            type: 'task',
                            reference: task.ref.wire,
                            name: task.title);
                      case 'edit':
                        edit();
                      case 'move':
                        move();
                      case 'toggle':
                        toggle();
                      case 'delete':
                        delete();
                    }
                  },
                  itemBuilder: (_) => [
                    PopupMenuItem(
                        value: 'report',
                        child: Text(L10n.of(context).report_task)),
                    if (canEdit || canAssign)
                      PopupMenuItem(
                        value: 'edit',
                        child: Text(canEdit
                            ? L10n.of(context).ui_edit_task_26f254e2
                            : L10n.of(context).ui_assign_task_aec97f21),
                      ),
                    if (canEdit || canReorder)
                      PopupMenuItem(
                          value: 'move',
                          child: Text(
                              L10n.of(context).ui_move_or_reorder_3c03397a)),
                    if (canEdit) ...[
                      PopupMenuItem(
                        value: 'toggle',
                        child: Text(task.completed
                            ? L10n.of(context).ui_reopen_task_a4749ecd
                            : L10n.of(context).ui_mark_complete_c5006637),
                      ),
                      PopupMenuDivider(),
                      PopupMenuItem(
                        value: 'delete',
                        child: Text(L10n.of(context).ui_delete_task_52c04d23,
                            style: TextStyle(color: context.kaede.danger)),
                      ),
                    ],
                  ],
                ),
              ],
            ),
          ),
        ),
      ),
    );
    if (!multipleLanes || !canEdit || busy) return row;
    return _DraggableTask(key: ValueKey(task.ref), task: task, child: row);
  }
}

final class _DraggableTask extends StatefulWidget {
  const _DraggableTask({super.key, required this.task, required this.child});
  final TrackerTask task;
  final Widget child;

  @override
  State<_DraggableTask> createState() => _DraggableTaskState();
}

final class _DraggableTaskState extends State<_DraggableTask>
    with AutomaticKeepAliveClientMixin {
  EdgeDraggingAutoScroller? _scroller;

  @override
  bool get wantKeepAlive => _scroller != null;

  @override
  void dispose() {
    _scroller?.stopAutoScroll();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    super.build(context);
    return LongPressDraggable<TrackerTask>(
      data: widget.task,
      maxSimultaneousDrags: 1,
      dragAnchorStrategy: pointerDragAnchorStrategy,
      onDragStarted: () {
        _scroller = EdgeDraggingAutoScroller(Scrollable.of(context),
            velocityScalar: 10);
        updateKeepAlive();
      },
      onDragUpdate: (details) => _scroller?.startAutoScrollIfNecessary(
        Rect.fromCenter(center: details.globalPosition, width: 1, height: 72),
      ),
      onDragEnd: (_) {
        _scroller?.stopAutoScroll();
        _scroller = null;
        updateKeepAlive();
      },
      childWhenDragging: Opacity(opacity: .4, child: widget.child),
      feedback: Material(
        elevation: 5,
        color: context.kaede.panel,
        borderRadius: BorderRadius.circular(KaedeRadius.small),
        child: Container(
          constraints:
              BoxConstraints(maxWidth: MediaQuery.sizeOf(context).width * .72),
          padding: EdgeInsets.symmetric(horizontal: 14, vertical: 9),
          child: Text(widget.task.title,
              maxLines: 1, overflow: TextOverflow.ellipsis),
        ),
      ),
      child: widget.child,
    );
  }
}

final class _MetaChip extends StatelessWidget {
  const _MetaChip({required this.label, required this.color, this.icon});

  final String label;
  final Color color;
  final IconData? icon;

  @override
  Widget build(BuildContext context) => Container(
        padding: EdgeInsets.symmetric(horizontal: 7, vertical: 3),
        decoration: BoxDecoration(
          color: color.withValues(alpha: .14),
          borderRadius: BorderRadius.circular(KaedeRadius.pill),
        ),
        child: Row(
          mainAxisSize: MainAxisSize.min,
          children: [
            if (icon != null) ...[
              Icon(icon, size: 12, color: color),
              SizedBox(width: 4),
            ],
            Text(
              label,
              style: TextStyle(
                  color: color, fontSize: 11, fontWeight: FontWeight.w700),
            ),
          ],
        ),
      );
}

final class _AssigneeAvatar extends StatelessWidget {
  const _AssigneeAvatar({required this.user});

  final KaedeUser? user;

  @override
  Widget build(BuildContext context) {
    final name = user?.name.trim() ?? '';
    return Tooltip(
      message: user == null
          ? L10n.of(context).ui_unassigned_36c5f782
          : L10n.of(context).ui_assigned_to_value0_630c5c0b((name).toString()),
      child: user == null
          ? CircleAvatar(
              radius: 15,
              backgroundColor: context.kaede.raised,
              foregroundColor: context.kaede.muted,
              child: Icon(Icons.person_outline_rounded, size: 16),
            )
          : UserAvatar(user: user!, radius: 15),
    );
  }
}

final class TrackerTaskDraft {
  TrackerTaskDraft({
    required this.lane,
    required this.title,
    required this.priority,
    required this.clientNonce,
    this.customValues = const {},
    this.description,
    this.dueAt,
    this.assignee,
  });

  final EntityRef lane;
  final String title;
  final String? description;
  final TrackerPriority priority;
  final String clientNonce;
  final Json customValues;
  final DateTime? dueAt;
  final EntityRef? assignee;
}

final class TrackerTaskMoveDraft {
  TrackerTaskMoveDraft({required this.lane, required this.position});

  final EntityRef lane;
  final int position;
}

final class TrackerTaskDetailsSheet extends StatelessWidget {
  const TrackerTaskDetailsSheet({
    super.key,
    required this.task,
    required this.lane,
    required this.canEdit,
    this.assignmentOnly = false,
    this.customFields,
  });

  final TrackerTask task;
  final TrackerLane lane;
  final bool canEdit;
  final bool assignmentOnly;
  final Widget? customFields;

  @override
  Widget build(BuildContext context) {
    final description = task.description?.trim();
    final due = task.dueAt;
    return SafeArea(
      child: ConstrainedBox(
        constraints: BoxConstraints(
          maxHeight: MediaQuery.sizeOf(context).height * .9,
        ),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            Padding(
              padding: EdgeInsets.fromLTRB(20, 0, 8, 12),
              child: Row(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Expanded(
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Text(task.key,
                            style: Theme.of(context).textTheme.labelLarge),
                        SizedBox(height: 4),
                        Text(task.title,
                            style: Theme.of(context).textTheme.headlineSmall),
                      ],
                    ),
                  ),
                  ActionButton(
                    kind: ActionButtonKind.icon,
                    tooltip: L10n.of(context).ui_close_task_details_19abd22e,
                    onPressed: () => Navigator.pop(context, false),
                    icon: Icon(Icons.close_rounded),
                  ),
                ],
              ),
            ),
            Divider(height: 1),
            Flexible(
              child: SingleChildScrollView(
                padding: EdgeInsets.fromLTRB(20, 18, 20, 12),
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.stretch,
                  children: [
                    Text(L10n.of(context).ui_description_66de7a09,
                        style: Theme.of(context).textTheme.titleSmall),
                    SizedBox(height: 7),
                    SelectableText(
                      description?.isNotEmpty == true
                          ? description!
                          : L10n.of(context)
                              .ui_no_description_provided_cc0e36df,
                      style: TextStyle(
                        color: description?.isNotEmpty == true
                            ? context.kaede.text
                            : context.kaede.muted,
                      ),
                    ),
                    if (customFields != null) customFields!,
                    SizedBox(height: 20),
                    _TaskDetailRow(
                      icon: _laneIcon(lane),
                      label: L10n.of(context).ui_lane_ef16844f,
                      value: lane.name,
                      color: Color(0xFF000000 | lane.color),
                    ),
                    _TaskDetailRow(
                      icon: Icons.flag_outlined,
                      label: L10n.of(context).ui_priority_e68d9f29,
                      value: trackerPriorityLabel(task.priority),
                      color: _priorityColor(context, task.priority),
                    ),
                    _TaskDetailRow(
                      icon: Icons.event_outlined,
                      label: L10n.of(context).ui_due_4d37a6d5,
                      value: due == null
                          ? 'No due date'
                          : DateFormat.yMMMd().add_jm().format(due.toLocal()),
                    ),
                    _TaskDetailRow(
                      icon: Icons.person_outline_rounded,
                      label: L10n.of(context).ui_assignee_2a64a64a,
                      value: task.assignee?.name ?? 'Unassigned',
                    ),
                    _TaskDetailRow(
                      icon: Icons.edit_outlined,
                      label: L10n.of(context).ui_created_by_09843980,
                      value: task.creator.name,
                    ),
                  ],
                ),
              ),
            ),
            if (canEdit)
              Padding(
                padding: EdgeInsets.fromLTRB(20, 10, 20, 18),
                child: ActionButton(
                  key: ValueKey('tracker-task-details-edit'),
                  onPressed: () => Navigator.pop(context, true),
                  icon: Icon(Icons.edit_outlined),
                  label: Text(assignmentOnly
                      ? L10n.of(context).ui_assign_task_aec97f21
                      : L10n.of(context).ui_edit_task_26f254e2),
                ),
              ),
          ],
        ),
      ),
    );
  }
}

final class _TaskDetailRow extends StatelessWidget {
  const _TaskDetailRow({
    required this.icon,
    required this.label,
    required this.value,
    this.color,
  });

  final IconData icon;
  final String label;
  final String value;
  final Color? color;

  @override
  Widget build(BuildContext context) => Padding(
        padding: EdgeInsets.only(bottom: 12),
        child: Row(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Icon(icon, size: 20, color: color ?? context.kaede.muted),
            SizedBox(width: 12),
            SizedBox(
              width: 82,
              child: Text(label, style: TextStyle(color: context.kaede.muted)),
            ),
            Expanded(child: Text(value)),
          ],
        ),
      );
}

final class TrackerTaskMoveSheet extends StatefulWidget {
  const TrackerTaskMoveSheet({
    super.key,
    required this.task,
    required this.lanes,
    required this.tasks,
  });

  final TrackerTask task;
  final List<TrackerLane> lanes;
  final List<TrackerTask> tasks;

  @override
  State<TrackerTaskMoveSheet> createState() => _TrackerTaskMoveSheetState();
}

final class _TrackerTaskMoveSheetState extends State<TrackerTaskMoveSheet> {
  late EntityRef _lane;
  late int _position;

  @override
  void initState() {
    super.initState();
    _lane = widget.task.laneRef;
    final maximum = _tasksFor(_lane).length;
    _position = widget.task.position.clamp(0, maximum);
  }

  List<TrackerTask> _tasksFor(EntityRef lane) => widget.tasks
      .where((task) => task.laneRef == lane && task.ref != widget.task.ref)
      .toList()
    ..sort((left, right) => left.position.compareTo(right.position));

  String _positionLabel(int position, List<TrackerTask> tasks) {
    if (position == 0) return tasks.isEmpty ? 'Only task' : 'At the top';
    if (position == tasks.length) return 'At the bottom';
    return 'After ${tasks[position - 1].key}';
  }

  @override
  Widget build(BuildContext context) {
    final destinationTasks = _tasksFor(_lane);
    final unchanged =
        _lane == widget.task.laneRef && _position == widget.task.position;
    return SafeArea(
      child: Padding(
        padding: EdgeInsets.fromLTRB(
          20,
          0,
          20,
          18 + MediaQuery.viewInsetsOf(context).bottom,
        ),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            Row(
              children: [
                Expanded(
                  child: Text(
                      L10n.of(context).ui_move_value0_ab622449(
                          (widget.task.key).toString()),
                      style: Theme.of(context).textTheme.headlineSmall),
                ),
                ActionButton(
                  kind: ActionButtonKind.icon,
                  tooltip: L10n.of(context).ui_close_cd86acc3,
                  onPressed: () => Navigator.pop(context),
                  icon: Icon(Icons.close_rounded),
                ),
              ],
            ),
            SizedBox(height: 12),
            if (widget.lanes.length > 1) ...[
              DropdownButtonFormField<EntityRef>(
                key: ValueKey('tracker-task-move-lane'),
                initialValue: _lane,
                decoration: InputDecoration(
                  labelText: L10n.of(context).ui_lane_ef16844f,
                  prefixIcon: Icon(Icons.view_week_outlined),
                ),
                items: [
                  for (final lane in widget.lanes)
                    DropdownMenuItem(value: lane.ref, child: Text(lane.name)),
                ],
                onChanged: (lane) {
                  if (lane == null) return;
                  setState(() {
                    _lane = lane;
                    _position = _tasksFor(lane).length;
                  });
                },
              ),
              SizedBox(height: 14),
            ],
            DropdownButtonFormField<int>(
              key: ValueKey('tracker-task-move-position-${_lane.wire}'),
              initialValue: _position,
              decoration: InputDecoration(
                labelText: L10n.of(context).ui_position_e27f342a,
                prefixIcon: Icon(Icons.vertical_align_center_rounded),
              ),
              items: [
                for (var position = 0;
                    position <= destinationTasks.length;
                    position += 1)
                  DropdownMenuItem(
                    value: position,
                    child: Text(_positionLabel(position, destinationTasks)),
                  ),
              ],
              onChanged: (position) {
                if (position != null) setState(() => _position = position);
              },
            ),
            SizedBox(height: 18),
            ActionButton(
              key: ValueKey('tracker-task-move-submit'),
              onPressed: unchanged
                  ? null
                  : () => Navigator.pop(
                        context,
                        TrackerTaskMoveDraft(
                          lane: _lane,
                          position: _position,
                        ),
                      ),
              icon: Icon(Icons.drive_file_move_outline),
              label: Text(L10n.of(context).ui_move_task_d29c8709),
            ),
          ],
        ),
      ),
    );
  }
}

final class TrackerTaskEditorSheet extends StatefulWidget {
  const TrackerTaskEditorSheet({
    super.key,
    required this.lanes,
    required this.initialLane,
    required this.members,
    required this.canAssignOthers,
    this.canEditDetails = true,
    this.task,
    this.actor,
    this.fields = const [],
    this.channels = const [],
    this.channel,
    this.guild,
    this.repository,
    this.onSave,
    this.onReload,
  });

  final List<TrackerLane> lanes;
  final TrackerLane initialLane;
  final TrackerTask? task;
  final KaedeUser? actor;
  final List<GuildMember> members;
  final bool canAssignOthers;
  final bool canEditDetails;
  final List<TrackerField> fields;
  final List<KaedeChannel> channels;
  final EntityRef? channel, guild;
  final KaedeRepository? repository;
  final Future<void> Function(TrackerTaskDraft)? onSave;
  final Future<TrackerBoard> Function()? onReload;

  @override
  State<TrackerTaskEditorSheet> createState() => _TrackerTaskEditorSheetState();
}

final class _TrackerTaskEditorSheetState extends State<TrackerTaskEditorSheet> {
  final _formKey = GlobalKey<FormState>();
  late final TextEditingController _title;
  late final TextEditingController _description;
  late EntityRef _lane;
  late TrackerPriority _priority;
  late DateTime? _dueAt;
  late EntityRef? _assignee;
  late final String _clientNonce;
  late Json _customValues = {...?widget.task?.customValues};
  late List<TrackerField> _fields = widget.fields;
  late List<TrackerLane> _lanes = widget.lanes;
  final _extraUsers = <EntityRef, KaedeUser>{};
  final _busyFields = <String>{};
  bool _saving = false, _conflict = false;
  int _draftGeneration = 0;
  String? _saveError;
  bool get _busy => _saving || _busyFields.isNotEmpty;

  late String _savedDraft;
  String get _draftState => jsonEncode([
        _assignee?.wire,
        if (widget.canEditDetails) ...[
          _title.text.trim(),
          _description.text.trim(),
          _lane.wire,
          _priority.name,
          _dueAt?.toIso8601String(),
          _customValues
        ],
      ]);

  @override
  void initState() {
    super.initState();
    _title = TextEditingController(text: widget.task?.title ?? '');
    _description = TextEditingController(text: widget.task?.description ?? '');
    _lane = widget.task?.laneRef ?? widget.initialLane.ref;
    _priority = widget.task?.priority ?? TrackerPriority.none;
    _dueAt = widget.task?.dueAt;
    _assignee = widget.task?.assignee?.ref;
    // Keep one idempotency key for the whole editor lifecycle. If a caller
    // retries after a lost response, the server returns the original task.
    _clientNonce = Uuid().v4();
    _savedDraft = _draftState;
  }

  @override
  void dispose() {
    _title.dispose();
    _description.dispose();
    super.dispose();
  }

  List<KaedeUser> get _assignableUsers {
    final users = <EntityRef, KaedeUser>{..._extraUsers};
    if (widget.actor case final actor?) users[actor.ref] = actor;
    if (widget.task?.assignee case final assignee?) {
      users[assignee.ref] = assignee;
    }
    if (widget.canAssignOthers) {
      for (final member in widget.members) {
        users[member.user.ref] = member.user;
      }
    }
    return users.values.toList()
      ..sort((left, right) =>
          left.name.toLowerCase().compareTo(right.name.toLowerCase()));
  }

  Future<void> _pickDate() async {
    final now = DateTime.now();
    final picked = await showDatePicker(
      context: context,
      initialDate: (_dueAt ?? now).toLocal(),
      firstDate: DateTime(now.year - 1),
      lastDate: DateTime(now.year + 10),
      helpText: 'Task due date',
    );
    if (picked != null && mounted) {
      setState(
          () => _dueAt = DateTime(picked.year, picked.month, picked.day, 17));
    }
  }

  Future<void> _save() async {
    if (_busy || _formKey.currentState?.validate() != true) return;
    final description = _description.text.trim();
    final draft = TrackerTaskDraft(
        lane: _lane,
        title: _title.text.trim(),
        description: description.isEmpty ? null : description,
        priority: _priority,
        clientNonce: _clientNonce,
        dueAt: _dueAt,
        assignee: _assignee,
        customValues: _customValues);
    if (widget.onSave == null) {
      Navigator.pop(context, draft);
      return;
    }
    setState(() {
      _saving = true;
      _saveError = null;
    });
    try {
      await widget.onSave!(draft);
      if (mounted) {
        setState(() => _saving = false);
        Navigator.pop(context, draft);
      }
    } on Object catch (e) {
      if (mounted) {
        setState(() {
          _saveError = userFacingError(e, summary: 'Could not save the task');
          _conflict =
              e is KaedeException && (e.status == 412 || e.status == 428);
        });
      }
    } finally {
      if (mounted) setState(() => _saving = false);
    }
  }

  Future<void> _reloadDraft() async {
    final discard = await showDialog<bool>(
        context: context,
        builder: (context) => AlertDialog(
                title: const Text('Reload latest task?'),
                content: const Text(
                    'This replaces your unsaved changes with the latest saved task.'),
                actions: [
                  ActionButton(
                      kind: ActionButtonKind.text,
                      onPressed: () => Navigator.pop(context, false),
                      child: const Text('Keep editing')),
                  ActionButton(
                      onPressed: () => Navigator.pop(context, true),
                      child: const Text('Reload'))
                ]));
    if (discard != true || !mounted || widget.onReload == null) return;
    setState(() => _saving = true);
    try {
      final board = await widget.onReload!();
      final task = board.tasks.firstWhere((t) => t.ref == widget.task!.ref);
      if (mounted) {
        setState(() {
          _title.text = task.title;
          _description.text = task.description ?? '';
          _lane = task.laneRef;
          _priority = task.priority;
          _dueAt = task.dueAt;
          _assignee = task.assignee?.ref;
          if (task.assignee != null) {
            _extraUsers[task.assignee!.ref] = task.assignee!;
          }
          _customValues = {...task.customValues};
          _fields = board.customFields;
          _lanes = board.lanes;
          _draftGeneration++;
          _savedDraft = _draftState;
          _saveError = null;
          _conflict = false;
        });
      }
    } on Object catch (e) {
      if (mounted) {
        setState(() =>
            _saveError = userFacingError(e, summary: 'Could not reload task'));
      }
    } finally {
      if (mounted) setState(() => _saving = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    final media = MediaQuery.of(context);
    final users = _assignableUsers;
    final assigneeEditable = widget.canAssignOthers ||
        widget.task == null ||
        widget.task?.assignee == null ||
        widget.task?.assignee?.ref == widget.actor?.ref;
    return PopScope(
        canPop: !_busy,
        child: AnimatedPadding(
          duration: Duration(milliseconds: 180),
          padding: EdgeInsets.only(bottom: media.viewInsets.bottom),
          child: ConstrainedBox(
            constraints: BoxConstraints(maxHeight: media.size.height * .9),
            child: Form(
              key: _formKey,
              child: Column(
                mainAxisSize: MainAxisSize.min,
                children: [
                  Padding(
                    padding: EdgeInsets.fromLTRB(20, 0, 12, 12),
                    child: Row(
                      children: [
                        Expanded(
                          child: Text(
                            widget.task == null
                                ? L10n.of(context).ui_create_task_ae7443ee
                                : !widget.canEditDetails
                                    ? L10n.of(context)
                                        .ui_assign_value0_b2ffa1c1(
                                            (widget.task!.key).toString())
                                    : L10n.of(context).ui_edit_value0_8e92dac2(
                                        (widget.task!.key).toString()),
                            style: Theme.of(context).textTheme.headlineSmall,
                          ),
                        ),
                        ActionButton(
                          kind: ActionButtonKind.icon,
                          tooltip: L10n.of(context).ui_close_cd86acc3,
                          onPressed:
                              _busy ? null : () => Navigator.pop(context),
                          icon: Icon(Icons.close_rounded),
                        ),
                      ],
                    ),
                  ),
                  Divider(height: 1),
                  Flexible(
                    child: AbsorbPointer(
                        absorbing: _saving,
                        child: SingleChildScrollView(
                          keyboardDismissBehavior:
                              ScrollViewKeyboardDismissBehavior.onDrag,
                          padding: EdgeInsets.fromLTRB(20, 18, 20, 14),
                          child: Column(
                            key: ValueKey('tracker-draft-$_draftGeneration'),
                            children: [
                              TextFormField(
                                key: ValueKey('tracker-task-title'),
                                controller: _title,
                                enabled: widget.canEditDetails,
                                autofocus: widget.task == null,
                                maxLength: 200,
                                textCapitalization:
                                    TextCapitalization.sentences,
                                decoration: InputDecoration(
                                  labelText: L10n.of(context).ui_title_24d471a9,
                                  prefixIcon: Icon(Icons.task_alt_rounded),
                                ),
                                validator: (value) =>
                                    value?.trim().isEmpty == true
                                        ? 'Enter a task title'
                                        : null,
                              ),
                              SizedBox(height: 10),
                              TextFormField(
                                controller: _description,
                                enabled: widget.canEditDetails,
                                minLines: 3,
                                maxLines: 7,
                                maxLength: 10000,
                                textCapitalization:
                                    TextCapitalization.sentences,
                                decoration: InputDecoration(
                                  labelText: L10n.of(context)
                                      .ui_description_optional_31e71764,
                                  alignLabelWithHint: true,
                                ),
                              ),
                              SizedBox(height: 10),
                              DropdownButtonFormField<EntityRef>(
                                key: ValueKey('tracker-task-lane'),
                                isExpanded: true,
                                initialValue: _lane,
                                decoration: InputDecoration(
                                  labelText: L10n.of(context).ui_lane_ef16844f,
                                  prefixIcon: Icon(Icons.view_week_outlined),
                                ),
                                items: [
                                  for (final lane in _lanes)
                                    DropdownMenuItem(
                                        value: lane.ref,
                                        child: Text(lane.name)),
                                ],
                                onChanged: !widget.canEditDetails
                                    ? null
                                    : (value) =>
                                        setState(() => _lane = value ?? _lane),
                              ),
                              SizedBox(height: 14),
                              DropdownButtonFormField<TrackerPriority>(
                                initialValue: _priority,
                                decoration: InputDecoration(
                                  labelText:
                                      L10n.of(context).ui_priority_e68d9f29,
                                  prefixIcon: Icon(Icons.flag_outlined),
                                ),
                                items: [
                                  for (final priority in TrackerPriority.values)
                                    DropdownMenuItem(
                                      value: priority,
                                      child:
                                          Text(trackerPriorityLabel(priority)),
                                    ),
                                ],
                                onChanged: !widget.canEditDetails
                                    ? null
                                    : (value) => setState(
                                        () => _priority = value ?? _priority),
                              ),
                              if (widget.task?.creator != null ||
                                  widget.actor != null) ...[
                                SizedBox(height: 14),
                                InputDecorator(
                                  key: const ValueKey('tracker-task-reporter'),
                                  decoration: const InputDecoration(
                                    labelText: 'Reporter',
                                    helperText:
                                        'Task creator · Cannot be changed',
                                    prefixIcon: Icon(Icons.person_pin_outlined),
                                    suffixIcon:
                                        Icon(Icons.lock_outline, size: 18),
                                    enabled: false,
                                  ),
                                  child: Text(
                                    widget.task?.creator.name ??
                                        widget.actor!.name,
                                  ),
                                ),
                              ],
                              SizedBox(height: 14),
                              DropdownButtonFormField<String>(
                                key: ValueKey('tracker-task-assignee'),
                                isExpanded: true,
                                initialValue: _assignee?.wire ?? '',
                                decoration: InputDecoration(
                                  labelText:
                                      L10n.of(context).ui_assignee_2a64a64a,
                                  helperText: assigneeEditable
                                      ? L10n.of(context)
                                          .ui_one_member_can_own_a_task_cbbdd467
                                      : L10n.of(context)
                                          .ui_you_do_not_have_permission_to_reassign_this_t_0a1a97ab,
                                  prefixIcon:
                                      Icon(Icons.person_outline_rounded),
                                ),
                                items: [
                                  DropdownMenuItem(
                                      value: '',
                                      child: Text(L10n.of(context)
                                          .ui_unassigned_36c5f782)),
                                  if (_assignee != null &&
                                      !users.any((u) => u.ref == _assignee))
                                    DropdownMenuItem(
                                        value: _assignee!.wire,
                                        child: Text(_assignee!.wire)),
                                  for (final user in users)
                                    DropdownMenuItem(
                                        value: user.ref.wire,
                                        child: Text(user.name)),
                                ],
                                onChanged: !assigneeEditable
                                    ? null
                                    : (value) => setState(() {
                                          _assignee = value?.isNotEmpty == true
                                              ? EntityRef.parse(value!)
                                              : null;
                                        }),
                              ),
                              if (assigneeEditable &&
                                  widget.canAssignOthers &&
                                  widget.repository != null)
                                Align(
                                    alignment: Alignment.centerLeft,
                                    child: ActionButton(
                                        kind: ActionButtonKind.text,
                                        icon: const Icon(Icons.person_search),
                                        label: const Text('Search all members'),
                                        onPressed: _busy
                                            ? null
                                            : () async {
                                                final selected = await showModalBottomSheet<
                                                        List<String>>(
                                                    context: context,
                                                    isScrollControlled: true,
                                                    useSafeArea: true,
                                                    showDragHandle: true,
                                                    builder: (_) =>
                                                        TrackerReferencePicker(
                                                            title:
                                                                'Assign task',
                                                            onMembersLoaded:
                                                                (members) {
                                                              if (mounted) {
                                                                setState(() {
                                                                  for (final m
                                                                      in members) {
                                                                    _extraUsers[m
                                                                            .user
                                                                            .ref] =
                                                                        m.user;
                                                                  }
                                                                });
                                                              }
                                                            },
                                                            labels: {
                                                              for (final u
                                                                  in users)
                                                                u.ref.wire:
                                                                    u.name
                                                            },
                                                            selected: [
                                                              if (_assignee !=
                                                                  null)
                                                                _assignee!.wire
                                                            ],
                                                            canChange: (_) =>
                                                                true,
                                                            single: true,
                                                            repository: widget
                                                                .repository,
                                                            guild:
                                                                widget.guild));
                                                if (!mounted ||
                                                    selected == null) {
                                                  return;
                                                }
                                                final assignee =
                                                    selected.isEmpty
                                                        ? null
                                                        : EntityRef.parse(
                                                            selected.first);
                                                if (!mounted) return;
                                                setState(() {
                                                  _assignee = assignee;
                                                  _draftGeneration++;
                                                  _savedDraft = _draftState;
                                                });
                                              })),
                              SizedBox(height: 14),
                              ListTile(
                                contentPadding: EdgeInsets.zero,
                                leading: Icon(Icons.event_outlined),
                                title: Text(_dueAt == null
                                    ? L10n.of(context).ui_no_due_date_744e7e70
                                    : DateFormat.yMMMd()
                                        .format(_dueAt!.toLocal())),
                                subtitle: Text(L10n.of(context)
                                    .ui_due_at_5_00_pm_local_time_27b20294),
                                trailing: Row(
                                  mainAxisSize: MainAxisSize.min,
                                  children: [
                                    if (_dueAt != null)
                                      ActionButton(
                                        kind: ActionButtonKind.icon,
                                        tooltip: L10n.of(context)
                                            .ui_clear_due_date_2d797d28,
                                        onPressed: !widget.canEditDetails
                                            ? null
                                            : () =>
                                                setState(() => _dueAt = null),
                                        icon: Icon(Icons.clear_rounded),
                                      ),
                                    ActionButton(
                                      kind: ActionButtonKind.icon,
                                      tooltip: _dueAt == null
                                          ? L10n.of(context)
                                              .ui_set_due_date_3951051f
                                          : L10n.of(context)
                                              .ui_change_due_date_ca8ae385,
                                      onPressed: widget.canEditDetails
                                          ? _pickDate
                                          : null,
                                      icon: Icon(Icons.edit_calendar_outlined),
                                    ),
                                  ],
                                ),
                              ),
                              if (widget.channel != null)
                                for (final field in _fields)
                                  TrackerCustomFields(
                                      fields: [field],
                                      values: _customValues,
                                      channel: widget.channel!,
                                      guild: widget.guild,
                                      repository: widget.repository,
                                      members: widget.members,
                                      channels: widget.channels,
                                      actor: widget.actor,
                                      canAssignOthers: widget.canAssignOthers,
                                      onChanged: widget.canEditDetails
                                          ? (values) => setState(() {
                                                _customValues = {
                                                  ..._customValues
                                                };
                                                if (values
                                                    .containsKey(field.id)) {
                                                  _customValues[field.id] =
                                                      values[field.id];
                                                } else {
                                                  _customValues
                                                      .remove(field.id);
                                                }
                                              })
                                          : null,
                                      onBusyChanged: (busy) => setState(() {
                                            if (busy) {
                                              _busyFields.add(field.id);
                                            } else {
                                              _busyFields.remove(field.id);
                                            }
                                          })),
                            ],
                          ),
                        )),
                  ),
                  if (_saveError != null)
                    ConstrainedBox(
                        constraints: const BoxConstraints(maxHeight: 120),
                        child: SingleChildScrollView(
                            padding: const EdgeInsets.symmetric(horizontal: 20),
                            child: Column(children: [
                              if (_saveError != null)
                                Padding(
                                    padding: const EdgeInsets.only(top: 16),
                                    child: Text(_saveError!,
                                        style: TextStyle(
                                            color: Theme.of(context)
                                                .colorScheme
                                                .error))),
                              if (widget.onReload != null && _saveError != null)
                                ActionButton(
                                    kind: ActionButtonKind.text,
                                    onPressed: _busy ? null : _reloadDraft,
                                    child: const Text('Reload latest task')),
                            ]))),
                  if (_saving) const LinearProgressIndicator(),
                  Padding(
                    padding: EdgeInsets.fromLTRB(20, 10, 20, 18),
                    child: SizedBox(
                      width: double.infinity,
                      child: SaveButton(
                        controllers: [_title, _description],
                        hasChanges: () =>
                            widget.task == null || _draftState != _savedDraft,
                        isValid: () => _title.text.trim().isNotEmpty,
                        key: ValueKey('tracker-task-save'),
                        onPressed: _busy || _conflict ? null : _save,
                        icon: Icon(widget.task == null
                            ? Icons.add_rounded
                            : !widget.canEditDetails
                                ? Icons.person_add_alt_1_rounded
                                : Icons.save_outlined),
                        label: Text(widget.task == null
                            ? L10n.of(context).ui_create_task_ae7443ee
                            : !widget.canEditDetails
                                ? L10n.of(context).ui_save_assignment_e9d5e291
                                : L10n.of(context).ui_save_task_9bfaf3dd),
                      ),
                    ),
                  ),
                ],
              ),
            ),
          ),
        ));
  }
}

final class TrackerLaneDraft {
  TrackerLaneDraft({
    required this.name,
    required this.color,
    required this.kind,
    required this.completed,
  });

  final String name;
  final int color;
  final TrackerLaneKind kind;
  final bool completed;
}

final class TrackerLaneEditorSheet extends StatefulWidget {
  const TrackerLaneEditorSheet({super.key, this.lane});

  final TrackerLane? lane;

  @override
  State<TrackerLaneEditorSheet> createState() => _TrackerLaneEditorSheetState();
}

final class _TrackerLaneEditorSheetState extends State<TrackerLaneEditorSheet> {
  static const _colors = <int>[
    0xA8E063,
    0xF5B700,
    0x4D8EFF,
    0xB49BE4,
    0x68B69B,
    0xEE765E,
    0xFF8175,
    0xAAA096,
  ];
  final _formKey = GlobalKey<FormState>();
  late final TextEditingController _name;
  late int _color;
  late TrackerLaneKind _kind;
  late bool _completed;

  @override
  void initState() {
    super.initState();
    _name = TextEditingController(text: widget.lane?.name ?? '');
    _color = widget.lane?.color ?? _colors.first;
    _kind = widget.lane?.kind ?? TrackerLaneKind.custom;
    _completed = widget.lane?.completed ?? false;
  }

  @override
  void dispose() {
    _name.dispose();
    super.dispose();
  }

  void _save() {
    if (_formKey.currentState?.validate() != true) return;
    Navigator.pop(
      context,
      TrackerLaneDraft(
        name: _name.text.trim(),
        color: _color,
        kind: _kind,
        completed: _completed,
      ),
    );
  }

  @override
  Widget build(BuildContext context) => Padding(
        padding:
            EdgeInsets.only(bottom: MediaQuery.viewInsetsOf(context).bottom),
        child: Form(
          key: _formKey,
          child: SingleChildScrollView(
            padding: EdgeInsets.fromLTRB(20, 0, 20, 18),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.stretch,
              mainAxisSize: MainAxisSize.min,
              children: [
                Text(
                  widget.lane == null
                      ? L10n.of(context).ui_create_lane_250265ad
                      : L10n.of(context).ui_edit_lane_8eb964f1,
                  style: Theme.of(context).textTheme.headlineSmall,
                ),
                SizedBox(height: 18),
                TextFormField(
                  key: ValueKey('tracker-lane-name'),
                  controller: _name,
                  autofocus: widget.lane == null,
                  maxLength: 100,
                  decoration: InputDecoration(
                    labelText: L10n.of(context).ui_lane_name_05b06fbe,
                    prefixIcon: Icon(Icons.view_week_outlined),
                  ),
                  validator: (value) => value?.trim().isEmpty == true
                      ? 'Enter a lane name'
                      : null,
                ),
                SizedBox(height: 10),
                DropdownButtonFormField<TrackerLaneKind>(
                  initialValue: _kind,
                  decoration: InputDecoration(
                      labelText: L10n.of(context).ui_lane_type_c3b22b15),
                  items: [
                    for (final kind in TrackerLaneKind.values)
                      DropdownMenuItem(
                          value: kind, child: Text(_laneKindLabel(kind))),
                  ],
                  onChanged: (value) => setState(() => _kind = value ?? _kind),
                ),
                SizedBox(height: 14),
                Text(L10n.of(context).ui_color_e5b43cf8,
                    style: Theme.of(context).textTheme.titleSmall),
                SizedBox(height: 8),
                Wrap(
                  spacing: 10,
                  runSpacing: 10,
                  children: [
                    for (final color in _colors)
                      Semantics(
                        button: true,
                        selected: _color == color,
                        label: L10n.of(context).ui_lane_color_value0_2d116f55(
                            (color.toRadixString(16).padLeft(6, '0'))
                                .toString()),
                        child: InkWell(
                          onTap: () => setState(() => _color = color),
                          borderRadius: BorderRadius.circular(30),
                          child: Container(
                            width: 42,
                            height: 42,
                            decoration: BoxDecoration(
                              shape: BoxShape.circle,
                              color: Color(0xFF000000 | color),
                              border: Border.all(
                                color: _color == color
                                    ? readableForeground(
                                        Color(0xFF000000 | color),
                                      )
                                    : Colors.transparent,
                                width: 3,
                              ),
                            ),
                            child: _color == color
                                ? Icon(
                                    Icons.check_rounded,
                                    color: readableForeground(
                                      Color(0xFF000000 | color),
                                    ),
                                  )
                                : null,
                          ),
                        ),
                      ),
                  ],
                ),
                SizedBox(height: 12),
                SwitchListTile(
                  contentPadding: EdgeInsets.zero,
                  value: _completed,
                  onChanged: (value) => setState(() => _completed = value),
                  title: Text(L10n.of(context).ui_completed_lane_c7d88d64),
                  subtitle: Text(
                    L10n.of(context)
                        .ui_tasks_moved_here_are_marked_complete_automati_90ff7982,
                  ),
                ),
                SizedBox(height: 10),
                SaveButton(
                  controllers: [_name],
                  hasChanges: () =>
                      widget.lane == null ||
                      _name.text.trim() != widget.lane!.name ||
                      _color != widget.lane!.color ||
                      _kind != widget.lane!.kind ||
                      _completed != widget.lane!.completed,
                  isValid: () => _name.text.trim().isNotEmpty,
                  key: ValueKey('tracker-lane-save'),
                  onPressed: _save,
                  icon: Icon(widget.lane == null
                      ? Icons.add_rounded
                      : Icons.save_outlined),
                  label: Text(widget.lane == null
                      ? L10n.of(context).ui_create_lane_250265ad
                      : L10n.of(context).ui_save_lane_742f1fea),
                ),
              ],
            ),
          ),
        ),
      );
}

final class _TrackerEmpty extends StatelessWidget {
  const _TrackerEmpty({
    required this.icon,
    required this.title,
    required this.message,
    this.action,
    this.actionLabel,
  });

  final IconData icon;
  final String title;
  final String message;
  final VoidCallback? action;
  final String? actionLabel;

  @override
  Widget build(BuildContext context) => Padding(
        padding: EdgeInsets.fromLTRB(28, 100, 28, 32),
        child: Column(
          children: [
            Icon(icon, size: 48, color: context.kaede.muted),
            SizedBox(height: 14),
            Text(title, style: Theme.of(context).textTheme.headlineSmall),
            SizedBox(height: 6),
            Text(message,
                textAlign: TextAlign.center,
                style: TextStyle(color: context.kaede.muted)),
            if (action != null) ...[
              SizedBox(height: 18),
              ActionButton(
                onPressed: action,
                icon: Icon(Icons.add_rounded),
                label: Text(actionLabel ?? 'Create'),
              ),
            ],
          ],
        ),
      );
}

final class _TrackerFailure extends StatelessWidget {
  const _TrackerFailure({required this.message, required this.retry});

  final String message;
  final Future<void> Function({bool background}) retry;

  @override
  Widget build(BuildContext context) => Center(
        child: Padding(
          padding: EdgeInsets.all(28),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              Icon(Icons.sync_problem_rounded,
                  size: 46, color: context.kaede.danger),
              SizedBox(height: 12),
              Text(message, textAlign: TextAlign.center),
              SizedBox(height: 16),
              ActionButton(
                onPressed: () => retry(),
                icon: Icon(Icons.refresh_rounded),
                label: Text(L10n.of(context).ui_try_again_213e90fa),
              ),
            ],
          ),
        ),
      );
}

IconData _laneIcon(TrackerLane lane) => switch (lane.kind) {
      TrackerLaneKind.backlog => Icons.inventory_2_outlined,
      TrackerLaneKind.planned => Icons.rocket_launch_outlined,
      TrackerLaneKind.inProgress => Icons.schedule_rounded,
      TrackerLaneKind.completed => Icons.check_circle_outline_rounded,
      TrackerLaneKind.custom => lane.completed
          ? Icons.check_circle_outline_rounded
          : Icons.view_week_outlined,
    };

String _laneKindLabel(TrackerLaneKind kind) => switch (kind) {
      TrackerLaneKind.backlog => 'Backlog',
      TrackerLaneKind.planned => 'Planned',
      TrackerLaneKind.inProgress => 'In progress',
      TrackerLaneKind.completed => 'Completed',
      TrackerLaneKind.custom => 'Custom',
    };

Color _priorityColor(BuildContext context, TrackerPriority priority) =>
    switch (priority) {
      TrackerPriority.none => context.kaede.muted,
      TrackerPriority.low => context.kaede.mint,
      TrackerPriority.medium => context.kaede.warning,
      TrackerPriority.high => context.kaede.coralText,
      TrackerPriority.urgent => context.kaede.danger,
    };
