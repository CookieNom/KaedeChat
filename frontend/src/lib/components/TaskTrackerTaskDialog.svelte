<script lang="ts">
  import ReportMenu from './ReportMenu.svelte';
  let reportMenu = $state<ReportMenu>();
  import type { CustomEmojiOption } from '$lib/chat/emojis';
  import type { SaveComments } from '$lib/task-tracker/types';
  import ContentReportDialog from '$lib/components/ContentReportDialog.svelte';
  let reportTarget = $state<{ ref: string; name: string } | null>(null);
  let reportedRef = $state('');
  import TaskTrackerFields from './TaskTrackerFields.svelte';
  import type { TrackerField, TrackerValues } from '$lib/task-tracker/types';
  import { t } from '$lib/ui/locale';

  import { entityKey, entityRef } from '$lib/chat/refs';
  import type { GuildMemberSummary, UserSummary } from '$lib/chat/types';
  import { assetUrl } from '$lib/media/assets';
  import type {
    CreateTrackerTaskRequest,
    TrackerLane,
    TrackerPriority,
    TrackerTask,
    UpdateTrackerTaskRequest
  } from '$lib/task-tracker/types';
  import { trackerCanChangeAssignee } from '$lib/task-tracker/board';
  import { portal } from '$lib/ui/portal';
  import { onMount, tick, untrack } from 'svelte';
  import Icon from './Icon.svelte';
  import GuildMemberPicker from './GuildMemberPicker.svelte';
  import UnsavedChangesBar from './UnsavedChangesBar.svelte';

  let {
    customEmojis = [],
    saveComments,
    fields = [],
    task = null,
    initialLane,
    lanes,
    members,
    guildRef = null,
    currentUser = null,
    canAssign = false,
    canDelete = false,
    assignmentOnly = false,
    readOnly = false,
    busy = false,
    error = '',
    onSave,
    onDelete,
    onClose
  }: {
    customEmojis?: CustomEmojiOption[];
    saveComments?: SaveComments;
    fields?: TrackerField[];
    task?: TrackerTask | null;
    initialLane: TrackerLane;
    lanes: TrackerLane[];
    members: GuildMemberSummary[];
    guildRef?: string | null;
    currentUser?: UserSummary | null;
    canAssign?: boolean;
    canDelete?: boolean;
    assignmentOnly?: boolean;
    readOnly?: boolean;
    busy?: boolean;
    error?: string;
    onSave: (
      request: CreateTrackerTaskRequest | UpdateTrackerTaskRequest,
      lane: TrackerLane
    ) => Promise<void> | void;
    onDelete?: () => Promise<void> | void;
    onClose: () => void;
  } = $props();

  const initialTask = untrack(() => task);
  const initialTargetLane = untrack(() => initialLane);
  let customValues = $state<TrackerValues>($state.snapshot(initialTask?.custom_values ?? {}));
  let title = $state(initialTask?.title ?? '');
  let description = $state(initialTask?.description ?? '');
  let priority = $state<TrackerPriority>(initialTask?.priority ?? 'none');
  let laneKey = $state(
    initialTask ? `${initialTask.lane_id}@${initialTask.lane_domain}` : entityKey(initialTargetLane)
  );
  let assigneeKey = $state(initialTask?.assignee ? entityKey(initialTask.assignee) : '');
  let due = $state(toLocalDateTime(initialTask?.due_at ?? null));
  let uploading = $state(false);
  let confirmDelete = $state(false);
  let leaveAttempted = $state(false);
  let attentionNonce = $state(0);
  let dialog = $state<HTMLElement | null>(null);
  let titleInput = $state<HTMLInputElement | null>(null);
  let fieldsComponent = $state<ReturnType<typeof TaskTrackerFields> | null>(null);

  const assignableMembers = $derived.by(() => {
    const unique: Record<string, GuildMemberSummary> = {};
    for (const member of members) unique[entityKey(member.user)] = member;
    if (currentUser && !unique[entityKey(currentUser)]) {
      unique[entityKey(currentUser)] = {
        guild_id: '',
        guild_domain: initialLane.channel_domain,
        user: currentUser,
        nickname: null,
        role_ids: []
      };
    }
    if (task?.assignee && !unique[entityKey(task.assignee)]) {
      unique[entityKey(task.assignee)] = {
        guild_id: initialLane.channel_id,
        guild_domain: initialLane.channel_domain,
        user: task.assignee,
        nickname: null,
        role_ids: []
      };
    }
    return Object.values(unique)
      .filter(
        (member) =>
          canAssign ||
          (currentUser && entityKey(member.user) === entityKey(currentUser)) ||
          (task?.assignee && entityKey(member.user) === entityKey(task.assignee))
      )
      .sort((left, right) => memberName(left).localeCompare(memberName(right)));
  });
  const dirty = $derived(
    !task ||
      assigneeKey !== (task.assignee ? entityKey(task.assignee) : '') ||
      (!assignmentOnly &&
        (title.trim() !== task.title ||
          description.trim() !== (task.description ?? '') ||
          priority !== task.priority ||
          laneKey !== `${task.lane_id}@${task.lane_domain}` ||
          due !== toLocalDateTime(task.due_at) ||
          JSON.stringify(customValues) !== JSON.stringify(task.custom_values ?? {})))
  );
  const hasUnsavedChanges = $derived(
    !readOnly &&
      (task
        ? dirty
        : Boolean(
            title.trim() ||
            description.trim() ||
            priority !== 'none' ||
            laneKey !== entityKey(initialTargetLane) ||
            due ||
            assigneeKey ||
            Object.keys(customValues).length > 0
          ))
  );
  const canChangeAssignee = $derived(trackerCanChangeAssignee(task, currentUser, canAssign));
  const reporter = $derived(task?.creator ?? currentUser);
  const reporterName = $derived.by(() => {
    if (!reporter) return '';
    const match = members.find((member) => entityKey(member.user) === entityKey(reporter));
    return match ? memberName(match) : reporter.display_name?.trim() || reporter.username;
  });

  $effect(() => {
    if (!hasUnsavedChanges && leaveAttempted) {
      leaveAttempted = false;
    }
  });

  onMount(() => {
    if (titleInput?.disabled) dialog?.focus();
    else titleInput?.focus();
  });

  function memberName(member: GuildMemberSummary): string {
    return member.nickname?.trim() || member.user.display_name?.trim() || member.user.username;
  }

  function toLocalDateTime(value: string | null): string {
    if (!value) return '';
    const date = new Date(value);
    if (Number.isNaN(date.valueOf())) return '';
    const local = new Date(date.valueOf() - date.getTimezoneOffset() * 60_000);
    return local.toISOString().slice(0, 16);
  }

  function dueAt(): string | null {
    if (!due) return null;
    const value = new Date(due);
    return Number.isNaN(value.valueOf()) ? null : value.toISOString();
  }

  function selectedLane(): TrackerLane {
    return lanes.find((lane) => entityKey(lane) === laneKey) ?? initialLane;
  }

  function submit() {
    if (busy || uploading || readOnly || !dirty || (!assignmentOnly && !title.trim())) return;
    if (assignmentOnly) {
      void onSave({ assignee_id: assigneeKey || null }, initialLane);
      return;
    }
    const common = {
      custom_values: Object.fromEntries(
        fields
          .filter((field) => field.id in customValues)
          .map((field) => [field.id, customValues[field.id]])
      ),
      title: title.trim(),
      description: description.trim() || null,
      priority,
      due_at: dueAt(),
      ...(canChangeAssignee ? { assignee_id: assigneeKey || null } : {})
    };
    const request: CreateTrackerTaskRequest | UpdateTrackerTaskRequest = task
      ? common
      : { ...common, lane_id: entityRef(selectedLane()) };
    void onSave(request, selectedLane());
  }

  function requestClose() {
    if (busy || uploading) return;
    if (hasUnsavedChanges) {
      leaveAttempted = true;
      attentionNonce += 1;
      return;
    }
    onClose();
  }

  function discardChanges() {
    if (busy || uploading) return;
    const shouldClose = leaveAttempted;
    customValues = $state.snapshot(task?.custom_values ?? {});
    title = initialTask?.title ?? '';
    description = initialTask?.description ?? '';
    priority = initialTask?.priority ?? 'none';
    laneKey = initialTask
      ? `${initialTask.lane_id}@${initialTask.lane_domain}`
      : entityKey(initialTargetLane);
    assigneeKey = initialTask?.assignee ? entityKey(initialTask.assignee) : '';
    due = toLocalDateTime(initialTask?.due_at ?? null);
    leaveAttempted = false;
    if (shouldClose) {
      onClose();
    }
  }

  function keydown(event: KeyboardEvent) {
    if (
      document.querySelector('dialog[open][data-content-report]') ||
      event.defaultPrevented ||
      document.body.classList.contains('media-viewer-open')
    )
      return;
    if (event.key === 'Escape' && !busy && !uploading) {
      event.preventDefault();
      requestClose();
      return;
    }
    if (event.key !== 'Tab' || !dialog) return;
    const focusable = Array.from(
      dialog.querySelectorAll<HTMLElement>(
        'button:not([disabled]), input:not([disabled]), textarea:not([disabled]), select:not([disabled]), [tabindex]:not([tabindex="-1"])'
      )
    );
    if (!focusable.length) return;
    const first = focusable[0];
    const last = focusable.at(-1) ?? first;
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  }
</script>

