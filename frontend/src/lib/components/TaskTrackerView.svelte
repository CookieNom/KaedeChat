<script lang="ts">
  import type { CustomEmojiOption } from '$lib/chat/emojis';
  import type { SaveComments, TrackerComment } from '$lib/task-tracker/types';
  import { dismissOnBackdrop } from '$lib/ui/dismiss-on-backdrop';
  import ContentReportDialog from '$lib/components/ContentReportDialog.svelte';
  let reportTarget = $state<{ ref: string; name: string } | null>(null);
  let reportedRef = $state('');
  import Toast from '$lib/components/Toast.svelte';
  import { t } from '$lib/ui/locale';

  import { ApiError, userErrorMessage } from '$lib/api/client';
  import { entityKey, entityRef } from '$lib/chat/refs';
  import type { Channel, GuildMemberSummary, UserSummary } from '$lib/chat/types';
  import { assetUrl } from '$lib/media/assets';
  import {
    filterTrackerTasks,
    defaultTrackerFilters,
    sortTrackerTasks,
    moveLaneInBoard,
    moveTaskInBoard,
    orderedTrackerLanes,
    TrackerPermission,
    trackerColor,
    trackerDispatchRequiresRefresh,
    trackerDropPosition,
    trackerHasPermission,
    trackerCanChangeAssignee,
    trackerLaneDropPosition,
    trackerTaskEditMode,
    trackerTaskBelongsToUser,
    trackerTasksForLane
  } from '$lib/task-tracker/board';
  import {
    createTrackerLane,
    createTrackerTask,
    deleteTrackerLane,
    deleteTrackerTask,
    fetchTracker,
    moveTrackerLane,
    moveTrackerTask,
    updateTracker,
    updateTrackerLane,
    updateTrackerTask
  } from '$lib/task-tracker/client';
  import { trackerDates, trackerSorts, type TrackerSort } from '$lib/task-tracker/types';
  import type {
    CreateTrackerTaskRequest,
    TrackerBoard,
    TrackerField,
    TrackerFilters,
    TrackerLane,
    TrackerPriority,
    TrackerTask,
    UpdateTrackerTaskRequest
  } from '$lib/task-tracker/types';
  import { GATEWAY_SESSION_RESET_EVENT, type Dispatch } from '$lib/gateway/client';
  import { authenticatedGateway } from '$lib/gateway/runtime.svelte';
  import { onMount, tick } from 'svelte';
  import { SvelteSet } from 'svelte/reactivity';
  import { shouldAllowNativeContextMenu } from '$lib/ui/context-menu';
  import { portal } from '$lib/ui/portal';
  import GuildMemberPicker from './GuildMemberPicker.svelte';
  import ColorPicker from './ColorPicker.svelte';
  import ContextMenu, { type ContextMenuItem } from './ContextMenu.svelte';
  import Icon from './Icon.svelte';
  import TaskTrackerSettingsDialog from './TaskTrackerSettingsDialog.svelte';
  import TaskTrackerTaskDialog from './TaskTrackerTaskDialog.svelte';

  let {
    customEmojis = [],
    channel,
    members = [],
    currentUser = null,
    memberRosterOpen = false,
    onOpenNavigation,
    onToggleMembers
  }: {
    customEmojis?: CustomEmojiOption[];
    channel: Channel;
    members?: GuildMemberSummary[];
    currentUser?: UserSummary | null;
    memberRosterOpen?: boolean;
    onOpenNavigation?: (button: HTMLButtonElement) => void;
    onToggleMembers?: () => void;
  } = $props();

  let board = $state<TrackerBoard | null>(null);
  let loading = $state(true);
  let refreshing = $state(false);
  let loadError = $state('');
  let actionError = $state('');
  let actionNotice = $state('');
  let actionBusy = $state(false);
  let editingTask = $state<TrackerTask | null>(null);
  let taskDialogOpen = $state(false);
  let taskDialogLane = $state<TrackerLane | null>(null);
  let taskCreateNonce = $state('');
  let settingsOpen = $state(false);
  let pointer = $state.raw<{ id: number; x: number; y: number; task: TrackerTask } | null>(null);
  let lanePointer = $state.raw<{ id: number; x: number; y: number; lane: TrackerLane } | null>(
    null
  );
  let dragX = $state(0);
  let dragY = $state(0);
  let scrollFrame = 0;
  let suppressClick = false;
  let suppressLaneClick = false;
  let draggedTaskKey = $state('');
  let draggedLaneKey = $state('');
  let dropLaneKey = $state('');
  let dropIndex = $state(-1);
  let dropLaneBoundary = $state(-1);
  let refreshTimer: number | null = null;
  let loadController: AbortController | null = null;
  let loadGeneration = 0;
  let trackerRoot = $state<HTMLElement | null>(null);
  let taskDialogTrigger = $state<HTMLElement | null>(null);
  let settingsDialogTrigger = $state<HTMLElement | null>(null);
  let pendingDialogFocus = $state<HTMLElement | null>(null);
  type TrackerContextMenuState =
    | { kind: 'lane'; laneKey: string; x: number; y: number; trigger: HTMLElement | null }
    | {
        kind: 'task';
        taskKey: string;
        laneKey: string;
        x: number;
        y: number;
        trigger: HTMLElement | null;
      }
    | { kind: 'board'; x: number; y: number; trigger: HTMLElement | null };
  let contextMenu = $state<TrackerContextMenuState | null>(null);
  let laneModalOpen = $state(false);
  let editingLane = $state<TrackerLane | null>(null);
  let editLaneName = $state('');
  let editLaneColor = $state('#3b82f6');
  let editLaneCompleted = $state(false);
  let laneModalTrigger = $state<HTMLElement | null>(null);
  let laneNameInput = $state<HTMLInputElement | null>(null);
  let confirmDeleteTarget = $state<
    { kind: 'lane'; lane: TrackerLane } | { kind: 'task'; task: TrackerTask } | null
  >(null);
  let confirmDeleteTrigger = $state<HTMLElement | null>(null);
  const collapsedLanes = new SvelteSet<string>();
  let filters = $state<TrackerFilters>({ ...defaultTrackerFilters });
  let sort = $state<TrackerSort>('manual');
  let expanded = $state(false);
  let now = $state(Date.now());

  const lanes = $derived(orderedTrackerLanes(board));
  function people(role: 'creator' | 'assignee') {
    const users: Record<string, UserSummary> = {};
    for (const task of board?.tasks ?? []) {
      const user = task[role];
      if (user) users[entityKey(user)] = user;
    }
    return Object.values(users).sort((a, b) => userName(a).localeCompare(userName(b)));
  }
  const creators = $derived(people('creator'));
  const assignees = $derived(people('assignee'));
  const activeFilterCount = $derived(
    Number(Boolean(filters.query.trim())) +
      Number(filters.priority !== 'all') +
      Number(Boolean(filters.assignee)) +
      Number(Boolean(filters.creator)) +
      Number(filters.due !== 'any') +
      Number(filters.status !== 'all')
  );
  const manualOrder = $derived(!activeFilterCount && sort === 'manual');
  const matches = $derived(
    filterTrackerTasks(
      board?.tasks ?? [],
      filters,
      filters.due === 'overdue' || filters.due === 'today' || filters.due === 'week'
        ? now
        : Date.now()
    )
  );
  const byLane = $derived.by(() => {
    const groups: Record<string, TrackerTask[]> = {};
    for (const task of matches) {
      const key = entityKey({ id: task.lane_id, origin_domain: task.lane_domain });
      (groups[key] ??= []).push(task);
    }
    for (const [key, tasks] of Object.entries(groups)) groups[key] = sortTrackerTasks(tasks, sort);
    return groups;
  });
  const visibleLanes = $derived(
    lanes.filter((lane) => !activeFilterCount || byLane[entityKey(lane)])
  );
  const allLanesVisible = $derived(visibleLanes.length === lanes.length);
  const canCreate = $derived(trackerHasPermission(board, TrackerPermission.CREATE_TASKS));
  const canEditOwn = $derived(trackerHasPermission(board, TrackerPermission.EDIT_OWN_TASKS));
  const canManageTasks = $derived(trackerHasPermission(board, TrackerPermission.MANAGE_TASKS));
  const guildRef = $derived(
    channel.guild_id && channel.guild_domain
      ? entityRef({ id: channel.guild_id, origin_domain: channel.guild_domain })
      : null
  );
  const canAssign = $derived(trackerHasPermission(board, TrackerPermission.ASSIGN_TASKS));
  const canManageTracker = $derived(trackerHasPermission(board, TrackerPermission.MANAGE_TRACKER));

  $effect(() => {
    const target = pendingDialogFocus;
    if (
      !target ||
      taskDialogOpen ||
      settingsOpen ||
      laneModalOpen ||
      confirmDeleteTarget ||
      actionBusy
    )
      return;
    pendingDialogFocus = null;
    void tick().then(() => {
      const destination = target.isConnected && !target.matches(':disabled') ? target : trackerRoot;
      destination?.focus({ preventScroll: true });
    });
  });

  onMount(() => {
    void reload(true);
    const clock = window.setInterval(() => (now = Date.now()), 30000);
    const client = authenticatedGateway.client;
    const receive = (event: Event) => {
      const dispatch = (event as CustomEvent<Dispatch>).detail;
      if (trackerDispatchRequiresRefresh(dispatch, channel.id, channel.origin_domain)) {
        scheduleRefresh();
      }
    };
    const sessionReset = () => scheduleRefresh(0);
    const refreshWhenVisible = () => {
      if (document.visibilityState === 'visible') scheduleRefresh(0);
    };
    client.addEventListener('dispatch', receive);
    client.addEventListener(GATEWAY_SESSION_RESET_EVENT, sessionReset);
    window.addEventListener('focus', refreshWhenVisible);
    document.addEventListener('visibilitychange', refreshWhenVisible);
    return () => {
      window.clearInterval(clock);
      clearDrag();
      loadController?.abort();
      if (refreshTimer !== null) window.clearTimeout(refreshTimer);
      client.removeEventListener('dispatch', receive);
      client.removeEventListener(GATEWAY_SESSION_RESET_EVENT, sessionReset);
      window.removeEventListener('focus', refreshWhenVisible);
      document.removeEventListener('visibilitychange', refreshWhenVisible);
    };
  });

  function userName(user: UserSummary | null): string {
    return user?.display_name?.trim() || user?.username || 'Unassigned';
  }

  function userInitial(user: UserSummary): string {
    return userName(user).slice(0, 1).toLocaleUpperCase();
  }

  function canEditTask(task: TrackerTask): boolean {
    return canManageTasks || (canEditOwn && trackerTaskBelongsToUser(task, currentUser));
  }

  function canChangeTaskAssignee(task: TrackerTask): boolean {
    return trackerCanChangeAssignee(task, currentUser, canAssign);
  }

  function taskEditMode(task: TrackerTask) {
    return trackerTaskEditMode(canEditTask(task), canChangeTaskAssignee(task));
  }

  function isVersionConflict(caught: unknown): boolean {
    return (
      caught instanceof ApiError &&
      (caught.status === 412 || caught.code === 'TRACKER_VERSION_CONFLICT')
    );
  }

  async function actionFailure(caught: unknown, fallback: string): Promise<string> {
    if (!isVersionConflict(caught)) return userErrorMessage(caught, fallback);
    const conflictedTaskKey = editingTask?.key ?? '';
    const taskEditorWasOpen = taskDialogOpen;
    const settingsWereOpen = settingsOpen;
    if (taskEditorWasOpen) hideTaskDialog();
    if (settingsWereOpen) hideSettingsDialog();
    const refreshed = await reload(false);
    if (taskEditorWasOpen) {
      const subject = conflictedTaskKey ? `${conflictedTaskKey} changed` : 'This task changed';
      return refreshed
        ? `${subject} elsewhere. Your action was not applied, and the editor was closed so its older fields cannot overwrite the latest task. Reopen the task to review and reapply your edits.`
        : `${subject} elsewhere. Your action was not applied, and the editor was closed to protect the newer task. Kaede could not load the latest version; retry the board refresh before editing it again.`;
    }
    if (settingsWereOpen) {
      return refreshed
        ? 'This tracker changed elsewhere. Your action was not applied, and board settings were closed so older values cannot overwrite the latest version. Reopen settings to review your change.'
        : 'This tracker changed elsewhere. Your action was not applied, and board settings were closed. Kaede could not load the latest version; retry the board refresh before editing it again.';
    }
    return refreshed
      ? 'This tracker changed on another device. The latest version is loaded; review your change and try again.'
      : 'This tracker changed on another device, but Kaede could not load the latest version. Retry the board refresh before making another change.';
  }

  function filteredTasks(lane: TrackerLane): TrackerTask[] {
    return byLane[entityKey(lane)] ?? [];
  }

  function laneForTask(task: TrackerTask): TrackerLane | null {
    return (
      lanes.find((lane) => lane.id === task.lane_id && lane.origin_domain === task.lane_domain) ??
      null
    );
  }

  function scheduleRefresh(delay = 140) {
    if (refreshTimer !== null) window.clearTimeout(refreshTimer);
    refreshTimer = window.setTimeout(() => {
      refreshTimer = null;
      void reload(false);
    }, delay);
  }

  async function reload(initial: boolean): Promise<boolean> {
    const generation = ++loadGeneration;
    loadController?.abort();
    const controller = new AbortController();
    loadController = controller;
    if (initial || !board) loading = true;
    else refreshing = true;
    loadError = '';
    try {
      const loaded = await fetchTracker(channel, controller.signal);
      if (generation !== loadGeneration || controller.signal.aborted) return false;
      board = loaded;
      return true;
    } catch (caught) {
      if (controller.signal.aborted || generation !== loadGeneration) return false;
      loadError = userErrorMessage(
        caught,
        $t('ui_could_not_load_this_task_tracker_try_again_3e33282f')
      );
      // A transient refresh failure may retain the last projection with a
      // visible stale-state warning. Revoked/missing access must instead stop
      // rendering cached tracker contents immediately.
      if (caught instanceof ApiError && [401, 403, 404].includes(caught.status)) board = null;
      return false;
    } finally {
      if (generation === loadGeneration) {
        loading = false;
        refreshing = false;
      }
    }
  }

  function resetFilters() {
    filters = { ...defaultTrackerFilters };
  }

  function toggleLane(lane: TrackerLane) {
    const key = entityKey(lane);
    if (collapsedLanes.has(key)) collapsedLanes.delete(key);
    else collapsedLanes.add(key);
  }

  function openCreateTask(lane: TrackerLane | null = null, trigger: HTMLElement | null = null) {
    const target = lane ?? lanes.find((candidate) => !candidate.completed) ?? lanes[0];
    if (!target || !canCreate) return;
    editingTask = null;
    taskDialogLane = target;
    taskCreateNonce = crypto.randomUUID();
    taskDialogTrigger = trigger;
    actionError = '';
    taskDialogOpen = true;
  }

  function openTask(task: TrackerTask, trigger: HTMLElement | null = null) {
    const target = laneForTask(task);
    if (!target) return;
    editingTask = task;
    taskDialogLane = target;
    taskCreateNonce = '';
    taskDialogTrigger = trigger;
    actionError = '';
    taskDialogOpen = true;
  }

  function hideTaskDialog() {
    pendingDialogFocus = taskDialogTrigger ?? trackerRoot;
    taskDialogOpen = false;
    editingTask = null;
    taskDialogLane = null;
    taskCreateNonce = '';
    taskDialogTrigger = null;
  }

  function closeTaskDialog() {
    if (actionBusy) return;
    hideTaskDialog();
    actionError = '';
  }

  function openSettings(trigger: HTMLElement | null = null) {
    settingsDialogTrigger = trigger;
    actionError = '';
    settingsOpen = true;
  }

  function hideSettingsDialog() {
    pendingDialogFocus = settingsDialogTrigger ?? trackerRoot;
    settingsOpen = false;
    settingsDialogTrigger = null;
  }

  function closeSettingsDialog() {
    if (actionBusy) return;
    hideSettingsDialog();
    actionError = '';
  }

  let assignmentTarget = $state.raw<{ task: TrackerTask; trigger: HTMLButtonElement } | null>(null);

  function showAssignment(dialog: HTMLDialogElement) {
    dialog.showModal();
    dialog.querySelector('input')?.focus();
  }

  function closeAssignment() {
    pendingDialogFocus = assignmentTarget?.trigger ?? trackerRoot;
    assignmentTarget = null;
  }

  async function assignTask(task: TrackerTask, assignee: string | null) {
    if (actionBusy || !assignmentTarget || !canChangeTaskAssignee(task)) return;
    closeAssignment();
    actionBusy = true;
    actionError = '';
    actionNotice = '';
    try {
      await updateTrackerTask(channel, task, { assignee_id: assignee });
      await reload(false);
      actionNotice = $t('tracker_save_done');
    } catch (caught) {
      actionError = await actionFailure(caught, $t('tracker_assignee_error'));
    } finally {
      actionBusy = false;
    }
  }

  const saveComments: SaveComments = async (key, entries) => {
    if (!editingTask || actionBusy) return null;
    actionBusy = true;
    actionError = '';
    try {
      const updated = await updateTrackerTask(channel, editingTask, {
        custom_values: { ...editingTask.custom_values, [key]: entries }
      });
      editingTask = updated;
      if (board)
        board.tasks = board.tasks.map((item) =>
          entityKey(item) === entityKey(updated) ? updated : item
        );
      return updated.custom_values?.[key] as TrackerComment[];
    } catch (caught) {
      actionError = isVersionConflict(caught)
        ? 'This task changed. Copy your draft and reopen the task to see the latest comments.'
        : userErrorMessage(caught, 'Could not save the comment. Try again.');
      return null;
    } finally {
      actionBusy = false;
    }
  };

  async function saveTask(
    request: CreateTrackerTaskRequest | UpdateTrackerTaskRequest,
    targetLane: TrackerLane
  ) {
    if (actionBusy) return;
    const target = editingTask;
    let detailsSavedBeforeMove = false;
    actionBusy = true;
    actionError = '';
    actionNotice = '';
    try {
      if (target) {
        let updated = await updateTrackerTask(channel, target, request as UpdateTrackerTaskRequest);
        if (updated.lane_id !== targetLane.id || updated.lane_domain !== targetLane.origin_domain) {
          detailsSavedBeforeMove = true;
          updated = await moveTrackerTask(
            channel,
            updated,
            targetLane,
            trackerTasksForLane(board, targetLane).length
          );
        }
      } else {
        await createTrackerTask(channel, {
          ...(request as CreateTrackerTaskRequest),
          client_nonce: taskCreateNonce || crypto.randomUUID()
        });
      }
      await reload(false);
      hideTaskDialog();
      actionNotice = $t('tracker_save_done');
    } catch (caught) {
      if (detailsSavedBeforeMove && target) {
        hideTaskDialog();
        const refreshed = await reload(false);
        actionError = isVersionConflict(caught)
          ? refreshed
            ? `The changes to ${target.key} were saved, but its status changed elsewhere before it could be moved. The editor was closed and the latest task is loaded; reopen it to review and retry the move.`
            : `The changes to ${target.key} were saved, but its status changed elsewhere before it could be moved. The editor was closed, but Kaede could not reload the latest task; retry the board refresh.`
          : refreshed
            ? `${userErrorMessage(caught, $t('ui_could_not_move_the_task_to_the_selected_statu_53dfe37c'))} The other task changes were saved. The editor was closed; reopen the latest task to retry the move.`
            : `${userErrorMessage(caught, $t('ui_could_not_move_the_task_to_the_selected_statu_53dfe37c'))} The other task changes were saved, but Kaede could not reload the latest task.`;
      } else {
        actionError = await actionFailure(
          caught,
          'Could not save the task. Review it and try again.'
        );
      }
    } finally {
      actionBusy = false;
    }
  }

  async function removeTask(target: TrackerTask | null = editingTask): Promise<boolean> {
    if (!target || actionBusy) return false;
    actionBusy = true;
    actionError = '';
    actionNotice = '';
    try {
      await deleteTrackerTask(channel, target);
      await reload(false);
      if (editingTask && entityKey(editingTask) === entityKey(target)) hideTaskDialog();
      actionNotice = 'Task deleted.';
      return true;
    } catch (caught) {
      actionError = await actionFailure(caught, 'Could not delete the task. Try again.');
      return false;
    } finally {
      actionBusy = false;
    }
  }

  function canMoveTask(task: TrackerTask, lane: TrackerLane): boolean {
    return (
      canEditTask(task) ||
      (canCreate && task.lane_id === lane.id && task.lane_domain === lane.origin_domain)
    );
  }

  function startPointer(event: PointerEvent, task: TrackerTask) {
    if (!event.isPrimary || event.button !== 0 || pointer) return;
    suppressClick = false;
    if ((!canCreate && !canEditTask(task)) || !manualOrder || actionBusy) return;
    if (event.pointerType === 'touch' && !(event.target as Element).closest('.drag-grip')) return;
    pointer = { id: event.pointerId, x: event.clientX, y: event.clientY, task };
    (event.currentTarget as HTMLElement).setPointerCapture(event.pointerId);
  }

  function locateDrop() {
    const hit = document.elementFromPoint(dragX, dragY);
    const lane = hit?.closest<HTMLElement>('[data-drop-lane]');
    dropLaneKey = lane && trackerRoot?.contains(lane) ? lane.dataset.dropLane! : '';
    const target = visibleLanes.find((candidate) => entityKey(candidate) === dropLaneKey);
    if (!pointer || !target || !canMoveTask(pointer.task, target)) {
      dropLaneKey = '';
      return;
    }
    const row = hit?.closest<HTMLElement>('[data-task-index]');
    if (row) {
      const bounds = row.getBoundingClientRect();
      dropIndex = Number(row.dataset.taskIndex) + Number(dragY > bounds.top + bounds.height / 2);
    } else if (hit?.closest('.lane-tasks') && lane) {
      const next = Array.from(lane.querySelectorAll<HTMLElement>('[data-task-index]')).find(
        (item) => item.getBoundingClientRect().top > dragY
      );
      dropIndex = Number(next?.dataset.taskIndex ?? lane.dataset.taskCount);
    } else {
      dropIndex = Number(lane?.dataset.taskCount ?? 0);
    }
  }

  function scrollWhileDragging() {
    if (!trackerRoot || (!draggedTaskKey && !draggedLaneKey)) return;
    const bounds = trackerRoot.getBoundingClientRect();
    if (
      dragX >= bounds.left &&
      dragX <= bounds.right &&
      dragY >= bounds.top &&
      dragY <= bounds.bottom
    ) {
      const bottom = Math.max(0, dragY - bounds.bottom + 48);
      const top = Math.max(0, bounds.top + 48 - dragY);
      if (bottom || top) {
        trackerRoot.scrollTop += (bottom - top) / 4;
        if (draggedTaskKey) locateDrop();
        else locateLaneDrop();
      }
    }
    scrollFrame = requestAnimationFrame(scrollWhileDragging);
  }

  function movePointer(event: PointerEvent) {
    if (pointer?.id !== event.pointerId) return;
    if (!draggedTaskKey && Math.hypot(event.clientX - pointer.x, event.clientY - pointer.y) < 5)
      return;
    dragX = event.clientX;
    dragY = event.clientY;
    if (!draggedTaskKey) {
      draggedTaskKey = entityKey(pointer.task);
      suppressClick = true;
      scrollFrame = requestAnimationFrame(scrollWhileDragging);
    }
    locateDrop();
  }

  function startLanePointer(event: PointerEvent, lane: TrackerLane) {
    if (!event.isPrimary || event.button !== 0 || pointer || lanePointer) return;
    suppressLaneClick = false;
    if (!canManageTracker || !allLanesVisible || actionBusy || lanes.length < 2) return;
    if (event.pointerType === 'touch' && !(event.target as Element).closest('.lane-drag-grip'))
      return;
    lanePointer = { id: event.pointerId, x: event.clientX, y: event.clientY, lane };
    (event.currentTarget as HTMLElement).setPointerCapture(event.pointerId);
  }

  function locateLaneDrop() {
    const laneElements = Array.from(
      trackerRoot?.querySelectorAll<HTMLElement>('[data-lane-index]') ?? []
    );
    if (!laneElements.length) {
      dropLaneBoundary = -1;
      return;
    }
    for (const element of laneElements) {
      const bounds = element.getBoundingClientRect();
      if (dragY < bounds.top + bounds.height / 2) {
        dropLaneBoundary = Number(element.dataset.laneIndex);
        return;
      }
    }
    dropLaneBoundary = laneElements.length;
  }

  function moveLanePointer(event: PointerEvent) {
    if (lanePointer?.id !== event.pointerId) return;
    if (
      !draggedLaneKey &&
      Math.hypot(event.clientX - lanePointer.x, event.clientY - lanePointer.y) < 5
    )
      return;
    dragX = event.clientX;
    dragY = event.clientY;
    if (!draggedLaneKey) {
      draggedLaneKey = entityKey(lanePointer.lane);
      suppressLaneClick = true;
      scrollFrame = requestAnimationFrame(scrollWhileDragging);
    }
    locateLaneDrop();
  }

  function releaseLanePointer(event: PointerEvent) {
    if (lanePointer?.id !== event.pointerId) return;
    dragX = event.clientX;
    dragY = event.clientY;
    locateLaneDrop();
    const lane = draggedLaneKey ? lanePointer.lane : null;
    const boundary = dropLaneBoundary;
    clearDrag();
    if (!lane || !canManageTracker || !allLanesVisible || actionBusy) return;
    const position = trackerLaneDropPosition(lane, lanes, boundary);
    if (position === null) return;
    void moveLane(lane, position);
  }

  function clearDrag() {
    cancelAnimationFrame(scrollFrame);
    pointer = null;
    lanePointer = null;
    draggedTaskKey = '';
    draggedLaneKey = '';
    dropLaneKey = '';
    dropIndex = -1;
    dropLaneBoundary = -1;
  }

  function releasePointer(event: PointerEvent) {
    if (pointer?.id !== event.pointerId) return;
    dragX = event.clientX;
    dragY = event.clientY;
    locateDrop();
    const task = draggedTaskKey ? pointer.task : null;
    const lane = visibleLanes.find((candidate) => entityKey(candidate) === dropLaneKey);
    const index = dropIndex;
    clearDrag();
    if (!task || !lane || !manualOrder || actionBusy || !canMoveTask(task, lane)) return;
    const position = trackerDropPosition(task, lane, trackerTasksForLane(board, lane), index);
    if (position === null) return;
    void moveTask(task, lane, position);
    if (!window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
      void tick().then(() =>
        document
          .getElementById(taskDomId(task))
          ?.animate(
            [
              { transform: 'translateY(-5px)', backgroundColor: 'var(--accent-soft)' },
              { transform: 'none' }
            ],
            { duration: 220, easing: 'ease-out' }
          )
      );
    }
  }

  async function moveTask(task: TrackerTask, lane: TrackerLane, position: number) {
    if (!board || !canMoveTask(task, lane) || actionBusy) return;
    if (!manualOrder && task.lane_id === lane.id && task.lane_domain === lane.origin_domain) return;
    const previous = board;
    board = moveTaskInBoard(board, entityKey(task), lane, position);
    actionBusy = true;
    actionError = '';
    actionNotice = '';
    try {
      await moveTrackerTask(channel, task, lane, position);
      await reload(false);
      actionNotice = `${task.key} moved to ${lane.name}.`;
    } catch (caught) {
      if (!isVersionConflict(caught)) board = previous;
      actionError = await actionFailure(
        caught,
        'Could not move the task. The previous order was restored.'
      );
    } finally {
      actionBusy = false;
    }
  }

  async function saveSettings(patch: { key_prefix?: string; custom_fields?: TrackerField[] }) {
    if (!board || actionBusy) return;
    actionBusy = true;
    actionError = '';
    actionNotice = '';
    try {
      board = await updateTracker(channel, board.version, patch);
      actionNotice = 'Tracker settings saved.';
    } catch (caught) {
      actionError = await actionFailure(caught, 'Could not update the board settings. Try again.');
    } finally {
      actionBusy = false;
    }
  }

  async function addLane(request: {
    name: string;
    color: number;
    completed?: boolean;
  }): Promise<boolean> {
    if (actionBusy) return false;
    actionBusy = true;
    actionError = '';
    actionNotice = '';
    try {
      await createTrackerLane(channel, request);
      await reload(false);
      actionNotice = 'Status created.';
      return true;
    } catch (caught) {
      actionError = await actionFailure(caught, 'Could not create the status. Try again.');
      return false;
    } finally {
      actionBusy = false;
    }
  }

  async function saveLane(
    lane: TrackerLane,
    patch: { name?: string; color?: number; completed?: boolean }
  ): Promise<boolean> {
    if (actionBusy) return false;
    actionBusy = true;
    actionError = '';
    actionNotice = '';
    try {
      await updateTrackerLane(channel, lane, patch);
      actionNotice = 'Status saved.';
      await reload(false);
      return true;
    } catch (caught) {
      actionError = await actionFailure(caught, 'Could not update the status. Try again.');
      return false;
    } finally {
      actionBusy = false;
    }
  }

  async function moveLane(lane: TrackerLane, position: number) {
    if (actionBusy || !allLanesVisible) return;
    const previous = board;
    if (board) board = moveLaneInBoard(board, entityKey(lane), position);
    actionBusy = true;
    actionError = '';
    actionNotice = '';
    try {
      await moveTrackerLane(channel, lane, position);
      await reload(false);
      actionNotice = `${lane.name} moved to position ${position + 1}.`;
    } catch (caught) {
      if (!isVersionConflict(caught)) board = previous;
      actionError = await actionFailure(caught, 'Could not reorder the status. Try again.');
    } finally {
      actionBusy = false;
    }
  }

  async function removeLane(lane: TrackerLane): Promise<boolean> {
    if (actionBusy) return false;
    actionBusy = true;
    actionError = '';
    actionNotice = '';
    try {
      await deleteTrackerLane(channel, lane);
      await reload(false);
      actionNotice = 'Status deleted.';
      return true;
    } catch (caught) {
      actionError = await actionFailure(
        caught,
        'Could not delete the status. Move its tasks elsewhere and try again.'
      );
      return false;
    } finally {
      actionBusy = false;
    }
  }

  function deleteLaneBlockReason(lane: TrackerLane): string {
    if (lane.task_count > 0) return 'Move or delete every task first';
    if (lanes.length <= 1) return 'A tracker must keep at least one status';
    return '';
  }

  function parseLaneColor(value: string): number {
    return Number.parseInt(value.replace(/^#/, ''), 16);
  }

  const editLaneDirty = $derived(
    editingLane
      ? editLaneName.trim() !== editingLane.name ||
          parseLaneColor(editLaneColor) !== editingLane.color ||
          editLaneCompleted !== editingLane.completed
      : Boolean(editLaneName.trim())
  );

  function openLaneModal(lane: TrackerLane | null, trigger: HTMLElement | null = null) {
    if (!canManageTracker) return;
    editingLane = lane;
    editLaneName = lane?.name ?? '';
    editLaneColor = lane ? trackerColor(lane.color) : '#3b82f6';
    editLaneCompleted = lane?.completed ?? false;
    laneModalTrigger = trigger;
    actionError = '';
    laneModalOpen = true;
    void tick().then(() => laneNameInput?.focus());
  }

  function closeLaneModal() {
    if (actionBusy) return;
    pendingDialogFocus = laneModalTrigger ?? trackerRoot;
    laneModalOpen = false;
    editingLane = null;
    laneModalTrigger = null;
    actionError = '';
  }

  async function submitLaneModal() {
    const trimmed = editLaneName.trim();
    if (!trimmed || actionBusy || !editLaneDirty) return;
    const color = parseLaneColor(editLaneColor);
    const saved = editingLane
      ? await saveLane(editingLane, { name: trimmed, color, completed: editLaneCompleted })
      : await addLane({ name: trimmed, color, completed: editLaneCompleted });
    if (saved) {
      pendingDialogFocus = laneModalTrigger ?? trackerRoot;
      laneModalOpen = false;
      editingLane = null;
      laneModalTrigger = null;
    }
  }

  function openDeleteConfirm(
    target: { kind: 'lane'; lane: TrackerLane } | { kind: 'task'; task: TrackerTask },
    trigger: HTMLElement | null = null
  ) {
    confirmDeleteTarget = target;
    confirmDeleteTrigger = trigger;
    actionError = '';
  }

  function closeDeleteConfirm() {
    if (actionBusy) return;
    pendingDialogFocus = confirmDeleteTrigger ?? trackerRoot;
    confirmDeleteTarget = null;
    confirmDeleteTrigger = null;
    actionError = '';
  }

  async function submitDeleteConfirm() {
    if (!confirmDeleteTarget || actionBusy) return;
    const target = confirmDeleteTarget;
    const deleted =
      target.kind === 'lane' ? await removeLane(target.lane) : await removeTask(target.task);
    if (deleted) {
      pendingDialogFocus = confirmDeleteTrigger ?? trackerRoot;
      confirmDeleteTarget = null;
      confirmDeleteTrigger = null;
    }
  }

  function copyTaskKey(task: TrackerTask) {
    void navigator.clipboard
      ?.writeText(task.key)
      .then(() => {
        actionNotice = `Copied ${task.key}.`;
      })
      .catch(() => {
        actionError = `Could not copy ${task.key}.`;
      });
  }

  function expandAllLanes() {
    collapsedLanes.clear();
  }

  function collapseAllLanes() {
    for (const lane of visibleLanes) collapsedLanes.add(entityKey(lane));
  }

  function closeContextMenu(restoreFocus = false) {
    const trigger = contextMenu?.trigger ?? null;
    contextMenu = null;
    if (restoreFocus && trigger?.isConnected) {
      void tick().then(() => trigger.focus({ preventScroll: true }));
    }
  }

  function openTaskContextMenu(event: MouseEvent, task: TrackerTask, lane: TrackerLane) {
    if (shouldAllowNativeContextMenu(event.target)) return;
    event.preventDefault();
    event.stopPropagation();
    contextMenu = {
      kind: 'task',
      taskKey: entityKey(task),
      laneKey: entityKey(lane),
      x: event.clientX,
      y: event.clientY,
      trigger: event.currentTarget as HTMLElement
    };
  }

  function openLaneContextMenu(event: MouseEvent, lane: TrackerLane) {
    if (shouldAllowNativeContextMenu(event.target)) return;
    event.preventDefault();
    event.stopPropagation();
    contextMenu = {
      kind: 'lane',
      laneKey: entityKey(lane),
      x: event.clientX,
      y: event.clientY,
      trigger: event.currentTarget as HTMLElement
    };
  }

  function openBoardContextMenu(event: MouseEvent) {
    if (shouldAllowNativeContextMenu(event.target)) return;
    event.preventDefault();
    contextMenu = {
      kind: 'board',
      x: event.clientX,
      y: event.clientY,
      trigger: event.currentTarget as HTMLElement
    };
  }

  function handleLaneContextMenuKey(event: KeyboardEvent, lane: TrackerLane) {
    if (event.key !== 'ContextMenu' && !(event.shiftKey && event.key === 'F10')) return;
    event.preventDefault();
    const trigger = event.currentTarget as HTMLElement;
    const bounds = trigger.getBoundingClientRect();
    contextMenu = {
      kind: 'lane',
      laneKey: entityKey(lane),
      x: bounds.left + 12,
      y: bounds.bottom + 4,
      trigger
    };
  }

  function handleTaskContextMenuKey(event: KeyboardEvent, task: TrackerTask, lane: TrackerLane) {
    if (event.key !== 'ContextMenu' && !(event.shiftKey && event.key === 'F10')) return;
    event.preventDefault();
    const trigger = event.currentTarget as HTMLElement;
    const bounds = trigger.getBoundingClientRect();
    contextMenu = {
      kind: 'task',
      taskKey: entityKey(task),
      laneKey: entityKey(lane),
      x: bounds.left + 12,
      y: bounds.bottom + 4,
      trigger
    };
  }

  const resolvedContextMenu = $derived.by(
    (): { label: string; items: ContextMenuItem[] } | null => {
      const activeMenu = contextMenu;
      if (!activeMenu) return null;

      if (activeMenu.kind === 'task') {
        const task = board?.tasks.find((candidate) => entityKey(candidate) === activeMenu.taskKey);
        const lane =
          lanes.find((candidate) => entityKey(candidate) === activeMenu.laneKey) ??
          (task ? laneForTask(task) : null);
        if (!task || !lane) return null;
        const mode = taskEditMode(task);
        const editable = canEditTask(task);
        const laneTasks = filteredTasks(lane);
        const taskIndex = laneTasks.findIndex(
          (candidate) => entityKey(candidate) === entityKey(task)
        );
        const otherLanes = lanes.filter((candidate) => entityKey(candidate) !== entityKey(lane));
        const trigger = activeMenu.trigger;
        const items: ContextMenuItem[] = [
          {
            id: 'open-task',
            label:
              mode === 'read-only'
                ? $t('ui_task_details_c13142f7')
                : mode === 'assignment'
                  ? $t('ui_assign_task_46af52bb')
                  : $t('ui_edit_task_cf1368a3'),
            icon: mode === 'read-only' ? 'kanban' : 'edit',
            disabled: actionBusy,
            onSelect: () => openTask(task, trigger)
          },
          {
            id: 'report-task',
            label: reportedRef === entityKey(task) ? $t('report_submitted') : $t('report_task'),
            icon: 'shield',
            disabled: reportedRef === entityKey(task),
            onSelect: () => {
              reportTarget = { ref: entityKey(task), name: task.title };
            }
          },
          {
            id: 'copy-task-key',
            label: $t('tracker_copy_task', { name: task.key }),
            icon: 'copy',
            onSelect: () => copyTaskKey(task)
          }
        ];

        if (canMoveTask(task, lane) && manualOrder) {
          items.push(
            { kind: 'separator', id: 'sep-task-order' },
            {
              id: 'move-task-up',
              label: $t('ui_move_up_c66feb5e'),
              disabled: actionBusy || taskIndex <= 0,
              onSelect: () => void moveTask(task, lane, taskIndex - 1)
            },
            {
              id: 'move-task-down',
              label: $t('ui_move_down_40bb50da'),
              disabled: actionBusy || taskIndex < 0 || taskIndex >= laneTasks.length - 1,
              onSelect: () => void moveTask(task, lane, taskIndex + 1)
            }
          );
        }

        if (editable) {
          if (otherLanes.length > 0) {
            items.push(
              { kind: 'separator', id: 'sep-task-move' },
              { kind: 'header', id: 'header-task-move', label: $t('tracker_move_target') }
            );
            for (const targetLane of otherLanes) {
              items.push({
                id: `move-to-${entityKey(targetLane)}`,
                label: targetLane.name,
                disabled: actionBusy,
                onSelect: () =>
                  void moveTask(task, targetLane, trackerTasksForLane(board, targetLane).length)
              });
            }
          }

          items.push(
            { kind: 'separator', id: 'sep-task-delete' },
            {
              id: 'delete-task',
              label: $t('tracker_delete_task'),
              icon: 'trash',
              danger: true,
              disabled: actionBusy,
              onSelect: () => openDeleteConfirm({ kind: 'task', task }, trigger)
            }
          );
        }

        return { label: $t('tracker_task_menu', { name: task.key }), items };
      }

      if (activeMenu.kind === 'lane') {
        const lane = lanes.find((candidate) => entityKey(candidate) === activeMenu.laneKey);
        if (!lane) return null;
        const laneIndex = lanes.findIndex((candidate) => entityKey(candidate) === entityKey(lane));
        const collapsed = collapsedLanes.has(entityKey(lane));
        const deleteBlocked = deleteLaneBlockReason(lane);
        const trigger = activeMenu.trigger;
        const items: ContextMenuItem[] = [];

        if (canCreate) {
          items.push({
            id: 'create-task-in-lane',
            label: $t('tracker_create_here', { name: lane.name }),
            icon: 'plus',
            disabled: actionBusy,
            onSelect: () => openCreateTask(lane, trigger)
          });
        }

        items.push({
          id: 'toggle-lane',
          label: collapsed ? $t('tracker_expand_lane') : $t('tracker_collapse_lane'),
          icon: collapsed ? 'chevron-down' : 'chevron-right',
          onSelect: () => toggleLane(lane)
        });

        if (canManageTracker) {
          items.push(
            { kind: 'separator', id: 'sep-lane-manage' },
            {
              id: 'edit-lane',
              label: $t('tracker_edit_lane'),
              icon: 'edit',
              disabled: actionBusy,
              onSelect: () => openLaneModal(lane, trigger)
            },
            {
              id: 'move-lane-up',
              label: $t('tracker_lane_up'),
              disabled: actionBusy || !allLanesVisible || laneIndex <= 0,
              onSelect: () => void moveLane(lane, laneIndex - 1)
            },
            {
              id: 'move-lane-down',
              label: $t('tracker_lane_down'),
              disabled:
                actionBusy || !allLanesVisible || laneIndex < 0 || laneIndex >= lanes.length - 1,
              onSelect: () => void moveLane(lane, laneIndex + 1)
            },
            {
              id: 'toggle-lane-completed',
              label: lane.completed ? $t('tracker_unmark_done') : $t('tracker_mark_done'),
              icon: 'check',
              disabled: actionBusy,
              onSelect: () => void saveLane(lane, { completed: !lane.completed })
            },
            {
              id: 'delete-lane',
              label: $t('ui_delete_status_bb9cdd89'),
              icon: 'trash',
              danger: true,
              disabled: actionBusy || Boolean(deleteBlocked),
              title: deleteBlocked || $t('ui_delete_status_bb9cdd89'),
              subtitle: deleteBlocked || undefined,
              onSelect: () => openDeleteConfirm({ kind: 'lane', lane }, trigger)
            },
            { kind: 'separator', id: 'sep-lane-settings' },
            {
              id: 'open-board-settings',
              label: $t('ui_board_settings_f6275e06'),
              icon: 'settings',
              disabled: actionBusy,
              onSelect: () => openSettings(trigger)
            }
          );
        } else {
          items.push(
            { kind: 'separator', id: 'sep-lane-refresh' },
            {
              id: 'refresh-board',
              label: $t('tracker_refresh_board'),
              icon: 'kanban',
              disabled: refreshing || loading,
              onSelect: () => void reload(false)
            }
          );
        }

        return { label: $t('tracker_status_menu', { name: lane.name }), items };
      }

      const trigger = activeMenu.trigger;
      const items: ContextMenuItem[] = [];
      if (canCreate && lanes.length > 0) {
        items.push({
          id: 'board-create-task',
          label: $t('ui_create_task_6f541e1b'),
          icon: 'plus',
          disabled: actionBusy,
          onSelect: () => openCreateTask(null, trigger)
        });
      }
      if (canManageTracker && board) {
        items.push(
          {
            id: 'board-add-lane',
            label: $t('ui_add_status_6d04ba00'),
            icon: 'plus',
            disabled: actionBusy,
            onSelect: () => openLaneModal(null, trigger)
          },
          {
            id: 'board-settings',
            label: $t('ui_board_settings_f6275e06'),
            icon: 'settings',
            disabled: actionBusy,
            onSelect: () => openSettings(trigger)
          }
        );
      }
      if (visibleLanes.length > 0) {
        const anyCollapsed = visibleLanes.some((lane) => collapsedLanes.has(entityKey(lane)));
        const anyExpanded = visibleLanes.some((lane) => !collapsedLanes.has(entityKey(lane)));
        if (items.length > 0) items.push({ kind: 'separator', id: 'sep-board-lanes' });
        if (anyCollapsed) {
          items.push({
            id: 'expand-all-lanes',
            label: $t('tracker_expand_all'),
            icon: 'chevron-down',
            onSelect: expandAllLanes
          });
        }
        if (anyExpanded) {
          items.push({
            id: 'collapse-all-lanes',
            label: $t('tracker_collapse_all'),
            icon: 'chevron-right',
            onSelect: collapseAllLanes
          });
        }
      }
      if (activeFilterCount > 0) {
        items.push({
          id: 'clear-filters',
          label: $t('ui_clear_filters_7179ea00'),
          icon: 'x',
          onSelect: resetFilters
        });
      }
      if (items.length > 0) items.push({ kind: 'separator', id: 'sep-board-refresh' });
      items.push({
        id: 'board-refresh',
        label: $t('tracker_refresh_board'),
        icon: 'kanban',
        disabled: refreshing || loading,
        onSelect: () => void reload(false)
      });

      return { label: $t('tracker_board_menu'), items };
    }
  );

  function priorityLabel(priority: TrackerPriority): string {
    if (priority === 'none') return 'None';
    if (priority === 'medium') return 'Mid';
    return `${priority.slice(0, 1).toLocaleUpperCase()}${priority.slice(1)}`;
  }

  function priorityDescription(priority: TrackerPriority): string {
    return priority === 'none' ? 'No priority' : `${priorityLabel(priority)} priority`;
  }

  function taskDomId(task: TrackerTask): string {
    const identity = `${task.id}-${task.origin_domain}`.replace(/[^a-zA-Z0-9_-]/g, '-');
    return `tracker-task-${identity}`;
  }

  function laneGlyph(lane: TrackerLane): string {
    if (lane.completed || lane.kind === 'completed') return '✓';
    if (lane.kind === 'planned') return '🚀';
    if (lane.kind === 'in_progress') return '◷';
    if (lane.kind === 'backlog') return '▣';
    return '○';
  }

  function duePresentation(
    task: TrackerTask
  ): { label: string; accessibleLabel: string; overdue: boolean } | null {
    if (!task.due_at) return null;
    const due = new Date(task.due_at);
    if (Number.isNaN(due.valueOf())) return null;
    return {
      label: new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric' }).format(due),
      accessibleLabel: new Intl.DateTimeFormat(undefined, {
        dateStyle: 'medium',
        timeStyle: 'short'
      }).format(due),
      overdue: !task.completed_at && due.valueOf() < now
    };
  }
</script>

{#if reportTarget}
  <ContentReportDialog
    title={$t('report_task')}
    name={reportTarget.name}
    target={{ type: 'task', ref: reportTarget.ref }}
    onClose={(submitted) => {
      if (submitted && reportTarget) {
        reportedRef = reportTarget.ref;
        actionNotice = $t('report_submitted');
      }
      reportTarget = null;
    }}
  />
{/if}

<Toast message={actionNotice} onDismiss={() => (actionNotice = '')} />

<svelte:window
  onblur={clearDrag}
  onlostpointercapture={(event) => {
    if (pointer?.id === event.pointerId || lanePointer?.id === event.pointerId) clearDrag();
  }}
  onkeydown={(event) => {
    if (event.key === 'Escape') clearDrag();
  }}
/>

{#if (draggedTaskKey && pointer) || (draggedLaneKey && lanePointer)}
  <div
    class="task-drag-preview"
    aria-hidden="true"
    style:left={`clamp(8px, ${dragX + 12}px, 100vw - min(16rem, 80vw) - 8px)`}
    style:top={`min(${dragY + 12}px, 100dvh - 3rem)`}
  >
    {pointer ? pointer.task.title : lanePointer?.lane.name}
  </div>
{/if}

<section
  bind:this={trackerRoot}
  class="task-tracker"
  tabindex="-1"
  aria-labelledby="task-tracker-title"
  oncontextmenu={openBoardContextMenu}
>
  <span class="visually-hidden" aria-live="polite">{actionNotice}</span>
  <header class="tracker-heading">
    <div class="tracker-title-group">
      {#if onOpenNavigation}
        <button
          class="tracker-mobile-navigation"
          type="button"
          aria-label={$t('ui_open_guild_navigation_5f6c9c31')}
          aria-controls="guild-channel-navigation"
          onclick={(event) => onOpenNavigation?.(event.currentTarget)}
        >
          <span></span><span></span><span></span>
        </button>
      {/if}
      <div>
        <span class="tracker-eyebrow">{$t('ui_task_tracker_b7794464')}</span>
        <h1 id="task-tracker-title">{channel.name ?? $t('ui_tasks_b3a60e61')}</h1>
        {#if channel.topic}<p>{channel.topic}</p>{/if}
      </div>
    </div>
    <div class="tracker-heading-actions">
      {#if refreshing}<span class="refreshing-label" role="status"
          >{$t('ui_refreshing_1c0def7b')}</span
        >{/if}
      {#if onToggleMembers}
        <button
          class:active={memberRosterOpen}
          class="settings-action member-action"
          type="button"
          aria-label={memberRosterOpen
            ? $t('ui_hide_member_list_367ab366')
            : $t('ui_show_member_list_466240e0')}
          aria-pressed={memberRosterOpen}
          title={memberRosterOpen
            ? $t('ui_hide_member_list_367ab366')
            : $t('ui_show_member_list_466240e0')}
          onclick={onToggleMembers}
        >
          <Icon name="users" size={19} />
        </button>
      {/if}
      {#if canManageTracker && board}
        <button
          class="settings-action"
          type="button"
          aria-label={$t('ui_manage_tracker_statuses_and_task_keys_e24cdd85')}
          title={$t('ui_board_settings_f6275e06')}
          onclick={(event) => openSettings(event.currentTarget)}
        >
          <Icon name="settings" size={19} />
        </button>
      {/if}
      {#if canCreate}
        <button
          class="add-task"
          type="button"
          aria-label={$t('ui_create_task_6f541e1b')}
          title={$t('ui_create_task_6f541e1b')}
          disabled={!lanes.length || actionBusy}
          onclick={(event) => openCreateTask(null, event.currentTarget)}
        >
          <Icon name="plus" size={23} strokeWidth={2} />
        </button>
      {/if}
    </div>
  </header>

  <div class="tracker-toolbar" class:expanded role="search">
    <label class="tracker-search">
      <Icon name="search" size={18} />
      <input
        type="search"
        bind:value={filters.query}
        aria-label={$t('ui_search_tasks_46c6f1de')}
        placeholder={$t('ui_search_tasks_46c6f1de')}
      />
    </label>
    <label class="sort-label"
      ><span>{$t('tracker_sort_by')}</span>
      <select
        class="task-sort"
        bind:value={sort}
        aria-label={$t('tracker_sort')}
        title={$t('tracker_sort')}
      >
        {#each trackerSorts as order (order)}
          <option value={order}>{$t('tracker_' + order)}</option>
        {/each}
      </select>
    </label>
    <button
      type="button"
      aria-expanded={expanded}
      class:active={expanded || activeFilterCount > 0}
      onclick={() => (expanded = !expanded)}
    >
      {$t('tracker_filters')}{activeFilterCount ? ' (' + activeFilterCount + ')' : ''}
      <Icon name={expanded ? 'chevron-down' : 'chevron-right'} size={16} />
    </button>
    {#if activeFilterCount}
      <span role="status"
        >{$t('tracker_results', { count: matches.length, total: board?.tasks.length ?? 0 })}</span
      >
      <button type="button" onclick={resetFilters}>{$t('ui_clear_filters_7179ea00')}</button>
    {/if}
    {#if expanded}
      <div class="filter-fields">
        <label>
          <span>{$t('ui_priority_d60dbba0')}</span>
          <select bind:value={filters.priority} aria-label={$t('ui_filter_by_priority_48b74b8f')}>
            <option value="all">{$t('ui_all_priorities_423775b6')}</option>
            <option value="urgent">{$t('ui_urgent_1b015904')}</option>
            <option value="high">{$t('ui_high_c4ebc6d4')}</option>
            <option value="medium">{$t('ui_medium_8e588cd1')}</option>
            <option value="low">{$t('ui_low_f793de20')}</option>
            <option value="none">{$t('ui_no_priority_40588e19')}</option>
          </select>
        </label>

        {#each ['creator', 'assignee'] as role (role)}
          {@const author = role === 'creator'}
          {@const users = author ? creators : assignees}
          {@const field = author ? 'creator' : 'assignee'}
          <label>
            {author ? $t('tracker_author') : $t('ui_assignee_5e20d20e')}
            <select bind:value={filters[field]}>
              <option value=""
                >{author ? $t('tracker_authors') : $t('ui_all_assignees_c095ce22')}</option
              >
              {#if !author}<option value="unassigned">{$t('ui_unassigned_14d33bd0')}</option>{/if}
              {#if filters[field] && filters[field] !== 'unassigned' && !users.some((user) => entityKey(user) === filters[field])}
                <option value={filters[field]} disabled>{$t('tracker_missing')}</option>
              {/if}
              {#each users as user (entityKey(user))}
                <option value={entityKey(user)}>{userName(user)} · {user.handle}</option>
              {/each}
            </select>
          </label>
        {/each}
        <label
          >{$t('tracker_date')}
          <select bind:value={filters.due}>
            {#each trackerDates as date (date)}<option value={date}>{$t('tracker_' + date)}</option
              >{/each}
          </select>
        </label>
        <label
          >{$t('tracker_status')}
          <select bind:value={filters.status}>
            <option value="all">{$t('tracker_all')}</option>
            <option value="open">{$t('tracker_open')}</option>
            <option value="completed">{$t('tracker_completed')}</option>
          </select>
        </label>
      </div>
    {/if}
    {#if !manualOrder && (canCreate || canManageTasks || canEditOwn)}
      <small>{$t('tracker_reorder')}</small>
    {/if}
  </div>

  {#if actionError && !taskDialogOpen && !settingsOpen && !laneModalOpen && !confirmDeleteTarget}
    <div class="tracker-action-error" role="alert">
      <span>{actionError}</span>
      <button type="button" onclick={() => (actionError = '')}>{$t('ui_dismiss_48845bff')}</button>
    </div>
  {/if}

  {#if loadError && board}
    <div class="tracker-refresh-error" role="alert">
      <Icon name="kanban" size={18} />
      <span
        ><strong>{$t('ui_board_refresh_failed_42d4aff9')}</strong>
        {$t('ui_value0_the_tasks_below_may_be_out_of_date_c078bf4b', {
          value0: String(loadError)
        })}</span
      >
      <button type="button" disabled={refreshing} onclick={() => void reload(false)}>
        {refreshing ? $t('ui_retrying_a16c8b1c') : $t('ui_retry_942087cc')}
      </button>
    </div>
  {/if}

  {#if loading}
    <div class="tracker-loading" role="status" aria-label={$t('ui_loading_task_tracker_4db56a26')}>
      {#each [0, 1, 2] as skeleton (skeleton)}
        <div><span></span><span></span><span></span></div>
      {/each}
    </div>
  {:else if loadError && !board}
    <div class="tracker-state tracker-state-error" role="alert">
      <Icon name="kanban" size={32} />
      <strong>{$t('ui_task_tracker_unavailable_36d67774')}</strong>
      <p>{loadError}</p>
      <button type="button" onclick={() => void reload(true)}>{$t('ui_retry_942087cc')}</button>
    </div>
  {:else if board && !lanes.length}
    <div class="tracker-state">
      <Icon name="kanban" size={32} />
      <strong>{$t('ui_no_statuses_yet_a31681b9')}</strong>
      <p>
        {canManageTracker
          ? $t('ui_create_a_status_to_start_organizing_work_89ad5d55')
          : $t('ui_a_tracker_manager_needs_to_create_the_first_s_63bc668b')}
      </p>
      {#if canManageTracker}<button
          type="button"
          onclick={(event) => openSettings(event.currentTarget)}
          >{$t('ui_manage_statuses_0094e371')}</button
        >{/if}
    </div>
  {:else if board}
    <div class="tracker-lanes" aria-label={$t('ui_task_statuses_0e798df6')}>
      {#each visibleLanes as lane, laneIndex (entityKey(lane))}
        {@const tasks = filteredTasks(lane)}
        {@const collapsed = collapsedLanes.has(entityKey(lane))}
        {@const laneMovable = canManageTracker && allLanesVisible && lanes.length > 1}
        <section
          class:dragging={draggedLaneKey === entityKey(lane)}
          class:drop-target={dropLaneKey === entityKey(lane)}
          class:lane-drop-before={draggedLaneKey !== '' && dropLaneBoundary === laneIndex}
          class:lane-drop-after={draggedLaneKey !== '' &&
            dropLaneBoundary === visibleLanes.length &&
            laneIndex + 1 === visibleLanes.length}
          class:completed-lane={lane.completed}
          class="tracker-lane"
          style:--lane-color={trackerColor(lane.color)}
          aria-labelledby={`tracker-lane-${lane.id}`}
          data-drop-lane={entityKey(lane)}
          data-lane-index={laneIndex}
          data-task-count={tasks.length}
          oncontextmenu={(event) => openLaneContextMenu(event, lane)}
        >
          <header class="lane-heading">
            <button
              class="lane-toggle"
              class:grabbable={laneMovable && !actionBusy}
              type="button"
              aria-expanded={!collapsed}
              aria-controls={`tracker-lane-tasks-${lane.id}`}
              onpointerdown={(event) => startLanePointer(event, lane)}
              onpointermove={moveLanePointer}
              onpointerup={releaseLanePointer}
              ondragstart={(event) => event.preventDefault()}
              onkeydown={(event) => handleLaneContextMenuKey(event, lane)}
              onclick={(event) => {
                if (!event.detail || !suppressLaneClick) toggleLane(lane);
              }}
            >
              {#if laneMovable && !actionBusy}
                <span class="lane-drag-grip" aria-hidden="true"></span>
              {/if}
              <Icon name={collapsed ? 'chevron-right' : 'chevron-down'} size={16} />
              <span class="lane-state-icon" aria-hidden="true">{laneGlyph(lane)}</span>
              <strong id={`tracker-lane-${lane.id}`}>{lane.name}</strong>
            </button>
            <div>
              <span
                class="lane-count"
                aria-label={$t('tracker_results', { count: tasks.length, total: lane.task_count })}
                >{activeFilterCount ? `${tasks.length} / ${lane.task_count}` : tasks.length}</span
              >
              {#if canCreate}
                <button
                  class="lane-add"
                  type="button"
                  aria-label={`Create a task in ${lane.name}`}
                  title={`Add task to ${lane.name}`}
                  onclick={(event) => openCreateTask(lane, event.currentTarget)}
                >
                  <Icon name="plus" size={17} />
                </button>
              {/if}
            </div>
          </header>

          {#if !collapsed}
            <div class="lane-tasks" id={`tracker-lane-tasks-${lane.id}`}>
              {#each tasks as task, index (entityKey(task))}
                {@const due = duePresentation(task)}
                {@const movable = canMoveTask(task, lane) && manualOrder}
                {@const canChangeStatus = canEditTask(task) && lanes.length > 1}
                {@const assigneeLabel = task.assignee
                  ? userName(task.assignee)
                  : $t('ui_unassigned_14d33bd0')}
                {@const taskId = taskDomId(task)}
                <article
                  class:dragging={draggedTaskKey === entityKey(task)}
                  class:overdue={due?.overdue}
                  class="tracker-task"
                  id={taskId}
                  data-task-index={index}
                  class:drop-before={dropLaneKey === entityKey(lane) && dropIndex === index}
                  class:drop-after={dropLaneKey === entityKey(lane) &&
                    dropIndex === tasks.length &&
                    index + 1 === tasks.length}
                  oncontextmenu={(event) => openTaskContextMenu(event, task, lane)}
                >
                  <button
                    class="task-summary"
                    type="button"
                    aria-labelledby={`${taskId}-key ${taskId}-title`}
                    aria-describedby={`${taskId}-details`}
                    title={task.description || task.title}
                    class:has-grip={movable}
                    class:grabbable={movable && !actionBusy}
                    onpointerdown={(event) => startPointer(event, task)}
                    onpointermove={movePointer}
                    onpointerup={releasePointer}
                    ondragstart={(event) => event.preventDefault()}
                    onkeydown={(event) => handleTaskContextMenuKey(event, task, lane)}
                    onclick={(event) => {
                      if (!event.detail || !suppressClick) openTask(task, event.currentTarget);
                    }}
                  >
                    {#if movable && !actionBusy}
                      <span class="drag-grip" aria-hidden="true" title={$t('ui_drag_to_move_task')}
                      ></span>
                    {/if}
                    <span
                      class:priority-none={task.priority === 'none'}
                      class={`task-priority priority-${task.priority}`}
                    >
                      {priorityLabel(task.priority)}
                    </span>
                    <code id={`${taskId}-key`}>{task.key}</code>
                    <span class="task-lane-mark" aria-hidden="true">{laneGlyph(lane)}</span>
                    <span class="task-title" id={`${taskId}-title`}>{task.title}</span>
                    {#if due}
                      <time class:overdue={due.overdue} datetime={task.due_at ?? undefined}>
                        <Icon name="clock" size={13} />{due.label}
                      </time>
                    {/if}
                    <span class="visually-hidden" id={`${taskId}-details`}>
                      {$t('ui_open_task_value0_status_value1_56801c2e', {
                        value0: String(priorityDescription(task.priority)),
                        value1: String(lane.name)
                      })}
                      {#if due}{$t('ui_due_value0_value1_a1e9501a', {
                          value0: String(due.accessibleLabel),
                          value1: String(due.overdue ? ', overdue' : '')
                        })}{:else}{$t('ui_no_due_date_8cb264d1')}{/if}
                      {task.assignee
                        ? `Assigned to ${userName(task.assignee)}.`
                        : $t('ui_unassigned_d6ed3556')}
                    </span>
                  </button>
                  {#if movable || canChangeStatus}
                    <div class="task-move-controls">
                      {#if movable}
                        <button
                          type="button"
                          aria-label={`Move ${task.key} up`}
                          title={$t('ui_move_up_c66feb5e')}
                          disabled={actionBusy || index === 0}
                          onclick={() => void moveTask(task, lane, index - 1)}>↑</button
                        >
                        <button
                          type="button"
                          aria-label={`Move ${task.key} down`}
                          title={$t('ui_move_down_40bb50da')}
                          disabled={actionBusy || index === tasks.length - 1}
                          onclick={() => void moveTask(task, lane, index + 1)}>↓</button
                        >
                      {/if}
                      {#if canChangeStatus}
                        <select
                          aria-label={$t('ui_move_value0_to_another_status_82a591ec', {
                            value0: task.key
                          })}
                          disabled={actionBusy}
                          onchange={(event) => {
                            const target = lanes.find(
                              (candidate) => entityKey(candidate) === event.currentTarget.value
                            );
                            event.currentTarget.value = '';
                            if (target && entityKey(target) !== entityKey(lane)) {
                              void moveTask(
                                task,
                                target,
                                trackerTasksForLane(board, target).length
                              );
                            }
                          }}
                        >
                          <option value="" selected disabled hidden>{$t('tracker_move_to')}</option>
                          {#each lanes as targetLane (entityKey(targetLane))}
                            {#if entityKey(targetLane) !== entityKey(lane)}
                              <option value={entityKey(targetLane)}>{targetLane.name}</option>
                            {/if}
                          {/each}
                        </select>
                      {/if}
                    </div>
                  {/if}
                  <button
                    type="button"
                    class="task-assignee"
                    class:unassigned={!task.assignee}
                    disabled={actionBusy || !canChangeTaskAssignee(task)}
                    aria-haspopup="dialog"
                    aria-label={`${$t('ui_assign_task_46af52bb')} ${task.key} · ${assigneeLabel}`}
                    title={canChangeTaskAssignee(task)
                      ? `${$t('ui_assign_task_46af52bb')} · ${assigneeLabel}`
                      : assigneeLabel}
                    onclick={(event) => (assignmentTarget = { task, trigger: event.currentTarget })}
                  >
                    {#if task.assignee?.avatar_hash}
                      <img
                        src={assetUrl(task.assignee.avatar_hash, 'thumbnail_128', task.assignee)}
                        alt=""
                      />
                    {:else if task.assignee}
                      {userInitial(task.assignee)}
                    {:else}
                      <Icon name="user" size={15} />
                    {/if}
                  </button>
                </article>
              {:else}
                <div class="lane-empty">
                  {activeFilterCount
                    ? $t('ui_no_matching_tasks_in_this_status_80c33570')
                    : $t('ui_no_tasks_in_this_status_d9286a08')}
                </div>
              {/each}
            </div>
          {/if}
        </section>
      {/each}
    </div>

    {#if activeFilterCount && matches.length === 0}
      <div class="tracker-state compact-state">
        <Icon name="search" size={27} />
        <strong>{$t('ui_no_tasks_match_these_filters_2153a33f')}</strong>
        <button type="button" onclick={resetFilters}>{$t('ui_clear_filters_7179ea00')}</button>
      </div>
    {/if}
  {/if}
</section>

{#if taskDialogOpen && taskDialogLane}
  {#key editingTask ? entityKey(editingTask) : `new:${taskCreateNonce}`}
    <TaskTrackerTaskDialog
      {customEmojis}
      saveComments={editingTask ? saveComments : undefined}
      fields={board?.custom_fields ?? []}
      task={editingTask}
      initialLane={taskDialogLane}
      {lanes}
      {members}
      {guildRef}
      {canAssign}
      {currentUser}
      canDelete={Boolean(editingTask && canEditTask(editingTask))}
      assignmentOnly={Boolean(editingTask && taskEditMode(editingTask) === 'assignment')}
      readOnly={Boolean(editingTask && taskEditMode(editingTask) === 'read-only')}
      busy={actionBusy}
      error={actionError}
      onSave={saveTask}
      onDelete={async () => {
        await removeTask();
      }}
      onClose={closeTaskDialog}
    />
  {/key}
{/if}

{#if settingsOpen && board}
  <TaskTrackerSettingsDialog
    {board}
    {lanes}
    busy={actionBusy}
    error={actionError}
    onSaveBoard={(patch) => saveSettings(patch)}
    onPrefix={(prefix) => saveSettings({ key_prefix: prefix })}
    onFields={(fields) => saveSettings({ custom_fields: fields })}
    onCreateLane={async (request) => {
      await addLane(request);
    }}
    onUpdateLane={async (lane, patch) => {
      await saveLane(lane, patch);
    }}
    onMoveLane={moveLane}
    onDeleteLane={async (lane) => {
      await removeLane(lane);
    }}
    onClose={closeSettingsDialog}
  />
{/if}

{#if contextMenu && resolvedContextMenu}
  <ContextMenu
    x={contextMenu.x}
    y={contextMenu.y}
    label={resolvedContextMenu.label}
    items={resolvedContextMenu.items}
    onClose={closeContextMenu}
  />
{/if}

{#if assignmentTarget}
  {@const task = assignmentTarget.task}
  <dialog
    class="tracker-quick-dialog assignment-dialog"
    use:showAssignment
    aria-labelledby="assignment-title"
    {@attach dismissOnBackdrop}
    onclose={closeAssignment}
  >
    <header>
      <div>
        <span>{task.key}</span>
        <h2 id="assignment-title">{$t('ui_assign_task_46af52bb')}</h2>
      </div>
      <button type="button" aria-label={$t('ui_close_7d9eb7ac')} onclick={closeAssignment}>
        <Icon name="x" size={20} />
      </button>
    </header>
    <div class="tracker-quick-dialog-body">
      {#if canAssign}
        <GuildMemberPicker
          {guildRef}
          fallbackUsers={[
            ...(task.assignee ? [task.assignee] : []),
            ...(currentUser ? [currentUser] : []),
            ...members.map((member) => member.user)
          ]}
          value={task.assignee ? [entityKey(task.assignee)] : []}
          optional
          searchPlaceholder={$t('ui_search_members_6497fc6f')}
          placeholder={$t('tracker_unassign')}
          onChange={(values) => void assignTask(task, values[0] ?? null)}
        />
      {:else if currentUser}
        {@const self = entityKey(currentUser)}
        <div class="tracker-quick-actions">
          <button
            class="primary"
            type="button"
            onclick={() => void assignTask(task, task.assignee ? null : self)}
          >
            {task.assignee ? $t('tracker_unassign') : $t('tracker_assign_me')}
          </button>
        </div>
      {/if}
    </div>
  </dialog>
{/if}

{#if laneModalOpen}
  <div class="tracker-quick-dialog-layer" use:portal>
    <button
      class="tracker-quick-dialog-backdrop"
      type="button"
      aria-label={$t('ui_close_7d9eb7ac')}
      disabled={actionBusy}
      onclick={closeLaneModal}
    ></button>
    <div
      class="tracker-quick-dialog"
      role="dialog"
      tabindex="-1"
      aria-modal="true"
      aria-labelledby="tracker-lane-modal-title"
      aria-busy={actionBusy}
      onkeydown={(event) => {
        if (event.key === 'Escape' && !actionBusy) {
          event.preventDefault();
          closeLaneModal();
        }
      }}
    >
      <header>
        <div>
          <span>{$t('ui_task_tracker_b7794464')}</span>
          <h2 id="tracker-lane-modal-title">
            {editingLane ? $t('tracker_edit_lane') : $t('ui_add_status_6d04ba00')}
          </h2>
        </div>
        <button
          type="button"
          disabled={actionBusy}
          aria-label={$t('ui_close_7d9eb7ac')}
          onclick={closeLaneModal}
        >
          <Icon name="x" size={20} />
        </button>
      </header>

      <form
        class="tracker-quick-dialog-body"
        onsubmit={(event) => {
          event.preventDefault();
          void submitLaneModal();
        }}
      >
        <label class="tracker-quick-field">
          <span>{$t('ui_status_name_9d1ac7a5')}</span>
          <input
            bind:this={laneNameInput}
            bind:value={editLaneName}
            maxlength="100"
            placeholder={$t('ui_new_status_be57ae1f')}
            autocomplete="off"
            required
            disabled={actionBusy}
          />
        </label>

        <div class="tracker-quick-field">
          <span>Color</span>
          <ColorPicker
            bind:value={editLaneColor}
            label={editingLane
              ? `Color for ${editingLane.name}`
              : $t('ui_new_status_color_c6d17406')}
            disabled={actionBusy}
          />
        </div>

        <label class="tracker-quick-checkbox">
          <input bind:checked={editLaneCompleted} type="checkbox" disabled={actionBusy} />
          <span>{$t('ui_completed_22a970d2')}</span>
        </label>

        {#if actionError}
          <p class="tracker-quick-error" role="alert">{actionError}</p>
        {/if}

        <div class="tracker-quick-actions">
          <button type="button" disabled={actionBusy} onclick={closeLaneModal}>
            {$t('ui_cancel_19766ed6')}
          </button>
          <button
            class="primary"
            type="submit"
            disabled={actionBusy || !editLaneName.trim() || !editLaneDirty}
          >
            {editingLane ? $t('ui_save_1509f561') : $t('ui_add_status_6d04ba00')}
          </button>
        </div>
      </form>
    </div>
  </div>
{/if}

{#if confirmDeleteTarget}
  <div class="tracker-quick-dialog-layer" use:portal>
    <button
      class="tracker-quick-dialog-backdrop"
      type="button"
      aria-label={$t('ui_close_7d9eb7ac')}
      disabled={actionBusy}
      onclick={closeDeleteConfirm}
    ></button>
    <div
      class="tracker-quick-dialog"
      role="alertdialog"
      tabindex="-1"
      aria-modal="true"
      aria-labelledby="tracker-delete-modal-title"
      aria-busy={actionBusy}
      onkeydown={(event) => {
        if (event.key === 'Escape' && !actionBusy) {
          event.preventDefault();
          closeDeleteConfirm();
        }
      }}
    >
      <header>
        <div>
          <span>{$t('ui_task_tracker_b7794464')}</span>
          <h2 id="tracker-delete-modal-title">
            {confirmDeleteTarget.kind === 'lane'
              ? $t('ui_delete_status_bb9cdd89')
              : $t('tracker_delete_task')}
          </h2>
        </div>
        <button
          type="button"
          disabled={actionBusy}
          aria-label={$t('ui_close_7d9eb7ac')}
          onclick={closeDeleteConfirm}
        >
          <Icon name="x" size={20} />
        </button>
      </header>

      <div class="tracker-quick-dialog-body">
        {#if confirmDeleteTarget.kind === 'lane'}
          <p class="tracker-quick-copy">
            Delete status <strong>{confirmDeleteTarget.lane.name}</strong>? This cannot be undone.
          </p>
        {:else}
          <p class="tracker-quick-copy">
            Delete task <strong>{confirmDeleteTarget.task.key}</strong> ({confirmDeleteTarget.task
              .title})? This cannot be undone.
          </p>
        {/if}

        {#if actionError}
          <p class="tracker-quick-error" role="alert">{actionError}</p>
        {/if}

        <div class="tracker-quick-actions">
          <button type="button" disabled={actionBusy} onclick={closeDeleteConfirm}>
            {$t('ui_cancel_19766ed6')}
          </button>
          <button
            class="danger"
            type="button"
            disabled={actionBusy}
            onclick={() => void submitDeleteConfirm()}
          >
            {confirmDeleteTarget.kind === 'lane'
              ? $t('ui_delete_status_bb9cdd89')
              : $t('tracker_delete_task')}
          </button>
        </div>
      </div>
    </div>
  </div>
{/if}

<style>
  .task-tracker {
    min-width: 0;
    min-height: 0;
    overflow: auto;
    padding: clamp(1rem, 2.3vw, 2rem);
    background:
      radial-gradient(
        circle at 88% -20%,
        color-mix(in srgb, var(--accent) 8%, transparent),
        transparent 36rem
      ),
      var(--surface);
  }

  .tracker-heading,
  .tracker-title-group,
  .tracker-heading-actions,
  .tracker-toolbar,
  .lane-heading,
  .lane-heading > div,
  .lane-toggle,
  .task-summary,
  .task-move-controls,
  .tracker-action-error,
  .tracker-refresh-error {
    display: flex;
    min-width: 0;
    align-items: center;
  }

  .tracker-heading {
    justify-content: space-between;
    gap: 1rem;
    max-width: 1180px;
    margin: 0 auto 1rem;
  }

  .tracker-title-group {
    gap: 0.7rem;
  }

  .tracker-title-group > div {
    min-width: 0;
  }

  .tracker-mobile-navigation {
    display: none;
    width: 42px;
    height: 42px;
    flex: 0 0 auto;
    place-items: center;
    gap: 4px;
    border: 1px solid var(--line);
    border-radius: 11px;
    padding: 10px;
    color: var(--text-soft);
    background: var(--surface-subtle);
    cursor: pointer;
  }

  .tracker-mobile-navigation span {
    display: block;
    width: 19px;
    height: 2px;
    border-radius: 99px;
    background: currentColor;
  }

  .tracker-eyebrow {
    display: block;
    margin-bottom: 0.25rem;
    color: var(--text-muted);
    font-size: 0.66rem;
    font-weight: 800;
    letter-spacing: 0.09em;
    text-transform: uppercase;
  }

  h1 {
    margin: 0;
    font-family: var(--font-display);
    font-size: clamp(1.45rem, 2.5vw, 2rem);
    letter-spacing: -0.035em;
  }

  .tracker-heading p {
    max-width: 720px;
    margin: 0.25rem 0 0;
    overflow: hidden;
    color: var(--text-muted);
    font-size: 0.76rem;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .tracker-heading-actions {
    flex: 0 0 auto;
    gap: 0.45rem;
  }

  .refreshing-label {
    color: var(--text-muted);
    font-size: 0.67rem;
  }

  .settings-action,
  .add-task,
  .lane-add,
  .tracker-toolbar button,
  .tracker-state button,
  .tracker-action-error button,
  .tracker-refresh-error button,
  .task-move-controls button {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    border: 0;
    color: var(--text-soft);
    background: var(--surface-subtle);
    font: inherit;
    font-weight: 730;
    cursor: pointer;
  }

  .settings-action,
  .add-task {
    width: 44px;
    height: 44px;
    border: 1px solid var(--line);
    border-radius: 14px;
  }

  .add-task {
    border-color: var(--accent);
    color: var(--on-accent);
    background: var(--accent);
    box-shadow: 0 7px 20px color-mix(in srgb, var(--accent) 23%, transparent);
  }

  .tracker-toolbar {
    position: sticky;
    z-index: 5;
    top: -1rem;
    max-width: 1180px;
    flex-wrap: wrap;
    gap: 0.55rem;
    margin: 0 auto 1rem;
    padding: 0.7rem;
    border: 1px solid var(--line-soft);
    border-radius: 13px;
    background: color-mix(in srgb, var(--surface) 94%, transparent);
    box-shadow: var(--shadow-sm);
    backdrop-filter: blur(14px);
  }

  .tracker-search {
    display: flex;
    min-width: min(260px, 100%);
    flex: 1 1 280px;
    align-items: center;
    gap: 0.5rem;
    color: var(--text-muted);
  }

  .tracker-toolbar input:not([type='checkbox']),
  .tracker-toolbar select,
  .task-move-controls select {
    min-height: 38px;
    border: 1px solid var(--line);
    border-radius: 9px;
    padding: 0 0.65rem;
    color: var(--text);
    background: var(--surface-subtle);
    font: inherit;
    font-size: 0.73rem;
  }

  .tracker-search input {
    width: 100%;
  }

  .sort-label {
    display: flex;
    align-items: center;
    gap: 0.5rem;
    min-width: 0;
    color: var(--text-muted);
    font-size: 0.78rem;
    white-space: nowrap;
  }
  .tracker-toolbar .task-sort {
    width: auto;
    flex: 0 1 13rem;
  }
  .tracker-toolbar.expanded {
    position: relative;
    top: 0;
  }
  .tracker-toolbar button {
    border: 1px solid var(--line);
    gap: 0.35rem;
  }
  .tracker-toolbar button.active {
    color: var(--on-accent);
    background: var(--accent);
  }
  .tracker-toolbar small,
  .tracker-toolbar [role='status'],
  .filter-fields label {
    font-size: 0.78rem;
    color: var(--text-muted);
  }
  .tracker-toolbar small {
    flex-basis: 100%;
  }
  .filter-fields {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(min(100%, 165px), 1fr));
    gap: 0.75rem;
    flex-basis: 100%;
    border-top: 1px solid var(--line-soft);
    padding-top: 0.65rem;
  }
  .filter-fields label {
    display: grid;
    gap: 0.35rem;
    min-width: 0;
    font-weight: 600;
  }
  .tracker-toolbar select {
    max-width: 100%;
    min-width: 0;
    text-overflow: ellipsis;
    cursor: pointer;
  }
  .filter-fields select {
    width: 100%;
  }
  .tracker-toolbar button,
  .tracker-state button,
  .tracker-action-error button,
  .tracker-refresh-error button {
    min-height: 38px;
    border-radius: 9px;
    padding: 0.5rem 0.75rem;
    font-size: 0.7rem;
  }

  .tracker-action-error {
    max-width: 1180px;
    justify-content: space-between;
    gap: 0.75rem;
    margin: 0 auto 0.8rem;
    border: 1px solid color-mix(in srgb, var(--danger) 42%, var(--line));
    border-radius: 10px;
    padding: 0.6rem 0.7rem 0.6rem 0.85rem;
    color: var(--danger);
    background: var(--danger-soft);
    font-size: 0.73rem;
  }

  .tracker-refresh-error {
    max-width: 1180px;
    justify-content: flex-start;
    gap: 0.65rem;
    margin: 0 auto 0.8rem;
    border: 1px solid color-mix(in srgb, var(--warning) 38%, var(--line));
    border-radius: 10px;
    padding: 0.6rem 0.7rem 0.6rem 0.85rem;
    color: var(--text-soft);
    background: var(--warning-soft);
    font-size: 0.73rem;
  }

  .tracker-refresh-error span {
    min-width: 0;
    flex: 1;
  }

  .tracker-refresh-error strong {
    color: var(--text);
  }

  .tracker-lanes {
    display: grid;
    max-width: 1180px;
    gap: 0.9rem;
    margin: 0 auto;
  }

  .tracker-lane {
    position: relative;
    min-width: 0;
    border: 1px solid var(--line-soft);
    border-radius: 13px;
    background: color-mix(in srgb, var(--surface-subtle) 74%, transparent);
    box-shadow: var(--shadow-sm);
    transition:
      border-color 120ms ease,
      box-shadow 120ms ease;
  }

  .tracker-lane::before {
    position: absolute;
    top: 0;
    bottom: 0;
    left: 0;
    width: 4px;
    border-radius: 13px 0 0 13px;
    background: var(--lane-color);
    content: '';
  }

  .tracker-lane.drop-target {
    border-color: var(--lane-color);
    box-shadow: 0 0 0 2px color-mix(in srgb, var(--lane-color) 20%, transparent);
  }

  .tracker-lane.dragging {
    opacity: 0.48;
  }

  .tracker-lane.lane-drop-before::after,
  .tracker-lane.lane-drop-after::after {
    content: '';
    position: absolute;
    pointer-events: none;
    inset-inline: 0.25rem;
    top: -0.52rem;
    height: 3px;
    border-radius: 999px;
    background: var(--accent);
    box-shadow: 0 0 10px color-mix(in srgb, var(--accent) 55%, transparent);
  }

  .tracker-lane.lane-drop-after::after {
    top: auto;
    bottom: -0.52rem;
  }

  .lane-heading {
    min-height: 54px;
    justify-content: space-between;
    gap: 0.7rem;
    padding: 0.45rem 0.65rem 0.45rem 0.85rem;
  }

  .lane-toggle {
    min-height: 42px;
    flex: 1;
    gap: 0.65rem;
    border: 0;
    padding: 0;
    color: var(--text);
    background: transparent;
    text-align: left;
    cursor: pointer;
  }

  .lane-toggle.grabbable {
    cursor: grab;
    user-select: none;
  }

  .lane-toggle.grabbable:active {
    cursor: grabbing;
  }

  .lane-drag-grip {
    display: inline-grid;
    width: 14px;
    height: 22px;
    flex: 0 0 auto;
    place-items: center;
    touch-action: none;
    color: var(--text-muted);
  }

  .lane-drag-grip::after {
    content: '';
    width: 10px;
    height: 16px;
    background: radial-gradient(circle, currentColor 1.5px, transparent 1.7px) 0 0 / 5px 5px;
  }

  .lane-state-icon {
    display: grid;
    width: 24px;
    height: 24px;
    flex: 0 0 auto;
    place-items: center;
    border: 1px solid color-mix(in srgb, var(--lane-color) 72%, var(--line));
    border-radius: 999px;
    color: var(--lane-color);
    font-size: 0.8rem;
    font-weight: 900;
  }

  .lane-toggle strong {
    overflow: hidden;
    font-size: 0.98rem;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .lane-heading > div {
    gap: 0.35rem;
  }

  .lane-count {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    padding: 0 0.4rem;
    white-space: nowrap;
    min-width: 28px;
    height: 26px;
    place-items: center;
    border-radius: 7px;
    color: var(--text-muted);
    background: var(--surface-raised);
    box-shadow: inset 0 0 0 1px var(--line-soft);
    font-family: var(--font-mono);
    font-size: 0.67rem;
    font-weight: 800;
  }

  .lane-add {
    width: 34px;
    height: 34px;
    border-radius: 8px;
    background: transparent;
  }

  .lane-add:hover,
  .settings-action:hover,
  .task-move-controls button:hover:not(:disabled) {
    color: var(--text);
    background: var(--surface-hover);
  }

  .member-action.active {
    color: var(--accent);
    background: var(--accent-soft);
  }

  .lane-tasks {
    container-type: inline-size;
    display: grid;
    gap: 2px;
    border-top: 1px solid var(--line-soft);
    padding: 0.35rem 0.55rem 0.55rem 0.75rem;
  }

  .tracker-task {
    position: relative;
    display: grid;
    min-width: 0;
    grid-template-columns: minmax(0, 1fr) auto auto;
    align-items: center;
    gap: 0.35rem;
    border: 1px solid transparent;
    border-radius: 9px;
    transition:
      border-color 120ms ease,
      background-color 120ms ease,
      opacity 120ms ease;
  }

  .tracker-task:hover,
  .tracker-task:focus-within {
    border-color: var(--line-soft);
    background: var(--surface-raised);
  }

  .tracker-task.dragging {
    opacity: 0.42;
  }

  .task-summary {
    display: grid;
    min-height: 45px;
    grid-template-columns: 58px 76px 20px minmax(0, 1fr) auto;
    gap: 0.45rem;
    border: 0;
    padding: 0.35rem 0.4rem;
    color: var(--text);
    background: transparent;
    text-align: left;
    cursor: pointer;
  }

  .task-priority {
    display: inline-grid;
    min-width: 42px;
    min-height: 23px;
    place-items: center;
    justify-self: start;
    border-radius: 6px;
    padding: 0 0.45rem;
    font-size: 0.62rem;
    font-weight: 800;
  }

  .priority-none {
    color: var(--text-muted);
    background: var(--surface-hover);
  }

  .priority-low {
    color: color-mix(in srgb, #22c55e 78%, var(--text));
    background: color-mix(in srgb, #22c55e 14%, transparent);
  }

  .priority-medium {
    color: color-mix(in srgb, #f59e0b 82%, var(--text));
    background: color-mix(in srgb, #f59e0b 14%, transparent);
  }

  .priority-high,
  .priority-urgent {
    color: color-mix(in srgb, #ef4444 82%, var(--text));
    background: color-mix(in srgb, #ef4444 14%, transparent);
  }

  .priority-urgent {
    box-shadow: inset 0 0 0 1px color-mix(in srgb, #ef4444 35%, transparent);
  }

  .task-summary code {
    overflow: hidden;
    color: var(--text-muted);
    font-family: var(--font-mono);
    font-size: 0.65rem;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .task-lane-mark {
    color: var(--lane-color);
    font-size: 0.86rem;
    font-weight: 900;
  }

  .task-title {
    overflow: hidden;
    font-size: 0.8rem;
    font-weight: 580;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .task-summary time {
    display: inline-flex;
    align-items: center;
    gap: 0.25rem;
    color: var(--text-muted);
    font-size: 0.62rem;
    white-space: nowrap;
  }

  .task-summary time.overdue {
    color: var(--danger);
  }

  .assignment-dialog {
    position: fixed;
    margin: auto;
    padding: 0;
    color: var(--text);
    width: min(380px, calc(100vw - 2rem));
  }

  .assignment-dialog .tracker-quick-dialog-body {
    grid-template-columns: minmax(0, 1fr);
    overflow-wrap: anywhere;
  }

  .assignment-dialog :global(.member-results button) {
    min-height: 38px;
    font-size: 0.85rem;
  }

  .assignment-dialog::backdrop {
    background: rgb(4 8 15 / 55%);
  }

  .task-assignee {
    grid-column: 3;
    display: grid;
    width: 36px;
    height: 36px;
    padding: 0;
    cursor: pointer;
    place-items: center;
    overflow: hidden;
    border: 1px solid var(--line);
    border-radius: 9px;
    color: var(--text-soft);
    background: var(--surface-hover);
    font-size: 0.64rem;
    font-weight: 820;
  }

  .task-assignee img {
    width: 100%;
    height: 100%;
    object-fit: cover;
  }

  .task-assignee.unassigned {
    color: var(--text-muted);
    opacity: 0.68;
  }

  .task-assignee:enabled:hover,
  .task-assignee:focus-visible {
    opacity: 1;
    border-color: var(--text-soft);
  }

  @media (hover: hover) and (pointer: fine) {
    .task-move-controls {
      opacity: 0;
      pointer-events: none;
    }

    .tracker-task:hover .task-move-controls,
    .tracker-task:focus-within .task-move-controls {
      opacity: 1;
      pointer-events: auto;
      transform: none;
    }
  }

  @media (hover: hover) and (pointer: fine) and (prefers-reduced-motion: no-preference) {
    .task-move-controls {
      transform: translateX(4px);
      transition:
        opacity 140ms ease,
        transform 140ms ease-out;
    }
  }

  .task-move-controls {
    gap: 0.2rem;
  }

  .task-move-controls button {
    width: 30px;
    height: 30px;
    border-radius: 7px;
    padding: 0;
    background: transparent;
  }

  .task-move-controls select {
    width: 6rem;
    min-height: 34px;
    padding-inline: 0.4rem;
    cursor: pointer;
  }

  .task-summary.has-grip {
    position: relative;
    padding-left: 2rem;
  }

  .task-summary.grabbable {
    cursor: grab;
    user-select: none;
  }

  .drag-grip {
    position: absolute;
    inset: 0 auto 0 0;
    width: 2rem;
    display: grid;
    place-items: center;
    touch-action: none;
    color: var(--text-muted);
  }

  .drag-grip::after {
    content: '';
    width: 10px;
    height: 16px;
    background: radial-gradient(circle, currentColor 1.5px, transparent 1.7px) 0 0 / 5px 5px;
  }

  .task-drag-preview {
    position: fixed;
    z-index: 100;
    max-width: min(16rem, 80vw);
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    pointer-events: none;
    padding: 0.55rem 0.85rem;
    border: 1px solid var(--line);
    border-radius: 9px;
    color: var(--text);
    background: var(--surface-raised);
    box-shadow: var(--shadow-sm);
    font-size: 0.8rem;
    animation: task-lift 120ms ease-out;
  }

  @keyframes task-lift {
    from {
      opacity: 0.5;
      transform: translateY(3px) scale(0.98);
    }
  }

  .drop-before::after,
  .drop-after::after {
    content: '';
    position: absolute;
    pointer-events: none;
    inset-inline: 0;
    top: -2px;
    height: 2px;
    margin: 0 0.4rem;
    border-radius: 999px;
    background: var(--lane-color);
    box-shadow: 0 0 8px color-mix(in srgb, var(--lane-color) 45%, transparent);
  }

  .drop-after::after {
    top: auto;
    bottom: -2px;
  }

  .lane-empty {
    min-height: 50px;
    padding: 1rem;
    color: var(--text-muted);
    font-size: 0.7rem;
    text-align: center;
  }

  .tracker-state,
  .tracker-loading {
    max-width: 1180px;
    margin: 0 auto;
  }

  .tracker-state {
    display: grid;
    min-height: 260px;
    place-content: center;
    justify-items: center;
    gap: 0.5rem;
    border: 1px solid var(--line-soft);
    border-radius: 14px;
    padding: 1rem;
    color: var(--text-muted);
    background: var(--surface-subtle);
    text-align: center;
  }

  .tracker-state strong {
    color: var(--text);
  }

  .tracker-state p {
    max-width: 440px;
    margin: 0;
    font-size: 0.75rem;
  }

  .tracker-state-error {
    border-color: color-mix(in srgb, var(--danger) 42%, var(--line));
  }

  .compact-state {
    min-height: 150px;
    margin-top: 0.8rem;
  }

  .tracker-loading {
    display: grid;
    gap: 0.8rem;
  }

  .tracker-loading > div {
    display: grid;
    height: 110px;
    gap: 0.45rem;
    border: 1px solid var(--line-soft);
    border-radius: 13px;
    padding: 0.8rem;
    background: var(--surface-subtle);
  }

  .tracker-loading span {
    display: block;
    width: 35%;
    height: 14px;
    border-radius: 999px;
    background: var(--surface-hover);
    animation: tracker-pulse 1.2s ease-in-out infinite alternate;
  }

  .tracker-loading span:nth-child(2) {
    width: 72%;
  }

  .tracker-loading span:nth-child(3) {
    width: 56%;
  }

  @keyframes tracker-pulse {
    to {
      opacity: 0.42;
    }
  }

  button:disabled,
  select:disabled {
    cursor: not-allowed;
    opacity: 0.52;
  }

  @container (max-width: 740px) {
    .task-move-controls > button {
      display: none;
    }
  }

  @media (max-width: 620px) {
    .task-tracker {
      padding: 0.85rem 0.65rem calc(1rem + env(safe-area-inset-bottom));
    }

    .tracker-heading {
      align-items: flex-start;
    }

    .tracker-mobile-navigation {
      display: grid;
    }

    .tracker-heading p,
    .refreshing-label {
      display: none;
    }

    .settings-action,
    .add-task {
      width: 42px;
      height: 42px;
    }

    .tracker-toolbar {
      display: grid;
      grid-template-columns: minmax(0, 1fr) auto;
      position: relative;
      top: 0;
      padding: 0.55rem;
    }

    .tracker-search {
      min-width: 0;
      grid-column: 1 / -1;
    }

    .sort-label span {
      display: none;
    }
    .tracker-toolbar .task-sort {
      flex-grow: 1;
    }
    .filter-fields {
      grid-template-columns: repeat(2, minmax(0, 1fr));
    }
    .filter-fields label:first-child {
      grid-column: 1/-1;
    }
    .filter-fields,
    .tracker-toolbar small {
      grid-column: 1/-1;
    }

    .tracker-toolbar select,
    .tracker-toolbar button,
    .tracker-toolbar input[type='search'] {
      min-height: 44px;
      font-size: 0.82rem;
    }
    .tracker-toolbar select {
      padding-inline: 0.35rem;
    }
    .lane-heading {
      padding-left: 0.7rem;
    }
  }

  @media (max-width: 360px) {
    .filter-fields {
      grid-template-columns: minmax(0, 1fr);
    }
    .sort-label {
      grid-column: 1/-1;
      width: 100%;
    }
    .tracker-toolbar [role='status'] {
      grid-column: 1/-1;
      grid-row: 4;
    }
  }
  @container (max-width: 600px) {
    .task-summary {
      min-height: 58px;
      grid-template-columns: max-content minmax(32px, 62px) minmax(0, 1fr);
      grid-template-rows: auto auto;
      gap: 0.2rem 0.4rem;
    }

    .task-priority {
      grid-column: 1;
      grid-row: 1;
    }

    .task-summary code {
      grid-column: 2;
      grid-row: 1;
    }

    .task-lane-mark {
      display: none;
    }

    .task-title {
      grid-column: 1 / 4;
      grid-row: 2;
    }

    .task-summary time {
      grid-column: 3;
      grid-row: 1;
      justify-self: end;
    }

    .task-move-controls select {
      width: 5.5rem;
      min-height: 40px;
      padding-inline: 0.25rem;
    }
  }

  @container (max-width: 380px) {
    .task-summary time {
      grid-column: 1 / 4;
      grid-row: 3;
      justify-self: start;
    }
  }

  @media (pointer: coarse) {
    .task-assignee {
      width: 44px;
      height: 44px;
    }

    .task-move-controls select {
      min-height: 44px;
    }
  }

  .tracker-quick-dialog-layer {
    position: fixed;
    z-index: 1250;
    inset: 0;
    display: grid;
    place-items: center;
    padding: 1rem;
  }

  .tracker-quick-dialog-backdrop {
    position: absolute;
    inset: 0;
    width: 100%;
    height: 100%;
    border: 0;
    background: rgb(4 8 15 / 72%);
    backdrop-filter: blur(3px);
  }

  .tracker-quick-dialog {
    position: relative;
    width: min(440px, 100%);
    max-height: min(620px, calc(100dvh - 2rem));
    overflow: auto;
    border: 1px solid var(--line);
    border-radius: 16px;
    background: var(--surface-raised);
    box-shadow: var(--shadow-lg);
  }

  .tracker-quick-dialog header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.75rem;
    border-bottom: 1px solid var(--line-soft);
    padding: 1rem 1.15rem;
  }

  .tracker-quick-dialog header span {
    display: block;
    color: var(--text-muted);
    font-size: 0.66rem;
    font-weight: 800;
    letter-spacing: 0.08em;
    text-transform: uppercase;
  }

  .tracker-quick-dialog header h2 {
    margin: 0.15rem 0 0;
    font-family: var(--font-display);
    font-size: 1.15rem;
    letter-spacing: -0.02em;
  }

  .tracker-quick-dialog header button {
    display: inline-flex;
    width: 36px;
    height: 36px;
    align-items: center;
    justify-content: center;
    border: 1px solid var(--line);
    border-radius: 10px;
    color: var(--text-soft);
    background: var(--surface-subtle);
    cursor: pointer;
  }

  .tracker-quick-dialog header button:hover:not(:disabled) {
    color: var(--text);
    background: var(--surface-hover);
  }

  .tracker-quick-dialog-body {
    display: grid;
    gap: 1rem;
    padding: 1.15rem;
  }

  .tracker-quick-field {
    display: grid;
    gap: 0.4rem;
  }

  .tracker-quick-field > span {
    color: var(--text-soft);
    font-size: 0.78rem;
    font-weight: 700;
  }

  .tracker-quick-field input {
    min-height: 40px;
    border: 1px solid var(--line);
    border-radius: 10px;
    padding: 0.5rem 0.75rem;
    color: var(--text);
    background: var(--surface);
    font: inherit;
  }

  .tracker-quick-checkbox {
    display: flex;
    align-items: center;
    gap: 0.55rem;
    color: var(--text-soft);
    font-size: 0.84rem;
    font-weight: 600;
    cursor: pointer;
  }

  .tracker-quick-copy {
    margin: 0;
    color: var(--text-soft);
    font-size: 0.88rem;
    line-height: 1.5;
  }

  .tracker-quick-error {
    margin: 0;
    color: var(--danger);
    font-size: 0.8rem;
    font-weight: var(--weight-semibold);
  }

  .tracker-quick-actions {
    display: flex;
    justify-content: flex-end;
    gap: 0.6rem;
    padding-top: 0.25rem;
  }

  .tracker-quick-actions button {
    min-height: 38px;
    border: 1px solid var(--line);
    border-radius: 10px;
    padding: 0.45rem 0.95rem;
    color: var(--text-soft);
    background: var(--surface-subtle);
    font: inherit;
    font-size: 0.82rem;
    font-weight: 700;
    cursor: pointer;
  }

  .tracker-quick-actions button:hover:not(:disabled) {
    color: var(--text);
    background: var(--surface-hover);
  }

  .tracker-quick-actions button.primary {
    border-color: var(--accent);
    color: var(--on-accent);
    background: var(--accent);
  }

  .tracker-quick-actions button.danger {
    border-color: var(--danger);
    color: var(--danger);
    background: var(--danger-soft);
  }

  .tracker-quick-actions button:disabled {
    opacity: 0.55;
    cursor: not-allowed;
  }

  @media (prefers-reduced-motion: reduce) {
    .task-drag-preview,
    .tracker-task,
    .tracker-lane,
    .tracker-loading span {
      transition: none;
      animation: none;
    }
  }
</style>