{#if reportTarget}
  <ContentReportDialog
    title={$t('report_task')}
    name={reportTarget.name}
    target={{ type: 'task', ref: reportTarget.ref }}
    onClose={(submitted) => {
      if (submitted && reportTarget) reportedRef = reportTarget.ref;
      reportTarget = null;
      if (submitted) void tick().then(() => dialog?.focus());
    }}
  />
{/if}

<svelte:window
  onkeydown={keydown}
  onpaste={(event) => {
    if (
      document.querySelector('dialog[open][data-content-report]') ||
      event.defaultPrevented ||
      busy ||
      readOnly ||
      assignmentOnly ||
      !dialog
    )
      return;
    const target = event.target;
    if (target instanceof Element && target !== document.body && !dialog.contains(target)) return;
    fieldsComponent?.handlePaste(event);
  }}
/>

<div class="task-dialog-layer" use:portal>
  <button
    class="task-dialog-backdrop"
    type="button"
    aria-label={$t('ui_close_task_editor_989707d4')}
    disabled={busy || uploading}
    onclick={requestClose}
  ></button>
  <div
    bind:this={dialog}
    class="task-dialog"
    role="dialog"
    tabindex="-1"
    aria-modal="true"
    aria-labelledby="task-dialog-title"
    aria-busy={busy || uploading}
  >
    <header role="group" oncontextmenu={(event) => reportMenu?.open(event)}>
      <div>
        <span>{task ? task.key : $t('ui_new_task_3e992276')}</span>
        <h2 id="task-dialog-title">
          {readOnly
            ? $t('ui_task_details_c13142f7')
            : assignmentOnly
              ? $t('ui_assign_task_46af52bb')
              : task
                ? $t('ui_edit_task_cf1368a3')
                : $t('ui_create_task_6f541e1b')}
        </h2>
      </div>
      {#if task && !confirmDelete && reportedRef !== entityKey(task)}
        <ReportMenu
          bind:this={reportMenu}
          label={$t('tracker_task_menu', { name: task.key })}
          action={$t('report_task')}
          disabled={busy || uploading}
          onReport={() => (reportTarget = { ref: entityKey(task), name: task.title })}
        />
      {/if}
      <button
        type="button"
        disabled={busy || uploading}
        aria-label={$t('ui_close_7d9eb7ac')}
        onclick={requestClose}
      >
        <Icon name="x" size={20} />
      </button>
    </header>

    <form
      onsubmit={(event) => {
        event.preventDefault();
        submit();
      }}
    >
      <label class="wide-field">
        <span>{$t('ui_title_7e8cd205')}</span>
        <input
          bind:this={titleInput}
          bind:value={title}
          maxlength="200"
          autocomplete="off"
          required
          disabled={busy || readOnly || assignmentOnly}
        />
      </label>
      <label class="wide-field">
        <span>{$t('ui_description_526e0087')}</span>
        <textarea
          bind:value={description}
          maxlength="10000"
          rows="5"
          placeholder={$t('ui_add_context_acceptance_criteria_or_links_cfa914ec')}
          disabled={busy || readOnly || assignmentOnly}></textarea>
      </label>
      <label>
        <span>{$t('ui_status_920e413c')}</span>
        <select bind:value={laneKey} disabled={busy || readOnly || assignmentOnly}>
          {#each lanes as lane (entityKey(lane))}
            <option value={entityKey(lane)}>{lane.name}</option>
          {/each}
        </select>
      </label>
      <label>
        <span>{$t('ui_priority_d60dbba0')}</span>
        <select bind:value={priority} disabled={busy || readOnly || assignmentOnly}>
          <option value="none">{$t('ui_no_priority_40588e19')}</option>
          <option value="low">{$t('ui_low_f793de20')}</option>
          <option value="medium">{$t('ui_medium_8e588cd1')}</option>
          <option value="high">{$t('ui_high_c4ebc6d4')}</option>
          <option value="urgent">{$t('ui_urgent_1b015904')}</option>
        </select>
      </label>
      <label>
        <span>{$t('ui_due_date_e1cb6d30')}</span>
        <input
          bind:value={due}
          type="datetime-local"
          disabled={busy || readOnly || assignmentOnly}
        />
      </label>
      <label>
        <span>{$t('ui_assignee_5e20d20e')}</span>
        <GuildMemberPicker
          guildRef={canAssign ? guildRef : null}
          fallbackUsers={assignableMembers.map((member) => member.user)}
          value={assigneeKey ? [assigneeKey] : []}
          optional
          placeholder={$t('ui_unassigned_14d33bd0')}
          disabled={busy || readOnly || !canChangeAssignee}
          onChange={(values) => (assigneeKey = values[0] ?? '')}
        />
        {#if !readOnly && !canAssign}
          <small>
            {canChangeAssignee
              ? $t('ui_you_can_assign_this_task_to_yourself_assignin_406bf7fb')
              : $t('ui_you_do_not_have_permission_to_change_this_ass_38aed6e3')}
          </small>
        {/if}
      </label>

      {#if reporter}
        <div class="wide-field readonly-field" aria-labelledby="task-reporter-label">
          <span class="field-heading" id="task-reporter-label">{$t('ui_reporter_ed738fe8')}</span>
          <div class="reporter-value" data-testid="task-reporter-field">
            <span class="reporter-avatar" aria-hidden="true">
              {#if reporter.avatar_hash}
                <img src={assetUrl(reporter.avatar_hash, 'thumbnail_128', reporter)} alt="" />
              {:else}
                {reporterName.slice(0, 1).toLocaleUpperCase()}
              {/if}
            </span>
            <div class="reporter-identity">
              <strong>{reporterName}</strong>
              {#if reporter.username && reporterName !== reporter.username}
                <span>@{reporter.username}</span>
              {/if}
            </div>
            <span class="immutable-badge" title={$t('tracker_creator_locked')}>
              <Icon name="lock" size={12} />{$t('tracker_task_creator')}
            </span>
          </div>
        </div>
      {/if}

      <div class="wide-field">
        <TaskTrackerFields
          {customEmojis}
          {saveComments}
          bind:this={fieldsComponent}
          {fields}
          bind:uploading
          channelRef={`${initialLane.channel_id}@${initialLane.channel_domain}`}
          savedTask={task}
          bind:values={customValues}
          {guildRef}
          {members}
          {currentUser}
          {canAssign}
          disabled={busy || readOnly || assignmentOnly}
        />
      </div>
      {#if error}<p class="task-dialog-error wide-field" role="alert">{error}</p>{/if}

      <footer class="wide-field">
        <div>
          {#if task && reportedRef === entityKey(task)}
            <span role="status">{$t('report_submitted')}</span>
          {/if}
          {#if task && canDelete && !readOnly && !assignmentOnly && onDelete}
            {#if confirmDelete}
              <span class="delete-confirm">{$t('ui_delete_this_task_permanently_d1773140')}</span>
              <button
                class="danger-button"
                type="button"
                disabled={busy || uploading}
                onclick={() => void onDelete?.()}>{$t('ui_confirm_delete_da00fa96')}</button
              >
              <button
                type="button"
                disabled={busy || uploading}
                onclick={() => (confirmDelete = false)}>{$t('ui_keep_task_c9edd2f0')}</button
              >
            {:else}
              <button
                class="delete-button"
                type="button"
                disabled={busy || uploading}
                onclick={() => (confirmDelete = true)}
              >
                <Icon name="trash" size={16} />{$t('ui_delete_e2d0a549')}
              </button>
            {/if}
          {/if}
        </div>
        <div>
          {#if readOnly}
            <button type="button" disabled={busy || uploading} onclick={requestClose}
              >{$t('ui_close_7d9eb7ac')}</button
            >
          {:else if !hasUnsavedChanges}
            <button type="button" disabled={busy || uploading} onclick={requestClose}
              >{$t('ui_close_7d9eb7ac')}</button
            >
          {/if}
        </div>
      </footer>
    </form>

    {#if !readOnly}
      <UnsavedChangesBar
        visible={hasUnsavedChanges || busy}
        attention={leaveAttempted}
        {attentionNonce}
        saving={busy || uploading}
        canSave={dirty && (assignmentOnly || Boolean(title.trim()))}
        invalidReason={!assignmentOnly && !title.trim() ? $t('tracker_title_required') : ''}
        {error}
        placement="sticky"
        saveLabel={assignmentOnly
          ? $t('ui_save_assignee_135e68ec')
          : task
            ? $t('ui_save_changes_dd0ae7a5')
            : $t('ui_create_task_6f541e1b')}
        savingLabel={uploading ? $t('ui_uploading_5ce44dd7') : $t('ui_saving_23e39291')}
        discardLabel={leaveAttempted ? 'Discard & close' : 'Discard'}
        attentionMessage="Save or discard your changes before closing."
        onSave={submit}
        onDiscard={discardChanges}
      />
    {/if}
  </div>
</div>

<style>
  :global(body:has(.task-dialog-layer) .media-viewer-backdrop) {
    z-index: 1201;
  }
  .task-dialog-layer {
    position: fixed;
    z-index: 1200;
    inset: 0;
    display: grid;
    place-items: center;
    padding: 1rem;
  }

  .task-dialog-backdrop {
    position: absolute;
    inset: 0;
    width: 100%;
    height: 100%;
    border: 0;
    background: rgb(4 8 15 / 72%);
    backdrop-filter: blur(3px);
  }

  .task-dialog {
    position: relative;
    width: min(680px, 100%);
    max-height: min(760px, calc(100dvh - 2rem));
    overflow: auto;
    border: 1px solid var(--line);
    border-radius: 16px;
    background: var(--surface-raised);
    box-shadow: var(--shadow-lg);
  }

  header {
    position: sticky;
    z-index: 2;
    top: 0;
    display: flex;
    align-items: center;
    gap: 0.4rem;
    border-bottom: 1px solid var(--line-soft);
    padding: 1rem 1.1rem;
    background: color-mix(in srgb, var(--surface-raised) 96%, transparent);
    backdrop-filter: blur(12px);
  }

  header > div {
    margin-right: auto;
  }

  header span {
    color: var(--text-muted);
    font-family: var(--font-mono);
    font-size: 0.68rem;
    font-weight: var(--weight-bold);
    letter-spacing: 0.05em;
    text-transform: uppercase;
  }

  h2 {
    margin: 0.15rem 0 0;
    font-size: 1.25rem;
  }

  header > button,
  footer button {
    display: inline-flex;
    min-height: 38px;
    align-items: center;
    justify-content: center;
    gap: 0.4rem;
    border: 0;
    border-radius: 9px;
    padding: 0.5rem 0.8rem;
    color: var(--text-soft);
    background: transparent;
    font: inherit;
    font-weight: var(--weight-bold);
    cursor: pointer;
  }

  header > button {
    width: 40px;
    padding: 0;
  }

  header > button:hover,
  footer button:hover:not(:disabled) {
    color: var(--text);
    background: var(--surface-hover);
  }

  form {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 1rem;
    padding: 1.1rem;
  }

  label {
    display: grid;
    min-width: 0;
    align-content: start;
    gap: 0.45rem;
    color: var(--text-soft);
    font-size: 0.74rem;
    font-weight: var(--weight-bold);
  }

  .wide-field {
    grid-column: 1 / -1;
  }

  .readonly-field {
    display: grid;
    min-width: 0;
    align-content: start;
    gap: 0.45rem;
  }

  .field-heading {
    color: var(--text-soft);
    font-size: 0.74rem;
    font-weight: var(--weight-bold);
  }

  .reporter-value {
    display: flex;
    min-height: 42px;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.6rem;
    border: 1px solid var(--line-soft);
    border-radius: 9px;
    padding: 0.45rem 0.75rem;
    background: color-mix(in srgb, var(--surface-subtle) 65%, transparent);
    color: var(--text);
  }

  .reporter-avatar {
    display: grid;
    width: 24px;
    height: 24px;
    flex: none;
    overflow: hidden;
    place-items: center;
    border-radius: 50%;
    background: var(--surface-raised);
    color: var(--text-soft);
    font-size: 0.72rem;
    font-weight: var(--weight-bold);
  }

  .reporter-avatar img {
    width: 100%;
    height: 100%;
    object-fit: cover;
  }

  .reporter-identity {
    display: flex;
    min-width: 0;
    flex: 1;
    flex-wrap: wrap;
    align-items: baseline;
    gap: 0.4rem;
  }

  .reporter-identity strong {
    overflow-wrap: anywhere;
    font-size: 0.85rem;
    font-weight: 600;
  }

  .reporter-identity span {
    color: var(--text-muted);
    font-size: 0.74rem;
  }

  .immutable-badge {
    display: inline-flex;
    align-items: center;
    gap: 0.3rem;
    border: 1px solid var(--line-soft);
    border-radius: 999px;
    padding: 0.2rem 0.55rem;
    color: var(--text-muted);
    background: var(--surface-raised);
    font-size: 0.68rem;
    font-weight: 600;
    white-space: nowrap;
  }

  input,
  textarea,
  select {
    width: 100%;
    min-height: 42px;
    border: 1px solid var(--line);
    border-radius: 9px;
    padding: 0.65rem 0.75rem;
    color: var(--text);
    background: var(--surface-subtle);
    font: inherit;
    font-weight: 500;
  }

  textarea {
    min-height: 130px;
    resize: vertical;
    line-height: 1.45;
  }

  label small {
    color: var(--text-muted);
    font-size: 0.66rem;
    font-weight: 500;
  }

  .task-dialog-error {
    margin: 0;
    border: 1px solid color-mix(in srgb, var(--danger) 45%, var(--line));
    border-radius: 9px;
    padding: 0.7rem;
    color: var(--danger);
    background: var(--danger-soft);
    font-size: 0.75rem;
  }

  footer,
  footer > div {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.45rem;
  }

  footer {
    justify-content: space-between;
    border-top: 1px solid var(--line-soft);
    padding-top: 1rem;
  }

  footer > div:last-child {
    margin-left: auto;
  }

  footer .delete-button,
  footer .danger-button,
  .delete-confirm {
    color: var(--danger);
  }

  footer .danger-button {
    background: var(--danger-soft);
  }

  .delete-confirm {
    font-size: 0.72rem;
    font-weight: var(--weight-bold);
  }

  button:disabled,
  input:disabled,
  textarea:disabled,
  select:disabled {
    cursor: not-allowed;
    opacity: 0.58;
  }

  @media (max-width: 620px) {
    .task-dialog-layer {
      align-items: end;
      padding: 0;
    }

    .task-dialog {
      width: 100%;
      max-height: 92dvh;
      border-radius: 18px 18px 0 0;
    }

    form {
      grid-template-columns: minmax(0, 1fr);
      padding-bottom: calc(1rem + env(safe-area-inset-bottom));
    }

    .wide-field {
      grid-column: 1;
    }

    footer,
    footer > div {
      align-items: stretch;
      flex-direction: column;
    }

    footer > div:last-child {
      width: 100%;
      margin-left: 0;
    }
  }
</style>
